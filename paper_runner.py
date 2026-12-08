"""Manage local futures paper-trading background workers from the web UI.

This manager runs only `futures_paper.py` (public market data, zero real orders)
against a fixed symbol whitelist and drains child output streams continuously
so long-running workers never block on OS pipe buffers.
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


BASE_DIR = Path(__file__).resolve().parent
FUTURES_PAPER_SCRIPT = BASE_DIR / "futures_paper.py"

RUNNER_TARGETS = {
    "BTC": ("BTC/USDT:USDT", "btc-v1.sqlite3"),
    "ETH": ("ETH/USDT:USDT", "eth-v1.sqlite3"),
    "SOL": ("SOL/USDT:USDT", "sol-v1.sqlite3"),
}
AVAILABLE_SYMBOLS = tuple(RUNNER_TARGETS.keys())


def _default_command(symbol, pair, db_path):
    return [
        sys.executable,
        str(FUTURES_PAPER_SCRIPT),
        "--symbol",
        pair,
        "--allow-short",
        "--state",
        str(db_path),
    ]


@dataclass
class _ManagedWorker:
    symbol: str
    pair: str
    db_path: Path
    process: subprocess.Popen
    started_at: str
    logs: deque = field(default_factory=lambda: deque(maxlen=15))
    stop_requested: bool = False


class PaperRunnerManager:
    """Start, stop, and inspect local futures paper-trading subprocesses."""

    def __init__(
        self,
        data_directory_getter,
        *,
        enabled_getter=None,
        command_builder=None,
    ):
        self._data_directory_getter = data_directory_getter
        self._enabled_getter = enabled_getter or (lambda: True)
        self._command_builder = command_builder or _default_command
        self._lock = threading.Lock()
        self._workers: dict[str, _ManagedWorker] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._enabled_getter())

    def _normalize_symbols(self, symbols, *, allow_empty=False):
        if symbols is None:
            return list(AVAILABLE_SYMBOLS)
        if not isinstance(symbols, (list, tuple, set)):
            raise ValueError("종목 목록 형식이 올바르지 않습니다.")
        normalized = []
        for raw in symbols:
            key = str(raw).strip().upper()
            if key not in RUNNER_TARGETS:
                raise ValueError(f"지원하지 않는 종목입니다: {raw}")
            if key not in normalized:
                normalized.append(key)
        if not normalized and not allow_empty:
            raise ValueError("시작할 종목을 최소 1개 이상 선택해 주세요.")
        return normalized

    @staticmethod
    def _drain_output(process, logs):
        stream = process.stdout
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                text = line.strip()
                if text:
                    logs.append(text)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def start(self, symbols=None):
        if not self.enabled:
            raise PermissionError("읽기 전용 모드에서는 웹 실행 제어가 비활성화되어 있습니다.")
        targets = self._normalize_symbols(symbols, allow_empty=False)
        data_dir = Path(self._data_directory_getter())
        data_dir.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"

        with self._lock:
            for symbol in targets:
                existing = self._workers.get(symbol)
                if existing is not None and existing.process.poll() is None:
                    continue
                pair, filename = RUNNER_TARGETS[symbol]
                db_path = data_dir / filename
                command = self._command_builder(symbol, pair, db_path)
                process = subprocess.Popen(
                    command,
                    cwd=str(BASE_DIR),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                worker = _ManagedWorker(
                    symbol=symbol,
                    pair=pair,
                    db_path=db_path,
                    process=process,
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                thread = threading.Thread(
                    target=self._drain_output,
                    args=(process, worker.logs),
                    name=f"paper-log-{symbol.lower()}",
                    daemon=True,
                )
                thread.start()
                self._workers[symbol] = worker

        # Brief pause to catch immediate startup failures (e.g. lock contention).
        time.sleep(0.15)
        return self.status()

    def stop(self, symbols=None):
        targets = (
            list(AVAILABLE_SYMBOLS)
            if symbols is None
            else self._normalize_symbols(symbols, allow_empty=True)
        )
        to_wait = []
        with self._lock:
            for symbol in targets:
                worker = self._workers.get(symbol)
                if worker is None:
                    continue
                worker.stop_requested = True
                if worker.process.poll() is None:
                    try:
                        worker.process.terminate()
                    except OSError:
                        pass
                    to_wait.append(worker.process)

        deadline = time.monotonic() + 4.0
        for process in to_wait:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                    process.wait(timeout=1.0)
                except OSError:
                    pass
        return self.status()

    def stop_all(self):
        return self.stop(None)

    def status(self):
        workers_info = {}
        running_symbols = []
        with self._lock:
            for symbol in AVAILABLE_SYMBOLS:
                pair, filename = RUNNER_TARGETS[symbol]
                worker = self._workers.get(symbol)
                if worker is None:
                    workers_info[symbol] = {
                        "symbol": symbol,
                        "pair": pair,
                        "database": filename,
                        "state": "stopped",
                        "pid": None,
                        "started_at": None,
                        "exit_code": None,
                        "last_log": None,
                    }
                    continue
                code = worker.process.poll()
                if code is None:
                    state = "running"
                    running_symbols.append(symbol)
                elif worker.stop_requested or code == 0:
                    state = "stopped"
                else:
                    state = "error"
                last_log = worker.logs[-1] if worker.logs else None
                workers_info[symbol] = {
                    "symbol": symbol,
                    "pair": pair,
                    "database": filename,
                    "state": state,
                    "pid": worker.process.pid if code is None else None,
                    "started_at": worker.started_at,
                    "exit_code": code,
                    "last_log": last_log,
                }

        return {
            "enabled": self.enabled,
            "running": bool(running_symbols),
            "running_symbols": running_symbols,
            "available_symbols": list(AVAILABLE_SYMBOLS),
            "workers": workers_info,
        }
