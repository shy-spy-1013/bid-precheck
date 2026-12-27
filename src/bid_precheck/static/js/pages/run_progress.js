import {
  cancelReviewRun,
  getDocumentPage,
  getProject,
  getReviewRun,
  listBatches,
  listDocumentPages,
} from "../api.js";
import {
  DRILL_NOTICE,
  fileIcon,
  PREVIEW_NOTICE,
  closeDialog,
  esc,
  findingsSummaryPills,
  formatBeijingTime,
  openDialog,
  runStatusBadge,
  toast,
} from "../ui.js";

function quotesStatusLabel(status) {
  return {
    not_applicable: "不适用",
    not_queued: "等待页面读取完成后开始",
    pending: "排队等待核对",
    leased: "正在核对",
    succeeded: "已完成",
    failed: "系统未完成检查",
    cancelled: "已取消",
  }[status] || status;
}

function renderFailedPagesBox(failedPages) {
  if (!failedPages || !failedPages.length) return "";
  const lines = failedPages.map((fp) =>
    `<li><b>${esc(fp.file_name)}</b> 第 <b>${fp.page_no}</b> 页：${esc(fp.error_message || "无法可靠读取，请人工核对")}</li>`
  ).join("");
  return `
    <div class="err-box" style="margin-top:14px">
      <b>以下页面无法可靠读取，已转人工核对（其余页面继续读取）：</b>
      <ul style="margin:6px 0 0 18px;padding:0">${lines}</ul>
    </div>
  `;
}

export async function renderRunProgressPage(root, projectId, runId, signal) {
  root.innerHTML = `<div class="load-status" role="status">正在加载检查进度...</div>`;
  let timerId = null;
  let previewRequest = 0;
  signal.addEventListener("abort", () => clearTimeout(timerId), { once: true });

  const [project, batches] = await Promise.all([
    getProject(projectId),
    listBatches(projectId),
  ]);

  const docPageCache = new Map();
  let expandedDocId = null;
  let previewPage = null;
  let lastRun = null;

  function updateProgress(panel, key, text, amount) {
    const note = panel.querySelector(`#${key}Note`);
    const track = panel.querySelector(`#${key}Progress`);
    if (note.innerHTML !== text) note.innerHTML = text;
    track.setAttribute("aria-valuenow", String(amount));
    track.firstElementChild.style.width = amount + "%";
  }

  function renderRun(run) {
    if (signal.aborted) return;
    if (run.project_id !== projectId || run.id !== runId || project.id !== projectId) {
      throw new Error("这条检查记录与当前项目不符，请返回项目重新选择");
    }
    const previous = lastRun;
    lastRun = run;
    const bidBatch = batches.find((b) => b.id === run.bid_batch_id);
    const docs = bidBatch ? bidBatch.documents || [] : [];
    const docNames = docs.map((d) => d.file_name).join("、") || "投标文件";

    const pages = run.pages || { total: 0, done: 0, ok: 0, fast_fail: 0, failed_pages: [] };
    const cps = run.checkpoints || { total: 0, done: 0, succeeded: 0, failed: 0, cancelled: 0 };
    const pagePct = pages.total > 0 ? Math.round((pages.done / pages.total) * 100) : 0;
    const cpPct = cps.total > 0 ? Math.round((cps.done / cps.total) * 100) : 0;
    const isActive = run.status === "queued" || run.status === "running";
    const cancelling = Boolean(run.cancel_requested_at) && isActive;

    const unlockBanner = !run.is_drill && !run.checkpoint_set_was_locked_at_submit
      ? `<div class="warn-box" style="margin-bottom:12px"><b>要点表未经人工锁定：</b>本轮依据的是未逐条锁定的要点表版本，提交时已自动冻结，结果仅供参考、请人工复核。</div>`
      : "";
    const drillBanner = run.is_drill
      ? `<div class="banner drill">${DRILL_NOTICE}。演练不计入正式操作记录。</div>`
      : "";

    let bodyHtml = "";
    if (isActive) {
      const pageNote = `<span>读取投标文件：<b>${pages.done}</b> / ${pages.total} 页</span>
        <span class="sub">正常读取 ${pages.ok} 页
          ${pages.fast_fail ? ` · <span style="color:var(--red)">无法读取 ${pages.fast_fail} 页</span>` : ""}</span>`;
      const checkNote = `<span>要点检查：<b>${cps.done}</b> / ${cps.total} 条</span>
        <span class="sub">报价检查：${esc(quotesStatusLabel(run.execution_receipt?.quotes_status || run.quotes?.status || "not_queued"))}</span>`;
      const failed = renderFailedPagesBox(pages.failed_pages);

      // 同一阶段的轮询只替换读数。保留按钮焦点和进度条节点，不重播边框与入场动画。
      const panel = root.querySelector(".checking-panel");
      if (panel && previous && previous.status === run.status &&
          Boolean(previous.cancel_requested_at) === cancelling &&
          previous.page_history_unavailable === run.page_history_unavailable) {
        updateProgress(panel, "page", pageNote, pagePct);
        updateProgress(panel, "check", checkNote, cpPct);
        const errors = panel.querySelector("#failedPages");
        if (errors.innerHTML !== failed) errors.innerHTML = failed;
        return;
      }
      bodyHtml = `
        <div class="panel checking-panel">
          <div class="panel-head">
            <h2>${cancelling ? "正在取消本轮检查..." : "交标前检查进行中"}</h2>
            ${runStatusBadge(run)}
          </div>
          <div class="sub" style="margin-bottom:16px">
            发起时间：${esc(formatBeijingTime(run.submitted_at))} · 检查文件：${esc(docNames)}
          </div>

          <div class="progress-note" id="pageNote">${pageNote}</div>
          <div class="bar" id="pageProgress" role="progressbar" aria-label="读取投标文件" aria-valuenow="${pagePct}">
            <div style="width:${pagePct}%"></div>
          </div>
          <div class="progress-note" id="checkNote">${checkNote}</div>
          <div class="bar" id="checkProgress" role="progressbar" aria-label="要点检查" aria-valuenow="${cpPct}">
            <div style="width:${cpPct}%"></div>
          </div>

          <div class="hint" style="margin-top:10px">
            可以离开此页面去查看其他项目，后台任务会继续执行并保留进度。
          </div>

          <div id="failedPages">${failed}</div>

          <div style="display:flex;justify-content:space-between;margin-top:20px">
            <button type="button" class="danger" id="btnCancelRun" ${cancelling ? "disabled" : ""}>
              ${cancelling ? "已申请取消，等待手头任务收尾..." : "取消检查"}
            </button>
            <button type="button" id="btnLeaveBack">离开，稍后再看</button>
          </div>
        </div>
      `;
    } else if (run.status === "cancelled") {
      bodyHtml = `
        <div class="panel">
          <div class="panel-head"><h2>本轮检查已取消</h2>${runStatusBadge(run)}</div>
          <div class="warn-box">
            检查没有做完，已检查的部分不作为正式结果保留。
            ${run.entry_mode === "skip_stage1" ? "<br>本轮依据的草稿要点表在发起时已冻结，取消检查不会解冻。" : ""}
          </div>
          <div style="display:flex;justify-content:flex-end;margin-top:16px">
            <button type="button" class="primary" id="btnBackDetail">返回项目工作台</button>
          </div>
        </div>
      `;
    } else if (run.status === "failed") {
      bodyHtml = `
        <div class="panel">
          <div class="panel-head"><h2>本轮检查异常中断</h2>${runStatusBadge(run)}</div>
          <div class="err-box">本轮文件或要点未能完整读取，请核对文件和要点表后重新发起。</div>
          ${renderFailedPagesBox(pages.failed_pages)}
          <div style="display:flex;justify-content:flex-end;margin-top:16px">
            <button type="button" class="primary" id="btnBackDetail">返回项目工作台</button>
          </div>
        </div>
      `;
    } else {
      const docsInspectionHtml = run.page_history_unavailable || project.purged_at ? "" : docs.map((d) => {
        const isOpen = expandedDocId === d.id;
        const pageList = docPageCache.get(d.id);
        let detailHtml = "";
        if (isOpen) {
          if (!pageList) {
            detailHtml = `<div class="muted" style="padding:10px">正在读取逐页明细...</div>`;
          } else {
            const rowsHtml = pageList.map((pg) => {
              const stPill = pg.parse_status === "ok"
                ? `<span class="pill green">已读取（${pg.parse_route === "vlm" ? "扫描图片页" : "文字版页面"}）</span>`
                : `<span class="pill failed">无法读取</span>`;
              return `
                <tr>
                  <td data-label="页码" style="white-space:nowrap">第 ${pg.page_no} 页</td>
                  <td data-label="读取状态">${stPill}</td>
                  <td data-label="说明">${esc(pg.error_message || "正常")}</td>
                  <td data-label="操作" style="white-space:nowrap">
                    ${pg.parse_status === "ok" ? `<button type="button" class="link" data-view-page="${esc(d.id)}:${pg.page_no}">查看文字</button>` : "—"}
                  </td>
                </tr>
              `;
            }).join("");
            detailHtml = `
              <div class="table-wrap" style="margin-top:10px">
                <table>
                  <thead><tr><th>页码</th><th>读取状态</th><th>说明</th><th>操作</th></tr></thead>
                  <tbody>${rowsHtml}</tbody>
                </table>
              </div>
              ${previewPage && previewPage.document_id === d.id ? `
                <div class="page-preview">
                  <div style="display:flex;justify-content:space-between;align-items:center">
                    <b>${esc(d.file_name)} · 第 ${previewPage.page_no} 页原文摘录</b>
                    <span class="sub" style="font-size:12px">已定位原文：${(previewPage.bbox_index_json || []).length} 行</span>
                  </div>
                  <pre>${esc(previewPage.extracted_text || "（空白页，无文字）")}</pre>
                </div>
              ` : ""}
            `;
          }
        }
        return `
          <div style="margin-top:10px;border:1px solid var(--line);border-radius:6px;padding:12px">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <span>${fileIcon} <b>${esc(d.file_name)}</b> <span class="muted">· 共 ${d.page_count} 页</span></span>
              <button type="button" data-toggle-doc="${esc(d.id)}">${isOpen ? "收起逐页明细" : "查看逐页读取明细"}</button>
            </div>
            ${detailHtml}
          </div>
        `;
      }).join("");

      bodyHtml = `
        <div class="panel run-complete">
          <div class="panel-head">
            <h2>本轮检查结果</h2>
            ${runStatusBadge(run)}
          </div>
          <a class="result-link" href="#/projects/${esc(projectId)}/runs/${esc(runId)}/results">查看检查结果 →</a>
          <div class="sub" style="margin-bottom:14px">
            完成时间：${esc(formatBeijingTime(run.finished_at))} · 投标文件：${esc(docNames)}
          </div>
          <div class="row" style="display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);gap:12px;flex-wrap:wrap">
            <span>问题汇总</span>
            ${findingsSummaryPills(run.findings_summary, run)}
          </div>
          ${run.page_history_unavailable ? "" : `
            <div class="hint" style="margin-top:10px">
              共 ${pages.total} 页，正常读取 ${pages.ok} 页，无法读取 ${pages.fast_fail} 页。
            </div>
            ${renderFailedPagesBox(pages.failed_pages)}`}
        </div>

        <div class="panel run-complete">
          <div class="panel-head"><h2>逐页读取明细</h2></div>
          ${run.page_history_unavailable ? "当时的逐页记录不可用" : project.purged_at ? "原文件已隐藏" : docsInspectionHtml || "暂无文件记录"}
          <div style="display:flex;justify-content:flex-end;margin-top:16px">
            <button type="button" id="btnBackDetail">返回项目工作台</button>
          </div>
        </div>
      `;
    }

    root.innerHTML = `
      <div class="crumb">
        <a href="#/projects">我的投标项目</a> /
        <a href="#/projects/${esc(projectId)}">${esc(project.name)}</a> /
        交标前检查进度
      </div>
      ${drillBanner}
      <p class="sub">${PREVIEW_NOTICE}</p>
      ${run.page_history_unavailable ? `<div class="warn-box">这批文件后来重新读取过，无法还原本轮当时的逐页记录。</div>` : ""}
      ${unlockBanner}
      ${bodyHtml}
    `;

    root.querySelector("#btnLeaveBack")?.addEventListener("click", () => {
      location.hash = "#/projects";
    });
    root.querySelector("#btnBackDetail")?.addEventListener("click", () => {
      location.hash = `#/projects/${projectId}`;
    });
    root.querySelector("#btnCancelRun")?.addEventListener("click", () => {
      openDialog(`
        <h3>确认取消本轮检查？</h3>
        <div class="warn-box">
          取消后，这一轮不会产出正式结果，已检查的部分也不保留。
          ${run.entry_mode === "skip_stage1" ? "<br>本轮使用的要点表已冻结，取消检查不会解冻。" : ""}
        </div>
        <div class="foot">
          <button type="button" id="dlgKeep">继续检查</button>
          <button type="button" class="danger" id="dlgConfirmCancel">确认取消检查</button>
        </div>
      `);
      document.getElementById("dlgKeep")?.addEventListener("click", closeDialog);
      document.getElementById("dlgConfirmCancel")?.addEventListener("click", async () => {
        const btn = document.getElementById("dlgConfirmCancel");
        if (btn) btn.disabled = true;
        try {
          const updated = await cancelReviewRun(runId);
          if (signal.aborted) return;
          closeDialog();
          toast("已申请取消检查");
          renderRun({ ...lastRun, ...updated });
        } catch (err) {
          if (signal.aborted) return;
          closeDialog();
          toast(err.detail || err.message || "取消失败");
        }
      });
    });

    root.querySelectorAll("[data-toggle-doc]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const docId = btn.getAttribute("data-toggle-doc");
        previewRequest++;
        if (expandedDocId === docId) {
          expandedDocId = null;
          previewPage = null;
          renderRun(lastRun);
          return;
        }
        expandedDocId = docId;
        previewPage = null;
        renderRun(lastRun);
        if (!docPageCache.has(docId)) {
          try {
            const list = await listDocumentPages(docId, runId);
            docPageCache.set(docId, list);
          } catch (err) {
            if (signal.aborted || expandedDocId !== docId) return;
            expandedDocId = null;
            toast(err.detail || err.message || "读取逐页明细失败");
          }
          if (!signal.aborted) renderRun(lastRun);
        }
      });
    });

    root.querySelectorAll("[data-view-page]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const [docId, pnoStr] = btn.getAttribute("data-view-page").split(":");
        const request = ++previewRequest;
        try {
          const page = await getDocumentPage(docId, Number(pnoStr), runId);
          if (signal.aborted || request !== previewRequest) return;
          previewPage = page;
          renderRun(lastRun);
        } catch (err) {
          if (signal.aborted || request !== previewRequest) return;
          toast(err.detail || err.message || "读取单页文字失败");
        }
      });
    });
  }

  async function poll() {
    if (signal.aborted) return;
    try {
      const run = await getReviewRun(runId);
      if (signal.aborted) return;
      renderRun(run);
      if (run.status === "queued" || run.status === "running") {
        timerId = setTimeout(poll, 1500);
      }
    } catch (err) {
      if (signal.aborted) return;
      root.innerHTML = `
        <div class="crumb"><a href="#/projects">我的投标项目</a> / 检查进度</div>
        <div class="err-box">${esc(err.detail || err.message || "加载检查进度失败")}</div>
      `;
    }
  }

  await poll();
}
