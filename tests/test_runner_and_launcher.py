import json
import sys
import threading
import time
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

import launcher
from paper_runner import BASE_DIR, PaperRunnerManager, _build_child_env
import web_app


def _sleep_command(symbol, _pair, _db_path):
    return [
        sys.executable,
        "-c",
        f"import time; print('started {symbol}', flush=True); time.sleep(30)",
    ]


def _slow_stop_command(symbol, _pair, _db_path):
    return [
        sys.executable,
        "-c",
        (
            "import signal, time; "
            "signal.signal(signal.SIGTERM, lambda *_: None); "
            f"print('slow {symbol}', flush=True); "
            "time.sleep(0.6)"
        ),
    ]


def _failing_command(symbol, _pair, _db_path):
    return [
        sys.executable,
        "-c",
        f"import sys; print('{symbol} failed: HTTP 451 restricted', file=sys.stderr, flush=True); sys.exit(1)",
    ]


class _CaseInsensitiveHeaders(dict):
    def get(self, key, default=None):
        target = key.lower()
        for k, v in self.items():
            if k.lower() == target:
                return v
        return default


def _fake_request(
    host="127.0.0.1",
    *,
    headers=None,
    scheme="http",
):
    default_headers = {
        "host": "127.0.0.1:8080",
        "origin": "http://127.0.0.1:8080",
        "sec-fetch-site": "same-origin",
        "content-type": "application/json",
        "x-coinpilot-token": web_app.RUNNER_CONTROL_TOKEN,
    }
    if headers is not None:
        default_headers.update(headers)
    cleaned = {k: v for k, v in default_headers.items() if v is not None}
    return SimpleNamespace(
        client=SimpleNamespace(host=host),
        headers=_CaseInsensitiveHeaders(cleaned),
        url=SimpleNamespace(scheme=scheme),
    )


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


def test_child_env_whitelist_strips_secrets():
    env = _build_child_env(
        {
            "PATH": "/usr/bin",
            "HTTPS_PROXY": "http://proxy.local:8080",
            "BINANCE_API_KEY": "super-secret-key",
            "BINANCE_API_SECRET": "super-secret-value",
            "RANDOM_SECRET": "nope",
        }
    )
    assert env["PATH"] == "/usr/bin"
    assert env["HTTPS_PROXY"] == "http://proxy.local:8080"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert "BINANCE_API_KEY" not in env
    assert "BINANCE_API_SECRET" not in env
    assert "RANDOM_SECRET" not in env


def test_runner_concurrent_stop_start_and_nonblocking_status(tmp_path, monkeypatch):
    spawn_count = [0]

    def _ordered_command(symbol, pair, db_path):
        spawn_count[0] += 1
        if spawn_count[0] == 1:
            return _slow_stop_command(symbol, pair, db_path)
        return _sleep_command(symbol, pair, db_path)

    manager = PaperRunnerManager(
        lambda: tmp_path / "data",
        command_builder=_ordered_command,
    )
    errors = []
    stop_in_progress = threading.Event()
    orig_close_stdin = PaperRunnerManager._close_stdin

    def _signaling_close_stdin(process):
        stop_in_progress.set()
        return orig_close_stdin(process)

    monkeypatch.setattr(manager, "_close_stdin", _signaling_close_stdin)
    try:
        manager.start(["BTC"])
        status_durations = []

        def _stop_worker():
            try:
                manager.stop(["BTC"])
            except Exception as err:
                errors.append(err)

        def _start_worker():
            try:
                assert stop_in_progress.wait(timeout=5.0)
                manager.start(["BTC"])
            except Exception as err:
                errors.append(err)

        t_stop = threading.Thread(target=_stop_worker)
        t_start = threading.Thread(target=_start_worker)
        t_stop.start()
        t_start.start()

        # status() must remain non-blocking while stop() is waiting on the child process.
        assert stop_in_progress.wait(timeout=5.0)
        t0 = time.monotonic()
        snap = manager.status()
        status_durations.append(time.monotonic() - t0)
        assert "workers" in snap

        t_stop.join(timeout=10.0)
        t_start.join(timeout=10.0)
        assert not errors
        assert status_durations[0] < 0.2
        final = manager.status()
        assert final["workers"]["BTC"]["state"] == "running"
        assert final["running_symbols"] == ["BTC"]
    finally:
        manager.stop_all()


def test_web_app_runner_endpoints_and_security_guards(tmp_path, monkeypatch):
    manager = PaperRunnerManager(
        lambda: tmp_path / "data",
        enabled_getter=web_app._runner_enabled,
        command_builder=_sleep_command,
    )
    monkeypatch.setattr(web_app, "runner_manager", manager)
    monkeypatch.setenv("PAPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PAPER_RUNNER_ENABLED", "true")

    assert "testclient" not in web_app.LOOPBACK_HOSTS

    try:
        # Remote IP must be blocked even when runner is enabled.
        with pytest.raises(HTTPException) as remote_err:
            web_app.runner_start_api(
                _fake_request("203.0.113.10"),
                web_app.RunnerControlRequest(symbols=["BTC"]),
            )
        assert remote_err.value.status_code == 403

        # testclient must NOT be accepted in production LOOPBACK_HOSTS.
        with pytest.raises(HTTPException) as tc_err:
            web_app.runner_start_api(
                _fake_request("testclient"),
                web_app.RunnerControlRequest(symbols=["BTC"]),
            )
        assert tc_err.value.status_code == 403

        # DNS Rebinding / bad Host header must be 403.
        for bad_host in ("evil.com:8080", "127.0.0.1.evil.com", "localhost@evil.com", None):
            with pytest.raises(HTTPException) as host_err:
                web_app.runner_start_api(
                    _fake_request("127.0.0.1", headers={"host": bad_host}),
                    web_app.RunnerControlRequest(symbols=["BTC"]),
                )
            assert host_err.value.status_code == 403

        # X-Forwarded-* and Forwarded headers must be 403 on all /api/runner/* endpoints.
        for proxy_headers in (
            {"x-forwarded-for": "127.0.0.1"},
            {"x-forwarded-host": "evil.com"},
            {"forwarded": "for=127.0.0.1"},
        ):
            with pytest.raises(HTTPException) as fwd_start:
                web_app.runner_start_api(
                    _fake_request("127.0.0.1", headers=proxy_headers),
                    web_app.RunnerControlRequest(symbols=["BTC"]),
                )
            assert fwd_start.value.status_code == 403
            with pytest.raises(HTTPException) as fwd_status:
                web_app.runner_status_api(
                    _fake_request("127.0.0.1", headers=proxy_headers)
                )
            assert fwd_status.value.status_code == 403

        # Missing/wrong CSRF token must be 403.
        for bad_token in (None, "", "wrong-token"):
            with pytest.raises(HTTPException) as csrf_err:
                web_app.runner_start_api(
                    _fake_request("127.0.0.1", headers={"x-coinpilot-token": bad_token}),
                    web_app.RunnerControlRequest(symbols=["BTC"]),
                )
            assert csrf_err.value.status_code == 403

        # Wrong Content-Type must be 403.
        with pytest.raises(HTTPException) as ct_err:
            web_app.runner_start_api(
                _fake_request("127.0.0.1", headers={"content-type": "text/plain"}),
                web_app.RunnerControlRequest(symbols=["BTC"]),
            )
        assert ct_err.value.status_code == 403

        # Cross-site Origin / Sec-Fetch-Site must be 403.
        for bad_origin_headers in (
            {"origin": "http://evil.com"},
            {"origin": "http://127.0.0.1:9999"},
            {"origin": "http://localhost:8080"},
            {"sec-fetch-site": "cross-site"},
            {"origin": None, "sec-fetch-site": None},
        ):
            with pytest.raises(HTTPException) as origin_err:
                web_app.runner_start_api(
                    _fake_request("127.0.0.1", headers=bad_origin_headers),
                    web_app.RunnerControlRequest(symbols=["BTC"]),
                )
            assert origin_err.value.status_code == 403

        # IPv6 Host [::1]:8080 with matching Origin is allowed.
        ipv6_status = web_app.runner_status_api(
            _fake_request(
                "::1",
                headers={"host": "[::1]:8080", "origin": "http://[::1]:8080"},
            )
        )
        assert ipv6_status.status_code == 200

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
        assert dashboard["control_token"] == web_app.RUNNER_CONTROL_TOKEN
        assert dashboard["runner"]["running"] is True
        assert dashboard["runner"]["running_symbols"] == ["BTC"]

        # Local stop.
        stop_resp = web_app.runner_stop_api(_fake_request("127.0.0.1"))
        assert stop_resp.status_code == 200
        assert web_app.build_dashboard(tmp_path / "data")["runner"]["running"] is False

        # Health endpoint exposes coinpilot-lab service identifier.
        assert web_app.health()["service"] == "coinpilot-lab"

        # Read-only mode blocks start with 403.
        monkeypatch.setenv("PAPER_RUNNER_ENABLED", "false")
        assert web_app.build_dashboard(tmp_path / "data")["runner"]["enabled"] is False
        with pytest.raises(HTTPException) as ro_err:
            web_app.runner_start_api(_fake_request("127.0.0.1"))
        assert ro_err.value.status_code == 403
    finally:
        manager.stop_all()


def test_http_layer_runner_start_security_guards(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    manager = PaperRunnerManager(
        lambda: tmp_path / "data",
        enabled_getter=web_app._runner_enabled,
        command_builder=_sleep_command,
    )
    monkeypatch.setattr(web_app, "runner_manager", manager)
    monkeypatch.setenv("PAPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PAPER_RUNNER_ENABLED", "true")
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)

    valid_headers = {
        "Origin": "http://127.0.0.1:8080",
        "Sec-Fetch-Site": "same-origin",
        "Content-Type": "application/json",
        "X-CoinPilot-Token": web_app.RUNNER_CONTROL_TOKEN,
    }

    try:
        with TestClient(
            web_app.app,
            base_url="http://127.0.0.1:8080",
            client=("127.0.0.1", 50000),
        ) as client:
            # 1) Bad Host blocked globally with 403.
            bad_host = client.post(
                "/api/runner/start",
                json={"symbols": ["BTC"]},
                headers={**valid_headers, "Host": "evil.com:8080"},
            )
            assert bad_host.status_code == 403
            assert "Host" in bad_host.json()["detail"]

            # 2) Forwarded / X-Forwarded-* blocked with 403.
            for fwd in (
                {"X-Forwarded-For": "127.0.0.1"},
                {"Forwarded": "for=127.0.0.1"},
            ):
                bad_fwd = client.post(
                    "/api/runner/start",
                    json={"symbols": ["BTC"]},
                    headers={**valid_headers, **fwd},
                )
                assert bad_fwd.status_code == 403
                assert "Forwarded" in bad_fwd.json()["detail"]

            # 3) Cross-origin / bad Origin blocked with 403.
            bad_origin = client.post(
                "/api/runner/start",
                json={"symbols": ["BTC"]},
                headers={**valid_headers, "Origin": "http://evil.com"},
            )
            assert bad_origin.status_code == 403
            assert "Origin" in bad_origin.json()["detail"]

            bad_sfs = client.post(
                "/api/runner/start",
                json={"symbols": ["BTC"]},
                headers={**valid_headers, "Sec-Fetch-Site": "cross-site"},
            )
            assert bad_sfs.status_code == 403
            assert "same-origin" in bad_sfs.json()["detail"]

            # 4) Missing / wrong CSRF token blocked with 403.
            no_csrf_headers = {
                k: v for k, v in valid_headers.items() if k != "X-CoinPilot-Token"
            }
            no_csrf = client.post(
                "/api/runner/start",
                json={"symbols": ["BTC"]},
                headers=no_csrf_headers,
            )
            assert no_csrf.status_code == 403
            assert "X-CoinPilot-Token" in no_csrf.json()["detail"]

            bad_csrf = client.post(
                "/api/runner/start",
                json={"symbols": ["BTC"]},
                headers={**valid_headers, "X-CoinPilot-Token": "wrong-token"},
            )
            assert bad_csrf.status_code == 403
            assert "X-CoinPilot-Token" in bad_csrf.json()["detail"]

            # 5) Valid loopback request succeeds over HTTP layer.
            ok = client.post(
                "/api/runner/start",
                json={"symbols": ["BTC"]},
                headers=valid_headers,
            )
            assert ok.status_code == 200
            assert ok.json()["workers"]["BTC"]["state"] == "running"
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

    # Case 2: Fresh launch -> preserves pre-set PAPER_RUNNER_ENABLED via setdefault.
    opened_urls.clear()
    monkeypatch.setenv("PAPER_RUNNER_ENABLED", "false")
    monkeypatch.setattr(launcher, "is_server_running", lambda *a, **kw: False)
    rc = launcher.main(
        ["--port", "18081", "--data-dir", str(tmp_path / "d2"), "--no-browser"]
    )
    assert rc == 0
    assert len(uvicorn_calls) == 1
    assert (tmp_path / "d2").is_dir()
    assert web_app._runner_enabled() is False


def test_launcher_is_server_running_checks_service_identifier(monkeypatch):
    class _FakeResp:
        def __init__(self, body):
            self.status = 200
            self._body = json.dumps(body).encode("utf-8")

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp({"status": "ok"}),
    )
    assert launcher.is_server_running("http://127.0.0.1:8080") is False

    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp({"status": "ok", "service": "coinpilot-lab"}),
    )
    assert launcher.is_server_running("http://127.0.0.1:8080") is True


def test_one_click_launcher_scripts_exist():
    bat = (BASE_DIR / "start.bat").read_text(encoding="utf-8")
    demo_bat = (BASE_DIR / "start_demo.bat").read_text(encoding="utf-8")
    cmd = (BASE_DIR / "start.command").read_text(encoding="utf-8")
    assert ".installed" in bat and "portalocker" in bat
    assert "start.bat" in demo_bat and "--demo" in demo_bat and "errorlevel 1" in demo_bat
    assert ".installed" in cmd and "portalocker" in cmd
    assert (BASE_DIR / "launcher.py").is_file()


def test_launcher_demo_mode_presentation_safeguards(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    uvicorn_calls = []
    start_calls = []
    monkeypatch.setenv("PAPER_RUNNER_ENABLED", "true")
    monkeypatch.setattr(launcher, "is_server_running", lambda *a, **kw: False)
    monkeypatch.setattr(
        launcher.uvicorn,
        "run",
        lambda app_obj, **kwargs: uvicorn_calls.append(kwargs),
    )
    monkeypatch.setattr(
        web_app.runner_manager,
        "start",
        lambda *a, **kw: start_calls.append((a, kw)),
    )

    demo_dir = tmp_path / "demo_data"
    rc = launcher.main(
        ["--demo", "--auto-start", "--no-browser", "--data-dir", str(demo_dir)]
    )
    assert rc == 0
    assert uvicorn_calls == [{"host": "127.0.0.1", "port": 8081, "log_level": "warning"}]
    # Runner must be forcibly disabled and never started in --demo mode.
    assert web_app._runner_enabled() is False
    assert start_calls == []
    assert (demo_dir / "btc-v1.sqlite3").is_file()
    assert (demo_dir / "eth-v1.sqlite3").is_file()
    assert (demo_dir / "sol-v1.sqlite3").is_file()

    # Dashboard API serves demo DBs as fresh ("정상"), non-stale, runner disabled, with multi-month analytics.
    with TestClient(web_app.app, base_url="http://127.0.0.1:8081") as client:
        resp = client.get("/api/dashboard")
        assert resp.status_code == 200
        body = resp.json()
        assert body["control_token"] is None
        assert body["runner"]["enabled"] is False
        assert body["errors"] == []
        assert len(body["accounts"]) == 3
        assert body["summary"]["stale_or_halted_accounts"] == 0
        for acc in body["accounts"]:
            assert acc["is_stale"] is False
            assert acc["risk_summary"]["halted"] is False
        all_analytics = body["analytics"]["ALL"]
        assert len(all_analytics["series"]["hourly"]) >= 10
        assert len(all_analytics["series"]["daily"]) >= 10
        assert len(all_analytics["series"]["monthly"]) >= 2
        assert len(all_analytics["calendar"]["months"]) >= 2
        assert len(all_analytics["calendar"]["days"]) >= 10
