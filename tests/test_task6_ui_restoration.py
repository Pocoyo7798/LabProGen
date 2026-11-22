"""Regressions for restoring the original editor controls around the graph UI."""

from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QSignalSpy

from labprogen.app import STYLESHEET
from labprogen.complex.actions import SUPPORT_ACTIONS
from labprogen.ui.editor import Editor
from labprogen.ui.workflow_graph import WorkflowGraphDialog


def app():
    application = QApplication.instance() or QApplication([])
    application.setStyleSheet(STYLESHEET)
    return application


def step(action, semantic_id, *, input_ref=None, params=None):
    values = {"id": semantic_id, **(params or {})}
    if input_ref is not None:
        values["input"] = input_ref
    return {"action": action, "params": values}


def protocol(*flows):
    return {
        "protocol_name": "UI restoration",
        "flows": [
            {"flow_id": index, "type": "horizontal", "steps": steps}
            for index, steps in enumerate(flows, start=1)
        ],
    }


def test_primary_graph_restores_original_toolbar_and_canvas_controls():
    application = app()
    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(protocol([step("NoAction", "a")]))
    editor.container.resize(1100, 760)
    editor.container.show()
    application.processEvents()

    graph_view = editor.workflow_graph_editor.graph_view
    assert editor.add_action_btn.isVisible()
    assert not editor.add_chemical_btn.isVisible()
    assert not editor.graph_preview_btn.isVisible()
    assert editor.add_action_btn.text() == "+ Add Action"
    assert "background-color: #6b4cff" in application.styleSheet()
    assert editor.overlay_widget.parentWidget() is editor.workflow_graph_editor.canvas_toolbar
    assert editor.procedure_guide_btn.isVisible()
    assert editor.support_toggle_btn.isVisible()
    assert editor.complex_toggle_btn.isVisible()
    assert editor.zoom_controls_widget.parentWidget() is editor.workflow_graph_editor.canvas_footer
    assert editor.overlay_widget.x() > editor.workflow_graph_editor.canvas_toolbar.width() // 2

    dialog = editor.workflow_graph_editor
    assert not hasattr(dialog, "flow_selector")
    assert not dialog.edit_action_btn.isVisible()
    assert not dialog.set_restart_btn.isVisible()
    assert not dialog.delete_actions_btn.isVisible()
    assert not dialog.group_actions_btn.isVisible()
    assert not dialog.edit_group_btn.isVisible()
    assert not dialog.ungroup_btn.isVisible()
    editor.container.close()


def test_support_toggle_hides_cards_without_changing_semantic_connections():
    application = app()
    support_action = "ChangeTemperature"
    assert support_action in SUPPORT_ACTIONS
    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(
        protocol([
            step("NoAction", "a"),
            step(support_action, "support", input_ref="a"),
            step("Grind", "b", input_ref="support"),
        ])
    )
    scene = editor.workflow_graph_editor.graph_view.graph_scene
    support = next(item for item in scene.node_items.values() if item.node.action == support_action)
    original_edges = list(scene.graph.edges)

    editor.support_toggle_btn.setChecked(False)
    application.processEvents()
    assert not support.isVisible()
    assert scene.graph.edges == original_edges
    assert scene.graph.presentation_state["view"]["support_actions_visible"] is False

    editor.support_toggle_btn.setChecked(True)
    application.processEvents()
    assert support.isVisible()
    assert scene.graph.edges == original_edges
    assert len(scene.edge_items) == len(original_edges)
    editor.container.close()


def test_graph_guide_describes_branches_outputs_and_disconnected_components():
    application = app()
    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(
        protocol([
            step("NoAction", "a"),
            step("Separate", "split", input_ref="a", params={"method": {"type": "Filtration"}}),
            step("Grind", "solid", input_ref="split.Solid", params={"duration": "1 min"}),
            step("Sieve", "liquid", input_ref="split.Liquid", params={"duration": "2 min"}),
            step("NoAction", "orphan", params={"duration": "1 min"}),
        ])
    )

    guide = editor.collect_procedure_guide_steps()
    assert guide[2]["workflow_input"] == "split.Solid"
    assert guide[3]["workflow_input"] == "split.Liquid"
    assert guide[4]["workflow_disconnected"] is True
    text = editor.procedure_guide_label.text()
    assert "Connected from Separate · Solid output" in text
    assert "Connected from Separate · Liquid output" in text
    assert "split.Solid" not in text and "split.Liquid" not in text
    assert "disconnected component in the same source flow" in text
    assert "Named outputs: Solid and Liquid" in text
    editor.container.close()


def test_complex_visibility_toggle_changes_only_graph_presentation():
    application = app()
    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(
        protocol([step("NoAction", "a"), step("Grind", "b", input_ref="a")])
    )
    graph = editor.workflow_graph_editor.graph
    keys = list(graph.nodes)
    group_id = graph.group_actions(keys, "Visual test")
    editor.workflow_graph_editor._refresh_graph()
    semantic_edges = list(graph.edges)

    editor.complex_toggle_btn.setChecked(True)
    application.processEvents()
    assert graph.is_group_collapsed(group_id)
    assert graph.edges == semantic_edges
    assert editor.complex_toggle_btn.text() == "Complex actions collapsed"

    editor.complex_toggle_btn.setChecked(False)
    application.processEvents()
    assert not graph.is_group_collapsed(group_id)
    assert graph.edges == semantic_edges
    editor.container.close()


def test_graph_ports_have_large_hit_targets_and_show_validation_feedback():
    application = app()
    dialog = WorkflowGraphDialog(
        protocol([
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
            step("Sieve", "c", input_ref="b"),
        step("NoAction", "d", params={"duration": "1 min", "input": None}),
        ])
    )
    scene = dialog.graph_view.graph_scene
    items = {item.node.semantic_id: item for item in scene.node_items.values()}
    assert items["a"].output_ports[None].rect().width() >= 24
    assert items["b"].input_port.rect().width() >= 24

    scene._connection_source = (items["a"].node.key, None, "input")
    scene._connection_source_port = items["a"].output_ports[None]
    scene._update_connection_target(items["b"].input_port.scenePos())
    assert scene._connection_target_valid is False
    scene._update_connection_target(items["d"].input_port.scenePos())
    assert scene._connection_target_valid is True

    scene._connection_source = (items["b"].node.key, None, "input")
    scene._connection_source_port = items["b"].output_ports[None]
    scene._update_connection_target(items["a"].input_port.scenePos())
    assert scene._connection_target_valid is False
    dialog.close()


def test_invalid_connection_popup_is_contextual_and_only_appears_after_drop():
    application = app()
    dialog = WorkflowGraphDialog(protocol([
        step("NoAction", "a"),
        step("Grind", "b", input_ref="a"),
    ]))
    scene = dialog.graph_view.graph_scene
    items = {item.node.semantic_id: item for item in scene.node_items.values()}
    rejected = QSignalSpy(scene.operation_rejected)

    scene._connection_source = (items["b"].node.key, None, "input")
    scene._connection_source_port = items["b"].output_ports[None]
    scene._update_connection_target(items["a"].input_port.scenePos())
    assert scene._connection_target_valid is False
    assert rejected.count() == 0

    scene._connection_release_position = items["a"].input_port.scenePos()
    scene._finish_port_connection(items["a"].input_port)
    application.processEvents()
    assert rejected.count() == 1
    popup = dialog._active_error_popup
    assert popup is not None and popup.isVisible()
    assert "Grind" in popup.text() and "NoAction" in popup.text()
    assert "cycle" in popup.text()
    popup.close()
    dialog.close()


def test_action_context_menu_offers_repeat_restart_and_delete():
    application = app()
    dialog = WorkflowGraphDialog(
        protocol([
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
            step("Repeat", "repeat", input_ref="b", params={"amount": 2, "restart_at": "a"}),
        ])
    )
    repeat = next(item for item in dialog.graph_view.graph_scene.node_items.values()
                  if item.node.action == "Repeat")
    menu, _actions = repeat.build_context_menu(dialog.graph_view.graph_scene)
    labels = [action.text() for action in menu.actions()]
    assert "Set restart target…" in labels
    assert "Delete action" in labels
    menu.deleteLater()
    dialog.close()
