"""Strict validation of exported procedures against the Action Data Model.

Unknown classes and fields, missing required values, invalid types and enum
values are errors. Generated models and LinkML validate the original records.
"""

from dataclasses import dataclass
from collections import Counter
import re

from labprogen.core.config import canonical_action_name, canonical_chemical_name
from labprogen.core.capabilities import can_attach_chemical_blocks
from .adapter import (
    COMPLEX_ACTION_MARKER,
    flatten_exported_instance,
    get_linkml_chemical_class,
    get_linkml_step_class,
)
from labprogen.core.model import chemical_fields
from .loader import (
    ACTION_DATA_MODEL_SCHEMA,
    build_validation_schema,
    class_slot_constraints,
    ensure_six_meta_path_importer_compatibility,
    listed_action_classes,
    listed_chemical_classes,
    load_linkml_schema,
    _class_mro,
)


@dataclass
class ValidationMessage:
    level: str
    code: str
    message: str
    context: dict


def _message_from_linkml_result(result, fallback_level: str = "error") -> ValidationMessage:
    level = (
        getattr(result, "severity", None)
        or getattr(result, "level", None)
        or getattr(result, "status", None)
        or fallback_level
    )
    level_text = str(level).lower()
    if level_text.startswith("severity."):
        level_text = level_text.split(".", 1)[1]
    if level_text in {"fail", "fatal", "critical"}:
        level_text = "error"
    code = (
        getattr(result, "type", None)
        or getattr(result, "rule", None)
        or getattr(result, "code", None)
        or result.__class__.__name__
    )
    message = getattr(result, "message", None) or str(result)
    context = {
        key: value
        for key, value in {
            "path": getattr(result, "path", None),
            "instance": getattr(result, "instance", None),
            "source_class": getattr(result, "source_class", None),
            "target_class": getattr(result, "target_class", None),
            "slot": getattr(result, "slot", None),
        }.items()
        if value is not None
    }
    return ValidationMessage(level=level_text, code=str(code), message=message, context=context)


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def _error(code: str, message: str, **context) -> ValidationMessage:
    return ValidationMessage(level="error", code=code, message=message, context=context)


def _python_instance_checks(instance: dict, class_name: str, schema: dict, context: dict) -> list[ValidationMessage]:
    messages: list[ValidationMessage] = []
    constraints = class_slot_constraints(class_name, schema)
    allowed = constraints.get("allowed") or set()
    required = constraints.get("required") or set()
    enums = constraints.get("enums") or {}
    ranges = constraints.get("ranges") or {}
    multivalued = constraints.get("multivalued") or {}

    for key, value in instance.items():
        if key == "type":
            continue
        if key not in allowed:
            messages.append(
                _error(
                    "validation.unknown_field",
                    f"Unknown field '{key}' is not declared on '{class_name}'.",
                    field=key,
                    target_class=class_name,
                    **context,
                )
            )
            continue

        expected_range = ranges.get(key)
        is_multi = bool(multivalued.get(key))
        if (is_multi and not isinstance(value, list)) or (not is_multi and isinstance(value, list)):
            messages.append(_error("validation.wrong_type",
                f"Field '{key}' on '{class_name}' must be {'a list' if is_multi else 'a single value'}.",
                field=key, target_class=class_name, **context))
        if expected_range in schema.get("classes", {}):
            values = value if isinstance(value, list) else [value]
            if is_multi and not isinstance(value, list):
                messages.append(
                    _error(
                        "validation.wrong_type",
                        f"Field '{key}' on '{class_name}' must be a list of {expected_range} objects.",
                        field=key,
                        target_class=class_name,
                        **context,
                    )
                )
            for item in values:
                if isinstance(item, str) or not isinstance(item, dict):
                    messages.append(
                        _error(
                            "validation.wrong_type",
                            f"Field '{key}' on '{class_name}' must be a {expected_range} object, not {type(item).__name__}.",
                            field=key,
                            target_class=class_name,
                            **context,
                        )
                    )
        elif expected_range and expected_range not in schema.get("enums", {}):
            values = value if is_multi and isinstance(value, list) else [value]
            primitive = {"string": str, "integer": int, "boolean": bool}.get(expected_range)
            if primitive and any(not isinstance(item, primitive) or
                                 (primitive is int and isinstance(item, bool)) for item in values):
                messages.append(
                    _error(
                        "validation.wrong_type",
                        f"Field '{key}' on '{class_name}' must have range {expected_range}, not {type(value).__name__}.",
                        field=key,
                        target_class=class_name,
                        **context,
                    )
                )

        if key in enums and not _is_blank(value):
            values = value if is_multi and isinstance(value, list) else [value]
            if any(str(item) not in enums[key] for item in values):
                messages.append(
                    _error(
                        "validation.invalid_enum",
                        f"Invalid value '{value}' for '{key}' on '{class_name}'.",
                        field=key,
                        target_class=class_name,
                        **context,
                    )
                )

    for slot_name in required:
        if _is_blank(instance.get(slot_name)):
            messages.append(
                _error(
                    "validation.required_field_missing",
                    f"Required field '{slot_name}' is missing on '{class_name}'.",
                    field=slot_name,
                    target_class=class_name,
                    **context,
                )
            )

    return messages


def _nested_entity_class(item: dict, default_class: str) -> str:
    type_name = item.get("type") or item.get("linkml_class") or default_class
    if default_class == "MixtureConstituent":
        return "MixtureConstituent"
    return canonical_chemical_name(type_name) or type_name


def _walk_nested_entities(instance: dict, class_name: str, schema: dict, context: dict) -> list[ValidationMessage]:
    messages: list[ValidationMessage] = []
    constraints = class_slot_constraints(class_name, schema)
    ranges = constraints.get("ranges") or {}
    for slot_name, expected_range in ranges.items():
        if expected_range not in schema.get("classes", {}):
            continue
        value = instance.get(slot_name)
        if _is_blank(value):
            continue
        items = value if isinstance(value, list) else [value]
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            nested_class = _nested_entity_class(item, expected_range)
            if nested_class not in schema.get("classes", {}) or expected_range not in _class_mro(schema, nested_class) or schema["classes"][nested_class].get("abstract") or schema["classes"][nested_class].get("mixin"):
                messages.append(_error("validation.wrong_class",
                    f"Field '{slot_name}' requires {expected_range}, not '{nested_class}'.", **context))
                continue
            nested_context = dict(context)
            if slot_name in chemical_fields(class_name, schema=schema):
                nested_context["chemical_index"] = index
                nested_context["source_chemical"] = nested_class
            messages.extend(_python_instance_checks(item, nested_class, schema, nested_context))
            messages.extend(_walk_nested_entities(item, nested_class, schema, nested_context))
    return messages


def _run_linkml_validate(instance: dict, class_name: str, schema: dict, linkml_validate, context: dict) -> list[ValidationMessage]:
    messages: list[ValidationMessage] = []
    try:
        # Instantiate the official generated model as well as validating the
        # original data. Do not replace the input with coerced/defaulted values.
        from .models import to_model
        try:
            to_model(instance, class_name)
        except ValueError as exc:
            messages.append(_error("generated.validation_failed", str(exc), **context))
        report = linkml_validate(instance, schema=schema, target_class=class_name, strict=True)
        results = getattr(report, "results", []) or []
        for result in results:
            msg = _message_from_linkml_result(result)
            if msg.level in {"info", "warning"}:
                msg.level = "error"
            msg.context.update(context)
            messages.append(msg)
    except Exception as exc:
        messages.append(
            _error(
                "linkml.validation_failed",
                f"LinkML validation failed for {class_name}: {exc}",
                target_class=class_name,
                **context,
            )
        )
    return messages


_ACTION_REFERENCE_RE = re.compile(r"^(?P<id>[^.\s]+)(?:\.(?P<output>[^.]+))?$")


def _validate_action_references(activity: dict, activity_index: int, schema: dict) -> list[ValidationMessage]:
    """Validate action identities, input edges, outputs, and Repeat intervals.

    LinkML declares the reference values as strings. The cross-record rules
    documented by the schema therefore need validation at the procedure level.
    """
    messages: list[ValidationMessage] = []
    rows = []
    ids: dict[str, int] = {}

    for step_index, step in enumerate(activity.get("laboratory_actions", []) or []):
        action_name = canonical_action_name(step.get("source_action") or step.get("linkml_class") or "")
        if action_name not in listed_action_classes(schema):
            continue
        instance = flatten_exported_instance(step)
        semantic_id = instance.get("id")
        rows.append((step_index, action_name, instance))
        context = {"activity_index": activity_index, "step_index": step_index, "action": action_name}
        if isinstance(semantic_id, str) and semantic_id:
            if semantic_id in ids:
                messages.append(_error("reference.duplicate_id",
                    f"Action id '{semantic_id}' is used more than once in this procedure.",
                    first_step_index=ids[semantic_id], **context))
            else:
                ids[semantic_id] = step_index

    # Resolve method-specific output enums from the LinkML annotations.
    classes = schema.get("classes", {})
    enums = schema.get("enums", {})
    repeat_intervals: list[tuple[int, int, str]] = []

    for step_index, action_name, instance in rows:
        context = {"activity_index": activity_index, "step_index": step_index, "action": action_name}
        current_id = instance.get("id")
        if isinstance(current_id, str) and re.fullmatch(r"[^.\s]+", current_id) is None:
            messages.append(_error("reference.invalid_id",
                f"Action id '{current_id}' cannot contain dots or whitespace.", **context))

        input_value = instance.get("input")
        source_index = None
        if input_value is None or (isinstance(input_value, str) and not input_value.strip()):
            # A procedure is one collection of actions; its graph may contain
            # multiple disconnected components. An absent input therefore
            # means this action is a component root, not a second procedure.
            pass
        elif not isinstance(input_value, str):
            messages.append(_error("reference.invalid_input",
                "Action input must be a string reference to an action output.", **context))
        else:
            match = _ACTION_REFERENCE_RE.fullmatch(input_value)
            if not match:
                messages.append(_error("reference.invalid_input",
                    f"Input reference '{input_value}' is not a valid action or named-output reference.", **context))
            else:
                source_id = match.group("id")
                output_name = match.group("output")
                source_index = ids.get(source_id)
                if source_index is None:
                    messages.append(_error("reference.unknown_input_target",
                        f"Input reference '{input_value}' names no action in this procedure.", **context))
                elif source_index >= step_index:
                    messages.append(_error("reference.input_cycle_or_forward_edge",
                        f"Input '{input_value}' must refer to an earlier action; ordinary input cycles are not allowed.",
                        target_step_index=source_index, **context))
                    source_index = None
                else:
                    source_row = next((row for row in rows if row[0] == source_index), None)
                    source_action = source_row[1] if source_row else ""
                    source_instance = source_row[2] if source_row else {}
                    if source_action == "Separate":
                        if output_name is None:
                            messages.append(_error("reference.separation_output_required",
                                f"Input from Separate action '{source_id}' must name one of its method outputs.", **context))
                        else:
                            method = source_instance.get("method")
                            method_type = method.get("type") if isinstance(method, dict) else None
                            method_definition = classes.get(method_type, {}) if isinstance(method_type, str) else {}
                            annotation = method_definition.get("annotations", {}).get("outputs")
                            permitted = set((enums.get(annotation, {}).get("permissible_values") or {}).keys())
                            if output_name not in permitted:
                                messages.append(_error("reference.invalid_separation_output",
                                    f"'{output_name}' is not an output of {method_type or 'the selected separation method'}.",
                                    source_id=source_id, method=method_type,
                                    permitted_outputs=sorted(permitted), **context))
                    elif output_name is not None:
                        messages.append(_error("reference.unexpected_named_output",
                            f"Action '{source_id}' has no named output '{output_name}'.", source_id=source_id, **context))

        if action_name == "Repeat":
            restart_at = instance.get("restart_at")
            if not isinstance(restart_at, str) or not restart_at.strip():
                pass  # Required-slot validation reports the missing value.
            else:
                start_index = ids.get(restart_at)
                if start_index is None:
                    messages.append(_error("reference.unknown_restart_target",
                        f"Repeat.restart_at '{restart_at}' names no action in this procedure.", **context))
                elif start_index >= step_index:
                    messages.append(_error("reference.invalid_restart_target",
                        "Repeat.restart_at must identify an earlier action.", target_step_index=start_index, **context))
                elif source_index is not None and source_index < start_index:
                    messages.append(_error("reference.repeat_input_outside_loop",
                        "Repeat.input must name an output produced inside the loop starting at restart_at.",
                        input_source_index=source_index, restart_step_index=start_index, **context))
                elif source_index is not None:
                    repeat_intervals.append((start_index, step_index, str(current_id or f"step-{step_index}")))

    # The schema permits nested loops, but explicitly disallows partial overlap.
    for index, (left_start, left_end, left_id) in enumerate(repeat_intervals):
        for right_start, right_end, right_id in repeat_intervals[index + 1:]:
            if left_start == right_start and left_end == right_end:
                messages.append(_error("reference.duplicate_repeat_interval",
                    f"Repeats '{left_id}' and '{right_id}' define the same loop interval.",
                    activity_index=activity_index))
            elif left_start < right_start < left_end < right_end or right_start < left_start < right_end < left_end:
                messages.append(_error("reference.overlapping_repeat_loops",
                    f"Repeat loops '{left_id}' and '{right_id}' overlap without being fully nested.",
                    activity_index=activity_index))

    return messages


def validate_exported_activities(
    activities: list[dict], *, schema_name: str = ACTION_DATA_MODEL_SCHEMA
) -> list[ValidationMessage]:
    """Validate exporter-built activities against the closed Action Data Model."""
    try:
        ensure_six_meta_path_importer_compatibility()
        from linkml.validator import validate as linkml_validate
    except Exception as exc:
        return [
            _error(
                "linkml.unavailable",
                f"Official LinkML validator is unavailable: {exc}",
            )
        ]

    try:
        schema = build_validation_schema(schema_name)
        from .exporter import _activity_without_complex_steps, _normalize_linkml_instance
    except Exception as exc:
        return [
            _error(
                "linkml.validation_prep_failed",
                f"Could not prepare LinkML validation input: {exc}",
            )
        ]

    messages: list[ValidationMessage] = []
    action_classes = listed_action_classes(schema)
    chemical_classes = listed_chemical_classes(schema)

    if not activities:
        messages.append(
            ValidationMessage(
                level="warning",
                code="linkml.no_activities",
                message="No activities were available for LinkML validation.",
                context={},
            )
        )
        return messages

    for activity_index, activity in enumerate(activities):
        previous_errors = len(messages)
        filtered = _activity_without_complex_steps(activity)
        for step_index, step in enumerate(filtered.get("laboratory_actions", []) or []):
            source_action = canonical_action_name(step.get("source_action") or "")
            context = {
                "activity_index": activity_index,
                "step_index": step_index,
                "source_action": source_action,
            }
            if step.get("part_of_complex_action"):
                context["part_of_complex_action"] = True
            if not source_action:
                messages.append(_error("mapping.missing_action", "Action name is missing.", **context))
                continue
            if source_action == COMPLEX_ACTION_MARKER:
                continue
            if source_action not in action_classes or not get_linkml_step_class(source_action):
                messages.append(
                    _error(
                        "mapping.unknown_action",
                        f"Action '{source_action}' is not defined in the Action Data Model.",
                        **context,
                    )
                )
                continue

            branches = list(step.get("subproduct_branches", []) or [])
            if isinstance(step.get("subproduct_branch"), dict):
                branches.append(step["subproduct_branch"])
            if branches:
                messages.extend(validate_exported_activities([{
                    "protocol_name": activity.get("protocol_name", ""),
                    "laboratory_actions": branches,
                }], schema_name=schema_name))
            step_class = step.get("linkml_class") or get_linkml_step_class(source_action)
            if step.get("attached_chemicals") and not can_attach_chemical_blocks(step_class, schema=schema):
                messages.append(_error("validation.chemical_attachment_not_allowed",
                    f"Chemical Blocks cannot be attached to {step_class}: no compatible direct chemical relation.",
                    **context))
            instance = _normalize_linkml_instance(step)
            messages.extend(_python_instance_checks(instance, step_class, schema, context))
            messages.extend(_walk_nested_entities(instance, step_class, schema, context))
            messages.extend(_run_linkml_validate(instance, step_class, schema, linkml_validate, context))

            for chem_index, chem in enumerate(step.get("attached_chemicals", []) or []):
                chem_name = canonical_chemical_name(
                    chem.get("source_chemical") or chem.get("linkml_class") or ""
                )
                chem_context = {
                    **context,
                    "chemical_index": chem_index,
                    "source_chemical": chem_name,
                }
                if not chem_name:
                    messages.append(
                        _error(
                            "mapping.missing_chemical",
                            "Chemical entity class is missing.",
                            **chem_context,
                        )
                    )
                    continue
                if chem_name not in chemical_classes or not get_linkml_chemical_class(chem_name):
                    messages.append(
                        _error(
                            "mapping.unknown_chemical",
                            f"Chemical entity '{chem_name}' is not defined in the Action Data Model.",
                            **chem_context,
                        )
                    )
                    continue
                chem_class = chem.get("linkml_class") or get_linkml_chemical_class(chem_name)
                chem_instance = _normalize_linkml_instance(chem)
                messages.extend(_python_instance_checks(chem_instance, chem_class, schema, chem_context))
                messages.extend(_walk_nested_entities(chem_instance, chem_class, schema, chem_context))
                messages.extend(
                    _run_linkml_validate(chem_instance, chem_class, schema, linkml_validate, chem_context)
                )

        if len(messages) == previous_errors:
            procedure = {
                "protocol_name": activity.get("protocol_name", ""),
                "laboratory_actions": [_normalize_linkml_instance(step)
                                       for step in filtered.get("laboratory_actions", [])],
            }
            messages.extend(_run_linkml_validate(procedure, "LabProcedure", schema,
                linkml_validate, {"activity_index": activity_index}))

        messages.extend(_validate_action_references(filtered, activity_index, schema))

    return messages


def validate_action_shadow(action_name: str, params: dict) -> list[ValidationMessage]:
    action_name = canonical_action_name(action_name)
    if action_name == COMPLEX_ACTION_MARKER:
        return []
    if not get_linkml_step_class(action_name):
        return [
            _error(
                "mapping.unknown_action",
                f"Action '{action_name}' is not defined in the Action Data Model.",
                action=action_name,
            )
        ]

    schema = load_linkml_schema(ACTION_DATA_MODEL_SCHEMA)
    from .adapter import normalize_action_to_linkml
    from .exporter import _clean_dict
    draft_params = dict(params or {})
    # Standalone field validation has no procedure context. Use a temporary
    # identity only when the draft has not yet acquired its export ID; complete
    # procedure validation always checks the persisted ID and references.
    draft_params.setdefault("id", "draft_action")
    instance = _clean_dict({"type": action_name, **normalize_action_to_linkml(action_name, draft_params)})
    context = {"action": action_name}
    return (_python_instance_checks(instance, action_name, schema, context)
            + _walk_nested_entities(instance, action_name, schema, context))


def validate_protocol_shadow(protocol_data: dict) -> list[ValidationMessage]:
    messages: list[ValidationMessage] = []
    try:
        _ = load_linkml_schema(ACTION_DATA_MODEL_SCHEMA)
    except Exception as exc:
        return [
            _error(
                "schema.unavailable",
                f"LinkML schema could not be loaded: {exc}",
            )
        ]

    flows = protocol_data.get("flows", []) if isinstance(protocol_data, dict) else []
    for flow_idx, flow in enumerate(flows):
        for step_idx, step in enumerate(flow.get("steps", [])):
            action_name = step.get("action", "")
            params = step.get("params", {})
            for item in validate_action_shadow(action_name, params):
                item.context.update({"flow_index": flow_idx, "step_index": step_idx})
                messages.append(item)
    return messages


def validate_linkml_protocol(protocol_data: dict, target_class: str = "LabProcedure") -> list[ValidationMessage]:
    """Validate the exported protocol with the official LinkML validator."""
    try:
        ensure_six_meta_path_importer_compatibility()
        from linkml.validator import validate as linkml_validate  # noqa: F401
    except Exception as exc:
        return [
            _error(
                "linkml.unavailable",
                f"Official LinkML validator is unavailable: {exc}",
            )
        ]

    try:
        from .exporter import _build_protocol_export
        _, activities, _, _, _ = _build_protocol_export(protocol_data)
    except Exception as exc:
        return [
            _error(
                "linkml.validation_prep_failed",
                f"Could not prepare LinkML validation input: {exc}",
            )
        ]

    return validate_exported_activities(activities)


def summarize_validation_messages(messages: list[ValidationMessage]) -> dict:
    by_level = Counter()
    by_code = Counter()

    for msg in messages:
        by_level[msg.level] += 1
        by_code[msg.code] += 1

    return {
        "total": len(messages),
        "by_level": dict(sorted(by_level.items())),
        "by_code": dict(sorted(by_code.items())),
    }
