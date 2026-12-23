"""Regression tests for run state, snapshots, gates, clean-up and the command line (each one failed before its fix)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import LIB, Sandbox

import orkestra_core.artifacts as ART
import orkestra_core.cliparse as CP
import orkestra_core.evidence as E
import orkestra_core.gates as G
import orkestra_core.memory as M
import orkestra_core.parallel_workers as PW
import orkestra_core.paths as P
import orkestra_core.planparse as PP
import orkestra_core.runs as R
import orkestra_core.snapshot as S
import orkestra_core.state as ST
import orkestra_core.util as U

SPEC = "# Spec\n\n- FR-001: x\n"


def symlinks_work(tmp: Path) -> bool:
    try:
        os.symlink("nowhere", str(tmp / "probe-link"))
    except (OSError, NotImplementedError):
        return False
    os.unlink(str(tmp / "probe-link"))
    return True


class RunCase(Sandbox):
    def open_run(self, git: bool = True, name: str = "demo"):
        self.proj = self.make_project(name, git=git)
        self.rid = R.start_run(self.proj, "t", "fix the add bug", "S", "interactive")["run_id"]
        self.rdir = P.run_dir(self.proj, self.rid)
        return self.proj

    def set_state(self, **kw):
        with ST.StateTxn(self.proj, self.rid) as st:
            st.update(kw)

    def gates(self, *gates):
        cfg = P.project_config(self.proj)
        cfg["gates"] = list(gates)
        P.save_project_config(self.proj, cfg)

    def by_path(self, items):
        return {x["path"]: x for x in items}


# ---------------------------------------------------------------- rollback and change attribution

class TestSnapshotSymlinks(RunCase):
    def setUp(self):
        super().setUp()
        if not symlinks_work(self.tmp):
            self.skipTest("no symlinks here")

    def test_rollback_all_never_deletes_the_file_a_new_link_points_to(self):
        self.open_run()
        os.symlink("calc.py", str(self.proj / "alias.py"))
        before = (self.proj / "calc.py").read_bytes()
        self.assertEqual(self.by_path(S.changed_files(self.proj, self.rdir)).get("alias.py", {}).get("change"), "created")
        S.rollback(self.proj, self.rdir, dry_run=False, include_all=True)
        self.assertTrue((self.proj / "calc.py").is_file())
        self.assertEqual((self.proj / "calc.py").read_bytes(), before)
        self.assertFalse(os.path.lexists(str(self.proj / "alias.py")))

    def test_rollback_all_restores_a_retargeted_link_as_a_link(self):
        proj = self.make_project("demo")
        (proj / "other.py").write_text("OTHER = 1\n")
        os.symlink("calc.py", str(proj / "alias.py"))
        self.git(proj, "add", "-A")
        self.git(proj, "commit", "-q", "-m", "link")
        rid = R.start_run(proj, "t", "r", "S", "interactive")["run_id"]
        os.unlink(str(proj / "alias.py"))
        os.symlink("other.py", str(proj / "alias.py"))
        S.rollback(proj, P.run_dir(proj, rid), dry_run=False, include_all=True)
        self.assertEqual((proj / "other.py").read_text(), "OTHER = 1\n")        # it used to be overwritten with "calc.py"
        self.assertTrue((proj / "alias.py").is_symlink())
        self.assertEqual(os.readlink(str(proj / "alias.py")), "calc.py")

    def test_a_link_that_was_there_at_the_start_is_not_a_change_of_the_run(self):
        proj = self.make_project("demo")
        os.symlink("calc.py", str(proj / "alias.py"))
        rid = R.start_run(proj, "t", "r", "S", "interactive")["run_id"]
        (proj / "calc.py").write_text("changed = 1\n")
        self.assertEqual([x["path"] for x in S.changed_files(proj, P.run_dir(proj, rid))], ["calc.py"])


class TestSnapshotGitStates(RunCase):
    def test_a_file_only_removed_from_the_index_is_not_deleted_by_rollback(self):
        self.open_run()
        before = (self.proj / "calc.py").read_bytes()
        self.git(self.proj, "rm", "--cached", "-q", "calc.py")
        S.rollback(self.proj, self.rdir, dry_run=False, include_all=True)
        self.assertTrue((self.proj / "calc.py").is_file())
        self.assertEqual((self.proj / "calc.py").read_bytes(), before)

    def test_a_staged_rename_is_a_created_and_a_deleted_file(self):
        self.open_run()
        self.git(self.proj, "mv", "calc.py", "sums.py")
        got = {k: v["change"] for k, v in self.by_path(S.changed_files(self.proj, self.rdir)).items()}
        self.assertEqual(got, {"calc.py": "deleted", "sums.py": "created"})
        S.rollback(self.proj, self.rdir, dry_run=False, include_all=True)
        self.assertTrue((self.proj / "calc.py").is_file())
        self.assertFalse((self.proj / "sums.py").exists())

    def test_rename_seen_in_the_worktree_does_not_shift_the_other_entries(self):
        self.open_run()
        (self.proj / "calc.py").rename(self.proj / "sums.py")
        self.git(self.proj, "add", "-N", "sums.py")
        (self.proj / "Makefile").write_text("test:\n\ttrue\n")
        got = {k: v["change"] for k, v in self.by_path(S.changed_files(self.proj, self.rdir)).items()}
        self.assertEqual(got, {"Makefile": "modified", "calc.py": "deleted", "sums.py": "created"})

    def test_rollback_goes_back_to_the_start_of_the_run_after_a_commit(self):
        self.open_run()
        before = (self.proj / "calc.py").read_bytes()
        (self.proj / "calc.py").write_text("half = 1\n")
        self.git(self.proj, "commit", "-aqm", "mid-run")
        (self.proj / "calc.py").write_text("half = 2\n")
        S.rollback(self.proj, self.rdir, dry_run=False, include_all=True)
        self.assertEqual((self.proj / "calc.py").read_bytes(), before)

    def test_rollback_never_deletes_a_changed_file_when_the_start_commit_is_unknown(self):
        self.open_run()
        base = S.load_baseline(self.rdir)
        base["head"] = None                                 # `git rev-parse` gave no answer when the run started
        U.write_json_atomic(self.rdir / "snapshot" / "baseline.json", base)
        (self.proj / "calc.py").write_text("half = 1\n")
        (self.proj / "new.py").write_text("x = 1\n")
        done = self.by_path(S.rollback(self.proj, self.rdir, dry_run=False, include_all=True))
        self.assertEqual((self.proj / "calc.py").read_text(), "half = 1\n")
        self.assertIn("UNRESTORABLE", done["calc.py"]["how"])
        self.assertFalse((self.proj / "new.py").exists())

    def test_a_commit_does_not_hide_removed_tests(self):
        self.open_run()
        (self.proj / "tests" / "test_calc.py").write_text("import unittest\n")
        self.git(self.proj, "commit", "-aqm", "mid-run")
        (self.proj / "tests" / "test_calc.py").write_text("import unittest  # x\n")
        problems = E.integrity_problems(self.proj, self.rid)
        self.assertTrue(any("test count dropped 1" in x for x in problems), problems)

    @unittest.skipIf(os.name == "nt", "no exec bit")
    def test_restored_script_keeps_its_exec_bit(self):
        proj = self.make_project("demo")
        (proj / "run.sh").write_text("#!/bin/sh\n")
        (proj / "run.sh").chmod(0o755)
        self.git(proj, "add", "-A")
        self.git(proj, "commit", "-q", "-m", "x")
        rid = R.start_run(proj, "t", "r", "S", "interactive")["run_id"]
        (proj / "run.sh").unlink()
        S.rollback(proj, P.run_dir(proj, rid), dry_run=False, include_all=True)
        self.assertTrue(os.access(str(proj / "run.sh"), os.X_OK))


class TestGitStatusFailure(RunCase):
    """`git status` that times out or breaks used to read as "nothing changed"."""

    @staticmethod
    def broken(real):
        def fake(project, *args, **kw):
            if args and args[0] == "status":
                return 127, b""
            return real(project, *args, **kw)
        return fake

    def test_verify_does_not_report_an_unchanged_tree(self):
        self.open_run()
        self.gates({"name": "t", "cmd": "exit 0"})
        R.gates_baseline(self.proj, self.rid)
        self.gates({"name": "t", "cmd": "exit 3"})
        (self.proj / "calc.py").write_text("broken = 1\n")
        with mock.patch.object(S, "_git", self.broken(S._git)):
            with self.assertRaises(OSError):
                R.gates_verify(self.proj, self.rid)

    def test_start_does_not_record_a_clean_baseline_over_uncommitted_work(self):
        proj = self.make_project("demo")
        (proj / "calc.py").write_text("my uncommitted work\n")
        with mock.patch.object(S, "_git", self.broken(S._git)):
            with self.assertRaises(OSError):
                R.start_run(proj, "t", "r", "S", "interactive")
        self.assertIsNone(ST.project_active_run(proj))


# ---------------------------------------------------------------- gates

class TestGates(RunCase):
    @unittest.skipIf(os.name == "nt", "POSIX sessions")
    def test_a_daemon_that_keeps_the_pipe_open_does_not_hang_the_runner(self):
        child = "import subprocess,sys;subprocess.Popen([sys.executable,'-c','import time;time.sleep(40)']," \
                "start_new_session=True);print('ok')"
        t0 = time.monotonic()
        cp = G._run_tree([sys.executable, "-c", child], cwd=str(self.tmp), env=dict(os.environ), timeout=60)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertEqual((cp.returncode, cp.stdout.strip()), (0, b"ok"))

    def test_a_gate_name_with_a_slash_or_a_colon_gets_a_log_file(self):
        self.open_run()
        self.gates({"name": "web/unit", "cmd": "exit 0"}, {"name": "api:lint", "cmd": "exit 0"})
        results, _ = R.gates_baseline(self.proj, self.rid)
        self.assertEqual([r["name"] for r in results], ["web/unit", "api:lint"])
        for r in results:
            self.assertTrue(Path(r["log"]).is_file())
            self.assertNotRegex(Path(r["log"]).name, r"[:/\\]")

    def test_two_gates_with_one_name_are_both_compared(self):
        self.open_run()
        self.gates({"name": "test", "cmd": "exit 0"}, {"name": "test", "cmd": "exit 0"})
        R.gates_baseline(self.proj, self.rid)
        self.gates({"name": "test", "cmd": "exit 1"}, {"name": "test", "cmd": "exit 0"})
        comparison, _ = R.gates_verify(self.proj, self.rid, full=True)
        self.assertFalse(comparison["ok"])
        self.assertEqual(comparison["regressions"], ["test"])

    def test_a_baseline_run_again_after_the_edits_cannot_lower_the_bar(self):
        self.open_run()
        flag = self.proj / "broken"
        cmd = f'"{sys.executable}" -c "import os,sys;sys.exit(os.path.exists(\'broken\'))"'
        self.gates({"name": "t", "cmd": cmd})
        R.gates_baseline(self.proj, self.rid)
        self.set_state(phase="implement")
        flag.write_text("x")
        R.gates_baseline(self.proj, self.rid)
        comparison, _ = R.gates_verify(self.proj, self.rid, full=True)
        self.assertEqual(comparison["regressions"], ["t"])

    def test_a_deletion_after_the_verify_needs_a_new_verify(self):
        self.open_run()
        self.gates({"name": "t", "cmd": "exit 0"})
        R.gates_baseline(self.proj, self.rid)
        (self.proj / "calc.py").write_text("x = 1\n")
        R.gates_verify(self.proj, self.rid)
        stale = "files changed after the last `orkestra gate verify` — run it again"
        st = ST.load_state(self.proj, self.rid)
        self.assertNotIn(stale, R.preconditions(self.proj, st, "review"))
        (self.proj / "Makefile").unlink()
        self.assertIn(stale, R.preconditions(self.proj, st, "review"))
        R.gates_verify(self.proj, self.rid)
        self.assertNotIn(stale, R.preconditions(self.proj, st, "review"))

    def test_deliver_needs_a_readable_gate_result(self):
        self.open_run()
        (self.rdir / "gates-verify.json").write_text('{"results": [')
        problems = R.preconditions(self.proj, ST.load_state(self.proj, self.rid), "deliver")
        self.assertTrue(any("gate verify" in x for x in problems), problems)


class TestGateCommands(unittest.TestCase):
    def detect(self, files, windows):
        folder = Path(tempfile.mkdtemp(prefix="orkestra-det-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for rel in files:
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text("import pytest\n" if rel.endswith(".py") else "", encoding="utf-8")
        with mock.patch.object(G, "_IS_WINDOWS", windows):
            return {g["name"]: g["cmd"] for g in G.detect(folder)}

    def test_windows_gets_commands_its_shell_can_start(self):
        py = ["requirements.txt", "tests/test_a.py"]
        self.assertEqual(self.detect(py, True)["pytest"], "python -m pytest -q")
        self.assertEqual(self.detect(py + [".venv/Scripts/python.exe"], True)["pytest"], ".venv\\Scripts\\python -m pytest -q")
        self.assertEqual(self.detect(["build.gradle", "gradlew", "gradlew.bat"], True)["gradle-test"], "gradlew.bat test --quiet")
        self.assertEqual(self.detect(["build.gradle", "gradlew"], True)["gradle-test"], "gradle test --quiet")
        self.assertEqual(self.detect(["pom.xml", "mvnw", "mvnw.cmd"], True)["maven-test"], "mvnw.cmd -q test")

    def test_other_systems_keep_theirs(self):
        self.assertEqual(self.detect(["requirements.txt", "tests/test_a.py"], False)["pytest"], "python3 -m pytest -q")
        self.assertEqual(self.detect(["build.gradle", "gradlew", "gradlew.bat"], False)["gradle-test"], "./gradlew test --quiet")
        self.assertEqual(self.detect(["pom.xml", "mvnw"], False)["maven-test"], "./mvnw -q test")

    def test_a_gate_that_runs_another_command_than_at_the_baseline_is_named(self):
        row = {"name": "test", "cmd": "npm test", "ok": True, "exit": 0, "timed_out": False, "duration_s": 1, "log": "", "tail": ""}
        self.assertEqual(G.compare([row], [dict(row)])["changed_commands"], [])
        other = G.compare([row], [dict(row, cmd="true")])
        self.assertEqual((other["ok"], other["changed_commands"]), (True, ["test"]))
        self.assertIn("changed_commands: test", G.format_results([dict(row, cmd="true")], other, [row]))


class TestEvidenceLogs(RunCase):
    def test_two_checks_with_one_label_in_one_second_keep_two_logs(self):
        self.open_run()
        with mock.patch.object(R.time, "time", return_value=1_700_000_000.0):
            logs = [R.run_evidence(self.proj, self.rid, "check", ["echo " + word]) for word in ("first", "second")]
        self.assertNotEqual(logs[0]["rel"], logs[1]["rel"])
        for log, word in zip(logs, ("first", "second")):
            self.assertIn(f"\n{word}", (self.rdir / log["rel"]).read_text(encoding="utf-8"))


class TestDependencyNames(Sandbox):
    def names(self, name, text):
        (self.tmp / name).write_text(text, encoding="utf-8")
        return G.dependency_sets(self.tmp)[name]

    def test_pyproject_extras_do_not_end_the_list(self):
        got = self.names("pyproject.toml", '[project]\ndependencies = [\n  "uvicorn[standard]>=0.2",  # don\'t pin ]\n'
                                           "  'httpx',\n  \"evil>1\",\n]\n[tool.x]\ny = [\"no\"]\n")
        self.assertEqual(got, ["evil", "httpx", "uvicorn"])

    def test_poetry_groups_count(self):
        got = self.names("pyproject.toml", '[tool.poetry.dependencies]\npython = "^3.9"\na = "1"\n\n'
                                           '[tool.poetry.group.dev.dependencies]\nb = "1"\n')
        self.assertEqual(got, ["a", "b"])

    def test_go_single_line_require_counts(self):
        got = self.names("go.mod", "module example.com/me/app\n\ngo 1.22\n\nrequire github.com/a/b v1.2.3\n")
        self.assertEqual(got, ["github.com/a/b"])


# ---------------------------------------------------------------- run state

class TestRunState(RunCase):
    def test_closing_an_old_run_again_leaves_the_current_one_registered(self):
        self.open_run()
        old = self.rid
        R.set_status(self.proj, old, "aborted", "x")
        new = R.start_run(self.proj, "u", "r", "S", "interactive")["run_id"]
        R.set_status(self.proj, old, "aborted", "again")
        self.assertEqual(ST.active_runs().get(str(self.proj)), new)
        link = P.okdir(self.proj) / "current"
        if symlinks_work(self.tmp):
            self.assertEqual(os.readlink(str(link)).replace("\\", "/"), f"features/{new}")

    def test_phase_next_does_not_move_a_closed_paused_or_blocked_run(self):
        self.open_run()
        for status in ("paused", "blocked", "aborted"):
            with self.subTest(status=status):
                self.set_state(status=status, phase="intake")
                with self.assertRaises(ST.OrkestraError):
                    R.phase_next(self.proj, self.rid)
                self.assertEqual(ST.load_state(self.proj, self.rid)["phase"], "intake")

    def test_start_survives_a_gitignore_that_is_not_utf8_and_keeps_its_bytes(self):
        proj = self.make_project("demo")
        raw = b"# caf\xe9\r\nbuild/\r\n"
        (proj / ".gitignore").write_bytes(raw)
        self.assertTrue(R.ensure_project_gitignore(proj))
        now = (proj / ".gitignore").read_bytes()
        self.assertTrue(now.startswith(raw))
        self.assertIn(b"\r\n.orkestra/\r\n", now)
        self.assertFalse(R.ensure_project_gitignore(proj))

    def test_worker_liveness_never_signals_a_process_on_windows(self):
        with mock.patch.object(U, "_IS_WINDOWS", True), mock.patch.object(PW.os, "kill") as kill:
            self.assertTrue(PW._alive(4242))
            self.assertFalse(PW._alive(0))
        kill.assert_not_called()


class TestPlanCycles(unittest.TestCase):
    PLAN = ("---\napproved_dependencies: []\n---\n# Plan\n\n"
            "### T001 — a\n- Files: `a.py` (new)\n- Depends on: {a}\n- Acceptance: FR-001\n- Test: pytest a\n\n"
            "### T002 — b\n- Files: `b.py` (new)\n- Depends on: {b}\n- Acceptance: FR-001\n- Test: pytest b\n")

    def test_a_dependency_cycle_is_a_plan_problem(self):
        self.assertEqual(PP.check_plan(SPEC, self.PLAN.format(a="none", b="T001")), [])
        for a, b in (("T002", "T001"), ("T001", "none")):
            got = PP.check_plan(SPEC, self.PLAN.format(a=a, b=b))
            self.assertTrue(any("cycle" in x for x in got), got)


# ---------------------------------------------------------------- memory

class TestMemoryFiles(RunCase):
    def test_parallel_lessons_are_all_kept(self):
        proj = self.make_project("demo")
        P.memory_dir(proj).mkdir(parents=True)
        go = self.tmp / "go"
        code = ("import sys,os,time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
                "import orkestra_core.memory as M\n"
                "while not os.path.exists(sys.argv[3]): time.sleep(0.005)\n"
                "for i in range(15): M.append_entry(Path(sys.argv[2]), 'LEARNINGS.md', 'r', f'{sys.argv[4]}-{i}')\n")
        env = dict(os.environ, ORKESTRA_LOCK_TIMEOUT="60")
        procs = [subprocess.Popen([sys.executable, "-c", code, str(LIB), str(proj), str(go), str(n)], env=env)
                 for n in range(4)]
        time.sleep(0.5)
        go.write_text("x")
        self.assertEqual([p.wait(120) for p in procs], [0] * 4)
        text = (P.memory_dir(proj) / "LEARNINGS.md").read_text(encoding="utf-8")
        self.assertEqual(sum(1 for ln in text.splitlines() if ln.startswith("- ")), 60)

    def test_feature_add_keeps_what_the_user_wrote_without_a_table(self):
        proj = self.make_project("demo")
        path = P.memory_dir(proj) / "FEATURES.md"
        saved = os.environ["ORKESTRA_LANG"]
        try:
            for lang in ("en", "tr"):
                os.environ["ORKESTRA_LANG"] = lang
                U.write_text_atomic(path, "# Features\n\n- my own note\n")
                M.feature_add(proj, "001-x", "T", "S", [])
                text = path.read_text(encoding="utf-8")
                self.assertIn("- my own note", text)
                self.assertEqual(text.count("# Features"), 1)
                self.assertRegex(text, r"\|---\|---\|---\|---\|---\|\n\| 001-x \|")
        finally:
            os.environ["ORKESTRA_LANG"] = saved


# ---------------------------------------------------------------- clean-up after a run

class TestArtifactCleanupKeepsSource(RunCase):
    def plant(self, proj, rel, text="x\n"):
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def test_a_source_folder_named_coverage_survives(self):
        for git in (True, False):
            with self.subTest(git=git):
                proj = self.make_project(f"p{git}", git=git)
                src = self.plant(proj, "src/coverage/policy.ts", "export const x = 1\n")
                report = self.plant(proj, "coverage/lcov.info", "TN:\n")
                ART.clean_project(proj)
                self.assertTrue(src.is_file())
                self.assertFalse(report.exists())

    def test_committed_files_are_never_removed(self):
        proj = self.make_project("demo")
        kept = self.plant(proj, "test-results/golden/expected.json", "{}")
        self.git(proj, "add", "-A")
        self.git(proj, "commit", "-q", "-m", "golden files")
        ART.clean_project(proj)
        self.assertTrue(kept.is_file())

    def test_an_ignored_coverage_folder_is_output_whatever_it_holds(self):
        proj = self.make_project("demo")
        (proj / ".gitignore").write_text("coverage/\n")
        out = self.plant(proj, "coverage/custom.txt")
        ART.clean_project(proj)
        self.assertFalse(out.exists())

    def test_a_link_with_an_artifact_name_does_not_delete_its_target(self):
        if not symlinks_work(self.tmp):
            self.skipTest("no symlinks here")
        proj = self.make_project("demo")
        src = self.plant(proj, "docs/report/index.md")
        os.symlink(os.path.join("docs", "report"), str(proj / "test-results"))
        ART.clean_project(proj)
        self.assertTrue(src.is_file())


# ---------------------------------------------------------------- command line

class TestRemainderOptions(unittest.TestCase):
    def test_equals_forms_before_the_dashes_are_options_not_the_command(self):
        ns = CP.parse(CP.build_parser(CP.QuietParser, localize=False),
                      ["tdd", "green", "T001", "--run=002-x", "--why=other runner", "--project=demo", "--", "pytest", "--run=1"])
        self.assertEqual(CP.split_remainder(ns, list(ns.command)), ["pytest", "--run=1"])
        self.assertEqual((ns.run, ns.why, ns.project), ("002-x", "other runner", "demo"))


if __name__ == "__main__":
    unittest.main()
