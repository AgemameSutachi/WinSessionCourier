# -*- coding: utf-8 -*-
"""状態の置き場（app_state）の試験（2026-11-15・評価役の試しの台本が本物の置き場に書いた件）。

- 環境変数 CLAUDE_WEB_APP_STATE_DIR があればその値
- 試しの印（pytest を読み込んでいる・CLAUDE_WEB_APP_TRIAL が真）があって向け先が無ければ止まる
- 試しの印が無ければ本物の置き場（パスを比べるだけで書かない）
- 本物の置き場を指す向け先＋試しの印なら止まる

新しい Python を起こす試しは、向け先の環境変数を外すか一時フォルダへ向けて起こす（本物の置き場に書かない。
app_state を読み込むだけでは何も書かない）。
"""

import json
import os
import subprocess
import sys

import pytest

import app_state
import conftest

ENV_STATE = app_state.ENV_STATE_DIR
ENV_TRIAL = app_state.ENV_TRIAL

# 本番は Windows。大小を区別しない比べ・\\?\ の接頭など Windows のパスの意味だけを試すもの
WINDOWS_PATHS = pytest.mark.skipif(os.name != "nt", reason="Windows のパスの意味を試す")


def _child_env(**extra):
    """向け先と試しの印を外した環境（extra で足す）。"""
    env = dict(os.environ)
    env.pop(ENV_STATE, None)
    env.pop(ENV_TRIAL, None)
    env.update(extra)
    return env


def _run(code, env):
    """新しい Python で code を走らせる（プロジェクトの直下を読み込める形で）。"""
    prelude = f"import sys; sys.path.insert(0, {conftest.PROJECT_ROOT!r})\n"
    return subprocess.run(
        [sys.executable, "-c", prelude + code],
        env=env,
        cwd=conftest.PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _same(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


# --- この試験の中（pytest を読み込んでいる＝試しの印あり） -----------------


def test_conftest_points_state_dir_to_temp():
    """conftest が向けた一時フォルダが置き場になっていて、本物ではない。"""
    assert _same(app_state.STATE_DIR, conftest.TRIAL_STATE_DIR)
    assert not app_state.is_real_state_path(app_state.STATE_DIR)
    assert app_state.is_trial()


def test_env_value_is_used(monkeypatch, tmp_path):
    monkeypatch.setenv(ENV_STATE, str(tmp_path / "state"))
    assert _same(app_state.state_dir(), tmp_path / "state")


def test_relative_env_value_becomes_absolute(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ENV_STATE, "rel_state")
    result = app_state.state_dir()
    assert os.path.isabs(result)
    assert _same(result, tmp_path / "rel_state")


def test_trial_without_env_stops(monkeypatch):
    monkeypatch.delenv(ENV_STATE, raising=False)
    with pytest.raises(app_state.AppStateDirError) as info:
        app_state.state_dir()
    assert ENV_STATE in str(info.value)


@pytest.mark.parametrize("suffix", ["", "sub", os.path.join("a", "b")])
def test_trial_with_real_dir_stops(monkeypatch, suffix):
    target = (
        os.path.join(app_state.REAL_STATE_DIR, suffix)
        if suffix
        else (app_state.REAL_STATE_DIR)
    )
    monkeypatch.setenv(ENV_STATE, target)
    with pytest.raises(app_state.AppStateDirError):
        app_state.state_dir()


@WINDOWS_PATHS
def test_sibling_of_real_dir_is_not_real():
    """名前が本物で始まるだけの隣のフォルダ（.claude-web-app-test 等）は本物とみなさない。"""
    assert not app_state.is_real_state_path(app_state.REAL_STATE_DIR + "-test")
    assert app_state.is_real_state_path(app_state.REAL_STATE_DIR.upper())


@WINDOWS_PATHS
def test_long_path_prefix_is_still_real():
    """\\\\?\\ を付けた書き方でも本物とみなす（評価の低1）。"""
    assert app_state.is_real_state_path("\\\\?\\" + app_state.REAL_STATE_DIR)


def test_no_trial_with_env_uses_env(monkeypatch, tmp_path):
    """試しの印が無く向け先があれば、その向け先を使う（評価の低6）。"""
    monkeypatch.setattr(app_state, "is_trial", lambda: False)
    monkeypatch.setenv(ENV_STATE, str(tmp_path / "state"))
    assert _same(app_state.state_dir(), tmp_path / "state")


def test_trial_flag_values(monkeypatch):
    # pytest を読み込んでいる間は常に試し。環境変数の真偽の読み方は sys.modules を外して確かめる
    monkeypatch.delitem(sys.modules, "pytest")
    for value in ("1", "true", "YES", " on "):
        monkeypatch.setenv(ENV_TRIAL, value)
        assert app_state.is_trial(), value
    for value in ("", "0", "false", "no"):
        monkeypatch.setenv(ENV_TRIAL, value)
        assert not app_state.is_trial(), value


def test_real_state_dir_is_under_user_dir():
    import accounts

    assert _same(
        app_state.REAL_STATE_DIR, os.path.join(accounts.USER_DIR, ".claude-web-app")
    )


# --- 新しい Python（pytest を読み込まない） ----------------------------------


def test_subprocess_without_trial_uses_real_dir():
    """試しの印が無ければ本物の置き場（読み込むだけで書かない・パスを比べるだけ）。"""
    code = (
        "import json, app_state\n"
        "print(json.dumps({'state': app_state.STATE_DIR, 'real': app_state.REAL_STATE_DIR,"
        " 'trial': app_state.is_trial()}))\n"
    )
    result = _run(code, _child_env())
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout.strip().splitlines()[-1])
    assert data["trial"] is False
    assert _same(data["state"], data["real"])
    assert _same(data["real"], conftest.REAL_APP_STATE_DIR)


def test_subprocess_trial_env_without_dir_stops():
    """CLAUDE_WEB_APP_TRIAL=1 で向け先が無ければ、読み込みの時点で止まる（本物へ書く前）。"""
    result = _run("import session_manager\n", _child_env(**{ENV_TRIAL: "1"}))
    assert result.returncode != 0
    assert "AppStateDirError" in result.stderr
    assert ENV_STATE in result.stderr


def test_subprocess_pytest_loaded_without_dir_stops():
    """pytest を読み込んだ台本（scratchpad の試しの形）は、向け先が無ければ止まる。"""
    result = _run("import pytest\nimport send_history\n", _child_env())
    assert result.returncode != 0
    assert "AppStateDirError" in result.stderr


def test_subprocess_trial_with_temp_dir_uses_it(tmp_path):
    target = str(tmp_path / "child_state")
    # 移行の練習の台本は公開の木に入れないので、無ければ同じ置き場を出す形で数をそろえる
    code = (
        "import session_manager, send_history, accounts\n"
        "try:\n"
        "    import migration_drill\n"
        "    drill_dir = migration_drill.STATE_DIR\n"
        "except ImportError:\n"
        "    drill_dir = session_manager.APP_STATE_DIR\n"
        "print(session_manager.APP_STATE_DIR)\n"
        "print(send_history.APP_STATE_DIR)\n"
        "print(accounts.STATE_PATH)\n"
        "print(drill_dir)\n"
        "print(session_manager.TASK_LAUNCH_DIR)\n"
    )
    result = _run(code, _child_env(**{ENV_TRIAL: "1", ENV_STATE: target}))
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()[-5:]
    assert _same(lines[0], target)
    assert _same(lines[1], target)
    assert _same(lines[2], os.path.join(target, "account_assignments.json"))
    assert _same(lines[3], target)
    assert _same(lines[4], os.path.join(target, "task-launch"))
    for line in lines:
        assert not app_state.is_real_state_path(line)


def test_subprocess_trial_with_real_dir_stops():
    env = _child_env(**{ENV_TRIAL: "1", ENV_STATE: conftest.REAL_APP_STATE_DIR})
    result = _run("import app_state\n", env)
    assert result.returncode != 0
    assert "AppStateDirError" in result.stderr
