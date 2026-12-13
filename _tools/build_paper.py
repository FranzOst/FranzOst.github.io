#!/usr/bin/env python3
"""Build the HTML version of a paper from its LyX or LaTeX source.

    python _tools/build_paper.py SLUG [SOURCE]

SLUG is a section of _tools/papers.toml. SOURCE is the .lyx or .tex master
file; it is remembered in _tools/sources.local.toml (not committed), so later
runs need only the slug. The result is written to papers/SLUG/.

Pipeline
  1. LyX source: export LaTeX with LyX (the source folder is only read).
  2. Compile once with latexmk. This gives the bibliography and the .aux file
     with the numbers the PDF shows for every label.
  3. Convert with make4ht in MathJax mode, so formulas stay LaTeX source.
  4. Clean up the HTML: semantic tags instead of font spans, equation tags and
     cross-reference numbers taken from the PDF build, figures as SVG, page
     metadata for search engines and agents.

Needs TeX Live (latexmk, make4ht, pdftocairo), LyX for .lyx sources, and the
Python packages beautifulsoup4 and lxml.
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "_tools"
SITE = "https://franzostrizek.com"
SITE_AUTHOR = "Franz Ostrizek"
MATHJAX = "https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-chtml-full.js"

FONT_CLASS = re.compile(r"-\d+(x-x-\d+)?$")

# Package commands that MathJax does not know. A definition is added to the
# page when a formula uses the command and the preamble does not define it.
# MathJax prints an unknown command in red, so a missing one is easy to spot.
FALLBACK_MACROS = {
    r"\qedhere": r"\newcommand{\qedhere}{\qquad\square}",
    r"\nicefrac": r"\newcommand{\nicefrac}[2]{#1/#2}",
    r"\unitfrac": r"\newcommand{\unitfrac}[2]{#1/#2}",
    r"\bm": r"\newcommand{\bm}[1]{\boldsymbol{#1}}",
    r"\mathbbm": r"\newcommand{\mathbbm}[1]{\mathbb{#1}}",
    r"\mathds": r"\newcommand{\mathds}[1]{\mathbb{#1}}",
    r"\mathscr": r"\newcommand{\mathscr}[1]{\mathcal{#1}}",
}
MATH_SELECTOR = ".mathjax-inline, .mathjax-block, .mathjax-env"


# --------------------------------------------------------------------------
# Configuration and tools
# --------------------------------------------------------------------------

def load_config(slug: str) -> dict:
    papers = tomllib.loads((TOOLS / "papers.toml").read_text(encoding="utf-8"))
    if slug not in papers:
        sys.exit(f"No [{slug}] section in _tools/papers.toml.")
    return papers[slug]


def resolve_source(slug: str, given: str | None) -> Path:
    store = TOOLS / "sources.local.toml"
    sources = tomllib.loads(store.read_text(encoding="utf-8")) if store.exists() else {}
    if given:
        sources[slug] = str(Path(given).resolve())
        lines = ["# Where each paper's master file lives on this machine. Not committed."]
        lines += [f"{key} = '{value}'" for key, value in sorted(sources.items())]
        store.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if slug not in sources:
        sys.exit(f"No source known for '{slug}'. Pass the .lyx or .tex file as second argument.")
    source = Path(sources[slug])
    if not source.exists():
        sys.exit(f"Source not found: {source}")
    return source


def find_lyx() -> str:
    candidates = [os.environ.get("LYX_EXE"), shutil.which("lyx")]
    candidates += sorted(glob.glob(r"C:\Program Files\LyX *\bin\LyX.exe"), reverse=True)
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    sys.exit("LyX not found. Set LYX_EXE to the LyX executable.")


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        sys.exit(f"{tool} not found on PATH (it is part of TeX Live).")
    return path


def run(cmd: list[str], cwd: Path, env: dict, log: Path) -> None:
    with log.open("w", encoding="utf-8", errors="replace") as handle:
        result = subprocess.run(cmd, cwd=cwd, env=env, stdout=handle, stderr=subprocess.STDOUT)
    if result.returncode != 0:
        tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-25:])
        sys.exit(f"Command failed: {' '.join(cmd)}\n--- last lines of {log} ---\n{tail}")


def detect_engine(source: Path, cfg: dict) -> str:
    if "engine" in cfg:
        return cfg["engine"]
    text = source.read_text(encoding="utf-8", errors="replace")
    if source.suffix == ".lyx":
        return "lualatex" if re.search(r"^\\use_non_tex_fonts true", text, re.M) else "pdflatex"
    unicode_engine = re.search(r"fontspec|unicode-math|-otf\b|polyglossia|luacode", text)
    return "lualatex" if unicode_engine else "pdflatex"


# --------------------------------------------------------------------------
# LaTeX helpers
# --------------------------------------------------------------------------

def balanced(text: str, start: int) -> tuple[str, int]:
    """Content of the brace group opening at text[start], and the index after it."""
    assert text[start] == "{"
    depth, i = 0, start
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1:i], i + 1
        i += 1
    raise ValueError("unbalanced braces")


def read_labels(aux: str) -> dict[str, str]:
    """Label -> number as printed in the PDF."""
    labels = {}
    for match in re.finditer(r"\\newlabel\{([^{}]*)\}\{(?=\{)", aux):
        key = match.group(1)
        if key.endswith("@cref"):
            continue
        number, _ = balanced(aux, match.end())
        number = re.sub(r"\\(?:textup|mathrm|text|protect|relax|normalfont)\b\s*", "", number)
        labels[key] = number.replace("{", "").replace("}", "").strip()
    return labels


def extract_macros(preamble: str, math_text: str) -> list[str]:
    """Preamble macros that the document's formulas use, as MathJax definitions."""
    preamble = re.sub(r"(?<!\\)%.*", "", preamble)
    definitions, seen = [], set()
    pattern = re.compile(r"\\(newcommand|renewcommand|providecommand|DeclareMathOperator)(\*?)\s*")
    for match in pattern.finditer(preamble):
        kind, star, i = match.group(1), match.group(2), match.end()
        try:
            if preamble[i] == "{":
                name, i = balanced(preamble, i)
            else:
                name_match = re.compile(r"\\[A-Za-z@]+").match(preamble, i)
                if not name_match:
                    continue
                name, i = name_match.group(0), name_match.end()
            name = name.strip()
            options = ""
            while True:
                option = re.compile(r"\s*\[[^\]]*\]").match(preamble, i)
                if not option:
                    break
                options += option.group(0).strip()
                i = option.end()
            while preamble[i].isspace():
                i += 1
            if preamble[i] != "{":
                continue
            body, i = balanced(preamble, i)
        except (IndexError, ValueError):
            continue
        if "@" in name or name in seen:
            continue
        if not re.search(re.escape(name) + r"(?![A-Za-z])", math_text):
            continue
        seen.add(name)
        if kind == "DeclareMathOperator":
            definitions.append(f"\\DeclareMathOperator{star}{{{name}}}{{{body}}}")
        else:
            definitions.append(f"\\newcommand{{{name}}}{options}{{{body}}}")
    for name, definition in FALLBACK_MACROS.items():
        if name not in seen and re.search(re.escape(name) + r"(?![A-Za-z])", math_text):
            definitions.append(definition)
    return definitions


ROW_TOKENS = re.compile(
    r"\\begin\s*\{[^}]*\}|\\end\s*\{[^}]*\}|\\\\|\\label\s*\{([^}]*)\}|\\tag\*?\s*\{"
)


def tag_equations(tex: str, labels: dict[str, str]) -> str:
    """Replace each \\label by an explicit \\tag with the number from the PDF.

    MathJax then shows exactly the PDF's equation numbers, and the number is
    part of the formula source that agents read.
    """
    depth = 0
    rows, row = [], {"tag": False, "labels": []}
    for match in ROW_TOKENS.finditer(tex):
        token = match.group(0)
        if token.startswith("\\begin"):
            depth += 1
        elif token.startswith("\\end"):
            depth -= 1
        elif token == "\\\\":
            if depth <= 1:
                rows.append(row)
                row = {"tag": False, "labels": []}
        elif token.startswith("\\tag"):
            row["tag"] = True
        else:
            row["labels"].append(match)
    rows.append(row)

    edits = []
    for row in rows:
        for index, match in enumerate(row["labels"]):
            number = labels.get(match.group(1).strip())
            insert = f"\\tag{{{number}}}" if number and not row["tag"] and index == 0 else ""
            edits.append((match.start(), match.end(), insert))
    for start, end, insert in sorted(edits, reverse=True):
        tex = tex[:start] + insert + tex[end:]
    return tex


# --------------------------------------------------------------------------
# HTML clean-up
# --------------------------------------------------------------------------

def squeeze(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def font_styles(css: str) -> dict[str, tuple[bool, bool, bool, bool]]:
    styles = {}
    for match in re.finditer(r"^\.([\w-]+)\s*\{([^}]*)\}", css, re.M):
        name, body = match.groups()
        if FONT_CLASS.search(name):
            styles[name] = (
                "italic" in body or "oblique" in body,
                "bold" in body,
                "monospace" in body,
                "small-caps" in body,
            )
    return styles


def replace_font_spans(soup: BeautifulSoup, styles: dict) -> None:
    for span in soup.find_all("span"):
        classes = span.get("class") or []
        if len(classes) != 1 or not FONT_CLASS.search(classes[0]):
            continue
        italic, bold, mono, smallcaps = styles.get(classes[0], (False,) * 4)
        tags = [name for name, on in (("em", italic), ("strong", bold), ("code", mono)) if on]
        if not span.get_text(strip=True) and not span.find(True):
            span.unwrap()
            continue
        if smallcaps and not tags:
            span.attrs = {"class": "smallcaps"}
            continue
        if not tags:
            span.unwrap()
            continue
        span.attrs = {}
        span.name = tags[0]
        for extra in tags[1:]:
            inner = soup.new_tag(extra)
            for child in list(span.contents):
                inner.append(child.extract())
            span.append(inner)


def fix_theorems(soup: BeautifulSoup) -> None:
    """Italic theorem bodies become a CSS class instead of dozens of <em> runs."""
    for box in soup.select("div.newtheorem"):
        head = box.find("span", class_="head")
        total = italic = 0
        for node in box.find_all(string=True):
            if isinstance(node, Comment) or not node.strip():
                continue
            parents = list(node.parents)
            if head in parents or any(
                isinstance(p, Tag) and p.get("class") and p["class"][0].startswith("mathjax")
                for p in parents
            ):
                continue
            total += len(node.strip())
            if any(isinstance(p, Tag) and p.name == "em" for p in parents):
                italic += len(node.strip())
        if total and italic / total > 0.6:
            box["class"] = ["newtheorem", "thm-italic"]
            for em in box.find_all("em"):
                if head not in em.parents:
                    em.unwrap()


def fix_headings(soup: BeautifulSoup) -> None:
    levels = {
        "abstracttitle": "h2", "sectionHead": "h2", "likesectionHead": "h2",
        "subsectionHead": "h3", "likesubsectionHead": "h3",
        "subsubsectionHead": "h4", "likesubsubsectionHead": "h4",
    }
    for heading in soup.find_all(re.compile(r"^h[2-6]$")):
        for cls in heading.get("class") or []:
            if cls in levels:
                heading.name = levels[cls]
        for strong in heading.find_all("strong"):
            strong.unwrap()
    for span in soup.select("span.paragraphHead, span.likeparagraphHead"):
        for strong in span.find_all("strong"):
            strong.unwrap()
        span.name = "strong"


def fix_references(soup: BeautifulSoup, labels: dict[str, str]) -> tuple[int, list]:
    """Set every cross-reference to the number in the PDF build."""
    checked, corrected = 0, []
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        match = re.match(r"\s*tex4ht:ref:\s*(.*?)\s*$", comment)
        if not match:
            continue
        key, link = match.group(1), comment.parent
        comment.extract()
        if not isinstance(link, Tag) or link.name != "a" or key not in labels:
            continue
        checked += 1
        shown = squeeze(link.get_text())
        if shown != labels[key]:
            corrected.append((key, shown, labels[key]))
            link.string = labels[key]
    return checked, corrected


def fix_math(soup: BeautifulSoup, labels: dict[str, str]) -> None:
    for node in soup.select(".mathjax-env"):
        if node.string is not None:
            node.string = tag_equations(str(node.string), labels)
    for node in soup.select(MATH_SELECTOR):
        if node.string is None:
            continue
        text = str(node.string)
        # References inside formulas, and line-breaking hints that mean nothing here.
        text = re.sub(r"\\eqref\s*\{([^}]*)\}",
                      lambda m: "(" + labels.get(m.group(1).strip(), "??") + ")", text)
        text = re.sub(r"\\ref\s*\{([^}]*)\}",
                      lambda m: labels.get(m.group(1).strip(), "??"), text)
        text = re.sub(r"\\allowbreak(?![A-Za-z])\s*", "", text)
        node.string = squeeze(text)
        if text[-1:].isspace():  # the space between a formula and the next word
            node.insert_after(NavigableString(" "))


def fix_subfigures(soup: BeautifulSoup) -> None:
    for figure in soup.find_all("figure"):
        images = figure.find_all("img")
        if len(images) < 2:
            continue
        holder = images[0].parent
        if any(image.parent is not holder for image in images):
            continue
        groups, current = [], []
        for node in list(holder.contents):
            current.append(node)
            if isinstance(node, Tag) and node.name == "img":
                groups.append(current)
                current = []
        wrapper = soup.new_tag("div", attrs={"class": "subfigures"})
        for group in groups:
            sub = soup.new_tag("figure", attrs={"class": "subfigure"})
            caption = soup.new_tag("figcaption")
            image = None
            for node in group:
                node.extract()
                if isinstance(node, Tag) and node.name == "img":
                    image = node
                elif isinstance(node, Tag) and node.name == "a" and node.get("id") and not node.get_text(strip=True):
                    sub.append(node)
                else:
                    caption.append(node)
            sub.append(image)
            if caption.get_text(strip=True):
                sub.append(caption)
            wrapper.append(sub)
        holder.insert_before(wrapper)


def fix_figures(soup: BeautifulSoup, search: list[Path], html_dir: Path, out: Path, env: dict) -> int:
    pdftocairo = need("pdftocairo")
    count = 0
    for image in soup.find_all("img"):
        src = image.get("src", "")
        # tex4ht names its own conversion of figure.pdf either figure-.png or
        # figure.svg; in both cases convert the original PDF ourselves.
        stem = re.sub(r"(-\.png|\.svg|\.png)$", "", src)
        pdf = next((d / (stem + ".pdf") for d in search if (d / (stem + ".pdf")).exists()), None)
        if pdf is not None:
            name = Path(stem).name + ".svg"
            run([pdftocairo, "-svg", str(pdf), str(out / name)], out, env, html_dir / "pdftocairo.log")
        else:
            original = next((d / src for d in search if (d / src).exists()), None)
            if original is None:
                print(f"  warning: image not found: {src}")
                continue
            name = Path(src).name
            shutil.copyfile(original, out / name)
        image["src"] = name
        image.attrs.pop("width", None)
        image.attrs.pop("height", None)
        figure = image.find_parent("figure")
        caption = figure.find("figcaption") if figure else None
        image["alt"] = squeeze(caption.get_text()) if caption else "Figure"
        image["loading"] = "lazy"
        count += 1
    return count


def tidy(soup: BeautifulSoup) -> None:
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    for proof in soup.select("div.proof"):
        for node in proof.find_all(string=re.compile(r"□\s*$")):
            qed = soup.new_tag("span", attrs={"class": "qed"})
            qed.string = "□"
            node.replace_with(NavigableString(node.rstrip().rstrip("□").rstrip()), qed)
    for paragraph in soup.find_all("p"):
        classes = [c for c in paragraph.get("class") or [] if c not in ("indent", "noindent")]
        if classes:
            paragraph["class"] = classes
        else:
            paragraph.attrs.pop("class", None)
        if paragraph.get_text(strip=True) or paragraph.find(lambda t: t.name != "a"):
            continue
        # Only link targets are left. Put them in front of what they label
        # (the equation before the paragraph, or the enclosing figure).
        anchors = [a.extract() for a in paragraph.find_all("a")]
        if paragraph.get("id"):
            anchors.append(soup.new_tag("a", id=paragraph["id"]))
        figure = paragraph.find_parent("figure")
        previous = paragraph.find_previous_sibling(True)
        for anchor in anchors:
            if figure is not None:
                figure.insert(0, anchor)
            elif previous is not None:
                previous.insert_before(anchor)
            else:
                paragraph.insert_before(anchor)
        paragraph.decompose()
    for span in soup.find_all("span"):
        if not span.attrs and not span.contents:
            span.decompose()
    # The bibliography style prints a rule for a repeated author; tex4ht makes it "_".
    for entry in soup.select(".thebibliography dd"):
        for node in entry.find_all(string=re.compile(r"^\s*_+\s*$")):
            node.replace_with(NavigableString(re.sub(r"_+", "———", node)))


# --------------------------------------------------------------------------
# Page assembly
# --------------------------------------------------------------------------

def bibtex_entry(title: str, authors: list[str], date: dt.date, url: str) -> str:
    def invert(name: str) -> str:
        first, _, last = name.rpartition(" ")
        return f"{last}, {first}" if first else last

    stop = {"a", "an", "the", "on", "of", "and", "in", "for", "with", "to"}
    words = [w for w in re.findall(r"[A-Za-z]+", title.lower()) if w not in stop]
    key = authors[0].split()[-1].lower() + str(date.year) + (words[0] if words else "")
    return (
        f"@unpublished{{{key},\n"
        f"  author = {{{' and '.join(invert(a) for a in authors)}}},\n"
        f"  title  = {{{title}}},\n"
        f"  year   = {{{date.year}}},\n"
        f"  note   = {{Working paper, {date:%B %Y}}},\n"
        f"  url    = {{{url}}}\n"
        f"}}"
    )


def assemble(soup: BeautifulSoup, slug: str, cfg: dict, macros: list[str]) -> str:
    body = soup.body
    esc = html.escape

    title_tag = body.find("h1")
    title = cfg.get("title") or squeeze(title_tag.get_text())
    authors = cfg.get("authors") or [SITE_AUTHOR]

    date = None
    date_tag = body.select_one("div.maketitle div.date")
    if "date" in cfg:
        date = dt.date.fromisoformat(str(cfg["date"]))
    elif date_tag:
        try:
            date = dt.datetime.strptime(squeeze(date_tag.get_text()), "%B %d, %Y").date()
        except ValueError:
            pass
    date = date or dt.date.today()

    thanks_html = ""
    for note in body.select("div.footnotes > p"):
        if note.find("a", id=re.compile(r"^tk-\d+")):
            thanks_html += str(note.extract()) + "\n"
    footnotes = body.select_one("div.footnotes")
    if footnotes and footnotes.get_text(strip=True):
        footnotes.name = "section"
        heading = soup.new_tag("h2")
        heading.string = "Footnotes"
        footnotes.insert(0, heading)
    elif footnotes:
        footnotes.decompose()
    if body.select_one("div.maketitle"):
        body.select_one("div.maketitle").decompose()

    abstract = body.select_one("section.abstract")
    abstract_text = ""
    if abstract:
        copy = BeautifulSoup(str(abstract), "lxml")
        for heading in copy.find_all(re.compile(r"^h\d$")):
            heading.decompose()
        abstract_text = squeeze(copy.get_text())
    description = squeeze(re.split(r"\\\[", abstract_text)[0])[:300]
    if not description.endswith(".") and ". " in description:
        description = description.rsplit(". ", 1)[0] + "."

    url = f"{SITE}/papers/{slug}/"
    pdf_rel = "../" + cfg["pdf"]
    pdf_url = f"{SITE}/papers/{cfg['pdf']}"
    bibtex = bibtex_entry(title, authors, date, url)

    json_ld = {
        "@context": "https://schema.org",
        "@type": "ScholarlyArticle",
        "headline": title,
        "name": title,
        "author": [{"@type": "Person", "name": a} for a in authors],
        "dateModified": date.isoformat(),
        "abstract": abstract_text,
        "url": url,
        "inLanguage": "en",
        "encoding": {"@type": "MediaObject", "encodingFormat": "application/pdf", "contentUrl": pdf_url},
    }
    if cfg.get("keywords"):
        json_ld["keywords"] = cfg["keywords"]

    meta = [
        f'<meta name="description" content="{esc(description)}" />',
        f'<meta name="citation_title" content="{esc(title)}" />',
        *[f'<meta name="citation_author" content="{esc(a)}" />' for a in authors],
        f'<meta name="citation_publication_date" content="{date:%Y/%m/%d}" />',
        f'<meta name="citation_pdf_url" content="{pdf_url}" />',
        f'<meta name="citation_abstract_html_url" content="{url}" />',
        '<meta property="og:type" content="article" />',
        f'<meta property="og:title" content="{esc(title)}" />',
        f'<meta property="og:description" content="{esc(description)}" />',
        f'<meta property="og:url" content="{url}" />',
    ]
    if cfg.get("keywords"):
        meta.append(f'<meta name="keywords" content="{esc(", ".join(cfg["keywords"]))}" />')

    macro_block = ""
    if macros:
        macro_block = (
            '<div class="tex-macros" style="display:none" aria-hidden="true">'
            "\\(" + " ".join(macros) + "\\)</div>\n"
        )

    author_html = ", ".join(esc(a) for a in authors)
    content = body.decode_contents()

    page = f"""<!DOCTYPE html>
<!-- Generated by _tools/build_paper.py from the paper's LaTeX source. Do not edit by hand. -->
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{esc(title)}</title>
<meta name="author" content="{esc(", ".join(authors))}" />
{chr(10).join(meta)}
<link rel="canonical" href="{url}" />
<link rel="alternate" type="application/pdf" href="{pdf_url}" title="PDF" />
<link rel="icon" type="image/png" sizes="32x32" href="../../favicon-32x32.png" />
<link rel="stylesheet" href="../../css/font.css" />
<link rel="stylesheet" href="../../css/paper.css" />
<script type="application/ld+json">
{json.dumps(json_ld, indent=2, ensure_ascii=False).replace("</", "<\\/")}
</script>
<script>window.MathJax = {{ tex: {{ tags: "none" }} }};</script>
<script async id="MathJax-script" src="{MATHJAX}"></script>
</head>
<body>
<nav class="paper-nav"><a href="../../">{esc(SITE_AUTHOR)}</a><span class="sep">/</span>Papers<a class="pdf" href="{pdf_rel}">PDF</a></nav>
<main class="paper">
<header class="paper-header">
<h1>{esc(title)}</h1>
<p class="authors">{author_html}</p>
<p class="version">This version: {date:%B} {date.day}, {date.year}. HTML edition of the <a href="{pdf_rel}">PDF</a>, generated from the same LaTeX source; formulas are LaTeX, and the numbering of results and equations follows the PDF.</p>
<div class="thanks">
{thanks_html}
</div>
</header>
{macro_block}{content}
<section class="cite" id="cite">
<h2>Cite</h2>
<pre><code>{esc(bibtex)}</code></pre>
</section>
</main>
</body>
</html>
"""
    page = re.sub(r"[ \t]+\n", "\n", page)
    page = re.sub(r"\n{2,}", "\n", page)
    return page


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("slug")
    parser.add_argument("source", nargs="?")
    parser.add_argument("--reuse", action="store_true",
                        help="skip LyX, latexmk and make4ht; redo only the HTML clean-up from the last build")
    args = parser.parse_args()

    slug = args.slug
    cfg = load_config(slug)
    source = resolve_source(slug, args.source)
    engine = detect_engine(source, cfg)
    print(f"[{slug}] source: {source.name} ({engine})")

    work = TOOLS / ".build" / slug
    pdf_dir, html_dir = work / "pdf", work / "html"
    tex = work / f"{slug}.tex"

    env = dict(os.environ)
    for var in ("TEXINPUTS", "BIBINPUTS", "BSTINPUTS"):
        env[var] = os.pathsep.join([".", str(source.parent), env.get(var, "")])

    if args.reuse and (html_dir / f"{slug}.html").exists():
        print("  reusing the last LaTeX and make4ht build")
    else:
        convert(slug, source, engine, work, env)

    finish(slug, cfg, source, work, env)


def convert(slug: str, source: Path, engine: str, work: Path, env: dict) -> None:
    pdf_dir, html_dir = work / "pdf", work / "html"
    tex = work / f"{slug}.tex"
    shutil.rmtree(work, ignore_errors=True)
    pdf_dir.mkdir(parents=True)
    html_dir.mkdir(parents=True)

    if source.suffix == ".lyx":
        fmt = "luatex" if engine == "lualatex" else "pdflatex"
        print("  exporting LaTeX with LyX")
        run([find_lyx(), "--export-to", fmt, str(tex), str(source)], work, env, work / "lyx.log")
    else:
        shutil.copyfile(source, tex)
    if not tex.exists():
        sys.exit(f"No LaTeX file was produced; see {work / 'lyx.log'}")

    print("  compiling the PDF build (reference numbering, bibliography)")
    shutil.copyfile(tex, pdf_dir / tex.name)
    latexmk_engine = "-lualatex" if engine == "lualatex" else "-pdf"
    run([need("latexmk"), latexmk_engine, "-interaction=nonstopmode", "-halt-on-error", tex.name],
        pdf_dir, env, work / "latexmk.log")

    print("  converting with make4ht")
    shutil.copyfile(tex, html_dir / tex.name)
    if (pdf_dir / f"{slug}.bbl").exists():
        shutil.copyfile(pdf_dir / f"{slug}.bbl", html_dir / f"{slug}.bbl")
    cmd = [need("make4ht")] + (["--lua"] if engine == "lualatex" else [])
    cmd += ["-f", "html5", tex.name, "mathjax,fn-in"]
    run(cmd, html_dir, env, work / "make4ht.log")


def finish(slug: str, cfg: dict, source: Path, work: Path, env: dict) -> None:
    pdf_dir, html_dir = work / "pdf", work / "html"
    tex = work / f"{slug}.tex"
    print("  cleaning up the HTML")
    labels = read_labels((pdf_dir / f"{slug}.aux").read_text(encoding="utf-8", errors="replace"))
    soup = BeautifulSoup((html_dir / f"{slug}.html").read_text(encoding="utf-8"), "lxml")
    css = html_dir / f"{slug}.css"
    styles = font_styles(css.read_text(encoding="utf-8")) if css.exists() else {}

    out = ROOT / "papers" / slug
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)

    fix_math(soup, labels)
    checked, corrected = fix_references(soup, labels)
    replace_font_spans(soup, styles)
    fix_theorems(soup)
    fix_headings(soup)
    fix_subfigures(soup)
    figures = fix_figures(soup, [source.parent, work, html_dir], html_dir, out, env)
    tidy(soup)

    math_text = " ".join(node.get_text() for node in soup.select(MATH_SELECTOR))
    preamble = tex.read_text(encoding="utf-8", errors="replace").split("\\begin{document}")[0]
    macros = extract_macros(preamble, math_text)

    (out / "index.html").write_text(assemble(soup, slug, cfg, macros), encoding="utf-8", newline="\n")

    print(f"  {checked} cross-references checked against the PDF build, {len(corrected)} corrected")
    for key, shown, true in corrected:
        kind = "" if key.startswith("eq") else "  <-- not an equation: check the numbering of this item"
        print(f"    {key}: {shown} -> {true}{kind}")
    print(f"  {figures} figures, {len(macros)} macros: {' '.join(re.search(r"\{(\\[A-Za-z]+)", m).group(1) for m in macros)}")
    print(f"  wrote {out / 'index.html'}")

    # Keep llms.txt and sitemap.xml in step with the new page.
    sys.path.insert(0, str(TOOLS))
    import build_site_index
    build_site_index.main()


if __name__ == "__main__":
    main()
