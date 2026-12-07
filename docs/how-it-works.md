# How the bridge works

This is what the working bridge does, and why. It was worked out step by step on
a real Xbox, a Raspberry Pi 4, a Razer Wolverine V3 Pro and an Astro A50 Gen 4.

## The pieces

```
Wolverine ~2.4 GHz~ Razer dongle ⇄ USB-A ┐
                                         Pi 4 ⇄ USB-C (gadget mode) ⇄ Xbox
            A50 base station (PC) ⇄ USB-A ┘
```

The Xbox talks to controllers with Microsoft's **GIP** (Game Input Protocol).
Every GIP message starts with a header:

| Byte | Meaning |
|---|---|
| 0 | command (e.g. `0x20` input, `0x06` authenticate, `0x08` audio control, `0x60` audio samples) |
| 1 | options: `0x20` internal, `0x10` ack wanted, `0x40`/`0x80` chunking; bits 2–0 = **expansion index** (which sub-device) |
| 2 | sequence number (1–255, never 0) |
| 3… | payload length as a varint, padded so the header length is even |

## 1. The controller: a transparent relay

The Pi clones the dongle's USB identity (`1532:0a3f`) with FunctionFS
(`bridge/controller_gadget.py`) and forwards every GIP packet between the Xbox
and the real dongle (`bridge/relay.py`). The Xbox's security challenge
(`AUTHENTICATE`) reaches the genuine dongle, and its genuine answer goes back,
so no security code is needed.

## 2. The headset: a second sub-device

GIP headsets are **secondary sub-devices** of the controller, addressed by the
expansion index in the header. The controller is index 0, and the headset is
index 3 (what the Razer dongle itself uses when something is in its 3.5 mm jack).

`bridge/headset.py` replays the dongle's own headset `Hello` and descriptor
(`bridge/headset_template.py`), answers the Xbox's audio format request (mic
24 kHz mono, speaker 48 kHz stereo), then keeps sending format and volume status
so the Xbox keeps the headset online. Packets for index 3 are handled on the Pi.
Only index 0 packets are forwarded to the dongle, so junk can never reach it.

## 3. Audio: isochronous packets that are also GIP messages

Headset audio does not ride the interrupt pipe. It rides the USB **audio
interface** (interface 1, alt setting 1), which has two isochronous endpoints:

| Endpoint | Direction | Max size | Content, one packet per 1 ms |
|---|---|---|---|
| `0x06` OUT | Xbox → headset | 228 B | `60 23 <seq> c0 81 00` + 192 B PCM (1 ms of 48 kHz stereo) |
| `0x87` IN | headset → Xbox | 64 B | `60 23 <seq> 32` + `00 06` + 48 B PCM (1 ms of 24 kHz mono) |

Both directions carry GIP `0x60` messages, not raw PCM. The mic direction has
one extra field: a little-endian 16-bit **flow rate** (`00 06` = 1536, the
speaker bytes per 8 ms) before the samples. This layout comes from the Linux
[xone](https://github.com/dlundqvist/xone) driver (`struct gip_pkt_audio_samples`).

`bridge/isoaudio.py` strips the speaker header and plays the PCM on the A50. It
also captures the A50 mic (16 kHz mono), resamples it to 24 kHz, wraps it as
above, and checks every packet before sending it.

## The things that had to be exactly right

Each of these broke something on a real Xbox before it was fixed:

| Mistake | What happened |
|---|---|
| Sending audio as `0x60` over the interrupt pipe | Stream desync, controller broke |
| Raw PCM on the mic endpoint | Xbox parsed it as garbage GIP: phantom ACKs, menus scrolling by themselves |
| Forwarding that garbage to the dongle | Dongle had to be re-paired |
| Plain `read()` on the iso endpoint | Only 1 in 45 speaker packets caught (one request queued at a time). Fixed with Linux AIO (`bridge/aio.py`), keeping several requests queued |
| USB **high-speed** gadget | The Pi 4's `dwc2` controller delivered about 1 iso packet per second. Fixed by running at **full-speed**, like the real dongle |
| Starting the audio pump on every USB enable | Two pumps split the packets: half the audio, choppy. Now it starts once |
| `aplay`/`arecord` default buffers | About 0.5 s of lag. Now 60 ms buffers with 10 ms periods |
| Mic packets without the flow rate | Static on game/chat audio, and once a console restart |

## Recovering a confused controller

If an experiment feeds the dongle junk, the Wolverine may stop connecting, even
plugged straight into the Xbox. What fixed it both times:

1. Unplug the Pi from the Xbox.
2. Power-cycle the Xbox fully: hold the power button for 10 s, unplug it for 30 s.
3. On Windows, re-pair the controller and dongle with Razer's pairing utility
   (Razer support article `a_id 20371`).
4. Check the controller works with the dongle straight in the Xbox, then put the
   Pi back.
