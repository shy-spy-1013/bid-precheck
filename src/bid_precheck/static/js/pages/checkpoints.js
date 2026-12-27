import {
  addCheckpoint, confirmPendingCheckpoints, copyCheckpointSetDraft, currentPageSignal, editCheckpoint, getCheckpointSet,
  getDocumentPage, getDocumentUrl, getProject, listBatches, listCheckpointSets,
  listTenderExtractions, lockCheckpointSet, setQuoteRequirement,
} from "../api.js";
import { bindDeadline, checkpointSetBadge, deadlinePrompt, esc, toast, visitSource } from "../ui.js";

const categories = ["报价与限价", "资格与符合性", "技术要求", "评分标准", "商务与合同", "格式与附件", "其他关键要求"];
const severity = { red: "废标红线", yellow: "扣分提醒", commercial: "商务关注", format: "格式要求" };
const colors = { red: "red", yellow: "amber", commercial: "purple", format: "blue" };
const statuses = { pending: "待确认", locked: "已确认", deprecated: "已作废" };
// 早期开发示例沿用旧分类名称。
const categoryOf = cp => cp?.category === "资格与信用" ? "资格与符合性" : cp?.category;
const categoryLabels = Object.fromEntries(categories.map(name => [name, name]));

function options(labels, selected) {
  return Object.entries(labels).map(([value, label]) =>
    `<option value="${esc(value)}" ${value === selected ? "selected" : ""}>${esc(label)}</option>`).join("");
}

function limitsHtml(set) {
  const lots = set.lot_limits || [];
  const rules = set.quote_correction_rules_json?.rules || [];
  const money = value => value == null ? "—" : `${esc(value)} 元`;
  return `<section class="panel">
    <h3>分包预算与限价</h3>
    ${lots.length ? `<div class="table-wrap"><table>
      <thead><tr><th>分包</th><th>预算金额</th><th>最高限价</th><th>异常低价线</th></tr></thead>
      <tbody>${lots.map(lot => `<tr><td data-label="分包">${lot.lot_code === "DEFAULT" ? "项目整体" : esc(lot.lot_code)}</td>
        <td data-label="预算金额">${money(lot.budget_amount)}</td><td data-label="最高限价">${money(lot.max_ceiling_price)}</td>
        <td data-label="异常低价线">${money(lot.min_abnormal_price)}</td></tr>`).join("")}</tbody></table></div>`
      : '<div class="sub">暂未提取到限价信息</div>'}
    <div class="banner info quote-rules"><b>评标报价修正参考</b> · 仅供评标参考，系统判定超限时所有可能总价均逐一核对
      ${rules.length ? `<ol>${rules.map(rule => `<li>${esc(rule.text || rule)}</li>`).join("")}</ol>` : ""}
    </div></section>`;
}

function pendingCounts(set) {
  const pendingItems = set.checkpoints.filter(cp => cp.status === "pending");
  const pending = pendingItems.length;
  const needsFix = pendingItems.filter(cp => cp.source_refs_json?.[0]?.needs_manual_fix).length;
  return { pending, needsFix, confirmable: pending - needsFix };
}

function versionHtml(set, writable) {
  const active = set.checkpoints.filter(cp => cp.status !== "deprecated");
  const { pending, confirmable } = pendingCounts(set);
  const reason = !active.length ? "至少保留一条有效要点才能锁定"
    : pending && !confirmable ? "剩余待确认要点均需先编辑修改保存后再确认"
    : pending ? "请确认所有待确认要点后再锁定" : "";
  const confirmButton = pending
    ? `<button id="confirmAllPending" ${confirmable ? "" : "disabled"}>批量确认待确认要点（${confirmable} 条）</button>`
    : "";
  const action = set.status === "draft"
    ? `${confirmButton}<button id="lockSet" class="primary" ${reason ? "disabled" : ""}>锁定整表（以这一版为准）</button>
      ${reason ? `<span class="hint">${reason}</span>` : ""}`
    : '<button id="copySet">复制为新版继续修改</button>';
  const labels = { required: "需要报价", unknown: "尚不确定", not_applicable: "无需报价" };
  const value = set.quote_requirement || "required";
  const quote = writable && set.status === "draft"
    ? `<select id="quoteRequirement">${options(labels, value)}</select>` : labels[value];
  return `<div class="stage-actions">${checkpointSetBadge(set)}
      <label>报价要求 ${quote}</label>
      <span class="hint">有预算或限价时仍须核对报价。</span>
      <span>共 ${active.length} 条有效要点 · 已确认 ${active.length - pending} 条 · 待确认 ${pending} 条</span>
      ${writable ? action : "只读"}</div>`;
}

function editor(cp, docs, drill) {
  const ref = cp?.source_refs_json?.[0];
  return `<form class="checkpoint-editor">
    <div class="grid2">
      <label>分类<select name="category">${options(categoryLabels, categoryOf(cp))}</select></label>
      <label>级别<select name="severity">${options(severity, cp?.severity)}</select></label>
    </div>
    <label>摘要<textarea name="summary" rows="3" required>${esc(cp?.summary)}</textarea></label>
    ${drill ? "" : `<div class="grid2"><label>招标文件<select name="doc" required>
      <option value="">请选择文件</option>${options(docs, ref?.doc_id)}</select></label>
      <label>页码<input type="number" name="page" min="1" required value="${esc(ref?.page)}"></label></div>
      <label>原文引文（选填）<textarea name="quote" rows="2">${esc(ref?.quote)}</textarea></label>`}
    <div class="stage-actions"><button class="primary">${cp ? "保存修改" : "保存要点"}</button>
      <button type="button" data-action="close">取消</button></div>
  </form>`;
}

function card(cp, docs, draft, editing, drill) {
  const sources = (cp.source_refs_json || []).map((ref, i) =>
    `<button class="link" data-action="source" data-index="${i}" ${docs[ref.doc_id] ? "" : "disabled"}>
      查看原文 · ${esc(docs[ref.doc_id] || ref.file_name || "招标文件")} 第 ${esc(ref.page)} 页</button>`).join("");
  const fix = cp.status !== "deprecated" && cp.source_refs_json?.[0]?.needs_manual_fix;
  return `<article class="checkpoint-card${fix ? " needs-fix" : ""}" data-id="${esc(cp.id)}">
    <div class="stage-actions"><b>${esc(cp.code)}</b><span>${esc(categoryOf(cp))}</span>
      <span class="pill ${colors[cp.severity]}">${esc(severity[cp.severity])}</span>
      <span class="pill ${cp.status === "locked" ? "green" : "gray"}">${statuses[cp.status]}</span></div>
    ${fix ? `<div class="fix-banner">${esc(cp.source_refs_json[0].fix_reason)}。请先点「编辑」修改保存后再确认。</div>` : ""}
    <p>${esc(cp.summary)}</p><div class="stage-actions">${sources}</div>
    ${editing ? editor(cp, docs, drill) : draft && cp.status !== "deprecated" ? `<div class="stage-actions card-actions">
      <button data-action="confirm" ${fix || cp.status === "locked" ? "disabled" : ""}>确认通过</button>
      <button data-action="edit">编辑</button><button class="danger" data-action="discard">作废</button></div>` : ""}
  </article>`;
}

function highlight(text, quote) {
  if (!quote?.trim()) return esc(text);
  // PDF 断行会打断引文。映射回原文位置，保留排版，分别转义三段。
  const needle = quote.normalize("NFKC").replace(/\s/g, "");
  const positions = [];
  let normalized = "", offset = 0;
  for (const char of text) {
    const piece = char.normalize("NFKC").replace(/\s/g, "");
    for (let i = 0; i < piece.length; i++) positions.push(offset);
    normalized += piece;
    offset += char.length;
  }
  const index = normalized.indexOf(needle);
  if (!needle || index < 0) return `<div class="warn-box">引文与页面文字有出入，请核对原始 PDF。引文：${esc(quote)}</div>${esc(text)}`;
  const start = positions[index];
  const last = positions[index + needle.length - 1];
  const end = last + (text.codePointAt(last) > 0xffff ? 2 : 1);
  return `${esc(text.slice(0, start))}<mark class="quote-hit">${esc(text.slice(start, end))}</mark>${esc(text.slice(end))}`;
}

export function mountPreview(host, documents, docs, signal) {
  if (!documents.length) {
    host.innerHTML = '<div class="sub">暂无可预览的招标文件。</div>';
    return;
  }
  host.innerHTML = `<h2>招标原文<button type="button" class="source-back link" hidden>↑ 返回核对处</button></h2>
    <select aria-label="选择招标文件" id="sourceDoc">${options(docs)}</select>
    <div class="stage-actions"><button id="prevPage">上一页</button>
      <label>第 <input id="sourcePage" type="number" min="1"> 页</label><span id="pageCount"></span>
      <button id="nextPage">下一页</button><button class="link" id="openPdf">打开原始 PDF</button>
    </div><div class="source-text" tabindex="0" role="region" aria-label="招标文件内容" aria-live="polite"></div>`;
  const find = selector => host.querySelector(selector);
  const select = find("#sourceDoc"), input = find("#sourcePage"), body = find(".source-text");
  const prev = find("#prevPage"), next = find("#nextPage");
  let ticket = 0, current = 1;
  async function show(id, page, quote) {
    const doc = documents.find(d => d.id === id);
    if (!doc || signal.aborted) return;
    const request = ++ticket;
    current = Math.min(doc.page_count, Math.max(1, Math.trunc(page) || 1));
    select.value = id;
    input.value = current;
    input.max = doc.page_count;
    find("#pageCount").textContent = `共 ${doc.page_count} 页`;
    prev.disabled = current === 1;
    next.disabled = current === doc.page_count;
    body.textContent = "正在读取原文…";
    body.scrollTop = 0;
    try {
      const result = await getDocumentPage(id, current, null, signal);
      if (signal.aborted || request !== ticket) return;
      if (result.parse_status !== "ok" || !result.extracted_text?.trim()) {
        body.textContent = "这一页没有读到可用文字，请点「打开原始 PDF」核对。";
        return;
      }
      body.innerHTML = highlight(result.extracted_text, quote);
      const hit = body.querySelector("mark");
      if (hit) body.scrollTop = Math.max(0, hit.offsetTop - body.clientHeight / 3);
    } catch (err) {
      if (signal.aborted || request !== ticket) return;
      body.textContent = (err.status === 404 ? "这一页尚未读取" : "页面读取失败") + "，请点「打开原始 PDF」核对。";
    }
  }
  select.addEventListener("change", () => show(select.value, 1));
  input.addEventListener("change", () => show(select.value, Number(input.value)));
  input.addEventListener("keydown", ev => { if (ev.key === "Enter") input.blur(); });
  prev.addEventListener("click", () => show(select.value, current - 1));
  next.addEventListener("click", () => show(select.value, current + 1));
  find("#openPdf").addEventListener("click", async () => {
    const id = select.value;
    try {
      const { url } = await getDocumentUrl(id, signal);
      if (!signal.aborted && id === select.value) window.open(`${url}#page=${current}`, "_blank", "noopener");
    } catch (err) {
      if (!signal.aborted) toast(err.detail || "暂时无法打开原始 PDF");
    }
  });
  show(documents[0].id, 1);
  return (ref, origin) => {
    visitSource(host, origin);
    return show(ref.doc_id, ref.page, ref.quote);
  };
}

export async function renderCheckpointsPage(root, projectId, ctx, signal = currentPageSignal()) {
  if (signal.aborted) return;
  root.innerHTML = '<div class="load-status" role="status">正在加载要点表…</div>';
  const [project, sets, batches, jobs] = await Promise.all([
    getProject(projectId, signal), listCheckpointSets(projectId, signal),
    listBatches(projectId, signal), listTenderExtractions(projectId, signal),
  ]);
  const base = `#/projects/${encodeURIComponent(projectId)}`;
  const heading = `<div class="crumb"><a href="${base}">返回项目详情</a> / 要点表</div>
    <div class="page-head"><h1>${esc(project.name)} · 要点表</h1>
      ${(!project.is_drill && !project.purged_at) || batches.some(b => b.batch_type === "addendum" && b.status === "sealed")
        ? `<a href="${base}/addendum">招标变更 →</a>` : ""}
      <a href="${base}/outline">查看投标文件目录 →</a></div>`;
  if (signal.aborted) return;
  const active = sets.find(s => s.status !== "superseded");
  if (!active) {
    root.innerHTML = heading + `<div class="panel">尚无要点表，请先在<a href="${base}">项目详情</a>完成招标文件拆解。</div>`;
    return;
  }
  let set = await getCheckpointSet(active.id, signal);
  if (signal.aborted) return;
  const documents = batches.filter(b => b.status === "sealed" && ["tender_init", "addendum"].includes(b.batch_type))
    .flatMap(b => b.documents || []);
  const docs = Object.fromEntries(documents.map(d => [d.id, d.file_name]));
  root.innerHTML = heading + `
    <div class="panel" id="versionBar"></div>
    ${deadlinePrompt(project, jobs[0])}
    ${limitsHtml(set)}
    <div class="split-layout">
      <section class="panel">
        <div class="panel-head"><h2>要点清单</h2><div id="addAction"></div></div>
        <div id="filters" class="filter-bar">
          <select aria-label="分类"><option value="">全部分类</option>${options(categoryLabels)}</select>
          <select aria-label="级别"><option value="">全部级别</option>${options(severity)}</select>
          <select aria-label="核对状态"><option value="">全部状态</option>${options(statuses)}</select>
        </div>
        <div id="checkpointList"></div>
      </section>
      <aside class="panel source-panel"></aside>
    </div>
    <div id="checkpointMessage" role="alert"></div>`;
  bindDeadline(root, project, signal);
  const find = selector => root.querySelector(selector);
  const preview = mountPreview(find(".source-panel"), documents, docs, signal);
  const message = find("#checkpointMessage"), list = find("#checkpointList");
  const filters = find("#filters");
  let editing = null, busy = false;

  function draw() {
    const writable = !project.purged_at && set.status !== "superseded";
    const draft = writable && set.status === "draft";
    find("#versionBar").innerHTML = versionHtml(set, writable);
    find("#addAction").innerHTML = draft ? '<button id="addCheckpoint">＋ 新增要点</button>' : "";
    const [category, level, status] = Array.from(filters.querySelectorAll("select"), el => el.value);
    const visible = set.checkpoints.filter(cp => (!category || categoryOf(cp) === category)
      && (!level || cp.severity === level) && (!status || cp.status === status));
    list.innerHTML = (editing === "new" ? editor(null, docs, project.is_drill) : "") +
      (visible.map(cp => card(cp, docs, draft, cp.id === editing, project.is_drill)).join("") ||
       '<p class="sub">暂无符合条件的要点。</p>');
    filters.querySelectorAll("select").forEach(el => { el.disabled = Boolean(editing); });
    if (editing) {
      root.querySelectorAll('#quoteRequirement, #lockSet, #confirmAllPending, #addCheckpoint, .card-actions button')
        .forEach(button => { button.disabled = true; });
    }
    find("#addCheckpoint")?.addEventListener("click", () => {
      if (!busy && !editing) { editing = "new"; draw(); }
    });
    find("#confirmAllPending")?.addEventListener("click", () => {
      if (busy || editing || signal.aborted) return;
      const { confirmable, needsFix } = pendingCounts(set);
      if (!confirmable) return;
      const prompt = needsFix
        ? `确认将当前 ${confirmable} 条待确认要点标为「已确认」？另有 ${needsFix} 条标为需先编辑修改，不会自动确认。`
        : `确认将当前 ${confirmable} 条待确认要点全部标为「已确认」？建议先重点核对废标红线与限价信息。`;
      if (window.confirm(prompt)) return save(() => confirmPendingCheckpoints(set.id, set.lock_version, signal));
    });
    find("#quoteRequirement")?.addEventListener("change", event => {
      const value = event.target.value;
      event.target.value = set.quote_requirement || "required";
      if (!busy && !editing) return save(() => setQuoteRequirement(set.id, set.lock_version, value, signal));
    });
    find("#lockSet")?.addEventListener("click", () =>
      save(() => lockCheckpointSet(set.id, set.lock_version, signal)));
    find("#copySet")?.addEventListener("click", () => {
      if (!busy && window.confirm("将以当前版本复制一份新草稿，原版将被新版替代。确认继续？")) {
        return save(() => copyCheckpointSetDraft(set.id, signal));
      }
    });
  }

  async function save(write, row = false) {
    if (busy || signal.aborted) return;
    busy = true;
    list.inert = true;
    message.innerHTML = "";
    let saved = false;
    try {
      const result = await write();
      saved = true;
      const fresh = await getCheckpointSet(result.checkpoint_set_id || result.id, signal);
      if (signal.aborted) return;
      set = fresh;
      editing = null;
      draw();
      if (typeof result?.confirmed_count === "number") {
        toast(result.skipped_needs_fix_count
          ? `已批量确认 ${result.confirmed_count} 条，另有 ${result.skipped_needs_fix_count} 条需先编辑修改`
          : `已批量确认 ${result.confirmed_count} 条要点`);
      } else {
        toast("要点表已更新");
      }
    } catch (err) {
      if (signal.aborted) return;
      if (saved) list.querySelector("form")?.remove();
      const conflict = row ? "他人已修改此条，请刷新后再改" : "要点表已被修改，请刷新核对后再操作";
      const note = saved ? "已保存，暂时无法读取新版，请刷新" : err.status === 409 ? conflict : err.detail || "保存失败，请重试";
      message.innerHTML = `<div class="warn-box">${esc(note)} <button id="refreshSet">刷新要点表</button></div>`;
      find("#refreshSet").addEventListener("click", () => {
        renderCheckpointsPage(root, projectId, ctx, signal).catch(error => {
          if (!signal.aborted) root.textContent = error.detail || "请重新加载页面";
        });
      });
    } finally {
      list.inert = false;
      busy = false;
    }
  }

  filters.addEventListener("change", draw);
  list.addEventListener("click", event => {
    const button = event.target.closest("[data-action]");
    if (!button || busy || signal.aborted) return;
    const id = button.closest("[data-id]")?.dataset.id;
    const cp = set.checkpoints.find(item => item.id === id);
    const patch = changes => save(() => editCheckpoint(id, { expected_version: cp.version, ...changes }, signal), true);
    switch (button.dataset.action) {
      case "source": return preview?.(cp.source_refs_json[button.dataset.index], button);
      case "close": editing = null; draw(); break;
      case "edit": editing = id; draw(); break;
      case "confirm": return patch({ status: "locked" });
      case "discard":
        if (window.confirm(`确定作废 ${cp.code}？作废后不再纳入检查。`)) return patch({ status: "deprecated" });
    }
  });
  list.addEventListener("submit", event => {
    event.preventDefault();
    const fields = event.target.elements;
    const cp = set.checkpoints.find(item => item.id === editing);
    const body = { category: fields.category.value, severity: fields.severity.value, summary: fields.summary.value.trim() };
    if (!body.summary) return toast("请填写要点摘要");
    if (!project.is_drill) {
      const doc = documents.find(d => d.id === fields.doc.value);
      const page = Number(fields.page.value);
      if (!doc || !Number.isInteger(page) || page < 1 || page > doc.page_count) return toast("请选择文件并填写有效页码");
      body.source_refs_json = [{ doc_id: doc.id, page, quote: fields.quote.value.trim() },
        ...(cp?.source_refs_json || []).slice(1)];
    }
    if (cp) return save(() => editCheckpoint(cp.id, { ...body, expected_version: cp.version }, signal), true);
    return save(() => addCheckpoint(set.id, body, signal));
  });
  draw();
}
