# -*- coding: utf-8 -*-
"""起動の表示に出す設定の抜け（setup_warnings）の試験。

入れたばかりの機械でつまずく所（置き場の未設定・project_root の指す先の無さ・claude の見つからなさ）を
起動の時点で知らせることを確かめる。本物の設定・置き場は使わず、一時フォルダだけで試す。

実行方法:
    <python> -m pytest tests  （conftest.py の差し替えが効くよう pytest で）
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import session_manager as sm


def load_app_module():
    """ファイル名にハイフンを含むメインモジュールを動的に読み込む。"""
    module_path = os.path.join(PROJECT_ROOT, "claude-web-app.py")
    spec = importlib.util.spec_from_file_location("claude_web_app", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _claude_found(configured=None):
    return "C:\\fake\\claude.exe"


def _claude_missing(configured=None):
    raise sm.SessionError("claude の実行ファイルが見つかりません。")


class TestSetupWarnings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = load_app_module()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.developing = os.path.join(self.tmp.name, "developing")
        self.working = os.path.join(self.tmp.name, "working")
        os.makedirs(os.path.join(self.developing, "app-home"))
        os.makedirs(self.working)

    def warnings(self, settings, developing=None, working=None, claude=_claude_found):
        """置き場・設定・claude の探し方を差し替えて setup_warnings を呼ぶ。"""
        with mock.patch.object(
            self.app, "DEVELOPING_DIR", developing
        ), mock.patch.object(self.app, "WORKING_DIR", working), mock.patch.object(
            self.app, "load_settings", lambda: dict(settings)
        ), mock.patch.object(
            self.app.sm, "resolve_claude_exe", claude
        ):
            return self.app.setup_warnings(settings)

    def test_all_set_gives_no_warning(self):
        settings = {"project_root": "developing/app-home"}
        self.assertEqual(self.warnings(settings, self.developing, self.working), [])

    def test_unset_places_are_reported_without_project_root_noise(self):
        # 置き場が未設定なら、その2行だけ（project_root の行は重ねない）
        result = self.warnings({"project_root": "developing/app-home"}, "", "")
        self.assertEqual(len(result), 2)
        self.assertIn("developing_dir が未設定です", result[0])
        self.assertIn("working_dir が未設定です", result[1])

    def test_missing_place_folder_is_reported(self):
        gone = os.path.join(self.tmp.name, "gone")
        result = self.warnings(
            {"project_root": "developing/app-home"}, self.developing, gone
        )
        self.assertEqual(len(result), 1)
        self.assertTrue(
            result[0].startswith(f"working_dir のフォルダがありません: {gone}")
        )
        # 次の一手（作るか、設定を直して起動し直す）を言う
        self.assertIn("起動し直してください", result[0])

    def test_project_root_pointing_nowhere_is_reported(self):
        # 自分で書いた値の指す先が無ければ知らせる（書き間違い）
        result = self.warnings(
            {"project_root": "developing/app-hme"}, self.developing, self.working
        )
        self.assertEqual(len(result), 1)
        self.assertIn("project_root の 'developing/app-hme'", result[0])
        self.assertIn("一時フォルダの置き場は出ません", result[0])

    def test_default_project_root_pointing_nowhere_is_quiet(self):
        # 既定の値のままなら、別の名前で入れた機械で指す先が無くても黙る
        # （README の手順は WinSessionCourier の名前で clone するので、最小の設定で警告が消えるように）
        default = self.app.DEFAULT_SETTINGS["project_root"]
        self.assertEqual(
            self.warnings({"project_root": default}, self.developing, self.working), []
        )
        self.assertEqual(self.warnings({}, self.developing, self.working), [])

    def test_missing_claude_is_reported(self):
        result = self.warnings(
            {"project_root": "developing/app-home"},
            self.developing,
            self.working,
            claude=_claude_missing,
        )
        self.assertEqual(len(result), 1)
        self.assertIn("claude の実行ファイルが見つかりません", result[0])
        self.assertIn("セッションを起こせません", result[0])

    def test_configured_claude_exe_is_passed_through(self):
        seen = []

        def record(configured=None):
            seen.append(configured)
            return configured

        self.warnings(
            {"project_root": "developing/app-home", "claude_exe": "D:\\c\\claude.exe"},
            self.developing,
            self.working,
            claude=record,
        )
        self.assertEqual(seen, ["D:\\c\\claude.exe"])


if __name__ == "__main__":
    unittest.main()
