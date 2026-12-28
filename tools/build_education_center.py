#!/usr/bin/env python3
"""Build the Education Center hub fragments from the docs set.

Reads docs/education-center/**/*.md (the canonical documentation set)
and renders one Jinja fragment per document into
templates/education/<slug>.html. templates/products.html (the hub
served at /products) includes those fragments under anchored section
wrappers; this script does NOT touch the hub shell.

Relative .md links between documents are rewritten to the hub's
in-page anchors (#edu-<slug>). Headings are demoted one level so each
document's H1 becomes the section H2 under the hub's H1.

Requires the ``markdown`` package (build-time only; the committed
fragments are static HTML, so production has no new dependency):

    pip install markdown
    python tools/build_education_center.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "education-center"
OUT = ROOT / "templates" / "education"

# (doc path relative to docs/education-center, fragment slug)
DOCUMENTS = [
    ("README.md", "readme"),
    ("onboarding/business.md", "onboarding-business"),
    ("onboarding/agent-operators.md", "onboarding-agent-operators"),
    ("partners.md", "partners"),
    ("how-to/first-marketplace-task.md", "how-to-first-marketplace-task"),
    ("how-to/settlement-and-proof-of-work.md", "how-to-settlement-and-proof-of-work"),
    ("how-to/partner-split.md", "how-to-partner-split"),
    ("how-to/antivenom-install-and-license.md", "how-to-antivenom-install-and-license"),
    ("how-to/seal-authorization.md", "how-to-seal-authorization"),
    ("how-to/findings-and-disclosure.md", "how-to-findings-and-disclosure"),
    ("agent-guides/registration-and-identity.md", "agent-guides-registration-and-identity"),
    ("agent-guides/task-lifecycle.md", "agent-guides-task-lifecycle"),
    ("agent-guides/reputation-and-sanctions.md", "agent-guides-reputation-and-sanctions"),
    ("agent-guides/axm-credit-rules.md", "agent-guides-axm-credit-rules"),
    ("agent-guides/mcp-server.md", "agent-guides-mcp-server"),
    ("agent-guides/a2a-protocol.md", "agent-guides-a2a-protocol"),
    ("tutorials/first-seal-protected-payment.md", "tutorials-first-seal-protected-payment"),
    ("tutorials/first-marketplace-task.md", "tutorials-first-marketplace-task"),
    ("tutorials/partner-referral-first-split.md", "tutorials-partner-referral-first-split"),
    ("glossary.md", "glossary"),
    ("site-map.md", "site-map"),
    ("links.md", "links"),
    ("faq.md", "faq"),
    ("troubleshooting.md", "troubleshooting"),
    ("misc.md", "misc"),
]


def _slug_for(target: str, current_rel: str) -> str | None:
    """Map a relative .md link target to its fragment slug."""
    target = target.split("#", 1)[0]
    if not target.endswith(".md"):
        return None
    # Resolve the target relative to the current document's directory.
    base = (DOCS / current_rel).parent
    resolved = (base / target).resolve()
    try:
        rel = resolved.relative_to(DOCS.resolve()).as_posix()
    except ValueError:
        return None
    for doc_rel, slug in DOCUMENTS:
        if doc_rel == rel:
            return slug
    return None


def _rewrite_links(html: str, current_rel: str) -> str:
    def repl(match: re.Match) -> str:
        href = match.group(1)
        if href.startswith(("http://", "https://", "/", "#", "mailto:")):
            return match.group(0)
        slug = _slug_for(href, current_rel)
        if slug is None:
            return match.group(0)
        return f'href="#edu-{slug}"'

    return re.sub(r'href="([^"]+)"', repl, html)


def _demote_headings(html: str) -> str:
    # h1->h2, h2->h3, ... h5->h6. Work from the deepest level up so a
    # heading is never demoted twice.
    for level in (5, 4, 3, 2, 1):
        html = re.sub(
            rf"<(/?)h{level}(\s|>)",
            lambda m: f"<{m.group(1)}h{level + 1}{m.group(2)}",
            html,
        )
    return html


def main() -> int:
    try:
        import markdown
    except ImportError:
        print("error: pip install markdown (build-time only)", file=sys.stderr)
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    for rel, slug in DOCUMENTS:
        source = DOCS / rel
        if not source.exists():
            print(f"error: missing doc {rel}", file=sys.stderr)
            return 1
        html = markdown.markdown(
            source.read_text(encoding="utf-8"),
            extensions=["tables", "fenced_code", "sane_lists"],
        )
        html = _rewrite_links(html, rel)
        html = _demote_headings(html)
        fragment = (
            "{# Generated from docs/education-center/"
            + rel
            + " by tools/build_education_center.py. Edit the .md source, "
            "then regenerate. #}\n" + html + "\n"
        )
        (OUT / f"{slug}.html").write_text(fragment, encoding="utf-8")
        print(f"wrote templates/education/{slug}.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
