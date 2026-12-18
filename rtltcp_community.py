"""COMMUNITY row of the REMOTE DONGLES server card (rtltcp-manager 1.5.1+): sends the community settings of this PC to a server.

The community mode of a server is OPTIONAL and OFF by default (rpi/community_pi.py): the server then shares ADS-B, ISM and
radiosonde data and its state with the RADIMCOM community MQTT server. The settings (server, user, password, userid, place,
precision, decoders, commands) are kept once on this PC in data\\rtltcp_community.json and sent to any server on request, so
several Pis share one account. The password never goes to the page. "USE RADIMCOM SETTINGS" sends the account of this
RADIMCOM (SETTINGS > COMMUNITY, data\\community.json) to a server. Nothing runs here: one small file and one HTTP POST per
click; the list of servers reads community.json once more (no other CPU or memory cost)."""
import json
import os

import rtltcp
from paths import data

FILE = "rtltcp_community.json"
ACCOUNT = ("server", "port", "tls", "user", "userid")      # what tells that a server has another account than RADIMCOM
FIELDS = ("server", "port", "tls", "tls_verify", "user", "userid", "grid6", "prec", "decoders", "ctl_enabled")


def saved():
    try:
        with open(data(FILE), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


def station_settings():
    """The community account of this RADIMCOM as settings of a server, or None while it has no account."""
    try:
        with open(data("community.json"), encoding="utf-8") as f:
            c = json.load(f)
        m = c["mqtt"]
        s = {"server": str(m["host"]), "port": int(m["port"]), "tls": bool(m.get("tls", True)), "tls_verify": True,
             "user": str(m["user"]), "password": str(m["password"]), "userid": str(c["userid"]), "prec": c.get("prec") or "grid6"}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not (s["server"] and s["userid"]):
        return None
    import location
    import station
    st = station.load()
    if (st["lat"], st["lon"]) != (location.DEFAULT_LAT, location.DEFAULT_LON):
        s["grid6"] = location.latlon_to_locator(st["lat"], st["lon"])
    return s


def station_public():
    """For the page: what a server is compared with (no password)."""
    s = station_settings()
    return {k: s[k] for k in ACCOUNT} if s else None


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
    """action "off": the server leaves the community; "on": it joins again with the settings it keeps; "send": the settings are saved here and sent to the server (it is
    switched on). "station": the same with the account of this RADIMCOM; settings then hold only what the server keeps
    (decoders, commands). The server checks everything again."""
    if action in ("off", "on"):
        return rtltcp._post(server, "/community", {"on": action == "on"})
    if action == "station":
        s = station_settings()
        if not s:
            return {"error": "RADIMCOM has no community account yet (SETTINGS > COMMUNITY)"}
        keep = settings if isinstance(settings, dict) else {}
        settings = dict({k: keep[k] for k in ("decoders", "ctl_enabled") if k in keep}, **s)
        action = "send"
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
    body["clear_password"] = False                 # no password here: the server keeps the one it has
    body["on"] = True
    res = rtltcp._post(server, "/community", body)
    if res.get("ok"):
        _save(d)                                   # only what the server accepted
    return res
