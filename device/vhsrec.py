#!/usr/bin/env python3
"""VHS recorder: supervises vhsgrab, detects a playing tape, records it, serves the web page."""
import array, collections, email.utils, glob, math, json, os, re, shutil, signal, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
RUN = os.environ.get("VHS_RUN", "/run/vhs")
DATA = os.environ.get("VHS_DATA", "/srv/vhs")
CONF = os.environ.get("VHS_CONF", "/var/lib/vhs/settings.json")
FFMPEG = os.environ.get("VHS_FFMPEG", "/usr/lib/jellyfin-ffmpeg/ffmpeg")
PORT = int(os.environ.get("VHS_PORT", "80"))
PARTIAL = os.path.join(DATA, ".partial")
TRASH = os.path.join(DATA, ".trash")
EDID = os.path.join(HERE, "edid.bin")
CONFIRM_S = 5            # a new recording is thrown away unless motion lasts this long
MIN_FREE = 3 * 2**30
THUMB = 320              # width of the picture shown next to a recording
HOT_C = 80               # the board throttles about here, and then frames are dropped
REWIND_S = 60            # stop believing a rewind after this long; never lose a tape to a misreading
DEFAULTS = {"auto": True, "idle_timeout": 45, "bitrate": 8, "audio": True, "title": "", "crop": 0}
LIMITS = {"idle_timeout": (10, 900), "bitrate": (2, 20), "crop": (0, 15)}


def clean_title(s):
    """Reduce a typed tape name to what is safe in a filename on Linux and Windows."""
    s = re.sub(r"[^\w .,()&'+-]", " ", s)
    return re.sub(r"\s+", " ", s).strip(" .")[:60].strip(" .")


def final_name(name, title):
    """VHS_<time>.mkv becomes '<title> <time>.mkv' when the tape has a name."""
    title = clean_title(title)
    return f"{title} {name.removeprefix('VHS_')}" if title else name


def classify(s):
    """Name what one vhsgrab statistics sample shows."""
    if s["flat"] > 0.93:                                  # nearly one brightness everywhere
        if s["u"] > 150 and s["v"] < 135: return "blue"
        return "black" if s["y"] < 40 else "blank"
    if s["std"] > 12 and s["diff"] / s["std"] > 0.8:      # unrelated to the frame before
        return "snow"
    if s["diff"] < 0.35 and s["changed"] < 0.002:
        return "still"
    # A VCR's own menu or stop screen: no colour to speak of, and nothing in the picture moves - the
    # change is only noise. Measured on a real menu: u 126, v 128, std 35 (text), diff 0.56, changed 0.000.
    if abs(s["u"] - 128) < 10 and abs(s["v"] - 128) < 10 \
            and s["diff"] < 1.2 and s["changed"] < 0.002:
        return "menu"
    return "playing"


def band(s):
    """A full-width stripe of noise, as a VCR makes while rewinding or searching."""
    return s.get("rband", 0) >= 2 and s.get("rmax", 0) > 25 and s.get("rmax", 0) > 6 * s.get("rmed", 0)


class Detector:
    """Turns samples (about 10/s) into a steady 'is a tape playing' answer."""
    def __init__(self):
        self.h, self.noise = collections.deque(maxlen=400), collections.deque(maxlen=400)
    def add(self, t, s):
        self.h.append((t, classify(s)))
        if band(s): self.noise.append((t, s.get("rrow", 0)))
    def clear(self): self.h.clear(); self.noise.clear()
    def share(self, now, span):
        w = [k for t, k in self.h if t > now - span]
        return sum(k == "playing" for k in w) / len(w) if len(w) >= span * 5 else 0.0
    def label(self, now):
        w = [k for t, k in self.h if t > now - 1]
        return collections.Counter(w).most_common(1)[0][0] if w else "no signal"
    def rewind(self, now, span=3):
        """A tape being rewound or searched: a noise band that persists and walks down the picture."""
        w = [r for t, r in self.noise if t > now - span]
        return len(w) >= span * 4 and max(w) - min(w) >= 8


class Load:
    """CPU, GPU and video encoder use in percent, sampled every 2 s."""
    def __init__(self): self.now = {"cpu": None, "gpu": None, "encoder": None}

    @staticmethod
    def find(path, pattern):
        try:
            with open(path) as f: m = re.search(pattern, f.read())
            return float(m[1]) if m else None
        except OSError: return None

    def run(self):
        old = None
        while True:
            with open("/proc/stat") as f: v = [int(x) for x in f.readline().split()[1:9]]
            total, idle = sum(v), v[3] + v[4]
            if old and total > old[0]: self.now["cpu"] = round(100 * (1 - (idle - old[1]) / (total - old[0])), 1)
            old = total, idle
            self.now["gpu"] = self.find("/sys/class/devfreq/fde60000.gpu/load", r"^(\d+)@")
            self.now["encoder"] = self.find("/proc/mpp_service/load", r"rkvenc\s.*utilization:\s*([\d.]+)%")
            time.sleep(2)


class Audio:
    """Keeps the last seconds of HDMI sound, so a recording can start on the exact sample of its first frame."""
    CHUNK = 960 * 4                                       # 20 ms of 16 bit stereo at 48 kHz
    def __init__(self):
        self.cv = threading.Condition()
        self.buf = collections.deque(maxlen=250)          # (index of first sample, bytes)
        self.n, self.t0, self.offs = 0, 0.0, collections.deque(maxlen=500)
        self.rate, self.peak, self.ok = 48000, 0.0, False

    def run(self):
        while True:
            p = subprocess.Popen(["arecord", "-q", "-D", "hw:hdmiin", "-t", "raw", "-f", "S16_LE", "-r", "48000", "-c", "2",
                                  "--period-time=20000", "--buffer-time=400000"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            with self.cv: self.buf.clear(); self.offs.clear(); self.n = 0
            start, data = None, b""
            while d := p.stdout.read(self.CHUNK - len(data)):
                data += d
                if len(data) < self.CHUNK: continue
                now = time.monotonic(); s = array.array("h", data); pk = max(max(s), -min(s)) / 32768
                with self.cv:
                    self.buf.append((self.n, data)); self.n += len(data) // 4; data = b""
                    if start is None: start = (now, self.n)
                    elif now - start[0] > 5:              # the source sets the clock: 48, 44.1 or 32 kHz
                        got = (self.n - start[1]) / (now - start[0])
                        self.rate = min((48000, 44100, 32000), key=lambda r: abs(r - got))
                        if now - start[0] > 20: start = (now, self.n)
                    self.offs.append(now - self.n / self.rate)     # least-delayed arrival is the best clock
                    self.peak = max(pk, self.peak * 0.93); self.ok = True
                    self.cv.notify_all()
            p.wait(); self.ok, self.peak = False, 0.0
            time.sleep(2)

    def db(self): return round(20 * math.log10(max(self.peak, 1e-5)), 1) if self.ok else None

    def feed(self, fifo, rec, first):
        """Write sound to ffmpeg from the moment of the first video frame until the recording ends."""
        try:
            with open(fifo, "wb", buffering=0) as f:
                if not first.wait(15): return
                with self.cv: pos = max(0, round((rec["first"] - min(self.offs)) * self.rate)) if self.offs else 0
                while not rec.get("ending"):
                    with self.cv:
                        if rec.get("paused"):                 # do not put the paused minutes into the file
                            if self.buf: pos = max(pos, self.buf[-1][0] + len(self.buf[-1][1]) // 4)
                            self.cv.wait(0.2)
                            continue
                        if not self.buf or self.buf[-1][0] + len(self.buf[-1][1]) // 4 <= pos: self.cv.wait(0.5)
                        todo = [(i, d) for i, d in self.buf if i + len(d) // 4 > pos]
                    for i, d in todo:
                        if i > pos: f.write(bytes(4 * (i - pos))); pos = i
                        f.write(d[4 * (pos - i):]); pos = i + len(d) // 4
        except OSError: pass


class Recorder:
    def __init__(self):
        self.lock = threading.RLock()
        self.cfg = dict(DEFAULTS)
        try:
            with open(CONF) as f: self.cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
        except (OSError, ValueError): pass
        self.det, self.grab, self.sig, self.stats = Detector(), None, None, {}
        self.rec = None                   # dict while recording
        self.hold = False                 # after a manual stop, wait for the tape to stop too
        self.cool = self.last_frame = 0.0
        self.rew, self.crop_run = 0.0, None    # last rewind seen; trim the capture program is running with
        self.rate, self.msg, self.quit = 0.0, "", False
        self.closed, self.first, self.audio = threading.Event(), threading.Event(), Audio()
        self.load = Load()
        for d in (DATA, PARTIAL, TRASH, RUN): os.makedirs(d, exist_ok=True)
        for p in glob.glob(PARTIAL + "/*.mkv"):           # left by a crash or power cut
            if os.path.getsize(p) > 10 * 2**20:
                os.rename(p, os.path.join(DATA, final_name(os.path.basename(p), self.cfg["title"])[:-4] + "_recovered.mkv"))
            else: os.unlink(p)

    def log(self, m):
        self.msg = m; print(m, flush=True)

    # ---- the recordings on the card -------------------------------------
    @staticmethod
    def drop_shot(shot):
        if shot:
            try: os.unlink(shot)
            except OSError: pass

    def thumbnail(self, shot, jpg):
        """Shrink the picture kept at the start of a recording, then throw the big one away."""
        if shot:
            try:
                subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", shot,
                                "-frames:v", "1", "-vf", f"scale={THUMB}:-2", "-q:v", "4", jpg],
                               timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired): pass
            self.drop_shot(shot)

    def delete(self, name):
        """Move a finished recording and its picture to the trash, where it can still be recovered."""
        r = self.rec
        if r and name == final_name(r["name"], self.cfg["title"]): return "that recording is still running"
        if not re.fullmatch(r"[^/\\\0.][^/\\\0]*\.mkv", name) or not os.path.isfile(os.path.join(DATA, name)):
            return "no such recording"
        dst, n = os.path.join(TRASH, name), 2
        while os.path.exists(dst):
            dst = os.path.join(TRASH, f"{name[:-4]} ({n}).mkv"); n += 1
        os.rename(os.path.join(DATA, name), dst)
        jpg = os.path.join(DATA, name[:-4] + ".jpg")
        if os.path.exists(jpg): os.rename(jpg, dst[:-4] + ".jpg")
        self.log(f"Deleted {name}")

    def empty_trash(self):
        n = 0
        for p in glob.glob(TRASH + "/*"):
            try: os.unlink(p); n += 1
            except OSError: pass
        self.log(f"Emptied the trash ({n} files)")

    def set(self, new):
        with self.lock:
            for k in ("auto", "audio"):
                if isinstance(new.get(k), bool): self.cfg[k] = new[k]
            if isinstance(new.get("title"), str): self.cfg["title"] = new["title"][:100]
            for k, (lo, hi) in LIMITS.items():
                if isinstance(new.get(k), (int, float)): self.cfg[k] = min(hi, max(lo, int(new[k])))
            with open(CONF + ".tmp", "w") as f: json.dump(self.cfg, f)
            os.replace(CONF + ".tmp", CONF)

    # ---- capture -------------------------------------------------------
    @staticmethod
    def bridge():
        for p in glob.glob("/sys/class/video4linux/v4l-subdev*/name"):
            with open(p) as f:
                if "tc35874" in f.read(): return "/dev/" + p.split("/")[-2]

    def replug(self):
        """Load our EDID with a hotplug pulse, so the source picks a mode again."""
        d = self.bridge()
        if not d: return self.log("HDMI capture chip not found - check the ribbon cable")
        q = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["v4l2-ctl", "-d", d, "--clear-edid", "pad=0"], **q)
        time.sleep(3)
        subprocess.run(["v4l2-ctl", "-d", d, "--set-edid", f"pad=0,file={EDID},format=raw"], **q)

    def has_edid(self):
        r = subprocess.run(["v4l2-ctl", "-d", self.bridge() or "", "--get-edid", "pad=0,format=raw"], capture_output=True)
        with open(EDID, "rb") as f: return f.read() in r.stdout

    def capture_loop(self):
        if not self.has_edid(): self.replug()             # a replug can upset the source, so only if needed
        last_plug = time.monotonic()
        while not self.quit:
            p = subprocess.Popen([os.path.join(HERE, "vhsgrab"), RUN, str(self.cfg["crop"])],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
            self.grab, self.crop_run = p, str(self.cfg["crop"])
            why = "capture program ended"
            for line in p.stdout:
                try: e = json.loads(line)
                except ValueError: continue
                k = e.get("event"); now = time.monotonic()
                if k == "stats":
                    self.last_frame = now; self.stats = e; self.det.add(now, e)
                elif k == "rate": self.rate = e["fps"]
                elif k == "start":
                    self.sig = e
                    trim = "" if e.get("out_height", e["height"]) == e["height"] else \
                        f", trimmed to {e['width']}x{e['out_height']}"
                    rate = "" if e.get("out_fps", e["fps"]) == e["fps"] else \
                        f", keeping {e['out_fps']:g} of them"
                    self.log(f"Signal {e['width']}x{e['height']} at {e['fps']:g} fps{trim}{rate}")
                elif k == "rec_closed": self.closed.set()
                elif k == "rec_first" and self.rec: self.rec["first"] = e["t"]; self.first.set()
                elif k == "rec_error" and self.rec: self.rec["error"] = "encoder stopped unexpectedly"
                elif k == "exit": why = e["reason"]
            p.wait()
            had, self.sig, self.rate = self.sig, None, 0.0
            self.det.clear(); self.rew = 0.0; self.closed.set()
            if had and why != "restart requested":
                self.log("Capture restarted: " + why); last_plug = time.monotonic()
            elif had: last_plug = time.monotonic()
            elif why not in ("no signal", "signal unstable"): self.log("Capture: " + why)
            elif time.monotonic() - last_plug > 90:
                self.replug(); last_plug = time.monotonic()
            if not self.quit: time.sleep(1.5)

    def tell(self, cmd):
        try: self.grab.stdin.write(cmd + "\n"); self.grab.stdin.flush()
        except (OSError, ValueError, AttributeError): pass

    # ---- recording -----------------------------------------------------
    def can_record(self):
        if not os.access(FFMPEG, os.X_OK): return "encoder (FFmpeg) is not installed"
        if not self.sig: return "no HDMI signal"
        if shutil.disk_usage(DATA).free < MIN_FREE: return "the card is full"

    def start(self, manual):
        with self.lock:
            if self.rec: return "already recording"
            err = self.can_record()
            if err: return err
            fifo = os.path.join(RUN, "video.fifo")
            if os.path.exists(fifo): os.unlink(fifo)
            os.mkfifo(fifo, 0o600)
            name = time.strftime("VHS_%Y-%m-%d_%H-%M-%S.mkv"); path = os.path.join(PARTIAL, name)
            s, br = self.sig, self.cfg["bitrate"]
            ofps = s.get("out_fps", s["fps"])              # frames we actually get, not the 50/60 Hz carrier
            shot = os.path.join(PARTIAL, name[:-4] + ".bmp")      # picture as it was when we decided
            try: shutil.copyfile(os.path.join(RUN, "preview.bmp"), shot)
            except OSError: shot = None
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
                   "-f", "rawvideo", "-pix_fmt", "nv12", "-s", f"{s['width']}x{s.get('out_height', s['height'])}",
                   "-r", f"{ofps:g}", "-probesize", "32", "-analyzeduration", "0", "-i", fifo]
            afifo = None
            if self.cfg["audio"] and self.audio.ok:
                afifo = os.path.join(RUN, "audio.fifo")
                if os.path.exists(afifo): os.unlink(afifo)
                os.mkfifo(afifo, 0o600)
                cmd += ["-f", "s16le", "-ar", str(self.audio.rate), "-ch_layout", "stereo", "-probesize", "32",
                        "-analyzeduration", "0", "-i", afifo, "-c:a", "aac", "-b:a", "192k"]
            # -aspect keeps the picture's shape after the trim: 1280x684 still shows as 16:9
            cmd += ["-c:v", "h264_rkmpp", "-rc_mode", "VBR", "-b:v", f"{br}M", "-maxrate", f"{br * 3 // 2}M",
                    "-aspect", f"{s['width']}:{s['height']}", "-g", f"{ofps * 2:g}",
                    "-color_range", "tv", "-colorspace", "smpte170m", path]
            self.closed.clear(); self.first.clear()
            self.rec = {"name": name, "path": path, "manual": manual, "confirmed": manual, "error": None,
                        "paused": False, "t0": time.monotonic(), "active": time.monotonic(), "fps": ofps,
                        "shot": shot, "ff": subprocess.Popen(cmd)}
            self.rec["audio"] = bool(afifo)
            if afifo: threading.Thread(target=self.audio.feed, args=(afifo, self.rec, self.first), daemon=True).start()
            self.tell("rec " + fifo)
            if manual: self.log("Recording started by hand")

    def pause(self, on=True):
        """Leave both picture and sound out of the file until resumed; the file carries on when it is."""
        with self.lock:
            r = self.rec
            if not r or r.get("ending"): return "not recording"
            if r["paused"] != on:
                r["paused"] = on
                self.tell("pause" if on else "unpause")
                self.log("Recording paused" if on else "Recording resumed")

    def stop(self, why, keep=True, tape_done=False):
        with self.lock:
            r = self.rec
            if not r or r.get("ending"): return
            r["ending"] = True
        self.tell("stop"); self.closed.wait(15)
        for act in (None, signal.SIGINT, signal.SIGKILL):
            if act: r["ff"].send_signal(act)
            try: r["ff"].wait(20); break
            except subprocess.TimeoutExpired: pass
        with self.lock:
            jpg = None
            if os.path.exists(r["path"]):
                if keep and os.path.getsize(r["path"]): 
                    r["name"] = final_name(r["name"], self.cfg["title"])
                    os.rename(r["path"], os.path.join(DATA, r["name"]))
                    jpg = os.path.join(DATA, r["name"][:-4] + ".jpg")
                else: os.unlink(r["path"])
            self.rec = None; self.cool = time.monotonic() + 2
            if keep: self.log(f"Saved {r['name']}: {why}")
            elif why: self.log(f"Discarded recording: {why}")
            # the name belongs to one tape; keep it if only the signal or recorder was interrupted
            if keep and tape_done: self.set({"title": ""})
        if jpg: self.thumbnail(r.get("shot"), jpg)      # outside the lock: it waits for ffmpeg
        else: self.drop_shot(r.get("shot"))

    def control_loop(self):
        while not self.quit:
            time.sleep(0.2)
            now, r = time.monotonic(), self.rec
            if self.hold and self.sig and self.det.share(now, 5) < 0.1 and self.det.h: self.hold = False
            if not r:
                if self.grab and self.grab.poll() is None and str(self.cfg["crop"]) != self.crop_run:
                    self.tell("quit")                 # a new trim is applied by restarting the capture
                elif self.cfg["auto"] and not self.hold and now > self.cool and self.sig \
                        and self.det.share(now, 1) > 0.8 and not self.rewinding(now) and not self.can_record():
                    self.start(False)
                continue
            if self.det.share(now, 2) > 0.4: r["active"] = now
            age = now - r["t0"]
            if r["error"] or r["ff"].poll() is not None: self.stop(r["error"] or "encoder stopped", r["confirmed"])
            elif not self.sig: self.stop("HDMI signal lost", r["confirmed"])
            elif shutil.disk_usage(DATA).free < MIN_FREE: self.stop("card almost full")
            elif not r["confirmed"]:
                if age >= CONFIRM_S:
                    if self.det.share(now, CONFIRM_S) > 0.7:
                        r["confirmed"] = True; self.log("Tape is playing, recording")
                    else: self.stop("", keep=False)
            elif not r["manual"] and now - r["active"] > self.cfg["idle_timeout"]:
                self.stop(f"tape stopped ({self.det.label(now)})", tape_done=True)

    def rewinding(self, now):
        """Hold back an automatic start while the picture is a tape being rewound or searched.
        After REWIND_S of unbroken noise band we assume we are wrong and record anyway, so a
        misreading can never lose a tape - it can only put a minute of rewind at the start of a file."""
        if self.det.rewind(now):
            self.rew = self.rew or now
            return now - self.rew < REWIND_S
        self.rew = 0.0
        return False

    # ---- status --------------------------------------------------------
    def status(self):
        now, r, du = time.monotonic(), self.rec, shutil.disk_usage(DATA)
        files, trash = [], {"files": 0, "bytes": 0}
        for p in glob.glob(DATA + "/*.mkv"):
            try: st = os.stat(p)
            except OSError: continue
            files.append({"name": os.path.basename(p), "size": st.st_size, "mtime": st.st_mtime,
                          "thumb": os.path.exists(p[:-4] + ".jpg")})
        for p in glob.glob(TRASH + "/*"):
            try: st = os.stat(p)
            except OSError: continue
            trash["files"] += 1; trash["bytes"] += st.st_size
        try:
            with open("/sys/class/thermal/thermal_zone0/temp") as f: temp = int(f.read()) / 1000
        except OSError: temp = None
        return {"signal": self.sig, "fps": self.rate, "picture": self.det.label(now) if self.sig else "no signal",
                "rewind": bool(self.sig) and self.det.rewind(now), "trash": trash,
                "stats": self.stats if self.sig else {}, "message": self.msg, "settings": self.cfg, "hold": self.hold,
                "problem": self.can_record() if self.sig else None, "temp": temp,
                "hot": temp is not None and temp >= HOT_C, "load": self.load.now,
                "audio": {"db": self.audio.db(), "rate": self.audio.rate},
                "recording": r and {"name": final_name(r["name"], self.cfg["title"]), "seconds": now - r["t0"], "confirmed": r["confirmed"],
                                    "paused": r["paused"],
                                    "manual": r["manual"], "idle": now - r["active"], "dropped": self.stats.get("dropped", 0),
                                    "size": os.path.getsize(r["path"]) if os.path.exists(r["path"]) else 0},
                "free": du.free, "total": du.total, "hours_left": max(0, du.free - MIN_FREE) / (self.cfg["bitrate"] * 125000) / 3600,
                "files": sorted(files, key=lambda f: -f["mtime"])}


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    R = None
    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes): body = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)

    def do_HEAD(self): self.do_GET()

    def do_GET(self):
        p = self.path.split("?")[0]
        try:
            if p == "/":
                with open(os.path.join(HERE, "index.html"), "rb") as f: self.send(200, f.read(), "text/html; charset=utf-8")
            elif p == "/api/status": self.send(200, self.R.status())
            elif p == "/preview.bmp" and self.R.sig:
                with open(os.path.join(RUN, "preview.bmp"), "rb") as f: self.send(200, f.read(), "image/bmp")
            elif p.startswith("/files/"): self.file(unquote(p[7:]))
            elif p.startswith("/thumbs/"): self.thumb(unquote(p[8:]))
            else: self.send(404, {"error": "not found"})
        except FileNotFoundError: self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError): self.close_connection = True

    def file(self, name):
        """Send a recording, in pieces if asked, with the validators a browser needs to resume one."""
        if not re.fullmatch(r"[^/\\\0.][^/\\\0]*\.mkv", name): return self.send(404, {"error": "not found"})
        with open(os.path.join(DATA, name), "rb") as f:
            st = os.fstat(f.fileno()); size = st.st_size
            etag = f'"{st.st_mtime_ns:x}-{size:x}"'
            lastmod = email.utils.formatdate(st.st_mtime, usegmt=True)
            a, b, code = 0, size - 1, 200
            m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
            # If-Range: only continue a download if the file is still the one the browser started on
            if m and self.headers.get("If-Range", etag) in (etag, lastmod):
                a, b, code = int(m[1]), min(b, int(m[2] or b)), 206
            if a > b: return self.send(416, {"error": "bad range"})
            self.send_response(code); self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Length", str(b - a + 1)); self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag); self.send_header("Last-Modified", lastmod)
            if code == 206: self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
            self.end_headers()
            if self.command == "HEAD": return
            f.seek(a); left = b - a + 1
            while left and (d := f.read(min(left, 1 << 18))): self.wfile.write(d); left -= len(d)

    def thumb(self, name):
        if not re.fullmatch(r"[^/\\\0.][^/\\\0]*\.jpg", name): return self.send(404, {"error": "not found"})
        with open(os.path.join(DATA, name), "rb") as f: self.send(200, f.read(), "image/jpeg")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(n, 4096))
        if self.headers.get("X-VHS") != "1": return self.send(403, {"error": "forbidden"})   # blocks other sites
        R, err = self.R, None
        if self.path == "/api/start": R.hold = False; err = R.start(True)
        elif self.path == "/api/stop": R.hold = True; R.stop("stopped by hand", tape_done=True)
        elif self.path == "/api/settings":
            try: R.set(json.loads(body))
            except (ValueError, AttributeError): err = "bad settings"
        elif self.path == "/api/discard": R.stop("discarded by hand", keep=False)
        elif self.path == "/api/pause":
            try: err = R.pause(bool(json.loads(body).get("paused", True)))
            except (ValueError, AttributeError): err = "bad request"
        elif self.path == "/api/trash": R.empty_trash()
        elif self.path == "/api/delete":
            try: err = R.delete(str(json.loads(body).get("name", "")))
            except (ValueError, AttributeError): err = "bad request"
        else: return self.send(404, {"error": "not found"})
        self.send(409 if err else 200, {"error": err} if err else R.status())


def main():
    R = Web.R = Recorder()
    def bye(*_): raise SystemExit
    signal.signal(signal.SIGTERM, bye)
    for f in (R.capture_loop, R.control_loop, R.audio.run, R.load.run): threading.Thread(target=f, daemon=True).start()
    srv = ThreadingHTTPServer(("", PORT), Web); srv.daemon_threads = True
    try: srv.serve_forever()
    finally:
        r = R.rec; R.stop("recorder shut down", keep=bool(r and r["confirmed"])); R.quit = True
        if R.grab: R.grab.terminate()


if __name__ == "__main__": main()
