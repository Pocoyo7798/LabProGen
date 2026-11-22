"""Procedure-level references introduced by Action Data Model 3.1.0."""

import copy

import pytest

from labprogen.linkml.adapter import convert_linkml_to_protocol
from labprogen.linkml.exporter import convert_protocol_to_linkml
from labprogen.linkml.validator import validate_linkml_protocol


OUTPUTS = {
    "Filtration": ["Solid", "Liquid"],
    "Centrifugation": ["Solid", "Liquid"],
    "Sieving": ["Undersize", "Intermediate fraction", "Oversize"],
    "Decantation": ["Organic", "Aqueous"],
    "Evacuation": ["Solid", "Liquid", "Gas"],
}


def procedure_for_separation(method, output, *, method_fields=None):
    method_record = {"type": method, **(method_fields or {})}
    return {
        "protocol_name": "Separation references",
        "flows": [{"flow_id": 1, "type": "horizontal", "steps": [
            {"block_id": 1, "action": "NoAction", "params": {"duration": "1 min"}},
            {"block_id": 2, "action": "Separate", "params": {
                "method": method_record, "input": "a1",
            }},
            {"block_id": 3, "action": "Grind", "params": {
                "duration": "1 min", "input": f"a2.{output}",
            }},
        ]}],
    }


def errors(protocol):
    return [message for message in validate_linkml_protocol(protocol) if message.level == "error"]


@pytest.mark.parametrize(
    ("method", "output"),
    [(method, output) for method, outputs in OUTPUTS.items() for output in outputs],
)
def test_each_separation_method_accepts_its_declared_named_outputs(method, output):
    fields = {"size_range": "1 mm"} if method == "Sieving" else {}
    assert errors(procedure_for_separation(method, output, method_fields=fields)) == []


@pytest.mark.parametrize("method", list(OUTPUTS))
def test_each_separation_method_rejects_an_output_from_another_method(method):
    fields = {"size_range": "1 mm"} if method == "Sieving" else {}
    messages = errors(procedure_for_separation(method, "NotAnOutput", method_fields=fields))
    assert "reference.invalid_separation_output" in {message.code for message in messages}


def test_separation_input_must_name_an_output():
    protocol = procedure_for_separation("Filtration", "Solid")
    protocol["flows"][0]["steps"][2]["params"]["input"] = "a2"
    assert "reference.separation_output_required" in {message.code for message in errors(protocol)}


def test_named_output_cannot_be_used_on_a_single_output_action():
    protocol = {
        "flows": [{"steps": [
            {"block_id": 1, "action": "NoAction", "params": {"duration": "1 min"}},
            {"block_id": 2, "action": "Grind", "params": {"duration": "1 min", "input": "a1.Solid"}},
        ]}],
    }
    assert "reference.unexpected_named_output" in {message.code for message in errors(protocol)}


def test_action_ids_must_be_unique_and_input_targets_must_exist():
    protocol = {
        "flows": [{"steps": [
            {"block_id": 1, "action": "NoAction", "params": {"id": "same", "duration": "1 min"}},
            {"block_id": 2, "action": "Grind", "params": {"id": "same", "duration": "1 min", "input": "missing"}},
        ]}],
    }
    codes = {message.code for message in errors(protocol)}
    assert "reference.duplicate_id" in codes
    assert "reference.unknown_input_target" in codes


def test_forward_input_edges_and_cycles_are_rejected():
    protocol = {
        "flows": [{"steps": [
            {"block_id": 1, "action": "NoAction", "params": {"id": "a", "duration": "1 min", "input": "c"}},
            {"block_id": 2, "action": "Grind", "params": {"id": "b", "duration": "1 min", "input": "a"}},
            {"block_id": 3, "action": "Grind", "params": {"id": "c", "duration": "1 min", "input": "b"}},
        ]}],
    }
    assert "reference.input_cycle_or_forward_edge" in {message.code for message in errors(protocol)}


def repeat_protocol(*, restart_at="b", repeat_input="c"):
    return {"flows": [{"steps": [
        {"block_id": 1, "action": "NoAction", "params": {"id": "a", "duration": "1 min"}},
        {"block_id": 2, "action": "Grind", "params": {"id": "b", "duration": "1 min", "input": "a"}},
        {"block_id": 3, "action": "NoAction", "params": {"id": "c", "duration": "1 min", "input": "b"}},
        {"block_id": 4, "action": "Repeat", "params": {
            "id": "r", "input": repeat_input, "restart_at": restart_at, "amount": 2,
        }},
    ]}]}


def test_repeat_references_define_a_valid_loop():
    assert errors(repeat_protocol()) == []


def test_repeat_references_must_exist_and_input_must_be_inside_loop():
    unknown = errors(repeat_protocol(restart_at="missing"))
    self_reference = errors(repeat_protocol(restart_at="r"))
    outside = errors(repeat_protocol(restart_at="c", repeat_input="b"))
    assert "reference.unknown_restart_target" in {message.code for message in unknown}
    assert "reference.invalid_restart_target" in {message.code for message in self_reference}
    assert "reference.repeat_input_outside_loop" in {message.code for message in outside}


def test_repeat_restart_is_checked_even_when_its_input_is_missing():
    protocol = {"flows": [{"steps": [
        {"block_id": 1, "action": "Repeat", "params": {
            "id": "r", "restart_at": "missing", "input": "", "amount": 2,
        }},
    ]}]}
    messages = errors(protocol)
    codes = {message.code for message in messages}
    assert "reference.unknown_restart_target" in codes
    assert any("input" in message.message.lower() for message in messages)


def test_partially_overlapping_repeat_loops_are_rejected():
    protocol = {"flows": [{"steps": [
        {"block_id": 1, "action": "NoAction", "params": {"id": "a", "duration": "1 min"}},
        {"block_id": 2, "action": "Grind", "params": {"id": "b", "duration": "1 min", "input": "a"}},
        {"block_id": 3, "action": "NoAction", "params": {"id": "c", "duration": "1 min", "input": "b"}},
        {"block_id": 4, "action": "Repeat", "params": {"id": "r1", "input": "c", "restart_at": "a", "amount": 2}},
        {"block_id": 5, "action": "NoAction", "params": {"id": "d", "duration": "1 min", "input": "r1"}},
        {"block_id": 6, "action": "Repeat", "params": {"id": "r2", "input": "d", "restart_at": "b", "amount": 2}},
    ]}]}
    assert "reference.overlapping_repeat_loops" in {message.code for message in errors(protocol)}


def test_fully_nested_repeat_loops_are_allowed():
    protocol = {"flows": [{"steps": [
        {"block_id": 1, "action": "NoAction", "params": {"id": "a", "duration": "1 min"}},
        {"block_id": 2, "action": "Grind", "params": {"id": "b", "duration": "1 min", "input": "a"}},
        {"block_id": 3, "action": "NoAction", "params": {"id": "c", "duration": "1 min", "input": "b"}},
        {"block_id": 4, "action": "Repeat", "params": {"id": "inner", "input": "c", "restart_at": "b", "amount": 2}},
        {"block_id": 5, "action": "NoAction", "params": {"id": "d", "duration": "1 min", "input": "inner"}},
        {"block_id": 6, "action": "Repeat", "params": {"id": "outer", "input": "d", "restart_at": "a", "amount": 2}},
    ]}]}
    assert errors(protocol) == []


def _semantic_actions(payload):
    return [step["slots"] for step in payload["activities"][0]["laboratory_actions"]]


def test_export_import_export_preserves_semantic_data_and_schema_ids():
    protocol = {
        "protocol_name": "Round trip",
        "flows": [{"flow_id": 1, "type": "horizontal", "steps": [
            {"block_id": 1, "action": "Add", "params": {
                "add_type": "Normal", "open_flame": "False",
            }, "chemicals": [{"block_id": 11, "chemical": "Substance",
                "params": {"name": "water", "quantity": "1 g"}}]},
            {"block_id": 2, "action": "Separate", "params": {
                "method": {"type": "Sieving", "size_range": "1 mm"}, "input": "a1",
            }},
            {"block_id": 3, "action": "Grind", "params": {
                "duration": "2 min", "input": "a2.Intermediate fraction",
            }},
            {"block_id": 4, "action": "Repeat", "params": {
                "input": "a3", "restart_at": "a3", "amount": 2,
            }},
        ]}],
    }
    first = convert_protocol_to_linkml(protocol)
    assert errors(protocol) == []
    slots = _semantic_actions(first)
    assert [item["id"] for item in slots] == ["a1", "a2", "a3", "a4"]
    assert slots[1]["method"] == {"type": "Sieving", "size_range": "1 mm"}
    assert slots[2]["input"] == "a2.Intermediate fraction"
    assert slots[3]["restart_at"] == "a3"

    imported = convert_linkml_to_protocol(first)
    second = convert_protocol_to_linkml(imported)
    assert _semantic_actions(second) == slots


def test_legacy_separation_data_is_retained_and_rejected_for_review():
    original = {"type": "Sieving", "phase_to_keep": "Oversize", "size_range": "1 mm"}
    protocol = {"flows": [{"steps": [
        {"block_id": 1, "action": "NoAction", "params": {"duration": "1 min"}},
        {"block_id": 2, "action": "Separate", "params": {
            "method": copy.deepcopy(original), "input": "a1",
        }},
    ]}]}
    messages = errors(protocol)
    assert any("phase_to_keep" in message.message for message in messages)
    assert protocol["flows"][0]["steps"][1]["params"]["method"] == original


def test_legacy_collect_subproduct_is_not_converted_to_a_current_action():
    protocol = {"flows": [{"steps": [
        {"block_id": 1, "action": "Separate", "params": {"method": {
            "type": "Filtration", "phase_to_keep": "Solid",
        }}},
        {"block_id": 2, "action": "CollectSubProduct", "params": {
            "phase_to_keep": "Liquid", "substance": "old material",
        }},
    ]}]}
    imported = convert_linkml_to_protocol({"activities": [{"laboratory_actions": [
        {"source_action": "CollectSubProduct", "linkml_class": "CollectSubProduct",
         "slots": {"phase_to_keep": "Liquid", "substance": "old material"}},
    ]}]})
    assert imported["flows"][0]["steps"][0]["action"] == "CollectSubProduct"
    assert imported["flows"][0]["steps"][0]["params"] == {
        "phase_to_keep": "Liquid", "substance": "old material",
    }
    assert "mapping.unknown_action" in {message.code for message in errors(protocol)}
