#!/usr/bin/env python3
"""Synthesized GIP headset sub-device (expansion index 3) control plane.

Presents a headset to the Xbox alongside the relayed controller by replaying the
exact Hello + descriptor the real dongle produced (headset_template.py), then
streaming the format-echo + volume status continuously so the Xbox keeps the
headset online.

This handles the CONTROL interface only (the GIP data endpoints). The actual
audio PCM rides the separate isochronous interface (see bridge/isoaudio.py) --
confirmed from the real dongle's descriptors -- so nothing here touches audio
samples. The controller (expansion index 0) is relayed untouched.
"""

import threading

from . import gip
from . import headset_template as tpl


class Headset:
    def __init__(self, write_fn, audio=None, verbose=False, log=None):
        self.log = log or (lambda kind, text: None)   # flight-log callback
        self.write = write_fn            # thread-safe write to the gadget IN ep
        self.audio = audio               # unused here (audio is iso)
        self.verbose = verbose
        self.stop = threading.Event()
        self.saw_response = threading.Event()  # Xbox acknowledged our Hello
        self.powered = threading.Event()       # host sent POWER on
        self.format_agreed = threading.Event()
        self._status_started = False
        self.counts = {"hello": 0, "descriptor": 0, "status": 0}

    # --- incoming: handle one expansion-index-3 packet from the Xbox ---
    def on_packet_from_xbox(self, data):
        d = gip.parse_packet(data)
        if not d:
            return
        if not self.saw_response.is_set():
            self.log("HEADSET", "Xbox answered our Hello")
        self.saw_response.set()
        cmd = d["command"]
        if cmd != gip.CMD_ACKNOWLEDGE:
            self.log("HS<-XB", data[:24].hex())
        payload = bytes.fromhex(d["payload"])
        if cmd == gip.CMD_IDENTIFY:
            if self.verbose:
                print("  [headset] Xbox requested descriptor -> sending")
            for chunk in tpl.DESCRIPTOR_CHUNKS:
                self.write(chunk)
            self.counts["descriptor"] += 1
        elif cmd == gip.CMD_POWER:
            if payload and payload[0] == 0x00:
                self.powered.set()
            if self.verbose:
                print(f"  [headset] POWER {payload.hex()}")
        elif cmd == gip.CMD_AUDIO_CONTROL:
            if payload[:1] == bytes([tpl.AUD_SUB_FORMAT]):
                # Xbox proposed the audio format. Begin the continuous status
                # stream (format echo + volume), exactly as the dongle does --
                # this is what brings and keeps the headset "online".
                self.format_agreed.set()
                if self.verbose:
                    print(f"  [headset] FORMAT {payload.hex()} -> "
                          "starting status stream (format+volume)")
                self._start_status_stream()
            elif self.verbose:
                print(f"  [headset] AUDIO_CONTROL {payload.hex()}")

    def _start_status_stream(self):
        if self._status_started:
            return
        self._status_started = True
        self.log("HEADSET", "format agreed; status stream started (headset online)")
        threading.Thread(target=self._status_stream, daemon=True).start()

    def _status_stream(self):
        # Re-assert the format echo + volume continuously (fixed seqs, verbatim),
        # like the real dongle. This steady presence keeps the headset online.
        while not self.stop.is_set():
            self.write(tpl.FORMAT_ECHO)
            self.write(tpl.VOLUME_REPORT)
            self.counts["status"] += 2
            self.stop.wait(tpl.STATUS_INTERVAL)

    # --- outgoing: Hello loop until the Xbox responds ---
    def run(self):
        # Announce the headset until the Xbox acknowledges (requests descriptor).
        while not self.stop.is_set() and not self.saw_response.is_set():
            self.write(tpl.HELLO)
            self.counts["hello"] += 1
            if self.counts["hello"] in (1, 10, 50) or self.counts["hello"] % 200 == 0:
                self.log("HEADSET", f"Hello #{self.counts['hello']} sent, no answer yet")
            if self.verbose and self.counts["hello"] % 4 == 1:
                print("  [headset] sent Hello (announcing headset to Xbox)")
            self.stop.wait(0.5)

    def summary(self):
        c = self.counts
        print("\n== Headset sub-device (expansion index 3) control plane ==")
        print(f"  Hello sent: {c['hello']}  descriptor sent: {c['descriptor']}  "
              f"status packets streamed: {c['status']}")
        print(f"  Xbox acknowledged our Hello: {self.saw_response.is_set()}")
        print(f"  POWER on received: {self.powered.is_set()}  "
              f"format agreed: {self.format_agreed.is_set()}")
        if self.format_agreed.is_set():
            print("  Headset control plane fully online. [OK]")

    def close(self):
        self.stop.set()
