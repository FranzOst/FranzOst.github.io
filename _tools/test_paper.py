"""Regression tests for the final export step and the published PDF check."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

import check_site
from finish_paper import finish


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
