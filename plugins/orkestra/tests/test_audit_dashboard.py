"""Regressions of the dashboard / watcher audit: damaged files and locked folders, processes with odd bytes, secrets in the
activity log, the watchdog's resume cap and repeated notices, the dashboard's self-reload and HTTP surface, and the scripts of
both pages (the dashboard and the bridge's own page)."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest import mock

import helpers
from dash_support import HAVE_NODE, run_dashboard
from orkestra_core import activity as A
from orkestra_core import console as CO
from orkestra_core import demo as D
from orkestra_core import fastwatch as F
from orkestra_core import i18n
from orkestra_core import monitor as M
from orkestra_core import watchdog as W

BRIDGE_UI = helpers.PLUGIN.parent.parent / "bridge" / "ui"
T0 = 1_700_000_000.0


class Case(helpers.Sandbox):
    """Hand-made runs in a throwaway workspace."""

    def setUp(self):
        super().setUp()
        self.home.mkdir(parents=True, exist_ok=True)
        self.config()
        M._proc_commands, M._proc_etime = (0.0, []), (0.0, [])

    def config(self, **wd):
        (self.home / "config.json").write_text(json.dumps({"watchdog": dict({"macos_notify": False}, **wd)}))

    def run_(self, project="demo", rid="001-x", rows=(), agents=None, at=None, **state):
        d = self.ws / project / ".orkestra" / "runs" / rid
        d.mkdir(parents=True, exist_ok=True)
        st = {"run_id": rid, "status": "active", "phase": "implement", "mode": "interactive",
              "approval_mode": "autopilot", "title": "t", "tasks": {}}
        st.update(state)
        (d / "state.json").write_text(json.dumps(st))
        (d / "activity.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        if agents is not None:
            (d / "agents.json").write_text(json.dumps(agents))
        if at is not None:
            os.utime(d / "state.json", (at, at))
        return d

    def bind(self, sid, rid="001-x", project="demo", at=None):
        d = self.home / "sessions"
        d.mkdir(exist_ok=True)
        f = d / f"{sid}.json"
        f.write_text(json.dumps({"project": str(self.ws / project), "run_id": rid, "bound_at": "2026-01-01T00:00:00"}))
        if at is not None:
            os.utime(f, (at, at))

    def watcher(self, **kw):
        self.sent = []
        kw.setdefault("alive", lambda ids, pid=None: False)
        return F.Watcher(notifier=lambda title, text, payload: self.sent.append(payload["key"]),
                         bridge_owns=lambda ids: False, next_action=lambda p, s, n: {"action": "none"}, **kw)


class TestOneBadRunNeverHidesTheOthers(Case):
    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs a folder we may not enter")
    def test_a_locked_folder_in_the_workspace(self):
        self.run_()
        locked, runs = self.ws / "locked", self.run_("half", "001-y").parent
        locked.mkdir()
        try:
            locked.chmod(0)
            runs.chmod(0)
            self.assertEqual([v["run_id"] for v in M.discover()], ["001-x"])          # PermissionError on Python 3.9 to 3.13
            self.assertEqual([v["run_id"] for v in W.scan()], ["001-x"])
            self.assertEqual(W.damaged_runs(), [])
        finally:
            locked.chmod(0o755)
            runs.chmod(0o755)

    def test_damaged_files_of_one_run_do_not_stop_the_watchers(self):
        self.run_()
        cases = {"tasks": dict(tasks=["a"]), "task": dict(tasks={"T001": None}), "run_id": dict(run_id=5),
                 "awaiting": dict(status="awaiting_user", awaiting="x"),
                 "row time": dict(rows=[{"ts": "abc", "kind": "tool", "tool": "Bash", "what": "x"}]),
                 "pending": dict(agents={"pending": ["a"], "reports_due": {"a": None}}),
                 "pending entry": dict(agents={"pending": {"a": None}})}
        for name, kw in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.ws / "bad", ignore_errors=True)
                self.run_("bad", "001-b", **kw)
                self.assertIn("001-x", [v["run_id"] for v in W.scan()])
                self.assertNotIn("error", self.watcher().step(time.time()))

    def test_a_run_the_scan_cannot_read_is_reported(self):
        self.run_("bad", "001-b", tasks=["a"])
        for lang in ("en", "tr"):
            buf = StringIO()
            with i18n.use_lang(lang), redirect_stdout(buf):
                self.assertEqual(W.main(), 0)
            self.assertIn("001-b", buf.getvalue(), lang)


@unittest.skipIf(os.name == "nt", "no ps")
class TestProcessListing(Case):
    def test_bytes_that_are_not_utf8_in_any_command_line(self):
        self.run_()
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "ps").write_bytes(b"#!/bin/sh\nprintf '01:00 claude --model a \\377\\n'\n")
        (fake / "ps").chmod(0o755)
        self.bind("sess-long-id")
        with mock.patch.dict(os.environ, {"PATH": f"{fake}{os.pathsep}{os.environ['PATH']}"}):
            view = M.discover()[0]
        self.assertNotEqual(view["attention"]["code"], "unreadable", view["live"]["text"])

    def test_one_listing_serves_every_run_of_a_poll(self):
        for i in range(5):
            self.run_(rid=f"00{i}-x")
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "launchd\n", "")

        with mock.patch("subprocess.run", run):
            self.assertEqual(len(M.discover()), 5)
        self.assertEqual(len([a for a in calls if a[0] == "ps"]), 1)


class TestActivityRows(Case):
    def record(self, tool, kind="tool", **tool_input):
        d = self.run_()
        A.record(self.ws / "demo", "001-x", {"tool_name": tool, "tool_input": tool_input}, kind)
        return d, A.read_rows(self.ws / "demo", "001-x")

    def test_secrets_are_masked_in_the_forms_people_type(self):
        cases = ['curl -H "Authorization: Basic s3cr3t==" u', 'export PASSWORD="s3cr3t"', "API_KEY='s3cr3t' run",
                 "AWS_SECRET_ACCESS_KEY=s3cr3t aws s3 ls", """curl -d '{"password": "s3cr3t"}' u""",
                 r'curl -d "{\"token\": \"s3cr3t\"}" u', "git push https://me:s3cr3t@example.com/a.git",
                 "tool --token s3cr3t x", 'PASSWORD="it\'s s3cr3t" run', "token=s3cr3t", "Authorization: Bearer s3cr3t",
                 r"token=a\s3cr3t"]
        for cmd in cases:
            with self.subTest(cmd):
                text = self.record("Bash", command=cmd)[1][-1]["what"]
                self.assertNotIn("s3cr3t", text)
                self.assertIn("***", text)
                self.assertEqual(A._mask(text), text)                   # record masks twice
        for cmd in ('grep "token:" f; rm -rf x', "docker login --password-stdin -u me", "git clone git@example.com:a/b",
                    "gh auth login --with-token < f", 'PASSWORD="x" && git push --force'):
            with self.subTest(cmd):
                text = self.record("Bash", command=cmd)[1][-1]["what"]
                self.assertEqual(text.replace("***", "x"), cmd)         # the rest of the command stays on record

    def test_a_line_separator_in_a_text_keeps_the_question_open(self):
        d, rows = self.record("AskUserQuestion", questions=[{"header": "Renk\u2028hangisi\u0085?"}])
        self.assertEqual([r["tool"] for r in rows], ["AskUserQuestion"])
        self.assertEqual(M.discover()[0]["attention"]["code"], "question")
        w = self.watcher()
        w.tick(time.time())
        A.record(self.ws / "demo", "001-x", {"tool_name": "Grep", "tool_input": {"pattern": "a\u2028b"}}, "tool")
        w.tick(time.time())
        self.assertEqual(len(next(iter(w.runs.values())).rows), 2)
        with mock.patch.object(A, "KEEP_LINES", 1):                     # a rotation must not cut a row in two either
            A._rotate(d / "activity.jsonl")
        self.assertEqual([r["tool"] for r in A.read_rows(self.ws / "demo", "001-x")], ["Grep"])
        self.assertEqual(len(A.read_all_rows(self.ws / "demo", "001-x")), 2)

    def test_half_an_emoji_does_not_lose_the_row(self):
        rows = self.record("Bash", command="echo \ud83d")[1]
        self.assertEqual([r["what"] for r in rows], ["echo \ud83d"])
        self.assertNotEqual(M.discover()[0]["attention"]["code"], "unreadable")


class TestWatchdog(Case):
    def spent(self, **wd):
        """A headless run that has been silent for a long time after its last allowed auto-resume."""
        self.config(auto_resume="headless", **wd)
        self.run_(mode="headless", rows=[{"ts": T0, "kind": "tool", "agent": "main", "tool": "Bash", "what": "make all"}], at=T0)
        self.bind("sess-1", at=T0)
        (self.home / "watchdog.json").write_text(json.dumps(
            {"resumes": {f"{self.ws / 'demo'}|001-x": {"count": 3, "last": T0, "pid": 4242}}}))

    def scan(self, now):
        buf = StringIO()
        with redirect_stdout(buf):
            W.main(as_json=True, now=now)
        return json.loads(buf.getvalue())[0]

    def status(self):
        return json.loads((self.ws / "demo" / ".orkestra" / "runs" / "001-x" / "state.json").read_text())["status"]

    @unittest.skipIf(os.name == "nt", "no auto-resume there")
    def test_a_spent_ladder_does_not_block_a_run_whose_last_attempt_is_still_working(self):
        self.spent()
        with mock.patch.object(W, "_process_alive", lambda ids, pid=None: True):
            v = self.scan(T0 + 7200)
        self.assertEqual(self.status(), "active", v["auto_resume"])
        self.assertFalse(v["auto_resume"]["resume"])
        with mock.patch.object(W, "_process_alive", lambda ids, pid=None: False):
            self.scan(T0 + 7300)
        self.assertEqual(self.status(), "blocked")                       # nobody is driving it: a person is needed

    @unittest.skipIf(os.name == "nt", "no auto-resume there")
    def test_zero_auto_resumes_means_never(self):
        self.spent(max_auto_resumes=0)
        (self.home / "watchdog.json").unlink()
        started = []
        with mock.patch.object(W, "_process_alive", lambda ids, pid=None: False), \
                mock.patch.object(W, "_spawn_resume", lambda *a: started.append(a) or 1):
            self.scan(T0 + 7200)
            self.run_(mode="headless", rows=[{"ts": T0, "kind": "api_error", "agent": "main", "what": "rate_limit"}], at=T0)
            self.watcher(spawner=lambda *a: started.append(a) or 1).tick(T0 + 7200)
        self.assertEqual(started, [])
        self.assertEqual(self.status(), "active")

    def test_a_quote_at_the_cut_does_not_break_the_macos_notification(self):
        calls = []
        with mock.patch.object(W.sys, "platform", "darwin"), mock.patch.object(W.shutil, "which", lambda n: n), \
                mock.patch.object(W.subprocess, "run", lambda argv, **kw: calls.append(argv[2])):
            W._macos_notify("Orkestra", "x" * 229 + '"tail')
            W._macos_notify("Orkestra", "x" * 229 + "\\tail")
        self.assertEqual(calls, ['display notification "' + "x" * 229 + end + '" with title "Orkestra"'
                                 for end in ('\\"', "\\\\")])

    def test_a_hung_command_is_announced_once_while_the_state_file_changes(self):
        d = self.run_(rows=[{"ts": T0, "kind": "tool", "agent": "main", "tool": "Bash", "what": "make all"}], at=T0)
        w = self.watcher(probe=lambda project, st: 5.0)                  # no CPU movement between the samples: hung
        for k in range(0, 200, 5):
            if k % 20 == 0:                                              # another session writes to the record meanwhile
                os.utime(d / "state.json", (T0 + 1000 + k, T0 + 1000 + k))
            w.tick(T0 + 1000 + k)
        self.assertEqual(self.sent.count("hung_command"), 1)


class TestSelfReload(unittest.TestCase):
    def watch(self, signatures, broken=()):
        """`_watch_code` over the given successive code signatures; True when it asked for a restart."""
        fresh = mock.Mock(started=signatures[0])
        flag, seq = threading.Event(), iter(signatures[1:])

        def signature():
            try:
                return next(seq)
            except StopIteration:
                raise SystemExit

        real = Path.read_text
        with mock.patch.object(M, "code_signature", signature), \
                mock.patch.object(Path, "read_text", lambda p, **kw: "def (" if p.name in broken else
                                  "x = 1" if p.name in ("a.py", "b.py") else real(p, **kw)):
            try:
                M._watch_code(mock.Mock(), fresh, flag, interval=0)
            except SystemExit:
                pass
        return flag.is_set()

    def test_a_broken_file_is_not_forgotten_when_another_one_changes(self):
        start = (("a.py", 1, 1), ("b.py", 1, 1))
        a_saved, both = (("a.py", 2, 1), ("b.py", 1, 1)), (("a.py", 2, 1), ("b.py", 2, 1))
        self.assertFalse(self.watch([start, a_saved, both], broken=("a.py",)))
        self.assertTrue(self.watch([start, a_saved]))

    def test_a_removed_package_folder_keeps_the_dashboard_up(self):
        self.assertFalse(self.watch([(("a.py", 1, 1),), ()]))


class TestHttp(Case):
    def serve(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        srv = ThreadingHTTPServer(("127.0.0.1", port), M.make_handler(None, port, None, controls=True, token="tok"))
        srv.handle_error = lambda *a: None
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return port

    def ask(self, port, method="GET", path="/", headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.headers, resp.read()
        finally:
            conn.close()

    def test_no_other_site_can_frame_the_buttons(self):
        status, headers, _ = self.ask(self.serve())
        self.assertEqual((status, headers["X-Frame-Options"]), (200, "DENY"))

    def test_a_token_with_odd_bytes_gets_an_answer(self):
        port = self.serve()
        status, _, body = self.ask(port, "POST", "/api/control", body=b"{}", headers={
            "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json", "X-Orkestra-Token": "t\u00f6k"})
        self.assertEqual((status, json.loads(body)["error"]), (403, "token"))

    def test_a_program_that_does_not_speak_http_on_the_service_port(self):
        srv = socket.socket()
        self.addCleanup(srv.close)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)

        def talk():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                conn.recv(4096)
                conn.sendall(b"220 mail ready\r\n")
                conn.close()

        threading.Thread(target=talk, daemon=True).start()
        (self.home / "bridge.secret.json").write_text(json.dumps({"token": "x", "port": srv.getsockname()[1]}))
        self.assertFalse(CO.service_status()["running"])
        with self.assertRaises(CO.ConsoleError) as got:
            CO.projects()
        self.assertEqual(got.exception.code, "service_down")


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class TestDashboardScript(Case):
    def page(self, steps):
        for lang in ("en", "tr"):
            with i18n.use_lang(lang):
                page = M.page_html(token="tok")
            yield i18n.catalog(lang), run_dashboard(self.tmp, page, [], steps)

    def test_more_than_2_31_tokens_are_not_shown_as_zero(self):
        for _, out in self.page([{"op": "eval", "code": "return [tokMark(3200000000),tokMark(0),tokMark(12345)]", "as": "t"}]):
            self.assertEqual(out["results"]["t"], [" (3200m)", " (0)", " (12.3k)"])
        self.assertEqual(M.T.token_mark(3_200_000_000), " (3200m)")      # the terminal says the same

    def test_a_reopened_tools_panel_asks_again_before_it_cancels_a_job(self):
        job = {"id": "abcdef12", "status": "running", "project": "p", "run_id": "001-x", "engine": "claude", "can_cancel": True}
        press = "H.find(H.byId('tl-jobs'),n=>n.dataset&&n.dataset.act==='jcancel')[0].click();await H.settle();"
        steps = [{"op": "set", "key": "console", "value": {"/api/console/jobs": {"ok": True, "jobs": [job]}}},
                 {"op": "eval", "code": "loadJobs()"}, {"op": "advance", "ms": 50},
                 {"op": "eval", "code": press + "return H.byId('tl-jobs').textContent", "as": "armed"},
                 {"op": "eval", "code": "loadJobs()"}, {"op": "advance", "ms": 50},
                 {"op": "eval", "code": press + "return H.sc.posts.length", "as": "one"},
                 {"op": "eval", "code": press + "return H.sc.posts.length", "as": "two"}]
        for cat, out in self.page(steps):
            self.assertEqual(out["errors"], [])
            self.assertIn(cat["monitor.ui_tl_job_confirm"], out["results"]["armed"])
            self.assertEqual((out["results"]["one"], out["results"]["two"]), (0, 1))

    def test_apply_closes_what_the_preview_listed(self):
        answer = {"ok": True, "closed": [{"project": "p", "run_id": "001-x", "idle": 90000, "title": "t"}], "dropped": 0}
        steps = [{"op": "set", "key": "answers", "value": {"/api/console/clear": answer}},
                 {"op": "eval", "code": "H.byId('tl-hours').value='48';clearRuns(false)"}, {"op": "advance", "ms": 50},
                 {"op": "eval", "code": "H.byId('tl-hours').value='1';clearRuns(true)"}, {"op": "advance", "ms": 50},
                 {"op": "eval", "code": "return H.sc.posts.map(p=>[p.body.hours,p.body.apply])", "as": "posts"}]
        for _, out in self.page(steps):
            self.assertEqual(out["results"]["posts"], [[48, False], [48, True]])


BRIDGE_DOM = r"""
const fs=require("fs"),vm=require("vm");
const inside=(n,r)=>{for(;n;n=n.parentNode)if(n===r)return true;return false;};
const isUp=n=>inside(n,document.body);
function off(n){if(inside(document.activeElement,n))document.activeElement=document.body;walk(n,x=>{x._left=0;});}   // what a browser does
function walk(n,f){f(n);n.childNodes.forEach(c=>walk(c,f));}
class N{constructor(t){this.tag=t;this.childNodes=[];this.parentNode=null;this.dataset={};this.attrs={};this.className="";this._left=0;
  this.value="";this.options=[];this.data="";this.writes=0;const s=this;
  this.classList={add(c){s.className+=" "+c;},toggle(){}};}
 get children(){return this.childNodes.filter(c=>c.tag!=="#text");}
 get firstElementChild(){return this.children[0];}
 get parentElement(){return this.parentNode||new N("div");}
 get textContent(){return this.data+this.childNodes.map(c=>c.textContent).join("");}
 set textContent(v){this.writes++;this.childNodes=[];const t=new N("#text");t.data=String(v);t.parentNode=this;this.childNodes.push(t);}
 get scrollLeft(){return this._left;} set scrollLeft(v){if(isUp(this))this._left=v;}
 remove(){if(!this.parentNode)return;off(this);const c=this.parentNode.childNodes;c.splice(c.indexOf(this),1);this.parentNode=null;}
 insertBefore(n,ref){if(n.tag==="#frag"){n.childNodes.slice().forEach(c=>this.insertBefore(c,ref));return;}
  n.remove();const i=ref?this.childNodes.indexOf(ref):this.childNodes.length;this.childNodes.splice(i,0,n);n.parentNode=this;}
 append(...a){a.forEach(n=>this.insertBefore(n,null));}
 replaceChildren(...a){this.writes++;this.childNodes.slice().forEach(c=>c.remove());this.append(...a);}
 replaceWith(n){if(!this.parentNode)return;this.parentNode.insertBefore(n,this);this.remove();}
 setAttribute(k,v){this.attrs[k]=v;} addEventListener(){}
 focus(){if(isUp(this))document.activeElement=this;}
 querySelectorAll(sel){const parts=sel.replace(":scope > ","").split(" "),last=parts.pop(),
   is=(n,p)=>p[0]==="."?n.className.split(" ").includes(p.slice(1)):n.tag===p,out=[];
  walk(this,n=>{if(n===this||n.tag==="#text"||!is(n,last))return;let ok=true,up=n.parentNode;
   parts.slice().reverse().forEach(p=>{while(up&&!is(up,p))up=up.parentNode;if(!up)ok=false;});if(ok)out.push(n);});return out;}
 querySelector(s){return this.querySelectorAll(s)[0]||null;}}
const ids={};
global.window=global;global.document={body:new N("body"),documentElement:{},createElement:t=>new N(t),
 createTextNode:s=>{const t=new N("#text");t.data=s;return t;},createDocumentFragment:()=>new N("#frag"),querySelectorAll:()=>[],
 getElementById:i=>{if(!ids[i]){ids[i]=new N("div");document.body.append(ids[i]);}return ids[i];}};
document.activeElement=document.body;
global.location={search:"?lang="+process.argv[3]};global.localStorage={getItem:()=>null,setItem(){}};
Object.defineProperty(global,"navigator",{value:{language:"en"},configurable:true});global.fetch=()=>Promise.reject(new Error("off"));
for(const f of ["i18n.js","app.js"]){const src=fs.readFileSync(process.argv[2]+"/"+f,"utf8");
 vm.runInThisContext("var module=undefined;",{});vm.runInThisContext(src,{filename:f});}
const J=(id,x)=>Object.assign({id:id,project:"p",status:"awaiting_user",engine:"claude",last_message:"hi"},x);
const R=(p,x)=>Object.assign({project:"/w/"+p,project_name:p,run_id:"001-fix-login",status:"active",phase:"plan",phase_index:3,title:p,
 updated:"2026-01-01T10:00:00+00:00"},x);
global.J=J;global.R=R;global.out={};
vm.runInThisContext(fs.readFileSync(0,"utf8"));
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(HAVE_NODE and BRIDGE_UI.is_dir(), "needs node and the bridge page")
class TestBridgePage(helpers.Sandbox):
    def script(self, code):
        (self.tmp / "dom.js").write_text(BRIDGE_DOM, encoding="utf-8")
        for lang in ("en", "tr"):
            cp = subprocess.run(["node", str(self.tmp / "dom.js"), str(BRIDGE_UI), lang], input=code, capture_output=True,
                                encoding="utf-8", timeout=120)
            self.assertEqual(cp.returncode, 0, cp.stderr[-1500:])
            yield json.loads(cp.stdout)

    def test_a_poll_leaves_the_reply_box_and_the_conversation_alone(self):
        code = """
        renderJobs([J("a1"),J("b2")]);const list=$("jobs-list"),card=list.children[0],box=card.querySelector(".reply-form textarea");
        const log=card.querySelector(".chat-log"),badge=card.querySelector(".job-status"),was=[log.writes,badge.writes];
        box.focus();renderJobs([J("a1"),J("b2")]);
        out.kept=document.activeElement===box;out.rewrites=[log.writes-was[0],badge.writes-was[1]];
        renderJobs([J("a1"),J("b2"),J("c3")]);out.newer=document.activeElement===box;out.order=list.children.map(c=>c.dataset.jobId);
        renderJobs([J("b2",{last_message:"more"}),J("c3")]);out.left=list.children.map(c=>c.dataset.jobId);out.said=log.textContent.includes("more");
        renderJobs([]);renderJobs([J("d4")]);out.after=list.children.map(c=>c.className);"""
        for got in self.script(code):
            self.assertEqual(got, {"kept": True, "rewrites": [0, 0], "newer": True, "order": ["c3", "b2", "a1"],
                                   "left": ["c3", "b2"], "said": True, "after": ["job-card"]})

    def test_runs_with_the_same_id_in_two_projects_both_stay(self):
        code = """
        const names=()=>$("flows-list").children.map(c=>c.querySelector(".flow-title").textContent);
        renderFlows([R("a"),R("b")]);renderFlows([R("a",{title:"a2",tasks_done:1}),R("b",{title:"b2",tasks_done:1})]);out.names=names();
        renderFlows([R("b",{title:"b2"})]);out.one=names();"""
        for got in self.script(code):
            self.assertEqual(got, {"names": ["a2", "b2"], "one": ["b2"]})

    def test_the_phase_strip_keeps_its_scroll_position_and_focus(self):
        code = """
        renderFlows([R("a")]);const strip=()=>$("flows-list").querySelector(".flow-stage-scroll");
        strip().scrollLeft=120;strip().focus();renderFlows([R("a")]);out.same=[strip().scrollLeft,document.activeElement===strip()];
        renderFlows([R("a",{tasks_done:1})]);out.changed=[strip().scrollLeft,document.activeElement===strip()];"""
        for got in self.script(code):
            self.assertEqual(got, {"same": [120, True], "changed": [120, True]})


class TestDemoIsolation(Case):
    def test_the_demo_never_works_in_the_repository_of_the_caller(self):
        outer, inner = self.tmp / "outer", self.tmp / "inner"
        for d in (outer, inner):
            d.mkdir()
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "init", "-q", str(outer)], env=clean, check=True, capture_output=True)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(outer / ".git"), "GIT_INDEX_FILE": str(outer / ".git" / "index")}):
            env = D.isolated_env(self.tmp, "en")
        found = subprocess.run(["git", "-C", str(inner), "rev-parse", "--absolute-git-dir"], env=env, capture_output=True,
                               text=True, encoding="utf-8").stdout
        self.assertNotIn("outer", found)
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)


if __name__ == "__main__":
    unittest.main()
