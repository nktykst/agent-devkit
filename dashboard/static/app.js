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
  if (!/^https:\/\/github\.com\//.test(url)) return el("span", { textContent: text });
  return el("a", { href: url, textContent: text, target: "_blank", rel: "noopener noreferrer" });
}

function headline(d) {
  const h = $("headline");
  if (d.agents_error) return h.replaceChildren(d.agents_error);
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

function agents(d) {
  const items = d.agents.map((a) => {
    const meta = [a.branch, a.tool, a.subagents ? `サブエージェント ${a.subagents}` : ""].filter(Boolean).join(" · ");
    return el("li", {},
      el("span", { className: `state ${a.view}`, textContent: VIEW[a.view] || a.view }),
      el("span", { textContent: a.project }),
      a.at ? ago(a.at) : el("span"),
      meta && el("span", { className: "meta", textContent: meta }));
  });
  if (!items.length) {
    items.push(el("li", { className: "empty", textContent: d.agents_error || "動いているエージェントはありません" }));
  }
  $("agents").replaceChildren(...items);
}

function verifyText(v) {
  if (v.ok) return "verify 成功";
  const n = v.consecutive_fails > 1 ? ` (${v.consecutive_fails} 回連続)` : "";
  return `verify 失敗${n}${v.gave_up ? "、人の確認待ち" : ""}`;
}

function details(key, title, ...children) {
  const d = el("details", { open: opened.has(key) }, el("summary", { textContent: title }), ...children);
  d.addEventListener("toggle", () => (d.open ? opened.add(key) : opened.delete(key)));
  return d;
}

function worktree(project, w) {
  const v = w.verify[0];
  const li = el("li", {},
    el("span", { textContent: w.branch }),
    w.dirty ? el("span", { className: "meta", textContent: `未コミット ${w.dirty}` }) : null,
    v ? el("span", { className: v.ok ? "ok" : "failed", textContent: verifyText(v) })
      : el("span", { className: "meta", textContent: "verify の記録なし" }),
    v ? ago(Date.parse(v.time) / 1000) : null);
  if (w.verify.length > 1) {
    li.append(details(`verify:${project}:${w.name}`, `verify の履歴 (${w.verify.length})`,
      el("ul", {}, ...w.verify.map((r) => el("li", {},
        el("span", { className: r.ok ? "ok" : "failed", textContent: verifyText(r) }),
        el("span", { className: "meta", textContent: r.skipped ? "前に通った内容と同じ" : `${r.duration_s}秒` }),
        ago(Date.parse(r.time) / 1000))))));
  }
  return li;
}

function github(p) {
  const g = p.github;
  if (!g) return [];
  const out = [];
  if (g.error) out.push(el("p", { className: "error" }, g.error, ...(g.at ? [" (", ago(g.at), "の値)"] : [])));
  if (!g.at) return out;
  if (g.ci) out.push(el("p", { className: g.ci.state }, link(g.ci.url, `${g.ci.branch} の ${CI[g.ci.state]}`)));
  out.push(el("h4", { textContent: `PR ${g.prs.length}` }));
  out.push(el("ul", {}, ...g.prs.map((r) => el("li", {},
    link(r.url, `#${r.number} ${r.title}`),
    r.draft ? el("span", { className: "meta", textContent: "下書き" }) : null,
    r.ci ? el("span", { className: r.ci, textContent: CI[r.ci] }) : null))));
  if (g.issues.length) {
    out.push(details(`issues:${p.name}`, `Issue ${g.issues.length}`,
      el("ul", {}, ...g.issues.map((i) => el("li", {}, link(i.url, `#${i.number} ${i.title}`))))));
  } else out.push(el("h4", { textContent: "Issue 0" }));
  return out;
}

function projects(d) {
  const items = d.projects.map((p) => el("article", {},
    el("h3", { textContent: p.name }),
    p.error ? el("p", { className: "error", textContent: p.error }) : null,
    p.git ? null : el("p", { className: "empty", textContent: "git のリポジトリではありません" }),
    p.worktrees.length ? el("h4", { textContent: `worktree ${p.worktrees.length}` }) : null,
    el("ul", {}, ...p.worktrees.map((w) => worktree(p.name, w))),
    ...github(p),
    p.commits.length ? details(`commits:${p.name}`, "最近の commit",
      el("ul", {}, ...p.commits.map((c) => el("li", {}, el("span", { textContent: c.subject }), ago(c.at))))) : null));
  if (d.projects_error) items.unshift(el("p", { className: "error", textContent: d.projects_error }));
  else if (!items.length) items.push(el("p", { className: "empty", textContent: "~/.config/agent-devkit/projects.toml にプロジェクトがありません" }));
  $("projects").replaceChildren(...items);
}

function render(d) {
  headline(d);
  usage(d.usage);
  agents(d);
  projects(d);
}

function status(ok) {
  document.querySelector("header").classList.toggle("lost", !ok);
  const text = ok ? "自動で更新中" : "接続が切れています。表示は古いままです";
  if ($("link").textContent !== text) $("link").textContent = text;
}

let source;
function connect() {
  source?.close();
  heard = Date.now();
  source = new EventSource("/events");
  source.onmessage = (e) => {
    heard = Date.now();
    last = JSON.parse(e.data);
    render(last);
    status(true);
  };
  source.addEventListener("ping", () => { heard = Date.now(); if (last) status(true); });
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
