// 所有页面请求共用当前页面的信号。切换项目或身份时，取消旧请求并丢弃已返回的旧响应。
let pageRequests = new AbortController();

export function beginPage() {
  pageRequests.abort();
  pageRequests = new AbortController();
  return pageRequests.signal;
}

export class ApiError extends Error {
  constructor(status, detail, traceId = null) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.traceId = traceId;
  }
}

// 请求已发出而保存结果不明，封存前需要重新读取服务端的文件清单。
export class UploadUnconfirmedError extends ApiError {}

function extractErrorDetail(payload, status, traceId) {
  let msg = "";
  if (payload && typeof payload.detail === "string") {
    msg = payload.detail;
  } else if (payload && Array.isArray(payload.detail)) {
    msg = payload.detail.map((item) => item?.msg || "参数填写有误").join("；");
  } else {
    msg = status >= 500 ? "系统出错，请稍后重试" : "操作未成功，请检查后重试";
  }
  if (status >= 500 && traceId) {
    msg += `（追踪号：${traceId}）`;
  }
  return msg;
}

export const currentPageSignal = () => pageRequests.signal;

// 表单、轮询和上传也可能在路由加载完成后遇到会话失效。
let onSessionExpired;
export function setSessionExpiredHandler(handler) {
  onSessionExpired = handler;
}

async function apiFetch(method, path, body, signal = currentPageSignal(), { fileFormat, validate } = {}) {
  signal.throwIfAborted();
  const opts = {
    signal,
    method,
    credentials: "same-origin",
    headers: {},
  };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let res, text;
  try {
    res = await fetch(path, opts);
    if (fileFormat && res.ok) {
      const blob = await res.blob();
      signal.throwIfAborted();
      const disposition = res.headers.get("Content-Disposition") || "";
      const name = /filename="?([^";]+)/i.exec(disposition)?.[1];
      return { blob, filename: name || `outline.${fileFormat}` };
    }
    text = await res.text();
  } catch {
    signal.throwIfAborted();
    throw new ApiError(0, "网络连接失败，请确认服务已启动");
  }
  const traceId = res.headers.get("X-Trace-Id");
  signal.throwIfAborted();
  let payload;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = undefined;
    }
  }
  if (!res.ok) {
    if (res.status === 401 && path !== "/api/auth/login") {
      onSessionExpired?.();
      signal.throwIfAborted();
    }
    const error = new ApiError(res.status, extractErrorDetail(payload, res.status, traceId), traceId);
    if (res.status === 409 && Array.isArray(payload?.conflicts)) error.conflicts = payload.conflicts;
    throw error;
  }
  if ((payload === undefined && res.status !== 204) || (validate && !validate(payload))) {
    throw new ApiError(res.status, "未收到完整结果，请刷新页面核对后再操作", traceId);
  }
  return payload ?? null;
}

export function uploadDocument(batchId, file, onProgress) {
  return new Promise((resolve, reject) => {
    const { signal } = pageRequests;
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    let idleTimer;
    let finished = false;
    function cleanup() {
      finished = true;
      clearTimeout(idleTimer);
      signal.removeEventListener("abort", abort);
    }
    // 大文件按最后一次传输进度计时。断线时服务端可能已保存，不自动重传。
    function watchProgress() {
      clearTimeout(idleTimer);
      idleTimer = setTimeout(() => {
        cleanup();
        reject(new UploadUnconfirmedError(0, "上传超时，请刷新文件清单核对是否已保存"));
        xhr.abort();
      }, 300_000);
    }
    xhr.onloadend = cleanup;
    xhr.open("PUT", `/api/batches/${encodeURIComponent(batchId)}/documents`);
    xhr.withCredentials = true;
    xhr.setRequestHeader("X-File-Name", encodeURIComponent(file.name));
    xhr.setRequestHeader("Content-Type", "application/pdf");

    xhr.upload.onprogress = (ev) => {
      if (finished || signal.aborted) return;
      watchProgress();
      if (!onProgress) return;
      if (ev.lengthComputable && ev.total > 0) {
        onProgress(Math.min(99, Math.round((ev.loaded / ev.total) * 100)), ev.loaded, ev.total);
      } else {
        onProgress(50, ev.loaded, file.size || 0);
      }
    };

    xhr.onload = () => {
      if (finished) return;
      if (!signal.aborted && xhr.status === 401) onSessionExpired?.();
      if (signal.aborted) return reject(signal.reason);
      const traceId = xhr.getResponseHeader("X-Trace-Id");
      let payload = null;
      if (xhr.responseText) {
        try {
          payload = JSON.parse(xhr.responseText);
        } catch {
          payload = null;
        }
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        if (typeof payload?.id !== "string" || !payload.id.trim() ||
            !Number.isInteger(payload.page_count) || payload.page_count < 1) {
          return reject(new UploadUnconfirmedError(xhr.status, "未收到完整的文件信息，请刷新文件清单核对是否已保存", traceId));
        }
        if (onProgress) onProgress(100, file.size, file.size);
        resolve(payload);
      } else {
        const Failure = xhr.status >= 500 || xhr.status === 0 || xhr.status === 408 ? UploadUnconfirmedError : ApiError;
        reject(new Failure(xhr.status, extractErrorDetail(payload, xhr.status, traceId), traceId));
      }
    };

    xhr.onerror = () => {
      reject(new UploadUnconfirmedError(0, "上传连接中断，请刷新文件清单核对是否已保存"));
    };
    xhr.onabort = () => {
      reject(signal.reason || new ApiError(0, "已取消上传"));
    };
    signal.addEventListener("abort", abort, { once: true });
    watchProgress();
    try {
      xhr.send(file);
    } catch {
      cleanup();
      reject(new ApiError(0, "未能开始上传，请检查网络连接"));
    }
  });
}

// ---------- 身份与开发期切换 ----------
export const getMe = () => apiFetch("GET", "/api/me");
export const loginWithPassword = (email, password) =>
  apiFetch("POST", "/api/auth/login", { email, password });
export const logout = () => apiFetch("POST", "/api/auth/logout");
export const changePassword = (oldPassword, newPassword) =>
  apiFetch("POST", "/api/auth/change-password", { old_password: oldPassword, new_password: newPassword });
export const listAdminUsers = signal => apiFetch("GET", "/api/admin/users", undefined, signal);
export const createAdminUser = (body, signal) => apiFetch("POST", "/api/admin/users", body, signal);
export const updateAdminUser = (userId, body, signal) =>
  apiFetch("PATCH", `/api/admin/users/${encodeURIComponent(userId)}`, body, signal);
export const resetAdminUserPassword = (userId, newPassword, signal) =>
  apiFetch("POST", `/api/admin/users/${encodeURIComponent(userId)}/reset-password`, { new_password: newPassword }, signal);
export const getDevIdentities = () => apiFetch("GET", "/api/dev/identities");
export const switchDevIdentity = (key) => apiFetch("POST", "/api/dev/switch", { key });
export const seedDevCheckpointSet = (projectId, body = { locked: false, with_ceiling: false }) =>
  apiFetch("POST", `/api/dev/projects/${encodeURIComponent(projectId)}/seed-checkpoint-set`, body);

// ---------- 项目、要点表与操作记录 ----------
function createWithId(path, body) {
  return apiFetch("POST", path, body, currentPageSignal(), {
    validate: row => typeof row?.id === "string" && row.id.trim() !== "",
  });
}

export const listProjects = () => apiFetch("GET", "/api/projects");
export const getProject = (projectId, signal) => apiFetch("GET", `/api/projects/${encodeURIComponent(projectId)}`, undefined, signal);
export const createProject = (body) => createWithId("/api/projects", body);
export const listCheckpointSets = (projectId, signal) =>
  apiFetch("GET", `/api/projects/${encodeURIComponent(projectId)}/checkpoint-sets`, undefined, signal);
export const listAuditLogs = (projectId, limit = 50, offset = 0, signal) =>
  apiFetch("GET", `/api/projects/${encodeURIComponent(projectId)}/audit-logs?limit=${limit}&offset=${offset}`, undefined, signal);

// ---------- 文件与逐页读取明细 ----------
export const listBatches = (projectId, signal) =>
  apiFetch("GET", `/api/projects/${encodeURIComponent(projectId)}/batches`, undefined, signal);
export const createBatch = (projectId, body) =>
  createWithId(`/api/projects/${encodeURIComponent(projectId)}/batches`, body);
export const sealBatch = (batchId, documentIds) =>
  apiFetch("POST", `/api/batches/${encodeURIComponent(batchId)}/seal`, { expected_document_ids: documentIds },
    currentPageSignal(), { validate: row => row?.id === batchId && row.status === "sealed" });
export const abortBatch = (batchId) => apiFetch("POST", `/api/batches/${encodeURIComponent(batchId)}/abort`);
export const deleteDocument = (documentId) =>
  apiFetch("DELETE", `/api/documents/${encodeURIComponent(documentId)}`, undefined, currentPageSignal(),
    { validate: row => row?.id === documentId && row.deleted === true });
export const getDocumentUrl = (documentId, signal) => apiFetch("GET", `/api/documents/${encodeURIComponent(documentId)}/url`, undefined, signal);
export const listDocumentPages = (documentId, runId) =>
  apiFetch("GET", `/api/documents/${encodeURIComponent(documentId)}/pages?run_id=${encodeURIComponent(runId)}`);
export const getDocumentPage = (documentId, pageNo, runId, signal) =>
  apiFetch("GET", `/api/documents/${encodeURIComponent(documentId)}/pages/${encodeURIComponent(pageNo)}` +
    (runId ? `?run_id=${encodeURIComponent(runId)}` : ""), undefined, signal);

// ---------- 交标前检查 ----------
export const listReviewRuns = (projectId, signal) =>
  apiFetch("GET", `/api/projects/${encodeURIComponent(projectId)}/review-runs`, undefined, signal);
export const createReviewRun = (projectId, body) =>
  apiFetch("POST", `/api/projects/${encodeURIComponent(projectId)}/review-runs`, body);
export const getReviewRun = (runId) => apiFetch("GET", `/api/review-runs/${encodeURIComponent(runId)}`);
export const cancelReviewRun = (runId) => apiFetch("POST", `/api/review-runs/${encodeURIComponent(runId)}/cancel`);

// ---------- 招标文件拆解与要点核对 ----------
const projectPath = id => `/api/projects/${encodeURIComponent(id)}`;
const jobPath = id => `/api/tender-extractions/${encodeURIComponent(id)}`;
const setPath = id => `/api/checkpoint-sets/${encodeURIComponent(id)}`;

export const createTenderExtraction = (projectId, batchId = null, signal) =>
  apiFetch("POST", `${projectPath(projectId)}/tender-extractions`, { batch_id: batchId }, signal);
export const listTenderExtractions = (projectId, signal) =>
  apiFetch("GET", `${projectPath(projectId)}/tender-extractions`, undefined, signal);
export const getTenderExtraction = (jobId, signal) =>
  apiFetch("GET", jobPath(jobId), undefined, signal);
export const cancelTenderExtraction = (jobId, signal) =>
  apiFetch("POST", `${jobPath(jobId)}/cancel`, undefined, signal);
export const confirmBidDeadline = (projectId, bidDeadline, signal) =>
  apiFetch("POST", `${projectPath(projectId)}/bid-deadline/confirm`, { bid_deadline: bidDeadline }, signal);
export const getCheckpointSet = (setId, signal) =>
  apiFetch("GET", setPath(setId), undefined, signal);
export const addCheckpoint = (setId, body, signal) =>
  apiFetch("POST", `${setPath(setId)}/checkpoints`, body, signal);
export const editCheckpoint = (checkpointId, body, signal) =>
  apiFetch("PATCH", `/api/checkpoints/${encodeURIComponent(checkpointId)}`, body, signal);
export const confirmPendingCheckpoints = (setId, expectedLockVersion, signal) =>
  apiFetch("POST", `${setPath(setId)}/confirm-pending`, { expected_lock_version: expectedLockVersion }, signal);
export const setQuoteRequirement = (setId, version, value, signal) =>
  apiFetch("PATCH", `${setPath(setId)}/quote-requirement`,
    { expected_lock_version: version, quote_requirement: value }, signal);
export const lockCheckpointSet = (setId, expectedLockVersion, signal) =>
  apiFetch("POST", `${setPath(setId)}/lock`, { expected_lock_version: expectedLockVersion }, signal);
export const copyCheckpointSetDraft = (setId, signal) =>
  apiFetch("POST", `${setPath(setId)}/copy-draft`, undefined, signal);
export const getProjectOutline = (projectId, signal) =>
  apiFetch("GET", `${projectPath(projectId)}/outline`, undefined, signal);
export const exportOutlineFile = (projectId, format, signal) =>
  apiFetch("GET", `${projectPath(projectId)}/outline/export?format=${encodeURIComponent(format)}`, undefined, signal, { fileFormat: format });

const proposalPath = id => `/api/addendum-proposals/${encodeURIComponent(id)}`;
const changeJobPath = id => `/api/addendum-jobs/${encodeURIComponent(id)}`;
export const createAddendumProposal = (id, batchId, signal) =>
  apiFetch("POST", `${projectPath(id)}/addendum-proposals`, { batch_id: batchId }, signal);
export const listAddendumJobs = (id, signal) =>
  apiFetch("GET", `${projectPath(id)}/addendum-jobs`, undefined, signal);
export const getAddendumJob = (id, signal) => apiFetch("GET", changeJobPath(id), undefined, signal);
export const cancelAddendumJob = (id, signal) => apiFetch("POST", `${changeJobPath(id)}/cancel`, undefined, signal);
export const listAddendumProposals = (id, signal) =>
  apiFetch("GET", `${projectPath(id)}/addendum-proposals`, undefined, signal);
export const getAddendumProposal = (id, signal) => apiFetch("GET", proposalPath(id), undefined, signal);
export const applyAddendumProposal = (id, decisions, signal) =>
  apiFetch("POST", `${proposalPath(id)}/apply`, { decisions }, signal);
export const rejectAddendumProposal = (id, signal) =>
  apiFetch("POST", `${proposalPath(id)}/reject`, undefined, signal);

// ---------- 检查结果、改稿与项目设置 ----------
const runPath = id => `/api/review-runs/${encodeURIComponent(id)}`;
const memberPath = (id, userId) => `${projectPath(id)}/members/${encodeURIComponent(userId)}`;

export const getReviewRunResults = (runId, signal = currentPageSignal()) =>
  apiFetch("GET", `${runPath(runId)}/results`, undefined, signal);
export const updateFindingDisposition = (findingId, body, signal = currentPageSignal()) =>
  apiFetch("PATCH", `/api/review-findings/${encodeURIComponent(findingId)}/disposition`, body, signal);
export const batchUpdateFindingDisposition = (runId, body, signal = currentPageSignal()) =>
  apiFetch("POST", `${runPath(runId)}/findings/batch-disposition`, body, signal);
export const getInheritPreview = (runId, signal = currentPageSignal()) =>
  apiFetch("GET", `${runPath(runId)}/inherit-preview`, undefined, signal);
export const applyInherit = (runId, findingIds, signal = currentPageSignal()) =>
  apiFetch("POST", `${runPath(runId)}/inherit`, findingIds == null ? {} : { finding_ids: findingIds }, signal);
export const listProjectMembers = (projectId, signal = currentPageSignal()) =>
  apiFetch("GET", `${projectPath(projectId)}/members`, undefined, signal);
export const listTenantUsers = (signal = currentPageSignal()) =>
  apiFetch("GET", "/api/tenant/users", undefined, signal);
export const addProjectMember = (projectId, body, signal = currentPageSignal()) =>
  apiFetch("POST", `${projectPath(projectId)}/members`, body, signal);
export const updateProjectMemberRole = (projectId, userId, role, signal = currentPageSignal()) =>
  apiFetch("PATCH", memberPath(projectId, userId), { role }, signal);
export const removeProjectMember = (projectId, userId, signal = currentPageSignal()) =>
  apiFetch("DELETE", memberPath(projectId, userId), undefined, signal);
export const purgeProject = (projectId, confirmProjectName, signal = currentPageSignal()) =>
  apiFetch("POST", `${projectPath(projectId)}/purge`, { confirm_project_name: confirmProjectName }, signal);
