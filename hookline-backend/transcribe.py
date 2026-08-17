"""
transcribe.py — Transcribe audio using Groq's Whisper-large-v3.

NOTE: groq SDK v0.12.x always casts the transcription response to the bare
`Transcription` model (which only has `.text`). Using `with_raw_response`
gives us the raw HTTP body so we can parse `segments` from the verbose_json
payload ourselves.
"""

import os
import time
from pathlib import Path

from groq import Groq


_MAX_RETRIES = 3
_RETRY_DELAY = 5  # seconds, doubles each attempt


def transcribe_audio(audio_path: Path) -> dict:
    """Transcribe audio and return structured segments.

    Args:
        audio_path: Path to the audio file (WAV, mono 16 kHz recommended).

    Returns:
        dict with keys:
          - "full_text": complete transcript string
          - "segments": list of {"start": float, "end": float, "text": str}
    """
    client = Groq(api_key=os.environ["GROQ_API_KEY"])

    if not audio_path.exists():
        raise FileNotFoundError(f"Audio file not found at {audio_path}")
    if audio_path.stat().st_size == 0:
        raise ValueError(f"Extracted audio file is empty (0 bytes): {audio_path}")

    last_err = None
    data: dict | None = None
    models_to_try = ["whisper-large-v3-turbo", "whisper-large-v3"]

    for model_name in models_to_try:
        for attempt in range(_MAX_RETRIES):
            try:
                with open(audio_path, "rb") as audio_file:
                    # Use with_raw_response so we can parse the full verbose_json
                    # payload (segments, words, etc.) which the SDK's Transcription
                    # model drops because it only exposes `.text`.
                    http_response = client.audio.transcriptions.with_raw_response.create(
                        file=(audio_path.name, audio_file),
                        model=model_name,
                        response_format="verbose_json",
                        timestamp_granularities=["segment"],
                    )
                data = http_response.json()  # type: ignore[assignment]
                break  # success
            except Exception as exc:
                last_err = exc
                if attempt < _MAX_RETRIES - 1:
                    wait = _RETRY_DELAY * (2 ** attempt)
                    print(
                        f"[transcribe] Groq error using {model_name} (attempt {attempt+1}/{_MAX_RETRIES}), "
                        f"retrying in {wait}s: {exc}"
                    )
                    time.sleep(wait)
        if data is not None:
            break
    else:
        raise RuntimeError(
            f"Transcription failed after trying models {models_to_try}: {last_err}"
        ) from last_err

    full_text: str = data.get("text", "")
    raw_segments: list = data.get("segments", [])

    segments = []
    for seg in raw_segments:
        segments.append(
            {
                "start": float(seg.get("start", 0)),
                "end": float(seg.get("end", 0)),
                "text": str(seg.get("text", "")).strip(),
            }
        )

    return {
        "full_text": full_text,
        "segments": segments,
    }


def format_transcript_for_llm(segments: list[dict]) -> str:
    """Format transcript segments into a timestamped string for the LLM.

    Example output line:
        [12.4s - 15.1s] And that's why I believe this changes everything.

    Args:
        segments: List of segment dicts with "start", "end", "text" keys.

    Returns:
        Multi-line string suitable for inclusion in an LLM prompt.
    """
    lines = []
    for seg in segments:
        start = seg["start"]
        end = seg["end"]
        text = seg["text"]
        lines.append(f"[{start:.1f}s - {end:.1f}s] {text}")
    return "\n".join(lines)
