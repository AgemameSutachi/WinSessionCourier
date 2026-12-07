# -*- coding: utf-8 -*-
"""会話の画面（/chat/<pid>）の試験: 1行の正規化・頁読み・差分読み（持ち越し）・未解決の道具・
購読（ChatHub と Socket.IO）・許可への答えの確かめと 409・改行を保つ送信。

本物の子には送らない・打鍵しない（打鍵の送り手は差し替える）。会話記録は tmp_path に作る。
"""

import importlib.util
import json
import os

import pytest

import chat_feed
import session_input_sender as sender
import session_manager as sm
import transcript_tail

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 本番は Windows。C:\W と c:/w を同じ作業フォルダと見る、など Windows のパスの意味だけを試すもの
WINDOWS_PATHS = pytest.mark.skipif(os.name != "nt", reason="Windows のパスの意味を試す")


def user(text, ts="2027-01-15T01:00:00Z", **extra):
    return {
        "type": "user",
        "uuid": extra.pop("uuid", None),
        "timestamp": ts,
        "message": {"role": "user", "content": text},
        **extra,
    }


def assistant(parts, msg_id="msg_1", ts="2027-01-15T01:00:05Z", **extra):
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {"id": msg_id, "role": "assistant", "content": parts},
        **extra,
    }


def tool_use(tool_id, name="Bash", **inp):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": inp}


def tool_result(tool_id, content="ok", is_error=False):
    return {
        "type": "user",
        "timestamp": "2027-01-15T01:00:06Z",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": content,
                    "is_error": is_error,
                }
            ],
        },
    }


def write_rows(path, rows, tail=b""):
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    with open(path, "wb") as f:
        f.write(data.encode("utf-8") + tail)


def append_rows(path, rows):
    with open(path, "ab") as f:
        for r in rows:
            f.write((json.dumps(r, ensure_ascii=False) + "\n").encode("utf-8"))


# --- 正規化（transcript_tail.record_items） ---------------------------------


def test_record_items_kinds_and_masking():
    items = transcript_tail.record_items(user("README を読んで token=abcd1234efgh"))
    assert items[0]["kind"] == "user" and "abcd1234" not in items[0]["text"]

    items = transcript_tail.record_items(
        assistant(
            [
                {"type": "thinking", "thinking": "秘めた考え"},
                {"type": "text", "text": "読みます"},
                tool_use("tu1", "Bash", command="ls -la", description="一覧"),
            ]
        )
    )
    assert [i["kind"] for i in items] == ["assistant", "tool_use"]
    assert items[1]["summary"].startswith("ls -la") and items[1]["msg_id"] == "msg_1"
    assert "秘めた考え" not in json.dumps(items, ensure_ascii=False)

    long = "x" * 5000 + " password=hunter2secret"
    items = transcript_tail.record_items(tool_result("tu1", long, is_error=True))
    assert items[0]["kind"] == "tool_result" and items[0]["tool_use_id"] == "tu1"
    assert (
        items[0]["is_error"]
        and len(items[0]["text"]) <= transcript_tail.TOOL_RESULT_MAX + 10
    )
    # 塊の並びの結果（文と画像）も文にする
    items = transcript_tail.record_items(
        tool_result("tu2", [{"type": "text", "text": "中身"}, {"type": "image"}])
    )
    assert "中身" in items[0]["text"] and "（画像）" in items[0]["text"]


def test_record_items_notices_and_skips():
    note = user(
        "<task-notification><summary>調べ物が終わった</summary></task-notification>",
        origin={"kind": "task-notification"},
    )
    items = transcript_tail.record_items(note)
    assert items[0]["kind"] == "notice" and "調べ物が終わった" in items[0]["text"]
    items = transcript_tail.record_items(
        user("<command-name>/compact</command-name><command-args>短く</command-args>")
    )
    assert items == [dict(items[0], kind="notice", text="コマンド: /compact 短く")]
    assert transcript_tail.record_items(user("要約", isCompactSummary=True))[0][
        "text"
    ] == (transcript_tail.COMPACT_TEXT)
    rate = assistant(
        [{"type": "text", "text": "You've hit your limit"}], error="rate_limit"
    )
    assert (
        transcript_tail.record_items(rate)[0]["text"] == transcript_tail.RATE_LIMIT_TEXT
    )
    assert transcript_tail.record_items(user("子の話", isSidechain=True)) == []
    assert transcript_tail.record_items(user("スキル", isMeta=True)) == []
    assert transcript_tail.record_items({"type": "system", "subtype": "x"}) == []


# --- 頁読み・差分読み ---------------------------------------------------------


def test_read_page_limit_before_and_partial_line(tmp_path):
    path = tmp_path / "t.jsonl"
    rows = [user(f"発言 {i}") for i in range(50)]
    write_rows(
        path, rows, tail=b'{"type":"user","message":{"content":"\xe6\x9b\xb8\xe3'
    )
    page = chat_feed.read_page(str(path), limit=10)
    assert [i["text"] for i in page["items"]] == [f"発言 {i}" for i in range(40, 50)]
    assert (
        page["has_more"] and page["end"] < page["size"]
    )  # 書きかけの最後の行は読まない
    older = chat_feed.read_page(str(path), before=page["start"], limit=10)
    assert [i["text"] for i in older["items"]] == [f"発言 {i}" for i in range(30, 40)]
    assert older["end"] == page["start"]
    first = chat_feed.read_page(str(path), before=older["start"], limit=1000)
    assert first["items"][0]["text"] == "発言 0" and not first["has_more"]
    # 位置は行の始まり（offset）で、重ならない
    offsets = [i["offset"] for i in first["items"] + older["items"] + page["items"]]
    assert offsets == sorted(set(offsets))


def test_read_page_small_chunks(tmp_path, monkeypatch):
    # 塊の境目で行が切れても、行を取りこぼさない
    monkeypatch.setattr(chat_feed, "CHUNK_BYTES", 37)
    path = tmp_path / "t.jsonl"
    write_rows(path, [user(f"とても長い発言の本文 {i} " * 3) for i in range(20)])
    page = chat_feed.read_page(str(path), limit=1000)
    assert len(page["items"]) == 20 and page["start"] == 0
    assert page["items"][7]["text"].startswith("とても長い発言の本文 7")


def test_read_range_carries_partial_line(tmp_path):
    path = tmp_path / "t.jsonl"
    write_rows(path, [user("一つ目")])
    got = chat_feed.read_range(str(path), 0)
    assert [i["text"] for i in got["items"]] == ["一つ目"]
    end = got["end"]
    line = json.dumps(user("二つ目"), ensure_ascii=False).encode("utf-8")
    with open(path, "ab") as f:
        f.write(line[:15])
    got = chat_feed.read_range(str(path), end)
    assert got["items"] == [] and got["end"] == end  # 書きかけは次回へ持ち越す
    with open(path, "ab") as f:
        f.write(line[15:] + b"\n")
    got = chat_feed.read_range(str(path), end)
    assert [i["text"] for i in got["items"]] == ["二つ目"] and got["items"][0][
        "offset"
    ] == end
    # 縮んだ（書き直された）
    write_rows(path, [])
    assert chat_feed.read_range(str(path), end)["reset"] is True


def test_pending_tool_uses(tmp_path):
    path = tmp_path / "t.jsonl"
    write_rows(
        path,
        [
            assistant([tool_use("a1", "Read", file_path="C:/x.txt")], msg_id="m1"),
            tool_result("a1"),
            assistant([tool_use("a2", "Bash", command="rm -rf build")], msg_id="m2"),
            assistant([tool_use("s1", "Bash", command="child")], isSidechain=True),
        ],
    )
    pending = chat_feed.pending_tool_uses(str(path))
    assert [p["tool_use_id"] for p in pending] == ["a2"]
    assert pending[0]["input"]["command"] == "rm -rf build"
    view = chat_feed.permission_view(
        {"status": "waiting", "waitingFor": "permission prompt"}, str(path)
    )
    assert view["permission"] and view["target"]["tool_use_id"] == "a2"
    assert chat_feed.permission_view({"status": "idle"}, str(path)) is None
    assert chat_feed.pending_tool_uses(str(tmp_path / "none.jsonl")) == []


def test_background_labels(tmp_path):
    path = tmp_path / "t.jsonl"
    use = assistant([tool_use("t1", "Agent", description="下調べ")])
    result = tool_result("t1", "launched")
    result["toolUseResult"] = {"status": "async_launched", "agentId": "ag1"}
    write_rows(path, [use, result])
    got = chat_feed.background_labels(str(path), ["ag1", "zz"])
    assert got[0] == {"id": "ag1", "name": "Agent", "label": "下調べ"}
    assert got[1] == {"id": "zz", "name": None, "label": None}


# --- 購読（ChatHub） ----------------------------------------------------------


def make_hub(tmp_path):
    paths = {"s1": str(tmp_path / "s1.jsonl"), "s2": str(tmp_path / "s2.jsonl")}
    return chat_feed.ChatHub(lambda cwd, sid: paths.get(sid)), paths


def test_hub_subscribe_tick_reset_gone(tmp_path):
    hub, paths = make_hub(tmp_path)
    write_rows(paths["s1"], [user("前の発言")])
    state = {"sessionId": "s1", "cwd": "C:/w", "status": "idle"}
    page = chat_feed.read_page(paths["s1"])
    events = hub.subscribe("sidA", 10, "s1", page["end"], state)
    assert [e for e, _ in events] == ["chat_status"]
    assert hub.pids() == [10]
    # 増えた分だけを送る（同じ状態なら状態は送らない）
    assert hub.tick(10, state) == []
    append_rows(paths["s1"], [user("新しい発言")])
    events = hub.tick(10, state)
    assert [e for e, _ in events] == ["chat_items"]
    assert [i["text"] for i in events[0][1]["items"]] == ["新しい発言"]
    assert hub.tick(10, state) == []
    # 状態の変わり目
    events = hub.tick(10, dict(state, status="busy"))
    assert [e for e, _ in events] == ["chat_status"] and events[0][1][
        "status"
    ] == "busy"
    # /clear で会話が変わった
    write_rows(paths["s2"], [user("新しい会話")])
    events = hub.tick(10, dict(state, sessionId="s2"))
    assert events == [("chat_reset", {"pid": 10, "session_id": "s2"})]
    # プロセスが居なくなった（1回だけ知らせる）
    assert [e for e, _ in hub.tick(10, None)] == ["chat_gone"]
    assert hub.tick(10, None) == []
    # 購読が0の pid は読まない
    assert hub.unsubscribe("sidA") == 10 and hub.pids() == []
    assert hub.tick(10, state) == []


def test_hub_catch_up_and_old_session(tmp_path):
    hub, paths = make_hub(tmp_path)
    write_rows(paths["s1"], [user("一")])
    state = {"sessionId": "s1", "cwd": "C:/w", "status": "idle"}
    first_end = chat_feed.read_page(paths["s1"])["end"]
    hub.subscribe("A", 10, "s1", first_end, state)
    append_rows(paths["s1"], [user("二")])
    hub.tick(10, state)
    # 遅れて開いた画面（前の位置で購読）には、その間の分をその画面だけへ送る
    events = hub.subscribe("B", 10, "s1", first_end, state)
    assert events[0][0] == "chat_items" and events[0][1]["items"][0]["text"] == "二"
    # 前の会話を読んでいた画面は読み直す
    events = hub.subscribe("C", 10, "old", 0, state)
    assert events == [("chat_reset", {"pid": 10, "session_id": "s1"})]
    assert hub.subscribe("D", 11, None, None, None) == [("chat_gone", {"pid": 11})]
    hub.unsubscribe("A")
    assert hub.pids() == [10]  # B・C がまだ購読している


def test_hub_shrink_overflow_and_cwd_change(tmp_path, monkeypatch):
    hub, paths = make_hub(tmp_path)
    write_rows(paths["s1"], [user("一"), user("二"), user("三")])
    state = {"sessionId": "s1", "cwd": "C:/w", "status": "idle"}
    hub.subscribe("A", 10, "s1", chat_feed.read_page(paths["s1"])["end"], state)
    # 縮んだ → 今の大きさから読み直す（0 から送り直さない）
    write_rows(paths["s1"], [user("新")])
    events = hub.tick(10, state)
    assert [e for e, _ in events] == ["chat_reset"]
    assert hub._feeds[10]["offset"] == os.path.getsize(paths["s1"])
    assert hub.tick(10, state) == []
    # 1回で読み切れないほど増えた → 最後の頁から読み直させる
    monkeypatch.setattr(chat_feed, "MAX_RANGE_BYTES", 50)
    append_rows(paths["s1"], [user("とても長い発言" * 10)])
    events = hub.tick(10, state)
    assert [e for e, _ in events] == ["chat_reset"]
    assert hub._feeds[10]["offset"] == os.path.getsize(paths["s1"])
    # 作業フォルダが変わった（pid が別のセッションに使われた）→ 終わった扱い（1回だけ）
    other = dict(state, cwd="C:/other")
    assert [e for e, _ in hub.tick(10, other)] == ["chat_gone"]
    assert hub.tick(10, other) == []


@WINDOWS_PATHS
def test_hub_cwd_case_and_separator_are_same(tmp_path):
    """大小・区切りの違いは同じ作業フォルダ（終わった扱いにしない）。"""
    hub2, paths = make_hub(tmp_path)
    write_rows(paths["s1"], [user("一")])
    state = {"sessionId": "s1", "cwd": "C:/w", "status": "idle"}
    hub2.subscribe("B", 12, "s1", None, dict(state, cwd="C:\\W"))
    assert [e for e, _ in hub2.tick(12, dict(state, cwd="c:/w"))] != ["chat_gone"]


# --- 打鍵の送り手の答え（画面の判定だけ。本物のコンソールには繋がない） ---------


def test_dialog_visible():
    dialog = [
        "Bash command",
        "  rm -rf build",
        "Do you want to proceed?",
        "❯ 1. Yes",
        "  2. Yes, and don't ask again",
        "  3. No",
    ]
    assert sender.dialog_visible(dialog, "missing")
    assert not sender.dialog_visible(dialog, "empty")  # 入力欄が見えている
    assert not sender.dialog_visible(["Select model", "  Haiku", "  Opus"], "missing")
    assert sender.dialog_visible(["│ > 1. Yes │"], "missing")


def test_answer_prompt_rejects_bad_answer():
    with pytest.raises(sender.SendError) as e:
        sender.answer_prompt(1, "maybe")
    assert e.value.code == "invalid_answer"


RULE = "─" * 40


def test_plain_yes_and_expect():
    # 許す側の一覧: "Yes"・"Yes."・"Yes!" だけ（評価2周目 M-b）
    for ok in ("Yes", "yes.", "Yes!", " Yes "):
        assert sender.is_plain_yes(ok)
    for ng in (
        "Yes, and don't ask again for this command",
        "Yes, and auto-accept edits",
        "Yes, always allow",
        "Yes, allow reading during this session",
        "Yes please",
        "No",
        None,
    ):
        assert not sender.is_plain_yes(ng)
    assert sender.option_one_text(["x", "❯ 1. Yes", "  2. No"]) == "Yes"
    # 折り返し: 次の行が「2.」でも枠でもない字下げの行
    assert sender.option_one_wrapped(["❯ 1. Yes", "     for this session", "  2. No"])
    assert not sender.option_one_wrapped(["❯ 1. Yes", "  2. No"])
    assert not sender.option_one_wrapped(["│ ❯ 1. Yes │", "│ │", RULE])
    lines = [
        RULE,
        " Bash command",
        "  rm -rf",
        "  build",
        " Do you want to proceed?",
        "❯ 1. Yes",
    ]
    # 折り返し・字下げの違いは無視して照らす
    assert sender.matches_expect(lines, {"name": "Bash", "needle": "rm -rf build"})
    assert not sender.matches_expect(lines, {"name": "Bash", "needle": "git push"})
    # 目印が空なら道具名では照らさず断る（評価2周目 M-a）
    assert not sender.matches_expect(lines, {"name": "Bash", "needle": ""})
    assert not sender.matches_expect(lines, None)
    # 箱の上の枠が無ければ断る
    assert not sender.matches_expect(lines[1:], {"needle": "rm -rf build"})
    # 枠の縦線は照らしの邪魔にならない
    boxed = ["╭" + RULE + "╮", "│ Bash command │", "│   rm -rf build │", "│ ❯ 1. Yes │"]
    assert sender.matches_expect(boxed, {"needle": "rm -rf build"})


def test_expect_only_inside_box():
    # 確認の上に残る会話の行（裏の仕事の Running…）には当てない（評価2周目 H-a）
    lines = [
        "● Bash(npm test) Running…",
        RULE,
        " Bash command",
        "   rm -rf /tmp/x",
        " Do you want to proceed?",
        "❯ 1. Yes",
        "  2. No",
    ]
    assert not sender.matches_expect(lines, {"needle": "npm test"})
    assert sender.matches_expect(lines, {"needle": "rm -rf /tmp/x"})
    # 入れ子の箱（差分）があっても、その上の本当の枠まで遡る
    nested = [
        "● old line with target.py",
        RULE,
        " Edit file",
        " src/target.py",
        " ╭──────────╮",
        " │ - a      │",
        " ╰──────────╯",
        " Do you want to make this edit to target.py?",
        "❯ 1. Yes",
    ]
    assert sender.matches_expect(nested, {"needle": "src/target.py"})
    assert not sender.matches_expect(
        nested[:1] + nested[2:], {"needle": "src/target.py"}
    )
    # 短い目印（8字未満）は箱の中のある行の全体と一致すること
    short = [RULE, " Bash command", "   ls", "   lsof -i", "❯ 1. Yes"]
    assert sender.matches_expect(short, {"needle": "ls"})
    assert not sender.matches_expect(short[:2] + short[3:], {"needle": "ls"})


class FakeConsole:
    """画面の行だけを返し、打ったキーを覚える代役（本物のコンソールには繋がない）。"""

    screen = []
    written = []

    def __init__(self, pid):
        pass

    def read_lines(self):
        return list(FakeConsole.screen)

    def write(self, records):
        FakeConsole.written.append(records[0].Event.KeyEvent.uChar)

    def close(self):
        pass


@pytest.fixture
def fake_console(monkeypatch):
    monkeypatch.setattr(sender, "Console", FakeConsole)
    FakeConsole.written = []
    return FakeConsole


def test_sender_answer_checks_screen(fake_console):
    fake_console.screen = [
        RULE,
        "Bash command",
        "  rm -rf build",
        "Do you want to proceed?",
        "❯ 1. Yes",
        "  2. Yes, and don't ask again",
        "  3. No",
    ]
    expect = {"name": "Bash", "needle": "rm -rf build"}
    sender.answer_prompt(1, "yes", expect, settle_sec=0)
    assert fake_console.written == ["1"]
    # 画面の確認が別の道具 → 打たない
    with pytest.raises(sender.SendError) as e:
        sender.answer_prompt(1, "yes", {"name": "Bash", "needle": "git push"}, 0)
    assert e.value.code == "mismatch" and fake_console.written == ["1"]
    # 「1.」が素の Yes でない → はいは打たない・いいえ（Esc）は打つ
    fake_console.screen = fake_console.screen[:4] + ["❯ 1. Yes, and auto-accept edits"]
    with pytest.raises(sender.SendError) as e:
        sender.answer_prompt(1, "yes", expect, settle_sec=0)
    assert e.value.code == "not_plain_yes" and "auto-accept" in str(e.value)
    sender.answer_prompt(1, "no", expect, settle_sec=0)
    assert fake_console.written == ["1", "\x1b"]
    # 「1. Yes」が次の行へ折り返している → はいは打たない
    fake_console.screen = fake_console.screen[:4] + [
        "❯ 1. Yes",
        "     during this session",
        "  2. No",
    ]
    with pytest.raises(sender.SendError) as e:
        sender.answer_prompt(1, "yes", expect, settle_sec=0)
    assert e.value.code == "not_plain_yes" and fake_console.written == ["1", "\x1b"]
    # 入力欄が見えている（確認が閉じた）
    fake_console.screen = ["─" * 20, "❯ ", "─" * 20]
    with pytest.raises(sender.SendError) as e:
        sender.answer_prompt(1, "no", expect, settle_sec=0)
    assert e.value.code == "no_dialog"


def test_answer_block_and_expect(tmp_path):
    one = [{"name": "Bash", "tool_use_id": "a", "input": {"command": "ls\nmore"}}]
    assert chat_feed.answer_block(one) is None
    # 並べて呼んだ道具（2つ以上）は断らない＝送り手が箱に当たる1つを選ぶ（評価3周目 M2）。多すぎれば断る
    assert chat_feed.answer_block(one + one) is None
    assert "多すぎ" in chat_feed.answer_block(one * (chat_feed.MAX_CANDIDATES + 1))
    assert chat_feed.answer_block([])
    for name in ("Agent", "Task", "ExitPlanMode", "AskUserQuestion"):
        assert chat_feed.answer_block([dict(one[0], name=name)])
        # 並びの中に1つでもあれば答えない
        assert chat_feed.answer_block(one + [dict(one[0], name=name)])
    got = chat_feed.expect_of(one[0])
    assert (
        got["needle"] == "ls" and got["needles"] == ["ls"] and got["tool_use_id"] == "a"
    )
    # 作業フォルダの下のファイルは cwd からの相対パスも目印にする（確認の題の下にはそれが出る）
    inside = chat_feed._expect_from("Edit", {"file_path": "C:\\w\\src\\app.py"}, "C:/w")
    assert inside["needles"] == ["src/app.py"] and inside["basename"] == "app.py"
    root = chat_feed._expect_from("Edit", {"file_path": "C:\\w\\app.py"}, "C:\\w")
    assert root["needles"] == ["app.py", "w/app.py"]
    # file_path は末尾2段（親フォルダ/名前）
    edit = {"name": "Edit", "input": {"file_path": "C:\\a\\b.py"}}
    assert chat_feed.expect_of(edit)["needle"] == "a/b.py"
    # 空の command でも落ちない（評価2周目 L-c）・目印は空＝送り手が断る
    blank = {"name": "Bash", "input": {"command": "  \n "}}
    assert chat_feed.expect_of(blank)["needle"] == ""
    # 裏で走っている仕事があれば答えない（評価2周目 H-a）
    assert "裏で走っている" in chat_feed.answer_block(one, background=2)
    # Edit・Write の中身は先頭の数行（帯に出す）
    path = tmp_path / "t.jsonl"
    body = "\n".join(f"行{i}" for i in range(20))
    write_rows(
        path,
        [assistant([tool_use("e1", "Write", file_path="C:/x.py", content=body)])],
    )
    got = chat_feed.pending_tool_uses(str(path))[0]["input"]["content"]
    assert got.startswith("行0\n") and got.endswith("…") and "行10" not in got
    view = chat_feed.permission_view(
        {"status": "waiting", "waitingFor": "permission prompt"}, str(path)
    )
    assert view["answerable"] and view["blocked"] is None
    append_rows(path, [assistant([tool_use("e2", "Agent", description="d")])])
    view = chat_feed.permission_view(
        {"status": "waiting", "waitingFor": "permission prompt"}, str(path)
    )
    assert not view["answerable"] and view["blocked"]


def test_expect_uses_unmasked_value_and_stays_private(tmp_path):
    # 目印は伏せる前の値から作る（伏せた値では画面と一致しない）。画面に出す pending には載せない（評価2周目 L-b）
    path = tmp_path / "t.jsonl"
    write_rows(
        path,
        [
            assistant(
                [tool_use("p1", "Bash", command="curl -u admin:s3cretpass http://x")]
            )
        ],
    )
    shown = chat_feed.pending_tool_uses(str(path))[0]
    assert "expect" not in shown and "s3cretpass" not in json.dumps(shown)
    private = chat_feed.pending_tool_uses(str(path), with_expect=True)[0]
    assert "s3cretpass" in chat_feed.expect_of(private)["needle"]
    view = chat_feed.permission_view(
        {"status": "waiting", "waitingFor": "permission prompt"}, str(path), 1
    )
    assert not view["answerable"] and "裏で走っている" in view["blocked"]
    assert "expect" not in json.dumps(view)


def test_hub_subscribe_offset_beyond_file_resets(tmp_path):
    hub, paths = make_hub(tmp_path)
    write_rows(paths["s1"], [user("一")])
    state = {"sessionId": "s1", "cwd": "C:/w", "status": "idle"}
    end = chat_feed.read_page(paths["s1"])["end"]
    # 今の大きさより先の位置（縮んだ記録を前に読んだ）→ 読み直させる（評価2周目 L-e）
    events = hub.subscribe("A", 10, "s1", end + 500, state)
    assert events == [("chat_reset", {"pid": 10, "session_id": "s1"})]
    # 共有の位置より先なだけ（REST の頁の直後）は reset しない
    hub2, _ = make_hub(tmp_path)
    hub2.subscribe("B", 10, "s1", 0, state)
    events = hub2.subscribe("C", 10, "s1", end, state)
    assert [e for e, _ in events] == ["chat_status"]


def test_hub_status_counts_background(tmp_path):
    paths = {"s1": str(tmp_path / "s1.jsonl")}
    write_rows(
        paths["s1"], [assistant([tool_use("b1", "Bash", command="rm -rf build")])]
    )
    hub = chat_feed.ChatHub(lambda cwd, sid: paths.get(sid), background_for=lambda s: 1)
    state = {
        "sessionId": "s1",
        "cwd": "C:/w",
        "status": "waiting",
        "waitingFor": "permission prompt",
    }
    events = hub.subscribe("A", 10, "s1", None, state)
    permission = events[-1][1]["permission"]
    assert (
        permission["answerable"] is False and "裏で走っている" in permission["blocked"]
    )


def test_mask_pem_block():
    import send_history

    text = "前\n-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\nxyz\n-----END RSA PRIVATE KEY-----\n後"
    masked = send_history.mask_secrets(text)
    assert (
        "MIIEabc" not in masked and "BEGIN RSA PRIVATE KEY" in masked and "後" in masked
    )
    cut = send_history.mask_secrets("-----BEGIN PRIVATE KEY-----\nMIIEabc")
    assert "MIIEabc" not in cut


# --- session_manager.answer_prompt ------------------------------------------


@pytest.fixture
def fake_child(monkeypatch):
    states = [
        {
            "pid": 77,
            "sessionId": "s1",
            "status": "waiting",
            "waitingFor": "permission prompt",
            "cwd": "C:/w",
        }
    ]
    sent = []
    monkeypatch.setattr(sm, "_read_state", lambda pid: dict(states[-1]))
    monkeypatch.setattr(sm, "is_session_alive", lambda s: True)
    monkeypatch.setattr(sm, "is_launched_by_app", lambda pid: True)

    def run(
        pid,
        text,
        prefix=None,
        keep_draft=False,
        check_only=False,
        answer=None,
        expect=None,
    ):
        sent.append((pid, text, answer))
        states.append(dict(states[-1], status="busy"))

    monkeypatch.setattr(sm, "_run_input_sender", run)
    monkeypatch.setattr(sm, "STATE_POLL_SEC", 0.01)
    monkeypatch.setattr(sm, "ANSWER_CONFIRM_TIMEOUT_SEC", 0.2)
    return states, sent


def test_answer_prompt_maps_sender_refusal(fake_child, monkeypatch):
    def run(pid, text, answer=None, expect=None, **kw):
        error = sm.SessionError("送信できませんでした（mismatch）: 違う")
        error.code = "mismatch"
        raise error

    monkeypatch.setattr(sm, "_run_input_sender", run)
    with pytest.raises(sm.SessionAnswerMismatch) as e:
        sm.answer_prompt(77, "yes", lambda s: {"name": "Bash", "needle": "x"})
    assert e.value.reason == "mismatch"


def test_answer_prompt_verifies_then_types(fake_child):
    states, sent = fake_child
    result = sm.answer_prompt(77, "yes", lambda s: None)
    assert (
        sent == [(77, "", "yes")]
        and result["confirmed"]
        and result["status_after"] == "busy"
    )


def test_answer_prompt_mismatch_types_nothing(fake_child):
    states, sent = fake_child

    def verify(state):
        raise sm.SessionAnswerMismatch("違う", "other_tool")

    with pytest.raises(sm.SessionAnswerMismatch):
        sm.answer_prompt(77, "no", verify)
    assert sent == []
    with pytest.raises(sm.SessionError):
        sm.answer_prompt(77, "maybe", lambda s: None)


def test_answer_prompt_refuses_unmanaged_and_locked(fake_child, monkeypatch):
    states, sent = fake_child
    monkeypatch.setattr(sm, "is_launched_by_app", lambda pid: False)
    with pytest.raises(sm.SessionNotManagedError):
        sm.answer_prompt(77, "yes", lambda s: None)
    monkeypatch.setattr(sm, "is_launched_by_app", lambda pid: True)
    lock = sm._acquire_send_lock(77)
    try:
        with pytest.raises(sm.SessionBusyError):
            sm.answer_prompt(77, "yes", lambda s: None)
    finally:
        lock.release()
    assert sent == []


# --- 改行を保つ送信（session_manager.send_to_session の keep_newlines） --------


def test_multiline_send_text():
    assert sm.multiline_send_text("\n  一行目  \n\n二行目\n\n") == "  一行目\n\n二行目"


def test_send_keep_newlines_inbox_and_console(monkeypatch):
    state = {"pid": 5, "sessionId": "s1", "status": "idle", "cwd": "C:/w"}
    monkeypatch.setattr(sm, "_read_state", lambda pid: dict(state))
    monkeypatch.setattr(sm, "is_session_alive", lambda s: True)
    monkeypatch.setattr(sm, "is_relogin_session", lambda s: False)
    monkeypatch.setattr(sm, "is_launched_by_app", lambda pid: True)
    monkeypatch.setattr(sm, "inbox_enabled", lambda: True)
    got = {}

    def via_inbox(pid, sid, clear, body, draft, directory=None):
        got["inbox"] = body
        return sid, None

    monkeypatch.setattr(sm, "_send_via_inbox", via_inbox)
    monkeypatch.setattr(sm, "_inbox_alive_at", lambda sid: ({}, "D"))
    result = sm.send_to_session(5, text="一行目\n二行目", keep_newlines=True)
    assert got["inbox"] == "一行目\n二行目" and result["via"] == "inbox"
    assert result["newlines_collapsed"] is False
    # 指定が無ければ今までどおり1行
    sm.send_to_session(5, text="一行目\n二行目")
    assert got["inbox"] == "一行目 二行目"
    # 受け箱が無い相手には1行で打ち、知らせる
    monkeypatch.setattr(sm, "_inbox_alive_at", lambda sid: None)
    typed = []
    monkeypatch.setattr(
        sm,
        "_run_input_sender",
        lambda pid, text, prefix=None, keep_draft=False: typed.append(text),
    )
    monkeypatch.setattr(sm, "_transcript_sizes", lambda sid: {})
    monkeypatch.setattr(sm, "_transcript_has_prompt", lambda sid, body, offsets: True)
    result = sm.send_to_session(5, text="一行目\n二行目", keep_newlines=True)
    assert typed == ["一行目 二行目"] and result["newlines_collapsed"] is True


def test_transcript_match_uses_first_line(tmp_path, monkeypatch):
    path = tmp_path / "s1.jsonl"
    write_rows(path, [user("一行目の文\n二行目")])
    monkeypatch.setattr(sm, "_transcript_paths", lambda sid: [str(path)])
    assert sm._transcript_has_prompt("s1", "一行目の文\n二行目", {})


# --- 画面と REST・Socket.IO -----------------------------------------------


@pytest.fixture(scope="module")
def app_module():
    spec = importlib.util.spec_from_file_location(
        "claude_web_app_chat", os.path.join(PROJECT_ROOT, "claude-web-app.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def chat_app(app_module, tmp_path, monkeypatch):
    import access_guard

    path = tmp_path / "s1.jsonl"
    write_rows(
        path,
        [user("こんにちは"), assistant([tool_use("tu9", "Bash", command="dir")])],
    )
    session = {
        "pid": 201,
        "session_id": "s1",
        "cwd": "C:/w",
        "name": "試し",
        "status": "waiting",
        "waiting_for": "permission prompt",
        "launched_by_app": True,
        "account": "main",
    }
    state = {
        "pid": 201,
        "sessionId": "s1",
        "cwd": "C:/w",
        "status": "waiting",
        "waitingFor": "permission prompt",
    }
    monkeypatch.setattr(app_module, "guard", access_guard.AccessGuard())
    monkeypatch.setattr(
        sm,
        "find_session_by_pid",
        lambda pid: dict(session) if int(pid) == 201 else None,
    )
    monkeypatch.setattr(
        sm, "_read_state", lambda pid: dict(state) if int(pid) == 201 else None
    )
    monkeypatch.setattr(sm, "is_session_alive", lambda s: True)
    monkeypatch.setattr(sm, "is_launched_by_app", lambda pid: True)
    monkeypatch.setattr(app_module, "transcript_path_for", lambda cwd, sid: str(path))
    monkeypatch.setattr(sm, "_inbox_alive_at", lambda sid: None)
    typed = []

    def run(
        pid,
        text,
        prefix=None,
        keep_draft=False,
        check_only=False,
        answer=None,
        expect=None,
    ):
        typed.append(answer)
        state["last_expect"] = expect
        state["status"] = "busy"

    monkeypatch.setattr(sm, "_run_input_sender", run)
    monkeypatch.setattr(sm, "STATE_POLL_SEC", 0.01)
    monkeypatch.setattr(sm, "ANSWER_CONFIRM_TIMEOUT_SEC", 0.2)
    return app_module, path, state, typed


def test_chat_page_and_api(chat_app):
    app_module, path, state, typed = chat_app
    client = app_module.app.test_client()
    assert client.get("/chat/201").status_code == 200
    body = client.get("/api/sessions/201/chat?limit=5").get_json()
    assert body["ok"] and [i["kind"] for i in body["items"]] == ["user", "tool_use"]
    assert (
        body["permission"]["target"]["tool_use_id"] == "tu9" and body["inbox"] is False
    )
    older = client.get(
        f"/api/sessions/201/chat?before={body['items'][1]['offset']}"
    ).get_json()
    assert [i["kind"] for i in older["items"]] == ["user"] and older[
        "permission"
    ] is None
    assert client.get("/api/sessions/999/chat").status_code == 404
    assert client.get("/api/sessions/201/chat?before=x").status_code == 400


def test_answer_endpoint(chat_app):
    app_module, path, state, typed = chat_app
    client = app_module.app.test_client()
    post = lambda body: client.post("/api/sessions/201/answer", json=body)
    assert post({"answer": "ok", "tool_use_id": "tu9"}).status_code == 400
    assert post({"answer": "yes"}).status_code == 400
    assert (
        client.post(
            "/api/sessions/999/answer", json={"answer": "yes", "tool_use_id": "tu9"}
        ).status_code
        == 404
    )
    # 画面で見たものと別の道具 → 409・打たない
    res = post({"answer": "yes", "tool_use_id": "other"})
    assert (
        res.status_code == 409
        and res.get_json()["reason"] == "other_tool"
        and typed == []
    )
    # 許可待ちでない → 409・打たない
    state["status"] = "idle"
    res = post({"answer": "yes", "tool_use_id": "tu9"})
    assert (
        res.status_code == 409
        and res.get_json()["reason"] == "not_waiting"
        and typed == []
    )
    state["status"] = "waiting"
    res = post({"answer": "no", "tool_use_id": "tu9"})
    assert (
        res.status_code == 200
        and typed == ["no"]
        and res.get_json()["result"]["confirmed"]
    )
    # 送り手へは画面の確認と照らす目印を渡す
    # 送り手へは候補すべての目印を tool_use_id つきで渡す
    assert [(e["tool_use_id"], e["needles"]) for e in state["last_expect"]] == [
        ("tu9", ["dir"])
    ]


def test_answer_endpoint_not_answerable(chat_app):
    app_module, path, state, typed = chat_app
    client = app_module.app.test_client()
    # 結果の来ていない道具が2つ: 画面が見ていた並びと違えば（最後の1つだけ）答えない
    append_rows(
        path, [assistant([tool_use("tu10", "Bash", command="ls")], msg_id="m9")]
    )
    res = client.post(
        "/api/sessions/201/answer", json={"answer": "yes", "tool_use_id": "tu10"}
    )
    assert res.status_code == 409 and res.get_json()["reason"] == "other_tool"
    assert typed == []
    body = client.get("/api/sessions/201/chat").get_json()
    assert body["permission"]["multi"] and body["permission"]["answerable"]
    assert "expect" not in json.dumps(body["permission"])
    # 並びが同じなら、候補すべての目印を送り手へ渡す（送り手が箱に当たる1つを選ぶ）
    res = client.post(
        "/api/sessions/201/answer",
        json={"answer": "no", "tool_use_ids": ["tu10", "tu9"]},
    )
    assert res.status_code == 200 and typed == ["no"]
    assert sorted(e["tool_use_id"] for e in state["last_expect"]) == ["tu10", "tu9"]
    typed.clear()
    state["status"] = "waiting"
    # 1つでもサブエージェント・質問は答えない
    write_rows(path, [assistant([tool_use("q1", "AskUserQuestion", question="?")])])
    res = client.post(
        "/api/sessions/201/answer", json={"answer": "yes", "tool_use_id": "q1"}
    )
    assert res.status_code == 409 and res.get_json()["reason"] == "not_answerable"
    assert typed == []


def test_answer_endpoint_no_dialog(chat_app, monkeypatch):
    app_module, path, state, typed = chat_app

    def run(
        pid,
        text,
        prefix=None,
        keep_draft=False,
        check_only=False,
        answer=None,
        expect=None,
    ):
        error = sm.SessionError("送信できませんでした（no_dialog）: 見えない")
        error.code = "no_dialog"
        raise error

    monkeypatch.setattr(sm, "_run_input_sender", run)
    res = app_module.app.test_client().post(
        "/api/sessions/201/answer", json={"answer": "yes", "tool_use_id": "tu9"}
    )
    assert res.status_code == 409 and res.get_json()["code"] == "no_dialog"


def test_socket_subscribe_and_tick(chat_app):
    app_module, path, state, typed = chat_app
    before = app_module.connected_clients
    client = app_module.socketio.test_client(app_module.app, query_string="page=chat")
    assert client.is_connected()
    # 会話の画面の接続は一覧の配信の数に入れず、一覧の一式も送らない
    assert app_module.connected_clients == before
    assert client.get_received() == []
    end = chat_feed.read_page(str(path))["end"]
    client.emit("chat_subscribe", {"pid": 201, "session_id": "s1", "offset": end})
    got = client.get_received()
    assert [g["name"] for g in got] == ["chat_status"]
    assert got[0]["args"][0]["permission"]["target"]["tool_use_id"] == "tu9"
    append_rows(path, [tool_result("tu9", "結果")])
    app_module.chat_feed_tick()
    got = client.get_received()
    items = [g for g in got if g["name"] == "chat_items"][0]["args"][0]["items"]
    assert items[0]["kind"] == "tool_result" and items[0]["text"] == "結果"
    client.emit("chat_subscribe", {"pid": "x"})
    assert client.get_received()[0]["name"] == "chat_error"
    client.disconnect()
    assert app_module.chat_hub.pids() == []


def test_list_socket_subscribe_is_cleared_on_disconnect(chat_app):
    # 一覧の画面（page=chat なし）から購読しても、切断で購読を残さない（評価1周目 M2）
    app_module, path, state, typed = chat_app
    client = app_module.socketio.test_client(app_module.app)
    client.emit("chat_subscribe", {"pid": 201, "session_id": "s1", "offset": 0})
    assert app_module.chat_hub.pids() == [201]
    client.disconnect()
    assert app_module.chat_hub.pids() == []


def test_answer_endpoint_background_and_masking(chat_app, monkeypatch):
    app_module, path, state, typed = chat_app
    client = app_module.app.test_client()
    # 裏で走っている仕事がある → 答えない（評価2周目 H-a）
    monkeypatch.setattr(app_module, "chat_background_count", lambda row: 1)
    res = client.post(
        "/api/sessions/201/answer", json={"answer": "yes", "tool_use_id": "tu9"}
    )
    assert res.status_code == 409 and res.get_json()["reason"] == "not_answerable"
    assert (
        client.get("/api/sessions/201/chat").get_json()["permission"]["answerable"]
        is False
    )
    assert typed == []
    # 送り手の断りの文（画面の末尾）は応答でも伏せる（評価2周目 L-f）
    monkeypatch.setattr(app_module, "chat_background_count", lambda row: 0)

    def run(pid, text, answer=None, expect=None, **kw):
        error = sm.SessionError(
            "送信できませんでした（no_dialog）: 画面の末尾: token=abcd1234efgh"
        )
        error.code = "no_dialog"
        raise error

    monkeypatch.setattr(sm, "_run_input_sender", run)
    res = client.post(
        "/api/sessions/201/answer", json={"answer": "yes", "tool_use_id": "tu9"}
    )
    assert res.status_code == 409 and "abcd1234" not in res.get_json()["error"]


# --- claude 2.1.311 の描き方に合わせた画面（評価3周目 H1） ------------------------
# 本体で確かめた形: 外の枠は borderStyle round の上だけ（「─」の行）・道具の中身は Ll（borderStyle dashed・
# 左右なし＝上下が「╌」の行）・複数行の command は Gi（左だけの single の枠＝「│」の溝）。

OUTER = "─" * 60
DASH = " " + "╌" * 58


def bash_screen(command_lines, option="Yes"):
    body = [f"  {line}" for line in command_lines]
    if len(command_lines) > 1:
        body = [f"  │ {line}" for line in command_lines]
    return [
        "● 前の発言の残り Bash(npm test) Running…",
        OUTER,
        " Bash command",
        "",
        " Remove the build folder",
        DASH,
        *body,
        DASH,
        " Do you want to proceed?",
        f" ❯ 1. {option}",
        "   2. Yes, and don't ask again for rm commands in C:\\w",
        "   3. No, and tell Claude what to do differently (esc)",
    ]


def test_box_reads_through_dashed_tool_box():
    lines = bash_screen(["rm -rf build"])
    box = sender.dialog_box(lines)
    # 点線の行は中身として読み、外の枠（─）まで遡る
    assert box[0] == " Bash command" and any("rm -rf build" in l for l in box)
    assert sender.matches_expect(lines, {"needle": "rm -rf build"})
    # 確認の上の会話の行には当てない
    assert not sender.matches_expect(lines, {"needle": "npm test"})


def test_box_multiline_command_with_gutter():
    lines = bash_screen(["cd build &&", "rm -rf out"])
    assert sender.matches_expect(lines, {"needle": "cd build &&"})
    # 短い目印の行の全体一致でも、溝の「│」は除いて比べる
    short = bash_screen(["ls", "pwd"])
    assert sender.matches_expect(short, {"needle": "ls"})


def test_box_edit_and_webfetch():
    edit = [
        "● 何かの行 app.py",
        OUTER,
        " Edit file",
        " src\\app.py",
        DASH,
        "   12 - old = 1",
        "   12 + new = 2",
        DASH,
        " Do you want to make this edit to app.py?",
        " ❯ 1. Yes",
        "   2. Yes, allow all edits during this session (shift+tab)",
        "   3. No",
    ]
    assert sender.matches_expect(edit, {"needles": ["src/app.py", "src/app.py"]})
    # 親フォルダが画面に出ていない（目印が別の親）→ 理由は parent_missing
    _, matched, reason = sender.match_expects(
        edit, {"needles": ["other/app.py"], "basename": "app.py"}
    )
    assert matched == [] and reason == "parent_missing"
    fetch = [
        OUTER,
        " Fetch",
        DASH,
        "  https://example.com/docs/page",
        DASH,
        " Do you want to allow Claude to fetch this content?",
        " ❯ 1. Yes",
        "   2. Yes, and don't ask again for example.com",
        "   3. No",
    ]
    assert sender.matches_expect(fetch, {"needle": "https://example.com/docs/page"})
    # 外の枠が無い（大きな差分で40行より上）→ box_not_found
    tall = [OUTER] + ["   + line"] * 45 + [" ❯ 1. Yes"]
    assert sender.match_expects(tall, {"needle": "anything long"})[2] == "box_not_found"


def test_sender_picks_exactly_one_candidate(fake_console):
    fake_console.screen = bash_screen(["rm -rf build"])
    expects = [
        {"tool_use_id": "a", "needles": ["git status --short"]},
        {"tool_use_id": "b", "needles": ["rm -rf build"]},
    ]
    assert sender.answer_prompt(1, "no", expects, settle_sec=0) == {"matched": "b"}
    # 2つ以上当たる → 決められないので打たない
    both = expects + [{"tool_use_id": "c", "needles": ["rm -rf build"]}]
    with pytest.raises(sender.SendError) as e:
        sender.answer_prompt(1, "no", both, settle_sec=0)
    assert e.value.code == "mismatch" and "2つ以上" in str(e.value)
    # 0 → 打たない（理由を添える）
    with pytest.raises(sender.SendError) as e:
        sender.answer_prompt(1, "no", expects[:1], settle_sec=0)
    assert e.value.code == "mismatch" and "一致しません" in str(e.value)
    assert fake_console.written == ["\x1b"]


def test_sender_check_types_nothing(fake_console):
    fake_console.screen = bash_screen(["rm -rf build"])
    got = sender.answer_prompt(
        1, "check", [{"tool_use_id": "b", "needles": ["rm -rf build"]}]
    )
    assert got["matched"] == ["b"] and got["option_one"] == "Yes" and got["plain_yes"]
    assert got["dialog"] and got["box"][0] == " Bash command"
    assert fake_console.written == []


def test_task_kinds_counts_agent_and_bash_only(tmp_path):
    path = tmp_path / "t.jsonl"
    rows = []
    for tid, result in [
        ("u1", {"status": "async_launched", "agentId": "ag1"}),
        ("u2", {"backgroundTaskId": "bg1"}),
        ("u3", {"taskId": "mon1", "timeoutMs": 600000}),
    ]:
        row = tool_result(tid, "x")
        row["toolUseResult"] = result
        rows.append(row)
    write_rows(path, rows)
    kinds = chat_feed.TaskKinds()
    assert kinds.kinds(str(path)) == {"ag1": "agent", "bg1": "bash"}
    # 差分だけを読む（増えた分も拾う）
    more = tool_result("u4", "x")
    more["toolUseResult"] = {"backgroundTaskId": "bg2"}
    append_rows(path, [more])
    assert kinds.kinds(str(path))["bg2"] == "bash"


def test_background_count_ignores_monitor_and_wakeup(chat_app, monkeypatch):
    app_module, path, state, typed = chat_app
    monkeypatch.setattr(
        app_module.auto.background,
        "scan",
        lambda p, now=None, started=None: {"running": ["ag1", "mon1", "wakeup"]},
    )
    monkeypatch.setattr(
        app_module.chat_task_kinds, "kinds", lambda p: {"ag1": "agent", "mon1": None}
    )
    assert app_module.chat_background_count(state) == 1
    monkeypatch.setattr(app_module.chat_task_kinds, "kinds", lambda p: {"mon1": None})
    assert app_module.chat_background_count(state) == 0
    # 数えられない → 走っている扱い
    monkeypatch.setattr(app_module.chat_task_kinds, "kinds", lambda p: None)
    assert app_module.chat_background_count(state) == 1


def test_answer_endpoint_check(chat_app, monkeypatch):
    app_module, path, state, typed = chat_app

    def run(pid, text, answer=None, expect=None, **kw):
        assert answer == "check"
        return {
            "ok": True,
            "result": {"box": ["token=abcd1234efgh"], "matched": ["tu9"]},
        }

    monkeypatch.setattr(sm, "_run_input_sender", run)
    import send_history

    before = len(send_history.recent(1000)) if hasattr(send_history, "recent") else None
    res = app_module.app.test_client().post(
        "/api/sessions/201/answer", json={"answer": "check"}
    )
    body = res.get_json()
    assert res.status_code == 200 and body["result"]["check"]["matched"] == ["tu9"]
    assert "abcd1234" not in json.dumps(body)
    if before is not None:
        assert len(send_history.recent(1000)) == before
