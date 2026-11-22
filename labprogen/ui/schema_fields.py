"""Editors for typed, nested values declared by the current LinkML schema."""

import copy

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea,
    QToolButton, QVBoxLayout, QWidget, QApplication,
)
from PySide6.QtGui import QIntValidator
from PySide6.QtCore import Qt, QTimer
from .field_widgets import UnitValueField, compact_add_button, list_icon_button

from labprogen.core.model import (
    concrete_classes,
    default_params,
    field_config,
    model_schema,
    range_is_subclass,
)
from labprogen.linkml.loader import build_validation_schema, class_slot_constraints, ensure_six_meta_path_importer_compatibility


# Optional fields commonly used to identify or describe the prepared material
# stay visible. The schema has no advanced-field annotation; specialist
# characterization fields are grouped separately as a presentation choice.
_ENTITY_PRIMARY_OPTIONAL_FIELDS = frozenset({
    "preparation_procedure", "quantity", "entity_id", "entity_producer",
    "entity_purity", "cas_number", "name", "formula", "smile", "bigsmiles",
    "chemical_list", "repeat_units", "concentration", "copolymer_type",
})


def _blank(value):
    return value is None or value == '' or value == [] or value == {}


def needs_retention(config, value):
    """Undeclared fields and incompatible historical shapes must stay lossless."""
    if not config.get('declared'):
        return True
    if _blank(value):
        return False
    if config.get('multivalued'):
        return not isinstance(value, list)
    if config.get('type') in {'record', 'single_chemical'}:
        return not isinstance(value, dict)
    return isinstance(value, (dict, list))


class RetainedValueField(QLineEdit):
    """Display a historical value without stringifying the stored data."""

    def __init__(self, value, parent=None):
        import json
        self._value = copy.deepcopy(value)
        super().__init__(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), parent)
        self.setReadOnly(True)
        self.setToolTip('Retained unchanged for review. This value does not match the current schema; export validation still applies.')

    def get_value(self):
        return copy.deepcopy(self._value)


def scalar_value(value, config):
    """Parse typed scalar input, retaining invalid drafts for strict validation."""
    if not isinstance(value, str) or not value:
        return value
    try:
        if config.get('range') == 'integer':
            return int(value)
        if config.get('range') in {'float', 'double', 'decimal'}:
            return float(value)
        if config.get('range') == 'boolean' and value in {'True', 'False'}:
            return value == 'True'
    except ValueError:
        pass
    return value


class SchemaValueField(QWidget):
    """A scalar record or list of records/primitive values, with modal editing."""

    def __init__(self, config, value=None, parent=None):
        super().__init__(parent)
        self.config = config
        self._value = copy.deepcopy(value if not _blank(value) else
                                    [] if config.get('multivalued') else {})
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._refresh()

    def get_value(self):
        return copy.deepcopy(self._value)

    def set_read_only(self, locked):
        self.setEnabled(not locked)

    def _refresh(self):
        while self._layout.count():
            item = self._layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        if self.config.get('multivalued') and not isinstance(self._value, list):
            label = QLabel(f"Legacy value requires review: {self._value}", self)
            label.setWordWrap(True)
            self._layout.addWidget(label)
            clear = QPushButton('Clear legacy value', self)
            clear.clicked.connect(self._clear_legacy)
            self._layout.addWidget(clear)
            return
        values = self._value if self.config.get('multivalued') else ([] if _blank(self._value) else [self._value])
        for index, value in enumerate(values):
            row = QWidget(self)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(6)
            if isinstance(value, dict):
                text = value.get('type') or value.get('name') or self.config['range']
            else:
                text = str(value)
            label = QLabel(str(text), row)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            label.setToolTip(str(text))
            label.setStyleSheet("color: #334155; padding: 4px 8px; background-color: #f1f5f9; border-radius: 4px;")
            edit = list_icon_button('✎', f'Edit {text}', row)
            edit.clicked.connect(lambda checked=False, i=index: self._edit(i))
            remove = list_icon_button('✕', f'Remove {text}', row)
            remove.clicked.connect(lambda checked=False, i=index: self._remove(i))
            layout.addWidget(label, 1)
            layout.addWidget(edit)
            layout.addWidget(remove)
            self._layout.addWidget(row)
        if self.config.get('multivalued') or not values:
            add = compact_add_button(self, tooltip=f"Add {self.config['label']}")
            add.clicked.connect(lambda: self._edit(None))
            self._layout.addWidget(add, alignment=Qt.AlignmentFlag.AlignLeft)

    def _clear_legacy(self):
        self._value = [] if self.config.get('multivalued') else {}
        self._refresh()

    def _remove(self, index):
        if self.config.get('multivalued'):
            self._value.pop(index)
        else:
            self._value = {}
        self._refresh()

    def _edit(self, index):
        multiple = self.config.get('multivalued')
        initial = (self._value[index] if multiple else self._value) if index is not None else None
        range_name = self.config['range']
        if range_name in model_schema()['classes']:
            dialog = SchemaRecordDialog(range_name, initial, self)
            if dialog.exec() != QDialog.Accepted:
                dialog.deleteLater()
                return
            value = dialog.value
            dialog.deleteLater()
        elif self.config.get('options'):
            options = self.config['options']
            value, accepted = QInputDialog.getItem(self, self.config['label'], 'Value:', options,
                max(0, options.index(initial) if initial in options else 0), False)
            if not accepted:
                return
        else:
            value, accepted = QInputDialog.getText(self, self.config['label'], 'Value:', text=str(initial or ''))
            if not accepted or not value.strip():
                return
            value = scalar_value(value.strip(), self.config)
        if multiple:
            if index is None:
                self._value.append(value)
            else:
                self._value[index] = value
        else:
            self._value = value
        self._refresh()


class SchemaRecordDialog(QDialog):
    def __init__(
        self, range_name, initial=None, parent=None, *, hidden_slots=(),
        relationship_summaries=None, deferred_required_slots=(),
    ):
        super().__init__(parent)
        self.setWindowTitle(range_name.replace('_', ' '))
        self.value = None
        self.initial = copy.deepcopy(initial or {})
        self.hidden_slots = set(hidden_slots)
        self.relationship_summaries = copy.deepcopy(relationship_summaries or {})
        self.deferred_required_slots = set(deferred_required_slots)
        if not isinstance(self.initial, dict):
            self.initial = {'type': self.initial}
        schema = model_schema()
        choices = concrete_classes(range_name)
        base = schema['classes'][range_name]
        if not base.get('abstract') and not base.get('mixin'):
            choices.insert(0, range_name)
        if range_name == 'ChemicalEntity':
            choices = [n for n in choices if n not in {'ChemicalEntity', 'MixtureConstituent'}]
        self.selector = QComboBox(self)
        self.selector.addItem('Select...')
        self.selector.addItems(choices)
        self._drafts = {self.initial.get('type') or range_name: self.initial}
        self._class_name = None
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._fit_to_content)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(self.selector)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        layout.addWidget(self.scroll)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self._accept_value)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.trackers = {}
        self.selector.currentTextChanged.connect(self._show_class)
        selected = self.initial.get('type') or (choices[0] if len(choices) == 1 else None)
        if selected in choices:
            self.selector.setCurrentText(selected)
        self.selector.setVisible(len(choices) > 1)
        self._schedule_fit()

    def _schedule_fit(self):
        self._resize_timer.start(0)

    def _read(self):
        result = {}
        if self._class_name and 'type' in class_slot_constraints(self._class_name)['allowed']:
            result['type'] = self._class_name
        for slot in self.hidden_slots:
            if slot in self.initial:
                result[slot] = copy.deepcopy(self.initial[slot])
        for key, tracker in self.trackers.items():
            if callable(getattr(tracker, "get_value", None)):
                value = tracker.get_value()
            elif isinstance(tracker, QComboBox):
                value = tracker.currentText()
                if value == 'Select...':
                    value = ''
            else:
                value = tracker.text().strip()
            config = field_config(key, self._class_name)
            value = scalar_value(value, config)
            if not _blank(value) or not config['declared']:
                result[key] = value
        return result

    def _fit_to_content(self):
        """Size the dialog for visible fields, capped to the current screen."""
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        if available is None:
            max_width, max_height = 1100, 850
        else:
            max_width = max(360, available.width() - 48)
            max_height = max(260, available.height() - 64)

        container = self.scroll.widget()
        content = container.sizeHint() if container is not None else self.sizeHint()
        selector_height = self.selector.sizeHint().height() if self.selector.isVisible() else 0
        buttons = self.findChild(QDialogButtonBox)
        button_height = buttons.sizeHint().height() if buttons is not None else 44
        margins = self.layout().contentsMargins()
        desired_width = max(360, content.width() + margins.left() + margins.right() + 32)
        desired_height = (
            content.height() + selector_height + button_height
            + margins.top() + margins.bottom() + 36
        )
        width = min(max_width, desired_width)
        height = min(max_height, max(220, desired_height))
        self.setMaximumSize(max_width, max_height)
        self.setMinimumWidth(min(360, max_width))
        self.resize(width, height)
        self.scroll.setMinimumHeight(min(120, max(64, height - selector_height - button_height - 60)))

    def _relationship_panel(self, parent):
        rows = []
        if 'input' in self.relationship_summaries:
            required = field_config('input', self._class_name).get('required', False)
            rows.append(('input', f"Input connection{' *' if required else ''}", self.relationship_summaries['input']))
        if 'restart_at' in self.relationship_summaries:
            required = field_config('restart_at', self._class_name).get('required', False)
            rows.append(('restart_at', f"Repeat restart target{' *' if required else ''}", self.relationship_summaries['restart_at']))
        if not rows:
            return None
        panel = QWidget(parent)
        form = QFormLayout(panel)
        form.setContentsMargins(0, 4, 0, 8)
        form.setSpacing(8)
        for slot, label_text, value in rows:
            label = QLabel(str(value), panel)
            label.setObjectName(f'relationship_{slot}_value')
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            label.setToolTip('Manage this relationship by connecting graph ports.')
            label.setStyleSheet(
                'QLabel { color: #475569; background: #f1f5f9; '
                'border: 1px solid #d8dee8; border-radius: 4px; padding: 5px 8px; }'
            )
            form.addRow(label_text, label)
        return panel

    def _show_class(self, class_name):
        if self._class_name:
            self._drafts[self._class_name] = self._read()
        self._class_name = class_name if class_name in model_schema()['classes'] else None
        self.trackers = {}
        container = QWidget(self)
        content_layout = QVBoxLayout(container)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(8)
        form = QFormLayout()
        form.setSpacing(10)
        content_layout.addLayout(form)
        self.scroll.setWidget(container)
        if not self._class_name:
            self._schedule_fit()
            return
        rule_notes = self._conditional_requirement_notes(self._class_name)
        if rule_notes:
            note = QLabel('\n'.join(rule_notes), container)
            note.setObjectName('schema_conditional_requirements')
            note.setWordWrap(True)
            note.setStyleSheet(
                'QLabel { color: #475569; background: #f8fafc; '
                'border-left: 3px solid #6b4cff; padding: 7px 10px; }'
            )
            content_layout.insertWidget(0, note)
        initial = self._drafts.get(class_name, {})
        params = {
            **default_params(class_name),
            **{k: v for k, v in initial.items() if k != 'type' and k not in self.hidden_slots},
        }
        required_params = []
        optional_params = []
        for key, value in params.items():
            if key in self.hidden_slots:
                continue
            config = field_config(key, class_name)
            (required_params if config['required'] else optional_params).append((key, value, config))
        self.visible_slots = [key for key, _value, _config in required_params]
        self.advanced_slots = []

        def add_field(target_form, key, value, config):
            if needs_retention(config, value):
                widget = RetainedValueField(value, container)
            elif config['range'] in model_schema()['classes'] or config.get('multivalued'):
                widget = SchemaValueField(config, value, container)
            elif config['type'] == 'unit':
                widget = UnitValueField(config, value, container)
            elif config['type'] == 'dropdown':
                widget = QComboBox(container)
                widget.addItem('Select...'); widget.addItems(config['options'])
                if not _blank(value) and str(value) not in config['options']:
                    widget.addItem(str(value))
                widget.setCurrentText(str(value) if not _blank(value) else 'Select...')
            else:
                widget = QLineEdit(str(value) if value is not None else '', container)
                if config['range'] == 'integer':
                    widget.setValidator(QIntValidator(int(config.get('minimum', -999_999_999)), int(config.get('maximum', 999_999_999)), widget))
            widget.setObjectName(key)
            label = config['label'] + (' *' if config['required'] else '') + (' [undeclared; retained]' if not config['declared'] else '')
            target_form.addRow(label, widget)
            self.trackers[key] = widget

        for key, value, config in required_params:
            add_field(form, key, value, config)

        relationship_panel = self._relationship_panel(container)
        if relationship_panel is not None:
            content_layout.addWidget(relationship_panel)

        self.advanced_toggle = None
        self.advanced_container = None
        is_entity_form = range_is_subclass(class_name, 'ChemicalEntity')
        primary_optional = []
        advanced_optional = []
        if is_entity_form:
            primary_optional = [
                entry for entry in optional_params
                if entry[0] in _ENTITY_PRIMARY_OPTIONAL_FIELDS
            ]
            advanced_optional = [
                entry for entry in optional_params
                if entry[0] not in _ENTITY_PRIMARY_OPTIONAL_FIELDS
            ]
        else:
            primary_optional = optional_params

        for key, value, config in primary_optional:
            self.visible_slots.append(key)
            add_field(form, key, value, config)

        if advanced_optional:
            self.advanced_slots = [key for key, _value, _config in advanced_optional]
            self.advanced_toggle = QToolButton(container)
            self.advanced_toggle.setObjectName('advanced_options_toggle')
            self.advanced_toggle.setText(f'Advanced Options ({len(advanced_optional)})')
            self.advanced_toggle.setCheckable(True)
            self.advanced_toggle.setChecked(False)
            self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            self.advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
            self.advanced_container = QWidget(container)
            self.advanced_container.setObjectName('advanced_options_container')
            advanced_form = QFormLayout(self.advanced_container)
            advanced_form.setSpacing(10)
            self.advanced_container.setVisible(False)
            content_layout.addWidget(self.advanced_toggle)
            content_layout.addWidget(self.advanced_container)
            for key, value, config in advanced_optional:
                add_field(advanced_form, key, value, config)

            def toggle_advanced(checked):
                self.advanced_container.setVisible(checked)
                self.advanced_toggle.setArrowType(
                    Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
                )
                self._schedule_fit()

            self.advanced_toggle.toggled.connect(toggle_advanced)
        self._schedule_fit()

    @staticmethod
    def _conditional_requirement_notes(class_name):
        definition = model_schema()['classes'].get(class_name, {})
        notes = []
        alternatives = []
        for condition in definition.get('any_of', []) or []:
            slot_conditions = condition.get('slot_conditions', {}) if isinstance(condition, dict) else {}
            required_slots = [
                field_config(slot, class_name)['label']
                for slot, constraint in slot_conditions.items()
                if isinstance(constraint, dict) and constraint.get('required')
            ]
            if required_slots:
                alternatives.append(' or '.join(required_slots))
        if alternatives:
            notes.append('Provide at least one required option: ' + '; or '.join(alternatives) + '.')
        for rule in definition.get('rules', []) or []:
            if not isinstance(rule, dict):
                continue
            postconditions = rule.get('postconditions', {})
            if isinstance(postconditions, dict) and postconditions.get('slot_conditions'):
                description = str(rule.get('description', '')).strip()
                if description:
                    notes.append(description)
        return notes

    def _accept_value(self):
        if not self._class_name:
            QMessageBox.warning(self, 'Missing type', 'Select a type.')
            return
        try:
            value = self._read()
            validation_value = copy.deepcopy(value)
            for slot in self.hidden_slots:
                if slot in self.initial and slot not in self.deferred_required_slots:
                    validation_value[slot] = copy.deepcopy(self.initial[slot])
            for slot in self.deferred_required_slots:
                validation_value.pop(slot, None)
            ensure_six_meta_path_importer_compatibility()
            from linkml.validator import validate
            validation_schema = build_validation_schema()
            if self.deferred_required_slots:
                class_definition = validation_schema.get('classes', {}).get(self._class_name, {})
                slot_usage = class_definition.get('slot_usage', {})
                for slot in self.deferred_required_slots:
                    usage = slot_usage.get(slot)
                    if isinstance(usage, dict):
                        # The graph owns this relation and validates it when a
                        # connection is made. Do not require it while editing
                        # the independent action parameters.
                        usage.pop('required', None)
            result = validate(
                validation_value, schema=validation_schema,
                target_class=self._class_name, strict=True,
            )
            if result.results:
                QMessageBox.warning(self, 'Invalid value', '\n'.join(r.message for r in result.results))
                return
        except (ValueError, TypeError) as exc:
            QMessageBox.warning(self, 'Invalid value', str(exc))
            return
        self.value = value
        self.accept()
