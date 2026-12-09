"""Sync pipeline output to Cloudflare R2 via wrangler (no rclone needed). Uploads new bundles b/<frame>.bin, frames.json last.
Usage: python publish_r2.py OUT_DIR   (nowcast bundles are re-uploaded each run; observed ones only if missing remotely = tracked in out/.uploaded)"""
import json, os, subprocess, sys
out = sys.argv[1]; B = "brightspell-radar"; W = os.environ.get("WRANGLER", "npx wrangler")
st = os.path.join(out, ".uploaded"); done = set(open(st).read().split()) if os.path.exists(st) else set()
def put(key, path, ct, cc):
    subprocess.run(W.split() + ["r2", "object", "put", f"{B}/{key}", "--file", path, "--content-type", ct, "--cache-control", cc, "--remote"], check=True, capture_output=True)
m = json.load(open(os.path.join(out, "frames.json")))
for f in m["frames"]:
    if f["id"] in done: continue
    put(f"b/{f['id']}.bin", os.path.join(out, "b", f["id"] + ".bin"), "application/octet-stream", "public, max-age=3600")
    if f["kind"] == "obs": done.add(f["id"])
put("rain.bin", os.path.join(out, "rain.bin"), "application/octet-stream", "public, max-age=60")
put("frames.json", os.path.join(out, "frames.json"), "application/json", "public, max-age=60")
open(st, "w").write("\n".join(sorted(done)))
print("published", len(m["frames"]), "frames")
