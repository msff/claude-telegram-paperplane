"""The PDF reader's child process: one PDF in on stdin, its text or page pictures out as frames.

The PDF comes from a chat, so neither the file nor the native parser that reads it is
trusted. The parser therefore runs only here, for one request, and never in the server
that holds the Telegram login. This program limits itself, checks from the inside that the
sandbox around it holds, and only then loads the parser. To the server its answers are
untrusted input: check every length, number and order before using them.

Starting it
-----------
  /usr/bin/sandbox-exec -p PROFILE -D NAME=value ... <venv>/bin/python -I <this file> <parser folder>

with an empty environment, working directory /, a session of its own, and pipes for stdin,
stdout and stderr. stderr can quote the document, so it must not reach a log. The names,
each with its symlinks resolved (the sandbox compares resolved paths):

  PYTHON       the file behind the venv's python
  PYTHON_ROOT  sys.base_prefix of that Python
  PYTHON_APP   <PYTHON_ROOT>/Resources/Python.app/Contents/MacOS/Python, which framework builds such as
               Homebrew's start in place of PYTHON; where there is no such file, PYTHON again
  VENV         sys.prefix
  WORKER       this file
  PARSER       the folder setup.sh installs the parser into

Request, on stdin
-----------------
Two blocks, each a 4-byte length and that many bytes. All integers here are big-endian.

  1. JSON: {"pages": [[first, last], ...], "limit": 220, "edge": null}
     pages  ascending ranges that do not overlap; page 1 is the first, both ends count, and a
            last of null means up to the end. The worker reads the first `limit` of these pages
            that the file declares: pages_to_read picks them, here and in the server.
     edge   null for text, else the pixels that the long edge of each page picture gets.
  2. The PDF.

Both may be written at once, without waiting for the hello frame. Closing stdin instead
ends the worker quietly after its hello: that is the check that needs no document.

Answer, on stdout
-----------------
Frames, each a 1-byte type, a 4-byte payload length and the payload, in this order:

  H  2 bytes protocol number, then the parser's version in ASCII. The layout of this frame
     stays the same in every protocol, so an older server can always read the number.
  D  4 bytes page count as the file declares it, which can be false; 1 byte, 1 if it has form fields.
  Then one frame for each page picked, in ascending order. Each starts with the 4-byte page number:
  T  1 byte, 1 if the text was cut at TEXT_LIMIT characters; the text in UTF-8, exactly as the
     parser gave it. No text at all means that the page has no text layer.
  P  2 bytes width, 2 bytes height, then width x height x 3 bytes: RGB, rows from the top, no padding.
  F  an ASCII code; the pages after this one may still come:
     unloadable    the file does not deliver this page: it is damaged, or its page count is false
     failed        the page is there, but its text or picture could not be made
  E  empty: every page picked has been dealt with.

  X  an ASCII code, in place of the next frame when the worker gives up; nothing follows it:
     not-confined  instead of H: the sandbox let something through that it must refuse
     no-parser     instead of H: the parser is missing or does not load
     not-a-pdf     instead of D: not a PDF, or too damaged to open
     password      instead of D: encrypted, and an empty password does not open it
     no-pages      instead of D: a PDF without pages

An answer that ends without E or X was cut off by a crash or a limit, while the worker was
busy with the frame that would have come next.
"""
import ctypes
import itertools
import json
import math
import os
import resource
import signal
import socket
import struct
import sys

PROTOCOL = 1            # raise it whenever a frame or the request changes its meaning
WALL_SECONDS = 20       # the longest a server lets one worker run; also its CPU limit
ALARM_SECONDS = WALL_SECONDS + 5    # ends a hung worker whose server was killed and cannot do it
ADDRESS_BYTES = 1 << 30  # new address space: above the server's 768 MB memory limit, this stops one huge allocation
TEXT_LIMIT = 100_000    # characters per page: five times what one answer holds, so cleaning can remove a lot
MAX_ASPECT = 5          # a page longer than 1:5 gives a strip too thin to read
KERN_PROCARGS2 = 49     # sysctl: a process's arguments and the environment it was started with

# Everything is refused unless listed. On every start confined() tries three things: to read a file
# outside, to connect a socket, to read the server's launch environment. It does not notice any other
# hole, so tests/test_pdfworker.py lists every rule that may stand here: review a new one first.
PROFILE = """
(version 1)
(deny default)

; Other processes stay hidden: the server's launch environment holds the Telegram login.
; macOS's own libraries ask about the process they run in and abort when that is refused.
(deny process-info*)
(allow process-info* (target self))

(allow process-exec* (literal (param "PYTHON")) (literal (param "PYTHON_APP")))

; Names, sizes and dates, but no contents and no listings: without this the symlinks that
; lead to Python cannot be followed.
(allow file-read-metadata)
(allow file-read*
  (literal "/")
  (subpath (param "PYTHON_ROOT")) (subpath (param "VENV")) (literal (param "WORKER")) (subpath (param "PARSER"))
  (subpath "/usr/lib") (subpath "/System/Library") (subpath "/System/Volumes/Preboot/Cryptexes")
  (subpath "/Library/Fonts")
  (literal "/dev/null") (literal "/dev/urandom"))

; Hardware and system version, by name. An open sysctl-read would give the environments away again.
(allow sysctl-read
  (sysctl-name-prefix "hw.")
  (sysctl-name "kern.ostype") (sysctl-name "kern.osrelease") (sysctl-name "kern.osversion")
  (sysctl-name "kern.osproductversion") (sysctl-name "kern.version") (sysctl-name "kern.hostname")
  (sysctl-name "kern.usrstack64"))
"""


def set_limits():
    """Limits that hold even when the server is gone, set before anything else runs."""
    signal.alarm(ALARM_SECONDS)
    for limit, value in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 0), (resource.RLIMIT_NPROC, 0),
                         (resource.RLIMIT_CPU, WALL_SECONDS)):
        resource.setrlimit(limit, (value, value))
    try:
        limit_address_space()
    except (ValueError, OSError):
        pass    # not every macOS accepts it; the server watches the memory in any case


def limit_address_space():
    """Allow ADDRESS_BYTES on top of what is mapped now.

    macOS refuses any limit below the current size, which is hundreds of gigabytes for an
    idle Python and differs between runs. So the current size is found by trying.
    """
    low, high = 0, 1 << 50
    while high - low > 1 << 20:
        middle = (low + high) // 2
        try:
            resource.setrlimit(resource.RLIMIT_AS, (middle, resource.RLIM_INFINITY))
            resource.setrlimit(resource.RLIMIT_AS, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
            high = middle
        except (ValueError, OSError):
            low = middle
    resource.setrlimit(resource.RLIMIT_AS, (high + ADDRESS_BYTES, high + ADDRESS_BYTES))


def read_outside():
    with open("/etc/hosts", "rb") as f:
        f.read(1)


def connect():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("127.0.0.1", 9))     # for a datagram socket this sends nothing


def read_server_environment():
    libc = ctypes.CDLL(None, use_errno=True)
    room = ctypes.create_string_buffer(1 << 20)
    name, size = (ctypes.c_int * 3)(1, KERN_PROCARGS2, os.getppid()), ctypes.c_size_t(len(room))
    if libc.sysctl(name, 3, room, ctypes.byref(size), None, 0) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def confined():
    """Whether the sandbox refuses the three things tried here, from the inside, on every start.

    That shows that a sandbox is there and works, not that its profile has no other hole. Only
    "not permitted" counts as refused: any other outcome means that the attempt got past the
    sandbox and failed, if at all, for a reason of its own.
    """
    for attempt in (read_outside, connect, read_server_environment):
        try:
            attempt()
        except PermissionError:
            continue
        except OSError:
            pass
        return False
    return True


def send(kind, payload=b""):
    sys.stdout.buffer.write(struct.pack(">cI", kind, len(payload)) + payload)
    sys.stdout.buffer.flush()


def receive():
    """The next block of the request, or None when the server closed the pipe instead."""
    length = sys.stdin.buffer.read(4)
    return sys.stdin.buffer.read(int.from_bytes(length, "big")) if len(length) == 4 else None


def pages_to_read(ranges, count, limit):
    """The first `limit` requested pages that the file declares. count can be false, so nothing loops over it."""
    pages = (page for first, last in ranges for page in range(first, (count if last is None else min(last, count)) + 1))
    return itertools.islice(pages, limit)


def read_text(page):
    """Whether the text was cut, as one byte, and the text.

    On a page turned by 90 or 270 degrees the parser's bounded text has no line breaks, which joins
    the figures of one row to the next. Its other call keeps them, and also returns text outside the
    visible page, so it is used on those pages only.
    """
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_range() if page.get_rotation() in (90, 270) else textpage.get_text_bounded()
    finally:
        textpage.close()
    return bytes([len(text) > TEXT_LIMIT]) + text[:TEXT_LIMIT].encode()


def draw(page, edge):
    short, long = sorted(page.get_size())
    if not (0 < short and long < math.inf and long <= short * MAX_ASPECT):
        raise ValueError("no usable shape")
    # The parser rounds both sides up: half a pixel less keeps the long one at the edge asked for.
    bitmap = page.render(scale=(edge - 0.5) / long, rev_byteorder=True)
    try:
        return struct.pack(">HH", bitmap.width, bitmap.height) + bytes(bitmap.buffer)
    finally:
        bitmap.close()


def read_page(document, number, edge):
    """One page as (frame type, what follows the page number). Whatever goes wrong stays with this page.

    The errors themselves are dropped: their text comes from the parser and may quote the document.
    """
    try:
        page = document[number - 1]
    except Exception:
        return b"F", b"unloadable"
    try:
        return (b"P", draw(page, edge)) if edge else (b"T", read_text(page))
    except Exception:
        return b"F", b"failed"
    finally:
        page.close()


def load(parser):
    """The parser package from this folder. A copy that this Python has elsewhere is not the pinned one."""
    sys.path.insert(0, parser)
    import pypdfium2
    folder = os.path.realpath(parser) + os.sep
    for name, module in list(sys.modules.items()):
        # The library itself is in a package of its own, pypdfium2_raw.
        if name.startswith("pypdfium2") and not os.path.realpath(module.__file__).startswith(folder):
            raise ImportError(name)
    return pypdfium2


def main(parser):
    set_limits()
    if not confined():
        return send(b"X", b"not-confined")
    try:
        pypdfium2 = load(parser)
    except Exception:   # a half-made folder fails in other ways than ImportError; the remedy is the same
        return send(b"X", b"no-parser")
    send(b"H", struct.pack(">H", PROTOCOL) + pypdfium2.PYPDFIUM_INFO.version.encode())

    request, data = receive(), receive()
    if request is None or data is None:
        return None
    request = json.loads(request)
    try:
        document = pypdfium2.PdfDocument(data)
    except pypdfium2.PdfiumError as e:
        # 4: a password is needed, 5: a kind of encryption the parser does not know,
        # 0: nothing went wrong, which is how it refuses a file without pages.
        return send(b"X", {4: b"password", 5: b"password", 0: b"no-pages"}.get(e.err_code, b"not-a-pdf"))
    try:
        if request["edge"]:
            document.init_forms()   # must come before the first page; without it a completed form looks empty
        count = len(document)
        send(b"D", struct.pack(">IB", count, document.get_formtype() != pypdfium2.raw.FORMTYPE_NONE))
        for number in pages_to_read(request["pages"], count, request["limit"]):
            kind, content = read_page(document, number, request["edge"])
            send(kind, struct.pack(">I", number) + content)
        send(b"E")
    finally:
        document.close()


if __name__ == "__main__":
    main(sys.argv[1])
