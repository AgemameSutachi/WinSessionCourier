# -*- coding: utf-8 -*-
"""一覧の各行の「最後の入力・応答の時刻」と「文脈の上限・使用%」（session_activity.py）の試験。

守りたい性質:
- 入力は会話の末尾の口と同じ判定（サイドチェーン・isMeta・compact の要約・コマンドの記録・
  道具の結果だけの記録は数えない）。裏の仕事の完了通知も数えない。応答は <synthetic> を数えない。
- 末尾から後ろ向きに塊で読み、初回は先頭まで・以後は前に読み終えた位置まで（間を飛ばさない）。
  大きさと更新時刻が同じなら読み直さない（キャッシュ）。読めなければ None で、例外を出さない。
- 上限は statusline → 設定（整数・辞書の前方一致で長い鍵を優先）→ statusline で学んだモデルごとの上限
  （statusline_model）→ [1m] → 観測 20万超 → 20万 の順。
- build_sessions_payload の各行に新しい鍵が付く（1行の失敗で一覧を落とさない）。

本物の会話記録・statusline の置き場には触らない（すべて tmp_path）。
"""

import importlib.util
import json
import os
import sys
import time

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import session_activity as sa
import session_manager as sm
import usage_tracker as ut

SID = "11111111-2222-3333-4444-555555555555"


def write_rows(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def user(text, at, **extra):
    row = {
        "type": "user",
        "timestamp": at,
        "message": {"role": "user", "content": text},
    }
    row.update(extra)
    return row


def assistant(at, model="claude-opus-5-5", **extra):
    row = {
        "type": "assistant",
        "timestamp": at,
        "message": {
            "id": f"m-{at}",
            "model": model,
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 1000},
        },
    }
    row.update(extra)
    return row


# --- 最後の発言・応答 --------------------------------------------------------


def test_turn_times_skip_non_human_records(tmp_path):
    path = tmp_path / "t.jsonl"
    write_rows(
        path,
        [
            user("最初の依頼", "2026-11-15T01:00:00Z"),
            assistant("2026-11-15T01:00:05Z"),
            # 以下は人の発言に数えない
            user(
                [{"type": "tool_result", "tool_use_id": "x", "content": "結果"}],
                "2026-11-15T01:01:00Z",
            ),
            user("<command-name>/clear</command-name>", "2026-11-15T01:02:00Z"),
            user("メタ", "2026-11-15T01:03:00Z", isMeta=True),
            user("要約", "2026-11-15T01:04:00Z", isCompactSummary=True),
            user("横道", "2026-11-15T01:05:00Z", isSidechain=True),
            user(
                "<task-notification>…</task-notification>",
                "2026-11-15T01:06:00Z",
                origin={"kind": "task-notification"},
            ),
            assistant("2026-11-15T01:07:00Z"),
            # 横道と <synthetic> は応答に数えない
            assistant("2026-11-15T01:08:00Z", isSidechain=True),
            assistant("2026-11-15T01:09:00Z", model="<synthetic>"),
        ],
    )
    times = sa.scan_turn_times(str(path))
    assert times == {
        "last_user_at": "2026-11-15T01:00:00Z",
        "last_assistant_at": "2026-11-15T01:07:00Z",
    }


def test_backward_scan_reaches_far_input_with_small_chunks(tmp_path):
    """初回は上限の窓を置かず、先頭まで後ろ向きに読む（入力が何十MBも前にある記録の縮図）。"""
    path = tmp_path / "t.jsonl"
    blob = {"type": "api-request-blob", "hash": "x", "body": "u" * 3000 + '"user"'}
    tool = user(
        [{"type": "tool_result", "tool_use_id": "x", "content": "r" * 3000}],
        "2026-11-15T01:00:09Z",
    )
    rows = [user("ずっと前の依頼", "2026-11-15T01:00:00Z")]
    rows += [assistant("2026-11-15T01:00:05Z")]
    # 塊（500バイト）に対して数百倍の量を後ろへ積む
    rows += [blob, tool] * 60
    write_rows(path, rows)
    assert sa.TurnTimes(chunk_bytes=500).times(str(path)) == {
        "last_user_at": "2026-11-15T01:00:00Z",
        "last_assistant_at": "2026-11-15T01:00:05Z",
    }
    assert sa.scan_turn_times(str(path), chunk_bytes=777)["last_user_at"] == (
        "2026-11-15T01:00:00Z"
    )


def test_line_across_chunk_boundaries_is_joined(tmp_path):
    """塊の境目をまたぐ行（塊より長い行も）を、前の塊とつないで1行として読む。"""
    path = tmp_path / "t.jsonl"
    long_input = user("長い依頼" + "あ" * 800, "2026-11-15T03:00:00Z")
    write_rows(path, [assistant("2026-11-15T02:00:00Z"), long_input])
    for chunk in (7, 64, 100, 333, 4096):
        got = sa.scan_turn_times(str(path), chunk_bytes=chunk)
        assert got == {
            "last_user_at": "2026-11-15T03:00:00Z",
            "last_assistant_at": "2026-11-15T02:00:00Z",
        }, chunk


def test_lines_over_limit_are_not_parsed(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    write_rows(path, [user("依頼" + "x" * 3000, "2026-11-15T01:00:00Z")])
    monkeypatch.setattr(sa, "MAX_LINE_BYTES", 1000)
    assert sa.scan_turn_times(str(path))["last_user_at"] is None


def test_turn_times_cache_and_missing_file(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    write_rows(path, [user("依頼", "2026-11-15T01:00:00Z")])
    reader = sa.TurnTimes()
    calls = []
    real = sa.scan_backward
    monkeypatch.setattr(
        sa,
        "scan_backward",
        lambda f, low, size, chunk: calls.append((low, size))
        or real(f, low, size, chunk),
    )
    first = reader.times(str(path))
    assert first["last_user_at"] == "2026-11-15T01:00:00Z"
    assert first["last_assistant_at"] is None
    calls.clear()
    reader.times(str(path))
    assert calls == []  # 大きさと更新時刻が同じなら読み直さない
    size = os.path.getsize(path)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(assistant("2026-11-15T01:00:09Z")) + "\n")
    got = reader.times(str(path))
    assert got["last_assistant_at"] == "2026-11-15T01:00:09Z"
    # 前に読み終えた位置を下限に読み、見つからなかった側（入力）は前の値を保つ
    assert calls == [(size, os.path.getsize(path))]
    assert got["last_user_at"] == "2026-11-15T01:00:00Z"
    # 無いファイル・None でも例外を出さない
    assert reader.times(str(tmp_path / "none.jsonl")) == {
        "last_user_at": None,
        "last_assistant_at": None,
    }
    assert reader.times(None)["last_user_at"] is None


def test_large_increment_does_not_skip_the_gap(tmp_path):
    """増え分が大きくても間を飛ばさない（評価役の gap.py の形: 新しい入力の後に 1.2MB の道具の結果）。"""
    path = tmp_path / "t.jsonl"
    write_rows(
        path,
        [user("最初", "2026-11-15T01:00:00Z"), assistant("2026-11-15T01:00:01Z")],
    )
    reader = sa.TurnTimes()
    reader.times(str(path))
    big = user(
        [{"type": "tool_result", "tool_use_id": "t", "content": "z" * 1_200_000}],
        "2026-11-15T02:00:02Z",
    )
    with open(path, "a", encoding="utf-8") as f:
        for row in (user("新しい入力", "2026-11-15T02:00:00Z"), big):
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    assert reader.times(str(path)) == {
        "last_user_at": "2026-11-15T02:00:00Z",
        "last_assistant_at": "2026-11-15T01:00:01Z",
    }


def test_partial_line_is_read_once_complete(tmp_path):
    """書きかけの行は数えず、書き終わった後の読みで拾う（読み終えた位置を行の途中へ進めない）。"""
    path = tmp_path / "t.jsonl"
    write_rows(path, [user("依頼", "2026-11-15T01:00:00Z")])
    reader = sa.TurnTimes(chunk_bytes=50)
    reader.times(str(path))
    line = json.dumps(assistant("2026-11-15T01:00:07Z"))
    with open(path, "a", encoding="utf-8") as f:
        f.write(line[:30])
    assert reader.times(str(path))["last_assistant_at"] is None
    with open(path, "a", encoding="utf-8") as f:
        f.write(line[30:] + "\n")
    assert reader.times(str(path))["last_assistant_at"] == "2026-11-15T01:00:07Z"
    assert reader.times(str(path))["last_user_at"] == "2026-11-15T01:00:00Z"


def test_rewritten_smaller_file_is_read_again(tmp_path):
    path = tmp_path / "t.jsonl"
    write_rows(
        path,
        [user("依頼", "2026-11-15T01:00:00Z"), assistant("2026-11-15T01:00:05Z")],
    )
    reader = sa.TurnTimes()
    reader.times(str(path))
    write_rows(path, [user("新", "2026-11-15T02:00:00Z")])
    assert reader.times(str(path)) == {
        "last_user_at": "2026-11-15T02:00:00Z",
        "last_assistant_at": None,
    }


# --- 文脈の上限 --------------------------------------------------------------


def write_statusline(directory, session_id, size=1_000_000, model="claude-opus-5-5"):
    data = {"model": model, "context_window": {"context_window_size": size}}
    with open(
        os.path.join(directory, f"{session_id}.json"), "w", encoding="utf-8"
    ) as f:
        json.dump(data, f)


def resolve(
    statusline_dir=None,
    settings=None,
    launch=None,
    model=None,
    tokens=None,
    learned=None,
):
    return sa.resolve_context_window(
        SID, statusline_dir, settings or {}, launch, model, tokens, learned
    )


def test_window_from_statusline(tmp_path):
    write_statusline(str(tmp_path), SID, model={"id": "claude-opus-5-5[1m]"})
    got = resolve(str(tmp_path), {"context_window_tokens": 5000}, tokens=100_000)
    assert got == {
        "context_window": 1_000_000,
        "context_pct": 10.0,
        "context_window_source": "statusline",
        "model": "claude-opus-5-5[1m]",
    }


def test_broken_or_missing_statusline_falls_through(tmp_path):
    (tmp_path / f"{SID}.json").write_text("{壊れ", "utf-8")
    assert resolve(str(tmp_path), tokens=1000)["context_window_source"] == "default"
    write_statusline(str(tmp_path), SID, size="大きい")
    assert resolve(str(tmp_path), tokens=1000)["context_window_source"] == "default"
    # 置き場はあるがこの会話のファイルが無い
    os.remove(tmp_path / f"{SID}.json")
    got = resolve(str(tmp_path), model="claude-sonnet-5", tokens=50_000)
    assert got["context_window"] == 200_000 and got["context_pct"] == 25.0
    assert got["model"] == "claude-sonnet-5"


def test_window_from_setting_int_and_dict():
    assert resolve(settings={"context_window_tokens": 400_000}, tokens=100_000) == {
        "context_window": 400_000,
        "context_pct": 25.0,
        "context_window_source": "setting",
        "model": None,
    }
    table = {
        "context_window_tokens": {
            "claude-opus": 300_000,
            "claude-opus-5-5": 1_000_000,
            "claude-haiku": 0,  # 正でない値は使わない
        }
    }
    # 長い鍵を優先する・日付の尾は外して引く
    got = resolve(settings=table, model="claude-opus-5-5-20260101", tokens=10)
    assert (got["context_window"], got["context_window_source"]) == (
        1_000_000,
        "setting",
    )
    got = resolve(settings=table, model="claude-opus-4-8", tokens=10)
    assert got["context_window"] == 300_000
    # 当たる鍵が無い・正でない値 → 次の決め方
    assert (
        resolve(settings=table, model="claude-haiku-4-5")["context_window_source"]
        == "default"
    )
    # 辞書でモデル名が分からないときは起動の指定で引く
    got = resolve(settings={"context_window_tokens": {"opus": 500_000}}, launch="opus")
    assert got["context_window"] == 500_000 and got["model"] == "opus"
    # 真偽値は数として扱わない
    assert (
        resolve(settings={"context_window_tokens": True})["context_window_source"]
        == "default"
    )


def test_window_from_model_suffix_observed_and_default():
    got = resolve(launch="opus[1m]", model="claude-opus-5-5", tokens=50_000)
    assert got["context_window_source"] == "model_suffix"
    assert got["context_window"] == 1_000_000 and got["context_pct"] == 5.0
    got = resolve(model="claude-sonnet-5[1m]")
    assert got["context_window_source"] == "model_suffix" and got["context_pct"] is None
    got = resolve(model="claude-opus-5-5", tokens=250_000)
    assert (got["context_window"], got["context_window_source"]) == (
        1_000_000,
        "observed",
    )
    got = resolve(model="claude-opus-5-5", tokens=200_000)
    assert (
        got["context_window"],
        got["context_window_source"],
        got["context_pct"],
    ) == (
        200_000,
        "default",
        100.0,
    )


def test_learned_windows_from_other_statusline_copies(tmp_path, monkeypatch):
    """statusline の無いアカウントの行も、ほかの写しで学んだモデルごとの上限で決める。"""
    monkeypatch.setattr(sa, "_learned", {"at": None, "dirs": None, "map": {}})
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    write_statusline(str(one), "a", size=1_000_000, model="claude-opus-5-5[1m]")
    write_statusline(str(one), "b", size=200_000, model={"id": "claude-sonnet-5"})
    write_statusline(str(two), "c", size=400_000, model="claude-opus-5-5")
    (two / "broken.json").write_text("{壊れ", "utf-8")
    os.utime(one / "a.json", (1000, 1000))
    os.utime(two / "c.json", (2000, 2000))
    dirs = [str(one), str(two), None, str(tmp_path / "none")]
    learned = sa.learned_windows(dirs)
    # 同じモデルは更新の新しい写し（c）が勝つ。付け足しは外して比べる
    assert learned == {"claude-opus-5-5": 400_000, "claude-sonnet-5": 200_000}
    got = resolve(model="claude-opus-5-5", tokens=100_000, learned=learned)
    assert (got["context_window"], got["context_window_source"]) == (
        400_000,
        "statusline_model",
    )
    # 設定が先・[1m] で起こした行に 1M 未満の学んだ値は使わない
    got = resolve(
        settings={"context_window_tokens": 300_000},
        model="claude-opus-5-5",
        learned=learned,
    )
    assert got["context_window_source"] == "setting"
    got = resolve(launch="sonnet[1m]", model="claude-sonnet-5", learned=learned)
    assert got["context_window_source"] == "model_suffix"
    # 10分のあいだは覚えた対応を使う（写しを消しても変わらない）
    write_statusline(str(two), "c", size=123, model="claude-opus-5-5")
    assert sa.learned_windows(dirs)["claude-opus-5-5"] == 400_000
    later = sa.learned_windows(dirs, now=time.time() + 601)
    assert later["claude-opus-5-5"] == 123


def test_setting_error():
    assert sa.setting_error(None) is None
    assert sa.setting_error(1_000_000) is None
    assert sa.setting_error({"claude-opus": 1_000_000}) is None
    assert sa.setting_error(0)
    assert sa.setting_error(True)
    assert sa.setting_error("1000000")
    assert sa.setting_error({"claude-opus": "大"})


def test_launch_model_of_reads_flag_and_caches():
    calls = []

    def reader(pid):
        calls.append(pid)
        return ["claude", "--model", "opus[1m]", "--", "--model", "x"]

    session = {"pid": 9_999_991, "started_at": 1}
    assert sa.launch_model_of(session, reader) == "opus[1m]"
    assert sa.launch_model_of(session, reader) == "opus[1m]"
    assert calls == [9_999_991]
    assert (
        sa.launch_model_of(
            {"pid": 9_999_992, "started_at": 1}, lambda p: ["claude", "--model=sonnet"]
        )
        == "sonnet"
    )
    assert sa.launch_model_of({"pid": None}) is None


def test_context_info_returns_model(tmp_path):
    path = tmp_path / "t.jsonl"
    write_rows(
        path, [user("依頼", "2026-11-15T01:00:00Z"), assistant("2026-11-15T01:00:01Z")]
    )
    tracker = ut.UsageTracker("unused")
    assert tracker.context_info(str(path)) == (1010, "claude-opus-5-5")
    assert tracker.context_tokens(str(path)) == 1010
    assert tracker.context_info(str(tmp_path / "none")) == (None, None)


def test_context_info_searches_backward_past_tail_window(tmp_path, monkeypatch):
    """末尾の窓に応答が無いときは、塊ごとに後ろ向きに先頭へ向けて探す（大きさ・更新時刻のキャッシュは保つ）。"""
    monkeypatch.setattr(ut, "CONTEXT_TAIL_BYTES", 300)
    monkeypatch.setattr(ut, "BACKWARD_CHUNK_BYTES", 128)
    path = tmp_path / "t.jsonl"
    tool = user(
        [{"type": "tool_result", "tool_use_id": "x", "content": "r" * 400}],
        "2026-11-15T01:00:09Z",
    )
    write_rows(path, [assistant("2026-11-15T01:00:01Z"), tool, tool, tool])
    tracker = ut.UsageTracker("unused")
    assert tracker.context_info(str(path)) == (1010, "claude-opus-5-5")
    calls = []
    real = ut.iter_lines_backward
    monkeypatch.setattr(
        ut, "iter_lines_backward", lambda *a, **k: calls.append(1) or real(*a, **k)
    )
    assert tracker.context_info(str(path)) == (1010, "claude-opus-5-5")
    assert calls == []  # 同じ大きさ・更新時刻なら読み直さない
    # 応答が1つも無い記録は (None, None)
    write_rows(path, [tool, tool])
    assert tracker.context_info(str(path)) == (None, None)


# --- 一覧の行 ----------------------------------------------------------------


@pytest.fixture
def app_module():
    spec = importlib.util.spec_from_file_location(
        "claude_web_app_activity", os.path.join(PROJECT_ROOT, "claude-web-app.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_payload_rows_get_activity_and_context_window(
    app_module, tmp_path, monkeypatch
):
    statusline = tmp_path / "statusline"
    statusline.mkdir()
    write_statusline(str(statusline), SID, size=1_000_000)
    good = tmp_path / "good.jsonl"
    write_rows(
        good,
        [user("依頼", "2026-11-15T01:00:00Z"), assistant("2026-11-15T01:00:05Z")],
    )
    rows = [
        {
            "pid": 1,
            "session_id": SID,
            "cwd": "C:/w/a",
            "account": "sub",
            "status": "idle",
        },
        {
            "pid": 2,
            "session_id": "other",
            "cwd": "C:/w/b",
            "account": "main",
            "status": "idle",
        },
    ]
    monkeypatch.setattr(sm, "list_sessions", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(app_module.notification_log, "refresh", lambda: None)
    monkeypatch.setattr(app_module, "load_settings", lambda: {})
    monkeypatch.setattr(
        app_module.session_activity, "launch_model_of", lambda session: None
    )
    monkeypatch.setattr(
        app_module.accounts,
        "definitions",
        lambda: [
            {"name": "main", "statusline_dir": None},
            {"name": "sub", "statusline_dir": str(statusline)},
        ],
    )
    monkeypatch.setattr(app_module, "account_brief", lambda a, s: {"name": a["name"]})
    paths = {SID: str(good), "other": str(tmp_path / "missing.jsonl")}
    monkeypatch.setattr(app_module, "transcript_path_for", lambda cwd, sid: paths[sid])

    payload = app_module.build_sessions_payload()
    by_pid = {s["pid"]: s for s in payload["sessions"]}
    first = by_pid[1]
    assert first["last_user_at"] == "2026-11-15T01:00:00Z"
    assert first["last_assistant_at"] == "2026-11-15T01:00:05Z"
    assert first["usage"]["context_window"] == 1_000_000
    assert first["usage"]["context_window_source"] == "statusline"
    assert first["usage"]["context_pct"] == 0.1
    assert first["usage"]["model"] == "claude-opus-5-5"
    # 会話記録の無い行も落とさず、None と既定の上限
    second = by_pid[2]
    assert second["last_user_at"] is None and second["last_assistant_at"] is None
    assert second["usage"]["context_window_source"] == "default"
    assert second["usage"]["context_pct"] is None

    # 上限の決め方で例外が出ても、その行は None で一覧は出る
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(app_module.session_activity, "resolve_context_window", boom)
    payload = app_module.build_sessions_payload()
    assert payload["error"] is None
    assert all(s["usage"]["context_window"] is None for s in payload["sessions"])
    assert all("last_user_at" in s for s in payload["sessions"])

    # 使用量の組み立てが落ちた行は usage を None のまま（前の表示に戻す）。時刻は付く
    monkeypatch.setattr(app_module.usage_tracker, "describe", lambda *a, **k: boom())
    payload = app_module.build_sessions_payload()
    assert all(s["usage"] is None for s in payload["sessions"])
    assert {s["pid"]: s for s in payload["sessions"]}[1]["last_user_at"]
