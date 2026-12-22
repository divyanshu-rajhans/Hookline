"""Download generated clips and export trimmed copies."""

import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from starlette.background import BackgroundTask

from clipper import cut_clip

router = APIRouter(prefix="/clips")


class TrimRequest(BaseModel):
    url: str
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_range(self):
        if self.end <= self.start:
            raise ValueError("End time must be after start time")
        return self


def validate_clip_url(url: str) -> None:
    base = os.environ.get("SUPABASE_URL", "").rstrip("/")
    bucket = os.environ.get("SUPABASE_CLIPS_BUCKET", "clips")
    prefix = f"{base}/storage/v1/object/public/{bucket}/"
    # Only fetch files produced by this application's upload_clip helper.
    if not base or not url.startswith(prefix) or not re.fullmatch(
        r"[0-9a-fA-F-]{36}/clip_\d+\.mp4", url[len(prefix):]
    ):
        raise HTTPException(status_code=400, detail="Invalid generated clip URL")


def export_clip(url: str, trim: TrimRequest | None = None) -> FileResponse:
    validate_clip_url(url)
    tmp = tempfile.TemporaryDirectory(prefix="hookline-export-")
    try:
        source = Path(tmp.name) / "source.mp4"
        with httpx.stream("GET", url, timeout=60, follow_redirects=False) as response:
            if response.status_code != 200:
                raise HTTPException(status_code=502, detail="Could not retrieve the generated clip. Try again later.")
            with source.open("wb") as output:
                for chunk in response.iter_bytes():
                    output.write(chunk)

        output_path = source
        suffix = ""
        if trim is not None:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(source)],
                capture_output=True, text=True, timeout=30,
            )
            try:
                duration = float(probe.stdout.strip())
            except ValueError:
                duration = 0
            if probe.returncode or not math.isfinite(duration) or duration <= 0:
                raise HTTPException(status_code=422, detail="Could not read the clip duration")
            if trim.start >= duration or trim.end > duration + 0.1:
                raise HTTPException(status_code=422, detail="Trim times must be within the generated clip")
            output_path = Path(tmp.name) / "trimmed.mp4"
            cut_clip(source, trim.start, min(trim.end, duration), output_path)
            suffix = f"-trim-{trim.start:g}-{trim.end:g}"

        # Include the job ID so clips from different jobs have distinct filenames.
        job_id, clip_name = url.rsplit("/", 2)[-2:]
        filename = f"hookline-{job_id[:8]}-{Path(clip_name).stem}{suffix}.mp4"
        return FileResponse(
            output_path, media_type="video/mp4", filename=filename,
            background=BackgroundTask(tmp.cleanup),
        )
    except httpx.RequestError as exc:
        tmp.cleanup()
        raise HTTPException(status_code=502, detail="Cannot reach clip storage. Please try again.") from exc
    except (FileNotFoundError, RuntimeError, subprocess.TimeoutExpired) as exc:
        tmp.cleanup()
        raise HTTPException(status_code=500, detail="Could not trim the clip. Check that FFmpeg and ffprobe are installed.") from exc
    except Exception:
        tmp.cleanup()
        raise


@router.get("/download")
def download_clip(url: str) -> FileResponse:
    return export_clip(url)


@router.post("/trim")
def trim_clip(body: TrimRequest) -> FileResponse:
    return export_clip(body.url, body)
