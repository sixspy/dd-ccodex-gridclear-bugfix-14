"""交易日历、主体、机组与申报曲线查询。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import (
    AuthHeader,
    require_dispatcher,
    require_trader_or_dispatcher,
    require_user,
)
from db import (
    cap_blockers,
    connect,
    declared_cap_mw,
    now_iso,
    pending_shadow_cap,
    write_audit,
    write_history,
)

router = APIRouter(tags=["market"])
CAP_MUTEX = "出力上限互斥"


class BidSegmentIn(BaseModel):
    period_id: int
    unit_code: str
    segment_no: int
    price_yuan_mwh: float
    quantity_mwh: float


class RatedChangeIn(BaseModel):
    rated_mw: float
    reason: str = ""
    declared_cap_mw: float | None = None


CAP_STATUS_SYNCED = "已同步"
CAP_STATUS_PENDING = "未同步·影子上限待升正"


def _cap_view(conn, unit_code: str) -> dict:
    unit = conn.execute(
        "SELECT rated_mw FROM generating_units WHERE unit_code=?", (unit_code,)
    ).fetchone()
    cap = declared_cap_mw(conn, unit_code)
    shadow = pending_shadow_cap(conn, unit_code)
    rated = float(unit["rated_mw"]) if unit else None
    synced = cap is not None and rated is not None and abs(rated - cap) <= 1e-6
    return {
        "unit_code": unit_code,
        "rated_mw": rated,
        "declared_cap_mw": cap,
        "effective_cap_mw": cap,          # 未升正前沿用旧值，不在闸页虚报
        "pending_cap_mw": float(shadow["proposed_cap_mw"]) if shadow else None,
        "cap_synced": synced,
        "cap_status": CAP_STATUS_SYNCED if synced else CAP_STATUS_PENDING,
        "rated_cap_delta_mw": round(rated - cap, 4) if rated is not None and cap is not None else None,
    }


def _cap_block(conn, unit_code: str) -> str | None:
    cap = declared_cap_mw(conn, unit_code)
    rated = conn.execute(
        "SELECT rated_mw FROM generating_units WHERE unit_code=?", (unit_code,)
    ).fetchone()
    if rated is None:
        return None
    if cap is None:
        return f"{unit_code} 无正式申报上限，禁止按额定推定放行"
    if abs(float(rated["rated_mw"]) - cap) > 1e-6:
        return (
            f"{unit_code} 额定 {float(rated['rated_mw'])} MW 与申报上限 {cap} MW 未对齐，"
            "须先同步上限再放行"
        )
    return None


@router.get("/api/market/days")
def market_days(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM market_days ORDER BY trade_date DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/periods")
def delivery_periods(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY md.trade_date, dp.hour_start"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/participants")
def participants(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM participants ORDER BY participant_key"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/market/units")
def generating_units(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT gu.*, p.participant_name AS owner_name
               FROM generating_units gu
               LEFT JOIN participants p ON p.participant_key=gu.owner_key
               ORDER BY gu.unit_code"""
        ).fetchall()
        items = []
        for r in rows:
            item = dict(r)
            item.update(_cap_view(conn, r["unit_code"]))
            items.append(item)
    return {"items": items}


@router.post("/api/market/units/{unit_code}/rated")
def change_rated(unit_code: str, body: RatedChangeIn, authorization: AuthHeader):
    """出力额定变更：与影子上限单同事务落库；未同步则整笔失败。"""
    user = require_trader_or_dispatcher(authorization)
    if body.rated_mw <= 0:
        raise HTTPException(400, "额定出力须大于零")
    if body.declared_cap_mw is not None and abs(body.declared_cap_mw - body.rated_mw) > 1e-6:
        raise HTTPException(400, "申报上限须与额定出力同值，禁止分道变更")
    with connect() as conn:
        unit = conn.execute(
            "SELECT id, unit_code, rated_mw FROM generating_units WHERE unit_code=?",
            (unit_code,),
        ).fetchone()
        if not unit:
            raise HTTPException(404, "机组不存在")
        old_rated = float(unit["rated_mw"])
        cap = declared_cap_mw(conn, unit_code)
        if cap is None:
            raise HTTPException(409, "机组无正式申报上限，须先建上限台账")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE generating_units SET rated_mw=? WHERE unit_code=?",
                (float(body.rated_mw), unit_code),
            )
            conn.execute(
                """INSERT INTO shadow_caps(unit_code,base_cap_mw,proposed_rated_mw,
                   proposed_cap_mw,status,created_at,created_by)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(unit_code) WHERE status='pending' DO UPDATE SET
                     base_cap_mw=excluded.base_cap_mw,
                     proposed_rated_mw=excluded.proposed_rated_mw,
                     proposed_cap_mw=excluded.proposed_cap_mw,
                     created_at=excluded.created_at, created_by=excluded.created_by""",
                (
                    unit_code,
                    cap,
                    float(body.rated_mw),
                    float(body.rated_mw),
                    "pending",
                    now_iso(),
                    user,
                ),
            )
            write_history(
                conn, "generating_units", unit["id"], "rated_mw", old_rated,
                float(body.rated_mw), user,
            )
            write_audit(
                conn,
                user,
                "出力额定变更",
                unit_code,
                {
                    "old_rated_mw": old_rated,
                    "new_rated_mw": float(body.rated_mw),
                    "declared_cap_mw_unchanged": cap,
                    "reason": body.reason,
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        view = _cap_view(conn, unit_code)
    return {
        "unit_code": unit_code,
        "rated_mw": view["rated_mw"],
        "declared_cap_mw": view["declared_cap_mw"],
        "effective_cap_mw": view["effective_cap_mw"],
        "pending_cap_mw": view["pending_cap_mw"],
        "cap_synced": view["cap_synced"],
        "cap_status": view["cap_status"],
    }


@router.post("/api/market/units/{unit_code}/cap/sync")
def sync_declared_cap(unit_code: str, authorization: AuthHeader):
    """影子上限升正：抢「出力上限互斥」后原子更新正式上限，只许成功一次。"""
    user = require_dispatcher(authorization)
    with connect() as conn:
        unit = conn.execute(
            "SELECT id FROM generating_units WHERE unit_code=?", (unit_code,)
        ).fetchone()
        if not unit:
            raise HTTPException(404, "机组不存在")
        shadow = pending_shadow_cap(conn, unit_code)
        if not shadow:
            raise HTTPException(409, "无待升正影子上限")
        try:
            conn.execute("BEGIN IMMEDIATE")
            busy = conn.execute(
                "SELECT holder FROM row_locks WHERE lock_key=?", (CAP_MUTEX,)
            ).fetchone()
            if busy and busy["holder"] != user:
                conn.rollback()
                with connect() as log_conn:
                    write_audit(
                        log_conn, user, "争用失败", CAP_MUTEX, {"holder": busy["holder"]}
                    )
                    log_conn.commit()
                raise HTTPException(409, "出力上限互斥被占用，升正未执行")
            conn.execute(
                """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
                   VALUES (?,?,?,?)
                   ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
                     acquired_at=excluded.acquired_at, ttl_seconds=excluded.ttl_seconds""",
                (CAP_MUTEX, user, now_iso(), 300),
            )
            fresh = conn.execute(
                """SELECT * FROM shadow_caps WHERE id=? AND status='pending'""",
                (shadow["id"],),
            ).fetchone()
            if not fresh:
                conn.rollback()
                raise HTTPException(409, "影子上限已被其他操作升正")
            old_cap = declared_cap_mw(conn, unit_code)
            new_cap = float(fresh["proposed_cap_mw"])
            conn.execute(
                """UPDATE declare_caps SET cap_mw=?, source_rated_mw=?, updated_at=?, updated_by=?
                   WHERE unit_code=?""",
                (new_cap, float(fresh["proposed_rated_mw"]), now_iso(), user, unit_code),
            )
            conn.execute(
                """UPDATE shadow_caps SET status='promoted', promoted_at=?, promoted_by=?
                   WHERE id=?""",
                (now_iso(), user, fresh["id"]),
            )
            write_history(conn, "declare_caps", unit["id"], "cap_mw", old_cap, new_cap, user)
            write_audit(
                conn,
                user,
                "上限同步",
                unit_code,
                {"old_cap_mw": old_cap, "new_cap_mw": new_cap, "shadow_id": fresh["id"]},
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        view = _cap_view(conn, unit_code)
    return {
        "unit_code": unit_code,
        "declared_cap_mw": view["declared_cap_mw"],
        "effective_cap_mw": view["effective_cap_mw"],
        "pending_cap_mw": view["pending_cap_mw"],
        "cap_synced": view["cap_synced"],
        "cap_status": view["cap_status"],
    }


@router.get("/api/gates/caps")
def gate_capacity_matrix(authorization: AuthHeader):
    """闸口上限对照：额定与申报上限同屏，未同步单列。"""
    require_user(authorization)
    with connect() as conn:
        units = conn.execute(
            "SELECT unit_code FROM generating_units ORDER BY unit_code"
        ).fetchall()
        items = [_cap_view(conn, u["unit_code"]) for u in units]
    return {"items": items}


@router.get("/api/market/bids/{period_id}")
def bids_for_period(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT bs.*, gu.unit_name, gu.fuel_type
               FROM bid_segments bs
               JOIN generating_units gu ON gu.unit_code=bs.unit_code
               WHERE bs.period_id=?
               ORDER BY bs.unit_code, bs.segment_no""",
            (period_id,),
        ).fetchall()
        items = []
        for r in rows:
            item = dict(r)
            item.update(_cap_view(conn, r["unit_code"]))
            items.append(item)
    return {"period_id": period_id, "items": items}


@router.post("/api/market/bids")
def submit_bid(body: BidSegmentIn, authorization: AuthHeader):
    user = require_trader_or_dispatcher(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        gate = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (body.period_id,)
        ).fetchone()
        if gate and gate["state"] == "closed":
            raise HTTPException(409, "申报闸已关，不可再报")
        cap = declared_cap_mw(conn, body.unit_code)
        if cap is None:
            raise HTTPException(409, f"{body.unit_code} 无正式申报上限，拒收报价段")
        prior = conn.execute(
            """SELECT COALESCE(SUM(quantity_mwh),0) s FROM bid_segments
               WHERE period_id=? AND unit_code=? AND segment_no<>?""",
            (body.period_id, body.unit_code, body.segment_no),
        ).fetchone()["s"]
        if float(prior) + float(body.quantity_mwh) > cap + 1e-6:
            raise HTTPException(
                409,
                f"累计申报 {float(prior) + float(body.quantity_mwh)} MWh 超出"
                f"申报上限 {cap} MW，禁止按旧帽放行",
            )
        conn.execute(
            """INSERT INTO bid_segments(period_id,unit_code,segment_no,price_yuan_mwh,
               quantity_mwh,bid_status,submitted_by,submitted_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(period_id,unit_code,segment_no) DO UPDATE SET
                 price_yuan_mwh=excluded.price_yuan_mwh,
                 quantity_mwh=excluded.quantity_mwh,
                 submitted_by=excluded.submitted_by,
                 submitted_at=excluded.submitted_at""",
            (
                body.period_id,
                body.unit_code,
                body.segment_no,
                body.price_yuan_mwh,
                body.quantity_mwh,
                "submitted",
                user,
                now_iso(),
            ),
        )
        write_audit(conn, user, "提交报价段", body.unit_code, body.model_dump())
        conn.commit()
    return {"saved": True}


@router.get("/api/market/dashboard/{period_id}")
def period_dashboard(period_id: int, authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        per = conn.execute(
            """SELECT dp.*, md.trade_date
               FROM delivery_periods dp
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE dp.id=?""",
            (period_id,),
        ).fetchone()
        if not per:
            raise HTTPException(404, "交割时段不存在")
        snap = conn.execute(
            """SELECT * FROM clearing_snapshots WHERE period_id=?
               ORDER BY id DESC LIMIT 1""",
            (period_id,),
        ).fetchone()
        gate = conn.execute(
            "SELECT state FROM gate_states WHERE period_id=?", (period_id,)
        ).fetchone()
        lock = conn.execute(
            "SELECT locked FROM congestion_locks WHERE period_id=?", (period_id,)
        ).fetchone()
        formal_sum = conn.execute(
            """SELECT COALESCE(SUM(energy_mwh),0) s FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal'""",
            (period_id,),
        ).fetchone()["s"]
        blockers = cap_blockers(conn, period_id)
    return {
        "period": dict(per),
        "gate_state": gate["state"] if gate else "open",
        "congestion_locked": bool(lock and lock["locked"]),
        "latest_snapshot": dict(snap) if snap else None,
        "formal_settlement_mwh": formal_sum,
        "cap_blockers": blockers,
        "cap_aligned": not blockers,
    }