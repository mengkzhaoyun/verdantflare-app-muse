"""Measure delivered media locally. Never infer model capabilities from an output."""
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


_FIELDS = ("stream=codec_name,codec_type,width,height,sample_aspect_ratio,nb_frames,"
           "nb_read_frames,duration,channels:stream_disposition=attached_pic:"
           "stream_side_data=rotation:format_tags=major_brand")


def _positive(value):
    if type(value) not in (int, str) or not str(value).isdigit() or int(value) <= 0:
        raise ValueError
    return int(value)


def _codec(stream):
    name = stream["codec_name"]
    if not isinstance(name, str) or not name or name == "unknown":
        raise ValueError
    return name


def _measure(report):
    streams = report["streams"]
    video, = (s for s in streams if s["codec_type"] == "video"
              and not s.get("disposition", {}).get("attached_pic"))
    width, height = _positive(video["width"]), _positive(video["height"])
    frames = _positive(video["nb_read_frames"])
    if video.get("nb_frames", "N/A") != "N/A" and frames != _positive(video["nb_frames"]):
        raise ValueError
    duration_ms = round(Fraction(video["duration"]) * 1000)
    if duration_ms <= 0:
        raise ValueError
    sar = video.get("sample_aspect_ratio", "N/A")
    ratio = Fraction(width, height)
    if sar not in ("N/A", "0:1"):
        ratio *= Fraction(sar.replace(":", "/"))
    rotations = [item["rotation"] for item in video.get("side_data_list", []) if "rotation" in item]
    rotation = rotations[0] if rotations else 0
    if len(rotations) > 1 or type(rotation) is not int or rotation % 90 or ratio <= 0:
        raise ValueError
    if rotation % 180:
        ratio = 1 / ratio
    audio = [dict(codec=_codec(s), channels=_positive(s["channels"]),
                  frames=_positive(s["nb_read_frames"])) for s in streams if s["codec_type"] == "audio"]
    return dict(width=width, height=height, rotation=rotation % 360, frames=frames,
                aspect_ratio=f"{ratio.numerator}:{ratio.denominator}", duration_ms=duration_ms,
                codec=_codec(video), audio_tracks=audio)


def inspect_video(data):
    """Decode a private temporary MP4. Disallow network protocols and external media."""
    if not isinstance(data, bytes) or len(data) < 16 or data[4:8] != b"ftyp" or data[8:12] == b"qt  ":
        raise ValueError("invalid_video")
    executable = shutil.which("ffprobe")
    if not executable:
        raise ValueError("video_probe_unavailable")
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "original.mp4"
            path.write_bytes(data)
            result = subprocess.run(
                [executable, "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
                 "-enable_drefs", "0", "-count_frames", "-show_entries", _FIELDS,
                 "-of", "json", str(path)], stdin=subprocess.DEVNULL, capture_output=True,
                timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env={k: os.environ[k] for k in ("SystemRoot", "PATH", "TEMP", "TMP") if k in os.environ})
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("video_probe_unavailable") from None
    if result.returncode or result.stderr.strip():
        raise ValueError("invalid_video")
    try:
        report = json.loads(result.stdout)
        if report["format"]["tags"]["major_brand"] != data[8:12].decode("ascii"):
            raise ValueError
        return _measure(report)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        raise ValueError("invalid_video") from None


def first_frame_similarity(source, video):
    """Measure one WebP/MP4 pair without altering either original or assigning a pass grade."""
    import re
    from muse_image import inspect_image

    image = inspect_image(source, "image/webp")
    film = inspect_video(video)
    width, height = film["width"], film["height"]
    if (image["orientation"] != 1 or film["rotation"] != 0 or
            image["aspect_ratio"] != film["aspect_ratio"] or
            Fraction(width, height) != Fraction(image["width"], image["height"])):
        raise ValueError("incompatible_frame_geometry")
    executable = shutil.which("ffmpeg")
    if not executable:
        raise ValueError("frame_comparison_unavailable")
    filters = (f"[0:v]scale={width}:{height}:flags=lanczos,format=yuv420p[ref];"
               "[1:V:0]trim=end_frame=1,setpts=PTS-STARTPTS,format=yuv420p[v];"
               "[v][ref]ssim=stats_file=-:shortest=1[out]")
    try:
        with tempfile.TemporaryDirectory() as folder:
            still, movie = Path(folder) / "frame.webp", Path(folder) / "original.mp4"
            still.write_bytes(source)
            movie.write_bytes(video)
            process = subprocess.run(
                [executable, "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                 "-f", "webp_pipe", "-i", str(still), "-protocol_whitelist", "file", "-enable_drefs", "0",
                 "-f", "mov", "-i", str(movie), "-filter_complex", filters, "-map", "[out]",
                 "-frames:v", "1", "-f", "null", "-"],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env={k: os.environ[k] for k in ("SystemRoot", "PATH", "TEMP", "TMP") if k in os.environ})
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("frame_comparison_unavailable") from None
    match = re.fullmatch(rb"n:1 [^\r\n]* All:(-?\d+\.\d+) \([^\r\n]*\)", process.stdout.strip())
    if process.returncode or process.stderr.strip() or not match or not -1 <= float(match[1]) <= 1:
        raise ValueError("frame_comparison_failed")
    return dict(ssim=float(match[1]), frame_index=0, width=width, height=height,
                aspect_ratio=film["aspect_ratio"], duration_ms=film["duration_ms"],
                frames=film["frames"], audio_tracks=film["audio_tracks"])
