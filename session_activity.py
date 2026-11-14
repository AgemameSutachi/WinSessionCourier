# -*- coding: utf-8 -*-
"""一覧の各行に付ける「最後の発言・応答の時刻」と「文脈の上限と使用%」を作るモジュール（2026-11-15）。

ユーザーの要望（原文「簡単に枠やコンテキスト確認できるところとか、セッションの最終更新時間が見えたり
セッションの表示順変えれるのは絶対に欲しい」）の、サーバー側の材料。

- 最後の入力・応答: 会話記録（jsonl）を末尾から後ろ向きに読み、入力と応答の最後の時刻を取る（TurnTimes）。
  入力の判定は会話の末尾を読む口（transcript_tail.read_tail）に合わせる
  （サイドチェーン・isMeta・compact の要約・コマンドの記録・道具の結果だけの記録は数えない）。
  加えて、サブエージェント・裏の仕事の完了通知（origin.kind が task-notification）も入力に数えない。
  機械が送った伝言などは人の打鍵と見分けられないので入力に数える（画面の語も「最後の入力」）。
  応答は、サイドチェーンでない assistant の行（claude が自分で作る <synthetic> の行は除く）。
- 文脈の上限: statusline の写し → 設定 context_window_tokens → statusline の写しで学んだモデルごとの上限 →
  モデル名の [1m] → 観測が 20万超 → 20万 の順に決める。
  どこから決めたかを context_window_source に出す（statusline 以外は「推定」と画面に出す）。
"""

import json
import os
import threading
import time

import psutil

import transcript_tail
import usage_tracker

# 文脈の上限の既定と、1M の上限
DEFAULT_CONTEXT_WINDOW = 200_000
LARGE_CONTEXT_WINDOW = 1_000_000

# 上限をどこから決めたか（画面は statusline 以外を「推定」と出す）
SOURCE_STATUSLINE = "statusline"
SOURCE_SETTING = "setting"
SOURCE_STATUSLINE_MODEL = "statusline_model"
SOURCE_MODEL_SUFFIX = "model_suffix"
SOURCE_OBSERVED = "observed"
SOURCE_DEFAULT = "default"

# statusline の写しの1ファイルの大きさの上限（壊れた巨大なファイルを読まない）
STATUSLINE_MAX_BYTES = 256 * 1024


def _is_human_record(record):
    """会話記録の1行が人の発言か（transcript_tail.read_tail の出す user に合わせ、完了通知も除く）。"""
    if not isinstance(record, dict) or record.get("type") != "user":
        return False
    if (
        record.get("isSidechain")
        or record.get("isMeta")
        or record.get("isCompactSummary")
    ):
        return False
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "task-notification":
        return False
    message = record.get("message") or {}
    if not isinstance(message, dict):
        return False
    text, _ = transcript_tail._text_of(message.get("content"))
    if not text.strip() or transcript_tail._is_command_echo(text):
        # 道具の結果だけの記録・/clear などのコマンドの記録
        return False
    return True


def _is_assistant_record(record):
    """会話記録の1行が応答か（サイドチェーン・isMeta・claude が作る <synthetic> の行は除く）。"""
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return False
    if record.get("isSidechain") or record.get("isMeta"):
        return False
    message = record.get("message") or {}
    model = message.get("model") if isinstance(message, dict) else None
    if model == "<synthetic>" or record.get("requestId") == "<synthetic>":
        return False
    return True


# 記録の種類が先頭に書かれる行（claude の内部の記録）のうち、読む種類。ほかの種類は json として読まない
# （api-request-blob などは1行が数万〜十数万字あり、会話の中身ではない・2026-11-15 実測）
_TYPED_HEAD = b'{"type":"'
_TYPED_KEEP = (b'{"type":"user"', b'{"type":"assistant"')

# これより長い行は json として読まない（入力・応答の行はこれより短い。巨大な道具の結果や内部の記録を読まない）
MAX_LINE_BYTES = 1024 * 1024

# 末尾から後ろ向きに読む1回の大きさ
CHUNK_BYTES = 1024 * 1024


def _scan_lines(lines, last_user=None, last_assistant=None):
    """行の並び（古い順）を後ろから見て、最後の入力と最後の応答の時刻を埋める（既に埋まった側は変えない）。"""
    for line in reversed(lines):
        if last_user and last_assistant:
            break
        # 入力と応答の行だけを json として読む（大半は道具の結果や内部の記録で、読むと重い）
        if len(line) > MAX_LINE_BYTES:
            continue
        if line.startswith(_TYPED_HEAD) and not line.startswith(_TYPED_KEEP):
            continue
        if b'"user"' not in line and b'"assistant"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        at = record.get("timestamp") if isinstance(record, dict) else None
        if not at:
            continue
        if last_assistant is None and _is_assistant_record(record):
            last_assistant = str(at)
        elif last_user is None and _is_human_record(record):
            last_user = str(at)
    return last_user, last_assistant


def scan_backward(f, low, size, chunk_bytes=CHUNK_BYTES):
    """[low, size) を末尾から後ろ向きに塊で読み、最後の入力と最後の応答の時刻を探す。

    両方見つかるか low に着いたら止める。low は行の始まり（0 か、前に読み終えた位置）であること。
    塊の境目で切れた行は次の（前の）塊とつなぐ。最後の改行より後（書きかけの行）は数えない。

    Returns:
        (最後の入力の時刻, 最後の応答の時刻, 読み終えた位置＝[low, size) の最後の改行の後)。
        改行が1つも無ければ読み終えた位置は low のまま。
    """
    user = reply = None
    complete_end = None
    carry = b""
    pos = size
    while pos > low and not (user and reply):
        start = max(low, pos - chunk_bytes)
        f.seek(start)
        buf = f.read(pos - start) + carry
        pos = start
        if complete_end is None:
            cut = buf.rfind(b"\n")
            if cut < 0:
                # まだ改行に出会っていない（書きかけの行の中）。前の塊とつなぐ
                carry = buf
                continue
            complete_end = start + cut + 1
            buf = buf[: cut + 1]
        if start > low:
            # 塊の頭は行の途中かもしれないので、最初の改行までは前の塊とつなぐ
            head = buf.find(b"\n")
            if head < 0:
                carry = buf
                continue
            carry = buf[: head + 1]
            body = buf[head + 1 :]
        else:
            carry = b""
            body = buf
        user, reply = _scan_lines(body.splitlines(), user, reply)
    return user, reply, (complete_end if complete_end is not None else low)


def scan_turn_times(path, chunk_bytes=CHUNK_BYTES):
    """会話記録の最後の入力と最後の応答の時刻（記録の文字列のまま）を、末尾から後ろ向きに読んで返す。

    Returns:
        dict: {"last_user_at": 文字列か None, "last_assistant_at": 文字列か None}
    Raises:
        OSError: 読めないとき（呼び手が受ける）
    """
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        user, reply, _ = scan_backward(f, 0, size, chunk_bytes)
    return {"last_user_at": user, "last_assistant_at": reply}


class TurnTimes:
    """会話記録ごとの最後の入力・応答の時刻を覚え、記録が増えたら増えた分だけを後ろ向きに読む。

    - 大きさと更新時刻が同じなら読まない（UsageTracker.context_tokens と同じ作り）。
    - 初めて読むとき（と、縮んだ＝書き直されたとき）は、末尾から 1MB ずつ後ろ向きに、両方見つかるか
      ファイルの先頭に着くまで読む（上限の窓は置かない。入力の後に内部の大きな記録や道具の結果が
      何十MBも続く会話があるため・2026-11-15 実測）。1MB を超える行と内部の記録の行は json として読まない。
    - 2回目からは、前に読み終えた位置を下限に、末尾から後ろ向きに読む（増え分が大きくても間を飛ばさない）。
      下限まで見つからなかった側だけ前の値を使う（前の値は下限より前の最新なので正しい）。
    """

    def __init__(self, chunk_bytes=CHUNK_BYTES):
        self.chunk_bytes = chunk_bytes
        self._cache = {}
        self._lock = threading.Lock()

    def times(self, path):
        """最後の入力・応答の時刻。読めなければ両方 None（1行の失敗で一覧を落とさない）。"""
        empty = {"last_user_at": None, "last_assistant_at": None}
        if not path:
            return dict(empty)
        try:
            stat = os.stat(path)
        except OSError:
            return dict(empty)
        key = (stat.st_size, stat.st_mtime)
        with self._lock:
            cached = self._cache.get(path)
        if cached and cached["key"] == key:
            return dict(cached["value"])
        grown = cached is not None and stat.st_size >= cached["end"]
        low = cached["end"] if grown else 0
        try:
            with open(path, "rb") as f:
                user, reply, end = scan_backward(f, low, stat.st_size, self.chunk_bytes)
        except OSError:
            return dict(empty)
        if grown:
            old = cached["value"]
            user = user or old["last_user_at"]
            reply = reply or old["last_assistant_at"]
        value = {"last_user_at": user, "last_assistant_at": reply}
        with self._lock:
            self._cache[path] = {"key": key, "end": end, "value": value}
        return dict(value)


# --- 文脈の上限 -------------------------------------------------------------


def read_statusline(statusline_dir, session_id):
    """statusline の写し ``<statusline_dir>/<session_id>.json`` から (上限, モデル名) を読む。

    無い・壊れている・上限が数でないときは None（次の決め方へ回す）。
    モデル名は文字列か、claude が渡す {"id": …, "display_name": …} の形のどちらも読む。
    """
    if not statusline_dir or not session_id:
        return None
    # 会話の番号はパスの部品にするので、区切り文字を含むものは読まない
    if "/" in session_id or "\\" in session_id or ".." in session_id:
        return None
    return _read_statusline_file(os.path.join(statusline_dir, f"{session_id}.json"))


def _read_statusline_file(path):
    """statusline の写し1つから (上限, モデル名)。読めなければ None。"""
    try:
        if os.path.getsize(path) > STATUSLINE_MAX_BYTES:
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    window = data.get("context_window")
    size = window.get("context_window_size") if isinstance(window, dict) else None
    if isinstance(size, bool) or not isinstance(size, (int, float)) or size <= 0:
        return None
    model = data.get("model")
    if isinstance(model, dict):
        model = model.get("id") or model.get("display_name")
    return int(size), (str(model) if model else None)


def model_key(model):
    """モデル名を比べる形にする（[1m] などの付け足し・日付の尾・Bedrock/Vertex の書き方を外す）。"""
    if not model:
        return None
    name = usage_tracker.normalize_model(str(model)) or ""
    # [1m] 以外の角括弧の付け足しも外す
    cut = name.find("[")
    if cut >= 0:
        name = name[:cut]
    return name.strip() or None


# statusline の写しで学んだモデルごとの上限（statusline の無いアカウントの行の推定に使う）
LEARN_FILES_PER_DIR = 40
LEARN_CACHE_SEC = 600
_learned = {"at": None, "dirs": None, "map": {}}
_learned_lock = threading.Lock()


def learned_windows(statusline_dirs, now=None):
    """statusline の置き場の更新の新しい写しを数十本読み、モデル → 上限 の対応を作る（10分覚える）。

    同じモデルで上限が違う写しがあれば、更新の新しいほうを使う。読めない置き場・写しは飛ばす。
    """
    now = time.time() if now is None else now
    dirs = tuple(sorted({d for d in statusline_dirs if d}))
    with _learned_lock:
        if (
            _learned["at"] is not None
            and _learned["dirs"] == dirs
            and now - _learned["at"] < LEARN_CACHE_SEC
        ):
            return dict(_learned["map"])
    found = []
    for directory in dirs:
        try:
            names = [n for n in os.listdir(directory) if n.endswith(".json")]
        except OSError:
            continue
        paths = []
        for name in names:
            path = os.path.join(directory, name)
            try:
                paths.append((os.path.getmtime(path), path))
            except OSError:
                continue
        paths.sort(reverse=True)
        for mtime, path in paths[:LEARN_FILES_PER_DIR]:
            got = _read_statusline_file(path)
            if got and model_key(got[1]):
                found.append((mtime, model_key(got[1]), got[0]))
    mapping = {}
    for _, key, size in sorted(found, reverse=True):
        mapping.setdefault(key, size)
    with _learned_lock:
        _learned.update({"at": now, "dirs": dirs, "map": mapping})
    return dict(mapping)


def _setting_window(value, model):
    """設定 context_window_tokens から上限を引く（整数ならすべて・辞書ならモデル名の前方一致で長い鍵を優先）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, dict) or not model:
        return None
    names = {str(model).strip().lower()}
    normalized = usage_tracker.normalize_model(model)
    if normalized:
        names.add(normalized)
    for key in sorted(value, key=lambda k: len(str(k)), reverse=True):
        tokens = value[key]
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
            continue
        prefix = str(key).strip().lower()
        if prefix and any(name.startswith(prefix) for name in names):
            return tokens
    return None


def setting_error(value):
    """設定 context_window_tokens の形の誤り（無ければ None）。起動時の点検用。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return "context_window_tokens は正の整数か、モデル名の頭→正の整数の辞書で書いてください"
    if isinstance(value, int):
        return None if value > 0 else "context_window_tokens は正の整数で書いてください"
    if isinstance(value, dict):
        for key, tokens in value.items():
            if (
                isinstance(tokens, bool)
                or not isinstance(tokens, int)
                or tokens <= 0
                or not str(key).strip()
            ):
                return f"context_window_tokens の {key!r} は正の整数で書いてください"
        return None
    return "context_window_tokens は正の整数か、モデル名の頭→正の整数の辞書で書いてください"


def resolve_context_window(
    session_id,
    statusline_dir,
    settings,
    launch_model,
    transcript_model,
    context_tokens,
    learned=None,
):
    """文脈の上限・使用%・決めた元・モデル名を返す。

    決め方（上から順）: statusline の写し → 設定 context_window_tokens →
    statusline の写しで学んだモデルごとの上限（learned・learned_windows の結果）→ 起動のモデル指定か
    モデル名に [1m] → 観測した文脈が 20万超 → 20万。
    """
    model = transcript_model
    window = source = None
    found = read_statusline(statusline_dir, session_id)
    if found:
        window, source = found[0], SOURCE_STATUSLINE
        model = found[1] or model
    if window is None:
        tokens = _setting_window(
            (settings or {}).get("context_window_tokens"), model or launch_model
        )
        if tokens:
            window, source = tokens, SOURCE_SETTING
    suffix_1m = any("[1m]" in str(m).lower() for m in (launch_model, model) if m)
    if window is None and learned and model_key(model) in learned:
        # 学んだ値は同じモデルのほかの会話のもの。[1m] で起こした行では 1M より小さい値を使わない
        if not (suffix_1m and learned[model_key(model)] < LARGE_CONTEXT_WINDOW):
            window, source = learned[model_key(model)], SOURCE_STATUSLINE_MODEL
    if window is None and suffix_1m:
        window, source = LARGE_CONTEXT_WINDOW, SOURCE_MODEL_SUFFIX
    if window is None and context_tokens and context_tokens > DEFAULT_CONTEXT_WINDOW:
        window, source = LARGE_CONTEXT_WINDOW, SOURCE_OBSERVED
    if window is None:
        window, source = DEFAULT_CONTEXT_WINDOW, SOURCE_DEFAULT
    pct = None
    if context_tokens is not None and window:
        pct = round(min(100.0, context_tokens * 100.0 / window), 1)
    return {
        "context_window": window,
        "context_pct": pct,
        "context_window_source": source,
        "model": model or launch_model or None,
    }


# 起動のモデル指定（コマンドラインの --model）。(pid, 開始時刻) ごとに覚える（コマンドラインは変わらない）
_launch_models = {}
_launch_lock = threading.Lock()


def launch_model_of(session, reader=None):
    """起動のコマンドラインの --model の値（無ければ None）。読めなければ None。

    reader は試験用（pid → コマンドラインの並び）。既定は psutil。
    """
    pid = session.get("pid")
    if not pid:
        return None
    key = (pid, session.get("started_at"))
    with _launch_lock:
        if key in _launch_models:
            return _launch_models[key]
    try:
        argv = reader(pid) if reader else psutil.Process(int(pid)).cmdline()
    except (psutil.Error, TypeError, ValueError, OSError):
        return None
    model = None
    for i, arg in enumerate(argv or []):
        if arg == "--":
            break
        if arg == "--model" and i + 1 < len(argv):
            model = argv[i + 1]
        elif arg.startswith("--model="):
            model = arg.split("=", 1)[1]
    with _launch_lock:
        if len(_launch_models) > 500:
            _launch_models.clear()
        _launch_models[key] = model
    return model
