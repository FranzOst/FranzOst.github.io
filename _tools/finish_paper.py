#!/usr/bin/env python3
"""Run after exporting a paper with build_paper.py and updating its published PDF.

    python _tools/finish_paper.py atom

The export replaces the whole page. Only a fresh export may record a different
PDF hash. Rerunning this command on a stale page reports an error.
"""

import argparse
import hashlib
import re
import tomllib
from pathlib import Path

from bs4 import BeautifulSoup

import build_site_index

ROOT = Path(__file__).resolve().parent.parent


def finish(html: str, pdf: Path) -> str:
    # Keep the header, JSON-LD and MathJax setup exactly as exported.
    start = html.index("<main ")
    end = html.index("</main>", start) + len("</main>")
    main = BeautifulSoup(html[start:end], "lxml").main
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    if main.has_attr("data-pdf-sha256") and main["data-pdf-sha256"] != digest:
        raise ValueError(f"{pdf.name} changed. Export the HTML again with build_paper.py first.")
    main["data-pdf-sha256"] = digest

    # TeX4ht can put the empty reference anchor on either side of the display.
    for equation in main.select(".mathjax-equation:not([id])"):
        for anchor in (equation.find_previous_sibling(True), equation.find_next_sibling(True)):
            if (anchor and anchor.name == "a" and not anchor.has_attr("href") and not anchor.contents
                    and re.fullmatch(r"x\d+-\d+r\d+", anchor.get("id", ""))):
                equation["id"] = anchor["id"]
                if anchor.previous_sibling == "\n" and anchor.next_sibling == "\n":
                    anchor.previous_sibling.extract()
                anchor.decompose()
                break

    # A repeated author can share a text node with the following punctuation.
    marker = re.compile(r"^(\s*)_{2,}\s*(?=[,.;])")
    for entry in main.select(".thebibliography dd"):
        for text in entry.find_all(string=marker):
            text.replace_with(marker.sub(r"\1———", text))

    return html[:start] + str(main) + html[end:]


def main() -> None:
    papers = tomllib.loads((ROOT / "_tools/papers.toml").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug", choices=list(papers))
    slug = parser.parse_args().slug
    page = ROOT / "papers" / slug / "index.html"
    pdf = ROOT / "papers" / papers[slug]["pdf"]
    html = page.read_text(encoding="utf-8")
    try:
        result = finish(html, pdf)
    except ValueError as error:
        parser.error(str(error))
    if html != result:
        page.write_text(result, encoding="utf-8", newline="\n")
    build_site_index.main()


if __name__ == "__main__":
    main()
