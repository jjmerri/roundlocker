"""Admission follows confirmed play, or a round started from GSPro's setup screen (its load: hole 1 and
the opener, before the drive); not a roster still being picked on the setup screen."""
import asyncio
import os
import sys
import time
import uuid
from contextlib import suppress
from contextvars import ContextVar

from .common import log
from .core import Engine
from .. import appdir, cloud_booth
from ..cloud_ai import (OFF_BAY, AdmissionRefused, CloudAI, FinishOnly, Hole, NoBooth, Quiet, QuietHole,
                        enforce_stream, refusal_reason)
from ..minimap import JevMinimap
from ..prompt_log import PromptLog
from ..round import Round
from ..speech import SpeechQueue


NO_BOOTH_S = 60      # no commentary for this bay: how often the cloud is asked again (and as each round starts)
WHY_S = 300          # ...and how often why (a pass's refusal: the plan, or a venue's bay switched off)
ON_RECHECK_S = 300   # commentary on: how often the cloud is asked whether it still is (and as each round starts)
MUTE_POLL_S = 1.0    # how often the tray's "Mute commentary for now" file is looked for
SIGN_OFF_WAIT_S = 30   # a load waits this long for the last round's closer to be written, else opens after the drive


class PairedSpeech(SpeechQueue):
    async def _synthesize(self, line, until=None, live=False):
        ai = self.tts.ai
        if ai.suppressed("speak") or (line.text == "Warming up." and (not ai.ticket or ai.clock() >= ai.ticket_until)):
            return False, None  # not a synthesis attempt; no usage row
        return await super()._synthesize(line, until, live)


class PairedPromptLog(PromptLog):
    """Several prompts may have awaited the same refused device POST. Record it once."""
    def record(self, *args, **kwargs):
        if kwargs.get("outcome") == "failed":
            exc = sys.exception()  # _complete records failed prompts inside its exception handler
            if isinstance(exc, QuietHole) or (isinstance(exc, AdmissionRefused) and exc.recorded):
                return
            if isinstance(exc, AdmissionRefused):
                exc.recorded = True
        super().record(*args, **kwargs)


class PairedEngine(Engine):
    _opener_at_tee = False

    def __init__(self, *, ai: CloudAI, cfg, **kwargs):
        self.ai = ai
        self._confirmed = None
        self._opened_round: str | None = None
        self._load_hole: tuple[str, str | None, float] | None = None   # (uuid, course, when): hole 1 bought at the load
        self._load_mark: int | None = None   # (the speech before its opener: dropped if the load's backed out of)
        self._load_asking: tuple | None = None   # (the load whose hole 1 is being asked for)
        self._tee_shot: int | None = None   # (the shot the round's start was read at: past 1, the drive's gone)
        self._load_unfit = False   # (the tee set the load's prepared opener aside)
        self._writing_aside = ContextVar("writing_paired_aside", default=False)
        self._load_gen: ContextVar[int | None] = ContextVar("paired_load_gen", default=None)
        self._want_air = cfg.commentary.enabled
        self.held_off = False   # run --no-commentary: nothing (the website's settings included) turns it on
        self._muted = False   # the tray's "Mute commentary for now" (this PC, till RoundLocker restarts)
        self._booth: str | None = None   # what the cloud last said of commentary (cloud_booth.COMMENTARY_STATES)
        self._booth_taken: str | None = None   # ...and the word this booth has taken up
        self._booth_wanted: tuple[str, str | None] | None = None   # a change waiting for the hole to end
        self._why: tuple[str, float] | None = None   # (why there's no booth, when asked)
        self._recheck = asyncio.Event()
        self._signed_off = asyncio.Event()   # (clear while a round's end, its closer, is being handled)
        self._signed_off.set()
        # Initialize off-air, not failed. Once sync answers, use the live (web-updatable) config.
        super().__init__(cfg=cfg.model_copy(update={"commentary": cfg.commentary.model_copy(update={"enabled": False})}),
                         **kwargs)
        self.cfg = cfg
        self.prompt_log = PairedPromptLog(cfg.log_dir)
        ai.issue = self._ai_issue
        ai.on_preset = self._preset_changed
        ai.on_admitted = self._hole_admitted

    def _ai_issue(self, reason: str | None) -> None:
        cloud_booth.set_ai_issue(reason or self.commentary_unavailable)
        muted = bool(self.ai.quiet) or self.ai.suspended.is_set() or not self.commentary_on
        if muted and not self.speech.muted:
            self.speech.interrupt()
        self.speech.muted = muted

    def _preset_changed(self) -> None:
        self.preshot_llm.cfg.vision = "preshot" in self.ai.roles
        if "minimap" not in self.ai.roles:
            self.minimap = self._last_minimap = None
            self._minimap_tried = False
        elif self.commentary_on and self.minimap is None:
            self.minimap = self._make_minimap()
        elif not self.commentary_on:
            self._minimap_tried = False

    def _make_minimap(self):
        if self.screen is not None and "minimap" in self.ai.roles:
            if why := JevMinimap.available("shotcast"):
                log.warning("RoundLocker minimap unavailable: %s", why)
                return None
            from ..cloud_vision import ProxyVision

            return JevMinimap(self.cfg.minimap, client=ProxyVision(self.ai), usage=self.usage)
        return None

    def _settings_changed(self, sections, changed, old):
        enforce_stream(self.cfg)
        super()._settings_changed(sections, changed, old)
        self._tell_tray()

    async def _complete(self, kind, llm, *args, **kwargs) -> str:
        if self.ai.suppressed(llm.role):
            log.debug("Skipping %s: booth call is quiet", kind)
            if self._writing_aside.get():
                raise QuietHole("Booth call is quiet")
            return "{}"
        try:
            return await super()._complete(kind, llm, *args, **kwargs)
        except Quiet:
            if self._writing_aside.get():
                raise  # not malformed model output for the aside writer to retry
            return "{}"  # the engine's off-air response; recording and score handling continue

    async def _write_aside(self, *args, **kwargs):
        token = self._writing_aside.set(True)
        try:
            return await super()._write_aside(*args, **kwargs)
        except Quiet:
            return [], {}
        finally:
            self._writing_aside.reset(token)

    def _people(self, r: Round) -> int:
        active = {g for g in r.roster if r.playing(g, r.seq)}
        people = set()
        for side in r.sides:
            here = active.intersection(side.gspro)
            if here and len(here) == len(side.gspro) and side.players:
                people.update(side.players)
            else:
                people.update(r.roster[g] or g for g in here)
            active -= here
        people.update(r.roster[g] or g for g in active)
        return len(people)

    def _admit(self, r: Round) -> None:
        if not self.commentary_on or r.ended or self._confirmed != (r.uuid, r.seq):
            return
        if (people := self._people(r)) and (self.ai.select(r.uuid, r.seq, people) or self.ai.needs_admission()):
            self._bg(self.ai.admit())

    def _confirm(self, r: Round) -> None:
        if r.ended or not 1 <= r.seq <= r.holes:
            return
        if self._confirmed != (r.uuid, r.seq):
            self._confirmed = None
            self._take_up_booth()
        self._confirmed = (r.uuid, r.seq)
        self._admit(r)

    def _played_here(self, r, rec):
        if rec.mulligan or rec.shot_id is None or rec.round_id != r.id:
            return False
        # A local shot row alone is not proof of play. A matched file stroke outranks
        # the fire's own score line; neither derives its hole from the booth's banner.
        course_hole = self._file_holes().get(rec.shot_id)
        if course_hole is None:
            fire = next((f for f, (_, row, _, _) in self._fire_rows.items() if row is rec), None)
            logged = self.gspro.fire_info(fire).get("hole")
            if logged is None:
                return False
            course_hole = logged + 1
        expected = r.hole_number(r.seq)
        if expected is None and self.gspro.first_hole is not None:
            expected = self.gspro.first_hole + r.seq
        return course_hole == expected

    def _replay_facts(self, player, rec):
        r = self.round
        if r and self._confirmed != (r.uuid, r.seq) and self._played_here(r, rec):
            self._confirm(r)
        return super()._replay_facts(player, rec)

    def _hole_admitted(self, hole: Hole, before_drive: bool = False) -> None:
        r = self.round
        if (not r or r.ended or r.closing or hole != (r.uuid, 1) or self._opened_round == r.uuid
                or not self.cfg.commentary.opener or not self.commentary_on or self.ai.suppressed("opener")):
            return
        self._opened_round = r.uuid
        self._bg(self._open_after_drive(r, before_drive))

    async def _open_after_drive(self, r: Round, before_drive: bool = False) -> None:
        # A restarted booth can resume the same UUID on the opening hole.
        if self.store.db.execute("SELECT 1 FROM lines WHERE record_uuid = ? AND kind = 'opener' LIMIT 1",
                                 (r.uuid,)).fetchone():
            return

        struck = self._shot_seq

        def current() -> bool:
            # (written for before the drive: not once it's been hit)
            return (self.commentary_on and self.round is r and not r.ended and not r.closing
                    and self.ai.hole == (r.uuid, 1) and not (before_drive and self._shot_seq != struck))

        if self.packs.on("opener"):
            lines = self._canned_opener(r, preround=before_drive)
        else:
            await self._history_ready(list(r.roster))
            if not current():
                return
            user, facts = self._opener_io(r, after_drive=not before_drive)
            lines = await self._compose("opener", self.opener_llm, user, facts, [], mode="round",
                                        max_words=self.cfg.commentary.opener_max_words)
        if current():
            self._air_lines("opener", lines)

    def _setup_shown(self) -> None:
        # (a load backed out of: what's still being bought and written for it stops, nor are its players the next tee's)
        self._opener_gen += 1
        self._played_setup = None
        if self._load_hole is not None:
            self._end_load("back on the setup screen")

    def _end_load(self, why: str, expired: bool = False) -> None:
        """The round a load began, backed out of (or its tee long in coming): ended, abandoned, with its
        hole 1 and its opener (its lines are its own; any still to play dropped)."""
        u, course, _ = self._load_hole
        self._load_hole, self._played_setup = None, None   # (nor its players the next tee's)
        log.info("The round loaded on %s is left (%s): its hole 1 with it", course, why)
        if self.ai.hole == (u, 1) and (self.round is None or self.round.ended):
            self.ai.leave()
        self._opener_gen += 1   # (an opener still being written for it isn't aired)
        p = self._pending_opening
        if p is not None and p.round.uuid == u:
            self._pending_opening, self._opener_prepared_for = None, frozenset()
        self.store.end_round(u, complete=False)
        if self._load_mark is not None and self.speech is not None and not expired:
            self.speech.drop_since(self._load_mark)
        self._load_mark = None
        self._take_up_booth()   # (a change that waited for its hole)

    def _load_current(self) -> bool:
        """A load the tee would join (not past its time, unless played from)."""
        load = self._load_hole
        return bool(load and (time.monotonic() - load[2] <= self.cfg.commentary.preround_ttl_seconds
                              or self._load_played(load)))

    def _resumed_pick(self, names, course):
        if self._load_current():   # (joined mid-way, it's the load's round: new, not a stopped booth's continued)
            return None
        return super()._resumed_pick(names, course)

    def _in_round(self) -> bool:
        # (a course loading with its hole 1 bought, or played from: a restart now would lose it)
        return super()._in_round() or self._load_current()

    def _check_setup_hole(self) -> None:
        load = self._load_hole   # (the opening tee read before its round's start is handled: hole 1's bought)
        if load is not None and self.ai.hole == (load[0], 1) and self.ai.ticket:
            return
        if self.round is None or self.round.ended or self.ai.hole is None:
            raise Quiet("Waiting for the first accepted stroke")

    async def _read_minimap(self, *args):
        try:
            self._check_setup_hole()
            if not self.minimap or self.ai.suppressed("minimap"):
                raise Quiet("Minimap unavailable (quiet)")
            return await super()._read_minimap(*args)
        except Quiet as exc:
            log.debug("Skipping paired minimap: %s", exc)
            # _await_minimap treats a cancelled read as skipped, without caching an empty map.
            raise asyncio.CancelledError from None

    async def _preshot_model(self, *args, **kwargs):
        try:
            self._check_setup_hole()
            return await super()._preshot_model(*args, **kwargs)
        except Quiet as exc:
            log.debug("Skipping paired setup: %s", exc)
            return {}, ""

    async def _handle_round_start(self, event):
        self._tee_shot, self._load_unfit = event.hud.shot_number, False
        try:
            await super()._handle_round_start(event)
        finally:
            self._tee_shot = None

    def _start_round(self, r):
        loaded, joined = self._load_hole, None
        if loaded and not self._load_current():
            self._end_load("no tee for it", expired=True)
            if r.uuid == loaded[0]:   # (its opener, written a moment after, taken at the tee: not its round all the same)
                r.uuid = str(uuid.uuid4())
            loaded = None
        elif loaded:
            # The tee joins the round its load began: its record, its hole 1 and its opener.
            joined, self._load_hole = loaded[0], None
            r.uuid = joined
            if self._load_mark is not None and self.speech is not None and (self._load_unfit or (
                    r.course and loaded[1]
                    and (not self._same_course(loaded[1], r.course) or self._other_course(loaded[1], r.course)))):
                self.speech.drop_since(self._load_mark)   # (an opener for the course read at the load, still to play)
            self._load_mark = None
            if not self.store.records.known(joined):   # (its hole 1's answer lost: a new round all the same)
                self._begin_loaded(joined, r)
            p = self._pending_opening
            if p is None or p.round is not r:   # (a join: the load's opener, written or still being, isn't aired now)
                self._opener_gen += 1
                self._pending_opening, self._opener_prepared_for = None, frozenset()
        loaded = loaded if loaded and self.ai.hole == (loaded[0], 1) and self.ai.ticket else None
        self._confirmed = self._last_minimap = None
        if not loaded:
            self.ai.leave()
            self._take_up_booth()   # (else after the hole bought as it loaded)
        self._recheck.set()   # (the cloud asked again: a plan bought, or a bay switched, since)
        super()._start_round(r)  # begin_round has now resolved the UUID, including a resumed round
        if joined and r.uuid == joined and r.course:   # (the tee's course, should it differ from the load's read)
            self.store.db.execute("UPDATE round_records SET course = ? WHERE uuid = ?",
                                  (self.store.course_name(r.course), r.uuid))
            self.store.db.commit()
        self.ai.in_play = lambda hole: not r.ended and not r.closing and hole == self._confirmed == (r.uuid, r.seq)
        if loaded and r.uuid == loaded[0] and r.seq == 1 and not r.ended:
            # Hole 1 was bought as the round loaded: it's in play from the tee, no drive needed.
            self._confirmed = (r.uuid, 1)
            struck = bool(self._opening_fire or self._quick_fires) or (self._tee_shot or 1) > 1
            self._skip_opening_preshot = self.cfg.commentary.opener and not struck   # (the opener has the first tee)
            self._admit(r)   # (more players at the tee than the setup screen read)
            # An opener the load didn't air: for after the drive if one was already struck.
            self._hole_admitted((r.uuid, 1), before_drive=not struck)
        elif loaded:
            self.ai.leave()
        adopted = (self._opening_fire or self._quick_fires) and any(self._played_here(r, rec) for _, rec, _, _ in self._fire_rows.values())
        if adopted and not self._practice and not self._on_range():
            self._confirm(r)

    def _pending_mismatch(self, p, is_league, course, names):
        why = super()._pending_mismatch(p, is_league, course, names)
        tee = self._roster_key(names)
        if not why and p.roster_key and not tee <= p.roster_key:   # (a guest the load didn't have)
            why = f"tee reads {sorted(tee - p.roster_key)}, not on the load's roster {sorted(p.roster_key)}"
        self._load_unfit = bool(why)   # (its opener, still to play, isn't this tee's)
        return why

    def _players_changed(self, r):
        super()._players_changed(r)
        if self.round is r:
            self._admit(r)

    def set_commentary(self, on: bool) -> None:
        if on and not self.cfg.commentary.enabled:   # (the website's to turn on, not the overlay's)
            log.info("Commentary is off in this bay's settings on the website: not turned on here")
            on = False
        self._want_air = on = on and not self.held_off
        if not self.ai.ready or self._booth_taken != "on":   # (a grant waiting for its hole: taken up then)
            return
        on = on and not self._muted
        super().set_commentary(on)
        if self.round and on:
            self._admit(self.round)
            if self.ai.quiet or self.ai.suspended.is_set():
                self.speech.muted = True

    async def _handle_round_end(self, event):
        r = self.round
        self._signed_off.clear()
        try:
            await super()._handle_round_end(event)
        finally:
            self._signed_off.set()
            if r and r.ended and self.round is r and self._holds(r):
                if self.speech.is_idle():
                    self.ai.leave()
                    self._take_up_booth()
                else:
                    self._bg(self._finish_voice(r))

    def _holds(self, r: Round) -> bool:
        """Whether the ticket held is none, or this round's (not hole 1 of the next, bought as it loads)."""
        return self.ai.hole is None or self.ai.hole[0] == r.uuid

    async def _finish_voice(self, r: Round) -> None:
        # The closer's voice is queued. Don't hold up recording the next round while it plays.
        await self._drain_speech()
        if self.round is r and self._holds(r):
            self.ai.leave()
            self._take_up_booth()   # (an off waits for the closer: it would cut it off)

    async def _prepare_speculative_round(self, course: str, names: list[str], air: bool = True,
                                         gen: int | None = None, slot_names: list[str] | None = None,
                                         guessed: bool = False) -> None:
        # The opener needs a ticket: only over the load of a round started with the setup's own players
        # (hole 1 is bought then, played or not). One still being picked, or a guessed roster, waits.
        if not air or guessed or (self.round is not None and not self.round.ended):
            return
        # (apart from the setup watch: a back-out while it's bought and written is seen, and stops it)
        self._bg(self._prepare_load(course, names, gen, slot_names))

    async def _prepare_load(self, course: str, names: list[str], gen: int | None,
                            slot_names: list[str] | None) -> None:
        try:
            before = self._opener_gen
            await self._bookings_ready()
            await self._leagues_ready()   # (its sync may bring the website's settings)
            if self._opener_gen != before or not await self._closer_done():
                return   # (backed out of, or the tee come, meanwhile)
            if self._opener_gen != before or (self.round is not None and not self.round.ended):
                return
            self._take_up_settings()   # (the website's, now: taken up later, they'd drop the opener written)
            if gen == before:
                gen = self._opener_gen
            c = self.cfg.commentary
            if not self.commentary_on or not c.opener or not c.preround:   # (as the website's settings now say)
                return
            self._load_gen.set(gen)
            await super()._prepare_speculative_round(course, names, air=True, gen=gen, slot_names=slot_names)
            p = self._pending_opening
            if p is not None and p.aired and self._load_hole and p.round.uuid == self._load_hole[0]:
                self._opened_round = p.round.uuid
        except Exception:
            log.exception("Preparing the early opener failed")

    def _load_passed(self) -> bool:
        gen = self._load_gen.get()
        return gen is not None and gen != self._opener_gen or (self.round is not None and not self.round.ended)

    async def _opening_ready(self, r: Round) -> bool:
        def gone() -> bool:   # (backed out of, the tee come, or commentary off)
            return (self._load_passed() or not self.commentary_on
                    or (self._booth_wanted is not None and self._booth_wanted[0] != "on"))   # (an off waiting)
        if gone() or not (people := self._people(r)) or not await self._closer_done() or gone():
            return False
        key = (r.uuid, 1)
        load = self._load_hole = (r.uuid, r.course, time.monotonic())
        self._load_mark = None
        self.ai.in_play = lambda hole: hole == key and self._load_hole is load
        self.ai.select(*key, people)
        self._load_asking = load
        try:
            await self.ai.admit()
        finally:
            if self._load_asking is load:   # (not another load's, asked for since this one was left)
                self._load_asking = None
                self._take_up_booth()   # (a change held as it was asked: now, unless it's bought)
        if self._load_hole is not load:   # (backed out of, or the tee came, as it was asked)
            if self.ai.hole == key and (self.round is None or self.round.ended):
                self.ai.leave()
            return False
        # (bought or not, a load with no tee for it ends: a change waiting for its hole isn't held for ever)
        asyncio.get_running_loop().call_later(self.cfg.commentary.preround_ttl_seconds, self._load_expired, load)
        if self.ai.hole == key and self.ai.ticket and not self.ai.suppressed("opener"):
            # The round's record begins with its load: what's said over it is the round's, as it's said.
            self._begin_loaded(r.uuid, r)
            self._load_mark = self.speech.exchange_mark() if self.speech is not None else None
            log.info("Hole 1 admitted as %s loads (%d player(s)): the opener airs over the load", r.course, people)
            return True
        log.info("Hole 1 not admitted as %s loads; the opener waits for the first drive", r.course)
        return False

    async def _closer_done(self) -> bool:
        """The last round's closer written and voiced (on its own ticket): a load's settings and hole 1
        wait for it. False: still being written after SIGN_OFF_WAIT_S."""
        if not self._signed_off.is_set():
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._signed_off.wait(), SIGN_OFF_WAIT_S)
            if not self._signed_off.is_set():
                return False
        if self.ai.hole is not None and self.round is not None and self.ai.hole[0] == self.round.uuid:
            await self._drain_speech(10)
        return True

    def _begin_loaded(self, uuid: str, r: Round) -> None:
        """The record of a round started from GSPro's setup: a new round, never a stopped booth's continued."""
        if self.store.roll_session_if_idle():
            log.info("Booth idle for hours: the round loading on %s starts a new session (%s)", r.course,
                     self.store.session_id)
            self.state.shots.clear()
        self.store.begin_round(uuid, course=r.course, players=dict(r.roster), seats=r.slot_names, fresh=True)

    def _load_played(self, load: tuple[str, str | None, float]) -> bool:
        """A shot recorded in the load's round (its tee late in being read): it's that round's, not left."""
        return self.store.db.execute("SELECT 1 FROM shots WHERE record_uuid = ? LIMIT 1", (load[0],)).fetchone() is not None

    def _load_expired(self, load: tuple[str, str | None, float]) -> None:
        if self._load_hole is load and (self.round is None or self.round.ended) and not self._load_played(load):
            self._end_load("no tee for it", expired=True)

    async def _connect_booth(self, sleep=None, recheck: bool = False):
        """Until the cloud says this bay has commentary: asked again every NO_BOOTH_S while it has
        none (and as a round starts), sooner after a failure. `recheck`: on, asked again as a round
        starts, where a failed ask isn't an answer and changes nothing."""
        sleep = sleep or self._wait_recheck
        delay = 1
        while not self.ai.stopped:
            self._recheck.clear()   # (a round starting while this is asked: asked again)
            try:
                await self.ai.sync()
            except Quiet as exc:
                answer = isinstance(exc, (NoBooth, FinishOnly))   # (the cloud's word, not a failed ask)
                if recheck and not answer:
                    if self.ai.stopped:   # (the pairing gone: nothing more to say, now or later)
                        self._pairing_gone(str(exc))
                    return
                recheck = False
                reason = refusal_reason("league_suspended") if self.ai.suspended.is_set() else str(exc)
                state = "unavailable"
                if isinstance(exc, NoBooth):
                    state = await self._why_no_booth()
                    if state == "off_bay":
                        reason = OFF_BAY
                    elif self._why and self._why[0] == "suspended":
                        reason = refusal_reason("league_suspended")
                self._booth_state(state, reason)
                if self.ai.stopped:
                    return
                await sleep(NO_BOOTH_S if answer else delay)
                delay = 1 if answer else min(delay * 2, 300)
            else:
                self._why = None
                self._booth_state("on", self.ai.plan)
                return

    async def _why_no_booth(self) -> str:
        if self._why is None or self.ai.clock() - self._why[1] >= WHY_S:
            self._why = (await self.ai.why_no_booth(), self.ai.clock())
        return "unavailable" if self._why[0] == "suspended" else self._why[0]

    async def _wait_recheck(self, delay: float) -> None:
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._recheck.wait(), delay)

    def _booth_state(self, state: str, why: str | None) -> None:
        """What the cloud said of commentary: told to the tray and logged as it changes, and taken up
        now, or once the hole in play is over (never mid-hole)."""
        was, self._booth = self._booth, state
        on = state == "on"
        if on and was != "on":
            log.info("Commentary now available: %s", why)
        elif was == "on" and not on:
            log.info("Commentary stopped: %s", why)
        if on and self._booth_taken == "on":
            self._booth_wanted = None   # (on all along, or an off still waiting for the hole to end)
        else:
            # Off takes effect at once unless this booth has commentary taken up (the hole in play keeps it).
            self._booth_wanted = (state, why)
            self._take_up_booth(now=not on and self._booth_taken != "on")
        self._tell_tray()

    def _tell_tray(self) -> None:
        # What's taken up shows: commentary on for the hole in play stays on (it can still be muted) till
        # the off is taken up, and one granted mid-hole shows once it starts, next hole (the first one too:
        # till then the tray's still asking).
        taken = self._booth_taken
        said = taken if taken == "on" or (self._booth == "on" and taken is not None) else self._booth
        if taken is None and said == "on":
            return
        if said is not None:   # (off_web: the website's booth settings, not a mute or the overlay)
            cloud_booth.set_commentary(self.cfg.log_dir, "off_web" if said == "on"
                                       and not self.cfg.commentary.enabled else said)

    def _mid_hole(self) -> bool:
        if (self._load_hole is not None and self.ai.hole == (self._load_hole[0], 1)
                and (self.ai.ticket or self._load_asking is self._load_hole)):   # (bought, or being bought, as it loads)
            return True
        r = self.round
        if r is not None and r.ended:   # (its closer still to be voiced on the last hole's ticket)
            return self.ai.hole is not None and self.ai.hole[0] == r.uuid
        return r is not None and self._confirmed == (r.uuid, r.seq)

    def _take_up_booth(self, now: bool = False) -> None:
        if self._booth_wanted is None or (self._mid_hole() and not now):
            return
        (state, why), self._booth_wanted = self._booth_wanted, None
        self._booth_taken = state
        self._tell_tray()
        if state == "on":
            self.commentary_unavailable = None
            self.health.clear("commentary.unavailable", why="Booth allowance available")
            self._ai_issue(None)
            self.set_commentary(self._want_air)
            return
        self.commentary_unavailable = why
        if self.commentary_on:
            super().set_commentary(False)
        self.ai.ready = False
        self._ai_issue(why)
        if self.cfg.health.enabled:
            self.health.raise_issue("commentary.unavailable", "warn", f"{why}. Recording only.")

    def _pairing_gone(self, why: str) -> None:
        self._booth_state("unavailable", why)
        self._booth_wanted = ("unavailable", why)
        self._take_up_booth(now=True)

    async def _monitor_booth(self):
        await self._connect_booth()
        while not self.ai.stopped:
            waits = [asyncio.ensure_future(self._recheck.wait()), asyncio.ensure_future(self.ai.suspended.wait())]
            try:
                await asyncio.wait(waits, timeout=ON_RECHECK_S, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waits:
                    w.cancel()
            if self.ai.suspended.is_set():
                await asyncio.sleep(300)
                await self._connect_booth()
            else:
                await self._connect_booth(recheck=True)
        if not self.ai.closed and self._booth_taken != "unavailable":   # (found gone by a hole's ask, say)
            self._pairing_gone(self.ai.quiet or "Booth pairing changed or removed (not_paired)")

    async def _watch_mute(self, path: str) -> None:
        while True:
            muted = os.path.exists(path)
            if muted != self._muted:
                self._muted = muted
                log.info("Commentary %s from the tray", "muted" if muted else "unmuted")
                self.set_commentary(self._want_air)
            await asyncio.sleep(MUTE_POLL_S)

    async def run(self) -> None:
        log.info("Checking booth allowance; recording while RoundLocker Cloud answers")
        tasks = [asyncio.create_task(self._monitor_booth(), name="booth-sync")]
        if mute := appdir.env("MUTE_FILE"):
            tasks.append(asyncio.create_task(self._watch_mute(mute), name="booth-mute"))
        try:
            await super().run()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.ai.close()
