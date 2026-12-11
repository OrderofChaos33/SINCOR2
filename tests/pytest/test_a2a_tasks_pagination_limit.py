"""Regression: GET /v1/a2a/tasks paging with ``limit`` (Dec 11, 2026).

Live bug: ``?page=2&limit=5`` returned page 1's tasks and reported
``page: 1``. The handler treated the mere presence of ``limit`` as an
offset-mode selector and silently discarded ``page``: with ``limit``
but no ``offset`` the slice always started at 0, so any client paging
in the common ``page`` + ``limit`` spelling (limit = page size) could
never get past the first page. Verified live twice in the adoption
watch ("page 2 returns page 1 IDs at limit=5"; overlap 100 at
limit=100) and reproduced against the handler here.

Contract after the fix:
- ``limit`` alone sets the page size; ``page`` still selects the page.
- ``offset`` (when present) remains the explicit slice selector and
  wins over ``page``; the response reports the equivalent page.
- ``page``/``per_page`` behaviour is unchanged.
"""
from __future__ import annotations

import pytest
from flask import Flask

from sincor2.a2a_inbound import reset_fabric
from sincor2.a2a_inbound import register as register_inbound


@pytest.fixture
def board_client(tmp_path, monkeypatch):
    """Bare Flask app with the A2A blueprint mounted (same shape as
    test_task_board.board_client)."""
    reset_fabric()
    monkeypatch.setenv("SINCOR_A2A_TASKS_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setenv("SINCOR_BOUNTY_POOL_PATH", str(tmp_path / "pool.json"))
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-key")
    from sincor2.a2a_bounty_pool import reset_bounty_pool

    reset_bounty_pool(path=str(tmp_path / "pool.json"))
    app = Flask(__name__)
    register_inbound(app)
    app.config["TESTING"] = True
    client = app.test_client()
    # 12 boot seeds + 3 added = 15 open tasks, three full pages of 5.
    for skill, bounty in (("deal-scoring", 3.0), ("research-brief", 1.5),
                          ("cashflow-recovery", 9.0)):
        r = client.post("/v1/a2a/tasks",
                        json={"skill": skill, "bounty_axm": bounty})
        assert r.status_code == 201, r.get_json()
    return client


def _get(client, **params):
    body = client.get("/v1/a2a/tasks", query_string=params).get_json()
    assert body is not None
    return body


def _ids(body):
    return [t["task_id"] for t in body["tasks"]]


def test_page_plus_limit_pages_forward(board_client):
    """The reported bug: page=2&limit=5 must not return page 1."""
    p1 = _get(board_client, page=1, limit=5)
    p2 = _get(board_client, page=2, limit=5)
    p3 = _get(board_client, page=3, limit=5)
    assert (p1["page"], p2["page"], p3["page"]) == (1, 2, 3)
    assert p1["per_page"] == p2["per_page"] == p3["per_page"] == 5
    assert (p1["total"], p1["pages"]) == (15, 3)
    ids1, ids2, ids3 = _ids(p1), _ids(p2), _ids(p3)
    assert len(ids1) == len(ids2) == len(ids3) == 5
    assert not (set(ids1) & set(ids2))
    assert not (set(ids1) & set(ids3))
    assert not (set(ids2) & set(ids3))


def test_page_plus_limit_matches_page_per_page(board_client):
    """The two paging spellings must agree slice for slice, in order."""
    full = _ids(_get(board_client, per_page=100))
    assert len(full) == 15
    for page in (1, 2, 3):
        via_limit = _get(board_client, page=page, limit=5)
        via_per_page = _get(board_client, page=page, per_page=5)
        assert _ids(via_limit) == _ids(via_per_page)
        assert _ids(via_limit) == full[(page - 1) * 5: page * 5]


def test_limit_alone_is_first_page(board_client):
    """Back-compat: limit with no page is page 1 of that size."""
    body = _get(board_client, limit=5)
    assert body["page"] == 1
    assert _ids(body) == _ids(_get(board_client, page=1, per_page=5))


def test_limit_clamped_like_per_page(board_client):
    body = _get(board_client, page=1, limit=500)
    assert body["per_page"] == 100
    assert len(body["tasks"]) == 15


def test_page_beyond_end_with_limit(board_client):
    body = _get(board_client, page=99, limit=5)
    assert body["tasks"] == []
    assert body["page"] == 99
    assert (body["total"], body["pages"]) == (15, 3)


def test_offset_still_wins_over_page(board_client):
    """An explicit offset remains the slice selector (existing
    behaviour): offset=5&limit=5 is the second slice and reports
    page 2 even when page=1 is also supplied."""
    body = _get(board_client, offset=5, limit=5, page=1)
    assert body["page"] == 2
    assert _ids(body) == _ids(_get(board_client, page=2, per_page=5))
    body = _get(board_client, offset=0, limit=5)
    assert body["page"] == 1
    assert _ids(body) == _ids(_get(board_client, page=1, per_page=5))


def test_offset_without_limit_uses_per_page(board_client):
    body = _get(board_client, offset=10, per_page=5)
    assert body["per_page"] == 5
    assert body["page"] == 3
    assert _ids(body) == _ids(_get(board_client, page=3, per_page=5))


def test_limit_wins_over_per_page_and_page_still_selects(board_client):
    """per_page + limit together: limit sets the size, page selects."""
    body = _get(board_client, per_page=20, limit=5, page=2)
    assert body["per_page"] == 5
    assert body["page"] == 2
    assert _ids(body) == _ids(_get(board_client, page=2, per_page=5))


def test_non_aligned_and_negative_offset(board_client):
    full = _ids(_get(board_client, per_page=100))
    body = _get(board_client, offset=7, limit=5)
    assert _ids(body) == full[7:12]
    assert body["page"] == 2
    body = _get(board_client, offset=-5, limit=5)
    assert body["page"] == 1
    assert _ids(body) == full[0:5]


def test_limit_and_page_lower_clamps(board_client):
    body = _get(board_client, limit=0)
    assert body["per_page"] == 1
    assert len(body["tasks"]) == 1
    body = _get(board_client, limit=-3, page=0)
    assert body["per_page"] == 1
    assert body["page"] == 1
