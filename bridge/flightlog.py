"""Crash-proof event log ("flight recorder") for the bridge.

The run summary is only written when the relay exits cleanly, so a power cut
loses it (we found empty summary files after the Pi browned out). This log is
appended as things happen and synced to disk every 0.2 s from its own thread,
so after a crash or power loss it shows what happened up to the last moment:
every packet sent to the real dongle, anything blocked, USB enable/disable,
dongle disconnects, and the Pi's under-voltage alarm.

Lines look like:  2026-12-06 15:10:14.123  +12.345s  POWER   undervoltage ON
"""

import os
import queue
import threading
import time

MAX_BYTES = 2 * 1024 * 1024   # rotate to flight.log.1 beyond this
# Pi firmware under-voltage alarm (1 = supply below ~4.63 V right now).
UNDERVOLT = "/sys/class/hwmon/hwmon{}/in0_lcrit_alarm"


def _find_undervolt_file():
    for i in range(8):
        name = f"/sys/class/hwmon/hwmon{i}/name"
        try:
            with open(name) as f:
                if f.read().strip() == "rpi_volt":
                    return UNDERVOLT.format(i)
        except OSError:
            continue
    return None


class FlightLog:
    def __init__(self, path):
        self.path = path
        self.t0 = time.monotonic()
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.undervolt_events = 0
        self.undervolt_now = False
        try:
            path.parent.mkdir(exist_ok=True)
            if path.exists() and path.stat().st_size > MAX_BYTES:
                path.replace(path.with_suffix(".log.1"))
            self.f = open(path, "a", buffering=1)
        except OSError as e:
            print(f"(flight log disabled: {e})")
            self.f = None
        threading.Thread(target=self._writer, daemon=True).start()
        self._uv_file = _find_undervolt_file()
        if self._uv_file:
            threading.Thread(target=self._power_watch, daemon=True).start()

    def log(self, kind, text):
        now = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        ms = int((now % 1) * 1000)
        rel = time.monotonic() - self.t0
        self.q.put(f"{stamp}.{ms:03d}  +{rel:9.3f}s  {kind:<7} {text}\n")

    def _writer(self):
        while not (self.stop.is_set() and self.q.empty()):
            lines = []
            try:
                lines.append(self.q.get(timeout=0.2))
                while True:
                    lines.append(self.q.get_nowait())
            except queue.Empty:
                pass
            if lines and self.f:
                try:
                    self.f.write("".join(lines))
                    self.f.flush()
                    os.fsync(self.f.fileno())
                except OSError:
                    pass

    def _power_watch(self):
        while not self.stop.is_set():
            try:
                with open(self._uv_file) as f:
                    low = f.read().strip() == "1"
            except OSError:
                return
            if low != self.undervolt_now:
                self.undervolt_now = low
                if low:
                    self.undervolt_events += 1
                self.log("POWER", "undervoltage ON" if low else "undervoltage off")
            self.stop.wait(0.25)

    def close(self):
        self.stop.set()
        time.sleep(0.3)
        if self.f:
            try:
                self.f.close()
            except OSError:
                pass
