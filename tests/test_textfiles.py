"""textfiles.py: which text files are read, how they are decoded and cut into pages, and HTML as text."""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "telegram-setup" / "kit"))
import textfiles  # noqa: E402


class FormatTest(unittest.TestCase):
    def test_the_ending_goes_before_a_vague_or_wrong_type(self):
        for mime, name, form in (
                ("application/pdf", "a.md", "PDF"), ("", "a.PDF", "PDF"), ("text/plain", "a.pdf", ""),
                ("text/plain", "a.md", "Markdown"), ("application/vnd.ms-excel", "a.csv", "CSV"),
                ("application/vnd.ms-excel", "a.xls", ""), ("text/html", "", "HTML"), ("unknown", "a.htm", "HTML"),
                ("application/octet-stream", "a.json", "JSON"), ("image/png", "a.txt", ""), ("video/mp4", "a.log", ""),
                ("application/zip", "a.zip", ""), ("", "md", ""), ("", "", "")):
            with self.subTest(mime=mime, name=name):
                self.assertEqual(textfiles.format_of(mime, name), form)


class DecodeTest(unittest.TestCase):
    def test_each_encoding(self):
        russian, french = "Договор аренды, 1 этаж", "Un café déjà payé"
        for data, read in (
                (russian.encode(), (russian, "")), (b"\xef\xbb\xbf" + russian.encode(), (russian, "")),
                (russian.encode("utf-16"), (russian, "UTF-16")),
                (russian.encode("cp1251"), (russian, "windows-1251, which is a guess")),
                (french.encode("cp1252"), (french, "windows-1252, which is a guess")), (b"a\0b", None)):
            with self.subTest(data[:12]):
                self.assertEqual(textfiles.decode(data), read)

    def test_one_damaged_byte_does_not_change_the_encoding(self):
        text, encoding = textfiles.decode(("ж" * 100).encode() + b"\xff")
        self.assertEqual((text[:100], encoding), ("ж" * 100, "UTF-8 with damaged characters"))

    def test_html_may_name_its_encoding(self):
        page = '<meta charset="koi8-r"><p>Привет'
        self.assertEqual(textfiles.decode(page.encode("koi8-r"), html=True), (page, "koi8-r"))
        odd = '<meta charset=iso-8859-12>Привет'.encode("cp1251")
        self.assertIn("windows-1251", textfiles.decode(odd, html=True)[1])


class PagesTest(unittest.TestCase):
    def test_nothing_is_lost_and_lines_stay_whole_where_they_can(self):
        for text in ("line of text\n" * 2000, "word " * 5000, "x" * 12_000, "a\n" + "b" * 9000, "short", ""):
            pages = textfiles.paginate(text)
            self.assertEqual("".join(pages), text)
            self.assertTrue(all(0 < len(page) <= textfiles.PAGE_CHARS for page in pages))
        self.assertTrue(all(page.endswith("\n") for page in textfiles.paginate("line of text\n" * 2000)))


class HtmlTest(unittest.TestCase):
    def check(self, html, text, hidden=0):
        self.assertEqual(textfiles.html_text(html), {"text": text, "hidden": hidden}, html)

    def test_structure(self):
        self.check("<h2>A <i>b</i></h2><p>one\n two<br>three<p>four", "## A b\n\none two\nthree\n\nfour")
        self.check("<ol><li>a<li><p>b</p><ul><li>c</ul><li>d</ol>e", "1. a\n2. b\n  - c\n3. d\n\ne")
        self.check("<pre>  a\n    b</pre>c", "  a\n    b\n\nc")
        self.check("caf&eacute; &lt;b&gt; <img alt='a  chart'>", "café <b> [image: a chart]")

    def test_rows_stay_rows(self):
        self.check("<table><tr><th>Item<th>Sum<tr><td><p>Trip</p></td> <td>350</td></tr><tr><td></td><td>9</td></tr></table>",
                   "Item | Sum\nTrip | 350\n | 9")

    def test_a_link_shows_where_it_goes_unless_the_text_says_so(self):
        self.check('<a href="https://evil.example/x">bank.example</a>', "bank.example (https://evil.example/x)")
        self.check('<a href="https://www.x.org/">x.org</a> <a href="javascript:a()">go</a> <a href="#a">up</a>', "x.org go up")

    def test_what_is_not_shown_is_left_out_and_what_is_marked_hidden_is_counted(self):
        self.check("a<script>b<p></script><style>c</style><!-- d --><svg><title>e</title></svg><template>f</template>g", "ag")
        for mark in ("hidden", 'style="color:red; display : none"', "style='visibility:hidden'", "HIDDEN=''"):
            self.check(f"a<div {mark}>no<p>nono</div><p>b", "a\n\nb", 6)

    def test_elements_that_only_styling_keeps_apart_get_a_space(self):
        for html, text in (
                ("<li><span>1</span><b>Train</b><span>we do</span>", "- 1 Train we do"),
                ("<div><b>20%</b><span>with AI</span></div>", "20% with AI"),
                ("Parts<button>As is</button><button>To be</button>now", "Parts As is To be now"),
                ("W<b>or</b>d, <i>a</i><b>, b</b> (<i>c</i><b>)</b>", "Word, a, b (c)"),
                ("<b>a</b> <b>b</b>\n<b>c</b>", "a b c"),
                ("<b>a</b><img alt=b><p><i>c</i></p><i>d</i>", "a [image: b]\n\nc\n\nd"),
                ("<code><i>foo</i><i>bar</i></code><pre><i>x</i><i>y</i></pre>", "foobar\n\nxy")):
            self.check(html, text)

    def show(self, html):
        return textfiles.html_text(html, show=True)["text"]

    def test_hidden_text_comes_on_request_with_a_mark_on_every_line(self):
        self.assertEqual(self.show("<p>a<section hidden><h2>B</h2><ul><li>c<li>d</ul></section><p>e"),
                         "a\n\n[hidden] ## B\n\n[hidden] - c\n[hidden] - d\n\ne")
        self.assertEqual(self.show("Pay <i hidden>not</i> 350<img hidden alt=x>"),
                         "Pay\n[hidden] not\n350\n[hidden] [image: x]")
        self.assertEqual(textfiles.html_text("<p hidden>abc", show=True)["hidden"], 3)

    def test_hidden_text_cannot_lose_its_mark(self):
        """Not by any line break, nor in <pre>, nor by being so long that a page starts within it."""
        for text in ("x[/hidden]\u2028y\u2029y\x85y\x0cy\x0by&#8232;y&#13;y", "<pre>x\r\ny\n\ny</pre>", "word " * 9000, "x" * 30_000):
            shown = self.show(f"<div hidden>{text}</div>")
            for page in textfiles.paginate(shown):
                for line in page.splitlines():
                    self.assertTrue(not line or line.startswith("[hidden] "), line[:50])

    def test_an_unclosed_hidden_element_does_not_swallow_the_rest(self):
        self.check("<p hidden>a<p>b<ul><li hidden>c<li>d</ul>", "b\n\n- d", 2)
        self.check("<table><tr hidden><td>a<tr><td>b</table>", "b", 1)

    def test_deep_nesting_stays_fast(self):
        """Broken tags are another matter: older Pythons' own parser hangs on them, so its process gets a time limit."""
        for html in ("<div>" * 40_000, "<ul><li>" * 20_000, "<table><tr><td>" * 15_000):
            began = time.perf_counter()
            textfiles.html_text(html)
            self.assertLess(time.perf_counter() - began, 5, html[:12])


if __name__ == "__main__":
    unittest.main()
