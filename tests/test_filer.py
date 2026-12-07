# -*- coding: utf-8 -*-
"""ファイラー（filer.py・/api/sessions/<pid>/files…）の試験。

すべて pytest の一時フォルダの中で作って読む（本物の作業フォルダ・~/.claude-web-app には書かない。
控えの置き場は conftest が一時へ向けた session_manager.APP_STATE_DIR の下）。
"""

import importlib.util
import os
import sys
import time

import pytest

import filer
import session_manager as sm

# Windows でしか走らない試験の印（隠し属性を windll で読み書きする・伝言 webapp-b1-a5da の B1）
WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows でしか走らない（隠し属性を使う）"
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def root(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    return work


@pytest.fixture
def backups(tmp_path):
    return str(tmp_path / "backups")


def make_junction(link, target):
    """ジャンクションを作る（作れない環境では試験を飛ばす）。"""
    try:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    except Exception as e:  # pragma: no cover - Windows 以外
        pytest.skip(f"ジャンクションを作れません: {e}")


# --- パスの確かめ -------------------------------------------------------------


@pytest.mark.parametrize(
    "rel",
    ["..", "../x", "a/../../x", "a\\..\\..\\x", "sub/.."],
)
def test_parent_refs_are_refused(root, rel):
    (root / "a").mkdir()
    (root / "sub").mkdir()
    with pytest.raises(filer.FilerError) as e:
        filer.resolve(str(root), rel)
    assert e.value.code == "outside" and e.value.status == 403


@pytest.mark.parametrize(
    "rel", ["/etc", "\\x", "C:/Windows", "c:x", "a/b:stream", "a\x00b"]
)
def test_absolute_and_odd_paths_are_refused(root, rel):
    with pytest.raises(filer.FilerError) as e:
        filer.resolve(str(root), rel)
    assert e.value.code == "bad_path"


def test_junction_to_outside_is_refused(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x", encoding="utf-8")
    make_junction(root / "link", outside)
    listing = filer.list_dir(str(root))
    entry = [e for e in listing["entries"] if e["name"] == "link"][0]
    assert entry["link"] and entry["outside"]
    for func in (filer.list_dir, filer.read_file):
        with pytest.raises(filer.FilerError) as e:
            func(str(root), "link/secret.txt" if func is filer.read_file else "link")
        assert e.value.code == "outside"
    with pytest.raises(filer.FilerError):
        filer.create(str(root), "link/new.txt", "file")
    assert not (outside / "new.txt").exists()


def test_junction_inside_is_allowed(root):
    (root / "real").mkdir()
    (root / "real" / "a.txt").write_text("中", encoding="utf-8")
    make_junction(root / "alias", root / "real")
    entry = [e for e in filer.list_dir(str(root))["entries"] if e["name"] == "alias"][0]
    assert entry["link"] and not entry["outside"] and entry["type"] == "dir"
    assert filer.read_file(str(root), "alias/a.txt")["text"] == "中"


def test_root_itself_being_a_junction_is_followed(root, tmp_path):
    # 作業フォルダそのものがジャンクションでも、その中は開ける（根も実体で比べる）
    make_junction(tmp_path / "root-link", root)
    (root / "x.txt").write_text("ok", encoding="utf-8")
    assert filer.read_file(str(tmp_path / "root-link"), "x.txt")["text"] == "ok"


# --- 一覧 -------------------------------------------------------------------


def test_list_shows_everything_dirs_first(root):
    (root / ".git").mkdir()
    (root / "node_modules").mkdir()
    (root / "B.txt").write_text("b", encoding="utf-8")
    (root / "a.txt").write_text("aa", encoding="utf-8")
    (root / ".gitignore").write_text("node_modules\n", encoding="utf-8")
    (root / ".env").write_text("x", encoding="utf-8")
    listing = filer.list_dir(str(root))
    names = [e["name"] for e in listing["entries"]]
    assert names == [".git", "node_modules", ".env", ".gitignore", "a.txt", "B.txt"]
    first = listing["entries"][0]
    assert first["type"] == "dir" and first["hidden"]
    a = [e for e in listing["entries"] if e["name"] == "a.txt"][0]
    assert a["type"] == "file" and a["size"] == 2 and a["mtime"] > 0
    assert (
        listing["path"] == "" and listing["parent"] is None and listing["omitted"] == 0
    )


@WINDOWS_ONLY
def test_list_hidden_attribute(root):
    import ctypes

    p = root / "h.txt"
    p.write_text("x", encoding="utf-8")
    ctypes.windll.kernel32.SetFileAttributesW(str(p), 2)
    assert filer.list_dir(str(root))["entries"][0]["hidden"] is True


def test_list_limit_and_omitted(root):
    for i in range(30):
        (root / f"f{i:02d}.txt").write_text("x", encoding="utf-8")
    (root / "zdir").mkdir()
    listing = filer.list_dir(str(root), limit=10)
    assert len(listing["entries"]) == 10 and listing["total"] == 31
    assert listing["omitted"] == 21
    assert listing["entries"][0]["name"] == "zdir"


def test_list_subfolder_parent(root):
    (root / "a" / "b").mkdir(parents=True)
    listing = filer.list_dir(str(root), "a/b")
    assert listing["path"] == "a/b" and listing["parent"] == "a"
    assert filer.list_dir(str(root), "a")["parent"] == ""


def test_list_missing(root):
    with pytest.raises(filer.FilerError) as e:
        filer.list_dir(str(root), "nope")
    assert e.value.status == 404


# --- 文字コードと改行 ---------------------------------------------------------


@pytest.mark.parametrize(
    "raw, encoding, newline",
    [
        (
            b"\xef\xbb\xbf# \xe6\x97\xa5\xe6\x9c\xac\r\nWrite-Host 1\r\n",
            "utf-8-sig",
            "crlf",
        ),
        ("日本\n語\n".encode("utf-8"), "utf-8", "lf"),
        ("日本\r\n語\r\n".encode("cp932"), "cp932", "crlf"),
        (b"plain", "utf-8", "lf"),
    ],
)
def test_detect(raw, encoding, newline):
    got = filer.detect_text(raw, "x.txt")
    assert got["encoding"] == encoding and got["newline"] == newline
    assert "\r" not in got["text"]


def test_detect_refuses():
    assert "reason" in filer.detect_text(b"a\x00b")
    assert "reason" in filer.detect_text(b"\xff\xfea\x00")
    assert "reason" in filer.detect_text(b"\x81\x7f\xff\xfe\x80")  # どちらでも読めない
    assert "reason" in filer.detect_text(b"a\rb\rc")  # CR だけの改行
    # cp932 の重複する字（IBM 拡張の 0xFA5C は保存すると NEC 選定の 0xED40 に、NEC の 0x8790 は 0x81E0 になる）
    assert "reason" in filer.detect_text(b"\xfa\x5c" + "あ".encode("cp932"))
    assert "reason" in filer.detect_text(b"\x87\x90")
    # 往復で変わらない機種依存文字は開ける
    assert filer.detect_text(b"\xed\x40\x87\x54")["encoding"] == "cp932"


def test_detect_no_newline_uses_extension_default():
    assert filer.detect_text(b"x", "run.ps1")["newline"] == "crlf"
    assert filer.detect_text(b"x", "run.bat")["newline"] == "crlf"
    assert filer.detect_text(b"x", "a.py")["newline"] == "lf"


def test_mixed_newlines_take_majority():
    got = filer.detect_text(b"a\r\nb\r\nc\nd", "x.txt")
    assert got["newline"] == "crlf" and got["newline_mixed"]


@pytest.mark.parametrize(
    "raw",
    [
        b"\xef\xbb\xbf# \xe6\x97\xa5\xe6\x9c\xac\r\nWrite-Host 1\r\n",
        "一行目\r\n二行目\r\n".encode("cp932"),
        "一\n二\n".encode("utf-8"),
        "末尾に改行なし\r\nです".encode("utf-8"),
    ],
)
def test_save_keeps_encoding_and_newline(root, backups, raw):
    p = root / "f.ps1"
    p.write_bytes(raw)
    opened = filer.read_file(str(root), "f.ps1")
    assert opened["kind"] == "text"
    # 画面の textarea は改行を \n にする。1行足して保存
    edited = opened["text"] + "\n追加の行"
    result = filer.save_file(str(root), "f.ps1", edited, opened["sha256"], backups)
    data = p.read_bytes()
    nl = b"\r\n" if opened["newline"] == "crlf" else b"\n"
    enc = "utf-8" if opened["encoding"].startswith("utf-8") else "cp932"
    expected = (
        opened["text"].replace("\n", nl.decode()) + nl.decode() + "追加の行"
    ).encode(enc)
    if opened["encoding"] == "utf-8-sig":
        expected = b"\xef\xbb\xbf" + expected
    assert data == expected
    assert data.startswith(b"\xef\xbb\xbf") == raw.startswith(b"\xef\xbb\xbf")
    assert (
        result["encoding"] == opened["encoding"]
        and result["newline"] == opened["newline"]
    )
    # 応答は控えのファイル名だけ（置き場の絶対パスは出さない）
    listed = filer.list_backups(backups, str(root), "f.ps1")
    assert (
        result["backup"] == os.path.basename(listed[0])
        and os.sep not in result["backup"]
    )
    assert open(listed[0], "rb").read() == raw


def test_save_untouched_roundtrip_is_byte_identical(root, backups):
    raw = b"\xef\xbb\xbfa\r\nb\r\n"
    (root / "x.ps1").write_bytes(raw)
    opened = filer.read_file(str(root), "x.ps1")
    # textarea が送ってくる CRLF 混じりの形でも、同じなら書かない
    result = filer.save_file(
        str(root), "x.ps1", "a\r\nb\r\n", opened["sha256"], backups
    )
    assert result["unchanged"] and result["backup"] is None
    assert (root / "x.ps1").read_bytes() == raw
    assert not os.path.exists(backups)


def test_save_unencodable_char_in_cp932(root, backups):
    (root / "s.txt").write_bytes("あ\r\n".encode("cp932"))
    opened = filer.read_file(str(root), "s.txt")
    with pytest.raises(filer.FilerError) as e:
        filer.save_file(str(root), "s.txt", "あ\n😀\n", opened["sha256"], backups)
    assert e.value.code == "encode_failed" and "2 行目" in str(e.value)
    assert (root / "s.txt").read_bytes() == "あ\r\n".encode("cp932")


# --- 409・控え・原子的な置き換え ------------------------------------------------


def test_save_conflict_does_not_overwrite(root, backups):
    p = root / "c.txt"
    p.write_bytes(b"one\n")
    opened = filer.read_file(str(root), "c.txt")
    p.write_bytes(b"someone else\n")
    with pytest.raises(filer.FilerError) as e:
        filer.save_file(str(root), "c.txt", "mine\n", opened["sha256"], backups)
    assert e.value.status == 409 and e.value.code == "conflict"
    assert e.value.body()["sha256"] == filer.sha256_of(b"someone else\n")
    assert p.read_bytes() == b"someone else\n"


def test_save_gone_file(root, backups):
    p = root / "g.txt"
    p.write_text("x", encoding="utf-8")
    opened = filer.read_file(str(root), "g.txt")
    os.remove(p)
    with pytest.raises(filer.FilerError) as e:
        filer.save_file(str(root), "g.txt", "y", opened["sha256"], backups)
    assert e.value.status == 409 and e.value.code == "gone"
    assert not p.exists()


def test_save_requires_sha(root, backups):
    (root / "a.txt").write_text("x", encoding="utf-8")
    with pytest.raises(filer.FilerError) as e:
        filer.save_file(str(root), "a.txt", "y", "", backups)
    assert e.value.code == "bad_version"


def test_backups_are_capped_and_listed(root, backups, monkeypatch):
    monkeypatch.setattr(filer, "BACKUPS_PER_FILE", 3)
    p = root / "b.txt"
    p.write_text("v0", encoding="utf-8")
    for i in range(1, 6):
        opened = filer.read_file(str(root), "b.txt")
        filer.save_file(str(root), "b.txt", f"v{i}", opened["sha256"], backups)
    listed = filer.list_backups(backups, str(root), "b.txt")
    assert len(listed) == 3
    assert [open(x, encoding="utf-8").read() for x in listed] == ["v4", "v3", "v2"]
    # 控えはアプリの置き場の下で、作業フォルダには何も増えない
    assert sorted(os.listdir(root)) == ["b.txt"]
    assert os.path.commonpath([backups, listed[0]]) == backups


def test_backups_capped_per_root(root, backups, monkeypatch):
    monkeypatch.setattr(filer, "BACKUPS_PER_ROOT", 4)
    for name in ("a.txt", "b.txt", "c.txt"):
        (root / name).write_text("0", encoding="utf-8")
        for i in range(2):
            opened = filer.read_file(str(root), name)
            filer.save_file(str(root), name, f"{i + 1}", opened["sha256"], backups)
    total = sum(
        len(filer.list_backups(backups, str(root), n))
        for n in ("a.txt", "b.txt", "c.txt")
    )
    assert total == 4
    # 古いもの（a.txt の分）から減る
    assert len(filer.list_backups(backups, str(root), "c.txt")) == 2


@WINDOWS_ONLY
def test_save_keeps_hidden_attribute_and_leaves_no_temp(root, backups):
    import ctypes

    p = root / ".hidden.txt"
    p.write_text("x", encoding="utf-8")
    ctypes.windll.kernel32.SetFileAttributesW(str(p), 2)
    opened = filer.read_file(str(root), ".hidden.txt")
    filer.save_file(str(root), ".hidden.txt", "y", opened["sha256"], backups)
    assert os.stat(p).st_file_attributes & 2
    assert sorted(os.listdir(root)) == [".hidden.txt"]


def test_save_failure_leaves_original(root, backups, monkeypatch):
    p = root / "keep.txt"
    p.write_text("original", encoding="utf-8")
    opened = filer.read_file(str(root), "keep.txt")

    def boom(src, dst):
        raise OSError(5, "boom")

    monkeypatch.setattr(filer.os, "replace", boom)
    with pytest.raises(filer.FilerError):
        filer.save_file(str(root), "keep.txt", "new", opened["sha256"], backups)
    monkeypatch.undo()
    assert p.read_text(encoding="utf-8") == "original"
    assert sorted(os.listdir(root)) == ["keep.txt"]
    # 書けなかった保存の控え（今と同じ中身）は残らない
    assert filer.list_backups(backups, str(root), "keep.txt") == []


def test_save_failure_keeps_older_backups(root, backups, monkeypatch):
    # 書けなかった保存は、前に取った控えを消さない（消すのは今回の分だけ）
    p = root / "keep.txt"
    p.write_text("v1", encoding="utf-8")
    opened = filer.read_file(str(root), "keep.txt")
    filer.save_file(str(root), "keep.txt", "v2", opened["sha256"], backups)
    before = filer.list_backups(backups, str(root), "keep.txt")
    assert len(before) == 1
    opened = filer.read_file(str(root), "keep.txt")

    def denied(src, dst):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(filer.os, "replace", denied)
    with pytest.raises(filer.FilerError) as e:
        filer.save_file(str(root), "keep.txt", "v3", opened["sha256"], backups)
    monkeypatch.undo()
    assert e.value.status == 403 and e.value.code == "forbidden"
    assert filer.list_backups(backups, str(root), "keep.txt") == before
    assert p.read_text(encoding="utf-8") == "v2"


def test_readonly_file_is_not_written(root, backups):
    p = root / "ro.txt"
    p.write_text("x", encoding="utf-8")
    os.chmod(p, 0o444)
    try:
        opened = filer.read_file(str(root), "ro.txt")
        assert opened["readonly"]
        with pytest.raises(filer.FilerError) as e:
            filer.save_file(str(root), "ro.txt", "y", opened["sha256"], backups)
        assert e.value.status == 403
        assert p.read_text(encoding="utf-8") == "x"
        # 控えを書く前に断る（今と同じ中身の控えが残らない）
        assert filer.list_backups(backups, str(root), "ro.txt") == []
    finally:
        os.chmod(p, 0o666)


# --- 開けないもの・画像 ---------------------------------------------------------


def test_unreadable_kinds(root, monkeypatch):
    (root / "bin.dat").write_bytes(b"\x00\x01\x02")
    assert filer.read_file(str(root), "bin.dat")["kind"] == "unreadable"
    monkeypatch.setattr(filer, "EDIT_MAX_BYTES", 10)
    (root / "big.txt").write_text("x" * 11, encoding="utf-8")
    got = filer.read_file(str(root), "big.txt")
    assert got["kind"] == "unreadable" and "大きすぎ" in got["reason"]


def test_images_and_svg(root):
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
    (root / "a.png").write_bytes(png)
    (root / "fake.png").write_bytes(b"not a png")
    (root / "pic.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8"
    )
    assert filer.read_file(str(root), "a.png")["kind"] == "image"
    assert filer.image_path(str(root), "a.png")[1] == "image/png"
    # 中身が画像でないものは画像として出さない
    assert filer.read_file(str(root), "fake.png")["kind"] == "text"
    with pytest.raises(filer.FilerError):
        filer.image_path(str(root), "fake.png")
    # svg は文字のファイル（raw の口では出さない）
    assert filer.read_file(str(root), "pic.svg")["kind"] == "text"
    with pytest.raises(filer.FilerError):
        filer.image_path(str(root), "pic.svg")


# --- 新規作成 -----------------------------------------------------------------


def test_create_refuses_existing(root):
    (root / "a.txt").write_text("keep", encoding="utf-8")
    (root / "d").mkdir()
    for path, kind in (
        ("a.txt", "file"),
        ("A.TXT", "file"),
        ("d", "file"),
        ("a.txt", "dir"),
        ("d", "dir"),
    ):
        with pytest.raises(filer.FilerError) as e:
            filer.create(str(root), path, kind)
        assert e.value.code == "exists" and e.value.status == 409
    assert (root / "a.txt").read_text(encoding="utf-8") == "keep"


def test_create_file_and_dir(root):
    filer.create(str(root), "sub", "dir")
    assert (root / "sub").is_dir()
    got = filer.create(
        str(root), "sub/new.ps1", "file", text="# 日本語\nWrite-Host 1\n"
    )
    data = (root / "sub" / "new.ps1").read_bytes()
    # .ps1 は既定で BOM 付き・CRLF
    assert data == b"\xef\xbb\xbf" + "# 日本語\r\nWrite-Host 1\r\n".encode("utf-8")
    assert got["created"] and got["encoding"] == "utf-8-sig"
    filer.create(
        str(root), "plain.txt", "file", text="a\nb", encoding="cp932", newline="crlf"
    )
    assert (root / "plain.txt").read_bytes() == b"a\r\nb"


@pytest.mark.parametrize("name", ["con", "NUL.txt", "a?b", "x.", " lead", "a<b", "c:d"])
def test_create_bad_names(root, name):
    with pytest.raises(filer.FilerError):
        filer.create(str(root), name, "file")
    assert os.listdir(root) == []


def test_create_needs_parent(root):
    with pytest.raises(filer.FilerError) as e:
        filer.create(str(root), "no/such/x.txt", "file")
    assert e.value.status == 404


def test_create_outside_by_dotdot(root, tmp_path):
    with pytest.raises(filer.FilerError) as e:
        filer.create(str(root), "../escape.txt", "file")
    assert e.value.code == "outside"
    assert not (tmp_path / "escape.txt").exists()


# --- REST --------------------------------------------------------------------


@pytest.fixture(scope="module")
def app_module():
    spec = importlib.util.spec_from_file_location(
        "claude_web_app_filer", os.path.join(PROJECT_ROOT, "claude-web-app.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def client(app_module, root, tmp_path, monkeypatch):
    import access_guard

    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "e.txt").write_text("extra", encoding="utf-8")
    session = {
        "pid": 301,
        "session_id": "s1",
        "cwd": str(root),
        "name": "試し",
        "status": "idle",
        "launched_by_app": True,
    }
    monkeypatch.setattr(app_module, "guard", access_guard.AccessGuard())
    monkeypatch.setattr(
        sm,
        "find_session_by_pid",
        lambda pid: dict(session) if int(pid) == 301 else None,
    )
    monkeypatch.setattr(
        app_module,
        "load_settings",
        lambda: {
            "filer_extra_roots": [str(extra), "relative/x", str(tmp_path / "none")]
        },
    )
    client = app_module.app.test_client()
    client.session_row = session
    return client, extra


def test_rest_list_read_save(client, root):
    c, extra = client
    (root / "a.txt").write_bytes("一\r\n".encode("cp932"))
    body = c.get("/api/sessions/301/files").get_json()
    assert body["ok"] and [e["name"] for e in body["entries"]] == ["a.txt"]
    # 在らない・相対の追加の根は外す。根は変わらない id で指す
    assert [r["kind"] for r in body["roots"]] == ["cwd", "extra"]
    assert body["root"] == filer.root_id(str(root)) == body["roots"][0]["id"]
    assert body["managed"] is True
    opened = c.get("/api/sessions/301/files/read?path=a.txt").get_json()
    assert opened["encoding"] == "cp932" and opened["newline"] == "crlf"
    res = c.post(
        "/api/sessions/301/files/save",
        json={"path": "a.txt", "text": "一\n二\n", "sha256": opened["sha256"]},
    )
    assert res.status_code == 200 and res.get_json()["backup"]
    assert (root / "a.txt").read_bytes() == "一\r\n二\r\n".encode("cp932")
    # 古い sha256 のままもう一度 → 409
    res = c.post(
        "/api/sessions/301/files/save",
        json={"path": "a.txt", "text": "三\n", "sha256": opened["sha256"]},
    )
    assert res.status_code == 409 and res.get_json()["code"] == "conflict"
    assert (root / "a.txt").read_bytes() == "一\r\n二\r\n".encode("cp932")
    # 控えは一時の置き場（conftest が向けた APP_STATE_DIR）の下
    backup = os.path.join(sm.APP_STATE_DIR, "file_backups")
    assert os.path.isdir(backup)


def test_rest_extra_root_and_errors(client, root):
    c, extra = client
    rid = filer.root_id(str(extra))
    assert (
        c.get(f"/api/sessions/301/files/read?root={rid}&path=e.txt").get_json()["text"]
        == "extra"
    )
    # 知らない id は 404、形の違うもの（前の番号の形・桁あふれ）は 400
    assert c.get("/api/sessions/301/files?root=0123456789ab").status_code == 404
    assert c.get("/api/sessions/301/files?root=1").status_code == 400
    assert c.get("/api/sessions/301/files?root=" + "9" * 5000).status_code == 400
    assert c.get("/api/sessions/301/files?root=x").status_code == 400
    # ファイルが無い（missing）とセッションが無い（not_found）を見分けられる
    missing = c.get("/api/sessions/301/files/read?path=nope.txt")
    assert missing.status_code == 404 and missing.get_json()["code"] == "missing"
    assert c.get("/api/sessions/999/files").get_json()["code"] == "not_found"
    assert c.get("/api/sessions/301/files?path=..").status_code == 403
    assert (
        c.get("/api/sessions/301/files/read?path=C:/Windows/win.ini").status_code == 400
    )
    assert c.get("/api/sessions/999/files").status_code == 404
    res = c.post("/api/sessions/301/files/save", data="x", content_type="text/plain")
    assert res.status_code == 400


def test_rest_create_and_raw(client, root):
    c, _ = client
    res = c.post(
        "/api/sessions/301/files/create",
        json={"path": "n.txt", "kind": "file", "text": "a"},
    )
    assert (
        res.status_code == 200 and (root / "n.txt").read_text(encoding="utf-8") == "a"
    )
    res = c.post(
        "/api/sessions/301/files/create",
        json={"path": "n.txt", "kind": "file", "text": "b"},
    )
    assert res.status_code == 409 and res.get_json()["code"] == "exists"
    assert (root / "n.txt").read_text(encoding="utf-8") == "a"
    (root / "p.png").write_bytes(b"\x89PNG\r\n\x1a\n1234")
    res = c.get("/api/sessions/301/files/raw?path=p.png")
    assert res.status_code == 200 and res.mimetype == "image/png"
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in res.headers["Content-Security-Policy"]
    res.close()
    (root / "s.svg").write_text("<svg/>", encoding="utf-8")
    assert c.get("/api/sessions/301/files/raw?path=s.svg").status_code == 415


def test_rest_cross_origin_post_is_refused(client, root):
    c, _ = client
    (root / "a.txt").write_text("x", encoding="utf-8")
    res = c.post(
        "/api/sessions/301/files/create",
        json={"path": "evil.txt", "kind": "file"},
        headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert res.status_code == 403 and res.get_json()["code"] == "cross_origin"
    assert not (root / "evil.txt").exists()


def test_pages(client):
    c, _ = client
    page = c.get("/files/301")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "/api/sessions/${PID}/send" in html and "keep_newlines: true" in html
    assert "/files/" in c.get("/chat/301").get_data(as_text=True)


# --- 評価1周目の直し ------------------------------------------------------------


@pytest.mark.parametrize("name", ["run.ps1", "m.psm1", "d.psd1"])
@pytest.mark.parametrize("raw", [b"", b"Write-Host 1\r\n"])
def test_ascii_ps1_gets_bom_only_when_non_ascii_added(root, backups, name, raw):
    """ASCII だけ（空を含む）の .ps1 は BOM 付き UTF-8 とみなす。ASCII のままならバイトはそのまま（動作 中1）。"""
    p = root / name
    p.write_bytes(raw)
    opened = filer.read_file(str(root), name)
    assert opened["encoding"] == "utf-8-sig" and opened["ascii_only"]
    assert opened["newline"] == "crlf"
    # 触らずに保存 → 書かない（BOM を足さない）
    same = filer.save_file(str(root), name, opened["text"], opened["sha256"], backups)
    assert same["unchanged"] and p.read_bytes() == raw
    # 英数字だけを足す → BOM なしのまま
    ascii_saved = filer.save_file(
        str(root), name, opened["text"] + "Write-Host 2\n", opened["sha256"], backups
    )
    assert not p.read_bytes().startswith(b"\xef\xbb\xbf")
    # 日本語を足す → BOM が付く（Windows PowerShell 5.1 が壊れて読まない）
    filer.save_file(
        str(root),
        name,
        ascii_saved["text"] + "# 日本語\n",
        ascii_saved["sha256"],
        backups,
    )
    data = p.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf") and "# 日本語\r\n".encode("utf-8") in data


@pytest.mark.parametrize("name", ["run.bat", "x.CMD"])
def test_ascii_bat_is_cp932(root, backups, name):
    p = root / name
    p.write_bytes(b"@echo off\r\n")
    opened = filer.read_file(str(root), name)
    assert opened["encoding"] == "cp932" and opened["ascii_only"]
    filer.save_file(
        str(root), name, opened["text"] + "echo 日本語\n", opened["sha256"], backups
    )
    assert p.read_bytes() == "@echo off\r\necho 日本語\r\n".encode("cp932")


def test_ascii_plain_stays_utf8(root, backups):
    p = root / "a.txt"
    p.write_bytes(b"abc\n")
    opened = filer.read_file(str(root), "a.txt")
    assert opened["encoding"] == "utf-8" and opened["ascii_only"]
    filer.save_file(str(root), "a.txt", "abc\n日本\n", opened["sha256"], backups)
    assert p.read_bytes() == "abc\n日本\n".encode("utf-8")


def test_new_bat_defaults_to_cp932(root):
    filer.create(str(root), "n.bat", "file", text="echo 日本\n")
    assert (root / "n.bat").read_bytes() == "echo 日本\r\n".encode("cp932")
    assert filer.default_format("x.ps1") == ("utf-8-sig", "crlf")


def test_root_ids_and_no_cwd(client, root, tmp_path):
    """根は id で指す。作業フォルダが分からないとき、追加の根は「作業フォルダ」に繰り上がらない（動作 中2）。"""
    c, extra = client
    c.session_row["cwd"] = ""
    body = c.get("/api/sessions/301/files").get_json()
    assert [r["kind"] for r in body["roots"]] == ["extra"]
    assert (
        body["roots"][0]["label"] == "extra"
        and body["roots"][0]["label"] != "作業フォルダ"
    )
    # 省いたときは最初の追加の根を開く（id は追加の根のもの）
    assert body["root"] == filer.root_id(str(extra))
    assert [e["name"] for e in body["entries"]] == ["e.txt"]
    # 前の作業フォルダの id は、もう指せない
    res = c.get(f"/api/sessions/301/files?root={filer.root_id(str(root))}")
    assert res.status_code == 404 and res.get_json()["code"] == "bad_root"


def test_root_id_is_stable_and_case_insensitive(tmp_path):
    a = filer.root_id(str(tmp_path))
    assert (
        a == filer.root_id(str(tmp_path).upper()) == filer.root_id(str(tmp_path) + "\\")
    )
    assert len(a) == 12


def test_no_roots_at_all(client, app_module, monkeypatch):
    c, _ = client
    c.session_row["cwd"] = ""
    monkeypatch.setattr(app_module, "load_settings", lambda: {})
    res = c.get("/api/sessions/301/files")
    assert res.status_code == 404 and res.get_json()["code"] == "no_root"


def test_unexpected_error_hides_details(client, monkeypatch):
    """予期しない例外は一般の文だけ返す（パスや例外の文は出さない・動作 低1）。"""
    c, _ = client

    def boom(*a, **k):
        raise RuntimeError(r"C:\secret\path leaked")

    monkeypatch.setattr(filer, "list_dir", boom)
    res = c.get("/api/sessions/301/files")
    body = res.get_json()
    assert res.status_code == 500 and body["code"] == "error"
    assert "secret" not in body["error"] and "RuntimeError" not in body["error"]


def test_lone_surrogates_are_400(client, root):
    c, _ = client
    (root / "a.txt").write_bytes(b"x")
    opened = c.get("/api/sessions/301/files/read?path=a.txt").get_json()
    res = c.post(
        "/api/sessions/301/files/save",
        data='{"path": "a.txt", "text": "ok\\ud800", "sha256": "%s"}'
        % opened["sha256"],
        content_type="application/json",
    )
    assert res.status_code == 400 and res.get_json()["code"] == "encode_failed"
    assert res.get_json()["line"] == 1
    assert (root / "a.txt").read_bytes() == b"x"
    res = c.post(
        "/api/sessions/301/files/create",
        data='{"path": "a\\ud800.txt", "kind": "file"}',
        content_type="application/json",
    )
    assert res.status_code == 400 and res.get_json()["code"] == "bad_path"


def test_image_path_oserror_is_filer_error(root, monkeypatch):
    (root / "p.png").write_bytes(b"\x89PNG\r\n\x1a\n1234")

    def boom(*a, **k):
        raise OSError(5, "locked")

    monkeypatch.setattr(filer.os.path, "getsize", boom)
    with pytest.raises(filer.FilerError) as e:
        filer.image_path(str(root), "p.png")
    assert e.value.code == "failed"


@pytest.mark.parametrize("rel", ["a.", "a ", "dir./x", "a\u3000"])
def test_trailing_dot_or_space_in_parts(root, rel):
    """末尾の点・空白は Windows が落として別の名前で同じものを指せるので断る（動作 低3）。"""
    (root / "a").write_text("x", encoding="utf-8")
    with pytest.raises(filer.FilerError) as e:
        filer.resolve(str(root), rel)
    assert e.value.code == "bad_path"


@pytest.mark.parametrize("name", ["CONIN$", "conout$.txt", "x\u3000", "\u3000x"])
def test_more_bad_names(root, name):
    with pytest.raises(filer.FilerError):
        filer.create(str(root), name, "file")
    assert os.listdir(root) == []


def test_hardlink_is_not_saved(root, backups):
    """ハードリンクは置き換えると切れるので保存しない（動作 低4）。"""
    p = root / "a.txt"
    p.write_bytes(b"one")
    os.link(p, root / "b.txt")
    opened = filer.read_file(str(root), "a.txt")
    with pytest.raises(filer.FilerError) as e:
        filer.save_file(str(root), "a.txt", "two", opened["sha256"], backups)
    assert e.value.code == "hardlink" and "ハードリンク" in str(e.value)
    assert (root / "b.txt").read_bytes() == b"one" and p.read_bytes() == b"one"


def test_messages_for_nul_and_folder(root, backups):
    """NUL の文言と、開いた後にフォルダへ置き換わったものへの保存の文言（動作 低6）。"""
    assert "NUL" in filer.detect_text(b"a\x00")["reason"]
    p = root / "x.txt"
    p.write_bytes(b"x")
    opened = filer.read_file(str(root), "x.txt")
    os.remove(p)
    os.mkdir(p)
    with pytest.raises(filer.FilerError) as e:
        filer.save_file(str(root), "x.txt", "y", opened["sha256"], backups)
    assert e.value.code == "is_dir" and e.value.status == 409
    assert "権限" not in str(e.value) and "フォルダ" in str(e.value)


def test_no_store_headers(client, root):
    """ファイルの中身とメモはブラウザに残さない（動作 低7）。"""
    c, _ = client
    (root / "a.txt").write_bytes(b"x")
    for url in (
        "/api/sessions/301/files",
        "/api/sessions/301/files/read?path=a.txt",
        "/api/sessions/301/notes",
        "/api/sessions/301/files/read?path=nope",
    ):
        assert c.get(url).headers.get("Cache-Control") == "no-store", url


def test_exists_returns_actual_name(root):
    """同じ名前（大小違い）があれば、実在の名前を返す（見た目 L9）。"""
    (root / "Readme.md").write_text("x", encoding="utf-8")
    with pytest.raises(filer.FilerError) as e:
        filer.create(str(root), "README.MD", "file")
    assert e.value.body()["existing"] == "Readme.md" and "Readme.md" in str(e.value)


def test_page_has_draft_and_leave_guards(client):
    """画面: 書きかけの控え（localStorage）・離れる前の確かめ・保存中の印（見た目 高2・中1）。"""
    c, _ = client
    html = c.get("/files/301").get_data(as_text=True)
    assert "cwaFileDraft:" in html and "cwaMemoDraft:" in html
    assert 'data-leave="1"' in html and "savingFile" in html and "savingMemo" in html
    # 保存の応答で欄を書き換えない（見た目 高1）
    assert "openedText = sent" in html
    chat = c.get("/chat/301").get_data(as_text=True)
    assert "入力欄に書きかけがあります" in chat


def test_page_low_fixes(client):
    """画面の低の直し（見た目 L1〜L13）が入っていること（文字列で確かめる・動きは評価役が画面で見る）。"""
    c, _ = client
    html = c.get("/files/301").get_data(as_text=True)
    assert "saveBtn.disabled = !!data.readonly" in html  # L2
    assert 'aria-pressed="true"' in html and "syncWrapButton" in html  # L3
    assert "開いています…" in html and "openingPath" in html  # L4
    assert "一覧から開き直してください" in html  # L5
    assert "direction: rtl" in html and "<bdi>" in html  # L6
    assert "textarea, select, input { font-size: 16px; }" in html  # L7
    assert "viewTheirs()" in html and "読み取り専用で並べて見る" in html  # L11
    assert "memoFocusedAtPress" in html  # L12
    assert '[...document.getElementById("memo").value].length' in html  # L13


def test_page_save_as_reloads_list(client):
    """別名で保存の後、閉じて戻った一覧に新しいファイルが並ぶよう読み直してから開く。"""
    c, _ = client
    html = c.get("/files/301").get_data(as_text=True)
    body = html[html.index("async function saveAs()") :]
    body = body[: body.index("// --- メモ")]
    assert body.index("await loadList();") < body.index("await openFile(data.path);")


# --- 評価2周目の直し ------------------------------------------------------------


def test_page_second_round(client):
    """画面の2周目の直し（文字列で確かめる・動きは評価役が画面で見る）。"""
    c, _ = client
    html = c.get("/files/301").get_data(as_text=True)
    # M1: 衝突の帯は短い字の1段・たためる・相手の版は 35%・編集欄は 150px 以上
    assert ">読み直す</button>" in html and ">別名で保存</button>" in html
    assert ">相手の版</button>" in html and "foldConflict" in html
    assert "max-height:35%" in html and "#editor { min-height: 150px; }" in html
    # M2: 控えの鍵に PID を入れない・14日で掃除・残せなければ帯で1度
    assert "`${DRAFT_PREFIX}${root}:${d.path}`" in html
    assert "`${MEMO_DRAFT_PREFIX}${memo.key" in html
    assert "${PID}:${root}" not in html and "sweepDrafts()" in html
    assert "14 * 24 * 3600 * 1000" in html and "draftWarned" in html
    # M3: メモの読み込みは1本だけ
    assert "memoLoading" in html and "keepTyped" in html
    # M4: gone では読み直す・相手の版を隠す
    assert 'const gone = code === "gone"' in html
    # 低: pagehide・visibilitychange・pageshow・Enter で開く・画像の onerror・読み取り専用の Ctrl+S
    for needle in (
        '"pagehide"',
        '"visibilitychange"',
        '"pageshow"',
        'tabindex="0"',
        '"error"',
        "opened.readonly) showToast",
    ):
        assert needle in html, needle
    chat = c.get("/chat/301").get_data(as_text=True)
    assert "min-height:36px" in chat


def test_raw_refusals_are_no_store(client, root):
    c, _ = client
    (root / "s.svg").write_text("<svg/>", encoding="utf-8")
    for url, status in (
        ("/api/sessions/301/files/raw?path=s.svg", 415),
        ("/api/sessions/301/files/raw?path=nope.png", 404),
        ("/api/sessions/301/files/raw?path=..", 403),
        ("/api/sessions/999/files/raw?path=a.png", 404),
    ):
        res = c.get(url)
        assert res.status_code == status, url
        assert res.headers.get("Cache-Control") == "no-store", url


def test_path_is_rebuilt_from_real_case(root, backups):
    """応答のパスは実体の大小で返し、控えの組も実体のパスでそろう（評価2周目 低）。"""
    (root / "Sub").mkdir()
    (root / "Sub" / "Note.TXT").write_bytes(b"a")
    opened = filer.read_file(str(root), "sub/note.txt")
    assert opened["path"] == "Sub/Note.TXT"
    assert filer.list_dir(str(root), "SUB")["path"] == "Sub"
    first = filer.save_file(str(root), "sub/NOTE.txt", "b", opened["sha256"], backups)
    filer.save_file(str(root), "Sub/Note.TXT", "c", first["sha256"], backups)
    # 指し方が違っても同じ組（1つのフォルダ）に2版
    groups = os.listdir(filer.backup_dir_for(backups, os.path.realpath(root)))
    assert len(groups) == 1
    assert len(filer.list_backups(backups, str(root), "Sub/Note.TXT")) == 2
