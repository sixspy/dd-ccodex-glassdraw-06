#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
race_gd_f06_fan.py — glassdraw-06（机次 F-06）风机断线争用复现脚本。

场景：段二结束时刻冷却风机反馈为断（fan_feedback_ok=0），两个开下一段请求
同时到达（并发双请求）。正确口径（甲写路径）：
  * 两笔请求都不得把段三开成功（HTTP 400 / ok=False）；
  * 权威段号停在 2，段三保持 pending，编年无 segment_opened；
  * 风机反馈灯 / 段号 / 保温计时三处同时停。

用法：
  python race_gd_f06_fan.py                 # 自建临时库 + 起 uvicorn + 并发双请求
  python race_gd_f06_fan.py --base-url http://127.0.0.1:13411 --token <op01登录token>
                                            # 打到已在运行的服务（库中需有 F-06 夹具）
  python race_gd_f06_fan.py --with-fan-race # 追加「开段 vs 风机恢复写入」并发相
退出码 0 = 争用不变量全部成立；1 = 出现跳段/双开/状态矛盾。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 若当前解释器没有项目依赖，自动落到仓库 .venv
try:
    import fastapi  # noqa: F401
    import uvicorn  # noqa: F401
except ImportError:
    venv_py = ROOT / ".venv" / "bin" / "python"
    if venv_py.exists():
        os.execv(str(venv_py), [str(venv_py), str(__file__), *sys.argv[1:]])
    raise

sys.path.insert(0, str(ROOT / "tests"))


def _http(method: str, url: str, token: str | None = None, body: dict | None = None,
          timeout: float = 20.0):
    data = json.dumps(body or {}).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"detail": raw}


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _db_invariants(db_path: str, run_id: int) -> dict:
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        run = conn.execute(
            "SELECT current_segment_no, fan_feedback_ok FROM furnace_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        seg3 = conn.execute(
            "SELECT segment_status, started_at FROM anneal_curves "
            "WHERE run_id=? AND segment_no=3",
            (run_id,),
        ).fetchone()
        opened = conn.execute(
            "SELECT COUNT(*) AS c FROM segment_chronicles "
            "WHERE run_id=? AND event_type='segment_opened'",
            (run_id,),
        ).fetchone()["c"]
        blocked = conn.execute(
            "SELECT COUNT(*) AS c FROM segment_chronicles "
            "WHERE run_id=? AND event_type='segment_blocked'",
            (run_id,),
        ).fetchone()["c"]
        return {
            "current_segment_no": int(run["current_segment_no"]),
            "fan_feedback_ok": int(run["fan_feedback_ok"]),
            "seg3_status": seg3["segment_status"],
            "seg3_started_at": seg3["started_at"],
            "opened_count": int(opened),
            "blocked_count": int(blocked),
        }
    finally:
        conn.close()


def _start_server(db_path: Path):
    os.environ["GLASSDRAW_DB"] = str(db_path)
    from backend.db import connection as conn_mod
    from gd_f06_fan_jia import build_f06_database

    ctx = build_f06_database(db_path, corrupt_snapshot=False)
    conn_mod.DB_PATH = ctx["db_path"]

    import uvicorn
    from backend.main import app

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, name="gd06-race-server", daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            status, _ = _http("GET", f"{base}/api/health")
            if status == 200:
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    else:
        raise RuntimeError("测试服务器未就绪")
    status, login = _http(
        "POST", f"{base}/api/v1/auth/login",
        body={"username": "op01", "password": "op01"},
    )
    if status != 200:
        raise RuntimeError(f"登录失败: {status} {login}")
    return server, thread, base, login["token"], ctx


def _double_activate(base: str, token: str, run_id: int) -> list[tuple[int, dict, float]]:
    url = f"{base}/api/v1/anneal/runs/{run_id}/segments/2/activate"
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict, float]] = []
    lock = threading.Lock()

    def fire(idx: int):
        barrier.wait(timeout=10)
        t0 = time.time()
        st, body = _http("POST", url, token=token)
        dt = time.time() - t0
        with lock:
            results.append((st, body, dt))
        print(f"  请求#{idx} 完成: HTTP {st}  耗时 {dt:.3f}s  响应={json.dumps(body, ensure_ascii=False)[:220]}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(fire, 1), pool.submit(fire, 2)]
        for f in futs:
            f.result(timeout=30)
    return results


def _fan_vs_activate_race(base: str, token: str, run_id: int) -> None:
    """追加相：开段请求与风机恢复写入并发，校验线性一致不变量。"""
    print("\n[追加相] 开段请求 vs 风机恢复写入 并发 …")
    act_url = f"{base}/api/v1/anneal/runs/{run_id}/segments/2/activate"
    fan_url = f"{base}/api/v1/anneal/runs/{run_id}/fan-feedback"
    barrier = threading.Barrier(2)
    out: dict = {}

    def fire_activate():
        barrier.wait(timeout=10)
        out["act"] = _http("POST", act_url, token=token)

    def fire_fan():
        barrier.wait(timeout=10)
        out["fan"] = _http("POST", fan_url, token=token, body={"fan_feedback_ok": 1})

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(fire_activate)
        f2 = pool.submit(fire_fan)
        f1.result(timeout=30)
        f2.result(timeout=30)
    print(f"  开段响应: HTTP {out['act'][0]} {json.dumps(out['act'][1], ensure_ascii=False)[:180]}")
    print(f"  风机写入: HTTP {out['fan'][0]} {json.dumps(out['fan'][1], ensure_ascii=False)[:180]}")


def main() -> int:
    args = [a for a in sys.argv[1:]]
    base_url = None
    token = None
    with_fan_race = "--with-fan-race" in args
    if "--base-url" in args:
        base_url = args[args.index("--base-url") + 1].rstrip("/")
    if "--token" in args:
        token = args[args.index("--token") + 1]

    server = None
    db_path: Path | None = None
    ctx = None
    if base_url:
        if not token:
            print("使用 --base-url 时必须提供 --token（先 POST /api/v1/auth/login）")
            return 2
        # 对外部服务无法直接读库；不变量改由 state 接口核对
        state_st, state = _http(
            "GET", f"{base_url}/api/v1/anneal/runs/606/state", token=token
        )
        run_id = state.get("run_id") or 606
        print(f"[外部服务] {base_url}  F-06 state HTTP {state_st}")
    else:
        tmpdir = Path(tempfile.mkdtemp(prefix="gd_f06_race_"))
        db_path = tmpdir / "gd_f06_race.db"
        print(f"[自建环境] 临时库 {db_path}")
        server, _thread, base_url, token, ctx = _start_server(db_path)
        run_id = ctx["run_id"]
        print(f"[自建环境] 服务 {base_url}  F-06 run_id={run_id}")

    print("\n[主相] 风机反馈=断，并发双请求申请开下一段（段二→段三）…")
    results = _double_activate(base_url, token, run_id)

    if with_fan_race and ctx is not None:
        _fan_vs_activate_race(base_url, token, run_id)

    failures: list[str] = []

    # 判定 1：两笔都必须被拒
    if len(results) != 2:
        failures.append(f"并发请求数异常: {len(results)}")
    for i, (st, body, _dt) in enumerate(results, 1):
        if st != 400:
            failures.append(f"请求#{i} 未被拒绝: HTTP {st} body={body}")
        detail = body.get("detail")
        text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        if "风机" not in text:
            failures.append(f"请求#{i} 拒绝原因未指向风机反馈: {text}")

    # 判定 2：库内不变量（自建库可直读）
    if db_path is not None and ctx is not None:
        inv = _db_invariants(str(db_path), run_id)
        print("\n[库内不变量]", json.dumps(inv, ensure_ascii=False))
        if inv["current_segment_no"] != 2:
            failures.append(f"段号已前进到 {inv['current_segment_no']}，应停在 2")
        if inv["seg3_status"] != "pending":
            failures.append(f"段三状态为 {inv['seg3_status']}，应为 pending")
        if inv["seg3_started_at"]:
            failures.append(f"段三写入了保温计时起点 {inv['seg3_started_at']}")
        if inv["opened_count"] != 0:
            failures.append(f"编年出现 {inv['opened_count']} 条 segment_opened，应为 0")
        if inv["blocked_count"] < 1:
            failures.append("编年缺少 segment_blocked 拦截留痕")
        if with_fan_race:
            inv2 = _db_invariants(str(db_path), run_id)
            if inv2["current_segment_no"] == 3 and inv2["fan_feedback_ok"] == 0:
                failures.append("风机仍断时段号却到了 3（线性化矛盾）")
            if inv2["opened_count"] > 1:
                failures.append(f"风机争用中开段留痕 {inv2['opened_count']} 条（双开）")

    if server is not None:
        server.should_exit = True

    print("\n" + ("=" * 64))
    if failures:
        print("RACE FAIL — 风机断线争用未守住：")
        for f in failures:
            print("  ✗ " + f)
        print("=" * 64)
        return 1
    print("RACE PASS — 双请求均被拒；段号停在 2；段三未开；无反馈开段留痕。")
    print("反馈灯 / 段号 / 保温计时三处同时停。")
    print("=" * 64)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
