"""
main.py — Hookline FastAPI application.

Pipeline stages per job:
  queued → downloading → transcribing → scoring → clipping → uploading → done
  Any stage can transition to: failed

CORS: Origins are loaded from the CORS_ORIGINS env var (comma-separated).
Fallback: http://localhost:3000
Without this middleware the browser will silently fail with "Failed to fetch"
because Next.js runs on a different origin to FastAPI.
"""

import logging
import os
import re
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from hmac import compare_digest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from httpx import RequestError
from postgrest.exceptions import APIError
from pydantic import BaseModel, field_validator

# Load .env before importing modules that read env vars at call time
load_dotenv()

from clipper import cut_clip
from download import download_video
from exports import router as exports_router
from scorer import score_clips
from storage import save_job_status, upload_clip
from transcribe import format_transcript_for_llm, transcribe_audio
from trials import free_job_trial

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(title="Hookline API", version="1.0.0")
app.include_router(exports_router)

_raw_origins = os.environ.get("CORS_ORIGINS", "http://localhost:3000")
_allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestError)
async def storage_connection_error(request: Request, exc: RequestError) -> JSONResponse:
    logging.getLogger(__name__).error("Storage connection failed: %s", type(exc).__name__)
    return JSONResponse(
        status_code=503,
        content={
            "detail": (
                "Cannot connect to Supabase. Check that the project is active, "
                "SUPABASE_URL is correct, and the backend has network access."
            )
        },
    )


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------


class CreateJobRequest(BaseModel):
    youtube_url: str
    quality: str = "720p"  # one of: 360p, 480p, 720p, 1080p, best

    @field_validator("youtube_url")
    @classmethod
    def single_youtube_video(cls, value: str) -> str:
        url = urlsplit(value.strip())
        host = url.netloc.lower()
        video_id = ""
        if url.scheme in {"http", "https"}:
            if host == "youtu.be":
                video_id = url.path.removeprefix("/")
            elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
                if url.path == "/watch":
                    video_id = parse_qs(url.query).get("v", [""])[0]
                elif url.path.startswith(("/shorts/", "/live/")):
                    video_id = url.path.rsplit("/", 1)[-1]
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise ValueError("Enter a link to a single YouTube video.")
        return f"https://www.youtube.com/watch?v={video_id}"


class CreateJobResponse(BaseModel):
    job_id: str


def _missing_job_quality(exc: APIError) -> bool:
    return exc.code in {"42703", "PGRST204"} and "quality" in (exc.message or "").lower()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.post("/jobs", response_model=CreateJobResponse, status_code=202)
def create_job(
    body: CreateJobRequest,
    background_tasks: BackgroundTasks,
    x_hookline_job_password: str | None = Header(default=None),
    x_hookline_trial_visitor: uuid.UUID | None = Header(default=None),
) -> CreateJobResponse:
    """Create a new processing job and start the pipeline in the background."""
    expected = os.environ.get("HOOKLINE_JOB_PASSWORD")
    if not expected:
        raise HTTPException(status_code=503, detail="Job creation is disabled until a job password is configured.")
    if x_hookline_job_password is not None:
        if not compare_digest(x_hookline_job_password.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(status_code=403, detail="Enter the correct job password to create or retry a job.")
        allowance = nullcontext()
    elif x_hookline_trial_visitor is not None:
        allowance = free_job_trial(x_hookline_trial_visitor)
    else:
        raise HTTPException(status_code=403, detail="Enter the correct job password to create or retry a job.")

    job_id = str(uuid.uuid4())

    job_data = {"youtube_url": body.youtube_url}
    with allowance:
        try:
            save_job_status(job_id, "queued", {**job_data, "quality": body.quality})
        except APIError as exc:
            if not _missing_job_quality(exc):
                raise
            save_job_status(job_id, "queued", job_data)

    background_tasks.add_task(
        process_job, job_id, body.youtube_url, body.quality,
        allow_cookies=x_hookline_job_password is not None,
    )

    return CreateJobResponse(job_id=job_id)


@app.get("/jobs")
async def list_jobs() -> list[dict]:
    """Return the 20 most recent jobs for the history panel."""
    from storage import _get_client

    client = _get_client()
    fields = "id, status, youtube_url, clips, created_at"

    def fetch_jobs(columns: str) -> list[dict]:
        return (
            client.table("jobs")
            .select(columns)
            .order("created_at", desc=True)
            .limit(20)
            .execute()
        ).data

    try:
        return fetch_jobs(f"{fields}, quality")
    except APIError as exc:
        if not _missing_job_quality(exc):
            raise
        return fetch_jobs(fields)


@app.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    """Return the current state of a job from Supabase."""
    from storage import _get_client

    client = _get_client()
    result = client.table("jobs").select("*").eq("id", job_id).execute()

    if not result.data:
        raise HTTPException(status_code=404, detail="Job not found")

    return result.data[0]


# ---------------------------------------------------------------------------
# Background pipeline
# ---------------------------------------------------------------------------


def process_job(job_id: str, youtube_url: str, quality: str = "720p", *, allow_cookies: bool = True) -> None:
    """Run the full Hookline pipeline for a single job.

    Runs inside a temporary directory that is cleaned up automatically on exit.
    Supabase is updated at every stage so the frontend can show live progress.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)

        try:
            # 1. Download
            save_job_status(job_id, "downloading", {"youtube_url": youtube_url})
            video_path, audio_path = download_video(youtube_url, tmp, quality, allow_cookies=allow_cookies)

            # 2. Transcribe
            save_job_status(job_id, "transcribing", {"youtube_url": youtube_url})
            transcript_data = transcribe_audio(audio_path)
            segments = transcript_data["segments"]

            # Derive video duration from last segment end time
            video_duration = segments[-1]["end"] if segments else 0.0
            formatted_transcript = format_transcript_for_llm(segments)

            # 3. Score
            save_job_status(
                job_id,
                "scoring",
                {
                    "youtube_url": youtube_url,
                    "transcript": transcript_data,
                },
            )
            scored_clips = score_clips(formatted_transcript, video_duration)

            if not scored_clips:
                raise ValueError("LLM returned zero valid clip candidates.")

            # 4. Cut clips
            save_job_status(
                job_id,
                "clipping",
                {"youtube_url": youtube_url},
            )
            clip_paths: list[tuple[int, Path, dict]] = []
            for i, clip in enumerate(scored_clips):
                out_path = tmp / f"clip_{i}.mp4"
                cut_clip(video_path, clip["start"], clip["end"], out_path)
                clip_paths.append((i, out_path, clip))

            # 5. Upload clips
            save_job_status(
                job_id,
                "uploading",
                {"youtube_url": youtube_url},
            )

            def upload_result(entry: tuple[int, Path, dict]) -> dict:
                i, out_path, clip = entry
                return {
                    "url": upload_clip(out_path, job_id, i),
                    "start": clip["start"],
                    "end": clip["end"],
                    "score": clip["score"],
                    "reason": clip["reason"],
                }

            with ThreadPoolExecutor(max_workers=2) as executor:
                final_clips = list(executor.map(upload_result, clip_paths))

            # 6. Done
            save_job_status(
                job_id,
                "done",
                {
                    "youtube_url": youtube_url,
                    "clips": final_clips,
                },
            )

        except Exception as exc:  # noqa: BLE001
            save_job_status(
                job_id,
                "failed",
                {
                    "youtube_url": youtube_url,
                    "error": str(exc),
                },
            )
            # Re-raise so uvicorn logs the traceback for debugging
            raise
