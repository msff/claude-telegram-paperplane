import asyncio
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "telegram-setup" / "kit"))
import connectors  # noqa: E402
import documents  # noqa: E402
import tgsetup  # noqa: E402

L = str(tgsetup.LAUNCHER)
HELPER = f"{L} --headers"


def settings(hosting="http"):
    folder = tempfile.mkdtemp()
    path = Path(folder) / "settings.json"
    path.write_text(json.dumps({"hosting": hosting, "connectors": {
        "tg_main": {"role": "read", "clients": ["desktop", "code"], "port": 47601},
        "tg_bots": {"role": "bots", "clients": ["desktop", "code"], "port": 47603},
        "tg_send": {"role": "send", "clients": ["code"], "port": 47604},
    }}))
    return connectors.load(path)


def stdio(*args):
    return {"type": "stdio", "command": L, "args": list(args), "env": {}}


def http(port):
    return {"type": "http", "url": f"http://127.0.0.1:{port}/mcp", "headersHelper": HELPER}


class ClashTest(unittest.TestCase):
    def test_todays_split_registration_is_reported(self):
        problems = tgsetup.clash_problems(settings("stdio"),
                                          {"tg_main": {"command": L, "args": ["tg_main", "desktop"]}},
                                          {"tg_main": stdio("tg_main", "cc")})
        self.assertEqual(len(problems), 1)
        self.assertIn("tg_main", problems[0])
        self.assertIn("stale", problems[0])

    def test_desktop_launcher_and_code_http_on_the_same_port_agree(self):
        self.assertEqual(tgsetup.clash_problems(settings(), {"tg_main": {"command": L, "args": ["tg_main"]}},
                                                {"tg_main": http(47601)}), [])

    def test_same_stdio_launcher_in_both_agrees(self):
        self.assertEqual(tgsetup.clash_problems(settings("stdio"), {"tg_main": {"command": L, "args": ["tg_main"]}},
                                                {"tg_main": stdio("tg_main")}), [])

    def test_code_http_entry_on_another_connectors_port_is_reported(self):
        problems = tgsetup.clash_problems(settings(), {"tg_main": {"command": L, "args": ["tg_main"]}},
                                          {"tg_main": http(47603)})
        self.assertEqual(len(problems), 1)
        self.assertIn("tg_main", problems[0])

    def test_someone_elses_connector_under_one_of_our_names_is_reported(self):
        problems = tgsetup.clash_problems(settings(), {"tg_main": {"command": "/opt/other/server", "args": []}},
                                          {"tg_main": http(47601)})
        self.assertEqual(len(problems), 1)

    def test_names_that_are_not_ours_are_left_alone(self):
        self.assertEqual(tgsetup.clash_problems(settings(), {"things": {"command": "/a/things", "args": []}},
                                                {"things": {"type": "stdio", "command": "/b/things", "args": []}}), [])

    def test_desktop_only_entry_passes(self):
        self.assertEqual(tgsetup.clash_problems(settings(), {"tg_main": {"command": L, "args": ["tg_main"]}}, {}), [])


class AskRulesTest(unittest.TestCase):
    def test_write_tool_without_its_ask_rule_is_named(self):
        s = settings()
        rules = [f"mcp__tg_send__{t}" for t in connectors.ROLES["send"].asks if t != "send_file"]
        self.assertEqual(tgsetup.missing_asks(s, {"tg_send": http(47604)}, rules), ["mcp__tg_send__send_file"])

    def test_a_server_wide_rule_covers_every_tool(self):
        self.assertEqual(tgsetup.missing_asks(settings(), {"tg_send": http(47604)}, ["mcp__tg_send"]), [])

    def test_connector_not_in_claude_code_needs_no_rule(self):
        self.assertEqual(tgsetup.missing_asks(settings(), {}, []), [])

    def test_read_role_has_nothing_to_ask(self):
        self.assertEqual(tgsetup.missing_asks(settings(), {"tg_main": http(47601)}, []), [])


class EntriesTest(unittest.TestCase):
    def test_code_entry_follows_hosting(self):
        self.assertEqual(tgsetup.code_entry(settings(), settings().connector("tg_main")), http(47601))
        s = settings("stdio")
        self.assertEqual(tgsetup.code_entry(s, s.connector("tg_main")), stdio("tg_main"))

    def test_ours_recognises_both_shapes_and_nothing_else(self):
        self.assertTrue(tgsetup.ours(http(47601)))
        self.assertTrue(tgsetup.ours({"command": L, "args": ["tg_main"]}))
        self.assertFalse(tgsetup.ours({"type": "http", "url": "http://127.0.0.1:47601/mcp",
                                       "headersHelper": "/somewhere/else --headers"}))
        self.assertFalse(tgsetup.ours({"command": "/somewhere/else"}))


class StaleAllowlistTest(unittest.TestCase):
    def test_an_allowlist_edited_after_its_server_started_is_reported(self):
        s = settings()
        bots = s.home / "bots.txt"
        bots.write_text("123\n")
        edited = datetime.fromtimestamp(bots.stat().st_mtime)
        tg_bots = s.connector("tg_bots")
        self.assertTrue(tgsetup.allowlist_newer(s, tg_bots, started=lambda port: edited - timedelta(minutes=1)))
        self.assertFalse(tgsetup.allowlist_newer(s, tg_bots, started=lambda port: edited))
        self.assertFalse(tgsetup.allowlist_newer(s, tg_bots, started=lambda port: None))
        self.assertFalse(tgsetup.allowlist_newer(s, s.connector("tg_main"), started=lambda port: edited))


class DesktopStartTest(unittest.TestCase):
    def test_start_time_is_read_whatever_the_users_locale(self):
        def ps(args, env=None, **kwargs):
            # ps prints its dates in the locale it is given; this user's own puts the day first.
            c = (env or os.environ).get("LC_ALL") == "C"
            date = "Mon Nov  2 16:56:42 2026" if c else "Mon  2 Nov 16:56:42 2026"
            return subprocess.CompletedProcess(args, 0, f"{date}     /Applications/Claude.app/Contents/MacOS/Claude\n", "")
        with mock.patch.dict(os.environ, {"LANG": "en_GB.UTF-8", "LC_ALL": ""}), \
                mock.patch.object(tgsetup.subprocess, "run", ps):
            self.assertEqual(tgsetup.claude_started(), datetime(2026, 11, 2, 16, 56, 42))


def failed_start(state, *details, version=""):
    reason, remedy, fixable = documents.NOT_STARTED[state]
    return documents.Start(state, version, reason.format(*details), remedy, fixable)


class PdfReadingTest(unittest.TestCase):
    """The whole health check of an install with nothing else wrong; everything outside the install is stubbed."""

    WORKS = documents.Start("works", "5.16.1", "", "", False)
    FILES = ("launch.sh", "serve.py", "bridge.py", "guard.py", "connectors.py", "documents.py", "pdfworker.py", "textfiles.py",
             "pdf-requirements.txt")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        python = self.home / "chigwell" / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        for path in (python, *(self.home / name for name in self.FILES)):
            path.touch()

        def git(args, **kwargs):
            self.assertEqual(args[0], "git")
            return subprocess.CompletedProcess(args, 0, f"{tgsetup.PIN}\n", "")

        async def probe(s, c):
            return set(c.role.tools), None, None

        self.stub(tgsetup.subprocess, "run", git)
        for name, value in {"HERE": self.home, "OUTBOX": self.home / "outbox", "probe": probe,
                            "kc_exists": lambda name: True, "code_servers": dict, "ask_rules": list,
                            "load_config": lambda: {"mcpServers": {"tg_main": {"command": L, "args": ["tg_main"]}}},
                            "claude_started": lambda: None}.items():
            self.stub(tgsetup, name, value)

    def stub(self, where, name, value):
        patcher = mock.patch.object(where, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def doctor(self, start, tools=("get_me", documents.TOOL), clients=("desktop",)):
        """Its result, its lines about PDFs, its whole output, and how often it asked whether PDFs can be read."""
        c = connectors.Connector("tg_main", connectors.Role("read-only", tools), clients=clients)
        s = connectors.Settings("test", self.home, "stdio", "test", {"tg_main": c}, home=self.home)
        preflight, out = mock.AsyncMock(return_value=start), io.StringIO()
        with mock.patch.object(tgsetup, "conf", lambda: s), mock.patch.object(documents, "preflight", preflight), \
                contextlib.redirect_stdout(out):
            problems = asyncio.run(tgsetup.cmd_doctor(None))
        text = out.getvalue()
        return problems, [line for line in text.splitlines() if "PDF" in line], text, preflight.await_count

    def test_working_reading_is_reported_with_the_parsers_version(self):
        problems, lines, text, _ = self.doctor(self.WORKS)
        self.assertEqual(lines, ["  ✓ PDF reading: pypdfium2 5.16.1, sandboxed"])
        self.assertEqual(problems, 0, text)
        self.assertIn("All good.", text)

    def test_a_missing_parser_is_a_problem_that_setup_fixes(self):
        problems, lines, text, _ = self.doctor(failed_start("no-parser"))
        self.assertEqual(lines, ["  ✗ PDF reading is off: the PDF parser is missing or does not load: "
                                 "run setup.sh again"])
        self.assertEqual(problems, 1, text)

    def test_a_parser_at_another_version_is_a_problem_that_names_both(self):
        problems, lines, text, _ = self.doctor(failed_start("other-parser", "5.15.2", "5.16.1", version="5.15.2"))
        self.assertEqual(lines, ["  ✗ PDF reading is off: the installed PDF parser is version 5.15.2, and this plugin "
                                 "works with 5.16.1: run setup.sh again"])
        self.assertEqual(problems, 1, text)

    def test_every_failed_start_is_one_line_and_a_problem_only_if_the_user_can_fix_it(self):
        for state, (_, _, fixable) in documents.NOT_STARTED.items():
            with self.subTest(state):
                problems, lines, text, _ = self.doctor(failed_start(state, "one", "another"))
                self.assertEqual(len(lines), 1, text)
                self.assertTrue(lines[0].startswith(f"  {'✗' if fixable else '!'} PDF reading is off"), lines[0])
                self.assertEqual(problems, int(fixable), text)
                self.assertEqual("All good." in text, not fixable)

    def test_a_note_names_the_reason_and_says_where_the_sandbox_was_tried(self):
        newer = "look for a newer version of this plugin"
        for start, expected in {
            failed_start("old-macos"): "PDF reading is off: the PDF parser needs macOS 13 or newer",
            failed_start("no-sandbox"): "PDF reading is off in this Terminal: macOS did not start the sandbox that "
                                        f"PDFs are read in: {newer}",
            failed_start("not-confined"): "PDF reading is off in this Terminal: the sandbox that PDFs are read in lets "
                                          f"through what it must hold back: {newer}",
            failed_start("no-start", "ended with exit code 1 before it was ready"):
                "PDF reading is off in this Terminal: the PDF reader ended with exit code 1 before it was ready: "
                f"{newer}",
        }.items():
            with self.subTest(start.state):
                self.assertEqual(self.doctor(start)[1], [f"  ! {expected}"])

    def test_a_terminal_inside_a_sandbox_says_nothing_about_the_connector(self):
        # The answer in Claude blames the program that started the connector; here that is the user's Terminal.
        self.assertEqual(self.doctor(failed_start("nested"))[1], [
            "  ! PDF reading is off in this Terminal: the Terminal itself runs inside a sandbox, and macOS does not "
            "allow one within another; PDFs may still work in Claude"])

    def test_an_install_without_the_tool_hears_nothing_about_pdfs(self):
        for given in ({"tools": ("get_me",)}, {"clients": ()}):
            with self.subTest(given):
                problems, lines, text, asked = self.doctor(failed_start("no-parser"), **given)
                self.assertEqual((problems, lines, asked), (0, [], 0), text)

    def test_a_missing_file_of_the_pdf_reader_is_reported_with_the_launcher_files(self):
        for name in ("documents.py", "pdfworker.py", "textfiles.py", "pdf-requirements.txt"):
            # Without either module "import documents" fails, as it does here; tgsetup.py has to load all the same.
            with self.subTest(name), mock.patch.dict(sys.modules, {"documents": None}):
                spec = importlib.util.spec_from_file_location("tgsetup_again", tgsetup.__file__)
                spec.loader.exec_module(importlib.util.module_from_spec(spec))
                (self.home / name).unlink()
                problems, lines, text, asked = self.doctor(self.WORKS)
                (self.home / name).touch()
                self.assertIn(f"  ✗ missing {name}: run setup.sh again from the setup folder\n", text)
                self.assertEqual((problems, lines, asked), (1, [], 0), text)


if __name__ == "__main__":
    unittest.main()
