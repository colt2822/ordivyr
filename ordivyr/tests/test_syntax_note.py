"""A write or edit that leaves a .py/.json file unparseable must say so in the tool result (small models otherwise report success on a broken file)."""
import pytest
from ordivyr import filetools as FT
from ordivyr.agentloop import ToolBox


@pytest.mark.parametrize("text,expect", [
    ("     1\tdef f():\n     2\t    return 1\n", "line number"),
    ("def f():\\n    return 1", "line breaks"),
    ("    def f():\n        return 1\n", "column 1"),
    ("def f(:\n", "does not parse"),
])
def test_broken_python_is_reported(text, expect):
    note = FT.syntax_note("a.py", text)
    assert "WARNING: a.py does not parse" in note and expect in note, note


def test_valid_or_unchecked_files_get_no_warning():
    assert FT.syntax_note("a.py", "def f():\n    return 1\n") == "" and FT.syntax_note("a.json", "{}") == "" and FT.syntax_note("a.md", "((( ") == ""
    assert "does not parse" in FT.syntax_note("a.json", "{")


def test_write_and_edit_results_carry_the_warning_and_checking_never_executes(tmp_path):
    box = ToolBox(tmp_path, write=True, web=False, ask=False)
    assert "does not parse" in box.call("write_file", {"path": "a.py", "content": "def f(:\n"})
    assert box.call("write_file", {"path": "a.py", "content": "open('ran', 'w')\n"}) == "wrote 17 characters to a.py" and not (tmp_path / "ran").exists()
    assert "does not parse" in box.call("edit_file", {"path": "a.py", "old_string": "'w')", "new_string": "'w'"})
