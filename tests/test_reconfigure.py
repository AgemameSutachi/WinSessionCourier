# -*- coding: utf-8 -*-
"""一覧の「設定」（動いているセッションの設定を変えて、同じ会話のまま起こし直す）の試験（2026-11-14）。

POST /api/sessions/<pid>/reconfigure と GET /api/sessions/<pid>/config。
止める・起こす・アカウントの移しはすべて差し替え、本物のプロセス・台帳・会話記録には触らない。

実行方法:
    <python> -m pytest tests/test_reconfigure.py --rootdir <このプロジェクト>
"""

import importlib.util
import os
import sys
from unittest import mock

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import access_guard
import auto_clear as ac
import session_manager as sm

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(scope="module")
def app_module():
    spec = importlib.util.spec_from_file_location(
        "claude_web_app_reconfigure", os.path.join(PROJECT_ROOT, "claude-web-app.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _session(**extra):
    base = {
        "pid": 4242,
        "started_at": 1000,
        "name": "demo",
        "cwd": "C:/work/demo",
        "session_id": SID,
        "status": "idle",
        "launched_by_app": True,
        "win_session": 1,
        "elevated": False,
        "account": "main",
        "attention": None,
    }
    base.update(extra)
    return base


@pytest.fixture
def harness(app_module, monkeypatch, tmp_path):
    """差し替え一式。calls に止めた pid・起こした要求・移しの要求を溜める。"""
    calls = {"stop": [], "start": [], "move": [], "precheck": []}
    state = {
        "session": _session(),
        "options": {"model": "opus", "permission_mode": "auto"},
        "background": 0,
        "pending": [],
        "draft": None,
        "start": (
            200,
            {"ok": True, "session": {"pid": 99, "started_at": 2000, "session_id": SID}},
        ),
    }
    auto = mock.Mock()
    auto.keep_marks = ac.KeepMarks(str(tmp_path / "keep.json"))
    auto.assess.side_effect = lambda s: {"background": state["background"]}
    monkeypatch.setattr(app_module, "auto", auto)
    monkeypatch.setattr(app_module, "guard", access_guard.AccessGuard())
    monkeypatch.setattr(app_module, "broadcast_sessions", lambda: None)
    monkeypatch.setattr(
        app_module, "annotated_sessions", lambda: [dict(state["session"])]
    )
    monkeypatch.setattr(
        app_module, "project_key_for_path", lambda cwd: "developing/demo"
    )
    monkeypatch.setattr(app_module, "load_settings", lambda: {})
    monkeypatch.setattr(
        app_module.sm,
        "launch_options_of",
        lambda pid, dropped=None: dict(state["options"]),
    )
    monkeypatch.setattr(
        app_module.self_clear,
        "status",
        lambda: {"pending": state["pending"], "recent": []},
    )
    monkeypatch.setattr(app_module.self_clear, "auto_expectations", lambda: [])
    # 割り当て（本物の台帳は読まない）。既定は動いているアカウントと同じ
    state["expected"] = "main"
    monkeypatch.setattr(app_module.accounts, "state", lambda: {})
    monkeypatch.setattr(
        app_module.accounts,
        "effective_name",
        lambda cwd, current=None: state["expected"],
    )
    # 止める直前の見直しでは生きている（止めた後・止められなかった後の見直しは各試験で替える）
    state["alive"] = True
    monkeypatch.setattr(
        app_module.sm,
        "find_session_by_pid",
        lambda pid: {"pid": pid} if state["alive"] else None,
    )
    monkeypatch.setattr(
        app_module.auto_clear,
        "_relaunch_precheck",
        lambda session, options, exe: calls["precheck"].append(dict(options)),
    )

    def check_input(pid):
        if state["draft"]:
            raise state["draft"]

    monkeypatch.setattr(app_module.sm, "check_input_area", check_input)
    monkeypatch.setattr(
        app_module.sm, "stop_session", lambda pid: calls["stop"].append(pid)
    )

    def start(message, source="api"):
        calls["start"].append(dict(message))
        return state["start"]

    monkeypatch.setattr(app_module, "start_session_request", start)

    def move(message, source="api", launch_options=None):
        calls["move"].append(
            {"message": dict(message), "launch_options": launch_options}
        )
        return 200, {
            "ok": True,
            "pid": 77,
            "previous": "main",
            "session": {"pid": 77, "started_at": 3000},
        }

    monkeypatch.setattr(app_module, "move_account_request", move)
    # 一覧の「残す」印が本物の置き場を読まないよう、list_sessions も差し替える
    monkeypatch.setattr(
        app_module.sm,
        "list_sessions",
        lambda: [dict(state["session"]), {"pid": 99, "started_at": 2000}],
    )
    client = app_module.app.test_client()
    return client, calls, state


def post(client, body):
    response = client.post("/api/sessions/4242/reconfigure", json=body)
    return response.status_code, response.get_json()


def test_keys_follow_launch_options(app_module):
    # 起動オプションの項目が増えたら、一覧の「設定」でも変えられるように（並びの食い違いを知らせる）
    assert app_module.RECONFIGURE_KEYS[:-2] == app_module.LAUNCH_OPTION_KEYS
    assert app_module.RECONFIGURE_KEYS[-2:] == ("chrome", "account")


def test_config_returns_current_and_blockers(harness):
    client, calls, state = harness
    state["session"] = _session(status="busy")
    body = client.get("/api/sessions/4242/config").get_json()
    assert body["ok"] is True
    assert body["current"] == {
        "model": "opus",
        "permission_mode": "auto",
        "effort": "",
        "chrome": None,
        "win_session": "1",
        "elevation": "standard",
        "account": "main",
    }
    assert [b["code"] for b in body["blockers"]] == ["busy"]
    assert body["blockers"][0]["forceable"] is True
    assert client.get("/api/sessions/1/config").status_code == 404


def test_changes_model_and_keeps_the_rest(harness):
    client, calls, state = harness
    status, body = post(client, {"model": "sonnet"})
    assert status == 200 and body["ok"] is True
    assert body["changed"] == ["model"] and body["pid"] == 99
    assert calls["stop"] == [4242]
    started = calls["start"][0]
    # 同じ会話の続き・変えない項目は今の値（起動先も今いるデスクトップのまま）
    assert started["resume"] == SID and started["project"] == "developing/demo"
    assert started["model"] == "sonnet" and started["permission_mode"] == "auto"
    assert started["win_session"] == "1" and started["elevation"] == "standard"
    assert "chrome" not in started


def test_empty_string_means_default(harness):
    client, calls, state = harness
    status, body = post(client, {"permission_mode": "", "win_session": "0"})
    assert status == 200
    assert calls["start"][0]["permission_mode"] == ""
    assert calls["start"][0]["win_session"] == "0"


def test_chrome_can_be_switched(harness):
    client, calls, state = harness
    status, _ = post(client, {"chrome": True})
    assert status == 200 and calls["start"][0]["chrome"] is True


def test_no_change_is_refused_without_stopping(harness):
    client, calls, state = harness
    status, body = post(client, {"model": "opus"})
    assert status == 400 and body["code"] == "no_change"
    assert calls["stop"] == [] and calls["start"] == []


@pytest.mark.parametrize(
    "session, background, code",
    [
        (_session(status="busy"), 0, "busy"),
        (_session(attention={"label": "許可待ち"}), 0, "attention"),
        (_session(), 2, "background"),
    ],
)
def test_soft_blockers_need_force(harness, session, background, code):
    client, calls, state = harness
    state["session"], state["background"] = session, background
    status, body = post(client, {"model": "sonnet"})
    assert status == 409 and body["code"] == "needs_force"
    assert [b["code"] for b in body["blockers"]] == [code]
    assert calls["stop"] == []
    status, body = post(client, {"model": "sonnet", "force": True})
    assert status == 200 and calls["stop"] == [4242]


@pytest.mark.parametrize(
    "session, pending",
    [
        (_session(launched_by_app=False), []),
        (_session(session_id=None), []),
        (_session(), [{"pid": 4242}]),
    ],
)
def test_hard_blockers_cannot_be_forced(harness, session, pending):
    client, calls, state = harness
    state["session"], state["pending"] = session, pending
    status, body = post(client, {"model": "sonnet", "force": True})
    assert status == 409 and body["code"] == "blocked"
    assert calls["stop"] == []


def test_draft_is_never_discarded(harness):
    client, calls, state = harness
    state["draft"] = sm.SessionDraftError("書きかけがあります")
    status, body = post(client, {"model": "sonnet", "force": True})
    assert status == 409 and body["code"] == "draft_present"
    assert calls["stop"] == []


def test_unknown_input_area_needs_force(harness):
    client, calls, state = harness
    state["draft"] = sm.SessionError("入力欄が見えません")
    status, body = post(client, {"model": "sonnet"})
    assert status == 409 and body["code"] == "input_unknown"
    status, body = post(client, {"model": "sonnet", "force": True})
    assert status == 200


@pytest.mark.parametrize(
    "body",
    [
        {"model": 1},
        {"chrome": "true"},
        {"force": "yes"},
        {"win_session": "5"},
        {"elevation": "root"},
        {"account": ""},
    ],
)
def test_bad_values_are_refused_before_stopping(harness, body):
    client, calls, state = harness
    status, _ = post(client, body)
    assert status == 400
    assert calls["stop"] == []


def test_account_change_carries_the_conversation(harness):
    client, calls, state = harness
    status, body = post(
        client, {"account": "account_b", "model": "", "prompt": "続きから"}
    )
    assert status == 200 and body["pid"] == 77
    assert body["changed"] == ["model", "account"]
    # 止めるのは移しの口に任せる（ここでは止めない）
    assert calls["stop"] == [] and calls["start"] == []
    move = calls["move"][0]
    assert move["message"]["carry_session"] is True
    assert move["message"]["account"] == "account_b"
    assert move["message"]["prompt"] == "続きから"
    # 「既定」へ戻したモデルは元の値で埋め戻さない
    assert move["launch_options"]["model"] == ""
    assert move["launch_options"]["win_session"] == "1"


def test_failed_start_after_stop_explains_how_to_resume(harness):
    client, calls, state = harness
    state["start"] = (502, {"ok": False, "error": "登録されません", "pid": 98})
    status, body = post(client, {"model": "sonnet"})
    assert status == 502 and body["ok"] is False
    assert SID in body["error"] and "続きから再開" in body["error"]
    assert calls["stop"] == [4242]


def test_keep_mark_is_carried_to_new_process(app_module, harness):
    client, calls, state = harness
    marks = app_module.auto.keep_marks
    # 元のプロセスに「残す」印を付けてから変える
    marks.set(state["session"], True)
    status, _ = post(client, {"model": "sonnet"})
    assert status == 200
    assert marks.is_kept({"pid": 99, "started_at": 2000})


def test_keep_mark_is_carried_on_account_change(app_module, harness):
    client, calls, state = harness
    marks = app_module.auto.keep_marks
    marks.set(state["session"], True)
    status, body = post(client, {"account": "account_b"})
    assert status == 200
    assert marks.is_kept({"pid": 77, "started_at": 3000})
    # 移しの口の previous（前のアカウントの名前）は上書きしない
    assert body["previous"] == "main"
    assert body["previous_config"]["account"] == "main"


def test_shell_status_counts_as_background_work(harness):
    # shell は裏の仕事を持った入力待ち。会話記録から数えられなくても force なしでは止めない
    client, calls, state = harness
    state["session"] = _session(status="shell")
    status, body = post(client, {"model": "sonnet"})
    assert status == 409 and body["code"] == "needs_force"
    assert [b["code"] for b in body["blockers"]] == ["background"]
    assert calls["stop"] == []


def test_failed_background_check_is_not_treated_as_none(app_module, harness):
    client, calls, state = harness
    app_module.auto.assess.side_effect = RuntimeError("読めない")
    status, body = post(client, {"model": "sonnet"})
    assert status == 409 and body["code"] == "needs_force"
    assert [b["code"] for b in body["blockers"]] == ["background_unknown"]
    assert calls["stop"] == []


def test_failed_reservation_check_blocks(app_module, harness, monkeypatch):
    client, calls, state = harness

    def broken():
        raise RuntimeError("読めない")

    monkeypatch.setattr(app_module.self_clear, "status", broken)
    status, body = post(client, {"model": "sonnet", "force": True})
    assert status == 409 and body["code"] == "blocked"
    assert calls["stop"] == []


def test_desktop_number_two_is_read_as_desktop(harness):
    # サインインし直し・RDP でデスクトップの番号が 2 になっても、変えない限りデスクトップ（1）で起こす
    client, calls, state = harness
    state["session"] = _session(win_session=2)
    status, _ = post(client, {"model": "sonnet"})
    assert status == 200
    assert calls["start"][0]["win_session"] == "1"


def test_account_mismatch_is_refused_before_stopping(harness):
    # 割り当てと違うアカウントで動いている行は、アカウントを変えずに起こすと記録の無い置き場で起きる
    client, calls, state = harness
    state["expected"] = "account_b"
    status, body = post(client, {"model": "sonnet", "force": True})
    assert status == 409 and body["code"] == "blocked"
    assert [b["code"] for b in body["blockers"]] == ["account_mismatch"]
    assert calls["stop"] == [] and calls["start"] == []
    # アカウントを変える道も断る（移しは割り当て側の古い写しから続きを起こしうる）
    status, body = post(client, {"account": "other", "force": True})
    assert status == 409 and calls["move"] == []
    # 開いたときの理由にも出る（選ぶ前に分かる）
    config = client.get("/api/sessions/4242/config").get_json()
    assert [b["code"] for b in config["blockers"]] == ["account_mismatch"]


def test_unknown_assignment_blocks(app_module, harness, monkeypatch):
    client, calls, state = harness

    def broken(cwd, current=None):
        raise app_module.accounts.AccountError("設定に誤り")

    monkeypatch.setattr(app_module.accounts, "effective_name", broken)
    status, body = post(client, {"model": "sonnet", "force": True})
    assert status == 409 and body["code"] == "blocked"
    assert [b["code"] for b in body["blockers"]] == ["account_unknown"]
    assert calls["stop"] == []


def test_not_registered_is_not_told_to_resume_at_once(harness):
    client, calls, state = harness
    state["start"] = (
        502,
        {
            "ok": False,
            "code": "not_registered",
            "error": "登録されませんでした。",
            "pid": 98,
            "screen": ["x"],
        },
    )
    status, body = post(client, {"model": "sonnet"})
    assert status == 502 and body["code"] == "not_registered"
    assert "PID 98" in body["error"] and "一覧に出るか" in body["error"]
    assert body["screen"] == ["x"]


def test_move_in_progress_is_refused_before_stopping(app_module, harness):
    client, calls, state = harness
    assert app_module._move_lock.acquire(blocking=False)
    try:
        status, body = post(client, {"model": "sonnet"})
    finally:
        app_module._move_lock.release()
    assert status == 409 and body["code"] == "in_progress"
    assert calls["stop"] == []


def test_process_that_ended_before_stop_is_relaunched(app_module, harness, monkeypatch):
    client, calls, state = harness

    def stop_ended(pid):
        # 止めようとした時にはもう終わっていた
        state["alive"] = False
        raise sm.SessionError("もう居ません")

    monkeypatch.setattr(app_module.sm, "stop_session", stop_ended)
    status, _ = post(client, {"model": "sonnet"})
    assert status == 200 and calls["start"]
    # まだ生きていて止められないなら、起こさずに 502
    calls["start"].clear()
    state["alive"] = True

    def stop_refused(pid):
        raise sm.SessionError("拒否されました")

    monkeypatch.setattr(app_module.sm, "stop_session", stop_refused)
    status, body = post(client, {"model": "sonnet"})
    assert status == 502 and calls["start"] == []
    assert "設定は変えていません" in body["error"]


def test_session_gone_during_checks_is_refused(harness):
    # 確かめている間にほかの道が止めていたら、起こさずに 409（「止めました」と誤って言わない）
    client, calls, state = harness
    state["alive"] = False
    status, body = post(client, {"model": "sonnet"})
    assert status == 409 and body["code"] == "gone"
    assert calls["stop"] == [] and calls["start"] == []


def test_second_request_while_in_progress_is_refused(app_module, harness):
    client, calls, state = harness
    assert app_module._reconfigure_lock.acquire(blocking=False)
    try:
        status, body = post(client, {"account": "account_b"})
    finally:
        app_module._reconfigure_lock.release()
    # アカウントを変える道も同じ鍵で断る
    assert status == 409 and body["code"] == "in_progress"
    assert calls["move"] == []


def test_explicit_launch_options_are_not_refilled_by_move(app_module, monkeypatch):
    """move_account_request に launch_options を渡すと、元の値・前の起動先で埋め戻さない（本物の関数で通す）。"""
    started = []
    running = [{"pid": 4242, "status": "idle", "session_id": SID, "win_session": 1}]
    monkeypatch.setattr(app_module, "resolve_project_path", lambda key: "C:/work/demo")
    monkeypatch.setattr(
        app_module.accounts,
        "require_usable",
        lambda name: {"name": name, "label": name},
    )
    monkeypatch.setattr(
        app_module.accounts, "resolve", lambda path: ("main", "assigned")
    )
    monkeypatch.setattr(
        app_module.accounts,
        "claude_home",
        lambda account, default: f"C:/home/{account['name']}",
    )
    monkeypatch.setattr(
        app_module.accounts,
        "assign",
        lambda path, key, name, by: {"mirror": None},
    )
    monkeypatch.setattr(app_module, "_mirror_warning", lambda assigned: None)
    monkeypatch.setattr(app_module, "_sessions_in", lambda path: list(running))
    monkeypatch.setattr(app_module.sm, "check_transcript_copy", lambda *a: None)
    monkeypatch.setattr(
        app_module.sm,
        "copy_transcript",
        lambda *a: {"copied": 1, "set_aside": []},
    )
    monkeypatch.setattr(
        app_module.sm,
        "launch_options_of",
        lambda pid, dropped=None: {"model": "opus", "chrome": True},
    )
    monkeypatch.setattr(app_module.sm, "stop_session", lambda pid: None)

    def start(message, source="api"):
        started.append(dict(message))
        return 200, {"ok": True, "session": {"pid": 77, "session_id": SID}}

    monkeypatch.setattr(app_module, "start_session_request", start)
    status, body = app_module.move_account_request(
        {"project": "developing/demo", "account": "account_b", "carry_session": True},
        launch_options={"model": "", "win_session": "", "elevation": ""},
    )
    assert status == 200, body
    launch = started[0]
    assert launch["model"] == "" and "chrome" not in launch
    assert launch["win_session"] == "" and launch["resume"] == SID
    # 渡さない今までの呼び手は、元の値と前の起動先を引き継ぐ
    started.clear()
    status, body = app_module.move_account_request(
        {"project": "developing/demo", "account": "account_b", "carry_session": True}
    )
    assert status == 200, body
    assert started[0]["model"] == "opus" and started[0]["chrome"] is True
    assert started[0]["win_session"] == "1"
