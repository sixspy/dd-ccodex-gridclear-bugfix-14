"""BUGFIX-14 甲路回归：出力额定变更须与申报上限同提交。

夹具「出力已变更上限未同步仍放行」：额定已改、申报上限未升正时，
闸口与正式出清必须拒绝放行，且不产生任何正式快照/结算新行。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db

UNIT = "U-TH-01"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    init_db()
    yield


def _client(*, raise_server_exceptions: bool = True) -> TestClient:
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _cap_row(c: TestClient, h: dict, unit: str = UNIT) -> dict:
    rows = c.get("/api/gates/caps", headers=h).json()["items"]
    return next(r for r in rows if r["unit_code"] == unit)


def _db_rated(unit: str = UNIT) -> float:
    with connect() as conn:
        return conn.execute(
            "SELECT rated_mw FROM generating_units WHERE unit_code=?", (unit,)
        ).fetchone()["rated_mw"]


def _db_declared(unit: str = UNIT) -> float | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT cap_mw FROM declare_caps WHERE unit_code=?", (unit,)
        ).fetchone()
    return row["cap_mw"] if row else None


def _db_pending_shadow(unit: str = UNIT):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM shadow_caps WHERE unit_code=? AND status='pending'", (unit,)
        ).fetchone()


def _formal_snapshot_count(period_id: int) -> int:
    with connect() as conn:
        return conn.execute(
            """SELECT COUNT(*) c FROM clearing_snapshots
               WHERE period_id=? AND snapshot_status!='trial'""",
            (period_id,),
        ).fetchone()["c"]


def _formal_run_count(period_id: int) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM clearing_runs WHERE period_id=? AND run_mode='formal'",
            (period_id,),
        ).fetchone()["c"]


def _change_rated(c: TestClient, h: dict, rated: float, cap: float | None = None):
    body = {"rated_mw": rated, "reason": "机组增容"}
    if cap is not None:
        body["declared_cap_mw"] = cap
    return c.post(f"/api/market/units/{UNIT}/rated", headers=h, json=body)


def test_rated_change_and_shadow_cap_commit_together():
    c = _client()
    h = _auth(c)
    assert _db_rated() == 300.0
    resp = _change_rated(c, h, 330)
    assert resp.status_code == 200, resp.text
    # 额定变更已提交；正式申报上限仍沿用旧值，影子上限单与变更同一事务落库。
    assert _db_rated() == 330.0
    assert _db_declared() == 300.0
    shadow = _db_pending_shadow()
    assert shadow is not None
    assert shadow["proposed_rated_mw"] == 330.0
    assert shadow["proposed_cap_mw"] == 330.0


def test_unsynced_rated_blocks_gate_close_and_formal_release():
    c = _client()
    h = _auth(c)
    pid = _first_period(c, h)
    resp = _change_rated(c, h, 330)
    assert resp.status_code == 200, resp.text

    before_snap = _formal_snapshot_count(pid)
    before_runs = _formal_run_count(pid)

    close = c.post(f"/api/gates/{pid}/close", headers=h)
    assert close.status_code == 409, close.text
    assert "上限" in close.text or "同步" in close.text

    # 即便强行尝试正式出清，也不得按旧上限放行、不得产生正式新行。
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run.status_code == 409, run.text
    assert _formal_snapshot_count(pid) == before_snap
    assert _formal_run_count(pid) == before_runs


def test_sync_promotes_cap_atomically_then_release_allowed():
    c = _client()
    h = _auth(c)
    pid = _first_period(c, h)
    assert _change_rated(c, h, 330).status_code == 200
    row = _cap_row(c, h)
    assert row["cap_synced"] is False
    assert row["effective_cap_mw"] == 300.0
    assert row["pending_cap_mw"] == 330.0

    sync = c.post(f"/api/market/units/{UNIT}/cap/sync", headers=h, json={})
    assert sync.status_code == 200, sync.text
    assert _db_declared() == 330.0
    assert _db_rated() == 330.0
    row = _cap_row(c, h)
    assert row["cap_synced"] is True
    assert row["effective_cap_mw"] == 330.0
    assert row["pending_cap_mw"] is None

    close = c.post(f"/api/gates/{pid}/close", headers=h)
    assert close.status_code == 200, close.text
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run.status_code == 200, run.text
    assert _formal_snapshot_count(pid) >= 1


def test_mismatched_declared_cap_rejected_without_partial_write():
    c = _client()
    h = _auth(c)
    bad = _change_rated(c, h, 330, cap=340)
    assert bad.status_code == 400, bad.text
    assert _db_rated() == 300.0
    assert _db_declared() == 300.0
    assert _db_pending_shadow() is None


def test_audit_failure_rolls_back_rated_change(monkeypatch):
    monkeypatch.setattr(
        "market_svc.write_audit",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit down")),
    )
    c = _client(raise_server_exceptions=False)
    h = _auth(c)
    resp = _change_rated(c, h, 330)
    assert resp.status_code >= 500
    assert _db_rated() == 300.0
    assert _db_declared() == 300.0
    assert _db_pending_shadow() is None


def test_over_cap_bid_rejected_by_curve_service():
    c = _client()
    h = _auth(c)
    pid = _first_period(c, h)
    # 种子 U-TH-01 已报 80+70=150，再加 200 即超出 300 上限。
    over = c.post(
        "/api/market/bids",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": UNIT,
            "segment_no": 3,
            "price_yuan_mwh": 330,
            "quantity_mwh": 200,
        },
    )
    assert over.status_code == 409, over.text
    ok = c.post(
        "/api/market/bids",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": UNIT,
            "segment_no": 3,
            "price_yuan_mwh": 330,
            "quantity_mwh": 100,
        },
    )
    assert ok.status_code == 200, ok.text


def test_trial_run_allowed_while_cap_unsynced_but_no_formal_rows():
    c = _client()
    h = _auth(c)
    pid = _first_period(c, h)
    assert _change_rated(c, h, 330).status_code == 200
    trial = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "trial"},
    )
    assert trial.status_code == 200, trial.text
    assert _formal_snapshot_count(pid) == 0
