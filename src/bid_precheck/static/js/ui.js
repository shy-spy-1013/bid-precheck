import { ApiError, UploadUnconfirmedError, confirmBidDeadline, deleteDocument, sealBatch, uploadDocument } from "./api.js";

import { dissolve } from "./motion.js";

export const DRILL_NOTICE = "演练结果，不构成正式预审，系统不承担漏报责任";
export const PREVIEW_NOTICE = "系统可辅助核对要点与报价，检查范围取决于服务配置和文件读取情况。结果仅供参考，正式交标前请人工复核签字。";

export const fileIcon = `<svg class="file-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">
  <path d="M5 4a2 2 0 0 1 2-2h7l5 5v13a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2Z"/><path d="M13 2v6h6M9 12h6M9 16h4"/></svg>`;

export function scrollToSection(node, block = "start") {
  const reduce = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  node?.scrollIntoView?.({ behavior: reduce ? "instant" : "smooth", block });
}

// 窄屏下原文在清单后面，读完可直接回到刚才核对的那一项。
export function visitSource(host, origin) {
  if (!window.matchMedia?.("(max-width: 840px)")?.matches) return;
  const back = host.querySelector(".source-back");
  if (back && origin) {
    back.hidden = false;
    back.onclick = () => {
      back.hidden = true;
      const target = origin.isConnected ? origin : document.getElementById("app");
      target?.focus({ preventScroll: true });
      scrollToSection(target, "center");
    };
    back.focus({ preventScroll: true });
  }
  scrollToSection(host);
}

export function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

export function toast(msg) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  (document.getElementById("notices") || document.body).appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

let previousFocus;

export function closeDialog() {
  const layer = document.getElementById("layer");
  if (layer) layer.innerHTML = "";
  if (previousFocus) {
    document.querySelectorAll(".topbar, #app").forEach(el => { el.inert = false; });
    if (previousFocus.isConnected) previousFocus.focus({ preventScroll: true });
    previousFocus = undefined;
  }
}

export function openDialog(html) {
  const layer = document.getElementById("layer");
  if (!layer) return;
  layer.innerHTML = `<div class="mask" id="dialogMask"><div class="dialog">${html}</div></div>`;
  const mask = document.getElementById("dialogMask");
  const frame = mask.querySelector(".dialog");
  if (frame) {
    previousFocus ??= document.activeElement;
    const form = frame.querySelector('[role="dialog"]');
    if (!form) {
      frame.setAttribute("role", "dialog");
      frame.setAttribute("aria-label", frame.querySelector("h2, h3")?.textContent || "操作确认");
    }
    (form || frame).setAttribute("aria-modal", "true");
    frame.tabIndex = -1;
    document.querySelectorAll(".topbar, #app").forEach(el => { el.inert = true; });
    const fields = () => Array.from(frame.querySelectorAll("input, textarea, select, button, a[href], summary"))
      .filter(el => !el.disabled && el.tabIndex >= 0 && el.getClientRects().length);
    (fields()[0] || frame).focus({ preventScroll: true });
    mask.addEventListener("keydown", event => {
      if (event.key !== "Tab") return;
      const items = fields();
      const first = items[0], last = items.at(-1);
      if (!items.length || !items.includes(document.activeElement) ||
          document.activeElement === (event.shiftKey ? first : last)) {
        event.preventDefault();
        ((event.shiftKey ? last : first) || frame).focus();
      }
    });
  }
  mask.addEventListener("click", (ev) => {
    if (ev.target === mask) closeDialog();
  });
}

const BJ_FMT = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

export function formatBeijingTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return BJ_FMT.format(d).replace(/\//g, "-");
}

export function deadlineCountdown(iso) {
  if (!iso) return { text: "未填写截标时间", urgent: false };
  const diffMs = new Date(iso).getTime() - Date.now();
  if (Number.isNaN(diffMs)) return { text: "时间格式未知", urgent: false };
  if (diffMs <= 0) return { text: "已过截标时间", urgent: true };
  const days = Math.ceil(diffMs / 86400000);
  return { text: `还剩 ${days} 天`, urgent: days <= 7 };
}

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function roleLabel(role) {
  return { admin: "项目负责人", tech: "技术", commercial: "商务" }[role] || role || "";
}

export function checkpointSetBadge(cs) {
  if (!cs) return `<span class="pill gray">还没生成要点表</span>`;
  const ver = `第 ${cs.version_no} 版`;
  if (cs.status === "locked") return `<span class="pill green">${ver} · 已锁定（检查以此为准）</span>`;
  if (cs.status === "frozen_unlocked") return `<span class="pill gray">${ver} · 已冻结（未锁定）</span>`;
  if (cs.status === "superseded") return `<span class="pill gray">${ver} · 已被新版替代</span>`;
  return `<span class="pill amber">${ver} · 草稿（待确认）</span>`;
}

export function incomplete(run) {
  const r = run?.execution_receipt;
  return Boolean(r?.zero_executed || r?.incomplete_check || run?.findings_summary?.check_failed);
}

const warning = "部分或全部核查未完成，请人工核对";

export function executionReceipt(r, purged = false) {
  if (!r) return "";
  const unseen = r.checkpoints_total - r.checkpoints_checked - r.checkpoints_manual_checklist - r.checkpoints_not_applicable;
  const quotes = { succeeded: "已查", failed: "未完成", not_applicable: "不适用", cancelled: "已取消" };
  return `<div class="banner ${r.zero_executed || r.incomplete_check ? "warn-box" : "subdued"}">
    <b>执行回执</b> · 要点已查 ${esc(r.checkpoints_checked)} / ${esc(r.checkpoints_total)}
    · 未查 ${esc(unseen)}（含失败 ${esc(r.checkpoints_failed)}）
    · 不适用 ${esc(r.checkpoints_not_applicable)} · 人工自检 ${esc(r.checkpoints_manual_checklist)}
    · 报价${quotes[r.quotes_status] || "待核对"} · 报价明细${purged ? "已隐藏" : " " + esc(r.quotes_items_count) + " 条"}
  </div>`;
}

export function purgeLabel(p) {
  if (p.purge_status === "completed") return "已完成结标清理（项目只读）";
  const stage = { running: "进行中", failed: "失败" }[p.purge_status] || "待处理";
  return `已标记清理 · 后台物理清理${stage}（项目只读）`;
}

export function purgeReceipt(p) {
  if (!p.purged_at) return "";
  const r = p.purge_receipt || {};
  const names = { document_pages: "页面文字", document_chunks: "检索索引", quote_items: "报价明细",
    review_findings: "核查敏感内容", audit_log_payloads: "操作记录详情", pdf_cache: "本机 PDF 缓存" };
  const layers = Object.entries(names).filter(([key]) => r[key]).map(([key, label]) =>
    `${label}已清理 ${esc(r[key].deleted)}，剩余 ${esc(r[key].remaining ?? "待复查")}`);
  if (r.legacy_quote_rows != null) layers.push("历史引文剩余 " + esc(r.legacy_quote_rows));
  if (r.pdf_cache?.ttl_seconds) layers.push("其他进程空闲缓存按各自期限回收，本机期限 " + esc(r.pdf_cache.ttl_seconds) + " 秒");
  const deleted = r.storage?.deleted ?? p.storage_deleted_count;
  return `<div class="banner subdued">${purgeLabel(p)} · ${esc(formatBeijingTime(p.purged_at))}
    ${deleted == null ? "" : "<p>已删除 " + esc(deleted) + " 个存储对象，剩余 " + esc(r.storage?.remaining ?? "待复查") + "</p>"}
    ${layers.join(" · ")}
    ${p.purge_status === "failed" ? '<p role="alert">后台仍需完成剩余物理清理，请通知管理员核查</p>' : ""}
  </div>`;
}

export function runStatusBadge(run) {
  if (run?.status === "completed" && incomplete(run)) return '<span class="pill failed">' + warning + '</span>';
  if (!run) return `<span class="pill gray">尚未检查</span>`;
  if (run.cancel_requested_at && (run.status === "queued" || run.status === "running")) {
    return `<span class="pill amber">正在取消...</span>`;
  }
  const map = {
    queued: ["排队等待中", "blue"],
    running: ["检查进行中", "blue"],
    completed: ["检查已完成", "green"],
    cancelled: ["已取消", "gray"],
    failed: ["检查中断", "failed"],
  };
  const [label, cls] = map[run.status] || [run.status, "gray"];
  return `<span class="pill ${cls}">${esc(label)}</span>`;
}

export const findingLevels = {
  red: ["废标风险", "red"],
  yellow: ["扣分提醒", "amber"],
  need_human: ["待人工确认", "blue"],
  check_failed: ["系统未完成检查", "failed"],
};

export function findingsSummaryPills(summary, run) {
  if (incomplete(run) && !summary?.check_failed) return runStatusBadge(run);
  if (!summary) return '<span class="pill gray">暂无汇总</span>';
  const levels = Object.entries(findingLevels);
  if (levels.every(([key]) => summary[key] === 0)) return '<span class="pill green">未发现问题</span>';
  return levels.map(([key, [label, color]]) =>
    `<span class="pill ${summary[key] === 0 ? "gray" : color}">${label} ${esc(summary[key] ?? 0)}</span>`).join(" ");
}

export function auditActionLabel(action) {
  return {
    upload: "上传文件",
    delete: "删除文件",
    lock: "锁定要点表",
    edit: "修改内容",
    addendum_sync: "同步招标变更",
    human_approve: "人工确认无问题",
    override: "判为系统判错",
    inherit: "沿用上一轮处理",
    cancel: "取消检查",
    role_change: "调整成员角色",
    data_purge: "结标清理",
  }[action] || action;
}

/**
 * 复用 PDF 上传、进度条、删除与封存组件（第 2 页招标文件与项目页投标文件共用）。
 */
export function mountPdfUploader(container, opts) {
  const state = {
    batchId: opts.batchId || null,
    projectId: null,
    stale: false,
    sealed: false,
    busy: false,
    items: (opts.initialDocs || []).map((d) => ({
      localId: d.id,
      name: d.file_name,
      status: "done",
      pct: 100,
      doc: d,
      error: null,
    })),
  };

  async function processFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length || state.sealed || needsRefresh()) return;
    if (state.busy) {
      toast("正在上传中，请稍候这一批传完再继续添加");
      return;
    }
    state.busy = true;
    renderWidget();
    try {
      if (!state.batchId) {
        const created = await opts.ensureBatch();
        state.batchId = created.batchId;
        state.projectId = created.projectId;
      }
      for (const file of files) {
        if (!container.isConnected) return;
        const entry = {
          localId: `${Date.now()}-${Math.random()}`,
          name: file.name,
          size: file.size,
          status: "uploading",
          pct: 0,
          doc: null,
          error: null,
        };
        state.items.push(entry);
        renderWidget();
        try {
          const doc = await uploadDocument(state.batchId, file, (pct) => {
            entry.pct = pct;
            const bar = container.querySelector(`[data-bar="${entry.localId}"]`);
            const pctText = container.querySelector(`[data-pct="${entry.localId}"]`);
            if (bar) {
              bar.style.width = `${pct}%`;
              bar.parentElement?.setAttribute("aria-valuenow", String(pct));
            }
            if (pctText) pctText.textContent = `${pct}%`;
          });
          entry.status = "done";
          entry.pct = 100;
          entry.doc = doc;
          if (opts.onChanged) opts.onChanged(getUploadedDocs());
        } catch (err) {
          if (err.name === "AbortError") return;
          entry.status = err instanceof UploadUnconfirmedError ? "unconfirmed" : "error";
          entry.error = err.detail || err.message || "上传失败";
        }
        renderWidget();
      }
    } catch (err) {
      if (err.name === "AbortError") return;
      if (!state.batchId && !opts.canRetryBatch && uncertainWrite(err)) state.stale = true;
      toast(err.detail || err.message || "暂时无法上传文件，请稍后重试");
    } finally {
      state.busy = false;
      renderWidget();
    }
  }

  function getUploadedDocs() {
    return state.items.filter((x) => x.status === "done" && x.doc).map((x) => x.doc);
  }

  function needsRefresh() {
    return state.stale || state.items.some((item) => item.status === "unconfirmed");
  }

  function uncertainWrite(err) {
    return err instanceof ApiError &&
      (err.status < 300 || err.status >= 500 || [404, 408, 409].includes(err.status));
  }

  async function handleRemove(localId) {
    const idx = state.items.findIndex((x) => x.localId === localId);
    if (idx < 0 || state.busy || state.sealed || needsRefresh()) return;
    const item = state.items[idx];
    if (item.status === "error") {
      state.items.splice(idx, 1);
      renderWidget();
      return;
    }
    if (item.status === "done" && item.doc) {
      state.busy = true;
      renderWidget();
      try {
        await deleteDocument(item.doc.id);
        state.items.splice(idx, 1);
        if (opts.onChanged) opts.onChanged(getUploadedDocs());
      } catch (err) {
        if (err.name === "AbortError") return;
        if (uncertainWrite(err)) state.stale = true;
        toast(err.detail || err.message || "删除失败");
      } finally {
        state.busy = false;
        renderWidget();
      }
    }
  }

  async function handleSeal() {
    const uploaded = getUploadedDocs();
    if (!state.batchId || !uploaded.length || state.busy || state.sealed || needsRefresh()) return;
    const missing = state.items.filter((item) => item.status === "error");
    if (missing.length && !window.confirm(
      `以下 ${missing.length} 份文件未上传成功：\n${missing.map((item) => item.name).join("\n")}\n\n只封存已上传的 ${uploaded.length} 份文件吗？封存后不能再补传。`
    )) return;
    state.busy = true;
    renderWidget();
    try {
      await sealBatch(state.batchId, uploaded.map(doc => doc.id));
      dissolve(container.querySelector('[data-seal="1"]'));
      state.sealed = true;
      renderWidget();
      if (opts.onSealed) {
        await opts.onSealed({ batchId: state.batchId, docs: uploaded });
      }
    } catch (err) {
      if (err.name === "AbortError") return;
      if (!state.sealed && uncertainWrite(err)) state.stale = true;
      toast(err.detail || err.message || "封存失败");
      state.busy = false;
      renderWidget();
    }
  }

  function renderWidget() {
    const uploaded = getUploadedDocs();
    const mustRefresh = needsRefresh();
    const failedCount = state.items.filter((item) => item.status === "error").length;
    const totalPages = uploaded.reduce((sum, d) => sum + (d.page_count || 0), 0);
    const listHtml = state.items.map((item) => {
      if (item.status === "uploading") {
        return `
          <div class="file-item">
            <div>${fileIcon} ${esc(item.name)} <span class="muted">· ${formatBytes(item.size)}</span></div>
            <span class="pill blue" data-pct="${item.localId}">${item.pct}%</span>
            <div class="upload-progress">
              <div class="bar" role="progressbar" aria-label="上传进度" aria-valuenow="${item.pct}"><div data-bar="${item.localId}" style="width:${item.pct}%"></div></div>
            </div>
          </div>`;
      }
      if (item.status === "error" || item.status === "unconfirmed") {
        const uncertain = item.status === "unconfirmed";
        return `
          <div class="file-item">
            <div>
              <div>${fileIcon} ${esc(item.name)} <span class="pill red">${uncertain ? "待核对" : "未上传"}</span></div>
              <div class="hint" style="color:var(--red)">${esc(item.error)}</div>
            </div>
            ${uncertain || mustRefresh ? "" : `<button type="button" class="link" data-remove="${item.localId}">移除</button>`}
          </div>`;
      }
      return `
        <div class="file-item">
          <div>${fileIcon} ${esc(item.name)} <span class="muted">· ${item.doc.page_count} 页 · ${state.stale ? "待核对" : "已保存"}</span></div>
          ${state.sealed ? `<span class="pill green">已锁定清单</span>` : `<button type="button" class="link danger" data-remove="${item.localId}" ${state.busy || mustRefresh ? "disabled" : ""}>删除</button>`}
        </div>`;
    }).join("");

    container.innerHTML = `
      <div class="dropzone" data-drop="1" aria-busy="${state.busy}">
        <svg class="upload-symbol" width="34" height="34" viewBox="0 0 32 32" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M4 19v5q0 3 3 3h18q3 0 3-3v-5"/><path d="M16 20V4m-6 6 6-6 6 6"/>
        </svg>
        把 PDF 文件拖到这里，或
        <button type="button" class="link" data-pick="1" ${state.busy || state.sealed || mustRefresh ? "disabled" : ""}>选择 PDF 文件</button>
        <input type="file" accept=".pdf,application/pdf" multiple data-input="1" style="display:none">
        <div class="hint">${esc(opts.hint || "只接受 PDF，单文件上限 500 MB；可一次多选或分次添加。")}</div>
      </div>
      ${failedCount && !state.sealed ? `<div class="warn-box">有 ${failedCount} 份文件未上传成功，请核对文件清单后再封存。</div>` : ""}
      ${mustRefresh && !state.busy ? `<div role="alert" class="warn-box">${state.stale ? "文件清单可能已变化，请重新核对后再操作。" : "有文件可能已保存，请核对清单后再封存。"}
        ${state.projectId ? `<a href="#/projects/${encodeURIComponent(state.projectId)}">回到项目核对文件</a>`
          : '<button type="button" class="link" data-reload-files>刷新文件清单</button>'}</div>` : ""}
      ${state.items.length ? `<div class="file-list">${listHtml}</div>` : ""}
      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:14px;gap:12px;flex-wrap:wrap">
        <span class="hint" style="margin:0">${mustRefresh ? "请先核对文件清单" :
          uploaded.length ? `已传 ${uploaded.length} 份，共 ${totalPages} 页` : "请先上传至少 1 份有效 PDF"}</span>
        <div style="display:flex;gap:8px">
          ${opts.cancelButtonHtml || ""}
          <button type="button" class="primary" data-seal="1" ${!uploaded.length || state.busy || state.sealed || mustRefresh ? "disabled" : ""}>
            ${state.busy ? "处理中..." : esc(opts.sealLabel || "确认并封存")}
          </button>
        </div>
      </div>
    `;

    const input = container.querySelector('[data-input="1"]');
    const pickBtn = container.querySelector('[data-pick="1"]');
    const dropzone = container.querySelector('[data-drop="1"]');
    const sealBtn = container.querySelector('[data-seal="1"]');
    container.querySelector("[data-reload-files]")?.addEventListener("click", () => location.reload());

    if (pickBtn && input) {
      pickBtn.addEventListener("click", () => input.click());
      input.addEventListener("change", () => {
        if (input.files && input.files.length) processFiles(input.files);
        input.value = "";
      });
    }
    if (dropzone) {
      dropzone.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        if (!state.busy && !state.sealed && !needsRefresh()) dropzone.classList.add("dragover");
      });
      dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
      dropzone.addEventListener("drop", (ev) => {
        ev.preventDefault();
        dropzone.classList.remove("dragover");
        if (ev.dataTransfer?.files?.length) processFiles(ev.dataTransfer.files);
      });
    }
    container.querySelectorAll("[data-remove]").forEach((btn) => {
      btn.addEventListener("click", () => handleRemove(btn.getAttribute("data-remove")));
    });
    if (sealBtn) {
      sealBtn.addEventListener("click", handleSeal);
    }
  }

  renderWidget();
  return {
    getBatchId: () => state.batchId,
    getUploadedDocs,
    isBusy: () => state.busy,
  };
}

// 两处沿用新建项目的北京时间输入口径。
export function deadlinePrompt(project, job) {
  if (project.purged_at || project.bid_deadline || job?.status !== "completed" || !job.candidate_bid_deadline) return "";
  const local = new Date(Date.parse(job.candidate_bid_deadline) + 8 * 3600000).toISOString().slice(0, 19);
  return `<form id="deadlineForm" class="banner info stage-actions">
    <label>系统读到候选截标时间（北京时间）
      <input type="datetime-local" name="deadline" step="1" required value="${local}">
    </label>
    <button class="primary">确认截标时间</button>
    <span>如有出入，可直接修改后保存。</span>
  </form>`;
}

export function bindDeadline(root, project, signal, headerRoot = root) {
  const form = root.querySelector("#deadlineForm");
  form?.addEventListener("submit", async event => {
    event.preventDefault();
    const button = form.querySelector("button");
    if (button.disabled || signal.aborted) return;
    button.disabled = true;
    try {
      const local = form.elements.deadline.value;
      const iso = local.length === 16 ? `${local}:00+08:00` : `${local}+08:00`;
      const saved = await confirmBidDeadline(project.id, iso, signal);
      if (signal.aborted) return;
      project.bid_deadline = saved.bid_deadline;
      const heading = headerRoot.querySelector("#projectDeadline");
      const label = `截标时间：${formatBeijingTime(saved.bid_deadline)}`;
      if (heading) {
        heading.textContent = label;
        const dl = deadlineCountdown(saved.bid_deadline);
        let badge = heading.nextElementSibling;
        if (!badge?.classList?.contains("countdown")) {
          badge = document.createElement("span");
          heading.after(badge);
        }
        badge.className = dl.urgent ? "countdown urgent" : "countdown";
        badge.textContent = dl.text;
      }
      form.textContent = `已确认${label}（北京时间）`;
    } catch (err) {
      if (!signal.aborted) toast(err.detail || "保存失败，请重试");
      button.disabled = false;
    }
  });
}
