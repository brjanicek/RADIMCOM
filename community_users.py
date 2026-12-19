"""The other members of the RADIMCOM community, for the COMMUNITY tab (static/cmtytab.js): the last state of each device of each
one from radimcom/v1/community/<userid>/device/<host>/station-state and …/status, and the announcement of the admin. A device is a
RADIMCOM or a Raspberry Pi (its host begins with "Pi-"). No history; in memory only.

The messages come from strangers: clean() builds a new record from the known fields of the right type, length and range and
drops the rest. Nothing is ever done because of a message; taking over the settings of a VFO is a click of the user and goes
through /api/set of his own VFO, which checks them again.

Also their decoded data (ADS-B, radiosondes, ISM) for the COMPOSITE DECODER and the COM map (class Decoded below,
static/cod_cm.js, GET /api/community/dec): subscribed only while a page asks, the own messages dropped, in memory only.

Cost: nothing until a message comes (one per device in 5 minutes); a few kB of memory per device.
"""
import json
import math
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone

import location
from aprs import distance_bearing

TOP = "radimcom/v1/community/"
ANNOUNCE = TOP + "sys/announce"
TOPICS = (TOP + "+/device/+/status", TOP + "+/device/+/station-state", ANNOUNCE)     # not community/#: the broker refuses it
DECODERS = ("ft8", "packet", "acars", "vdl2", "hfdl", "adsb", "ais", "sonde", "ism")
MODES = ("AM", "FM", "WFM", "LSB", "USB", "CW", "DRM")
UID_RE = re.compile(r"[A-Za-z0-9_]{2,16}-\d{4}")
HOST_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_BYTES, MAX_USERS, MAX_DEVICES, MAX_VFOS = 65536, 2000, 16, 16


def is_pi(host):
    return host.lower().startswith("pi-")


def topic_of(uid, host, sub):
    return f"{TOP}{uid}/device/{host}/{sub}"


def num(v, lo, hi):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi else None


def text(v, n):
    """One line of at most n printable characters."""
    return " ".join("".join(c if c.isprintable() else " " for c in v[:4 * n]).split())[:n] if isinstance(v, str) else ""


def band(v, lo=0, hi=3e11):
    ok = isinstance(v, list) and len(v) == 2 and all(num(x, lo, hi) is not None for x in v) and v[0] < v[1]
    return [v[0], v[1]] if ok else None


def obj(v):
    return v if isinstance(v, dict) else {}


def when(v):
    """ISO 8601 with a zone → seconds since 1970; never in the future (a wrong clock of the sender); None = not a time."""
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return min(t.timestamp(), time.time()) if t.tzinfo == timezone.utc else None
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def clean_place(v):
    """{lat, lon, grid, prec[, box = [S, W, N, E] of the locator]}; {} = hidden."""
    v = obj(v)
    grid = text(v.get("grid"), 6).upper()
    if v.get("prec") in ("grid4", "grid6"):        # the middle of the square, counted here
        n = 4 if v["prec"] == "grid4" else 6
        try:
            lat, lon = location.locator_to_latlon(grid[:n]) if len(grid) >= n else (None, None)
        except (ValueError, TypeError):
            lat = None
        if lat is None:
            return {}
        dlat, dlon = (0.5, 1.0) if n == 4 else (1 / 48, 1 / 24)
        return {"lat": round(lat, 4), "lon": round(lon, 4), "grid": grid[:n], "prec": v["prec"],
                "box": [round(x, 4) for x in (lat - dlat, lon - dlon, lat + dlat, lon + dlon)]}
    lat, lon = num(v.get("lat"), -90, 90), num(v.get("lon"), -180, 180)
    if v.get("prec") != "exact" or lat is None or lon is None:
        return {}
    return {"lat": lat, "lon": lon, "grid": location.latlon_to_locator(lat, lon), "prec": "exact"}


def clean_vfo(v):
    v = obj(v)
    dev, ant, gain = obj(v.get("dev")), obj(v.get("ant")), obj(v.get("gain"))
    name = text(v.get("name"), 30) or text(v.get("vfo"), 30)
    if not name:
        return None
    dec, ranges = v.get("decoders"), ant.get("ranges")
    return {
        "vfo": name, "on": v.get("on") is True, "server": text(v.get("server"), 20),       # server: what a dongle of a Pi runs
        "dev": {"type": text(dev.get("type"), 20), "model": text(dev.get("model"), 60), "range_hz": band(dev.get("range_hz"))},
        "ant": {"name": text(ant.get("name"), 60), "type": text(ant.get("type"), 40), "pol": text(ant.get("pol"), 10),
                "ranges": [b for b in map(band, ranges[:20]) if b] if isinstance(ranges, list) else [],
                "gain_dbi": num(ant.get("gain_dbi"), -50, 100), "height_m": num(ant.get("height_m"), -100, 9000),
                "outdoor": ant.get("outdoor") is True, "rotor": ant.get("rotor") is True} if ant else None,
        "sat": text(v.get("sat"), 60),              # follows this satellite: freq_hz is without Doppler
        "freq_hz": num(v.get("freq_hz"), 1, 3e11), "mode": v.get("mode") if v.get("mode") in MODES else None,
        "bw_hz": num(v.get("bw_hz"), 10, 1e7), "squelch_db": num(v.get("squelch_db"), -120, 0),
        "gain": {"mode": "auto" if gain.get("mode") == "auto" else "manual", "db": num(gain.get("db"), -50, 150)} if gain else None,
        "sample_rate": num(v.get("sample_rate"), 1, 1e9), "s_dbfs": num(v.get("s_dbfs"), -200, 20),
        "decoders": [d for d in DECODERS if d in dec] if isinstance(dec, list) else []}


def clean(uid, m):
    """The record of one device of a member, or None when the message is not valid."""
    if not isinstance(m, dict) or m.get("uid") != uid or when(m.get("ts")) is None:
        return None
    r = {"uid": uid, "ts": when(m["ts"]), "sw": text(m.get("sw"), 30), "listed": m.get("listed") is not False}
    if not r["listed"]:
        return r
    vfos = m.get("vfos")
    r.update(nick=text(m.get("nick"), 16) or uid.rsplit("-", 1)[0], callsign=m.get("callsign") is True, loc=clean_place(m.get("loc")),
             qth=text(m.get("qth"), 60), msg=text(m.get("msg"), 140), uptime_s=num(m.get("uptime_s"), 0, 1e10),
             vfos=[x for x in map(clean_vfo, vfos[:MAX_VFOS]) if x] if isinstance(vfos, list) else None)
    return r


class Rate:
    """How many in the last hour, counted by minutes."""
    def __init__(self):
        self.min = {}

    def add(self):
        m = int(time.monotonic() // 60)
        self.min[m] = self.min.get(m, 0) + 1
        if len(self.min) > 60:
            self.min = {k: n for k, n in self.min.items() if k > m - 60}

    def hour(self):
        m = int(time.monotonic() // 60)
        return sum(n for k, n in list(self.min.items()) if k > m - 60)


class Users:
    def __init__(self):
        self.lock = threading.Lock()
        self.rx = Rate()
        self.rev = int(time.time())     # grows with every change; also over a restart of RADIMCOM
        self.clear()

    def clear(self):
        with self.lock:
            self.users, self.ann = {}, None         # {userid: {host: {"up": bool, "state": the record or None}}}
            self.rev += 1

    def message(self, topic, payload, retained=False):
        """One message of the broker (the thread of paho). Returns False when it is not valid."""
        self.rx.add()
        uid, dev, host, sub = (topic[len(TOP):].split("/") + [""] * 3)[:4] if topic.startswith(TOP) and topic.count("/") == 6 else ("", "", "", "")
        if len(payload) > MAX_BYTES or (topic != ANNOUNCE and not (
                UID_RE.fullmatch(uid) and dev == "device" and HOST_RE.fullmatch(host) and sub in ("status", "station-state"))):
            return False
        try:
            m = json.loads(payload) if payload and sub != "status" else None
        except (ValueError, RecursionError):
            return False
        with self.lock:
            if topic == ANNOUNCE:
                t = text(obj(m).get("text"), 500)
                self.ann = {"ts": when(m.get("ts")) or 0, "text": t} if t else None
                self.rev += 1
                return True
            r = clean(uid, m) if payload and sub != "status" else None
            if payload and sub != "status" and not r:
                return False
            devs = self.users.get(uid)
            if devs is None or host not in devs:
                if not payload:                 # cleared, and not known here
                    return True
                if len(self.users if devs is None else devs) >= (MAX_USERS if devs is None else MAX_DEVICES):
                    return False
                devs = self.users.setdefault(uid, {})
                devs[host] = {"up": False, "state": None}
            d = devs[host]
            if sub == "status":
                d["up"] = bytes(payload) == b"online"
            elif not payload:                   # the account was deleted, or the device has a new name
                del devs[host]
                if not devs:
                    del self.users[uid]
            else:
                if not retained:
                    r["ts"] = time.time()       # heard now: the clock of the sender does not matter
                d["state"] = r
            self.rev += 1
        return True

    @staticmethod
    def _devices(devs):
        """The devices with a state: RADIMCOM before the Pis, the connected ones first, then the one heard last. [] = the member does
        not want to be listed (any RADIMCOM of the member says so)."""
        l = [(h, d["up"], d["state"]) for h, d in devs.items() if d["state"]]
        if any(not s["listed"] for _, _, s in l):
            return []
        return sorted(l, key=lambda x: (is_pi(x[0]), not x[1], -x[2]["ts"], x[0]))

    def list(self, here):
        """The table of the tab; here = (lat, lon) of this station. The person and the place are those of the first device."""
        with self.lock:
            users = {uid: self._devices(devs) for uid, devs in self.users.items() if any(d["state"] for d in devs.values())}
        out = []
        for uid, devs in users.items():
            if not devs:
                continue
            u = devs[0][2]
            loc, vfos = u["loc"], [v for _, up, s in devs for v in s["vfos"] or [] if up or not any(x[1] for x in devs)]
            km, az = distance_bearing(*here, loc["lat"], loc["lon"]) if loc and here else (None, None)
            out.append({"uid": uid, "nick": u["nick"], "qth": u["qth"], **loc, "km": km, "az": az,
                        "devs": [{"host": h, "pi": is_pi(h), "up": up, "ts": s["ts"]} for h, up, s in devs],
                        "vfos": sum(v["on"] for v in vfos), "decoders": [d for d in DECODERS if any(d in v["decoders"] for v in vfos)]})
        return out, len(users) - len(out)

    def one(self, uid):
        """One member: the person from the first device, and all the devices with their VFOs."""
        with self.lock:
            devs = self._devices(self.users.get(uid, {}))
        if not devs:
            return None
        return {**{k: devs[0][2][k] for k in ("uid", "nick", "callsign", "loc", "qth", "msg")},
                "devs": [{"host": h, "pi": is_pi(h), "up": up, **{k: s[k] for k in ("ts", "sw", "uptime_s", "vfos")}} for h, up, s in devs]}


# ---------- their decoded data: dec/<kind> → /api/community/dec ----------

KINDS = ("adsb", "sonde", "ism")
HOLD_S = 60
KEEP = 500                  # messages of one kind
ADSB_S = 60                 # an older ADS-B summary says nothing any more
MAX_AC, MAX_FIELDS = 200, 40
ICAO_RE = re.compile(r"~?[0-9A-Fa-f]{6}")
SERIAL_RE = re.compile(r"[A-Za-z0-9_-]{1,24}")
KEY_RE = re.compile(r"[A-Za-z0-9_]{1,40}")

# field: (lowest, highest) of a number
AC_NUM = {"alt_ft": (-2000, 100000), "gs_kt": (0, 3000), "trk": (0, 360), "lat": (-90, 90), "lon": (-180, 180), "seen_pos": (0, 3600),
          "level": (-200, 20), "n": (0, 1e9)}
SONDE_NUM = {"frame": (0, 1e9), "lat": (-90, 90), "lon": (-180, 180), "alt": (-1000, 60000), "vh": (0, 500), "vv": (-500, 500),
             "dir": (0, 360), "temp": (-150, 100), "rh": (0, 100), "pres": (0, 1200), "sats": (0, 64), "batt": (0, 30),
             "freq_hz": (1, 3e11)}


def dec_topic(kind):
    return f"{TOP}+/device/+/dec/{kind}"


def nums(src, ranges):
    return {k: src[k] for k, (lo, hi) in ranges.items() if num(src.get(k), lo, hi) is not None}


def aircraft(a):
    a = obj(a)
    icao = a.get("icao")
    if not (isinstance(icao, str) and ICAO_RE.fullmatch(icao)):
        return None
    r = {"icao": icao, **nums(a, AC_NUM)}
    if ("lat" in r) != ("lon" in r):
        r.pop("lat", None), r.pop("lon", None)
    if text(a.get("call"), 10):
        r["call"] = text(a.get("call"), 10)
    if isinstance(a.get("sq"), str) and re.fullmatch(r"[0-7]{4}", a["sq"]):
        r["sq"] = a["sq"]
    return r


def sonde(d):
    serial = d.get("serial")
    if not (isinstance(serial, str) and SERIAL_RE.fullmatch(serial)):
        return None
    r = {"serial": serial, **nums(d, SONDE_NUM)}
    if ("lat" in r) != ("lon" in r):
        r.pop("lat", None), r.pop("lon", None)
    for k in ("type", "subtype"):
        if text(d.get(k), 16):
            r[k] = text(d.get(k), 16)
    if isinstance(d.get("burst"), bool):
        r["burst"] = d["burst"]
    return r


def ism(d):
    """A message of rtl_433: any field names, only plain values."""
    r = {}
    for k, v in list(d.items())[:MAX_FIELDS]:
        if not KEY_RE.fullmatch(k):
            continue
        if isinstance(v, str):
            r[k] = text(v, 120)
        elif isinstance(v, bool) or num(v, -1e15, 1e15) is not None:
            r[k] = v
    return r if isinstance(r.get("model"), str) and r["model"] else None


def clean_dec(uid, host, kind, m):
    """The envelope of one message of a member, or None when nothing valid is in it."""
    if not isinstance(m, dict) or m.get("uid") != uid or m.get("dec") != kind or when(m.get("ts")) is None:
        return None
    d = obj(m.get("data"))
    if kind == "adsb":
        ac = d.get("ac")
        ac = [x for x in map(aircraft, ac[:MAX_AC]) if x] if isinstance(ac, list) else []
        data = {"ac": ac} if ac else None
    else:
        data = (sonde if kind == "sonde" else ism)(d)
    if not data:
        return None
    ts = datetime.fromtimestamp(when(m["ts"]), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return {"ts": ts, "uid": uid, "vfo": text(m.get("vfo"), 64) or host, "loc": clean_place(m.get("loc")),
            "freq_hz": num(m.get("freq_hz"), 1, 3e11), "dec": kind, "data": data}


class Decoded:
    def __init__(self):
        self.lock = threading.Lock()
        self.seq = 0
        self.clear()

    def clear(self):
        """No connection any more: nothing is subscribed, what came is forgotten."""
        with self.lock:
            self.until = {}                                  # kind -> subscribed until (monotonic)
            self.msgs = {k: deque(maxlen=KEEP) for k in KINDS}

    def resubscribe(self, client):
        """A new connection of the same client: the broker forgot the subscriptions."""
        with self.lock:
            kinds = [k for k, t in self.until.items() if t > time.monotonic()]
        for k in kinds:
            client.subscribe(dec_topic(k), 0)

    def read(self, kind, since, client):
        """A page asks: subscribes (or holds) the kind; the messages after since."""
        with self.lock:
            fresh = self.until.get(kind, 0) == 0
            self.until[kind] = time.monotonic() + HOLD_S
        if fresh:
            client.subscribe(dec_topic(kind), 0)
        self.expire(client)
        with self.lock:
            if since > self.seq:                             # RADIMCOM started again
                since = 0
            return {"on": True, "n": self.seq, "msgs": [m for n, _, m in self.msgs[kind] if n > since]}

    def drop(self, kind, client):
        with self.lock:
            had = self.until.pop(kind, 0)
            self.msgs[kind].clear()
        if had and client is not None:
            client.unsubscribe(dec_topic(kind))

    def expire(self, client):
        now = time.monotonic()
        with self.lock:
            old = [k for k, t in self.until.items() if t <= now]
        for k in old:
            self.drop(k, client)

    def message(self, topic_name, payload, own, client):
        """One message of the broker (the thread of paho). Returns False when it is dropped."""
        self.expire(client)                                  # no timer: the next message ends a kind nobody asks for
        parts = topic_name[len(TOP):].split("/") if topic_name.startswith(TOP) else []
        if len(parts) != 5 or parts[1] != "device" or parts[3] != "dec" or len(payload) > MAX_BYTES:
            return False
        uid, _, host, _, kind = parts
        if uid == own or kind not in self.until or not UID_RE.fullmatch(uid) or not HOST_RE.fullmatch(host):
            return False
        try:
            r = clean_dec(uid, host, kind, json.loads(payload))
        except (ValueError, RecursionError, OverflowError, OSError):
            return False
        if not r:
            return False
        now = time.monotonic()
        with self.lock:
            if kind not in self.until:
                return False
            q = self.msgs[kind]
            self.seq += 1
            q.append((self.seq, now, r))
            while kind == "adsb" and q and now - q[0][1] > ADSB_S:
                q.popleft()
        return True
