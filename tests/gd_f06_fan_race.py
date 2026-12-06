# -*- coding: utf-8 -*-
"""
gd_f06_fan_race.py — glassdraw-06（F-06）争用失败测。

核对两类并发到达：
  R1 风机反馈仍为断时，两个开段请求同时到达 → 两笔都不许把段三开成功；
     段号停在 2，段三保持 pending，编年无 segment_opened。
  R2 开段请求与「风机恢复写入」同时到达 → 事务串行化后的状态必须线性一致：
     要么反馈写入先提交（fan=1）且开段恰好成功一次（指针 3、段三 running、
     恰一条 opened 留痕），要么开段先读到断讯被拒（指针仍 2）；
     绝不允许「指针已到 3 而风机反馈为断」或两笔各开一次。
  R3 经真实 HTTP（uvicorn 线程 + 双并发 POST）复现 R1 的端到端版本。

红阶段（修复前）本文件应当见红：新事务门禁/反馈写入/段态契约尚不存在。
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

from backend.anneal import service as anneal_svc  # noqa: E402
from backend.db import connection as conn_mod  # noqa: E402

# 复用 jia 测里的 F-06 夹具构造器（同目录、各自可独立运行；这里直接导入）
import sys  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
from gd_f06_fan_jia import build_f06_database  # noqa: E402


def _count_opened(db_path: str, run_id: int) -> int:
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM segment_chronicles "
                "WHERE run_id=? AND event_type='segment_opened'",
                (run_id,),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def _pointer_and_seg3(db_path: str, run_id: int) -> tuple[int, str]:
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ptr = int(
            conn.execute(
                "SELECT current_segment_no FROM furnace_runs WHERE id=?", (run_id,)
            ).fetchone()[0]
        )
        status = conn.execute(
            "SELECT segment_status FROM anneal_curves WHERE run_id=? AND segment_no=3",
            (run_id,),
        ).fetchone()[0]
        return ptr, status
    finally:
        conn.close()


def _run_two_threads(fn_a, fn_b):
    barrier = threading.Barrier(2)
    out: dict = {"a": None, "b": None, "err_a": None, "err_b": None}

    def wrap(key, fn):
        try:
            barrier.wait(timeout=10)
            out[key] = fn()
        except Exception as exc:  # noqa: BLE001
            out[f"err_{key}"] = repr(exc)

    ta = threading.Thread(target=wrap, args=("a", fn_a))
    tb = threading.Thread(target=wrap, args=("b", fn_b))
    ta.start(); tb.start()
    ta.join(timeout=30); tb.join(timeout=30)
    assert not ta.is_alive() and not tb.is_alive(), "并发线程超时未结束"
    return out


# ---------------------------------------------------------------------------
# R1：风机断 + 双开段并发（服务层，真实 sqlite 连接/事务）
# ---------------------------------------------------------------------------
def test_race_r1_two_concurrent_activates_both_rejected_when_fan_broken(tmp_path, monkeypatch):
    db_path = tmp_path / "race_r1.db"
    ctx = build_f06_database(db_path, corrupt_snapshot=False)
    monkeypatch.setattr(conn_mod, "DB_PATH", ctx["db_path"])
    out = _run_two_threads(
        lambda: anneal_svc.activate_next_segment(ctx["run_id"], 2),
        lambda: anneal_svc.activate_next_segment(ctx["run_id"], 2),
    )
    assert out["err_a"] is None and out["err_b"] is None, out
    ra, rb = out["a"], out["b"]
    assert ra.get("ok") is False, ra
    assert rb.get("ok") is False, rb
    assert "风机" in str(ra.get("reason") or "")
    assert "风机" in str(rb.get("reason") or "")

    ptr, seg3_status = _pointer_and_seg3(ctx["db_path"], ctx["run_id"])
    assert ptr == 2                      # 段号停在断讯前那一段
    assert seg3_status == "pending"     # 段三没有被开
    assert _count_opened(ctx["db_path"], ctx["run_id"]) == 0

    state = anneal_svc.get_run_segment_state(ctx["run_id"])
    assert state["current_segment_no"] == 2
    assert state["fan_feedback_ok"] == 0
    assert state["next_allowed"] is False


# ---------------------------------------------------------------------------
# R2：开段请求 与 风机恢复写入 同时到达（多轮，校验线性一致不变量）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("round_no", range(6))
def test_race_r2_activate_vs_fan_recovery_serializable_invariant(tmp_path, monkeypatch, round_no):
    db_path = tmp_path / f"race_r2_{round_no}.db"
    ctx = build_f06_database(db_path, corrupt_snapshot=False)
    monkeypatch.setattr(conn_mod, "DB_PATH", ctx["db_path"])
    out = _run_two_threads(
        lambda: anneal_svc.activate_next_segment(ctx["run_id"], 2, actor="race"),
        lambda: anneal_svc.report_fan_feedback(ctx["run_id"], 1, actor="race-fan"),
    )
    assert out["err_a"] is None, f"activate 线程异常: {out['err_a']}"
    assert out["err_b"] is None, f"fan 写入线程异常: {out['err_b']}"

    state = anneal_svc.get_run_segment_state(ctx["run_id"])
    ptr = int(state["current_segment_no"])
    fan = int(state["fan_feedback_ok"])
    opened = _count_opened(ctx["db_path"], ctx["run_id"])

    # 核心不变量：风机断着的时候，段号绝不可能已前进到三
    assert not (ptr == 3 and fan == 0), f"非法线性化: ptr={ptr} fan={fan}"
    # 段三最多被开一次（两笔不能各开成功）
    assert opened <= 1, f"段三开段留痕 {opened} 条，疑似两笔都开成功"

    if ptr == 3:
        assert fan == 1
        assert state["next_segment_no"] == 4 or state["current_segment_status"] == "running"
        seg3 = [s for s in state["segments"] if s["segment_no"] == 3][0]
        assert seg3["segment_status"] == "running"
        assert opened == 1
    else:
        assert ptr == 2
        assert fan in (0, 1)


# ---------------------------------------------------------------------------
# R3：真实 HTTP 双并发 POST（uvicorn 后台线程），端到端核对
# ---------------------------------------------------------------------------
def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _http_request(method: str, url: str, token: str | None = None,
                  body: dict | None = None, timeout: float = 15.0):
    data = json.dumps(body or {}).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"detail": raw}


def test_race_r3_http_double_activate_over_real_server(tmp_path, monkeypatch):
    import uvicorn
    from backend.main import app

    db_path = tmp_path / "race_r3.db"
    ctx = build_f06_database(db_path, corrupt_snapshot=False)
    monkeypatch.setattr(conn_mod, "DB_PATH", ctx["db_path"])

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error",
                            lifespan="on")
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, name="gd06-uvicorn", daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                status, _ = _http_request("GET", f"{base}/api/health")
                if status == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        else:  # pragma: no cover
            pytest.fail("uvicorn 测试服务器未就绪")

        status, login = _http_request(
            "POST", f"{base}/api/v1/auth/login",
            body={"username": "op01", "password": "op01"},
        )
        assert status == 200, login
        token = login["token"]

        url = f"{base}/api/v1/anneal/runs/{ctx['run_id']}/segments/2/activate"
        barrier = threading.Barrier(2)
        results: list[tuple[int, dict]] = []
        rlock = threading.Lock()

        def fire():
            barrier.wait(timeout=10)
            st, body = _http_request("POST", url, token=token)
            with rlock:
                results.append((st, body))

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(fire), pool.submit(fire)]
            for f in futs:
                f.result(timeout=30)

        assert len(results) == 2
        for st, body in results:
            assert st == 400, (st, body)
            detail = body.get("detail")
            text = json.dumps(detail, ensure_ascii=False) if not isinstance(detail, str) else detail
            assert "风机" in text, body

        ptr, seg3_status = _pointer_and_seg3(ctx["db_path"], ctx["run_id"])
        assert ptr == 2
        assert seg3_status == "pending"
        assert _count_opened(ctx["db_path"], ctx["run_id"]) == 0
    finally:
        server.should_exit = True
        server_thread.join(timeout=15)
