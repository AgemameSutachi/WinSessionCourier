# -*- coding: utf-8 -*-
"""会話の画面（/chat/<pid>）のための会話記録の読み方（2026-11-15・ユーザーの要望）。

ユーザー（原文）「本家 claude の WEB アプリみたいなのが欲しい／api・bedrock でも使えるはず」。
案 X: 会話記録（jsonl）を読んで画面に出し、入力は今の送信口（/api/sessions/<pid>/send）で送る。
アプリは会話を持たない（claude の会話記録が正）ので、方式（サブスクリプション・API キー・Bedrock）に依らない。

- 1行 → 表示用の項目は transcript_tail.record_items。ここは「どこから読むか」だけを受け持つ。
- read_page: 末尾（または before の位置）から後ろ向きに、項目が limit 件たまるまで読む（最初の表示と「もっと前を読む」）。
- read_range: 位置 start から、最後の改行まで読む（差分読み。書きかけの最後の行は読まずに次回へ持ち越す）。
- pending_tool_uses: 結果がまだ来ていない tool_use（許可を待っている道具）。
- ChatHub: 画面の購読（Socket.IO の sid → pid）と、pid ごとの読み位置。tick で差分と状態の知らせを作る
  （socketio に依らない＝試験しやすい。送るのは呼び手の chat_feed_loop）。

どの項目にも offset（その行の始まりのバイト位置）を付ける。画面は自分が持っている末尾の位置より前の項目を捨てる
（購読・/clear・再接続の行き違いで同じ項目が二重に届いても、二重に出さない）。
"""

import json
import os
import threading

import send_history
import transcript_tail

# 1回に後ろ向きに読む大きさ
CHUNK_BYTES = 512 * 1024
# 頁の件数の既定と上限
DEFAULT_PAGE = 60
MAX_PAGE = 300
# これより長い行は json として読まない（巨大な道具の結果。項目の代わりに知らせを1つ出す）
MAX_LINE_BYTES = 8 * 1024 * 1024
# 1回の差分読みで読む上限（これより多く増えていたら、残りは次の回へ）
MAX_RANGE_BYTES = 16 * 1024 * 1024
# 頁読みで後ろ向きに読む上限（項目が少ない巨大な記録で読み続けない）
MAX_PAGE_SCAN_BYTES = 64 * 1024 * 1024
# 未解決の tool_use を探すとき、末尾から読む大きさ
PENDING_TAIL_BYTES = 4 * 1024 * 1024
# 裏の仕事の名前を探すとき、末尾から読む大きさ
LABEL_TAIL_BYTES = 8 * 1024 * 1024

# 記録の種類が先頭に書かれる内部の記録（api-request-blob 等）は読まない（session_activity と同じ）
_TYPED_HEAD = b'{"type":"'
_TYPED_KEEP = (b'{"type":"user"', b'{"type":"assistant"')

# 許可を待っているとみなす waitingFor（attention.WAITING_KINDS の permission の組）
PERMISSION_WAITING = ("permission prompt", "sandbox request")


def _line_items(line, offset):
    """1行（改行を除くバイト列）を項目の並びにする。各項目に offset と id を付ける。"""
    if not line.strip():
        return []
    if len(line) > MAX_LINE_BYTES:
        return [
            {
                "kind": "notice",
                "text": f"（大きな記録 {len(line) // 1024} KB を省きました）",
                "at": "",
                "uuid": None,
                "offset": offset,
                "id": f"{offset}:0",
            }
        ]
    if line.startswith(_TYPED_HEAD) and not line.startswith(_TYPED_KEEP):
        return []
    if b'"user"' not in line and b'"assistant"' not in line:
        return []
    try:
        record = json.loads(line)
    except ValueError:
        return []
    items = transcript_tail.record_items(record)
    for index, item in enumerate(items):
        item["offset"] = offset
        item["id"] = f"{offset}:{index}"
    return items


def _complete_end(f, size):
    """[0, size) の最後の改行の後の位置（書きかけの最後の行の前）。改行が無ければ 0。"""
    pos = size
    while pos > 0:
        start = max(0, pos - CHUNK_BYTES)
        f.seek(start)
        buf = f.read(pos - start)
        cut = buf.rfind(b"\n")
        if cut >= 0:
            return start + cut + 1
        pos = start
    return 0


def iter_lines_backward(f, low, high, chunk_bytes=CHUNK_BYTES):
    """[low, high) を後ろから1行ずつ (行の始まりの位置, 行) で返す。high は行の終わり（改行の後）であること。

    low は行の始まり（0 か、行の始まりと分かっている位置）であること。
    """
    carry = b""
    pos = high
    while pos > low:
        start = max(low, pos - chunk_bytes)
        f.seek(start)
        buf = f.read(pos - start) + carry
        pos = start
        lines = buf.split(b"\n")
        if start > low:
            # 塊の頭は行の途中かもしれないので、次（前）の塊とつなぐ
            carry = lines[0]
            lines = lines[1:]
            line_start = start + len(carry) + 1
        else:
            carry = b""
            line_start = start
        # 各行の始まりの位置を前から数える
        starts = []
        cursor = line_start
        for line in lines:
            starts.append(cursor)
            cursor += len(line) + 1
        for line_offset, line in reversed(list(zip(starts, lines))):
            if line_offset >= high:
                continue
            yield line_offset, line.rstrip(b"\r")
    if carry:
        yield low, carry.rstrip(b"\r")


def read_page(path, before=None, limit=DEFAULT_PAGE):
    """会話記録の末尾（または before の位置より前）から、項目を最大 limit 件、古い順で返す。

    行の途中で件数に届いても、その行の項目はすべて入れる（同じ行を2つの頁に分けない）。

    Returns:
        dict: items / start（いちばん古い項目の行の位置＝次の「もっと前」の before）/
        end（読んだ範囲の終わり＝差分読みを始める位置。before を渡したときはその値）/
        has_more（start より前にまだ記録があるか）/ size（ファイルの大きさ）
    Raises:
        OSError: 読めないとき（呼び手が受ける）
    """
    limit = max(1, min(int(limit or DEFAULT_PAGE), MAX_PAGE))
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        end = _complete_end(f, size)
        high = end
        if before is not None:
            high = max(0, min(int(before), end))
        collected = []
        start = high
        scanned = 0
        for line_offset, line in iter_lines_backward(f, 0, high):
            items = _line_items(line, line_offset)
            start = line_offset
            scanned += len(line) + 1
            if items:
                collected[:0] = items
            if len(collected) >= limit or scanned >= MAX_PAGE_SCAN_BYTES:
                break
        else:
            start = 0
    return {
        "items": collected,
        "start": start,
        "end": high if before is not None else end,
        "has_more": start > 0,
        "size": size,
    }


def read_range(path, start, stop=None):
    """位置 start から、最後の改行（stop があれば stop まで）の行を読む。

    書きかけの最後の行（改行の無い行）は読まずに、返す end をその行の前にする（次回へ持ち越す）。
    1回に読むのは MAX_RANGE_BYTES まで（残りは次の回）。

    Returns:
        dict: items / end（次に読み始める位置）/ size / reset（ファイルが start より短い＝書き直された）
    Raises:
        OSError: 読めないとき
    """
    start = max(0, int(start or 0))
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        if size < start:
            return {"items": [], "end": 0, "size": size, "reset": True}
        limit = size if stop is None else max(start, min(int(stop), size))
        limit = min(limit, start + MAX_RANGE_BYTES)
        f.seek(start)
        data = f.read(limit - start)
    cut = data.rfind(b"\n")
    if cut < 0:
        if len(data) >= MAX_RANGE_BYTES:
            # 1行が上限より長い。その行は読まずに飛ばす（知らせを1つ出す）
            return {
                "items": [
                    {
                        "kind": "notice",
                        "text": "（大きな記録を省きました）",
                        "at": "",
                        "uuid": None,
                        "offset": start,
                        "id": f"{start}:0",
                    }
                ],
                "end": _skip_line(path, start),
                "size": size,
                "reset": False,
            }
        return {"items": [], "end": start, "size": size, "reset": False}
    items = []
    cursor = start
    for line in data[: cut + 1].split(b"\n")[:-1]:
        items.extend(_line_items(line.rstrip(b"\r"), cursor))
        cursor += len(line) + 1
    return {"items": items, "end": start + cut + 1, "size": size, "reset": False}


def _skip_line(path, start):
    """start から始まる長い行の次の行の位置（改行が見つからなければ start のまま）。"""
    with open(path, "rb") as f:
        f.seek(start)
        pos = start
        while True:
            buf = f.read(CHUNK_BYTES)
            if not buf:
                return start
            cut = buf.find(b"\n")
            if cut >= 0:
                return pos + cut + 1
            pos += len(buf)


def _tail_records(path, tail_bytes):
    """会話記録の末尾 tail_bytes の行を json として読む（古い順）。切れた最初の行は捨てる。"""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - tail_bytes))
        data = f.read()
    lines = data.split(b"\n")
    if size > tail_bytes and lines:
        lines = lines[1:]
    records = []
    for line in lines:
        if not line.strip() or len(line) > MAX_LINE_BYTES:
            continue
        if line.startswith(_TYPED_HEAD) and not line.startswith(_TYPED_KEEP):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def pending_tool_uses(path, tail_bytes=PENDING_TAIL_BYTES, with_expect=False, cwd=None):
    """結果がまだ会話記録に載っていない tool_use（サイドチェーンは除く）を、古い順で返す。

    許可の確認を出している間、その道具の結果は載らない。並べたうちの最後が、いま許可を待っている
    道具とみなす（claude は道具を順に確かめる）。読めなければ空の並び。

    Returns:
        list[dict]: tool_use_id / name / summary / input（伏せた入力の主な値）/ at
    """
    try:
        records = _tail_records(path, tail_bytes)
    except (OSError, TypeError, ValueError):
        return []
    open_uses = {}
    order = []
    for record in records:
        if record.get("isSidechain"):
            continue
        message = record.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if record.get("type") == "assistant" and part.get("type") == "tool_use":
                tool_id = part.get("id")
                if not tool_id:
                    continue
                name = str(part.get("name") or "?")
                value = part.get("input") if isinstance(part.get("input"), dict) else {}
                open_uses[tool_id] = {
                    "tool_use_id": tool_id,
                    "name": name,
                    "summary": transcript_tail.tool_input_summary(name, value),
                    "input": {
                        **{
                            key: transcript_tail._clip(value[key], 2000)
                            for key in (
                                "command",
                                "file_path",
                                "notebook_path",
                                "path",
                                "url",
                                "pattern",
                                "description",
                            )
                            if isinstance(value.get(key), str)
                        },
                        # 書き換えの中身（Edit の old_string・new_string、Write の content）は先頭の数行
                        **{
                            key: _head_lines(value[key])
                            for key in ("old_string", "new_string", "content")
                            if isinstance(value.get(key), str)
                        },
                    },
                    "at": str(record.get("timestamp") or ""),
                }
                if with_expect:
                    # 送り手だけへ渡す目印（伏せる前の値から作る。画面・応答には出さない）
                    open_uses[tool_id]["expect"] = _expect_from(name, value, cwd)
                order.append(tool_id)
            elif record.get("type") == "user" and part.get("type") == "tool_result":
                open_uses.pop(part.get("tool_use_id"), None)
    return [open_uses[t] for t in order if t in open_uses]


def background_labels(path, task_ids, tail_bytes=LABEL_TAIL_BYTES):
    """走っている裏の仕事の番号に、始めた道具の説明（description か command）を付ける。

    番号は auto_clear.BackgroundWork の見立てのもの（agentId・backgroundTaskId・Monitor の taskId 等）。
    見つからない番号は名前なしで返す。読めなくても番号だけは返す。

    Returns:
        list[dict]: id / name（道具の名前か None）/ label（説明か None）
    """
    wanted = [str(t) for t in task_ids or []]
    found = {}
    if wanted and path:
        try:
            records = _tail_records(path, tail_bytes)
        except (OSError, TypeError, ValueError):
            records = []
        uses = {}
        for record in records:
            message = record.get("message") or {}
            content = message.get("content") if isinstance(message, dict) else None
            for part in content if isinstance(content, list) else []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("id"):
                    uses[part["id"]] = part
                elif part.get("type") == "tool_result":
                    result = record.get("toolUseResult")
                    if not isinstance(result, dict):
                        continue
                    task = (
                        result.get("agentId")
                        or result.get("backgroundTaskId")
                        or result.get("taskId")
                    )
                    if task and str(task) in wanted:
                        use = uses.get(part.get("tool_use_id")) or {}
                        value = use.get("input") if isinstance(use, dict) else {}
                        value = value if isinstance(value, dict) else {}
                        label = value.get("description") or value.get("command")
                        found[str(task)] = {
                            "name": use.get("name"),
                            "label": (
                                transcript_tail._clip(label, 120)
                                if isinstance(label, str)
                                else None
                            ),
                        }
    return [{"id": t, **found.get(t, {"name": None, "label": None})} for t in wanted]


# 書き換えの中身を帯に出す行数と字数の上限
HEAD_LINES = 6
HEAD_CHARS = 600

# 会話の画面から答えない道具（評価1周目 H1・H2）。サブエージェント（Agent・Task）は、確認が出ているのが
# サブエージェントの中の道具かもしれず、画面で見た道具と取り違えうる。ExitPlanMode・AskUserQuestion は
# 「1」が許可ではなく計画の承認・選択肢の選びになる
UNANSWERABLE_TOOLS = ("Agent", "Task", "ExitPlanMode", "AskUserQuestion")

# 画面の確認と照らす、command・file_path の先頭の字数
EXPECT_NEEDLE_CHARS = 40


def _head_lines(text):
    """先頭の HEAD_LINES 行（HEAD_CHARS 字まで・伏せる）。切ったら「…」を付ける。"""
    lines = text.splitlines()
    head = "\n".join(lines[:HEAD_LINES])
    cut = len(lines) > HEAD_LINES
    if len(head) > HEAD_CHARS:
        head, cut = head[:HEAD_CHARS], True
    return send_history.mask_secrets(head) + ("\n…" if cut else "")


def answer_block(pending, background=0):
    """会話の画面から答えてはいけない理由（答えてよければ None）。

    未解決の tool_use が1つも無い・多すぎる（MAX_CANDIDATES 超）・どれかが答えない道具（UNANSWERABLE_TOOLS）・
    裏で走っているサブエージェントやバックグラウンドの Bash がある（その確認が出ているかもしれない・評価2周目 H-a）
    なら理由の文を返す。2つ以上（並べて呼んだ道具）は断らない＝送り手が確認の箱の中に目印が当たるものが
    ちょうど1つのときだけ答える（評価3周目 M2）。
    """
    if background:
        return f"裏で走っている仕事（サブエージェント・裏の Bash）が {background} つあり、その確認かもしれません"
    if not pending:
        return "どの道具の確認かを会話記録から読めませんでした"
    if len(pending) > MAX_CANDIDATES:
        return f"結果の来ていない道具が {len(pending)} つあり、多すぎて照らせません"
    for use in pending:
        if use["name"] in UNANSWERABLE_TOOLS:
            return f"{use['name']} の確認はこの画面からは答えません"
    return None


# 並べて呼んだ道具を照らす上限（これより多ければ答えない）
MAX_CANDIDATES = 8


def candidates_signature(pending):
    """未解決の tool_use の並びの印（id を並べた文字列）。画面が見ていた並びと今の並びを比べる。"""
    return ",".join(sorted(str(p.get("tool_use_id")) for p in pending))


def _relative_to(path, cwd):
    """path が作業フォルダ cwd の下なら、cwd からの相対パス（/ 区切り）。下でなければ None。"""
    if not cwd:
        return None
    norm = path.replace("\\", "/")
    base = cwd.replace("\\", "/").rstrip("/")
    if norm.lower().startswith(base.lower() + "/"):
        rest = norm[len(base) + 1 :].strip("/")
        return rest or None
    return None


def _expect_from(name, value, cwd=None):
    """道具の入力（伏せる前の値）から、送り手が確認の箱と照らす目印を作る。

    command は1行目の先頭 EXPECT_NEEDLE_CHARS 字（確認は command をそのまま描く。リダイレクトを除く pPe は
    「今後は聞かない」の候補の文にだけ使われ、command の表示には使われない＝claude 2.1.311 の本体で確かめた）。
    file_path 等は、作業フォルダの下なら cwd からの相対パス（確認の題の下にはそれが出る・本体の St）と、
    末尾2段（親フォルダ/名前）のどちらか。url は先頭。どれも無ければ空（送り手が断る）。
    basename は「名前だけは出ている」の見分けに使う（断りの理由・評価3周目 L1）。
    """
    value = value if isinstance(value, dict) else {}
    needles = []
    basename = ""
    command = value.get("command")
    if isinstance(command, str) and command.strip():
        needles = [command.strip().splitlines()[0].strip()[:EXPECT_NEEDLE_CHARS]]
    else:
        for key in ("file_path", "notebook_path", "path"):
            got = value.get(key)
            if isinstance(got, str) and got.strip():
                parts = [p for p in got.replace("\\", "/").split("/") if p]
                basename = parts[-1] if parts else ""
                relative = _relative_to(got.strip(), cwd)
                if relative:
                    needles.append(relative)
                if len(parts) >= 2:
                    needles.append("/".join(parts[-2:]))
                break
        else:
            url = value.get("url")
            if isinstance(url, str) and url.strip():
                needles = [url.strip()[:EXPECT_NEEDLE_CHARS]]
    needles = [n for n in dict.fromkeys(needles) if n]
    return {
        "name": name or "",
        "needle": needles[0] if needles else "",
        "needles": needles,
        "basename": basename,
    }


def expect_of(target):
    """送り手が確認の箱と照らす目印。pending_tool_uses(with_expect=True) の伏せる前の値から作ったものを使う。

    無ければ（試験・古い呼び手）帯に出す入力から作る。目印は画面・応答・履歴には出さない（評価2周目 L-b）。
    """
    if isinstance(target.get("expect"), dict):
        return dict(target["expect"], tool_use_id=target.get("tool_use_id"))
    return dict(
        _expect_from(target.get("name"), target.get("input") or {}),
        tool_use_id=target.get("tool_use_id"),
    )


def permission_view(state, path, background=0):
    """状態ファイルの中身と会話記録から、許可待ちの見立てを作る（許可待ちでなければ None）。

    background は裏で走っている仕事の数（呼び手が auto_clear の見立てから数える）。

    Returns:
        dict か None: waiting_for / permission（許可の待ちか）/ pending（未解決の tool_use の並び）/
        target（最後の1つか None）/ answerable（この画面から答えてよいか）/ blocked（答えない理由）
    """
    if not state or state.get("status") != "waiting":
        return None
    waiting_for = state.get("waitingFor") or state.get("waiting_for") or ""
    pending = pending_tool_uses(path) if path else []
    is_permission = waiting_for in PERMISSION_WAITING
    blocked = answer_block(pending, background) if is_permission else None
    return {
        "waiting_for": waiting_for,
        "permission": is_permission,
        "pending": pending,
        "target": pending[-1] if pending else None,
        # 並べて呼んだ道具（2つ以上）。画面は候補を並べ、answer に tool_use_ids（この並び）を送る
        "multi": len(pending) > 1,
        "signature": candidates_signature(pending),
        "answerable": is_permission and blocked is None,
        "blocked": blocked,
    }


class TaskKinds:
    """会話記録の toolUseResult から、裏の仕事の番号の種類（agent＝サブエージェント・bash＝裏の Bash）を覚える。

    答えを止める裏の仕事は、この2種類だけを数える（ScheduleWakeup・Cron・Monitor は確認を出さない・評価3周目 M1）。
    差分だけを読む（読み終えた位置を覚える）。agentId・backgroundTaskId を含む行だけを json として読む。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._files = {}  # path → {"offset", "kinds": {番号: 種類}}

    def kinds(self, path):
        """番号 → 種類（agent / bash）。読めなければ None（呼び手は数えられない＝走っている扱い）。"""
        if not path:
            return {}
        with self._lock:
            entry = self._files.setdefault(path, {"offset": 0, "kinds": {}})
            try:
                size = _size_of_raw(path)
            except OSError:
                return None
            if size < entry["offset"]:
                entry.update(offset=0, kinds={})
            if size > entry["offset"]:
                try:
                    with open(path, "rb") as f:
                        f.seek(entry["offset"])
                        data = f.read(size - entry["offset"])
                except OSError:
                    return None
                cut = data.rfind(b"\n")
                if cut >= 0:
                    for line in data[: cut + 1].split(b"\n"):
                        if (
                            b'"agentId"' not in line
                            and b'"backgroundTaskId"' not in line
                        ):
                            continue
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        result = (
                            record.get("toolUseResult")
                            if isinstance(record, dict)
                            else None
                        )
                        if not isinstance(result, dict):
                            continue
                        if result.get("agentId"):
                            entry["kinds"][str(result["agentId"])] = "agent"
                        if result.get("backgroundTaskId"):
                            entry["kinds"][str(result["backgroundTaskId"])] = "bash"
                    entry["offset"] += cut + 1
            return dict(entry["kinds"])


def _size_of_raw(path):
    with open(path, "rb") as f:
        f.seek(0, 2)
        return f.tell()


class ChatHub:
    """会話の画面の購読と、pid ごとの読み位置を持つ（Socket.IO には依らない）。

    - subscribe: 画面（sid）が pid を購読する。画面の会話の番号と読み位置を受け、
      会話が違えば reset、読み位置が共有の位置より前なら、その間の項目を返す（その画面だけへ送る分）。
    - tick: 購読のある pid ごとに1回呼ぶ。状態ファイルの中身（state）を受け、増えた分の項目・
      /clear で会話が変わった知らせ・状態（作業中・許可待ち）の変わり目を、送る知らせの並びにして返す。
    - 購読が0の pid は pids() に出ない（読まない）。
    """

    def __init__(self, path_for, background_for=None):
        """path_for: (cwd, session_id) → 会話記録のパス（無ければ None）。

        background_for: state（状態ファイルの中身）→ 裏で走っている仕事の数（許可待ちのときだけ呼ぶ。
        省けば 0。数えられなければ呼び手が 1 以上を返す＝答えない側に倒す）。
        """
        self.path_for = path_for
        self.background_for = background_for
        self._lock = threading.Lock()
        self._subs = {}  # sid → pid
        self._feeds = {}  # pid → {session_id, path, offset, status_sig, gone}

    def pids(self):
        """購読のある pid の並び。"""
        with self._lock:
            return sorted(set(self._subs.values()))

    def subscribers(self, pid):
        with self._lock:
            return sorted(s for s, p in self._subs.items() if p == pid)

    def unsubscribe(self, sid):
        """画面の購読をやめる（切断も）。最後の購読が外れた pid の読み位置は捨てる。"""
        with self._lock:
            pid = self._subs.pop(sid, None)
            if pid is not None and pid not in self._subs.values():
                self._feeds.pop(pid, None)
            return pid

    def subscribe(self, sid, pid, session_id, offset, state):
        """購読する。1つの画面は1つの pid だけを購読する（前の購読は外す）。

        Returns:
            list[(event, payload)]: この画面だけへ送る知らせ
        """
        self.unsubscribe(sid)
        events = []
        if not state:
            return [("chat_gone", {"pid": pid})]
        current = state.get("sessionId")
        path = self.path_for(state.get("cwd"), current)
        with self._lock:
            self._subs[sid] = pid
            feed = self._feeds.get(pid)
            created = feed is None
            if feed is None:
                size = _size_of(path)
                start = size if offset is None else max(0, min(int(offset), size))
                if session_id != current:
                    start = size
                feed = {
                    "session_id": current,
                    "path": path,
                    "cwd": _norm_cwd(state.get("cwd")),
                    "offset": start,
                    "status_sig": None,
                    "gone": False,
                }
                self._feeds[pid] = feed
            feed_offset = feed["offset"]
            feed_session = feed["session_id"]
        if session_id != current or feed_session != current:
            # 画面が読んだのは前の会話（/clear の後）。画面は最初の頁を読み直す
            events.append(("chat_reset", {"pid": pid, "session_id": current}))
            return events
        if offset is not None and int(offset) > _size_of(path):
            # 画面の位置が今の大きさより先（縮んだ記録を前に読んだ等）。最初の頁を読み直させる（評価2周目 L-e）。
            # 共有の位置より先なだけ（REST の頁を読んだ直後で、まだ tick が追いついていない）はよくある形なので
            # reset しない（reset すると読み直し→また先、を繰り返す）。間の項目は画面が offset で捨てる
            events.append(("chat_reset", {"pid": pid, "session_id": current}))
            return events
        if offset is not None and path and int(offset) < feed_offset:
            try:
                got = read_range(path, int(offset), feed_offset)
            except OSError:
                got = None
            if got and got["items"]:
                events.append(
                    (
                        "chat_items",
                        {
                            "pid": pid,
                            "session_id": current,
                            "items": got["items"],
                            "end": got["end"],
                        },
                    )
                )
        events.append(("chat_status", self._status_payload(pid, state, path)))
        if created:
            # 最初の画面へ送った状態を覚える（次の tick で同じ状態を送り直さない）。
            # ほかの画面が既に居るときは覚え直さない（その画面が変わり目を受け損ねないように）
            self._update(pid, status_sig=_status_sig(state, path))
        return events

    def _status_payload(self, pid, state, path):
        background = 0
        if state.get("status") == "waiting" and self.background_for:
            background = self.background_for(state)
        view = permission_view(state, path, background)
        return {
            "pid": pid,
            "session_id": state.get("sessionId"),
            "status": state.get("status") or "",
            "waiting_for": state.get("waitingFor") or "",
            "permission": view,
        }

    def tick(self, pid, state):
        """pid の差分を読み、送る知らせの並び（room へ送る分）を返す。

        Args:
            state: 状態ファイルの中身（sm._read_state）。プロセスが居なければ None
        """
        with self._lock:
            feed = self._feeds.get(pid)
            if feed is None:
                return []
            feed = dict(feed)
        events = []
        if not state:
            if not feed["gone"]:
                events.append(("chat_gone", {"pid": pid}))
                self._update(pid, gone=True)
            return events
        current = state.get("sessionId")
        path = self.path_for(state.get("cwd"), current)
        if feed.get("cwd") is not None and _norm_cwd(state.get("cwd")) != feed["cwd"]:
            # 作業フォルダが変わった＝同じ pid が別のセッションに使われた（終わったものとして扱う）
            if not feed["gone"]:
                events.append(("chat_gone", {"pid": pid}))
                self._update(pid, gone=True)
            return events
        if current != feed["session_id"] or path != feed["path"]:
            # /clear・起こし直しで会話が変わった。新しい会話記録へ移る（画面は最初の頁を読み直す）
            self._update(
                pid,
                session_id=current,
                path=path,
                offset=_size_of(path),
                status_sig=None,
                gone=False,
            )
            events.append(("chat_reset", {"pid": pid, "session_id": current}))
            return events
        if path:
            size = _size_of(path)
            if size - feed["offset"] > MAX_RANGE_BYTES:
                # 1回で読み切れないほど増えた。間を順に送らず、画面に最後の頁から読み直させる
                self._update(pid, offset=size)
                events.append(("chat_reset", {"pid": pid, "session_id": current}))
                return events
            try:
                got = read_range(path, feed["offset"])
            except OSError:
                got = None
            if got:
                if got["reset"]:
                    # 縮んだ（書き直された）。今の大きさから読み直す（画面は最初の頁を読み直す）
                    self._update(pid, offset=_size_of(path))
                    events.append(("chat_reset", {"pid": pid, "session_id": current}))
                    return events
                if got["end"] != feed["offset"]:
                    self._update(pid, offset=got["end"])
                if got["items"]:
                    events.append(
                        (
                            "chat_items",
                            {
                                "pid": pid,
                                "session_id": current,
                                "items": got["items"],
                                "end": got["end"],
                            },
                        )
                    )
        sig = _status_sig(state, path)
        if sig != feed["status_sig"]:
            self._update(pid, status_sig=sig, gone=False)
            events.append(("chat_status", self._status_payload(pid, state, path)))
        return events

    def _update(self, pid, **values):
        with self._lock:
            if pid in self._feeds:
                self._feeds[pid].update(values)


def _norm_cwd(cwd):
    """作業フォルダを比べる形（大小・区切りの違いを除く）。"""
    return os.path.normcase(os.path.normpath(cwd)) if cwd else ""


def _status_sig(state, path):
    """状態の知らせを送り直すかの目印（許可待ちの間は会話記録の大きさも見る＝待つ道具が変わりうる）。"""
    return (
        state.get("status"),
        state.get("waitingFor"),
        state.get("statusUpdatedAt"),
        _size_of(path) if state.get("status") == "waiting" else None,
    )


def _size_of(path):
    """ファイルの大きさの最後の改行まで（無い・読めなければ 0）。"""
    if not path:
        return 0
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            return _complete_end(f, f.tell())
    except OSError:
        return 0
