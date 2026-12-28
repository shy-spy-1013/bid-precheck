import {
  cancelTenderExtraction,
  createTenderExtraction,
  currentPageSignal,
  getTenderExtraction,
  listTenderExtractions,
  createBatch,
  createReviewRun,
  getDocumentUrl,
  getProject,
  listAuditLogs,
  listBatches,
  listCheckpointSets,
  listReviewRuns,
  seedDevCheckpointSet,
} from "../api.js";
import {
  DRILL_NOTICE,
  fileIcon, purgeReceipt,
  scrollToSection,
  PREVIEW_NOTICE,
  auditActionLabel,
  bindDeadline,
  checkpointSetBadge,
  deadlinePrompt,
  deadlineCountdown,
  esc,
  formatBeijingTime,
  mountPdfUploader,
  roleLabel,
  runStatusBadge,
  toast,
} from "../ui.js";

const sectionIcons = {
  files: "M3 7V5a2 2 0 0 1 2-2h5l3 3h6a2 2 0 0 1 2 2v2M3 9h18l-2 10a2 2 0 0 1-2 1H6a2 2 0 0 1-2-1Z",
  extract: "M3 8V4h4m10 0h4v4M3 16v4h4m10 0h4v-4M7 9h10M4 12h16M7 15h6",
  check: "M9 5H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-3M9 3h6v4H9zM8 14l3 3 5-6",
  history: "M3 5v5h5M3 10a9 9 0 1 1 1.2 7M12 7v6l3.5 2",
  log: "M9 6h11M9 12h11M9 18h8M4 6h.3M4 12h.3M4 18h.3",
};

function sectionHeading(name, title) {
  return `<h2 class="project-section"><svg aria-hidden="true" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="30" height="30">
    <path d="${sectionIcons[name]}"/></svg>${esc(title)}</h2>`;
}

function renderBatchFiles(batches, purged) {
  if (!batches.length) {
    return `<div class="muted" style="padding:14px 0">还没有上传文件。</div>`;
  }
  return batches.map((b) => {
    const label = b.batch_type === "tender_init"
      ? "招标文件"
      : b.batch_type === "addendum"
        ? `第 ${b.addendum_seq} 次招标变更（发文 ${b.official_issued_date}）`
        : `第 ${b.batch_no} 轮投标文件`;
    const stPill = b.status === "sealed"
      ? `<span class="pill green">已封存</span>`
      : b.status === "aborted"
        ? `<span class="pill gray">已放弃</span>`
        : `<span class="pill amber">上传中</span>`;
    const docsHtml = (b.documents || []).map((d) => `
      <div class="file-item">
        <div>${fileIcon} ${esc(d.file_name)} <span class="muted">· ${d.page_count} 页 · ${esc(formatBeijingTime(d.uploaded_at))}</span></div>
        <button type="button" class="link" data-preview-doc="${esc(d.id)}" ${purged ? "disabled" : ""}>
          ${purged ? "已隐藏" : "预览 / 下载"}
        </button>
      </div>
    `).join("");
    // 只有一组已封存的招标材料时，面板标题已经交代了文件类型和封存状态。
    if (batches.length === 1 && b.batch_type === "tender_init" && b.status === "sealed" && docsHtml) {
      return `<div class="file-list">${docsHtml}</div>`;
    }
    return `
      <div style="margin-bottom:12px">
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px">
          <b>${esc(label)}</b> ${stPill}
        </div>
        <div class="file-list" style="margin-top:0">${docsHtml || `<div class="file-item muted">暂无文件</div>`}</div>
      </div>
    `;
  }).join("");
}

export async function renderProjectDetailPage(root, projectId, ctx, signal = currentPageSignal()) {
  if (signal.aborted) return;
  root.innerHTML = `<div class="load-status" role="status">正在加载项目信息...</div>`;
  const [project, batches, cpSets, runs, audits, jobs] = await Promise.all([
    getProject(projectId, signal),
    listBatches(projectId, signal),
    listCheckpointSets(projectId, signal),
    listReviewRuns(projectId, signal),
    listAuditLogs(projectId, 50, 0, signal),
    listTenderExtractions(projectId, signal),
  ]);
  if (signal.aborted) return;

  const purged = Boolean(project.purged_at);
  const tenderBatches = batches.filter((b) => b.batch_type === "tender_init" && b.status !== "aborted");
  const sealedTender = tenderBatches.find((b) => b.status === "sealed") || null;
  const uploadingTender = tenderBatches.find((b) => b.status === "uploading") || null;

  const addendumBatches = batches.filter((b) => b.batch_type === "addendum" && b.status !== "aborted");
  const bidBatches = batches.filter((b) => b.batch_type === "bid" && b.status !== "aborted");
  const sealedBids = bidBatches.filter((b) => b.status === "sealed")
    .sort((a, b) => b.batch_no - a.batch_no);
  const uploadingBid = bidBatches.find((b) => b.status === "uploading") || null;

  const currentSet = sets => sets.find(s => s.status !== "superseded");
  let activeSet = currentSet(cpSets);
  let latest = jobs[0];
  // 两个并行查询可能刚好跨过草稿发布事务。
  if (!activeSet && latest?.status === "completed") {
    activeSet = currentSet(await listCheckpointSets(projectId, signal));
  } else if (activeSet && inProgress(latest)) {
    latest = await getTenderExtraction(latest.id, signal);
  }
  if (signal.aborted) return;
  let usableSet = activeSet?.status === "frozen_unlocked" ? null : activeSet;
  const activeRun = runs.find((r) => r.status === "queued" || r.status === "running") || null;
  const dl = project.bid_deadline ? deadlineCountdown(project.bid_deadline) : null;

  const tenderSectionHtml = project.is_drill
    ? `<div class="panel">
        <div class="panel-head"><h2>演练项目说明</h2><span class="pill purple">演练</span></div>
        <div class="banner drill" style="margin:0">${DRILL_NOTICE}。演练不计入正式操作记录，无需上传招标文件。</div>
      </div>`
    : `<div class="panel">
        <div class="panel-head">
          ${sectionHeading("files", addendumBatches.length ? "招标文件与招标变更" : "招标文件")}
          ${sealedTender ? `<span class="pill green">已封存</span>` : `<span class="pill amber">待封存</span>`}
        </div>
        <div id="tenderFiles">${renderBatchFiles([...tenderBatches, ...addendumBatches], purged)}</div>
        ${!purged && !sealedTender ? `<div style="margin-top:12px"><div class="section-title" style="margin-top:0">继续上传并封存招标文件</div><div id="tenderResumeUploader"></div></div>` : ""}
      </div>`;

  function reviewChoices() {
    const hasItems = usableSet?.checkpoint_count > 0;
    const canFormal = hasItems && usableSet.status === "locked";
    const canSkip = hasItems && usableSet.status === "draft";
    const canDrill = project.is_drill && hasItems;
    const modeHtml = project.is_drill
      ? `<label class="card selected static" style="display:block">
          <input type="radio" name="entryMode" value="drill" checked> <b>演练检查</b>
          <div class="hint">依据演练要点表练习检查投标文件；结果页带演练提示。</div>
        </label>`
      : `<div class="grid2">
          <label class="card ${canFormal ? "selected" : "static"}" style="display:block;${canFormal ? "" : "opacity:.6"}">
            <input type="radio" name="entryMode" value="formal" ${canFormal ? "checked" : "disabled"}> <b>正式检查</b>
            <div class="hint">${canFormal ? "按已锁定的要点表逐条检查。" : "需先锁定要点表才可选正式检查。"}</div>
          </label>
          <label class="card ${!canFormal && canSkip ? "selected" : canSkip ? "" : "static"}" style="display:block;${canSkip ? "" : "opacity:.6"}">
            <input type="radio" name="entryMode" value="skip_stage1" ${!canFormal && canSkip ? "checked" : ""} ${canSkip ? "" : "disabled"}> <b>先不锁定，直接检查</b>
            <div class="hint">${canSkip ? "提交时自动冻结当前草稿要点表，结果将提示「要点表未经人工锁定」。" : "当前没有待锁定的草稿要点表。"}</div>
          </label>
        </div>`;

    const versionHtml = `
      <div class="form-row">
        <label class="lbl">1. 要点表版本</label>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          ${usableSet ? `${checkpointSetBadge(usableSet)} <span class="sub">共 ${usableSet.checkpoint_count} 条要点</span>` : `<span class="muted">暂无可用要点表（草稿或已锁定）</span>`}
          ${ctx.devMode && !activeSet ? `
            <button type="button" id="btnSeedDraft" ${!project.is_drill && !sealedTender ? "disabled title=\"请先上传并封存招标文件\"" : ""}>生成草稿示例要点表（仅开发期）</button>
            <button type="button" id="btnSeedLocked" ${!project.is_drill && !sealedTender ? "disabled title=\"请先上传并封存招标文件\"" : ""}>生成已锁定示例要点表（仅开发期）</button>
          ` : ""}
        </div>
        ${usableSet && !hasItems ? `<div class="warn-box">要点表中没有可检查的要求，请先补全要点表。</div>` : ""}
        ${ctx.devMode && !activeSet && !project.is_drill && !sealedTender ? `<div class="hint">请先上传并封存上方招标文件，再生成开发期示例要点表。</div>` : ""}
      </div>`;
    return { versionHtml, modeHtml, enabled: sealedBids.length && (canFormal || canSkip || canDrill) };
  }

  function updateChoices() {
    const choices = reviewChoices();
    root.querySelector("#reviewVersion").innerHTML = choices.versionHtml;
    root.querySelector("#reviewModes").innerHTML = choices.modeHtml;
    root.querySelector("#btnStartRun").disabled = !choices.enabled;
  }

  let startRunHtml = "";
  if (purged) {
    startRunHtml = purgeReceipt(project);
  } else if (activeRun) {
    startRunHtml = `
      <div class="banner info" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
        <span>当前已有交标前检查正在进行，完成后或取消后才能发起新一轮。</span>
        <button type="button" class="primary" id="btnGoActiveRun">查看实时进度 →</button>
      </div>
    `;
  } else {
    const { versionHtml, modeHtml, enabled } = reviewChoices();
    const bidOpts = sealedBids.map((b) => {
      const pages = (b.documents || []).reduce((s, d) => s + (d.page_count || 0), 0);
      const names = (b.documents || []).map((d) => d.file_name).join("、");
      return `<option value="${esc(b.id)}">第 ${b.batch_no} 轮投标文件（${(b.documents || []).length} 份 · ${pages} 页） · ${esc(names)}</option>`;
    }).join("");

    startRunHtml = `
      <div id="reviewVersion">${versionHtml}</div>
      <div class="form-row">
        <label class="lbl">2. 上传投标文件（PDF，可多份）</label>
        <div id="bidFiles">${renderBatchFiles(bidBatches, purged)}</div>
        <div id="bidUploader"></div>
      </div>

      <div class="form-row">
        <label class="lbl" for="selBidBatch">3. 选择已封存的投标文件并发起检查</label>
        ${sealedBids.length
          ? `<select id="selBidBatch" style="width:100%;max-width:100%;margin-bottom:8px">${bidOpts}</select><div id="chosenFiles" class="hint" style="overflow-wrap:anywhere"></div>`
          : `<div class="warn-box" style="margin-bottom:12px">请先在上方上传投标文件并点击「封存这批投标文件」，才能发起检查。</div>`}
        <div id="reviewModes">${modeHtml}</div>
      </div>

      <div style="display:flex;justify-content:flex-end">
        <button type="button" class="primary" id="btnStartRun" ${enabled ? "" : "disabled"}>
          开始交标前检查
        </button>
      </div>
    `;
  }

  const runsHtml = runs.length
    ? `<div class="file-list" style="margin-top:0">${runs.map((r, idx) => `
        <a class="file-item clickable" data-open-run="${esc(r.id)}"
          href="#/projects/${esc(projectId)}/runs/${esc(r.id)}${r.status === "completed" ? "/results" : ""}">
          <div>
            <b>第 ${runs.length - idx} 轮</b> ${runStatusBadge(r)}
            ${!r.is_drill && !r.checkpoint_set_was_locked_at_submit ? `<span class="pill amber">要点表未经人工锁定</span>` : ""}
            <div class="hint">发起时间：${esc(formatBeijingTime(r.submitted_at))}</div>
          </div>
          <span class="link">查看详情 →</span>
        </a>
      `).join("")}</div>`
    : `<div class="muted" style="padding:14px 0">还没有做过交标前检查。</div>`;

  const operator = a => a.operator_name || "系统自动";
  const operators = [...new Set([...audits.map(operator), "系统自动"])];
  const auditsHtml = rows => rows.length
    ? `<div class="table-wrap"><table>
        <thead><tr><th>时间</th><th>操作人</th><th>动作</th><th>说明</th></tr></thead>
        <tbody>${rows.map((a) => `
          <tr>
            <td data-label="时间" style="white-space:nowrap">${esc(formatBeijingTime(a.created_at))}</td>
            <td data-label="操作人" style="white-space:nowrap">${esc(operator(a))}</td>
            <td data-label="动作" style="white-space:nowrap">${esc(auditActionLabel(a.action))}</td>
            <td data-label="说明">${esc(a.reason || "—")}</td>
          </tr>
        `).join("")}</tbody>
      </table></div>`
    : `<div class="muted" style="padding:10px 0">暂无操作记录。</div>`;

  root.innerHTML = `
    <div class="crumb"><a href="#/projects">我的投标项目</a> / ${esc(project.name)}</div>
    <div class="page-head">
      <div>
        <h1>${esc(project.name)}</h1>
        <div class="sub" style="display:flex;gap:10px;flex-wrap:wrap;margin-top:6px">
          <span>我的角色：${esc(roleLabel(project.my_role))}</span>
          <span id="projectDeadline">截标时间：${project.bid_deadline ? esc(formatBeijingTime(project.bid_deadline)) : "未填写"}</span>
          ${dl ? `<span class="countdown ${dl.urgent ? "urgent" : ""}">${esc(dl.text)}</span>` : ""}
          ${purged ? `<span class="pill gray">项目只读</span>` : ""}
        </div>
      </div>
      <div class="detail-shortcuts">
        ${runs.length ? '<button type="button" id="jumpHistory" aria-controls="reviewHistory">历次检查 ↓</button>' : ""}
        <a href="#/projects/${esc(projectId)}/settings">项目成员与结标清理 →</a>
      </div>
    </div>

    ${tenderSectionHtml}
    ${!project.is_drill && sealedTender ? `<section class="panel">
      <div class="panel-head">${sectionHeading("extract", "招标文件智能拆解")}</div>
      <div id="extraction">${extractionHtml(project, activeSet, latest)}</div>
    </section>` : ""}

    <div class="panel" id="reviewStart">
      <div class="panel-head">${sectionHeading("check", "交标前检查")}</div>
      <div class="warn-box">${PREVIEW_NOTICE}</div>
      ${startRunHtml}
    </div>

    <div class="panel" id="reviewHistory" tabindex="-1">
      <div class="panel-head">${sectionHeading("history", `历次检查记录（${runs.length}）`)}</div>
      ${runsHtml}
    </div>

    <div class="panel">
      <div class="panel-head">${sectionHeading("log", "操作记录（只读）")}
        <label>按操作人筛选 <select id="auditOperator"><option value="">全部操作人</option>
          ${operators.map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}
        </select></label>
      </div>
      <div id="auditRows">${auditsHtml(audits)}</div>
      ${audits.length === 50 ? '<p class="hint">仅显示并筛选最近 50 条记录。</p>' : ""}
    </div>
  `;

  root.querySelector("#jumpHistory")?.addEventListener("click", () => {
    const history = root.querySelector("#reviewHistory");
    history.focus({ preventScroll: true });
    scrollToSection(history);
  });

  root.querySelector("#auditOperator")?.addEventListener("change", ({ target }) => {
    root.querySelector("#auditRows").innerHTML = auditsHtml(audits.filter(a => !target.value || operator(a) === target.value));
  });
  const extraction = root.querySelector("#extraction");
  if (extraction && !purged) {
    mountExtraction(extraction, root, project, sealedTender.id, activeSet, latest, signal, async () => {
      const sets = await listCheckpointSets(projectId, signal);
      if (signal.aborted || !extraction.isConnected) return;
      activeSet = currentSet(sets);
      if (!activeSet) throw new Error("要点表尚未就绪，请刷新页面");
      usableSet = activeSet.status === "frozen_unlocked" ? null : activeSet;
      // 保留正在上传的投标文件和用户已选轮次，只更新检查入口。
      if (!activeRun) updateChoices();
      return activeSet;
    });
  }

  function bindPreviews(host) {
    host.querySelectorAll("[data-preview-doc]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const docId = btn.getAttribute("data-preview-doc");
        try {
          const res = await getDocumentUrl(docId, signal);
          window.open(res.url, "_blank", "noopener");
        } catch (err) {
          if (err.name === "AbortError") return;
          toast(err.detail || err.message || "获取临时预览链接失败");
        }
      });
    });
  }
  bindPreviews(root);

  // 只更新对应的预览区，保留另一组上传进度、检查选项和原有的已封存文件。
  function updateFiles(selector, groups, batch, documents) {
    if (signal.aborted) return;
    const host = root.querySelector(selector);
    if (!host) return;
    const list = groups.some(b => b.id === batch.id) ? groups : [...groups, batch];
    host.innerHTML = renderBatchFiles(list.map(b => b.id === batch.id ? { ...b, documents } : b), purged);
    bindPreviews(host);
  }

  if (!project.is_drill && !purged && !sealedTender) {
    const tHost = root.querySelector("#tenderResumeUploader");
    if (tHost) {
      let batch = uploadingTender;
      mountPdfUploader(tHost, {
        batchId: batch?.id,
        initialDocs: uploadingTender ? uploadingTender.documents : [],
        hint: "补全招标文件 PDF，封存后即可准备要点表和发起检查。",
        sealLabel: "确认并封存招标文件",
        ensureBatch: async () => {
          batch ??= await createBatch(projectId, { batch_type: "tender_init" });
          return { batchId: batch.id };
        },
        onChanged: docs => updateFiles("#tenderFiles", [...tenderBatches, ...addendumBatches], batch, docs),
        onSealed: async () => {
          toast("招标文件已封存");
          await renderProjectDetailPage(root, projectId, ctx, signal);
        },
      });
    }
  }

  if (!purged && !activeRun) {
    const bidHost = root.querySelector("#bidUploader");
    if (bidHost) {
      let batch = uploadingBid;
      mountPdfUploader(bidHost, {
        batchId: batch?.id,
        initialDocs: uploadingBid ? uploadingBid.documents : [],
        hint: "上传待检查的投标文件 PDF（只接受 PDF，单文件上限 500 MB）。",
        sealLabel: "封存这批投标文件",
        ensureBatch: async () => {
          batch ??= await createBatch(projectId, { batch_type: "bid" });
          return { batchId: batch.id };
        },
        onChanged: docs => updateFiles("#bidFiles", bidBatches, batch, docs),
        onSealed: async () => {
          toast("投标文件已封存，可以开始检查");
          await renderProjectDetailPage(root, projectId, ctx, signal);
        },
      });
    }
  }

  const draftButton = root.querySelector("#btnSeedDraft");
  const lockedButton = root.querySelector("#btnSeedLocked");
  const doSeed = async (locked) => {
    if (activeSet || signal.aborted) return;
    if (!draftButton || !lockedButton || draftButton.disabled || lockedButton.disabled) return;
    const start = root.querySelector("#startExtraction");
    if (start) start.disabled = true;
    draftButton.disabled = lockedButton.disabled = true;
    try {
      await seedDevCheckpointSet(projectId, { locked, with_ceiling: false });
      toast(locked ? "已生成已锁定示例要点表" : "已生成草稿示例要点表");
      await renderProjectDetailPage(root, projectId, ctx, signal);
    } catch (err) {
      if (err.name === "AbortError") return;
      toast(err.detail || err.message || "生成示例要点表失败");
    } finally {
      if (start) start.disabled = false;
      draftButton.disabled = lockedButton.disabled = false;
    }
  };
  draftButton?.addEventListener("click", () => doSeed(false));
  lockedButton?.addEventListener("click", () => doSeed(true));

  root.querySelector("#btnGoActiveRun")?.addEventListener("click", () => {
    if (activeRun) location.hash = `#/projects/${projectId}/runs/${activeRun.id}`;
  });

  const batchSelect = root.querySelector("#selBidBatch");
  const chosenFiles = root.querySelector("#chosenFiles");
  if (batchSelect && chosenFiles) {
    const showFiles = () => {
      const selected = sealedBids.find((b) => b.id === batchSelect.value);
      chosenFiles.textContent = selected
        ? "本次检查文件：" + (selected.documents || []).map((d) => d.file_name).join("、")
        : "";
    };
    batchSelect.addEventListener("change", showFiles);
    showFiles();
  }

  root.querySelector("#btnStartRun")?.addEventListener("click", async () => {
    const bidBatchId = root.querySelector("#selBidBatch")?.value;
    const entryMode = root.querySelector('input[name="entryMode"]:checked')?.value;
    if (!bidBatchId || !entryMode || !usableSet) return;
    const btn = root.querySelector("#btnStartRun");
    btn.disabled = true;
    try {
      const run = await createReviewRun(projectId, {
        bid_batch_id: bidBatchId,
        checkpoint_set_id: usableSet.id,
        entry_mode: entryMode,
      });
      toast("已发起交标前检查");
      location.hash = `#/projects/${projectId}/runs/${run.id}`;
    } catch (err) {
      if (err.name === "AbortError") return;
      toast(err.detail || err.message || "发起检查失败");
      btn.disabled = false;
    }
  });

  root.querySelectorAll("[data-open-run]").forEach((el) => {
    el.addEventListener("click", event => {
      if (event?.metaKey || event?.ctrlKey || event?.shiftKey || event?.altKey || event?.button) return;
      event?.preventDefault();
      const run = runs.find(r => r.id === el.getAttribute("data-open-run"));
      if (run) location.hash = `#/projects/${projectId}/runs/${run.id}${run.status === "completed" ? "/results" : ""}`;
    });
  });
}

const inProgress = job => ["queued", "running"].includes(job?.status);

function extractionHtml(project, set, job) {
  if (set) {
    const base = `#/projects/${encodeURIComponent(project.id)}`;
    const completed = job?.status === "completed";
    return `<div class="stage-actions">
        ${checkpointSetBadge(set)}
        <a href="${base}/checkpoints">${completed ? "去核对要点表" : "查看 / 核对要点表"} →</a>
        <a href="${base}/outline">查看投标文件目录 →</a>
        ${!project.is_drill ? `<a href="${base}/addendum">招标变更（上传澄清 / 修改文件）→</a>` : ""}
        ${set.status === "draft" && !project.purged_at
          ? '<button id="skipToReview">不逐条核对，直接发起交标前检查</button>' : ""}
      </div>${deadlinePrompt(project, job)}`;
  }
  if (project.purged_at) return "已标记清理，无法发起拆解。";
  if (inProgress(job)) {
    const meter = (label, done, total) => `<label>${label} · ${Number(done || 0)} / ${Number(total || 0)}
        <progress class="progress-bar" max="${Number(total) || 1}" value="${Number(done || 0)}"></progress></label>`;
    return `<div class="stage-actions">
      <span class="pill blue">${job.cancel_requested_at ? "正在取消" : job.status === "queued" ? "排队中" : "拆解中"}</span>
      <button id="cancelExtraction" ${job.cancel_requested_at ? "disabled" : ""}>取消拆解</button></div>
      <div class="grid2 extraction-progress">${meter("页面读取", job.pages_done, job.pages_total)}
        ${meter("分段拆解", job.segments_done, job.segments_total)}</div>`;
  }
  if (job?.status === "completed") return "拆解已完成，请刷新项目查看要点表。";
  const failed = job?.status === "failed";
  return `${failed ? `<div class="warn-box">${esc(job.error_message || "拆解未完成，请稍后重试")}</div>` : ""}
    ${job?.status === "cancelled" ? "已取消拆解。" : ""}
    <button id="startExtraction" class="primary">${failed ? "重新拆解" : "开始拆解招标文件"}</button>`;
}

function mountExtraction(host, root, project, batchId, set, job, signal, refreshSet) {
  let timer, revision = 0;
  const live = () => !signal.aborted && host.isConnected;
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });

  async function request(action) {
    const ticket = ++revision;
    clearTimeout(timer);
    try {
      const next = await action();
      if (!live() || ticket !== revision) return;
      if (next.status === "completed") {
        const cancel = host.querySelector("#cancelExtraction");
        if (cancel) cancel.disabled = true;
        set = await refreshSet();
        if (!live() || ticket !== revision) return;
      }
      job = next;
    } catch (err) {
      if (!live() || ticket !== revision) return;
      toast(err.detail || "暂时无法更新拆解进度，请稍后重试");
    }
    host.innerHTML = extractionHtml(project, set, job);
    bind();
  }

  function bind() {
    const busy = inProgress(job);
    for (const button of root.querySelectorAll("#btnSeedDraft, #btnSeedLocked")) button.disabled = busy;
    bindDeadline(host, project, signal, root);
    host.querySelector("#skipToReview")?.addEventListener("click", () => {
      scrollToSection(root.querySelector("#reviewStart"));
    });
    const start = host.querySelector("#startExtraction");
    start?.addEventListener("click", () => {
      if (start.disabled || !live()) return;
      start.disabled = true;
      for (const button of root.querySelectorAll("#btnSeedDraft, #btnSeedLocked")) button.disabled = true;
      return request(() => createTenderExtraction(project.id, batchId, signal));
    });
    const cancel = host.querySelector("#cancelExtraction");
    cancel?.addEventListener("click", () => {
      if (cancel.disabled || !live() || !window.confirm("确定取消拆解？本次不会保存未完成的要点表。")) return;
      cancel.disabled = true;
      return request(() => cancelTenderExtraction(job.id, signal));
    });
    if (!set && busy) {
      timer = setTimeout(() => {
        if (live()) return request(() => getTenderExtraction(job.id, signal));
      }, 1500);
    }
  }
  bind();
}
