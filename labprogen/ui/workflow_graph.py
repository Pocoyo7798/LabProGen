"""Editable semantic workflow graph and presentation-only scene state.

The graph is derived from protocol action IDs and ``input`` references. Scene
positions are presentation state and never written back to action parameters.
Connection edits use the same validated semantic update path regardless of
whether the user drags nodes, ports, or uses the selection controls.
"""

from __future__ import annotations

import copy
import heapq
import json
import math
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import Qt, QPointF, QRectF, Signal, QTimer, QLineF
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPainterPathStroker, QPen, QPolygonF, QTransform
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
    QComboBox,
    QListWidget,
    QListWidgetItem,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from labprogen.core.config import action_display_name, canonical_action_name, migrate_action_params
from labprogen.linkml.adapter import convert_linkml_to_protocol
from labprogen.linkml.exporter import _step_semantic_id
from labprogen.linkml.loader import load_linkml_schema


_ACTION_REF = re.compile(r"^(?P<id>[^.\s]+)(?:\.(?P<output>[^.]+))?$")
_NODE_WIDTH = 250.0
_NODE_GAP_X = 100.0
_NODE_GAP_Y = 48.0
_COLLISION_GAP = 30.0
_CANVAS_BACKGROUND = QColor("#ffffff")
_GRID_MINOR = QColor("#f3f4f7")
_GRID_MAJOR = QColor("#e0e4eb")
_ACCENT_DEFAULT = QColor("#6b4cff")
_ACCENT_SEPARATE = QColor("#6b4cff")
_ACCENT_SUPPORT = QColor("#3498db")
_ACCENT_REPEAT = _ACCENT_SUPPORT
_ACCENT_GROUP = QColor("#14b8a6")
_CONNECTION_VALID = QColor("#228b5a")
_CONNECTION_INVALID = QColor("#d64545")
_GRAPH_WORLD_RECT = QRectF(-1_000_000.0, -1_000_000.0, 2_000_000.0, 2_000_000.0)


def _stable_scene_rect(bounds: QRectF) -> QRectF:
    """Keep a large stable canvas so node movement does not shift the view."""
    return _GRAPH_WORLD_RECT.united(bounds)


def _action_display_name(action: str) -> str:
    """Compatibility alias for the shared presentation label formatter."""
    return action_display_name(action)


def _paint_graph_grid(painter: QPainter, rect: QRectF, scale: float) -> None:
    step = 24.0 if scale >= 0.38 else 48.0 if scale >= 0.18 else 96.0
    major_step = step * 5.0
    left = math.floor(rect.left() / step) * step
    top = math.floor(rect.top() / step) * step
    minor_lines: list[QLineF] = []
    major_lines: list[QLineF] = []
    x = left
    while x <= rect.right():
        ratio = x / major_step
        (major_lines if math.isclose(ratio, round(ratio), abs_tol=1e-8) else minor_lines).append(
            QLineF(x, rect.top(), x, rect.bottom())
        )
        x += step
    y = top
    while y <= rect.bottom():
        ratio = y / major_step
        (major_lines if math.isclose(ratio, round(ratio), abs_tol=1e-8) else minor_lines).append(
            QLineF(rect.left(), y, rect.right(), y)
        )
        y += step
    painter.setPen(QPen(_GRID_MINOR, 1.0))
    painter.drawLines(minor_lines)
    painter.setPen(QPen(_GRID_MAJOR, 1.0))
    painter.drawLines(major_lines)


def _normalize_procedure_flows(
    protocol: dict[str, Any],
) -> tuple[dict[tuple[int, int], tuple[int, int]], list[str]]:
    """Merge legacy canvas segments into one main procedure record.

    Native files historically stored independent canvas chains in ``flows``.
    LinkML has one LabProcedure with a laboratory_actions collection, so main
    chains now become disconnected components in one record. Flows marked
    with ``chemical_block_id`` remain separate because they represent nested
    chemical-preparation procedures. The returned mapping migrates saved node
    positions from old flow/step coordinates to the normalized coordinates.
    """
    source_flows = protocol.get("flows", [])
    migration_warnings: list[str] = []
    if not isinstance(source_flows, list):
        source_flows = []
    main = [
        (index, flow) for index, flow in enumerate(source_flows)
        if isinstance(flow, dict) and "chemical_block_id" not in flow
    ]
    nested = [
        (index, flow) for index, flow in enumerate(source_flows)
        if isinstance(flow, dict) and "chemical_block_id" in flow
    ]
    if not main:
        main = [(None, {"flow_id": 1, "type": "horizontal", "is_explicit_first": False, "steps": []})]

    # Identify legacy IDs in their old local scope, then make them unique in
    # the new procedure while retaining references wherever their target was
    # unambiguous in its original segment.
    records: list[tuple[int | None, dict[str, Any], int, dict[str, Any], str]] = []
    global_counts: dict[str, int] = defaultdict(int)

    def legacy_semantic_id(step: dict[str, Any], flow_index: int | None, step_index: int) -> str:
        value = _step_semantic_id(step, flow_index or 0, step_index)
        if not isinstance(value, str) or not value.strip():
            return f"a{(flow_index or 0) + 1}_{step_index + 1}"
        return value

    for old_index, flow in main:
        steps = flow.get("steps", []) or []
        for step_index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            old_id = legacy_semantic_id(step, old_index, step_index)
            global_counts[old_id] += 1
            records.append((old_index, flow, step_index, step, old_id))

    if len(main) > 1:
        migration_warnings.append(
            f"Merged {len(main)} legacy canvas segments into one procedure; former segment starts remain disconnected."
        )

    used_ids: set[str] = {value for value, count in global_counts.items() if count == 1}
    remapped_ids = False
    assigned: dict[tuple[int | None, int], str] = {}
    next_id = 1
    for old_index, _flow, step_index, _step, old_id in records:
        identity = (old_index, step_index)
        if global_counts[old_id] == 1:
            assigned[identity] = old_id
            used_ids.add(old_id)
            continue
        # Keep the first occurrence of an ID. Later occurrences get fresh
        # schema-safe IDs; references are rewritten within each old segment.
        already_assigned = any(
            prior_id == old_id and assigned[(prior_flow, prior_step)] == old_id
            for prior_flow, _prior_raw, prior_step, _prior_record, prior_id in records
            if (prior_flow, prior_step) in assigned
        )
        if not already_assigned:
            assigned[identity] = old_id
            used_ids.add(old_id)
            continue
        while f"a{next_id}" in used_ids:
            next_id += 1
        replacement = f"a{next_id}"
        next_id += 1
        assigned[identity] = replacement
        used_ids.add(replacement)
        remapped_ids = True

    # If an old segment has an ID duplicated within itself, references to it
    # cannot be mapped safely. Preserve those values and surface the issue.
    ambiguous_ids: set[tuple[int | None, str]] = set()
    ambiguous_cross_references = False
    for old_index, flow in main:
        local_counts: dict[str, int] = defaultdict(int)
        for step_index, step in enumerate(flow.get("steps", []) or []):
            if isinstance(step, dict):
                local_id = legacy_semantic_id(step, old_index, step_index)
                local_counts[local_id] += 1
                params = step.get("params") or {}
                for field_name in ("input", "restart_at"):
                    value = params.get(field_name) if isinstance(params, dict) else None
                    match = _ACTION_REF.fullmatch(value) if field_name == "input" and isinstance(value, str) else None
                    target_id = match.group("id") if match else value if field_name == "restart_at" else None
                    if (isinstance(target_id, str) and global_counts.get(target_id, 0) > 1
                            and target_id not in local_counts):
                        ambiguous_cross_references = True
        ambiguous_ids.update((old_index, value) for value, count in local_counts.items() if count > 1)
    if ambiguous_ids:
        migration_warnings.append(
            "Some legacy action IDs are duplicated within a segment; their references were retained for manual review."
        )
    if ambiguous_cross_references:
        migration_warnings.append(
            "Some legacy references target IDs duplicated across segments; their original targets were retained for manual review."
        )
    if remapped_ids and not ambiguous_ids:
        migration_warnings.append("Legacy action IDs were made unique while consolidating the procedure.")

    def remap_reference(value: Any, old_index: int | None, field_name: str) -> Any:
        if not isinstance(value, str) or not value.strip():
            return value
        match = _ACTION_REF.fullmatch(value) if field_name == "input" else re.fullmatch(r"([^\s.]+)", value)
        if match is None:
            return value
        old_id = match.group("id") if field_name == "input" else match.group(1)
        if (old_index, old_id) in ambiguous_ids:
            return value
        target = next(
            (assigned[(old_index, candidate_index)]
             for source_index, _flow, candidate_index, _candidate, candidate_id in records
             if source_index == old_index and candidate_id == old_id
             and (old_index, candidate_index) in assigned),
            None,
        )
        if target is None:
            return value
        if field_name == "input":
            output = match.group("output")
            return target + (f".{output}" if output else "")
        return target

    primary = copy.deepcopy(main[0][1])
    primary_steps: list[Any] = []
    segment_metadata: list[dict[str, Any]] = []
    layout_map: dict[tuple[int, int], tuple[int, int]] = {}
    for segment_number, (old_index, flow) in enumerate(main):
        original_steps = flow.get("steps", []) or []
        start = len(primary_steps)
        first_action_index = next(
            (index for index, step in enumerate(original_steps) if isinstance(step, dict)),
            None,
        )
        for step_index, original_step in enumerate(original_steps):
            new_step = copy.deepcopy(original_step)
            new_index = len(primary_steps)
            layout_map[(old_index if old_index is not None else -1, step_index)] = (0, new_index)
            if isinstance(new_step, dict):
                params = new_step.setdefault("params", {})
                if isinstance(params, dict):
                    old_id = legacy_semantic_id(original_step, old_index, step_index)
                    params["id"] = assigned.get((old_index, step_index), old_id)
                    if "input" in params:
                        params["input"] = remap_reference(params.get("input"), old_index, "input")
                    if "restart_at" in params:
                        params["restart_at"] = remap_reference(params.get("restart_at"), old_index, "restart_at")
                    # Separate old canvas segments remain disconnected. An
                    # explicit null prevents exporter list-order inference.
                    if (segment_number and step_index == first_action_index
                            and not params.get("input")):
                        params["input"] = None
            primary_steps.append(new_step)
        end = len(primary_steps)
        if len(main) > 1:
            segment_metadata.append({
                "flow_id": copy.deepcopy(flow.get("flow_id", old_index + 1 if old_index is not None else 1)),
                "step_range": [start, end],
                "metadata": {key: copy.deepcopy(value) for key, value in flow.items() if key != "steps"},
            })
    primary["steps"] = primary_steps

    normalized: list[dict[str, Any]] = [primary]
    old_flow_to_new: dict[int, int] = {}
    for old_index, _flow in main:
        if old_index is not None:
            old_flow_to_new[old_index] = 0
    for old_index, flow in nested:
        new_index = len(normalized)
        nested_copy = copy.deepcopy(flow)
        # Materialize fallback IDs before reindexing so saved semantic
        # references do not change merely because main segments were merged.
        for step_index, step in enumerate(nested_copy.get("steps", []) or []):
            if not isinstance(step, dict):
                continue
            params = step.setdefault("params", {})
            if isinstance(params, dict):
                params.setdefault("id", legacy_semantic_id(step, old_index, step_index))
        normalized.append(nested_copy)
        old_flow_to_new[old_index] = new_index
        for step_index, _step in enumerate(nested_copy.get("steps", []) or []):
            layout_map[(old_index, step_index)] = (new_index, step_index)

    # Remap only when consolidation or reordering changed the native layout.
    changed = len(normalized) != len(source_flows) or any(
        old_flow_to_new.get(index, index) != index for index in range(len(source_flows))
    )
    layout = protocol.get("graph_layout")
    if changed and isinstance(layout, dict):
        positions = layout.get("positions")
        if isinstance(positions, dict):
            migrated_positions = {}
            for key, position in positions.items():
                match = re.fullmatch(r"flow:(\d+):step:(\d+)", str(key))
                if match:
                    old_flow_index, old_step_index = int(match.group(1)), int(match.group(2))
                    target = layout_map.get((old_flow_index, old_step_index))
                    if target is not None:
                        migrated_positions[f"flow:{target[0]}:step:{target[1]}"] = copy.deepcopy(position)
                        continue
                migrated_positions[key] = copy.deepcopy(position)
            layout["positions"] = migrated_positions
    if segment_metadata:
        layout = protocol.setdefault("graph_layout", {})
        if isinstance(layout, dict):
            layout.setdefault("legacy_flow_segments", segment_metadata)
    protocol["flows"] = normalized
    if changed or "total_flows" in protocol:
        protocol["total_flows"] = len(normalized)
    return layout_map, migration_warnings


@dataclass
class GraphNode:
    """One procedure action, retaining its native protocol record."""

    key: str
    flow_index: int
    step_index: int
    flow_id: Any
    semantic_id: str
    action: str
    params: dict[str, Any]
    original_step: dict[str, Any]
    outputs: tuple[str, ...] = ()
    named_output_contract: bool = False
    effective_input: str | None = None
    input_summary: str = "No input connected"
    restart_summary: str = "No restart target connected"
    diagnostics: list[str] = field(default_factory=list)

    @property
    def output_names(self) -> tuple[str | None, ...]:
        if self.has_named_outputs:
            return tuple(self.outputs)
        return (None,)

    @property
    def has_named_outputs(self) -> bool:
        return self.named_output_contract

    @property
    def chemical_names(self) -> tuple[str, ...]:
        names = []
        for chemical in self.original_step.get("chemicals", []) or []:
            if not isinstance(chemical, dict):
                continue
            params = chemical.get("params") or {}
            name = params.get("name") or chemical.get("chemical")
            if name:
                names.append(str(name))
        inline = self.params.get("chemical")
        if isinstance(inline, list):
            for chemical in inline:
                if isinstance(chemical, dict) and chemical.get("name"):
                    names.append(str(chemical["name"]))
        return tuple(names)


@dataclass(frozen=True)
class GraphEdge:
    """A resolved semantic relationship between action nodes."""

    source_key: str
    target_key: str
    output_name: str | None = None
    kind: str = "input"


@dataclass
class GraphFlow:
    """A native envelope record retained for the main/nested procedures."""

    flow_index: int
    flow_id: Any
    node_keys: list[str]
    original_flow: dict[str, Any]
    component_count: int = 0


class SemanticWorkflowGraph:
    """A single-procedure graph with compatibility records for nested preparations."""

    def __init__(self, protocol_data: dict[str, Any]):
        if isinstance(protocol_data, dict) and "activities" in protocol_data and "flows" not in protocol_data:
            protocol_data = convert_linkml_to_protocol(protocol_data)
        self.protocol = copy.deepcopy(protocol_data)
        _position_migration, self.migration_warnings = _normalize_procedure_flows(self.protocol)
        self.protocol_name = str(self.protocol.get("protocol_name", ""))
        saved_layout = self.protocol.get("graph_layout")
        self.presentation_state = copy.deepcopy(saved_layout) if isinstance(saved_layout, dict) else {}
        self.presentation_state.setdefault("version", 1)
        for key in ("positions", "complex_groups", "view"):
            if not isinstance(self.presentation_state.get(key), dict):
                self.presentation_state[key] = {}
        if not isinstance(self.presentation_state.get("edge_routes"), dict):
            self.presentation_state["edge_routes"] = {}
        complex_metadata = self.protocol.get("complex_action_groups") or {}
        legacy_collapsed = bool(complex_metadata.get("collapsed", False)) if isinstance(complex_metadata, dict) else False
        group_ids = {
            str(step.get("complex_group_id"))
            for flow in self.protocol.get("flows", []) or []
            for step in flow.get("steps", []) or []
            if isinstance(step, dict) and step.get("complex_group_id")
        }
        for group_id in group_ids:
            self.presentation_state["complex_groups"].setdefault(
                group_id, {"collapsed": legacy_collapsed}
            )
        self.nodes: dict[str, GraphNode] = {}
        self.flows: list[GraphFlow] = []
        self.edges: list[GraphEdge] = []
        self.warnings: list[str] = []
        schema = load_linkml_schema()

        raw_flows = self.protocol.get("flows", []) or []
        for flow_index, raw_flow in enumerate(raw_flows):
            flow_id = raw_flow.get("flow_id", flow_index + 1)
            steps = raw_flow.get("steps", []) or []
            flow = GraphFlow(flow_index, flow_id, [], copy.deepcopy(raw_flow))
            self.flows.append(flow)
            flow_nodes: list[GraphNode] = []

            for step_index, original_step in enumerate(steps):
                if not isinstance(original_step, dict):
                    self.warnings.append(
                        f"Saved procedure segment {flow_id}: step {step_index + 1} is not an action record and was retained outside the graph."
                    )
                    continue
                action = canonical_action_name(str(original_step.get("action", "")))
                params = migrate_action_params(action, original_step.get("params") or {})
                semantic_id = _step_semantic_id(original_step, flow_index, step_index)
                key = f"flow:{flow_index}:step:{step_index}"
                outputs = self._outputs_for(action, params, schema)
                node = GraphNode(
                    key=key,
                    flow_index=flow_index,
                    step_index=step_index,
                    flow_id=flow_id,
                    semantic_id=str(semantic_id),
                    action=action,
                    params=params,
                    original_step=copy.deepcopy(original_step),
                    outputs=outputs,
                    named_output_contract=self._has_named_output_contract(action, params, schema),
                )
                self.nodes[key] = node
                flow.node_keys.append(key)
                flow_nodes.append(node)

        self._rebuild_relationships()

    @staticmethod
    def _outputs_for(action: str, params: dict[str, Any], schema: dict[str, Any]) -> tuple[str, ...]:
        del action
        method = params.get("method")
        method_name = method.get("type") if isinstance(method, dict) else None
        method_definition = schema.get("classes", {}).get(method_name, {})
        enum_name = method_definition.get("annotations", {}).get("outputs")
        permissible = schema.get("enums", {}).get(enum_name, {}).get("permissible_values", {})
        return tuple(permissible.keys())

    @staticmethod
    def _has_named_output_contract(
        action: str, params: dict[str, Any], schema: dict[str, Any]
    ) -> bool:
        """Read named-output capability from the LinkML action/method metadata."""
        classes = schema.get("classes", {})
        pending = [action]
        visited: set[str] = set()
        while pending:
            class_name = pending.pop()
            if class_name in visited:
                continue
            visited.add(class_name)
            definition = classes.get(class_name, {})
            if "method" in (definition.get("slots") or []):
                return True
            parent = definition.get("is_a")
            if isinstance(parent, str):
                pending.append(parent)
        method = params.get("method")
        method_name = method.get("type") if isinstance(method, dict) else None
        method_definition = classes.get(method_name, {})
        return bool(method_definition.get("annotations", {}).get("outputs"))

    def _resolve_flow_edges(self, flow: GraphFlow, nodes: list[GraphNode]) -> None:
        by_id: dict[str, list[GraphNode]] = defaultdict(list)
        for node in nodes:
            by_id[node.semantic_id].append(node)

        for index, node in enumerate(nodes):
            value = node.params.get("input")
            raw_params = node.original_step.get("params") or {}
            explicitly_disconnected = "input" in raw_params and value is None
            if value is None or (isinstance(value, str) and not value.strip()):
                if explicitly_disconnected:
                    if index == 0:
                        continue
                    node.diagnostics.append("Action has no normal input connection.")
                    continue
                if index == 0:
                    continue
                previous = nodes[index - 1]
                # Match the established exporter rule for sequential legacy
                # records. Separate outputs cannot be inferred from position.
                if not previous.has_named_outputs:
                    value = previous.semantic_id
            if not isinstance(value, str) or not value.strip():
                node.diagnostics.append("Input relationship is unresolved.")
                continue
            node.effective_input = value
            match = _ACTION_REF.fullmatch(value)
            if not match:
                node.diagnostics.append(f"Invalid input reference: {value!r}.")
                continue
            source_id = match.group("id")
            output_name = match.group("output")
            candidates = by_id.get(source_id, [])
            if len(candidates) != 1:
                reason = "unknown" if not candidates else "ambiguous because the action ID is duplicated"
                node.diagnostics.append(f"Input target is {reason} in this procedure.")
                continue
            source = candidates[0]
            if source.step_index >= node.step_index:
                node.diagnostics.append("Input target is not an earlier action in this procedure.")
                continue
            if source.has_named_outputs:
                if output_name is None:
                    node.diagnostics.append("Input from Separate must identify a named output.")
                    continue
                if output_name not in source.outputs:
                    method = source.params.get("method")
                    method_name = method.get("type", "this method") if isinstance(method, dict) else "this method"
                    node.diagnostics.append(
                        f"{output_name!r} is not an output of {method_name}."
                    )
                    continue
            elif output_name is not None:
                node.diagnostics.append(f"Source action has no named output {output_name!r}.")
                continue
            self.edges.append(GraphEdge(source.key, node.key, output_name))

    def _resolve_restart_edges(self, flow: GraphFlow, nodes: list[GraphNode]) -> None:
        by_id: dict[str, list[GraphNode]] = defaultdict(list)
        for node in nodes:
            by_id[node.semantic_id].append(node)
        for repeat in (node for node in nodes if node.action == "Repeat"):
            value = repeat.params.get("restart_at")
            if not isinstance(value, str) or not value.strip():
                repeat.diagnostics.append("Repeat has no restart target.")
                continue
            match = _ACTION_REF.fullmatch(value)
            if match is None or match.group("output") is not None:
                repeat.diagnostics.append("Invalid Repeat restart reference.")
                continue
            candidates = by_id.get(match.group("id"), [])
            if len(candidates) != 1:
                reason = "unknown" if not candidates else "ambiguous because the action ID is duplicated"
                repeat.diagnostics.append(
                    f"Repeat restart target is {reason} in this procedure."
                )
                continue
            target = candidates[0]
            if target.step_index >= repeat.step_index:
                repeat.diagnostics.append("Repeat.restart_at must identify an earlier action.")
                continue
            self.edges.append(GraphEdge(repeat.key, target.key, kind="restart_at"))

    def _diagnose_repeat_loops(self, nodes: list[GraphNode]) -> None:
        intervals: list[tuple[int, int, GraphNode, GraphNode]] = []
        by_id: dict[str, list[GraphNode]] = defaultdict(list)
        for node in nodes:
            by_id[node.semantic_id].append(node)
        for repeat in (node for node in nodes if node.action == "Repeat"):
            restart = repeat.params.get("restart_at")
            if not isinstance(restart, str):
                continue
            targets = by_id.get(restart, [])
            if len(targets) != 1:
                continue
            start = targets[0]
            if start.step_index >= repeat.step_index:
                continue
            if repeat.effective_input:
                match = _ACTION_REF.fullmatch(repeat.effective_input)
                input_sources = by_id.get(match.group("id"), []) if match else []
                if len(input_sources) == 1 and input_sources[0].step_index < start.step_index:
                    repeat.diagnostics.append(
                        "Repeat.input must refer to an output produced inside the loop beginning at restart_at."
                    )
            intervals.append((start.step_index, repeat.step_index, repeat, start))

        for index, (left_start, left_end, left_repeat, _) in enumerate(intervals):
            for right_start, right_end, right_repeat, _ in intervals[index + 1:]:
                if left_start == right_start and left_end == right_end:
                    message = "Repeat loops cannot define the same interval."
                elif left_start < right_start < left_end < right_end or right_start < left_start < right_end < left_end:
                    message = "Repeat loops overlap without being fully nested."
                else:
                    continue
                left_repeat.diagnostics.append(message)
                right_repeat.diagnostics.append(message)

    def _write_node_param(self, node: GraphNode, name: str, value: Any) -> None:
        """Keep the graph's semantic payload and source records in sync."""
        node.params[name] = value
        node.original_step.setdefault("params", {})[name] = value
        self.protocol["flows"][node.flow_index]["steps"][node.step_index].setdefault("params", {})[name] = value
        self.flows[node.flow_index].original_flow["steps"][node.step_index].setdefault("params", {})[name] = value

    def update_action_params(self, key: str, values: dict[str, Any]) -> GraphNode:
        """Replace editable action fields while graph relationships keep ownership."""
        node = self.nodes.get(key)
        if node is None:
            raise ValueError("The action node no longer exists.")
        current = node.params
        updated = migrate_action_params(node.action, copy.deepcopy(values or {}))
        for structural in ("id", "input", "restart_at"):
            if structural in current:
                updated[structural] = copy.deepcopy(current[structural])
        updated["id"] = node.semantic_id
        step = self.protocol["flows"][node.flow_index]["steps"][node.step_index]
        step["params"] = copy.deepcopy(updated)
        node.original_step["params"] = copy.deepcopy(updated)
        self.flows[node.flow_index].original_flow["steps"][node.step_index]["params"] = copy.deepcopy(updated)
        node.params = updated
        node.outputs = self._outputs_for(node.action, updated, load_linkml_schema())
        self._refresh_complex_group_record(node.original_step.get("complex_group_id"))
        self._rebuild_relationships()
        return node

    def attached_chemicals(self, key: str) -> list[dict[str, Any]]:
        node = self.nodes.get(key)
        if node is None:
            raise ValueError("The action node no longer exists.")
        return copy.deepcopy(node.original_step.get("chemicals") or [])

    def set_attached_chemicals(self, key: str, chemicals: list[dict[str, Any]]) -> None:
        node = self.nodes.get(key)
        if node is None:
            raise ValueError("The action node no longer exists.")
        from labprogen.core.capabilities import can_attach_chemical_blocks

        if chemicals and not can_attach_chemical_blocks(node.action):
            raise ValueError(f"{_action_display_name(node.action)} has no chemical attachment relationship in the schema.")
        current_ids = {item.get("block_id") for item in node.original_step.get("chemicals", []) or []
                       if isinstance(item, dict)}
        used_ids: set[int] = set()
        for flow in self.protocol.get("flows", []) or []:
            for step in flow.get("steps", []) or []:
                if not isinstance(step, dict):
                    continue
                block_id = step.get("block_id")
                if isinstance(block_id, int) and not isinstance(block_id, bool):
                    used_ids.add(block_id)
                for item in step.get("chemicals", []) or []:
                    if isinstance(item, dict) and isinstance(item.get("block_id"), int):
                        used_ids.add(item["block_id"])
        used_ids.difference_update(value for value in current_ids if isinstance(value, int))
        next_id = self._next_block_id(self.protocol)
        cleaned = []
        for chemical in chemicals:
            if not isinstance(chemical, dict) or not isinstance(chemical.get("chemical"), str):
                raise ValueError("Each attached chemical needs a chemical type and parameter record.")
            item = copy.deepcopy(chemical)
            block_id = item.get("block_id")
            if not isinstance(block_id, int) or isinstance(block_id, bool) or block_id in used_ids:
                while next_id in used_ids:
                    next_id += 1
                block_id = next_id
                next_id += 1
            used_ids.add(block_id)
            item["block_id"] = block_id
            item.setdefault("params", {})
            cleaned.append(item)
        step = self.protocol["flows"][node.flow_index]["steps"][node.step_index]
        if cleaned:
            step["chemicals"] = copy.deepcopy(cleaned)
            node.original_step["chemicals"] = copy.deepcopy(cleaned)
            self.flows[node.flow_index].original_flow["steps"][node.step_index]["chemicals"] = copy.deepcopy(cleaned)
        else:
            step.pop("chemicals", None)
            node.original_step.pop("chemicals", None)
            self.flows[node.flow_index].original_flow["steps"][node.step_index].pop("chemicals", None)
        self._rebuild_relationships()

    def _group_records(self) -> list[dict[str, Any]]:
        metadata = self.protocol.setdefault("complex_action_groups", {"version": 1, "groups": []})
        if not isinstance(metadata, dict):
            raise ValueError("Complex action metadata is malformed.")
        metadata.setdefault("version", 1)
        records = metadata.setdefault("groups", [])
        if not isinstance(records, list):
            raise ValueError("Complex action group records must be a list.")
        return records

    def _refresh_complex_group_record(self, group_id: Any) -> None:
        if not isinstance(group_id, str) or not group_id:
            return
        members = sorted(
            (node for node in self.nodes.values()
             if node.original_step.get("complex_group_id") == group_id),
            key=lambda item: (item.flow_index, item.step_index),
        )
        records = self._group_records()
        record = next((item for item in records if item.get("group_id") == group_id), None)
        if not members:
            records[:] = [item for item in records if item.get("group_id") != group_id]
            self.presentation_state["complex_groups"].pop(group_id, None)
            return
        if record is None:
            record = {"group_id": group_id, "name": members[0].original_step.get("complex_action_name") or group_id}
            records.append(record)
        from labprogen.complex.actions import ComplexActionParameter, build_parameter_bindings

        steps = []
        for member in members:
            params = {key: copy.deepcopy(value) for key, value in member.params.items()
                      if key not in {"id", "input", "restart_at"}}
            steps.append({"action": member.action, "params": params})
        generated = build_parameter_bindings(steps)
        old = [ComplexActionParameter.from_dict(item) for item in record.get("parameters", [])
               if isinstance(item, dict)]
        old_by_key: dict[tuple[str, str], list[ComplexActionParameter]] = defaultdict(list)
        for binding in old:
            old_by_key[(binding.action, binding.param_key)].append(binding)
        for binding in generated:
            candidates = old_by_key.get((binding.action, binding.param_key), [])
            if candidates:
                prior = candidates.pop(0)
                binding.display_name = prior.display_name
                binding.editable = prior.editable
                binding.unit = prior.unit
                binding.default_value = prior.default_value
        record["parameters"] = [binding.to_dict() for binding in generated]

    @staticmethod
    def _next_block_id(protocol: dict[str, Any]) -> int:
        used: set[int] = set()

        def visit(step: Any) -> None:
            if not isinstance(step, dict):
                return
            for name in ("block_id", "source_block_id"):
                value = step.get(name)
                if isinstance(value, int) and not isinstance(value, bool):
                    used.add(value)
            for chemical in step.get("chemicals", []) or []:
                if isinstance(chemical, dict) and isinstance(chemical.get("block_id"), int):
                    used.add(chemical["block_id"])
            visit(step.get("subproduct_branch"))
            for branch in step.get("subproducts", []) or []:
                visit(branch)

        for flow in protocol.get("flows", []) or []:
            for step in flow.get("steps", []) or []:
                visit(step)
        return max(used, default=0) + 1

    def add_attached_chemical(self, key: str, chemical_type: str, params: dict[str, Any]) -> dict[str, Any]:
        node = self.nodes.get(key)
        if node is None:
            raise ValueError("The action node no longer exists.")
        from labprogen.core.capabilities import can_attach_chemical_blocks
        from labprogen.core.config import canonical_chemical_name

        if not can_attach_chemical_blocks(node.action):
            raise ValueError(f"{_action_display_name(node.action)} has no chemical attachment relationship in the schema.")
        record = {
            "block_id": self._next_block_id(self.protocol),
            "chemical": canonical_chemical_name(chemical_type),
            "params": {key: copy.deepcopy(value) for key, value in (params or {}).items()
                       if key not in {"chemical_type", "type"}},
        }
        chemicals = self.attached_chemicals(key)
        chemicals.append(record)
        self.set_attached_chemicals(key, chemicals)
        return record

    def update_attached_chemical(self, key: str, index: int, chemical_type: str, params: dict[str, Any]) -> None:
        chemicals = self.attached_chemicals(key)
        if index < 0 or index >= len(chemicals):
            raise ValueError("The chemical entity no longer exists.")
        from labprogen.core.config import canonical_chemical_name

        chemicals[index] = {
            "block_id": chemicals[index].get("block_id"),
            "chemical": canonical_chemical_name(chemical_type),
            "params": {name: copy.deepcopy(value) for name, value in (params or {}).items()
                       if name not in {"chemical_type", "type"}},
        }
        self.set_attached_chemicals(key, chemicals)

    def remove_attached_chemical(self, key: str, index: int) -> None:
        chemicals = self.attached_chemicals(key)
        if index < 0 or index >= len(chemicals):
            raise ValueError("The chemical entity no longer exists.")
        chemicals.pop(index)
        self.set_attached_chemicals(key, chemicals)

    def group_actions(self, keys: list[str], name: str) -> str:
        name = str(name).strip()
        members = [self.nodes.get(key) for key in dict.fromkeys(keys)]
        if not name or not members or any(member is None for member in members):
            raise ValueError("Select existing actions and enter a group name.")
        flow_indices = {member.flow_index for member in members if member is not None}
        if len(flow_indices) != 1:
            raise ValueError("Complex-action members must belong to the same procedure.")
        members = sorted(members, key=lambda item: item.step_index)
        if any(member.original_step.get("complex_group_id") for member in members):
            raise ValueError("Ungroup selected actions before assigning them to another group.")
        if [member.step_index for member in members] != list(range(members[0].step_index, members[-1].step_index + 1)):
            raise ValueError("Complex-action members must be contiguous in the procedure action list.")
        ids = {str(step.get("complex_group_id")) for flow in self.protocol.get("flows", []) or []
               for step in flow.get("steps", []) or [] if step.get("complex_group_id")}
        suffix = 1
        while f"complex_{suffix}" in ids:
            suffix += 1
        group_id = f"complex_{suffix}"
        for index, node in enumerate(members):
            for record in (node.original_step,
                           self.protocol["flows"][node.flow_index]["steps"][node.step_index],
                           self.flows[node.flow_index].original_flow["steps"][node.step_index]):
                record.update(part_of_complex_action=True, complex_group_id=group_id,
                              complex_action_name=name, complex_step_index=index)
        self._group_records().append({"group_id": group_id, "name": name, "parameters": []})
        self.presentation_state["complex_groups"][group_id] = {"collapsed": False}
        self._refresh_complex_group_record(group_id)
        return group_id

    def update_group_membership(self, group_id: str, member_keys: list[str]) -> None:
        unique_keys = list(dict.fromkeys(member_keys))
        selected = [self.nodes.get(key) for key in unique_keys]
        if any(node is None for node in selected):
            raise ValueError("Every group member must be an existing action node.")
        current = [node for node in self.nodes.values()
                   if node.original_step.get("complex_group_id") == group_id]
        if not current:
            raise ValueError("The complex action group is no longer available.")
        name = next((node.original_step.get("complex_action_name") for node in current
                     if node.original_step.get("complex_action_name")), group_id)
        if not selected:
            for node in current:
                self._set_group_marker(node, None, None)
            self._refresh_complex_group_record(group_id)
            self._rebuild_relationships()
            return
        flows = {node.flow_index for node in selected}
        if len(flows) != 1 or any(node.flow_index != current[0].flow_index for node in selected):
            raise ValueError("All members of a complex action must stay in one procedure.")
        selected.sort(key=lambda item: item.step_index)
        if [node.step_index for node in selected] != list(range(selected[0].step_index, selected[-1].step_index + 1)):
            raise ValueError("Complex-action members must be contiguous in the procedure action list.")
        if any(node.original_step.get("complex_group_id") not in (None, group_id) for node in selected):
            raise ValueError("An action already belongs to another complex-action group.")
        selected_keys = {node.key for node in selected}
        for node in current:
            if node.key not in selected_keys:
                self._set_group_marker(node, None, None)
        for index, node in enumerate(selected):
            self._set_group_marker(node, group_id, name, index)
        self._refresh_complex_group_record(group_id)
        self._rebuild_relationships()

    def _set_group_marker(self, node: GraphNode, group_id: str | None, name: str | None,
                          index: int | None = None) -> None:
        keys = ("part_of_complex_action", "complex_group_id", "complex_action_name", "complex_step_index")
        for record in (node.original_step,
                       self.protocol["flows"][node.flow_index]["steps"][node.step_index],
                       self.flows[node.flow_index].original_flow["steps"][node.step_index]):
            for field_name in keys:
                record.pop(field_name, None)
            if group_id:
                record.update(part_of_complex_action=True, complex_group_id=group_id,
                              complex_action_name=name or group_id, complex_step_index=index)

    def remove_action_node(self, key: str) -> GraphNode:
        node = self.nodes.get(key)
        if node is None:
            raise ValueError("The action node no longer exists.")
        group_id = node.original_step.get("complex_group_id")
        if group_id:
            remaining = [member.key for member in self.nodes.values()
                         if member.key != key and member.original_step.get("complex_group_id") == group_id]
            self.update_group_membership(str(group_id), remaining)
        flow = self.flows[node.flow_index]
        stored_flow = self.protocol["flows"][node.flow_index]
        for other in self.nodes.values():
            if other.key == key or other.flow_index != node.flow_index:
                continue
            input_ref = other.params.get("input")
            match = _ACTION_REF.fullmatch(input_ref) if isinstance(input_ref, str) else None
            if match and match.group("id") == node.semantic_id:
                self._write_node_param(other, "input", None)
            if other.action == "Repeat" and other.params.get("restart_at") == node.semantic_id:
                self._write_node_param(other, "restart_at", None)
        stored_flow["steps"].pop(node.step_index)
        flow.original_flow["steps"].pop(node.step_index)
        flow.node_keys.remove(key)
        del self.nodes[key]
        self.presentation_state["positions"].pop(key, None)
        for new_index, member_key in enumerate(flow.node_keys):
            member = self.nodes[member_key]
            member.step_index = new_index
            source_step = stored_flow["steps"][new_index]
            member.original_step = copy.deepcopy(source_step)
            member.params = member.original_step.setdefault("params", {})
            flow.original_flow["steps"][new_index] = copy.deepcopy(source_step)
        if group_id and not self.nodes_in_group(str(group_id)):
            self._refresh_complex_group_record(group_id)
        self.protocol["total_flows"] = len(self.protocol.get("flows", []))
        self._rebuild_relationships()
        return node

    def nodes_in_group(self, group_id: str) -> list[GraphNode]:
        return [node for node in self.nodes.values()
                if node.original_step.get("complex_group_id") == group_id]

    def validate_restart_connection(self, repeat_key: str, target_key: str) -> str | None:
        repeat = self.nodes.get(repeat_key)
        target = self.nodes.get(target_key)
        if repeat is None or target is None:
            return "Both Repeat and restart target must be existing action nodes."
        if repeat.action != "Repeat":
            return "Only a Repeat action can own a restart_at relationship."
        if repeat.flow_index != target.flow_index:
            return "A Repeat restart target must stay within the same procedure."
        if target.key == repeat.key:
            return "A Repeat action cannot restart at itself."
        if re.fullmatch(r"[^.\s]+", target.semantic_id) is None:
            return "Restart target cannot be referenced by the workflow model."
        target_ids = [
            node for node in self.nodes.values()
            if node.flow_index == target.flow_index and node.semantic_id == target.semantic_id
        ]
        if len(target_ids) != 1:
            return "Restart target is ambiguous in this procedure."

        try:
            self._plan_action_order(
                repeat.flow_index,
                proposed_restart=(repeat_key, target_key),
                replace_repeat=repeat_key,
            )
        except ValueError as exc:
            return str(exc)
        return None

    def connect_restart(self, repeat_key: str, target_key: str) -> GraphEdge:
        reason = self.validate_restart_connection(repeat_key, target_key)
        if reason:
            raise ValueError(reason)
        repeat = self.nodes[repeat_key]
        target = self.nodes[target_key]
        repeat_id = repeat.semantic_id
        order = self._plan_action_order(
            repeat.flow_index,
            proposed_restart=(repeat_key, target_key),
            replace_repeat=repeat_key,
        )
        self._write_node_param(repeat, "restart_at", target.semantic_id)
        if order != self.flows[repeat.flow_index].node_keys:
            self._apply_action_order(repeat.flow_index, order)
        self._rebuild_relationships()
        resolved_repeat = next(node for node in self.nodes.values() if node.semantic_id == repeat_id)
        return next(edge for edge in self.edges if edge.kind == "restart_at" and edge.source_key == resolved_repeat.key)

    def disconnect_restart(self, repeat_key: str) -> None:
        repeat = self.nodes.get(repeat_key)
        if repeat is None or repeat.action != "Repeat":
            raise ValueError("Restart relationship owner must be an existing Repeat action.")
        self._write_node_param(repeat, "restart_at", None)
        self._rebuild_relationships()

    def _main_procedure_record_index(self) -> int:
        """Return the legacy envelope index for the single main procedure."""
        for index, record in enumerate(self.flows):
            if "chemical_block_id" not in record.original_flow:
                return index
        raise ValueError("The current procedure has no action collection.")

    def add_action_node(self, action: str, params: dict[str, Any] | None = None) -> GraphNode:
        """Append a new schema action, awaiting its predecessor connection."""
        action = canonical_action_name(action)
        record_index = self._main_procedure_record_index()
        record = self.flows[record_index]
        node_params = migrate_action_params(action, copy.deepcopy(params or {}))
        node_params["id"] = self.next_action_id()
        node_params["input"] = None

        def collect_block_ids(step: Any, block_ids: set[int]) -> None:
            if not isinstance(step, dict):
                return
            for key in ("block_id", "source_block_id"):
                value = step.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    block_ids.add(value)
            for chemical in step.get("chemicals", []) or []:
                if isinstance(chemical, dict) and isinstance(chemical.get("block_id"), int):
                    block_ids.add(chemical["block_id"])
            collect_block_ids(step.get("subproduct_branch"), block_ids)
            for child in step.get("subproducts", []) or []:
                collect_block_ids(child, block_ids)

        block_ids: set[int] = set()
        for raw_flow in self.protocol.get("flows", []) or []:
            for existing_step in raw_flow.get("steps", []) or []:
                collect_block_ids(existing_step, block_ids)
        step_data = {
            "block_id": max(block_ids, default=0) + 1,
            "action": action,
            "params": copy.deepcopy(node_params),
        }
        flow_data = self.protocol["flows"][record_index]
        step_index = len(flow_data.get("steps", []) or [])
        if step_index == 0:
            flow_data["is_explicit_first"] = True
            record.original_flow["is_explicit_first"] = True
        key = f"flow:{record_index}:step:{step_index}"
        suffix = 1
        while key in self.nodes:
            key = f"flow:{record_index}:added:{suffix}"
            suffix += 1
        schema = load_linkml_schema()
        outputs = self._outputs_for(action, node_params, schema)
        node = GraphNode(
            key=key,
            flow_index=record_index,
            step_index=step_index,
            flow_id=record.flow_id,
            semantic_id=node_params["id"],
            action=action,
            params=node_params,
            original_step=copy.deepcopy(step_data),
            outputs=outputs,
            named_output_contract=self._has_named_output_contract(action, node_params, schema),
        )
        flow_data.setdefault("steps", []).append(copy.deepcopy(step_data))
        record.original_flow.setdefault("steps", []).append(copy.deepcopy(step_data))
        record.node_keys.append(key)
        self.nodes[key] = node
        self._rebuild_relationships()
        return node

    def next_action_id(self) -> str:
        """Return the ID the next graph-created action will receive."""
        record_index = self._main_procedure_record_index()
        used_ids = {self.nodes[key].semantic_id for key in self.flows[record_index].node_keys}
        suffix = 1
        while f"a{suffix}" in used_ids:
            suffix += 1
        return f"a{suffix}"

    def add_complex_action_group(self, definition: Any, parameters: list[Any]) -> list[GraphNode]:
        """Materialize a registered complex-action recipe as graph member nodes."""
        from labprogen.complex.actions import apply_parameter_values

        expanded = apply_parameter_values(definition.steps, parameters)
        if not expanded:
            raise ValueError("The complex action has no materialized action steps.")
        from labprogen.linkml.adapter import get_linkml_step_class

        old_id_positions: dict[str, list[int]] = defaultdict(list)
        planned: list[tuple[str, dict[str, Any], Any, Any, bool]] = []
        schema = load_linkml_schema()
        for index, raw_step in enumerate(expanded):
            action = canonical_action_name(str(raw_step.get("action", "")))
            if not action or action == "ComplexAction" or not get_linkml_step_class(action):
                raise ValueError(f"Complex-action step {action!r} is not an expanded LinkML action.")
            params = migrate_action_params(action, copy.deepcopy(raw_step.get("params") or {}))
            explicit_input = "input" in params
            old_id = params.pop("id", None)
            old_input = params.pop("input", None)
            old_restart = params.pop("restart_at", None)
            if old_id is not None:
                old_id_positions[str(old_id)].append(index)
            planned.append((action, params, old_input, old_restart, explicit_input))
        for index, (action, params, old_input, old_restart, _explicit_input) in enumerate(planned):
            if isinstance(old_input, str) and old_input.strip():
                match = _ACTION_REF.fullmatch(old_input)
                targets = old_id_positions.get(match.group("id"), []) if match else []
                if len(targets) != 1 or targets[0] >= index:
                    raise ValueError(
                        f"Action {index + 1} ({_action_display_name(action)}) input must refer "
                        "to exactly one earlier member action. Review the graph connection and order."
                    )
                source_index = targets[0]
                source_action, source_params, _, _, _ = planned[source_index]
                source_outputs = self._outputs_for(source_action, source_params, schema)
                output_name = match.group("output") if match else None
                source_has_named_outputs = self._has_named_output_contract(
                    source_action, source_params, schema
                )
                if source_has_named_outputs and output_name not in source_outputs:
                    raise ValueError(
                        f"Complex-action input must name a valid output of {_action_display_name(source_action)}."
                    )
                if not source_has_named_outputs and output_name is not None:
                    raise ValueError("Complex-action input names an output that the source action does not provide.")
            if isinstance(old_restart, str) and old_restart.strip():
                targets = old_id_positions.get(old_restart, [])
                if len(targets) != 1 or targets[0] >= index or action != "Repeat":
                    raise ValueError(
                        f"Repeat action {index + 1} must restart at exactly one earlier member action."
                    )
        group_id = self._next_complex_group_id()
        members: list[GraphNode] = []
        old_ids: dict[str, str] = {}
        old_refs: list[tuple[GraphNode, Any, Any]] = []
        for index, (action, params, old_input, old_restart, explicit_input) in enumerate(planned):
            raw_step = expanded[index]
            old_id = raw_step.get("params", {}).get("id") if isinstance(raw_step.get("params"), dict) else None
            node = self.add_action_node(action, params)
            if old_id is not None:
                old_ids[str(old_id)] = node.semantic_id
            old_refs.append((node, old_input, old_restart, explicit_input))
            members.append(node)
            for record in (node.original_step,
                           self.protocol["flows"][node.flow_index]["steps"][node.step_index],
                           self.flows[node.flow_index].original_flow["steps"][node.step_index]):
                record.update(part_of_complex_action=True, complex_group_id=group_id,
                              complex_action_name=definition.name, complex_step_index=index)

        for index, (node, old_input, old_restart, explicit_input) in enumerate(old_refs):
            if isinstance(old_input, str):
                match = _ACTION_REF.fullmatch(old_input)
                mapped = old_ids.get(match.group("id")) if match else None
                if mapped:
                    reference = mapped + (f".{match.group('output')}" if match.group("output") else "")
                    source = next(member for member in members if member.semantic_id == mapped)
                    self.connect_actions(source.key, node.key, match.group("output"))
                else:
                    self._write_node_param(node, "input", None)
            elif not explicit_input and index and not members[index - 1].has_named_outputs:
                self.connect_actions(members[index - 1].key, node.key)
            else:
                self._write_node_param(node, "input", None)
            if isinstance(old_restart, str):
                mapped_restart = old_ids.get(old_restart)
                target = next((member for member in members if member.semantic_id == mapped_restart), None)
                if target is not None and node.action == "Repeat":
                    self.connect_restart(node.key, target.key)

        parameter_records = [item.to_dict() if callable(getattr(item, "to_dict", None)) else copy.deepcopy(item)
                             for item in parameters]
        records = self._group_records()
        records.append({"group_id": group_id, "name": definition.name,
                        "parameters": parameter_records})
        self.presentation_state["complex_groups"][group_id] = {"collapsed": False}
        self._refresh_complex_group_record(group_id)
        self._rebuild_relationships()
        return members

    def _next_complex_group_id(self) -> str:
        used = {str(step.get("complex_group_id"))
                for flow in self.protocol.get("flows", []) or []
                for step in flow.get("steps", []) or []
                if isinstance(step, dict) and step.get("complex_group_id")}
        index = 1
        while f"complex_{index}" in used:
            index += 1
        return f"complex_{index}"

    def record_node_position(self, key: str, position: QPointF) -> None:
        self.presentation_state["positions"][key] = [float(position.x()), float(position.y())]

    def set_group_collapsed(self, group_id: str, collapsed: bool) -> None:
        self.presentation_state["complex_groups"].setdefault(group_id, {})["collapsed"] = bool(collapsed)

    def is_group_collapsed(self, group_id: str) -> bool:
        state = self.presentation_state["complex_groups"].get(group_id, {})
        return bool(state.get("collapsed", False)) if isinstance(state, dict) else False

    def sync_presentation_to_protocol(self) -> None:
        self.protocol["graph_layout"] = copy.deepcopy(self.presentation_state)

    def route_key(self, edge: GraphEdge) -> str:
        """Stable presentation key independent of list positions and graph keys."""
        return json.dumps([
            self.nodes[edge.source_key].semantic_id,
            self.nodes[edge.target_key].semantic_id,
            edge.kind,
            edge.output_name,
        ], ensure_ascii=False, separators=(",", ":"))

    def route_points(self, edge: GraphEdge) -> list[QPointF]:
        raw = self.presentation_state["edge_routes"].get(self.route_key(edge), [])
        points = []
        if isinstance(raw, list):
            for item in raw:
                if (isinstance(item, (list, tuple)) and len(item) == 2
                        and all(isinstance(value, (int, float)) for value in item)):
                    points.append(QPointF(float(item[0]), float(item[1])))
        return points

    def set_route_points(self, edge: GraphEdge, points: list[QPointF]) -> None:
        key = self.route_key(edge)
        routes = self.presentation_state["edge_routes"]
        if points:
            routes[key] = [[float(point.x()), float(point.y())] for point in points]
        else:
            routes.pop(key, None)

    def _rebuild_relationships(self) -> None:
        """Re-derive edges and diagnostics after a semantic connection edit."""
        self.edges.clear()
        self.warnings = list(self.migration_warnings)
        for flow in self.flows:
            flow_nodes = [self.nodes[key] for key in flow.node_keys]
            for node in flow_nodes:
                node.effective_input = None
                node.diagnostics.clear()
            self._resolve_flow_edges(flow, flow_nodes)
            self._resolve_restart_edges(flow, flow_nodes)
            self._diagnose_repeat_loops(flow_nodes)
            flow.component_count = self._component_count(flow)
            if flow.component_count > 1:
                if "chemical_block_id" in flow.original_flow:
                    message = f"Nested chemical procedure {flow.flow_id} contains {flow.component_count} disconnected components."
                else:
                    message = f"The procedure contains {flow.component_count} disconnected graph components."
                if message not in self.warnings:
                    self.warnings.append(message)
            for node in flow_nodes:
                if isinstance(node.original_step.get("subproduct_branch"), dict) or node.original_step.get("subproducts"):
                    self.warnings.append(
                        f"Flow {flow.flow_id}, {_action_display_name(node.action)}: legacy subproduct data is retained for review."
                    )
        for node in self.nodes.values():
            node.input_summary = "No input connected"
            node.restart_summary = "No restart target connected"
        for edge in self.edges:
            source = self.nodes[edge.source_key]
            target = self.nodes[edge.target_key]
            if edge.kind == "restart_at":
                source.restart_summary = f"{_action_display_name(target.action)} action"
            elif edge.output_name:
                target.input_summary = f"{_action_display_name(source.action)} · {edge.output_name} output"
            else:
                target.input_summary = f"{_action_display_name(source.action)} action"
        for node in self.nodes.values():
            if node.params.get("input") and node.input_summary == "No input connected":
                node.input_summary = "Unresolved input connection"
            if node.action == "Repeat" and node.params.get("restart_at") and node.restart_summary == "No restart target connected":
                node.restart_summary = "Unresolved restart target"
        live_routes = {self.route_key(edge) for edge in self.edges}
        routes = self.presentation_state.get("edge_routes", {})
        for route_key in list(routes):
            if route_key not in live_routes:
                routes.pop(route_key, None)

    def validate_connection(
        self,
        source_key: str,
        target_key: str,
        output_name: str | None = None,
        *,
        replace_existing: bool = True,
    ) -> str | None:
        """Return a reason the edge is invalid, or ``None`` when it is valid."""
        source = self.nodes.get(source_key)
        target = self.nodes.get(target_key)
        if source is None or target is None:
            return "Both connection endpoints must be existing action nodes."
        if source.key == target.key:
            return "An action cannot use its own output as input."
        if source.flow_index != target.flow_index:
            return "Connections must stay within the same procedure."
        if re.fullmatch(r"[^.\s]+", source.semantic_id) is None:
            return "Source action cannot be referenced by the workflow model."
        if re.fullmatch(r"[^.\s]+", target.semantic_id) is None:
            return "Target action cannot be referenced by the workflow model."
        source_ids = [
            node for node in self.nodes.values()
            if node.flow_index == source.flow_index and node.semantic_id == source.semantic_id
        ]
        if len(source_ids) != 1:
            return "Source action is ambiguous in this procedure."
        target_ids = [
            node for node in self.nodes.values()
            if node.flow_index == target.flow_index and node.semantic_id == target.semantic_id
        ]
        if len(target_ids) != 1:
            return "Target action is ambiguous in this procedure."
        if source.has_named_outputs:
            if output_name is None:
                choices = ", ".join(source.outputs)
                return f"Choose a named output from {_action_display_name(source.action)}: {choices}."
            if output_name not in source.outputs:
                choices = ", ".join(source.outputs) or "none are available"
                return (f"{output_name!r} is not an output of {_action_display_name(source.action)}; "
                        f"valid outputs: {choices}.")
        elif output_name is not None:
            return f"{_action_display_name(source.action)} has no named output {output_name!r}."
        if target.effective_input and not replace_existing:
            return (f"{_action_display_name(target.action)} already has an input connection; "
                    "only one normal input is allowed. "
                    "Remove that connection before choosing a different source.")
        if self._would_create_cycle(source_key, target_key):
            return "This connection would create a cycle."
        try:
            self._plan_action_order(
                source.flow_index,
                proposed_input=(source_key, target_key),
                replace_target=target_key,
            )
        except ValueError as exc:
            return str(exc)
        return None

    def _would_create_cycle(self, source_key: str, target_key: str) -> bool:
        outgoing: dict[str, list[str]] = defaultdict(list)
        for edge in self.edges:
            if edge.kind == "input" and edge.target_key != target_key:
                outgoing[edge.source_key].append(edge.target_key)
        pending = [target_key]
        visited = set()
        while pending:
            current = pending.pop()
            if current == source_key:
                return True
            if current in visited:
                continue
            visited.add(current)
            pending.extend(outgoing[current])
        return False

    def connect_actions(
        self,
        source_key: str,
        target_key: str,
        output_name: str | None = None,
        *,
        replace_existing: bool = True,
    ) -> GraphEdge:
        """Apply a validated semantic edge and update the protocol ``input``."""
        reason = self.validate_connection(
            source_key,
            target_key,
            output_name,
            replace_existing=replace_existing,
        )
        if reason:
            raise ValueError(reason)
        source = self.nodes[source_key]
        target = self.nodes[target_key]
        reference = source.semantic_id
        if output_name is not None:
            reference = f"{reference}.{output_name}"
        order = self._plan_action_order(
            source.flow_index,
            proposed_input=(source_key, target_key),
            replace_target=target_key,
        )
        self._write_node_param(target, "input", reference)
        if order != self.flows[source.flow_index].node_keys:
            self._apply_action_order(
                source.flow_index, order, proposed_input=(source_key, target_key)
            )
        self._rebuild_relationships()
        resolved_target = next(node for node in self.nodes.values() if node.semantic_id == target.semantic_id)
        return next(edge for edge in self.edges if edge.kind == "input" and edge.target_key == resolved_target.key)

    def _plan_action_order(
        self,
        flow_index: int,
        *,
        proposed_input: tuple[str, str] | None = None,
        proposed_restart: tuple[str, str] | None = None,
        replace_target: str | None = None,
        replace_repeat: str | None = None,
    ) -> list[str]:
        """Return a stable schema-valid action order for the proposed graph.

        LinkML stores one ordered ``laboratory_actions`` list, so references
        must point backwards in that list. The visual canvas is independently
        movable; use a stable topological ordering when a user edits an edge.
        Existing complex-action members are treated as contiguous blocks.
        """
        flow = self.flows[flow_index]
        keys = list(flow.node_keys)
        if len(keys) != len(self.protocol["flows"][flow_index].get("steps", [])):
            raise ValueError("Cannot reorder actions while the procedure contains an unrecognized record.")
        order_index = {key: index for index, key in enumerate(keys)}

        groups: dict[str, list[str]] = defaultdict(list)
        for key in keys:
            group_id = self.nodes[key].original_step.get("complex_group_id")
            if group_id:
                groups[str(group_id)].append(key)
        block_for: dict[str, str] = {}
        blocks: dict[str, list[str]] = {}
        for key in keys:
            group_id = self.nodes[key].original_step.get("complex_group_id")
            block = f"group:{group_id}" if group_id else f"node:{key}"
            block_for[key] = block
            blocks.setdefault(block, []).append(key)
        for members in blocks.values():
            members.sort(key=order_index.__getitem__)

        dependencies: set[tuple[str, str]] = set()
        for edge in self.edges:
            if edge.kind == "input" and self.nodes[edge.source_key].flow_index == flow_index:
                if replace_target == edge.target_key:
                    continue
                dependencies.add((edge.source_key, edge.target_key))
            elif edge.kind == "restart_at" and self.nodes[edge.source_key].flow_index == flow_index:
                if replace_repeat == edge.source_key:
                    continue
                # The stored relationship is owned by Repeat and names the
                # first action; execution order runs from that action to Repeat.
                dependencies.add((edge.target_key, edge.source_key))
        if proposed_input is not None:
            dependencies.add(proposed_input)
        if proposed_restart is not None:
            repeat_key, restart_key = proposed_restart
            dependencies.add((restart_key, repeat_key))

        repeat_nodes = [self.nodes[key] for key in keys if self.nodes[key].action == "Repeat"]
        for repeat in repeat_nodes:
            restart_key = None
            if proposed_restart and proposed_restart[0] == repeat.key:
                restart_key = proposed_restart[1]
            elif repeat.key != replace_repeat:
                restart_ref = repeat.params.get("restart_at")
                restart_key = next((key for key in keys
                                    if self.nodes[key].semantic_id == restart_ref), None)
            input_key = None
            if proposed_input and proposed_input[1] == repeat.key:
                input_key = proposed_input[0]
            else:
                incoming = next((edge for edge in self.edges
                                 if edge.kind == "input" and edge.target_key == repeat.key
                                 and edge.target_key != replace_target), None)
                if incoming is not None:
                    input_key = incoming.source_key
                else:
                    input_ref = repeat.params.get("input")
                    if isinstance(input_ref, str):
                        match = _ACTION_REF.fullmatch(input_ref)
                        if match:
                            input_key = next((key for key in keys
                                              if self.nodes[key].semantic_id == match.group("id")), None)
            if restart_key and input_key and restart_key != input_key:
                adjacency: dict[str, list[str]] = defaultdict(list)
                for edge in self.edges:
                    if (edge.kind == "input"
                            and self.nodes[edge.source_key].flow_index == flow_index
                            and edge.target_key != replace_target):
                        adjacency[edge.source_key].append(edge.target_key)
                if proposed_input is not None:
                    adjacency[proposed_input[0]].append(proposed_input[1])
                pending = [input_key]
                visited: set[str] = set()
                while pending:
                    current = pending.pop()
                    if current == restart_key:
                        raise ValueError(
                            "Repeat.input must refer to an output produced inside the loop beginning at restart_at."
                        )
                    if current in visited:
                        continue
                    visited.add(current)
                    pending.extend(adjacency.get(current, []))
                dependencies.add((restart_key, input_key))

        outgoing: dict[str, set[str]] = {block: set() for block in blocks}
        indegree = {block: 0 for block in blocks}
        for source_key, target_key in dependencies:
            if source_key not in block_for or target_key not in block_for:
                continue
            source_block, target_block = block_for[source_key], block_for[target_key]
            if source_block == target_block:
                if order_index[source_key] >= order_index[target_key]:
                    raise ValueError("The connection conflicts with the order of members inside a complex action.")
                continue
            if target_block not in outgoing[source_block]:
                outgoing[source_block].add(target_block)
                indegree[target_block] += 1

        block_index = {block: min(order_index[key] for key in members)
                       for block, members in blocks.items()}
        ready = sorted((block for block, degree in indegree.items() if degree == 0),
                       key=block_index.__getitem__)
        sorted_blocks = []
        while ready:
            block = ready.pop(0)
            sorted_blocks.append(block)
            for target_block in sorted(outgoing[block], key=block_index.__getitem__):
                indegree[target_block] -= 1
                if indegree[target_block] == 0:
                    ready.append(target_block)
                    ready.sort(key=block_index.__getitem__)
        if len(sorted_blocks) != len(blocks):
            raise ValueError("This connection would create a cycle or conflict with an existing Repeat relationship.")
        result = [key for block in sorted_blocks for key in blocks[block]]
        if result != keys:
            semantic_ids = [self.nodes[key].semantic_id for key in keys]
            if len(set(semantic_ids)) != len(semantic_ids):
                raise ValueError("Cannot reorder actions while procedure IDs are duplicated.")
            resolved_targets = {
                edge.target_key for edge in self.edges
                if edge.kind == "input" and self.nodes[edge.target_key].flow_index == flow_index
                and edge.target_key != replace_target
            }
            if proposed_input is not None:
                resolved_targets.add(proposed_input[1])
            for key in keys:
                raw_input = self.nodes[key].params.get("input")
                if (key not in resolved_targets and isinstance(raw_input, str)
                        and raw_input.strip()):
                    raise ValueError("Cannot reorder while an action has an unresolved input reference.")
        positions = {key: index for index, key in enumerate(result)}
        intervals = []
        by_id = {self.nodes[key].semantic_id: key for key in keys}
        for repeat in repeat_nodes:
            restart_key = (proposed_restart[1] if proposed_restart and proposed_restart[0] == repeat.key
                           else by_id.get(repeat.params.get("restart_at")))
            if repeat.key == replace_repeat and (not proposed_restart or proposed_restart[0] != repeat.key):
                restart_key = None
            if restart_key is None:
                continue
            if positions[restart_key] >= positions[repeat.key]:
                raise ValueError("Repeat.restart_at must identify an earlier action.")
            input_key = (proposed_input[0] if proposed_input and proposed_input[1] == repeat.key
                         else None)
            if input_key is None:
                incoming = next((edge for edge in self.edges
                                 if edge.kind == "input" and edge.target_key == repeat.key
                                 and edge.target_key != replace_target), None)
                if incoming is not None:
                    input_key = incoming.source_key
                else:
                    input_ref = repeat.params.get("input")
                    match = _ACTION_REF.fullmatch(input_ref) if isinstance(input_ref, str) else None
                    input_key = by_id.get(match.group("id")) if match else None
            if input_key is not None and positions[input_key] < positions[restart_key]:
                raise ValueError("Repeat.input must refer to an output produced inside the loop beginning at restart_at.")
            intervals.append((positions[restart_key], positions[repeat.key], repeat.key))
        for index, (left_start, left_end, left_key) in enumerate(intervals):
            for right_start, right_end, right_key in intervals[index + 1:]:
                if left_start == right_start and left_end == right_end:
                    raise ValueError("Two Repeat actions cannot define the same loop interval.")
                if left_start < right_start < left_end < right_end or right_start < left_start < right_end < left_end:
                    raise ValueError("Repeat loops cannot partially overlap.")
        return result

    def _apply_action_order(
        self,
        flow_index: int,
        ordered_keys: list[str],
        *,
        proposed_input: tuple[str, str] | None = None,
    ) -> None:
        """Persist a topological action order and migrate layout keys with it."""
        flow = self.flows[flow_index]
        stored_flow = self.protocol["flows"][flow_index]
        original_positions = self.presentation_state["positions"]
        position_by_key = {key: copy.deepcopy(original_positions[key])
                           for key in flow.node_keys if key in original_positions}
        for key in flow.node_keys:
            original_positions.pop(key, None)

        input_by_target = {edge.target_key: edge for edge in self.edges
                           if edge.kind == "input" and self.nodes[edge.target_key].flow_index == flow_index}
        if proposed_input is not None:
            source_key, target_key = proposed_input
            input_by_target[target_key] = GraphEdge(source_key, target_key)
        if set(ordered_keys) != set(flow.node_keys):
            raise ValueError("The planned action order no longer matches the procedure.")
        records = []
        new_nodes: dict[str, GraphNode] = {}
        new_keys: list[str] = []
        for new_index, old_key in enumerate(ordered_keys):
            node = self.nodes[old_key]
            record = copy.deepcopy(node.original_step)
            params = record.setdefault("params", {})
            edge = input_by_target.get(old_key)
            if edge is not None:
                source = self.nodes[edge.source_key]
                params["input"] = source.semantic_id + (f".{edge.output_name}" if edge.output_name else "")
            else:
                raw_input = params.get("input")
                if isinstance(raw_input, str) and raw_input.strip():
                    raise ValueError("Cannot reorder while an action has an unresolved input reference.")
                # Materialize disconnection so a changed list order cannot
                # silently create a new implicit sequential connection.
                params["input"] = None
            new_key = f"flow:{flow_index}:step:{new_index}"
            node.key = new_key
            node.step_index = new_index
            node.original_step = record
            node.params = params
            if node.original_step.get("complex_group_id"):
                node.original_step["complex_step_index"] = sum(
                    1 for previous_key in new_keys
                    if new_nodes[previous_key].original_step.get("complex_group_id") == node.original_step["complex_group_id"]
                )
            records.append(copy.deepcopy(record))
            new_keys.append(new_key)
            new_nodes[new_key] = node
            if old_key in position_by_key:
                original_positions[new_key] = position_by_key[old_key]

        stored_flow["steps"] = copy.deepcopy(records)
        flow.original_flow["steps"] = copy.deepcopy(records)
        flow.node_keys = new_keys
        self.nodes = {
            **{key: node for key, node in self.nodes.items() if node.flow_index != flow_index},
            **new_nodes,
        }
        for group_id in {str(node.original_step.get("complex_group_id")) for node in new_nodes.values()
                         if node.original_step.get("complex_group_id")}:
            self._refresh_complex_group_record(group_id)

    def connect_nodes(
        self,
        source_key: str,
        target_key: str,
        output_name: str | None = None,
        *,
        replace_existing: bool = True,
    ) -> GraphEdge:
        """Node-to-node connections use the same validation as port drags."""
        return self.connect_actions(
            source_key,
            target_key,
            output_name,
            replace_existing=replace_existing,
        )

    def connect_ports(
        self,
        source_key: str,
        output_name: str | None,
        target_key: str,
        *,
        replace_existing: bool = True,
    ) -> GraphEdge:
        """Port-to-port connections use the same semantic update path."""
        return self.connect_actions(
            source_key,
            target_key,
            output_name,
            replace_existing=replace_existing,
        )

    def disconnect_input(self, target_key: str) -> None:
        """Remove an action's normal input while retaining its flow membership."""
        target = self.nodes.get(target_key)
        if target is None:
            raise ValueError("Connection target must be an existing action node.")
        target.params["input"] = None
        target.original_step.setdefault("params", {})["input"] = None
        stored_step = self.protocol["flows"][target.flow_index]["steps"][target.step_index]
        stored_step.setdefault("params", {})["input"] = None
        flow_step = self.flows[target.flow_index].original_flow["steps"][target.step_index]
        flow_step.setdefault("params", {})["input"] = None
        self._rebuild_relationships()

    def _component_count(self, flow: GraphFlow) -> int:
        if not flow.node_keys:
            return 0
        adjacency: dict[str, set[str]] = {key: set() for key in flow.node_keys}
        for edge in self.edges:
            if edge.kind != "input":
                continue
            if edge.source_key in adjacency and edge.target_key in adjacency:
                adjacency[edge.source_key].add(edge.target_key)
                adjacency[edge.target_key].add(edge.source_key)
        seen: set[str] = set()
        count = 0
        for key in flow.node_keys:
            if key in seen:
                continue
            count += 1
            queue = [key]
            seen.add(key)
            while queue:
                current = queue.pop()
                for neighbor in adjacency[current]:
                    if neighbor not in seen:
                        seen.add(neighbor)
                        queue.append(neighbor)
        return count

    def initial_positions(self) -> dict[str, QPointF]:
        """Deterministic layered layout; it does not change action order or relationships."""
        positions: dict[str, QPointF] = {}
        flow_y = 60.0
        edges_by_flow: dict[int, list[GraphEdge]] = defaultdict(list)
        for edge in self.edges:
            if edge.kind == "input":
                edges_by_flow[self.nodes[edge.source_key].flow_index].append(edge)

        for flow in self.flows:
            keys = flow.node_keys
            if not keys:
                continue
            level = {key: 0 for key in keys}
            indegree = {key: 0 for key in keys}
            outgoing: dict[str, list[str]] = defaultdict(list)
            for edge in edges_by_flow[flow.flow_index]:
                outgoing[edge.source_key].append(edge.target_key)
                indegree[edge.target_key] += 1
            queue = deque(key for key in keys if indegree[key] == 0)
            visited = set()
            while queue:
                source = queue.popleft()
                visited.add(source)
                for target in outgoing[source]:
                    level[target] = max(level[target], level[source] + 1)
                    indegree[target] -= 1
                    if indegree[target] == 0:
                        queue.append(target)
            # Invalid cycles remain visible, placed after the resolvable layer.
            unresolved_level = max(level.values(), default=0) + 1
            for key in keys:
                if key not in visited:
                    level[key] = max(level[key], unresolved_level)

            by_level: dict[int, list[str]] = defaultdict(list)
            for key in keys:
                by_level[level[key]].append(key)
            for layer, layer_keys in by_level.items():
                layer_keys.sort(key=lambda key: self.nodes[key].step_index)
                y = flow_y
                for key in layer_keys:
                    node = self.nodes[key]
                    positions[key] = QPointF(60.0 + layer * (_NODE_WIDTH + _NODE_GAP_X), y)
                    y += self.node_height(node) + _NODE_GAP_Y
            flow_height = max(
                (point.y() + self.node_height(self.nodes[key]) for key, point in positions.items()
                 if key in flow.node_keys),
                default=flow_y,
            )
            flow_y = flow_height + 110.0
        for key, saved in self.presentation_state.get("positions", {}).items():
            if key not in self.nodes or not isinstance(saved, (list, tuple)) or len(saved) != 2:
                continue
            try:
                positions[key] = QPointF(float(saved[0]), float(saved[1]))
            except (TypeError, ValueError):
                continue
        return positions

    @staticmethod
    def node_height(node: GraphNode) -> float:
        if node.has_named_outputs:
            # Leave a full hit target below every method-derived output port.
            return max(150.0, 105.0 + len(node.output_names) * 25.0
                       + (20.0 if node.chemical_names else 0.0))
        if node.action == "Repeat":
            return max(170.0, 150.0 + (20.0 if node.chemical_names else 0.0))
        return max(150.0, 132.0 + (20.0 if node.chemical_names else 0.0))


class GraphPortItem(QGraphicsEllipseItem):
    """Visible input/output connection point."""

    def __init__(
        self,
        parent: QGraphicsItem,
        *,
        label: str,
        output: bool,
        output_name: str | None,
        y: float,
        width: float,
        relation: str = "input",
        position_x: float | None = None,
    ):
        # The item's ellipse is the hit target. Its visible mark remains small
        # so named Separate outputs do not crowd the action card.
        radius = 14.0
        x = position_x if position_x is not None else (width if output else 0.0)
        super().__init__(-radius, -radius, radius * 2, radius * 2, parent)
        self.setPos(x, y)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations, True)
        self.setZValue(3)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.label = label
        self.output = output
        self.output_name = output_name
        self.relation = relation
        self.setToolTip(
            f"{label} · drag to a compatible {'input' if output else 'output'} port"
        )

    def paint(self, painter: QPainter, option, widget=None) -> None:
        del option, widget
        parent = self.parentItem()
        scene = self.scene()
        target_state = None
        if isinstance(scene, WorkflowGraphScene) and scene._connection_target_item is self:
            target_state = scene._connection_target_valid
        if target_state is False:
            color = _CONNECTION_INVALID
        elif target_state is True:
            color = _CONNECTION_VALID
        elif self.relation == "restart_at":
            color = _ACCENT_REPEAT
        elif isinstance(parent, GraphNodeItem):
            color = parent.accent_color()
        else:
            color = _ACCENT_GROUP
        if parent is not None and parent.isSelected():
            color = color.lighter(125)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.output:
            if self.isUnderMouse():
                circle = QRectF(-10, -10, 20, 20)
                painter.setPen(QPen(color.darker(115), 1.2))
                painter.setBrush(color)
                painter.drawEllipse(circle)
                painter.setPen(QPen(QColor("#ffffff"), 2.0, Qt.PenStyle.SolidLine,
                                    Qt.PenCapStyle.RoundCap))
                painter.drawLine(QPointF(-4, 0), QPointF(4, 0))
                painter.drawLine(QPointF(0, -4), QPointF(0, 4))
            else:
                painter.setPen(QPen(color.darker(110), 1.0))
                painter.setBrush(color)
                painter.drawEllipse(QRectF(-4, -4, 8, 8))
        else:
            painter.setPen(QPen(color, 1.8))
            painter.setBrush(QColor("#ffffff"))
            painter.drawEllipse(QRectF(-5, -5, 10, 10))
            if target_state is not None:
                painter.setPen(QPen(color, 2.0))
                painter.drawLine(QPointF(-2, 0), QPointF(2, 0))
                painter.drawLine(QPointF(0, -2), QPointF(0, 2))

    def hoverEnterEvent(self, event) -> None:
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self.update()
        super().hoverLeaveEvent(event)


class GraphNodeItem(QGraphicsObject):
    """Independent draggable action node with schema-derived output ports."""

    def __init__(self, node: GraphNode, position: QPointF):
        super().__init__()
        self.node = node
        self.width = _NODE_WIDTH
        self.height = SemanticWorkflowGraph.node_height(node)
        self.pending_connection = False
        self._last_position = QPointF(position)
        self.output_ports: dict[str | None, GraphPortItem] = {}
        self.port_label_items: dict[str, QGraphicsSimpleTextItem] = {}
        self.setPos(position)
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setZValue(1)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        port_y = self.height - 20.0
        self.input_port = GraphPortItem(
            self,
            label="input",
            output=False,
            output_name=None,
            y=port_y,
            width=self.width,
        )
        self.input_port.member_key = node.key
        self.input_port.edge_kind = "input"
        input_label = QGraphicsSimpleTextItem("input", self)
        input_label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        input_label.setBrush(QColor("#475467"))
        input_label.setFont(QFont("Segoe UI", 8))
        input_label.setPos(10, port_y - 9)
        self.port_label_items["input"] = input_label
        output_names = node.output_names
        for index, output_name in enumerate(output_names):
            if node.has_named_outputs:
                y = 76.0 + index * 25.0
            elif node.action == "Repeat":
                y = self.height - 20.0
            else:
                y = port_y
            port = GraphPortItem(
                self,
                label=output_name or "output",
                output=True,
                output_name=output_name,
                y=y,
                width=self.width,
            )
            port.member_key = node.key
            port.edge_kind = "input"
            self.output_ports[output_name] = port
            label_text = output_name or "output"
            label = QGraphicsSimpleTextItem(label_text, self)
            label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            label.setBrush(QColor("#475467"))
            label.setFont(QFont("Segoe UI", 8))
            label.setText(QFontMetrics(QFont("Segoe UI", 8)).elidedText(
                label_text, Qt.TextElideMode.ElideRight, int(self.width - 56)
            ))
            label.setPos(self.width - label.boundingRect().width() - 30, y - 9)
            self.port_label_items[f"output:{output_name or 'default'}"] = label
        self.restart_port = None
        if node.action == "Repeat":
            restart_y = 18.0
            self.restart_port = GraphPortItem(
                self,
                label="restart_at",
                output=True,
                output_name=None,
                relation="restart_at",
                position_x=self.width,
                y=restart_y,
                width=self.width,
            )
            self.restart_port.member_key = node.key
            self.restart_port.edge_kind = "restart_at"
            label = QGraphicsSimpleTextItem("restart_at", self)
            label.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            label.setBrush(_ACCENT_SUPPORT.darker(120))
            label.setFont(QFont("Segoe UI", 8))
            label.setPos(self.width - label.boundingRect().width() - 30, restart_y - 9)
            self.port_label_items["restart_at"] = label
        tooltip_lines = [_action_display_name(node.action), f"Input: {node.input_summary}"]
        if node.action == "Repeat":
            tooltip_lines.append(f"Restart target: {node.restart_summary}")
        tooltip_lines.extend((
            "Double-click to edit. Drag an output port to an input port to create a connection.",
            "Moving this node changes its layout only.",
        ))
        self.setToolTip("\n".join(tooltip_lines))

    def accent_color(self) -> QColor:
        if self.node.original_step.get("complex_group_id"):
            return _ACCENT_GROUP
        if self.node.has_named_outputs:
            return _ACCENT_SEPARATE
        if self.node.action == "Repeat":
            return _ACCENT_REPEAT
        try:
            from labprogen.complex.actions import SUPPORT_ACTIONS

            if self.node.action in SUPPORT_ACTIONS:
                return _ACCENT_SUPPORT
        except ImportError:
            pass
        if self.node.effective_input is None:
            return QColor("#ff9f40")
        return _ACCENT_DEFAULT

    def boundingRect(self) -> QRectF:
        return QRectF(-9, -9, self.width + 18, self.height + 18)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        del option, widget
        rect = QRectF(0, 0, self.width, self.height)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        accent = self.accent_color()
        disabled = not self.isEnabled()
        selected = self.isSelected()
        hovered = self.isUnderMouse()
        if selected:
            halo = QColor(accent)
            halo.setAlpha(65)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawRoundedRect(rect.adjusted(-5, -5, 5, 5), 15, 15)

        shadow = QColor("#18202c")
        shadow.setAlpha(35)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shadow)
        painter.drawRoundedRect(rect.translated(0, 4), 12, 12)

        border = accent.darker(105) if selected or hovered else QColor("#d0d4db")
        if disabled:
            border = QColor("#b7bec9")
        painter.setPen(QPen(border, 2.0 if selected else 1.2))
        painter.setBrush(QColor("#ffffff") if not disabled else QColor("#f3f4f6"))
        painter.drawRoundedRect(rect, 11, 11)

        header = QRectF(1, 1, self.width - 2, 36)
        painter.setPen(Qt.PenStyle.NoPen)
        header_color = accent
        painter.setBrush(header_color)
        painter.drawRoundedRect(header, 10, 10)
        painter.fillRect(QRectF(1, 26, self.width - 2, 11), header_color)
        painter.setBrush(accent)
        painter.drawRoundedRect(QRectF(1, 1, 4, 35), 2, 2)

        painter.setPen(QColor("#f4f7fb") if not disabled else QColor("#8792a2"))
        title_font = QFont("Sans Serif", 10)
        title_font.setBold(True)
        painter.setFont(title_font)
        group_name = self.node.original_step.get("complex_action_name")
        group_id = self.node.original_step.get("complex_group_id")
        title_width = self.width - 24
        if group_name or group_id:
            chip = QRectF(self.width - 112, 7, 100, 21)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#0f766e"))
            painter.drawRoundedRect(chip, 8, 8)
            painter.setPen(QColor("#ffffff"))
            chip_text = painter.fontMetrics().elidedText(
                str(group_name or "Complex action"), Qt.TextElideMode.ElideRight, 90
            )
            painter.drawText(chip.adjusted(5, 0, -5, 0), Qt.AlignmentFlag.AlignCenter, chip_text)
            title_width = self.width - 128
        painter.setPen(QColor("#f4f7fb") if not disabled else QColor("#8792a2"))
        painter.drawText(
            QRectF(12, 5, title_width, 24),
            Qt.AlignmentFlag.AlignVCenter,
            _action_display_name(self.node.action),
        )

        painter.setPen(QColor("#475467"))
        painter.setFont(QFont("Segoe UI", 8))
        method = self.node.params.get("method")
        method_type = method.get("type") if isinstance(method, dict) else None
        id_line = ""
        if method_type:
            id_line = str(method_type)
        id_line = painter.fontMetrics().elidedText(
            id_line, Qt.TextElideMode.ElideRight, int(self.width - 24)
        )
        painter.drawText(QRectF(12, 39, self.width - 24, 17), Qt.AlignmentFlag.AlignVCenter, id_line)
        painter.setPen(QPen(QColor("#3a4554"), 1))
        painter.drawLine(QPointF(12, 58), QPointF(self.width - 12, 58))

        body_lines = []
        if self.node.diagnostics:
            body_lines.append("⚠ " + self.node.diagnostics[0])
        else:
            for name, value in self.node.params.items():
                if name in {"id", "input", "restart_at", "method", "chemical"}:
                    continue
                if value is None or isinstance(value, (dict, list, tuple)):
                    continue
                if isinstance(value, str) and not value.strip():
                    continue
                display_name = name.replace("_", " ").title()
                body_lines.append(f"{display_name}: {value}")
                break
            if self.node.chemical_names:
                body_lines.append("Materials: " + ", ".join(self.node.chemical_names))
            if self.node.action == "Repeat":
                body_lines.append(f"Restart target: {self.node.restart_summary}")
        if self.node.input_summary != "No input connected":
            body_lines.append(f"Input: {self.node.input_summary}")
        else:
            body_lines.append("No input connected")
        painter.setPen(QColor("#344154") if not disabled else QColor("#818b99"))
        painter.setFont(QFont("Segoe UI", 8))
        y = 62
        for line in body_lines:
            if y + 15 > self.height - 26:
                break
            available_width = 105 if self.node.has_named_outputs else self.width - 24
            if line.startswith("⚠"):
                painter.setPen(QColor("#a66100"))
            elided_line = painter.fontMetrics().elidedText(
                line, Qt.TextElideMode.ElideRight, int(available_width)
            )
            painter.drawText(QRectF(12, y, available_width, 15), Qt.AlignmentFlag.AlignVCenter, elided_line)
            y += 17

    def hoverEnterEvent(self, event) -> None:
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()
        super().hoverLeaveEvent(event)

    def itemChange(self, change, value):
        result = super().itemChange(change, value)
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            scene = self.scene()
            if isinstance(scene, WorkflowGraphScene):
                previous = QPointF(self._last_position)
                self._last_position = QPointF(self.pos())
                scene.update_edges_for(self, previous)
        return result

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        scene = self.scene()
        if isinstance(scene, WorkflowGraphScene):
            if self.pending_connection:
                self.pending_connection = not scene.complete_new_node_drop(self, event.scenePos())
            moved_selection = [
                item for item in scene.selectedItems()
                if isinstance(item, GraphNodeItem) and item.isVisible()
            ]
            if self.isSelected() and len(moved_selection) > 1:
                scene.resolve_collisions(moved_selection)
            else:
                scene.resolve_collision(self)
            scene._node_drag_active = False
            scene.update_edges_for(self)

    def mouseDoubleClickEvent(self, event) -> None:
        scene = self.scene()
        if isinstance(scene, WorkflowGraphScene):
            scene.edit_node_requested.emit(self.node.key)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            scene = self.scene()
            if isinstance(scene, WorkflowGraphScene):
                scene._node_drag_active = True

    def build_context_menu(self, scene: WorkflowGraphScene):
        """Build node operations separately so the menu stays testable offscreen."""
        menu = QMenu()
        actions = {"edit": menu.addAction("Edit action…")}
        try:
            from labprogen.core.capabilities import can_attach_chemical_blocks

            if can_attach_chemical_blocks(self.node.action):
                actions["chemicals"] = menu.addAction("Chemical entities…")
        except ImportError:
            pass
        if self.node.action == "Repeat":
            actions["restart"] = menu.addAction("Set restart target…")
        group_id = self.node.original_step.get("complex_group_id")
        selected_nodes = [item for item in scene.selectedItems() if isinstance(item, GraphNodeItem)]
        if group_id:
            menu.addSeparator()
            actions["edit_group"] = menu.addAction("Edit complex-action membership…")
            actions["ungroup"] = menu.addAction("Remove complex-action membership")
        elif (len(selected_nodes) >= 2
              and len({item.node.flow_index for item in selected_nodes}) == 1
              and not any(item.node.original_step.get("complex_group_id") for item in selected_nodes)):
            menu.addSeparator()
            actions["group"] = menu.addAction("Create complex-action group…")
        menu.addSeparator()
        actions["delete"] = menu.addAction("Delete action")
        return menu, actions

    def contextMenuEvent(self, event) -> None:
        scene = self.scene()
        if not isinstance(scene, WorkflowGraphScene):
            super().contextMenuEvent(event)
            return
        if not self.isSelected():
            scene.clearSelection()
            self.setSelected(True)
        menu, actions = self.build_context_menu(scene)
        chosen = menu.exec(event.screenPos())
        if chosen is actions["edit"]:
            scene.edit_node_requested.emit(self.node.key)
        elif chosen is actions.get("chemicals"):
            scene.edit_chemicals_requested.emit(self.node.key)
        elif chosen is actions.get("restart"):
            scene.restart_target_requested.emit(self.node.key)
        elif chosen is actions.get("group"):
            scene.group_nodes_requested.emit()
        elif chosen is actions.get("edit_group"):
            scene.edit_group_requested.emit(str(self.node.original_step.get("complex_group_id")))
        elif chosen is actions.get("ungroup"):
            scene.ungroup_requested.emit(str(self.node.original_step.get("complex_group_id")))
        elif chosen is actions["delete"]:
            scene.delete_node_requested.emit(self.node.key)
        event.accept()

    def port_scene_position(self, output_name: str | None = None) -> QPointF:
        port = self.output_ports.get(output_name) if output_name in self.output_ports else None
        if port is None and output_name is None:
            port = self.output_ports.get(None)
        if port is None:
            # Invalid/stale Separate references remain visible at the node edge;
            # the node diagnostic explains why they cannot be resolved.
            return self.mapToScene(QPointF(self.width, self.height / 2))
        return port.scenePos()

    def restart_target_position(self) -> QPointF:
        return self.mapToScene(QPointF(self.width / 2, 0))


class GraphGroupItem(QGraphicsObject):
    """Collapsed complex action container; member nodes remain in the graph."""

    WIDTH = 330.0

    def __init__(self, graph: SemanticWorkflowGraph, group_id: str, members: list[GraphNodeItem], position: QPointF):
        super().__init__()
        self.graph = graph
        self.group_id = group_id
        self.members = members
        self.member_keys = {item.node.key for item in members}
        self.name = next(
            (item.node.original_step.get("complex_action_name") for item in members
             if item.node.original_step.get("complex_action_name")),
            "Complex action",
        )
        self.summary = " → ".join(
            _action_display_name(item.node.action)
            for item in sorted(members, key=lambda item: item.node.step_index)
        )
        self.port_positions: dict[tuple, QPointF] = {}
        self.port_labels: dict[tuple, str] = {}
        self.port_kinds: dict[tuple, str] = {}
        self.port_members: dict[tuple, tuple[str, str, str | None, str]] = {}
        self.port_items: dict[tuple, GraphPortItem] = {}
        self._build_ports()
        self.height = 86.0 + max(1, len(self.port_positions)) * 27.0
        self.setPos(position)
        self._last_pos = QPointF(position)
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setZValue(1)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(
            f"{self.name}: {len(self.members)} actions\n{self.summary}\n"
            "Double-click to expand. Moving it changes member positions only."
        )

    @staticmethod
    def _edge_port_key(edge: GraphEdge, source: bool) -> tuple:
        if source:
            return ("out", edge.source_key, edge.kind, edge.output_name)
        return ("in", edge.target_key, edge.kind, None)

    def _build_ports(self) -> None:
        specs: dict[tuple, tuple[float, str, str]] = {}

        # Keep every member's semantic connection points available while the
        # group is collapsed. This lets users create and replace connections
        # without expanding the group, including unused Separate outputs and
        # Repeat restart relationships.
        for member_key in self.member_keys:
            member = self.graph.nodes[member_key]
            member_label = f"Action {member.step_index + 1} · {member.action}"
            for output_name in member.output_names:
                key = ("out", member_key, "input", output_name)
                label = f"{member_label} · {output_name or 'output'}"
                specs[key] = (member.step_index, label, "out")
                self.port_members[key] = (member_key, "input", output_name, "out")
            if member.action == "Repeat":
                key = ("out", member_key, "restart_at", None)
                specs[key] = (member.step_index, f"{member_label} · restart output", "out")
                self.port_members[key] = (member_key, "restart_at", None, "out")
            for relation, label in (
                ("input", f"{member_label} · input"),
                ("restart_at", f"{member_label} · restart target"),
            ):
                key = ("in", member_key, relation, None)
                specs[key] = (member.step_index, label, "in")
                self.port_members[key] = (member_key, relation, None, "in")

        # Add any existing edge endpoint not represented above. This also
        # keeps malformed or future relationship kinds visible for diagnosis.
        for edge in self.graph.edges:
            source_inside = edge.source_key in self.member_keys
            target_inside = edge.target_key in self.member_keys
            if source_inside == target_inside:
                continue
            member_key = edge.source_key if source_inside else edge.target_key
            member = self.graph.nodes[member_key]
            key = self._edge_port_key(edge, source_inside)
            if source_inside:
                if edge.kind == "restart_at":
                    label = f"Action {member.step_index + 1} · {member.action} restart output"
                else:
                    label = f"Action {member.step_index + 1} · {member.action} · {edge.output_name or 'output'}"
                side = "out"
                relation = edge.kind
                output_name = edge.output_name
            else:
                label = (f"Action {member.step_index + 1} · {member.action} restart target"
                         if edge.kind == "restart_at" else
                         f"Action {member.step_index + 1} · {member.action} input")
                side = "in"
                relation = edge.kind
                output_name = None
            specs[key] = (member.step_index, label, side)
            self.port_members[key] = (member_key, relation, output_name, side)

        if not specs:
            specs[("empty", self.group_id)] = (-1, "No external connections", "in")
        ordered = sorted(specs.items(), key=lambda pair: (pair[1][2], pair[1][0], pair[1][1]))
        for index, (key, (_, label, side)) in enumerate(ordered):
            y = 74.0 + index * 27.0
            x = 0.0 if side == "in" else self.WIDTH
            self.port_positions[key] = QPointF(x, y)
            self.port_labels[key] = label
            self.port_kinds[key] = key[2] if key[0] != "empty" else "input"
            if key[0] != "empty":
                member_key, relation, output_name, _ = self.port_members[key]
                self.port_items[key] = GraphPortItem(
                    self,
                    label=label,
                    output=side == "out",
                    output_name=output_name,
                    relation=relation,
                    position_x=x,
                    y=y,
                    width=self.WIDTH,
                )
                port_item = self.port_items[key]
                port_item.member_key = member_key
                port_item.edge_kind = relation
                port_item.group_id = self.group_id

    def boundingRect(self) -> QRectF:
        return QRectF(-8, -8, self.WIDTH + 16, self.height + 16)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        del option, widget
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = _ACCENT_GROUP.lighter(135) if self.isSelected() or self.isUnderMouse() else QColor("#347f79")
        painter.setPen(QPen(border, 2.2 if self.isSelected() else 1.4))
        shadow = QColor("#080b10")
        shadow.setAlpha(35)
        painter.setBrush(shadow)
        painter.drawRoundedRect(QRectF(0, 4, self.WIDTH, self.height), 13, 13)
        painter.setPen(QPen(border, 2.2 if self.isSelected() else 1.4))
        painter.setBrush(QColor("#ffffff"))
        painter.drawRoundedRect(QRectF(0, 0, self.WIDTH, self.height), 12, 12)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_ACCENT_GROUP)
        painter.drawRoundedRect(QRectF(1, 1, self.WIDTH - 2, 38), 11, 11)
        painter.fillRect(QRectF(1, 28, self.WIDTH - 2, 11), _ACCENT_GROUP)
        painter.setBrush(_ACCENT_GROUP)
        painter.drawRoundedRect(QRectF(1, 1, 4, 37), 2, 2)
        title = QFont("Segoe UI", 10)
        title.setBold(True)
        painter.setFont(title)
        painter.setPen(QColor("#ffffff"))
        title_text = painter.fontMetrics().elidedText(
            self.name, Qt.TextElideMode.ElideRight, int(self.WIDTH - 28)
        )
        painter.drawText(QRectF(14, 5, self.WIDTH - 28, 24), Qt.AlignmentFlag.AlignVCenter, title_text)
        painter.setFont(QFont("Segoe UI", 8))
        painter.setPen(QColor("#475467"))
        subtitle = f"{len(self.members)} actions  ·  {self.summary}"
        subtitle = painter.fontMetrics().elidedText(
            subtitle, Qt.TextElideMode.ElideRight, int(self.WIDTH - 28)
        )
        painter.drawText(
            QRectF(14, 39, self.WIDTH - 28, 15),
            Qt.AlignmentFlag.AlignVCenter,
            subtitle,
        )
        for key, position in self.port_positions.items():
            color = _ACCENT_REPEAT if self.port_kinds.get(key) == "restart_at" else _ACCENT_GROUP
            rect = QRectF(12 if position.x() == 0 else self.WIDTH - 190, position.y() - 10, 178, 20)
            alignment = Qt.AlignmentFlag.AlignLeft if position.x() == 0 else Qt.AlignmentFlag.AlignRight
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#f5f7fa"))
            painter.drawRoundedRect(rect, 5, 5)
            painter.setPen(color.darker(120))
            port_label = painter.fontMetrics().elidedText(
                self.port_labels[key], Qt.TextElideMode.ElideRight, int(rect.width() - 8)
            )
            painter.drawText(rect, alignment | Qt.AlignmentFlag.AlignVCenter, port_label)

    def hoverEnterEvent(self, event) -> None:
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()
        super().hoverLeaveEvent(event)

    def endpoint(self, edge: GraphEdge, source: bool) -> QPointF:
        key = self._edge_port_key(edge, source)
        port = self.port_items.get(key)
        return port.scenePos() if port is not None else self.mapToScene(self.port_positions[key])

    def refresh_ports(self) -> None:
        self.prepareGeometryChange()
        for item in self.port_items.values():
            scene = item.scene()
            if scene is not None:
                scene.removeItem(item)
            else:
                item.setParentItem(None)
        self.port_items.clear()
        self.port_positions.clear()
        self.port_labels.clear()
        self.port_kinds.clear()
        self.port_members.clear()
        self._build_ports()
        self.height = 86.0 + max(1, len(self.port_positions)) * 27.0
        self.update()

    def itemChange(self, change, value):
        result = super().itemChange(change, value)
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            position = QPointF(value)
            delta = position - self._last_pos
            self._last_pos = position
            scene = self.scene()
            if isinstance(scene, WorkflowGraphScene) and (delta.x() or delta.y()):
                scene.move_collapsed_group(self.group_id, delta)
        return result

    def mouseDoubleClickEvent(self, event) -> None:
        scene = self.scene()
        if isinstance(scene, WorkflowGraphScene):
            scene.toggle_group(self.group_id)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            scene = self.scene()
            if isinstance(scene, WorkflowGraphScene):
                scene._node_drag_active = True

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        scene = self.scene()
        if isinstance(scene, WorkflowGraphScene):
            scene.resolve_group_collision(self)
            scene._node_drag_active = False
            scene.update_scene_bounds()

    def contextMenuEvent(self, event) -> None:
        scene = self.scene()
        if not isinstance(scene, WorkflowGraphScene):
            super().contextMenuEvent(event)
            return
        menu = QMenu()
        expand = menu.addAction("Expand complex action")
        edit = menu.addAction("Edit complex-action membership…")
        remove = menu.addAction("Remove complex-action membership")
        chosen = menu.exec(event.screenPos())
        if chosen is expand:
            scene.toggle_group(self.group_id)
        elif chosen is edit:
            scene.edit_group_requested.emit(self.group_id)
        elif chosen is remove:
            scene.ungroup_requested.emit(self.group_id)
        event.accept()


class GraphRouteHandle(QGraphicsEllipseItem):
    """Draggable presentation waypoint for a semantic connection route."""

    def __init__(self, edge: GraphConnectionItem, index: int, position: QPointF):
        super().__init__(-7.0, -7.0, 14.0, 14.0, edge)
        self.edge = edge
        self.route_index = index
        self._syncing = True
        self.setBrush(QColor("#ffffff"))
        self.setPen(QPen(QColor("#475467"), 2.0))
        self.setZValue(4)
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setToolTip("Drag to route this connection. Right-click the line to add a point.")
        self.setPos(position)
        self._syncing = False

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange and not self._syncing:
            scene = self.edge.graph_scene
            if isinstance(scene, WorkflowGraphScene) and not scene.route_point_is_clear(self.edge.edge, value):
                return self.pos()
        result = super().itemChange(change, value)
        if (change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged
                and not self._syncing and self.edge.graph_scene is not None):
            self.edge.graph_scene.update_route_point(self.edge, self.route_index, self.pos())
        return result


class GraphSegmentHandle(QGraphicsPathItem):
    """Wide hit target that moves an orthogonal connection segment directly."""

    def __init__(self, edge: GraphConnectionItem, segment_index: int):
        super().__init__(edge)
        self.edge = edge
        self.segment_index = segment_index
        self._drag_start_scene_pos: QPointF | None = None
        self._drag_base_route: list[QPointF] | None = None
        self._drag_base_path: QPainterPath | None = None
        self.setZValue(5)
        self.setAcceptHoverEvents(True)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setToolTip("Drag this connection segment to adjust its route.")

    def shape(self):
        stroker = QPainterPathStroker()
        stroker.setWidth(24.0)
        return stroker.createStroke(self.path())

    def paint(self, painter, option, widget=None) -> None:
        del option, widget
        if self.path().isEmpty():
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#9bb5df"), 7.0, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap))
        painter.drawPath(self.path())
        point = self.path().pointAtPercent(0.5)
        painter.setPen(QPen(QColor("#5876a6"), 1.2))
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(point, 4.0, 4.0)

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        self._drag_start_scene_pos = QPointF(event.scenePos())
        self._drag_base_route = [QPointF(point) for point in self.edge._route_points]
        self._drag_base_path = QPainterPath(self.path())
        self.edge._segment_drag_active = True
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if (self._drag_start_scene_pos is None or self._drag_base_route is None
                or self._drag_base_path is None or self.edge.graph_scene is None):
            event.ignore()
            return
        current = QPointF(event.scenePos())
        total_delta = current - self._drag_start_scene_pos
        moved = self.edge.graph_scene.move_route_segment(
            self.edge,
            self.segment_index,
            total_delta,
            base_route=self._drag_base_route,
        )
        if moved and not self._drag_base_path.isEmpty():
            start = self._drag_base_path.pointAtPercent(0.0)
            end = self._drag_base_path.pointAtPercent(1.0)
            offset = (QPointF(0.0, total_delta.y())
                      if math.isclose(start.y(), end.y(), abs_tol=0.5)
                      else QPointF(total_delta.x(), 0.0))
            # Rebase every mouse move on the route captured at press time. The
            # edge path is rebuilt during the drag, so applying incremental
            # deltas to its changing segment indices can otherwise move a
            # different bend on the second event.
            self.setPath(self._drag_base_path.translated(offset))
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        self._drag_start_scene_pos = None
        self._drag_base_route = None
        self._drag_base_path = None
        self.edge._segment_drag_active = False
        self.edge.update_path()
        event.accept()


class GraphConnectionItem(QGraphicsPathItem):
    """Directional line for a resolved semantic input edge."""

    def __init__(
        self,
        edge: GraphEdge,
        source: GraphNodeItem,
        target: GraphNodeItem,
        graph_scene: WorkflowGraphScene | None = None,
    ):
        super().__init__()
        self.edge = edge
        self.source_node = source
        self.target_node = target
        self.graph_scene = graph_scene
        # Edges sit above cards so their arrow tips and badges remain visible.
        # Orthogonal routing keeps the line outside unrelated cards.
        self.setZValue(2)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)
        if edge.kind == "restart_at":
            color = _ACCENT_REPEAT
            style = Qt.PenStyle.DashLine
        else:
            color = QColor("#78a9e8") if edge.output_name is None else _ACCENT_SEPARATE
            style = Qt.PenStyle.SolidLine
        self._base_color = QColor(color)
        self._line_style = style
        self._label_rect = QRectF()
        self._route_points: list[QPointF] = []
        self._route_handles: list[GraphRouteHandle] = []
        self._segment_handles: list[GraphSegmentHandle] = []
        self._segment_drag_active = False
        self._sync_pen()
        source_label = f"Action {source.node.step_index + 1}: {_action_display_name(source.node.action)}"
        target_label = f"Action {target.node.step_index + 1}: {_action_display_name(target.node.action)}"
        self.setToolTip(
            f"{edge.kind}: {source_label}"
            f"{f' · {edge.output_name}' if edge.output_name else ''} → {target_label}\n"
            "Right-click or select and press Delete to remove this connection."
        )
        self.update_path()

    def _sync_pen(self) -> None:
        color = QColor(self._base_color)
        if self.isSelected():
            color = color.lighter(140)
        elif self.isUnderMouse():
            color = color.lighter(125)
        self.setPen(QPen(color, 3.8 if self.isSelected() else 3.0 if self.isUnderMouse() else 2.3,
                         self._line_style, Qt.PenCapStyle.RoundCap))

    def itemChange(self, change, value):
        result = super().itemChange(change, value)
        if change == QGraphicsItem.GraphicsItemChange.ItemSelectedHasChanged:
            self._sync_pen()
            self._sync_route_handles()
            self._sync_segment_handles()
        return result

    def hoverEnterEvent(self, event) -> None:
        self._sync_pen()
        self._sync_route_handles()
        self._sync_segment_handles()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self._sync_pen()
        self._sync_route_handles()
        self._sync_segment_handles()
        super().hoverLeaveEvent(event)

    def _sync_route_handles(self) -> None:
        if self.graph_scene is None:
            return
        positions = self.graph_scene.graph.route_points(self.edge)
        visible = self.isSelected() or self.isUnderMouse()
        if not visible or not positions:
            for handle in self._route_handles:
                if handle.scene() is not None:
                    self.graph_scene.removeItem(handle)
            self._route_handles.clear()
            return
        while len(self._route_handles) > len(positions):
            handle = self._route_handles.pop()
            if handle.scene() is not None:
                self.graph_scene.removeItem(handle)
        while len(self._route_handles) < len(positions):
            index = len(self._route_handles)
            self._route_handles.append(GraphRouteHandle(self, index, positions[index]))
        for index, (handle, point) in enumerate(zip(self._route_handles, positions)):
            handle.route_index = index
            if (handle.pos() - point).manhattanLength() > 0.5:
                handle._syncing = True
                handle.setPos(point)
                handle._syncing = False

    def _sync_segment_handles(self) -> None:
        if self.graph_scene is None or self._segment_drag_active:
            return
        visible = self.isSelected() or self.isUnderMouse()
        editable_points = self.editable_route_points()
        segment_indices = (
            [index for index, (first, second) in enumerate(
                zip(editable_points, editable_points[1:])
            ) if (second - first).manhattanLength() >= 8.0]
            if visible else []
        )
        while len(self._segment_handles) > len(segment_indices):
            handle = self._segment_handles.pop()
            if handle.scene() is not None:
                self.graph_scene.removeItem(handle)
        while len(self._segment_handles) < len(segment_indices):
            index = segment_indices[len(self._segment_handles)]
            self._segment_handles.append(GraphSegmentHandle(self, index))
        for handle, index in zip(self._segment_handles, segment_indices):
            handle.segment_index = index
            segment = QPainterPath(editable_points[index])
            segment.lineTo(editable_points[index + 1])
            handle.setPath(segment)

    def editable_route_points(self, route: list[QPointF] | None = None) -> list[QPointF]:
        """Return the orthogonal path between routing anchors, excluding port stubs."""
        if self.graph_scene is None:
            return []
        points = list(self._route_points if route is None else route)
        if len(points) < 2:
            return []
        candidates = [
            self.graph_scene.edge_routing_point(self.edge, source=True),
            *points[1:-1],
            self.graph_scene.edge_routing_point(self.edge, source=False),
        ]
        compact: list[QPointF] = []
        for point in candidates:
            if compact and (point - compact[-1]).manhattanLength() < 0.5:
                continue
            if len(compact) >= 2:
                first, middle = compact[-2], compact[-1]
                same_x = (math.isclose(first.x(), middle.x(), abs_tol=0.5)
                          and math.isclose(middle.x(), point.x(), abs_tol=0.5))
                same_y = (math.isclose(first.y(), middle.y(), abs_tol=0.5)
                          and math.isclose(middle.y(), point.y(), abs_tol=0.5))
                if same_x or same_y:
                    compact[-1] = QPointF(point)
                    continue
            compact.append(QPointF(point))
        return compact

    def contextMenuEvent(self, event) -> None:
        menu = QMenu()
        add_point = menu.addAction("Add routing point here")
        reset = menu.addAction("Reset automatic route")
        menu.addSeparator()
        remove = menu.addAction("Remove connection")
        chosen = menu.exec(event.screenPos())
        if self.graph_scene is None:
            event.accept()
            return
        if chosen is add_point:
            self.setSelected(True)
            self.graph_scene.add_route_point(self, event.scenePos())
        elif chosen is reset:
            self.graph_scene.reset_route(self)
        elif chosen is remove:
            self.graph_scene.disconnect_edge(self)
        event.accept()

    def update_path(self) -> None:
        if self.graph_scene is not None:
            start = self.graph_scene.edge_endpoint(self.edge, source=True)
            end = self.graph_scene.edge_endpoint(self.edge, source=False)
        elif self.edge.kind == "restart_at":
            start = self.source_node.restart_port.scenePos()
            end = self.target_node.restart_target_position()
        else:
            start = self.source_node.port_scene_position(self.edge.output_name)
            end = self.target_node.input_port.scenePos()
        if self.graph_scene is not None:
            points = self.graph_scene.route_edge(self.edge)
        else:
            points = [start, QPointF(end.x(), start.y()), end]
        label_rect = self.graph_scene.edge_label_rect(self.edge, points) if self.graph_scene else QRectF()
        self.prepareGeometryChange()
        self._route_points = points
        path = QPainterPath(points[0] if points else start)
        for point in points[1:]:
            path.lineTo(point)
        self.setPath(path)
        self._arrow_tip = points[-1] if points else end
        previous = points[-2] if len(points) > 1 else start
        self._arrow_previous = previous
        self._label_rect = label_rect
        self._sync_route_handles()
        if not self._segment_drag_active:
            self._sync_segment_handles()
        self.update()

    def boundingRect(self) -> QRectF:
        bounds = super().boundingRect()
        if not self._label_rect.isNull():
            bounds = bounds.united(self._label_rect)
        return bounds.adjusted(-3, -3, 3, 3)

    def shape(self):
        stroker = QPainterPathStroker()
        stroker.setWidth(14.0)
        result = stroker.createStroke(self.path())
        if not self._label_rect.isNull():
            result.addRect(self._label_rect)
        return result

    def paint(self, painter, option, widget=None) -> None:
        super().paint(painter, option, widget)
        path = self.path()
        if path.elementCount() < 2:
            return
        endpoint = self._arrow_tip
        previous = self._arrow_previous
        direction = endpoint - previous
        length = math.hypot(direction.x(), direction.y()) or 1.0
        ux, uy = direction.x() / length, direction.y() / length
        # Keep input arrowheads outside the visible port circle, which is
        # painted above the edge for reliable hit testing.
        inset = min(7.0, length * 0.45) if self.edge.kind == "input" else 0.0
        tip = QPointF(endpoint.x() - ux * inset, endpoint.y() - uy * inset)
        size = 9.0
        base = QPointF(tip.x() - ux * size, tip.y() - uy * size)
        side = QPointF(-uy * size * 0.55, ux * size * 0.55)
        triangle = QPolygonF([tip, base + side, base - side])
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.pen().color())
        painter.drawPolygon(triangle)
        painter.restore()
        label = self.edge.output_name or ("restart" if self.edge.kind == "restart_at" else "")
        if label:
            badge = self._label_rect
            painter.save()
            painter.setPen(QPen(self.pen().color(), 1))
            painter.setBrush(QColor("#ffffff"))
            painter.drawRoundedRect(badge, 4, 4)
            painter.setPen(QColor("#344154"))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
            painter.restore()


class WorkflowGraphScene(QGraphicsScene):
    """Scene for validated semantic connections and presentation-only positions."""

    status_message = Signal(str)
    edit_node_requested = Signal(str)
    edit_chemicals_requested = Signal(str)
    delete_node_requested = Signal(str)
    group_nodes_requested = Signal()
    edit_group_requested = Signal(str)
    ungroup_requested = Signal(str)
    restart_target_requested = Signal(str)
    operation_rejected = Signal(str)

    def __init__(self, graph: SemanticWorkflowGraph, parent=None):
        super().__init__(parent)
        self.graph = graph
        self.node_items: dict[str, GraphNodeItem] = {}
        self.collapsed_groups: dict[str, GraphGroupItem] = {}
        self.edge_items: list[GraphConnectionItem] = []
        self._connection_source: tuple[str, str | None, str] | None = None
        self._connection_source_port: GraphPortItem | None = None
        self._connection_preview: QGraphicsPathItem | None = None
        self._connection_release_position = QPointF()
        self._connection_target_item: QGraphicsItem | None = None
        self._connection_target_valid: bool | None = None
        view_state = graph.presentation_state.get("view", {})
        self.support_actions_visible = bool(view_state.get("support_actions_visible", True))
        self._hidden_support_keys: set[str] = set()
        self._node_drag_active = False
        self._moving_group = False
        self.refresh_from_model()

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:
        painter.fillRect(rect, _CANVAS_BACKGROUND)
        views = self.views()
        scale = views[0].transform().m11() if views else 1.0
        _paint_graph_grid(painter, rect, scale)

    def refresh_from_model(self) -> None:
        """Rebuild only the presentation items from the current semantic model."""
        self.clear()
        self.node_items = {}
        self.collapsed_groups = {}
        self.edge_items = []
        self._connection_source = None
        self._connection_source_port = None
        self._connection_preview = None
        self._connection_target_item = None
        self._connection_target_valid = None
        positions = self.graph.initial_positions()
        for key, node in self.graph.nodes.items():
            item = GraphNodeItem(node, positions.get(key, QPointF(50, 50)))
            self.node_items[key] = item
            self.addItem(item)
        for item in self.node_items.values():
            self.resolve_collision(item)
        group_ids = sorted({
            str(item.node.original_step["complex_group_id"])
            for item in self.node_items.values()
            if item.node.original_step.get("complex_group_id")
        })
        for group_id in group_ids:
            if self.graph.is_group_collapsed(group_id):
                self._collapse_group_items(group_id)
        if not self.support_actions_visible:
            self._refresh_hidden_support_keys()
        for group in self.collapsed_groups.values():
            self.resolve_group_collision(group)
        self._render_edges()
        if not self.support_actions_visible:
            self._apply_support_visibility()
        self.setSceneRect(_stable_scene_rect(self.itemsBoundingRect().adjusted(-80, -80, 100, 100)))

    def _render_edges(self) -> None:
        for old_item in self.edge_items:
            self.removeItem(old_item)
        self.edge_items.clear()
        for group in self.collapsed_groups.values():
            group.refresh_ports()
        for edge in self.graph.edges:
            if edge.source_key in self._hidden_support_keys or edge.target_key in self._hidden_support_keys:
                continue
            source = self.node_items.get(edge.source_key)
            target = self.node_items.get(edge.target_key)
            if source is None or target is None:
                continue
            source_group = self._collapsed_group_for_node(edge.source_key)
            target_group = self._collapsed_group_for_node(edge.target_key)
            if source_group is not None and source_group is target_group:
                continue
            item = GraphConnectionItem(edge, source, target, self)
            self.edge_items.append(item)
            self.addItem(item)
        for item in self.node_items.values():
            item.update()
        bounds = self.itemsBoundingRect().adjusted(-80, -80, 100, 100)
        if not bounds.isNull():
            self.setSceneRect(_stable_scene_rect(bounds))

    def _group_members(self, group_id: str) -> list[GraphNodeItem]:
        return [
            item for item in self.node_items.values()
            if item.node.original_step.get("complex_group_id") == group_id
        ]

    def _group_position(self, members: list[GraphNodeItem]) -> QPointF:
        if not members:
            return QPointF(50, 50)
        return QPointF(
            min(item.pos().x() for item in members),
            min(item.pos().y() for item in members),
        )

    def _collapse_group_items(self, group_id: str) -> None:
        members = self._group_members(group_id)
        if not members:
            return
        for item in members:
            item.setVisible(False)
        group = GraphGroupItem(self.graph, group_id, members, self._group_position(members))
        self.collapsed_groups[group_id] = group
        self.addItem(group)

    def _collapsed_group_for_node(self, key: str) -> GraphGroupItem | None:
        node = self.graph.nodes.get(key)
        if node is None:
            return None
        group_id = node.original_step.get("complex_group_id")
        return self.collapsed_groups.get(str(group_id)) if group_id else None

    def edge_endpoint(self, edge: GraphEdge, *, source: bool) -> QPointF:
        key = edge.source_key if source else edge.target_key
        group = self._collapsed_group_for_node(key)
        if group is not None:
            return group.endpoint(edge, source)
        node = self.node_items[key]
        if edge.kind == "restart_at":
            return node.restart_port.scenePos() if source else node.restart_target_position()
        return node.port_scene_position(edge.output_name) if source else node.input_port.scenePos()

    def edge_routing_point(self, edge: GraphEdge, *, source: bool) -> QPointF:
        """Point just outside the node where the orthogonal route begins/ends."""
        endpoint = self.edge_endpoint(edge, source=source)
        key = edge.source_key if source else edge.target_key
        group = self._collapsed_group_for_node(key)
        distance = 22.0
        if group is not None:
            port_key = GraphGroupItem._edge_port_key(edge, source)
            port_position = group.port_positions.get(port_key)
            if port_position is not None:
                direction = -1.0 if math.isclose(port_position.x(), 0.0, abs_tol=0.5) else 1.0
                return endpoint + QPointF(direction * distance, 0.0)
        if source:
            # Normal outputs and Repeat restart ports sit on the right edge.
            return endpoint + QPointF(distance, 0.0)
        if edge.kind == "restart_at":
            # The expanded Repeat target is attached at the top of its action.
            return endpoint + QPointF(0.0, -distance)
        return endpoint + QPointF(-distance, 0.0)

    @staticmethod
    def _segment_clear(start: QPointF, end: QPointF, obstacles: list[QRectF]) -> bool:
        """Return whether an orthogonal segment avoids all obstacle interiors."""
        epsilon = 0.5
        if math.isclose(start.y(), end.y(), abs_tol=epsilon):
            left, right = sorted((start.x(), end.x()))
            y = start.y()
            for rect in obstacles:
                if rect.top() + epsilon < y < rect.bottom() - epsilon:
                    if min(right, rect.right()) - max(left, rect.left()) > epsilon:
                        return False
            return True
        if math.isclose(start.x(), end.x(), abs_tol=epsilon):
            top, bottom = sorted((start.y(), end.y()))
            x = start.x()
            for rect in obstacles:
                if rect.left() + epsilon < x < rect.right() - epsilon:
                    if min(bottom, rect.bottom()) - max(top, rect.top()) > epsilon:
                        return False
            return True
        return False

    def _edge_obstacles(self, edge: GraphEdge) -> tuple[list[QRectF], list[QRectF]]:
        source_key, target_key = edge.source_key, edge.target_key
        source_group = self._collapsed_group_for_node(source_key)
        target_group = self._collapsed_group_for_node(target_key)
        source_item = source_group or self.node_items[source_key]
        target_item = target_group or self.node_items[target_key]
        route_obstacles = []
        label_obstacles = []
        for item in self.items():
            if not isinstance(item, (GraphNodeItem, GraphGroupItem)) or not item.isVisible():
                continue
            if item is source_item or item is target_item:
                label_obstacles.append(item.sceneBoundingRect().adjusted(-5, -5, 5, 5))
                continue
            rect = item.sceneBoundingRect()
            label_obstacles.append(rect.adjusted(-5, -5, 5, 5))
            route_obstacles.append(rect.adjusted(-22, -22, 22, 22))
        return route_obstacles, label_obstacles

    def route_edge(self, edge: GraphEdge) -> list[QPointF]:
        """Route between node anchors through saved, user-controlled waypoints."""
        start = self.edge_endpoint(edge, source=True)
        end = self.edge_endpoint(edge, source=False)
        route_start = self.edge_routing_point(edge, source=True)
        route_end = self.edge_routing_point(edge, source=False)
        _, label_obstacles = self._edge_obstacles(edge)
        waypoints = [point for point in self.graph.route_points(edge)
                     if not any(rect.contains(point) for rect in label_obstacles)]
        anchors = [route_start, *waypoints, route_end]
        result = [start, route_start]
        for first, second in zip(anchors, anchors[1:]):
            result.extend(self._route_automatic_segment(edge, first, second)[1:])
        result.append(end)
        compact: list[QPointF] = []
        for point in result:
            if compact and (point - compact[-1]).manhattanLength() < 0.5:
                continue
            if len(compact) >= 2:
                first, middle = compact[-2], compact[-1]
                if (math.isclose(first.x(), middle.x(), abs_tol=0.5)
                        and math.isclose(middle.x(), point.x(), abs_tol=0.5)):
                    compact[-1] = point
                    continue
                if (math.isclose(first.y(), middle.y(), abs_tol=0.5)
                        and math.isclose(middle.y(), point.y(), abs_tol=0.5)):
                    compact[-1] = point
                    continue
            compact.append(point)
        return compact

    def _route_automatic_segment(
        self, edge: GraphEdge, route_start: QPointF, route_end: QPointF
    ) -> list[QPointF]:
        """Find a short orthogonal path between two route anchors."""
        obstacles, _ = self._edge_obstacles(edge)

        def compact_route(points):
            compact: list[QPointF] = []
            for point in points:
                if compact and (point - compact[-1]).manhattanLength() < 0.5:
                    continue
                if len(compact) >= 2:
                    first, middle = compact[-2], compact[-1]
                    if (math.isclose(first.x(), middle.x(), abs_tol=0.5)
                            and math.isclose(middle.x(), point.x(), abs_tol=0.5)):
                        compact[-1] = point
                        continue
                    if (math.isclose(first.y(), middle.y(), abs_tol=0.5)
                            and math.isclose(middle.y(), point.y(), abs_tol=0.5)):
                        compact[-1] = point
                        continue
                compact.append(point)
            return compact

        horizontal_first = compact_route([route_start, QPointF(route_end.x(), route_start.y()), route_end])
        vertical_first = compact_route([route_start, QPointF(route_start.x(), route_end.y()), route_end])
        clear_routes = [
            route for route in (horizontal_first, vertical_first)
            if all(self._segment_clear(first, second, obstacles)
                   for first, second in zip(route, route[1:]))
        ]
        if clear_routes:
            inner = min(
                clear_routes,
                key=lambda route: (len(route), sum(
                    abs(second.x() - first.x()) + abs(second.y() - first.y())
                    for first, second in zip(route, route[1:])
                )),
            )
            return compact_route([route_start, *inner[1:-1], route_end])
        routing_bounds = QRectF(route_start, route_end).normalized().adjusted(-100, -100, 100, 100)
        obstacles = [rect for rect in obstacles if rect.intersects(routing_bounds)]

        xs = {float(route_start.x()), float(route_end.x()), routing_bounds.left(), routing_bounds.right()}
        ys = {float(route_start.y()), float(route_end.y()), routing_bounds.top(), routing_bounds.bottom()}
        for rect in obstacles:
            xs.update((float(rect.left()), float(rect.right())))
            ys.update((float(rect.top()), float(rect.bottom())))
        sorted_x = sorted(xs)
        sorted_y = sorted(ys)
        x_index = {value: index for index, value in enumerate(sorted_x)}
        y_index = {value: index for index, value in enumerate(sorted_y)}
        start_key = (x_index[float(route_start.x())], y_index[float(route_start.y())])
        end_key = (x_index[float(route_end.x())], y_index[float(route_end.y())])

        def point_for(key):
            return QPointF(sorted_x[key[0]], sorted_y[key[1]])

        valid = {}
        for yi, y in enumerate(sorted_y):
            for xi, x in enumerate(sorted_x):
                point = QPointF(x, y)
                key = (xi, yi)
                if key in {start_key, end_key} or not any(
                    rect.adjusted(0.5, 0.5, -0.5, -0.5).contains(point)
                    for rect in obstacles
                ):
                    valid[key] = point

        adjacency: dict[tuple[int, int], list[tuple[int, int]]] = {key: [] for key in valid}
        for yi in range(len(sorted_y)):
            row = sorted(key for key in valid if key[1] == yi)
            for left, right in zip(row, row[1:]):
                if self._segment_clear(valid[left], valid[right], obstacles):
                    adjacency[left].append(right)
                    adjacency[right].append(left)
        for xi in range(len(sorted_x)):
            column = sorted((key for key in valid if key[0] == xi), key=lambda key: key[1])
            for upper, lower in zip(column, column[1:]):
                if self._segment_clear(valid[upper], valid[lower], obstacles):
                    adjacency[upper].append(lower)
                    adjacency[lower].append(upper)

        initial = (start_key, "")
        distances = {initial: 0.0}
        previous: dict[tuple[tuple[int, int], str], tuple[tuple[int, int], str]] = {}
        pending = [(0.0, initial)]
        final = None
        while pending:
            cost, state = heapq.heappop(pending)
            if cost != distances.get(state):
                continue
            key, prior_orientation = state
            if key == end_key:
                final = state
                break
            current = valid[key]
            for neighbor in adjacency.get(key, ()):
                next_point = valid[neighbor]
                orientation = "h" if math.isclose(current.y(), next_point.y()) else "v"
                distance = abs(current.x() - next_point.x()) + abs(current.y() - next_point.y())
                next_cost = cost + distance + (34.0 if prior_orientation and prior_orientation != orientation else 0.0)
                next_state = (neighbor, orientation)
                if next_cost < distances.get(next_state, float("inf")):
                    distances[next_state] = next_cost
                    previous[next_state] = state
                    heapq.heappush(pending, (next_cost, next_state))

        if final is None:
            # A final fallback retains a legible orthogonal direction if a
            # malformed/overlapping graph leaves no visibility-graph route.
            return compact_route([route_start, QPointF(route_end.x(), route_start.y()), route_end])
        keys = [final]
        while keys[-1] != initial:
            keys.append(previous[keys[-1]])
        keys.reverse()
        points = [valid[state[0]] for state in keys]
        return compact_route([route_start, *points[1:-1], route_end])

    def edge_label_rect(self, edge: GraphEdge, points: list[QPointF]) -> QRectF:
        label = edge.output_name or ("restart" if edge.kind == "restart_at" else "")
        if not label or len(points) < 2:
            return QRectF()
        metrics = QFontMetrics(QFont("Sans Serif", 8))
        width = metrics.horizontalAdvance(label) + 16
        height = 20.0
        obstacles, label_obstacles = self._edge_obstacles(edge)
        del obstacles
        segments = sorted(
            zip(points, points[1:]),
            key=lambda pair: abs(pair[1].x() - pair[0].x()) + abs(pair[1].y() - pair[0].y()),
            reverse=True,
        )
        candidates = []
        for first, second in segments:
            horizontal = math.isclose(first.y(), second.y(), abs_tol=0.5)
            length = abs(second.x() - first.x()) if horizontal else abs(second.y() - first.y())
            if length < 8:
                continue
            for fraction in (0.5, 0.35, 0.65, 0.2, 0.8):
                center = first + (second - first) * fraction
                offsets = (0.0, -14.0, 14.0, -26.0, 26.0)
                for offset in offsets:
                    adjusted = QPointF(center.x(), center.y() + offset) if horizontal else QPointF(center.x() + offset, center.y())
                    candidates.append(QRectF(adjusted.x() - width / 2, adjusted.y() - height / 2, width, height))
        if not candidates:
            center = points[len(points) // 2]
            return QRectF(center.x() - width / 2, center.y() - height / 2, width, height)
        for candidate in candidates:
            if not any(candidate.intersects(obstacle) for obstacle in label_obstacles):
                return candidate
        return candidates[0]

    def route_point_is_clear(self, edge: GraphEdge, position: QPointF) -> bool:
        del edge
        for item in self.items():
            if not isinstance(item, (GraphNodeItem, GraphGroupItem)) or not item.isVisible():
                continue
            # GraphNodeItem.sceneBoundingRect() includes its 9 px selection halo.
            # Treating that invisible halo as part of the card made the narrow
            # corridor between two port anchors unusable for vertical routes.
            # Waypoints still keep a 5 px clearance from the visible card body.
            if isinstance(item, GraphNodeItem):
                card_rect = item.mapRectToScene(QRectF(0, 0, item.width, item.height))
            else:
                card_rect = item.sceneBoundingRect()
            if card_rect.adjusted(-5, -5, 5, 5).contains(position):
                return False
        return True

    def update_route_point(
        self, edge_item: GraphConnectionItem, index: int, position: QPointF
    ) -> None:
        points = self.graph.route_points(edge_item.edge)
        if not 0 <= index < len(points) or not self.route_point_is_clear(edge_item.edge, position):
            return
        points[index] = QPointF(position)
        self.graph.set_route_points(edge_item.edge, points)
        edge_item.update_path()

    def move_route_segment(
        self,
        edge_item: GraphConnectionItem,
        segment_index: int,
        delta: QPointF,
        *,
        base_route: list[QPointF] | None = None,
    ) -> bool:
        """Move one rendered orthogonal segment while keeping both port anchors fixed.

        ``segment_index`` indexes the editable route between the routing anchors,
        rather than the compacted rendered path between the ports. ``base_route``
        lets a mouse drag recompute each move from its press-time geometry so
        route compaction cannot change which segment a later mouse event moves.
        """
        route = base_route if base_route is not None else edge_item._route_points
        inner = edge_item.editable_route_points(route)
        if segment_index < 0 or segment_index + 1 >= len(inner):
            return False
        first, second = inner[segment_index], inner[segment_index + 1]
        if math.isclose(first.y(), second.y(), abs_tol=0.5):
            offset = QPointF(0.0, delta.y())
        elif math.isclose(first.x(), second.x(), abs_tol=0.5):
            offset = QPointF(delta.x(), 0.0)
        else:
            return False
        if offset.manhattanLength() < 0.5:
            return False

        last_segment = segment_index + 1 == len(inner) - 1
        if len(inner) == 2 and segment_index == 0:
            # A direct route gets a short orthogonal lead at each fixed anchor.
            candidate = [inner[0], inner[0] + offset, inner[1] + offset, inner[1]]
        elif segment_index == 0:
            # Keep the source routing anchor fixed and add a connector before
            # the shifted first segment. This makes the visible first segment
            # editable even when path compaction merged it with the port stub.
            candidate = [inner[0], inner[0] + offset, inner[1] + offset, *inner[2:]]
        elif last_segment:
            # Keep the destination routing anchor fixed and connect the moved
            # last segment back to it.
            candidate = [*inner[:-2], inner[-2] + offset, inner[-1] + offset, inner[-1]]
        else:
            candidate = [QPointF(point) for point in inner]
            candidate[segment_index] = candidate[segment_index] + offset
            candidate[segment_index + 1] = candidate[segment_index + 1] + offset

        # Remove duplicate and collinear points without changing the route.
        compact: list[QPointF] = []
        for point in candidate:
            if compact and (point - compact[-1]).manhattanLength() < 0.5:
                continue
            if len(compact) >= 2:
                prior, middle = compact[-2], compact[-1]
                if ((math.isclose(prior.x(), middle.x(), abs_tol=0.5)
                     and math.isclose(middle.x(), point.x(), abs_tol=0.5))
                        or (math.isclose(prior.y(), middle.y(), abs_tol=0.5)
                            and math.isclose(middle.y(), point.y(), abs_tol=0.5))):
                    compact[-1] = QPointF(point)
                    continue
            compact.append(QPointF(point))

        waypoints = compact[1:-1]
        if not waypoints or any(
            not self.route_point_is_clear(edge_item.edge, point) for point in waypoints
        ):
            return False
        obstacles, _labels = self._edge_obstacles(edge_item.edge)
        if any(
            not self._segment_clear(start, end, obstacles)
            for start, end in zip(compact, compact[1:])
        ):
            return False

        self.graph.set_route_points(edge_item.edge, waypoints)
        edge_item.update_path()
        return True

    @staticmethod
    def _route_progress(points: list[QPointF], point: QPointF) -> float:
        total = sum((second - first).manhattanLength()
                    for first, second in zip(points, points[1:]))
        if total <= 0:
            return 0.0
        travelled = 0.0
        nearest = (float("inf"), 0.0)
        for first, second in zip(points, points[1:]):
            dx, dy = second.x() - first.x(), second.y() - first.y()
            length_squared = dx * dx + dy * dy
            if length_squared <= 0:
                continue
            fraction = max(0.0, min(1.0,
                ((point.x() - first.x()) * dx + (point.y() - first.y()) * dy) / length_squared
            ))
            projected = QPointF(first.x() + fraction * dx, first.y() + fraction * dy)
            distance = (projected - point).manhattanLength()
            segment_length = math.sqrt(length_squared)
            progress = (travelled + fraction * segment_length) / total
            if distance < nearest[0]:
                nearest = (distance, progress)
            travelled += segment_length
        return nearest[1]

    def add_route_point(self, edge_item: GraphConnectionItem, position: QPointF) -> None:
        route = edge_item._route_points
        if len(route) < 2:
            return
        best_distance = float("inf")
        projected = QPointF(position)
        for first, second in zip(route, route[1:]):
            dx, dy = second.x() - first.x(), second.y() - first.y()
            length_squared = dx * dx + dy * dy
            if length_squared <= 0:
                continue
            fraction = max(0.0, min(1.0,
                ((position.x() - first.x()) * dx + (position.y() - first.y()) * dy) / length_squared
            ))
            candidate = QPointF(first.x() + fraction * dx, first.y() + fraction * dy)
            distance = (candidate - position).manhattanLength()
            if distance < best_distance:
                best_distance = distance
                projected = candidate
        if not self.route_point_is_clear(edge_item.edge, projected):
            return
        route_progress = self._route_progress(route, projected)
        points = self.graph.route_points(edge_item.edge)
        index = sum(self._route_progress(route, point) <= route_progress for point in points)
        points.insert(index, projected)
        self.graph.set_route_points(edge_item.edge, points)
        edge_item.setSelected(True)
        edge_item.update_path()

    def reset_route(self, edge_item: GraphConnectionItem) -> None:
        self.graph.set_route_points(edge_item.edge, [])
        edge_item.update_path()

    def toggle_group(self, group_id: str) -> None:
        group = self.collapsed_groups.pop(group_id, None)
        if group is not None:
            self.removeItem(group)
            members = self._group_members(group_id)
            for item in members:
                item.setVisible(True)
            for item in members:
                self.resolve_collision(item)
            self.graph.set_group_collapsed(group_id, False)
            self.status_message.emit(f"Expanded complex action {group.name}.")
        else:
            members = self._group_members(group_id)
            if not members:
                return
            self._collapse_group_items(group_id)
            self.graph.set_group_collapsed(group_id, True)
            self.status_message.emit(
                f"Collapsed complex action {self.collapsed_groups[group_id].name}."
            )
            self.resolve_group_collision(self.collapsed_groups[group_id])
        self._render_edges()
        self._apply_support_visibility()

    def _refresh_hidden_support_keys(self) -> None:
        try:
            from labprogen.complex.actions import SUPPORT_ACTIONS
        except ImportError:
            SUPPORT_ACTIONS = frozenset()
        self._hidden_support_keys = {
            key for key, node in self.graph.nodes.items() if node.action in SUPPORT_ACTIONS
        } if not self.support_actions_visible else set()

    def set_support_actions_visible(self, visible: bool) -> None:
        """Hide or restore support-action cards without changing their semantics."""
        self.support_actions_visible = bool(visible)
        view_state = self.graph.presentation_state.setdefault("view", {})
        view_state["support_actions_visible"] = self.support_actions_visible
        self._refresh_hidden_support_keys()
        self._render_edges()
        self._apply_support_visibility()

    def _apply_support_visibility(self) -> None:
        collapsed_keys = {
            key for group in self.collapsed_groups.values() for key in group.member_keys
        }
        for key, item in self.node_items.items():
            if key not in collapsed_keys:
                item.setVisible(key not in self._hidden_support_keys)
        for edge_item in self.edge_items:
            edge_item.setVisible(
                edge_item.edge.source_key not in self._hidden_support_keys
                and edge_item.edge.target_key not in self._hidden_support_keys
            )
        self.update_scene_bounds()

    def move_collapsed_group(self, group_id: str, delta: QPointF) -> None:
        self._moving_group = True
        try:
            for item in self._group_members(group_id):
                item.setPos(item.pos() + delta)
                self.graph.record_node_position(item.node.key, item.pos())
        finally:
            self._moving_group = False
        self._reroute_edges()

    def resolve_group_collision(self, group: GraphGroupItem) -> None:
        others: list[QGraphicsItem] = [
            *(
                item for item in self.node_items.values()
                if item.node.key not in group.member_keys and item.isVisible()
            ),
            *(item for key, item in self.collapsed_groups.items() if key != group.group_id),
        ]

        def overlaps() -> bool:
            rect = group.sceneBoundingRect().adjusted(-_COLLISION_GAP / 2, -_COLLISION_GAP / 2,
                                                       _COLLISION_GAP / 2, _COLLISION_GAP / 2)
            return any(rect.intersects(item.sceneBoundingRect()) for item in others)

        if not overlaps():
            return
        origin = QPointF(group.pos())
        step_x = self._scene_width(group) + _COLLISION_GAP
        step_y = group.height + _COLLISION_GAP
        for ring in range(1, 25):
            candidates = []
            for gx in range(-ring, ring + 1):
                for gy in range(-ring, ring + 1):
                    if max(abs(gx), abs(gy)) != ring:
                        continue
                    point = QPointF(origin.x() + gx * step_x, origin.y() + gy * step_y)
                    distance = (point.x() - origin.x()) ** 2 + (point.y() - origin.y()) ** 2
                    candidates.append((distance, point.x(), point.y(), point))
            for _, _, _, candidate in sorted(candidates, key=lambda row: row[:3]):
                group.setPos(candidate)
                if not overlaps():
                    return
            group.setPos(origin)

    @staticmethod
    def _scene_width(group: GraphGroupItem) -> float:
        return group.WIDTH

    def connect_nodes(
        self,
        source_key: str,
        target_key: str,
        output_name: str | None = None,
    ) -> GraphEdge:
        source_label = _action_display_name(self.graph.nodes[source_key].action)
        target_id = self.graph.nodes[target_key].semantic_id
        flow_index = self.graph.nodes[target_key].flow_index
        old_order = [self.graph.nodes[key].semantic_id
                     for key in self.graph.flows[flow_index].node_keys]
        edge = self.graph.connect_nodes(
            source_key,
            target_key,
            output_name,
            # Repeat.input is the feedback output itself. Reconnecting another
            # output directly to its input port replaces that reference in one
            # operation; other action inputs still require explicit removal.
            replace_existing=self.graph.nodes[target_key].action == "Repeat",
        )
        new_order = [self.graph.nodes[key].semantic_id
                     for key in self.graph.flows[flow_index].node_keys]
        if old_order != new_order:
            self.refresh_from_model()
        else:
            self._render_edges()
        target = next(node for node in self.graph.nodes.values() if node.semantic_id == target_id)
        if target.key in self.node_items:
            self.node_items[target.key].pending_connection = False
            self.status_message.emit(f"Connected {source_label} to {_action_display_name(target.action)}.")
        return edge

    def connect_ports(
        self,
        source_key: str,
        output_name: str | None,
        target_key: str,
    ) -> GraphEdge:
        # Both interaction styles share the same validated semantic operation.
        return self.connect_nodes(source_key, target_key, output_name)

    def connect_restart(self, repeat_key: str, target_key: str) -> GraphEdge:
        repeat_id = self.graph.nodes[repeat_key].semantic_id
        flow_index = self.graph.nodes[repeat_key].flow_index
        old_order = [self.graph.nodes[key].semantic_id
                     for key in self.graph.flows[flow_index].node_keys]
        edge = self.graph.connect_restart(repeat_key, target_key)
        new_order = [self.graph.nodes[key].semantic_id
                     for key in self.graph.flows[flow_index].node_keys]
        if old_order != new_order:
            self.refresh_from_model()
        else:
            self._render_edges()
        repeat = next(node for node in self.graph.nodes.values() if node.semantic_id == repeat_id)
        target = next(node for node in self.graph.nodes.values() if node.semantic_id == repeat.params.get("restart_at"))
        self.status_message.emit(f"Repeat restarts at {_action_display_name(target.action)}.")
        return edge

    def add_action_node(self, action: str, params: dict[str, Any], position: QPointF) -> GraphNodeItem:
        node = self.graph.add_action_node(action, params)
        item = GraphNodeItem(node, position)
        item.pending_connection = True
        self.node_items[node.key] = item
        self.addItem(item)
        self.resolve_collision(item)
        self.graph.record_node_position(node.key, item.pos())
        self._render_edges()
        self.status_message.emit(
            f"Drop the new {_action_display_name(node.action)} on its predecessor, "
            "or connect an output port to its input."
        )
        return item

    def complete_new_node_drop(self, new_item: GraphNodeItem, position: QPointF) -> bool:
        # The dragged node can overlap the predecessor's port while being
        # dropped. Ignore ports owned by the new node so its own output cannot
        # mask the selected named output on a Separate predecessor.
        port = self._port_at(position, exclude_member_key=new_item.node.key)
        target_item = None
        output_name = None
        if port is not None and port.output and port.relation == "input":
            candidate_key = self._port_member_key(port)
            candidate = self.node_items.get(candidate_key) if candidate_key else None
            if candidate is not None and candidate is not new_item:
                target_item = candidate
                output_name = port.output_name

        if target_item is None:
            candidates = [
                item for item in self.node_items.values()
                if item is not new_item and item.sceneBoundingRect().intersects(new_item.sceneBoundingRect())
            ]
            if candidates:
                target_item = min(
                    candidates,
                    key=lambda item: (item.sceneBoundingRect().center() - position).manhattanLength(),
                )
        if target_item is None:
            return False
        if target_item.node.has_named_outputs and output_name is None:
            message = (f"Cannot connect {_action_display_name(new_item.node.action)} to "
                       f"{_action_display_name(target_item.node.action)}: "
                       "choose one of the available named output ports.")
            self.status_message.emit(message)
            self.operation_rejected.emit(message)
            return False
        try:
            self.connect_nodes(target_item.node.key, new_item.node.key, output_name)
        except ValueError as exc:
            message = (f"Cannot connect {_action_display_name(new_item.node.action)} to "
                       f"{_action_display_name(target_item.node.action)}: {exc}")
            self.status_message.emit(message)
            self.operation_rejected.emit(message)
            return False
        new_item.pending_connection = False
        return True

    def disconnect_edge(self, edge_item: GraphConnectionItem) -> None:
        kind = edge_item.edge.kind
        if kind == "restart_at":
            repeat_key = edge_item.edge.source_key
            target = self.graph.nodes[repeat_key]
            self.graph.disconnect_restart(repeat_key)
        else:
            target_key = edge_item.edge.target_key
            target = self.graph.nodes[target_key]
            self.graph.disconnect_input(target_key)
        self._render_edges()
        relationship = "restart_at" if kind == "restart_at" else "input"
        self.status_message.emit(
            f"Removed the {relationship} connection for {_action_display_name(target.action)}."
        )

    def _port_at(
        self, position: QPointF, *, exclude_member_key: str | None = None
    ) -> GraphPortItem | None:
        for item in self._items_at(position):
            if (isinstance(item, GraphPortItem)
                    and self._port_member_key(item) != exclude_member_key):
                return item
        return None

    @staticmethod
    def _port_member_key(port: GraphPortItem | None) -> str | None:
        if port is None:
            return None
        member_key = getattr(port, "member_key", None)
        if isinstance(member_key, str):
            return member_key
        parent = port.parentItem()
        return parent.node.key if isinstance(parent, GraphNodeItem) else None

    def _items_at(self, position: QPointF) -> list[QGraphicsItem]:
        views = self.views()
        transform = views[0].viewportTransform() if views else QTransform()
        return self.items(
            position,
            Qt.ItemSelectionMode.IntersectsItemShape,
            Qt.SortOrder.DescendingOrder,
            transform,
        )

    def _update_connection_preview(self, end: QPointF) -> None:
        if self._connection_source is None:
            return
        _, _, relation = self._connection_source
        source_port = self._connection_source_port
        if source_port is not None:
            start = source_port.scenePos()
        else:
            return
        dx = max(48.0, abs(end.x() - start.x()) * 0.48)
        direction = 1.0 if end.x() >= start.x() else -1.0
        path = QPainterPath(start)
        path.cubicTo(
            QPointF(start.x() + direction * dx, start.y()),
            QPointF(end.x() - direction * dx, end.y()),
            end,
        )
        if self._connection_preview is None:
            self._connection_preview = QGraphicsPathItem()
            self._connection_preview.setZValue(-0.5)
            self.addItem(self._connection_preview)
        if self._connection_target_valid is True:
            color = _CONNECTION_VALID
        elif self._connection_target_valid is False:
            color = _CONNECTION_INVALID
        else:
            color = _ACCENT_REPEAT if relation == "restart_at" else _ACCENT_DEFAULT
        self._connection_preview.setPen(QPen(color, 2.6, Qt.PenStyle.DashLine))
        self._connection_preview.setPath(path)

    def _update_connection_target(self, position: QPointF) -> None:
        source = self._connection_source
        if source is None:
            return
        old_target = self._connection_target_item
        target: QGraphicsItem | None = None
        valid: bool | None = None
        source_key, output_name, relation = source
        port = self._port_at(position)
        if relation == "restart_at":
            node_item = self._node_at(position)
            if node_item is not None:
                target = node_item
                reason = self.graph.validate_restart_connection(source_key, node_item.node.key)
                valid = reason is None
        elif port is not None and not port.output and getattr(port, "edge_kind", "input") == "input":
            target = port
            target_key = self._port_member_key(port)
            target_node = self.graph.nodes.get(target_key or "")
            reason = self.graph.validate_connection(
                source_key,
                target_key or "",
                output_name,
                replace_existing=target_node is not None and target_node.action == "Repeat",
            )
            valid = reason is None
        else:
            node_item = self._node_at(position)
            if node_item is not None:
                target = node_item
                valid = False
        if old_target is not None and old_target is not target:
            old_target.update()
        self._connection_target_item = target
        self._connection_target_valid = valid
        if target is not None:
            target.update()

    def _finish_port_connection(self, target_port: GraphPortItem | None) -> None:
        source = self._connection_source
        try:
            if source is None:
                return
            source_key, output_name, relation = source
            target_key = self._port_member_key(target_port)
            if relation == "restart_at":
                if target_port is not None and target_port.edge_kind == "restart_at" and not target_port.output:
                    target_node = self.node_items.get(target_key) if target_key else None
                else:
                    target_node = self._node_at(self._connection_release_position)
                if target_node is not None:
                    self.connect_restart(source_key, target_node.node.key)
                return
            if (target_port is None or target_port.output
                    or getattr(target_port, "edge_kind", target_port.relation) != "input"):
                candidate = self._node_at(self._connection_release_position)
                if candidate is not None:
                    replace_existing = candidate.node.action == "Repeat"
                    reason = self.graph.validate_connection(
                        source_key, candidate.node.key, output_name,
                        replace_existing=replace_existing,
                    )
                    source_node = self.graph.nodes.get(source_key)
                    source_name = _action_display_name(source_node.action) if source_node else "action"
                    message = (f"Cannot connect {source_name} to "
                               f"{_action_display_name(candidate.node.action)}: "
                               f"{reason or 'drop the output on an input port.'}")
                    self.status_message.emit(message)
                    self.operation_rejected.emit(message)
                return
            if target_key is not None:
                self.connect_ports(source_key, output_name, target_key)
        except ValueError as exc:
            source_node = self.graph.nodes.get(source_key)
            target_node = self.graph.nodes.get(target_key) if target_key else None
            source_name = _action_display_name(source_node.action) if source_node else "action"
            target_name = _action_display_name(target_node.action) if target_node else "input"
            message = f"Cannot connect {source_name} to {target_name}: {exc}"
            self.status_message.emit(message)
            self.operation_rejected.emit(message)
        finally:
            if self._connection_preview is not None:
                self.removeItem(self._connection_preview)
                self._connection_preview = None
            if self._connection_target_item is not None:
                try:
                    self._connection_target_item.update()
                except RuntimeError:
                    pass
            self._connection_target_item = None
            self._connection_target_valid = None
            self._connection_source = None
            self._connection_source_port = None

    def _node_at(self, position: QPointF) -> GraphNodeItem | None:
        for item in self._items_at(position):
            if isinstance(item, GraphNodeItem):
                return item
            if isinstance(item, GraphPortItem):
                member_key = self._port_member_key(item)
                if member_key is not None:
                    return self.node_items.get(member_key)
        return None

    def mousePressEvent(self, event) -> None:
        port = self._port_at(event.scenePos())
        if event.button() == Qt.MouseButton.LeftButton and port is not None and port.output:
            member_key = self._port_member_key(port)
            relation = getattr(port, "edge_kind", port.relation)
            if member_key is not None and member_key in self.node_items:
                self._connection_source = (member_key, port.output_name, relation)
                self._connection_source_port = port
                self._update_connection_preview(event.scenePos())
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._connection_source is not None:
            self._update_connection_target(event.scenePos())
            self._update_connection_preview(event.scenePos())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._connection_source is not None:
            self._connection_release_position = event.scenePos()
            self._finish_port_connection(self._port_at(event.scenePos()))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            selected = next(
                (item for item in self.selectedItems() if isinstance(item, GraphConnectionItem)),
                None,
            )
            if selected is not None:
                self.disconnect_edge(selected)
                event.accept()
                return
        super().keyPressEvent(event)

    def update_edges_for(self, node: GraphNodeItem, previous: QPointF | None = None) -> None:
        self.graph.record_node_position(node.node.key, node.pos())
        if not self._moving_group:
            old_rect = node.boundingRect().translated(previous).adjusted(-22, -22, 22, 22) if previous is not None else QRectF()
            new_rect = node.sceneBoundingRect().adjusted(-22, -22, 22, 22)
            for edge in self.edge_items:
                if not edge.isVisible():
                    continue
                attached = edge.source_node is node or edge.target_node is node
                if attached or edge.sceneBoundingRect().intersects(old_rect) or edge.sceneBoundingRect().intersects(new_rect):
                    edge.update_path()
        self.update_scene_bounds()

    def _reroute_edges(self) -> None:
        # A moved card can be an obstacle for an edge that is not attached to
        # it, so all visible routes must be reconsidered after every move.
        for edge in self.edge_items:
            if edge.isVisible():
                edge.update_path()

    def update_scene_bounds(self) -> None:
        if self._node_drag_active:
            return
        bounds = self.itemsBoundingRect().adjusted(-80, -80, 100, 100)
        if bounds.isNull():
            return
        current = self.sceneRect()
        expanded = _stable_scene_rect(bounds)
        if expanded == current:
            return
        centers = [view.mapToScene(view.viewport().rect().center()) for view in self.views()]
        self.setSceneRect(expanded)
        for view, center in zip(self.views(), centers):
            view.centerOn(center)

    def resolve_collision(self, node: GraphNodeItem) -> None:
        """Move only the dragged node to the nearest free deterministic slot."""
        others = [item for item in self.node_items.values() if item is not node and item.isVisible()]
        if not any(self._overlaps_with_gap(node, other) for other in others):
            return
        origin = QPointF(node.pos())
        step_x = node.width + _COLLISION_GAP
        step_y = node.height + _COLLISION_GAP
        for ring in range(1, 25):
            ring_candidates = []
            for gx in range(-ring, ring + 1):
                for gy in range(-ring, ring + 1):
                    if max(abs(gx), abs(gy)) != ring:
                        continue
                    candidate = QPointF(origin.x() + gx * step_x, origin.y() + gy * step_y)
                    distance = (candidate.x() - origin.x()) ** 2 + (candidate.y() - origin.y()) ** 2
                    ring_candidates.append((distance, candidate.x(), candidate.y(), candidate))
            for _, _, _, candidate in sorted(ring_candidates, key=lambda entry: entry[:3]):
                node.setPos(candidate)
                if not any(self._overlaps_with_gap(node, other) for other in others):
                    return
            node.setPos(origin)
        # Keep the node visible if a pathological dense layout has no nearby
        # free point. A distant deterministic scan avoids moving other nodes.
        for ring in range(25, 100):
            for gx, gy in ((ring, 0), (-ring, 0), (0, ring), (0, -ring)):
                candidate = QPointF(origin.x() + gx * step_x, origin.y() + gy * step_y)
                node.setPos(candidate)
                if not any(self._overlaps_with_gap(node, other) for other in others):
                    return
        node.setPos(origin)

    def resolve_collisions(self, nodes: list[GraphNodeItem]) -> None:
        """Resolve group collisions without changing relative node positions."""
        moving = list(dict.fromkeys(item for item in nodes if item.isVisible()))
        if len(moving) < 2:
            if moving:
                self.resolve_collision(moving[0])
            return
        moving_ids = {item.node.key for item in moving}
        fixed = [
            item for item in self.node_items.values()
            if item.node.key not in moving_ids and item.isVisible()
        ]
        if not any(self._overlaps_with_gap(node, other) for node in moving for other in fixed):
            return

        origin = {item.node.key: QPointF(item.pos()) for item in moving}
        step_x = max(item.width for item in moving) + _COLLISION_GAP
        step_y = max(item.height for item in moving) + _COLLISION_GAP

        def apply_delta(delta: QPointF) -> None:
            for item in moving:
                item.setPos(origin[item.node.key] + delta)

        def is_free() -> bool:
            return not any(
                self._overlaps_with_gap(node, other)
                for node in moving
                for other in fixed
            )

        for ring in range(1, 25):
            candidates = []
            for gx in range(-ring, ring + 1):
                for gy in range(-ring, ring + 1):
                    if max(abs(gx), abs(gy)) != ring:
                        continue
                    delta = QPointF(gx * step_x, gy * step_y)
                    distance = delta.x() ** 2 + delta.y() ** 2
                    candidates.append((distance, delta.x(), delta.y(), delta))
            for _, _, _, delta in sorted(candidates, key=lambda value: value[:3]):
                apply_delta(delta)
                if is_free():
                    return
            apply_delta(QPointF())

        for ring in range(25, 100):
            for gx, gy in ((ring, 0), (-ring, 0), (0, ring), (0, -ring)):
                delta = QPointF(gx * step_x, gy * step_y)
                apply_delta(delta)
                if is_free():
                    return
        apply_delta(QPointF())

    @staticmethod
    def _overlaps_with_gap(left: GraphNodeItem, right: GraphNodeItem) -> bool:
        a = left.sceneBoundingRect().adjusted(-_COLLISION_GAP / 2, -_COLLISION_GAP / 2,
                                              _COLLISION_GAP / 2, _COLLISION_GAP / 2)
        b = right.sceneBoundingRect().adjusted(-_COLLISION_GAP / 2, -_COLLISION_GAP / 2,
                                               _COLLISION_GAP / 2, _COLLISION_GAP / 2)
        return a.intersects(b)


class WorkflowGraphView(QGraphicsView):
    resized = Signal()

    def __init__(self, graph: SemanticWorkflowGraph, parent=None):
        self.graph_scene = WorkflowGraphScene(graph)
        super().__init__(self.graph_scene, parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        # Scroll bars appearing when a card crosses the current scene bounds
        # shrink the viewport and move its apparent center. Keep the canvas
        # viewport fixed; middle-button panning is handled explicitly below.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet(
            "QGraphicsView { border: 2px solid #d0d4db; border-radius: 8px; background-color: #ffffff; }"
        )
        self.setBackgroundBrush(_CANVAS_BACKGROUND)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.BoundingRectViewportUpdate)

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:
        super().drawBackground(painter, rect)
        _paint_graph_grid(painter, rect, self.transform().m11())

    def contextMenuEvent(self, event) -> None:
        if self.itemAt(event.pos()) is not None:
            super().contextMenuEvent(event)
            return
        menu = QMenu(self)
        fit = menu.addAction("Fit workflow")
        if menu.exec(event.globalPos()) is fit:
            self.fit_graph()
        event.accept()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.resized.emit()

    def fit_graph(self) -> None:
        bounds = self.graph_scene.itemsBoundingRect().adjusted(-50, -50, 50, 50)
        self.graph_scene.setSceneRect(_stable_scene_rect(bounds))
        if self.graph_scene.node_items:
            self.fitInView(bounds, Qt.AspectRatioMode.KeepAspectRatio)

    def restore_view_state(self) -> bool:
        state = self.graph_scene.graph.presentation_state.get("view", {})
        if not isinstance(state, dict):
            return False
        try:
            scale = float(state["scale"])
            center = state["center"]
            if scale <= 0 or not isinstance(center, (list, tuple)) or len(center) != 2:
                return False
            self.setTransform(QTransform.fromScale(scale, scale))
            self.centerOn(float(center[0]), float(center[1]))
            return True
        except (KeyError, TypeError, ValueError):
            return False

    def save_view_state(self) -> None:
        center = self.mapToScene(self.viewport().rect().center())
        self.graph_scene.graph.presentation_state["view"] = {
            "scale": float(self.transform().m11()),
            "center": [float(center.x()), float(center.y())],
            "support_actions_visible": self.graph_scene.support_actions_visible,
        }

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.pixelDelta().y() or event.angleDelta().y()
            self.zoom_by(math.exp(delta * 0.00115))
            event.accept()
            return
        super().wheelEvent(event)

    def zoom_by(self, factor: float) -> None:
        current = self.transform().m11()
        target = min(5.0, max(0.12, current * factor))
        if target > 0:
            actual = target / current
            self.scale(actual, actual)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_position = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if getattr(self, "_pan_position", None) is not None:
            point = event.position().toPoint()
            delta = point - self._pan_position
            self._pan_position = point
            scale = max(self.transform().m11(), 0.01)
            center = self.mapToScene(self.viewport().rect().center())
            self.centerOn(center.x() - delta.x() / scale, center.y() - delta.y() / scale)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton and getattr(self, "_pan_position", None) is not None:
            self._pan_position = None
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class GraphChemicalListDialog(QDialog):
    """Manage action-owned chemical entities with the established entity editors."""

    def __init__(self, chemicals: list[dict[str, Any]], parent=None, *, existing_chemicals=None):
        super().__init__(parent)
        self.setWindowTitle("Action Chemical Entities")
        self.resize(560, 420)
        self.chemicals = copy.deepcopy(chemicals)
        self.existing_chemicals = copy.deepcopy(existing_chemicals or [])
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "Chemical entities are action data, not execution connections. "
            "Entity fields and preparation procedures use the existing editors."
        ))
        self.list_widget = QListWidget(self)
        layout.addWidget(self.list_widget, 1)
        buttons = QHBoxLayout()
        self.add_btn = QPushButton("Add chemical", self)
        self.add_existing_btn = QPushButton("Reuse existing…", self)
        self.edit_btn = QPushButton("Edit selected", self)
        self.remove_btn = QPushButton("Remove selected", self)
        self.add_btn.clicked.connect(self._add)
        self.add_existing_btn.clicked.connect(self._add_existing)
        self.edit_btn.clicked.connect(self._edit)
        self.remove_btn.clicked.connect(self._remove)
        buttons.addWidget(self.add_btn)
        buttons.addWidget(self.add_existing_btn)
        buttons.addWidget(self.edit_btn)
        buttons.addWidget(self.remove_btn)
        layout.addLayout(buttons)
        self.list_widget.currentRowChanged.connect(self._sync_buttons)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel, self)
        controls.accepted.connect(self.accept)
        controls.rejected.connect(self.reject)
        layout.addWidget(controls)
        self._refresh()

    def _refresh(self, current: int = 0) -> None:
        self.list_widget.clear()
        for record in self.chemicals:
            params = record.get("params") if isinstance(record.get("params"), dict) else {}
            label = params.get("name") or params.get("formula") or record.get("chemical", "Chemical")
            self.list_widget.addItem(f"{record.get('chemical', 'Chemical')} · {label}")
        if self.chemicals:
            self.list_widget.setCurrentRow(min(max(current, 0), len(self.chemicals) - 1))
        self._sync_buttons(self.list_widget.currentRow())

    def _pick(self, index: int | None) -> None:
        from labprogen.ui.editor import pick_embedded_chemical

        initial = None
        block_id = None
        if index is not None:
            record = self.chemicals[index]
            block_id = record.get("block_id")
            initial = {"chemical_type": record.get("chemical"), **copy.deepcopy(record.get("params") or {})}
        value = pick_embedded_chemical(self, initial, include_concentration=True)
        if value is None:
            return
        chemical_type = value.pop("chemical_type")
        record = {
            "chemical": chemical_type,
            "params": {key: item for key, item in value.items() if key not in {"type", "chemical_type"}},
        }
        if block_id is not None:
            record["block_id"] = block_id
        if index is None:
            self.chemicals.append(record)
            index = len(self.chemicals) - 1
        else:
            self.chemicals[index] = record
        self._refresh(index)

    def _add(self) -> None:
        self._pick(None)

    def _add_existing(self) -> None:
        used_ids = {item.get("block_id") for item in self.chemicals if item.get("block_id") is not None}
        available = [item for item in self.existing_chemicals
                     if item.get("record", {}).get("block_id") not in used_ids]
        if not available:
            return
        labels = [str(item.get("label") or "Chemical entity") for item in available]
        selected, accepted = QInputDialog.getItem(
            self, "Reuse Chemical Entity", "Select an existing protocol chemical:", labels, 0, False
        )
        if not accepted:
            return
        self.chemicals.append(copy.deepcopy(available[labels.index(selected)]["record"]))
        self._refresh(len(self.chemicals) - 1)

    def _edit(self) -> None:
        index = self.list_widget.currentRow()
        if index >= 0:
            self._pick(index)

    def _remove(self) -> None:
        index = self.list_widget.currentRow()
        if index >= 0:
            self.chemicals.pop(index)
            self._refresh(max(0, index - 1))

    def _sync_buttons(self, index: int) -> None:
        valid = index >= 0
        self.edit_btn.setEnabled(valid)
        self.remove_btn.setEnabled(valid)
        used_ids = {item.get("block_id") for item in self.chemicals if item.get("block_id") is not None}
        self.add_existing_btn.setEnabled(any(
            item.get("record", {}).get("block_id") not in used_ids
            for item in self.existing_chemicals
        ))


class GraphGroupMembershipDialog(QDialog):
    """Choose a contiguous set of action nodes for one complex-action group."""

    def __init__(self, graph: SemanticWorkflowGraph, group_id: str, parent=None):
        super().__init__(parent)
        self.graph = graph
        self.group_id = group_id
        self.setWindowTitle("Complex Action Membership")
        self.resize(480, 520)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "Select contiguous actions from this procedure. Editing membership changes only group metadata; "
            "workflow connections are preserved."
        ))
        group_nodes = graph.nodes_in_group(group_id)
        self.flow_index = group_nodes[0].flow_index if group_nodes else -1
        self.list_widget = QListWidget(self)
        current = {node.key for node in group_nodes}
        for key in graph.flows[self.flow_index].node_keys if self.flow_index >= 0 else []:
            node = graph.nodes[key]
            item = QListWidgetItem(
                f"Action {node.step_index + 1}: {_action_display_name(node.action)}",
                self.list_widget,
            )
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if key in current else Qt.CheckState.Unchecked)
        layout.addWidget(self.list_widget, 1)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel, self)
        controls.accepted.connect(self.accept)
        controls.rejected.connect(self.reject)
        layout.addWidget(controls)

    def selected_node_keys(self) -> list[str]:
        return [self.list_widget.item(index).data(Qt.ItemDataRole.UserRole)
                for index in range(self.list_widget.count())
                if self.list_widget.item(index).checkState() == Qt.CheckState.Checked]


class _TransientStatusLabel(QLabel):
    """Short-lived, themed status toast; it never reserves a permanent banner."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWordWrap(True)
        self.setStyleSheet(
            "QLabel { background: #eef2ff; color: #27345a; border: 1px solid #c7d2fe; "
            "border-radius: 6px; padding: 8px 12px; }"
        )
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)
        self.hide()

    def setText(self, text: str) -> None:
        super().setText(text)
        if text:
            self.show()
            self._hide_timer.start(5000)
        else:
            self.hide()


class WorkflowGraphDialog(QDialog):
    """Full graph editor surface, usable as a standalone window or embedded widget."""

    def __init__(self, protocol_data: dict[str, Any], parent=None, *, embedded: bool = False):
        super().__init__(parent)
        self.embedded = bool(embedded)
        if self.embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.setWindowTitle("Workflow Graph")
        self.resize(1100, 760)
        self.graph = SemanticWorkflowGraph(protocol_data)
        self.primary_editor = None
        layout = QVBoxLayout(self)
        self.root_layout = layout
        self.status_label = _TransientStatusLabel(self)
        layout.addWidget(self.status_label)

        connection_controls = QHBoxLayout()
        self.output_selector = QComboBox(self)
        self.output_selector.setEnabled(False)
        self.output_selector.hide()
        self.add_action_btn = QPushButton("Add Action" if self.embedded else "Add action…", self)
        self.add_action_btn.clicked.connect(self._add_action_from_dialog)
        self.connect_selected_btn = QPushButton("Connect selected actions", self)
        self.connect_selected_btn.setEnabled(False)
        self.connect_selected_btn.clicked.connect(self._connect_selected_nodes)
        self.set_restart_btn = QPushButton("Set Repeat restart target", self)
        self.set_restart_btn.setEnabled(False)
        self.set_restart_btn.clicked.connect(self._set_selected_restart_target)
        self.edit_action_btn = QPushButton("Edit action…", self)
        self.edit_action_btn.setEnabled(False)
        self.edit_action_btn.clicked.connect(self._edit_selected_action)
        self.chemicals_btn = QPushButton("Chemical entities…", self)
        self.chemicals_btn.setEnabled(False)
        self.chemicals_btn.clicked.connect(self._edit_selected_chemicals)
        self.delete_actions_btn = QPushButton("Delete action", self)
        self.delete_actions_btn.setEnabled(False)
        self.delete_actions_btn.clicked.connect(self._delete_selected_actions)
        connection_controls.addWidget(self.add_action_btn)
        connection_controls.addWidget(self.chemicals_btn)
        connection_controls.addStretch(1)
        if self.embedded:
            self.chemicals_btn.hide()
        layout.addLayout(connection_controls)

        group_controls = QHBoxLayout()
        self.group_actions_btn = QPushButton("Group selected actions…", self)
        self.group_actions_btn.clicked.connect(self._group_selected_actions)
        self.edit_group_btn = QPushButton("Edit group membership…", self)
        self.edit_group_btn.setEnabled(False)
        self.edit_group_btn.clicked.connect(self._edit_selected_group)
        self.ungroup_btn = QPushButton("Ungroup selected", self)
        self.ungroup_btn.setEnabled(False)
        self.ungroup_btn.clicked.connect(self._ungroup_selected)
        self.zoom_out_btn = QPushButton("−", self)
        self.zoom_out_btn.setToolTip("Zoom out (Ctrl+mouse wheel also zooms)")
        self.zoom_out_btn.clicked.connect(lambda: self.graph_view.zoom_by(1 / 1.15))
        self.zoom_in_btn = QPushButton("+", self)
        self.zoom_in_btn.setToolTip("Zoom in (Ctrl+mouse wheel also zooms)")
        self.zoom_in_btn.clicked.connect(lambda: self.graph_view.zoom_by(1.15))
        self.fit_btn = QPushButton("Fit workflow", self)
        self.fit_btn.clicked.connect(lambda: self.graph_view.fit_graph())
        # Keep these command objects as compatibility hooks for existing
        # integrations, but expose their operations through node/edge menus.
        for button in (
            self.edit_action_btn, self.connect_selected_btn, self.set_restart_btn,
            self.delete_actions_btn, self.group_actions_btn, self.edit_group_btn,
            self.ungroup_btn, self.zoom_out_btn, self.zoom_in_btn, self.fit_btn,
        ):
            button.hide()

        self.canvas_frame = QFrame(self)
        self.canvas_frame.setObjectName("workflowCanvasFrame")
        self.canvas_frame.setStyleSheet(
            "QFrame#workflowCanvasFrame { background: #ffffff; border: 1px solid #d0d4db; "
            "border-radius: 8px; }"
        )
        self.canvas_layout = QVBoxLayout(self.canvas_frame)
        self.canvas_layout.setContentsMargins(8, 8, 8, 8)
        self.canvas_layout.setSpacing(6)
        self.canvas_toolbar = QWidget(self.canvas_frame)
        self.canvas_toolbar_layout = QHBoxLayout(self.canvas_toolbar)
        self.canvas_toolbar_layout.setContentsMargins(2, 2, 2, 2)
        self.canvas_toolbar_layout.setSpacing(8)
        self.canvas_toolbar_layout.addStretch(1)
        self.canvas_layout.addWidget(self.canvas_toolbar)

        self.graph_view = WorkflowGraphView(self.graph, self.canvas_frame)
        self.graph_view.setStyleSheet("QGraphicsView { border: 0; border-radius: 0; }")
        self.graph_view.graph_scene.status_message.connect(self.status_label.setText)
        self.graph_view.graph_scene.operation_rejected.connect(self._show_operation_error)
        self.graph_view.graph_scene.selectionChanged.connect(self._update_selection_controls)
        self.graph_view.graph_scene.edit_node_requested.connect(self._edit_node_parameters)
        self.graph_view.graph_scene.edit_chemicals_requested.connect(self._edit_node_chemicals)
        self.graph_view.graph_scene.delete_node_requested.connect(self._delete_node)
        self.graph_view.graph_scene.group_nodes_requested.connect(self._group_selected_actions)
        self.graph_view.graph_scene.edit_group_requested.connect(self._edit_group_by_id)
        self.graph_view.graph_scene.ungroup_requested.connect(self._ungroup_group_by_id)
        self.graph_view.graph_scene.restart_target_requested.connect(self._set_node_restart_target)
        self.canvas_layout.addWidget(self.graph_view, 1)
        self.canvas_footer = QWidget(self.canvas_frame)
        self.canvas_footer_layout = QHBoxLayout(self.canvas_footer)
        self.canvas_footer_layout.setContentsMargins(2, 0, 2, 0)
        self.canvas_footer_layout.addStretch(1)
        self.canvas_layout.addWidget(self.canvas_footer)
        layout.addWidget(self.canvas_frame, 1)
        self._fit_graph_on_show = not self.graph_view.restore_view_state()

    def attach_primary_editor(self, editor) -> None:
        """Reuse the original editor toolbar and floating controls in graph mode."""
        self.primary_editor = editor
        self.add_action_btn.hide()
        self.chemicals_btn.hide()

        def refresh_original_controls(_message: str) -> None:
            editor.refresh_procedure_guide()
            editor._sync_graph_complex_toggle()

        self.graph_view.graph_scene.status_message.connect(refresh_original_controls)
        self.graph_view.resized.connect(editor.update_overlay_widget_positions)

    def set_support_actions_visible(self, visible: bool) -> None:
        self.graph_view.graph_scene.set_support_actions_visible(visible)

    def set_complex_actions_collapsed(self, collapsed: bool) -> None:
        scene = self.graph_view.graph_scene
        groups = {
            str(node.original_step.get("complex_group_id"))
            for node in self.graph.nodes.values()
            if node.original_step.get("complex_group_id")
        }
        for group_id in sorted(groups):
            if self.graph.is_group_collapsed(group_id) != bool(collapsed):
                scene.toggle_group(group_id)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.primary_editor is not None:
            self.primary_editor.update_overlay_widget_positions()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._fit_graph_on_show:
            self._fit_graph_on_show = False
            QTimer.singleShot(0, self.graph_view.fit_graph)

    def _selected_action_items(self) -> list[GraphNodeItem]:
        try:
            return [
                item for item in self.graph_view.graph_scene.selectedItems()
                if isinstance(item, GraphNodeItem)
            ]
        except RuntimeError:
            # Qt can emit selectionChanged while destroying the scene during
            # dialog teardown; its C++ object is already gone at that point.
            return []

    def _selected_group_items(self) -> list[GraphGroupItem]:
        try:
            return [item for item in self.graph_view.graph_scene.selectedItems()
                    if isinstance(item, GraphGroupItem)]
        except RuntimeError:
            return []

    def set_protocol_data(self, protocol_data: dict[str, Any]) -> None:
        """Replace the active semantic source and redraw its graph projection."""
        self.graph_view.save_view_state()
        graph = SemanticWorkflowGraph(protocol_data)
        old_view_state = self.graph.presentation_state.get("view", {})
        if not graph.presentation_state.get("view") and isinstance(old_view_state, dict):
            graph.presentation_state["view"] = copy.deepcopy(old_view_state)
        self.graph = graph
        self.graph_view.graph_scene.graph = graph
        self.graph_view.graph_scene.refresh_from_model()
        self.status_label.setText(self._status_text())
        if not self.graph_view.restore_view_state():
            self.graph_view.fit_graph()
        self._update_selection_controls()
        if self.primary_editor is not None:
            self.primary_editor.refresh_procedure_guide()
            self.primary_editor._sync_graph_complex_toggle()

    def _status_text(self) -> str:
        return ""

    def _show_operation_error(self, message: str, title: str = "Could not complete operation") -> None:
        previous = getattr(self, "_active_error_popup", None)
        if previous is not None:
            previous.close()
        popup = QMessageBox(QMessageBox.Icon.Warning, title, message,
                            QMessageBox.StandardButton.Ok, self)
        popup.setStyleSheet(
            "QMessageBox { background: #f5f7fa; color: #253247; }"
            "QMessageBox QLabel { color: #253247; min-width: 300px; }"
            "QMessageBox QPushButton { background: #6b4cff; color: white; border: 0; "
            "border-radius: 5px; padding: 7px 16px; min-width: 72px; }"
            "QMessageBox QPushButton:hover { background: #5a3fe8; }"
        )
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._active_error_popup = popup
        popup.finished.connect(lambda _result: setattr(self, "_active_error_popup", None))
        popup.open()

    def _refresh_graph(self, message: str | None = None) -> None:
        self.graph_view.graph_scene.refresh_from_model()
        self._update_selection_controls()
        if message:
            self.status_label.setText(message)
        else:
            self.status_label.setText(self._status_text())
        if self.primary_editor is not None:
            self.primary_editor.refresh_procedure_guide()
            self.primary_editor._sync_graph_complex_toggle()

    def _edit_selected_action(self) -> None:
        selected = self._selected_action_items()
        if len(selected) == 1:
            self._edit_node_parameters(selected[0].node.key)

    def _edit_node_parameters(self, key: str) -> None:
        node = self.graph.nodes.get(key)
        if node is None:
            return
        from labprogen.linkml.adapter import (
            STEP_SLOT_TO_PARAM,
            get_linkml_step_class,
            get_linkml_slot,
            normalize_action_to_linkml,
        )
        from labprogen.ui.schema_fields import SchemaRecordDialog

        linkml_class = get_linkml_step_class(node.action)
        if not linkml_class:
            self._show_operation_error(f"Action {_action_display_name(node.action)} has no editable LinkML class.")
            return
        initial = {"type": linkml_class, **normalize_action_to_linkml(node.action, node.params)}
        initial["id"] = node.semantic_id
        initial["input"] = node.params.get("input") or ""
        if node.action == "Repeat":
            initial["restart_at"] = node.params.get("restart_at") or ""
        dialog = SchemaRecordDialog(
            linkml_class,
            initial,
            self,
            hidden_slots={"id", "input", "restart_at"},
            relationship_summaries={
                "input": node.input_summary,
                **({"restart_at": node.restart_summary} if node.action == "Repeat" else {}),
            },
            deferred_required_slots={"input"} if node.action == "Repeat" else set(),
        )
        dialog.setWindowTitle(f"Edit {_action_display_name(node.action)}")
        locked_slots = set()
        group_id = node.original_step.get("complex_group_id")
        if group_id:
            metadata = self.graph.protocol.get("complex_action_groups") or {}
            record = next((item for item in metadata.get("groups", [])
                           if item.get("group_id") == group_id), None) if isinstance(metadata, dict) else None
            step_index = node.original_step.get("complex_step_index")
            if record is not None:
                for binding in record.get("parameters", []) or []:
                    if (isinstance(binding, dict)
                            and binding.get("step_index") == step_index
                            and binding.get("action") == node.action
                            and not binding.get("editable", True)):
                        locked_slots.add(get_linkml_slot(str(binding.get("param_key", "")), node.action))
        for slot in locked_slots:
            widget = dialog.trackers.get(slot)
            if widget is None:
                continue
            set_read_only = getattr(widget, "set_read_only", None)
            if callable(set_read_only):
                set_read_only(True)
            elif callable(getattr(widget, "setReadOnly", None)):
                widget.setReadOnly(True)
            else:
                widget.setEnabled(False)
            widget.setToolTip("Edit this relationship by connecting graph ports.")
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.value:
            dialog.deleteLater()
            return
        values = {
            STEP_SLOT_TO_PARAM.get(slot, slot): value
            for slot, value in dialog.value.items()
            if slot not in {"type", "id", "input", "restart_at"}
        }
        dialog.deleteLater()
        try:
            self.graph.update_action_params(key, values)
        except ValueError as exc:
            self._show_operation_error(f"Could not update {_action_display_name(node.action)}: {exc}")
            return
        self._refresh_graph(f"Updated {_action_display_name(node.action)}.")

    def _edit_selected_chemicals(self) -> None:
        selected = self._selected_action_items()
        if len(selected) != 1:
            return
        self._edit_node_chemicals(selected[0].node.key)

    def _edit_node_chemicals(self, key: str) -> None:
        node = self.graph.nodes.get(key)
        if node is None:
            return
        from labprogen.core.capabilities import can_attach_chemical_blocks

        if not can_attach_chemical_blocks(node.action):
            self._show_operation_error(f"{_action_display_name(node.action)} has no attached chemical field in the current schema.")
            return
        existing_chemicals = []
        for action_node in self.graph.nodes.values():
            if action_node.key == node.key:
                continue
            for chemical in self.graph.attached_chemicals(action_node.key):
                params = chemical.get("params") if isinstance(chemical.get("params"), dict) else {}
                label = params.get("name") or params.get("formula") or chemical.get("chemical", "Chemical")
                existing_chemicals.append({
                    "label": f"{chemical.get('chemical', 'Chemical')} · {label} "
                             f"(Action {action_node.step_index + 1}: {_action_display_name(action_node.action)})",
                    "record": chemical,
                })
        dialog = GraphChemicalListDialog(
            self.graph.attached_chemicals(node.key), self, existing_chemicals=existing_chemicals
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.graph.set_attached_chemicals(node.key, dialog.chemicals)
        except ValueError as exc:
            self._show_operation_error(
                f"Could not update chemical entities for {_action_display_name(node.action)}: {exc}"
            )
            return
        self._refresh_graph(
            f"Updated chemical entities for Action {node.step_index + 1} "
            f"({_action_display_name(node.action)})."
        )

    def _delete_selected_actions(self) -> None:
        selected = self._selected_action_items()
        if not selected:
            return
        names = ", ".join(
            f"Action {item.node.step_index + 1} ({_action_display_name(item.node.action)})"
            for item in selected
        )
        answer = QMessageBox.question(
            self,
            "Delete actions",
            f"Delete {names}? Any action inputs or Repeat restart targets that refer to these actions will be disconnected.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        for item in sorted(selected, key=lambda value: (value.node.flow_index, value.node.step_index), reverse=True):
            if item.node.key in self.graph.nodes:
                self.graph.remove_action_node(item.node.key)
        self._refresh_graph("Deleted selected actions. Dependent connections were left disconnected for review.")

    def _delete_node(self, key: str) -> None:
        scene = self.graph_view.graph_scene
        item = scene.node_items.get(key)
        if item is None:
            return
        scene.clearSelection()
        item.setSelected(True)
        self._delete_selected_actions()

    def _selected_group_id(self) -> str | None:
        groups = self._selected_group_items()
        if len(groups) == 1:
            return groups[0].group_id
        selected_nodes = self._selected_action_items()
        group_ids = {item.node.original_step.get("complex_group_id") for item in selected_nodes
                     if item.node.original_step.get("complex_group_id")}
        return str(next(iter(group_ids))) if len(group_ids) == 1 else None

    def _group_selected_actions(self, *, requested_name: str | None = None) -> None:
        selected = self._selected_action_items()
        keys = [item.node.key for item in selected]
        if requested_name is None:
            name, accepted = QInputDialog.getText(self, "Create complex action group", "Group name:")
            if not accepted:
                return
        else:
            name = requested_name
        try:
            group_id = self.graph.group_actions(keys, name)
        except ValueError as exc:
            self._show_operation_error(str(exc))
            return
        self._refresh_graph(f"Created complex action group {name.strip()!r}.")

    def _edit_selected_group(self, group_id: str | None = None) -> None:
        group_id = group_id or self._selected_group_id()
        if group_id is None:
            return
        group_name = next(
            (node.original_step.get("complex_action_name") for node in self.graph.nodes_in_group(group_id)
             if node.original_step.get("complex_action_name")),
            "Complex action",
        )
        dialog = GraphGroupMembershipDialog(self.graph, group_id, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.graph.update_group_membership(group_id, dialog.selected_node_keys())
        except ValueError as exc:
            self._show_operation_error(str(exc))
            return
        self._refresh_graph(f"Updated membership for complex action {group_name}.")

    def _edit_group_by_id(self, group_id: str) -> None:
        self._edit_selected_group(group_id)

    def _ungroup_selected(self, group_id: str | None = None) -> None:
        group_ids: set[str] = set()
        if group_id:
            group_ids.add(group_id)
        group_ids.update(item.group_id for item in self._selected_group_items())
        group_ids.update(str(item.node.original_step.get("complex_group_id"))
                         for item in self._selected_action_items()
                         if item.node.original_step.get("complex_group_id"))
        for group_id in group_ids:
            try:
                self.graph.update_group_membership(group_id, [])
            except ValueError as exc:
                self._show_operation_error(str(exc))
                return
        if group_ids:
            self._refresh_graph("Ungrouped selected actions; their workflow relationships remain unchanged.")

    def _ungroup_group_by_id(self, group_id: str) -> None:
        self._ungroup_selected(group_id)

    def _set_node_restart_target(self, repeat_key: str) -> None:
        repeat = self.graph.nodes.get(repeat_key)
        if repeat is None or repeat.action != "Repeat":
            return
        candidates = [
            node for node in self.graph.nodes.values()
            if node.flow_index == repeat.flow_index
            and self.graph.validate_restart_connection(repeat_key, node.key) is None
        ]
        if not candidates:
            self._show_operation_error("No valid action can be selected as the Repeat restart target.")
            return
        labels = [f"Action {node.step_index + 1}: {_action_display_name(node.action)}" for node in candidates]
        current = repeat.params.get("restart_at")
        initial = next((index for index, node in enumerate(candidates)
                        if node.semantic_id == current), 0)
        selected, accepted = QInputDialog.getItem(
            self, "Repeat restart target", "Restart at:", labels, initial, False
        )
        if not accepted:
            return
        target = candidates[labels.index(selected)]
        try:
            self.graph_view.graph_scene.connect_restart(repeat_key, target.key)
        except ValueError as exc:
            self._show_operation_error(
                f"Could not set the restart target for {_action_display_name(repeat.action)}: {exc}"
            )

    def _select_repeat_restart_target(self) -> str | None:
        """Ask only where the new Repeat loop should restart.

        Its feedback input is configured by connecting an action output to the
        Repeat input port after the node is added. Keeping that relation out of
        this dialog prevents the same semantic edge being configured twice.
        """
        record_index = self.graph._main_procedure_record_index()
        if record_index < 0 or record_index >= len(self.graph.flows):
            self._show_operation_error("Add another action to this procedure before creating Repeat.")
            return None
        nodes = [self.graph.nodes[key] for key in self.graph.flows[record_index].node_keys]
        if not nodes:
            self._show_operation_error("Add an action before creating Repeat.")
            return None
        id_counts: dict[str, int] = defaultdict(int)
        for node in nodes:
            id_counts[node.semantic_id] += 1
        targets = [node for node in nodes
                   if id_counts[node.semantic_id] == 1 and re.fullmatch(r"[^.\s]+", node.semantic_id)]
        if not targets:
            self._show_operation_error("Repeat needs an action with a unique, valid reference.")
            return None
        restart_labels = [f"Action {node.step_index + 1}: {_action_display_name(node.action)}" for node in targets]
        restart_label, accepted = QInputDialog.getItem(
            self,
            "Choose Repeat restart target",
            "Restart the loop at:",
            restart_labels,
            0,
            False,
        )
        if not accepted:
            return None
        restart_node = targets[restart_labels.index(restart_label)]
        return restart_node.semantic_id

    def _resolve_input_reference(self, reference: str) -> tuple[str, str | None] | None:
        record_index = self.graph._main_procedure_record_index()
        match = _ACTION_REF.fullmatch(reference) if isinstance(reference, str) else None
        if match is None:
            return None
        candidates = [node for node in self.graph.nodes.values()
                      if node.flow_index == record_index and node.semantic_id == match.group("id")]
        if len(candidates) != 1:
            return None
        return candidates[0].key, match.group("output")

    def _readable_reference(self, reference: str | None) -> str:
        if not reference:
            return "No input connected"
        resolved = self._resolve_input_reference(reference)
        if resolved is None:
            return "Unresolved connection"
        source = self.graph.nodes[resolved[0]]
        return f"{source.action} · {resolved[1]} output" if resolved[1] else f"{source.action} action"

    def _add_action_from_dialog(self) -> None:
        from labprogen.complex.actions import get_complex_action_registry
        from labprogen.core.model import default_params
        from labprogen.linkml.adapter import STEP_SLOT_TO_PARAM, get_linkml_step_class, normalize_action_to_linkml
        from labprogen.ui.editor import ActionSelectionDialog, NEW_COMPLEX_ACTION
        from labprogen.ui.schema_fields import SchemaRecordDialog

        registry = get_complex_action_registry()
        chooser = ActionSelectionDialog(self, complex_action_names=registry.list_names())
        if chooser.exec() != QDialog.DialogCode.Accepted or not chooser.selected_action:
            return
        action = chooser.selected_action
        record_index = self.graph._main_procedure_record_index()
        if action == NEW_COMPLEX_ACTION:
            from labprogen.complex.actions import build_instance_parameters
            from labprogen.complex.ui import start_new_complex_action_wizard

            definition = start_new_complex_action_wizard(self)
            if definition is None:
                return
            # The builder's finalization dialog already configured the newly
            # created definition. Seed its first graph instance from those
            # saved values; the instance-use dialog remains available when the
            # user later inserts an existing complex action.
            parameters = build_instance_parameters(definition)
            try:
                self.graph.add_complex_action_group(definition, parameters)
            except (ValueError, KeyError, TypeError) as exc:
                self._show_operation_error(f"Could not create complex action {definition.name!r}: {exc}")
                return
            self._refresh_graph(f"Created and added complex action {definition.name!r}.")
            return
        definition = registry.get(action)
        if definition is not None:
            from labprogen.complex.ui import prompt_complex_action_use

            parameters = prompt_complex_action_use(definition, parent=self)
            if parameters is None:
                return
            try:
                self.graph.add_complex_action_group(definition, parameters)
            except (ValueError, KeyError, TypeError) as exc:
                self._show_operation_error(f"Could not add complex action {definition.name!r}: {exc}")
                return
            self._refresh_graph(f"Added complex action {definition.name!r}.")
            return

        linkml_class = get_linkml_step_class(action)
        if not linkml_class:
            self._show_operation_error(f"Action {action!r} is not defined by the current LinkML model.")
            return
        repeat_restart_id = None
        if action == "Repeat":
            repeat_restart_id = self._select_repeat_restart_target()
            if repeat_restart_id is None:
                return
        generated_id = self.graph.next_action_id()
        initial = {"type": linkml_class, **normalize_action_to_linkml(action, default_params(action))}
        initial["id"] = generated_id
        if action == "Repeat":
            initial["input"] = ""
            initial["restart_at"] = repeat_restart_id
        elif "input" in initial:
            initial["input"] = ""
        relationship_summaries = {
            "input": "No input connected"
        }
        if action == "Repeat" and repeat_restart_id:
            restart_target = next(
                (node for node in self.graph.nodes.values()
                 if node.flow_index == record_index and node.semantic_id == repeat_restart_id),
                None,
            )
            relationship_summaries["restart_at"] = (
                f"{_action_display_name(restart_target.action)} action"
                if restart_target else "Unresolved restart target"
            )
        details = SchemaRecordDialog(
            linkml_class,
            initial,
            self,
            hidden_slots={"id", "input", "restart_at"},
            relationship_summaries=relationship_summaries,
            deferred_required_slots={"input"} if action == "Repeat" else set(),
        )
        details.setWindowTitle(f"Add {_action_display_name(action)}")
        if details.exec() != QDialog.DialogCode.Accepted or not details.value:
            details.deleteLater()
            return
        params = {
            STEP_SLOT_TO_PARAM.get(slot, slot): value
            for slot, value in details.value.items()
            if slot not in {"type", "id", "input", "restart_at"}
        }
        details.deleteLater()
        position = self.graph_view.mapToScene(self.graph_view.viewport().rect().center())
        try:
            item = self.graph_view.graph_scene.add_action_node(action, params, position)
        except ValueError as exc:
            self._show_operation_error(f"Could not add {_action_display_name(action)}: {exc}")
            return
        if action == "Repeat":
            new_action_id = item.node.semantic_id
            restart_target = next((node for node in self.graph.nodes.values()
                                   if node.flow_index == record_index
                                   and node.semantic_id == repeat_restart_id), None)
            try:
                if restart_target is None:
                    raise ValueError("The selected Repeat restart target no longer resolves to an action.")
                current_repeat = next(node for node in self.graph.nodes.values()
                                      if node.semantic_id == new_action_id)
                self.graph_view.graph_scene.connect_restart(current_repeat.key, restart_target.key)
                item = self.graph_view.graph_scene.node_items[current_repeat.key]
                self.graph_view.graph_scene.status_message.emit(
                    "Connect an action output to the Repeat input to configure its feedback; "
                    "Restart At remains set independently."
                )
            except ValueError as exc:
                current_repeat = next((node for node in self.graph.nodes.values()
                                       if node.semantic_id == new_action_id), None)
                if current_repeat is not None:
                    self.graph.remove_action_node(current_repeat.key)
                self._refresh_graph()
                self._show_operation_error(f"Could not create Repeat: {exc}")
                return
        item.setSelected(True)
        self._update_selection_controls()
        if self.primary_editor is not None:
            self.primary_editor.refresh_procedure_guide()

    def _update_selection_controls(self) -> None:
        selected = self._selected_action_items()
        groups = self._selected_group_items()
        can_connect = len(selected) == 2 and selected[0].node.flow_index == selected[1].node.flow_index
        can_set_restart = False
        if len(selected) == 2:
            repeat = next((item for item in selected if item.node.action == "Repeat"), None)
            target = next((item for item in selected if item is not repeat), None)
            if repeat is not None and target is not None:
                can_set_restart = self.graph.validate_restart_connection(
                    repeat.node.key, target.node.key
                ) is None
        self.output_selector.clear()
        if can_connect:
            source, _ = sorted(selected, key=lambda item: item.node.step_index)
            if source.node.has_named_outputs:
                for name in source.node.outputs:
                    self.output_selector.addItem(name, name)
                self.output_selector.setEnabled(bool(source.node.outputs))
                can_connect = bool(source.node.outputs)
            else:
                self.output_selector.addItem("Default output", None)
                self.output_selector.setEnabled(False)
        else:
            self.output_selector.setEnabled(False)
        self.connect_selected_btn.setEnabled(can_connect)
        self.set_restart_btn.setEnabled(can_set_restart)
        self.edit_action_btn.setEnabled(len(selected) == 1)
        self.delete_actions_btn.setEnabled(bool(selected))
        can_edit_chemicals = False
        if len(selected) == 1:
            from labprogen.core.capabilities import can_attach_chemical_blocks

            can_edit_chemicals = can_attach_chemical_blocks(selected[0].node.action)
        self.chemicals_btn.setEnabled(can_edit_chemicals)
        group_id = self._selected_group_id()
        self.edit_group_btn.setEnabled(group_id is not None)
        has_membership = bool(groups) or any(
            item.node.original_step.get("complex_group_id") for item in selected
        )
        self.ungroup_btn.setEnabled(has_membership)
        self.group_actions_btn.setEnabled(
            len(selected) >= 2
            and len({item.node.flow_index for item in selected}) == 1
            and not any(item.node.original_step.get("complex_group_id") for item in selected)
        )

    def _connect_selected_nodes(self) -> None:
        selected = self._selected_action_items()
        if len(selected) != 2:
            return
        source, target = sorted(selected, key=lambda item: item.node.step_index)
        output_name = self.output_selector.currentData()
        try:
            self.graph_view.graph_scene.connect_nodes(source.node.key, target.node.key, output_name)
        except ValueError as exc:
            self._show_operation_error(
                f"Could not connect {_action_display_name(source.node.action)} "
                f"to {_action_display_name(target.node.action)}: {exc}"
            )

    def _set_selected_restart_target(self) -> None:
        selected = self._selected_action_items()
        repeat = next((item for item in selected if item.node.action == "Repeat"), None)
        target = next((item for item in selected if item is not repeat), None)
        if repeat is None or target is None:
            return
        try:
            self.graph_view.graph_scene.connect_restart(repeat.node.key, target.node.key)
        except ValueError as exc:
            self._show_operation_error(
                f"Could not set the restart target for {_action_display_name(repeat.node.action)}: {exc}"
            )

    def closeEvent(self, event) -> None:
        self.graph_view.save_view_state()
        self.graph.sync_presentation_to_protocol()
        super().closeEvent(event)
