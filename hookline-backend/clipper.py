"""
clipper.py — Cut and transcode video clips using ffmpeg.

Why transcode instead of stream-copy?
  YouTube DASH streams are often encoded with AV1 (codec tag av01), which is
  not universally supported in <video> elements — Safari rejects it entirely,
  and Chrome on Windows may fail depending on hardware decoder availability.
  We re-encode to H.264/AAC which plays everywhere, at the cost of ~2-3 s of
  CPU time per clip.

ffmpeg argument order matters:
  -ss before -i  → fast keyframe seek (input seek), then -t for duration.
  Placing -ss after -i is a slow output seek and also makes -to behave as an
  absolute timestamp rather than a duration.
"""

import subprocess
from pathlib import Path


def cut_clip(
    video_path: Path,
    start: float,
    end: float,
    out_path: Path,
) -> None:
    """Cut and transcode a segment from a video file.

    Transcodes to H.264 video + AAC audio so the clip plays in every browser
    (<video> element, iOS Safari, Android WebView, etc.).

    Args:
        video_path: Path to the source video file.
        start: Start time in seconds.
        end: End time in seconds.
        out_path: Destination path for the output clip (.mp4).

    Raises:
        RuntimeError: If ffmpeg exits with a non-zero return code.
    """
    duration = end - start
    cmd = [
        "ffmpeg",
        "-y",
        "-ss", str(start),          # fast input seek — must be before -i
        "-i", str(video_path),
        "-t", str(duration),        # relative duration, not absolute timestamp
        "-c:v", "libx264",          # H.264 — universally supported in browsers
        "-preset", "fast",          # balance speed vs compression
        "-crf", "23",               # quality: 18=near-lossless, 28=smaller; 23 is default
        "-c:a", "aac",              # AAC audio — universally supported
        "-b:a", "128k",
        "-movflags", "+faststart",  # move moov atom to front for streaming/browser play
        str(out_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"ffmpeg clip extraction failed for {start}s–{end}s:\n{result.stderr}"
        )
