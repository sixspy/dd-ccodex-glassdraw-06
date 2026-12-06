from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

# 主链路（glassdraw-06 / F-06）：冷却风机反馈断禁开下一段程控。
# 正确性口径只落在「甲写路径」——风机断讯判定与下一段开段绑定在同一个
# BEGIN IMMEDIATE 数据库事务里：断讯则段号停住、正式段程零改、只留拦截编年；
# 不存在影子候补写路径，也不允许段号已前进又在别处补记开段。

FAN_BROKEN_REASON = "冷却风机反馈断禁开下一段程控"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def _chronicle_insert(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    segment_no: int | None,
    event_type: str,
    fan_feedback_ok: int | None,
    actor: str,
    detail: dict[str, Any] | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO segment_chronicles (run_id, segment_no, event_type,"
        " fan_feedback_ok, actor, detail_json, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (
            run_id,
            segment_no,
            event_type,
            fan_feedback_ok,
            actor or "operator",
            json.dumps(detail or {}, ensure_ascii=False),
            _utc_now(),
        ),
    )
    return int(cur.lastrowid)


def list_curves_for_run(run_id: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? ORDER BY segment_no",
            (run_id,),
        )
    finally:
        conn.close()


def list_all_curves(limit: int = 100) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(
            conn,
            """
            SELECT c.*, r.run_code, r.furnace_lane,
                   r.current_segment_no, r.fan_feedback_ok AS run_fan_feedback_ok
            FROM anneal_curves c
            JOIN furnace_runs r ON r.id = c.run_id
            ORDER BY c.id DESC LIMIT ?
            """,
            (limit,),
        )
    finally:
        conn.close()


def upsert_segment(run_id: int, segment_no: int, payload: dict[str, Any]) -> dict[str, Any]:
    """段参数录入（保温分钟/设定温/降温速率/段反馈快照）。

    段控状态 segment_status、计时起点 started_at 与权威段号 current_segment_no
    只能由受风机门禁的段控事务（activate_next_segment）推进；本函数绝不接受
    客户端把段三直接拨成 running——操作员手动拨段与程控跳段同罪，都不得留下段程。
    """
    conn = get_connection()
    try:
        existing = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, segment_no),
        )
        hold_minutes = int(payload["hold_minutes"])
        setpoint = float(payload["setpoint_celsius"])
        cool_rate = float(payload["cool_rate_c_per_min"])
        fan = payload.get("fan_feedback_ok")
        fan_value = int(fan) if fan is not None else None

        if existing:
            if fan_value is None:
                conn.execute(
                    "UPDATE anneal_curves SET hold_minutes=?, setpoint_celsius=?,"
                    " cool_rate_c_per_min=? WHERE id=?",
                    (hold_minutes, setpoint, cool_rate, existing["id"]),
                )
            else:
                conn.execute(
                    "UPDATE anneal_curves SET hold_minutes=?, setpoint_celsius=?,"
                    " cool_rate_c_per_min=?, fan_feedback_ok=? WHERE id=?",
                    (hold_minutes, setpoint, cool_rate, fan_value, existing["id"]),
                )
        else:
            conn.execute(
                "INSERT INTO anneal_curves (run_id, segment_no, hold_minutes, setpoint_celsius,"
                " cool_rate_c_per_min, segment_status, fan_feedback_ok) VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    segment_no,
                    hold_minutes,
                    setpoint,
                    cool_rate,
                    "pending",  # 新段一律待启动，开段只能走段控事务
                    fan_value if fan_value is not None else 1,
                ),
            )
        conn.commit()
        row = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, segment_no),
        )
        return {"ok": True, "segment": row}
    finally:
        conn.close()


def list_chronicle(run_id: int, limit: int = 200) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(
            conn,
            "SELECT * FROM segment_chronicles WHERE run_id = ? ORDER BY id ASC LIMIT ?",
            (run_id, limit),
        )
    finally:
        conn.close()


def get_run_segment_state(run_id: int) -> dict[str, Any] | None:
    """同一屏口径：权威段号、风机反馈灯、当前/下一段状态、是否允许开下一段。"""
    conn = get_connection()
    try:
        run = fetch_one(conn, "SELECT * FROM furnace_runs WHERE id = ?", (run_id,))
        if not run:
            return None
        segments = fetch_all(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? ORDER BY segment_no",
            (run_id,),
        )
        ptr = int(run["current_segment_no"])
        fan_ok = int(run["fan_feedback_ok"])
        cur = next((s for s in segments if int(s["segment_no"]) == ptr), None)
        nxt = next((s for s in segments if int(s["segment_no"]) == ptr + 1), None)

        reasons: list[str] = []
        if fan_ok == 0:
            reasons.append(FAN_BROKEN_REASON)
        cuts = run_cut_checks(
            "anneal_log",
            {"segment_status": cur["segment_status"] if cur else None,
             "fan_feedback_ok": fan_ok},
        )
        if any(c.get("block") for c in cuts) and fan_ok == 1:
            reasons.append("退火曲线切口校验未放行")
        if cur is not None and cur["segment_status"] == "broken":
            reasons.append("退火曲线断点禁记入正式窑志")
        if nxt is None:
            reasons.append(f"第 {ptr + 1} 段程控未定义")

        illegal = [
            int(s["segment_no"])
            for s in segments
            if int(s["segment_no"]) > ptr and s["segment_status"] == "running"
        ]
        return {
            "run_id": run_id,
            "run_code": run["run_code"],
            "furnace_lane": run["furnace_lane"],
            "batch_status": run["batch_status"],
            "current_segment_no": ptr,
            "fan_feedback_ok": fan_ok,
            "fan_feedback_at": run.get("fan_feedback_at"),
            "current_segment_status": cur["segment_status"] if cur else None,
            "next_segment_no": ptr + 1,
            "next_segment_status": nxt["segment_status"] if nxt else None,
            "next_allowed": not reasons,
            "block_reason": reasons[0] if reasons else None,
            "block_reasons": reasons,
            "illegal_running_beyond_pointer": illegal,
            "segments": segments,
        }
    finally:
        conn.close()


def report_fan_feedback(run_id: int, fan_feedback_ok: int, actor: str = "operator") -> dict[str, Any]:
    """风机反馈灯的唯一权威写入路径（断=0 / 正常=1）。

    与开段一样走 BEGIN IMMEDIATE 单事务：写 run 级反馈信号，并把当前段行的
    反馈快照同步成同一值，使「第二段结束时刻 / 风机反馈 / 段状态」同屏对齐。
    只写信号与编年，绝不推进段号。
    """
    try:
        ok = int(fan_feedback_ok)
    except (TypeError, ValueError):
        return {"ok": False, "code": "BAD_FAN_VALUE", "reason": "风机反馈值必须是 0(断) 或 1(正常)"}
    if ok not in (0, 1):
        return {"ok": False, "code": "BAD_FAN_VALUE", "reason": "风机反馈值必须是 0(断) 或 1(正常)"}

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        run = fetch_one(conn, "SELECT * FROM furnace_runs WHERE id = ?", (run_id,))
        if not run:
            conn.rollback()
            return {"ok": False, "code": "RUN_NOT_FOUND", "reason": "机次不存在"}
        ptr = int(run["current_segment_no"])
        now = _utc_now()
        conn.execute(
            "UPDATE furnace_runs SET fan_feedback_ok=?, fan_feedback_at=? WHERE id=?",
            (ok, now, run_id),
        )
        conn.execute(
            "UPDATE anneal_curves SET fan_feedback_ok=? WHERE run_id=? AND segment_no=?",
            (ok, run_id, ptr),
        )
        _chronicle_insert(
            conn,
            run_id=run_id,
            segment_no=ptr,
            event_type="fan_feedback",
            fan_feedback_ok=ok,
            actor=actor,
            detail={"fan_feedback_ok": ok, "at": now},
        )
        conn.commit()
        return {
            "ok": True,
            "run_id": run_id,
            "fan_feedback_ok": ok,
            "fan_feedback_at": now,
            "current_segment_no": ptr,
        }
    except sqlite3.OperationalError as exc:
        conn.rollback()
        return {"ok": False, "code": "DB_BUSY", "reason": f"风机反馈写入争用失败，请重试: {exc}"}
    finally:
        conn.close()


def activate_next_segment(
    run_id: int, current_segment: int, actor: str = "operator"
) -> dict[str, Any]:
    """甲写路径：申请从 current_segment（当前结束段）开下一段。

    整个判定与推进在同一个 BEGIN IMMEDIATE 事务内完成，并发的开段请求与
    风机反馈写入由 SQLite 写锁串行化：
      * 请求段号不等于权威 current_segment_no（过期/重复/手动拨段）→ 记 stale，不动段程；
      * 风机反馈为断（或切口拦截/断点段/下一段未定义）→ 记 segment_blocked，
        段号与所有段行零改；
      * 全部放行 → 同事务把当前段置 finished、下一段置 running 并写 started_at、
        权威段号 +1、写 segment_opened 编年（带当时风机正常信号）。
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        run = fetch_one(conn, "SELECT * FROM furnace_runs WHERE id = ?", (run_id,))
        if not run:
            conn.rollback()
            return {"ok": False, "code": "RUN_NOT_FOUND", "reason": "机次不存在"}

        ptr = int(run["current_segment_no"])
        requested = int(current_segment)
        fan_ok = int(run["fan_feedback_ok"])

        if requested != ptr:
            _chronicle_insert(
                conn,
                run_id=run_id,
                segment_no=requested,
                event_type="segment_stale",
                fan_feedback_ok=fan_ok,
                actor=actor,
                detail={"requested_segment": requested, "current_pointer": ptr},
            )
            conn.commit()
            return {
                "ok": False,
                "code": "STALE_SEGMENT",
                "reason": f"当前段号已是第 {ptr} 段，第 {requested} 段的开段请求失效"
                "（段号已前进，不得重复开段）",
                "current_segment_no": ptr,
            }

        cur = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, ptr),
        )
        if not cur:
            conn.rollback()
            return {"ok": False, "code": "CURRENT_SEGMENT_MISSING",
                    "reason": f"第 {ptr} 段曲线不存在"}

        cuts = run_cut_checks(
            "anneal_log",
            {"segment_status": cur["segment_status"], "fan_feedback_ok": fan_ok},
        )
        blocking_cuts = [c for c in cuts if c.get("block")]

        if fan_ok == 0 or blocking_cuts or cur["segment_status"] == "broken":
            if fan_ok == 0:
                code, reason = "FAN_FEEDBACK_BROKEN", FAN_BROKEN_REASON
            elif cur["segment_status"] == "broken":
                code, reason = "BROKEN_SEGMENT", "退火曲线断点禁记入正式窑志"
            else:
                code, reason = "CUT_BLOCKED", "段控切口校验未放行"
            _chronicle_insert(
                conn,
                run_id=run_id,
                segment_no=ptr + 1,
                event_type="segment_blocked",
                fan_feedback_ok=fan_ok,
                actor=actor,
                detail={
                    "reason": code,
                    "from_segment": ptr,
                    "cuts": blocking_cuts,
                },
            )
            conn.commit()
            return {
                "ok": False,
                "code": code,
                "reason": reason,
                "cuts": cuts,
                "current_segment_no": ptr,
                "next_segment_no": ptr + 1,
                "fan_feedback_ok": fan_ok,
            }

        nxt = fetch_one(
            conn,
            "SELECT * FROM anneal_curves WHERE run_id = ? AND segment_no = ?",
            (run_id, ptr + 1),
        )
        if not nxt:
            _chronicle_insert(
                conn,
                run_id=run_id,
                segment_no=ptr + 1,
                event_type="segment_blocked",
                fan_feedback_ok=fan_ok,
                actor=actor,
                detail={"reason": "NEXT_SEGMENT_UNDEFINED", "from_segment": ptr},
            )
            conn.commit()
            return {
                "ok": False,
                "code": "NEXT_SEGMENT_UNDEFINED",
                "reason": f"第 {ptr + 1} 段程控未定义，不能开段",
                "current_segment_no": ptr,
            }

        now = _utc_now()
        # 1) 当前结束段收口（已入窑志的段不降级）
        conn.execute(
            "UPDATE anneal_curves SET segment_status='finished' WHERE id=?"
            " AND segment_status <> 'logged'",
            (cur["id"],),
        )
        # 2) 下一段正式进行中，并写下保温计时起点（只在合法开段时写）
        conn.execute(
            "UPDATE anneal_curves SET segment_status='running',"
            " started_at = COALESCE(started_at, ?) WHERE id=?",
            (now, nxt["id"]),
        )
        # 3) 权威段号前进——全系统段号的唯一写点
        conn.execute(
            "UPDATE furnace_runs SET current_segment_no=? WHERE id=?",
            (ptr + 1, run_id),
        )
        # 4) 编年留痕：段收口 + 开段（开段记录必须带正常风机反馈）
        _chronicle_insert(
            conn,
            run_id=run_id,
            segment_no=ptr,
            event_type="segment_closed",
            fan_feedback_ok=fan_ok,
            actor=actor,
            detail={"hold_minutes": cur["hold_minutes"], "at": now},
        )
        opened_id = _chronicle_insert(
            conn,
            run_id=run_id,
            segment_no=ptr + 1,
            event_type="segment_opened",
            fan_feedback_ok=1,
            actor=actor,
            detail={
                "from_segment": ptr,
                "hold_minutes": nxt["hold_minutes"],
                "setpoint_celsius": nxt["setpoint_celsius"],
                "started_at": now,
            },
        )
        conn.commit()

        nxt_row = fetch_one(conn, "SELECT * FROM anneal_curves WHERE id=?", (nxt["id"],))
        return {
            "ok": True,
            "code": "SEGMENT_OPENED",
            "from_segment": ptr,
            "current_segment_no": ptr + 1,
            "next_segment_no": ptr + 1,
            "segment": nxt_row,
            "chronicle_id": opened_id,
        }
    except sqlite3.OperationalError as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return {"ok": False, "code": "DB_BUSY", "reason": f"段控事务争用未完成，请重试: {exc}"}
    finally:
        conn.close()


def commit_segment_to_kiln_log(segment_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        seg = fetch_one(conn, "SELECT * FROM anneal_curves WHERE id = ?", (segment_id,))
        if not seg:
            return {"ok": False, "reason": "段不存在"}
        cuts = run_cut_checks("anneal_log", dict(seg))
        if any(c.get("block") for c in cuts):
            return {"ok": False, "cuts": cuts}
        if seg["segment_status"] == "broken":
            return {"ok": False, "reason": "断点段不得记入正式窑志"}
        conn.execute(
            "UPDATE anneal_curves SET logged_to_kiln = 1, segment_status = 'logged' WHERE id = ?",
            (segment_id,),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def curve_dashboard() -> dict[str, Any]:
    conn = get_connection()
    try:
        broken = fetch_one(conn, "SELECT COUNT(*) AS c FROM anneal_curves WHERE segment_status = 'broken'")
        running = fetch_one(conn, "SELECT COUNT(*) AS c FROM anneal_curves WHERE segment_status = 'running'")
        logged = fetch_one(conn, "SELECT COUNT(*) AS c FROM anneal_curves WHERE logged_to_kiln = 1")
        blocked_runs = fetch_one(
            conn, "SELECT COUNT(*) AS c FROM furnace_runs WHERE fan_feedback_ok = 0"
        )
        runs = fetch_all(
            conn,
            """
            SELECT r.id AS run_id, r.run_code, r.furnace_lane, r.batch_status,
                   r.current_segment_no, r.fan_feedback_ok,
                   (SELECT c.segment_status FROM anneal_curves c
                      WHERE c.run_id = r.id AND c.segment_no = r.current_segment_no
                   ) AS current_segment_status,
                   (SELECT COUNT(*) FROM anneal_curves c
                      WHERE c.run_id = r.id
                        AND c.segment_no > r.current_segment_no
                        AND c.segment_status = 'running'
                   ) AS illegal_running_beyond_pointer
            FROM furnace_runs r
            ORDER BY r.id
            """,
        )
        return {
            "broken_segments": broken["c"] if broken else 0,
            "running_segments": running["c"] if running else 0,
            "logged_segments": logged["c"] if logged else 0,
            "blocked_runs": blocked_runs["c"] if blocked_runs else 0,
            "runs": runs,
        }
    finally:
        conn.close()
