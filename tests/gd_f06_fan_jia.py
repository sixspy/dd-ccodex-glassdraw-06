# -*- coding: utf-8 -*-
"""
gd_f06_fan_jia.py — glassdraw-06（机次 F-06）主链路「冷却风机反馈断禁开下一段程控」
甲写法验收测：风机断讯与下一段开段必须落在同一条受锁的数据库写路径上——
反馈为断时段号停在断讯前那一段，正式段程（furnace_runs.current_segment_no 与
anneal_curves 状态）零推进，编年里不得新增「无反馈的开段记录」。

本文件先于修复运行，当前基线应当见红（新契约函数缺失 / 未加门禁的写路径会跳段）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

from backend.anneal import service as anneal_svc  # noqa: E402
from backend.db import connection as conn_mod  # noqa: E402
from backend.db.connection import get_connection, init_database  # noqa: E402
from backend.furnace import service as furnace_svc  # noqa: E402
from backend.mutex import locks as mutex_locks  # noqa: E402
from backend.shipping import service as ship_svc  # noqa: E402

F06_RUN_CODE = "F-06"
F06_SLOT_CODE = "K-F06"
F06_LOT_CODE = "LOT-F06"


def _utc(minute: str = "2026-12-06T03:30:00Z") -> str:
    return minute


def _ensure_compat_schema(conn: sqlite3.Connection) -> None:
    """在旧基线 schema 上补齐 F-06 契约需要的列/表，使夹具在红阶段也能复现。"""
    run_cols = {r[1] for r in conn.execute("PRAGMA table_info(furnace_runs)").fetchall()}
    if "current_segment_no" not in run_cols:
        conn.execute(
            "ALTER TABLE furnace_runs ADD COLUMN current_segment_no INTEGER NOT NULL DEFAULT 1"
        )
    if "fan_feedback_ok" not in run_cols:
        conn.execute(
            "ALTER TABLE furnace_runs ADD COLUMN fan_feedback_ok INTEGER NOT NULL DEFAULT 1"
        )
    if "fan_feedback_at" not in run_cols:
        conn.execute("ALTER TABLE furnace_runs ADD COLUMN fan_feedback_at TEXT")
    curve_cols = {r[1] for r in conn.execute("PRAGMA table_info(anneal_curves)").fetchall()}
    if "started_at" not in curve_cols:
        conn.execute("ALTER TABLE anneal_curves ADD COLUMN started_at TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS segment_chronicles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            segment_no INTEGER,
            event_type TEXT NOT NULL,
            fan_feedback_ok INTEGER,
            actor TEXT,
            detail_json TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (run_id) REFERENCES furnace_runs(id)
        )
        """
    )
    conn.commit()


def build_f06_database(db_path: Path, *, corrupt_snapshot: bool = True) -> dict:
    """建库 + 种子 + F-06 风机断线夹具。

    corrupt_snapshot=True 复现事故现场：段二已结束、风机反馈为断、段三却被
    非法写成 running，编年里有一条带 reproduced_incident 标记的无反馈开段记录。
    corrupt_snapshot=False 是决策点干净状态：段二结束、反馈为断、段三仍 pending。
    """
    conn_mod.DB_PATH = str(db_path)
    init_database(force_seed=True)
    conn = get_connection()
    try:
        _ensure_compat_schema(conn)
        now = _utc("2026-12-06T03:31:00Z")
        conn.execute(
            """
            INSERT INTO kiln_slots (slot_code, zone, capacity_tubes, occupied_count,
                                    cooling_lane, lock_token, lock_owner, lock_expires_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (F06_SLOT_CODE, "退火二段", 60, 24, 0,
             "LK-K-F06-f06line", "f06-line", "2026-12-06T05:00:00Z"),
        )
        slot_id = conn.execute(
            "SELECT id FROM kiln_slots WHERE slot_code=?", (F06_SLOT_CODE,)
        ).fetchone()[0]

        cur = conn.execute(
            """
            INSERT INTO furnace_runs (run_code, furnace_lane, target_celsius,
                actual_peak_celsius, draw_speed_mm_min, batch_status, maint_plate_on,
                opened_at, closed_at, operator_id, notes, current_segment_no,
                fan_feedback_ok, fan_feedback_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (F06_RUN_CODE, "六号线", 1210.0, 1212.5, 14.0, "active", 0,
             "2026-12-06T02:00:00Z", None, 1,
             "glassdraw-06 冷却风机反馈断事故机次", 2, 0,
             "2026-12-06T03:29:50Z"),
        )
        run_id = cur.lastrowid

        segments = [
            # segment_no, hold, setpoint, rate, status, fan, logged, started_at
            (1, 45, 560.0, 0.8, "logged", 1, 1, "2026-12-06T02:05:00Z"),
            (2, 40, 480.0, 0.5, "finished", 0, 0, "2026-12-06T02:50:00Z"),
            (3, 30, 420.0, 0.3,
             "running" if corrupt_snapshot else "pending",
             0, 0,
             "2026-12-06T03:30:00Z" if corrupt_snapshot else None),
        ]
        seg_ids: dict[int, int] = {}
        for no, hold, sp, rate, status, fan, logged, started in segments:
            c = conn.execute(
                """
                INSERT INTO anneal_curves (run_id, segment_no, hold_minutes,
                    setpoint_celsius, cool_rate_c_per_min, segment_status,
                    fan_feedback_ok, logged_to_kiln, started_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (run_id, no, hold, sp, rate, status, fan, logged, started),
            )
            seg_ids[no] = c.lastrowid

        conn.execute(
            """
            INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count,
                out_tube_count, stress_checked, stamp_applied, trial_batch,
                retail_tag, ship_status, wrong_ship_flag, disposition, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (F06_LOT_CODE, run_id, slot_id, 24, None, 0, 0, 0,
             "hold", "in_kiln", 0, None, now),
        )
        lot_id = conn.execute(
            "SELECT id FROM ship_lots WHERE lot_code=?", (F06_LOT_CODE,)
        ).fetchone()[0]

        if corrupt_snapshot:
            conn.execute(
                """
                INSERT INTO segment_chronicles (run_id, segment_no, event_type,
                    fan_feedback_ok, actor, detail_json, created_at)
                VALUES (?,?,?,?,?,?,?)
                """,
                (run_id, 3, "segment_opened", 0, "program-auto",
                 json.dumps({"reproduced_incident": True,
                              "note": "无风机反馈的开段记录（事故残留）"},
                             ensure_ascii=False),
                 "2026-12-06T03:30:05Z"),
            )
        conn.commit()
        return {
            "db_path": str(db_path),
            "run_id": run_id,
            "slot_id": slot_id,
            "lot_id": lot_id,
            "seg_ids": seg_ids,
            "seed_chronicle_max_id": conn.execute(
                "SELECT COALESCE(MAX(id),0) FROM segment_chronicles"
            ).fetchone()[0],
        }
    finally:
        conn.close()


@pytest.fixture()
def incident(tmp_path, monkeypatch):
    db_path = tmp_path / "gd_f06_incident.db"
    ctx = build_f06_database(db_path, corrupt_snapshot=True)
    monkeypatch.setattr(conn_mod, "DB_PATH", ctx["db_path"])
    yield ctx


@pytest.fixture()
def decision(tmp_path, monkeypatch):
    db_path = tmp_path / "gd_f06_decision.db"
    ctx = build_f06_database(db_path, corrupt_snapshot=False)
    monkeypatch.setattr(conn_mod, "DB_PATH", ctx["db_path"])
    yield ctx


def _raw(conn_str: str, sql: str, params: tuple = ()):
    conn = sqlite3.connect(conn_str)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _pointer(ctx: dict) -> int:
    rows = _raw(ctx["db_path"], "SELECT current_segment_no FROM furnace_runs WHERE id=?",
                (ctx["run_id"],))
    return int(rows[0]["current_segment_no"])


def _seg3(ctx: dict) -> dict:
    rows = _raw(
        ctx["db_path"],
        "SELECT * FROM anneal_curves WHERE run_id=? AND segment_no=3",
        (ctx["run_id"],),
    )
    return rows[0]


def _opened_events_since(ctx: dict, since_id: int) -> list[dict]:
    return _raw(
        ctx["db_path"],
        "SELECT * FROM segment_chronicles WHERE run_id=? AND event_type='segment_opened'"
        " AND id > ? ORDER BY id",
        (ctx["run_id"], since_id),
    )


# ---------------------------------------------------------------------------
# 0. 夹具自身必须复现事故三件套
# ---------------------------------------------------------------------------
def test_jia_00_fixture_reproduces_segment2_ended_fan_broken_seg3_running(incident):
    run = _raw(incident["db_path"], "SELECT * FROM furnace_runs WHERE id=?",
               (incident["run_id"],))[0]
    seg2 = _raw(incident["db_path"],
                "SELECT * FROM anneal_curves WHERE run_id=? AND segment_no=2",
                (incident["run_id"],))[0]
    seg3 = _seg3(incident)
    assert run["run_code"] == "F-06"
    assert int(run["fan_feedback_ok"]) == 0          # 反馈灯灭
    assert int(run["current_segment_no"]) == 2        # 正式段号停在段二
    assert seg2["segment_status"] == "finished"      # 段二结束
    assert int(seg2["fan_feedback_ok"]) == 0
    assert seg3["segment_status"] == "running"       # 段三却被画成/写成进行中
    residue = _raw(
        incident["db_path"],
        "SELECT * FROM segment_chronicles WHERE event_type='segment_opened' "
        "AND segment_no=3 AND fan_feedback_ok=0",
    )
    assert len(residue) == 1                        # 编年里那条无反馈开段留痕


# ---------------------------------------------------------------------------
# 1. 甲：反馈断开时，退火曲线服务不得推进段号（核心失败测）
# ---------------------------------------------------------------------------
def test_jia_01_activate_blocked_when_fan_broken_segment_number_stays_at_two(incident):
    before = _raw(incident["db_path"],
                  "SELECT segment_no, segment_status, fan_feedback_ok, started_at,"
                  " logged_to_kiln FROM anneal_curves WHERE run_id=? ORDER BY segment_no",
                  (incident["run_id"],))
    result = anneal_svc.activate_next_segment(incident["run_id"], 2)
    assert result.get("ok") is False
    assert "风机" in str(result.get("reason") or result.get("code") or "")

    # 权威段号必须停在断讯前的第二段
    assert _pointer(incident) == 2
    # 正式段程行零改（状态/反馈/计时起点/入窑标志全部不变）
    after = _raw(incident["db_path"],
                 "SELECT segment_no, segment_status, fan_feedback_ok, started_at,"
                 " logged_to_kiln FROM anneal_curves WHERE run_id=? ORDER BY segment_no",
                 (incident["run_id"],))
    assert after == before
    #  guarded 写路径不得再添任何「开段」编年（事故残留那条带标记，不算服务新写）
    assert _opened_events_since(incident, incident["seed_chronicle_max_id"]) == []

    # 新契约：服务必须能给出同屏一致的段态（段号/反馈/下一段是否允许）
    state = anneal_svc.get_run_segment_state(incident["run_id"])
    assert state is not None
    assert state["current_segment_no"] == 2
    assert state["fan_feedback_ok"] == 0
    assert state["next_segment_no"] == 3
    assert state["next_allowed"] is False
    assert "风机" in (state["block_reason"] or "")

    chronicle = anneal_svc.list_chronicle(incident["run_id"])
    blocked = [e for e in chronicle if e["event_type"] == "segment_blocked"]
    assert blocked, "断讯拦截必须在编年留痕（segment_blocked）"
    assert all(int(e["fan_feedback_ok"]) == 0 for e in blocked)


# ---------------------------------------------------------------------------
# 2. 甲：操作员手动把段号拨到三 / 经参数接口直接置 running，同罪，不得留下段程
# ---------------------------------------------------------------------------
def test_jia_02_manual_dial_to_segment_three_cannot_leave_a_program(decision):
    # 模拟页面/操作员绕过段控直接保存「段三=运行中」（旧 upsert 完全不拦）
    result = anneal_svc.upsert_segment(
        decision["run_id"], 3,
        {
            "hold_minutes": 30,
            "setpoint_celsius": 420.0,
            "cool_rate_c_per_min": 0.3,
            "segment_status": "running",
            "fan_feedback_ok": 0,
        },
    )
    assert result.get("ok") is True  # 参数保存本身可以成功……
    seg3 = _seg3(decision)
    # ……但段控状态绝不能被参数写路径拨成进行中
    assert seg3["segment_status"] == "pending"
    assert seg3["started_at"] is None
    assert _pointer(decision) == 2

    state = anneal_svc.get_run_segment_state(decision["run_id"])
    assert state["next_allowed"] is False
    # 没有任何开段留痕
    opened = _raw(
        decision["db_path"],
        "SELECT COUNT(*) AS c FROM segment_chronicles WHERE event_type='segment_opened'",
    )[0]["c"]
    assert int(opened) == 0


# ---------------------------------------------------------------------------
# 3. 甲：风机恢复后，同一事务路径原子升正：段号 2→3 恰好一次，留痕带正常反馈
# ---------------------------------------------------------------------------
def test_jia_03_fan_recovery_then_atomic_advance_opens_seg3_exactly_once(decision):
    fan = anneal_svc.report_fan_feedback(decision["run_id"], 1, actor="op01")
    assert fan["ok"] is True
    assert _pointer(decision) == 2  # 仅恢复反馈本身不推进段号

    result = anneal_svc.activate_next_segment(decision["run_id"], 2, actor="op01")
    assert result.get("ok") is True, result
    assert _pointer(decision) == 3
    seg3 = _seg3(decision)
    assert seg3["segment_status"] == "running"
    assert seg3["started_at"]  # 保温计时起点只在合法开段时写入
    seg2 = _raw(decision["db_path"],
                "SELECT segment_status FROM anneal_curves WHERE run_id=? AND segment_no=2",
                (decision["run_id"],))[0]
    assert seg2["segment_status"] == "finished"

    opened = _opened_events_since(decision, decision["seed_chronicle_max_id"])
    assert len(opened) == 1
    assert int(opened[0]["segment_no"]) == 3
    assert int(opened[0]["fan_feedback_ok"]) == 1
    assert opened[0]["actor"] == "op01"

    # 重复/过期的开段请求（段号已前进）不得再开一次
    again = anneal_svc.activate_next_segment(decision["run_id"], 2, actor="op01")
    assert again.get("ok") is False
    assert _pointer(decision) == 3
    assert len(_opened_events_since(decision, decision["seed_chronicle_max_id"])) == 1


# ---------------------------------------------------------------------------
# 4. 甲：总览看板的段号口径必须来自同一权威指针（stats 带 runs 明细）
# ---------------------------------------------------------------------------
def test_jia_04_dashboard_stats_reports_f06_stopped_at_segment_two(incident):
    stats = anneal_svc.curve_dashboard()
    runs = {r["run_code"]: r for r in stats.get("runs", [])}
    assert "F-06" in runs
    f06 = runs["F-06"]
    assert int(f06["current_segment_no"]) == 2
    assert int(f06["fan_feedback_ok"]) == 0
    assert f06["current_segment_status"] == "finished"
    assert int(stats.get("blocked_runs", 0)) >= 1
    # 计数口径：非法 running 的段三不得被算成正常运行段
    assert int(f06.get("illegal_running_beyond_pointer", 0)) == 1


def test_jia_05_furnace_run_carries_same_segment_pointer_and_attribution(incident):
    run = furnace_svc.get_run(incident["run_id"])
    assert run["run_code"] == "F-06"
    assert run["furnace_lane"] == "六号线"          # 机次归属炉线
    assert int(run["current_segment_no"]) == 2      # 开次向导与退火页同一段号
    assert int(run["fan_feedback_ok"]) == 0
    listed = {r["id"]: r for r in furnace_svc.list_runs()}
    assert int(listed[incident["run_id"]]["current_segment_no"]) == 2


# ---------------------------------------------------------------------------
# 5. 甲：窑位锁服务里这段管子占着的位置仍被持有；出窑侧不得提前引用该程控
# ---------------------------------------------------------------------------
def test_jia_06_slot_position_still_locked_and_shipping_not_transferable(incident):
    slots = ship_svc.list_slots()
    slot = next(s for s in slots if s["slot_code"] == F06_SLOT_CODE)
    assert int(slot["occupied_count"]) == 24
    assert slot["lock_owner"] == "f06-line"

    # 别人抢这个窑位必须被窑位锁服务拒绝
    race = mutex_locks.try_acquire_slot_lock(F06_SLOT_CODE, "transfer-team", ttl_seconds=60)
    assert race["ok"] is False
    assert race.get("holder") == "f06-line"

    # 出窑批次能关联到 F-06 与该窑位，但段程未放行 → 不得标成可转移
    lots = ship_svc.list_lots()
    lot = next(l for l in lots if l["lot_code"] == F06_LOT_CODE)
    assert lot["run_code"] == "F-06"
    assert lot["slot_code"] == F06_SLOT_CODE
    assert lot["ship_status"] == "in_kiln"
    assert lot.get("anneal_transferable") is False
    assert "风机" in str(lot.get("anneal_gate_reason") or "")

    # 盖合格章等出窑动作也不得把这段未允许的程控当成已走完
    stamp = ship_svc.apply_pass_stamp(incident["lot_id"], 70.0, stamper_id=2)
    assert stamp.get("ok") is False
