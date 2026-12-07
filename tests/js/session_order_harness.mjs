// 一覧の並べ替え・グループの純粋関数（templates/index.html の session-order の塊）を node で動かし、結果を JSON で返す。
// 画面（DOM）には触らない。tests/test_session_order_js.py が呼ぶ。
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, "..", "..", "templates", "index.html"), "utf-8");
const begin = html.indexOf("// --- session-order: begin ---");
const end = html.indexOf("// --- session-order: end ---");
if (begin < 0 || end < 0) {
    throw new Error("index.html に session-order の塊が見つかりません");
}
const code = html.slice(begin, end);
const context = {};
vm.createContext(context);
vm.runInContext(
    code + "\nthis.api = { sortSessions, groupSessions, sessionFolderOf, sessionTimeMs, sessionDisplayName, filterSessions };",
    context,
);
const { sortSessions, groupSessions, sessionFolderOf, sessionTimeMs, sessionDisplayName, filterSessions } = context.api;

const rows = [
    { pid: 1, name: "beta", status: "idle", account: "sub", updated_at: 3000, started_at: 100,
      last_user_at: "2026-11-15T01:00:00Z", usage: { context_pct: 50 }, project_key: "developing/beta", cwd: "F:/d/developing/beta" },
    { pid: 2, name: "alpha", status: "busy", account: "main", updated_at: 1000, started_at: 300,
      last_user_at: null, usage: { context_pct: 95.5 }, project_key: "developing/claude-web-app/projects/alpha", cwd: "x" },
    { pid: 3, name: "", status: "waiting", account: "main", updated_at: 2000, started_at: 200,
      last_user_at: "2026-11-15T02:00:00Z", usage: { context_pct: null }, attention: { certain: true },
      project_key: null, cwd: "C:\\Users\\me\\tools\\gamma" },
    { pid: 4, name: "Delta", status: "idle", account: "sub", updated_at: 4000, started_at: 50,
      last_user_at: "2026-11-15T00:00:00Z", usage: { context_pct: 10 }, attention: { certain: false },
      project_key: "developing/claude-web-app/projects/delta", cwd: "y" },
];
const pids = (list) => list.map((s) => s.pid);
const out = {};
const order = (opts) => pids(sortSessions(rows, opts));

out.updated_default = order({ key: "updated", attentionFirst: false });
out.updated_reverse = order({ key: "updated", reverse: true, attentionFirst: false });
out.updated_attention = order({ key: "updated", attentionFirst: true });
out.created = order({ key: "created", attentionFirst: false });
out.name = order({ key: "name", attentionFirst: false });
out.status = order({ key: "status", attentionFirst: false });
out.account = order({ key: "account", attentionFirst: false });
out.last_user = order({ key: "last_user", attentionFirst: false });
out.last_user_reverse = order({ key: "last_user", reverse: true, attentionFirst: false });
out.context = order({ key: "context", attentionFirst: false });
out.unknown_key = order({ key: "bogus", attentionFirst: false });
out.original_untouched = pids(rows);

const groupView = (groups) => groups.map((g) => ({ key: g.key, label: g.label, pids: pids(g.items) }));
const sorted = sortSessions(rows, { key: "updated", attentionFirst: false });
out.group_none = groupView(groupSessions(sorted, "none"));
out.group_status = groupView(
    groupSessions(sorted, "status", { status: (s) => ({ idle: "待機中", busy: "作業中", waiting: "対応待ち" })[s] }),
);
out.group_account = groupView(groupSessions(sorted, "account", { account: (n) => n.toUpperCase() }));
out.group_folder = groupView(groupSessions(sorted, "folder"));
out.folder_of = [
    sessionFolderOf({ project_key: "developing/a/projects/b" }),
    sessionFolderOf({ project_key: "single" }),
    sessionFolderOf({ project_key: "working/x/y" }),
    sessionFolderOf({ project_key: null, cwd: "C:\\Users\\me\\tools\\gamma\\" }),
    sessionFolderOf({ project_key: null, cwd: "/home/me/w" }),
];
// 親の作業場（developing/app）の行は、子（developing/app/projects/*）と同じ組へ入る
const family = [
    { pid: 11, updated_at: 5, project_key: "developing/app/projects/child" },
    { pid: 12, updated_at: 4, project_key: "developing/other" },
    { pid: 13, updated_at: 3, project_key: "developing/app" },
    { pid: 14, updated_at: 2, project_key: null, cwd: "C:\\w\\loose" },
    { pid: 15, updated_at: 1, project_key: "working/z" },
];
out.group_family = groupView(groupSessions(family, "folder"));
// 継いだ名前（toString 等）は並べ替えの鍵・状態として通さない
out.inherited_key = pids(sortSessions(rows, { key: "toString", attentionFirst: false }));
out.inherited_status = pids(sortSessions(
    [{ pid: 21, status: "toString", updated_at: 1 }, { pid: 22, status: "idle", updated_at: 0 }],
    { key: "status", attentionFirst: false },
));
out.display_name = [
    sessionDisplayName({ name: "", cwd: "C:\\Users\\me\\tools\\gamma" }),
    sessionDisplayName({ name: "", cwd: "/home/me/w/" }),
    sessionDisplayName({ name: "名前", cwd: "x" }),
];
out.time_ms = [sessionTimeMs(5), sessionTimeMs("2026-11-15T00:00:00Z"), sessionTimeMs("x"), sessionTimeMs(null)];

// 検索: 中間一致・大文字小文字と全角半角を区別しない・空白で区切った語はすべて含む
const labels = { status: (s) => ({ idle: "待機中", busy: "作業中", waiting: "対応待ち" })[s], account: (n) => "acct-" + n };
const find = (q) => pids(filterSessions(rows, q, labels));
out.filter = {
    empty: find(""),
    blank: find("   "),
    mid_name: find("lph"),
    case: find("DELTA"),
    fullwidth: find("ＤＥＬ"),
    cwd: find("tools"),
    project_key: find("claude-web-app/projects"),
    account_label: find("acct-sub"),
    status_label: find("作業中"),
    pid: find("3"),
    and_terms: find("projects  delta"),
    none: find("zzz"),
    managed_cwd: find("F:/d/developing"),
    no_labels: pids(filterSessions(rows, "作業中")),
};
out.filter_untouched = pids(rows);

process.stdout.write(JSON.stringify(out));
