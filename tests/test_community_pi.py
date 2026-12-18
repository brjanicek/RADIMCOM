"""Community mode of the rtltcp-manager (rpi/community_pi.py): off by default, the envelope of a message, the precision of the
place, only radimcom/v1/<decoder>/<userid> topics (never the LAN branch radimcom/v1/lan/...), the command whitelist."""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "rpi"))
import community_pi as cp  # noqa: E402


class FakeMgr:
    def __init__(self):
        self.lock = threading.RLock()
        self.state = [{"serial": "S1", "server": "adsb", "running": True}, {"serial": "S2", "server": "rtl433", "running": True},
                      {"serial": "S3", "server": "rtl_tcp", "running": True}]
        self.profiles, self.calls = {}, []

    def run_dongle(self, s, a):
        self.calls.append(("run", s, a))
        return 200, {"ok": True}

    def set_server(self, s, k):
        self.calls.append(("server", s, k))
        return 200, {"ok": True}

    def restart_dongle(self, s):
        self.calls.append(("restart", s))
        return 200, {}

    def set_profile(self, s, p):
        self.calls.append(("profile", s, p))
        self.profiles[s] = p
        return 200, {"ok": True}


def settings(**kw):
    return dict({"on": True, "server": "broker.example", "userid": "Dano-1459", "grid6": "JN88WQ", "prec": "grid6",
                 "decoders": ["adsb", "ism", "sonde"], "ctl_enabled": True}, **kw)


def command(com, verb, payload):
    com.q.clear()
    com.command(verb, json.dumps(payload).encode() if not isinstance(payload, bytes) else payload)
    return json.loads(com.q[-1][1])


class CommunityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        patch = mock.patch.object(cp, "COMMUNITY_FILE", str(self.tmp_path / "community.json"))
        patch.start()
        self.addCleanup(patch.stop)
        self.com = cp.Community(FakeMgr(), "1.5.2", lambda: "SDR PI.3", {"ISM_PRESETS": {"433.92": (433920000, False), "868.3": (868300000, True)}})
        self.com.mgr_log = lambda m: None

    def test_off_by_default_and_hooks_do_nothing(self):
        com = self.com
        assert com.cfg["on"] is False and com.cfg["decoders"] == [] and com.cfg["ctl_enabled"] is False
        com.ism("S2", {"model": "X"})
        com.sonde("S3", {"serial": "A"})
        assert not com.active and len(com.q) == 0
        assert com.public()["has_password"] is False

    def test_settings_are_checked(self):
        com = self.com
        assert com.set({"on": True, "server": "b", "userid": "Dano-1459"})[0] == 400          # no place
        assert com.set(settings(decoders=["cw"]))[0] == 400                                     # only adsb / ism / sonde
        assert com.set(settings(userid="a/b"))[0] == 400
        assert com.set(settings(prec="exact", grid6="XX"))[0] == 400
        code, res = com.set(settings(password="secret"))
        assert code == 200 and res["community"]["password"] == "" and res["community"]["has_password"] is True
        assert (os.stat(cp.COMMUNITY_FILE).st_mode & 0o777) in (0o600, 0o666)              # 0o666: Windows has no modes
        assert com.set({"password": ""})[0] == 200 and com.cfg["password"] == "secret"           # empty keeps it

    def test_place_precision(self):
        com = self.com
        com.set(settings(prec="grid6"))
        assert com.loc() == {"lat": 48.688, "lon": 17.875, "grid": "JN88WQ", "prec": "grid6"}
        com.set(settings(prec="grid4"))
        assert com.loc()["grid"] == "JN88" and com.loc()["prec"] == "grid4"
        com.set(settings(prec="hidden"))
        assert com.loc() == {"prec": "hidden"}
        com.set(settings(prec="exact", loc={"lat": 48.10412, "lon": 17.11234}))
        assert com.loc() == {"lat": 48.1041, "lon": 17.1123, "grid": "JN88WQ", "prec": "exact"}

    def test_envelope_and_station_fields(self):
        com = self.com
        com.set(settings())
        e = com.envelope("sonde", "S3", 403000000, {"serial": "W1", "dist_km": 3, "az": 10})
        assert e["v"] == 1 and e["uid"] == "Dano-1459" and e["dec"] == "sonde" and e["dev"] == "rtl_tcp" and e["freq_hz"] == 403000000
        assert e["vfo"] == "SDR_PI_3.S3" and e["sw"] == "rtltcp 1.5.2" and len(e["id"]) == 36 and e["ts"].endswith("Z")
        assert e["data"] == {"serial": "W1"}                       # dist / az would tell the place
        com.set(settings(prec="exact", loc={"lat": 1.0, "lon": 2.0}))
        assert com.envelope("ism", "S2", None, {"dist_km": 3})["data"] == {"dist_km": 3}

    def test_hooks_throttle_and_topics(self):
        com = self.com
        com.set(settings())
        com.active = True
        com.ism("S2", {"model": "A", "id": 1, "freq": 433.92, "rssi": -5})
        com.ism("S2", {"model": "A", "id": 1, "freq": 433.92, "rssi": -9})        # the same packet again within a minute
        com.sonde("S3", {"serial": "W1", "freq_hz": 403000000})
        com.sonde("S3", {"serial": "W1", "freq_hz": 403000000})                     # within 5 s
        topics = [q[0] for q in com.q]
        assert topics == ["radimcom/v1/ism/Dano-1459", "radimcom/v1/sonde/Dano-1459"]
        assert json.loads(com.q[0][1])["freq_hz"] == 433920000
        com.set(settings(decoders=["adsb"]))
        com.active = True
        com.q.clear()
        com.ism("S2", {"model": "B"})
        assert len(com.q) == 0                                      # not enabled

    def test_only_community_topics_are_sent(self):
        com = self.com
        class Sock:
            sent = []

            def sendall(self, b):
                self.sent.append(b)
        for bad in ("radimcom/v1/lan/rtltcp/MYPI/status", "radimcom/rtltcp/MYPI/status", "homeassistant/x/config", "radimcom/v1x/a"):
            with self.assertRaises(ValueError):
                com._publish(Sock(), bad, "x", 0, False)
        assert not Sock.sent
        com._publish(Sock(), "radimcom/v1/adsb/u", "x", 0, False)
        com._publish(Sock(), "radimcom/v1/ctl/u/h/ack", "x", 0, False)
        assert len(Sock.sent) == 2

    def test_commands_whitelist(self):
        com = self.com
        com.set(settings())
        m = com.mgr
        assert command(com, "start", {"serial": "S3", "id": "1"})["ok"] and m.calls[-1] == ("run", "S3", "start")
        assert command(com, "stop", {"serial": "S1", "target": "decoder", "decoder": "adsb"})["ok"] and m.calls[-1] == ("server", "S1", "rtl_tcp")
        assert command(com, "start", {"serial": "S3", "target": "decoder", "decoder": "ism"})["ok"] and m.calls[-1] == ("server", "S3", "rtl433")
        a = command(com, "set", {"serial": "S1", "gain": 30})
        assert a["ok"] and m.profiles["S1"]["adsb"]["gain"] == 30 and m.calls[-1] == ("restart", "S1")
        assert command(com, "set", {"serial": "S2", "preset": "868.3"})["ok"] and m.profiles["S2"]["ism"]["preset"] == "868.3"
        n = len(m.calls)
        for verb, payload in (("reboot", {}), ("poweroff", {}), ("update", {}), ("start", {"serial": "nope"}), ("set", {"serial": "S1", "gain": 99}),
                              ("stop", {"serial": "S1", "target": "power"}), ("set", {"serial": "S3", "gain": 10}), ("start", b"not json")):
            assert command(com, verb, payload)["ok"] is False, (verb, payload)
        assert len(m.calls) == n                                     # nothing was run
        assert com.q[-1][0] == "radimcom/v1/ctl/Dano-1459/SDR_PI_3/ack"

    def test_commands_are_rate_limited(self):
        com = self.com
        com.set(settings())
        res = [command(com, "status", {})["status"] for _ in range(8)]
        assert res.count(200) == 6 and res.count(429) == 2

    def test_adsb_summary_only_changed_aircraft(self):
        com, tmp_path = self.com, self.tmp_path
        patch = mock.patch.object(cp, "ADSB_DIR", str(tmp_path))
        patch.start()
        self.addCleanup(patch.stop)
        (tmp_path / "S1").mkdir()
        com.set(settings())
        com.active = True
        f = tmp_path / "S1" / "aircraft.json"
        f.write_text(json.dumps({"aircraft": [{"hex": "4ca2d1", "flight": "RYR12AB ", "alt_baro": 37000, "gs": 450, "seen": 1, "messages": 5, "lat": 48.9, "lon": 17.3, "seen_pos": 2}]}))
        com.adsb_poll()
        com.adsb_poll()                                              # nothing changed: nothing sent
        assert [q[0] for q in com.q] == ["radimcom/v1/adsb/Dano-1459"]
        ac = json.loads(com.q[0][1])["data"]["ac"]
        assert ac[0]["icao"] == "4CA2D1" and ac[0]["call"] == "RYR12AB" and ac[0]["lat"] == 48.9


if __name__ == "__main__":
    unittest.main()
