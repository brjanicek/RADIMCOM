// ---------- COMMUNITY data in the COMPOSITE DECODER and on the COM map (cod_cm.js) ----------
// Reads /api/community/dec (community_dec.py, launcher): {n, on, msgs: [envelope, …]}, envelope = the MQTT message
// {uid, vfo, ts, loc, freq_hz, dec, data}. n = the number to ask from next time, on = receiving of this decoder is on.
// A station sends only what is new (rtltcp-manager 1.5.4): a message holds what names the object and what changed, so
// the values are merged here. Nothing is read while nobody asks: the pages and the map call codCm.read().

(function (root) {
  const KEEP_S = { adsb: 60, sonde: 3600, ism: 3600 };     // an object silent this long is dropped
  const PTS_MAX = 2000;                                    // points of one sonde track
  const id = {
    adsb: (d) => d.icao,
    sonde: (d) => d.serial,
    ism: (d) => (d.model == null ? null : `${d.model}|${d.id ?? ""}|${d.channel ?? ""}`),
  };

  /** A store of one decoder: add(messages) merges them, list(now) = the objects heard lately. */
  function store(kind) {
    const objs = new Map();                                // uid|vfo|object -> {uid, vfo, data, t, posT, pts}
    function one(m, d) {
      const name = d && id[kind](d);
      const t = Date.parse(m.ts) / 1000;
      if (name == null || name === "" || !Number.isFinite(t)) return;
      const key = `${m.uid}|${m.vfo}|${name}`;
      let o = objs.get(key);
      if (!o) objs.set(key, o = { uid: String(m.uid), vfo: String(m.vfo), data: {}, t, posT: null, pts: [], n: 0, loc: null });
      Object.assign(o.data, d);
      o.t = Math.max(o.t, t);
      o.n += 1;
      o.loc = m.loc || o.loc;
      o.freq_hz = m.freq_hz ?? o.freq_hz;
      if (typeof d.lat === "number" && typeof d.lon === "number") {     // a new position: its time, and the track of a sonde
        o.posT = t - (typeof d.seen_pos === "number" ? d.seen_pos : 0);
        if (kind === "sonde") {
          o.pts.push([d.lat, d.lon, o.data.alt ?? null, o.posT]);
          if (o.pts.length > PTS_MAX) o.pts.shift();
        }
      }
    }
    return {
      add(msgs) {
        for (const m of msgs || []) {
          if (!m || m.dec !== kind || !m.data) continue;
          for (const d of kind === "adsb" ? m.data.ac || [] : [m.data]) one(m, d);
        }
      },
      list(now = Date.now() / 1000) {
        for (const [key, o] of objs) if (now - o.t > KEEP_S[kind]) objs.delete(key);
        return [...objs.values()];
      },
      clear: () => objs.clear(),
    };
  }

  const kinds = {};
  /** The community objects of one decoder now: {on, items}. fetcher(url) = satFetch of app.js. */
  async function read(kind, fetcher = root.satFetch) {
    const k = kinds[kind] ||= { since: 0, store: store(kind) };
    let r;
    try { r = await fetcher(`/api/community/dec?kind=${kind}&since=${k.since}`); } catch { return { on: false, items: [] }; }
    if (!r || !r.on) { k.since = 0; k.store.clear(); return { on: false, items: [] }; }
    if (r.n < k.since) k.store.clear();                    // the launcher restarted
    k.since = r.n;
    k.store.add(r.msgs);
    return { on: true, items: k.store.list() };
  }

  root.codCm = { store, read };
})(typeof window !== "undefined" ? window : globalThis);
