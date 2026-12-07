# -*- coding: utf-8 -*-
"""セッションが「自分を区切って」と頼める口（/clear の予約）。

セッションは自分のターンの中では作業中（busy）なので、send を自分宛てに呼ぶと
409 busy で止まる。そこで予約だけ受けてすぐ返し、そのセッションがターンを終えて
入力待ち（idle）が続いたところで、サーバ側から /clear と「引き継ぎを読んで続きから」を送る。

頼んだのが誰かは、申告ではなく接続から決める。127.0.0.1 へつないできた接続の
持ち主のプロセスを引き、その祖先をたどって最初に見つかった claude セッションを
「本人」とする（2026-10-12 実測: python ← bash ← … ← claude.exe とたどれ、
net_connections で接続の持ち主の pid が引ける）。サブエージェントのコマンドも同じ
claude.exe の子なので、加えて「本体の会話記録に、この道具を呼ぶ実行中の tool_use が
ある」ことを確かめる（サブエージェントの tool_use は subagents/ の別の記録に載る）。

予約の後に新しい仕事（人の発言・ほかのセッションからの連絡・タスクの通知）が
会話記録に載ったら、引き継ぎが古くなるので送らずに終える（superseded）。
送る直前の猶予は2段: 発火の時点から遡って10分以内に人の発言があれば入力待ちが60秒続くまで、
無ければ10秒で送る（grace_for・2026-11-21 依頼 e15c9ec5be35 の原文「発言がある時は1分、ないときは
10秒／発言がある時というのは、10分以内に会話していた場合」。前の「人の発言から10分は送らない」待ちは
原文と食い違うので外した。人と話している最中の予約は、人が話せば superseded で取りやめになる）。
人の発言は last_human_epoch の1か所で数える（会話記録の人の発言と 5002 の画面からの送信。
/clear の前の会話・同じ作業場の別のセッションも見る）。自動の区切り（auto_clear）は見分け
（is_human_utterance・screen_send_epochs）だけを共にし、いまの会話と画面の送信を見る。
人の書きかけは消さない（入力欄に文字があれば送らずに終える）。

予約はメモリにだけ置く（アプリが再起動すると待ち中の予約は消える。消えても
「区切られない」だけで害はない）。結果は RESULT_LOG に1行ずつ残す
（入力欄や画面の中身は残さない）。
"""

import datetime
import json
import math
import os
import re
import threading
import time

import psutil

import safe_console
import send_history
import session_manager as sm

# 入力待ちになってから送るまで、入力待ちが続いていることを確かめる秒数。
# ターンを終えた直後に Stop フックが差し戻して作業を続けることがあるため、
# 一瞬の idle では送らない。
IDLE_STABLE_SEC = 10

# 予約の待ちの上限（秒）。既定 30 分。呼ぶ側が wait_sec で替えられる（範囲内に丸める）
DEFAULT_WAIT_SEC = 1800
MIN_WAIT_SEC = 60
MAX_WAIT_SEC = 3600

# 状態を見に行く間隔（秒）
POLL_SEC = 1.0

# 引き継ぎファイルのパスの長さの上限（文字）。本文が貼り付け扱いになる長さ
# （sm.PASTE_THRESHOLD_CHARS）を超えないように抑える
HANDOFF_PATH_MAX_LEN = 680

# ドライブ文字で始まる Windows の絶対パスだけを受ける（UNC で外の共有へつなぎに行かない）
HANDOFF_PATH_PATTERN = re.compile(r"[A-Za-z]:[\\/]")
# Windows 以外（第2段の Linux 対応）では、/ で始まる POSIX の絶対パスも受ける（// で始まるものは受けない）。
# Windows では今までどおりドライブ文字で始まるものだけ（/foo は今のドライブの直下を指してしまうため）
POSIX_HANDOFF_PATH_PATTERN = re.compile(r"/(?![/\\])")
IS_POSIX = os.name != "nt"

# /clear の後に送る本文。{path} に引き継ぎファイルの絶対パスが入る
RESUME_TEXT = (
    "区切りの /clear が済みました。引き継ぎファイル「{path}」を読んで、"
    "続きから進めてください。"
)

# 自動の区切り（auto_clear）の依頼に応えた予約のときに送る本文。
# 引き継ぎにやりかけの作業があれば続けさせ、無ければ待たせる。以前は一律に待たせていたため、
# 枠切れで区切った子がやりかけを持ったまま止まり、枠が戻っても誰も続きを頼まなかった
# （2026-10-31 example-blog・管理役の依頼 a855c47ab3d7）。頭は変えないこと（AUTOMATED_PREFIXES は
# 「…済みました。」まで、auto_clear.RESUME_HEADS は「…引き継ぎファイル「」までで照合する。RESUME_TEXT も同じ）
AUTO_RESUME_TEXT = (
    "自動の区切りの /clear が済みました。引き継ぎファイル「{path}」を読み、"
    "やりかけの作業（人に止められたもの・返事待ちは除く）があれば続きから進めてください。"
    "無ければ次の依頼を待ってください。"
)

# 送る直前の猶予の2段（2026-11-16・ユーザーの依頼 e15c9ec5be35「直近10分に人の発言があれば1分・
# 無ければ10秒」）。入力待ちが IDLE_STABLE_SEC 続いた判定時点で、そのセッションに直近
# RECENT_HUMAN_WINDOW_SEC 以内の人の発言があれば、入力待ちが GRACE_RECENT_HUMAN_SEC 続くまで待つ
# （人がその窓で読んでいる・書き始める直前に区切らない。11-16 ある子）。値は設定で替えられる
# （grace_idle_sec・grace_recent_human_sec・recent_human_window_sec）
GRACE_RECENT_HUMAN_SEC = 60
RECENT_HUMAN_WINDOW_SEC = 600
# 長い猶予を選んだとき、待ちの上限を「猶予の終わり＋これ」まで延ばす（秒）
GRACE_DEADLINE_MARGIN_SEC = 5
# 5002 の画面から人が送った文を探す、送った履歴の末尾の大きさ（バイト）
SEND_HISTORY_TAIL_BYTES = 512 * 1024

# 子が自分で頼む区切りを断る作業場（設定 self_clear_refuse_projects・作業場のフォルダ名か名前）に返す文。
# 2026-11-29・依頼 9358567adc00（管理役の伝言 f0ae5719a92d）: ある子が自分で区切った回が 11-27 に40回で、
# 宣言の撤退の線「1日10回超」に当たったため。断った回は記録に outcome refused で残す（日ごとに数える）
REFUSED_PROJECT_TEXT = (
    "このプロジェクトは自分で区切りを頼めない設定です（claude-web-app の設定 self_clear_refuse_projects）。"
    "区切りは使わず、このまま作業を続けてください。文脈が足りなくなったら自動の要約に任せてください。"
    "依頼が片付くたびに区切る決まりがあっても、この作業場では打たなくてかまいません"
)
REFUSED_PROJECT_DETAIL = (
    "区切りの対象外のプロジェクト（設定 self_clear_refuse_projects）"
)

# 人の最後の発言から、これだけたつまでは自動の区切りを頼まない（秒・auto_clear の当たりで使う）。
# 頼んだ後の発火の猶予（grace_for）とは別の歯止め
HUMAN_QUIET_SEC = 600

# 本アプリが打鍵で送る自動の文の頭。会話記録には人の発言（origin.kind=human）として載るので
# （2026-10-20 実測: 全プロジェクトの会話記録で 407件すべて origin.kind=human）、人の発言から外す。
# 自動の区切りの依頼の頭は auto_clear.TRIGGER_TEXT（照合は先頭で行うので頭は変えない）
AUTOMATED_PREFIXES = (
    "区切りの /clear が済みました。",
    "自動の区切りの /clear が済みました。",
    "自動の区切りです。",
    # 止める前に子へ自分の Chrome のタブを閉じさせる文（session_manager.STOP_CLOSE_TABS_TEXT・README 5.32節）
    "止める前の準備です",
)

# --- 設定（config/settings.json）----------------------------------------------
# 引き継ぎファイルの名前・/clear の後の本文・区切りの依頼の文は設定で差し替えられる
# （作者のグローバル CLAUDE.md の習慣に左右されずに区切れるように・2026-11-15）。
# 既定は今までの値。本アプリの外からも読めるよう、ここで設定ファイルを直接読む
# （session_manager.inbox_enabled と同じ形。送るたび・記録の1件ごとに開き直さないよう覚える）
SETTINGS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "config", "settings.json"
)
# 設定ファイルの更新時刻を確かめる間隔（秒）。記録の1件ごとに stat しないため
SETTINGS_RECHECK_SEC = 2.0

DEFAULT_HANDOFF_FILE = "NOW.md"
DEFAULT_HANDOFF_FALLBACK = "README.md"
# 差し替えた文の頭（{path} 等の前）の最低の長さ（空白を除いた字数）。頭で自動の文を見分けるので、
# 短すぎると人の発言まで自動の文と取り違える
MIN_TEXT_HEAD_CHARS = 6


def _read_settings_file(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_settings_cache = {"path": None, "mtime": None, "checked": 0.0, "data": {}, "cfg": None}
_settings_lock = threading.Lock()


def reset_settings_cache():
    """覚えた設定を捨てる（試験用）。"""
    with _settings_lock:
        _settings_cache.update(path=None, mtime=None, checked=0.0, data={}, cfg=None)


def app_settings():
    """config/settings.json の中身（読めなければ空の dict）。

    更新時刻が変わったときだけ読み直す。確かめるのも SETTINGS_RECHECK_SEC に1回まで
    （置き場 SETTINGS_FILE が替われば、すぐ読み直す）。
    """
    path = SETTINGS_FILE
    now = time.monotonic()
    with _settings_lock:
        cache = _settings_cache
        if cache["path"] == path and now - cache["checked"] < SETTINGS_RECHECK_SEC:
            return cache["data"]
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = None
        if cache["path"] != path or cache["mtime"] != mtime:
            cache["data"] = _read_settings_file(path) if mtime is not None else {}
            cache["mtime"] = mtime
            cache["path"] = path
            cache["cfg"] = None
        cache["checked"] = now
        return cache["data"]


def _valid_file_name(value):
    """作業場の直下に置くファイルの名前として使えるか（区切り・.. ・制御文字を含まない）。"""
    return (
        isinstance(value, str)
        and value.strip() == value
        and value not in ("", ".", "..")
        and not any(ch in value for ch in '/\\:*?"<>|')
        and not any(ord(ch) < 32 for ch in value)
        and len(value) <= 100
    )


def _text_head(template, marks):
    """文のうち、最初の置き換えの印（marks のどれか）より前。印が無ければ全体。"""
    cut = len(template)
    for mark in marks:
        found = template.find(mark)
        if found >= 0:
            cut = min(cut, found)
    return template[:cut]


def _seconds(settings, key, default, warnings):
    """秒数の設定を読む（0 以上の数。NaN・負・数でない値は既定に戻し、理由を warnings に足す）。"""
    if key not in settings:
        return default
    try:
        value = float(settings.get(key))
        if not (value >= 0 and math.isfinite(value)):  # NaN・負・無限大は既定
            raise ValueError
    except (TypeError, ValueError):
        warnings.append(f"{key} が使えないので既定の秒数（{default}）を使います")
        return default
    return value


def _template(settings, key, default, required, marks, warnings):
    """差し替えの文を読む。使えなければ既定に戻し、理由を warnings に足す。

    required: 文に入っていなければならない印のどれか（例 ("{path}",)）
    """
    value = settings.get(key)
    if value is None or value == default:
        return default
    if not isinstance(value, str) or not value.strip():
        warnings.append(f"{key} が文字列でないか空なので既定の文を使います")
        return default
    if not any(mark in value for mark in required):
        warnings.append(f"{key} に {'か '.join(required)} が無いので既定の文を使います")
        return default
    head = _text_head(value, marks).strip()
    if len(head) < MIN_TEXT_HEAD_CHARS:
        warnings.append(
            f"{key} の頭（{marks[0]} 等より前）が {MIN_TEXT_HEAD_CHARS} 字より短いので既定の文を使います"
            "（頭で自動の文を見分けるため）"
        )
        return default
    return value


# 区切りの依頼の文で使える置き換えの印（auto_clear.trigger_text が埋める）
REQUEST_TEXT_MARKS = (
    "{command}",
    "{python}",
    "{tool}",
    "{port}",
    "{handoff}",
    "{handoff_file}",
)


def text_config(settings=None):
    """引き継ぎの名前・本文・依頼の文などの設定を、使える形にそろえて返す。

    settings を省くと config/settings.json を読む（覚えた値を返す）。おかしな値は既定に戻し、
    理由を warnings に入れる（区切りの流れは止めない）。

    Returns:
        dict: handoff_file / handoff_fallback（None なら後ろ盾なし）/ create_handoff_file /
        resume_text / auto_resume_text（{path} に引き継ぎのパス）/ request_text /
        request_background_text（{count}）/ idle_stable_sec（人の発言が無いときの猶予）/
        grace_recent_human_sec / recent_human_window_sec / automated_prefixes /
        resume_heads / warnings
    """
    if settings is None:
        data = app_settings()
        with _settings_lock:
            if _settings_cache["cfg"] is not None and _settings_cache["data"] is data:
                return _settings_cache["cfg"]
        cfg = _build_text_config(data)
        with _settings_lock:
            if _settings_cache["data"] is data:
                _settings_cache["cfg"] = cfg
        return cfg
    return _build_text_config(settings if isinstance(settings, dict) else {})


def _build_text_config(settings):
    # 依頼の文の既定は auto_clear にある（循環を避けて遅れて読む）
    import auto_clear

    warnings = []
    handoff_file = settings.get("handoff_file", DEFAULT_HANDOFF_FILE)
    if not _valid_file_name(handoff_file):
        warnings.append(
            f"handoff_file={handoff_file!r} はファイルの名前として使えないので "
            f"{DEFAULT_HANDOFF_FILE} を使います"
        )
        handoff_file = DEFAULT_HANDOFF_FILE
    fallback = settings.get("handoff_fallback", DEFAULT_HANDOFF_FALLBACK)
    if fallback in (None, "", False):
        # 空にすると後ろ盾なし（引き継ぎファイルが無いか空なら断る）
        fallback = None
    elif not _valid_file_name(fallback):
        warnings.append(
            f"handoff_fallback={fallback!r} はファイルの名前として使えないので "
            f"{DEFAULT_HANDOFF_FALLBACK} を使います"
        )
        fallback = DEFAULT_HANDOFF_FALLBACK
    if fallback is not None and fallback.lower() == handoff_file.lower():
        fallback = None
    resume_text = _template(
        settings,
        "self_clear_resume_text",
        RESUME_TEXT,
        ("{path}",),
        ("{path}",),
        warnings,
    )
    auto_resume_text = _template(
        settings,
        "self_clear_auto_resume_text",
        AUTO_RESUME_TEXT,
        ("{path}",),
        ("{path}",),
        warnings,
    )
    request_text = _template(
        settings,
        "auto_clear_request_text",
        auto_clear.TRIGGER_TEXT,
        ("{command}", "{tool}"),
        REQUEST_TEXT_MARKS,
        warnings,
    )
    background_text = settings.get(
        "auto_clear_request_background_text", auto_clear.TRIGGER_BACKGROUND_TEXT
    )
    if not isinstance(background_text, str):
        warnings.append(
            "auto_clear_request_background_text が文字列でないので既定の文を使います"
        )
        background_text = auto_clear.TRIGGER_BACKGROUND_TEXT
    # 人の発言が無いときの猶予。grace_idle_sec が無ければ前からの self_clear_idle_stable_sec を読む
    idle_key = (
        "grace_idle_sec"
        if "grace_idle_sec" in settings
        else "self_clear_idle_stable_sec"
    )
    idle_stable = _seconds(settings, idle_key, IDLE_STABLE_SEC, warnings)
    grace_recent = _seconds(
        settings, "grace_recent_human_sec", GRACE_RECENT_HUMAN_SEC, warnings
    )
    recent_window = _seconds(
        settings, "recent_human_window_sec", RECENT_HUMAN_WINDOW_SEC, warnings
    )
    # 自動の文の頭: 既定の頭に、差し替えた文の頭を足す（過去の会話記録の既定の文も見分け続ける）
    prefixes = list(AUTOMATED_PREFIXES)
    for text, marks in (
        (resume_text, ("{path}",)),
        (auto_resume_text, ("{path}",)),
        (request_text, REQUEST_TEXT_MARKS),
    ):
        head = _text_head(text, marks).lstrip()
        if head and not head.startswith(tuple(prefixes)):
            prefixes.append(head)
    heads = [RESUME_TEXT.split("{path}")[0], AUTO_RESUME_TEXT.split("{path}")[0]]
    for text in (resume_text, auto_resume_text):
        head = text.split("{path}")[0].lstrip()
        if head not in heads:
            heads.append(head)
    return {
        "handoff_file": handoff_file,
        "handoff_fallback": fallback,
        "create_handoff_file": settings.get("create_handoff_file", True) is not False,
        "resume_text": resume_text,
        "auto_resume_text": auto_resume_text,
        "request_text": request_text,
        "request_background_text": background_text,
        "idle_stable_sec": idle_stable,
        "grace_recent_human_sec": grace_recent,
        "recent_human_window_sec": recent_window,
        "refuse_projects": _project_names(
            settings, "self_clear_refuse_projects", warnings
        ),
        "automated_prefixes": tuple(prefixes),
        "resume_heads": tuple(heads),
        "warnings": warnings,
    }


def _project_names(settings, key, warnings):
    """作業場のフォルダ名か名前の並び（小文字・重なりなし・並べた tuple）。並びでなければ空。"""
    value = settings.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        warnings.append(f"{key} が名前の並びでないので空として扱います")
        return ()
    return tuple(
        sorted({n.strip().lower() for n in value if isinstance(n, str) and n.strip()})
    )


def automated_prefixes():
    """本アプリが打鍵で送る自動の文の頭（既定の頭と、設定で差し替えた文の頭）。"""
    return text_config()["automated_prefixes"]


def resume_heads():
    """/clear の後に送る本文の頭（既定の2つと、設定で差し替えた文の頭）。"""
    return text_config()["resume_heads"]


def handoff_names(settings=None):
    """--handoff を省いたときに探す引き継ぎファイル [(名前, 出どころ)]（前から順に）。

    出どころは今までどおり "now"（handoff_file）/ "readme"（handoff_fallback）。
    """
    cfg = text_config(settings)
    names = [(cfg["handoff_file"], "now")]
    if cfg["handoff_fallback"]:
        names.append((cfg["handoff_fallback"], "readme"))
    return tuple(names)


def fill_path(template, path):
    """本文の {path} に引き継ぎのパスを入れる（ほかの { } はそのまま残す）。"""
    return template.replace("{path}", str(path))


def resume_text_for(path, auto=False):
    """/clear の後に送る本文。差し替えた文が長すぎて貼り付け扱いになるなら既定の文に戻す。"""
    cfg = text_config()
    template = cfg["auto_resume_text"] if auto else cfg["resume_text"]
    default = AUTO_RESUME_TEXT if auto else RESUME_TEXT
    text = fill_path(template, path)
    if template != default and len(text) > sm.PASTE_THRESHOLD_CHARS:
        safe_console.say(
            f"[SelfClear] 設定の本文が {sm.PASTE_THRESHOLD_CHARS} 字を超えるので既定の文で送ります",
            flush=True,
        )
        text = fill_path(default, path)
    return text


# /clear だけ済んで本文が届かなかったとき、本文だけを送り直す回数
RESEND_ATTEMPTS = 3
# /clear だけ済んだとき、待ちの上限を「いま＋入力待ちの猶予＋これ」まで延ばす（秒）
RESEND_DEADLINE_MARGIN_SEC = 60

# 本体の会話記録に、この道具を呼ぶ tool_use があるかを探す範囲（末尾のバイト数）と、
# 道具を呼ぶコマンドの目印
TRANSCRIPT_TAIL_BYTES = 512 * 1024
TOOL_MARKER = "request_self_clear"
# 道具を呼ぶコマンドだけを数える（grep などで名前を含むだけのコマンドを数えると、
# サブエージェントの呼び出しが本体の別のコマンドの間にすり抜ける・評価役の指摘）。
# 数えるのは次の2つの形:
#   (a) 道具の名前の後に --handoff か --cancel が続く
#   (b) 行頭かシェルの区切り（; & | ( の後）か代入（$out = の後）で python（python3 も）を起こして
#       道具の .py を渡し、その後が行末・「--」で始まる引数・シェルの区切りやリダイレクト
#       （; & | < > ) 2> *>）・# のコメントだけ
#       （--handoff を省いて既定の引き継ぎ NOW.md / README.md を使う呼び出し。
#       子の約4件に1件（会話記録の60件中16件）が `…; echo "exit=$?"` の形で打つため、区切りの後ろは許す・評価役の指摘）
TOOL_CALL_RE = re.compile(
    re.escape(TOOL_MARKER)
    + r"\S*\s[^\n]*?--(?:handoff|cancel)\b"
    + r"|(?:^|[;&|(=])[ \t]*[\"']?[^\s\"';&|=]*python(?:3[\d.]*)?(?:\.exe)?[\"']?[ \t]+"
    + r"[\"']?(?:[^\s\"']*[\\/])?"
    + re.escape(TOOL_MARKER)
    + r"\.py[\"']?(?=[ \t]*(?:\r?$|--|[;&|<>)#]|\d>|\*>))",
    re.IGNORECASE | re.MULTILINE,
)

# --handoff を省いたときに、会話の cwd の直下から探す引き継ぎファイルの既定（前から順に）。
# NOW.md が管理側の役とそろえた置き場（2026-10-17 利用者の依頼）。
# README.md は移行中の子が区切りを断られないための後ろ盾。
# 設定 handoff_file / handoff_fallback で替えられる（使うのは handoff_names()）
DEFAULT_HANDOFF_NAMES = (("NOW.md", "now"), ("README.md", "readme"))
COMMAND_TOOLS = ("Bash", "PowerShell")

# 本体の tool_use が記録に書き出されるのを待つ上限と間隔（秒）
MAIN_CHECK_WAIT_SEC = 3.0
MAIN_CHECK_POLL_SEC = 0.3

# 結果の記録（1行1件の JSON）。待ち中の予約の一覧は status() で見る
RESULT_LOG = os.path.join(sm.APP_STATE_DIR, "self_clear.log.jsonl")

# 記録が大きくなりすぎたら、1世代だけ残して作り直す（バイト）
RESULT_LOG_MAX_BYTES = 1024 * 1024

# 直近の結果をメモリにも残す件数（status() で返す）
RECENT_LIMIT = 50

# 記録に残す説明の長さの上限（文字）。入力欄・画面の中身はこの前で切る
DETAIL_MAX_LEN = 300
DETAIL_CUT_MARKERS = ("入力欄: ", "画面の末尾:")

# 祖先をたどる段数の上限（輪になった親子関係で止まらないため）
MAX_ANCESTRY_DEPTH = 64

LOOPBACK_ADDRESSES = ("127.0.0.1", "::1", "::ffff:127.0.0.1")

# 応答・記録に出す予約の項目（見張りの内部の値は出さない）
PUBLIC_KEYS = (
    "pid",
    "create_time",
    "session_id",
    "name",
    "cwd",
    "managed",
    "handoff",
    "handoff_source",
    "requested_at",
    "deadline",
    "auto",
    # 送る直前に選んだ猶予（秒）と、そのとき見た直近の人の発言の時刻（無ければ None）。
    # 2段の効き目を数えるため記録に残す（2026-11-21・依頼 e15c9ec5be35。前の quiet_until の代わり）
    "grace_sec",
    "last_human_at",
)


class SelfClearError(Exception):
    """予約を受けられないとき。code は REST の応答の code に使う。"""

    def __init__(self, message, code="failed", status=400):
        super().__init__(message)
        self.code = code
        self.status = status


_lock = threading.Lock()
# pid（文字列）→ 予約。待ち中のものだけを置く
_pending = {}
_recent = []
# pid（文字列）→ 自動の区切りの依頼を送った会話 {session_id, until, sent_at}。
# この会話から予約が来たら、/clear の後の本文を AUTO_RESUME_TEXT にする
_auto_expected = {}


def expect_auto(pid, session_id, until):
    """自動の区切りの依頼を送る会話に印を置く（送る前に呼ぶ）。"""
    with _lock:
        _auto_expected[str(pid)] = {
            "pid": int(pid),
            "session_id": session_id,
            "until": float(until),
            "sent_at": _now_text(),
        }


def drop_auto(pid, session_id):
    """送れなかったときに印を外す。"""
    with _lock:
        entry = _auto_expected.get(str(pid))
        if entry and entry["session_id"] == session_id:
            _auto_expected.pop(str(pid))


# 待ちの上限を過ぎた印を、遅れて来る予約のためにさらに残しておく秒数
AUTO_LATE_KEEP_SEC = 6 * 3600


def pop_expired_auto(now=None):
    """待ちの上限を過ぎても予約が来なかった印を、一度だけ返す（「予約なし」の記録用）。

    印そのものは AUTO_LATE_KEEP_SEC 残す（上限の後に来た予約も自動の区切りとして扱い、
    /clear の後に「続きから進めて」を送って作業を再開させないため）。
    """
    now = time.time() if now is None else now
    with _lock:
        expired = [
            e
            for e in _auto_expected.values()
            if e["until"] <= now and not e.get("late")
        ]
        for entry in expired:
            entry["late"] = True
        for key in [
            k
            for k, e in _auto_expected.items()
            if e["until"] + AUTO_LATE_KEEP_SEC <= now
        ]:
            _auto_expected.pop(key)
    return [dict(e) for e in expired]


def auto_expectations():
    """予約を待っている自動の区切りの依頼の一覧（GET 用。late は待ちの上限を過ぎたもの）。"""
    with _lock:
        return [
            {k: v for k, v in e.items() if k != "until"}
            for e in _auto_expected.values()
        ]


def _claim_auto(pid, session_id):
    """この予約が自動の区切りの依頼に応えたものか（そうなら印を外して True）。_lock の中で呼ぶ。"""
    entry = _auto_expected.get(str(pid))
    if (
        entry
        and entry["session_id"] == session_id
        and entry["until"] + AUTO_LATE_KEEP_SEC > time.time()
    ):
        _auto_expected.pop(str(pid))
        return True
    return False


def _now_text():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _epoch_text(epoch):
    return datetime.datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


def _public(reservation):
    return {k: reservation.get(k) for k in PUBLIC_KEYS}


def caller_pid(remote_addr, remote_port, server_port):
    """接続の持ち主のプロセスの pid を返す（引けなければ None）。

    127.0.0.1 からの接続だけを扱う。呼んだ側の端点が (remote_addr, remote_port)、
    こちら側の端点のポートが server_port で、両端ともループバックの TCP 接続を探す。
    """
    if remote_addr not in LOOPBACK_ADDRESSES:
        return None
    try:
        remote_port = int(remote_port)
        server_port = int(server_port)
    except (TypeError, ValueError):
        return None
    own = os.getpid()
    try:
        connections = psutil.net_connections(kind="tcp")
    except psutil.Error:
        return None
    for conn in connections:
        if not conn.laddr or not conn.raddr or not conn.pid or conn.pid == own:
            continue
        if (
            conn.laddr.port == remote_port
            and conn.raddr.port == server_port
            and conn.laddr.ip in LOOPBACK_ADDRESSES
            and conn.raddr.ip in LOOPBACK_ADDRESSES
        ):
            return conn.pid
    return None


def find_session_ancestor(pid):
    """pid の祖先（自分を含む）をたどり、最初に見つかった稼働中の claude セッションを返す。

    pid の使い回しで別のプロセスを親と取り違えないよう、親の開始時刻が子より後なら
    そこで打ち切る。

    Returns:
        dict | None: ~/.claude/sessions/<pid>.json の中身（見つからなければ None）
    """
    try:
        proc = psutil.Process(int(pid))
    except (psutil.Error, TypeError, ValueError):
        return None
    for _ in range(MAX_ANCESTRY_DEPTH):
        state = sm._read_state(proc.pid)
        if state and sm.is_session_alive(state):
            return state
        try:
            parent = proc.parent()
            if parent is None or parent.create_time() > proc.create_time():
                return None
        except psutil.Error:
            return None
        proc = parent
    return None


def _iter_records(path, offset=0):
    """会話記録を offset から読み、(記録, 読み終えた位置) を返す。

    書きかけの最後の行は読まずに残す（次に続きから読むため）。offset が 0 より大きい
    途中の位置なら、最初の改行までは前の行の残りとして読み飛ばす。
    """
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    chunk = data[: end + 1]
    records = []
    for line in chunk.splitlines():
        try:
            records.append(json.loads(line.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            continue
    return records, offset + end + 1


def _tail_records(session_id):
    """本体の会話記録の末尾（TRANSCRIPT_TAIL_BYTES）の記録を返す。"""
    records = []
    for path in sm._transcript_paths(session_id):
        try:
            start = max(0, os.path.getsize(path) - TRANSCRIPT_TAIL_BYTES)
        except OSError:
            continue
        found, _ = _iter_records(path, start)
        records.extend(found)
    return records


def _content(record):
    return (record.get("message") or {}).get("content")


def main_transcript_runs_tool(session_id):
    """本体の会話記録に、この道具を呼んでいて結果がまだ無い tool_use があるか。

    サブエージェントの tool_use は本体の記録には載らないので、サブエージェントから
    打たれた予約はここで見分けられる（2026-10-12 実測: 本体のコマンドの tool_use は
    実行の前に記録に載り、結果の tool_result は実行の後に載る）。
    """
    running = set()
    for record in _tail_records(session_id):
        content = _content(record)
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") in COMMAND_TOOLS:
                command = str((block.get("input") or {}).get("command") or "")
                if TOOL_CALL_RE.search(command):
                    running.add(block.get("id"))
            elif block.get("type") == "tool_result":
                running.discard(block.get("tool_use_id"))
    return bool(running)


def is_new_work(record):
    """会話記録の1件が、予約の後に来た新しい仕事（人・ほかのセッション・通知）か。

    実測（2026-10-12）: 人の発言は origin.kind=human、ほかのセッションからの連絡は
    origin.kind=peer、タスクの通知は origin.kind=task-notification の user の記録。
    ツールの結果は origin の無い tool_result だけの記録、スキルの読み込みは isMeta。
    /clear などのローカルのコマンドの記録（<command-name> 等で始まる）と、自動の要約
    （isCompactSummary・isVisibleInTranscriptOnly。origin も isMeta も無い）は数えない
    （区切りたいほど文脈が大きいときにちょうど要約が走るため。2026-10-12 評価役の指摘）。
    作業中に届いてターンの途中に吸い込まれたもの（attachment の queued_command。origin が
    あるもの・タスクの通知）も数える（予約から終わるまでの間に人が話したときに取りやめるため）。
    本アプリが打鍵で送る自動の文（AUTOMATED_PREFIXES）は数えない（/clear の後に送り直した
    本文で取りやめにしないため）。
    """
    queued = _queued_prompt(record)
    if queued is not None:
        prompt = queued.get("prompt")
        if _is_automated(prompt):
            return False
        return bool(queued.get("origin")) or "<task-notification" in _prompt_text(
            prompt
        )
    if record.get("type") != "user":
        return False
    if record.get("isCompactSummary") or record.get("isVisibleInTranscriptOnly"):
        return False
    content = _content(record)
    if _is_automated(content):
        return False
    if isinstance(content, list) and all(
        isinstance(c, dict) and c.get("type") == "tool_result" for c in content
    ):
        return False
    if record.get("origin"):
        return True
    if record.get("isMeta"):
        return False
    if isinstance(content, str) and content.lstrip().startswith(
        ("<command-", "<local-command")
    ):
        return False
    return bool(content)


def _new_work_since(session_id, offsets):
    """offsets（パス→位置）から後ろに新しい仕事が載ったか。offsets は読んだ分だけ進める。"""
    found = False
    for path in sm._transcript_paths(session_id):
        records, offsets[path] = _iter_records(path, offsets.get(path, 0))
        if any(is_new_work(r) for r in records):
            found = True
    return found


def _prompt_text(content):
    """user の記録の本文（文字列か、text の部品をつないだもの）。"""
    if isinstance(content, list):
        return " ".join(
            str(c.get("text") or "")
            for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        )
    return str(content or "")


def _queued_prompt(record):
    """作業中に届いてターンの途中に吸い込まれた発言（attachment の queued_command）なら、その中身。

    実測（2026-10-17）: 子の作業中に人が打った文は user の記録にならず、
    {"type": "attachment", "attachment": {"type": "queued_command", "prompt": …,
    "origin": {"kind": "human"}, "timestamp": …}} の形でだけ載る。違えば None。
    """
    if record.get("type") != "attachment":
        return None
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    return attachment


def _is_automated(content):
    """本アプリが打鍵で送った自動の文か（頭の文で見分ける。設定で差し替えた文の頭も認める）。"""
    return _prompt_text(content).lstrip().startswith(automated_prefixes())


def is_human_utterance(record):
    """会話記録の1件が人の発言か（origin.kind=human で、本アプリの自動の文でないもの）。

    user の記録と、作業中に吸い込まれた発言（attachment の queued_command）の両方を見る。
    本アプリが打鍵で送る文（/clear の後の本文・自動の区切りの依頼）も origin.kind=human で
    載るので、頭の文（AUTOMATED_PREFIXES）で外す。他のセッションからの指示の貼り付け（前置きつき）と、
    予定や道具が send_to_session で送る文（【定期実行】・【日課 タスクN】など）は数える
    （人の依頼の中継・区切りが最大10分遅れるだけで止まり続けはしないため）。
    """
    if record.get("isSidechain"):
        return False
    queued = _queued_prompt(record)
    if queued is not None:
        origin, content = queued.get("origin"), queued.get("prompt")
    elif record.get("type") == "user":
        origin, content = record.get("origin"), _content(record)
    else:
        return False
    if (origin or {}).get("kind") != "human":
        return False
    return not _is_automated(content)


def human_utterance_epoch(record):
    """人の発言なら、人が打った時刻の epoch 秒（人の発言でない・時刻が読めなければ None）。

    吸い込まれた発言は attachment.timestamp（人が打った時刻）を先に見る。
    """
    if not is_human_utterance(record):
        return None
    queued = _queued_prompt(record)
    if queued is not None and queued.get("timestamp"):
        at = record_epoch(queued)
        if at is not None:
            return at
    return record_epoch(record)


def record_epoch(record):
    """記録の timestamp（ISO 8601）の epoch 秒（読めなければ None）。"""
    try:
        return datetime.datetime.fromisoformat(
            str(record.get("timestamp")).replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError):
        return None


def _human_epochs_in(path, since=None):
    """会話記録の1本から、人の発言の時刻を返す（since があればそれ以後だけ・「human」を含む行だけを読む）。

    末尾だけを見ると、道具の大きな結果が続いたときに10分以内の発言を見落とすので、記録を全部読む。
    """
    found = []
    try:
        f = open(path, "rb")
    except OSError:
        return found
    with f:
        for line in f:
            if b"human" not in line:
                continue
            try:
                record = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            at = human_utterance_epoch(record)
            if at is not None and (since is None or at >= since):
                found.append(at)
    return found


def _recent_transcripts(session_id, since):
    """いまの会話の記録と、同じフォルダで since 以後に書かれた会話の記録のパス。

    /clear の前の会話（同じプロセスの前の会話番号）の人の発言も拾うため、フォルダごと見る
    （11-16 ある子: 人の発言は /clear の前の会話に載っていた）。同じ作業場で動く別のセッションの
    発言も拾うが、待ちが長くなるだけ（安全側）。サブエージェントの記録（<id>/subagents/）は見ない。
    """
    paths = list(sm._transcript_paths(session_id))
    for folder in {os.path.dirname(p) for p in paths}:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            path = os.path.join(folder, name)
            if not name.endswith(".jsonl") or path in paths:
                continue
            try:
                if os.path.getmtime(path) >= since:
                    paths.append(path)
            except OSError:
                continue
    return paths


# 送った履歴から拾った画面の送信の覚え（ファイルの大きさと更新時刻が変わったときだけ読み直す。
# 自動の区切りの見回りが全部の子について毎回引くため）
_screen_cache = {"key": None, "by_pid": {}}
_screen_lock = threading.Lock()


def _read_screen_sends(path):
    """送った履歴の末尾から、画面（source=screen）の宛先1つの送信を pid → [epoch 秒] にまとめる。"""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - SEND_HISTORY_TAIL_BYTES))
            data = f.read()
    except OSError:
        return {}
    by_pid = {}
    for line in data.splitlines():
        if b'"screen"' not in line:
            continue
        try:
            entry = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict) or entry.get("source") != "screen":
            continue
        # 宛先が1つの送信（target が dict）だけを見る。一斉指示（target は名前の並び）は数えない。
        # 許可カードへの答え・起動・再開など入力欄の文でない画面の操作も、人がそこに居る印として数える（安全側）
        target = entry.get("target")
        if not isinstance(target, dict):
            continue
        try:
            pid = int(target.get("pid"))
            at = datetime.datetime.fromisoformat(str(entry.get("ts"))).timestamp()
        except (TypeError, ValueError):
            continue
        by_pid.setdefault(pid, []).append(at)
    return by_pid


def screen_send_epochs(pid):
    """5002 の画面から人がこの pid へ送った時刻の一覧（送った履歴の source=screen）。

    受け箱で届く文は会話記録に origin.kind=plugin で載り、人の送信と機械の送り込みを
    会話記録だけでは見分けられない（2026-11-16 実測）。画面の送信には目印のヘッダーが付き、
    送った履歴に source=screen で残るので、こちらで数える（管理役・道具の送信は api・machine:*）。
    送った履歴は今のファイルの末尾（SEND_HISTORY_TAIL_BYTES）だけを見る。
    """
    path = send_history.HISTORY_FILE
    try:
        stat = os.stat(path)
        key = (path, stat.st_size, stat.st_mtime_ns)
    except OSError:
        return []
    with _screen_lock:
        if _screen_cache["key"] != key:
            _screen_cache["by_pid"] = _read_screen_sends(path)
            _screen_cache["key"] = key
        try:
            return list(_screen_cache["by_pid"].get(int(pid), ()))
        except (TypeError, ValueError):
            return []


def last_human_epoch(session_id, pid=None, since=None, until=None):
    """そのセッションへ人が発言した最後の時刻（epoch 秒・無ければ None）。人の発言の見分けはここ1か所。

    送る直前の猶予が使う（自動の区切りは見分けの部品だけを使う）。
    数えるもの: 会話記録の人の発言（is_human_utterance。origin.kind=human・吸い込まれた発言で、
    本アプリの自動の文でないもの）と、pid を渡せば 5002 の画面から人が送った文（screen_send_epochs）。
    管理役・道具・ほかのセッションの送り込み・タスクの通知・一斉指示は数えない。

    Args:
        session_id: いまの会話の番号
        pid: セッションのプロセスの番号（省くと画面の送信を見ない）
        since: これより前の発言は数えない。渡すと、同じフォルダで since 以後に書かれた会話
            （/clear の前の会話）も見る。省くといまの会話だけを全部読む
        until: これより後の発言は数えない
    """
    if since is None:
        paths = list(sm._transcript_paths(session_id))
    else:
        paths = _recent_transcripts(session_id, since)
    epochs = []
    for path in paths:
        epochs.extend(_human_epochs_in(path, since))
    if pid is not None:
        epochs.extend(
            at for at in screen_send_epochs(pid) if since is None or at >= since
        )
    if until is not None:
        epochs = [at for at in epochs if at <= until]
    return max(epochs) if epochs else None


def grace_for(
    last_human,
    now,
    idle_stable_sec,
    recent_sec=GRACE_RECENT_HUMAN_SEC,
    window_sec=RECENT_HUMAN_WINDOW_SEC,
):
    """送る直前の猶予（秒）。発火の時点 now から遡って window_sec 以内に人の発言があれば
    max(recent_sec, idle_stable_sec)、無ければ idle_stable_sec（既定は60秒と10秒）。

    Args:
        last_human: 人の最後の発言の時刻（epoch 秒・無ければ None）
        now: 発火の時刻（epoch 秒）
        idle_stable_sec: 短い方の猶予（設定 grace_idle_sec）
        recent_sec: 長い方の猶予（設定 grace_recent_human_sec）
        window_sec: 直近とみなす幅（設定 recent_human_window_sec）
    """
    if last_human is not None and now - last_human <= window_sec:
        return max(recent_sec, idle_stable_sec)
    return idle_stable_sec


def _choose_grace(reservation, session_id, now):
    """送る直前の猶予（秒）と、直近の人の発言の時刻（無ければ None）を選ぶ。"""
    short = reservation.get("idle_stable_sec", IDLE_STABLE_SEC)
    recent = reservation.get("grace_recent_human_sec", GRACE_RECENT_HUMAN_SEC)
    window = reservation.get("recent_human_window_sec", RECENT_HUMAN_WINDOW_SEC)
    since = now - window
    try:
        last_human = last_human_epoch(
            session_id, pid=reservation["pid"], since=since, until=now
        )
    except Exception as e:  # 読めなくても区切りの流れは止めない（長い方の猶予にする）
        safe_console.say(
            f"[SelfClear] 人の発言を確かめられませんでした（長い猶予にします）: {e}",
            flush=True,
        )
        return max(short, recent), None
    return grace_for(last_human, now, short, recent, window), last_human


def validate_handoff(path):
    """引き継ぎファイルのパスを確かめ、絶対パスにそろえて返す。

    Windows ではドライブ文字で始まる絶対パスだけ、Windows 以外では / で始まる POSIX の
    絶対パスも受ける（// で始まるもの・UNC は受けない）。

    Raises:
        SelfClearError: 文字列でない・絶対パスでない・制御文字を含む・
            長すぎる・ファイルが無い
    """
    if not isinstance(path, str) or not path.strip():
        raise SelfClearError("引き継ぎファイルのパス（handoff）を指定してください")
    path = path.strip()
    if len(path) > HANDOFF_PATH_MAX_LEN:
        raise SelfClearError(
            f"引き継ぎファイルのパスが長すぎます（上限 {HANDOFF_PATH_MAX_LEN} 文字）"
        )
    if any(ord(ch) < 32 for ch in path):
        raise SelfClearError("引き継ぎファイルのパスに改行などの制御文字は使えません")
    if not is_absolute_handoff(path):
        if IS_POSIX:
            raise SelfClearError(
                "引き継ぎファイルは / で始まる絶対パス（例 /home/me/work/handoff.md）で"
                f"指定してください: {path}"
            )
        raise SelfClearError(
            "引き継ぎファイルはドライブ文字で始まる絶対パス（例 C:/work/handoff.md）で"
            f"指定してください: {path}"
        )
    path = os.path.normpath(path)
    if not os.path.isfile(path):
        raise SelfClearError(f"引き継ぎファイルが見つかりません: {path}")
    return path


def is_absolute_handoff(path):
    """引き継ぎのパスとして受ける絶対パスの形か（Windows はドライブ文字、ほかは POSIX も）。"""
    if HANDOFF_PATH_PATTERN.match(path):
        return True
    return IS_POSIX and bool(POSIX_HANDOFF_PATH_PATTERN.match(path))


def _has_text(path):
    """ファイルに空白以外の文字があるか。読めないときは「ある」とみなす（従来どおり選ぶ）。"""
    try:
        with open(path, "rb") as f:
            # 先頭だけで足りる（空かどうかを見るだけ。大きな引き継ぎを全部読まない）
            head = f.read(4096)
    except OSError:
        return True
    # UTF-8 の BOM だけのファイルも空とみなす
    return bool(head.lstrip(b"\xef\xbb\xbf").strip())


def default_handoff(cwd):
    """--handoff を省いたときの引き継ぎファイルを、会話の cwd の直下から選ぶ。

    設定 handoff_file（既定 NOW.md）があればそれ、無く handoff_fallback（既定 README.md）が
    あればそれ（移行中の後ろ盾。空にすると後ろ盾なし）。
    中身が空（空白だけ）のファイルは無いものとして次へ回る（作成の口は空の NOW.md を
    置くので、子が書く前に区切っても README.md の「最初の指示」を読めるように・2026-11-03）。

    Returns:
        tuple: (絶対パス, 出どころ "now" / "readme")

    Raises:
        SelfClearError: cwd が分からない・どちらも無い
    """
    if not isinstance(cwd, str) or not cwd.strip():
        raise SelfClearError(
            "この会話のフォルダ（cwd）が分からないため、既定の引き継ぎファイルを探せません。"
            "--handoff で引き継ぎファイルを指定してください"
        )
    folder = os.path.normpath(cwd.strip())
    candidates = handoff_names()
    for file_name, source in candidates:
        path = os.path.join(folder, file_name)
        if os.path.isfile(path) and _has_text(path):
            return path, source
    names = "・".join(name for name, _ in candidates)
    raise SelfClearError(
        f"既定の引き継ぎファイル（{names}）が {folder} の直下に無いか、中身が空です。"
        f"{candidates[0][0]} に引き継ぎを書いてから打ち直すか、"
        "--handoff で引き継ぎファイルを指定してください"
    )


def _safe_detail(text):
    """記録に残す説明。入力欄・画面の中身（人の書きかけ等）は切り落とす。"""
    text = str(text or "")
    for marker in DETAIL_CUT_MARKERS:
        text = text.split(marker)[0]
    return text.strip()[:DETAIL_MAX_LEN]


def _record(entry):
    """結果を記録する（ファイルとメモリ）。書けなくても予約の処理は止めない。"""
    with _lock:
        _recent.append(entry)
        del _recent[:-RECENT_LIMIT]
    try:
        os.makedirs(sm.APP_STATE_DIR, exist_ok=True)
        if (
            os.path.exists(RESULT_LOG)
            and os.path.getsize(RESULT_LOG) > RESULT_LOG_MAX_BYTES
        ):
            os.replace(RESULT_LOG, RESULT_LOG + ".1")
        with open(RESULT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        safe_console.say(f"[SelfClear] 記録を書けませんでした: {e}", flush=True)
    # 出力の失敗で例外を出すと、見張りが done の後に failed を重ねて黙って死ぬ（2026-10-22）
    safe_console.say(
        f"[SelfClear] pid={entry.get('pid')} {entry.get('outcome')}: "
        f"{entry.get('detail', '')}",
        flush=True,
    )


def _wait_main_transcript(session_id):
    """main_transcript_runs_tool が真になるのを MAIN_CHECK_WAIT_SEC まで待つ。

    本体が並行で複数のコマンドを打つと、先に動いた道具の tool_use が記録に書き出される前に
    呼び出しが届くことがある（2026-10-12 本番で実測: 並行の2本のうち1本が not_main）。
    """
    deadline = time.time() + MAIN_CHECK_WAIT_SEC
    while not main_transcript_runs_tool(session_id):
        if time.time() >= deadline:
            return False
        time.sleep(MAIN_CHECK_POLL_SEC)
    return True


def _identify(caller):
    """接続の持ち主から、本人（本体のセッション）の状態を返す。

    Raises:
        SelfClearError: 本人を確かめられない場合（403）
    """
    if caller is None:
        raise SelfClearError(
            "呼び出し元を確かめられませんでした（同じPCの中から "
            "http://127.0.0.1:<port> へつないでください）",
            code="not_self",
            status=403,
        )
    state = find_session_ancestor(caller)
    if not state:
        raise SelfClearError(
            "呼び出し元が claude セッションの中で動いていません"
            "（セッション自身の Bash / PowerShell から打ってください）",
            code="not_self",
            status=403,
        )
    if sm.is_relogin_session(state) or (state.get("kind") or "interactive") != (
        "interactive"
    ):
        raise SelfClearError(
            "このセッションは区切れません（ログイン更新用・入力欄の無い実行です）",
            code="not_self",
            status=403,
        )
    if not _wait_main_transcript(state.get("sessionId")):
        raise SelfClearError(
            "本体のセッションが自分の Bash / PowerShell からこの道具を打ったことを"
            "確かめられませんでした。サブエージェントや、別のスクリプトの中からは打てません"
            "（打つと本体の会話が区切られるため）",
            code="not_main",
            status=403,
        )
    return state


def request_self_clear(caller, handoff, wait_sec=None, start_worker=True):
    """呼んだプロセス caller の属する claude セッションへ、/clear の予約を入れる。

    Args:
        caller: 接続の持ち主のプロセスの pid（caller_pid で引いたもの。None なら断る）
        handoff: 引き継ぎファイルの絶対パス。None なら会話の cwd 直下の NOW.md
            （無いか空なら README.md）を使い、どちらを使ったかを handoff_source に残す
        wait_sec: 入力待ちになるのを待つ上限（秒）。None なら DEFAULT_WAIT_SEC
        start_worker: False なら見張りを起こさない（試験用）

    Returns:
        dict: PUBLIC_KEYS の項目（予約の中身）

    Raises:
        SelfClearError: 本人が分からない・引き継ぎファイルが無い・予約が既にある等
    """
    state = _identify(caller)
    # 予約が生きているのに「予約されていません」と取り違えさせないよう、
    # 引き継ぎの確かめ・作業場で断るより先に重複を断る
    with _lock:
        _raise_if_reserved(_pending.get(str(state["pid"])))
    _refuse_if_project_refused(state)
    if handoff is None:
        path, handoff_source = default_handoff(state.get("cwd"))
    else:
        path, handoff_source = validate_handoff(handoff), "explicit"
    try:
        wait = float(DEFAULT_WAIT_SEC if wait_sec is None else wait_sec)
    except (TypeError, ValueError):
        raise SelfClearError("wait_sec は秒数（数値）で指定してください")
    if wait != wait:  # NaN
        wait = MIN_WAIT_SEC
    wait = max(MIN_WAIT_SEC, min(wait, MAX_WAIT_SEC))

    pid = int(state["pid"])
    session_id = state.get("sessionId")
    now = time.time()
    # 取りやめを見る位置を先に取る（記録を読む間に載った発言を、待ちと取りやめのどちらでも落とさない）
    offsets = sm._transcript_sizes(session_id)
    # 人の発言で待つかどうかは発火のときに決める（_choose_grace）。予約のときは待ちを入れない
    deadline_epoch = now + wait
    cfg = text_config()
    reservation = {
        "pid": pid,
        "create_time": sm._process_create_time(pid),
        "session_id": session_id,
        "name": state.get("name") or "",
        "cwd": state.get("cwd") or "",
        "managed": sm.is_launched_by_app(pid),
        "handoff": path,
        "handoff_source": handoff_source,
        "requested_at": _now_text(),
        "deadline": _epoch_text(deadline_epoch),
        "deadline_epoch": deadline_epoch,
        # ここより後ろに新しい仕事が載ったら送らない（superseded）
        "offsets": offsets,
        # 入力待ちがこれだけ続いたら送る（設定 grace_idle_sec・旧 self_clear_idle_stable_sec・予約のときに決める）。
        # 直近に人の発言があれば grace_recent_human_sec まで延ばす（送る直前に選ぶ）
        "idle_stable_sec": cfg["idle_stable_sec"],
        "grace_recent_human_sec": cfg["grace_recent_human_sec"],
        "recent_human_window_sec": cfg["recent_human_window_sec"],
        "grace_sec": None,
        "last_human_at": None,
    }
    with _lock:
        _raise_if_reserved(_pending.get(str(pid)))
        reservation["auto"] = _claim_auto(pid, session_id)
        _pending[str(pid)] = reservation
    if start_worker:
        try:
            threading.Thread(target=_watch, args=(reservation,), daemon=True).start()
        except Exception as e:
            # 見張りが居ないまま予約が残ると、二度と予約できなくなる
            with _lock:
                if _pending.get(str(pid)) is reservation:
                    _pending.pop(str(pid))
            raise SelfClearError(
                f"見張りを起こせませんでした: {e}", code="error", status=500
            )
    # 予約は登録済み・見張りも起きている。出力の失敗で 500 にすると「断られたのに区切られる」
    safe_console.say(
        f"[SelfClear] reserved pid={pid} name={reservation['name']} "
        f"managed={reservation['managed']} handoff={handoff_source}:{path} "
        f"until {reservation['deadline']}",
        flush=True,
    )
    return _public(reservation)


def _refuse_if_project_refused(state):
    """設定 self_clear_refuse_projects に当たる作業場で、子が自分で頼んだ区切りなら、記録に残して 403 で断る。

    本アプリが頼んだ自動の区切り（印が残っているもの）は断らない（断るのは子が自分で頼む分だけ）。
    """
    # 当たりの判定は自動の区切りの除外と同じ（作業場のフォルダ名か名前・循環を避けて遅れて読む）
    import auto_clear

    if not auto_clear.is_skipped_project(state, text_config()["refuse_projects"]):
        return
    with _lock:
        entry = _auto_expected.get(str(state.get("pid")))
        if (
            entry
            and entry["session_id"] == state.get("sessionId")
            and entry["until"] + AUTO_LATE_KEEP_SEC > time.time()
        ):
            return
    now = _now_text()
    _record(
        {
            "pid": state.get("pid"),
            "create_time": None,
            "session_id": state.get("sessionId"),
            "name": state.get("name") or "",
            "cwd": state.get("cwd") or "",
            "managed": sm.is_launched_by_app(state.get("pid")),
            "handoff": None,
            "handoff_source": None,
            "requested_at": now,
            "deadline": None,
            "auto": False,
            "grace_sec": None,
            "last_human_at": None,
            "outcome": "refused",
            "detail": REFUSED_PROJECT_DETAIL,
            "finished_at": now,
        }
    )
    raise SelfClearError(REFUSED_PROJECT_TEXT, code="refused_project", status=403)


def _raise_if_reserved(previous):
    """予約が既にあれば 409 で断る（_lock の中で呼ぶ）。"""
    if previous:
        raise SelfClearError(
            f"このセッションには既に区切りの予約があります（{previous['requested_at']} に受付・"
            f"引き継ぎ {previous['handoff']}）。このままターンを終えれば、前の予約で区切られます。"
            "引き継ぎを変えたいときは、そのファイルを書き直してください",
            code="already_reserved",
            status=409,
        )


def cancel_self_clear(caller):
    """呼んだプロセスの属するセッションの予約を取り消す。

    見張りが既に送り始めていたら（sending）取り消さない（送信と取り消しが両方
    記録に残り、「区切られません」と言ったのに区切られる、を避けるため）。

    Returns:
        dict: pid / cancelled（予約があって取り消したか）/ sending（送信中で取り消せなかったか）
    """
    state = _identify(caller)
    pid = int(state["pid"])
    with _lock:
        reservation = _pending.get(str(pid))
        if reservation and reservation.get("sending"):
            return {"pid": pid, "cancelled": False, "sending": True}
        if reservation:
            _pending.pop(str(pid))
    if reservation:
        entry = _public(reservation)
        entry.update(
            {
                "outcome": "cancelled",
                "detail": "本人が取り消した",
                "finished_at": _now_text(),
            }
        )
        _record(entry)
    return {"pid": pid, "cancelled": bool(reservation), "sending": False}


def _finish(reservation, outcome, detail=""):
    with _lock:
        key = str(reservation["pid"])
        if _pending.get(key) is reservation:
            _pending.pop(key)
    entry = _public(reservation)
    entry.update(
        {
            "outcome": outcome,
            "detail": _safe_detail(detail),
            "finished_at": _now_text(),
        }
    )
    _record(entry)
    return entry


def _wait_ready(reservation, session_id, sleep, clock, delivered_text=None):
    """入力待ちが猶予の秒数（10秒。直近に人の発言があれば60秒・設定で替えられる）続くのを待つ。

    delivered_text を渡すと（/clear 済みで本文を送り直す待ちのとき）、毎回の見回りで
    その本文が新しい会話に載ったかも見て、載っていれば "delivered" を返す
    （照合が遅れただけのとき、予約を早く閉じて次の予約を受けられるようにする）。

    Returns:
        None: 送ってよい
        (outcome, detail): 送らずに終えるとき（見張りはそれを記録して終える）
        "cancelled": 取り消された（記録は取り消した側が済ませている）
        "delivered": 本文が既に届いていた
    """
    pid = reservation["pid"]
    idle_since = None
    grace = None
    while True:
        with _lock:
            if _pending.get(str(pid)) is not reservation:
                return "cancelled"
        if delivered_text and sm._transcript_has_prompt(session_id, delivered_text, {}):
            return "delivered"
        if clock() >= reservation["deadline_epoch"]:
            return ("timeout", "入力待ちにならないまま上限を過ぎた")
        state = sm._read_state(pid)
        same_process = (
            state
            and sm.is_session_alive(state)
            and sm._process_create_time(pid) == reservation["create_time"]
        )
        if not same_process:
            return ("process_gone", "セッションが終わった")
        if state.get("sessionId") != session_id:
            return (
                "conversation_changed",
                "予約の後に会話が変わった（ほかから /clear・resume された）",
            )
        if _new_work_since(session_id, reservation["offsets"]):
            return (
                "superseded",
                "予約の後に新しい仕事（人・ほかのセッション・通知）が来たので送らなかった",
            )
        if sm.is_input_ready(state):
            # 裏の仕事を持った入力待ち（shell）も含む。裏の仕事は /clear の後も続く
            if idle_since is None:
                idle_since = clock()
            elif clock() - idle_since >= reservation.get(
                "idle_stable_sec", IDLE_STABLE_SEC
            ):
                if delivered_text:
                    # /clear 済みで本文を送り直す待ちは短い猶予のまま（会話を空のまま置かない）
                    return None
                if grace is None:
                    # 判定時点で直近に人の発言があれば猶予を延ばす。入力待ちが途切れたら選び直す
                    grace, last_human = _choose_grace(reservation, session_id, clock())
                    reservation["grace_sec"] = grace
                    reservation["last_human_at"] = (
                        _epoch_text(last_human) if last_human else None
                    )
                started = idle_since
                # 長い猶予の分だけ待ちの上限を延ばす（上限の直前にターンが終わって時間切れにしない・
                # 評価1周目 中2）
                need = started + grace + GRACE_DEADLINE_MARGIN_SEC
                if need > reservation["deadline_epoch"]:
                    reservation["deadline_epoch"] = need
                    reservation["deadline"] = _epoch_text(need)
                if clock() - started >= grace:
                    return None
        else:
            idle_since = None
            grace = None
        sleep(POLL_SEC)


def _history_target(reservation, session_id):
    """送った履歴に残す宛先（予約の中身から作る）。"""
    return {
        "pid": reservation.get("pid"),
        "name": reservation.get("name") or "",
        "cwd": reservation.get("cwd") or "",
        "session_id": session_id or "",
        "managed": bool(reservation.get("managed")),
    }


def _watch(reservation, sleep=time.sleep, clock=time.time):
    """入力待ちが続くのを待って、/clear と引き継ぎの本文を送る。

    結果（outcome）: done / timeout / process_gone / conversation_changed / superseded /
        draft_present（書きかけがあり何もしていない）/ cleared_without_handoff
        （/clear だけ済んで本文を届けられなかった）/ failed / cancelled
    """
    pid = reservation["pid"]
    # 本文は設定で差し替えられる（self_clear_resume_text / self_clear_auto_resume_text）
    text = resume_text_for(reservation["handoff"], auto=bool(reservation.get("auto")))
    session_id = reservation["session_id"]
    cleared = False
    resend_failures = 0
    try:
        while True:
            waited = _wait_ready(
                reservation, session_id, sleep, clock, text if cleared else None
            )
            if waited == "cancelled":
                return None
            if waited == "delivered" or (
                cleared and sm._transcript_has_prompt(session_id, text, {})
            ):
                # 照合が遅れただけで本文は届いていた（/clear の直後の会話なので先頭から見る）。
                # 送り直すと引き継ぎの仕事をやり直させてしまう
                return _finish(reservation, "done", "本文は届いていた（照合の遅れ）")
            if waited is not None:
                outcome, detail = waited
                if cleared:
                    outcome = "cleared_without_handoff"
                    detail = f"/clear の後、本文を送る前に止めた（{detail}）"
                return _finish(reservation, outcome, detail)
            with _lock:
                if _pending.get(str(pid)) is not reservation:
                    return None
                # ここから先は取り消させない（cancel_self_clear）
                reservation["sending"] = True
            history_target = _history_target(reservation, session_id)
            history_text = ("" if cleared else "/clear → ") + text
            try:
                try:
                    result = sm.send_to_session(
                        pid,
                        clear=not cleared,
                        text=text,
                        allow_unmanaged=True,
                        protect_draft=True,
                        # 本文はパスを含めても貼り付けにならない長さに抑えてある
                        preamble="",
                    )
                except sm.SessionError as e:
                    # 作業へ戻った（busy）だけのときは待ち直すので、送った履歴には残さない
                    if not isinstance(e, sm.SessionBusyError):
                        send_history.record(
                            "self_clear",
                            ok=False,
                            target=history_target,
                            text=history_text,
                            source="self_clear",
                            error=str(e),
                            code=type(e).__name__,
                            detail={"via": getattr(e, "via", None)},
                        )
                    raise
                send_history.record(
                    "self_clear",
                    ok=True,
                    target=history_target,
                    text=history_text,
                    source="self_clear",
                    detail={
                        "session_id_after": result.get("session_id_after"),
                        "handoff_source": reservation.get("handoff_source"),
                        "via": result.get("via"),
                    },
                )
            except sm.SessionBusyError:
                # 送る直前に作業へ戻った・別の送信が進行中。待ちをやり直す
                # （/clear の前なら、待っている間は取り消せる）
                reservation["sending"] = cleared
                continue
            except sm.SessionError as e:
                if not cleared and not getattr(e, "cleared", False):
                    # /clear の確かめが時間切れでも、実際には会話が変わっていることがある
                    after = sm._read_state(pid) or {}
                    if after.get("sessionId") not in (None, session_id):
                        e.cleared = True
                        e.session_id_after = after.get("sessionId")
                if getattr(e, "cleared", False) or cleared:
                    # /clear は済んだ。新しい会話へ本文だけを送り直す
                    if not cleared:
                        cleared = True
                        session_id = getattr(e, "session_id_after", None) or session_id
                        reservation["offsets"] = sm._transcript_sizes(session_id)
                        # 延ばした上限の間際で /clear が済んでも、本文を送り直す時間を残す
                        # （会話を空のまま置かない・評価2周目 中1）
                        need = (
                            clock()
                            + reservation.get("idle_stable_sec", IDLE_STABLE_SEC)
                            + RESEND_DEADLINE_MARGIN_SEC
                        )
                        if need > reservation["deadline_epoch"]:
                            reservation["deadline_epoch"] = need
                            reservation["deadline"] = _epoch_text(need)
                    resend_failures += 1
                    if (
                        isinstance(e, sm.SessionDraftError)
                        or resend_failures >= RESEND_ATTEMPTS
                    ):
                        return _finish(reservation, "cleared_without_handoff", str(e))
                    continue
                if isinstance(e, sm.SessionDraftError):
                    return _finish(reservation, "draft_present", str(e))
                return _finish(reservation, "failed", str(e))
            if cleared:
                return _finish(reservation, "done", "本文を送り直して届けた")
            return _finish(
                reservation,
                "done",
                f"{result['session_id_before']} -> {result['session_id_after']}",
            )
    except Exception as e:  # 見張りの糸が黙って死なないように、必ず記録して終える
        return _finish(reservation, "failed", f"{type(e).__name__}: {e}")


def status():
    """待ち中の予約と、直近の結果を返す。"""
    with _lock:
        pending = [_public(r) for r in _pending.values()]
        recent = list(_recent)
    return {"pending": pending, "recent": recent}
