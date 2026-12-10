#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2014-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Sweep every dome tag and report the unreachable ones.

The dome ring carries tags 1..360, one per degree (the original
ring was 801..982, 2 degrees per tag: use --min-tag 801 --max-tag 982
--revolution 180 --park-tag 900 for it). A dirty or dead tag sensor makes the
dome miss its stop: the controller drives past the target and lands somewhere
else. This script commands "MEADE DOMO MOVER = NNN" for every tag in the
range, polls STATUS while the dome moves, and reports each tag as reached,
missed (landed on a different tag), no-ACK or timeout. It also lists tags
never observed in any STATUS frame during the whole sweep - the dome drove
over them without the sensor ever reading them, the signature of a dead tag.

If the controller reports a blank position (uninitialized, e.g. after a
power cycle or an interrupted move), the script initializes it the same way
the DomeLNA driver does: PARAR + RESET, then a move to the park tag until
STATUS reports a real position. It re-initializes mid-sweep if the position
goes blank again.

Every serial transaction is logged with its round-trip time on "dbg" lines;
high-level lines carry a wall-clock timestamp and the elapsed sweep time.

WARNING: this MOVES the dome through a full revolution. Do not run it while
chimera is using the dome; stop chimera (or park the telescope) first. A
full sweep takes hours on the real hardware.

Works against the real controller or the simulator:

    python -m chimera_lna.simulators.dome --port 5001 --tags-per-second 100
    dome_tag_sweep.py socket://127.0.0.1:5001 --min-tag 801 --max-tag 982 \\
        --revolution 180 --park-tag 900

Usage:
    dome_tag_sweep.py [device] [--start 1] [--end 360] [--step 1]
                      [--tags 160,200,290,20] [--tries 3]
                      [--report dome_tag_report.txt]
"""

import argparse
import datetime
import re
import signal
import sys
import time

import serial

# Prolific USB adapter the controller ships with; pass the device to override
DEFAULT_DEVICE = (
    "/dev/serial/by-id/usb-Prolific_Technology_Inc._USB-Serial_Controller_D-if00-port0"
)

MIN_TAG = 1
MAX_TAG = 360
# park azimuth 155, one tag per degree
PARK_TAG = 155

# Same strict frame layout as DomeLNA (motor EMI corrupts single bytes while
# the dome moves, so anything not matching exactly is discarded); the 3-char
# tag field may be zero- or space-padded.
STATUS_RE = re.compile(r"^ {8}( {2}\d| \d{2}|\d{3}) \*([01]{16})$")
STATUS_BLANK_RE = re.compile(r"^ {11} \*[01]{16}$")

# unrecognized STATUS replies shown on the main log before going quiet, so a
# changed frame format is obvious instead of a silent timeout
SHOW_BAD_FRAMES = 5

T0 = time.monotonic()


def log(msg):
    now = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"{now} +{time.monotonic() - T0:7.1f}s  {msg}", flush=True)


def dbg(msg):
    # "dbg" prefix so log watchers can filter the per-command firehose out
    now = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    print(f"dbg {now} {msg}", flush=True)


class DomeLink:
    """Minimal serial front-end to the dome controller (driver-compatible)."""

    def __init__(
        self, device, baud=9600, timeout=10.0, min_tag=MIN_TAG, max_tag=MAX_TAG
    ):
        self.tty = serial.serial_for_url(device, baudrate=baud, timeout=timeout)
        self.timeout = timeout
        self.min_tag = min_tag
        self.max_tag = max_tag
        self.corrupt_frames = 0

    def command(self, cmd):
        self.tty.reset_output_buffer()
        self.tty.reset_input_buffer()
        t0 = time.monotonic()
        self.tty.write(f"{cmd}\r".encode())
        reply = ""
        while "\r" not in reply:
            waiting = self.tty.in_waiting
            data = self.tty.read(waiting if waiting else 1)
            reply += data.decode(errors="replace")
            if (time.monotonic() - t0) > self.timeout:
                break
        reply = reply.replace("\r", "")
        dbg(f"[{time.monotonic() - t0:5.2f}s] '{cmd}' -> {reply!r}")
        return reply

    def command_with_retries(self, cmd, tries=3, retry_delay=2.0):
        for attempt in range(tries):
            if "ACK" in self.command(cmd):
                return True
            if attempt + 1 < tries:
                time.sleep(retry_delay)
        return False

    def status(self):
        """(tag, busy) for a valid frame, "blank" if uninitialized, else None."""
        reply = self.command("MEADE PROG STATUS")
        m = STATUS_RE.match(reply)
        if m and self.min_tag <= int(m.group(1)) <= self.max_tag:
            return int(m.group(1)), m.group(2)[3] == "1"
        if STATUS_BLANK_RE.match(reply):
            return "blank"
        if reply:
            self.corrupt_frames += 1
            if self.corrupt_frames <= SHOW_BAD_FRAMES:
                log(f"unrecognized STATUS frame: {reply!r}")
        return None

    def reset(self, retry_delay=2.0):
        self.command_with_retries("MEADE PROG PARAR")
        self.command_with_retries("MEADE PROG RESET")
        # the controller needs a moment to come back before it takes a move
        time.sleep(retry_delay)


def wait_idle(link, deadline, seen, poll_interval=0.5):
    """
    Poll STATUS until the controller reports idle, collecting every tag
    observed on the way into `seen`. Returns the final (tag, busy) status,
    or None on timeout.
    """
    while time.monotonic() < deadline:
        status = link.status()
        if isinstance(status, tuple):
            seen.add(status[0])
            if not status[1]:
                return status
        time.sleep(poll_interval)
    return None


def initialize(link, park_tag, slew_timeout, tries=5):
    """
    Driver-style initialization: PARAR + RESET, then drive to the park tag
    until STATUS reports a real position. The DomeLNA driver retries this
    endlessly from its control loop; here each call gets `tries` attempts.
    Returns True when the dome answers with a valid idle position.
    """
    for attempt in range(1, tries + 1):
        log(
            f"initializing dome (attempt {attempt}/{tries}): "
            f"reset + move to park tag {park_tag}"
        )
        link.reset()
        if not link.command_with_retries(f"MEADE DOMO MOVER = {park_tag:03d}"):
            log("init move was not acknowledged")
            continue
        status = wait_idle(link, time.monotonic() + slew_timeout, set())
        if isinstance(status, tuple):
            log(f"dome initialized at tag {status[0]}")
            return True
        log("dome did not report a valid position after the init move")
    return False


def sweep_tag(link, target, tries, slew_timeout, seen):
    """
    Try to put the dome on `target`. Returns an outcome dict:
    result is one of "ok", "missed", "no-ack", "timeout".
    """
    for attempt in range(1, tries + 1):
        t_attempt = time.monotonic()
        if not link.command_with_retries(f"MEADE DOMO MOVER = {target:03d}"):
            # a NAK usually means the controller is busy or wedged; a reset
            # is what the driver does before retrying a refused move
            log(f"tag {target}: no ACK on attempt {attempt}, resetting controller")
            link.reset()
            if attempt == tries:
                return {"result": "no-ack", "tries": attempt}
            continue
        status = wait_idle(link, time.monotonic() + slew_timeout, seen)
        if status is None:
            log(
                f"tag {target}: attempt {attempt} timed out after "
                f"{time.monotonic() - t_attempt:.1f}s without a valid idle frame"
            )
            return {"result": "timeout", "tries": attempt}
        landed = status[0]
        if landed == target:
            return {"result": "ok", "tries": attempt}
        log(
            f"tag {target}: attempt {attempt} landed on {landed} "
            f"after {time.monotonic() - t_attempt:.1f}s"
        )
        if attempt == tries:
            return {"result": "missed", "landed": landed, "tries": attempt}
    return {"result": "no-ack", "tries": tries}


def tag_distance(tag_a, tag_b, revolution):
    distance = abs(tag_a - tag_b) % revolution
    return min(distance, revolution - distance)


def format_report(device, targets, outcomes, seen, corrupt_frames, elapsed, revolution):
    bad = {t: o for t, o in outcomes.items() if o["result"] != "ok"}
    counts = {}
    for outcome in outcomes.values():
        counts[outcome["result"]] = counts.get(outcome["result"], 0) + 1
    never_seen = sorted(t for t in targets if t not in seen)

    lines = [
        "LNA dome tag sweep report",
        f"date:    {datetime.datetime.now().isoformat(timespec='seconds')}",
        f"device:  {device}",
        f"tags:    {min(targets)}..{max(targets)} ({len(targets)} commanded)",
        f"elapsed: {elapsed / 60:.1f} min",
        "",
        f"commanded: {len(outcomes)}  reached: {counts.get('ok', 0)}  "
        f"missed: {counts.get('missed', 0)}  no-ack: {counts.get('no-ack', 0)}  "
        f"timeout: {counts.get('timeout', 0)}",
        f"corrupt status frames discarded: {corrupt_frames}",
        "",
    ]

    if bad:
        lines.append("UNREACHABLE TAGS:")
        for tag in sorted(bad):
            outcome = bad[tag]
            detail = f"after {outcome['tries']} tries"
            if outcome["result"] == "missed":
                landed = outcome["landed"]
                off = tag_distance(tag, landed, revolution)
                detail = f"landed on {landed} ({off} tags off) {detail}"
            duration = outcome.get("seconds")
            if duration is not None:
                detail += f", {duration:.0f}s"
            lines.append(f"  {tag:3d}  {outcome['result']:8s}{detail}")
    else:
        lines.append("All commanded tags were reached.")

    lines.append("")
    if never_seen:
        lines.append("Tags never observed in any STATUS frame (possible dead sensors):")
        lines.append("  " + ", ".join(str(t) for t in never_seen))
    else:
        lines.append("Every commanded tag was observed at least once.")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("device", nargs="?", default=DEFAULT_DEVICE)
    parser.add_argument("--baud", type=int, default=9600)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--min-tag", type=int, default=MIN_TAG)
    parser.add_argument("--max-tag", type=int, default=MAX_TAG)
    parser.add_argument(
        "--revolution",
        type=int,
        help="tags in one full turn (default: max-tag - min-tag + 1)",
    )
    parser.add_argument("--park-tag", type=int, default=PARK_TAG)
    parser.add_argument("--start", type=int, help="first tag (default: min-tag)")
    parser.add_argument("--end", type=int, help="last tag (default: max-tag)")
    parser.add_argument("--step", type=int, default=1)
    parser.add_argument(
        "--tags",
        help="comma-separated tags to visit in order, instead of a range",
    )
    parser.add_argument(
        "--tries", type=int, default=3, help="move attempts before flagging a tag"
    )
    parser.add_argument(
        "--slew-timeout",
        type=float,
        default=300.0,
        help="seconds to wait for one move to finish",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=0.0,
        help="seconds to rest the rotation motor between tags",
    )
    parser.add_argument(
        "--lamp",
        action="store_true",
        help="flat lamp on for the whole run (lights the dome camera view)",
    )
    parser.add_argument(
        "--report",
        default="dome_tag_report.txt",
        help="report file path ('-' to skip writing)",
    )
    args = parser.parse_args()
    # a plain kill must still run the cleanup (lamp off) in main's finally
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    revolution = args.revolution or args.max_tag - args.min_tag + 1
    if args.tags:
        targets = [int(t) for t in args.tags.split(",")]
    else:
        start = args.min_tag if args.start is None else args.start
        end = args.max_tag if args.end is None else args.end
        targets = list(range(start, end + 1, args.step))
    if not targets or not all(args.min_tag <= t <= args.max_tag for t in targets):
        parser.error(f"tags must be within {args.min_tag}..{args.max_tag}")
    if not args.min_tag <= args.park_tag <= args.max_tag:
        parser.error(f"park tag must be within {args.min_tag}..{args.max_tag}")

    log(f"opening {args.device} @ {args.baud} 8N1 (timeout {args.timeout}s)")
    link = DomeLink(
        args.device,
        baud=args.baud,
        timeout=args.timeout,
        min_tag=args.min_tag,
        max_tag=args.max_tag,
    )

    if args.lamp:
        log(f"flat lamp on: {link.command_with_retries('MEADE FLAT_WEAK LIGAR')}")
    try:
        return sweep(link, args, targets, revolution)
    finally:
        if args.lamp:
            # the controller occasionally drops a DESLIGAR; insist
            ok = link.command_with_retries("MEADE FLAT_WEAK DESLIGAR", tries=6)
            log(f"flat lamp off: {ok}")


def sweep(link, args, targets, revolution):
    status = link.status()
    log(f"initial status: {status}")
    if status is None:
        log(
            "Dome is not answering STATUS - check the link "
            "(dome_serial_probe.py) before sweeping."
        )
        return 2
    if status == "blank" and not initialize(link, args.park_tag, args.slew_timeout):
        log("Could not initialize the dome; aborting.")
        return 2

    seen = set()
    outcomes = {}
    t_sweep = time.monotonic()

    log(
        f"visiting {len(targets)} tags ({targets[0]}..{targets[-1]}), "
        f"{args.tries} tries each, ring {args.min_tag}..{args.max_tag}"
    )
    try:
        for n, target in enumerate(targets, 1):
            t_tag = time.monotonic()
            outcome = sweep_tag(link, target, args.tries, args.slew_timeout, seen)
            outcome["seconds"] = time.monotonic() - t_tag
            outcomes[target] = outcome
            detail = f"({outcome['seconds']:.1f}s, {outcome['tries']} tries)"
            if outcome["result"] == "missed":
                detail = f"landed {outcome['landed']} {detail}"
            log(f"[{n:3d}/{len(targets)}] tag {target}: {outcome['result']} {detail}")
            # an interrupted move can leave the controller uninitialized;
            # catch it here or every following tag times out too
            if outcome["result"] == "timeout" and link.status() == "blank":
                log("position went blank after a timeout")
                if not initialize(link, args.park_tag, args.slew_timeout):
                    log("Could not re-initialize the dome; aborting the sweep.")
                    break
            if args.pause:
                time.sleep(args.pause)
    except KeyboardInterrupt:
        log("interrupted - reporting on the tags swept so far")

    report = format_report(
        args.device,
        targets,
        outcomes,
        seen,
        link.corrupt_frames,
        time.monotonic() - t_sweep,
        revolution,
    )
    print("\n" + report, flush=True)
    if args.report != "-":
        with open(args.report, "w") as f:
            f.write(report)
        log(f"report written to {args.report}")

    return 0 if all(o["result"] == "ok" for o in outcomes.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
