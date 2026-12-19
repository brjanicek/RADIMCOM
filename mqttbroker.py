"""A small MQTT broker inside RADIMCOM (SETTINGS > MQTT: RUN LOCAL MQTT BROKER): no Mosquitto needed on the LAN.

Pure Python standard library (asyncio), run by the launcher in one thread. MQTT 3.1 / 3.1.1:

    CONNECT (user + password optional, will message), PUBLISH QoS 0 / 1 / 2 (inbound), SUBSCRIBE with + and # wildcards
    (delivery QoS 0 / 1), UNSUBSCRIBE, PINGREQ, DISCONNECT, retained messages (kept in memory, lost at restart),
    keep-alive supervision. Not supported: MQTT 5 (refused with "unacceptable protocol version"), persistent sessions
    (every session is clean), delivery retries of QoS 1/2 (a message goes out once), bridges, TLS.

Settings: data\\mqtt.json, key "broker": {"on", "port", "user", "password", "lan"}; "lan" false = only this PC (127.0.0.1).
Default: off. SETTINGS > MQTT switches between a remote broker and this one in one call (/api/mqtt/setup): "on" is the
mode. Switching to the local one points the station client (mqtt.py) at 127.0.0.1 and remembers the remote settings in
the key "remote" (password included, never sent to the page).

Cost: nothing runs while it is off. On: one thread blocked in the event loop, ~0 % CPU idle, a few hundred messages
a second cost well under 1 % of one core; memory ~2 MB + retained messages.
"""
import asyncio
import socket
import threading
import time

from flask import jsonify, request

import mqtt as stn

KEY = "broker"
DEFAULTS = {"on": False, "port": 1883, "user": "", "password": "", "lan": True}
MAX_PACKET = 1 << 20            # 1 MiB: a bigger packet ends the connection
MAX_RETAINED = 5000
MAX_BACKLOG = 8 << 20          # 8 MiB waiting for a client that does not read: it is disconnected

_lock = threading.RLock()
_loop = None
_thread = None
_server = None
_run_cfg = None
_state = {"status": "off", "error": "", "since": None}
_clients = {}                   # id(writer) -> _Client
_subs = {}                      # topic filter -> {client: qos}
_retained = {}                  # topic -> (payload, qos)
_stats = {"rx": 0, "tx": 0, "connects": 0, "refused": 0}


# ---------- settings ----------

def cfg(d=None):
    d = (stn.load_cfg() if d is None else d).get(KEY)
    d = d if isinstance(d, dict) else {}
    try:
        port = int(d.get("port") or DEFAULTS["port"])
    except (TypeError, ValueError):
        port = DEFAULTS["port"]
    return {"on": bool(d.get("on", False)), "port": port, "user": str(d.get("user") or ""),
            "password": str(d.get("password") or ""), "lan": bool(d.get("lan", True))}


# ---------- topics ----------

def _valid_topic(t):
    return bool(t) and "+" not in t and "#" not in t and "\x00" not in t


def _valid_filter(f):
    if not f or "\x00" in f:
        return False
    parts = f.split("/")
    for i, p in enumerate(parts):
        if p == "#":
            if i != len(parts) - 1:
                return False
        elif p == "+":
            continue
        elif "+" in p or "#" in p:
            return False
    return True


def _match(flt, topic):
    f, t = flt.split("/"), topic.split("/")
    if t[0].startswith("$") and f[0] in ("#", "+"):
        return False                    # wildcards do not see $SYS
    for i, p in enumerate(f):
        if p == "#":
            return True
        if i >= len(t) or (p != "+" and p != t[i]):
            return False
    return len(f) == len(t)


# ---------- packets ----------

def _varlen(n):
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _packet(first, body=b""):
    return bytes([first]) + _varlen(len(body)) + body


def _str(s):
    b = s.encode("utf-8")
    return len(b).to_bytes(2, "big") + b


def _pub_packet(topic, payload, qos, retain, pid=0):
    body = _str(topic) + (pid.to_bytes(2, "big") if qos else b"") + payload
    return _packet(0x30 | (qos << 1) | (1 if retain else 0), body)


async def _read_packet(reader):
    first = (await reader.readexactly(1))[0]
    n, mul = 0, 1
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        n += (b & 0x7F) * mul
        if not b & 0x80:
            break
        mul <<= 7
    else:
        raise ValueError("bad remaining length")
    if n > MAX_PACKET:
        raise ValueError("packet too big")
    return first, (await reader.readexactly(n) if n else b"")


def _rd_str(b, i):
    n = int.from_bytes(b[i:i + 2], "big")
    if i + 2 + n > len(b):
        raise ValueError("short string")
    return b[i + 2:i + 2 + n].decode("utf-8"), i + 2 + n


class _Client:
    def __init__(self, writer, peer):
        self.writer, self.peer = writer, peer
        self.id = ""
        self.user = ""
        self.will = None
        self.keepalive = 0
        self.pid = 0
        self.clean_exit = False
        self.since = time.time()

    def send(self, data):
        try:
            tr = self.writer.transport
            if tr.is_closing():
                return
            if tr.get_write_buffer_size() > MAX_BACKLOG:
                tr.abort()                          # drops the queued data at once, _handle then removes the client
                return
            self.writer.write(data)
            _stats["tx"] += 1
        except Exception:
            pass

    def next_pid(self):
        self.pid = self.pid % 65535 + 1
        return self.pid


# ---------- routing ----------

def _route(topic, payload, qos, retain, src=None):
    if retain:
        if payload:
            if topic in _retained or len(_retained) < MAX_RETAINED:
                _retained[topic] = (payload, qos)
        else:
            _retained.pop(topic, None)
    sent = set()
    for flt, subs in list(_subs.items()):
        if not _match(flt, topic):
            continue
        for cl, sq in list(subs.items()):
            if cl in sent:
                continue
            sent.add(cl)
            q = min(qos, sq)
            cl.send(_pub_packet(topic, payload, q, False, cl.next_pid() if q else 0))


def _drop_client(cl):
    for flt in [f for f, s in _subs.items() if cl in s]:
        _subs[flt].pop(cl, None)
        if not _subs[flt]:
            del _subs[flt]
    _clients.pop(id(cl.writer), None)


async def _handle(reader, writer):
    peer = writer.get_extra_info("peername") or ("?", 0)
    cl = _Client(writer, f"{peer[0]}:{peer[1]}")
    c = _run_cfg or cfg()
    connected = False
    try:
        first, body = await asyncio.wait_for(_read_packet(reader), 10)
        if first >> 4 != 1:
            return
        name, i = _rd_str(body, 0)
        level, flags, ka = body[i], body[i + 1], int.from_bytes(body[i + 2:i + 4], "big")
        i += 4
        if name not in ("MQTT", "MQIsdp") or level not in (3, 4):
            writer.write(_packet(0x20, b"\x00\x01"))        # unacceptable protocol version (MQTT 5 clients land here)
            _stats["refused"] += 1
            return
        cl.id, i = _rd_str(body, i)
        if flags & 0x04:
            wt, i = _rd_str(body, i)
            n = int.from_bytes(body[i:i + 2], "big")
            cl.will = (wt, body[i + 2:i + 2 + n], (flags >> 3) & 3, bool(flags & 0x20))
            i += 2 + n
        user = pw = ""
        if flags & 0x80:
            user, i = _rd_str(body, i)
        if flags & 0x40:
            n = int.from_bytes(body[i:i + 2], "big")
            pw = body[i + 2:i + 2 + n].decode("utf-8", "replace")
        if c["user"] and (user != c["user"] or pw != c["password"]):
            writer.write(_packet(0x20, b"\x00\x05"))        # not authorised
            _stats["refused"] += 1
            return
        cl.user, cl.keepalive = user, ka
        for old in [o for o in _clients.values() if o.id == cl.id and cl.id]:     # same client id: the old one goes
            old.will = None
            old.writer.close()
        _clients[id(writer)] = cl
        connected = True
        _stats["connects"] += 1
        writer.write(_packet(0x20, b"\x00\x00"))
        pend = {}                                           # inbound QoS 2: pid -> (topic, payload, retain)
        while True:
            timeout = ka * 1.5 if ka else None
            first, body = await asyncio.wait_for(_read_packet(reader), timeout)
            _stats["rx"] += 1
            t = first >> 4
            if t == 3:                                      # PUBLISH
                qos, retain = (first >> 1) & 3, bool(first & 1)
                topic, j = _rd_str(body, 0)
                pid = 0
                if qos:
                    pid = int.from_bytes(body[j:j + 2], "big")
                    j += 2
                if not _valid_topic(topic) or qos == 3:
                    raise ValueError("bad publish")
                payload = body[j:]
                if qos == 2:
                    pend[pid] = (topic, payload, retain)
                    cl.send(_packet(0x50, pid.to_bytes(2, "big")))      # PUBREC
                else:
                    _route(topic, payload, qos, retain, cl)
                    if qos == 1:
                        cl.send(_packet(0x40, pid.to_bytes(2, "big")))  # PUBACK
            elif t == 6:                                    # PUBREL
                pid = int.from_bytes(body[:2], "big")
                m = pend.pop(pid, None)
                if m:
                    _route(m[0], m[1], 2, m[2], cl)
                cl.send(_packet(0x70, pid.to_bytes(2, "big")))          # PUBCOMP
            elif t == 5:                                    # PUBREC of our QoS 2 delivery (not sent: QoS 2 is granted as 1)
                cl.send(_packet(0x62, body[:2]))
            elif t == 8:                                    # SUBSCRIBE
                pid = body[:2]
                j, codes, new = 2, bytearray(), []
                while j < len(body):
                    flt, j = _rd_str(body, j)
                    q = body[j] & 3
                    j += 1
                    if not _valid_filter(flt) or q == 3:
                        codes.append(0x80)
                        continue
                    g = min(q, 1)
                    _subs.setdefault(flt, {})[cl] = g
                    codes.append(g)
                    new.append((flt, g))
                cl.send(_packet(0x90, pid + bytes(codes)))
                for flt, g in new:
                    for tp, (pl, rq) in list(_retained.items()):
                        if _match(flt, tp):
                            q = min(rq, g)
                            cl.send(_pub_packet(tp, pl, q, True, cl.next_pid() if q else 0))
            elif t == 10:                                   # UNSUBSCRIBE
                pid = body[:2]
                j = 2
                while j < len(body):
                    flt, j = _rd_str(body, j)
                    if flt in _subs:
                        _subs[flt].pop(cl, None)
                        if not _subs[flt]:
                            del _subs[flt]
                cl.send(_packet(0xB0, pid))
            elif t == 12:                                   # PINGREQ
                cl.send(_packet(0xD0))
            elif t == 14:                                   # DISCONNECT
                cl.will = None
                cl.clean_exit = True
                return
            elif t in (4, 7):                               # PUBACK / PUBCOMP of ours: nothing to do
                pass
            else:
                raise ValueError(f"unexpected packet {t}")
            await writer.drain()
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, ValueError, IndexError, OSError,
            UnicodeDecodeError):
        pass
    finally:
        if connected:
            _drop_client(cl)
            if cl.will:
                wt, wp, wq, wr = cl.will
                _route(wt, wp, min(wq, 1), wr, None)
        try:
            writer.close()
        except Exception:
            pass


# ---------- the server thread ----------

def _taken(port):
    """Something answers on the port. Windows would allow 127.0.0.1:port next to another program's 0.0.0.0:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _run(c, ready):
    global _loop, _server
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _loop = loop
    try:
        if _taken(c["port"]):
            raise OSError("another program already listens on it")
        # no reuse_address: on Windows it would let the broker take over a port that is in use
        _server = loop.run_until_complete(
            asyncio.start_server(_handle, "0.0.0.0" if c["lan"] else "127.0.0.1", c["port"]))
        _state.update(status="on", error="", since=time.time())
    except OSError as e:
        _state.update(status="error", error=f"port {c['port']}: {e.strerror or e}", since=None)
        ready.set()
        loop.close()
        _loop = None
        return
    ready.set()
    try:
        loop.run_forever()
    finally:
        _server.close()
        for cl in list(_clients.values()):
            cl.writer.close()
        loop.run_until_complete(asyncio.sleep(0.05))
        _clients.clear()
        _subs.clear()
        loop.close()


def apply():
    """Start, restart or stop the broker after a change of the settings."""
    global _thread, _loop, _run_cfg
    c = cfg()
    with _lock:
        if _thread is not None and _run_cfg == c and c["on"]:
            return
        if _thread is not None:
            lp = _loop
            if lp is not None:
                lp.call_soon_threadsafe(lp.stop)
            _thread.join(3)
            _thread, _run_cfg = None, None
        _state.update(status="off", error="", since=None)
        if not c["on"]:
            _retained.clear()
            return
        ready = threading.Event()
        _run_cfg = c
        _thread = threading.Thread(target=_run, args=(c, ready), name="mqtt-broker", daemon=True)
        _thread.start()
        ready.wait(3)


def state():
    c = cfg()
    return {"on": c["on"], "port": c["port"], "user": c["user"], "has_password": bool(c["password"]), "lan": c["lan"],
            **_state, "clients": [{"id": cl.id, "peer": cl.peer, "user": cl.user, "since": cl.since,
                                   "subs": sum(1 for s in list(_subs.values()) if cl in s)}
                                  for cl in list(_clients.values())],
            "retained": len(_retained), "rx": _stats["rx"], "tx": _stats["tx"], "refused": _stats["refused"]}


# ---------- the mode: a remote broker or this one (SETTINGS > MQTT) ----------

LOOPBACK = ("localhost", "127.0.0.1", "::1")
_setup_lock = threading.Lock()


def _effective(d):
    """What a remote dongle would have to be told: the connection of the station and whether the LAN reaches the broker."""
    c, b = stn.conn_cfg(d), cfg(d)
    return (c["server"], c["port"], c["user"], c["password"], c["tls"], c["on"], b["on"], b["on"] and b["lan"])


def _remote(d):
    """The settings of the remote broker: the remembered ones while the local broker is on, else the station's own."""
    if not cfg(d)["on"]:
        return stn.conn_cfg(d)
    r = d.get("remote")
    return stn.conn_cfg(r if isinstance(r, dict) else {})


def setup_state():
    d = stn.load_cfg()
    r = _remote(d)
    r["has_password"] = bool(r.pop("password"))
    return {"mode": "local" if cfg(d)["on"] else "remote", "remote": r, "station": stn.state(), "broker": state()}


def _port(v, default):
    port = int(v or default)
    if not 0 < port < 65536:
        raise ValueError("the port must be 1–65535")
    return port


def set_setup(j):
    """SAVE of the block: {"mode": "local", port, user, password, lan} or {"mode": "remote", server, port, user, password,
    tls, on}. An empty password keeps the stored one of that mode. All or nothing: a broker that cannot start is undone."""
    mode = j.get("mode")
    if mode not in ("local", "remote"):
        raise ValueError("unknown mode")
    with _setup_lock:
        d = stn.load_cfg()
        before, was, b = _effective(d), stn.conn_cfg(d), cfg(d)
        user = str(j.get("user") or "").strip()
        if mode == "local":
            port = _port(j.get("port"), DEFAULTS["port"])
            if j.get("password") and not user:
                raise ValueError("a password needs a user name")
            password = (str(j.get("password") or "") or b["password"]) if user else ""
            if not b["on"] and was["server"] and not (was["server"] in LOOPBACK and was["port"] == b["port"]):
                stn.save_part("remote", was)
            stn.save_part(KEY, {"on": True, "port": port, "user": user, "password": password, "lan": bool(j.get("lan", True))})
            apply()
            if _state["status"] != "on":
                error = _state["error"] or "the broker did not start"
                stn._write(d)
                apply()
                raise ValueError(error)
            conn = {"server": "127.0.0.1", "port": port, "user": user, "password": password, "tls": False, "on": True}
        else:
            tls = bool(j.get("tls"))
            conn = {"server": str(j.get("server") or "").strip(), "port": _port(j.get("port"), 8883 if tls else 1883),
                    "user": user, "password": str(j.get("password") or "") or _remote(d)["password"], "tls": tls,
                    "on": bool(j.get("on", True))}
            stn.save_part(KEY, {**b, "on": False})
            stn.save_part("remote", conn)
            apply()
        stn.set_conn({**conn, "clear_password": not conn["password"]})
        return {**setup_state(), "changed": before != _effective(stn.load_cfg()),
                "old": {"server": was["server"], "port": was["port"], "local": b["on"]}}


def register(app):
    @app.route("/api/mqtt/broker", methods=["GET"])
    def api_mqtt_broker():
        return jsonify(state())

    @app.route("/api/mqtt/setup", methods=["GET"])
    def api_mqtt_setup():
        """SETTINGS > MQTT: the mode, both forms (never a password) and the state of the station client and the broker."""
        return jsonify(setup_state())

    @app.route("/api/mqtt/setup", methods=["POST"])
    def api_mqtt_setup_set():
        try:
            res = set_setup(request.get_json(force=True) or {})
        except (ValueError, TypeError, OSError) as e:
            return jsonify(error=str(e)), 400
        return jsonify(res)

    apply()
