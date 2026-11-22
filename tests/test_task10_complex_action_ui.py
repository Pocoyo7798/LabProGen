from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
import json
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

from labprogen.app import STYLESHEET
from labprogen.complex.actions import (
    ComplexActionDefinition,
    ComplexActionParameter,
    ComplexActionRegistry,
    build_instance_parameters,
    build_parameter_bindings,
    bindings_for_instance_section,
    iter_instance_dialog_sections,
    load_complex_actions_config,
)
from labprogen.complex.ui import (
    ComplexActionFinalizeDialog,
    ComplexActionFlowEditorDialog,
    ComplexActionUseDialog,
)
from labprogen.core.config import action_display_name
from labprogen.core.model import field_config
from labprogen.ui.schema_fields import SchemaRecordDialog
from labprogen.ui.workflow_graph import WorkflowGraphDialog


def app():
    return QApplication.instance() or QApplication([])


def test_complex_builder_embeds_the_primary_graph_and_cancel_discards_draft():
    app()
    registry = ComplexActionRegistry()
    builder = ComplexActionFlowEditorDialog(registry=registry, initial_name="Draft")
    try:
        assert isinstance(builder._graph_editor, WorkflowGraphDialog)
        assert builder._graph_editor.embedded
        assert builder._graph_editor.graph_view.graph_scene is not None
        assert builder._graph_editor.add_action_btn.text() == "Add Action"
        assert builder._graph_editor.chemicals_btn.isHidden()
        assert builder._graph_editor.canvas_layout.indexOf(builder._graph_editor.graph_view) >= 0
        builder.reject()
        assert registry.list_names() == []
        assert builder._graph_editor.graph.nodes == {}
    finally:
        builder.close()


def test_builder_add_action_button_uses_the_shared_linkml_form(monkeypatch):
    application = app()
    from labprogen.ui.editor import ActionSelectionDialog
    from labprogen.ui.workflow_graph import GraphNodeItem

    builder = ComplexActionFlowEditorDialog(registry=ComplexActionRegistry())
    monkeypatch.setattr(ActionSelectionDialog, "__init__", lambda self, *_args, **_kwargs: None)
    monkeypatch.setattr(ActionSelectionDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(ActionSelectionDialog, "selected_action", "Grind", raising=False)

    def accept_grind_form(dialog):
        assert dialog.windowTitle() == "Add Grind"
        relation = dialog.findChild(QLabel, "relationship_input_value")
        assert relation is not None and relation.text() == "No input connected"
        assert relation.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert "id" not in dialog.trackers and "input" not in dialog.trackers
        duration = dialog.trackers["duration"]
        duration.number_edit.setText("30")
        dialog._accept_value()
        return dialog.result()

    monkeypatch.setattr(SchemaRecordDialog, "exec", accept_grind_form)
    try:
        builder._graph_editor.add_action_btn.click()
        application.processEvents()
        nodes = [item for item in builder._graph_editor.graph_view.graph_scene.node_items.values()
                 if isinstance(item, GraphNodeItem)]
        assert len(nodes) == 1
        assert nodes[0].node.action == "Grind"
        assert nodes[0].node.params["duration"] == "30 s"
        assert nodes[0].node.params["input"] is None
    finally:
        builder.close()


def test_complex_builder_rejects_disconnected_steps_without_autolinking(monkeypatch):
    app()
    registry = ComplexActionRegistry()
    builder = ComplexActionFlowEditorDialog(registry=registry, initial_name="Disconnected")
    warnings = []
    monkeypatch.setattr(
        "labprogen.complex.ui.QMessageBox.warning",
        lambda _parent, title, text: warnings.append((title, text)),
    )
    try:
        graph = builder._graph_editor.graph
        graph.add_action_node("NoAction", {"duration": "1 min"})
        graph.add_action_node("Grind", {"duration": "30 s"})
        before = [dict(node.params) for node in graph.nodes.values()]
        builder._continue_to_parameters()
        assert builder.definition is None
        assert registry.list_names() == []
        assert [node.params for node in graph.nodes.values()] == before
        assert warnings and "disconnected components" in warnings[0][1]
        assert all(node.params.get("input") is None for node in graph.nodes.values())
    finally:
        builder.close()


def test_complex_builder_serializes_topological_relationships_and_only_registers_on_continue(
    monkeypatch,
):
    app()
    registry = ComplexActionRegistry()
    builder = ComplexActionFlowEditorDialog(registry=registry, initial_name="Connected")
    graph = builder._graph_editor.graph
    first = graph.add_action_node("NoAction", {"duration": "1 min"})
    second = graph.add_action_node("Grind", {"duration": "30 s"})
    graph.connect_actions(first.key, second.key)
    graph._rebuild_relationships()

    seen = {}

    class FinalizeSpy:
        def __init__(self, steps, **kwargs):
            seen["steps"] = steps
            self.definition = ComplexActionDefinition(
                kwargs["initial_name"], steps, build_parameter_bindings(steps)
            )

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr("labprogen.complex.ui.ComplexActionFinalizeDialog", FinalizeSpy)
    monkeypatch.setattr(
        "labprogen.complex.ui.register_complex_action_definitions",
        lambda definitions, *, registry=None: [registry.register(item) for item in definitions],
    )
    try:
        builder._continue_to_parameters()
        assert builder.result() == QDialog.DialogCode.Accepted
        assert len(seen["steps"]) == 2
        assert seen["steps"][1]["params"]["input"] == seen["steps"][0]["params"]["id"]
        assert registry.get("Connected") is builder.definition
    finally:
        builder.close()


def test_end_to_end_complex_action_build_save_insert_edit_and_reopen(tmp_path, monkeypatch):
    """Exercise the graph builder, saved definition, shared form, and main graph roundtrip."""
    import labprogen.complex.ui as complex_ui
    from labprogen.complex.actions import register_complex_action_definitions
    from labprogen.ui.workflow_graph import SemanticWorkflowGraph

    application = app()
    registry = ComplexActionRegistry()
    builder = ComplexActionFlowEditorDialog(registry=registry, initial_name="Graph Recipe")
    graph = builder._graph_editor.graph
    separate = graph.add_action_node(
        "Separate", {"method": {"type": "Filtration"}}
    )
    grind = graph.add_action_node("Grind", {"duration": "30 s"})
    no_action = graph.add_action_node("NoAction", {"duration": "1 min"})
    repeat = graph.add_action_node("Repeat", {"amount": 2})
    graph.connect_actions(separate.key, grind.key, "Liquid")
    graph.connect_actions(separate.key, no_action.key, "Solid")
    graph.connect_actions(separate.key, repeat.key, "Solid")
    graph.connect_restart(repeat.key, separate.key)
    assert graph.flows[0].component_count == 1
    assert all(not node.diagnostics for node in graph.nodes.values())

    config_path = tmp_path / "complex_actions.json"
    monkeypatch.setattr(
        complex_ui,
        "register_complex_action_definitions",
        lambda definitions, *, registry=None: register_complex_action_definitions(
            definitions, registry=registry, config_path=config_path
        ),
    )

    def accept_finalization(dialog):
        dialog._name_edit.setText("Graph Recipe")
        steps = dialog._steps
        grind_index = next(index for index, step in enumerate(steps) if step["action"] == "Grind")
        for index, checkbox in dialog._editable_checks.items():
            checkbox.setChecked(index != grind_index)
        dialog._save()
        return (QDialog.DialogCode.Accepted if dialog.definition is not None
                else QDialog.DialogCode.Rejected)

    monkeypatch.setattr(ComplexActionFinalizeDialog, "exec", accept_finalization)
    try:
        builder._continue_to_parameters()
        assert builder.result() == QDialog.DialogCode.Accepted
        assert config_path.exists()
        saved_config = json.loads(config_path.read_text(encoding="utf-8"))
        assert len(saved_config["complex_actions"]) == 1
        definition = ComplexActionDefinition.from_dict(saved_config["complex_actions"][0])
        assert definition.name == "Graph Recipe"
        for index in range(len(definition.steps)):
            flags = {item.editable for item in definition.parameters if item.step_index == index}
            assert len(flags) == 1
            assert flags == ({False} if definition.steps[index]["action"] == "Grind" else {True})
        refs = {step["action"]: step["params"] for step in definition.steps}
        separate_id = refs["Separate"]["id"]
        assert refs["Grind"]["input"] == f"{separate_id}.Liquid"
        assert refs["NoAction"]["input"] == f"{separate_id}.Solid"
        assert refs["Repeat"]["input"] == f"{separate_id}.Solid"
        assert refs["Repeat"]["restart_at"] == separate_id

        reopened_registry = ComplexActionRegistry()
        assert load_complex_actions_config(reopened_registry, path=config_path) == 1
        reopened_definition = reopened_registry.get("Graph Recipe")
        assert reopened_definition is not None
        assert [item.to_dict() for item in reopened_definition.parameters] == [
            item.to_dict() for item in definition.parameters
        ]

        instance_parameters = build_instance_parameters(reopened_definition)
        use_dialog = ComplexActionUseDialog(
            reopened_definition, initial_parameters=instance_parameters
        )
        assert len([
            button for button in use_dialog.findChildren(QPushButton)
            if button.text() == "Edit parameters…"
        ]) == 3
        relationship_values = {
            label.text() for label in use_dialog.findChildren(QLabel)
            if label.text() in {
                "No input connected", "Separate · Liquid output", "Separate · Solid output",
            }
        }
        assert relationship_values == {
            "No input connected", "Separate · Liquid output", "Separate · Solid output",
        }
        assert all(
            label.focusPolicy() == Qt.FocusPolicy.NoFocus
            for label in use_dialog.findChildren(QLabel)
            if label.text() in relationship_values
        )
        grind_section = next(
            section for section in iter_instance_dialog_sections(reopened_definition)
            if section.action_id == "Grind"
        )
        grind_items = bindings_for_instance_section(use_dialog._bindings, grind_section)
        original_locked_values = [item.value for _index, item in grind_items]
        locked_state = {}

        def inspect_locked_form(form_dialog):
            widget = form_dialog.trackers["duration"]
            locked_state["read_only"] = widget.number_edit.isReadOnly()
            locked_state["unit_disabled"] = not widget.unit_combo.isEnabled()
            return QDialog.DialogCode.Rejected

        from labprogen.ui.schema_fields import SchemaRecordDialog as RealSchemaRecordDialog
        monkeypatch.setattr(RealSchemaRecordDialog, "exec", inspect_locked_form)
        use_dialog._edit_step_parameters(grind_section, grind_items)
        assert locked_state == {"read_only": True, "unit_disabled": True}
        assert [item.value for _index, item in grind_items] == original_locked_values

        no_action_section = next(
            section for section in iter_instance_dialog_sections(reopened_definition)
            if section.action_id == "NoAction"
        )
        no_action_items = bindings_for_instance_section(use_dialog._bindings, no_action_section)

        def edit_through_real_schema_form(form_dialog):
            duration = form_dialog.trackers["duration"]
            duration.number_edit.setText("5")
            form_dialog._accept_value()
            return form_dialog.result()

        monkeypatch.setattr(RealSchemaRecordDialog, "exec", edit_through_real_schema_form)
        use_dialog._edit_step_parameters(no_action_section, no_action_items)
        edited_binding = next(item for _index, item in no_action_items if item.param_key == "duration")
        assert edited_binding.value == "5 min"
        assert use_dialog._accept() is None
        configured_parameters = use_dialog.parameters()

        main_graph = SemanticWorkflowGraph({"flows": [{"flow_id": 1, "steps": []}]})
        members = main_graph.add_complex_action_group(reopened_definition, configured_parameters)
        by_action = {member.action: member for member in members}
        main_graph.sync_presentation_to_protocol()
        saved_protocol = main_graph.protocol
        reopened_graph = SemanticWorkflowGraph(saved_protocol)
        reopened_by_action = {node.action: node for node in reopened_graph.nodes.values()}
        assert reopened_by_action["NoAction"].params["duration"] == "5 min"
        assert reopened_by_action["Grind"].params["duration"] == "30 s"
        assert reopened_by_action["Grind"].params["input"].endswith(".Liquid")
        assert reopened_by_action["NoAction"].params["input"].endswith(".Solid")
        assert reopened_by_action["Repeat"].params["restart_at"] == reopened_by_action["Separate"].semantic_id
        assert reopened_graph.flows[0].component_count == 1
        assert len(saved_protocol["complex_action_groups"]["groups"]) == 1
        assert saved_protocol["graph_layout"]["complex_groups"]
        saved_bindings = [
            ComplexActionParameter.from_dict(item)
            for item in saved_protocol["complex_action_groups"]["groups"][0]["parameters"]
        ]
        for index, step in enumerate(reopened_definition.steps):
            flags = {binding.editable for binding in saved_bindings if binding.step_index == index}
            assert flags == ({False} if step["action"] == "Grind" else {True})
        assert next(
            binding.value for binding in saved_bindings
            if binding.action == "NoAction" and binding.param_key == "duration"
        ) == "5 min"
        from labprogen.linkml.exporter import convert_protocol_to_linkml
        from labprogen.linkml.adapter import convert_linkml_to_protocol
        from labprogen.linkml.validator import validate_linkml_protocol

        linkml_payload = convert_protocol_to_linkml(saved_protocol)
        assert not [
            message for message in validate_linkml_protocol(saved_protocol)
            if message.level == "error"
        ]
        imported_protocol = convert_linkml_to_protocol(linkml_payload)
        roundtrip_graph = SemanticWorkflowGraph(imported_protocol)
        roundtrip_by_action = {node.action: node for node in roundtrip_graph.nodes.values()}
        assert roundtrip_by_action["NoAction"].params["duration"] == "5 min"
        assert roundtrip_by_action["Grind"].params["input"].endswith(".Liquid")
        assert roundtrip_by_action["NoAction"].params["input"].endswith(".Solid")
        assert roundtrip_by_action["Repeat"].params["restart_at"] == roundtrip_by_action["Separate"].semantic_id
        use_dialog.close()
    finally:
        builder.close()


def test_complex_parameter_bindings_exclude_structural_slots_and_normalize_step_editability():
    steps = [{
        "action": "Add",
        "params": {
            "id": "internal", "input": None, "restart_at": None,
            "chemical": [], "add_type": "normal", "open_flame": False,
        },
    }]
    bindings = build_parameter_bindings(steps)
    assert {binding.param_key for binding in bindings} == {"chemical", "add_type", "open_flame"}
    for binding in bindings:
        binding.editable = binding.param_key == "chemical"
    definition = ComplexActionDefinition("Flags", steps, bindings)
    normalized = build_instance_parameters(definition)
    assert {binding.editable for binding in normalized} == {True}

    dialog = ComplexActionFinalizeDialog(steps, registry=ComplexActionRegistry())
    try:
        assert len(dialog._editable_checks) == 1
        checkbox = next(iter(dialog._editable_checks.values()))
        assert checkbox.text() == "Allow parameter editing for this step"
        assert len(dialog._display_edits) == 3
        for index in range(len(dialog._bindings)):
            dialog._display_edits[index].setText(dialog._bindings[index].display_name)
        collected = dialog._collect_bindings()
        assert {binding.editable for binding in collected} == {True}
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        assert all(any(binding.display_name in label for label in labels)
                   for binding in dialog._bindings)
    finally:
        dialog.close()


def test_complex_action_use_edits_one_step_through_the_shared_schema_form(monkeypatch):
    app()
    steps = [{"action": "NoAction", "params": {"id": "step1", "input": None, "duration": "1 min"}}]
    bindings = build_parameter_bindings(steps)
    definition = ComplexActionDefinition("Use form", steps, bindings)
    dialog = ComplexActionUseDialog(definition)
    section = iter_instance_dialog_sections(definition)[0]
    items = bindings_for_instance_section(dialog._bindings, section)
    seen = {}

    class SchemaDialogSpy:
        def __init__(self, class_name, initial, _parent, **kwargs):
            seen["class_name"] = class_name
            seen["initial"] = initial
            seen["hidden_slots"] = kwargs["hidden_slots"]
            self.trackers = {}
            self.value = {**initial, "duration": "2 min"}

        def setWindowTitle(self, title):
            seen["title"] = title

        def exec(self):
            return QDialog.DialogCode.Accepted

        def deleteLater(self):
            return None

    monkeypatch.setattr("labprogen.ui.schema_fields.SchemaRecordDialog", SchemaDialogSpy)
    try:
        dialog._edit_step_parameters(section, items)
        assert seen["class_name"] == "NoAction"
        assert seen["initial"]["duration"] == "1 min"
        assert seen["hidden_slots"] == {"id", "input", "restart_at"}
        assert dialog._bindings[0].value == "2 min"
        assert dialog._parameter_value_labels[0].text() == "2 min"
    finally:
        dialog.close()


def test_action_forms_show_optional_slots_and_entity_forms_reserve_advanced_options():
    app()
    action = SchemaRecordDialog(
        "Grind",
        {"type": "Grind", "duration": "5 min", "until": {"type": "UntilPH", "ph": 7}},
        hidden_slots={"id", "input", "restart_at"},
        relationship_summaries={"input": "No input connected"},
    )
    try:
        assert action.advanced_toggle is None
        assert {"duration", "until"} <= set(action.visible_slots)
        assert {"duration", "until"} <= set(action.trackers)
        assert action.findChild(QLabel, "relationship_input_value").focusPolicy() == Qt.FocusPolicy.NoFocus
        assert "background: #f1f5f9" in action.findChild(QLabel, "relationship_input_value").styleSheet()
    finally:
        action.close()

    conditional = SchemaRecordDialog("NoAction", {"type": "NoAction"})
    try:
        note = conditional.findChild(QLabel, "schema_conditional_requirements")
        assert note is not None
        assert "at least one required option" in note.text()
    finally:
        conditional.close()

    entity_class = "Molecule"
    entity = SchemaRecordDialog(entity_class, {"type": entity_class})
    try:
        assert entity.advanced_toggle is not None
        assert "padding: 4px 8px" in STYLESHEET
        assert entity.advanced_slots
        assert all(not field_config(key, entity_class)["required"] for key in entity.advanced_slots)
        assert {"quantity", "entity_id"} <= set(entity.visible_slots)
        assert "inchi" in entity.advanced_slots
        retained_key = "inchi"
        entity.trackers[retained_key].setText("retained optional value")
        entity.advanced_toggle.setChecked(True)
        app().processEvents()
        entity.advanced_toggle.setChecked(False)
        saved_draft = entity._read()
        assert saved_draft[retained_key] == "retained optional value"
        reopened = SchemaRecordDialog(entity_class, saved_draft)
        try:
            assert not reopened.advanced_toggle.isChecked()
            reopened.advanced_toggle.setChecked(True)
            assert reopened.trackers[retained_key].text() == "retained optional value"
        finally:
            reopened.close()
    finally:
        entity.close()


def test_action_names_are_formatted_without_changing_schema_identifiers():
    assert action_display_name("NoModification") == "NoAction"
    assert action_display_name("NoAction") == "NoAction"
    assert action_display_name("changeTemperature") == "Change Temperature"
    assert action_display_name("changePressure") == "Change Pressure"
    assert action_display_name("continuousAddition") == "Continuous Addition"


def test_action_selector_and_graph_use_the_same_noaction_label_and_repeat_support_color():
    app()
    from labprogen.ui.editor import ActionSelectionDialog

    selector = ActionSelectionDialog()
    try:
        selector_labels = {**selector.btn_elementary, **selector.btn_support}
        assert selector_labels["NoAction"].endswith("NoAction")
        assert "NoModification" not in selector_labels.values()
    finally:
        selector.close()

    graph_dialog = WorkflowGraphDialog({"flows": [{"flow_id": 1, "steps": [
        {"action": "Grind", "params": {"id": "root", "duration": "1 min"}},
        {"action": "ChangeTemperature", "params": {"id": "hold", "input": "root", "temperature": "25 °C"}},
        {"action": "Repeat", "params": {
            "id": "loop", "input": "hold", "restart_at": "root", "amount": "2"
        }},
    ]}]})
    try:
        items = {item.node.action: item for item in graph_dialog.graph_view.graph_scene.node_items.values()}
        assert items["Repeat"].accent_color() == items["ChangeTemperature"].accent_color()
    finally:
        graph_dialog.close()


def test_repeat_dialog_choices_use_readable_text_without_the_forbidden_character(monkeypatch):
    from labprogen.ui import workflow_graph

    dialog = WorkflowGraphDialog({"flows": [{
        "flow_id": 1,
        "steps": [{"action": "NoAction", "params": {"id": "root", "duration": "1 min"}}],
    }]})
    seen = []

    def choose(_parent, title, prompt, labels, _index, _editable):
        seen.append((title, prompt, list(labels)))
        return labels[0], True

    monkeypatch.setattr(workflow_graph.QInputDialog, "getItem", choose)
    try:
        assert dialog._select_repeat_restart_target() == "root"
        assert [labels for _title, _prompt, labels in seen] == [["Action 1: NoAction"]]
        assert "Restart" in seen[0][1]
        runtime_text = [text for title, prompt, labels in seen for text in [title, prompt, *labels]]
        assert all(chr(0x2013) not in text for text in runtime_text)
    finally:
        dialog.close()


def test_observable_record_dialog_sizes_to_its_small_form():
    application = app()
    dialog = SchemaRecordDialog("Observable", {"type": "UntilPH", "ph": 7})
    try:
        dialog.show()
        application.processEvents()
        assert dialog.width() < 700
        assert dialog.height() < 500
        assert dialog.trackers
    finally:
        dialog.close()


def test_procedure_guide_is_an_overlay_and_does_not_resize_the_graph():
    from labprogen.ui.editor import Editor

    application = app()
    editor = Editor(primary_graph_mode=True)
    editor.container.resize(1000, 720)
    editor.container.show()
    application.processEvents()
    graph_dialog = editor.workflow_graph_editor
    before = graph_dialog.graph_view.geometry()
    assert graph_dialog.canvas_layout.indexOf(editor.procedure_guide_popup) == -1
    assert editor.procedure_guide_popup.parentWidget() is graph_dialog.canvas_frame

    QTest.mouseMove(editor.procedure_guide_btn, editor.procedure_guide_btn.rect().center())
    application.processEvents()
    assert editor.procedure_guide_popup.isVisible()
    assert graph_dialog.graph_view.geometry() == before
    QTest.mouseMove(editor.procedure_guide_popup, editor.procedure_guide_popup.rect().center())
    QTest.qWait(250)
    assert editor.procedure_guide_popup.isVisible()
    assert graph_dialog.graph_view.geometry() == before
    QTest.mouseMove(graph_dialog.graph_view.viewport(), graph_dialog.graph_view.viewport().rect().bottomLeft())
    QTest.qWait(250)
    assert not editor.procedure_guide_popup.isVisible()
    editor._procedure_guide_pinned = False
    editor._hide_procedure_guide_popup()
    application.processEvents()
    assert graph_dialog.graph_view.geometry() == before
    editor.container.close()
