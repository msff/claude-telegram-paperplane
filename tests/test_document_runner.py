"""The PDF reader's parent side in documents.py: starting the worker, keeping it in bounds, checking its answer.

documents.preflight starts the worker without a document and says whether PDFs can be read
here, or which kind of failed start this is. documents.read_document reads one PDF and
returns what the pages gave, and why the reading ended early if it did.

Most tests put a small script in the place of sandbox-exec, so it receives the whole start
command and plays the worker: it sends given frames, hangs, grows or dies. They need macOS.
The tests of what the system itself does need its sandbox, and those that read a document
need the real parser and run under the Python of an install that has it, as in
test_pdfworker.py. After every test each process that the runner started must be gone, with
its whole process group. Each test name starts with the number of the rule it checks:

 1  a complete answer: page count, form fields, one result per page: text, picture, the two kinds of failure
 2  an answer that breaks the protocol ends the reading; the pages before it are kept
 3  a length that no frame can have is refused at once, without waiting for that many bytes
 4  a worker with another protocol number means that this server runs old code
 5  a parser at another version than the pin does not count; the pin is read at each check
 6  every way in which a start can fail has its own state, with a reason and a remedy
 7  a start that worked is remembered; one that failed is tried again
 8  a worker that ends without reading its input is judged by its answer, not by the broken pipe
 9  a hung worker is killed at the time limit with its whole group, also while the event loop is blocked
10  a worker that grows past the memory limit is killed, also one inside the sandbox
11  cancelling kills the worker: before it runs, while it runs, and when the caller's own cleanup is cancelled
12  each way to end early, before and after a complete page, gives an answer that names the right page
13  the worker gets no environment and cannot find the login that the server set after its own start
14  what the worker writes to stderr stays out of the server's stderr and out of the results
15  the real worker: text, pictures, a form, and the files that cannot be opened; the parser stays outside
16  a page whose text the worker cut comes back as a part, however little of it is left after cleaning
17  the start command: the worker's own profile, the real path behind each path the profile names, an isolated Python
"""
import asyncio
import json
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "skills" / "telegram-setup" / "kit"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
PARSER = Path(sys.prefix).resolve().parent.parent / "pdf-parser"    # <install>/chigwell/.venv -> <install>
SANDBOX = "/usr/bin/sandbox-exec"
sys.path.insert(0, str(KIT))
import documents  # noqa: E402
import pdfworker  # noqa: E402

PINNED = "5.16.1"
TEXT, PICTURES = documents.CALL_PAGES["text"], documents.CALL_PAGES["images"]
EDGE = 100


def sandbox_works():
    """False on other systems, and inside another sandbox, which macOS does not let us nest."""
    if not os.path.exists(SANDBOX):
        return False
    return subprocess.run([SANDBOX, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                          capture_output=True).returncode == 0


HAS_SANDBOX = sandbox_works()


def frame(kind, payload=b""):
    return struct.pack(">cI", kind.encode(), len(payload)) + payload


def hello(protocol=pdfworker.PROTOCOL, version=PINNED):
    return frame("H", struct.pack(">H", protocol) + version.encode())


def document(count=9, form=0):
    return frame("D", struct.pack(">IB", count, form))


def words(page, text="Rent is due on the first day of every month of the year.", cut=0):
    return frame("T", struct.pack(">IB", page, cut) + (text if isinstance(text, bytes) else text.encode()))


def picture(page, width=2, height=3, pixels=None):
    pixels = b"\7" * (width * height * 3) if pixels is None else pixels
    return frame("P", struct.pack(">IHH", page, width, height) + pixels)


def failure(page, code="failed"):
    return frame("F", struct.pack(">I", page) + code.encode())


END = frame("E")

# What every script in the worker's place can use.
SCRIPT = """
import json, os, resource, signal, struct, subprocess, sys, time

def say(answer):
    sys.stdout.buffer.write(answer)
    sys.stdout.buffer.flush()

def receive():
    return sys.stdin.buffer.read(int.from_bytes(sys.stdin.buffer.read(4), "big"))
"""


@unittest.skipUnless(sys.platform == "darwin", "needs macOS")
class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        (self.folder / "pin.txt").write_text(f"# why this version\npypdfium2=={PINNED} \\\n    --hash=sha256:00\n")
        self.children, start = [], subprocess.Popen

        def recording(*args, **kwargs):
            self.children.append(start(*args, **kwargs))
            return self.children[-1]

        patcher = mock.patch.object(subprocess, "Popen", recording)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.nothing_is_left)

    def nothing_is_left(self):
        """Every started process has ended, was collected by whoever started it, and left nobody in its group."""
        for child in self.children:
            def gone():
                try:
                    os.killpg(child.pid, 0)
                except ProcessLookupError:
                    return child.returncode is not None
                return False
            try:
                self.until(gone, f"process {child.pid} is still there")
            except AssertionError:
                os.killpg(child.pid, signal.SIGKILL)
                raise

    def until(self, true, why, seconds=3):
        end = time.monotonic() + seconds
        while not true():
            self.assertLess(time.monotonic(), end, why)
            time.sleep(0.01)

    def script(self, code, name="reader"):
        """A program that runs this code; put in the place of sandbox-exec it plays the worker."""
        path = self.folder / name
        path.write_text(f"#!{sys.executable} -I\n{SCRIPT}\n{textwrap.dedent(code)}")
        path.chmod(0o700)
        return path

    def paths(self, code="", **changes):
        """Where the runner finds its parts: this script in the worker's place, and the test's own pin."""
        given = {"sandbox": str(self.script(code)), "requirements": self.folder / "pin.txt", **changes}
        return documents.PATHS._replace(**given)

    def preflight(self, code="", **changes):
        return asyncio.run(documents.preflight(self.paths(code, **changes)))

    def read(self, code, ranges=((1, None),), limit=TEXT, edge=None, seconds=10, data=b"%PDF-", paths=None):
        return asyncio.run(documents.read_document(data, list(ranges), limit, edge, seconds,
                                                   paths or self.paths(code)))

    def answer(self, *frames, **how):
        """The reading when the worker takes the request and sends exactly this."""
        return self.read(f"receive(), receive()\nsay({b''.join(frames)!r})", **how)


class AnswerTest(Base):
    def test_rule_01_a_complete_answer_becomes_results_in_order(self):
        reading = self.answer(hello(), document(9, 1), words(2, "Договор"), failure(3), words(4, ""),
                              failure(8, "unloadable"), END, ranges=[(2, 4), (8, 8), (12, 14)])
        self.assertEqual((reading.start.state, reading.start.version), ("works", PINNED))
        self.assertEqual((reading.count, reading.form_fields), (9, True))
        self.assertEqual(list(reading.results), [2, 3, 4, 8])
        self.assertEqual(reading.results[2], ("text", "Договор"))
        self.assertEqual(reading.results[3][0], "failed")
        self.assertRegex(reading.results[3][1], r"^[a-z][^.]+[a-z]$")     # a clause for the answer to use
        self.assertEqual(reading.results[4], ("text", ""))
        self.assertEqual(reading.results[8], ("unloadable", None))
        self.assertEqual((reading.end, reading.stopped, reading.crashed), ("", "", False))

    def test_rule_01_pictures_come_with_their_size_and_raw_pixels(self):
        pixels = bytes(range(18))
        reading = self.answer(hello(), document(2), picture(1, 2, 3, pixels), picture(2, EDGE, 1), END,
                              limit=PICTURES, edge=EDGE)
        self.assertEqual(reading.results, {1: ("image", (2, 3, pixels)), 2: ("image", (EDGE, 1, b"\7" * EDGE * 3))})
        self.assertEqual((reading.form_fields, reading.end), (False, ""))

    def test_rule_01_the_request_reaches_the_worker_as_its_docstring_says(self):
        data = os.urandom(300_000)      # more than a pipe holds
        heard = self.folder / "heard"
        code = f"open({str(heard)!r}, 'wb').write(receive() + b'|' + receive())\nsay({hello() + document(1) + END!r})"
        self.read(code, ranges=[(2, 3), (7, None)], limit=4, edge=800, data=data)
        request, _, received = heard.read_bytes().partition(b"|")
        self.assertEqual(json.loads(request), {"pages": [[2, 3], [7, None]], "limit": 4, "edge": 800})
        self.assertEqual(received, data)

    def test_rule_01_the_limit_bounds_the_pages_that_may_come(self):
        for more, end in (((), ""), ((words(7),), "invalid")):
            reading = self.answer(hello(), document(1_000_000), words(5), words(6), *more, END,
                                  ranges=[(5, None)], limit=2)
            self.assertEqual((list(reading.results), reading.end), ([5, 6], end))

    def test_rule_16_a_text_the_worker_cut_is_never_reported_as_whole(self):
        facts = {"name": "lease.pdf", "size": 1000, "message": "message 1", "form_fields": False,
                 "call": {"chat_id": 1}}
        for marks, header, notice in (
                ((0, 1, 0), "text of pages 1-3 of 3 (page 2 only in part).", "Cut: page 2 was too long "),
                ((1, 1, 0), "text of pages 1-3 of 3 (pages 1-2 only in part).", "Cut: pages 1-2 were too long ")):
            pages = [words(page, cut=cut) for page, cut in enumerate(marks, 1)]
            reading = self.answer(hello(), document(3), *pages, END)
            answer = documents.compose_answer([(1, None)], reading.count, "text", reading.results, facts)
            self.assertIn(header, answer.text)
            self.assertIn(notice, answer.text)
            self.assertIn("=== page 2 of 3: only the first 56 characters ===\n", answer.text)
            self.assertIn("=== page 3 of 3 ===\n", answer.text)

    def test_rule_02_an_answer_that_breaks_the_protocol_ends_the_reading(self):
        start = (hello(), document(9), words(1))
        broken = {
            "a type that does not exist": frame("Q", b"??"),
            "a second hello": hello(),
            "a second document": document(9),
            "a late refusal": frame("X", b"password"),
            "a page twice": words(1),
            "a page out of order": words(3),
            "a page that was not asked for": words(5),
            "a picture in a text reading": picture(2),
            "a page frame without a page": frame("T", b"\0\0"),
            "a text mark that does not exist": words(2, cut=2),
            "text that is not UTF-8": words(2, b"\xff\xfe"),
            "more text than the limit": words(2, "x" * (pdfworker.TEXT_LIMIT + 1)),
            "a failure without a known code": failure(2, "because"),
            "an end before the last page": END,
        }
        for name, bad in broken.items():
            with self.subTest(name):
                reading = self.answer(*start, bad, words(2), ranges=[(1, 4)])
                self.assertEqual((list(reading.results), reading.end), ([1], "invalid"))
                self.assertEqual((reading.count, reading.crashed), (9, True))

    def test_rule_02_pictures_are_checked_against_their_own_header(self):
        for name, bad in {"wider than asked for": picture(2, EDGE + 1, 1),
                          "higher than asked for": picture(2, 1, EDGE + 1),
                          "no width": picture(2, 0, 3), "more pixels than named": picture(2, 2, 3, b"\7" * 19),
                          "fewer pixels than named": picture(2, 2, 3, b"\7" * 17), "text": words(2)}.items():
            with self.subTest(name):
                reading = self.answer(hello(), document(4), picture(1), bad, limit=PICTURES, edge=EDGE)
                self.assertEqual((list(reading.results), reading.end), ([1], "invalid"))

    def test_rule_02_a_document_that_cannot_be_is_refused(self):
        for name, bad in {"no pages": document(0), "more pages than a request can name": document(10_000_000),
                          "a form mark that does not exist": document(3, 2), "short": frame("D", b"\0\0\0\3"),
                          "a page first": words(1), "a refusal without a known code": frame("X", b"because"),
                          "a start failure after the start": frame("X", b"no-parser")}.items():
            with self.subTest(name):
                reading = self.answer(hello(), bad, words(1))
                self.assertEqual((reading.count, reading.results, reading.end), (None, {}, "invalid"))

    def test_rule_02_files_that_do_not_open_are_named(self):
        for code in ("password", "not-a-pdf", "no-pages"):
            reading = self.answer(hello(), frame("X", code.encode()))
            self.assertEqual(reading.start.state, "works")
            self.assertEqual((reading.count, reading.results, reading.end), (None, {}, code))

    def test_rule_03_an_impossible_length_is_refused_at_once(self):
        for name, head in {"text": struct.pack(">cI", b"T", 2 ** 32 - 1), "end": struct.pack(">cI", b"E", 1),
                           "unknown": struct.pack(">cI", b"Q", 9)}.items():
            with self.subTest(name):
                begun = time.monotonic()
                reading = self.read(f"receive(), receive()\nsay({hello() + document() + head!r})\ntime.sleep(20)")
                self.assertEqual(reading.end, "invalid")
                self.assertLess(time.monotonic() - begun, 5)


class StartTest(Base):
    def test_rule_04_another_protocol_means_old_code_in_this_server(self):
        for protocol, version in ((pdfworker.PROTOCOL + 1, PINNED), (pdfworker.PROTOCOL + 1, "9 of the next kind")):
            code = f"say({hello(protocol, version)!r})"
            for start in (self.preflight(code), self.read(code).start):
                self.assertEqual((start.state, start.fixable), ("updated", True))
                self.assertIn("⌘Q", start.remedy)

    def test_rule_05_another_parser_version_does_not_count(self):
        code = f"say({hello(version='5.15.2')!r})"
        for start in (self.preflight(code), self.read(code).start):
            self.assertEqual((start.state, start.version, start.fixable), ("other-parser", "5.15.2", True))
            self.assertIn("5.15.2", start.reason)
            self.assertIn(PINNED, start.reason)
            self.assertIn("setup.sh", start.remedy)

    def test_rule_05_the_pin_is_read_at_each_check(self):
        code = f"say({hello(version='6.0.0')!r})"
        self.assertEqual(self.preflight(code).state, "other-parser")
        (self.folder / "pin.txt").write_text("pypdfium2==6.0.0 \\\n    --hash=sha256:00\n")
        self.assertEqual(self.preflight(code).state, "works")
        (self.folder / "pin.txt").unlink()
        self.assertEqual(self.read(code).start.state, "other-parser")

    def test_rule_05_the_pin_of_the_kit_is_the_one_that_setup_installs(self):
        wanted = re.search(r"^pypdfium2==(\S+)", (KIT / "pdf-requirements.txt").read_text(), re.M)[1]
        start = self.preflight(f"say({hello(version=wanted)!r})", requirements=documents.PATHS.requirements)
        self.assertEqual((start.state, start.version), ("works", wanted))

    def test_rule_06_every_failed_start_has_its_own_state(self):
        cases = (
            ("sys.stderr.write('sandbox-exec: <input>:1:1: syntax error'); sys.exit(65)",
             "no-sandbox", False, "newer version"),
            ("sys.stderr.write('sandbox-exec: sandbox_apply: Operation not permitted'); sys.exit(71)",
             "nested", False, "setup.sh host on"),
            ("sys.stderr.write(\"sandbox-exec: execvp() of 'python' failed: No such file\"); sys.exit(71)",
             "no-python", True, "setup.sh"),
            (f"say({frame('X', b'not-confined')!r})", "not-confined", False, "newer version"),
            (f"say({frame('X', b'no-parser')!r})", "no-parser", True, "setup.sh"),
            ("sys.exit(71)", "no-start", False, "newer version"),
            ("sys.exit(3)", "no-start", False, "newer version"),
            ("pass", "no-start", False, "newer version"),
            ("os.kill(os.getpid(), signal.SIGKILL)", "no-start", False, "newer version"),
            (f"say({frame('X', b'password')!r})", "no-start", False, "newer version"),
            ("say(b'Traceback (most recent call last)')", "no-start", False, "newer version"),
            (f"say({hello(version='5.16.1 and more')!r})", "no-start", False, "newer version"),
        )
        for code, state, fixable, remedy in cases:
            with self.subTest(code):
                for start in (self.preflight(code), self.read(code).start):
                    self.assertEqual((start.state, start.fixable), (state, fixable))
                    self.assertIn(remedy, start.remedy)
                    self.assertRegex(start.reason, r"^\w[^\n]+[^.]$")
        reading = self.read("sys.exit(3)")
        self.assertEqual((reading.count, reading.results, reading.end), (None, {}, "not-started"))

    def test_rule_06_an_unexplained_start_names_the_code_or_the_signal(self):
        for code, named in (("sys.exit(3)", "exit code 3"), ("os.kill(os.getpid(), signal.SIGKILL)", "SIGKILL")):
            self.assertIn(named, self.preflight(code).reason)

    def test_rule_06_a_silent_worker_did_not_start(self):
        with mock.patch.object(documents, "HELLO_SECONDS", 0.4):
            for code in ("time.sleep(20)", "receive(), receive()\nsay(b'H')\ntime.sleep(20)"):
                begun = time.monotonic()
                for start in (self.preflight(code), self.read(code).start):
                    self.assertEqual(start.state, "no-start")
                    self.assertIn("0.4 seconds", start.reason)
                self.assertLess(time.monotonic() - begun, 5)

    def test_rule_06_a_missing_sandbox_program(self):
        start = self.preflight(sandbox=str(self.folder / "nothing-here"))
        self.assertEqual((start.state, start.fixable), ("no-sandbox", False))

    def test_rule_06_on_an_old_macos_setup_cannot_help(self):
        for release, state, fixable in (("12.7.6", "old-macos", False), ("13.0", "no-parser", True)):
            with mock.patch("platform.mac_ver", return_value=(release, ("", "", ""), "")):
                start = self.preflight(f"say({frame('X', b'no-parser')!r})")
            self.assertEqual((start.state, start.fixable), (state, fixable))
        self.assertEqual(documents.NOT_STARTED["old-macos"][1], "")

    def test_rule_07_success_is_remembered_and_failure_is_not(self):
        paths = self.paths("sys.exit(3)")
        for _ in range(2):
            self.assertEqual(asyncio.run(documents.preflight(paths)).state, "no-start")
        self.assertEqual(len(self.children), 2)
        self.script(f"say({hello()!r})")
        self.assertEqual(asyncio.run(documents.preflight(paths)).state, "works")
        self.script("sys.exit(3)")
        self.assertEqual(asyncio.run(documents.preflight(paths)).state, "works")
        self.assertEqual(len(self.children), 3)
        self.assertEqual(self.read("", paths=paths).start.state, "no-start")     # the reading itself checks again

    def test_rule_08_ending_without_reading_the_input_is_not_an_error(self):
        data = bytes(8_000_000)
        self.assertEqual(self.read(f"say({frame('X', b'not-confined')!r})", data=data).start.state, "not-confined")
        self.assertEqual(self.read("sys.exit(65)", data=data).start.state, "no-sandbox")
        reading = self.read(f"os.close(0)\nsay({hello() + document(1)!r})\ntime.sleep(0.3)\nsay({words(1) + END!r})",
                            data=data)
        self.assertEqual((list(reading.results), reading.end), ([1], ""))


class CommandTest(Base):
    def test_rule_17_the_sandbox_gets_the_real_paths_and_the_worker_an_isolated_python(self):
        real, link, heard = self.folder / "real", self.folder / "link", self.folder / "heard"
        for name in ("base", "venv/bin", "pdf-parser"):
            (real / name).mkdir(parents=True)
        for name in ("base/python3", "pdfworker.py"):
            (real / name).touch()
        (real / "venv/bin/python").symlink_to(real / "base/python3")
        link.symlink_to(real)
        app = real / "base/Resources/Python.app/Contents/MacOS/Python"
        code = f"json.dump(sys.argv[1:], open({str(heard)!r}, 'w'))\nsay({hello()!r})"
        for has_app in (False, True):
            with self.subTest(has_app=has_app):
                if has_app:
                    app.parent.mkdir(parents=True)
                    app.touch()
                documents._passed.clear()
                start = self.preflight(code, python=str(link / "venv/bin/python"), prefix=str(link / "venv"),
                                       base_prefix=str(link / "base"), worker=link / "pdfworker.py",
                                       parser=link / "pdf-parser")
                self.assertEqual(start.state, "works")
                option, profile, *given = json.loads(heard.read_text())
                self.assertEqual((option, profile), ("-p", pdfworker.PROFILE))
                named, program = given[:-4], given[-4:]
                self.assertEqual(set(named[::2]), {"-D"})
                self.assertEqual(dict(each.split("=", 1) for each in named[1::2]), {
                    "PYTHON": str(real / "base/python3"), "PYTHON_ROOT": str(real / "base"),
                    "PYTHON_APP": str(app if has_app else real / "base/python3"), "VENV": str(real / "venv"),
                    "WORKER": str(real / "pdfworker.py"), "PARSER": str(real / "pdf-parser")})
                # The venv's own path, not the one behind it: that Python would not be the venv's.
                self.assertEqual(program, [str(link / "venv/bin/python"), "-I", str(link / "pdfworker.py"),
                                           str(link / "pdf-parser")])


class BoundsTest(Base):
    def test_rule_09_a_hung_worker_ends_at_the_limit_with_its_group(self):
        code = f"""
            say({hello() + document(9) + words(1)!r})
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(20)"])
            time.sleep(20)
        """
        begun = time.monotonic()
        reading = self.read(code, seconds=1)
        self.assertTrue(1 <= time.monotonic() - begun < 5)
        self.assertEqual((list(reading.results), reading.end, reading.crashed), ([1], "time", False))

    def test_rule_09_the_limit_is_never_longer_than_the_workers_own(self):
        with mock.patch.object(pdfworker, "WALL_SECONDS", 0.5):
            begun = time.monotonic()
            self.assertEqual(self.read(f"say({hello()!r})\ntime.sleep(20)", seconds=60).end, "time")
            self.assertLess(time.monotonic() - begun, 5)

    def test_rule_09_the_limit_holds_while_the_event_loop_is_blocked(self):
        async def blocked():
            reading = asyncio.ensure_future(documents.read_document(
                b"", [(1, 1)], TEXT, None, 0.5, self.paths(f"say({hello()!r})\ntime.sleep(20)")))
            await asyncio.sleep(0.2)
            time.sleep(1.5)     # as another tool does while it encodes pictures
            self.assertIsNotNone(self.children[0].returncode, "still running after its limit")
            return await reading
        self.assertEqual(asyncio.run(blocked()).end, "time")

    GROW = "hold = []\nwhile len(hold) < 600:\n    hold.append(b'x' * (1 << 20))\ntime.sleep(20)"

    def test_rule_10_a_growing_worker_is_killed(self):
        self.assertEqual(documents.MEMORY_BYTES, 768 << 20)
        with mock.patch.object(documents, "MEMORY_BYTES", 150 << 20):
            reading = self.read(f"say({hello() + document(9) + words(1)!r})\n{self.GROW}")
            self.assertEqual((list(reading.results), reading.end, reading.crashed), ([1], "memory", True))
            self.assertEqual(self.preflight(self.GROW).state, "no-start")

    @unittest.skipUnless(HAS_SANDBOX, "needs macOS and its sandbox")
    def test_rule_10_the_limit_reaches_into_the_sandbox(self):
        worker = self.script(f"say({hello() + document(9)!r})\n{self.GROW}", "worker.py")
        with mock.patch.object(documents, "MEMORY_BYTES", 150 << 20):
            self.assertEqual(self.read("", paths=self.paths(sandbox=SANDBOX, worker=worker)).end, "memory")

    def cancelled(self, call, when, awaited_cleanup=False):
        """Cancel this call once `when` is true, as a client does."""
        async def caller():
            try:
                await call
            finally:
                if awaited_cleanup:
                    await asyncio.sleep(20)

        async def run():
            task = asyncio.ensure_future(caller())
            while not when():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0)
            if awaited_cleanup:
                task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.until(lambda: all(c.returncode is not None for c in self.children), "the worker still runs", 2)
        asyncio.run(run())

    def test_rule_11_cancelling_kills_a_running_worker(self):
        ready = self.folder / "ready"
        for awaited_cleanup in (False, True):
            for call in (documents.preflight,
                         lambda paths: documents.read_document(b"", [(1, 9)], TEXT, None, 20, paths)):
                paths = self.paths(f"open({str(ready)!r}, 'w').close()\ntime.sleep(20)")
                self.cancelled(call(paths), ready.exists, awaited_cleanup)
                self.assertEqual(self.children[-1].returncode, -signal.SIGKILL)
                ready.unlink()

    def test_rule_11_cancelling_during_the_start_kills_what_was_started(self):
        begun, start = [], subprocess.Popen

        def slow(*args, **kwargs):
            begun.append(1)
            child = start(*args, **kwargs)
            time.sleep(0.4)
            return child

        with mock.patch.object(subprocess, "Popen", slow):
            self.cancelled(documents.preflight(self.paths("time.sleep(20)")), lambda: begun)
            self.assertEqual(len(self.children), 1)

    def test_rule_12_each_early_end_names_the_right_page(self):
        ends = {"time": ("time.sleep(20)", False), "crash": ("os.kill(os.getpid(), signal.SIGKILL)", True),
                "cpu": ("os.kill(os.getpid(), signal.SIGXCPU)", True), "memory": (self.GROW, True),
                "invalid": (f"say({words(7)!r})", True)}
        facts = {"name": "lease.pdf", "size": 1000, "message": "message 1", "form_fields": False,
                 "call": {"chat_id": 1}}
        for end, (code, crashed) in ends.items():
            for done in (0, 2):
                with self.subTest(end=end, pages_done=done), mock.patch.object(documents, "MEMORY_BYTES", 150 << 20):
                    sent = b"".join([hello(), document(9), *(words(page + 1) for page in range(done))])
                    reading = self.read(f"receive(), receive()\nsay({sent!r})\n{code}", seconds=1.5)
                    self.assertEqual((len(reading.results), reading.end, reading.crashed), (done, end, crashed))
                    self.assertRegex(reading.stopped, r"^[a-z].+[a-z]$")
                    pages = documents.compose_answer([(1, None)], reading.count, "text", reading.results, facts,
                                                     reading.stopped, reading.crashed).pages
                    self.assertEqual(pages["returned"], [(1, done)] if done else [])
                    # A page that merely ran out of a time that others had used is asked for again.
                    at_fault = crashed or not done
                    self.assertEqual(pages["failed"], [(done + 1, done + 1)] if at_fault else [])
                    self.assertEqual(pages["later"], [(done + 2 if at_fault else done + 1, 9)])

    def test_rule_12_an_early_end_before_the_page_count_leaves_no_count(self):
        for end, code in (("time", "time.sleep(20)"), ("crash", "sys.exit(1)")):
            reading = self.read(f"say({hello()!r})\n{code}", seconds=1)
            self.assertEqual((reading.start.state, reading.count, reading.end), ("works", None, end))


# A server for the tests that need one of its own: it sets the login the way serve.py does, after its start.
SERVER = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import documents
login = "-".join(("dummy", "login", "set", "later"))    # in one piece it would be among this program's arguments
env = {**os.environ, "TELEGRAM_SESSION_STRING": login}
os.environ.clear()
os.environ.update(env)
names = ("sandbox", "worker", "parser", "requirements")
paths = documents.PATHS._replace(**{name: value for name, value in zip(names, sys.argv[2:]) if value})
print(asyncio.run(documents.preflight(paths)))
print(asyncio.run(documents.read_document(b"%PDF-", [(1, 1)], 1, None, 10, paths)))
"""
LAUNCH_ENVIRONMENTS = """
import ctypes
def launch_block(pid):
    libc = ctypes.CDLL(None, use_errno=True)
    size, room = ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20)
    if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, room, ctypes.byref(size), None, 0):   # KERN_PROCARGS2
        return b"refused"
    return room.raw[:size.value]
"""


class SecretsTest(Base):
    def serve(self, sandbox, worker="", parser=""):
        """Run both functions in a server that holds the dummy login; what it printed, and its stderr."""
        server = subprocess.run([sys.executable, "-B", "-c", SERVER, str(KIT), str(sandbox), str(worker), str(parser),
                                 str(self.folder / "pin.txt")], capture_output=True, text=True, timeout=30,
                                env={**os.environ, "CONTROL": "dummy-value-from-the-launch"})
        self.assertEqual(server.returncode, 0, server.stderr)
        return server.stdout, server.stderr

    def test_rule_13_nothing_leads_to_the_login(self):
        report = self.folder / "report"
        code = LAUNCH_ENVIRONMENTS + f"""
parent, own = launch_block(os.getppid()), launch_block(os.getpid())
listed = subprocess.run(["/bin/ps", "eww", "-p", str(os.getppid())], capture_output=True).stdout
with open({str(report)!r}, "w") as f:
    json.dump({{"environment": sorted(os.environ), "folder": os.getcwd(),
               "leads its session": os.getsid(0) == os.getpid(),
               "launch value seen": [b"dummy-value-from-the-launch" in found for found in (parent, listed)],
               "login seen": [b"dummy-login-set-later" in found for found in (parent, listed, own)]}}, f)
say({hello()!r})
"""
        self.serve(self.script(code))
        report = json.loads(report.read_text())
        # These two come from macOS and Python themselves, whatever the environment given.
        self.assertLessEqual(set(report.pop("environment")), {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"})
        self.assertEqual(report, {"folder": "/", "leads its session": True,
                                  "launch value seen": [True, True],    # so the two ways of looking do work
                                  "login seen": [False, False, False]})

    @unittest.skipUnless(HAS_SANDBOX, "needs macOS and its sandbox")
    def test_rule_13_nor_inside_the_sandbox(self):
        code = LAUNCH_ENVIRONMENTS + """
seen = b"dummy-login-set-later" in launch_block(os.getpid()) + "".join(os.environ.values()).encode()
version = "own-%s-parent-%s" % (seen, launch_block(os.getppid()).decode("ascii", "ignore")[:7])
say(struct.pack(">cIH", b"H", 2 + len(version), PROTOCOL) + version.encode())
""".replace("PROTOCOL", str(pdfworker.PROTOCOL))
        printed, _ = self.serve(SANDBOX, self.script(code, "worker.py"))
        self.assertIn("version='own-False-parent-refused'", printed)

    def test_rule_14_stderr_of_the_worker_goes_nowhere(self):
        for code in (f"receive(), receive()\nsay({hello() + document(2) + words(1)!r})\nsys.exit(1)", "sys.exit(71)"):
            noise = "sys.stderr.write('QUOTED FROM THE DOCUMENT ' * 100_000)\nsys.stderr.flush()\n"
            printed, errors = self.serve(self.script(noise + code))
            self.assertEqual(errors, "")
            self.assertNotIn("QUOTED", printed)
            self.assertIn("Reading(", printed)


@unittest.skipUnless(HAS_SANDBOX, "needs macOS and its sandbox")
class SystemTest(Base):
    """The failed starts that sandbox-exec itself reports, as this macOS words them."""

    def real(self, **changes):
        return asyncio.run(documents.preflight(self.paths(sandbox=SANDBOX, **changes)))

    def test_rule_06_a_profile_that_macos_rejects(self):
        with mock.patch.object(pdfworker, "PROFILE", "(version 1) (allow nothing-like-this)"):
            self.assertEqual(self.real().state, "no-sandbox")

    def test_rule_06_a_profile_that_does_not_confine(self):
        with mock.patch.object(pdfworker, "PROFILE", "(version 1) (allow default)"):
            self.assertEqual(self.real().state, "not-confined")

    def test_rule_06_a_missing_python_and_a_missing_parser(self):
        self.assertEqual(self.real(python=str(self.folder / "nothing-here")).state, "no-python")
        self.assertEqual(self.real(parser=self.folder / "nothing-here").state, "no-parser")

    def test_rule_06_a_server_inside_another_sandbox(self):
        code = ("import asyncio, sys; sys.path.insert(0, sys.argv[1]); import documents; "
                "print(asyncio.run(documents.preflight()).state)")
        server = subprocess.run([SANDBOX, "-p", "(version 1)(allow default)", sys.executable, "-B", "-c", code,
                                 str(KIT)], capture_output=True, text=True, timeout=30)
        self.assertEqual((server.stdout, server.stderr), ("nested\n", ""))


@unittest.skipUnless(HAS_SANDBOX and PARSER.is_dir(),
                     "needs macOS and the Python of an install that has the PDF parser")
class DocumentTest(Base):
    def pdf(self, name, ranges=((1, None),), edge=None):
        return self.read("", ranges, PICTURES if edge else TEXT, edge, 20, (FIXTURES / name).read_bytes(),
                         documents.PATHS._replace(parser=PARSER))

    def test_rule_15_the_preflight_passes_and_the_parser_stays_outside(self):
        start = asyncio.run(documents.preflight(documents.PATHS._replace(parser=PARSER)))
        self.assertEqual((start.state, start.reason, start.remedy), ("works", "", ""))
        self.assertIn(f"pypdfium2=={start.version} ", (KIT / "pdf-requirements.txt").read_text())
        self.pdf("text.pdf")
        self.assertNotIn("pypdfium2", sys.modules)

    def test_rule_15_text_and_a_false_page_count(self):
        reading = self.pdf("text.pdf")
        self.assertEqual((reading.count, reading.form_fields, reading.end), (3, False, ""))
        self.assertEqual(reading.results, {1: ("text", "Quarterly report: revenue grew by twelve percent."),
                                           2: ("text", "Договор оказания услуг"), 3: ("text", "")})
        reading = self.pdf("million.pdf", [(2, 3), (999_999, None)])
        self.assertEqual((reading.count, [kind for kind, _ in reading.results.values()]),
                         (1_000_000, ["text", "unloadable", "unloadable", "unloadable"]))

    def test_rule_15_pictures_at_the_size_asked_for(self):
        reading = self.pdf("form.pdf", edge=1520)
        self.assertEqual((reading.count, reading.form_fields, reading.end), (1, True, ""))
        kind, (width, height, pixels) = reading.results[1]
        self.assertEqual((kind, max(width, height), len(pixels)), ("image", 1520, width * height * 3))
        self.assertEqual({kind for kind, _ in self.pdf("shapes.pdf", edge=800).results.values()}, {"failed", "image"})

    def test_rule_15_files_that_do_not_open(self):
        self.assertEqual([self.pdf(name).end for name in ("password.pdf", "no-pages.pdf", "build_fixtures.py")],
                         ["password", "no-pages", "not-a-pdf"])


if __name__ == "__main__":
    unittest.main()
