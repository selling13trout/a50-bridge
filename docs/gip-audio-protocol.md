# GIP headset audio protocol (device side notes)

> **Historical note:** Early research notes from the xone driver, kept for reference. Some guesses here turned out wrong (for example, which interface carries the audio). For how the working bridge does it, see [how-it-works.md](how-it-works.md).

Extracted from the Linux `xone` driver (medusalix/xone: `bus/protocol.c`,
`bus/protocol.h`, `driver/headset.c`), which implements the **host** side. We
are the **device** (a controller with a headset), so we respond to what the host
(the Xbox) does. Treat as best-effort reverse engineering, not spec.

## Commands (GIP header byte 0)
`ACKNOWLEDGE 0x01, ANNOUNCE 0x02, STATUS 0x03, IDENTIFY 0x04, POWER 0x05,
AUTHENTICATE 0x06, AUDIO_CONTROL 0x08, HID_REPORT 0x0b, INPUT 0x20,
AUDIO_SAMPLES 0x60`

Options byte: `ACK 0x10, INTERNAL 0x20, CHUNK_START 0x40, CHUNK 0x80`. Host
headset packets set `options = client_id | 0x20` (INTERNAL), low nibble = client id.

## AUDIO_CONTROL (0x08) subcommands
`VOLUME_CHAT 0x00, FORMAT_CHAT 0x01, FORMAT 0x02, VOLUME 0x03`
- FORMAT payload: `[0x02, in, out]` (3 bytes). in = mic (device->host), out = speaker (host->device).
- VOLUME payload: `[0x03, mute, out, chat, in, 0,0,0]` (8 bytes). Host sends in=100,chat=50,out=100 → `[03 04 64 32 64 00 00 00]`.

## Audio formats
`16KHZ_MONO 0x05, 24KHZ_MONO 0x09, 48KHZ_STEREO 0x10`. Chat format `24KHZ 0x04`.
buffer per 8 ms = rate * channels * 2 * 8 / 1000:
- 0x05 → 256 B, 0x09 → 384 B, 0x10 → 1536 B.
`GIP_AUDIO_INTERVAL = 8` ms.

## AUDIO_SAMPLES (0x60) framing
- Host→device: `audio_packet_count` GIP packets per 8ms submit buffer. Each:
  GIP header (cmd 0x60, options, sequence, varint length) + `fragment_size` PCM bytes.
  `fragment_size = buffer_size / audio_packet_count`. sequence increments, skips 0.
- Device→host: payload starts with `__le16 length_out`, then raw PCM samples.
- Header length: 4 bytes if fragment <128, else 6 bytes.

## Handshake order (device's responsibilities in CAPS)
1. DEVICE → host: ANNOUNCE (0x02, 28 bytes).
2. host → DEVICE: IDENTIFY request (0x04, empty).
3. DEVICE → host: IDENTIFY response — **MUST include a non-empty audio_formats
   element** advertising [in, out] format bytes, or the host never enables audio.
4. host → DEVICE: ~1s later, AUDIO_CONTROL FORMAT `[0x02, in, out]`.
5. DEVICE → host: echo the same FORMAT `[0x02, in, out]` (exact length 3).
6. host → DEVICE: POWER `[0x00]`.
7. DEVICE → host: initial VOLUME to start I/O.
8. host → DEVICE: AUDIO_CONTROL VOLUME (non-chat).
9. Both: AUDIO_SAMPLES (0x60) every 8 ms, both directions.

Auth (AUTHENTICATE 0x06) is separate and only for client id 0 / standalone;
for us it rides the data interface and is answered by the real Razer dongle.

## Our architecture consequence
- The IDENTIFY response travels over the **data (interrupt) interface**, which we
  relay to the dongle. So whether the Xbox offers audio depends on whether the
  dongle's relayed IDENTIFY advertises audio formats. If it does not, we must
  inject an audio_formats element into the relayed IDENTIFY response.
- We must also expose the USB audio interface (iso endpoints) on the gadget
  (confirmed possible via FunctionFS by tools/isotest.py).
- AUDIO_CONTROL and AUDIO_SAMPLES must be handled by us and routed to the A50,
  not forwarded to the dongle (the dongle's audio goes to the Wolverine jack).

## Captured IDENTIFY from the Razer Wolverine dongle (2026-12-06)

Reassembled from 6 chunks, total 260 bytes. Chunking confirmed: CHUNK_START
carries the total length (260) in its offset field; later chunks carry running
offsets (58, 116, 174, 232, 260); last chunk is zero-length at offset 260.

Offset table (relative to the reassembled payload start):
```
client_commands    151
firmware_versions   22
audio_formats       27   <- count byte here is 0x00  (ROOT CAUSE: no audio)
capabilities_out    28
capabilities_in     35
classes             41   <- "Windows.Xbox.Input.Gamepad" only, no Headset class
interfaces          70
hid_descriptor       0   (absent)
```
unknown[16] = `10000100000000000000000000000401`

So the dongle advertises **zero** audio formats and only the Gamepad class. To
make the Xbox offer headset audio we must rewrite this IDENTIFY to (a) set
audio_formats to a non-empty list (e.g. in=0x09 24kHz mono mic, out=0x10 48kHz
stereo speaker), and probably (b) add the `Windows.Xbox.Input.Headset` class,
fixing up every offset after the insertion and re-chunking. Auth is a separate
command (0x06) and must keep being relayed untouched.

## Open unknowns (need Xbox captures)
- `audio_packet_count` (packets per 8ms) — set by the USB transport, not in the
  files read. Determines fragment/packet size.
- Iso endpoint sizes / bInterval / count / alt settings (USB transport code).
- Whether the Xbox's device-side expectations match the host-side logic above.
