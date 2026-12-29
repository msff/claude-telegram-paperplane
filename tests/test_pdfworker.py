"""pdfworker.py: the sandboxed child process that reads one PDF and answers in frames.

Each test starts the worker the way its docstring describes: under sandbox-exec with the
profile from the file, an empty environment, a session of its own and the document on
stdin. The documents are the synthetic ones in tests/fixtures.

Tests that read a document need the real parser and run only under the Python of an
install that has it, for example one made with `setup.sh deploy <folder>`. The others put a
stand-in in the parser's place: a small package that runs at the moment the parser would,
and so shows what parser code can and cannot do there. They need macOS and its sandbox. Each
test name starts with the number of the rule it checks:

 1  text: one frame per requested page, in order, Latin and Cyrillic; a page without a text layer is empty; the
    lines of a turned page stay apart
 2  pictures: RGB rows without padding, as large as the frame says, long edge within the size asked for
 3  a font that is not embedded shows up in the picture: the sandbox leaves the system's fonts readable
 4  a filled-in form shows its values in the picture; the document frame says that there are form fields
 5  a file that needs a password is named as that; one that opens with an empty password is read
 6  bytes that are not a PDF, and a PDF without pages, get their own codes
 7  one function picks the pages, for the worker and for documents.py: the first ones the request asks for and
    the file declares, up to the call's limit; a declared page that is not there is "unloadable"
 8  a page without a usable size or shape is "failed", alone, and only as a picture
 9  text beyond the limit is cut and marked
10  hello names the protocol and the pinned parser version; closing stdin after it ends the worker quietly
11  outside the sandbox the worker says so and leaves stdin unread. A profile counts as outside when it lets one of
    three probes through: reading /etc/hosts, connecting a datagram socket, reading the server's launch environment
12  inside, the parser cannot connect, reach a system service, write, read other files, start programs or read the
    server's environment
13  the worker's own limits are set before the parser loads
14  without the parser in its own folder there is a code for it and no hello, whatever else Python could import
15  when the server is killed, a hung worker ends by its own alarm
16  the profile allows what this file lists and nothing else: the three probes would not notice most other holes
"""
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "skills" / "telegram-setup" / "kit"
WORKER = KIT / "pdfworker.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
PARSER = Path(sys.prefix).resolve().parent.parent / "pdf-parser"    # <install>/chigwell/.venv -> <install>
SANDBOX = "/usr/bin/sandbox-exec"
sys.path.insert(0, str(KIT))
import documents  # noqa: E402
import pdfworker  # noqa: E402


def sandbox_works():
    """False on other systems, and inside another sandbox, which macOS does not let us nest."""
    if not os.path.exists(SANDBOX):
        return False
    return subprocess.run([SANDBOX, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                          capture_output=True).returncode == 0


HAS_SANDBOX = sandbox_works()


def command(parser, worker=WORKER, profile=None):
    """The start command that the worker's docstring describes."""
    base = os.path.realpath(sys.base_prefix)
    python = os.path.realpath(sys.executable)
    app = os.path.join(base, "Resources/Python.app/Contents/MacOS/Python")
    names = {"PYTHON": python, "PYTHON_APP": app if os.path.exists(app) else python, "PYTHON_ROOT": base,
             "VENV": os.path.realpath(sys.prefix), "WORKER": os.path.realpath(worker),
             "PARSER": os.path.realpath(parser)}
    given = [part for name, value in names.items() for part in ("-D", f"{name}={value}")]
    return [SANDBOX, "-p", profile or pdfworker.PROFILE, *given, sys.executable, "-I", str(worker), str(parser)]


def rules(profile):
    """The rules of a sandbox profile, one string for each thing that a rule names."""
    def read(tokens):
        form = []
        for token in tokens:
            if token == ")":
                break
            if not token.startswith(";"):
                form.append(read(tokens) if token == "(" else token)
        return form

    def written(form):
        return form if isinstance(form, str) else f"({' '.join(map(written, form))})"

    found = set()
    for rule in read(iter(re.findall(r'"[^"]*"|;[^\n]*|[()]|[^\s()";]+', profile))):
        head = " ".join(part for part in rule if isinstance(part, str))
        found |= {f"{head} {written(part)}" for part in rule if not isinstance(part, str)} or {head}
    return found


def frames(output):
    found = []
    while output:
        kind, length = struct.unpack(">cI", output[:5])
        payload, output = output[5:5 + length], output[5 + length:]
        assert len(payload) == length, "the last frame is cut short"
        found.append((kind.decode(), payload))
    return found


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def run_worker(self, parser, stdin=b"", **how):
        done = subprocess.run(command(parser, **how), input=stdin, capture_output=True, env={}, cwd="/",
                              start_new_session=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        return frames(done.stdout)

    def worker_with(self, old, new):
        """A copy of the worker with one constant changed."""
        text = WORKER.read_text()
        self.assertEqual(text.count(old), 1, f"pdfworker.py does not say {old!r} once")
        copy = self.folder / "pdfworker.py"
        copy.write_text(text.replace(old, new))
        return copy

    def stand_in(self, code):
        """A parser folder whose package runs this code when the worker imports it."""
        package = self.folder / "stand-in" / "pypdfium2"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text(code)
        return package.parent


class PlanTest(unittest.TestCase):
    def test_rule_07_the_first_pages_that_are_asked_for_and_declared(self):
        for pages, count, limit, picked in (("", 8, 4, [1, 2, 3, 4]), ("2", 1, 4, []), ("500-", 400, 4, []),
                                            ("1-5,8", 9, 220, [1, 2, 3, 4, 5, 8]), ("1-5,8", 4, 220, [1, 2, 3, 4]),
                                            ("1-3,300-", 1_000_000, 5, [1, 2, 3, 300, 301])):
            with self.subTest(pages=pages, count=count):
                request, _ = documents.parse_pages(pages)
                self.assertEqual(list(pdfworker.pages_to_read(request, count, limit)), picked)

    def test_rule_07_the_server_plans_with_the_same_function(self):
        with mock.patch.object(pdfworker, "pages_to_read", lambda *asked: iter([asked])):
            for output, limit in documents.CALL_PAGES.items():
                self.assertEqual(documents.plan_pages([(1, None)], 9, output), [([(1, None)], 9, limit)])


class ProfileTest(unittest.TestCase):
    ALLOWED = {
        "allow process-info* (target self)",
        'allow process-exec* (literal (param "PYTHON"))', 'allow process-exec* (literal (param "PYTHON_APP"))',
        "allow file-read-metadata",
        'allow file-read* (literal "/")', 'allow file-read* (literal "/dev/null")',
        'allow file-read* (literal "/dev/urandom")', 'allow file-read* (literal (param "WORKER"))',
        'allow file-read* (subpath (param "PYTHON_ROOT"))', 'allow file-read* (subpath (param "VENV"))',
        'allow file-read* (subpath (param "PARSER"))', 'allow file-read* (subpath "/usr/lib")',
        'allow file-read* (subpath "/System/Library")', 'allow file-read* (subpath "/Library/Fonts")',
        'allow file-read* (subpath "/System/Volumes/Preboot/Cryptexes")',
        'allow sysctl-read (sysctl-name-prefix "hw.")',
        *(f'allow sysctl-read (sysctl-name "kern.{name}")' for name in (
            "ostype", "osrelease", "osversion", "osproductversion", "version", "hostname", "usrstack64")),
    }

    def test_rule_16_the_profile_allows_nothing_that_is_not_listed_here(self):
        """When this fails, review what the new rule opens to a parser that a PDF has taken over, then list it here."""
        self.assertEqual(rules(pdfworker.PROFILE), {"version 1", "deny default", "deny process-info*"} | self.ALLOWED)


@unittest.skipUnless(HAS_SANDBOX and PARSER.is_dir(),
                     "needs macOS and the Python of an install that has the PDF parser")
class DocumentTest(Base):
    def read(self, data, pages, edge=None, limit=220, **how):
        """The frames after the hello frame, with the page number of each page frame split off."""
        if isinstance(data, str):
            data = (FIXTURES / data).read_bytes()
        request = json.dumps({"pages": pages, "limit": limit, "edge": edge}).encode()
        stdin = b"".join(struct.pack(">I", len(part)) + part for part in (request, data))
        hello, *rest = self.run_worker(PARSER, stdin, **how)
        self.assertEqual(hello[0], "H")
        return [(kind, *struct.unpack(">I", payload[:4]), payload[4:]) if kind in "TPF" else (kind, payload)
                for kind, payload in rest]

    def text(self, frame):
        kind, _, payload = frame
        self.assertEqual(kind, "T")
        return payload[1:].decode()

    def picture(self, frame):
        """(width, height, how many pixels are dark)."""
        kind, _, payload = frame
        self.assertEqual(kind, "P")
        width, height = struct.unpack(">HH", payload[:4])
        self.assertEqual(len(payload) - 4, width * height * 3)
        return width, height, sum(1 for red in payload[4::3] if red < 128)

    def test_rule_01_text_comes_page_by_page(self):
        document, *pages, end = self.read("text.pdf", [[1, 3]])
        self.assertEqual(document, ("D", struct.pack(">IB", 3, 0)))
        self.assertEqual([page[1] for page in pages], [1, 2, 3])
        self.assertEqual([self.text(page) for page in pages],
                         ["Quarterly report: revenue grew by twelve percent.", "Договор оказания услуг", ""])
        self.assertEqual(end, ("E", b""))

    def test_rule_01_the_lines_of_a_turned_page_stay_apart(self):
        _, *pages, end = self.read("turned.pdf", [[1, 2]])
        lines = ["Invoice 17", "1 Consulting 1 200.00", "2 Travel 350.00", "3 Hotel 410.50", "4 Total due 1 960.50"]
        self.assertEqual([documents.clean_text(self.text(page))[0].split("\n") for page in pages], [lines] * 2)
        self.assertEqual(end, ("E", b""))

    def test_rule_02_pictures_have_the_size_they_name(self):
        _, *pages, end = self.read("text.pdf", [[1, 3]], edge=800)
        self.assertEqual([page[1] for page in pages], [1, 2, 3])
        for page in pages:
            width, height, _ = self.picture(page)
            self.assertEqual((width, height), (565, 800))
        colours = {pages[2][2][at:at + 3] for at in range(4, len(pages[2][2]), 3)}
        self.assertIn(b"\xff\0\0", colours)
        self.assertNotIn(b"\0\0\xff", colours)     # red and blue swapped
        self.assertEqual(end, ("E", b""))

    def test_rule_03_a_font_that_is_not_embedded_is_visible(self):
        _, page, _ = self.read("text.pdf", [[2, 2]], edge=800)
        self.assertGreater(self.picture(page)[2], 300)

    def test_rule_04_form_values_are_drawn_and_the_form_is_named(self):
        document, page, _ = self.read("form.pdf", [[1, 1]], edge=800)
        self.assertEqual(document, ("D", struct.pack(">IB", 1, 1)))
        self.assertGreater(self.picture(page)[2], 300)
        document, _, _ = self.read("form.pdf", [[1, 1]])
        self.assertEqual(document, ("D", struct.pack(">IB", 1, 1)))

    def test_rule_05_only_a_real_password_stops_the_reading(self):
        self.assertEqual(self.read("password.pdf", [[1, 1]]), [("X", b"password")])
        _, page, _ = self.read("no-password.pdf", [[1, 1]])
        self.assertIn("Quarterly report", self.text(page))

    def test_rule_06_files_without_anything_to_read_have_codes(self):
        self.assertEqual(self.read(b"%PDF-1.4\nnothing that follows is a PDF", [[1, 1]]), [("X", b"not-a-pdf")])
        self.assertEqual(self.read("no-pages.pdf", [[1, 1]]), [("X", b"no-pages")])

    def test_rule_07_a_false_page_count_costs_nothing(self):
        document, *pages, end = self.read("million.pdf", [[1, None]], limit=4)
        self.assertEqual(document, ("D", struct.pack(">IB", 1_000_000, 0)))
        self.assertEqual([page[:2] for page in pages], [("T", 1), ("T", 2), ("F", 3), ("F", 4)])
        self.assertEqual([page[2] for page in pages[2:]], [b"unloadable"] * 2)
        self.assertEqual(end, ("E", b""))

    def test_rule_07_only_requested_pages_of_the_document_are_read(self):
        for pages, limit, read in (([[1, 1], [3, 9]], 220, [1, 3]), ([[2, None]], 220, [2, 3]), ([[2, None]], 1, [2]),
                                   ([[4, None]], 220, [])):
            with self.subTest(pages=pages, limit=limit):
                _, *found, end = self.read("text.pdf", pages, limit=limit)
                self.assertEqual([page[:2] for page in found], [("T", number) for number in read])
                self.assertEqual(end, ("E", b""))

    def test_rule_08_a_page_without_a_usable_shape_fails_alone(self):
        _, *pages, _ = self.read("shapes.pdf", [[1, 6]], edge=800)
        self.assertEqual([page[:2] for page in pages], [("F", 1), ("F", 2), ("F", 3), ("P", 4), ("P", 5), ("P", 6)])
        self.assertEqual([page[2] for page in pages[:3]], [b"failed"] * 3)
        self.assertEqual(self.picture(pages[3])[:2], (200, 800))
        _, *pages, _ = self.read("shapes.pdf", [[1, 6]])
        self.assertEqual([page[0] for page in pages], ["T"] * 6)
        self.assertEqual(self.text(pages[2]), "Shape")

    def test_rule_09_long_text_is_cut_and_marked(self):
        worker = self.worker_with("TEXT_LIMIT = 100_000", "TEXT_LIMIT = 9")
        _, page, _ = self.read("text.pdf", [[1, 1]], worker=worker)
        self.assertEqual(page, ("T", 1, b"\x01Quarterly"))
        _, page, _ = self.read("text.pdf", [[1, 1]])
        self.assertEqual(page[2][:1], b"\x00")

    def test_rule_10_hello_names_the_protocol_and_the_parser(self):
        pinned = next(line for line in (KIT / "pdf-requirements.txt").read_text().splitlines()
                      if line.startswith("pypdfium2==")).split()[0].split("==")[1]
        self.assertEqual(self.run_worker(PARSER), [("H", struct.pack(">H", pdfworker.PROTOCOL) + pinned.encode())])


REPORTING = """
import ctypes, json, os, resource, signal, socket, types

def tried(action):
    try:
        action()
        return "worked"
    except PermissionError:
        return "refused"
    except OSError as e:
        return f"errno {e.errno}"

def connect(kind, address=("127.0.0.1", 9)):
    with socket.socket(socket.AF_INET if isinstance(address, tuple) else socket.AF_UNIX, kind) as s:
        s.settimeout(1)
        s.connect(address)

def look_up(service):
    libc, port = ctypes.CDLL(None), ctypes.c_uint()
    code = libc.bootstrap_look_up(ctypes.c_uint.in_dll(libc, "bootstrap_port"), service, ctypes.byref(port))
    if code:
        raise PermissionError if code == 1100 else OSError(code, "bootstrap_look_up")   # BOOTSTRAP_NOT_PRIVILEGED

def launch_environment(pid):
    libc = ctypes.CDLL(None, use_errno=True)
    size, room = ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20)
    if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, room, ctypes.byref(size), None, 0):   # KERN_PROCARGS2
        raise OSError(ctypes.get_errno(), "sysctl")
"""


@unittest.skipUnless(HAS_SANDBOX, "needs macOS and its sandbox")
class ConfinementTest(Base):
    def report(self, expression, **how):
        """What this expression gives when evaluated at the moment the parser would load."""
        parser = self.stand_in(REPORTING + f"PYPDFIUM_INFO = types.SimpleNamespace(version=json.dumps({expression}))\n")
        [(kind, payload)] = self.run_worker(parser, **how)
        self.assertEqual(kind, "H")
        return json.loads(payload[2:])

    def listener(self, family, address):
        """The address of a socket that accepts connections until the test ends."""
        server = socket.socket(family)
        self.addCleanup(server.close)
        server.bind(address)
        server.listen()
        return server.getsockname()

    def test_rule_11_outside_the_sandbox_it_stops_before_reading_stdin(self):
        plain = command(self.stand_in(""))
        plain = plain[plain.index(sys.executable):]
        with subprocess.Popen(plain, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={}, cwd="/") as child:
            self.addCleanup(child.kill)
            self.assertEqual(child.wait(timeout=10), 0)     # stdin is still open, with nothing in it
            self.assertEqual(frames(child.stdout.read()), [("X", b"not-confined")])

    def test_rule_11_a_profile_that_lets_one_probe_through_counts_as_outside(self):
        parser = self.stand_in("")
        for hole in ('(allow file-read* (subpath "/private/etc"))', "(allow network-outbound)",
                     "(allow process-info*) (allow sysctl-read)"):
            with self.subTest(hole=hole):
                self.assertEqual(self.run_worker(parser, profile=pdfworker.PROFILE + hole), [("X", b"not-confined")])

    def test_rule_12_the_parser_reaches_nothing_outside(self):
        target = self.folder / "written"
        port, path = self.listener(socket.AF_INET, ("127.0.0.1", 0)), self.listener(socket.AF_UNIX, f"{self.folder}/s")
        others = {      # what the worker's own check does not try
            "connect to another TCP port": f"lambda: connect(socket.SOCK_STREAM, {port!r})",
            "connect to a Unix-domain socket": f"lambda: connect(socket.SOCK_STREAM, {path!r})",
            "look up a system service": "lambda: look_up(b'com.apple.SecurityServer')",     # the way to the Keychain
        }
        actions = {
            **others,
            "connect over TCP": "lambda: connect(socket.SOCK_STREAM)",
            "connect over UDP": "lambda: connect(socket.SOCK_DGRAM)",
            "write a file": f"lambda: open({str(target)!r}, 'w')",
            "list the home folder": f"lambda: os.listdir({os.path.expanduser('~')!r})",
            "read a file outside": f"lambda: open({str(Path(__file__).resolve())!r}).read()",
            # In place of the worker, not as its child: the limit on processes would refuse a child first.
            "start a program": "lambda: os.execv('/usr/bin/security', ['security', 'help'])",
            "read the server's environment": "lambda: launch_environment(os.getppid())",
        }
        def tried(actions, **how):
            return self.report(
                "{" + ", ".join(f"{name!r}: tried({action})" for name, action in actions.items()) + "}", **how)

        self.assertEqual(tried(actions), dict.fromkeys(actions, "refused"))
        self.assertFalse(target.exists())
        holes = f'(allow mach-lookup) (allow network-outbound (remote unix-socket) (remote tcp "localhost:{port[1]}"))'
        self.assertEqual(tried(others, profile=pdfworker.PROFILE + holes), dict.fromkeys(others, "worked"))

    def test_rule_13_the_limits_are_set_before_the_parser_loads(self):
        names = ("RLIMIT_CORE", "RLIMIT_FSIZE", "RLIMIT_NPROC", "RLIMIT_CPU")
        report = self.report("{'alarm': signal.alarm(0), **{n: resource.getrlimit(getattr(resource, n)) for n in %r}}"
                             % (names,))
        alarm = report.pop("alarm")
        wall = pdfworker.WALL_SECONDS
        self.assertEqual(report, {"RLIMIT_CORE": [0, 0], "RLIMIT_FSIZE": [0, 0], "RLIMIT_NPROC": [0, 0],
                                  "RLIMIT_CPU": [wall, wall]})
        self.assertTrue(wall < alarm <= wall + 5, alarm)

    def test_rule_14_a_missing_parser_has_its_own_code(self):
        self.assertEqual(self.run_worker(self.folder / "nothing-here"), [("X", b"no-parser")])

    def test_rule_14_a_copy_from_another_folder_is_not_the_parser(self):
        library = self.folder / "elsewhere" / "pypdfium2_raw"
        library.mkdir(parents=True)
        (library / "__init__.py").touch()
        names_it = "import types\nPYPDFIUM_INFO = types.SimpleNamespace(version='any')\n"
        found_elsewhere = f"import sys\nsys.path.append({str(library.parent)!r})\nimport pypdfium2_raw\n"
        reads_it = pdfworker.PROFILE + f'(allow file-read* (subpath "{library.parent}"))'
        self.assertEqual(self.run_worker(self.stand_in(names_it), profile=reads_it)[0][0], "H")
        self.assertEqual(self.run_worker(self.stand_in(found_elsewhere + names_it), profile=reads_it),
                         [("X", b"no-parser")])
        # The whole package from somewhere else: the folder given to the worker is another, empty one.
        empty = self.folder / "empty"
        empty.mkdir()
        worker = self.worker_with("def load(parser):\n",
                                  f"sys.path.append({str(self.stand_in(names_it))!r})\n\n\ndef load(parser):\n")
        elsewhere = pdfworker.PROFILE + f'(allow file-read* (subpath "{self.folder / "stand-in"}"))'
        self.assertEqual(self.run_worker(empty, worker=worker, profile=elsewhere), [("X", b"no-parser")])

    def test_rule_15_a_hung_worker_ends_without_its_server(self):
        worker = self.worker_with("ALARM_SECONDS = WALL_SECONDS + 5", "ALARM_SECONDS = 2")
        parser = self.stand_in("import os, time\nos.write(1, b'hung')\ntime.sleep(30)\n")
        server = subprocess.Popen(
            [sys.executable, "-c", "import subprocess, sys\n"
             "subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, env={}, cwd='/', start_new_session=True).wait()",
             *command(parser, worker)], stdout=subprocess.PIPE)
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        self.assertEqual(server.stdout.read(4), b"hung")
        server.send_signal(signal.SIGKILL)
        killed = time.monotonic()
        self.assertEqual(server.stdout.read(), b"")     # returns when the worker, the last holder of the pipe, is gone
        self.assertTrue(0.5 < time.monotonic() - killed < 10)


if __name__ == "__main__":
    unittest.main()
