"""setup.sh: its command list, and the step that installs the pinned PDF parser.

The parser tests run the real script's deploy command into a temporary folder, with
stand-ins for git, uv and sw_vers first on PATH and a temporary HOME, so nothing is
downloaded and no real install is touched. The connector's Python is a stand-in, too: it
runs only the check whether the parser, here an empty package, starts in its sandbox. Rule 08 looks at a real
deploy and runs only under the Python of one. Each parser test name starts with the number of the rule it checks:

 1  $PROGRAM names every script and requirements file of the kit, so a new file cannot be forgotten
 2  the requirements file pins one package to an exact version, with one sha256 per Mac architecture
 3  the install demands hashes, takes wheels only, resolves nothing and goes to its own folder
 4  a parser at another version is replaced as a whole; one at the pinned version that loads is left alone
 5  a failed install does not stop setup, keeps the parser that was there and leaves no half-made folder
 6  deploy, which runs no health check, repeats the parser warning in its closing lines
 7  macOS 12 and older skip the install and say why
 8  a real deploy holds the pinned version, and the connector's own Python cannot import it by itself
 9  a parser at the pinned version that does not load is installed again, so that a repair does repair it
10  setup runs parser code only inside the sandbox
"""
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "skills" / "telegram-setup" / "kit"
SETUP = KIT / "setup.sh"
REQUIREMENTS = KIT / "pdf-requirements.txt"
PARSER = "pdf-parser"                           # the parser's folder inside an install
DEPLOY = Path(sys.prefix).resolve().parent.parent   # <install>/chigwell/.venv -> <install>

FAKE_GIT = """#!/bin/bash
case "$*" in
  clone*) mkdir -p "${@: -1}/.git" ;;
  *rev-parse*) echo "$FAKE_PIN" ;;
esac
"""
FAKE_UV = """#!/bin/bash
if [ "$1" = sync ]; then
  mkdir -p .venv/bin
  printf '#!/bin/bash\\n[ "$1" != -I ] || exec "$REAL_PYTHON" "$@"\\n' > .venv/bin/python
  chmod +x .venv/bin/python
  exit 0
fi
printf '%s\\n' "$@" > "$FAKE_LOG"
while [ $# -gt 0 ]; do [ "$1" = --target ] && target="$2"; shift; done
mkdir -p "$target/pypdfium2"
printf 'import types\\nPYPDFIUM_INFO = types.SimpleNamespace(version="%s")\\n' "$FAKE_VERSION" \\
  > "$target/pypdfium2/__init__.py"
[ -z "$FAKE_UV_FAILS" ] || { echo "no such wheel" >&2; exit 2; }
mkdir "$target/pypdfium2-$FAKE_VERSION.dist-info"
"""
FAKE_SW_VERS = """#!/bin/bash
echo "$FAKE_MACOS"
"""


def sandbox_works():
    """False inside another sandbox, which macOS does not let us nest."""
    return sys.platform == "darwin" and subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True).returncode == 0


def pinned_version():
    return re.search(r"^pypdfium2==(\S+)", REQUIREMENTS.read_text(), re.M).group(1)


@unittest.skipUnless(sys.platform == "darwin", "setup.sh runs on macOS only")
class UsageTest(unittest.TestCase):
    def test_an_unknown_command_lists_every_command(self):
        text = SETUP.read_text()
        cases = text.split('case "${1:-install}" in', 1)[1].split("\nesac", 1)[0]
        commands = {c for line in re.findall(r"^  ([a-z|]+)\)", cases, re.M) for c in line.split("|")}
        done = subprocess.run(["bash", str(SETUP), "no-such-command"], capture_output=True, text=True, timeout=10)
        self.assertEqual(done.returncode, 1)
        for command in commands:
            self.assertRegex(done.stdout, rf"bash setup\.sh\s+{command}\b")


class ParserPinTest(unittest.TestCase):
    def test_rule_01_every_kit_file_is_copied(self):
        program = re.search(r'^PROGRAM="([^"]+)"', SETUP.read_text(), re.M).group(1).split()
        kit = {p.name for p in KIT.iterdir() if p.suffix in (".py", ".sh") or p.name.endswith("requirements.txt")}
        self.assertEqual(sorted(program), sorted(kit))
        self.assertIn(REQUIREMENTS.name, program)

    def test_rule_02_one_exact_version_with_a_hash_per_architecture(self):
        lines = [l for l in REQUIREMENTS.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]
        text = "\n".join(lines)
        self.assertEqual(len([l for l in lines if not l.startswith(" ")]), 1)
        self.assertRegex(text, r"^pypdfium2==\d+\.\d+\.\d+ ")
        self.assertEqual(len(set(re.findall(r"--hash=sha256:([0-9a-f]{64})\b", text))), 2)


@unittest.skipUnless(sys.platform == "darwin" and Path("/Applications/Claude.app").is_dir(),
                     "setup.sh installs only on a Mac with Claude Desktop")
class ParserInstallTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.dest, self.log = self.root / "install", self.root / "uv.log"
        self.parser = self.dest / PARSER
        (self.root / "bin").mkdir()
        for name, text in (("git", FAKE_GIT), ("uv", FAKE_UV), ("sw_vers", FAKE_SW_VERS)):
            (self.root / "bin" / name).write_text(text)
            (self.root / "bin" / name).chmod(0o700)

    def deploy(self, fails="", macos="27.0.1"):
        """One run of the real script. Returns its output; the arguments of the parser install end up in self.log."""
        if self.log.exists():
            self.log.unlink()
        pin = re.search(r'^PIN="(\w+)"', SETUP.read_text(), re.M).group(1)
        env = {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "HOME": str(self.root), "FAKE_LOG": str(self.log),
               "FAKE_PIN": pin, "FAKE_VERSION": pinned_version(), "FAKE_UV_FAILS": fails, "FAKE_MACOS": macos,
               "REAL_PYTHON": sys.executable}
        done = subprocess.run(["bash", str(SETUP), "deploy", str(self.dest)], env=env, capture_output=True, text=True,
                              timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("✓ connector ready", done.stdout)
        return done.stdout

    def hold(self, version):
        """A parser folder at this version, with a marker that shows whether it was replaced."""
        (self.parser / f"pypdfium2-{version}.dist-info").mkdir(parents=True)
        (self.parser / "marker").touch()

    def held(self):
        return sorted(p.name for p in self.parser.iterdir())

    def leftovers(self):
        return [p.name for p in self.dest.iterdir() if p.name.startswith(PARSER) and p.name != PARSER]

    def test_rule_03_the_install_is_hashed_wheels_only_and_goes_to_its_own_folder(self):
        output = self.deploy()
        given = self.log.read_text().splitlines()
        self.assertEqual(given[:2], ["pip", "install"])
        for flag in ("--require-hashes", "--no-deps"):
            self.assertIn(flag, given)
        self.assertEqual(given[given.index("--only-binary") + 1], ":all:")
        self.assertEqual(given[given.index("--python") + 1], str(self.dest / "chigwell/.venv/bin/python"))
        self.assertEqual(given[given.index("-r") + 1], str(self.dest / REQUIREMENTS.name))
        self.assertEqual(self.held(), ["pypdfium2", f"pypdfium2-{pinned_version()}.dist-info"])
        self.assertEqual(self.leftovers(), [])
        self.assertNotIn("PDF reading is off", output)

    def test_rule_04_another_version_is_replaced_and_the_pinned_one_left_alone(self):
        self.hold("0.0.1")
        self.deploy()
        self.assertEqual(self.held(), ["pypdfium2", f"pypdfium2-{pinned_version()}.dist-info"])
        (self.parser / "marker").touch()
        self.deploy()
        self.assertFalse(self.log.exists(), "the parser was installed again")
        self.assertIn("marker", self.held())

    @unittest.skipUnless(sandbox_works(), "needs a sandbox that starts")
    def test_rule_10_parser_code_runs_only_inside_the_sandbox(self):
        self.deploy()
        ran, escaped = self.parser / "pypdfium2" / "__init__.py", self.root / "escaped"
        ran.write_text(ran.read_text() + f"try:\n    open({str(escaped)!r}, 'w')\nexcept PermissionError:\n    pass\n")
        self.deploy()
        self.assertFalse(self.log.exists(), "the parser was installed again")     # so its code did run
        self.assertFalse(escaped.exists(), "setup ran the parser's code outside the sandbox")

    @unittest.skipUnless(sandbox_works(), "needs a sandbox that starts")
    def test_rule_09_a_parser_that_does_not_load_is_installed_again(self):
        self.deploy()
        code = self.parser / "pypdfium2" / "__init__.py"
        for name, damage in (("a library for another processor", lambda: code.write_text("raise OSError('dlopen')")),
                             ("a file is gone", code.unlink)):
            with self.subTest(name):
                damage()
                (self.parser / "marker").touch()
                output = self.deploy()
                self.assertTrue(self.log.exists(), "the parser was not installed again")
                self.assertEqual(self.held(), ["pypdfium2", f"pypdfium2-{pinned_version()}.dist-info"])
                self.assertIn("✓ PDF parser ready", output)

    def test_rule_05_and_06_a_failed_install_is_reported_and_stops_nothing(self):
        self.hold("0.0.1")
        output = self.deploy(fails="1")
        self.assertIn("marker", self.held())
        self.assertEqual(self.leftovers(), [])
        warning = next(l for l in output.splitlines() if l.startswith("! PDF reading is off"))
        self.assertIn("setup.sh", warning)
        self.assertIn(warning, output.split("Deployed to", 1)[1])

    def test_rule_07_an_old_macos_skips_the_install_and_says_why(self):
        output = self.deploy(macos="12.7.6")
        self.assertFalse(self.log.exists(), "the install was tried")
        self.assertRegex(output, r"(?m)^! PDF reading is off: .*macOS 13")
        self.assertIn("macOS 13", output.split("Deployed to", 1)[1])


@unittest.skipUnless((DEPLOY / PARSER).is_dir(), "not the Python of an install that holds the PDF parser")
class RealDeployTest(unittest.TestCase):
    def test_rule_08_the_pinned_parser_is_out_of_reach_of_the_connector(self):
        self.assertTrue((DEPLOY / PARSER / f"pypdfium2-{pinned_version()}.dist-info").is_dir())
        self.assertIsNone(importlib.util.find_spec("pypdfium2"))


if __name__ == "__main__":
    unittest.main()
