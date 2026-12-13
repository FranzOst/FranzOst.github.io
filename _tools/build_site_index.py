#!/usr/bin/env python3
"""Write llms.txt, sitemap.xml and robots.txt from index.html.

    python _tools/build_site_index.py

index.html stays the single place where papers are listed. This script reads
its <article class="paper"> entries and writes

  llms.txt      Markdown index of the papers for LLMs and agents
  sitemap.xml   the home page, the HTML papers and the local PDFs
  robots.txt    allows everything and points to the sitemap (kept if it exists)

Run it after editing index.html. Both finish_paper.py and the "Site index"
workflow run it automatically. Index generation never updates PDF hashes.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from xml.sax.saxutils import escape

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
SITE = "https://franzostrizek.com"
SITE_HOSTS = {urlsplit(SITE).hostname, "www.franzostrizek.com"}


def squeeze(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def absolute(href: str) -> str:
    return urljoin(f"{SITE}/", href)


def local_path(href: str) -> str | None:
    parts = urlsplit(absolute(href))
    if parts.scheme not in ("http", "https") or parts.hostname not in SITE_HOSTS:
        return None
    return unquote(parts.path).lstrip("/")


def last_modified(path: Path) -> str:
    """Date of the last commit that touched the file, or of the file itself if it has uncommitted changes."""
    relative = path.relative_to(ROOT).as_posix()
    try:
        dirty = subprocess.run(["git", "status", "--porcelain", "--", relative], cwd=ROOT,
                               capture_output=True, text=True, check=True).stdout.strip()
        if not dirty:
            date = subprocess.run(["git", "log", "-1", "--format=%cs", "--", relative], cwd=ROOT,
                                  capture_output=True, text=True, check=True).stdout.strip()
            if date:
                return date
    except (OSError, subprocess.CalledProcessError):
        pass
    return dt.date.fromtimestamp(path.stat().st_mtime).isoformat()


def read_papers(soup: BeautifulSoup) -> list[dict]:
    papers = []
    for article in soup.select("article.paper"):
        heading = article.find("h3")
        section = article.find_previous("h2")
        title_link = heading.find("a", href=True, recursive=False)
        link_tags = article.select("p.links a[href]")
        links = [(squeeze(link.get_text()), link["href"]) for link in link_tags]
        coauthors = [squeeze(a.get_text()) for a in heading.select(".coauthors a")]

        def text_of(selector: str) -> str:
            node = article.select_one(selector)
            return squeeze(node.get_text()) if node else ""

        # The links paragraph is optional. The title alone can link to the paper.
        html = pdf = None
        for link in [title_link, *link_tags]:
            if link is None:
                continue
            href = link["href"]
            path = local_path(href)
            if not path:
                continue
            # Match both the automatic slides icon and an explicit slides link.
            if (path.lower().endswith("slides.pdf") or "slides" in link.get("class", [])
                    or squeeze(link.get_text()).lower() == "slides"):
                continue
            if path.endswith("/") and not html:
                html = href
            if path.lower().endswith(".pdf") and not pdf:
                pdf = href
        papers.append({
            "section": squeeze(section.get_text()) if section else "Papers",
            "title": squeeze(title_link.get_text() if title_link else heading.get_text()),
            "title_href": title_link["href"] if title_link else None,
            "coauthors": coauthors,
            "journal": text_of("p.journal"),
            "tagline": text_of("p.tagline"),
            "date": text_of(".date"),
            "links": links,
            "html": html,
            "pdf": pdf,
        })
    return papers


def write_llms(soup: BeautifulSoup, papers: list[dict]) -> None:
    name = squeeze(soup.select_one("h1.author_name").get_text())
    description = soup.find("meta", attrs={"name": "description"})["content"]
    lines = [
        f"# {name}",
        "",
        f"> {squeeze(description)}",
        "",
        f"Home page: {SITE}/. Each paper below links first to the version that is easiest to read "
        "by machine: an HTML page where one exists, otherwise the PDF. In the HTML pages formulas are "
        "LaTeX source, and the numbers of theorems, equations and sections are those of the PDF. "
        "The PDF is the reference version.",
    ]
    section = None
    for paper in papers:
        if paper["section"] != section:
            section = paper["section"]
            lines += ["", f"## {section}", ""]
        main = paper["html"] or paper["pdf"] or paper["title_href"]
        notes = []
        if paper["coauthors"]:
            notes.append("With " + " and ".join(paper["coauthors"]) + ".")
        if paper["journal"]:
            notes.append(paper["journal"].rstrip(".") + ".")
        if paper["tagline"]:
            notes.append(paper["tagline"])
        if paper["date"]:
            notes.append(f"This version: {paper['date']}.")
        others, seen = [], {absolute(main)} if main else set()
        for label, href in paper["links"]:
            url = absolute(href)
            if url not in seen:
                seen.add(url)
                others.append(f"[{label}]({url})")
        if paper["pdf"] and absolute(paper["pdf"]) not in seen:
            others.append(f"[PDF]({absolute(paper['pdf'])})")
        if others:
            notes.append("Also: " + ", ".join(others) + ".")
        entry = f"- [{paper['title']}]({absolute(main)})" if main else f"- {paper['title']}"
        lines.append(entry + (": " + " ".join(notes) if notes else ""))
    (ROOT / "llms.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def write_sitemap(soup: BeautifulSoup, papers: list[dict]) -> int:
    entries = [(f"{SITE}/", ROOT / "index.html")]
    seen = {f"{SITE}/"}
    hrefs = [p["html"] for p in papers] + [p["pdf"] for p in papers]
    hrefs += [a["href"] for a in soup.select("a.social-link-item[href]")]
    for href in hrefs:
        if not href:
            continue
        url = urldefrag(absolute(href)).url
        relative = local_path(url)
        if not relative or url in seen:
            continue
        seen.add(url)
        path = ROOT / relative
        if path.is_dir():
            path = path / "index.html"
        if path.is_file():
            entries.append((url, path))
    body = "\n".join(
        f"  <url><loc>{escape(url)}</loc><lastmod>{last_modified(path)}</lastmod></url>"
        for url, path in entries
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{body}\n"
        "</urlset>\n"
    )
    (ROOT / "sitemap.xml").write_text(xml, encoding="utf-8", newline="\n")
    return len(entries)


def write_robots() -> bool:
    robots = ROOT / "robots.txt"
    if robots.exists():
        return False
    robots.write_text(f"User-agent: *\nAllow: /\n\nSitemap: {SITE}/sitemap.xml\n",
                      encoding="utf-8", newline="\n")
    return True


def main() -> None:
    soup = BeautifulSoup((ROOT / "index.html").read_text(encoding="utf-8"), "lxml")
    papers = read_papers(soup)
    write_llms(soup, papers)
    urls = write_sitemap(soup, papers)
    created = write_robots()
    print(f"  llms.txt: {len(papers)} papers; sitemap.xml: {urls} URLs"
          + ("; robots.txt created" if created else ""))


if __name__ == "__main__":
    main()
