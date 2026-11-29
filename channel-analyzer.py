#!/usr/bin/env python3
"""
You should also be able to use the logs from the rssi example https://github.com/HannHank/hophop/blob/rx-invalid-header/examples/src/bin/rssi.rs
"""

# INFO: I used claude to help me write this visualizer and I was not able to verify the correctness of the computed values.
# I am planning to verify it and change some of the graphical representations, but I wanted to share it as is for now. 
# Any help is welcome.

import argparse
from array import array
from bisect import bisect_left, bisect_right
from collections import deque
import math
import os
import pickle
import queue
import re
import select
import sys
import termios
import threading
import time
import tty
import zlib

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.measure import Measurement
from rich.table import Table
from rich.text import Text

TICKS_PER_SECOND = 69_120_000
TICKS_PER_FRAME = 691_200
SLOTS_PER_FRAME = 24

# Range of levels shown, from an empty bar to a full one
FLOOR_DBM = -110
CEILING_DBM = -40

# Level of samples taken while a packet was being received, which have no RSSI.
# Above every real level, so that maxima pick it up.
RECEIVING = float("inf")

BAR_WIDTH = 13
BLOCKS = " ▁▂▃▄▅▆▇█"
PARTIAL_BARS = " ▏▎▍▌▋▊▉"
# Terminal width from which a history column is shown to the right of the others
MIN_WIDTH_WITH_HISTORY = 100

# Lines between saved states of the analysis; going to a point in the log replays at most this many
SNAPSHOT_EVERY = 1000
# Lines compressed together in the log kept in memory
LOG_BLOCK = 1024
PROGRESS_WIDTH = 30

KEYS_HELP = (
    "space play/pause  ←→ frame  shift+←→ 1 s  PgUp/PgDn 10 s  Home/End start/live  "
    "↑↓ channel  b/B busy  / search  n/N next/prev  g go to  +/- speed  esc clear  q quit"
)

escapes = re.compile("\x1b\\[(.*?)m")
rssi_pattern = re.compile(r"RSSI for ([0-9]+) at ([0-9]+): \[([^]]*)\]")
# Older logs name the channel
missed_pattern = re.compile(r"RSSI missed")
incomplete_pattern = re.compile(r"Sweep incomplete")
# Older rssi example logs have "time Ok(…)" and the full PDC
received_pattern = re.compile(r"Data received: time (?:Ok\()?([0-9]+)\)?, PCC (?:Ok\()?\[([^]]+)\]")
pdc_length_pattern = re.compile(r"PDC length (?:Ok\(([0-9]+)\)|Err\((\w+)\))")
signal_pattern = re.compile(r"RSSI (-?[0-9.]+) dBm, SNR (-?[0-9.]+) dB")
receive_error_pattern = re.compile(r"Receive error: (\w+)")
location_pattern = re.compile(r"\s+\(\S+ \S+:[0-9]+\)\s*$")

EOF = object()


def dbm(raw):
    """Signed dBm of a raw RSSI byte (as printed by defmt), or RECEIVING."""
    if raw == 0:
        return RECEIVING
    return raw - 256 if raw > 127 else raw


def frequency(channel):
    """Center frequency in MHz, as far as it is known (only band 1)."""
    if 1657 <= channel <= 1677:
        return 450.144 + 0.864 * channel
    return None


def clock(seconds):
    """A time like 1:02.50 or 1:00:02.50."""
    (minutes, seconds) = divmod(seconds, 60)
    (hours, minutes) = divmod(int(minutes), 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:05.2f}"
    return f"{minutes}:{seconds:05.2f}"


def parse_clock(text):
    """Seconds from "90", "90s", "1:30" or "1:02:03.5"; ValueError otherwise."""
    seconds = 0.0
    for part in text.strip().removesuffix("s").split(":"):
        seconds = seconds * 60 + float(part)
    if not math.isfinite(seconds):
        raise ValueError(text)
    return seconds


class Channel:
    def __init__(self, number, window):
        self.number = number
        # Per frame: (busy samples, total samples, slot maxima, highest measured level, whether a
        # packet was received); for statistics over the window
        self.frames = deque(maxlen=window)
        # Maximum of every frame, RECEIVING if a packet was received
        self.history = deque(maxlen=500)
        self.packets = 0


class Packet:
    def __init__(self, time, pcc, pdc, rssi, snr):
        self.time = time
        self.pcc = pcc
        self.pdc = pdc
        self.rssi = rssi
        self.snr = snr
        self.channel = None
        # Index of the log line that reported it
        self.line = None


def parse_packet(line):
    """The packet that a "Data received" line reports, or None."""
    received = received_pattern.search(line)
    if not received:
        return None
    (pcc_time, pcc) = received.groups()
    pcc = [int(i) for i in pcc.split(", ")]
    if len(pcc) < 5:
        return None
    pdc = None
    if pdc_length := pdc_length_pattern.search(line):
        (length, error) = pdc_length.groups()
        pdc = int(length) if length is not None else error
    rssi = snr = None
    if signal := signal_pattern.search(line):
        (rssi, snr) = (float(i) for i in signal.groups())
    return Packet(int(pcc_time), pcc, pdc, rssi, snr)


def packet_fields(packet):
    """What is shown about a packet (but its time), by column name."""
    pcc = packet.pcc
    # Fields as in ETSI TS 103 636-4 V2.1.1 Section 6.2
    length = (pcc[0] & 0x0f) + 1
    unit = "slots" if pcc[0] & 0x10 else "subslots"
    mcs = pcc[4] & (0x07 if len(pcc) == 5 else 0x0f)
    if packet.pdc is None:
        pdc = ""
    elif isinstance(packet.pdc, int):
        pdc = f"{packet.pdc} B"
    else:
        pdc = packet.pdc
    return {
        "Ch": str(packet.channel) if packet.channel is not None else "?",
        "Type": "1" if len(pcc) == 5 else "2",
        "Network": f"{pcc[1]:02x}",
        "From": f"{pcc[2]:02x}{pcc[3]:02x}",
        "Length": f"{length} {unit}",
        "MCS": str(mcs),
        "PDC": pdc,
        "RSSI": f"{packet.rssi:.1f} dBm" if packet.rssi is not None else "",
        "SNR": f"{packet.snr:.1f} dB" if packet.snr is not None else "",
    }


class History:
    """The newest frame maxima of a channel, as many as fit, as blocks."""

    def __init__(self, analyzer, levels):
        self.analyzer = analyzer
        self.levels = levels

    def __rich_console__(self, console, options):
        width = options.max_width
        if width <= 0:
            return
        recent = list(self.levels)[-width:]
        text = Text(no_wrap=True)
        for level in [None] * (width - len(recent)) + recent:
            text.append_text(self.analyzer.block(level))
        yield text

    def __rich_measure__(self, console, options):
        return Measurement(0, options.max_width)


class Analyzer:
    def __init__(self, args):
        self.free = args.free
        self.busy = args.busy
        self.window = args.window
        self.channels = {}
        # (start time, channel) of recent frames, to find which channel a packet came in on
        self.recent_frames = deque(maxlen=64)
        # Packets whose frame was not reported yet
        self.pending = []
        self.packets = deque(maxlen=args.packets)
        self.messages = deque(maxlen=4)
        # Why the board stopped; kept apart as the backtrace that follows would push it out
        self.panic = []
        self.receive_errors = 0
        self.missed = 0
        self.incomplete = 0
        self.first_time = None
        # Start times of recent frames, to tell how fast the sweep goes
        self.frame_times = deque(maxlen=200)
        # Lines fed so far, which is where in the log this shows the state at
        self.position = 0
        # Called with every packet once its channel is known (or given up on); not kept in copies
        self.on_packet = None

    def __getstate__(self):
        state = self.__dict__.copy()
        state["on_packet"] = None
        return state

    def channel(self, number):
        if number not in self.channels:
            self.channels[number] = Channel(number, self.window)
        return self.channels[number]

    def feed(self, line):
        """Processes a log line; returns the device time of RSSI frames (to pace replays)."""
        self.position += 1
        line = escapes.sub("", line)

        if rssi := rssi_pattern.search(line):
            (number, start, data) = rssi.groups()
            start = int(start)
            self.frame(self.channel(int(number)), start, [dbm(int(i)) for i in data.split(", ")])
            return start

        if (packet := parse_packet(line)) is not None:
            packet.line = self.position - 1
            self.pending.append(packet)
            self.attribute_pending()
        elif missed_pattern.search(line):
            self.missed += 1
        elif receive_error_pattern.search(line):
            self.receive_errors += 1
        elif incomplete_pattern.search(line):
            self.incomplete += 1
        elif line.strip():
            line = location_pattern.sub("", line.rstrip())
            # The message is in the same line, or (for panics outside of defmt) in the next.
            if ("panicked at" in line and not self.panic) or (
                len(self.panic) == 1 and self.panic[0].endswith(":")
            ):
                self.panic.append(line.strip())
            self.messages.append(line)
        return None

    def frame(self, channel, start, values):
        if self.frame_times and start < self.frame_times[-1]:
            # The device started over; its earlier times are meaningless now.
            self.frame_times.clear()
            self.recent_frames.clear()
            self.first_time = None
        if self.first_time is None:
            self.first_time = start
        self.frame_times.append(start)
        self.recent_frames.append((start, channel))

        # Slots are counted from where the frame starts on the device's clock (as in
        # show-rssi.py), so that they line up from one frame to the next.
        offset = int((start % TICKS_PER_FRAME) / TICKS_PER_FRAME * len(values))
        slots = [None] * SLOTS_PER_FRAME
        busy = 0
        for (i, value) in enumerate(values):
            if value > self.busy:
                busy += 1
            slot = (i + offset) % len(values) * SLOTS_PER_FRAME // len(values)
            if slots[slot] is None or value > slots[slot]:
                slots[slot] = value

        measured = [v for v in values if v != RECEIVING]
        receiving = len(measured) < len(values)
        channel.frames.append((busy, len(values), slots, max(measured, default=None), receiving))
        channel.history.append(max(values))
        self.attribute_pending()

    def attribute_pending(self):
        newest = self.recent_frames[-1][0] if self.recent_frames else None
        still_pending = []
        for packet in self.pending:
            for (start, channel) in reversed(self.recent_frames):
                if start <= packet.time < start + TICKS_PER_FRAME:
                    packet.channel = channel.number
                    channel.packets += 1
                    break
            else:
                # Its frame should have been reported by now; it is not going to be.
                if newest is None or packet.time + 3 * TICKS_PER_FRAME > newest:
                    still_pending.append(packet)
                    continue
            self.packets.appendleft(packet)
            if self.on_packet is not None:
                self.on_packet(packet)
        self.pending = still_pending

    def style(self, level):
        if level is None:
            return "dim"
        if level == RECEIVING:
            return "bold magenta"
        if level > self.busy:
            return "bold red"
        if level > self.free:
            return "yellow"
        return "green"

    @staticmethod
    def fraction(level):
        if level == RECEIVING:
            return 1
        return min(1, max(0, (level - FLOOR_DBM) / (CEILING_DBM - FLOOR_DBM)))

    def block(self, level):
        if level is None:
            return Text(" ")
        return Text(BLOCKS[max(1, round(self.fraction(level) * 8))], style=self.style(level))

    def bar(self, level, receiving):
        if level is None:
            return Text(" " * BAR_WIDTH)
        eighths = round(self.fraction(level) * BAR_WIDTH * 8)
        (full, partial) = divmod(eighths, 8)
        text = "█" * full + (PARTIAL_BARS[partial] if partial else "")
        return Text(text.ljust(BAR_WIDTH), style=self.style(RECEIVING if receiving else level))

    def sweep_rate(self):
        """Frames per second, by device time."""
        if len(self.frame_times) < 2:
            return None
        return (len(self.frame_times) - 1) * TICKS_PER_SECOND / (self.frame_times[-1] - self.frame_times[0])

    def render(self, source, width, cursor=None, selected=None, highlight=None):
        """The screen; cursor marks the channel of the newest frame, selected another one, and
        highlight is the log line of a packet to mark."""
        rate = self.sweep_rate()
        header = Text.assemble(
            ("DECT NR+ channel usage", "bold"),
            f"  from {source}",
        )
        if rate and self.channels:
            header.append(
                f"  ·  {rate / len(self.channels):.1f} sweeps/s, each channel watched "
                f"{rate / len(self.channels) / 100:.0%} of the time"
            )
        if self.receive_errors:
            header.append(f"  ·  {self.receive_errors} receive errors")
        if self.missed:
            header.append(f"  ·  {self.missed} RSSI reports missed")
        if self.incomplete:
            header.append(f"  ·  {self.incomplete} sweeps incomplete")

        # Only when the other columns fit next to it with some to spare
        show_history = width >= MIN_WIDTH_WITH_HISTORY
        table = Table(box=box.SIMPLE_HEAD, padding=(0, 1), collapse_padding=True, show_edge=False, expand=show_history)
        table.add_column("", no_wrap=True)
        table.add_column("Ch", justify="right", no_wrap=True)
        table.add_column("MHz", justify="right", no_wrap=True)
        table.add_column("Level now", min_width=BAR_WIDTH, no_wrap=True)
        table.add_column("dBm", justify="right", no_wrap=True)
        table.add_column("Peak", justify="right", no_wrap=True)
        table.add_column("Busy", justify="right", no_wrap=True)
        table.add_column("Pkts", justify="right", no_wrap=True)
        table.add_column("Slots in frame", min_width=SLOTS_PER_FRAME, no_wrap=True)
        if show_history:
            table.add_column("History", ratio=1)

        for channel in sorted(self.channels.values(), key=lambda c: c.number):
            (_, _, _, now, receiving) = channel.frames[-1]
            peak = max((f[3] for f in channel.frames if f[3] is not None), default=None)
            busy = sum(f[0] for f in channel.frames)
            total = sum(f[1] for f in channel.frames)
            share = busy / total if total else 0

            slots = Text()
            for slot in range(SLOTS_PER_FRAME):
                slots.append_text(self.block(max(
                    (f[2][slot] for f in channel.frames if f[2][slot] is not None),
                    default=None,
                )))

            mhz = frequency(channel.number)
            row = [
                Text("▸", style="bold") if channel.number == cursor else " ",
                Text(str(channel.number), style="reverse" if channel.number == selected else ""),
                f"{mhz:.3f}" if mhz else "",
                self.bar(now, receiving),
                Text("" if now is None else str(now), style="bold magenta" if receiving else ""),
                "" if peak is None else str(peak),
                Text(f"{share:.0%}", style="bold red" if share >= 0.1 else "yellow" if share > 0 else "dim"),
                Text(str(channel.packets), style="bold magenta" if channel.packets else "dim"),
                slots,
            ]
            if show_history:
                row.append(History(self, channel.history))
            table.add_row(*row)

        legend = Text.assemble(
            ("█ free", self.style(self.free)), f" ≤ {self.free} dBm < ",
            ("█ possible", self.style(self.busy)), f" ≤ {self.busy} dBm < ",
            ("█ busy", self.style(self.busy + 1)), "  ",
            ("█ receiving a packet", self.style(RECEIVING)), "  ·  ",
            f"Busy: share of the time above {self.busy} dBm or receiving, over the last {self.window} frames",
            style="dim",
        )

        parts = [header, table, legend]
        if self.panic:
            parts.insert(1, Text("Board stopped: " + " ".join(self.panic), style="bold red"))

        # Newest first; those whose channel is not known yet too, as they are what came in last
        shown = (self.pending[::-1] + list(self.packets))[:self.packets.maxlen]
        if shown:
            packets = Table(box=box.SIMPLE_HEAD, padding=(0, 1), collapse_padding=True, show_edge=False, title="Recent packets", title_justify="left")
            for name in ["Time", "Ch", "Type", "Network", "From", "Length", "MCS", "PDC", "RSSI", "SNR"]:
                packets.add_column(name, justify="right")
            for packet in shown:
                packets.add_row(
                    f"{(packet.time - (self.first_time or packet.time)) / TICKS_PER_SECOND:.2f} s",
                    *packet_fields(packet).values(),
                    style="reverse" if highlight is not None and packet.line == highlight else None,
                )
            parts.append(packets)

        if self.messages:
            parts.append(Text("Other output:", style="bold"))
            parts.extend(Text(m, style="dim", no_wrap=True, overflow="ellipsis") for m in self.messages)

        return Group(*parts)


def freeze(analyzer):
    return zlib.compress(pickle.dumps(analyzer, pickle.HIGHEST_PROTOCOL), 1)


def thaw(frozen):
    return pickle.loads(zlib.decompress(frozen))


class Log:
    """All lines read so far, compressed in blocks so that long recordings fit in memory."""

    def __init__(self):
        self.blocks = []
        self.tail = []
        # The block that was decompressed last, as (number, lines)
        self.cached = (None, None)

    def __len__(self):
        return len(self.blocks) * LOG_BLOCK + len(self.tail)

    def append(self, line):
        self.tail.append(line)
        if len(self.tail) == LOG_BLOCK:
            self.blocks.append(zlib.compress("\n".join(self.tail).encode(), 1))
            self.tail = []

    def __getitem__(self, index):
        (number, offset) = divmod(index, LOG_BLOCK)
        if number == len(self.blocks):
            return self.tail[offset]
        if self.cached[0] != number:
            self.cached = (number, zlib.decompress(self.blocks[number]).decode().split("\n"))
        return self.cached[1][offset]


class Recording:
    """Everything read so far, with what it takes to show any point of it again.

    A point in the log is given by its position, the number of lines up to it."""

    def __init__(self, args):
        self.args = args
        self.log = Log()
        # The analysis of everything read
        self.head = Analyzer(args)
        self.head.on_packet = self.packet_attributed
        self.snapshot_positions = [0]
        self.snapshots = [freeze(self.head)]
        # Per RSSI frame: the position after its line, seconds since the first frame (running on
        # over restarts of the device), its channel, and whether that channel went busy in it
        self.frame_positions = array("q")
        self.frame_seconds = array("d")
        self.frame_channels = array("l")
        self.frame_rises = array("b")
        self.busy_before = {}
        self.previous_time = None
        self.offset = 0.0
        # (channel, position from which that is known) of packets, by log line; to search for
        # them, and to show them with their channel
        self.packets_placed = {}
        self.ended = False

    def add(self, line):
        """Takes in a line; returns the device time of RSSI frames."""
        line = escapes.sub("", line).rstrip("\r\n")
        self.log.append(line)
        device_time = self.head.feed(line)
        if device_time is not None:
            self.index_frame(device_time)
        if self.head.position % SNAPSHOT_EVERY == 0:
            self.snapshot_positions.append(self.head.position)
            self.snapshots.append(freeze(self.head))
        return device_time

    def index_frame(self, device_time):
        seconds = device_time / TICKS_PER_SECOND
        if self.previous_time is None:
            self.offset = -seconds
        elif device_time < self.previous_time:
            # The device started over; carry on from where it was.
            self.offset = self.frame_seconds[-1] + TICKS_PER_FRAME / TICKS_PER_SECOND - seconds
        self.previous_time = device_time

        channel = self.head.recent_frames[-1][1]
        busy = channel.history[-1] > self.args.busy
        self.frame_positions.append(self.head.position)
        self.frame_seconds.append(self.offset + seconds)
        self.frame_channels.append(channel.number)
        self.frame_rises.append(busy and not self.busy_before.get(channel.number, False))
        self.busy_before[channel.number] = busy

    def packet_attributed(self, packet):
        self.packets_placed[packet.line] = (packet.channel, self.head.position)

    def copy_head(self):
        return pickle.loads(pickle.dumps(self.head, pickle.HIGHEST_PROTOCOL))

    def seek(self, analyzer, position):
        """The analysis up to a position, made from the given one if that is on the way."""
        i = bisect_right(self.snapshot_positions, position) - 1
        if analyzer is None or not self.snapshot_positions[i] <= analyzer.position <= position:
            analyzer = thaw(self.snapshots[i])
        for index in range(analyzer.position, position):
            analyzer.feed(self.log[index])
        return analyzer

    def start(self):
        """Position of the first frame."""
        return self.frame_positions[0] if self.frame_positions else 0

    def next_frame(self, position):
        k = bisect_right(self.frame_positions, position)
        return self.frame_positions[k] if k < len(self.frame_positions) else None

    def previous_frame(self, position):
        k = bisect_left(self.frame_positions, position) - 1
        return self.frame_positions[k] if k >= 0 else None

    def seconds_at(self, position):
        """Time of the newest frame up to a position."""
        k = bisect_right(self.frame_positions, position) - 1
        return self.frame_seconds[k] if k >= 0 else 0.0

    def position_at(self, seconds, before):
        """Position of the newest frame up to a time, or (not before) of the first one from it."""
        if not self.frame_positions:
            return 0
        if before:
            k = bisect_right(self.frame_seconds, seconds) - 1
            return self.frame_positions[max(k, 0)]
        k = bisect_left(self.frame_seconds, seconds)
        return self.frame_positions[k] if k < len(self.frame_positions) else len(self.log)

    def busy(self, position, forward, channel):
        """Position of the next (or previous) frame where a channel, any one if None, went busy."""
        if forward:
            frames = range(bisect_right(self.frame_positions, position), len(self.frame_positions))
        else:
            frames = range(bisect_left(self.frame_positions, position) - 1, -1, -1)
        for k in frames:
            if self.frame_rises[k] and (channel is None or self.frame_channels[k] == channel):
                return self.frame_positions[k]
        return None

    def searchable(self, index, line):
        """A line with what it says about a packet spelled out, to search in."""
        if "Data received" not in line or (packet := parse_packet(line)) is None:
            return line
        packet.channel = self.packets_placed.get(index, (None, None))[0]
        fields = " ".join(f"{name.lower()}={value.replace(' ', '')}" for (name, value) in packet_fields(packet).items())
        return f"{line} {fields}"

    def search(self, pattern, start, forward):
        """Index of the first line from index start on (or back from it) that matches, or that
        reports a packet if pattern is None."""
        indices = range(start, len(self.log)) if forward else range(min(start, len(self.log) - 1), -1, -1)
        for index in indices:
            line = self.log[index]
            if pattern is None:
                if "Data received" in line:
                    return index
            elif pattern.search(self.searchable(index, line)):
                return index
        return None

    def shown_from(self, index):
        """Position from which a line is shown best: for a packet, once its channel is known."""
        placed = self.packets_placed.get(index)
        return placed[1] if placed is not None else index + 1


class Player:
    """Which point of the recording is shown, and how that changes with keys and over time."""

    def __init__(self, recording, args):
        self.recording = recording
        # What is shown, unless that is the newest state (live)
        self.view = None
        self.playing = False
        self.speed = args.speed
        # Seconds into the recording and wall clock time that a playback is aligned to
        self.anchor = None
        self.selected = None
        self.pattern = None
        self.query = ""
        # Index of the line the last search found, and the position it went to for it
        self.match = None
        self.match_position = None
        # (kind, text) while a search or time is typed in
        self.prompt = None
        self.notice = ""
        self.quit = False

    @property
    def analyzer(self):
        return self.recording.head if self.view is None else self.view

    @property
    def position(self):
        return self.analyzer.position

    def replay(self):
        """Plays from the start."""
        self.view = self.recording.seek(None, self.recording.start())
        self.play()

    def play(self):
        self.playing = True
        self.anchor = (self.recording.seconds_at(self.position), time.monotonic())

    def follow(self):
        self.view = None
        self.playing = False

    def go(self, target, pause=False, stay_live=True):
        """Shows the state at a position, playing on from there if it was."""
        if target is None:
            return
        recording = self.recording
        target = max(recording.start(), min(target, len(recording.log)))
        if self.view is None and stay_live and target >= len(recording.log):
            return
        self.view = recording.seek(self.view, target)
        if pause:
            self.playing = False
        if self.playing:
            self.anchor = (recording.seconds_at(target), time.monotonic())

    def tick(self, caught_up):
        """Moves a playback on; returns whether anything changed."""
        if not self.playing:
            return False
        recording = self.recording
        due = self.anchor[0] + (time.monotonic() - self.anchor[1]) * self.speed
        k = bisect_right(recording.frame_seconds, due) - 1
        if k < len(recording.frame_positions) - 1:
            target = recording.frame_positions[max(k, 0)]
        elif recording.ended:
            self.go(len(recording.log), pause=True)
            self.notice = "end of the log"
            return True
        elif caught_up:
            self.follow()
            return True
        else:
            # Ahead of what was read so far
            target = recording.frame_positions[-1]
        if target <= self.position:
            return False
        self.view = recording.seek(self.view, target)
        return True

    def set_speed(self, speed):
        speed = min(1024, max(1 / 64, speed))
        if self.playing:
            now = time.monotonic()
            self.anchor = (self.anchor[0] + (now - self.anchor[1]) * self.speed, now)
        self.speed = speed
        self.notice = f"speed {speed:g}×"

    def select(self, step):
        numbers = sorted(self.recording.head.channels)
        if not numbers:
            return
        if self.selected not in numbers:
            self.selected = numbers[0] if step > 0 else numbers[-1]
        else:
            self.selected = numbers[max(0, min(len(numbers) - 1, numbers.index(self.selected) + step))]

    def find(self, forward):
        recording = self.recording
        position = self.position
        if self.match is not None and position == self.match_position:
            # On from the match shown, even to one in the same frame
            start = self.match + 1 if forward else self.match - 1
        else:
            start = position if forward else position - 1
        index = recording.search(self.pattern, start, forward)
        if index is None:
            what = "match" if self.pattern else "packet"
            self.notice = f"no later {what}, N searches back" if forward else f"no earlier {what}"
            return
        self.match = index
        self.match_position = max(recording.start(), min(recording.shown_from(index), len(recording.log)))
        self.go(self.match_position, stay_live=False)

    def key(self, key):
        """Acts on a key; returns whether anything changed."""
        if self.prompt is not None:
            self.edit(key)
            return True
        recording = self.recording
        position = self.position
        self.notice = ""
        if key == " ":
            if self.view is None:
                self.view = recording.copy_head()
            elif self.playing:
                self.playing = False
            else:
                self.play()
        elif key == "right":
            self.go(recording.next_frame(position), pause=True)
        elif key == "left":
            self.go(recording.previous_frame(position), pause=True)
        elif key in ("shift+right", "shift+left", "pgdn", "pgup"):
            step = {"shift+right": 1, "shift+left": -1, "pgdn": 10, "pgup": -10}[key]
            self.go(recording.position_at(recording.seconds_at(position) + step, before=step < 0))
        elif key == "home":
            self.go(recording.start())
        elif key == "end":
            self.follow()
        elif key in ("up", "down"):
            self.select(1 if key == "down" else -1)
        elif key in ("b", "B"):
            forward = key == "b"
            target = recording.busy(position, forward, self.selected)
            if target is None:
                which = f"channel {self.selected}" if self.selected is not None else "a channel"
                self.notice = f"{which} goes busy no {'later' if forward else 'earlier'}"
            else:
                self.go(target, stay_live=False)
        elif key in ("n", "N"):
            self.find(forward=key == "n")
        elif key == "/":
            self.prompt = ("search", "")
        elif key == "g":
            self.prompt = ("time", "")
        elif key in ("+", "="):
            self.set_speed(self.speed * 2)
        elif key == "-":
            self.set_speed(self.speed / 2)
        elif key == "esc":
            self.selected = self.pattern = self.match = self.match_position = None
            self.query = ""
        elif key == "q":
            self.quit = True
        else:
            return False
        return True

    def edit(self, key):
        (kind, text) = self.prompt
        if key == "esc":
            self.prompt = None
        elif key == "enter":
            self.prompt = None
            self.submit(kind, text)
        elif key == "backspace":
            self.prompt = (kind, text[:-1])
        elif len(key) == 1 and key.isprintable():
            self.prompt = (kind, text + key)

    def submit(self, kind, text):
        recording = self.recording
        if kind == "search":
            self.query = text
            if not text:
                self.pattern = None
                self.notice = "n/N go through packets"
                return
            try:
                self.pattern = re.compile(text, re.IGNORECASE)
            except re.error:
                self.pattern = re.compile(re.escape(text), re.IGNORECASE)
            # From the newest state, the only way is back.
            self.find(forward=self.view is not None)
            return

        text = text.strip()
        try:
            seconds = parse_clock(text.lstrip("+-"))
        except ValueError:
            self.notice = f"not a time: {text}"
            return
        if text.startswith("+"):
            seconds = recording.seconds_at(self.position) + seconds
        elif text.startswith("-"):
            seconds = recording.seconds_at(self.position) - seconds
        self.go(recording.position_at(seconds, before=False))

    def status(self):
        if self.prompt is not None:
            (kind, text) = self.prompt
            if kind == "search":
                label = "Search (regex; for packets e.g. from=3a4b, network=21, ch=1657): "
            else:
                label = "Go to (seconds, m:ss, or +/- seconds): "
            return Text.assemble((label, "bold"), text, ("█", "blink"), ("   enter to go, esc to cancel", "dim"))

        recording = self.recording
        position = self.position
        now = recording.seconds_at(position)
        total = recording.seconds_at(len(recording.log))
        if self.view is None:
            mode = ("● LIVE", "bold red")
        elif self.playing:
            mode = (f"▶ {self.speed:g}×", "bold green")
        else:
            mode = ("❚❚ paused", "bold yellow")
        filled = round(now / total * PROGRESS_WIDTH) if total else PROGRESS_WIDTH
        text = Text.assemble(
            mode, f"  {clock(now)} / {clock(total)}  ",
            ("━" * filled, "bold"), ("─" * (PROGRESS_WIDTH - filled), "dim"),
            (f"  line {position}", "dim"),
            no_wrap=True, overflow="ellipsis",
        )
        if self.selected is not None:
            text.append("  ")
            text.append(f"channel {self.selected}", style="reverse")
        text.append(f"  n/N: {'“' + self.query + '”' if self.query else 'packets'}", style="dim")
        if recording.ended:
            text.append("  input ended", style="dim")
        if self.notice:
            text.append(f"  {self.notice}", style="italic yellow")
        return text

    def render(self, source, width, interactive):
        analyzer = self.analyzer
        cursor = None
        if self.view is not None and analyzer.recent_frames:
            cursor = analyzer.recent_frames[-1][1].number
        parts = [self.status()]
        if self.match is not None and self.match_position == analyzer.position:
            parts.append(Text(f"→ {self.recording.log[self.match]}", style="dim", no_wrap=True, overflow="ellipsis"))
        parts.append(analyzer.render(source, width, cursor=cursor, selected=self.selected, highlight=self.match))
        if interactive:
            parts.append(Text(KEYS_HELP, style="dim"))
        return Group(*parts)


class Keys:
    """Keys pressed in the terminal; read from it directly, so that standard input can carry the log."""

    TOKENS = re.compile(r"\x1b\[[0-9;]*[A-Za-z~]|\x1bO[A-Za-z]|\x1b|.", re.S)
    ARROWS = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}
    TILDES = {"1": "home", "7": "home", "4": "end", "8": "end", "5": "pgup", "6": "pgdn"}

    def __init__(self, fd):
        self.fd = fd
        self.saved = termios.tcgetattr(fd)
        # Keys come in one by one and are not echoed; ctrl+c still interrupts.
        tty.setcbreak(fd)

    @classmethod
    def open(cls):
        """Keys, or None if there is no terminal to read them from."""
        try:
            fd = os.open("/dev/tty", os.O_RDONLY)
        except OSError:
            return None
        try:
            return cls(fd)
        except termios.error:
            os.close(fd)
            return None

    def close(self):
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
        os.close(self.fd)

    def read(self, timeout):
        """The keys pressed, waiting for some for at most timeout seconds."""
        (ready, _, _) = select.select([self.fd], [], [], timeout)
        if not ready:
            return []
        data = os.read(self.fd, 1024).decode(errors="replace")
        return [self.name(token) for token in self.TOKENS.findall(data)]

    @classmethod
    def name(cls, token):
        if token == "\x1b":
            return "esc"
        if token in ("\r", "\n"):
            return "enter"
        if token in ("\x7f", "\x08"):
            return "backspace"
        if not token.startswith("\x1b") or len(token) < 3:
            return token
        (parameters, final) = (token[2:-1], token[-1])
        if final == "~":
            return cls.TILDES.get(parameters.split(";")[0], token)
        name = cls.ARROWS.get(final, token)
        # Any modifier (shift, alt, ctrl) makes for the bigger step
        if ";" in parameters and parameters.split(";")[1] != "1":
            return f"shift+{name}"
        return name


def read_lines(source, lines):
    """Puts the source's lines into the queue, following a file as it grows."""
    if source == "-":
        for line in sys.stdin:
            lines.put(line)
        lines.put(EOF)
        return

    with open(source, errors="replace") as file:
        partial = ""
        while True:
            line = file.readline()
            if not line:
                time.sleep(0.1)
                continue
            partial += line
            if partial.endswith("\n"):
                lines.put(partial)
                partial = ""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("log", help="log file to follow, or - for standard input")
    parser.add_argument("--free", type=int, default=-85, help="highest level of a free channel, in dBm (default: %(default)s)")
    parser.add_argument("--busy", type=int, default=-71, help="level above which a channel is busy, in dBm (default: %(default)s)")
    parser.add_argument("--window", type=int, default=25, help="frames per channel for the Busy, Peak and Slots columns (default: %(default)s)")
    parser.add_argument("--packets", type=int, default=6, help="number of recent packets shown (default: %(default)s)")
    parser.add_argument("--replay", action="store_true", help="start at the beginning and play the log at the speed it was recorded, instead of showing the newest")
    parser.add_argument("--speed", type=float, default=1.0, help="speed up a replay by this factor (default: %(default)s)")
    args = parser.parse_args()
    if args.free > args.busy:
        parser.error("--free must not be above --busy")
    if args.speed <= 0:
        parser.error("--speed must be positive")

    if args.log == "-":
        sys.stdin.reconfigure(errors="replace")
    lines = queue.Queue(maxsize=10_000)
    threading.Thread(target=read_lines, args=(args.log, lines), daemon=True).start()

    recording = Recording(args)
    player = Player(recording, args)
    console = Console()
    source = "standard input" if args.log == "-" else args.log
    live = None
    keys = None
    next_refresh = 0

    try:
        while not player.quit:
            # Take in what came, but not for so long that keys wait.
            deadline = time.monotonic() + 0.05
            taken = 0
            while not recording.ended:
                try:
                    line = lines.get_nowait()
                except queue.Empty:
                    break
                if line is EOF:
                    recording.ended = True
                    break
                device_time = recording.add(line)
                taken += 1
                if live is None:
                    if device_time is None:
                        # Until the analysis starts, this is the output of building and flashing.
                        sys.stdout.write(line)
                        continue
                    live = Live(console=console, screen=True, auto_refresh=False)
                    live.start()
                    keys = Keys.open()
                    if args.replay:
                        player.replay()
                if taken % 256 == 0 and time.monotonic() > deadline:
                    break
            caught_up = lines.empty()

            if live is None:
                if recording.ended:
                    break
                if not taken:
                    time.sleep(0.05)
                continue

            pressed = False
            wait = 0.02 if caught_up else 0
            if keys is not None:
                for key in keys.read(wait):
                    pressed |= player.key(key)
            else:
                time.sleep(wait)
                if recording.ended and not player.playing:
                    break
            player.tick(caught_up)

            now = time.monotonic()
            if pressed or now >= next_refresh:
                live.update(player.render(source, console.width, keys is not None), refresh=True)
                next_refresh = now + (0.05 if player.playing else 0.2)
    except KeyboardInterrupt:
        pass
    finally:
        if live is not None:
            live.stop()
        if keys is not None:
            keys.close()

    if recording.head.channels:
        # Keep what was shown on screen after leaving the full screen view.
        analyzer = player.analyzer if player.analyzer.channels else recording.head
        console.print(analyzer.render(source, console.width))
    else:
        sys.exit("No RSSI reports seen; is this the output of the channel-analyzer example?")


if __name__ == "__main__":
    main()
