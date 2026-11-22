"""Build and validate strict LinkML exports and derive registry-based projections."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Literal

from labprogen.core.config import DEFAULT_PROTOCOL_NAME, canonical_action_name, canonical_chemical_name
from .adapter import (
    COMPLEX_ACTION_MARKER,
    chemical_record_to_instance,
    chemical_slot_for_action,
    flatten_exported_instance,
    get_linkml_chemical_class,
    get_linkml_step_class,
    normalize_action_to_linkml,
    project_canvas_chemicals,
)
from .loader import ACTION_DATA_MODEL_SCHEMA, class_slot_constraints, load_linkml_schema, schema_summary


@dataclass
class ExportSummary:
    activity_count: int
    step_count: int
    chemical_count: int
    unmapped_fields: int


ExportMode = Literal["strict", "optimized"]


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def _clean_dict(d: dict) -> dict:
    cleaned = {}
    for key, value in d.items():
        if isinstance(value, dict):
            nested = _clean_dict(value)
            if not _is_blank(nested):
                cleaned[key] = nested
        elif isinstance(value, list):
            nested_list = []
            for item in value:
                if isinstance(item, dict):
                    item = _clean_dict(item)
                if not _is_blank(item):
                    nested_list.append(item)
            if nested_list:
                cleaned[key] = nested_list
        elif not _is_blank(value):
            cleaned[key] = value
    return cleaned


def _convert_chemical(chemical: dict) -> dict:
    chemical_name = canonical_chemical_name(chemical.get("chemical") or chemical.get("chemical_type") or "")
    params = dict(chemical.get("params", {}) or {})
    instance = chemical_record_to_instance(chemical)
    slots = {}
    if isinstance(instance, dict):
        slots = {key: value for key, value in instance.items() if key != "type"}
        chemical_name = instance.get("type") or chemical_name

    return _clean_dict(
        {
            "id": chemical.get("block_id") or chemical_name,
            "block_id": chemical.get("block_id"),
            "source_chemical": chemical_name,
            "linkml_class": get_linkml_chemical_class(chemical_name) or chemical_name,
            "slots": slots,
        }
    )


def _step_semantic_id(step: dict, flow_index: int, step_index: int) -> str:
    params = step.get("params", {})
    if "id" in params:
        return params["id"]
    block_id = step.get("block_id")
    if block_id is not None:
        candidate = f"a{block_id}"
        if re.fullmatch(r"[^.\s]+", candidate):
            return candidate
    return f"a{flow_index + 1}_{step_index + 1}"


def _convert_step(step: dict, *, semantic_id=None, inferred_input=None) -> dict:
    action_name = canonical_action_name(step.get("action", "") or "")
    params = dict(step.get("params", {}) or {})
    chemicals = copy.deepcopy(step.get("chemicals", []) or [])
    if action_name == "Add" and not _is_blank(params.get("add_quantity")):
        if len(chemicals) == 1:
            chemical_params = chemicals[0].setdefault("params", {})
            quantity = params["add_quantity"]
            if chemical_params.get("quantity") and chemical_params["quantity"] != quantity:
                raise ValueError("Conflicting action and chemical quantities; review the Add action.")
            chemical_params["quantity"] = params.pop("add_quantity")
        elif len(chemicals) > 1:
            raise ValueError("An old action quantity cannot be assigned automatically to multiple chemicals.")
    # Preserve explicit semantic IDs and relationships. Canvas block IDs are
    # presentation metadata and must not be mistaken for LinkML slots.
    if semantic_id is not None:
        params["id"] = semantic_id
    # A present null input is an explicit disconnected state used by the graph
    # editor. Preserve it so export validation can reject the incomplete action
    # instead of silently rebuilding an edge from list order. Older records
    # with a missing/blank input retain the legacy sequential inference.
    explicitly_disconnected = "input" in params and params["input"] is None
    if _is_blank(params.get("input")) and inferred_input is not None and not explicitly_disconnected:
        params["input"] = inferred_input

    mapped_slots: dict[str, object] = normalize_action_to_linkml(action_name, params)
    mapped_slots["type"] = get_linkml_step_class(action_name) or action_name

    attached = [_convert_chemical(chem) for chem in chemicals]
    slot_name = chemical_slot_for_action(action_name)
    if attached and slot_name:
        project_canvas_chemicals(action_name, mapped_slots, attached)

    step_payload = {
        "id": step.get("block_id") or action_name,
        "block_id": step.get("block_id"),
        "source_action": action_name,
        "linkml_class": get_linkml_step_class(action_name),
        "slots": mapped_slots,
        "attached_chemicals": attached,
        "subproduct_branch": _convert_step(step["subproduct_branch"]) if isinstance(step.get("subproduct_branch"), dict) else None,
        "subproduct_branches": [_convert_step(branch) for branch in step.get("subproducts", [])
                                if isinstance(branch, dict)],
    }
    for key in ("source_block_id", "complex_step_index"):
        if key in step:
            step_payload[key] = step[key]
    if step.get("part_of_complex_action"):
        step_payload["part_of_complex_action"] = True
        if step.get("complex_group_id"):
            step_payload["complex_group_id"] = step.get("complex_group_id")
        if step.get("complex_action_name"):
            step_payload["complex_action_name"] = step.get("complex_action_name")

    return _clean_dict(step_payload)


def _collect_material_entities(activities: list) -> dict[str, dict]:
    """Collect all unique MaterialEntity objects from activities.
    
    Returns a mapping of entity_id -> entity object.
    Deduplicates entities that appear in multiple steps.
    """
    entities = {}
    
    def extract_value(slot_value):
        if isinstance(slot_value, dict):
            if "alternative_label" in slot_value and "entity_id" in slot_value:
                eid = slot_value.get("entity_id")
                if eid not in entities:
                    entities[eid] = slot_value
            for nested in slot_value.values():
                extract_value(nested)
        elif isinstance(slot_value, list):
            for item in slot_value:
                extract_value(item)

    def extract_from_slots(slots: dict):
        if not isinstance(slots, dict):
            return
        for slot_value in slots.values():
            extract_value(slot_value)
    
    for activity in activities:
        for step in activity.get("laboratory_actions", []) or []:
            extract_from_slots(step.get("slots", {}))
            for chem in step.get("attached_chemicals", []) or []:
                extract_from_slots(chem.get("slots", {}))
    
    return entities


def _materialize_references(activities: list) -> list:
    """Replace MaterialEntity objects with entity_id references.
    
    Converts embedded objects to lightweight references pointing to
    the normalized entity registry.
    """
    def replace_value(value):
        if isinstance(value, dict):
            if "alternative_label" in value and "entity_id" in value:
                return {"entity_id": value.get("entity_id")}
            return {k: replace_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [replace_value(item) for item in value]
        return value

    def replace_in_slots(slots: dict):
        if not isinstance(slots, dict):
            return slots
        return {key: replace_value(value) for key, value in slots.items()}
    
    materialized = []
    for activity in activities:
        new_activity = copy.deepcopy(activity)
        for step in new_activity.get("laboratory_actions", []) or []:
            step["slots"] = replace_in_slots(step.get("slots", {}))
            for chem in step.get("attached_chemicals", []) or []:
                chem["slots"] = replace_in_slots(chem.get("slots", {}))
        materialized.append(new_activity)
    
    return materialized


def _normalize_linkml_instance(node: Any) -> Any:
    """Strip exporter-only metadata and return a strict LinkML instance."""
    return flatten_exported_instance(node)


def _build_protocol_export(protocol_data: dict) -> tuple[dict, list[dict], int, int, int]:
    """Convert the domain protocol into canonical LinkML-oriented activities.

    Canonical activities retain inline chemical instances and supply both
    strict validation and optimized export.
    """
    schema = load_linkml_schema(ACTION_DATA_MODEL_SCHEMA)
    flows = protocol_data.get("flows", []) if isinstance(protocol_data, dict) else []

    activities = []
    total_steps = 0
    total_chemicals = 0
    unmapped_fields = 0

    for flow_index, flow in enumerate(flows):
        converted_steps = []
        steps = flow.get("steps", [])
        semantic_ids = [_step_semantic_id(step, flow_index, step_index)
                        for step_index, step in enumerate(steps)]
        for step_index, step in enumerate(steps):
            inferred_input = None
            if step_index:
                previous = steps[step_index - 1]
                previous_action = canonical_action_name(previous.get("action", "") or "")
                # A Separate produces multiple named outputs; choosing one is
                # semantic input data and cannot be inferred from canvas order.
                if previous_action != "Separate":
                    inferred_input = semantic_ids[step_index - 1]
            converted_step = _convert_step(
                step,
                semantic_id=semantic_ids[step_index],
                inferred_input=inferred_input,
            )
            converted_steps.append(converted_step)
            total_steps += 1
            total_chemicals += len(step.get("chemicals", []))
            instance = flatten_exported_instance(converted_step)
            class_name = converted_step.get("linkml_class")
            if class_name and class_name != COMPLEX_ACTION_MARKER:
                allowed = class_slot_constraints(class_name, schema).get("allowed") or set()
                unmapped_fields += sum(
                    1 for key in instance if key != "type" and key not in allowed
                )

        activities.append(
            _clean_dict(
                {
                    "id": flow.get("flow_id") or flow.get("type") or "activity",
                    "class": "LabProcedure",
                    "flow_id": flow.get("flow_id"),
                    "flow_type": flow.get("type"),
                    "is_explicit_first": flow.get("is_explicit_first"),
                    "chemical_block_id": flow.get("chemical_block_id"),
                    "protocol_name": protocol_data.get("protocol_name", DEFAULT_PROTOCOL_NAME),
                    "laboratory_actions": converted_steps,
                }
            )
        )

    base_payload = {
        "linkml_schema": schema_summary(schema),
        "source_protocol_name": protocol_data.get("protocol_name", DEFAULT_PROTOCOL_NAME),
        "schema_profile": schema.get("name", ""),
        "class": "LabProcedure",
        "activities": activities,
        "summary": {
            "activity_count": len(activities),
            "step_count": total_steps,
            "chemical_count": total_chemicals,
            "unmapped_fields": unmapped_fields,
        },
        "source_protocol": copy.deepcopy(protocol_data),
    }

    if "complex_action_groups" in protocol_data:
        base_payload["complex_action_groups"] = copy.deepcopy(protocol_data["complex_action_groups"])
    return base_payload, activities, total_steps, total_chemicals, unmapped_fields


def _activity_without_complex_steps(activity: dict) -> dict:
    """Return an activity copy excluding ComplexAction grouping wrappers.

    Member elementary and support actions remain so they can be validated
    against the Action Data Model. ComplexAction itself is UI grouping only.
    """
    filtered = copy.deepcopy(activity)
    filtered["laboratory_actions"] = [
        step
        for step in (activity.get("laboratory_actions") or [])
        if (step.get("source_action") or step.get("action")) != COMPLEX_ACTION_MARKER
    ]
    return filtered


def _validate_strict_mode(activities: list[dict]) -> None:
    """Enforce strict schema constraints against the canonical export data."""
    from .validator import validate_exported_activities

    messages = validate_exported_activities(activities, schema_name=ACTION_DATA_MODEL_SCHEMA)
    errors = [msg for msg in messages if msg.level == "error"]
    if errors:
        first = errors[0]
        raise ValueError(f"Strict LinkML validation failed: {first.message}")


def _build_optimized_export(strict_payload: dict) -> dict:
    """Derive an optimized graph-like view from the strict validated export."""
    activities = strict_payload.get("activities", []) if isinstance(strict_payload, dict) else []
    material_registry = _collect_material_entities(activities)
    materialized_activities = _materialize_references(activities)

    def _count_refs(value: Any) -> int:
        if isinstance(value, dict):
            if set(value.keys()) == {"entity_id"}:
                return 1
            return sum(_count_refs(v) for v in value.values())
        if isinstance(value, list):
            return sum(_count_refs(item) for item in value)
        return 0

    optimized_payload = copy.deepcopy(strict_payload)
    optimized_payload["activities"] = materialized_activities
    optimized_payload["materials"] = material_registry
    optimized_payload["summary"]["unique_materials"] = len(material_registry)
    optimized_payload["summary"]["reference_count"] = sum(_count_refs(activity) for activity in materialized_activities)

    return optimized_payload


def _expand_optimized_export(optimized_payload: dict) -> dict:
    """Reconstruct a strict-like payload from an optimized export."""
    if not isinstance(optimized_payload, dict):
        return optimized_payload

    materials = optimized_payload.get("materials", {}) if isinstance(optimized_payload.get("materials"), dict) else {}

    def expand_value(value: Any) -> Any:
        if isinstance(value, dict):
            if set(value.keys()) == {"entity_id"}:
                entity_id = value.get("entity_id")
                return copy.deepcopy(materials.get(entity_id, value))
            return {k: expand_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [expand_value(item) for item in value]
        return value

    reconstructed = copy.deepcopy(optimized_payload)
    reconstructed.pop("materials", None)
    reconstructed["activities"] = expand_value(reconstructed.get("activities", []))
    summary = reconstructed.get("summary") if isinstance(reconstructed.get("summary"), dict) else None
    if summary is not None:
        summary.pop("unique_materials", None)
        summary.pop("reference_count", None)

    return reconstructed


def convert_protocol_to_linkml(protocol_data: dict, mode: ExportMode = "strict") -> dict:
    """Convert the protocol into strict or optimized LinkML-oriented output.

    Strict mode emits the validated canonical export. Optimized mode derives
    an entity registry and references from that validated data.
    """
    strict_payload, activities, _, _, _ = _build_protocol_export(protocol_data)

    # Remove embedded application snapshot to avoid duplicating the internal
    # protocol within the semantic LinkML export. Consumers should reconstruct
    # the internal protocol from the semantic fields when needed.
    strict_payload.pop("source_protocol", None)

    if mode == "strict":
        _validate_strict_mode(activities)
        return strict_payload

    if mode == "optimized":
        _validate_strict_mode(activities)
        optimized = _build_optimized_export(strict_payload)
        # ensure optimized export also does not contain the original protocol
        optimized.pop("source_protocol", None)
        return optimized

    raise ValueError("mode must be either 'strict' or 'optimized'")


def summarize_linkml_export(payload: dict) -> ExportSummary:
    summary = payload.get("summary", {}) if isinstance(payload, dict) else {}
    return ExportSummary(
        activity_count=int(summary.get("activity_count", 0)),
        step_count=int(summary.get("step_count", 0)),
        chemical_count=int(summary.get("chemical_count", 0)),
        unmapped_fields=int(summary.get("unmapped_fields", 0)),
    )
