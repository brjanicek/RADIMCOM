"""PC side of the community mode of an rtltcp-manager: the settings kept in data\\rtltcp_community.json and sent to the server
(rtltcp_community.py), and the UPDATE that carries rpi/community_pi.py with the manager."""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import rtltcp  # noqa: E402
import rtltcp_community as rc  # noqa: E402


def fake(monkeypatch, tmp_path, reply=None):
    sent = []
    monkeypatch.setattr(rc, "data", lambda name: str(tmp_path / name))
    monkeypatch.setattr(rtltcp, "_post", lambda s, p, o, timeout=6, **k: sent.append((s, p, o)) or (reply or {"ok": True}))
    return sent


def test_send_keeps_the_password_here(monkeypatch, tmp_path):
    sent = fake(monkeypatch, tmp_path)
    s = {"server": "b.example", "port": 8883, "user": "u", "password": "p", "userid": "Dano-1459", "grid6": "JN88WQ",
         "decoders": ["ism"], "bogus": 1}
    assert rc.apply("pi", "send", s)["ok"]
    body = sent[0][2]
    assert body["on"] is True and body["password"] == "p" and "bogus" not in body
    assert "password" not in rc.public() and rc.public()["has_password"] is True
    rc.apply("pi", "send", dict(s, password=""))                  # an empty password keeps the saved one
    assert sent[1][2]["password"] == "p" and sent[1][2]["clear_password"] is False


def test_failed_send_is_not_saved_and_off(monkeypatch, tmp_path):
    sent = fake(monkeypatch, tmp_path, {"error": "bad"})
    assert "error" in rc.apply("pi", "send", {"server": "x", "userid": "A-1"})
    assert rc.saved() == {}
    assert rc.apply("pi", "off", None) == {"error": "bad"} and sent[-1][2] == {"on": False}
    assert rc.apply("pi", "nope", {}) == {"error": "unknown action"}


def test_update_carries_the_community_module(monkeypatch):
    got = {}
    monkeypatch.setattr(rtltcp, "_post", lambda s, p, o, timeout=6, **k: got.update(o) or {"ok": True})
    rtltcp.server_update("pi")
    assert set(got["files"]) == {"community_pi.py"} and "class Community" in got["files"]["community_pi.py"]
    assert re.search(r'^VERSION = "1\.[5-9]\.\d+"', got["code"], re.M)
