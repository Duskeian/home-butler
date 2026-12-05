"""Local study-camera NAS sampler for the weather probe."""
import statistics
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

STUDY_NAS = Path("/camera_rec/xiaomi_camera_videos/607ea42df0a4")
STUDY_TZ = timezone(timedelta(hours=8))
STUDY_MAX_AGE = 240


def study_weather_sample(now):
    local = datetime.fromtimestamp(now, STUDY_TZ)
    segments = []
    for hour in (local, local - timedelta(hours=1)):
        folder = STUDY_NAS / hour.strftime("%Y%m%d%H")
        for path in folder.glob("*.mp4"):
            match = re.fullmatch(r"\d{2}M\d{2}S_(\d{10})\.mp4", path.name)
            if match:
                recorded = int(match[1])
                if 0 <= now - recorded <= STUDY_MAX_AGE:
                    segments.append((recorded, path))
    if not segments:
        return {"status": "stale_or_missing"}
    for recorded, path in sorted(segments, reverse=True)[:2]:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", "3",
             "-i", str(path), "-map", "0:v:0", "-an", "-vf", "fps=1,scale=96:54",
             "-frames:v", "3", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"],
            capture_output=True, timeout=5,
        )
        size = 96 * 54
        if result.returncode or len(result.stdout) != 3 * size:
            continue
        frames = [result.stdout[i:i + size] for i in range(0, 3 * size, size)]
        return {
            "status": "ok",
            "recorded_at": recorded,
            "age_s": now - recorded,
            "median_luma": round(statistics.median(result.stdout), 1),
            "dark_fraction": round(sum(value < 32 for value in result.stdout) / (3 * size), 3),
            "mean_frame_change": round(
                sum(abs(a - b) for first, second in zip(frames, frames[1:])
                    for a, b in zip(first, second)) / (2 * size), 2
            ),
        }
    return {"status": "undecodable"}


