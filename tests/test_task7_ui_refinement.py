"""Task 7 graph routing, internal references, and form presentation checks."""

from PySide6.QtCore import QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from labprogen.app import STYLESHEET
from labprogen.ui.schema_fields import SchemaRecordDialog
from labprogen.ui.workflow_graph import (
    GraphConnectionItem,
    GraphNodeItem,
    SemanticWorkflowGraph,
    WorkflowGraphDialog,
    WorkflowGraphScene,
)


def app():
    application = QApplication.instance() or QApplication([])
    application.setStyleSheet(STYLESHEET)
    return application


def step(action, semantic_id, *, input_ref=None, params=None):
    values = {"id": semantic_id, **(params or {})}
    if input_ref is not None:
        values["input"] = input_ref
    return {"action": action, "params": values}


def protocol(*steps):
    return {
        "protocol_name": "Task 7 UI",
        "flows": [{"flow_id": 1, "steps": list(steps)}],
    }


def action_by_ref(graph, semantic_id):
    return next(node for node in graph.nodes.values() if node.semantic_id == semantic_id)


def test_graph_routes_around_intermediate_cards_and_recalculates_after_move():
    application = app()
    graph = SemanticWorkflowGraph(protocol(
        step("NoAction", "private-source-id"),
        step("Grind", "private-target-id", input_ref="private-source-id"),
        step("Sieve", "private-obstacle-id", input_ref="private-target-id"),
    ))
    scene = WorkflowGraphScene(graph)
    source = action_by_ref(graph, "private-source-id")
    target = action_by_ref(graph, "private-target-id")
    obstacle = action_by_ref(graph, "private-obstacle-id")
    source_item = scene.node_items[source.key]
    target_item = scene.node_items[target.key]
    obstacle_item = scene.node_items[obstacle.key]

    source_item.setPos(QPointF(0, 0))
    target_item.setPos(QPointF(700, 0))
    obstacle_item.setPos(QPointF(350, -20))
    scene._reroute_edges()

    edge_item = next(
        item for item in scene.edge_items
        if item.edge.source_key == source.key and item.edge.target_key == target.key
    )
    assert isinstance(edge_item, GraphConnectionItem)
    assert len(edge_item._route_points) >= 4
    assert edge_item.zValue() > target_item.zValue()
    obstacle_rect = obstacle_item.sceneBoundingRect().adjusted(-22, -22, 22, 22)
    for first, second in zip(edge_item._route_points, edge_item._route_points[1:]):
        assert first.x() == second.x() or first.y() == second.y()
        assert scene._segment_clear(first, second, [obstacle_rect])
    midpoint = (edge_item._route_points[0] + edge_item._route_points[-1]) / 2
    assert edge_item.shape().contains(midpoint) or edge_item.shape().contains(edge_item.path().pointAtPercent(0.5))

    obstacle_item.setPos(QPointF(350, 400))
    assert len(edge_item._route_points) == 2
    assert graph.nodes[source.key].semantic_id == "private-source-id"
    application.processEvents()


def test_dragging_a_connection_segment_persists_route_without_moving_nodes():
    application = app()
    graph = SemanticWorkflowGraph(protocol(
        step("NoAction", "source", params={"duration": "1 min"}),
        step("Grind", "target", input_ref="source", params={"duration": "30 s"}),
    ))
    scene = WorkflowGraphScene(graph)
    application.processEvents()
    edge_item = next(item for item in scene.edge_items if item.edge.kind == "input")
    before_positions = {key: item.pos() for key, item in scene.node_items.items()}
    edge_item.setSelected(True)
    assert edge_item._segment_handles
    old_route = [QPointF(point) for point in edge_item._route_points]

    assert scene.move_route_segment(
        edge_item,
        edge_item._segment_handles[0].segment_index,
        QPointF(0, 42),
    )

    assert {key: item.pos() for key, item in scene.node_items.items()} == before_positions
    assert graph.route_points(edge_item.edge)
    assert edge_item._route_points[0] == old_route[0]
    assert edge_item._route_points[-1] == old_route[-1]
    assert edge_item._route_points != old_route
    assert all(first.x() == second.x() or first.y() == second.y()
               for first, second in zip(edge_item._route_points, edge_item._route_points[1:]))


def test_mouse_drag_on_visible_connection_segment_changes_route_not_nodes():
    application = app()
    graph = SemanticWorkflowGraph(protocol(
        step("NoAction", "source", params={"duration": "1 min"}),
        step("Grind", "target", input_ref="source", params={"duration": "30 s"}),
    ))
    dialog = WorkflowGraphDialog(graph.protocol)
    dialog.resize(1040, 720)
    dialog.show()
    application.processEvents()
    view = dialog.graph_view
    graph = view.graph_scene.graph
    view.fit_graph()
    application.processEvents()
    edge_item = next(item for item in view.graph_scene.edge_items if item.edge.kind == "input")
    edge_item.setSelected(True)
    application.processEvents()
    assert edge_item._segment_handles, "Selecting the line must expose its direct drag target."
    handle = edge_item._segment_handles[0]
    before_nodes = {key: item.pos() for key, item in view.graph_scene.node_items.items()}
    before_route = [QPointF(point) for point in edge_item._route_points]
    scene_start = handle.mapToScene(handle.path().pointAtPercent(0.5))
    start = view.mapFromScene(scene_start)
    end = view.mapFromScene(scene_start + QPointF(0, 38))

    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(view.viewport(), end, 80)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
    application.processEvents()

    assert {key: item.pos() for key, item in view.graph_scene.node_items.items()} == before_nodes
    assert edge_item._route_points != before_route
    assert graph.route_points(edge_item.edge)
    assert edge_item._route_points[0] == before_route[0]
    assert edge_item._route_points[-1] == before_route[-1]
    assert all(first.x() == second.x() or first.y() == second.y()
               for first, second in zip(edge_item._route_points, edge_item._route_points[1:]))
    view.graph_scene.reset_route(edge_item)
    assert graph.route_points(edge_item.edge) == []
    dialog.close()


def test_mouse_drag_on_vertical_connection_segment_moves_it_sideways():
    application = app()
    graph_data = protocol(
        step("NoAction", "source", params={"duration": "1 min"}),
        step("Grind", "target", input_ref="source", params={"duration": "30 s"}),
    )
    dialog = WorkflowGraphDialog(graph_data)
    dialog.resize(1040, 720)
    dialog.show()
    application.processEvents()
    view = dialog.graph_view
    view.fit_graph()
    application.processEvents()
    scene = view.graph_scene
    graph = scene.graph
    edge_item = next(item for item in scene.edge_items if item.edge.kind == "input")
    source_item = scene.node_items[edge_item.edge.source_key]
    target_item = scene.node_items[edge_item.edge.target_key]
    target_position = source_item.pos() + QPointF(800, 0)
    target_item.setPos(target_position)
    graph.record_node_position(edge_item.edge.target_key, target_position)
    view.fit_graph()
    route_start = scene.edge_routing_point(edge_item.edge, source=True)
    route_end = scene.edge_routing_point(edge_item.edge, source=False)
    lower = max(route_start.y(), route_end.y()) + 160
    vertical_x = (route_start.x() + route_end.x()) / 2
    graph.set_route_points(edge_item.edge, [
        QPointF(vertical_x, route_start.y()),
        QPointF(vertical_x, lower),
        QPointF(route_end.x() - 80, lower),
        QPointF(route_end.x() - 80, route_end.y()),
    ])
    edge_item.update_path()
    edge_item.setSelected(True)
    application.processEvents()
    vertical_handle = next(
        handle for handle in edge_item._segment_handles
        if abs(handle.path().pointAtPercent(0).x() - handle.path().pointAtPercent(1).x()) < 0.5
    )
    before_nodes = {key: item.pos() for key, item in scene.node_items.items()}
    before_route = [QPointF(point) for point in edge_item._route_points]
    scene_start = vertical_handle.mapToScene(vertical_handle.path().pointAtPercent(0.5))
    start = view.mapFromScene(scene_start)
    end = view.mapFromScene(scene_start + QPointF(34, 0))
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(view.viewport(), end, 80)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
    application.processEvents()

    assert {key: item.pos() for key, item in scene.node_items.items()} == before_nodes
    assert edge_item._route_points != before_route
    assert graph.route_points(edge_item.edge)
    assert edge_item._route_points[0] == before_route[0]
    assert edge_item._route_points[-1] == before_route[-1]
    assert all(first.x() == second.x() or first.y() == second.y()
               for first, second in zip(edge_item._route_points, edge_item._route_points[1:]))
    dialog.close()


def test_action_ids_are_not_in_graph_cards_and_stay_stable_when_edited_or_moved():
    application = app()
    graph = SemanticWorkflowGraph(protocol(
        step("NoAction", "internal-root"),
        step("Grind", "internal-step", input_ref="internal-root", params={"duration": "1 min"}),
    ))
    scene = WorkflowGraphScene(graph)
    node = action_by_ref(graph, "internal-step")
    item = scene.node_items[node.key]

    assert "internal-step" not in item.toolTip()
    assert "internal-step" not in item.node.action
    assert "internal-step" not in item.port_label_items["input"].text()
    graph.update_action_params(node.key, {"duration": "3 min"})
    item.setPos(QPointF(825, 210))

    assert graph.nodes[node.key].semantic_id == "internal-step"
    assert graph.nodes[node.key].params["input"] == "internal-root"
    assert graph.presentation_state["positions"][node.key] == [825.0, 210.0]
    application.processEvents()


def test_relationship_summaries_are_readable_and_repeat_restart_stays_distinct():
    app()
    graph = SemanticWorkflowGraph(protocol(
        step("NoAction", "hidden-one"),
        step("Separate", "hidden-split", input_ref="hidden-one", params={"method": {"type": "Filtration"}}),
        step("Grind", "hidden-consumer", input_ref="hidden-split.Solid"),
        step("Repeat", "hidden-repeat", input_ref="hidden-consumer", params={"restart_at": "hidden-one", "amount": 2}),
        step("Sieve", "hidden-orphan", params={"input": None}),
    ))
    consumer = action_by_ref(graph, "hidden-consumer")
    repeat = action_by_ref(graph, "hidden-repeat")
    orphan = action_by_ref(graph, "hidden-orphan")

    assert consumer.input_summary == "Separate · Solid output"
    assert repeat.input_summary == "Grind action"
    assert repeat.restart_summary == "NoAction action"
    assert orphan.input_summary == "No input connected"

    scene = WorkflowGraphScene(graph)
    repeat_card = scene.node_items[repeat.key]
    assert "hidden-repeat" not in repeat_card.toolTip()
    assert "Input: Grind action" in repeat_card.toolTip()
    assert "Restart target: NoAction action" in repeat_card.toolTip()

    form = SchemaRecordDialog(
        "Repeat",
        {
            "type": "Repeat",
            "id": "private-repeat",
            "input": "private-consumer",
            "restart_at": "private-root",
            "amount": 2,
        },
        hidden_slots={"id", "input", "restart_at"},
        relationship_summaries={
            "input": "Grind action", "restart_at": "NoAction action"
        },
    )
    app().processEvents()
    assert form.findChild(QLabel, "relationship_input_value").text() == "Grind action"
    assert form.findChild(QLabel, "relationship_restart_at_value").text() == "NoAction action"
    assert not {"id", "input", "restart_at"}.intersection(form.trackers)
    form.close()


def test_action_form_hides_internal_references_and_preserves_optional_values():
    application = app()
    dialog = SchemaRecordDialog(
        "Grind",
        {"type": "Grind", "id": "private-id", "input": "private-source", "duration": "5 min"},
        hidden_slots={"id", "input", "restart_at"},
        relationship_summaries={"input": "NoAction action"},
    )
    dialog.show()
    application.processEvents()

    assert "id" not in dialog.trackers
    assert "input" not in dialog.trackers
    assert dialog.advanced_toggle is None
    assert "duration" in dialog.visible_slots
    assert "duration" in dialog.trackers
    relation = dialog.findChild(QLabel, "relationship_input_value")
    assert relation.text() == "NoAction action"
    assert relation.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert dialog._read()["duration"] == "5 min"
    assert dialog._read()["id"] == "private-id"
    assert dialog._read()["input"] == "private-source"

    assert dialog._read()["duration"] == "5 min"
    available = dialog.screen().availableGeometry()
    assert dialog.width() <= available.width()
    assert dialog.height() <= available.height()
    dialog.close()


def test_adaptive_form_clamps_large_schema_dialog_to_screen_and_keeps_scroll_area():
    application = app()
    dialog = SchemaRecordDialog(
        "PorousMaterial",
        {"type": "PorousMaterial", "name": "Example", "formula": "SiO2"},
    )
    application.processEvents()
    if dialog.advanced_toggle is not None:
        dialog.advanced_toggle.setChecked(True)
        application.processEvents()
    available = dialog.screen().availableGeometry()
    assert dialog.width() <= available.width()
    assert dialog.height() <= available.height()
    assert dialog.scroll.widgetResizable()
    assert dialog.styleSheet() == ""
    assert "background-color: #6b4cff" in application.styleSheet()
    dialog.close()


def test_graph_has_no_flow_selector_and_adds_actions_to_the_current_procedure():
    application = app()
    source = {
        "protocol_name": "Two flows",
        "flows": [
            {"flow_id": "mix", "steps": [step("NoAction", "a")]},
            {"flow_id": "heat", "steps": [step("Grind", "b")]},
        ],
    }
    dialog = WorkflowGraphDialog(source)
    application.processEvents()

    assert not hasattr(dialog, "flow_selector")
    assert len(dialog.graph.flows) == 1
    assert dialog.graph.flows[0].component_count == 2
    added = dialog.graph.add_action_node("NoAction", {"duration": "1 min"})
    assert added.flow_index == 0
    assert dialog.graph.protocol["flows"][0]["steps"][-1]["params"]["id"] == added.semantic_id
    dialog.close()


def test_original_canvas_toggles_stay_inside_view_border_and_preserve_theme():
    application = app()
    from labprogen.ui.editor import Editor

    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(protocol(step("NoAction", "hidden-id")))
    editor.container.resize(1100, 760)
    editor.container.show()
    application.processEvents()
    canvas = editor.workflow_graph_editor.canvas_frame
    for widget in (
        editor.support_toggle_btn,
        editor.complex_toggle_btn,
        editor.procedure_guide_btn,
    ):
        origin = widget.mapTo(canvas, widget.rect().topLeft())
        assert origin.x() >= 0 and origin.y() >= 0
        assert origin.x() + widget.width() < canvas.width()
        assert origin.y() + widget.height() < canvas.height()
    assert "background-color: #6b4cff" in application.styleSheet()
    editor.container.close()


def test_graph_has_no_permanent_instruction_banner():
    application = app()
    dialog = WorkflowGraphDialog(protocol(step("NoAction", "hidden-id")))
    application.processEvents()
    assert dialog._status_text() == ""
    assert not dialog.status_label.isVisible()
    assert dialog.canvas_toolbar.parentWidget() is dialog.canvas_frame
    assert dialog.graph_view.parentWidget() is dialog.canvas_frame
    dialog.close()
