# -*- coding: utf-8 -*-
"""pytest の共通の土台。

試験が本物のアカウントの設定（config/settings.json の accounts）と割り当ての台帳
（~/.claude-web-app/account_assignments.json）を読み書きしないよう、どちらも一時フォルダへ向ける。
本物を読むと、本家でないアカウントで動いているセッションが一覧の試験に混ざり、
割り当ての試験が本物の台帳と trial_roles.json の写しを書き換えてしまう。
アカウントの試験（test_accounts.py）は、この一時フォルダに自分の設定を書く。

起こした子の台帳（~/.claude-web-app/launched.json）も一時フォルダへ向ける。本物の launch_session・record_launched を
呼ぶ試験が本物の台帳に試験のプロセスの記録を書き、掃除で生きている子の記録まで消した（2026-11-02・伝言 8bc5f64d28af。
19:25 のある子の予定タスクが 403 not_managed で断られた）。試験の前後で本物の台帳が変わっていたら、全体を失敗にする。

置き場そのもの（app_state.STATE_DIR）も、アプリのモジュールを読み込む前に環境変数 CLAUDE_WEB_APP_STATE_DIR で
一時フォルダへ向ける（2026-11-15・評価役の試しの台本が本物の置き場に書いた件）。向け先が無いまま pytest の中で
読み込むと app_state が止めるので、ここで必ず向けてから読み込む。終わりにその一時フォルダを片付ける。
"""

import os
import shutil
import sys
import tempfile

import pytest

# テスト対象をインポートできるようプロジェクトルートをパスへ追加する
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

# 状態の置き場を一時フォルダへ向ける（アプリのモジュールを読み込む前に。読み込みのときに置き場が決まるため）。
# 前から値があっても上書きする（片付けで消すのは自分で作ったこのフォルダだけ）
TRIAL_STATE_DIR = tempfile.mkdtemp(prefix="claude-web-app-state-")
_PREVIOUS_STATE_ENV = os.environ.get("CLAUDE_WEB_APP_STATE_DIR")
os.environ["CLAUDE_WEB_APP_STATE_DIR"] = TRIAL_STATE_DIR

import json
import time
import uuid

import accounts
import app_state
import auto_clear
import liaison
import machine_send
import quota_alert
import quota_resume
import relogin_manager
import self_clear
import send_history
import session_manager

try:
    # 移行の練習の台本（作者の運用向け・公開の木には入れない）
    import migration_drill
except ImportError:
    migration_drill = None

# 本物の状態の置き場（~/.claude-web-app。試験はここに書いてはいけない）
REAL_APP_STATE_DIR = app_state.REAL_STATE_DIR
# 本物の台帳（session_manager.LAUNCHED_REGISTRY は上で一時フォルダへ向けたので、本物の置き場から組み立てる）
REAL_LAUNCHED_REGISTRY = os.path.join(REAL_APP_STATE_DIR, "launched.json")
# 前後で比べる本物のファイル。本番の 5002 がめったに書かないものだけ（普段から書く記録・状態を入れると、
# 試験と関係なく失敗する。それらは一時の置き場を向いていることを test_registry_isolation.py で確かめる）
GUARDED_REAL_FILES = (
    REAL_LAUNCHED_REGISTRY,
    os.path.join(REAL_APP_STATE_DIR, "keep.json"),
    os.path.join(REAL_APP_STATE_DIR, "hidden_resumable.json"),
    os.path.join(REAL_APP_STATE_DIR, "account_assignments.json"),
)
# タスク経由の起動の受け渡しの置き場（試験は AppData の外の試験専用のフォルダを使う。AppData の下は
# パッケージ版の python では仮想化され、起動役から見えないことがある・session_manager.TASK_LAUNCH_DIR の注記）
TEST_TASK_LAUNCH_ROOT = os.path.join(accounts.USER_DIR, ".claude-web-app-test")


def _fingerprint(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _registry_fingerprint():
    """本物の台帳の（更新時刻, 大きさ）。無ければ None。"""
    return _fingerprint(REAL_LAUNCHED_REGISTRY)


def _guarded_fingerprints():
    return {path: _fingerprint(path) for path in GUARDED_REAL_FILES}


def _load_real_registry(tries=3):
    """本物の台帳の中身。5002 の書き換えと重なって読めなければ少しおいて読み直し、それでも読めなければ None。"""
    for attempt in range(tries):
        try:
            with open(REAL_LAUNCHED_REGISTRY, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            if attempt + 1 < tries:
                time.sleep(0.2)
    return None


def _registry_harm(before, after, started_at=None):
    """試験が本物の台帳を書いた跡（空なら無い）。

    本番の 5002 は同じ間にも子を起こす・取り込む（記録が足される）ので、更新時刻では見分けない
    （2026-11-02 に 5002 が example-price-tool を起こして見張りが失敗した）。試験の跡とみなすのは、
    いまも生きている記録が消えた（掃除で消した）・試験のプロセスや一時フォルダの記録が足された・
    試験の間にこのプロジェクトを作業場とする記録が足された（試験が os.getcwd() で起こす形・評価役の中）、のどれか。
    """
    harm = []
    for pid, entry in before.items():
        if pid not in after and session_manager._entry_matches(pid, entry):
            harm.append(f"生きている記録が消えた pid={pid}（{entry.get('name')}）")
    # realpath で揃える（GitHub の Windows の走り手は TEMP が短い名前 RUNNER~1 で、
    # pytest の tmp_path は長い名前に解決されるため、abspath だけでは前方一致が外れる）
    temp_root = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
    project = os.path.normcase(os.path.realpath(PROJECT_ROOT))
    for pid, entry in after.items():
        if pid in before:
            continue
        cwd = os.path.normcase(os.path.realpath(entry.get("cwd") or "."))
        during = (
            started_at is not None
            and isinstance(entry.get("launched_at"), (int, float))
            and entry["launched_at"] >= started_at
        )
        if (
            pid == str(os.getpid())
            or cwd.startswith(temp_root)
            or (during and cwd == project)
        ):
            harm.append(
                f"試験の記録が足された pid={pid}（{entry.get('name')}・{entry.get('cwd')}）"
            )
    return harm


def pytest_sessionstart(session):
    session.config._real_guarded_before = _guarded_fingerprints()
    session.config._real_registry_before = _load_real_registry()
    session.config._real_registry_started_at = time.time()


def pytest_sessionfinish(session, exitstatus):
    """試験の間に本物の台帳などを試験が書いた跡があれば、全体を失敗にする。

    台帳は中身で見分ける（_registry_harm）。読めなかったときは判定を見送り、その旨を出す（誤って失敗にしない）。
    ほかの見張るファイル（残す印・会話の一覧から外したもの・アカウントの割り当て）は
    本番の 5002 がめったに書かないので、更新時刻が変われば失敗にする（5002 が同じ間に書いた場合も止まる＝見直す）。
    """
    registry_before = getattr(session.config, "_real_registry_before", None)
    registry_after = _load_real_registry()
    if registry_before is None or registry_after is None:
        print("\n[conftest] 本物の台帳を読めなかったので、台帳の見張りは見送りました")
        harm = []
    else:
        harm = _registry_harm(
            registry_before,
            registry_after,
            getattr(session.config, "_real_registry_started_at", None),
        )
    before = getattr(session.config, "_real_guarded_before", None) or {}
    changed = [
        p
        for p, fp in _guarded_fingerprints().items()
        if p != REAL_LAUNCHED_REGISTRY and fp != before.get(p)
    ]
    if harm or changed:
        print(
            "\n[conftest] 試験が本物の状態に触れた跡があります: "
            + "／".join(harm + [f"{p} が書き換わった" for p in changed])
            + "（本番の 5002 が同じ間に残す印・会話の一覧・割り当ての操作をした場合や、"
            "このプロジェクトの子を起こした・取り込んだ場合も出ます）"
        )
        session.exitstatus = 1
    # 一時の置き場を片付け、環境変数を元に戻す
    shutil.rmtree(TRIAL_STATE_DIR, ignore_errors=True)
    if _PREVIOUS_STATE_ENV is None:
        os.environ.pop("CLAUDE_WEB_APP_STATE_DIR", None)
    else:
        os.environ["CLAUDE_WEB_APP_STATE_DIR"] = _PREVIOUS_STATE_ENV


@pytest.fixture(autouse=True)
def _no_real_launched_registry(monkeypatch, tmp_path):
    """本アプリの状態の置き場をすべて一時フォルダへ向ける（本物の ~/.claude-web-app を書かない）。

    起こした子の台帳・状態の置き場（inbox・会話の一覧から外したもの・会話のつながり）・自動の区切り・
    管理役への知らせ・枠切れの続きの依頼・機械の口・自分の区切り・送った履歴・ログインの確かめ・タスク経由の起動の受け渡し。
    部品は置き場を使うたびにこれらの定数を引くので、読み込みのときに作られた部品（本アプリの notices 等）にも効く。
    ただし module スコープの fixture で本アプリを読み込むと、読み込みはこの向け直しより先に起きるので、
    部品が作られたときの「読む」だけは本物を読む（書くのは使うたびに引くので一時へ行く）。
    """
    state = tmp_path / "app_state"
    monkeypatch.setattr(session_manager, "APP_STATE_DIR", str(state))
    monkeypatch.setattr(
        session_manager, "LAUNCHED_REGISTRY", str(tmp_path / "launched.json")
    )
    monkeypatch.setattr(auto_clear, "STATE_FILE", str(state / "auto_clear.json"))
    monkeypatch.setattr(auto_clear, "KEEP_FILE", str(state / "keep.json"))
    monkeypatch.setattr(auto_clear, "RESULT_LOG", str(state / "auto_clear.log.jsonl"))
    monkeypatch.setattr(liaison, "STATE_FILE", str(state / "liaison.json"))
    monkeypatch.setattr(quota_resume, "STATE_FILE", str(state / "quota_resume.json"))
    # 週の枠の知らせ: 記録と ntfy の設定（本物の config/ntfy.ini を読んで本物のトピックへ鳴らさない）
    monkeypatch.setattr(quota_alert, "STATE_FILE", str(state / "quota_alert.json"))
    monkeypatch.setattr(quota_alert, "CONFIG_FILE", str(tmp_path / "ntfy.ini"))
    monkeypatch.setattr(machine_send, "STATE_FILE", str(state / "machine_send.json"))
    monkeypatch.setattr(self_clear, "RESULT_LOG", str(state / "self_clear.log.jsonl"))
    # 引き継ぎの名前・区切りの文の設定（本物の config/settings.json を読まない＝既定で試す）
    monkeypatch.setattr(self_clear, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    self_clear.reset_settings_cache()
    monkeypatch.setattr(send_history, "APP_STATE_DIR", str(state))
    monkeypatch.setattr(send_history, "HISTORY_FILE", str(state / "send_history.jsonl"))
    monkeypatch.setattr(relogin_manager, "CHECK_DIR", str(state / "relogin-check"))
    # ログイン更新の claude を起こす作業場（session_manager と relogin_manager の写しを両方）
    monkeypatch.setattr(session_manager, "RELOGIN_DIR", str(state / "relogin"))
    monkeypatch.setattr(relogin_manager, "RELOGIN_DIR", str(state / "relogin"))
    # 移行の練習の記録（migration_drill）
    if migration_drill is not None:
        monkeypatch.setattr(migration_drill, "STATE_DIR", str(state))
        monkeypatch.setattr(
            migration_drill, "LOG_PATH", str(state / "migration_drill.log.jsonl")
        )
        monkeypatch.setattr(
            migration_drill, "PHASE_PATH", str(state / "migration_drill.phase.json")
        )
    launch_dir = os.path.join(TEST_TASK_LAUNCH_ROOT, uuid.uuid4().hex[:12])
    monkeypatch.setattr(session_manager, "TASK_LAUNCH_DIR", launch_dir)
    yield
    shutil.rmtree(launch_dir, ignore_errors=True)
    try:
        os.rmdir(
            TEST_TASK_LAUNCH_ROOT
        )  # 空なら片付ける（ほかの試験が並行して使っていれば残る）
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _no_real_accounts(monkeypatch, tmp_path):
    """本物の設定・台帳を読まない（設定が無い＝本家だけ・台帳も空）。"""
    monkeypatch.setattr(accounts, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(
        accounts, "STATE_PATH", str(tmp_path / "account_assignments.json")
    )
    # 本アプリを読み込んだ試験が登録した取り込みの関数（本物の置き場を探す）を持ち越さない
    monkeypatch.setattr(accounts, "_role_resolver", None)
    monkeypatch.setattr(accounts, "_import_failed", None)
    accounts._usage_cache.clear()
