# -*- coding: utf-8 -*-
"""ファイラー: セッションの作業フォルダ（根）の中を一覧し、文字のファイルを開いて書き換える（2026-11-15）。

ユーザー（原文）「公式のファイラー機能はしょぼくて出ないフォルダとかあるし、何も書けないし、
セッションごとのメモ帳機能とかないのがだめ」。3.1節⑭。

守ること:
*   根の外へは出さない。パスは根からの相対（``/`` 区切り）で受け、``..``・絶対パス・ドライブ・
    ``:``（代替データストリーム）を断り、さらに実体（リンク・ジャンクションをたどった先）が根の内側かを確かめる。
*   消さない・改名しない（このアプリでは消さない方針）。新規作成は既にあれば断る。
*   保存は開いたときの sha256 と今の中身が同じときだけ（違えば ConflictError＝409）。
    保存の前に前の版を控え（アプリの保存場所）へ写し、同じフォルダの一時ファイルへ書いてから置き換える。
*   文字コード（UTF-8 の BOM の有無・cp932）と改行（CRLF / LF）を開いたときと同じに戻す
    （.ps1 は BOM が消えると Windows PowerShell 5.1 が壊れて読むため）。
"""

import ctypes
import hashlib
import os
import re
import stat as stat_mod
import threading
import time
import uuid

# 一覧で返す件数の上限（超えた分は omitted に数だけ返す）
LIST_LIMIT = 2000
# 編集できる大きさの上限（バイト）
EDIT_MAX_BYTES = 2 * 1024 * 1024
# 画像として出す大きさの上限（バイト）
IMAGE_MAX_BYTES = 20 * 1024 * 1024
# 控えの数の上限（1つのファイルごと・1つの根ごと）
BACKUPS_PER_FILE = 20
BACKUPS_PER_ROOT = 500

# 画像として出す拡張子と、その種類（svg は文字のファイルとして扱う＝ここに入れない）
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
# 画像の先頭の印（拡張子と中身が違うものは画像として出さない）
_IMAGE_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}

# 書ける文字コード（開いたときに判定した名前と同じ）
ENCODINGS = ("utf-8", "utf-8-sig", "cp932")
NEWLINES = {"crlf": "\r\n", "lf": "\n"}

# 新しく作るファイルの既定（.ps1 は BOM 付き・CRLF、.bat・.cmd は CRLF）
_CRLF_EXTS = (".bat", ".cmd", ".ps1", ".psm1", ".psd1")
_BOM_EXTS = (".ps1", ".psm1", ".psd1")

# Windows のファイルの属性
_ATTR_READONLY = 0x1
_ATTR_HIDDEN = 0x2
_ATTR_SYSTEM = 0x4
_ATTR_REPARSE = 0x400
# 置き換えると落ちるので付け直す属性
_KEEP_ATTRS = _ATTR_HIDDEN | _ATTR_SYSTEM | 0x2000  # 0x2000 = NOT_CONTENT_INDEXED

# 名前に使えない字（Windows）と予約された名前
_BAD_NAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED_NAMES = re.compile(
    r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(\..*)?$", re.I
)
# 名前の末尾に置けない字（Windows は末尾の点・空白を黙って落とす。全角の空白も紛らわしいので断る）
_BAD_TAIL = (".", " ", "　")
# 対の無いサロゲート（JSON の \ud800 等。ファイル名・文字として書けない）
_SURROGATE = re.compile(r"[\ud800-\udfff]")

# 保存（確かめてから置き換えるまで）をこのアプリの中で1つずつにする鍵
_save_lock = threading.Lock()


class FilerError(Exception):
    """ファイラーの断り。code は画面が見分ける短い名前、status は HTTP の状態コード。"""

    def __init__(self, message, code="failed", status=400, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra

    def body(self):
        """応答の JSON（ok は False）。"""
        out = {"ok": False, "error": str(self), "code": self.code}
        out.update(self.extra)
        return out


def _norm(path):
    return os.path.normcase(os.path.abspath(path))


def root_id(path):
    """根の変わらない id（正規化したパスの sha1 の先頭12桁）。画面は根をこれで指す。"""
    return hashlib.sha1(_norm(path).encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _inside(root_real, target_real):
    """target_real が root_real そのものか、その下か（大文字・小文字は Windows の流儀で比べる）。"""
    root_n, target_n = _norm(root_real), _norm(target_real)
    try:
        return os.path.commonpath([root_n, target_n]) == root_n
    except ValueError:
        # ドライブが違う
        return False


def split_rel(rel):
    """根からの相対パスを部品に分ける（空・"." は根）。断るものは FilerError。"""
    if rel is None:
        rel = ""
    if not isinstance(rel, str):
        raise FilerError("path は文字列で指定してください", "bad_path")
    if "\x00" in rel:
        raise FilerError("パスに使えない字（NUL）が入っています", "bad_path")
    if _SURROGATE.search(rel):
        raise FilerError(
            "パスに使えない字（対の無いサロゲート）が入っています", "bad_path"
        )
    text = rel.replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise FilerError(
            "絶対パスは使えません。作業フォルダからの相対パスで指定してください",
            "bad_path",
        )
    parts = [p for p in text.split("/") if p not in ("", ".")]
    for part in parts:
        if part == "..":
            raise FilerError(
                "「..」で作業フォルダの外へは出られません", "outside", status=403
            )
        if ":" in part:
            raise FilerError(f"名前に「:」は使えません（{part}）", "bad_path")
        if part.endswith(_BAD_TAIL):
            # Windows は「a.txt.」を「a.txt」として開く＝別の名前で同じものを指せてしまう
            raise FilerError(
                f"名前の末尾の「.」・空白は使えません（{part}）", "bad_path"
            )
    return parts


def resolve(root, rel):
    """(根の実体, 対象の実体, 実体から作り直した相対パス) を返す。根の外を指せば FilerError（403 outside）。

    リンク・ジャンクションは実体までたどってから確かめる（無い先は、在るところまでたどる）。
    相対パスは実体から作るので、大小の違う指し方・根の中のリンク越しの指し方でも同じファイルは同じパスになる
    （控えの組・画面の書きかけの鍵がそろう・評価2周目 低）。
    """
    if not root or not os.path.isdir(root):
        raise FilerError(
            "作業フォルダが見つかりません（セッションの作業フォルダが消えたか、読めません）",
            "no_root",
            status=404,
        )
    root_real = os.path.realpath(root)
    parts = split_rel(rel)
    target = os.path.join(root_real, *parts) if parts else root_real
    target_real = os.path.realpath(target)
    if not _inside(root_real, target_real):
        raise FilerError(
            "作業フォルダの外を指すリンク（ジャンクション）の先は開けません",
            "outside",
            status=403,
        )
    real_rel = os.path.relpath(target_real, root_real).replace("\\", "/")
    if real_rel == ".":
        real_rel = ""
    return root_real, target_real, real_rel


def _attrs(st):
    return getattr(st, "st_file_attributes", 0) or 0


def _is_link(entry):
    """リンクかジャンクション（Windows の再解析点）か。"""
    try:
        if entry.is_symlink() or os.path.isjunction(entry.path):
            return True
        return bool(_attrs(entry.stat(follow_symlinks=False)) & _ATTR_REPARSE)
    except OSError:
        return False


def list_dir(root, rel="", limit=LIST_LIMIT):
    """フォルダの中身を返す（隠し・.git・無視されるものも全部）。フォルダが先・名前順。

    応答: ``{"path", "parent", "entries": [{name, type, size, mtime, hidden, link, outside}], "total", "omitted"}``。
    type は dir / file / other。mtime はミリ秒。outside は根の外を指すリンク（開けない）。
    """
    root_real, target, norm_rel = resolve(root, rel)
    if not os.path.exists(target):
        raise FilerError(f"フォルダが見つかりません: {norm_rel or '/'}", "missing", 404)
    if not os.path.isdir(target):
        raise FilerError(f"フォルダではありません: {norm_rel}", "not_dir")
    try:
        with os.scandir(target) as it:
            raw = list(it)
    except PermissionError:
        raise FilerError(
            f"このフォルダは読めません（権限がありません）: {norm_rel or '/'}",
            "forbidden",
            403,
        )
    except OSError as e:
        raise FilerError(
            f"フォルダを読めませんでした: {e.strerror or type(e).__name__}", "failed"
        )

    def is_dir(entry):
        try:
            return entry.is_dir()
        except OSError:
            return False

    keyed = sorted(
        raw, key=lambda e: (0 if is_dir(e) else 1, e.name.casefold(), e.name)
    )
    total = len(keyed)
    limit = max(1, min(int(limit or LIST_LIMIT), LIST_LIMIT))
    entries = []
    for entry in keyed[:limit]:
        item = {
            "name": entry.name,
            "type": "other",
            "size": None,
            "mtime": None,
            "hidden": entry.name.startswith("."),
            "link": False,
            "outside": False,
        }
        try:
            lst = entry.stat(follow_symlinks=False)
            if _attrs(lst) & _ATTR_HIDDEN:
                item["hidden"] = True
            item["link"] = _is_link(entry)
            if item["link"]:
                item["outside"] = not _inside(root_real, os.path.realpath(entry.path))
            st = entry.stat() if item["link"] else lst
            if stat_mod.S_ISDIR(st.st_mode):
                item["type"] = "dir"
            elif stat_mod.S_ISREG(st.st_mode):
                item["type"] = "file"
                item["size"] = st.st_size
            item["mtime"] = int(st.st_mtime * 1000)
        except OSError:
            # 先の無いリンク・読めないもの
            pass
        entries.append(item)
    parent = None
    if norm_rel:
        parent = "/".join(norm_rel.split("/")[:-1])
    return {
        "path": norm_rel,
        "parent": parent,
        "entries": entries,
        "total": total,
        "omitted": max(0, total - len(entries)),
    }


def sha256_of(data):
    return hashlib.sha256(data).hexdigest()


def _default_newline_for(name):
    return "crlf" if name.lower().endswith(_CRLF_EXTS) else "lf"


def _ascii_encoding_for(name):
    """ASCII だけのファイルを、どの文字コードのファイルとみなすか（拡張子で決める）。

    .ps1 等は BOM 付き UTF-8（日本語を足したときに BOM が付くように・Windows PowerShell 5.1 は BOM が無いと cp932 で読む）、
    .bat・.cmd は cp932（cmd.exe は既定でシステムのコードページで読む）、ほかは UTF-8。
    """
    lower = name.lower()
    if lower.endswith(_BOM_EXTS):
        return "utf-8-sig"
    if lower.endswith((".bat", ".cmd")):
        return "cp932"
    return "utf-8"


def detect_text(data, name=""):
    """バイト列を文字として読めるか判定する。

    返り値: 読めれば ``{"text", "encoding", "newline", "newline_mixed", "ascii_only"}``、読めなければ ``{"reason"}``。
    encoding は utf-8 / utf-8-sig（BOM 付き）/ cp932。newline は crlf / lf（改行が無ければ拡張子の既定）。
    ascii_only は BOM なしで ASCII だけ（空を含む）のとき真で、encoding は拡張子の流儀（_ascii_encoding_for）。
    保存する文も ASCII だけなら BOM を付けずに書く（触らなければバイトが変わらない・save_bytes）。
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return {"reason": "UTF-16 のファイルは編集できません（表示もしません）"}
    if b"\x00" in data:
        return {
            "reason": "NUL（0 のバイト）を含むため、文字のファイルとして開けません（二進のファイルか、BOM の無い UTF-16 かもしれません）"
        }
    ascii_only = False
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            text = data[3:].decode("utf-8")
        except UnicodeDecodeError:
            return {"reason": "BOM は UTF-8 ですが、中身が UTF-8 として読めません"}
        encoding = "utf-8-sig"
    else:
        try:
            text = data.decode("utf-8")
            encoding = "utf-8"
            if data.isascii():
                ascii_only = True
                encoding = _ascii_encoding_for(name)
        except UnicodeDecodeError:
            try:
                text = data.decode("cp932")
            except UnicodeDecodeError:
                return {
                    "reason": "文字コードを判定できません（UTF-8 でも cp932 でも読めません）"
                }
            if text.encode("cp932") != data:
                # NEC 選定 IBM 拡張文字など、同じ字に符号が2つあるものを含む（保存すると触っていない所の符号が変わる）
                return {
                    "reason": "cp932 の中に、保存すると符号が変わる字（重複する機種依存文字）があるため編集できません"
                }
            encoding = "cp932"
    controls = sum(1 for ch in text if ord(ch) < 0x20 and ch not in "\t\n\r\f\v\x1b")
    if controls > max(8, len(text) // 100):
        return {"reason": "制御文字が多く、文字のファイルではないようです"}
    crlf = text.count("\r\n")
    lone_cr = text.count("\r") - crlf
    lf = text.count("\n") - crlf
    if lone_cr:
        return {
            "reason": "改行が CR だけの行があるため編集できません（保存すると改行が変わります）"
        }
    if crlf and lf:
        newline = "crlf" if crlf >= lf else "lf"
    elif crlf:
        newline = "crlf"
    elif lf:
        newline = "lf"
    else:
        newline = _default_newline_for(name)
    return {
        "text": text.replace("\r\n", "\n"),
        "encoding": encoding,
        "newline": newline,
        "newline_mixed": bool(crlf and lf),
        "ascii_only": ascii_only,
    }


def save_bytes(text, detected):
    """保存する文を、開いたときの判定（detect_text の結果）どおりのバイト列にする。

    ASCII だけのファイル（ascii_only）は、保存する文も ASCII だけなら BOM を付けない（元のバイトのまま）。
    日本語などを足したときだけ、拡張子の流儀の文字コード（.ps1 は BOM 付き UTF-8・.bat は cp932）で書く。
    """
    encoding = detected["encoding"]
    if detected.get("ascii_only") and isinstance(text, str) and text.isascii():
        encoding = "utf-8"
    return encode_text(text, encoding, detected["newline"])


def encode_text(text, encoding, newline):
    """画面の文（改行は何でも）を、指定の文字コードと改行のバイト列にする。書けない字は FilerError。"""
    if encoding not in ENCODINGS:
        raise FilerError(f"使えない文字コードです: {encoding}", "bad_encoding")
    if newline not in NEWLINES:
        raise FilerError(f"使えない改行です: {newline}", "bad_newline")
    if not isinstance(text, str):
        raise FilerError("text は文字列で指定してください", "bad_text")
    body = text.replace("\r\n", "\n").replace("\r", "\n")
    if newline == "crlf":
        body = body.replace("\n", "\r\n")
    try:
        if encoding == "utf-8-sig":
            return b"\xef\xbb\xbf" + body.encode("utf-8")
        return body.encode(encoding)
    except UnicodeEncodeError as e:
        bad = body[e.start : e.end]
        line = body.count("\n", 0, e.start) + 1
        if _SURROGATE.search(bad):
            shown = "対の無いサロゲート"
        else:
            shown = f"「{bad}」"
        raise FilerError(
            f"{line} 行目の{shown}は {encoding} で書けません（その字を消すか、別の字にしてください）",
            "encode_failed",
            line=line,
        )


def _image_type(path, head):
    kind = IMAGE_TYPES.get(os.path.splitext(path)[1].lower())
    if not kind:
        return None
    if not any(head.startswith(m) for m in _IMAGE_MAGIC[kind]):
        return None
    if kind == "image/webp" and head[8:12] != b"WEBP":
        return None
    return kind


def read_file(root, rel):
    """ファイルを開く。

    応答の kind:
    *   ``text``: ``text``・``encoding``・``newline``・``newline_mixed``・``sha256``・``mtime_ns``・``size``
    *   ``image``: ``mime``・``size``（中身は raw の口で取る）
    *   ``unreadable``: ``reason``（大きすぎる・二進・文字コードを判定できない等。編集させない）
    """
    _, target, norm_rel = resolve(root, rel)
    if not norm_rel:
        raise FilerError("ファイルを指定してください", "bad_path")
    if not os.path.exists(target):
        raise FilerError(f"ファイルが見つかりません: {norm_rel}", "missing", 404)
    if os.path.isdir(target):
        raise FilerError(
            f"フォルダです（ファイルではありません）: {norm_rel}", "is_dir"
        )
    try:
        st = os.stat(target)
        base = {
            "ok": True,
            "path": norm_rel,
            "name": os.path.basename(target),
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "mtime": int(st.st_mtime * 1000),
            "readonly": bool(_attrs(st) & _ATTR_READONLY)
            or not (st.st_mode & stat_mod.S_IWRITE),
        }
        with open(target, "rb") as f:
            head = f.read(16)
            image = _image_type(target, head)
            if image:
                if st.st_size > IMAGE_MAX_BYTES:
                    return dict(
                        base,
                        kind="unreadable",
                        reason=f"画像が大きすぎるため出しません（{IMAGE_MAX_BYTES // 1024 // 1024}MB まで）",
                    )
                return dict(base, kind="image", mime=image)
            if st.st_size > EDIT_MAX_BYTES:
                return dict(
                    base,
                    kind="unreadable",
                    reason=f"大きすぎるため開きません（{EDIT_MAX_BYTES // 1024 // 1024}MB まで）",
                )
            data = head + f.read()
    except PermissionError:
        raise FilerError(
            f"このファイルは読めません（権限がありません）: {norm_rel}",
            "forbidden",
            403,
        )
    except OSError as e:
        raise FilerError(
            f"ファイルを読めませんでした: {e.strerror or type(e).__name__}", "failed"
        )
    detected = detect_text(data, target)
    if "reason" in detected:
        return dict(base, kind="unreadable", reason=detected["reason"])
    return dict(base, kind="text", sha256=sha256_of(data), **detected)


def image_path(root, rel):
    """画像の実体のパスと種類（raw の口）。画像でなければ FilerError。"""
    _, target, norm_rel = resolve(root, rel)
    if not os.path.isfile(target):
        raise FilerError(f"ファイルが見つかりません: {norm_rel}", "missing", 404)
    try:
        if os.path.getsize(target) > IMAGE_MAX_BYTES:
            raise FilerError("画像が大きすぎます", "too_large", 413)
        with open(target, "rb") as f:
            kind = _image_type(target, f.read(16))
    except PermissionError:
        raise FilerError("この画像は読めません（権限がありません）", "forbidden", 403)
    except OSError as e:
        raise FilerError(
            f"画像を読めませんでした: {e.strerror or type(e).__name__}", "failed"
        )
    if not kind:
        raise FilerError("画像（png・jpg・gif・webp）ではありません", "not_image", 415)
    return target, kind


# --- 控え -------------------------------------------------------------------


def _slug(text, size=40):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)[-size:].strip("_") or "x"


def backup_dir_for(backup_root, root_real):
    """根ごとの控えのフォルダ（名前は根のパスの末尾と sha1 の先頭）。"""
    key = _norm(root_real)
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return os.path.join(backup_root, f"{_slug(os.path.basename(key))}-{digest}")


def _write_backup(backup_root, root_real, rel, data):
    """前の版を控えへ写し、古い控えを上限まで減らす。写したパスを返す。"""
    root_dir = backup_dir_for(backup_root, root_real)
    file_key = rel.casefold() if os.name == "nt" else rel
    file_dir = os.path.join(
        root_dir,
        f"{_slug(rel.replace('/', '_'), 60)}-{hashlib.sha1(file_key.encode('utf-8')).hexdigest()[:10]}",
    )
    os.makedirs(file_dir, exist_ok=True)
    label = os.path.join(file_dir, "path.txt")
    if not os.path.exists(label):
        with open(label, "w", encoding="utf-8") as f:
            f.write(rel + "\n")
    stamp = (
        time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1e6) % 1_000_000:06d}"
    )
    path = os.path.join(file_dir, f"{stamp}.bak")
    n = 1
    while os.path.exists(path):
        path = os.path.join(file_dir, f"{stamp}-{n}.bak")
        n += 1
    with open(path, "wb") as f:
        f.write(data)
    _prune(file_dir, BACKUPS_PER_FILE)
    _prune_root(root_dir, BACKUPS_PER_ROOT)
    return path


def _prune(file_dir, keep):
    """1つのファイルの控えを新しい keep 個にする（アプリの保存場所の中だけ）。"""
    names = sorted(n for n in os.listdir(file_dir) if n.endswith(".bak"))
    for name in names[:-keep] if len(names) > keep else []:
        try:
            os.remove(os.path.join(file_dir, name))
        except OSError:
            pass


def _prune_root(root_dir, keep):
    """1つの根の控えを全部で新しい keep 個にする。"""
    found = []
    for sub in os.listdir(root_dir):
        sub_dir = os.path.join(root_dir, sub)
        if not os.path.isdir(sub_dir):
            continue
        for name in os.listdir(sub_dir):
            if name.endswith(".bak"):
                found.append((name, os.path.join(sub_dir, name)))
    if len(found) <= keep:
        return
    found.sort()
    for _, path in found[: len(found) - keep]:
        try:
            os.remove(path)
        except OSError:
            pass


def list_backups(backup_root, root, rel):
    """そのファイルの控え（新しい順）。画面の「控え」の案内と試験に使う。"""
    root_real, _, norm_rel = resolve(root, rel)
    root_dir = backup_dir_for(backup_root, root_real)
    if not os.path.isdir(root_dir):
        return []
    out = []
    for sub in os.listdir(root_dir):
        label = os.path.join(root_dir, sub, "path.txt")
        try:
            with open(label, "r", encoding="utf-8") as f:
                stored = f.read().strip()
        except OSError:
            continue
        same = (
            stored.casefold() == norm_rel.casefold()
            if os.name == "nt"
            else stored == norm_rel
        )
        if same:
            out.extend(
                os.path.join(root_dir, sub, n)
                for n in os.listdir(os.path.join(root_dir, sub))
                if n.endswith(".bak")
            )
    return sorted(out, reverse=True)


# --- 書き込み -----------------------------------------------------------------


def _set_attrs(path, attrs):
    if os.name != "nt" or not attrs:
        return
    try:
        current = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if current != 0xFFFFFFFF:
            ctypes.windll.kernel32.SetFileAttributesW(str(path), current | attrs)
    except Exception:
        pass


def _atomic_replace(target, data):
    """同じフォルダの一時ファイルへ書いてから置き換える（隠し属性などは付け直す）。"""
    folder, name = os.path.split(target)
    tmp = os.path.join(folder, f".{name}.cwa-{uuid.uuid4().hex[:8]}.tmp")
    try:
        keep = _attrs(os.stat(target)) & _KEEP_ATTRS
    except OSError:
        keep = 0
    try:
        with open(tmp, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    _set_attrs(target, keep)


def save_file(root, rel, text, sha256, backup_root):
    """開いたときの sha256 と今の中身が同じときだけ保存する。

    文字コードと改行は今のファイルから判定し直したもの（＝開いたときと同じ）で書く。
    中身が変わっていなければ書かない（unchanged）。応答は read_file の text の形に ``backup``（控えのファイル名）を足したもの。
    """
    root_real, target, norm_rel = resolve(root, rel)
    if not norm_rel:
        raise FilerError("ファイルを指定してください", "bad_path")
    if not isinstance(sha256, str) or not sha256:
        raise FilerError("開いたときの sha256 を添えてください", "bad_version")
    if not isinstance(text, str):
        raise FilerError("text は文字列で指定してください", "bad_text")
    with _save_lock:
        if os.path.isdir(target):
            # Windows ではフォルダを open すると PermissionError になり「権限がありません」と誤って出るので先に見る
            raise FilerError(
                "同じ名前のフォルダがあるため保存できません（開いた後にファイルがフォルダに置き換わりました。自分の版は別名で保存できます）",
                "is_dir",
                409,
            )
        try:
            links = os.stat(target).st_nlink
        except OSError:
            links = 1
        if links > 1:
            # 置き換えるとハードリンクが切れ、ほかの名前の側には書いた中身が届かない
            raise FilerError(
                f"このファイルはハードリンク（同じ中身にほかの名前が {links - 1} つ）なので保存しません"
                "（置き換えるとほかの名前の側が古いまま残ります）。PC のエディタで書き換えてください",
                "hardlink",
                409,
            )
        try:
            with open(target, "rb") as f:
                current = f.read(EDIT_MAX_BYTES + 1)
        except FileNotFoundError:
            raise FilerError(
                "開いた後にファイルが消されたか、名前が変わりました（自分の版は別名で保存できます）",
                "gone",
                409,
            )
        except IsADirectoryError:
            raise FilerError("フォルダです（ファイルではありません）", "is_dir", 409)
        except PermissionError:
            raise FilerError(
                "このファイルは読めません（権限がありません）", "forbidden", 403
            )
        if sha256_of(current) != sha256:
            st = os.stat(target)
            raise FilerError(
                "開いた後にファイルが書き換えられました。読み直すか、自分の版を別名で保存してください",
                "conflict",
                409,
                sha256=sha256_of(current),
                mtime_ns=st.st_mtime_ns,
            )
        detected = detect_text(current, target)
        if "reason" in detected:
            raise FilerError(detected["reason"], "not_text", 415)
        data = save_bytes(text, detected)
        if len(data) > EDIT_MAX_BYTES:
            raise FilerError(
                f"保存すると大きすぎます（{EDIT_MAX_BYTES // 1024 // 1024}MB まで）",
                "too_large",
                413,
            )
        if data == current:
            result = read_file(root, norm_rel)
            result.update(unchanged=True, backup=None)
            return result
        try:
            st = os.stat(target)
        except FileNotFoundError:
            raise FilerError(
                "開いた後にファイルが消されたか、名前が変わりました（自分の版は別名で保存できます）",
                "gone",
                409,
            )
        if _attrs(st) & _ATTR_READONLY or not (st.st_mode & stat_mod.S_IWRITE):
            # 控えを書く前に断る（書いてから置き換えで断られると、今と同じ中身の控えが残り、
            # 上限で古い控えが押し出される）。条件は read_file の readonly と同じ
            # （Linux は書けないファイルでも置き換えられてしまうので、画面の表示とそろえて断る）
            raise FilerError(
                "書き込めませんでした（読み取り専用のファイルです。自分の版は別名で保存できます）",
                "forbidden",
                403,
            )
        try:
            backup = _write_backup(backup_root, root_real, norm_rel, current)
        except OSError as e:
            raise FilerError(
                f"前の版の控えを書けなかったので保存しませんでした: {e.strerror or type(e).__name__}",
                "backup_failed",
                500,
            )
        try:
            _atomic_replace(target, data)
        except OSError as e:
            # 書けなかった保存の控え（今と同じ中身）は残さない。消せなくても断りの文を優先する
            try:
                os.remove(backup)
            except OSError:
                pass
            if isinstance(e, PermissionError):
                raise FilerError(
                    "書き込めませんでした（読み取り専用か、ほかのプログラムが開いています）",
                    "forbidden",
                    403,
                )
            raise FilerError(
                f"書き込めませんでした: {e.strerror or type(e).__name__}", "failed", 500
            )
    result = read_file(root, norm_rel)
    # 応答には控えのファイル名だけ（置き場の絶対パスは画面に出さない・評価2周目 低）
    result.update(unchanged=False, backup=os.path.basename(backup))
    return result


def _check_new_name(name):
    if not name or name in (".", ".."):
        raise FilerError("名前を入れてください", "bad_name")
    if _BAD_NAME_CHARS.search(name):
        raise FilerError(
            f'名前に使えない字が入っています（< > : " | ? * と制御文字は使えません）: {name}',
            "bad_name",
        )
    if name.endswith(_BAD_TAIL) or name.startswith((" ", "　")):
        raise FilerError(
            "名前の先頭の空白・末尾の「.」と空白（全角を含む）は使えません", "bad_name"
        )
    if _RESERVED_NAMES.match(name):
        raise FilerError(f"Windows が予約している名前は使えません: {name}", "bad_name")
    if len(name.encode("utf-8")) > 255:
        raise FilerError("名前が長すぎます", "bad_name")


def default_format(name):
    """新しく作るファイルの既定の (文字コード, 改行)。.ps1 等は BOM 付き UTF-8・CRLF、.bat・.cmd は cp932・CRLF。"""
    lower = name.lower()
    return _ascii_encoding_for(lower), _default_newline_for(lower)


def _existing_name(parent, name):
    """親のフォルダにある、大小だけ違う（か同じ）名前の実在の名前。無ければ name。"""
    try:
        for entry in os.listdir(parent):
            if entry.casefold() == name.casefold():
                return entry
    except OSError:
        pass
    return name


def _exists_error(parent, name, norm_rel):
    existing = _existing_name(parent, name)
    shown = (
        f"「{existing}」"
        if existing == name
        else f"「{existing}」（大文字・小文字だけ違う名前は Windows では同じものです）"
    )
    return FilerError(
        f"同じ名前のものが既にあります: {shown}",
        "exists",
        409,
        existing=existing,
        path=norm_rel,
    )


def create(root, rel, kind, text="", encoding=None, newline=None):
    """ファイルかフォルダを新しく作る。既にあれば FilerError（409 exists）。親のフォルダは在ること。

    ファイルは中身（text）を encoding・newline で書く（省けば名前の既定・.ps1 は BOM 付き CRLF）。
    """
    if kind not in ("file", "dir"):
        raise FilerError("kind は file か dir にしてください", "bad_kind")
    parts = split_rel(rel)
    if not parts:
        raise FilerError("作るものの名前を入れてください", "bad_name")
    name = parts[-1]
    _check_new_name(name)
    root_real, target, norm_rel = resolve(root, rel)
    parent = os.path.dirname(target)
    if not os.path.isdir(parent):
        raise FilerError("入れる先のフォルダがありません", "missing", 404)
    if os.path.lexists(target) or os.path.lexists(os.path.join(parent, name)):
        raise _exists_error(parent, name, norm_rel)
    if kind == "dir":
        try:
            os.mkdir(target)
        except FileExistsError:
            raise _exists_error(parent, name, norm_rel)
        except OSError as e:
            raise FilerError(
                f"フォルダを作れませんでした: {e.strerror or type(e).__name__}",
                "failed",
                500,
            )
        return {"ok": True, "path": norm_rel, "kind": "dir"}
    default_enc, default_nl = default_format(name)
    data = encode_text(text or "", encoding or default_enc, newline or default_nl)
    if len(data) > EDIT_MAX_BYTES:
        raise FilerError("大きすぎます（2MB まで）", "too_large", 413)
    try:
        # 既にあれば断る（置き換えない）
        with open(target, "xb") as f:
            f.write(data)
    except FileExistsError:
        raise _exists_error(parent, name, norm_rel)
    except OSError as e:
        raise FilerError(
            f"ファイルを作れませんでした: {e.strerror or type(e).__name__}",
            "failed",
            500,
        )
    result = read_file(root, norm_rel)
    result["created"] = True
    return result
