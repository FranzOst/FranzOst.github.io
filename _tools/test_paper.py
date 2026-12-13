"""Regression tests for the final export step and the published PDF check."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

import check_site
from finish_paper import finish, label_panels


EXPORT = r"""<!DOCTYPE html>
<html><head><title>Paper</title></head><body>
<main class="paper">
<a href="#x1-101r1">1</a> and <a href="#x1-102r2">2</a>
<a id="x1-101r1"></a><div class="mathjax-env mathjax-equation">x\tag{1}</div>
<p>Next equation</p>
<div class="mathjax-env mathjax-equation">y\tag{2}</div>
<a id="x1-102r2"></a>
<section class="thebibliography"><dl><dd><strong>and</strong> __ , “Title”</dd></dl></section>
</main></body></html>"""


class PaperTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.enterContext(patch.object(check_site, "ROOT", root))
        (root / "_tools").mkdir()
        (root / "_tools/papers.toml").write_text('[demo]\npdf = "demo.pdf"\n', encoding="utf-8")
        self.page = root / "papers/demo/index.html"
        self.page.parent.mkdir(parents=True)
        self.pdf = root / "papers/demo.pdf"
        self.pdf.write_bytes(b"first version")
        self.page.write_text(EXPORT, encoding="utf-8")

    def fresh_export(self):
        digest = hashlib.sha256(self.pdf.read_bytes()).hexdigest()
        return EXPORT.replace('<main ', f'<main data-pdf-sha256="{digest}" ')

    def test_finish_targets_the_display_and_preserves_math(self):
        result = finish(self.fresh_export(), self.pdf)
        self.assertEqual(finish(result, self.pdf), result)
        soup = BeautifulSoup(result, "lxml")
        for link in soup.select("a[href]"):
            targets = soup.find_all(id=link["href"][1:])
            self.assertEqual(len(targets), 1)
            self.assertIn("mathjax-equation", targets[0]["class"])
            self.assertIn(r"\tag{" + link.text + "}", targets[0].text)
        self.assertIn("and ———,", soup.dd.text)
        self.assertEqual(soup.main["data-pdf-sha256"], hashlib.sha256(self.pdf.read_bytes()).hexdigest())

    def test_fill_only_confirmed_equation_gaps(self):
        displays = [
            r"\begin{equation}x\end{equation}",
            r"\begin{align}a \\b\nonumber\\c\tag{P}\\d\notag\\e\tag{3}\\f\\g\tag{5}\end{align}",
            r"\begin{align*}x\\y\end{align*}",
            r"\begin{gather}h\\i\begin{cases}x\\y\end{cases}\end{gather}",
            r"\begin{multline}j\\k\end{multline}",
            r"\begin{equation}l\tag{9}\end{equation}",
            r"\begin{equation}m\end{equation}",
        ]
        block = "".join(f'<div class="mathjax-env">{tex}</div>' for tex in displays)
        result = finish(self.fresh_export().replace("</main>", block + "</main>"), self.pdf)
        self.assertEqual(finish(result, self.pdf), result)
        math = BeautifulSoup(result, "lxml").select(".mathjax-env")
        self.assertEqual([node.text for node in math[-len(displays):]], [
            r"\begin{equation}x\tag{1}\end{equation}",
            r"\begin{align}a\tag{2} \\b\nonumber\\c\tag{P}\\d\notag\\e\tag{3}\\f\tag{4}\\g\tag{5}\end{align}",
            displays[2],
            r"\begin{gather}h\tag{6}\\i\begin{cases}x\\y\end{cases}\tag{7}\end{gather}",
            r"\begin{multline}j\\k\tag{8}\end{multline}",
            displays[5],
            displays[6],
        ])

    def test_ambiguous_gap_fails_instead_of_guessing(self):
        block = r'<div class="mathjax-env">\begin{align}a\\b\tag{3}\end{align}</div>'
        with self.assertRaisesRegex(ValueError, "Cannot infer equation numbers"):
            finish(self.fresh_export().replace("</main>", block + "</main>"), self.pdf)

    def test_adjacent_formulas_keep_their_space_outside_the_spans(self):
        block = r'<span class="mathjax-inline">\(x^2\) \(m\)</span>'
        result = finish(self.fresh_export().replace("</main>", block + "</main>"), self.pdf)
        first, second = BeautifulSoup(result, "lxml").select(".mathjax-inline")
        self.assertEqual((first.text, first.next_sibling, second.text), (r"\(x^2\)", " ", r"\(m\)"))
        self.assertEqual(finish(result, self.pdf), result)

    def test_panel_references_follow_labels_when_stacked(self):
        soup = BeautifulSoup("""
            <p>See the left panel of Figure <a href="#fig">2</a> (Figure <a href="#fig">2</a> right).</p>
            <figure class="figure"><a id="fig"></a><div class="subfigures">
              <figure class="subfigure"><img src="x.svg" alt="Figure"/></figure>
              <figure class="subfigure"><img src="y.svg" alt="Figure"/></figure>
            </div><figcaption class="caption">X (left) and Y (right)</figcaption></figure>
            """, "lxml")
        panels = {"x.svg": {"caption": "X", "alt": "X rises."},
                  "y.svg": {"caption": "Y", "alt": "Y falls."}}
        label_panels(soup, panels)
        label_panels(soup, panels)
        self.assertEqual([img["alt"] for img in soup.select("img")], ["X rises.", "Y falls."])
        self.assertEqual([c.text for c in soup.select("figcaption")], ["(a) X", "(b) Y", "X (a) and Y (b)"])
        self.assertEqual(soup.p.text, "See panel (a) of Figure 2 (Figure 2(b)).")

    def test_finish_rejects_an_unstamped_page(self):
        self.assertTrue(check_site.check_drift()[0])
        with self.assertRaisesRegex(ValueError, "Export the HTML again"):
            finish(EXPORT, self.pdf)

    def test_drift_requires_a_fresh_export(self):
        stamped = finish(self.fresh_export(), self.pdf)
        self.page.write_text(stamped, encoding="utf-8")
        self.assertEqual(check_site.check_drift(), ([], []))
        self.pdf.write_bytes(b"replacement")
        (self.page.parent / "figure.svg").write_text("<svg/>\n", encoding="utf-8")
        self.assertTrue(check_site.check_drift()[0])
        with self.assertRaisesRegex(ValueError, "Export the HTML again"):
            finish(stamped, self.pdf)
        self.page.write_text(finish(self.fresh_export(), self.pdf), encoding="utf-8")
        self.assertEqual(check_site.check_drift(), ([], []))
