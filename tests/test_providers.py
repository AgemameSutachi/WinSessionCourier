# -*- coding: utf-8 -*-
"""claude の使い方（方式）の出し分け・子へ渡す環境変数・生死判定・単価の正規化・週の始まりの試験。

作者の環境（サブスクリプションのログイン）以外でも「使える機能だけ使える」ようにした分（2026-11-15）。
設定は conftest が一時フォルダへ向けた accounts.SETTINGS_FILE に書く（本物の config/settings.json は読まない）。
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import accounts
import claude_env
import quota_alert
import quota_resume
import relogin_manager as rl
import session_manager as sm
import session_task_launcher
import usage_tracker as ut


def write_settings(data):
    with open(accounts.SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)


@pytest.fixture
def places(tmp_path, monkeypatch):
    """本家（サブスクリプション）と bedrock のアカウントの置き場・作業場を作る。"""
    main_home = tmp_path / "main" / ".claude"
    cfg = tmp_path / "br" / "cfg"
    home = tmp_path / "br" / "home"
    for d in (main_home, cfg, home):
        (d / "sessions").mkdir(parents=True)
        (d / "projects").mkdir(parents=True)
    (cfg / ".claude.json").write_text(json.dumps({"projects": {}}), "utf-8")
    work = tmp_path / "work"
    main_cwd = work / "plain"
    br_cwd = work / "br-role"
    main_cwd.mkdir(parents=True)
    br_cwd.mkdir(parents=True)
    settings = {
        "accounts": [
            {"name": "mainacct", "label": "本家", "main": True},
            {
                "name": "br",
                "label": "Bedrock",
                "config_dir": str(cfg),
                "home": str(home),
                "provider": "bedrock",
                "env": {"AWS_REGION": "us-east-1", "AWS_PROFILE": "secret-profile"},
            },
        ],
    }
    write_settings(settings)
    monkeypatch.setattr(sm, "CLAUDE_HOME", str(main_home))
    return {
        "settings": settings,
        "main_cwd": str(main_cwd),
        "br_cwd": str(br_cwd),
        "cfg": str(cfg),
        "home": str(home),
    }


# --- 子へ渡す環境変数 ---------------------------------------------------------


def _old_sanitize(env):
    """2026-11-15 より前の規則（CLAUDE で始まる変数を全部落とす）。"""
    return {k: v for k, v in env.items() if not k.upper().startswith("CLAUDE")}


def test_sanitize_drops_child_markers_and_keeps_provider_vars():
    env = {
        "PATH": "C:/bin",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_CHILD_SESSION": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_SSE_PORT": "1234",
        "CLAUDE_CODE_BRIDGE_SESSION_ID": "x",
        "CLAUDE_CONFIG_DIR": "C:/cfg",
        "CLAUDE_EFFORT": "high",
        "claude_code_use_bedrock": "1",  # Windows の名前は大文字小文字を区別しない
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_OAUTH_TOKEN": "tok",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        "ANTHROPIC_API_KEY": "sk",
        "AWS_REGION": "us-east-1",
    }
    # OAuth のトークンは落とす（別のアカウントの子がそのトークンで動かないように）。要れば env_passthrough で残す
    assert (
        sm.sanitize_env(env, passthrough=["CLAUDE_CODE_OAUTH_TOKEN"])[
            "CLAUDE_CODE_OAUTH_TOKEN"
        ]
        == "tok"
    )
    out = sm.sanitize_env(env, passthrough=[])
    assert out == {
        "PATH": "C:/bin",
        "claude_code_use_bedrock": "1",
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        "ANTHROPIC_API_KEY": "sk",
        "AWS_REGION": "us-east-1",
    }


def test_passthrough_keeps_named_vars_but_never_child_markers():
    env = {"CLAUDE_EFFORT": "high", "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "C:/c"}
    out = sm.sanitize_env(env, passthrough=["claude_effort", "CLAUDECODE"])
    assert out == {"CLAUDE_EFFORT": "high"}


def test_sanitize_reads_passthrough_from_settings(places):
    write_settings(dict(places["settings"], env_passthrough=["CLAUDE_EFFORT"]))
    assert sm.sanitize_env({"CLAUDE_EFFORT": "x", "CLAUDECODE": "1"}) == {
        "CLAUDE_EFFORT": "x"
    }


def test_difference_from_old_rule_on_this_machine():
    """この機械の今の環境で、以前の規則から残るようになる変数は方式の変数（KEEP_VARS）だけ。

    host_pc（2026-11-15）では、本アプリ（5002）の env にも、この子の env にも KEEP_VARS は無く、差は空だった。
    """
    old = _old_sanitize(os.environ)
    new = sm.sanitize_env(dict(os.environ), passthrough=[])
    added = set(new) - set(old)
    assert set(old) <= set(new)
    assert added == {k for k in os.environ if k.upper() in claude_env.KEEP_VARS}
    print(f"\n[sanitize_env] この機械で残るようになる変数: {sorted(added) or 'なし'}")


def test_passthrough_error_messages():
    assert claude_env.passthrough_error(None) is None
    assert claude_env.passthrough_error(["CLAUDE_EFFORT"]) is None
    assert "並び" in claude_env.passthrough_error("CLAUDE_EFFORT")
    assert "残せません" in claude_env.passthrough_error(["CLAUDE_CODE_CHILD_SESSION"])
    assert "読めません" in claude_env.passthrough_error(["A B"])


# --- 方式の定義 -------------------------------------------------------------


def test_default_is_subscription_with_all_features():
    main = accounts.main_account()
    assert main["provider"] == "subscription"
    assert accounts.features(main) == {
        "relogin": True,
        "quota_resume": True,
        "usage_pct": True,
        "remote_link": True,
    }
    assert accounts.remote_control_mode() == "inherit"


def test_account_provider_env_and_view_hides_values(places):
    br = accounts.get("br")
    assert br["error"] is None
    assert br["provider"] == "bedrock"
    view = accounts.provider_view(br)
    assert view["provider_label"] == "Amazon Bedrock"
    assert view["features"] == dict.fromkeys(claude_env.FEATURES, False)
    assert view["env_keys"] == ["AWS_PROFILE", "AWS_REGION"]
    assert "secret-profile" not in json.dumps(view)
    assert accounts.features(accounts.get("mainacct"))["relogin"] is True


def test_global_provider_applies_unless_account_overrides(places):
    write_settings(dict(places["settings"], claude_provider="api_key"))
    assert accounts.get("mainacct")["provider"] == "api_key"
    assert accounts.get("br")["provider"] == "bedrock"


def test_invalid_provider_is_clear_error(places):
    settings = dict(places["settings"])
    settings["accounts"] = [
        settings["accounts"][0],
        dict(settings["accounts"][1], provider="openai"),
    ]
    write_settings(settings)
    br = accounts.get("br")
    assert "openai" in br["error"] and "subscription" in br["error"]
    with pytest.raises(accounts.AccountError):
        accounts.require_usable("br")
    assert ("br", br["error"]) in accounts.account_warnings()
    # 全体の値の誤りは起動を止める
    errors = accounts.startup_errors({"claude_provider": "bogus"})
    assert errors and "claude_provider" in errors[0]
    assert accounts.startup_errors({"remote_control": "maybe"})
    assert accounts.startup_errors({"env_passthrough": ["CLAUDECODE"]})
    assert (
        accounts.startup_errors(
            {
                "claude_provider": "Bedrock",
                "remote_control": "ON",
                "env_passthrough": [],
            }
        )
        == []
    )


def test_invalid_account_env_is_refused_without_value(places):
    settings = dict(places["settings"])
    settings["accounts"] = [
        settings["accounts"][0],
        dict(settings["accounts"][1], env={"CLAUDE_CONFIG_DIR": "C:/x"}),
    ]
    write_settings(settings)
    assert "config_dir" in accounts.get("br")["error"]
    settings["accounts"][1]["env"] = {"TOKEN": 123}
    write_settings(settings)
    assert "文字列" in accounts.get("br")["error"]


def test_extra_env_sets_own_flag_and_drops_others(places):
    br = accounts.get("br")
    extra = accounts.extra_env(br)
    assert extra["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert extra["CLAUDE_CODE_USE_VERTEX"] is None
    assert extra["AWS_REGION"] == "us-east-1"
    env = accounts.apply_env(
        {"PATH": "x", "CLAUDE_CODE_USE_VERTEX": "1"}, accounts.get("mainacct")
    )
    # サブスクリプションでは親から継いだ方式の旗を落とす（以前の CLAUDE* を全部落とす形と同じ結果）
    assert "CLAUDE_CODE_USE_VERTEX" not in env and env["PATH"] == "x"


# --- 使用%・既定の振り分け ---------------------------------------------------


def test_usage_not_applicable_for_metered_account(places):
    result = accounts.usage(accounts.get("br"))
    for window in ("weekly", "five_hour"):
        assert result[window]["known"] is False
        assert result[window]["not_applicable"] is True
        assert "枠がありません" in result[window]["reason"]


def test_default_choice_never_picks_metered_automatically(places):
    usages = {
        "mainacct": {
            "weekly": {"known": True, "used_percentage": 99.0, "stale": False},
            "five_hour": {"known": True, "used_percentage": 10.0, "stale": False},
        },
        "br": accounts.usage(accounts.get("br")),
    }
    name, reason = accounts.default_choice(usages)
    assert name == "mainacct"
    # 割り当ての無い作業場の既定に書いたときだけ選ぶ
    write_settings(dict(places["settings"], unassigned_account="br"))
    name, reason = accounts.default_choice(usages)
    assert name == "br" and "unassigned_account" in reason


# --- 起動 -------------------------------------------------------------------


@pytest.fixture
def spawns(monkeypatch):
    calls = {}

    def direct(argv, cwd, env):
        calls.update(route="direct", argv=argv, env=env)
        return os.getpid()

    def task(argv, cwd, target, run_level="LeastPrivilege", env_overrides=None):
        calls.update(route="task", argv=argv, overrides=env_overrides)
        return os.getpid()

    monkeypatch.setattr(sm, "_spawn_detached", direct)
    monkeypatch.setattr(sm, "_spawn_via_task", task)
    monkeypatch.setattr(sm, "ensure_trusted", lambda path, config_path=None: False)
    monkeypatch.setattr(sm, "record_launched", lambda pid, name, cwd: None)
    return calls


def test_bedrock_launch_gets_env_and_no_remote_control(places, spawns):
    accounts.assign(places["br_cwd"], "developing/br-role", "br", "create")
    write_settings(dict(places["settings"], remote_control="on"))
    sm.launch_session(places["br_cwd"], claude_exe=sys.executable)
    assert spawns["env"]["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert spawns["env"]["AWS_REGION"] == "us-east-1"
    assert spawns["env"]["CLAUDE_CONFIG_DIR"] == places["cfg"]
    assert "--remote-control" not in spawns["argv"]


def test_task_route_carries_extra_env(places, spawns):
    accounts.assign(places["br_cwd"], "developing/br-role", "br", "create")
    other = "1" if sm.process_win_session(os.getpid()) == 0 else "0"
    sm.launch_session(places["br_cwd"], claude_exe=sys.executable, win_session=other)
    request = sm._launcher_request(["a"], "C:\\x", "C:\\r.json", spawns["overrides"])
    assert request["env_overrides"]["CLAUDE_CONFIG_DIR"] == places["cfg"]
    assert request["env_extra"]["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert request["env_extra"]["AWS_PROFILE"] == "secret-profile"


@pytest.mark.parametrize(
    "mode,resume,expected",
    [
        ("inherit", False, None),
        ("inherit", True, "plain"),
        ("on", False, "plain"),
        ("on", True, "plain"),
        ("off", False, None),
        ("off", True, None),
    ],
)
def test_remote_control_setting(places, spawns, monkeypatch, mode, resume, expected):
    write_settings(dict(places["settings"], remote_control=mode))
    monkeypatch.setattr(sm, "validate_resume_target", lambda cwd, sid: None)
    sid = "0123abcd-0000-0000-0000-000000000000" if resume else None
    sm.launch_session(
        places["main_cwd"], claude_exe=sys.executable, resume_session_id=sid
    )
    argv = spawns["argv"]
    if expected is None:
        assert "--remote-control" not in argv
    else:
        i = argv.index("--remote-control")
        assert argv[i + 1] == expected
        assert argv.count("--remote-control") == 1


def test_remote_control_on_without_name_adds_bare_flag(places, spawns):
    write_settings(dict(places["settings"], remote_control="on"))
    sm.launch_session(
        places["main_cwd"], claude_exe=sys.executable, remote_control_name=""
    )
    argv = spawns["argv"]
    assert argv[1] == "--remote-control" and argv[2] == "-n"


def test_launcher_request_filters_extra_and_passthrough():
    request = sm._launcher_request(
        ["a"],
        "C:\\x",
        "C:\\r.json",
        {
            "HOME": "C:\\h",
            sm.EXTRA_ENV_KEY: {
                "AWS_REGION": "x",
                "CLAUDE_CODE_USE_VERTEX": None,
                "CLAUDECODE": "1",
                "HOME": "C:\\evil",
                "BAD NAME": "1",
                "NUM": 3,
            },
            sm.PASSTHROUGH_KEY: ["CLAUDE_EFFORT", "CLAUDECODE"],
        },
    )
    assert request["env_overrides"] == {"HOME": "C:\\h"}
    assert request["env_extra"] == {"AWS_REGION": "x", "CLAUDE_CODE_USE_VERTEX": None}
    assert request["env_passthrough"] == ["CLAUDE_EFFORT"]


def test_task_launcher_applies_extra_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("CLAUDE_EFFORT", "high")
    monkeypatch.setenv("CLAUDECODE", "1")
    env = session_task_launcher.sanitized_env(
        {"HOME": "C:\\h"},
        {
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_USE_VERTEX": None,
            "AWS_REGION": "r",
        },
        ["CLAUDE_EFFORT"],
    )
    upper = {k.upper(): v for k, v in env.items()}
    assert upper["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert "CLAUDE_CODE_USE_VERTEX" not in upper
    assert upper["CLAUDE_EFFORT"] == "high"
    assert "CLAUDECODE" not in upper
    assert upper["AWS_REGION"] == "r" and env["HOME"] == "C:\\h"


def test_task_launcher_script_runs_with_extra_env(tmp_path):
    """起動役（本物のスクリプト）を pythonw と同じく単独で起こしても claude_env を読み、方式の変数を載せる。"""
    out = tmp_path / "env.json"
    child = (
        "import json,os;"
        "json.dump({k: os.environ.get(k) for k in ('CLAUDE_CODE_USE_BEDROCK','AWS_REGION')},"
        f"open(r'{out}','w'))"
    )
    request = tmp_path / "req.json"
    response = tmp_path / "res.json"
    request.write_text(
        json.dumps(
            {
                "argv": [sys.executable, "-c", child],
                "cwd": str(tmp_path),
                "response": str(response),
                "env_extra": {
                    "CLAUDE_CODE_USE_BEDROCK": "1",
                    "AWS_REGION": "us-west-2",
                },
            }
        ),
        "utf-8",
    )
    script = os.path.join(PROJECT_ROOT, "session_task_launcher.py")
    subprocess.run(
        [sys.executable, script, str(request)],
        check=True,
        timeout=30,
        cwd=str(tmp_path),
    )
    assert "pid" in json.loads(response.read_text("utf-8"))
    deadline = time.time() + 20
    while not out.exists() and time.time() < deadline:
        time.sleep(0.2)
    time.sleep(0.3)
    assert json.loads(out.read_text("utf-8")) == {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "AWS_REGION": "us-west-2",
    }


# --- 生死判定 ---------------------------------------------------------------


class FakeProc:
    def __init__(self, name, cmdline=(), created=None, cmdline_error=False):
        self._name = name
        self._cmdline = list(cmdline)
        self._created = created if created is not None else time.time()
        self._cmdline_error = cmdline_error

    def name(self):
        return self._name

    def cmdline(self):
        if self._cmdline_error:
            import psutil

            raise psutil.AccessDenied(1)
        return self._cmdline

    def create_time(self):
        return self._created


@pytest.mark.parametrize(
    "name,cmdline,expected",
    [
        ("claude.exe", ["C:/u/.local/bin/claude.exe"], True),
        (
            "node.exe",
            [
                "C:\\Program Files\\nodejs\\node.exe",
                "C:\\Users\\x\\AppData\\Roaming\\npm\\node_modules\\@anthropic-ai\\claude-code\\cli.js",
                "--resume",
            ],
            True,
        ),
        ("node", ["node", "--no-warnings", "/usr/local/bin/claude", "-n", "x"], True),
        ("node.exe", ["node.exe", "C:/work/server.js"], False),
        ("node.exe", ["node.exe", "C:/work/claude-helper/cli.js"], False),
        ("python.exe", ["python.exe", "claude.py"], False),
    ],
)
def test_is_claude_process(name, cmdline, expected):
    assert sm.is_claude_process(FakeProc(name, cmdline)) is expected


def test_node_without_readable_cmdline_is_not_claude():
    assert sm.is_claude_process(FakeProc("node.exe", cmdline_error=True)) is False


def test_session_alive_accepts_node_claude_and_keeps_start_time_guard():
    started = time.time() - 30
    node = FakeProc(
        "node.exe",
        ["node.exe", "C:/npm/node_modules/@anthropic-ai/claude-code/cli.js"],
        started,
    )
    with mock.patch.object(sm.psutil, "Process", return_value=node):
        assert sm.is_session_alive({"pid": 4321, "startedAt": started * 1000})
        # pid の使い回し（開始時刻が大きく違う）は生きていない
        assert not sm.is_session_alive(
            {"pid": 4321, "startedAt": (started - 3600) * 1000}
        )


def test_relogin_close_orphans_uses_same_check(monkeypatch):
    closed = []
    node = FakeProc("node.exe", ["node.exe", "/x/@anthropic-ai/claude-code/cli.js"])
    node.pid = 77
    node.info = {"name": "node.exe"}
    node.cwd = lambda: rl.RELOGIN_DIR
    other = FakeProc("node.exe", ["node.exe", "server.js"])
    other.pid = 78
    other.info = {"name": "node.exe"}
    other.cwd = lambda: rl.RELOGIN_DIR
    monkeypatch.setattr(rl.psutil, "process_iter", lambda attrs=None: [node, other])
    monkeypatch.setattr(rl, "_close", lambda pid: closed.append(pid))
    rl._close_orphans()
    assert closed == [77]


# --- ログイン更新・枠切れの続き -----------------------------------------------


def test_relogin_refuses_metered_account(places):
    with pytest.raises(rl.ReloginError) as ctx:
        rl._account("br")
    assert "ログイン更新は使えません" in str(ctx.value)
    assert rl._account("mainacct")["name"] == "mainacct"
    rows = {a["name"]: a for a in rl.status()["accounts"]}
    assert rows["br"]["features"]["relogin"] is False
    assert rows["br"]["expiry"] == {"exists": False, "not_applicable": True}
    assert "secret-profile" not in json.dumps(rows["br"])


def _stopped(now):
    return {
        "window": "five_hour",
        "window_label": "5時間枠",
        "resets_at": "10:00",
        "resets_at_epoch": now - 600,
        "at": "2026-11-15T00:00:00Z",
    }


def _session(account):
    return {
        "pid": 99,
        "session_id": "sid-1",
        "cwd": "C:/w",
        "name": "w",
        "status": "idle",
        "kind": "interactive",
        "account": account,
        "status_updated_at": 0,
    }


def test_quota_resume_skips_metered_account(places, tmp_path):
    now = time.time()
    sent = []
    watcher = quota_resume.QuotaResume(
        lambda cwd, sid: "C:/x.jsonl",
        sender=lambda pid, **kw: sent.append(kw["text"]) or {"via": "test"},
        state_file=str(tmp_path / "q.json"),
        quota_stop=lambda path, now=None: _stopped(now),
    )
    with mock.patch.object(quota_resume.sm, "_transcript_sizes", return_value={}):
        assert watcher.tick([_session("br")], {"quota_resume_mode": "on"}, now) == 0
        assert sent == []
        assert (
            watcher.tick([_session("mainacct")], {"quota_resume_mode": "on"}, now) == 1
        )
    assert sent and sent[0].startswith("5時間枠が戻りました（10:00 に戻る予定でした。")


def test_quota_alert_skips_metered_account(places, tmp_path):
    now = time.time()
    stop = dict(
        _stopped(now),
        window="weekly",
        window_label="週の枠",
        resets_at_epoch=now + 3600,
    )
    posted = []
    alert = quota_alert.QuotaAlert(
        lambda cwd, sid: "C:/x.jsonl",
        quota_stop=lambda path, now=None: stop,
        poster=lambda *a, **k: posted.append(a) or "server",
        config_loader=lambda: {"topic": "t", "server": "http://x"},
        state_file=str(tmp_path / "a.json"),
    )
    assert alert.tick([_session("br")], {"quota_alert_mode": "on"}, now) == 0
    assert posted == []


def test_default_resume_text_is_neutral_and_keeps_head():
    text = quota_resume.resume_text(
        {"window_label": "週の枠", "resets_at": "20:00"}, {}
    )
    assert "管理役" not in text and "ほかの役" not in text
    assert text.startswith("週の枠が戻りました（20:00 に戻る予定でした。")
    assert "管理役" not in quota_resume.MANUAL_HINT


def test_resume_text_and_hint_from_settings():
    stop = {"window_label": "5時間枠", "resets_at": "10:00"}
    settings = {
        "quota_resume_text": "{window}が戻りました（{resets}）。管理役の決まりで続けて",
        "quota_resume_manual_hint": "手で頼む形",
    }
    assert quota_resume.resume_text(stop, settings) == (
        "5時間枠が戻りました（10:00）。管理役の決まりで続けて"
    )
    assert quota_resume.manual_hint(settings) == "手で頼む形"
    # 知らない差し込み・文字列でない値は組み込みの文へ退く
    bad = {"quota_resume_text": "{window} {nope}"}
    assert quota_resume.resume_text(stop, bad) == quota_resume.resume_text(stop, {})
    assert quota_resume.manual_hint({"quota_resume_manual_hint": 3}) == (
        quota_resume.MANUAL_HINT
    )


# --- 単価の正規化 -----------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("claude-opus-4-8", "claude-opus-4-8"),
        ("claude-opus-4-8-20260101", "claude-opus-4-8"),
        ("us.anthropic.claude-opus-4-8-20260101-v1:0", "claude-opus-4-8"),
        ("anthropic.claude-sonnet-5-v1:0", "claude-sonnet-5"),
        ("global.anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5"),
        (
            "arn:aws:bedrock:us-east-1:123:inference-profile/apac.anthropic.claude-sonnet-5-5-v1:0",
            "claude-sonnet-5-5",
        ),
        ("claude-opus-4-8@20260101", "claude-opus-4-8"),
        ("publishers/anthropic/models/claude-sonnet-5@20260101", "claude-sonnet-5"),
        ("claude-opus-5-5[1m]", "claude-opus-5-5"),
    ],
)
def test_normalize_model(raw, expected):
    assert ut.normalize_model(raw) == expected
    assert ut.model_price(raw) == ut.MODEL_PRICES[expected]


def test_unknown_model_has_no_price():
    assert ut.model_price("gpt-4o") is None
    assert ut.model_price("us.anthropic.claude-unknown-9-v1:0") is None


# --- 週の始まり -------------------------------------------------------------

JST = timezone(timedelta(hours=9))


def test_default_week_start_is_sunday_2000_jst():
    rule = ut.parse_week_start(None)
    now = datetime(2026, 11, 18, 12, 0, tzinfo=JST)  # 水曜
    assert ut.week_start(now, rule) == ut.week_start(now)
    assert ut.week_start(now) == datetime(2026, 11, 15, 20, 0, tzinfo=JST)


def test_custom_week_start():
    rule = ut.parse_week_start(
        {"weekday": "monday", "time": "09:30", "timezone": "UTC"}
    )
    now = datetime(2026, 11, 16, 9, 0, tzinfo=timezone.utc)  # 月曜 9:00（始まりの前）
    assert ut.week_start(now, rule) == datetime(2026, 11, 9, 9, 30, tzinfo=timezone.utc)
    rule = ut.parse_week_start({"weekday": 4, "timezone": "-05:00"})
    start = ut.week_start(
        datetime(2026, 11, 20, 21, 0, tzinfo=timezone(timedelta(hours=-5))), rule
    )
    assert (start.weekday(), start.hour) == (4, 20)
    assert ut.parse_week_start({"timezone": "Asia/Tokyo"}).hour == 20


@pytest.mark.parametrize(
    "value",
    [
        "sunday",
        {"weekday": "someday"},
        {"time": "25:00"},
        {"timezone": "Mars/Base"},
        {"timezone": "+20:00"},
        {"day": "sunday"},
    ],
)
def test_bad_week_start_is_clear_error(value):
    with pytest.raises(ValueError) as ctx:
        ut.parse_week_start(value)
    assert "usage_week_start" in str(ctx.value)
    # 動いている間に誤った値になったら、既定へ退く
    assert ut.week_rule({"usage_week_start": value}) == ut.parse_week_start(None)


def test_tracker_uses_week_rule_loader(tmp_path):
    projects = tmp_path / "projects"
    (projects / "p").mkdir(parents=True)
    rule = ut.parse_week_start(
        {"weekday": "monday", "time": "00:00", "timezone": "UTC"}
    )
    tracker = ut.UsageTracker(str(projects), week_rule_loader=lambda: rule)
    now = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc).timestamp()
    snapshot = tracker.refresh(now)
    assert snapshot["week_start"].startswith("2026-11-16T00:00")


# --- 本アプリ（API・リンク待ち） -------------------------------------------------


@pytest.fixture
def app_module(places, monkeypatch):
    from test_integration_spec import load_app_module

    module = load_app_module()
    monkeypatch.setattr(module, "broadcast_sessions", lambda: None)
    monkeypatch.setattr(module.socketio, "sleep", lambda sec: None)
    return module


def test_api_accounts_shows_provider_and_features_without_secrets(app_module):
    client = app_module.app.test_client()
    response = client.get("/api/accounts", environ_base={"REMOTE_ADDR": "127.0.0.1"})
    body = response.get_json()
    rows = {a["name"]: a for a in body["accounts"]}
    assert rows["br"]["provider"] == "bedrock"
    assert rows["br"]["features"]["usage_pct"] is False
    assert rows["br"]["env_keys"] == ["AWS_PROFILE", "AWS_REGION"]
    assert rows["mainacct"]["provider"] == "subscription"
    assert rows["mainacct"]["features"]["relogin"] is True
    assert "secret-profile" not in response.get_data(as_text=True)


def test_wait_for_session_does_not_wait_for_link_without_remote_control(
    app_module, monkeypatch
):
    row = {"pid": 5, "cwd": "C:/w", "url": None, "account": "br"}
    calls = []
    monkeypatch.setattr(
        app_module.sm, "list_sessions", lambda: calls.append(1) or [dict(row)]
    )
    monkeypatch.setattr(app_module, "project_key_for_path", lambda path: "k")
    assert app_module.wait_for_session(5, timeout=30)["pid"] == 5
    assert len(calls) == 1
    # サブスクリプションでも remote_control が off なら待たない
    write_settings(dict(places_settings(), remote_control="off"))
    calls.clear()
    row["account"] = "mainacct"
    assert app_module.wait_for_session(5, timeout=30)["pid"] == 5
    assert len(calls) == 1


def test_wait_for_session_still_waits_for_link_on_subscription(app_module, monkeypatch):
    rows = [
        {"pid": 5, "cwd": "C:/w", "url": None, "account": "mainacct"},
        {
            "pid": 5,
            "cwd": "C:/w",
            "url": "https://claude.ai/code/x",
            "account": "mainacct",
        },
    ]
    seen = []

    def listing():
        seen.append(1)
        return [dict(rows[min(len(seen) - 1, 1)])]

    monkeypatch.setattr(app_module.sm, "list_sessions", listing)
    monkeypatch.setattr(app_module, "project_key_for_path", lambda path: "k")
    assert app_module.wait_for_session(5, timeout=30)["url"]
    assert len(seen) == 2


def places_settings():
    with open(accounts.SETTINGS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def test_default_settings_keep_current_behavior(app_module):
    """既定値は今までの動きのまま（host_pc の設定に書かなくても変わらない）。"""
    defaults = app_module.DEFAULT_SETTINGS
    assert defaults["claude_provider"] == "subscription"
    assert defaults["remote_control"] == "inherit"
    assert defaults["env_passthrough"] == []
    assert ut.parse_week_start(defaults["usage_week_start"]) == ut.parse_week_start(
        None
    )
    assert accounts.startup_errors(defaults) == []


# --- 名前づけの claude -p（アカウントの置き場・方式の変数） ---------------------------


def _naming_run(result="`expense-chart`"):
    return mock.Mock(
        return_value=mock.Mock(
            returncode=0,
            stdout=json.dumps({"type": "result", "is_error": False, "result": result}),
            stderr="",
        )
    )


def test_naming_uses_account_place_and_provider_env(places, monkeypatch):
    import project_manager as pm

    trusted = []
    monkeypatch.setattr(
        sm, "resolve_claude_exe", lambda configured=None: "C:/fake/claude.exe"
    )
    monkeypatch.setattr(
        sm, "ensure_trusted", lambda path, config_path=None: trusted.append(config_path)
    )
    run = _naming_run()
    with mock.patch.object(pm.subprocess, "run", run):
        name, err = pm.generate_project_name("経費のグラフ", {}, account="br")
    assert (name, err) == ("expense-chart", None)
    env = run.call_args[1]["env"]
    assert env["CLAUDE_CONFIG_DIR"] == places["cfg"]
    assert env["HOME"] == places["home"] and env["USERPROFILE"] == places["home"]
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1" and env["AWS_REGION"] == "us-east-1"
    assert trusted == [os.path.join(places["cfg"], ".claude.json")]


def test_naming_default_account_fixes_home_of_other_account(places, monkeypatch):
    """本アプリが別アカウントの home で動いていても、本家の名前づけは本家の HOME で起こす（Not logged in の直し）。"""
    import project_manager as pm

    monkeypatch.setattr(
        sm, "resolve_claude_exe", lambda configured=None: "C:/fake/claude.exe"
    )
    monkeypatch.setattr(sm, "ensure_trusted", lambda path, config_path=None: None)
    monkeypatch.setenv("HOME", places["home"])
    monkeypatch.setenv("USERPROFILE", places["home"])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", places["cfg"])
    run = _naming_run()
    with mock.patch.object(pm.subprocess, "run", run):
        pm.generate_project_name("経費のグラフ", {})
    env = run.call_args[1]["env"]
    upper = {k.upper(): v for k, v in env.items()}
    assert upper["HOME"] == accounts.USER_DIR
    assert upper["USERPROFILE"] == accounts.USER_DIR
    assert "CLAUDE_CONFIG_DIR" not in upper
    # unassigned_account に書けば、名前づけもそのアカウントで
    write_settings(dict(places["settings"], unassigned_account="br"))
    with mock.patch.object(pm.subprocess, "run", run):
        pm.generate_project_name("経費のグラフ", {})
    assert run.call_args[1]["env"]["CLAUDE_CONFIG_DIR"] == places["cfg"]


@pytest.mark.parametrize(
    "raw",
    ["`expense-chart`", '"expense-chart"', "'expense-chart'", "**expense-chart**"],
)
def test_quoted_names_are_sanitized(raw):
    import project_manager as pm

    assert pm.sanitize_project_name(raw) == "expense-chart"


# --- 引き継ぎファイルの名前（移しの文・画面） ------------------------------------


def test_move_prompt_and_page_follow_handoff_settings(app_module, monkeypatch):
    import self_clear

    cfg = dict(
        self_clear.text_config({}), handoff_file="HANDOFF.md", handoff_fallback=None
    )
    monkeypatch.setattr(self_clear, "text_config", lambda settings=None: cfg)
    assert app_module.handoff_phrase() == "HANDOFF.md"
    text = app_module.MOVE_DEFAULT_PROMPT.format(
        label="x", handoff=app_module.handoff_phrase()
    )
    assert "のフォルダの HANDOFF.mdを読んで" in text and "NOW.md" not in text
    cfg["handoff_fallback"] = "README.md"
    assert app_module.handoff_phrase() == "HANDOFF.md（無いか空なら README.md）"
    monkeypatch.setattr(app_module, "get_sorted_projects", lambda: [])
    page = (
        app_module.app.test_client()
        .get("/", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        .get_data(as_text=True)
    )
    assert "「HANDOFF.md（無ければ README.md）を読んで続きから」" in page
    assert "引き継ぎは HANDOFF.md などのファイル" in page


def test_default_settings_include_naming_and_handoff(app_module):
    import project_manager as pm

    defaults = app_module.DEFAULT_SETTINGS
    assert defaults["naming_backend"] in pm.NAMING_BACKENDS
    assert (defaults["handoff_file"], defaults["handoff_fallback"]) == (
        "NOW.md",
        "README.md",
    )
    assert "self_clear_resume_text" not in defaults


# --- 名前づけの順番つきの並び（naming_backend） ------------------------------------


@pytest.mark.parametrize(
    "value,ok",
    [
        ("claude", True),
        ("ollama", True),
        ("off", True),
        (["claude", "ollama"], True),
        (["ollama"], True),
        (["claude", "off"], False),
        (["claude", "claude"], False),
        (["claude", "gpt"], False),
        ([], False),
        ("gpt", False),
        (3, False),
    ],
)
def test_naming_backend_error(value, ok):
    import project_manager as pm

    assert (pm.naming_backend_error(value) is None) is ok


@pytest.fixture
def naming(monkeypatch):
    """claude と ollama の名前づけを差し替える（本物は起こさない・呼ばない）。"""
    import project_manager as pm

    calls = []
    outcomes = {}

    def fake(backend):
        def run(chat_text, settings, *rest):
            calls.append(backend)
            result = outcomes[backend]
            return (
                (result, None)
                if not result.startswith("!")
                else (
                    pm.fallback_project_name(),
                    result[1:],
                )
            )

        return run

    monkeypatch.setattr(pm, "_generate_with_claude", fake("claude"))
    monkeypatch.setattr(pm, "_generate_with_ollama", fake("ollama"))
    return pm, calls, outcomes


def test_naming_list_claude_succeeds(naming):
    pm, calls, outcomes = naming
    outcomes.update(claude="expense-chart", ollama="ollama-name")
    name, err, detail = pm.generate_project_name_detail(
        "経費", {"naming_backend": ["claude", "ollama"]}
    )
    assert (name, err, calls) == ("expense-chart", None, ["claude"])
    assert detail == {
        "backend": "claude",
        "tried": [{"backend": "claude", "error": None}],
    }


def test_naming_list_falls_back_to_ollama(naming):
    pm, calls, outcomes = naming
    outcomes.update(
        claude="!claude（haiku）が 60 秒以内に名前を返しませんでした",
        ollama="ollama-name",
    )
    name, err, detail = pm.generate_project_name_detail(
        "経費", {"naming_backend": ["claude", "ollama"]}
    )
    assert (name, err, calls) == ("ollama-name", None, ["claude", "ollama"])
    assert detail["backend"] == "ollama"
    assert "60 秒以内" in detail["tried"][0]["error"]


def test_naming_list_both_fail_gives_dated_name(naming):
    pm, calls, outcomes = naming
    outcomes.update(claude="!Not logged in", ollama="!ollama に繋がりません")
    name, err, detail = pm.generate_project_name_detail(
        "経費", {"naming_backend": ["claude", "ollama"]}
    )
    assert name.startswith("project-") and detail["backend"] is None
    assert "claude: Not logged in" in err and "ollama: ollama に繋がりません" in err
    # 文字列1つは今どおり（落ちた理由はそのまま）
    calls.clear()
    name, err = pm.generate_project_name("経費", {"naming_backend": "claude"})
    assert (
        name.startswith("project-") and err == "Not logged in" and calls == ["claude"]
    )


def test_suggest_reports_naming_backend(app_module, monkeypatch):
    import project_manager as pm

    monkeypatch.setattr(
        pm,
        "generate_project_name_detail",
        lambda text, settings, account=None: (
            "expense-chart",
            None,
            {"backend": "ollama", "tried": [{"backend": "claude", "error": "x"}]},
        ),
    )
    monkeypatch.setattr(
        app_module, "load_settings", lambda: {"naming_backend": ["claude", "ollama"]}
    )
    client = app_module.socketio.test_client(app_module.app)
    client.emit("suggest_project_name", {"text": "経費"})
    events = [e for e in client.get_received() if e["name"] == "project_name_suggested"]
    assert events and events[-1]["args"][0]["naming"]["backend"] == "ollama"


# --- 評価1周目の直し -----------------------------------------------------------


def test_default_trigger_text_fits_paste_threshold_with_deep_cwd():
    """150字の cwd と裏の仕事の一文でも、既定の依頼文は貼り付けにならない長さ（頭は同じ）。"""
    import auto_clear as ac
    import self_clear as sc

    cwd = "C:/" + "/".join(["deep-folder-name"] * 9)
    cwd = (cwd + "/x" * 80)[:150]
    assert len(cwd) == 150
    long_python = "C:/Users/someone/AppData/Local/Programs/Python/Python313/python.exe"
    for background in (0, 3):
        text = ac.trigger_text(5002, python=long_python, background=background, cwd=cwd)
        assert len(text) <= sm.PASTE_THRESHOLD_CHARS, len(text)
        assert text.startswith(sc.AUTOMATED_PREFIXES)
        assert text.startswith(
            "自動の区切りです。引き継ぎを書いて予約し、ターンを終えてください。"
        )
        assert "request_self_clear.py --url http://127.0.0.1:5002" in text
        assert "2 なら" in text
    # 短い cwd なら今までどおりの形（--handoff つき・長い説明）
    text = ac.trigger_text(5002, cwd="C:/w")
    assert "--handoff C:/w/NOW.md" in text and "(1) 下の --handoff" in text


def test_naming_backend_is_case_insensitive():
    import project_manager as pm

    assert pm.naming_backend_error(" Claude ") is None
    assert pm.naming_backend_error(["CLAUDE", "Ollama"]) is None
    assert pm.naming_backends({"naming_backend": ["CLAUDE", "Ollama"]}) == (
        "claude",
        "ollama",
    )
    assert pm.naming_backends({"naming_backend": "OFF"}) == ()


def test_naming_does_not_persist_session(places, monkeypatch):
    import project_manager as pm

    monkeypatch.setattr(
        sm, "resolve_claude_exe", lambda configured=None: "C:/fake/claude.exe"
    )
    monkeypatch.setattr(sm, "ensure_trusted", lambda path, config_path=None: None)
    run = _naming_run()
    with mock.patch.object(pm.subprocess, "run", run):
        pm.generate_project_name("経費のグラフ", {})
    command = run.call_args[0][0]
    assert "--no-session-persistence" in command
    assert command[command.index("--tools") + 1] == ""


def test_oauth_token_is_not_kept_by_default():
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in claude_env.KEEP_VARS
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in sm.sanitize_env(
        {"CLAUDE_CODE_OAUTH_TOKEN": "t"}, passthrough=[]
    )
