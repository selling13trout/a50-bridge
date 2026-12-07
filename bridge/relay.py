#!/usr/bin/env python3
"""The bridge: relay the controller to the Xbox and present the A50 as its headset.

The Pi presents the cloned controller to the Xbox (the gadget from
controller_gadget) and, at the same time, holds the real Razer dongle open on a
USB-A port. Every GIP packet is forwarded:

    Xbox  --(gadget OUT)-->  Pi  --(dongle OUT)-->  dongle   (power, auth challenge, rumble)
    Xbox  <--(gadget IN)---  Pi  <--(dongle IN)---  dongle   (announce, auth reply, inputs)

Because it is transparent, the security handshake needs no special code: the
Xbox's AUTHENTICATE challenge reaches the real dongle and the dongle's valid
answer goes back. Your button presses also flow Xbox-ward, so the Wolverine
keeps working as your controller.

On top of that it presents a headset sub-device (expansion index 3) to the
Xbox and pumps its audio over the isochronous endpoints to and from the A50
base station (see headset.py and isoaudio.py).

Run on the Pi as root:
    sudo python3 -m bridge.relay                    # controller + headset, until Ctrl-C
    sudo python3 -m bridge.relay --controller-only  # plain controller relay
    sudo python3 -m bridge.relay --seconds 20       # timed run, then a summary

It waits for the dongle (controller on) before showing anything to the Xbox, and
exits when the dongle goes away, so a service manager can simply restart it.

Without the Xbox you can still prove the whole path: plug the Pi's USB-C into a
PC and run this; the PC's controller driver will drive the dongle through the
Pi, and pressing buttons on the Wolverine moves the controller the PC sees.
(The PC never sends the Xbox AUTHENTICATE challenge, so only that one packet
stays unexercised until a real Xbox is in the loop.)
"""

import argparse
import contextlib
import io
import errno
import os
import select
import signal
import sys
import threading
import time
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

if __package__ is None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from bridge import (controller_gadget as cg, dongle as dongle_mod, ffs, gip, flightlog, xboxwake,
                        headset as headset_mod,
                        headset_template as tpl, audio as audio_mod,
                        isoaudio as isoaudio_mod)
else:
    from . import (controller_gadget as cg, dongle as dongle_mod, ffs, gip, flightlog, xboxwake,
                   headset as headset_mod,
                   headset_template as tpl, audio as audio_mod,
                   isoaudio as isoaudio_mod)


# Xbox -> dongle commands the dongle needs to run the controller (all seen in
# working sessions). Anything else is blocked: above all FIRMWARE (0x0c), so an
# Xbox accessory update can never be half-applied to the dongle through us.
FORWARD_TO_DONGLE = {
    0x01,  # ACKNOWLEDGE
    0x04,  # IDENTIFY (request)
    0x05,  # POWER
    0x06,  # AUTHENTICATE (security challenge)
    0x08,  # AUDIO_CONTROL
    0x09,  # RUMBLE
    0x0a,  # LED
}


class Relay:
    def __init__(self, ep0, verbose=False, headset=False, mic=False,
                 dump_audio=False, allow_all=False, flight=None):
        self.allow_all = allow_all     # forward every command to the dongle
        self.flight = flight           # flightlog.FlightLog, or None
        self.blocked = {}              # command byte -> count (not forwarded)
        self._seen_from_dongle = set()
        self.announced = threading.Event()   # dongle sent ANNOUNCE this session
        self.auth_last = None                # time of the last AUTHENTICATE packet
        self._headset_gate_started = False
        self.suspended = threading.Event()   # host suspended the bus (standby)
        self.woke_console = None             # result of a remote-wakeup attempt
        self.ep0 = ep0
        self.verbose = verbose
        self.dump_audio = dump_audio
        self.dongle_gone = False
        self.want_headset = headset
        self.want_mic = mic
        self.mic_flow_rate = isoaudio_mod.DEFAULT_MIC_FLOW_RATE
        self.spk_nreq = isoaudio_mod.SPK_NREQ
        self.mic_nreq = isoaudio_mod.MIC_NREQ
        self.dongle = None
        self.ep_in = None    # gadget IN  (Pi -> Xbox)
        self.ep_out = None   # gadget OUT (Xbox -> Pi)
        self._in_lock = threading.Lock()  # guards writes to the gadget IN ep
        self.headset = None  # Headset sub-device presenter (when --headset)
        self.iso = None      # Iso audio pump (headset mode)
        self.udc = None      # UDC name, to read the negotiated speed
        self.negotiated_speed = None
        self.enabled = threading.Event()
        self.stop = threading.Event()
        self.counts = {"to_xbox": 0, "to_dongle": 0, "auth_to_dongle": 0,
                       "auth_to_xbox": 0, "input_to_xbox": 0,
                       "dropped_to_dongle": 0}
        # Per-command tally, keyed by (direction, command_name).
        self.cmd_tally = {}
        # Full bytes of IDENTIFY responses (dongle->Xbox), to inspect what the
        # controller advertises (chunked, so we keep each packet in order).
        self.identify_packets = []
        # Full bytes of ANY packet at a non-zero expansion index, both
        # directions: this is a secondary sub-device (e.g. a headset) attaching.
        # Golden shortcut: plug a 3.5mm plug into the Wolverine jack and these
        # capture the real audio sub-device's Hello + descriptor to copy.
        self.subdevice_packets = []
        # Dedicated capture of AUDIO_SAMPLES (0x60) packets in full, both
        # directions, so we can learn the exact audio framing (fragment size,
        # options byte, length prefix, cadence) instead of guessing.
        self.audio_packets = []
        self._sub_cap = 80       # cap generic sub-device capture
        self._audio_cap = 60     # cap audio-sample capture
        # Commands too chatty to log each time.
        self._quiet = {gip.CMD_INPUT, gip.CMD_ANNOUNCE, gip.CMD_ACKNOWLEDGE}

    def open(self):
        self.ep_in = open(cg.FFS_MOUNT / "ep1", "wb", buffering=0)
        self.ep_out = open(cg.FFS_MOUNT / "ep2", "rb", buffering=0)
        self.dongle = dongle_mod.Dongle().open()
        if self.want_headset:
            self.headset = headset_mod.Headset(
                self._write_in, audio=audio_mod, verbose=self.verbose,
                log=self._flight)
        if cg.INCLUDE_AUDIO_INTERFACE:
            self.iso = isoaudio_mod.IsoAudio(cg.FFS_MOUNT, audio_mod,
                                             verbose=self.verbose,
                                             mic_enabled=self.want_mic,
                                             mic_flow_rate=self.mic_flow_rate,
                                             spk_nreq=self.spk_nreq,
                                             mic_nreq=self.mic_nreq,
                                             dump_dir=LOG_DIR if self.dump_audio else None)
            self.iso.open()

    def _write_in(self, data):
        """Thread-safe write to the gadget IN endpoint (Pi -> Xbox).

        Shared by the dongle relay (controller, expansion index 0) and the
        headset presenter (expansion index 3), so their packets never interleave.
        """
        with self._in_lock:
            try:
                self.ep_in.write(data)
                self.counts["to_xbox"] += 1
                return True
            except OSError as e:
                if e.errno not in (errno.ESHUTDOWN, errno.EAGAIN, errno.EINVAL):
                    if self.verbose:
                        print(f"  gadget IN write error: {e}")
                return False

    def _note(self, data, to_xbox):
        decoded = gip.parse_packet(data)
        if not decoded:
            return
        cmd = decoded["command"]
        name = decoded["command_name"]
        arrow = "dongle->Xbox" if to_xbox else "Xbox->dongle"
        key = (arrow, name)
        self.cmd_tally[key] = self.cmd_tally.get(key, 0) + 1
        if cmd == gip.CMD_AUTHENTICATE:
            self.counts["auth_to_xbox" if to_xbox else "auth_to_dongle"] += 1
            self.auth_last = time.monotonic()
        elif cmd == gip.CMD_ANNOUNCE and to_xbox:
            self.announced.set()
        elif cmd == gip.CMD_INPUT and to_xbox:
            self.counts["input_to_xbox"] += 1
        if cmd == gip.CMD_IDENTIFY and to_xbox:
            self.identify_packets.append(data.hex())
        if cmd == gip.CMD_AUDIO_SAMPLES and len(self.audio_packets) < self._audio_cap:
            self.audio_packets.append((arrow, decoded.get("expansion_index", 0),
                                       len(data), data.hex()))
        if decoded.get("expansion_index", 0) != 0:
            if len(self.subdevice_packets) < self._sub_cap:
                self.subdevice_packets.append((arrow, decoded["expansion_index"], data.hex()))
            if self.verbose:
                print(f"  ** SUB-DEVICE ** {arrow} exp={decoded['expansion_index']} "
                      f"{name}: {data.hex()}")
        # Log everything interesting (anything that isn't high-rate noise),
        # and always log audio control, so we can see how the Xbox does audio.
        if self.verbose and (cmd not in self._quiet or cmd == gip.CMD_AUDIO_CONTROL):
            tag = " [AUDIO]" if cmd in (gip.CMD_AUDIO_CONTROL, gip.CMD_AUDIO_SAMPLES) else ""
            print(f"  {arrow} {name}{tag}: {data[:32].hex()}")

    def dongle_to_xbox(self):
        while not self.stop.is_set():
            if not self.enabled.wait(timeout=0.2):
                continue
            try:
                data = self.dongle.read(timeout=100)
            except Exception as e:  # noqa: BLE001 - keep the relay alive, log once
                if getattr(e, "errno", None) == errno.ENODEV:
                    # Controller turned off / dongle unplugged. Exit; the
                    # service restarts us and we wait for it to come back.
                    print("Dongle disconnected (controller off?); stopping.")
                    self._flight("DONGLE", "disconnected (ENODEV)")
                    self.dongle_gone = True
                    self.stop.set()
                    break
                if self.verbose:
                    print(f"  dongle read error: {e}")
                time.sleep(0.05)
                continue
            if not data:
                continue
            if self._is_suspended():
                # The console is asleep and the controller wants it: wake it,
                # like a wired controller's Xbox button. Don't queue packets
                # to a sleeping host.
                self._wake_console()
                continue
            self._note(data, to_xbox=True)
            if data[0] in (gip.CMD_ANNOUNCE, gip.CMD_IDENTIFY) and data[0] not in self._seen_from_dongle:
                self._seen_from_dongle.add(data[0])
                self._flight("DGL->XB", f"first {gip.CMD_NAMES.get(data[0])}: {data[:24].hex()}")
            self._write_in(data)

    def xbox_to_dongle(self):
        while not self.stop.is_set():
            if not self.enabled.wait(timeout=0.2):
                continue
            try:
                data = self.ep_out.read(64)
            except OSError as e:
                if e.errno in (errno.ESHUTDOWN, errno.EAGAIN):
                    time.sleep(0.02)
                    continue
                if self.verbose:
                    print(f"  gadget OUT read error: {e}")
                time.sleep(0.05)
                continue
            if not data:
                continue
            data = bytes(data)
            self._note(data, to_xbox=False)
            # Demux by expansion index: the headset sub-device (index 3) is
            # handled locally; everything else (the controller, index 0) is
            # relayed to the real dongle untouched, so auth/input are unaffected.
            decoded = gip.parse_packet(data)
            if (self.headset is not None and decoded
                    and decoded.get("expansion_index", 0) == tpl.EXPANSION_INDEX):
                try:
                    self.headset.on_packet_from_xbox(data)
                except Exception as e:  # noqa: BLE001
                    if self.verbose:
                        print(f"  headset handler error: {e}")
                continue
            # Protect the real dongle: in headset mode it only hosts the
            # controller (index 0). Anything else from the Xbox -- unparseable
            # bytes or phantom indices 1/2/4-7 seen when the stream desyncs -- is
            # garbage that must never reach it (feeding it junk is the likely
            # reason it once needed re-pairing). Plain relay stays transparent.
            if self.headset is not None and (
                    not decoded or decoded.get("expansion_index", 0) != 0):
                self.counts["dropped_to_dongle"] += 1
                self._flight("DROP", f"not index 0: {data[:16].hex()}")
                continue
            if not self.allow_all and data[0] not in FORWARD_TO_DONGLE:
                self.blocked[data[0]] = self.blocked.get(data[0], 0) + 1
                self._flight("BLOCK", f"cmd 0x{data[0]:02x}: {data[:24].hex()}")
                if self.verbose:
                    print(f"  blocked Xbox->dongle cmd 0x{data[0]:02x}: {data[:16].hex()}")
                continue
            self._flight("TO-DGL", data[:24].hex())
            try:
                self.dongle.write(data)
                self.counts["to_dongle"] += 1
            except Exception as e:  # noqa: BLE001
                if self.verbose:
                    print(f"  dongle write error: {e}")

    # Like the real dongle, announce the headset only once the controller is
    # up: the dongle has announced and the Xbox's security handshake has gone
    # quiet. A headset Hello with no authenticated controller behind it left
    # the Xbox confused for the next session (2026-12-06).
    AUTH_QUIET_S = 1.5
    HEADSET_GATE_TIMEOUT_S = 20

    def _headset_when_ready(self):
        t0 = time.monotonic()
        while not self.stop.is_set():
            quiet = (self.auth_last is not None
                     and time.monotonic() - self.auth_last >= self.AUTH_QUIET_S)
            if self.announced.is_set() and quiet:
                why = "controller authenticated"
                break
            if time.monotonic() - t0 > self.HEADSET_GATE_TIMEOUT_S:
                if not self.announced.is_set() or self.auth_last is None:
                    # No authenticated controller yet (e.g. console asleep):
                    # keep waiting rather than announce into the void.
                    time.sleep(0.5)
                    continue
                why = "timeout waiting for auth to finish"
                break
            time.sleep(0.1)
        else:
            return
        print(f"[event] announcing headset sub-device (exp index "
              f"{tpl.EXPANSION_INDEX}) to the host ({why})")
        self._flight("HEADSET", f"announcing headset ({why})")
        self.headset.run()

    # If the controller was already on when we started (e.g. the service
    # started right after a manual run), the dongle never sends ANNOUNCE, so the
    # Xbox never runs its handshake and nothing works. Turn the controller off
    # through the dongle; when the user turns it back on, the dongle re-appears
    # with a fresh ANNOUNCE and the service starts a clean session.
    ANNOUNCE_WAIT_S = 6

    def _announce_watchdog(self):
        if self.announced.wait(self.ANNOUNCE_WAIT_S) or self.stop.is_set():
            return
        if self._is_suspended():
            return  # console asleep: its silence isn't the controller's fault
        msg = ("controller was already on and didn't announce itself; turning it "
               "off - turn it back on to start a clean session")
        print(f"[event] {msg}")
        self._flight("DONGLE", msg)
        try:
            self.dongle.write(gip.build_packet(gip.CMD_POWER, gip.OPT_INTERNAL, 1,
                                               bytes([gip.POWER_OFF])))
        except Exception as e:  # noqa: BLE001
            self._flight("DONGLE", f"power-off write failed: {e}")

    # --- console standby + wake -------------------------------------------
    # In standby the Xbox keeps our USB device configured but suspends the bus
    # (it even enumerates us if the Pi starts while it sleeps). When the
    # controller comes on, the dongle starts talking; we answer that with a
    # USB remote wakeup (our config advertises it, bmAttributes 0xa0, like the
    # real dongle), retried every few seconds while the console stays asleep.
    WAKE_RETRY_S = 3

    def _udc_state(self):
        try:
            return Path(f"/sys/class/udc/{self.udc}/state").read_text().strip()
        except (OSError, TypeError):
            return "unknown"

    def _is_suspended(self):
        return self.suspended.is_set() or self._udc_state() == "suspended"

    def _wake_console(self):
        now = time.monotonic()
        if now - getattr(self, "_last_wake", -1e9) < self.WAKE_RETRY_S:
            return
        self._last_wake = now
        self._network_wake("controller active while console asleep")
        ok = self._remote_wakeup()
        self.woke_console = ok if self.woke_console is None else (self.woke_console or ok)

    def _network_wake(self, why):
        """SmartGlass power-on over Wi-Fi (bridge/xboxwake.py); runs in the
        background so it never stalls the relay."""
        def go():
            status = xboxwake.wake_from_config()
            self._flight("WAKE", f"network power-on ({why}): {status}")
            if self.verbose:
                print(f"[wake] network power-on: {status}")
        threading.Thread(target=go, daemon=True).start()

    def _remote_wakeup(self):
        srp = Path(f"/sys/class/udc/{self.udc}/srp")
        try:
            srp.write_text("1")
        except OSError as e:
            if not getattr(self, "_usb_wake_failed", False):
                self._usb_wake_failed = True
                msg = (f"USB remote wakeup unavailable: {e} (the Pi 4's dwc2 "
                       "driver has no wakeup support); relying on network wake")
                print(msg)
                self._flight("WAKE", msg)
            return False
        # Note: the kernel's srp file ignores the driver's answer, so a clean
        # write proves nothing. The Pi 4's dwc2 has no wakeup operation.
        if not getattr(self, "_usb_wake_noted", False):
            self._usb_wake_noted = True
            self._flight("WAKE", "USB remote wakeup requested via srp (dwc2 has no "
                         "wakeup op, so this is expected to do nothing)")
        return True

    def _flight(self, kind, text):
        if self.flight is not None:
            self.flight.log(kind, text)

    def run(self, seconds=None):
        threading.Thread(target=self.dongle_to_xbox, daemon=True).start()
        threading.Thread(target=self.xbox_to_dongle, daemon=True).start()
        print("Relay running. Waiting for the host to enable the configuration...")
        if seconds:
            print(f"Will stop after {seconds}s.")
        print("Press Ctrl-C to stop.\n")
        deadline = time.monotonic() + seconds if seconds else None
        while not self.stop.is_set():
            if deadline and time.monotonic() >= deadline:
                break
            r, _, _ = select.select([self.ep0], [], [], 0.2)
            if not r:
                continue
            try:
                buf = self.ep0.read(ffs.EVENT_SIZE * 8)
            except OSError as e:
                if e.errno == errno.EAGAIN:
                    continue
                raise
            for etype, name, setup in ffs.parse_events(buf):
                if etype == ffs.EVENT_ENABLE:
                    print("[event] ENABLE - host configured us; relaying now")
                    try:
                        spd = Path(f"/sys/class/udc/{self.udc}/current_speed"
                                   ).read_text().strip()
                        print(f"[event] negotiated USB speed: {spd}")
                        self.negotiated_speed = spd
                    except (OSError, TypeError):
                        pass
                    self.enabled.set()
                    self._flight("USB", f"ENABLE ({self.negotiated_speed})")
                    if (self.headset is not None and not self.headset.stop.is_set()
                            and not self._headset_gate_started):
                        self._headset_gate_started = True
                        threading.Thread(target=self._headset_when_ready,
                                         daemon=True).start()
                        threading.Thread(target=self._announce_watchdog,
                                         daemon=True).start()
                    if self.iso is not None and not self.iso.stop.is_set():
                        print("[event] starting iso audio pump (speaker<-ep3, "
                              "mic->ep4) bridged to the A50")
                        self.iso.start()
                elif etype == ffs.EVENT_SUSPEND:
                    if not self.suspended.is_set():
                        print("[event] SUSPEND (console asleep or powering down)")
                        self._flight("USB", f"SUSPEND (udc state: {self._udc_state()})")
                    self.suspended.set()
                elif etype == ffs.EVENT_RESUME:
                    if self.suspended.is_set():
                        print("[event] RESUME")
                        self._flight("USB", "RESUME")
                    self.suspended.clear()
                elif etype == ffs.EVENT_DISABLE:
                    print("[event] DISABLE")
                    self._flight("USB", "DISABLE")
                    self.enabled.clear()
                elif etype == ffs.EVENT_SETUP and setup:
                    try:
                        if setup["bmRequestType"] & 0x80:
                            self.ep0.write(b"")
                        else:
                            self.ep0.read(setup["wLength"] or 0)
                    except OSError:
                        pass

    def summary(self):
        c = self.counts
        print("\n== Relay summary ==")
        print(f"  negotiated USB speed        : {self.negotiated_speed or 'unknown'}")
        print(f"  packets Xbox/host <- dongle : {c['to_xbox']}  "
              f"(inputs: {c['input_to_xbox']})")
        print(f"  packets Xbox/host -> dongle : {c['to_dongle']}")
        if self.blocked:
            b = ", ".join(f"0x{k:02x} x{v}" for k, v in sorted(self.blocked.items()))
            print(f"  BLOCKED Xbox->dongle commands: {b}  (see logs/flight.log)")
        else:
            print("  blocked Xbox->dongle commands: none")
        if self.woke_console is not None:
            print("  console wake from standby   : "
                  + ("wake requested (network + USB)" if self.woke_console else
                     "remote wakeup unavailable (see logs/flight.log)"))
        if self.flight is not None:
            uv = self.flight.undervolt_events
            print(f"  Pi under-voltage events      : {uv}"
                  + ("  <- POWER PROBLEM: give the Pi its own supply" if uv else ""))
        if self.headset is not None:
            print(f"  garbage dropped (not sent to dongle): {c['dropped_to_dongle']}"
                  + ("  <- stream was desyncing" if c['dropped_to_dongle'] else ""))
        print(f"  security challenge packets  : {c['auth_to_dongle']} in, "
              f"{c['auth_to_xbox']} answered")
        if c['auth_to_dongle'] == 0:
            print("  (No security challenge seen - expected unless a real Xbox is the host.)")
        if c['input_to_xbox'] > 0:
            print("  Controller input DID flow through the Pi to the host. [OK]")
        if self.cmd_tally:
            print("  GIP commands seen (direction / name / count):")
            for (arrow, name), n in sorted(self.cmd_tally.items(),
                                           key=lambda kv: -kv[1]):
                print(f"    {arrow:14} {name:16} {n}")
            audio = [k for k in self.cmd_tally
                     if k[1] in ("AUDIO_CONTROL", "AUDIO_SAMPLES")]
            if audio:
                print("  -> Audio-related GIP commands WERE seen. The Xbox is "
                      "negotiating audio over the relayed path.")
            else:
                print("  -> No audio GIP commands. The Xbox offers audio based on "
                      "the IDENTIFY response below, not the USB audio interface.")
        if self.subdevice_packets:
            print("\n== SECONDARY SUB-DEVICE traffic (non-zero expansion index) ==")
            if self.headset is None:
                print("  A headset/sub-device attached! Copy these verbatim as the template.")
            else:
                print("  (Xbox <-> our simulated headset; no 3.5mm plug needed.)")
            for i, (arrow, exp, hexpkt) in enumerate(self.subdevice_packets):
                print(f"  [{i}] {arrow} exp={exp} {hexpkt}")
        elif self.headset is None:
            print("\n(No secondary sub-device seen. With a 3.5mm plug in the "
                  "Wolverine jack, a headset sub-device should appear here.)")
        if self.audio_packets:
            print("\n== AUDIO_SAMPLES (0x60) captured - THE REAL AUDIO FRAMING ==")
            print("  (arrow / expansion index / total bytes / full packet hex)")
            for i, (arrow, exp, n, hexpkt) in enumerate(self.audio_packets):
                print(f"  [{i}] {arrow} exp={exp} len={n}: {hexpkt}")
            hosts = [p for p in self.audio_packets if p[0].startswith("Xbox")]
            devs = [p for p in self.audio_packets if p[0].startswith("dongle")]
            print(f"  -> {len(hosts)} host->device (speaker), "
                  f"{len(devs)} device->host (mic) captured.")
        elif self.headset is None:
            print("\n(No 0x60 AUDIO_SAMPLES captured. The real headset must be "
                  "streaming - make sure audio is actually playing and, for mic, "
                  "a headset with a microphone is in the Wolverine's 3.5mm jack.)")
        if self.identify_packets:
            print("\n== primary controller IDENTIFY (dongle -> Xbox) ==")
            for i, hexpkt in enumerate(self.identify_packets):
                print(f"  [{i}] {hexpkt}")
        if self.headset is not None:
            self.headset.summary()
        if self.iso is not None:
            self.iso.summary()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=None,
                    help="run for N seconds then tear down")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="log auth and errors as they happen")
    ap.add_argument("--controller-only", action="store_true",
                    help="plain controller relay: no headset, no audio")
    ap.add_argument("--high-speed", action="store_true",
                    help="let the gadget run at USB high-speed (debug only: the "
                         "Pi's dwc2 then drops ~99%% of iso audio packets)")
    ap.add_argument("--dump-audio", action="store_true",
                    help="save the first 60 s of received game audio to "
                         "logs/speaker.wav (diagnostics)")
    ap.add_argument("--allow-all-to-dongle", action="store_true",
                    help="forward every Xbox command to the dongle (default: only "
                         "the ones a controller needs; firmware etc. are blocked)")
    ap.add_argument("--no-wait", action="store_true",
                    help="fail at once if the dongle is missing instead of "
                         "waiting for the controller to be turned on")
    # Old flags, kept so existing commands still work: these are now defaults.
    for old in ("--headset", "--full-speed"):
        ap.add_argument(old, action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-mic", action="store_true",
                    help="disable the A50 mic (iso IN) stream, for isolating the "
                         "controller/speaker path during testing")
    ap.add_argument("--no-iso", action="store_true",
                    help="present the headset control plane only, without the "
                         "iso audio interface (diagnostics)")
    ap.add_argument("--mic-flow-rate", type=int,
                    default=isoaudio_mod.DEFAULT_MIC_FLOW_RATE, metavar="N",
                    help="le16 flow_rate at the start of each mic packet: speaker "
                         "bytes per 8 ms (default 1536 = 48 kHz stereo, per xone)")
    ap.add_argument("--spk-nreq", type=int, default=isoaudio_mod.SPK_NREQ,
                    metavar="N", help="speaker iso reads kept queued (default "
                    f"{isoaudio_mod.SPK_NREQ})")
    ap.add_argument("--mic-nreq", type=int, default=isoaudio_mod.MIC_NREQ,
                    metavar="N", help="mic iso writes kept queued (default "
                    f"{isoaudio_mod.MIC_NREQ})")
    ap.add_argument("--audio-buffer-ms", type=int, default=None, metavar="MS",
                    help="A50 playback/capture buffer (default "
                         f"{audio_mod.BUFFER_US // 1000} ms); raise if audio crackles")
    ap.add_argument("--down", action="store_true", help="tear down and exit")
    args = ap.parse_args()

    if os.geteuid() != 0:
        print("This needs root: re-run with sudo", file=sys.stderr)
        sys.exit(1)
    if args.down:
        cg.teardown()
        print("Torn down.")
        return

    headset = not args.controller_only
    flight = flightlog.FlightLog(LOG_DIR / "flight.log")
    flight.log("START", "relay " + " ".join(sys.argv[1:]))
    if not args.high_speed:
        # The real dongle is full-speed, and on the Pi 4's dwc2 only full-speed
        # delivers the 1 ms iso audio packets reliably.
        cg.MAX_SPEED = "full-speed"
    if headset and not args.no_iso:
        cg.INCLUDE_AUDIO_INTERFACE = True

    # Show the Xbox nothing until the dongle is there (controller on).
    if not args.no_wait:
        import usb.core
        waited = False
        while usb.core.find(idVendor=dongle_mod.RAZER_VID,
                            idProduct=dongle_mod.RAZER_PID) is None:
            if not waited:
                print("Waiting for the Razer dongle (turn the controller on)...")
                waited = True
            time.sleep(2)
        if waited:
            # The controller just came on, maybe to wake a sleeping console.
            status = xboxwake.wake_from_config()
            print("Controller on: " + status)
            flight.log("WAKE", f"network power-on (controller came on): {status}")

    ep0, udc = cg.setup()
    print(f"Gadget created and bound to {udc} (identity {cg.ID_VENDOR}:{cg.ID_PRODUCT}).")
    relay = Relay(ep0, verbose=args.verbose, headset=headset,
                  mic=(headset and not args.no_mic), dump_audio=args.dump_audio,
                  allow_all=args.allow_all_to_dongle, flight=flight)
    relay.udc = udc
    relay.mic_flow_rate = args.mic_flow_rate
    if args.audio_buffer_ms:
        audio_mod.BUFFER_US = args.audio_buffer_ms * 1000
        audio_mod.PERIOD_US = max(5000, audio_mod.BUFFER_US // 6)
    relay.spk_nreq = args.spk_nreq
    relay.mic_nreq = args.mic_nreq
    if headset:
        print("Headset mode: presenting a headset sub-device "
              f"(expansion index {tpl.EXPANSION_INDEX}) routed to the A50.")
    else:
        print("Controller-only mode: no headset.")
    try:
        relay.open()
    except Exception as e:  # noqa: BLE001
        print(f"Could not open the dongle: {e}", file=sys.stderr)
        ep0.close()
        cg.teardown()
        sys.exit(1)
    print("Dongle opened on the USB-A side.")

    def handle_signal(signum, frame):
        relay.stop.set()
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        relay.run(seconds=args.seconds)
    finally:
        relay.stop.set()
        if relay.headset is not None:
            relay.headset.close()
        if relay.iso is not None:
            relay.iso.close()
        time.sleep(0.3)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            relay.summary()
        print(buf.getvalue(), end="")
        # Also keep it on the Pi so it can be read over SSH.
        try:
            logdir = LOG_DIR
            logdir.mkdir(exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            text = " ".join(sys.argv[1:]) + "\n" + buf.getvalue()
            (logdir / f"summary-{stamp}.txt").write_text(text)
            (logdir / "last-summary.txt").write_text(text)
            # Keep the newest 50 (the service restarts us every time the
            # controller turns off, so these would pile up).
            for old in sorted(logdir.glob("summary-*.txt"))[:-50]:
                old.unlink()
            os.chmod(logdir, 0o755)
        except OSError:
            pass
        for f in (relay.ep_in, relay.ep_out, relay.ep0):
            try:
                f and f.close()
            except OSError:
                pass
        if relay.dongle:
            relay.dongle.close()
        cg.teardown()
        print("Torn down.")
        flight.log("STOP", "clean exit")
        flight.close()


if __name__ == "__main__":
    main()
