"""Semantic graph projection, connection editing, and presentation state."""

import copy
import json

import pytest
from PySide6.QtGui import QImage, QPainter
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt

from labprogen.ui.workflow_graph import (
    SemanticWorkflowGraph,
    WorkflowGraphDialog,
    WorkflowGraphScene,
)
from labprogen.linkml.exporter import convert_protocol_to_linkml
from labprogen.linkml.adapter import convert_linkml_to_protocol
from labprogen.linkml.validator import validate_linkml_protocol


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


OUTPUTS = {
    "Filtration": ("Solid", "Liquid"),
    "Centrifugation": ("Solid", "Liquid"),
    "Sieving": ("Undersize", "Intermediate fraction", "Oversize"),
    "Decantation": ("Organic", "Aqueous"),
    "Evacuation": ("Solid", "Liquid", "Gas"),
}


def step(action, semantic_id, *, input_ref=None, params=None, **metadata):
    values = {"id": semantic_id, **(params or {})}
    if input_ref is not None:
        values["input"] = input_ref
    return {
        "action": action,
        "params": values,
        **metadata,
    }


def protocol(*flows):
    return {
        "protocol_name": "Graph test",
        "flows": [
            {"flow_id": index, "type": "horizontal", "steps": steps}
            for index, steps in enumerate(flows, 1)
        ],
    }


def test_projection_merges_legacy_canvas_segments_into_one_disconnected_procedure():
    source = protocol(
        [
            step("NoAction", "a"),
            step("Grind", "b", input_ref="missing"),
        ],
        [step("NoAction", "c")],
    )
    source["graph_layout"] = {
        "version": 1,
        "positions": {"flow:0:step:0": [100.0, 120.0], "flow:1:step:0": [510.0, 420.0]},
        "view": {},
        "complex_groups": {},
    }
    graph = SemanticWorkflowGraph(source)

    assert len(graph.flows) == 1
    assert graph.flows[0].component_count == 3
    assert [node.semantic_id for node in graph.nodes.values()] == ["a", "b", "c"]
    assert graph.protocol["flows"][0]["steps"][2]["params"]["input"] is None
    assert not graph.edges
    assert any("Merged 2 legacy canvas segments" in warning for warning in graph.warnings)
    assert any("3 disconnected graph components" in warning for warning in graph.warnings)
    assert graph.protocol["graph_layout"]["positions"] == {
        "flow:0:step:0": [100.0, 120.0],
        "flow:0:step:2": [510.0, 420.0],
    }
    assert len(source["flows"]) == 2
    assert source["flows"][1]["steps"][0]["params"]["id"] == "c"
    assert graph.protocol["graph_layout"]["legacy_flow_segments"][1]["step_range"] == [2, 3]


def test_legacy_segment_id_collisions_and_explicit_cross_segment_input_are_migrated():
    source = protocol(
        [step("NoAction", "same", params={"duration": "1 min"})],
        [
            step("NoAction", "same", params={"duration": "2 min"}),
            step("Grind", "consumer", input_ref="same", params={"duration": "1 min"}),
        ],
    )
    graph = SemanticWorkflowGraph(source)

    assert len(graph.flows) == 1
    assert len({node.semantic_id for node in graph.nodes.values()}) == 3
    assert graph.protocol["flows"][0]["steps"][1]["params"]["id"] == "a1"
    assert graph.protocol["flows"][0]["steps"][2]["params"]["input"] == "a1"
    assert [(graph.nodes[edge.source_key].semantic_id, graph.nodes[edge.target_key].semantic_id)
            for edge in graph.edges if edge.kind == "input"] == [("a1", "consumer")]
    assert "made unique" in " ".join(graph.warnings)
    linkml = convert_protocol_to_linkml(graph.protocol)
    assert len(linkml["activities"]) == 1
    assert len(linkml["activities"][0]["laboratory_actions"]) == 3
    assert not [message for message in validate_linkml_protocol(graph.protocol) if message.level == "error"]
    assert convert_protocol_to_linkml(convert_linkml_to_protocol(linkml))["activities"] == linkml["activities"]


def test_legacy_segment_boundaries_do_not_invent_edges_and_repeat_references_survive():
    graph = SemanticWorkflowGraph(
        protocol(
            [step("NoAction", "start"), step("NoAction", "inside", input_ref="start")],
            [step("Repeat", "again", input_ref="inside", params={"restart_at": "start"})],
        )
    )
    by_id = {node.semantic_id: node for node in graph.nodes.values()}

    assert len(graph.flows) == 1
    assert by_id["again"].params["input"] == "inside"
    assert by_id["again"].params["restart_at"] == "start"
    assert {(graph.nodes[edge.source_key].semantic_id, graph.nodes[edge.target_key].semantic_id, edge.kind)
            for edge in graph.edges} == {
                ("start", "inside", "input"),
                ("inside", "again", "input"),
                ("again", "start", "restart_at"),
            }


def test_legacy_merge_keeps_chemical_preparation_procedures_separate():
    nested_step = step("NoAction", "prep", params={"duration": "5 min"}, block_id=91)
    source = protocol(
        [step("NoAction", "main-a")],
        [nested_step],
        [step("Grind", "main-b", params={"duration": "1 min"})],
    )
    source["flows"][1]["chemical_block_id"] = 91
    graph = SemanticWorkflowGraph(source)

    assert len(graph.flows) == 2
    assert [node.semantic_id for node in graph.nodes.values()] == ["main-a", "main-b", "prep"]
    assert graph.protocol["flows"][0]["steps"][1]["params"]["input"] is None
    assert graph.protocol["flows"][1]["chemical_block_id"] == 91
    assert graph.protocol["flows"][1]["steps"][0]["params"]["id"] == "prep"
    assert graph.nodes["flow:1:step:0"].original_step["block_id"] == 91


def test_primary_editor_saves_legacy_segments_as_one_procedure_and_reopens_them(app):
    from labprogen.ui.editor import Editor

    source = protocol(
        [step("NoAction", "first", params={"duration": "1 min"})],
        [step("Grind", "independent", params={"duration": "1 min"})],
    )
    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(source)
    saved = editor.generate_protocol_output(show_feedback=False)
    reopened = Editor(primary_graph_mode=True)
    reopened.load_protocol_data(saved)
    graph = reopened.workflow_graph_editor.graph
    output = convert_protocol_to_linkml(saved)

    assert len(saved["flows"]) == 1
    assert len(saved["flows"][0]["steps"]) == 2
    assert saved["flows"][0]["steps"][1]["params"]["input"] is None
    assert len(graph.flows) == 1
    assert graph.flows[0].component_count == 2
    assert not graph.edges
    assert len(output["activities"]) == 1
    assert len(output["activities"][0]["laboratory_actions"]) == 2
    assert not [message for message in validate_linkml_protocol(saved) if message.level == "error"]
    editor.container.close()
    reopened.container.close()


@pytest.mark.parametrize(("method", "outputs"), OUTPUTS.items())
def test_separate_output_ports_follow_schema_annotations(app, method, outputs):
    method_params = {"size_range": "1 mm"} if method == "Sieving" else {}
    graph = SemanticWorkflowGraph(
        protocol([step("Separate", "separate", params={"method": {"type": method, **method_params}})])
    )
    node = next(iter(graph.nodes.values()))
    scene = WorkflowGraphScene(graph)
    item = scene.node_items[node.key]

    assert node.output_names == outputs
    assert tuple(item.output_ports) == outputs
    assert len({port.pos().y() for port in item.output_ports.values()}) == len(outputs)
    for output in outputs:
        label = item.port_label_items[f"output:{output}"]
        assert label.pos().x() >= 0
        assert label.pos().x() + label.boundingRect().width() < item.width
        assert label.pos().y() + label.boundingRect().height() < item.height


def test_action_nodes_have_readable_input_output_and_repeat_port_labels(app):
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "source"),
                step("Separate", "split", input_ref="source", params={"method": {"type": "Filtration"}}),
                step("Repeat", "again", input_ref="split.Solid", restart_at="source"),
            ]
        )
    )
    scene = WorkflowGraphScene(graph)
    items_by_action = {
        item.node.action: set(item.port_label_items)
        for item in scene.node_items.values()
    }

    assert "input" in items_by_action["NoAction"]
    assert "output:default" in items_by_action["NoAction"]
    assert {"output:Solid", "output:Liquid"} <= items_by_action["Separate"]
    assert {"input", "output:default", "restart_at"} <= items_by_action["Repeat"]
    repeat = next(item for item in scene.node_items.values() if item.node.action == "Repeat")
    assert repeat.restart_port.pos().y() < repeat.input_port.pos().y()


def test_graph_canvas_renders_a_subtle_grid(app):
    scene = WorkflowGraphScene(SemanticWorkflowGraph({"protocol_name": "Grid", "flows": []}))
    scene.setSceneRect(0, 0, 96, 96)
    image = QImage(96, 96, QImage.Format.Format_ARGB32)
    image.fill(0)
    painter = QPainter(image)
    scene.render(painter, QRectF(0, 0, 96, 96), QRectF(0, 0, 96, 96))
    painter.end()

    assert image.pixelColor(12, 12) != image.pixelColor(24, 12)


def test_selected_connection_is_visually_emphasized(app):
    graph = SemanticWorkflowGraph(
        protocol([step("NoAction", "a"), step("Grind", "b", input_ref="a")])
    )
    scene = WorkflowGraphScene(graph)
    edge = scene.edge_items[0]
    normal_width = edge.pen().widthF()

    edge.setSelected(True)

    assert edge.pen().widthF() > normal_width


def test_connection_waypoints_are_draggable_persisted_and_removed_with_the_edge(app):
    graph = SemanticWorkflowGraph(protocol([
        step("NoAction", "source", params={"duration": "1 min"}),
        step("Grind", "target", input_ref="source", params={"duration": "30 s"}),
    ]))
    scene = WorkflowGraphScene(graph)
    edge_item = scene.edge_items[0]
    route = edge_item._route_points
    midpoint = (route[len(route) // 2 - 1] + route[len(route) // 2]) / 2

    scene.add_route_point(edge_item, midpoint)
    route_points = graph.route_points(edge_item.edge)
    assert len(route_points) == 1
    edge_item.setSelected(True)
    assert len(edge_item._route_handles) == 1

    moved_bend = route_points[0] + QPointF(0, 110)
    edge_item._route_handles[0].setPos(moved_bend)
    assert graph.route_points(edge_item.edge) == [moved_bend]

    saved_bend = QPointF(moved_bend)
    source_item = scene.node_items[edge_item.edge.source_key]
    source_item.setPos(source_item.pos() + QPointF(-50, 70))
    scene.update_edges_for(source_item)
    assert graph.route_points(edge_item.edge) == [saved_bend]

    graph.sync_presentation_to_protocol()
    reopened = SemanticWorkflowGraph(graph.protocol)
    assert reopened.route_points(reopened.edges[0]) == [saved_bend]
    assert "graph_layout" not in convert_protocol_to_linkml(graph.protocol)

    scene.disconnect_edge(edge_item)
    assert graph.presentation_state["edge_routes"] == {}


def _drag_connection_segment(app, dialog, edge_item, orientation, scene_delta):
    view = dialog.graph_view
    edge_item.setSelected(True)
    app.processEvents()

    def endpoints(handle):
        return handle.path().pointAtPercent(0.0), handle.path().pointAtPercent(1.0)

    handle = next(
        handle for handle in edge_item._segment_handles
        if (
            abs(endpoints(handle)[0].y() - endpoints(handle)[1].y()) < 0.5
            if orientation == "horizontal"
            else abs(endpoints(handle)[0].x() - endpoints(handle)[1].x()) < 0.5
        )
    )
    midpoint = handle.path().pointAtPercent(0.5)
    view.centerOn(midpoint)
    app.processEvents()
    start = view.mapFromScene(midpoint)
    finish = view.mapFromScene(midpoint + scene_delta)
    assert view.viewport().rect().contains(start)
    assert view.viewport().rect().contains(finish)

    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view.viewport(), finish, 50)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=finish)
    app.processEvents()
    return edge_item


def _assert_connection_ports_stay_anchored(scene, edge_item):
    route = edge_item._route_points
    assert route[0] == scene.edge_endpoint(edge_item.edge, source=True)
    assert route[-1] == scene.edge_endpoint(edge_item.edge, source=False)


def test_horizontal_connection_segment_drags_up_and_down_and_persists(app):
    dialog = WorkflowGraphDialog(
        protocol([step("NoAction", "source"), step("Grind", "target", input_ref="source")])
    )
    dialog.resize(1100, 800)
    dialog.show()
    app.processEvents()
    scene = dialog.graph_view.graph_scene
    edge = scene.edge_items[0]
    source = next(item for item in scene.node_items.values() if item.node.semantic_id == "source")
    target = next(item for item in scene.node_items.values() if item.node.semantic_id == "target")
    source.setPos(QPointF(100, 200))
    target.setPos(QPointF(700, 200))
    app.processEvents()
    edge = scene.edge_items[0]
    before_positions = {key: QPointF(item.pos()) for key, item in scene.node_items.items()}
    before_edges = copy.deepcopy(scene.graph.edges)
    original_y = edge._route_points[0].y()

    _drag_connection_segment(app, dialog, edge, "horizontal", QPointF(0, -40))
    route_after_up = scene.graph.route_points(edge.edge)
    assert route_after_up
    upper_y = route_after_up[0].y()
    assert upper_y < original_y
    assert {key: item.pos() for key, item in scene.node_items.items()} == before_positions
    assert scene.graph.edges == before_edges
    _assert_connection_ports_stay_anchored(scene, edge)

    _drag_connection_segment(app, dialog, edge, "horizontal", QPointF(0, 80))
    route_after_down = scene.graph.route_points(edge.edge)
    assert route_after_down[0].y() > upper_y
    assert {key: item.pos() for key, item in scene.node_items.items()} == before_positions
    _assert_connection_ports_stay_anchored(scene, edge)

    scene.graph.sync_presentation_to_protocol()
    saved_protocol = copy.deepcopy(scene.graph.protocol)
    reopened = SemanticWorkflowGraph(saved_protocol)
    assert reopened.route_points(reopened.edges[0]) == route_after_down
    reopened_dialog = WorkflowGraphDialog(saved_protocol)
    try:
        reopened_edge = reopened_dialog.graph_view.graph_scene.edge_items[0]
        assert reopened_dialog.graph.route_points(reopened_edge.edge) == route_after_down
        reopened_dialog.graph_view.graph_scene.reset_route(reopened_edge)
        assert reopened_dialog.graph.route_points(reopened_edge.edge) == []
        assert len(reopened_edge._route_points) == 2
    finally:
        reopened_dialog.close()
        dialog.close()


def test_vertical_connection_segment_drags_left_and_right_and_persists(app):
    dialog = WorkflowGraphDialog(
        protocol([step("NoAction", "source"), step("Grind", "target", input_ref="source")])
    )
    dialog.resize(1100, 800)
    dialog.show()
    app.processEvents()
    scene = dialog.graph_view.graph_scene
    source = next(item for item in scene.node_items.values() if item.node.semantic_id == "source")
    target = next(item for item in scene.node_items.values() if item.node.semantic_id == "target")
    source.setPos(QPointF(100, 100))
    target.setPos(QPointF(source.pos().x() + source.width + 44, 600))
    app.processEvents()
    edge = scene.edge_items[0]
    before_positions = {key: QPointF(item.pos()) for key, item in scene.node_items.items()}
    before_edges = copy.deepcopy(scene.graph.edges)
    original_x = edge._route_points[1].x()

    _drag_connection_segment(app, dialog, edge, "vertical", QPointF(-12, 0))
    route_after_left = scene.graph.route_points(edge.edge)
    assert route_after_left
    left_x = route_after_left[0].x()
    assert left_x < original_x
    assert {key: item.pos() for key, item in scene.node_items.items()} == before_positions
    assert scene.graph.edges == before_edges
    _assert_connection_ports_stay_anchored(scene, edge)

    _drag_connection_segment(app, dialog, edge, "vertical", QPointF(24, 0))
    route_after_right = scene.graph.route_points(edge.edge)
    assert route_after_right[0].x() > left_x
    assert {key: item.pos() for key, item in scene.node_items.items()} == before_positions
    _assert_connection_ports_stay_anchored(scene, edge)

    scene.graph.sync_presentation_to_protocol()
    saved_protocol = copy.deepcopy(scene.graph.protocol)
    reopened = SemanticWorkflowGraph(saved_protocol)
    assert reopened.route_points(reopened.edges[0]) == route_after_right
    reopened_dialog = WorkflowGraphDialog(saved_protocol)
    try:
        reopened_edge = reopened_dialog.graph_view.graph_scene.edge_items[0]
        assert reopened_dialog.graph.route_points(reopened_edge.edge) == route_after_right
        reopened_dialog.graph_view.graph_scene.reset_route(reopened_edge)
        assert reopened_dialog.graph.route_points(reopened_edge.edge) == []
        assert len(reopened_edge._route_points) == 4
    finally:
        reopened_dialog.close()
        dialog.close()


@pytest.mark.parametrize("zoom", [0.55, 1.0, 1.7])
def test_real_mouse_drag_moves_first_horizontal_segment_of_a_bent_route(app, zoom):
    dialog = WorkflowGraphDialog(
        protocol([step("NoAction", "source"), step("Grind", "target", input_ref="source")])
    )
    dialog.resize(1200, 850)
    dialog.show()
    app.processEvents()
    scene = dialog.graph_view.graph_scene
    source = next(item for item in scene.node_items.values() if item.node.semantic_id == "source")
    target = next(item for item in scene.node_items.values() if item.node.semantic_id == "target")
    source.setPos(QPointF(100, 200))
    target.setPos(QPointF(700, 600))
    app.processEvents()
    edge = scene.edge_items[0]
    route_start = scene.edge_routing_point(edge.edge, source=True)
    route_end = scene.edge_routing_point(edge.edge, source=False)
    scene.graph.set_route_points(edge.edge, [
        QPointF(500, route_start.y()),
        QPointF(500, 500),
        QPointF(route_end.x(), 500),
    ])
    edge.update_path()
    app.processEvents()

    view = dialog.graph_view
    view.resetTransform()
    view.scale(zoom, zoom)
    before_nodes = {key: QPointF(item.pos()) for key, item in scene.node_items.items()}
    before_edges = copy.deepcopy(scene.graph.edges)
    before_path = edge.path()

    def first_horizontal_handle():
        if not edge._segment_handles:
            editable = edge.editable_route_points()
            first, second = next(
                (first, second) for first, second in zip(editable, editable[1:])
                if abs(first.y() - second.y()) < 0.5
            )
            hover_position = (first + second) / 2
            view.centerOn(hover_position)
            app.processEvents()
            approach = view.mapFromScene(hover_position + QPointF(-5, -30))
            assert view.viewport().rect().contains(approach)
            QTest.mouseMove(view.viewport(), approach, 50)
            QTest.mouseMove(view.viewport(), view.mapFromScene(hover_position), 50)
            app.processEvents()
        handles = [
            handle for handle in edge._segment_handles
            if abs(handle.path().pointAtPercent(0).y() - handle.path().pointAtPercent(1).y()) < 0.5
        ]
        assert handles, "The visible horizontal route segment must have a drag target."
        return min(handles, key=lambda handle: min(
            handle.path().pointAtPercent(0).x(), handle.path().pointAtPercent(1).x()
        ))

    def drag(handle, total_scene_delta):
        start_scene = handle.mapToScene(handle.path().pointAtPercent(0.5))
        view.centerOn(start_scene)
        app.processEvents()
        start = view.mapFromScene(start_scene)
        intermediate = view.mapFromScene(start_scene + total_scene_delta * 0.45)
        finish = view.mapFromScene(start_scene + total_scene_delta)
        assert view.viewport().rect().contains(start)
        assert view.viewport().rect().contains(finish)
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(view.viewport(), intermediate, 50)
        app.processEvents()
        during_drag = edge.path()
        QTest.mouseMove(view.viewport(), finish, 50)
        app.processEvents()
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=finish)
        app.processEvents()
        return during_drag

    handle = first_horizontal_handle()
    original_line_y = handle.path().pointAtPercent(0.5).y()
    view.centerOn(handle.mapToScene(handle.path().pointAtPercent(0.5)))
    app.processEvents()
    original_center = view.mapToScene(view.viewport().rect().center())
    during_up = drag(handle, QPointF(0, -48))
    assert during_up != before_path
    after_up_path = edge.path()
    assert after_up_path != before_path
    assert scene.graph.route_points(edge.edge)
    up_horizontal_y = min(
        first.y() for first, second in zip(edge._route_points, edge._route_points[1:])
        if abs(first.y() - second.y()) < 0.5 and abs(first.x() - second.x()) > 40
    )
    assert up_horizontal_y < original_line_y - 25
    assert {key: item.pos() for key, item in scene.node_items.items()} == before_nodes
    assert scene.graph.edges == before_edges
    assert edge._route_points[0] == scene.edge_endpoint(edge.edge, source=True)
    assert edge._route_points[-1] == scene.edge_endpoint(edge.edge, source=False)
    assert (view.mapToScene(view.viewport().rect().center()) - original_center).manhattanLength() < 5

    # Release leaves the route manual; dragging that same horizontal segment
    # down again must continue from its current position rather than a stale index.
    handle_after_up = first_horizontal_handle()
    previous_manual = scene.graph.route_points(edge.edge)
    drag(handle_after_up, QPointF(0, 72))
    down_horizontal_y = min(
        first.y() for first, second in zip(edge._route_points, edge._route_points[1:])
        if abs(first.y() - second.y()) < 0.5 and abs(first.x() - second.x()) > 40
    )
    assert down_horizontal_y > up_horizontal_y
    assert scene.graph.route_points(edge.edge) != previous_manual
    assert {key: item.pos() for key, item in scene.node_items.items()} == before_nodes
    assert scene.graph.edges == before_edges
    assert edge._route_points[0] == scene.edge_endpoint(edge.edge, source=True)
    assert edge._route_points[-1] == scene.edge_endpoint(edge.edge, source=False)
    final_path = edge.path()
    assert final_path != before_path

    scene.graph.sync_presentation_to_protocol()
    saved_protocol = copy.deepcopy(scene.graph.protocol)
    reopened_dialog = WorkflowGraphDialog(saved_protocol)
    try:
        reopened_scene = reopened_dialog.graph_view.graph_scene
        reopened_edge = reopened_scene.edge_items[0]
        assert reopened_scene.graph.route_points(reopened_edge.edge) == scene.graph.route_points(edge.edge)
        assert reopened_edge.path() == final_path
        reopened_scene.reset_route(reopened_edge)
        assert reopened_scene.graph.route_points(reopened_edge.edge) == []
    finally:
        reopened_dialog.close()
        dialog.close()


@pytest.mark.parametrize("delta", [
    QPointF(-4000, 0), QPointF(4000, 0), QPointF(0, -3000), QPointF(0, 3000),
])
def test_long_node_moves_do_not_move_the_viewport(app, delta):
    dialog = WorkflowGraphDialog(protocol([step("NoAction", "movable")]))
    dialog.resize(1000, 700)
    dialog.show()
    app.processEvents()
    view = dialog.graph_view
    scene = view.graph_scene
    item = next(iter(scene.node_items.values()))
    position_before = QPointF(item.pos())
    center_before = view.mapToScene(view.viewport().rect().center())

    scene._node_drag_active = True
    item.setPos(item.pos() + delta)
    during_move = view.mapToScene(view.viewport().rect().center())
    scene._node_drag_active = False
    scene.update_edges_for(item)
    app.processEvents()
    center_after = view.mapToScene(view.viewport().rect().center())

    assert (during_move - center_before).manhattanLength() <= 2
    assert (center_after - center_before).manhattanLength() <= 4
    assert item.pos() == position_before + delta
    dialog.close()


def test_selected_node_changes_the_rendered_visual_state(app):
    graph = SemanticWorkflowGraph(protocol([step("NoAction", "a")]))
    scene = WorkflowGraphScene(graph)
    node = next(iter(scene.node_items.values()))

    def render_scene() -> QImage:
        image = QImage(420, 240, QImage.Format.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        scene.render(painter, QRectF(0, 0, 420, 240), QRectF(0, 0, 420, 240))
        painter.end()
        return image

    before = render_scene()
    node.setSelected(True)
    after = render_scene()
    changed_pixels = sum(
        before.pixel(x, y) != after.pixel(x, y)
        for x in range(before.width())
        for y in range(before.height())
    )

    assert changed_pixels > 0


def test_graph_view_zoom_is_gradual_and_clamped(app):
    dialog = WorkflowGraphDialog(protocol([step("NoAction", "a")]))
    view = dialog.graph_view
    initial = view.transform().m11()

    view.zoom_by(1.02)
    assert view.transform().m11() == pytest.approx(initial * 1.02)

    view.zoom_by(100)
    assert view.transform().m11() <= 5.0
    view.zoom_by(0.0001)
    assert view.transform().m11() >= 0.12
    dialog.close()


def test_graph_view_middle_drag_pans_and_fit_frames_the_workflow(app):
    dialog = WorkflowGraphDialog(protocol([step("NoAction", "a")]))
    view = dialog.graph_view
    dialog.resize(1000, 700)
    dialog.show()
    app.processEvents()
    scene = view.graph_scene
    scene.setSceneRect(QRectF(0, 0, 5000, 4000))
    view.centerOn(2500, 2000)
    app.processEvents()
    before = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
    start = QPoint(view.viewport().width() // 2, view.viewport().height() // 2)
    end = start + QPoint(60, 45)

    QTest.mousePress(view.viewport(), Qt.MouseButton.MiddleButton, pos=start)
    QTest.mouseMove(view.viewport(), end, 50)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.MiddleButton, pos=end)
    app.processEvents()
    after = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
    assert after != before

    view.fit_graph()
    node = next(iter(scene.node_items.values()))
    viewport_center = view.mapFromScene(node.sceneBoundingRect().center())
    assert view.viewport().rect().contains(viewport_center)
    dialog.close()


def test_one_separate_output_can_feed_multiple_actions(app):
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "source"),
                step("Separate", "split", input_ref="source", params={"method": {"type": "Filtration"}}),
                step("Grind", "solid-user", input_ref="split.Solid"),
                step("NoAction", "liquid-user", input_ref="split.Liquid"),
            ]
        )
    )
    source_key = next(key for key, node in graph.nodes.items() if node.semantic_id == "split")
    outgoing = [edge for edge in graph.edges if edge.source_key == source_key]
    scene = WorkflowGraphScene(graph)

    assert len(outgoing) == 2
    assert {edge.output_name for edge in outgoing} == {"Solid", "Liquid"}
    assert set(scene.node_items[source_key].output_ports) == {"Solid", "Liquid"}


@pytest.mark.parametrize(
    ("method", "output"),
    [(method, output) for method, outputs in OUTPUTS.items() for output in outputs],
)
def test_each_declared_separation_output_can_be_referenced(method, output):
    method_params = {"size_range": "1 mm"} if method == "Sieving" else {}
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "source"),
                step("Separate", "split", input_ref="source", params={"method": {"type": method, **method_params}}),
                step("Grind", "consumer", input_ref=f"split.{output}"),
            ]
        )
    )

    assert [(edge.output_name, graph.nodes[edge.target_key].semantic_id) for edge in graph.edges] == [
        (None, "split"),
        (output, "consumer"),
    ]
    assert not graph.nodes[next(key for key, node in graph.nodes.items() if node.semantic_id == "consumer")].diagnostics


def test_the_same_separation_output_can_feed_multiple_consumers():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "source"),
                step("Separate", "split", input_ref="source", params={"method": {"type": "Filtration"}}),
                step("Grind", "consumer-1", input_ref="split.Solid"),
                step("NoAction", "consumer-2", input_ref="split.Solid"),
            ]
        )
    )
    split_key = next(key for key, node in graph.nodes.items() if node.semantic_id == "split")

    assert sum(edge.source_key == split_key and edge.output_name == "Solid" for edge in graph.edges) == 2


def test_graph_can_add_a_new_root_action_without_inventing_a_flow_split():
    graph = SemanticWorkflowGraph({"protocol_name": "Empty", "flows": []})

    node = graph.add_action_node("NoAction", {"duration": "1 min"})

    assert len(graph.flows) == 1
    assert graph.protocol["total_flows"] == 1
    assert graph.protocol["flows"][0]["is_explicit_first"] is True
    assert graph.protocol["flows"][0]["steps"][0]["params"]["id"] == node.semantic_id
    assert graph.protocol["flows"][0]["steps"][0]["params"]["input"] is None
    assert not node.diagnostics


def test_dropping_a_new_action_on_an_existing_node_makes_existing_node_its_input(app):
    graph = SemanticWorkflowGraph(protocol([step("NoAction", "source")]))
    scene = WorkflowGraphScene(graph)
    source = next(iter(scene.node_items.values()))
    added = scene.add_action_node("Grind", {"duration": "1 min"}, source.pos())
    added.setPos(source.pos())  # Simulate the final position after a user drags it.

    assert added.pending_connection
    assert scene.complete_new_node_drop(added, source.pos() + source.boundingRect().center())

    assert graph.protocol["flows"][0]["steps"][1]["params"]["input"] == "source"
    assert not added.pending_connection


def test_dropped_action_on_separate_requires_a_specific_named_output(app):
    graph = SemanticWorkflowGraph(
        protocol([step("Separate", "split", params={"method": {"type": "Filtration"}})])
    )
    scene = WorkflowGraphScene(graph)
    source = next(iter(scene.node_items.values()))
    added = scene.add_action_node("Grind", {"duration": "1 min"}, source.pos())
    added.setPos(source.pos())  # Simulate the final position after a user drags it.
    separate_port = source.output_ports["Liquid"]

    assert scene.complete_new_node_drop(added, source.pos() + source.boundingRect().center()) is False
    assert scene.complete_new_node_drop(added, separate_port.scenePos())

    assert graph.protocol["flows"][0]["steps"][1]["params"]["input"] == "split.Liquid"


def test_connection_api_updates_semantics_and_allows_branching_from_one_output():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "source"),
                step("Separate", "split", input_ref="source", params={"method": {"type": "Filtration"}}),
                step("Grind", "consumer-1", input_ref="source"),
                step("NoAction", "consumer-2", input_ref="source"),
            ]
        )
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    original_flow_count = len(graph.flows)

    graph.connect_actions(keys["split"], keys["consumer-1"], "Solid")
    graph.connect_nodes(keys["split"], keys["consumer-2"], "Solid")

    assert graph.protocol["flows"][0]["steps"][2]["params"]["input"] == "split.Solid"
    assert graph.protocol["flows"][0]["steps"][3]["params"]["input"] == "split.Solid"
    assert len([edge for edge in graph.edges if edge.source_key == keys["split"]]) == 2
    assert len(graph.flows) == original_flow_count


def test_later_continuous_addition_connection_reorders_serialization_without_losing_data():
    source = protocol([
        step("NoAction", "target", params={"duration": "2 min", "input": None}),
        step("ContinuousAddition", "addition", params={
            "chemical": [{"type": "Cell", "passage_number": 3}],
            "continuous_add_type": "Continuous",
            "flow_rate": "1 mL/min",
            "input": None,
        }),
    ])
    source["graph_layout"] = {
        "version": 1,
        "positions": {"flow:0:step:0": [90.0, 130.0], "flow:0:step:1": [640.0, 260.0]},
        "view": {"scale": 1.2, "center": [300.0, 220.0]},
        "complex_groups": {},
    }
    graph = SemanticWorkflowGraph(source)
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    assert graph.validate_connection(keys["addition"], keys["target"]) is None
    graph.connect_actions(keys["addition"], keys["target"])

    steps = graph.protocol["flows"][0]["steps"]
    assert [item["params"]["id"] for item in steps] == ["addition", "target"]
    assert steps[1]["params"]["input"] == "addition"
    assert graph.presentation_state["positions"] == {
        "flow:0:step:0": [640.0, 260.0],
        "flow:0:step:1": [90.0, 130.0],
    }
    assert not [message for message in validate_linkml_protocol(graph.protocol)
                if message.level == "error"]

    exported = convert_protocol_to_linkml(graph.protocol)
    imported = convert_linkml_to_protocol(exported)
    exported_again = convert_protocol_to_linkml(imported)
    assert exported_again["activities"] == exported["activities"]


def test_removing_and_recreating_actions_keeps_ids_and_references_consistent():
    graph = SemanticWorkflowGraph(protocol([
        step("NoAction", "a1", params={"duration": "1 min"}),
        step("Grind", "a2", input_ref="a1", params={"duration": "30 s"}),
    ]))
    original_keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    graph.remove_action_node(original_keys["a1"])
    remaining = graph.nodes[original_keys["a2"]]
    assert remaining.params["input"] is None
    assert not graph.edges

    recreated = graph.add_action_node("NoAction", {"duration": "2 min"})
    assert recreated.semantic_id == "a1"
    assert len({node.semantic_id for node in graph.nodes.values()}) == len(graph.nodes)
    assert remaining.params["input"] is None


def test_action_io_contract_uses_schema_annotations_and_allows_fan_out():
    from labprogen.linkml.loader import load_linkml_schema

    schema = load_linkml_schema()
    assert not schema["slots"]["input"].get("multivalued", False)
    assert "outputs" not in schema["classes"]["ChangePressure"].get("annotations", {})
    graph = SemanticWorkflowGraph(protocol([
        step("ChangePressure", "pressure", params={"pressure": "1 atm"}),
        step("NoAction", "consumer-1", input_ref="pressure", params={"duration": "1 min"}),
        step("Grind", "consumer-2", input_ref="pressure", params={"duration": "30 s"}),
    ]))
    nodes = {node.semantic_id: node for node in graph.nodes.values()}
    assert nodes["pressure"].output_names == (None,)
    assert len([edge for edge in graph.edges if edge.source_key == nodes["pressure"].key]) == 2


def test_connection_replacement_keeps_one_normal_input_per_target():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "a"),
                step("NoAction", "b", input_ref="a"),
                step("Grind", "target", input_ref="b"),
            ]
        )
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    assert "already has an input" in graph.validate_connection(
        keys["a"], keys["target"], replace_existing=False
    )
    graph.connect_actions(keys["a"], keys["target"])

    target_edges = [edge for edge in graph.edges if edge.target_key == keys["target"]]
    assert len(target_edges) == 1
    assert graph.protocol["flows"][0]["steps"][2]["params"]["input"] == "a"


def test_continuous_addition_connection_can_be_removed_recreated_and_rejected_atomically(app):
    graph = SemanticWorkflowGraph(protocol([
        step("NoAction", "root", params={"duration": "1 min", "input": None}),
        step("ContinuousAddition", "addition", params={
            "chemical": [{"type": "Cell", "passage_number": 3}],
            "continuous_add_type": "Continuous",
            "flow_rate": "1 mL/min",
            "input": "root",
        }),
        step("NoAction", "alternate", params={"duration": "30 s", "input": None}),
    ]))
    scene = WorkflowGraphScene(graph)
    by_id = {node.semantic_id: key for key, node in graph.nodes.items()}
    original_protocol = copy.deepcopy(graph.protocol)
    original_edges = list(graph.edges)

    with pytest.raises(ValueError, match="cycle"):
        graph.connect_actions(by_id["addition"], by_id["root"])
    assert graph.protocol == original_protocol
    assert graph.edges == original_edges

    with pytest.raises(ValueError, match="already has an input"):
        scene.connect_nodes(by_id["alternate"], by_id["addition"])
    assert graph.protocol == original_protocol
    assert graph.edges == original_edges

    scene.disconnect_edge(next(item for item in scene.edge_items if item.edge.target_key == by_id["addition"]))
    assert graph.nodes[by_id["addition"]].params["input"] is None
    assert not [edge for edge in graph.edges if edge.target_key == by_id["addition"]]

    by_id = {node.semantic_id: key for key, node in graph.nodes.items()}
    scene.connect_nodes(by_id["alternate"], by_id["addition"])
    assert next(node for node in graph.nodes.values() if node.semantic_id == "addition").params["input"] == "alternate"
    scene.disconnect_edge(next(item for item in scene.edge_items
                               if graph.nodes[item.edge.target_key].semantic_id == "addition"))
    by_id = {node.semantic_id: key for key, node in graph.nodes.items()}
    scene.connect_nodes(by_id["alternate"], by_id["addition"])
    assert len([edge for edge in graph.edges
                if graph.nodes[edge.target_key].semantic_id == "addition"]) == 1


def test_node_and_port_connection_apis_share_validation_and_update_behavior():
    source = protocol(
        [
            step("NoAction", "a"),
            step("Separate", "split", input_ref="a", params={"method": {"type": "Filtration"}}),
            step("Grind", "target", input_ref="a"),
        ]
    )
    node_graph = SemanticWorkflowGraph(copy.deepcopy(source))
    port_graph = SemanticWorkflowGraph(copy.deepcopy(source))
    keys = {node.semantic_id: key for key, node in node_graph.nodes.items()}
    port_keys = {node.semantic_id: key for key, node in port_graph.nodes.items()}

    node_graph.connect_nodes(keys["split"], keys["target"], "Liquid")
    port_graph.connect_ports(port_keys["split"], "Liquid", port_keys["target"])

    assert node_graph.protocol == port_graph.protocol
    assert node_graph.edges == port_graph.edges


def test_connection_validation_rejects_invalid_direction_and_outputs():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "a"),
                step("Separate", "split", input_ref="a", params={"method": {"type": "Filtration"}}),
                step("Grind", "target", input_ref="split.Solid"),
            ],
            [step("NoAction", "other")],
        )
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    assert "Choose a named" in graph.validate_connection(keys["split"], keys["target"])
    assert "not an output" in graph.validate_connection(keys["split"], keys["target"], "Gas")
    assert "has no named output" in graph.validate_connection(keys["a"], keys["target"], "Solid")
    assert "cycle" in graph.validate_connection(keys["target"], keys["a"])
    # Legacy main-flow records merge into one LinkML procedure.
    assert graph.validate_connection(keys["other"], keys["target"]) is None
    assert "own output" in graph.validate_connection(keys["a"], keys["a"])


def test_disconnect_removes_edge_without_splitting_or_reconnecting_by_position():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "a", params={"duration": "1 min"}),
                step("Grind", "b", input_ref="a", params={"duration": "1 min"}),
                step("NoAction", "c", input_ref="b", params={"duration": "1 min"}),
            ]
        )
    )
    target_key = next(key for key, node in graph.nodes.items() if node.semantic_id == "b")

    graph.disconnect_input(target_key)

    assert len(graph.flows) == 1
    assert graph.flows[0].component_count == 2
    assert len(graph.edges) == 1
    assert graph.protocol["flows"][0]["steps"][1]["params"]["input"] is None
    exported = convert_protocol_to_linkml(graph.protocol)
    assert len(exported["activities"]) == 1
    assert len(exported["activities"][0]["laboratory_actions"]) == 3
    assert not [message for message in validate_linkml_protocol(graph.protocol) if message.level == "error"]


def test_scene_removes_selected_connection_and_refreshes_rendering(app):
    graph = SemanticWorkflowGraph(protocol([step("NoAction", "a"), step("Grind", "b", input_ref="a")]))
    scene = WorkflowGraphScene(graph)

    scene.disconnect_edge(scene.edge_items[0])

    assert not scene.edge_items
    assert not graph.edges
    assert graph.protocol["flows"][0]["steps"][1]["params"]["input"] is None


def test_delete_key_removes_a_selected_rendered_connection(app):
    dialog = WorkflowGraphDialog(protocol([step("NoAction", "a"), step("Grind", "b", input_ref="a")]))
    scene = dialog.graph_view.graph_scene
    scene.edge_items[0].setSelected(True)
    scene.setFocus(Qt.FocusReason.OtherFocusReason)
    QTest.keyClick(dialog.graph_view, Qt.Key.Key_Delete)
    app.processEvents()

    assert not scene.edge_items
    assert not scene.graph.edges
    dialog.close()


def test_invalid_separation_output_is_not_rendered_as_a_semantic_edge():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "source"),
                step("Separate", "split", input_ref="source", params={"method": {"type": "Filtration"}}),
                step("Grind", "consumer", input_ref="split.Gas"),
            ]
        )
    )

    assert len(graph.edges) == 1
    consumer = next(node for node in graph.nodes.values() if node.semantic_id == "consumer")
    assert any("not an output" in diagnostic for diagnostic in consumer.diagnostics)


def test_complex_action_members_remain_individual_nodes_and_keep_their_relationships():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "before"),
                step("Grind", "member-1", input_ref="before", part_of_complex_action=True,
                     complex_group_id="group-1", complex_action_name="Sample preparation"),
                step("Separate", "member-2", input_ref="member-1", params={"method": {"type": "Filtration"}},
                     part_of_complex_action=True, complex_group_id="group-1",
                     complex_action_name="Sample preparation"),
            ]
        )
    )

    members = [node for node in graph.nodes.values() if node.original_step.get("complex_group_id") == "group-1"]
    assert [node.semantic_id for node in members] == ["member-1", "member-2"]
    assert len(graph.edges) == 2
    assert [node.original_step["complex_action_name"] for node in members] == [
        "Sample preparation",
        "Sample preparation",
    ]


def test_collapsed_complex_group_does_not_display_internal_ids_as_its_name():
    data = protocol([
        step("NoAction", "private-root", duration="1 min",
             part_of_complex_action=True, complex_group_id="private-group-id"),
        step("Grind", "private-member", input_ref="private-root", duration="30 s",
             part_of_complex_action=True, complex_group_id="private-group-id"),
    ])
    data["graph_layout"] = {
        "version": 1,
        "positions": {},
        "view": {},
        "complex_groups": {"private-group-id": {"collapsed": True}},
    }
    scene = WorkflowGraphScene(SemanticWorkflowGraph(data))
    group = scene.collapsed_groups["private-group-id"]
    assert group.name == "Complex action"
    assert "private-group-id" not in group.name
    assert group.summary == "NoAction → Grind"
    messages = QSignalSpy(scene.status_message)
    scene.toggle_group("private-group-id")
    scene.toggle_group("private-group-id")
    assert messages.count() == 2
    assert "private-group-id" not in messages.at(1)[0]


def test_moving_a_node_changes_only_scene_presentation(app):
    source = protocol(
        [
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
        ]
    )
    original = copy.deepcopy(source)
    graph = SemanticWorkflowGraph(source)
    scene = WorkflowGraphScene(graph)
    edge_item = scene.edge_items[0]
    before_path = edge_item.path()
    moved = scene.node_items[next(key for key, node in graph.nodes.items() if node.semantic_id == "b")]

    moved.setPos(moved.pos().x() + 180, moved.pos().y() + 90)
    app.processEvents()

    assert source == original
    assert graph.protocol == original
    assert len(graph.edges) == 1
    assert edge_item.path() != before_path


def test_graph_dialog_opens_and_renders_its_scene_offscreen(app):
    dialog = WorkflowGraphDialog(
        protocol(
            [
                step("NoAction", "a"),
                step("Grind", "b", input_ref="a"),
            ]
        )
    )
    dialog.show()
    app.processEvents()
    image = QImage(1200, 800, QImage.Format.Format_ARGB32)
    image.fill(0xFFFFFFFF)
    painter = QPainter(image)
    dialog.graph_view.graph_scene.render(painter)
    painter.end()

    assert dialog.isVisible()
    assert dialog.graph_view.transform().m11() > 0.4
    assert len(dialog.graph_view.graph_scene.edge_items) == 1
    assert not image.isNull()
    dialog.close()


def test_dragging_between_ports_creates_a_valid_semantic_connection(app):
    dialog = WorkflowGraphDialog(
        protocol(
            [
                step("NoAction", "a"),
                step("Grind", "b", input_ref="a"),
            ]
        )
    )
    dialog.show()
    app.processEvents()
    scene = dialog.graph_view.graph_scene
    source = next(item for item in scene.node_items.values() if item.node.semantic_id == "a")
    target = next(item for item in scene.node_items.values() if item.node.semantic_id == "b")
    view = dialog.graph_view
    start = view.mapFromScene(source.port_scene_position())
    end = view.mapFromScene(target.input_port.scenePos())

    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view.viewport(), end, 50)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    app.processEvents()

    assert scene.graph.protocol["flows"][0]["steps"][1]["params"]["input"] == "a"
    assert len(scene.edge_items) == 1
    dialog.close()


def test_moving_selected_nodes_moves_them_together_without_changing_edges(app):
    dialog = WorkflowGraphDialog(
        protocol(
            [
                step("NoAction", "a", params={"duration": "1 min"}),
                step("Grind", "b", input_ref="a", params={"duration": "1 min"}),
                step("NoAction", "c", input_ref="b", params={"duration": "1 min"}),
            ]
        )
    )
    dialog.show()
    app.processEvents()
    scene = dialog.graph_view.graph_scene
    nodes = {item.node.semantic_id: item for item in scene.node_items.values()}
    nodes["a"].setSelected(True)
    nodes["b"].setSelected(True)
    before = {name: item.pos() for name, item in nodes.items()}
    before_edges = copy.deepcopy(scene.graph.edges)
    view = dialog.graph_view
    start = view.mapFromScene(nodes["a"].mapToScene(QPointF(24, 88)))
    end = start + QPointF(40, 100).toPoint()

    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view.viewport(), end, 50)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    app.processEvents()

    delta_a = nodes["a"].pos() - before["a"]
    delta_b = nodes["b"].pos() - before["b"]
    assert delta_a == delta_b
    assert delta_a != QPointF(0, 0)
    assert scene.graph.edges == before_edges
    assert len(scene.edge_items) == 2
    dialog.close()


def test_node_selection_controls_use_the_same_connection_validation(app):
    dialog = WorkflowGraphDialog(
        protocol(
            [
                step("NoAction", "a"),
                step("Separate", "split", input_ref="a", params={"method": {"type": "Filtration"}}),
                step("Grind", "target", input_ref="a"),
            ]
        )
    )
    scene = dialog.graph_view.graph_scene
    source = next(item for item in scene.node_items.values() if item.node.semantic_id == "split")
    target = next(item for item in scene.node_items.values() if item.node.semantic_id == "target")
    source.setSelected(True)
    target.setSelected(True)
    dialog._update_selection_controls()

    assert dialog.connect_selected_btn.isEnabled()
    assert [dialog.output_selector.itemText(i) for i in range(dialog.output_selector.count())] == ["Solid", "Liquid"]
    dialog.output_selector.setCurrentText("Liquid")
    scene.disconnect_edge(next(item for item in scene.edge_items
                               if item.edge.target_key == target.node.key))
    dialog.connect_selected_btn.click()

    assert scene.graph.protocol["flows"][0]["steps"][2]["params"]["input"] == "split.Liquid"


def repeat_graph(steps):
    return SemanticWorkflowGraph(protocol(steps))


def test_repeat_restart_relationship_is_a_distinct_rendered_edge(app):
    graph = repeat_graph(
        [
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
            step("NoAction", "c", input_ref="b"),
            step("Repeat", "repeat", input_ref="c", params={"restart_at": "b", "amount": 2}),
        ]
    )
    repeat_key = next(key for key, node in graph.nodes.items() if node.semantic_id == "repeat")
    restart_edges = [edge for edge in graph.edges if edge.kind == "restart_at"]
    scene = WorkflowGraphScene(graph)
    rendered = next(item for item in scene.edge_items if item.edge.kind == "restart_at")

    assert len(restart_edges) == 1
    assert restart_edges[0].source_key == repeat_key
    assert graph.flows[0].component_count == 1
    assert rendered.pen().style() == Qt.PenStyle.DashLine
    assert rendered._label_rect.width() > 0
    assert "restart" in rendered.toolTip().lower()
    assert scene.node_items[repeat_key].restart_port is not None


@pytest.mark.parametrize("output_name", ["Solid", "Liquid"])
def test_repeat_feedback_is_inferred_from_the_exact_named_graph_output(app, output_name):
    graph = repeat_graph([
        step("NoAction", "start", params={"duration": "1 min"}),
        step("Separate", "split", input_ref="start", params={"method": {"type": "Filtration"}}),
        step("Repeat", "repeat", params={
            "input": None, "restart_at": "start", "amount": 2,
        }),
    ])
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    graph.connect_restart(keys["repeat"], keys["start"])
    graph.connect_ports(keys["split"], output_name, keys["repeat"])

    repeat = graph.nodes[keys["repeat"]]
    assert repeat.params["input"] == f"split.{output_name}"
    assert repeat.params["restart_at"] == "start"
    edge = next(edge for edge in graph.edges
                if edge.kind == "input" and edge.target_key == keys["repeat"])
    assert (edge.source_key, edge.output_name) == (keys["split"], output_name)
    assert repeat.input_summary == f"Separate · {output_name} output"


def test_repeat_feedback_can_be_replaced_or_removed_without_changing_restart_target(app):
    graph = repeat_graph([
        step("NoAction", "start", params={"duration": "1 min"}),
        step("Separate", "split", input_ref="start", params={"method": {"type": "Filtration"}}),
        step("Repeat", "repeat", params={
            "input": None, "restart_at": "start", "amount": 2,
        }),
    ])
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    graph.connect_restart(keys["repeat"], keys["start"])
    scene = WorkflowGraphScene(graph)

    scene.connect_ports(keys["split"], "Solid", keys["repeat"])
    scene.connect_ports(keys["split"], "Liquid", keys["repeat"])

    repeat = graph.nodes[keys["repeat"]]
    assert repeat.params["input"] == "split.Liquid"
    assert repeat.params["restart_at"] == "start"
    assert len([edge for edge in graph.edges
                if edge.kind == "input" and edge.target_key == keys["repeat"]]) == 1

    repeat_edge = next(item for item in scene.edge_items
                       if item.edge.kind == "input" and item.edge.target_key == keys["repeat"])
    scene.disconnect_edge(repeat_edge)

    assert repeat.params["input"] is None
    assert repeat.input_summary == "No input connected"
    assert repeat.params["restart_at"] == "start"
    assert not [edge for edge in graph.edges
                if edge.kind == "input" and edge.target_key == keys["repeat"]]


def test_repeat_feedback_roundtrips_native_and_linkml_payloads():
    graph = repeat_graph([
        step("NoAction", "start", params={"duration": "1 min"}),
        step("Separate", "split", input_ref="start", params={"method": {"type": "Filtration"}}),
        step("Repeat", "repeat", params={
            "input": None, "restart_at": "start", "amount": 2,
        }),
    ])
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    graph.connect_restart(keys["repeat"], keys["start"])
    graph.connect_ports(keys["split"], "Solid", keys["repeat"])
    graph.sync_presentation_to_protocol()

    reopened = SemanticWorkflowGraph(copy.deepcopy(graph.protocol))
    reopened_repeat = next(node for node in reopened.nodes.values() if node.action == "Repeat")
    assert reopened_repeat.params["input"] == "split.Solid"
    assert reopened_repeat.params["restart_at"] == "start"
    assert any(edge.kind == "input" and edge.target_key == reopened_repeat.key
               and edge.output_name == "Solid" for edge in reopened.edges)

    exported = convert_protocol_to_linkml(reopened.protocol)
    assert not [message for message in validate_linkml_protocol(reopened.protocol)
                if message.level == "error"]
    imported = convert_linkml_to_protocol(exported)
    imported_graph = SemanticWorkflowGraph(imported)
    imported_repeat = next(node for node in imported_graph.nodes.values() if node.action == "Repeat")
    assert imported_repeat.params["input"] == "split.Solid"
    assert imported_repeat.params["restart_at"] == "start"
    exported_again = convert_protocol_to_linkml(imported)
    assert exported_again["activities"] == exported["activities"]


def test_repeat_feedback_rejects_invalid_named_outputs_and_outputs_before_restart():
    graph = repeat_graph([
        step("NoAction", "outside", params={"duration": "1 min"}),
        step("NoAction", "start", params={"duration": "1 min"}),
        step("Separate", "split", input_ref="start", params={"method": {"type": "Filtration"}}),
        step("Repeat", "repeat", params={
            "input": None, "restart_at": "start", "amount": 2,
        }),
    ])
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    graph.connect_restart(keys["repeat"], keys["start"])

    assert "not an output" in graph.validate_connection(keys["split"], keys["repeat"], "Gas")
    assert "inside the loop" in graph.validate_connection(keys["outside"], keys["repeat"])
    with pytest.raises(ValueError, match="not an output"):
        graph.connect_ports(keys["split"], "Gas", keys["repeat"])
    with pytest.raises(ValueError, match="inside the loop"):
        graph.connect_nodes(keys["outside"], keys["repeat"])
    assert graph.nodes[keys["repeat"]].params["input"] is None


def test_repeat_restart_picker_is_independent_of_feedback_and_summary_is_read_only(app, monkeypatch):
    from labprogen.ui import workflow_graph
    from labprogen.ui.editor import ActionSelectionDialog
    from labprogen.ui.schema_fields import SchemaRecordDialog

    dialog = WorkflowGraphDialog(protocol([
        step("NoAction", "start", params={"duration": "1 min"}),
        step("Separate", "split", input_ref="start", params={"method": {"type": "Filtration"}}),
    ]))
    monkeypatch.setattr(ActionSelectionDialog, "__init__", lambda self, *_args, **_kwargs: None)
    monkeypatch.setattr(ActionSelectionDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(ActionSelectionDialog, "selected_action", "Repeat", raising=False)
    choices = []

    def select_restart(_parent, title, prompt, labels, _index, _editable):
        choices.append((title, prompt, list(labels)))
        return labels[0], True

    monkeypatch.setattr(workflow_graph.QInputDialog, "getItem", select_restart)

    def accept_repeat_parameters(form):
        input_summary = form.findChild(QLabel, "relationship_input_value")
        assert input_summary is not None
        assert input_summary.text() == "No input connected"
        assert input_summary.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert "input" not in form.trackers and "restart_at" not in form.trackers
        form.trackers["amount"].setText("2")
        form._accept_value()
        return form.result()

    monkeypatch.setattr(SchemaRecordDialog, "exec", accept_repeat_parameters)
    try:
        dialog._add_action_from_dialog()
        repeats = [node for node in dialog.graph.nodes.values() if node.action == "Repeat"]
        assert len(repeats) == 1
        repeat = repeats[0]
        assert len(choices) == 1
        assert repeat.params["restart_at"] == "start"
        assert repeat.params["input"] is None
        assert any(edge.kind == "restart_at" and edge.source_key == repeat.key
                   for edge in dialog.graph.edges)

        split_key = next(key for key, node in dialog.graph.nodes.items()
                         if node.semantic_id == "split")
        dialog.graph_view.graph_scene.connect_ports(split_key, "Solid", repeat.key)
        assert repeat.params["input"] == "split.Solid"
        assert repeat.params["restart_at"] == "start"
    finally:
        dialog.close()


def test_repeat_restart_validation_enforces_target_input_and_nested_loop_rules():
    graph = repeat_graph(
        [
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
            step("NoAction", "c", input_ref="b"),
            step("Repeat", "inner", input_ref="b", params={"restart_at": "b", "amount": 2}),
            step("NoAction", "d", input_ref="inner"),
            step("Repeat", "outer", input_ref="d", params={"restart_at": "a", "amount": 2}),
        ]
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    assert graph.validate_restart_connection(keys["inner"], keys["a"]) is None
    assert "inside the loop" in graph.validate_restart_connection(keys["inner"], keys["outer"])
    assert "inside the loop" in graph.validate_restart_connection(keys["inner"], keys["c"])
    assert graph.validate_restart_connection(keys["outer"], keys["b"]) is None


def test_repeat_restart_rejects_partially_overlapping_loops():
    graph = repeat_graph(
        [
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
            step("NoAction", "c", input_ref="b"),
            step("Repeat", "first", input_ref="c", params={"restart_at": "a", "amount": 2}),
            step("NoAction", "d", input_ref="first"),
            step("Repeat", "second", input_ref="d", params={"restart_at": "a", "amount": 2}),
        ]
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    assert "partially overlap" in graph.validate_restart_connection(keys["second"], keys["b"])


def test_repeat_restart_edit_and_removal_update_only_restart_at():
    graph = repeat_graph(
        [
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
            step("NoAction", "c", input_ref="b"),
            step("Repeat", "repeat", input_ref="c", params={"restart_at": "b", "amount": 2}),
        ]
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    graph.connect_restart(keys["repeat"], keys["a"])
    assert graph.protocol["flows"][0]["steps"][3]["params"]["restart_at"] == "a"
    assert graph.protocol["flows"][0]["steps"][3]["params"]["input"] == "c"
    graph.disconnect_restart(keys["repeat"])
    assert not [edge for edge in graph.edges if edge.kind == "restart_at"]
    assert graph.protocol["flows"][0]["steps"][3]["params"]["restart_at"] is None


def test_invalid_repeat_restart_references_are_reported_without_making_normal_edges():
    graph = repeat_graph(
        [
            step("NoAction", "a"),
            step("Repeat", "repeat", input_ref="a", params={"restart_at": "missing", "amount": 2}),
            step("NoAction", "later", input_ref="repeat"),
        ]
    )
    repeat = next(node for node in graph.nodes.values() if node.semantic_id == "repeat")

    assert any("unknown" in message for message in repeat.diagnostics)
    assert not [edge for edge in graph.edges if edge.kind == "restart_at"]
    assert any(edge.kind == "input" for edge in graph.edges)


def test_scene_can_remove_restart_edge_without_changing_repeat_input(app):
    graph = repeat_graph(
        [
            step("NoAction", "a"),
            step("Grind", "b", input_ref="a"),
            step("NoAction", "c", input_ref="b"),
            step("Repeat", "repeat", input_ref="c", params={"restart_at": "b", "amount": 2}),
        ]
    )
    scene = WorkflowGraphScene(graph)
    restart_item = next(item for item in scene.edge_items if item.edge.kind == "restart_at")

    scene.disconnect_edge(restart_item)

    repeat = next(node for node in graph.nodes.values() if node.semantic_id == "repeat")
    assert repeat.params["restart_at"] is None
    assert repeat.params["input"] == "c"
    assert not [edge for edge in graph.edges if edge.kind == "restart_at"]


def test_repeat_restart_target_can_be_set_by_selecting_actions(app):
    dialog = WorkflowGraphDialog(
        protocol(
            [
                step("NoAction", "a"),
                step("Grind", "b", input_ref="a"),
                step("NoAction", "c", input_ref="b"),
                step("Repeat", "repeat", input_ref="c", params={"restart_at": "b", "amount": 2}),
            ]
        )
    )
    items = {item.node.semantic_id: item for item in dialog.graph_view.graph_scene.node_items.values()}
    items["repeat"].setSelected(True)
    items["a"].setSelected(True)
    dialog._update_selection_controls()

    assert dialog.set_restart_btn.isEnabled()
    dialog.set_restart_btn.click()

    assert dialog.graph.protocol["flows"][0]["steps"][3]["params"]["restart_at"] == "a"
    assert len([edge for edge in dialog.graph.edges if edge.kind == "restart_at"]) == 1


def test_dragging_repeat_restart_port_updates_the_special_relationship(app):
    dialog = WorkflowGraphDialog(
        protocol(
            [
                step("NoAction", "a"),
                step("Grind", "b", input_ref="a"),
                step("NoAction", "c", input_ref="b"),
                step("Repeat", "repeat", input_ref="c", params={"restart_at": "b", "amount": 2}),
            ]
        )
    )
    dialog.show()
    app.processEvents()
    scene = dialog.graph_view.graph_scene
    repeat = next(item for item in scene.node_items.values() if item.node.semantic_id == "repeat")
    target = next(item for item in scene.node_items.values() if item.node.semantic_id == "a")
    view = dialog.graph_view
    start = view.mapFromScene(repeat.restart_port.scenePos())
    end = view.mapFromScene(target.mapToScene(target.boundingRect().center()))

    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view.viewport(), end, 50)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    app.processEvents()

    assert scene.graph.protocol["flows"][0]["steps"][3]["params"]["restart_at"] == "a"
    assert len([edge for edge in scene.edge_items if edge.edge.kind == "restart_at"]) == 1
    dialog.close()


def test_collision_resolution_moves_only_the_selected_node(app):
    graph = SemanticWorkflowGraph(
        protocol([step("NoAction", "a"), step("Grind", "b", input_ref="a"), step("NoAction", "c")])
    )
    scene = WorkflowGraphScene(graph)
    keys = list(scene.node_items)
    first, moved, unrelated = (scene.node_items[key] for key in keys)
    unrelated_before = unrelated.pos()
    moved.setPos(first.pos())

    scene.resolve_collision(moved)

    assert not scene._overlaps_with_gap(moved, first)
    assert not scene._overlaps_with_gap(moved, unrelated)
    assert unrelated.pos() == unrelated_before


def test_node_positions_persist_separately_from_semantic_payload(app):
    source = protocol(
        [
            step("NoAction", "a", params={"duration": "1 min"}),
            step("Grind", "b", input_ref="a", params={"duration": "1 min"}),
        ]
    )
    graph = SemanticWorkflowGraph(source)
    scene = WorkflowGraphScene(graph)
    before_flows = copy.deepcopy(graph.protocol["flows"])
    item = next(item for item in scene.node_items.values() if item.node.semantic_id == "b")
    item.setPos(item.pos() + QPointF(175, 95))
    graph.sync_presentation_to_protocol()

    reopened = SemanticWorkflowGraph(graph.protocol)
    reopened_positions = reopened.initial_positions()
    reopened_item_position = reopened_positions[item.node.key]
    linkml = convert_protocol_to_linkml(graph.protocol)

    assert graph.protocol["flows"] == before_flows
    assert reopened_item_position == item.pos()
    assert "graph_layout" not in linkml


def test_view_state_is_saved_and_restored_with_protocol_presentation(app):
    source = protocol(
        [
            step("NoAction", "a", params={"duration": "1 min"}),
            step("Grind", "b", input_ref="a", params={"duration": "1 min"}),
        ]
    )
    dialog = WorkflowGraphDialog(source)
    dialog.graph_view.scale(1.35, 1.35)
    dialog.graph_view.centerOn(240, 180)
    dialog.close()
    saved_state = dialog.graph.protocol["graph_layout"]["view"]
    reopened = WorkflowGraphDialog(dialog.graph.protocol)

    assert saved_state["scale"] == pytest.approx(dialog.graph_view.transform().m11())
    assert reopened.graph_view.transform().m11() == pytest.approx(saved_state["scale"])
    reopened.close()


def complex_group_protocol(*, collapsed=True):
    data = protocol(
        [
            step("NoAction", "before", params={"duration": "1 min"}),
            step("Grind", "member-1", input_ref="before", params={"duration": "1 min"},
                 part_of_complex_action=True, complex_group_id="group-1", complex_action_name="Sample prep"),
            step("Separate", "member-2", input_ref="member-1", params={"method": {"type": "Filtration"}},
                 part_of_complex_action=True, complex_group_id="group-1", complex_action_name="Sample prep"),
            step("Grind", "after", input_ref="member-2.Solid", params={"duration": "1 min"}),
        ]
    )
    if collapsed:
        data["graph_layout"] = {
            "version": 1,
            "positions": {},
            "view": {},
            "complex_groups": {"group-1": {"collapsed": True}},
        }
    return data


def test_collapsed_complex_action_keeps_members_and_external_edges_visible(app):
    source = complex_group_protocol()
    original_flows = copy.deepcopy(source["flows"])
    graph = SemanticWorkflowGraph(source)
    scene = WorkflowGraphScene(graph)
    members = [item for item in scene.node_items.values() if item.node.original_step.get("complex_group_id")]

    assert len(members) == 2
    assert all(not item.isVisible() for item in members)
    assert len(scene.edge_items) == 2
    group = scene.collapsed_groups["group-1"]
    assert group.name == "Sample prep"
    assert any("Action 3 · Separate · Solid" in label for label in group.port_labels.values())

    scene.toggle_group("group-1")

    assert all(item.isVisible() for item in members)
    assert len(scene.edge_items) == 3
    assert graph.protocol["flows"] == original_flows


def test_collapsed_complex_action_ports_remain_connectable(app):
    source = protocol(
        [
            step("NoAction", "before", params={"duration": "1 min"}),
            step("NoAction", "alternate", params={"duration": "1 min", "input": None}),
            step("Grind", "member-1", input_ref="alternate", params={"duration": "1 min"},
                 part_of_complex_action=True, complex_group_id="group-1", complex_action_name="Sample prep"),
            step("Separate", "member-2", input_ref="member-1", params={"method": {"type": "Filtration"}},
                 part_of_complex_action=True, complex_group_id="group-1", complex_action_name="Sample prep"),
            step("Grind", "after", input_ref="member-2.Solid", params={"duration": "1 min"}),
        ]
    )
    source["graph_layout"] = {
        "version": 1,
        "positions": {},
        "view": {},
        "complex_groups": {"group-1": {"collapsed": True}},
    }
    graph = SemanticWorkflowGraph(source)
    scene = WorkflowGraphScene(graph)
    group = scene.collapsed_groups["group-1"]
    member_one_key = next(node.key for node in graph.nodes.values() if node.semantic_id == "member-1")
    incoming_key = next(
        key for key, spec in group.port_members.items()
        if spec[0] == member_one_key and spec[1] == "input" and spec[3] == "in"
    )
    incoming_port = group.port_items[incoming_key]
    before = next(item for item in scene.node_items.values() if item.node.semantic_id == "before")

    # A normal output dragged to a collapsed member input uses the same
    # validated semantic connection operation as an expanded graph.
    scene.disconnect_edge(next(item for item in scene.edge_items
                               if item.edge.target_key == member_one_key))
    group = scene.collapsed_groups["group-1"]
    incoming_key = next(
        key for key, spec in group.port_members.items()
        if spec[0] == member_one_key and spec[1] == "input" and spec[3] == "in"
    )
    incoming_port = group.port_items[incoming_key]
    scene._connection_source = (before.node.key, None, "input")
    scene._connection_source_port = before.output_ports[None]
    scene._connection_release_position = incoming_port.scenePos()
    scene._finish_port_connection(incoming_port)

    member = next(node for node in graph.nodes.values() if node.semantic_id == "member-1")
    assert member.params["input"] == "before"
    assert any(edge.source_key == before.node.key and edge.target_key == member.key for edge in graph.edges)

    # A collapsed Separate output can also be used when creating another
    # downstream action, with its method-specific output name preserved.
    group = scene.collapsed_groups["group-1"]
    member_two_key = next(node.key for node in graph.nodes.values() if node.semantic_id == "member-2")
    separate_output_key = next(
        key for key, spec in group.port_members.items()
        if spec[0] == member_two_key and spec[2] == "Liquid"
    )
    added = scene.add_action_node("Grind", {"duration": "1 min"}, group.pos() + QPointF(500, 180))
    output_port = scene.collapsed_groups["group-1"].port_items[separate_output_key]
    assert scene.complete_new_node_drop(added, output_port.scenePos())
    assert added.node.params["input"] == "member-2.Liquid"


def test_collapsed_group_position_and_state_survive_protocol_reopen(app):
    graph = SemanticWorkflowGraph(complex_group_protocol())
    scene = WorkflowGraphScene(graph)
    group = scene.collapsed_groups["group-1"]
    before_positions = {key: item.pos() for key, item in scene.node_items.items()}
    group.setPos(group.pos() + QPointF(160, 120))
    graph.sync_presentation_to_protocol()

    reopened = SemanticWorkflowGraph(graph.protocol)
    reopened_scene = WorkflowGraphScene(reopened)
    reopened_group = reopened_scene.collapsed_groups["group-1"]
    member_positions = {key: item.pos() for key, item in reopened_scene.node_items.items()}

    assert reopened.is_group_collapsed("group-1")
    assert reopened_group.pos() == group.pos()
    assert any(member_positions[key] != position for key, position in before_positions.items()
               if key in reopened_scene.node_items and reopened_scene.node_items[key].node.original_step.get("complex_group_id"))


def test_editor_exposes_the_graph_preview_without_replacing_the_canvas(app, monkeypatch):
    from labprogen.ui import workflow_graph
    from labprogen.ui.editor import Editor

    observed = {}

    class PreviewSpy:
        def __init__(self, protocol_data, parent):
            observed["protocol"] = protocol_data
            observed["parent"] = parent
            self.graph = type(
                "Graph",
                (),
                {
                    "protocol": protocol_data,
                    "presentation_state": {},
                    "sync_presentation_to_protocol": lambda self: None,
                },
            )()

        def exec(self):
            observed["opened"] = True

    monkeypatch.setattr(workflow_graph, "WorkflowGraphDialog", PreviewSpy)
    editor = Editor()
    editor.load_protocol_data(
        {
            "flows": [{
                "flow_id": 1,
                "type": "horizontal",
                "is_explicit_first": True,
                "steps": [{"block_id": 1, "action": "NoAction", "params": {"id": "a"}}],
            }]
        }
    )
    old_scene = editor.scene
    assert editor.blocks
    assert editor.generate_protocol_output(show_feedback=False)["flows"]
    editor.graph_preview_btn.click()

    assert observed["opened"] is True
    assert observed["protocol"]["flows"]
    assert editor.scene is old_scene
    assert not editor.graph_preview_btn.isHidden()
    editor.container.close()


def test_graph_connection_edits_return_to_the_existing_editor_protocol(app, monkeypatch):
    from labprogen.ui.workflow_graph import WorkflowGraphDialog
    from labprogen.ui.editor import Editor

    original = {
        "protocol_name": "Graph edit roundtrip",
        "flows": [{
            "flow_id": 1,
            "type": "horizontal",
            "is_explicit_first": True,
            "steps": [
                {"block_id": 1, "action": "NoAction", "params": {"id": "a", "duration": "1 min"}},
                {"block_id": 2, "action": "Grind", "params": {"id": "b", "input": "a", "duration": "1 min"}},
                {"block_id": 3, "action": "NoAction", "params": {"id": "c", "input": "b", "duration": "1 min"}},
            ],
        }],
    }
    observed = {}

    def edit_graph(dialog):
        keys = {node.semantic_id: key for key, node in dialog.graph.nodes.items()}
        dialog.graph.connect_nodes(keys["a"], keys["c"])
        observed["edited"] = True
        dialog.close()

    monkeypatch.setattr(WorkflowGraphDialog, "exec", edit_graph)
    editor = Editor()
    editor.load_protocol_data(original)
    editor.graph_preview_btn.click()

    assert observed["edited"]
    assert editor.protocol_data["flows"][0]["steps"][2]["params"]["input"] == "a"
    messages = validate_linkml_protocol(editor.protocol_data)
    assert not [message for message in messages if message.level == "error"]
    first_export = convert_protocol_to_linkml(editor.protocol_data)
    restored = convert_linkml_to_protocol(first_export)
    second_export = convert_protocol_to_linkml(restored)
    first_inputs = [
        action["slots"].get("input")
        for action in first_export["activities"][0]["laboratory_actions"]
    ]
    second_inputs = [
        action["slots"].get("input")
        for action in second_export["activities"][0]["laboratory_actions"]
    ]
    assert first_inputs == second_inputs == [None, "a", "a"]
    editor.container.close()


def test_graph_can_create_the_first_action_from_an_empty_editor(app, monkeypatch):
    from labprogen.ui.workflow_graph import WorkflowGraphDialog
    from labprogen.ui.editor import Editor

    def add_first_action(dialog):
        dialog.graph.add_action_node("NoAction", {"duration": "1 min"})
        dialog.close()

    monkeypatch.setattr(WorkflowGraphDialog, "exec", add_first_action)
    editor = Editor()
    editor.graph_preview_btn.click()

    assert len(editor.blocks) == 1
    assert editor.protocol_data["flows"][0]["is_explicit_first"] is True
    assert editor.generate_protocol_output(show_feedback=False)["flows"]
    editor.container.close()


def test_native_editor_protocol_keeps_graph_layout_but_linkml_does_not(app):
    from labprogen.ui.editor import Editor

    source = protocol(
        [
            step("NoAction", "a", params={"duration": "1 min"}),
            step("Grind", "b", input_ref="a", params={"duration": "1 min"}),
        ]
    )
    source["graph_layout"] = {
        "version": 1,
        "positions": {"flow:0:step:0": [123.0, 456.0]},
        "view": {"scale": 0.75, "center": [200.0, 300.0]},
        "complex_groups": {},
    }
    editor = Editor()
    editor.load_protocol_data(source)
    native = editor.generate_protocol_output(show_feedback=False)
    linkml = convert_protocol_to_linkml(native)

    assert native["graph_layout"] == source["graph_layout"]
    assert "graph_layout" not in linkml
    editor.container.close()


def test_graph_action_picker_covers_every_concrete_linkml_action(app):
    from labprogen.core.model import concrete_classes
    from labprogen.ui.editor import ActionSelectionDialog

    chooser = ActionSelectionDialog(complex_action_names=[])
    available = set(chooser.btn_elementary) | set(chooser.btn_support)
    supported = set(concrete_classes("Action")) - {"Action", "ComplexAction"}

    assert available == supported
    assert "Repeat" in available
    chooser.close()


def test_graph_model_can_create_every_concrete_action_type(app):
    from labprogen.core.model import concrete_classes, default_params
    from labprogen.linkml.adapter import get_linkml_step_class

    actions = sorted(set(concrete_classes("Action")) - {"Action", "ComplexAction"})
    graph = SemanticWorkflowGraph({"protocol_name": "All action types", "flows": []})
    nodes = [graph.add_action_node("NoAction", default_params("NoAction"))]
    nodes.extend(
        graph.add_action_node(action, default_params(action))
        for action in actions
        if action != "NoAction"
    )

    assert {node.action for node in nodes} == set(actions)
    assert len({node.semantic_id for node in nodes}) == len(nodes)
    assert all(node.semantic_id and get_linkml_step_class(node.action) for node in nodes)


def test_graph_parameter_updates_keep_ids_and_relationships_and_refresh_separate_ports(app):
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("Separate", "split", params={"method": {"type": "Filtration"}}),
                step("Grind", "consumer", input_ref="split.Solid", params={"duration": "1 min"}),
            ]
        )
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    scene = WorkflowGraphScene(graph)

    graph.update_action_params(keys["split"], {"method": {"type": "Sieving", "size_range": "1 mm"}})
    scene.refresh_from_model()

    assert graph.nodes[keys["split"]].semantic_id == "split"
    assert graph.nodes[keys["split"]].params["method"]["type"] == "Sieving"
    assert tuple(scene.node_items[keys["split"]].output_ports) == (
        "Undersize", "Intermediate fraction", "Oversize"
    )
    assert graph.nodes[keys["consumer"]].params["input"] == "split.Solid"
    assert not any(edge.target_key == keys["consumer"] for edge in graph.edges)
    assert any("not an output" in reason for reason in graph.nodes[keys["consumer"]].diagnostics)


def test_graph_attached_chemical_entities_can_be_created_edited_and_removed(app):
    graph = SemanticWorkflowGraph(protocol([step("Add", "add")]))
    key = next(iter(graph.nodes))
    original_edges = copy.deepcopy(graph.edges)
    record = graph.add_attached_chemical(key, "Substance", {"name": "ethanol", "formula": "C2H6O"})

    assert record["block_id"] is not None
    assert graph.attached_chemicals(key)[0]["params"]["name"] == "ethanol"
    assert graph.nodes[key].chemical_names == ("ethanol",)
    graph.update_attached_chemical(key, 0, "Substance", {"name": "water", "formula": "H2O"})
    assert graph.attached_chemicals(key)[0]["block_id"] == record["block_id"]
    assert graph.nodes[key].chemical_names == ("water",)
    graph.remove_attached_chemical(key, 0)

    assert graph.attached_chemicals(key) == []
    assert graph.edges == original_edges


def test_graph_chemical_list_dialog_reuses_the_existing_entity_editor(app, monkeypatch):
    from labprogen.ui import editor as editor_module
    from labprogen.ui.workflow_graph import GraphChemicalListDialog

    calls = []

    def fake_pick(parent, initial=None, **kwargs):
        calls.append((copy.deepcopy(initial), kwargs))
        return {"chemical_type": "Substance", "name": "water", "formula": "H2O"}

    monkeypatch.setattr(editor_module, "pick_embedded_chemical", fake_pick, raising=False)
    dialog = GraphChemicalListDialog([], None)
    dialog._add()
    assert dialog.chemicals[0]["chemical"] == "Substance"
    assert dialog.chemicals[0]["params"]["name"] == "water"
    assert calls[0][1]["include_concentration"] is True
    dialog._edit()
    assert calls[1][0]["chemical_type"] == "Substance"
    dialog._remove()
    assert dialog.chemicals == []
    dialog.close()


def test_graph_can_reuse_an_existing_chemical_record_for_another_action(app, monkeypatch):
    from labprogen.ui.workflow_graph import GraphChemicalListDialog

    graph = SemanticWorkflowGraph(protocol([step("Add", "source"), step("Add", "target")]))
    original_edges = copy.deepcopy(graph.edges)
    source_key, target_key = graph.nodes
    source_record = graph.add_attached_chemical(
        source_key, "Substance", {"name": "water", "formula": "H2O", "concentration": "5%"}
    )
    candidate = {
        "label": "Substance · water (source)",
        "record": graph.attached_chemicals(source_key)[0],
    }
    dialog = GraphChemicalListDialog([], existing_chemicals=[candidate])
    monkeypatch.setattr(
        "labprogen.ui.workflow_graph.QInputDialog.getItem",
        lambda *_args, **_kwargs: (candidate["label"], True),
    )

    dialog._add_existing()
    graph.set_attached_chemicals(target_key, dialog.chemicals)
    reused = graph.attached_chemicals(target_key)[0]

    assert reused["block_id"] != source_record["block_id"]
    assert reused["params"] == graph.attached_chemicals(source_key)[0]["params"]
    assert graph.edges == original_edges
    dialog.close()


def test_complex_groups_can_be_created_reconfigured_and_ungrouped_without_rewiring():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "a"),
                step("Grind", "b", input_ref="a", params={"duration": "1 min"}),
                step("NoAction", "c", input_ref="b"),
            ]
        )
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    original_inputs = [step_data["params"].get("input") for step_data in graph.protocol["flows"][0]["steps"]]
    group_id = graph.group_actions([keys["a"], keys["b"]], "Sample preparation")

    assert graph.protocol["complex_action_groups"]["version"] == 1
    assert graph.nodes[keys["a"]].original_step["complex_group_id"] == group_id
    assert graph.update_group_membership(group_id, [keys["b"], keys["c"]]) is None
    assert graph.nodes[keys["a"]].original_step.get("complex_group_id") is None
    assert graph.nodes[keys["b"]].original_step["complex_step_index"] == 0
    assert graph.nodes[keys["c"]].original_step["complex_step_index"] == 1
    assert [step_data["params"].get("input") for step_data in graph.protocol["flows"][0]["steps"]] == original_inputs
    graph.update_group_membership(group_id, [])
    assert not graph.nodes_in_group(group_id)
    assert graph.protocol["flows"][0]["steps"][1]["params"]["input"] == "a"
    assert graph.protocol["flows"][0]["steps"][2]["params"]["input"] == "b"


def test_graph_group_controls_create_edit_and_remove_membership(app, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from labprogen.ui.workflow_graph import GraphGroupMembershipDialog

    dialog = WorkflowGraphDialog(
        protocol(
            [
                step("NoAction", "a", params={"duration": "1 min"}),
                step("NoAction", "b", input_ref="a", params={"duration": "1 min"}),
                step("NoAction", "c", input_ref="b", params={"duration": "1 min"}),
            ]
        )
    )
    scene = dialog.graph_view.graph_scene
    keys = {node.semantic_id: key for key, node in dialog.graph.nodes.items()}
    scene.node_items[keys["a"]].setSelected(True)
    scene.node_items[keys["b"]].setSelected(True)
    dialog._group_selected_actions(requested_name="Sample preparation")
    group_id = dialog.graph.nodes[keys["a"]].original_step["complex_group_id"]

    def accept_membership(membership_dialog):
        for index in range(membership_dialog.list_widget.count()):
            item = membership_dialog.list_widget.item(index)
            key = item.data(Qt.ItemDataRole.UserRole)
            item.setCheckState(
                Qt.CheckState.Checked if key in {keys["b"], keys["c"]}
                else Qt.CheckState.Unchecked
            )
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(GraphGroupMembershipDialog, "exec", accept_membership)
    dialog.graph_view.graph_scene.node_items[keys["b"]].setSelected(True)
    dialog._edit_selected_group()

    assert dialog.graph.nodes[keys["a"]].original_step.get("complex_group_id") is None
    assert dialog.graph.nodes[keys["b"]].original_step["complex_group_id"] == group_id
    assert dialog.graph.nodes[keys["c"]].original_step["complex_group_id"] == group_id
    assert dialog.graph.protocol["flows"][0]["steps"][1]["params"]["input"] == "a"
    assert dialog.graph.protocol["flows"][0]["steps"][2]["params"]["input"] == "b"

    dialog.graph_view.graph_scene.node_items[keys["b"]].setSelected(True)
    dialog._ungroup_selected()
    assert not dialog.graph.nodes_in_group(group_id)
    dialog.close()


def test_graph_can_materialize_a_registered_complex_action_as_member_nodes():
    from labprogen.complex.actions import ComplexActionDefinition

    graph = SemanticWorkflowGraph(protocol([step("NoAction", "root", params={"duration": "1 min"})]))
    definition = ComplexActionDefinition(
        "Prepared sample",
        [
            {"action": "Grind", "params": {"duration": "2 min"}},
            {"action": "NoAction", "params": {"duration": "1 min"}},
        ],
    )
    members = graph.add_complex_action_group(definition, [])

    assert [member.action for member in members] == ["Grind", "NoAction"]
    assert members[0].original_step["complex_group_id"] == members[1].original_step["complex_group_id"]
    assert members[0].original_step["complex_action_name"] == "Prepared sample"
    assert members[0].params["input"] is None
    assert members[1].params["input"] == members[0].semantic_id
    root = next(node for node in graph.nodes.values() if node.semantic_id == "root")
    graph.connect_nodes(root.key, members[0].key)
    assert members[0].params["input"] == "root"
    assert len(graph.protocol["complex_action_groups"]["groups"]) == 1
    payload = convert_protocol_to_linkml(graph.protocol)
    restored = convert_linkml_to_protocol(payload)
    reopened = SemanticWorkflowGraph(restored)
    assert [node.action for node in reopened.nodes.values()] == ["NoAction", "Grind", "NoAction"]
    assert [node.original_step.get("complex_group_id") for node in list(reopened.nodes.values())[1:]] == [
        members[0].original_step["complex_group_id"], members[0].original_step["complex_group_id"]
    ]
    assert [edge.source_key for edge in reopened.edges] == [
        next(key for key, node in reopened.nodes.items() if node.semantic_id == "root"),
        next(key for key, node in reopened.nodes.items() if node.semantic_id == "a1"),
    ]


def test_deleting_a_graph_action_disconnects_references_after_legacy_consolidation():
    graph = SemanticWorkflowGraph(
        protocol(
            [
                step("NoAction", "a"),
                step("Grind", "b", input_ref="a"),
                step("NoAction", "c", input_ref="b"),
            ],
            [step("NoAction", "other")],
        )
    )
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}

    graph.remove_action_node(keys["b"])

    assert len(graph.flows) == 1
    assert [node.semantic_id for node in graph.nodes.values()] == ["a", "c", "other"]
    assert graph.protocol["flows"][0]["steps"][1]["params"]["input"] is None
    assert graph.nodes[keys["c"]].step_index == 1
    assert graph.protocol["flows"][0]["steps"][2]["params"]["id"] == "other"


def test_primary_editor_uses_the_graph_as_its_only_workflow_representation(app):
    from labprogen.ui.editor import Editor

    editor = Editor(primary_graph_mode=True)
    source = protocol([step("NoAction", "a"), step("Grind", "b", input_ref="a")])
    editor.load_protocol_data(source)
    editor.container.show()
    app.processEvents()

    assert editor.workflow_graph_editor.isVisible()
    assert editor.blocks == []
    assert editor.workflow_graph_editor.graph.protocol["flows"] == source["flows"]
    assert editor.generate_protocol_output(show_feedback=False)["flows"] == source["flows"]
    editor.container.close()


def test_primary_editor_save_reopen_preserves_graph_layout_edges_and_linkml_separation(app):
    from PySide6.QtCore import QPointF
    from labprogen.ui.editor import Editor

    source = protocol(
        [
            step("NoAction", "a", params={"duration": "1 min"}),
            step("Grind", "b", input_ref="a", params={"duration": "2 min"}),
        ]
    )
    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(source)
    graph_editor = editor.workflow_graph_editor
    target_key = next(key for key, node in graph_editor.graph.nodes.items() if node.semantic_id == "b")
    graph_editor.graph_view.graph_scene.node_items[target_key].setPos(QPointF(780, 420))
    saved = editor.generate_protocol_output(show_feedback=False)

    reopened = Editor(primary_graph_mode=True)
    reopened.load_protocol_data(saved)
    reopened_graph = reopened.workflow_graph_editor.graph
    reopened_target = reopened.workflow_graph_editor.graph_view.graph_scene.node_items[target_key]
    linkml = convert_protocol_to_linkml(saved)

    assert saved["flows"][0]["steps"][1]["params"]["input"] == "a"
    assert saved["graph_layout"]["positions"][target_key] == [780.0, 420.0]
    assert reopened_target.pos() == QPointF(780, 420)
    assert [(reopened_graph.nodes[edge.source_key].semantic_id,
             reopened_graph.nodes[edge.target_key].semantic_id)
            for edge in reopened_graph.edges if edge.kind == "input"] == [("a", "b")]
    assert "graph_layout" not in linkml
    editor.container.close()
    reopened.container.close()


def test_end_to_end_graph_save_linkml_roundtrip_preserves_workflow_semantics(app, tmp_path):
    from labprogen.ui.editor import Editor

    source = {
        "protocol_name": "End-to-end workflow",
        "flows": [{
            "flow_id": 1,
            "type": "horizontal",
            "steps": [
                step("NoAction", "start", params={"duration": "1 min"}),
                {
                    **step("Add", "add", input_ref="start", params={
                        "add_type": "Normal", "open_flame": "False",
                    }),
                    "chemicals": [{
                        "block_id": 20,
                        "chemical": "Substance",
                        "params": {"name": "water", "quantity": "1 g"},
                    }],
                },
                step("Separate", "split", input_ref="add", params={
                    "method": {"type": "Filtration"},
                }),
                step("Grind", "solid-a", input_ref="split.Solid", params={
                    "duration": "2 min",
                }),
                step("Repeat", "inner", input_ref="solid-a", params={
                    "restart_at": "split", "amount": 2,
                }),
                step("NoAction", "liquid", input_ref="split.Liquid", params={
                    "duration": "1 min",
                }),
                step("Grind", "solid-b", input_ref="split.Solid", params={
                    "duration": "3 min",
                }),
                step("NoAction", "after-inner", input_ref="inner", params={
                    "duration": "1 min",
                }),
                step("Repeat", "outer", input_ref="after-inner", params={
                    "restart_at": "add", "until": {"type": "UntilDissolved"},
                }),
            ],
        }],
    }

    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(source)
    graph_editor = editor.workflow_graph_editor
    graph = graph_editor.graph
    keys = {node.semantic_id: key for key, node in graph.nodes.items()}
    group_id = graph.group_actions([keys["add"], keys["split"]], "Addition and separation")
    graph.set_group_collapsed(group_id, True)
    graph_editor.graph_view.graph_scene.refresh_from_model()
    graph_editor.graph_view.graph_scene.node_items[keys["solid-a"]].setPos(QPointF(4000, 2000))
    native = editor.generate_protocol_output(show_feedback=False)
    editor.container.close()

    native_path = tmp_path / "workflow.native.json"
    native_path.write_text(json.dumps(native, ensure_ascii=False), encoding="utf-8")
    reopened_data = json.loads(native_path.read_text(encoding="utf-8"))
    reopened = Editor(primary_graph_mode=True)
    reopened.load_protocol_data(reopened_data)
    reopened_output = reopened.generate_protocol_output(show_feedback=False)
    reopened_graph = reopened.workflow_graph_editor.graph
    ids = [node.semantic_id for node in reopened_graph.nodes.values()]

    assert len(ids) == len(set(ids)) == 9
    assert [item["params"] for item in reopened_output["flows"][0]["steps"]] == [
        item["params"] for item in source["flows"][0]["steps"]
    ]
    assert reopened_output["flows"][0]["steps"][3]["params"]["input"] == "split.Solid"
    assert reopened_output["flows"][0]["steps"][6]["params"]["input"] == "split.Solid"
    assert reopened_output["flows"][0]["steps"][8]["params"]["until"] == {"type": "UntilDissolved"}
    assert reopened_output["flows"][0]["steps"][1]["chemicals"][0]["params"]["name"] == "water"
    assert reopened_graph.is_group_collapsed(group_id)
    assert all(
        reopened_graph.nodes[key].original_step.get("complex_group_id") == group_id
        for key in (keys["add"], keys["split"])
    )
    assert reopened_output["graph_layout"]["positions"][keys["solid-a"]] == [4000.0, 2000.0]

    validation_errors = [
        item for item in validate_linkml_protocol(reopened_output) if item.level == "error"
    ]
    assert not validation_errors
    first_linkml = convert_protocol_to_linkml(reopened_output)
    assert "graph_layout" not in first_linkml
    linkml_path = tmp_path / "workflow.linkml.json"
    linkml_path.write_text(json.dumps(first_linkml, ensure_ascii=False), encoding="utf-8")
    loaded_linkml = json.loads(linkml_path.read_text(encoding="utf-8"))

    imported = convert_linkml_to_protocol(loaded_linkml)
    imported_graph = SemanticWorkflowGraph(imported)
    second_linkml = convert_protocol_to_linkml(imported)
    second_errors = [item for item in validate_linkml_protocol(imported) if item.level == "error"]

    assert not second_errors
    assert [node.semantic_id for node in imported_graph.nodes.values()] == ids
    assert imported["flows"][0]["steps"][8]["params"]["restart_at"] == "add"
    assert imported["flows"][0]["steps"][8]["params"]["until"] == {"type": "UntilDissolved"}
    assert imported["flows"][0]["steps"][4]["params"]["amount"] == 2
    assert imported["flows"][0]["steps"][1]["chemicals"][0]["params"]["name"] == "water"
    assert first_linkml["activities"] == second_linkml["activities"]
    assert first_linkml["complex_action_groups"] == second_linkml["complex_action_groups"]
    assert all(
        imported_graph.nodes[key].original_step.get("complex_group_id") == group_id
        for key in (keys["add"], keys["split"])
    )
    assert "graph_layout" not in imported
    assert imported_graph.edges == reopened_graph.edges
    reopened.container.close()


def test_primary_editor_procedure_guide_reads_graph_actions(app):
    from labprogen.ui.editor import Editor

    editor = Editor(primary_graph_mode=True)
    editor.load_protocol_data(
        protocol(
            [
                step("NoAction", "a", params={"duration": "1 min"}),
                step("Grind", "b", input_ref="a", params={"duration": "2 min"}),
            ]
        )
    )

    guide_steps = editor.collect_procedure_guide_steps()

    assert [item["action"] for item in guide_steps] == ["NoAction", "Grind"]
    assert guide_steps[1]["params"]["duration"] == "2 min"
    editor.container.close()


def test_graph_action_edit_uses_schema_dialog_and_preserves_relationship_fields(app, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from labprogen.ui import schema_fields

    graph_dialog = WorkflowGraphDialog(
        protocol([step("NoAction", "a"), step("Grind", "b", input_ref="a", params={"duration": "1 min"})])
    )
    target = next(node for node in graph_dialog.graph.nodes.values() if node.semantic_id == "b")
    observed = {}

    class RecordDialogSpy:
        def __init__(self, class_name, initial, parent, **kwargs):
            observed["class"] = class_name
            observed["initial"] = initial
            observed["kwargs"] = kwargs
            self.trackers = {}
            self.value = {"type": class_name, "id": "changed", "input": "bad", "duration": "2 min"}

        def setWindowTitle(self, _title):
            return None

        def exec(self):
            return QDialog.DialogCode.Accepted

        def deleteLater(self):
            return None

    monkeypatch.setattr(schema_fields, "SchemaRecordDialog", RecordDialogSpy)
    graph_dialog._edit_node_parameters(target.key)

    updated = graph_dialog.graph.nodes[target.key]
    assert observed["class"] == "Grind"
    assert observed["initial"]["id"] == "b"
    assert observed["initial"]["input"] == "a"
    assert observed["kwargs"]["hidden_slots"] == {"id", "input", "restart_at"}
    assert observed["kwargs"]["relationship_summaries"]["input"] == "NoAction action"
    assert updated.params["duration"] == "2 min"
    assert updated.params["id"] == "b"
    assert updated.params["input"] == "a"
    graph_dialog.close()


def test_graph_action_creation_uses_the_schema_form_and_supports_repeat(app, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from labprogen.ui import editor as editor_module, schema_fields, workflow_graph

    graph_dialog = WorkflowGraphDialog(
        protocol([step("NoAction", "root", params={"duration": "1 min"})])
    )
    selected_items = [("Action 1: NoAction", True)]

    def select_item(*_args, **_kwargs):
        return selected_items.pop(0)

    class ActionChooserSpy:
        def __init__(self, *_args, **_kwargs):
            self.selected_action = "Repeat"

        def exec(self):
            return QDialog.DialogCode.Accepted

    class RecordDialogSpy:
        def __init__(self, class_name, initial, parent, **kwargs):
            assert class_name == "Repeat"
            assert initial["type"] == "Repeat"
            assert initial["id"] == "a1"
            assert initial["input"] == ""
            assert initial["restart_at"] == "root"
            assert kwargs["hidden_slots"] == {"id", "input", "restart_at"}
            assert kwargs["relationship_summaries"] == {
                "input": "No input connected", "restart_at": "NoAction action"
            }
            assert kwargs["deferred_required_slots"] == {"input"}
            self.trackers = {}
            self.value = {**initial, "amount": 3}

        def setWindowTitle(self, _title):
            return None

        def exec(self):
            return QDialog.DialogCode.Accepted

        def deleteLater(self):
            return None

    monkeypatch.setattr(editor_module, "ActionSelectionDialog", ActionChooserSpy)
    monkeypatch.setattr(schema_fields, "SchemaRecordDialog", RecordDialogSpy)
    monkeypatch.setattr(workflow_graph.QInputDialog, "getItem", select_item)
    graph_dialog._add_action_from_dialog()

    node = next(node for node in graph_dialog.graph.nodes.values() if node.action == "Repeat")
    assert node.action == "Repeat"
    assert node.params["amount"] == 3
    assert node.params["id"] == "a1"
    assert node.params["input"] is None
    assert node.params["restart_at"] == "root"
    assert {edge.kind for edge in graph_dialog.graph.edges} == {"restart_at"}
    source_key = next(key for key, item in graph_dialog.graph.nodes.items()
                      if item.semantic_id == "root")
    graph_dialog.graph.connect_nodes(source_key, node.key)
    assert node.params["input"] == "root"
    assert {edge.kind for edge in graph_dialog.graph.edges} == {"input", "restart_at"}
    graph_dialog.close()


def test_new_complex_action_uses_the_independent_builder_and_adds_members(app, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from labprogen.complex.ui import ComplexActionFinalizeDialog, ComplexActionFlowEditorDialog
    from labprogen.complex.actions import (
        ComplexActionRegistry,
        register_complex_action_definitions,
    )
    from labprogen.ui import editor as editor_module
    from labprogen.complex import actions as complex_actions, ui as complex_ui

    registry = ComplexActionRegistry()
    monkeypatch.setattr(complex_actions, "get_complex_action_registry", lambda: registry)
    monkeypatch.setattr(complex_ui, "get_complex_action_registry", lambda: registry)
    finalizations = []

    class ActionChooserSpy:
        def __init__(self, *_args, **_kwargs):
            self.selected_action = editor_module.NEW_COMPLEX_ACTION

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(editor_module, "ActionSelectionDialog", ActionChooserSpy)

    monkeypatch.setattr(complex_ui.QInputDialog, "getText", lambda *_a, **_k: ("Task 9 recipe", True))

    def run_builder(builder):
        builder._graph_editor.graph.add_action_node("NoAction", {"duration": "3 min"})
        builder._continue_to_parameters()
        return builder.result()

    def save_definition(finalize):
        finalize._save()
        if finalize.definition is not None:
            finalizations.append(finalize.definition)
            return QDialog.DialogCode.Accepted
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(ComplexActionFlowEditorDialog, "exec", run_builder)
    monkeypatch.setattr(ComplexActionFinalizeDialog, "exec", save_definition)
    monkeypatch.setattr(
        complex_ui,
        "register_complex_action_definitions",
        lambda definitions, *, registry=None: register_complex_action_definitions(
            definitions, registry=registry, persist=False
        ),
    )

    monkeypatch.setattr(
        complex_ui,
        "prompt_complex_action_use",
        lambda *_a, **_k: pytest.fail("New definitions must not open a duplicate instance dialog."),
    )
    dialog = WorkflowGraphDialog(protocol([]))
    try:
        dialog._add_action_from_dialog()
        members = [node for node in dialog.graph.nodes.values()
                   if node.original_step.get("complex_action_name") == "Task 9 recipe"]
        assert [node.action for node in members] == ["NoAction"]
        assert members[0].params["duration"] == "3 min"
        assert members[0].original_step.get("complex_group_id")
        assert len(finalizations) == 1
        assert registry.get("Task 9 recipe") is finalizations[0]
    finally:
        registry.remove("Task 9 recipe")
        dialog.close()


def test_inserting_an_existing_complex_action_keeps_instance_configuration(app, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from labprogen.complex.actions import (
        ComplexActionDefinition,
        build_parameter_bindings,
        get_complex_action_registry,
    )
    from labprogen.complex import ui as complex_ui
    from labprogen.ui import editor as editor_module

    steps = [{"action": "NoAction", "params": {"id": "saved-step", "duration": "1 min"}}]
    definition = ComplexActionDefinition("Saved recipe", steps, build_parameter_bindings(steps))
    registry = get_complex_action_registry()
    registry.register(definition)

    class ActionChooserSpy:
        def __init__(self, *_args, **_kwargs):
            self.selected_action = definition.name

        def exec(self):
            return QDialog.DialogCode.Accepted

    calls = []

    def configure_instance(selected, *, parent=None):
        assert selected is definition
        assert parent is dialog
        calls.append(selected.name)
        parameters = [type(item).from_dict(item.to_dict()) for item in selected.parameters]
        parameters[0].value = "7 min"
        return parameters

    monkeypatch.setattr(editor_module, "ActionSelectionDialog", ActionChooserSpy)
    monkeypatch.setattr(complex_ui, "prompt_complex_action_use", configure_instance)
    dialog = WorkflowGraphDialog(protocol([]))
    try:
        dialog._add_action_from_dialog()
        members = [node for node in dialog.graph.nodes.values()
                   if node.original_step.get("complex_action_name") == definition.name]
        assert calls == [definition.name]
        assert len(members) == 1
        assert members[0].params["duration"] == "7 min"
    finally:
        registry.remove(definition.name)
        dialog.close()


def test_cancelling_independent_complex_action_builder_does_not_add_actions(app, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from labprogen.ui import editor as editor_module
    from labprogen.complex import ui as complex_ui

    class ActionChooserSpy:
        def __init__(self, *_args, **_kwargs):
            self.selected_action = editor_module.NEW_COMPLEX_ACTION

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(editor_module, "ActionSelectionDialog", ActionChooserSpy)
    monkeypatch.setattr(complex_ui, "start_new_complex_action_wizard", lambda *_a: None)
    dialog = WorkflowGraphDialog(protocol([]))
    try:
        dialog._add_action_from_dialog()
        assert dialog.graph.nodes == {}
        assert dialog.graph.protocol["flows"][0]["steps"] == []
    finally:
        dialog.close()


def test_new_complex_action_requests_name_before_opening_builder(app, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from labprogen.complex import ui as complex_ui
    from labprogen.complex.actions import ComplexActionRegistry

    seen = {}
    monkeypatch.setattr(
        complex_ui.QInputDialog,
        "getText",
        lambda *_args, **_kwargs: ("  Sample preparation  ", True),
    )

    class CancelledBuilder:
        def __init__(self, parent=None, *, registry=None, initial_name=""):
            seen["initial_name"] = initial_name
            seen["registry"] = registry

        def exec(self):
            return QDialog.DialogCode.Rejected

    registry = ComplexActionRegistry()
    monkeypatch.setattr(complex_ui, "ComplexActionFlowEditorDialog", CancelledBuilder)
    assert complex_ui.start_new_complex_action_wizard(registry=registry) is None
    assert seen == {"initial_name": "Sample preparation", "registry": registry}
    assert registry.list_names() == []
    finalizer = complex_ui.ComplexActionFinalizeDialog(
        [{"action": "NoAction", "params": {"duration": "1 min"}}],
        registry=registry,
        initial_name=seen["initial_name"],
    )
    assert finalizer._name_edit.text() == "Sample preparation"
    finalizer.close()
