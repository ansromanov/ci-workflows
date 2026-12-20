#!/usr/bin/env python3
"""Fail a pull request that says its change is ported from, or based on the source of, a listed project.

The list is copyleft-licensed projects whose source must not be read for our code. The check scans the
pull request title, body and every commit message for a derivation phrase (ported, translated, based on,
adapted, copied ...) followed on the same sentence by a listed name. Plain mentions ("imports files
that X exports") pass. Names that are also ordinary words need a project word next to them.

Environment: GH_TOKEN, GITHUB_REPOSITORY, PR_NUMBER, optional NAMES (comma list; replaces the
default list) and EXTRA_NAMES (comma list; added to it).
"""
import json
import os
import re
import subprocess
import sys

DEFAULT_NAMES = [
    "tuxguitar", "musescore", "guitarix", "ardour", "lmms", "audacity", "x42", "lsp-plugins",
    "surge", "vital", "dexed", "rubberband", "aubio", "fftw",
]
# Also ordinary words: only a match followed by one of these counts.
AMBIGUOUS = {"surge", "vital", "audacity"}
PROJECT_WORD = r"(?:xt\s+)?(?:source|code|codebase|synth|plugin|project|repo|repository|implementation)\b"
DERIVATION = (
    r"\b(?:ports?|ported|porting|translat(?:ed|ion|ing)|based|basing|derived|derivative|adapted|"
    r"copi(?:ed|es)|copy|clone|cloned|rewritten|reimplement\w*|transcribed|converted|lifted|taken)\b"
)


def pattern(name):
    token = re.escape(name).replace(r"\-", r"[-_ ]?")
    tail = rf"(?:'s)?\s+{PROJECT_WORD}" if name in AMBIGUOUS else r"(?![A-Za-z_])"
    # Up to 60 characters between the phrase and the name; a sentence end (". ") or a line end stops it.
    gap = r"(?:(?!\.\s)[^\n]){0,60}?"
    return re.compile(rf"{DERIVATION}{gap}(?<![\w]){token}{tail}", re.IGNORECASE)


def findings(fields, names=None):
    """fields: {label: text}. Returns [(label, matched text)]."""
    found = []
    for label, text in fields.items():
        for name in names or DEFAULT_NAMES:
            match = pattern(name).search(text or "")
            if match:
                found.append((label, match.group(0)))
                break
    return found


def gh_lines(path, jq):
    """One JSON object per line, whatever the page count."""
    out = subprocess.run(["gh", "api", "--paginate", path, "--jq", jq], check=True, capture_output=True, text=True)
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def main():
    repo, number = os.environ["GITHUB_REPOSITORY"], os.environ.get("PR_NUMBER", "")
    if not number:
        print("[source-provenance] not a pull request event; nothing to check")
        return 0
    names = [n.strip() for n in os.environ.get("NAMES", "").split(",") if n.strip()] or list(DEFAULT_NAMES)
    names += [n.strip() for n in os.environ.get("EXTRA_NAMES", "").split(",") if n.strip()]
    pr = gh_lines(f"repos/{repo}/pulls/{number}", "{title, body}")[0]
    fields = {"title": pr.get("title"), "body": pr.get("body")}
    for commit in gh_lines(f"repos/{repo}/pulls/{number}/commits", ".[] | {sha, message: .commit.message}"):
        fields[f"commit {commit['sha'][:10]}"] = commit["message"]
    found = findings(fields, names)
    for label, text in found:
        print(f"::error::{label}: \"{text.strip()}\" claims a derivation from a listed project")
    if found:
        print("Source of listed projects must not be read or ported. Reword if the claim is wrong; "
              "otherwise redesign from a functional spec.")
        return 1
    print("[source-provenance] no derivation claim about a listed project")
    return 0


if __name__ == "__main__":
    sys.exit(main())
