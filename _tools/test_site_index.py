"""Regression tests for the links in the paper list and generated indexes."""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

import build_site_index as index
import check_site


class SiteIndexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.object(index, "ROOT", self.root))
        self.enterContext(patch.object(check_site, "ROOT", self.root))
        self.enterContext(patch.object(index, "last_modified", return_value="2026-01-01"))
        (self.root / "papers/atom").mkdir(parents=True)
        (self.root / "papers/atom/index.html").write_text('<h1 id="paper">Atom</h1>', encoding="utf-8")
        (self.root / "papers/atom.pdf").touch()

    def generate(self, title_href, links=""):
        page = f"""
            <meta name="description" content="Papers">
            <h1 class="author_name">Author</h1>
            <article class="paper">
              <h3><a href="{title_href}">Atom</a></h3>
              {links}
            </article>
        """
        (self.root / "index.html").write_text(page, encoding="utf-8")
        soup = BeautifulSoup(page, "lxml")
        papers = index.read_papers(soup)
        index.write_llms(soup, papers)
        index.write_sitemap(soup, papers)
        sitemap = ET.parse(self.root / "sitemap.xml")
        urls = [loc.text for loc in sitemap.findall(".//{*}loc")]
        return (self.root / "llms.txt").read_text(encoding="utf-8"), urls

    def test_title_alone_supplies_pdf(self):
        llms, urls = self.generate("/papers/atom.pdf")
        self.assertIn(f"[Atom]({index.SITE}/papers/atom.pdf)", llms)
        self.assertIn(f"{index.SITE}/papers/atom.pdf", urls)

    def test_slides_are_secondary_even_when_listed_first(self):
        for path, label, css in (("atom_slides.pdf", "Talk", ""), ("talk.pdf", "Talk", "slides"),
                                 ("talk.pdf", "Slides", "")):
            with self.subTest(path=path, label=label, css=css):
                (self.root / "papers" / path).touch()
                llms, urls = self.generate("https://example.org/article", f"""
                    <p class="links">
                      <a href="papers/{path}" class="{css}">{label}</a>
                      <a href="papers/atom.pdf">PDF</a>
                    </p>""")
                self.assertIn(f"[Atom]({index.SITE}/papers/atom.pdf)", llms)
                self.assertIn(f"[{label}]({index.SITE}/papers/{path})", llms)
                self.assertEqual(urls, [f"{index.SITE}/", f"{index.SITE}/papers/atom.pdf"])

    def test_slides_alone_do_not_replace_publisher_link(self):
        llms, urls = self.generate("https://example.org/article", """
            <p class="links"><a href="papers/atom_slides.pdf">Slides</a></p>""")
        self.assertIn("[Atom](https://example.org/article)", llms)
        self.assertEqual(urls, [f"{index.SITE}/"])

    def test_root_relative_html_keeps_title_pdf_as_alternative(self):
        llms, urls = self.generate("papers/atom.pdf", """
            <p class="links"><a href="/papers/atom/">HTML</a></p>""")
        self.assertIn(f"[Atom]({index.SITE}/papers/atom/)", llms)
        self.assertIn(f"[PDF]({index.SITE}/papers/atom.pdf)", llms)
        self.assertIn(f"{index.SITE}/papers/atom/", urls)
        self.assertEqual(check_site.check_internal(), ([], []))

    def test_check_from_nested_page(self):
        source = self.root / "papers/atom/index.html"
        for href in ("/papers/atom/#paper", "./#paper", "#paper", f"{index.SITE}/papers/atom/#paper"):
            self.assertEqual(check_site.local_target(source, href), (source, "paper"))
        self.assertEqual(check_site.local_target(source, "/papers/atom.pdf"), (self.root / "papers/atom.pdf", ""))
        self.assertIsNone(check_site.local_target(source, "//example.org/papers/atom.pdf"))
