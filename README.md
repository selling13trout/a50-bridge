# a50-bridge

Use an Astro A50 Gen 4 (PlayStation/PC version) on an Xbox, game audio and party
chat included, through a Raspberry Pi 4.

The PlayStation base station can't pass the Xbox's security check, because it
has no Microsoft security chip, and no firmware change can add one. So the Pi
sits in the middle instead:

```
Wolverine V3 Pro ~wireless~ Razer dongle ⇄ USB-A ┐
                                                 Pi 4 ⇄ USB-C ⇄ Xbox
                 A50 base station (PC mode) ⇄ USB-A ┘
```

The Xbox sees one licensed controller with a headset plugged into it. The Razer
dongle answers the Xbox's security challenges, the Pi passes your inputs
through, and the Pi carries the headset audio both ways: game and chat audio to
the A50, and your mic back to the Xbox.

> 🤖 **A note from the management:** Large chunks of this code were written by an AI. Before you panic, rest assured that every line was hand-checked by a seasoned, battle-hardened human who has definitely read more stack traces than is healthy. The robot typed it and the human squinted at it. Together, they are unstoppable. Probably.

## Status

**Working.** Tested on a real Xbox: the controller works with no noticeable lag,
game audio plays on the A50, and party chat works both ways with low latency.
In a 10-minute session no audio packets were lost in either direction.

It has only been tested with this exact hardware. Other controllers with their
own dongles might work, but the code clones the Razer dongle's identity and
expects its USB IDs.

## Hardware

- Raspberry Pi 4 running Raspberry Pi OS Lite (Bookworm or newer). Only the
  Pi 4's USB-C port can act as a USB device while its USB-A ports stay hosts.
- Razer Wolverine V3 Pro with its 2.4 GHz dongle.
- Astro A50 Gen 4 base station, set to PC mode.
- A USB-C cable that carries data, from the Pi's USB-C port to the Xbox.

- **Its own power.** The Xbox's USB port can't reliably power the Pi plus the
  dongle and the A50: in long sessions the Pi browned out. Use a USB-C
  power/data splitter (Pi power from its own supply, data to the Xbox), or put
  the dongle and the A50 on a powered USB hub. The run summary and
  `logs/flight.log` report any under-voltage. `sudo ./setup/slim-pi.sh` trims
  the Pi's own draw (console instead of desktop, unused services and Bluetooth
  off, 1.2 GHz clock). That helps, but it isn't a substitute for proper power.

## Setup (once)

1. Copy this folder to the Pi, or clone it there.
2. On the Pi, run the setup script, then reboot:
   ```bash
   cd ~/a50-bridge && sudo ./setup/setup-pi.sh
   ```
   ```bash
   sudo reboot
   ```
3. Plug the Razer dongle and the A50 base station into the Pi's USB-A ports.
4. Optionally, check the A50 works on the Pi. You should hear a rising chime:
   ```bash
   cd ~/a50-bridge && python3 -m bridge.audio --chime
   ```

The setup script changes these files on the Pi. Delete them, and restore the
`config.txt` backup, to undo it:
- `/boot/firmware/config.txt`: adds `dtoverlay=dwc2,dr_mode=peripheral` (backup at `config.txt.a50-bridge.bak`)
- `/etc/modules-load.d/a50-bridge.conf`: loads `dwc2` and `libcomposite` at boot
- `/etc/modprobe.d/a50-bridge-blacklist-xpad.conf`: stops Linux's own Xbox controller driver from taking the dongle

## Running it

Connect the Pi's USB-C port to the Xbox, turn on the controller, and run:

```bash
cd ~/a50-bridge && sudo python3 -m bridge.relay
```

It waits until the controller is on, then the Xbox sees the controller and,
a moment later, a headset. Press Ctrl-C to stop. It prints a summary when it
stops, and saves it to `logs/last-summary.txt`.

### Start automatically at boot

```bash
cd ~/a50-bridge && sudo ./setup/install-service.sh
```

The service waits for the controller, runs the bridge, and starts again
whenever the controller is turned off and on. Useful commands:

```bash
journalctl -u a50-bridge -f
```
```bash
sudo systemctl stop a50-bridge
```
```bash
sudo ./setup/install-service.sh --remove
```

Stop the service before running the relay by hand, or the two will fight over
the USB port.

### Waking the console (experimental)

The Pi 4's USB device driver can't send a USB remote wakeup, so instead the
bridge wakes the Xbox over the network, using the local power-on request the
Xbox app used to send. When you turn the controller on, the Pi sends it.

It needs the console in the **Sleep** power mode (not Energy saver), with
**Remote features** turned on, on the same network as the Pi. Set it up once,
with the console on:

```bash
cd ~/a50-bridge && python3 -m bridge.xboxwake --discover --save
```

That saves the console's name, address and Live ID to `xbox-wake.json`
(kept out of git). To test it, put the console to sleep and run
`python3 -m bridge.xboxwake --wake`.

### Options

| Option | What it does |
|---|---|
| `-v` | Log the protocol traffic and audio rates as they happen |
| `--seconds N` | Stop after N seconds |
| `--controller-only` | Just the controller, no headset |
| `--no-mic` | Headset with game audio only, no mic |
| `--audio-buffer-ms MS` | Bigger A50 buffers (default 60) if audio crackles, at the cost of lag |
| `--dump-audio` | Save the first 60 s of received game audio to `logs/speaker.wav` |
| `--allow-all-to-dongle` | Forward every Xbox command to the dongle. By default only the ones a controller needs are forwarded, and the rest (such as firmware updates) are blocked and logged |
| `--down` | Remove a leftover USB gadget after a crash |

The rest (`--high-speed`, `--no-iso`, `--mic-flow-rate`, `--spk-nreq`,
`--mic-nreq`, `--no-wait`) are for debugging. See `--help`.

## Logs

- `logs/last-summary.txt`: the summary of the last session (written on a clean exit)
- `logs/flight.log`: written as things happen and synced to disk, so it survives
  a crash or power cut. It records every packet sent to the dongle, anything
  blocked, USB connects and disconnects, and the Pi's under-voltage alarm.

## If the controller stops connecting

If the Wolverine stops connecting to the Xbox, even with the dongle plugged
straight in, the dongle's pairing got confused. This happened several times
during development: twice after experiments that sent it malformed packets,
and later during normal use with the Pi browning out on Xbox USB power. To fix
it:

1. Unplug the Pi from the Xbox.
2. Fully power-cycle the Xbox: hold the power button for 10 seconds, then
   unplug it for 30 seconds.
3. On a Windows PC, re-pair the controller and dongle with Razer's pairing
   utility (Razer support article `a_id 20371`).
4. Check the controller works with the dongle straight in the Xbox, then put
   the Pi back in between.

## How it works

The short version: the Pi relays the controller untouched, presents its own
headset to the Xbox as a second sub-device of the controller, and moves the
audio over the USB isochronous endpoints as GIP audio messages. The details,
and the list of mistakes that each broke something on the way, are in
[docs/how-it-works.md](docs/how-it-works.md).

## Layout

- `bridge/relay.py`: the bridge. Run this.
- `bridge/controller_gadget.py`, `bridge/ffs.py`: the USB gadget that clones the dongle, built on FunctionFS
- `bridge/dongle.py`: talks to the real dongle on a USB-A port
- `bridge/headset.py`, `bridge/headset_template.py`: the headset sub-device (control messages)
- `bridge/isoaudio.py`, `bridge/aio.py`: the audio pump (isochronous endpoints, Linux AIO)
- `bridge/audio.py`: A50 playback and capture, plus a test tool (`--chime`, `--mic`)
- `bridge/gip.py`, `bridge/gip_audio.py`, `bridge/usbdesc.py`: protocol, audio and USB helpers
- `setup/setup-pi.sh`, `setup/install-service.sh`: Pi setup and the boot service
- `tools/probe.py`: inspects the dongle and the A50 (where this project started)
- `tools/isotest.py`: checks FunctionFS isochronous endpoint support
- `docs/`: how it works, plus early research notes

## Caveats

- This is an unofficial hobby project. It isn't affiliated with or endorsed by
  Microsoft, Razer, Astro or Logitech; their names are used only to say what
  hardware it works with.
- Microsoft has broken security-check passthrough devices with console updates
  before, so a future update could break this.
- Experiments that send malformed packets can confuse the dongle or even restart
  the console (see above). The shipped settings don't, but be careful when
  changing the audio code.

## Credits

- The Linux [xone](https://github.com/dlundqvist/xone) driver (originally by
  medusalix) and the `xpad` driver, whose reverse-engineering of GIP made this
  possible. The audio packet layout comes from xone.
- Microsoft's published MS-GIPUSB protocol documentation.

## License

Copyright (C) 2026 the a50-bridge contributors.

This project is free software under the [GNU General Public License v3.0](LICENSE).
You can use, change and share it, commercially too, but if you share a modified
version you must release its source under the same license.
