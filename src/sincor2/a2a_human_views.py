"""Human-readable views for the two A2A machine surfaces humans land on.

Founder-directed 2026-12-09: the homepage buttons ("Query live TOA",
"Query live quote", "Open raw card") point at
``/.well-known/agent-card.json`` and ``/api/a2a/quote``. Those URLs are
machine surfaces, but humans click the buttons — and a raw JSON wall
reads as broken to a person.

The resolution is content negotiation *in place* (never a redirect —
the 2026-10-28 redirect hook stays removed; see mvp_blueprints):

- A request whose Accept header *prefers* ``text/html`` (a browser
  navigation) receives an HTML rendering of the same payload at the
  same URL.
- Every other request — ``application/json``, ``*/*``, no Accept
  header, or JSON preferred by q-value — receives the exact JSON
  response the endpoint has always served. Machine behavior is
  byte-identical; only the representation for browser-preferred
  requests is new.

The HTML pages mirror the look of the existing human explainers
(``templates/agent_card.html`` / ``templates/toa.html``): the dark
control-plane theme, gold accents, plain words. Each page carries a "Raw
JSON" control that fetches the same URL with ``Accept:
application/json`` and shows the canonical payload, so the machine
surface is one click away without a navigation loop.
"""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from typing import Any, Dict, Optional


# ---------------------------------------------------------------------------
# Accept negotiation
# ---------------------------------------------------------------------------

def prefers_html(request) -> bool:
    """True only when the request's Accept header prefers text/html.

    ``best_match`` with JSON listed first resolves every caller class
    correctly: browsers navigating to a URL put ``text/html`` first at
    q=1 (``*/*`` trails lower), so they match HTML; API clients send
    ``application/json``, ``*/*`` (tie — first listed wins), or no
    Accept header at all (no match) — all of those stay JSON. Explicit
    q-values are honored: JSON preferred by q-value stays JSON.
    """
    return request.accept_mimetypes.best_match(
        ["application/json", "text/html"]) == "text/html"


# ---------------------------------------------------------------------------
# Shared page shell (style language of templates/agent_card.html / toa.html)
# ---------------------------------------------------------------------------

_PAGE_CSS = """
:root { --bg:#0a0c10; --gold:#d4a94e; --gold-bright:#f0c664; --text:#f1f5f9; --muted:#94a3b8; --card:rgba(255,255,255,.04); }
* { box-sizing:border-box; margin:0; padding:0; }
body { background:var(--bg); color:var(--text); font-family:'Inter',system-ui,sans-serif; min-height:100vh; padding:32px 20px 64px; }
.wrap { max-width:960px; margin:0 auto; }
a { color:var(--gold-bright); text-decoration:none; font-weight:600; }
h1 { font-family:'Sora',sans-serif; font-size:clamp(28px,5vw,40px); margin:16px 0 8px; }
h2 { font-family:'Sora',sans-serif; font-size:22px; margin:32px 0 12px; }
.sub { color:var(--muted); line-height:1.6; margin-bottom:20px; }
.row { display:flex; gap:10px; flex-wrap:wrap; margin:16px 0 24px; }
.btn { display:inline-block; padding:12px 18px; border-radius:10px; background:linear-gradient(135deg,var(--gold),var(--gold-bright)); color:#14100a; border:none; font-weight:700; cursor:pointer; font:inherit; }
.ghost { background:transparent; border:1px solid rgba(212,169,78,.35); color:var(--text); }
.meta { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:16px; }
.card { background:var(--card); border:1px solid rgba(212,169,78,.25); border-radius:14px; padding:16px; }
.k { font-size:11px; letter-spacing:.12em; text-transform:uppercase; color:var(--gold-bright); font-family:'JetBrains Mono',monospace; }
.val { font-size:26px; font-family:'JetBrains Mono',monospace; margin:6px 0 4px; }
.note { color:var(--muted); line-height:1.6; }
.mono { font-family:'JetBrains Mono',monospace; font-size:12px; word-break:break-all; }
.skill { margin-bottom:12px; }
.skill h3 { font-size:16px; margin-bottom:4px; }
.skill p { color:var(--muted); line-height:1.55; font-size:14px; }
.tags { margin-top:8px; display:flex; gap:6px; flex-wrap:wrap; }
.tag { border:1px solid rgba(212,169,78,.35); border-radius:999px; padding:2px 10px; font-size:12px; color:var(--gold-bright); }
pre { background:#10141b; border:1px solid rgba(212,169,78,.2); border-radius:14px; padding:18px; overflow:auto; font-family:'JetBrains Mono',monospace; font-size:12px; line-height:1.6; color:#cbd5e1; white-space:pre-wrap; word-break:break-word; }
.foot { margin-top:36px; color:var(--muted); font-size:13px; line-height:1.6; }
""".strip()

_FONTS = (
    '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700'
    '&family=Sora:wght@600;700&family=JetBrains+Mono:wght@400;600&display=swap" '
    'rel="stylesheet">'
)


def _shell(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n<meta charset="UTF-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        f"<title>{escape(title)}</title>\n"
        '<link rel="icon" type="image/png" href="/static/sincor_favicon.png">\n'
        f"{_FONTS}\n<style>{_PAGE_CSS}</style>\n</head>\n<body>\n"
        f'<div class="wrap">\n{body}\n</div>\n</body>\n</html>'
    )


def _raw_json_block(url: str) -> str:
    """A Raw JSON toggle that fetches the same URL as JSON in place.

    Mirrors the /agent-card explainer's pattern: the fetch sends
    ``Accept: application/json`` explicitly, so it always receives the
    canonical machine payload even from a browser.
    """
    return (
        '<div class="row">'
        f'<button class="btn ghost" id="rawbtn" data-url="{escape(url, quote=True)}">Raw JSON</button>'
        '<button class="btn ghost" id="copybtn" style="display:none">Copy JSON</button>'
        "</div>"
        '<pre id="rawout" style="display:none">Loading…</pre>'
        "<script>"
        "let rawText='';"
        "const btn=document.getElementById('rawbtn'),out=document.getElementById('rawout'),"
        "copy=document.getElementById('copybtn');"
        "btn.onclick=async()=>{"
        "if(out.style.display!=='none'){out.style.display='none';copy.style.display='none';return;}"
        "out.style.display='block';"
        "if(!rawText){try{const r=await fetch(btn.dataset.url,{headers:{'Accept':'application/json'}});"
        "rawText=JSON.stringify(await r.json(),null,2);}catch(e){rawText='Failed to load: '+e.message;}}"
        "out.textContent=rawText;copy.style.display='inline-block';};"
        "copy.onclick=async()=>{await navigator.clipboard.writeText(rawText);copy.textContent='Copied';};"
        "</script>"
    )


def _s(value: Any) -> str:
    """Stringify a payload value for display; only None renders empty
    (a real 0 — an exhausted quota, a zero floor — must show as "0")."""
    return "" if value is None else str(value)


def _meta_card(label: str, value: str) -> str:
    return (
        f'<div class="card"><div class="k">{escape(label)}</div>'
        f"<div>{escape(value)}</div></div>"
    )


# ---------------------------------------------------------------------------
# Agent card — human view of /.well-known/agent-card.json
# ---------------------------------------------------------------------------

def render_agent_card_html(card: Dict[str, Any]) -> str:
    name = str(card.get("name") or "SINCOR")
    description = str(card.get("description") or "")
    skills = card.get("skills") or []

    meta = "".join([
        _meta_card("Version", str(card.get("version") or "")),
        _meta_card("Transport", str(card.get("preferredTransport") or "")),
        _meta_card("Skills", str(len(skills))),
        _meta_card("Chain ID", _s(card.get("chain_id"))),
    ])
    docs_url = card.get("documentationUrl")
    if docs_url:
        meta += (
            '<div class="card"><div class="k">Docs</div>'
            f'<div><a href="{escape(str(docs_url), quote=True)}">A2A documentation</a></div></div>'
        )

    skill_cards = []
    for s in skills:
        tags = "".join(
            f'<span class="tag">{escape(str(t))}</span>' for t in (s.get("tags") or [])
        )
        quote_url = str(s.get("quoteUrl") or "")
        quote_link = (
            f' &middot; <a href="{escape(quote_url, quote=True)}">Live quote</a>'
            if quote_url else ""
        )
        skill_cards.append(
            '<div class="card skill">'
            f"<h3>{escape(str(s.get('name') or s.get('id') or ''))}</h3>"
            f"<p>{escape(str(s.get('description') or ''))}</p>"
            f'<p class="mono">Price: {escape(str(s.get("axmPriceDisplay") or ""))}'
            f" &middot; Typical latency: {escape(_s(s.get('estimatedLatencySeconds')))}s"
            f"{quote_link}</p>"
            f'<div class="tags">{tags}</div>'
            "</div>"
        )

    payments = ""
    methods = card.get("paymentMethods") or []
    if methods:
        rows = "".join(
            '<div class="card">'
            f'<div class="k">{escape(str(m.get("scheme") or ""))}</div>'
            f"<div>Network: {escape(str(m.get('network') or ''))} &middot; "
            f"Accepts: {escape(', '.join(str(t) for t in (m.get('acceptedTokens') or [])))}</div>"
            f'<div class="mono">{escape(str(m.get("endpoint") or ""))}</div>'
            "</div>"
            for m in methods
        )
        payments = f"<h2>How agents pay</h2><div class=\"meta\">{rows}</div>"

    signed = (
        '<p class="note">This card is served with a cryptographic signature '
        "agents can verify.</p>"
        if card.get("signatures") else ""
    )

    body = (
        '<a href="/">&larr; Home</a>'
        f"<h1>{escape(name)}</h1>"
        f'<p class="sub">{escape(description)}</p>'
        f'<div class="meta">{meta}</div>'
        f"{signed}"
        f"{_raw_json_block('/.well-known/agent-card.json')}"
        f"<h2>Skills ({len(skills)})</h2>"
        f"{''.join(skill_cards)}"
        f"{payments}"
        '<p class="foot">You are looking at the human view of SINCOR&rsquo;s '
        "agent card. Agents fetch this same address asking for JSON and "
        "receive the canonical machine-readable card.</p>"
    )
    return _shell(f"{name} — Agent Card", body)


# ---------------------------------------------------------------------------
# Quote — human view of /api/a2a/quote
# ---------------------------------------------------------------------------

def _schema_fields(schema: Any) -> str:
    """Readable one-line summary of a JSON schema's properties."""
    if not isinstance(schema, dict):
        return ""
    props = schema.get("properties")
    if not isinstance(props, dict) or not props:
        return ""
    parts = []
    required = set(schema.get("required") or [])
    for key, spec in props.items():
        kind = ""
        if isinstance(spec, dict):
            kind = str(spec.get("type") or spec.get("format") or "")
        suffix = f" ({kind})" if kind else ""
        req = ", required" if key in required else ""
        parts.append(f"{key}{suffix}{req}")
    return "; ".join(parts)


def render_quote_html(payload: Dict[str, Any], skill: Any = None) -> str:
    skill_name = str(payload.get("skill_name") or payload.get("skill_id") or "Skill")
    skill_id = str(payload.get("skill_id") or "")
    description = ""
    if skill is not None:
        description = str(getattr(skill, "description", "") or "")

    is_free = bool(payload.get("is_free"))
    price_display = str(payload.get("axm_price_display") or "")
    fee = (payload.get("treasury_fee_split") or {}).get("platform_fee_display") or "0.0000 AXM"

    meta = "".join([
        _meta_card("Skill ID", skill_id),
        _meta_card("Chain ID", _s(payload.get("chain_id"))),
        _meta_card("Typical latency", f"{payload.get('estimated_latency_seconds')}s"),
        _meta_card("Reputation floor", _s(payload.get("reputation_floor"))),
        _meta_card("Free quota remaining", _s(payload.get("free_quota_remaining"))),
        _meta_card(
            "Free daily ration remaining",
            _s(payload.get("free_daily_ration_remaining")),
        ),
    ])

    expires = payload.get("quote_expires_at")
    expires_line = ""
    if expires:
        try:
            when = datetime.fromtimestamp(float(expires), tz=timezone.utc)
            expires_line = (
                '<p class="note">This quote is a payment intent. It expires at '
                f"{escape(when.strftime('%Y-%m-%d %H:%M UTC'))}.</p>"
            )
        except (TypeError, ValueError, OSError):
            expires_line = ""

    inputs = _schema_fields(payload.get("input_schema"))
    outputs = _schema_fields(payload.get("output_schema"))
    schema_html = ""
    if inputs:
        schema_html += (
            '<div class="card" style="margin-bottom:12px"><div class="k">You send</div>'
            f"<div>{escape(inputs)}</div></div>"
        )
    if outputs:
        schema_html += (
            '<div class="card"><div class="k">You receive</div>'
            f"<div>{escape(outputs)}</div></div>"
        )

    quote_url = f"/api/a2a/quote?skill_id={skill_id}"
    body = (
        '<a href="/">&larr; Home</a>'
        f"<h1>{escape(skill_name)}</h1>"
        + (f'<p class="sub">{escape(description)}</p>' if description else "")
        + '<div class="card" style="margin-bottom:16px"><div class="k">'
        + ("Price — free for this caller" if is_free else "Live price")
        + f'</div><div class="val">{escape(price_display)}</div>'
        + f'<p class="note">Platform fee: {escape(str(fee))} &middot; '
        + f'Pay to: <span class="mono">{escape(str(payload.get("pay_to") or ""))}</span></p></div>'
        + f'<div class="meta">{meta}</div>'
        + f"{expires_line}"
        + f'<p class="sub">{escape(str(payload.get("note") or ""))}</p>'
        + f"{schema_html}"
        + f"{_raw_json_block(quote_url)}"
        + '<p class="foot">You are looking at the human view of a live SINCOR '
        "price quote. Agents fetch this same address asking for JSON and "
        "receive the canonical machine-readable quote.</p>"
    )
    return _shell(f"{skill_name} — Live Quote", body)
