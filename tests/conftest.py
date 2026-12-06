# -*- coding: utf-8 -*-
"""pytest 全局环境：在任何 backend 模块导入前固定使用独立测试库，
避免 gd_f06_* 测试与 test_smoke 因模块导入顺序/全局 DB_PATH 污染而
误用 root 属主的开发库 data/glassdraw.db（只读）。

各 gd_f06 用例仍会通过 monkeypatch backend.db.connection.DB_PATH 使用各自临时库；
本自动夹具保证每个用例结束后全局路径回到测试库。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = ROOT / "data" / "test_glassdraw.db"

os.environ.setdefault("GLASSDRAW_DB", str(TEST_DB))


@pytest.fixture(autouse=True)
def _pin_test_db_path(monkeypatch):
    from backend.db import connection as conn_mod

    monkeypatch.setattr(conn_mod, "DB_PATH", os.environ["GLASSDRAW_DB"])
    yield
