# busytag-sim

A desktop stand-in for a BusyTag: it speaks the device's serial AT protocol (firmware
3.x, as BusyTag.Lib uses it) and draws the device in a window: display, top toolbar,
and the 7 LEDs glowing through the translucent rim.

Scope: what is visible. LEDs (solid colour, masks, custom patterns), display (image
upload, PNG/JPG/animated GIF, brightness, toolbar), file storage. Wi-Fi, firmware
update and recovery are answered with fixed replies only.

## How it connects

`gadget.sh` uses the kernel's USB gadget support (`dummy_hcd` + configfs) to create a
virtual USB serial device with the BusyTag VID/PID `303A:81DF`. Your machine sees a
real `/dev/ttyACMn`, which BusyTag.Lib finds and opens like real hardware (no changes
to the library or your app). The simulator talks to the device end, `/dev/ttyGS0`.

The link runs at USB full speed with 64-byte packets, like the ESP32-S3.

A plain pseudo-terminal (socat) does not work for BusyTag.Lib: it sets RTS on open,
which a pty rejects ("Inappropriate ioctl for device").

## Setup

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
sudo ./gadget.sh up "$USER"     # once per boot; prints host and device ports
.venv/bin/python -m busytag_sim
```

The host user needs access to `/dev/ttyACM*` (group `uucp` on Arch, `dialout` on
Debian/Ubuntu/Fedora).

`gadget.sh unplug` / `plug` simulate unplugging (BusyTag.Lib sees a real
disconnect); `gadget.sh down` removes the device; `gadget.sh status` shows the ports.

Options: `--storage DIR` (default `~/.local/share/busytag-sim`: uploaded files and
settings persist), `--name`, `--firmware`, `--time-unit-ms`, `--flash-speed` (KiB/s, default 100), `--headless`,
`--minimal` (device front plate only), `-v`/`-vv`
(log commands).

## Device model (and its guesses)

- Device geometry and LED positions come from `busytag_sim/assets/busytag.svg`;
  edit the `#ledN` circles to move LEDs.
- LEDs: three per side (bottom corner, middle, upper corner) and one at the top
  centre; none at the bottom (USB connector). Mask bit *n* = LED *n*, numbered
  clockwise from the bottom-left corner, LED 3 at the top. The library's police
  pattern (masks 0-3 and 3-6) suggests this; which side holds 0-2 is a guess.
- Mask bit 7 (128) turns the LEDs outside the mask off; the library's running-light
  patterns rely on it.
- Pattern lines fade to their colour over `speed` units, then hold for `delay`
  units; 1 unit = 10 ms is a guess (`--time-unit-ms`). Repeat 255 = endless. When a
  pattern ends or is stopped, the LEDs revert to the solid colour.
- The rim glow is a light model, not a measurement: each LED is a point light whose
  brightness falls off with distance; contributions add up, clipped to the rim, plus a
  fainter halo around the device.
- Uploads: after the data the device replies `+evn:WIS,1` + `OK`, writes to flash
  for size / `--flash-speed` (100 KiB/s assumed), then sends `+evn:WIS,0`. Commands
  sent during the write are answered only afterwards, as on the device.
- Uploading to the file currently on screen fails with `ERROR:3` (the firmware's
  decoder holds it open). BusyTag.Lib switches to another image first; for frequent
  updates, alternate between two file names.
- Only one simulator can use a port; a second one exits with an error.
- Display: 240x280; images are scaled to fit. Toolbar items 0/1/2 are shown as Wi-Fi,
  clock and temperature.

## Tests

```sh
.venv/bin/python -m unittest discover tests        # protocol, over a pty
cd test-client && dotnet run -- --fast             # BusyTag.Lib end to end (needs the gadget)
```

`test-client` references a BusyTag.Lib checkout at `../../busytag-lib`
(override with `-p:BusyTagLib=/path/to/BusyTag.Lib.csproj`). Without a port argument
it finds the device through the library's Linux discovery. Set
`BUSYTAG_TRACE=<file>` with a Debug build (`dotnet run -c Debug`) to log the
library's TX/RX lines.
