"""Builds the small synthetic PDFs beside this script, with the standard library only.

  python3 -B tests/fixtures/build_fixtures.py

Every document is made up here; none comes from a real file. No font is embedded: the
Latin text uses a font every PDF reader carries, the Cyrillic text one that macOS has.
The output is the same on every run, so a rebuild without a change leaves git clean.

  text.pdf         page 1 Latin text, page 2 Cyrillic text, page 3 a red and white picture, no text layer
  form.pdf         one text field that is filled in, and has no ready-made drawing of its value
  password.pdf     encrypted, opens with the password "secret"
  no-password.pdf  encrypted, opens with an empty password
  million.pdf      declares a million pages and has two
  shapes.pdf       pages with odd boxes: 1 cropped to nothing, 2 endlessly wide, 3 a 1:50 strip,
                   4 a 1:4 strip, 5 a box of zeros, 6 corners swapped
  no-pages.pdf     a valid file without a page
  turned.pdf       the lines of a table on pages stored sideways: 1 turned by 90 degrees, 2 by 270
"""
import hashlib
from pathlib import Path

LATIN = "Quarterly report: revenue grew by twelve percent."
CYRILLIC = "Договор оказания услуг"
FIELD_VALUE = "Filled in by hand"
TABLE = ("Invoice 17", "1 Consulting 1 200.00", "2 Travel 350.00", "3 Hotel 410.50", "4 Total due 1 960.50")
A4 = (0, 0, 595, 842)
PASSWORD_PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")


def rc4(key, data):
    box, j, out = list(range(256)), 0, bytearray()
    for i in range(256):
        j = (j + box[i] + key[i % len(key)]) % 256
        box[i], box[j] = box[j], box[i]
    i = j = 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + box[i]) % 256
        box[i], box[j] = box[j], box[i]
        out.append(byte ^ box[(box[i] + box[j]) % 256])
    return bytes(out)


class Document:
    """Numbers the objects and writes the file. Object 1 is the catalog, object 2 the page tree."""

    def __init__(self, password=None):
        self.objects = [b"", b""]
        self.pages = []
        self.catalog = b""
        self.key = None
        if password is not None:
            # The 40-bit scheme of PDF 1.1: old, short to write down, and every reader still opens it.
            padded = (password.encode() + PASSWORD_PAD)[:32]
            owner = rc4(hashlib.md5(PASSWORD_PAD).digest()[:5], padded)
            self.id = hashlib.md5(b"synthetic fixture").digest()
            self.key = hashlib.md5(padded + owner + (0xFFFFFFFC).to_bytes(4, "little") + self.id).digest()[:5]
            self.encrypt = b"<< /Filter /Standard /V 1 /R 2 /P -4 /O <%s> /U <%s> >>" % (
                owner.hex().encode(), rc4(self.key, PASSWORD_PAD).hex().encode())

    def add(self, body):
        self.objects.append(body)
        return len(self.objects)

    def stream(self, data, entries=b""):
        number = len(self.objects) + 1
        if self.key:
            data = rc4(hashlib.md5(self.key + number.to_bytes(3, "little") + b"\0\0").digest()[:10], data)
        return self.add(b"<< %s /Length %d >>\nstream\n%s\nendstream" % (entries, len(data), data))

    def page(self, content, resources=b"", box=A4, entries=b""):
        drawing = self.stream(content)
        self.pages.append(self.add(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [%s] /Resources << %s >> /Contents %d 0 R %s >>"
            % (b" ".join(b"%d" % v for v in box), resources, drawing, entries)))

    def write(self, count=None):
        kids = b" ".join(b"%d 0 R" % n for n in self.pages)
        self.objects[0] = b"<< /Type /Catalog /Pages 2 0 R %s >>" % self.catalog
        count = len(self.pages) if count is None else count
        self.objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, count)
        out, offsets = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"), []
        for number, body in enumerate(self.objects, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
        table = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1)
        out += b"".join(b"%010d 00000 n \n" % at for at in offsets)
        extra = b""
        if self.key:
            extra = b"/Encrypt %s /ID [<%s> <%s>]" % (self.encrypt, *[self.id.hex().encode()] * 2)
        out += b"trailer\n<< /Size %d /Root 1 0 R %s >>\nstartxref\n%d\n%%%%EOF\n" % (len(offsets) + 1, extra, table)
        return bytes(out)


def latin_font(doc):
    return doc.add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")


def cyrillic_font(doc):
    """Arial, not embedded, with the Windows Cyrillic codes spelled out as glyph names."""
    codes = (*range(10017, 10023), *range(10024, 10050), *range(10065, 10071), *range(10072, 10098))
    names = [f"/afii{n}" for n in codes]
    descriptor = doc.add(b"<< /Type /FontDescriptor /FontName /ArialMT /Flags 32 /FontBBox [-665 -325 2000 1006] "
                         b"/ItalicAngle 0 /Ascent 905 /Descent -212 /CapHeight 716 /StemV 80 >>")
    return doc.add(b"<< /Type /Font /Subtype /TrueType /BaseFont /ArialMT /FontDescriptor %d 0 R /Encoding "
                   b"<< /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [192 %s] >> >>"
                   % (descriptor, " ".join(names).encode()))


def words(text, encoding="cp1252", size=20, at=(60, 700)):
    return b"BT /F1 %d Tf %d %d Td (%s) Tj ET" % (size, *at, text.encode(encoding))


def text_pdf():
    doc = Document()
    latin, cyrillic = latin_font(doc), cyrillic_font(doc)
    doc.page(words(LATIN), b"/Font << /F1 %d 0 R >>" % latin)
    doc.page(words(CYRILLIC, "cp1251"), b"/Font << /F1 %d 0 R >>" % cyrillic)
    squares = b"".join((b"\xff\xff\xff", b"\xff\0\0")[(x + y) % 2] for y in range(8) for x in range(8))
    picture = doc.stream(squares, b"/Type /XObject /Subtype /Image /Width 8 /Height 8 "
                                  b"/ColorSpace /DeviceRGB /BitsPerComponent 8")
    doc.page(b"q 400 0 0 400 97 221 cm /Im1 Do Q", b"/XObject << /Im1 %d 0 R >>" % picture)
    return doc.write()


def form_pdf():
    doc = Document()
    font = latin_font(doc)
    page = len(doc.objects) + 3     # after the field and the page's drawing
    field = doc.add(b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (name) /V (%s) /DA (/Helv 24 Tf 0 g) "
                    b"/Rect [60 600 400 640] /F 4 /P %d 0 R >>" % (FIELD_VALUE.encode(), page))
    doc.page(b"", entries=b"/Annots [%d 0 R]" % field)
    doc.catalog = (b"/AcroForm << /Fields [%d 0 R] /NeedAppearances true /DA (/Helv 0 Tf 0 g) "
                   b"/DR << /Font << /Helv %d 0 R >> >> >>" % (field, font))
    return doc.write()


def one_page_pdf(password=None, count=None, copies=1):
    doc = Document(password)
    font = latin_font(doc)
    for _ in range(copies):
        doc.page(words(LATIN), b"/Font << /F1 %d 0 R >>" % font)
    return doc.write(count)


def shapes_pdf():
    doc = Document()
    font = b"/Font << /F1 %d 0 R >>" % latin_font(doc)
    doc.page(words("Shape", at=(20, 20)), font, entries=b"/CropBox [2000 2000 2100 2100]")
    for box in ((0, 0, 10 ** 39, 100), (0, 0, 100, 5000), (0, 0, 200, 800), (0, 0, 0, 0), (595, 842, 0, 0)):
        doc.page(words("Shape", at=(20, 20)), font, box)
    return doc.write()


def turned_pdf():
    """The text runs up or down the stored page, so that it is upright once a reader has turned the page."""
    doc = Document()
    font = b"/Font << /F1 %d 0 R >>" % latin_font(doc)
    for degrees, matrix, x, y, step in ((90, b"0 1 -1 0", 100, 60, 24), (270, b"0 -1 1 0", 495, 780, -24)):
        lines = (b"BT /F1 14 Tf %s %d %d Tm (%s) Tj ET" % (matrix, x + at * step, y, line.encode())
                 for at, line in enumerate(TABLE))
        doc.page(b"\n".join(lines), font, entries=b"/Rotate %d" % degrees)
    return doc.write()


def build():
    return {"text.pdf": text_pdf(), "form.pdf": form_pdf(), "password.pdf": one_page_pdf("secret"),
            "no-password.pdf": one_page_pdf(""), "million.pdf": one_page_pdf(count=1_000_000, copies=2),
            "shapes.pdf": shapes_pdf(), "no-pages.pdf": Document().write(), "turned.pdf": turned_pdf()}


if __name__ == "__main__":
    for name, data in build().items():
        (Path(__file__).parent / name).write_bytes(data)
        print(f"{name}: {len(data):,} bytes")
