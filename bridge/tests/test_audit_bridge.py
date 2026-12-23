"""Bridge defects found by reading it against its own promises: one driver per job, a cancel that always wins, replies
to blocked jobs, only the job's own run is aborted, atomic state files, and an HTTP layer that survives odd input."""
from __future__ import annotations

import http.client
import io
import itertools
import json
import os
import plistlib
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from test_bridge_turns import B, QUICK, SLEEPY, TurnBase, t, wait_for


class JobBase(TurnBase):
    def setUp(self):
        super().setUp()
        self.second = itertools.count()

    def job(self, **over):
        job = {"id": over.pop("id", None) or uuid.uuid4().hex[:12], "project": "demo", "project_path": str(self.proj), "chat_id": "7",
               "session_id": "11111111-2222-3333-4444-555555555555", "status": "awaiting_user",
               "created": f"2026-01-01T00:00:{next(self.second):02d}+0000",      # B.now() has whole seconds only
               "turns": [{"at": B.now(), "prompt": "x"}], "last_message": "?", "engine": "claude"}
        job.update(over)
        B.save_job(job)
        return job

    def stop_all(self):
        for proc in list(B._procs.values()):
            B._stop_turn(proc)
        wait_for(lambda: not B._procs)


class OneDriver(JobBase):
    def test_two_replies_at_the_same_moment_start_one_agent(self):
        cfg = self.cfg(self.agent(SLEEPY))
        job = self.job()
        self.addCleanup(self.stop_all)
        started, errors, gate = [], [], threading.Barrier(2)
        real = B._start_turn

        def prepare(cfg_, job_, *a, **k):
            time.sleep(0.2)                         # a slow engine check widens the window two requests can meet in
            return real_prepare(cfg_, job_, *a, **k)

        def count(cfg_, job_, prep):
            started.append(job_["id"])
            real(cfg_, job_, prep)

        def answer(text):
            mine = B.load_job(job["id"])            # what the HTTP handler does
            gate.wait()
            try:
                B.reply_job(cfg, mine, text)
            except ValueError as exc:
                errors.append(str(exc))

        real_prepare = B._prepare_turn
        with mock.patch.object(B, "_prepare_turn", prepare), mock.patch.object(B, "_start_turn", count):
            threads = [threading.Thread(target=answer, args=(x,)) for x in ("yes", "no")]
            [x.start() for x in threads]
            [x.join(30) for x in threads]
        self.assertEqual(len(started), 1)
        self.assertEqual(errors, [t("bridge.job.still_running")])

    def test_a_reply_that_cannot_start_leaves_the_job_answerable(self):
        job = self.job()
        with mock.patch.object(B, "_prepare_turn", side_effect=RuntimeError("engine check failed")):
            with self.assertRaises(RuntimeError):
                B.reply_job(self.cfg("claude"), dict(job), "go on")
        self.assertEqual(B.load_job(job["id"])["status"], "awaiting_user")


class CancelWins(JobBase):
    def cancel_during(self, call, job_id):
        """Cancel the job while `call` is inside its slow engine check."""
        real = B._prepare_turn

        def prepare(cfg_, job_, *a, **k):
            out = real(cfg_, job_, *a, **k)
            B.cancel_job(B.load_job(job_id))
            return out

        with mock.patch.object(B, "_prepare_turn", prepare), mock.patch.object(B.subprocess, "run"):
            call()
        self.addCleanup(self.stop_all)
        self.assertEqual(B.load_job(job_id)["status"], "cancelled")
        self.assertNotIn(job_id, B._procs)

    def test_while_a_reply_is_starting(self):
        job = self.job()
        cfg = self.cfg(self.agent(SLEEPY))
        self.cancel_during(lambda: B.reply_job(cfg, B.load_job(job["id"]), "go on"), job["id"])

    def test_while_a_new_session_is_created_for_a_failover(self):
        job = self.job(status="running", engine="cursor", profile={"name": "c", "engine": "cursor", "index": 0})

        def new_session(*a, **k):                   # a Cursor chat takes seconds to create
            B.save_job(dict(B.load_job(job["id"]), status="cancelled"))
            return "fresh-session"

        with mock.patch.object(B.EN, "new_session", new_session), mock.patch.object(B, "cursor_bin", lambda cfg: "agent"), \
                mock.patch.object(B.FB, "resolve_bin", lambda prof: "agent"), \
                mock.patch.object(B, "_prepare_turn", return_value=None) as prepare:
            B.failover_now(self.cfg("claude"), job["id"])
        self.assertEqual(B.load_job(job["id"])["status"], "cancelled")
        prepare.assert_not_called()

    def test_over_an_engine_that_is_not_ready(self):
        job = self.job(status="running", engine="copilot")

        def not_ready(cfg):
            B.save_job(dict(B.load_job(job["id"]), status="cancelled"))
            return "no hooks"

        with mock.patch.object(B, "copilot_ready", not_ready):
            B.resume_now(self.cfg("claude"), job["id"])
        self.assertEqual(B.load_job(job["id"])["status"], "cancelled")
        self.assertEqual(self.notified, [])


class TurnEnd(JobBase):
    @unittest.skipIf(os.name == "nt", "the fake engine is a #! script driven through a POSIX process group")
    def test_a_failure_after_the_agent_exits_does_not_leave_the_job_running(self):
        job = self.job()
        cfg = self.cfg(self.agent(QUICK))
        with mock.patch.object(B, "latest_run_state", side_effect=RuntimeError("state unreadable")):
            B.reply_job(cfg, job, "go on")
            got = wait_for(lambda: B.load_job(job["id"])["status"] != "running" and B.load_job(job["id"]))
        self.assertTrue(got, "the job stayed running for ever and blocked its project")
        self.assertEqual(got["status"], "awaiting_user", got)
        self.assertIn("state unreadable", got["last_message"])


class CancelScope(JobBase):
    def cli(self, *args):
        env = dict(os.environ, ORKESTRA_HOME=str(self.home), ORKESTRA_WORKSPACE=str(self.ws))
        return subprocess.run([sys.executable, str(B.ORKESTRA_BIN), *args, "-p", str(self.proj)], capture_output=True,
                              encoding="utf-8", env=env, timeout=120)

    def status_of(self, rid):
        return json.loads((self.proj / ".orkestra" / "runs" / rid / "state.json").read_text(encoding="utf-8"))["status"]

    def test_only_the_run_of_the_job_is_aborted(self):
        first = B.R.open_run_for_request(self.proj, "fix the login page", engine="claude", mode="headless")["run_id"]
        self.cli("abort", "finished by hand")
        self.assertEqual(self.status_of(first), "aborted")
        second = B.R.open_run_for_request(self.proj, "the person's own work", engine="claude", mode="interactive")["run_id"]
        self.assertNotEqual(first, second)

        B.cancel_job(self.job(run_id=first))
        self.assertEqual(self.status_of(second), "active", "cancelling a bridge job stopped somebody else's run")

        B.cancel_job(self.job(run_id=second))
        self.assertEqual(self.status_of(second), "aborted")


class BlockedJobs(JobBase):
    """A blocked or paused job still waits for its person: the notification says so and /jobs/<id>/reply takes it."""

    def test_plain_text_answers_a_blocked_or_paused_job(self):
        for lang in ("en", "tr"):
            for status in ("blocked", "paused"):
                with self.subTest(lang=lang, status=status), B.i18n.use_lang(lang):
                    job = self.job(status=status)
                    with mock.patch.object(B, "run_turn") as run:
                        answer = B.handle_command(self.cfg("claude"), "7", "try again")
                    self.assertEqual(run.call_args[0][2], "try again")
                    self.assertEqual(answer, t("bridge.cmd.resumed", project="demo", id=job["id"]))

    def test_a_question_comes_before_a_blocked_job(self):
        self.job(id="aaaaaaaaaaaa", project="other", status="awaiting_user", created="2026-01-01T00:00:00+0000")
        self.job(id="bbbbbbbbbbbb", status="blocked", created="2026-01-02T00:00:00+0000")
        self.assertEqual(B.waiting_job("7")["id"], "aaaaaaaaaaaa")

    def test_a_blocked_job_replaced_by_a_newer_one_is_history(self):
        self.job(id="aaaaaaaaaaaa", status="blocked", created="2026-01-01T00:00:00+0000")
        self.job(id="bbbbbbbbbbbb", status="done", created="2026-01-02T00:00:00+0000")
        self.assertIsNone(B.waiting_job("7"))
        self.assertIsNone(B.waiting_job("8"))

    def test_cancel_reaches_a_blocked_job(self):
        job = self.job(status="blocked")
        with mock.patch.object(B.subprocess, "run"):
            answer = B.handle_command(self.cfg("claude"), "7", "/cancel")
        self.assertEqual(answer, t("bridge.cmd.cancelled", id=job["id"]))
        self.assertEqual(B.load_job(job["id"])["status"], "cancelled")


class StateFiles(JobBase):
    def test_parallel_saves_never_fail_or_mix(self):
        path, errors = self.home / "x.json", []

        def save(n):
            try:
                for _ in range(40):
                    B.save_json(path, {"n": n, "pad": str(n) * 5000})
            except Exception as exc:
                errors.append(repr(exc))

        threads = [threading.Thread(target=save, args=(n,)) for n in range(6)]
        [x.start() for x in threads]
        [x.join(60) for x in threads]
        self.assertEqual(errors, [])
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["pad"], str(data["n"]) * 5000)
        self.assertEqual([p.name for p in self.home.glob("x.json*")], ["x.json"])

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_the_token_file_is_private_from_its_first_byte(self):
        seen = []
        real = os.replace

        def replace(src, dst):
            seen.append(stat.S_IMODE(os.stat(src).st_mode))
            real(src, dst)

        old = os.umask(0)
        try:
            with mock.patch.object(B.os, "replace", replace), mock.patch.object(B.os, "chmod", lambda *a: None):
                B.save_json(self.home / "secret.json", {"token": "x"})
        finally:
            os.umask(old)
        self.assertEqual(seen, [0o600])

    def test_a_damaged_job_file_does_not_take_the_bridge_down(self):
        good = self.job()
        (B.JOBS_DIR / "aaaaaaaaaaaa.json").write_text("{", encoding="utf-8")
        (B.JOBS_DIR / "bbbbbbbbbbbb.json").write_text("[]", encoding="utf-8")
        (B.JOBS_DIR / "cccccccccccc.json").write_text("{}", encoding="utf-8")
        self.assertEqual([j["id"] for j in B.list_jobs()], [good["id"]])
        self.assertIsNone(B.load_job("aaaaaaaaaaaa"))
        self.assertIsNone(B.load_job("bbbbbbbbbbbb"))
        B.recover_jobs()


class QuietServer(unittest.TestCase):
    def test_it_starts_without_asking_dns_for_this_machines_name(self):
        with mock.patch("socket.getfqdn", side_effect=AssertionError("DNS was asked")):
            server = B.make_server("127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.assertEqual((server.server_name, server.server_port), server.server_address[:2])

    def test_a_page_closed_mid_reply_prints_nothing_but_a_real_error_does(self):
        server = B.make_server("127.0.0.1", 0)
        self.addCleanup(server.server_close)
        for error, printed in ((BrokenPipeError(), False), (ConnectionResetError(), False), (ValueError("x"), True)):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                try:
                    raise error
                except Exception:
                    server.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(bool(err.getvalue()), printed, repr(error))


class Http(JobBase):
    def serve(self, host="127.0.0.1"):
        server = B.make_server(host, 0)
        handler = mock.patch.object(B.Handler, "cfg", dict(self.cfg("claude"), token="secret-token"))
        handler.start()
        self.addCleanup(handler.stop)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def raw(self, port, head):
        with socket.create_connection(("127.0.0.1", port), timeout=20) as s:
            s.sendall(head)
            data = b""
            while True:                             # the answer must come while our side stays open
                part = s.recv(4096)
                if not part:
                    return data
                data += part

    def test_a_token_with_foreign_bytes_is_refused_not_crashed(self):
        port = self.serve()
        got = self.raw(port, b"GET /jobs HTTP/1.0\r\nAuthorization: Bearer \xc5\x9fifre\r\n\r\n")
        self.assertIn(b" 401 ", got.split(b"\r\n", 1)[0])

    def test_a_bad_content_length_is_answered_at_once(self):
        port = self.serve()
        for length in (b"-1", b"abc"):
            with self.subTest(length=length):
                got = self.raw(port, b"POST /jobs HTTP/1.0\r\nAuthorization: Bearer secret-token\r\nContent-Length: "
                               + length + b"\r\n\r\n{")
                self.assertIn(b" 400 ", got.split(b"\r\n", 1)[0])

    def test_the_ipv6_loopback_the_config_allows_works(self):
        try:
            with socket.socket(socket.AF_INET6) as s:
                s.bind(("::1", 0))
        except OSError:
            self.skipTest("no IPv6 loopback here")
        port = self.serve("::1")
        con = http.client.HTTPConnection("::1", port, timeout=20)
        con.request("GET", "/health")
        self.assertEqual(con.getresponse().status, 200)
        con.close()
        self.assertEqual(B.base_url({"host": "::1", "port": port}), f"http://[::1]:{port}")
        self.assertEqual(B.base_url({"host": "127.0.0.1", "port": 1}), "http://127.0.0.1:1")


class Launchd(JobBase):
    @unittest.skipIf(os.name == "nt", "launchd is macOS only")
    def test_the_login_item_is_valid_for_any_path(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp), "PATH": "/opt/R&D/bin:/a<b>/bin"}), \
                mock.patch.object(B.sys, "platform", "darwin"), mock.patch("builtins.print"):
            self.assertEqual(B.launchd(), 0)
        plist = plistlib.loads((self.tmp / "Library/LaunchAgents/com.orkestra.bridge.plist").read_bytes())
        self.assertEqual(plist["EnvironmentVariables"]["PATH"], "/opt/R&D/bin:/a<b>/bin")
        self.assertEqual(plist["ProgramArguments"][1:], [str(Path(B.__file__).resolve()), "serve"])
        self.assertTrue(plist["RunAtLoad"] and plist["KeepAlive"])
        self.assertTrue(re.search(r"bridge\.err$", plist["StandardErrorPath"]))


if __name__ == "__main__":
    unittest.main()
