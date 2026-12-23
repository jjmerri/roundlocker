import asyncio
import contextlib
import dataclasses
import json
import os
import sys
import time
import types
import zipfile
from contextlib import ExitStack
from pathlib import Path

import pytest

from commentator import __main__ as cli
from commentator import cloud, cloud_booth, cloud_rounds
from commentator.store import Store
from tests.test_cloud import API, FakeAPI, base_cfg, mock_http, paired, paired_cfg
from tests.test_round_record import _hit


@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    mock_http(monkeypatch, fake)
    return fake


@pytest.fixture(autouse=True)
def _no_restart_watchdog(monkeypatch):
    """A tray restarting itself (finish_switch) never ends the test run's own process."""
    from commentator import tray

    monkeypatch.setattr(tray, "_exit_after", lambda seconds: None)


@pytest.fixture(autouse=True)
def _own_environment():
    """Paired startup changes os.environ itself (cloud.clean_env, the profile's .env), and the working
    directory (the profile's home): put them back."""
    before, cwd = dict(os.environ), os.getcwd()
    yield
    os.chdir(cwd)
    for k in set(os.environ) - set(before):
        del os.environ[k]
    os.environ.update(before)


def _round(s, start):
    u = s.begin_round(f"r{start}", course="Pebble", players={"Ann": None})
    _hit(s, "Ann", start)
    s.end_round(u, complete=True)
    s.db.commit()
    return u


def _health(cfg):
    from commentator.tray import health_issues

    return health_issues(cfg.log_dir, cloud_booth.HEALTH)


# ---- the upload loop ---------------------------------------------------------------------------

def test_unpaired_or_replaying_nothing_goes_up(tmp_path, api):
    assert cloud_booth.start(base_cfg(tmp_path / "a")) is None
    cfg = paired_cfg(tmp_path / "b", api)
    cfg.source.type = "replay"
    assert cloud_booth.start(cfg) is None


# ---- the profile's logs age out -----------------------------------------------------------------

NOW = time.mktime((2026, 11, 28, 12, 0, 0, 0, 0, -1))


def _day(ago):
    return time.strftime("%Y-%m-%d", time.localtime(NOW - ago * 86400))


def _logs(folder):
    """A profile's logs: day files, appended files with rows of every age, the tray's crash file and
    files of others' (the prompt and perf logs, the season file, the backups)."""
    folder.mkdir(parents=True, exist_ok=True)
    for ago in (0, 29, 31, 400):
        for name in ("booth-{}.log", "tray-{}.log", "transcript-{}.txt", "prompts-{}.jsonl", "perf-{}.jsonl"):
            (folder / name.format(_day(ago))).write_text("x\n")
    stamp = lambda ago, fmt: time.strftime(fmt, time.localtime(NOW - ago * 86400))   # noqa: E731
    (folder / "closer-prompts.jsonl").write_text("".join(
        json.dumps({"ts": stamp(ago, "%Y-%m-%dT%H:%M:%S"), "text": f"closer {ago}"}) + "\n" for ago in (40, 31, 29, 0))
        + "not json\n[1, 2]\nnull\n", encoding="utf-8")
    (folder / "health-history.jsonl").write_text("".join(
        json.dumps({"round": ago, "ended": stamp(ago, "%Y-%m-%d %H:%M:%S")}) + "\n" for ago in (31, 1)), encoding="utf-8")
    (folder / "usage.jsonl").write_text("".join(
        json.dumps({"ts": NOW - ago * 86400, "kind": "tts", "provider": "google", "chars": 10}) + "\n"
        for ago in (90, 31, 0)) + json.dumps({"kind": "line"}) + "\n", encoding="utf-8")
    for name in ("booth-errors.log", "season.db"):
        (folder / name).write_text("x")
    old = NOW - 31 * 86400
    os.utime(folder / "booth-errors.log", (old, old))
    os.utime(folder / "season.db", (old, old))


def _rows(path, key):
    return [json.loads(line).get(key) if line.startswith("{") else line for line in path.read_text().splitlines()]


def test_a_paired_booths_start_deletes_its_profiles_logs_from_over_30_days_ago(tmp_path, api, monkeypatch):
    cfg = paired_cfg(tmp_path, api)
    monkeypatch.setattr(cloud, "startup", cloud.locate())
    logs = Path(cfg.log_dir)
    _logs(logs)
    monkeypatch.setattr(time, "time", lambda: NOW)
    cloud_booth.tidy(cfg)
    days = {p.name for p in logs.glob("*-20*")}
    for name in ("booth-{}.log", "tray-{}.log", "transcript-{}.txt"):
        assert {name.format(_day(a)) for a in (0, 29)} <= days and not {name.format(_day(a)) for a in (31, 400)} & days
    for name in ("prompts-{}.jsonl", "perf-{}.jsonl"):   # (theirs, at a week, as they open)
        assert {name.format(_day(a)) for a in (0, 29, 31, 400)} <= days
    assert (logs / "closer-prompts.jsonl").read_text().splitlines()[2:] == ["not json", "[1, 2]", "null"]
    assert _rows(logs / "closer-prompts.jsonl", "text")[:2] == ["closer 29", "closer 0"]
    assert _rows(logs / "health-history.jsonl", "round") == [1]
    assert _rows(logs / "usage.jsonl", "ts") == [NOW, None]   # (a row that can't say when: kept)
    assert (logs / "booth-errors.log").read_text() == "x"   # (the tray's: tray.stale_errors)
    assert (logs / "season.db").read_text() == "x"


def test_a_tray_running_for_weeks_keeps_the_log_it_writes_and_the_booth_its_own(tmp_path, api, monkeypatch):
    cfg = paired_cfg(tmp_path, api)
    monkeypatch.setattr(cloud, "startup", cloud.locate())
    logs = Path(cfg.log_dir)
    for name in ("tray-{}.log".format(_day(50)), "tray-{}.log".format(_day(40)), "booth-{}.log".format(_day(0))):
        (logs / name).write_text("x")
    cloud_booth.age_logs(logs, NOW)
    assert sorted(p.name for p in logs.glob("*-20*")) == ["booth-{}.log".format(_day(0)), "tray-{}.log".format(_day(40))]


def test_google_s_month_still_running_on_the_1st_before_8_am_utc_keeps_its_rows(tmp_path, api, monkeypatch):
    from datetime import datetime, timezone

    from commentator.tts.tiered import billing_month

    cfg = paired_cfg(tmp_path, api)
    now = datetime(2027, 1, 1, 3, 0, tzinfo=timezone.utc).timestamp()   # (after a 31-day month)
    rows = [datetime(*d, tzinfo=timezone.utc).timestamp() for d in ((2026, 11, 29, 12), (2026, 12, 1, 9),
                                                                    (2026, 12, 15, 12))]
    assert billing_month("google", now) == billing_month("google", rows[1]) == "2026-12"
    assert now - rows[1] > cloud_booth.LOG_DAYS * 86400
    usage = Path(cfg.log_dir) / "usage.jsonl"
    usage.write_text("".join(json.dumps({"ts": t, "kind": "tts", "provider": "google", "chars": 1}) + "\n"
                             for t in rows), encoding="utf-8")
    cloud_booth.age_logs(Path(cfg.log_dir), now)
    assert [r["ts"] for r in map(json.loads, usage.read_text().splitlines())] == rows[1:]


def test_a_usage_row_of_this_billing_month_stays_past_30_days(tmp_path, api, monkeypatch):
    from datetime import datetime, timezone

    from commentator.tts.tiered import billing_month

    cfg = paired_cfg(tmp_path, api)
    monkeypatch.setattr(cloud, "startup", cloud.locate())
    end = datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc).timestamp()   # (a 31-day month's last day)
    first = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()   # (Google's month began at 8 am UTC)
    before = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc).timestamp()   # (still November's for Google)
    usage = Path(cfg.log_dir) / "usage.jsonl"
    usage.write_text("".join(json.dumps({"ts": t, "kind": "tts", "provider": "google", "chars": 1}) + "\n"
                             for t in (before - 86400 * 2, before, first)), encoding="utf-8")
    assert billing_month("google", before) == "2026-11" and billing_month("google", first) == "2026-12"
    cloud_booth.age_logs(Path(cfg.log_dir), end)
    assert [r["ts"] for r in map(json.loads, usage.read_text().splitlines())] == [before, first]


@pytest.mark.parametrize("how", ["self-hosted", "replay"])
def test_a_self_hosted_or_replaying_booth_deletes_no_logs(tmp_path, api, monkeypatch, how):
    if how == "self-hosted":
        cfg = base_cfg(tmp_path)
    else:
        cfg = paired_cfg(tmp_path, api)
        monkeypatch.setattr(cloud, "startup", cloud.locate())
        cfg.source.type = "replay"
    logs = Path(cfg.log_dir)
    _logs(logs)
    before = {p.name: p.read_bytes() for p in logs.iterdir()}
    monkeypatch.setattr(time, "time", lambda: NOW)
    cloud_booth.tidy(cfg)
    assert {p.name: p.read_bytes() for p in logs.iterdir()} == before


def test_the_booth_tidies_its_logs_before_anything_opens_them(tmp_path, monkeypatch):
    seen = []

    class Built(Exception):
        pass

    def build(cfg):
        raise Built
    monkeypatch.setattr(cloud_booth, "tidy", lambda cfg: seen.append("tidy"))
    monkeypatch.setattr(cli, "_build_engine", lambda cfg: seen.append("engine") or build(cfg))
    with pytest.raises(Built):
        asyncio.run(cli._run_booth(base_cfg(tmp_path)))
    assert seen == ["tidy", "engine"]


def test_logs_that_cant_be_tidied_never_stop_the_booth(tmp_path, api, monkeypatch, caplog):
    cfg = paired_cfg(tmp_path, api)
    monkeypatch.setattr(cloud, "startup", cloud.locate())
    monkeypatch.setattr(cloud_booth, "age_logs", lambda *a: (_ for _ in ()).throw(OSError("disk gone")))
    cloud_booth.tidy(cfg)
    assert any("old logs not tidied" in r.getMessage() for r in caplog.records)


def test_a_profile_the_cloud_no_longer_accepts_captures_sends_nothing_and_tells_the_tray(tmp_path, api):
    from commentator.config import load_config

    prof = paired(api)
    store = cloud.store()
    store.write(store.read() | {"refused": 1.0})
    got = cloud.locate()
    cfg = cloud.booth_config(load_config(got.config), got)
    assert cfg.db_path == str(prof.db)   # (capture goes on in the profile)
    assert cloud_booth.start(cfg, got) is None
    [(level, msg)] = _health(cfg)
    assert level == "fail" and "nothing is sent" in msg


async def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end
        await asyncio.sleep(0.01)


def test_the_running_booth_sends_settled_rounds_and_stops_for_good_when_the_pairing_changes(tmp_path, api, monkeypatch):
    monkeypatch.setattr(cloud_booth, "DRAIN_S", 0.01)
    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    u = _round(s, 1)

    async def go():
        task = cloud_booth.start(cfg, cloud.locate())
        await _until(lambda: u in api.rounds)
        store = cloud.store()
        store.write(store.read() | {"sim_name": "Bay 2"})   # another bay now: takes effect at restart
        _round(s, 100)
        await asyncio.wait_for(task, 5)

    asyncio.run(go())
    assert set(api.rounds) == {u}   # the second round never went
    [(level, msg)] = _health(cfg)
    assert level == "fail" and "uploads stopped" in msg


def test_a_season_file_that_isnt_the_pairings_stops_the_loop(tmp_path, api, monkeypatch):
    monkeypatch.setattr(cloud_booth, "DRAIN_S", 0.01)
    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    _round(s, 1)
    prof = cloud.locate()
    s.db.execute("DELETE FROM cloud_pairing")
    s.db.commit()
    up = cloud_booth.Uploads(cfg, prof)
    asyncio.run(asyncio.wait_for(up.run(), 5))
    assert up.stopped and api.puts == [] and _health(cfg)[0][0] == "fail"


def _loop(cfg, rounds, up=None):
    """Run the upload loop (`up`, else a new one) for `rounds` drains."""
    up = up or cloud_booth.Uploads(cfg, cloud.locate())
    n = 0

    async def sleep(s):
        nonlocal n
        n += 1
        if n >= rounds:
            raise asyncio.CancelledError

    async def go():
        with pytest.raises(asyncio.CancelledError):
            await up.run()
    real = asyncio.sleep
    asyncio.sleep = sleep
    try:
        asyncio.run(go())
    finally:
        asyncio.sleep = real


def test_an_api_that_needs_a_newer_shotcast_shows_in_the_tray_till_it_takes_rounds_again(tmp_path, api, monkeypatch):
    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    cfg = paired_cfg(tmp_path, api)
    u = _round(Store(cfg.db_path), 1)
    api.minimum = "9.0.0"
    _loop(cfg, 1)
    [(level, msg)] = _health(cfg)
    assert level == "fail" and "9.0.0" in msg and "update RoundLocker" in msg
    api.minimum = None
    _loop(cfg, 1)
    assert _health(cfg) == [] and u in api.rounds


def _clock(monkeypatch):
    """The uploader's clock (elapsed seconds: cloud_rounds.Pace), moved by hand."""
    now = [1000.0]
    monkeypatch.setattr(cloud_rounds, "_monotonic", lambda: now[0])
    return now


def test_rounds_that_arent_going_up_turn_the_tray_red_whatever_the_cause_and_clear_once_they_go(tmp_path, api,
                                                                                               monkeypatch):
    import httpx

    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    cfg = paired_cfg(tmp_path, api)
    now = _clock(monkeypatch)
    up = cloud_booth.Uploads(cfg, cloud.locate())
    u = _round(Store(cfg.db_path), 1)
    now[0] += 1   # (the round is over)
    api.answers = [httpx.Response(502), httpx.Response(404, json={"detail": "Not Found"})]
    _loop(cfg, 1, up)
    assert _health(cfg) == []   # (behind, but not for long yet)
    now[0] += cloud_booth.BEHIND_S - 5
    _loop(cfg, 1, up)
    assert _health(cfg) == [] and len(api.puts) == 2
    now[0] += 10
    _loop(cfg, 1, up)   # (waiting for its retry: nothing tried, and now it shows)
    [(level, msg)] = _health(cfg)
    assert level == "fail" and "haven't gone up for 15 minutes" in msg and len(api.puts) == 2
    now[0] += cloud_rounds.RETRY_MAX_S + 1
    _loop(cfg, 1, up)
    assert _health(cfg) == [] and u in api.rounds
    now[0] += cloud_booth.BEHIND_S + 1   # (all on RoundLocker Cloud since: a new round starts the clock again)
    _loop(cfg, 1, up)
    assert _health(cfg) == []


@pytest.mark.parametrize("failure", [TimeoutError("another upload holds the lock"), OSError("the season file is busy"),
                                     cloud.CloudError("RoundLocker Cloud refused to refresh this PC's pass")])
def test_drains_that_cant_even_run_turn_the_tray_red_once_rounds_wait_too_long(tmp_path, api, monkeypatch, failure):
    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    cfg = paired_cfg(tmp_path, api)
    now = _clock(monkeypatch)
    up = cloud_booth.Uploads(cfg, cloud.locate())
    _round(Store(cfg.db_path), 1)
    now[0] += 1
    real = cloud_rounds.drain

    def broken(*a, **kw):
        raise failure
    monkeypatch.setattr(cloud_rounds, "drain", broken)
    _loop(cfg, 2, up)
    assert _health(cfg) == []
    now[0] += cloud_booth.BEHIND_S + 1
    _loop(cfg, 1, up)
    [(level, msg)] = _health(cfg)
    assert level == "fail" and "haven't gone up" in msg
    monkeypatch.setattr(cloud_rounds, "drain", real)
    _loop(cfg, 1, up)
    assert _health(cfg) == []


def test_a_season_file_that_cant_be_read_counts_as_behind(tmp_path, api, monkeypatch):
    cfg = paired_cfg(tmp_path, api)
    now = _clock(monkeypatch)
    up = cloud_booth.Uploads(cfg, cloud.locate())

    def broken(*a, **kw):
        raise OSError("disk")
    monkeypatch.setattr(cloud_rounds, "behind", broken)
    assert up._behind() == []
    now[0] += cloud_booth.BEHIND_S + 1
    [(level, msg)] = up._behind()
    assert level == "fail" and "some round(s)" in msg


# ---- the command line --------------------------------------------------------------------------

def _self_hosted_home(tmp_path, monkeypatch):
    """A self-hosted RoundLocker folder (config.yaml, .env), as the working directory."""
    home = tmp_path / "self-hosted"
    home.mkdir()
    monkeypatch.chdir(home)
    (home / "config.yaml").write_text("log_dir: logs\ndb_path: logs/season.db\n", encoding="utf-8")
    (home / ".env").write_text("AWS_ACCESS_KEY_ID=SELF-HOSTED\n", encoding="utf-8")
    return home


def _run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["shotcast", *argv])
    return cli.main()


@pytest.mark.parametrize("argv", [["stats"], ["stats-web"], ["publish"], ["restore", "x.db.gz"],
                                  ["backfill-log", "out.txt"], ["snap-minimap", "--course", "Pebble", "--hole", "1"],
                                  ["import-league", "a.xlsx"], ["squabbit"], ["fetch-report", "ABCD-EFGH"],
                                  ["notify-test"]])
def test_paired_the_self_hosted_commands_refuse_to_run(tmp_path, api, monkeypatch, argv):
    _self_hosted_home(tmp_path, monkeypatch)
    paired(api)
    ran = []
    for name in dir(cli):
        if name.startswith("cmd_") and name != "cmd_tray":
            monkeypatch.setattr(cli, name, lambda *a, n=name: ran.append(n))
    with pytest.raises(SystemExit, match="paired with RoundLocker Cloud"):
        _run(monkeypatch, *argv)
    assert ran == []
    assert set(cli.SELF_HOSTED) == {"stats", "stats-web", "publish", "restore", "backfill-log", "snap-minimap",
                                    "import-league", "squabbit", "fetch-report", "notify-test"}


def test_paired_another_config_is_refused(tmp_path, api, monkeypatch, capsys):
    home = _self_hosted_home(tmp_path, monkeypatch)
    paired(api)
    monkeypatch.setattr(cli, "cmd_backup", lambda cfg, args: pytest.fail("ran"))
    with pytest.raises(SystemExit):
        _run(monkeypatch, "-c", str(home / "config.yaml"), "backup")
    assert "not -c" in capsys.readouterr().err


def test_paired_every_command_runs_in_the_profile_and_never_opens_the_self_hosted_files(tmp_path, api, monkeypatch):
    import os

    from commentator import config, dotenv

    home = _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    prof.env.write_text("OPENAI_API_KEY=profile-key\n", encoding="utf-8")
    opened = []
    real_cfg, real_env, real_profile = config.load_config, dotenv.load_env, cloud.load_profile_env
    monkeypatch.setattr(cli, "load_config", lambda p: opened.append(Path(p).resolve()) or real_cfg(p))
    monkeypatch.setattr(dotenv, "load_env", lambda p: opened.append(Path(p).resolve()) or real_env(p))
    monkeypatch.setattr(cloud, "load_profile_env", lambda p: opened.append(Path(p).resolve()) or real_profile(p))
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    got = []
    (home / "shots.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: got.append((cfg, args, Path.cwd())))
    _run(monkeypatch, "run", "--replay", "shots.jsonl")
    cfg, args, cwd = got[-1]
    assert cwd.resolve() == prof.home.resolve() and Path(args.config).resolve() == prof.config.resolve()
    assert Path(args.replay).resolve() == (home / "shots.jsonl").resolve()
    assert Path(cfg.db_path) == prof.db and not cfg.backup.s3
    assert all(not p.is_relative_to(home.resolve()) for p in opened), opened
    assert [p for p in opened if p.name == ".env"] == [prof.env.resolve()]   # (nor the one beside the code)
    assert "OPENAI_API_KEY" not in os.environ and "AWS_ACCESS_KEY_ID" not in os.environ


def test_unpaired_every_command_runs_as_before(tmp_path, monkeypatch):
    _self_hosted_home(tmp_path, monkeypatch)
    got = []
    monkeypatch.setattr(cli, "cmd_restore", lambda cfg, args: got.append(cfg.db_path))
    _run(monkeypatch, "restore", "x.db.gz")
    assert got == ["logs/season.db"]


def test_paired_the_booth_logs_in_the_profile(tmp_path, api, monkeypatch):
    _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    seen = []
    monkeypatch.setattr(cli, "_setup_logging", lambda verbose, log_dir, **kw: seen.append(Path(log_dir).resolve()))
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: None)
    _run(monkeypatch, "run")
    assert seen == [prof.logs.resolve()]


def test_paired_a_problem_report_is_the_profiles_and_leaves_out_gspros_history(tmp_path, api, monkeypatch):
    from commentator import report
    from commentator.config import load_config

    home = _self_hosted_home(tmp_path, monkeypatch)
    (home / "logs").mkdir()
    (home / "logs" / "booth-2099-01-01.log").write_text("SELF-HOSTED NIGHT\n", encoding="utf-8")
    prof = paired(api)
    prof.env.write_text("OPENAI_API_KEY=sk-profile-secret\n", encoding="utf-8")
    cfg = cloud.booth_config(load_config(prof.config), prof)
    (prof.logs / "booth-2099-01-02.log").write_text("PAIRED NIGHT sk-profile-secret\n", encoding="utf-8")
    gspro = tmp_path / "GSPro"
    gspro.mkdir()
    (gspro / "output_log.txt").write_text("OLD GSPRO NIGHT\n", encoding="utf-8")
    (gspro / "currentRound.dat").write_text("OLD ROUND\n", encoding="utf-8")
    (gspro / "ConnectDebug.txt").write_text("OLD CONNECTOR\n", encoding="utf-8")
    cfg.source.gspro_log = str(gspro / "output_log.txt")
    cfg.source.connector_log = str(gspro / "ConnectDebug.txt")
    # The copies the engine keeps at round end: GSPro's log, and the round file.
    from commentator import round_file
    from commentator.engine import Engine
    from tests.test_round_file import _entry

    (gspro / "output_log.txt").write_text("KEPT GSPRO NIGHT\n", encoding="utf-8")
    Engine._keep_gspro_log(types.SimpleNamespace(_follower=None, cfg=cfg))
    assert list(prof.logs.glob("gspro-*.log"))
    dat = gspro / "currentRound.dat"
    dat.write_text(json.dumps([_entry(1, (0, 0), (0, 200), sp=150.0, name="KEPTROUNDPLAYER")]), encoding="utf-8")
    kept = round_file.archive(dat, cfg.log_dir, time.time() - 60, "test_links", ["KEPTROUNDPLAYER"], [150.0])
    assert kept and kept.is_file()
    dat.write_text("OLD ROUND\n", encoding="utf-8")
    (gspro / "output_log.txt").write_text("OLD GSPRO NIGHT\n", encoding="utf-8")
    assert report.env_files(prof.config, True) == [prof.env.resolve()]
    path = report.build(cfg, prof.config, paired=True)
    assert path.resolve().is_relative_to(prof.home.resolve())
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        text = "".join(z.read(n).decode(errors="replace") for n in names)
    assert "PAIRED NIGHT" in text and "SELF-HOSTED NIGHT" not in text and "sk-profile-secret" not in text
    for old in ("OLD GSPRO NIGHT", "OLD ROUND", "OLD CONNECTOR", "KEPT GSPRO NIGHT", "KEPTROUNDPLAYER"):
        assert old not in text
    assert "left out (paired with RoundLocker Cloud)" in text


# ---- the tray ------------------------------------------------------------------------------------

def _tray(api, monkeypatch, default="lg1", prof=None):
    from commentator import tray
    from commentator.config import load_config

    api.default = default
    prof = prof or paired(api)
    opened = []
    monkeypatch.setattr(tray.webbrowser, "open", opened.append)
    monkeypatch.setattr(tray, "AutoPublisher", lambda *a, **kw: None)
    return tray.Tray(prof.home, load_config(prof.config), paired=prof), opened


def test_the_paired_tray_has_no_stats_server_and_its_stats_opens_the_clouds_page(api, monkeypatch):
    from commentator import tray

    t, opened = _tray(api, monkeypatch)
    assert t.cloud is not None and t._publish_command() is None
    t.start_stats()
    t.open_stats()
    assert opened == [f"{API}/leagues/lg1/"] and not (t.home / "logs" / "stats-url.txt").exists()
    del tray


def test_the_paired_tray_with_no_cloud_stats_page_opens_the_accounts_home(api, monkeypatch):
    t, opened = _tray(api, monkeypatch, default=None)
    t.start_stats()
    t.open_stats()
    assert t.stats_url == f"{API}/me/" and opened == [f"{API}/me/"]


def test_the_paired_tray_offers_no_live_stream_and_keeps_its_mode_till_restarted(api, monkeypatch):
    import types

    t, _ = _tray(api, monkeypatch)
    items = []

    def item(text, action=None, *a, visible=True, **kw):
        items.append((text, visible))
        return action

    class Menu:
        SEPARATOR = None

        def __init__(self, *a):
            pass

    monkeypatch.setitem(sys.modules, "pystray", types.SimpleNamespace(MenuItem=item, Menu=Menu))
    t.menu()
    shown = {text: visible(None) if callable(visible) else visible for text, visible in items if isinstance(text, str)}
    assert shown["Set up the live stream..."] is False and shown["Open logs"] is True
    assert "Open RoundLocker Cloud" in shown and "Open the stats page" not in shown
    for hidden in ("Back up now", "Open the RoundLocker folder", "Edit config.yaml", "Edit .env (API keys)",
                   "Command prompt (roundlocker commands)"):
        assert shown[hidden] is False
    ran = []
    monkeypatch.setattr("commentator.live_stream.Obs", lambda *a, **kw: ran.append("obs"))
    monkeypatch.setattr("commentator.local_video.folder", lambda *a, **kw: ran.append("recordings"))
    monkeypatch.setattr(t, "_setup_live", lambda: ran.append("setup"))
    t.toggle_live()
    t.setup_live()
    t.open_recordings()
    assert ran == []
    cloud.marker().unlink()   # unpaired while the tray runs: it keeps its mode till restarted
    t._refresh = lambda *a: None
    t.settings_saved()
    assert t.cfg.db_path == str(t.cloud.db) and t.republish_for([("publish", "bucket")]) is False


def test_the_paired_tray_shows_how_uploads_stand(api, monkeypatch):
    t, _ = _tray(api, monkeypatch)
    t.booth.state = "running"
    assert t.issues() == [] and t._light() == "green"
    cloud_booth.set_health(t.cfg.log_dir, [("warn", "RoundLocker Cloud: rounds aren't going up")])
    assert t._light() == "orange" and "1 warning" in t.status()
    cloud_booth.set_health(t.cfg.log_dir, [("fail", "RoundLocker Cloud needs RoundLocker 9.0 or later: update RoundLocker")])
    assert t._light() == "red" and t.issues()[0][1].endswith("update RoundLocker")
    cloud_booth.set_health(t.cfg.log_dir, [])
    assert t._light() == "green"


def test_the_tray_of_a_profile_that_needs_pairing_again_is_red_and_says_so(api, monkeypatch):
    prof = paired(api)
    store = cloud.store()
    store.write(store.read() | {"refused": 1.0})
    t, _ = _tray(api, monkeypatch, prof=cloud.locate())
    t.booth.state = "running"
    assert t._light() == "red" and t.issues() == [("fail", f"RoundLocker Cloud: {cloud.REPAIR}")]
    assert prof.home == t.home


def test_the_unpaired_tray_has_no_cloud_issues(tmp_path, monkeypatch):
    from commentator import tray

    monkeypatch.setattr(tray, "AutoPublisher", lambda *a, **kw: None)
    cfg = base_cfg(tmp_path)
    Path(cfg.log_dir).mkdir()
    (Path(cfg.log_dir) / cloud_booth.HEALTH).write_text(json.dumps({"issues": [{"level": "fail", "message": "x"}]}))
    t = tray.Tray(tmp_path, cfg)
    assert t.cloud is None and t.cloud_issues() == [] and t.cfg is cfg


# ---- Settings -------------------------------------------------------------------------------------

def test_paired_settings_offer_and_save_only_what_a_cloud_profile_keeps():
    from commentator import tray_ui

    assert tray_ui.fields_for(False) == (tray_ui.TABS, tray_ui.CONFIG_FIELDS, tray_ui.ENV_FIELDS)
    tabs, config, env = tray_ui.fields_for(True)
    assert {"Sharing", "Video", "Chat"}.isdisjoint(tabs)
    assert all(f[2][0] in cloud.CARRIED for f in config) and env == []
    for config_change, env_change in (({("publish", "bucket"): "b"}, {}), ({}, {"AWS_ACCESS_KEY_ID": "a"}),
                                      ({("live", "enabled"): True}, {}), ({}, {"NTFY_TOPIC": "t"}),
                                      ({("llm", "live", "model"): "x"}, {}), ({}, {"OPENAI_API_KEY": "k"})):
        with pytest.raises(ValueError, match="Set on the RoundLocker Cloud website"):
            tray_ui.check_paired_changes(config_change, env_change)


@pytest.mark.parametrize("key", ["OPENAI_API_KEY", "GOOGLE_TTS_API_KEY", "AWS_ACCESS_KEY_ID", "NTFY_TOPIC", "OBS_WEBSOCKET_PASSWORD"])
def test_paired_the_self_hosted_services_checks_are_refused(key, monkeypatch):
    import httpx

    from commentator import tray_ui

    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: pytest.fail("tried"))
    monkeypatch.setattr(httpx, "request", lambda *a, **kw: pytest.fail("tried"), raising=False)
    assert "self-hosted" in tray_ui.check_key(key, {key: "v"}, base_cfg(Path(".")), paired=True)


# ---- starting up: what a paired RoundLocker refuses, holds and leaves behind -------------------------

def test_a_damaged_pairing_starts_no_booth_and_says_how_to_repair_it(tmp_path, api, monkeypatch):
    from commentator import tray

    _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    prof.db.unlink()   # (an established profile's season file gone)
    ran, told = [], []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: ran.append("run"))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: ran.append("logging"))
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: ran.append("tray"))
    monkeypatch.setattr(tray, "fatal", told.append)
    for argv in (["run"], ["tray"]):
        with pytest.raises(SystemExit, match="unpair --force"):
            _run(monkeypatch, *argv)
    assert ran == [] and len(told) == 1 and "unpair --force" in told[0]
    assert not prof.db.exists()   # (startup never makes one)


def test_paired_startup_drops_the_credentials_it_inherited(tmp_path, api, monkeypatch):
    from commentator import tray

    _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    prof.env.write_text("AZURE_SPEECH_KEY=profile-key\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "inherited")
    monkeypatch.setenv("TYPESAFE_API_KEY", "inherited")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.test")
    seen = []

    def look(*a, **kw):
        seen.append({k: os.environ.get(k) for k in ("OPENAI_API_KEY", "TYPESAFE_API_KEY", "OPENAI_BASE_URL",
                                                     "AZURE_SPEECH_KEY")})
    monkeypatch.setattr(cli, "cmd_run", look)
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "run")
    monkeypatch.setenv("OPENAI_API_KEY", "inherited")
    monkeypatch.setenv("TYPESAFE_API_KEY", "inherited")
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: types.SimpleNamespace(run=look))
    _run(monkeypatch, "tray")
    want = {"OPENAI_API_KEY": None, "TYPESAFE_API_KEY": None, "OPENAI_BASE_URL": None,
            "AZURE_SPEECH_KEY": None}
    assert seen == [want, want]


def test_unpaired_startup_keeps_the_credentials_it_inherited(tmp_path, monkeypatch):
    _self_hosted_home(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "inherited")
    seen = []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: seen.append(os.environ.get("OPENAI_API_KEY")))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "run")
    assert seen == ["inherited"]


def test_a_running_paired_booth_or_tray_cant_be_unpaired_from_under_it(tmp_path, api, monkeypatch):
    from commentator import tray

    _self_hosted_home(tmp_path, monkeypatch)
    paired(api)
    refused = []

    def unpair(*a, **kw):
        with pytest.raises(SystemExit, match="stop RoundLocker first") as e:
            cloud.main(["unpair"])
        refused.append(str(e.value))
    monkeypatch.setattr(cli, "cmd_run", unpair)
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "run")
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: types.SimpleNamespace(run=unpair))
    _run(monkeypatch, "tray")
    assert len(refused) == 2 and cloud.marker().exists()
    cloud.main(["unpair"])   # (stopped: now it can)
    assert not cloud.marker().exists()


def test_the_paired_trays_start_with_windows_keeps_the_self_hosted_launch_folder(tmp_path, api, monkeypatch):
    from commentator import tray

    home = _self_hosted_home(tmp_path, monkeypatch)
    paired(api)
    made, saved = [], []
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr(tray, "starts_with_windows", lambda: False)
    monkeypatch.setattr(tray, "set_starts_with_windows", lambda on, home=None: saved.append((on, Path(home))))
    monkeypatch.setattr(tray, "AutoPublisher", lambda *a, **kw: None)
    real = tray.Tray

    def build(*a, **kw):
        t = real(*a, **kw)
        made.append(t)
        return types.SimpleNamespace(run=lambda: None)
    monkeypatch.setattr(tray, "Tray", build)
    _run(monkeypatch, "tray", "--home", str(home))
    [t] = made
    t._refresh = lambda: None
    t.toggle_start_with_windows()
    assert saved == [(True, home.resolve())]


def test_a_paired_tray_given_its_profile_as_home_signs_out_to_the_default_folder(tmp_path, api, monkeypatch):
    from commentator import tray

    _self_hosted_home(tmp_path, monkeypatch)
    paired(api)
    made = []
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: types.SimpleNamespace(run=lambda: made.append(kw["launch_home"])))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "tray", "--home", str(cloud.locate().home))
    assert made == [tray.default_home()]


def test_paired_the_release_self_test_runs_only_against_a_folder_it_is_given(tmp_path, api, monkeypatch):
    from commentator import tray

    paired(api)
    ran = []
    monkeypatch.setattr(tray, "self_test", lambda home, cfg: ran.append((Path(home), cfg.db_path)))
    with pytest.raises(SystemExit, match="--home"):
        _run(monkeypatch, "tray", "--self-test")
    assert ran == []
    scratch = tmp_path / "scratch"
    _run(monkeypatch, "tray", "--self-test", "--home", str(scratch))
    [(home, db)] = ran
    assert home.resolve() == scratch.resolve() and not Path(db).resolve().is_relative_to(cloud.root().resolve())


# ---- review round 5 ----------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [["run"], ["tray"]])
def test_an_unpair_that_finishes_as_shotcast_starts_starts_nothing(tmp_path, api, monkeypatch, argv):
    from commentator import tray

    _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    ran, told = [], []
    real = cloud.locate

    def locate():
        got = real()
        cloud.store().delete()   # (an unpair finished between this look and the lifecycle lock)
        return got
    monkeypatch.setattr(cloud, "locate", locate)
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: ran.append("run"))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: ran.append("logging"))
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: ran.append("tray"))
    monkeypatch.setattr(tray, "fatal", told.append)
    with pytest.raises(SystemExit, match="unpaired"):
        _run(monkeypatch, *argv)
    assert ran == [] and len(told) == (argv == ["tray"])
    assert not list(prof.logs.glob("*.log")) and Path.cwd().resolve() != prof.home.resolve()


def _booth_env(monkeypatch, tmp_path, expect):
    ready = tmp_path / "ready" / "booth-ready"
    ready.parent.mkdir(exist_ok=True)
    monkeypatch.setenv("SHOTCAST_READY_FILE", str(ready))
    monkeypatch.setenv(cloud.EXPECT_ENV, expect)
    return ready


def test_a_booth_the_paired_tray_restarts_after_an_unpair_never_runs_self_hosted_in_the_profile(tmp_path, api,
                                                                                               monkeypatch):
    from commentator.config import BOOTH_STOP_CODE, BOOTH_STOPPED

    _self_hosted_home(tmp_path, monkeypatch)
    t, _ = _tray(api, monkeypatch)
    prof = t.cloud
    started = []
    t.booth._popen = lambda *a, **kw: started.append(kw) or types.SimpleNamespace(poll=lambda: None)
    t.booth._spawn()
    assert started[0]["env"][cloud.EXPECT_ENV] == cloud.expectation(prof) == json.dumps([API, "t1", "d1"])
    ran = []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: ran.append(Path.cwd()))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    ready = _booth_env(monkeypatch, tmp_path, started[0]["env"][cloud.EXPECT_ENV])
    monkeypatch.chdir(prof.home)            # (as the tray starts it: in the profile)
    _run(monkeypatch, "run")
    assert len(ran) == 1                    # still paired as the tray was: it runs
    cloud.main(["unpair", "--force"])
    monkeypatch.chdir(prof.home)
    with pytest.raises(SystemExit) as e:
        _run(monkeypatch, "run")            # the tray's "Restart the booth", or its restart after a crash
    assert e.value.code == BOOTH_STOP_CODE and len(ran) == 1
    assert "start it again" in ready.with_name(BOOTH_STOPPED).read_text()


def test_a_booth_the_self_hosted_tray_starts_after_a_pairing_waits_for_shotcast_to_restart(tmp_path, api,
                                                                                          monkeypatch):
    from commentator import tray
    from commentator.config import BOOTH_STOP_CODE, load_config

    home = _self_hosted_home(tmp_path, monkeypatch)
    monkeypatch.setattr(tray, "AutoPublisher", lambda *a, **kw: None)
    t = tray.Tray(home, load_config(home / "config.yaml"))
    assert t.booth._expect == {cloud.EXPECT_ENV: "self-hosted"} == {cloud.EXPECT_ENV: cloud.expectation(None)}
    ran = []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: ran.append(cfg.db_path))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _booth_env(monkeypatch, tmp_path, "self-hosted")
    _run(monkeypatch, "run")
    assert ran == ["logs/season.db"]        # unpaired, as its tray: exactly as before
    paired(api)
    monkeypatch.chdir(home)
    with pytest.raises(SystemExit) as e:
        _run(monkeypatch, "run")
    assert e.value.code == BOOTH_STOP_CODE and len(ran) == 1
    monkeypatch.delenv(cloud.EXPECT_ENV)    # (started by hand, or by a restarted RoundLocker: paired)
    _run(monkeypatch, "run")
    assert len(ran) == 2 and Path(ran[1]).is_relative_to(cloud.root())


def test_an_update_from_the_paired_tray_restarts_shotcast_in_the_self_hosted_folder(tmp_path, api, monkeypatch):
    from commentator import backup, tray, updater

    t, _ = _tray(api, monkeypatch)
    calls = []
    monkeypatch.setattr(backup, "pre_update", lambda cfg, version: None)
    monkeypatch.setattr(updater, "install", lambda installer, version, home=None: calls.append(home))
    monkeypatch.setattr(tray, "default_home", lambda: tmp_path / "default")
    t.launch_home = tmp_path / "custom"
    t._install("9.9.9", t.home / "updates" / "Shotcast-Setup-9.9.9.exe")
    t.launch_home = tmp_path / "default"
    t._install("9.9.9", t.home / "updates" / "Shotcast-Setup-9.9.9.exe")
    assert calls == [(tmp_path / "custom").resolve(), None]   # (never the cloud profile)


@pytest.mark.parametrize("default, opens", [("lg1", [f"{API}/leagues/lg1/"]), (None, [f"{API}/me/"])])
def test_a_second_launch_while_paired_opens_the_pairings_own_page_on_the_site(tmp_path, api, monkeypatch,
                                                                                  default, opens):
    from commentator import tray

    home = _self_hosted_home(tmp_path, monkeypatch)
    (home / "logs").mkdir()
    (home / "logs" / "stats-url.txt").write_text("http://self-hosted.test/", encoding="utf-8")
    api.default = default
    prof = paired(api)
    (prof.logs / "stats-url.txt").write_text("http://stale.test/", encoding="utf-8")
    opened, ran = [], []
    monkeypatch.setattr(tray.webbrowser, "open", opened.append)
    monkeypatch.setattr(tray, "single_instance", lambda: False)
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: ran.append("tray"))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: ran.append("logging"))
    _run(monkeypatch, "tray")
    assert opened == opens and ran == []


def test_paired_commentary_uses_only_the_profiles_anthropic_key(api, monkeypatch):
    import importlib

    from commentator.config import LLMConfig

    made = []
    fake = types.ModuleType("anthropic")
    fake.BadRequestError = type("BadRequestError", (Exception,), {})
    login = {"credentials": "an ant auth login"}
    fake.AsyncAnthropic = lambda **kw: made.append(kw) or types.SimpleNamespace(
        api_key=kw.get("api_key"), auth_token=None, credentials=login["credentials"])
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.delitem(sys.modules, "commentator.llm.anthropic_client", raising=False)
    client = importlib.import_module("commentator.llm.anthropic_client")
    try:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        client.AnthropicClient(LLMConfig())
        assert "api_key" not in made[-1]    # unpaired: the SDK finds the key itself, as before
        login["credentials"] = None
        with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY is not set"):
            client.AnthropicClient(LLMConfig())   # (nothing found: said as the booth starts, not per call)
        login["credentials"] = "an ant auth login"
        made.clear()
        client.AnthropicClient(LLMConfig())
        monkeypatch.setattr(cloud, "startup", paired(api))
        with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY is not set"):
            client.AnthropicClient(LLMConfig())   # (never the SDK's own search: a login on disk)
        assert len(made) == 1
        monkeypatch.setenv("ANTHROPIC_API_KEY", "profile-key")
        client.AnthropicClient(LLMConfig())
        assert made[-1]["api_key"] == "profile-key"
    finally:
        sys.modules.pop("commentator.llm.anthropic_client", None)


def test_a_self_hosted_env_put_in_the_profile_gives_the_paired_booth_only_obss_password(tmp_path, api, monkeypatch):
    _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    prof.env.write_text("OPENAI_API_KEY=profile-key\nAWS_ACCESS_KEY_ID=AKIA\nSQUABBIT_PASSWORD=p\n"
                        "OBS_WEBSOCKET_PASSWORD=o\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: seen.append(
        {k: os.environ.get(k) for k in ("OPENAI_API_KEY", "AWS_ACCESS_KEY_ID", "SQUABBIT_PASSWORD",
                                        "OBS_WEBSOCKET_PASSWORD")}))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "run")
    # (OBS's password: the PC's own OBS, for the live stream to RoundLocker Cloud)
    assert seen == [{"OPENAI_API_KEY": None, "AWS_ACCESS_KEY_ID": None, "SQUABBIT_PASSWORD": None,
                     "OBS_WEBSOCKET_PASSWORD": "o"}]


# ---- review round 8 ----------------------------------------------------------------------------

def test_a_booth_that_restarts_counts_how_long_rounds_have_waited_afresh(tmp_path, api, monkeypatch):
    """How long uploads have been behind is counted while the booth runs, not from the time of day:
    after a restart a queue that's stuck shows again BEHIND_S later."""
    import httpx

    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    cfg = paired_cfg(tmp_path, api)
    now = _clock(monkeypatch)
    _round(Store(cfg.db_path), 1)
    api.answers = [httpx.Response(502)] * 4
    up = cloud_booth.Uploads(cfg, cloud.locate())
    _loop(cfg, 1, up)
    now[0] += cloud_booth.BEHIND_S + 1
    _loop(cfg, 1, up)
    [(level, msg)] = _health(cfg)
    assert level == "fail" and "haven't gone up" in msg
    fresh = cloud_booth.Uploads(cfg, cloud.locate())   # (the booth restarted: its kept bytes are tried at once)
    _loop(cfg, 1, fresh)
    assert _health(cfg) == [] and len(api.puts) == 3
    now[0] += cloud_booth.BEHIND_S + 1
    _loop(cfg, 1, fresh)
    [(level, msg)] = _health(cfg)
    assert level == "fail" and "haven't gone up" in msg


# ---- review round 9 ----------------------------------------------------------------------------

def test_unpaired_shotcast_never_runs_self_hosted_in_a_cloud_profile_kept_from_a_pairing(tmp_path, api, monkeypatch):
    from commentator import tray

    home = _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    prof.env.write_text("OPENAI_API_KEY=the-pairings-key\n", encoding="utf-8")
    cloud.main(["unpair"])
    ran, told = [], []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: ran.append(cfg.db_path))
    monkeypatch.setattr(cli, "cmd_backup", lambda cfg, args: ran.append("backup"))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: ran.append("logging"))
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: ran.append("tray"))
    monkeypatch.setattr(tray, "fatal", told.append)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.chdir(prof.home)            # (a prompt the paired tray opened, left open across the unpair)
    monkeypatch.setattr(cli, "cmd_publish", lambda cfg, args: ran.append("publish"))
    for argv in (["run"], ["backup"], ["-c", str(prof.config), "run"], ["tray", "--home", str(prof.home)],
                 ["-c", str(home / "config.yaml"), "publish"],     # (a config elsewhere, the profile's files here)
                 ["-c", str(home / "config.yaml"), "run"]):
        with pytest.raises(SystemExit, match="RoundLocker Cloud profile"):
            _run(monkeypatch, *argv)
    assert ran == [] and len(told) == 1 and "OPENAI_API_KEY" not in os.environ
    assert "AWS_ACCESS_KEY_ID" not in os.environ   # (the self-hosted .env wasn't loaded either)
    monkeypatch.chdir(home)                 # from its own folder: as before
    _run(monkeypatch, "run")
    assert ran == ["logging", "logs/season.db"]


def test_paired_settings_leave_the_installers_gspro_pick_to_the_self_hosted_shotcast():
    import inspect

    from commentator import tray_ui

    src = inspect.getsource(tray_ui.SettingsWindow)
    at = src.index("remember_gspro_dir(gspro)")
    assert "not self.paired" in src[src.rindex("if gspro", 0, at):at]


# ---- the switch: RoundLocker Cloud is off for now ---------------------------------------------------

def test_shotcast_cloud_is_switched_off_in_the_app_as_shipped():
    import importlib.util

    spec = importlib.util.find_spec("commentator.cloud")
    fresh = importlib.util.module_from_spec(spec)   # (the module as it ships, not as the tests set it)
    spec.loader.exec_module(fresh)
    assert fresh.ENABLED is False and fresh.enabled() is False


def test_switched_off_a_pairing_on_the_pc_is_ignored_and_shotcast_is_self_hosted_as_before(tmp_path, api, monkeypatch,
                                                                                         capsys):
    from commentator import tray
    from commentator.config import load_config

    home = _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)                              # (a developer's pairing, made with it on)
    monkeypatch.setattr(cloud, "ENABLED", False)
    assert cloud.inspect() is None and cloud.locate() is None
    ran = []
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: ran.append((cfg.db_path, Path.cwd().resolve())))
    monkeypatch.setattr(cli, "cmd_stats", lambda cfg, args: ran.append("stats"))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "run")
    _run(monkeypatch, "stats")                      # (the self-hosted commands aren't refused)
    assert ran == [("logs/season.db", home.resolve()), "stats"] and os.environ["AWS_ACCESS_KEY_ID"] == "SELF-HOSTED"
    assert cloud_booth.start(load_config(home / "config.yaml")) is None and len(api.puts) == 0
    for argv in (["status"], ["upload"], ["unpair"], ["pair", "--api", API]):
        with pytest.raises(SystemExit, match="isn't available yet"):
            cloud.main(argv)
    assert cloud.marker().exists() and not api.revoked
    monkeypatch.setattr(tray, "AutoPublisher", lambda *a, **kw: None)
    t = tray.Tray(home, load_config(home / "config.yaml"))
    assert t.cloud is None and t.booth._expect == {}   # (the booth is started exactly as before)
    monkeypatch.chdir(prof.home)                    # (nor is a profile's folder anything special)
    _run(monkeypatch, "run")
    assert len(ran) == 3


def test_the_preview_switch_turns_shotcast_cloud_on_for_a_process_and_what_it_starts(tmp_path, api, monkeypatch):
    _self_hosted_home(tmp_path, monkeypatch)
    prof = paired(api)
    monkeypatch.setattr(cloud, "ENABLED", False)
    monkeypatch.setenv(cloud.PREVIEW_ENV, "1")
    assert cloud.enabled() and cloud.locate().home == prof.home
    t, _ = _tray(api, monkeypatch, prof=prof)
    started = []
    t.booth._popen = lambda *a, **kw: started.append(kw) or types.SimpleNamespace(poll=lambda: None)
    t.booth._spawn()
    assert started[0]["env"][cloud.PREVIEW_ENV] == "1" and cloud.EXPECT_ENV in started[0]["env"]
    monkeypatch.setenv(cloud.PREVIEW_ENV, "yes")    # (only "1")
    assert not cloud.enabled()


def test_the_release_self_test_never_runs_against_a_cloud_profiles_home(tmp_path, api, monkeypatch):
    from commentator import tray

    prof = paired(api)
    cloud.main(["unpair"])                  # (the profile is kept)
    ran = []
    monkeypatch.setattr(tray, "self_test", lambda home, cfg: ran.append(Path(home)))
    with pytest.raises(SystemExit, match="RoundLocker Cloud profile"):
        _run(monkeypatch, "tray", "--self-test", "--home", str(prof.home))
    assert ran == []
    _run(monkeypatch, "tray", "--self-test", "--home", str(tmp_path / "scratch"))
    assert len(ran) == 1


def test_consoles_the_paired_tray_opens_dont_carry_the_profiles_keys(tmp_path, api, monkeypatch):
    from commentator import tray
    from commentator.config import load_config

    monkeypatch.setenv("OPENAI_API_KEY", "the-profiles-key")   # (as the paired tray loaded it)
    monkeypatch.setenv("AZURE_SPEECH_KEY", "the-profiles-voice-key")
    # (the PC's id isn't asked of the OS here: on a Mac that's a process of its own, `ioreg`)
    monkeypatch.setattr(cloud, "_platform_id", lambda: "machine")
    opened = []
    monkeypatch.setattr(tray.subprocess, "Popen", lambda *a, **kw: opened.append(kw))
    t, _ = _tray(api, monkeypatch)
    t.notify = lambda *a, **kw: None
    t.command_prompt()
    t.screen_check()
    assert len(opened) == 2
    for kw in opened:
        assert not set(kw["env"]) & set(cloud.ENV_KEYS) and "PATH" in kw["env"]
    # Self-hosted, they're opened exactly as before, keys and all.
    home = _self_hosted_home(tmp_path, monkeypatch)
    plain = tray.Tray(home, load_config(home / "config.yaml"))
    plain.notify = lambda *a, **kw: None
    plain.command_prompt()
    plain.screen_check()
    assert opened[2]["env"]["OPENAI_API_KEY"] == "the-profiles-key" and "env" in opened[3] and opened[3]["env"] is None


# ---- signing in and out from the tray, and the first start's choice ----------------------------------

class _Ui:
    """The tray's windows, answered by the test: `asks` and `choices` in turn; `cancel` presses Cancel on
    the pairing's code window as it shows."""

    ok = True

    def __init__(self, asks=(), choices=(), cancel=False, picks=()):
        self.asks, self.choices, self.cancel, self.picks = list(asks), list(choices), cancel, list(picks)
        self.said, self.shown, self.closed, self.offered = [], [], 0, []

    def info(self, text):
        self.said.append(text)

    error = info

    def ask(self, text):
        self.said.append(text)
        return self.asks.pop(0)

    def choose(self, text, choices):
        self.offered.append((text, choices))
        return self.choices.pop(0)

    def pick(self, heading, options, footer=""):
        self.offered.append((heading, options, footer))
        return self.picks.pop(0)

    def pairing(self, text, code, fingerprint, link, cancel):
        self.shown.append((code, fingerprint, link))
        if self.cancel:
            cancel()

        def close():
            self.closed += 1
        return close


def _sign_in(**kw):
    """cloud.sign_in against the fake API, without its waits (but each still sees Cancel)."""
    nap = kw.pop("sleep")
    return cloud.sign_in(API, sleep=lambda s: nap(0), **kw)


def test_signing_in_pairs_and_makes_the_profile_from_the_self_hosted_config_as_the_command_line_does(tmp_path, api,
                                                                                                    monkeypatch, caplog):
    import logging

    from commentator import tray

    caplog.set_level(logging.INFO)
    from commentator.config import load_config

    home = _self_hosted_home(tmp_path, monkeypatch)
    (home / "config.yaml").write_text("source:\n  port: 1234\nlog_dir: logs\n", encoding="utf-8")
    opened = []
    monkeypatch.setattr(tray.webbrowser, "open", opened.append)
    ui = _Ui()
    d = tray.sign_in(ui, home / "config.yaml", pair=_sign_in)
    prof = cloud.locate()
    assert d["sim_name"] == "Bay 1" and prof is not None and prof.connected and prof.db.is_file()
    assert load_config(prof.config).source.port == 1234
    code, fingerprint, link = ui.shown[0]
    assert code == "ABCD-EFGH" and fingerprint == cloud.show_fingerprint(cloud.fingerprint())
    assert opened == [link] == [f"{API}/pair?code=ABCD-EFGH"] and ui.closed == 1 and ui.said == []
    assert "ABCD-EFGH" not in caplog.text and "pair?code" not in caplog.text   # (problem reports carry the log)
    assert tray.sign_in(ui, home / "config.yaml", pair=_sign_in) is None   # (paired already: says so)
    assert ui.said == [tray.sign_in_problem(cloud.AlreadyPaired(""))] and "Restart RoundLocker" in ui.said[0]


@pytest.mark.parametrize("how, says", [
    ("turned down", "the account's owner turned this PC down"),
    ("ran out", "the code ran out before it was approved. Sign in again"),
    ("unreachable", "couldn't reach RoundLocker Cloud. Check this PC's internet connection"),
    ("too old", "needs RoundLocker 9.9 or later. Update RoundLocker (Check for updates"),
    ("cancelled", None),
])
def test_a_sign_in_that_doesnt_go_through_says_why_and_leaves_the_pc_unpaired(tmp_path, api, monkeypatch, how, says):
    import httpx

    from commentator import tray

    home = _self_hosted_home(tmp_path, monkeypatch)
    monkeypatch.setattr(tray.webbrowser, "open", lambda url: None)
    if how == "turned down":
        api.polls = ["authorization_pending", "access_denied"]
    elif how == "ran out":
        api.polls = ["expired_token"]
    elif how == "unreachable":
        def offline(req):
            raise httpx.ConnectError("offline", request=req)
        api.hook = offline
    elif how == "too old":
        api.minimum = "9.9"
    ui = _Ui(cancel=how == "cancelled")
    assert tray.sign_in(ui, home / "config.yaml", pair=_sign_in) is None
    assert not cloud.marker().exists() and list(cloud.root().glob("*/pairing.json")) == []
    assert ui.closed == len(ui.shown)
    if says is None:
        assert ui.said == [] and len(ui.shown) == 1
    else:
        assert len(ui.said) == 1 and ui.said[0].startswith("Not signed in: ") and says in ui.said[0]


def test_a_second_sign_in_while_one_is_waiting_is_turned_away(tmp_path, api, monkeypatch):
    from commentator import tray
    from commentator.locks import file_lock

    home = _self_hosted_home(tmp_path, monkeypatch)
    ui = _Ui()
    with file_lock(cloud.marker().with_name("pairing.lock"), 0, "test"):
        assert tray.sign_in(ui, home / "config.yaml", pair=_sign_in) is None
    assert "already signing in, in another window" in ui.said[0] and not cloud.marker().exists()


def _switching_tray(state="running", round_now=False, outside=False, live=False, obs=False):
    from commentator import tray

    t = types.SimpleNamespace(booth=types.SimpleNamespace(state=state, launched=5.0), outside_booth=lambda: outside,
                              booth_says_live=lambda: live, obs_live=lambda always=False: obs if always
                              else pytest.fail("OBS not asked whatever the tray's config says"))
    t.round_in_progress = lambda since=None: round_now if since == 5.0 else pytest.fail("not since the booth started")
    t.restart_blocker = lambda: tray.Tray.restart_blocker(t)
    return t


@pytest.mark.parametrize("kw, why", [
    ({}, None),
    ({"state": "stopped", "round_now": True}, None),        # (no booth of its own: no round of its own)
    ({"state": "crashed", "round_now": None}, None),
    ({"round_now": True}, "a round is in progress"),
    ({"state": "starting", "round_now": True}, "a round is in progress"),
    ({"round_now": None}, "RoundLocker can't tell yet whether a round is in progress"),
    ({"live": True}, "the live stream is on"),
    ({"obs": True}, "the live stream is on"),             # (OBS streaming before live.json says so)
    ({"obs": None}, "OBS is open and didn't say whether it's streaming"),
    ({"outside": True}, "RoundLocker's booth is running in another window"),
    ({"state": "other", "outside": True}, "RoundLocker's booth is running in another window"),
    ({"state": "other"}, None),                            # (there as the tray started, closed since)
    ({"outside": None}, "RoundLocker can't check whether its booth is running in another window"),
])
def test_roundlocker_restarts_itself_only_between_rounds_off_air_and_with_no_other_booth(kw, why):
    from commentator import tray

    got = tray.Tray.restart_blocker(_switching_tray(**kw))
    assert got == why if why is None else got.startswith(why)


def test_only_the_running_booths_own_live_status_counts_in_any_folder_it_was_given(tmp_path):
    import os

    from commentator import tray

    old, new = tmp_path / "old-logs", tmp_path / "new-logs"
    old.mkdir(), new.mkdir()
    t = types.SimpleNamespace(cfg=types.SimpleNamespace(log_dir=str(old)), _log_dirs={str(old)},
                              booth=types.SimpleNamespace(state="running", launched=50.0, log_dirs={str(new)}))
    (old / "live.json").write_text('{"live": true}', encoding="utf-8")
    os.utime(old / "live.json", (10.0, 10.0))   # (an earlier booth's, stopped mid-stream)
    assert not tray.Tray.booth_says_live(t)
    (new / "live.json").write_text('{"live": true}', encoding="utf-8")   # (the config's log_dir changed since)
    assert tray.Tray.booth_says_live(t)
    (new / "live.json").write_text("{", encoding="utf-8")   # (being rewritten)
    assert tray.Tray.booth_says_live(t)
    t.booth.state = "stopped"
    assert not tray.Tray.booth_says_live(t)


def test_a_switch_that_cant_restart_now_says_why_and_waits_in_the_menu(tmp_path, monkeypatch):
    import threading

    from commentator import tray

    relaunched, quit_ = [], []
    monkeypatch.setattr(tray, "relaunch", lambda home, pid: relaunched.append((home, pid)))
    t = _switching_tray(round_now=True)
    ui = _Ui()
    t.__dict__.update(info=ui.info, notify=ui.info, _refresh=lambda: None, quit=lambda: quit_.append(1),
                      switching=False, home=tmp_path / "profile", launch_home=tmp_path / "self-hosted", cloud=None,
                      _quit_lock=threading.Lock(), _stop=threading.Event(), _relaunched=False)
    assert tray.Tray.finish_switch(t, "Signed in.") is False
    assert t.switching and relaunched == quit_ == []
    assert ui.said == [f"Signed in. RoundLocker has to restart to switch, and it won't while a round is in progress. "
                       f"Once that's over, choose \"{tray.FINISH_SWITCH}\" in the tray menu."]
    t.round_in_progress = lambda since=None: False   # (the round's over: the menu's item)
    t._installing = True   # (an update installing: it restarts RoundLocker itself)
    assert tray.Tray.finish_switch(t) is False and relaunched == quit_ == []
    t._installing = False
    assert tray.Tray.finish_switch(t) is True
    assert relaunched == [(tmp_path / "self-hosted", os.getpid())] and quit_ == [1]
    assert tray.Tray.finish_switch(t) is False and len(relaunched) == 1   # (one restart)


def test_restarting_itself_starts_the_same_tray_with_the_environment_it_was_started_in(tmp_path, monkeypatch):
    from commentator import appdir, tray

    monkeypatch.setattr(tray, "default_home", lambda: tmp_path / "RoundLocker")
    monkeypatch.setattr(appdir, "STARTED_ENV", {cloud.PREVIEW_ENV: "1", "PATH": "/bin"})
    monkeypatch.setenv("OPENAI_API_KEY", "loaded-from-a-dotenv")   # (since it started: loaded again, not handed down)
    started = []
    custom = tmp_path / "custom"
    custom.mkdir()
    for home in (tmp_path / "RoundLocker", custom):
        tray.relaunch(home, 4321, popen=lambda cmd, **kw: started.append((cmd, kw)))
    (default_cmd, default_kw), (custom_cmd, custom_kw) = started
    assert default_cmd == [tray.python_exe(windowless=True), "-m", "commentator", "tray"]
    assert custom_cmd == default_cmd + ["--home", str(custom.resolve())]
    assert default_kw["env"] == custom_kw["env"] == {cloud.PREVIEW_ENV: "1", "PATH": "/bin", tray.RESTART_ENV: "4321"}
    assert custom_kw["cwd"] == str(custom.resolve()) and default_kw["cwd"] == str(tray.home_base())


def test_a_restarted_tray_waits_for_the_one_that_started_it_to_end(tmp_path, monkeypatch):
    from commentator import tray

    waited, made = [], []
    _self_hosted_home(tmp_path, monkeypatch)
    monkeypatch.setenv(tray.RESTART_ENV, "4321")
    monkeypatch.setattr(tray, "wait_for_exit", lambda pid: waited.append((pid, made[:])) or True)
    monkeypatch.setattr(tray, "single_instance", lambda: made.append("lock") or True)
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: types.SimpleNamespace(run=lambda: made.append("tray")))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "tray", "--home", str(tmp_path / "self-hosted"))
    assert waited == [(4321, [])] and made[-1] == "tray" and tray.RESTART_ENV not in os.environ


def test_a_restarted_tray_whose_starter_wont_end_says_so_rather_than_quitting_as_a_second_copy(tmp_path, monkeypatch):
    from commentator import tray

    made, told = [], []
    _self_hosted_home(tmp_path, monkeypatch)
    monkeypatch.setenv(tray.RESTART_ENV, "4321")
    monkeypatch.setattr(tray, "wait_for_exit", lambda pid: False)
    monkeypatch.setattr(tray, "fatal", told.append)
    monkeypatch.setattr(tray, "single_instance", lambda: made.append("lock") or False)
    monkeypatch.setattr(tray, "Tray", lambda *a, **kw: types.SimpleNamespace(run=lambda: made.append("tray")))
    with pytest.raises(SystemExit):
        _run(monkeypatch, "tray", "--home", str(tmp_path / "self-hosted"))
    assert made == [] and "still closing" in told[0]


def test_a_switch_waiting_for_a_restart_keeps_the_running_booth(tmp_path, monkeypatch):
    from commentator import tray

    said, restarted = [], []
    t = types.SimpleNamespace(switching=True, info=said.append, reread_env=lambda: None,
                              booth=types.SimpleNamespace(state="running", restart=lambda: restarted.append(1)))
    tray.Tray.restart_booth(t)
    assert tray.Tray.restart_unchanged(t, None) is False
    assert restarted == [] and said == [tray.SWITCH_PENDING] * 2

    class Turns:   # (the switch put off while the restart waited its turn)
        def __enter__(self):
            t.switching = True

        def __exit__(self, *a):
            pass
    said.clear()
    t.switching, t._turns, t._quit_lock, t.booth.proc, t.booth._lock = False, Turns(), contextlib.nullcontext(), None, \
        contextlib.nullcontext()
    tray.Tray.restart_booth(t)
    t.switching = False
    assert tray.Tray.restart_unchanged(t, None) is False
    assert restarted == [] and said == [tray.SWITCH_PENDING]


def test_cancelling_sign_out_keeps_a_booth_started_again_from_the_menu_meanwhile(tmp_path, api, monkeypatch):
    from commentator import tray
    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True], choices=[1])
    t.booth.state = "crashed"
    started = types.SimpleNamespace(poll=lambda: None)

    def restarted_meanwhile(e, cut_off=False):   # (Restart the booth, chosen while the offer was open)
        t.booth.proc, t.booth.state = started, "running"
        return "offer"
    monkeypatch.setattr(tray, "unpair_offer", restarted_meanwhile)
    _unsent_round(t.cloud)
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    assert t.booth.state == "running" and t.booth.proc is started and events == ["stop"]


def _paired_tray(api, monkeypatch, tmp_path, **ui):
    """A paired tray as it runs (holding its lock), with a booth that isn't a process."""
    t, _ = _tray(api, monkeypatch)
    t.ui = _Ui(**ui)
    t.info = t.ui.info
    t.launch_home = tmp_path / "self-hosted-home"
    events = []
    t.booth = types.SimpleNamespace(state="running", launched=0.0, proc=None,
                                    stop=lambda: events.append("stop"), start=lambda: events.append("start"))
    t.round_in_progress, t.outside_booth, t.booth_says_live = (lambda since=None: False), (lambda: False), (lambda: False)
    t.obs_live = lambda always=False: False
    return t, events


def test_signing_out_stops_the_booth_unpairs_and_restarts_self_hosted(tmp_path, api, monkeypatch):
    from commentator import tray

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True])
    prof = t.cloud
    relaunched = []
    monkeypatch.setattr(tray, "relaunch", lambda home, pid: relaunched.append(home))
    t.quit = lambda: events.append("quit")
    with cloud.running(prof, "tray"):
        t._sign_out()
    assert t.ui.said[0] == tray.SIGN_OUT_ASK
    assert cloud.marker().exists() is False and api.revoked and prof.home.is_dir() and prof.db.is_file()
    assert events == ["stop", "quit"] and relaunched == [t.launch_home]
    assert (t.launch_home / "config.yaml").is_file()   # (it starts self-hosted next, not at the first start's choice)


def test_signing_out_waits_for_a_round_and_is_cancelled_without_touching_anything(tmp_path, api, monkeypatch):
    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[False, True])
    t.round_in_progress = lambda since=None: True
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False                     # (No to the question)
        assert t._unpair() is False
    assert t.ui.said[-1] == ("You can't sign out while a round is in progress: RoundLocker has to restart to switch. "
                             "Try again once that's over.")
    assert events == [] and cloud.marker().exists() and not api.revoked


def test_signing_out_with_rounds_not_sent_offers_sign_out_anyway_and_cancel_starts_the_booth_again(tmp_path, api,
                                                                                                 monkeypatch):
    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True, True], choices=[1, 0])
    u = _unsent_round(t.cloud)
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
        assert events == ["stop", "start"] and cloud.marker().exists() and not api.revoked
        text, choices = t.ui.offered[0]
        assert choices == ["Sign out anyway", "Cancel"] and "1 round(s)" in text and "stops trying" in text
        assert t._unpair() is True                        # (Sign out anyway)
    assert events == ["stop", "start", "stop"] and not cloud.marker().exists() and api.revoked
    assert u in cloud_rounds.outstanding(str(t.cloud.db))[0]   # (left on this PC)


def test_signing_out_when_the_site_cant_confirm_it_offers_sign_out_anyway(tmp_path, api, monkeypatch):
    import httpx

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True, True], choices=[1, 0, 0])
    t.booth.state = "stopped"
    api.hook = lambda req: httpx.Response(503, json={"detail": "down"}) if req.method == "DELETE" else None
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
        assert events == ["stop", "start"]   # (none running: one starts, whatever it was doing before)
        assert "couldn't reach RoundLocker Cloud" in t.ui.offered[0][0] and cloud.marker().exists()
        assert t._unpair() is True
    assert not cloud.marker().exists()


@pytest.mark.parametrize("running, quitting, then", [
    ("none", False, ["start"]),
    ("own", False, []),               # (started from the menu meanwhile: kept)
    ("outside", False, ["other"]),    # (another's: not a second one beside it)
    ("none", True, []),               # (Quit has begun)
    ("none", "installing", []),       # (an update installing: it starts one, should it fail)
])
def test_a_sign_out_that_didnt_go_through_starts_a_booth_only_if_none_runs(tmp_path, api, monkeypatch, running,
                                                                             quitting, then):
    t, events = _paired_tray(api, monkeypatch, tmp_path)
    t.booth.state = "crashed"
    if running == "own":
        t.booth.proc = types.SimpleNamespace(poll=lambda: None)
    t.outside_booth = lambda: running == "outside"
    if quitting == "installing":
        t._installing = True
    elif quitting:
        t._stop.set()
    t._booth_after_sign_out(None)
    assert events + ["other"] * (t.booth.state == "other") == then
    assert t._recover_booth == (quitting == "installing")


def test_signing_out_while_another_booth_holds_the_pairing_changes_nothing(tmp_path, api, monkeypatch):
    from commentator import tray
    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True])
    monkeypatch.setattr("commentator.tray.UNPAIR_WAIT_S", 0)
    with cloud.running(t.cloud, "tray"), cloud.running(t.cloud, "run"):
        assert t._unpair() is False
    assert t.ui.said[-1] == tray.unpair_refusal(cloud.Running("", "")) and "didn't close in time" in t.ui.said[-1]
    assert events == ["stop", "start"] and cloud.marker().exists() and not api.revoked and t.ui.offered == []


def test_sign_out_anyway_never_unpairs_a_booth_started_again_while_it_asked(tmp_path, api, monkeypatch):
    from commentator import tray
    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True])
    monkeypatch.setattr("commentator.tray.UNPAIR_WAIT_S", 0)
    _unsent_round(t.cloud)
    with cloud.running(t.cloud, "tray"), ExitStack() as booth:
        def restarted_meanwhile(text, choices):
            booth.enter_context(cloud.running(t.cloud, "run"))   # ("Restart the booth", from the menu)
            return 0
        t.ui.choose = restarted_meanwhile
        assert t._unpair() is False
    assert t.ui.said[-1] == tray.unpair_refusal(cloud.Running("", "")) and "didn't close in time" in t.ui.said[-1]
    assert cloud.marker().exists() and not api.revoked


def test_a_sign_out_that_doesnt_go_through_starts_no_booth_once_roundlocker_is_quitting(tmp_path, api, monkeypatch):
    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True])

    def quit_meanwhile(text, choices):
        t._stop.set()
        return 1
    t.ui.choose = quit_meanwhile
    from tests.test_cloud import _unsent_round
    _unsent_round(t.cloud)
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    assert events == ["stop"] and cloud.marker().exists()


@pytest.mark.parametrize("alive", [True, False])
def test_a_booth_that_wont_stop_for_a_sign_out_is_watched_again_or_started_again(tmp_path, api, monkeypatch, alive):
    import threading

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True])
    proc = types.SimpleNamespace(poll=lambda: None if alive else 1)
    t.booth.__dict__.update(proc=proc, _lock=threading.RLock(), _wanted=True)

    def stuck():
        t.booth.proc, t.booth._wanted, t.booth.state = None, False, "stopped"
        raise OSError("access denied")
    t.booth.stop = stuck
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    assert cloud.marker().exists() and "didn't close" in t.ui.said[-1] and "access denied" not in t.ui.said[-1]
    if alive:   # (not a second booth beside the one still running)
        assert events == [] and t.booth.proc is proc and t.booth._wanted and t.booth.state == "running"
    else:
        assert events == ["start"]


def test_signing_out_anyway_offline_says_to_remove_the_pc_on_the_site(tmp_path, api, monkeypatch):
    import httpx

    from commentator import tray

    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True], choices=[0, 0])
    _unsent_round(t.cloud)
    api.hook = lambda req: httpx.Response(503, json={"detail": "down"}) if req.method == "DELETE" else None
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is True
    assert not cloud.marker().exists()
    note, buttons = t.ui.offered[-1]   # (waited for: read before RoundLocker restarts)
    assert buttons == ["OK"] and note == tray.SIGNED_OUT_UNCONFIRMED


def test_a_season_file_that_cant_be_read_isnt_offered_as_one_round_to_wait_for():
    from commentator import tray

    e = cloud.Unsent("x", [cloud.UNREADABLE])
    assert e.why == "the season file can't be read" and e.forceable
    assert "can't check whether all" in tray.unpair_offer(e) and "1 round" not in tray.unpair_offer(e)


def test_signing_in_waits_for_the_round_to_be_over(tmp_path, monkeypatch):
    import threading

    from commentator import tray

    monkeypatch.setattr(tray, "sign_in", lambda *a: pytest.fail("signed in mid-round"))
    t = _switching_tray(round_now=True)
    ui = _Ui()
    t.__dict__.update(_cloud_busy=threading.Lock(), info=ui.info, ui=ui, home=tmp_path)
    tray.Tray._sign_in(t)
    assert ui.said == ["You can't sign in while a round is in progress: RoundLocker has to restart to switch. "
                       "Try again once that's over."] and not t._cloud_busy.locked()


@pytest.mark.parametrize("fails, says", [(ConnectionRefusedError(), False), (TimeoutError(), None),
                                         (None, True)])
def test_obs_not_listening_is_off_air_and_obs_not_answering_is_unknown(monkeypatch, fails, says):
    from commentator import live_stream, tray

    def call(self, request, data=None):
        if fails is not None:
            raise live_stream.ObsError("no") from fails
        return {"outputActive": True}
    monkeypatch.setattr(live_stream.Obs, "call", call)
    import importlib.util
    find_spec = importlib.util.find_spec   # (as if the live-stream extra's installed: Obs.call is faked)
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a: object() if name == "websocket" else find_spec(name, *a))
    t = types.SimpleNamespace(cfg=types.SimpleNamespace(live=types.SimpleNamespace(
        enabled=True, obs_host="localhost", obs_port=4455)))
    assert tray.Tray.obs_live(t) is says
    t.cfg.live.enabled = False
    assert tray.Tray.obs_live(t) is False and tray.Tray.obs_live(t, always=True) is says


def test_without_the_live_stream_extra_obs_doesnt_hold_up_a_switch(monkeypatch):
    import importlib.util

    from commentator import live_stream, tray

    find = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "websocket" else find(name, *a))
    monkeypatch.setattr(live_stream.Obs, "call", lambda *a, **k: pytest.fail("asked OBS"))
    t = types.SimpleNamespace(cfg=types.SimpleNamespace(live=types.SimpleNamespace(
        enabled=True, obs_host="localhost", obs_port=4455)))
    assert tray.Tray.obs_live(t, always=True) is False


def test_a_cancel_as_the_pc_is_approved_keeps_no_pairing(tmp_path, api, monkeypatch):
    from commentator import tray

    home = _self_hosted_home(tmp_path, monkeypatch)
    monkeypatch.setattr(tray.webbrowser, "open", lambda url: None)
    ui = _Ui()

    def cancelled_while_polling(req):
        if req.url.path.endswith("/token"):
            ui.cancel_now()
        return None
    api.hook = cancelled_while_polling

    def pairing(text, code, fingerprint, link, cancel):
        ui.cancel_now = cancel
        return lambda: None
    ui.pairing = pairing
    assert tray.sign_in(ui, home / "config.yaml", pair=_sign_in) is None
    assert ui.said == [] and not cloud.marker().exists() and list(cloud.root().glob("*/pairing.json")) == []


def test_the_first_start_asks_how_its_used_only_when_fresh_with_cloud_on(tmp_path, api, monkeypatch):
    from commentator import tray

    home = tmp_path / "home"
    assert tray.wants_mode_choice(home)
    monkeypatch.setattr(cloud, "ENABLED", False)          # (as released: never asked)
    assert not tray.wants_mode_choice(home)
    monkeypatch.setenv(cloud.PREVIEW_ENV, "1")
    assert tray.wants_mode_choice(home)
    home.mkdir()
    (home / "config.yaml").write_text("", encoding="utf-8")   # (an existing install)
    assert not tray.wants_mode_choice(home)
    for kept in (cloud.root(), cloud.root() / "scratch"):  # (RoundLocker Cloud's own folder is no home)
        assert not tray.wants_mode_choice(kept)
    paired(api)
    assert not tray.wants_mode_choice(tmp_path / "other")    # (paired)


def test_the_first_starts_choice_is_asked_for_an_empty_home_given_with_home_whatever_the_default_holds(
        tmp_path, monkeypatch):
    from commentator import tray

    default = tmp_path / "RoundLocker"
    default.mkdir()
    (default / "config.yaml").write_text("log_dir: logs\n", encoding="utf-8")
    monkeypatch.setattr(tray, "default_home", lambda: default)
    assert not tray.wants_mode_choice(None) and tray.wants_mode_choice(tmp_path / "scratch")
    asked = []
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr("commentator.tray_ui.Ui", lambda *a, **kw: _Ui())
    monkeypatch.setattr(tray, "choose_mode", lambda ui, config: asked.append(config))
    _run(monkeypatch, "tray", "--home", str(tmp_path / "scratch"))
    assert asked == [(tmp_path / "scratch").resolve() / "config.yaml"]
    assert not (tmp_path / "scratch").exists() and sorted(p.name for p in default.iterdir()) == ["config.yaml"]
    told = []
    monkeypatch.setattr(tray, "fatal", told.append)   # (on Windows: a message box no one would close)
    with pytest.raises(SystemExit, match="RoundLocker Cloud profile"):   # (nor is the pairing's folder a home)
        _run(monkeypatch, "tray", "--home", str(cloud.root() / "scratch"))
    assert len(asked) == 1 and len(told) == 1 and "RoundLocker Cloud profile" in told[0]


@pytest.mark.parametrize("pick", [None, "self", "cloud", "self, paired meanwhile from a command window"])
def test_the_first_starts_choice_quits_starts_self_hosted_or_starts_paired(tmp_path, api, monkeypatch, pick):
    from commentator import tray, tray_ui

    home = tmp_path / "fresh"
    made = []
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr(tray_ui, "Ui", lambda *a, **kw: _Ui())

    def choose(ui, config):
        made.append(config)
        if pick != "self" and pick is not None:
            paired(api)
        return "self" if pick and pick.startswith("self") else pick
    monkeypatch.setattr(tray, "choose_mode", choose)
    monkeypatch.setattr(tray, "Tray", lambda home, cfg, **kw: types.SimpleNamespace(
        run=lambda: made.append((home, kw.get("paired")))))
    monkeypatch.setattr(cli, "_setup_logging", lambda *a, **kw: None)
    _run(monkeypatch, "tray", "--home", str(home))
    assert made[0] == home.resolve() / "config.yaml"
    if pick is None:
        assert made == [home.resolve() / "config.yaml"] and not home.exists()   # (nothing made)
    elif pick == "self":
        assert made[1] == (home.resolve(), None) and (home / "config.yaml").is_file()
    else:
        assert made[1][1] is not None and made[1][0] == cloud.locate().home and not home.exists()


def test_the_first_starts_choice_comes_back_after_a_sign_in_that_didnt_go_through(tmp_path, monkeypatch):
    from commentator import tray

    tries = []
    monkeypatch.setattr(tray, "sign_in", lambda ui, config: tries.append(config))
    monkeypatch.setattr(tray, "booth_processes", lambda: [])   # (not this PC's: another test's booth)
    ui = _Ui(picks=[0, 0, None])
    assert tray.choose_mode(ui, tmp_path / "config.yaml") is None
    assert len(tries) == 2 and len(ui.offered) == 3
    heading, options, footer = ui.offered[0]
    assert heading == tray.MODE_HEADING and [o[0] for o in options] == ["RoundLocker Cloud", "Self-hosted"]
    assert footer == "You can switch later from the tray. Rounds don't carry over between the two."
    assert tray.choose_mode(_Ui(picks=[1]), tmp_path / "config.yaml") == "self" and len(tries) == 2


def test_switching_to_cloud_or_signing_out_shows_in_the_tray_menu_only_with_cloud_on(tmp_path, api, monkeypatch):
    from commentator import appdir, tray
    from commentator.config import load_config

    pystray = pytest.importorskip("pystray")
    home = _self_hosted_home(tmp_path, monkeypatch)
    monkeypatch.setattr(tray, "AutoPublisher", lambda *a, **kw: None)

    def shown(t):
        items = list(t.menu().items)
        return [i.text for i in items if i.visible and (str(i.text).startswith(("Sign", "Switch to")) or i.text == tray.FINISH_SWITCH)]
    plain = tray.Tray(home, load_config(home / "config.yaml"))
    assert shown(plain) == ["Switch to RoundLocker Cloud..."]
    plain.switching = True
    assert shown(plain) == [tray.FINISH_SWITCH]
    t, _ = _tray(api, monkeypatch)
    assert shown(t) == ["Sign out of RoundLocker Cloud..."]
    monkeypatch.setattr(cloud, "ENABLED", False)
    plain.switching = False
    assert shown(plain) == [] and pystray
    monkeypatch.setenv(cloud.PREVIEW_ENV, "1")   # (from its .env: a restart wouldn't see it)
    assert shown(plain) == []
    monkeypatch.setattr(appdir, "STARTED_ENV", {cloud.PREVIEW_ENV: "1"})
    assert shown(plain) == ["Switch to RoundLocker Cloud..."]


def test_sign_out_offer_says_which_rounds_waiting_wont_send():
    from commentator import tray

    e = cloud.Unsent("x", [("a", "round 1"), ("b", "round 2")])
    assert "leave RoundLocker running" in tray.unpair_offer(e) and tray.SEND_AGAIN not in tray.unpair_offer(e)
    e = cloud.Unsent("x", [("a", "round 1"), ("b", "round 2")], {"a"})
    assert "turned down 1 of them" in tray.unpair_offer(e) and tray.SEND_AGAIN in tray.unpair_offer(e)
    e = cloud.Unsent("x", [("a", "in progress"), ("b", "round 2")])   # (cut off by a booth that stopped)
    assert "1 of them stopped part-way" in tray.unpair_offer(e) and "start your next one" in tray.unpair_offer(e)


def test_rounds_the_site_refused_too_often_are_the_ones_given_up(tmp_path):
    from commentator import cloud_rounds

    import sqlite3

    db = str(tmp_path / "s.db")
    sqlite3.connect(db).close()
    conn = cloud_rounds.connect(db)
    ver = cloud_rounds._version()
    for uuid, refusals, by in (("a", cloud_rounds.MAX_REFUSALS, ver), ("b", 1, ver),
                               ("c", cloud_rounds.MAX_REFUSALS, "0.0.1")):
        conn.execute("INSERT INTO cloud_uploads (uuid, revision, refusals, refused_by) VALUES (?, 0, ?, ?)",
                     (uuid, refusals, by))
    conn.close()
    assert cloud_rounds.given_up(db) == {"a"}


def test_the_mode_chooser_wont_sign_in_beside_a_booth_started_elsewhere(tmp_path, monkeypatch):
    from commentator import tray

    found = [[(42, 1)], None, []]
    monkeypatch.setattr(tray, "booth_processes", lambda: found.pop(0))
    signed = []
    monkeypatch.setattr(tray, "sign_in", lambda ui, config: signed.append(1))
    ui = _Ui(picks=[0, 0, 0, 1])
    assert tray.choose_mode(ui, None) == "self"
    assert "already running in another window" in ui.said[0] and "couldn't check" in ui.said[1] and signed == [1]


def test_cancel_once_the_approved_pairing_is_being_kept_is_too_late(tmp_path, monkeypatch):
    from commentator import tray

    monkeypatch.setattr(tray.webbrowser, "open", lambda url: None)
    ui, pressed = _Ui(), []

    def pair(shown, cancelled, **kw):
        shown({"user_code": "C", "fingerprint": "F", "verification_uri_complete": "L"})
        cancel = ui.cancelled_by
        assert cancelled() is False   # (approved: kept from here on)
        pressed.append(cancel())
        return {"name": "x"}
    ui.pairing = lambda text, code, fingerprint, link, cancel: setattr(ui, "cancelled_by", cancel) or (lambda: None)
    assert tray.sign_in(ui, tmp_path / "config.yaml", pair=pair) == {"name": "x"} and pressed == [False]

    def pair_cancelled(shown, cancelled, **kw):
        shown({"user_code": "C", "fingerprint": "F", "verification_uri_complete": "L"})
        pressed.append(ui.cancelled_by())
        assert cancelled() is True
        raise cloud.Cancelled("cancelled")
    assert tray.sign_in(ui, tmp_path / "config.yaml", pair=pair_cancelled) is None and pressed == [False, True]


def test_a_first_start_without_windows_to_ask_in_makes_nothing(tmp_path, monkeypatch):
    from commentator import tray, tray_ui

    home, told = tmp_path / "fresh", []
    monkeypatch.setattr(tray, "single_instance", lambda: True)
    monkeypatch.setattr(tray_ui, "Ui", lambda *a, **kw: types.SimpleNamespace(ok=False))
    monkeypatch.setattr(tray, "fatal", told.append)
    monkeypatch.setattr(tray, "choose_mode", lambda ui, config: pytest.fail("no windows to ask in"))
    _run(monkeypatch, "tray", "--home", str(home))
    assert "couldn't open its window" in told[0] and not home.exists()


def test_signing_out_with_rounds_the_site_turned_down_offers_to_send_them_again(tmp_path, api, monkeypatch):
    from commentator import cloud_rounds
    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True], choices=[0])
    u = _unsent_round(t.cloud)
    db = cloud_rounds.connect(str(t.cloud.db))
    db.execute("INSERT OR REPLACE INTO cloud_uploads (uuid, revision, refusals, refused_by) VALUES (?, 0, ?, ?)",
               (u, cloud_rounds.MAX_REFUSALS, cloud_rounds._version()))
    db.close()
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    text, choices = t.ui.offered[0]
    assert choices == ["Try sending them again", "Sign out anyway", "Cancel"] and "turned down 1 of them" in text
    assert cloud_rounds.given_up(str(t.cloud.db)) == set() and events == ["stop", "start"]
    assert cloud.marker().exists() and not api.revoked and "try sending them again" in t.ui.said[-1]


def test_sending_turned_down_rounds_again_starts_a_booth_that_had_stopped(tmp_path, api, monkeypatch):
    from commentator import cloud_rounds
    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True], choices=[0])
    t.booth.state = "crashed"
    u = _unsent_round(t.cloud)
    db = cloud_rounds.connect(str(t.cloud.db))
    db.execute("INSERT OR REPLACE INTO cloud_uploads (uuid, revision, refusals, refused_by) VALUES (?, 0, ?, ?)",
               (u, cloud_rounds.MAX_REFUSALS, cloud_rounds._version()))
    db.close()
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    assert events == ["stop", "start"]


def test_signing_out_when_the_site_needs_an_update_says_to_update(tmp_path, api, monkeypatch):
    import httpx

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True], choices=[1])
    api.hook = (lambda req: httpx.Response(426, headers={cloud.MIN_VERSION_HEADER: "9.9"}, json={})
                if req.method == "DELETE" else None)
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    text, choices = t.ui.offered[0]
    assert "needs RoundLocker" in text and "Check for updates" in text and choices == ["Sign out anyway", "Cancel"]
    assert cloud.marker().exists() and not api.revoked


def test_signing_out_of_a_pc_the_site_no_longer_accepts_doesnt_offer_to_send_its_rounds(tmp_path, api, monkeypatch):
    from commentator import cloud_rounds
    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True], choices=[1])
    u = _unsent_round(t.cloud)
    db = cloud_rounds.connect(str(t.cloud.db))
    db.execute("INSERT OR REPLACE INTO cloud_uploads (uuid, revision, refusals, refused_by) VALUES (?, 0, ?, ?)",
               (u, cloud_rounds.MAX_REFUSALS, cloud_rounds._version()))
    db.close()
    monkeypatch.setattr(cloud, "inspect", lambda: dataclasses.replace(t.cloud, problem=cloud.REPAIR))
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    text, choices = t.ui.offered[0]
    assert choices == ["Sign out anyway", "Cancel"] and "no longer accepts this PC" in text and "stay on this PC" in text


def test_signing_in_without_its_window_shows_no_code_anywhere(tmp_path):
    from commentator import tray

    ui = _Ui()
    ui.ok = False
    assert tray.sign_in(ui, tmp_path / "config.yaml", pair=lambda **kw: pytest.fail("no window to show it in")) is None
    assert "couldn't open its sign-in window" in ui.said[0]


def test_cancelling_sign_out_to_let_rounds_send_starts_a_booth_that_had_stopped(tmp_path, api, monkeypatch):
    from tests.test_cloud import _unsent_round

    t, events = _paired_tray(api, monkeypatch, tmp_path, asks=[True], choices=[1])
    t.booth.state = "crashed"
    _unsent_round(t.cloud)
    with cloud.running(t.cloud, "tray"):
        assert t._unpair() is False
    assert events == ["stop", "start"] and cloud.marker().exists()


def test_the_stream_cant_start_between_the_look_and_the_restart_to_switch(tmp_path, monkeypatch):
    import threading

    from commentator import live_stream, tray

    started, relaunched = [], []

    class Obs:
        def __init__(self, *a, **kw):
            pass

        def live(self):
            return bool(started)

        def start(self):
            started.append("stream")
    monkeypatch.setattr(live_stream, "Obs", Obs)
    monkeypatch.setattr(tray, "relaunch", lambda home, pid: relaunched.append(list(started)))
    monkeypatch.setattr(tray, "_exit_after", lambda seconds: None)
    looked, go = threading.Event(), threading.Event()
    t = _switching_tray()

    def blocker():   # (nothing on as it looks: the stream's started from the menu meanwhile)
        looked.set()
        go.wait(5)
        return None
    ui = _Ui()
    t.__dict__.update(info=ui.info, error=ui.error, notify=ui.info, _refresh=lambda: None, quit=lambda: None,
                      switching=False, home=tmp_path, launch_home=tmp_path, cloud=None, restart_blocker=blocker,
                      _quit_lock=threading.Lock(), _stop=threading.Event(), _relaunched=False,
                      _turns=threading.RLock(), _live_starting=lambda: "Starting the live stream.",
                      cfg=types.SimpleNamespace(live=types.SimpleNamespace(obs_host="h", obs_port=1, local_keep_days=0),
                                                publish=types.SimpleNamespace(bucket="b")))
    t._start_stream = lambda obs: tray.Tray._start_stream(t, obs)
    switch = threading.Thread(target=tray.Tray.finish_switch, args=(t, "Signed in."))
    switch.start()
    assert looked.wait(5)
    stream = threading.Thread(target=tray.Tray.toggle_live, args=(t,))
    stream.start()
    stream.join(0.2)
    go.set()
    switch.join(5)
    stream.join(5)
    assert relaunched == [[]] and not started   # (never two streams: the old one's and the restarted one's)
    assert tray.STREAM_NOT_STARTED in ui.said


def test_a_restart_that_wont_launch_says_so_plainly(tmp_path, monkeypatch):
    import threading

    from commentator import tray

    def fails(home, pid):
        raise OSError("launch refused")
    monkeypatch.setattr(tray, "relaunch", fails)
    t = _switching_tray()
    ui, quit_ = _Ui(), []
    t.__dict__.update(info=ui.info, error=ui.error, notify=ui.info, _refresh=lambda: None,
                      quit=lambda: quit_.append(1), switching=False, home=tmp_path, launch_home=tmp_path, cloud=None,
                      _quit_lock=threading.Lock(), _stop=threading.Event(), _relaunched=False)
    assert tray.Tray.finish_switch(t, "Signed out of RoundLocker Cloud.") is False
    assert ui.said == ["Signed out of RoundLocker Cloud. RoundLocker couldn't restart itself to switch. Quit "
                       "RoundLocker from the tray menu, then start it again."]
    assert quit_ == [] and not t._relaunched
