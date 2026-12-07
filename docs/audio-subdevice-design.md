# Audio as a GIP secondary sub-device (the correct design)

> **Historical note:** Design notes from before the bridge worked, kept for reference. Details differ from what shipped (the headset turned out to use expansion index 3, and audio rides the isochronous interface). For how the working bridge does it, see [how-it-works.md](how-it-works.md).

Source: official **MS-GIPUSB** spec (v20240916), read in full. This supersedes
the earlier "rewrite the controller IDENTIFY" idea, which boot-looped the
controller (the Xbox rejected a Gamepad that lied about having audio).

## The model

GIP supports **secondary / sub-devices** that attach to a primary device and
enumerate *after* the primary's security handshake (MS-GIPUSB 2.2.1.4). Audio
(a headset) is exactly this: a secondary **audio sub-device**, not a field in
the controller's descriptor.

- Each sub-device is addressed by an **Expansion Index** in the message header
  **Flags** byte, bits **[2:0]** (2.2.10.2). Primary device = index 0. Our
  headset = index 1.
- Each sub-device has its own **Device ID**, generated from the primary Device
  ID + expansion index via `GenerateSecondaryDeviceId` (2.2.1.4).
- Each sub-device runs its own Hello → (Metadata) → Set Device State sequence.

### Consequence for the bridge
- **Controller (expansion index 0): relayed to the Razer dongle, untouched.**
  Auth + inputs keep working regardless of what we do with audio.
- **Headset (expansion index 1): synthesized entirely by the Pi.** We send its
  Hello, answer its metadata/descriptor request, run audio init, and stream
  `0x60` audio packets to/from the A50.
- On the shared data interface we **demux by expansion index**: index 0 → relay
  to/from dongle; index 1 → our headset logic.

## What the headset sub-device must advertise

- **PreferredTypes**: `Windows.Xbox.Input.Headset` (2.2.2.4.5).
- **SupportedInterfaces**: `Microsoft.Xbox.Input.IHeadset`
  `{BC25D1A3-C24E-4992-9DDA-EF4F123EF5DC}` — MUST be listed for any audio device
  (2.2.2.4.6).
- **SupportedAudioFormats**: Inbound (mic) / Outbound (speaker) pairs, each
  `{Channels, Rate}`. For a stereo chat headset the spec's example is:
  - primary: Inbound 1ch/24000, Outbound 2ch/48000
  - fallback: Inbound 1ch/12000, Outbound 2ch/24000
  All audio is 16-bit little-endian; multi-channel interleaved (2.2.2.4.3).
  Supported rates: 8000, 12000, 16000, 20000, 24000, 32000, 40000, 48000.

Metadata can be the newer **JSON metadata** (2.2.2) or the older **binary
descriptor** (command 0x04) that the Razer dongle itself uses (we decoded it;
see gip-audio-protocol.md). Open question: which the Xbox expects for this
controller's expansion devices. **Best way to settle it: capture a real headset
sub-device** — plug any 3.5mm plug into the Wolverine's jack and run the plain
relay; the dongle will enumerate an audio sub-device at expansion index 1 and we
copy its Hello + descriptor verbatim. That removes all guesswork.

## Sequences (MS-GIPUSB)

- **Hello / Arrival (0x02):** device sends Hello every 500 ms while in Arrival
  until the host responds (2.2.1). Carries VID, PID, Device ID, versions.
- **Host response** for an audio device: **Set Device State: Stop** (not Start)
  — audio init uniquely begins from Stop (1.3.1 note 3, 2.2.1).
- **Audio init (2.2.11):** negotiate format, then stream.
- **Audio data (0x60 / "system packet 96"):** 16-bit LE PCM, both directions,
  routed straight to the host audio stack (1.3.5). We bridge it to the A50.

## Build plan (each step needs an Xbox test; controller stays safe throughout)

1. Demux the relay by expansion index (index 0 relayed; index >0 handled locally).
2. Present a headset sub-device at expansion index 1: send its Hello, answer the
   metadata/descriptor request advertising the audio format + IHeadset + Headset
   type. **Test: does a headset appear on the Xbox?** (controller must still work)
3. Implement audio init (Set Device State: Stop → format negotiation).
4. Route `0x60`: Xbox → A50 speakers (resample to 48k stereo); A50 mic → Xbox
   (resample to the negotiated mic rate). DSP already in `bridge/gip_audio.py`.

## Decoded reference: the dongle advertises NO audio
Controller interfaces (decoded): IController, IGamepad, INavigation,
IConsoleFunctionMap, + one unknown — **no IHeadset**, audio_formats count 0.
That is why the plain controller offers no audio, and confirms audio must come
from a separate sub-device we add.
