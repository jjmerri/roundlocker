"""RoundLocker's identity on Windows, so its notifications and windows say RoundLocker, with its icon,
rather than Python (pythonw.exe has none of its own).

`identify` gives this process the app's AppUserModelID, before it shows anything; `register` names
that ID (HKCU\\Software\\Classes\\AppUserModelId\\<ID>: DisplayName, IconUri), which is how Windows
finds an unpackaged app's name and icon for it, for a dev run and an install alike. The installer's
shortcuts carry the same ID. Neither stops RoundLocker if it fails: Python's name is shown then.
Elsewhere than Windows, nothing.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

APP_ID = "RoundLocker.RoundLocker"   # (tools/windows/roundlocker.iss's shortcuts too)
KEY = rf"Software\Classes\AppUserModelId\{APP_ID}"
ICON = Path(__file__).resolve().parent / "brand" / "tray-64.png"   # (a PNG: what Windows surely shows)


def identify(windll: Any = None) -> str | None:
    """Give this process the app's ID; what went wrong, if anything (said, not raised)."""
    if windll is None:
        if os.name != "nt":
            return None
        import ctypes

        windll = ctypes.windll
    try:
        hr = windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception as e:   # noqa: BLE001 - shown as Python's then
        return f"Couldn't give this process RoundLocker's Windows app ID: {e!r}"
    return f"Couldn't give this process RoundLocker's Windows app ID (0x{hr & 0xFFFFFFFF:08X})" if hr else None


def register(winreg: Any = None) -> None:
    """Name the app's ID for Windows (its DisplayName and IconUri), written only where they differ.
    Failures are logged."""
    if winreg is None:
        if os.name != "nt":
            return
        import winreg
    want = {"DisplayName": "RoundLocker", "IconUri": str(ICON)}
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, KEY, 0,
                                winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            for name, value in want.items():
                try:
                    if winreg.QueryValueEx(key, name) == (value, winreg.REG_SZ):
                        continue
                except OSError:
                    pass
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    except Exception as e:   # noqa: BLE001 - shown as Python's then
        log.warning("Couldn't register RoundLocker's name and icon with Windows: %r", e)
