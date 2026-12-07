# -*- coding: utf-8 -*-
"""一覧の並べ替え・グループ（templates/index.html の session-order の塊）の試験。

tests/js/session_order_harness.mjs が塊だけを node で動かし（DOM には触らない）、結果を JSON で返す。
node が無ければ飛ばす。
"""

import json
import os
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.join(HERE, "js", "session_order_harness.mjs")
NODE = shutil.which("node")


@pytest.fixture(scope="module")
def out():
    if not NODE:
        pytest.skip("node が無いので画面の並べ替えの試験を飛ばす")
    done = subprocess.run(
        [NODE, HARNESS],
        capture_output=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))
    return json.loads(done.stdout.decode("utf-8"))


def test_sort_keys_and_direction(out):
    # 既定は更新の新しい順。逆順で古い順
    assert out["updated_default"] == [4, 1, 3, 2]
    assert out["updated_reverse"] == [2, 3, 1, 4]
    assert out["created"] == [2, 3, 1, 4]
    # 名前は A→Z（名前の無い行は作業フォルダの名前で並ぶ）
    assert out["name"] == [2, 1, 4, 3]
    # 状態は対応待ち → 作業中 → 待機中（同じ状態は更新の新しい順）
    assert out["status"] == [3, 2, 4, 1]
    assert out["account"] == [3, 2, 4, 1]
    # 値の無い行は向きに関わらず最後
    assert out["last_user"] == [3, 1, 4, 2]
    assert out["last_user_reverse"] == [4, 1, 3, 2]
    assert out["context"] == [2, 1, 4, 3]
    # 知らない鍵は既定の並び。元の並びは変えない
    assert out["unknown_key"] == out["updated_default"]
    assert out["original_untouched"] == [1, 2, 3, 4]


def test_attention_first_keeps_certain_before_maybe(out):
    # 確定の待ち（3）→ 推定の待ち（4）→ 残りは選んだ順
    assert out["updated_attention"] == [3, 4, 1, 2]


def test_groups(out):
    assert out["group_none"] == [{"key": "", "label": "", "pids": [4, 1, 3, 2]}]
    # 状態は決まった順・中は選んだ順
    assert [(g["label"], g["pids"]) for g in out["group_status"]] == [
        ("対応待ち", [3]),
        ("作業中", [2]),
        ("待機中", [4, 1]),
    ]
    # アカウントは中の先頭の行が早い順・見出しは表示名
    assert [(g["label"], g["pids"]) for g in out["group_account"]] == [
        ("SUB", [4, 1]),
        ("MAIN", [3, 2]),
    ]
    # フォルダ: "/projects/" の前（親の作業場）・無ければ最初の段・管理外は cwd の親
    assert [(g["label"], g["pids"]) for g in out["group_folder"]] == [
        ("developing/claude-web-app", [4, 2]),
        ("developing", [1]),
        ("C:\\Users\\me\\tools（管理対象外）", [3]),
    ]


def test_parent_workspace_joins_its_children(out):
    # 親の作業場の行（developing/app）は子と同じ組
    assert [(g["label"], g["pids"]) for g in out["group_family"]] == [
        ("developing/app", [11, 13]),
        ("developing", [12]),
        ("C:\\w（管理対象外）", [14]),
        ("working", [15]),
    ]


def test_inherited_names_are_not_keys(out):
    assert out["inherited_key"] == out["updated_default"]
    # 状態 "toString" は知らない状態として最後
    assert out["inherited_status"] == [22, 21]


def test_folder_and_time_helpers(out):
    assert out["folder_of"] == [
        "developing/a",
        "single",
        "working",
        "C:\\Users\\me\\tools",
        "/home/me",
    ]
    # 名前の無い行は作業フォルダの名前（\ と / のどちらでも切る）
    assert out["display_name"] == ["gamma", "w", "名前"]
    assert out["time_ms"][0] == 5 and out["time_ms"][1] > 0
    assert out["time_ms"][2:] == [None, None]


def test_filter_sessions(out):
    f = out["filter"]
    # 空・空白だけなら全部（元の並びのまま）
    assert f["empty"] == [1, 2, 3, 4]
    assert f["blank"] == [1, 2, 3, 4]
    # 名前の途中・大文字小文字・全角の英字でも当たる
    assert f["mid_name"] == [2]
    assert f["case"] == [4]
    assert f["fullwidth"] == [4]
    # 作業フォルダ・作業場・アカウントの表示名・状態の表示名・PID でも当たる
    assert f["cwd"] == [3]
    assert f["project_key"] == [2, 4]
    assert f["account_label"] == [1, 4]
    assert f["status_label"] == [2]
    assert f["pid"] == [3]
    # 空白で区切った語はすべて含む行だけ
    assert f["and_terms"] == [4]
    assert f["none"] == []
    # 管理下の行（作業場あり）は画面に出さない作業フォルダのパスでは当たらない
    assert f["managed_cwd"] == []
    # 表示名の関数を渡さなければ状態の表示名では当たらない
    assert f["no_labels"] == []
    assert out["filter_untouched"] == [1, 2, 3, 4]
