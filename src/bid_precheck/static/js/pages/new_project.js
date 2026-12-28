import { ApiError, createBatch, createProject, listBatches } from "../api.js";
import { DRILL_NOTICE, fileIcon, esc, mountPdfUploader, toast } from "../ui.js";

function toBeijingIso(localValue) {
  const v = (localValue || "").trim();
  if (!v) return null;
  return v.length === 16 ? `${v}:00+08:00` : `${v}+08:00`;
}

function projectMayExist(err) {
  return err instanceof ApiError && (err.status >= 500 || err.status < 300 || err.status === 408);
}

const checkProjects = '没收到新建项目的确认，请先<a href="#/projects">回到我的投标项目核对</a>，避免重复新建。';

export async function renderNewProjectPage(root) {
  let createdProjectId = null;
  let createdBatchId = null;
  let sealedInfo = null;

  function renderDoneView() {
    const { projectName, docs } = sealedInfo;
    const totalPages = docs.reduce((sum, d) => sum + (d.page_count || 0), 0);
    root.innerHTML = `
      <div class="crumb"><a href="#/projects">我的投标项目</a> / ${esc(projectName)} / 上传完成</div>
      <div class="panel uploaded-panel">
        <h2><svg width="23" height="23" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
          <circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/></svg>招标文件已上传并封存</h2>
        <div class="banner info" style="margin-top:12px">
          已保存 <b>${docs.length}</b> 份招标文件（共 <b>${totalPages}</b> 页），文件清单已封存。
          <br>进入项目工作台即可拆解招标文件，核对要点表并导出投标文件目录。
        </div>
        <div class="file-list">
          ${docs.map((d) => `<div class="file-item"><span>${fileIcon} ${esc(d.file_name)} <span class="muted">· ${d.page_count} 页</span></span><span class="pill green">已保存</span></div>`).join("")}
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:18px">
          <button type="button" id="btnBackProjects">返回项目列表</button>
          <button type="button" class="primary" id="btnGoDetail">进入项目工作台 →</button>
        </div>
      </div>
    `;
    root.querySelector("#btnBackProjects")?.addEventListener("click", () => {
      location.hash = "#/projects";
    });
    root.querySelector("#btnGoDetail")?.addEventListener("click", () => {
      location.hash = `#/projects/${createdProjectId}`;
    });
  }

  root.innerHTML = `
    <div class="crumb"><a href="#/projects">我的投标项目</a> / 新建项目</div>
    <div class="page-head">
      <div>
        <h1>新建项目</h1>
        <div class="sub">先填项目信息并上传招标文件 PDF；确认封存后进入项目工作台。</div>
      </div>
    </div>
    <div class="panel">
      <div class="grid2">
        <div class="form-row">
          <label class="lbl" for="npName">项目名称（必填）</label>
          <input id="npName" style="width:100%" maxlength="200" placeholder="例如：某单位网络安全设备采购项目">
        </div>
        <div class="form-row">
          <label class="lbl" for="npDeadline">截标时间（可选，按北京时间填写）</label>
          <input id="npDeadline" type="datetime-local" style="width:100%">
        </div>
      </div>
      <div class="form-row">
        <label class="lbl">招标文件（可一次上传多个 PDF：招标正文、附件等）</label>
        <div id="npVerify" class="warn-box" role="alert" hidden></div>
        <div id="tenderUploader"></div>
      </div>
    </div>
  `;

  const nameInput = root.querySelector("#npName");
  const deadlineInput = root.querySelector("#npDeadline");
  const uploaderHost = root.querySelector("#tenderUploader");
  const verify = root.querySelector("#npVerify");

  function requireProjectCheck() {
    verify.innerHTML = createdProjectId
      ? `请先<a href="#/projects/${encodeURIComponent(createdProjectId)}">回到项目核对文件</a>，确认招标文件的上传情况。`
      : checkProjects;
    verify.hidden = false;
    uploaderHost.hidden = true;
    throw new Error("请先核对项目和文件清单");
  }

  mountPdfUploader(uploaderHost, {
    canRetryBatch: true,
    hint: "只接受无打开密码的 PDF，单文件上限 500 MB；开始上传第一份文件时自动创建项目。",
    sealLabel: "确认并封存招标文件",
    cancelButtonHtml: `<button type="button" id="btnCancelNew">取消</button>`,
    ensureBatch: async () => {
      if (!verify.hidden) requireProjectCheck();
      if (createdBatchId) return { projectId: createdProjectId, batchId: createdBatchId };
      const name = nameInput.value.trim();
      if (!name) {
        nameInput.focus();
        throw new Error("请先填写项目名称再上传招标文件");
      }
      if (!createdProjectId) {
        try {
          const proj = await createProject({
            name,
            is_drill: false,
            bid_deadline: toBeijingIso(deadlineInput.value),
          });
          createdProjectId = proj.id;
        } catch (err) {
          if (projectMayExist(err)) requireProjectCheck();
          throw err;
        }
        nameInput.disabled = true;
        deadlineInput.disabled = true;
      } else {
        // 上次创建上传记录时可能仅丢失回执。只续传空记录，已有文件须重新展示再确认。
        const batches = await listBatches(createdProjectId);
        if (!Array.isArray(batches) || batches.some(b => !b?.batch_type)) requireProjectCheck();
        const active = batches.filter(b => b.batch_type === "tender_init" && b.status !== "aborted");
        if (active.length > 1) requireProjectCheck();
        const [existing] = active;
        if (existing) {
          if (existing.status !== "uploading" || typeof existing.id !== "string" || !existing.id.trim()
              || !Array.isArray(existing.documents) || existing.documents.length !== 0) {
            requireProjectCheck();
          }
          createdBatchId = existing.id;
          return { projectId: createdProjectId, batchId: createdBatchId };
        }
      }
      const batch = await createBatch(createdProjectId, { batch_type: "tender_init" });
      createdBatchId = batch.id;
      return { projectId: createdProjectId, batchId: createdBatchId };
    },
    onSealed: async ({ docs }) => {
      sealedInfo = { projectName: nameInput.value.trim(), docs };
      toast("招标文件已封存");
      renderDoneView();
    },
  });

  uploaderHost.addEventListener("click", (ev) => {
    if (ev.target?.id === "btnCancelNew") {
      location.hash = "#/projects";
    }
  });
}

export async function renderNewDrillPage(root) {
  root.innerHTML = `
    <div class="crumb"><a href="#/projects">我的投标项目</a> / 新建演练项目</div>
    <div class="page-head">
      <div>
        <h1>新建演练项目</h1>
        <div class="sub">演练项目建好后不能转为正式项目；要转正式，只能重新新建。</div>
      </div>
    </div>
    <div class="panel">
      <div class="form-row">
        <label class="lbl" for="ndName">演练项目名称（必填）</label>
        <input id="ndName" style="width:100%" maxlength="200" placeholder="例如：政务云扩容练习">
      </div>
      <div class="warn-box">
        ${DRILL_NOTICE}。演练不计入正式操作记录，无需上传招标文件。
      </div>
      <div id="ndVerify" class="warn-box" role="alert" hidden></div>
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:16px">
        <button type="button" id="btnCancelDrill">取消</button>
        <button type="button" class="primary" id="btnCreateDrill" disabled>创建演练项目</button>
      </div>
    </div>
  `;

  const input = root.querySelector("#ndName");
  const submitBtn = root.querySelector("#btnCreateDrill");
  const verify = root.querySelector("#ndVerify");
  input.addEventListener("input", () => {
    submitBtn.disabled = input.disabled || !input.value.trim();
  });
  root.querySelector("#btnCancelDrill")?.addEventListener("click", () => {
    location.hash = "#/projects";
  });
  submitBtn.addEventListener("click", async () => {
    const name = input.value.trim();
    if (!name || submitBtn.disabled) return;
    input.disabled = submitBtn.disabled = true;
    try {
      const proj = await createProject({ name, is_drill: true });
      toast("演练项目已创建");
      location.hash = `#/projects/${proj.id}`;
    } catch (err) {
      if (err.name === "AbortError") return;
      if (projectMayExist(err)) {
        verify.innerHTML = checkProjects;
        verify.hidden = false;
        return;
      }
      toast(err.detail || err.message || "创建失败");
      input.disabled = submitBtn.disabled = false;
    }
  });
}
