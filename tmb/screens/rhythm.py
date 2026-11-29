"""Rhythm meta screens: song list, latency calibration, key config."""
from __future__ import annotations

from statistics import median

from ..ansi import Screen as Buffer, C, text_width
from ..events import (KeyEvent, ENTER, SPACE, TAB, BACKSPACE, is_exit,
                      UP, DOWN, LEFT, RIGHT)
from ..ui import (center_text, draw_box, draw_button, draw_menu_row,
                  draw_search_field, draw_search_result_row, matches,
                  QUERY_MAX)

# Auto-repeat debounce for the calibration screen on legacy terminals (no
# key-up events: POSIX/macOS conventions; Windows and kitty report releases
# and never reach this path). Below the note spacings (0.6-2.4 s), so genuine
# taps are never swallowed, but not above the OS repeat delay (0.5-0.66 s) —
# raising it that far would eat real taps instead. A physical hold can
# therefore still land ONE phantom sample (the first repeat, +0.5 s or so);
# the median over 12 samples tolerates a single outlier, and the pre-debounce
# behaviour was a dozen garbage samples.
REPEAT_TIMEOUT = 0.3
from .base import Screen
from .. import songs


class RhythmMenuScreen(Screen):
    """Two panes: a wide song selector and a compact settings column.

    The song list is grouped under 内置音乐 / 外部音乐 headers; the external
    packs below are .tmbp files (chart + audio) from external_songs/ and are
    gated on their audio being decoded, like built-in songs gate on buffer
    pre-rendering. '/' opens a live search over both groups; a group's header
    stays visible as long as any song under it matches.
    """

    def enter(self, **kw):
        self.focus = 0  # 0 = songs, 1 = functions
        self.song_index = 0
        self.function_index = 0
        self.function_ids = ["rhythm_calib", "rhythm_keys"]
        self._pending_song = None
        self._pending_pack = None
        self.notice = ""
        self.notice_fg = C.red
        self.searching = False
        self.query = ""
        self.app.external.refresh()
        self._rebuild()

    def _rebuild(self) -> None:
        ext = self.app.external
        self.all_rows: list = [("header", "rhythm.builtin")]
        self.all_rows += [("song", sid, None) for sid in songs.RHYTHM_ORDER]
        self.all_rows.append(("header", "rhythm.external"))
        if ext.packs:
            self.all_rows += [("song", pack.id, pack) for pack in ext.packs]
        else:
            self.all_rows.append(("hint", "rhythm.external_empty"))
        self._apply_query()

    def _song_aliases(self, row) -> list:
        sid, pack = row[1], row[2]
        if pack is not None:
            return [pack.title_zh, pack.title_en, pack.artist, pack.id]
        song = songs.SONGS[sid]
        return [song.title_zh, song.title_en, sid]

    def _apply_query(self) -> None:
        """Recompute the visible rows from the query, keeping group headers.

        While filtering, a group's header only appears when at least one song
        under it matches, and the empty-external hint is dropped.
        """
        q = self.query.casefold()
        rows: list = []
        if q:
            header = None
            header_shown = False
            for r in self.all_rows:
                if r[0] == "header":
                    header, header_shown = r, False
                elif r[0] == "song" and matches(q, self._song_aliases(r)):
                    if header is not None and not header_shown:
                        rows.append(header)
                        header_shown = True
                    rows.append(r)
        else:
            rows = self.all_rows
        self.rows = rows
        self.song_rows = [i for i, r in enumerate(rows) if r[0] == "song"]
        self.song_ids = [rows[i][1] for i in self.song_rows]
        self.row_of_song = {row: idx for idx, row in enumerate(self.song_rows)}
        self.song_total = sum(1 for r in self.all_rows if r[0] == "song")
        self.song_index = min(self.song_index, max(0, len(self.song_rows) - 1))
        self.row_scroll = 0

    def _move(self, step: int) -> None:
        if self.focus == 0:
            n = len(self.song_rows)
            if n:
                self.song_index = (self.song_index + step) % n
        else:
            self.function_index = ((self.function_index + step)
                                   % len(self.function_ids))

    def _start_song(self, index: int) -> None:
        self.focus = 0
        self.song_index = index
        if not self.song_rows:
            return
        sid, pack = self.rows[self.song_rows[index]][1:]
        if pack is None:
            if self._song_ready(sid):
                self._pending_song = None
                self._pending_pack = None
                self.app.navigate("rhythm_game", song=sid)
                return
            # A pack left pending from an earlier Enter must not win once the
            # user has picked a built-in song: update() branches on
            # _pending_pack first and would start that pack when it decoded.
            self._pending_song = sid
            self._pending_pack = None
            # A queued notice belonged to a pack; this choice replaces it.
            self.notice = ""
            timbre, midis = self._song_audio(sid)
            self.audio.preload(timbre, midis)
            return
        ext = self.app.external
        if not ext.can_decode(pack):
            self.notice = self.theme.t("rhythm.need_ffmpeg")
            self.notice_fg = C.red
            return
        self.notice = ""
        if ext.is_ready(pack.id):
            self._pending_song = None
            self._pending_pack = None
            self.app.navigate("rhythm_game", song=pack.id, pack=pack)
            return
        self._pending_song = pack.id
        self._pending_pack = pack
        if not ext.start_decode(pack.id):
            # Another pack's decode holds the single slot; ours starts when
            # it finishes (update's healing path fires it). Say so, or the
            # silent wait is indistinguishable from a hang — and the loading
            # overlay shows the OTHER pack's progress meanwhile.
            self.notice = self.theme.t("rhythm.decode_queued")
            self.notice_fg = C.cyan

    def _song_audio(self, sid: str):
        song = songs.SONGS[sid]
        timbre = song.timbre or self.config.timbre
        midis = sorted({n.midi for n in song.notes})
        return timbre, midis

    def _song_ready(self, sid: str) -> bool:
        # Headless/offline runs have no playback thread to stall, so they can
        # start immediately; the gate is for real audio.
        if not self.audio.realtime:
            return True
        timbre, midis = self._song_audio(sid)
        return self.audio.is_preloaded(timbre, midis)

    def update(self, dt: float) -> None:
        sid = self._pending_song
        if sid is None:
            return
        pack = self._pending_pack
        if pack is None:
            if self._song_ready(sid):
                self._pending_song = None
                self.app.navigate("rhythm_game", song=sid)
                return
            # Healing: if the last request ran to completion but the gate is
            # still shut, kick preload again instead of waiting forever.
            active, done, total = self.audio.preload_status()
            if not active and total > 0 and done >= total:
                timbre, midis = self._song_audio(sid)
                self.audio.preload(timbre, midis)
            return
        ext = self.app.external
        if ext.is_ready(pack.id):
            self._pending_song = None
            self._pending_pack = None
            self.app.navigate("rhythm_game", song=pack.id, pack=pack)
            return
        err = ext.error(pack.id)
        if err:
            self._pending_song = None
            self._pending_pack = None
            self.notice = self.theme.t("rhythm.external_error", msg=err)
            self.notice_fg = C.red
            return
        # Healing: a decode request that neither finished nor errored is dead.
        active, _done, _total = ext.status()
        if not active and ext.start_decode(pack.id):
            self.notice = ""  # the queued decode is finally running

    def exit(self) -> None:
        self._pending_song = None
        self._pending_pack = None

    def _start_function(self, index: int) -> None:
        self.focus = 1
        self.function_index = index
        self._pending_song = None
        self._pending_pack = None
        self.app.navigate(self.function_ids[index])

    def _activate(self) -> None:
        if self.focus == 0:
            if self.song_rows:
                self._start_song(self.song_index)
        else:
            self._start_function(self.function_index)

    def handle_key(self, ev: KeyEvent) -> None:
        if not ev.pressed:
            return
        k = ev.key
        if self.searching:
            if is_exit(k):
                # Esc cancels the search itself; a second Esc leaves the menu.
                self.searching = False
                self.query = ""
                self._apply_query()
                return
            if k == BACKSPACE:
                self.query = self.query[:-1]
                self._apply_query()
                return
            if k == SPACE:
                self.query = (self.query + " ")[-QUERY_MAX:]
                self._apply_query()
                return
            if len(k) == 1:
                self.query = (self.query + k)[-QUERY_MAX:]
                self._apply_query()
                return
            if k == UP:
                self._move(-1)
            elif k == DOWN:
                self._move(1)
            elif k == ENTER:
                self._activate()
            return
        if k == "/":
            self.focus = 0  # search always targets the song list
            self.searching = True
        elif is_exit(k):
            self.app.navigate("menu")
        elif k in (LEFT, RIGHT, TAB):
            self.focus = 1 - self.focus
        elif k == UP:
            self._move(-1)
        elif k == DOWN:
            self._move(1)
        elif k in (ENTER, SPACE):
            self._activate()

    # Drawing -----------------------------------------------------------------

    def _draw_header(self, scr: Buffer, x: int, y: int, w: int,
                     key: str, th) -> None:
        h = th.border.h
        line = "%s %s " % (h * 2, th.t(key))
        rest = max(0, w - text_width(line))
        scr.text(x, y, line + h * rest, C.yellow, None, True)

    def draw(self, scr: Buffer) -> None:
        self.hits.clear()
        th = self.theme
        w, h = scr.w, scr.h
        if w < 16 or h < 7:
            if w and h:
                center_text(scr, min(h - 1, h // 2), th.t("rhythm.title"),
                            C.yellow, None, True)
            return

        total_w = min(w - 4, 100)
        gap = 2
        usable = total_w - gap
        song_w = (usable * 2) // 3
        function_w = usable - song_w
        x = (w - total_w) // 2
        top = 2
        box_h = h - top - 2
        rows = max(0, box_h - 2)
        song_active = self.focus == 0

        draw_box(scr, x, top, song_w, box_h, th,
                 fg=C.cyan if song_active else C.dim,
                 title=th.t("rhythm.list"),
                 title_fg=C.yellow if song_active else C.gray)
        fx = x + song_w + gap
        draw_box(scr, fx, top, function_w, box_h, th,
                 fg=C.cyan if not song_active else C.dim,
                 title=th.t("rhythm.functions"),
                 title_fg=C.yellow if not song_active else C.gray)

        lang = th.lang
        list_rows = rows
        list_y = top + 1
        if self.searching:
            fw = draw_search_field(scr, x + 1, list_y, song_w - 2, self.query, th)
            if len(self.song_rows) != self.song_total and fw + 7 <= song_w - 2:
                scr.text(x + 1 + fw + 1, list_y,
                         "%d/%d" % (len(self.song_rows), self.song_total), C.dim)
            list_y += 1
            list_rows = max(0, rows - 1)
        sel_row = self.song_rows[self.song_index] if self.song_rows else 0
        if sel_row < self.row_scroll:
            self.row_scroll = sel_row
        if list_rows and sel_row >= self.row_scroll + list_rows:
            self.row_scroll = sel_row - list_rows + 1
        for r in range(list_rows):
            i = self.row_scroll + r
            if i >= len(self.rows):
                break
            y = list_y + r
            row = self.rows[i]
            if row[0] == "header":
                self._draw_header(scr, x + 1, y, song_w - 2, row[1], th)
            elif row[0] == "hint":
                scr.text(x + 3, y, "  " + th.t(row[1]), C.dim)
            else:
                idx = self.row_of_song[i]
                item = row[2] or songs.SONGS[row[1]]
                if self.searching:
                    # Full name in both languages, matches highlighted.
                    draw_search_result_row(
                        scr, x + 1, y, song_w - 2, item.title(lang),
                        item.title("en" if lang == "zh" else "zh"),
                        self.query, song_active and idx == self.song_index, th,
                        hits=self.hits,
                        action=(lambda k=idx: self._start_song(k)),
                    )
                else:
                    draw_menu_row(
                        scr, x + 1, y, song_w - 2, item.title(lang),
                        song_active and idx == self.song_index, th,
                        fg=C.white if song_active else C.gray, hits=self.hits,
                        action=(lambda k=idx: self._start_song(k)),
                    )
        if self.searching and not self.song_rows:
            scr.text(x + 3, list_y, th.t("search.no_match"), C.dim)

        labels = [th.t("rhythm.calibration"), th.t("rhythm.keys")]
        for i, label in enumerate(labels[:rows]):
            draw_menu_row(
                scr, fx + 1, top + 1 + i, function_w - 2, label,
                not song_active and i == self.function_index, th,
                fg=C.white if not song_active else C.gray, hits=self.hits,
                action=(lambda idx=i: self._start_function(idx)),
            )

        if self.notice:
            center_text(scr, h - 2, self.notice, self.notice_fg)
        else:
            center_text(scr, h - 2, th.t("rhythm.menu_hint"), C.dim)


LANE_FG = (C.cyan, C.green, C.yellow)  # matches the game's PALETTE order


class RhythmCalibScreen(Screen):
    # A hit's offset is only observable modulo the note spacing: judged to
    # the NEAREST note, anything later than half a spacing folds onto the
    # next one and flips sign (a true +500 ms reads as -100 ms on the 0.6 s
    # lane — on high-latency machines every press was "judged as the next
    # note"). The lanes play ONE clean beat — right lane every beat, middle
    # every 2nd, left every 4th, all on the same grid — so the field reads
    # like a drum pattern instead of three interleaved polyrhythms. The
    # sparse left lane is what sees past the fold: its samples pin the
    # offset modulo 2.4 s, unique within ±1.15 s, while the dense right
    # lane keeps the pulse and refines the median. Because the classes nest
    # (2.4 = 4 x 0.6), right/middle votes alone cannot tell L from L+1.2 —
    # the resolver lets the sparsest sampled lane veto candidates, and a run
    # only counts when every lane was hit at least once.
    GAPS = (2.4, 1.2, 0.6)  # left, middle, right: a note every 4/2/1 beats
    PITCH = (80, 84, 88)    # one voice per lane: low left, bright right
    TARGET = 12
    SEARCH = 1.15   # < lcm(GAPS) / 2 = 1.2: the coarsest-lane answer is unique
    APPROACH = 1.6  # seconds a falling note stays visible (game default)
    FLASH = 0.15    # seconds a lane stays lit after a hit
    # Arm the click this far before its beat. The engine holds the voice
    # silent for `delay` samples, so the onset lands on the mixer sample that
    # reaches the beat instead of on whichever frame crossed it -- the same
    # way songs.SongPlayer places melody notes (50 ms lookahead). Without it
    # the calibration reference carries a frame of polling plus the mixer's
    # next chunk (~10-15 ms) that the game's notes do not, so the measured
    # offset comes out that much too large and players are judged early.
    LOOKAHEAD = 0.05

    def enter(self, **kw) -> None:
        self.clock = 0.0
        self.offsets = []
        self._samples: list = []  # (folded offset, lane gap) per hit
        self.est = None
        self.last_off = None
        self.done = False
        self.status = ""
        self.status_fg = C.green
        self._held: set = set()
        self._last_tap: dict = {}
        self._next = [1, 1, 1]    # first note not yet passed, per lane (drawing)
        self._sched = [1, 1, 1]   # first note not yet armed, per lane (audio)
        self._flash = [0.0, 0.0, 0.0]
        self._lane_hits = [0, 0, 0]
        # The click is a short synth buffer but the first one costs 5-8 ms to
        # render; doing that on the beat would arm the very first click late.
        self.audio.warm("bit", self.PITCH)
        keys = list(self.config.rhythm_keys)
        if len(keys) < 3:
            keys += [k for k in ("a", "s", "d", "j", "k", "l") if k not in keys]
        self.lane_keys = keys[:3]
        self.key_lane = {k: i for i, k in enumerate(self.lane_keys)}

    def exit(self) -> None:
        self.audio.stop_all()

    def update(self, dt: float) -> None:
        if self.done:
            return
        self.clock += dt
        sr = getattr(self.audio, "sr", 0)
        for i, gap in enumerate(self.GAPS):
            # Arm the click ahead of the beat on the mixer clock: this is the
            # heard beat the user syncs to, and its onset must sit on the same
            # sample the game's melody notes use. A late frame falls back to
            # delay=0, i.e. the old play-immediately behaviour.
            while self._sched[i] * gap <= self.clock + self.LOOKAHEAD:
                beat = self._sched[i] * gap
                delay = int(max(0.0, beat - self.clock) * sr) if sr else 0
                self.audio.play_note("bit", self.PITCH[i], 0.08, delay=delay)
                self._sched[i] += 1
            # The drawing cursor still advances on the beat, so the falling
            # note stays on the line until its click actually sounds.
            while self._next[i] * gap <= self.clock:
                self._next[i] += 1

    def handle_key(self, ev: KeyEvent) -> None:
        if not ev.pressed:
            self._held.discard(ev.key)
            return
        k = ev.key
        if is_exit(k):
            self.app.navigate("rhythm_menu")
        elif k == "r":
            self._reset()
        elif not self.done:
            lane = self.key_lane.get(k)
            if lane is None or ev.repeat:
                return
            if self.app.release_events():
                if k in self._held:
                    return  # still held: auto-repeat without a repeat flag
                self._held.add(k)
            else:
                # No key-up events: a hold is only visible as the burst of
                # repeats it produces, so time-debounce each key like the
                # game screen does. One physical hold must not fill the
                # whole sample set with garbage offsets.
                if self.clock - self._last_tap.get(k, -1e9) < REPEAT_TIMEOUT:
                    return
            self._last_tap[k] = self.clock
            self._tap(lane)

    def _tap(self, lane: int) -> None:
        gap = self.GAPS[lane]
        # Fold to the nearest note of THIS lane: a late hit lands on the
        # next note but keeps its congruence modulo the lane's spacing.
        k = round(self.clock / gap)
        s = self.clock - k * gap
        self._samples.append((s, gap))
        self.offsets.append(s)
        self.last_off = s
        self._flash[lane] = self.clock
        self._lane_hits[lane] += 1
        self.est = self._resolve()
        if len(self._samples) >= self.TARGET:
            if min(self._lane_hits) >= 1:
                self.done = True
                ms = round(self.est * 1000)
                self.config.latency_ms = ms
                self.config.save()
                self.status = self.theme.t("rhythm.calib_done", ms=ms)
                self.status_fg = C.green
            else:
                # Full sample count, but a lane nobody hit: its congruence
                # class is the one that resolves the fold.
                self.status = self.theme.t("rhythm.calib_need_lanes")
                self.status_fg = C.cyan

    def _votes_for(self, c: float) -> int:
        # Samples back c when it sits in their congruence class modulo the
        # gap they crossed (wrapped distance, tolerant of tap jitter).
        v = 0
        for s, gap in self._samples:
            if abs(((c - s + gap / 2) % gap) - gap / 2) < 0.1:
                v += 1
        return v

    def _resolve(self) -> float:
        # Unfold every sample by whole spacings and keep the value that the
        # most samples agree on. The spacings nest (2.4 = 4 x 0.6), so a
        # coarse lane's samples back every candidate that is right modulo a
        # finer spacing too — right/middle votes alone cannot tell L from
        # L+1.2. The sparsest lane with samples therefore vetoes candidates
        # first; until it is hit the display falls back to the naive
        # nearest-note reading.
        cands = []
        for s, gap in self._samples:
            for m in (-2, -1, 0, 1, 2):
                L = s + gap * m
                if abs(L) <= self.SEARCH:
                    cands.append(L)
        for gap in self.GAPS:
            if any(g == gap for _s, g in self._samples):
                cands = [c for c in cands if self._votes_for_gap(c, gap)]
                break
        best_v, best_L = 0, 0.0
        for c in cands:
            v = self._votes_for(c)
            if v > best_v or (v == best_v and abs(c) < abs(best_L)):
                best_v, best_L = v, c
        # Refine inside the winning cluster: every sample contributes one
        # candidate near the answer, so the median irons out tap jitter.
        pool = [c for c in cands
                if abs(c - best_L) <= 0.15 and self._votes_for(c) >= best_v - 1]
        return median(pool)

    def _votes_for_gap(self, c: float, gap: float) -> bool:
        """True when any sample of this lane's spacing backs candidate c."""
        return any(abs(((c - s + gap / 2) % gap) - gap / 2) < 0.1
                   for s, g in self._samples if g == gap)

    def _reset(self) -> None:
        # Drop clicks already armed for the old run: the clock restarts, and a
        # beat due within the lookahead must not sound on top of the new one.
        self.audio.stop_all(0)
        self.config.latency_ms = 0
        self.config.save()
        self.offsets = []
        self._samples = []
        self.est = None
        self.last_off = None
        self.done = False
        self.clock = 0.0
        self._next = [1, 1, 1]
        self._sched = [1, 1, 1]
        self._flash = [0.0, 0.0, 0.0]
        self._lane_hits = [0, 0, 0]
        self._held = set()
        self._last_tap = {}
        self.status = self.theme.t("rhythm.calib_reset")
        self.status_fg = C.yellow

    def draw(self, scr: Buffer) -> None:
        self.hits.clear()
        th = self.theme
        w, h = scr.w, scr.h
        bw = min(w - 4, 64)
        bx = (w - bw) // 2
        top = 2
        bh = h - top - 2
        draw_box(scr, bx, top, bw, bh, th, fg=C.cyan,
                 title=th.t("rhythm.latency"), title_fg=C.yellow)
        by = top + bh - 4
        est = round(self.est * 1000) if self.est is not None else self.config.latency_ms
        if top + 1 < by:
            center_text(scr, top + 1, th.t("rhythm.latency_hint"), C.cyan)
        # Mini rhythm field: one falling column per lane, each landing notes
        # at its own interval. A note for arrival time t sits (t - clock)
        # rows of fall above the line, so it reaches the line exactly when
        # the click sounds — the moment to hit the lane's key.
        uni = th.is_unicode
        lane_w, sep = 5, 4
        lanes_w = len(self.GAPS) * lane_w + (len(self.GAPS) - 1) * sep
        field_top = top + 2
        line_y = by - 5
        fall = line_y - field_top
        lx0 = bx + max(0, (bw - lanes_w) // 2)
        flash = [f and self.clock - f < self.FLASH for f in self._flash]
        if fall >= 2 and lanes_w <= bw:
            tap = "█" if uni else "#"
            bar = "═" if uni else "="
            for i, gap in enumerate(self.GAPS):
                lx = lx0 + i * (lane_w + sep)
                k = self._next[i]
                while True:
                    rise = (k * gap - self.clock) * fall / self.APPROACH
                    if rise > fall:
                        break
                    if rise > 0:
                        scr.text(lx + 1, line_y - int(rise),
                                 tap * (lane_w - 2), LANE_FG[i], None, True)
                    k += 1
                lc = C.gold if flash[i] else C.judge
                scr.fill(lx, line_y, lane_w, 1, bar, lc, None, flash[i])
                # Key plus hit count: a lane still at x0 is the one whose
                # congruence class is missing from the run.
                mark = "×" if uni else "x"
                label = ("%s%s%d" % (self.lane_keys[i].upper(), mark,
                                     self._lane_hits[i])).center(lane_w)
                lfg = C.gold if flash[i] else (C.white if self._lane_hits[i]
                                               else C.dim)
                scr.text(lx, line_y + 1, label, lfg, None, flash[i])
            y = line_y + 2
        else:
            y = top + 2
        if y < by:
            center_text(scr, y, th.t("rhythm.tap_count",
                        n=len(self.offsets), total=self.TARGET), C.white)
        y += 1
        if y < by:
            text = th.t("rhythm.offset_ms", ms=est)
            if self.last_off is not None:
                text += th.t("rhythm.last_off", ms=round(self.last_off * 1000))
            center_text(scr, y, text, C.gold)
        y += 1
        if y < by:
            center_text(scr, y, self.status, self.status_fg)

        rw = 14 if bw >= 34 else max(6, (bw - 6) // 2)
        kw = 12 if bw >= 34 else max(6, bw - 6 - rw)
        x0 = bx + (bw - rw - 2 - kw) // 2
        reset = "R 重置" if th.is_unicode else "R Reset"
        draw_button(scr, x0, by, rw, 3, reset, th,
                    hits=self.hits, action=self._reset)
        draw_button(scr, x0 + rw + 2, by, kw, 3, th.t("common.back"), th,
                    hits=self.hits, action=lambda: self.app.navigate("rhythm_menu"))
        center_text(scr, h - 2, th.t("freeplay.exit_hint"), C.dim)


class RhythmKeysScreen(Screen):
    def enter(self, **kw) -> None:
        self.keys = list(self.config.rhythm_keys)
        self.index = 0
        self.status = ""

    def handle_key(self, ev: KeyEvent) -> None:
        if not ev.pressed:
            return
        k = ev.key
        n = len(self.keys)
        if is_exit(k):
            self.app.navigate("rhythm_menu")
        elif k in (UP, LEFT):
            self.index = (self.index - 1) % n
        elif k in (DOWN, RIGHT):
            self.index = (self.index + 1) % n
        elif ev.letter and not ev.is_ctrl:
            self._bind(ev.letter.lower())

    def _select(self, i: int) -> None:
        self.index = i

    def _bind(self, letter: str) -> None:
        i = self.index
        swapped = False
        if letter in self.keys:
            j = self.keys.index(letter)
            if j != i:
                self.keys[i], self.keys[j] = self.keys[j], self.keys[i]
                swapped = True
        self.keys[i] = letter
        self.config.rhythm_keys = list(self.keys)
        self.config.save()
        th = self.theme
        self.status = th.t("rhythm.key_saved")
        if swapped:
            self.status += ("（已交换）" if th.is_unicode else " (swapped)")

    def draw(self, scr: Buffer) -> None:
        self.hits.clear()
        th = self.theme
        w, h = scr.w, scr.h
        bw = min(w - 4, 56)
        bx = (w - bw) // 2
        top = 2
        bh = h - top - 2
        draw_box(scr, bx, top, bw, bh, th, fg=C.cyan,
                 title=th.t("rhythm.keys"), title_fg=C.yellow)
        by = top + bh - 4
        b = th.border
        y = top + 1
        if y < by:
            center_text(scr, y, th.t("rhythm.keys_hint"), C.cyan)
        y += 2
        for i, key in enumerate(self.keys):
            if y >= by:
                break
            cap = "%s %s %s" % (b.v, key.upper(), b.v)
            label = "%s   %s" % (th.t("rhythm.key_lane", i=i + 1), cap)
            draw_menu_row(scr, bx + 2, y, bw - 4, label, i == self.index, th,
                          hits=self.hits, action=(lambda idx=i: self._select(idx)))
            y += 1
        y += 1
        if self.status and y < by:
            center_text(scr, y, self.status, C.green)
        btnw = min(12, bw - 4)
        draw_button(scr, bx + (bw - btnw) // 2, by, btnw, 3, th.t("common.back"), th,
                    hits=self.hits, action=lambda: self.app.navigate("rhythm_menu"))
        center_text(scr, h - 2, th.t("freeplay.exit_hint"), C.dim)