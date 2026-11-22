"""Application entry point shared by source, installed and frozen launches."""

import sys

from PySide6.QtWidgets import QApplication

import labprogen.resources_rc  # registers the compiled Qt resources
from labprogen.ui.editor import Editor
from labprogen.complex.actions import get_complex_action_registry, load_complex_actions_config

STYLESHEET = """
QApplication {
    font-family: 'Segoe UI', 'Ubuntu', sans-serif;
}

QMainWindow, QDialog, QWidget {
    background-color: #f5f7fa;
}

QPushButton {
    background-color: #6b4cff;
    color: white;
    border: none;
    border-radius: 6px;
    padding: 10px 16px;
    font-weight: 600;
    font-size: 13px;
    min-height: 36px;
}

QPushButton:hover {
    background-color: #7d5cff;
}

QPushButton:pressed {
    background-color: #5a3de8;
}

/* Style for zoom buttons specifically */
QPushButton#zoom_in, QPushButton#zoom_out {
    background-color: rgba(107, 76, 255, 150);
    color: white;
    border-radius: 3px;
    font-size: 14px;
    font-weight: bold;
    min-width: 24px;
    max-width: 24px;
    min-height: 24px;
    max-height: 24px;
    padding: 0px;
}

QPushButton#zoom_in:hover, QPushButton#zoom_out:hover {
    background-color: rgba(107, 76, 255, 255);
}

QPushButton#zoom_in:pressed, QPushButton#zoom_out:pressed {
    background-color: #5a3de8;
}

QLineEdit, QComboBox {
    background-color: white;
    color: #2c3e50;
    border: 1px solid #d0d4db;
    border-radius: 5px;
    padding: 8px 12px;
    font-size: 13px;
    min-height: 20px;
}

QComboBox {
    combobox-popup: 0;
}

QLineEdit:focus, QComboBox:focus {
    border: 2px solid #6b4cff;
    padding: 7px 11px;
}

/* Custom drop-down area styling */
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 30px;
    border-left: 1px solid #d0d4db;
    border-top-right-radius: 5px;
    border-bottom-right-radius: 5px;
    background-color: #f8f9fb;
}

QComboBox::drop-down:hover {
    background-color: #f0f2f5;
}

/* Original MIT-licensed arrow, rendered from resources/icons/arrow_down_mit.svg */
QComboBox::down-arrow {
    image: url(":/icons/arrow_down_mit.png");
    subcontrol-origin: padding;
    subcontrol-position: center;
    width: 12px;
    height: 12px;
}

QComboBox::down-arrow:on {
    image: url(":/icons/arrow_down_mit.png");
}

/* Dropdown list styling */
QComboBox QAbstractItemView {
    background-color: white;
    color: #2c3e50;
    border: 1px solid #d0d4db;
    selection-background-color: #f0f2f5;
    selection-color: #6b4cff;
    outline: none;
}

QComboBox QAbstractItemView::item {
    min-height: 30px;
}

QFormLayout {
    spacing: 12px;
}

QLabel {
    font-weight: 500;
    color: #2c3e50;
    font-size: 13px;
}

QDialog {
    background-color: #f5f7fa;
}

QGraphicsView {
    background-color: #ffffff;
    border: 1px solid #e0e4eb;
    border-radius: 8px;
    outline: none;
}

/* Context Menu styling */
QMenu {
    background-color: #ffffff;
    color: #2c3e50;
    border: 1px solid #d0d4db;
    border-radius: 4px; 
    padding: 4px 0px; 
}

QMenu::item {
    padding: 6px 24px 6px 20px;
    background-color: transparent;
}

QMenu::item:selected {
    background-color: #f0f2f5;
    color: #6b4cff;
}

QMenu::item:disabled {
    color: #a1a8b3;
    background-color: transparent;
}

QMenu::separator {
    height: 1px;
    background: #e0e4eb;
    margin: 4px 8px;
}

/* Keep schema-driven dialog fields readable and consistent across widgets. */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit, QTimeEdit {
    background-color: #ffffff;
    color: #243247;
    border: 1px solid #b8c2d1;
    border-radius: 5px;
    padding: 7px 10px;
    min-height: 22px;
    selection-background-color: #6b4cff;
    selection-color: #ffffff;
}

QPlainTextEdit, QTextEdit {
    background-color: #ffffff;
    color: #243247;
    border: 1px solid #b8c2d1;
    border-radius: 5px;
    padding: 8px;
    selection-background-color: #6b4cff;
    selection-color: #ffffff;
}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,
QDateEdit:focus, QTimeEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {
    border: 2px solid #6b4cff;
}

QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled,
QDoubleSpinBox:disabled, QPlainTextEdit:disabled, QTextEdit:disabled {
    background-color: #eef1f5;
    color: #687589;
    border-color: #d5dbe4;
}

QLineEdit[readOnly="true"] {
    background-color: #f1f3f7;
    color: #526074;
    border: 1px solid #c7cfdb;
}

QCheckBox {
    color: #243247;
    spacing: 8px;
}

QCheckBox::indicator {
    width: 17px;
    height: 17px;
    border: 1px solid #8794a7;
    border-radius: 4px;
    background: #ffffff;
}

QCheckBox::indicator:hover { border-color: #6b4cff; }
QCheckBox::indicator:checked {
    image: url(":/icons/checkmark.svg");
    background-color: #ffffff;
    border-color: #5538e8;
}

QCheckBox:disabled { color: #788497; }
QCheckBox::indicator:disabled { background: #eef1f5; border-color: #d5dbe4; }

QToolButton#advanced_options_toggle {
    background-color: #e8e4ff;
    color: #382394;
    border: 1px solid #b9aaff;
    border-radius: 6px;
    padding: 4px 8px;
    font-weight: 600;
    text-align: left;
}

QToolButton#advanced_options_toggle:hover { background-color: #d8ceff; }
QToolButton#advanced_options_toggle:checked {
    background-color: #d0c4ff;
    color: #2b1a7a;
    border-color: #8b72ee;
}

QDialogButtonBox QPushButton {
    min-width: 84px;
    padding: 7px 14px;
}
"""

def main() -> int:
    """Create the editor and run the Qt event loop."""
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)
    load_complex_actions_config(get_complex_action_registry())
    editor = Editor(primary_graph_mode=True)
    editor.container.show()
    return app.exec()
