"""Tests for ReviewSession caching, hide_viewed filter, and CLI selection."""

import asyncio
import os
from pathlib import Path
from unittest.mock import MagicMock

from PyQt6.QtWidgets import QApplication
from textual.app import App
from textual.widgets import Label

from reviewtool.cli import build_arg_parser, select_frontend
from reviewtool.config import ConfigManager
from reviewtool.models import DiffHunk, DiffLine, FileDiff, FileEntry, ToolSpec
from reviewtool.state import ReviewSession
from reviewtool.tools import ToolRunResult
from reviewtool.ui_qt.dialogs import CommandOutputDialog, ToolOutputDialog
from reviewtool.ui_tui.app import CommandOutputModal, ReviewTuiApp, ToolOutputModal
from reviewtool.ui_tui.diff_pane import DiffOptionList
from reviewtool.vcs.base import VCSBackend


def test_session_diff_cache_and_hide_viewed_filter(tmp_path: Path) -> None:
    cfg = ConfigManager(
        config_path=tmp_path / "config.ini",
        tools_path=tmp_path / "tools.ini",
    )
    cfg.load()

    vcs = MagicMock(spec=VCSBackend)
    vcs.repo_root = tmp_path
    vcs.name = "git"
    vcs.supports_amend = True
    vcs.get_branch_or_info.return_value = "main"

    e1 = FileEntry(path="a.py", status="M", staged=False)
    e2 = FileEntry(path="b.py", status="M", staged=False)
    vcs.scan_status.return_value = ([e1, e2], [])

    sample_diff = FileDiff(
        path="a.py",
        hunks=[
            DiffHunk(
                old_start=1,
                old_count=1,
                new_start=1,
                new_count=1,
                lines=[DiffLine(kind="add", text="x = 1", new_lineno=1)],
            )
        ],
    )
    vcs.get_diff.return_value = sample_diff

    session = ReviewSession(vcs=vcs, config=cfg)
    session.rescan()
    assert vcs.get_diff.call_count == 1

    session.select_entry(e1)
    assert vcs.get_diff.call_count == 1

    session.set_viewed("a.py", True)
    assert len(session.visible_unstaged()) == 2
    assert session.select_adjacent_unstaged(1) == e2
    assert session.select_adjacent_unstaged(-1) == e1
    session.set_hide_viewed(True)
    assert [e.path for e in session.visible_unstaged()] == ["b.py"]


def test_session_maintains_alphabetical_sorting_on_stage_and_unstage(
    tmp_path: Path,
) -> None:
    cfg = ConfigManager(
        config_path=tmp_path / "config.ini",
        tools_path=tmp_path / "tools.ini",
    )
    cfg.load()

    vcs = MagicMock(spec=VCSBackend)
    vcs.repo_root = tmp_path
    vcs.name = "git"
    vcs.supports_amend = True
    vcs.get_branch_or_info.return_value = "main"

    u_a = FileEntry(path="a.py", status="M", staged=False)
    u_b = FileEntry(path="b.py", status="M", staged=False)
    u_c = FileEntry(path="c.py", status="M", staged=False)
    vcs.scan_status.return_value = ([u_c, u_a, u_b], [])
    vcs.get_diff.return_value = FileDiff(path="a.py", hunks=[])

    session = ReviewSession(vcs=vcs, config=cfg)
    session.rescan()
    assert [e.path for e in session.unstaged] == ["a.py", "b.py", "c.py"]

    vcs.scan_file_status.return_value = (
        None,
        FileEntry(path="c.py", status="M", staged=True),
    )
    session.stage_file("c.py")
    vcs.scan_file_status.return_value = (
        None,
        FileEntry(path="a.py", status="M", staged=True),
    )
    session.stage_file("a.py")
    vcs.scan_file_status.return_value = (
        None,
        FileEntry(path="b.py", status="M", staged=True),
    )
    session.stage_file("b.py")
    assert [e.path for e in session.staged] == ["a.py", "b.py", "c.py"]

    vcs.scan_file_status.return_value = (
        FileEntry(path="a.py", status="M", staged=False),
        None,
    )
    session.unstage_file("a.py")
    assert [e.path for e in session.unstaged] == ["a.py"]
    assert [e.path for e in session.staged] == ["b.py", "c.py"]


def test_cli_frontend_selection(tmp_path: Path) -> None:
    cfg = ConfigManager(
        config_path=tmp_path / "config.ini",
        tools_path=tmp_path / "tools.ini",
    )
    cfg.load()
    parser = build_arg_parser()

    args_tui = parser.parse_args(["--tui"])
    assert select_frontend(args_tui, cfg) == "tui"

    args_gui = parser.parse_args(["--gui"])
    assert select_frontend(args_gui, cfg) == "gui"


def test_tui_widgets_instantiate_and_render(tmp_path: Path) -> None:
    cfg = ConfigManager(
        config_path=tmp_path / "config.ini",
        tools_path=tmp_path / "tools.ini",
    )
    cfg.load()
    vcs = MagicMock(spec=VCSBackend)
    vcs.repo_root = tmp_path
    vcs.name = "git"
    vcs.supports_amend = True
    vcs.get_branch_or_info.return_value = "main"
    vcs.scan_status.return_value = ([], [])

    session = ReviewSession(vcs=vcs, config=cfg)
    app = ReviewTuiApp(session)
    assert app.session is session

    diff_pane = DiffOptionList(id="diff_list")
    sample_diff = FileDiff(
        path="a.py",
        hunks=[
            DiffHunk(
                old_start=1,
                old_count=1,
                new_start=1,
                new_count=1,
                lines=[DiffLine(kind="add", text="x = 1", new_lineno=1)],
            )
        ],
    )
    diff_pane.render_file_diff(
        sample_diff,
        render_mode="full",
        colors=cfg.colors,
        dark_theme=True,
    )
    assert diff_pane.styles.text_wrap == "nowrap"
    assert diff_pane.styles.text_overflow == "clip"
    assert diff_pane.option_count == 2
    assert diff_pane.copyable_text() == "@@ -1,1 +1,1 @@"

    diff_pane.highlighted = 1
    diff_pane.action_line_end()
    assert diff_pane.word_col == 5
    diff_pane.action_line_home()
    assert diff_pane.word_col == 1
    diff_pane.action_word_right()
    assert diff_pane.word_col == 5
    diff_pane.action_word_left()
    assert diff_pane.word_col == 1

    diff_pane.highlighted = 0
    diff_pane.action_cursor_up()
    assert diff_pane.highlighted == 0
    diff_pane.action_cursor_down()
    assert diff_pane.highlighted == 1
    diff_pane.action_cursor_down()
    assert diff_pane.highlighted == 1

    modal = CommandOutputModal("git push", runner=lambda: ("pushed", False))
    assert modal.cmd_str == "git push"
    assert modal._done is False

    tool = ToolSpec(key="t", name="Test", command="echo hi", mode="output")
    res = ToolRunResult(
        tool=tool, argv=["echo", "hi"], returncode=0, stdout="hi\n", stderr=""
    )
    t_modal = ToolOutputModal(res)
    assert t_modal.cmd_str == "echo hi"
    assert "hi" in t_modal.output


def test_command_output_dialog_warns_red_bold_on_error() -> None:
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    assert app is not None

    dlg = CommandOutputDialog("git push", running=True)
    assert dlg.header.text() == "<b>Running command</b>"

    dlg.set_result("pushed", is_error=False)
    assert dlg.header.text() == "<b>Running command — Succeeded</b>"

    dlg.set_result("rejected", is_error=True)
    assert dlg.header.text() == '<b style="color: red;">Running command — Failed</b>'

    tool = ToolSpec(key="t", name="Test", command="false", mode="output")
    res = ToolRunResult(
        tool=tool, argv=["false"], returncode=1, stdout="", stderr="boom\n"
    )
    t_dlg = ToolOutputDialog(res)
    assert (
        t_dlg.header.text() == '<b style="color: red;">Running command — Failed</b>'
    )


def test_command_output_modal_warns_red_bold_on_error() -> None:
    async def _run() -> None:
        app: App[None] = App()
        async with app.run_test() as pilot:
            err_modal = CommandOutputModal("git push", output="err", is_error=True)
            app.push_screen(err_modal)
            await pilot.pause()
            lbl = err_modal.query_one("#modal_cmd_lbl", Label)
            visual = lbl.visual
            assert str(visual) == "Running command — Failed"
            assert any(span.style == "bold red" for span in visual.spans)

            ok_modal = CommandOutputModal("git push", output="ok", is_error=False)
            app.push_screen(ok_modal)
            await pilot.pause()
            ok_lbl = ok_modal.query_one("#modal_cmd_lbl", Label)
            ok_visual = ok_lbl.visual
            assert str(ok_visual) == "Running command — Succeeded"
            assert not any(span.style == "bold red" for span in ok_visual.spans)

    asyncio.run(_run())
