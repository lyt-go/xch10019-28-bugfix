"""测试工具：临时数据库、真实 uvicorn 子进程和进程中断模拟。"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest

BACKEND = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ServerHandle:
    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.process: subprocess.Popen | None = None
        self.env = {
            **os.environ,
            "WORKBENCH_DB": str(tmp_path / "workbench.sqlite3"),
            "WORKBENCH_DELIVERY_DIR": str(tmp_path / "files"),
            "PYTHONPATH": str(BACKEND),
        }
        self.env.pop("ROUTE_DELIVERY_CRASH_AFTER_SAVE", None)

    def start(self) -> None:
        self.process = subprocess.Popen(
            [
                str(BACKEND / ".venv" / "bin" / "python"),
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=str(BACKEND),
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                response = httpx.get(f"{self.base_url}/api/health", timeout=0.5)
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.1)
        raise RuntimeError("测试服务未能启动")

    def stop(self) -> None:
        if self.process is None:
            return
        self.process.kill()
        self.process.wait(timeout=10)
        self.process = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def request(self, method: str, path: str, **kwargs) -> httpx.Response | None:
        try:
            return httpx.request(method, f"{self.base_url}{path}", timeout=10, **kwargs)
        except httpx.HTTPError:
            return None

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs):
        return self.request("POST", path, **kwargs)


@pytest.fixture()
def server(tmp_path):
    handle = ServerHandle(tmp_path)
    handle.start()
    try:
        yield handle
    finally:
        handle.stop()
