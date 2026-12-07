#!/usr/bin/env python3
"""A50 audio I/O on the Pi, and a tonight-testable check of the headset.

The A50 base station is a normal USB sound card on the Pi (see the probe). This
module plays PCM to the headset's speakers and captures its mic, using aplay /
arecord so there are no extra Python dependencies. The bridge (milestones 4-5)
feeds these from/to the Xbox; this file can also be run directly to confirm the
headset half works without any Xbox:

    python3 -m bridge.audio --tone        # play a tone - you should hear it
    python3 -m bridge.audio --mic 6       # record 6s of mic, report the level
    python3 -m bridge.audio --loopback 8  # mic -> speakers, hear yourself (8s)

Device names are by card name, so they survive a card-number change.
"""

import argparse
import array
import math
import subprocess
import sys
import time

# A50 "game" audio device. Playback is 48 kHz stereo; mic capture is 16 kHz mono
# (from the probe's stream report). plughw lets ALSA convert if needed.
GAME_DEVICE = "plughw:CARD=A50,DEV=0"
PLAYBACK_RATE = 48000
PLAYBACK_CHANNELS = 2
MIC_RATE = 16000
MIC_CHANNELS = 1
SAMPLE_FMT = "S16_LE"
# ALSA buffering. aplay/arecord default to a ~500 ms buffer (~125 ms periods),
# which put ~0.5 s of lag on game audio. Bridge use wants small buffers:
# BUFFER_US total, PERIOD_US per wake-up. Raise them if you hear crackles.
BUFFER_US = 60000
PERIOD_US = 10000


class Playback:
    """Open the headset speakers; call write(pcm) with S16_LE stereo 48k bytes."""

    def __init__(self, device=GAME_DEVICE, rate=PLAYBACK_RATE, channels=PLAYBACK_CHANNELS,
                 buffer_us=None, period_us=None):
        self.proc = subprocess.Popen(
            ["aplay", "-q", "-t", "raw", "-D", device, "-f", SAMPLE_FMT,
             "-c", str(channels), "-r", str(rate),
             "-B", str(buffer_us or BUFFER_US), "-F", str(period_us or PERIOD_US),
             "-"],
            stdin=subprocess.PIPE)

    def write(self, pcm):
        self.proc.stdin.write(pcm)

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class Capture:
    """Open the headset mic; call read(nbytes) for S16_LE mono 16k bytes."""

    def __init__(self, device=GAME_DEVICE, rate=MIC_RATE, channels=MIC_CHANNELS,
                 buffer_us=None, period_us=None):
        self.proc = subprocess.Popen(
            ["arecord", "-q", "-t", "raw", "-D", device, "-f", SAMPLE_FMT,
             "-c", str(channels), "-r", str(rate),
             "-B", str(buffer_us or BUFFER_US), "-F", str(period_us or PERIOD_US),
             "-"],
            stdout=subprocess.PIPE)

    def read(self, nbytes):
        return self.proc.stdout.read(nbytes)

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _sine(freq, secs, rate=PLAYBACK_RATE, channels=PLAYBACK_CHANNELS, amp=0.3):
    n = int(secs * rate)
    buf = array.array("h")
    scale = int(amp * 32767)
    for i in range(n):
        s = int(scale * math.sin(2 * math.pi * freq * i / rate))
        for _ in range(channels):
            buf.append(s)
    return buf.tobytes()


def _rms_and_peak(pcm):
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0, 0
    peak = max(abs(s) for s in samples)
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    return rms, peak


def play_tone(freq=440.0, secs=2.0):
    print(f"Playing a {int(freq)} Hz tone on the A50 for {secs:g}s. You should hear it.")
    pb = Playback()
    try:
        pb.write(_sine(freq, secs))
    finally:
        pb.close()


def play_chime():
    """An unmistakable ascending arpeggio - nothing the headset makes on its own."""
    notes = [523.25, 659.25, 783.99, 1046.50]  # C5 E5 G5 C6
    print("Playing an ascending 4-note chime (C-E-G-C) on the A50.")
    pb = Playback()
    try:
        for i, f in enumerate(notes):
            # gentle fade so notes are distinct, last one held longer
            secs = 0.6 if i == len(notes) - 1 else 0.28
            n = int(secs * PLAYBACK_RATE)
            buf = array.array("h")
            for k in range(n):
                env = min(1.0, k / 400, (n - k) / 400)  # short attack/release
                s = int(0.35 * 32767 * env * math.sin(2 * math.pi * f * k / PLAYBACK_RATE))
                buf.append(s)
                buf.append(s)
            pb.write(buf.tobytes())
    finally:
        pb.close()


def mic_test(secs=6.0):
    print(f"Recording {secs:g}s from the A50 mic. Talk, tap the mic, make noise...")
    cap = Capture()
    try:
        want = int(secs * MIC_RATE) * 2  # 2 bytes/sample, mono
        chunks = []
        got = 0
        end = time.monotonic() + secs + 2
        while got < want and time.monotonic() < end:
            d = cap.read(min(4096, want - got))
            if not d:
                break
            chunks.append(d)
            got += len(d)
    finally:
        cap.close()
    pcm = b"".join(chunks)
    rms, peak = _rms_and_peak(pcm)
    pct = min(100, int(peak / 32767 * 100))
    bar = "#" * (pct // 3)
    print(f"  captured {len(pcm)} bytes; RMS={rms:.0f} peak={peak} ({pct}%)")
    print(f"  level [{bar:<34}]")
    if peak < 200:
        print("  RESULT: NEARLY_SILENT - mic may be muted or not capturing")
    else:
        print("  RESULT: MIC_OK - captured real audio from the headset mic")


def loopback(secs=8.0):
    print(f"Mic -> speakers for {secs:g}s. You should hear yourself (expect some lag).")
    cap = Capture()
    pb = Playback(rate=MIC_RATE, channels=MIC_CHANNELS)  # match mic format
    try:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            d = cap.read(2048)
            if d:
                pb.write(d)
    finally:
        cap.close()
        pb.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tone", nargs="?", const=440.0, type=float, metavar="HZ",
                    help="play a test tone (default 440 Hz)")
    ap.add_argument("--chime", action="store_true",
                    help="play a distinctive ascending chime")
    ap.add_argument("--mic", nargs="?", const=6.0, type=float, metavar="SECS",
                    help="record the mic and report the level")
    ap.add_argument("--loopback", nargs="?", const=8.0, type=float, metavar="SECS",
                    help="route mic to speakers so you hear yourself")
    args = ap.parse_args()

    if args.chime:
        play_chime()
    elif args.tone is not None:
        play_tone(args.tone)
    elif args.mic is not None:
        mic_test(args.mic)
    elif args.loopback is not None:
        loopback(args.loopback)
    else:
        ap.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
