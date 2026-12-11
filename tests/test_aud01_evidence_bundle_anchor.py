"""W-243 regression tests: AUD-01 evidence bundle external anchoring.

Reproduces the red-team PoC: verify() must not accept a bundle whose
manifest was rewritten by its holder. Deleting an exhibit (and its
manifest entry) or replacing exhibit bytes — with all self-consistent
hashes recomputed — must FAIL once an external anchor exists.
"""
import importlib.util
import json
from argparse import Namespace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "PRODUCTS" / "AUD-01" / "evidence_bundle.py"


def load_module():
    spec = importlib.util.spec_from_file_location("evidence_bundle", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_bundle(tmp_path, mod):
    eng = tmp_path / "engagement"
    eng.mkdir()
    (eng / "alpha.txt").write_text("alpha evidence\n", encoding="utf-8")
    (eng / "bravo.txt").write_text("bravo evidence\n", encoding="utf-8")
    (eng / "charlie.txt").write_text("charlie evidence\n", encoding="utf-8")
    bundle = tmp_path / "bundle-ENG-1"
    args = Namespace(
        engagement_dir=str(eng), engagement_id="ENG-1", client="Client",
        agent_identifier="agent-1", window_start="2026-12-01T00:00:00Z",
        window_end="2026-12-02T00:00:00Z", actor="auditor", out=str(bundle),
    )
    assert mod.build(args) == 0
    return bundle


def verify(mod, bundle):
    return mod.verify(Namespace(bundle=str(bundle)))


def rewrite_manifest(mod, bundle, mutate):
    path = bundle / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    mutate(manifest)
    manifest["bundle_hash"] = mod.bundle_hash(manifest["artifacts"])
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def test_baseline_bundle_verifies_ok(tmp_path):
    mod = load_module()
    bundle = build_bundle(tmp_path, mod)
    assert verify(mod, bundle) == 0


def test_delete_exhibit_and_manifest_entry_fails(tmp_path):
    """W-243 PoC B2: deletion + recomputed bundle_hash must FAIL."""
    mod = load_module()
    bundle = build_bundle(tmp_path, mod)

    def drop_ex002(manifest):
        victim = next(a for a in manifest["artifacts"]
                      if a["exhibit_id"] == "EX-002")
        (bundle / victim["path"]).unlink()
        manifest["artifacts"] = [a for a in manifest["artifacts"]
                                 if a["exhibit_id"] != "EX-002"]

    rewrite_manifest(mod, bundle, drop_ex002)
    assert verify(mod, bundle) != 0


def test_replace_exhibit_bytes_and_rewrite_hashes_fails(tmp_path):
    """W-243 PoC B3: replaced bytes + rewritten sha/size must FAIL."""
    mod = load_module()
    bundle = build_bundle(tmp_path, mod)

    def tamper_ex001(manifest):
        entry = next(a for a in manifest["artifacts"]
                     if a["exhibit_id"] == "EX-001")
        target = bundle / entry["path"]
        target.write_bytes(b"TAMPERED EVIDENCE")
        entry["sha256"] = mod.sha256_file(target)
        entry["size_bytes"] = target.stat().st_size

    rewrite_manifest(mod, bundle, tamper_ex001)
    assert verify(mod, bundle) != 0


def test_missing_anchor_fails_closed(tmp_path):
    mod = load_module()
    bundle = build_bundle(tmp_path, mod)
    anchor = Path(str(bundle) + ".anchor.json")
    if anchor.exists():
        anchor.unlink()
    assert verify(mod, bundle) != 0


def test_anchor_inside_bundle_does_not_substitute(tmp_path):
    """An anchor copy placed inside the bundle dir must not be trusted
    when the external anchor is absent."""
    mod = load_module()
    bundle = build_bundle(tmp_path, mod)
    anchor = Path(str(bundle) + ".anchor.json")
    assert anchor.exists(), "build must write an external anchor"
    (bundle / "anchor.json").write_text(
        anchor.read_text(encoding="utf-8"), encoding="utf-8")
    anchor.unlink()
    assert verify(mod, bundle) != 0
