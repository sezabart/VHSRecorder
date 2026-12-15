#!/usr/bin/env python3
"""Build the EDID shown to the HDMI source: 720p/576p/480p + 48 kHz stereo PCM."""
import sys

def dtd(clk_khz, ha, hb, hfp, hsw, va, vb, vfp, vsw, wmm, hmm, flags):
    return ((clk_khz // 10).to_bytes(2, "little") + bytes([
        ha & 255, hb & 255, (ha >> 8) << 4 | hb >> 8,
        va & 255, vb & 255, (va >> 8) << 4 | vb >> 8,
        hfp & 255, hsw & 255, (vfp & 15) << 4 | vsw & 15,
        (hfp >> 8) << 6 | (hsw >> 8) << 4 | (vfp >> 4) << 2 | vsw >> 4,
        wmm & 255, hmm & 255, (wmm >> 8) << 4 | hmm >> 8, 0, 0, flags]))

P720_50 = dtd(74250, 1280, 700, 440, 40, 720, 30, 5, 5, 708, 398, 0x1E)
P720_60 = dtd(74250, 1280, 370, 110, 40, 720, 30, 5, 5, 708, 398, 0x1E)
P576_50 = dtd(27000, 720, 144, 12, 64, 576, 49, 5, 5, 708, 398, 0x18)
csum = lambda b: b + bytes([-sum(b) & 255])

m = lambda s: (ord(s[0]) - 64) << 10 | (ord(s[1]) - 64) << 5 | ord(s[2]) - 64
base = bytes.fromhex("00ffffffffffff00") + m("VHS").to_bytes(2, "big") + bytes(
    [0x92, 0x07, 1, 0, 0, 0, 1, 36, 1, 3, 0x80, 71, 40, 120, 0x0A]) + bytes.fromhex(
    "ee91a3544c99260f5054") + bytes(3) + b"\x01\x01" * 8
base += P720_50 + P720_60
base += bytes([0, 0, 0, 0xFC, 0]) + b"VHS Recorder\n"
base += bytes([0, 0, 0, 0xFD, 0, 48, 62, 30, 46, 8, 0, 10, 32, 32, 32, 32, 32, 32])
base = csum(base + b"\x01")

video = [19 | 0x80, 4, 18, 17, 3, 2]                  # VICs, 720p50 native
blocks = bytes([2 << 5 | len(video)]) + bytes(video)
blocks += bytes([1 << 5 | 3, 0x09, 0x04, 0x01])       # LPCM 2ch 48 kHz 16 bit
blocks += bytes([4 << 5 | 3, 1, 0, 0])                # front L/R
blocks += bytes([3 << 5 | 5, 3, 0x0C, 0, 0x10, 0])    # HDMI VSDB
ext = bytes([2, 3, 4 + len(blocks), 0x71]) + blocks + P576_50
ext = csum(ext.ljust(127, b"\0"))
assert len(base) == len(ext) == 128, (len(base), len(ext))
sys.stdout.buffer.write(base + ext)
