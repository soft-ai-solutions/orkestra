"""Baseline snapshots, change attribution and rollback — without any git writes.

Model:
  * At run start we record the working-tree baseline:
      - git repos: HEAD sha + every dirty/untracked path with its content hash, and a
        backup copy of each such file (so the user's uncommitted work is restorable).
      - non-git dirs: a content-hash manifest of project files.
  * Before the first Edit/Write of a path during a run, the PreToolUse hook backs up
    the original (or records that it did not exist).
  * "Changed by this run" = paths whose content differs from the baseline.
  * Rollback restores from backups, or from `git show <commit the run started at>:<path>`
    (read-only git), and deletes files the run created. It never runs a mutating git command.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .lazy import LazyModule
from .util import file_lock, is_relative_to, now_iso, read_json, sha256_file, write_json_atomic

shutil = LazyModule("shutil")              # imported on first use (the hooks rarely need either)
subprocess = LazyModule("subprocess")

MAX_BACKUP_BYTES = 8 * 1024 * 1024        # per file
MAX_BACKUP_TOTAL_BYTES = 300 * 1024 * 1024  # per baseline
MAX_BACKUP_FILES = 3000
MAX_SCAN_FILES = 25000
# untracked paths under these directories are tool output, never attributed to a run
NOISE_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".next",
              ".nuxt", ".turbo", ".cache", ".parcel-cache", "coverage", "Pods", "DerivedData", ".gradle", ".dart_tool",
              ".expo", ".svelte-kit", ".terraform", ".serverless", ".vercel", ".netlify"}
SKIP_DIRS = {
    ".git", ".orkestra", "node_modules", ".next", ".nuxt", ".svelte-kit", "dist", "build", "out",
    ".turbo", ".cache", ".parcel-cache", "coverage", ".venv", "venv", "env", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "target", ".gradle", ".dart_tool", "Pods",
    "DerivedData", ".expo", ".idea", ".vscode", "vendor", "bin", "obj", "Library", "Temp",
    ".terraform", ".serverless", ".vercel", ".netlify",
}

GIT_TIMEOUT = 60            # seconds; every git call orkestra makes is bounded


def git_env() -> Dict[str, str]:
    """Environment of every git call: read-only commands must not take .git/index.lock (the opportunistic index
    refresh of `git status` collides with the user's own `git add` / `git commit`)."""
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git(project: Path, *args: str, binary: bool = False, timeout: float = GIT_TIMEOUT,
         stdin: Optional[bytes] = None) -> Tuple[int, Any]:
    """(returncode, stdout). git missing, unusable or too slow is 127 with empty output: callers take the cautious path."""
    try:
        cp = subprocess.run(["git", "-C", str(project), *args], capture_output=True, timeout=timeout, env=git_env(),
                            input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return 127, b"" if binary else ""
    return cp.returncode, (cp.stdout if binary else cp.stdout.decode("utf-8", "replace"))


def is_git_repo(project: Path) -> bool:
    rc, out = _git(project, "rev-parse", "--is-inside-work-tree")
    return rc == 0 and out.strip() == "true"


def git_toplevel(project: Path) -> Optional[Path]:
    rc, out = _git(project, "rev-parse", "--show-toplevel")
    return Path(out.strip()) if rc == 0 and out.strip() else None


def git_blobs(project: Path, rels: Iterable[str], ref: Optional[str] = "HEAD") -> Dict[str, Optional[bytes]]:
    """Content at commit `ref` of project-relative paths from ONE `git cat-file --batch` (None: not in that commit, not
    a file, outside the repository, or git unavailable). Names `--batch` cannot carry (a newline) are asked for one by
    one. `ref` None = a repository that had no commit yet: nothing is known."""
    wanted = list(dict.fromkeys(rels))
    out: Dict[str, Optional[bytes]] = {rel: None for rel in wanted}
    if not wanted or not ref:
        return out
    top = git_toplevel(project)
    if top is None:
        return out
    proj, root = project.resolve(strict=False), top.resolve(strict=False)
    names: Dict[str, str] = {}
    for rel in wanted:
        try:
            # not resolved: the name of a symlink is asked for, not the file it points to
            names[rel] = Path(os.path.normpath(str(proj / rel))).relative_to(root).as_posix()
        except ValueError:
            continue                                        # outside the repository: unknown
    batch = [rel for rel, name in names.items() if "\n" not in name]
    single = [rel for rel, name in names.items() if "\n" in name]
    if batch:
        rc, data = _git(project, "cat-file", "--batch", binary=True, timeout=GIT_TIMEOUT,
                        stdin=b"".join(f"{ref}:{names[rel]}\n".encode("utf-8") for rel in batch))
        pos = 0
        for i, rel in enumerate(batch):
            end = data.find(b"\n", pos) if rc == 0 else -1
            if end < 0:                                     # git failed or the answer is cut short: ask one by one
                single += batch[i:]
                break
            header, pos = data[pos:end], end + 1
            parts = header.rsplit(b" ", 2)
            if header.endswith(b" missing") or len(parts) != 3 or not parts[2].isdigit():
                continue                                    # not in HEAD (or an answer we cannot read): unknown
            size = int(parts[2])
            if parts[1] == b"blob":
                out[rel] = data[pos:pos + size]
            pos += size + 1                                 # the object, then its trailing newline
    for rel in single:
        rc, blob = _git(project, "show", f"{ref}:{names[rel]}", binary=True)
        out[rel] = blob if rc == 0 else None
    return out


def _porcelain(project: Path, strict: bool = False) -> Dict[str, str]:
    """path (relative to project) -> 2-char status. Uses -z for robust parsing. A rename or copy is reported as its
    parts (new path `A `, old path `D `). When git gives no answer (timeout, broken index) the result is empty, which
    reads as "nothing changed": `strict` raises OSError instead, for callers that decide or record something by it."""
    rc, out = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".", binary=True)
    if rc != 0:
        if not strict:
            return {}
        raise OSError(f"`git status` failed or took longer than {GIT_TIMEOUT} s in {project} (exit {rc}): "
                      f"run it there, fix what it reports and try again")
    root = (git_toplevel(project) or project).resolve(strict=False)
    proj = project.resolve(strict=False)
    entries = out.decode("utf-8", "replace").split("\0")
    result: Dict[str, str] = {}

    def add(rel: str, status: str) -> None:
        abs_path = root / rel               # not resolved: a changed symlink is itself, never the file it points to
        if not is_relative_to(abs_path, proj):
            return
        relp = abs_path.relative_to(proj).as_posix()
        parts = Path(relp).parts
        if status == "??" and result.get(relp, "  ")[0] == "D":
            status = " M"                   # only taken out of the index (`git rm --cached`): the file is not new
        noisy = status == "??" and any(part in NOISE_DIRS for part in parts)
        if parts and parts[0] != ".orkestra" and not noisy:
            result[relp] = status

    i = 0
    while i < len(entries):
        e = entries[i]
        if not e:
            i += 1
            continue
        status, rel = e[:2], e[3:]
        if "R" in status or "C" in status:  # rename/copy (staged, or in the worktree): next entry is the source path
            i += 1
            if "R" in status and i < len(entries) and entries[i]:
                add(entries[i], "D ")
            status = "A "
        add(rel, status)
        i += 1
    return result


# An entry of the stat cache is trusted only when its mtime is at least this much older than the moment the cache
# file was written: a file edited within the clock granularity of its last hash can keep both size and mtime.
STAT_CACHE_MARGIN_NS = 2_000_000_000


def _load_stat_cache(cache_path: Path) -> Tuple[Dict[str, list], Dict[str, list]]:
    """(all entries, the trusted ones). The cache is {rel: [mtime_ns, size, sha256]}; anything else is ignored."""
    data = read_json(cache_path)
    if not isinstance(data, dict):
        return {}, {}
    try:
        written = Path(cache_path).stat().st_mtime_ns
    except OSError:
        return {}, {}
    entries = {rel: v for rel, v in data.items()
               if isinstance(v, list) and len(v) == 3 and isinstance(v[0], int) and isinstance(v[1], int)
               and isinstance(v[2], str)}
    return entries, {rel: v for rel, v in entries.items() if v[0] + STAT_CACHE_MARGIN_NS < written}


def _scan_manifest(project: Path, cache_path: Optional[Path] = None,
                   rehash: Optional[Any] = None) -> Dict[str, str]:
    """Content hashes of project files. Contains the key "\0incomplete" when the scan hit its cap.

    With `cache_path`, a file whose (mtime_ns, size) match a trusted cache entry is not read again; the cache is
    rewritten when anything changed. `rehash(rel)` names files that are always hashed (the ones orkestra tools
    wrote, test files): a same-size edit that keeps the mtime must never hide there."""
    manifest: Dict[str, str] = {}
    known, trusted = _load_stat_cache(cache_path) if cache_path else ({}, {})
    fresh: Dict[str, list] = {}
    dirty = False
    count = 0
    for root, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".tmp-")]
        for f in files:
            p = Path(root) / f
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size > MAX_BACKUP_BYTES:
                continue
            rel = p.relative_to(project).as_posix()
            hit = trusted.get(rel)
            if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size and not (rehash and rehash(rel)):
                h: Optional[str] = hit[2]
            else:
                h = sha256_file(p)
            if h:
                manifest[rel] = h
                fresh[rel] = [st.st_mtime_ns, st.st_size, h]
                # new, changed or still-untrusted entries: rewriting the cache moves its write time forward
                dirty = dirty or known.get(rel) != fresh[rel] or rel not in trusted
            count += 1
            if count >= MAX_SCAN_FILES:
                manifest["\0incomplete"] = "1"
                break
        else:
            continue
        break
    if cache_path and (dirty or set(known) != set(fresh)):
        try:
            write_json_atomic(cache_path, fresh)
        except OSError:
            pass                                            # a cache that cannot be written only costs time
    return manifest


def _fingerprint(p: Path) -> Optional[str]:
    """What a git path holds: the content hash of a file, `link:<target>` of a symlink, None when it is not there."""
    if p.is_symlink():
        return "link:" + os.readlink(str(p))
    return sha256_file(p) if p.is_file() else None


def take_baseline(project: Path, run_dir: Path) -> Dict[str, Any]:
    project = project.resolve(strict=False)
    snap = run_dir / "snapshot"
    files_dir = snap / "baseline-files"
    files_dir.mkdir(parents=True, exist_ok=True)
    info: Dict[str, Any] = {"at": now_iso(), "git": False, "head": None, "files": {}, "manifest": None}
    if is_git_repo(project):
        info["git"] = True
        rc, head = _git(project, "rev-parse", "HEAD")
        info["head"] = head.strip() if rc == 0 else None
        total_bytes = 0
        backups = 0
        for rel, status in _porcelain(project, strict=True).items():
            p = project / rel
            entry: Dict[str, Any] = {"status": status}
            if p.is_symlink():
                entry["sha256"] = _fingerprint(p)       # the target is the content: nothing to back up
            elif p.is_file():
                entry["sha256"] = sha256_file(p)
                size = p.stat().st_size
                if size <= MAX_BACKUP_BYTES and backups < MAX_BACKUP_FILES and total_bytes + size <= MAX_BACKUP_TOTAL_BYTES:
                    dest = files_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dest)
                    entry["backup"] = True
                    backups += 1
                    total_bytes += size
            else:
                entry["sha256"] = None  # deleted in working tree at baseline
            info["files"][rel] = entry
    else:
        info["manifest"] = _scan_manifest(project, snap / "stat-cache.json")
    write_json_atomic(snap / "baseline.json", info)
    return info


def load_baseline(run_dir: Path) -> Dict[str, Any]:
    return read_json(run_dir / "snapshot" / "baseline.json", default={}) or {}


def backup_before_edit(project: Path, run_dir: Path, abs_path: Path) -> None:
    """Called by the PreToolUse hook before Edit/Write. Idempotent per path. Parallel tool calls run as parallel
    hooks: the manifest is read-modified-written under its lock, and the "first writer keeps the true original" check
    is repeated inside the lock."""
    project = project.resolve(strict=False)
    abs_path = abs_path.resolve(strict=False)
    if not is_relative_to(abs_path, project):
        return
    rel = abs_path.relative_to(project).as_posix()
    if rel.startswith(".orkestra"):
        return
    manifest_path = run_dir / "snapshot" / "edits.json"
    if rel in (read_json(manifest_path, default={}) or {}):         # the common case (a path edited again): no lock
        return
    entry: Dict[str, Any] = {"at": now_iso(), "existed": abs_path.exists()}
    if abs_path.is_file():
        entry["sha256"] = sha256_file(abs_path)                     # hashing a big file stays outside the lock
    with file_lock(manifest_path):
        manifest = read_json(manifest_path, default={}) or {}
        if rel in manifest:                                         # another hook got here first: its copy is the original
            return
        if abs_path.is_file() and abs_path.stat().st_size <= MAX_BACKUP_BYTES:
            dest = run_dir / "snapshot" / "edits" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(abs_path, dest)
            entry["backup"] = True
        manifest[rel] = entry
        write_json_atomic(manifest_path, manifest)


def record_touch(project: Path, run_dir: Path, abs_path: Path) -> None:
    """PostToolUse: remember a path the run wrote (useful for non-git projects)."""
    project = project.resolve(strict=False)
    abs_path = abs_path.resolve(strict=False)
    if not is_relative_to(abs_path, project):
        return
    rel = abs_path.relative_to(project).as_posix()
    if rel.startswith(".orkestra"):
        return
    p = run_dir / "snapshot" / "touched.json"
    if rel in (read_json(p, default=[]) or []):                     # already recorded: no lock
        return
    with file_lock(p):
        data = read_json(p, default=[]) or []
        if rel not in data:
            data.append(rel)
            write_json_atomic(p, data)


def changed_files(project: Path, run_dir: Path, strict: bool = False) -> List[Dict[str, Any]]:
    """List of {path, change: modified|created|deleted} attributable to this run. `strict`: see _porcelain."""
    project = project.resolve(strict=False)
    base = load_baseline(run_dir)
    edits = read_json(run_dir / "snapshot" / "edits.json", default={}) or {}
    touched = read_json(run_dir / "snapshot" / "touched.json", default=[]) or []
    out: List[Dict[str, Any]] = []

    def cur_hash(rel: str) -> Optional[str]:
        p = project / rel
        return sha256_file(p) if p.is_file() else None

    if base.get("git"):
        now = _porcelain(project, strict)
        base_files: Dict[str, Any] = base.get("files", {})
        candidates = set(now) | set(base_files) | set(edits) | set(touched)
        for rel in sorted(candidates):
            if rel.startswith(".orkestra"):
                continue
            h_now = _fingerprint(project / rel)
            if rel in base_files:
                h_base = base_files[rel].get("sha256")
                if h_base and not h_base.startswith("link:"):
                    h_now = cur_hash(rel)           # recorded by content (an older version: links too)
                if h_now != h_base:
                    out.append({"path": rel, "change": _kind(h_base, h_now)})
            elif rel in now:
                status = now[rel]
                if status.strip() == "??" or status[0] == "A" or status[1] == "A":
                    out.append({"path": rel, "change": "created"})
                elif "D" in status:
                    out.append({"path": rel, "change": "deleted"})
                else:
                    out.append({"path": rel, "change": "modified"})
            elif rel in edits:
                e = edits[rel]
                if e.get("sha256") != h_now:
                    out.append({"path": rel, "change": _kind(e.get("sha256") if e.get("existed") else None, h_now)})
    else:
        manifest: Dict[str, str] = dict(base.get("manifest") or {})
        incomplete = bool(manifest.pop("\0incomplete", None))
        known = set(edits) | set(touched)
        from .evidence import is_test_path             # lazy: evidence imports this module
        current = _scan_manifest(project, run_dir / "snapshot" / "stat-cache.json",
                                 lambda rel: rel in known or is_test_path(rel))
        current_incomplete = bool(current.pop("\0incomplete", None))
        for rel in sorted(set(manifest) | set(current) | known):
            if (incomplete or current_incomplete) and rel not in known and (rel not in manifest or rel not in current):
                continue  # scan cap reached: only trust paths orkestra tools touched
            h_base = manifest.get(rel)
            if rel in edits and rel not in manifest:
                h_base = edits[rel].get("sha256") if edits[rel].get("existed") else None
            h_now = current[rel] if rel in current else cur_hash(rel)     # not hashed twice
            if h_base != h_now:
                out.append({"path": rel, "change": _kind(h_base, h_now)})
    return out


def _kind(h_base: Optional[str], h_now: Optional[str]) -> str:
    if h_base is None and h_now is not None:
        return "created"
    if h_base is not None and h_now is None:
        return "deleted"
    return "modified"


def _git_mode(project: Path, ref: Optional[str], rel: str) -> Optional[str]:
    """File mode of `rel` in commit `ref` ("100644", "100755", "120000" ...), "" when the commit does not have it, None
    when git gives no answer."""
    if not ref:
        return ""
    rc, out = _git(project, "ls-tree", "-z", ref, "--", Path(rel).as_posix(), binary=True)
    return out.split(b" ", 1)[0].decode("ascii", "replace") if rc == 0 else None


def _restore_from_git(project: Path, ref: str, rel: str, mode: str) -> bool:
    data = git_blobs(project, [rel], ref).get(rel)
    if data is None:
        return False
    target = project / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        target.unlink()                                 # writing would go through the link into another file
    if mode == "120000":
        if target.is_file():
            target.unlink()
        try:
            os.symlink(os.fsdecode(data), str(target))
            return True
        except OSError:
            pass                                        # no symlinks here: the plain file git itself would write
    target.write_bytes(data)
    if mode == "100755":
        target.chmod(target.stat().st_mode | 0o111)
    return True


def rollback(project: Path, run_dir: Path, dry_run: bool = True, include_all: bool = False) -> List[Dict[str, str]]:
    """Revert files to their pre-run state.

    Default scope = files orkestra tools edited/touched during the run (Edit/Write and detected shell writes).
    Other differences (e.g. a file the USER created meanwhile, or output of an undetected command) are listed
    with scope "extra" and only reverted with include_all=True. Before any overwrite/delete the current content
    is copied to <run>/rollback-<ts>/, so a rollback is itself reversible.
    """
    project = project.resolve(strict=False)
    base = load_baseline(run_dir)
    edits = read_json(run_dir / "snapshot" / "edits.json", default={}) or {}
    touched = set(read_json(run_dir / "snapshot" / "touched.json", default=[]) or [])
    safety = run_dir / f"rollback-{int(time.time())}"
    actions: List[Dict[str, str]] = []
    ref = base.get("head")                              # not HEAD: a commit made during the run holds the run's changes
    for item in changed_files(project, run_dir, strict=True):
        rel = item["path"]
        target = project / rel
        scope = "run" if (rel in edits or rel in touched) else "extra"
        bfile = (base.get("files") or {}).get(rel)
        action: Dict[str, str] = {"path": rel, "scope": scope}
        src: Optional[Path] = None
        link = ""
        mode: Optional[str] = ""
        if rel in edits and edits[rel].get("backup"):
            src = run_dir / "snapshot" / "edits" / rel
            action["how"] = "restore pre-edit copy"
        elif rel in edits and not edits[rel].get("existed"):
            action["how"] = "delete (created by this run)"
        elif bfile is not None:
            if bfile.get("backup"):
                src = run_dir / "snapshot" / "baseline-files" / rel
                action["how"] = "restore baseline copy (your uncommitted version)"
            elif bfile.get("sha256") is None:
                action["how"] = "delete (did not exist at baseline)"
            elif str(bfile["sha256"]).startswith("link:"):
                link = str(bfile["sha256"])[5:]
                action["how"] = "restore the symlink of the baseline"
            else:
                action["how"] = "UNRESTORABLE (no backup — file was too large)"
        elif base.get("git"):
            # no start commit on record and yet not a new file: unknown, which must never end in a deletion
            mode = _git_mode(project, ref, rel) if ref or item["change"] == "created" else None
            action["how"] = "UNRESTORABLE (git gave no answer)" if mode is None else (
                "restore from HEAD (git show, read-only)" if mode else "delete (did not exist at baseline)")
        else:
            action["how"] = "delete (did not exist at baseline)" if item["change"] == "created" \
                else "UNRESTORABLE (non-git, no backup)"
        actions.append(action)
        if dry_run or action["how"].startswith("UNRESTORABLE") or (scope == "extra" and not include_all):
            if scope == "extra" and not include_all and not dry_run:
                action["how"] += " — SKIPPED (not touched by orkestra; use --all)"
            continue
        if target.is_file() or target.is_symlink():
            keep = safety / rel
            keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, keep, follow_symlinks=False)
            action["saved"] = str(keep)
        if src is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()                         # the run put a link here: do not write through it
            shutil.copy2(src, target)
        elif link:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() or target.is_symlink():
                target.unlink()
            os.symlink(link, str(target))
        elif action["how"].startswith("delete"):
            if target.is_file() or target.is_symlink():
                target.unlink()
        elif action["how"].startswith("restore from HEAD"):
            if not _restore_from_git(project, str(ref), rel, str(mode)):
                action["how"] += " — FAILED"
    return actions
