# -*- coding: utf-8 -*-
"""一斉指示の claude -p が、本家のアカウントの方式の変数を当てて起きること（2026-11-15 公開前の評価2周目 中1）。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import accounts  # noqa: E402
import broadcaster  # noqa: E402


class TestBroadcastEnv(unittest.TestCase):
    def _env_for(self, account):
        completed = mock.Mock(stdout="a: SENT\n", returncode=0)
        run = mock.Mock(return_value=completed)
        job = {"id": "t1", "targets": ["a"], "message": "こんにちは"}
        # 実行ログ（作業ツリーの logs/）へは書かない
        with mock.patch.object(broadcaster.subprocess, "run", run), mock.patch.object(
            accounts, "main_account", return_value=account
        ), mock.patch.object(broadcaster, "_log"):
            broadcaster._run_job(job, "C:/fake/claude.exe")
        run.assert_called_once()
        return run.call_args[1]["env"]

    def test_bedrock_main_account_gets_flag(self):
        env = self._env_for({"name": "main", "main": True, "provider": "bedrock"})
        self.assertEqual(env.get("CLAUDE_CODE_USE_BEDROCK"), "1")

    def test_subscription_drops_inherited_flag(self):
        with mock.patch.dict(
            os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDECODE": "1"}
        ):
            env = self._env_for({"name": "main", "main": True})
        self.assertNotIn("CLAUDE_CODE_USE_BEDROCK", env)
        self.assertNotIn("CLAUDECODE", env)

    def _job_after(self, account, run):
        job = {"id": "t2", "targets": ["a"], "message": "x", "status": "running"}
        with mock.patch.object(broadcaster.subprocess, "run", run), mock.patch.object(
            accounts, "main_account", return_value=account
        ), mock.patch.object(broadcaster, "_log"):
            broadcaster._run_job(job, "C:/fake/claude.exe")
        return job

    def test_unexpected_error_marks_job_failed(self):
        # env に文字列でない値があると subprocess.run が TypeError。running のまま固まらない
        run = mock.Mock(side_effect=TypeError("environment can only contain strings"))
        job = self._job_after({"name": "main", "main": True}, run)
        self.assertEqual(job["status"], "failed")
        self.assertIn("environment can only contain strings", job["error"])

    def test_main_account_with_error_is_not_launched(self):
        run = mock.Mock()
        job = self._job_after(
            {"name": "main", "main": True, "error": "env の誤り"}, run
        )
        run.assert_not_called()
        self.assertEqual(job["status"], "failed")
        self.assertIn("env の誤り", job["error"])


if __name__ == "__main__":
    unittest.main()
