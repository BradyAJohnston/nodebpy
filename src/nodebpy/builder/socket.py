"""Typed Python wrappers around Blender node sockets.

These classes give each socket type (float, vector, color, …) a fluent,
type-aware API and the operator overloads used when wiring node trees.

Organization (top to bottom):
    * Type variables and result types
    * Base wrappers: ``BaseSocket`` and ``Socket``
    * Grid sockets and domain-bound field evaluation
    * Per-type behaviour mixins (``_VectorMixin``, ``_FloatMixin``, …)
    * Structural mixins (lists, default values, type conversions)
    * Concrete socket classes — the registry targets returned by ``_wrap_socket``
    * Registry registration (bl_idname -> socket class)
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping, Sized
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    NamedTuple,
    Self,
    cast,
    overload,
)

import bpy
from bpy.types import (
    GeometryNodeTree,
    Node,
    NodeLink,
    NodeSocket,
    NodeSocketBool,
    NodeSocketBundle,
    NodeSocketClosure,
    NodeSocketCollection,
    NodeSocketColor,
    NodeSocketFloat,
    NodeSocketFont,
    NodeSocketGeometry,
    NodeSocketImage,
    NodeSocketInt,
    NodeSocketMaterial,
    NodeSocketMatrix,
    NodeSocketMenu,
    NodeSocketObject,
    NodeSocketRotation,
    NodeSocketShader,
    NodeSocketSound,
    NodeSocketString,
    NodeSocketVector,
    NodeTree,
)
from mathutils import Euler

from ..types import (
    SOCKET_TYPES,
    InputAny,
    InputBoolean,
    InputBundle,
    InputClosure,
    InputCollection,
    InputColor,
    InputFloat,
    InputFloatGrid,
    InputFloatList,
    InputFont,
    InputGeometry,
    InputImage,
    InputInteger,
    InputIntegerList,
    InputMaterial,
    InputMatrix,
    InputMenu,
    InputObject,
    InputRotation,
    InputSound,
    InputString,
    InputVector,
    InputVectorGrid,
)
from ._registry import _SOCKET_GRID_REGISTRY, _SOCKET_LIST_REGISTRY, _SOCKET_REGISTRY
from ._utils import (
    WarningPropagation,
    _NodeLike,
    _output_socket_type,
    _SocketLike,
    apply_node_props,
)
from .mixins import LinkingMixin, OperatorMixin

if TYPE_CHECKING:
    from ..nodes import compositor, geometry, shader
    from ..nodes.geometry import (
        BoneInfo,
        CameraInfo,
        CombineMatrix,
        CombineTransform,
        FieldToGrid,
        GridInfo,
        GridToPoints,
        ImageInfo,
        IntegerMath,
        MatchString,
        Math,
        MultiplyMatrices,
        ObjectInfo,
        Position,
        Vector,
        VectorMath,
    )
    from .node import BaseNode
    from .tree import TreeBuilder


# ---------------------------------------------------------------------------
# Type variables and result types
# ---------------------------------------------------------------------------


class ResultQuaternionComponents[
    FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList)
](NamedTuple):
    """Quaternion components returned by `RotationSocket.to_quaternion()`."""

    w: FloatResult
    x: FloatResult
    y: FloatResult
    z: FloatResult


class ResultAxisAngle[
    FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList),
    VectorResult: (VectorSocket, VectorSocketGrid, VectorSocketList),
](NamedTuple):
    """Axis-angle components returned by `RotationSocket.to_axis_angle()`."""

    axis: VectorResult
    angle: FloatResult


class ResultSpherical[FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList)](
    NamedTuple
):
    """Spherical coordinates returned by `VectorSocket.to_spherical()`."""

    r: FloatResult
    phi: FloatResult
    theta: FloatResult


class ResultCylindrical[FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList)](
    NamedTuple
):
    """Cylindrical coordinates returned by `VectorSocket.to_cylindrical()`."""

    r: FloatResult
    phi: FloatResult
    z: FloatResult


class ResultCollectionChildren(NamedTuple):
    """Children returned by `CollectionSocket.children()`."""

    collections: CollectionSocketList
    objects: ObjectSocketList


class ResultStringFind[
    IntegerResult: (IntegerSocket, IntegerSocketGrid, IntegerSocketList)
](NamedTuple):
    """Result of `StringSocket.find()`."""

    first_found: IntegerResult
    count: IntegerResult


class ResultMatrixSVD[
    MatrixResult: (MatrixSocket, MatrixSocketList),
    VectorResult: (VectorSocket, VectorSocketGrid, VectorSocketList),
](NamedTuple):
    """SVD components returned by `MatrixSocket.svd()`."""

    u: MatrixResult
    s: VectorResult
    v: MatrixResult


# ---------------------------------------------------------------------------
# Base socket wrappers
# ---------------------------------------------------------------------------


class BaseSocket:
    def __init__(self, socket: NodeSocket):
        assert socket.node is not None
        self._tree = None
        self._wrapped_socket = socket
        self._interface_socket: bpy.types.NodeTreeInterfaceSocket | None = None
        # Captured at wrap time: _interface_socket can go stale as the
        # interface grows, but the identifier string stays addressable.
        self._interface_identifier: str = ""
        self._builder_node: BaseNode | None = None

    # A socket's value is only known when the tree runs, so Python can't branch
    # on it: max(a, b), `if a > 0:` and `a or b` would all treat it as true.
    def __bool__(self) -> bool:
        raise TypeError(
            "The truth value of a socket is decided when the tree runs, not in "
            "Python, so it can't be used in `if`, `and`/`or`, `max()` or `min()`. "
            "Use .max()/.min() or a Switch node."
        )

    # Read-only, so subclasses can narrow its type (``socket: NodeSocketFloat``).
    # Wrappers that skip ``__init__`` have none, and ``hasattr`` says so.
    @property
    def socket(self) -> NodeSocket:
        """The Blender socket this instance wraps."""
        return self._wrapped_socket

    @property
    def node(self) -> Node:
        assert self.socket.node is not None
        return self.socket.node

    @property
    def links(self) -> list[NodeLink]:
        assert self.socket.links is not None
        return [link for link in self.socket.links]

    def props(
        self,
        *,
        label: str | None = None,
        color: str | tuple[float, float, float] | None = None,
        width: float | None = None,
        height: float | None = None,
        hide: bool | None = None,
        show_options: bool | None = None,
        hide_inputs: Iterable[str] = (),
        hide_outputs: Iterable[str] = (),
        mute: bool | None = None,
        warning_propagation: WarningPropagation | None = None,
        pin_gizmo: bool | None = None,
        pin_gizmo_inputs: Iterable[str] = (),
    ) -> Self:
        """Set the properties of the node this socket belongs to and return
        the socket, so it can go at the end of a chain::

            (x + 1.0).props(label="Offset")

        See :meth:`BaseNode.props`.

        Args:
            label: The node's header label.
            color: A custom header colour, as a hex string (``"#FFAA00"``) or an
                ``(r, g, b)`` tuple; turns on ``use_custom_color``.
            width: The node's width.
            height: The node's height; only frames use it.
            hide: Collapse the node.
            show_options: Show the node's options (dropdowns and toggles).
            hide_inputs: Input sockets to hide, by name; ``"Value#1"`` names
                the second visible ``Value``.
            hide_outputs: Output sockets to hide, by name.
            mute: Mute (bypass) the node.
            warning_propagation: Which of the node's warnings show on the
                group node it sits in.
            pin_gizmo: Keep the node's gizmo visible when it isn't selected:
                a gizmo node's, or a value node's (Value, Vector, ...).
            pin_gizmo_inputs: Inputs whose gizmos stay visible when the node
                isn't selected, by name; for group nodes passing a gizmo
                through.
        """
        apply_node_props(
            self.node,
            label=label,
            color=color,
            width=width,
            height=height,
            hide=hide,
            show_options=show_options,
            hide_inputs=hide_inputs,
            hide_outputs=hide_outputs,
            mute=mute,
            warning_propagation=warning_propagation,
            pin_gizmo=pin_gizmo,
            pin_gizmo_inputs=pin_gizmo_inputs,
        )
        return self

    @property
    def _default_output_socket(self) -> NodeSocket:
        return self.socket

    @property
    def _default_input_socket(self) -> NodeSocket:
        return self.socket

    @property
    def type(self) -> SOCKET_TYPES:
        return self.socket.type  # ty: ignore[invalid-explicit-return]

    @property
    def _socket_dtype(self) -> str:
        """Socket type normalised for node ``data_type`` / ``socket_type`` args.

        Blender names the float socket type ``VALUE``, but grid and list nodes
        expect ``FLOAT``; every other type passes through unchanged.
        """
        return self.socket.type.replace("VALUE", "FLOAT")

    @property
    def name(self) -> str:
        return str(self.socket.name)

    def _assert_output(self, method: str) -> None:
        if hasattr(self, "socket"):
            socket = self.socket
        else:
            socket = self._socket
        if not socket.is_output:
            raise RuntimeError(
                f"'{method}' is only available on output sockets, "
                f"not input socket '{socket.name}'."
            )

    def _assert_input(self, method: str) -> None:
        if hasattr(self, "socket"):
            socket = self.socket
        else:
            socket = self._socket
        if socket.is_output:
            raise RuntimeError(
                f"'{method}' is only available on input sockets, "
                f"not output socket '{socket.name}'."
            )

    @property
    def _is_geometry_tree(self) -> bool:
        return self.tree.tree.bl_idname == "GeometryNodeTree"

    @property
    def _is_shader_tree(self) -> bool:
        return self.tree.tree.bl_idname == "ShaderNodeTree"

    @property
    def _is_compositor_tree(self) -> bool:
        return self.tree.tree.bl_idname == "CompositorNodeTree"

    @property
    def tree(self) -> TreeBuilder[Any]:
        if self._tree is None:
            from .tree import TreeBuilder

            self._tree = TreeBuilder(cast(NodeTree, self.node.id_data))

        return self._tree


class Socket(BaseSocket, _SocketLike, OperatorMixin, LinkingMixin):
    """Wraps a single Blender NodeSocket, providing operator overloads and linking.

    Returned by ``SocketAccessor.get()`` / ``node.inputs[...]`` / ``node.outputs[...]``.
    Type-specific subclasses (``VectorSocket``, ``ColorSocket``, ``IntegerSocket``)
    are selected automatically via the registry.

    Properties:
    ----------
    tree : TreeBuilder
        The tree this socket belongs to.
    socket : NodeSocket
        The underlying Blender NodeSocket.

    """

    # Socket arithmetic keeps the socket's own type (FloatSocket * 2 -> FloatSocket).
    if TYPE_CHECKING:

        def __mul__(self, other: Any) -> Self: ...
        def __rmul__(self, other: Any) -> Self: ...
        def __truediv__(self, other: Any) -> Self: ...
        def __rtruediv__(self, other: Any) -> Self: ...
        def __add__(self, other: Any) -> Self: ...
        def __radd__(self, other: Any) -> Self: ...
        def __sub__(self, other: Any) -> Self: ...
        def __rsub__(self, other: Any) -> Self: ...
        def __pow__(self, other: Any) -> Self: ...
        def __rpow__(self, other: Any) -> Self: ...
        def __mod__(self, other: Any) -> Self: ...
        def __rmod__(self, other: Any) -> Self: ...
        def __floordiv__(self, other: Any) -> Self: ...
        def __rfloordiv__(self, other: Any) -> Self: ...
        def __pos__(self) -> Self: ...
        def __neg__(self) -> Self: ...
        def __abs__(self) -> Self: ...

    @property
    def builder_node(self) -> BaseNode:
        """The builder node that owns this socket, if accessed via .o/.i."""
        assert self._builder_node is not None
        return self._builder_node

    # -- Dispatch methods: per-type math logic. --
    # Called by OperatorMixin operators via _wrap_socket().
    # Subclasses (and type-specific mixins) override to provide type-specific behaviour.

    def enable_output(self, enable: InputBoolean = True) -> Self:
        """Enable or disable the the output of this node group that is connected to this socket.

        If called on an output socket, the output of the EnableOutput node is returned. If called on an input socket, the input socket is returned.

        Parameters
        ----------
        enable : InputBoolean, optional
            Whether to enable or disable the output, by default True.

        Returns
        -------
        Self
            The output socket or input socket, depending on the socket type.
        """
        from ..nodes.geometry import EnableOutput

        if self.socket.is_output:
            return EnableOutput(
                enable,
                self.socket,
                data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
            ).o.value
        else:
            enable = EnableOutput(enable, None, data_type=self._socket_dtype)  # ty: ignore[invalid-argument-type]
            enable >> self.socket
            return enable.i.value

    def _dispatch_math(
        self, other: Any, operation: str, reverse: bool = False
    ) -> Socket:
        """Scalar math dispatch (float). Uses the Math node."""
        from ..nodes.geometry.converter import Math

        if isinstance(other, (list, tuple)) and len(other) == 3:
            # a vector literal promotes the scalar to Vector Math
            if operation == "multiply":
                from ..nodes.geometry import VectorMath

                return VectorMath.scale(other, self.socket).o.vector
            return _dispatch_vector_math(self.socket, other, operation, reverse)
        values = (self.socket, other) if not reverse else (other, self.socket)
        math_operation = "floored_modulo" if operation == "modulo" else operation
        return getattr(Math, math_operation)(*values).o.value

    def _dispatch_unary(self, operation: str) -> Socket:
        """Scalar unary dispatch (float). Uses the Math node."""
        from ..nodes.geometry.converter import Math

        if operation == "negate":
            return Math.multiply(self.socket, -1).o.value
        elif operation == "absolute":
            return Math.absolute(self.socket).o.value
        raise ValueError(f"Unknown unary operation: {operation}")

    def _dispatch_floordiv(self, other: Any, reverse: bool = False) -> Socket:
        """Scalar floor division: divide then floor."""
        from ..nodes.geometry.converter import Math

        values = (self.socket, other) if not reverse else (other, self.socket)
        divided = Math.divide(*values)
        return Math.floor(divided).o.value

    def _dispatch_compare(
        self, other: Any, operation: str
    ) -> FloatSocket | BooleanSocket:
        """Scalar comparison dispatch."""
        if isinstance(self.tree.tree, GeometryNodeTree):
            from ..nodes.geometry.manual import Compare

            return cast(
                Compare, getattr(Compare.float, operation)(self.socket, other)
            ).o.result
        else:
            from ..nodes.geometry.converter import Math

            _MATH_COMPARE_MAP = {
                "less_than": ("less_than", False),
                "greater_than": ("greater_than", False),
                "less_equal": ("greater_than", True),
                "greater_equal": ("less_than", True),
                "equal": ("compare", False),
                "not_equal": ("compare", True),
            }
            math_op, negate = _MATH_COMPARE_MAP[operation]
            result = getattr(Math, math_op)(self.socket, other).o.value
            if operation in ("equal", "not_equal"):
                result.builder_node.i.value_002.default_value = 0.00001
            if negate:
                result = Math.subtract(1.0, result._default_output_socket).o.value
            return result

    if TYPE_CHECKING:

        def __add__(self, other: Any) -> Self: ...
        def __radd__(self, other: Any) -> Self: ...
        def __sub__(self, other: Any) -> Self: ...
        def __rsub__(self, other: Any) -> Self: ...
        def __mul__(self, other: Any) -> Self: ...
        def __rmul__(self, other: Any) -> Self: ...
        def __div__(self, other: Any) -> Self: ...
        def __rdiv__(self, other: Any) -> Self: ...
        def __truediv__(self, other: Any) -> Self: ...
        def __rtruediv__(self, other: Any) -> Self: ...
        def __floordiv__(self, other: Any) -> Self: ...
        def __rfloordiv__(self, other: Any) -> Self: ...
        def __neg__(self) -> Self: ...
        def __abs__(self) -> Self: ...
        def __lt__(self, other: Any) -> BooleanSocket: ...
        def __gt__(self, other: Any) -> BooleanSocket: ...
        def __le__(self, other: Any) -> BooleanSocket: ...
        def __ge__(self, other: Any) -> BooleanSocket: ...
        def __eq__(self, other: object) -> BooleanSocket: ...
        def __ne__(self, other: object) -> BooleanSocket: ...


class _GridMeanMixin(Socket):
    def mean(self, width: InputInteger = 1, iterations: InputInteger = 1) -> Self:
        """Apply mean (box) filter smoothing to a voxel. The mean value from surrounding voxels in a box-shape defined by the radius replaces the voxel value."""
        from ..nodes.geometry import GridMean

        return GridMean(
            self.socket,
            width=width,
            iterations=iterations,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid

    def median(self, width: InputInteger = 1, iterations: InputInteger = 1) -> Self:
        """Apply median (box) filter smoothing to a voxel. The median value from surrounding voxels in a box-shape defined by the radius replaces the voxel value."""
        from ..nodes.geometry import GridMedian

        return GridMedian(
            self.socket,
            width=width,
            iterations=iterations,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid


class _GridAdvectMixin(Socket):
    def advect(
        self,
        velocity: InputVectorGrid,
        time_step: InputFloat = 1.0,
        integration_scheme: InputMenu
        | Literal[
            "Semi-Lagrangian",
            "Midpoint",
            "Runge-Kutta 3",
            "Runge-Kutta 4",
            "MacCormack",
            "BFECC",
        ] = "Runge-Kutta 3",
        limiter: InputMenu | Literal["None", "Clamp", "Revert"] = "Clamp",
    ) -> Self:
        """Move the grid's values along the *velocity* grid over *time_step*."""
        from ..nodes.geometry import AdvectGrid

        return AdvectGrid(
            self.socket,
            velocity,
            time_step,
            integration_scheme,
            limiter,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid


class _FloatGridOperatorMixin(Socket):
    def gradient(self) -> VectorSocketGrid:
        """Calculate the direction and magnitude of the change in values of a scalar grid."""
        from ..nodes.geometry import GridGradient

        return GridGradient(self.socket).o.gradient  # ty: ignore[invalid-argument-type]

    def laplacian(self) -> FloatSocketGrid:
        """Compute the divergence of the gradient of the input grid."""
        from ..nodes.geometry import GridLaplacian

        return GridLaplacian(self.socket).o.laplacian  # ty: ignore[invalid-argument-type]

    def sdf_fillet(self, iterations: InputInteger = 1) -> FloatSocketGrid:
        """Round off concave internal corners in a signed distance field. Only affects areas with negative principal curvature, creating smoother transitions between surfaces."""
        from ..nodes.geometry import SDFGridFillet

        return SDFGridFillet(self.socket, iterations=iterations).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_laplacian(self, iterations: InputInteger = 1) -> FloatSocketGrid:
        """Apply Laplacian flow smoothing to a signed distance field. Computationally efficient alternative to mean curvature flow, ideal when combined with SDF normalization."""
        from ..nodes.geometry import SDFGridLaplacian

        return SDFGridLaplacian(self.socket, iterations=iterations).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_mean(
        self, width: InputInteger = 1, iterations: InputInteger = 1
    ) -> FloatSocketGrid:
        """Apply mean (box) filter smoothing to a signed distance field. Fast separable averaging filter for general smoothing of the distance field."""
        from ..nodes.geometry import SDFGridMean

        return SDFGridMean(self.socket, width=width, iterations=iterations).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_mean_curvature(self, iterations: InputInteger = 1) -> FloatSocketGrid:
        """Apply mean curvature flow smoothing to a signed distance field. Evolves the surface based on its mean curvature, naturally smoothing high-curvature regions more than flat areas."""
        from ..nodes.geometry import SDFGridMeanCurvature

        return SDFGridMeanCurvature(self.socket, iterations=iterations).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_median(
        self, width: InputInteger = 1, iterations: InputInteger = 1
    ) -> FloatSocketGrid:
        """Apply median filter to a signed distance field. Reduces noise while preserving sharp features and edges in the distance field."""
        from ..nodes.geometry import SDFGridMedian

        return SDFGridMedian(self.socket, width=width, iterations=iterations).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_offset(self, distance: InputFloat = 0.1) -> FloatSocketGrid:
        """Offset a signed distance field surface by a world-space distance. Dilates (positive) or erodes (negative) while maintaining the signed distance property."""
        from ..nodes.geometry import SDFGridOffset

        return SDFGridOffset(self.socket, distance=distance).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_union(self, *others: InputFloatGrid) -> FloatSocketGrid:
        """Union of this signed distance field with *others*."""
        from ..nodes.geometry import SDFGridBoolean

        return SDFGridBoolean.union([self.socket, *others]).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_intersect(self, *others: InputFloatGrid) -> FloatSocketGrid:
        """Intersection of this signed distance field with *others*."""
        from ..nodes.geometry import SDFGridBoolean

        return SDFGridBoolean.intersect([self.socket, *others]).o.grid  # ty: ignore[invalid-argument-type]

    def sdf_difference(self, *others: InputFloatGrid) -> FloatSocketGrid:
        """This signed distance field with *others* subtracted."""
        from ..nodes.geometry import SDFGridBoolean

        return SDFGridBoolean.difference(self.socket, others).o.grid  # ty: ignore[invalid-argument-type]

    def to_mesh(
        self, threshold: InputFloat = 0.1, adaptivity: InputFloat = 0.0
    ) -> GeometrySocket:
        """Generate a mesh on the "surface" of a volume grid."""
        from ..nodes.geometry import GridToMesh

        return GridToMesh(
            self.socket,  # ty: ignore[invalid-argument-type]
            threshold=threshold,
            adaptivity=adaptivity,
        ).o.mesh


class _VectorGridOperatorMixin(Socket):
    def curl(self) -> VectorSocketGrid:
        """Calculate the magnitude and direction of circulation of a directional vector grid."""
        from ..nodes.geometry import GridCurl

        return GridCurl(self.socket).o.curl  # ty: ignore[invalid-argument-type]

    def divergence(self) -> FloatSocketGrid:
        """Calculate the flow into and out of each point of a directional vector grid."""
        from ..nodes.geometry import GridDivergence

        return GridDivergence(self.socket).o.divergence  # ty: ignore[invalid-argument-type]


# ---------------------------------------------------------------------------
# Grid sockets and domain-bound field evaluation
# ---------------------------------------------------------------------------


class _GridSocketMixin[T, TG: BaseSocket](Socket):
    def _info(self) -> GridInfo[T, TG]:
        from ..nodes.geometry import GridInfo

        self._assert_output("transform / background_value")
        # Reuse one GridInfo per grid socket (cannot go through
        # _find_or_create_linked — data_type must match the grid type).
        for link in self.socket.links or ():
            assert link.to_node
            if link.to_node.bl_idname == GridInfo._bl_idname:
                return GridInfo._from_node(link.to_node)
        dtype = self.socket.type.replace("VALUE", "FLOAT")
        return GridInfo(self.socket, data_type=dtype)  # ty: ignore[invalid-argument-type]

    @property
    def transform(
        self,
    ) -> MatrixSocket:
        return self._info().o.transform

    @property
    def background_value(
        self,
    ) -> T:
        return self._info().o.background_value

    def set_background(
        self, background: InputAny, update_inactive: InputBoolean = False
    ) -> Self:
        """Set the grid's background value, optionally also on inactive voxels."""
        from ..nodes.geometry import SetGridBackground

        return SetGridBackground(
            self.socket,
            background,
            update_inactive,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid

    def set_transform(self, matrix: InputMatrix) -> Self:
        """Set the grid's transform from index to object space."""
        from ..nodes.geometry import SetGridTransform

        return SetGridTransform(
            self.socket,
            matrix,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid

    def sample(
        self,
        position: InputVector = None,
        interpolation: Literal[
            "Nearest Neighbor", "Trilinear", "Triquadratic"
        ] = "Trilinear",
    ) -> T:
        """Retrieve values from the specified volume grid."""
        from ..nodes.geometry import SampleGrid

        return SampleGrid(
            grid=self.socket,
            position=position,
            interpolation=interpolation,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.value

    def sample_index(
        self,
        x: InputInteger = 0,
        y: InputInteger = 0,
        z: InputInteger = 0,
    ) -> T:
        """Retrieve volume grid values at specific voxels."""
        from ..nodes.geometry import SampleGridIndex

        return SampleGridIndex(
            grid=self.socket,
            x=x,
            y=y,
            z=z,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.value

    def field_to_grid(self) -> FieldToGrid[TG]:
        """Create new grids by evaluating new values on an existing volume grid topology."""
        from ..nodes.geometry import FieldToGrid

        return FieldToGrid(
            topology=self.socket,  # ty: ignore[invalid-argument-type]
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        )

    def clip(
        self,
        min_x: InputInteger = 0,
        min_y: InputInteger = 0,
        min_z: InputInteger = 0,
        max_x: InputInteger = 32,
        max_y: InputInteger = 32,
        max_z: InputInteger = 32,
    ) -> Self:
        """Deactivate grid voxels outside minimum and maximum coordinates, setting them to the background value."""
        from ..nodes.geometry import ClipGrid

        return ClipGrid(
            grid=self.socket,
            min_x=min_x,
            min_y=min_y,
            min_z=min_z,
            max_x=max_x,
            max_y=max_y,
            max_z=max_z,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid

    def dilate_erode(
        self,
        steps: InputInteger = 1,
        connectivity: InputMenu | Literal["Face", "Edge", "Vertex"] = "Face",
        tiles: InputMenu | Literal["Ignore", "Expand", "Preserve"] = "Preserve",
    ) -> Self:
        """Dilate or erode the active regions of a grid. This changes which voxels are active but does not change their values."""
        from ..nodes.geometry import GridDilateErode

        return GridDilateErode(
            grid=self.socket,
            connectivity=connectivity,
            tiles=tiles,
            steps=steps,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid

    def prune(
        self,
        threshold: InputFloat = 0.1,
        mode: InputMenu | Literal["Inactive", "Threshold", "SDF"] = None,
    ) -> Self:
        """Make the storage of a volume grid more efficient by collapsing data into tiles or inner nodes."""
        from ..nodes.geometry import PruneGrid

        return PruneGrid(
            grid=self.socket,
            threshold=threshold,
            mode=mode,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid

    def voxelize(
        self,
    ) -> Self:
        """Remove sparseness from a volume grid by making the active tiles into voxels."""
        from ..nodes.geometry import VoxelizeGrid

        return VoxelizeGrid(
            grid=self.socket,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.grid

    def to_points(self) -> GridToPoints[T, TG]:
        """Generate a point cloud from a volume grid's active voxels."""
        from ..nodes.geometry import GridToPoints

        return GridToPoints(
            grid=self.socket,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        )


class _EvaluateField[T](Socket):
    """Domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`.

    Access via a domain property (e.g. ``socket.point``). Provides field
    evaluation methods; subclasses add statistics for numeric socket types.
    """

    def __init__(self, socket: NodeSocket, dtype: str, domain: str) -> None:
        self._socket = socket
        self._assert_output("Domain-specific evaluation")
        self._dtype = dtype
        self._domain = domain

    def evaluate(self) -> T:
        """Force evaluation of this field on the bound domain via ``EvaluateOnDomain``."""
        from ..nodes.geometry import EvaluateOnDomain

        return getattr(getattr(EvaluateOnDomain, self._domain), self._dtype)(
            self._socket
        ).o.value

    def at(self, index: InputInteger = 0) -> T:
        """Evaluate this field's value at *index* on the bound domain via ``EvaluateAtIndex``."""
        from ..nodes.geometry import EvaluateAtIndex

        return getattr(getattr(EvaluateAtIndex, self._domain), self._dtype)(
            self._socket, index
        ).o.value


class _AccumulateField[T](_EvaluateField[T]):
    """Domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""

    def _accumulate(
        self, output: Literal["leading", "trailing", "total"], group_index: InputInteger
    ) -> T:
        from ..nodes.geometry import AccumulateField

        node = getattr(
            getattr(AccumulateField, self._domain),
            self._dtype.replace("matrix", "transform"),
        )(self._socket, group_index)
        return getattr(node.o, output)

    def leading(self, group_index: InputInteger = None) -> T:
        """The running total of values in the corresponding group, starting at the first value"""
        return self._accumulate("leading", group_index)

    def trailing(self, group_index: InputInteger = None) -> T:
        """The running total of values in the corresponding group, starting at 0"""
        return self._accumulate("trailing", group_index)

    def total(self, group_index: InputInteger = None) -> T:
        """The total sum of values in the corresponding group"""
        return self._accumulate("total", group_index)


class _MinMaxField[T](_AccumulateField[T]):
    """Domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""

    def _minmax(self, output: str, group_index: InputInteger) -> T:
        from ..nodes.geometry import FieldMinAndMax

        node = getattr(getattr(FieldMinAndMax, self._domain), self._dtype)(
            self._socket, group_index
        )
        return getattr(node.o, output)

    def min(self, group_index: InputInteger = None) -> T:
        return self._minmax("min", group_index)

    def max(self, group_index: InputInteger = None) -> T:
        return self._minmax("max", group_index)


class _StatsField[T](_MinMaxField[T]):
    """Domain-bound methods from `EvaluateAtIndex`, `EvaluateoOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""

    def mean(self, group_index: InputInteger = None) -> T:
        from ..nodes.geometry import FieldAverage

        node = getattr(getattr(FieldAverage, self._domain), self._dtype)(
            self._socket, group_index
        )
        return node.o.mean

    def median(self, group_index: InputInteger = None) -> T:
        from ..nodes.geometry import FieldAverage

        node = getattr(getattr(FieldAverage, self._domain), self._dtype)(
            self._socket, group_index
        )
        return node.o.median

    def std_dev(self, group_index: InputInteger = None) -> T:
        from ..nodes.geometry import FieldVariance

        node = getattr(getattr(FieldVariance, self._domain), self._dtype)(
            self._socket, group_index
        )
        return node.o.standard_deviation

    def variance(self, group_index: InputInteger = None) -> T:
        from ..nodes.geometry import FieldVariance

        node = getattr(getattr(FieldVariance, self._domain), self._dtype)(
            self._socket, group_index
        )
        return node.o.variance


# ---------------------------------------------------------------------------
# Per-type behaviour mixins
# ---------------------------------------------------------------------------


# Element-wise (Vector Math) dispatch shared by vector and colour sockets.
# Colours are treated as vectors for arithmetic, so both route through here.


def _dispatch_vector_math(
    socket: NodeSocket, other: Any, operation: str, reverse: bool = False
) -> VectorSocket:
    from ..nodes.geometry import VectorMath

    values = (socket, other) if not reverse else (other, socket)

    if operation == "multiply":
        if isinstance(other, (int, float)):
            return VectorMath.scale(socket, other).o.vector
        if _output_socket_type(other) in ("VALUE", "FLOAT", "INT"):
            scale_by = (
                other if isinstance(other, NodeSocket) else other._default_output_socket
            )
            return VectorMath.scale(socket, scale_by).o.vector
        if isinstance(other, (list, tuple)) and len(other) == 3:
            return VectorMath.multiply(*values).o.vector
        if isinstance(other, (_SocketLike, _NodeLike, NodeSocket)):
            return VectorMath.multiply(*values).o.vector
        raise TypeError(
            f"Unsupported operand for multiply with a vector/colour socket: {type(other)}"
        )

    method = getattr(VectorMath, operation)
    if isinstance(other, (int, float)):
        scalar_vector = (other, other, other)
        node = (
            method(socket, scalar_vector)
            if not reverse
            else method(scalar_vector, socket)
        )
        return node.o.vector
    if (isinstance(other, (list, tuple)) and len(other) == 3) or isinstance(
        other, (_SocketLike, _NodeLike, NodeSocket)
    ):
        return method(*values).o.vector
    raise TypeError(
        f"Unsupported operand for {operation} with a vector/colour socket: {type(other)}"
    )


def _dispatch_vector_unary(socket: NodeSocket, operation: str) -> VectorSocket:
    from ..nodes.geometry import VectorMath

    if operation == "negate":
        return VectorMath.scale(socket, -1).o.vector
    if operation == "absolute":
        return VectorMath.absolute(socket).o.vector
    raise ValueError(f"Unknown unary operation: {operation}")


def _dispatch_vector_floordiv(
    socket: NodeSocket, other: Any, reverse: bool = False
) -> VectorSocket:
    from ..nodes.geometry import VectorMath

    divided = _dispatch_vector_math(socket, other, "divide", reverse)
    return VectorMath.floor(divided).o.vector


def _dispatch_vector_compare(
    self: BaseSocket, other: Any, operation: str
) -> BooleanSocket | FloatSocket:
    if self._is_geometry_tree:
        from ..nodes.geometry import Compare

        return getattr(Compare.vector, operation)(self.socket, other).o.result
    return Socket._dispatch_compare(cast("Socket", self), other, operation)


class _HashMixin(BaseSocket):
    def hash(self, seed: InputInteger = 0) -> IntegerSocket:
        """Hash this value to a pseudo-random integer, varied by *seed*."""
        self._assert_output("hash")
        from ..nodes.geometry import HashValue

        return HashValue(self.socket, seed, data_type=self._socket_dtype).o.hash  # ty: ignore[invalid-argument-type]


_BLUR_DATA_TYPES = {
    "VALUE": "FLOAT",
    "INT": "INT",
    "VECTOR": "FLOAT_VECTOR",
    "RGBA": "FLOAT_COLOR",
}


class _BlurMixin(BaseSocket):
    def blur(self, iterations: InputInteger = 1, weight: InputFloat = 1.0) -> Self:
        """Smooth this field by mixing each element with its neighbours, *iterations* times."""
        self._assert_output("blur")
        from ..nodes.geometry import BlurAttribute

        return BlurAttribute(
            self.socket,
            iterations,
            weight,
            data_type=_BLUR_DATA_TYPES[self.socket.type],  # ty: ignore[invalid-argument-type]
        ).o.value


class _VectorMixin[
    FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList),
    VectorResult: (VectorSocket, VectorSocketGrid, VectorSocketList),
    RotationResult: (RotationSocket, RotationSocketList),
](_HashMixin, _BlurMixin, BaseSocket):
    """Vector-specific properties (.x, .y, .z) and dispatch."""

    socket: NodeSocketVector
    _tree: TreeBuilder[Any]

    @property
    def _vmath(self) -> type[VectorMath]:
        from ..nodes.geometry import VectorMath

        return VectorMath

    def _separate(self) -> geometry.SeparateXYZ:
        from ..nodes.geometry import SeparateXYZ

        return SeparateXYZ._find_or_create_linked(self.socket)

    def _combine(self) -> geometry.CombineXYZ:
        from ..nodes.geometry import CombineXYZ

        return CombineXYZ._find_or_create_linked(self.socket)

    @property
    def x(self) -> FloatResult:
        if self.socket.is_output:
            return self._separate().o.x  # ty: ignore[invalid-explicit-return]
        else:
            return self._combine().i.x  # ty: ignore[invalid-explicit-return]

    @property
    def y(self) -> FloatResult:
        if self.socket.is_output:
            return self._separate().o.y  # ty: ignore[invalid-explicit-return]
        else:
            return self._combine().i.y  # ty: ignore[invalid-explicit-return]

    @property
    def z(self) -> FloatResult:
        if self.socket.is_output:
            return self._separate().o.z  # ty: ignore[invalid-explicit-return]
        else:
            return self._combine().i.z  # ty: ignore[invalid-explicit-return]

    def dot(self, vector: InputVector = (0.0, 0.0, 1.0)) -> FloatResult:
        """Dot product with another vector and return the result as a `FloatSocket`."""
        self._assert_output("dot")
        return self._vmath.dot_product(self.socket, vector).o.value  # ty: ignore[invalid-explicit-return]

    def scale(self, scale: InputFloat) -> VectorResult:
        """Scale this vector by a scalar value and return VectorSocket"""
        self._assert_output("scale")
        return self._vmath.scale(self.socket, scale).o.vector  # ty: ignore[invalid-explicit-return]

    def mul_add(self, multiplier: InputVector, addend: InputVector) -> VectorResult:
        """Multiply by *multiplier* and then add *addend*, per component. A float broadcasts to all components."""
        self._assert_output("mul_add")
        return self._vmath.multiply_add(self.socket, multiplier, addend).o.vector  # ty: ignore[invalid-explicit-return]

    def min(self, value: InputVector) -> VectorResult:
        """Per-component minimum of this vector and *value*."""
        self._assert_output("min")
        return self._vmath.minimum(self.socket, value).o.vector  # ty: ignore[invalid-explicit-return]

    def max(self, value: InputVector) -> VectorResult:
        """Per-component maximum of this vector and *value*."""
        self._assert_output("max")
        return self._vmath.maximum(self.socket, value).o.vector  # ty: ignore[invalid-explicit-return]

    def floor(self) -> VectorResult:
        """Round each component down to the nearest integer."""
        self._assert_output("floor")
        return self._vmath.floor(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def ceil(self) -> VectorResult:
        """Round each component up to the nearest integer."""
        self._assert_output("ceil")
        return self._vmath.ceil(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def round(self) -> VectorResult:
        """Round each component to the nearest integer."""
        self._assert_output("round")
        return self._vmath.round(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def fraction(self) -> VectorResult:
        """The fractional part of each component."""
        self._assert_output("fraction")
        return self._vmath.fraction(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def sign(self) -> VectorResult:
        """The sign of each component, either `-1`, `0` or `1`."""
        self._assert_output("sign")
        return self._vmath.sign(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def snap(self, increment: InputVector) -> VectorResult:
        """Round each component down to a multiple of *increment*."""
        self._assert_output("snap")
        return self._vmath.snap(self.socket, increment).o.vector  # ty: ignore[invalid-explicit-return]

    def wrap(self, min: InputVector, max: InputVector) -> VectorResult:
        """Wrap each component into the *[min, max]* range, repeating cyclically."""
        self._assert_output("wrap")
        # the node's second input is Max and its third Min
        return self._vmath.wrap(self.socket, vector_001=max, vector_002=min).o.vector  # ty: ignore[invalid-explicit-return]

    def sin(self) -> VectorResult:
        """The sine of each component."""
        self._assert_output("sin")
        return self._vmath.sine(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def cos(self) -> VectorResult:
        """The cosine of each component."""
        self._assert_output("cos")
        return self._vmath.cosine(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def tan(self) -> VectorResult:
        """The tangent of each component."""
        self._assert_output("tan")
        return self._vmath.tangent(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def faceforward(
        self, incident: InputVector, reference: InputVector
    ) -> VectorResult:
        """This vector if *incident* points against *reference*, otherwise its negation."""
        self._assert_output("faceforward")
        return self._vmath.faceforward(self.socket, incident, reference).o.vector  # ty: ignore[invalid-explicit-return]

    def refract(self, normal: InputVector, ior: InputFloat) -> VectorResult:
        """Refract this incident vector through a surface with *normal* and index of refraction *ior*."""
        self._assert_output("refract")
        return self._vmath.refract(self.socket, normal, ior).o.vector  # ty: ignore[invalid-explicit-return]

    def to_spherical(self) -> ResultSpherical[FloatResult]:
        """Convert to spherical coordinates `(r, phi, theta)`."""
        self._assert_output("to_spherical")
        from ..nodes.geometry import SeparateSpherical

        node = SeparateSpherical(self.socket)
        return ResultSpherical(node.o.r, node.o.phi, node.o.theta)  # ty: ignore[invalid-explicit-return]

    def to_cylindrical(self) -> ResultCylindrical[FloatResult]:
        """Convert to cylindrical coordinates `(r, phi, z)`."""
        self._assert_output("to_cylindrical")
        from ..nodes.geometry import SeparateCylindrical

        node = SeparateCylindrical(self.socket)
        return ResultCylindrical(node.o.r, node.o.phi, node.o.z)  # ty: ignore[invalid-explicit-return]

    def project_point(self, matrix: InputMatrix) -> VectorResult:
        """Project this point by *matrix*, dividing by the resulting w component."""
        self._assert_output("project_point")
        from ..nodes.geometry import ProjectPoint

        return ProjectPoint(self.socket, matrix).o.vector  # ty: ignore[invalid-explicit-return]

    def euler_to_rotation(self) -> RotationResult:
        """Read this vector as XYZ Euler angles and convert it to a rotation."""
        self._assert_output("euler_to_rotation")
        from ..nodes.geometry import EulerToRotation

        return EulerToRotation(self.socket).o.rotation  # ty: ignore[invalid-explicit-return]

    def length(self) -> FloatResult:
        """Get the length of this vector as a `FloatSocket`"""
        self._assert_output("length")
        return self._vmath.length(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def normalize(self) -> VectorResult:
        """Normalize this vector, making its length 1.0."""
        self._assert_output("normalize")
        return self._vmath.normalize(self.socket).o.vector  # ty: ignore[invalid-explicit-return]

    def cross(self, other: InputVector = (0.0, 0.0, 1.0)) -> VectorResult:
        """Cross product of this vector with *other*. Returns a vector perpendicular to both."""
        self._assert_output("cross")
        return self._vmath.cross_product(self.socket, other).o.vector  # ty: ignore[invalid-explicit-return]

    def distance(self, other: InputVector = (0.0, 0.0, 0.0)) -> FloatResult:
        """Euclidean distance between this vector and *other*, as a `FloatSocket`."""
        self._assert_output("distance")
        return self._vmath.distance(self.socket, other).o.value  # ty: ignore[invalid-explicit-return]

    def project(self, other: InputVector = (0.0, 0.0, 0.0)) -> VectorResult:
        """Project this vector onto *other*, as a `VectorSocket`."""
        self._assert_output("project")
        return self._vmath.project(self.socket, other).o.vector  # ty: ignore[invalid-explicit-return]

    def reflect(self, normal: InputVector = (0.0, 0.0, 1.0)) -> VectorResult:
        """Reflect this vector around *normal*, as a `VectorSocket`."""
        self._assert_output("reflect")
        return self._vmath.reflect(self.socket, normal).o.vector  # ty: ignore[invalid-explicit-return]

    def map_range(
        self,
        from_min: InputVector = (0.0, 0.0, 0.0),
        from_max: InputVector = (1.0, 1.0, 1.0),
        to_min: InputVector = (0.0, 0.0, 0.0),
        to_max: InputVector = (1.0, 1.0, 1.0),
        *,
        clamp: bool = True,
        interpolation_type: Literal[
            "LINEAR", "STEPPED", "SMOOTHSTEP", "SMOOTHERSTEP"
        ] = "LINEAR",
        steps: InputVector = (4.0, 4.0, 4.0),
    ) -> VectorResult:
        """Convenience method to remap a vector socket using the `MapRange.vector()` node with this socket as input"""
        self._assert_output("map_range")
        from ..nodes.geometry import MapRange

        node = MapRange.vector(self.socket, from_min, from_max, to_min, to_max)
        node.clamp = clamp
        node.interpolation_type = interpolation_type
        if interpolation_type == "STEPPED":
            kwargs = {"Steps_FLOAT3": steps}
            node._establish_links(**kwargs)
        return node.o.vector  # ty: ignore[invalid-explicit-return]\

    def align_rotation(
        self,
        rotation: InputRotation = None,
        factor: InputFloat = 1.0,
        *,
        axis: Literal["X", "Y", "Z"] = "Z",
        pivot_axis: Literal["AUTO", "X", "Y", "Z"] = "AUTO",
    ) -> RotationResult:
        """Orient the given rotation along the current vector. Uses `AlignRotationToVector` with this socket as the vector input."""
        from ..nodes.geometry import AlignRotationToVector

        return AlignRotationToVector(
            rotation=rotation,
            factor=factor,
            vector=self.socket,
            axis=axis,
            pivot_axis=pivot_axis,
        ).o.rotation  # ty: ignore[invalid-explicit-return]

    def rotate(
        self,
        rotation: InputRotation,
    ) -> VectorResult:
        "Rotate this vector by the given rotation. Uses `RotateVector` with this socket as the vector input."
        self._assert_output("rotate")
        from ..nodes.geometry import RotateVector

        return RotateVector(self.socket, rotation).o.vector  # ty: ignore[invalid-explicit-return]

    def transform(self, matrix: InputMatrix) -> VectorResult:
        """Transform this vector as a point by the given matrix.

        The matrix's translation applies; use :meth:`transform_direction`
        for a direction such as a normal or a velocity.
        """
        self._assert_output("transform")
        from ..nodes.geometry import TransformPoint

        return TransformPoint(self.socket, matrix).o.vector  # ty: ignore[invalid-explicit-return]

    def transform_direction(self, matrix: InputMatrix) -> VectorResult:
        """Transform this vector as a direction by the given matrix.

        Only the matrix's rotation and scale apply; its translation is
        ignored, as a direction (a normal, a velocity, gravity) has no
        position.
        """
        self._assert_output("transform_direction")
        from ..nodes.geometry import TransformDirection

        return TransformDirection(self.socket, matrix).o.direction  # ty: ignore[invalid-explicit-return]

    def __matmul__(self, other: InputVector) -> FloatResult:
        "Dot product with another vector, as numpy's ``a @ b`` for 1-D arrays."
        return self.dot(other)

    @overload
    def __rmatmul__(self, other: CombineTransform) -> VectorResult: ...
    @overload
    def __rmatmul__(self, other: MultiplyMatrices) -> VectorResult: ...
    @overload
    def __rmatmul__(self, other: CombineMatrix) -> VectorResult: ...
    @overload
    def __rmatmul__(self, other: MatrixSocket) -> VectorResult: ...
    @overload
    def __rmatmul__(self, other: tuple[float, float, float]) -> FloatResult: ...
    def __rmatmul__(
        self,
        other: CombineTransform
        | MultiplyMatrices
        | CombineMatrix
        | MatrixSocket
        | tuple[float, float, float],
    ) -> VectorResult | FloatResult:
        "Transform this vector by the given matrix, or dot it with another vector."
        from ..nodes.geometry import TransformPoint

        other_type = _output_socket_type(other)
        if other_type == "VECTOR" or (
            other_type is None and isinstance(other, Sized) and len(other) == 3
        ):
            return self.dot(other)
        return TransformPoint(self.socket, other).o.vector  # ty: ignore[invalid-argument-type, invalid-explicit-return]

    @overload
    def __getitem__(self, key: slice) -> list[FloatResult]: ...
    @overload
    def __getitem__(self, key: int) -> FloatResult: ...
    def __getitem__(self, key: int | slice) -> FloatResult | list[FloatResult]:
        if self.socket.is_output:
            node = self._separate()
            return [node.o.x, node.o.y, node.o.z][key]  # ty: ignore[invalid-explicit-return]

        else:
            node = self._combine()
            return [node.i.x, node.i.y, node.i.z][key]  # ty: ignore[invalid-explicit-return]

    def __iter__(self) -> Iterator[FloatResult]:
        if self.socket.is_output:
            node = self._separate()
            yield node.o.x  # ty: ignore[invalid-yield]
            yield node.o.y  # ty: ignore[invalid-yield]
            yield node.o.z  # ty: ignore[invalid-yield]
        else:
            node = self._combine()
            yield node.i.x  # ty: ignore[invalid-yield]
            yield node.i.y  # ty: ignore[invalid-yield]
            yield node.i.z  # ty: ignore[invalid-yield]

    def __len__(self) -> int:
        return 3

    def _dispatch_unary(self, operation: str) -> VectorResult:
        return _dispatch_vector_unary(self.socket, operation)  # ty: ignore[invalid-explicit-return]

    def _dispatch_math(
        self, other: Any, operation: str, reverse: bool = False
    ) -> VectorResult:
        return _dispatch_vector_math(self.socket, other, operation, reverse)  # ty: ignore[invalid-explicit-return]

    def _dispatch_floordiv(self, other: Any, reverse: bool = False) -> VectorResult:
        return _dispatch_vector_floordiv(self.socket, other, reverse)  # ty: ignore[invalid-explicit-return]

    def _dispatch_compare(
        self, other: Any, operation: str
    ) -> BooleanSocket | FloatSocket:
        return _dispatch_vector_compare(self, other, operation)

    if TYPE_CHECKING:

        def scale(self, scale: InputFloat) -> Self: ...
        def mul_add(self, multiplier: InputVector, addend: InputVector) -> Self: ...
        def min(self, value: InputVector) -> Self: ...
        def max(self, value: InputVector) -> Self: ...
        def floor(self) -> Self: ...
        def ceil(self) -> Self: ...
        def round(self) -> Self: ...
        def fraction(self) -> Self: ...
        def sign(self) -> Self: ...
        def snap(self, increment: InputVector) -> Self: ...
        def wrap(self, min: InputVector, max: InputVector) -> Self: ...
        def sin(self) -> Self: ...
        def cos(self) -> Self: ...
        def tan(self) -> Self: ...
        def faceforward(
            self, incident: InputVector, reference: InputVector
        ) -> Self: ...
        def refract(self, normal: InputVector, ior: InputFloat) -> Self: ...
        def project_point(self, matrix: InputMatrix) -> Self: ...
        def normalize(self) -> Self: ...
        def cross(self, other: InputVector) -> Self: ...
        def project(self, other: InputVector) -> Self: ...
        def reflect(self, normal: InputVector) -> Self: ...
        def map_range(self, *args: Any, **kwargs: Any) -> Self: ...
        def rotate(self, rotation: InputRotation) -> Self: ...
        def transform(self, matrix: InputMatrix) -> Self: ...
        def transform_direction(self, matrix: InputMatrix) -> Self: ...
        def _dispatch_unary(self, operation: str) -> Self: ...
        def _dispatch_math(
            self, other: Any, operation: str, reverse: bool = ...
        ) -> Self: ...
        def _dispatch_floordiv(self, other: Any, reverse: bool = ...) -> Self: ...
        def __add__(self, other: Any) -> Self: ...
        def __radd__(self, other: Any) -> Self: ...
        def __sub__(self, other: Any) -> Self: ...
        def __rsub__(self, other: Any) -> Self: ...
        def __mul__(self, other: Any) -> Self: ...
        def __rmul__(self, other: Any) -> Self: ...
        def __truediv__(self, other: Any) -> Self: ...
        def __rtruediv__(self, other: Any) -> Self: ...
        def __floordiv__(self, other: Any) -> Self: ...
        def __rfloordiv__(self, other: Any) -> Self: ...
        def __neg__(self) -> Self: ...
        def __abs__(self) -> Self: ...
        def __lt__(self, other: Any) -> BooleanSocket: ...
        def __gt__(self, other: Any) -> BooleanSocket: ...
        def __le__(self, other: Any) -> BooleanSocket: ...
        def __ge__(self, other: Any) -> BooleanSocket: ...


_COLOR_BLEND_TYPES: dict[str, Literal["ADD", "SUBTRACT", "MULTIPLY", "DIVIDE"]] = {
    "add": "ADD",
    "subtract": "SUBTRACT",
    "multiply": "MULTIPLY",
    "divide": "DIVIDE",
}


class _ColorMixin(_HashMixin, _BlurMixin, BaseSocket):
    """Color-specific properties (.r, .g, .b, .a)."""

    socket: NodeSocketColor

    def _separated_channel(
        self,
    ) -> geometry.SeparateColor | shader.SeparateColor | compositor.SeparateColor:
        assert self.socket.links is not None
        tree_type = self.tree.tree.bl_idname

        if tree_type == "ShaderNodeTree":
            from ..nodes.shader import SeparateColor

            sep = SeparateColor._find_or_create_linked(self.socket)
        elif tree_type == "CompositorNodeTree":
            from ..nodes.compositor import SeparateColor

            sep = SeparateColor._find_or_create_linked(self.socket)
        else:
            from ..nodes.geometry import SeparateColor

            sep = SeparateColor._find_or_create_linked(self.socket)

        return sep

    def _combine_color(
        self,
    ) -> shader.CombineColor | compositor.CombineColor | geometry.CombineColor:
        if self.tree.tree.bl_idname == "CompositorNodeTree":
            from ..nodes.compositor import CombineColor

            combine = CombineColor._find_or_create_linked(self.socket)
        elif self.tree.tree.bl_idname == "ShaderNodeTree":
            from ..nodes.shader import CombineColor

            combine = CombineColor._find_or_create_linked(self.socket)
        else:
            from ..nodes.geometry import CombineColor

            combine = CombineColor._find_or_create_linked(self.socket)
        assert combine.node.outputs is not None
        self.tree.link(combine.node.outputs[0], self.socket)
        return combine

    @property
    def r(self) -> FloatSocket:
        if self.socket.is_output:
            return self._separated_channel().o.red
        else:
            return self._combine_color().i.red

    @property
    def g(self) -> FloatSocket:
        if self.socket.is_output:
            return self._separated_channel().o.green
        else:
            return self._combine_color().i.green

    @property
    def b(self) -> FloatSocket:
        if self.socket.is_output:
            return self._separated_channel().o.blue
        else:
            return self._combine_color().i.blue

    @property
    def a(self) -> FloatSocket:
        from ..nodes import shader

        if self.socket.is_output:
            node = self._separated_channel()
            if isinstance(node, shader.SeparateColor):
                raise TypeError(
                    "Shader SeparateColor node doesn't have an alpha output"
                )

            return node.o.alpha
        else:
            node = self._combine_color()
            if isinstance(node, shader.CombineColor):
                raise TypeError("Shader CombineColor node doesn't have an alpha input")
            return node.i.alpha

    @property
    def default_value(self) -> list[float]:
        return list(self.socket.default_value)

    @default_value.setter
    def default_value(self, value: list[float]) -> None:
        self.socket.default_value = value

    @property
    def point(self) -> _EvaluateField[ColorSocket]:
        """BooleanSocket `point` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""

        return _EvaluateField(self.socket, "color", "point")

    @property
    def edge(self) -> _EvaluateField[ColorSocket]:
        """ColorSocket `edge` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "color", "edge")

    @property
    def face(self) -> _EvaluateField[ColorSocket]:
        """ColorSocket `face` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "color", "face")

    @property
    def corner(self) -> _EvaluateField[ColorSocket]:
        """ColorSocket `corner` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "color", "corner")

    @property
    def spline(self) -> _EvaluateField[ColorSocket]:
        """ColorSocket `spline` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "color", "spline")

    @property
    def instance(self) -> _EvaluateField[ColorSocket]:
        """ColorSocket `instance` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "color", "instance")

    @property
    def layer(self) -> _EvaluateField[ColorSocket]:
        """ColorSocket `layer` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "color", "layer")

    @overload
    def __getitem__(self, key: slice) -> list[FloatSocket]: ...
    @overload
    def __getitem__(self, key: int) -> FloatSocket: ...
    def __getitem__(self, key: int | slice) -> FloatSocket | list[FloatSocket]:
        if self._is_shader_tree:
            return [self.r, self.g, self.b][key]
        else:
            return [self.r, self.g, self.b, self.a][key]

    def __iter__(self) -> Iterator[FloatSocket]:
        yield self.r
        yield self.g
        yield self.b
        if not self._is_shader_tree:
            yield self.a

    def __len__(self) -> int:
        if self._is_shader_tree:
            return 3
        else:
            return 4

    def gamma(self, gamma: InputFloat) -> ColorSocket:
        """Apply a gamma correction, raising each RGB channel to the power *gamma*."""
        self._assert_output("gamma")
        from ..nodes.geometry import Gamma

        return Gamma(self.socket, gamma).o.color

    # + - * / between two colours use Mix Color, which keeps the alpha of the
    # left operand. With a scalar or vector operand, or for the operators Mix
    # has no blend mode for, colours behave like vectors and use Vector Math.

    def _dispatch_math(
        self, other: Any, operation: str, reverse: bool = False
    ) -> ColorSocket | VectorSocket:
        blend_type = _COLOR_BLEND_TYPES.get(operation)
        is_color = _output_socket_type(other) == "RGBA" or (
            isinstance(other, (list, tuple)) and len(other) == 4
        )
        if blend_type is None or not is_color:
            return _dispatch_vector_math(self.socket, other, operation, reverse)
        from ..nodes.geometry import Mix

        a, b = (other, self.socket) if reverse else (self.socket, other)
        return Mix(
            1.0, a_color=a, b_color=b, data_type="RGBA", blend_type=blend_type
        ).o.result_color

    def _dispatch_unary(self, operation: str) -> VectorSocket:
        return _dispatch_vector_unary(self.socket, operation)

    def _dispatch_floordiv(self, other: Any, reverse: bool = False) -> VectorSocket:
        return _dispatch_vector_floordiv(self.socket, other, reverse)

    def _dispatch_compare(
        self, other: Any, operation: str
    ) -> BooleanSocket | FloatSocket:
        return _dispatch_vector_compare(self, other, operation)


class _BooleanSwitchSocketFactory:
    def __init__(self, socket: NodeSocketBool):
        self._socket = socket
        from ..nodes.geometry import Switch

        self._switch = Switch

    def float(self, false: InputFloat = None, true: InputFloat = None) -> FloatSocket:
        return self._switch.float(self._socket, false, true).o.output

    def integer(
        self, false: InputInteger = None, true: InputInteger = None
    ) -> IntegerSocket:
        return self._switch.integer(self._socket, false, true).o.output

    def boolean(
        self, false: InputBoolean = None, true: InputBoolean = None
    ) -> BooleanSocket:
        return self._switch.boolean(self._socket, false, true).o.output

    def vector(
        self, false: InputVector = None, true: InputVector = None
    ) -> VectorSocket:
        return self._switch.vector(self._socket, false, true).o.output

    def color(self, false: InputColor = None, true: InputColor = None) -> ColorSocket:
        return self._switch.color(self._socket, false, true).o.output

    def rotation(
        self, false: InputRotation = None, true: InputRotation = None
    ) -> RotationSocket:
        return self._switch.rotation(self._socket, false, true).o.output

    def matrix(
        self, false: InputMatrix = None, true: InputMatrix = None
    ) -> MatrixSocket:
        return self._switch.matrix(self._socket, false, true).o.output

    def string(
        self, false: InputString = None, true: InputString = None
    ) -> StringSocket:
        return self._switch.string(self._socket, false, true).o.output

    def menu(self, false: InputMenu = None, true: InputMenu = None) -> MenuSocket:
        return self._switch.menu(self._socket, false, true).o.output

    def object(
        self, false: InputObject = None, true: InputObject = None
    ) -> ObjectSocket:
        return self._switch.object(self._socket, false, true).o.output

    def image(self, false: InputImage = None, true: InputImage = None) -> ImageSocket:
        return self._switch.image(self._socket, false, true).o.output

    def geometry(
        self, false: InputGeometry = None, true: InputGeometry = None
    ) -> GeometrySocket:
        return self._switch.geometry(self._socket, false, true).o.output

    def collection(
        self, false: InputCollection = None, true: InputCollection = None
    ) -> CollectionSocket:
        return self._switch.collection(self._socket, false, true).o.output

    def material(
        self, false: InputMaterial = None, true: InputMaterial = None
    ) -> MaterialSocket:
        return self._switch.material(self._socket, false, true).o.output

    def bundle(
        self, false: InputBundle = None, true: InputBundle = None
    ) -> BundleSocket:
        return self._switch.bundle(self._socket, false, true).o.output

    def closure(
        self, false: InputClosure = None, true: InputClosure = None
    ) -> ClosureSocket:
        return self._switch.closure(self._socket, false, true).o.output

    def font(self, false: InputFont = None, true: InputFont = None) -> FontSocket:
        return self._switch.font(self._socket, false, true).o.output

    def sound(self, false: InputSound = None, true: InputSound = None) -> SoundSocket:
        return self._switch.sound(self._socket, false, true).o.output


class _BooleanMixin(BaseSocket):
    """Boolean-specific operator overrides — routes directly through BooleanMath."""

    socket: NodeSocketBool

    def __or__(self, other: Any) -> Self:
        self._assert_output("|")
        from ..nodes.geometry.converter import BooleanMath

        return BooleanMath.l_or(self.socket, other).o.boolean  # ty: ignore[invalid-explicit-return]

    def __and__(self, other: Any) -> Self:
        self._assert_output("&")
        from ..nodes.geometry.converter import BooleanMath

        return BooleanMath.l_and(self.socket, other).o.boolean  # ty: ignore[invalid-explicit-return]

    def __xor__(self, other: Any) -> Self:
        self._assert_output("^")
        from ..nodes.geometry.converter import BooleanMath

        return BooleanMath.not_equal(self.socket, other).o.boolean  # ty: ignore[invalid-explicit-return]

    def __invert__(self) -> Self:
        self._assert_output("~")
        from ..nodes.geometry.converter import BooleanMath

        return BooleanMath.l_not(self.socket).o.boolean  # ty: ignore[invalid-explicit-return]

    @property
    def switch(self) -> _BooleanSwitchSocketFactory:
        "Creat a Switch node with this boolean as the `switch` input."
        self._assert_output("switch")
        return _BooleanSwitchSocketFactory(self.socket)


class _RotationMixin[
    FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList),
    VectorResult: (VectorSocket, VectorSocketGrid, VectorSocketList),
](_HashMixin, BaseSocket):
    """Rotation-specific methods."""

    socket: NodeSocketRotation

    def invert(self) -> Self:
        "Invert the rotation of the socket."
        self._assert_output("invert")
        from ..nodes.geometry import InvertRotation

        return InvertRotation._find_or_create_linked(self.socket).o.rotation  # ty: ignore[invalid-explicit-return]

    def rotate(
        self,
        rotation: InputRotation,
        rotation_space: Literal["GLOBAL", "LOCAL"] = "GLOBAL",
    ) -> Self:
        """Rotate this rotation by the given rotation in the specified rotation space.

        ``"GLOBAL"`` applies *rotation* after this one; ``"LOCAL"`` applies it
        first, matching matrix order: ``r1.rotate(r2, rotation_space="LOCAL")``
        is ``r1 @ r2``.
        """
        self._assert_output("rotate")
        from ..nodes.geometry import RotateRotation

        return RotateRotation(
            self.socket, rotation, rotation_space=rotation_space
        ).o.rotation  # ty: ignore[invalid-explicit-return]

    @overload
    def __matmul__(self, other: VectorSocket) -> VectorResult: ...
    @overload
    def __matmul__(self, other: InputRotation) -> Self: ...
    def __matmul__(self, other: Any) -> Self | VectorResult:
        """``r1 @ r2`` composes rotations (``r2`` applied first), as matrices do;
        ``r @ v`` rotates the vector."""
        if _output_socket_type(other) == "VECTOR":
            from ..nodes.geometry import RotateVector

            return RotateVector(other, self.socket).o.vector  # ty: ignore[invalid-explicit-return]
        return self.rotate(other, rotation_space="LOCAL")

    def to_euler(self) -> VectorResult:
        "Convert the rotation to an XYZ euler rotation and return `VectorSocket`."
        self._assert_output("to_euler")
        from ..nodes.geometry.converter import RotationToEuler

        return RotationToEuler._find_or_create_linked(self.socket).o.euler  # ty: ignore[invalid-explicit-return]

    def to_quaternion(self) -> ResultQuaternionComponents[FloatResult]:
        "Decompose the rotation into quaternion components `(w, x, y, z)`."
        self._assert_output("to_quaternion")
        from ..nodes.geometry import RotationToQuaternion

        o = RotationToQuaternion._find_or_create_linked(self.socket).o
        return ResultQuaternionComponents(o.w, o.x, o.y, o.z)  # ty: ignore[invalid-explicit-return]

    def to_axis_angle(self) -> ResultAxisAngle[FloatResult, VectorResult]:
        "Decompose the rotation into axis-angle components `(axis, angle)`."
        self._assert_output("to_axis_angle")
        from ..nodes.geometry import RotationToAxisAngle

        o = RotationToAxisAngle(self.socket).o
        return ResultAxisAngle(o.axis, o.angle)  # ty: ignore[invalid-explicit-return]

    def align_to_vector(
        self,
        vector: InputVector = (0.0, 0.0, 1.0),
        factor: InputFloat = 1.0,
        *,
        axis: Literal["X", "Y", "Z"] = "Z",
        pivot_axis: Literal["AUTO", "X", "Y", "Z"] = "AUTO",
    ) -> Self:
        "Align the specified axis of this rotation to the given vector. Uses `AlignRotationToVector` with this socket as the rotation input."
        self._assert_output("align_to_vector")
        from ..nodes.geometry import AlignRotationToVector

        return AlignRotationToVector(
            rotation=self.socket,
            factor=factor,
            vector=vector,
            axis=axis,
            pivot_axis=pivot_axis,
        ).o.rotation  # ty: ignore[invalid-explicit-return]


class _FloatMixDataTypeFactory:
    """Factory for typed Mix nodes driven by a float factor socket.

    Access via ``FloatSocket.mix``. Each method creates a ``Mix`` node using
    this socket as the factor and returns the corresponding output socket.
    """

    def __init__(self, socket: NodeSocket):
        self._socket = socket
        from ..nodes.geometry import Mix

        self._mix = Mix

    def float(self, a: InputFloat, b: InputFloat) -> FloatSocket:
        "Mix two float values, returning a ``FloatSocket``."
        return self._mix.float(self._socket, a, b).o.result_float

    def vector(self, a: InputVector, b: InputVector) -> VectorSocket:
        "Mix two vectors, returning a ``VectorSocket``."
        return self._mix.vector(self._socket, a, b).o.result_vector

    def color(self, a: InputColor, b: InputColor) -> ColorSocket:
        "Mix two colors, returning a ``ColorSocket``."
        return self._mix.color(self._socket, a, b).o.result_color

    def rotation(self, a: InputRotation, b: InputRotation) -> RotationSocket:
        "Mix two rotations, returning a ``RotationSocket``."
        return self._mix.rotation(self._socket, a, b).o.result_rotation


class _FloatMixin[IntegerResult: (IntegerSocket, IntegerSocketGrid, IntegerSocketList)](
    _HashMixin, _BlurMixin, BaseSocket
):
    """Float-specific properties (.x, .y, .z) and dispatch."""

    socket: NodeSocketFloat

    @property
    def _math(self) -> type[Math]:
        from ..nodes.geometry import Math

        return Math

    @property
    def mix(self) -> _FloatMixDataTypeFactory:
        "Create a ``Mix`` node using this socket as the factor."
        self._assert_output("mix")
        return _FloatMixDataTypeFactory(self.socket)

    def map_range(
        self,
        from_min: InputFloat = 0.0,
        from_max: InputFloat = 1.0,
        to_min: InputFloat = 0.0,
        to_max: InputFloat = 1.0,
        *,
        clamp: bool = True,
        interpolation_type: Literal[
            "LINEAR", "STEPPED", "SMOOTHSTEP", "SMOOTHERSTEP"
        ] = "LINEAR",
        steps: InputFloat = 4.0,
    ) -> Self:
        """Remap the values on the float socket using the MapRange node."""
        self._assert_output("map_range")
        from ..nodes.geometry import MapRange

        node = MapRange.float(self.socket, from_min, from_max, to_min, to_max)
        node.clamp = clamp
        node.interpolation_type = interpolation_type
        if interpolation_type == "STEPPED":
            node._establish_links(steps=steps)
        return node.o.result  # ty: ignore[invalid-explicit-return]

    def clamp(self, min: InputFloat = 0.0, max: InputFloat = 1.0) -> Self:
        """Clamp the value to *[min, max]*. Defaults to the unit interval ``[0, 1]``."""
        self._assert_output("clamp")
        from ..nodes.geometry import Clamp

        return Clamp.min_max(self.socket, min, max).o.result  # ty: ignore[invalid-explicit-return]

    def min(self, value: InputFloat) -> Self:
        """Create Math with operation 'Minimum'. The minimum from self and value"""
        self._assert_output("min")
        return self._math.minimum(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def max(self, value: InputFloat) -> Self:
        """Create Math with operation 'Maximum'. The maximum from self and value"""
        self._assert_output("max")
        return self._math.maximum(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def smooth_min(self, value: InputFloat, distance: InputFloat) -> Self:
        """The minimum of self and *value*, blended smoothly over *distance*."""
        self._assert_output("smooth_min")
        return self._math.smooth_minimum(self.socket, value, distance).o.value  # ty: ignore[invalid-explicit-return]

    def smooth_max(self, value: InputFloat, distance: InputFloat) -> Self:
        """The maximum of self and *value*, blended smoothly over *distance*."""
        self._assert_output("smooth_max")
        return self._math.smooth_maximum(self.socket, value, distance).o.value  # ty: ignore[invalid-explicit-return]

    def inverse_sqrt(self) -> Self:
        """Return `1 / sqrt(self)`."""
        self._assert_output("inverse_sqrt")
        return self._math.inverse_square_root(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def is_close(
        self, other: InputFloat, epsilon: InputFloat = 0.0001
    ) -> BooleanSocket:
        """Whether self and *other* differ by at most *epsilon*."""
        self._assert_output("is_close")
        from ..nodes.geometry import Compare

        return Compare.float.equal(self.socket, other, epsilon=epsilon).o.result

    def sin(self) -> Self:
        "Create a Math node with operation 'Sine'. The sine of self"
        self._assert_output("sin")
        return self._math.sine(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def cos(self) -> Self:
        "Create a Math node with operation 'Cosine'. The cosine of self"
        self._assert_output("cos")
        return self._math.cosine(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def tan(self) -> Self:
        "Create a Math node with operation 'Tangent'. The tangent of self"
        self._assert_output("tan")
        return self._math.tangent(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def asin(self) -> Self:
        "Create a Math node with operation 'ArcSine'. The arcsine of self"
        self._assert_output("asin")
        return self._math.arcsine(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def acos(self) -> Self:
        "Create a Math node with operation 'ArcCosine'. The arccosine of self"
        self._assert_output("acos")
        return self._math.arccosine(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def atan(self) -> Self:
        "Create a Math node with operation 'ArcTangent'. The arctangent of self"
        self._assert_output("atan")
        return self._math.arctangent(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def sinh(self) -> Self:
        "Create a Math node with operation 'Hyperbolic Sine'. The hyperbolic sine of self"
        self._assert_output("sinh")
        return self._math.hyperbolic_sine(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def cosh(self) -> Self:
        "Create a Math node with operation 'Hyperbolic Cosine'. The hyperbolic cosine of self"
        self._assert_output("cosh")
        return self._math.hyperbolic_cosine(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def tanh(self) -> Self:
        "Create a Math node with operation 'Hyperbolic Tangent'. The hyperbolic tangent of self"
        self._assert_output("tanh")
        return self._math.hyperbolic_tangent(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def exp(self) -> Self:
        "Create a Math node with operation 'Exponent'. The exponent of self"
        self._assert_output("exp")
        return self._math.exponent(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def snap(self, increment: InputFloat = 0.5) -> Self:
        "Create a Math node with operation 'Snap'. The snap of self"
        self._assert_output("snap")
        return self._math.snap(self.socket, increment).o.value  # ty: ignore[invalid-explicit-return]

    def atan2(self, value: InputFloat = 0.5) -> Self:
        "Create a Math node with operation 'ArcTan2'. The arctangent of self"
        self._assert_output("atan2")
        return self._math.arctan2(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def sqrt(self) -> Self:
        """Return the square root of this value."""
        self._assert_output("sqrt")
        return self._math.square_root(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def power(self, exponent: InputFloat = 2.0) -> Self:
        """Raise this value to *exponent*."""
        self._assert_output("power")
        return self._math.power(self.socket, exponent).o.value  # ty: ignore[invalid-explicit-return]

    def log(self, base: InputFloat = math.e) -> Self:
        """Return the logarithm of this value to *base*, the natural logarithm
        by default (as ``math.log``)."""
        self._assert_output("log")
        return self._math.logarithm(self.socket, base).o.value  # ty: ignore[invalid-explicit-return]

    def floor(self) -> Self:
        """Round down to the nearest integer."""
        self._assert_output("floor")
        return self._math.floor(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def ceil(self) -> Self:
        """Round up to the nearest integer."""
        self._assert_output("ceil")
        return self._math.ceil(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def truncate(self) -> Self:
        """The integer part of of the value, removing fractional digits"""
        self._assert_output("truncate")
        return self._math.truncate(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def fraction(self) -> Self:
        """The fractional part of the vlaue"""
        self._assert_output("fraction")
        return self._math.fraction(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def round(self) -> Self:
        """Round to the nearest integer."""
        self._assert_output("round")
        return self._math.round(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def ping_pong(self, value: InputFloat = 1.0) -> Self:
        """Input ping-pongs between 0 and *value*."""
        self._assert_output("ping_pong")
        return self._math.ping_pong(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def modulo(self, divisor: InputFloat) -> Self:
        """Floored modulo — remainder after dividing by *divisor*, always non-negative."""
        self._assert_output("modulo")
        return self._math.floored_modulo(self.socket, divisor).o.value  # ty: ignore[invalid-explicit-return]

    def abs(self) -> Self:
        """Absolute value of the input"""
        self._assert_output("abs")
        return self._math.absolute(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def wrap(self, min: InputFloat = 0.0, max: InputFloat = 1.0) -> Self:
        """Wrap the value into the *[min, max]* range, repeating cyclically."""
        self._assert_output("wrap")
        # the wrap method has different order of arguments with max being first
        # compared to other nodes that are defined.
        return self._math.wrap(self.socket, value_001=max, value_002=min).o.value  # ty: ignore[invalid-explicit-return]

    def mul_add(self, multiplier: InputFloat = 0.5, addend: InputFloat = 0.5) -> Self:
        """Multiply and then add a value. More efficient as it is a single CPU instruction."""
        self._assert_output("mul_add")
        return self._math.multiply_add(self.socket, multiplier, addend).o.value  # ty: ignore[invalid-explicit-return]

    def to_radians(self) -> Self:
        """Convert degrees to radians."""
        self._assert_output("to_radians")
        return self._math.to_radians(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def to_degrees(self) -> Self:
        """Convert radians to degrees."""
        self._assert_output("to_degrees")
        return self._math.to_degrees(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def sign(self) -> Self:
        "Return the sign of the FloatSocket, eithe `-1`, `0` or `1`."
        self._assert_output("sign")
        return self._math.sign(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def negate(self) -> Self:
        "Negate the `FloatSocket` by multiplying the value by `-1`."
        self._assert_output("negate")
        return self._math.multiply(self.socket, -1).o.value  # ty: ignore[invalid-explicit-return]


class _IntegerMixin[FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList)](
    _HashMixin, _BlurMixin, BaseSocket
):
    """Integer-specific dispatch — uses IntegerMath in geometry trees."""

    socket: NodeSocketInt
    tree: TreeBuilder[Any]
    _tree: TreeBuilder[Any]

    @property
    def _imath(self) -> type[IntegerMath]:
        from ..nodes.geometry import IntegerMath

        return IntegerMath

    def clamp(self, min: InputInteger = 0, max: InputInteger = 1) -> Self:
        """Clamp the value to *[min, max]*. There isn't a built-in node for this, so it uses .max().min()"""
        self._assert_output("clamp")
        return self.max(min).min(max)

    def min(self, value: InputInteger) -> Self:
        """Create IntegerMath with operation 'Minimum'. The minimum from self and value"""
        self._assert_output("min")
        return self._imath.minimum(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def max(self, value: InputInteger) -> Self:
        """Create IntegerMath with operation 'Maximum'. The maximum from self and value"""
        self._assert_output("max")
        return self._imath.maximum(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def divide_round(self, divisor: InputInteger) -> Self:
        """Divide by *divisor*, rounding to the nearest integer."""
        self._assert_output("divide_round")
        return self._imath.divide_round(self.socket, divisor).o.value  # ty: ignore[invalid-explicit-return]

    def divide_ceiling(self, divisor: InputInteger) -> Self:
        """Divide by *divisor*, rounding up."""
        self._assert_output("divide_ceiling")
        return self._imath.divide_ceiling(self.socket, divisor).o.value  # ty: ignore[invalid-explicit-return]

    def gcd(self, value: InputInteger) -> Self:
        """Greatest common divisor of self and *value*."""
        self._assert_output("gcd")
        return self._imath.greatest_common_divisor(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def lcm(self, value: InputInteger) -> Self:
        """Least common multiple of self and *value*."""
        self._assert_output("lcm")
        return self._imath.least_common_multiple(self.socket, value).o.value  # ty: ignore[invalid-explicit-return]

    def shift(self, amount: InputInteger) -> Self:
        """Shift the bits left by *amount*, or right when *amount* is negative.

        Right shifts are logical, filling with zeros, so a negative value
        turns positive, unlike Python's ``>>``.
        """
        self._assert_output("shift")
        from ..nodes.geometry import BitMath

        return BitMath.shift(self.socket, amount).o.value  # ty: ignore[invalid-explicit-return]

    def rotate(self, amount: InputInteger) -> Self:
        """Rotate the 32 bits left by *amount*, or right when *amount* is negative;
        bits shifted off one end come back at the other."""
        self._assert_output("rotate")
        from ..nodes.geometry import BitMath

        return BitMath.rotate(self.socket, amount).o.value  # ty: ignore[invalid-explicit-return]

    def to_float(self) -> FloatResult:
        """Convert to a float with an Implicit Conversion node."""
        self._assert_output("to_float")
        from ..nodes.geometry import ImplicitConversion

        return ImplicitConversion.float(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def modulo(self, divisor: InputInteger) -> Self:
        """Floored modulo — remainder after dividing by *divisor*, with the sign of *divisor*."""
        self._assert_output("modulo")
        return self._imath.floored_modulo(self.socket, divisor).o.value  # ty: ignore[invalid-explicit-return]

    def abs(self) -> Self:
        """Return the absolute value of the IntegerSocket."""
        self._assert_output("abs")
        return self._imath.absolute(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def sign(self) -> Self:
        "Return the sign of the IntegerSocket, either `-1`, `0`, or `1`."
        self._assert_output("sign")
        return self._imath.sign(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def negate(self) -> Self:
        """Negate the IntegerSocket value. Positive becomes negative, negative becomes positive."""
        self._assert_output("negate")
        return self._imath.negate(self.socket).o.value  # ty: ignore[invalid-explicit-return]

    def mul_add(self, multiplier: InputInteger = 0, addend: InputInteger = 0) -> Self:
        "Multiply and then add a value. More efficient as it is a single CPU instruction."
        self._assert_output("mul_add")
        return self._imath.multiply_add(self.socket, multiplier, addend).o.value  # ty: ignore[invalid-explicit-return]

    def power(self, exponent: InputInteger = 2) -> Self:
        """Raise this value to *exponent*."""
        self._assert_output("power")
        return self._imath.power(self.socket, exponent).o.value  # ty: ignore[invalid-explicit-return]

    @staticmethod
    def _is_integer_socket(value: Any) -> bool:
        socket = getattr(
            value, "socket", getattr(value, "_default_output_socket", None)
        )
        return isinstance(socket, NodeSocket) and socket.type == "INT"

    def _other_is_integer(self, other: Any) -> bool:
        return isinstance(other, int) or self._is_integer_socket(other)

    def _dispatch_math(
        self, other: Any, operation: str, reverse: bool = False
    ) -> Self | FloatResult:
        # ``/`` is true division, as in Python; ``//`` is the integer one
        if (
            self._is_geometry_tree
            and self._other_is_integer(other)
            and operation != "divide"
        ):
            from ..nodes.geometry.converter import IntegerMath

            values = (self.socket, other) if not reverse else (other, self.socket)
            # floored, like Python's % and the float path
            if operation == "modulo":
                operation = "floored_modulo"
            return getattr(IntegerMath, operation)(*values).o.value
        return Socket._dispatch_math(cast("Socket", self), other, operation, reverse)  # ty: ignore[invalid-explicit-return]

    def _dispatch_unary(self, operation: str) -> Self | FloatResult:
        if self._is_geometry_tree:
            from ..nodes.geometry.converter import IntegerMath

            if operation == "negate":
                return IntegerMath.negate(self.socket).o.value  # ty: ignore[invalid-explicit-return]
            elif operation == "absolute":
                return IntegerMath.absolute(self.socket).o.value  # ty: ignore[invalid-explicit-return]
        return Socket._dispatch_unary(cast("Socket", self), operation)  # ty: ignore[invalid-explicit-return]

    def _dispatch_floordiv(
        self, other: Any, reverse: bool = False
    ) -> Self | FloatResult:
        if self._is_geometry_tree and self._other_is_integer(other):
            from ..nodes.geometry.converter import IntegerMath

            values = (self.socket, other) if not reverse else (other, self.socket)
            return IntegerMath.divide_floor(*values).o.value  # ty: ignore[invalid-explicit-return]
        return Socket._dispatch_floordiv(cast("Socket", self), other, reverse)  # ty: ignore[invalid-explicit-return]

    def _dispatch_compare(
        self, other: Any, operation: str
    ) -> BooleanSocket | FloatSocket:
        if self._is_geometry_tree:
            from ..nodes.geometry.manual import Compare

            return getattr(Compare.integer, operation)(self.socket, other).o.result
        return Socket._dispatch_compare(cast("Socket", self), other, operation)

    if TYPE_CHECKING:

        def __add__(self, other: Any) -> Self: ...
        def __radd__(self, other: Any) -> Self: ...
        def __sub__(self, other: Any) -> Self: ...
        def __rsub__(self, other: Any) -> Self: ...
        def __mul__(self, other: Any) -> Self: ...
        def __rmul__(self, other: Any) -> Self: ...
        def __truediv__(self, other: Any) -> Self: ...
        def __rtruediv__(self, other: Any) -> Self: ...
        def __floordiv__(self, other: Any) -> Self: ...
        def __rfloordiv__(self, other: Any) -> Self: ...
        def __neg__(self) -> Self: ...
        def __abs__(self) -> Self: ...
        def __lt__(self, other: Any) -> BooleanSocket: ...
        def __gt__(self, other: Any) -> BooleanSocket: ...
        def __le__(self, other: Any) -> BooleanSocket: ...
        def __ge__(self, other: Any) -> BooleanSocket: ...


class _StringMixin[
    StringResult: (StringSocket, StringSocketList),
    BooleanResult: (BooleanSocket, BooleanSocketGrid, BooleanSocketList),
    IntegerResult: (IntegerSocket, IntegerSocketGrid, IntegerSocketList),
](_HashMixin, BaseSocket):
    """String-specific methods (match, slice, join, etc.)."""

    socket: NodeSocketString

    @property
    def _match(self) -> type[MatchString]:
        from ..nodes.geometry import MatchString

        return MatchString

    def starts_with(self, search: InputString) -> BooleanResult:
        "Create a MatchString[Starts With], return the result as a `BooleanSocket`."
        self._assert_output("starts_with")
        return self._match(self.socket, "Starts With", search).o.result  # ty: ignore[invalid-explicit-return]

    def ends_with(self, search: InputString) -> BooleanResult:
        "Create a MatchString[Ends With], return the result as a `BooleanSocket`."
        self._assert_output("ends_with")
        return self._match(self.socket, "Ends With", search).o.result  # ty: ignore[invalid-explicit-return]

    def contains(self, search: InputString) -> BooleanResult:
        "Create a MatchString[Contains], return the result as a `BooleanSocket`."
        self._assert_output("contains")
        return self._match(self.socket, "Contains", search).o.result  # ty: ignore[invalid-explicit-return]

    def slice(
        self, position: InputInteger = 0, length: InputInteger = 0
    ) -> StringResult:
        "Slice a given string from a starting position for a given length."
        self._assert_output("slice")
        from ..nodes.geometry import SliceString

        return SliceString(self.socket, position, length).o.string  # ty: ignore[invalid-explicit-return]

    def format(
        self, items: Mapping[str, InputString | InputInteger | InputFloat]
    ) -> StringResult:
        "Format a given string with the key-value items."
        self._assert_output("format")
        from ..nodes.geometry import FormatString

        return FormatString(self.socket, items).o.string  # ty: ignore[invalid-explicit-return]

    def replace(self, find: InputString, replace: InputString) -> StringResult:
        "Replace every match of the string with the replacement string"
        self._assert_output("replace")
        from ..nodes.geometry import ReplaceString

        return ReplaceString(self.socket, find, replace).o.string  # ty: ignore[invalid-explicit-return]

    def reverse(self) -> StringResult:
        "Reverse the string."
        self._assert_output("reverse")
        from ..nodes.geometry import ReverseString

        return ReverseString(self.socket).o.string  # ty: ignore[invalid-explicit-return]

    def length(self) -> IntegerResult:
        "Compute the length of a string and return as `IntegerSocket`."
        self._assert_output("length")
        from ..nodes.geometry import StringLength

        return StringLength(self.socket).o.length  # ty: ignore[invalid-explicit-return]

    def find(self, search: InputString) -> ResultStringFind[IntegerResult]:
        "Find where in a string a pattern occurs. Returns `(first_found, count)`."
        self._assert_output("find")
        from ..nodes.geometry import FindInString

        o = FindInString(self.socket, search).o
        return ResultStringFind(o.first_found, o.count)  # ty: ignore[invalid-explicit-return]

    def uppercase(self) -> StringResult:
        "Convert the string to uppercase and return as `StringSocket`."
        self._assert_output("uppercase")
        from ..nodes.geometry import SetStringCase

        return SetStringCase(self.socket, case="Uppercase").o.string  # ty: ignore[invalid-explicit-return]

    def lowercase(self) -> StringResult:
        "Convert the string to lowercase and return as `StringSocket`."
        self._assert_output("lowercase")
        from ..nodes.geometry import SetStringCase

        return SetStringCase(self.socket, case="Lowercase").o.string  # ty: ignore[invalid-explicit-return]

    def trim(
        self,
        characters: InputString = "",
        whitespace: InputBoolean = True,
        start: InputBoolean = True,
        end: InputBoolean = True,
    ) -> StringResult:
        "Trim the string and return as `StringSocket`."
        self._assert_output("trim")
        from ..nodes.geometry import TrimString

        return TrimString(
            self.socket,
            characters=characters,
            whitespace=whitespace,
            start=start,
            end=end,
        ).o.string  # ty: ignore[invalid-explicit-return]


class _MatrixMixin[
    VectorResult: (VectorSocket, VectorSocketGrid, VectorSocketList),
    RotationResult: (RotationSocket, RotationSocketList),
    FloatResult: (FloatSocket, FloatSocketGrid, FloatSocketList),
    MatrixResult: (MatrixSocket, MatrixSocketList),
](_HashMixin, BaseSocket):
    """Matrix-specific properties (.translation, .rotation, .scale) via SeparateTransform."""

    socket: NodeSocketMatrix

    @property
    def translation(self) -> VectorResult:
        """Get the translation component of the matrix, via [`~nodebpy.nodes.geometry.converter.SeparateTransform`]."""
        self._assert_output("translation")
        from ..nodes.geometry.converter import SeparateTransform

        return SeparateTransform._find_or_create_linked(self.socket).o.translation  # ty: ignore[invalid-explicit-return]

    @property
    def rotation(self) -> RotationResult:
        """Get the rotation component of the matrix, via [`~nodebpy.nodes.geometry.converter.SeparateTransform`]."""
        self._assert_output("rotation")
        from ..nodes.geometry.converter import SeparateTransform

        return SeparateTransform._find_or_create_linked(self.socket).o.rotation  # ty: ignore[invalid-explicit-return]

    @property
    def scale(self) -> VectorResult:
        """Get the scale component of the matrix, via [`~nodebpy.nodes.geometry.converter.SeparateTransform`]."""
        self._assert_output("scale")
        from ..nodes.geometry.converter import SeparateTransform

        return SeparateTransform._find_or_create_linked(self.socket).o.scale  # ty: ignore[invalid-explicit-return]

    def determinant(self) -> FloatResult:
        """Compute the determinant of a matrix input and return as a `FloatSocket`."""
        self._assert_output("determinant")
        from ..nodes.geometry import MatrixDeterminant

        return MatrixDeterminant._find_or_create_linked(self.socket).o.determinant  # ty: ignore[invalid-explicit-return]

    def invert(self) -> Self:
        """Invert the `MatrixSocet` and return a `MatrixSocket`."""
        self._assert_output("invert")
        from ..nodes.geometry import InvertMatrix

        return InvertMatrix._find_or_create_linked(self.socket).o.matrix  # ty: ignore[invalid-explicit-return]

    def transpose(self) -> Self:
        """Transpose the `MatrixSocket` and return a `MatrixSocket`."""
        self._assert_output("transpose")
        from ..nodes.geometry import TransposeMatrix

        return TransposeMatrix._find_or_create_linked(self.socket).o.matrix  # ty: ignore[invalid-explicit-return]

    @property
    def T(self) -> Self:
        """Transpose of the matrix, as numpy's ``a.T``."""
        return self.transpose()

    def __pow__(self, other: Literal[-1]) -> Self:
        """``m ** -1`` is the inverse of the matrix."""
        if isinstance(other, int) and other == -1:
            return self.invert()
        raise TypeError("only matrix ** -1 (the inverse) is supported")

    def svd(self) -> ResultMatrixSVD[MatrixResult, VectorResult]:
        """Decompose the matrix via SVD. Returns `(u, s, v)`."""
        self._assert_output("svd")
        from ..nodes.geometry import MatrixSVD

        o = MatrixSVD(self.socket).o
        return ResultMatrixSVD(o.u, o.s, o.v)  # ty: ignore[invalid-explicit-return]

    @staticmethod
    def _cast_to_matrix(value) -> MatrixSocket:
        from ..nodes.geometry.converter import CombineMatrix

        if hasattr(value, "shape") and value.shape == (4, 4):
            return CombineMatrix(*value.ravel()).o.matrix
        else:
            return value

    @overload
    def __matmul__(self, other: MatrixSocket) -> MatrixResult: ...
    @overload
    def __matmul__(self, other: CombineTransform) -> MatrixResult: ...
    @overload
    def __matmul__(self, other: RotationSocket) -> RotationResult: ...
    @overload
    def __matmul__(self, other: Position) -> VectorResult: ...
    @overload
    def __matmul__(self, other: VectorSocket) -> VectorResult: ...
    @overload
    def __matmul__(self, other: Vector) -> VectorResult: ...
    def __matmul__(self, other: Any) -> Self | VectorResult:
        from ..nodes.geometry.converter import MultiplyMatrices, TransformPoint

        other = self._cast_to_matrix(other)
        socket = self._default_output_socket

        if socket.type == "MATRIX" and _output_socket_type(other) == "VECTOR":
            return TransformPoint(other, socket).o.vector  # ty: ignore[invalid-explicit-return]

        return MultiplyMatrices(socket, other).o.matrix  # ty: ignore[invalid-explicit-return]

    def __rmatmul__(self, other: Any) -> Self:
        from ..nodes.geometry.converter import MultiplyMatrices, TransformPoint

        other = self._cast_to_matrix(other)
        socket = self._default_output_socket

        if socket.type == "VECTOR" and _output_socket_type(other) == "MATRIX":
            return TransformPoint(socket, other).o.vector  # ty: ignore[invalid-explicit-return]

        return MultiplyMatrices(other, socket).o.matrix  # ty: ignore[invalid-explicit-return]


# ---------------------------------------------------------------------------
# Structural mixins (lists, default values, type conversions)
# ---------------------------------------------------------------------------


class _ListMixin[T](Socket):
    """Generic list mixin for socket lists."""

    def list_length(self) -> IntegerSocket:
        """Get the length of the list."""
        from ..nodes.geometry import ListLength

        return ListLength(self.socket, data_type=self._socket_dtype).o.length  # ty: ignore[invalid-argument-type]

    @overload
    def get(self, index: InputIntegerList) -> Self: ...

    @overload
    def get(self, index: InputInteger) -> T: ...

    def get(self, index: InputInteger | InputIntegerList) -> T | Self:
        """Get the item at the given index from the list."""
        from ..nodes.geometry import GetListItem

        return GetListItem(
            list=self.socket,
            index=index,
            socket_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.value

    def filter(self, selection: InputBoolean | BooleanSocketList = True) -> Self:
        """Filter the list based on the selection."""
        from ..nodes.geometry import FilterList

        return FilterList(
            self.socket,
            selection=selection,
            socket_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.selection

    def sort(
        self,
        sort_weight: InputFloat | InputFloatList,
        group_id: InputInteger | IntegerSocket = None,
        selection: InputBoolean | BooleanSocketList = None,
    ) -> Self:
        """Sort the list based on the weights. Optional `Group ID` and `Selection` can be provided.

        Parameters
        ----------
        sort_weight : InputFloat | InputFloatList
            The weight to sort by.
        group_id : InputInteger | IntegerSocket, optional
            The group ID to sort within. Groups are sorted independently and groups returned in order of Group ID.
        selection : InputBoolean | BooleanSocketList, optional
            The selection to sort by. If False then an element is not included in the sort and remains in its original position.

        Returns
        -------
        Self
            The sorted list.
        """
        from ..nodes.geometry import SortList

        return SortList(
            self.socket,
            selection=selection,
            group_id=group_id,
            sort_weight=sort_weight,
            socket_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.list

    def reverse(self) -> Self:
        """Reverse the list. Currently uses a SortList node with negative Index to reverse the list."""
        from ..nodes.geometry import Index, SortList

        return SortList(
            list=self.socket,
            sort_weight=Index().o.index.negate(),
            socket_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.list

    def list_slice(
        self, start: InputInteger = 0, stop: InputInteger = None, step: InputInteger = 1
    ) -> Self:
        """Slice the list using start, stop, and step indices. Behaves like Python's slice notation."""
        from ..nodes.geometry.converter import GetListItem
        from ..nodes.geometry.groups import SliceToIndices

        if stop is None:
            stop = self.list_length()
        elif isinstance(stop, int) and stop < 0:
            stop = self.list_length() + stop

        if start is None:
            start = 0
        elif isinstance(start, int) and start < 0:
            start = self.list_length() + start

        if step is None:
            step = 1

        indices = SliceToIndices(start=start, stop=stop, step=step).o.indices
        return GetListItem(
            self.socket,
            indices,
            socket_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.value

    @overload
    def __getitem__(self, key: int) -> T: ...
    @overload
    def __getitem__(self, key: IntegerSocketList) -> Self: ...
    @overload
    def __getitem__(self, key: slice) -> Self: ...
    def __getitem__(self, key: int | IntegerSocketList | slice) -> T:
        from ..nodes.geometry.converter import GetListItem

        if isinstance(key, slice):
            return self.list_slice(key.start, key.stop, key.step)  # ty: ignore[invalid-explicit-return]

        return GetListItem(
            self.socket,
            index=key,
            socket_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.value

    def __len__(self) -> IntegerSocket:
        from ..nodes.geometry.converter import ListLength

        return ListLength(
            self.socket,
            data_type=self._socket_dtype,  # ty: ignore[invalid-argument-type]
        ).o.length


class _DefaultValueMixin[T](BaseSocket):
    @property
    def default_value(self) -> T:
        """Get or set the default value of the socket. Only relevant for input sockets."""
        self._assert_input("default_value")
        return self.socket.default_value  # ty: ignore[missing-attribute]

    @default_value.setter
    def default_value(self, value: T) -> None:
        """Get or set the default value of the socket. Only relevant for input sockets."""
        self._assert_input("default_value")
        self.socket.default_value = value  # ty: ignore[missing-attribute]


class _ToListMixin[T](BaseSocket):
    def to_list(self, count: InputInteger = 10) -> T:
        """Create a list of elements, evaluating this field `count` times based on the `Index` node."""
        from ..nodes.geometry import FieldToList

        return FieldToList(count, {self.name: self}).o[0]  # ty: ignore[invalid-explicit-return]


class _FloatConvertDatatypeMixin[
    IntegerResult: (IntegerSocket, IntegerSocketGrid, IntegerSocketList),
    StringResult: (StringSocket, StringSocketList),
](BaseSocket):
    def to_string(self, decimals: InputInteger = 0) -> StringResult:
        "Convert the `FloatSocket` to a `StringSocket` wtih the given number of decimal places"
        self._assert_output("to_string")
        from ..nodes.geometry import ValueToString

        return ValueToString.float(self.socket, decimals).o.string  # ty: ignore[invalid-explicit-return]

    def to_integer(
        self, rounding_mode: Literal["ROUND", "FLOOR", "CEILING", "TRUNCATE"] = "ROUND"
    ) -> IntegerResult:
        "Convert the `FloatSocket` to an `IntegerSocket` by truncating the decimal part."
        self._assert_output("to_integer")
        from ..nodes.geometry import FloatToInteger

        return FloatToInteger(self.socket, rounding_mode=rounding_mode).o.integer  # ty: ignore[invalid-explicit-return]

    # Python's round() and math.floor/ceil/trunc return integers, so these
    # convert with Float To Integer; .round()/.floor()/... keep a float.
    # Float To Integer rounds halves away from zero, where Python's round()
    # rounds them to even (round(2.5) == 2).
    def __round__(self, ndigits: None = None) -> IntegerResult:
        if ndigits is not None:
            raise TypeError("round() on a socket does not take ndigits; use .snap()")
        return self.to_integer("ROUND")

    def __floor__(self) -> IntegerResult:
        return self.to_integer("FLOOR")

    def __ceil__(self) -> IntegerResult:
        return self.to_integer("CEILING")

    def __trunc__(self) -> IntegerResult:
        return self.to_integer("TRUNCATE")


class _IntegerConvertDatatypeMixin[StringResult: (StringSocket, StringSocketList)](
    Socket
):
    def to_string(
        self, base: InputInteger = 10, padding: InputInteger = 0
    ) -> StringResult:
        "Convert the `IntegerSocket` to a `StringSocket` in the given base, zero-padded to `padding` digits."
        self._assert_output("to_string")
        from ..nodes.geometry import ValueToString

        return ValueToString.integer(self.socket, base, padding).o.string  # ty: ignore[invalid-explicit-return]


# ---------------------------------------------------------------------------
# Concrete socket classes (registry targets)
#
# Selected at runtime by ``_wrap_socket()``. The matching Socket* classes in
# interface.py inherit the same mixins, so interface sockets behave identically.
# ---------------------------------------------------------------------------


# -- Float --
class FloatSocket(
    _FloatMixin["IntegerSocket"],
    _ToListMixin["FloatSocketList"],
    _FloatConvertDatatypeMixin["IntegerSocket", "StringSocket"],
    _DefaultValueMixin[float],
    Socket,
):
    """Runtime float socket wrapper."""

    @property
    def point(self) -> _StatsField[FloatSocket]:
        """FloatSocket `point` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "float", "point")

    @property
    def edge(self) -> _StatsField[FloatSocket]:
        """FloatSocket `edge` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "float", "edge")

    @property
    def face(self) -> _StatsField[FloatSocket]:
        """FloatSocket `face` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "float", "face")

    @property
    def corner(self) -> _StatsField[FloatSocket]:
        """FloatSocket `corner` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "float", "corner")

    @property
    def spline(self) -> _StatsField[FloatSocket]:
        """FloatSocket `spline` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "float", "spline")

    @property
    def instance(self) -> _StatsField[FloatSocket]:
        """FloatSocket `instance` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "float", "instance")

    @property
    def layer(self) -> _StatsField[FloatSocket]:
        """FloatSocket `layer` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "float", "layer")


class FloatSocketList(
    _FloatMixin["IntegerSocketList"],
    _FloatConvertDatatypeMixin["IntegerSocketList", "StringSocketList"],
    _ListMixin[FloatSocket],
):
    """List float sockets."""


class FloatSocketGrid(
    _FloatMixin["IntegerSocketGrid"],
    _GridSocketMixin[FloatSocket, "FloatSocketGrid"],
    _FloatGridOperatorMixin,
    _GridMeanMixin,
    _GridAdvectMixin,
):
    """Runtime float grid socket wrapper."""


# -- Vector --
class VectorSocket(
    _VectorMixin[
        "FloatSocket",
        "VectorSocket",
        "RotationSocket",
    ],
    _ToListMixin["VectorSocketList"],
    Socket,
):
    """Runtime vector socket wrapper."""

    @property
    def default_value(self) -> list[float]:
        return list(self.socket.default_value)

    @default_value.setter
    def default_value(self, value: list[float] | tuple[float, float, float]) -> None:
        self.socket.default_value = value

    @property
    def point(self) -> _StatsField[VectorSocket]:
        """VectorSocket `point` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "vector", "point")

    @property
    def edge(self) -> _StatsField[VectorSocket]:
        """VectorSocket `edge` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "vector", "edge")

    @property
    def face(self) -> _StatsField[VectorSocket]:
        """VectorSocket `face` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "vector", "face")

    @property
    def corner(self) -> _StatsField[VectorSocket]:
        """VectorSocket `corner` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "vector", "corner")

    @property
    def spline(self) -> _StatsField[VectorSocket]:
        """VectorSocket `spline` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "vector", "spline")

    @property
    def instance(self) -> _StatsField[VectorSocket]:
        """VectorSocket `instance` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "vector", "instance")

    @property
    def layer(self) -> _StatsField[VectorSocket]:
        """VectorSocket `layer` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`, `FieldAverage`, `FieldVariance`."""
        return _StatsField(self.socket, "vector", "layer")


class VectorSocketList(
    _VectorMixin["FloatSocketList", "VectorSocketList", "RotationSocketList"],
    _ListMixin[VectorSocket],
):
    """Class for list of vector sockets."""

    # Resolve the base-class conflict explicitly: component access (x/y/z
    # sub-lists) wins over list-element indexing, matching the MRO.
    if TYPE_CHECKING:

        @overload
        def __getitem__(self, key: slice) -> list[FloatSocketList]: ...
        @overload
        def __getitem__(self, key: int) -> FloatSocketList: ...
        def __getitem__(  # ty: ignore[incompatible-method-override]
            self, key: int | slice
        ) -> FloatSocketList | list[FloatSocketList]: ...
        def __len__(self) -> int: ...  # ty: ignore[incompatible-method-override]


# _VectorMixin.transform(matrix) shadows the grid's ``transform`` property (MRO)
class VectorSocketGrid(  # ty: ignore[incompatible-property-override]
    _VectorMixin,
    _GridSocketMixin[VectorSocket, "VectorSocketGrid"],
    _VectorGridOperatorMixin,
    _GridMeanMixin,
    _GridAdvectMixin,
):
    """Runtime vector grid socket wrapper."""


# -- Color --
class ColorSocket(_ColorMixin, _ToListMixin["ColorSocketList"], Socket):
    """Runtime color socket wrapper."""


class ColorSocketList(ColorSocket, _ListMixin[ColorSocket]):
    """List of color sockets."""

    # Resolve the base-class conflict explicitly: component access (r/g/b/a)
    # wins over list-element indexing, matching the MRO.
    @overload
    def __getitem__(self, key: slice) -> list[FloatSocket]: ...
    @overload
    def __getitem__(self, key: int) -> FloatSocket: ...
    def __getitem__(  # ty: ignore[incompatible-method-override]
        self, key: int | slice
    ) -> FloatSocket | list[FloatSocket]:
        return _ColorMixin.__getitem__(self, key)

    def __len__(self) -> int:  # ty: ignore[incompatible-method-override]
        return _ColorMixin.__len__(self)


# -- Integer --
class IntegerSocket(
    _IntegerMixin[FloatSocket],
    _ToListMixin["IntegerSocketList"],
    _IntegerConvertDatatypeMixin["StringSocket"],
    _DefaultValueMixin[int],
    Socket,
):
    """Runtime integer socket wrapper."""

    @property
    def point(self) -> _MinMaxField[IntegerSocket]:
        """IntegerSocket `point` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""
        return _MinMaxField(self.socket, "integer", "point")

    @property
    def edge(self) -> _MinMaxField[IntegerSocket]:
        """IntegerSocket `edge` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""
        return _MinMaxField(self.socket, "integer", "edge")

    @property
    def face(self) -> _MinMaxField[IntegerSocket]:
        """IntegerSocket `face` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""
        return _MinMaxField(self.socket, "integer", "face")

    @property
    def corner(self) -> _MinMaxField[IntegerSocket]:
        """IntegerSocket `corner` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""
        return _MinMaxField(self.socket, "integer", "corner")

    @property
    def spline(self) -> _MinMaxField[IntegerSocket]:
        """IntegerSocket `spline` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""
        return _MinMaxField(self.socket, "integer", "spline")

    @property
    def instance(self) -> _MinMaxField[IntegerSocket]:
        """IntegerSocket `instance` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""
        return _MinMaxField(self.socket, "integer", "instance")

    @property
    def layer(self) -> _MinMaxField[IntegerSocket]:
        """IntegerSocket `layer` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`, `FieldMinAndMax`."""
        return _MinMaxField(self.socket, "integer", "layer")


class IntegerSocketList(
    _IntegerMixin["FloatSocket"],
    _IntegerConvertDatatypeMixin["StringSocket"],
    _ListMixin[IntegerSocket],
):
    """List of integer sockets."""


class IntegerVectorSocket(
    _IntegerMixin["FloatSocket"],
    _DefaultValueMixin[list[int]],
    Socket,
):
    """Runtime integer vector socket wrapper."""


class IntegerSocketGrid(
    _IntegerMixin,
    _GridSocketMixin[IntegerSocket, "IntegerSocketGrid"],
    _GridMeanMixin,
    _GridAdvectMixin,
):
    """Runtime integer grid socket wrapper."""


# -- Boolean --
class BooleanSocket(
    _BooleanMixin, _ToListMixin["BooleanSocketList"], _DefaultValueMixin[bool], Socket
):
    """Runtime boolean socket wrapper."""

    @property
    def point(self) -> _EvaluateField[BooleanSocket]:
        """BooleanSocket `point` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""

        return _EvaluateField(self.socket, "boolean", "point")

    @property
    def edge(self) -> _EvaluateField[BooleanSocket]:
        """BooleanSocket `edge` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "boolean", "edge")

    @property
    def face(self) -> _EvaluateField[BooleanSocket]:
        """BooleanSocket `face` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "boolean", "face")

    @property
    def corner(self) -> _EvaluateField[BooleanSocket]:
        """BooleanSocket `corner` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "boolean", "corner")

    @property
    def spline(self) -> _EvaluateField[BooleanSocket]:
        """BooleanSocket `spline` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "boolean", "spline")

    @property
    def instance(self) -> _EvaluateField[BooleanSocket]:
        """BooleanSocket `instance` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "boolean", "instance")

    @property
    def layer(self) -> _EvaluateField[BooleanSocket]:
        """BooleanSocket `layer` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "boolean", "layer")


class BooleanSocketList(_BooleanMixin, _ListMixin[BooleanSocket]):
    """List of boolean sockets."""


class BooleanSocketGrid(
    _BooleanMixin, _GridSocketMixin[BooleanSocket, "BooleanSocketGrid"]
):
    """Runtime boolean grid socket wrapper."""


# -- Rotation --
class RotationSocket(
    _RotationMixin["FloatSocket", "VectorSocket"],
    _ToListMixin["RotationSocketList"],
    _DefaultValueMixin[Euler],
    Socket,
):
    """Runtime rotation socket wrapper."""

    @property
    def point(self) -> _EvaluateField[RotationSocket]:
        """RotationSocket `point` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "quaternion", "point")

    @property
    def edge(self) -> _EvaluateField[RotationSocket]:
        """RotationSocket `edge` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "quaternion", "edge")

    @property
    def face(self) -> _EvaluateField[RotationSocket]:
        """RotationSocket `face` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "quaternion", "face")

    @property
    def corner(self) -> _EvaluateField[RotationSocket]:
        """RotationSocket `corner` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "quaternion", "corner")

    @property
    def spline(self) -> _EvaluateField[RotationSocket]:
        """RotationSocket `spline` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "quaternion", "spline")

    @property
    def instance(self) -> _EvaluateField[RotationSocket]:
        """RotationSocket `instance` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "quaternion", "instance")

    @property
    def layer(self) -> _EvaluateField[RotationSocket]:
        """RotationSocket `layer` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`."""
        return _EvaluateField(self.socket, "quaternion", "layer")


class RotationSocketList(
    _RotationMixin["FloatSocketList", "VectorSocketList"], _ListMixin[RotationSocket]
):
    """List of rotation sockets."""


# -- Matrix --
class MatrixSocket(
    _MatrixMixin[VectorSocket, RotationSocket, FloatSocket, "MatrixSocket"],
    _ToListMixin["MatrixSocketList"],
    Socket,
):
    """Runtime matrix socket wrapper."""

    @property
    def point(self) -> _AccumulateField[MatrixSocket]:
        """MatrixSocket `point` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""
        return _AccumulateField(self.socket, "matrix", "point")

    @property
    def edge(self) -> _AccumulateField[MatrixSocket]:
        """MatrixSocket `edge` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""
        return _AccumulateField(self.socket, "matrix", "edge")

    @property
    def face(self) -> _AccumulateField[MatrixSocket]:
        """MatrixSocket `face` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""
        return _AccumulateField(self.socket, "matrix", "face")

    @property
    def corner(self) -> _AccumulateField[MatrixSocket]:
        """MatrixSocket `corner` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""
        return _AccumulateField(self.socket, "matrix", "corner")

    @property
    def spline(self) -> _AccumulateField[MatrixSocket]:
        """MatrixSocket `spline` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""
        return _AccumulateField(self.socket, "matrix", "spline")

    @property
    def instance(self) -> _AccumulateField[MatrixSocket]:
        """MatrixSocket `instance` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""
        return _AccumulateField(self.socket, "matrix", "instance")

    @property
    def layer(self) -> _AccumulateField[MatrixSocket]:
        """MatrixSocket `layer` domain-bound methods from `EvaluateAtIndex`, `EvaluateOnDomain`, `AccumulateField`."""
        return _AccumulateField(self.socket, "matrix", "layer")

    @overload
    def __getitem__(self, key: slice) -> list[FloatSocket]: ...
    @overload
    def __getitem__(self, key: int) -> FloatSocket: ...
    def __getitem__(self, key: int | slice) -> FloatSocket | list[FloatSocket]:
        from ..nodes.geometry import CombineMatrix, SeparateMatrix

        if self.socket.is_output:
            node = SeparateMatrix._find_or_create_linked(self.socket)
            if isinstance(key, slice):
                return [
                    cast(FloatSocket, node.o[i])
                    for i in range(*key.indices(len(node.o)))
                ]
            return cast(FloatSocket, node.o[key])
        else:
            node = CombineMatrix._find_or_create_linked(self.socket)
            if isinstance(key, slice):
                return [
                    cast(FloatSocket, node.i[i])
                    for i in range(*key.indices(len(node.i)))
                ]

        return cast(FloatSocket, node.i[key])

    def __iter__(self) -> Iterator[FloatSocket]:
        from ..nodes.geometry import CombineMatrix, SeparateMatrix

        if self.socket.is_output:
            node = SeparateMatrix._find_or_create_linked(self.socket)
            for i in node.o:
                yield cast(FloatSocket, i)
        else:
            node = CombineMatrix._find_or_create_linked(self.socket)
            for i in node.i:
                yield cast(FloatSocket, i)

    def __len__(self) -> int:
        return 16


class MatrixSocketList(
    _MatrixMixin[
        VectorSocketList, RotationSocketList, FloatSocketList, "MatrixSocketList"
    ],
    _ListMixin[MatrixSocket],
):
    """List of matrix sockets."""


# -- String --
class StringSocket(
    _StringMixin["StringSocket", "BooleanSocket", IntegerSocket],
    _ToListMixin["StringSocketList"],
    _DefaultValueMixin[str],
    Socket,
):
    """Runtime string socket wrapper."""

    def split(self, separator: InputString = "") -> StringSocketList:
        from ..nodes.geometry import SplitString

        return SplitString(self.socket, separator=separator).o.list

    def to_float(self) -> FloatSocket:
        "Parse the string as a floating-point value and return as `FloatSocket`."
        self._assert_output("to_float")
        from ..nodes.geometry import StringToValue

        return StringToValue.float(self.socket).o.value

    def to_integer(self, base: InputInteger = 10) -> IntegerSocket:
        "Parse the string as an integer in the given base and return as `IntegerSocket`."
        self._assert_output("to_integer")
        from ..nodes.geometry import StringToValue

        return StringToValue.integer(self.socket, base).o.value

    def join(
        self, strings: Iterable[str | StringSocket | NodeSocketString | BaseNode]
    ) -> StringSocket:
        """Join the input strings with this as the separator."""
        self._assert_output("join")
        from ..nodes.geometry import JoinStrings

        return JoinStrings(strings, self.socket).o.string

    def __add__(self, other: StringSocket | str) -> StringSocket:
        self._assert_output("+")
        from ..nodes.geometry import JoinStrings, String

        if isinstance(other, str):
            other = String(other).o.string

        return JoinStrings((self.socket, other)).o.string

    def __radd__(self, other: str | StringSocket) -> StringSocket:
        self._assert_output("+")
        from ..nodes.geometry import JoinStrings, String

        if isinstance(other, str):
            other = String(other).o.string

        return JoinStrings((other, self.socket)).o.string


class StringSocketList(
    _StringMixin["StringSocketList", "BooleanSocketList", "IntegerSocketList"],
    _ListMixin[StringSocket],
):
    """List of string sockets."""


# -- Menu --
class _MenuSocketMixin(Socket):
    socket: NodeSocketMenu


class MenuSocket(_MenuSocketMixin, _ToListMixin["MenuSocketList"]):
    """Runtime menu socket wrapper."""

    @property
    def default_value(self) -> str:
        # A deferred interface default hasn't reached the raw socket yet —
        # report the queued value; once applied, read the interface item
        # itself (the raw node socket lags until the editor propagates).
        tree = getattr(self, "_tree", None)
        identifier = getattr(self, "_interface_identifier", "")
        if tree is not None and identifier:
            for pending in reversed(tree._menu_defaults):
                if pending.identifier == identifier:
                    return pending.default
            interface = tree.tree.interface
            if interface is not None:
                item = next(
                    (
                        item
                        for item in interface.items_tree
                        if getattr(item, "identifier", None) == identifier
                    ),
                    None,
                )
                if item is not None:
                    return item.default_value
        return self.socket.default_value

    @default_value.setter
    def default_value(self, value: str) -> None:
        interface_socket = getattr(self, "_interface_socket", None)
        tree = getattr(self, "_tree", None)
        if interface_socket is not None and tree is not None:
            # An interface menu default: its enum only populates once the
            # menu propagates from the defining Menu Switch, so defer to the
            # tree-context exit — writing the raw socket here is silently
            # lost in a headless session. The identifier captured at wrap
            # time addresses the item; the reference itself may be stale.
            from .tree import _MenuDefault

            tree._menu_defaults.append(
                _MenuDefault(
                    interface_socket,
                    value,
                    identifier=getattr(self, "_interface_identifier", ""),
                )
            )
            if tree._exited:
                # The context-exit drain already ran — an assignment made
                # after the with-block would otherwise queue forever.
                tree._apply_input_defaults()
                tree._menu_defaults.clear()
            return
        self.socket.default_value = value


class MenuSocketList(_MenuSocketMixin, _ListMixin[MenuSocket]):
    """List of menu sockets."""


# -- Geometry --
class GeometrySocket(Socket):
    """Runtime geometry socket wrapper."""

    socket: NodeSocketGeometry

    def bundle(self) -> BundleSocket:
        """The bundle stored on this geometry."""
        self._assert_output("bundle")
        from ..nodes.geometry import GetGeometryBundle

        return GetGeometryBundle(self.socket).o.bundle

    def set_bundle(self, bundle: InputBundle) -> GeometrySocket:
        """This geometry with *bundle* stored on it."""
        self._assert_output("set_bundle")
        from ..nodes.geometry import SetGeometryBundle

        return SetGeometryBundle(self.socket, bundle).o.geometry

    def realize_instances(
        self,
        selection: InputBoolean = True,
        realize_all: InputBoolean = False,
        depth: InputInteger = 0,
    ) -> GeometrySocket:
        from ..nodes.geometry import RealizeInstances

        return RealizeInstances(
            self.socket,
            selection=selection,
            realize_all=realize_all,
            depth=depth,
        ).o.geometry


class GeometrySocketList(GeometrySocket, _ListMixin[GeometrySocket]):
    """List of geometry sockets."""


# -- Data-block and opaque sockets (object, material, image, …) --
class _ObjectMixin(Socket):
    socket: NodeSocketObject


class ObjectSocket(_ObjectMixin, _DefaultValueMixin[bpy.types.Object]):
    """Runtime object socket wrapper."""

    def camera_info(self) -> CameraInfo:
        """Camera Info for this object; read its outputs, e.g. ``.o.focal_length``."""
        self._assert_output("camera_info")
        from ..nodes.geometry import CameraInfo

        return CameraInfo(self.socket)

    def bone_info(
        self,
        bone_name: InputString,
        transform_space: Literal["ORIGINAL", "RELATIVE"] = "ORIGINAL",
    ) -> BoneInfo:
        """Bone Info for *bone_name* on this armature; read its outputs, e.g. ``.o.pose``."""
        self._assert_output("bone_info")
        from ..nodes.geometry import BoneInfo

        return BoneInfo(self.socket, bone_name, transform_space=transform_space)

    @property
    def _info(self) -> type[ObjectInfo]:
        from ..nodes.geometry import ObjectInfo

        return ObjectInfo

    def matrix(
        self, transform_space: Literal["ORIGINAL", "RELATIVE"] = "ORIGINAL"
    ) -> MatrixSocket:
        """The object's transform matrix, optionally in relative space, via [`ObjectInfo`](~nodebpy.nodes.geometry.ObjectInfo).

        Parameters
        ----------
        transform_space : Literal["ORIGINAL", "RELATIVE"]
            The space in which to return the transform matrix.

        Returns
        -------
        MatrixSocket
            The output 'Transform' `MatrixSocket`.
        """
        return self._info(self.socket, transform_space=transform_space).o.transform

    def location(
        self, transform_space: Literal["ORIGINAL", "RELATIVE"] = "ORIGINAL"
    ) -> VectorSocket:
        """
        The object's location, optionally in relative space, via [`ObjectInfo`](~nodebpy.nodes.geometry.ObjectInfo).

        Parameters
        ----------
        transform_space : Literal["ORIGINAL", "RELATIVE"]
            The space in which to return the location.

        Returns
        -------
        VectorSocket
            The output 'Location' `VectorSocket`.

        """
        return self._info(self.socket, transform_space=transform_space).o.location

    def rotation(
        self, transform_space: Literal["ORIGINAL", "RELATIVE"] = "ORIGINAL"
    ) -> RotationSocket:
        """
        The object's rotation, optionally in relative space, via [`ObjectInfo`](~nodebpy.nodes.geometry.ObjectInfo).

        Parameters
        ----------
        transform_space : Literal["ORIGINAL", "RELATIVE"]
            The space in which to return the rotation.

        Returns
        -------
        RotationSocket
            The output 'Rotation' `RotationSocket`.
        """
        return self._info(self.socket, transform_space=transform_space).o.rotation

    def scale(
        self, transform_space: Literal["ORIGINAL", "RELATIVE"] = "ORIGINAL"
    ) -> VectorSocket:
        """
        The object's scale, optionally in relative space, via [`ObjectInfo`](~nodebpy.nodes.geometry.ObjectInfo).

        Parameters
        ----------
        transform_space : Literal["ORIGINAL", "RELATIVE"]
            The space in which to return the scale.

        Returns
        -------
        VectorSocket
            The output 'Scale' `VectorSocket`.
        """
        return self._info(self.socket, transform_space=transform_space).o.scale

    def geometry(
        self,
        transform_space: Literal["ORIGINAL", "RELATIVE"] = "ORIGINAL",
        as_instance: InputBoolean = False,
    ) -> GeometrySocket:
        """
        The object's geometry, optionally in relative space, via [`ObjectInfo`](~nodebpy.nodes.geometry.ObjectInfo).

        Parameters
        ----------
        transform_space : Literal["ORIGINAL", "RELATIVE"]
            The space in which to return the geometry.
        as_instance : InputBoolean
            Whether to return the geometry as an instance.

        Returns
        -------
        GeometrySocket
            The output 'Geometry' `GeometrySocket`.
        """
        return self._info(
            self.socket, as_instance=as_instance, transform_space=transform_space
        ).o.geometry


class ObjectSocketList(_ObjectMixin, _ListMixin[ObjectSocket]):
    """List of object sockets."""


class _MaterialSocketMixin(Socket):
    socket: NodeSocketMaterial


class MaterialSocket(_MaterialSocketMixin, _DefaultValueMixin[bpy.types.Material]):
    """Runtime material socket wrapper."""

    def selection(self) -> BooleanSocket:
        """Whether each face uses this material."""
        self._assert_output("selection")
        from ..nodes.geometry import MaterialSelection

        return MaterialSelection(self.socket).o.selection


class MaterialSocketList(_MaterialSocketMixin, _ListMixin[MaterialSocket]):
    """List of material sockets."""


class _ImageSocketMixin(Socket):
    socket: NodeSocketImage


class ImageSocket(_ImageSocketMixin, _DefaultValueMixin[bpy.types.Image]):
    """Runtime image socket wrapper."""

    def info(self, frame: InputInteger = 0) -> ImageInfo:
        """Image Info for this image at *frame*; read its outputs, e.g. ``.o.width``."""
        self._assert_output("info")
        from ..nodes.geometry import ImageInfo

        return ImageInfo(self.socket, frame)


class ImageSocketList(_ImageSocketMixin, _ListMixin[ImageSocket]):
    """List of image sockets."""


class _CollectionSocketMixin(Socket):
    socket: NodeSocketCollection


class CollectionSocket(
    _CollectionSocketMixin, _DefaultValueMixin[bpy.types.Collection]
):
    """Runtime collection socket wrapper."""

    def instances(
        self,
        transform_space: Literal["ORIGINAL", "RELATIVE"] = "ORIGINAL",
        separate_children: InputBoolean = False,
        reset_children: InputBoolean = False,
    ) -> GeometrySocket:
        """Import objects from the collection as instances.

        Parameters
        ----------
        transform_space : Literal["ORIGINAL", "RELATIVE"]
            The transform space to use for the instances.
        separate_children : bool
            Whether to separate objects as their own instances.
        reset_children : bool
            Whether to reset children of the collection to world origin.

        Returns
        -------
        GeometrySocket
            The output 'Instances' `GeometrySocket`. Will be a single instance or multiple instances if `separate_children` is `True`.

        """
        from ..nodes.geometry import CollectionInfo

        return CollectionInfo(
            self.socket,
            separate_children,
            reset_children,
            transform_space=transform_space,
        ).o.instances

    def children(self, recursive: InputBoolean = False) -> ResultCollectionChildren:
        """The child collections and objects, as lists; *recursive* includes nested ones."""
        self._assert_output("children")
        from ..nodes.geometry import CollectionChildren

        node = CollectionChildren(self.socket, recursive)
        return ResultCollectionChildren(node.o.collections, node.o.objects)


class CollectionSocketList(_CollectionSocketMixin, _ListMixin[CollectionSocket]):
    """List of collection sockets."""


class _BundleGetFactory:
    """``bundle.get.<type>(path)`` — the item at *path*, read as that type."""

    def __init__(self, socket: NodeSocketBundle):
        self._socket = socket

    def _get(self, socket_type: str, path: InputString) -> Any:
        from ..nodes.geometry import GetBundleItem

        return getattr(GetBundleItem, socket_type)(self._socket, path).o.item

    def float(self, path: InputString) -> FloatSocket:
        return self._get("float", path)

    def integer(self, path: InputString) -> IntegerSocket:
        return self._get("integer", path)

    def boolean(self, path: InputString) -> BooleanSocket:
        return self._get("boolean", path)

    def vector(self, path: InputString) -> VectorSocket:
        return self._get("vector", path)

    def color(self, path: InputString) -> ColorSocket:
        return self._get("color", path)

    def rotation(self, path: InputString) -> RotationSocket:
        return self._get("rotation", path)

    def matrix(self, path: InputString) -> MatrixSocket:
        return self._get("matrix", path)

    def string(self, path: InputString) -> StringSocket:
        return self._get("string", path)

    def menu(self, path: InputString) -> MenuSocket:
        return self._get("menu", path)

    def object(self, path: InputString) -> ObjectSocket:
        return self._get("object", path)

    def image(self, path: InputString) -> ImageSocket:
        return self._get("image", path)

    def geometry(self, path: InputString) -> GeometrySocket:
        return self._get("geometry", path)

    def collection(self, path: InputString) -> CollectionSocket:
        return self._get("collection", path)

    def material(self, path: InputString) -> MaterialSocket:
        return self._get("material", path)

    def bundle(self, path: InputString) -> BundleSocket:
        return self._get("bundle", path)

    def closure(self, path: InputString) -> ClosureSocket:
        return self._get("closure", path)

    def font(self, path: InputString) -> FontSocket:
        return self._get("font", path)

    def sound(self, path: InputString) -> SoundSocket:
        return self._get("sound", path)


class _BundleSocketMixin(Socket):
    socket: NodeSocketBundle


class BundleSocket(_BundleSocketMixin):
    """Runtime bundle socket wrapper."""

    @property
    def get(self) -> _BundleGetFactory:
        """Read the item at a path as a given type: ``bundle.get.float("path")``."""
        self._assert_output("get")
        return _BundleGetFactory(self.socket)

    def has(self, path: InputString) -> BooleanSocket:
        """Whether the bundle has an item at *path*."""
        self._assert_output("has")
        from ..nodes.geometry import GetBundleItem

        return GetBundleItem(self.socket, path).o.exists

    def store(self, path: InputString, value: InputAny) -> BundleSocket:
        """This bundle with *value* stored at *path*; the item type follows *value*."""
        self._assert_output("store")
        from ..nodes.geometry import StoreBundleItem
        from .items import _infer_value_type
        from .node import _value_socket_type

        socket_type = _value_socket_type(value) or _infer_value_type(value)
        if socket_type is None:
            raise TypeError(f"Cannot infer a bundle item type from {value!r}")
        return StoreBundleItem(
            self.socket,
            path,
            value,
            socket_type=socket_type.replace("VALUE", "FLOAT"),  # ty: ignore[invalid-argument-type]
        ).o.bundle

    def join(self, *others: BundleSocket | BaseNode | NodeSocketBundle) -> BundleSocket:
        """Join this bundle with *others*; on a duplicate path the later bundle wins."""
        self._assert_output("join")
        from ..nodes.geometry import JoinBundle

        node = JoinBundle()
        for bundle in (self.socket, *others):
            node._link_from(*node._find_best_socket_pair(bundle, node.i["Bundle"]))
        return node.o.bundle

    def __or__(self, other: Any) -> BundleSocket:
        return self.join(other)

    def paths(
        self,
        mode: InputMenu | Literal["All", "Bundle Type", "Data Type"] = "All",
        pattern_mode: InputMenu | Literal["Exact", "Wildcard"] = "Exact",
        bundle_type: InputString = "",
        data_type: InputMenu = "Float",
    ) -> StringSocketList:
        """The paths of the items in this bundle and any nested bundles."""
        self._assert_output("paths")
        from ..nodes.geometry import GetNestedBundlePaths

        return GetNestedBundlePaths(
            self.socket, mode, pattern_mode, bundle_type, data_type
        ).o.paths


class BundleSocketList(_BundleSocketMixin, _ListMixin[BundleSocket]):
    """List of bundle sockets."""


class _ClosureSocketMixin(Socket):
    socket: NodeSocketClosure


class ClosureSocket(_ClosureSocketMixin):
    """Runtime closure socket wrapper."""


class ClosureSocketList(_ClosureSocketMixin, _ListMixin[ClosureSocket]):
    """List of closure sockets."""


class _ShaderSocketMixin(Socket):
    socket: NodeSocketShader


class ShaderSocket(_ShaderSocketMixin):
    """Runtime shader socket wrapper."""


class ShaderSocketList(_ShaderSocketMixin, _ListMixin[ShaderSocket]):
    """List of shader sockets."""


class _FontSocketMixin(Socket):
    socket: NodeSocketFont


class FontSocket(_FontSocketMixin):
    """Runtime font socket wrapper."""


class FontSocketList(_FontSocketMixin, _ListMixin[FontSocket]):
    """List of font sockets."""


class _SoundSocketMixin(Socket):
    socket: NodeSocketSound


class SoundSocket(_SoundSocketMixin):
    """Runtime sound socket wrapper."""


class SoundSocketList(_SoundSocketMixin, _ListMixin[SoundSocket]):
    """List of sound sockets."""


# ---------------------------------------------------------------------------
# Registry registration (bl_idname -> socket class)
# ---------------------------------------------------------------------------

_SOCKET_REGISTRY["NodeSocketFloat"] = FloatSocket
_SOCKET_REGISTRY["NodeSocketVector"] = VectorSocket
_SOCKET_REGISTRY["NodeSocketColor"] = ColorSocket
_SOCKET_REGISTRY["NodeSocketInt"] = IntegerSocket
_SOCKET_REGISTRY["NodeSocketIntVector3D"] = IntegerVectorSocket
_SOCKET_REGISTRY["NodeSocketBool"] = BooleanSocket
_SOCKET_REGISTRY["NodeSocketRotation"] = RotationSocket
_SOCKET_REGISTRY["NodeSocketMatrix"] = MatrixSocket
_SOCKET_REGISTRY["NodeSocketString"] = StringSocket
_SOCKET_REGISTRY["NodeSocketMenu"] = MenuSocket
_SOCKET_REGISTRY["NodeSocketGeometry"] = GeometrySocket
_SOCKET_REGISTRY["NodeSocketObject"] = ObjectSocket
_SOCKET_REGISTRY["NodeSocketMaterial"] = MaterialSocket
_SOCKET_REGISTRY["NodeSocketImage"] = ImageSocket
_SOCKET_REGISTRY["NodeSocketSound"] = SoundSocket
_SOCKET_REGISTRY["NodeSocketFont"] = FontSocket
_SOCKET_REGISTRY["NodeSocketCollection"] = CollectionSocket
_SOCKET_REGISTRY["NodeSocketBundle"] = BundleSocket
_SOCKET_REGISTRY["NodeSocketClosure"] = ClosureSocket
_SOCKET_REGISTRY["NodeSocketShader"] = ShaderSocket

_SOCKET_LIST_REGISTRY["NodeSocketFloat"] = FloatSocketList
_SOCKET_LIST_REGISTRY["NodeSocketVector"] = VectorSocketList
_SOCKET_LIST_REGISTRY["NodeSocketColor"] = ColorSocketList
_SOCKET_LIST_REGISTRY["NodeSocketInt"] = IntegerSocketList
_SOCKET_LIST_REGISTRY["NodeSocketBool"] = BooleanSocketList
_SOCKET_LIST_REGISTRY["NodeSocketRotation"] = RotationSocketList
_SOCKET_LIST_REGISTRY["NodeSocketMatrix"] = MatrixSocketList
_SOCKET_LIST_REGISTRY["NodeSocketString"] = StringSocketList
_SOCKET_LIST_REGISTRY["NodeSocketMenu"] = MenuSocketList
_SOCKET_LIST_REGISTRY["NodeSocketGeometry"] = GeometrySocketList
_SOCKET_LIST_REGISTRY["NodeSocketObject"] = ObjectSocketList
_SOCKET_LIST_REGISTRY["NodeSocketImage"] = ImageSocketList
_SOCKET_LIST_REGISTRY["NodeSocketMaterial"] = MaterialSocketList
_SOCKET_LIST_REGISTRY["NodeSocketClosure"] = ClosureSocketList
_SOCKET_LIST_REGISTRY["NodeSocketCollection"] = CollectionSocketList
_SOCKET_LIST_REGISTRY["NodeSocketBundle"] = BundleSocketList
_SOCKET_LIST_REGISTRY["NodeSocketShader"] = ShaderSocketList
_SOCKET_LIST_REGISTRY["NodeSocketFont"] = FontSocketList
_SOCKET_LIST_REGISTRY["NodeSocketSound"] = SoundSocketList

_SOCKET_GRID_REGISTRY["NodeSocketFloat"] = FloatSocketGrid
_SOCKET_GRID_REGISTRY["NodeSocketVector"] = VectorSocketGrid
_SOCKET_GRID_REGISTRY["NodeSocketInt"] = IntegerSocketGrid
_SOCKET_GRID_REGISTRY["NodeSocketBool"] = BooleanSocketGrid
