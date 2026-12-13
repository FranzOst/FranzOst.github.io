#!/usr/bin/env python3
"""Run after exporting a paper with build_paper.py and updating its published PDF.

    python _tools/finish_paper.py atom

The external builder records the PDF hash at export. Verify it before making
any changes so an old or incomplete export cannot be paired with a new PDF.
Restore gaps in equation numbering and label paired plots using panels.toml.
"""

import argparse
import hashlib
import re
import tomllib
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag

import build_site_index

ROOT = Path(__file__).resolve().parent.parent


def equation_rows(tex: str):
    """Yield outer rows of numbered environments with their starting offsets."""
    display = re.fullmatch(r"\\begin\s*{(equation|multline|align|gather)}(.*)\\end\s*{\1}", tex, re.S)
    if not display:
        return  # Starred environments are unnumbered.
    start, end = display.span(2)
    if display[1] in ("align", "gather"):
        # A line break inside cases, an array or an aligned block stays in its row.
        depth = 0
        for token in re.finditer(r"\\begin\s*{|\\end\s*{|\\\\", display[2]):
            if token[0].startswith(r"\begin"):
                depth += 1
            elif token[0].startswith(r"\end"):
                depth -= 1
            elif depth == 0:
                stop = display.start(2) + token.start()
                yield tex[start:stop], start
                start = stop + 2
    yield tex[start:end], start


def fill_equation_numbers(main: Tag) -> None:
    """Fill gaps only when the next PDF tag confirms the count of intervening rows."""
    last = 0
    pending = []
    insertions = []
    for display in main.select(".mathjax-env"):
        for row, start in equation_rows(display.get_text()):
            if not row.strip() or re.search(r"\\(?:nonumber|notag)\b", row):
                continue
            tag = re.search(r"\\tag\*?\s*{([^{}]+)}", row)
            if not tag:
                pending.append((display, start + len(row.rstrip())))
                continue
            if not tag[1].isdigit():
                continue  # Named constraints do not advance the PDF equation counter.
            number = int(tag[1])
            if pending and number != last + len(pending) + 1:
                raise ValueError(f"Cannot infer equation numbers between ({last}) and ({number}).")
            for value, (node, position) in enumerate(pending, last + 1):
                insertions.append((node, position, value))
            last = number
            pending.clear()

    # A display can have multiple gaps. Keep all original offsets valid until
    # the scan is complete, and leave any unconfirmed trailing rows alone.
    for node, position, value in reversed(insertions):
        tex = node.get_text()
        node.string = tex[:position] + rf"\tag{{{value}}}" + tex[position:]


def split_inline_math(soup: BeautifulSoup) -> None:
    """Keep the space between consecutive formulas outside their scroll containers."""
    for span in soup.select(".mathjax-inline"):
        parts = re.split(r"(?<=\\\))\s+(?=\\\()", span.get_text())
        if len(parts) == 1:
            continue
        span.string = parts[0]
        for part in parts[1:]:
            following = soup.new_tag("span", attrs={"class": "mathjax-inline"})
            following.string = part
            span.insert_after(" ", following)
            span = following


def label_panels(soup: BeautifulSoup, panels: dict) -> None:
    """Keep panel references meaningful when two charts stack on narrow screens."""
    targets = set()
    for pair in soup.select("figure.figure > .subfigures"):
        images = pair.select("figure.subfigure > img")
        if len(images) != 2 or not all(img["src"] in panels for img in images):
            continue
        for letter, img in zip("ab", images):
            info = panels[img["src"]]
            img["alt"] = info["alt"]
            caption = img.parent.figcaption
            if caption is None:
                caption = soup.new_tag("figcaption")
                img.parent.append(caption)
            caption.string = f"({letter}) {info['caption']}"
        figure = pair.parent
        targets.update("#" + a["id"] for a in figure.select("[id]"))
        for text in figure.select("figcaption.caption"):
            for part in text.find_all(string=re.compile(r"\((left|right)\)")):
                part.replace_with(part.replace("(left)", "(a)").replace("(right)", "(b)"))

    letters = {"left": "(a)", "right": "(b)"}
    for link in soup.select("a[href]"):
        if link["href"] not in targets:
            continue
        before, after = link.previous_sibling, link.next_sibling
        if isinstance(before, NavigableString):
            before.replace_with(re.sub(r"the\s+(left|right) panel of Figure\s+$",
                                       lambda m: f"panel {letters[m[1]]} of Figure ", before))
        if isinstance(after, NavigableString):
            after.replace_with(re.sub(r"^ (left|right)(?=\))", lambda m: letters[m[1]], after))


def finish(html: str, pdf: Path) -> str:
    # Keep the header, JSON-LD and MathJax setup exactly as exported.
    start = html.index("<main ")
    end = html.index("</main>", start) + len("</main>")
    soup = BeautifulSoup(html[start:end], "lxml")
    main = soup.main
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    if main.get("data-pdf-sha256") != digest:
        raise ValueError(
            f"Missing or outdated hash for {pdf.name}. Export the HTML again with build_paper.py first."
        )

    fill_equation_numbers(main)
    split_inline_math(soup)
    panels = tomllib.loads((ROOT / "_tools/panels.toml").read_text(encoding="utf-8"))
    if pdf.name in panels:
        label_panels(soup, panels[pdf.name])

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
