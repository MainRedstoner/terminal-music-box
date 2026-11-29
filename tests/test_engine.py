"""Mixer: deterministic voice bookkeeping (no thread) + real WAV renders (thread)."""
from __future__ import annotations

import array
import os
import tempfile
import threading
import time
import unittest
import wave
from contextlib import contextmanager
from unittest import mock

from tmb.audio import synth
from tmb.audio.backends import NullBackend, WavBackend
from tmb.audio.engine import AudioEngine, CACHE_LIMIT, Voice, assemble_oneshot


@contextmanager
def captured_thread_errors():
    """Collect uncaught thread exceptions instead of letting pytest warn.

    The failing-render tests below drive the preload thread's exception path
    on purpose: the traceback is the only diagnostic signal, and pytest turns
    it into a warning. Collecting the hook keeps the suite clean and lets the
    test prove the thread really died on the render error.
    """
    sink = []
    previous = threading.excepthook
    threading.excepthook = lambda args: sink.append(args.exc_value)
    try:
        yield sink
    finally:
        threading.excepthook = previous


def peak(buf) -> float:
    return max((abs(s) for s in buf), default=0.0)


def pcm_peak(pcm: bytes) -> int:
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    return max((abs(s) for s in a), default=0)


class VoiceBookkeeping(unittest.TestCase):
    def setUp(self):
        self.eng = AudioEngine(backend=NullBackend(), realtime=False)

    def test_note_on_allocates_ids_and_counts_voices(self):
        self.assertEqual(self.eng.active(), 0)
        a = self.eng.note_on("bit", 60)
        b = self.eng.note_on("flute", 64)
        c = self.eng.play_note("harp", 60, 0.5)
        self.assertEqual(len({a, b, c}), 3)
        self.assertEqual(self.eng.active(), 3)
        self.assertEqual(set(self.eng._voices), {a, b, c})

    def test_stop_all_clears_voices(self):
        for i in range(4):
            self.eng.play_note("harp", 60 + i, 0.4)
        self.assertEqual(self.eng.active(), 4)
        self.eng.stop_all()
        self.assertEqual(self.eng.active(), 0)
        self.assertEqual(self.eng._voices, {})

    def test_one_shot_voice_is_a_single_non_looping_segment(self):
        vid = self.eng.play_note("harp", 60, 0.5)
        v = self.eng._voices[vid]
        self.assertFalse(v._sustain)
        self.assertEqual([loop for _, loop in v._segments], [False])
        self.assertGreater(peak(v.pull(512)), 0.05)

    def test_sustain_voice_loops_until_note_off(self):
        vid = self.eng.note_on("didgeridoo", 60)
        v = self.eng._voices[vid]
        self.assertTrue(v._sustain)
        self.assertEqual([loop for _, loop in v._segments], [False, True])
        rel_len = len(v._release)
        peaks = [peak(v.pull(256)) for _ in range(80)]
        self.assertTrue(all(p > 0.01 for p in peaks), peaks[:5])
        self.assertFalse(v.done)
        self.eng.note_off(vid)
        self.assertEqual([loop for _, loop in v._segments], [False])
        chunks = 0
        while not v.done and chunks < 500:
            v.pull(256)
            chunks += 1
        self.assertTrue(v.done)
        self.assertLessEqual(chunks * 256, rel_len + 256)

    def test_note_off_on_a_played_one_shot_is_a_noop(self):
        vid = self.eng.play_note("harp", 60, 0.5)
        v = self.eng._voices[vid]
        before = list(v._segments)
        self.eng.note_off(vid)
        self.assertEqual(v._segments, before)  # buffer untouched
        self.assertFalse(v.done)
        self.assertEqual(v._decay, 1.0)  # no key-release curve

    def test_note_off_unknown_id_is_safe(self):
        self.eng.note_off(9999)
        self.assertEqual(self.eng.active(), 0)

    def test_velocity_becomes_gain(self):
        vid = self.eng.note_on("bit", 60, 0.4)
        self.assertAlmostEqual(self.eng._voices[vid].gain, 0.4)

    def test_a_delayed_voice_holds_silence_until_its_sample(self):
        vid = self.eng.play_note("harp", 60, 0.5, delay=300)
        v = self.eng._voices[vid]
        self.assertEqual(peak(v.pull(128)), 0.0)
        self.assertEqual(peak(v.pull(172)), 0.0)  # exactly 300 frames of lead-in
        self.assertFalse(v.done)                  # a lead-in is not the note ending
        self.assertGreater(peak(v.pull(128)), 0.05)

    def test_a_delay_does_not_eat_into_the_decay_curve(self):
        plain = self.eng._voices[self.eng.play_note("harp", 60, 1.0, length=0.5)]
        delayed = self.eng._voices[self.eng.play_note("harp", 60, 1.0, length=0.5,
                                                      delay=256)]
        delayed.pull(256)  # consume the lead-in
        for _ in range(3):
            a = peak(plain.pull(256))
            b = peak(delayed.pull(256))
            self.assertAlmostEqual(a, b, places=6)

    def test_play_note_length_one_keeps_the_natural_buffer(self):
        natural = self.eng._buffers("harp", 60).oneshot
        vid = self.eng.play_note("harp", 60, 1.0)
        self.assertEqual(len(self.eng._voices[vid]._segments[0][0]), len(natural))

    def test_play_note_length_shortens_by_decay_not_truncation(self):
        natural = self.eng._buffers("harp", 60).oneshot
        vid = self.eng.play_note("harp", 60, 1.0, length=0.5)
        v = self.eng._voices[vid]
        self.assertIs(v._segments[0][0], natural)  # shared buffer, not a slice
        self.assertLess(v._decay, 1.0)
        v.pull(int(len(natural) * 0.5))
        self.assertTrue(v.done)  # -60 dB by the shortened length

    def test_held_ringing_note_decays_at_the_selected_length(self):
        natural = self.eng._buffers("harp", 60).oneshot
        vid = self.eng.note_on("harp", 60, length=0.5)
        v = self.eng._voices[vid]
        self.assertFalse(v._sustain)
        self.assertIs(v._segments[0][0], natural)  # shared buffer, not a slice
        self.assertLess(v._decay, 1.0)
        v.pull(int(len(natural) * 0.5))
        self.assertTrue(v.done)  # -60 dB by the shortened length

    def test_note_off_accelerates_the_held_decay(self):
        vid = self.eng.note_on("harp", 60)  # natural decay while held
        v = self.eng._voices[vid]
        self.assertEqual(v._release_tau, 0.15)
        self.assertEqual(v._decay, 1.0)
        self.eng.note_off(vid)
        self.assertLess(v._decay, 1.0)  # key-up decays faster than the hold
        v.pull(int(synth.SR * 1.5))
        self.assertTrue(v.done)

    def test_hold_release_rates_are_per_timbre(self):
        self.assertEqual(synth.get_timbre("harp").release_tau, 0.15)
        self.assertEqual(synth.get_timbre("bell").release_tau, 0.25)
        self.assertEqual(synth.get_timbre("chime").release_tau, 0.20)
        self.assertIsNone(synth.get_timbre("guitar").release_tau)

    def test_play_note_length_extends_sustained_assembly(self):
        vid = self.eng.play_note("flute", 60, 0.5, length=4.0)
        buf = self.eng._voices[vid]._segments[0][0]
        self.assertEqual(len(buf), int(0.5 * 4.0 * synth.SR))

    def test_buffers_are_cached_per_timbre_and_pitch(self):
        first = self.eng._buffers("harp", 60)
        self.assertIs(self.eng._buffers("harp", 60), first)
        self.assertIsNot(self.eng._buffers("harp", 62), first)

    def test_buffer_cache_is_bounded(self):
        self.assertGreater(CACHE_LIMIT, 0)
        for midi in range(60, 60 + CACHE_LIMIT + 1):
            self.eng._buffers("xylophone", midi)
        self.assertEqual(len(self.eng._cache), CACHE_LIMIT)
        self.assertNotIn(("xylophone", 60), self.eng._cache)

    def test_assemble_oneshot_matches_requested_duration(self):
        nb = synth.get_timbre("flute").render(60)
        for dur in (0.3, 0.5, 1.0, 2.0):
            with self.subTest(dur=dur):
                buf = assemble_oneshot(nb, dur)
                self.assertEqual(len(buf), int(dur * synth.SR))
                self.assertGreater(peak(buf), 0.1)

    def test_assemble_oneshot_never_shorter_than_attack_plus_release(self):
        nb = synth.get_timbre("bit").render(60)
        minimum = len(nb.attack) + len(nb.release)
        buf = assemble_oneshot(nb, 0.01)
        self.assertEqual(len(buf), minimum)
        self.assertGreater(peak(buf), 0.1)

    def test_assemble_oneshot_of_empty_buffers(self):
        self.assertEqual(len(assemble_oneshot(synth.NoteBuffers(), 0.5)), 0)

    def test_assemble_oneshot_fades_to_exact_silence(self):
        for tid in ("bit", "flute", "didgeridoo"):
            for dur in (0.22, 0.5, 1.0):
                with self.subTest(timbre=tid, dur=dur):
                    buf = assemble_oneshot(synth.get_timbre(tid).render(60), dur)
                    self.assertEqual(buf[-1], 0.0)
                    self.assertLess(max(abs(s) for s in buf[-int(synth.SR * 0.02):]), 0.02)

    def test_voice_fade_ramps_monotonically_to_zero(self):
        v = Voice([(array.array("f", [1.0] * 1000), False)])
        v.fade_out(100)
        first = v.pull(50)
        second = v.pull(50)
        self.assertGreater(first[0], 0.9)
        for i in range(1, len(first)):
            self.assertLessEqual(first[i], first[i - 1] + 1e-6)
        self.assertLess(abs(second[-1]), 1e-6)
        self.assertTrue(v.done)

    def test_stop_all_moves_voices_to_a_fading_tail(self):
        eng = AudioEngine(backend=NullBackend(), realtime=False)
        vid = eng.play_note("harp", 60, 1.0)
        v = eng._voices[vid]
        eng.stop_all()
        self.assertEqual(eng.active(), 0)
        self.assertEqual(eng._voices, {})
        self.assertEqual(eng._fading, [v])
        self.assertTrue(v.is_fading())
        for _ in range(200):
            if v.done:
                break
            v.pull(512)
        self.assertTrue(v.done)

    def test_stop_all_immediate_clears_fading_tails(self):
        eng = AudioEngine(backend=NullBackend(), realtime=False)
        eng.play_note("harp", 60, 1.0)
        eng.stop_all()
        eng.stop_all(0)
        self.assertEqual(eng._fading, [])
        self.assertEqual(eng._voices, {})


class Preload(unittest.TestCase):
    """Background pre-rendering keeps the first press of a timbre stall-free."""

    def setUp(self):
        self.eng = AudioEngine(backend=NullBackend(), realtime=False)

    def _wait_cache(self, key, timeout=10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if key in self.eng._cache:
                return True
            time.sleep(0.01)
        return False

    def _wait_idle(self, timeout=10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            active, done, total = self.eng.preload_status()
            if not active:
                return done, total
            time.sleep(0.01)
        self.fail("preload did not finish")

    def test_preload_fills_the_cache_in_a_background_thread(self):
        self.assertEqual(self.eng._cache, {})
        self.eng.preload("bit", (60, 62, 64))
        self.assertTrue(self._wait_cache(("bit", 64)))
        self.assertEqual(len(self.eng._cache), 3)
        self.eng.play_note("bit", 64, 0.3)  # already rendered: instant
        self.assertEqual(self.eng.active(), 1)

    def test_preload_returns_immediately_even_for_a_slow_timbre(self):
        t0 = time.perf_counter()
        self.eng.preload("harp", (60, 62, 64))
        self.assertLess(time.perf_counter() - t0, 0.5)
        self.assertTrue(self._wait_cache(("harp", 64)))
        self.assertEqual(len(self.eng._cache), 3)

    def test_preload_skips_entries_already_cached(self):
        self.eng._buffers("bit", 60)
        self.eng.preload("bit", (60, 62))
        self.assertTrue(self._wait_cache(("bit", 62)))
        self.assertEqual(set(self.eng._cache), {("bit", 60), ("bit", 62)})

    def test_warm_renders_now_without_starting_a_preload(self):
        # The calibration screen warms its click synchronously; that must not
        # register as a preload request (which would flash the loading popup).
        self.eng.warm("bit", (80, 84))
        self.assertEqual(set(self.eng._cache), {("bit", 80), ("bit", 84)})
        active, _done, _total = self.eng.preload_status()
        self.assertFalse(active)

    def test_a_newer_preload_supersedes_the_running_one(self):
        # Hold the first request's render open until the newer request has
        # been issued: supersede must stop it after the one in-flight note.
        release = threading.Event()
        harp = synth.get_timbre("harp")
        original = harp.render

        def held_render(midi):
            release.wait(timeout=5.0)
            return original(midi)

        with mock.patch.object(harp, "render", held_render):
            self.eng.preload("harp", (48, 50, 52, 53, 55, 57, 59))
            self.eng.preload("bit", (60,))
            self.assertTrue(self._wait_cache(("bit", 60)))
            release.set()
        time.sleep(0.2)  # grace: the one in-flight harp render may land
        harp_cached = sum(1 for tid, _ in self.eng._cache if tid == "harp")
        self.assertLess(harp_cached, 4)

    def test_pinned_request_survives_cache_pressure(self):
        """Regression: two scores bigger than the cache together.

        Alternating them used to let FIFO eviction eat the pending score's own
        oldest notes: the preload reported done == total, yet is_preloaded()
        stayed false forever, so clicking the song never entered the game.
        """
        score = tuple(range(60, 68))  # 8 keys: exactly CACHE_LIMIT here
        other = (72, 74)
        with mock.patch("tmb.audio.engine.CACHE_LIMIT", 8), \
                mock.patch.dict(os.environ, {"TMB_NO_MP": "1"}):
            self.eng.preload("bit", score)
            self._wait_idle()
            self.assertTrue(self.eng.is_preloaded("bit", score))
            self.eng.preload("xylophone", other)  # evicts two bit notes
            self._wait_idle()
            self.eng.preload("bit", score)        # re-request the missing two
            self._wait_idle()
            self.assertTrue(self.eng.is_preloaded("bit", score))

    def test_request_bigger_than_cache_trims_back_afterwards(self):
        score = tuple(range(60, 68))  # wider than the patched limit
        with mock.patch("tmb.audio.engine.CACHE_LIMIT", 8), \
                mock.patch.dict(os.environ, {"TMB_NO_MP": "1"}):
            self.eng.preload("bit", score)
            self._wait_idle()
            self.assertTrue(self.eng.is_preloaded("bit", score))
            self.assertLessEqual(len(self.eng._cache), CACHE_LIMIT)

    def test_preload_status_reports_progress_until_the_worker_finishes(self):
        self.eng.preload("bit", (60, 62))
        done, total = self._wait_idle()
        self.assertEqual((done, total), (2, 2))
        self.assertTrue(self.eng.is_preloaded("bit", (60, 62)))

    def test_is_preloaded_requires_every_requested_key(self):
        self.eng._buffers("bit", 60)
        self.assertFalse(self.eng.is_preloaded("bit", (60, 62)))
        self.eng.preload("bit", (62,))
        self.assertTrue(self._wait_cache(("bit", 62)))
        self.assertTrue(self.eng.is_preloaded("bit", (60, 62)))

    def test_a_worker_that_drops_a_stale_task_is_not_cached(self):
        """worker 端代际检查返回 None 时，绝不能把 None 当成缓冲区存进缓存。"""
        import tmb.audio.engine as E

        class Fut:
            def get(self, timeout=None):
                return None          # worker saw a newer generation

        class Pool:
            def apply_async(self, fn, args, error_callback=None):
                return Fut()

        with mock.patch.object(E, "_get_pool", lambda: Pool()):
            self.eng._preload_parallel("bit", (60, 62), gen=self.eng._preload_gen)
        self.assertEqual(self.eng._cache, {})

    def test_a_superseded_parallel_request_stops_submitting(self):
        """过期请求最多只浪费一个窗口的渲染，而不是整批。"""
        import tmb.audio.engine as E

        class Fut:
            def __init__(self, eng):
                self.eng = eng
                self.first = True

            def get(self, timeout=None):
                if self.first:
                    self.first = False
                    with self.eng._preload_lock:
                        self.eng._preload_gen += 1   # 更新的请求到了
                return synth.NoteBuffers(oneshot=synth.zeros(8))

        class Pool:
            def __init__(self, eng):
                self.eng = eng
                self.submitted = []

            def apply_async(self, fn, args, error_callback=None):
                self.submitted.append(args[0])
                return Fut(self.eng)

        pool = Pool(self.eng)
        with mock.patch.object(E, "_get_pool", lambda: pool):
            self.eng._preload_parallel("bit", tuple(range(60, 72)), gen=self.eng._preload_gen)
        self.assertEqual(len(pool.submitted), E._mp_workers())

    def test_a_render_that_raises_releases_the_pinned_request(self):
        """渲染抛异常也不能把 _preload_tid / _pinned 永久留住。"""
        import tmb.audio.engine as E

        class Bad:
            sustain = False

            def render(self, midi):
                raise RuntimeError("boom")

        with captured_thread_errors() as errors:
            with mock.patch.object(E, "get_timbre", lambda tid: Bad()), \
                    mock.patch.dict(os.environ, {"TMB_NO_MP": "1"}):
                self.eng.preload("bit", (60, 62))
                done, total = self._wait_idle()
            deadline = time.monotonic() + 2.0
            while not errors and time.monotonic() < deadline:
                time.sleep(0.01)          # the hook fires as the thread dies
        self.assertEqual(len(errors), 1)  # 异常确实冒到线程钩子（诊断信号还在）
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIsNone(self.eng._preload_tid)
        self.assertIsNone(self.eng._pinned)
        self.assertEqual((done, total), (2, 2))   # 标记完成 -> healing 可重试
        self.assertFalse(self.eng.is_preloaded("bit", (60, 62)))

    def test_a_parallel_failure_fallback_does_not_overcount(self):
        """串行兜底不能把已缓存的键再数一遍：done 必须停在 total。"""
        import tmb.audio.engine as E

        class Fut:
            def __init__(self, i):
                self.i = i

            def get(self, timeout=None):
                if self.i >= 3:
                    raise RuntimeError("worker died")
                return synth.NoteBuffers(oneshot=synth.zeros(8))

        class Pool:
            def __init__(self):
                self.n = 0

            def apply_async(self, fn, args, error_callback=None):
                self.n += 1
                return Fut(self.n)

        keys = tuple(range(60, 68))
        with mock.patch.object(E, "_mp_enabled", lambda: True), \
                mock.patch.object(E, "_get_pool", lambda: Pool()):
            self.eng.preload("bit", keys)
            done, total = self._wait_idle()
        self.assertEqual((done, total), (8, 8))
        self.assertTrue(self.eng.is_preloaded("bit", keys))

    def test_a_request_wider_than_the_cache_still_opens_the_gate(self):
        """请求比上限宽时，裁掉的只能是别的键，不能是请求自己。"""
        score = tuple(range(60, 72))              # 12 键 > 上限 8
        with mock.patch("tmb.audio.engine.CACHE_LIMIT", 8), \
                mock.patch.dict(os.environ, {"TMB_NO_MP": "1"}):
            self.eng.preload("bit", score)
            self._wait_idle()
            self.assertTrue(self.eng.is_preloaded("bit", score))
            self.assertGreater(len(self.eng._cache), 8)
            self.eng.preload("xylophone", (72,))
            self._wait_idle()
            self.assertLessEqual(len(self.eng._cache), 8)

    def test_an_insert_restores_the_bound_after_a_wide_request(self):
        """超宽请求过后，一次普通插入要把缓存收回上限，而不是原地换一条。"""
        score = tuple(range(60, 72))              # 12 键 > 上限 8
        with mock.patch("tmb.audio.engine.CACHE_LIMIT", 8), \
                mock.patch.dict(os.environ, {"TMB_NO_MP": "1"}):
            self.eng.preload("bit", score)
            self._wait_idle()
            self.assertGreater(len(self.eng._cache), 8)
            self.eng._buffers("bit", 90)          # one cold insert
            self.assertLessEqual(len(self.eng._cache), 8)

    def test_a_failed_request_cools_down_before_the_next_retry(self):
        """healing 每帧重发时，坏渲染只能按冷却重试，不能每帧起一条线程。"""
        import tmb.audio.engine as E

        class Bad:
            sustain = False
            calls = 0

            def render(self, midi):
                Bad.calls += 1
                raise RuntimeError("boom")

        with captured_thread_errors() as errors:
            with mock.patch.object(E, "get_timbre", lambda tid: Bad()), \
                    mock.patch.dict(os.environ, {"TMB_NO_MP": "1"}):
                self.eng.preload("bit", (60, 62))
                self._wait_idle()
                self.assertEqual(Bad.calls, 2)    # 串行一次 + 内联兜底一次
                # 下一帧 healing 又来了：冷却期内部开启新线程。
                self.eng.preload("bit", (60, 62))
                self.assertIsNone(self.eng._preload_tid)
                self.assertEqual(Bad.calls, 2)
                # 冷却结束后允许重试。
                self.eng._preload_fail_at -= E.FAIL_RETRY_DELAY
                self.eng.preload("bit", (60, 62))
                self._wait_idle()
                self.assertEqual(Bad.calls, 4)
            deadline = time.monotonic() + 2.0
            while len(errors) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertGreaterEqual(len(errors), 2)   # 两次失败都冒到线程钩子


class AdaptiveMix(unittest.TestCase):
    """Chords duck to a clean ceiling instead of crushing through the knee."""

    def setUp(self):
        self.eng = AudioEngine(backend=NullBackend(), realtime=False)

    def test_single_note_levels_never_duck(self):
        self.assertEqual(self.eng._mix_target(0.5, 1.0), 1.0)
        self.assertEqual(self.eng._mix_target(0.85, 1.0), 1.0)  # natural peak

    def test_loud_sums_duck_to_the_ceiling_in_one_step(self):
        self.assertAlmostEqual(self.eng._mix_target(2.66, 1.0), 0.85 / 2.66)
        self.assertAlmostEqual(self.eng._mix_target(8.36, 1.0), 0.85 / 8.36)
        self.assertEqual(self.eng._mix_target(2.66, 0.9), 0.85 / 2.66)

    def test_mix_releases_slowly_back_to_full(self):
        self.assertAlmostEqual(self.eng._mix_target(0.1, 0.5), 0.508)
        self.assertAlmostEqual(self.eng._mix_target(0.1, 0.3), 0.308)

    def test_release_never_overshoots_full_level(self):
        self.assertEqual(self.eng._mix_target(0.0, 0.999), 1.0)


class WavMixer(unittest.TestCase):
    """Start the real mixer thread and verify the rendered WAV is audible."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "mix.wav")
        self.eng = AudioEngine(backend=WavBackend(self.path), realtime=True)
        self.addCleanup(self.eng.stop)

    def read_wav(self):
        with wave.open(self.path, "rb") as w:
            self.assertEqual(w.getnchannels(), 1)
            self.assertEqual(w.getsampwidth(), 2)
            self.assertEqual(w.getframerate(), synth.SR)
            return w.readframes(w.getnframes())

    def test_play_note_renders_non_silent_wav(self):
        self.eng.start()
        self.eng.play_note("harp", 60, 0.3)
        time.sleep(0.6)
        self.eng.stop()
        pcm = self.read_wav()
        self.assertGreater(len(pcm), 2 * 4000)
        self.assertGreater(pcm_peak(pcm), 3000)

    def test_sustain_note_on_then_note_off_renders_and_ends(self):
        self.eng.start()
        vid = self.eng.note_on("flute", 60)
        time.sleep(0.25)
        self.assertEqual(self.eng.active(), 1)
        self.eng.note_off(vid)
        time.sleep(0.35)
        self.assertEqual(self.eng.active(), 0)
        self.eng.stop()
        pcm = self.read_wav()
        self.assertGreater(pcm_peak(pcm), 3000)
        self.assertLess(pcm_peak(pcm[-2000:]), 1000)

    def test_stop_all_silences_the_running_mixer(self):
        self.eng.start()
        self.eng.note_on("bit", 60)
        time.sleep(0.25)
        self.eng.stop_all()
        self.assertEqual(self.eng.active(), 0)
        time.sleep(0.25)
        self.eng.stop()
        pcm = self.read_wav()
        self.assertGreater(pcm_peak(pcm[:synth.SR // 5]), 3000)
        self.assertLess(pcm_peak(pcm[-2000:]), 500)

    def test_polyphony_sums_two_voices(self):
        self.eng.start()
        self.eng.play_note("bit", 60, 0.4)
        self.eng.play_note("bit", 67, 0.4)
        self.assertEqual(self.eng.active(), 2)
        time.sleep(0.4)
        self.eng.stop()
        self.assertGreater(pcm_peak(self.read_wav()), 3000)

    def test_a_dense_chord_stays_below_the_clean_ceiling(self):
        # Pre-render like the startup preload does, so all voices join at once.
        for midi in (60, 62, 64, 65, 67, 69, 71, 72):
            self.eng._buffers("harp", midi)
        self.eng.start()
        for midi in (60, 62, 64, 65, 67, 69, 71, 72):
            self.eng.play_note("harp", midi, 1.2)
        time.sleep(0.6)
        self.eng.stop()
        pcm = array.array("h")
        pcm.frombytes(self.read_wav())
        # the chunk-level limiter lets the 12 ms attack transient through, but
        # eight harp voices summed would otherwise crush through the tanh knee
        # for the whole chord — the steady state must stay under the ceiling
        steady = pcm[int(synth.SR * 0.25):]
        self.assertGreater(len(steady), 0)
        self.assertLess(max(abs(s) for s in steady), int(0.75 * 32767))
        self.assertLess(pcm_peak(self.read_wav()), 32700)  # no hard clipping

    def test_a_single_note_keeps_its_loudness(self):
        self.eng.start()
        self.eng.play_note("harp", 60, 1.2)
        time.sleep(0.6)
        self.eng.stop()
        peak = pcm_peak(self.read_wav())
        self.assertGreater(peak, int(0.55 * 32767))
        self.assertLess(peak, int(0.75 * 32767))




class StopCleanup(unittest.TestCase):
    """Stops must end clean: no full-scale burst after a fade completes
    mid-chunk (E1), a never-started scheduled note must not sound after a
    stop (E2), and a key-up mid-attack must not step to steady[0] (E3)."""

    def setUp(self):
        self.eng = AudioEngine(backend=NullBackend(), realtime=False)

    def test_a_fade_ending_mid_chunk_stays_silent_to_the_end(self):
        # 120 ms at 44100 Hz = 5292 frames = 10.34 chunks: the ramp ends
        # inside the 11th 512-frame chunk. Everything after the ramp in that
        # chunk used to keep the buffer's own amplitude - a short full-scale
        # burst at the end of every stop, pause and screen switch.
        buf = array.array("f", [0.5] * 8192)
        v = Voice([(buf, False)])
        v.fade_out(5292)
        chunks = [v.pull(512) for _ in range(11)]
        self.assertTrue(v.done)
        final = chunks[-1]
        self.assertGreater(peak(final[:172]), 0.0)   # the ramp itself sounds
        self.assertEqual(peak(final[172:]), 0.0)     # the tail is silence

    def test_stop_all_cancels_a_note_that_has_not_started_yet(self):
        # Notes are handed to the engine up to SCHEDULE_LOOKAHEAD early; a
        # stop during that window used to let the note start afterwards and
        # fade out audibly (120 ms of a note that should never have sounded).
        self.eng.play_note("harp", 60, 0.5, delay=2000)
        self.eng.stop_all(120.0)
        self.assertEqual(self.eng.active(), 0)
        self.assertEqual(len(self.eng._fading), 1)
        v = self.eng._fading[0]
        for _ in range(6):
            self.assertEqual(peak(v.pull(512)), 0.0)
        self.assertTrue(v.done)

    def test_key_up_during_the_attack_splices_the_attack_into_the_tail(self):
        # Flute's attack runs ~61 ms; a key-up inside it used to jump from
        # the attack's current phase straight to steady[0] - a step of up to
        # ~0.8 amplitude. The tail now continues the attack's own samples
        # first, so the key-up sample is as smooth as the note itself.
        vid = self.eng.note_on("flute", 60)
        v = self.eng._voices[vid]
        atk = v._segments[0][0]
        self.assertGreater(len(atk), 512)
        n = len(atk) // 2
        pre = v.pull(n)
        self.eng.note_off(vid)
        post = v.pull(512)
        # The tail's head is literally the attack's next samples (the release
        # fade's head weight is ~1.0), so the step stays a natural one.
        self.assertAlmostEqual(post[0], atk[n], delta=0.01)
        self.assertAlmostEqual(post[3], atk[n + 3], delta=0.01)
        self.assertLess(abs(post[0] - pre[-1]), 0.15)
        self.assertGreater(peak(post[:64]), 0.01)    # and it still sounds


if __name__ == "__main__":
    unittest.main()
