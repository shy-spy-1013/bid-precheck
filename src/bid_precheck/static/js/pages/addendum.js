import {
  applyAddendumProposal, cancelAddendumJob, createAddendumProposal, createBatch, currentPageSignal,
  getAddendumJob, getAddendumProposal, getProject, listAddendumJobs, listAddendumProposals,
  listBatches, listCheckpointSets, rejectAddendumProposal,
} from "../api.js";
import { esc, formatBeijingTime, mountPdfUploader, toast } from "../ui.js";
import { mountPreview } from "./checkpoints.js";

const switches = {
  allow_import: "允许进口产品", allow_consortium: "接受联合体投标", qualification_docs_via_platform: "通过平台提交资格材料",
  bidder_special_requirements: "投标人特殊要求", product_qualification_requirements: "产品资质要求", credit_check_by: "信用核查方式",
};
const values = { yes: "是", no: "否", unknown: "尚不确定", none: "无", has_requirements: "有",
  purchaser_or_agency: "采购人或代理机构核查", bidder_screenshot: "投标人提供截图", bidder_statement: "投标人提供声明" };
const prices = { budget_amount_yuan: "预算", max_ceiling_price_yuan: "最高限价", min_abnormal_price_yuan: "异常低价线" };
const groups = { project_info: "项目信息变更", modify: "修改要点", add: "新增要点", deprecate: "作废要点" };
const levels = { red: "废标红线", yellow: "扣分提醒", commercial: "商务关注", format: "格式要求" };
const options = { accept: "采纳", reject: "不采纳", parse_error: "读取有误" };
const running = job => ["queued", "running"].includes(job?.status);
const title = row => `第 ${esc(row.addendum_seq)} 号招标变更 · 发文 ${esc(row.official_issued_date)}`;

function realDate(value) {
  if (!/^(?!0000)\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(value + "T00:00:00Z");
  return Number.isFinite(+date) && date.toISOString().startsWith(value);
}

function cents(value) {
  if (!/^\d{1,16}(\.\d{1,2})?$/.test(value)) return null;
  const [whole, part = ""] = value.split(".");
  return BigInt(whole + part.padEnd(2, "0")) || null;
}

function decision(item, choice, fields) {
  if (!choice || (item.field === "bid_deadline" && choice === "accept" && !item.new_value.iso_datetime)) return null;
  const result = { item_id: item.item_id, decision: choice };
  if (choice !== "parse_error" || item.kind !== "project_info") return result;
  if (item.field === "bid_deadline") {
    const local = fields.deadline;
    if (!/^\d{4}-\d\d-\d\dT([01]\d|2[0-3]):[0-5]\d$/.test(local) || !realDate(local.slice(0, 10))) return null;
    result.corrected_bid_deadline = local + ":00+08:00";
  } else if (item.field === "tender_switches") {
    if (!Object.keys(fields).length || Object.values(fields).some(v => !v)) return null;
    result.corrected_tender_switches = fields;
  } else {
    const limit = { lot_code: fields.lot_code.trim() };
    if (!limit.lot_code || (!fields.budget_amount_yuan && !fields.max_ceiling_price_yuan)) return null;
    for (const key of Object.keys(prices)) {
      if (!fields[key]) continue;
      if (!cents(fields[key])) return null;
      limit[key] = fields[key];
    }
    const high = limit.max_ceiling_price_yuan || limit.budget_amount_yuan, low = limit.min_abnormal_price_yuan;
    if (low && high && cents(low) >= cents(high)) return null;
    result.corrected_lot_limit = limit;
  }
  return result;
}

function correction(item) {
  if (item.kind === "checkpoint") {
    return item.action === "add" ? "生成新版要点表草稿后，这条将标红为待确认，需先编辑修正后再确认"
      : "生成新版要点表草稿后，这条将保留原摘要、标红为待确认，需先编辑修正后再确认";
  }
  if (item.field === "bid_deadline") {
    return '<label>截标时间（北京时间，必填）<input type="datetime-local" name="deadline" required></label>';
  }
  if (item.field === "tender_switches") {
    return Object.keys(item.new_value).filter(k => switches[k]).map(key => {
      const choices = key === "credit_check_by" ? ["purchaser_or_agency", "bidder_screenshot", "bidder_statement"]
        : key.endsWith("_requirements") ? ["none", "has_requirements"] : ["yes", "no"];
      return `<label>${switches[key]}<select name="${esc(key)}" required><option value="">请选择</option>
        ${[...choices, "unknown"].map(v => `<option value="${v}">${values[v]}</option>`).join("")}</select></label>`;
    }).join("");
  }
  return `<label>分包编号<input name="lot_code" value="${esc(item.new_value.lot_code)}" required></label>
    ${Object.entries(prices).map(([key, label]) =>
      `<label>${label}（元）<input name="${key}" inputmode="decimal" placeholder="${esc(item.new_value[key])}"></label>`).join("")}
    <span class="hint">请填完整的新限价，留空的金额不保留旧值。预算、最高限价至少填一项。未单填最高限价时默认以预算金额作为最高限价。金额须为正数，最多两位小数，异常低价线须低于最高限价。</span>`;
}

function describe(value, field) {
  if (!value) return "未填写";
  if (field === "bid_deadline") return esc(typeof value === "string" ? formatBeijingTime(value)
    : value.iso_datetime ? formatBeijingTime(value.iso_datetime) : value.raw_text);
  if (field === "tender_switches") return Object.entries(value).filter(([key]) => switches[key])
    .map(([key, v]) => switches[key] + "：" + esc(values[v] || "尚不确定")).join("\n");
  if (field === "lot_limits") {
    return [value.lot_code === "DEFAULT" ? "项目整体" : `分包 ${esc(value.lot_code)}`,
      ...Object.entries(prices).map(([key, label]) => `${label}：${value[key] ? esc(value[key]) + " 元" : "—"}`)].join("\n");
  }
  return `${esc(value.category)} · ${esc(levels[value.severity])}${value.lot_code && value.lot_code !== "DEFAULT"
    ? " · 分包 " + esc(value.lot_code) : ""}\n${esc(value.summary)}`;
}

function conflictCard({ kind, code, field, expected, current }) {
  const labels = { lock_version: "要点表修订号", bid_deadline: "截标时间（北京时间）",
    lot_limits: "分包预算与限价", tender_switches: "项目约定" };
  function show(value) {
    if (kind === "checkpoint_set") return esc(value);
    if (field === "tender_switches" && value?.evidence_summary) {
      return describe(value, field) + "\n依据：" + esc(value.evidence_summary);
    }
    if (kind !== "checkpoint") return describe(value, field);
    if (!value) return "已删除";
    if (value.version == null) return "原版本未记录";
    const text = value.category ? describe(value) : esc(value.summary);
    return `第 ${esc(value.version)} 版 · ${text}`;
  }
  return `<p><b>${esc(code || labels[field] || "要点")}</b></p>
    <div class="diff-compare"><div>解析时<p>${show(expected)}</p></div>
      <div>当前<p>${show(current)}</p></div></div>`;
}

function sources(item) {
  return item.source_refs || [{ doc_id: item.source_doc_id, page: item.source_page, quote: item.quote }];
}

function card(item, detail) {
  const old = detail.base_checkpoints_by_lineage[item.lineage_id];
  const info = item.kind === "project_info";
  const before = item.action === "add" ? "无此要求" : describe(info ? item.old_value : old, item.field);
  const after = item.action === "deprecate" ? "作废此条" : describe(info ? item.new_value : item, item.field);
  const missing = item.field === "bid_deadline" && !item.new_value.iso_datetime;
  return `<article class="checkpoint-card" data-item="${esc(item.item_id)}">
    <b>${info ? (item.field === "bid_deadline" ? "截标时间（北京时间）" : item.field === "tender_switches" ? "项目约定" : "分包预算与限价") : esc(old?.code || "新增要求")}</b>
    <div class="diff-compare"><div><b>原要求</b><p>${before}</p></div><div><b>变更后</b><p>${after}</p></div></div>
    <div class="stage-actions">${sources(item).map((ref, index) => `<button class="link" data-source="${index}">
      查看变更原文 · ${esc(ref.file_name || item.file_name)} 第 ${esc(ref.page)} 页</button>`).join("")}</div>
    ${missing ? '<div class="warn-box">截标时间不明确，请改选「读取有误」手填。</div>' : ""}
    <div class="decision-group">${Object.entries(options).map(([key, label]) =>
      `<button data-choice="${key}" aria-pressed="false" ${missing && key === "accept" ? "disabled" : ""}>${label}</button>`
    ).join("")}</div>
    <div class="diff-fields" hidden>${correction(item)}</div>
    <div class="fix-banner" data-invalid hidden>请核对手填内容</div>
  </article>`;
}

function mountComparison(host, detail, signal, save) {
  const items = detail.diff_items_json;
  const stale = detail.base_status === "superseded";
  const docs = detail.addendum_documents;
  const sections = Object.entries(groups).map(([key, label]) => {
    const rows = items.filter(d => (d.action || d.kind) === key);
    return rows.length ? `<h3>${label} · ${rows.length}</h3>${rows.map(d => card(d, detail)).join("")}` : "";
  });
  host.innerHTML = `<div class="split-layout"><section class="panel diff-list">
    <h2>${title(detail)}</h2><p class="sub">对照第 ${esc(detail.base_version_no)} 版要点表</p>
    <div id="changeConflicts" class="warn-box" role="alert" hidden></div>
    ${stale ? '<div class="warn-box">要点表已更新。请驳回此次建议，再重新解析。</div>' : ""}
    ${items.length ? sections.join("") : "<p>本份招标变更未识别出要点或项目信息变更</p>"}
    <div class="diff-footer stage-actions"><b id="processed" aria-live="polite"></b>
      <button id="applyChange" class="primary" disabled>生成新版要点表${items.length ? "" : "（仅记录变更来源）"}</button>
      <button id="rejectChange" class="danger">${items.length ? "驳回此次变更建议" : "标记无需变更（关闭提案）"}</button>
    </div></section><aside class="panel source-panel"></aside></div>`;
  const find = key => host.querySelector(key);
  const preview = mountPreview(find(".source-panel"), docs, Object.fromEntries(docs.map(d => [d.id, d.file_name])), signal);
  const apply = find("#applyChange"), reject = find("#rejectChange");
  const selected = new Map();
  function update() {
    find("#processed").textContent = `已处理 ${selected.size} / ${items.length} 项`;
    apply.disabled = stale || selected.size !== items.length;
  }
  const byId = new Map(items.map(item => [item.item_id, item]));
  for (const row of host.querySelectorAll("[data-item]")) {
    const item = byId.get(row.dataset.item);
    const panel = row.querySelector(".diff-fields");
    const buttons = row.querySelectorAll("[data-choice]");
    let choice;
    function validate() {
      const fields = Object.fromEntries(Array.from(panel.querySelectorAll(item.field === "tender_switches" ? "select" : "input"), el => [el.name, el.value.trim()]));
      const value = decision(item, choice, fields);
      if (value) selected.set(item.item_id, value);
      else selected.delete(item.item_id);
      row.querySelector("[data-invalid]").hidden = Boolean(value);
      update();
    }
    panel.addEventListener("input", validate);
    for (const button of buttons) button.addEventListener("click", () => {
      choice = button.dataset.choice;
      for (const other of buttons) other.setAttribute("aria-pressed", String(other === button));
      panel.hidden = choice !== "parse_error";
      validate();
    });
    for (const button of row.querySelectorAll("[data-source]")) {
      button.addEventListener("click", () => preview?.(sources(item)[button.dataset.source], button));
    }
  }
  update();
  apply.addEventListener("click", () => {
    if (!apply.disabled) return save(items.map(item => selected.get(item.item_id)));
  });
  reject.addEventListener("click", () => {
    if (window.confirm("确认关闭此次变更建议？现有要点表保持不变，之后可重新解析。")) return save(null);
  });
}

function mountUpload(host, projectId, draft, signal, start) {
  host.innerHTML = `<h2>上传招标变更</h2><p class="sub">请上传招标人正式发布的澄清或修改文件。首次选择文件后，变更号与发文日期将固定。</p>
    <div class="grid2 change-meta">
      <label>第几号招标变更<input type="text" inputmode="numeric" id="changeNumber" value="${esc(draft?.addendum_seq)}" required></label>
      <label>招标人发文日期<input type="date" id="issuedDate" value="${esc(draft?.official_issued_date)}" required></label>
    </div><div role="alert"></div><div id="changeFiles"></div>`;
  const number = host.querySelector("#changeNumber"), date = host.querySelector("#issuedDate");
  const files = host.querySelector("#changeFiles"), message = host.querySelector('[role="alert"]');
  function validate() {
    const valid = /^[1-9]\d*$/.test(number.value) && Number(number.value) <= 2147483647;
    message.textContent = !valid ? "请填写 1 到 2147483647 之间的正整数" :
      !realDate(date.value) ? "请选择有效的发文日期" : "";
    files.inert = Boolean(message.textContent);
    return !files.inert;
  }
  number.disabled = date.disabled = Boolean(draft);
  number.addEventListener("input", validate);
  date.addEventListener("input", validate);
  validate();
  mountPdfUploader(files, {
    batchId: draft?.id, initialDocs: draft?.documents, sealLabel: "确认封存并解析",
    async ensureBatch() {
      signal.throwIfAborted();
      if (!validate()) throw new Error(message.textContent);
      number.disabled = date.disabled = true;
      try {
        const row = await createBatch(projectId, { batch_type: "addendum", addendum_seq: Number(number.value),
          official_issued_date: date.value });
        return { batchId: row.id };
      } catch (err) {
        number.disabled = date.disabled = false;
        throw err;
      }
    },
    onSealed: ({ batchId }) => start(batchId),
  });
}

function progress(job) {
  const meter = (label, done, total) => `<label>${label} · ${Number(done || 0)} / ${Number(total || 0)}
    <progress class="progress-bar" value="${Number(done || 0)}" max="${Number(total || 1)}"></progress></label>`;
  return `<section class="panel"><div class="panel-head"><h2>${job.cancel_requested_at ? "正在取消"
    : job.status === "queued" ? "排队中" : "正在解析招标变更"}</h2>
    <button id="cancelChange" ${job.cancel_requested_at ? "disabled" : ""}>取消解析</button></div>
    <div class="grid2 extraction-progress">${meter("页面读取", job.pages_done, job.pages_total)}
    ${meter("分段解析", job.segments_done, job.segments_total)}</div></section>`;
}

export async function renderAddendumPage(root, projectId, ctx, signal = currentPageSignal()) {
  if (signal.aborted) return;
  const base = `#/projects/${encodeURIComponent(projectId)}`;
  let timer, revision = 0, writing = false;
  const live = ticket => ticket === revision && !signal.aborted;
  signal.addEventListener("abort", () => {
    clearTimeout(timer);
    if (writing) root.inert = false;
  }, { once: true });
  root.innerHTML = '<div class="load-status" role="status">正在加载招标变更…</div>';

  function watch(job) {
    const host = root.querySelector("#changeProgress");
    host.innerHTML = progress(job);
    const cancel = host.querySelector("#cancelChange");
    cancel.addEventListener("click", () => {
      if (cancel.disabled || signal.aborted || !window.confirm("确认取消解析？已上传文件会保留。")) return;
      cancel.disabled = true;
      return request(true);
    });
    timer = setTimeout(() => request(false), 1500);
    async function request(cancelled) {
      if (signal.aborted) return;
      clearTimeout(timer);
      const ticket = ++revision;
      try {
        const next = await (cancelled ? cancelAddendumJob : getAddendumJob)(job.id, signal);
        if (!live(ticket)) return;
        if (running(next)) watch(next);
        else await load();
      } catch (err) {
        if (!live(ticket)) return;
        toast(err.detail || "暂时无法更新解析进度");
        watch(job);
      }
    }
  }

  async function write(action, redirect = false, reloadOnError = false) {
    if (writing || signal.aborted) return;
    writing = root.inert = true;
    const ticket = ++revision;
    try {
      const result = await action();
      if (!live(ticket)) return;
      if (redirect) location.hash = base + "/checkpoints";
      else await load(result?.status === "queued" ? result : null);
    } catch (err) {
      if (!live(ticket)) return;
      if (err.status === 409 && err.conflicts?.length) {
        const box = root.querySelector("#comparison").querySelector("#changeConflicts");
        box.innerHTML = `<b>${esc(err.detail)}</b>${err.conflicts.map(conflictCard).join("")}
          <p>已保留你的选择和手填内容。核对后请驳回旧建议，重新解析。</p>`;
        box.hidden = false;
        box.scrollIntoView?.({ block: "nearest" });
        return;
      }
      toast(err.detail || "操作未完成，请重试");
      if (reloadOnError) await load();
    } finally {
      writing = false;
      if (!signal.aborted) root.inert = false;
    }
  }
  const start = id => write(() => createAddendumProposal(projectId, id, signal), false, true);

  async function load(created = null) {
    const ticket = ++revision;
    clearTimeout(timer);
    try {
      const [project, sets, allFiles, jobs] = await Promise.all([
        getProject(projectId, signal), listCheckpointSets(projectId, signal),
        listBatches(projectId, signal), listAddendumJobs(projectId, signal),
      ]);
      if (!live(ticket)) return;
      const active = jobs.find(running) || (created && !jobs.some(j => j.id === created.id) ? created : null);
      const records = await listAddendumProposals(projectId, signal);
      if (!live(ticket)) return;
      const files = allFiles.filter(f => f.batch_type === "addendum");
      const pending = records.filter(p => p.status === "pending_confirm");
      const history = records.filter(p => ["applied", "rejected"].includes(p.status));
      const writable = !project.purged_at && !project.is_drill && sets.some(s => s.status !== "superseded");
      const ready = files.filter(f => f.status === "sealed" &&
        !records.some(p => p.addendum_batch_id === f.id && p.status !== "rejected"));
      const enabled = writable && !active;
      root.innerHTML = `<div class="crumb"><a href="${base}">返回项目详情</a> / 招标变更</div>
        <div class="page-head"><h1>${esc(project.name)} · 招标变更</h1><a href="${base}/checkpoints">查看要点表 →</a></div>
        <div id="changeProgress"></div>
        ${!writable ? '<div class="panel">只有已生成要点表且未清理的正式项目可处理招标变更。</div>' : ""}
        ${enabled ? ready.map(f => {
          const last = jobs.find(j => j.batch_id === f.id);
          const failed = last?.status === "failed";
          return `<section class="panel"><h3>${title(f)}</h3>
            ${failed ? `<p class="warn-box">${esc(last.error_message || "解析未完成")}</p>` : last?.status === "cancelled" ? "已取消解析 " : ""}
            <button data-start="${esc(f.id)}">${failed ? "重新解析" : "开始解析这份招标变更"}</button></section>`;
        }).join("") : ""}
        ${enabled && pending.length > 1 ? `<div class="panel stage-actions">待处理
          ${pending.map(p => `<button data-open="${esc(p.id)}">${title(p)}</button>`).join("")}</div>` : ""}
        <div id="comparison"></div>
        ${enabled ? '<section id="changeUpload" class="panel"></section>' : ""}
        <section class="panel"><h2>历次招标变更记录</h2>
        ${history.length ? history.map(p => `<p>${title(p)} · <span class="pill ${p.status === "applied" ? "green" : "gray"}">
          ${p.status === "applied" ? "已生效" : "已驳回"}</span> · 确认时间 ${esc(formatBeijingTime(p.confirmed_at))}</p>`).join("")
          : '<p class="sub">暂无已处理记录</p>'}</section>`;
      if (active) return watch(active);
      if (!enabled) return;
      mountUpload(root.querySelector("#changeUpload"), projectId, files.find(f => f.status === "uploading"), signal, start);
      for (const button of root.querySelectorAll("[data-start]")) {
        button.addEventListener("click", () => start(button.dataset.start));
      }
      async function open(id) {
        const current = ++revision;
        const host = root.querySelector("#comparison");
        host.textContent = "正在加载变更内容…";
        try {
          const detail = await getAddendumProposal(id, signal);
          if (!live(current)) return;
          if (detail.project_id !== projectId || detail.status !== "pending_confirm") {
            host.textContent = "变更状态已更新，请刷新页面。";
            return;
          }
          mountComparison(host, detail, signal, choices => choices
            ? write(() => applyAddendumProposal(id, choices, signal), true)
            : write(() => rejectAddendumProposal(id, signal)));
        } catch (err) {
          if (live(current)) host.textContent = err.detail || "无法读取建议，请刷新页面。";
        }
      }
      for (const button of root.querySelectorAll("[data-open]")) {
        button.addEventListener("click", () => open(button.dataset.open));
      }
      if (pending.length) await open(pending[0].id);
    } catch (err) {
      if (live(ticket)) root.textContent = err.detail || "无法加载招标变更，请刷新页面。";
    }
  }
  await load();
}
