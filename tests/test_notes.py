# -*- coding: utf-8 -*-
"""メモ帳（notepad.py・/api/sessions/<pid>/notes）の試験。置き場は一時フォルダだけ。"""

import importlib.util
import os

import pytest

import notepad
import session_manager as sm

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 本番は Windows。鍵の大小の畳み込み・ドライブ文字など Windows のパスの意味だけを試すもの
WINDOWS_PATHS = pytest.mark.skipif(os.name != "nt", reason="Windows のパスの意味を試す")


def test_load_empty_and_save(tmp_path):
    state = str(tmp_path / "state")
    got = notepad.load(state, "developing/x")
    assert got["text"] == "" and got["sha256"] == notepad.text_sha("")
    saved = notepad.save(state, "developing/x", "一\r\n二", got["sha256"])
    # 改行は \n にそろえて持つ
    assert saved["text"] == "一\n二" and not saved["unchanged"]
    again = notepad.load(state, "developing/x")
    assert again["text"] == "一\n二" and again["sha256"] == saved["sha256"]
    # ほかの作業場とは混ざらない
    assert notepad.load(state, "developing/y")["text"] == ""
    # 置き場はアプリの保存場所の notes の下だけ
    assert (
        os.listdir(state) == ["notes"]
        and len(os.listdir(os.path.join(state, "notes"))) == 1
    )


def test_conflict(tmp_path):
    state = str(tmp_path / "state")
    first = notepad.load(state, "k")
    notepad.save(state, "k", "別の画面", first["sha256"])
    with pytest.raises(notepad.NoteError) as e:
        notepad.save(state, "k", "この画面", first["sha256"])
    assert e.value.status == 409 and e.value.body()["current"]["text"] == "別の画面"
    assert notepad.load(state, "k")["text"] == "別の画面"


def test_unchanged_and_limits(tmp_path, monkeypatch):
    state = str(tmp_path / "state")
    sha = notepad.load(state, "k")["sha256"]
    assert notepad.save(state, "k", "", sha)["unchanged"]
    assert not os.path.exists(os.path.join(state, "notes"))
    monkeypatch.setattr(notepad, "NOTE_MAX_BYTES", 5)
    with pytest.raises(notepad.NoteError) as e:
        notepad.save(state, "k", "123456", sha)
    assert e.value.status == 413
    with pytest.raises(notepad.NoteError):
        notepad.save(state, "k", None, sha)
    with pytest.raises(notepad.NoteError):
        notepad.save(state, "k", "a", "")


def test_lone_surrogate_is_400(tmp_path):
    state = str(tmp_path / "state")
    sha = notepad.load(state, "k")["sha256"]
    with pytest.raises(notepad.NoteError) as e:
        notepad.save(state, "k", "a\ud800b", sha)
    assert e.value.status == 400 and e.value.code == "bad_text"
    assert not os.path.exists(os.path.join(state, "notes"))


def test_corrupt_note_is_moved_aside(tmp_path):
    """壊れた JSON は消さずに .corrupt-<日時> へ移し、空のメモとして読ませる（評価2周目 低）。"""
    state = str(tmp_path / "state")
    sha = notepad.load(state, "k")["sha256"]
    notepad.save(state, "k", "元のメモ", sha)
    notes_dir = os.path.join(state, "notes")
    (name,) = os.listdir(notes_dir)
    with open(os.path.join(notes_dir, name), "w", encoding="utf-8") as f:
        f.write('{"key": "k", "text": "途中で')
    got = notepad.load(state, "k")
    assert got["text"] == "" and got["recovered"] is True
    names = sorted(os.listdir(notes_dir))
    assert len(names) == 1 and ".corrupt-" in names[0]
    with open(os.path.join(notes_dir, names[0]), encoding="utf-8") as f:
        assert "途中で" in f.read()
    # 空から保存し直せる
    saved = notepad.save(state, "k", "新しい", got["sha256"])
    assert saved["text"] == "新しい" and notepad.load(state, "k")["text"] == "新しい"


@pytest.mark.parametrize("body", ["[1, 2]", '{"key": "k", "text": 5}'])
def test_misshaped_note_is_moved_aside(tmp_path, body):
    """読めても形の違う JSON も脇へ移す（次の保存で元の中身が消えない・評価3周目 低2）。"""
    state = str(tmp_path / "state")
    notepad.save(state, "k", "元のメモ", notepad.load(state, "k")["sha256"])
    notes_dir = os.path.join(state, "notes")
    (name,) = os.listdir(notes_dir)
    with open(os.path.join(notes_dir, name), "w", encoding="utf-8") as f:
        f.write(body)
    got = notepad.load(state, "k")
    assert got["text"] == "" and got["recovered"] is True
    names = os.listdir(notes_dir)
    assert len(names) == 1 and ".corrupt-" in names[0]
    with open(os.path.join(notes_dir, names[0]), encoding="utf-8") as f:
        assert f.read() == body


def test_read_error_hides_store_path(tmp_path, monkeypatch):
    state = str(tmp_path / "state")
    notepad.save(state, "k", "x", notepad.load(state, "k")["sha256"])
    real_open = open

    def denied(path, *a, **k):
        if str(path).endswith(".json"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", denied)
    with pytest.raises(notepad.NoteError) as e:
        notepad.load(state, "k")
    assert str(tmp_path) not in str(e.value) and "notes" not in str(e.value)


def test_note_key():
    assert notepad.note_key("developing/a", "C:/x") == "developing/a"
    assert notepad.note_key(None, None) is None
    with pytest.raises(notepad.NoteError):
        notepad.load("unused", None)


@WINDOWS_PATHS
def test_note_key_folds_windows_path():
    """作業フォルダから作る鍵は、大小とドライブ文字の違いを同じに畳む。"""
    assert notepad.note_key(None, "C:/X/y").startswith("cwd:")
    assert notepad.note_key(None, "C:/X/y") == notepad.note_key(None, "c:/x/Y")


@pytest.fixture(scope="module")
def app_module():
    spec = importlib.util.spec_from_file_location(
        "claude_web_app_notes", os.path.join(PROJECT_ROOT, "claude-web-app.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rest_notes(app_module, tmp_path, monkeypatch):
    import access_guard

    work = tmp_path / "work"
    work.mkdir()
    session = {"pid": 401, "cwd": str(work), "name": "試し", "launched_by_app": False}
    monkeypatch.setattr(app_module, "guard", access_guard.AccessGuard())
    monkeypatch.setattr(
        sm,
        "find_session_by_pid",
        lambda pid: dict(session) if int(pid) == 401 else None,
    )
    c = app_module.app.test_client()
    got = c.get("/api/sessions/401/notes").get_json()
    assert got["ok"] and got["text"] == "" and got["managed"] is False
    assert got["key"].startswith("cwd:")
    res = c.post(
        "/api/sessions/401/notes", json={"text": "メモ", "sha256": got["sha256"]}
    )
    assert res.status_code == 200 and res.get_json()["text"] == "メモ"
    res = c.post(
        "/api/sessions/401/notes", json={"text": "古い", "sha256": got["sha256"]}
    )
    assert res.status_code == 409 and res.get_json()["code"] == "conflict"
    assert c.get("/api/sessions/401/notes").get_json()["text"] == "メモ"
    assert (
        c.post(
            "/api/sessions/401/notes", data="x", content_type="text/plain"
        ).status_code
        == 400
    )
    assert c.get("/api/sessions/402/notes").status_code == 404
    # メモは一時の置き場（APP_STATE_DIR）に置き、作業フォルダには書かない
    assert os.listdir(work) == []
    assert os.path.isdir(os.path.join(sm.APP_STATE_DIR, "notes"))


def test_memo_send_uses_existing_send(app_module, tmp_path, monkeypatch):
    """「子へ送る」は今の送信口（/api/sessions/<pid>/send）を使う＝「/」始まりを断る決まりもそのまま。"""
    import access_guard

    monkeypatch.setattr(app_module, "guard", access_guard.AccessGuard())
    sent = []
    monkeypatch.setattr(
        app_module,
        "send_to_session_request",
        lambda pid, payload, source="api": (
            sent.append((pid, payload, source)) or 200,
            {"ok": True, "result": {}},
        ),
    )
    c = app_module.app.test_client()
    res = c.post(
        "/api/sessions/401/send",
        json={"text": "メモの一部\n二行目", "keep_newlines": True},
        headers={"X-Claude-Web-App-Screen": "1"},
    )
    assert res.status_code == 200
    assert sent == [
        (401, {"text": "メモの一部\n二行目", "keep_newlines": True}, "screen")
    ]
