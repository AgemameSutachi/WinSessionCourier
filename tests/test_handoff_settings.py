# -*- coding: utf-8 -*-
"""区切りの道（self_clear・auto_clear・request_self_clear・作業場の作成）の設定の差し替えの試験。

作者のグローバル CLAUDE.md の習慣（NOW.md に引き継ぎを書き、request_self_clear.py を打ち、
「続けます」で終えない）に左右されずに区切れるよう、引き継ぎの名前・本文・依頼の文・
控えの寿命を設定で替えられることと、既定では今までどおりであることを確かめる（2026-11-15）。
本物のセッションへは送らない・本物の設定は読まない（conftest が置き場を一時へ向ける）。
"""

import datetime
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import auto_clear as ac  # noqa: E402
import project_manager as pm  # noqa: E402
import request_self_clear as tool  # noqa: E402
import self_clear as sc  # noqa: E402
import session_manager as sm  # noqa: E402

NOW = 1_800_000_000.0


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


class _SettingsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cwa_handoff_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.settings_path = os.path.join(self.tmp, "settings.json")
        patcher = mock.patch.object(sc, "SETTINGS_FILE", self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(sc.reset_settings_cache)
        sc.reset_settings_cache()

    def write_settings(self, **values):
        with open(self.settings_path, "w", encoding="utf-8") as f:
            json.dump(values, f, ensure_ascii=False)
        sc.reset_settings_cache()
        return values

    def folder(self, *names):
        path = os.path.join(self.tmp, "project")
        os.makedirs(path, exist_ok=True)
        for name in names:
            with open(os.path.join(path, name), "w", encoding="utf-8") as f:
                f.write("# 引き継ぎ\n")
        return path


class TestDefaults(_SettingsCase):
    """設定が無ければ今までどおり。"""

    def test_text_config_defaults(self):
        cfg = sc.text_config()
        self.assertEqual(cfg["handoff_file"], "NOW.md")
        self.assertEqual(cfg["handoff_fallback"], "README.md")
        self.assertTrue(cfg["create_handoff_file"])
        self.assertEqual(cfg["resume_text"], sc.RESUME_TEXT)
        self.assertEqual(cfg["auto_resume_text"], sc.AUTO_RESUME_TEXT)
        self.assertEqual(cfg["request_text"], ac.TRIGGER_TEXT)
        self.assertEqual(cfg["idle_stable_sec"], sc.IDLE_STABLE_SEC)
        self.assertEqual(cfg["warnings"], [])
        self.assertEqual(sc.handoff_names(), sc.DEFAULT_HANDOFF_NAMES)
        self.assertEqual(sc.automated_prefixes(), sc.AUTOMATED_PREFIXES)
        self.assertEqual(set(sc.resume_heads()), set(ac.RESUME_HEADS))

    def test_auto_clear_config_defaults(self):
        config = ac.config_from({})
        self.assertEqual(config["cache_ttl_minutes"], 60)
        self.assertEqual(config["cache_deadline_minutes"], ac.CACHE_DEADLINE_MINUTES)
        self.assertEqual(config["settle_sec"], ac.SETTLE_SEC)
        self.assertEqual(config["idle_minutes"], 50)
        self.assertEqual(config["warnings"], [])

    def test_trigger_text_is_self_contained(self):
        # CLAUDE.md を読んでいない子でも、何を・どこへ書き、どう予約し、どう終えるかが分かる
        python = "C:/Users/someone/temp/venv/claude-web-app/Scripts/python.exe"
        cwd = (
            "F:/SharedDrive0/develop/developing/claude-web-app/projects/some-long-name"
        )
        text = ac.trigger_text(5002, python=python, cwd=cwd)
        self.assertTrue(text.startswith("自動の区切りです。"))
        self.assertTrue(text.startswith(sc.AUTOMATED_PREFIXES))
        for needle in (
            f"{cwd}/NOW.md",
            "済んだこと",
            "残り",
            "待っている相手",
            "裏の仕事",
            f"{python} {ac.REQUEST_TOOL} --url http://127.0.0.1:5002 --handoff {cwd}/NOW.md",
            "1回だけ",
            "入力待ちになると区切られる",
            "終了コード 0",
            "続けてよいか（人に止められた・返事待ち等）",
        ):
            self.assertIn(needle, text)
        # 裏の仕事の一文を足しても貼り付け扱いにならない長さ
        self.assertLessEqual(
            len(ac.trigger_text(5002, python=python, cwd=cwd, background=3)),
            sm.PASTE_THRESHOLD_CHARS,
        )
        # 打ち方は自己区切りの道具の見分け（本体の tool_use）に当たる
        self.assertTrue(
            sc.TOOL_CALL_RE.search(f"{python} {ac.REQUEST_TOOL} --url x --handoff y")
        )

    def test_trigger_text_without_cwd(self):
        text = ac.trigger_text(5002)
        self.assertIn("--handoff <作業フォルダ>/NOW.md", text)


class TestHandoffNames(_SettingsCase):
    def test_custom_handoff_file_without_fallback(self):
        self.write_settings(handoff_file="HANDOFF.md", handoff_fallback="")
        self.assertEqual(sc.handoff_names(), (("HANDOFF.md", "now"),))
        folder = self.folder("HANDOFF.md", "README.md", "NOW.md")
        path, source = sc.default_handoff(folder)
        self.assertEqual(path, os.path.join(folder, "HANDOFF.md"))
        self.assertEqual(source, "now")
        # 後ろ盾なし: HANDOFF.md が無ければ README.md があっても断る
        os.remove(path)
        with self.assertRaises(sc.SelfClearError) as cm:
            sc.default_handoff(folder)
        self.assertIn("HANDOFF.md", str(cm.exception))
        self.assertNotIn("README.md", str(cm.exception))

    def test_custom_fallback(self):
        self.write_settings(handoff_file="HANDOFF.md", handoff_fallback="NOTES.md")
        folder = self.folder("NOTES.md", "README.md")
        path, source = sc.default_handoff(folder)
        self.assertEqual((os.path.basename(path), source), ("NOTES.md", "readme"))

    def test_bad_names_fall_back_to_defaults(self):
        for bad in ("../x.md", "a/b.md", "C:x.md", "", "  NOW.md", 3):
            with self.subTest(bad=bad):
                self.write_settings(handoff_file=bad)
                cfg = sc.text_config()
                self.assertEqual(cfg["handoff_file"], "NOW.md")
                self.assertEqual(len(cfg["warnings"]), 1)

    def test_settings_file_is_read_again_when_changed(self):
        self.write_settings(handoff_file="A.md")
        self.assertEqual(sc.text_config()["handoff_file"], "A.md")
        self.write_settings(handoff_file="B.md")
        self.assertEqual(sc.text_config()["handoff_file"], "B.md")

    def test_broken_settings_file_uses_defaults(self):
        with open(self.settings_path, "w", encoding="utf-8") as f:
            f.write("{ 壊れた")
        sc.reset_settings_cache()
        self.assertEqual(sc.text_config()["handoff_file"], "NOW.md")


class TestCustomTexts(_SettingsCase):
    RESUME = "区切り直しました。引き継ぎ <{path}> を読み、続きから進めてください。"
    AUTO = "自動で区切り直しました。引き継ぎ <{path}> を読み、やりかけがあれば続けて。"
    REQUEST = "区切りの時間です（自動）。{handoff} に引き継ぎを書いてから {command} を打って終えてください。"

    def _records(self, text):
        return [
            {
                "type": "user",
                "timestamp": _iso(NOW - 3100),
                "origin": {"kind": "plugin"},
                "message": {"content": "<command-name>/clear</command-name>"},
            },
            {
                "type": "user",
                "timestamp": _iso(NOW - 3100),
                "origin": {"kind": "human"},
                "message": {"content": text},
            },
        ]

    @staticmethod
    def _assistant(epoch, read, read_path=None):
        content = []
        if read_path:
            content = [
                {"type": "tool_use", "name": "Read", "input": {"file_path": read_path}}
            ]
        return {
            "type": "assistant",
            "timestamp": _iso(epoch),
            "message": {
                "id": f"m{read}-{epoch}",
                "model": "claude-opus-5-5",
                "content": content,
                "usage": {
                    "input_tokens": 3,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": read,
                },
            },
        }

    def test_custom_texts_are_used_and_recognized(self):
        self.write_settings(
            self_clear_resume_text=self.RESUME,
            self_clear_auto_resume_text=self.AUTO,
            auto_clear_request_text=self.REQUEST,
        )
        cfg = sc.text_config()
        self.assertEqual(cfg["warnings"], [])
        self.assertEqual(
            sc.resume_text_for("C:/w/NOW.md"),
            "区切り直しました。引き継ぎ <C:/w/NOW.md> を読み、続きから進めてください。",
        )
        self.assertTrue(
            sc.resume_text_for("C:/w/NOW.md", auto=True).startswith("自動で")
        )
        settings = json.load(open(self.settings_path, encoding="utf-8"))
        text = ac.trigger_text(
            5002, python="C:/py.exe", cwd="C:/w", config=ac.config_from(settings)
        )
        self.assertEqual(
            text,
            "区切りの時間です（自動）。C:/w/NOW.md に引き継ぎを書いてから "
            f"C:/py.exe {ac.REQUEST_TOOL} --url http://127.0.0.1:5002 --handoff C:/w/NOW.md "
            "を打って終えてください。",
        )
        # どれも人の発言に数えない（人の発言から10分の守り・人の発言の数え方が壊れない）
        for sent in (
            text,
            sc.resume_text_for("C:/w/x.md"),
            sc.resume_text_for("C:/w/x.md", True),
        ):
            with self.subTest(sent=sent[:10]):
                self.assertFalse(
                    sc.is_human_utterance(
                        {
                            "type": "user",
                            "origin": {"kind": "human"},
                            "message": {"content": sent},
                        }
                    )
                )
        self.assertTrue(
            sc.is_human_utterance(
                {
                    "type": "user",
                    "origin": {"kind": "human"},
                    "message": {"content": "区切りって何？"},
                }
            )
        )
        # 引き継ぎのパスを本文の形から取り出す（「」で囲まない文でも）
        self.assertEqual(
            ac.handoff_path_of(sc.resume_text_for("F:\\W\\HAND.md")), "f:/w/hand.md"
        )
        self.assertEqual(
            ac.handoff_path_of(sc.RESUME_TEXT.format(path="C:/a/NOW.md")), "c:/a/now.md"
        )

    def test_base_context_stops_after_reading_handoff_with_custom_text(self):
        # 差し替えた本文で始まった会話も、引き継ぎを Read し終えた所を基準にする
        self.write_settings(
            handoff_file="HANDOFF.md", self_clear_resume_text=self.RESUME
        )
        handoff = "C:/w/HANDOFF.md"
        path = os.path.join(self.tmp, "t.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for record in (
                *self._records(sc.resume_text_for(handoff)),
                self._assistant(NOW - 3097, 48_000, read_path=handoff),
                self._assistant(NOW - 3090, 70_000),
                self._assistant(NOW - 3000, 75_000),
            ):
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        scan = ac.BackgroundWork().scan(path, NOW)
        self.assertEqual(scan["base_context"], 70_003)
        self.assertIsNone(scan["last_human"])

    def test_bad_custom_texts_fall_back(self):
        for key, value in (
            ("self_clear_resume_text", "パスの印が無い文です。"),
            ("self_clear_resume_text", "読んで{path}"),  # 頭が短い
            ("self_clear_auto_resume_text", 12),
            ("auto_clear_request_text", "区切ってください。道具の印が無い {handoff}"),
        ):
            with self.subTest(key=key, value=value):
                self.write_settings(**{key: value})
                cfg = sc.text_config()
                self.assertEqual(len(cfg["warnings"]), 1)
                self.assertEqual(cfg["automated_prefixes"], sc.AUTOMATED_PREFIXES)
        self.assertEqual(sc.text_config()["request_text"], ac.TRIGGER_TEXT)

    def test_too_long_custom_request_falls_back(self):
        config = ac.config_from(
            {"auto_clear_request_text": "区切りの時間です。{command}" + "あ" * 900}
        )
        text = ac.trigger_text(5002, cwd="C:/w", config=config)
        self.assertEqual(text, ac.trigger_text(5002, cwd="C:/w"))


class TestCacheTtl(unittest.TestCase):
    """控えの寿命（prompt_cache_ttl_minutes）。API キーで使うなら 5 分の想定。"""

    @staticmethod
    def decide(config, settled_min, context, response_min, background=0):
        session = {
            "status": "idle",
            "status_updated_at": (NOW - settled_min * 60) * 1000,
        }
        return ac.decide(
            session,
            context,
            NOW,
            config,
            last_response=NOW - response_min * 60,
            background=background,
        )

    def test_ttl_five_minutes(self):
        config = ac.config_from({"prompt_cache_ttl_minutes": 5})
        self.assertEqual(config["cache_deadline_minutes"], 3)
        # 既定の50分の「止まった時間」は寿命に収まらないので働かせない（丸めない）
        self.assertIsNone(config["idle_minutes"])
        self.assertEqual(len(config["warnings"]), 1)
        # 大きさの規則は寿命の締め切り（3分）までだけ
        self.assertEqual(self.decide(config, 2.5, 150_000, 2.5)[0], "size")
        self.assertIsNone(self.decide(config, 3.5, 150_000, 3.5))
        self.assertIsNone(self.decide(config, 2.5, 150_000, 3.0))
        # 止まった時間の規則は当たらない
        self.assertIsNone(self.decide(config, 2.5, 60_000, 2.5))
        self.assertIsNone(self.decide(config, 50, 60_000, 50))

    def test_ttl_five_with_explicit_idle_minutes(self):
        # 利用者が分数を決めたなら、締め切りに収まる分は使い、はみ出せば締め切りの1分前に丸める
        config = ac.config_from(
            {"prompt_cache_ttl_minutes": 5, "auto_clear_idle_minutes": 2}
        )
        self.assertEqual(config["idle_minutes"], 2)
        self.assertEqual(self.decide(config, 2.5, 60_000, 2.5)[0], "idle")
        config = ac.config_from(
            {"prompt_cache_ttl_minutes": 5, "auto_clear_idle_minutes": 4}
        )
        self.assertEqual(config["idle_minutes"], 2)

    def test_default_ttl_keeps_current_rules(self):
        config = ac.config_from({"prompt_cache_ttl_minutes": 60})
        self.assertEqual(config["idle_minutes"], 50)
        self.assertEqual(self.decide(config, 50, 60_000, 50)[0], "idle")
        self.assertEqual(self.decide(config, 3, 150_000, 57.9)[0], "size")
        self.assertIsNone(self.decide(config, 3, 150_000, 58))

    def test_settle_sec_setting(self):
        config = ac.config_from({"auto_clear_settle_sec": 30})
        self.assertEqual(self.decide(config, 0.6, 150_000, 0.6)[0], "size")
        self.assertIsNone(self.decide(ac.config_from({}), 0.6, 150_000, 0.6))
        self.assertEqual(
            ac.config_from({"auto_clear_settle_sec": "x"})["settle_sec"], 120
        )

    def test_bad_ttl_uses_default(self):
        for bad in (0, -5, "abc", None):
            with self.subTest(bad=bad):
                config = ac.config_from({"prompt_cache_ttl_minutes": bad})
                self.assertEqual(config["cache_ttl_minutes"], 60)


class TestPosixHandoffPath(_SettingsCase):
    def test_windows_keeps_drive_letter_only(self):
        with mock.patch.object(sc, "IS_POSIX", False):
            with self.assertRaises(sc.SelfClearError) as cm:
                sc.validate_handoff("/home/me/NOW.md")
            self.assertIn("ドライブ文字", str(cm.exception))

    def test_posix_accepts_absolute_path(self):
        with mock.patch.object(sc, "IS_POSIX", True):
            self.assertTrue(sc.is_absolute_handoff("/home/me/NOW.md"))
            self.assertFalse(sc.is_absolute_handoff("//server/share/NOW.md"))
            self.assertFalse(sc.is_absolute_handoff("home/me/NOW.md"))
            self.assertTrue(sc.is_absolute_handoff("C:/w/NOW.md"))
            # 形は通り、ファイルの有無で断る（絶対パスの形の誤りではない）
            with self.assertRaises(sc.SelfClearError) as cm:
                sc.validate_handoff("/no/such/dir/NOW.md")
            self.assertIn("見つかりません", str(cm.exception))
            with self.assertRaises(sc.SelfClearError) as cm:
                sc.validate_handoff("//server/NOW.md")
            self.assertIn("/ で始まる絶対パス", str(cm.exception))

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = tool.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_tool_rejects_git_bash_form_only_on_windows(self):
        with mock.patch.object(tool, "IS_WINDOWS", True):
            code, _, err = self._main(
                "--url", "http://127.0.0.1:1", "--handoff", "/c/x/NOW.md"
            )
        self.assertEqual(code, tool.EXIT_REFUSED)
        self.assertIn("Git Bash", err)
        with mock.patch.object(tool, "IS_WINDOWS", False):
            code, _, err = self._main(
                "--url", "http://127.0.0.1:1", "--handoff", "/c/no/such/NOW.md"
            )
        self.assertEqual(code, tool.EXIT_REFUSED)
        self.assertNotIn("Git Bash", err)
        self.assertIn("見つかりません", err)

    def test_tool_messages_follow_handoff_names(self):
        path = os.path.join(self.tmp, "tool_settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"handoff_file": "HANDOFF.md", "handoff_fallback": ""}, f)
        with mock.patch.object(tool, "SETTINGS_FILE", path):
            self.assertEqual(tool.handoff_names(), ("HANDOFF.md", None))
        with mock.patch.object(tool, "SETTINGS_FILE", os.path.join(self.tmp, "none")):
            self.assertEqual(tool.handoff_names(), ("NOW.md", "README.md"))


class TestProjectScaffold(_SettingsCase):
    def _scaffold(self):
        path = os.path.join(self.tmp, "work")
        os.makedirs(path)
        with mock.patch.object(pm, "_init_git_repo", return_value=None):
            warnings = pm.scaffold_project_folder(path)
        return path, warnings

    def test_default_creates_empty_now_md(self):
        path, warnings = self._scaffold()
        self.assertEqual(warnings, [])
        self.assertEqual(os.path.getsize(os.path.join(path, "NOW.md")), 0)

    def test_custom_name(self):
        self.write_settings(handoff_file="HANDOFF.md")
        path, _ = self._scaffold()
        self.assertTrue(os.path.isfile(os.path.join(path, "HANDOFF.md")))
        self.assertFalse(os.path.exists(os.path.join(path, "NOW.md")))

    def test_create_handoff_file_false(self):
        self.write_settings(create_handoff_file=False)
        path, warnings = self._scaffold()
        self.assertEqual(warnings, [])
        self.assertEqual(os.listdir(path), [])


class TestNamingBackend(unittest.TestCase):
    """作業場の名前づけの方式（naming_backend: claude 既定 / ollama / off）。claude は起こさない。"""

    def setUp(self):
        # 本物の claude の場所・信頼の登録（~/.claude.json）には触らない
        for name, value in (
            ("resolve_claude_exe", "C:/fake/claude.exe"),
            ("ensure_trusted", None),
            ("sanitize_env", {"PATH": "x"}),
        ):
            patcher = mock.patch.object(sm, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _completed(stdout, returncode=0, stderr=""):
        return mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)

    def _run(self, settings, run=None, urlopen=None):
        run = run or mock.Mock(
            return_value=self._completed(
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "Bargain Finder App\n",
                    }
                )
            )
        )
        urlopen = urlopen or mock.Mock(side_effect=AssertionError("ollama を呼んだ"))
        with mock.patch.object(pm.subprocess, "run", run), mock.patch.object(
            pm.urllib.request, "urlopen", urlopen
        ):
            name, err = pm.generate_project_name("定価で買う手段を探す", settings)
        return name, err, run, urlopen

    def test_default_uses_claude(self):
        name, err, run, urlopen = self._run({})
        self.assertEqual((name, err), ("bargain-finder-app", None))
        urlopen.assert_not_called()
        args, kwargs = run.call_args
        command = args[0]
        self.assertEqual(command[:2], ["C:/fake/claude.exe", "-p"])
        self.assertEqual(command[command.index("--model") + 1], "haiku")
        self.assertEqual(command[command.index("--output-format") + 1], "json")
        self.assertEqual(command[command.index("--max-turns") + 1], "1")
        self.assertIn("定価で買う手段を探す", kwargs["input"])
        self.assertEqual(kwargs["env"], {"PATH": "x"})
        self.assertEqual(kwargs["timeout"], pm.DEFAULT_NAMING_TIMEOUT_SEC)
        sm.ensure_trusted.assert_called_once_with(pm.BASE_DIR)

    def test_claude_model_and_timeout_settings(self):
        _, _, run, _ = self._run(
            {"naming_claude_model": "sonnet", "naming_timeout_sec": 15}
        )
        command = run.call_args[0][0]
        self.assertEqual(command[command.index("--model") + 1], "sonnet")
        self.assertEqual(run.call_args[1]["timeout"], 15)

    def test_ollama_keeps_current_behavior(self):
        urlopen = mock.Mock(
            return_value=mock.MagicMock(
                __enter__=lambda s: s,
                __exit__=lambda s, *a: False,
                read=lambda: json.dumps({"response": "sample-web-tool"}).encode(),
            )
        )
        run = mock.Mock(side_effect=AssertionError("claude を起こした"))
        name, err, run, urlopen = self._run(
            {"naming_backend": "ollama"}, run=run, urlopen=urlopen
        )
        self.assertEqual((name, err), ("sample-web-tool", None))
        run.assert_not_called()
        payload = json.loads(urlopen.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(payload["model"], "qwen3.5:9b")

    def test_off_gives_dated_name(self):
        run = mock.Mock(side_effect=AssertionError("claude を起こした"))
        name, err, run, urlopen = self._run({"naming_backend": "off"}, run=run)
        self.assertTrue(name.startswith("project-"))
        self.assertIsNone(err)
        run.assert_not_called()
        urlopen.assert_not_called()

    def test_unknown_backend_uses_claude(self):
        name, _, run, _ = self._run({"naming_backend": "gpt"})
        self.assertEqual(name, "bargain-finder-app")
        run.assert_called_once()

    def test_claude_failures_give_dated_name(self):
        cases = (
            (
                "時間切れ",
                mock.Mock(side_effect=pm.subprocess.TimeoutExpired("c", 60)),
                "秒以内",
            ),
            ("起動できない", mock.Mock(side_effect=OSError("no exe")), "no exe"),
            (
                "異常終了",
                mock.Mock(return_value=self._completed("", 1, "boom")),
                "code=1",
            ),
            (
                "失敗の結果",
                mock.Mock(
                    return_value=self._completed(
                        json.dumps({"type": "result", "is_error": True, "result": "x"})
                    )
                ),
                "読み取れません",
            ),
            (
                "JSON でない",
                mock.Mock(return_value=self._completed("hello")),
                "読み取れません",
            ),
            (
                "名前にならない",
                mock.Mock(
                    return_value=self._completed(
                        json.dumps({"type": "result", "result": "日本語だけ"})
                    )
                ),
                "有効な名前",
            ),
        )
        for label, run, needle in cases:
            with self.subTest(label=label):
                name, err, _, _ = self._run({}, run=run)
                self.assertTrue(name.startswith("project-"))
                self.assertIn(needle, err)

    def test_claude_name_is_sanitized(self):
        long = "`My Super Long Project Name For Buying Things Cheaply`"
        run = mock.Mock(
            return_value=self._completed(
                json.dumps({"type": "result", "subtype": "success", "result": long})
            )
        )
        name, err, _, _ = self._run({}, run=run)
        self.assertIsNone(err)
        self.assertLessEqual(len(name), pm.MAX_NAME_LENGTH)
        self.assertRegex(name, r"^[a-z0-9-]+$")

    def test_empty_text_does_not_start_claude(self):
        run = mock.Mock(side_effect=AssertionError("claude を起こした"))
        with mock.patch.object(pm.subprocess, "run", run):
            name, err = pm.generate_project_name("  ", {})
        self.assertTrue(name.startswith("project-"))
        self.assertIn("空", err)


if __name__ == "__main__":
    unittest.main()
