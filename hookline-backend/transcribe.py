"""
transcribe.py — Transcribe audio using Groq's Whisper-large-v3.

NOTE: groq SDK v0.12.x always casts the transcription response to the bare
`Transcription` model (which only has `.text`). Using `with_raw_response`
gives us the raw HTTP body so we can parse `segments` from the verbose_json
payload ourselves.
"""

import csv
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from groq import Groq


_MAX_RETRIES = 3
_RETRY_DELAY = 5  # seconds, doubles each attempt
_TRANSCRIPTION_WORKERS = 2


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

    with tempfile.TemporaryDirectory(prefix="hookline-transcribe-") as tmp:
        return _transcribe_file(client, audio_path, Path(tmp), 0.0)


def _transcribe_file(client: Groq, audio_path: Path, tmp: Path, offset: float) -> dict:
    if audio_path.stat().st_size > 20_000_000:
        return _transcribe_chunks(client, audio_path, tmp, offset)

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
                if getattr(exc, "status_code", None) == 413:
                    if audio_path.parent.name.startswith("chunks-"):
                        raise RuntimeError("A compressed audio chunk exceeds the transcription provider's size limit") from exc
                    return _transcribe_chunks(client, audio_path, tmp, offset)
                if getattr(exc, "status_code", None) in {400, 404, 422}:
                    break  # A different model may accept the request.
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
                "start": float(seg.get("start", 0)) + offset,
                "end": float(seg.get("end", 0)) + offset,
                "text": str(seg.get("text", "")).strip(),
            }
        )

    return {
        "full_text": full_text,
        "segments": segments,
    }


def _transcribe_chunks(client: Groq, audio_path: Path, tmp: Path, offset: float) -> dict:
    """Compress and split long audio, keeping timestamps on the original timeline."""
    with tempfile.TemporaryDirectory(dir=tmp, prefix="chunks-") as chunk_dir:
        directory = Path(chunk_dir)
        pattern = directory / "chunk_%05d.mp3"
        segment_list = directory / "segments.csv"
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(audio_path), "-vn",
             "-ac", "1", "-ar", "16000", "-b:a", "32k", "-f", "segment",
             "-segment_time", "600", "-reset_timestamps", "1",
             "-segment_list", str(segment_list), "-segment_list_type", "csv", str(pattern)],
            capture_output=True, text=True,
        )
        if result.returncode:
            raise RuntimeError(f"Could not split audio for transcription: {result.stderr}")
        with segment_list.open(newline="", encoding="utf-8") as listing:
            chunks = [(directory / row[0], float(row[1])) for row in csv.reader(listing)]
        if not chunks:
            raise RuntimeError("Could not split audio for transcription: no chunks produced")
        if len(chunks) == 1 and chunks[0][0].stat().st_size >= audio_path.stat().st_size:
            raise RuntimeError("Audio is too large for the transcription provider even after compression")

        def transcribe_chunk(chunk: tuple[Path, float]) -> dict:
            path, chunk_offset = chunk
            return _transcribe_file(client, path, directory, offset + chunk_offset)

        texts, segments = [], []
        with ThreadPoolExecutor(max_workers=_TRANSCRIPTION_WORKERS) as executor:
            for data in executor.map(transcribe_chunk, chunks):
                texts.append(data["full_text"].strip())
                segments.extend(data["segments"])
        return {"full_text": " ".join(text for text in texts if text), "segments": segments}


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
