# -*- coding: utf-8 -*-
"""メモ帳: 作業場ごとに1枚の文字のメモ（2026-11-15・3.1節⑭）。

置き場はアプリの保存場所（``<APP_STATE_DIR>/notes/<id>.json``）で、作業フォルダには書かない。
鍵は作業場の project_key（置き場の外の作業フォルダは ``cwd:<パス>``）。
保存はファイラーと同じく、読んだときの sha256 と今の中身が同じときだけ（違えば NoteConflict＝409）。
"""

import hashlib
import json
import os
import re
import threading
import time
import uuid

# メモの大きさの上限（UTF-8 のバイト数）
NOTE_MAX_BYTES = 1024 * 1024

_lock = threading.Lock()


class NoteError(Exception):
    """メモの断り（code・status は応答に使う）。"""

    def __init__(self, message, code="failed", status=400, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra

    def body(self):
        out = {"ok": False, "error": str(self), "code": self.code}
        out.update(self.extra)
        return out


def note_key(project_key, cwd):
    """メモの鍵。project_key があればそれ、無ければ作業フォルダのパス（大小をそろえる）。"""
    if project_key:
        return project_key
    if not cwd:
        return None
    return "cwd:" + os.path.normcase(os.path.abspath(cwd))


def _path(state_dir, key):
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return os.path.join(state_dir, "notes", f"{digest}.json")


def text_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load(state_dir, key):
    """メモを読む。無ければ空のメモ。応答 ``{"key", "text", "sha256", "updated_at"}``。"""
    if not key:
        raise NoteError(
            "この作業場にはメモの置き場がありません（作業フォルダが分かりません）",
            "no_key",
            404,
        )
    path = _path(state_dir, key)
    text, updated = "", None
    corrupt = False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # 読めても形が違うもの（配列・text が文字でない等）は、次の保存で消えないよう壊れたものと同じく脇へ移す（評価3周目 低2）
        if not (
            isinstance(data, dict)
            and data.get("key") == key
            and isinstance(data.get("text"), str)
        ):
            raise ValueError("unexpected note shape")
        text = data["text"]
        updated = data.get("updated_at")
    except FileNotFoundError:
        pass
    except ValueError:
        # 壊れた JSON（書きかけで落ちた等）は脇へ移して空として読ませる（消さない・評価2周目 低）
        aside = f"{path}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            os.replace(path, aside)
        except OSError:
            raise NoteError(
                "メモのファイルが壊れていて、脇へ移すこともできませんでした（サーバーのログを見てください）",
                "failed",
                500,
            )
        print(f"[Notes] corrupt note moved aside: {aside}", flush=True)
        corrupt = True
    except OSError as e:
        # 置き場のパスは画面に出さない
        raise NoteError(
            f"メモを読めませんでした（{e.strerror or type(e).__name__}）", "failed", 500
        )
    out = {"key": key, "text": text, "sha256": text_sha(text), "updated_at": updated}
    if corrupt:
        out["recovered"] = True
    return out


def save(state_dir, key, text, sha256):
    """読んだときの sha256 と今の中身が同じときだけ書く（原子的に置き換える）。"""
    if not isinstance(text, str):
        raise NoteError("text は文字列で指定してください", "bad_text")
    if not isinstance(sha256, str) or not sha256:
        raise NoteError("読んだときの sha256 を添えてください", "bad_version")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"[\ud800-\udfff]", text):
        # JSON の \ud800 のような対の無いサロゲートは UTF-8 で書けない
        raise NoteError(
            "メモに書けない字（対の無いサロゲート）が入っています。貼り付けた文を確かめてください",
            "bad_text",
        )
    if len(text.encode("utf-8")) > NOTE_MAX_BYTES:
        raise NoteError("メモが大きすぎます（1MB まで）", "too_large", 413)
    with _lock:
        current = load(state_dir, key)
        if current["sha256"] != sha256:
            raise NoteError(
                "開いた後にメモが書き換えられました（別の画面か端末で保存されています）。読み直してください",
                "conflict",
                409,
                current=current,
            )
        if current["text"] == text:
            return dict(current, unchanged=True)
        path = _path(state_dir, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
        updated = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(
                    {"key": key, "text": text, "updated_at": updated},
                    f,
                    ensure_ascii=False,
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            # 置き場のパスは画面に出さない（ログにだけ）
            print(f"[Notes] write failed: {e}", flush=True)
            raise NoteError(
                f"メモを書けませんでした（{e.strerror or type(e).__name__}）",
                "failed",
                500,
            )
    return {
        "key": key,
        "text": text,
        "sha256": text_sha(text),
        "updated_at": updated,
        "unchanged": False,
    }
