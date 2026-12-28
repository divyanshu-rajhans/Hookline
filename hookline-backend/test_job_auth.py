import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import main


class JobPasswordTests(unittest.TestCase):
    def test_only_correct_password_can_enqueue(self):
        body = {"youtube_url": "https://example.invalid/video", "quality": "720p"}
        header = "X-Hookline-Job-Password"

        with TestClient(main.app) as client, patch.object(main, "save_job_status") as save, patch.object(main, "process_job") as process:
            with patch.dict(os.environ, {"HOOKLINE_JOB_PASSWORD": ""}):
                response = client.post("/jobs", json=body, headers={header: "test-password"})
                self.assertEqual(response.status_code, 503)

            with patch.dict(os.environ, {"HOOKLINE_JOB_PASSWORD": "test-password"}):
                self.assertEqual(client.post("/jobs", json=body).status_code, 403)
                self.assertEqual(client.post("/jobs", json=body, headers={header: "wrong"}).status_code, 403)
                save.assert_not_called()
                process.assert_not_called()

                response = client.post("/jobs", json=body, headers={header: "test-password"})
                self.assertEqual(response.status_code, 202)
                job_id = response.json()["job_id"]
                save.assert_called_once_with(job_id, "queued", body)
                process.assert_called_once_with(job_id, body["youtube_url"], body["quality"])
