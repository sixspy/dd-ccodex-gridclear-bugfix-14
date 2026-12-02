"""BUGFIX-14 乙路回归：申报闸页不得把未同步上限显示成「已更新」。

夹具「出力已变更上限未同步」：影子上限单待升正期间，
闸页/机组页/申报曲线页只能展示沿用的旧上限与「待升正」状态，
任何接口不得虚报 cap_synced 或把 pending 值冒充正式申报上限。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import app
from db import init_db

UNIT = "U-TH-01"
OLD_CAP = 300.0
NEW_RATED = 330.0


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    init_db()
    yield


def _client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _change(c: TestClient, h: dict, rated: float = NEW_RATED):
    return c.post(
        f"/api/market/units/{UNIT}/rated",
        headers=h,
        json={"rated_mw": rated, "reason": "机组增容待核上限"},
    )


def test_gate_cap_rows_show_old_effective_cap_not_mirage():
    c = _client()
    h = _auth(c)
    assert _change(c, h).status_code == 200
    rows = c.get("/api/gates/caps", headers=h).json()["items"]
    row = next(r for r in rows if r["unit_code"] == UNIT)
    # 额定已变，但申报上限仍必须展示旧值，待升正期间不得冒充已更新。
    assert row["rated_mw"] == NEW_RATED
    assert row["declared_cap_mw"] == OLD_CAP
    assert row["effective_cap_mw"] == OLD_CAP
    assert row["pending_cap_mw"] == NEW_RATED
    assert row["cap_synced"] is False
    assert "已同步" not in row["cap_status"]
    assert "待升正" in row["cap_status"] or "未同步" in row["cap_status"]


def test_units_page_compares_rated_and_cap_side_by_side():
    c = _client()
    h = _auth(c)
    assert _change(c, h).status_code == 200
    units = c.get("/api/market/units", headers=h).json()["items"]
    row = next(u for u in units if u["unit_code"] == UNIT)
    assert row["rated_mw"] == NEW_RATED
    assert row["declared_cap_mw"] == OLD_CAP
    assert row["effective_cap_mw"] == OLD_CAP
    assert row["cap_synced"] is False
    assert row["rated_cap_delta_mw"] == NEW_RATED - OLD_CAP


def test_rated_change_response_never_claims_synced():
    c = _client()
    h = _auth(c)
    resp = _change(c, h)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cap_synced"] is False
    assert body["declared_cap_mw"] == OLD_CAP
    assert body["pending_cap_mw"] == NEW_RATED
    # 响应中不得出现把新值当正式上限的字段。
    assert body["effective_cap_mw"] == OLD_CAP


def test_gate_list_marks_period_blocked_and_close_rejected():
    c = _client()
    h = _auth(c)
    pid = _first_period(c, h)
    assert _change(c, h).status_code == 200
    gates = c.get("/api/gates", headers=h).json()["items"]
    gate = next(g for g in gates if g["period_id"] == pid)
    assert gate["cap_aligned"] is False
    assert gate["cap_blocked"] is True
    assert UNIT in json.dumps(gate["cap_blockers"], ensure_ascii=False)

    close = c.post(f"/api/gates/{pid}/close", headers=h)
    assert close.status_code == 409, close.text

    with __import__("db").connect() as conn:
        state = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (pid,)
        ).fetchone()["state"]
    assert state == "open"


def test_audit_records_block_not_false_sync():
    c = _client()
    h = _auth(c)
    pid = _first_period(c, h)
    assert _change(c, h).status_code == 200
    blocked = c.post(f"/api/gates/{pid}/close", headers=h)
    assert blocked.status_code == 409
    logs = c.get("/api/audit/logs", headers=h).json()["items"]
    actions = [a["action"] for a in logs]
    assert "上限拦截" in actions
    # 未升正前不得出现「上限同步」的虚假留痕。
    assert "上限同步" not in actions


def test_pending_shadow_not_exposed_as_declared_cap_anywhere():
    c = _client()
    h = _auth(c)
    pid = _first_period(c, h)
    assert _change(c, h).status_code == 200
    payloads = [
        c.get("/api/gates/caps", headers=h).json(),
        c.get("/api/market/units", headers=h).json(),
        c.get(f"/api/market/bids/{pid}", headers=h).json(),
    ]
    for payload in payloads:
        text = json.dumps(payload, ensure_ascii=False)
        assert '"declared_cap_mw": 330' not in text.replace("330.0", "330")
        assert '"declared_cap_mw": 330.0' not in text
