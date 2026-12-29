"""Read a PDF attached to a Telegram message: which pages one call reads, and how it answers.

A client cuts off or refuses an answer that is too long, so a longer document takes several
calls. Nothing is kept between them: every answer prints the complete call that reads the
rest, which is the request minus the pages this call dealt with. The first line says which
pages came back out of how many, so a part never looks like the whole.

The document is untrusted. Its text is cleaned here, in the server, whatever the reader sent,
and none of its lines can start the way this tool's own lines start.

Everything here works on plain data. Page ranges are (first, last) pairs; last is None for an
open end. Top-level imports stay standard-library only, like serve.py's.
"""
import itertools
import json
import re
import unicodedata
from collections import namedtuple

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
