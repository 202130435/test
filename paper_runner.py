"""Manage local futures paper-trading background workers from the web UI.

This manager runs only `futures_paper.py` (public market data, zero real orders)
against a fixed symbol whitelist and drains child output streams continuously
so long-running workers never block on OS pipe buffers.
"""

import atexit
from collections import deque
import ctypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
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

CHILD_ENV_WHITELIST = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "OS",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "VIRTUAL_ENV",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)
_CHILD_ENV_WHITELIST_UPPER = frozenset(key.upper() for key in CHILD_ENV_WHITELIST)

logger = logging.getLogger(__name__)


def _build_child_env(source_env=None):
    """Build a minimal child environment containing only whitelisted keys."""
    source = os.environ if source_env is None else source_env
    env = {}
    is_windows = os.name == "nt"
    for key, value in source.items():
        if key in CHILD_ENV_WHITELIST or (
            is_windows and key.upper() in _CHILD_ENV_WHITELIST_UPPER
        ):
            env[key] = value
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _default_command(symbol, pair, db_path):
    return [
        sys.executable,
        str(FUTURES_PAPER_SCRIPT),
        "--symbol",
        pair,
        "--allow-short",
        "--state",
        str(db_path),
        "--watch-stdin",
    ]


class _WindowsJobObject:
    """Bind child worker processes to a Windows Job Object with kill-on-close."""

    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    def __init__(self):
        self._handle = None
        if os.name != "nt":
            return
        try:
            from ctypes import wintypes

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [
                wintypes.HANDLE,
                wintypes.HANDLE,
            ]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = (
                self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            ok = kernel32.SetInformationJobObject(
                handle,
                self.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(handle)
                return
            self._kernel32 = kernel32
            self._handle = handle
            atexit.register(self.close)
        except Exception:
            logger.warning("Failed to initialize Windows Job Object", exc_info=True)
            self._handle = None

    def assign(self, process):
        if not self._handle or os.name != "nt":
            return False
        proc_handle = getattr(process, "_handle", None)
        if not proc_handle:
            return False
        try:
            return bool(
                self._kernel32.AssignProcessToJobObject(self._handle, int(proc_handle))
            )
        except Exception:
            logger.warning("Failed to assign worker process to Job Object", exc_info=True)
            return False

    def close(self):
        handle = self._handle
        if handle and os.name == "nt":
            self._handle = None
            try:
                self._kernel32.CloseHandle(handle)
            except Exception:
                pass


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
        self._lifecycle_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._workers: dict[str, _ManagedWorker] = {}
        self._job_object = _WindowsJobObject()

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

    @staticmethod
    def _close_stdin(process):
        stream = getattr(process, "stdin", None)
        if stream is None:
            return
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
        env = _build_child_env()

        with self._lifecycle_lock:
            spawned = False
            for symbol in targets:
                with self._state_lock:
                    existing = self._workers.get(symbol)
                    already_running = (
                        existing is not None and existing.process.poll() is None
                    )
                if already_running:
                    continue
                pair, filename = RUNNER_TARGETS[symbol]
                db_path = data_dir / filename
                command = self._command_builder(symbol, pair, db_path)
                process = subprocess.Popen(
                    command,
                    cwd=str(BASE_DIR),
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                self._job_object.assign(process)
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
                with self._state_lock:
                    self._workers[symbol] = worker
                spawned = True

            # Brief pause to catch immediate startup failures without blocking status().
            if spawned:
                time.sleep(0.15)
        return self.status()

    def stop(self, symbols=None):
        targets = (
            list(AVAILABLE_SYMBOLS)
            if symbols is None
            else self._normalize_symbols(symbols, allow_empty=True)
        )
        with self._lifecycle_lock:
            to_wait = []
            with self._state_lock:
                for symbol in targets:
                    worker = self._workers.get(symbol)
                    if worker is None:
                        continue
                    worker.stop_requested = True
                    if worker.process.poll() is None:
                        to_wait.append(worker.process)

            # Close stdin first so --watch-stdin workers exit gracefully (especially on Windows).
            for process in to_wait:
                self._close_stdin(process)

            if os.name != "nt":
                for process in to_wait:
                    if process.poll() is None:
                        try:
                            process.terminate()
                        except OSError:
                            pass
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
            else:
                grace_deadline = time.monotonic() + 2.5
                still_alive = []
                for process in to_wait:
                    remaining = max(0.05, grace_deadline - time.monotonic())
                    try:
                        process.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        still_alive.append(process)
                for process in still_alive:
                    try:
                        process.terminate()
                    except OSError:
                        pass
                kill_deadline = time.monotonic() + 1.5
                for process in still_alive:
                    remaining = max(0.05, kill_deadline - time.monotonic())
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
        with self._state_lock:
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
