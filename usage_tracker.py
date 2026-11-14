# -*- coding: utf-8 -*-
"""セッションごとの今週の使用量（推定コスト）と会話の長さを数えるモジュール。

情報源は claude が書く会話記録（``~/.claude/projects/<フォルダ>/<sessionId>.jsonl`` と、
サブエージェントの ``<sessionId>/subagents/agent-*.jsonl``）。本家でないアカウント（CLAUDE_CONFIG_DIR）の
projects も数える（置き場の並びは呼び手が渡す・accounts.py）。使用量モニター（5006）と
同じ数え方をするが、5006 には期間を区切る口が無く「日曜 20:00 からの今週」を出せないため、
ここで差分読みしながら集計する。

- 今週: 毎週日曜 20:00（日本時間）から（ユーザーの指定・2026-10-12）。設定 usage_week_start で変えられる
  （曜日・時刻・タイムゾーン。サブスクリプションの週の枠が戻る時刻に合わせる）。
- 使用量: 応答ごとの usage を単価表で米ドルに換算した推定額（API 換算の目安で、請求額ではない）。
  1つの応答は thinking / text / tool_use の複数行に同じ usage が写されるので、
  message.id（無ければ requestId）で畳む（5006 と同じ）。
- 会話の長さ: いまの会話の最後の応答が読んだ文脈の大きさ
  （input + cache_creation + cache_read。/clear や compact で小さくなる）。
- プロセス（一覧の1行）は /clear のたびに会話の番号が変わる。行の使用量は、
  そのプロセスで見た会話の番号すべての合計にする（SessionLineage が覚える）。
"""

import glob
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import accounts

# 置き場を渡さないときの既定（本家だけ）。本アプリはアカウントごとの置き場を関数で渡す
CLAUDE_PROJECTS_DIR = os.path.join(accounts.USER_DIR, ".claude", "projects")

JST = timezone(timedelta(hours=9))

# 週の始まり（日曜 20:00 日本時間）。weekday は月曜 0 … 日曜 6
WEEK_START_WEEKDAY = 6
WEEK_START_HOUR = 20

# 設定 usage_week_start の既定（今までの決め打ちと同じ）
DEFAULT_WEEK_START = {"weekday": "sunday", "time": "20:00", "timezone": "+09:00"}

WEEKDAY_NAMES = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


class WeekRule:
    """週の始まりの決め（曜日 0=月曜…6=日曜・時・分・タイムゾーン）。"""

    __slots__ = ("weekday", "hour", "minute", "tz", "text")

    def __init__(self, weekday, hour, minute, tz, text):
        self.weekday = weekday
        self.hour = hour
        self.minute = minute
        self.tz = tz
        self.text = text

    def __eq__(self, other):
        return isinstance(other, WeekRule) and self.text == other.text

    def __hash__(self):
        return hash(self.text)

    def __repr__(self):
        return f"WeekRule({self.text})"


def _parse_tz(value):
    """タイムゾーン（"+09:00" の形か、IANA の名前 "Asia/Tokyo"）。読めなければ ValueError。"""
    text = str(value or "").strip()
    match = _OFFSET_RE.match(text)
    if match:
        sign, hours, minutes = match.groups()
        delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
        if delta > timedelta(hours=14) or int(minutes or 0) > 59:
            raise ValueError(f"usage_week_start の timezone {value!r} が範囲の外です")
        return timezone(-delta if sign == "-" else delta)
    if text.upper() in ("UTC", "Z", "GMT"):
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(text)
    except Exception:
        raise ValueError(
            f"usage_week_start の timezone {value!r} が読めません"
            '（"+09:00" の形か、"Asia/Tokyo" のような名前で書く。名前を使うには tzdata が要ることがある）'
        )


def parse_week_start(value):
    """設定 usage_week_start を WeekRule にする（None・空は既定）。読めなければ ValueError（理由つき）。

    形: {"weekday": "sunday"（名前か 0=月曜…6=日曜）, "time": "20:00", "timezone": "+09:00" か "Asia/Tokyo"}。
    書かなかった鍵は既定（日曜・20:00・+09:00）。
    """
    if value in (None, ""):
        value = {}
    if not isinstance(value, dict):
        raise ValueError(
            'usage_week_start は {"weekday": "sunday", "time": "20:00", "timezone": "+09:00"} の形で書いてください'
        )
    unknown = set(value) - set(DEFAULT_WEEK_START)
    if unknown:
        raise ValueError(f"usage_week_start に知らない鍵があります: {sorted(unknown)}")
    merged = dict(DEFAULT_WEEK_START, **value)
    day = merged["weekday"]
    if isinstance(day, int) and not isinstance(day, bool) and 0 <= day <= 6:
        weekday = day
    elif isinstance(day, str) and day.strip().lower() in WEEKDAY_NAMES:
        weekday = WEEKDAY_NAMES[day.strip().lower()]
    else:
        raise ValueError(
            f"usage_week_start の weekday {day!r} が読めません（sunday などの名前か、0=月曜…6=日曜）"
        )
    match = _TIME_RE.match(str(merged["time"]).strip())
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise ValueError(
            f'usage_week_start の time {merged["time"]!r} が読めません（"20:00" の形）'
        )
    tz = _parse_tz(merged["timezone"])
    hour, minute = int(match.group(1)), int(match.group(2))
    text = f"{weekday}|{hour:02d}:{minute:02d}|{str(merged['timezone']).strip()}"
    return WeekRule(weekday, hour, minute, tz, text)


_warned_rules = set()


def week_rule(settings=None):
    """設定から週の始まり（読めなければ既定へ退き、理由を1回だけ出す）。settings を省くと既定。"""
    try:
        return parse_week_start((settings or {}).get("usage_week_start"))
    except ValueError as e:
        if str(e) not in _warned_rules:
            _warned_rules.add(str(e))
            print(f"[Usage] {e}。日曜 20:00（+09:00）で数えます", flush=True)
        return parse_week_start(None)


# 色を変える目安（settings.json の usage_warn_share_percent / usage_warn_context_tokens で変えられる）
DEFAULT_WARN_SHARE_PERCENT = 5.0
DEFAULT_WARN_CONTEXT_TOKENS = 150000

# 会話の長さを読むとき、会話記録の末尾から読む大きさ
CONTEXT_TAIL_BYTES = 512 * 1024

# 単価（100万トークンあたりの米ドル）: 入力 / 出力 / キャッシュ書込5分 / 書込1時間 / 読出。
# 出典は使用量モニター（claude-usage-monitor/src/services/pricing.py。公式価格表の逐語値）。
# 単価を変えるときは向こうと揃えること。表に無いモデルは費用 0 で数え、unknown_models に出す
MODEL_PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 5.00, 8.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 6.25, 10.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 6.25, 10.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 4.00, 0.20),
    "claude-sonnet-5": (2.00, 10.00, 2.50, 4.00, 0.20),
    "claude-haiku-4-5": (1.00, 5.00, 1.25, 2.00, 0.10),
    "claude-fable-5-1": (10.00, 50.00, 12.50, 20.00, 0.25),
    "claude-fable-5": (10.00, 50.00, 12.50, 20.00, 1.00),
}


# Bedrock の地域の頭（us.・eu.・apac.・global. 等）と anthropic. の頭、版の尾（-v1:0）
_BEDROCK_HEAD_RE = re.compile(r"^(?:[a-z]{2,8}\.)?anthropic\.")
_BEDROCK_TAIL_RE = re.compile(r"-v\d+(?::\d+)?$")


def normalize_model(model):
    """会話記録のモデル名を単価表の名前へ寄せる（Bedrock・Vertex の書き方をそろえる）。

    - Bedrock: ``us.anthropic.claude-opus-4-8-20260101-v1:0`` や ARN（…/inference-profile/…）→ ``claude-opus-4-8``
    - Vertex: ``claude-opus-4-8@20260101`` や ``publishers/anthropic/models/claude-…`` → ``claude-opus-4-8``
    - 末尾の日付（-YYYYMMDD）と、文脈の長さの印（[1m]）は外す
    """
    if not model:
        return model
    name = str(model).strip().lower()
    name = name.rsplit("/", 1)[-1]
    name = name.split("@", 1)[0]
    name = _BEDROCK_HEAD_RE.sub("", name)
    name = _BEDROCK_TAIL_RE.sub("", name)
    name = name.replace("[1m]", "")
    head, _, tail = name.rpartition("-")
    if head and len(tail) == 8 and tail.isdigit():
        name = head
    return name


def model_price(model):
    """モデルの単価。末尾の日付（-YYYYMMDD）・Bedrock・Vertex の書き方は外して引く（normalize_model）。無ければ None。"""
    if not model:
        return None
    if model in MODEL_PRICES:
        return MODEL_PRICES[model]
    return MODEL_PRICES.get(normalize_model(model))


def week_start(now=None, rule=None):
    """いま（または now）を含む週の始まりを返す（rule を省くと直近の日曜 20:00 日本時間）。"""
    if rule is None:
        tz, weekday, hour, minute = JST, WEEK_START_WEEKDAY, WEEK_START_HOUR, 0
    else:
        tz, weekday, hour, minute = rule.tz, rule.weekday, rule.hour, rule.minute
    now = (now or datetime.now(tz)).astimezone(tz)
    days_back = (now.weekday() - weekday) % 7
    start = (now - timedelta(days=days_back)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    if start > now:
        start -= timedelta(days=7)
    return start


def _parse_ts(text):
    """会話記録の時刻（"...Z" の ISO 8601）を epoch 秒にする。読めなければ None。"""
    if not text:
        return None
    try:
        text = str(text)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def usage_of(record):
    """会話記録の1行が数えるべき応答なら (畳む鍵, モデル, usage) を返す。違えば None。"""
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return None
    message = record.get("message") or {}
    if not isinstance(message, dict):
        return None
    # モデル名の無い応答は 5006 と同じく claude-sonnet-5 とみなす（数え方を揃える）
    model = message.get("model") or record.get("model") or "claude-sonnet-5"
    if model == "<synthetic>" or record.get("requestId") == "<synthetic>":
        return None
    usage = message.get("usage") or record.get("usage")
    if not isinstance(usage, dict):
        return None
    key = message.get("id") or record.get("requestId") or record.get("uuid")
    return key, model, usage


def _int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def cost_of(model, usage):
    """1つの応答の推定額（米ドル）。単価の分からないモデルは None。"""
    price = model_price(model)
    if price is None:
        return None
    cache_write = _int(usage.get("cache_creation_input_tokens"))
    detail = usage.get("cache_creation") or {}
    write_1h = _int(detail.get("ephemeral_1h_input_tokens"))
    write_5m = _int(detail.get("ephemeral_5m_input_tokens"))
    if write_1h + write_5m == 0:
        # 内訳が無いときは5分として数える（安い側に倒す。5006 と同じ）
        write_5m = cache_write
    return (
        _int(usage.get("input_tokens")) * price[0]
        + _int(usage.get("output_tokens")) * price[1]
        + write_5m * price[2]
        + write_1h * price[3]
        + _int(usage.get("cache_read_input_tokens")) * price[4]
    ) / 1_000_000.0


def tokens_of(usage):
    """1つの応答のトークンの合計（入力・出力・キャッシュ書込・読出）。"""
    return sum(
        _int(usage.get(key))
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    )


def context_of(usage):
    """その応答が読んだ文脈の大きさ（入力・キャッシュ書込・キャッシュ読出の合計）。"""
    return (
        _int(usage.get("input_tokens"))
        + _int(usage.get("cache_creation_input_tokens"))
        + _int(usage.get("cache_read_input_tokens"))
    )


def owner_session_id(path):
    """会話記録のパスから、使用量を付ける会話の番号を返す。

    本体の記録 ``<フォルダ>/<id>.jsonl`` は id、サブエージェントの記録
    ``<フォルダ>/<id>/subagents/agent-*.jsonl`` は親の id に付ける。
    """
    parent = os.path.dirname(path)
    if os.path.basename(parent) == "subagents":
        return os.path.basename(os.path.dirname(parent))
    return os.path.splitext(os.path.basename(path))[0]


class _FileState:
    """1つの会話記録の読み進み具合と、今週分の小計。"""

    __slots__ = ("offset", "seen", "cost", "tokens", "unknown")

    def __init__(self):
        self.offset = 0
        self.seen = set()
        self.cost = 0.0
        self.tokens = 0
        self.unknown = set()


class UsageTracker:
    """会話記録を差分読みして、会話の番号ごとの今週の使用量を数える。

    Args:
        projects_dir: 会話記録の置き場（projects フォルダ）1つ。または、数えるたびに呼ぶ関数で、
            ``[(アカウントの名前, projects フォルダ), ...]`` を返すもの（アカウントごとの合計も出す）
    """

    def __init__(self, projects_dir=CLAUDE_PROJECTS_DIR, week_rule_loader=None):
        self.projects_dir = projects_dir
        # 週の始まりの決めを返す関数（数えるたびに呼ぶ。None なら日曜 20:00 日本時間）
        self.week_rule_loader = week_rule_loader
        self._files = {}
        self._file_account = {}
        self._week_start = None
        self._snapshot = None
        self._context_cache = {}
        self._lock = threading.Lock()

    # --- 集計 ---------------------------------------------------------------

    def refresh(self, now=None):
        """今週に書かれた会話記録の増えた分を読み、集計の写しを作り直す。"""
        rule = None
        if self.week_rule_loader is not None:
            try:
                rule = self.week_rule_loader()
            except Exception as e:  # 設定の読み違いで集計を止めない
                print(f"[Usage] 週の始まりの設定を読めません: {e}", flush=True)
        start = week_start(
            datetime.fromtimestamp(now, JST) if now is not None else None, rule
        )
        start_ts = start.timestamp()
        if self._week_start != start_ts:
            # 週が替わったら数え直す
            self._files = {}
            self._week_start = start_ts

        for account, projects_dir in self._sources():
            pattern_main = os.path.join(projects_dir, "*", "*.jsonl")
            pattern_sub = os.path.join(projects_dir, "*", "*", "subagents", "*.jsonl")
            for path in glob.glob(pattern_main) + glob.glob(pattern_sub):
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                if stat.st_mtime < start_ts:
                    continue
                self._file_account[path] = account
                state = self._files.get(path)
                if state is None or stat.st_size < state.offset:
                    state = self._files[path] = _FileState()
                if stat.st_size > state.offset:
                    self._read_new(path, state, stat.st_size, start_ts)

        per_session = {}
        per_account = {}
        unknown = set()
        for path, state in self._files.items():
            owner = owner_session_id(path)
            entry = per_session.setdefault(owner, {"cost": 0.0, "tokens": 0})
            entry["cost"] += state.cost
            entry["tokens"] += state.tokens
            account = self._file_account.get(path)
            if account:
                per_account[account] = per_account.get(account, 0.0) + state.cost
            unknown |= state.unknown
        snapshot = {
            "week_start": start.isoformat(timespec="minutes"),
            "per_session": per_session,
            "per_account": per_account,
            "total_cost": sum(e["cost"] for e in per_session.values()),
            "total_tokens": sum(e["tokens"] for e in per_session.values()),
            "unknown_models": sorted(unknown),
            "refreshed_at": time.time() if now is None else now,
        }
        with self._lock:
            self._snapshot = snapshot
        return snapshot

    def _sources(self):
        """数える (アカウントの名前, projects フォルダ) の並び。1つの置き場だけなら名前は None。"""
        if callable(self.projects_dir):
            try:
                return list(self.projects_dir())
            except (
                Exception
            ) as e:  # 置き場の設定が読めなくても数えるのは止めない（前の分は残る）
                print(
                    f"[Usage] 会話記録の置き場を決められませんでした: {e}", flush=True
                )
                return []
        return [(None, self.projects_dir)]

    def _read_new(self, path, state, size, start_ts):
        try:
            with open(path, "rb") as f:
                f.seek(state.offset)
                chunk = f.read(size - state.offset)
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        for line in chunk[: end + 1].splitlines():
            # 応答の行だけを json として読む（記録の大半は道具の結果で、読むと重い）
            if b'"usage"' not in line or b'"assistant"' not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            found = usage_of(record)
            if not found:
                continue
            key, model, usage = found
            if key is not None:
                if key in state.seen:
                    continue
                state.seen.add(key)
            ts = _parse_ts(record.get("timestamp"))
            if ts is None or ts < start_ts:
                continue
            cost = cost_of(model, usage)
            if cost is None:
                state.unknown.add(model)
                cost = 0.0
            state.cost += cost
            state.tokens += tokens_of(usage)
        state.offset += end + 1

    def snapshot(self):
        """最後に作った集計の写し（まだ無ければ None）。"""
        with self._lock:
            return self._snapshot

    # --- 会話の長さ ---------------------------------------------------------

    def context_tokens(self, transcript_path):
        """会話記録の最後の応答が読んだ文脈の大きさ。読めなければ None。

        末尾だけを読む。大きさと更新時刻が変わらなければ前の結果を使う。
        """
        return self.context_info(transcript_path)[0]

    def context_info(self, transcript_path):
        """(最後の応答が読んだ文脈の大きさ, その応答のモデル名)。読めなければ (None, None)。

        モデル名は文脈の上限を決めるのに使う（session_activity.resolve_context_window）。
        """
        try:
            stat = os.stat(transcript_path)
        except (OSError, TypeError, ValueError):
            return None, None
        cache_key = (stat.st_size, stat.st_mtime)
        cached = self._context_cache.get(transcript_path)
        if cached and cached[0] == cache_key:
            return cached[1], cached[2]
        value = model = None
        try:
            with open(transcript_path, "rb") as f:
                f.seek(max(0, stat.st_size - CONTEXT_TAIL_BYTES))
                tail = f.read()
                value, model = _last_context(reversed(tail.splitlines()))
                if value is None and stat.st_size > CONTEXT_TAIL_BYTES:
                    # 末尾の窓に応答が無い（長い道具の結果や内部の記録に押し出された）ときは、
                    # 塊ごとに後ろ向きに先頭へ向けて探す（session_activity の読み方と同じ）
                    value, model = _last_context(
                        iter_lines_backward(f, 0, stat.st_size)
                    )
        except OSError:
            return None, None
        self._context_cache[transcript_path] = (cache_key, value, model)
        return value, model


# 後ろ向きに読む1回の大きさと、json として読む行の大きさの上限（応答の行はこれより短い）
BACKWARD_CHUNK_BYTES = 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024


def iter_lines_backward(f, low, size, chunk_bytes=BACKWARD_CHUNK_BYTES):
    """[low, size) の完全な行を、新しいもの（末尾）から順に返す。

    塊の境目で切れた行は前の塊とつなぐ。最後の改行より後（書きかけの行）は返さない。
    low は行の始まり（0 など）であること。
    """
    carry = b""
    pos = size
    seen_newline = False
    while pos > low:
        start = max(low, pos - chunk_bytes)
        f.seek(start)
        buf = f.read(pos - start) + carry
        pos = start
        if not seen_newline:
            cut = buf.rfind(b"\n")
            if cut < 0:
                carry = buf
                continue
            seen_newline = True
            buf = buf[: cut + 1]
        if start > low:
            head = buf.find(b"\n")
            if head < 0:
                carry = buf
                continue
            carry = buf[: head + 1]
            body = buf[head + 1 :]
        else:
            carry = b""
            body = buf
        for line in reversed(body.splitlines()):
            yield line


def _last_context(lines):
    """行（新しい順）から、最後の応答（サイドチェーンでない）の (文脈の大きさ, モデル名)。無ければ (None, None)。"""
    for line in lines:
        if len(line) > MAX_LINE_BYTES:
            continue
        if b'"usage"' not in line or b'"assistant"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("isSidechain"):
            continue
        found = usage_of(record)
        if found:
            # usage_of はモデル名の無い応答を claude-sonnet-5 とみなすので、記録にある名前だけを使う
            message = record.get("message") or {}
            model = (
                message.get("model") if isinstance(message, dict) else None
            ) or record.get("model")
            return context_of(found[2]), model
    return None, None


class SessionLineage:
    """プロセス（pid と開始時刻）ごとに、見たことのある会話の番号を覚える。

    /clear で会話の番号が変わっても、行の使用量に前の会話の分を含めるため。
    アプリを再起動しても失わないよう、ファイルに書く。
    """

    # 見かけなくなってから、これだけ経った記録は捨てる（週をまたいだら要らない）
    KEEP_SEC = 8 * 24 * 3600

    def __init__(self, path):
        # path は置き場か、使うたびに置き場を返す関数（試験が置き場を差し替えられるように・2026-11-02）
        self._path = path
        self._data = self._load()
        self._lock = threading.Lock()

    @property
    def path(self):
        return self._path() if callable(self._path) else self._path

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def key_for(session):
        return f"{session.get('pid')}:{session.get('started_at')}"

    def observe(self, sessions, now=None):
        """一覧で見た会話の番号を足す。変わったときだけ書き出す。"""
        now = time.time() if now is None else now
        changed = False
        with self._lock:
            for session in sessions:
                session_id = session.get("session_id")
                if not session_id:
                    continue
                entry = self._data.setdefault(
                    self.key_for(session), {"ids": [], "seen": now}
                )
                if session_id not in entry["ids"]:
                    entry["ids"].append(session_id)
                    changed = True
                if now - entry.get("seen", 0) > 3600:
                    changed = True
                entry["seen"] = now
            for key in [
                k
                for k, v in self._data.items()
                if now - v.get("seen", 0) > self.KEEP_SEC
            ]:
                del self._data[key]
                changed = True
            if changed:
                self._save()

    def session_ids(self, session):
        """そのプロセスで見た会話の番号（いまの番号を必ず含む）。"""
        with self._lock:
            ids = list(self._data.get(self.key_for(session), {}).get("ids", []))
        current = session.get("session_id")
        if current and current not in ids:
            ids.append(current)
        return ids

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"[Usage] 会話の番号の記録を書けませんでした: {e}", flush=True)


def _thresholds(settings):
    """色を変える目安を設定から読む。数でない・0 以下の値は既定に戻す（一覧を止めない）。"""
    settings = settings or {}

    def number(key, default, cast):
        try:
            value = cast(settings.get(key))
            return value if value > 0 else default
        except (TypeError, ValueError):
            return default

    return (
        number("usage_warn_share_percent", DEFAULT_WARN_SHARE_PERCENT, float),
        number("usage_warn_context_tokens", DEFAULT_WARN_CONTEXT_TOKENS, int),
    )


def describe(session, tracker, lineage, transcript_path, settings=None):
    """一覧の1行に付ける使用量（今週の推定額・割合・会話の長さ・目安超え）を作る。"""
    warn_share, warn_context = _thresholds(settings)
    context = tracker.context_tokens(transcript_path) if transcript_path else None
    snapshot = tracker.snapshot()
    result = {
        "week_cost": None,
        "week_tokens": None,
        "week_share": None,
        "context_tokens": context,
        "warn_usage": False,
        "warn_context": bool(context and context > warn_context),
    }
    if snapshot:
        per_session = snapshot["per_session"]
        cost = tokens = 0
        for session_id in lineage.session_ids(session):
            entry = per_session.get(session_id)
            if entry:
                cost += entry["cost"]
                tokens += entry["tokens"]
        total = snapshot["total_cost"]
        share = (cost / total * 100.0) if total > 0 else 0.0
        result.update(
            {
                "week_cost": round(cost, 2),
                "week_tokens": tokens,
                "week_share": round(share, 1),
                "warn_usage": share > warn_share,
            }
        )
    return result


def summary(tracker, settings=None):
    """一覧の上に出す今週の合計と目安。集計がまだなら None。"""
    snapshot = tracker.snapshot()
    if not snapshot:
        return None
    warn_share, warn_context = _thresholds(settings)
    return {
        "week_start": snapshot["week_start"],
        "total_cost": round(snapshot["total_cost"], 2),
        "per_account": {
            k: round(v, 2) for k, v in (snapshot.get("per_account") or {}).items()
        },
        "total_tokens": snapshot["total_tokens"],
        "unknown_models": snapshot["unknown_models"],
        "refreshed_at": snapshot["refreshed_at"],
        "warn_share_percent": warn_share,
        "warn_context_tokens": warn_context,
    }
