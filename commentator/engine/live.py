"""The live stream.

Part of Engine (commentator/engine/core.py), which is these parts together."""
import asyncio
import threading
import time
from pathlib import Path

from .common import log

# A stream put on air by the setup screen (_live_preroll) with no round started stops this long after
# the setup screen was last seen (and the last shot): a setup left for the menus, or GSPro closed, isn't
# a round on its way, and in cloud mode every minute on air counts against the account's allowance.
PREROLL_IDLE_SECONDS = 5 * 60
# Practice mode on screen with the booth's stream still on: OBS is asked to stop no more often than this.
PRACTICE_STOP_RETRY_SECONDS = 30


class LiveMixin:
    """The live stream."""

    def _live_on(self) -> bool:
        lv = self.cfg.live
        return lv.enabled and bool(self.cfg.publish.bucket or lv.local_keep_days or self._live_cloud_profile()) \
            and self.cfg.source.type != "replay"

    @staticmethod
    def _live_cloud_profile():
        """Paired with RoundLocker Cloud (a pairing it still accepts): the stream goes there (cloud_stream)."""
        from .. import cloud

        prof = cloud.startup
        return prof if prof is not None and not prof.problem else None

    def _live_mirrors(self) -> list:
        return [m for m in (self.live_mirror, self.live_local, self.live_cloud) if m is not None]

    def _obs(self):
        from ..live_stream import Obs

        return Obs(self.cfg.live.obs_host, self.cfg.live.obs_port)

    def _start_live(self) -> None:
        """Mirror OBS's stream folder to the bucket, and keep it on the PC, for as long as the booth runs."""
        from .. import live_stream

        lv, p = self.cfg.live, self.cfg.publish
        if not self._live_on():
            if p.enabled and p.bucket and self.cfg.source.type != "replay":
                # Turned off since it last ran: take the Live tab off the page.
                def remove() -> None:
                    try:
                        from .. import backend

                        live_stream.remove(p.bucket, p.prefix, backend.s3(p.region))
                    except Exception as e:
                        log.info("Live stream: couldn't remove the Live tab: %s", e)
                threading.Thread(target=remove, name="live-remove", daemon=True).start()
            return
        if lv.launch_obs:
            try:
                if live_stream.launch_obs(lv.obs_path):
                    log.info("Started OBS for the live stream")
            except Exception:
                log.exception("Starting OBS failed")
        from ..local_video import LocalRecorder

        status = Path(self.cfg.log_dir) / "live.json"
        if p.bucket:
            try:
                from .. import backend

                client = backend.s3(p.region)
                self.live_mirror = live_stream.Mirror(lv.dir, p.bucket, p.prefix, lv.playlist, client,
                                                      status_file=status, keep_days=lv.keep_days)
            except Exception:
                log.exception("The live stream can't upload")
        if prof := self._live_cloud_profile():
            try:
                self.live_cloud = self._cloud_stream(prof)
            except Exception:
                log.exception("The live stream can't go to RoundLocker Cloud")
            # Its members' chat on the Live tab, which the booth reads and answers as the page's.
            if self.live_cloud is not None and self.chat is None and self.cfg.chat.enabled \
                    and not self.cfg.canned.model_free:
                from ..cloud_chat import CloudChat

                self.chat = CloudChat(self.live_cloud)
                asyncio.get_running_loop().create_task(self._chat_loop(), name="chat")
        try:
            if lv.local_keep_days:
                # Its own pass over OBS's folder, so the bucket (the internet down, its start-up tidy
                # retrying) never holds up the copy here.
                self.live_local = live_stream.Mirror(lv.dir, None, playlist=lv.playlist,
                                                     status_file=None if self.live_mirror else status,
                                                     local=LocalRecorder(lv.local_dir, lv.local_keep_days))
            mirrors = self._live_mirrors()
            for m in mirrors:
                m.peers = [o for o in mirrors if o is not m]
                m.start()
        except Exception:
            log.exception("The live stream's mirror didn't start")
            return
        asyncio.get_running_loop().create_task(self._live_idle_watch(), name="live-idle")

    def _cloud_stream(self, prof):
        """The stream's copy for RoundLocker Cloud, sent with this booth's pairing (and only while the
        stored pairing is still that one)."""
        from .. import cloud, cloud_booth
        from ..cloud_stream import CloudStream

        identity = cloud.identity(prof.rec)

        def cloud_of() -> cloud.Cloud:
            cl = cloud.Cloud(cloud.store(), expect=prof.bound)
            if cl.identity != identity:
                raise cloud.PairingChanged("this PC's RoundLocker Cloud pairing changed; restart RoundLocker to use it")
            return cl
        return CloudStream(self.cfg.live.dir, cloud_of, playlist=self.cfg.live.playlist,
                           issues=cloud_booth.set_stream_issues,
                           status_file=Path(self.cfg.log_dir) / "live.json")

    def _live_round_start(self) -> None:
        self._live_last_shot, self._live_resume_on_shot = time.monotonic(), False
        self._live_prerolled = self._live_preroll_stopped = self._live_practice_setup = False
        self._live_gen += 1
        if not (self._live_on() and self.cfg.live.with_rounds):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return   # a round started outside the booth's loop (tests)
        if self._live_stop_task and not self._live_stop_task.done():
            self._live_stop_task.cancel()   # back-to-back rounds: stay on air
        loop.create_task(self._live_call("start", adopt=True), name="live-start")

    def _live_preroll(self) -> None:
        """On the setup screen for a course: on air now, so a tee shot struck the moment the course
        loads (before the round's own start, a few seconds on) is on the recording. Straight from the
        last round, its stream stays on. No round following, the idle stop takes it off again (and a
        recording with no shots isn't kept). Not for practice mode's setup: practice is never streamed."""
        if not (self._live_on() and self.cfg.live.with_rounds) or self._round_on():
            return
        if self._live_practice_setup:
            self._live_preroll_stopped = True   # (backed out to a round's setup: _live_setup_up puts it on air)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._live_stop_task and not self._live_stop_task.done():
            self._live_stop_task.cancel()
        self._live_last_shot = self._live_setup_at = time.monotonic()
        restart = self._live_preroll_stopped
        self._live_prerolled, self._live_preroll_stopped = True, False
        self._live_preroll_owned = False
        self._live_gen += 1
        gen = self._live_gen
        carried = self._live_booth_on   # the last round's stream, kept on for this setup

        async def start() -> None:
            changed = await self._live_call("start")
            if gen != self._live_gen:
                return   # a round started (or another setup) meanwhile
            # Already on by hand: the tray's stream, left to the 20-minute rule.
            self._live_preroll_owned = bool(changed) or carried
            if changed is None and restart:
                # OBS didn't answer: the setup screen still up a little later tries again.
                self._live_preroll_stopped, self._live_restart_at = True, time.monotonic() + 30
        loop.create_task(start(), name="live-preroll")

    def _live_setup_up(self) -> None:
        """The setup screen is up (each poll that reads its Play button): a round may still follow, so a
        setup's stream stays on. Back on it after the pre-round stop took that stream off, on air again.
        Practice mode's setup screen isn't a round on its way."""
        if self._live_practice_setup:
            return
        self._live_setup_at = time.monotonic()
        if self.live_cloud is not None:
            self.live_cloud.setup_seen()   # (its link requests say so; a stream it refused as idle asked again)
        self._live_track_booth()   # (sooner than the idle watch: a stream the tray replaces moments on isn't the booth's)
        if self._live_preroll_stopped and not self._round_on() and time.monotonic() >= self._live_restart_at:
            log.info("Live stream: back on the setup screen, on air again")
            self._live_preroll()

    def _note_practice_list(self, title: str, on_list: bool) -> None:
        """Which course list GSPro's setup screen comes from, by the title at its top left: practice mode's
        ("ON COURSE PRACTICE") leads to the same setup screen as a round's. A round's list (`on_list`) or
        the main menu ("GSPRO") ends it; anything else read there (the setup screen's own title) says
        nothing. Wrongly set, a round's stream only waits for the round's start."""
        title = " ".join(title.lower().split())
        if "practice" in title:
            if not self._live_practice_setup:
                log.info("GSPro's practice course list is up: no live stream for its setup")
            self._live_practice_setup = True
            if self._live_prerolled and not self._round_on():
                self._live_practice()   # (a round's setup backed out of: its stream isn't for practice's)
        elif on_list or title == "gspro":
            self._live_practice_setup = False

    def _live_practice(self) -> None:
        """Practice mode is on screen: the booth's stream (a setup's, or a round's left for practice) goes
        off air at once. One started by hand is left on."""
        now = time.monotonic()
        if not (self._live_booth_on and self._live_on() and self.cfg.live.with_rounds) \
                or now - self._live_practice_at < PRACTICE_STOP_RETRY_SECONDS:
            return
        if self._live_prerolled and not self._live_preroll_owned:
            return   # (on by hand before the setup screen came up)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._live_practice_at = now
        if self._live_stop_task and not self._live_stop_task.done():
            self._live_stop_task.cancel()   # (the last round's: it mustn't stop one started by hand after this)
        self._live_resume_on_shot = self._round_on()   # (a round still open: its next shot puts it back on)
        gen = self._live_gen

        async def stop() -> None:
            log.info("Live stream: GSPro is in practice mode, stopping it")
            if await self._live_call("stop") is None:
                return   # (OBS didn't answer: tried again PRACTICE_STOP_RETRY_SECONDS on)
            self._live_practice_at = float("-inf")
            if gen == self._live_gen and self._live_prerolled:
                # A round's setup screen seen again puts its stream back on.
                self._live_preroll_stopped, self._live_prerolled = True, False
        loop.create_task(stop(), name="live-practice")

    def _live_label(self) -> str | None:
        """The round on the stream, for the Round replays tab: course, then who's playing."""
        r = self.round
        if r is None:
            return None
        names = list(dict.fromkeys(p for side in r.sides for p in (side.players or side.gspro)))
        kind = "" if r.is_league else "tournament" if r.is_tournament else "practice"
        return " · ".join(x for x in (r.course or "Round", ", ".join(names), kind) if x)

    def _live_mark(self, replace: bool = False) -> None:
        if label := self._live_label():
            for m in self._live_mirrors():
                m.mark(label, replace=replace)

    async def _live_call(self, what: str, adopt: bool = False) -> bool | None:
        """Starts or stops OBS's output: whether that changed it (None: the call failed). adopt: a round's
        start, which makes a stream already on by hand the booth's."""
        if what == "start" and self._round_on():
            self._live_mark()
        obs = self._obs()
        pc = self.live_local or self.live_mirror
        asked_at = pc.clock() if pc is not None else None

        def call() -> bool:
            # One at a time, in order: a stop already under way when the next round starts (its task
            # cancelled, its thread not) must finish before that round's start looks at OBS.
            with self._obs_lock:
                if what == "start" and (device := self.cfg.live.game_sound_device):
                    try:
                        from ..obs_setup import game_sound

                        game_sound(obs, device, self.cfg.live.game_sound_db)
                    except Exception as e:
                        log.warning("Live stream: couldn't check OBS's game sound: %s", e)
                return getattr(obs, what)()
        was_on = self._live_booth_on
        try:
            if what == "stop":
                self._live_booth_on = False   # (its task can be cancelled while the stop goes ahead)
            changed = await asyncio.to_thread(call)
            if changed:
                log.info("Live stream: OBS output %s", "started" if what == "start" else "stopped")
            if what == "start" and (changed or adopt):
                self._live_booth_on, self._live_booth_session = True, None
                self._live_booth_after = asked_at if changed else None
                self._live_track_booth()
                if self._live_booth_session is None and pc is not None:
                    asyncio.get_running_loop().create_task(self._live_bind_booth(self._live_booth_after), name="live-bind")
            return changed
        except Exception as e:
            log.warning("Live stream: couldn't %s OBS's output: %s", what, e)
            if what == "stop":
                self._live_booth_on = was_on
            return None

    def _round_on(self) -> bool:
        return self.round is not None and not self.round.ended and not self._round_end_queued

    def _live_shot(self) -> None:
        self._live_last_shot = time.monotonic()
        if not self._live_resume_on_shot or not self._round_on():
            return
        self._live_resume_on_shot = False
        log.info("Live stream: a shot after the idle stop, back on")
        asyncio.get_running_loop().create_task(self._live_call("start"), name="live-resume")

    async def _live_idle_watch(self, every: float = 30.0) -> None:
        """A stream left on, a round abandoned on a hole: off after live.idle_minutes with no shots. One
        the setup screen put on air with no round started: off PREROLL_IDLE_SECONDS after that screen
        was last seen (sooner, should live.idle_minutes be shorter)."""
        while True:
            await asyncio.sleep(every)
            idle = self.cfg.live.idle_minutes * 60
            m = self.live_local or self.live_mirror or self.live_cloud   # the PC's copy: the bucket's can lag (or be stuck)
            session = m.session if m is not None else None
            self._live_track_booth()
            if not idle or session is None or session == self._live_idle_session:
                continue
            now = time.monotonic()
            # From its last shot, or from when it went on air (by hand, long after the last shot).
            quiet = min(now - self._live_last_shot, m.clock() - m.since)
            preround = self._live_prerolled and self._live_preroll_owned and self._live_booth_on \
                and not self._round_on()
            if preround:
                away = min(now - self._live_setup_at, quiet)
                if away < min(idle, PREROLL_IDLE_SECONDS):
                    continue
                log.info("Live stream: no round started %.0f minutes after the setup screen was left, stopping it",
                         away / 60)
                self._live_prerolled, self._live_preroll_stopped = False, True
            elif quiet < idle:
                continue
            else:
                log.info("Live stream: no shots for %.0f minutes, stopping it", quiet / 60)
            before = self._live_idle_session
            self._live_idle_session = session
            self._live_resume_on_shot = self.cfg.live.with_rounds and self._round_on()
            gen = self._live_gen
            if await self._live_call("stop") is None and gen == self._live_gen:
                # OBS didn't answer: maybe still on air, so the next pass tries again. (Still counted as
                # stopped for a shot and the setup screen: should it have stopped, they restart it.)
                self._live_idle_session = before
                if preround:
                    self._live_prerolled = True

    async def _live_bind_booth(self, after: float | None) -> None:
        """The booth's output's session, as soon as the PC-side mirror sees it begin (a segment or two):
        not left to the next idle pass, by when the tray could have replaced it."""
        for _ in range(120):
            await asyncio.sleep(0.5)
            if not self._live_booth_on or self._live_booth_after != after or self._live_booth_session is not None:
                return
            self._live_track_booth()

    def _live_track_booth(self) -> None:
        """The booth's output still on air, by the PC-side mirror: once its session's seen, a different
        one (or none) means OBS's output stopped or was replaced by the tray's."""
        pc = self.live_local or self.live_mirror
        if pc is None or not self._live_booth_on:
            return
        if self._live_booth_session is None:
            if pc.session is not None and (self._live_booth_after is None or pc.since >= self._live_booth_after):
                self._live_booth_session = pc.session
        elif pc.session != self._live_booth_session:
            self._live_booth_on, self._live_booth_session = False, None

    def _schedule_live_stop(self) -> None:
        """Off air once the sign-off has aired, and a little after."""
        self._live_mark(replace=True)   # the course and players as the round ended, read in full by now
        if not (self._live_on() and self.cfg.live.with_rounds) or self._live_prerolled:
            return   # (the next round's setup is on air already: its round, or the idle stop, ends it)
        if self._live_stop_task and not self._live_stop_task.done():
            self._live_stop_task.cancel()

        async def stop() -> None:
            await self._drain_speech(120)
            await asyncio.sleep(self.cfg.live.stop_after_seconds)
            await self._live_call("stop")

        self._live_stop_task = asyncio.create_task(stop(), name="live-stop")
