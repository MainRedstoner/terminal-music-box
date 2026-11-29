#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
audio-doctor v2 -- comprehensive Linux audio repair tool

Single file, stdlib only, pure ASCII output (safe on terminals without
Unicode fonts). Designed to work on headless servers and live systems.

What it does:
  * Full environment scan (cards, devices, mixers, modules, holders)
  * Automatic problem analysis with concrete, copy-pasteable fixes
  * One-shot auto repair (volumes, mutes, routing, auto-mute)
  * Per-device listening test
  * Default output switching (writes ~/.asoundrc, reversible)
  * Advanced inspection (kernel modules, PCM params, device holders)
  * Diagnostic report export

Usage:
    python3 audio-doctor.py
"""

import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave

# ---------------------------------------------------------------- styling

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"
CLEAR = "\033[2J\033[H"

VERSION = "2.0"


def c(text, color):
    return "{}{}{}".format(color, text, RESET)


def clear_screen():
    sys.stdout.write(CLEAR)
    sys.stdout.flush()


def header(sub=""):
    print(c("+------------------------------------------------------------+", CYAN))
    print(c("|            AUDIO DOCTOR  v{}  -  Linux audio repair            |".format(VERSION), CYAN + BOLD))
    print(c("+------------------------------------------------------------+", CYAN))
    if sub:
        print(c("  " + sub, DIM))
        print()


def ask(msg="Press Enter to continue..."):
    try:
        input("\n" + c(msg, DIM))
    except (EOFError, KeyboardInterrupt):
        pass


def prompt(msg, default=""):
    try:
        v = input(c(msg, YELLOW)).strip()
    except (EOFError, KeyboardInterrupt):
        return default
    return v if v else default


def ok(text):
    return c("[ OK ] " + text, GREEN)


def warn(text):
    return c("[WARN] " + text, YELLOW)


def bad(text):
    return c("[FAIL] " + text, RED)


def info(text):
    return c("[INFO] " + text, CYAN)


# ---------------------------------------------------------------- exec

def run(cmd, timeout=15, quiet_stderr=True):
    """Run shell command, return (rc, stdout, stderr). Never raises."""
    try:
        p = subprocess.run(
            cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, universal_newlines=True,
        )
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "timeout after {}s".format(timeout)
    except Exception as exc:  # pragma: no cover
        return -1, "", str(exc)


def have(cmd):
    return shutil.which(cmd) is not None


# ---------------------------------------------------------------- detect

def list_cards():
    """Parse /proc/asound/cards -> [{num, id, driver, desc}]"""
    cards = []
    path = "/proc/asound/cards"
    if not os.path.exists(path):
        return cards
    cur = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                m = re.match(r"\s*(\d+)\s+\[(\S+)\s*\]\s*:\s*(\S*)\s*-\s*(.*)", raw)
                if m:
                    cur = {
                        "num": int(m.group(1)),
                        "id": m.group(2),
                        "driver": m.group(3),
                        "desc": m.group(4).strip(),
                    }
                    cards.append(cur)
                elif cur is not None and raw.strip():
                    cur["desc"] += " / " + raw.strip()
    except OSError:
        pass
    return cards


def list_playback_devices():
    """Parse aplay -l -> [{card, device, name}]"""
    devs = []
    if not have("aplay"):
        return devs
    rc, out, _ = run("aplay -l")
    for line in out.splitlines():
        # device name may contain spaces ("ALC272 Analog"), so capture
        # non-greedily up to the trailing bracket block.
        m = re.match(r"card (\d+): (\S+).*?device (\d+): (.+?) \[(.*?)\]\s*$", line)
        if m:
            devs.append({
                "card": int(m.group(1)),
                "device": int(m.group(3)),
                "name": m.group(5),
            })
    return devs


def mixer_state(card):
    """Return list of dicts for playback controls with volume/mute info.

    None if amixer unavailable / card unreadable.
    """
    if not have("amixer"):
        return None
    rc, out, _ = run("amixer -c {} 2>/dev/null".format(card))
    if rc != 0:
        return None

    controls = []
    blocks = re.split(r"(?=Simple mixer control )", out)
    for block in blocks:
        m = re.search(r"Simple mixer control '(.+?)'", block)
        if not m:
            continue
        name = m.group(1)
        if "Playback" not in block:
            continue
        values = []
        muted = None
        for line in block.splitlines():
            if "Playback" not in line:
                continue
            pm = re.search(r"Playback (\d+) \[(\d+)%\] \[(-?[\d.]+)dB\](?:\s*\[(on|off)\])?", line)
            if pm:
                values.append({
                    "raw": int(pm.group(1)),
                    "pct": int(pm.group(2)),
                    "db": float(pm.group(3)),
                    "switch": pm.group(4),
                })
                if pm.group(4) == "off":
                    muted = True
        if not values:
            continue
        avg = sum(v["pct"] for v in values) / len(values)
        controls.append({
            "name": name,
            "pct": int(avg),
            "min_pct": min(v["pct"] for v in values),
            "muted": bool(muted),
            "has_switch": any(v["switch"] for v in values),
        })
    return controls


def default_pcm_lines():
    """Return the description block for the default PCM.

    ALSA may expose it either as bare 'default' or as 'default:CARD=xxx'
    (the latter when only one card is present), so match both.
    """
    if not have("aplay"):
        return ["(aplay not installed)"]
    rc, out, _ = run("aplay -L")
    lines = [l for l in out.splitlines() if l.strip()]
    for i, line in enumerate(lines):
        head = line.strip()
        if head == "default" or head.startswith("default:"):
            return lines[i:i + 3]
    return lines[:4] if lines else ["(empty)"]


def sound_server_state():
    """Return dict describing pulse/pipewire presence."""
    state = {"pactl": have("pactl"), "wpctl": have("wpctl"),
             "pipewire": False, "pulse": False}
    rc, out, _ = run("systemctl is-active pipewire pipewire-pulse pulseaudio 2>/dev/null")
    if "active" in out:
        if "pipewire" in out:
            state["pipewire"] = True
        if "pulse" in out:
            state["pulse"] = True
    return state


def kernel_modules():
    """Return list of loaded snd_* modules."""
    rc, out, _ = run("lsmod 2>/dev/null")
    mods = []
    for line in out.splitlines():
        name = line.split()[0] if line.split() else ""
        if name.startswith("snd") or name in ("soundcore", "usbcore"):
            mods.append(line.split()[0])
    return mods


def device_holders():
    """Return list of processes holding /dev/snd devices."""
    holders = []
    rc, out, _ = run("fuser -v /dev/snd/* 2>&1")
    if rc not in (0, 1):
        return holders
    for line in out.splitlines():
        if "/dev/snd" in line:
            holders.append(line.strip())
    return holders


def pcm_hw_params():
    """Read active hw_params for all PCM devices."""
    lines = []
    base = "/proc/asound"
    if not os.path.isdir(base):
        return lines
    for card in sorted(os.listdir(base)):
        if not card.startswith("card"):
            continue
        cdir = os.path.join(base, card)
        if not os.path.isdir(cdir):
            continue
        for entry in sorted(os.listdir(cdir)):
            if not entry.startswith("pcm"):
                continue
            sub = os.path.join(cdir, entry, "sub0")
            hp = os.path.join(sub, "hw_params")
            if os.path.exists(hp):
                try:
                    txt = open(hp, encoding="utf-8", errors="replace").read().strip()
                except OSError:
                    continue
                if txt and txt != "closed":
                    lines.append("{} / {}: {}".format(card, entry, txt))
    return lines


def collect_state():
    """Collect everything needed for analysis."""
    cards = list_cards()
    state = {
        "aplay": have("aplay"),
        "amixer": have("amixer"),
        "paplay": have("paplay"),
        "pacat": have("pacat"),
        "cards": cards,
        "devices": list_playback_devices(),
        "mixers": {},
        "default_lines": default_pcm_lines(),
        "server": sound_server_state(),
        "modules": kernel_modules(),
        "holders": device_holders(),
        "hw_params": pcm_hw_params(),
    }
    for card in cards:
        state["mixers"][card["num"]] = mixer_state(card["num"])
    return state


# ---------------------------------------------------------------- analyze

def analyze(state):
    """Return (problems, fixes, notes).

    problems: list of human readable issue strings
    fixes:    list of shell commands / actions
    notes:    informational lines
    """
    problems = []
    fixes = []
    notes = []

    # --- player availability
    if not state["aplay"]:
        problems.append("aplay is missing; the project falls back to NullBackend and stays silent")
        fixes.append("sudo apt update && sudo apt install -y alsa-utils")

    if not state["amixer"]:
        problems.append("amixer is missing; volume/mute cannot be inspected")
        fixes.append("sudo apt install -y alsa-utils")

    # --- sound cards
    if not state["cards"]:
        problems.append("no sound card detected by the kernel")
        notes.append("check hardware: lspci -nn | grep -i audio")
        notes.append("check modules: lsmod | grep snd")
        notes.append("if a VM, make sure the virtual sound card is enabled")
        return problems, fixes, notes

    # --- per-card mixer
    any_audible_candidate = False
    for card in state["cards"]:
        num = card["num"]
        controls = state["mixers"].get(num)
        if controls is None:
            notes.append("card {}: mixer unreadable (amixer issue)".format(num))
            continue
        if not controls:
            notes.append("card {}: no playback controls exposed".format(num))
            continue
        muted = [x["name"] for x in controls if x["muted"]]
        low = [x for x in controls if x["pct"] < 60 and not x["muted"]]
        if muted:
            problems.append("card {}: muted control(s): {}".format(num, ", ".join(muted)))
            for name in muted:
                fixes.append("amixer -c {} sset '{}' 100% unmute".format(num, name))
        if low:
            desc = ", ".join("{}={}%".format(x["name"], x["pct"]) for x in low)
            problems.append("card {}: low volume: {}".format(num, desc))
            for x in low:
                fixes.append("amixer -c {} sset '{}' 100%".format(num, x["name"]))
        if not muted and not low:
            any_audible_candidate = True

    # --- auto-mute
    for card in state["cards"]:
        rc, out, _ = run("amixer -c {} cget 'Auto-Mute Mode' 2>/dev/null".format(card["num"]))
        if "Item0: 'Enabled'" in out:
            problems.append("card {}: Auto-Mute Mode is Enabled (jack insertion silences speakers)"
                            .format(card["num"]))
            fixes.append("amixer -c {} sset 'Auto-Mute Mode' Disabled".format(card["num"]))

    # --- device holders
    if state["holders"]:
        problems.append("some process is holding /dev/snd devices")
        notes.append("holders:")
        for h in state["holders"][:6]:
            notes.append("  " + h)
        fixes.append("fuser -v /dev/snd/*    # find and stop the holder")

    # --- default routing sanity
    if state["default_lines"]:
        first = state["default_lines"][0]
        notes.append("default PCM resolves to: {}".format(first))

    # --- HDMI suspicion
    hdmi_devs = [d for d in state["devices"] if "HDMI" in d["name"].upper()]
    if hdmi_devs:
        notes.append("{} HDMI output(s) present; if headphones are used, make sure "
                     "default is not an HDMI device".format(len(hdmi_devs)))

    # --- sound server
    if state["server"]["pipewire"] or state["server"]["pulse"]:
        notes.append("a sound server is running (PipeWire/PulseAudio); ALSA default may be virtual")
        if state["server"]["pactl"]:
            fixes.append("pactl list short sinks && pactl set-default-sink <name>")

    if not problems:
        if any_audible_candidate:
            notes.append("mixer levels look healthy; if still silent, test each device ([3])")
        else:
            notes.append("no obvious mixer problem found")

    return problems, fixes, notes


def print_analysis(state):
    problems, fixes, notes = analyze(state)

    print(c("\n== Detected problems ==", BOLD))
    if not problems:
        print("  " + ok("no obvious problem detected"))
    for i, p in enumerate(problems, 1):
        print("  {}. {}".format(i, bad(p)))

    if fixes:
        print(c("\n== Suggested fixes ==", BOLD))
        seen = set()
        for f in fixes:
            if f in seen:
                continue
            seen.add(f)
            print("  " + c("$ ", DIM) + f)

    if notes:
        print(c("\n== Notes ==", BOLD))
        for n in notes:
            print("  " + info(n))

    return problems, fixes


# ---------------------------------------------------------------- sound

def make_tone(freq=440.0, seconds=1.2, sr=44100, amp=12000):
    fd, path = tempfile.mkstemp(prefix="ad_tone_", suffix=".wav")
    os.close(fd)
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = bytearray()
        for i in range(int(sr * seconds)):
            frames += struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / sr)))
        w.writeframes(bytes(frames))
    return path


def play_on(device, freq=440.0, seconds=1.2):
    """Return (ok, error)."""
    if not have("aplay"):
        return False, "aplay not installed"
    path = make_tone(freq, seconds)
    try:
        rc, out, err = run('aplay -q -D "{}" "{}" 2>&1'.format(device, path), timeout=25)
        if rc == 0:
            return True, ""
        msg = (err or out or "unknown").strip().splitlines()
        return False, msg[0] if msg else "unknown"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------------------------------------------------------------- actions

def do_auto_repair():
    clear_screen()
    header("Automatic repair")

    fixed = []
    manual = []

    print(c("[1/6] checking player tools", BOLD))
    if not have("aplay"):
        print("  " + bad("aplay missing"))
        manual.append("sudo apt update && sudo apt install -y alsa-utils")
        print("  " + warn("install it first, then re-run this tool"))
        ask()
        return
    print("  " + ok("aplay present"))

    print(c("\n[2/6] scanning cards", BOLD))
    cards = list_cards()
    if not cards:
        print("  " + bad("no card"))
        ask()
        return
    for card in cards:
        print("  card {num}: {id} ({desc})".format(**card))

    print(c("\n[3/6] raising volume and clearing mutes", BOLD))
    for card in cards:
        num = card["num"]
        controls = mixer_state(num) or []
        touched = 0
        for ctl in controls:
            if ctl["muted"] or ctl["pct"] < 100:
                run("amixer -c {} sset '{}' 100% unmute".format(num, ctl["name"]))
                touched += 1
        if touched:
            print("  card {}: adjusted {} control(s)".format(num, touched))
            fixed.append("card {}: volumes set to 100%, mutes cleared".format(num))
        else:
            print("  card {}: already at 100%, nothing to do".format(num))

    print(c("\n[4/6] disabling Auto-Mute Mode", BOLD))
    for card in cards:
        rc, out, _ = run("amixer -c {} cget 'Auto-Mute Mode' 2>/dev/null".format(card["num"]))
        if "Enabled" in out:
            run("amixer -c {} sset 'Auto-Mute Mode' Disabled".format(card["num"]))
            print("  card {}: disabled".format(card["num"]))
            fixed.append("card {}: Auto-Mute disabled".format(card["num"]))
        elif out:
            print("  card {}: not enabled".format(card["num"]))
        else:
            print("  card {}: no Auto-Mute control".format(card["num"]))

    print(c("\n[5/6] listening test", BOLD))
    devs = list_playback_devices()
    if not devs:
        print("  " + bad("no playback device"))
        ask()
        return

    heard = []
    silent = []
    for d in devs:
        dev = "plughw:{},{}".format(d["card"], d["device"])
        print("  -> {}  ({})".format(dev, d["name"]))
        ok_play, err = play_on(dev)
        if not ok_play:
            print("     " + bad("cannot open: " + err))
            continue
        ans = prompt("     heard sound? (y/N): ").lower()
        if ans in ("y", "yes"):
            print("     " + ok("audible"))
            heard.append(d)
        else:
            print("     " + warn("opens but silent"))
            silent.append(d)

    print(c("\n[6/6] results", BOLD))
    if heard:
        best = heard[0]
        print("  " + ok("audible on card {} device {} ({})".format(
            best["card"], best["device"], best["name"])))
        if len(cards) > 1:
            write_asoundrc(best["card"])
            print("  " + ok("default routed to card {} via ~/.asoundrc".format(best["card"])))
            fixed.append("~/.asoundrc -> hw:{},0".format(best["card"]))
        print("\n  Next: cd ~/terminal-music-box && python3 main.py")
    else:
        print("  " + bad("no device produced sound"))
        print("\n  Manual steps to try:")
        print("    1. sudo apt install -y alsa-utils   (if aplay was missing)")
        print("    2. check headphone jack / speaker switch on the laptop")
        print("    3. check BIOS audio setting")
        print("    4. lspci -nn | grep -i audio")
        print("    5. dmesg | grep -i snd")

    if fixed:
        print(c("\n  Changes applied:", BOLD))
        for f in fixed:
            print("    " + f)
    if manual:
        print(c("\n  Still manual:", BOLD))
        for m in manual:
            print("    " + m)

    ask()


def write_asoundrc(card_num):
    path = os.path.expanduser("~/.asoundrc")
    content = (
        "# generated by audio-doctor\n"
        "pcm.!default {{\n"
        "    type plug\n"
        "    slave.pcm \"hw:{n},0\"\n"
        "}}\n"
        "ctl.!default {{\n"
        "    type hw\n"
        "    card {n}\n"
        "}}\n"
    ).format(n=card_num)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return True
    except OSError:
        return False


def remove_asoundrc():
    path = os.path.expanduser("~/.asoundrc")
    if os.path.exists(path):
        try:
            os.unlink(path)
            return True
        except OSError:
            return False
    return False


# ---------------------------------------------------------------- screens

def screen_overview():
    clear_screen()
    header("Environment overview")
    state = collect_state()

    print(c("-- Tools", BOLD))
    for name, flag in (("aplay", state["aplay"]), ("amixer", state["amixer"]),
                       ("paplay", state["paplay"]), ("pacat", state["pacat"])):
        print("   {:<8} {}".format(name, ok("present") if flag else bad("missing")))

    print(c("\n-- Sound cards", BOLD))
    if not state["cards"]:
        print("   " + bad("none"))
    for card in state["cards"]:
        controls = state["mixers"].get(card["num"]) or []
        muted = [x["name"] for x in controls if x["muted"]]
        low = [x["name"] for x in controls if x["pct"] < 60 and not x["muted"]]
        tag = ""
        if muted:
            tag = "  " + bad("muted: " + ", ".join(muted))
        elif low:
            tag = "  " + warn("low: " + ", ".join(low))
        elif controls:
            tag = "  " + ok("levels ok")
        print("   card {num} [{id}] {driver}{tag}".format(tag=tag, **card))
        if controls:
            for ctl in controls:
                print("     {:<14} {:>3}%{}".format(
                    ctl["name"], ctl["pct"], "  MUTED" if ctl["muted"] else ""))

    print(c("\n-- Playback devices", BOLD))
    if not state["devices"]:
        print("   " + warn("none"))
    for d in state["devices"]:
        print("   hw:{},{}  {}".format(d["card"], d["device"], d["name"]))

    print(c("\n-- Default PCM", BOLD))
    for line in state["default_lines"] or ["(unknown)"]:
        print("   " + line)

    print(c("\n-- Routing files", BOLD))
    any_file = False
    for path in ("/etc/asound.conf", os.path.expanduser("~/.asoundrc")):
        if os.path.exists(path):
            any_file = True
            print("   " + c(path, CYAN))
            try:
                for line in open(path, encoding="utf-8", errors="replace").read().splitlines()[:8]:
                    print("     " + line)
            except OSError:
                pass
    if not any_file:
        print("   (none)")

    print(c("\n-- Kernel modules", BOLD))
    mods = state["modules"]
    print("   " + (", ".join(mods[:12]) if mods else bad("no snd modules loaded")))

    srv = state["server"]
    print(c("\n-- Sound server", BOLD))
    if srv["pipewire"]:
        print("   PipeWire (active)")
    elif srv["pulse"]:
        print("   PulseAudio (active)")
    else:
        print("   none, pure ALSA")

    ask()


def screen_diagnose():
    clear_screen()
    header("Diagnosis")
    state = collect_state()
    problems, fixes = print_analysis(state)
    ask()


def screen_test():
    clear_screen()
    header("Device listening test")
    devs = list_playback_devices()
    if not devs:
        print(bad("No playback device."))
        if not have("aplay"):
            print("\n" + warn("aplay missing. Install:")+"\n  sudo apt install -y alsa-utils")
        ask()
        return

    print("A short tone will play on each device. Answer honestly.\n")
    results = []
    for d in devs:
        dev = "plughw:{},{}".format(d["card"], d["device"])
        print(c("-> {}".format(dev), BOLD) + "  ({})".format(d["name"]))
        played, err = play_on(dev)
        if not played:
            print("   " + bad("cannot open: " + err))
            results.append((dev, d["name"], "fail"))
            continue
        ans = prompt("   heard? (y/N): ").lower()
        if ans in ("y", "yes"):
            print("   " + ok("audible"))
            results.append((dev, d["name"], "audible"))
        else:
            print("   " + warn("opens but silent"))
            results.append((dev, d["name"], "silent"))

    print("\n" + c("Results", BOLD))
    for dev, name, verdict in results:
        color = GREEN if verdict == "audible" else (YELLOW if verdict == "silent" else RED)
        print("   {:<16} {:<32} {}".format(dev, name[:32], c(verdict, color)))

    heard = [r for r in results if r[2] == "audible"]
    if heard:
        print("\n" + ok("First working device: " + heard[0][0]))
        print("  Use menu [5] to make it the default.")
    ask()


def screen_mixer():
    clear_screen()
    header("Mixer control")
    cards = list_cards()
    if not cards:
        print(bad("No sound card."))
        ask()
        return

    print(c("-- Select card", BOLD))
    for card in cards:
        controls = mixer_state(card["num"]) or []
        muted = [x["name"] for x in controls if x["muted"]]
        tag = card_tag(controls, muted)
        print("   [{}] card {}: {}".format(card["num"], card["num"], card["id"]) + tag)

    sel = prompt("\nCard number (Enter to cancel): ")
    if not sel or not sel.isdigit():
        return
    num = int(sel)
    if num not in [x["num"] for x in cards]:
        print(bad("no such card"))
        ask()
        return

    while True:
        clear_screen()
        header("Mixer - card {}".format(num))
        controls = mixer_state(num) or []
        if not controls:
            print(warn("no playback controls"))
        else:
            print(c("{:<16} {:>5}  {}".format("CONTROL", "VOL", "STATE"), BOLD))
            for ctl in controls:
                state_txt = c("MUTED", RED) if ctl["muted"] else c("on", GREEN)
                print("  {:<16} {:>4}%  {}".format(ctl["name"], ctl["pct"], state_txt))

        print("\n  " + c("Actions", BOLD))
        print("    1) set every control to 100% and unmute")
        print("    2) set one control")
        print("    3) mute one control")
        print("    4) save state (alsactl store, needs sudo)")
        print("    0) back")

        op = prompt("\nSelect: ")
        if op == "1":
            for ctl in controls:
                run("amixer -c {} sset '{}' 100% unmute".format(num, ctl["name"]))
            print("  " + ok("all controls raised"))
            ask()
        elif op == "2":
            name = prompt("control name: ")
            val = prompt("percent (0-100): ")
            if name and val.isdigit():
                run("amixer -c {} sset '{}' {}%".format(num, name, val))
                print("  " + ok("done"))
            else:
                print("  " + bad("invalid input"))
            ask()
        elif op == "3":
            name = prompt("control name: ")
            if name:
                run("amixer -c {} sset '{}' mute".format(num, name))
                print("  " + ok("muted"))
            ask()
        elif op == "4":
            if os.geteuid() == 0:
                rc, _, err = run("alsactl store")
                print("  " + (ok("saved") if rc == 0 else bad(err)))
            else:
                print("  " + warn("run: sudo alsactl store"))
            ask()
        else:
            return


def card_tag(controls, muted):
    if muted:
        return "  " + bad("muted: " + ", ".join(muted))
    if controls and all(x["pct"] >= 60 for x in controls):
        return "  " + ok("levels ok")
    return ""


def screen_switch_default():
    clear_screen()
    header("Default output")
    cards = list_cards()
    if not cards:
        print(bad("No sound card."))
        ask()
        return

    print(c("-- Choose default card", BOLD))
    for card in cards:
        print("   [{}] card {}: {}  {}".format(card["num"], card["num"], card["id"], card["desc"]))
    print("   [0] remove ~/.asoundrc (restore built-in default)")

    sel = prompt("\nSelect: ")
    if not sel or not sel.isdigit():
        return
    n = int(sel)

    if n == 0:
        if remove_asoundrc():
            print("  " + ok("~/.asoundrc removed"))
        else:
            print("  " + warn("no ~/.asoundrc to remove"))
        ask()
        return

    if n not in [x["num"] for x in cards]:
        print(bad("no such card"))
        ask()
        return

    if write_asoundrc(n):
        print("  " + ok("wrote ~/.asoundrc -> hw:{},0".format(n)))
        print("\n  Testing default:")
        played, err = play_on("default")
        print("  " + (ok("playback ok") if played else bad("failed: " + err)))
    else:
        print(bad("could not write ~/.asoundrc"))
    ask()


def screen_advanced():
    clear_screen()
    header("Advanced inspection")
    state = collect_state()

    print(c("-- Kernel modules", BOLD))
    print("   " + (", ".join(state["modules"]) or bad("none")))

    print(c("\n-- PCM hardware params (active streams)", BOLD))
    if state["hw_params"]:
        for line in state["hw_params"]:
            print("   " + line)
    else:
        print("   (no active stream)")

    print(c("\n-- Device holders", BOLD))
    if state["holders"]:
        for line in state["holders"]:
            print("   " + line)
    else:
        print("   (none)")

    print(c("\n-- dmesg audio lines", BOLD))
    rc, out, _ = run("dmesg 2>/dev/null | grep -iE 'snd|hda|audio' | tail -12")
    print("\n".join("   " + l for l in out.splitlines()) or "   (unavailable)")

    print(c("\n-- PCI audio devices", BOLD))
    rc, out, _ = run("lspci -nn 2>/dev/null | grep -iE 'audio|multimedia'")
    print("\n".join("   " + l for l in out.splitlines()) or "   (none)")

    ask()


def screen_report():
    clear_screen()
    header("Export diagnostic report")
    state = collect_state()
    problems, fixes, notes = analyze(state)

    lines = []
    lines.append("audio-doctor report")
    lines.append("time: " + time.strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("host: " + (run("hostname")[1] or "?"))
    lines.append("kernel: " + (run("uname -r")[1] or "?"))
    lines.append("")
    lines.append("== tools ==")
    for name in ("aplay", "amixer", "paplay", "pacat"):
        lines.append("  {:<8} {}".format(name, have(name)))
    lines.append("")
    lines.append("== cards ==")
    for card in state["cards"]:
        lines.append("  card {num}: {id} {desc}".format(**card))
        for ctl in (state["mixers"].get(card["num"]) or []):
            lines.append("    {:<14} {:>3}%{}".format(
                ctl["name"], ctl["pct"], " MUTED" if ctl["muted"] else ""))
    if not state["cards"]:
        lines.append("  (none)")
    lines.append("")
    lines.append("== devices ==")
    for d in state["devices"]:
        lines.append("  hw:{},{}  {}".format(d["card"], d["device"], d["name"]))
    lines.append("")
    lines.append("== default ==")
    for line in state["default_lines"]:
        lines.append("  " + line)
    lines.append("")
    lines.append("== problems ==")
    for p in problems:
        lines.append("  - " + p)
    if not problems:
        lines.append("  (none)")
    lines.append("")
    lines.append("== suggested fixes ==")
    for f in fixes:
        lines.append("  $ " + f)
    lines.append("")
    lines.append("== modules ==")
    lines.append("  " + ", ".join(state["modules"]))
    lines.append("")
    lines.append("== holders ==")
    for h in state["holders"]:
        lines.append("  " + h)
    lines.append("")

    path = os.path.expanduser("~/audio-report.txt")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        print(ok("written to " + path))
        print("\n" + DIM + "(copy this file back for analysis)" + RESET)
    except OSError as exc:
        print(bad("write failed: " + str(exc)))
    ask()


# ---------------------------------------------------------------- main

def main():
    if not sys.platform.startswith("linux"):
        print("This tool only works on Linux.")
        return

    while True:
        clear_screen()
        header()
        print("   " + c("[1]", BOLD) + " Overview        - cards, devices, mixers, defaults")
        print("   " + c("[2]", BOLD) + " Diagnose        - detect problems, show fixes")
        print("   " + c("[3]", BOLD) + " Test devices    - find out what actually sounds")
        print("   " + c("[4]", BOLD) + " Mixer           - per-card volume and mute")
        print("   " + c("[5]", BOLD) + " Default output  - switch between cards")
        print("   " + c("[6]", BOLD) + " Auto repair     - one shot: fix everything possible")
        print("   " + c("[7]", BOLD) + " Advanced        - modules, PCM params, holders")
        print("   " + c("[8]", BOLD) + " Save report     - export diagnostics to a file")
        print("   " + c("[0]", BOLD) + " Quit")

        try:
            choice = prompt("\nSelect: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return

        if choice == "1":
            screen_overview()
        elif choice == "2":
            screen_diagnose()
        elif choice == "3":
            screen_test()
        elif choice == "4":
            screen_mixer()
        elif choice == "5":
            screen_switch_default()
        elif choice == "6":
            do_auto_repair()
        elif choice == "7":
            screen_advanced()
        elif choice == "8":
            screen_report()
        elif choice == "0":
            print("Bye.")
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\ninterrupted.")
