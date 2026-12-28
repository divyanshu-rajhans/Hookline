# Hookline

Hookline turns long YouTube videos into short clips. Paste a video link, choose a quality, and Hookline transcribes the audio and ranks moments that could stand on their own. You can preview the results, trim a selection, and download it as an MP4.

## How it works

1. **Download.** The backend uses yt-dlp to fetch the video and FFmpeg to extract its audio.
2. **Transcribe and score.** Groq Whisper generates a timestamped transcript. A Groq chat model looks for strong openings and self-contained moments, then Hookline ranks the candidates and removes heavily overlapping clips.
3. **Export.** FFmpeg cuts the selected moments into H.264/AAC MP4s. Supabase stores the job history and hosts the generated clips.

Long recordings are processed in chunks. The app shows elapsed time while a job runs and lets you retry failed jobs from History.

## Tech stack

| Layer | Tools |
| --- | --- |
| Frontend | Next.js App Router, React, TypeScript, Tailwind CSS, Lucide |
| Backend | Python, FastAPI, Uvicorn |
| Video and audio | yt-dlp, FFmpeg, ffprobe |
| AI | Groq API, Whisper Large V3 Turbo with a Large V3 fallback, Groq chat models for scoring |
| Database and file storage | Supabase Postgres and Supabase Storage |

## Run locally

### 1. Install the prerequisites

- Git, Python 3.11, and Node.js 20.9 or later with npm.
- `ffmpeg` and `ffprobe` on your `PATH`. Verify with `ffmpeg -version` and `ffprobe -version`.
- A Groq API key and a Supabase project.

From the repository root, initialize the frontend submodule:

```sh
git submodule update --init --recursive
```

### 2. Configure Supabase

1. In the Supabase SQL Editor, run [hookline-backend/schema.sql](hookline-backend/schema.sql) to create or update the `jobs` table.
2. In Supabase Storage, create a public bucket named `clips`. Hookline uses public clip URLs for playback and download, so anyone with a URL can access that clip.

### 3. Start the backend

From the repository root, run these commands in PowerShell:

```powershell
cd hookline-backend
Copy-Item .env.example .env # Skip this if .env already exists.
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Fill in `hookline-backend/.env`:

```dotenv
GROQ_API_KEY=your-groq-api-key
HOOKLINE_JOB_PASSWORD=replace-with-a-long-random-password
SUPABASE_URL=https://your-project-ref.supabase.co
SUPABASE_SERVICE_KEY=your-supabase-service-role-key
SUPABASE_CLIPS_BUCKET=clips
CORS_ORIGINS=http://localhost:3000
```

Keep `.env` and any YouTube `cookies.txt` files private. The Supabase service role key belongs in the backend only.

Choose a long, random ASCII password for `HOOKLINE_JOB_PASSWORD`, then enter it when the app prompts you to start or retry a job. The page keeps an accepted password in memory until you reload it. FastAPI checks it for every new job and retry, including requests made directly to the backend. If it is unset, job creation is disabled. History remains readable without the password.

The download configuration in [download.py](hookline-backend/download.py) points yt-dlp to `D:\node.exe`. If Node is installed elsewhere, update `js_runtimes` to point to your Node executable. Use `where.exe node` on Windows or `command -v node` on macOS or Linux to find it.

Start FastAPI in the same terminal:

```powershell
.\.venv\Scripts\python.exe -m uvicorn main:app --reload --port 8000
```

On macOS or Linux, use `cp .env.example .env` when creating the env file, `python3 -m venv .venv` to create the environment, and `.venv/bin/python` for the pip and Uvicorn commands. The API docs are available at <http://127.0.0.1:8000/docs>.

### 4. Start the frontend

In a second terminal, start from the repository root:

```sh
cd hookline-frontend
npm ci
npm run dev
```

Open <http://localhost:3000>. The frontend defaults to `http://127.0.0.1:8000` for the backend. If the backend runs elsewhere, set `API_URL` in `hookline-frontend/.env.local` and restart Next.js.

To run the backend on Windows with ngrok, install ngrok and add your authtoken locally, then run [start-hookline.ps1](start-hookline.ps1) from the repository root. For Vercel, import the `hookline-frontend` repository as a Next.js project and set its server-side `API_URL` to the HTTPS forwarding address. Keep your Groq key, Supabase service role key, and job password on the backend.

### 5. Make your first clip

1. Paste a YouTube video URL and choose the clip quality.
2. Select **Find Clips**. Start with a short public video to check that your setup works.
3. Click a result card to open it. Choose **Download MP4** or **Trim clip** to preview and export a shorter selection.
4. Open **History** to return to previous jobs or retry a failed one.

## Troubleshooting

| Problem | What to check |
| --- | --- |
| The frontend cannot reach the backend | Confirm Uvicorn is running on port 8000, or set `API_URL` to the correct address. |
| Supabase rejects a request | Check the project URL and service role key, run `schema.sql`, and confirm the configured storage bucket exists. |
| A clip will not play or download | Confirm the `clips` bucket is public and `ffmpeg` and `ffprobe` are available to the backend. |
| A YouTube download fails | Check the Node path in `js_runtimes`. For a video that requires sign-in, use a local `hookline-backend/cookies.txt` only if your account can access it. |

## Project layout

- [`hookline-frontend/`](hookline-frontend/) contains the Next.js UI and the API routes that proxy requests to FastAPI.
- [`hookline-backend/`](hookline-backend/) contains the FastAPI endpoints, media processing pipeline, export tools, and Supabase schema.
