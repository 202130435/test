import sys
import time
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

import launcher
from paper_runner import BASE_DIR, PaperRunnerManager
import web_app


def _sleep_command(symbol, _pair, _db_path):
    return [
        sys.executable,
        "-c",
        f"import time; print('started {symbol}', flush=True); time.sleep(30)",
    ]


def _failing_command(symbol, _pair, _db_path):
    return [
        sys.executable,
        "-c",
        f"import sys; print('{symbol} failed: HTTP 451 restricted', file=sys.stderr, flush=True); sys.exit(1)",
    ]


def _fake_request(host="127.0.0.1"):
    return SimpleNamespace(client=SimpleNamespace(host=host))


def test_runner_manager_lifecycle_and_partial_stop(tmp_path):
    manager = PaperRunnerManager(
        lambda: tmp_path / "data",
        command_builder=_sleep_command,
    )
    try:
        initial = manager.status()
        assert initial["enabled"] is True
        assert initial["running"] is False

        started = manager.start(["BTC", "eth"])
        assert started["running"] is True
        assert started["running_symbols"] == ["BTC", "ETH"]
        assert started["workers"]["SOL"]["state"] == "stopped"
        btc_pid = started["workers"]["BTC"]["pid"]
        assert btc_pid is not None

        # Re-starting an already running symbol is idempotent.
        again = manager.start(["BTC"])
        assert again["workers"]["BTC"]["pid"] == btc_pid

        # Stop only BTC; ETH continues running.
        partial = manager.stop(["BTC"])
        assert partial["workers"]["BTC"]["state"] == "stopped"
        assert partial["workers"]["ETH"]["state"] == "running"
        assert partial["running_symbols"] == ["ETH"]

        stopped = manager.stop_all()
        assert stopped["running"] is False
        assert stopped["running_symbols"] == []
        assert stopped["workers"]["ETH"]["state"] == "stopped"
    finally:
        manager.stop_all()


def test_runner_manager_captures_unexpected_worker_error(tmp_path):
    manager = PaperRunnerManager(
        lambda: tmp_path / "data",
        command_builder=_failing_command,
    )
    try:
        manager.start(["SOL"])
        deadline = time.monotonic() + 3.0
        status = manager.status()
        while status["workers"]["SOL"]["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
            status = manager.status()

        sol = status["workers"]["SOL"]
        assert sol["state"] == "error"
        assert sol["exit_code"] == 1
        assert "HTTP 451" in (sol["last_log"] or "")
    finally:
        manager.stop_all()


def test_runner_manager_validation_and_disabled_mode(tmp_path):
    disabled = PaperRunnerManager(
        lambda: tmp_path / "data",
        enabled_getter=lambda: False,
        command_builder=_sleep_command,
    )
    with pytest.raises(PermissionError):
        disabled.start(["BTC"])

    enabled = PaperRunnerManager(
        lambda: tmp_path / "data",
        command_builder=_sleep_command,
    )
    with pytest.raises(ValueError):
        enabled.start([])
    with pytest.raises(ValueError):
        enabled.start(["DOGE"])


def test_web_app_runner_endpoints_and_security_guards(tmp_path, monkeypatch):
    manager = PaperRunnerManager(
        lambda: tmp_path / "data",
        enabled_getter=web_app._runner_enabled,
        command_builder=_sleep_command,
    )
    monkeypatch.setattr(web_app, "runner_manager", manager)
    monkeypatch.setenv("PAPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PAPER_RUNNER_ENABLED", "true")

    try:
        # Remote IP must be blocked even when runner is enabled.
        with pytest.raises(HTTPException) as remote_err:
            web_app.runner_start_api(
                _fake_request("203.0.113.10"),
                web_app.RunnerControlRequest(symbols=["BTC"]),
            )
        assert remote_err.value.status_code == 403

        # Invalid symbol returns HTTP 400.
        with pytest.raises(HTTPException) as bad_sym:
            web_app.runner_start_api(
                _fake_request("127.0.0.1"),
                web_app.RunnerControlRequest(symbols=["XRP"]),
            )
        assert bad_sym.value.status_code == 400

        # Local start & dashboard status integration.
        start_resp = web_app.runner_start_api(
            _fake_request("127.0.0.1"),
            web_app.RunnerControlRequest(symbols=["BTC"]),
        )
        assert start_resp.status_code == 200
        dashboard = web_app.build_dashboard(tmp_path / "data")
        assert dashboard["runner"]["running"] is True
        assert dashboard["runner"]["running_symbols"] == ["BTC"]

        # Local stop.
        stop_resp = web_app.runner_stop_api(_fake_request("127.0.0.1"))
        assert stop_resp.status_code == 200
        assert web_app.build_dashboard(tmp_path / "data")["runner"]["running"] is False

        # Read-only mode blocks start with 403.
        monkeypatch.setenv("PAPER_RUNNER_ENABLED", "false")
        assert web_app.build_dashboard(tmp_path / "data")["runner"]["enabled"] is False
        with pytest.raises(HTTPException) as ro_err:
            web_app.runner_start_api(_fake_request("127.0.0.1"))
        assert ro_err.value.status_code == 403
    finally:
        manager.stop_all()


def test_launcher_reuses_existing_server_or_starts_uvicorn(tmp_path, monkeypatch):
    opened_urls = []
    uvicorn_calls = []
    monkeypatch.setattr(launcher.webbrowser, "open", opened_urls.append)
    monkeypatch.setattr(
        launcher.uvicorn,
        "run",
        lambda *args, **kwargs: uvicorn_calls.append((args, kwargs)),
    )

    # Case 1: Server already running -> opens browser and skips uvicorn.run.
    monkeypatch.setattr(launcher, "is_server_running", lambda *a, **kw: True)
    rc = launcher.main(["--port", "18080", "--data-dir", str(tmp_path / "d1")])
    assert rc == 0
    assert opened_urls == ["http://127.0.0.1:18080"]
    assert uvicorn_calls == []

    # Case 2: Fresh launch -> configures env and runs uvicorn.
    opened_urls.clear()
    monkeypatch.setattr(launcher, "is_server_running", lambda *a, **kw: False)
    rc = launcher.main(
        ["--port", "18081", "--data-dir", str(tmp_path / "d2"), "--no-browser"]
    )
    assert rc == 0
    assert len(uvicorn_calls) == 1
    assert (tmp_path / "d2").is_dir()


def test_one_click_launcher_scripts_exist():
    assert (BASE_DIR / "start.bat").is_file()
    assert (BASE_DIR / "start.command").is_file()
    assert (BASE_DIR / "launcher.py").is_file()
