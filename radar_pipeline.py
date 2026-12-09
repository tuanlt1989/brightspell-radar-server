"""Brightspell radar pipeline: NOAA MRMS composite reflectivity (AWS Open Data) -> XYZ PNG tiles (z3..7) + extrapolated nowcast.
Usage: python radar_pipeline.py OUT_DIR [--obs 12] [--step 10] [--nowcast 6]
Output: OUT_DIR/frames.json, OUT_DIR/t/<frameId>/<z>/<x>/<y>.png (indexed, only non-empty tiles; missing tile == no rain).
Data: NOAA/NWS MRMS, public domain; not endorsed by NOAA.
"""
import sys, os, io, gzip, json, math, re, shutil, datetime as dt, tempfile
import numpy as np
from PIL import Image
from scipy import ndimage
sys.path.insert(0, os.path.dirname(__file__))
import mrms_fetch as mf

PROD = "CONUS/MergedReflectivityQCComposite_00.50"
LAT0, LON0, RES = 54.995, 230.005, 0.01          # top-left cell centre (lon 0..360)
ZMIN, ZMAX = 3, 7
BBOX = (-129.995, 20.005, -60.005, 54.995)
# dBZ lower bounds -> RGBA ; index 0 transparent
PAL = [(0,0,0,0),
 (125,211,252,110),(56,189,248,150),(34,197,94,175),(22,163,74,195),(250,204,21,210),
 (251,146,60,225),(239,68,68,235),(185,28,28,242),(217,70,239,245),(168,85,247,250),(245,245,245,255)]
EDGES = [10,15,20,25,30,35,40,45,50,55,60]   # 11 bins -> idx 1..11

def load_grid(key):
    raw = gzip.decompress(mf.fetch(key))
    with tempfile.NamedTemporaryFile(suffix=".grib2") as f:
        f.write(raw); f.flush()
        import pygrib
        v = pygrib.open(f.name)[1].values
    a = np.ma.filled(v, -99.0).astype(np.float32)
    a[a < 0] = -20.0
    return a                                      # 3500x7000, row0 = north

def key_time(k):
    m = re.search(r"_(\d{8})-(\d{6})\.grib2", k)
    return dt.datetime.strptime(m.group(1)+m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)

def pick_keys(n_obs, step):
    now = dt.datetime.now(dt.timezone.utc)
    days = [now.strftime("%Y%m%d"), (now - dt.timedelta(days=1)).strftime("%Y%m%d")]
    keys = sorted(sum((mf.list_keys(f"{PROD}/{d}/MRMS_") for d in days), []), key=key_time)
    keys = [k for k in keys if k.endswith(".gz")]
    latest = key_time(keys[-1]); chosen = []
    for i in range(n_obs + 1):
        target = latest - dt.timedelta(minutes=step * i)
        best = min(keys, key=lambda k: abs((key_time(k) - target).total_seconds()))
        if abs((key_time(best) - target).total_seconds()) < step * 30 and best not in chosen: chosen.append(best)
    return sorted(chosen, key=key_time)

def pyramid(a):
    lv = {1: a}
    for f in (2, 4, 8, 16):
        h, w = (a.shape[0] // f) * f, (a.shape[1] // f) * f
        lv[f] = a[:h, :w].reshape(h // f, f, w // f, f).max(axis=(1, 3))
    return lv

def tile_pixels(z, x, y):
    n = 2 ** z
    px = (x + (np.arange(256) + .5) / 256) / n
    py = (y + (np.arange(256) + .5) / 256) / n
    lon = px * 360 - 180
    lat = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * py))))
    return lon, lat

def render_tile(lv, z, x, y):
    lon, lat = tile_pixels(z, x, y)
    f = max(k for k in lv if k <= 140.6 / 2 ** z + 0.01) if z < ZMAX else 1
    a = lv[f]
    col = ((lon % 360) - LON0) / RES / f + (0.5 / f - 0.5 / f) ; row = (LAT0 - lat) / RES / f
    if f > 1: col = col - 0.5 + 0.5/f * 0; row = row
    C, R = np.meshgrid(col, row)
    ok = (C > 0) & (C < a.shape[1] - 1) & (R > 0) & (R < a.shape[0] - 1)
    if not ok.any(): return None
    v = ndimage.map_coordinates(a, [R, C], order=1, mode="nearest")
    v[~ok] = -20
    idx = np.digitize(v, EDGES).astype(np.uint8)      # 0 below 10 dBZ
    if not idx.any(): return None
    im = Image.fromarray(idx, "P"); pal = []
    for r, g, b, _ in PAL: pal += [r, g, b]
    im.putpalette(pal + [0] * (768 - len(pal)))
    im.info["transparency"] = bytes(p[3] for p in PAL)
    bio = io.BytesIO(); im.save(bio, "PNG", optimize=True, transparency=im.info["transparency"])
    return bio.getvalue()

def tile_range(z):
    n = 2 ** z; w, s, e, nn = BBOX
    x0 = int((w + 180) / 360 * n); x1 = int((e + 180) / 360 * n)
    f = lambda lat: (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return range(x0, x1 + 1), range(int(f(nn)), int(f(s)) + 1)

def render_frame(a, outdir):
    lv = pyramid(a); count = 0
    for z in range(ZMIN, ZMAX + 1):
        xs, ys = tile_range(z)
        for x in xs:
            for y in ys:
                png = render_tile(lv, z, x, y)
                if png:
                    p = os.path.join(outdir, str(z), str(x)); os.makedirs(p, exist_ok=True)
                    open(os.path.join(p, f"{y}.png"), "wb").write(png); count += 1
    return count

def pack_frame(d, out_bin):
    """Pack a frame's tile dir into ONE object: [u32 index_len][json {"z/x/y":[off,len]}][png bytes...] -> 1 R2 write per frame."""
    idx, blobs, off = {}, [], 0
    for z in sorted(os.listdir(d)):
        for x in os.listdir(os.path.join(d, z)):
            for fn in os.listdir(os.path.join(d, z, x)):
                b = open(os.path.join(d, z, x, fn), "rb").read()
                idx[f"{z}/{x}/{fn[:-4]}"] = [off, len(b)]; blobs.append(b); off += len(b)
    h = json.dumps(idx, separators=(",", ":")).encode()
    os.makedirs(os.path.dirname(out_bin), exist_ok=True)
    with open(out_bin, "wb") as f:
        f.write(len(h).to_bytes(4, "big")); f.write(h)
        for b in blobs: f.write(b)

def motion_field(a0, a1, minutes, block=500):
    """Block phase-correlation motion (cells/min) between a0 (earlier) and a1 (later). Returns (vy, vx) full-res maps."""
    H, W = a1.shape; by, bx = H // block + 1, W // block + 1
    vy = np.zeros((by, bx), np.float32); vx = np.zeros((by, bx), np.float32)
    for i in range(by):
        for j in range(bx):
            s = (slice(i*block, min(H, (i+1)*block)), slice(j*block, min(W, (j+1)*block)))
            p, q = np.maximum(a0[s], 0), np.maximum(a1[s], 0)
            if (q > 20).sum() < 400 or (p > 20).sum() < 400: continue
            F = np.fft.fft2(p) * np.conj(np.fft.fft2(q)); F /= np.abs(F) + 1e-6
            r = np.fft.ifft2(F).real; k = np.unravel_index(np.argmax(r), r.shape)
            dy = k[0] if k[0] < r.shape[0] // 2 else k[0] - r.shape[0]; dx = k[1] if k[1] < r.shape[1] // 2 else k[1] - r.shape[1]
            if abs(dy) > 40 or abs(dx) > 40: continue                   # implausible
            vy[i, j], vx[i, j] = dy / minutes, dx / minutes
    vy = ndimage.gaussian_filter(vy, 1.0); vx = ndimage.gaussian_filter(vx, 1.0)
    up = lambda m: ndimage.zoom(m, (H / by, W / bx), order=1)[:H, :W]
    return up(vy), up(vx)

def advect(a, vy, vx, minutes):
    H, W = a.shape; R, C = np.mgrid[0:H, 0:W].astype(np.float32)
    # phase corr gives shift to align a0->a1 reversed; sign: q(x) = p(x + d)  => pattern moves by -d
    return ndimage.map_coordinates(a, [R + vy * minutes, C + vx * minutes], order=1, mode="constant", cval=-20)

RAIN_DBZ = 25.0
def cells(a):
    """0.1-degree max-reflectivity grid (350 rows N->S, 700 cols W->E) from the 0.01-degree MRMS grid."""
    return a[:3500, :7000].reshape(350, 10, 700, 10).max(axis=(1, 3))

def main(out, n_obs=12, step=10, n_now=6):
    T = os.path.join(out, "t"); os.makedirs(T, exist_ok=True)
    keys = pick_keys(n_obs, step)
    frames, grids = [], {}
    for k in keys:
        t = key_time(k); fid = t.strftime("%Y%m%dT%H%MZ")
        d = os.path.join(T, fid)
        a = load_grid(k); grids[fid] = a
        if not os.path.isdir(d) or not os.path.exists(os.path.join(out, "b", fid + ".bin")):
            shutil.rmtree(d, ignore_errors=True)
            c = render_frame(a, d); pack_frame(d, os.path.join(out, "b", fid + ".bin")); print("obs", fid, c, "tiles")
        frames.append({"id": fid, "t": t.isoformat(), "kind": "obs"})
    # nowcast from last two frames ~step min apart
    fids = sorted(grids); a1 = grids[fids[-1]]; a0 = grids[fids[-2]]
    mins = (dt.datetime.fromisoformat(frames[-1]["t"]) - dt.datetime.fromisoformat(frames[-2]["t"])).total_seconds() / 60
    vy, vx = motion_field(a0, a1, mins)
    t_last = dt.datetime.fromisoformat(frames[-1]["t"])
    rain = np.zeros((350, 700), np.uint8); settled = cells(a1) >= RAIN_DBZ; rain[settled] = 255
    for i in range(1, n_now + 1):
        m = step * i; t = t_last + dt.timedelta(minutes=m); fid = "n" + t.strftime("%Y%m%dT%H%MZ")
        d = os.path.join(T, fid); shutil.rmtree(d, ignore_errors=True)
        an = advect(a1, vy, vx, m)
        hit = (cells(an) >= RAIN_DBZ) & (rain == 0); rain[hit] = i
        c = render_frame(an, d); pack_frame(d, os.path.join(out, "b", fid + ".bin")); print("now", fid, c, "tiles")
        frames.append({"id": fid, "t": t.isoformat(), "kind": "nowcast"})
    # rain.bin: 4-byte big-endian unix time of the last observed frame, then 350x700 uint8:
    # 255 = raining now, k = rain expected within k*step min (k=1..n_now), 0 = none in the next n_now*step min
    import struct
    open(os.path.join(out, "rain.bin"), "wb").write(struct.pack(">I", int(t_last.timestamp())) + rain.tobytes())
    keep = {f["id"] for f in frames}
    for e in os.listdir(T):
        if e not in keep: shutil.rmtree(os.path.join(T, e))
    B = os.path.join(out, "b")
    for e in os.listdir(B):
        if e[:-4] not in keep: os.remove(os.path.join(B, e))
    json.dump({"generated": dt.datetime.now(dt.timezone.utc).isoformat(), "source": "NOAA/NWS MRMS composite reflectivity",
               "minZoom": ZMIN, "maxZoom": ZMAX, "frames": frames}, open(os.path.join(out, "frames.json"), "w"))
    print("done", len(frames), "frames")

if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(); p.add_argument("out"); p.add_argument("--obs", type=int, default=12)
    p.add_argument("--step", type=int, default=10); p.add_argument("--nowcast", type=int, default=6)
    a = p.parse_args(); main(a.out, a.obs, a.step, a.nowcast)
