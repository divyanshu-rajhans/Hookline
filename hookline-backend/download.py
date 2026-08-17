"""
download.py — Download a YouTube video and extract its audio.

DASH SUPPORT: yt-dlp needs a JS runtime to solve YouTube's nsig token
challenge embedded in DASH CDN URLs (bestvideo+bestaudio formats). We
enable this by passing:
  - js_runtimes = {"node": {}}          → use the installed Node.js runtime
  - remote_components = {"ejs:github"}  → download the EJS nsig solver from
                                           GitHub on first run (cached after)

This is the Python-API equivalent of:
  yt-dlp --js-runtimes node --remote-components ejs:github ...

See: https://github.com/yt-dlp/yt-dlp/wiki/EJS

For 403 on sign-in-only / age-restricted videos: export cookies.txt from
Chrome/Firefox using "Get cookies.txt LOCALLY" → place at
hookline-backend/cookies.txt. Do NOT use cookiesfrombrowser — Chrome 127+
uses app-bound DPAPI encryption that yt-dlp cannot read outside the browser.
"""

import subprocess
from pathlib import Path

import yt_dlp

# Quality label → yt-dlp format selector.
#
# Strategy: prefer DASH (bestvideo+bestaudio) for the best quality, with
# progressive mp4 as the fallback in case the DASH streams are unavailable.
# DASH requires the nsig token to be solved — handled by Node.js + the EJS
# remote component (see js_runtimes / remote_components in ydl_opts below).
#
# Selector breakdown:
#   bestvideo[ext=mp4][height<=X]+bestaudio[ext=m4a]  — DASH, best quality
#   best[ext=mp4][height<=X]                          — progressive fallback
#   best                                              — last-resort fallback
QUALITY_FORMATS: dict[str, str] = {
    "360p":  "bestvideo[ext=mp4][height<=360]+bestaudio[ext=m4a]/best[ext=mp4][height<=360]/best",
    "480p":  "bestvideo[ext=mp4][height<=480]+bestaudio[ext=m4a]/best[ext=mp4][height<=480]/best",
    "720p":  "bestvideo[ext=mp4][height<=720]+bestaudio[ext=m4a]/best[ext=mp4][height<=720]/best",
    "1080p": "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4][height<=1080]/best",
    "best":  "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
}


def download_video(
    youtube_url: str,
    out_dir: Path,
    quality: str = "720p",
) -> tuple[Path, Path]:
    """Download a YouTube video and extract MP3 audio from it.

    Args:
        youtube_url: The full YouTube video URL.
        out_dir: Directory where both the video and audio files will be saved.
        quality: One of '360p', '480p', '720p', '1080p', 'best'.
                 Defaults to '720p' if omitted or unrecognised.

    Returns:
        A tuple of (video_path, audio_path).
    """
    video_path = out_dir / "video.mp4"
    audio_path = out_dir / "audio.mp3"

    # Cookies file — export from your browser using "Get cookies.txt LOCALLY".
    # Place the exported file at hookline-backend/cookies.txt.
    # See: https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp
    _cookies_path = Path(__file__).parent / "cookies.txt"

    fmt = QUALITY_FORMATS.get(quality, QUALITY_FORMATS["720p"])

    ydl_opts = {
        "format": fmt,
        "outtmpl": str(video_path),
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        # Solve YouTube's nsig token challenge so DASH streams don't 403.
        # Equivalent to CLI: --js-runtimes node --remote-components ejs:github
        "js_runtimes": {"deno": {"path": None}, "node": {"path": None}},
        "remote_components": ["ejs:github"],
        # Retry on transient network errors.
        "retries": 3,
        "extractor_retries": 3,
        "fragment_retries": 3,
    }

    # Use cookies.txt if present — required for age-restricted / sign-in-only
    # videos. NOTE: cookiesfrombrowser is intentionally NOT used — Chrome 127+
    # uses app-bound DPAPI encryption that yt-dlp cannot decrypt outside the
    # browser process.
    if _cookies_path.exists():
        ydl_opts["cookiefile"] = str(_cookies_path)

    print("YDL OPTS:", ydl_opts)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([youtube_url])

    # Fallback: yt-dlp sometimes alters the filename (e.g. appending video ID).
    if not video_path.exists():
        mp4_files = list(out_dir.glob("*.mp4"))
        if not mp4_files:
            raise FileNotFoundError(
                f"yt-dlp finished but no .mp4 file found in {out_dir}. "
                "Try updating yt-dlp: pip install -U yt-dlp"
            )
        video_path = mp4_files[0]

    # --- Extract audio --------------------------------------------------------
    # MP3 at 32 kbps mono — ~0.24 MB/min, well under Groq's 25 MB API limit.
    # PCM WAV is ~1.9 MB/min and would exceed the limit for videos over ~13 min.
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-b:a", "32k",
        str(audio_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"ffmpeg audio extraction failed:\n{result.stderr}"
        )

    return video_path, audio_path
