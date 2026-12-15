# VHS Recorder

Records VHS tapes unattended on a Radxa Zero 3E. Press play on the VCR and it starts recording; when the
tape ends (blue screen, black, frozen picture or static) it stops and saves the file.

    VCR -> SCART -> SCART-to-HDMI converter -> Geekworm C792 -> CSI (video) + I2S (sound) -> Radxa Zero 3E

- **Web page** at `http://<hostname>/`: live preview, sound level, tape name, start/stop, settings, downloads,
  and CPU, GPU and encoder load
- **Samba share** `vhs` with the finished recordings, read-only
- **Files**: H.264 in hardware at 8 Mbit/s, AAC stereo, MKV. About 3.6 GB per hour, plus sound
- Uses roughly 22% CPU and 26% of the encoder at 720p50

Neither the web page nor the share has a password. Keep the recorder on a network you trust.

## Hardware

| Part | Notes |
|---|---|
| Radxa Zero 3E (1 GB is enough) | Armbian, **vendor 6.1 kernel** (tested: 26.11.3, 6.1.172, Ubuntu resolute) |
| Geekworm C792 | TC358743 HDMI-to-CSI bridge plus GSV2001 splitter |
| 22-pin 0.5 mm CSI ribbon | All four lanes are needed |
| SCART-to-HDMI converter | Set it to **720p**, 50 Hz for PAL tapes if it offers the choice |

I2S wiring, with the power off:

| C792 | Radxa pin | Function |
|---|---|---|
| SCK | 12 | I2S3_SCLK_M0 |
| WFS | 35 | I2S3_LRCK_M0 |
| SD | 38 | I2S3_SDI_M0 |
| GND | 39 | Ground |

Leave pin 40 and any MCLK or power wire unconnected. The C792 is the clock master. Its maker recommends
powering it through its own 5V port.

## Install

On the Radxa, as root:

    git clone <this repository> && cd VHSRecorder && ./install.sh && reboot

Run `./install.sh` again to update. It also saves any recording in progress first. Do not run it over a
connection that may drop: an interrupted `apt` leaves packages half installed (repair with
`dpkg --configure -a && apt-get --fix-broken install`).

## Use

1. Type the tape's name on the web page, before or during the recording. It becomes part of the filename,
   for example `Christmas 1994 2026-12-15_15-04-12.mkv`, and is cleared when the tape stops.
2. Rewind, press play, walk away.

- Recording starts at once, but is thrown away if the picture moves for less than about 5 seconds.
- It stops after 45 seconds (adjustable) without a moving picture. That idle tail stays in the file.
- After **Stop recording**, automatic recording waits until the tape itself has stopped.
- A recording started by hand only stops by hand, on signal loss, or when the card is nearly full (3 GB left).
- If the HDMI signal drops, the file is closed and a new one starts when the signal returns.
- After a power cut, the unfinished file is kept as `..._recovered.mkv`.
- Use `poweroff` before unplugging, to protect the card.

## How it works

| File | Purpose |
|---|---|
| `overlay/vhs-c792.dts` | Device tree overlay: bridge, CSI-2 pipeline to rkcif (no ISP), I2S3 sound card |
| `device/vhsgrab.c` | Captures NV12, measures the picture about 10 times a second, writes the preview and feeds the encoder |
| `device/vhsrec.py` | Detection, recording control, sound, web server. Standard library only |
| `device/index.html` | The web page |
| `device/make_edid.py` | Builds the EDID offered to the source: 720p50 preferred, 720p60, 576p, 480p |
| `tests/` | `test_units.py` (detection rules, names) and `test_tape.py` (simulated tape, 40 s). Neither needs the hardware |

**Detection** samples an 80x45 grid. In `classify()`: nearly uniform brightness means blue, black or blank;
a picture unrelated to the one before means static; almost no change means frozen; the rest is a playing tape.
The current verdict is shown as "Picture" on the web page, and the raw numbers are under `stats` in `/api/status`.

**Sound** is captured all the time into a short buffer. Each recording starts at the sample that matches the
timestamp of its first video frame. Dropped video frames are replaced by repeats, so sound stays in step.

### Things that were hard to find

- **Link rate.** The vendor `tc35874x` driver always reports a 310 MHz link, and the CSI receiver takes its timing
  from that. The overlay therefore runs the bridge at 621 Mbit/s per lane instead of the usual 594.
- **Rolled picture.** If the bridge starts sending after the receiver, every frame is shifted vertically by a random
  amount. `prestream()` in `vhsgrab.c` switches the bridge's output on first.
- **"bandwidth lack" and no frames.** At its idle clock the memory is too slow when capture starts. The service sets
  the `dmc` governor to `performance`.
- **A dead CSI lane** shows as alternating dark columns and CRC errors in `dmesg`. In UYVY, lanes D0 to D3 carry
  U, Y0, V, Y1, so one byte position is constant. Reseating the ribbon fixed it here.
- **Encoder load** in `/sys/class/devfreq` is always 100. `/proc/mpp_service/load` is right, once
  `load_interval` is set.

## Not tested yet

- Real tapes. Detection was tested with HDMI video, menus and a simulated tape; a VCR's own blue screen, static and
  pause picture may need the limits in `classify()` adjusted.
- Lip sync against a real picture.
- 1080p input.
- The C792's HDMI output: an LG PF1000U projector got no picture from it, cause unknown.

## Troubleshooting

    journalctl -u vhs-recorder -f                       # what the recorder is doing
    v4l2-ctl -d /dev/v4l-subdev2 --query-dv-timings     # what the HDMI input sees
    dmesg | grep -E 'tc35|cif|CSI2'                     # capture driver errors

To undo the hardware setup, restore `/boot/armbianEnv.txt.pre-vhs` and reboot. A kernel update can change the
drivers this relies on, so check that recording works after one.
