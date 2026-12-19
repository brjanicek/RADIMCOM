"""Sending of the own decodes (community_out.py): only what the VFO heard itself, only when asked, only what is new."""
import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import adsb  # noqa: E402
import community_dec as cd  # noqa: E402
import community_out as co  # noqa: E402
import test_adsb as frames  # noqa: E402


class Adsb:
    own = None


class Buffer(unittest.TestCase):
    def setUp(self):
        self.a = Adsb()
        self.b = co.Buffer(self.a)

    def test_off(self):
        self.b.event("sonde", {"serial": "W1"})
        self.b.event("ism", {"model": "X"})
        self.assertIsNone(self.a.own)
        got = self.b.take(["sonde", "ism"])
        self.assertEqual(got, {"sonde": [], "ism": []})

    def test_taken_once(self):
        self.b.take(["adsb", "sonde", "ism"])
        now = co.time.time()
        self.a.own("4CA2D1", {"flight": "RYR1", "alt": 100}, {"lat": 48.0, "lon": 17.0}, -20.04, now)
        self.a.own("4CA2D1", {"gs": 400}, None, -21, now)
        self.b.event("sonde", {"serial": "W1", "type": "RS41", "frame": 1, "dist": 5, "freq_hz": 403e6})
        self.b.event("sonde", {"serial": "W2", "from_log": "x"})
        self.b.event("ism", {"model": "X", "dev_id": 3, "freq_hz": 868300000, "fields": {"temperature_C": 5}})
        self.b.event("ism", {"model": "X", "again": True})
        self.b.event("ism", {"model": "X", "raw": True})
        got = self.b.take(["adsb", "sonde", "ism"])
        a = got["adsb"][0]
        self.assertEqual((a["call"], a["alt_ft"], a["gs_kt"], a["n"], a["lat"], a["level"]), ("RYR1", 100, 400, 2, 48.0, -21))
        self.assertIn("seen_pos", a)
        self.assertEqual(got["sonde"][0][2], {"serial": "W1", "type": "RS41", "frame": 1, "freq_hz": 403e6})
        self.assertEqual(got["ism"][0][2], {"model": "X", "id": 3, "freq": 868.3, "temperature_C": 5})
        self.assertEqual(self.b.take(["adsb", "sonde", "ism"]), {"adsb": [], "sonde": [], "ism": []})

    def test_satellite(self):
        self.b.take(["ism"])
        self.b.event("ism", {"model": "X"})
        self.assertEqual(self.b.take(["ism"], sat=True), {"ism": []})


class Sender(unittest.TestCase):
    def setUp(self):
        self.s = co.Sender(lambda: [{"name": "A", "port": 1}], lambda: {"grid": "JN88WQ"}, lambda: "1.5")

    def test_only_new_and_form(self):
        sonde = {"serial": "W1", "type": "RS41", "freq_hz": 403e6, "alt": 100, "frame": 1}
        answers = [{"dev": "rtl", "sonde": [[1e9, 403e6, sonde]]}, {"dev": "rtl", "sonde": [[1e9 + 9, 403e6, dict(sonde, frame=2)]]},
                   {"dev": "rtl", "sonde": [[1e9 + 9, 403e6, dict(sonde, frame=2)]]}]
        out = []
        self.s.ask = lambda port, kinds: answers.pop(0)
        for _ in range(3):
            self.s.due["sonde"] = 0
            self.s.poll("Me-0001", "radimcom", ["sonde"], lambda t, p: out.append((t, co.json.loads(p))))
        self.assertEqual(out[0][0], "radimcom/v1/community/Me-0001/device/radimcom/dec/sonde")
        self.assertEqual((out[0][1]["vfo"], out[0][1]["dev"], out[0][1]["dec"]), ("A", "rtl", "sonde"))
        self.s.count(1500)
        self.assertEqual(self.s.hour(), (1, 1.5))
        self.assertEqual([m["data"] for _, m in out], [sonde, {"serial": "W1", "type": "RS41", "freq_hz": 403e6, "frame": 2}])

    def test_server_rates(self):
        self.s.server_config(b'{"rates": {"adsb_s": 1, "ism_repeat_s": 120}}')
        self.assertEqual((self.s.rates["adsb_s"], self.s.rates["ism_repeat_s"], self.s.rates["sonde_s"]), (5, 120, 5))
        self.s.server_config(b"junk")
        self.assertEqual(self.s.rates["adsb_s"], 10)


class Chain(unittest.TestCase):
    def test_radio_to_receiver(self):
        """Frames through the ADS-B decoder, sent, and accepted by another member's receiving side."""
        d = adsb.AdsbDecoder(lambda k, v: None, lambda i: None, station=lambda: (52.0, 4.4))
        buf = co.Buffer(d)
        buf.take(["adsb"])
        raw = frames.synth([frames.IDENT, frames.POS_EVEN, frames.POS_ODD, frames.VEL_GS] * 10, 2.4e6)
        dm = adsb.Demod(2.4e6)
        for i in range(0, len(raw), 2 * 65536):
            d._block(dm, adsb.MAG_LUT[raw[i:i + 2 * 65536].view(np.uint16)], co.time.time())
        s = co.Sender(lambda: [{"name": "A", "port": 1}], lambda: {"grid": "JN88WQ", "prec": "grid6"}, lambda: "1.5")
        s.ask = lambda port, kinds: co.json.loads(co.json.dumps(dict(dev="rtl", **buf.take(kinds))))
        out = []
        s.poll("Dano-1459", "radimcom", ["adsb"], lambda t, p: out.append((t, p)))
        other, got = cd.Decoded(), []

        class Client:
            def subscribe(self, *a):
                pass
        other.read("adsb", 0, Client())
        self.assertTrue(other.message(out[0][0], out[0][1].encode(), "Other-0001", Client()))
        ac = {a["icao"]: a for a in other.read("adsb", 0, Client())["msgs"][0]["data"]["ac"]}
        self.assertEqual((ac["4840D6"]["call"], ac["40621D"]["alt_ft"]), ("KLM1023", 38000))
        self.assertIn("lat", ac["40621D"])


if __name__ == "__main__":
    unittest.main()
