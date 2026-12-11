#!/usr/bin/env python3
"""Fail when published site text or metadata mentions AI.

Scans human-visible copy and metadata only: HTML text (including noscript),
title, meta descriptions, Open Graph / Twitter text, JSON-LD, alt text,
aria-label, and content files (Markdown, text, XML, JSON, YAML, SVG, CSV).

Does not scan CSS, scripts, class names, ids, hrefs, package manifests, or
anything under .github/ — those are code or contributor tooling, not the site.

False positives go in .github/ai-allowlist.txt (one literal phrase per line).
A hit is ignored only when the matched term sits inside an allowlisted phrase
on the same source line.

Usage:
  python3 .github/scripts/no_ai_check.py [--root .]
  python3 .github/scripts/no_ai_check.py --self-test
"""

import argparse
import os
import re
import sys
import tempfile
from html.parser import HTMLParser

SKIP_DIRS = {".git", ".github", "node_modules", "fonts", ".vercel"}
CONTENT_EXT = {
    ".html", ".htm", ".md", ".mdx", ".markdown",
    ".json", ".xml", ".txt", ".yml", ".yaml", ".svg", ".csv",
}
SKIP_FILES = {
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "tsconfig.json",
    "jsconfig.json",
}
HTML_EXT = {".html", ".htm", ".svg"}
TEXT_ATTRS = {"alt", "title", "aria-label", "aria-description", "placeholder", "content"}

# Longer phrases first so a compound like "AI-powered" is reported once,
# not also as the bare word "AI".
TERM_RES = [
    ("artificial intelligence", re.compile(r"artificial\s+intelligence", re.I)),
    ("machine learning", re.compile(r"machine\s+learning", re.I)),
    ("powered by AI", re.compile(r"powered\s+by\s+a\s*\.?\s*i\b\.?", re.I)),
    ("ChatGPT", re.compile(r"chat\s*gpt", re.I)),
    ("chatbot", re.compile(r"chatbots?", re.I)),
    ("AI-first", re.compile(r"\bai[\s-]+first\b", re.I)),
    ("AI-powered", re.compile(r"\bai[\s-]+powered\b", re.I)),
    ("AI-driven", re.compile(r"\bai[\s-]+driven\b", re.I)),
    ("A.I.", re.compile(r"\ba\s*\.\s*i\b\.?", re.I)),
    ("AI", re.compile(r"\bai\b", re.I)),
    ("GPT", re.compile(r"\bgpt(?:-\d+)?\b", re.I)),
    ("Grok", re.compile(r"\bgrok\b", re.I)),
    ("Claude", re.compile(r"\bclaude\b", re.I)),
    ("LLM", re.compile(r"\bllms?\b", re.I)),
    ("generative", re.compile(r"\bgenerative\b", re.I)),
    ("OpenAI", re.compile(r"\bopenai\b", re.I)),
]


class TextExtractor(HTMLParser):
    """Visible text, human-facing attributes, JSON-LD, and comments."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []  # (line, text)
        self.skip = 0
        self.jsonld = False
        self.buf = []
        self.buf_line = 1

    def _add(self, text, line):
        parts = text.split("\n")
        for i, part in enumerate(parts):
            if part.strip():
                self.chunks.append((line + i, part))

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.jsonld:
            return
        if self.skip:
            if tag in ("script", "style"):
                self.skip += 1
            return
        attr = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script" and attr.get("type", "").lower() == "application/ld+json":
            self.jsonld = True
            self.buf = []
            self.buf_line = self.getpos()[0]
            return
        if tag in ("script", "style"):
            self.skip += 1
            return
        line = self.getpos()[0]
        for key, val in attr.items():
            if key in TEXT_ATTRS and val.strip():
                self._add(val, line)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "script" and self.jsonld:
            self._add("".join(self.buf), self.buf_line)
            self.jsonld = False
            self.buf = []
            return
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if self.jsonld:
            self.buf.append(data)
        elif not self.skip:
            self._add(data, self.getpos()[0])

    def handle_comment(self, data):
        if not self.skip and not self.jsonld:
            self._add(data, self.getpos()[0])


def load_allowlist(path):
    phrases = []
    if not path or not os.path.isfile(path):
        return phrases
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            item = line.strip()
            if not item or item.startswith("#"):
                continue
            phrases.append(item)
    return phrases


def find_terms(text):
    found = []
    for label, cre in TERM_RES:
        for match in cre.finditer(text):
            found.append((match.start(), match.end(), label))
    found.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    kept = []
    last_end = -1
    for start, end, label in found:
        if start < last_end:
            continue
        kept.append((start, end, label))
        last_end = end
    return kept


def allowed(line, start, end, phrases):
    folded = line.casefold()
    for phrase in phrases:
        needle = phrase.casefold()
        pos = 0
        while True:
            at = folded.find(needle, pos)
            if at < 0:
                break
            if at <= start and end <= at + len(needle):
                return True
            pos = at + 1
    return False


def iter_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name in SKIP_FILES:
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in CONTENT_EXT:
                yield os.path.join(dirpath, name)


def line_chunks(path):
    ext = os.path.splitext(path)[1].lower()
    with open(path, encoding="utf-8", errors="replace") as fh:
        raw_lines = fh.read().splitlines()
    if ext not in HTML_EXT:
        return [(i, line) for i, line in enumerate(raw_lines, 1) if line.strip()]
    parser = TextExtractor()
    parser.feed("\n".join(raw_lines))
    parser.close()
    return parser.chunks


def snippet(line, start, end):
    left = max(0, start - 48)
    right = min(len(line), end + 48)
    text = " ".join(line[left:right].split())
    if left:
        text = "..." + text
    if right < len(line):
        text = text + "..."
    return text


def check(root, allowlist_path=None):
    root = os.path.abspath(root)
    if allowlist_path is None:
        allowlist_path = os.path.join(root, ".github", "ai-allowlist.txt")
    phrases = load_allowlist(allowlist_path)
    errors = []
    files = sorted(iter_files(root))
    for path in files:
        rel = os.path.relpath(path, root)
        try:
            chunks = line_chunks(path)
        except OSError as exc:
            errors.append(f"{rel}: could not read ({exc})")
            continue
        raw_lines = []
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw_lines = fh.read().splitlines()
        for line_no, text in chunks:
            source = raw_lines[line_no - 1] if 1 <= line_no <= len(raw_lines) else text
            for start, end, label in find_terms(text):
                # Map the hit back onto the source line when the chunk is that line.
                if text in source:
                    at = source.find(text)
                    src_start, src_end = at + start, at + end
                else:
                    src_start, src_end = start, end
                    source = text
                if allowed(source, src_start, src_end, phrases):
                    continue
                errors.append(
                    f"{rel}:{line_no}: {label} in published text: {snippet(source, src_start, src_end)!r}"
                )
    return files, errors


def self_test():
    failures = []

    def expect(root, phrases, want_substrings, absent_substrings=()):
        path = os.path.join(root, "allow.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# test\n")
            for phrase in phrases:
                fh.write(phrase + "\n")
        _files, errors = check(root, path)
        blob = "\n".join(errors)
        for needle in want_substrings:
            if needle not in blob:
                failures.append(f"expected {needle!r} in:\n{blob}")
        for needle in absent_substrings:
            if needle in blob:
                failures.append(f"did not expect {needle!r} in:\n{blob}")

    with tempfile.TemporaryDirectory() as tmp:
        clean = os.path.join(tmp, "clean.html")
        with open(clean, "w", encoding="utf-8") as fh:
            fh.write(
                "<!doctype html><html><head><title>Books</title>"
                "<meta name=\"description\" content=\"Faith and mission.\">"
                "<style>.availability{color:red} /* campaign */</style>"
                "<script>const ai = \"gpt\"; const chatbot = 1; const claude = true;</script>"
                "</head><body>"
                "<p class=\"availability\">Check retailer availability for the Joshua Campaign.</p>"
                "<p>Amharic, faith, and the main story. A detail, said again. Regenerative.</p>"
                "<img alt=\"Original cover\" class=\"ai-cover\">"
                "<p>a. in Ethiopia</p>"
                "</body></html>\n"
            )
        expect(tmp, [], [], ("AI", "GPT", "chatbot", "Claude", "generative"))

    with tempfile.TemporaryDirectory() as tmp:
        dirty = os.path.join(tmp, "page.html")
        with open(dirty, "w", encoding="utf-8") as fh:
            fh.write(
                "<!doctype html><html><head>"
                "<meta name=\"description\" content=\"An AI-first ministry\">"
                "<script type=\"application/ld+json\">{\"description\":\"A chatbot for readers\"}</script>"
                "</head><body>"
                "<p>powered by AI</p>"
                "<img alt=\"A.I. generated cover\">"
                "<p>machine learning and ChatGPT and an LLM</p>"
                "<p>generative writing by Grok, Claude, and OpenAI</p>"
                "</body></html>\n"
            )
        expect(
            tmp,
            [],
            ["AI-first", "chatbot", "powered by AI", "A.I.", "machine learning", "ChatGPT", "LLM", "generative", "Grok", "Claude", "OpenAI"],
        )

    with tempfile.TemporaryDirectory() as tmp:
        note = "No references to AI on this site (owner's rule)."
        with open(os.path.join(tmp, "README.md"), "w", encoding="utf-8") as fh:
            fh.write(note + "\n")
        expect(tmp, [note], [], ("AI",))
        with open(os.path.join(tmp, "README.md"), "a", encoding="utf-8") as fh:
            fh.write("This catalog is AI-powered.\n")
        expect(tmp, [note], ["AI-powered"], ())

    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "robots.txt"), "w", encoding="utf-8") as fh:
            fh.write("User-agent: *\nAllow: /\n")
        with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
            fh.write('{"name":"ai-tools","description":"ChatGPT helper"}\n')
        os.makedirs(os.path.join(tmp, ".github"))
        with open(os.path.join(tmp, ".github", "workflows.yml"), "w", encoding="utf-8") as fh:
            fh.write("name: AI check\n")
        expect(tmp, [], [], ("ChatGPT", "AI"))

    if failures:
        for item in failures:
            print(f"self-test failed: {item}")
        return 1
    print("self-test passed")
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        sys.exit(self_test())

    files, errors = check(args.root)
    for error in errors:
        print(f"error: {error}")
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error::{error}")
    print(f"\nChecked {len(files)} published file(s): {len(errors)} AI reference(s).")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
