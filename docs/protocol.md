# BusyTag serial protocol (firmware 3.0)

Reference for the AT commands a BusyTag accepts over USB CDC serial, as the
simulator implements them.

Sources, given per entry:

- **Lib**: BusyTag.Lib (`BusyTagDevice.cs`), which sends the command and parses the
  reply.
- **FW**: static analysis (Ghidra pseudocode) of `Firmware/v3/file_server.bin` from
  BusyTag.Lib (FV 3.0, ESP-IDF 5.5.1). Addresses are handler entry points. This is
  decompiled code, not tested on hardware.
- **Guess**: neither source settles it; the simulator's choice.

## Framing

- Commands end with `\n` (the library's `SerialPort.WriteLine`) or `\r\n`.
- Replies end with `OK\r\n` or `ERROR:<n>\r\n`. Exceptions: the `>` prompt, `+PP:`
  queries (no `OK`, Lib), and `+GF` downloads.
- BusyTag.Lib stops reading after the first received chunk unless it contains `OK`,
  `ERROR:` or `>`. A reply must therefore arrive in one piece.
- Asynchronous events are `+evn:<name>,...` lines. FW has `+evn:SP,%s` and a generic
  `+evn:%s`.

## Error codes (FW)

| Code | Meaning |
|---|---|
| 0 | Refused (e.g. delete the displayed file) or write failure |
| 1 | Unknown command (Guess: not confirmed) |
| 2 | Bad arguments |
| 3 | File not found / cannot open |
| 4 | Limit exceeded (file size, pattern lines, no pattern stored) |
| 5 | Storage not mounted |
| 7 | Not enough space |
| 8 | Allocation / build failure |
| 13 | Receive timeout (10 s without data during upload or pattern receive) |

## Device information

| Command | Reply | Source |
|---|---|---|
| `AT+GDN` | `+DN:busytag-XXXXXX` | Lib |
| `AT+GMN` | `+MN:SIA BUSY TAG` | Lib, FW |
| `AT+GID` | `+ID:<hex>` | Lib |
| `AT+GFV` | `+FV:3.0` | Lib, FW |
| `AT+GHV` | `+HV:2.0` (constant in this build) | FW |
| `AT+GESPCT` | `+ESPCT:<date> <time>` | Lib, FW |
| `AT+GTEMP` | `+TEMP:<celsius>` | Lib |

## Files

Storage is FAT on a 3 MiB (`0x300000`) partition. `+TSS` is total bytes, `+FSS`
free bytes (FW). BusyTag.Lib formats the disk if used space and the sum of file sizes
disagree by more than max(10%, 64 KiB). It keeps at most 20 images and wants
size + 100 KiB free before an upload (Lib).

| Command | Reply / behaviour | Source |
|---|---|---|
| `AT+GTSS`, `AT+GFSS` | `+TSS:<bytes>`, `+FSS:<bytes>` | Lib, FW |
| `AT+GFL` | One `+FL:<name>,<ext>,<size>` line per file, then `OK`. `ext` is the lowercase text after the last `.`, max 4 characters, `bin` if none. | FW; Lib reads first and last field |
| `AT+GF=<name>` | `+GF:<name>,<size>\r\n\r\n` followed by the raw bytes | Lib |
| `AT+DF=<name>` | `OK`; `ERROR:0` for the displayed file | Lib, FW |
| `AT+FD` | Format storage | Lib |
| `AT+UF=<name>,<size>` | Upload, see below | Lib, FW |

### Upload (`AT+UF`)

1. Checks, answered immediately:
   - `ERROR:5`: storage not mounted
   - `ERROR:2`: bad syntax, or size ≤ 0
   - `ERROR:4`: size over the limit, 1 MiB (`0xFFFFF`), or 2 MiB for `.bin`
   - `ERROR:7`: not enough space after cleanup; an existing file of the same name counts as free
2. Otherwise the reply is `>` and the device takes exactly `<size>` raw bytes. It
   parses no commands meanwhile: anything sent goes into the file. The LCD shows
   "Receiving: <name> (N%)".
3. The firmware writes to flash as the data arrives (64 KiB buffer). Upload speed is
   therefore bounded by flash write speed, through USB flow control.
4. The file is opened for writing on the first data chunk. If that fails, the reply
   is `ERROR:3`. The library says this happens for the file currently displayed,
   because the decoder holds it open. FW has no explicit check, and whether FatFS
   refuses is unknown. Simulator: `ERROR:3` on the first chunk, then the rest of the
   data is discarded (Guess).
5. Completion: `\r\nOK\r\n`. 10 s without data: `ERROR:13`.
6. **No `+evn:WIS,1`/`+evn:WIS,0` in this build.** The string does not exist in
   either v2 or v3. BusyTag.Lib expects these events from "fw ≥ 2.0" and waits for
   `WIS,0` in some paths. That must be a different build. Do not rely on WIS events
   (simulator option `--wis-events` sends them).

BusyTag.Lib works around step 4 by showing another image before uploading the
displayed one. For frequent updates, alternate between two file names.

## Display

There is no command or HTTP endpoint that shows image data without storing a file
first (FW). HTTP routes: `/`, `/at`, `/status`, `/file`, `/pattern`.

| Command | Behaviour | Persisted | Source |
|---|---|---|---|
| `AT+SP=<name>` | Show a stored PNG/JPG/GIF. Reply `+evn:SP,<name>` + `OK`; `ERROR:3` if missing. | yes | Lib, FW |
| `AT+SP?` | `+SP:<name>` | | Lib |
| `AT+DB=<0..100>` / `?` | Backlight brightness | yes | Lib |
| `AT+DC=RRGGBB` | Stop image/GIF, fill the 240x280 RGB565 framebuffer with one colour. Only drawing primitive. `ERROR:2` bad hex. | no | FW 0x420116d4 |
| `AT+DC?` | `+DC:RRGGBB`: last value set by `DC=`, initially `FFFFFF` | | FW 0x4200f770 |
| `AT+QR=0\|1` / `?` | Show a generated QR code (content not analysed; shown automatically in Wi-Fi STA+AP mode). Reply `+QR:<n>`. | | FW 0x42012934 |
| `AT+DD=0\|1` / `?` | Backlight auto-dim on/off. Reply `+DD:<n>`. | yes | FW 0x420109ac |
| `AT+DDC=<sec>,<lvl>` / `?` | Auto-dim after `sec` (1..120) s idle to level `lvl` (0..20), only if `lvl` < `DB`. Any USB input wakes it. Reply `+DDC:<sec>,<lvl>`. | yes | FW 0x42010a50, 0x4200e684 |
| `AT+TB`, `AT+SM`, `AT+TBR`, `AT+BO`, `AT+TBI` | Top toolbar, status messages, RSSI readout, bar opacity, toolbar items | yes | Lib |

## LEDs

Seven LEDs. Mask bit *i* (0..6) is strip pixel *i* (FW). Their physical placement
is not in the firmware; see the simulator's SVG for the assumed layout.

- **Mask bit 7 (128)**:
  - in `AT+SC`, LEDs outside the mask go dark; without it they keep their colour
  - in pattern lines, LEDs outside the mask return to the solid-colour frame
  - FW 0x4200cd98, 0x4200ce2c, 0x4200cb14
- **Colour scaling**: a colour with two or more non-zero channels is driven at 30%
  (FW 0x4200cea0).

| Command | Behaviour | Source |
|---|---|---|
| `AT+SC=<mask>,RRGGBB` | Solid colour, instant, persisted. `ERROR:2` if unparsable. | Lib, FW |
| `AT+SC?` | `+SC:<mask>,RRGGBB` | Lib |
| `AT+CP=<n>` | n < 40 (else `ERROR:4`). Reply `>`, then n lines `+CP:<mask>,RRGGBB,<speed>,<delay>`, then `OK`. 10 s timeout gives `ERROR:13`. Persisted. | Lib, FW 0x42010318 |
| `AT+CP?` | Stored lines, then `OK` | Lib |
| `AT+CPD=<lines>` | Whole pattern in one command; lines separated by CR or a literal `\r`. Stops a running pattern. Persisted. | FW 0x420103e0 |
| `AT+DP=<0..24>` | Replace the stored pattern with built-in preset *n*. Persisted; does not start playback. | FW 0x4200fdf4 |
| `AT+GDPL` | `+DPL:<i>,<name>` for the 25 presets: Purple Glow, Police 1, Police 2, Red/Green/Blue/Yellow/Magenta/Cyan/White Flashes, the same colours as Running and Pulses, Rainbow | FW 0x4200fd7c |
| `AT+PP=<0\|1>,<count>` | Play the stored pattern `count` passes (0..255; 255 = endless; 0 aborts). `ERROR:4` if no pattern. When it ends, or on `PP=0`, the LEDs return to the solid colour. Not persisted. | Lib, FW 0x420106b4 |
| `AT+PP?` | `+PP:<playing>,<count>`, no `OK` | Lib |

**Pattern timing** (FW):
- **Fade:** every (speed+1) x 250 µs, each channel moves up to 5 levels towards the
  line's colour. A full 0→255 fade takes 12.75 ms x (speed+1).
- **Delay:** in ms, counted from the start of the line, so it overlaps the fade.
- **Next line:** starts when both the fade and the delay are done.

Events the library parses: `+evn:PP,<0|1>` and `+evn:SC,<mask>,RRGGBB`. The
simulator sends them on play/stop and on revert. FW has only the generic `+evn:%s`,
so this is not confirmed.

## Other

| Command | Behaviour | Source |
|---|---|---|
| `AT+PS=0\|1` / `?` | Power save; persisted; reply `+PS:<n>`. No display effect. | FW 0x4201090c |
| `AT+DPR=<n>` / `?` | Enable `+evn:DL,<name>,<done>,<total>,<pct>,<kbps>` download-progress events for `AT+DL` (download a URL to flash). Reply `+DPR:<n>`. Not LED-related. | FW 0x420114e4 |
| `AT+TZ=<posix tz>` | Clock time zone (v3.0+) | Lib |
| `AT+WM`, `AT+STA`, `AT+DSTA`, `AT+GIP`, `AT+WSCAN` | Wi-Fi; the simulator returns fixed values | Lib |
| `AT+UMSA`, `AT+SAD`, `AT+AASS`, `AT+AFSS` | USB mass storage / storage scan (firmware < 2.0 paths) | Lib |
| `AT+RST`, `AT+FR` | Restart, factory reset | Lib |

Not analysed: `AT+AP`, `AT+APKICK`, `AT+APST`, `AT+GBLCD`, `AT+GBLIDF`, `AT+GBLV`,
`AT+GCAK`, `AT+GCHI`, `AT+GESPV`, `AT+GLEC`, `AT+GLRR`, `AT+GPL`, `AT+GUSBS`,
`AT+LS`, `AT+LT` (HTTP auth token), `AT+DL`, `AT+UL`, `AT+SDLU`, `AT+WS`, `AT+WSREG`.
