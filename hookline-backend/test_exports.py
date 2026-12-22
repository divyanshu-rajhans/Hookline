"""Export regression tests; uses synthetic video and no external services."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import exports


class StoredVideoResponse:
    status_code = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_bytes(self):
        yield ExportTests.video


class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = tempfile.TemporaryDirectory()
        source = Path(cls.workspace.name) / "fixture.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=purple:s=160x90:r=30",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
             "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
            capture_output=True, check=True, timeout=30,
        )
        cls.video = source.read_bytes()
        app = FastAPI()
        app.include_router(exports.router)
        cls.client = TestClient(app)
        cls.url = "https://example.supabase.co/storage/v1/object/public/clips/12345678-1234-1234-1234-123456789abc/clip_0.mp4"

    @classmethod
    def tearDownClass(cls):
        cls.workspace.cleanup()

    def setUp(self):
        self.env = patch.dict(os.environ, {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_CLIPS_BUCKET": "clips"})
        self.stream = patch("exports.httpx.stream", return_value=StoredVideoResponse())
        self.env.start()
        self.fetch = self.stream.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.stream.stop)

    def test_download_is_an_mp4_attachment(self):
        response = self.client.get("/clips/download", params={"url": self.url})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.video)
        self.assertEqual(response.headers["content-type"], "video/mp4")
        self.assertIn("attachment;", response.headers["content-disposition"])
        self.assertIn("hookline-12345678-clip_0.mp4", response.headers["content-disposition"])

    def test_trim_exports_actual_selected_duration(self):
        response = self.client.post("/clips/trim", json={"url": self.url, "start": 0.4, "end": 1.3})
        self.assertEqual(response.status_code, 200, response.text if response.status_code != 200 else "")
        trimmed = Path(self.workspace.name) / "trimmed.mp4"
        trimmed.write_bytes(response.content)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
             "default=noprint_wrappers=1:nokey=1", str(trimmed)],
            capture_output=True, text=True, check=True,
        )
        self.assertAlmostEqual(float(probe.stdout), 0.9, delta=0.1)
        self.assertIn("-trim-0.4-1.3.mp4", response.headers["content-disposition"])

    def test_invalid_ranges(self):
        for start, end in [(-1, 1), (1, 1), (1, 0.5), (0, 3), (3, 4)]:
            with self.subTest(start=start, end=end):
                response = self.client.post("/clips/trim", json={"url": self.url, "start": start, "end": end})
                self.assertEqual(response.status_code, 422)

    def test_foreign_urls_and_path_traversal_are_rejected(self):
        for url in ["http://127.0.0.1/private", self.url + "?redirect=x", self.url.replace("clip_0.mp4", "../secret")]:
            with self.subTest(url=url):
                response = self.client.get("/clips/download", params={"url": url})
                self.assertEqual(response.status_code, 400)
        self.fetch.assert_not_called()

    def test_storage_failure_is_readable(self):
        self.fetch.side_effect = exports.httpx.ConnectError("offline")
        response = self.client.get("/clips/download", params={"url": self.url})
        self.assertEqual(response.status_code, 502)
        self.assertIn("clip storage", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
