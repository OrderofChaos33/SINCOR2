"""Tests for the Court-voice humanizer gate (scripts/humanize_check.py)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location(
        "humanize_check", ROOT / "scripts" / "humanize_check.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_clean_email_passes(tmp_path):
    mod = _load()
    text = (
        "Hi Sam,\n\nSaw your launch notes from Tuesday. Nice work on the budget caps.\n\n"
        "Want a free scan of the config?\n\n---\nCourt Jansma\n"
    )
    p = tmp_path / "clean.txt"
    p.write_text(text, encoding="utf-8")
    assert mod.main([str(p)]) == 0
    assert mod.check_text(text) == []


def test_em_dash_and_negation_fail(tmp_path, capsys):
    mod = _load()
    text = "Hi Sam,\n\nWe help agents pay safely — not just big spenders.\n"
    p = tmp_path / "bad.txt"
    p.write_text(text, encoding="utf-8")
    assert mod.main([str(p)]) == 1
    out = capsys.readouterr().out
    assert "em dash" in out
    assert "not just" in out


def test_signature_block_is_ignored(tmp_path):
    mod = _load()
    text = "Hi Sam,\n\nShort note.\n---\nCourt Jansma, Founder and CEO\ncourt@getsincor.com\n"
    p = tmp_path / "sig.txt"
    p.write_text(text, encoding="utf-8")
    assert mod.main([str(p)]) == 0


def test_batch_flags_repeated_sentence(tmp_path, capsys):
    mod = _load()
    body = "\n\nThat is a lot of surface for one wallet to carry today.\n"
    (tmp_path / "a.txt").write_text("Hi." + body, encoding="utf-8")
    (tmp_path / "b.txt").write_text("Hello." + body, encoding="utf-8")
    assert mod.main(["--batch", str(tmp_path)]) == 1
    assert "REPEATED" in capsys.readouterr().out


def test_batch_allows_price_and_scan_lines(tmp_path):
    mod = _load()
    body = "Hi,\n\nVENOM Pilot is $3,500 one time and credited toward the $9,500 Flagship within 30 days.\n"
    (tmp_path / "a.txt").write_text(body, encoding="utf-8")
    (tmp_path / "b.txt").write_text(body, encoding="utf-8")
    assert mod.main(["--batch", str(tmp_path)]) == 0
