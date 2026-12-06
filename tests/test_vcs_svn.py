"""Tests for SvnBackend XML parsing, changelist+snapshot staging, and commits."""

import shutil
import subprocess
from pathlib import Path

import pytest

from reviewtool.config import ConfigManager
from reviewtool.state import ReviewSession
from reviewtool.vcs import svn as svn_mod
from reviewtool.vcs.svn import DEFAULT_SVN_CHANGELIST, SvnBackend

SAMPLE_SVN_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<status>
<target path=".">
<entry path="foo.py">
<wc-status item="modified" revision="3" props="none">
<commit revision="2"><author>adi</author></commit>
</wc-status>
</entry>
<entry path="new_file.py">
<wc-status item="unversioned" props="none"></wc-status>
</entry>
</target>
</status>
"""

SAMPLE_SVN_CHANGELIST_XML = f"""\
<?xml version="1.0" encoding="UTF-8"?>
<status>
<target path=".">
<entry path="unstaged.py">
<wc-status item="modified" revision="3" props="none"></wc-status>
</entry>
</target>
<changelist name="{DEFAULT_SVN_CHANGELIST}">
<entry path="staged.py">
<wc-status item="modified" revision="3" props="none"></wc-status>
</entry>
</changelist>
<changelist name="other-cl">
<entry path="other.py">
<wc-status item="modified" revision="3" props="none"></wc-status>
</entry>
</changelist>
</status>
"""


def _init_svn_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo_dir = tmp_path / "svn_repo"
    wc_dir = tmp_path / "wc"
    subprocess.run(["svnadmin", "create", str(repo_dir)], check=True)
    repo_url = f"file://{repo_dir.resolve()}"
    subprocess.run(
        ["svn", "checkout", repo_url, str(wc_dir)],
        check=True,
        capture_output=True,
    )
    return repo_dir, wc_dir


def _make_session(
    wc_dir: Path, tmp_path: Path, stage_dir: Path | None = None
) -> ReviewSession:
    svn = SvnBackend(wc_dir, stage_dir=stage_dir or (tmp_path / "stage_cache"))
    cfg = ConfigManager(
        config_path=tmp_path / "config.ini",
        tools_path=tmp_path / "tools.ini",
    )
    cfg.load()
    session = ReviewSession(vcs=svn, config=cfg)
    session.rescan()
    return session


def test_svn_parse_status_xml(tmp_path: Path) -> None:
    (tmp_path / "foo.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "new_file.py").write_text("b = 2\n", encoding="utf-8")
    svn = SvnBackend(tmp_path, stage_dir=tmp_path / "stage")
    parsed = svn._parse_status_xml(SAMPLE_SVN_XML)
    assert parsed == {"foo.py": "M", "new_file.py": "?"}


def test_svn_parse_status_xml_changelists(tmp_path: Path) -> None:
    for name in ("unstaged.py", "staged.py", "other.py"):
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    svn = SvnBackend(tmp_path, stage_dir=tmp_path / "stage")
    entries = svn._parse_status_xml_entries(SAMPLE_SVN_CHANGELIST_XML)
    assert entries == {
        "unstaged.py": ("M", None),
        "staged.py": ("M", DEFAULT_SVN_CHANGELIST),
        "other.py": ("M", "other-cl"),
    }


@pytest.mark.skipif(
    shutil.which("svn") is None or shutil.which("svnadmin") is None,
    reason="svn/svnadmin CLI not installed",
)
def test_svn_changelist_stage_edit_since_and_commit_snapshot(
    tmp_path: Path,
) -> None:
    _repo_dir, wc_dir = _init_svn_repo(tmp_path)

    (wc_dir / "hello.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    subprocess.run(["svn", "add", "hello.py"], cwd=wc_dir, check=True)
    subprocess.run(
        ["svn", "commit", "-m", "init"],
        cwd=wc_dir,
        check=True,
        capture_output=True,
    )

    # First edit -> stage it
    (wc_dir / "hello.py").write_text("x = 5\ny = 2\n", encoding="utf-8")
    (wc_dir / "extra.py").write_text("z = 3\n", encoding="utf-8")

    stage_dir = tmp_path / "stage_cache"
    session = _make_session(wc_dir, tmp_path, stage_dir=stage_dir)
    assert [e.path for e in session.unstaged] == ["extra.py", "hello.py"]
    assert session.staged == []

    session.stage_file("hello.py")
    assert [e.path for e in session.staged] == ["hello.py"]
    assert [e.path for e in session.unstaged] == ["extra.py"]

    # Confirm hello.py is in the real SVN changelist
    cl_status = subprocess.run(
        ["svn", "status", "--xml"],
        cwd=wc_dir,
        text=True,
        capture_output=True,
        check=True,
    )
    assert f'name="{DEFAULT_SVN_CHANGELIST}"' in cl_status.stdout

    # Now make a second edit (same byte length as staged snapshot!) after staging
    (wc_dir / "hello.py").write_text("x = 5\ny = 9\n", encoding="utf-8")

    # Re-open a fresh session to verify persistence across restarts
    session2 = _make_session(wc_dir, tmp_path, stage_dir=stage_dir)
    assert [e.path for e in session2.staged] == ["hello.py"]
    assert [e.path for e in session2.unstaged] == ["extra.py", "hello.py"]

    # Staged diff shows only BASE -> staged snapshot (x = 1 -> x = 5)
    staged_entry = next(e for e in session2.staged if e.path == "hello.py")
    s_diff = session2.select_entry(staged_entry)
    assert s_diff is not None
    s_added = [ln.text for ln in s_diff.hunks[0].lines if ln.kind == "add"]
    s_deleted = [ln.text for ln in s_diff.hunks[0].lines if ln.kind == "del"]
    assert s_deleted == ["x = 1"]
    assert s_added == ["x = 5"]

    # Unstaged diff shows only staged snapshot -> working copy (y = 2 -> y = 9)
    unstaged_entry = next(e for e in session2.unstaged if e.path == "hello.py")
    u_diff = session2.select_entry(unstaged_entry)
    assert u_diff is not None
    u_added = [ln.text for ln in u_diff.hunks[0].lines if ln.kind == "add"]
    u_deleted = [ln.text for ln in u_diff.hunks[0].lines if ln.kind == "del"]
    assert u_deleted == ["y = 2"]
    assert u_added == ["y = 9"]

    # Commit should commit ONLY the staged snapshot and keep y = 9 unstaged
    session2.commit("Update x to 5")
    assert session2.staged == []
    assert [e.path for e in session2.unstaged] == ["extra.py", "hello.py"]

    base_after = subprocess.run(
        ["svn", "cat", "-r", "BASE", "hello.py"],
        cwd=wc_dir,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    assert base_after == "x = 5\ny = 2\n"
    assert (wc_dir / "hello.py").read_text(encoding="utf-8") == "x = 5\ny = 9\n"

    # Unstaged diff after commit still shows y = 2 -> y = 9
    u_after = next(e for e in session2.unstaged if e.path == "hello.py")
    u_after_diff = session2.select_entry(u_after)
    assert u_after_diff is not None
    assert [
        ln.text for ln in u_after_diff.hunks[0].lines if ln.kind == "add"
    ] == ["y = 9"]


@pytest.mark.skipif(
    shutil.which("svn") is None or shutil.which("svnadmin") is None,
    reason="svn/svnadmin CLI not installed",
)
def test_svn_partial_line_staging_unstaging_and_revert(
    tmp_path: Path,
) -> None:
    _repo_dir, wc_dir = _init_svn_repo(tmp_path)

    (wc_dir / "app.py").write_text(
        "def one():\n    return 1\n\ndef two():\n    return 2\n",
        encoding="utf-8",
    )
    subprocess.run(["svn", "add", "app.py"], cwd=wc_dir, check=True)
    subprocess.run(
        ["svn", "commit", "-m", "init"],
        cwd=wc_dir,
        check=True,
        capture_output=True,
    )

    (wc_dir / "app.py").write_text(
        "def one():\n    return 10\n    # extra line\n\ndef two():\n    return 2\n",
        encoding="utf-8",
    )

    session = _make_session(wc_dir, tmp_path)
    app_entry = next(e for e in session.unstaged if e.path == "app.py")
    fdiff = session.select_entry(app_entry)
    assert fdiff is not None
    assert len(fdiff.hunks) == 1

    # Stage only lines 1 & 2 (-return 1, +return 10), leaving `# extra line` unstaged
    session.stage_hunk_or_lines(0, selected_lines={1, 2})
    assert [e.path for e in session.staged] == ["app.py"]
    assert [e.path for e in session.unstaged] == ["app.py"]

    staged_app = next(e for e in session.staged if e.path == "app.py")
    s_diff = session.select_entry(staged_app)
    assert s_diff is not None
    assert [ln.text for ln in s_diff.hunks[0].lines if ln.kind == "add"] == [
        "    return 10"
    ]

    unstaged_app = next(e for e in session.unstaged if e.path == "app.py")
    u_diff = session.select_entry(unstaged_app)
    assert u_diff is not None
    assert [ln.text for ln in u_diff.hunks[0].lines if ln.kind == "add"] == [
        "    # extra line"
    ]

    # Revert unstaged file restores working copy to staged snapshot (keeps staged!)
    session.revert_file(unstaged_app)
    assert session.unstaged == []
    assert [e.path for e in session.staged] == ["app.py"]
    assert (
        (wc_dir / "app.py").read_text(encoding="utf-8")
        == "def one():\n    return 10\n\ndef two():\n    return 2\n"
    )

    # Unstage the hunk -> moves back to unstaged and clears changelist
    staged_app = next(e for e in session.staged if e.path == "app.py")
    session.select_entry(staged_app)
    session.unstage_hunk_or_lines(0)
    assert session.staged == []
    assert [e.path for e in session.unstaged] == ["app.py"]


@pytest.mark.skipif(
    shutil.which("svn") is None or shutil.which("svnadmin") is None,
    reason="svn/svnadmin CLI not installed",
)
def test_svn_staged_then_reverted_working_copy_to_base(
    tmp_path: Path,
) -> None:
    _repo_dir, wc_dir = _init_svn_repo(tmp_path)

    (wc_dir / "f.py").write_text("a = 1\n", encoding="utf-8")
    subprocess.run(["svn", "add", "f.py"], cwd=wc_dir, check=True)
    subprocess.run(
        ["svn", "commit", "-m", "init"],
        cwd=wc_dir,
        check=True,
        capture_output=True,
    )

    (wc_dir / "f.py").write_text("a = 2\n", encoding="utf-8")
    session = _make_session(wc_dir, tmp_path)
    session.stage_file("f.py")

    # Edit working copy back to BASE content
    (wc_dir / "f.py").write_text("a = 1\n", encoding="utf-8")
    session.rescan()
    assert [e.path for e in session.staged] == ["f.py"]
    assert [e.path for e in session.unstaged] == ["f.py"]

    # Committing commits staged snapshot (a = 2) and leaves working copy at a = 1
    session.commit("Commit a = 2")
    assert session.staged == []
    assert [e.path for e in session.unstaged] == ["f.py"]
    assert (wc_dir / "f.py").read_text(encoding="utf-8") == "a = 1\n"
    base_after = subprocess.run(
        ["svn", "cat", "-r", "BASE", "f.py"],
        cwd=wc_dir,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    assert base_after == "a = 2\n"


@pytest.mark.skipif(
    shutil.which("svn") is None or shutil.which("svnadmin") is None,
    reason="svn/svnadmin CLI not installed",
)
def test_svn_changelist_staging_gate_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svn_mod, "ENABLE_SVN_CHANGELIST_STAGING", False)
    _repo_dir, wc_dir = _init_svn_repo(tmp_path)

    (wc_dir / "hello.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    subprocess.run(["svn", "add", "hello.py"], cwd=wc_dir, check=True)
    subprocess.run(
        ["svn", "commit", "-m", "init"],
        cwd=wc_dir,
        check=True,
        capture_output=True,
    )

    (wc_dir / "hello.py").write_text("x = 5\ny = 2\n", encoding="utf-8")
    stage_dir = tmp_path / "stage_cache"
    session = _make_session(wc_dir, tmp_path, stage_dir=stage_dir)
    session.stage_file("hello.py")

    assert [e.path for e in session.staged] == ["hello.py"]
    assert session.unstaged == []
    assert not stage_dir.exists()

    cl_status = subprocess.run(
        ["svn", "status", "--xml"],
        cwd=wc_dir,
        text=True,
        capture_output=True,
        check=True,
    )
    assert DEFAULT_SVN_CHANGELIST not in cl_status.stdout

    # Subsequent edit stays in staged (no snapshot split when gate is off)
    (wc_dir / "hello.py").write_text("x = 5\ny = 9\n", encoding="utf-8")
    session.rescan()
    assert [e.path for e in session.staged] == ["hello.py"]
    assert session.unstaged == []

    session.commit("Commit full working file")
    assert session.staged == []
    assert session.unstaged == []
    base_after = subprocess.run(
        ["svn", "cat", "-r", "BASE", "hello.py"],
        cwd=wc_dir,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    assert base_after == "x = 5\ny = 9\n"
