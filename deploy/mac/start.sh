#!/bin/bash
# Start the app on a Mac. Mac defaults (override any by exporting it first):
#   FRC_DEVICE=auto        -> MPS on Apple Silicon (set cpu if an op misbehaves)
#   JEV_URL=""             -> hosted Jev (the local Gemma judge needs CUDA)
#   TEAM_READER=jev        -> needs JEV_TYPESAFE_API_TOKEN; or clef for Cloudflare
cd "$(dirname "$0")/../.."
export FRC_DEVICE="${FRC_DEVICE:-auto}"
export JEV_URL="${JEV_URL-}"
export TEAM_READER="${TEAM_READER:-jev}"
export PYTORCH_ENABLE_MPS_FALLBACK=1
if [ -f /tmp/frc-vision-dev.pid ]; then
  kill -9 "$(cat /tmp/frc-vision-dev.pid)" 2>/dev/null
fi
for pid in $(lsof -ti tcp:8004 -sTCP:LISTEN 2>/dev/null); do
  ps -p "$pid" -o command= | grep -q "web/app.py" && kill -9 "$pid"
done
exec web/start.sh
