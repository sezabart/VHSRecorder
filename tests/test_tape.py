"""Plays a simulated tape through the real supervisor with stand-ins for the hardware programs."""
import json, os, stat, subprocess, sys, tempfile, time, unittest, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__)); DEV = os.path.join(HERE, "..", "device")
GRAB = '''#!/usr/bin/env python3
import json, sys, threading, time
fifo = None
def cmds():
    global fifo
    for l in sys.stdin:
        if l.startswith("rec "):
            fifo = open(l[4:].strip(), "wb", buffering=0); say(event="rec_first", t=time.monotonic())
        elif l.strip() == "stop" and fifo: f, fifo = fifo, None; f.close(); say(event="rec_closed")
def say(**k): print(json.dumps(k), flush=True)
threading.Thread(target=cmds, daemon=True).start()
say(event="start", width=1280, height=720, fps=50)
BLUE = dict(y=40, std=2, u=210, v=110, flat=.99, diff=.6, changed=0); PLAY = dict(y=90, std=45, u=128, v=128, flat=.2, diff=5, changed=.15)
t0 = time.monotonic()
while True:
    t = time.monotonic() - t0
    # blue, a 2 s blip, blue, then a tape from 10 s to 26 s with a 4 s blank gap, then blue for good
    playing = 3 < t < 5 or 10 < t < 17 or 21 < t < 26
    say(event="stats", written=0, dropped=0, **(PLAY if playing else BLUE))
    if fifo: fifo.write(b"x" * 1000)
    time.sleep(.1)
'''
FF = '''#!/usr/bin/env python3
import sys
a = sys.argv; out = open(a[-1], "wb")
with open(a[a.index("-i") + 1], "rb") as f:
    while d := f.read(1000): out.write(d)
'''
class Tape(unittest.TestCase):
    def test_tape(self):
        with tempfile.TemporaryDirectory() as t:
            for n, body in (("vhsgrab", GRAB), ("ffmpeg", FF), ("v4l2-ctl", "#!/bin/sh\n"), ("arecord", "#!/bin/sh\nsleep 99\n")):
                with open(f"{t}/{n}", "w") as f: f.write(body)
                os.chmod(f"{t}/{n}", 0o755)
            for n in ("vhsrec.py", "index.html", "edid.bin"):
                with open(f"{DEV}/{n}", "rb") as a, open(f"{t}/{n}", "wb") as b: b.write(a.read())
            with open(f"{t}/conf.json", "w") as f: json.dump({"idle_timeout": 10, "title": "Morje 1991"}, f)
            env = dict(os.environ, PATH=f"{t}:{os.environ['PATH']}", VHS_RUN=f"{t}/run", VHS_DATA=f"{t}/data",
                       VHS_CONF=f"{t}/conf.json", VHS_FFMPEG=f"{t}/ffmpeg", VHS_PORT="8099")
            p = subprocess.Popen([sys.executable, f"{t}/vhsrec.py"], env=env, stdout=subprocess.PIPE, text=True)
            try:
                time.sleep(9.5)
                self.assertEqual(os.listdir(f"{t}/data/.partial"), [])            # the blip was thrown away
                time.sleep(10)
                with urllib.request.urlopen("http://127.0.0.1:8099/api/status") as r: s = json.load(r)
                self.assertTrue(s["recording"]["confirmed"]); self.assertEqual(s["files"], [])
                time.sleep(21)
                with urllib.request.urlopen("http://127.0.0.1:8099/api/status") as r: s = json.load(r)
                self.assertIsNone(s["recording"]); self.assertEqual(len(s["files"]), 1)
                self.assertTrue(s["files"][0]["name"].startswith("Morje 1991 "))
                self.assertIn("tape stopped (blue)", s["message"]); self.assertEqual(s["settings"]["title"], "")
            finally:
                p.terminate(); print(p.communicate()[0])
unittest.main()
