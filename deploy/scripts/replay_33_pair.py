"""Read-only 33 courtyard replay. Run inside the door-monitor container."""
import json
import sqlite3
import statistics
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
from yolox_zoo import YoloX

F = 4
OPEN_PAIR = (125, 128)
DATA = Path("/app/data")
PILOT = Path("/dev/shm/hik401-shadow")


def tracks(path, offset, model, outside):
    # Retain whole-person boxes. Each detection can extend only one trajectory.
    region = (0, 640) if outside else (224, 620)
    start = max(0, -10 - offset)
    raw = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-ss", str(start), "-i", str(path),
        "-t", str(10 - offset - start), "-an", "-vf", f"fps={F},scale=640:360",
        "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"
    ], timeout=35)
    groups = []
    left, right = region
    scale = 640 / (right - left)
    for i, frame in enumerate(np.frombuffer(raw, np.uint8).reshape(-1, 360, 640, 3)):
        t = offset + start + i / F
        canvas = np.full((640, 640, 3), 114, np.float32)
        height = round(360 * scale)
        canvas[:height] = cv2.resize(frame[:, left:right], (640, height))
        points = []
        for x, y, w, h, score, category in model.infer(canvas):
            if category != 0 or score < .23 or h / scale < 34:
                continue
            x, y, w, h = x / scale + left, y / scale, w / scale, h / scale
            crop = frame[max(0, int(y + h * .25)):int(y + h * .58),
                         max(0, int(x + w * .2)):int(x + w * .8)]
            if not crop.size:
                continue
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            hist = cv2.calcHist([hsv], [0, 1], None, [12, 4], [0, 180, 0, 256]).ravel()
            hist = np.sqrt(hist / max(1, hist.sum()))
            red = (((hsv[:, :, 0] < 10) | (hsv[:, :, 0] >= 170))
                   & (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 65))
            points.append((t, float(x + w / 2), float(y + h / 2), float(h), hist,
                           float(red.mean())))
        edges = []
        for g, trail in enumerate(groups):
            tail = trail[-1]
            if t - tail[0] > .51:
                continue
            for p, point in enumerate(points):
                distance = np.hypot(point[1] - tail[1], point[2] - tail[2]) / max(point[3], tail[3])
                if distance < .65 and min(point[3], tail[3]) / max(point[3], tail[3]) > .6:
                    color = float(point[4] @ tail[4])
                    edges.append((float(distance) + .5 * (1 - color), g, p))
        used_groups, used_points = set(), set()
        for _, g, p in sorted(edges):
            if g not in used_groups and p not in used_points:
                groups[g].append(points[p])
                used_groups.add(g)
                used_points.add(p)
        groups.extend([point] for p, point in enumerate(points) if p not in used_points)
    return [trail for trail in groups if len(trail) >= 3]


def summarize(trail):
    first, last = trail[0], trail[-1]
    return {"frames": len(trail), "relative_seconds": [round(first[0], 2), round(last[0], 2)],
            "center_start": [round(first[1]), round(first[2])],
            "center_end": [round(last[1]), round(last[2])],
            "upper_red_fraction_p75": round(float(np.percentile([p[5] for p in trail], 75)), 3)}


def compare(outside, hik, offset):
    results = []
    for a, left in enumerate(outside, 1):
        for b, right in enumerate(hik, 1):
            # Only compare once per sampled frame. Offsets are a sensitivity check.
            samples = []
            for p in left:
                q = min(right, key=lambda item: abs(p[0] + offset - item[0]))
                if abs(p[0] + offset - q[0]) <= .15:
                    samples.append(float(p[4] @ q[4]))
            if len(samples) >= 4:
                results.append((a, b, round(statistics.median(samples), 3), len(samples)))
    return results


def unambiguous_links(edges):
    # Offline thresholds. Require a clear lead for both ends of the same link.
    links = set()
    for a, b, score, _ in edges:
        rivals = [other for x, y, other, _ in edges
                  if (x == a or y == b) and (x, y) != (a, b)]
        if score >= .60 and all(score - rival >= .10 for rival in rivals):
            links.add((a, b))
    return links


def audit(outside, hik):
    offsets = (-1, -.5, 0, .5, 1)
    evidence = [compare(outside, hik, offset) for offset in offsets]
    stable = set.intersection(*(unambiguous_links(edges) for edges in evidence))
    bindings = dict(stable)
    return {
        "sensitivity_offsets_seconds": offsets,
        "edges_by_offset": evidence,
        "outside_tracks": [
            {"track": i, "hik_track": bindings.get(i), "identity": "身份未知"}
            for i in range(1, len(outside) + 1)
        ],
        "unlinked_hik_tracks": [i for i in range(1, len(hik) + 1)
                                if i not in bindings.values()],
    }



def main(hik_original_offset, recovered_outside=None):
    with sqlite3.connect("file:/app/data/events.db?mode=ro", uri=True) as db:
        rows = db.execute("select id,opened_at,clip_path from events where id in (?,?) order by id",
                          OPEN_PAIR).fetchall()
    state = json.loads((PILOT / "status.json").read_text())
    if len(rows) != 2 or any(row[1] != state["opened_at"] for row in rows):
        raise SystemExit("historical clips and preroll do not share the same door-open event")
    cv2.setNumThreads(1)
    model = YoloX("/tmp/vision401/yolox.onnx", confThreshold=.20)
    outside = tracks(recovered_outside or DATA / rows[0][2], 0, model, True)
    original = tracks(DATA / rows[1][2], hik_original_offset, model, False)
    hik = tracks(PILOT / "sample.mp4", -state["before_s"], model, False)
    print(json.dumps({
        "outside_zero_assumed_at_open": True,
        "outside": [summarize(t) for t in outside],
        "hik_original": [summarize(t) for t in original],
        "hik_preroll": [summarize(t) for t in hik],
        "binding_audit": audit(outside, hik),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main(float(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
