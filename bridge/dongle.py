"""Host-side access to the real Razer dongle's GIP interface.

The bridge opens the dongle as a normal USB device on one of the Pi's USB-A
ports, claims its GIP data interface, and reads/writes the interrupt endpoints.
This is the side that provides genuine answers to the Xbox security challenge:
the relay forwards the challenge here and sends the dongle's reply back.

Based on the same interface-matching the probe used.
"""

import errno

from . import gip

RAZER_VID = 0x1532
RAZER_PID = 0x0a3f


class Dongle:
    def __init__(self, vid=RAZER_VID, pid=RAZER_PID):
        import usb.core
        import usb.util
        self._core = usb.core
        self._util = usb.util
        self.vid = vid
        self.pid = pid
        self.dev = None
        self.intf = None
        self.ep_in = None
        self.ep_out = None
        self._detached = None

    def open(self, reset=True):
        dev = self._core.find(idVendor=self.vid, idProduct=self.pid)
        if dev is None:
            raise RuntimeError(f"dongle {self.vid:04x}:{self.pid:04x} not found "
                               "(plug it into a USB-A port, controller on)")
        if reset:
            # Force the dongle to re-enumerate so it sends a fresh GIP ANNOUNCE.
            # Without this, a dongle left in the "already on" state never
            # re-announces, and the Xbox never starts the security handshake.
            try:
                dev.reset()
            except self._core.USBError:
                pass
            # After a reset the handle is stale and the bus address may change;
            # wait for it to re-appear and re-find it.
            import time as _time
            dev = None
            for _ in range(50):  # up to ~5s
                _time.sleep(0.1)
                dev = self._core.find(idVendor=self.vid, idProduct=self.pid)
                if dev is not None:
                    break
            if dev is None:
                raise RuntimeError("dongle did not come back after USB reset")
        self.dev = dev
        cfg = dev.get_active_configuration()
        intf = next((i for i in cfg
                     if (i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol)
                     == (gip.USB_CLASS, gip.USB_SUBCLASS, gip.USB_PROTOCOL)
                     and i.bAlternateSetting == 0), None)
        if intf is None:
            raise RuntimeError("dongle has no GIP data interface")
        self.intf = intf
        num = intf.bInterfaceNumber
        if dev.is_kernel_driver_active(num):
            dev.detach_kernel_driver(num)
            self._detached = num
        self._util.claim_interface(dev, num)

        self.ep_in = self._util.find_descriptor(intf, custom_match=lambda e:
            self._util.endpoint_direction(e.bEndpointAddress) == self._util.ENDPOINT_IN
            and self._util.endpoint_type(e.bmAttributes) == self._util.ENDPOINT_TYPE_INTR)
        self.ep_out = self._util.find_descriptor(intf, custom_match=lambda e:
            self._util.endpoint_direction(e.bEndpointAddress) == self._util.ENDPOINT_OUT
            and self._util.endpoint_type(e.bmAttributes) == self._util.ENDPOINT_TYPE_INTR)
        if self.ep_in is None or self.ep_out is None:
            raise RuntimeError("dongle GIP interface lacks interrupt IN/OUT endpoints")
        return self

    def read(self, timeout=100):
        """Return a packet from the dongle, or b'' on timeout."""
        try:
            return bytes(self.ep_in.read(self.ep_in.wMaxPacketSize, timeout=timeout))
        except self._core.USBError as e:
            if e.errno == errno.ETIMEDOUT or "timed out" in str(e).lower():
                return b""
            raise

    def write(self, data, timeout=500):
        self.ep_out.write(data, timeout=timeout)

    def power_on(self, seq=1):
        self.write(gip.power_on_packet(seq))

    def close(self):
        if self.dev is None:
            return
        num = self.intf.bInterfaceNumber if self.intf else None
        try:
            if num is not None:
                self._util.release_interface(self.dev, num)
        except self._core.USBError:
            pass
        if self._detached is not None:
            try:
                self.dev.attach_kernel_driver(self._detached)
            except self._core.USBError:
                pass
        self._util.dispose_resources(self.dev)
        self.dev = None
