#!/usr/bin/env python3
"""Checks for the site. Each one exits with code 1 when it finds a problem.

    python _tools/check_site.py drift       PDFs that changed after their HTML version was built
    python _tools/check_site.py internal    links to files and anchors inside the site
    python _tools/check_site.py external    links to other sites (needs network access)

Several checks can be named in one call. `--report FILE` also writes the
findings as Markdown, which the scheduled GitHub workflow posts as an issue.

drift     For every paper in _tools/papers.toml, the last commit that changed
          papers/<pdf> must be contained in the last commit that changed
          papers/<slug>/. Otherwise the PDF was replaced without rebuilding
          the HTML version. Uncommitted changes to the PDF count as a change.
internal  Every relative href/src in index.html, llms.txt and the paper pages
          must point to an existing file, and every #anchor to an existing id.
external  Every http(s) link is fetched. 404, 410 and unknown hosts are
          reported as broken. Sites that refuse automated requests (403, 429,
          5xx, timeouts), which includes most journal publishers, are listed
          as "could not be verified" and do not fail the check.
"""

from __future__ import annotations

import argparse
import re
import socket
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "_tools"
SITE_HOSTS = {"franzostrizek.com", "www.franzostrizek.com"}
USER_AGENT = "Mozilla/5.0 (compatible; site-link-check)"
UNVERIFIABLE = {401, 403, 405, 406, 408, 418, 429, 999}


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


# --------------------------------------------------------------------------
# drift
# --------------------------------------------------------------------------

def check_drift() -> tuple[list[str], list[str]]:
    problems = []
    papers = tomllib.loads((TOOLS / "papers.toml").read_text(encoding="utf-8"))
    for slug, cfg in papers.items():
        pdf, page = f"papers/{cfg['pdf']}", f"papers/{slug}"
        if not (ROOT / page / "index.html").exists():
            problems.append(f"`{page}/index.html` is missing, but `{slug}` is listed in `_tools/papers.toml`.")
            continue
        if not (ROOT / pdf).exists():
            problems.append(f"`{pdf}` is missing, but `{slug}` is listed in `_tools/papers.toml`.")
            continue
        advice = f"Rebuild the HTML version of `{slug}` with build_paper.py."
        if git("status", "--porcelain", "--", pdf) and not git("status", "--porcelain", "--", page):
            problems.append(f"`{pdf}` has uncommitted changes, but `{page}/` does not. {advice}")
            continue
        pdf_commit = git("log", "-1", "--format=%H", "--", pdf)
        page_commit = git("log", "-1", "--format=%H", "--", page)
        if not pdf_commit or not page_commit:
            continue  # not committed yet: nothing to compare
        contained = subprocess.run(["git", "merge-base", "--is-ancestor", pdf_commit, page_commit],
                                   cwd=ROOT).returncode == 0
        if not contained:
            pdf_date = git("log", "-1", "--format=%cs", "--", pdf)
            page_date = git("log", "-1", "--format=%cs", "--", page)
            problems.append(
                f"`{pdf}` was last changed on {pdf_date} (commit {pdf_commit[:7]}), after the HTML "
                f"version in `{page}/` was last built ({page_date}, commit {page_commit[:7]}). {advice}"
            )
    return problems, []


# --------------------------------------------------------------------------
# links
# --------------------------------------------------------------------------

def pages() -> list[Path]:
    return [ROOT / "index.html", *sorted((ROOT / "papers").glob("*/index.html"))]


def links_in(page: Path) -> tuple[list[str], set[str]]:
    soup = BeautifulSoup(page.read_text(encoding="utf-8"), "lxml")
    links = [tag.get("href") or tag.get("src") for tag in soup.find_all(["a", "img", "link", "script"])]
    ids = {tag["id"] for tag in soup.find_all(id=True)}
    return [link for link in links if link], ids


def all_links() -> list[tuple[Path, str]]:
    found = []
    for page in pages():
        found += [(page, link) for link in links_in(page)[0]]
    llms = ROOT / "llms.txt"
    if llms.exists():
        found += [(llms, url) for url in re.findall(r"\]\((\S+?)\)", llms.read_text(encoding="utf-8"))]
    return found


def local_target(source: Path, link: str) -> tuple[Path, str] | None:
    """The file and fragment a link points to inside this site, or None for an outside link."""
    parts = urllib.parse.urlsplit(link)
    if parts.scheme in ("http", "https"):
        if parts.netloc.lower() not in SITE_HOSTS:
            return None
        target = ROOT / urllib.parse.unquote(parts.path).lstrip("/")
    elif parts.scheme or link.startswith("//"):
        return None
    elif not parts.path:
        target = source
    else:
        target = (source.parent / urllib.parse.unquote(parts.path)).resolve()
    if target.is_dir():
        target = target / "index.html"
    return target, urllib.parse.unquote(parts.fragment)


def check_internal() -> tuple[list[str], list[str]]:
    problems, id_cache = [], {}
    for source, link in all_links():
        resolved = local_target(source, link)
        if resolved is None:
            continue
        target, fragment = resolved
        where = source.relative_to(ROOT).as_posix()
        if not target.exists():
            problems.append(f"`{where}` links to `{link}`, which does not exist.")
            continue
        if fragment and target.suffix == ".html":
            if target not in id_cache:
                id_cache[target] = links_in(target)[1]
            if fragment not in id_cache[target]:
                problems.append(f"`{where}` links to `{link}`, but there is no element with that id.")
    return problems, []


def fetch(url: str) -> tuple[str, str]:
    """('ok' | 'broken' | 'unverified', detail)"""
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                return "ok", str(response.status)
        except urllib.error.HTTPError as error:
            if error.code in (404, 410):
                if method == "HEAD":
                    continue  # some servers answer HEAD wrongly; confirm with GET
                return "broken", f"HTTP {error.code}"
            if error.code in UNVERIFIABLE or error.code >= 500:
                if method == "HEAD":
                    continue
                return "unverified", f"HTTP {error.code}"
            if method == "HEAD":
                continue
            return "broken", f"HTTP {error.code}"
        except urllib.error.URLError as error:
            reason = error.reason
            if isinstance(reason, socket.gaierror):
                return "broken", "host name does not resolve"
            if method == "HEAD":
                continue
            return "unverified", str(reason)
        except (TimeoutError, ConnectionError, OSError) as error:
            if method == "HEAD":
                continue
            return "unverified", str(error) or type(error).__name__
    return "unverified", "no answer"


def check_external() -> tuple[list[str], list[str]]:
    sources: dict[str, set[str]] = {}
    for source, link in all_links():
        if local_target(source, link) is None and link.startswith(("http://", "https://")):
            sources.setdefault(link, set()).add(source.relative_to(ROOT).as_posix())
    problems, notes = [], []
    for url in sorted(sources):
        status, detail = fetch(url)
        where = ", ".join(f"`{s}`" for s in sorted(sources[url]))
        if status == "broken":
            problems.append(f"<{url}> ({detail}), linked from {where}.")
        elif status == "unverified":
            notes.append(f"<{url}> ({detail}), linked from {where}.")
    print(f"external: {len(sources)} links fetched")
    return problems, notes


# --------------------------------------------------------------------------

CHECKS = {
    "drift": ("PDFs that changed after their HTML version was built", check_drift),
    "internal": ("Broken links inside the site", check_internal),
    "external": ("Broken links to other sites", check_external),
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Checks for the site.")
    parser.add_argument("checks", nargs="+", choices=list(CHECKS))
    parser.add_argument("--report", help="also write the findings to this Markdown file")
    args = parser.parse_args()

    report, failed = [], False
    for name in args.checks:
        title, function = CHECKS[name]
        problems, notes = function()
        if problems:
            failed = True
            print(f"{name}: {len(problems)} problem(s)")
            report += [f"## {title}", ""] + [f"- {p}" for p in problems] + [""]
        else:
            print(f"{name}: ok")
        for problem in problems:
            print(f"  - {problem}")
        if notes:
            print(f"{name}: {len(notes)} link(s) could not be verified (the site refuses automated requests)")
            for note in notes:
                print(f"  - {note}")
            report += ["## Could not be verified", "",
                       "These sites refuse automated requests or did not answer; check them by hand "
                       "if in doubt.", ""] + [f"- {n}" for n in notes] + [""]
    if args.report:
        Path(args.report).write_text("\n".join(report) + "\n", encoding="utf-8", newline="\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
