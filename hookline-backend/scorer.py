"""
scorer.py — Score transcript segments for viral clip potential using a Groq LLM.

Chunking strategy
-----------------
Groq's free tier caps at 8 000 TPM. A full long-form transcript easily exceeds
that in a single call. To stay within the limit we:
  1. Split the timestamped transcript lines into time-based chunks (default 5 min
     of video content each — empirically ~500-2500 tokens per chunk).
  2. Score up to two chunks at a time, spacing out request starts.
  3. Merge all candidate clips from all chunks, sort globally by score desc,
     deduplicate overlapping clips, and return the top 3-6 overall.
"""

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from groq import Groq

_SYSTEM_PROMPT = """You are a social-media content strategist who specialises in identifying
short-form viral clips from long-form video transcripts.

Given a timestamped transcript, identify 3-6 segments that would work as
standalone hooks for TikTok / Instagram Reels / YouTube Shorts.

Each segment MUST:
- Be 30-90 seconds long (use start/end times from the transcript).
- Have a strong opening line that works without prior context.
- Be self-contained -- no unresolved references like "as I mentioned earlier."
- Feature at least one of: emotional peak, surprising/controversial statement,
  a complete mini-story arc, or a clear actionable insight.
- Have start and end times that exactly match timestamp values that appear in
  the provided transcript. Do NOT invent timestamps outside the transcript range.

Return ONLY a valid JSON array -- no markdown fences, no explanation, no preamble.
Format:
[
  {"start": <float>, "end": <float>, "score": <int 1-10>, "reason": "<why this clip works>"},
  ...
]
"""

# Each chunk covers this many seconds of video content.
# At ~0.4 tokens/second of speech, 5 min ~= 500-2500 tokens of transcript text,
# which -- combined with the system prompt (~200 tokens) and user message
# overhead -- comfortably fits under 6000 tokens per call (well under the
# 8000 TPM free-tier cap).
_CHUNK_SECONDS = 300  # 5 minutes

# Minimum spacing between starting chunks, even when their calls overlap.
_CHUNK_START_INTERVAL = 1.5  # seconds
_SCORING_WORKERS = 2

_MAX_RETRIES = 3
_RETRY_DELAY = 5  # seconds, doubles each attempt

# Top-N clips to return after globally ranking across all chunks.
_TOP_CLIPS_MIN = 3
_TOP_CLIPS_MAX = 6

# Model IDs confirmed live from groq.models.list().
# Ordered: non-reasoning models first (they don't burn tokens on hidden chain-of-thought),
# then the reasoning model as a last resort with extra token budget.
# Excludes: whisper/tts (canopylabs/orpheus-*), safeguard, prompt-guard, allam (Arabic-only).
_MODELS = [
    "qwen/qwen3.6-27b",      # standard chat model — full token budget for output
    "groq/compound-mini",    # fast lightweight fallback
    "openai/gpt-oss-120b",   # reasoning model — uses ~900 tokens on chain-of-thought;
                             # kept as last resort with increased max_tokens
]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _split_into_chunks(transcript_text: str) -> list[str]:
    """Split timestamped transcript lines into ~_CHUNK_SECONDS-wide time windows.

    Each line is expected to have the format produced by format_transcript_for_llm:
        [<start>s - <end>s] <text>

    Lines that cannot be parsed are grouped with the previous chunk.
    """
    lines = [ln for ln in transcript_text.splitlines() if ln.strip()]
    if not lines:
        return []

    chunks: list[list[str]] = []
    current_chunk: list[str] = []
    chunk_start_time: float = 0.0

    for line in lines:
        # Extract start time from the "[Xs - Ys] ..." pattern.
        m = re.match(r"\[(\d+(?:\.\d+)?)s", line)
        start_time = float(m.group(1)) if m else None

        if not current_chunk:
            chunk_start_time = start_time if start_time is not None else 0.0
            current_chunk.append(line)
        elif start_time is not None and (start_time - chunk_start_time) >= _CHUNK_SECONDS:
            # This line starts a new time window -- flush the current chunk.
            chunks.append("\n".join(current_chunk))
            chunk_start_time = start_time
            current_chunk = [line]
        else:
            current_chunk.append(line)

    if current_chunk:
        chunks.append("\n".join(current_chunk))

    return chunks


def _call_llm(client: Groq, chunk_text: str, video_duration: float) -> list[dict]:
    """Send one chunk to the LLM and return validated clip candidates."""
    user_message = (
        f"Video duration: {video_duration:.1f} seconds\n\n"
        f"Transcript:\n{chunk_text}"
    )

    last_err = None
    response = None
    successful_model = None

    for model_name in _MODELS:
        for attempt in range(_MAX_RETRIES):
            print(f"[scorer] Attempting API call with model={model_name!r} (attempt {attempt + 1}/{_MAX_RETRIES}) ...")
            try:
                response = client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_message},
                    ],
                    temperature=0.3,
                    max_tokens=4096,  # reasoning models burn ~900 tokens on CoT; 4096 gives room
                )
                finish_reason = response.choices[0].finish_reason
                if finish_reason == "length":
                    # Response was truncated — JSON will be incomplete. Try next model.
                    print(
                        f"[scorer] WARNING: model={model_name!r} truncated response "
                        f"(finish_reason='length'). Discarding and trying next model."
                    )
                    response = None
                    break  # don't retry same model; move to next
                successful_model = model_name
                print(f"[scorer] API call SUCCEEDED with model={model_name!r} (finish_reason={finish_reason!r})")
                break  # success
            except Exception as exc:
                last_err = exc
                print(f"[scorer] API call EXCEPTION with model={model_name!r} (attempt {attempt + 1}/{_MAX_RETRIES}): {type(exc).__name__}: {exc}")
                if getattr(exc, "status_code", None) in {400, 404, 413, 422}:
                    break  # A different model may accept the request.
                if attempt < _MAX_RETRIES - 1:
                    wait = _RETRY_DELAY * (2 ** attempt)
                    print(f"[scorer] Retrying in {wait}s ...")
                    time.sleep(wait)
        if response is not None:
            break
    else:
        print(f"[scorer] All models failed/truncated for chunk, last error: {last_err}")
        return []

    raw = response.choices[0].message.content
    raw = (raw or "").strip()
    safe_raw = raw.encode("ascii", "replace").decode("ascii")
    print(f"[scorer] RAW LLM RESPONSE (model={successful_model!r}):\n{safe_raw}\n---")

    # Strip any accidental markdown code fences the model might have added.
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.MULTILINE)
    raw = re.sub(r"\s*```$", "", raw, flags=re.MULTILINE)

    # Qwen3 and other reasoning models wrap chain-of-thought in <think>...</think>
    # before the actual JSON output. Remove it entirely.
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)

    raw = raw.strip()


    try:
        clips = json.loads(raw)
    except json.JSONDecodeError:
        print(f"[scorer] Chunk returned invalid JSON, skipping. Raw:\n{raw[:200]}")
        return []

    if not isinstance(clips, list):
        print(f"[scorer] Chunk LLM JSON was not a list ({type(clips).__name__}), skipping.")
        return []

    validated: list[dict] = []
    for item in clips:
        try:
            validated.append(
                {
                    "start": float(item["start"]),
                    "end": float(item["end"]),
                    "score": int(item["score"]),
                    "reason": str(item.get("reason", "")),
                }
            )
        except (KeyError, TypeError, ValueError) as exc:
            print(f"[scorer] Skipping malformed clip entry {item!r}: {exc}")

    return validated


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def score_clips(transcript_text: str, video_duration: float) -> list[dict]:
    """Use an LLM to identify and score the best viral clip candidates.

    The transcript is split into ~5-minute chunks and scored individually to
    stay within Groq's 8000 TPM free-tier limit. Results are merged globally
    and the top 3-6 by score are returned.

    Args:
        transcript_text: Formatted transcript string from format_transcript_for_llm().
        video_duration: Total video duration in seconds (used for context).

    Returns:
        List of dicts: [{"start": float, "end": float, "score": int, "reason": str}]
        Sorted by score descending, length 3-6.

    Raises:
        RuntimeError: If every chunk fails to produce any valid candidates.
    """
    client = Groq(api_key=os.environ["GROQ_API_KEY"])

    chunks = _split_into_chunks(transcript_text)
    if not chunks:
        raise ValueError("Transcript text is empty or produced no parseable lines.")

    print(f"[scorer] Transcript split into {len(chunks)} chunk(s) of ~{_CHUNK_SECONDS}s each.")

    start_lock = Lock()
    next_start = 0.0

    def score_chunk(item: tuple[int, str]) -> list[dict]:
        nonlocal next_start
        idx, chunk_text = item
        with start_lock:
            delay = next_start - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            next_start = time.monotonic() + _CHUNK_START_INTERVAL
        print(f"[scorer] Scoring chunk {idx}/{len(chunks)} ...")
        candidates = _call_llm(client, chunk_text, video_duration)
        print(f"[scorer] Chunk {idx} returned {len(candidates)} candidate(s).")
        return candidates

    all_candidates: list[dict] = []
    with ThreadPoolExecutor(max_workers=_SCORING_WORKERS) as executor:
        for candidates in executor.map(score_chunk, enumerate(chunks, start=1)):
            all_candidates.extend(candidates)

    if not all_candidates:
        raise RuntimeError("LLM returned zero valid clip candidates across all chunks.")

    # Global rank: sort by score desc, then deduplicate overlapping time windows,
    # then take top _TOP_CLIPS_MAX while keeping at least _TOP_CLIPS_MIN.
    all_candidates.sort(key=lambda c: c["score"], reverse=True)

    # Simple overlap deduplication: skip a candidate if it overlaps >50% with
    # an already-selected clip.
    selected: list[dict] = []
    for candidate in all_candidates:
        c_start, c_end = candidate["start"], candidate["end"]
        c_dur = max(c_end - c_start, 1.0)
        overlaps = False
        for kept in selected:
            overlap = min(c_end, kept["end"]) - max(c_start, kept["start"])
            if overlap / c_dur > 0.5:
                overlaps = True
                break
        if not overlaps:
            selected.append(candidate)
        if len(selected) >= _TOP_CLIPS_MAX:
            break

    # Guarantee at least _TOP_CLIPS_MIN if possible (may be fewer for short videos).
    if len(selected) < _TOP_CLIPS_MIN and len(all_candidates) > len(selected):
        extras = [c for c in all_candidates if c not in selected]
        selected.extend(extras[: _TOP_CLIPS_MIN - len(selected)])

    print(
        f"[scorer] Final selection: {len(selected)} clip(s) from "
        f"{len(all_candidates)} candidate(s) across {len(chunks)} chunk(s)."
    )
    return selected


