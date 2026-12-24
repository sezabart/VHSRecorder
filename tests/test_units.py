import os, random, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "device"))
from vhsrec import Detector, band, classify, clean_title, final_name
def s(**k): return dict(dict(y=90, std=45, u=128, v=128, flat=.2, diff=5, changed=.15), **k)
def rw(**k): return dict(dict(rmax=60, rmed=3, rrow=5, rband=4), **k)
class T(unittest.TestCase):
    def test_pictures(self):
        for want, x in {"playing": s(), "blue": s(y=40, std=2, u=210, v=110, flat=.99, diff=.6),
                        "black": s(y=17, std=1, flat=1, diff=.3), "snow": s(std=50, diff=55, changed=.8),
                        "still": s(diff=.1, changed=0),
                        "menu": s(y=108, std=35.5, u=126, v=128, diff=.56, changed=0)}.items():   # a real menu
            self.assertEqual(classify(x), want)
    def test_grey_but_detail_is_a_picture(self):
        self.assertEqual(classify(s(y=60, std=45, diff=.1, changed=0)), "still")   # a frozen scene
        self.assertEqual(classify(s(y=60, std=8, u=160, diff=.1, changed=0)), "still")   # tinted screen
        self.assertEqual(classify(s(y=60, std=8, diff=9, changed=.2)), "playing")   # moving grey
        self.assertEqual(classify(s(y=108, std=35, u=126, diff=.8, changed=.01)), "playing")   # menu, but lit up
    def test_scene_cut_does_not_interrupt(self):
        d = Detector()
        for i in range(50): d.add(i / 10, s(diff=60) if i % 20 == 0 else s())
        self.assertGreater(d.share(5, 4), .9)
    def test_needs_enough_samples(self):
        d = Detector(); d.add(0, s()); self.assertEqual(d.share(.1, 1), 0)
class Rewind(unittest.TestCase):
    def test_band_signature(self):
        self.assertTrue(band(rw()))
        self.assertFalse(band(rw(rmax=60, rmed=30, rband=9)))    # every row changed: snow, not a stripe
        self.assertFalse(band(rw(rmax=20)))                      # too faint to be a noise band
        self.assertFalse(band(rw(rband=1)))                      # one row is not a band
        self.assertFalse(band(s()))                              # old statistics without the rows
    def test_detector_needs_a_walking_band(self):
        d = Detector()
        for i in range(40):
            d.add(i / 10, s(**rw(rrow=i // 2)))                  # the stripe moves down the picture
        self.assertTrue(d.rewind(3.9))
        d = Detector()
        for i in range(40): d.add(i / 10, s(**rw(rrow=20)))      # a stripe that stays put
        self.assertFalse(d.rewind(3.9))
        d = Detector()
        for i in range(5): d.add(i / 10, s(**rw(rrow=i)))        # too brief
        self.assertFalse(d.rewind(.5))
    def test_rewind_stops_holding_after_a_minute(self):
        from vhsrec import Recorder, REWIND_S
        r = Recorder.__new__(Recorder); r.det, r.rew = Detector(), 0.0
        held = []
        for i in range(int((REWIND_S + 5) * 10)):
            t = i / 10
            r.det.add(t, s(**rw(rrow=i % 40)))                    # one unbroken rewind
            held.append((t, r.rewinding(t)))
        self.assertFalse(held[0][1])                              # needs a moment of evidence first
        self.assertTrue(dict(held)[5])                            # then it holds the start back
        self.assertFalse(held[-1][1])                             # but a misreading must never lose a tape
        r.det.clear()
        self.assertFalse(r.rewinding(REWIND_S + 6))               # and the hold is forgotten with it
class Names(unittest.TestCase):
    def test_names(self):
        n = "VHS_2026-12-15_15-04-12.mkv"
        self.assertEqual(final_name(n, "Božič 1994 (Žiga)"), "Božič 1994 (Žiga) 2026-12-15_15-04-12.mkv")
        self.assertEqual(final_name(n, " ../. "), n)
        for bad in ("../../etc/x", 'a<b>:"c|?*', "..hid", "a\\b\nc", "x" * 500):
            t = clean_title(bad)
            self.assertFalse(set(t) & set('/\\<>:"|?*\n')); self.assertFalse(t.startswith(".")); self.assertLessEqual(len(t), 60)
class Pause(unittest.TestCase):
    def test_pause_only_while_recording(self):
        import threading
        from vhsrec import Recorder
        r = Recorder.__new__(Recorder); r.lock = threading.RLock(); r.rec, r.told = None, []
        r.log = lambda m: None; r.tell = r.told.append
        self.assertEqual(r.pause(True), "not recording")
        r.rec = {"paused": False, "ending": False}
        self.assertIsNone(r.pause(True)); self.assertTrue(r.rec["paused"])
        r.pause(True); self.assertEqual(r.told, ["pause"])           # asking twice changes nothing
        r.pause(False); self.assertEqual(r.told, ["pause", "unpause"]); self.assertFalse(r.rec["paused"])
        r.rec["ending"] = True
        self.assertEqual(r.pause(True), "not recording")
unittest.main()
