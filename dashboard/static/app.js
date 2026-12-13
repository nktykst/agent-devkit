"use strict";
// 外から来た文字列 (ブランチ名、Issue の題名など) は、必ず textContent で入れる
const $ = (id) => document.getElementById(id);
const VIEW = { permission: "許可待ち", stalled: "無応答", working: "作業中", idle: "待機" };
const CI = { ok: "CI 成功", running: "CI 実行中", failed: "CI 失敗" };
const opened = new Set(); // 開いている details。描き直しても閉じないように覚える
let last = null;
let heard = Date.now();

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) node[k] = v;
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== ""));
  return node;
}

function duration(sec) {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return `${s}秒`;
  if (s < 3600) return `${Math.floor(s / 60)}分`;
  if (s < 86400) return `${Math.floor(s / 3600)}時間${Math.floor((s % 3600) / 60)}分`;
  return `${Math.floor(s / 86400)}日${Math.floor((s % 86400) / 3600)}時間`;
}

// 経過時間は、描き直さずに 1 秒ごとに書き換える
function ago(epoch) {
  const t = el("time");
  t.dataset.at = epoch;
  t.textContent = `${duration(Date.now() / 1000 - epoch)}前`;
  return t;
}

function link(url, text) {
  if (!/^https:\/\/(github\.com|[a-z0-9.-]+\.ts\.net:\d+)\//.test(url)) return el("span", { textContent: text });
  return el("a", { href: url, textContent: text, target: "_blank", rel: "noopener noreferrer" });
}

// 変わった行だけ作り直す。全部を作り直すと、タップの最中のリンクやフォーカスが消える
function patch(box, items, build) {
  items.forEach((item, i) => {
    const json = JSON.stringify(item);
    const old = box.children[i];
    if (old?.json === json) return;
    const node = build(item);
    node.json = json;
    if (old) old.replaceWith(node);
    else box.append(node);
  });
  while (box.children.length > items.length) box.lastElementChild.remove();
}

function headline(d) {
  const h = $("headline");
  if (d.agents_error) {
    document.title = "管制ダッシュボード";
    return h.replaceChildren(d.agents_error);
  }
  const n = (v) => d.agents.filter((a) => a.view === v).length;
  const parts = [];
  if (n("permission")) parts.push(el("span", { className: "wait", textContent: `許可待ち ${n("permission")}` }));
  for (const v of ["stalled", "working", "idle"]) {
    if (v !== "stalled" || n(v)) parts.push(el("span", { textContent: `${VIEW[v]} ${n(v)}` }));
  }
  h.replaceChildren(...parts);
  document.title = n("permission") ? `(${n("permission")}) 許可待ち` : "管制ダッシュボード";
}

function usage(u) {
  const row = (label, w) => {
    const value = el("span", { textContent: w ? `${w.used}%` : "不明" });
    const reset = el("span");
    if (w) {
      reset.dataset.until = w.resets_at;
      reset.textContent = `リセットまで ${duration(w.resets_at - Date.now() / 1000)}`;
    }
    const box = el("div", {}, el("p", {}, el("span", {}, `${label} `, value), reset));
    if (w) {
      const bar = el("progress", { max: 100, value: w.used, className: w.used >= 90 ? "high" : "" });
      bar.setAttribute("aria-label", `${label}の使用率`);
      box.append(bar);
    }
    return box;
  };
  const rows = [row("5 時間", u.five_hour), row("7 日", u.seven_day)];
  if (u.at) rows.push(el("p", { className: "note" }, el("span", {}, "使用率の取得: ", ago(u.at))));
  $("usage").replaceChildren(...rows);
}

// claude-opus-5-5 → Opus 5.5。形の違うものは、そのまま出す
function modelName(id) {
  const m = /^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?(\[1m\])?$/.exec(id);
  return m ? `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2]}${m[3] ? `.${m[3]}` : ""}${m[4] ? " (1M)" : ""}` : id;
}

function agents(d) {
  const none = { none: d.agents_error || "動いているエージェントはありません" };
  patch($("agents"), d.agents.length ? d.agents : [none], (a) => {
    if (a.none) return el("li", { className: "empty", textContent: a.none });
    const meta = [a.model ? [modelName(a.model), a.effort].filter(Boolean).join(" ") : "", a.branch, a.tool, a.subagents ? `サブエージェント ${a.subagents}` : ""].filter(Boolean).join(" · ");
    return el("li", {},
      el("span", { className: `state ${a.view}`, textContent: VIEW[a.view] || a.view }),
      el("span", { textContent: a.project }),
      a.at ? ago(a.at) : el("span"),
      meta && el("span", { className: "meta", textContent: meta }));
  });
}

const STATUS = { ok: "", failed: "失敗", interrupted: "中断", running: "実行中", permission: "許可待ち", none: "結果なし" };
const TONE = { failed: "failed", interrupted: "failed", running: "running", permission: "failed", none: "meta" };
const seconds = (s) => (s < 10 ? `${s.toFixed(1)}秒` : duration(s));
const clock = (s) => {
  const d = new Date(s * 1000);
  const day = d.toDateString() === new Date().toDateString() ? "" : `${d.getMonth() + 1}/${d.getDate()} `;
  return day + d.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
};
const traces = new Map(); // 開いているセッションの時系列。id → 応答

function traceView(t) {
  if (t.error) return el("p", { className: "error", textContent: t.error });
  const now = Date.now() / 1000;
  return el("div", { className: "trace" },
    ...t.turns.map((turn) => {
      // 指示の応答が終わった後も、バックグラウンドのサブエージェントは続くことがある
      const end = Math.max(turn.end ?? now, ...turn.items.map((i) => i.end ?? now));
      const span = Math.max(end - turn.start, 0.001);
      return el("section", {},
        el("h4", {}, `${clock(turn.start)}  ${seconds((turn.end ?? now) - turn.start)}`,
          turn.status === "ok" ? null : el("span", { className: TONE[turn.status], textContent: ` ${STATUS[turn.status]}` })),
        turn.items.length ? el("ul", {}, ...turn.items.map((i) => {
          const bar = el("i");
          bar.style.marginLeft = `${Math.max(0, ((i.start - turn.start) / span) * 100)}%`;
          // 結果の来なかったものは、いつ終わったかわからないので、長さも時間も出さない
          const unknown = i.status === "none" && i.kind === "tool";
          bar.style.width = unknown ? "2px" : `${Math.min(100, (((i.end ?? now) - i.start) / span) * 100)}%`;
          if (i.status === "failed" || i.status === "interrupted") bar.className = "bad";
          const label = i.kind === "agent" ? `サブエージェント ${i.name || ""}` : i.name || "ツール";
          return el("li", { className: i.agent && i.kind === "tool" ? "nested" : "" },
            el("span", {}, label, STATUS[i.status] ? el("b", { className: TONE[i.status], textContent: ` ${STATUS[i.status]}` }) : null),
            el("span", { className: "meta", textContent: unknown ? "" : [seconds(i.dur ?? (i.end ?? now) - i.start), i.wait ? `許可待ち ${seconds(i.wait)}` : ""].filter(Boolean).join(" · ") }),
            bar);
        })) : el("p", { className: "meta", textContent: "ツールは使っていません" }),
        turn.omitted ? el("p", { className: "meta", textContent: `この指示の古い ${turn.omitted} 件は省いています` }) : "");
    }),
    t.omitted ? el("p", { className: "meta", textContent: `これより古い ${t.omitted} 回の指示は省いています` }) : null);
}

async function loadTrace(id, box) {
  let got;
  try {
    const r = await fetch(`/trace/${id}`);
    got = await r.json();
  } catch {
    got = { error: "読み込めません" };
  }
  traces.set(id, got);
  box.replaceChildren(traceView(got));
}

function session(s) {
  if (s.none) return el("li", { className: s.error ? "error" : "empty", textContent: s.none });
  const key = `session:${s.id}`;
  const box = el("div");
  if (traces.has(s.id)) box.append(traceView(traces.get(s.id))); // 描き直しで高さが変わると、読んでいる位置が跳ねる
  const d = details(key, "", box);
  d.firstChild.append(...[
    el("span", { className: "name", textContent: s.project }), s.alive ? el("span", { className: "ok", textContent: "動作中" }) : null, ago(s.end),
    el("span", { className: "meta", textContent: `${duration(s.end - s.start)} · 指示 ${s.turns} · ツール ${s.tools}` }),
    s.failed ? el("span", { className: "failed", textContent: `失敗 ${s.failed}` }) : null].filter(Boolean));
  const show = () => {
    if (!d.open) return traces.delete(s.id);
    box.replaceChildren(traces.has(s.id) ? traceView(traces.get(s.id)) : el("p", { className: "empty", textContent: "読み込み中" }));
    loadTrace(s.id, box);
  };
  d.addEventListener("toggle", show);
  return el("li", {}, d);
}

function sessions(d) {
  const none = { none: d.sessions_error || "まだ記録がありません", error: Boolean(d.sessions_error) };
  const focus = document.activeElement?.id;
  patch($("sessions"), d.sessions.length ? d.sessions : [none], session);
  if (focus && document.activeElement?.id !== focus) $(focus)?.focus();
}

const compact = new Intl.NumberFormat("ja-JP", { notation: "compact", maximumFractionDigits: 1 });
const money = (v) => (v > 0 && v < 0.01 ? "$0.01 未満" : `$${v.toFixed(2)}`);
const SOURCE = { main: "メイン", subagent: "サブエージェント", auxiliary: "補助" };
const PERIODS = { 1: "今日", 7: "7 日", 30: "30 日" };
let period = "7"; // 選んだ期間と日は、描き直しても覚えておく
let picked = null;

const tokensOf = (t) => `入力 ${compact.format(t.input)} · 出力 ${compact.format(t.output)} · キャッシュ読み ${compact.format(t.cacheRead)} · 書き ${compact.format(t.cacheCreation)}`;
const shortDay = (d) => `${Number(d.slice(5, 7))}/${Number(d.slice(8))}`;

function breakdown(title, rows, label = (n) => n) {
  const max = Math.max(...rows.map((r) => r.cost), 0);
  return el("div", {}, el("h4", { textContent: title }), el("ul", { className: "bars" }, ...rows.map((r) => {
    const bar = el("i");
    bar.style.width = `${max ? (r.cost / max) * 100 : 0}%`; // CSP は属性の style を止めるが、ここは通る
    return el("li", { title: tokensOf(r) }, el("span", { textContent: label(r.name) }), el("b", { textContent: money(r.cost) }), bar);
  })));
}

function chart(days, redraw) {
  const max = Math.max(...days.map((d) => d.cost), 0);
  const day = days.find((d) => d.name === picked) || days.at(-1);
  const cols = days.map((d) => {
    const bar = el("i");
    bar.style.height = `${max ? (d.cost / max) * 100 : 0}%`;
    const b = el("button", { type: "button", id: `day-${d.name}`, title: `${shortDay(d.name)} ${money(d.cost)}` }, bar);
    b.setAttribute("aria-label", `${shortDay(d.name)} ${money(d.cost)}`);
    b.setAttribute("aria-pressed", d === day);
    b.onclick = () => { picked = d.name; redraw(); $(`day-${d.name}`).focus(); };
    return b;
  });
  return el("div", {},
    el("h4", { textContent: "日ごとのコスト (14 日)" }),
    el("div", { className: "days" }, ...cols),
    el("p", { className: "axis meta" }, el("span", { textContent: shortDay(days[0].name) }), el("span", { textContent: "今日" })),
    el("p", { className: "picked" }, el("b", { textContent: `${shortDay(day.name)} ${money(day.cost)}` }), el("span", { className: "meta", textContent: tokensOf(day) })));
}

let tokensJson;
function tokens(t, force) {
  const json = JSON.stringify(t);
  if (json === tokensJson && !force) return;
  tokensJson = json;
  const box = $("tokens");
  const note = (className, textContent) => box.replaceChildren(el("p", { className, textContent }));
  if (!t) return note("empty", "まだ記録がありません");
  if (t.loading) return note("empty", "取得中");
  if (t.error) return note("error", t.error);
  const redraw = () => tokens(t, true);
  const p = t.periods[period];
  const tabs = Object.entries(PERIODS).map(([k, label]) => {
    const b = el("button", { type: "button", id: `period-${k}`, textContent: label });
    b.setAttribute("aria-pressed", k === period);
    b.onclick = () => { period = k; redraw(); $(`period-${k}`).focus(); };
    return b;
  });
  const at = (s) => new Date(s * 1000).toLocaleString("ja-JP", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const gaps = t.gaps.map((g) => el("li", { textContent: g.end ? `${at(g.start)} 〜 ${at(g.end)}` : `${at(g.start)} から今まで (受け口が止まっています)` }));
  const stopped = t.gaps.some((g) => !g.end);
  const focus = box.contains(document.activeElement) ? document.activeElement.id : "";
  box.replaceChildren(
    el("div", { className: "tabs", role: "group", ariaLabel: "期間" }, ...tabs),
    el("p", { className: "figure" }, el("b", { textContent: money(p.cost) }), el("span", { className: "meta", textContent: "API の定価での換算。定額プランの請求額ではありません" })),
    el("p", { textContent: tokensOf(p) }),
    el("div", { className: "cols" },
      chart(t.days, redraw),
      breakdown("プロジェクト", p.projects),
      breakdown("モデル", p.models),
      breakdown("メインとサブエージェント", p.sources, (n) => SOURCE[n] || n)),
    details("days", "日ごとの数値", el("ul", {}, ...[...t.days].reverse().map((d) => el("li", {},
      el("span", { textContent: `${shortDay(d.name)} ${money(d.cost)}` }), el("span", { className: "meta", textContent: tokensOf(d) }))))),
    stopped ? el("p", { className: "error", textContent: "受け口が止まっています。今の分は記録されていません" }) : "",
    gaps.length ? details("gaps", `記録が欠けた時間帯 (${gaps.length})`, el("ul", {}, ...gaps)) : "");
  if (focus) $(focus)?.focus();
}

function verifyText(v, branch) {
  // 記録は worktree ごとなので、切り替える前のブランチの結果なら、そう書く
  const from = v.branch && v.branch !== branch ? ` [${v.branch}]` : "";
  if (v.ok) return `verify 成功${from}`;
  const n = v.consecutive_fails > 1 ? ` (${v.consecutive_fails} 回連続)` : "";
  return `verify 失敗${n}${from}${v.gave_up ? "、人の確認待ち" : ""}`;
}

function details(key, title, ...children) {
  const d = el("details", { open: opened.has(key) }, el("summary", { id: `sum-${key}`, textContent: title }), ...children);
  d.addEventListener("toggle", () => (d.open ? opened.add(key) : opened.delete(key)));
  return d;
}

function worktree(project, w) {
  const history = w.verify || [];
  const v = history[0];
  const li = el("li", {},
    el("span", { textContent: w.branch }),
    w.dirty === null ? el("span", { className: "error", textContent: "git の状態を取れません" }) : null,
    w.dirty ? el("span", { className: "meta", textContent: `未コミット ${w.dirty}` }) : null,
    v ? el("span", { className: v.ok ? "ok" : "failed", textContent: verifyText(v, w.branch) })
      : el("span", { className: "meta", textContent: w.verify ? "verify の記録なし" : "verify の記録を読めません" }),
    v ? ago(Date.parse(v.time) / 1000) : null,
    w.preview?.running ? link(w.preview.url, "画面を開く") : null,
    w.preview && !w.preview.running ? el("span", { className: "meta", textContent: "プレビューは停止中" }) : null);
  if (history.length > 1) {
    li.append(details(`verify:${project}:${w.name}`, `verify の履歴 (${history.length})`,
      el("ul", {}, ...history.map((r) => el("li", {},
        el("span", { className: r.ok ? "ok" : "failed", textContent: verifyText(r, w.branch) }),
        el("span", { className: "meta", textContent: r.skipped ? "前に通った内容と同じ" : `${r.duration_s}秒` }),
        ago(Date.parse(r.time) / 1000))))));
  }
  return li;
}

function github(p) {
  const g = p.github;
  if (!g) return [];
  if (g.loading) return [el("p", { className: "empty", textContent: "GitHub の情報を取得中" })];
  const out = [];
  if (g.error) out.push(el("p", { className: "error" }, g.error, ...(g.at ? [" (", ago(g.at), "の値)"] : [])));
  if (!g.at) return out;
  if (g.ci) out.push(el("p", { className: g.ci.state }, link(g.ci.url, `${g.ci.branch} の ${CI[g.ci.state]}`)));
  out.push(el("h4", { textContent: `PR ${g.prs.length}${g.more_prs ? "+" : ""}` }));
  out.push(el("ul", {}, ...g.prs.map((r) => el("li", {},
    link(r.url, `#${r.number} ${r.title}`),
    r.draft ? el("span", { className: "meta", textContent: "下書き" }) : null,
    r.ci ? el("span", { className: r.ci, textContent: CI[r.ci] }) : null))));
  if (g.issues === null) return out; // Issue を使わない repo
  if (g.issues.length) {
    out.push(details(`issues:${p.name}`, `Issue ${g.issues.length}${g.more_issues ? "+" : ""}`,
      el("ul", {}, ...g.issues.map((i) => el("li", {}, link(i.url, `#${i.number} ${i.title}`))))));
  } else out.push(el("h4", { textContent: "Issue 0" }));
  return out;
}

function project(p) {
  if (p.note) return el("p", { className: p.className, textContent: p.note });
  return el("article", {},
    el("h3", { textContent: p.name }),
    p.error ? el("p", { className: "error", textContent: p.error }) : null,
    p.git ? null : el("p", { className: "empty", textContent: "git のリポジトリではありません" }),
    p.worktrees.length ? el("h4", { textContent: `worktree ${p.worktrees.length}` }) : null,
    el("ul", {}, ...p.worktrees.map((w) => worktree(p.name, w))),
    ...github(p),
    p.commits.length ? details(`commits:${p.name}`, "最近の commit",
      el("ul", {}, ...p.commits.map((c) => el("li", {}, el("span", { textContent: c.subject }), ago(c.at))))) : null);
}

function projects(d) {
  const items = [...d.projects];
  if (d.projects_error) items.unshift({ className: "error", note: d.projects_error });
  else if (d.projects_loading) items.push({ className: "empty", note: "取得中" });
  else if (!items.length) items.push({ className: "empty", note: "~/.config/agent-devkit/projects.toml にプロジェクトがありません" });
  patch($("projects"), items, project);
}

function render(d) {
  headline(d);
  usage(d.usage);
  agents(d);
  sessions(d);
  tokens(d.tokens);
  projects(d);
}

function status(ok, lost = "接続が切れています。表示は古いままです") {
  document.querySelector("header").classList.toggle("lost", !ok);
  const text = ok ? "自動で更新中" : lost;
  if ($("link").textContent !== text) $("link").textContent = text;
}

function live() {
  status(!last.failed, "サーバーがデータを集められません。表示は古いままです");
}

let source;
function connect() {
  source?.close();
  heard = Date.now();
  source = new EventSource("/events");
  source.onmessage = (e) => {
    heard = Date.now();
    last = JSON.parse(e.data);
    if (last.agents) render(last);
    live();
  };
  source.addEventListener("ping", () => { heard = Date.now(); if (last) live(); });
  source.onerror = () => status(false);
}

setInterval(() => {
  const now = Date.now() / 1000;
  for (const t of document.querySelectorAll("[data-at]")) t.textContent = `${duration(now - t.dataset.at)}前`;
  for (const t of document.querySelectorAll("[data-until]")) t.textContent = `リセットまで ${duration(t.dataset.until - now)}`;
  // サーバーは 15 秒ごとに ping を送る。途切れたらつなぎ直す (iPhone で画面を閉じていた後など)
  if (Date.now() - heard > 40000) { status(false); connect(); }
}, 1000);
connect();
