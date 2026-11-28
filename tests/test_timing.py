"""tmb.clock: high-resolution sleep for the pacer and the mixer thread."""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from tmb import clock


class Recorder:
    """Stands in for kernel32: records the timer due time and wait count."""

    def __init__(self):
        self.due = None
        self.waits = 0
        self.armed = True

    def SetWaitableTimer(self, h, due, period, a, b, c):
        self.due = due
        return self.armed

    def WaitForSingleObject(self, h, ms):
        self.waits += 1
        return 0


class HighResolutionSleep(unittest.TestCase):
    """Windows path: a negative relative due in 100 ns units, one wait."""

    def setUp(self):
        self.addCleanup(setattr, clock, "_local", threading.local())

    @unittest.skipUnless(clock._nt, "needs kernel32")
    def test_sets_the_timer(self):
        rec = Recorder()
        with mock.patch.object(clock, "_nt", True), \
             mock.patch.object(clock, "_timer", return_value=object()), \
             mock.patch.object(clock, "_k32", rec):
            clock.sleep(0.016)
        self.assertEqual(rec.waits, 1)
        # clock passes byref(due); the recorder sees the light reference.
        self.assertEqual(rec.due._obj.value, -160000)  # 0.016 s in 100 ns

    def test_without_the_timer_it_uses_time_sleep(self):
        calls = []
        with mock.patch.object(clock, "_nt", False), \
             mock.patch.object(clock.time, "sleep", side_effect=calls.append):
            clock.sleep(0.003)
        self.assertEqual(calls, [0.003])

    def test_unavailable_timer_falls_back(self):
        calls = []
        with mock.patch.object(clock, "_nt", True), \
             mock.patch.object(clock, "_timer", return_value=None), \
             mock.patch.object(clock.time, "sleep", side_effect=calls.append):
            clock.sleep(0.003)
        self.assertEqual(calls, [0.003])

    @unittest.skipUnless(clock._nt, "needs kernel32")
    def test_a_timer_that_cannot_be_armed_falls_back(self):
        # A failed SetWaitableTimer means the timer will never signal: waiting
        # for it would block the pacer forever, so sleep() must not wait.
        rec = Recorder()
        rec.armed = False
        calls = []
        with mock.patch.object(clock, "_nt", True), \
             mock.patch.object(clock, "_timer", return_value=object()), \
             mock.patch.object(clock, "_k32", rec), \
             mock.patch.object(clock.time, "sleep", side_effect=calls.append):
            clock.sleep(0.003)
        self.assertEqual(calls, [0.003])
        self.assertEqual(rec.waits, 0)

    def test_non_positive_sleeps_do_nothing(self):
        with mock.patch.object(clock, "_timer") as timer, \
             mock.patch.object(clock.time, "sleep") as ts:
            clock.sleep(0)
            clock.sleep(-0.01)
        self.assertEqual(timer.call_count, 0)
        self.assertEqual(ts.call_count, 0)

    @unittest.skipUnless(clock._nt, "needs kernel32")
    def test_timer_is_thread_local(self):
        # The UI pacer and the mixer sleep in parallel; reprogramming a timer
        # another thread waits on would move that wait out from under it, so
        # each thread must get its own handle.
        clock._local = threading.local()
        with mock.patch.object(clock, "_nt", True), \
             mock.patch.object(clock._k32, "CreateWaitableTimerExW",
                               return_value=7) as create:
            self.assertEqual(clock._timer(), 7)
            self.assertEqual(clock._timer(), 7)   # same thread: reused
            other = []
            t = threading.Thread(target=lambda: other.append(clock._timer()))
            t.start()
            t.join()
            self.assertEqual(other, [7])
            self.assertEqual(create.call_count, 2)  # fresh handle per thread


class RealSleepSmoke(unittest.TestCase):
    """A loose bound only, flake-free on any machine: catches a sleep that
    systematically doubles (the classic Windows tick regression measured
    before the high-resolution timer: 16 ms -> ~31 ms)."""

    def test_sixteen_ms_never_takes_thirty(self):
        t0 = time.perf_counter()
        clock.sleep(0.016)
        took = (time.perf_counter() - t0) * 1000
        self.assertGreaterEqual(took, 15.0)
        self.assertLess(took, 30.0)


if __name__ == "__main__":
    unittest.main()
