"""Candidate recorder for the courtyard's discontinuous Mi Home alarm playlists."""
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

MIJIA_HLS_ARGS = [
    "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
    "-allowed_extensions", "ALL", "-allowed_segment_extensions", "ALL",
    "-extension_picky", "0",
]
MIJIA_ENCODE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
          "-pix_fmt", "yuv420p"]


def split_alarm_playlist(raw):
    """Recognize the vendor profile exercised by the four historical batches."""
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U" or lines[-1] != "#EXT-X-ENDLIST":
        return None
    header, segments = ["#EXTM3U"], []
    duration = None
    discontinuity = False
    for line in lines[1:-1]:
        if line.startswith(("#EXT-X-VERSION:", "#EXT-X-TARGETDURATION:",
                            "#EXT-X-ALLOW-CACHE:", "#EXT-X-KEY:")):
            if segments or duration is not None:
                return None
            header.append(line)
        elif line == "#EXT-X-DISCONTINUITY":
            discontinuity = True
        elif line.startswith("#EXTINF:"):
            if duration is not None:
                return None
            try:
                duration = float(line.split(":", 1)[1].split(",", 1)[0])
            except ValueError:
                return None
            if not math.isfinite(duration) or duration <= 0:
                return None
        elif not line.startswith("#") and urlsplit(line).scheme == "https":
            if duration is None or (segments and not discontinuity):
                return None
            segments.append((duration, line))
            duration, discontinuity = None, False
        else:
            return None
    if duration is not None or not 2 <= len(segments) <= 12:
        return None
    return header, segments


def mijia_ffmpeg(args, timeout):
    # Child stderr can contain signed URLs. Never include it in exceptions.
    result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args],
                            capture_output=True, timeout=timeout)
    return result.returncode == 0


def mijia_video_duration(path):
    if not path.is_file():
        return 0.0
    probe = subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=duration", "-of", "json", str(path),
    ], capture_output=True, timeout=6)
    try:
        duration = float(json.loads(probe.stdout)["streams"][0]["duration"])
    except (ValueError, TypeError, KeyError, IndexError):
        return 0.0
    return duration if math.isfinite(duration) and duration > 0 else 0.0


def recover_segments(profile, folder, output):
    header, segments = profile
    part_durations = []
    for index, (duration, uri) in enumerate(segments):
        playlist = folder / "segment.m3u8"
        playlist.write_text("\n".join([*header, f"#EXT-X-MEDIA-SEQUENCE:{index}",
                                       f"#EXTINF:{duration},", uri, "#EXT-X-ENDLIST", ""]),
                            encoding="utf-8")
        part = folder / f"part-{index}.mp4"
        if not mijia_ffmpeg(["-xerror", *MIJIA_HLS_ARGS, "-i", str(playlist), "-map", "0:v:0",
                       "-an", "-t", str(duration + 0.1),
                             "-vf", "setpts=PTS-STARTPTS,scale=640:360,setsar=1,fps=15", *MIJIA_ENCODE,
                             str(part)], 20):
            raise RuntimeError(f"Mi Home segment {index + 1} did not decode")
        actual = mijia_video_duration(part)
        if actual < duration - min(0.5, duration * 0.25):
            raise RuntimeError(f"Mi Home segment {index + 1} is shorter than expected")
        part_durations.append(actual)
    concat = folder / "segments.txt"
    concat.write_text("".join(f"file 'part-{i}.mp4'\nduration {seconds:.6f}\n"
                              for i, seconds in enumerate(part_durations)),
                      encoding="utf-8")
    if not mijia_ffmpeg(["-f", "concat", "-safe", "1", "-i", str(concat),
                   "-c", "copy", "-movflags", "+faststart", str(output)], 15):
        raise RuntimeError("Mi Home concatenation failed")


def build_mijia_cloud_clip(event_id, raw, clips_dir):
    """Return paths in the same shape as the existing door clip builder."""
    try:
        profile = split_alarm_playlist(raw)
    except ValueError:
        profile = None
    if profile is None:
        raise ValueError("unsupported Mi Home playlist profile")
    expected = sum(duration for duration, _ in profile[1])
    tolerance = min(1.0, expected * 0.1)
    minimum, maximum = expected - tolerance, expected + tolerance
    path = clips_dir / f"evt_{event_id}.mp4"
    thumb = clips_dir / f"evt_{event_id}.jpg"
    with tempfile.TemporaryDirectory(dir=clips_dir, prefix=".mijia-clip-") as temp:
        folder = Path(temp)
        playlist = folder / "input.m3u8"
        playlist.write_text(raw, encoding="utf-8")
        output = folder / "clip.mp4"
        decoded = mijia_ffmpeg([*MIJIA_HLS_ARGS, "-i", str(playlist), "-vf", "scale='min(1280,iw)':-2",
                          *MIJIA_ENCODE, "-c:a", "aac", "-movflags", "+faststart", str(output)], 120)
        if not decoded or not minimum <= mijia_video_duration(output) <= maximum:
            output.unlink(missing_ok=True)
            recover_segments(profile, folder, output)
        if not minimum <= mijia_video_duration(output) <= maximum:
            raise RuntimeError("Mi Home clip duration is inconsistent after recovery")
        picture = folder / "still.jpg"
        has_picture = mijia_ffmpeg(["-ss", "2", "-i", str(output), "-frames:v", "1", "-q:v", "3",
                              str(picture)], 30) and picture.is_file()
        os.replace(output, path)
        if has_picture:
            os.replace(picture, thumb)
    return f"clips/{path.name}", f"clips/{thumb.name}" if has_picture else None


def stage_app_source(app_source, candidate_source):
    """Integrate the candidate into a copy of the current app without starting it."""
    original_call = (
        '    await finalize_clip_and_ai(event_id, "副宅", cam_cfg["door_name"], opened_at, '
        'build_cloud_clip_sync, (event_id, m3u8_text), notify=notify)'
    )
    patched_call = (
        '    clip_builder = build_cloud_clip_sync\n'
        '    if cam_cfg["door_name"] == "副宅外墙(院外)":\n'
        '        clip_builder = build_courtyard_mijia_clip_sync\n'
        + original_call.replace('build_cloud_clip_sync', 'clip_builder')
    )
    anchor = 'async def run_cloud_event('
    if app_source.count(original_call) != 1 or app_source.count(anchor) != 1:
        raise ValueError("production cloud clip call changed")
    wrapper = (
        'def build_courtyard_mijia_clip_sync(event_id, raw):\n'
        '    try:\n'
        '        supported = split_alarm_playlist(raw) is not None\n'
        '    except ValueError:\n'
        '        supported = False\n'
        '    if not supported:\n'
        '        return build_cloud_clip_sync(event_id, raw)\n'
        '    return build_mijia_cloud_clip(event_id, raw, CLIPS_DIR)\n\n\n'
    )
    patched = app_source.replace(original_call, patched_call).replace(
        anchor, candidate_source + '\n\n' + wrapper + anchor, 1)
    compile(patched, 'candidate_app.py', 'exec')
    return patched
