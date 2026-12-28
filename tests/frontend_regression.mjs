// 原生模块的异步回归，不依赖浏览器或 npm 包。真机交互仍交独立验收。
import "./frontend_api_boundaries.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate as tick } from "node:timers/promises";
import { beginPage, exportOutlineFile } from "../src/bid_precheck/static/js/api.js";
import { renderAddendumPage } from "../src/bid_precheck/static/js/pages/addendum.js";
import { deadlineCountdown, findingsSummaryPills, mountPdfUploader, visitSource } from "../src/bid_precheck/static/js/ui.js";
import { renderRunProgressPage } from "../src/bid_precheck/static/js/pages/run_progress.js";
import { renderProjectDetailPage } from "../src/bid_precheck/static/js/pages/project_detail.js";
import { renderCheckpointsPage } from "../src/bid_precheck/static/js/pages/checkpoints.js";
import { renderOutlinePage } from "../src/bid_precheck/static/js/pages/outline.js";
import { renderRunResultsPage } from "../src/bid_precheck/static/js/pages/run_results.js";
import { renderProjectsPage } from "../src/bid_precheck/static/js/pages/projects.js";
import { renderProjectSettingsPage } from "../src/bid_precheck/static/js/pages/project_settings.js";

const notice = "演练结果，不构成正式预审，系统不承担漏报责任";
const response = (data) => new Response(JSON.stringify(data));
function element() {
  return {
    events: {}, style: {}, isConnected: true, innerHTML: "",
    addEventListener(name, callback) { this.events[name] = callback; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    remove() {},
  };
}
const app = element();
const select = element();
const bar = element();
bar.querySelector = () => select;
const ids = { app, identityBar: bar, layer: element() };
globalThis.document = {
  getElementById: (id) => ids[id] || null,
  createElement: element, querySelectorAll: () => [],
  body: { appendChild() {} },
};
globalThis.window = element();
window.confirm = () => false;
globalThis.location = { hash: "#/projects" };
const realTimeout = globalThis.setTimeout;
globalThis.setTimeout = (...args) => realTimeout(...args).unref();

test("切为乙后，即使甲的请求忽略取消并迟到，也不能显示甲的数据", async () => {
  let release, oldSignal;
  let current = "a";
  globalThis.fetch = async (url, opts) => {
    if (url === "/api/me") return response({ user_id: current });
    if (url === "/api/dev/identities") return response(["a", "b"].map(key => ({ key, label: key, user_id: key })));
    if (url === "/api/auth/logout") return response({ ok: true });
    if (url === "/api/dev/switch") {
      current = JSON.parse(opts.body).key;
      return response({ label: current });
    }
    assert.equal(url, "/api/projects");
    if (current === "b") return response([{ id: "b", name: "乙的项目" }]);
    oldSignal = opts.signal;
    return new Promise(resolve => { release = () => resolve(response([{ id: "a", name: "甲的项目" }])); });
  };
  await import("../src/bid_precheck/static/js/main.js");
  await tick();
  await select.events.change({ target: { value: "b" } });
  assert.ok(oldSignal.aborted);
  release();
  await tick();
  assert.match(app.innerHTML, /乙的项目/);
  assert.doesNotMatch(app.innerHTML, /甲的项目/);
  assert.ok(app.innerHTML.includes(notice));
});

test("进度页拒绝其他项目的检查，离开时在途响应不能重绘", async () => {
  let release;
  const root = element();
  globalThis.fetch = async url => {
    if (url.endsWith("/batches")) return response([]);
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    return response({ project_id: "b", id: "c", status: "running" });
  };
  await renderRunProgressPage(root, "a", "c", beginPage());
  assert.match(root.innerHTML, /与当前项目不符/);
  assert.doesNotMatch(root.innerHTML, /btnCancelRun/);
  const original = fetch;
  globalThis.fetch = url => url.endsWith("/c")
    ? new Promise(resolve => { release = () => resolve(response({ project_id: "a", id: "c", status: "running" })); })
    : original(url);
  const pending = renderRunProgressPage(root, "a", "c", beginPage());
  await tick();
  beginPage();
  root.innerHTML = "新页面";
  release();
  await pending;
  assert.equal(root.innerHTML, "新页面");
});

test("历史记录不展示复跑明细，演练和模拟任务不能显示成零风险结论", async () => {
  const root = element();
  globalThis.fetch = async url => {
    if (url.endsWith("/batches")) return response([{ id: "batch", documents: [{ id: "doc", file_name: "A.pdf" }] }]);
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    return response({
      project_id: "a", id: "c", status: "completed", is_drill: true, bid_batch_id: "batch",
      page_history_unavailable: true, pages: { total: 1, ok: null, fast_fail: null },
    });
  };
  await renderRunProgressPage(root, "a", "c", beginPage());
  assert.ok(root.innerHTML.includes(notice));
  assert.match(root.innerHTML, /无法还原/);
  assert.match(root.innerHTML, /查看检查结果 →/);
  assert.doesNotMatch(root.innerHTML, /尚未核对要点和报价|data-toggle-doc|正常 null|废标风险 0|本轮交标前检查已完成/);
});

test("多个封存版本优先选最新轮，名称转义，空要点表不能发起", async () => {
  const root = element();
  let count = 1;
  globalThis.fetch = async url => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲", is_drill: true });
    if (url.endsWith("/checkpoint-sets")) return response([{ id: "t", status: "draft", checkpoint_count: count }]);
    if (url.endsWith("/batches")) return response([1, 10, 2].map(n => ({
      batch_no: n, id: String(n), batch_type: "bid", status: "sealed",
      documents: [{ id: "doc", file_name: "<稿>" + n + ".pdf", page_count: 1 }],
    })));
    return response([]);
  };
  await renderProjectDetailPage(root, "a", {});
  assert.match(root.innerHTML, /<option value="10">第 10 轮[^<]+&lt;稿&gt;10.pdf/);
  assert.ok(root.innerHTML.indexOf('<option value="10"') < root.innerHTML.indexOf('<option value="1"'));
  assert.doesNotMatch(root.innerHTML, /<稿>|id="btnStartRun" disabled/);
  assert.ok(root.innerHTML.includes(notice));
  count = 0;
  await renderProjectDetailPage(root, "a", {});
  assert.match(root.innerHTML, /id="btnStartRun" disabled/);
});

test("历次检查只为非演练且未经锁定的轮次显示提醒", async () => {
  const root = element();
  let drill = true;
  globalThis.fetch = async url => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲", is_drill: drill });
    if (url.endsWith("/review-runs")) return response([
      { id: "one", status: "completed", is_drill: drill, checkpoint_set_was_locked_at_submit: false },
      { id: "two", status: "completed", is_drill: drill, checkpoint_set_was_locked_at_submit: true },
    ]);
    return response([]);
  };
  await renderProjectDetailPage(root, "a", {});
  assert.match(root.innerHTML, /data-open-run="one"/);
  assert.doesNotMatch(root.innerHTML, /要点表未经人工锁定/);
  drill = false;
  await renderProjectDetailPage(root, "a", {});
  assert.equal(root.innerHTML.match(/要点表未经人工锁定/g)?.length, 1);
});

test("生成示例要点表时两个按钮互斥，失败后可以换另一个重试", async () => {
  const root = element(), draft = element(), locked = element();
  root.querySelector = key => ({ "#btnSeedDraft": draft, "#btnSeedLocked": locked })[key] || null;
  const requests = [];
  let release;
  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲", is_drill: true });
    if (url.endsWith("/seed-checkpoint-set")) {
      requests.push(JSON.parse(opts.body).locked);
      return new Promise(resolve => { release = () => resolve(new Response("{}", { status: 409 })); });
    }
    return response([]);
  };
  await renderProjectDetailPage(root, "a", { devMode: true });
  assert.match(root.innerHTML, /id="btnSeedDraft"/);
  assert.match(root.innerHTML, /id="btnSeedLocked"/);
  for (const button of [draft, locked]) {
    const pending = button.events.click();
    assert.ok(draft.disabled && locked.disabled);
    draft.events.click();
    locked.events.click();
    assert.deepEqual(requests, button === draft ? [false] : [false, true]);
    release();
    await pending;
    assert.equal(draft.disabled, false);
    assert.equal(locked.disabled, false);
  }
});

test("上传一成一败，拒绝确认不封存，明确确认后才封存", async () => {
  const container = element();
  const drop = element(), seal = element();
  drop.classList = { remove() {} };
  container.querySelector = key => key.includes("data-drop") ? drop : key.includes("data-seal") ? seal : null;
  let calls = 0, sealed = 0;
  globalThis.XMLHttpRequest = class {
    upload = {};
    open() {}
    setRequestHeader() {}
    getResponseHeader() { return null; }
    send() {
      this.status = ++calls === 1 ? 201 : 400;
      this.responseText = JSON.stringify({ id: "doc", page_count: 1 });
      this.onload();
      this.onloadend();
    }
  };
  globalThis.fetch = async (url, opts) => {
    assert.equal(url, "/api/batches/b/seal");
    assert.deepEqual(JSON.parse(opts.body), { expected_document_ids: ["doc"] });
    sealed++;
    return response({ id: "b", status: "sealed" });
  };
  mountPdfUploader(container, { batchId: "b" });
  drop.events.drop({ preventDefault() {}, dataTransfer: { files: [{ name: "ok.pdf" }, { name: "bad.pdf" }] } });
  await tick();
  assert.match(container.innerHTML, /1 份文件未上传成功/);
  window.confirm = msg => { assert.match(msg, /bad.pdf/); return false; };
  await seal.events.click();
  assert.equal(sealed, 0);
  window.confirm = () => true;
  await seal.events.click();
  assert.equal(sealed, 1);
});

const tender = {
  id: "b", batch_type: "tender_init", status: "sealed",
  documents: [{ id: "doc", file_name: "<报价>.pdf", page_count: 3 }],
};
function scope(keys) {
  const root = element();
  const children = Object.fromEntries(keys.map(key => [key, element()]));
  root.querySelector = key => children[key] || null;
  return root;
}

test("开始拆解防双击，按 1.5 秒轮询，离开清除定时器且迟到响应不能重绘", async t => {
  const root = scope(["#extraction"]);
  const card = root.querySelector("#extraction");
  const start = element(), cancel = element();
  card.querySelector = key => key === "#startExtraction" ? start : key === "#cancelExtraction" ? cancel : null;
  let timer, release, calls = 0, created = 0;
  const signal = beginPage();
  const previous = globalThis.setTimeout;
  t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) => {
    if (ms !== 1500) return previous(fn, ms, ...args);
    timer = { fn, cleared: false };
    return timer;
  });
  const clear = globalThis.clearTimeout;
  t.mock.method(globalThis, "clearTimeout", id => {
    if (id?.fn) id.cleared = true;
    else clear(id);
  });
  const job = { id: "j", project_id: "a", status: "queued" };
  globalThis.fetch = async (url, opts) => {
    assert.equal(opts.signal, signal);
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    if (url.endsWith("/batches")) return response([tender]);
    if (url.endsWith("/tender-extractions") && opts.method === "POST") {
      created++;
      assert.deepEqual(JSON.parse(opts.body), { batch_id: "b" });
      return response(job);
    }
    if (url === "/api/tender-extractions/j") {
      if (++calls === 1) return response({ ...job, status: "running", pages_done: 3, pages_total: 3,
        segments_done: 1, segments_total: 2 });
      return new Promise(resolve => { release = () => resolve(response({ ...job, status: "failed" })); });
    }
    return response([]);
  };
  await renderProjectDetailPage(root, "a", {}, signal);
  assert.match(root.innerHTML, /开始拆解招标文件/);
  const pending = start.events.click();
  start.events.click();
  await pending;
  assert.equal(created, 1);
  assert.match(card.innerHTML, /排队中/);
  await timer.fn();
  assert.match(card.innerHTML, /页面读取 · 3 \/ 3[\s\S]+分段拆解 · 1 \/ 2/);
  const delayed = timer.fn();
  beginPage();
  assert.ok(timer.cleared);
  card.innerHTML = "乙";
  release();
  await delayed;
  assert.equal(card.innerHTML, "乙");
  assert.equal(calls, 2);
});

test("拆解完成后确认北京时间，冻结版不再生成开发示例或重复发起检查", async () => {
  const root = scope(["#extraction", "#projectDeadline"]);
  const heading = root.querySelector("#projectDeadline");
  heading.after = el => { heading.nextElementSibling = el; };
  const form = scope(["button"]);
  form.elements = { deadline: { value: "2027-03-01T09:30" } };
  root.querySelector("#extraction").querySelector = key => key === "#deadlineForm" ? form : null;
  let saved, status = "draft";
  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    if (url.endsWith("/batches")) return response([tender]);
    if (url.endsWith("/checkpoint-sets")) return response([{ id: "s", status, version_no: 2, checkpoint_count: 2 }]);
    if (url.endsWith("/tender-extractions")) return response([
      { status: "completed", candidate_bid_deadline: "2027-03-01T01:00:00Z" },
    ]);
    if (url.endsWith("/bid-deadline/confirm")) {
      saved = JSON.parse(opts.body);
      return response(saved);
    }
    return response([]);
  };
  await renderProjectDetailPage(root, "a", { devMode: true }, beginPage());
  assert.match(root.innerHTML, /去核对要点表[\s\S]*查看投标文件目录[\s\S]*不逐条核对，直接发起交标前检查/);
  assert.match(root.innerHTML, /2027-03-01T09:00:00/);
  await form.events.submit({ preventDefault() {} });
  assert.deepEqual(saved, { bid_deadline: "2027-03-01T09:30:00+08:00" });
  assert.match(form.textContent, /09:30/);
  assert.equal(heading.textContent, "截标时间：2027-03-01 09:30");
  const badge = heading.nextElementSibling;
  assert.match(badge.className, /^countdown/);
  assert.equal(badge.textContent, deadlineCountdown(saved.bid_deadline).text);
  badge.classList = { contains: key => key === "countdown" };
  form.querySelector("button").disabled = false;
  form.elements.deadline.value = "2001-03-01T00:00";
  await form.events.submit({ preventDefault() {} });
  assert.equal(heading.nextElementSibling, badge);
  assert.equal(badge.textContent, "已过截标时间");
  assert.equal(badge.className, "countdown urgent");
  status = "frozen_unlocked";
  await renderProjectDetailPage(root, "a", { devMode: true }, beginPage());
  assert.match(root.innerHTML, /已冻结（未锁定）/);
  assert.doesNotMatch(root.innerHTML, /btnSeed|skipToReview|startExtraction/);
});

async function checkpointFixture({ fix = false, mixed = false, conflict = false } = {}) {
  const root = scope(["#versionBar", "#checkpointMessage", "#refreshSet", "#addAction", "#filters",
    "#checkpointList", "#confirmAllPending", "#lockSet", "#copySet", "#quoteRequirement", ".source-panel"]);
  const find = root.querySelector;
  root.querySelectorAll = selectors => selectors.split(",").map(key => find(key.trim())).filter(Boolean);
  const preview = scope(["#sourceDoc", "#sourcePage", "#pageCount", "#prevPage", "#nextPage", "#openPdf", ".source-text"]);
  find(".source-panel").querySelector = preview.querySelector;
  const item = {
    id: "cp", code: "CP-001", version: 8, category: "报价与限价", severity: "red", summary: "<报价>",
    status: "pending", source_refs_json: [{ doc_id: "doc", page: 2, quote: "<限价>100" }],
  };
  const set = { id: "s", status: "draft", version_no: 2, lock_version: 9, checkpoints: [item] };
  if (mixed) set.checkpoints.push({ ...structuredClone(item), id: "fix", code: "CP-002" });
  if (fix || mixed) {
    Object.assign(set.checkpoints.at(-1).source_refs_json[0], { needs_manual_fix: true, fix_reason: "请核对<金额>" });
  }
  const writes = [], pages = [];
  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    if (url.endsWith("/batches")) return response([tender]);
    if (url.endsWith("/checkpoint-sets")) return response([set]);
    if (url.endsWith("/tender-extractions")) return response([]);
    if (url === "/api/checkpoint-sets/" + set.id) return response(set);
    if (url.startsWith("/api/documents/")) {
      pages.push(url);
      return response({ parse_status: "ok", extracted_text: url.endsWith("/2") ? "<img><限价>\n100<script>" : "封面" });
    }
    const body = opts.body && JSON.parse(opts.body);
    writes.push([opts.method, url, body]);
    if (url === "/api/checkpoint-sets/s/confirm-pending") {
      if (conflict) {
        item.summary = "其他成员刚修改的要点";
        set.lock_version++;
        return new Response("{}", { status: 409 });
      }
      item.status = "locked";
      item.version++;
      set.lock_version++;
      return response({ id: set.id, checkpoint_set_id: set.id, lock_version: set.lock_version,
        confirmed_count: 1, skipped_needs_fix_count: mixed ? 1 : 0, pending_remaining: mixed ? 1 : 0 });
    }
    if (url === "/api/checkpoints/cp") {
      if (body.summary) return new Response("{}", { status: 409 });
      item.status = body.status;
      item.version++;
      set.lock_version++;
      return response({ ...item, checkpoint_set_id: set.id });
    }
    if (url.endsWith("/quote-requirement")) {
      set.quote_requirement = body.quote_requirement;
      set.lock_version++;
    }
    if (url.endsWith("/lock")) set.status = "locked";
    if (url.endsWith("/copy-draft")) Object.assign(set, { id: "new", status: "draft", version_no: 3 });
    return response(set);
  };
  await renderCheckpointsPage(root, "a", {}, beginPage());
  const list = find("#checkpointList");
  const click = action => {
    const button = { dataset: { action, index: "0" }, closest: () => ({ dataset: { id: "cp" } }) };
    return list.events.click({ target: { closest: () => button } });
  };
  return { list, click, find, writes, pages, text: preview.querySelector(".source-text") };
}

test("点出处联动原文，跨行引文安全高亮，编辑遇 409 提示并可刷新", async () => {
  const { list, click, find, writes, pages, text } = await checkpointFixture();
  assert.match(list.innerHTML, /&lt;报价&gt;/);
  await click("source");
  assert.deepEqual(pages, ["/api/documents/doc/pages/1", "/api/documents/doc/pages/2"]);
  assert.match(text.innerHTML, /&lt;img&gt;<mark class="quote-hit">&lt;限价&gt;\n100<\/mark>&lt;script&gt;/);
  assert.doesNotMatch(text.innerHTML, /<img|<script/);
  await click("edit");
  assert.match(list.innerHTML, /保存修改/);
  const elements = Object.fromEntries(Object.entries({
    category: "报价与限价", severity: "red", summary: "总价限制", doc: "doc", page: "2", quote: "<限价>100",
  }).map(([key, value]) => [key, { value }]));
  await list.events.submit({ preventDefault() {}, target: { elements } });
  assert.equal(writes[0][2].expected_version, 8);
  assert.equal(writes[0][2].source_refs_json[0].page, 2);
  assert.match(find("#checkpointMessage").innerHTML, /他人已修改此条，请刷新后再改.*刷新要点表/);
  find("#refreshSet").events.click();
  await tick();
  assert.doesNotMatch(list.innerHTML, /保存修改/);
});

test("草稿待确认禁锁，确认后用新版本锁定，复制转入新版", async () => {
  const { click, find, writes } = await checkpointFixture();
  const bar = find("#versionBar");
  assert.match(bar.innerHTML, /待确认 1 条[\s\S]*id="lockSet"[^>]*disabled/);
  await click("confirm");
  assert.match(bar.innerHTML, /已确认 1 条 · 待确认 0 条/);
  assert.doesNotMatch(bar.innerHTML, /disabled/);
  await find("#lockSet").events.click();
  assert.deepEqual(writes, [
    ["PATCH", "/api/checkpoints/cp", { expected_version: 8, status: "locked" }],
    ["POST", "/api/checkpoint-sets/s/lock", { expected_lock_version: 10 }],
  ]);
  assert.match(bar.innerHTML, /已锁定[\s\S]*复制为新版/);
  window.confirm = () => true;
  await find("#copySet").events.click();
  assert.match(bar.innerHTML, /第 3 版 · 草稿/);
});

test("取消批量确认不写入，确认后隐藏按钮并按新版本锁定整表", async t => {
  let allow = false;
  const notice = t.mock.method(document.body, "appendChild", () => {});
  t.mock.method(window, "confirm", msg => {
    assert.equal(msg, "确认将当前 1 条待确认要点全部标为「已确认」？建议先重点核对废标红线与限价信息。");
    return allow;
  });
  const { find, writes } = await checkpointFixture();
  const bar = find("#versionBar");
  assert.match(bar.innerHTML, /id="confirmAllPending"\s*>批量确认待确认要点（1 条）[\s\S]*id="lockSet"[^>]*disabled/);
  await find("#confirmAllPending").events.click();
  assert.deepEqual(writes, []);
  allow = true;
  await find("#confirmAllPending").events.click();
  assert.equal(notice.mock.calls.at(-1).arguments[0].textContent, "已批量确认 1 条要点");
  assert.doesNotMatch(bar.innerHTML, /confirmAllPending|disabled/);
  assert.match(bar.innerHTML, /已确认 1 条 · 待确认 0 条[\s\S]*id="lockSet"/);
  await find("#lockSet").events.click();
  assert.deepEqual(writes, [
    ["POST", "/api/checkpoint-sets/s/confirm-pending", { expected_lock_version: 9 }],
    ["POST", "/api/checkpoint-sets/s/lock", { expected_lock_version: 10 }],
  ]);
  assert.equal(notice.mock.calls.at(-1).arguments[0].textContent, "要点表已更新");
});

test("批量确认跳过需修正项，仅剩需修正项时禁用批量确认与锁定", async t => {
  const notice = t.mock.method(document.body, "appendChild", () => {});
  t.mock.method(window, "confirm", msg => {
    assert.equal(msg, "确认将当前 1 条待确认要点标为「已确认」？另有 1 条标为需先编辑修改，不会自动确认。");
    return true;
  });
  const { find, writes, list } = await checkpointFixture({ mixed: true });
  const bar = find("#versionBar");
  assert.match(bar.innerHTML, /待确认 2 条[\s\S]*id="confirmAllPending"\s*>批量确认待确认要点（1 条）/);
  await find("#confirmAllPending").events.click();
  assert.equal(writes.length, 1);
  assert.equal(notice.mock.calls.at(-1).arguments[0].textContent, "已批量确认 1 条，另有 1 条需先编辑修改");
  assert.match(bar.innerHTML, /已确认 1 条 · 待确认 1 条/);
  assert.match(bar.innerHTML, /id="confirmAllPending" disabled[\s\S]*id="lockSet"[^>]*disabled/);
  assert.match(bar.innerHTML, /剩余待确认要点均需先编辑修改保存后再确认/);
  assert.match(list.innerHTML, /CP-001[\s\S]*已确认[\s\S]*CP-002[\s\S]*待确认[\s\S]*请先点「编辑」/);
});

test("编辑时禁用批量确认，保护未保存的修改", async t => {
  t.mock.method(window, "confirm", () => assert.fail("编辑中不应弹出确认框"));
  const { click, find, writes } = await checkpointFixture();
  await click("edit");
  assert.equal(find("#confirmAllPending").disabled, true);
  await find("#confirmAllPending").events.click();
  assert.deepEqual(writes, []);
});

test("批量确认遇 409 提示刷新，刷新后显示其他成员的修改", async t => {
  t.mock.method(window, "confirm", () => true);
  const { find, list, writes } = await checkpointFixture({ conflict: true });
  await find("#confirmAllPending").events.click();
  assert.match(find("#checkpointMessage").innerHTML, /要点表已被修改，请刷新核对后再操作.*id="refreshSet"/);
  assert.doesNotMatch(list.innerHTML, /其他成员刚修改的要点/);
  find("#refreshSet").events.click();
  await tick();
  assert.match(list.innerHTML, /其他成员刚修改的要点/);
  assert.equal(writes.length, 1);
});

test("空目录禁止下载，有目录可导出 Word 和 Markdown，导出失败保留友好提示", async t => {
  const root = element(), downloads = [];
  const buttons = ["docx", "md"].map(format => ({ ...element(), dataset: { export: format } }));
  root.querySelectorAll = () => buttons;
  t.mock.method(document, "createElement", () => ({
    ...element(), click() { downloads.push([this.download, this.href]); },
  }));
  let outline = null;
  globalThis.fetch = async url => {
    if (url.endsWith("/a")) return response({ name: "项目" });
    if (url.endsWith("/outline")) return response(outline);
    if (!outline) return new Response('{"detail":"还没有可导出的投标文件目录"}', { status: 409 });
    const format = url.split("format=")[1];
    return new Response("sample", { headers: { "Content-Disposition": `attachment; filename="test.${format}"` } });
  };
  await renderOutlinePage(root, "a", {}, beginPage());
  assert.match(root.innerHTML, /尚未生成投标文件目录，请先在项目页完成招标文件拆解/);
  assert.equal(root.innerHTML.match(/disabled/g).length, 2);
  await assert.rejects(exportOutlineFile("a", "md"), { status: 409, detail: "还没有可导出的投标文件目录" });
  outline = { chapters: [{ title: "<技术>", owner_role: "tech", file_name: "甲.pdf", source_page: 2 }] };
  await renderOutlinePage(root, "a", {}, beginPage());
  assert.match(root.innerHTML, /&lt;技术&gt;[\s\S]*技术部分[\s\S]*必备[\s\S]*甲.pdf 第 2 页/);
  assert.doesNotMatch(root.innerHTML, /disabled/);
  for (const button of buttons) await button.events.click();
  assert.deepEqual(downloads.map(([name]) => name), ["test.docx", "test.md"]);
  assert.ok(downloads.every(([, href]) => href.startsWith("blob:")));
});

test("拆解轮询完成时更新草稿与直接检查入口，保留所选投标文件", async t => {
  const root = scope(["#extraction", "#reviewVersion", "#reviewModes", "#btnStartRun", "#selBidBatch"]);
  const select = root.querySelector("#selBidBatch");
  select.value = "older";
  let poll, published = false;
  const previous = globalThis.setTimeout;
  t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) => {
    if (ms === 1500) { poll = fn; return; }
    return previous(fn, ms, ...args);
  });
  globalThis.fetch = async url => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    if (url.endsWith("/batches")) return response([tender, ...["older", "newer"].map((id, i) => ({
      id, batch_no: i + 1, batch_type: "bid", documents: [], status: "sealed",
    }))]);
    if (url.endsWith("/checkpoint-sets")) return response(published
      ? [{ id: "s", status: "draft", version_no: 1, checkpoint_count: 1 }] : []);
    if (url.endsWith("/tender-extractions")) return response([{ id: "j", status: "running" }]);
    if (url.endsWith("/j")) {
      published = true;
      return response({ status: "completed", candidate_bid_deadline: "2027-03-01T01:00:00Z" });
    }
    return response([]);
  };
  await renderProjectDetailPage(root, "a", {}, beginPage());
  const finish = poll;
  poll = null;
  await finish();
  assert.equal(poll, null);
  assert.match(root.querySelector("#extraction").innerHTML, /去核对要点表[\s\S]*系统读到候选截标时间/);
  assert.match(root.querySelector("#reviewModes").innerHTML, /value="skip_stage1" checked/);
  assert.equal(root.querySelector("#btnStartRun").disabled, false);
  assert.equal(select.value, "older");
});

test("取消拆解先二次确认，排队任务取消后可重开", async t => {
  const root = scope(["#extraction"]);
  const host = root.querySelector("#extraction");
  const cancel = element();
  host.querySelector = key => key === "#cancelExtraction" ? cancel : null;
  let allowed = false, calls = 0;
  t.mock.method(window, "confirm", () => allowed);
  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    if (url.endsWith("/batches")) return response([tender]);
    if (url.endsWith("/tender-extractions")) return response([{ id: "j", status: "queued" }]);
    if (url === "/api/tender-extractions/j/cancel" && opts.method === "POST") {
      calls++;
      return response({ id: "j", status: "cancelled" });
    }
    return response([]);
  };
  await renderProjectDetailPage(root, "a", {}, beginPage());
  await cancel.events.click();
  assert.equal(calls, 0);
  allowed = true;
  await cancel.events.click();
  assert.equal(calls, 1);
  assert.match(host.innerHTML, /已取消拆解[\s\S]*开始拆解招标文件/);
});

test("需修正要点提示原因，直接确认禁用", async () => {
  const { list } = await checkpointFixture({ fix: true });
  assert.match(list.innerHTML, /checkpoint-card needs-fix/);
  assert.match(list.innerHTML, /请核对&lt;金额&gt;.*编辑/);
  assert.match(list.innerHTML, /data-action="confirm" disabled/);
});

function changeRoot() {
  const root = scope(["#changeProgress", "#comparison", "#changeUpload"]);
  root.querySelector("#changeProgress").querySelector = scope(["#cancelChange"]).querySelector;
  root.querySelector("#changeUpload").querySelector =
    scope(["#changeNumber", "#issuedDate", "#changeFiles", '[role="alert"]']).querySelector;
  root.querySelector("#comparison").querySelector =
    scope([".source-panel", "#changeConflicts", "#applyChange", "#rejectChange", "#processed"]).querySelector;
  return root;
}
const file = { id: "b", batch_type: "addendum", status: "sealed", addendum_seq: 1, official_issued_date: "2027-01-01" };
function changeApi(jobs, proposals = []) {
  if (typeof jobs !== "function") throw new Error("需提供任务列表");
  return url => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    if (url.endsWith("/checkpoint-sets")) return response([{ id: "s", status: "locked" }]);
    if (url.endsWith("/batches")) return response([file]);
    if (url.endsWith("/addendum-jobs")) return response(jobs());
    if (url.endsWith("/addendum-proposals")) return response(proposals);
    if (url.endsWith("/addendum-proposals/p")) return response(proposals[0]);
    throw new Error(url);
  };
}

test("招标变更轮询不能覆盖取消，切换身份中止请求并丢弃迟到结果", async t => {
  let poll, release, inFlight;
  const old = globalThis.setTimeout;
  t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) => {
    if (ms === 1500) { poll = fn; return; }
    return old(fn, ms, ...args);
  });
  t.mock.method(window, "confirm", () => true);
  const job = { id: "j", project_id: "a", batch_id: "b", status: "running", pages_done: 1, pages_total: 2 };
  const root = changeRoot(), host = root.querySelector("#changeProgress");
  const read = changeApi(() => [job]);
  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/j/cancel")) return response({ ...job, cancel_requested_at: "now" });
    if (url.endsWith("/j")) {
      inFlight = opts.signal;
      return new Promise(resolve => { release = () => resolve(response(job)); });
    }
    return read(url);
  };
  await renderAddendumPage(root, "a", {}, beginPage());
  assert.match(host.innerHTML, /页面读取 · 1 \/ 2[\s\S]*分段解析/);
  const late = poll();
  await host.querySelector("#cancelChange").events.click();
  release();
  await late;
  assert.match(host.innerHTML, /正在取消/);
  const pending = poll();
  beginPage();
  assert.ok(inFlight.aborted);
  host.innerHTML = "乙";
  release();
  await pending;
  assert.equal(host.innerHTML, "乙");
});

function decisionRow(item, values) {
  const row = scope([".diff-fields", "[data-invalid]"]);
  row.dataset = { item };
  const panel = row.querySelector(".diff-fields");
  const inputs = Object.entries(values).map(([name, value]) => ({ name, value }));
  panel.querySelectorAll = () => inputs;
  const buttons = ["accept", "reject", "parse_error"].map(choice => ({
    ...element(), dataset: { choice }, setAttribute(key, value) { this[key] = value; },
  }));
  row.querySelectorAll = key => key === "[data-choice]" ? buttons : [];
  row.choose = key => buttons.find(b => b.dataset.choice === key).events.click();
  row.fill = (key, value) => {
    inputs.find(i => i.name === key).value = value;
    panel.events.input();
  };
  return row;
}

const pendingChange = { ...file, id: "p", addendum_batch_id: "b", project_id: "a", status: "pending_confirm",
  base_status: "locked", base_version_no: 1, base_checkpoints_by_lineage: {}, addendum_documents: [] };

test("变更决策需全部有效，拒绝虚假日期与错误限价，切换选择不提交残留手填值", async () => {
  const root = changeRoot(), host = root.querySelector("#comparison");
  const when = decisionRow("d", { deadline: "" });
  const lot = decisionRow("l", { lot_code: "A", budget_amount_yuan: "", max_ceiling_price_yuan: "100", min_abnormal_price_yuan: "100" });
  const point = decisionRow("c", {});
  host.querySelectorAll = () => [when, lot, point];
  const read = changeApi(() => [], [{ ...pendingChange, diff_items_json: [
    { item_id: "d", kind: "project_info", field: "bid_deadline", new_value: { raw_text: "<未知>", iso_datetime: null } },
    { item_id: "l", kind: "project_info", field: "lot_limits", new_value: { lot_code: "A" } },
    { item_id: "c", kind: "checkpoint", action: "modify", summary: "<script>", source_refs: [] },
  ] }]);
  let sent;
  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/apply")) { sent = JSON.parse(opts.body); return response({ status: "applied" }); }
    return read(url);
  };
  await renderAddendumPage(root, "a", {}, beginPage());
  assert.match(host.innerHTML, /&lt;未知&gt;[\s\S]*读取有误[\s\S]*&lt;script&gt;/);
  const apply = host.querySelector("#applyChange"), count = host.querySelector("#processed");
  assert.equal(apply.disabled, true);
  point.choose("parse_error");
  when.choose("parse_error");
  when.fill("deadline", "2027-02-30T09:00");
  lot.choose("parse_error");
  assert.equal(count.textContent, "已处理 1 / 3 项");
  when.fill("deadline", "2028-02-29T09:00");
  for (const amount of ["0", "-1", "123.456", "1e2", "100", "10000000000000000"]) {
    lot.fill("min_abnormal_price_yuan", amount);
    assert.ok(apply.disabled);
  }
  lot.fill("min_abnormal_price_yuan", "99.99");
  assert.equal(apply.disabled, false);
  lot.fill("max_ceiling_price_yuan", "");
  lot.fill("budget_amount_yuan", "100");
  assert.equal(apply.disabled, false);
  for (const low of ["100", "100.01"]) {
    lot.fill("min_abnormal_price_yuan", low);
    assert.ok(apply.disabled);
  }
  assert.match(host.innerHTML, /未单填最高限价时默认以预算金额作为最高限价/);
  lot.choose("reject");
  assert.ok(lot.querySelector(".diff-fields").hidden);
  assert.equal(count.textContent, "已处理 3 / 3 项");
  await apply.events.click();
  assert.deepEqual(sent.decisions, [
    { item_id: "d", decision: "parse_error", corrected_bid_deadline: "2028-02-29T09:00:00+08:00" },
    { item_id: "l", decision: "reject" }, { item_id: "c", decision: "parse_error" },
  ]);
  assert.equal(location.hash, "#/projects/a/checkpoints");
});

test("空变更可记录来源或关闭，关闭前二次确认，驳回后可重试", async t => {
  const root = changeRoot(), host = root.querySelector("#comparison");
  let allow = false, rejected = false;
  t.mock.method(window, "confirm", () => allow);
  globalThis.fetch = async url => {
    if (url.endsWith("/reject")) { rejected = true; return response({ status: "rejected" }); }
    return changeApi(() => [], [{ ...pendingChange, status: rejected ? "rejected" : "pending_confirm", diff_items_json: [] }])(url);
  };
  await renderAddendumPage(root, "a", {}, beginPage());
  assert.match(host.innerHTML, /未识别出要点或项目信息变更[\s\S]*仅记录变更来源[\s\S]*标记无需变更/);
  assert.equal(host.querySelector("#applyChange").disabled, false);
  await host.querySelector("#rejectChange").events.click();
  assert.equal(rejected, false);
  allow = true;
  await host.querySelector("#rejectChange").events.click();
  assert.match(root.innerHTML, /开始解析这份招标变更[\s\S]*已驳回/);
});

test("变更号和发文日期逐项校验，多文件封存后仅创建一次解析任务", async t => {
  const root = changeRoot(), upload = root.querySelector("#changeUpload");
  const number = upload.querySelector("#changeNumber"), date = upload.querySelector("#issuedDate");
  const files = upload.querySelector("#changeFiles");
  const controls = scope(['[data-drop="1"]', '[data-seal="1"]']);
  files.querySelector = controls.querySelector;
  const drop = controls.querySelector('[data-drop="1"]');
  drop.classList = { remove() {} };
  const calls = [];
  globalThis.XMLHttpRequest = class {
    upload = {};
    open(method, path) { calls.push([method, path]); }
    setRequestHeader() {}
    getResponseHeader() { return null; }
    send(file) {
      this.status = 201;
      this.responseText = JSON.stringify({ id: file.name, file_name: file.name, page_count: 1 });
      this.onload();
      this.onloadend();
    }
  };
  const read = changeApi(() => []);
  const signal = beginPage();
  t.after(() => beginPage());
  globalThis.fetch = async (url, opts) => {
    if (opts.method === "GET") return url.endsWith("/batches") ? response([]) : read(url);
    calls.push([url, opts.body && JSON.parse(opts.body)]);
    if (url.endsWith("/seal")) return response({ id: "b", status: "sealed" });
    return response(url.endsWith("/batches") ? { id: "b" } : { id: "j", status: "queued" });
  };
  await renderAddendumPage(root, "a", {}, signal);
  date.value = "2027-02-10";
  for (const bad of ["0", "-1", "2147483648", "1.5", "1e3"]) {
    number.value = bad;
    number.events.input();
    assert.ok(files.inert);
  }
  number.value = "1";
  date.value = "2027-02-30";
  date.events.input();
  assert.ok(files.inert);
  date.value = "2027-02-28";
  date.events.input();
  assert.equal(files.inert, false);
  drop.events.drop({ preventDefault() {}, dataTransfer: { files: [{ name: "a.pdf" }, { name: "b.pdf" }] } });
  await tick();
  await controls.querySelector('[data-seal="1"]').events.click();
  assert.deepEqual(calls, [
    ["/api/projects/a/batches", { batch_type: "addendum", addendum_seq: 1, official_issued_date: "2027-02-28" }],
    ["PUT", "/api/batches/b/documents"], ["PUT", "/api/batches/b/documents"],
    ["/api/batches/b/seal", { expected_document_ids: ["a.pdf", "b.pdf"] }],
    ["/api/projects/a/addendum-proposals", { batch_id: "b" }],
  ]);
  assert.match(root.querySelector("#changeProgress").innerHTML, /排队中/);
});

const submitEvent = { preventDefault() {} };
const conflict = detail => new Response(JSON.stringify({ detail }), { status: 409 });
function resultsData() {
  const detail = { lot_code: "A", source_table_type: "price_breakdown", row_type: "detail",
    page_no: 2, unit_price: "0.1000", quantity: "3.0000", line_total: "0.30", extract_status: "ok" };
  const issue = { disposition: "open", version: 7, level: "red", evidence_refs_json: [] };
  return {
    project: { id: "a", name: "项目甲" },
    run: { id: "c", project_id: "a", status: "completed", cost_cny: "1.23", checkpoint_set_was_locked_at_submit: false },
    checkpoint_set: { version_no: 2, quote_correction_rules_json: { source: "财政部令第 87 号第五十九条",
      rules: ["开标一览表", "大写金额", "小数点错位", "按单价汇总"].map(text => ({ text })) } },
    bid_documents: [{ id: "d", file_name: "甲.pdf", page_count: 3 }, { id: "e", file_name: "<乙>.pdf", page_count: 2 }],
    lot_limits: [{ lot_code: "A", max_ceiling_price: "99.00", budget_amount: "111.00", min_abnormal_price: "40.00" },
      { lot_code: "B", max_ceiling_price: "188.00" }],
    quote_items: [{ ...detail, row_type: "grand_total", source_table_type: "bid_summary",
      amount_in_words: "壹佰元整", line_total: "100.01" }, detail, { ...detail, line_total: "0.10" },
      { ...detail, row_type: "subtotal", line_total: "22.22" },
      { ...detail, lot_code: "C", extract_status: "low_confidence", item_name: "<script>" }],
    findings: [
      { ...issue, id: "f", finding_type: "ceiling_exceed", diff_reason: "超出限价<1>",
        evidence_refs_json: [{ bid_doc_id: "e", bid_page: 2, bbox_json: [[0, .12, .8, .18]] },
          { bid_doc_id: "other", bid_page: 2 }] },
      { ...issue, id: "g", finding_type: "check_failed", diff_reason: "未能读出总价" },
      { ...issue, id: "h", level: "need_human", finding_type: "quote_math", diff_reason: "合价不一致" },
      { ...issue, id: "i", level: "yellow", code: "Y-1", checkpoint_id: "cp", disposition: "human_approved",
        disposition_reason: "线下确认", checkpoint_snapshot_text: "要点快照", diff_reason: "附件格式" },
    ],
  };
}

function setupResults(data = resultsData(), handle = () => null) {
  const root = scope(["#handling", "#findings", "#bidViewer", "#inheritance", "#retryResults"]);
  const find = root.querySelector, viewer = find("#bidViewer"), inheritance = find("#inheritance");
  viewer.querySelector = scope(["#sourceDoc", "#sourcePage", "#pageCount", "#prevPage", "#nextPage",
    "#openPdf", "#scanNotice", ".source-text"]).querySelector;
  inheritance.querySelector = scope(["#previewDetails", "#applyPrevious", "#dismissPreview", '[role="alert"]']).querySelector;
  const levels = Object.fromEntries(["all", "red", "yellow", "need_human", "check_failed"].map(level =>
    [level, { ...element(), dataset: { level }, setAttribute(key, value) { this[key] = value; } }]));
  const views = Object.fromEntries(["summary", "detail"].map(view =>
    [view, { ...element(), dataset: { view }, setAttribute(key, value) { this[key] = value; } }]));
  root.querySelectorAll = key => key === "[data-level]" ? Object.values(levels) :
    key === "[data-view]" && data.finding_groups ? Object.values(views) : [];
  ids.dialogMask = element();
  ids.closePreview = element();
  ids.dispositionForm = scope(["#reason", "#evidenceDoc", "#evidencePage", "#useCurrent", "#saveDisposition",
    "#cancelDisposition", "#saveError", "#reloadResults"]);
  function click(finding, dataset) {
    const target = { closest: key => key === "button" ? { dataset } : { dataset: { finding } } };
    return find("#findings").events.click({ target });
  }
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, method: opts.method, body: opts.body && JSON.parse(opts.body), signal: opts.signal });
    const custom = handle(url, opts);
    if (custom) return custom;
    if (url === "/api/review-runs/c/results") return response(data);
    if (url === "/api/review-runs/c/inherit-preview") return response({ has_previous_run: false });
    if (url === "/api/documents/e/pages/2?run_id=c") return response({
      parse_route: "native", parse_status: "ok", extracted_text: "𠮷\n<甲>&\n尾",
      bbox_index_json: [{ start: 0, end: 1, bbox: [0, 0, 1, .1] }, { start: 2, end: 6, bbox: [0, .1, 1, .2] }],
    });
    if (url === "/api/documents/d/pages/1?run_id=c") return response({
      parse_route: "vlm", parse_status: "ok", extracted_text: "扫描<页>", bbox_index_json: [],
    });
    return response({ parse_status: "failed", extracted_text: "不可用文字" });
  };
  const load = async () => {
    await renderRunResultsPage(root, "a", "c", beginPage());
    await tick();
  };
  function clickGroup(group, dataset) {
    const target = { closest: key => key === "button" ? { dataset } : key === "[data-group]" ? { dataset: { group } } : null };
    return find("#findings").events.click({ target });
  }
  return { root, find, viewer, inheritance, calls, levels, views, click, clickGroup, load, form: ids.dispositionForm };
}

test("结果拒绝其他项目，未校验通过不请求预览和投标原文", async () => {
  const data = resultsData();
  data.run.project_id = "b";
  const { root, load, calls } = setupResults(data);
  await load();
  assert.match(root.innerHTML, /与当前项目不符/);
  assert.doesNotMatch(root.innerHTML, /项目甲|报价核对/);
  assert.equal(calls.length, 1);
});

test("本轮限价、报价全候选、异常行和评标参考原序，失败单列且可叠加处理筛选", async () => {
  const { root, find, levels, load, click } = setupResults();
  await load();
  const html = root.innerHTML;
  assert.match(html, /要点表未经人工锁定[\s\S]*第 2 版[\s\S]*本轮费用 1.23 元/);
  assert.match(html, /废标风险 1[\s\S]*扣分提醒 1[\s\S]*待人工确认 1[\s\S]*系统未完成检查 1/);
  for (const text of ["分包 A", "分包 B", "分包 C", "99.00 元", "111.00 元", "40.00 元", "188.00 元",
    "小写总价", "100.01 元", "壹佰元整", "分项合价汇总", "0.40 元", "0.60 元", "分项小计", "22.22 元",
    "读取存疑", "存在超过最高限价", "报价计算或金额需核对", "报价部分系统未完成检查", "仅供评标时参考，不参与超限判定"]) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /87 号第五十九条[\s\S]*<li>开标一览表.*大写金额.*小数点错位.*按单价汇总/);
  const list = find("#findings");
  levels.red.events.click();
  assert.match(list.innerHTML, /超出限价&lt;1&gt;[\s\S]*人工确认无问题[\s\S]*系统判错了/);
  assert.doesNotMatch(list.innerHTML, /未能读出总价|附件格式|合价不一致|data-ref="1"/);
  levels.check_failed.events.click();
  assert.match(list.innerHTML, /系统未完成检查，请人工核对[\s\S]*看过了，没问题[\s\S]*需要改稿/);
  assert.doesNotMatch(list.innerHTML, /人工确认无问题|系统判错了|系统认定违规/);
  const status = find("#handling");
  status.value = "handled";
  status.events.change();
  assert.match(list.innerHTML, /暂无问题记录/);
  levels.all.events.click();
  assert.match(list.innerHTML, /已处理[\s\S]*线下确认[\s\S]*修改处理结果/);
  click("i", { edit: "" });
  assert.match(list.innerHTML, /撤回处理结果/);
  assert.match(findingsSummaryPills({ red: 0, yellow: 0, need_human: 0, check_failed: 0 }), /green.*未发现问题/);
  assert.match(findingsSummaryPills({ red: 1, yellow: 2, need_human: 3, check_failed: 4 }),
    /废标风险 1.*扣分提醒 2.*待人工确认 3.*系统未完成检查 4/);
});

const checklist = "- CP-001：检查签字\n- CP-002：检查盖章";
for (const [type, fields, title] of [
  ["ceiling_exceed", {}, "报价整体核对"],
  ["quote_math", {}, "报价整体核对"],
  ["check_failed", {}, "报价整体核对"],
  ["compliance_gap", { checkpoint_snapshot_text: "投标文件签字盖章自检清单", diff_reason: checklist }, "签字盖章自检清单"],
  ["compliance_gap", { checkpoint_snapshot_text: "平台另交自检清单" }, "平台另交自检清单"],
  ["compliance_gap", { checkpoint_snapshot_text: "其他自检清单", diff_reason: "有效期至" }, "人工自检清单"],
  ["compliance_gap", { diff_reason: "证照有效期至 2026-01-01" }, "证照有效期护栏"],
  ["compliance_gap", {}, "全书合规提醒"],
  ["compliance_gap", { checkpoint_id: "cp", checkpoint_snapshot_text: "签字盖章" }, "关联要点"],
  ["compliance_gap", { checkpoint_id: "cp", code: "CP-003" }, "CP-003"],
]) {
  test(`结果卡片与处理弹窗标题一致（${type}，${title}）`, async () => {
    const data = resultsData();
    data.findings = [{ id: "f", disposition: "open", level: "need_human", finding_type: type, ...fields }];
    const { find, click, load } = setupResults(data);
    await load();
    const card = find("#findings").innerHTML;
    assert.ok(card.includes(`<b>${title}</b>`), card);
    if (fields.diff_reason === checklist) assert.ok(card.includes(`<p>${checklist}</p>`));
    click("f", { choice: "fixed" });
    assert.ok(ids.layer.innerHTML.includes(`<h2>需要改稿 · ${title}</h2>`), ids.layer.innerHTML);
  });
}

test("扫描页仅定位页码，跨文件点击高亮重叠行，判错快捷引用本轮页，冲突刷新", async () => {
  const { viewer, load, click, calls, form } = setupResults(resultsData(), url =>
    url.endsWith("/disposition") ? conflict("他人已处理此条，请刷新后再试") : null);
  await load();
  const view = viewer.querySelector, input = form.querySelector;
  assert.match(viewer.innerHTML, /仅定位到页码/);
  assert.equal(view("#scanNotice").hidden, false);
  assert.equal(view(".source-text").innerHTML, "扫描&lt;页&gt;");
  await view("#nextPage").events.click();
  assert.match(view(".source-text").textContent, /没有读到可用文字/);
  await click("f", { ref: "0" });
  assert.equal(view("#scanNotice").hidden, true);
  assert.equal(view(".source-text").innerHTML, '𠮷\n<mark class="quote-hit">&lt;甲&gt;&amp;</mark>\n尾');
  view("#sourcePage").value = "3";
  await view("#sourcePage").events.change();
  assert.equal(view("#sourcePage").value, 2);
  click("f", { choice: "overruled_false_positive" });
  assert.match(ids.layer.innerHTML, /用右侧正在看的这一页/);
  input("#useCurrent").events.click();
  assert.equal(input("#evidenceDoc").value, "e");
  assert.equal(input("#evidencePage").value, 2);
  input("#reason").value = "  ";
  await form.events.submit(submitEvent);
  input("#reason").value = "依据正文";
  input("#evidencePage").value = "3";
  await form.events.submit(submitEvent);
  assert.ok(calls.every(c => c.method === "GET"));
  input("#useCurrent").events.click();
  await form.events.submit(submitEvent);
  assert.equal(calls.at(-1).url, "/api/review-findings/f/disposition");
  assert.equal(calls.at(-1).method, "PATCH");
  assert.deepEqual(calls.at(-1).body, { expected_version: 7, disposition: "overruled_false_positive",
    disposition_reason: "依据正文", override_evidence_refs: [{ bid_doc_id: "e", bid_page: 2 }] });
  assert.match(input("#saveError").innerHTML, /他人已处理.*刷新[\s\S]*刷新检查结果/);
  await input("#reloadResults").events.click();
  assert.equal(calls.filter(c => c.url.endsWith("/results")).length, 2);
});

test("演练与清理禁处置和沿用，清理遮蔽金额与差异，重读历史不查当前页", async () => {
  for (const mode of ["drill", "purged", "history"]) {
    const data = resultsData();
    data.project.is_drill = mode === "drill";
    data.project.purged_at = mode === "purged" ? "2026-12-20" : null;
    data.page_history_unavailable = mode === "history";
    const { root, load, calls, viewer, find } = setupResults(data);
    await load();
    const html = root.innerHTML + find("#findings").innerHTML;
    if (mode !== "history") {
      assert.doesNotMatch(html, /data-choice|修改处理结果|一键沿用/);
      assert.ok(!calls.some(c => c.url.endsWith("/inherit-preview")));
    }
    if (mode === "drill") {
      assert.ok(html.includes(notice));
      assert.doesNotMatch(html, /要点表未经人工锁定/);
    } else {
      assert.ok(!calls.some(c => c.url.includes("/pages/")));
      if (mode === "purged") {
        assert.match(viewer.innerHTML, /disabled>打开原始 PDF/);
        assert.match(html, /已随结标清理隐藏/);
        assert.doesNotMatch(html, /99.00|1.23 元|壹佰元整|要点快照|超出限价|附件格式/);
      } else assert.match(html, /无法还原当时的逐页原文/);
    }
  }
});

const preview = {
  has_previous_run: true,
  eligible: [{ checkpoint_code: "C-1", disposition: "human_approved", disposition_reason: "<核对过>" }],
  ineligible: [{ checkpoint_code: "C-2", reason: "问题级别升高" }],
};

test("沿用明细同时展示两类，取消不写，确认后重读结果和预览，全部不可沿用可查看原因并收起", async () => {
  const data = resultsData();
  let applied = false;
  const { inheritance, load, calls, find } = setupResults(data, url => {
    if (url.endsWith("/inherit-preview")) return response(applied ? { ...preview, eligible: [] } : preview);
    if (url.endsWith("/inherit")) {
      applied = true;
      data.findings[0].disposition = "human_approved";
      return response({ applied_count: 1, skipped_count: 1 });
    }
  });
  await load();
  const button = inheritance.querySelector;
  assert.match(inheritance.innerHTML, /上一轮已确认的 1 条可沿用/);
  button("#previewDetails").events.click();
  assert.match(ids.layer.innerHTML, /C-1[\s\S]*&lt;核对过&gt;[\s\S]*C-2[\s\S]*问题级别升高/);
  ids.closePreview.events.click();
  window.confirm = () => false;
  await button("#applyPrevious").events.click();
  assert.equal(applied, false);
  window.confirm = () => true;
  await button("#applyPrevious").events.click();
  await tick();
  assert.deepEqual(calls.filter(c => c.method === "POST").map(c => c.body), [{}]);
  assert.equal(calls.filter(c => c.url.endsWith("/results")).length, 2);
  assert.equal(calls.filter(c => c.url.endsWith("/inherit-preview")).length, 2);
  assert.match(find("#findings").innerHTML, /data-finding="f"[\s\S]*已处理/);
  assert.match(inheritance.innerHTML, /本轮没有可沿用的处理结果[\s\S]*查看原因/);
  assert.doesNotMatch(inheritance.innerHTML, /一键沿用/);
  button("#previewDetails").events.click();
  assert.match(ids.layer.innerHTML, /问题级别升高/);
  button("#dismissPreview").events.click();
  assert.equal(inheritance.innerHTML, "");
});

test("切身份中止在途沿用预览与写请求，迟到响应不得刷新或展示", async () => {
  for (const suffix of ["/inherit-preview", "/inherit"]) {
    let release;
    const { root, inheritance, load, calls } = setupResults(resultsData(), url => {
      if (url.endsWith(suffix)) return new Promise(resolve => { release = () => resolve(response(preview)); });
      if (url.endsWith("/inherit-preview")) return response(preview);
    });
    await load();
    window.confirm = () => true;
    const pending = suffix === "/inherit" ? inheritance.querySelector("#applyPrevious").events.click() : null;
    beginPage();
    assert.ok(calls.at(-1).signal.aborted);
    root.innerHTML = inheritance.innerHTML = "乙";
    release();
    await pending;
    await tick();
    assert.equal(root.innerHTML, "乙");
    assert.equal(inheritance.innerHTML, "乙");
    assert.equal(calls.filter(c => c.url.endsWith("/results")).length, 1);
  }
});

async function settingsFixture(project = {}, handle = () => null) {
  const root = scope(["#memberUser", "#memberRole", "#addMember", "#memberError",
    "#confirmName", "#purgeButton", "#purgeForm", "#purgeError"]);
  const role = { ...element(), dataset: { role: "0" } };
  const remove = { ...element(), dataset: { remove: "0" } };
  root.querySelectorAll = key => ({ "[data-role]": [role], "[data-remove]": [remove] })[key] || [];
  const calls = [], person = { id: "u", display_name: "甲", department: "研发部", email: "a@example.org" };
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, method: opts.method, body: opts.body && JSON.parse(opts.body) });
    const custom = handle(url, opts);
    if (custom) return custom;
    if (url === "/api/projects/a") return response({ id: "a", name: "甲<项目>", my_role: "admin", ...project });
    if (url === "/api/tenant/users") return response([person, { id: "v", display_name: "乙" }]);
    if (url === "/api/projects/a/members") return response([{ ...person, user_id: "u", role: "admin" }]);
    return conflict("项目至少要保留一位负责人");
  };
  await renderProjectSettingsPage(root, "a", { me: { user_id: "u" } }, beginPage());
  return { root, role, remove, calls, find: root.querySelector };
}

test("普通成员和已清理项目只读，不请求企业人员，无管理或清理控件", async () => {
  for (const project of [{ my_role: "commercial" }, { purged_at: "2026-12-20T08:00:00Z", purge_status: "completed" }]) {
    const { root, calls } = await settingsFixture(project);
    assert.equal(calls.length, 2);
    assert.match(root.innerHTML, /研发部 · a@example.org[\s\S]*项目负责人/);
    assert.match(root.innerHTML, project.purged_at ? /已完成结标清理[\s\S]*项目只读/ : /只有项目负责人可以执行结标清理/);
    assert.doesNotMatch(root.innerHTML, /添加成员|data-role|移出成员|确认永久清理|confirmName/);
  }
});

test("添加时过滤已加入人员，降级和移出最后负责人均保留原角色并提示", async () => {
  const { root, role, remove, find, calls } = await settingsFixture();
  assert.match(root.innerHTML, /<option value="v">乙/);
  assert.doesNotMatch(root.innerHTML, /<option value="u">/);
  role.value = "tech";
  await role.events.change();
  assert.equal(role.value, "admin");
  assert.match(find("#memberError").textContent, /至少要保留一位负责人/);
  assert.deepEqual(calls.at(-1), { method: "PATCH", url: "/api/projects/a/members/u", body: { role: "tech" } });
  window.confirm = () => false;
  await remove.events.click();
  assert.equal(calls.at(-1).method, "PATCH");
  window.confirm = () => true;
  await remove.events.click();
  assert.equal(calls.at(-1).method, "DELETE");
  assert.match(find("#memberError").textContent, /至少要保留一位负责人/);
  find("#memberUser").value = "v";
  find("#memberRole").value = "commercial";
  await find("#addMember").events.submit(submitEvent);
  assert.deepEqual(calls.find(c => c.method === "POST"), {
    method: "POST", url: "/api/projects/a/members", body: { user_id: "v", role: "commercial" },
  });
  assert.equal(calls.filter(c => c.url === "/api/projects/a").length, 2);
});

test("清理完整名称严格匹配、二次确认、防重复，显示删除数和物理清理提醒并立即只读", async () => {
  const { root, find, calls } = await settingsFixture({}, url => url.endsWith("/purge") ?
    response({ purged_at: "2026-12-20T05:00:00Z", purge_status: "failed", purge_receipt: { storage: { deleted: 13, remaining: 2 } }, physical_cleanup_pending: true }) : null);
  const field = find("#confirmName"), button = find("#purgeButton"), submit = find("#purgeForm").events.submit;
  assert.match(root.innerHTML, /数据库自动备份保留期与外部大模型服务商留存规则/);
  assert.match(root.innerHTML, /id="purgeButton" type="submit" disabled/);
  for (const name of ["甲", "甲<项目> ", "甲<项目>"]) {
    field.value = name;
    field.events.input();
    assert.equal(button.disabled, name !== "甲<项目>");
  }
  window.confirm = () => false;
  await submit(submitEvent);
  assert.ok(!calls.some(c => c.method === "POST"));
  window.confirm = () => true;
  await Promise.all([submit(submitEvent), submit(submitEvent)]);
  assert.deepEqual(calls.filter(c => c.method === "POST"), [
    { method: "POST", url: "/api/projects/a/purge", body: { confirm_project_name: "甲<项目>" } },
  ]);
  assert.match(root.innerHTML, /项目只读[\s\S]*已删除 13 个存储对象[\s\S]*后台仍需完成剩余物理清理，请通知管理员核查/);
  assert.doesNotMatch(root.innerHTML, /添加成员|移出成员|确认永久清理|已完成结标清理/);
});

test("工作台已完成直达结果，其他轮次到进度，操作记录按人及系统筛选", async () => {
  const root = scope(["#auditOperator", "#auditRows"]);
  const runs = ["completed", "failed", "running", "cancelled", "queued"].map((status, id) => ({ id: String(id), status }));
  const links = runs.map(run => ({ ...element(), getAttribute: () => run.id }));
  root.querySelectorAll = key => key === "[data-open-run]" ? links : [];
  globalThis.fetch = async url => {
    if (url.endsWith("/a")) return response({ id: "a", name: "甲" });
    if (url.endsWith("/review-runs")) return response(runs);
    if (url.includes("/audit-logs")) return response([{ operator_name: "<甲>", reason: "手动" }, { reason: "自动处理" }]);
    return response([]);
  };
  await renderProjectDetailPage(root, "a", {}, beginPage());
  assert.match(root.innerHTML, /#\/projects\/a\/settings/);
  links.forEach((link, i) => {
    link.events.click();
    assert.equal(location.hash, "#/projects/a/runs/" + i + (i ? "" : "/results"));
  });
  const change = value => root.querySelector("#auditOperator").events.change({ target: { value } });
  change("系统自动");
  assert.doesNotMatch(root.querySelector("#auditRows").innerHTML, /手动/);
  change("<甲>");
  assert.match(root.querySelector("#auditRows").innerHTML, /&lt;甲&gt;/);
  assert.doesNotMatch(root.querySelector("#auditRows").innerHTML, /自动处理/);
  change("");
  assert.match(root.querySelector("#auditRows").innerHTML, /手动[\s\S]*自动处理/);
});

test("处理理由校验与版本更新，改稿允许不写备注，暂不沿用在本页保持收起", async () => {
  for (const [id, choice] of [["h", "fixed"], ["g", "need_human_resolved"], ["f", "human_approved"]]) {
    const data = resultsData();
    const { load, click, form, find, inheritance, calls } = setupResults(data, (url, opts) => {
      if (url.endsWith("/inherit-preview")) return response(preview);
      if (opts.method === "PATCH") {
        const item = data.findings.find(f => f.id === id);
        Object.assign(item, JSON.parse(opts.body), { version: 8 });
        return response(item);
      }
    });
    await load();
    inheritance.querySelector("#dismissPreview").events.click();
    click(id, { choice });
    form.querySelector("#reason").value = "";
    await form.events.submit(submitEvent);
    if (choice !== "fixed") {
      assert.ok(calls.every(c => c.method === "GET"));
      form.querySelector("#reason").value = " 核对无误 ";
      await form.events.submit(submitEvent);
    }
    assert.deepEqual(calls.find(c => c.method === "PATCH").body, {
      expected_version: 7, disposition: choice, disposition_reason: choice === "fixed" ? null : "核对无误",
    });
    assert.match(find("#findings").innerHTML, choice === "fixed" ? /已处理 · 需要改稿/ : /处理理由 · 核对无误/);
    assert.equal(calls.filter(c => c.url.endsWith("/inherit-preview")).length, 1);
  }
});

test("快速换页丢弃旧扫描页响应，打开原件使用本轮正在看的文件与页码", async t => {
  let release, opened;
  const { load, click, viewer } = setupResults(resultsData(), url => {
    if (url.includes("/d/pages/1?")) return new Promise(resolve => {
      release = () => resolve(response({ parse_status: "ok", parse_route: "vlm", extracted_text: "旧扫描页" }));
    });
    if (url === "/api/documents/e/url") return response({ url: "https://example.org/current.pdf" });
  });
  const previous = window.open;
  t.after(() => { window.open = previous; });
  window.open = (...args) => { opened = args; };
  await load();
  await click("f", { ref: "0" });
  release();
  await tick();
  assert.match(viewer.querySelector(".source-text").innerHTML, /quote-hit/);
  assert.equal(viewer.querySelector("#scanNotice").hidden, true);
  await viewer.querySelector("#openPdf").events.click();
  assert.deepEqual(opened, ["https://example.org/current.pdf#page=2", "_blank", "noopener"]);
});

test("大写路由进入结果及设置，离开结果页取消其在途请求", async () => {
  let signal, release;
  globalThis.fetch = async (url, opts) => {
    if (url === "/api/me") return response({ user_id: "u" });
    if (url === "/api/dev/identities" || url === "/api/projects") return response([]);
    if (url === "/api/review-runs/c/results") {
      signal = opts.signal;
      return new Promise(resolve => { release = () => resolve(response(resultsData())); });
    }
    if (url === "/api/projects/a") return response({ id: "a", name: "项目甲", my_role: "tech" });
    if (url === "/api/projects/a/members") return response([]);
    throw new Error(url);
  };
  if (!window.events.hashchange) {
    await import("../src/bid_precheck/static/js/main.js");
    await tick();
  }
  location.hash = "#/PROJECTS/A/RUNS/C/RESULTS";
  window.events.hashchange();
  await tick();
  assert.ok(signal && !signal.aborted);
  location.hash = "#/PROJECTS/A/SETTINGS";
  window.events.hashchange();
  await tick();
  assert.ok(signal.aborted);
  release();
  await tick();
  assert.match(app.innerHTML, /项目成员与结标清理/);
  assert.doesNotMatch(app.innerHTML, /交标前检查结果/);
});

const adminMe = { tenant_name: "甲<公司>", user_id: "a", display_name: "甲", is_tenant_admin: true };
const adminHash = "#/admin/users";
const userPath = "/api/admin/users";
const httpError = (status, detail) => new Response(JSON.stringify({ detail }), { status });

function accountForm(names) {
  const form = scope(["button", '[type="submit"]', '[type="button"]', '[role="alert"]']);
  form.elements = Object.fromEntries(names.split(" ").map(name => [name, { value: "" }]));
  form.fill = values => {
    for (const [key, value] of Object.entries(values)) form.elements[key].value = value;
  };
  form.reset = () => Object.values(form.elements).forEach(field => { field.value = ""; });
  form.submit = () => form.events.submit(submitEvent);
  form.error = () => form.querySelector('[role="alert"]').textContent;
  return form;
}

let accountCase = 0;
async function accountFixture(t, { me = adminMe, hash = "#/projects", dev = false, handle } = {}) {
  const previous = { window, document, location, fetch };
  t.after(() => {
    beginPage();
    Object.assign(globalThis, previous);
  });
  const login = accountForm("email password"), create = accountForm("display_name email department role password");
  const list = element(), root = element(), layer = element(), messages = [], calls = [];
  const top = scope(["#devIdentitySelect", "#changePassword", "#logout"]);
  root.querySelector = key => ({ "#createUser": create, "#loginForm": login, "#userList": list })[key] || null;
  let dialog;
  const nodes = { app: root, layer, identityBar: top, dialogMask: element() };
  globalThis.document = {
    ...previous.document,
    body: { appendChild(el) { messages.push(el.textContent); } },
    getElementById(id) {
      if (id !== "accountDialog") return nodes[id] || null;
      dialog = accountForm(layer.innerHTML.includes('name="oldPassword"')
        ? "oldPassword newPassword confirmPassword" : "newPassword confirmPassword");
      return dialog;
    },
  };
  globalThis.window = element();
  globalThis.location = { hash };
  const users = [
    { id: "a", display_name: "甲", status: "active", is_tenant_admin: true },
    { id: "b", display_name: "<乙>", email: "b@example.org", department: "<商务>", status: "active", is_tenant_admin: false },
  ];
  let buttons;
  list.querySelectorAll = () => {
    buttons = Array.from(list.innerHTML.matchAll(/data-user="(\d+)" data-action="(\w+)"([^>]*)>([^<]+)/g),
      ([, user, action, attrs, textContent]) => ({
        ...element(), dataset: { user, action }, disabled: attrs.includes("disabled"), textContent,
      }));
    return buttons;
  };
  globalThis.fetch = async (url, opts) => {
    const call = { url, method: opts.method, body: opts.body && JSON.parse(opts.body), signal: opts.signal };
    calls.push(call);
    const custom = handle?.(call);
    if (custom) return custom;
    if (url === "/api/me") return me ? response(me) : httpError(401, "请先登录");
    if (url === "/api/dev/identities") return dev ? response([{ key: "a", label: "甲", user_id: "a" }]) : httpError(404);
    if (url === "/api/projects") return response([]);
    if (url === userPath && opts.method === "GET") return response(users);
    return httpError(500, "未配置的请求");
  };
  await import(`../src/bid_precheck/static/js/main.js?account=${++accountCase}`);
  await tick();
  async function navigate(next) {
    location.hash = next;
    window.events.hashchange();
    await tick();
  }
  return {
    root, login, create, list, layer, messages, calls, navigate, top,
    get dialog() { return dialog; },
    control: id => top.querySelector("#" + id),
    action: (id, action) => buttons.find(b => b.dataset.user === String(id) && b.dataset.action === action),
    writes: () => calls.filter(call => call.method !== "GET"),
  };
}

test("正式登录防重复提交，错误和锁定就地提示，成功进入项目并显示管理员入口", async t => {
  const results = [httpError(401, "邮箱或密码错误"), httpError(429, "尝试次数过多，请稍后再试"), response(adminMe)];
  const { root, top, login, writes } = await accountFixture(t, {
    me: null, handle: ({ url }) => url === "/api/auth/login" && results.shift(),
  });
  assert.match(root.innerHTML, /<form[^>]+loginForm[\s\S]*type="email"[\s\S]*type="password"[\s\S]*登录/);
  assert.doesNotMatch(top.innerHTML + root.innerHTML, /devIdentitySelect|测试身份/);
  await login.submit();
  assert.equal(writes().length, 0);
  login.fill({ email: " a@example.org ", password: "invalid" });
  const pending = login.submit();
  assert.ok(login.querySelector("button").disabled);
  await Promise.all([pending, login.submit()]);
  assert.equal(writes().length, 1);
  assert.equal(login.error(), "邮箱或密码错误");
  await login.submit();
  assert.match(login.error(), /尝试次数过多/);
  login.fill({ password: "sample-login" });
  await login.submit();
  assert.deepEqual(writes().at(-1).body, { email: "a@example.org", password: "sample-login" });
  assert.equal(writes().at(-1).method, "POST");
  assert.match(root.innerHTML, /我的投标项目/);
  assert.match(top.innerHTML, /甲&lt;公司&gt; · 甲[\s\S]*#\/admin\/users[\s\S]*企业账号管理[\s\S]*修改密码[\s\S]*退出登录/);
});

test("开发登录保留测试身份和折叠表单，邮箱登录后切换身份先退出原会话", async t => {
  let current = null;
  const f = await accountFixture(t, { me: null, dev: true, hash: adminHash, handle: ({ url }) => {
    if (url === "/api/auth/login") return response({ ...adminMe, user_id: "b" });
    if (url === "/api/auth/logout") return response({ ok: true });
    if (url === "/api/dev/switch") { current = adminMe; return response({ label: "甲" }); }
    if (url === "/api/me" && current) return response(current);
  } });
  assert.match(f.root.innerHTML, /data-pick-identity="a"[\s\S]*<details><summary>使用邮箱和密码登录/);
  f.login.fill({ email: "b@example.org", password: "sample-login" });
  await f.login.submit();
  assert.equal(location.hash, "#/projects");
  await f.navigate(location.hash);
  assert.match(f.top.innerHTML, /devIdentitySelect[\s\S]*企业账号管理[\s\S]*修改密码[\s\S]*退出登录/);
  await f.control("devIdentitySelect").events.change({ target: { value: "a" } });
  assert.deepEqual(f.writes().map(c => c.url), ["/api/auth/login", "/api/auth/logout", "/api/dev/switch"]);
  assert.match(f.top.innerHTML, /value="a" selected/);
});

test("普通成员及缺少管理员字段的旧账号均不能从地址栏访问企业账号", async t => {
  for (const me of [{ user_id: "b", is_tenant_admin: false }, { user_id: "c" }]) {
    await t.test(me.user_id, async child => {
      const f = await accountFixture(child, { me });
      assert.doesNotMatch(f.top.innerHTML, /企业账号管理/);
      await f.navigate(adminHash);
      assert.match(f.root.innerHTML, /仅企业管理员可访问此页面[\s\S]*#\/projects/);
      assert.ok(!f.calls.some(c => c.url.startsWith(userPath)));
    });
  }
});

test("改密校验长度和一致性，原密码错误可重试，成功后关闭且提示不含密码", async t => {
  let wrong = true;
  const f = await accountFixture(t, { handle: ({ url }) => url === "/api/auth/change-password"
    && (wrong ? httpError(400, "原密码错误") : response({ ok: true })) });
  f.control("changePassword").events.click();
  const d = f.dialog;
  d.fill({ oldPassword: "sample-old", newPassword: "短", confirmPassword: "短" });
  await d.submit();
  assert.match(d.error(), /至少.*8/);
  d.fill({ newPassword: "sample-new" });
  await d.submit();
  assert.match(d.error(), /不一致/);
  assert.equal(f.writes().length, 0);
  d.fill({ confirmPassword: "sample-new" });
  await d.submit();
  assert.equal(d.error(), "原密码错误");
  assert.doesNotMatch(f.layer.innerHTML, /sample-/);
  wrong = false;
  await d.submit();
  assert.deepEqual(f.writes().at(-1).body, { old_password: "sample-old", new_password: "sample-new" });
  assert.equal(f.layer.innerHTML, "");
  assert.deepEqual(f.messages, ["密码已修改"]);
});

test("退出登录中止在途请求、关闭弹窗，后续导航仍需登录", async t => {
  const f = await accountFixture(t, { handle: ({ url }) => url === "/api/auth/logout" && response({ ok: true }) });
  f.control("changePassword").events.click();
  const project = f.calls.at(-1);
  await f.control("logout").events.click();
  assert.equal(f.writes()[0].method, "POST");
  assert.equal(f.writes()[0].url, "/api/auth/logout");
  assert.ok(project.signal.aborted);
  assert.equal(f.layer.innerHTML, "");
  assert.doesNotMatch(f.top.innerHTML, /企业账号管理|修改密码|退出登录/);
  await f.navigate(adminHash);
  assert.match(f.root.innerHTML, /loginForm/);
  assert.ok(!f.calls.some(c => c.url === userPath));
});

test("新增成员校验与防双击，邮箱冲突后可重试并清空表单、刷新列表", async t => {
  let duplicate = true;
  const f = await accountFixture(t, { hash: adminHash, handle: ({ url, method }) =>
    url === userPath && method === "POST" && (duplicate ? httpError(409, "该邮箱已被注册") : response({ id: "c" })) });
  assert.match(f.list.innerHTML, /我<\/span>[\s\S]*disabled title="不能停用当前登录账号"[\s\S]*&lt;乙&gt;[\s\S]*&lt;商务&gt;/);
  const form = f.create;
  form.fill({ display_name: " 丙 ", email: "c@example.org", role: "admin", password: "短" });
  await form.submit();
  assert.equal(f.writes().length, 0);
  form.fill({ password: "sample-first" });
  await form.submit();
  assert.equal(form.error(), "该邮箱已被注册");
  duplicate = false;
  await Promise.all([form.submit(), form.submit()]);
  assert.equal(f.writes().length, 2);
  assert.deepEqual(f.writes()[1].body, {
    display_name: "丙", email: "c@example.org", department: null, is_tenant_admin: true, password: "sample-first",
  });
  assert.equal(form.elements.password.value, "");
  assert.equal(f.calls.filter(c => c.url === userPath && c.method === "GET").length, 2);
  assert.deepEqual(f.messages, ["已新增成员"]);
});

test("角色和停用操作需确认，最后一位管理员冲突不关闭弹窗，重置密码需一致", async t => {
  const f = await accountFixture(t, { hash: adminHash, handle: ({ url, method }) => {
    if (url === userPath + "/a") return httpError(409, "企业至少要保留一位在职管理员");
    if (method !== "GET") return response({ ok: true });
  } });
  assert.ok(f.action(0, "status").disabled);
  f.action(0, "role").events.click();
  assert.equal(f.writes().length, 0);
  await f.dialog.submit();
  assert.match(f.dialog.error(), /保留一位在职管理员/);
  assert.match(f.layer.innerHTML, /转为普通成员/);
  f.dialog.querySelector('[type="button"]').events.click();
  for (const [action, body] of [["role", { is_tenant_admin: true }], ["status", { status: "disabled" }]]) {
    const count = f.writes().length;
    f.action(1, action).events.click();
    assert.match(f.layer.innerHTML, /&lt;乙&gt;/);
    assert.equal(f.writes().length, count);
    await f.dialog.submit();
    const last = f.writes().at(-1);
    assert.equal(last.method, "PATCH");
    assert.equal(last.url, userPath + "/b");
    assert.deepEqual(last.body, body);
  }
  f.action(1, "reset").events.click();
  assert.doesNotMatch(f.layer.innerHTML, /原密码/);
  f.dialog.fill({ newPassword: "sample-reset", confirmPassword: "sample-other" });
  await f.dialog.submit();
  assert.match(f.dialog.error(), /不一致/);
  assert.equal(f.writes().length, 3);
  f.dialog.fill({ confirmPassword: "sample-reset" });
  await f.dialog.submit();
  assert.equal(f.writes().at(-1).url, userPath + "/b/reset-password");
  assert.deepEqual(f.writes().at(-1).body, { new_password: "sample-reset" });
  assert.equal(f.messages.at(-1), "密码已重置，该成员需重新登录");
});

test("管理操作返回 403 时撤下入口和成员数据，返回 401 时回到登录", async t => {
  for (const status of [403, 401]) {
    await t.test(String(status), async child => {
      const f = await accountFixture(child, { hash: adminHash, handle: ({ method }) =>
        method === "PATCH" && httpError(status, "权限已变化") });
      f.action(1, "role").events.click();
      await f.dialog.submit();
      assert.equal(f.layer.innerHTML, "");
      assert.doesNotMatch(f.top.innerHTML, /企业账号管理/);
      assert.doesNotMatch(f.root.innerHTML, /createUser|userList/);
      assert.match(f.root.innerHTML, status === 403 ? /仅企业管理员可访问此页面/ : /loginForm/);
    });
  }
});

test("离开企业账号页中止请求，忽略取消的迟到响应也不能改写新页面", async t => {
  let release;
  const f = await accountFixture(t, { hash: adminHash, handle: ({ url }) => url === userPath &&
    new Promise(resolve => { release = () => resolve(httpError(403, "已失去权限")); }) });
  const request = f.calls.at(-1);
  assert.equal(request.url, userPath);
  await f.navigate("#/projects");
  assert.ok(request.signal.aborted);
  release();
  await tick();
  assert.match(f.root.innerHTML, /我的投标项目/);
  assert.match(f.top.innerHTML, /企业账号管理/);
});

test("管理员转为普通成员后立即移除入口，不再请求成员列表", async t => {
  const f = await accountFixture(t, { hash: adminHash, handle: ({ method }) =>
    method === "PATCH" && response({ id: "a", is_tenant_admin: false }) });
  f.action(0, "role").events.click();
  assert.match(f.layer.innerHTML, /你将无法再管理企业账号/);
  await f.dialog.submit();
  assert.deepEqual(f.writes()[0].body, { is_tenant_admin: false });
  assert.match(f.root.innerHTML, /仅企业管理员可访问此页面/);
  assert.doesNotMatch(f.top.innerHTML, /企业账号管理/);
  await f.navigate("#/projects");
  await f.navigate(adminHash);
  assert.equal(f.calls.filter(c => c.url === userPath).length, 1);
});

test("管理员重置当前账号密码后清除会话并回到登录表单", async t => {
  const f = await accountFixture(t, { hash: adminHash, handle: ({ method }) => method === "POST" && response({ ok: true }) });
  f.action(0, "reset").events.click();
  f.dialog.fill({ newPassword: "sample-reset", confirmPassword: "sample-reset" });
  await f.dialog.submit();
  assert.deepEqual(f.writes().map(c => c.url), [userPath + "/a/reset-password", "/api/auth/logout"]);
  assert.match(f.root.innerHTML, /loginForm/);
  assert.equal(f.layer.innerHTML, "");
  assert.deepEqual(f.messages, ["密码已重置，该成员需重新登录"]);
});

test("切换身份后迟到的管理写请求返回 401 不影响新会话", async t => {
  let release, switched = false;
  const f = await accountFixture(t, { dev: true, hash: adminHash, handle: ({ method, url }) => {
    if (method === "PATCH") return new Promise(resolve => { release = () => resolve(httpError(401, "请先登录")); });
    if (url === "/api/auth/logout") return response({ ok: true });
    if (url === "/api/dev/identities") return response([{ key: "b", label: "乙", user_id: "b" }]);
    if (url === "/api/dev/switch") {
      switched = true;
      return response({ label: "乙" });
    }
    if (switched && url === "/api/me") return response({ user_id: "b", is_tenant_admin: false });
  } });
  f.action(1, "status").events.click();
  const pending = f.dialog.submit();
  const change = f.writes()[0];
  await f.control("devIdentitySelect").events.change({ target: { value: "b" } });
  await f.navigate(location.hash);
  assert.ok(change.signal.aborted);
  release();
  await pending;
  assert.match(f.root.innerHTML, /我的投标项目/);
  assert.match(f.top.innerHTML, /value="b" selected[\s\S]*退出登录/);
  assert.doesNotMatch(f.top.innerHTML, /企业账号管理/);
  assert.doesNotMatch(f.root.innerHTML, /loginForm/);
});

test("项目摘要里的零项保持可读，只有实际问题使用警示色", () => {
  const html = findingsSummaryPills({ red: 1, yellow: 0, need_human: 2, check_failed: 0 });
  assert.match(html, /pill red">废标风险 1/);
  assert.match(html, /pill gray">扣分提醒 0/);
  assert.match(html, /pill gray">系统未完成检查 0/);
});

test("窄屏原文可回到触发按钮，减少动态效果时立即定位", () => {
  const last = window.matchMedia;
  const visits = [];
  const anchor = id => ({
    isConnected: true, hidden: true,
    focus({ preventScroll }) { visits.push([id, preventScroll]); },
    scrollIntoView({ behavior, block }) { visits.push([id, behavior, block]); },
  });
  const host = anchor("原文"), origin = anchor("原项"), back = anchor("返回");
  host.querySelector = selector => selector === ".source-back" ? back : null;
  try {
    window.matchMedia = () => ({ matches: false });
    visitSource(host, origin);
    assert.deepEqual(visits, []);
    window.matchMedia = () => ({ matches: true });
    visitSource(host, origin);
    assert.equal(back.hidden, false);
    back.onclick();
    assert.equal(back.hidden, true);
    assert.deepEqual(visits, [
      ["返回", true], ["原文", "instant", "start"],
      ["原项", true], ["原项", "instant", "center"],
    ]);
  } finally {
    if (last) window.matchMedia = last;
    else delete window.matchMedia;
  }
});

test("清理状态跨刷新取自服务端，旧标记、待处理、运行和失败均不得声称完成", async () => {
  for (const [status, label] of [[undefined, "待处理"], ["pending", "待处理"], ["running", "进行中"],
    ["failed", "失败"], ["completed", "已完成结标清理"]]) {
    const data = resultsData();
    Object.assign(data.project, { purged_at: "2026-12-20T05:00:00Z", purge_status: status,
      purge_receipt: { storage: { deleted: 5, remaining: status === "completed" ? 0 : 1 },
        document_pages: { deleted: 3, remaining: 0 }, verified_zero_residuals: status === "completed" } });
    for (let refresh = 0; refresh < 2; refresh++) {
      const settings = await settingsFixture(data.project);
      const results = setupResults(data);
      await results.load();
      globalThis.fetch = async () => response([data.project]);
      const list = scope([]);
      await renderProjectsPage(list);
      for (const page of [settings.root, results.root, list]) {
        assert.ok(page.innerHTML.includes(status === "completed" ? label : "已标记清理 · 后台物理清理" + label));
        assert.match(page.innerHTML, /项目只读[\s\S]*已删除 5 个存储对象[\s\S]*页面文字已清理 3，剩余 0/);
        if (status !== "completed") assert.doesNotMatch(page.innerHTML, /已完成结标清理|原文件已清理/);
      }
    }
  }
});

test("部分未执行与全部未执行的结果绝不渲染绿色完成", async () => {
  for (const zero of [false, true]) {
    const data = resultsData();
    data.execution_receipt = { checkpoints_total: 5, checkpoints_checked: zero ? 0 : 2, checkpoints_failed: 1,
      checkpoints_not_applicable: 1, checkpoints_manual_checklist: 1, quotes_status: "failed", quotes_items_count: 0,
      quotes_requirement: "required", zero_executed: zero, incomplete_check: !zero };
    const { root, load } = setupResults(data);
    await load();
    assert.match(root.innerHTML, /执行回执[\s\S]*人工自检 1[\s\S]*报价明细 0 条/);
    assert.match(root.innerHTML, /部分或全部核查未完成，请人工核对/);
    assert.doesNotMatch(root.innerHTML, /green">检查已完成|green">未发现问题/);
  }
});

test("报价适用性变更带版本号且锁定后只读", async () => {
  const { click, find, writes } = await checkpointFixture();
  const bar = find("#versionBar");
  assert.match(bar.innerHTML, /报价要求[\s\S]*需要报价/);
  await find("#quoteRequirement").events.change({ target: { value: "not_applicable" } });
  assert.match(bar.innerHTML, /value="not_applicable" selected/);
  await click("confirm");
  await find("#lockSet").events.click();
  assert.deepEqual(writes[0], ["PATCH", "/api/checkpoint-sets/s/quote-requirement",
    { expected_lock_version: 9, quote_requirement: "not_applicable" }]);
  assert.equal(writes[2][2].expected_lock_version, 11);
  assert.match(bar.innerHTML, /报价要求 无需报价/);
  assert.doesNotMatch(bar.innerHTML, /id="quoteRequirement"/);
});

test("项目约定变更显示新旧值，读取有误时必须手填后才能采纳", async () => {
  const root = changeRoot(), host = root.querySelector("#comparison");
  const row = decisionRow("switch", { allow_consortium: "" });
  host.querySelectorAll = () => [row];
  const read = changeApi(() => [], [{ ...pendingChange, diff_items_json: [
    { item_id: "switch", kind: "project_info", field: "tender_switches", source_refs: [],
      old_value: { allow_consortium: "no" }, new_value: { allow_consortium: "yes" } },
  ] }]);
  let sent;
  globalThis.fetch = async (url, opts) => {
    if (url.endsWith("/apply")) { sent = JSON.parse(opts.body); return response({ status: "applied" }); }
    return read(url);
  };
  await renderAddendumPage(root, "a", {}, beginPage());
  assert.match(host.innerHTML, /接受联合体投标：否[\s\S]*接受联合体投标：是/);
  const apply = host.querySelector("#applyChange");
  row.choose("parse_error");
  assert.ok(apply.disabled);
  row.fill("allow_consortium", "unknown");
  assert.equal(apply.disabled, false);
  await apply.events.click();
  assert.deepEqual(sent.decisions, [{ item_id: "switch", decision: "parse_error",
    corrected_tender_switches: { allow_consortium: "unknown" } }]);
});

test("旧建议冲突显示两边内容，保留手填、选择和当前页面", async () => {
  const root = changeRoot(), host = root.querySelector("#comparison");
  const when = decisionRow("d", { deadline: "" });
  host.querySelectorAll = () => [when];
  const read = changeApi(() => [], [{ ...pendingChange, diff_items_json: [
    { item_id: "d", kind: "project_info", field: "bid_deadline", new_value: { raw_text: "待定" } },
  ] }]);
  const submitted = [], hash = location.hash;
  globalThis.fetch = async (url, opts) => {
    if (!url.endsWith("/apply")) return read(url);
    submitted.push(JSON.parse(opts.body));
    return new Response(JSON.stringify({ detail: "基础要点表已被修改，请刷新核对冲突后再采纳", conflicts: [
      { kind: "checkpoint", code: "CP-001", expected: { version: 1, summary: "原文" },
        current: { version: 2, summary: "<新要求>" } },
      { kind: "checkpoint", code: "CP-002", expected: { version: 1, severity: "yellow", category: "技术要求", summary: "要求" },
        current: { version: 2, severity: "red", category: "技术要求", summary: "要求" } },
      { kind: "project_info", field: "bid_deadline", expected: null, current: "2028-02-28T08:00:00+08:00" },
    ] }), { status: 409 });
  };
  await renderAddendumPage(root, "a", {}, beginPage());
  when.choose("parse_error");
  when.fill("deadline", "2028-02-29T09:00");
  const apply = host.querySelector("#applyChange");
  await apply.events.click();
  const box = host.querySelector("#changeConflicts");
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /CP-001[\s\S]*解析时[\s\S]*原文[\s\S]*当前[\s\S]*&lt;新要求&gt;[\s\S]*截标时间[\s\S]*未填写[\s\S]*2028/);
  assert.match(box.innerHTML, /CP-002[\s\S]*扣分提醒[\s\S]*废标红线/);
  assert.equal(location.hash, hash);
  assert.equal(root.inert, false);
  assert.equal(apply.disabled, false);
  await apply.events.click();
  assert.equal(submitted.length, 2);
  assert.deepEqual(submitted[0], submitted[1]);
  assert.equal(submitted[1].decisions[0].corrected_bid_deadline, "2028-02-29T09:00:00+08:00");
});

function groupedResults() {
  const data = resultsData();
  const issue = { finding_type: "compliance_gap", level: "yellow", disposition: "open", version: 3 };
  const page = { bid_doc_id: "e", bid_page: 2 };
  data.findings = [data.findings[1],
    { ...issue, id: "a", code: "Q1", level: "red", checkpoint_snapshot_text: "营业执照扫描件", diff_reason: "缺少附件" },
    { ...issue, id: "b", code: "Q2", checkpoint_snapshot_text: "营业执照", disposition: "human_approved",
      version: 4, disposition_reason: "现场核对过", evidence_refs_json: [page] },
    { ...issue, id: "c", code: "T1", diff_reason: "接口数量", evidence_refs_json: [page] },
    { ...issue, id: "d", code: "T2", diff_reason: "吞吐量", disposition: "fixed" },
  ];
  data.finding_groups = [
    { group_kind: "single", group_id: "sg", member_finding_ids: ["g"] },
    { group_kind: "merged_issue", group_id: "mg", primary_level: "red", title: "缺少营业执照",
      total_count: 2, open_count: 1, combined_disposition: "mixed", summary_reason: "核对<附件>",
      member_finding_ids: ["a", "b"], member_versions: { a: 3, b: 4 }, merged_evidence_refs: [page],
      source_checkpoints: data.findings.slice(1, 3) },
    { group_kind: "rollup_group", group_id: "rg", primary_level: "yellow", title: "技术要求 · 防火墙相关问题",
      total_count: 2, open_count: 1, member_finding_ids: ["c", "d"] },
  ];
  data.grouping_summary = { effective_issue_count: 4, raw_finding_count: 5,
    by_level_effective: { red: 1, yellow: 2, check_failed: 1, need_human: 0 } };
  return data;
}

test("汇总按最高级别和整组待处理筛选，逐条明细按原记录筛选", async () => {
  const { load, root, levels, views, find } = setupResults(groupedResults());
  await load();
  const list = find("#findings"), status = find("#handling");
  assert.match(root.innerHTML, /汇总视图[\s\S]*逐条明细[\s\S]*共 4 个问题 · 对应 5 条检查记录/);
  assert.match(root.innerHTML, /全部 4[\s\S]*扣分提醒 2/);
  assert.match(list.innerHTML, /未能读出总价[\s\S]*缺少营业执照[\s\S]*对应 2 处招标要求[\s\S]*核对&lt;附件&gt;/);
  assert.doesNotMatch(root.innerHTML + list.innerHTML, /补遗|终审|留痕|批次|标尺|继承/);
  levels.yellow.events.click();
  assert.doesNotMatch(list.innerHTML, /营业执照/);
  status.value = "handled";
  status.events.change();
  assert.match(list.innerHTML, /显示 1\/2 项[\s\S]*吞吐量/);
  assert.doesNotMatch(list.innerHTML, /接口数量/);
  levels.red.events.click();
  assert.match(list.innerHTML, /暂无问题记录/);
  status.value = "open";
  status.events.change();
  assert.match(list.innerHTML, /缺少营业执照[\s\S]*Q1[\s\S]*Q2/);
  views.detail.events.click();
  assert.equal(levels.yellow.textContent, "扣分提醒 3");
  assert.equal(levels.all.textContent, "全部 5");
  assert.match(list.innerHTML, /Q1/);
  assert.doesNotMatch(list.innerHTML, /Q2|统一处理|对应 2 处/);
  views.summary.events.click();
  assert.equal(levels.all.textContent, "全部 4");
  assert.match(list.innerHTML, /统一处理 2 条/);
});

test("合并卡可跳页，一次提交全部版本和依据页，刷新后按已处理展示", async () => {
  const data = groupedResults();
  const { load, clickGroup, calls, form, find } = setupResults(data, url => {
    if (url.endsWith("/batch-disposition")) {
      const group = data.finding_groups[1];
      group.open_count = 0;
      group.combined_disposition = "overruled_false_positive";
      for (const f of data.findings.slice(1, 3)) {
        f.disposition = group.combined_disposition;
        group.member_versions[f.id] = ++f.version;
      }
      return response({ updated_count: 2 });
    }
  });
  await load();
  await clickGroup("mg", { ref: "0" });
  assert.equal(calls.at(-1).url, "/api/documents/e/pages/2?run_id=c");
  clickGroup("mg", { groupChoice: "overruled_false_positive" });
  assert.match(ids.layer.innerHTML, /同步更新全部 2 条记录/);
  form.querySelector("#useCurrent").events.click();
  form.querySelector("#reason").value = " 见附件 ";
  await Promise.all([form.events.submit(submitEvent), form.events.submit(submitEvent)]);
  const posts = calls.filter(c => c.method === "POST" || c.method === "PATCH");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, "/api/review-runs/c/findings/batch-disposition");
  assert.equal(posts[0].method, "POST");
  assert.deepEqual(posts[0].body, {
    disposition: "overruled_false_positive", disposition_reason: "见附件",
    override_evidence_refs: [{ bid_doc_id: "e", bid_page: 2 }],
    items: [{ finding_id: "a", expected_version: 3 }, { finding_id: "b", expected_version: 4 }],
  });
  const status = find("#handling");
  status.value = "handled";
  status.events.change();
  assert.match(find("#findings").innerHTML, /已处理 · 系统判错了[\s\S]*data-group-choice="open"/);
});

test("同类问题默认折叠，展开后跳页和处置仅作用于所选记录", async () => {
  const { find, load, click, calls, form } = setupResults(groupedResults(), url =>
    url.endsWith("/disposition") ? response({ version: 4 }) : null);
  await load();
  const list = find("#findings");
  assert.match(list.innerHTML, /<details [^>]*rollup-group[^>]*data-expand="rg"\s*>[\s\S]*共 2 项 · 待处理 1 项[\s\S]*涉及第 2 页/);
  const details = { dataset: { expand: "rg" }, open: true };
  list.contains = el => el === details;
  list.events.toggle({ target: details });
  click("d", { edit: "" });
  assert.match(list.innerHTML, /data-expand="rg" open>[\s\S]*data-finding="d"[\s\S]*取消修改/);
  await click("c", { ref: "0" });
  assert.equal(calls.at(-1).url, "/api/documents/e/pages/2?run_id=c");
  click("c", { choice: "human_approved" });
  form.querySelector("#reason").value = "已确认";
  await form.events.submit(submitEvent);
  assert.deepEqual(calls.filter(c => c.method === "PATCH").map(c => c.url), ["/api/review-findings/c/disposition"]);
  assert.ok(!calls.some(c => c.url.endsWith("/batch-disposition")));
  assert.match(list.innerHTML, /data-expand="rg" open>/);
});

test("清理时汇总和明细均遮蔽标题、出处和理由，异常混组不可统一处理", async () => {
  const data = groupedResults();
  data.project.purged_at = "2026-12-27";
  const { load, find, views, calls } = setupResults(data);
  await load();
  assert.match(find("#findings").innerHTML, /已清理的合并问题[\s\S]*已清理的同类问题/);
  for (const view of Object.values(views)) {
    view.events.click();
    assert.doesNotMatch(find("#findings").innerHTML,
      /营业执照|缺少附件|现场核对过|核对&lt;附件|防火墙|吞吐量|接口数量|Q1|data-group-choice|data-choice|data-ref/);
  }
  assert.ok(!calls.some(c => c.url.includes("/pages/")));
  const mixed = groupedResults();
  mixed.findings[2].level = "need_human";
  const page = setupResults(mixed);
  await page.load();
  assert.doesNotMatch(page.find("#findings").innerHTML, /data-group-choice/);
});
