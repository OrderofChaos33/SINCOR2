#!/usr/bin/env python3
"""AUD-01 evidence bundle builder and verifier.

Builds a bundle directory from an engagement folder per EVIDENCE-BUNDLE.md:
copies each exhibit into artifacts/ as EX-NNN-<name>, hashes every file
with SHA-256, and writes manifest.json with the artifact list, the
chain-of-custody log, the redaction log, and the bundle hash.

The engagement folder may hold two optional sidecar files:
  redactions.json  a JSON array of redaction_log entries
  custody.json     a JSON array of extra chain_of_custody entries

Verify mode recomputes all hashes and exits nonzero on any mismatch.
It also requires an external anchor record (see EVIDENCE-BUNDLE.md):
build writes <bundle>.anchor.json NEXT TO the bundle directory, never
inside it, holding a SHA-256 commitment over the bundle identifier,
exhibit count, bundle hash, head exhibit hash, any previous anchor
commitment, and the UTC anchor time (L-16 section 2.2, adapted to a
bundle). Verify fails closed when the anchor is missing, unreadable,
or mismatched: a bundle holder who rewrites the manifest and
recomputes its self-consistent hashes cannot also rewrite the
externally recorded commitment. Anchoring does not prove an exhibit
was true when collected or that nothing was omitted before anchoring.

Stdlib only. Usage:
  evidence_bundle.py build --engagement-dir DIR --engagement-id ID
      --client NAME --agent-identifier ID --window-start ISO
      --window-end ISO --actor NAME --out DIR
      [--anchor PATH | --anchors-dir DIR] [--previous-anchor PATH]
  evidence_bundle.py verify --bundle DIR
      [--anchor PATH | --anchors-dir DIR]
"""

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "1.0"
ANCHOR_SCHEMA_VERSION = "1.0"
SKU = "AUD-01"
SIDECARS = {"redactions.json", "custody.json", "manifest.json"}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def bundle_hash(artifacts: list) -> str:
    lines = "".join(
        f"{a['exhibit_id']}:{a['sha256']}\n"
        for a in sorted(artifacts, key=lambda a: a["exhibit_id"])
    )
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def head_exhibit_hash(artifacts: list) -> str:
    if not artifacts:
        return ""
    return sorted(artifacts, key=lambda a: a["exhibit_id"])[-1]["sha256"]


def compute_anchor_commitment(engagement_id: str, exhibit_count: int,
                              bundle_hash_value: str, head_hash: str,
                              previous_commitment: str,
                              anchored_at_utc: str) -> str:
    """SHA-256 over the canonical (sorted-key, compact) JSON encoding
    of the anchor fields. Only hashes, counts, and identifiers are
    committed — no exhibit content."""
    canonical = json.dumps({
        "anchored_at_utc": anchored_at_utc,
        "bundle_hash": bundle_hash_value,
        "bundle_id": engagement_id,
        "exhibit_count": exhibit_count,
        "head_exhibit_hash": head_hash,
        "previous_anchor_commitment": previous_commitment or "",
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def default_anchor_path(bundle: Path) -> Path:
    return Path(f"{bundle}.anchor.json")


def resolve_anchor_path(bundle: Path, args) -> Path:
    explicit = getattr(args, "anchor", None)
    if explicit:
        p = Path(explicit)
        return p / f"{bundle.name}.anchor.json" if p.is_dir() else p
    anchors_dir = getattr(args, "anchors_dir", None)
    if anchors_dir:
        return Path(anchors_dir) / f"{bundle.name}.anchor.json"
    return default_anchor_path(bundle)


def anchor_inside_bundle(bundle: Path, anchor: Path) -> bool:
    return bundle.resolve() in anchor.resolve().parents


def load_previous_commitment(args) -> str:
    previous = getattr(args, "previous_anchor", None)
    if not previous:
        return ""
    record = json.loads(Path(previous).read_text(encoding="utf-8"))
    commitment = record.get("commitment")
    if not isinstance(commitment, str) or not commitment:
        raise ValueError(f"previous anchor has no commitment: {previous}")
    return commitment


def load_sidecar(folder: Path, name: str) -> list:
    path = folder / name
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise SystemExit(f"{name} must contain a JSON array")
    return data


def build(args) -> int:
    src = Path(args.engagement_dir)
    if not src.is_dir():
        print(f"engagement dir not found: {src}", file=sys.stderr)
        return 2
    out = Path(args.out)
    artifacts_dir = out / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    files = sorted(
        p for p in src.iterdir() if p.is_file() and p.name not in SIDECARS
    )
    if not files:
        print("no exhibit files found in engagement dir", file=sys.stderr)
        return 2

    built_at = now_iso()
    artifacts = []
    custody = [{
        "timestamp": built_at,
        "actor": args.actor,
        "action": "bundled",
        "detail": f"{len(files)} exhibits copied from {src}",
    }]
    custody.extend(load_sidecar(src, "custody.json"))

    for i, f in enumerate(files, start=1):
        exhibit_id = f"EX-{i:03d}"
        dest_name = f"{exhibit_id}-{f.name}"
        dest = artifacts_dir / dest_name
        shutil.copy2(f, dest)
        artifacts.append({
            "exhibit_id": exhibit_id,
            "path": f"artifacts/{dest_name}",
            "source_name": f.name,
            "sha256": sha256_file(dest),
            "size_bytes": dest.stat().st_size,
            "collected_at": built_at,
            "collected_by": args.actor,
            "description": "",
        })

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "engagement_id": args.engagement_id,
        "sku": SKU,
        "created_at": built_at,
        "created_by": args.actor,
        "client": args.client,
        "agent_identifier": args.agent_identifier,
        "scope_window": {"start": args.window_start, "end": args.window_end},
        "artifacts": artifacts,
        "chain_of_custody": custody,
        "redaction_log": load_sidecar(src, "redactions.json"),
    }
    manifest["bundle_hash"] = bundle_hash(artifacts)
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    anchor_path = resolve_anchor_path(out, args)
    if anchor_inside_bundle(out, anchor_path):
        print(f"anchor must live outside the bundle directory: "
              f"{anchor_path}", file=sys.stderr)
        return 2
    try:
        previous_commitment = load_previous_commitment(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"previous anchor unreadable: {exc}", file=sys.stderr)
        return 2
    head_hash = head_exhibit_hash(artifacts)
    commitment = compute_anchor_commitment(
        args.engagement_id, len(artifacts), manifest["bundle_hash"],
        head_hash, previous_commitment, built_at,
    )
    anchor = {
        "anchor_schema_version": ANCHOR_SCHEMA_VERSION,
        "engagement_id": args.engagement_id,
        "exhibit_count": len(artifacts),
        "bundle_hash": manifest["bundle_hash"],
        "head_exhibit_hash": head_hash,
        "previous_anchor_commitment": previous_commitment,
        "anchored_at_utc": built_at,
        "commitment": commitment,
    }
    anchor_path.parent.mkdir(parents=True, exist_ok=True)
    anchor_path.write_text(
        json.dumps(anchor, indent=2) + "\n", encoding="utf-8"
    )
    print(f"bundle built: {out}")
    print(f"exhibits: {len(artifacts)}")
    print(f"bundle_hash: {manifest['bundle_hash']}")
    print(f"anchor: {anchor_path}")
    print(f"anchor_commitment: {commitment}")
    return 0


def check_anchor(bundle: Path, manifest: dict, computed_bundle_hash: str,
                 args) -> list:
    """Deciding verification layer. Fails closed: any problem with the
    external anchor is an error, never a pass."""
    anchor_path = resolve_anchor_path(bundle, args)
    if anchor_inside_bundle(bundle, anchor_path):
        return [f"anchor path is inside the bundle directory and cannot "
                f"be trusted: {anchor_path}"]
    try:
        anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [f"anchor missing: {anchor_path} (verification fails "
                f"closed without an external anchor)"]
    except (OSError, json.JSONDecodeError) as exc:
        return [f"anchor unreadable: {anchor_path}: {exc}"]
    if not isinstance(anchor, dict):
        return [f"anchor is not a JSON object: {anchor_path}"]
    required = ("engagement_id", "exhibit_count", "bundle_hash",
                "head_exhibit_hash", "previous_anchor_commitment",
                "anchored_at_utc", "commitment")
    missing = [k for k in required if k not in anchor]
    if missing:
        return [f"anchor missing fields: {', '.join(missing)}"]

    artifacts = manifest.get("artifacts", [])
    errors = []
    if anchor["engagement_id"] != manifest.get("engagement_id"):
        errors.append("anchor engagement_id mismatch "
                      f"(anchor {anchor['engagement_id']}, manifest "
                      f"{manifest.get('engagement_id')})")
    if anchor["exhibit_count"] != len(artifacts):
        errors.append(f"anchor exhibit_count mismatch (anchor "
                      f"{anchor['exhibit_count']}, bundle {len(artifacts)})")
    if anchor["bundle_hash"] != computed_bundle_hash:
        errors.append("anchor bundle_hash mismatch (bundle as presented "
                      "does not match the anchored bundle_hash)")
    head = head_exhibit_hash(artifacts)
    if anchor["head_exhibit_hash"] != head:
        errors.append("anchor head_exhibit_hash mismatch")
    recomputed = compute_anchor_commitment(
        manifest.get("engagement_id"), len(artifacts),
        computed_bundle_hash, head,
        anchor["previous_anchor_commitment"], anchor["anchored_at_utc"],
    )
    if recomputed != anchor["commitment"]:
        errors.append("anchor commitment mismatch (recomputed "
                      f"{recomputed}, anchored {anchor['commitment']})")
    return errors


def verify(args) -> int:
    bundle = Path(args.bundle)
    manifest_path = bundle / "manifest.json"
    if not manifest_path.exists():
        print(f"manifest not found: {manifest_path}", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors = []
    for a in manifest.get("artifacts", []):
        p = bundle / a["path"]
        if not p.exists():
            errors.append(f"{a['exhibit_id']}: file missing ({a['path']})")
            continue
        actual = sha256_file(p)
        if actual != a["sha256"]:
            errors.append(
                f"{a['exhibit_id']}: sha256 mismatch "
                f"(manifest {a['sha256']}, actual {actual})"
            )
        if p.stat().st_size != a["size_bytes"]:
            errors.append(f"{a['exhibit_id']}: size mismatch")
    expected = bundle_hash(manifest.get("artifacts", []))
    if expected != manifest.get("bundle_hash"):
        errors.append(
            f"bundle_hash mismatch (manifest {manifest.get('bundle_hash')}, "
            f"computed {expected})"
        )
    errors.extend(check_anchor(bundle, manifest, expected, args))
    if errors:
        print("VERIFY FAILED")
        for e in errors:
            print(f"  - {e}")
        return 1
    print(f"VERIFY OK: {len(manifest.get('artifacts', []))} exhibits, "
          f"bundle_hash {manifest['bundle_hash']}, external anchor verified")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.add_argument("--engagement-dir", required=True)
    b.add_argument("--engagement-id", required=True)
    b.add_argument("--client", required=True)
    b.add_argument("--agent-identifier", required=True)
    b.add_argument("--window-start", required=True)
    b.add_argument("--window-end", required=True)
    b.add_argument("--actor", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--anchor", default=None,
                   help="anchor file path (or directory) outside the "
                        "bundle; default <out>.anchor.json alongside it")
    b.add_argument("--anchors-dir", default=None,
                   help="directory holding anchor files, named "
                        "<bundle>.anchor.json")
    b.add_argument("--previous-anchor", default=None,
                   help="previous bundle's anchor file, to chain this "
                        "bundle's commitment to it")
    b.set_defaults(fn=build)

    v = sub.add_parser("verify")
    v.add_argument("--bundle", required=True)
    v.add_argument("--anchor", default=None,
                   help="anchor file path (or directory) outside the "
                        "bundle; default <bundle>.anchor.json alongside it")
    v.add_argument("--anchors-dir", default=None,
                   help="directory holding anchor files, named "
                        "<bundle>.anchor.json")
    v.set_defaults(fn=verify)

    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
