#!/usr/bin/env python3
"""Isochronous audio pump for the headset: bridges the gadget's iso endpoints
to the A50.

The real dongle carries headset audio over interface 1, alt 1 (iso):
    ep 0x06 OUT iso, 228 B/frame  -> speaker (Xbox -> us)   = FunctionFS ep3
    ep 0x87 IN  iso,  64 B/frame  -> mic     (us -> Xbox)   = FunctionFS ep4

Every iso packet is ONE GIP AUDIO_SAMPLES (0x60) message, not raw PCM. Captured
from the Xbox (2026-12-06), one per 1 ms:
    60 23 <seq> c0 81 00 + 192 B PCM      (c0 81 00 = 192 as a padded varint;
                                            192 B = 1 ms of 48 kHz stereo S16)
Mic packets (us -> Xbox) are 0x60 messages too, but device->host samples start
with a le16 flow_rate (speaker bytes per 8 ms = 1536), per the xone driver:
    60 23 <seq> 32 + 00 06 + 48 B PCM      (54 B; 1 ms of 24 kHz mono S16)
What goes wrong otherwise, all seen on a real Xbox:
  * raw PCM: parsed as garbage GIP (phantom ACKs, controller drift);
  * no flow_rate: static on game/chat audio, and once a console restart.
Every mic packet is checked (check_mic_packet) before it is queued.

Both directions use Linux AIO (bridge.aio) with a few requests queued. A plain
read()/write() keeps one request queued and dropped 44 of every 45 packets.
The gadget must run at full-speed: at high-speed the Pi 4's dwc2 delivered
about one iso packet per second.
"""

import array
import errno
import os
import threading
import time
import wave

from . import aio
from . import gip
from . import gip_audio

SPK_FRAME = 228          # iso OUT max packet (speaker, Xbox -> us)
# Queued speaker reads. 32 made dwc2 finish nearly every read empty
# (-ENODATA, target frame missed); a short queue is the next try.
SPK_NREQ = 4
SPK_FLUSH = 1920         # batch ~10 ms of PCM per write to aplay
SPK_CAPTURE = 8          # raw speaker frames kept for the summary
SPK_DUMP_SECS = 60       # seconds of received speaker PCM saved to WAV

MIC_PKT_MAX = 64         # iso IN max packet
MIC_NREQ = 4             # queued mic writes; host polls take one per 1 ms
MIC_PCM = 48             # 1 ms of 24 kHz mono S16
MIC_IN_RATE = 16000      # A50 mic capture rate (mono)
MIC_OUT_RATE = 24000     # GIP "in" format 0x09 (24 kHz mono)
MIC_CAP_BYTES = 256      # A50 capture chunk, ~8 ms
MIC_BUF_MAX = int(MIC_OUT_RATE * 0.040) * 2   # cap queued mic at ~40 ms
MIC_OPTIONS = 0x23       # same as the Xbox: INTERNAL | expansion index 3
# Device->host AUDIO_SAMPLES payload = le16 flow_rate + PCM (xone
# bus/protocol.c struct gip_pkt_audio_samples; host->device has no such field).
# The host reads flow_rate as the speaker bytes it should send per 8 ms
# interval, and expects the speaker format's buffer size: 48 kHz stereo S16 for
# 8 ms = 1536. Without it the Xbox took our first 2 PCM bytes as the flow rate
# (random values) -- the likely cause of the console restart on 2026-12-06.
SPK_FLOW_RATE = 48000 * 2 * 2 * 8 // 1000      # 1536
DEFAULT_MIC_FLOW_RATE = SPK_FLOW_RATE


def gip_header(command, options, seq, length):
    """GIP header as xone encodes it: varint length, and if the header comes out
    an odd length, set the continuation bit on the last varint byte and append
    0x00 so it is even. 192 -> c0 81 00 (matches the Xbox); 50 -> 32."""
    v = bytearray(gip.encode_varint(length))
    if (3 + len(v)) % 2:
        v[-1] |= 0x80
        v.append(0)
    return bytes([command, options, seq]) + bytes(v)


def check_mic_packet(pkt, flow_rate):
    """Refuse to send anything the Xbox would not parse as one clean mic message."""
    d = gip.parse_packet(pkt)
    problems = []
    if d is None:
        return ["does not parse as GIP"]
    if d["command"] != gip.CMD_AUDIO_SAMPLES:
        problems.append("command is not 0x60")
    if pkt[1] != MIC_OPTIONS:
        problems.append("options byte is not 0x23")
    if d["header_len"] % 2:
        problems.append("header length is odd")
    if d["header_len"] + d["length"] != len(pkt):
        problems.append("length field does not match packet size")
    if len(pkt) > MIC_PKT_MAX:
        problems.append("packet larger than 64 B endpoint")
    if pkt[2] == 0:
        problems.append("sequence 0")
    body = pkt[d["header_len"]:]
    if len(body) < 2 or int.from_bytes(body[:2], "little") != flow_rate:
        problems.append("flow_rate field missing/wrong")
    elif (len(body) - 2) != MIC_PCM:
        problems.append("PCM is not 1 ms of 24 kHz mono")
    return problems


def _next_seq(s):
    return 1 if s >= 255 else s + 1


def _seq_gap(prev, cur):
    """Packets missed between two GIP sequence numbers (1..255, 0 skipped)."""
    d = ((cur - 1) - (prev - 1)) % 255
    return max(0, d - 1)


class IsoAudio:
    def __init__(self, mount, audio, verbose=False, mic_enabled=False,
                 mic_flow_rate=DEFAULT_MIC_FLOW_RATE, spk_nreq=SPK_NREQ,
                 mic_nreq=MIC_NREQ, dump_dir=None):
        # When set, the received speaker PCM is saved here as a WAV (first
        # SPK_DUMP_SECS) so we can tell "Xbox sent gaps" from "playback gaps".
        self.dump_dir = dump_dir
        self.seq_deltas = {}     # GIP seq step between consecutive frames
        self.seq_log = []        # first frames' seq numbers, in arrival order
        self.level = []          # peak level per 100 ms of received PCM
        self.write_block_max = 0.0
        self.write_block_over_20ms = 0
        self.spk_nreq = spk_nreq
        self.mic_nreq = mic_nreq
        # Per-second tallies: second -> [spk ok, spk err, mic ok, mic err].
        # A healthy stream is ~1000 ok per second each way.
        self.per_sec = {}
        self._t0 = None
        self.mount = mount
        self.audio = audio
        self.verbose = verbose
        self.mic_enabled = mic_enabled
        self.mic_flow_rate = mic_flow_rate
        self.mic_rejected = 0
        self.stop = threading.Event()
        self.fd_spk = None
        self.fd_mic = None
        self.counts = {"spk_frames": 0, "spk_bytes": 0, "spk_framed": 0,
                       "spk_unframed": 0, "spk_leftover": 0, "spk_lost": 0,
                       "spk_errors": 0,
                       "mic_frames": 0, "mic_bytes": 0, "mic_errors": 0,
                       "mic_underruns": 0, "mic_peak": 0}
        self.errnos = {}
        self.spk_capture = []
        self.spk_sizes = {}
        self.mic_sample = []
        self._mic_buf = bytearray()
        self._mic_lock = threading.Lock()
        self._mic_seq = 0

    def open(self):
        # FunctionFS endpoint files, opened as raw fds for AIO.
        self.fd_spk = os.open(self.mount / "ep3", os.O_RDWR)
        self.fd_mic = os.open(self.mount / "ep4", os.O_RDWR)

    def start(self):
        # The host can ENABLE us more than once (seen at full-speed). A second
        # set of threads would split the packets between two players: half the
        # audio each, interleaved in 4 ms blocks. Start exactly once.
        if getattr(self, "_started", False):
            if self.verbose:
                print("  [iso] pump already running; not starting a second one")
            return
        self._started = True
        threading.Thread(target=self._speaker_loop, daemon=True).start()
        if self.mic_enabled:
            threading.Thread(target=self._mic_feeder, daemon=True).start()
            threading.Thread(target=self._mic_loop, daemon=True).start()

    def _tally(self, col):
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
        sec = int(now - self._t0)
        row = self.per_sec.get(sec)
        if row is None:
            row = self.per_sec[sec] = [0, 0, 0, 0]
            prev = self.per_sec.get(sec - 1)
            if self.verbose and prev is not None:
                print(f"  [iso] t={sec - 1:3d}s speaker ok/err {prev[0]}/{prev[1]}"
                      f"  mic ok/err {prev[2]}/{prev[3]}")
        row[col] += 1

    @staticmethod
    def _backoff(res):
        # -ENODATA = dwc2 missed that frame's slot: resubmit at once, no pause.
        # Anything else (e.g. -ESHUTDOWN when alt 0 is selected): ease off.
        return res != -errno.ENODATA

    def _err(self, where, res):
        key = f"{where}:{os.strerror(-res) if res < 0 else res}"
        self.errnos[key] = self.errnos.get(key, 0) + 1

    # ---- speaker: Xbox -> A50 ------------------------------------------------

    def _speaker_loop(self):
        playback = None
        try:
            playback = self.audio.Playback()  # 48 kHz stereo
        except Exception as e:  # noqa: BLE001
            if self.verbose:
                print(f"  [iso] no A50 playback: {e}")
        q = aio.AioQueue(self.fd_spk, aio.IOCB_CMD_PREAD, self.spk_nreq, SPK_FRAME)
        # Submits block inside FunctionFS until the host selects alt 1.
        for i in range(self.spk_nreq):
            q.submit(i)
        prev_seq = None
        pending = bytearray()
        c = self.counts
        wav = None
        wav_left = SPK_DUMP_SECS * 48000 * 4
        if self.dump_dir is not None:
            try:
                self.dump_dir.mkdir(exist_ok=True)
                wav = wave.open(str(self.dump_dir / "speaker.wav"), "wb")
                wav.setnchannels(2)
                wav.setsampwidth(2)
                wav.setframerate(48000)
            except OSError as e:
                print(f"  [iso] no WAV dump: {e}")
                wav = None
        while not self.stop.is_set():
            for i, res, data in q.wait(0.1):
                if res <= 0:
                    c["spk_errors"] += 1
                    self._err("spk", res)
                    self._tally(1)
                    if self._backoff(res):
                        self.stop.wait(0.005)
                else:
                    self._tally(0)
                    self._on_speaker_frame(data, pending)
                    if data[0] == gip.CMD_AUDIO_SAMPLES:
                        seq = data[2]
                        if len(self.seq_log) < 40:
                            self.seq_log.append(seq)
                        if prev_seq is not None:
                            c["spk_lost"] += _seq_gap(prev_seq, seq)
                            step = (seq - prev_seq) % 256
                            self.seq_deltas[step] = self.seq_deltas.get(step, 0) + 1
                        prev_seq = seq
                if self.stop.is_set():
                    break
                try:
                    q.submit(i)
                except OSError as e:
                    self._err("spk-submit", -e.errno)
                    self.stop.wait(0.01)
            if len(pending) >= SPK_FLUSH:
                chunk = bytes(pending)
                pending.clear()
                self._note_level(chunk)
                if wav is not None and wav_left > 0:
                    wav.writeframes(chunk[:wav_left])
                    wav_left -= len(chunk)
                if playback is not None:
                    t = time.monotonic()
                    try:
                        playback.write(chunk)
                    except OSError:
                        pass
                    dt = time.monotonic() - t
                    self.write_block_max = max(self.write_block_max, dt)
                    if dt > 0.020:
                        self.write_block_over_20ms += 1
        q.close()
        if wav is not None:
            wav.close()
        if playback is not None:
            try:
                playback.close()
            except OSError:
                pass

    def _note_level(self, chunk):
        # Peak per ~100 ms (10 flushes of 10 ms), to see gaps in what the Xbox sent.
        s = array.array("h")
        s.frombytes(chunk[: len(chunk) & ~1])
        pk = max(max(s), -min(s)) if s else 0
        self._lvl_acc = max(getattr(self, "_lvl_acc", 0), pk)
        self._lvl_n = getattr(self, "_lvl_n", 0) + 1
        if self._lvl_n >= 10:
            self.level.append(self._lvl_acc)
            self._lvl_acc = 0
            self._lvl_n = 0

    def _on_speaker_frame(self, data, pending):
        c = self.counts
        c["spk_frames"] += 1
        c["spk_bytes"] += len(data)
        self.spk_sizes[len(data)] = self.spk_sizes.get(len(data), 0) + 1
        if len(self.spk_capture) < SPK_CAPTURE:
            self.spk_capture.append(data)
        d = gip.parse_packet(data)
        if d and d["command"] == gip.CMD_AUDIO_SAMPLES:
            c["spk_framed"] += 1
            start = d["header_len"]
            pending.extend(data[start:start + d["length"]])
            if len(data) > start + d["length"]:
                c["spk_leftover"] += 1
        else:
            c["spk_unframed"] += 1

    # ---- mic: A50 -> Xbox ----------------------------------------------------

    def _mic_feeder(self):
        """Capture the A50 mic (16 kHz mono), resample to 24 kHz mono, queue it."""
        capture = None
        try:
            capture = self.audio.Capture()   # 16 kHz mono
        except Exception as e:  # noqa: BLE001
            if self.verbose:
                print(f"  [iso] no A50 mic ({e}); sending silence")
        while not self.stop.is_set():
            pcm = b""
            if capture is not None:
                try:
                    pcm = capture.read(MIC_CAP_BYTES)  # blocks ~8 ms
                except OSError:
                    pcm = b""
            if not pcm:
                self.stop.wait(0.008)
                continue
            s = array.array("h")
            s.frombytes(pcm[: len(pcm) & ~1])
            if s:
                peak = max(max(s), -min(s))
                if peak > self.counts["mic_peak"]:
                    self.counts["mic_peak"] = peak
            out = gip_audio.resample_linear(pcm, MIC_IN_RATE, MIC_OUT_RATE,
                                            channels=1)
            with self._mic_lock:
                self._mic_buf.extend(out)
                if len(self._mic_buf) > MIC_BUF_MAX:
                    del self._mic_buf[:-MIC_BUF_MAX]
        if capture is not None:
            capture.close()

    def _next_mic_packet(self):
        with self._mic_lock:
            if len(self._mic_buf) >= MIC_PCM:
                pcm = bytes(self._mic_buf[:MIC_PCM])
                del self._mic_buf[:MIC_PCM]
            else:
                pcm = bytes(MIC_PCM)
                self.counts["mic_underruns"] += 1
        payload = self.mic_flow_rate.to_bytes(2, "little") + pcm
        self._mic_seq = _next_seq(self._mic_seq)
        pkt = gip_header(gip.CMD_AUDIO_SAMPLES, MIC_OPTIONS, self._mic_seq,
                         len(payload)) + payload
        problems = check_mic_packet(pkt, self.mic_flow_rate)
        if problems:
            raise ValueError(f"bad mic packet {pkt[:8].hex()}: {problems}")
        if len(self.mic_sample) < 3:
            self.mic_sample.append(pkt)
        return pkt

    def _mic_loop(self):
        # Pacing comes from the host: each 1 ms poll completes one queued write,
        # and we refill that slot. No sleeps, no bursts beyond the queue.
        # Self-check before anything reaches the Xbox: a malformed mic packet
        # restarted the console once. Any failure here (or later) stops the mic.
        try:
            for _ in range(300):        # covers a sequence wrap
                self._next_mic_packet()
        except ValueError as e:
            print(f"  [iso] MIC DISABLED, self-check failed: {e}")
            self.mic_rejected += 1
            return
        self._mic_seq = 0
        self.mic_sample = []
        self.counts["mic_underruns"] = 0
        with self._mic_lock:
            self._mic_buf.clear()
        q = aio.AioQueue(self.fd_mic, aio.IOCB_CMD_PWRITE, self.mic_nreq, MIC_PKT_MAX)
        for i in range(self.mic_nreq):
            q.submit(i, self._next_mic_packet())
        c = self.counts
        while not self.stop.is_set() and not self.mic_rejected:
            for i, res, _ in q.wait(0.1):
                if res <= 0:
                    c["mic_errors"] += 1
                    self._err("mic", res)
                    self._tally(3)
                    if self._backoff(res):
                        self.stop.wait(0.005)
                else:
                    self._tally(2)
                    c["mic_frames"] += 1
                    c["mic_bytes"] += res
                if self.stop.is_set():
                    break
                try:
                    q.submit(i, self._next_mic_packet())
                except ValueError as e:
                    print(f"  [iso] MIC STOPPED, bad packet: {e}")
                    self.mic_rejected += 1
                    break
                except OSError as e:
                    self._err("mic-submit", -e.errno)
                    self.stop.wait(0.01)
        q.close()

    # ---- report --------------------------------------------------------------

    def summary(self):
        c = self.counts
        print("\n== Iso audio (interface 1, alt 1, AIO) ==")
        print(f"  queued requests: speaker {self.spk_nreq}, mic {self.mic_nreq}")
        print(f"  speaker frames from Xbox: {c['spk_frames']} ({c['spk_bytes']} B)")
        got = c["spk_frames"]
        if got:
            pct = 100.0 * c["spk_lost"] / (got + c["spk_lost"])
            print(f"  speaker frames lost (seq gaps, approx.): {c['spk_lost']} "
                  f"({pct:.1f}%)")
        print(f"  speaker framing: {c['spk_framed']} GIP 0x60, {c['spk_unframed']} "
              f"not, {c['spk_leftover']} with trailing bytes, "
              f"{c['spk_errors']} errors")
        if self.spk_sizes:
            sizes = ", ".join(f"{n}B x{k}" for n, k in sorted(self.spk_sizes.items()))
            print(f"  speaker frame sizes: {sizes}")
        if self.seq_deltas:
            top = sorted(self.seq_deltas.items(), key=lambda kv: -kv[1])[:6]
            print("  speaker seq steps (step x count): "
                  + ", ".join(f"{k} x{v}" for k, v in top))
            print(f"  first seqs: {' '.join(f'{x:02x}' for x in self.seq_log)}")
        if self.level:
            # One char per 100 ms: ' ' silent, '.' quiet, 'o' medium, '#' loud.
            def ch(p):
                return " " if p < 100 else "." if p < 2000 else "o" if p < 10000 else "#"
            print("  speaker level timeline, 1 char = 100 ms (' '=silent .=quiet o=mid #=loud):")
            row = "".join(ch(p) for p in self.level)
            for k in range(0, min(len(row), 600), 100):
                print(f"    {k // 10:3d}s |{row[k:k + 100]}|")
        if self.write_block_max:
            print(f"  playback write blocked: max {self.write_block_max * 1000:.0f} ms, "
                  f"{self.write_block_over_20ms} writes over 20 ms")
        for k, f in enumerate(self.spk_capture[:3]):
            print(f"  spk[{k}] {f[:16].hex()}...")
        if not self.mic_enabled:
            print("  mic: disabled (--no-mic given)")
        else:
            lo = str(self.mic_flow_rate)
            if self.mic_rejected:
                print("  MIC WAS STOPPED by the packet self-check (see message above)")
            print(f"  mic frames taken by Xbox: {c['mic_frames']} ({c['mic_bytes']} B), "
                  f"{c['mic_errors']} errors, {c['mic_underruns']} silence fills, "
                  f"flow_rate field: {lo}")
            print(f"  A50 mic peak level: {c['mic_peak']} / 32767 "
                  "(talk during the run; < 200 means it heard nothing)")
            for k, p in enumerate(self.mic_sample):
                print(f"  mic[{k}] {p[:12].hex()}... len={len(p)}")
        if self.per_sec:
            secs = sorted(self.per_sec)
            tot = [sum(self.per_sec[t][k] for t in secs) for k in range(4)]
            n = max(1, len(secs))
            print(f"  per-second average over {n}s: speaker ok {tot[0] // n} "
                  f"err {tot[1] // n}, mic ok {tot[2] // n} err {tot[3] // n} "
                  "(healthy = ~1000 ok, 0 err)")
            print("  per second (speaker ok/err | mic ok/err):")
            line = []
            for t in secs[:60]:
                r = self.per_sec[t]
                line.append(f"{t}s {r[0]}/{r[1]}|{r[2]}/{r[3]}")
                if len(line) == 5:
                    print("    " + "   ".join(line))
                    line = []
            if line:
                print("    " + "   ".join(line))
        if self.errnos:
            print("  errors: " + ", ".join(f"{k} x{v}" for k, v in self.errnos.items()))

    def close(self):
        self.stop.set()
        # Leave the fds to process exit: closing them while AIO requests are
        # still queued on another thread can race with io_getevents.
