"""Subversion (SVN) VCS backend with changelist + snapshot staging."""

import getpass
import hashlib
import os
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from reviewtool.diff import (
    apply_forward_hunk_to_lines,
    apply_reverse_hunk_to_lines,
    diff_bytes_to_file_diff,
    parse_unified_diff,
    synthesize_untracked_diff,
)
from reviewtool.models import FileDiff, FileEntry
from reviewtool.vcs.base import VCSBackend, VCSError

ENABLE_SVN_CHANGELIST_STAGING: bool = True
DEFAULT_SVN_CHANGELIST = "reviewtool-staged"

_SVN_STATUS_MAP: dict[str, str] = {
    "modified": "M",
    "added": "A",
    "deleted": "D",
    "unversioned": "?",
    "missing": "!",
    "replaced": "R",
    "conflicted": "C",
}


def _lines_to_bytes(lines: list[str], trailing_newline: bool) -> bytes:
    """Serialize text lines back to UTF-8 bytes preserving trailing newline."""
    text = "\n".join(lines)
    if trailing_newline and lines:
        text += "\n"
    return text.encode("utf-8")


class SvnBackend(VCSBackend):
    """Subversion backend using an SVN changelist paired with local stage snapshots.

    - Staged file membership is persisted in the SVN working copy via
      `svn changelist <changelist_name>`.
    - Staged file contents are snapshotted in a local cache directory so edits
      made after staging appear in Unstaged (`snapshot -> working copy`) while
      Staged shows `BASE -> snapshot`, and hunk/line staging works like Git.
    - Committing temporarily swaps working files with their staged snapshots
      during `svn commit --changelist <changelist_name>` and restores the newer
      working-copy edits afterward.
    """

    def __init__(
        self,
        repo_root: Path,
        changelist_name: str = DEFAULT_SVN_CHANGELIST,
        stage_dir: Path | None = None,
        enable_changelist_staging: bool | None = None,
    ) -> None:
        super().__init__(repo_root)
        self.changelist_name = changelist_name
        self._changelist_staging = (
            ENABLE_SVN_CHANGELIST_STAGING
            if enable_changelist_staging is None
            else enable_changelist_staging
        )
        self._staged_paths: set[str] = set()
        if stage_dir is not None:
            self._stage_dir = stage_dir.resolve()
        else:
            cache_root = Path(
                os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
            )
            repo_hash = hashlib.sha256(
                str(self.repo_root).encode("utf-8")
            ).hexdigest()[:16]
            self._stage_dir = (
                cache_root / "reviewtool" / "svn-stage" / repo_hash
            )
        self._snapshots_dir = self._stage_dir / "files"
        self._backup_dir = self._stage_dir / "commit-backup"

    @property
    def name(self) -> str:
        return "svn"

    @property
    def supports_amend(self) -> bool:
        return False

    def _run_svn(
        self,
        args: list[str],
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["svn", "--non-interactive", *args]
        proc = subprocess.run(
            cmd,
            cwd=self.repo_root,
            text=True,
            capture_output=True,
            check=False,
        )
        if check and proc.returncode != 0:
            parts = [
                p.strip()
                for p in (proc.stdout, proc.stderr)
                if p and p.strip()
            ]
            err = "\n".join(parts) or "svn command failed"
            raise VCSError(f"svn {' '.join(args)}:\n{err}")
        return proc

    def _run_svn_bytes(
        self,
        args: list[str],
        check: bool = False,
    ) -> subprocess.CompletedProcess[bytes]:
        cmd = ["svn", "--non-interactive", *args]
        proc = subprocess.run(
            cmd,
            cwd=self.repo_root,
            capture_output=True,
            check=False,
        )
        if check and proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise VCSError(f"svn {' '.join(args)}:\n{err or 'svn command failed'}")
        return proc

    def _snapshot_path(self, rel_path: str) -> Path:
        return self._snapshots_dir / rel_path

    def _write_snapshot(self, rel_path: str, data: bytes) -> None:
        snap = self._snapshot_path(rel_path)
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_bytes(data)

    def _remove_snapshot(self, rel_path: str) -> None:
        snap = self._snapshot_path(rel_path)
        if snap.is_file():
            snap.unlink()
            parent = snap.parent
            while parent != self._snapshots_dir and parent.is_dir():
                if any(parent.iterdir()):
                    break
                parent.rmdir()
                parent = parent.parent

    def _prune_stale_snapshots(self, active_staged: set[str]) -> None:
        if not self._snapshots_dir.is_dir():
            return
        for snap in list(self._snapshots_dir.rglob("*")):
            if not snap.is_file():
                continue
            rel = snap.relative_to(self._snapshots_dir).as_posix()
            if rel not in active_staged:
                self._remove_snapshot(rel)

    def _add_to_changelist(self, rel_path: str) -> None:
        self._run_svn(["changelist", self.changelist_name, "--", rel_path])

    def _remove_from_changelist(self, rel_path: str) -> None:
        self._run_svn(
            ["changelist", "--remove", "--", rel_path], check=False
        )

    def _get_base_bytes(self, rel_path: str, status: str) -> bytes | None:
        if status in ("A", "?"):
            return None
        proc = self._run_svn_bytes(
            ["cat", "-r", "BASE", "--", rel_path], check=False
        )
        if proc.returncode != 0:
            return None
        return proc.stdout

    def get_branch_or_info(self) -> str:
        proc = self._run_svn(["info", "--show-item", "relative-url"], check=False)
        rel_url = proc.stdout.strip()
        rev_proc = self._run_svn(["info", "--show-item", "revision"], check=False)
        rev = rev_proc.stdout.strip()
        if rel_url and rev:
            return f"{rel_url}@{rev}"
        return rel_url or (f"r{rev}" if rev else "svn")

    def scan_status(self) -> tuple[list[FileEntry], list[FileEntry]]:
        proc = self._run_svn(["status", "--xml"])
        if not self._changelist_staging:
            status_by_path = self._parse_status_xml(proc.stdout)
            self._staged_paths.intersection_update(status_by_path.keys())
            unstaged: list[FileEntry] = []
            staged: list[FileEntry] = []
            for path, code in sorted(status_by_path.items()):
                if path in self._staged_paths:
                    staged.append(FileEntry(path=path, status=code, staged=True))
                else:
                    unstaged.append(
                        FileEntry(path=path, status=code, staged=False)
                    )
            return unstaged, staged

        entries = self._parse_status_xml_entries(proc.stdout)

        unstaged = []
        staged = []
        active_staged: set[str] = set()

        for path, (code, cl_name) in sorted(entries.items()):
            u_entry, s_entry = self._classify_entry(path, code, cl_name)
            if u_entry is not None:
                unstaged.append(u_entry)
            if s_entry is not None:
                staged.append(s_entry)
                active_staged.add(path)

        self._prune_stale_snapshots(active_staged)
        return unstaged, staged

    def scan_file_status(
        self, rel_path: str
    ) -> tuple[FileEntry | None, FileEntry | None]:
        proc = self._run_svn(["status", "--xml", "--depth=empty", "--", rel_path])
        if not self._changelist_staging:
            status_by_path = self._parse_status_xml(proc.stdout)
            code = status_by_path.get(rel_path)
            if code is None:
                self._staged_paths.discard(rel_path)
                return None, None
            if rel_path in self._staged_paths:
                return None, FileEntry(path=rel_path, status=code, staged=True)
            return FileEntry(path=rel_path, status=code, staged=False), None

        entries = self._parse_status_xml_entries(proc.stdout)
        info = entries.get(rel_path)
        if info is None:
            self._remove_snapshot(rel_path)
            return None, None
        code, cl_name = info
        return self._classify_entry(rel_path, code, cl_name)

    def _classify_entry(
        self, rel_path: str, code: str, cl_name: str | None
    ) -> tuple[FileEntry | None, FileEntry | None]:
        if cl_name != self.changelist_name:
            self._remove_snapshot(rel_path)
            return FileEntry(path=rel_path, status=code, staged=False), None

        staged_entry = FileEntry(path=rel_path, status=code, staged=True)
        unstaged_entry: FileEntry | None = None
        snap_path = self._snapshot_path(rel_path)
        abs_path = self.repo_root / rel_path

        if code == "D":
            if abs_path.is_file():
                unstaged_entry = FileEntry(
                    path=rel_path, status="M", staged=False
                )
        elif snap_path.is_file():
            if abs_path.is_file():
                if snap_path.read_bytes() != abs_path.read_bytes():
                    unstaged_entry = FileEntry(
                        path=rel_path, status="M", staged=False
                    )
            else:
                unstaged_entry = FileEntry(
                    path=rel_path, status="!", staged=False
                )

        return unstaged_entry, staged_entry

    def _parse_status_xml(self, xml_text: str) -> dict[str, str]:
        """Parse `svn status --xml` returning `{rel_path: status_code}`."""
        return {
            path: code
            for path, (code, _cl) in self._parse_status_xml_entries(
                xml_text
            ).items()
        }

    def _parse_status_xml_entries(
        self, xml_text: str
    ) -> dict[str, tuple[str, str | None]]:
        """Parse `svn status --xml` returning `{rel_path: (code, changelist)}`."""
        result: dict[str, tuple[str, str | None]] = {}
        if not xml_text.strip():
            return result
        root = ET.fromstring(xml_text)

        containers: list[tuple[ET.Element, str | None]] = [
            (el, None) for el in root.findall("target")
        ]
        for cl_el in root.findall("changelist"):
            containers.append((cl_el, cl_el.attrib.get("name")))

        for container, cl_name in containers:
            for entry_el in container.findall("entry"):
                raw_path = entry_el.attrib.get("path", "")
                if not raw_path:
                    continue
                wc_el = entry_el.find("wc-status")
                if wc_el is None:
                    continue
                item = wc_el.attrib.get("item", "")
                props = wc_el.attrib.get("props", "none")
                norm_path = Path(raw_path).as_posix()
                abs_p = (self.repo_root / raw_path).resolve()

                code = _SVN_STATUS_MAP.get(item)
                if code is None and props in ("modified", "conflicted"):
                    code = "M"
                if (
                    code is None
                    and self._changelist_staging
                    and item == "normal"
                    and cl_name == self.changelist_name
                ):
                    snap = self._snapshot_path(norm_path)
                    if (
                        snap.is_file()
                        and abs_p.is_file()
                        and snap.read_bytes() != abs_p.read_bytes()
                    ):
                        code = "M"
                if code is None:
                    continue

                if abs_p.is_dir() and code == "?":
                    for child in sorted(abs_p.rglob("*")):
                        if child.is_file():
                            rel_child = child.relative_to(
                                self.repo_root
                            ).as_posix()
                            result[rel_child] = ("?", None)
                else:
                    result[norm_path] = (code, cl_name)
        return result

    def get_diff(
        self,
        entry: FileEntry,
        context_lines: int = 3,
        full_file: bool = False,
    ) -> FileDiff:
        abs_path = self.repo_root / entry.path
        if entry.status == "?" and not entry.staged:
            return synthesize_untracked_diff(abs_path, entry.path)

        if self._changelist_staging:
            snap_path = self._snapshot_path(entry.path)

            if entry.staged and snap_path.is_file():
                base_bytes = self._get_base_bytes(entry.path, entry.status)
                snap_bytes = snap_path.read_bytes()
                return diff_bytes_to_file_diff(
                    base_bytes,
                    snap_bytes,
                    entry.path,
                    context_lines=context_lines,
                    full_file=full_file,
                )

            if not entry.staged and snap_path.is_file():
                snap_bytes = snap_path.read_bytes()
                working_bytes = (
                    abs_path.read_bytes() if abs_path.is_file() else None
                )
                return diff_bytes_to_file_diff(
                    snap_bytes,
                    working_bytes,
                    entry.path,
                    context_lines=context_lines,
                    full_file=full_file,
                )

        ctx = 999999 if full_file else max(0, context_lines)
        proc = self._run_svn(
            ["diff", "-x", f"-U{ctx}", "--", entry.path], check=False
        )
        fdiff = parse_unified_diff(proc.stdout, entry.path)
        if abs_path.is_file():
            raw_bytes = abs_path.read_bytes()
            if b"\x00" not in raw_bytes[:8192]:
                fdiff.total_new_lines = len(
                    raw_bytes.decode("utf-8", errors="replace").splitlines()
                )
        return fdiff

    def get_working_file_lines(self, rel_path: str) -> list[str]:
        abs_path = self.repo_root / rel_path
        if not abs_path.is_file():
            return []
        return abs_path.read_text(encoding="utf-8", errors="replace").splitlines()

    def stage_file(self, rel_path: str) -> None:
        u_entry, s_entry = self.scan_file_status(rel_path)
        entry = u_entry or s_entry
        if entry is not None:
            if entry.status == "?":
                self._run_svn(["add", "--parents", "--", rel_path])
            elif entry.status == "!":
                self._run_svn(["rm", "--", rel_path])

        if not self._changelist_staging:
            self._staged_paths.add(rel_path)
            return

        abs_path = self.repo_root / rel_path
        if abs_path.is_file():
            self._write_snapshot(rel_path, abs_path.read_bytes())
        else:
            self._remove_snapshot(rel_path)

        self._add_to_changelist(rel_path)

    def unstage_file(self, rel_path: str) -> None:
        if not self._changelist_staging:
            self._staged_paths.discard(rel_path)
            return
        self._remove_snapshot(rel_path)
        self._remove_from_changelist(rel_path)

    def stage_all(self, entries: list[FileEntry]) -> None:
        for entry in entries:
            self.stage_file(entry.path)

    def unstage_all(self, entries: list[FileEntry]) -> None:
        for entry in entries:
            self.unstage_file(entry.path)

    def revert_file(self, entry: FileEntry) -> None:
        abs_path = self.repo_root / entry.path
        if not self._changelist_staging:
            self._staged_paths.discard(entry.path)
        else:
            snap_path = self._snapshot_path(entry.path)
            if not entry.staged and snap_path.is_file():
                abs_path.parent.mkdir(parents=True, exist_ok=True)
                abs_path.write_bytes(snap_path.read_bytes())
                return
            self._remove_snapshot(entry.path)
            self._remove_from_changelist(entry.path)

        if entry.status == "?":
            if abs_path.is_file() or abs_path.is_symlink():
                abs_path.unlink()
            return
        self._run_svn(["revert", "--", entry.path])
        if entry.status == "A" and (abs_path.is_file() or abs_path.is_symlink()):
            abs_path.unlink()

    def stage_hunk_or_lines(
        self,
        file_diff: FileDiff,
        hunk_index: int,
        selected_lines: set[int] | None = None,
    ) -> None:
        if not self._changelist_staging or file_diff.is_untracked:
            self.stage_file(file_diff.path)
            return
        if hunk_index < 0 or hunk_index >= len(file_diff.hunks):
            raise IndexError(f"Hunk index {hunk_index} out of range")

        rel_path = file_diff.path
        abs_path = self.repo_root / rel_path
        snap_path = self._snapshot_path(rel_path)

        u_entry, s_entry = self.scan_file_status(rel_path)
        entry = u_entry or s_entry
        status = entry.status if entry is not None else "M"
        if status == "?":
            self.stage_file(rel_path)
            return

        base_bytes = self._get_base_bytes(rel_path, status)
        if snap_path.is_file():
            pre_bytes = snap_path.read_bytes()
        else:
            pre_bytes = base_bytes if base_bytes is not None else b""

        if abs_path.is_file():
            trailing_newline = abs_path.read_bytes().endswith(b"\n")
        else:
            trailing_newline = pre_bytes.endswith(b"\n")

        pre_lines = pre_bytes.decode("utf-8", errors="replace").splitlines()
        new_lines = apply_forward_hunk_to_lines(
            pre_lines,
            file_diff.hunks[hunk_index],
            selected_line_indices=selected_lines,
        )
        new_snap_bytes = _lines_to_bytes(new_lines, trailing_newline)

        if base_bytes is not None and new_snap_bytes == base_bytes:
            self._remove_snapshot(rel_path)
            self._remove_from_changelist(rel_path)
            return

        self._write_snapshot(rel_path, new_snap_bytes)
        self._add_to_changelist(rel_path)

    def unstage_hunk_or_lines(
        self,
        file_diff: FileDiff,
        hunk_index: int,
        selected_lines: set[int] | None = None,
    ) -> None:
        if not self._changelist_staging:
            self.unstage_file(file_diff.path)
            return
        if hunk_index < 0 or hunk_index >= len(file_diff.hunks):
            raise IndexError(f"Hunk index {hunk_index} out of range")

        rel_path = file_diff.path
        abs_path = self.repo_root / rel_path
        snap_path = self._snapshot_path(rel_path)

        u_entry, s_entry = self.scan_file_status(rel_path)
        entry = s_entry or u_entry
        status = entry.status if entry is not None else "M"
        base_bytes = self._get_base_bytes(rel_path, status)

        if snap_path.is_file():
            cur_snap_bytes = snap_path.read_bytes()
        elif abs_path.is_file():
            cur_snap_bytes = abs_path.read_bytes()
        else:
            self.unstage_file(rel_path)
            return

        trailing_newline = cur_snap_bytes.endswith(b"\n")
        cur_lines = cur_snap_bytes.decode("utf-8", errors="replace").splitlines()
        new_lines = apply_reverse_hunk_to_lines(
            cur_lines,
            file_diff.hunks[hunk_index],
            selected_line_indices=selected_lines,
        )
        new_snap_bytes = _lines_to_bytes(new_lines, trailing_newline)

        if (base_bytes is None and not new_lines) or (
            base_bytes is not None and new_snap_bytes == base_bytes
        ):
            self._remove_snapshot(rel_path)
            self._remove_from_changelist(rel_path)
            return

        self._write_snapshot(rel_path, new_snap_bytes)

    def revert_hunk_or_lines(
        self,
        file_diff: FileDiff,
        hunk_index: int,
        selected_lines: set[int] | None = None,
        staged: bool = False,
    ) -> None:
        if hunk_index < 0 or hunk_index >= len(file_diff.hunks):
            raise IndexError(f"Hunk index {hunk_index} out of range")
        rel_path = file_diff.path
        abs_path = self.repo_root / rel_path
        if not abs_path.is_file():
            return

        if self._changelist_staging and staged:
            snap_path = self._snapshot_path(rel_path)
            if snap_path.is_file():
                if snap_path.read_bytes() != abs_path.read_bytes():
                    raise VCSError(
                        "Cannot revert staged hunk while the file has unstaged "
                        "edits. Unstage or revert unstaged edits first."
                    )

        raw_text = abs_path.read_text(encoding="utf-8", errors="replace")
        trailing_newline = raw_text.endswith("\n")
        working_lines = raw_text.splitlines()
        hunk = file_diff.hunks[hunk_index]
        updated_lines = apply_reverse_hunk_to_lines(
            working_lines, hunk, selected_line_indices=selected_lines
        )
        new_bytes = _lines_to_bytes(updated_lines, trailing_newline)
        abs_path.write_bytes(new_bytes)

        if self._changelist_staging and staged:
            u_entry, s_entry = self.scan_file_status(rel_path)
            entry = s_entry or u_entry
            status = entry.status if entry is not None else "M"
            base_bytes = self._get_base_bytes(rel_path, status)
            if (base_bytes is None and not updated_lines) or (
                base_bytes is not None and new_bytes == base_bytes
            ):
                self._remove_snapshot(rel_path)
                self._remove_from_changelist(rel_path)
            else:
                self._write_snapshot(rel_path, new_bytes)

    def format_commit_command(
        self,
        message: str,
        staged_entries: list[FileEntry],
        amend: bool = False,
    ) -> str:
        if not self._changelist_staging:
            paths = [entry.path for entry in staged_entries]
            args = [
                "svn",
                "--non-interactive",
                "commit",
                "-m",
                message.strip(),
                "--",
                *paths,
            ]
            return shlex.join(args)
        args = [
            "svn",
            "--non-interactive",
            "commit",
            "--changelist",
            self.changelist_name,
            "-m",
            message.strip(),
        ]
        return shlex.join(args)

    def commit(
        self,
        message: str,
        staged_entries: list[FileEntry],
        amend: bool = False,
    ) -> str:
        if amend:
            raise VCSError("Subversion does not support amending commits.")
        msg = message.strip()
        if not msg:
            raise VCSError("Commit message cannot be empty.")
        if not staged_entries:
            raise VCSError("No staged files selected for SVN commit.")

        if not self._changelist_staging:
            paths = [entry.path for entry in staged_entries]
            proc = self._run_svn(["commit", "-m", msg, "--", *paths])
            for path in paths:
                self._staged_paths.discard(path)
            parts = [
                p.strip() for p in (proc.stdout, proc.stderr) if p and p.strip()
            ]
            return "\n".join(parts) or "OK"

        swapped: list[tuple[Path, Path, bytes, float]] = []
        try:
            for entry in staged_entries:
                abs_path = self.repo_root / entry.path
                snap_path = self._snapshot_path(entry.path)
                if snap_path.is_file() and abs_path.is_file():
                    working_bytes = abs_path.read_bytes()
                    snap_bytes = snap_path.read_bytes()
                    if working_bytes != snap_bytes:
                        backup_path = self._backup_dir / entry.path
                        backup_path.parent.mkdir(parents=True, exist_ok=True)
                        backup_path.write_bytes(working_bytes)
                        abs_path.write_bytes(snap_bytes)
                        swapped.append(
                            (
                                abs_path,
                                backup_path,
                                working_bytes,
                                abs_path.stat().st_mtime,
                            )
                        )

            proc = self._run_svn(
                ["commit", "--changelist", self.changelist_name, "-m", msg]
            )
        finally:
            for abs_path, backup_path, working_bytes, snap_mtime in swapped:
                abs_path.write_bytes(working_bytes)
                if abs_path.stat().st_mtime <= snap_mtime:
                    new_mtime = max(time.time(), snap_mtime + 1.0)
                    os.utime(abs_path, (new_mtime, new_mtime))
                if backup_path.is_file():
                    backup_path.unlink()

        for entry in staged_entries:
            self._remove_snapshot(entry.path)

        parts = [
            p.strip() for p in (proc.stdout, proc.stderr) if p and p.strip()
        ]
        return "\n".join(parts) or "OK"

    def get_last_commit_message(self) -> str:
        return ""

    def get_signoff_line(self) -> str:
        user = getpass.getuser()
        return f"Signed-off-by: {user}"
