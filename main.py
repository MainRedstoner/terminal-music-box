#!/usr/bin/env python3
"""Convenience launcher: python main.py [args]  (same as python -m tmb).

Handy flag: --latency-ms N simulates N ms of audio output delay, to try the
latency calibration as on a very slow machine.
"""
from tmb.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())