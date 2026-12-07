"""Helpers for GIP, the protocol Xbox One / Series controllers speak over USB.

Microsoft doesn't publish GIP. The constants and layouts here follow the
community reverse-engineering in the Linux `xpad` and `xone` drivers, so treat
them as best-effort and check them against real captures.

Packet layout:
    byte 0   command
    byte 1   options: low 4 bits = client id, plus the OPT_* flags below
    byte 2   sequence number
    byte 3+  payload length (variable-length integer, 7 bits per byte)
    [chunk offset varint, only when OPT_CHUNK is set]
    payload
"""

import struct

CMD_ACKNOWLEDGE = 0x01
CMD_ANNOUNCE = 0x02
CMD_STATUS = 0x03
CMD_IDENTIFY = 0x04
CMD_POWER = 0x05
CMD_AUTHENTICATE = 0x06
CMD_GUIDE_BUTTON = 0x07
CMD_AUDIO_CONTROL = 0x08
CMD_RUMBLE = 0x09
CMD_LED = 0x0A
CMD_HID_REPORT = 0x0B
CMD_FIRMWARE = 0x0C
CMD_SERIAL_NUMBER = 0x1E
CMD_INPUT = 0x20
CMD_AUDIO_SAMPLES = 0x60

CMD_NAMES = {
    CMD_ACKNOWLEDGE: "ACKNOWLEDGE",
    CMD_ANNOUNCE: "ANNOUNCE",
    CMD_STATUS: "STATUS",
    CMD_IDENTIFY: "IDENTIFY",
    CMD_POWER: "POWER",
    CMD_AUTHENTICATE: "AUTHENTICATE",
    CMD_GUIDE_BUTTON: "GUIDE_BUTTON",
    CMD_AUDIO_CONTROL: "AUDIO_CONTROL",
    CMD_RUMBLE: "RUMBLE",
    CMD_LED: "LED",
    CMD_HID_REPORT: "HID_REPORT",
    CMD_FIRMWARE: "FIRMWARE",
    CMD_SERIAL_NUMBER: "SERIAL_NUMBER",
    CMD_INPUT: "INPUT",
    CMD_AUDIO_SAMPLES: "AUDIO_SAMPLES",
}

OPT_ACKNOWLEDGE = 0x10  # sender wants an ACKNOWLEDGE back
OPT_INTERNAL = 0x20     # system/protocol message rather than device data
OPT_CHUNK_START = 0x40  # first piece of a chunked transfer
OPT_CHUNK = 0x80        # part of a chunked transfer (carries an offset)

POWER_ON = 0x00
POWER_OFF = 0x04         # xone GIP_PWR_OFF: turns the controller off

# USB interface triple that marks a GIP interface (vendor class 0xFF,
# subclass 0x47, protocol 0xD0), as matched by the xpad driver.
USB_CLASS = 0xFF
USB_SUBCLASS = 0x47
USB_PROTOCOL = 0xD0


def encode_varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(buf, pos):
    """Return (value, next_pos). Raises ValueError if the buffer runs out."""
    value = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift > 28:
            raise ValueError("varint too long")


def build_packet(command, options, sequence, payload=b""):
    return bytes([command, options, sequence & 0xFF]) + encode_varint(len(payload)) + bytes(payload)


def power_on_packet(sequence):
    """The packet xpad sends to wake a controller and start input reports."""
    return build_packet(CMD_POWER, OPT_INTERNAL, sequence, bytes([POWER_ON]))


def parse_packet(pkt):
    """Decode a GIP header. Returns a dict, or None if it doesn't look like GIP."""
    if len(pkt) < 4:
        return None
    command, options, sequence = pkt[0], pkt[1], pkt[2]
    try:
        length, pos = decode_varint(pkt, 3)
        chunk_offset = None
        if options & OPT_CHUNK:
            chunk_offset, pos = decode_varint(pkt, pos)
    except ValueError:
        return None
    flags = [name for bit, name in (
        (OPT_ACKNOWLEDGE, "ack-requested"),
        (OPT_INTERNAL, "internal"),
        (OPT_CHUNK_START, "chunk-start"),
        (OPT_CHUNK, "chunk"),
    ) if options & bit]
    info = {
        "command": command,
        "command_name": CMD_NAMES.get(command, f"0x{command:02x}"),
        "client": options & 0x0F,
        # MS-GIPUSB: header Flags bits [2:0] are the expansion index. Index 0 is
        # the primary device; a headset/sub-device uses a non-zero index.
        "expansion_index": options & 0x07,
        "flags": flags,
        "sequence": sequence,
        "length": length,
        # Header size as actually sent (the Xbox pads the length varint, e.g.
        # 192 as c0 81 00), so the payload starts here, not at 3+minimal varint.
        "header_len": pos,
        "payload": pkt[pos:pos + length].hex(),
    }
    if chunk_offset is not None:
        info["chunk_offset"] = chunk_offset
    if command == CMD_ANNOUNCE and options & OPT_INTERNAL:
        announce = parse_announce(pkt[pos:pos + length])
        if announce:
            info["announce"] = announce
    return info


def parse_announce(payload):
    """The ANNOUNCE packet a device sends when it connects (28 bytes)."""
    if len(payload) < 28:
        return None
    vid, pid = struct.unpack_from("<HH", payload, 8)
    fw = struct.unpack_from("<4H", payload, 12)
    hw = struct.unpack_from("<4H", payload, 20)
    return {
        "address": ":".join(f"{b:02x}" for b in payload[0:6]),
        "vid": f"{vid:04x}",
        "pid": f"{pid:04x}",
        "firmware_version": ".".join(map(str, fw)),
        "hardware_version": ".".join(map(str, hw)),
    }
