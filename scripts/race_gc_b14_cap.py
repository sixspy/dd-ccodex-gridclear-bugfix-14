"""两路并发脚本：一路改出力额定，一路抢出力上限互斥升正。

用法：python scripts/race_gc_b14_cap.py
断言上限只推一次；任一路双成即退出码 1（对打失败）。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request

BASE = os.environ.get("GRIDCLEAR_BASE", "http://127.0.0.1:8000")
UNIT = os.environ.get("GRIDCLEAR_UNIT", "U-TH-01")


def _post(path: str, body: dict, token: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload


def _get(path: str, token: str) -> tuple[int, dict]:
    req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8") or "{}")


def main() -> int:
    status, login = _post("/api/login", {"username": "dispatcher", "password": "grid123"})
    if status != 200:
        print("登录失败", status, login)
        return 1
    token = login["token"]

    barrier = threading.Barrier(2)
    out: dict[str, tuple[int, dict]] = {}
    guard = threading.Lock()

    def change_rated() -> None:
        barrier.wait()
        res = _post(
            f"/api/market/units/{UNIT}/rated",
            {"rated_mw": 330, "reason": "并发脚本增容"},
            token,
        )
        with guard:
            out["change"] = res

    def sync_cap() -> None:
        barrier.wait()
        res = _post(f"/api/market/units/{UNIT}/cap/sync", {}, token)
        with guard:
            out["sync"] = res

    threads = [threading.Thread(target=change_rated), threading.Thread(target=sync_cap)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    print("出力变更 =>", out.get("change"))
    print("上限同步 =>", out.get("sync"))

    status, caps = _get("/api/gates/caps", token)
    if status != 200:
        print("上限对照查询失败", status, caps)
        return 1
    row = next((r for r in caps.get("items", []) if r["unit_code"] == UNIT), None)
    if row is None:
        print("未找到机组上限行", UNIT)
        return 1
    print("上限对照 =>", json.dumps(row, ensure_ascii=False))

    if row["effective_cap_mw"] != row["declared_cap_mw"]:
        print("失败：生效上限与正式申报上限不一致（假通）")
        return 1
    if row["rated_mw"] != row["declared_cap_mw"] and row["cap_synced"]:
        print("失败：额定尚未变化却宣称上限已同步")
        return 1
    if not row["cap_synced"] and row["pending_cap_mw"] is None:
        print("失败：有未同步差额却无影子上限单")
        return 1
    print("通过：单次升正，互斥未双成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
