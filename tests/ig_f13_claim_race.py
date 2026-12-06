"""inkgrind-13 · 争用失败测：两张工票并发同时抢二号釜。

与串行测试不同，本文件在测试进程内拉起真实 uvicorn + 真实 HTTP 并发
（两个线程经 Barrier 同时发出 /api/kettles/2/claim），并直接复用
仓库根目录的并发脚本 race_ig_f13_claim_duel.run_duel。

红态症状（修复前）：两张工票的抢牌请求都被釜收下（均 200），
牌匣出现两张已生效牌、看板双格亮。
修复后口径：无论 jia 还是 yi，并发争用下二号釜始终只有一张正式牌；
jia 败者 409 回滚，yi 败者 202 留影子条。两套口径分别起全新库验证，
不得混用。
"""

from __future__ import annotations

import os
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

import backend.sqlite_boot as boot


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@contextmanager
def live_inkgrind_server(tmp_path: Path):
    """在后台线程启动真实 uvicorn，使用独立临时 SQLite 库。"""
    db_path = tmp_path / f"race_f13_{os.getpid()}_{time.time_ns()}.sqlite3"
    old_env = os.environ.get("INKGRIND_DB")
    os.environ["INKGRIND_DB"] = str(db_path)

    old_shared = boot._shared_db
    boot._shared_db = None
    db = boot.Database(str(db_path))  # 建表 + 种子（含 mixer01/mixer02）
    boot._shared_db = db

    import uvicorn
    from backend.main import app

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port,
                            log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # 后台线程不能装信号处理器
    thread = threading.Thread(target=server.run, name="f13-race-uvicorn", daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    healthy = False
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/api/health", timeout=1)
            if r.status_code == 200:
                healthy = True
                break
        except httpx.HTTPError:
            time.sleep(0.15)
    if not healthy:
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("race uvicorn server failed to start")

    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        db.close()
        boot._shared_db = old_shared
        if old_env is None:
            os.environ.pop("INKGRIND_DB", None)
        else:
            os.environ["INKGRIND_DB"] = old_env
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(db_path) + suffix).unlink()
            except OSError:
                pass


@pytest.mark.parametrize("policy", ["jia", "yi"])
def test_concurrent_duel_one_kettle_one_card(tmp_path, policy):
    import race_ig_f13_claim_duel as duel

    with live_inkgrind_server(tmp_path) as base_url:
        verdict = duel.run_duel(base_url, policy=policy, kettle_no=2, timeout=25.0)

    # 先把证据打出来，红/绿排查都能看到两路真实状态
    print("\n" + verdict.render())

    assert verdict.statuses.get("A") in (200, 202, 409), verdict.statuses
    assert verdict.statuses.get("B") in (200, 202, 409), verdict.statuses
    assert verdict.ok, "并发决斗违反口径：\n" + verdict.render()

    # 关键不变量以脚本采集到的 API 事实为准（牌匣 + 看板 + 调度队列三处交叉核对）
    assert verdict.board_cell is not None
    assert verdict.board_cell["lit_count"] == 1
    assert verdict.board_cell["dual_lit"] is False
