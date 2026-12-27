import {
  applyInherit, currentPageSignal, getDocumentPage, getDocumentUrl, getInheritPreview,
  batchUpdateFindingDisposition, getReviewRunResults, updateFindingDisposition,
} from "../api.js";
import {
  closeDialog, DRILL_NOTICE, esc, findingLevels, formatBeijingTime, openDialog,
  PREVIEW_NOTICE, runStatusBadge, purgeReceipt, executionReceipt, scrollToSection, toast, visitSource,
} from "../ui.js";

const actions = {
  human_approved: "人工确认无问题", overruled_false_positive: "系统判错了",
  need_human_resolved: "看过了，没问题", fixed: "需要改稿", open: "撤回处理结果",
};
const levelOf = f => f.finding_type === "check_failed" ? "check_failed" : f.level;
const money = value => value == null ? "—" : `${esc(value)} 元`;
const sourceName = row => row.source_table_type === "bid_summary" ? "开标一览表" : "分项报价表";
const docOptions = docs => docs.map(d => `<option value="${esc(d.id)}">${esc(d.file_name)}</option>`).join("");
const validPage = (doc, n) => doc && Number.isInteger(n) && n >= 1 && n <= doc.page_count;

// 按金额、单价和数量各自的小数位数转为整数，避免浮点尾差。仅展示，不作超限判断。
function scaled(value, places) {
  const match = /^(-?)(\d+)(?:\.(\d+))?$/.exec(value);
  if (!match || match[3]?.length > places) return null;
  return BigInt(match[1] + match[2] + (match[3] || "").padEnd(places, "0"));
}

function totals(rows) {
  const sums = new Map();
  function add(label, value) {
    if (value != null) sums.set(label, (sums.get(label) || 0n) + value);
  }
  for (const row of rows) {
    if (row.extract_status !== "ok" || !["detail", "subtotal"].includes(row.row_type)) continue;
    const amount = scaled(row.line_total, 2);
    const name = sourceName(row);
    add(name + (row.row_type === "detail" ? " · 分项合价汇总" : " · 分项小计汇总"),
      amount == null ? null : amount * 1000000n);
    if (row.row_type === "detail") {
      const unit = scaled(row.unit_price, 4), count = scaled(row.quantity, 4);
      if (unit != null && count != null) add(name + " · 按单价和数量汇总", unit * count);
    }
  }
  return [...sums].map(([label, sum]) => {
    const digits = (sum < 0n ? -sum : sum).toString().padStart(9, "0");
    const fraction = digits.slice(-8).replace(/0+$/, "").padEnd(2, "0");
    return `<p>${label}（仅计成功读取且有数值的行） <b>${sum < 0n ? "-" : ""}${digits.slice(0, -8)}.${fraction} 元</b></p>`;
  }).join("");
}

function quoteRow(row) {
  const kind = { grand_total: "小写总价", lot_total: "分包小写总价", detail: "分项合价", subtotal: "分项小计" };
  return `<tr><td data-label="出处">${sourceName(row)} · 第 ${esc(row.page_no)} 页
      ${row.row_no ? `第 ${esc(row.row_no)} 行` : ""}<br>${esc(row.item_name)}</td>
    <td data-label="报价金额">${kind[row.row_type]} <b>${money(row.line_total)}</b>
      ${row.unit_price != null || row.quantity != null ? `<br>单价 ${money(row.unit_price)} × 数量 ${esc(row.quantity ?? "—")}` : ""}
      ${row.amount_in_words ? `<br>大写金额原文 ${esc(row.amount_in_words)}` : ""}</td>
    <td data-label="读取情况">${row.extract_status === "ok" ? "已读取" : `<span class="pill failed">${row.extract_status === "low_confidence" ? "读取存疑" : "读取失败"}</span>`}</td></tr>`;
}

function quoteCard({ lot_limits = [], quote_items = [], findings, checkpoint_set, project, run }) {
  if (project.purged_at) return '<div class="banner subdued">报价明细已随结标清理隐藏</div>';
  if (run.execution_receipt?.quotes_status === "not_applicable") {
    return '<div class="banner subdued">本版要点表已确认无需报价。</div>';
  }
  const lots = new Map();
  for (const item of [...lot_limits, ...quote_items]) {
    if (!lots.has(item.lot_code)) lots.set(item.lot_code, { rows: [] });
    const lot = lots.get(item.lot_code);
    if (item.row_type) lot.rows.push(item);
    else lot.limit = item;
  }
  const warnings = {
    ceiling_exceed: "存在超过最高限价的报价，请核对", quote_math: "报价计算或金额需核对",
    check_failed: "报价部分系统未完成检查，请人工核对",
  };
  const rules = checkpoint_set?.quote_correction_rules_json;
  return `<section class="panel quote-card"><h2>报价核对</h2>
    ${Object.entries(warnings).map(([type, text]) => findings.some(f =>
      f.finding_type === type && (type !== "check_failed" || !f.checkpoint_id))
      ? `<div class="err-box">${text}</div>` : "").join("")}
    ${[...lots].map(([code, { rows, limit }]) => `<section class="quote-lot">
      <h3>${code === "DEFAULT" ? "项目整体" : `分包 ${esc(code)}`}</h3>
      <div class="stage-actions"><b>本轮最高限价 ${money(limit?.max_ceiling_price)}</b>
        <span>预算 ${money(limit?.budget_amount)}</span><span>异常低价线 ${money(limit?.min_abnormal_price)}</span></div>
      ${totals(rows)}
      ${rows.length ? `<div class="table-wrap"><table><thead><tr><th>出处</th><th>报价金额</th><th>读取情况</th></tr></thead>
        <tbody>${rows.map(quoteRow).join("")}</tbody></table></div>` : "<p>本轮未读到该分包报价，请人工核对。</p>"}
    </section>`).join("") || '<p class="sub">本轮暂无分包限价或报价明细，请人工核对。</p>'}
    <div class="quote-rules banner info"><b>评标参考说明（仅供评标时参考，不参与超限判定）</b>
      <div>${esc(rules?.source || "请核对招标文件的报价修正规定")}</div>
      <ol>${(rules?.rules || []).map(rule => `<li>${esc(rule.text ?? rule)}</li>`).join("")}</ol>
      ${esc([rules?.multi_conflict, rules?.confirmation].filter(Boolean).join("。"))}
    </div></section>`;
}

function highlightedText(result, boxes) {
  const text = result.extracted_text;
  if (result.parse_route !== "native" || !boxes?.length) return esc(text);
  const targets = Array.isArray(boxes[0]) ? boxes : [boxes];
  const ranges = (result.bbox_index_json || []).filter(({ bbox, start, end }) =>
    bbox && Number.isInteger(start) && Number.isInteger(end) && start >= 0 && end > start &&
    targets.some(b => b && Math.max(b[0], bbox[0]) < Math.min(b[2], bbox[2]) &&
      Math.max(b[1], bbox[1]) < Math.min(b[3], bbox[3]))).sort((a, b) => a.start - b.start);
  if (!ranges.length) return esc(text);
  // 后端按 Unicode 码点计数，扩展汉字在 JS 中可能占两个码元。
  const chars = Array.from(text);
  let cursor = 0, html = "";
  for (const { start, end } of ranges) {
    if (end <= cursor || end > chars.length) continue;
    html += esc(chars.slice(cursor, start).join("")) +
      `<mark class="quote-hit">${esc(chars.slice(Math.max(cursor, start), end).join(""))}</mark>`;
    cursor = end;
  }
  return html + esc(chars.slice(cursor).join(""));
}

function mountViewer(host, data, signal, state) {
  const docs = data.bid_documents;
  if (data.project.purged_at || !docs.length) {
    host.innerHTML = `<h2>投标文件原文</h2>${data.project.purged_at ? "原文件已隐藏" : "本轮暂无文件"}
      <button disabled>打开原始 PDF</button>`;
    return {};
  }
  host.innerHTML = `<h2>投标文件原文<button type="button" class="source-back link" hidden>↑ 返回问题</button></h2>
    <select aria-label="选择投标文件" id="sourceDoc">${docOptions(docs)}</select>
    <div class="stage-actions"><button id="prevPage">上一页</button>
      <label>第 <input id="sourcePage" type="number" min="1"> 页</label><span id="pageCount"></span>
      <button id="nextPage">下一页</button><button class="link" id="openPdf">打开原始 PDF</button></div>
    <div id="scanNotice" class="warn-box" hidden>此页为扫描图片页，仅定位到页码</div>
    <div class="source-text" tabindex="0" role="region" aria-label="投标文件内容" aria-live="polite"></div>`;
  const find = key => host.querySelector(key);
  const file = find("#sourceDoc"), page = find("#sourcePage"), body = find(".source-text");
  let ticket = 0, viewing = false;
  async function show(id, n, boxes) {
    const doc = docs.find(d => d.id === id);
    if (signal.aborted) return;
    if (!validPage(doc, n)) {
      page.value = state.currentViewerPage;
      toast("请选择本轮投标文件和有效页码");
      return;
    }
    const request = ++ticket;
    viewing = false;
    state.currentViewerDocId = file.value = id;
    state.currentViewerPage = page.value = n;
    page.max = doc.page_count;
    find("#pageCount").textContent = `共 ${doc.page_count} 页`;
    find("#prevPage").disabled = n === 1;
    find("#nextPage").disabled = n === doc.page_count;
    find("#scanNotice").hidden = true;
    body.scrollTop = 0;
    if (data.page_history_unavailable) {
      body.textContent = "无法还原当时的逐页原文，请打开原始 PDF 核对。";
      return;
    }
    body.textContent = "正在读取原文…";
    try {
      const result = await getDocumentPage(id, n, data.run.id, signal);
      if (signal.aborted || request !== ticket) return;
      find("#scanNotice").hidden = result.parse_route !== "vlm";
      if (result.parse_status !== "ok" || !result.extracted_text?.trim()) {
        body.textContent = "这一页没有读到可用文字，请点『打开原始 PDF』核对";
        return;
      }
      body.innerHTML = highlightedText(result, boxes);
      viewing = true;
      const mark = body.querySelector("mark");
      if (mark) body.scrollTop = Math.max(0, mark.offsetTop - body.clientHeight / 3);
    } catch (err) {
      if (!signal.aborted && request === ticket) body.textContent = err.detail || "页面读取失败，请打开原始 PDF 核对。";
    }
  }
  file.addEventListener("change", () => show(file.value, 1));
  page.addEventListener("change", () => show(file.value, Number(page.value)));
  page.addEventListener("keydown", ev => { if (ev.key === "Enter") page.blur(); });
  find("#prevPage").addEventListener("click", () => show(file.value, state.currentViewerPage - 1));
  find("#nextPage").addEventListener("click", () => show(file.value, state.currentViewerPage + 1));
  find("#openPdf").addEventListener("click", async () => {
    const request = ticket;
    try {
      const { url } = await getDocumentUrl(state.currentViewerDocId, signal);
      if (!signal.aborted && request === ticket) window.open(`${url}#page=${state.currentViewerPage}`, "_blank", "noopener");
    } catch (err) {
      if (!signal.aborted) toast(err.detail || "暂时无法打开原始 PDF");
    }
  });
  const saved = docs.find(d => d.id === state.currentViewerDocId);
  if (validPage(saved, state.currentViewerPage)) show(saved.id, state.currentViewerPage);
  else show(docs[0].id, 1);
  return {
    jump(ref, origin) {
      if (window.matchMedia?.("(max-width: 840px)")?.matches) visitSource(host, origin);
      else host.scrollIntoView?.({ block: "nearest" });
      return show(ref.bid_doc_id, ref.bid_page, ref.bbox_json);
    },
    current: () => viewing ? { bid_doc_id: state.currentViewerDocId, bid_page: state.currentViewerPage } : null,
  };
}

function findingTitle(f) {
  if (f.code) return f.code;
  if (f.checkpoint_id) return "关联要点";
  if (f.finding_type === "compliance_gap") {
    const snap = f.checkpoint_snapshot_text || "";
    const reason = f.diff_reason || "";
    if (snap.includes("签字盖章")) return "签字盖章自检清单";
    if (snap.includes("平台另交")) return "平台另交自检清单";
    if (snap.includes("自检清单")) return "人工自检清单";
    if (reason.includes("有效期至")) return "证照有效期护栏";
    return "全书合规提醒";
  }
  return "报价整体核对";
}

function evidenceButtons(refs, docs, purged) {
  if (purged) return "";
  return (refs || []).map((ref, i) => {
    const doc = docs.find(d => d.id === ref.bid_doc_id);
    if (!validPage(doc, ref.bid_page)) return "";
    return `<button class="link" data-ref="${i}">查看投标文件第 ${ref.bid_page} 页 · ${esc(doc.file_name)}</button>`;
  }).join("");
}

function findingCard(f, docs, writable, purged, editing) {
  const level = levelOf(f);
  const [label, color] = findingLevels[level];
  const handled = f.disposition !== "open";
  const choices = ["need_human", "check_failed"].includes(level)
    ? ["need_human_resolved", "fixed"] : ["human_approved", "overruled_false_positive"];
  if (handled) choices.push("open");
  return `<article class="checkpoint-card finding" data-finding="${esc(f.id)}">
    <div class="stage-actions"><b>${purged ? "已清理的问题" : esc(findingTitle(f))}</b>
      <span class="pill ${color}">${label}${level === "check_failed" ? "，请人工核对" : ""}</span>
      ${handled ? `<span class="pill ${f.disposition === "fixed" ? "amber" : "green"}">已处理 · ${actions[f.disposition]}</span>`
        : '<span class="pill gray">待处理</span>'}</div>
    ${!purged && f.checkpoint_snapshot_text ? `<p class="sub">${esc(f.checkpoint_snapshot_text)}</p>` : ""}
    <p>${purged ? "已随结标清理隐藏" : esc(f.diff_reason || "请对照投标文件人工核对")}</p>
    <div class="stage-actions">${evidenceButtons(f.evidence_refs_json, docs, purged)}</div>
    ${!purged && handled && f.disposition_reason ? `<p class="handled-reason">处理理由 · ${esc(f.disposition_reason)}</p>` : ""}
    ${writable ? `<div class="stage-actions card-actions">
      ${handled && !editing ? '<button data-edit>修改处理结果</button>' :
        choices.map(key => `<button data-choice="${key}">${actions[key]}</button>`).join("")}
      ${editing ? '<button class="link" data-edit>取消修改</button>' : ""}
    </div>` : ""}
  </article>`;
}

function groupChoices(group, members) {
  if (group.group_kind !== "merged_issue" || members.length > 100 || members.length !== group.total_count ||
      !members.every(f => ["red", "yellow"].includes(levelOf(f)) && group.member_versions[f.id] === f.version)) return [];
  const choices = ["human_approved", "overruled_false_positive"];
  if (group.open_count < group.total_count) choices.push("open");
  return choices;
}

function mergedCard(group, members, docs, writable, purged, expanded, cards) {
  const [label, color] = findingLevels[group.primary_level];
  const total = group.total_count;
  const status = group.open_count ? (group.open_count === total ? "待处理" : `待处理 ${group.open_count} 条`)
    : `已处理 · ${actions[group.combined_disposition] || "各条处理结果不同"}`;
  const choices = writable ? groupChoices(group, members) : [];
  return `<article class="checkpoint-card issue-group merged-issue ${color}" data-group="${esc(group.group_id)}">
    <div class="stage-actions"><span class="pill ${color}">${label}</span>
      <b>${purged ? "已清理的合并问题" : esc(group.title)}</b>
      <span class="pill gray">对应 ${total} 处招标要求</span><span class="sub">${status}</span></div>
    ${purged ? "<p>已随结标清理隐藏</p>" : `<p>${esc(group.summary_reason)}</p>
      <ul class="issue-sources">${group.source_checkpoints.map(s =>
        `<li><b>${esc(s.code || s.category)}</b> ${esc(s.checkpoint_snapshot_text)}</li>`).join("")}</ul>
      <div class="stage-actions">${evidenceButtons(group.merged_evidence_refs, docs, false)}</div>`}
    ${writable ? `<div class="stage-actions card-actions">${choices.length ? `<b>统一处理 ${total} 条</b>` +
      choices.map(key => `<button data-group-choice="${key}">${actions[key]}</button>`).join("")
      : "请展开下方记录逐条处理"}</div>` : ""}
    <details data-expand="${esc(group.group_id)}" ${expanded ? "open" : ""}>
      <summary>查看关联的 ${total} 条检查记录</summary>${cards}</details>
  </article>`;
}

function rollupCard(group, visible, purged, expanded, cards) {
  const [label, color] = findingLevels[group.primary_level];
  const pages = [...new Set(visible.flatMap(f => (f.evidence_refs_json || []).map(ref => ref.bid_page))
    .filter(Number.isInteger))].sort((a, b) => a - b);
  return `<details class="checkpoint-card issue-group rollup-group ${color}" data-expand="${esc(group.group_id)}" ${expanded ? "open" : ""}>
    <summary><span class="pill ${color}">${label}</span> <b>${purged ? "已清理的同类问题" : esc(group.title)}</b>
      <span class="sub">共 ${group.total_count} 项 · 待处理 ${group.open_count} 项 · 显示 ${visible.length}/${group.total_count} 项</span>
      ${!purged && pages.length ? `<span class="sub">涉及第 ${pages.slice(0, 6).join("、")} 页${pages.length > 6 ? "等" : ""}</span>` : ""}
    </summary>${cards}</details>`;
}

function dispositionDialog(f, choice, docs, current, save, reload) {
  const override = choice === "overruled_false_positive";
  const required = !["fixed", "open"].includes(choice);
  const batch = f.group_kind === "merged_issue";
  openDialog(`<h2>${actions[choice]} · ${esc(batch ? f.title : findingTitle(f))}</h2>
    ${batch ? `<p>本次将同步更新全部 ${f.total_count} 条记录，包括其中已处理的记录。</p>` : ""}
    <form id="dispositionForm" class="checkpoint-editor">
      <label>处理理由（${required ? "必填" : "选填"}）<textarea id="reason" rows="3" ${required ? "required" : ""}>${choice === f.disposition ? esc(f.disposition_reason) : ""}</textarea></label>
      ${override ? `<label>本轮投标文件<select id="evidenceDoc" required><option value="">请选择文件</option>${docOptions(docs)}</select></label>
        <label>页码<input id="evidencePage" type="number" min="1" required></label>
        ${current ? '<button type="button" id="useCurrent">用右侧正在看的这一页</button>' : ""}` : ""}
      <div id="saveError" role="alert"></div>
      <div class="stage-actions"><button type="submit" id="saveDisposition" class="primary">确认保存</button>
        <button type="button" id="cancelDisposition">取消</button></div>
    </form>`);
  const form = document.getElementById("dispositionForm");
  const find = key => form.querySelector(key);
  const file = find("#evidenceDoc"), page = find("#evidencePage");
  const doc = () => docs.find(d => d.id === file.value);
  file?.addEventListener("change", () => { page.max = doc()?.page_count || ""; });
  find("#useCurrent")?.addEventListener("click", () => {
    file.value = current.bid_doc_id;
    page.max = doc().page_count;
    page.value = current.bid_page;
  });
  find("#cancelDisposition").addEventListener("click", closeDialog);
  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    const submit = find("#saveDisposition"), error = find("#saveError");
    if (submit.disabled) return;
    const reason = find("#reason").value.trim();
    if (required && !reason) {
      error.textContent = "请填写处理理由";
      return;
    }
    const body = { disposition: choice, disposition_reason: reason || null };
    if (batch) body.items = f.member_finding_ids.map(id => ({ finding_id: id, expected_version: f.member_versions[id] }));
    else body.expected_version = f.version;
    if (override) {
      if (!validPage(doc(), Number(page.value))) {
        error.textContent = "请选择本轮投标文件并填写有效页码";
        return;
      }
      body.override_evidence_refs = [{ bid_doc_id: file.value, bid_page: Number(page.value) }];
    }
    submit.disabled = true;
    try {
      await save(body);
    } catch (err) {
      if (err.status === 409) {
        error.innerHTML = `<div class="warn-box">${esc(err.detail || "他人已处理此条，请刷新后再试")}
          <button type="button" id="reloadResults">刷新检查结果</button></div>`;
        find("#reloadResults").addEventListener("click", reload);
      } else {
        error.textContent = err.detail || "保存失败，请重试";
        submit.disabled = false;
      }
    }
  });
}

function previewDialog(eligible, ineligible) {
  const list = (items, describe) => items.length ? `<ul>${items.map(item =>
    `<li><b>${esc(item.checkpoint_code)}</b> ${esc(item.checkpoint_snapshot_text)}
      <div class="sub">${esc(describe(item))}</div></li>`).join("")}</ul>` : "<p>无</p>";
  openDialog(`<h2>上一轮处理明细</h2>
    <h3>可沿用（${eligible.length}）</h3>
    ${list(eligible, item => [actions[item.disposition], item.disposition_reason].filter(Boolean).join(" · "))}
    <h3>不可沿用（${ineligible.length}）</h3>${list(ineligible, item => item.reason)}
    <div class="foot"><button id="closePreview">关闭</button></div>`);
  document.getElementById("closePreview").addEventListener("click", closeDialog);
}

async function mountInheritance(host, runId, signal, apply, dismiss) {
  try {
    const { has_previous_run, eligible, ineligible } = await getInheritPreview(runId, signal);
    if (signal.aborted || !has_previous_run || !(eligible.length || ineligible.length)) return;
    const canApply = eligible.length > 0;
    host.innerHTML = `<div class="banner inherit-bar stage-actions ${canApply ? "info" : "subdued"}">
      <b>${canApply ? `上一轮已确认的 ${eligible.length} 条可沿用` : "与上一轮相比，本轮没有可沿用的处理结果"}</b>
      <button id="previewDetails">${canApply ? "查看明细" : "查看原因"}</button>
      ${canApply ? '<button class="primary" id="applyPrevious">一键沿用</button>' : ""}
      <button class="link" id="dismissPreview">${canApply ? "暂不沿用" : "知道了"}</button>
      <span role="alert"></span></div>`;
    host.querySelector("#previewDetails").addEventListener("click", () => previewDialog(eligible, ineligible));
    const hide = host.querySelector("#dismissPreview"), details = host.querySelector("#previewDetails");
    hide.addEventListener("click", () => {
      dismiss();
      host.innerHTML = "";
    });
    const button = host.querySelector("#applyPrevious");
    button?.addEventListener("click", async () => {
      if (button.disabled || !window.confirm("确认沿用上一轮仍符合条件的处理结果与理由？")) return;
      button.disabled = hide.disabled = details.disabled = true;
      try {
        await apply();
      } catch (err) {
        host.querySelector('[role="alert"]').textContent = err.detail || "沿用失败，请重试";
        button.disabled = hide.disabled = details.disabled = false;
      }
    });
  } catch {
    if (!signal.aborted) host.innerHTML = '<p class="warn-box">暂时无法查看上一轮处理结果，请刷新重试。</p>';
  }
}

export async function renderRunResultsPage(root, projectId, runId, signal = currentPageSignal()) {
  const state = { level: "all", status: "all", view: "summary", expanded: new Set() };
  let busy = false;
  async function load() {
    if (signal.aborted) return;
    closeDialog();
    root.innerHTML = '<p class="load-status" role="status">正在加载检查结果…</p>';
    try {
      const data = await getReviewRunResults(runId, signal);
      if (signal.aborted) return;
      const { run, project } = data;
      if (run.project_id !== projectId || run.id !== runId || project.id !== projectId) {
        throw new Error("这条检查记录与当前项目不符，请返回项目重新选择");
      }
      draw(data);
    } catch (err) {
      if (signal.aborted) return;
      root.innerHTML = `<div class="err-box">${esc(err.detail || err.message)}
        <button id="retryResults">重新加载</button></div>`;
      root.querySelector("#retryResults")?.addEventListener("click", load);
    }
  }

  async function mutate(request, message) {
    if (signal.aborted || busy) return;
    busy = true;
    try {
      const result = await request();
      if (signal.aborted) return;
      toast(message(result));
      await load();
    } catch (err) {
      if (!signal.aborted) throw err;
    } finally {
      busy = false;
    }
  }

  function draw(data) {
    const { run, project, checkpoint_set, findings, bid_documents: docs } = data;
    run.execution_receipt ??= data.execution_receipt;
    const purged = Boolean(project.purged_at), drill = project.is_drill || run.is_drill;
    const locked = run.checkpoint_set_was_locked_at_submit;
    const writable = !purged && !drill && run.status === "completed";
    const path = `#/projects/${esc(projectId)}/runs/${esc(runId)}`;
    const levels = { all: ["全部", "gray"], ...findingLevels };
    const rawCounts = Object.fromEntries(Object.keys(levels).map(key =>
      [key, key === "all" ? findings.length : findings.filter(f => levelOf(f) === key).length]));
    const byId = new Map(findings.map(f => [f.id, f]));
    const groups = new Map((data.finding_groups || []).map(g => [g.group_id, g]));
    const summary = data.grouping_summary;
    const canGroup = Array.isArray(data.finding_groups) && summary && (groups.size || !findings.length);
    const grouped = () => canGroup && state.view === "summary";
    const countsForView = () => grouped() ? { all: summary.effective_issue_count, ...summary.by_level_effective } : rawCounts;
    const counts = countsForView();
    const views = canGroup ? `<div class="stage-actions finding-views" role="group" aria-label="问题清单视图">
        <button data-view="summary" aria-pressed="${grouped()}">汇总视图</button>
        <button data-view="detail" aria-pressed="${!grouped()}">逐条明细</button>
      </div><p class="sub">按问题汇总共 ${summary.effective_issue_count} 个问题 · 对应 ${findings.length} 条检查记录</p>` : "";
    const find = key => root.querySelector(key);
    root.innerHTML = `<div class="crumb"><a href="#/projects">我的投标项目</a> /
      <a href="#/projects/${esc(projectId)}">${esc(project.name)}</a> / 检查结果</div>
      <div class="page-head"><h1>交标前检查结果</h1><a href="${path}">检查进度与逐页读取明细 →</a></div>
      ${drill ? `<div class="banner drill">${DRILL_NOTICE}</div>` : !locked ?
        '<div class="banner warn-box">要点表未经人工锁定：本轮依据的是提交时自动冻结的草稿版本，结果仅供参考</div>' : ""}
      ${purgeReceipt(project)}
      ${data.page_history_unavailable ? '<div class="banner warn-box">这批投标文件已重新读取，无法还原当时的逐页原文</div>' : ""}
      ${executionReceipt(run.execution_receipt, purged)}
      <section class="panel result-summary">
        <div class="stage-actions">${runStatusBadge(run)}<b>要点表第 ${esc(checkpoint_set.version_no)} 版 · ${locked ? "已锁定" : "未锁定"}</b>
          <span>提交时间 ${esc(formatBeijingTime(run.submitted_at))}</span>
          ${!purged && run.cost_cny != null ? `<span>本轮费用 ${money(run.cost_cny)}</span>` : ""}</div>
        <p class="sub">${PREVIEW_NOTICE}</p>
        <div class="stage-actions">${Object.entries(levels).map(([key, [label, color]]) =>
          `<button class="pill ${counts[key] === 0 ? "gray" : color}" data-level="${key}" aria-pressed="${state.level === key}">${label} ${counts[key]}</button>`).join("")}
          <label>处理状态 <select id="handling"><option value="all">全部</option><option value="open">待处理</option>
            <option value="handled">已处理</option></select></label>
          <button class="link" id="showFindings">跳到问题清单 ↓</button></div>
      </section>
      <div id="inheritance"></div>
      ${quoteCard(data)}
      <div class="split-layout"><section class="panel" id="findingPanel"><h2>问题清单</h2>${views}<div id="findings"></div></section>
        <aside class="panel source-panel" id="bidViewer"></aside></div>`;

    const viewer = mountViewer(find("#bidViewer"), data, signal, state);
    const list = find("#findings"), status = find("#handling");
    find("#showFindings")?.addEventListener("click", () => scrollToSection(find("#findingPanel")));
    let editing = null;
    const matches = (level, open) => (state.level === "all" || level === state.level) &&
      (state.status === "all" || (state.status === "open") === open);
    const matchesItem = f => matches(levelOf(f), f.disposition === "open");
    const cardFor = f => findingCard(f, docs, writable, purged, editing === f.id);
    const membersOf = group => group.member_finding_ids.map(id => byId.get(id)).filter(Boolean);
    function groupCard(group) {
      const members = membersOf(group);
      const expanded = state.expanded.has(group.group_id);
      if (group.group_kind === "merged_issue") {
        if (!matches(group.primary_level, group.open_count > 0)) return "";
        return mergedCard(group, members, docs, writable, purged, expanded, members.map(cardFor).join(""));
      }
      const visible = members.filter(matchesItem);
      if (!visible.length) return "";
      const cards = visible.map(cardFor).join("");
      return group.group_kind === "single" ? cards : rollupCard(group, visible, purged, expanded, cards);
    }
    function filter() {
      const html = grouped() ? [...groups.values()].map(groupCard) : findings.filter(matchesItem).map(cardFor);
      list.innerHTML = html.join("") || '<p class="sub">当前条件下暂无问题记录。</p>';
    }
    list.addEventListener("toggle", ({ target }) => {
      const id = target.dataset.expand;
      if (!id || !list.contains(target)) return;
      if (target.open) state.expanded.add(id);
      else state.expanded.delete(id);
    }, true);
    filter();
    status.value = state.status;
    status.addEventListener("change", () => { state.status = status.value; filter(); });
    const buttons = root.querySelectorAll("[data-level]");
    const viewButtons = root.querySelectorAll("[data-view]");
    viewButtons.forEach(button => button.addEventListener("click", () => {
      state.view = button.dataset.view;
      viewButtons.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
      const next = countsForView();
      buttons.forEach(b => {
        const key = b.dataset.level;
        b.className = `pill ${next[key] ? levels[key][1] : "gray"}`;
        b.textContent = `${levels[key][0]} ${next[key]}`;
      });
      filter();
    }));
    buttons.forEach(button => button.addEventListener("click", () => {
      state.level = button.dataset.level;
      buttons.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
      filter();
    }));
    list.addEventListener("click", ({ target }) => {
      if (signal.aborted || busy) return;
      const card = target.closest("[data-finding]");
      const button = target.closest("button");
      if (!card) {
        const group = groups.get(target.closest("[data-group]")?.dataset.group);
        if (!group || !button || purged) return;
        const { ref, groupChoice } = button.dataset;
        if (ref != null) return viewer.jump?.(group.merged_evidence_refs[Number(ref)], button);
        if (writable && groupChoices(group, membersOf(group)).includes(groupChoice)) {
          dispositionDialog(group, groupChoice, docs, viewer.current(), body => mutate(
            () => batchUpdateFindingDisposition(runId, body, signal),
            result => `已同步处理 ${result.updated_count} 条记录`), load);
        }
        return;
      }
      const f = byId.get(card.dataset.finding);
      if (!f) return;
      if (!button || button.dataset.ref != null) {
        const ref = f.evidence_refs_json?.[Number(button?.dataset.ref || 0)];
        if (ref && !purged) return viewer.jump?.(ref, button || card.querySelector("[data-ref]"));
      } else if (writable && button.dataset.edit != null) {
        editing = editing === f.id ? null : f.id;
        filter();
      } else if (writable && button.dataset.choice) {
        dispositionDialog(f, button.dataset.choice, docs, viewer.current(), body => mutate(
          () => updateFindingDisposition(f.id, body, signal), () => "处理结果已保存"), load);
      }
    });
    if (writable && !state.dismissed) {
      const apply = () => mutate(() => applyInherit(runId, null, signal),
        result => `已沿用 ${result.applied_count} 条，跳过 ${result.skipped_count} 条`);
      mountInheritance(find("#inheritance"), runId, signal, apply, () => { state.dismissed = true; });
    }
  }
  await load();
}
