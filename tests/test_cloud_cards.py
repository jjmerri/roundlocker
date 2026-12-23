"""The round card on the sim (commentator/cloud_cards.py): a code a player, kept with the round and sent
as its hash; the card or its pill up as a round ends, saying where each player's round went; down when
it should be."""
import asyncio
import hashlib
import json

import pytest

from commentator import cloud, cloud_booth, cloud_cards, cloud_rounds
from commentator.store import Store
from tests.test_cloud import API, FakeAPI, mock_http, paired_cfg
from tests.test_round_record import _hit


@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    fake.claim_cards = True
    mock_http(monkeypatch, fake)
    return fake


def _play(s, name, players=("Ann", "Bob"), start=1):
    u = s.begin_round(name, course="Pebble", players={p: None for p in players})
    for i, p in enumerate(players):
        _hit(s, p, start + i)
    s.db.commit()
    return u


def _end(s, u):
    s.end_round(u, complete=True)
    s.db.commit()


def _cards(cfg, api):
    """The cards' loop for a paired booth, and the windows it put up."""
    up = cloud_booth.Uploads(cfg, cloud.locate())
    windows = []
    return cloud_cards.Cards(cfg.db_path, API, up._cloud, tuple(up.identity[:3]),
                             window=lambda shown, where: windows.append(shown)), windows


def _step(cards, now):
    """One turn of both of the cards' loops."""
    cards.look(now)
    cards.ask(now)


def _send(cfg):
    out = cloud_rounds.drain(cloud.Cloud(cloud.store()), cfg.db_path, settle=0)
    assert not out.waiting
    return out


def _linked(url):
    """The (name, code) pairs a QR's link carries after its `#`, as the site's page reads them."""
    from urllib.parse import parse_qsl

    page, _, rest = url.partition("#")
    assert page == f"{API}/claim/"
    return [(name, code) for code, name in parse_qsl(rest, strict_parsing=True)]


# ---- the codes ---------------------------------------------------------------------------------

def test_a_players_code_is_made_once_and_its_hash_goes_with_the_round(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    u = _play(s, "r1")
    _end(s, u)
    db = cloud_rounds.connect(cfg.db_path)
    codes = cloud_rounds.claim_codes(db, u)
    assert len(codes) == 2 and len(set(codes.values())) == 2
    assert all(len(c) == 22 and c.isascii() for c in codes.values())   # (the cloud's code: 22 base64url characters)
    assert cloud_rounds.claim_codes(db, u) == codes                    # kept: asked again, the same
    db.close()
    assert _send(cfg).sent == [u]
    sent = {sl["slot_id"]: sl["claim_hash"] for sl in api.puts[0][2]["slots"]}
    assert sent == {slot: hashlib.sha256(code.encode()).hexdigest() for slot, code in codes.items()}
    assert not any(code in json.dumps(api.puts[0][2]) for code in codes.values())   # the code itself never goes


def test_a_round_nobody_asked_codes_for_still_goes_with_hashes_and_they_dont_restart_its_quiet(tmp_path, api,
                                                                                                monkeypatch):
    """The uploader makes the codes before it first reads a finished round, so the hashes aren't a
    change it sees later: the round goes at its first quiet, with them."""
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    u = _play(s, "r1")
    _end(s, u)
    clock = [1000.0]
    monkeypatch.setattr(cloud_rounds, "_monotonic", lambda: clock[0])
    pace, cl = cloud_rounds.Pace(), cloud.Cloud(cloud.store())
    cloud_rounds.drain(cl, cfg.db_path, pace)             # first seen over
    clock[0] += cloud_rounds.QUIET_S - 1
    cloud_rounds.drain(cl, cfg.db_path, pace)
    assert api.puts == []                                 # not quiet long enough yet
    clock[0] += 1
    cloud_rounds.drain(cl, cfg.db_path, pace)             # quiet since it was first seen: the codes changed nothing
    assert [p[0] for p in api.puts] == [u]
    db = cloud_rounds.connect(cfg.db_path)
    assert {sl["claim_hash"] for sl in api.puts[0][2]["slots"]} == {
        cloud_rounds.claim_hash(c) for c in cloud_rounds.claim_codes(db, u).values()}
    db.close()


def _read(link):
    """A link's (code, name) pairs, as the site's page reads them."""
    from urllib.parse import parse_qsl

    assert link.count("#") == 1
    return parse_qsl(link.split("#")[1], strict_parsing=True, keep_blank_values=True)


def test_the_one_link_carries_every_players_name_and_code_after_its_hash():
    link = cloud_cards.claim_link("https://shotcast.example/", [("Ann", "a" * 22), ("B&C=#2/é", "b" * 22)])
    assert link.startswith("https://shotcast.example/claim/#")
    assert _read(link) == [("a" * 22, "Ann"), ("b" * 22, "B&C=#2/é")]
    [(_, name)] = _read(cloud_cards.claim_link("https://shotcast.example", [("N" * 200, "c" * 22)]))
    assert name == "N" * cloud_cards.NAME_BYTES   # only enough of a name to pick it by


@pytest.mark.parametrize("api", ["https://app.shotcast.example", "https://" + "venue-bookings." * 3 + "shotcast.example"])
@pytest.mark.parametrize("name", ["Александр Иванович", "山田太郎山田太郎山田太郎山田太郎", "😀" * 16, "A" * 40, "",
                                  "Christopher Alexander Wilson"])
def test_a_full_bay_of_any_names_still_makes_a_code_coarse_enough_to_scan(name, api):
    """Names are measured as the link writes them (an accented letter is six characters there, an
    emoji twelve), and cut further when the link would be too long (a long site address, many
    players): every player's code is always in it, and the code it makes is drawn at four pixels a
    module or more on a 1080p screen, and on a small one."""
    players = [(label, chr(65 + i) * 22) for i, label in enumerate(cloud_cards.labels([name] * cloud_cards.MAX_PLAYERS))]
    link = cloud_cards.claim_link(api, players)
    assert len(link) <= cloud_cards.LINK_BYTES
    assert [code for code, _ in _read(link)] == [code for _, code in players]
    modules = len(cloud_cards.matrix(link))
    for height in (1080, 768, 480):
        side = cloud_cards.code_side(height, modules)
        assert side // (modules + 2 * cloud_cards.QUIET) >= cloud_cards.MODULE_PX and side <= height * 0.9
    shown = [n for _, n in _read(link)]
    assert len(set(shown)) == len(shown) or not any(shown)   # told apart, or left to the page's "Player N"


PAGE_NAME = 64   # what roundlocker-cloud's claim.js shows of a name (its slice)


def _link_names(names):
    got = cloud_cards.labels(names)
    link = cloud_cards.claim_link("https://app.shotcast.example", [(n, chr(97 + i) * 22) for i, n in enumerate(got)])
    return [n for _, n in _read(link)]


def test_every_seat_is_numbered_so_no_two_players_read_the_same():
    assert cloud_cards.labels(["Mike"]) == ["Mike"] and cloud_cards.labels([""]) == ["Player"]   # alone: no number
    assert cloud_cards.labels(["  Ann   Lee ", "Bob\x07"]) == ["Ann Lee (1)", "Bob (2)"]          # tidied
    assert cloud_cards.labels(["山田\u3000太郎", "Ann\tLee"]) == ["山田 太郎 (1)", "Ann Lee (2)"]   # any space is a space
    # No room for any of a name: nothing, and the page says "Player 3".
    assert cloud_cards._in_link("김민수 (3)", 3, 6) == "" and cloud_cards._in_link("Mike (3)", 3, 2) == "Mi (3)"
    assert cloud_cards.labels(["Mike", "Ann", "Mike", " "]) == ["Mike (1)", "Ann (2)", "Mike (3)", "Player (4)"]
    # Whatever was typed, and however much of a name the link has room for, the number tells them apart.
    for names in (["Mike", "Mike", "Mike (2)"], ["Charlie", "Charlie Brown"], ["Jos\u00e9", "Jose\u0301"],
                  ["Christopher Alexander Wilson East", "Christopher Alexander Wilson West"], ["Mike"] * 12):
        shown = _link_names(names)
        assert len(set(shown)) == len(names) and [n.rsplit(" ", 1)[1] for n in shown] == [
            f"({i})" for i in range(1, len(names) + 1)], shown


def test_a_players_name_keeps_its_room_in_the_link_whatever_it_is_written_in():
    """The seat's number isn't counted against the name's room: Korean players are still called by
    their whole names on the phone, where they pick, and a full bay still has names."""
    names = ["김민수", "김민준", "이서연", "박지훈"]
    assert _link_names(names) == [f"{n} ({i})" for i, n in enumerate(names, 1)]
    last = _link_names(["Mike"] * 9 + ["Bartholomew-Maximilian-Featherstonehaugh"])[-1]
    assert last.endswith(" (10)") and len(last) <= PAGE_NAME   # the page shows it whole
    assert _link_names(["Mike"] * 12) == [f"Mike ({i})" for i in range(1, 13)]


def test_a_player_who_joins_as_the_codes_are_made_keeps_the_card_waiting_for_them(tmp_path, api, monkeypatch):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    u = _end(s, _play(s, "r1")) or "r1"
    made = cloud_rounds.claim_codes

    def then_a_slot(db, uuid):
        out = made(db, uuid)
        s.db.execute("INSERT OR IGNORE INTO round_slots (slot_id, round_uuid, name, matched_by) "
                     "VALUES ('late-slot', ?, 'Zed', 'legacy')", (u,))
        s.db.commit()
        return out

    monkeypatch.setattr(cloud_rounds, "claim_codes", then_a_slot)
    with pytest.raises(RuntimeError):
        cards.look(2)
    assert windows == [] and cards.pending == (u, 2)
    monkeypatch.setattr(cloud_rounds, "claim_codes", made)
    _step(cards, 4)
    assert sorted(c.name[:3] for c in windows[0].cards) == ["Ann", "Bob", "Zed"]   # (seat order isn't set here)


def test_a_qr_is_square_differs_by_link_and_stays_scannable_with_a_full_bay():
    a, b = (cloud_cards.matrix(cloud_cards.claim_link("https://shotcast.example", [("Ann", c * 22)])) for c in "AB")
    assert len(a) >= 21 and all(len(row) == len(a) for row in a) and a != b
    full = cloud_cards.claim_link("https://app.shotcast.example", [
        (label, "A1b2C3d4E5f6G7h8I9j0Kl") for label in cloud_cards.labels(["Bartholomew Longname"] * 8)])
    assert len(cloud_cards.matrix(full)) <= 89   # (eight players, numbered: within the largest code drawn)


# ---- when the cards show -----------------------------------------------------------------------

def test_a_bay_that_isnt_a_venues_shows_no_cards_and_is_asked_only_as_a_round_ends(tmp_path, api):
    api.claim_cards = False
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    api.calls.clear()
    _step(cards, 0)
    u = _play(s, "r1")
    _step(cards, 2)
    assert api.calls == []                      # nothing is asked while nothing has ended
    _end(s, u)
    _step(cards, 4)
    asked = lambda: [c[2] for c in api.calls if c[2] != "/api/devices/refresh"]   # noqa: E731
    assert asked() == ["/api/devices/me"] and windows == [] and cards.pending is None
    _step(cards, 500)
    assert asked() == ["/api/devices/me"]
    # The tenant becomes a venue while the booth runs: the next round that ends has cards.
    api.claim_cards = True
    u2 = _play(s, "r2", start=50)
    _step(cards, 502)
    _end(s, u2)
    _step(cards, 504)
    assert [w.uuid for w in windows] == [u2]


def _tenant(cfg):
    db = cloud_rounds.connect(cfg.db_path)
    try:
        return [tuple(r) for r in db.execute("SELECT venue FROM cloud_tenant")]
    finally:
        db.close()


def test_the_clouds_word_on_whether_the_bay_is_a_venues_is_kept_in_its_own_season_file(tmp_path, api):
    """(For cloud_history.forget: a venue's sent rounds go from this PC after their day.)"""
    api.claim_cards = False
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, _ = _cards(cfg, api)
    _step(cards, 0)
    assert _tenant(cfg) == []                   # (nothing said yet: not taken for either)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    assert _tenant(cfg) == [(0,)]
    api.claim_cards = "yes"                     # (an answer that doesn't say: what was kept stands)
    _end(s, _play(s, "r2", start=50))
    _step(cards, 4)
    assert _tenant(cfg) == [(0,)]
    api.claim_cards = True                      # the tenant becomes a venue (r2's card, asked again)
    _step(cards, 4 + cloud_cards.ASK_S)
    assert _tenant(cfg) == [(1,)]
    # A cloud that shows cards at homes too says what kind of place it is.
    api.tenant_kind = "home"
    _end(s, _play(s, "r3", start=90))
    _step(cards, 10 + cloud_cards.ASK_S)
    assert _tenant(cfg) == [(0,)] and cards.shown is not None and not cards.shown.venue
    api.tenant_kind = "venue"
    _end(s, _play(s, "r4", start=130))
    _step(cards, 20 + cloud_cards.ASK_S)
    assert _tenant(cfg) == [(1,)] and cards.shown.venue
    # Never into a season file bound to another pairing.
    with pytest.raises(cloud_rounds.NotThisPairing):
        cloud_rounds.note_tenant(cfg.db_path, ("https://elsewhere.test", "t9", "d9"), False)
    assert _tenant(cfg) == [(1,)]


def test_a_round_that_ends_while_the_cloud_cant_be_asked_gets_its_cards_once_it_can(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    api.minimum = "9.9.9"   # (every call refused)
    u = _play(s, "r1")
    _end(s, u)
    _step(cards, 2)
    api.minimum = None
    _step(cards, 10)
    assert windows == [] and cards.pending == (u, 2)   # asked again only after ASK_S
    _step(cards, 2 + cloud_cards.ASK_S)
    [shown] = windows
    assert shown.uuid == u and shown.since == 2        # (its ten minutes count from when it ended)


def test_cards_never_asked_for_in_time_are_dropped(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    api.minimum = "9.9.9"
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    api.minimum = None
    _step(cards, 2 + cloud_cards.HOLD_S)
    assert windows == [] and cards.pending is None


def test_a_busy_season_file_as_a_round_ends_doesnt_lose_its_cards(tmp_path, api, monkeypatch):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    u = _play(s, "r1")
    _end(s, u)
    real = cloud_cards.cards_for
    monkeypatch.setattr(cloud_cards, "cards_for", lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
    with pytest.raises(RuntimeError):
        cards.look(2)
    assert windows == []
    monkeypatch.setattr(cloud_cards, "cards_for", real)
    _step(cards, 4)
    assert [w.uuid for w in windows] == [u]


def test_a_season_file_that_cant_be_read_takes_the_cards_down(tmp_path, api, monkeypatch):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    [shown] = windows
    monkeypatch.setattr(cloud_cards, "state", lambda db: (_ for _ in ()).throw(RuntimeError("disk I/O error")))
    with pytest.raises(RuntimeError):
        cards.look(4)
    assert shown.down.is_set() and cards.shown is None


def test_a_season_file_that_isnt_the_pairings_shows_no_codes_and_ends_the_loop(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    [shown] = windows
    s.db.execute("UPDATE cloud_pairing SET device_id = 'another'")
    s.db.commit()
    _end(s, _play(s, "r2", start=50))
    asyncio.run(asyncio.wait_for(cards.run(), 5))   # (it ends by itself)
    assert shown.down.is_set() and len(windows) == 1


def test_practice_starting_takes_the_last_groups_cards_down(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    [shown] = windows
    _hit(s, "Zed", 90)   # (no round on: a practice stretch)
    s.db.commit()
    assert s.db.execute("SELECT count(*) FROM round_records WHERE kind = 'practice' AND state = 'in_progress'"
                        ).fetchone()[0] == 1
    _step(cards, 4)
    assert shown.down.is_set() and cards.shown is None


def test_a_cloud_that_doesnt_answer_about_claims_never_keeps_cards_up(tmp_path, api, monkeypatch):
    """Who has claimed is asked apart from the look at the season file: with that asking failing
    (or still waiting on the network), the next round starting still takes the cards down."""
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    [shown] = windows
    api.minimum = "9.9.9"
    cards.ask(10)            # (refused: nothing changes, nothing raised)
    _play(s, "r2", start=50)
    cards.look(12)           # the look alone, with no answer from the cloud
    assert shown.down.is_set()


def test_the_cards_come_down_for_the_next_group_while_the_cloud_is_still_being_asked(tmp_path, api, monkeypatch):
    """With the real loops: the cloud's answer about claims is held, the next round starts, and the
    cards are down before that answer ever comes."""
    import threading

    monkeypatch.setattr(cloud_cards, "LOOK_S", 0.01)
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    asking, release = threading.Event(), threading.Event()

    def held(now):
        if cards.shown is not None:
            asking.set()
            release.wait(10)

    cards.ask = held

    async def go():
        task = asyncio.create_task(cards.run())
        await asyncio.sleep(0.1)
        _end(s, _play(s, "r1"))
        for _ in range(500):
            if windows and asking.is_set():
                break
            await asyncio.sleep(0.01)
        _play(s, "r2", start=50)
        for _ in range(500):
            if windows[0].down.is_set():
                break
            await asyncio.sleep(0.01)
        down = windows[0].down.is_set() and not release.is_set()
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return down

    assert asyncio.run(go())


def test_someone_playing_before_the_cloud_answers_gets_no_cards_of_the_last_group(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    me = cards._wanted

    def slow(now):   # (the next group starts hitting while the cloud is being asked)
        _hit(s, "Zed", 90)
        s.db.commit()
        return me(now)

    cards._wanted = slow
    _step(cards, 2)
    assert windows == [] and cards.pending is None


def test_a_yes_is_kept_for_the_round_and_an_answer_that_doesnt_say_is_asked_again(tmp_path, api, monkeypatch):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    u = _end(s, _play(s, "r1")) or "r1"
    api.claim_cards = "yes"          # (not a yes or a no)
    _step(cards, 2)
    assert windows == [] and cards.pending == (u, 2)
    api.claim_cards = True
    real = cloud_cards.cards_for
    monkeypatch.setattr(cloud_cards, "cards_for", lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
    with pytest.raises(RuntimeError):
        cards.look(2 + cloud_cards.ASK_S)
    monkeypatch.setattr(cloud_cards, "cards_for", real)
    api.calls.clear()
    _step(cards, 4 + cloud_cards.ASK_S)
    assert [w.uuid for w in windows] == [u]
    assert not [c for c in api.calls if c[2] == "/api/devices/me"]   # the yes wasn't asked for twice


def test_a_round_found_over_after_the_file_went_unread_gets_no_cards(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, cloud_cards.STALE_S + 1)   # (no look could read it in between: it ended nobody knows when)
    assert windows == [] and cards.pending is None


def test_the_claims_asking_ending_takes_the_cards_down_with_it(tmp_path, api, monkeypatch):
    monkeypatch.setattr(cloud_cards, "LOOK_S", 0.01)
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)

    def gone(now):
        if cards.shown is not None:
            raise cloud.PairingChanged("this PC's RoundLocker Cloud pairing changed")

    cards.ask = gone

    async def go():
        task = asyncio.create_task(cards.run())
        await asyncio.sleep(0.1)
        _end(s, _play(s, "r1"))
        await asyncio.wait_for(task, 10)   # (it ends by itself)

    asyncio.run(go())
    assert len(windows) == 1 and windows[0].down.is_set()


def test_someone_who_played_and_stopped_before_the_cloud_answered_still_means_no_card(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    me = cards._wanted

    def slow(now):   # (the next group starts a round and gives it up while the cloud is being asked)
        _end(s, _play(s, "r2", start=50))
        return me(now)

    cards._wanted = slow
    _step(cards, 2)
    assert windows == [] and cards.pending is None


def test_a_late_line_of_commentary_isnt_someone_playing_but_their_first_shot_is(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    [shown] = windows
    # A practice record with no shot in it (where a line said after the round was filed).
    row = dict(s.db.execute("SELECT * FROM round_records LIMIT 1").fetchone()) | {
        "uuid": "late", "kind": "practice", "state": "in_progress", "ended_at": None}
    s.db.execute(f"INSERT INTO round_records ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
    s.db.commit()
    _step(cards, 4)
    assert not shown.down.is_set()
    s.db.execute("UPDATE shots SET record_uuid = 'late' WHERE id = (SELECT max(id) FROM shots)")
    s.db.commit()
    _step(cards, 6)
    assert shown.down.is_set()


def test_a_round_found_over_too_late_for_a_card_still_takes_the_last_one_down(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    [shown] = windows
    _end(s, _play(s, "r2", start=50))        # (played and ended while the file went unread)
    _step(cards, 4 + cloud_cards.STALE_S)
    assert shown.down.is_set() and len(windows) == 1


def test_a_round_found_over_too_late_also_cancels_a_card_still_waiting_to_go_up(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    api.minimum = "9.9.9"                    # (the cloud can't be asked: the first round's card waits)
    first = _end(s, _play(s, "r1")) or "r1"
    _step(cards, 2)
    assert cards.pending == (first, 2)
    _end(s, _play(s, "r2", start=50))        # (another group played and finished while the file went unread)
    api.minimum = None
    _step(cards, 4 + cloud_cards.ASK_S)
    assert windows == [] and cards.pending is None


def test_a_late_line_filed_while_the_cloud_is_asked_doesnt_cost_the_round_its_card(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    u = _end(s, _play(s, "r1")) or "r1"
    me = cards._wanted

    def slow(now):   # (a practice record with no shot appears meanwhile: nobody played)
        row = dict(s.db.execute("SELECT * FROM round_records LIMIT 1").fetchone()) | {
            "uuid": "late", "kind": "practice", "state": "in_progress", "ended_at": None}
        s.db.execute(f"INSERT INTO round_records ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                     list(row.values()))
        s.db.commit()
        return me(now)

    cards._wanted = slow
    _step(cards, 2)
    assert [w.uuid for w in windows] == [u]


def test_a_window_that_went_away_by_itself_is_seen_as_down(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    windows[0].gone.set()                    # (as Window._run does on its way out, however it went)
    _step(cards, 4)
    assert cards.shown is None


def test_a_booth_that_is_stopping_puts_no_cards_up(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    _end(s, _play(s, "r1"))
    cards.stopped.set()      # (as run() does on its way out, with a look still in its thread)
    cards.look(2)
    assert windows == [] and cards.shown is None


def test_a_round_over_before_the_booth_started_gets_no_cards_and_one_that_ends_now_does(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    _end(s, _play(s, "old"))
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    assert windows == []
    u = _play(s, "r1", start=50)
    _step(cards, 2)
    assert windows == []                      # in progress: nothing yet
    _end(s, u)
    _step(cards, 4)
    [shown] = windows
    assert shown.uuid == u and sorted(c.name[:3] for c in shown.cards) == ["Ann", "Bob"]
    assert sorted(c.name[3:] for c in shown.cards) == [" (1)", " (2)"]
    db = cloud_rounds.connect(cfg.db_path)
    codes = cloud_rounds.claim_codes(db, u)
    assert sorted(_linked(shown.url)) == sorted((c.name, codes[c.slot_id]) for c in shown.cards)   # one link, both players
    assert sorted(c.code for c in shown.cards) == sorted(codes.values())
    db.close()
    _step(cards, 6)
    assert len(windows) == 1 and not shown.down.is_set()   # still the same cards


def _up(tmp_path, api, players=("Ann", "Bob"), **kw):
    """A paired booth's cards, a round just ended and sent: (cfg, cards, the Shown, the round)."""
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    up = cloud_booth.Uploads(cfg, cloud.locate())
    windows = []
    cards = cloud_cards.Cards(cfg.db_path, API, up._cloud, tuple(up.identity[:3]),
                              window=lambda shown, where: windows.append(shown), **kw)
    _step(cards, 0)
    u = _play(s, "r1", players=players)
    _end(s, u)
    _step(cards, 2)
    [shown] = windows
    return cfg, cards, shown, u


def _rows(shown, now=0):
    return sorted((r.name, r.text) for r in shown.view(now).rows)


def _slots(shown, *players):
    return [next(c.slot_id for c in shown.cards if c.player == p) for p in players]


def test_the_pill_says_its_saving_till_the_cloud_says_then_the_card_opens_for_someone_waiting(tmp_path, api):
    api.statuses = {}
    cfg, cards, shown, u = _up(tmp_path, api)
    assert shown.view(2) == cloud_cards.View(cloud_cards.PILL, pill="Saving your round\u2026")   # (404: not sent)
    shown.open(3)                                                 # (a click: nothing to show yet)
    assert shown.view(3).mode == cloud_cards.PILL
    _send(cfg)
    first, second = _slots(shown, "Ann", "Bob")
    api.statuses = {(u, first): "checking", (u, second): "checking"}
    _step(cards, 2 + cloud_cards.POLL_S)
    assert shown.view(7).pill == "Saving your round\u2026"       # (the cloud is still matching them)
    api.statuses = {(u, second): "waiting"}
    api.claimed[(u, first)] = "Ann R."
    _step(cards, 3)                                               # (asked every POLL_S, not every look)
    assert shown.view(7).mode == cloud_cards.PILL
    _step(cards, 2 + 2 * cloud_cards.POLL_S)
    view = shown.view(12)
    assert (view.mode, view.title, view.qr) == (cloud_cards.CARD, "Keep your round", True)
    assert view.lead == "Scan to add your scorecard and stats to your RoundLocker account."
    assert view.foot == "Free account. Takes a minute. Your phone, not this screen."
    assert _rows(shown) == [("Ann", "\u2713 Saved to Ann R."), ("Bob", "Not saved yet")]
    # The sent body's hashes are the shown codes': what's scanned is what the cloud was told.
    assert {sl["claim_hash"] for sl in api.puts[0][2]["slots"]} == {
        cloud_rounds.claim_hash(code) for _, code in _linked(shown.url)}
    # Bob scans: his row turns, the title says so, and the card closes SAVED_S later.
    api.claimed[(u, second)] = "Bob K."
    del api.statuses[(u, second)]
    _step(cards, 2 + 3 * cloud_cards.POLL_S)
    view = shown.view(17)
    assert (view.title, view.qr, view.done) == ("\u2713 Round saved", False, True)
    assert view.lead == f"Everyone's round is saved. Closing in {int(cloud_cards.SAVED_S)} s."
    assert _rows(shown) == [("Ann", "\u2713 Saved to Ann R."), ("Bob", "\u2713 Saved to Bob K.")]
    _step(cards, 17 + cloud_cards.SAVED_S - 1)
    assert shown.view(31).mode == cloud_cards.CARD
    _step(cards, 17 + cloud_cards.SAVED_S)
    assert shown.view(32).mode == cloud_cards.HIDDEN and cards.shown is shown   # (the tray can bring it back)


def test_everyone_saved_at_once_is_only_a_quiet_pill_that_opens_the_list(tmp_path, api):
    api.statuses = {}
    cfg, cards, shown, u = _up(tmp_path, api, players=("Ann", "Bob", "Cat"))
    _send(cfg)
    for c in shown.cards:
        api.claimed[(u, c.slot_id)] = c.player + " R."
    _step(cards, 2 + cloud_cards.POLL_S)
    assert shown.view(7) == cloud_cards.View(cloud_cards.PILL, done=True, pill="\u2713 Round saved",
                                             pill_note="\u00b7 3 players")
    shown.open(8)
    view = shown.view(8)
    assert (view.title, view.lead, view.qr) == ("\u2713 Round saved",
                                                "Everyone's round is on their RoundLocker account.", False)
    _step(cards, 8 + 10 * cloud_cards.SAVED_S)
    assert shown.view(200).mode == cloud_cards.CARD   # (opened to look at: it stays till closed or minimized)
    shown.minimize()
    _step(cards, 300)
    api.calls.clear()
    _step(cards, 300 + cloud_cards.POLL_S)
    assert not [c for c in api.calls if c[2].endswith("/claims")]   # (a quiet pill is asked less often)
    _step(cards, 300 + cloud_cards.PILL_POLL_S)
    assert [c for c in api.calls if c[2].endswith("/claims")]


def test_wrong_player_shows_the_code_for_whoever_played_as_them(tmp_path, api):
    api.statuses, api.tenant_kind = {}, "home"
    cfg, cards, shown, u = _up(tmp_path, api)
    _send(cfg)
    first, second = _slots(shown, "Ann", "Bob")
    api.claimed[(u, first)] = "Mike R."
    api.claimed[(u, second)] = "Bob K."
    _step(cards, 2 + cloud_cards.POLL_S)
    shown.open(8)
    shown.wrong_player(first, 9)
    shown.open(9)                                     # (the tray's item, with it up: as it was)
    view = shown.view(9)
    assert (view.title, view.qr) == ("Wrong player?", True)
    assert view.lead == "Played as Ann? Scan to put this round on your own account."
    assert view.foot == "Mike R.'s account is told and can undo it. Their other rounds don't change."
    _step(cards, 9 + cloud_cards.SAVED_S + 1)
    assert shown.view(30).title == "Wrong player?"   # (no countdown while it's still Mike's)
    s2 = _two("Ann", "Bob")                           # (judged only once nobody's being checked)
    s2.venue = False
    _say(s2, 1)
    s2.wrong_player("0", 2)
    _say(s2, 3, a="checking")
    _say(s2, 4, a="waiting", b="checking")
    _say(s2, 5)
    assert s2.view(5).title == "Wrong player?" and s2.saved_at is None
    kept = api.rounds.pop(u)                          # (a moment off the cloud, then back as it was)
    shown.asked_at = None
    cards.ask(31)
    assert shown.view(31).pill == "Saving your round\u2026"
    api.rounds[u] = kept
    shown.asked_at = None
    cards.ask(32)
    assert shown.view(32).title == "Wrong player?" and shown.saved_at is None
    api.claimed[(u, first)] = "Ann B."                # the real Ann scanned
    _step(cards, 32 + cloud_cards.POLL_S)
    _step(cards, 40)
    view = shown.view(40)
    assert view.title == "\u2713 Round saved" and view.lead.startswith("Everyone's round is saved. Closing in")
    assert ("Ann", "\u2713 Saved to Ann B.") in _rows(shown)
    shown.wrong_player(second, 41)
    shown.minimize()                                  # (put away with nobody moved: no "saved" countdown)
    _step(cards, 41 + 2 * cloud_cards.SAVED_S)
    assert shown.view(80).pill == "\u2713 Round saved" and shown.saved_at is None
    shown.open(81)
    shown.wrong_player("nobody", 82)                  # (only a saved row has it)
    assert shown.view(82).title == "\u2713 Round saved"


def test_minimized_or_after_ten_minutes_the_pill_names_who_is_waiting_and_a_click_brings_it_back(tmp_path, api):
    api.statuses = {}
    cfg, cards, shown, u = _up(tmp_path, api, players=("Ann", "Tyler", "Tyler\u00a0"))
    _send(cfg)
    [first] = _slots(shown, "Ann")
    api.claimed[(u, first)] = "Ann R."
    _step(cards, 2 + cloud_cards.POLL_S)
    assert shown.view(7).mode == cloud_cards.CARD
    tylers = [c.name for c in shown.cards if c.player == "Tyler"]   # ("Tyler (2)": the seat's label)
    assert [n for n, _ in _rows(shown)] == ["Ann", *sorted(tylers)]   # (two read the same: their seats)
    _step(cards, 7 + cloud_cards.SHOW_S - 1)
    assert shown.view(7 + cloud_cards.SHOW_S - 1).mode == cloud_cards.CARD
    _step(cards, 7 + cloud_cards.SHOW_S)
    assert shown.view(7 + cloud_cards.SHOW_S) == cloud_cards.View(
        cloud_cards.PILL, pill="Keep your round", pill_note="\u00b7 " + ", ".join(tylers), pill_qr=True)
    shown.open(700)
    assert shown.view(700).mode == cloud_cards.CARD
    shown.minimize()
    assert shown.view(701).pill == "Keep your round" and not shown.down.is_set()
    # The Tylers scan with the card minimized: the pill says it's saved, then goes too.
    for c in shown.cards:
        api.claimed[(u, c.slot_id)] = "Someone"
    _step(cards, 710)
    assert shown.view(710).pill == "\u2713 Round saved" and shown.saved_at == 710
    shown.open(712)                              # (opened and minimized again: the same 15 s)
    assert shown.view(712).lead == f"Everyone's round is saved. Closing in {int(cloud_cards.SAVED_S) - 2} s."
    shown.minimize()
    _step(cards, 710 + cloud_cards.SAVED_S)
    assert shown.view(726).mode == cloud_cards.HIDDEN


def test_closed_it_hides_till_the_tray_asks_for_it_and_the_tray_can_tell_theres_one(tmp_path, api):
    api.statuses = {}
    card_file, ask_file = tmp_path / "round-card", tmp_path / "round-card-show"
    cfg, cards, shown, u = _up(tmp_path, api, card_file=str(card_file), ask_file=str(ask_file))
    assert card_file.read_text() == u
    _send(cfg)
    _step(cards, 2 + cloud_cards.POLL_S)
    shown.close()
    assert shown.view(8).mode == cloud_cards.HIDDEN
    api.calls.clear()
    _step(cards, 100)
    assert not [c for c in api.calls if c[2].endswith("/claims")]   # (nothing is asked while it's hidden)
    ask_file.touch()
    _step(cards, 102)
    assert not ask_file.exists() and shown.view(102).mode == cloud_cards.CARD
    assert [c for c in api.calls if c[2].endswith("/claims")]       # (asked at once)
    api.rounds.pop(u)                                                # (the round taken off the cloud: no code)
    _step(cards, 102 + cloud_cards.POLL_S)
    assert shown.view(108).pill == "Saving your round\u2026"
    shown.close()
    ask_file.touch()                                                 # (asked for as the next group starts)
    _play(Store(cfg.db_path), "r2", start=50)                        # the next group: gone for good
    _step(cards, 104)
    assert shown.down.is_set() and cards.shown is None and not card_file.exists()
    assert shown.view(104).mode == cloud_cards.HIDDEN and not ask_file.exists()
    ask_file.touch()
    _step(cards, 106)
    assert not ask_file.exists() and cards.shown is None


@pytest.mark.parametrize("kind, life", [("venue", 1800), ("home", 86400)])
def test_the_card_goes_when_its_codes_stop_working(tmp_path, api, kind, life):
    api.tenant_kind, api.statuses = kind, {}
    cfg, cards, shown, u = _up(tmp_path, api)
    assert shown.venue == (kind == "venue")
    _send(cfg)
    _step(cards, 10)
    assert (shown.missing_at, shown.answered_at) == (2, 10)   # (it got there after the 404 as the card went up)
    _step(cards, 2 + life - 1)
    assert not shown.down.is_set()
    _step(cards, 2 + life)
    assert shown.down.is_set() and cards.shown is None


def test_a_codes_time_counts_from_the_last_answer_that_didnt_have_the_round(tmp_path, api, monkeypatch):
    api.statuses = {}
    cfg, cards, shown, u = _up(tmp_path, api)
    _step(cards, 10)
    assert shown.missing_at == 10                 # (404: not sent yet)
    _send(cfg)
    api.minimum = "9.9.9"                         # (the cloud can't be asked for a while)
    _step(cards, 600)
    api.minimum = None
    _step(cards, 1200)
    assert shown.answered_at == 1200 and shown.missing_at == 10
    _step(cards, 10 + 1800)
    assert shown.down.is_set()
    # The first answer with the round comes only once its codes have stopped working: no card at all.
    api.minimum = "9.9.9"
    s = Store(cfg.db_path)
    u2 = _play(s, "r2", start=50)
    _step(cards, 2000)
    _end(s, u2)
    api.minimum = None
    _step(cards, 2002)
    shown = cards.shown
    assert shown.uuid == u2 and shown.missing_at == 2002
    _send(cfg)
    api.minimum = "9.9.9"
    _step(cards, 2100)
    api.minimum = None
    shown.asked_at = None
    cards.ask(2002 + 1800)
    assert shown.down.is_set() and shown.answered_at is None and cards.shown is None


def test_with_no_answer_before_it_a_codes_time_counts_from_when_this_pc_sent_the_round(tmp_path, api):
    api.statuses = {}
    cfg, cards, shown, u = _up(tmp_path, api)
    shown.missing_at = None                       # (as if the cloud couldn't be asked till now)
    _send(cfg)
    api.minimum = "9.9.9"
    _step(cards, 4)
    assert shown.sent_at == 4 and shown.answered_at is None
    _step(cards, 4 + 1800 - 1)
    assert not shown.down.is_set()
    _step(cards, 4 + 1800)                        # (still no answer 30 minutes on: its codes have stopped)
    assert shown.down.is_set() and shown.answered_at is None


def test_a_round_that_never_reaches_the_cloud_takes_its_pill_down_after_a_day(tmp_path, api):
    cfg, cards, shown, u = _up(tmp_path, api)
    _step(cards, 2 + cloud_cards.HOLD_S - 1)
    assert not shown.down.is_set() and shown.view(0).pill == "Saving your round\u2026"
    _step(cards, 2 + cloud_cards.HOLD_S)
    assert shown.down.is_set()


def test_with_the_cloud_out_of_reach_the_last_yes_still_puts_the_pill_up(tmp_path, api):
    cfg, cards, shown, u = _up(tmp_path, api)
    s = Store(cfg.db_path)
    api.minimum = "9.9.9"   # (every call refused)
    u2 = _play(s, "r2", start=50)
    _step(cards, 10 + cloud_cards.ASK_S)
    _end(s, u2)
    _step(cards, 12 + cloud_cards.ASK_S)
    assert cards.shown is not None and cards.shown.uuid == u2
    assert cards.shown.view(0).pill == "Saving your round\u2026"


@pytest.mark.parametrize("why", ["closed", "next round"])
def test_the_card_comes_down_when_the_window_goes_or_a_round_is_played_again(tmp_path, api, why):
    cfg, cards, shown, u = _up(tmp_path, api)
    if why == "closed":
        shown.gone.set()
    else:
        _play(Store(cfg.db_path), "r2", start=50)
    _step(cards, 4)
    assert shown.down.is_set() and cards.shown is None
    api.calls.clear()
    _step(cards, 104)
    assert not [c for c in api.calls if c[2].endswith("/claims")]   # nothing more is asked about it


def test_the_next_rounds_card_replaces_the_last(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    first = _play(s, "r1")
    _end(s, first)
    _step(cards, 2)
    second = _play(s, "r2", players=("Cat",), start=50)
    _step(cards, 4)
    _end(s, second)
    _step(cards, 6)
    assert [w.uuid for w in windows] == [first, second] and windows[0].down.is_set()
    assert [c.name for c in windows[1].cards] == ["Cat"] and not windows[1].down.is_set()


def test_what_the_cloud_says_is_only_taken_as_a_status_and_a_short_name():
    def shown():
        return cloud_cards.Shown("u", [cloud_cards.Card("a", "Ann", "x", "Ann"),
                                       cloud_cards.Card("b", "Bob", "y", "Bob")], 0, venue=False)
    s = shown()
    for junk in (None, {"a": 1}, "a"):
        cloud_cards.apply(s, junk, 1)
    assert s.answered_at is None and s.view(1).pill == "Saving your round\u2026"
    cloud_cards.apply(s, [{"slot_id": "a", "status": "saved", "saved_to": "N" * 500, "claimed": True, "name": "X"},
                          {"slot_id": "b", "status": "sold", "claimed": "yes"}], 1)
    assert [(c.status, c.saved_to) for c in s.cards] == [("saved", "N" * 40), ("waiting", None)]
    assert s.view(1).rows[0].text == "\u2713 Saved to " + "N" * 19 + "\u2026"   # (cut to fit the card)
    assert [r.fixable for r in s.view(1).rows] == [True, False]
    cloud_cards.apply(s, [{"slot_id": "a", "status": "saved", "saved_to": " Mi\ud800ke\x00 R.\n"},
                          {"slot_id": "b", "status": "saved", "saved_to": None}], 2)
    assert [(c.status, c.saved_to) for c in s.cards] == [("saved", "Mike R."), ("saved", None)]
    # Wrong player? only for a round the cloud saved itself and hasn't moved since: Ann's went to another
    # account, Bob's was saved by scanning his code (a code works once).
    assert [r.fixable for r in (s.open(2) or s.view(2)).rows] == [False, False]
    s.wrong_player("b", 2)
    assert s.view(2).title == "\u2713 Round saved"
    assert ("Bob", "\u2713 Saved") in _rows(s)
    cloud_cards.apply(s, [{"slot_id": "a", "status": "waiting", "saved_to": "Mike R."}], 3)
    assert [(c.status, c.saved_to) for c in s.cards] == [("waiting", None), ("waiting", None)]   # (b left out)
    # An older cloud: only `claimed` and `name`.
    s = shown()
    cloud_cards.apply(s, [{"slot_id": "a", "claimed": True, "name": "Ann R."}, {"slot_id": "b", "claimed": False}], 1)
    assert [(c.status, c.saved_to) for c in s.cards] == [("saved", "Ann R."), ("waiting", None)]
    assert s.view(1).mode == cloud_cards.CARD
    assert not any(r.fixable for r in s.view(1).rows)   # (its codes work once: no Wrong player?)
    s.wrong_player("a", 2)
    assert s.view(2).title == "Keep your round"
    s = shown()
    cloud_cards.apply(s, [{"slot_id": "a", "claimed": True, "name": 7}, {"slot_id": "b", "claimed": True}], 1)
    assert [(c.status, c.saved_to) for c in s.cards] == [("saved", None), ("saved", None)]
    assert s.view(1).pill_note == "\u00b7 2 players"
    s = cloud_cards.Shown("u", [cloud_cards.Card("a", "Ann", "x", "Ann")], 0)
    cloud_cards.apply(s, [{"slot_id": "a", "status": "saved", "saved_to": "Ann R."}], 1)
    assert s.view(1).pill_note == "\u00b7 1 player"


def _two(*names):
    return cloud_cards.Shown("u", [cloud_cards.Card(str(i), label, "x", n) for i, (label, n) in
                                   enumerate(zip(cloud_cards.labels(list(names)), names))], 0)


def _say(shown, now, **statuses):
    cloud_cards.apply(shown, [{"slot_id": slot, "status": st, "saved_to": "Mike R." if st == "saved" else None}
                              for slot, st in (("0", statuses.get("a", "saved")), ("1", statuses.get("b", "saved")))],
                      now)


def test_a_player_the_cloud_is_checking_again_takes_the_code_off_till_it_has_said():
    s = _two("Ann", "Bob")
    _say(s, 1, b="waiting")
    assert s.view(1).qr
    _say(s, 2, b="checking")
    assert s.view(2) == cloud_cards.View(cloud_cards.PILL, pill="Saving your round\u2026")
    s.open(3)                                    # (the pill clicked meanwhile)
    _say(s, 4, b="waiting")
    assert s.view(4).mode == cloud_cards.CARD and s.view(4).qr


def test_everyone_saved_just_before_ten_minutes_still_gets_its_closing_line():
    s = _two("Ann", "Bob")
    _say(s, 1, b="waiting")
    _say(s, cloud_cards.SHOW_S - 5)
    s.settle(cloud_cards.SHOW_S + 6)
    assert s.view(cloud_cards.SHOW_S + 6).lead.startswith("Everyone's round is saved. Closing in")
    s.settle(cloud_cards.SHOW_S + 10)
    assert s.view(cloud_cards.SHOW_S + 10).mode == cloud_cards.HIDDEN


def test_a_slow_answer_doesnt_eat_the_closing_line(tmp_path, api, monkeypatch):
    api.statuses = {}
    cfg, cards, shown, u = _up(tmp_path, api)
    _send(cfg)
    api.statuses = {(u, c.slot_id): "waiting" for c in shown.cards[1:]}
    _step(cards, 10)
    api.statuses = {}
    for c in shown.cards:
        api.claimed[(u, c.slot_id)] = "Someone"
    clock = iter([100.0, 125.0])   # (the answer took 25 s)
    monkeypatch.setattr(cloud_cards, "_monotonic", lambda: next(clock))
    cards.ask(20)
    assert shown.saved_at == 45 and shown.view(46).mode == cloud_cards.CARD


def test_long_names_that_read_the_same_once_cut_keep_their_seats():
    s = _two("A" * 30, "A" * 25)
    _say(s, 1, a="waiting", b="waiting")
    assert [r.name for r in s.view(1).rows] == ["A" * 15 + "\u2026 (1)", "A" * 15 + "\u2026 (2)"]
    s = _two("Ann", "Bob")
    _say(s, 1, a="waiting", b="waiting")
    assert [r.name for r in s.view(1).rows] == ["Ann", "Bob"]
    names = ["Mike", "Mike", "Mike (2)"]   # (a name that reads as another's seat: every row its seat)
    s = cloud_cards.Shown("u", [cloud_cards.Card(str(i), label, "x", n) for i, (label, n) in
                                enumerate(zip(cloud_cards.labels(names), names))], 0)
    assert [r.name for r in s.view(0).rows] == []   # (nothing said yet: the pill)
    cloud_cards.apply(s, [{"slot_id": str(i), "status": "waiting"} for i in range(3)], 1)
    assert [r.name for r in s.view(1).rows] == ["Mike (1)", "Mike (2)", "Mike (2) (3)"]
    s = _two("Jos\u00e9", "Jose\u0301")   # (the same é, written two ways)
    _say(s, 1, a="waiting", b="waiting")
    assert [r.name for r in s.view(1).rows] == ["Jos\u00e9 (1)", "Jose\u0301 (2)"]


def test_an_older_cloud_that_shows_cards_only_at_venues_still_gets_its_card(tmp_path, api):
    cfg, cards, shown, u = _up(tmp_path, api)   # (no status, no tenant_kind: as clouds were)
    assert shown.venue
    _send(cfg)
    api.claimed[(u, _slots(shown, "Ann")[0])] = "Ann R."
    _step(cards, 2 + cloud_cards.POLL_S)
    assert shown.view(7).mode == cloud_cards.CARD
    assert _rows(shown) == [("Ann", "\u2713 Saved to Ann R."), ("Bob", "Not saved yet")]


# ---- with the booth ----------------------------------------------------------------------------

def test_the_cards_loop_runs_beside_the_upload_loop_and_ends_with_it(tmp_path, api, monkeypatch):
    monkeypatch.setattr(cloud_booth, "DRAIN_S", 0.01)
    monkeypatch.setattr(cloud_cards, "LOOK_S", 0.01)
    monkeypatch.setattr(cloud_rounds, "CEILING_S", 0.0)
    windows = []
    monkeypatch.setattr(cloud_cards, "Window", lambda shown, where: type("W", (), {
        "show": lambda self: windows.append((shown, where))})())
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    where = lambda: (0, 0, 1920, 1080)   # noqa: E731

    async def go():
        task = cloud_booth.start(cfg, cloud.locate(), where=where)
        await asyncio.sleep(0.1)          # (its first look: nothing over yet)
        u = _play(s, "r1")
        _end(s, u)
        for _ in range(500):
            if windows and u in api.rounds:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return u

    u = asyncio.run(go())
    [(shown, got)] = windows
    assert shown.uuid == u and got is where and u in api.rounds
    assert shown.down.is_set()   # the booth stopping takes them down


def test_a_round_sent_while_the_cloud_cant_say_whether_cards_show_gets_none_once_its_codes_stopped(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    wanted, cards._wanted = cards._wanted, lambda now: None   # (the cloud can't say whether this bay shows cards)
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    _send(cfg)                               # (yet the round gets there)
    _step(cards, 4)
    assert cards.sent_at == 4 and windows == []
    cards._wanted = wanted
    _step(cards, 4 + 1800)
    assert windows == [] and cards.pending is None


def test_with_no_answer_yet_a_venues_bay_still_shows_its_first_round_saving(tmp_path, api):
    cfg = paired_cfg(tmp_path, api)
    s = Store(cfg.db_path)
    cards, windows = _cards(cfg, api)
    _step(cards, 0)
    api.minimum = "9.9.9"
    _end(s, _play(s, "r1"))
    _step(cards, 2)
    assert windows == []                     # (nothing said of this bay yet)
    cloud_rounds.note_tenant(cfg.db_path, cards.key, True)   # (as a run before this one heard)
    _step(cards, 4)
    [shown] = windows
    assert shown.venue and shown.view(4).pill == "Saving your round\u2026"


def test_names_the_phone_cuts_alike_get_their_seats_on_the_card_too():
    names = ["\uae40\ubbfc\uc218\uc120\uc0dd" * 4, "\uae40\ubbfc\uc218\uc120\uc218" * 4]   # (alike once cut to fit the QR)
    cards = [cloud_cards.Card(str(i), label, f"c{i}", n)
             for i, (label, n) in enumerate(zip(cloud_cards.labels(names), names))]
    url = cloud_cards.claim_link(API, [(c.name, c.code) for c in cards])
    phone = [n for n, _ in _linked(url)]
    assert len({n.rsplit(" (", 1)[0] for n in phone}) == 1
    s = cloud_cards.Shown("u", cards, 0, url)
    cloud_cards.apply(s, [{"slot_id": "0", "status": "waiting"}, {"slot_id": "1", "status": "waiting"}], 1)
    assert [r.name[-4:] for r in s.view(1).rows] == [" (1)", " (2)"]
    s = _two("Ann", "Bob")
    s.url = cloud_cards.claim_link(API, [(c.name, c.code) for c in s.cards])
    _say(s, 1, b="waiting")
    assert [r.name for r in s.view(1).rows] == ["Ann", "Bob"]   # (the phone tells them apart: no numbers)


def test_the_card_asked_for_while_the_cloud_checks_again_opens_once_it_has_said():
    s = _two("Ann", "Bob")
    _say(s, 1, b="waiting")
    s.close()
    _say(s, 2, b="checking")
    s.open(3)                                     # (the tray's "Show last round's card")
    assert s.view(3).pill == "Saving your round\u2026"
    _say(s, 4, b="waiting")
    assert s.view(4).mode == cloud_cards.CARD


def test_a_round_moved_by_wrong_player_cant_be_moved_again():
    s = _two("Ann", "Bob")
    s.venue = False
    _say(s, 1)
    s.open(1)
    s.wrong_player("0", 2)
    cloud_cards.apply(s, [{"slot_id": "0", "status": "saved", "saved_to": "Tyler B."},
                          {"slot_id": "1", "status": "saved", "saved_to": "Mike R."}], 3)
    assert [r.fixable for r in s.view(3).rows] == [False, True] and s.view(3).title == "\u2713 Round saved"
    s.wrong_player("0", 4)
    assert s.view(4).title == "\u2713 Round saved"


def _resume(s, u):
    s.db.execute("UPDATE round_records SET state = 'in_progress', ended_at = NULL WHERE uuid = ?", (u,))
    s.db.commit()


def test_a_round_resumed_after_it_was_sent_gets_no_card_again(tmp_path, api):
    cfg, cards, shown, u = _up(tmp_path, api)
    _send(cfg)
    _step(cards, 4)
    s = Store(cfg.db_path)
    _resume(s, u)
    _step(cards, 6)
    assert shown.down.is_set()
    _end(s, u)
    _step(cards, 8)
    assert cards.shown is None and cards.pending is None   # (its codes' time ran from then; anyone added isn't up)


def test_a_cloud_that_keeps_saying_it_hasnt_the_round_doesnt_keep_a_sent_rounds_codes_up(tmp_path, api):
    api.tenant_kind, api.statuses = "venue", {}
    cfg, cards, shown, u = _up(tmp_path, api)
    _send(cfg)
    kept = api.rounds.pop(u)                      # (the cloud says 404 though the PC saw it sent)
    _step(cards, 4)
    assert shown.sent_at == 4
    for t in range(4 + int(cloud_cards.POLL_S), 4 + 1800, 300):
        shown.asked_at = None
        _step(cards, t)
    assert not shown.down.is_set() and shown.missing_at > 4
    _step(cards, 4 + 1800)
    assert shown.down.is_set()
    api.rounds[u] = kept


def test_clicking_the_first_saving_pill_doesnt_open_the_card_for_a_group_all_saved():
    s = _two("Ann", "Bob")
    s.open(0)
    _say(s, 1)
    assert s.view(1).pill == "\u2713 Round saved"


def test_a_venues_saved_rounds_have_no_wrong_player():
    s = _two("Ann", "Bob")                        # (a venue's: claimed or linked by its staff, never matched)
    _say(s, 1, b="waiting")
    assert not any(r.fixable for r in s.view(1).rows)
    s.wrong_player("0", 2)
    assert s.view(2).title == "Keep your round"
