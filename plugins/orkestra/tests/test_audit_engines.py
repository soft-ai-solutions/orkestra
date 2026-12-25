"""Defects found by the audit of the engine adapters, the installers' merges and the fallback chain. Each test failed
before its fix. Nothing here touches the real home: Sandbox points every engine home at a temp folder."""
import importlib.util
import json
import os
import stat
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

import helpers
from orkestra_core import copilotkit as CP
from orkestra_core import cursorkit as CK
from orkestra_core import engines as EN
from orkestra_core import fallback as FB
from orkestra_core import mcpinstall as MC
from orkestra_core import pikit as PK
import test_copilot_hooks          # the module, not its class: unittest would run those tests here again
from test_engines import CursorBase

ROOT = helpers.PLUGIN.parent.parent


def patch_of(*lines):
    return "\n".join(("*** Begin Patch",) + lines + ("*** End Patch", ""))


class CopilotBase(test_copilot_hooks.TestCopilotHookAdapter):
    """The helpers of the adapter tests without running those tests again."""


for _name in [n for n in dir(CopilotBase) if n.startswith("test_")]:
    setattr(CopilotBase, _name, None)


class TestCopilotFileTools(CopilotBase):
    """apply_patch and VS Code's own file tools reached no file guard: their arguments have other names."""

    def verdict(self, tool, tool_input):
        return self.copilot("PreToolUse", tool_name=tool, tool_input=tool_input).get("permissionDecision")

    def test_every_way_of_naming_a_file_is_guarded(self):
        self.start()                                                    # intake: no source change is allowed yet
        calc, env = str(self.proj / "calc.py"), str(self.proj / ".env")
        update = patch_of("*** Update File: " + calc, "@@", "-a", "+b")
        for tool, ti in (("apply_patch", {"input": update}), ("apply_patch", {"patch": update}), ("apply_patch", update),
                         ("create_file", {"filePath": calc, "content": "x"}),
                         ("insert_edit_into_file", {"filePath": calc, "code": "x"}),
                         ("replace_string_in_file", {"filePath": calc, "oldString": "a", "newString": "b"}),
                         ("edit_notebook_file", {"filePath": str(self.proj / "n.ipynb"), "newCode": "x"}),
                         ("read_file", {"filePath": env}),
                         ("grep_search", {"query": "KEY", "includePattern": ".env*"})):
            self.assertEqual(self.verdict(tool, ti), "deny", (tool, ti))

    def test_every_file_of_a_call_is_judged_not_only_the_first(self):
        self.start()
        note, calc = str(self.fdir / "context.md"), str(self.proj / "calc.py")
        self.assertIsNone(self.verdict("apply_patch", {"input": patch_of("*** Update File: " + note, "@@", "+x")}))
        self.assertEqual(self.verdict("apply_patch", {"input": patch_of(
            "*** Update File: " + note, "@@", "+x", "*** Update File: " + calc, "@@", "+x")}), "deny")
        self.assertEqual(self.verdict("apply_patch", {"input": patch_of(
            "*** Update File: " + note, "*** Move to: " + calc, "@@", "+x")}), "deny")
        rows = [{"filePath": note, "oldString": "a", "newString": "b"}]
        self.assertIsNone(self.verdict("multi_replace_string_in_file", {"replacements": rows}))
        rows.append({"filePath": calc, "oldString": "a", "newString": "b"})
        self.assertEqual(self.verdict("multi_replace_string_in_file", {"replacements": rows}), "deny")


def _load_copilot_hook():
    spec = importlib.util.spec_from_file_location("copilot_hook_under_test", helpers.PLUGIN / "hooks" / "copilot_hook.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestMcpNames(CopilotBase):
    def test_the_single_underscore_names_of_vs_code_reach_the_mcp_guards(self):
        hook = _load_copilot_hook()
        self.assertEqual(hook._mcp_name("mcp_serena_replace_symbol_body"), "mcp__serena__replace_symbol_body")
        self.assertEqual(hook._mcp_name("mcp_my_shell_run_command"), "mcp__my_shell__run_command")
        for name in ("mcp__serena__create_text_file", "mcp_github_list_issues", "mcp", "Bash"):
            self.assertEqual(hook._mcp_name(name), name)
        out = self.copilot("PreToolUse", tool_name="mcp_box_run_command", tool_input={"command": "git push"})
        self.assertEqual(out.get("permissionDecision"), "deny")


class TestHeadlessResult(unittest.TestCase):
    def test_the_result_is_found_in_the_array_verbose_prints(self):
        rows = [{"type": "system"}, {"type": "assistant"}, {"type": "result", "result": "done", "session_id": "s1"}]
        self.assertEqual(EN.parse_result(json.dumps(rows))["session_id"], "s1")
        self.assertEqual(EN.parse_result(json.dumps(rows[:2])), {})
        self.assertEqual(EN.parse_result("[1, 2]"), {})
        self.assertEqual(EN.parse_result(json.dumps(rows[2]))["result"], "done")


class TestCursorAdapter(CursorBase):
    def test_a_patch_is_checked_to_its_last_file_and_its_move_target(self):
        self.start()
        note, calc = self.fdir / "context.md", self.proj / "calc.py"
        moved = patch_of(f"*** Update File: {note}", f"*** Move to: {calc}", "@@", "+x")
        self.assertEqual(self.tool("ApplyPatch", {"patch": moved})["permission"], "deny")
        many = [f"*** Add File: {self.fdir}/n{i}.md\n+x" for i in range(50)]
        self.assertEqual(self.tool("ApplyPatch", {"patch": patch_of(*many)})["permission"], "allow")
        self.assertEqual(self.tool("ApplyPatch", {"patch": patch_of(*many, f"*** Update File: {calc}", "@@", "+y")})
                         ["permission"], "deny")

    def test_a_relative_cd_is_followed_once_with_global_guards(self):
        (self.proj / "sub").mkdir()
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.json").write_text(json.dumps({"engine": {"cursor": {"global_guards": True}}}))
        self.assertEqual(self.shell("cd sub"), {"permission": "allow"})
        note = next((self.home / "cursor" / "cwd").glob("*.json"))
        self.assertEqual(json.loads(note.read_text())["cwd"], str(self.proj / "sub"))
        self.assertEqual(self.shell("ls"), {"permission": "allow"})         # was refused: "lost track of this shell"


class TestFallbackChain(helpers.Sandbox):
    def test_limit_messages_that_name_a_model_or_an_organisation(self):
        for text in ("You've hit your Opus limit \u00b7 resets 3pm", "You've hit your monthly spend limit",
                     "You've hit your org's monthly usage limit", "You've hit your channel's monthly spend limit.",
                     "You've hit your limit", "You've hit your 5-hour limit"):
            self.assertTrue(FB.is_limit_error(text), text)
        for text in ("API Error: Overloaded", "the rate limiter test failed", "hit your breakpoint, then raise the limit"):
            self.assertFalse(FB.is_limit_error(text), text)

    def test_a_login_that_can_no_longer_be_renewed_moves_to_the_next_account(self):
        # Claude Code 2.1.358 prints these when a stored login is past its last renewal.
        for text in ("Failed to authenticate: this login reached its time limit and cannot be renewed. Run "
                     "`claude auth login` to sign in again, or use `claude setup-token`",
                     "Failed to authenticate: this login reached its time limit \u00b7 Sign in again to continue"):
            self.assertTrue(FB.is_limit_error(text), text)
        for text in ("the watch reached its time limit", "Failed to authenticate with the database in test_login"):
            self.assertFalse(FB.is_limit_error(text), text)

    def test_two_accounts_with_one_name_do_not_share_a_cooldown(self):
        chain = FB.chain({"engine": {"chain": [
            {"name": "claude", "engine": "claude", "bin": sys.executable, "config_dir": "/a"},
            {"name": "claude", "engine": "claude", "bin": sys.executable, "config_dir": "/b"}]}})
        self.assertEqual([p["name"] for p in chain], ["claude", "claude-2"])
        FB.mark_limited(self.home, chain[0], 600)
        self.assertEqual(FB.pick(chain, self.home)["config_dir"], "/b")

    def test_a_profile_without_a_bin_uses_the_configured_engine_binary(self):
        chain = FB.chain({"engine": {"claude": {"bin": sys.executable}, "chain": [{"engine": "claude"}]}})
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp / "empty")}):
            self.assertEqual(FB.resolve_bin(chain[0]), sys.executable)

    def test_jobs_that_run_out_together_all_reach_the_book(self):
        errors = []

        def work(i):
            try:
                for _ in range(15):
                    FB.mark_limited(self.home, {"name": f"p{i}"}, 600)
            except Exception as exc:
                errors.append(repr(exc))
        threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertTrue(all(FB.limited_until(self.home, {"name": f"p{i}"}) for i in range(6)))


class TestConfigMerges(helpers.Sandbox):
    def file(self, name, text, mode=0o600):
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        p.chmod(mode)
        return p

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_a_private_settings_file_stays_private(self):
        vs = self.file("vs/settings.json", '{"token": "secret"}')
        CP.vscode_settings(vs, "/plugin", "autopilot", False, False)
        hooks = self.file("cursor-home/hooks.json", '{"version": 1, "hooks": {"stop": [{"command": "mine"}]}}')
        CK.install()
        cop = self.file("copilot/hooks.json", '{"version": 1}')
        CP._write_hooks(cop, {"version": 1, "hooks": {}}, [], False)
        for p in (vs, hooks, cop):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p)
        self.assertEqual(json.loads(hooks.read_text())["hooks"]["stop"][0], {"command": "mine"})

    def test_uninstall_without_an_install_changes_nothing(self):
        hooks = self.file("cursor-home/hooks.json", '{"version":1}')
        self.assertEqual(CK.uninstall(), [])
        self.assertEqual(hooks.read_text(), '{"version":1}')
        self.assertEqual(CP.strip_hooks({"version": 1}), {"version": 1})
        vs = self.file("vs/settings.json", '{"chat.pluginLocations":["/mine"]}')
        self.assertEqual(CP.vscode_settings(vs, "/plugin", None, True, False), [])
        self.assertEqual(vs.read_text(), '{"chat.pluginLocations":["/mine"]}')

    def test_a_byte_order_mark_is_not_broken_json(self):
        bom = b"\xef\xbb\xbf"
        mcp = self.file("cursor-home/mcp.json", bom + b'{"mcpServers": {"mine": {"url": "u"}}}')
        MC.install_cursor(mcp.parent)
        self.assertEqual(sorted(json.loads(mcp.read_text("utf-8"))["mcpServers"]), ["context7", "mine", "playwright"])
        hooks = self.file("cursor-home/hooks.json", bom + b'{"version": 1, "hooks": {"stop": [{"command": "mine"}]}}')
        CK.install()
        self.assertEqual(json.loads(hooks.read_text("utf-8"))["hooks"]["stop"][0], {"command": "mine"})

    def test_an_odd_copilot_hooks_file_is_not_active_instead_of_a_crash(self):
        self.file("plug/plugin.json", "{}")
        for body in ('{"hooks": ["x"]}', '{"hooks": {"PreToolUse": null}}', "[]"):
            self.file("plug/hooks/hooks.json", body)
            self.assertFalse(EN.copilot_hooks_active(str(self.tmp / "plug")), body)


class TestPi(helpers.Sandbox):
    def test_windows_extension_names_a_real_interpreter(self):
        """Without `python3` on Windows the guard never answered, and no answer blocks every tool call."""
        with mock.patch.object(PK, "_is_windows", return_value=False):
            self.assertIn('const PYTHON = "python3";', PK.extension_text())
        with mock.patch.object(PK, "_is_windows", return_value=True):
            with mock.patch.object(PK, "hook_python", return_value=sys.executable):
                PK.install()
            with mock.patch.object(PK, "hook_python", return_value="C:\\other\\python.exe"):
                self.assertTrue(PK.guards_installed())              # another Python running the CLI: still installed
        self.assertIn("const PYTHON = " + json.dumps(sys.executable), PK.extension_path().read_text("utf-8"))

    def test_the_uninstaller_removes_pi_too(self):
        spec = importlib.util.spec_from_file_location("orkestra_install_audit", ROOT / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        PK.install()
        fake_home = self.tmp / "user"
        fake_home.mkdir()
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home), "COPILOT_HOME": str(self.tmp / "copilot"),
               "PATH": str(self.tmp / "empty")}
        for lang in ("en", "tr"):
            with mock.patch.dict(os.environ, dict(env, ORKESTRA_LANG=lang)), mock.patch("builtins.print"):
                self.assertEqual(installer.main(["--uninstall"]), 0)
            self.assertFalse(PK.extension_path().exists())
            self.assertFalse(PK.skills_installed())


if __name__ == "__main__":
    unittest.main()
