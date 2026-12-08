#!/bin/sh
# One radar cycle. Cron every 10 min:  */10 * * * * /opt/brightspell/server/run_cycle.sh >> /var/log/brightspell.log 2>&1
# R2 free-tier budget: each frame is ONE bundled object (b/<frame>.bin), so a cycle writes ~1 new observed + 6 nowcast + frames.json = 8 PUTs
# => 8 x 4320 cycles/mo = ~35k Class A ops/month (free tier: 1,000,000). Storage ~25 frames x 0.7MB = ~20MB (free: 10GB).
set -e
cd "$(dirname "$0")"
OUT=out
PY=${PY:-../.venv/bin/python}
$PY radar_pipeline.py "$OUT" --obs 12 --step 10 --nowcast 6
$PY publish_r2.py "$OUT"
