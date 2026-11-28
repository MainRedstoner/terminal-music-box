"""Output backends: pipe writing, PulseAudio latency choices, pacing contract."""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from tmb.audio import backends

# open_backend() has a platform-specific default: POSIX probes the mixers,
# Windows always lands on winmm.  Both branches stay covered instead of letting
# the POSIX-only assertions fail on Windows.
POSIX_ONLY = unittest.skipIf(os.name == "nt", "POSIX mixer selection only")
WINDOWS_ONLY = unittest.skipIf(os.name != "nt", "Windows winmm selection only")


class _ChunkedPipe:
    def __init__(self, limit):
        self.limit = limit
        self.data = b""

    def write(self, view):
        take = min(len(view), self.limit)
        self.data += bytes(view[:take])
        return take


def proc_with(stdin):
    b = backends._ProcBackend(["player"])
    b.proc = SimpleNamespace(stdin=stdin)
    return b


class ProcPipe(unittest.TestCase):
    def test_open_pipe_is_unbuffered(self):
        with mock.patch("tmb.audio.backends.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = None
            backends._ProcBackend(["player"]).open(44100, 1)
        self.assertEqual(popen.call_args.kwargs.get("bufsize"), 0)

    def test_immediate_player_exit_raises(self):
        with mock.patch("tmb.audio.backends.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = 1
            with self.assertRaises(OSError):
                backends._ProcBackend(["player"]).open(44100, 1)

    def test_short_writes_are_retried_until_done(self):
        pipe = _ChunkedPipe(3)
        proc_with(pipe).write(b"abcdefgh")
        self.assertEqual(pipe.data, b"abcdefgh")

    def test_broken_pipe_is_ignored(self):
        class Broken:
            def write(self, view):
                raise BrokenPipeError()
        proc_with(Broken()).write(b"abc")

    def test_proc_backends_let_the_mixer_pace_itself(self):
        self.assertFalse(backends._ProcBackend.blocking)
        self.assertFalse(backends.AlsaBackend().blocking)
        self.assertFalse(backends.PulseBackend().blocking)

    def test_write_without_a_process_is_a_noop(self):
        backends._ProcBackend(["player"]).write(b"abc")


class PulseArgv(unittest.TestCase):
    def test_pacat_is_preferred_with_a_short_server_buffer(self):
        def which(name):
            return "/usr/bin/pacat" if name == "pacat" else None
        with mock.patch("tmb.audio.backends.shutil.which", side_effect=which):
            pb = backends.PulseBackend(48000, 2)
        self.assertEqual(pb.argv[0], "/usr/bin/pacat")
        self.assertIn("--rate=48000", pb.argv)
        self.assertIn("--channels=2", pb.argv)
        self.assertIn("--latency-msec=30", pb.argv)

    def test_paplay_is_the_fallback(self):
        with mock.patch("tmb.audio.backends.shutil.which", return_value=None):
            pb = backends.PulseBackend()
        self.assertEqual(pb.argv[0], "paplay")
        self.assertFalse(any("latency" in a for a in pb.argv))


class BackendSelection(unittest.TestCase):
    def _pick(self, tools, pulse_up, prefer=None):
        with mock.patch("tmb.audio.backends.shutil.which",
                        side_effect=lambda n: ("/usr/bin/" + n) if n in tools else None), \
             mock.patch("tmb.audio.backends._pulse_available", return_value=pulse_up):
            return backends.open_backend(prefer=prefer)

    @POSIX_ONLY
    def test_live_pulse_server_wins_over_raw_alsa(self):
        self.assertEqual(self._pick({"aplay", "paplay", "pactl"}, True).name, "pulse")

    @POSIX_ONLY
    def test_dead_pulse_server_falls_back_to_alsa(self):
        self.assertEqual(self._pick({"aplay", "paplay", "pactl"}, False).name, "alsa")

    @POSIX_ONLY
    def test_dead_pulse_without_aplay_warns_instead_of_faking_sound(self):
        with mock.patch("tmb.audio.backends.shutil.which",
                        side_effect=lambda n: "/usr/bin/paplay" if n == "paplay" else None), \
             mock.patch("tmb.audio.backends._pulse_available", return_value=False), \
             mock.patch("tmb.audio.backends._warn_silent") as warn:
            b = backends.open_backend()
        self.assertEqual(b.name, "null")
        self.assertIn("not reachable", warn.call_args[0][0])

    def test_explicit_pulse_still_honours_the_request(self):
        with mock.patch("tmb.audio.backends.shutil.which",
                        side_effect=lambda n: "/usr/bin/paplay" if n == "paplay" else None), \
             mock.patch("tmb.audio.backends._pulse_available", return_value=False), \
             mock.patch("tmb.audio.backends._warn_silent") as warn:
            b = backends.open_backend(prefer="pulse")
        self.assertEqual(b.name, "pulse")
        self.assertIn("not reachable", warn.call_args[0][0])

    def test_pulse_probe_asks_the_server(self):
        with mock.patch("tmb.audio.backends.shutil.which",
                        side_effect=lambda n: "/usr/bin/pactl" if n == "pactl" else None), \
             mock.patch("tmb.audio.backends.subprocess.run") as run:
            run.return_value = SimpleNamespace(returncode=0)
            self.assertTrue(backends._pulse_available())
        self.assertEqual(run.call_args[0][0], ["/usr/bin/pactl", "info"])

    def test_pulse_probe_is_false_without_pactl(self):
        with mock.patch("tmb.audio.backends.shutil.which", return_value=None):
            self.assertFalse(backends._pulse_available())


class WinBackendSelection(unittest.TestCase):
    """Windows has one automatic choice - winmm - regardless of POSIX tools."""

    @WINDOWS_ONLY
    def test_auto_pick_is_winmm_and_ignores_posix_tools(self):
        with mock.patch("tmb.audio.backends.shutil.which",
                        return_value="/usr/bin/paplay"), \
             mock.patch("tmb.audio.backends._pulse_available", return_value=True), \
             mock.patch("tmb.audio.backends.WinmmBackend") as winmm:
            self.assertIs(backends.open_backend(), winmm.return_value)

    @WINDOWS_ONLY
    def test_explicit_winmm_is_honoured(self):
        with mock.patch("tmb.audio.backends.WinmmBackend") as winmm:
            self.assertIs(backends.open_backend(prefer="winmm"), winmm.return_value)

    @WINDOWS_ONLY
    def test_winmm_failure_warns_and_runs_silent(self):
        with mock.patch("tmb.audio.backends.WinmmBackend",
                        side_effect=OSError("waveOutOpen failed: 32")), \
             mock.patch("tmb.audio.backends._warn_silent") as warn:
            backend = backends.open_backend()
        self.assertEqual(backend.name, "null")
        self.assertIn("winmm unavailable", warn.call_args[0][0])


class DelaySim(unittest.TestCase):
    """The latency simulator holds a constant backlog: audio reaches the real
    backend complete, in order, but `ms` behind production."""

    def _recorder(self):
        rec = backends.Backend()
        rec.blocking = False
        rec.name = "recorder"
        rec.chunks = []
        rec.open = lambda sr, ch: None
        rec.write = rec.chunks.append
        return rec

    def test_output_is_complete_and_delayed(self):
        rec = self._recorder()
        b = backends.DelayedBackend(rec, 100)
        b.open(1000, 1)                       # 100 ms = 200 bytes = 4 chunks
        chunks = [bytes([i]) * 50 for i in range(1, 11)]  # 25 ms each
        for c in chunks:
            b.write(c)
        # The backlog holds exactly the delay budget; older chunks are out.
        self.assertEqual(sum(len(c) for c in rec.chunks), 300)
        self.assertEqual(rec.chunks, chunks[:6])
        b.close()                             # flush: nothing may be lost
        self.assertEqual(rec.chunks, chunks)

    def test_zero_delay_passes_through(self):
        rec = self._recorder()
        b = backends.DelayedBackend(rec, 0)
        b.open(1000, 1)
        b.write(b"\x01\x02" * 10)
        b.write(b"\x03\x04" * 10)
        b.close()
        self.assertEqual(len(rec.chunks), 2)

    def test_open_backend_wraps_when_simulating(self):
        with mock.patch("tmb.audio.backends._pick_backend",
                        return_value=self._recorder()) as pick:
            self.assertNotIsInstance(backends.open_backend(simulate_ms=0),
                                     backends.DelayedBackend)
            wrapped = backends.open_backend(simulate_ms=600)
        self.assertIsInstance(wrapped, backends.DelayedBackend)
        self.assertEqual(wrapped.inner, pick.return_value)


if __name__ == "__main__":
    unittest.main()