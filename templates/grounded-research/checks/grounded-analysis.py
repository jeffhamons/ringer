#!/usr/bin/env python3
"""Check for a grounded-research analysis worker.

Proves the worker analysed its slice from the pre-gathered corpus rather than
inventing sources: every URL the report cites must also appear in the corpus.
One off-corpus URL fails the task, and the check names it.

A URL is anything starting http:// or https:// (any case), or a bare
citation starting www. (any case). URLs are compared after
light normalisation only: the scheme (http and https count as the same),
#fragment, trailing slash and trailing punctuation are dropped, and the host is
lowercased. A deeper path or a different query on a corpus domain is NOT
grounded; put that exact URL in the corpus if the worker should cite it.
Citations with no scheme and no www. (example.com/page) are not detected,
because that shape also matches ordinary text such as Node.js/Deno; the spec
asks workers to copy corpus URLs exactly.

Prints why it fails. Stdlib only. Exit 0 = pass.

Usage:
  grounded-analysis.py --report report.md --corpus /abs/corpus.md [--min-urls 2] [--min-words 150]
"""
from __future__ import annotations

import argparse
import re
import sys
from urllib.parse import urlsplit

_STOP = r"[^\s)\]>\"'`<]"
URL_RE = re.compile(
    rf"https?://{_STOP}+"
    rf"|(?<![\w@/.:-])www\.[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/{_STOP}*)?",
    re.IGNORECASE,
)


def norm(url: str) -> str:
    """Comparison key: host (lowercased) + path + query, no scheme or fragment."""
    url = url.rstrip(".,;:!?)]}>\"'*_")
    if not re.match(r"https?://", url, re.IGNORECASE):
        url = "https://" + url
    parts = urlsplit(url)
    key = parts.netloc.lower() + parts.path.rstrip("/")
    return f"{key}?{parts.query}" if parts.query else key


def urls_in(text: str) -> set[str]:
    return {norm(u) for u in URL_RE.findall(text)}


def read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--min-urls", type=int, default=2)
    ap.add_argument("--min-words", type=int, default=150)
    a = ap.parse_args()

    report = read(a.report)
    if report is None:
        print(f"FAIL: report {a.report} is missing or unreadable")
        return 1
    corpus = read(a.corpus)
    if corpus is None:
        print(f"FAIL: corpus {a.corpus} is missing or unreadable; write it before the run")
        return 1

    words = len(report.split())
    if words < a.min_words:
        print(f"FAIL: report too thin ({words} words < {a.min_words})")
        return 1

    corpus_urls = urls_in(corpus)
    if not corpus_urls:
        print(f"FAIL: corpus {a.corpus} has no URLs, so nothing can be grounded against it")
        return 1

    report_urls = urls_in(report)
    invented = sorted(report_urls - corpus_urls)
    grounded = report_urls & corpus_urls

    if invented:
        print(f"FAIL: report cites {len(invented)} URL(s) that are not in the corpus:")
        for url in invented[:20]:
            print(f"    - {url}")
        if len(invented) > 20:
            print(f"    ... and {len(invented) - 20} more")
        return 1

    if len(grounded) < a.min_urls:
        print(f"FAIL: only {len(grounded)} corpus URL(s) cited (need >={a.min_urls})")
        return 1

    print(f"PASS: {len(grounded)} corpus URLs cited, none invented, {words} words")
    return 0


if __name__ == "__main__":
    sys.exit(main())
