"""Captured headset sub-device template (from the real Razer dongle, 2026-12-06).

With a 3.5mm plug in the Wolverine's jack, the dongle enumerated an audio
sub-device at expansion index 3. These are its exact GIP bytes, which the Xbox
already accepts. We replay them to present our own headset (routed to the A50).

These control messages ride the GIP data interface; the audio itself rides
the isochronous interface (see isoaudio.py).
"""

# Expansion index the dongle used for its audio sub-device.
EXPANSION_INDEX = 3

# Hello / Announce (0x02): VID 1532, PID 0a40, 24-byte-ish announce payload.
HELLO = bytes.fromhex("0223011c490fe18b50e100003215400a01000100400107000100010001000100")

# Descriptor (0x04) response, as the 3 chunks the dongle sent (verbatim).
DESCRIPTOR_CHUNKS = [
    bytes.fromhex("04f301ba006c10000100000000000000000000006c005b0016001b00200027002d004a0000000000000000000101000100020910090906010203040860050104"),
    bytes.fromhex("04b301b2003a050860011a0057696e646f77732e58626f782e496e7075742e4865616473657401a3d125bc4ec292499ddaef4f123ef5dc00"),
    bytes.fromhex("04a301006c00"),
]

# Reassembled descriptor payload (108 bytes), for reference / rebuilding.
DESCRIPTOR_PAYLOAD = bytes.fromhex(
    "10000100000000000000000000006c005b0016001b00200027002d004a000000"
    "0000000000000101000100020910090906010203040860050104050860011a00"
    "57696e646f77732e58626f782e496e7075742e4865616473657401a3d125bc4e"
    "c292499ddaef4f123ef5dc00"
)

# Audio format codes (GIP): in=mic, out=speaker.
FMT_24KHZ_MONO = 0x09
FMT_48KHZ_STEREO = 0x10
# Negotiated format the dongle used: mic 24kHz mono, speaker 48kHz stereo.
AUDIO_FORMAT_IN = FMT_24KHZ_MONO     # device -> host (mic)
AUDIO_FORMAT_OUT = FMT_48KHZ_STEREO  # host -> device (speaker)

# Rates/channels for each format code.
FORMAT_RATE = {0x05: (16000, 1), 0x09: (24000, 1), 0x10: (48000, 2), 0x0c: (12000, 1)}

# AUDIO_CONTROL (0x08) subcommands seen.
AUD_SUB_FORMAT = 0x02
AUD_SUB_VOLUME = 0x03
# Format-agree payload the dongle echoed: [subcmd=02, in=09, out=10].
AUDIO_FORMAT_PAYLOAD = bytes([AUD_SUB_FORMAT, AUDIO_FORMAT_IN, AUDIO_FORMAT_OUT])

# Device->host status packets the dongle emits CONTINUOUSLY once the format is
# negotiated. Captured verbatim; the sequence numbers are FIXED (01/02), i.e.
# the dongle re-asserts the same two packets, it does not send new ones. This
# steady "I'm online, format X, volume Y" stream is what makes the Xbox accept
# the headset (the ~2000 identical lines in the capture). Replay them verbatim.
FORMAT_ECHO = bytes.fromhex("08230103020910")              # AUDIO_CONTROL FORMAT, seq 01
VOLUME_REPORT = bytes.fromhex("082302080384d0b2d0b20000")  # AUDIO_CONTROL VOLUME, seq 02
# Cadence of the status stream (~125 Hz matches ~2000 packets over the capture).
STATUS_INTERVAL = 0.008
