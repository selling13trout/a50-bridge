"""FunctionFS helpers: build the descriptor/string blobs and read events.

FunctionFS lets a normal user-space program act as a USB function: you write a
descriptor blob and a strings blob to ep0, the kernel exposes the endpoints as
files (ep1, ep2, ...), and ep0 then delivers events (bind, enable, setup, ...).

Layouts follow include/uapi/linux/usb/functionfs.h. Everything is
little-endian and packed.
"""

import struct

# Blob magics
DESCRIPTORS_MAGIC_V2 = 3
STRINGS_MAGIC = 2

# Flags for the v2 descriptor header, in the order their counts then appear.
HAS_FS_DESC = 1
HAS_HS_DESC = 2
HAS_SS_DESC = 4
HAS_MS_OS_DESC = 8

# USB descriptor types
DT_INTERFACE = 0x04
DT_ENDPOINT = 0x05

# Endpoint transfer types (bmAttributes low 2 bits)
XFER_CONTROL = 0
XFER_ISO = 1
XFER_BULK = 2
XFER_INTERRUPT = 3

# ep0 event types (struct usb_functionfs_event.type)
EVENT_BIND = 0
EVENT_UNBIND = 1
EVENT_ENABLE = 2
EVENT_DISABLE = 3
EVENT_SETUP = 4
EVENT_SUSPEND = 5
EVENT_RESUME = 6
EVENT_NAMES = {
    EVENT_BIND: "BIND", EVENT_UNBIND: "UNBIND", EVENT_ENABLE: "ENABLE",
    EVENT_DISABLE: "DISABLE", EVENT_SETUP: "SETUP", EVENT_SUSPEND: "SUSPEND",
    EVENT_RESUME: "RESUME",
}

# struct usb_functionfs_event: usb_ctrlrequest (8) + type (1) + pad (3) = 12
EVENT_SIZE = 12
# struct usb_ctrlrequest: bmRequestType, bRequest, wValue, wIndex, wLength
CTRLREQUEST = struct.Struct("<BBHHH")


def interface(number, num_endpoints, cls, subclass, protocol, alt=0, istr=0):
    return struct.pack("<BBBBBBBBB", 9, DT_INTERFACE, number, alt,
                       num_endpoints, cls, subclass, protocol, istr)


def endpoint(address, attributes, max_packet, interval):
    return struct.pack("<BBBBHB", 7, DT_ENDPOINT, address, attributes,
                       max_packet, interval)


def _descriptor_set(descriptors):
    """A per-speed set: count + concatenated descriptor bytes."""
    return b"".join(descriptors)


def build_descriptors(fs=None, hs=None):
    """Build a v2 descriptor blob from full-speed and/or high-speed sets.

    Each set is a list of raw descriptor bytes (interface + endpoints).
    Returns the blob to write to ep0 first.
    """
    flags = 0
    body = b""
    counts = b""
    for present, flag, descs in ((fs, HAS_FS_DESC, fs), (hs, HAS_HS_DESC, hs)):
        if present is None:
            continue
        flags |= flag
        counts += struct.pack("<L", len(descs))
        body += _descriptor_set(descs)
    header_wo_len = struct.pack("<L", DESCRIPTORS_MAGIC_V2)
    rest = struct.pack("<L", flags) + counts + body
    total = 4 + 4 + len(rest)  # magic + length + rest
    return header_wo_len + struct.pack("<L", total) + rest


def build_strings(strings=(), lang=0x0409):
    """Build a strings blob. strings is a list of str for one language."""
    if not strings:
        body = struct.pack("<LLLL", STRINGS_MAGIC, 0, 0, 0)
        return body[:4] + struct.pack("<L", 16) + body[8:]
    encoded = b"".join(s.encode("utf-8") + b"\0" for s in strings)
    lang_block = struct.pack("<H", lang) + encoded
    rest = struct.pack("<LL", len(strings), 1) + lang_block
    total = 8 + len(rest)
    return struct.pack("<LL", STRINGS_MAGIC, total) + rest


def parse_events(buf):
    """Split an ep0 read into (type, type_name, setup_or_None) tuples."""
    events = []
    for off in range(0, len(buf) - EVENT_SIZE + 1, EVENT_SIZE):
        chunk = buf[off:off + EVENT_SIZE]
        etype = chunk[8]
        setup = None
        if etype == EVENT_SETUP:
            bm, br, wv, wi, wl = CTRLREQUEST.unpack(chunk[:8])
            setup = {"bmRequestType": bm, "bRequest": br,
                     "wValue": wv, "wIndex": wi, "wLength": wl}
        events.append((etype, EVENT_NAMES.get(etype, f"0x{etype:02x}"), setup))
    return events
