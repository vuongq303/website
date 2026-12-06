"""Windows Explorer entry point for the VietDub Studio application window."""

import ctypes
import os
from pathlib import Path
import subprocess
import sys
import traceback


def show_error(message: str) -> None:
    ctypes.WinDLL("user32", use_last_error=True).MessageBoxW(None, message, "VietDub Studio", 0x10)


def run() -> None:
    if os.name != "nt":
        raise RuntimeError("Dùng python -m tools.desktop start trên hệ điều hành này.")

    root = Path(__file__).resolve().parent
    interpreter = root / ".venv" / "Scripts" / "pythonw.exe"
    if not interpreter.is_file():
        show_error("Chưa tìm thấy môi trường Python của VietDub. Hãy chạy install.bat trước.")
        return
    if Path(sys.executable).resolve() != interpreter.resolve():
        subprocess.Popen(
            [str(interpreter), str(Path(__file__).resolve())], cwd=root, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return

    os.chdir(root)
    try:
        from tools import desktop
    except ImportError:
        show_error("Thiếu thư viện Python của VietDub. Hãy chạy lại install.bat.")
        return

    try:
        port = int(os.getenv("VIDEO_TRANSLATOR_PORT", "8000"))
        desktop.start(port=port)
    except desktop.OperationBusy:
        # A double-click while the first launch is still in progress is a no-op.
        return
    except Exception as error:
        try:
            desktop.startup_message(traceback.format_exc(), error=True)
        except OSError:
            pass
        show_error(desktop.redact(f"{error}\n\nXem nhật ký khởi động trong thư mục logs của VietDub."))


if __name__ == "__main__":
    run()
