"""Run the Windows web interface in a browser profile owned by VietDub."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import shutil
import subprocess
import time

import psutil


LOGGER = logging.getLogger(__name__)


def owned_children(parent: psutil.Process) -> list[psutil.Process]:
    try:
        return parent.children(recursive=True)
    except psutil.Error:
        return []


def stop_owned(processes: list[psutil.Process], *, timeout=4) -> None:
    """Terminate previously observed process identities, never image names."""
    candidates = []
    for process in dict.fromkeys(reversed(processes)):
        try:
            if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                process.terminate()
                candidates.append(process)
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as error:
            LOGGER.warning("Không dừng được tiến trình VietDub %s (%s).", process.pid, type(error).__name__)
    _, remaining = psutil.wait_procs(candidates, timeout=timeout)
    for process in remaining:
        try:
            if process.is_running():
                process.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as error:
            LOGGER.warning("Không kết thúc được tiến trình VietDub %s (%s).", process.pid, type(error).__name__)
    psutil.wait_procs(remaining, timeout=1)


def browser_executable() -> str:
    for name, relative in (("msedge.exe", "Microsoft/Edge/Application"), ("chrome.exe", "Google/Chrome/Application")):
        if executable := shutil.which(name):
            return executable
        for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            if root := os.getenv(variable):
                executable = Path(root) / relative / name
                if executable.is_file():
                    return str(executable)
    raise RuntimeError("Cần Microsoft Edge hoặc Google Chrome để mở cửa sổ VietDub trên Windows.")


def visible_windows(pids: set[int]) -> list[tuple[int, str]]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    windows = []

    @callback_type
    def collect(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(wintypes.HWND(hwnd)):
            class_name = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(wintypes.HWND(hwnd), class_name, len(class_name))
            if class_name.value == "Chrome_WidgetWin_1":
                title = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(wintypes.HWND(hwnd), title, len(title))
                windows.append((hwnd, title.value))
        return True

    user32.EnumWindows(collect, 0)
    return windows


class AppWindow:
    def __init__(self, url: str, profile: Path):
        browser = browser_executable()
        self.profile = profile
        self.profile.mkdir(parents=True, exist_ok=True)
        secrets = {"DATABASE_URL", "MYSQL_USER", "MYSQL_PASSWORD", "ADMIN_EMAIL", "ADMIN_PASSWORD", "MYSQL_PWD"}
        environment = {name: value for name, value in os.environ.items()
                       if name.upper() not in secrets and not name.upper().endswith(("_TOKEN", "_SECRET", "_API_KEY"))}
        try:
            self.process = subprocess.Popen(
                [browser, f"--app={url}", f"--user-data-dir={self.profile}", "--no-first-run",
                 "--no-default-browser-check", "--disable-background-mode"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=environment, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.root = psutil.Process(self.process.pid)
        except psutil.NoSuchProcess as error:
            raise RuntimeError("Trình duyệt VietDub đã thoát trong lúc khởi động.") from error
        self.children = set()
        self.created = time.monotonic()
        self.last_visible = None
        self.main_window = None

    def windows(self) -> list[tuple[int, str]]:
        self.children.update(owned_children(self.root))
        ids = {process.pid for process in self.children if process.is_running()}
        if self.root.is_running():
            ids.add(self.root.pid)
        return visible_windows(ids)

    def state(self) -> str:
        windows = self.windows()
        if self.main_window is None:
            self.main_window = next((hwnd for hwnd, title in windows
                                     if "vietdub" in title.casefold() or "127.0.0.1" in title), None)
        if self.main_window is not None and any(hwnd == self.main_window for hwnd, _ in windows):
            self.last_visible = time.monotonic()
            return "open"
        now = time.monotonic()
        if self.last_visible is not None:
            return "open" if now - self.last_visible < 1.5 else "closed"
        if now - self.created > 30 or self.process.poll() is not None:
            return "failed"
        return "opening"

    def close(self) -> None:
        # WM_CLOSE lets the browser flush this profile before terminating any leftover helpers.
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        for hwnd, _ in self.windows():
            user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            pass
        self.children.update(owned_children(self.root))
        stop_owned([self.root, *self.children])
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            LOGGER.warning("Trình duyệt VietDub không kết thúc trong thời gian chờ.")
