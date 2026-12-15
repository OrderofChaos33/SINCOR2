"""Operator CLI for the revenue pipeline (leads + referral ledger).

Run on the server (Railway shell) or locally against the production data
directory::

    python -m sincor2.revenue_admin stats
    python -m sincor2.revenue_admin leads --kind sales_inquiry --limit 20
    python -m sincor2.revenue_admin link someone@company.com
    python -m sincor2.revenue_admin referral ABC234
    python -m sincor2.revenue_admin verify
    python -m sincor2.revenue_admin credit ABC234 3500 --ref INV-1029 --confirm
    python -m sincor2.revenue_admin approve ABC234 35000 --confirm
    python -m sincor2.revenue_admin pay ABC234 35000 --note "applied to INV-1050" --confirm
    python -m sincor2.revenue_admin block ABC234 --reason "self referral" --confirm
    python -m sincor2.revenue_admin pilot-offer --email buyer@x.io --ref INV-1029 --delivered 2026-12-15 --confirm

Money-moving steps (credit, approve, pay, block) require ``--confirm``:
there is no interactive prompt, so a typo can never approve a payout by
accident. ``credit`` records a *pending* reward; it does not pay
anything. ``pay`` records that a reward was applied to an invoice; the
actual payment is done by a human outside this tool.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import List, Optional

from sincor2 import revenue_pipeline as rp


def _out(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _need_confirm(args) -> bool:
    if not getattr(args, "confirm", False):
        print("Refusing: pass --confirm to make a ledger change.", file=sys.stderr)
        return False
    return True


def cmd_stats(_args) -> int:
    _out({**rp.stats(), "chain_intact": rp.verify_chain(), "policy": rp.reward_policy()})
    return 0


def cmd_leads(args) -> int:
    leads = rp.list_leads(args.limit, args.kind or None)
    for lead in leads:
        lead["email"] = rp.mask_email(lead["email"])
    _out({"count": len(leads), "leads": leads})
    return 0


CONSENTED_KINDS = ("referral_join", "scan_result")


def cmd_export(args) -> int:
    """CSV of consented contacts only (referral joins, scan captures)."""
    import csv
    import io

    rows = []
    for kind in CONSENTED_KINDS:
        for lead in rp.list_leads(10_000, kind):
            rows.append(lead)
    rows.sort(key=lambda r: r["ts"])
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["email", "kind", "name", "rating", "ref_code", "created_utc"])
    for lead in rows:
        writer.writerow([
            lead["email"], lead["kind"], lead["name"], lead["rating"], lead["ref_code"],
            datetime.fromtimestamp(lead["ts"], timezone.utc).strftime("%Y-%m-%d %H:%M"),
        ])
    data = out.getvalue()
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="") as fh:
            fh.write(data)
        print(f"wrote {len(rows)} contacts to {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(data)
    return 0


def cmd_link(args) -> int:
    ref, err = rp.create_referral(args.email)
    if err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    _out(ref)
    return 0


def cmd_referral(args) -> int:
    ref = rp.get_referral(args.code)
    if not ref:
        print("error: unknown referral", file=sys.stderr)
        return 2
    ref["owner_email"] = rp.mask_email(ref["owner_email"])
    _out(ref)
    return 0


def cmd_verify(_args) -> int:
    ok = rp.verify_chain()
    _out({"chain_intact": ok})
    return 0 if ok else 1


def _cents(raw: str) -> int:
    try:
        return int(round(float(raw) * 100))
    except ValueError:
        raise SystemExit(f"bad amount: {raw!r}")


def cmd_credit(args) -> int:
    if not _need_confirm(args):
        return 3
    out = rp.credit_engagement(args.code, _cents(args.amount_usd), payment_ref=args.ref or "")
    out["note"] = "pending founder approval; run `approve` then `pay`"
    _out(out)
    return 0


def cmd_approve(args) -> int:
    if not _need_confirm(args):
        return 3
    ok = rp.mark_reward(args.code, "reward_approved", _cents(args.amount_usd), args.note or "")
    _out({"ok": ok})
    return 0 if ok else 2


def cmd_pay(args) -> int:
    if not _need_confirm(args):
        return 3
    ok = rp.mark_reward(args.code, "reward_paid", _cents(args.amount_usd), args.note or "")
    _out({"ok": ok})
    return 0 if ok else 2


def cmd_block(args) -> int:
    if not _need_confirm(args):
        return 3
    ok = rp.mark_reward(args.code, "blocked", 0, args.reason or "")
    _out({"ok": ok})
    return 0 if ok else 2


def cmd_pilot_offer(args) -> int:
    """Send the Pilot -> Flagship credit offer to a delivered Pilot customer."""
    if not _need_confirm(args):
        return 2
    if not rp.valid_email(args.email):
        print("error: invalid email", file=sys.stderr)
        return 2
    delivered = args.delivered or datetime.now(timezone.utc).date().isoformat()
    deadline = rp.credit_deadline(delivered)
    if not deadline:
        print("error: --delivered must be YYYY-MM-DD", file=sys.stderr)
        return 2
    if not (args.ref or "").strip():
        print("error: --ref (invoice or payment reference) is required", file=sys.stderr)
        return 2
    from sincor2 import lead_notify

    result = lead_notify.send_flagship_offer(args.email, args.ref.strip(), delivered, deadline)
    _out({
        "email": rp.mask_email(args.email), "pilot_ref": args.ref, "delivered": delivered,
        "credit_deadline": deadline, "credit_usd": rp.pilot_credit_cents() // 100,
        "balance_usd": rp.credit_balance_cents() // 100, "send": result,
    })
    return 0 if result.get("status") in ("sent", "skipped") else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sincor2.revenue_admin", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    sub.add_parser("verify").set_defaults(fn=cmd_verify)

    pl = sub.add_parser("leads")
    pl.add_argument("--kind", default="")
    pl.add_argument("--limit", type=int, default=25)
    pl.set_defaults(fn=cmd_leads)

    pe = sub.add_parser("export")
    pe.add_argument("--out", default="")
    pe.set_defaults(fn=cmd_export)

    pk = sub.add_parser("link")
    pk.add_argument("email")
    pk.set_defaults(fn=cmd_link)

    pr = sub.add_parser("referral")
    pr.add_argument("code")
    pr.set_defaults(fn=cmd_referral)

    pc = sub.add_parser("credit")
    pc.add_argument("code")
    pc.add_argument("amount_usd")
    pc.add_argument("--ref", default="")
    pc.add_argument("--confirm", action="store_true")
    pc.set_defaults(fn=cmd_credit)

    for name, fn in (("approve", cmd_approve), ("pay", cmd_pay)):
        pa = sub.add_parser(name)
        pa.add_argument("code")
        pa.add_argument("amount_usd")
        pa.add_argument("--note", default="")
        pa.add_argument("--confirm", action="store_true")
        pa.set_defaults(fn=fn)

    po = sub.add_parser("pilot-offer")
    po.add_argument("--email", required=True)
    po.add_argument("--ref", required=True)
    po.add_argument("--delivered", default="")
    po.add_argument("--confirm", action="store_true")
    po.set_defaults(fn=cmd_pilot_offer)

    pb = sub.add_parser("block")
    pb.add_argument("code")
    pb.add_argument("--reason", default="")
    pb.add_argument("--confirm", action="store_true")
    pb.set_defaults(fn=cmd_block)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
