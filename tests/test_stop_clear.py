"""止める前の /clear（Chrome のタブグループを閉じさせる・README 5.32節）の試験。

本物の子・会話記録・設定には触らない（会話記録の場所と設定ファイルを一時フォルダへ差し替える）。
"""

import json

import pytest

import session_manager as sm

SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    """会話記録を一時フォルダに置き、_transcript_paths がそれを返すようにする。"""
    path = tmp_path / f"{SID}.jsonl"
    monkeypatch.setattr(
        sm, "_transcript_paths", lambda sid: [str(path)] if sid == SID else []
    )
    return path


@pytest.fixture
def settings(tmp_path, monkeypatch):
    """設定ファイルを一時フォルダへ差し替える（書く関数を返す）。"""
    path = tmp_path / "settings.json"
    monkeypatch.setattr(sm, "INBOX_SETTINGS_FILE", str(path))

    def write(data):
        path.write_text(json.dumps(data), encoding="utf-8")

    return write


def _tool_use(name):
    # 実物の会話記録と同じ詰めた書き方（`"type":"tool_use","id":"toolu_…","name":"…"`）
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "id": "toolu_01AbC", "name": name}]
            },
        },
        separators=(",", ":"),
    )


def test_used_chrome_finds_tool_use(transcript):
    transcript.write_text(
        _tool_use("Read") + "\n" + _tool_use("mcp__claude-in-chrome__navigate") + "\n",
        encoding="utf-8",
    )
    assert sm.used_chrome(SID) is True


def test_used_chrome_ignores_tool_list_in_text(transcript):
    # 道具の一覧（system-reminder・ToolSearch の結果）は文字列の中で逃がされている
    listing = json.dumps(
        {"name": "mcp__claude-in-chrome__navigate", "description": "x"}
    )
    line = json.dumps(
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": listing}]},
        }
    )
    transcript.write_text(
        line + "\nmcp__claude-in-chrome__tabs_context_mcp\n" + _tool_use("Bash") + "\n",
        encoding="utf-8",
    )
    assert sm.used_chrome(SID) is False


def test_used_chrome_ignores_unescaped_tool_lists(transcript):
    # 遅延の道具の記録・送った道具の定義は、名前が逃がされずに載る（tool_use ではない）
    lines = [
        {
            "type": "attachment",
            "attachment": {
                "type": "deferred_tools_record",
                "tools": [{"name": "mcp__claude-in-chrome__navigate"}],
            },
        },
        {
            "type": "api-request-shape",
            "tools": [{"name": "mcp__claude-in-chrome__computer", "input_schema": {}}],
        },
    ]
    transcript.write_text(
        "\n".join(json.dumps(x, separators=(",", ":")) for x in lines) + "\n",
        encoding="utf-8",
    )
    assert sm.used_chrome(SID) is False


def test_used_chrome_in_subagent(transcript):
    transcript.write_text(_tool_use("Agent") + "\n", encoding="utf-8")
    sub = transcript.parent / SID / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-1.jsonl").write_text(
        _tool_use("mcp__claude-in-chrome__navigate"), encoding="utf-8"
    )
    assert sm.used_chrome(SID) is True


def test_used_chrome_across_chunk_boundary(transcript, monkeypatch):
    # 読む塊の境目で名前が切れても見つける
    monkeypatch.setattr(sm, "_CHROME_SCAN_CHUNK", 16)
    transcript.write_text(
        "x" * 37 + _tool_use("mcp__claude-in-chrome__computer"), encoding="utf-8"
    )
    assert sm.used_chrome(SID) is True


def test_used_chrome_without_transcript():
    assert sm.used_chrome(None) is False
    assert sm.used_chrome("00000000-0000-0000-0000-000000000000") is False


class TestClearBeforeStop:
    @pytest.fixture(autouse=True)
    def no_wait(self, monkeypatch):
        monkeypatch.setattr(sm, "STOP_CLEAR_SETTLE_SEC", 0)
        # 既定は「子が答え終えた」。本物の状態ファイル・会話記録は読まない
        monkeypatch.setattr(sm, "_close_own_tabs", lambda pid: True)

    def session(self, name="trial", cwd="F:/x/trial"):
        return {"pid": 4242, "session_id": SID, "name": name, "cwd": cwd}

    def test_closes_tabs_then_clears(self, transcript, settings, monkeypatch):
        transcript.write_text(_tool_use("mcp__claude-in-chrome__navigate"))
        settings({})
        order = []
        monkeypatch.setattr(
            sm, "_close_own_tabs", lambda pid: order.append(("close", pid)) or True
        )
        monkeypatch.setattr(
            sm, "send_to_session", lambda pid, **kw: order.append((pid, kw))
        )
        assert sm._clear_before_stop(4242, self.session()) == "closed"
        # 閉じさせる → /clear の順
        assert order == [
            ("close", 4242),
            (4242, {"clear": True, "allow_unmanaged": True}),
        ]

    def test_no_clear_if_close_not_finished(self, transcript, settings, monkeypatch):
        # 子が時間内に答え終えない（作業中・許可待ち）ときは /clear を送らずに止める
        transcript.write_text(_tool_use("mcp__claude-in-chrome__navigate"))
        settings({})
        monkeypatch.setattr(sm, "_close_own_tabs", lambda pid: False)
        monkeypatch.setattr(
            sm, "send_to_session", lambda *a, **k: pytest.fail("送らない")
        )
        assert sm._clear_before_stop(4242, self.session()).startswith(
            "failed: タブを閉じる途中で止めた"
        )

    def test_no_clear_after_deadline(self, transcript, settings, monkeypatch):
        transcript.write_text(_tool_use("mcp__claude-in-chrome__navigate"))
        settings({})
        monkeypatch.setattr(sm, "STOP_PREPARE_DEADLINE_SEC", -1)
        monkeypatch.setattr(
            sm, "send_to_session", lambda *a, **k: pytest.fail("送らない")
        )
        assert "長引いた" in sm._clear_before_stop(4242, self.session())

    def test_close_text_is_sendable_and_automated(self):
        import self_clear

        # 1行の本文として送れる（コマンドと読まれない・長さの上限の内）
        assert (
            sm.normalize_send_text(sm.STOP_CLOSE_TABS_TEXT) == sm.STOP_CLOSE_TABS_TEXT
        )
        # 人の発言に数えない（自動の区切りの「人の発言から10分」を延ばさない）
        assert self_clear._is_automated(sm.STOP_CLOSE_TABS_TEXT)


class TestCloseOwnTabs:
    """子が答え終えたか: 送った位置より後ろの応答と、入力待ち。"""

    @pytest.fixture
    def child(self, transcript, monkeypatch):
        transcript.write_text("", encoding="utf-8")
        state = {"status": "busy", "sessionId": SID}
        monkeypatch.setattr(sm, "STATE_POLL_SEC", 0.01)

        def send(pid, **kw):
            # 送った文が会話記録に載った所で返る
            with open(transcript, "a", encoding="utf-8") as f:
                f.write('{"type":"user"}\n')
            return {"session_id_after": SID}

        monkeypatch.setattr(sm, "send_to_session", send)
        monkeypatch.setattr(sm, "_read_state", lambda pid: dict(state))
        monkeypatch.setattr(sm, "is_session_alive", lambda s: True)
        monkeypatch.setattr(sm, "is_input_ready", lambda s: s.get("status") == "idle")
        return transcript, state

    def test_answered(self, child, monkeypatch):
        path, state = child
        real_offsets = sm._transcript_sizes

        def offsets(sid):
            result = real_offsets(sid)
            # 速く答え終えた子（作業中を一度も見ないうちに入力待ちへ戻った）
            with open(path, "a", encoding="utf-8") as f:
                f.write('{"type":"assistant"}\n')
            state["status"] = "idle"
            return result

        monkeypatch.setattr(sm, "_transcript_sizes", offsets)
        assert sm._close_own_tabs(4242, timeout=1) is True

    def test_idle_without_answer_is_not_done(self, child):
        # 入力待ちでも、送った後ろに応答が無ければ答え終えていない
        _, state = child
        state["status"] = "idle"
        assert sm._close_own_tabs(4242, timeout=0.2) is False

    def test_still_working(self, child):
        path, _ = child
        with open(path, "a", encoding="utf-8") as f:
            f.write('{"type":"assistant"}\n')
        assert sm._close_own_tabs(4242, timeout=0.2) is False


class TestClearBeforeStopSettings:
    """送らない場合（Chrome を使っていない・設定で外す）と失敗の扱い。"""

    no_wait = TestClearBeforeStop.no_wait
    session = TestClearBeforeStop.session

    def test_no_clear_without_chrome(self, transcript, settings, monkeypatch):
        transcript.write_text(_tool_use("Bash"))
        settings({})
        monkeypatch.setattr(
            sm, "send_to_session", lambda *a, **k: pytest.fail("送らない")
        )
        assert sm._clear_before_stop(4242, self.session()) == "not_chrome"

    @pytest.mark.parametrize(
        "skip, name, cwd",
        [
            (
                ["Trial-B"],
                "other",
                "F:/x/trial-b",
            ),  # フォルダ名・大文字小文字は問わない
            (["trial-b"], "Trial-B", "F:/x/elsewhere"),  # 名前
            (["trial-b"], "", "F:/x/trial-b/"),  # 末尾の区切り
        ],
    )
    def test_skip_setting(self, transcript, settings, monkeypatch, skip, name, cwd):
        transcript.write_text(_tool_use("mcp__claude-in-chrome__navigate"))
        settings({"stop_clear_skip": skip})
        monkeypatch.setattr(
            sm, "send_to_session", lambda *a, **k: pytest.fail("送らない")
        )
        assert sm._clear_before_stop(4242, self.session(name, cwd)) == "skipped"

    def test_bad_skip_setting_is_ignored(self, transcript, settings, monkeypatch):
        transcript.write_text(_tool_use("mcp__claude-in-chrome__navigate"))
        settings({"stop_clear_skip": "trial"})
        monkeypatch.setattr(sm, "send_to_session", lambda *a, **k: None)
        assert sm._clear_before_stop(4242, self.session()) == "closed"

    def test_unexpected_error_is_returned_not_raised(
        self, transcript, settings, monkeypatch
    ):
        # 送り手の返事が壊れていた等の想定外の例外でも、止める処理へ進ませる
        transcript.write_text(_tool_use("mcp__claude-in-chrome__navigate"))
        settings({})

        def broken(*a, **k):
            raise ValueError("返事を読めない")

        monkeypatch.setattr(sm, "send_to_session", broken)
        assert (
            sm._clear_before_stop(4242, self.session())
            == "failed: ValueError: 返事を読めない"
        )

    def test_failure_is_returned_not_raised(self, transcript, settings, monkeypatch):
        transcript.write_text(_tool_use("mcp__claude-in-chrome__navigate"))
        settings({})

        def busy(*a, **k):
            raise sm.SessionBusyError("作業中")

        monkeypatch.setattr(sm, "send_to_session", busy)
        assert sm._clear_before_stop(4242, self.session()) == "failed: 作業中"


class TestStopSession:
    """stop_session は /clear の結果によらず止める。"""

    class FakeProc:
        def __init__(self, log):
            self.log = log

        def children(self, recursive=False):
            return []

        def terminate(self):
            self.log.append("terminate")

        def wait(self, timeout=None):
            self.log.append("wait")

    @pytest.fixture
    def stoppable(self, monkeypatch):
        log = []
        monkeypatch.setattr(
            sm,
            "find_session_by_pid",
            lambda pid: {"pid": pid, "session_id": SID, "name": "t", "cwd": "F:/x/t"},
        )
        monkeypatch.setattr(sm.psutil, "Process", lambda pid: self.FakeProc(log))
        return log

    def test_clears_then_stops(self, stoppable, monkeypatch):
        monkeypatch.setattr(
            sm,
            "_clear_before_stop",
            lambda pid, s: stoppable.append("clear") or "closed",
        )
        result = sm.stop_session(4242)
        assert stoppable == ["clear", "terminate", "wait"]
        assert result == {"pid": 4242, "forced": False, "clear": "closed"}

    def test_stops_even_if_clear_failed(self, stoppable, monkeypatch):
        monkeypatch.setattr(sm, "_clear_before_stop", lambda pid, s: "failed: x")
        assert sm.stop_session(4242)["clear"] == "failed: x"
        assert stoppable == ["terminate", "wait"]

    def test_clear_first_false(self, stoppable, monkeypatch):
        monkeypatch.setattr(
            sm, "_clear_before_stop", lambda *a: pytest.fail("送らない")
        )
        assert sm.stop_session(4242, clear_first=False)["clear"] is None
