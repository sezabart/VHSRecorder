"""Plays a simulated tape through the real supervisor with stand-ins for the hardware programs."""
import json, os, subprocess, sys, tempfile, time, unittest, urllib.error, urllib.parse, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__)); DEV = os.path.join(HERE, "..", "device")
GRAB = '''#!/usr/bin/env python3
import json, os, sys, threading, time
H = 720; pct = float(sys.argv[2]) if len(sys.argv) > 2 else 0
rows = (int(pct * H / 100 + .5) + 1) & ~1
fifo = None; paused = False
def cmds():
    global fifo, paused
    for l in sys.stdin:
        if l.startswith("rec "):
            fifo = open(l[4:].strip(), "wb", buffering=0); say(event="rec_first", t=time.monotonic())
        elif l.strip() == "stop" and fifo: f, fifo = fifo, None; f.close(); say(event="rec_closed")
        elif l.strip() == "pause": paused = True
        elif l.strip() == "unpause": paused = False
        elif l.strip() == "quit":                     # a setting changed: go away, the supervisor restarts us
            say(event="exit", reason="restart requested"); os._exit(0)
def say(**k): print(json.dumps(k), flush=True)
threading.Thread(target=cmds, daemon=True).start()
say(event="start", width=1280, height=H, out_height=H - rows, crop=rows, fps=50, out_fps=25)
open(os.path.join(sys.argv[1], "preview.bmp"), "wb").write(b"BM" + bytes(120))
BLUE = dict(y=40, std=2, u=210, v=110, flat=.99, diff=.6, changed=0, rmax=0, rmed=0, rrow=0, rband=0)
PLAY = dict(y=90, std=45, u=128, v=128, flat=.2, diff=5, changed=.15, rmax=9, rmed=6, rrow=20, rband=0)
t0 = time.monotonic()
while True:
    t = time.monotonic() - t0
    # blue, a 2 s blip, blue, then a tape from 10 s to 26 s with a 4 s blank gap, then blue for good
    playing = %(windows)s
    say(event="stats", written=0, dropped=0, **(PLAY if playing else BLUE))
    if fifo and not paused: fifo.write(b"x" * 1000)
    time.sleep(.1)
'''
FF = '''#!/usr/bin/env python3
import os, sys
a = sys.argv
open(os.environ["VHS_FFLOG"], "a").write(" ".join(a) + "\\n")
out = open(a[-1], "wb")
with open(a[a.index("-i") + 1], "rb") as f:
    while d := f.read(1000): out.write(d)
'''
PIECES = GRAB % dict(windows="3 < t < 5 or 10 < t < 17 or 21 < t < 26")
ROLLING = GRAB % dict(windows="t > 1")


def build(t, grab):
    """Write the stand-ins and the tape name into t; return the environment for vhsrec.py."""
    for n, body in (("vhsgrab", grab), ("ffmpeg", FF), ("v4l2-ctl", "#!/bin/sh\n"), ("arecord", "#!/bin/sh\nsleep 99\n")):
        with open(f"{t}/{n}", "w") as f: f.write(body)
        os.chmod(f"{t}/{n}", 0o755)
    for n in ("vhsrec.py", "index.html", "edid.bin"):
        with open(f"{DEV}/{n}", "rb") as a, open(f"{t}/{n}", "wb") as b: b.write(a.read())
    with open(f"{t}/conf.json", "w") as f: json.dump({"idle_timeout": 10, "title": "Morje 1991", "crop": 5}, f)
    return dict(os.environ, PATH=f"{t}:{os.environ['PATH']}", VHS_RUN=f"{t}/run", VHS_DATA=f"{t}/data",
                VHS_CONF=f"{t}/conf.json", VHS_FFMPEG=f"{t}/ffmpeg", VHS_PORT="8099",
                VHS_FFLOG=f"{t}/ff.log")


class Tape(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory(); self.dir, self.p = self.t.name, None

    def tearDown(self):
        if self.p:
            self.p.terminate()
            try: print(self.p.communicate(timeout=20)[0])
            except subprocess.TimeoutExpired: self.p.kill(); print(self.p.communicate()[0])
        self.t.cleanup()

    def serve(self, grab):
        self.env = build(self.dir, grab)
        self.p = subprocess.Popen([sys.executable, f"{self.dir}/vhsrec.py"], env=self.env,
                                  stdout=subprocess.PIPE, text=True)

    def url(self, path=""): return f"http://127.0.0.1:{self.env['VHS_PORT']}{path}"

    def status(self):
        for _ in range(80):                                  # the server may still be starting
            try:
                with urllib.request.urlopen(self.url("/api/status"), timeout=5) as r: return json.load(r)
            except (urllib.error.URLError, ConnectionError): time.sleep(.25)
        raise AssertionError("the recorder never answered")

    def post(self, path, body=None):
        q = urllib.request.Request(self.url(path), data=json.dumps(body or {}).encode(),
                                   headers={"X-VHS": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(q) as r: return json.load(r)

    def test_tape(self):
        self.serve(PIECES)
        self.assertEqual(self.status()["settings"]["crop"], 5)
        time.sleep(9.5)
        self.assertEqual(os.listdir(f"{self.dir}/data/.partial"), [])       # the blip was thrown away
        time.sleep(10)
        s = self.status()
        self.assertTrue(s["recording"]["confirmed"]); self.assertEqual(s["files"], [])
        s = self.post("/api/pause", {"paused": True})                      # pause, then carry on
        self.assertTrue(s["recording"]["paused"]); self.assertEqual(s["message"], "Recording paused")
        time.sleep(1)
        s = self.post("/api/pause", {"paused": False})
        self.assertFalse(s["recording"]["paused"]); self.assertEqual(s["message"], "Recording resumed")
        time.sleep(21)
        s = self.status()
        self.assertIsNone(s["recording"]); self.assertEqual(len(s["files"]), 1)
        name = s["files"][0]["name"]
        self.assertTrue(name.startswith("Morje 1991 "))
        self.assertIn("tape stopped (blue)", s["message"]); self.assertEqual(s["settings"]["title"], "")
        with open(f"{self.dir}/ff.log") as f: cmd = f.read()
        self.assertIn("-s 1280x684", cmd)                                   # 5% of 720 rows trimmed
        self.assertIn("-aspect 1280:720", cmd)                              # still shown as 16:9
        self.assertIn("-r 25 ", cmd)                                        # 50 Hz kept as 25 fps
        self.assertIn("-g 50 ", cmd)                                        # two seconds at that rate
        self.assertIn("scale=320:-2", cmd)                                  # the thumbnail was made
        self.assertEqual(len([n for n in os.listdir(f"{self.dir}/data") if n.endswith(".jpg")]), 1)
        self.assertFalse([n for n in os.listdir(f"{self.dir}/data/.partial") if n.endswith(".bmp")])

        # a download has to be resumable: the browser asks with a range and keeps what it already has
        size = os.path.getsize(f"{self.dir}/data/{name}")
        with urllib.request.urlopen(urllib.request.Request(self.url("/files/" + urllib.parse.quote(name)), method="HEAD")) as r:
            self.assertEqual(int(r.headers["Content-Length"]), size)
            self.assertIn("ETag", r.headers); self.assertEqual(r.read(), b"")
        q = urllib.request.Request(self.url("/files/" + urllib.parse.quote(name)))
        q.add_header("Range", f"bytes={size - 5}-")
        with urllib.request.urlopen(q) as r:
            self.assertEqual(r.status, 206); self.assertEqual(r.read(), b"xxxxx")
            self.assertEqual(r.headers["Content-Range"], f"bytes {size - 5}-{size - 1}/{size}")

        self.post("/api/delete", {"name": name})                            # gone from the list...
        self.assertEqual(self.status()["files"], [])
        self.assertEqual(sorted(os.listdir(f"{self.dir}/data/.trash")),     # ...but kept in the trash
                         [name[:-4] + ".jpg", name])
        self.assertGreater(self.status()["trash"]["bytes"], 0)
        self.post("/api/trash")
        self.assertEqual(os.listdir(f"{self.dir}/data/.trash"), [])
        self.assertFalse(self.status()["trash"]["files"])

        self.post("/api/settings", {"crop": 6})                            # a new trim, nothing recording
        time.sleep(5)
        s = self.status()
        self.assertEqual(s["settings"]["crop"], 6)
        self.assertEqual(s["signal"]["out_height"], 676)                   # the capture came back with it

    def test_discard(self):
        self.serve(ROLLING)
        time.sleep(11)
        self.assertTrue(self.status()["recording"]["confirmed"])
        self.post("/api/settings", {"auto": False})                          # so it does not start again
        self.post("/api/discard")
        s = self.status()
        self.assertIsNone(s["recording"]); self.assertEqual(s["files"], [])
        self.assertEqual(os.listdir(f"{self.dir}/data/.partial"), [])
        self.assertIn("Discarded", s["message"])


unittest.main()
