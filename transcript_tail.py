# -*- coding: utf-8 -*-
"""会話の末尾（人の発言と応答の文だけ）を会話記録から読む（2026-11-01・伝言 49cc8aa92134 の (a)）。

スマホから「いま何をしていて、どこで止まったか」を読むため。Claude に要約させるとトークンが
かかるので、会話記録（jsonl）の末尾を読んで文の部分だけを抜く（道具の呼び出しと結果・考えの部分・
サブエージェントの記録は抜かない。道具は名前だけ1行で残す）。
本文には秘密が入りうるので、送った履歴と同じ形で伏せる（send_history.mask_secrets）。

1行の分類（classify）と、会話の画面（/chat/<pid>・chat_feed.py）に出す表示用の項目への変換
（record_items）もここに置く（2026-11-15）。末尾の口（read_tail）も同じ分類を使う。
"""

import json
import re

import send_history

# 末尾から読む長さ（バイト）
TAIL_BYTES = 768 * 1024
# 返す件数の既定と上限
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
# 1件の文の上限（字）
MAX_CHARS = 3000

# 会話の画面の項目の上限（字）。応答の文・道具の結果・道具の入力の要約・コマンドの出力
CHAT_TEXT_MAX = 20000
TOOL_RESULT_MAX = 2000
TOOL_INPUT_MAX = 300
COMMAND_OUTPUT_MAX = 500

# 置き換えの文
NOTIFICATION_TEXT = "（サブエージェント・裏の仕事の完了通知）"
RATE_LIMIT_TEXT = "（枠切れで応答できませんでした）"
COMPACT_TEXT = "（ここまでの会話を要約して続けています）"

# 分類の種類
KIND_TEXT = "text"
KIND_NOTIFICATION = "notification"
KIND_COMMAND = "command"
KIND_COMPACT = "compact"
KIND_NO_TEXT = "no_text"

_COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_COMMAND_STDOUT_RE = re.compile(
    r"<local-command-(?:stdout|stderr)>(.*?)</local-command-(?:stdout|stderr)>", re.S
)
_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.S)


def _text_of(content):
    """content（文字列か、type 付きの塊の並び）から (文, 道具の名前の並び) を取る。"""
    if isinstance(content, str):
        return content, []
    texts, tools = [], []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif kind == "tool_use":
            tools.append(str(part.get("name") or "?"))
    return "\n".join(texts), tools


def _is_command_echo(text):
    # /clear などローカルのコマンドの記録（会話の中身ではない）
    head = text.lstrip()[:40]
    return head.startswith(("<command-name>", "<local-command-", "<command-message>"))


def _clip(text, limit=MAX_CHARS):
    text = send_history.mask_secrets(str(text).strip())
    if len(text) > limit:
        return text[:limit] + "…（以下略）"
    return text


def classify(record):
    """会話記録の1行を分類する。会話に出さない行（サイドチェーン・isMeta・user/assistant 以外）は None。

    Returns:
        dict: role（user / assistant）/ kind（text・notification・command・compact・no_text）/
        at（時刻の文字列）/ uuid / msg_id（応答の message.id）/ text（置き換え済みの文・伏せる前）/
        tools（道具の名前）/ parts（content の塊の並び）/ error（応答の失敗の種類）
    """
    if not isinstance(record, dict) or record.get("isSidechain"):
        return None
    role = record.get("type")
    if role not in ("user", "assistant") or record.get("isMeta"):
        return None
    message = record.get("message") or {}
    if not isinstance(message, dict):
        message = {}
    content = message.get("content")
    text, tools = _text_of(content)
    view = {
        "role": role,
        "kind": KIND_TEXT,
        "at": str(record.get("timestamp") or ""),
        "uuid": record.get("uuid"),
        "msg_id": message.get("id"),
        "text": text,
        "tools": tools,
        "parts": content if isinstance(content, list) else [],
        "error": record.get("error") if role == "assistant" else None,
    }
    if record.get("isCompactSummary"):
        view["kind"] = KIND_COMPACT
        return view
    if role == "user":
        if not text.strip():
            # 道具の結果だけの記録
            view["kind"] = KIND_NO_TEXT
        elif _is_command_echo(text):
            view["kind"] = KIND_COMMAND
        else:
            origin = record.get("origin")
            if isinstance(origin, dict) and origin.get("kind") == "task-notification":
                # サブエージェント・裏の仕事の完了通知（XML のままでは読めない）は1行にする
                view["kind"] = KIND_NOTIFICATION
                view["raw"] = text
                view["text"] = NOTIFICATION_TEXT
        return view
    if record.get("error") == "rate_limit":
        # 本文は英語の定型（You've hit your session limit · resets …）なので置き換える
        view["text"] = RATE_LIMIT_TEXT
    elif record.get("error"):
        view["text"] = text or f"（応答の失敗: {record.get('error')}）"
    return view


def read_tail(path, limit=DEFAULT_LIMIT):
    """会話記録の末尾から、新しいものを最後にした最大 limit 件の並びを返す。

    1件は {"role": "user" | "assistant", "at": 時刻の文字列, "text": 文, "tools": [道具の名前]}。
    道具だけの応答（文が無い）は、続く同じ側の応答とまとめて道具の名前だけを持つ。
    読めなければ OSError（呼び手が 404 等にする）。
    """
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        data = f.read()
    lines = data.splitlines()
    if size > TAIL_BYTES and lines:
        # 途中から読んだ最初の行は切れているので捨てる
        lines = lines[1:]
    items = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        view = classify(record)
        if view is None or view["kind"] not in (KIND_TEXT, KIND_NOTIFICATION):
            # compact の要約・道具の結果だけの記録・コマンドの記録は出さない
            continue
        role, text, tools, at = view["role"], view["text"], view["tools"], view["at"]
        if not text.strip() and not tools:
            continue
        if items and items[-1]["role"] == role == "assistant" and not items[-1]["text"]:
            # 道具だけの応答が続くときは1件にまとめる
            items[-1]["tools"].extend(tools)
            if text.strip():
                items[-1]["text"] = _clip(text)
            items[-1]["at"] = at
            continue
        items.append(
            {
                "role": role,
                "at": at,
                "text": _clip(text) if text.strip() else "",
                "tools": tools,
            }
        )
    for item in items:
        # 道具の名前は多すぎると読めないので、数をまとめる
        if len(item["tools"]) > 8:
            item["tools"] = item["tools"][:8] + [f"ほか {len(item['tools']) - 8} 件"]
    return items[-limit:]


# --- 会話の画面の項目（chat_feed.py が使う） ----------------------------------


def tool_input_summary(name, value):
    """道具の入力の要約（コマンド・対象のパス・URL など。伏せて上限まで）。"""
    if not isinstance(value, dict):
        return _clip(value or "", TOOL_INPUT_MAX) if value else ""
    keys = (
        "command",
        "file_path",
        "notebook_path",
        "path",
        "pattern",
        "url",
        "query",
        "description",
        "prompt",
        "skill",
    )
    parts = []
    for key in keys:
        got = value.get(key)
        if isinstance(got, str) and got.strip():
            parts.append(got.strip())
            if key in ("command", "file_path", "notebook_path", "url"):
                break
        if len(parts) >= 2:
            break
    if not parts:
        try:
            parts = [json.dumps(value, ensure_ascii=False)]
        except (TypeError, ValueError):
            parts = [str(value)]
    return _clip("  ".join(parts), TOOL_INPUT_MAX)


def _result_text(content):
    """tool_result の content（文字列か塊の並び）から文を取る（画像は印だけ）。"""
    if isinstance(content, str):
        return content
    texts = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif part.get("type") == "image":
            texts.append("（画像）")
    return "\n".join(texts)


def _command_notice(text):
    """コマンドの記録（/clear・/compact・コマンドの出力）を1行の知らせにする。出さないものは None。"""
    name = _COMMAND_NAME_RE.search(text)
    if name:
        args = _COMMAND_ARGS_RE.search(text)
        line = name.group(1).strip()
        if args and args.group(1).strip():
            line += " " + args.group(1).strip()
        return "コマンド: " + _clip(line, TOOL_INPUT_MAX)
    out = _COMMAND_STDOUT_RE.search(text)
    if out and out.group(1).strip():
        return "コマンドの出力: " + _clip(out.group(1), COMMAND_OUTPUT_MAX)
    return None


def record_items(record):
    """会話記録の1行を、会話の画面に出す項目の並びにする（出さない行は空の並び）。

    項目（dict）の kind:
        user（人・自動の文）/ assistant（応答の文・msg_id でまとめる）/
        tool_use（name・tool_use_id・summary）/ tool_result（tool_use_id・text・is_error）/
        notice（完了通知・コマンド・要約・枠切れ・応答の失敗）。
    考え（thinking）は出さない。文は send_history.mask_secrets で伏せ、種類ごとの上限で切る。
    どの項目にも at（時刻の文字列）と uuid を付ける。
    """
    view = classify(record)
    if view is None:
        return []
    base = {"at": view["at"], "uuid": view["uuid"]}
    kind = view["kind"]
    if kind == KIND_COMPACT:
        return [dict(base, kind="notice", text=COMPACT_TEXT)]
    items = []
    if view["role"] == "user":
        if kind == KIND_TEXT:
            items.append(
                dict(base, kind="user", text=_clip(view["text"], CHAT_TEXT_MAX))
            )
        elif kind == KIND_NOTIFICATION:
            summary = _SUMMARY_RE.search(view.get("raw") or "")
            text = NOTIFICATION_TEXT
            if summary and summary.group(1).strip():
                text += " " + _clip(summary.group(1), TOOL_INPUT_MAX)
            items.append(dict(base, kind="notice", text=text))
        elif kind == KIND_COMMAND:
            notice = _command_notice(view["text"])
            if notice:
                items.append(dict(base, kind="notice", text=notice))
        for part in view["parts"]:
            if isinstance(part, dict) and part.get("type") == "tool_result":
                items.append(
                    dict(
                        base,
                        kind="tool_result",
                        tool_use_id=part.get("tool_use_id"),
                        text=_clip(_result_text(part.get("content")), TOOL_RESULT_MAX),
                        is_error=bool(part.get("is_error")),
                    )
                )
        return items
    # 応答
    msg_id = view["msg_id"]
    if view["error"]:
        if view["error"] == "rate_limit" or not view["text"].strip():
            return [dict(base, kind="notice", text=view["text"], msg_id=msg_id)]
    parts = view["parts"]
    if not parts and isinstance((record.get("message") or {}).get("content"), str):
        parts = [{"type": "text", "text": record["message"]["content"]}]
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            if part["text"].strip():
                items.append(
                    dict(
                        base,
                        kind="assistant",
                        msg_id=msg_id,
                        text=_clip(part["text"], CHAT_TEXT_MAX),
                    )
                )
        elif part.get("type") == "tool_use":
            name = str(part.get("name") or "?")
            items.append(
                dict(
                    base,
                    kind="tool_use",
                    msg_id=msg_id,
                    name=name,
                    tool_use_id=part.get("id"),
                    summary=tool_input_summary(name, part.get("input")),
                )
            )
    return items
