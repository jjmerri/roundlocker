"""The round card on the sim (roundlocker-cloud's docs/dev/claims.md): as a round ends, each player's
round is saved to their RoundLocker account, and a small window over GSPro says where each went. A
player nobody recognized scans one QR code with their phone, picks which player they were, and the
round is added to their account. Only where the cloud says the bay shows it (`claim_cards` in its
answer about this PC: a home's sims and a venue's bays), and only while the booth runs paired
(cloud_booth starts it). Whether the bay is a venue's (`tenant_kind`; an older cloud that doesn't say
shows cards only at a venue) is kept in the season file (cloud_rounds.note_tenant): at a venue,
cloud_history.forget drops a sent round from this PC once its day is over.

Each player has a code of their own, made on this PC and kept with the round
(cloud_rounds.claim_codes); the round's upload carries each code's hash, never the code. The one QR
is a link to the site's "which player are you?" page with every player's name and code after its
`#` (claim_link): that part of an address stays on the phone, so the names and codes reach the
cloud only when a player picks theirs.

What shows (Shown, View; players never read "claim"): as the round ends, a pill, "Saving your
round…", while the cloud is asked where each player's round went (`GET
/api/devices/rounds/{id}/claims`: each slot `saved` to an account, `waiting`, or still `checking`; 404
till the round arrives, so with the PC offline the pill stays). Once it says, the card opens only if
someone's round isn't saved: "Keep your round", a row for each player ("✓ Saved to Mike R." with a
small "Wrong player?", or "Not saved yet") and the QR. Everyone saved: only a quiet "✓ Round saved · 3
players" pill, which opens the list. "Wrong player?" shows the QR for whoever played as that player
(only at a home, on a row saved when the cloud first said, i.e. matched by name, not scanned; and not
from an older cloud, which says only `claimed` and `name`: a code works once).
Rows turn as players scan; once everyone's saved the title says so and the card closes SAVED_S later.
– (or SHOW_S) shrinks the card to the pill, which names only who's still waiting ("Keep your round ·
Tyler"); a click brings the card back. ✕ hides both; the tray's "Show last round's card" brings it
back (card_file, ask_file).

It comes down for good when anyone plays again (a round or practice), when the codes stop working
(CODE_S, counted from the cloud's last answer without the round, else from when it was sent: Shown.code_from), after HOLD_S if the round never
reached the cloud, or when the season file can't be read (what the bay is doing can't be told). A
round that was already over when the booth started gets none: it can be found on the website.

The window is small and sits at the bottom right, over GSPro's minimap, so the scorecard GSPro
shows as a round ends stays readable; it can be dragged anywhere, and the next round's comes up where
the last was left. It is the booth's own (popup.py's kind): it never takes focus from GSPro and is kept out of
screen capture, so the code isn't in the stream or the booth's own screen reads. It's drawn only
once Windows confirms that; where it can't, the card says so in place of the code. Every wait is
counted in elapsed seconds.
"""
from __future__ import annotations

import asyncio
import gc
import logging
import math
import os
import re
import sys
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from time import monotonic as _monotonic
from typing import Any
from urllib.parse import quote, unquote

from . import cloud, cloud_rounds

log = logging.getLogger(__name__)

LOOK_S = 2.0        # how often the season file is looked at for a round that has just ended
POLL_S = 5.0        # how often the cloud is asked where the round went, while the card shows or it's saving
PILL_POLL_S = 30.0  # ...and while only the pill shows, once it has said
ASK_S = 60.0        # how long till the cloud is asked again whether this bay shows cards, after no answer
SHOW_S = 600.0      # how long the card shows before it shrinks to the pill
SAVED_S = 15.0      # how long it stays once everyone's round is saved
CODE_S = {"venue": 1800.0, "home": 86400.0}   # how long a code works after its round reaches the cloud
HOLD_S = 86400.0    # the longest a card waits for its round to reach the cloud
STALE_S = 30.0      # a round found over after the season file went unread this long gets no card
MAX_PLAYERS = 12    # (more than that: the first ones by seat. The QR would be too fine to scan.)
NAME_BYTES = 36     # how much of a player's name goes in the link, as it's written there (percent-encoded:
                    # a letter outside English is 6 to 12 there, so this is four Korean syllables, six Cyrillic letters)
NAME_CUTS = (NAME_BYTES, 24, 16, 10, 6)   # tried in turn, till the link fits; then no names at all
LINK_BYTES = 550    # the longest link a QR is drawn for: an 89-module code at most
STATUS_CHARS = 44   # how much of the waiting players' names the pill lists
MODULE_PX = 4       # the finest a QR's modules are drawn (the code is made bigger on a small screen to keep it)


def labels(names: list[str]) -> list[str]:
    """What each player is called on the card and on the phone, in seat order: their name ("Player"
    for none) and, with more than one player, their seat's number: "Mike (1)", "Ann (2)",
    "Mike (3)". Every seat is numbered so that no two players ever read the same, whatever they
    typed and however much of a name the link has room for."""
    shown = [" ".join("".join(ch if ch.isprintable() else " " for ch in n).split()) or "Player" for n in names]
    return [f"{name} ({i})" for i, name in enumerate(shown, 1)] if len(shown) > 1 else shown


def _in_link(label: str, seat: int | None, most: int) -> str:
    """A label cut for the link: as much of its name as takes `most` characters once
    percent-encoded, and the seat number after it whole (it isn't counted against the name's room:
    the name is what a player knows themselves by)."""
    tail = f" ({seat})" if seat and label.endswith(f" ({seat})") else ""
    name = label.removesuffix(tail)
    while len(quote(name, safe="")) > most:
        name = name[:-1]
    return name + tail if name else ""   # (no room for any of it: the page says "Player 3")


def claim_link(api: str, players: list[tuple[str, str]]) -> str:
    """What the QR opens: the site's "which player are you?" page, with each player's (label, code)
    after the `#` as `<code>=<name>&...`. A browser keeps that part to itself, so the page (the
    cloud's claim.js) reads it on the phone and links each name to `/claim/<code>`. Names are cut,
    more for more players, so the link stays short enough to scan (LINK_BYTES); with no room for
    any, the codes go alone and the page calls them "Player 1", "Player 2"."""
    base = f"{api.rstrip('/')}/claim/#"
    seats = range(1, len(players) + 1) if len(players) > 1 else [None]
    for most in (*NAME_CUTS, 0):
        link = base + "&".join(f"{code}={quote(_in_link(name, seat, most), safe='()')}" if most else f"{code}="
                               for (name, code), seat in zip(players, seats))
        if len(link) <= LINK_BYTES:
            break
    return link


def code_side(screen_height: int, modules: int) -> int:
    """How many pixels across the QR's square is drawn: about a fifth of the screen's height (small
    enough to sit in a corner, clear of GSPro's scorecard), and more if that's what it takes for
    MODULE_PX a module (its light border counted)."""
    return min(max(round(screen_height * 0.2), MODULE_PX * (modules + 2 * QUIET)), round(screen_height * 0.9))


def matrix(text: str) -> list[list[bool]]:
    """A QR code for `text`, as rows of dark (True) and light modules, without its quiet border."""
    import segno

    return [[bool(cell) for cell in row] for row in segno.make(text, error="m", micro=False).matrix]




SAVED, WAITING, CHECKING = "saved", "waiting", "checking"   # a player's round, as the cloud says
CARD, PILL, HIDDEN = "card", "pill", "hidden"                # what's on the screen


@dataclass
class Card:
    slot_id: str
    name: str                    # the player's label, as the link carries it ("Mike (1)": labels)
    code: str
    player: str = ""             # their name alone, for the card's row
    status: str = CHECKING       # as the cloud last said
    saved_to: str | None = None  # the short name of the account it's saved to ("Mike R."), as the cloud gives it
    matched: bool = False        # saved when the cloud first said (recognized, not scanned): Wrong player? can move it
    matched_to: str | None = None  # to whom (once it's moved, by scanning, it can't be moved again)


@dataclass(frozen=True)
class Row:
    slot_id: str
    name: str
    text: str
    status: str
    fixable: bool = False        # "Wrong player?" under it


@dataclass(frozen=True)
class View:
    """What the window draws: the card, the pill, or nothing."""
    mode: str
    title: str = ""
    lead: str = ""
    qr: bool = False
    rows: tuple[Row, ...] = ()
    foot: str = ""
    done: bool = False           # everyone's round is saved
    pill: str = ""
    pill_note: str = ""
    pill_qr: bool = False        # the pill's QR icon: someone can still scan


def _cut(name: str, most: int = 20) -> str:
    return name if len(name) <= most else name[:most - 1].rstrip() + "\u2026"


def _phone_alike(url: str, n: int) -> list[bool]:
    """For each of `n` players, whether the phone's page (claim_link's names, cut to fit the QR) leaves
    them unnamed or reading the same as another but for their seat's number."""
    names = [unquote(p.partition("=")[2]) for p in url.partition("#")[2].split("&") if p]
    keys = [unicodedata.normalize("NFKC", re.sub(r" \(\d+\)$", "", m)).casefold() for m in names]
    if len(keys) != n:
        return [False] * n
    return [not k or keys.count(k) > 1 for k in keys]


def _row_names(cards: list[Card], url: str = "") -> list[str]:
    """What each row calls its player: their name, or with their seat's number where two read the same
    (as cut to fit: the number is kept whole), here or on the phone."""
    plain = [c.player or c.name for c in cards]

    def named(c: Card, n: str) -> str:
        seat = re.search(r" \(\d+\)$", c.name)
        return _cut(n, 20 - len(seat.group())) + seat.group() if seat else _cut(n)

    def key(n: str) -> str:   # (how it reads: "José" however its é is written)
        return unicodedata.normalize("NFKC", n).casefold()

    keys = [key(_cut(n)) for n in plain]
    phone = _phone_alike(url, len(cards)) if url else [False] * len(cards)
    out = [named(c, n) if keys.count(k) > 1 or p else _cut(n) for c, n, k, p in zip(cards, plain, keys, phone)]
    if len({key(n) for n in out}) < len(out):   # (a name that reads as another's seat: "Mike (2)")
        out = [named(c, n) for c, n in zip(cards, plain)]
    return out


def _listed(names: list[str]) -> str:
    """As many of the names as fit the pill (STATUS_CHARS), then "…"."""
    out: list[str] = []
    for n in names:
        if out and len(", ".join([*out, n])) > STATUS_CHARS:
            return ", ".join(out) + ", \u2026"
        out.append(n)
    return ", ".join(out)


@dataclass
class Shown:
    """The last round's card: what the window draws from, until the next round or practice. `lock`
    guards everything below `url` (the booth's loop and the window's thread both change it).

    `mode`: the card, the pill (it starts as one: "Saving your round…"), or hidden (✕). The card opens
    by itself once, when the cloud first says where every player's round went and someone's isn't saved
    (`decided`). `waited`: someone was waiting while the card showed (or Wrong player? was clicked), so
    once everyone's saved it closes SAVED_S later (`saved_at`). `wrong`: the slot whose Wrong player?
    was clicked and whose account it was saved to then."""
    uuid: str
    cards: list[Card]
    since: float
    url: str = ""                         # what the QR opens (claim_link)
    venue: bool = True                    # a venue's code works CODE_S["venue"]; a home's a day
    mode: str = PILL
    answered_at: float | None = None      # the cloud's first answer with the round in it
    missing_at: float | None = None       # and its last before that without it (404)
    sent_at: float | None = None          # when this PC first saw it had sent the round (cloud_uploads)
    fixable: bool = False                 # the cloud can move a saved round (an older one can't: no Wrong player?)
    decided: bool = False
    opened_at: float | None = None
    waited: bool = False
    saved_at: float | None = None
    wrong: tuple[str, str | None] | None = None
    reopen: bool = False                  # asked for while the cloud was checking: the card once it has said
    asked_at: float | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)
    gone: threading.Event = field(default_factory=threading.Event)     # the window went away by itself
    down: threading.Event = field(default_factory=threading.Event)     # the booth takes it down

    def snapshot(self) -> list[Card]:
        with self.lock:
            return [replace(c) for c in self.cards]

    def code_from(self, now: float) -> float:
        """When the round's codes started working, as near as can be told without going past it: the
        earliest of the cloud's last answer without the round (it got there after), when this PC saw it
        sent, and the cloud's first answer with it (`now`, if that's the one coming in)."""
        with self.lock:
            first = self.answered_at if self.answered_at is not None else now
            return min(t for t in (self.missing_at, self.sent_at, first) if t is not None)

    def _checking(self) -> bool:
        return self.answered_at is None or any(c.status == CHECKING for c in self.cards)

    def _fixable(self, card: Card) -> bool:
        # (A venue's saved round was claimed or linked by its staff, never matched: only they can move it.)
        return self.fixable and not self.venue and card.matched and card.status == SAVED

    def _all_saved(self) -> bool:
        return not self._checking() and all(c.status == SAVED for c in self.cards)

    def settle(self, now: float) -> None:
        """What shows, after the cloud's answer or as time passes."""
        with self.lock:
            if self.wrong is not None and not self._checking():   # (not known while the cloud is checking)
                card = next((c for c in self.cards if c.slot_id == self.wrong[0]), None)
                if card is None or card.status != SAVED or card.saved_to != self.wrong[1]:
                    self.wrong = None   # (whoever scanned has it now, or nobody does)
            if not self.decided and not self._checking():
                self.decided = True
                for c in self.cards:   # (a code works once: a round saved by scanning it can't be moved again)
                    c.matched, c.matched_to = c.status == SAVED, c.saved_to
                if self.mode == PILL and any(c.status == WAITING for c in self.cards):
                    self._open(now)
            if not self._checking():
                for c in self.cards:
                    if c.matched and c.status == SAVED and c.saved_to != c.matched_to:
                        c.matched = False
            if self.reopen and not self._checking():
                self.reopen = False
                if self.mode == PILL:
                    self._open(now)
            if self.mode == CARD and not self._checking() and (
                    self.wrong is not None or any(c.status == WAITING for c in self.cards)):
                self.waited = True
            # (Minimized meanwhile, the pill says it and goes too.)
            if self.mode != HIDDEN and self.waited and self.wrong is None and self._all_saved():
                if self.saved_at is None:
                    self.saved_at = now
                elif now - self.saved_at >= SAVED_S:
                    self.close()
            else:
                self.saved_at = None
            # (Not while it's saying everyone's saved: that closes it soon anyway.)
            if (self.mode == CARD and self.saved_at is None and self.opened_at is not None
                    and now - self.opened_at >= SHOW_S):
                self.minimize()

    def _open(self, now: float) -> None:
        self.mode, self.opened_at, self.wrong = CARD, now, None

    def open(self, now: float) -> None:
        """The pill clicked, or the tray's "Show last round's card": the card, once the cloud has said
        where the rounds went (till then, the pill)."""
        with self.lock:
            if self.mode == CARD:
                pass   # (already up: as it is, Wrong player? and all)
            elif not self._checking():
                self._open(now)
            else:   # (the first "Saving your round…" isn't asking for anything: it opens itself if need be)
                self.mode, self.reopen = PILL, self.decided
            self.settle(now)

    def minimize(self) -> None:
        with self.lock:
            if self.wrong is not None:   # (Wrong player? put away: nothing was moved, so nothing to say is saved)
                self.waited, self.saved_at = any(c.status == WAITING for c in self.cards), None
            self.mode, self.wrong, self.reopen = PILL, None, False

    def close(self) -> None:
        with self.lock:
            self.mode, self.wrong, self.saved_at, self.waited, self.reopen = HIDDEN, None, None, False, False

    def wrong_player(self, slot_id: str, now: float) -> None:
        """"Wrong player?" on a saved row: the card, with the QR for whoever played as them."""
        with self.lock:
            card = next((c for c in self.cards if c.slot_id == slot_id), None)
            if card is None or not self._fixable(card):
                return
            self._open(now)
            self.wrong, self.waited = (slot_id, card.saved_to), True

    def view(self, now: float) -> View:
        with self.lock:
            if self.mode == HIDDEN:
                return View(HIDDEN)
            names = _row_names(self.cards, self.url)
            checking, done = self._checking(), self._all_saved()
            waiting = [n for c, n in zip(self.cards, names) if c.status == WAITING]
            if checking:   # (the card too: no code while the cloud is still working out who has what)
                return View(PILL, pill="Saving your round\u2026")
            if self.mode == PILL:
                if done:
                    n = len(self.cards)
                    return View(PILL, done=True, pill="\u2713 Round saved",
                                pill_note=f"\u00b7 {n} player{'s' if n != 1 else ''}")
                return View(PILL, pill="Keep your round", pill_note="\u00b7 " + _listed(waiting), pill_qr=True)
            rows = tuple(Row(c.slot_id, n, (f"\u2713 Saved to {_cut(c.saved_to)}" if c.saved_to else "\u2713 Saved")
                             if c.status == SAVED else "Not saved yet", c.status, self._fixable(c))
                         for c, n in zip(self.cards, names))
            wrong = next(((n, _cut(c.saved_to) if c.saved_to else n) for c, n in zip(self.cards, names)
                          if self.wrong and c.slot_id == self.wrong[0]), None)
            if wrong is not None:
                return View(CARD, "Wrong player?", f"Played as {wrong[0]}? Scan to put this round on your own account.",
                            True, rows, f"{wrong[1]}'s account is told and can undo it. Their other rounds don't change.")
            if done:
                left = 0 if self.saved_at is None else max(0, math.ceil(SAVED_S - (now - self.saved_at)))
                lead = ("Everyone's round is on their RoundLocker account." if self.saved_at is None else
                        f"Everyone's round is saved. Closing in {left} s.")
                return View(CARD, "\u2713 Round saved", lead, False, rows, done=True)
            return View(CARD, "Keep your round", "Scan to add your scorecard and stats to your RoundLocker account.",
                        True, rows, "Free account. Takes a minute. Your phone, not this screen.")


def _sent(db: Any, uuid: str) -> bool:
    return db.execute("SELECT 1 FROM cloud_uploads WHERE uuid = ? AND revision = 1", (uuid,)).fetchone() is not None


def state(db: Any) -> tuple[set[str], set[str], bool, set[str]]:
    """(the rounds that are over, what is being played, whether a round is in progress, every
    round, and every practice record with a shot in it), from the season file. Being played: a round
    in progress, and practice once a shot has been hit in it (someone hitting balls is the next
    group; a practice record with no shot is only where a late line of commentary was filed)."""
    rows = db.execute("SELECT r.uuid, r.kind, r.state, EXISTS (SELECT 1 FROM shots s WHERE s.record_uuid = r.uuid) "
                      "AS hit FROM round_records r").fetchall()
    live = {r["uuid"] for r in rows if r["state"] == "in_progress" and (r["kind"] == "round" or r["hit"])}
    return ({r["uuid"] for r in rows if r["kind"] == "round" and r["state"] != "in_progress"}, live,
            any(r["kind"] == "round" and r["state"] == "in_progress" for r in rows),
            {r["uuid"] for r in rows if r["kind"] == "round" or r["hit"]})


def cards_for(db: Any, uuid: str) -> list[Card]:
    """A card for each of the round's players, in seat order, each with its own code. Not for one who
    played on another PC (GSPro online): their round isn't sent from here (cloud_rounds.online_slots)."""
    codes = cloud_rounds.claim_codes(db, uuid)
    away = cloud_rounds.online_slots(db, uuid)
    slots = [s for s in db.execute("SELECT slot_id, name FROM round_slots WHERE round_uuid = ? ORDER BY seat, slot_id",
                                   (uuid,)).fetchall() if s["slot_id"] not in away]
    if any(s["slot_id"] not in codes for s in slots):
        raise RuntimeError("a player joined as the codes were made")   # (tried again at the next look)
    slots = slots[:MAX_PLAYERS]
    names = [s["name"] or "" for s in slots]
    return [Card(s["slot_id"], label, codes[s["slot_id"]], plain)
            for s, label, plain in zip(slots, labels(names), (labels([n])[0] for n in names))]


def _short(name: Any) -> str | None:
    """A name from the cloud, as the screen may show it: printable, cut to fit."""
    if not isinstance(name, str):
        return None
    return "".join(ch for ch in name if ch.isprintable()).strip()[:40] or None


def apply(shown: Shown, claims: Any, now: float) -> None:
    """Take the cloud's answer about the round's players: `[{slot_id, status, saved_to}]` (with
    `claimed` and `name` beside them for older apps). An older cloud says only `claimed` and `name`:
    claimed is saved, to that name; anything else is waiting. A player the answer leaves out is
    waiting. Anything else in it is ignored (it's shown on a screen: only a short name is taken)."""
    if not isinstance(claims, list):
        return
    got = {c.get("slot_id"): c for c in claims if isinstance(c, dict)}
    with shown.lock:
        for card in shown.cards:
            c = got.get(card.slot_id)
            if c is None:
                card.status, card.saved_to = WAITING, None
                continue
            status = c.get("status")
            if status not in (SAVED, WAITING, CHECKING):
                status = SAVED if c.get("claimed") is True else WAITING
            to = _short(c.get("saved_to") if "status" in c else c.get("name"))
            card.status, card.saved_to = status, to if status == SAVED else None
        # (An older cloud's code works once: a round saved with it can't be moved by scanning again.)
        shown.fixable = any("status" in c for c in got.values())
        if shown.answered_at is None:
            shown.answered_at = now
        shown.settle(now)


class Cards:
    """The booth's loops for the cards: one looks at the season file (`look`), one asks the cloud
    where the rounds went (`ask`), so a slow answer never keeps a finished group's card up. `cloud_of`:
    this PC's pairing (cloud_booth.Uploads._cloud: it raises once the stored pairing isn't the booth's).
    `key`: the pairing the season file must be bound to (as the uploader checks; None: not checked).
    `window`: what shows a `Shown` (tests pass their own). `card_file`: kept while there's a last
    round's card, for the tray's "Show last round's card", which asks for it by making `ask_file`."""

    def __init__(self, db_path: str, api: str, cloud_of: Callable[[], Any], key: tuple | None = None,
                 where: Callable[[], tuple[int, int, int, int]] | None = None,
                 window: Callable[[Shown, Any], Any] | None = None,
                 card_file: str | None = None, ask_file: str | None = None) -> None:
        self.db_path, self.api, self.cloud_of, self.key, self.where = db_path, api, cloud_of, key, where
        self.window = window or (lambda shown, where: Window(shown, where).show())
        self.card_file, self.ask_file = card_file, ask_file
        self.asked_at: float | None = None        # when the cloud was last asked whether this bay shows cards
        self.said: bool | None = None             # its last answer (this run)
        self.sent_at: float | None = None         # when the pending round was first seen sent
        self.venue = True                         # and whether the bay is a venue's
        self.done: set[str] | None = None         # the rounds that were over at the last look (None: not looked yet)
        self.live: set[str] = set()               # and what was being played
        self.known: set[str] = set()              # and everything that had been played
        self.pending: tuple[str, float] | None = None   # a round that has just ended, and when: its card isn't up yet
        self.wanted_for: str | None = None        # the pending round the cloud has said yes for
        self.looked_at: float | None = None       # the last look that could read the season file
        self.shown: Shown | None = None
        self.noted = False                        # whether card_file is there
        self.lock = threading.Lock()              # guards `shown` being put up and taken down
        self.stopped = threading.Event()          # the booth is stopping: nothing more goes up

    def _wanted(self, now: float) -> bool | None:
        """Whether the cloud says this bay shows cards, asked as each round ends (a tenant can start or
        stop showing them while the booth runs). None: no answer, or not one that says (asked again
        after ASK_S)."""
        if self.asked_at is not None and now - self.asked_at < ASK_S:
            return None
        try:
            me = self.cloud_of().me()
            got, kind = me.get("claim_cards"), me.get("tenant_kind")
        except (cloud.NotPaired, cloud.PairingChanged):
            raise
        except Exception:   # noqa: BLE001 - the network, a refresh refused: asked again later
            log.debug("RoundLocker Cloud: couldn't ask whether this bay shows round cards", exc_info=True)
            got = kind = None
        self.asked_at = None if isinstance(got, bool) else now
        if not isinstance(got, bool):
            return None
        # (An older cloud shows cards only at a venue, and doesn't say what kind of place it is.)
        self.said, self.venue = got, kind == "venue" if kind in ("home", "venue") else got
        try:   # (kept for the season file's own tidying: a venue's sent rounds go after their day)
            cloud_rounds.note_tenant(self.db_path, self.key, self.venue)
        except Exception:   # noqa: BLE001 - a busy file: noted with the next round's answer
            log.debug("RoundLocker Cloud: couldn't note whether this bay is a venue's", exc_info=True)
        return got

    def look(self, now: float) -> None:
        """One look at the season file: what has ended, what has started, whether the card up now
        should come down; and whether the tray has asked for it. Nothing here waits on the cloud while
        a card shows."""
        try:
            db = cloud_rounds.connect(self.db_path)
            try:
                if self.key is not None and cloud_rounds.bound(db) != self.key:
                    raise cloud_rounds.NotThisPairing(f"{self.db_path} isn't bound to this pairing; no round cards")
                done, live, playing, known = state(db)
                shown = self.shown
                if shown is not None and shown.sent_at is None and _sent(db, shown.uuid):
                    with shown.lock:
                        shown.sent_at = now
                if self.pending is not None and self.sent_at is None and _sent(db, self.pending[0]):
                    # (Kept for its card: the codes' time can start before it's up.)
                    self.sent_at = now
                newest, resent = None, False
                if self.done is not None and done - self.done:
                    fresh = sorted(done - self.done)
                    # (Two at once doesn't happen on a bay; if it did, the one that started last.)
                    newest = db.execute("SELECT uuid FROM round_records WHERE uuid IN (%s) "
                                        "ORDER BY started_at DESC, uuid" % ",".join("?" * len(fresh)),
                                        fresh).fetchone()["uuid"]
                    # (Sent already, as it's just found over: it went up before it was played on (resumed),
                    # as a round is sent only once it has been over a while, QUIET_S.)
                    resent = _sent(db, newest)
            finally:
                db.close()
        except Exception:
            self.take_down()   # (what the bay is doing can't be told: no codes stay up meanwhile)
            raise
        started = live - self.live if self.done is not None else set()
        ended = bool(newest)
        # (A round that ended while the file couldn't be read ended nobody knows when: no card.)
        if newest and (self.looked_at is None or now - self.looked_at > STALE_S):
            newest = None
        self.done, self.live, self.known, self.looked_at = done, live, known, now
        shown = self.shown
        if shown is not None:
            shown.settle(now)
            if started or ended or playing or self._finished(shown, now):
                self.take_down()
        if started or playing or ended:
            # Someone is playing again, or has played since (a round found over, even one too late
            # for a card of its own): the round before gets no card now.
            self.pending = None
        if self.pending is None:
            self.sent_at = None
        if newest and resent:
            # (Its codes' time started then, and anyone added since isn't in what the cloud has.)
            log.info("RoundLocker Cloud: no round card for round %s: it was sent before it was resumed", newest)
            newest = None
        if newest and not (started or playing):
            self.pending, self.wanted_for, self.sent_at = (newest, now), None, None
        if self.pending is not None:
            self._put_up(now)
        self._asked_for(now)   # (only now: never the last group's code once someone has played since)
        self._note()

    def _asked_for(self, now: float) -> None:
        """The tray's "Show last round's card"."""
        if not self.ask_file or not os.path.exists(self.ask_file):
            return
        try:
            os.remove(self.ask_file)
        except FileNotFoundError:
            return
        shown = self.shown
        if shown is not None:
            shown.open(now)
            shown.asked_at = None   # (asked about at once)

    def _note(self) -> None:
        """Keep card_file while there's a card for the tray to bring back."""
        on = self.shown is not None
        if not self.card_file or on == self.noted:
            return
        try:
            if on:
                with open(self.card_file, "w", encoding="utf-8") as f:
                    f.write(self.shown.uuid if self.shown else "")
            else:
                os.remove(self.card_file)
        except FileNotFoundError:
            pass
        except OSError:
            log.debug("RoundLocker Cloud: couldn't note the round card for the tray", exc_info=True)
            return
        self.noted = on

    def _put_up(self, now: float) -> None:
        """The pending round's card, once the cloud has said this bay shows them (or, with no answer
        now, said so earlier in this run). It stays pending (tried again at the next look) while the
        cloud can't be asked or the season file is busy, up to HOLD_S."""
        assert self.pending is not None
        uuid, since = self.pending
        if now - since >= HOLD_S:
            self.pending = None
            return
        if self.wanted_for != uuid:
            wanted = self._wanted(now)   # (may wait on the network: everything after is checked afresh)
            if wanted is None:
                wanted = self.said or None   # (offline: the last yes stands; the pill says it's saving)
            if wanted is None and self.said is None and self._venue_noted():
                wanted = self.venue = True   # (or, with none this run, a venue's: its bays always show them)
            if wanted is None:
                return
            if not wanted:
                self.pending = None
                return
            self.wanted_for = uuid
        db = cloud_rounds.connect(self.db_path)
        try:
            # On the connection the codes are read from, now: still this pairing's file, the round
            # still over, and nobody playing since the look.
            if self.key is not None and cloud_rounds.bound(db) != self.key:
                raise cloud_rounds.NotThisPairing(f"{self.db_path} isn't bound to this pairing; no round cards")
            cards = cards_for(db, uuid)   # (first: making the codes can wait on the booth's own writes)
            # Then, last of all: still over, and nobody has played since the look (anything played
            # that wasn't there then, even if they've stopped).
            done, live, _, known = state(db)
            if uuid not in done or live - self.live or known - self.known:
                self.pending = None
                return
        finally:
            db.close()
        self.pending, sent_at = None, self.sent_at
        if not cards:
            return
        shown = Shown(uuid, cards, since, claim_link(self.api, [(c.name, c.code) for c in cards]), venue=self.venue)
        shown.sent_at = sent_at
        if sent_at is not None and self._expired(shown, now):
            return   # (sent so long ago its codes have stopped working)
        with self.lock:
            if self.stopped.is_set():
                return
            self.shown = shown
            log.info("RoundLocker Cloud: round card up for %s player(s) of round %s", len(cards), uuid)
            self.window(self.shown, self.where)

    def _venue_noted(self) -> bool:
        """Whether the season file says the cloud last called this bay a venue's (note_tenant)."""
        try:
            db = cloud_rounds.connect(self.db_path)
            try:
                if self.key is not None and cloud_rounds.bound(db) != self.key:
                    return False
                return db.execute("SELECT 1 FROM cloud_tenant WHERE one = 1 AND venue = 1").fetchone() is not None
            finally:
                db.close()
        except Exception:   # noqa: BLE001 - a busy file: asked again at the next look
            log.debug("RoundLocker Cloud: couldn't read whether this bay is a venue's", exc_info=True)
            return False

    def _finished(self, shown: Shown, now: float) -> bool:
        """The window went away, or the codes don't work any more (counted from the round's arrival as
        near as can be told: Shown.code_from), or the round never reached it."""
        if shown.gone.is_set():
            return True
        with shown.lock:
            there = shown.answered_at is not None or shown.sent_at is not None
        if not there:
            return now - shown.since >= HOLD_S
        return self._expired(shown, now)

    @staticmethod
    def _expired(shown: Shown, now: float) -> bool:
        return now - shown.code_from(now) >= CODE_S["venue" if shown.venue else "home"]

    def ask(self, now: float) -> None:
        """Ask the cloud where the round went, if a card or pill shows and it's time to."""
        shown = self.shown
        if shown is None:
            return
        with shown.lock:
            if shown.mode == HIDDEN:
                return
            quiet = shown.mode == PILL and shown.decided and not shown._checking()
        if shown.asked_at is not None and now - shown.asked_at < (PILL_POLL_S if quiet else POLL_S):
            return
        shown.asked_at = now
        started = _monotonic()
        try:
            r = self.cloud_of().request("GET", f"/api/devices/rounds/{shown.uuid}/claims")
            if r.status_code == 404:   # (the round hasn't been sent yet, or isn't there any more)
                with shown.lock:
                    if shown.answered_at is None:
                        shown.missing_at = now
                    for card in shown.cards:   # (no code while its round isn't there: the pill says saving)
                        card.status, card.saved_to = CHECKING, None
                    shown.settle(now)
            if r.status_code != 200:
                return
            # (Taken as of when the answer came: a slow one doesn't eat into what it starts.)
            late = _monotonic() - started
            at = now + late if late >= 1 else now
            if self._expired(shown, at):
                self.take_down(shown)   # (the codes stopped working while the cloud couldn't be asked)
                return
            apply(shown, r.json(), at)
        except (cloud.NotPaired, cloud.PairingChanged):
            raise
        except Exception:   # noqa: BLE001 - the network, an answer that isn't JSON: asked again
            log.debug("RoundLocker Cloud: couldn't ask where round %s went", shown.uuid, exc_info=True)

    def take_down(self, only: Shown | None = None) -> None:
        """The card down for good (`only`: if it's still that one)."""
        with self.lock:
            if self.shown is not None and (only is None or self.shown is only):
                self.shown.down.set()
                self.shown = None
        self._note()

    async def _every(self, seconds: float, step: Callable[[float], None]) -> None:
        while True:
            try:
                await asyncio.to_thread(step, _monotonic())
            except (cloud.NotPaired, cloud.PairingChanged, cloud_rounds.NotThisPairing):
                return   # (the upload loop says why, in the log and the tray)
            except asyncio.CancelledError:
                raise
            except Exception:   # noqa: BLE001 - a busy season file: looked at again
                log.debug("RoundLocker Cloud: round cards: %s failed", step.__name__, exc_info=True)
            await asyncio.sleep(seconds)

    async def run(self) -> None:
        loops = [asyncio.create_task(self._every(LOOK_S, self.look), name="cloud-cards-look"),
                 asyncio.create_task(self._every(1.0, self.ask), name="cloud-cards-claims")]
        try:
            # (Either ends only when the pairing isn't the booth's any more: then both do.)
            await asyncio.wait(loops, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.stopped.set()   # (a look still in its thread puts nothing up after this)
            self.take_down()
            for t in loops:
                t.cancel()
            await asyncio.gather(*loops, return_exceptions=True)


# ---- the window

WHITE = "#ffffff"
BLACK = "#000000"
TICK_GREEN = "#2e8b57"
REDRAW_MS = 500
QUIET = 4         # light modules around a QR code, which a scanner needs
MOVED_PX = 4      # a press on the pill that moves less than this is a click, not a drag


# Where on its monitor someone dragged the card's bottom right to (till RoundLocker restarts).
_corner: tuple[int, int] | None = None


def _set_visible(root: Any, on: bool) -> None:
    """Hide the window or show it again, never taking focus from GSPro."""
    if sys.platform == "win32":
        import ctypes

        from .overlay import _hwnd, _topmost

        ctypes.windll.user32.ShowWindow(_hwnd(root), 4 if on else 0)   # SW_SHOWNOACTIVATE / SW_HIDE
        if on:
            _topmost(root)
    elif on:
        root.deiconify()
    else:
        root.withdraw()


class Window:
    """The last round's card over GSPro, at the bottom right of its monitor: the card, the pill it
    shrinks to, or hidden (✕) till the tray brings it back. Tk runs on the window's own thread for its
    whole life, as popup.Question's does."""

    def __init__(self, shown: Shown, where: Callable[[], tuple[int, int, int, int]] | None = None) -> None:
        self.shown, self.where = shown, where
        self.code_drawn = False                              # whether the QR was painted (not the message)
        self.rect: tuple[int, int, int, int] | None = None   # where the window is on the desktop (left, top, w, h)
        self.drawn: View | None = None                       # what it shows now

    def show(self) -> "Window":
        threading.Thread(target=self._run, name="round-card", daemon=True).start()
        return self

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            log.exception("Round card window failed")
        finally:
            self.shown.gone.set()   # (however it went: the booth's loop sees the card isn't up)
            gc.collect()   # the Tk interpreter is freed here, on its own thread

    def _loop(self) -> None:
        import tkinter as tk

        from .overlay import _dpi_aware, _end_loop

        mon = None
        if self.where is not None:
            try:
                mon = self.where()
            except Exception:
                log.debug("Couldn't read GSPro's monitor for the round card", exc_info=True)
        if sys.platform == "win32":
            _dpi_aware()
        root = tk.Tk()
        try:
            self._show(tk, root, mon)
        finally:
            _end_loop(root)

    def _show(self, tk: Any, root: Any, mon: tuple[int, int, int, int] | None) -> None:
        from .overlay import AMBER, ON_TEXT, PANEL, PANEL_EDGE, _end_loop, _no_activate, _topmost
        from .popup import MUTED, NO_GREY

        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        left, top, sw, sh = mon or (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
        unit = max(12, round(sh * 0.02))
        small = max(10, round(unit * 0.75))
        try:
            code: list[list[bool]] | None = matrix(self.shown.url)
        except Exception:   # (a link no QR holds: claim_link keeps it far shorter)
            log.exception("Round card: couldn't make the QR")
            code = None
        side = code_side(sh, len(code) if code else 0)

        def font(px: int, *style: str) -> tuple:
            return ("Segoe UI", -px, *style)

        outer = tk.Frame(root, bg=PANEL, highlightthickness=2, highlightbackground=PANEL_EDGE)
        outer.pack()
        # The card: a title with – and ✕, a line under it, the QR when someone can scan, a row for
        # each player, and a line at the foot.
        card = tk.Frame(outer, bg=PANEL, padx=unit // 2, pady=unit // 2)
        head = tk.Frame(card, bg=PANEL)
        head.pack(fill="x")
        title = tk.Label(head, text="", bg=PANEL, fg=ON_TEXT, anchor="w", font=font(round(unit * 1.2), "bold"))
        title.pack(side="left")

        def act(change: Callable[[], None]) -> None:
            change()
            redraw()

        def button(text: str, change: Callable[[], None]) -> Any:
            return tk.Button(head, text=text, bg=NO_GREY, fg=ON_TEXT, activebackground=NO_GREY,
                             activeforeground=ON_TEXT, relief="flat", bd=0, padx=unit // 2, cursor="hand2",
                             font=font(unit, "bold"), command=lambda: act(change))
        button("\u2715", self.shown.close).pack(side="right")
        button("\u2013", self.shown.minimize).pack(side="right", padx=(0, unit // 4))
        lead = tk.Label(card, text="", bg=PANEL, fg=ON_TEXT, justify="center", wraplength=side, font=font(small))
        canvas = tk.Canvas(card, width=side, height=side, bg=PANEL, highlightthickness=0)
        rows = tk.Frame(card, bg=PANEL)
        foot = tk.Label(card, text="", bg=PANEL, fg=MUTED, justify="center", wraplength=side, font=font(small))
        width = tk.Frame(card, bg=PANEL, width=side, height=0)   # (the card is never narrower than the QR)
        # The pill: a QR icon while someone can still scan, and a line.
        pill = tk.Frame(outer, bg=PANEL, padx=unit // 2, pady=unit // 3)
        icon = tk.Canvas(pill, width=unit, height=unit, bg=PANEL, highlightthickness=0)
        cell = unit / 5
        for y in range(5):
            for x in range(5):
                if (x < 2 and y < 2) or (x > 2 and y < 2) or (x < 2 and y > 2) or (x + y) % 2 == 0:
                    icon.create_rectangle(round(x * cell), round(y * cell), round((x + 1) * cell),
                                          round((y + 1) * cell), fill=TICK_GREEN, outline="")
        pill_text = tk.Label(pill, text="", bg=PANEL, fg=ON_TEXT, font=font(unit, "bold"))
        pill_note = tk.Label(pill, text="", bg=PANEL, fg=MUTED, font=font(unit))
        pill_text.pack(side="left")
        pill_note.pack(side="left", padx=(unit // 3, 0))

        def place(to: tuple[int, int] | None = None) -> None:
            # Bottom right (over GSPro's minimap, beside its scorecard) till someone drags it; then
            # where it was dragged to, its bottom right corner kept there whatever shows (the card or
            # the pill), this round's and the next ones'. Always wholly on the monitor.
            global _corner
            root.update_idletasks()
            w, h = root.winfo_reqwidth(), root.winfo_reqheight()
            if to is not None:
                cx, cy = to[0] + w, to[1] + h
            elif _corner is not None:
                cx, cy = left + _corner[0], top + _corner[1]
            else:
                cx, cy = left + sw - round(sw * 0.02), top + sh - round(sh * 0.04)
            x, y = max(left, min(cx - w, left + sw - w)), max(top, min(cy - h, top + sh - h))
            if to is not None:
                _corner = (x + w - left, y + h - top)
            root.geometry(f"+{x}+{y}")
            self.rect = (x, y, w, h)

        grip: list[int] = []   # where the mouse took hold, on the card and on the screen, and whether it moved

        def take(e: Any) -> None:
            grip[:] = [e.x_root - root.winfo_x(), e.y_root - root.winfo_y(), e.x_root, e.y_root, 0]

        def drag(e: Any) -> None:
            if grip and (grip[4] or abs(e.x_root - grip[2]) + abs(e.y_root - grip[3]) >= MOVED_PX):
                grip[4] = 1
                place((e.x_root - grip[0], e.y_root - grip[1]))

        def let_go(e: Any) -> None:
            moved = bool(grip and grip[4])
            grip.clear()
            if not moved and self.drawn is not None and self.drawn.mode == PILL:
                act(lambda: self.shown.open(_monotonic()))   # (the pill clicked: the card)

        def draggable(*parts: Any) -> None:
            for part in parts:
                part.bind("<ButtonPress-1>", take)
                part.bind("<B1-Motion>", drag)
                part.bind("<ButtonRelease-1>", let_go)
                part.configure(cursor="fleur")
        draggable(outer, card, head, title, lead, canvas, rows, foot, pill, icon, pill_text, pill_note)

        compact = 0   # how tightly the rows are drawn: 1, "Wrong player?" beside the row; 2, in two columns

        def draw_rows(view: View) -> None:
            for child in rows.winfo_children():
                child.destroy()
            px = unit if len(view.rows) <= 4 and not compact else small
            half = (len(view.rows) + 1) // 2 if compact >= 2 else len(view.rows)
            for i, r in enumerate(view.rows):
                line = tk.Frame(rows, bg=PANEL)
                line.grid(row=i % half, column=i // half, sticky="ew", pady=(px // 4, 0),
                          padx=(unit if i >= half else 0, 0))
                name = tk.Label(line, text=r.name, bg=PANEL, fg=ON_TEXT, anchor="w", font=font(px))
                name.pack(side="left", anchor="n")
                right = tk.Frame(line, bg=PANEL)
                right.pack(side="right", padx=(unit // 2, 0))
                colour = TICK_GREEN if r.status == SAVED else AMBER
                said = tk.Label(right, text=r.text, bg=PANEL, fg=colour, anchor="e", font=font(px))
                said.pack(side="left" if compact else "top", anchor="e")
                draggable(line, name, right, said)
                if r.fixable:
                    link = tk.Label(right, text="Wrong player?", bg=PANEL, fg=MUTED, cursor="hand2",
                                    font=font(max(9, round(px * 0.75)), "underline"))
                    link.pack(side="left" if compact else "top", anchor="e", padx=(unit // 3 if compact else 0, 0))
                    link.bind("<ButtonRelease-1>", lambda e, slot=r.slot_id: act(
                        lambda: self.shown.wrong_player(slot, _monotonic())))
            for col in range(2 if compact >= 2 else 1):
                rows.grid_columnconfigure(col, weight=1)

        def redraw() -> None:
            nonlocal compact
            view = self.shown.view(_monotonic())
            before, self.drawn = self.drawn, view
            if view == before:
                return
            if view.mode == HIDDEN:
                _set_visible(root, False)
                return
            if view.mode == CARD:
                pill.pack_forget()
                card.pack()
                title.configure(text=view.title, fg=TICK_GREEN if view.done else ON_TEXT)
                for part in (lead, canvas, rows, foot, width):
                    part.pack_forget()
                lead.configure(text=view.lead)
                lead.pack(fill="x", pady=(unit // 3, 0))
                if view.qr:
                    canvas.pack(pady=(unit // 3, 0))
                if before is None or before.rows != view.rows:
                    draw_rows(view)
                rows.pack(fill="x", pady=(unit // 3, 0))
                if view.foot:
                    foot.configure(text=view.foot)
                    foot.pack(fill="x", pady=(unit // 3, 0))
                width.pack()
                # (A full bay's card stays on the screen: its rows drawn tighter till it fits.)
                # (Each row's names are cut to 20 characters: two columns of them fit across any screen.)
                while compact < 2:
                    root.update_idletasks()
                    if root.winfo_reqheight() <= sh * 0.95:
                        break
                    compact += 1
                    draw_rows(view)
                outer.configure(highlightbackground=PANEL_EDGE)
            else:
                card.pack_forget()
                pill.pack()
                icon.pack_forget()
                if view.pill_qr:
                    icon.pack(side="left", padx=(0, unit // 3), before=pill_text)
                pill_text.configure(text=view.pill, fg=TICK_GREEN if view.done else ON_TEXT)
                pill_note.configure(text=view.pill_note)
                outer.configure(highlightbackground=TICK_GREEN if view.pill_qr else PANEL_EDGE)
            place()
            if before is None or before.mode == HIDDEN:
                _set_visible(root, True)

        def draw_code(hidden: bool) -> None:
            if not hidden or code is None:
                # (A code a stream or a screen grab could carry is a code anyone watching could use.)
                canvas.create_text(side // 2, side // 2, width=side - unit, fill=ON_TEXT, justify="center",
                                   text="This PC can't show the code. Find your round on the website."
                                   if not self.shown.venue else "Ask the staff for a code to keep this round",
                                   font=font(round(unit * 1.1), "bold"))
                return
            rows_ = code or []
            self.code_drawn = True
            canvas.configure(bg=WHITE)
            px = max(1, side // (len(rows_) + 2 * QUIET))
            off = (side - px * len(rows_)) // 2
            for y, cells in enumerate(rows_):
                for x, dark in enumerate(cells):
                    if dark:
                        canvas.create_rectangle(off + x * px, off + y * px, off + (x + 1) * px, off + (y + 1) * px,
                                                fill=BLACK, outline="")

        pill.pack()
        place()
        if self.shown.down.is_set():
            return
        # The window goes up without the code, is taken out of screen capture, and only then is it drawn.
        root.deiconify()
        if sys.platform == "win32":
            root.update_idletasks()
            _no_activate(root)   # (never takes focus; kept out of screen capture)
            hidden = _out_of_capture(root)
            if not hidden:
                log.warning("Round card: this Windows can't keep a window out of screen capture; no code shown")
        else:
            hidden = True   # (not a booth: only Windows runs one)
        draw_code(hidden)
        pill.pack_forget()
        self.drawn = View(PILL, pill="\0")   # (what's up: the empty pill, shown)
        redraw()
        ticks = 0
        until = self.shown.since + 2 * HOLD_S   # (the booth's own clock: Shown.since is on it)

        def tick() -> None:
            nonlocal ticks
            try:
                # (Its own deadline too: it comes down even if the booth's loop has stopped looking.)
                if self.shown.down.is_set() or _monotonic() >= until:
                    _end_loop(root)
                    return
                self.shown.settle(_monotonic())
                redraw()
                ticks += 1
                if ticks % 2 == 0 and self.drawn is not None and self.drawn.mode != HIDDEN:
                    # (GSPro taking focus can push it above a plain topmost window.)
                    if sys.platform == "win32":
                        _topmost(root)
                    else:
                        root.attributes("-topmost", True)
                        root.lift()
                root.after(REDRAW_MS, tick)
            except Exception:
                # (Tk goes on after an error in a callback: the codes must not stay up with nothing redrawing.)
                log.exception("Round card window failed; taken down")
                _end_loop(root)

        root.after(0, tick)
        root.mainloop()


def _out_of_capture(root: Any) -> bool:
    """Ask Windows to keep this window out of screen capture, and whether it said it would (as
    overlay._hide_from_capture asks, which doesn't say; Windows before 10 2004 can't)."""
    import ctypes

    from .overlay import _hwnd

    try:
        return bool(ctypes.windll.user32.SetWindowDisplayAffinity(_hwnd(root), 0x11))   # WDA_EXCLUDEFROMCAPTURE
    except Exception:
        log.debug("Couldn't keep the round card window out of screen capture", exc_info=True)
        return False
