import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

import main
import trials


BODY = {"youtube_url": "https://www.youtube.com/watch?v=abcdefghijk", "quality": "720p"}


class JobPasswordTests(unittest.TestCase):
    def test_only_correct_password_can_enqueue(self):
        body = BODY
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
                process.assert_called_once_with(job_id, body["youtube_url"], body["quality"], allow_cookies=True)


class FreeTrialTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(trials, "TRIAL_DB", Path(temp) / "trials.sqlite3"))
        self.enterContext(patch.dict(os.environ, {"HOOKLINE_JOB_PASSWORD": "test-password"}))
        self.save = self.enterContext(patch.object(main, "save_job_status"))
        self.process = self.enterContext(patch.object(main, "process_job"))
        self.client = self.enterContext(TestClient(main.app))

    def submit(self, visitor):
        return self.client.post("/jobs", json=BODY, headers={"X-Hookline-Trial-Visitor": str(visitor)})

    def test_concurrent_submissions_allow_only_two_per_visitor(self):
        visitor = uuid4()
        with ThreadPoolExecutor(max_workers=3) as workers:
            statuses = sorted(response.status_code for response in workers.map(self.submit, [visitor] * 3))
        self.assertEqual(statuses, [202, 202, 403])
        self.assertEqual(self.process.call_count, 2)
        for call in self.process.call_args_list:
            self.assertFalse(call.kwargs["allow_cookies"])

    def test_daily_cap_applies_to_fresh_visitors_but_not_password_holders(self):
        for _ in range(trials.TRIALS_PER_DAY):
            self.assertEqual(self.submit(uuid4()).status_code, 202)
        response = self.submit(uuid4())
        self.assertEqual(response.status_code, 403)
        self.assertIn("Today", response.json()["detail"])
        authorized = self.client.post("/jobs", json=BODY, headers={"X-Hookline-Job-Password": "test-password"})
        self.assertEqual(authorized.status_code, 202)

    def test_failed_queue_write_does_not_consume_trial(self):
        visitor = uuid4()
        self.save.side_effect = HTTPException(502, "Storage unavailable")
        failed = self.submit(visitor)
        self.save.side_effect = None
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(self.submit(visitor).status_code, 202)
        self.assertEqual(self.submit(visitor).status_code, 202)

    def test_invalid_host_is_rejected_before_enqueue(self):
        response = self.client.post(
            "/jobs", json={**BODY, "youtube_url": "https://example.invalid/video"},
            headers={"X-Hookline-Trial-Visitor": str(uuid4())},
        )
        self.assertEqual(response.status_code, 422)
        self.save.assert_not_called()
