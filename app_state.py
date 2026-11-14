# -*- coding: utf-8 -*-
"""本アプリの状態の置き場（既定 ~/.claude-web-app）を一か所で決める。

【なぜ要るか】
評価役の試しの台本（scratchpad に置いた pytest のファイル。リポジトリの tests/conftest.py が効かない）が
本アプリのモジュールを読み込み、本物の置き場 ~/.claude-web-app に書いてしまった（2026-11-15）。
置き場を各モジュールが自前で組み立てていたため、試しの側で向け直し忘れると本物へ書く形だった。

【決まり】
- 環境変数 ``CLAUDE_WEB_APP_STATE_DIR`` があれば、それ（絶対パスにしたもの）を置き場にする。
- 試しの印（環境変数 ``CLAUDE_WEB_APP_TRIAL`` が真・または pytest を読み込んでいる）があるのに
  ``CLAUDE_WEB_APP_STATE_DIR`` が無い、または本物の置き場そのもの・その下を指しているなら、
  置き場を求めた時点で AppStateDirError で止める（本物へ書く前に止める）。
- 試しの印が無いとき（本番のサーバー・子が打つ道具）は、今までどおり本物の置き場。

このモジュールは accounts を読み込まない（accounts がここを読むので、循環にしないため）。
本家のユーザーのフォルダの求め方（real_user_dir）はここが正本で、accounts は読み込んで使う。
"""

import os
import sys

# 置き場を向け直す環境変数
ENV_STATE_DIR = "CLAUDE_WEB_APP_STATE_DIR"
# 試しの印の環境変数（真なら試し）
ENV_TRIAL = "CLAUDE_WEB_APP_TRIAL"
# 真とみなす値（大文字小文字は問わない）
_TRUE_VALUES = ("1", "true", "yes", "on")


class AppStateDirError(RuntimeError):
    """試しなのに置き場が一時フォルダへ向いていないときの例外。"""


def real_user_dir():
    """本家のユーザーのフォルダ（Windows の既知フォルダ Profile。HOME / USERPROFILE を見ない）。

    本家でないアカウントの子は HOME / USERPROFILE がそのアカウントの home を指すので、
    そこから session_manager を読む道具が expanduser("~") で本家を決めると、置き場を取り違える
    （2026-10-28 に本家でないアカウントの子から試して実測）。取れなければ expanduser に戻す。
    """
    if os.name == "nt":
        try:
            import ctypes
            import uuid

            folder_id = uuid.UUID(
                "{5E6C858F-0E22-4760-9AFE-EA3317B67173}"
            )  # FOLDERID_Profile
            guid = (ctypes.c_ubyte * 16).from_buffer_copy(folder_id.bytes_le)
            path = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            if (
                shell32.SHGetKnownFolderPath(
                    ctypes.byref(guid), 0, None, ctypes.byref(path)
                )
                == 0
            ):
                try:
                    if path.value:
                        return path.value
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(path)
        except (OSError, AttributeError, ValueError):
            pass
    return os.path.expanduser("~")


# 本物の置き場（本番のサーバー・道具が使う。試しはここに書いてはいけない）
REAL_STATE_DIR = os.path.join(real_user_dir(), ".claude-web-app")


def is_trial():
    """試しの印があるか（CLAUDE_WEB_APP_TRIAL が真・または pytest を読み込んでいる）。"""
    flag = os.environ.get(ENV_TRIAL, "").strip().lower()
    return flag in _TRUE_VALUES or "pytest" in sys.modules


def _canonical(path):
    """比べるための形（実体のパス・\\\\?\\ を剥がす・大文字小文字と区切りをそろえる）。"""
    path = os.path.realpath(os.path.abspath(path))
    if path.startswith("\\\\?\\") and not path.startswith("\\\\?\\UNC\\"):
        path = path[4:]
    return os.path.normcase(path)


def _inside(path, root):
    """path が root そのもの、またはその下か（リンク越し・大文字小文字・区切りの違いは問わない）。"""
    target = _canonical(path)
    base = _canonical(root)
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def is_real_state_path(path):
    """path が本物の置き場そのもの、またはその下か。"""
    return _inside(path, REAL_STATE_DIR)


def state_dir():
    """いまの置き場を返す（呼ぶたびに環境変数を読む）。

    Returns:
        str: 置き場の絶対パス。
    Raises:
        AppStateDirError: 試しの印があるのに、向け先が無い・本物の置き場を指しているとき。
    """
    override = os.environ.get(ENV_STATE_DIR, "").strip()
    trial = is_trial()
    if override:
        path = os.path.abspath(os.path.expanduser(override))
        if trial and is_real_state_path(path):
            raise AppStateDirError(
                f"試しの中で {ENV_STATE_DIR} が本物の置き場（{REAL_STATE_DIR}）を指しています（{path}）。"
                f"試しは一時フォルダ（例: tempfile.mkdtemp() で作ったフォルダ）へ向けてください。"
            )
        return path
    if trial:
        raise AppStateDirError(
            "試しの中（pytest を読み込んでいる・または "
            f"{ENV_TRIAL} が真）なのに、置き場の向け先 {ENV_STATE_DIR} がありません。"
            f"このままだと本物の置き場（{REAL_STATE_DIR}）に書いてしまうので止めました。"
            f"本アプリのモジュールを読み込む前に、環境変数 {ENV_STATE_DIR} を一時フォルダ"
            "（例: tempfile.mkdtemp() で作ったフォルダ）へ向けてください。"
            "台本の先頭に `import os, tempfile` と "
            f'`os.environ["{ENV_STATE_DIR}"] = tempfile.mkdtemp()` を書けば足ります'
            "（リポジトリの tests/conftest.py はそうしています）。"
        )
    return REAL_STATE_DIR


# 読み込んだ時点の置き場（各モジュールはここから自分のファイルの場所を組み立てる）
STATE_DIR = state_dir()
