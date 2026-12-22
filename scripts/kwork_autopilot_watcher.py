"""Low-memory Kwork autopilot watcher: scan on wake from sleep, OpenCode start, and logon."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
LOG = ROOT / "autopilot" / "logs" / "watcher.log"
CREATE_NO_WINDOW = 0x08000000
OPENCODE_EXE = "opencode-desktop.exe"


def log(message: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")


def run_scan(reason: str) -> None:
    log(f"scan start: {reason}")
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            for args, timeout in (
                (["scan", "--pages", "31", "--dry-run"], 300),
                (["queue", "--top", "5", "--dry-run"], 120),
            ):
                subprocess.run(
                    [str(PYTHON), "-m", "autopilot", *args],
                    cwd=str(ROOT),
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=timeout,
                    check=False,
                )
        log("scan done")
    except Exception as exc:  # pragma: no cover - defensive background loop
        log(f"scan error: {exc}")


def list_opencode_pids() -> set[int]:
    try:
        psapi = ctypes.WinDLL("psapi")
        kernel32 = ctypes.WinDLL("kernel32")
        array = (wt.DWORD * 4096)()
        needed = wt.DWORD()
        if not psapi.EnumProcesses(array, ctypes.sizeof(array), ctypes.byref(needed)):
            return set()
        count = needed.value // ctypes.sizeof(wt.DWORD)
        result: set[int] = set()
        for index in range(count):
            pid = int(array[index])
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                continue
            try:
                buffer = ctypes.create_unicode_buffer(1024)
                size = wt.DWORD(len(buffer))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                    if buffer.value.lower().endswith(OPENCODE_EXE):
                        result.add(pid)
            finally:
                kernel32.CloseHandle(handle)
        return result
    except Exception:
        return set()


def acquire_single_instance() -> bool:
    kernel32 = ctypes.WinDLL("kernel32")
    handle = kernel32.CreateMutexW(None, False, "Local\\KworkAutopilotWatcher")
    if not handle:
        return False
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return False
    globals()["_MUTEX_HANDLE"] = handle
    return True


def main() -> int:
    if not acquire_single_instance():
        log("another watcher already running; exit")
        return 0

    run_scan("watcher start")
    if "--once" in sys.argv:
        return 0

    seen = list_opencode_pids()
    last = time.time()
    log("watcher running; opencode pids: " + (
        ",".join(str(pid) for pid in sorted(seen)) if seen else "none"
    ))

    while True:
        time.sleep(5)
        now = time.time()
        if now - last > 90:
            log(f"resume detected after {int(now - last)}s")
            run_scan("resume from sleep")

        current = list_opencode_pids()
        new_pids = current - seen
        if new_pids:
            log("opencode started: " + ",".join(str(pid) for pid in sorted(new_pids)))
            run_scan("opencode started")
        seen = current
        last = time.time()


if __name__ == "__main__":
    raise SystemExit(main())
