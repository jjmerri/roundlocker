"""RoundLocker's identity on Windows (commentator.winapp): its AppUserModelID, named in HKCU with the
app's icon, and the installer's shortcuts carrying the same ID."""
import re
import types
from pathlib import Path

from commentator import winapp


class _Reg:
    """winreg's few calls register makes, over a dict of key -> {name: (value, type)}."""
    HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_SZ = "HKCU", 1, 2, 1

    def __init__(self, fail=None):
        self.keys, self.writes, self.fail = {}, [], fail

    def CreateKeyEx(self, root, path, reserved, access):
        if self.fail:
            raise self.fail
        return _Key(self.keys.setdefault((root, path), {}))

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name]

    def SetValueEx(self, key, name, reserved, kind, value):
        self.writes.append(name)
        key.values[name] = (value, kind)


class _Key:
    def __init__(self, values):
        self.values = values

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_apps_name_and_icon_are_registered_once_and_kept_up_to_date():
    reg = _Reg()
    winapp.register(reg)
    got = reg.keys[("HKCU", rf"Software\Classes\AppUserModelId\{winapp.APP_ID}")]
    assert got == {"DisplayName": ("RoundLocker", 1), "IconUri": (str(winapp.ICON), 1)}
    assert winapp.ICON.is_file() and winapp.ICON.suffix == ".png"
    reg.writes.clear()
    winapp.register(reg)
    assert reg.writes == []   # (each start: nothing written that's there already)
    got["IconUri"] = (r"C:\old\place.png", 1)   # (installed elsewhere since)
    winapp.register(reg)
    assert reg.writes == ["IconUri"] and got["IconUri"] == (str(winapp.ICON), 1)


def test_a_registry_that_cant_be_written_is_logged_not_raised(caplog):
    winapp.register(_Reg(fail=PermissionError("denied")))
    assert "Couldn't register RoundLocker's name and icon" in caplog.text


def test_the_process_is_given_the_apps_id_and_a_failure_is_said_not_raised():
    called = []

    def ok(app_id):
        called.append(app_id)
        return 0
    assert winapp.identify(types.SimpleNamespace(shell32=types.SimpleNamespace(
        SetCurrentProcessExplicitAppUserModelID=ok))) is None and called == [winapp.APP_ID]
    failed = types.SimpleNamespace(shell32=types.SimpleNamespace(
        SetCurrentProcessExplicitAppUserModelID=lambda app_id: -2147024809))   # E_INVALIDARG
    assert "0x80070057" in winapp.identify(failed)

    def gone(app_id):
        raise AttributeError("no such function")
    assert "no such function" in winapp.identify(types.SimpleNamespace(shell32=types.SimpleNamespace(
        SetCurrentProcessExplicitAppUserModelID=gone)))


def test_the_installers_shortcuts_carry_the_apps_id():
    iss = (Path(__file__).resolve().parent.parent / "tools" / "windows" / "roundlocker.iss").read_text(encoding="utf-8")
    icons = re.search(r"^\[Icons\]\n(.*?)\n\n", iss, re.M | re.S).group(1).splitlines()
    shortcuts = [line for line in icons if line.startswith("Name:")]
    assert len(shortcuts) == 2
    assert all(f'AppUserModelID: "{winapp.APP_ID}"' in line for line in shortcuts)
    assert rf'Subkey: "Software\Classes\AppUserModelId\{winapp.APP_ID}"; Flags: uninsdeletekey dontcreatekey' in iss
