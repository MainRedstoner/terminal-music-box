"""Precise sleeping for the real-time loops (pacer, mixer).

Windows, Python < 3.11: time.sleep waits on a classic timer that rounds to
the system tick, and the tick is only ~1 ms while OUR timeBeginPeriod(1)
sticks. Measured on a loaded VM: a 16 ms sleep lands at 16.5 ms half the
time and at ~31 ms the rest - one extra 15.6 ms tick - which pumps idle
frame times between 17 and 32 ms. The high-resolution waitable timer
(CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, Win10 1803+) ignores the system
tick and waits to the sub-millisecond; that is exactly what Python 3.11+
uses inside time.sleep, so this module brings it to older interpreters.
POSIX time.sleep is already clock_nanosleep-accurate and stays as-is.
"""
from __future__ import annotations

import os
import threading
import time

_nt = os.name == "nt"
_INFINITE = 0xFFFFFFFF
_HR = 0x00000002      # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION
_ALL = 0x1F0003       # TIMER_ALL_ACCESS

if _nt:
    import ctypes as _ct
    from ctypes import wintypes as _wt
    _k32 = _ct.windll.kernel32
    # Without prototypes ctypes passes a 32-bit int where kernel32 expects a
    # 64-bit HANDLE (and guesses at every other argument). That is only safe
    # while the handle happens to fit in 32 bits, so declare the real
    # signatures instead of relying on the guess.
    _k32.CreateWaitableTimerExW.restype = _wt.HANDLE
    _k32.CreateWaitableTimerExW.argtypes = (
        _wt.LPVOID, _wt.LPCWSTR, _wt.DWORD, _wt.DWORD)
    _k32.SetWaitableTimer.restype = _wt.BOOL
    _k32.SetWaitableTimer.argtypes = (
        _wt.HANDLE, _ct.POINTER(_ct.c_longlong), _wt.LONG, _wt.LPVOID,
        _wt.LPVOID, _wt.BOOL)
    _k32.WaitForSingleObject.restype = _wt.DWORD
    _k32.WaitForSingleObject.argtypes = (_wt.HANDLE, _wt.DWORD)

_local = threading.local()


def _timer():
    """This thread's high-resolution waitable timer, or None if unavailable.

    Per-thread: reprogramming a timer another thread is waiting on would
    move that wait out from under it (UI pacer and mixer sleep in parallel).
    """
    try:
        return _local.h
    except AttributeError:
        h = _k32.CreateWaitableTimerExW(None, None, _HR, _ALL)
        _local.h = h or None
        return _local.h


def sleep(seconds: float) -> None:
    """Sleep `seconds` to sub-millisecond precision when possible."""
    if seconds <= 0:
        return
    h = _timer() if _nt else None
    if h:
        due = _ct.c_longlong(-int(seconds * 1e7))  # negative = relative, 100 ns
        # byref is mandatory: without argtypes a plain c_longlong is passed
        # BY VALUE, so SetWaitableTimer would read its VALUE as the pointer.
        if _k32.SetWaitableTimer(h, _ct.byref(due), 0, None, None, False):
            _k32.WaitForSingleObject(h, _INFINITE)
            return
        # Arming failed, so the timer will never signal and waiting on it
        # would freeze this thread (the pacer or the mixer) forever. Fall
        # through to the OS sleep — coarse beats deadlocked.
    time.sleep(seconds)
