"""Defects found by the audit of the bridge client and the n8n import (each test failed before its fix)."""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import orkestra_client as C  # noqa: E402

JOB = "0123456789ab"


class TestClientWords(unittest.TestCase):
    def call(self, *argv, answers=((200, {"ok": True}),)):
        calls, left = [], list(answers)

        def fake(method, path, body=None):
            calls.append((method, path, body))
            return left.pop(0) if len(left) > 1 else left[0]
        with mock.patch.object(C, "_call", fake), mock.patch("builtins.print"), mock.patch.object(C.time, "sleep"):
            code = C.main(list(argv))
        return code, calls

    def test_an_answer_keeps_words_that_look_like_options(self):
        _, calls = self.call("reply", JOB, "run", "it", "with", "--timeout", "30", "--engine", "v8", "--source", "map")
        self.assertEqual(calls[0][2], {"text": "run it with --timeout 30 --engine v8 --source map"})
        _, calls = self.call("start", "shop", "add", "a", "--timeout", "30", "flag", "--engine", "pi", "--source", "openclaw")
        self.assertEqual(calls[0][2], {"project": "shop", "request": "add a --timeout 30 flag", "chat_id": None,
                                       "source": "openclaw", "engine": "pi"})

    def test_wait_goes_on_while_the_job_is_queued(self):
        code, calls = self.call("wait", JOB, "--timeout", "60", answers=(
            (200, {"status": "queued"}), (200, {"status": "running"}), (200, {"status": "done"})))
        self.assertEqual((code, len(calls)), (0, 3))


class TestN8nImport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orkestra-n8n-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = self.tmp / "bridge.secret.json"
        self.cfg.write_text(json.dumps({"token": "tok", "port": 1}), encoding="utf-8")

    def test_a_second_import_leaves_one_credential(self):
        with mock.patch.dict(os.environ, {"ORKESTRA_HOME": str(self.tmp), "N8N_API_KEY": "k"}):
            spec = importlib.util.spec_from_file_location("orkestra_n8n_audit", HERE.parent / "n8n_import.py")
            n8n = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(n8n)
            live, flows, made = [], {}, []

            def api(path, method="GET", body=None, key=""):
                if path == "/api/v1/credentials":
                    made.append(f"cred{len(made) + 1}")
                    live.append(made[-1])
                    return {"id": made[-1]}
                if method == "DELETE":
                    live.remove(path.rsplit("/", 1)[1])
                    return {}
                if method == "POST" and body:
                    flows[body["name"]] = f"wf{len(flows)}"
                    return {"id": flows[body["name"]]}
                return {"data": [{"name": n, "id": i} for n, i in flows.items()]}
            with mock.patch.object(n8n, "api", api), mock.patch("builtins.print"):
                self.assertEqual(n8n.main(), 0)
                self.assertEqual(n8n.main(), 0)
        self.assertEqual(live, ["cred2"])
        saved = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual((saved["token"], saved["port"], saved["n8n_credential_id"]), ("tok", 1, "cred2"))


if __name__ == "__main__":
    unittest.main()
