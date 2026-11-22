"""Keep the source tree free of the disallowed en dash character."""

from pathlib import Path


def _forbidden_character_lines(text: str) -> list[int]:
    forbidden = chr(0x2013)
    return [number for number, line in enumerate(text.splitlines(), 1) if forbidden in line]


def test_textual_working_tree_has_no_en_dash():
    root = Path(__file__).resolve().parents[1]
    ignored_parts = {
        ".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache",
        ".ruff_cache", "node_modules",
    }
    violations = []

    for path in root.rglob("*"):
        if not path.is_file() or any(part in ignored_parts for part in path.parts):
            continue
        try:
            content = path.read_bytes()
            if b"\0" in content:
                continue
            text = content.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line_number in _forbidden_character_lines(text):
            violations.append(f"{path.relative_to(root)}:{line_number}")

    assert not violations, "Remove the en dash from textual working-tree files: " + ", ".join(violations)


def test_unicode_policy_detects_a_controlled_forbidden_character():
    controlled_occurrence = "Repeat input: " + chr(0x2013) + " target"
    assert _forbidden_character_lines(controlled_occurrence) == [1]
