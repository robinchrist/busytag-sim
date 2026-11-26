# BusyTag serial protocol and display (firmware 3.0)

Reference for the AT commands a BusyTag accepts over USB CDC serial and for what the
display and LEDs do, as the simulator implements them.

Sources, given per entry:

- **FW**: static analysis (Ghidra pseudocode) of `file_server.bin` 3.0 (ESP-IDF 5.5.1,
  built Jul 7 2026 13:46:34). Addresses are function entry points. Decompiled code,
  not tested on hardware.
- **Lib**: BusyTag.Lib (`BusyTagDevice.cs`), which sends the commands and parses the
  replies.
- **Guess**: neither source settles it; the simulator's choice.

## Framing (FW at_execute_command 0x420140d8, usb_cdc_rx_callback 0x42014290)

- Each block the device receives is one command line. Trailing CR/LF is stripped.
  The simulator splits commands at `\n` instead, because the tty can merge writes.
- During an upload or a pattern receive every block goes to the data receiver.
  Pattern data is split at CR, so `+CP:...\r` without LF is complete. The simulator
  hands it over at once; merged writes are separated at LF.
- The text up to and including the first `?` or `=` is upper-cased, so `at+gdn` works.
- The command is matched against a 90-entry table in order. An entry without
  arguments matches only when nothing follows it: `AT+GDN?` and a bare `AT+DB` give
  `ERROR:1`, and so does an empty line.
- The handler's reply gets `\r\n` appended. Replies come in these shapes:
  - Single-line queries reply with the `+TAG:...` line only, **no `OK`** (for example
    `AT+GDN` → `+DN:busytag-5100A1`).
  - Setters reply `OK`.
  - Lists (`AT+GFL`, `AT+GPL`, `AT+CP?`, `AT+GDPL`, `AT+TBI?`, `AT+WSCAN?`) send one
    line per entry and end with `OK`.
  - The prompt of `AT+UF=` and `AT+CP=` is `>\r\n`.
  - Data phases end with `\r\nOK\r\n` or `\r\nERROR:<n>\r\n`.
- Arguments are parsed with `sscanf`, so trailing text is ignored: `AT+DB=50x` sets 50.
  Each `%02X` skips leading whitespace and takes up to two hex digits in turn:
  `AT+DC=FF 00 11` is valid, `AT+DC=ABC` is not.
- Events are `+evn:<text>\r\n` (usb_cdc_send_event 0x420147f4) and log lines are
  `+log:<text>\r\n`. Events from a command are written while it runs, so they come
  **before** its `OK`.

## Error codes (FW at_error_t; `AT+GLEC` → `+LEC:<n>` reports the last one)

| Code | Meaning |
|---|---|
| 0 | Operation failed (decoder start, QR without AP mode, write failure, upload cancelled by DTR/RTS drop) |
| 1 | Unknown command |
| 2 | Bad arguments |
| 3 | File missing, wrong type, or cannot be opened |
| 4 | Upload too large; pattern too long or missing |
| 5 | Storage not mounted |
| 6 | File listing failed |
| 7 | Not enough space |
| 8 | Out of memory |
| 9 | Wi-Fi scan failed |
| 10 | Not available (`AT+LT`, `AT+GCAK`) |
| 11 | Temperature sensor failed |
| 12 | Delete failed |
| 13 | Receive timeout: 10 s without data during an upload or a pattern receive |

## Device information

| Command | Reply | Source |
|---|---|---|
| `AT+GDN` | `+DN:busytag-XXXXXX` | FW, Lib |
| `AT+GMN` | `+MN:SIA BUSY TAG` | FW |
| `AT+GID` | `+ID:<12 hex digits>`: the station MAC. It is also the USB serial number, and the device name ends in its last six digits. | FW |
| `AT+GFV` / `AT+GHV` | `+FV:3.0` / `+HV:2.0` | FW |
| `AT+GESPV` / `AT+GESPCT` | `+ESPV:<idf version>` / `+ESPCT:Jul  7 2026 13:46:34` | FW |
| `AT+GTEMP` | `+TEMP:<°C, one decimal>` | FW |
| `AT+GCHI`, `AT+GUSBS`, `AT+GLRR0/1`, `AT+GBLV/GBLCD/GBLIDF` | chip, USB state, reset reasons, bootloader; simulator values are placeholders | FW, Guess |

## Files

Storage is FAT on a 3 MiB (`0x300000`) partition at `/data`. BusyTag.Lib formats the
disk if used space and the sum of file sizes disagree by more than max(10%, 64 KiB).
It keeps at most 20 images and wants size + 100 KiB free before an upload (Lib).

| Command | Reply / behaviour | Source |
|---|---|---|
| `AT+GTSS`, `AT+GFSS` | `+TSS:<bytes>`, `+FSS:<bytes>` | FW |
| `AT+GFL` | `+FL:<name>,<ext>,<size>` per file, then `OK`. The simulator's `ext` (lowercase after the last `.`, max 4, `bin` if none) is a Guess. | FW |
| `AT+GPL` | `+PL:<name>,<size>` per `.png`/`.gif` file, then `OK` | FW |
| `AT+GF=<name>` | `+GF:<name>,<size>\r\n\r\n` followed by the raw bytes. If it is the displayed image, the decoder is stopped and restarted afterwards. Status message "Download ready: <name>". | FW, Lib |
| `AT+DF=<name>` | `OK`. The displayed file can be deleted: the decoder stops and the panel keeps the last picture. Status messages "Deleting:" / "Deleted:". Errors 2, 3, 12. | FW |
| `AT+FD` | Format storage | FW |
| `AT+FR` | `OK`, then factory reset: formats storage, erases all settings, restarts | FW |
| `AT+UF=<name>,<size>` | Upload, see below | FW |

### Upload (`AT+UF`, FW handle_suf 0x420119a8, at_receive_file_data)

1. The arguments must be exactly two comma-separated tokens; otherwise `ERROR:2`.
   The size must be ≥ 1. The limit is 1 MiB (`0xFFFFF`), or 2 MiB for `.bin`;
   above it the reply is `ERROR:4`. Without enough space the device sends
   `+log:Storage full: <free>/<total> bytes free` and then `ERROR:7`.
   An existing file of the same name counts as free space.
2. Otherwise it shows "Receive ready: <name>", pauses a playing GIF and replies `>\r\n`.
   It then takes exactly `<size>` raw bytes and parses no commands in the meantime.
3. The first data block opens the file with `fopen(..., "w")`, which truncates it.
   If that fails, the reply is `\r\nERROR:3\r\n` and receive mode ends, so the
   remaining data blocks are parsed as commands (each gives `ERROR:1`). Data is
   written in 64 KiB blocks. A write failure deletes the file and replies
   `\r\nERROR:0\r\n`. A cancelled transfer (DTR/RTS drop, unplug) closes the file and
   loses the unwritten buffer, so an overwrite can leave an empty or partial file.
   The library says this happens when the file is the one currently displayed. The
   firmware has no explicit check. The simulator follows the library (Guess).
4. Every 500 ms the status line shows "Receiving: <name> (N%) X.X KB/s". The device
   writes to flash through a 64 KiB buffer, so the upload speed is bounded by the flash
   write speed (simulator: `--flash-speed`).
5. At the end it shows "Receive complete: <name>" for 100 ms, clears it, waits 100 ms,
   replies `\r\nOK\r\n` and resumes the GIF. 10 s without data gives `ERROR:13`.
6. There are **no `+evn:WIS` events** in this build (`--wis-events` adds them).

Status messages show only when `AT+SM=1`.

## Display (FW ./main/Display/image_display.c)

The panel is an ST7789, 240×280, RGB565. The firmware draws into a framebuffer and
pushes rows of it to the panel. The simulator does the same and shows the panel
buffer, drawn pixel-exact at a whole-number scale.

### Images (`AT+SP=<name>`, `AT+SP?` → `+SP:<name>`)

- Only `.png` and `.gif` (case-insensitive) are accepted; anything else gives `ERROR:3`.
  A decoder start failure gives `ERROR:0`.
- The reply is `OK\r\n+evn:SP,<name>\r\n\r\n`. The name is persisted.
- Images are drawn **at the top-left corner, unscaled**. Parts beyond 240×280 are cut
  off; a wider image wraps into the next framebuffer row.
- **PNG** (PNGdec): the framebuffer is not cleared first, so a smaller PNG leaves the
  old content around it. The frame is pushed to the panel only when row 279 is
  decoded, so a PNG shorter than 280 rows does not appear (the framebuffer has it;
  the top bar strip is pushed on the next 3 s tick).
  - RGB and RGBA channels are truncated to 5/6/5 bits; alpha is ignored.
  - Grey+alpha and 8-bit palette images with tRNS are premultiplied: transparent
    pixels become black.
  - Interlaced PNGs and 16-bit greyscale draw nothing.
- **GIF** (AnimatedGIF): the first GIF after boot clears the framebuffer to black;
  later ones draw over what is there.
  - Frames are drawn at their offsets. Transparent pixels keep what is underneath.
    Disposal 2 fills the frame's rectangle with the background colour taken from the
    first GIF.
  - Frame delay comes from the file, minimum 1 ms. Playback loops.
- At boot the saved image is shown, else the first `.png`/`.gif`, else white.

### Full-screen colour (`AT+DC=RRGGBB`, `AT+DC?`)

- Stops the image decoder and fills the framebuffer. RGB565 is computed with
  rounding: `(c*31+127)/255`, `(c*63+127)/255`. The colour is pushed with **no top bar
  and no status box**, and the overlay state is reset.
- The top bar comes back at the next tick of the 3 s toolbar task, drawn over the
  fill, when the bar and at least one item are enabled.
- A status box appears only with the next status message.
- `AT+DC?` → `+DC:RRGGBB`. Not persisted; the initial value `FFFFFF` is a Guess.
- To leave the colour, show an image with `AT+SP=`.

### Top bar (FW display_draw_toolbar 0x42017ab0)

- Covers rows 0–29.
- Background: black blended at `AT+BO` % (alpha = percent·255/100).
- Items (`AT+TBI=<id>,<enabled>,<side>`):
  - 0 = Wi-Fi icon (18 px; +6 for the "!" of online-without-cloud; + RSSI text with
    `AT+TBR=1`).
  - 1 = chip temperature `NN°C`.
  - 2 = clock `HH:MM`. It is empty before the clock is set; the simulator uses the
    host time with `AT+TZ`.
- Left items start at x = 30; right items end 30 px from the right edge; 8 px between
  items. Text baseline y = 27.
- Fonts are the firmware's own bitmaps (14 px digits and units; 12 px ASCII), with
  8-bit coverage.
- Text colour per item: white if the mean luminance behind it is below 141, else
  black. While a GIF plays, a hysteresis applies (125 / 156).
- The simulator has no network: the Wi-Fi icon shows "offline" (dim fan with a slash).
- Redrawn by:
  - every bar setter
  - the 3 s toolbar task, when no GIF is playing
  - every GIF frame
  - the end of a PNG decode
  - `display_refresh`
- Static defaults: bar on, items enabled {1,0,1}, sides {0,0,1}, opacity 20.

### Status box (FW display_draw_status_overlay 0x42017f64)

- Shown only with `AT+SM=1`.
- Size: 20 px high for one line, 34 for two; full width, ending 32 px above the
  bottom.
- Backing: black, or dark red for errors, blended at the `AT+BO` opacity.
- Text: 12 px font, centred.
  - Up to 39 characters fit on one line.
  - Longer messages break at the last space at index 30–39.
- A saved copy of the area underneath lets it be removed without redrawing the image.

### QR code (`AT+QR=1`, `AT+QR=0`, `AT+QR?` → `+QR:<n>`)

- Only in Wi-Fi mode AP or AP+STA (`AT+WM=2|3`, or after `AT+AP=`); otherwise
  `ERROR:0`.
- Encodes `https://iot.busytag.com/s?v=1&id=<id>&ssid=<ap ssid>&pwd=<ap password>&n=<name>&fw=<fw>`
  (QR library: ricmoo QRCode, ECC low).
- Drawing: 4 px per module, 7 px border, black on white, centred horizontally.
  Vertically it is centred, or at a quarter of the free space when status messages
  are on.
- Caption under it: "SSID: …\nPassword: …\nIP: 192.168.4.1".
- The AP SSID defaults to the device name; the password is 12 random characters.
- `AT+QR=0` restores the saved image, or clears to white.
- The simulator's QR encoder (segno) may choose a different mask than the firmware's.

### Backlight

| Command | Behaviour | Source |
|---|---|---|
| `AT+DB=<0..100>` / `?` | PWM duty | FW |
| `AT+DD=0\|1` / `?` | Idle dimming on/off | FW |
| `AT+DDC=<1..120 s>,<0..20>` / `?` | Dim after that idle time to that duty, only if it is below `DB`. Any USB input, a new image or a `DB`/`DD`/`DDC` command wakes it. Defaults 30 s, 5. | FW |

## LEDs (FW ./main/LED/led.c)

- Seven WS2812 LEDs. Mask bit *i* (0..6) is LED *i*. Their physical placement is not
  in the firmware; see the simulator's SVG.
- **Mask bit 7 (128)**:
  - in `AT+SC`, LEDs outside the mask go dark
  - in a pattern step, LEDs outside the mask return to their saved solid colour
  - without the bit, those LEDs are left alone
- **Colour scaling** (leds_on_off 0x4200cea0): an LED with two or more non-zero
  channels is driven at **3/5** (`c*3/5`): white → 153,153,153.

| Command | Behaviour | Events (before `OK`) |
|---|---|---|
| `AT+SC=<mask>,RRGGBB` / `?` | Solid colour, instant, persisted. Stops a pattern. | `PP,0`, `SC,<mask>,<RRGGBB>` (always) |
| `AT+CP=<n>` | n < 40 (else `ERROR:4`). Stops the LED animation, deletes the stored pattern, replies `>`. Then n lines `+CP:<mask>,RRGGBB,<speed>,<delay>` (split at CR; bad lines are skipped) and `\r\nOK\r\n`. | `PP,0` |
| `AT+CP?` | Stored lines, then `OK` | |
| `AT+CPD=<lines>` | Whole pattern in one command; lines separated by CR or a literal `\r` (`\r\n`). A bad line gives `ERROR:2`: the old pattern is gone, and the lines before the bad one are readable with `AT+CP?` but not installed or saved. | `PP,0` |
| `AT+DP=<0..24>` | Installs built-in pattern *n* as the stored pattern; a running pattern continues with the new steps. | none |
| `AT+GDPL` | `+DPL:<i>,<name>` ×25, then `OK` | |
| `AT+PP=<0\|1>,<0..255>` | 1: play the stored pattern for that many passes (255 = forever); 0: back to the solid colour at once. `ERROR:4` without a stored pattern. | 1: `SC,…`, `PP,1`; 0: `PP,0`, `SC,…` |
| `AT+PP?` | `+PP:<enabled>,<repeat>`: the values last set, not whether it still plays | |

Pattern engine (update_leds_handler 0x4200cfc4, led_ctrl_pattern_step 0x4200cb14):

- A 250 µs timer acts once every speed+1 ticks. Each action either moves every channel
  up to 5 levels towards its target, or (fade done) loads the next step.
- A step's delay (ms) counts from when it is loaded, overlapping the fade. The next
  step loads when both are done, in steps of two actions.
- The delay timer has no skip flag. After a host-side stall the simulator replays the
  missed ticks of both timers (up to 10 s of LED ticks), as the device never stalls.
- The pass counter goes down when the last step is loaded. When it reaches 0 the
  solid colour is re-applied at once, so the **last step of the last pass never shows**
  on LEDs inside the solid mask.
- The LEDs then fade to the solid colour; LEDs outside the solid mask keep the last
  step's colour. Events: `SC,…` then `PP,0`.

Built-in patterns: names from the firmware's table, steps from its builders (see
`busytag_sim/presets.py`).

## Other

| Command | Behaviour | Source |
|---|---|---|
| `AT+PS=0\|1` / `?` | Power save flag; no display effect | FW |
| `AT+DPR=<n>` / `?` | Cloud download-progress flag | FW |
| `AT+TZ=<posix tz>` / `?` | 1..39 characters, else `ERROR:2`; default `UTC0`; sets the clock's time zone | FW |
| `AT+TB`, `AT+TBI`, `AT+BO`, `AT+TBR`, `AT+SM` | Top bar, items, opacity, RSSI text, status messages (set: `OK`; query: `+TB:<n>` etc., `AT+TBI?` lists 3 lines then `OK`) | FW |
| `AT+WM=<0..3>` / `?` | Wi-Fi mode (default 1); the simulator has no network | FW |
| `AT+AP=<ssid>,<password>[,...]` | Saves the AP settings, switches to AP mode if needed (not saved as `WM`) and starts the AP; `ERROR:2` with fewer than two fields | FW |
| `AT+STA=`, `AT+DSTA`, `AT+APKICK=`, `AT+AP?`, `AT+STA?`, `AT+GIP`, `AT+APST?`, `AT+WSCAN=`/`?` | Wi-Fi; fixed or stored values in the simulator | FW, Guess |
| `AT+WS=`, `AT+WSREG=`, `AT+SDLU=` / `?` | Cloud URLs (must start with ws(s):// or http(s)://) | FW |
| `AT+DL=`, `AT+UL=` | Cloud download/upload; `ERROR:0` in the simulator | FW |
| `AT+LS=<enable>,<port>,<token>` | Local HTTP server (RAM only): port 1024..65535, else `ERROR:2`; a token (1..63 characters) also turns authentication on; starting needs Wi-Fi (`ERROR:0` in mode 0). The simulator runs no server. | FW |
| `AT+LS?` | `+LS:<running>,<port>,<auth 0\|1>,<RUNNING\|STOPPED>`; port 80 by default, started with the AP | FW |
| `AT+LT?` / `AT+LT` | `+LT:<token>` / generate a new 63-character token. The initial token is 32 random characters. | FW |
| `AT+GCAK` | `ERROR:10` | FW |
| `AT+RST` | `OK`, then restart. The real device drops off USB; the simulator keeps the port and reboots its state (`gadget.sh unplug`/`plug` simulates the USB part). | FW |
| `AT+AFSS` | `OK` | FW |

`AT+UMSA` and `AT+SAD` (USB mass storage, older firmware) do not exist in 3.0:
`ERROR:1`.
