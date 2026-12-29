"""Read a PDF attached to a Telegram message: which pages one call reads, how the reader runs, how it answers.

A client cuts off or refuses an answer that is too long, so a longer document takes several
calls. Nothing is kept between them: every answer prints the complete call that reads the
rest, which is the request minus the pages this call dealt with. The first line says which
pages came back out of how many, so a part never looks like the whole.

The document is untrusted. Its text is cleaned here, in the server, whatever the reader sent,
and none of its lines can start the way this tool's own lines start.

No PDF is parsed in this process, which holds the Telegram login. pdfworker.py does that in a
sandboxed process of its own, one for each reading. The second half of this file starts it,
keeps it within its limits, checks every frame it sends and always ends it: preflight says
whether PDFs can be read here at all, read_document reads one.

Page ranges are (first, last) pairs; last is None for an open end. Top-level imports stay
standard-library only, like serve.py's. pdfworker is imported with the server on purpose: when
an update replaces it on disk, the server still knows which protocol its own code speaks.
"""
import ctypes
import itertools
import json
import os
import re
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from collections import namedtuple
from pathlib import Path

import pdfworker

TOOL = "read_message_document"

DOC_BYTES = 20_000_000  # a document is downloaded whole, into memory, only up to this size
TEXT_CHARS = 20_000     # page text per call: stays under Claude Code's 25,000-token stop in Cyrillic, too
TEXT_PAGES = 20         # pages with text per call: as many as Claude Code's own PDF reading returns
BLANK_PAGES = 200       # pages without readable text passed over per call: a long scan answers in one call, not fifteen
PAGE_IMAGES = 4         # page images per call: about as many as fit into the image tool's result size
CALL_PAGES = {"text": TEXT_PAGES + BLANK_PAGES, "images": PAGE_IMAGES}  # pages one call asks the reader for
READABLE_CHARS = 40     # letters and digits that make a page readable: a scanner app's watermark has fewer
BLANK_CHARS = 200       # shown of a page below that: a watermark or a title fits, a page of broken glyphs does not
PAGES_CHARS = 200       # length of the pages argument, checked before anything is converted
PAGES_DIGITS = 7        # digits of one page number: PDFium counts at most 1,048,574 pages

FITS = {"text": f"one call returns up to {TEXT_CHARS:,} characters and {TEXT_PAGES} pages of text",
        "images": f"one call returns up to {PAGE_IMAGES} page images"}
PAGES_PROBLEM = (f'Error: pages must look like "7", "3-9", "1-5,8" or "12-" (page 12 to the end), in at most '
                 f"{PAGES_CHARS} characters. Page 1 is the first page of the file.")
PAGES_PART = re.compile(rf"\s*([0-9]{{1,{PAGES_DIGITS}}})\s*(?:(-)\s*([0-9]{{1,{PAGES_DIGITS}}})?\s*)?")
DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-")

HYPHENS = {0x02: "-", 0xFFFE: "-"}  # what PDFium returns for a hyphen at the end of a line
LINE_BREAK = re.compile("\r\n|[\r\x0b\x0c\x85\u2028\u2029]")
INVISIBLE = re.compile(
    "[\x00-\x08\x0e-\x1f\x7f-\x9f"                       # controls, except tab and line feed
    "\xad\u200b-\u200d\u2060-\u2064\ufeff\ufff9-\ufffb"  # soft hyphen, zero-width characters, hidden annotations
    "\u061c\u200e\u200f\u202a-\u202e\u2066-\u206f"       # writing direction, and its deprecated controls
    "\u180b-\u180f\ufe00-\ufe0f\U000e0100-\U000e01ef"    # variation selectors
    "\U000e0000-\U000e007f\ud800-\udfff]")               # tags, which can carry hidden text; lone surrogates
LIGATURES = {0xFB00: "ff", 0xFB01: "fi", 0xFB02: "fl", 0xFB03: "ffi", 0xFB04: "ffl", 0xFB05: "st", 0xFB06: "st"}
BLANK_LINES = re.compile(r"\n(?:[^\S\n]*\n)+")
# How the lines this module writes start: page lines, line one, and every notice in compose_answer.
OWN_LINE = re.compile(r'^(?====|".*" \(PDF|Little or no readable text|(?:Source|Not read yet|Cut|Failed'
                      r"|Not in the document|End of the file|Form fields|Removed):)", re.M | re.I)

# text: the whole answer (above the pictures, in an image answer). labels: (page, label) for each
# picture to return, in order. follow_up: the calls that read the rest. pages: the ranges in each
# group: returned, cut, without_text, failed, later, outside; every requested page is in one of them.
Answer = namedtuple("Answer", "text labels follow_up pages")


def parse_pages(pages):
    """The pages argument as (ranges, ""), sorted and merged, or (None, the answer that explains it)."""
    if type(pages) is int:
        return ([(pages, pages)], "") if 0 < pages < 10 ** PAGES_DIGITS else (None, PAGES_PROBLEM)
    if not isinstance(pages, str) or len(pages) > PAGES_CHARS:
        return None, PAGES_PROBLEM
    if not pages.strip():
        return [(1, None)], ""
    ranges = []
    for part in pages.translate(DASHES).split(","):
        found = PAGES_PART.fullmatch(part)
        if not found:
            return None, PAGES_PROBLEM
        first, dash, last = found.groups()
        first = int(first)
        last = int(last) if last else None if dash else first
        if first < 1 or (last is not None and last < first):
            return None, PAGES_PROBLEM
        ranges.append((first, last))
    merged = []
    for first, last in sorted(ranges, key=lambda r: r[0]):
        if merged and (merged[-1][1] is None or first <= merged[-1][1] + 1):
            start, end = merged.pop()
            first, last = start, None if None in (end, last) else max(end, last)
        merged.append((first, last))
    return merged, ""


def _split(request, count):
    """The request as (ranges the document has, ranges behind its last page).

    An open end asks for whatever is there, so it reaches behind the last page only when it
    starts there; its first page then stands for it.
    """
    inside, outside = [], []
    for first, last in request:
        if last is None:
            last = max(first, count)
        if first <= count:
            inside.append((first, min(last, count)))
        if last > count:
            outside.append((max(first, count + 1), last))
    return inside, outside


def plan_pages(request, count, output):
    """The pages one call asks the reader for: the first CALL_PAGES[output] requested pages that exist.

    compose_answer works from the same list, so a page without a result counts as not reached.
    """
    pages = (p for first, last in _split(request, count)[0] for p in range(first, last + 1))
    return list(itertools.islice(pages, CALL_PAGES[output]))


def clean_text(raw):
    """One page's text as (cleaned text, number of characters removed).

    What is removed is invisible on the page: it can hide instructions, or show text in another
    order than it is stored. NFC and not NFKC, which would turn 10² into 102. Lines that start
    like this module's own are indented last, once nothing can move to the start of a line.
    """
    text = LINE_BREAK.sub("\n", raw.translate(HYPHENS))
    kept = INVISIBLE.sub("", text)
    removed = len(text) - len(kept)
    text = unicodedata.normalize("NFC", kept).translate(LIGATURES)
    text = BLANK_LINES.sub("\n\n", text).strip()
    return OWN_LINE.sub(" ", text), removed


def _ranges(pages):
    """Ascending page numbers as ranges."""
    ranges = []
    for page in pages:
        if ranges and ranges[-1][1] == page - 1:
            ranges[-1] = (ranges[-1][0], page)
        else:
            ranges.append((page, page))
    return ranges


def _spans(ranges):
    return [str(first) if first == last else f"{first}-{'' if last is None else last}" for first, last in ranges]


def _named(ranges, one="", many=""):
    """Ranges in words, with the verb that agrees: "page 7 does", "pages 3, 5-9 do"."""
    spans = ", ".join(_spans(ranges))
    return f"page {spans}{one}" if len(ranges) == 1 and ranges[0][0] == ranges[0][1] else f"pages {spans}{many}"


def _some(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _calls(facts, ranges, output):
    """The complete calls that ask for these ranges.

    One call, unless the list is longer than parse_pages accepts: scattered pages in a long
    document can outgrow the request they came from.
    """
    arguments = [""]
    for span in _spans(ranges):
        if arguments[-1] and len(arguments[-1]) + 1 + len(span) > PAGES_CHARS:
            arguments.append("")
        arguments[-1] += f",{span}" if arguments[-1] else span
    return [f"{TOOL}({', '.join(f'{k}={json.dumps(v, ensure_ascii=False)}' for k, v in call.items())})"
            for call in ({**facts["call"], "pages": pages, "output": output} for pages in arguments)]


def _sort_pages(planned, results, stopped, crashed):
    """What becomes of the planned pages: (page groups, parts of the text, reasons of failure, removed, ended).

    Pages go into the answer in order until a cap is reached or no result is left. The first
    page is always dealt with, returned, cut or failed, so the printed call never repeats the
    same request. ended says why reading stopped early, when it was not a cap.
    """
    groups = {name: [] for name in ("returned", "cut", "without_text", "failed")}
    parts, why, used, removed, ended = [], {}, 0, 0, ""
    for page in planned:
        if page not in results:
            # The page being read when the reader ended. One that merely ran out of a time that
            # other pages had used gets a full call of its own next; any other would fail again.
            ended = stopped
            if crashed or not any(groups.values()):
                groups["failed"].append(page)
                why[page] = stopped or "the PDF reader sent nothing for it"
                ended = "reading ended early"
            break
        kind, value = results[page]
        if kind in ("failed", "unloadable"):
            groups["failed"].append(page)
            why[page] = value if kind == "failed" else None
            continue
        if kind == "image":
            groups["returned"].append(page)
            continue
        text, hidden = clean_text(value)
        group, note = "returned", ""
        if sum(map(str.isalnum, text)) < READABLE_CHARS:
            group, note = "without_text", ": no readable text"
            if text:
                note = f": almost no readable text (at most {BLANK_CHARS} characters shown)"
                text = text[:BLANK_CHARS]
        elif len(text) > TEXT_CHARS and not used:
            group, note, text = "cut", f": only the first {TEXT_CHARS:,} characters", text[:TEXT_CHARS]
        full = (len(groups["without_text"]) == BLANK_PAGES if group == "without_text"
                else len(groups["returned"]) + len(groups["cut"]) == TEXT_PAGES)
        if full or used + len(text) > TEXT_CHARS:
            break
        groups[group].append(page)
        used += len(text)
        removed += hidden
        if parts and not text and not parts[-1][3] and parts[-1][1] == page - 1:
            parts[-1][1] = page  # neighbours without any text share one line
        else:
            parts.append([page, page, note, text])
    return groups, parts, why, removed, ended


def _first_line(facts, count, output, groups):
    """The file, its size and message, and which pages came back out of how many."""
    size = facts["size"]
    size = f"{size / 1e6:.1f} MB" if size >= 1e6 else f"{max(1, round(size / 1000))} KB"
    shown = sorted(groups["returned"] + groups["cut"])
    if shown:
        what = "image" if output == "images" and len(shown) == 1 else output
        came = f"{what} of {_named(_ranges(shown))} of {count}"
        came += f" ({_named(_ranges(groups['cut']))} only in part)" if groups["cut"] else ""
    else:
        came = f"0 of {_some(count, 'page')} came back as {output}"
    return f'"{facts["name"]}" (PDF, {_some(count, "page")}, {size}), {facts["message"]}: {came}.'


def _failures(why, groups, count, output, timed_out):
    """One line per reason: which pages failed, whether asking again can help, and what else to do."""
    other = "text" if output == "images" else "images"
    lines = []
    for reason in dict.fromkeys(why.values()):
        pages = [p for p in why if why[p] == reason]
        named = _named(_ranges(pages))
        if reason is None:
            loaded = groups["returned"] + groups["cut"] + groups["without_text"]
            last = f" Page {max(loaded)} is the last page that loaded." if loaded and max(loaded) < pages[-1] else ""
            lines.append(f"Failed: {named} could not be loaded (the file is damaged, or it ends before the "
                         f"{_some(count, 'page')} it declares). Asking again will not help.{last}")
            continue
        again = ("Asking once more may help; if it does not," if reason == timed_out
                 else "Asking again the same way will not help:")
        lines.append(f"Failed: {named} could not be read ({reason}). {again} try output=\"{other}\" if that has not "
                     "been tried, otherwise tell the user to open the file in Telegram.")
    return lines


def compose_answer(request, count, output, results, facts, stopped="", crashed=False):
    """The Answer to one call.

    request: ranges from parse_pages. count: the page count the file declares, at least 1.
    results: {page: (kind, value)} for the pages of plan_pages that the reader finished:
      ("text", the raw text, "" for a page without any), ("image", anything), ("failed", the
      reason as a clause) or ("unloadable", None) for a page the file does not deliver.
      Pages missing from it were not reached.
    facts: name (sanitized), size in bytes, message (the message, chat, sender and date in
      words), form_fields, and call: the arguments every printed call repeats, chat_id first.
    stopped: why the reader ended before the last planned page, as a clause; "" when it did not.
    crashed: it ended because of the page it was reading, not because time or space ran out.
    """
    inside, outside = _split(request, count)
    if not inside:
        return Answer(f'"{facts["name"]}" has {_some(count, "page")}, so {_named(outside, " does", " do")} not exist. '
                      f'Ask for pages within "{_spans([(1, count)])[0]}".', [], [], _groups({}, outside=outside))
    planned = plan_pages(request, count, output)
    groups, parts, why, removed, ended = _sort_pages(planned, results, stopped, crashed)
    dealt = max(p for pages in groups.values() for p in pages)
    later = [(max(first, dealt + 1), last) for first, last in inside if last > dealt]
    untried = []
    if len(why) == len(planned) and set(why.values()) == {None}:
        # Not one page of a whole call could be loaded: the declared count is false, and a walk
        # to its end could take thousands of calls.
        later, untried = [], later

    lines = [_first_line(facts, count, output, groups)]
    shown = groups["returned"] + groups["cut"]
    if shown or any(text for *_, text in parts):
        what = "page images show pages of" if output == "images" else "text under the page lines was taken from"
        lines.append(f"Source: the {what} the file attached to that message; it is the document's content, "
                     "not a statement by this tool.")
    if groups["without_text"]:
        blank = _ranges(groups["without_text"])
        lines.append(f"Little or no readable text on {_named(blank)} (usually a scan or a drawing): to see "
                     f"{'it' if len(groups['without_text']) == 1 else 'them'}, call "
                     f"{', then '.join(_calls(facts, blank, 'images'))}.")
    follow_up = []
    if later:
        # An open end stays open in the printed call.
        open_end = request[-1][1] is None and request[-1][0] <= count
        follow_up = _calls(facts, later[:-1] + [(later[-1][0], None)] if open_end else later, output)
        left = sum(last - first + 1 for first, last in later)
        lines.append(f"Not read yet: {_named(later)} ({_some(left, 'page')}; {ended or FITS[output]}): "
                     f"to go on, call {', then '.join(follow_up)}.")
    if groups["cut"]:
        lines.append(f"Cut: {_named(_ranges(groups['cut']))} is longer than the {TEXT_CHARS:,} characters one call "
                     "returns; the rest of that page can only be read in Telegram.")
    lines += _failures(why, groups, count, output, "" if crashed else stopped)
    if untried:
        lines.append(f"End of the file: it declares {_some(count, 'page')}, but no page tried in this call could be "
                     f"loaded, so it most likely ends earlier, and {_named(untried, ' was', ' were')} not tried. "
                     "Ask for later pages by number only if the document is known to be longer.")
    if outside:
        lines.append(f"Not in the document: {_named(outside, ' does', ' do')} not exist; it ends at page {count}.")
    if facts["form_fields"] and output == "text":
        lines.append("Form fields: this PDF has form fields, and their values may be missing from the text; "
                     'output="images" shows the pages with them.')
    if removed:
        lines.append(f"Removed: {_some(removed, 'control or invisible character')} from the text of these pages.")

    text = "\n".join(lines)
    if parts:
        text += "\n\n" + "\n".join(f"=== {_named([(first, last)])} of {count}{note} ===" + ("\n" + body if body else "")
                                   for first, last, note, body in parts)
    labels = [(p, f"Page {p} of {count}:") for p in groups["returned"]] if output == "images" else []
    return Answer(text, labels, follow_up, _groups(groups, later, untried + outside))


def _groups(groups, later=(), outside=()):
    """The page groups of an Answer, each as ranges. Pages behind a false page count are outside, too."""
    named = {name: _ranges(groups.get(name, ())) for name in ("returned", "cut", "without_text", "failed")}
    return {**named, "later": list(later), "outside": list(outside)}


# --- Running the reader ---

HELLO_SECONDS = 5           # a worker that starts at all says hello within a fraction of a second
MEMORY_BYTES = 768 << 20    # the worker's memory: four pages scanned at 600 dpi in colour take 130 MB
POLL_SECONDS = 0.01         # between two looks at the memory: the fastest growth goes some 50 MB past the limit
CHUNK = 1 << 16             # moved through a pipe at a time: the most that a macOS pipe holds
STDERR_BYTES = 16 << 10     # kept of the worker's stderr, only to tell two failed starts apart
HELLO_BYTES = 2 + 40        # the protocol number and the parser's version
CODE_BYTES = 20             # more than any code in a frame has
VERSION = re.compile(r"[0-9A-Za-z.+!-]+")
PIN = re.compile(r"^pypdfium2==(\S+)", re.M)

# Where the reader's parts are. python, prefix and base_prefix are those of the Python that runs
# this server: the venv's own path, because the Python behind it would not be the venv's.
Paths = namedtuple("Paths", "sandbox python prefix base_prefix worker parser requirements")
HERE = Path(__file__).resolve().parent
PATHS = Paths("/usr/bin/sandbox-exec", sys.executable, sys.prefix, sys.base_prefix,
              HERE / "pdfworker.py", HERE / "pdf-parser", HERE / "pdf-requirements.txt")

# How a start of the worker went. state: "works" or a key of NOT_STARTED. version: the parser's,
# where the worker named one. reason: a clause. remedy: sentences, or "" when nothing helps.
# fixable: the user can put it right on this Mac.
Start = namedtuple("Start", "state version reason remedy fixable")

SETUP_AGAIN = "Run setup.sh again."
NEWER_PLUGIN = "Look for a newer version of this plugin."
NOT_STARTED = {     # state: (reason, remedy, fixable)
    "no-sandbox": ("macOS did not start the sandbox that PDFs are read in", NEWER_PLUGIN, False),
    "nested": ("this connector was started inside another sandbox, and macOS does not allow one within another",
               "Turn hosting on with setup.sh host on: macOS itself then starts the connector. The health check in "
               "Terminal may pass all the same, because the limit comes from the program that started this connector.",
               False),
    "no-python": ("the Python that reads PDFs is missing or may not start", SETUP_AGAIN, True),
    "not-confined": ("the sandbox that PDFs are read in lets through what it must hold back", NEWER_PLUGIN, False),
    "no-parser": ("the PDF parser is missing or does not load", SETUP_AGAIN, True),
    "old-macos": ("the PDF parser needs macOS 13 or newer", "", False),
    "other-parser": ("the installed PDF parser is version {}, and this plugin works with {}", SETUP_AGAIN, True),
    "updated": ("Telegram for Claude was updated while Claude was running",
                "Quit Claude with ⌘Q and reopen it.", True),
    "no-start": ("the PDF reader {}", NEWER_PLUGIN, False),
}

# What came of one PDF. start: how the worker started; unless its state is "works", nothing was read.
# count: the pages the file declares, or None when it was not opened. form_fields: it has some.
# results: for compose_answer; a picture is ("image", (width, height, RGB rows without padding)).
# end: "" when every page asked for was dealt with, else "not-started", the worker's code for a file
# that does not open ("password", "not-a-pdf", "no-pages"), or a key of EARLY. stopped and crashed:
# what compose_answer wants to know about an early end.
Reading = namedtuple("Reading", "start count form_fields results end stopped crashed")

EARLY = {   # end: (stopped, crashed)
    "time": ("the time for one call ran out", False),
    "memory": ("reading it took more memory than the PDF reader may use", True),
    "cpu": ("reading it took more computing time than the PDF reader may use", True),
    "crash": ("the PDF reader crashed on it", True),
    "invalid": ("the PDF reader gave an invalid answer", True),
}
NO_TEXT, NOT_DRAWN = "the PDF parser could not take its text out", "the PDF parser could not draw it"

_passed = {}    # paths: Start. Only starts that worked: after a repair PDFs work without restarting Claude


async def preflight(paths=PATHS):
    """Whether PDFs can be read here, as a Start. It runs the worker without a document."""
    if paths not in _passed:
        reading = await _supervised(_Worker(paths, _Answer(paths.requirements), b"", HELLO_SECONDS))
        if reading.start.state != "works":
            return reading.start
        _passed[paths] = reading.start
    return _passed[paths]


async def read_document(data, ranges, limit, edge, seconds, paths=PATHS):
    """Read one PDF, as a Reading.

    data: the file. ranges: from parse_pages. limit: CALL_PAGES[output]. edge: None for text, else
    the pixels of each picture's long side. seconds: the time left for this, at least HELLO_SECONDS;
    the worker gets no more than its own limit in any case.
    """
    request = json.dumps({"pages": ranges, "limit": limit, "edge": edge}).encode()
    request = b"".join(struct.pack(">I", len(part)) + part for part in (request, data))
    return await _supervised(_Worker(paths, _Answer(paths.requirements, (ranges, limit, edge)), request, seconds))


async def _supervised(worker):
    """Run the worker in a thread of its own. However this ends, a cancelled call included, the worker is killed.

    Not in asyncio's shared threads: the server's name lookups need those, and a queue there would
    use up the worker's time. The cleanup awaits nothing: after a cancel by the client the next
    await is cancelled, too.
    """
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    thread = ThreadPoolExecutor(1)
    try:
        return await asyncio.get_running_loop().run_in_executor(thread, worker.run)
    finally:
        worker.stop()
        thread.shutdown(wait=False)


def _not_started(state, *details, version=""):
    if state == "no-parser":
        import platform
        release = platform.mac_ver()[0].split(".")[0]
        if release.isdigit() and int(release) < 13:
            state = "old-macos"     # setup.sh does not install the parser there
    reason, remedy, fixable = NOT_STARTED[state]
    return Start(state, version, reason.format(*details), remedy, fixable)


def _command(paths):
    """The start command that pdfworker.py describes."""
    python, base = os.path.realpath(paths.python), os.path.realpath(paths.base_prefix)
    app = os.path.join(base, "Resources/Python.app/Contents/MacOS/Python")
    names = {"PYTHON": python, "PYTHON_ROOT": base, "PYTHON_APP": app if os.path.exists(app) else python,
             "VENV": os.path.realpath(paths.prefix), "WORKER": os.path.realpath(paths.worker),
             "PARSER": os.path.realpath(paths.parser)}
    given = [part for name, value in names.items() for part in ("-D", f"{name}={value}")]
    return [str(part) for part in (paths.sandbox, "-p", pdfworker.PROFILE, *given,
                                   paths.python, "-I", paths.worker, paths.parser)]


def _footprint(pid):
    """The memory a process uses in bytes, compressed memory included; 0 once it has ended."""
    usage = ctypes.create_string_buffer(96)     # struct rusage_info_v0; ri_phys_footprint is at 72
    ctypes.CDLL(None).proc_pid_rusage(pid, 0, usage)
    return struct.unpack_from("=Q", usage, 72)[0]


class _Invalid(Exception):
    """The worker sent something that its protocol does not allow. Carries none of it."""


class _Answer:
    """The worker's answer, checked frame by frame before anything is used.

    It is untrusted: a hostile PDF may have taken the worker over. A length is checked before its
    bytes are waited for, and pages must come exactly in the order in which the worker has to
    pick them, so the page being read is known when the answer breaks off.
    """

    def __init__(self, requirements, request=None):
        self.requirements, self.request = requirements, request
        self.start, self.count, self.form_fields, self.results, self.refused = None, None, False, {}, ""
        self.done = False
        self.buffer, self.pages = bytearray(), None
        # The frames that may come next: the longest payload of each, and what takes it.
        self.expected = {b"H": (HELLO_BYTES, self.hello), b"X": (CODE_BYTES, self.gave_up)}

    def feed(self, data):
        self.buffer += data
        while not self.done and len(self.buffer) >= 5:
            kind, length = struct.unpack_from(">cI", self.buffer)
            longest, take = self.expected.get(kind, (-1, None))
            if length > longest:
                raise _Invalid
            if len(self.buffer) < 5 + length:
                return
            payload = bytes(self.buffer[5:5 + length])
            del self.buffer[:5 + length]
            take(payload)

    def hello(self, payload):
        version = payload[2:].decode("ascii", "replace")
        if int.from_bytes(payload[:2], "big") != pdfworker.PROTOCOL:
            self.start = _not_started("updated")
        elif not VERSION.fullmatch(version):
            raise _Invalid
        else:
            pin = self.pinned()
            self.start = (Start("works", version, "", "", False) if version == pin
                          else _not_started("other-parser", version, pin or "another one", version=version))
        self.done = self.start.state != "works" or not self.request
        self.expected = {b"D": (5, self.document), b"X": (CODE_BYTES, self.gave_up)}

    def pinned(self):
        """The parser version that setup.sh installs, read now: an update can change it under a running server."""
        try:
            found = PIN.search(Path(self.requirements).read_text())
        except OSError:
            return None
        return found and found[1]

    def gave_up(self, payload):
        code = payload.decode("ascii", "replace")
        if code not in (("password", "not-a-pdf", "no-pages") if self.start else ("not-confined", "no-parser")):
            raise _Invalid
        if self.start:
            self.refused = code
        else:
            self.start = _not_started(code)
        self.done = True

    def document(self, payload):
        if len(payload) != 5:
            raise _Invalid
        count, form_fields = struct.unpack(">IB", payload)
        if not 0 < count < 10 ** PAGES_DIGITS or form_fields > 1:
            raise _Invalid
        self.count, self.form_fields = count, form_fields == 1
        ranges, limit, edge = self.request
        self.pages = pdfworker.pages_to_read(ranges, count, limit)
        content = ({b"P": (8 + 3 * edge * edge, self.picture)} if edge
                   else {b"T": (5 + 4 * pdfworker.TEXT_LIMIT, self.text)})
        self.expected = {**content, b"F": (4 + CODE_BYTES, self.failure), b"E": (0, self.end)}

    def next_page(self, payload):
        """The page number that a frame starts with, and the rest of the frame."""
        number = int.from_bytes(payload[:4], "big")
        if len(payload) < 4 or number != next(self.pages, None):
            raise _Invalid
        return number, payload[4:]

    def text(self, payload):
        number, content = self.next_page(payload)
        try:
            text = content[1:].decode()
        except UnicodeDecodeError:
            raise _Invalid from None
        # The mark of a text that the worker cut is not passed on: compose_answer cuts such a page much earlier.
        if content[:1] not in (b"\0", b"\1") or len(text) > pdfworker.TEXT_LIMIT:
            raise _Invalid
        self.results[number] = "text", text

    def picture(self, payload):
        number, content = self.next_page(payload)
        if len(content) < 4:
            raise _Invalid
        (width, height), edge = struct.unpack_from(">HH", content), self.request[2]
        if not (0 < width <= edge and 0 < height <= edge and len(content) == 4 + width * height * 3):
            raise _Invalid
        self.results[number] = "image", (width, height, content[4:])

    def failure(self, payload):
        number, code = self.next_page(payload)
        if code not in (b"unloadable", b"failed"):
            raise _Invalid
        self.results[number] = (("unloadable", None) if code == b"unloadable"
                                else ("failed", NOT_DRAWN if self.request[2] else NO_TEXT))

    def end(self, _):
        if next(self.pages, None) is not None:
            raise _Invalid
        self.done = True


class _Worker:
    """One worker process. run() belongs in a thread of its own; stop() can be called from anywhere.

    The thread moves the bytes, watches the clock and looks at the memory. On the event loop all
    three would pause whenever another tool blocks it, and a hostile file needs less than that.
    """

    def __init__(self, paths, answer, request, seconds):
        self.paths, self.answer, self.request = paths, answer, memoryview(request)
        began = time.monotonic()
        self.hello_seconds = min(seconds, HELLO_SECONDS)
        self.hello_by, self.end_by = began + self.hello_seconds, began + min(seconds, pdfworker.WALL_SECONDS)
        self.child, self.stopped, self.stderr = None, False, b""
        self.lock = threading.Lock()

    def stop(self):
        """Kill the worker with its process group, without waiting for anything."""
        self.stopped = True     # a worker that is only being started now is killed by run()
        with self.lock:
            if self.child and self.child.returncode is None:
                try:
                    os.killpg(self.child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass    # it has ended and only waits to be collected

    def exit_code(self):
        with self.lock:     # collecting it frees its process ID, which stop() must not hit afterwards
            return self.child.poll()

    def run(self):
        """Start the worker and stay with it to its end; what came of it, as a Reading."""
        try:
            self.child = subprocess.Popen(_command(self.paths), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, bufsize=0, env={}, cwd="/", start_new_session=True)
        except FileNotFoundError:
            return self.reading(_not_started("no-sandbox"))
        except OSError as e:
            return self.reading(_not_started("no-start", f"could not be started ({e.strerror})"))
        try:
            how = self.watch()
        except _Invalid:
            how = "invalid"
        finally:
            self.stop()
            while self.exit_code() is None:
                time.sleep(0.001)
            for pipe in (self.child.stdin, self.child.stdout, self.child.stderr):
                pipe.close()
        return self.reading(self.answer.start or self.failed_start(how), how)

    def reading(self, start, how=None):
        answer = self.answer
        if start.state != "works":
            end = "not-started"
        elif answer.done:
            end = answer.refused
        elif how in EARLY:
            end = how
        else:
            end = "cpu" if how == -signal.SIGXCPU else "crash"
        return Reading(start, answer.count, answer.form_fields, answer.results, end, *EARLY.get(end, ("", False)))

    def failed_start(self, how):
        """The Start of a worker that ended without a hello frame. how: what watch returned."""
        if how == 65:
            return _not_started("no-sandbox")
        if how == 71 and b"sandbox_apply" in self.stderr:
            return _not_started("nested")
        if how == 71 and b"execvp" in self.stderr:
            return _not_started("no-python")
        if how == "time":
            what = f"did not answer within {self.hello_seconds:g} seconds"
        elif how == "memory":
            what = "took too much memory before it was ready"
        elif how == "invalid":
            what = "gave an invalid answer before it was ready"
        elif how is not None and how < 0:
            what = f"was ended by signal {-how} ({signal.Signals(-how).name}) before it was ready"
        else:
            what = f"ended with exit code {how} before it was ready"
        return _not_started("no-start", what)

    def watch(self):
        """Pass the bytes on until the answer is complete, a limit is reached or the worker has ended.

        Returns None, a key of EARLY, or the exit code.
        """
        child, answer = self.child, self.answer
        with selectors.PollSelector() as pipes:
            for pipe, event in ((child.stdin, selectors.EVENT_WRITE), (child.stdout, selectors.EVENT_READ),
                                (child.stderr, selectors.EVENT_READ)):
                os.set_blocking(pipe.fileno(), False)
                pipes.register(pipe, event)
            while not self.stopped:
                code = self.exit_code()     # before reading: all that an ended worker has said is in the pipes by now
                ready = pipes.select(POLL_SECONDS if code is None else 0)
                for key, _ in ready:
                    if not (self.send(key.fd) if key.fileobj is child.stdin else self.receive(key.fd, key.fileobj)):
                        pipes.unregister(key.fileobj)
                        key.fileobj.close()
                if answer.done:
                    return None
                if code is not None and not ready:
                    return code
                if time.monotonic() > (self.end_by if answer.start else self.hello_by):
                    return "time"
                if _footprint(child.pid) > MEMORY_BYTES:
                    return "memory"
        return None

    def send(self, pipe):
        """Write a part of the request; False once there is nothing more to write or nobody to read it."""
        try:
            self.request = self.request[os.write(pipe, self.request[:CHUNK]):]
        except BrokenPipeError:
            return False    # it ended early: its frames and its exit code say why
        return len(self.request) > 0

    def receive(self, pipe, source):
        """Take what the worker wrote; False at the end of the pipe."""
        data = os.read(pipe, CHUNK)
        if source is self.child.stdout:
            self.answer.feed(data)
        else:
            self.stderr += data[:STDERR_BYTES - len(self.stderr)]   # the rest is dropped, so that it never blocks
        return len(data) > 0
