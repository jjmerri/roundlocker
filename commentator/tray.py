"""The Windows app: a tray icon that runs RoundLocker in the background.

`roundlocker tray` (what the installer's shortcut and "Start with Windows" run) keeps the booth running
as a child process (restarting it if it crashes), serves the stats page on this PC, and puts the
rest in the tray menu: the stats page, health warnings, settings, the screen check, a backup, updates
and starting with Windows. Your files live in the home folder (%LOCALAPPDATA%\\RoundLocker by default):
config.yaml, .env, the league file and logs\\ (the season database, backups and logs), apart from
the app, so updating or reinstalling never touches them.
"""
from __future__ import annotations

import configparser
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from pathlib import Path

from . import appdir, changelog
from .cloud import EXPECT_ENV, booth_config, expectation, web_billing_url, web_booth_url, web_home_url
from .cloud import enabled as cloud_enabled
from .config import BOOTH_NOTE, BOOTH_STOP_CODE, BOOTH_STOPPED, ROUND_STATUS, ROUND_STATUS_EVERY_S
from .settings_files import env_value, set_commentary, set_env, set_yaml

log = logging.getLogger(__name__)

APP = "RoundLocker"
OLD_APP = "Shotcast"   # its name before (the Run value, the tray's lock): see migrate
CHANGELOG_URL = "https://github.com/jjmerri/roundlocker/blob/main/commentator/changelog.md"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"   # (Windows' own on/off for it)
STATS_PORT = 8765
PUBLISH_AFTER_EDIT_S = 60.0   # a run of edits on the local page goes up once, this long after the last
ROUND_STATUS_STALE_S = 4 * ROUND_STATUS_EVERY_S   # older than this: the booth may have stopped
RESTARTS, RESTART_WINDOW_S = 3, 600      # crashes in that window before it stops restarting
STARTING_LIMIT_S = 120   # a booth that hasn't said it's ready by then is taken as running anyway
UPDATE_EVERY_S = 6 * 3600
IDLE_INSTALL_S = 30 * 60   # a downloaded update installs by itself once GSPro's been closed (or unplayed) this long
GSPRO_CHECK_S = 60         # how often the tray looks for GSPro running
INSTALL_WARN_S = 60        # with GSPro open, the countdown (with Postpone) before an update installs
STREAM_SETTLE_S = 120      # a stream started from the menu this recently may not say it's on air yet
QUIT_GRACE_S = 15          # a Quit that hasn't ended the tray by then exits outright
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
RESTART_ENV = "ROUNDLOCKER_RESTART_AFTER"   # a tray restarting itself: the old one's process id, waited for
RESTART_WAIT_S = 60
RESTART_QUIT_S = 45        # a restart's Quit that hasn't ended the tray by then exits outright (before that wait ends)


# ---- the home folder ----------------------------------------------------------------------

def home_base() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local"))


def default_home() -> Path:
    """%LOCALAPPDATA%\\RoundLocker, or the old Shotcast folder until it's been moved (appdir)."""
    return appdir.folder(home_base())


def _templates() -> Path:
    """Where config.example.yaml and .env.example are: next to the app's Python when installed, the
    repo root in a checkout."""
    for d in (Path(sys.executable).resolve().parent.parent, Path(__file__).resolve().parents[1]):
        if (d / "config.example.yaml").is_file():
            return d
    raise FileNotFoundError("config.example.yaml isn't next to the app")


def prepare_home(home: str | Path | None = None) -> tuple[Path, bool]:
    """Make the home folder, with config.yaml and .env from their templates if they aren't there.
    A new config.yaml starts with commentary off: tracking needs no API keys and costs nothing.
    Returns the folder and whether this is the first run."""
    home = (Path(home) if home else default_home()).resolve()
    (home / "logs").mkdir(parents=True, exist_ok=True)
    first = not (home / "config.yaml").exists()
    if first:
        text = (_templates() / "config.example.yaml").read_text(encoding="utf-8")
        (home / "config.yaml").write_text(set_commentary(text, False), encoding="utf-8")
    if not (home / ".env").exists():
        shutil.copyfile(_templates() / ".env.example", home / ".env")
    return home, first


# ---- small pieces the menu shows -------------------------------------------------------------

def python_exe(windowless: bool = False) -> str:
    """This app's Python: python.exe for child processes (their output is caught), pythonw.exe for
    the tray itself (no console window)."""
    exe = Path(sys.executable)
    want = "pythonw.exe" if windowless else "python.exe"
    return str(exe.with_name(want)) if exe.with_name(want).exists() else str(exe)


def run_command(home: Path | None = None) -> str:
    """What "Start with Windows" runs (with --home when it isn't the default folder)."""
    cmd = f'"{python_exe(windowless=True)}" -m commentator tray'
    if home is not None and Path(home).resolve() != default_home().resolve():
        cmd += f' --home "{Path(home).resolve()}"'
    return cmd


def relaunch_command(home: Path | None = None) -> list[str]:
    """The tray started again (as run_command: --home when it isn't the default folder)."""
    cmd = [python_exe(windowless=True), "-m", "commentator", "tray"]
    if home is not None and Path(home).resolve() != default_home().resolve():
        cmd += ["--home", str(Path(home).resolve())]
    return cmd


def relaunch(home: Path | None, pid: int, popen=subprocess.Popen) -> None:
    """Start a new tray for `home` (the self-hosted home it was started for, never a cloud profile's)
    that waits for this one (`pid`) to end first (RESTART_ENV), so it gets the one-copy lock, the
    pairing's locks and the stats page's port. It gets the environment this one was started with: the
    RoundLocker Cloud preview switch carries over; keys a .env set here are loaded afresh."""
    home = Path(home).resolve() if home is not None else default_home().resolve()
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    popen(relaunch_command(home), cwd=str(home if home.is_dir() else home_base()),
          env={**appdir.STARTED_ENV, RESTART_ENV: str(pid)}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)


def wait_for_exit(pid: int, timeout: float = RESTART_WAIT_S) -> bool:
    """Wait for process `pid` to end (the tray that started this one to restart itself). Whether it did."""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
        if not handle:   # (gone already)
            return True
        try:
            return kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0
        finally:
            kernel32.CloseHandle(handle)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:   # (someone else's: still there)
            pass
        time.sleep(0.2)
    return False


# ---- RoundLocker Cloud: how it's used, signing in ---------------------------------------------

MODE_HEADING = "How will you use RoundLocker?"
MODES = [
    ("RoundLocker Cloud",
     "Sign in with your RoundLocker account. Leagues and stats are on the website, so players can check them on "
     "their phones. Free for a home sim; commentary and venues are paid plans.",
     "Use RoundLocker Cloud"),
    ("Self-hosted",
     "No account. Runs on this PC, with stats and the live stream on this PC or your own AWS. Commentary uses "
     "your own AI keys. Free for personal, noncommercial use.",
     "Use self-hosted"),
]
MODE_FOOTER = "You can switch later from the tray. Rounds don't carry over between the two."
PAIR_TEXT = ("To sign in, approve this PC on the RoundLocker website while signed in as the account's owner. "
             "The page is open in your browser now; you can also open it on your phone. Check the page shows "
             "this code and this PC's fingerprint, then approve.")
FINISH_SWITCH = "Restart RoundLocker to finish switching"
STREAM_NOT_STARTED = "The live stream wasn't started: RoundLocker is restarting."
# Paired: the tray's "Mute commentary for now", in the booth's logs while it's on (the booth looks for it).
MUTE_FILE = "commentary-muted"
CARD_FILE = "round-card"          # the booth keeps it while there's a last round's card (cloud_cards)
CARD_ASK_FILE = "round-card-show"  # the tray makes it for "Show last round's card"; the booth takes it
# Paired: the menu's word on commentary, by what the booth last heard from the cloud (cloud_booth.COMMENTARY).
COMMENTARY_SAYS = {"on": "Commentary: on", "not_in_plan": "Commentary: not in your plan",
                   "off_bay": "Commentary: off for this bay", "unavailable": "Commentary: not available right now",
                   "off_web": "Commentary: off on the website",
                   None: "Commentary: checking\u2026"}
SWITCH_PENDING = (f"The booth wasn't restarted: RoundLocker has to restart to finish switching. Choose "
                  f"\"{FINISH_SWITCH}\" in the tray menu once the round is over.")
SIGN_OUT_ASK = ("Sign out of RoundLocker Cloud?\n\n"
                "Your rounds, leagues and stats stay in your RoundLocker account. This PC stops sending rounds "
                "and goes back to self-hosted, with your own setup as it was. RoundLocker restarts to switch.")
SEND_AGAIN = "Try sending them again"
SIGNED_OUT_UNCONFIRMED = ("Signed out. RoundLocker Cloud couldn't be told, so remove this PC from your sims on "
                          "the RoundLocker website.")
UNPAIR_WAIT_S = 15   # signing out: how long the booth just stopped has to let go of the pairing


def unpair_offer(e, cut_off: bool = False) -> str:
    """Signing out didn't go through, but would with "Sign out anyway" (cloud.NotUnpaired, forceable):
    what to say. `cut_off`: RoundLocker Cloud no longer accepts this PC (nothing it records is sent)."""
    from . import cloud

    if isinstance(e, cloud.Unusable) or isinstance(e, cloud.Unsent) and e.unreadable:
        return ("RoundLocker can't check whether all of this PC's rounds reached your RoundLocker account.\n\n"
                "If you sign out anyway, RoundLocker stops trying to send any that didn't.")
    if isinstance(e, cloud.Unsent):
        n = len(e.rounds)
        if cut_off:
            return (f"RoundLocker Cloud no longer accepts this PC, so {n} round(s) recorded on it can't be sent to "
                    "your RoundLocker account. If you sign out, they stay on this PC only.")
        if e.given_up:
            send = (f"RoundLocker Cloud turned down {len(e.given_up)} of them, so RoundLocker stopped sending "
                    f"those. Choose \"{SEND_AGAIN}\" to have RoundLocker try them again, then sign out once "
                    "they've gone.")
        elif cut := sum(what == "in progress" for _, what in e.rounds):
            send = (f"{cut} of them stopped part-way through, when RoundLocker did, and only go once they're "
                    "over. To send them, choose Cancel, then finish that round or start your next one, and leave "
                    "RoundLocker running, connected to the internet, for a few minutes. Then sign out again.")
        else:
            send = ("To send them, choose Cancel and leave RoundLocker running, connected to the internet, for a "
                    "few minutes. Then sign out again. If they still haven't gone, RoundLocker Cloud may need a newer "
                    "RoundLocker: Check for updates, in the tray menu.")
        return (f"RoundLocker hasn't confirmed that {n} round(s) from this PC reached your RoundLocker account. "
                f"If you sign out now, it stops trying to send them.\n\n{send}")
    if isinstance(e, cloud.NeedsUpdate):
        return (f"RoundLocker Cloud needs RoundLocker {e.minimum} or later to sign this PC out. Choose Cancel and "
                "update RoundLocker (Check for updates, in the tray menu), then sign out again.\n\nIf you sign "
                "out anyway, this PC signs out here; then remove it from your sims on the RoundLocker website.")
    why = ("RoundLocker Cloud no longer accepts this PC" if isinstance(e, cloud.Rejected)
           else "RoundLocker couldn't reach RoundLocker Cloud to sign this PC out")
    return (f"{why}.\n\nIf you sign out anyway, this PC signs out here; then remove it from your sims on the "
            "RoundLocker website.")


def unpair_refusal(e) -> str:
    """Signing out didn't go through and can't be forced (cloud.Running): what to say."""
    from . import cloud

    if isinstance(e, cloud.Changed):
        return "Not signed out: this PC was signed in or out from another window meanwhile. Nothing was changed."
    if isinstance(e, cloud.Running):
        return ("Not signed out: RoundLocker's booth didn't close in time. Nothing was changed; try again in a "
                "minute.")
    return "Not signed out. Nothing was changed."


def wants_mode_choice(home: str | Path | None) -> bool:
    """As the tray starts for `home` (--home, else the default): a first start (no config.yaml there yet,
    and it no folder of RoundLocker Cloud's), with RoundLocker Cloud switched on and this PC not paired,
    asks how it'll be used before anything is made. (The pairing is the PC's, wherever `home` is.)"""
    from . import cloud

    if not cloud_enabled() or cloud.marker().exists():
        return False
    config = (Path(home) if home else default_home()).resolve() / "config.yaml"
    return not config.exists() and not cloud._in_profile(config)


def choose_mode(ui, config: Path) -> str | None:
    """The first start's choice (wants_mode_choice): "cloud" once this PC is paired, "self" for the
    self-hosted RoundLocker, None for the window closed. Signing in that doesn't go through comes back
    to the choice. `config`: the self-hosted config.yaml a pairing's settings start from."""
    from . import cloud

    while True:
        pick = ui.pick(MODE_HEADING, MODES, MODE_FOOTER)
        if pick is None:
            return None
        if pick == 1:
            return "self"
        booths = booth_processes()   # (no tray's yet: any is one started some other way)
        if booths is None:
            ui.error("Not signed in: RoundLocker couldn't check whether its booth is already running in another "
                     "window. Try again.")
            continue
        if booths:
            ui.error("Not signed in: RoundLocker's booth is already running in another window on this PC. Close "
                     "that window, then try again.")
            continue
        if sign_in(ui, config) is not None or cloud.marker().exists():
            return "cloud"


def cloud_switchable() -> bool:
    """Whether RoundLocker Cloud was on as this RoundLocker started (cloud.enabled, but the preview
    switch only from the environment it started with, as a restart sees it, not from its .env)."""
    from . import cloud

    if cloud.ENABLED:
        return True
    for prefix in (appdir.ENV_PREFIX, appdir.OLD_ENV_PREFIX):
        if (value := appdir.STARTED_ENV.get(prefix + "CLOUD_PREVIEW")) is not None:
            return value == "1"
    return False


def sign_in_problem(e: BaseException) -> str:
    """What to tell the user about a pairing that didn't go through."""
    from . import cloud

    if isinstance(e, cloud.TurnedDown):
        return "Not signed in: the account's owner turned this PC down on the RoundLocker website."
    if isinstance(e, cloud.Expired):
        return "Not signed in: the code ran out before it was approved. Sign in again for a new code."
    if isinstance(e, cloud.AlreadyPaired):
        return "This PC is already signed in to RoundLocker Cloud. Restart RoundLocker to use it."
    if isinstance(e, cloud.PairingBusy):
        return "Not signed in: this PC is already signing in, in another window. Finish or cancel that one first."
    if isinstance(e, cloud.Unreachable):
        return ("Not signed in: RoundLocker couldn't reach RoundLocker Cloud. Check this PC's internet connection, "
                "then try again.")
    if isinstance(e, cloud.TooOld):
        return (f"Not signed in: RoundLocker Cloud needs RoundLocker {e.minimum} or later. Update RoundLocker "
                "(Check for updates, in the tray menu), then sign in again.")
    return ("Not signed in: something went wrong. Try again; if it keeps happening, create a problem report from "
            "the tray menu.")


def sign_in(ui, config: Path, pair=None) -> dict | None:
    """Pair this PC with RoundLocker Cloud (cloud.sign_in), showing its code in a window with Cancel and
    opening the approval page in the browser; waits (call it from any thread but Tk's). The pairing
    once it's approved, else None: cancelled, or said why not."""
    from . import cloud

    if not ui.ok:   # (the code's shown in its window only: never in a notification, which is logged)
        ui.error("Not signed in: RoundLocker couldn't open its sign-in window. Restart RoundLocker and try again.")
        return None
    cancel = threading.Event()
    closers: list = []
    committed, lock = [], threading.Lock()

    def stop() -> bool:
        """Cancel, unless the pairing's already being kept (False: the window stays up till it's done)."""
        with lock:
            if not committed:
                cancel.set()
            return not committed

    def keeping() -> bool:
        """cloud.sign_in's last word, as it's approved: True (cancelled) keeps nothing, else Cancel's too late."""
        with lock:
            if not cancel.is_set():
                committed.append(True)
            return cancel.is_set()

    def shown(info: dict) -> None:
        link = info["verification_uri_complete"]
        closers.append(ui.pairing(PAIR_TEXT, info["user_code"], info["fingerprint"], link, stop))
        webbrowser.open(link)

    def nap(seconds: float) -> None:
        if cancel.wait(seconds):
            raise cloud.Cancelled("cancelled on this PC")
    try:
        d = (pair or cloud.sign_in)(config=str(config), shown=shown, sleep=nap, say=log.info,
                                    cancelled=keeping)
    except cloud.Cancelled:
        log.info("Signing in to RoundLocker Cloud: cancelled")
        return None
    except Exception as e:
        log.warning("Signing in to RoundLocker Cloud failed: %r", e, exc_info=not isinstance(e, cloud.CloudError))
        ui.error(sign_in_problem(e))
        return None
    finally:
        for close in closers:
            close()
    log.info("Signed in to RoundLocker Cloud as %r (sim %r)", d.get("name"), d.get("sim_name"))
    if note := cloud.left_behind_note(d):
        log.info("%s", note)
    return d


def starts_with_windows() -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return bool(winreg.QueryValueEx(key, APP)[0])
    except OSError:
        return False


def set_starts_with_windows(on: bool, home: Path | None = None) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            winreg.SetValueEx(key, APP, 0, winreg.REG_SZ, run_command(home))
        else:
            for name in (APP, OLD_APP):   # (the old one too, if its move hasn't finished: migrate_run_value)
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass


def migrate_run_value(moved: tuple[Path, Path] | None = None) -> bool:
    """The Run value from before the rename ("Shotcast") as this name's, its command kept, and with
    `moved` (the old folder, the new one, once the folder's moved) a --home into the old folder
    pointed at the new one: whether it changed."""
    import winreg

    changed = False
    try:
        run = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE)
    except FileNotFoundError:
        return False   # (no Run key at all: nothing starts with Windows, so nothing to move)
    with run as key:
        try:
            command, kind = winreg.QueryValueEx(key, OLD_APP)
        except FileNotFoundError:
            pass
        else:
            try:
                winreg.QueryValueEx(key, APP)   # (set already: that one's kept)
            except FileNotFoundError:
                _carry_approval(winreg)
                winreg.SetValueEx(key, APP, 0, kind, command)
            winreg.DeleteValue(key, OLD_APP)
            _carry_approval(winreg, drop=True)   # (only once the old value's gone: it stays off till then)
            changed = True
        if moved:
            try:
                command, kind = winreg.QueryValueEx(key, APP)
            except FileNotFoundError:
                return changed
            if isinstance(command, str) and (fixed := appdir.repoint(command, *moved)) != command:
                winreg.SetValueEx(key, APP, 0, kind, fixed)
                changed = True
    return changed


def _carry_approval(winreg, drop: bool = False) -> None:
    """Windows' Startup apps switch for the old Run value (one turned off there stays off) copied onto the
    new one's name; with `drop`, the old one deleted instead."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY, 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            try:
                state, kind = winreg.QueryValueEx(key, OLD_APP)
            except FileNotFoundError:
                return
            if drop:
                winreg.DeleteValue(key, OLD_APP)
            else:
                winreg.SetValueEx(key, APP, 0, kind, state)
    except FileNotFoundError:
        pass


def migrate(home: str | Path | None = None) -> None:
    """The tray's first start after the rename from Shotcast (and every start till it's all done),
    while it's the only tray: the app's folder moved (appdir.migrate; the cloud's folder with it, or
    on its own where that's elsewhere), the paths into the old folder that were written down (OBS's
    stream output, config.yaml) pointed at the new one, OBS's profile and scene collection renamed,
    the Start-with-Windows value renamed, and the settings key moved. Each step that can't be done now is tried again next
    time; what happened goes to the tray's log (appdir.notes)."""
    from . import cloud, live_stream, obs_setup

    def inside(path: Path, folder: Path) -> bool:
        return path == folder or folder in path.parents

    if os.name == "nt":
        try:
            if migrate_settings():
                appdir.notes.append(f"Moved the settings from HKCU\\{OLD_SETTINGS_KEY} to HKCU\\{SETTINGS_KEY}")
        except OSError as e:   # (read from the old key meanwhile: _setting)
            appdir.notes.append(f"Couldn't move the settings to HKCU\\{SETTINGS_KEY} yet ({e})")
    given = Path(home).resolve() if home else None
    for base in dict.fromkeys((home_base(), cloud.root_base())):
        old = (Path(base) / OLD_APP).resolve()
        if given is not None and inside(given, old):
            continue   # (a --home inside the old folder: it stays where it is)
        appdir.migrate(base)
    obs_home = given or default_home()
    try:
        running = os.name == "nt" and obs_setup.portable_exe(obs_home).exists() and live_stream.obs_running()
    except OSError:
        running = True
    # Once moved (now, or at an earlier start whose repointing didn't finish: appdir.MOVED_MARK till it
    # has), the paths written into the old folder are pointed at the new one: each only changes what still
    # points there, and a stale path that made the old folder again doesn't stop it.
    done = True
    for base in dict.fromkeys((home_base(), cloud.root_base())):
        old, new = Path(base) / OLD_APP, Path(base) / APP
        mark = new / appdir.MOVED_MARK
        if new.is_dir() and (mark.exists() or not old.exists()):
            done = _repoint(old, new, given, obs=not running) and done
    old, new = home_base() / OLD_APP, home_base() / APP
    mark = new / appdir.MOVED_MARK
    moved = (old, new) if new.is_dir() and (mark.exists() or not old.exists()) else None
    if not running:   # (OBS writes its own settings over these when it exits)
        try:
            if obs_setup.rename(obs_home):
                appdir.notes.append(f"Renamed OBS's profile and scene collection to {obs_setup.NAME}")
        except (OSError, ValueError, configparser.Error) as e:   # (an .ini OBS's own reader takes, this one not)
            appdir.notes.append(f"Couldn't rename OBS's profile and scene collection yet ({e})")
    if os.name == "nt":
        try:
            if migrate_run_value(moved):
                appdir.notes.append(f"Start with Windows now starts {APP}")
        except OSError as e:
            done = False
            appdir.notes.append(f"Couldn't rename the Start with Windows entry yet ({e})")
    if done:
        for base in dict.fromkeys((home_base(), cloud.root_base())):
            try:
                (Path(base) / APP / appdir.MOVED_MARK).unlink(missing_ok=True)
            except OSError:
                pass


def _repoint(old: Path, new: Path, home: Path | None = None, obs: bool = True) -> bool:
    """After the folder's moved: config.yaml's and OBS's stream output's paths into it, pointed at
    its new place (in the new folder, its cloud profiles, and a --home elsewhere; OBS's only with `obs`,
    as it isn't running). Whether it all could be."""
    from . import obs_setup

    ok = True
    homes = [p for p in (new, home) if p is not None]
    profiles = sorted(c.parent for c in (new / "cloud").glob("*/config.yaml"))
    for where in dict.fromkeys(homes + profiles):
        config = where / "config.yaml"
        try:
            text = config.read_text(encoding="utf-8")
            if (fixed := appdir.repoint(text, old, new)) != text:
                tmp = config.with_name(config.name + ".saving")
                tmp.write_text(fixed, encoding="utf-8")
                os.replace(tmp, config)
                appdir.notes.append(f"Pointed {config}'s paths into {old} at {new}")
        except FileNotFoundError:
            pass
        except OSError as e:
            ok = False
            appdir.notes.append(f"Couldn't point {config}'s paths at {new} ({e})")
        if where not in homes:
            continue   # (a cloud profile: OBS is the self-hosted home's)
        if not obs:
            ok = False   # (OBS writes its own settings over these when it exits: next start)
            continue
        try:
            if obs_setup.repoint(where, old, new):
                appdir.notes.append(f"Pointed {where}'s OBS stream output at {new}")
        except OSError as e:
            ok = False
            appdir.notes.append(f"Couldn't point {where}'s OBS stream output at {new} ({e})")
    return ok


SETTINGS_KEY = r"Software\RoundLocker"   # the installer's and the menu's settings
OLD_SETTINGS_KEY = r"Software\Shotcast"   # theirs before the rename: moved by migrate_settings, read till then


def migrate_settings() -> bool:
    """The settings key from before the rename moved to this name's: each value the new key doesn't
    have yet (the installer may have written some already) copied over, then the old key deleted.
    Whether there was an old key."""
    import winreg

    try:
        old = winreg.OpenKey(winreg.HKEY_CURRENT_USER, OLD_SETTINGS_KEY, 0, winreg.KEY_READ)
    except FileNotFoundError:
        return False
    with old, winreg.CreateKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as new:
        i = 0
        while True:
            try:
                name, value, kind = winreg.EnumValue(old, i)
            except OSError as e:
                if getattr(e, "winerror", None) == 259:   # (ERROR_NO_MORE_ITEMS: all copied)
                    break
                raise   # (any other: the old key's kept, and read from, till a start that can)
            i += 1
            try:
                winreg.QueryValueEx(new, name)
            except FileNotFoundError:
                winreg.SetValueEx(new, name, 0, kind, value)
    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, OLD_SETTINGS_KEY)
    return True


def _setting(winreg, name: str):
    """A value from the settings key, else from the old one (not moved yet: migrate_settings)."""
    for sub in (SETTINGS_KEY, OLD_SETTINGS_KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub) as key:
                return winreg.QueryValueEx(key, name)[0]
        except FileNotFoundError:
            continue
    raise FileNotFoundError(name)


def checks_for_updates() -> bool:
    """Whether to ask GitHub for updates by itself (the installer's tick box, then the menu's)."""
    return _flag("CheckForUpdates", True)


def set_checks_for_updates(on: bool) -> None:
    _set_flag("CheckForUpdates", on)


def _flag(name: str, default: bool) -> bool:
    try:
        import winreg

        return bool(_setting(winreg, name))
    except (OSError, ImportError):
        return default


def _set_flag(name: str, on: bool) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(on))


def notifies_when_ready() -> bool:
    """Whether a notification says the booth is ready after it starts (the menu's tick box)."""
    return _flag("NotifyWhenReady", True)


def set_notifies_when_ready(on: bool) -> None:
    _set_flag("NotifyWhenReady", on)


def installs_updates() -> bool:
    """Whether a downloaded update installs by itself: as RoundLocker starts, or once GSPro's been closed
    (or nobody's struck a ball) IDLE_INSTALL_S (the menu's tick box). Off, it waits for Restart to update."""
    return _flag("InstallUpdates", True)


def set_installs_updates(on: bool) -> None:
    _set_flag("InstallUpdates", on)


def gspro_running() -> bool:
    """GSPro open (3.1's and 4.0's GSPro.exe, the beta's GSpro.exe). Not Windows: never."""
    if os.name != "nt":
        return False
    try:
        done = subprocess.run(["tasklist", "/FI", "IMAGENAME eq gspro.exe", "/NH"], capture_output=True, text=True,
                              timeout=30, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return True   # can't tell: don't install under it
    return done.returncode != 0 or "gspro.exe" in done.stdout.lower()


def remember_gspro_dir(folder: str) -> None:
    """The GSPro folder chosen in Settings, so the installer offers it next time."""
    try:
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
            winreg.SetValueEx(key, "GSProDir", 0, winreg.REG_SZ, folder)
            winreg.SetValueEx(key, "GSProDirApplied", 0, winreg.REG_SZ, folder)
    except (OSError, ImportError):
        pass


def pending_installer_gspro_dir() -> str | None:
    """The GSPro folder picked in the installer, if it hasn't been put in a config.yaml yet."""
    from . import gspro_dir

    try:
        import winreg

        folder = _setting(winreg, "GSProDir")
        try:
            applied = _setting(winreg, "GSProDirApplied")
        except OSError:
            applied = ""
    except (OSError, ImportError):
        return None
    return None if not folder or gspro_dir.same(folder, applied) else folder


def apply_installer_gspro_dir(home: Path) -> None:
    """Point config.yaml at the GSPro folder picked in the installer, once per pick (a later change
    in Settings or by hand stands until the installer is given a different folder)."""
    from . import gspro_dir
    from .config import load_config

    folder = pending_installer_gspro_dir()
    if not folder:
        return
    path = home / "config.yaml"
    try:
        if not gspro_dir.same(gspro_dir.folder_of(load_config(path).source.connector_log), folder):
            path.write_text(gspro_dir.apply(path.read_text(encoding="utf-8"), folder), encoding="utf-8")
            log.info("GSPro folder from the installer: %s", folder)
    except Exception:
        log.exception("Couldn't set the GSPro folder from the installer in config.yaml")
        return
    remember_gspro_dir(folder)


def last_backup(cfg) -> str:
    """When the last backup was taken, for the menu."""
    import json
    from datetime import datetime

    from .backup import STATE, folder

    try:
        at = datetime.fromisoformat(json.loads((folder(cfg) / STATE).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return "No backup yet"
    return f"Last backup {_when(at)}"


def _when(at) -> str:
    from datetime import datetime

    days = (datetime.now().date() - at.date()).days
    clock = at.strftime("%H:%M")
    return f"today {clock}" if days == 0 else f"yesterday {clock}" if days == 1 else at.strftime("%b %d").replace(" 0", " ")


def health_issues(log_dir: str | Path, name: str = "health.json") -> list[tuple[str, str]]:
    """(level, message) for each open issue in the booth's health file, failures first."""
    import json

    try:
        data = json.loads((Path(log_dir) / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    issues = [(i.get("level", "warn"), i.get("message", "")) for i in data.get("issues") or []]
    return sorted(issues, key=lambda i: i[0] != "fail")


# A booth's command line: `python -m commentator run`, or pip's launcher (`python ...\roundlocker.exe run`,
# or shotcast.exe, which an older install or checkout from before the rename still has), either with options (-c file, -v) before `run` (the
# word itself, not a file named run.yaml).
BOOTH_COMMAND = r"(commentator.* |(roundlocker|shotcast)(\.exe)?.?(\s+-\S+(\s+[^-\s]\S*)?)*\s+)run(?=\s|$)"


def other_booths() -> list[int]:
    """Running booths (this tray's own among them, if it started one): a source checkout's or a scheduled
    task's would commentate alongside it."""
    return [pid for pid, _ in booth_processes() or []]


def booth_processes() -> list[tuple[int, int]] | None:
    """(process id, its parent's) of every running booth; None when Windows couldn't be asked."""
    if os.name != "nt":
        return []
    # Python processes only: this PowerShell's own command line holds the pattern too.
    script = ("$ErrorActionPreference = 'Stop'; Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" "
              f"| Where-Object {{ $_.CommandLine -match '{BOOTH_COMMAND}' }} "
              "| ForEach-Object { $_.ProcessId; $_.ParentProcessId }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True,
                             timeout=30, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode:
        log.warning("Listing booths failed: %s", out.stderr.strip()[:300])
        return None
    ids = [int(p) for p in out.stdout.split() if p.isdigit()]
    return list(zip(ids[::2], ids[1::2]))


def not_started_by(own: int | None, booths: list[tuple[int, int]]) -> list[int]:
    """The booths that aren't `own` or started from it (a venv's python.exe hands over to the real one,
    with the same command line)."""
    mine = {own} if own is not None else set()
    while grown := {pid for pid, parent in booths if parent in mine} - mine:
        mine |= grown
    return [pid for pid, _ in booths if pid not in mine]


def open_running_stats(home: Path) -> None:
    """The stats page of the tray that's already running (a second launch opens it instead)."""
    try:
        url = (home / "logs" / "stats-url.txt").read_text(encoding="utf-8").strip()
    except OSError:
        url = f"http://127.0.0.1:{STATS_PORT}/"
    webbrowser.open(url)


def open_file(path: Path) -> None:
    if os.name == "nt":
        os.startfile(path)   # noqa: S606 (the user's own file, in their default editor)
    else:
        webbrowser.open(path.as_uri())


def edit_file(path: Path) -> None:
    """Notepad for .yaml and .env (Windows has no default app for either)."""
    if os.name == "nt":
        subprocess.Popen(["notepad.exe", str(path)])
    else:
        open_file(path)


# ---- the booth, as a child process -----------------------------------------------------------

def stale_errors(logs: Path) -> None:
    """A paired profile's booth-errors.log (the booths' stderr) emptied once nothing has been written to
    it for cloud_booth.LOG_DAYS, as the tray is about to open it for the next booth: no process has it
    open then. Never raises."""
    from .cloud_booth import LOG_DAYS

    path = logs / "booth-errors.log"
    try:
        if path.stat().st_mtime < time.time() - LOG_DAYS * 86400:
            path.unlink()
    except OSError:
        pass


class Booth:
    """Runs `commentator run` in the home folder and restarts it if it dies, up to RESTARTS times in
    RESTART_WINDOW_S (then it waits for Restart in the menu, so a broken setup doesn't spin)."""

    def __init__(self, home: Path, on_change=None, popen=subprocess.Popen, clock=time.monotonic,
                 expect: str | None = None, paired: bool = False) -> None:
        self.home, self.on_change, self._popen, self._clock = home, on_change or (lambda: None), popen, clock
        self.paired = paired   # (a cloud profile's: its stale crash file is emptied, cloud_booth.LOG_DAYS)
        # The pairing its tray started in (cloud.expectation), told to every booth it starts: one
        # started after this PC was paired or unpaired stops, saying so, rather than run in the other mode.
        self._expect = {} if expect is None else {EXPECT_ENV: expect}
        self.proc = None
        self.log_dirs: set[str] = set()   # (every log_dir a booth it started was given)
        self.crashes: deque[float] = deque()
        self.state = "starting"   # starting / running / stopped / crashed / other
        self._lock = threading.RLock()
        self._wanted = False
        # The booth writes this once it's up (its startup checks done): until then it's "starting".
        self.ready_file = home / "logs" / "booth-ready"
        self.mute_file = home / "logs" / MUTE_FILE
        self.card_file, self.card_ask_file = home / "logs" / CARD_FILE, home / "logs" / CARD_ASK_FILE
        self.note = None          # what a starting booth is doing that takes a while, or why it stopped
        self._told = None         # the note last given by `news`
        self._started_at = 0.0
        self.launched = 0.0      # (wall clock: what it says of rounds counts from then)
        self._announce = False   # say so when it's ready: started from here, not a crash's restart

    def start(self) -> None:
        with self._lock:
            self._wanted = True
            self._spawn()
            self._announce = True
        self.on_change()

    def _spawn(self) -> None:
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                return
            for f in (self.ready_file, self._file(BOOTH_NOTE), self._file(BOOTH_STOPPED), self.card_file,
                      self.card_ask_file):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
            self.note = self._told = None
            if self.paired:
                stale_errors(self.home / "logs")
            # Self-hosted, the booth loads the same .env files itself, as they are now: a key since taken
            # out of them isn't handed down. (Paired, it loads only its profile's, so it gets the tray's.)
            from . import dotenv

            base = os.environ if self.paired else dotenv.without_files(os.environ)
            err = open(self.home / "logs" / "booth-errors.log", "a", encoding="utf-8")
            try:
                self.proc = self._popen([python_exe(), "-m", "commentator", "run"], cwd=self.home,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                        env={**base, "ROUNDLOCKER_FILE_LOG_ONLY": "1",
                                             "ROUNDLOCKER_READY_FILE": str(self.ready_file), **self._expect,
                                             **({"ROUNDLOCKER_MUTE_FILE": str(self.mute_file),
                                                 "ROUNDLOCKER_CARD_FILE": str(self.card_file),
                                                 "ROUNDLOCKER_CARD_ASK_FILE": str(self.card_ask_file)}
                                                if self.paired else {})},
                                        creationflags=NO_WINDOW)
            finally:
                err.close()   # the child has its own handle
            self.state, self._started_at, self._announce = "starting", self._clock(), False
            self.launched = time.time()
            # (where a self-hosted one keeps its round status: watched, whatever config.yaml says later;
            # a paired one's is its profile's, which the tray's config already names)
            if not self.paired:
                try:
                    from .config import load_config

                    self.log_dirs.add(str(load_config(self.home / "config.yaml").log_dir))
                except Exception:
                    pass

    def stop(self) -> None:
        with self._lock:
            self._wanted = False
            proc, self.proc = self.proc, None
            self.state = "stopped"
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.on_change()

    def restart(self) -> None:
        self.stop()
        self.crashes.clear()
        self.start()

    def poll(self) -> bool:
        """Called every few seconds: restart a booth that died, within the limit, and see whether a
        starting one is up. True when one started from here (not a crash's restart) just got ready."""
        with self._lock:
            if not self._wanted or self.proc is None:
                return False
            if self.proc.poll() is None:
                if self.state != "starting":
                    return False
                if self.note is None and (note := self._read(BOOTH_NOTE)):
                    self.note = note
                    self.on_change()
                if self.ready_file.exists():
                    self.state = "running"
                elif self._clock() - self._started_at > STARTING_LIMIT_S:
                    log.warning("The booth hasn't said it's ready after %ds: taking it as running", STARTING_LIMIT_S)
                    self.state, self._announce = "running", False
                else:
                    return False
                announce, self._announce = self._announce, False
            else:
                self._restart_crashed()
                announce = False
        self.on_change()
        return announce

    def _file(self, name: str) -> Path:
        return self.ready_file.with_name(name)

    def _read(self, name: str) -> str | None:
        try:
            return self._file(name).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def news(self) -> str | None:
        """A note from the booth not given yet (to show as a notification), else None."""
        with self._lock:
            if self.note == self._told:
                return None
            self._told = self.note
            return self.note

    def _restart_crashed(self) -> None:
        with self._lock:
            code = self.proc.returncode
            if code == BOOTH_STOP_CODE:   # starting it again won't help: it says why, if it could write it
                stopped = self._read(BOOTH_STOPPED) or "The booth didn't start: see Open logs"
                log.error("The booth stopped (exit code %s): %s", code, stopped)
                self.proc, self.state, self.note, self._wanted = None, "crashed", stopped, False
                return
            now = self._clock()
            self.crashes.append(now)
            while self.crashes and now - self.crashes[0] > RESTART_WINDOW_S:
                self.crashes.popleft()
            log.warning("The booth stopped (exit code %s)", code)
            if len(self.crashes) > RESTARTS:
                self.proc, self.state = None, "crashed"
                self._wanted = False
                log.error("The booth keeps stopping: not restarting it until Restart in the menu")
            else:
                self._spawn()   # under the lock, so a Quit meanwhile can't be undone


# ---- publishing after an edit on the local page ---------------------------------------------

class AutoPublisher:
    """Publishes the stats site PUBLISH_AFTER_EDIT_S after the last edit on the local page (an
    exclude, a delete, a league/practice switch), so a run of edits goes up once.
    The publish is the booth's own command (stats_site.publish_command) in its own process, which
    takes stats_site.site_lock, so it never overlaps the booth's after-round publish. `command()`
    is asked when it runs, so a change in Settings counts; None means publishing is off."""

    def __init__(self, command, cwd: Path, delay: float = 60.0, run=subprocess.run, clock=time.time) -> None:
        self._command, self._cwd, self.delay, self._run, self._clock = command, cwd, delay, run, clock
        self._lock = threading.Lock()        # the status
        self._one = threading.Lock()         # one publish at a time
        self._timer: threading.Timer | None = None
        self.due: float | None = None
        self.publishing = False
        self.last: dict | None = None        # {"ok", "at", "message"}

    def changed(self) -> bool:
        """Publish in `delay` (an earlier wait starts over). False when publishing is off."""
        if self._command() is None:
            return False
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self.due = self._clock() + self.delay
            self._timer = threading.Timer(self.delay, self._fire)
            self._timer.daemon = True
            self._timer.start()
        return True

    def status(self) -> dict:
        with self._lock:
            return {"enabled": self._command() is not None, "due": self.due, "publishing": self.publishing,
                    "last": self.last, "now": self._clock()}

    def _fire(self) -> None:
        with self._one:
            with self._lock:
                if self.due is None or self.due > self._clock() + 0.5:
                    return   # a newer edit moved it: that timer publishes
                self.due, self.publishing = None, True
            ok, message = self.publish()
            with self._lock:
                self.publishing = False
                self.last = {"ok": ok, "at": self._clock(), "message": message}

    def publish(self) -> tuple[bool, str]:
        cmd = self._command()
        if cmd is None:
            return False, "publishing is off"
        try:
            done = self._run(cmd, cwd=self._cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=900, creationflags=NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("Publishing after an edit failed: %s", e)
            return False, str(e)
        text = ((done.stdout or "") + (done.stderr or "")).strip()
        last = text.splitlines()[-1] if text else f"exit {done.returncode}"
        if done.returncode == 0:
            log.info("Stats page after an edit: %s", last)
            return True, last
        log.warning("Publishing after an edit failed: %s", text[-2000:])
        return False, last


# ---- the tray --------------------------------------------------------------------------------


def _taking_turns(app):
    """Held to start the live stream or a booth, or to decide to restart to switch (from the look at
    what's running to the restart, or the booth stopped): two streams can never be live at once."""
    return getattr(app, "_turns", None) or contextlib.nullcontext()


def _restarting(app) -> bool:
    """A restart to switch, an update's install or Quit is under way: nothing more's started (held
    with _taking_turns)."""
    stop = getattr(app, "_stop", None)
    return bool(getattr(app, "_relaunched", False) or getattr(app, "_installing", False)
                or (stop is not None and stop.is_set()))


class Tray:
    def __init__(self, home: Path, cfg, first_run: bool = False, paired=None, launch_home: Path | None = None) -> None:
        from .updater import current_version

        # Paired with RoundLocker Cloud as the tray starts (a cloud.Profile, whose home `home` is): its
        # mode till it stops (commentator.cloud). `launch_home`: the self-hosted home it was started
        # for, which "Start with Windows" keeps (the pairing is looked for afresh at each start).
        self.cloud = paired
        self.launch_home = launch_home
        self.home, self.cfg, self.first_run = home, booth_config(cfg, paired), first_run
        self._log_dirs = {str(self.cfg.log_dir)}   # (round_in_progress: each the booth may write to)
        self.version = current_version()
        self.booth = Booth(home, on_change=self._refresh, expect=expectation(paired) if cloud_enabled() else None,
                           paired=paired is not None)
        if paired is not None:   # (a mute is for now: not past a restart)
            self.booth.mute_file.unlink(missing_ok=True)
        self.stats_url: str | None = None
        self.update = None            # a downloaded, checked updater.Release and its file
        self.checked_at = None        # when GitHub last said this is the latest
        self._clock = time.monotonic
        self._gspro_at = self._clock()   # GSPro last seen running (as if just closed, at the start)
        self.icon = None
        self.ui = None
        self._stop = threading.Event()
        self._quit_done = threading.Event()   # a Quit got as far as stopping the icon
        self._quit_lock = threading.Lock()
        self._live_setup = threading.Lock()
        self._cloud_busy = threading.Lock()   # (signing in or out: one at a time)
        # Starting the stream or a booth, and deciding to restart to switch, take turns (_taking_turns).
        self._turns = threading.RLock()
        self.switching = False   # paired or unpaired since it started: the switch waits for a restart
        self._relaunched = False
        self._installing = False
        self._recover_booth = False   # (a sign-out given up as an update installed: its booth, if that fails)
        self.publisher = AutoPublisher(self._publish_command, home, PUBLISH_AFTER_EDIT_S)

    def _publish_command(self) -> list[str] | None:
        from .stats_site import publish_command

        if not self.cfg.publish.enabled or getattr(self, "cloud", None) is not None:   # (none paired)
            return None
        cmd = publish_command(self.cfg)
        return cmd and [python_exe(), *cmd[1:]]   # python.exe: its output is caught

    # -- status
    def status(self) -> str:
        s = self.booth.state
        if s == "other":
            return "Another booth is running"
        if s == "crashed":
            return self.booth.note or "The booth keeps stopping: see Open logs"
        if s == "stopped":
            return "Stopped"
        if s == "starting":
            return self.booth.note or "Starting the booth\u2026"
        issues = self.issues()
        if getattr(self, "cloud", None) is not None:
            mode = "Commentary on" if self.commentary_says() == COMMENTARY_SAYS["on"] else "Recording shots"
        else:
            mode = "Commentary on" if self._commentary_on() else "Recording shots"
        return f"{mode} \u00b7 {len(issues)} warning{'s' * (len(issues) != 1)}" if issues else f"{mode} \u00b7 all good"

    def _ready_notice(self) -> str:
        issues = self.issues()
        if not issues:
            return "The booth is ready: all good."
        n = len(issues)
        return f"The booth is ready, with {n} warning{'s' * (n != 1)}: {issues[0][1]}"[:250]

    def web_settings(self):
        """Paired, with booth settings kept from the website (revision 1 on): its website-owned settings
        (a Config: the document over the app's defaults, cloud_settings.parse), which config.yaml no
        longer sets. None otherwise, and always self-hosted."""
        prof = getattr(self, "cloud", None)
        if prof is None or prof.bound is None or prof.damage:
            return None
        from . import cloud_settings

        doc = cloud_settings.kept(prof.logs, prof.bound)
        try:
            return cloud_settings.parse(doc["settings"]) if doc is not None else None
        except Exception:   # (one this app can't use: config.yaml's stand, as the booth does)
            return None

    def commentary(self) -> str | None:
        """Paired: what the booth running now last heard from the cloud of commentary
        (cloud_booth.COMMENTARY_STATES), None before it has; None self-hosted or with no booth of its own."""
        if getattr(self, "cloud", None) is None or self.booth.state not in ("starting", "running"):
            return None
        from .cloud_booth import commentary

        return commentary(self.cfg.log_dir, self.booth.launched)

    def muted(self) -> bool:
        return getattr(self, "cloud", None) is not None and self.booth.mute_file.exists()

    def commentary_says(self) -> str | None:
        """Paired: the menu's line on commentary (None with no booth of its own running)."""
        if getattr(self, "cloud", None) is None or self.booth.state not in ("starting", "running"):
            return None
        state = self.commentary()
        if state == "on" and self.muted():
            return "Commentary: muted on this PC"
        return COMMENTARY_SAYS[state]

    def mute(self, *_) -> None:
        """Paired: commentary off on this PC till Unmute or RoundLocker restarts (the booth takes it up
        within a second, mid-hole too); the plan's say is untouched."""
        self.booth.mute_file.parent.mkdir(parents=True, exist_ok=True)
        self.booth.mute_file.touch()
        self._refresh()

    def unmute(self, *_) -> None:
        self.booth.mute_file.unlink(missing_ok=True)
        self._refresh()

    def last_card(self) -> bool:
        """Paired: whether the booth has a last round's card to bring back (cloud_cards)."""
        return (getattr(self, "cloud", None) is not None and self.booth.state in ("starting", "running")
                and self.booth.card_file.exists())

    def show_last_card(self, *_) -> None:
        """The last round's card, back on the screen (the booth takes it up within a few seconds)."""
        self.booth.card_ask_file.parent.mkdir(parents=True, exist_ok=True)
        self.booth.card_ask_file.touch()

    def get_commentary(self, *_) -> None:
        if url := web_billing_url(self.cloud):
            webbrowser.open(url)

    def open_booth_settings(self, *_) -> None:
        if url := web_booth_url(self.cloud) or web_home_url(self.cloud):
            webbrowser.open(url)

    def _commentary_on(self) -> bool:
        from .config import load_config

        if (web := self.web_settings()) is not None:
            return web.commentary.enabled
        try:
            return load_config(self.home / "config.yaml").commentary.enabled
        except Exception:
            return False

    def _safe(self, fn):
        """A menu action that shows what went wrong instead of failing silently."""
        def run(*_):
            try:
                fn()
            except Exception as e:
                log.exception("%s failed", getattr(fn, "__name__", "A menu action"))
                self.error(f"That didn't work: {e}\n\nThe details are in logs\\tray-*.log.")
        return run

    def settings_saved(self) -> None:
        from .config import load_config

        try:
            self.cfg = booth_config(load_config(self.home / "config.yaml"), self.cloud)
            self._log_dirs = getattr(self, "_log_dirs", set()) | {str(self.cfg.log_dir)}
        except Exception:
            log.exception("Reloading config.yaml failed")
        self._refresh()

    def republish_for(self, keys) -> bool:
        """After Settings saved `keys` (config paths): a change under publish (the page's name, colours,
        season, where it goes) republishes the stats page shortly, as an edit on the local page does,
        and says so. True when it will."""
        if getattr(self, "cloud", None) is not None or not any(k and k[0] == "publish" for k in keys) \
                or not self.publisher.changed():
            return False
        self.notify("Your stats page republishes with the new settings in about a minute.")
        return True

    # -- actions
    def open_stats(self, *_) -> None:
        if self.cloud is not None:   # (RoundLocker Cloud: this PC's league, else the account's Home)
            if url := web_home_url(self.cloud):
                webbrowser.open(url)
            return
        if self.stats_url:
            webbrowser.open(self.stats_url)

    def restart_booth(self, *_) -> None:
        if getattr(self, "switching", False):   # (a booth started now would be in the mode it's leaving)
            self.info(SWITCH_PENDING)
            return
        if why := self.reread_env():   # (a booth started now couldn't read it either: keep this one)
            self.info(f"The booth wasn't restarted: {why}")
            return
        with _taking_turns(self):
            if _restarting(self):
                return
            if pending := getattr(self, "switching", False):   # (a switch put off as this waited its turn)
                pass
            elif self.booth.state == "other":
                for pid in other_booths():
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                                   creationflags=NO_WINDOW)
            if not pending:
                self.booth.restart()
        if pending:
            self.info(SWITCH_PENDING)

    def restart_if_between_rounds(self) -> bool:
        """The tray's own booth restarted, when it's known to be between rounds and no other booth runs
        (whose status could be the one saying so); not once Quit has begun, nor if the booth changed
        while that was checked (the outside check can take seconds). Whether it restarted."""
        booth = getattr(self, "booth", None)
        proc = getattr(booth, "proc", None)
        if getattr(booth, "state", None) not in ("starting", "running") or self.outside_booth() is not False \
                or self.round_in_progress(since=getattr(booth, "launched", None)) is not False:
            return False
        return self.restart_unchanged(proc)

    def restart_unchanged(self, proc) -> bool:
        """The booth restarted if it's still the process `proc` that was checked, and Quit hasn't begun
        (held against Quit, so a booth isn't started after it stopped this one). Whether it restarted."""
        if getattr(self, "switching", False):
            self.info(SWITCH_PENDING)
            return False
        if why := self.reread_env():   # (a booth started now couldn't read it either: keep this one)
            self.info(f"The booth wasn't restarted: {why}")
            return False
        booth = self.booth
        with _taking_turns(self), self._quit_lock, booth._lock:   # (the booth's own: a restart or crash can't swap it meanwhile)
            if (_restarting(self) or getattr(self, "switching", False)   # (a switch put off meanwhile)
                    or booth.proc is not proc or booth.state not in ("starting", "running")
                    or self.round_in_progress(since=getattr(booth, "launched", None)) is not False):   # (play since)
                return False
            booth.restart()
            return True

    def toggle_commentary(self, *_) -> None:
        """Self-hosted: the AI booth on or off in config.yaml (paired, the plan decides: mute instead)."""
        from .tray_ui import SETTINGS_LOCK, write_atomic

        path = self.home / "config.yaml"
        with SETTINGS_LOCK:
            on = not self._commentary_on()
            write_atomic(path, set_commentary(path.read_text(encoding="utf-8"), on))
        self.settings_saved()
        if on and (gaps := self._missing_keys()):
            # Its keys aren't all there: the setup wizard picks the models and voices and takes them.
            self._asked_keys = frozenset(n.key for n in gaps)
            self.setup_booth()
        self.restart_booth()

    def _missing_keys(self) -> list:
        """The API keys the self-hosted booth's models and voices need that aren't set (booth_check)."""
        from .booth_check import missing

        self.reread_files()
        try:
            return [n for n in missing(self.cfg) if n.required]
        except Exception:
            log.exception("Checking the booth's API keys failed")
            return []

    def ask_for_keys(self) -> None:
        """Once the booth is up, self-hosted with commentary on but keys it needs missing: say which,
        and offer the setup (once for each set of missing keys). Blocks on the answer: not Tk's thread."""
        if getattr(self, "cloud", None) is not None or self.ui is None or not self.ui.ok \
                or not self._commentary_on():
            return
        gaps = self._missing_keys()
        asked = frozenset(n.key for n in gaps)
        if not gaps or asked == getattr(self, "_asked_keys", None):
            return
        self._asked_keys = asked
        from .booth_check import describe

        choice = self.ui.choose(f"The AI booth is on but can't talk yet: it's missing {describe(gaps)}.\n\n"
                                "It records shots until then. Set it up now, or turn it off to just record "
                                "shots (turn it back on from this tray any time).",
                                ["Set up the AI booth", "Turn the AI booth off", "Not now"])
        if choice == 0:
            self.setup_booth()
        elif choice == 1:
            self.commentary_off()

    def commentary_off(self) -> None:
        """The AI booth turned off in config.yaml (it was on without its keys, so the booth only records
        shots either way); the booth restarts to drop its warning when it's known to be between rounds."""
        from .tray_ui import SETTINGS_LOCK, write_atomic

        path = self.home / "config.yaml"
        with SETTINGS_LOCK:
            write_atomic(path, set_commentary(path.read_text(encoding="utf-8"), False))
        self.settings_saved()
        self.restart_if_between_rounds()

    def setup_booth(self, *_) -> None:
        if self.ui is not None and self.ui.ok:
            from .booth_ui import open_setup

            open_setup(self.ui, self)
        else:
            self.settings("API keys")

    def reread_env(self) -> str | None:
        """The .env files as a booth starting now reads them (__main__._load_env), edited by hand or not,
        and with a key taken out of them gone here too (the booth started from here inherits this).
        Why they can't be read, if they can't."""
        if getattr(self, "cloud", None) is not None:   # (a profile's keys: cloud's, reread by its booth)
            return None
        from . import dotenv
        from .booth_check import KEY_NAMES

        try:
            dotenv.reload_env(dict.fromkeys((dotenv.CODE_ENV, dotenv.beside_config(self.home / "config.yaml"))),
                              also=KEY_NAMES)
        except Exception as e:
            log.exception("Rereading .env failed")
            return f".env couldn't be read (save it as UTF-8 text, KEY=value lines): {e}"
        return None

    def reread_files(self) -> str | None:
        """config.yaml and .env as a booth starting now would read them (either may have been edited by
        hand since), for the checks and the test run here. Why config.yaml can't be read, if it can't."""
        if getattr(self, "cloud", None) is not None:
            return None
        from .config import load_config

        if why := self.reread_env():
            return why
        try:
            self.cfg = booth_config(load_config(self.home / "config.yaml"), self.cloud)
            self._log_dirs = getattr(self, "_log_dirs", set()) | {str(self.cfg.log_dir)}
        except Exception as e:
            log.exception("Reloading config.yaml failed")
            return f"config.yaml couldn't be read, so the booth can't start with it: {e}"
        self._refresh()
        return None

    def test_booth(self, *_) -> None:
        if self.round_in_progress():
            self.info("A round is in progress: test the booth between rounds, so the test lines don't talk over it.")
            return
        if self.ui is not None and self.ui.ok:
            from .booth_ui import open_test

            open_test(self.ui, self)
        else:
            self.info("Run  roundlocker test-booth  in the Command prompt (More) to test the booth"
                      + (" (paired: the speakers)." if getattr(self, "cloud", None) is not None else "."))

    def round_in_progress(self, since: float | None = None) -> bool | None:
        """Whether the booth is in a round (or still talking after one), from the status it keeps in
        log_dir/round.json; None when that can't be told (no status, or none written lately, or before
        `since`)."""
        from .booth_check import round_now

        # (every log_dir the config has named: a booth started before it was changed still writes the old one)
        self._log_dirs = getattr(self, "_log_dirs", set()) | {str(self.cfg.log_dir)}
        booth = getattr(self, "booth", None)
        seen = {round_now(d, since) for d in self._log_dirs | getattr(booth, "log_dirs", set())}
        return True if True in seen else False if False in seen else None

    def outside_booth(self) -> bool | None:
        """Whether a booth this tray didn't start is running now (its rounds can't be seen from here);
        None when that couldn't be checked."""
        own = getattr(getattr(getattr(self, "booth", None), "proc", None), "pid", None)
        booths = booth_processes()
        return None if booths is None else bool(not_started_by(own, booths))

    def struck_ago(self) -> float | None:
        """Seconds since the booth last saw a ball struck (anywhere: range, practice, a round; its start
        if none since), from log_dir/round.json; None when that can't be told."""
        try:
            status = json.loads((Path(self.cfg.log_dir) / ROUND_STATUS).read_text(encoding="utf-8"))
            if time.time() - float(status["updated"]) > ROUND_STATUS_STALE_S:
                return None
            return max(0.0, time.time() - float(status["struck"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def live_now(self) -> bool:
        """On air, as the booth's stream mirror last wrote it."""
        try:
            return bool(json.loads((Path(self.cfg.log_dir) / "live.json").read_text(encoding="utf-8")).get("live"))
        except (OSError, ValueError):
            return False

    def surely_off_air(self) -> bool:
        """The stream's off air for sure: live.json says so, or there's none. One being rewritten (read
        half-written) isn't sure."""
        try:
            return not json.loads((Path(self.cfg.log_dir) / "live.json").read_text(encoding="utf-8")).get("live")
        except FileNotFoundError:
            return True
        except (OSError, ValueError, AttributeError):
            return False

    def toggle_live(self, *_) -> None:
        if getattr(self, "cloud", None) is not None:   # (the self-hosted booth's: none paired)
            return
        from .live_stream import Obs, ObsError

        obs = Obs(self.cfg.live.obs_host, self.cfg.live.obs_port)
        try:
            up = obs.live()
        except ObsError:
            up = None   # OBS isn't running (the booth starts it only once the stats page is published)
        if up:
            obs.stop()
            self.notify("Stopping the live stream.")
            return
        if not (self.cfg.publish.bucket or self.cfg.live.local_keep_days):
            self.error("The stream plays on the stats page's Live tab once the stats page is published "
                       "(Settings, Sharing), or is kept on this PC (Settings, Video): neither is on.")
            return
        if up is False:
            if self._start_stream(obs):
                self.notify(self._live_starting())
            return
        threading.Thread(target=self._start_obs_and_stream, args=(obs,), name="live-start", daemon=True).start()

    def _start_obs_and_stream(self, obs) -> None:
        from . import live_stream, obs_setup

        try:
            self.notify("Starting OBS, then the live stream.")
            portable = obs_setup.portable_exe(self.home)
            exe = self.cfg.live.obs_path or (portable if portable.exists() else None)
            if not live_stream.launch_obs(exe) and not live_stream.obs_running():
                raise RuntimeError("OBS isn't installed: set up the live stream again (More menu)")
            obs_setup.wait_for(obs, 60)
            if self._start_stream(obs):
                self.notify(self._live_starting())
        except Exception as e:
            log.exception("Starting the live stream failed")
            self.error(f"That didn't work: {e}\n\nThe details are in logs\\tray-*.log.")

    def _start_stream(self, obs) -> bool:
        """OBS's output started, unless RoundLocker is restarting to switch (said so). Whether it started."""
        with _taking_turns(self):
            if not _restarting(self):
                self._stream_starts = getattr(self, "_stream_starts", 0) + 1   # (an idle install looking: not now)
                try:
                    obs.start()
                finally:   # (nor one that looked while OBS was starting)
                    self._stream_starts += 1
                    self._stream_started = time.monotonic()
                return True
        self.notify(STREAM_NOT_STARTED)
        return False

    def _live_starting(self) -> str:
        if self.cfg.publish.bucket:
            return "Starting the live stream: it's on the stats page in about 20 seconds."
        return "Recording GSPro: the video's kept on this PC (More, Open the recordings folder)."

    def open_recordings(self, *_) -> None:
        if getattr(self, "cloud", None) is not None:   # (the self-hosted booth's: none paired)
            return
        from . import local_video

        where = local_video.folder(self.cfg.live, self.home)
        if where is None:
            return self.info("Round videos aren't kept on this PC: turn them on in Settings, Video.")
        where.mkdir(parents=True, exist_ok=True)
        open_file(where)

    def setup_live(self, *_) -> None:
        if getattr(self, "cloud", None) is not None:   # (the self-hosted booth's: none paired)
            return
        from . import obs_setup

        if not self._live_setup.acquire(blocking=False):
            self.notify("The live stream is already being set up.")
            return
        try:
            if obs_setup.installed(self.home) or self.ui is None or self.ui.ask(
                    f"Set up the live stream on the stats page?\n\nThis downloads OBS Studio {obs_setup.OBS_VERSION} "
                    f"({obs_setup.OBS_ZIP_MB} MB) into the RoundLocker folder, apart from any other OBS, and sets it up "
                    f"to stream GSPro's screen and sound while rounds are played."):
                threading.Thread(target=self._setup_live, name="live-setup", daemon=True).start()
                return
        except BaseException:
            self._live_setup.release()
            raise
        self._live_setup.release()

    def _setup_live(self) -> None:
        from . import dotenv, live_stream, obs_setup
        from .config import load_config
        from .tray_ui import SETTINGS_LOCK, write_atomic

        try:
            if live_stream.obs_running():
                self.error("OBS is running: close it first (right-click its icon by the clock, then Exit), "
                           "then set up the live stream again.")
                return
            if not obs_setup.installed(self.home):
                self.notify(f"Downloading OBS ({obs_setup.OBS_ZIP_MB} MB): this takes a few minutes.")
                obs_setup.download(self.home)
            with SETTINGS_LOCK:
                cfg_path, env_path = self.home / "config.yaml", self.home / ".env"
                cfg = load_config(cfg_path)
                env = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
                password = env_value(env, live_stream.PASSWORD_ENV) or obs_setup.new_password()
                playlist = self.home / cfg.live.dir / cfg.live.playlist
                playlist.parent.mkdir(parents=True, exist_ok=True)
                obs_setup.write_settings(self.home, password, playlist, cfg.live.obs_port)
                write_atomic(env_path, set_env(env, live_stream.PASSWORD_ENV, password))
                dotenv.set_from_file(live_stream.PASSWORD_ENV, password)
                if not cfg.live.enabled:
                    write_atomic(cfg_path, set_yaml(cfg_path.read_text(encoding="utf-8"), ("live", "enabled"), True))
            self.settings_saved()
            obs_setup.launch(self.home)
            obs = live_stream.Obs(cfg.live.obs_host, cfg.live.obs_port, password=password)
            obs_setup.wait_for(obs)
            obs_setup.configure(obs)
            self.restart_booth()
            kept = (f" Each round's video is kept on this PC for {cfg.live.local_keep_days} days "
                    f"(More, Open the recordings folder)." if cfg.live.local_keep_days else "")
            if cfg.publish.bucket:
                self.info("The live stream is set up. OBS starts with RoundLocker, runs by the clock and streams "
                          "GSPro while rounds are played (on the stats page's Live tab); \"Start the live "
                          "stream\" in this menu tries it now." + kept)
            elif kept:
                self.info("OBS is set up. It starts with RoundLocker, runs by the clock and records GSPro while "
                          "rounds are played." + kept + " Publishing the stats page (Settings, Sharing) "
                          "streams it on the page's Live tab too.")
            else:
                self.info("OBS is set up. The live stream plays on the stats page's Live tab, so it starts "
                          "once the stats page is published (Settings, Sharing): then OBS starts with RoundLocker "
                          "and streams GSPro while rounds are played.")
        except Exception as e:
            log.exception("Setting up the live stream failed")
            self.error(f"Setting up the live stream didn't finish: {e}\n\nThe details are in logs\\tray-*.log.")
        finally:
            self._live_setup.release()
            self._refresh()

    def _console_env(self, env: dict | None = None) -> dict | None:
        """A console's environment: `env` (None: this process's, as it is). Paired with RoundLocker Cloud,
        without the profile's AI and voice keys and OBS's password this tray loaded: the window can stay open past an
        unpair, and a RoundLocker started in it loads the keys of whatever it then runs as for itself."""
        if getattr(self, "cloud", None) is None:
            return env
        from .cloud import ENV_KEYS, LOCAL_ENV_KEYS

        return {k: v for k, v in (os.environ if env is None else env).items()
                if k not in ENV_KEYS and k not in LOCAL_ENV_KEYS}

    def screen_check(self, *_) -> None:
        subprocess.Popen(["cmd", "/k", python_exe(), "-m", "commentator", "screen-check", "--delay", "8"],
                         cwd=self.home, env=self._console_env(), creationflags=NEW_CONSOLE)
        self.notify("Bring GSPro to the front: the screen check reads it in 8 seconds.")

    def command_prompt(self, *_) -> None:
        """A terminal in the home folder where `roundlocker <command>` runs this app's Python."""
        from . import dotenv

        py = Path(python_exe()).parent
        # (each command there loads .env itself, as it is then: none inherits a key since taken out of it)
        env = {**dotenv.without_files(os.environ), "PATH": os.pathsep.join([str(py), str(py / "Scripts"), os.environ.get("PATH", "")])}
        hello = "RoundLocker commands: roundlocker --help (for example roundlocker publish, roundlocker backup)"
        subprocess.Popen(["cmd", "/k", "echo", hello], cwd=self.home, env=self._console_env(env),
                         creationflags=NEW_CONSOLE)

    def back_up(self, *_) -> None:
        def work():
            from . import backup

            try:
                path = backup.run(self.cfg)
                where = backup.folder(self.cfg)
                s3 = " It's in the S3 bucket too." if self.cfg.backup.s3 else ""
                self.info(f"Backed up the season to {path.name} in {where}.{s3}" if path else
                          f"Nothing changed since the last backup ({last_backup(self.cfg).split(' ', 2)[-1]}), "
                          f"so there's nothing new to save.")
            except Exception as e:
                log.exception("Backup failed")
                self.error(f"The backup failed: {e}")
            finally:
                self._refresh()
        threading.Thread(target=work, daemon=True).start()

    def problem_report(self, *_) -> None:
        def work():
            from . import report

            description = ""
            if self.ui is not None:
                description = self.ui.describe(
                    "What went wrong? Say what you saw and roughly when (optional: leave it blank if you "
                    "like). It goes in the report with the logs.", "Make report")
                if description is None:
                    return
            try:
                path = report.build(self.cfg, self.home / "config.yaml", description,
                                    paired=getattr(self, "cloud", None) is not None)
            except Exception as e:
                log.exception("Problem report failed")
                self.error(f"Couldn't make the problem report: {e}")
                return
            what = ("It has the booth's logs, GSPro's log, the screens the booth kept and the season's "
                    "player names, but no API keys.")
            url = self.cfg.report.upload_url
            if url and self.ui is not None and self.ui.ask(
                    f"Saved {path.name}. {what}\n\nSend it to RoundLocker support now? You'll get a short "
                    "code to pass on to whoever is helping you. Reports are deleted after two weeks."):
                try:
                    code = report.show_code(report.upload(path, url))
                    self.ui.code("Sent. Your report code is:", code,
                                 "Pass it on to whoever is helping you (it's in the tray log too). "
                                 f"The zip is also saved in {path.parent}.")
                    return
                except Exception as e:
                    log.exception("Sending the problem report failed")
                    self.error(f"Couldn't send the report ({e}). It's saved in {path.parent} (opening it "
                               "now): send the zip some other way.")
                    open_file(path.parent)
                    return
            open_file(path.parent)
            self.info(f"Saved {path.name} in {path.parent} (opened). {what} "
                      "Send it to whoever is helping you.")
        threading.Thread(target=work, daemon=True).start()

    def settings(self, tab: str | None = None) -> None:
        if self.ui is not None:
            self.ui.open_settings(self, tab)
        else:
            edit_file(self.home / "config.yaml")

    def toggle_start_with_windows(self, *_) -> None:
        set_starts_with_windows(not starts_with_windows(), getattr(self, "launch_home", None) or self.home)
        self._refresh()

    def toggle_ready_notice(self, *_) -> None:
        set_notifies_when_ready(not notifies_when_ready())
        self._refresh()

    def toggle_update_checks(self, *_) -> None:
        set_checks_for_updates(not checks_for_updates())
        self._refresh()

    def toggle_update_installs(self, *_) -> None:
        set_installs_updates(not installs_updates())
        self._refresh()

    def check_updates(self, *_) -> None:
        threading.Thread(target=self._check_updates, args=(True,), daemon=True).start()

    def _check_updates(self, told: bool = False) -> None:
        from datetime import datetime

        from . import updater

        try:
            release = updater.check(self.version)
            if release is None:
                self.checked_at = datetime.now()
                if told:
                    self.info(f"RoundLocker {self.version} is the latest version.")
                return
            path = updater.download(release, self.home / "updates")
            self.update = (release, path)
            self._refresh()
            later = ("it installs itself when RoundLocker next starts, or once nobody's played for a while"
                     if installs_updates() else "choose Restart to update in the tray menu")
            text = (f"RoundLocker {release.version} is downloaded and ready (you have {self.version}).\n\n"
                    "Update now? RoundLocker restarts for it, so not in the middle of a round. "
                    f"Later: {later}.")
            if told:
                if self.ui is not None and self.ui.ask(text):
                    self.apply_update()
            else:
                self.notify(f"RoundLocker {release.version} is ready: {later}.")
        except Exception as e:
            log.warning("Update check failed: %r", e)
            if told:
                self.error(f"Couldn't check for updates: {e}")
        finally:
            self._refresh()

    def apply_update(self, *_, clear=None) -> bool:
        """Whether it's installing (this app quits for it); False if not, as another's already under way
        or `clear()`, asked in turn with stream starts, says something's come on since it was looked at."""
        if not self.update:
            return False
        with _taking_turns(self):
            if _restarting(self) or (clear is not None and not clear()):
                return False
            self._installing = True   # (nothing's started as it installs: the booth stays stopped)
        was = self.booth.state
        try:
            self.booth.stop()
        except Exception:
            with _taking_turns(self):
                self._installing = False   # (not installing: the booth's left as the failed stop left it)
            raise
        try:
            self._install(self.update[0].version, self.update[1])
        except Exception:
            with _taking_turns(self):
                self._installing = False
                recover, self._recover_booth = getattr(self, "_recover_booth", False), False
                if _restarting(self):   # (quit meanwhile: stays stopped)
                    pass
                elif was in ("running", "starting") or recover:
                    self.booth.start()   # the installer never ran: back to recording
                else:                    # not running from here (another's booth, a crashed or stopped one): as it was
                    self.booth.state = was
            raise
        self.quit()
        return True

    def _install(self, version: str, installer: Path) -> None:
        """Back the season up and run the installer, which closes this app (the booth already stopped)."""
        from . import updater

        try:
            from . import backup

            path = backup.pre_update(self.cfg, self.version)
            log.info("Season backup before the update: %s", path.name if path else "no database yet")
        except Exception:
            log.exception("Season backup before the update failed (updating anyway: it doesn't touch the season)")
        # The folder RoundLocker starts in again: paired, the self-hosted one it was started for, never
        # the cloud profile (which would then be taken for the self-hosted home once unpaired).
        home = (getattr(self, "launch_home", None) or self.home).resolve()
        updater.install(installer, version, home if home != default_home().resolve() else None)

    def install_at_start(self) -> bool:
        """As RoundLocker starts, before the booth: an update downloaded earlier installs now, unless
        something's on anyway (GSPro open, a booth left from before, a round or the stream). True when
        it's installing, and this app should end."""
        from . import updater

        folder = self.home / "updates"
        found = updater.downloaded(folder, self.version) if installs_updates() else None
        if not found or updater.auto_tried(folder, found[0]):
            return False
        if gspro_running() or other_booths() or self.round_in_progress() or not self.surely_off_air():
            log.info("Not installing the downloaded update to %s as RoundLocker starts: GSPro or a booth is running", found[0])
            # Offered in the menu, and installed once idle, without waiting for the next check.
            self.update = (updater.Release(version=found[0], url="", sha256_url="", name=found[1].name, page=""), found[1])
            return False
        log.info("Installing the downloaded update to %s as RoundLocker starts", found[0])
        updater.mark_auto(folder, found[0])
        self._install(*found)
        return True

    def install_when_idle(self) -> bool:
        """Every GSPRO_CHECK_S: a downloaded update installs once GSPro's been closed IDLE_INSTALL_S, or
        is open but nobody's struck a ball in that long (then only after a countdown on screen that can
        postpone it), with no round on, the stream surely off air and no booth this tray didn't start.
        True when it's installing."""
        from . import updater

        now = self._clock()
        streams = getattr(self, "_stream_starts", 0)
        open_ = gspro_running()
        if open_:
            self._gspro_at = now
        if not self.update or not installs_updates() or now < getattr(self, "_postponed_until", 0.0):
            return False
        if open_:
            ago = self.struck_ago()
            if ago is None or ago < IDLE_INSTALL_S or self.ui is None or not self.ui.ok:
                return False
        elif now - self._gspro_at < IDLE_INSTALL_S:
            return False
        version = self.update[0].version
        if not self._clear_to_install(version):
            return False
        if open_:
            mins = int(ago // 60)
            if not self.ui.countdown(
                    f"RoundLocker {version} is ready, and nobody's hit a shot in {mins} minutes, so it installs "
                    "in {s} seconds. GSPro stays open; the booth is back in about a minute.",
                    INSTALL_WARN_S, "Install now", "Postpone"):
                self._postponed_until = self._clock() + IDLE_INSTALL_S
                log.info("Update to %s postponed from its countdown", version)
                return False
            # A shot, round or stream since the countdown began calls it off, and so does unticking it.
            ago = self.struck_ago()
            if ago is None or ago < IDLE_INSTALL_S or not installs_updates() or not self._clear_to_install(version):
                log.info("Update to %s not installed: play started during its countdown", version)
                return False
            log.info("Installing the update to %s: GSPro's open but nobody's hit a shot in %d minutes", version, mins)
        else:
            log.info("Installing the update to %s: GSPro's been closed %d minutes", version, (now - self._gspro_at) // 60)
        updater.mark_auto(self.home / "updates", version)
        try:   # (not if the stream's been started from the menu since it was looked at)
            return self.apply_update(clear=lambda: getattr(self, "_stream_starts", 0) == streams
                                     and time.monotonic() - getattr(self, "_stream_started", -STREAM_SETTLE_S)
                                     >= STREAM_SETTLE_S)
        except Exception:
            log.exception("Installing the update to %s failed", version)
            self.notify(f"RoundLocker {version} didn't install: choose Restart to update in the menu.")
            return False

    def _clear_to_install(self, version: str) -> bool:
        """Nothing an install would interrupt: no round, the stream surely off air, no booth this tray
        didn't start, and this version not already tried."""
        from . import updater

        if self.booth.state == "other" or self.round_in_progress() or not self.surely_off_air() \
                or updater.auto_tried(self.home / "updates", version):
            return False
        own = getattr(self.booth.proc, "pid", None)
        return not not_started_by(own, booth_processes() or [])   # one started since, not from here

    def _after_update(self) -> None:
        from . import updater

        try:
            done = updater.after_update(self.home / "updates", self.version)
        except Exception as e:
            log.warning("Couldn't read the last update's note: %r", e)
            return
        if done is not None:
            ok, text, was = done
            log.info("Update: %s", text)
            if ok:
                self.publisher.changed()   # the new version's page and figures, without waiting for a round
                if self._whats_new(text, changelog.between(was or "0", self.version)):
                    return
            (self.info if ok else self.error)(text)

    def _whats_new(self, heading: str, releases: list) -> bool:
        """The What's new window: `releases`' changes under `heading`. False with nothing to show it in."""
        if not releases or self.ui is None or not self.ui.ok:
            return False
        self.ui.whats_new(heading, changelog.text(releases))
        return True

    def whats_new(self, *_) -> None:
        """What's new, from the menu: the last few releases."""
        if not self._whats_new(f"What's new in RoundLocker {self.version}",
                               [r for r in changelog.releases() if not changelog.newer(r.version, self.version)][:5]):
            webbrowser.open(CHANGELOG_URL)

    def open_folder(self, *_) -> None:
        open_file(self.home)

    def open_logs(self, *_) -> None:
        open_file(self.home / "logs")

    def edit_config(self, *_) -> None:
        edit_file(self.home / "config.yaml")

    def edit_keys(self, *_) -> None:
        edit_file(self.home / ".env")

    def about(self, *_) -> None:
        webbrowser.open("https://github.com/jjmerri/roundlocker#readme")

    def quit_asked(self, *_) -> None:
        """Quit from the menu: it's the last item, easy to hit by mistake, and takes the booth and the
        stream off air, so it asks first."""
        if self.ui is not None and self.ui.ok and not self.ui.ask(
                "Quit RoundLocker?\n\nThe booth stops commenting and the live stream goes off air until it's started again."):
            log.info("Quit from the menu: cancelled")
            return
        log.info("Quit from the menu")
        self.quit()

    def quit(self, *_) -> None:
        with _taking_turns(self), self._quit_lock:   # (a stream or booth being started: started first, then stopped)
            again = self._stop.is_set()
            self._stop.set()
        if again and self.icon is not None:
            if self._quit_done.is_set():
                # Quit again after one that left the icon's loop running (pystray's stop() acts once).
                _exit_now("Quit again with the tray still up: exiting")
            return   # (the first is still stopping things)
        try:
            try:
                self.booth.stop()
            except Exception:
                log.exception("Stopping the booth failed")
            if self.cfg.live.enabled and (self.cfg.publish.bucket or self.cfg.live.local_keep_days
                                          or self.cloud is not None):
                # Stopping the booth ends it outright, so it never got to take the stream off air: OBS's
                # output is stopped here (paired, the cloud ends a stream it stops hearing from).
                from .live_stream import off_air

                try:
                    off_air(self.cfg)
                except Exception:
                    log.exception("Taking the live stream off air failed")
        finally:
            try:
                if self.icon is not None:
                    try:
                        self.icon.stop()
                    finally:
                        # Its loop has been seen to go on after this: the tray stayed up with no booth,
                        # holding the one-copy lock, so starting RoundLocker again did nothing.
                        threading.Thread(target=_exit_after, args=(QUIT_GRACE_S,), name="quit-watchdog",
                                         daemon=True).start()
            finally:
                self._quit_done.set()

    # -- RoundLocker Cloud
    def restart_blocker(self) -> str | None:
        """Why RoundLocker can't restart itself now (to switch to or from RoundLocker Cloud), else None:
        a round in progress (or the booth not yet saying whether one is), the live stream on, or a booth
        this tray didn't start (whose rounds can't be seen). GSPro open between rounds is fine."""
        booth = self.booth
        outside = self.outside_booth()   # (also when it was there as this tray started: it may be closed since)
        if outside:
            return "RoundLocker's booth is running in another window (close that window)"
        if outside is None:
            return "RoundLocker can't check whether its booth is running in another window"
        # OBS is asked whatever the tray's config says of the stream (the booth's may have changed since),
        # and then whatever this tray's running booth itself wrote (in any log_dir it was given).
        obs = self.obs_live(always=True)   # (the slow looks first: the round's is the last, just before acting on it)
        if obs:
            return "the live stream is on"
        if obs is None:
            return "OBS is open and didn't say whether it's streaming"
        if self.booth_says_live():
            return "the live stream is on"
        if booth.state in ("starting", "running"):
            now = self.round_in_progress(since=booth.launched)
            if now:
                return "a round is in progress"
            if now is None:
                return "RoundLocker can't tell yet whether a round is in progress"
        return None

    def booth_says_live(self) -> bool:
        """This tray's running booth says it's on air (its live.json, in any log_dir it was given), or
        one it wrote can't be read. A live.json from before it started (an earlier booth's) isn't its."""
        booth = self.booth
        if booth.state not in ("starting", "running"):
            return False
        dirs = getattr(self, "_log_dirs", set()) | getattr(booth, "log_dirs", set()) | {str(self.cfg.log_dir)}
        for folder in dirs:
            path = Path(folder) / "live.json"
            try:
                if path.stat().st_mtime < booth.launched:
                    continue
                if json.loads(path.read_text(encoding="utf-8")).get("live"):
                    return True
            except FileNotFoundError:
                continue
            except (OSError, ValueError, AttributeError):   # (being rewritten: not sure)
                return True
        return False

    def obs_live(self, always: bool = False) -> bool | None:
        """Whether OBS is streaming (its output's on), before live.json says so; None: OBS is open but
        didn't answer. False without the live stream set up (unless `always`), or OBS closed."""
        if not (always or self.cfg.live.enabled):
            return False
        import importlib.util

        if importlib.util.find_spec("websocket") is None:   # (no live-stream extra: no stream of ours to be on)
            return False
        from . import live_stream

        try:
            return live_stream.Obs(self.cfg.live.obs_host, self.cfg.live.obs_port).live()
        except live_stream.ObsError as e:
            if isinstance(e.__cause__, ConnectionRefusedError):   # (nothing listening: OBS closed)
                return False
            log.info("OBS didn't say whether it's streaming: %r", e)
            return None
        except Exception as e:
            log.info("OBS didn't say whether it's streaming: %r", e)
            return None

    def finish_switch(self, done: str = "") -> bool:
        """Restart RoundLocker in its new mode (paired or unpaired since it started) if that's safe now
        (restart_blocker); else say why it can't yet, with the menu's FINISH_SWITCH left to do it.
        Whether it's restarting."""
        self.switching = True
        self._refresh()
        # (no stream or booth started between the look and the restart: one would still be live after it)
        with _taking_turns(self):
            why = self.restart_blocker()
            failed = False
            if not why:
                with self._quit_lock:   # (one restart, and none once Quit has begun)
                    if _restarting(self):   # (Quit, a restart or an update's install under way)
                        return False
                    log.info("Restarting RoundLocker to switch %s RoundLocker Cloud",
                             "from" if getattr(self, "cloud", None) is not None else "to")
                    try:
                        relaunch(getattr(self, "launch_home", None) or self.home, os.getpid())
                        self._relaunched = True
                    except Exception:
                        log.exception("Restarting RoundLocker to switch failed")
                        failed = True
        if why:
            log.info("Not restarting to switch: %s", why)
            self.info(f"{done} RoundLocker has to restart to switch, and it won't while {why}. Once that's "
                      f"over, choose \"{FINISH_SWITCH}\" in the tray menu.".strip())
            return False
        if failed:
            self.error(f"{done} RoundLocker couldn't restart itself to switch. Quit RoundLocker from the tray "
                       "menu, then start it again.".strip())
            return False
        threading.Thread(target=_exit_after, args=(RESTART_QUIT_S,), name="restart-watchdog", daemon=True).start()
        if done:
            self.notify(f"{done} RoundLocker is restarting.")
        self.quit()
        return True

    def sign_in(self, *_) -> None:
        threading.Thread(target=self._safe(self._sign_in), name="sign-in", daemon=True).start()

    def _sign_in(self) -> None:
        if not self._cloud_busy.acquire(blocking=False):
            return
        try:
            # (once signed in, the booth that's running can't be started again until RoundLocker restarts)
            if why := self.restart_blocker():
                self.info(f"You can't sign in while {why}: RoundLocker has to restart to switch. Try again once "
                          "that's over.")
                return
            d = sign_in(self.ui, self.home / "config.yaml")
        finally:
            self._cloud_busy.release()
        if d is not None:
            self.finish_switch(f"Signed in to RoundLocker Cloud as {d.get('name')}, sim {d.get('sim_name')}.")

    def sign_out(self, *_) -> None:
        threading.Thread(target=self._safe(self._sign_out), name="sign-out", daemon=True).start()

    def _sign_out(self) -> None:
        if not self._cloud_busy.acquire(blocking=False):
            return
        try:
            out = self._unpair()
        finally:
            self._cloud_busy.release()
        if out:
            try:   # (so it starts self-hosted, not at the first start's choice, with no setup there yet)
                prepare_home(self.launch_home)
            except Exception:
                log.exception("Making the self-hosted home failed")
            self.finish_switch("Signed out of RoundLocker Cloud.")

    def _unpair(self) -> bool:
        """Sign out, as SIGN_OUT_ASK says (cloud.unpair), once that's confirmed and it's safe to stop the
        booth, which holds the pairing; with rounds not on RoundLocker Cloud yet, or it not confirming,
        only if "Sign out anyway" is chosen. Whether it's signed out; if not, the booth runs again."""
        from . import cloud

        if self.ui is None or not self.ui.ask(SIGN_OUT_ASK):
            return False
        booth = self.booth
        proc, force, out, stuck = booth.proc, False, False, False
        said: list[str] = []

        def say(text: str) -> None:
            log.info("Sign-out: %s", text)
            said.append(text)
        try:
            with _taking_turns(self):   # (nothing started between the look and the booth stopped)
                if why := self.restart_blocker():
                    out = True   # (nothing stopped: nothing to start again)
                else:
                    with self._quit_lock:
                        if _restarting(self):
                            return False
                        try:
                            booth.stop()
                        except Exception:
                            log.exception("Stopping the booth to sign out failed")
                            stuck = True
            if why:
                self.info(f"You can't sign out while {why}: RoundLocker has to restart to switch. Try again once "
                          "that's over.")
                return False
            if stuck:
                self.info("Not signed out: RoundLocker's booth didn't close. Nothing was changed; try again in "
                          "a minute.")
                return False
            while not out:
                try:
                    cloud.unpair(self.cloud, cloud.store(), force, say=say, held=("tray",), wait=UNPAIR_WAIT_S)
                    out = True
                except cloud.NotUnpaired as e:
                    log.info("Not signed out: %s", e)
                    if force or not e.forceable:
                        self.info(unpair_refusal(e))
                        return False
                    now = cloud.inspect()
                    cut_off = (now or self.cloud).problem is not None
                    again = isinstance(e, cloud.Unsent) and bool(e.given_up) and not cut_off
                    pick = self.ui.choose(unpair_offer(e, cut_off),
                                          [SEND_AGAIN] * again + ["Sign out anyway", "Cancel"])
                    if again and pick == 0:
                        from . import cloud_rounds

                        cloud_rounds.retry_refused(str(self.cloud.db))
                        self.info("RoundLocker will try sending them again. Sign out once they've gone.")
                        return False
                    if pick != again:
                        return False
                    force = True
        finally:
            if not out:
                self._booth_after_sign_out(proc)
        if any("on the site" in text for text in said):   # (the rest of what's said is for the log)
            if self.ui is not None and self.ui.ok:   # (read before RoundLocker restarts)
                self.ui.choose(SIGNED_OUT_UNCONFIRMED, ["OK"])
            else:
                self.info(SIGNED_OUT_UNCONFIRMED)
        return True

    def _booth_after_sign_out(self, proc) -> None:
        """Signing out didn't go through: a booth runs again, whatever it was doing before (none saved
        and put back: what's running is looked at). One running is kept: this tray's (started from the
        menu meanwhile), the one that wouldn't stop (`proc`, watched again), or another's; else one starts."""
        booth = self.booth
        if (now := booth.proc) is not None and now.poll() is None:
            return
        stuck = proc is not None and proc is not now and proc.poll() is None
        outside = False if stuck else self.outside_booth()   # (slow: not under the Quit lock)
        with _taking_turns(self), self._quit_lock:
            if getattr(self, "_installing", False) and not self._stop.is_set():
                self._recover_booth = True   # (the update's to start it, should it fail)
                return
            if _restarting(self) or (now := booth.proc) is not None and now.poll() is None:
                return
            if stuck:
                with booth._lock:   # (it wouldn't stop: watched again, not started twice)
                    booth.proc, booth._wanted, booth.state = proc, True, "running"
            elif outside:
                booth.state = "other"
            else:
                booth.start()

    def notify(self, text: str) -> None:
        """A Windows notification, for things nobody asked about (they may not show: Focus assist, or
        notifications off for Python)."""
        log.info("Notice: %s", text)
        if self.icon is not None:
            try:
                self.icon.notify(text, APP)
            except Exception:
                pass

    def info(self, text: str) -> None:
        """A message box, for the result of something chosen in the menu."""
        if self.ui is not None:
            self.ui.info(text)
        else:
            self.notify(text)

    def error(self, text: str) -> None:
        if self.ui is not None:
            self.ui.error(text)
        else:
            self.notify(text)

    def update_label(self) -> str:
        if self.update:
            return f"Restart to update to {self.update[0].version}"
        if self.checked_at:
            return f"Check for updates (up to date, {_when(self.checked_at)})"
        return "Check for updates"

    # -- menu
    def menu(self):
        import pystray

        item, sep = pystray.MenuItem, pystray.Menu.SEPARATOR
        warnings = self.issues

        def warning_items():
            return [item(f"{'Problem' if lvl == 'fail' else 'Warning'}: {msg}"[:120], None, enabled=False)
                    for lvl, msg in warnings()[:10]]

        safe = self._safe
        return pystray.Menu(
            item(lambda _: self.status(), None, enabled=False),
            item(lambda _: last_backup(self.cfg), None, enabled=False, visible=lambda _: self.cloud is None),
            item(FINISH_SWITCH, safe(lambda: threading.Thread(target=safe(self.finish_switch), daemon=True).start()),
                 visible=lambda _: self.switching),
            item("Warnings", pystray.Menu(warning_items), visible=lambda _: bool(warnings())),
            item("Open RoundLocker Cloud" if self.cloud else "Open the stats page", safe(self.open_stats),
                 default=True, enabled=lambda _: bool(self.stats_url)),
            item("Show last round's card", safe(self.show_last_card), visible=lambda _: self.last_card()),
            sep,
            item("Restart the booth", safe(self.restart_booth)),
            item(lambda _: "Turn the AI booth off" if self._commentary_on() else "Turn the AI booth on",
                 safe(self.toggle_commentary), visible=lambda _: self.cloud is None),
            item(lambda _: self.commentary_says() or "", None, enabled=False,
                 visible=lambda _: self.commentary_says() is not None),
            item("Get commentary...", safe(self.get_commentary),
                 visible=lambda _: self.commentary_says() == COMMENTARY_SAYS["not_in_plan"]),
            item("Turn it on on the website...", safe(self.open_booth_settings),
                 visible=lambda _: self.commentary_says() == COMMENTARY_SAYS["off_web"]),
            item("Mute commentary for now", safe(self.mute),
                 visible=lambda _: self.commentary_says() == COMMENTARY_SAYS["on"]),
            item("Unmute commentary", safe(self.unmute), visible=lambda _: self.muted()),
            item("Test the booth...", safe(self.test_booth)),
            item("Set up the AI booth...", safe(self.setup_booth), visible=lambda _: self.cloud is None),
            sep,
            item(lambda _: "Stop the live stream" if self.live_now() else "Start the live stream",
                 safe(self.toggle_live), visible=lambda _: self.cfg.live.enabled and self.cloud is None),
            item("Set up the live stream...", safe(self.setup_live),
                 visible=lambda _: not self.cfg.live.enabled and self.cloud is None),   # (none paired)
            item("Check the screen read...", safe(self.screen_check)),
            item("Back up now", safe(self.back_up), visible=lambda _: self.cloud is None),
            item("Create a problem report", safe(self.problem_report)),
            sep,
            item("Settings...", safe(self.settings)),
            item("Switch to RoundLocker Cloud...", safe(self.sign_in),
                 visible=lambda _: self.cloud is None and cloud_switchable() and not self.switching),
            item("Sign out of RoundLocker Cloud...", safe(self.sign_out),
                 visible=lambda _: self.cloud is not None and not self.switching),
            item("More", pystray.Menu(
                item("Set up the live stream again (OBS)...", safe(self.setup_live),
                     visible=lambda _: self.cfg.live.enabled and self.cloud is None),
                item("Open the RoundLocker folder", safe(self.open_folder), visible=lambda _: self.cloud is None),
                item("Open the recordings folder", safe(self.open_recordings),
                     visible=lambda _: self.cfg.live.enabled and bool(self.cfg.live.local_keep_days)),
                item("Open logs", safe(self.open_logs)),
                item("Edit config.yaml", safe(self.edit_config), visible=lambda _: self.cloud is None),
                item("Edit .env (API keys)", safe(self.edit_keys), visible=lambda _: self.cloud is None),
                item("Command prompt (roundlocker commands)", safe(self.command_prompt),
                     visible=lambda _: self.cloud is None),
            )),
            sep,
            item(lambda _: self.update_label(),
                 safe(lambda: self.apply_update() if self.update else self.check_updates())),
            item("Options", pystray.Menu(
                item("Check for updates automatically", safe(self.toggle_update_checks),
                     checked=lambda _: checks_for_updates()),
                item("Install updates automatically (as RoundLocker starts, or when nobody's playing)",
                     safe(self.toggle_update_installs), checked=lambda _: installs_updates()),
                item("Start with Windows", safe(self.toggle_start_with_windows),
                     checked=lambda _: starts_with_windows()),
                item("Notify when the booth is ready", safe(self.toggle_ready_notice),
                     checked=lambda _: notifies_when_ready()),
            )),
            item("What's new", safe(self.whats_new)),
            item(f"About RoundLocker {self.version}", safe(self.about)),
            item("Quit...", self.quit_asked),
        )

    def _refresh(self) -> None:
        if self.icon is not None:
            try:
                self.icon.icon = icon_image(self._light())
                self.icon.title = f"{APP}: {self.status()}"[:127]
                self.icon.update_menu()
            except Exception:
                log.debug("Tray refresh failed", exc_info=True)

    def _light(self) -> str:
        if self.booth.state in ("crashed", "stopped", "other"):
            return "red"
        if self.booth.state == "starting":
            return "grey"
        issues = self.issues()
        if any(level == "fail" for level, _ in self.cloud_issues()):
            return "red"
        return "orange" if issues else "green"

    def issues(self) -> list[tuple[str, str]]:
        """The booth's open issues and, paired with RoundLocker Cloud, how its uploads stand; failures first."""
        return sorted(health_issues(self.cfg.log_dir) + self.cloud_issues(), key=lambda i: i[0] != "fail")

    def cloud_issues(self) -> list[tuple[str, str]]:
        """Paired: the pairing's own problem (as the tray started) and the booth's upload health."""
        prof = getattr(self, "cloud", None)
        if prof is None:
            return []
        from .cloud_booth import HEALTH

        mine = [("fail", f"RoundLocker Cloud: {prof.problem}")] if prof.problem else []
        return mine + [i for i in health_issues(self.cfg.log_dir, HEALTH) if i not in mine]

    # -- running
    def start_stats(self) -> None:
        from . import local_video
        from .stats_web import make_server
        from .store import Store

        if self.cloud is not None:   # no stats page here: RoundLocker Cloud's (open_stats)
            self.stats_url = web_home_url(self.cloud)
            return
        db = Path(self.cfg.db_path)
        if not db.exists():
            Store(str(db), new_session=False).db.close()   # an empty season, so the page opens before round one
        names = {key: persona.name for key, persona in self.cfg.personas.items()}
        site = Path(self.cfg.log_dir) / "stats-web-site"
        def videos():   # self.cfg as Settings last saved it
            return local_video.folder(self.cfg.live, self.home), self.cfg.live.local_keep_days
        def brand():
            return {**self.cfg.publish.brand, "league_file": self.cfg.league_file}
        publisher = self.publisher
        def video_deleted(rec):   # the bucket's copy, if streams are kept there, goes too
            if self.cfg.publish.bucket and self.cfg.live.keep_days:
                from .live_stream import request_delete

                request_delete(self.cfg.log_dir, rec["session"], rec["since"], rec["ended"])
        def bucket_videos():   # the bucket's kept streams, as the booth's mirror last saved them
            if not (self.cfg.publish.bucket and self.cfg.live.keep_days):
                return []
            try:
                recs = json.loads((Path(self.cfg.log_dir) / "live-recordings.json").read_text(encoding="utf-8"))
                recs = recs.get("recordings") if isinstance(recs, dict) else None
            except (OSError, ValueError):
                return []
            return [r for r in recs if isinstance(r, dict)] if isinstance(recs, list) else []
        hooks = {"on_change": publisher.changed, "publish_status": publisher.status, "video_deleted": video_deleted,
                 "bucket_videos": bucket_videos, "build_in_background": True}   # (the booth starts meanwhile)
        try:
            server = make_server(db, STATS_PORT, names, site, brand, videos, **hooks)
        except OSError:
            server = make_server(db, 0, names, site, brand, videos, **hooks)   # the usual port is taken
        self.stats_url = f"http://127.0.0.1:{server.server_address[1]}/"
        (Path(self.cfg.log_dir) / "stats-url.txt").write_text(self.stats_url, encoding="utf-8")
        threading.Thread(target=server.serve_forever, name="stats", daemon=True).start()
        log.info("Stats page at %s", self.stats_url)

    def _watch(self) -> None:
        next_update = time.monotonic() + 60
        next_idle = time.monotonic() + GSPRO_CHECK_S
        last = None
        while not self._stop.wait(1 if self.booth.state == "starting" else 3):
            was = self.booth.state
            if self.booth.poll() and notifies_when_ready():
                self.notify(self._ready_notice())
            if was == "starting" and self.booth.state == "running":
                threading.Thread(target=self._safe(self.ask_for_keys), daemon=True).start()
            if news := self.booth.news():
                self.notify(news[:250])
            now = (self.booth.state, self._light(), self.status(), self.commentary_says(), self.last_card())
            if now != last:
                last = now
                self._refresh()
            if time.monotonic() >= next_idle:
                next_idle = time.monotonic() + GSPRO_CHECK_S
                try:
                    if self.install_when_idle():
                        return
                except Exception:
                    log.exception("Installing the update while idle failed")
            if time.monotonic() >= next_update:
                next_update = time.monotonic() + UPDATE_EVERY_S
                if checks_for_updates():
                    threading.Thread(target=self._check_updates, daemon=True).start()

    def run(self) -> None:
        import pystray

        from .tray_ui import Ui

        self.ui = self.ui or Ui(fallback=self.notify)   # (the first start's, which asked how it's used)
        try:
            if self.install_at_start():
                return
        except Exception:
            log.exception("Installing the downloaded update as RoundLocker starts failed")
        self.start_stats()
        if other_booths():
            self.booth.state = "other"
            log.warning("Another booth is already running; not starting one (Restart the booth replaces it)")
        else:
            self.booth.start()
        self.icon = pystray.Icon(APP, icon_image(self._light()), f"{APP}: {self.status()}", self.menu())

        def setup(icon):
            icon.visible = True
            threading.Thread(target=self._watch, name="watch", daemon=True).start()
            if self.first_run:
                self.info("RoundLocker is running and recording your shots. Its icon is in the taskbar's "
                          "notification area (under ^ if it's hidden): right-click it for the stats page and "
                          "Settings. Then, with GSPro on a hole, choose Check the screen read.")
            self._after_update()

        self.icon.run(setup)


def _exit_now(why: str) -> None:
    log.warning("%s", why)
    logging.shutdown()
    os._exit(0)


def _exit_after(seconds: float) -> None:
    time.sleep(seconds)
    _exit_now(f"Quit: the tray was still up {seconds:g} s later; exiting")


BRAND = Path(__file__).resolve().parent / "brand"   # made by docs/brand/make.py


def logo(size: int = 64):
    """The app's logo as the tray shows it: the small RoundLocker monogram (no flag: the tray's icon is
    16 to 32 px on screen) on its dark square."""
    from PIL import Image

    img = Image.open(BRAND / "tray-64.png").convert("RGBA")
    return img if img.size == (size, size) else img.resize((size, size), Image.LANCZOS)


def icon_image(light: str = "green", size: int = 64):
    """The tray icon: the logo with a status light (green, orange, red, or grey while starting) in the corner."""
    from PIL import ImageDraw

    img = logo(size)
    s = size
    color = {"green": (40, 200, 90), "orange": (245, 160, 20), "red": (220, 40, 40),
             "grey": (150, 150, 150)}.get(light, (40, 200, 90))
    ImageDraw.Draw(img).ellipse((s * .60, s * .60, s - 1, s - 1), fill=color + (255,),
                                outline=(255, 255, 255, 255), width=max(1, s // 20))
    return img


def write_icon(path: str | Path) -> None:
    """The app's .ico (shortcuts, the installer, Settings), each size drawn for itself."""
    shutil.copyfile(BRAND / "roundlocker.ico", path)


def single_instance() -> bool:
    """True if no other tray is running for this Windows user: one of this name, or one from before the
    rename (its lock's old name, which this one holds too). Asked again, the first answer."""
    if os.name != "nt":
        return True
    if hasattr(single_instance, "alone"):
        return single_instance.alone
    import ctypes

    kernel32 = ctypes.windll.kernel32
    single_instance.handles, alone = [], True
    for name in (f"Local\\{APP}Tray", f"Local\\{OLD_APP}Tray"):
        single_instance.handles.append(kernel32.CreateMutexW(None, False, name))
        if kernel32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS: another's; this one holds none
            alone = False
            for handle in single_instance.handles:
                if handle:
                    kernel32.CloseHandle(handle)
            single_instance.handles = []
            break
    single_instance.alone = alone
    return alone


def fatal(message: str) -> None:
    """Tell whoever started the tray why it won't (no console: a message box on Windows)."""
    log.error("%s", message)
    if os.name == "nt":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, APP, 0x10 | 0x40000)   # MB_ICONERROR | MB_TOPMOST
    else:
        print(message, file=sys.stderr)


def self_test(home: Path, cfg) -> None:
    """For the release build: everything the tray needs loads, the stats page serves, and the booth
    starts from this Python. Prints OK or raises."""
    import urllib.request

    import pystray  # noqa: F401
    from . import engine, overlay  # noqa: F401
    from .screen import Screen  # noqa: F401

    tray = Tray(home, cfg)
    tray.start_stats()
    with urllib.request.urlopen(tray.stats_url, timeout=30) as r:
        assert r.status == 200, r.status
    tray.menu()
    out = subprocess.run([python_exe(), "-m", "commentator", "check", "--help"], cwd=home,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    print(f"OK: RoundLocker {tray.version}, home {home}, stats at {tray.stats_url}")
