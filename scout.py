#!/usr/bin/env python3
"""Per-robot fuel for one qual match, from the command line.

  ./scout 2                      qual 2 of $SCOUT_EVENT
  ./scout 2 4 7 --event 2026oncmp2
  ./scout 2 --jobs 2             run matches in parallel
  ./scout 2 --full               slower, all in-pass analysis on
  ./scout 2 --profile            write where the time went

Prints a table and writes results/<event>/<match_key>.json.
Fuel counts assume 1 point per fuel; confidence is a heuristic (see _confidence).
"""
from __future__ import annotations

import argparse
import subprocess
import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path[:0] = [str(REPO), str(REPO / "web")]
os.chdir(REPO)

FOOTAGE_DIRS = ("data/test_footage", "data/videos", "data/footage")
OUT_DIR = REPO / "results"

# How much to trust points attributed by each method (higher = more direct evidence).
METHOD_TRUST = {
    "solo": 0.95, "soft_solo": 0.8, "balls_only": 0.75, "fire_rate_direct": 0.7,
    "fire_rate_solo_cal": 0.65, "match13_xp": 0.45, "duration_fallback": 0.3, "shot_share": 0.5,
}


class Fail(Exception):
    pass


def _env() -> None:
    from dotenv import load_dotenv
    load_dotenv(REPO / ".env")


def check_jev() -> None:
    token = os.environ.get("JEV_TYPESAFE_API_TOKEN", "").strip()
    if not token:
        raise Fail("JEV_TYPESAFE_API_TOKEN is empty in .env")
    req = urllib.request.Request(
        "https://api.typesafe.ai/v1/systemone", data=b"{}", method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Fail(f"Jev rejected your key (HTTP {e.code}). Fix JEV_TYPESAFE_API_TOKEN in .env.")
    except urllib.error.URLError as e:
        raise Fail(f"can't reach Jev: {e.reason}")


def check_clef() -> None:
    acct = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not acct or not token:
        raise Fail("set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN in .env")
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4/user/tokens/verify",
        headers={"Authorization": f"Bearer {token}"})
    try:
        urllib.request.urlopen(req, timeout=15)
    except urllib.error.HTTPError as e:
        raise Fail(f"Cloudflare rejected your token (HTTP {e.code}). Fix CLOUDFLARE_API_TOKEN in .env.")
    except urllib.error.URLError as e:
        raise Fail(f"can't reach Cloudflare: {e.reason}")


def reader() -> str:
    return os.environ.get("TEAM_READER", "student").strip() or "student"


# Fast mode: analyse at 5 fps (the rate the tracker knobs were tuned at) and skip
# in-pass ball tracking, which the fuel-scoring pass redoes on its own, and skip
# on-screen score OCR (alliance totals come from TBA instead).
FAST_CONFIG = {"floor_fuel_track": False, "airborne_corner_views": False,
               "sam3_track_fps": 5.0}
FAST_ANALYSIS_FPS = "5"


def preflight() -> None:
    r = reader()
    if r == "jev":
        check_jev()
    elif r == "clef":
        check_clef()


async def load_event(event: str) -> None:
    import app

    class _Req:
        async def json(self):
            return {"event_key": event}

    res = await app.load_event(_Req())
    if getattr(res, "status_code", 200) >= 400:
        raise Fail(f"couldn't load {event} from TBA: {res.body.decode()[:200]}")


def find_video(match_key: str, video_key: str | None) -> Path:
    for d in FOOTAGE_DIRS:
        p = REPO / d / f"{match_key}.mp4"
        if p.is_file():
            return p
    if not video_key:
        raise Fail(f"no local video for {match_key} and TBA has no video link")
    out = REPO / "data/videos" / f"{match_key}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    print(f"  downloading {match_key}...")
    os.environ["PATH"] = os.path.expanduser("~/.deno/bin") + os.pathsep + os.environ["PATH"]
    import yt_dlp
    opts = {
        "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        "format_sort": ["res:1080", "vcodec:h264"],
        "merge_output_format": "mp4", "outtmpl": str(out), "quiet": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([f"https://www.youtube.com/watch?v={video_key}"])
    return out


async def run_tracking(match_key: str, fast: bool) -> str:
    import app
    import database

    match = await database.get_match_by_key(match_key)
    if not match:
        raise Fail(f"{match_key} isn't in the schedule")
    video = find_video(match_key, match.get("tba_video_key"))

    job = app.InferenceJob(str(uuid.uuid4()), video, match_key=match_key,
                           config=app.JobConfig({"team_reader": reader(),
                                                 **(FAST_CONFIG if fast else {})}))
    roster = await app._load_db_roster(match_key)
    if roster:
        job.match_teams, job.match_blue_teams, job.match_red_teams = roster
    await app._run_job_serialized(job)
    if job.status != "completed":
        raise Fail(f"tracking failed: {job.error or job.status}")
    return job.job_id


def _confidence(rec: dict, reconciled: bool) -> float:
    pts = rec.get("method_points") or {}
    total = sum(pts.values())
    if total <= 0:
        return 0.9 if rec.get("shooting_s", 0) < 1 else 0.5  # confidently zero vs. unexplained
    trust = sum(METHOD_TRUST.get(m, 0.3) * v for m, v in pts.items()) / total
    return round(trust * (1.0 if reconciled else 0.7), 2)


def score(event: str, match_key: str, replay_id: str) -> dict:
    from scripts.fuel_attribution_batch import analyze_match
    out = OUT_DIR / event / f"{match_key}.attribution.json"
    analyze_match(event, match_key, replay_id, REPO / "frc_scorer.db", out)
    attr = json.loads(out.read_text())["point_attribution"]
    reconciled = bool(attr.get("reconciled_with_tba"))
    robots = [
        {"team": int(r["robot"]) if str(r["robot"]).isdigit() else r["robot"],
         "alliance": r["alliance"],
         "fuel": round(r["total_points"]), "auto": round(r["auto_points"]),
         "teleop": round(r["teleop_points"]),
         "confidence": _confidence(r, reconciled)}
        for r in attr["robots"].values()
    ]
    # An alliance where every robot got the same number means nobody was
    # identified and the total was split evenly: report it, don't pass it off.
    for al in ("red", "blue"):
        mine = [r for r in robots if r["alliance"] == al]
        if len(mine) > 1 and len({(r["fuel"], r["auto"], r["teleop"]) for r in mine}) == 1:
            for r in mine:
                r.update(confidence=0.0, note="no robots identified; alliance total split evenly")
    return {"event": event, "match_key": match_key, "replay_id": replay_id,
            "reconciled_with_tba": reconciled, "robots": robots}


def run_one(event: str, qual: int, jobs: int = 1, fast: bool = True,
            profile: bool = False) -> dict:
    _env()
    if fast:
        os.environ["FRC_ANALYSIS_FPS"] = FAST_ANALYSIS_FPS
        os.environ["FRC_SCORE_OCR"] = "0"
    import torch
    torch.set_num_threads(max(2, (os.cpu_count() or 8) // jobs))
    match_key = f"{event}_qm{qual}"
    (OUT_DIR / event).mkdir(parents=True, exist_ok=True)
    prof = None
    if profile:
        import cProfile
        prof = cProfile.Profile()
        prof.enable()
    t0 = time.time()
    replay_id = asyncio.run(_track(event, match_key, fast))
    t_track = time.time() - t0
    result = score(event, match_key, replay_id)
    result["seconds"] = round(time.time() - t0)
    result["tracking_seconds"] = round(t_track)
    result["fast"] = fast
    if prof:
        prof.disable()
        import io
        import pstats
        buf = io.StringIO()
        pstats.Stats(prof, stream=buf).sort_stats("cumulative").print_stats(40)
        pstats.Stats(prof, stream=buf).sort_stats("tottime").print_stats(30)
        (OUT_DIR / event / f"{match_key}.profile.txt").write_text(buf.getvalue())
    path = OUT_DIR / event / f"{match_key}.json"
    path.write_text(json.dumps(result, indent=1))
    return result


async def _track(event: str, match_key: str, fast: bool) -> str:
    await __import__("database").init_db()
    await load_event(event)
    return await run_tracking(match_key, fast)


def show(r: dict) -> None:
    flag = "" if r["reconciled_with_tba"] else "   (not reconciled with TBA)"
    print(f"\n{r['match_key']}  ({r['seconds']}s, tracking {r['tracking_seconds']}s){flag}")
    print(f"  {'team':>6}  {'all.':<5} {'fuel':>4} {'auto':>4} {'tele':>4}  conf")
    for x in sorted(r["robots"], key=lambda x: (x["alliance"], -x["fuel"])):
        print(f"  {x['team']:>6}  {x['alliance']:<5} {x['fuel']:>4} {x['auto']:>4} "
              f"{x['teleop']:>4}  {x['confidence']:.2f}"
              + ("  (split evenly, not identified)" if x.get("note") else ""))


async def _video_for(match_key: str) -> Path:
    import database
    match = await database.get_match_by_key(match_key)
    if not match:
        raise Fail(f"{match_key} isn't in the schedule")
    return find_video(match_key, match.get("tba_video_key"))


def calibrate(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="scout calibrate",
                                 description="Calibrate a camera from AprilTags across a whole match.")
    ap.add_argument("qual", type=int)
    ap.add_argument("--camera", default="corner_left", help="main, corner_left or corner_right")
    ap.add_argument("--event", default=os.environ.get("SCOUT_EVENT"))
    ap.add_argument("--save", action="store_true", help="save it (default: dry run, just report error)")
    a = ap.parse_args(argv)
    _env()
    a.event = a.event or os.environ.get("SCOUT_EVENT")
    if not a.event:
        print("set --event or SCOUT_EVENT in .env", file=sys.stderr)
        return 2
    mk = f"{a.event}_qm{a.qual}"
    try:
        async def _go():
            await load_event(a.event)
            return await _video_for(mk)
        video = asyncio.run(_go())
    except Fail as e:
        print(f"✖ {e}", file=sys.stderr)
        return 1
    cmd = [sys.executable, "scripts/calibrate_from_match.py", "--video", str(video),
           "--event", a.event, "--camera", a.camera, "--match-key", mk]
    if a.save:
        cmd.append("--save")
    return subprocess.call(cmd, cwd=REPO)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "calibrate":
        return calibrate(sys.argv[2:])
    ap = argparse.ArgumentParser(description="Per-robot fuel for qual matches.")
    ap.add_argument("quals", nargs="+", type=int)
    ap.add_argument("--event", default=os.environ.get("SCOUT_EVENT"))
    ap.add_argument("--jobs", type=int, default=1, help="matches to run at once")
    ap.add_argument("--full", action="store_true", help="disable fast mode")
    ap.add_argument("--profile", action="store_true", help="write a time profile per match")
    a = ap.parse_args()
    _env()
    a.event = a.event or os.environ.get("SCOUT_EVENT")
    if not a.event:
        print("set --event or SCOUT_EVENT in .env", file=sys.stderr)
        return 2
    try:
        preflight()
    except Fail as e:
        print(f"✖ {e}", file=sys.stderr)
        return 1

    failed = 0
    with ProcessPoolExecutor(max_workers=max(1, a.jobs)) as pool:
        futs = {q: pool.submit(run_one, a.event, q, a.jobs, not a.full, a.profile) for q in a.quals}
        for q, f in futs.items():
            try:
                show(f.result())
            except Exception as e:
                failed += 1
                print(f"✖ qm{q}: {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
