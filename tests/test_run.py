import io
from pathlib import Path
import sqlite3

import run as launcher
from web_app import build_dashboard


def test_parse_args_defaults_and_demo():
    default_args = launcher.parse_args([])
    assert not default_args.demo
    assert not default_args.dashboard_only
    assert default_args.port is None
    assert default_args.data_dir is None

    demo_args = launcher.parse_args(["--demo", "--no-browser", "--port", "8090"])
    assert demo_args.demo
    assert demo_args.no_browser
    assert demo_args.port == 8090


def test_build_commands_match_expected_flags(tmp_path):
    state_path = tmp_path / "btc-v1.sqlite3"
    cmd = launcher.build_collector_command("python", "BTC/USDT:USDT", state_path)
    assert cmd[0] == "python"
    assert cmd[1].endswith("futures_paper.py")
    assert "--symbol" in cmd and "BTC/USDT:USDT" in cmd
    assert "--state" in cmd and str(state_path) in cmd
    assert "--allow-short" in cmd

    long_only = launcher.build_collector_command(
        "python", "BTC/USDT:USDT", state_path, allow_short=False
    )
    assert "--allow-short" not in long_only

    web_cmd = launcher.build_dashboard_command("python", "127.0.0.1", 8080)
    assert web_cmd == [
        "python",
        "-m",
        "uvicorn",
        "web_app:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8080",
    ]


def test_stream_output_filters_already_processed(capsys):
    fake_stream = io.StringIO(
        '{"event":"already_processed","candle":123}\n'
        '{"event":"wait","price":45000}\n'
    )
    launcher._stream_output("BTC", fake_stream)
    captured = capsys.readouterr().out
    assert "already_processed" not in captured
    assert '[BTC] {"event":"wait","price":45000}' in captured


def test_generate_demo_databases_produces_valid_dashboard_data(tmp_path):
    demo_dir = tmp_path / "demo_data"
    summary = launcher.generate_demo_databases(demo_dir)

    assert set(summary.keys()) == {"BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"}
    assert summary["BTC/USDT:USDT"]["trades"] == 6
    assert summary["BTC/USDT:USDT"]["position"] == "long"
    assert summary["ETH/USDT:USDT"]["trades"] == 5
    assert summary["SOL/USDT:USDT"]["trades"] == 4

    # Verify BTC includes a real checklist-blocked event
    with sqlite3.connect(demo_dir / "btc-v1.sqlite3") as db:
        blocked = db.execute("SELECT COUNT(*) FROM events WHERE event='blocked'").fetchone()[0]
    assert blocked >= 1

    # Verify web_app reads all three databases and builds hourly/daily/monthly/calendar analytics
    dashboard = build_dashboard(demo_dir)
    assert dashboard["errors"] == []
    assert len(dashboard["accounts"]) == 3
    all_perf = dashboard["analytics"]["ALL"]
    assert all_perf["closed_trades"] == 15
    assert len(all_perf["series"]["hourly"]) >= 10
    assert len(all_perf["series"]["daily"]) >= 10
    assert len(all_perf["series"]["monthly"]) >= 2
    assert len(all_perf["calendar"]["months"]) >= 2
    assert len(all_perf["calendar"]["days"]) >= 10
