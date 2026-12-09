// Brightspell alert sender. Free-tier design: 1 cron/5 min, D1 for tokens, radar grid read from R2.
// Free Workers allow 50 outbound fetches per run, so each run is capped (NWS lookups + APNs pushes).
const HEX = /^[0-9a-f]{64,200}$/i;
const NWS = "https://api.weather.gov/alerts/active";
const UA = "Brightspell/1.1 (weather alerts; brightspell.pages.dev)";
const HOUR = 3600, MAX_FETCH = 45;

const json = (o, s = 200) => new Response(JSON.stringify(o), { status: s, headers: { "content-type": "application/json" } });
const r1 = (x) => Math.round(x * 10) / 10;

export default {
  async fetch(req, env) {
    const u = new URL(req.url);
    if (req.method === "GET") return new Response("brightspell-push ok");
    if (req.method !== "POST" && req.method !== "DELETE") return json({ error: "method" }, 405);
    let b; try { const t = await req.text(); if (t.length > 2048) return json({ error: "size" }, 413); b = JSON.parse(t); } catch { return json({ error: "json" }, 400); }
    if (!b || typeof b.token !== "string" || !HEX.test(b.token)) return json({ error: "token" }, 400);
    if (u.pathname === "/unregister" || (req.method === "DELETE" && u.pathname === "/register")) {
      await env.DB.prepare("DELETE FROM devices WHERE token=?").bind(b.token).run();
      await env.DB.prepare("DELETE FROM sent WHERE token=?").bind(b.token).run();
      return json({ ok: true });
    }
    if (u.pathname !== "/register" || req.method !== "POST") return json({ error: "path" }, 404);
    const lat = Number(b.lat), lon = Number(b.lon);
    if (!(lat >= 20 && lat <= 55 && lon >= -130 && lon <= -60)) return json({ error: "outside US coverage" }, 400);
    const tz = typeof b.tz === "string" && /^[A-Za-z_\/+-]{3,40}$/.test(b.tz) ? b.tz : "America/New_York";
    await env.DB.prepare(
      `INSERT INTO devices(token,lat,lon,rain,severe,pro,sandbox,tz,updated) VALUES(?,?,?,?,?,?,?,?,?)
       ON CONFLICT(token) DO UPDATE SET lat=excluded.lat,lon=excluded.lon,rain=excluded.rain,severe=excluded.severe,
       pro=excluded.pro,sandbox=excluded.sandbox,tz=excluded.tz,updated=excluded.updated`)
      .bind(b.token, r1(lat), r1(lon), b.rain ? 1 : 0, b.severe ? 1 : 0, b.pro ? 1 : 0, b.sandbox ? 1 : 0, tz, now()).run();
    return json({ ok: true });
  },

  async scheduled(_evt, env, ctx) { ctx.waitUntil(run(env)); },
};

const now = () => Math.floor(Date.now() / 1000);

// ---- APNs --------------------------------------------------------------
let jwtCache = { t: 0, v: "" };
const b64u = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
async function jwt(env) {
  if (jwtCache.v && now() - jwtCache.t < 2400) return jwtCache.v;
  const pem = env.APNS_KEY.replace(/-----[A-Z ]+-----/g, "").replace(/\s+/g, "");
  const key = await crypto.subtle.importKey("pkcs8", Uint8Array.from(atob(pem), (c) => c.charCodeAt(0)), { name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);
  const enc = (o) => b64u(new TextEncoder().encode(JSON.stringify(o)));
  const head = enc({ alg: "ES256", kid: env.KEY_ID }), body = enc({ iss: env.TEAM_ID, iat: now() });
  const sig = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key, new TextEncoder().encode(`${head}.${body}`));
  jwtCache = { t: now(), v: `${head}.${body}.${b64u(sig)}` };
  return jwtCache.v;
}
async function push(env, d, title, body, collapse) {
  const host = d.sandbox ? "api.sandbox.push.apple.com" : "api.push.apple.com";
  const r = await fetch(`https://${host}/3/device/${d.token}`, {
    method: "POST",
    headers: { authorization: `bearer ${await jwt(env)}`, "apns-topic": env.BUNDLE_ID, "apns-push-type": "alert", "apns-priority": "10", "apns-collapse-id": collapse.slice(0, 64) },
    body: JSON.stringify({ aps: { alert: { title, body }, sound: "default" } }),
  });
  if (r.status === 410 || r.status === 400) {
    const t = await r.text();
    if (r.status === 410 || /BadDeviceToken|Unregistered|DeviceTokenNotForTopic/.test(t)) await env.DB.prepare("DELETE FROM devices WHERE token=?").bind(d.token).run();
  }
  return r.ok;
}

// ---- helpers -----------------------------------------------------------
const hourCache = new Map();
function localHour(tz) {
  let f = hourCache.get(tz);
  if (!f) { try { f = new Intl.DateTimeFormat("en-US", { timeZone: tz, hour: "numeric", hour12: false }); } catch { f = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "numeric", hour12: false }); } hourCache.set(tz, f); }
  return Number(f.format(new Date())) % 24;
}
const quiet = (tz) => { const h = localHour(tz); return h >= 22 || h < 7; };

async function run(env) {
  let budget = MAX_FETCH; const t = now();
  await env.DB.prepare("DELETE FROM devices WHERE updated < ?").bind(t - 90 * 86400).run();
  await env.DB.prepare("DELETE FROM sent WHERE ts < ?").bind(t - 3 * 86400).run();

  // 1) rain: one R2 read of the 0.1-degree nowcast grid
  const rainDevs = (await env.DB.prepare("SELECT * FROM devices WHERE rain=1 LIMIT 3000").all()).results;
  if (rainDevs.length) {
    const obj = await env.RADAR.get("rain.bin");
    if (obj) {
      const buf = new Uint8Array(await obj.arrayBuffer());
      const ts = new DataView(buf.buffer).getUint32(0), grid = buf.subarray(4);
      if (t - ts < 45 * 60 && grid.length === 350 * 700) {
        for (const d of rainDevs) {
          const r = Math.min(349, Math.max(0, Math.floor((55 - d.lat) / 0.1))), c = Math.min(699, Math.max(0, Math.floor((d.lon + 130) / 0.1)));
          const v = grid[r * 700 + c];
          const soon = v >= 1 && v <= 3, nowRain = v === 255;
          const active = soon || nowRain ? 1 : 0;
          let sent = false;
          if (active && !d.rain_state && t - d.last_rain_push > 3 * HOUR && !quiet(d.tz) && budget > 5) {
            budget--;
            sent = await push(env, d, nowRain ? "Rain at your location" : "Rain is coming", nowRain ? "Radar shows rain at your location right now." : `Radar estimates rain at your location within about ${v * 10} minutes.`, "rain");
          }
          if (sent) await env.DB.prepare("UPDATE devices SET rain_state=1,last_rain_push=? WHERE token=?").bind(t, d.token).run();
          else if (!active && d.rain_state) await env.DB.prepare("UPDATE devices SET rain_state=0 WHERE token=?").bind(d.token).run();
        }
      }
    }
  }

  // 2) severe NWS alerts: oldest-checked 0.1-degree cells first, within the fetch budget (pushes reserve 2 per cell)
  const cells = (await env.DB.prepare("SELECT lat,lon,MIN(last_sev_check) AS c FROM devices WHERE severe=1 GROUP BY lat,lon ORDER BY c ASC LIMIT 20").all()).results;
  for (const cell of cells) {
    if (budget < 4) break;
    budget--;
    let feats = [];
    try {
      const r = await fetch(`${NWS}?point=${cell.lat},${cell.lon}&status=actual&severity=Severe,Extreme`, { headers: { "user-agent": UA, accept: "application/geo+json" } });
      if (r.ok) feats = (await r.json()).features || [];
    } catch {}
    await env.DB.prepare("UPDATE devices SET last_sev_check=? WHERE lat=? AND lon=? AND severe=1").bind(t, cell.lat, cell.lon).run();
    if (!feats.length) continue;
    const devs = (await env.DB.prepare("SELECT * FROM devices WHERE severe=1 AND lat=? AND lon=?").bind(cell.lat, cell.lon).all()).results;
    for (const f of feats.slice(0, 2)) {
      const p = f.properties || {}, key = "nws:" + String(p.id || f.id).slice(-60);
      for (const d of devs) {
        if (budget < 2) return;
        if ((await env.DB.prepare("SELECT 1 FROM sent WHERE token=? AND key=?").bind(d.token, key).first())) continue;
        await env.DB.prepare("INSERT OR IGNORE INTO sent(token,key,ts) VALUES(?,?,?)").bind(d.token, key, t).run();
        if (quiet(d.tz) && p.severity !== "Extreme") continue;
        budget--;
        await push(env, d, p.event || "Severe weather alert", (p.headline || p.description || "NWS alert for your area").slice(0, 180), key);
      }
    }
  }
}
