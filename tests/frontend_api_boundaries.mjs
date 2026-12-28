import assert from "node:assert/strict";
import test from "node:test";
import { getEventListeners } from "node:events";
import { setImmediate as tick } from "node:timers/promises";
import { ApiError, beginPage, createBatch, getMe, uploadDocument } from "../src/bid_precheck/static/js/api.js";
import { mountPdfUploader } from "../src/bid_precheck/static/js/ui.js";
import { renderNewDrillPage, renderNewProjectPage } from "../src/bid_precheck/static/js/pages/new_project.js";
import { renderProjectDetailPage } from "../src/bid_precheck/static/js/pages/project_detail.js";

const file = { name: "example.pdf", size: 512 };

function transport(t) {
  const previous = globalThis.XMLHttpRequest;
  const signal = beginPage();
  const xhr = {
    upload: {}, open() {}, setRequestHeader() {}, send() {},
    getResponseHeader() { return "trace"; },
    abort() { this.onabort(); this.onloadend(); },
    finish(status, body) {
      this.status = status;
      this.responseText = body;
      this.onload();
      this.onloadend();
    },
  };
  globalThis.XMLHttpRequest = class { constructor() { return xhr; } };
  t.after(() => {
    globalThis.XMLHttpRequest = previous;
    beginPage();
  });
  return { xhr, signal };
}

for (const body of ["", "<html>网关提示</html>", "null", "{}", '{"id":"d","page_count":0}']) {
  test("上传成功响应缺少有效文件信息时不得显示已保存 " + body, async t => {
    const { xhr, signal } = transport(t);
    const progress = [];
    const task = uploadDocument("sample", file, pct => progress.push(pct));
    xhr.finish(201, body);
    await assert.rejects(task, err => err instanceof ApiError && err.traceId === "trace" && /刷新/.test(err.detail));
    assert.deepEqual(progress, []);
    assert.equal(getEventListeners(signal, "abort").length, 0);
  });
}

test("上传进度刷新空闲计时，超时后终止请求并提醒先核对结果", async t => {
  const { xhr, signal } = transport(t);
  const timers = new Map();
  t.mock.method(globalThis, "setTimeout", (cb, ms) => {
    assert.equal(ms, 300_000);
    timers.set(cb, ms);
    return cb;
  });
  t.mock.method(globalThis, "clearTimeout", cb => timers.delete(cb));
  const task = uploadDocument("sample", file);
  assert.equal(timers.size, 1);
  const [first] = timers.keys();
  xhr.upload.onprogress({ lengthComputable: false, loaded: 1 });
  assert.equal(timers.size, 1);
  assert.ok(!timers.has(first));
  const [expire] = timers.keys();
  expire();
  await assert.rejects(task, err => err instanceof ApiError && /超时.*刷新/.test(err.detail));
  assert.equal(timers.size, 0);
  assert.equal(getEventListeners(signal, "abort").length, 0);
});

test("上传同步失败时清理监听器，换页不再触发旧请求", async t => {
  const { xhr, signal } = transport(t);
  xhr.send = () => { throw new Error("连接不可用"); };
  await assert.rejects(uploadDocument("sample", file));
  assert.equal(getEventListeners(signal, "abort").length, 0);
});

test("切换页面后不再提交旧上传进度", async t => {
  const { xhr } = transport(t);
  const progress = [];
  const task = uploadDocument("sample", file, pct => progress.push(pct));
  beginPage();
  await assert.rejects(task, { name: "AbortError" });
  xhr.upload.onprogress({ lengthComputable: true, loaded: 5, total: 10 });
  assert.deepEqual(progress, []);
});

test("代理返回的无效 JSON 和异常明细不会当成业务结果", async t => {
  const previous = globalThis.fetch;
  t.after(() => { globalThis.fetch = previous; });
  beginPage();
  for (const response of [new Response("not json"), new Response(""), new Response('{"detail":[null]}', { status: 422 })]) {
    globalThis.fetch = async () => response;
    await assert.rejects(getMe(), ApiError);
  }
});

function uploadHost() {
  const events = {};
  const controls = {
    addEventListener(type, fn) { events[type] = fn; },
    classList: { remove() {} },
  };
  return {
    isConnected: true, events,
    addEventListener() {},
    querySelector(key) { return /data-drop|data-seal/.test(key) ? controls : null; },
    querySelectorAll() { return []; },
    async drop() {
      events.drop({ preventDefault() {}, dataTransfer: { files: [file] } });
      await tick();
    },
  };
}

for (const mode of ["invalid", "network", "upstream", "timeout"]) {
  test("上传结果不明确时避免把未知文件一起封存 " + mode, async t => {
    const { xhr } = transport(t);
    const host = uploadHost();
    const previous = globalThis.fetch;
    t.after(() => { globalThis.fetch = previous; });
    let calls = 0;
    globalThis.fetch = async () => { calls++; return new Response("{}"); };
    const uploader = mountPdfUploader(host, {
      batchId: "open", initialDocs: [{ id: "valid", file_name: "valid.pdf", page_count: 2 }],
    });
    await host.drop();
    if (mode === "network") { xhr.onerror(); xhr.onloadend(); }
    else xhr.finish(mode === "invalid" ? 201 : mode === "timeout" ? 408 : 502, "{}");
    await tick();
    assert.match(host.innerHTML, /待核对/);
    assert.match(host.innerHTML, /data-seal="1" disabled/);
    await host.events.click();
    assert.equal(calls, 0);
    assert.equal(uploader.getUploadedDocs().length, 1);
  });
}

async function newProject(t, respond) {
  const { xhr } = transport(t);
  const host = uploadHost();
  const previous = { fetch: globalThis.fetch, document: globalThis.document };
  t.after(() => Object.assign(globalThis, previous));
  globalThis.document = {
    getElementById() { return { appendChild() {} }; },
    createElement() { return { remove() {} }; },
  };
  const calls = [];
  globalThis.fetch = async (url, options) => {
    calls.push([options.method, url]);
    return respond(url, options.method, calls.length);
  };
  const fields = {
    "#tenderUploader": host, "#npName": { value: "示例" }, "#npDeadline": { value: "" },
    "#npVerify": { hidden: true },
  };
  const sent = [];
  xhr.open = (_method, url) => sent.push(url);
  await renderNewProjectPage({ querySelector: key => fields[key] });
  return { xhr, host, calls, sent, verify: fields["#npVerify"] };
}

for (const mode of ["未创建", "回执中断", "已含文件", "已封存"]) {
  test("重试先核对项目的上传记录 " + mode, async t => {
    const batches = "/api/projects/original/batches";
    const { xhr, host, calls, sent, verify } = await newProject(t, (url, method, index) => {
      if (url === "/api/projects") return Response.json({ id: "original" });
      if (index === 2) return new Response("{}", { status: 503 });
      if (method === "POST") return Response.json({ id: "created" });
      if (mode === "未创建") return Response.json([]);
      return Response.json([{ id: "open", batch_type: "tender_init",
        status: mode === "已封存" ? "sealed" : "uploading", documents: mode === "已含文件" ? [{ id: "doc" }] : [] }]);
    });
    await host.drop();
    await host.drop();
    const expected = [["POST", "/api/projects"], ["POST", batches], ["GET", batches]];
    if (mode === "未创建") expected.push(["POST", batches]);
    assert.deepEqual(calls, expected);
    if (mode === "已含文件" || mode === "已封存") {
      assert.deepEqual(sent, []);
      assert.equal(verify.hidden, false);
      assert.match(verify.innerHTML, /href="#\/projects\/original"/);
      return;
    }
    assert.deepEqual(sent, [mode === "未创建" ? "/api/batches/created/documents" : "/api/batches/open/documents"]);
    xhr.finish(201, "{}");
    await tick();
    assert.match(host.innerHTML, /href="#\/projects\/original"/);
  });
}

const emptyBatch = { batch_type: "tender_init", status: "uploading", id: "open", documents: [] };
for (const [label, response] of [
  ["无清单", {}], ["无记录内容", [null]], ["编号无效", [{ ...emptyBatch, id: " " }]],
  ["文件清单格式异常", [{ ...emptyBatch, documents: "" }]], ["多个未结束记录", [emptyBatch, { ...emptyBatch, id: "other" }]],
]) {
  test("上传记录不明确时不续传 " + label, async t => {
    const { host, calls, sent, verify } = await newProject(t, (_url, _method, index) => {
      if (index === 1) return Response.json({ id: "original" });
      if (index === 2) return new Response("{}", { status: 503 });
      return Response.json(response);
    });
    await host.drop();
    await host.drop();
    assert.equal(calls.length, 3);
    assert.equal(verify.hidden, false);
    assert.deepEqual(sent, []);
  });
}

test("创建回执缺少编号时保留原响应状态和追踪号", async t => {
  const previous = globalThis.fetch;
  t.after(() => { globalThis.fetch = previous; });
  beginPage();
  globalThis.fetch = async () => Response.json({}, { status: 201, headers: { "X-Trace-Id": "example" } });
  await assert.rejects(createBatch("p", {}), { name: "ApiError", status: 201, traceId: "example" });
});

for (const mode of ["断线", "缺编号", "服务器超时", "请求超时"]) {
  test("新建项目结果不明时等待核对，防止再建一个 " + mode, async t => {
    const { host, calls, sent, verify } = await newProject(t, () => {
      if (mode === "断线") throw new Error("network");
      return new Response("{}", { status: mode === "缺编号" ? 201 : mode === "请求超时" ? 408 : 504 });
    });
    await host.drop();
    await host.drop();
    assert.deepEqual(calls, [["POST", "/api/projects"]]);
    assert.deepEqual(sent, []);
    assert.equal(verify.hidden, false);
    assert.match(verify.innerHTML, /href="#\/projects"/);
  });
}

function confirmedBatch(t, respond) {
  transport(t);
  const previous = { fetch: globalThis.fetch, document: globalThis.document };
  t.after(() => Object.assign(globalThis, previous));
  globalThis.document = {
    getElementById() { return { appendChild() {} }; },
    createElement() { return { remove() {} }; },
  };
  const host = uploadHost();
  let remove;
  host.querySelectorAll = () => [{
    addEventListener(_name, fn) { remove = fn; },
    getAttribute() { return "first"; },
  }];
  const calls = [], seals = [];
  globalThis.fetch = async (url, opts) => {
    calls.push([url, opts.body && JSON.parse(opts.body)]);
    return respond();
  };
  const uploader = mountPdfUploader(host, {
    batchId: "open",
    initialDocs: ["first", "second"].map(id => ({ id, file_name: id + ".pdf", page_count: 1 })),
    onSealed({ docs }) { seals.push(docs.map(d => d.id)); },
  });
  return { host, remove, calls, seals, uploader };
}

test("只封存页面确认的清单，剔除已成功删除的文件", async t => {
  const responses = [{ id: "first", deleted: true }, { id: "open", status: "sealed" }];
  const { host, remove, calls, seals } = confirmedBatch(t, () => Response.json(responses.shift()));
  await remove();
  await host.events.click();
  assert.deepEqual(calls, [
    ["/api/documents/first", undefined],
    ["/api/batches/open/seal", { expected_document_ids: ["second"] }],
  ]);
  assert.deepEqual(seals, [["second"]]);
});

for (const action of ["删除", "封存"]) {
  for (const status of [200, 404, 409, 503, 0]) {
    test(action + "回执不明或状态冲突时先重新核对 " + status, async t => {
      const { host, remove, calls, seals } = confirmedBatch(t, () => {
        if (!status) throw new Error("offline");
        return Response.json({ id: "other", status: "sealed", deleted: true }, { status });
      });
      if (action === "删除") await remove();
      else await host.events.click();
      assert.match(host.innerHTML, /data-reload-files/);
      assert.match(host.innerHTML, /data-seal="1" disabled/);
      assert.match(host.innerHTML, /data-pick="1" disabled/);
      assert.doesNotMatch(host.innerHTML, /已保存|已传 2 份/);
      await remove();
      await host.events.click();
      await host.drop();
      assert.equal(calls.length, 1);
      assert.deepEqual(seals, []);
    });
  }
}

test("项目内首次建批回执不明时重新读取清单，防止重复建批", async t => {
  const { host } = confirmedBatch(t, () => Response.json({}));
  let created = 0;
  mountPdfUploader(host, { ensureBatch: async () => {
    created++;
    throw new ApiError(504, "未收到回执");
  } });
  await host.drop();
  await host.drop();
  assert.equal(created, 1);
  assert.match(host.innerHTML, /data-reload-files/);
});

for (const status of [201, 422, 503]) {
  test("演练项目只有明确未创建才允许再次提交 " + status, async t => {
    let sent = 0;
    confirmedBatch(t, () => {
      sent++;
      return Response.json({}, { status });
    });
    const input = { value: "演练", addEventListener(_event, fn) { this.edit = fn; } };
    const button = { addEventListener(_event, fn) { this.click = fn; } };
    const warning = { hidden: true };
    const controls = { "#ndName": input, "#btnCreateDrill": button, "#ndVerify": warning };
    await renderNewDrillPage({ querySelector: key => controls[key] });
    input.edit();
    await Promise.all([button.click(), button.click()]);
    assert.equal(sent, 1);
    if (status === 422) {
      assert.equal(button.disabled, false);
      assert.equal(warning.hidden, true);
    } else {
      assert.equal(input.disabled, true);
      assert.equal(button.disabled, true);
      assert.equal(warning.hidden, false);
    }
  });
}

for (const type of ["bid", "tender_init"]) {
  test("项目内上传或删除后同步更新预览清单 " + type, async t => {
    const { xhr } = transport(t);
    const previous = globalThis.fetch;
    t.after(() => { globalThis.fetch = previous; });
    const batches = type === "bid" ? [{
      id: "earlier", batch_type: type, status: "sealed", batch_no: 1,
      documents: [{ id: "older", file_name: "older.pdf", page_count: 1 }],
    }] : [];
    globalThis.fetch = async (url, options) => {
      if (url.endsWith("/example")) return Response.json({ id: "example", name: "示例", is_drill: false });
      if (url.endsWith("/batches")) return Response.json(options.method === "GET" ? batches :
        { id: "latest", batch_type: type, status: "uploading", batch_no: 2 });
      if (options.method === "DELETE") return Response.json({ id: "new", deleted: true });
      return Response.json([]);
    };
    const host = uploadHost();
    let remove;
    host.querySelectorAll = () => [{
      addEventListener(_name, fn) { remove = fn; },
      getAttribute() { return /data-remove="([^"]+)"/.exec(host.innerHTML)[1]; },
    }];
    const preview = { innerHTML: "", querySelectorAll() { return []; } };
    const fields = type === "bid"
      ? { "#bidUploader": host, "#bidFiles": preview }
      : { "#tenderResumeUploader": host, "#tenderFiles": preview };
    const root = { querySelector: key => fields[key] || null, querySelectorAll: () => [] };
    await renderProjectDetailPage(root, "example", {});
    await host.drop();
    xhr.finish(201, JSON.stringify({ id: "new", file_name: "new.pdf", page_count: 1 }));
    await tick();
    assert.match(preview.innerHTML, /data-preview-doc="new"/);
    assert.doesNotMatch(preview.innerHTML, /还没有上传文件/);
    await remove();
    assert.doesNotMatch(preview.innerHTML, /data-preview-doc="new"/);
    if (type === "bid") assert.match(preview.innerHTML, /data-preview-doc="older"/);
  });
}
