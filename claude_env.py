# -*- coding: utf-8 -*-
"""claude の使い方（方式）と、子へ渡す環境変数の規則（session_manager と起動役で共有する）。

【方式（provider）】
    subscription: claude.ai のサブスクリプションでログインした claude（作者の host_pc の形・既定）
    api_key:      Anthropic の API キー（ANTHROPIC_API_KEY 等）で動かす claude
    bedrock:      Amazon Bedrock 経由（CLAUDE_CODE_USE_BEDROCK=1・AWS_REGION 等）
    vertex:       Google Vertex AI 経由（CLAUDE_CODE_USE_VERTEX=1・CLOUD_ML_REGION 等）
サブスクリプションでない方式には、5時間枠・週の枠・ログインの期限・claude.ai の Remote Control が無い。
本アプリはその方式のアカウントで、それらに頼る機能（ログイン更新・枠切れの続き・使用%・claude.ai のリンク待ち）を働かせない。

【子へ渡す環境変数】
Claude Code の中から（あるいは Claude Code に起こされたプロセスから）claude を起こすと、
CLAUDECODE・CLAUDE_CODE_CHILD_SESSION などを引き継いで「子セッション」と判定され、
会話の記録も claude.ai へのブリッジも無効になる（実測: ``Transcript saving is off``）。
そのため CLAUDE で始まる変数は落とす。ただし方式の変数（KEEP_VARS）と、設定 env_passthrough に
書いた名前は残す（以前は全部落としていたので、Bedrock・Vertex・OAuth トークンの指定まで消えていた）。
子セッションの印（NEVER_PASS）は env_passthrough に書いても残さない。

このモジュールは標準ライブラリだけを使う（起動役 session_task_launcher.py が pythonw で単独に読み込むため）。
"""

import re

# 方式の名前（並びは画面の順）
PROVIDERS = ("subscription", "api_key", "bedrock", "vertex")
DEFAULT_PROVIDER = "subscription"

# 画面に出す方式の名前
PROVIDER_LABELS = {
    "subscription": "サブスクリプション",
    "api_key": "API キー",
    "bedrock": "Amazon Bedrock",
    "vertex": "Google Vertex AI",
}

# 方式ごとに使える本アプリの機能（サブスクリプションだけのもの）。
#   relogin:      ログイン更新（/relogin。claude.ai の OAuth の期限を見て、ログインし直す）
#   quota_resume: 枠切れで止まった子へ、枠が戻ったら続きを頼む（と、週の枠の知らせ quota_alert）
#   usage_pct:    使用%（5時間枠・週の枠）の表示と、新規作成の既定の振り分け
#   remote_link:  claude.ai の Remote Control のリンク（起動時に bridgeSessionId を待つ・--remote-control を付ける）
FEATURES = ("relogin", "quota_resume", "usage_pct", "remote_link")

# 方式を有効にする旗。その方式のアカウントで起こすとき、書いていなければ "1" を足す
# （ほかの方式の旗は、アカウントの env に書いていなければ落とす＝方式の取り違えを防ぐ）
PROVIDER_FLAGS = {
    "bedrock": "CLAUDE_CODE_USE_BEDROCK",
    "vertex": "CLAUDE_CODE_USE_VERTEX",
}
ALL_PROVIDER_FLAGS = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)

# CLAUDE で始まっていても子へ残す変数（方式と認証の指定）。CLAUDE_CODE_OAUTH_TOKEN は入れない
# （親から全アカウントへ渡ると、別のアカウントの子がそのトークンで動くため。要るならアカウントの env か env_passthrough）。ANTHROPIC_*・AWS_*・CLOUD_ML_REGION 等は
# CLAUDE で始まらないので、もともと残る
KEEP_VARS = frozenset(
    {
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS",
    }
)

# 子セッションの印と、親の claude の持ち物（env_passthrough に書いても残さない）。
# CLAUDE_CONFIG_DIR はアカウントの仕組み（accounts.env_overrides）が決めるので、ここでは必ず落とす
NEVER_PASS = frozenset(
    {
        "CLAUDECODE",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_BRIDGE_SESSION_ID",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_SESSION_ATTENDED",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_PID",
        "CLAUDE_CONFIG_DIR",
    }
)

# アカウントの置き場（accounts.ENV_KEYS と同じ）。アカウントの env には書けない
PLACE_KEYS = ("CLAUDE_CONFIG_DIR", "HOME", "USERPROFILE")

ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def normalize_provider(value):
    """方式の書き方をそろえる（前後の空白・大文字を許す）。None・空は None。"""
    if value is None:
        return None
    text = str(value).strip().lower().replace("-", "_")
    return text or None


def provider_error(value, where="claude_provider"):
    """方式の値が使えなければ理由の文（使えれば None）。"""
    name = normalize_provider(value)
    if name in PROVIDERS:
        return None
    return (
        f"{where} の {value!r} は使えません"
        f"（{'・'.join(PROVIDERS)} のどれかを書いてください）"
    )


def features_of(provider):
    """方式で使える機能（FEATURES の名前 → 真偽）。"""
    subscription = normalize_provider(provider) in (None, DEFAULT_PROVIDER)
    return {name: subscription for name in FEATURES}


def passthrough_error(value):
    """設定 env_passthrough が使えなければ理由の文（使えれば None）。"""
    if value is None:
        return None
    if not isinstance(value, list):
        return 'env_passthrough は名前の並びで書いてください（例: ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"]）'
    for item in value:
        if not isinstance(item, str) or not ENV_NAME_PATTERN.match(item):
            return f"env_passthrough の {item!r} は環境変数の名前として読めません"
        if item.upper() in NEVER_PASS:
            return (
                f"env_passthrough の {item} は残せません"
                "（子セッションの印か、アカウントの仕組みが決める置き場のため）"
            )
    return None


def account_env_error(value):
    """アカウントの env（子へ足す環境変数の dict）が使えなければ理由の文（使えれば None）。値は文面に出さない。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        return 'env は {"名前": "値"} の形で書いてください'
    for key, item in value.items():
        if not isinstance(key, str) or not ENV_NAME_PATTERN.match(key):
            return f"env の {key!r} は環境変数の名前として読めません"
        upper = key.upper()
        if upper in PLACE_KEYS:
            return f"env に {key} は書けません（config_dir・home で決まります）"
        if upper in NEVER_PASS:
            return f"env に {key} は書けません（子セッションの印のため）"
        if not isinstance(item, str):
            return f"env の {key} の値は文字列で書いてください"
    return None


def passthrough_names(value):
    """env_passthrough のうち使える名前（大文字）の集合。使えない要素は黙って外す（起動時に断っている）。"""
    if not isinstance(value, list):
        return frozenset()
    return frozenset(
        item.upper()
        for item in value
        if isinstance(item, str)
        and ENV_NAME_PATTERN.match(item)
        and item.upper() not in NEVER_PASS
    )


def sanitize(env, passthrough=None):
    """CLAUDE で始まる変数を落とした写し（KEEP_VARS と passthrough の名前は残す）。

    Windows の環境変数の名前は大文字小文字を区別しないので、大文字にして比べる。

    Args:
        env: 元の環境変数（dict の類）
        passthrough: 残す名前の並び（設定 env_passthrough）

    Returns:
        dict: 渡す環境変数
    """
    keep = KEEP_VARS | passthrough_names(list(passthrough or []))
    return {
        key: value
        for key, value in env.items()
        if not key.upper().startswith("CLAUDE") or key.upper() in keep
    }


def provider_overrides(provider, account_env=None):
    """方式とアカウントの env から、子の env に足す（値が None なら落とす）差分。

    - アカウントの env に書いた変数は、そのまま足す（秘密の値もここで渡す。表示・記録には出さない）
    - bedrock・vertex は、その方式の旗が env に無ければ "1" を足す
    - ほかの方式の旗（親から継いだもの）は、env に書いていなければ落とす

    Returns:
        dict: 名前 → 値（None は「落とす」）
    """
    account_env = dict(account_env or {})
    written = {k.upper() for k in account_env}
    out = {}
    own = PROVIDER_FLAGS.get(normalize_provider(provider) or DEFAULT_PROVIDER)
    for flag in ALL_PROVIDER_FLAGS:
        if flag in written:
            continue
        out[flag] = "1" if flag == own else None
    out.update(account_env)
    return out


def apply_overrides(env, overrides):
    """env の写しに差分を当てる（値が None の名前は大文字小文字を問わず落とす）。"""
    out = dict(env)
    for key, value in (overrides or {}).items():
        for existing in [k for k in out if k.upper() == key.upper()]:
            del out[existing]
        if value is not None:
            out[key] = value
    return out
