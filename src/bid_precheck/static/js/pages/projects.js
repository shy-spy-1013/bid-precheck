import { listProjects } from "../api.js";
import {
  DRILL_NOTICE,
  checkpointSetBadge,
  deadlineCountdown,
  esc,
  findingsSummaryPills,
  formatBeijingTime,
  roleLabel,
  runStatusBadge,
} from "../ui.js";

function deriveStageText(p) {
  if (p.purged_at) return "已结标 · 原文件已清理（只读）";
  const lr = p.latest_review_run;
  if (lr) {
    if (lr.cancel_requested_at && (lr.status === "queued" || lr.status === "running")) {
      return "交标前检查 · 正在取消";
    }
    if (lr.status === "queued" || lr.status === "running") return "交标前检查进行中";
    if (lr.status === "completed") return "交标前检查已完成";
    if (lr.status === "cancelled") return "上一轮检查已取消";
    if (lr.status === "failed") return "上一轮检查中断";
  }
  if (p.is_drill) return "演练项目 · 待上传投标文件练习";
  const tb = p.tender_batch;
  if (!tb) return "待上传招标文件";
  if (tb.status === "uploading") return "招标文件上传中，待封存清单";
  const cs = p.latest_checkpoint_set;
  if (!cs) return `招标文件已封存（共 ${tb.doc_count} 份 · ${tb.total_pages} 页）`;
  if (!cs.checkpoint_count) return "暂无可检查的要点";
  if (cs.status === "locked") return "要点表已锁定，可发起交标前检查";
  if (cs.status === "frozen_unlocked") return "要点表已冻结（未锁定）";
  return `要点表草稿（${cs.checkpoint_count} 条），待确认锁定`;
}

function tenderSummaryText(p) {
  if (p.is_drill) return "演练项目不需要上传招标文件";
  const tb = p.tender_batch;
  if (!tb) return "未上传";
  const st = tb.status === "sealed" ? "已封存" : "上传中";
  return `共 ${tb.doc_count} 份 · ${tb.total_pages} 页 · ${st}`;
}

function renderFormalCard(p) {
  const dl = p.bid_deadline ? deadlineCountdown(p.bid_deadline) : null;
  const lr = p.latest_review_run;
  let lastRunHtml = `<span class="muted">尚未检查</span>`;
  if (lr) {
    if (lr.status === "completed") {
      lastRunHtml = findingsSummaryPills(lr.findings_summary);
    } else {
      lastRunHtml = runStatusBadge(lr);
    }
  }
  return `
    <div class="card" data-open-project="${esc(p.id)}">
      <div class="title">
        <span>${esc(p.name)}</span>
        <span class="pill gray">${esc(roleLabel(p.my_role))}</span>
        ${p.purged_at ? `<span class="pill gray">已清理</span>` : ""}
      </div>
      <div class="meta">
        <span>截标时间：${p.bid_deadline ? esc(formatBeijingTime(p.bid_deadline)) : "未填写"}</span>
        ${dl ? `<span class="countdown ${dl.urgent ? "urgent" : ""}">${esc(dl.text)}</span>` : ""}
      </div>
      <div class="row"><span class="sub">招标文件</span><span>${esc(tenderSummaryText(p))}</span></div>
      <div class="row"><span class="sub">要点表</span><span>${checkpointSetBadge(p.latest_checkpoint_set)}</span></div>
      <div class="row"><span class="sub">当前阶段</span><span>${esc(deriveStageText(p))}</span></div>
      <div class="row"><span class="sub">最近一次检查</span><span class="result-counts">${lastRunHtml}</span></div>
    </div>
  `;
}

function renderDrillCard(p) {
  const lr = p.latest_review_run;
  return `
    <div class="card" data-open-project="${esc(p.id)}">
      <div class="title">
        <span>${esc(p.name)}</span>
        <span class="pill purple">演练</span>
        <span class="pill gray">${esc(roleLabel(p.my_role))}</span>
      </div>
      <div class="row"><span class="sub">当前状态</span><span>${lr ? runStatusBadge(lr) : `<span class="muted">还没开始</span>`}</span></div>
      ${lr && lr.status === "completed" ? `<div class="row"><span class="sub">最近结果</span><span class="result-counts">${findingsSummaryPills(lr.findings_summary)}</span></div>` : ""}
    </div>
  `;
}

export async function renderProjectsPage(root) {
  root.innerHTML = `<div class="muted" style="padding:40px;text-align:center">正在加载项目列表...</div>`;
  const projects = await listProjects();
  const formal = projects.filter((p) => !p.is_drill);
  const drills = projects.filter((p) => p.is_drill);

  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1>我的投标项目</h1>
        <div class="sub">按截标时间从近到远排列（未填截标时间的排在后面）</div>
      </div>
      <div style="display:flex;gap:8px">
        <button type="button" id="btnNewDrill">新建演练项目</button>
        <button type="button" class="primary" id="btnNewProject">＋ 新建项目</button>
      </div>
    </div>

    <div class="section-title">正式项目（${formal.length}）</div>
    ${formal.length
      ? `<div class="cards">${formal.map(renderFormalCard).join("")}</div>`
      : `<div class="panel muted" style="text-align:center;padding:36px">还没有参与的正式投标项目，点右上角「＋ 新建项目」开始。</div>`}

    <div class="section-title">演练项目（${drills.length} · ${DRILL_NOTICE}）</div>
    ${drills.length
      ? `<div class="cards">${drills.map(renderDrillCard).join("")}</div>`
      : `<div class="panel muted" style="text-align:center;padding:28px">暂无演练项目。</div>`}
  `;

  root.querySelector("#btnNewProject")?.addEventListener("click", () => {
    location.hash = "#/new";
  });
  root.querySelector("#btnNewDrill")?.addEventListener("click", () => {
    location.hash = "#/new-drill";
  });
  root.querySelectorAll("[data-open-project]").forEach((card) => {
    card.addEventListener("click", () => {
      location.hash = `#/projects/${card.getAttribute("data-open-project")}`;
    });
  });
}
