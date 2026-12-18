"""COMMUNITY row of the REMOTE DONGLES server card (rtltcp-manager 1.5.1+): sends the community settings of this PC to a server.

The community mode of a server is OPTIONAL and OFF by default (rpi/community_pi.py): the server then shares ADS-B, ISM and
radiosonde data and its state with the RADIMCOM community MQTT server. The settings (server, user, password, userid, place,
precision, decoders, commands) are kept once on this PC in data\\rtltcp_community.json and sent to any server on request, so
several Pis share one account. The password never goes to the page. Nothing runs here: one small file and one HTTP POST
per click (no CPU or memory cost while idle)."""
import json
import os

import rtltcp
from paths import data

FILE = "rtltcp_community.json"
FIELDS = ("server", "port", "tls", "tls_verify", "user", "userid", "grid6", "prec", "decoders", "ctl_enabled")


def saved():
    try:
        with open(data(FILE), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


def public():
    d = dict(saved())
    d["has_password"] = bool(d.pop("password", ""))
    return d


def _save(d):
    path = data(FILE)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.replace(path + ".tmp", path)


def apply(server, action, settings):
    """action "off": the server leaves the community; "send": the settings are saved here and sent to the server (it is
    switched on). The server checks everything again."""
    if action == "off":
        return rtltcp._post(server, "/community", {"on": False})
    if action != "send" or not isinstance(settings, dict):
        return {"error": "unknown action"}
    d = saved()
    for k in FIELDS:
        if k in settings:
            d[k] = settings[k]
    if settings.get("password"):
        d["password"] = str(settings["password"])[:200]
    body = {k: d[k] for k in FIELDS if k in d}
    body["password"] = d.get("password", "")
    body["clear_password"] = not body["password"]
    body["on"] = True
    res = rtltcp._post(server, "/community", body)
    if res.get("ok"):
        _save(d)                                   # only what the server accepted
    return res
