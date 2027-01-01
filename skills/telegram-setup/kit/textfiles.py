"""Text files attached to Telegram messages: which ones are read, how they are decoded, and HTML as text.

documents.py imports the first part. Such a file has no pages, so its text is cut into pages of
PAGE_CHARS here, and the answer, the page ranges and the follow-up calls work as they do for a PDF.

Run as a program, this file turns HTML into readable text: UTF-8 on stdin, a JSON object on
stdout; with the argument "hidden", what the HTML hides comes along, marked. That happens in a
process of its own, without the Telegram login, because a file can be written to keep Python's
parser busy for minutes; documents.py ends the process when its time is up. The parser is plain
Python and only ever produces text, so it needs no sandbox like the PDF reader's. Nothing is
fetched: links and pictures are named, never opened.

Standard library only.
"""
import codecs
import json
import re
import sys
from html.parser import HTMLParser

PAGE_CHARS = 5_000      # four pages fill one answer

PDF = "PDF"
HTML = "HTML"
BY_ENDING = {".md": "Markdown", ".markdown": "Markdown", ".html": HTML, ".htm": HTML, ".txt": "text",
             ".csv": "CSV", ".json": "JSON", ".log": "log"}
BY_MIME = {"text/markdown": "Markdown", "text/x-markdown": "Markdown", "text/html": HTML,
           "application/xhtml+xml": HTML, "text/plain": "text", "text/csv": "CSV", "application/json": "JSON"}
UNTYPED = ("", "unknown", "application/octet-stream")   # MIME types that say nothing about the file


def format_of(mime, name):
    """The format this file is declared to have, one that can be read, or "".

    The sending app sets both, so only the downloaded bytes can prove it. For text the ending goes
    first: Windows calls a .csv an Excel file, and many apps call a .md plain text or nothing at all.
    """
    dot = name.rfind(".")
    ending = name[dot:].lower() if dot >= 0 else ""
    if mime == "application/pdf" or (mime in UNTYPED and ending == ".pdf"):
        return PDF
    if ending == ".pdf" or mime.partition("/")[0] in ("image", "audio", "video"):
        return ""
    return BY_ENDING.get(ending) or BY_MIME.get(mime, "")


# --- Bytes to text ---

MARKS = ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))
CHARSET = re.compile(rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*(windows-125\d|koi8-[ru]|iso-8859-\d{1,2})\b", re.I)
HIGH = re.compile(rb"[\x80-\xff]")
HIGH_PAIR = re.compile(rb"[\x80-\xff]{2}")
LOST = "\ufffd"
SAMPLE = 100_000        # bytes that the guess goes by


def decode(data, html=False):
    """The file's text and the encoding it was read in, "" for UTF-8; None when it is not text.

    Without a mark and when it is not UTF-8, the encoding is the one an HTML file names, else a guess
    between the two that old Windows programs leave behind: in Cyrillic text letters outside ASCII
    stand side by side, in Western text they stand alone.
    """
    data = bytes(data)
    for mark, encoding in MARKS:
        if data.startswith(mark):
            return data.decode(encoding, "replace"), "" if encoding == "utf-8-sig" else "UTF-16"
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8"), ""
    except UnicodeDecodeError:
        pass
    text = data.decode("utf-8", "replace")
    if text.count(LOST) * 20 < len(text) - len(text.encode("ascii", "ignore")):
        return text, "UTF-8 with damaged characters"
    named = CHARSET.search(data[:4096]) if html else None
    if named:
        encoding = named[1].decode().lower()
        try:
            return data.decode(encoding, "replace"), encoding
        except LookupError:     # there is no iso-8859-12
            pass
    first = HIGH.search(data).start()       # there is one: the file is not ASCII
    sample = data[first:first + SAMPLE]
    cyrillic = len(HIGH_PAIR.findall(sample)) * 4 > len(HIGH.findall(sample))
    encoding = "windows-1251" if cyrillic else "windows-1252"
    return data.decode(encoding, "replace"), f"{encoding}, which is a guess"


def paginate(text):
    """The text in pages of at most PAGE_CHARS, cut behind a line, else behind a space, else anywhere.

    The same text always gives the same pages, which the calls that read the rest depend on.
    """
    pages, at = [], 0
    while at < len(text):
        end = at + PAGE_CHARS
        if end < len(text):
            half = at + PAGE_CHARS // 2
            end = text.rfind("\n", half, end) + 1 or text.rfind(" ", half, end) + 1 or end
        pages.append(text[at:end])
        at = end
    return pages


# --- HTML to text ---

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
NO_TEXT = {"script", "style", "template", "noscript", "svg", "iframe", "object", "canvas", "audio", "video"}
# APART: with a blank line around.
APART = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "dl", "pre", "blockquote"}
BLOCKS = APART | {"address", "article", "aside", "details", "dd", "div", "dt", "fieldset", "figcaption", "figure",
                  "footer", "form", "header", "hr", "li", "main", "nav", "option", "section", "summary", "tr", "caption"}
TABLE = {"table", "caption", "thead", "tbody", "tfoot", "tr", "td", "th"}
# A start tag that ends open elements without their end tags: (which ones, where the search for them stops).
ENDS = {"li": ({"li"}, {"ul", "ol"}), "dt": ({"dt", "dd"}, {"dl"}), "dd": ({"dt", "dd"}, {"dl"}),
        "option": ({"option"}, {"select"}), "td": ({"td", "th"}, {"table"}), "th": ({"td", "th"}, {"table"}),
        "tr": ({"tr"}, {"table"}),
        **dict.fromkeys(("thead", "tbody", "tfoot"), ({"thead", "tbody", "tfoot", "tr"}, {"table"}))}
HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b", re.I)
SPACE = re.compile(r"[ \t\r\n\f]+")
LINK = re.compile(r"(?:https?|mailto|tel|tg):", re.I)
NEAR = 200              # open elements looked at for the one a tag belongs to: no real page nests deeper
CODE = {"pre", "code", "kbd", "samp"}     # coloured code is cut into elements in the middle of words
OPENING = "([{\u00ab\u201e\u201c/-_"          # no space is put after these, nor before those of CLOSING
CLOSING = ".,:;!?)]}\u00bb\u201d\u2026%/-_"
HIDDEN_LINE = "[hidden] "
LINE_BREAK = re.compile("\r\n|[\r\x0b\x0c\x85\u2028\u2029]")     # as in documents.py
LINE_CHARS = 1_000      # of a hidden line: each page has to start with a line, or the mark would be lost
LINK_CHARS = 300        # shown of an address: tracking links can go on for thousands


class Element:
    def __init__(self, tag, hidden):
        self.tag, self.hidden = tag, hidden
        self.count = 0      # cells of a row, items of a list


def _bare(address):
    return re.sub(r"^(?:https?://|mailto:|tel:)?(?:www\.)?", "", address.strip().lower()).rstrip("/")


class Reader(HTMLParser):
    """Collects what a page shows without its stylesheets, and counts what its own marks hide.

    show: what they hide is collected, too. out: (text, whether it is hidden). want: line breaks due
    before the next text. fresh: a cell, an item or a heading has just begun, so a block inside it
    starts no new line. ended: nothing came since an element ended; apart: nor
    since the next one began, so only their styling keeps the two apart.
    """

    def __init__(self, show=False):
        super().__init__(convert_charrefs=True)
        self.out, self.open, self.title = [], [], []
        self.want, self.prefix, self.fresh, self.spaced = 0, "", False, True
        self.no_text = self.hidden = self.hidden_chars = self.pre = 0
        self.show, self.code, self.ended, self.apart = show, 0, False, False
        self.link = None    # (address, where its text begins in out)

    # Output

    def put(self, text):
        if self.want and self.out:
            self.out.append(("\n" * self.want, False))
        elif self.apart and not self.code and not self.spaced and not self.fresh and self.out:
            if self.out[-1][0][-1:] not in OPENING and text[:1] not in CLOSING and text[:1] != " ":
                text = " " + text
        self.out.append((self.prefix + text, self.hidden > 0))
        self.want, self.prefix, self.fresh, self.ended, self.apart = 0, "", False, False, False
        self.spaced = text[-1:] in (" ", "\n")

    def seen(self):
        return not self.no_text and (self.show or not self.hidden)

    def gap(self, lines):
        if not self.fresh:
            self.want = max(self.want, lines)

    def handle_data(self, data):
        if self.no_text:
            return
        if self.open and self.open[-1].tag == "title":
            self.title.append(data)
            return
        if self.hidden:
            self.hidden_chars += len(data.strip())
        if not self.seen():
            return
        if self.pre:
            self.put(data)
        else:
            data = SPACE.sub(" ", data)
            if self.spaced or self.want or self.fresh or not self.out:
                data = data.lstrip(" ")
            if data:
                self.put(data)

    # Structure

    def handle_starttag(self, tag, attrs):
        targets, stops = ENDS.get(tag, (None, None))
        if targets:
            self.end_open(targets, stops)
        elif tag in BLOCKS:
            self.end_open({"p"}, {"table", "td", "th", "button"})
        attrs = dict(reversed(attrs))   # of a repeated attribute the first one counts
        if tag in VOID:
            hidden = self.marked(attrs)
            self.hidden += hidden
            if self.seen():
                self.apart = self.apart or self.ended
                self.void(tag, attrs)
            self.hidden -= hidden
            return
        if tag == "a":
            self.end_open({"a"}, {"table", "td", "th"})
        element = Element(tag, self.marked(attrs))
        self.open.append(element)
        self.no_text += tag in NO_TEXT
        self.hidden += element.hidden
        self.pre += tag == "pre"
        self.code += tag in CODE
        if self.seen():
            self.apart = self.apart or self.ended or tag == "button"
            self.begin(element, attrs)

    def handle_startendtag(self, tag, attrs):
        """<div/> is an open <div> in HTML; an element without text, as in SVG, does end there."""
        self.handle_starttag(tag, attrs)
        if tag in NO_TEXT:
            self.close_last()

    def handle_endtag(self, tag):
        if tag == "br":
            return self.handle_starttag("br", [])
        if tag in ("body", "html"):
            return None
        stops = set() if tag == "table" else {"table"} if tag in TABLE else {"table", "td", "th"}
        for at in self.near():
            if self.open[at].tag == tag:
                while len(self.open) > at:
                    self.close_last()
                return None
            if self.open[at].tag in stops:
                return None
        return None

    def near(self):
        return range(len(self.open) - 1, max(len(self.open) - NEAR, 0) - 1, -1)

    def in_item(self):
        return any(self.open[at].tag == "li" for at in self.near())

    def end_open(self, targets, stops):
        outermost = None
        for at in self.near():
            if self.open[at].tag in stops:
                break
            if self.open[at].tag in targets:
                outermost = at
        while outermost is not None and len(self.open) > outermost:
            self.close_last()

    def marked(self, attrs):
        return "hidden" in attrs or bool(HIDDEN_STYLE.search(attrs.get("style") or ""))

    def void(self, tag, attrs):
        if tag == "br":
            self.want = min(self.want + 1, 2)
        elif tag == "hr":
            self.gap(2)
        elif tag == "img" and (attrs.get("alt") or "").strip():
            self.put(f"[image: {SPACE.sub(' ', attrs['alt']).strip()}]")

    def begin(self, element, attrs):
        tag = element.tag
        if tag in BLOCKS:
            # A list inside a list follows its item without a blank line.
            inner = tag in ("ul", "ol") and self.in_item()
            self.gap(2 if tag in APART and not inner else 1)
            if inner:
                self.want = min(self.want, 1)
        if tag == "li":
            lists = [e for e in self.open[-NEAR:] if e.tag in ("ul", "ol")]
            if lists:
                lists[-1].count += 1
            mark = f"{lists[-1].count}." if lists and lists[-1].tag == "ol" else "-"
            self.want, self.prefix, self.fresh = max(self.want, 1), "  " * (len(lists) - 1) + mark + " ", True
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.prefix, self.fresh = self.prefix + "#" * int(tag[1]) + " ", True
        elif tag in ("td", "th"):
            row = next((self.open[at] for at in self.near() if self.open[at].tag == "tr"), None)
            if row:
                row.count += 1
                if row.count > 1:
                    self.put(" | ")
            self.fresh = True
        elif tag == "a":
            address = (attrs.get("href") or "").strip()
            self.link = (address, len(self.out)) if LINK.match(address) else None

    def close_last(self):
        element = self.open.pop()
        tag = element.tag
        if self.seen():
            if tag == "a" and self.link:
                address, begun = self.link
                self.link, label = None, "".join(text for text, _ in self.out[begun:])
                if label.strip() and _bare(label) != _bare(address):
                    short = address if len(address) <= LINK_CHARS else address[:LINK_CHARS] + "..."
                    self.put(f" ({short})")
            elif tag in ("td", "th"):
                if not self.fresh:
                    self.want = 0       # the next cell goes on in the same line
                self.fresh = True
            elif tag in BLOCKS:
                if tag in ("tr", "table", "li") or tag[0] == "h":
                    self.fresh, self.prefix = False, ""
                inner = tag in ("ul", "ol") and self.in_item()
                self.gap(2 if tag in APART and not inner else 1)
            self.ended, self.apart = True, self.apart or tag == "button"
        self.no_text -= tag in NO_TEXT
        self.hidden -= element.hidden
        self.pre -= tag == "pre"
        self.code -= tag in CODE

    # Result

    def lines(self):
        """The text in lines, each of them either shown or hidden. A hidden one says so itself.

        A mark at the start and the end of hidden text would not do: the text could contain the end
        mark, and a page could begin between the two.
        """
        lines = [["", False]]
        for text, hidden in self.out:
            for at, part in enumerate(LINE_BREAK.sub("\n", text).split("\n")):
                if at or (part.strip() and lines[-1][0].strip() and lines[-1][1] != hidden):
                    lines.append(["", False])
                    part = part if at else part.lstrip(" ")
                if part:
                    lines[-1][1] = hidden if part.strip() else lines[-1][1]
                    lines[-1][0] += part
        for text, hidden in lines:
            text = text.rstrip(" ")
            while hidden and len(text) > LINE_CHARS:
                cut = text.rfind(" ", LINE_CHARS // 2, LINE_CHARS) + 1 or LINE_CHARS
                yield HIDDEN_LINE + text[:cut]
                text = text[cut:]
            yield HIDDEN_LINE + text if hidden else text


def html_text(html, show=False):
    """{"text": what the page shows, "hidden": how many characters its own marks hide}. show: those come, too."""
    reader = Reader(show)
    reader.feed(html)
    reader.close()
    text = "\n".join(reader.lines()).strip("\n")
    title = SPACE.sub(" ", "".join(reader.title)).strip()
    if title:
        text = f"Title: {title}\n\n{text}"
    return {"text": text, "hidden": reader.hidden_chars}


if __name__ == "__main__":
    json.dump(html_text(sys.stdin.buffer.read().decode("utf-8", "replace"), "hidden" in sys.argv[1:]), sys.stdout)
