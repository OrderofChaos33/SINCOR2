"""The brand lockup is one SVG mark plus type, shared by nav, footer, and hero.

The old pages used a 1024px hornet JPEG crushed into a 58px tile and a
black-backed 3D PNG floating above the hero. Both are replaced by
`templates/_brand.html`; these tests keep the bitmap versions from returning.
"""
from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="module")
def mvp_app_obj(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("mvp-brand")
    os.environ["ORDERS_DB_PATH"] = str(tmp / "orders.db")
    os.environ["SINCOR_REVENUE_DB"] = str(tmp / "revenue.db")
    os.environ["SINCOR_DATA_DIR"] = str(tmp / "data")
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    return mvp_app


def _body(app, path):
    resp = app.test_client().get(path)
    assert resp.status_code == 200, path
    return resp.get_data(as_text=True)


def test_home_uses_the_shared_hero_lockup(mvp_app_obj):
    body = _body(mvp_app_obj, "/")
    assert "sp-hero-lockup" in body
    assert "sincor_lockup.webp" in body
    assert "sincor_hero_logo.png" not in body


@pytest.mark.parametrize("path", ("/venom", "/pricing"))
def test_nav_and_footer_use_the_svg_lockup(mvp_app_obj, path):
    body = _body(mvp_app_obj, path)
    assert "sp-mark" in body
    assert "sp-wordmark-sub" in body
    assert "sincor_hornet_logo.jpg" not in body
