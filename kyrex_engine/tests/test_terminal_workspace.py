from unittest.mock import MagicMock

import pytest

from kyrex.core import PlaneExecute
from kyrex.toolbox import ToolBox


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    source = tmp_path / "project with spaces"
    clone = tmp_path / "clone"
    source.mkdir()
    clone.mkdir()
    monkeypatch.chdir(clone)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KYREX_TUI", "1")
    monkeypatch.setenv("PROJECT_SOURCE_ROOT", str(source))
    monkeypatch.setenv("WORKSPACE_ROOT", str(clone))
    return source, clone


def test_plain_folder_file_gate(terminal):
    source, clone = terminal
    tool = ToolBox(MagicMock())
    for path in ("index.html", str(source / "index.html"), "~/project with spaces/index.html"):
        assert tool.write_file_with_gate(path, "hello")["status"] == "ok"
        assert (clone / "index.html").read_text() == "hello"
        assert not (source / "index.html").exists()
        assert not (clone / "~").exists()
    assert "error" not in tool.edit_file("index.html", "hello", "updated")
    assert (clone / "index.html").read_text() == "updated"


def test_sibling_and_symlink_paths_denied(terminal):
    source, clone = terminal
    sibling = source.parent / "other"
    sibling.mkdir()
    (clone / "link").symlink_to(sibling, target_is_directory=True)
    tool = ToolBox(MagicMock())
    for path in ("../other/file", "~/other/file", str(sibling / "file"), "link/file"):
        assert "error" in tool.write_file_with_gate(path, "bad")
    assert not (sibling / "file").exists()


def test_resume_supplies_current_project(terminal):
    source, clone = terminal
    engine = PlaneExecute.__new__(PlaneExecute)
    engine.session = MagicMock()
    engine.session.history = [{"role": "system", "content": "## Working Directory: /old"}]
    system = engine._build_api_messages()[0]["content"]
    assert str(source) in system and str(clone) in system
    assert "write_file_with_gate" in system


def test_deletion_never_approves_wrong_directory(terminal, monkeypatch):
    source, clone = terminal
    monkeypatch.setattr("kyrex.toolbox._is_interactive", lambda: True)
    tool = ToolBox(MagicMock())
    for command in ("cd subdir && rm file", "cd subdir && cat <<EOF\nhello\nEOF\nrm file",
                    "rm ../other/file", f'rm "{source}/file"'):
        assert "error" in tool.run_command(command)
    tool._propose_deletion.assert_not_called()
