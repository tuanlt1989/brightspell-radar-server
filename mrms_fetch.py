"""MRMS open-data fetch via curl range chunks (robust behind SSL-inspecting / resetting networks)."""
import re, subprocess
BASE = "https://noaa-mrms-pds.s3.amazonaws.com"

def _curl(args, retries=6):
    for a in range(retries):
        r = subprocess.run(["curl", "-sS", "-m", "40"] + args, capture_output=True)
        if r.returncode == 0: return r.stdout
    raise RuntimeError(f"curl failed {args}: {r.stderr[:200]}")

def list_keys(prefix):
    keys, tok = [], None
    while True:
        u = f"{BASE}/?list-type=2&prefix={prefix}" + (f"&continuation-token={tok}" if tok else "")
        t = _curl([u]).decode()
        keys += re.findall(r"<Key>([^<]+)</Key>", t)
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", t)
        if not m: return keys
        from urllib.parse import quote
        tok = quote(m.group(1), safe="")

def fetch(key, chunk=262144):
    url = f"{BASE}/{key}"
    n = int(re.search(rb"(?i)content-length: (\d+)", _curl(["-I", url])).group(1))
    out = bytearray()
    while len(out) < n:
        out += _curl(["-r", f"{len(out)}-{min(n, len(out)+chunk)-1}", url])
    return bytes(out)
