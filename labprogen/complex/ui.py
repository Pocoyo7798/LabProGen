"""UI for creating and finalizing user-defined complex actions."""

from __future__ import annotations

import copy

from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtCore import QTimer, Qt

from labprogen.ui.block import field_label
from .fields import LOCKED_FIELD_TOOLTIP, LOCKED_LABEL_STYLE, value_to_text
from .actions import (
    ComplexActionDefinition,
    ComplexActionParameter,
    ComplexActionRegistry,
    apply_parameters_to_member_blocks,
    build_parameter_bindings,
    validate_complex_step_relationships,
    build_instance_parameters,
    bindings_for_instance_section,
    iter_instance_dialog_sections,
    dictionary_filename,
    get_complex_action_registry,
    is_complex_action_step,
    parameters_to_block_params,
    register_complex_action_definitions,
    step_display_name,
    validate_definition,
    validate_instance_parameters,
)
from labprogen.core.model import field_config

_BUTTON_STYLE = (
    "QPushButton {"
    "  background-color: #6b4cff; color: white; border-radius: 6px;"
    "  padding: 8px 16px; font-weight: 600;"
    "}"
    "QPushButton:hover { background-color: #5a3de6; }"
)

_SECTION_LABEL_STYLE = (
    "font-size: 13px; font-weight: 700; color: #334155; padding-top: 4px;"
)

_EMPTY_STEP_NOTE_STYLE = (
    "color: #94a3b8; font-style: italic; padding: 0 0 6px 0;"
)


def _configure_parameter_dialog_size(
    dialog: QDialog,
    scroll: QScrollArea,
    *,
    extra_header_height: int = 0,
) -> None:
    """Fit compact forms to their content and cap long forms to the screen."""
    del extra_header_height
    scroll.setMinimumHeight(80)
    scroll.setWidgetResizable(True)

    def fit() -> None:
        screen = dialog.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        max_width = max(400, available.width() - 48) if available else 1100
        max_height = max(260, available.height() - 64) if available else 850
        dialog.setMinimumSize(400, 180)
        dialog.setMaximumSize(max_width, max_height)
        dialog.adjustSize()
        hint = dialog.sizeHint()
        width = min(max_width, max(400, hint.width()))
        height = min(max_height, max(180, hint.height()))
        dialog.resize(width, height)
        scroll.setMaximumHeight(max(80, height - 180))

    QTimer.singleShot(0, fit)


def _add_action_section(
    layout: QVBoxLayout,
    *,
    action_name: str,
    step_index: int,
    show_separator: bool,
) -> QFormLayout:
    if show_separator:
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        line.setStyleSheet("color: #d1d5db;")
        layout.addWidget(line)

    header = QLabel(f"{action_name}  ·  step {step_index + 1}")
    header.setStyleSheet(_SECTION_LABEL_STYLE)
    layout.addWidget(header)

    form_host = QWidget()
    form = QFormLayout(form_host)
    form.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(form_host)
    return form


def _add_empty_step_note(form: QFormLayout, *, text: str | None = None) -> None:
    note = QLabel(text or "No configurable parameters for this step.")
    note.setStyleSheet(_EMPTY_STEP_NOTE_STYLE)
    form.addRow(note)


def _add_schema_rule_notes(form: QFormLayout, action: str | None) -> None:
    if not action:
        return
    from labprogen.ui.schema_fields import SchemaRecordDialog

    for text in SchemaRecordDialog._conditional_requirement_notes(action):
        note = QLabel(text)
        note.setWordWrap(True)
        note.setStyleSheet(
            "QLabel { color: #475569; background: #f8fafc; "
            "border-left: 3px solid #6b4cff; padding: 6px 9px; }"
        )
        form.addRow(note)


def _relationship_label(text: str, parent) -> QLabel:
    label = QLabel(text, parent)
    label.setWordWrap(True)
    label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
    label.setStyleSheet(
        "QLabel { color: #475569; background: #f1f5f9; border: 1px solid #d8dee8; "
        "border-radius: 4px; padding: 5px 8px; }"
    )
    return label


def _add_relationship_rows(
    form: QFormLayout,
    step: dict,
    sibling_steps: list[dict],
    parent,
) -> None:
    """Show graph-owned references as readable, non-editable action labels."""
    from labprogen.core.config import action_display_name

    params = step.get("params") if isinstance(step.get("params"), dict) else {}
    action = str(step.get("action", ""))
    id_to_step = {
        str((candidate.get("params") or {}).get("id")): candidate
        for candidate in sibling_steps
        if isinstance(candidate, dict)
        and isinstance(candidate.get("params"), dict)
        and candidate["params"].get("id") is not None
    }
    input_ref = params.get("input")
    if isinstance(input_ref, str) and input_ref.strip():
        source_id, separator, output_name = input_ref.partition(".")
        source = id_to_step.get(source_id)
        if source is None:
            input_summary = "Unresolved input target"
        else:
            source_name = action_display_name(str(source.get("action", "Action")))
            input_summary = f"{source_name} action"
            if separator:
                input_summary = f"{source_name} · {output_name} output"
    else:
        input_summary = "No input connected"
    input_required = bool(field_config("input", action).get("required"))
    form.addRow(
        f"Input connection{' *' if input_required else ''}:",
        _relationship_label(input_summary, parent),
    )

    restart_ref = params.get("restart_at")
    if restart_ref:
        target = id_to_step.get(str(restart_ref))
        restart_summary = (
            f"{action_display_name(str(target.get('action', 'Action')))} action"
            if target is not None else "Unresolved restart target"
        )
        restart_required = bool(field_config("restart_at", action).get("required"))
        form.addRow(
            f"Repeat restart target{' *' if restart_required else ''}:",
            _relationship_label(restart_summary, parent),
        )


class ComplexActionFinalizeDialog(QDialog):
    """Single dialog: complex action name + grouped parameter configuration."""

    def __init__(
        self,
        steps: list[dict],
        *,
        registry: ComplexActionRegistry | None = None,
        initial_name: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Define Complex Action")
        self._steps = steps
        self._registry = registry or get_complex_action_registry()
        self._initial_name = initial_name
        self._bindings = build_parameter_bindings(steps)
        self.definition: ComplexActionDefinition | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(14)

        title = QLabel("Complex Action Parameters")
        title.setStyleSheet("font-size: 15px; font-weight: 700; color: #1e293b;")
        root.addWidget(title)

        name_group = QGroupBox("Complex Action Name")
        name_layout = QFormLayout(name_group)
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("Unique name for this complex action...")
        self._name_edit.setText(initial_name)
        name_layout.addRow("Name:", self._name_edit)
        root.addWidget(name_group)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll_content = QWidget()
        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setSpacing(10)
        _configure_parameter_dialog_size(self, scroll, extra_header_height=80)

        self._display_edits: dict[int, QLineEdit] = {}
        self._editable_checks: dict[int, QCheckBox] = {}

        grouped: dict[int, list[tuple[int, ComplexActionParameter]]] = {}
        for index, binding in enumerate(self._bindings):
            grouped.setdefault(binding.step_index, []).append((index, binding))

        for position, step_index in enumerate(range(len(self._steps))):
            step = self._steps[step_index]
            action_name = step_display_name(step)
            items = grouped.get(step_index, [])
            form = _add_action_section(
                scroll_layout,
                action_name=action_name,
                step_index=step_index,
                show_separator=position > 0,
            )
            _add_schema_rule_notes(form, str(step.get("action", "")))
            _add_relationship_rows(form, step, self._steps, self)
            if items or not is_complex_action_step(step):
                editable = QCheckBox("Allow parameter editing for this step", self)
                # Older dictionaries stored one editable flag per binding. A mixed
                # legacy step is normalized to editable if any binding was editable.
                editable.setChecked(any(binding.editable for _, binding in items) if items else True)
                editable.setToolTip(
                    "When enabled, every configurable parameter in this action step can be edited when the complex action is used."
                )
                self._editable_checks[step_index] = editable
                form.addRow(editable)
            if not items:
                if is_complex_action_step(step):
                    _add_empty_step_note(
                        form,
                        text="Parameters are defined by the nested complex action.",
                    )
                else:
                    _add_empty_step_note(form)
                continue
            for binding_index, binding in items:
                self._display_edits[binding_index] = QLineEdit(binding.display_name)
                required = bool(field_config(binding.param_key.lower(), binding.action).get("required"))
                form.addRow("Display name:", self._display_edits[binding_index])

                field_name = binding.display_name or field_label(binding.param_key, binding.action)
                value_label = QLabel(value_to_text(binding.value), self)
                value_label.setWordWrap(True)
                value_label.setStyleSheet(
                    "QLabel { color: #475569; background: #f1f5f9; border: 1px solid #d8dee8; "
                    "border-radius: 4px; padding: 5px 8px; }"
                )
                form.addRow(f"{field_name}{' *' if required else ''}:", value_label)

        scroll_layout.addStretch()
        scroll.setWidget(scroll_content)
        root.addWidget(scroll, 1)

        button_row = QHBoxLayout()
        button_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        button_row.addWidget(cancel_btn)
        save_btn = QPushButton("Save Complex Action")
        save_btn.setStyleSheet(_BUTTON_STYLE)
        save_btn.clicked.connect(self._save)
        button_row.addWidget(save_btn)
        root.addLayout(button_row)

    def _collect_bindings(self) -> list[ComplexActionParameter]:
        updated: list[ComplexActionParameter] = []
        for index, binding in enumerate(self._bindings):
            updated.append(
                ComplexActionParameter(
                    step_index=binding.step_index,
                    action=binding.action,
                    param_key=binding.param_key,
                    display_name=self._display_edits[index].text().strip()
                    or field_label(binding.param_key, binding.action),
                    editable=self._editable_checks[binding.step_index].isChecked(),
                    unit=binding.unit,
                    default_value=binding.default_value,
                    value=binding.value,
                )
            )
        return updated

    def _save(self) -> None:
        name = self._name_edit.text().strip()
        definition = ComplexActionDefinition(
            name=name,
            steps=self._steps,
            parameters=self._collect_bindings(),
        )
        errors = validate_definition(definition, self._registry)
        if errors:
            QMessageBox.warning(self, "Validation Error", "\n".join(errors))
            return
        self.definition = definition
        self.accept()


class ComplexActionFlowEditorDialog(QDialog):
    """Complex-action builder that embeds the primary semantic graph editor."""

    def __init__(
        self,
        parent=None,
        *,
        registry: ComplexActionRegistry | None = None,
        initial_name: str = "",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("New Complex Action")
        self.resize(1200, 820)
        self._registry = registry or get_complex_action_registry()
        self._initial_name = initial_name
        self._parent_editor = parent if parent is not None and hasattr(parent, "complex_action_groups") else None
        self.definition: ComplexActionDefinition | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        from labprogen.ui.workflow_graph import WorkflowGraphDialog

        self._graph_editor = WorkflowGraphDialog(
            {"flows": [{"flow_id": 1, "type": "horizontal", "steps": []}]},
            self,
            embedded=True,
        )
        self._flow_editor = self._graph_editor  # Compatibility for integrations inspecting the builder.
        layout.addWidget(self._graph_editor, 1)

        button_bar = QWidget()
        button_layout = QHBoxLayout(button_bar)
        button_layout.setContentsMargins(16, 8, 16, 12)
        button_layout.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setMinimumSize(120, 36)
        cancel_btn.setStyleSheet(_BUTTON_STYLE)
        cancel_btn.clicked.connect(self.reject)
        button_layout.addWidget(cancel_btn)

        continue_btn = QPushButton("Continue to Parameters")
        continue_btn.setMinimumSize(120, 36)
        continue_btn.setStyleSheet(_BUTTON_STYLE)
        continue_btn.clicked.connect(self._continue_to_parameters)
        continue_btn.setText("Continue")
        button_layout.addWidget(continue_btn)
        layout.addWidget(button_bar)

    def _continue_to_parameters(self) -> None:
        steps = self._collect_graph_steps()
        if not steps:
            QMessageBox.warning(
                self,
                "Empty Procedure",
                "Add at least one action before continuing.",
            )
            return

        graph = self._graph_editor.graph
        flow = graph.flows[graph._main_procedure_record_index()]
        if flow.component_count != 1:
            QMessageBox.warning(
                self,
                "Connect the procedure",
                "A complex action must be one connected procedure with one starting action. "
                f"The graph currently has {flow.component_count} disconnected components. "
                "Connect each action through its graph ports; no links are added automatically.",
            )
            return
        invalid_nodes = [node for node in graph.nodes.values() if node.diagnostics]
        if invalid_nodes:
            from labprogen.core.config import action_display_name

            details = "\n".join(
                f"{action_display_name(node.action)}: " + "; ".join(node.diagnostics)
                for node in invalid_nodes
            )
            QMessageBox.warning(self, "Invalid procedure relationships", details)
            return
        relationship_errors = validate_complex_step_relationships(steps)
        if relationship_errors:
            QMessageBox.warning(
                self,
                "Invalid procedure relationships",
                "\n".join(relationship_errors),
            )
            return

        finalize = ComplexActionFinalizeDialog(
            steps,
            registry=self._registry,
            initial_name=self._initial_name,
            parent=self,
        )
        if finalize.exec() != QDialog.DialogCode.Accepted or finalize.definition is None:
            return

        self.definition = finalize.definition
        register_complex_action_definitions([self.definition], registry=self._registry)

        if self._parent_editor is not None:
            from .protocol import materialize_complex_action

            materialize_complex_action(
                self._parent_editor,
                self.definition.name,
                self.definition.parameters,
            )
        self.accept()

    def _collect_graph_steps(self) -> list[dict]:
        graph = self._graph_editor.graph
        flow = graph.flows[graph._main_procedure_record_index()]
        return [
            {"action": graph.nodes[key].action, "params": copy.deepcopy(graph.nodes[key].params)}
            for key in flow.node_keys
        ]

    def _offer_dictionary_export(self, definition: ComplexActionDefinition) -> None:
        answer = QMessageBox.question(
            self,
            "Export Dictionary",
            (
                f"Complex action {definition.name!r} was saved.\n\n"
                "Export its dictionary file now to finish setup?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        default_name = dictionary_filename(definition.name)
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Export Complex Action Dictionary",
            default_name,
            "JSON Files (*.json)",
        )
        if not filename:
            return
        if not filename.lower().endswith(".json"):
            filename = f"{filename}.json"
        try:
            with open(filename, "w", encoding="utf-8") as handle:
                handle.write(definition.to_json())
            QMessageBox.information(
                self,
                "Dictionary Exported",
                f"Dictionary saved to:\n{filename}",
            )
        except OSError as exc:
            QMessageBox.critical(
                self,
                "Export Error",
                f"Could not export dictionary:\n{exc}",
            )


def start_new_complex_action_wizard(
    parent=None, *, registry: ComplexActionRegistry | None = None
) -> ComplexActionDefinition | None:
    """Ask for a name, open the independent builder, and return a saved definition."""
    name, accepted = QInputDialog.getText(parent, "New Complex Action", "Complex action name:")
    if not accepted:
        return None
    name = name.strip()
    if not name:
        QMessageBox.warning(parent, "Name required", "Enter a name before building a complex action.")
        return None
    dialog = ComplexActionFlowEditorDialog(parent=parent, registry=registry, initial_name=name)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return dialog.definition


class ComplexActionUseDialog(QDialog):
    """Configure a complex action instance before inserting it into a protocol."""

    def __init__(
        self,
        definition: ComplexActionDefinition,
        *,
        initial_parameters: list[ComplexActionParameter] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        from labprogen.core.config import action_display_name

        self.setWindowTitle(action_display_name(definition.name))
        self._definition = definition
        self._registry = get_complex_action_registry()
        self._bindings = build_instance_parameters(
            definition,
            initial_parameters,
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(12)

        title = QLabel(f"Complex Action: {action_display_name(definition.name)}")
        title.setStyleSheet("font-size: 15px; font-weight: 700; color: #0f766e;")
        root.addWidget(title)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll_content = QWidget()
        scroll_layout = QVBoxLayout(scroll_content)
        _configure_parameter_dialog_size(self, scroll)

        self._parameter_value_labels: dict[int, QLabel] = {}
        sections = iter_instance_dialog_sections(definition)

        for position, section in enumerate(sections):
            items = bindings_for_instance_section(self._bindings, section)
            form = _add_action_section(
                scroll_layout,
                action_name=section.action_name,
                step_index=section.display_index,
                show_separator=position > 0,
            )
            _add_schema_rule_notes(form, section.action_id)
            relationship_steps = self._steps_for_section(section)
            raw_step = self._raw_step_for_section(section)
            if raw_step is not None and relationship_steps is not None:
                _add_relationship_rows(form, raw_step, relationship_steps, self)
            if not items:
                _add_empty_step_note(form)
                continue
            can_edit = any(binding.editable for _binding_index, binding in items)
            for binding_index, binding in items:
                required = bool(field_config(binding.param_key.lower(), binding.action).get("required"))
                label = QLabel(binding.display_name + (" *" if required else ""))
                if not binding.editable:
                    label.setStyleSheet(LOCKED_LABEL_STYLE)
                    label.setToolTip(LOCKED_FIELD_TOOLTIP)
                value_label = QLabel(value_to_text(binding.value), self)
                value_label.setObjectName(f"complex_parameter_value_{binding_index}")
                value_label.setWordWrap(True)
                value_label.setStyleSheet(
                    "QLabel { color: #475569; background: #f1f5f9; border: 1px solid #d8dee8; "
                    "border-radius: 4px; padding: 5px 8px; }"
                )
                if not binding.editable:
                    value_label.setToolTip(LOCKED_FIELD_TOOLTIP)
                self._parameter_value_labels[binding_index] = value_label
                form.addRow(label, value_label)
            if can_edit:
                edit_button = QPushButton("Edit parameters…", self)
                edit_button.clicked.connect(
                    lambda _checked=False, selected_section=section, selected_items=items:
                    self._edit_step_parameters(selected_section, selected_items)
                )
                form.addRow(edit_button)

        scroll_layout.addStretch()
        scroll.setWidget(scroll_content)
        root.addWidget(scroll, 1)

        button_row = QHBoxLayout()
        button_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        button_row.addWidget(cancel_btn)
        ok_btn = QPushButton("Insert")
        ok_btn.setStyleSheet(_BUTTON_STYLE)
        ok_btn.clicked.connect(self._accept)
        button_row.addWidget(ok_btn)
        root.addLayout(button_row)

    def _collect_bindings(self) -> list[ComplexActionParameter]:
        updated: list[ComplexActionParameter] = []
        for binding in self._bindings:
            updated.append(
                ComplexActionParameter(
                    step_index=binding.step_index,
                    action=binding.action,
                    param_key=binding.param_key,
                    display_name=binding.display_name,
                    editable=binding.editable,
                    unit=binding.unit,
                    default_value=binding.default_value,
                    value=copy.deepcopy(binding.value),
                    host_step_index=binding.host_step_index,
                )
            )
        return updated

    def _raw_step_for_section(self, section):
        if section.top_step_index is not None:
            return self._definition.steps[section.top_step_index]
        if section.host_step_index is None or section.inner_step_index is None:
            return None
        outer = self._definition.steps[section.host_step_index]
        nested_name = str((outer.get("params") or {}).get("complex_action_name", ""))
        nested = self._registry.get(nested_name)
        if nested is not None and section.inner_step_index < len(nested.steps):
            return nested.steps[section.inner_step_index]
        return None

    def _steps_for_section(self, section):
        if section.top_step_index is not None:
            return self._definition.steps
        if section.host_step_index is None:
            return None
        outer = self._definition.steps[section.host_step_index]
        nested_name = str((outer.get("params") or {}).get("complex_action_name", ""))
        nested = self._registry.get(nested_name)
        return nested.steps if nested is not None else None

    def _edit_step_parameters(
        self,
        section,
        items: list[tuple[int, ComplexActionParameter]],
    ) -> None:
        """Edit one step through the same LinkML form used by the main graph."""
        action = section.action_id
        if not action:
            return
        from labprogen.linkml.adapter import (
            get_linkml_slot,
            get_linkml_step_class,
            normalize_action_to_linkml,
        )
        from labprogen.ui.schema_fields import SchemaRecordDialog

        raw_step = self._raw_step_for_section(section)
        action_class = get_linkml_step_class(action)
        if action_class is None:
            QMessageBox.warning(self, "Invalid action", f"{section.action_name} has no LinkML action class.")
            return
        params = copy.deepcopy((raw_step or {}).get("params") or {})
        for _index, binding in items:
            slot = get_linkml_slot(binding.param_key, action)
            if slot:
                params[slot] = copy.deepcopy(binding.value)
        initial = {"type": action_class, **normalize_action_to_linkml(action, params)}
        initial["id"] = params.get("id") or f"complex_step_{section.display_index + 1}"
        for key in ("input", "restart_at"):
            if key in params:
                initial[key] = copy.deepcopy(params[key])

        dialog = SchemaRecordDialog(
            action_class,
            initial,
            self,
            hidden_slots={"id", "input", "restart_at"},
        )
        from labprogen.core.config import action_display_name

        dialog.setWindowTitle(f"Edit {action_display_name(action)} parameters")
        for _index, binding in items:
            if binding.editable:
                continue
            slot = get_linkml_slot(binding.param_key, action)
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
            widget.setToolTip(LOCKED_FIELD_TOOLTIP)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.value:
            dialog.deleteLater()
            return
        for index, binding in items:
            if not binding.editable:
                continue
            slot = get_linkml_slot(binding.param_key, action)
            if slot in dialog.value:
                binding.value = copy.deepcopy(dialog.value[slot])
                value_label = self._parameter_value_labels.get(index)
                if value_label is not None:
                    value_label.setText(value_to_text(binding.value))
        dialog.deleteLater()

    def _accept(self) -> None:
        parameters = self._collect_bindings()
        errors = validate_instance_parameters(parameters, self._definition)
        if errors:
            QMessageBox.warning(self, "Validation Error", "\n".join(errors))
            return
        self._bindings = parameters
        self.accept()

    def parameters(self) -> list[ComplexActionParameter]:
        return list(self._bindings)


def prompt_complex_action_use(
    definition: ComplexActionDefinition,
    *,
    initial_parameters: list[ComplexActionParameter] | None = None,
    parent=None,
) -> list[ComplexActionParameter] | None:
    dialog = ComplexActionUseDialog(
        definition,
        initial_parameters=initial_parameters,
        parent=parent,
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return dialog.parameters()


def edit_complex_action_instance(surrogate_block) -> None:
    """Re-open the instance dialog for a complex-action surrogate block."""
    editor = getattr(surrogate_block, "editor", None)
    group_id = getattr(surrogate_block, "complex_group_id", None)
    if editor is None or not group_id:
        return
    group = editor.complex_action_groups.get(group_id)
    if group is None:
        return
    from .actions import snapshot_group_definition
    definition = snapshot_group_definition(group)
    group.definition = definition
    group.parameters = definition.parameters
    parameters = prompt_complex_action_use(
        definition,
        initial_parameters=group.parameters,
        parent=editor.container if hasattr(editor, "container") else None,
    )
    if parameters is None:
        return
    group.parameters = parameters
    apply_parameters_to_member_blocks(group)
    surrogate_block.params = parameters_to_block_params(group.definition_name, parameters)
    surrogate_block.update_text()
    if hasattr(editor, "update_support_logic"):
        editor.update_support_logic()
