# -*- coding: utf-8 -*-
"""
gd_f06_seg_yi.py — glassdraw-06（F-06）页面侧失败测（乙口径：页面不得把未授权的
下一段画成「已启动/运行中」）。

用 Node + jsdom + 真实 Vue 3 加载仓库里的真实前端视图（frontend/js/views/*.js），
API 以场景桩替换，渲染后断言：
  1. 风机反馈断 + 段二结束 + 段三待开时，退火曲线页的风机灯为「断」、当前段停在 2、
     段三徽标是「待启动」而不是「运行中」、段三没有走动的保温计时、开段按钮禁用；
  2. 即使强制点击把开段请求发到服务端并被拒，页面也只报错、绝不乐观把段三画成已开；
  3. 风机恢复且服务端合法推进后，页面才把段三画成「运行中」并启动保温倒计时；
  4. 事故残留快照（段三被旧写路径写成 running 但风机断、指针仍 2）在页面上必须被
     标成「越段·未授权」并冻结计时，而不是照常显示运行中；
  5. 总览看板的段号、炉温开次向导机次表的段号必须与同一权威指针一致（F-06=第2段·风机断）。

先于前端修复运行时本文件应当见红（旧页面没有风机灯/门禁/计时/段号列）。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "tests" / "js_harness" / "anneal_page_harness.mjs"
FRONTEND_ANNEEAL = ROOT / "frontend" / "js" / "views" / "anneal.js"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _curve(no: int, status: str, *, fan: int = 0, hold: int = 30,
           setpoint: float = 420.0, started_at: str | None = None) -> dict:
    return {
        "id": 100 + no,
        "run_id": 606,
        "segment_no": no,
        "hold_minutes": hold,
        "setpoint_celsius": setpoint,
        "cool_rate_c_per_min": 0.3,
        "segment_status": status,
        "fan_feedback_ok": fan,
        "logged_to_kiln": 1 if status == "logged" else 0,
        "started_at": started_at,
    }


DECISION_CURVES = [
    _curve(1, "logged", fan=1, hold=45, setpoint=560.0,
           started_at="2026-12-06T02:05:00Z"),
    _curve(2, "finished", fan=0, hold=40, setpoint=480.0,
           started_at="2026-12-06T02:50:00Z"),
    _curve(3, "pending", fan=0, hold=30, setpoint=420.0),
]

DECISION_STATE = {
    "run_id": 606,
    "run_code": "F-06",
    "furnace_lane": "六号线",
    "current_segment_no": 2,
    "fan_feedback_ok": 0,
    "fan_feedback_at": "2026-12-06T03:29:50Z",
    "current_segment_status": "finished",
    "next_segment_no": 3,
    "next_segment_status": "pending",
    "next_allowed": False,
    "block_reason": "冷却风机反馈断禁开下一段程控",
    "illegal_running_beyond_pointer": [],
}

RECOVERED_STATE = {
    **DECISION_STATE,
    "fan_feedback_ok": 1,
    "fan_feedback_at": _now_iso(),
    "next_allowed": True,
    "block_reason": None,
}

ADVANCED_CURVES = [
    _curve(1, "logged", fan=1, hold=45, setpoint=560.0,
           started_at="2026-12-06T02:05:00Z"),
    _curve(2, "finished", fan=1, hold=40, setpoint=480.0,
           started_at="2026-12-06T02:50:00Z"),
    _curve(3, "running", fan=1, hold=30, setpoint=420.0, started_at=_now_iso()),
]

CORRUPT_CURVES = [
    _curve(1, "logged", fan=1, hold=45, setpoint=560.0,
           started_at="2026-12-06T02:05:00Z"),
    _curve(2, "finished", fan=0, hold=40, setpoint=480.0,
           started_at="2026-12-06T02:50:00Z"),
    _curve(3, "running", fan=0, hold=30, setpoint=420.0, started_at=_now_iso()),
]
CORRUPT_STATE = {
    **DECISION_STATE,
    "illegal_running_beyond_pointer": [3],
}


@pytest.fixture(scope="module")
def node_available():
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过 jsdom 页面渲染测")
    if not (ROOT / "tests" / "js_harness" / "node_modules" / "jsdom").exists():
        pytest.skip("tests/js_harness/node_modules 未安装 jsdom")
    return node


def _run_harness(node: str, tmp_path: Path, scenario: dict) -> dict:
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [node, str(HARNESS), str(scenario_path), str(ROOT)],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=str(ROOT),
    )
    assert proc
    try:
        report = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:  # pragma: no cover
        raise AssertionError(
            f"页面夹具输出无法解析 (rc={proc.returncode})\nSTDOUT:{proc.stdout[-2000:]}\n"
            f"STDERR:{proc.stderr[-2000:]}"
        ) from exc
    if not report.get("ok"):
        raise AssertionError(f"页面夹具执行失败: {report.get('errors')}\nSTDERR:{proc.stderr[-1500:]}")
    return report


def _row(report_anneal: dict, segment: str) -> dict:
    rows = [r for r in report_anneal["rows"] if str(r["segment"]) == str(segment)]
    assert rows, f"曲线表中找不到第 {segment} 段；rows={report_anneal['rows']}"
    return rows[0]


def _activate_button(row: dict) -> dict:
    btns = [b for b in row["buttons"] if "开下一段" in (b["text"] or "")]
    assert btns, f"第 {row['segment']} 段行缺少「开下一段」按钮: {row['buttons']}"
    return btns[0]


# ---------------------------------------------------------------------------
# 1. 断讯决策点：页面不得把段三画成已启动，三处（灯/段号/计时）同时停
# ---------------------------------------------------------------------------
def test_yi_01_broken_fan_page_shows_stop_and_seg3_not_started(node_available, tmp_path):
    scenario = {
        "view": "anneal",
        "curves": DECISION_CURVES,
        "state": DECISION_STATE,
        "chronicle": [
            {"id": 9, "run_id": 606, "segment_no": 3, "event_type": "segment_blocked",
             "fan_feedback_ok": 0, "actor": "op01",
             "detail_json": json.dumps({"reason": "fan_broken"}, ensure_ascii=False),
             "created_at": "2026-12-06T03:31:00Z"},
        ],
    }
    report = _run_harness(node_available, tmp_path, scenario)
    ann = report["anneal"]

    # 反馈灯：灭（断）
    assert ann["fanLamp"] is not None, "退火曲线页必须渲染风机反馈灯 [data-fan-lamp]"
    assert ann["fanLamp"]["state"] == "broken"
    assert "断" in ann["fanLamp"]["text"]

    # 当前段号停在 2，且同一屏能看到下一段被禁
    assert ann["currentSegment"] is not None
    assert "2" in ann["currentSegment"]
    assert "冷却风机反馈断" in ann["pageText"]

    # 段三徽标必须是「待启动」，绝不能是运行中/已启动
    seg3 = _row(ann, 3)
    assert seg3["badge"] == "待启动", f"段三状态徽标被画成 {seg3['badge']!r}"
    assert "运行中" not in (seg3["badge"] or "")
    assert "已启动" not in (seg3["badge"] or "")

    # 段三没有走动的保温计时
    assert seg3["timer"] is None or seg3["timer"]["active"] is False

    # 段二（当前段）的开段按钮必须禁用
    seg2 = _row(ann, 2)
    btn = _activate_button(seg2)
    assert btn["disabled"] is True, "风机断时当前段的「开下一段」按钮必须禁用"

    # 编年卡片可见拦截留痕
    assert ann["chronicle"] is not None
    joined = " ".join(" ".join(r) for r in ann["chronicle"])
    assert "segment_blocked" in joined or "拦截" in joined or "断" in joined


# ---------------------------------------------------------------------------
# 2. 强制点击（模拟旧客户端/直连请求）被服务端拒绝：页面报错且不乐观跳段
# ---------------------------------------------------------------------------
def test_yi_02_force_click_rejected_by_server_keeps_seg3_stopped(node_available, tmp_path):
    scenario = {
        "view": "anneal",
        "curves": DECISION_CURVES,
        "state": DECISION_STATE,
        "chronicle": [],
        "click": {"rowSegment": 2, "buttonTextIncludes": "开下一段", "force": True},
        "activate": {"mode": "reject", "message": "冷却风机反馈断禁开下一段程控"},
    }
    report = _run_harness(node_available, tmp_path, scenario)
    ann = report["anneal"]

    assert report["click"] is not None
    assert report["click"]["disabled"] is True  # 页面门禁本来就禁用了它
    assert ann["calls"]["activate"] == [[1, 2]]  # 强制派发仍发出了开段请求

    err_alerts = [a for a in ann["alerts"] if "error" in a["cls"]]
    assert err_alerts and any("风机" in a["text"] for a in err_alerts), ann["alerts"]

    seg3 = _row(ann, 3)
    assert seg3["badge"] == "待启动"
    assert seg3["timer"] is None or seg3["timer"]["active"] is False


# ---------------------------------------------------------------------------
# 3. 风机恢复 + 服务端合法推进后：页面才把段三画成运行中并启动保温倒计时
# ---------------------------------------------------------------------------
def test_yi_03_recovered_advance_paints_seg3_running_with_hold_timer(node_available, tmp_path):
    scenario = {
        "view": "anneal",
        "curves": DECISION_CURVES,
        "state": RECOVERED_STATE,
        "chronicle": [],
        "click": {"rowSegment": 2, "buttonTextIncludes": "开下一段", "force": False},
        "activate": {
            "mode": "resolve",
            "result": {"ok": True, "current_segment_no": 3},
            "refreshCurves": ADVANCED_CURVES,
            "refreshState": {
                **RECOVERED_STATE,
                "current_segment_no": 3,
                "current_segment_status": "running",
                "next_segment_no": 4,
                "next_segment_status": None,
                "next_allowed": False,
                "block_reason": None,
            },
        },
    }
    report = _run_harness(node_available, tmp_path, scenario)
    ann = report["anneal"]

    assert report["click"] and report["click"]["disabled"] is False
    assert ann["calls"]["activate"] == [[1, 2]]

    assert ann["fanLamp"] and ann["fanLamp"]["state"] == "ok"
    seg3 = _row(ann, 3)
    assert seg3["badge"] == "运行中"
    assert seg3["timer"] is not None and seg3["timer"]["active"] is True
    assert re.search(r"\d{1,2}:\d{2}", seg3["timer"]["text"]), seg3["timer"]

    ok_alerts = [a for a in ann["alerts"] if "ok" in a["cls"]]
    assert ok_alerts, "合法开段后应有成功提示"


# ---------------------------------------------------------------------------
# 4. 事故残留快照：段三被旧路径写成 running 但反馈断、指针仍 2 → 页面判越段并冻结计时
# ---------------------------------------------------------------------------
def test_yi_04_corrupt_snapshot_seg3_marked_unauthorized_and_timer_frozen(node_available, tmp_path):
    scenario = {
        "view": "anneal",
        "curves": CORRUPT_CURVES,
        "state": CORRUPT_STATE,
        "chronicle": [],
    }
    report = _run_harness(node_available, tmp_path, scenario)
    ann = report["anneal"]
    seg3 = _row(ann, 3)
    assert seg3["badge"] not in ("运行中", "已启动"), seg3["badge"]
    assert ("越段" in (seg3["badge"] or "")) or ("未授权" in (seg3["badge"] or ""))
    assert seg3["timer"] is not None and seg3["timer"]["active"] is False
    assert "冻结" in (seg3["timer"]["text"] or "") or "未授权" in ann["pageText"]
    assert "冷却风机反馈断" in ann["pageText"]


# ---------------------------------------------------------------------------
# 5. 总览看板的段号必须与退火页同一权威口径（F-06 停在第 2 段·风机断）
# ---------------------------------------------------------------------------
def test_yi_05_dashboard_segment_number_consistent(node_available, tmp_path):
    scenario = {
        "view": "dashboard",
        "overview": {
            "furnace": {"active_runs": 1, "closed_runs": 1, "below_line_runs": 0,
                        "min_line_celsius": 1180.0},
            "anneal": {
                "broken_segments": 0, "running_segments": 1, "logged_segments": 1,
                "blocked_runs": 1,
                "runs": [{
                    "run_id": 606, "run_code": "F-06", "furnace_lane": "六号线",
                    "batch_status": "active", "current_segment_no": 2,
                    "fan_feedback_ok": 0, "current_segment_status": "finished",
                    "illegal_running_beyond_pointer": 0,
                }],
            },
            "gauges": {"pending_samples": 1, "bad_reads": 1, "avg_wall_mm": 1.42},
            "shipping": {"stamped_lots": 1, "in_kiln_lots": 2,
                         "slots": [{"slot_code": "K-F06", "occupied_count": 24,
                                    "capacity_tubes": 60}]},
        },
    }
    report = _run_harness(node_available, tmp_path, scenario)
    dash = report["dashboard"]
    assert "F-06" in dash["pageText"]
    assert "第 2 段" in dash["pageText"] or re.search(r"F-06[\s\S]{0,120}2", dash["pageText"])
    assert "风机" in dash["pageText"] and ("断" in dash["pageText"])

    seg_tables = [t for t in dash["tables"] if "当前段" in t["headers"] or t["marker"] == "segments"]
    assert seg_tables, "总览看板必须有带「当前段」列的机次段号表"
    f06_rows = [r for t in seg_tables for r in t["bodyRows"] if any("F-06" in c for c in r)]
    assert f06_rows and any("2" in c for c in f06_rows[0])


# ---------------------------------------------------------------------------
# 6. 炉温开次向导机次表上的段号必须一致（F-06 第 2 段·风机断）
# ---------------------------------------------------------------------------
def test_yi_06_furnace_wizard_segment_column_consistent(node_available, tmp_path):
    scenario = {
        "view": "furnace",
        "runs": [
            {"id": 606, "run_code": "F-06", "furnace_lane": "六号线",
             "target_celsius": 1210.0, "actual_peak_celsius": 1212.5,
             "draw_speed_mm_min": 14.0, "batch_status": "active",
             "current_segment_no": 2, "fan_feedback_ok": 0},
            {"id": 1, "run_code": "FR-20260403-0001", "furnace_lane": "一号线",
             "target_celsius": 1210.0, "actual_peak_celsius": 1213.5,
             "batch_status": "active", "current_segment_no": 2, "fan_feedback_ok": 1},
        ],
    }
    report = _run_harness(node_available, tmp_path, scenario)
    furnace = report["furnace"]
    runs_tables = [t for t in furnace["tables"] if "机次号" in t["headers"]]
    assert runs_tables, "炉温开次向导必须保留在运机次表"
    headers = runs_tables[0]["headers"]
    assert "当前段" in headers, f"向导机次表缺少「当前段」列: {headers}"
    f06 = [r for r in runs_tables[0]["bodyRows"] if any("F-06" in c for c in r)]
    assert f06, "向导机次表缺少 F-06 行"
    row_text = " ".join(f06[0])
    assert "2" in row_text and "风机断" in row_text, row_text


# ---------------------------------------------------------------------------
# 7. 不依赖 Node 的源码契约兜底：门禁/灯/计时/段号列必须真实存在于前端源码
# ---------------------------------------------------------------------------
def test_yi_07_frontend_source_contains_fan_gate_contract():
    src = FRONTEND_ANNEEAL.read_text(encoding="utf-8")
    api_src = (ROOT / "frontend" / "js" / "api.js").read_text(encoding="utf-8")
    assert "data-fan-lamp" in src
    assert "data-fan-state" in src
    assert "data-hold-timer" in src
    assert "data-current-segment" in src
    assert "setFanFeedback" in api_src and "fan-feedback" in api_src
    assert "runState" in api_src and "chronicle" in api_src
    # 页面只允许把服务端刷新回来的状态交给徽标渲染，不得本地乐观写 running
    assert "curves.value = curves.value" in src or "refresh" in src
    dashboard_src = (ROOT / "frontend" / "js" / "views" / "dashboard.js").read_text(encoding="utf-8")
    wizard_src = (ROOT / "frontend" / "js" / "views" / "furnace-wizard.js").read_text(encoding="utf-8")
    assert "current_segment_no" in dashboard_src
    assert "current_segment_no" in wizard_src
