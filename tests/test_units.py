import os, random, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "device"))
from vhsrec import Detector, classify, clean_title, final_name
def s(**k): return dict(dict(y=90, std=45, u=128, v=128, flat=.2, diff=5, changed=.15), **k)
class T(unittest.TestCase):
    def test_pictures(self):
        for want, x in {"playing": s(), "blue": s(y=40, std=2, u=210, v=110, flat=.99, diff=.6),
                        "black": s(y=17, std=1, flat=1, diff=.3), "snow": s(std=50, diff=55, changed=.8),
                        "still": s(diff=.1, changed=0)}.items():
            self.assertEqual(classify(x), want)
    def test_scene_cut_does_not_interrupt(self):
        d = Detector()
        for i in range(50): d.add(i / 10, s(diff=60) if i % 20 == 0 else s())
        self.assertGreater(d.share(5, 4), .9)
    def test_needs_enough_samples(self):
        d = Detector(); d.add(0, s()); self.assertEqual(d.share(.1, 1), 0)
class Names(unittest.TestCase):
    def test_names(self):
        n = "VHS_2026-12-15_15-04-12.mkv"
        self.assertEqual(final_name(n, "Božič 1994 (Žiga)"), "Božič 1994 (Žiga) 2026-12-15_15-04-12.mkv")
        self.assertEqual(final_name(n, " ../. "), n)
        for bad in ("../../etc/x", 'a<b>:"c|?*', "..hid", "a\\b\nc", "x" * 500):
            t = clean_title(bad)
            self.assertFalse(set(t) & set('/\\<>:"|?*\n')); self.assertFalse(t.startswith(".")); self.assertLessEqual(len(t), 60)
unittest.main()
