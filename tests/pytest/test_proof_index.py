"""Proof index: aggregate counts + public tx hashes only, token gated."""
import sqlite3

from sincor2 import proof_index as pi

TOKEN = "ceo-test-token-0123456789abcdefghij"


def test_route_gated():
    from sincor2.mvp_app import app
    app.config["TESTING"] = True
    c = app.test_client()
    assert c.get("/ceo/wrong/index").status_code == 404


def test_sqlite_summary_counts_and_hashes_only(tmp_path, monkeypatch):
    db = tmp_path / "proof_verifications.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE proofs (id INTEGER, tx_hash TEXT, email TEXT)")
    h = "0x" + "ab" * 32
    conn.execute("INSERT INTO proofs VALUES(1,?, 'secret@x.com')", (h,))
    conn.execute("INSERT INTO proofs VALUES(2,'not-a-hash','secret@x.com')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path))
    out = pi.collect_index()
    s = out["sqlite"][0]
    assert s["rows"]["proofs"] == 2
    assert s["tx_hashes"] == [h]
    assert "secret@x.com" not in repr(out)


def test_test_inventory_positive():
    t = pi._tests()
    assert t["pytest_functions"] > 1000 and t["foundry_test_functions"] >= 0
