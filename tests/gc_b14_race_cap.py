"""BUGFIX-14 争用回归：出力上限互斥，影子上限只可升正一次。

失败态：两路请求同时抢「出力上限互斥」，两路都成功（双成），
导致上限被推两次、正式申报上限与影子上限单对不上。
本测以并发线程 + 显式互斥占用两种方式压测，断言上限未推双成。
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db

UNIT = "U-TH-01"
MUTEX = "出力上限互斥"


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


def _change(c: TestClient, h: dict, rated: float = 330):
    return c.post(
        f"/api/market/units/{UNIT}/rated",
        headers=h,
        json={"rated_mw": rated, "reason": "并发压测"},
    )


def _declared_cap() -> float:
    with connect() as conn:
        return conn.execute(
            "SELECT cap_mw FROM declare_caps WHERE unit_code=?", (UNIT,)
        ).fetchone()["cap_mw"]


def _pending_count() -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM shadow_caps WHERE unit_code=? AND status='pending'",
            (UNIT,),
        ).fetchone()["c"]


def _sync_history_count() -> int:
    with connect() as conn:
        return conn.execute(
            """SELECT COUNT(*) c FROM change_history
               WHERE table_name='declare_caps' AND field_name='cap_mw'""",
        ).fetchone()["c"]


def _audit_actions() -> list[str]:
    with connect() as conn:
        return [
            r["action"]
            for r in conn.execute("SELECT action FROM audit_logs ORDER BY id").fetchall()
        ]


def test_concurrent_sync_requests_only_one_wins():
    c0 = _client()
    h0 = _auth(c0)
    assert _change(c0, h0).status_code == 200

    results: list[int] = []
    barrier = threading.Barrier(6)
    lock = threading.Lock()

    def worker() -> None:
        c = _client()
        h = _auth(c)
        barrier.wait()
        resp = c.post(f"/api/market/units/{UNIT}/cap/sync", headers=h, json={})
        with lock:
            results.append(resp.status_code)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(200) == 1, results
    assert all(code in (200, 409) for code in results), results
    assert _declared_cap() == 330.0
    assert _pending_count() == 0
    assert _sync_history_count() == 1
    assert _audit_actions().count("上限同步") == 1


def test_sync_rejected_while_mutex_held_by_other():
    c = _client()
    h = _auth(c)
    assert _change(c, h).status_code == 200

    with connect() as conn:
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (MUTEX, "another-operator", "2026-12-02T00:00:00", 300),
        )
        conn.commit()

    resp = c.post(f"/api/market/units/{UNIT}/cap/sync", headers=h, json={})
    assert resp.status_code == 409, resp.text
    assert _declared_cap() == 300.0
    assert _pending_count() == 1
    assert _sync_history_count() == 0
    assert "争用失败" in _audit_actions()

    with connect() as conn:
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (MUTEX,))
        conn.commit()
    retry = c.post(f"/api/market/units/{UNIT}/cap/sync", headers=h, json={})
    assert retry.status_code == 200, retry.text
    assert _declared_cap() == 330.0
    assert _sync_history_count() == 1


def test_concurrent_rated_change_and_sync_never_double_promote():
    c0 = _client()
    h0 = _auth(c0)
    barrier = threading.Barrier(2)
    out: dict[str, int] = {}
    lock = threading.Lock()

    def change_worker() -> None:
        c = _client()
        h = _auth(c)
        barrier.wait()
        r = _change(c, h)
        with lock:
            out["change"] = r.status_code

    def sync_worker() -> None:
        c = _client()
        h = _auth(c)
        barrier.wait()
        r = c.post(f"/api/market/units/{UNIT}/cap/sync", headers=h, json={})
        with lock:
            out["sync"] = r.status_code

    t1 = threading.Thread(target=change_worker)
    t2 = threading.Thread(target=sync_worker)
    t1.start(); t2.start()
    t1.join(); t2.join()

    assert out["change"] in (200, 409), out
    assert out["sync"] in (200, 409), out
    # 无论抢跑顺序：上限要么仍是旧值，要么只被推一次；不得推两次、不得出现无影子上限却升正。
    assert _declared_cap() in (300.0, 330.0), out
    assert _sync_history_count() <= 1, out
    assert _pending_count() <= 1, out
    with connect() as conn:
        rated = conn.execute(
            "SELECT rated_mw FROM generating_units WHERE unit_code=?", (UNIT,)
        ).fetchone()["rated_mw"]
    assert rated == 330.0, out


def test_formal_release_stays_blocked_after_lost_race_until_retry():
    c = _client()
    h = _auth(c)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    assert _change(c, h).status_code == 200

    # 影子上限单在，未升正：正式放行必须持续被拦，不可借争用窗口漏放。
    for _ in range(3):
        close = c.post(f"/api/gates/{pid}/close", headers=h)
        assert close.status_code == 409, close.text
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run.status_code == 409, run.text
    with connect() as conn:
        formal_snaps = conn.execute(
            """SELECT COUNT(*) c FROM clearing_snapshots
               WHERE period_id=? AND snapshot_status!='trial'""",
            (pid,),
        ).fetchone()["c"]
    assert formal_snaps == 0
