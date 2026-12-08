// Brightspell radar server: frames.json + PNG tiles served out of one-object-per-frame bundles in R2 (cheap: few writes).
// Bundle layout: [u32 BE index_len][JSON {"z/x/y":[offset,len]}][png bytes]. Missing tile == no precipitation (404, cached).
const idxCache = new Map(); // frame id -> {idx, base, t}
async function frameIndex(env, fid) {
  const hit = idxCache.get(fid);
  if (hit && Date.now() - hit.t < 600000) return hit;
  const head = await env.RADAR.get(`b/${fid}.bin`, { range: { offset: 0, length: 4 } });
  if (!head) return null;
  const n = new DataView(await head.arrayBuffer()).getUint32(0);
  const body = await env.RADAR.get(`b/${fid}.bin`, { range: { offset: 4, length: n } });
  const e = { idx: JSON.parse(await body.text()), base: 4 + n, t: Date.now() };
  if (idxCache.size > 64) idxCache.clear();
  idxCache.set(fid, e);
  return e;
}
export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    if (req.method !== "GET" && req.method !== "HEAD") return new Response("Method not allowed", { status: 405 });
    const path = url.pathname.replace(/^\/+/, "");
    const m = /^t\/(n?\d{8}T\d{4}Z)\/(\d{1,2}\/\d+\/\d+)\.png$/.exec(path);
    const isManifest = path === "frames.json";
    if (!isManifest && !m) return new Response("Not found", { status: 404 });
    const cache = caches.default;
    const hit = await cache.match(req);
    if (hit) return hit;
    const cors = { "Access-Control-Allow-Origin": "*", "X-Data-Source": "NOAA/NWS MRMS" };
    let res;
    if (isManifest) {
      const obj = await env.RADAR.get("frames.json");
      res = obj ? new Response(obj.body, { headers: { ...cors, "Content-Type": "application/json", "Cache-Control": "public, max-age=60" } })
                : new Response("", { status: 404, headers: { "Cache-Control": "no-store" } });
    } else {
      const f = await frameIndex(env, m[1]);
      const ent = f && f.idx[m[2]];
      if (!ent) res = new Response("", { status: 404, headers: { "Cache-Control": "public, max-age=600" } });
      else {
        const o = await env.RADAR.get(`b/${m[1]}.bin`, { range: { offset: f.base + ent[0], length: ent[1] } });
        res = new Response(o.body, { headers: { ...cors, "Content-Type": "image/png", "Cache-Control": "public, max-age=3600, immutable" } });
      }
    }
    ctx.waitUntil(cache.put(req, res.clone()));
    return res;
  },
};
