#!/usr/bin/env python3
"""Humanizer gate for founder-voice emails (Court Jansma / SINCOR).

Run this on every email written in Court's voice BEFORE it is sent. It flags
the tells Court named (em dashes, negation-first framing, AI filler) plus
boilerplate lines reused across a batch.

Usage:
    python scripts/humanize_check.py FILE [FILE ...]
    python scripts/humanize_check.py --batch DIR      # cross-email repeats

Exit code 0 = clean, 1 = at least one flag. Text after a line containing only
"---" is ignored, so the sign-off block can stay as is.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

# (pattern, why) - patterns are case-insensitive regular expressions.
RULES: List[Tuple[str, str]] = [
    (r"—", "em dash (Court: never use a double long dash)"),
    (r"–", "en dash"),
    (r"(?<!\w)--(?!\w)", "double hyphen"),
    (r"\bnot just\b", "negation frame 'not just'"),
    (r"\brather than\b", "negation frame 'rather than'"),
    (r"\binstead of\b", "negation frame 'instead of'"),
    (r"\bdoes not (fix|give|replace|solve)\b", "negation-first sentence"),
    (r"\bdo not (fix|give|replace|solve)\b", "negation-first sentence"),
    (r"\bnot only\b", "negation frame 'not only'"),
    (r"\bmore than just\b", "negation frame 'more than just'"),
    (r"\bisn't just\b", "negation frame 'isn't just'"),
    (r"\bthe other half\b", "'the other half is' filler"),
    (r"\bthe right shape\b", "AI filler phrase"),
    (r"\ba strong base\b", "AI filler phrase"),
    (r"\bconcrete review target\b", "AI filler phrase"),
    (r"\bnatural next question\b", "AI filler phrase"),
    (r"\breal signing surface\b", "AI filler phrase"),
    (r"\bthat is a lot of surface\b", "AI filler phrase"),
    (r"\bthat covers what\b", "setup/contrast filler"),
    (r"\bworth a 15-minute look\b", "stock CTA wording (vary it)"),
    (r"\bI would want to know\b", "stock wording (vary it)"),
    (r"\bgenuinely\b", "AI filler word"),
    (r"\blandscape\b", "AI filler word"),
    (r"\btapestry\b", "AI filler word"),
    (r"\bin today's\b", "AI filler phrase"),
    (r"\bleverage\b", "AI filler word"),
    (r"\brobust\b", "AI filler word"),
]

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
_WORD = re.compile(r"[a-z0-9']+")

# Offer facts (price, scan link) repeat on purpose in every send.
ALLOWED_REPEAT_FRAGMENTS = ("getsincor com scan", "venom pilot")


def _body(text: str) -> str:
    out, keep = [], True
    for line in text.splitlines():
        if line.strip() == "---":
            keep = False
        if keep:
            out.append(line)
    return "\n".join(out)


def check_text(text: str) -> List[Tuple[int, str, str]]:
    """Return (line number, rule, excerpt) for each flag in one email."""
    flags: List[Tuple[int, str, str]] = []
    for lineno, line in enumerate(_body(text).splitlines(), start=1):
        for pattern, why in RULES:
            m = re.search(pattern, line, flags=re.IGNORECASE)
            if m:
                start = max(0, m.start() - 25)
                excerpt = line[start : m.end() + 25].strip()
                flags.append((lineno, why, excerpt))
    return flags


def _normalise(sentence: str) -> str:
    return " ".join(_WORD.findall(sentence.lower()))


def repeated_sentences(texts: Iterable[str], min_words: int = 8) -> Dict[str, List[int]]:
    """Sentences of >= min_words that appear in two or more emails."""
    where: Dict[str, List[int]] = defaultdict(list)
    for idx, text in enumerate(texts):
        seen = set()
        for sentence in _SENT_SPLIT.split(_body(text).replace("\n", " ")):
            norm = _normalise(sentence)
            if not norm or any(frag in norm for frag in ALLOWED_REPEAT_FRAGMENTS):
                continue
            if len(norm.split()) >= min_words and norm not in seen:
                seen.add(norm)
                where[norm].append(idx)
    return {s: idxs for s, idxs in where.items() if len(idxs) > 1}


def _files(paths: Iterable[str]) -> List[Path]:
    out: List[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            out.extend(sorted(p.glob("*.txt")) + sorted(p.glob("*.md")))
        else:
            out.append(p)
    return out


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Humanizer gate for Court-voice emails")
    ap.add_argument("paths", nargs="*", help="email files or a directory of .txt/.md files")
    ap.add_argument("--batch", metavar="DIR", help="directory: also flag sentences repeated across emails")
    args = ap.parse_args(argv)

    files = _files(args.paths)
    if args.batch:
        files = _files([args.batch])
    if not files:
        ap.print_help()
        return 2

    total = 0
    texts = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        texts.append(text)
        flags = check_text(text)
        total += len(flags)
        print(f"{path.name}: {'CLEAN' if not flags else str(len(flags)) + ' flag(s)'}")
        for lineno, why, excerpt in flags:
            print(f"  line {lineno}: {why} -> ...{excerpt}...")
    if args.batch:
        repeats = repeated_sentences(texts)
        total += len(repeats)
        for sentence, idxs in repeats.items():
            names = ", ".join(files[i].name for i in idxs)
            print(f"REPEATED across {len(idxs)} emails ({names}): {sentence[:90]}")
    print(f"\n{'PASS' if total == 0 else 'FAIL'}: {total} flag(s)")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
