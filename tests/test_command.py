"""``aimm webui`` as a user runs it: the real command, on a config in a temporary directory."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _aimm() -> str:
    found = shutil.which("aimm", path=str(Path(sys.executable).parent))
    if found is None:
        pytest.skip("aimm is not installed beside this Python")
    return found


def test_the_command_is_registered() -> None:
    result = subprocess.run(
        [_aimm(), "webui", "--help"], capture_output=True, text=True, check=True
    )
    assert "--port" in result.stdout and "--config" in result.stdout


def test_aimm_webui_serves_the_page(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = tmp_path / "config.toml"
    config.write_text("[monitor]\n")
    port = _free_port()
    env = {**os.environ, "AIMM_HOME": str(home), "HOME": str(tmp_path)}
    env.pop("AIMM_WEBUI_AUTH", None)
    process = subprocess.Popen(
        [_aimm(), "webui", "--base", str(config), "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        while True:
            try:
                health = httpx.get(f"{url}/api/health", timeout=1)
                break
            except httpx.TransportError:
                if time.time() > deadline or process.poll() is not None:
                    raise
                time.sleep(0.2)
        assert health.json() == {"ok": True}
        page = httpx.get(url, timeout=5)
        assert page.status_code == 200 and "AI Marketplace Monitor" in page.text
        status = httpx.get(f"{url}/api/status", timeout=5).json()
        assert [f["id"] for f in status["config_files"]] == ["base"]
    finally:
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=30)
    assert process.returncode == 0, output
    assert f"The web UI is at http://127.0.0.1:{port}" in output.replace("\n", " ")
    # the database and the log are next to the config, never in the real home
    assert (tmp_path / "aimm.db").exists()
