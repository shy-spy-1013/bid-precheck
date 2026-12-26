import { beginPage, getDevIdentities, getMe, switchDevIdentity } from "./api.js";
import { renderNewDrillPage, renderNewProjectPage } from "./pages/new_project.js";
import { renderCheckpointsPage } from "./pages/checkpoints.js";
import { renderAddendumPage } from "./pages/addendum.js";
import { renderOutlinePage } from "./pages/outline.js";
import { renderProjectDetailPage } from "./pages/project_detail.js";
import { renderProjectsPage } from "./pages/projects.js";
import { renderRunProgressPage } from "./pages/run_progress.js";
import { renderRunResultsPage } from "./pages/run_results.js";
import { renderProjectSettingsPage } from "./pages/project_settings.js";
import { closeDialog, esc, toast } from "./ui.js";

const ctx = {
  me: null,
  devMode: false,
  identities: [],
};

let switching = false;

async function bootstrapAuth() {
  try {
    ctx.me = await getMe();
  } catch (err) {
    if (err.status === 401) {
      ctx.me = null;
    } else {
      throw err;
    }
  }
  try {
    ctx.identities = await getDevIdentities();
    ctx.devMode = true;
  } catch (err) {
    if (err.status === 404) {
      ctx.devMode = false;
      ctx.identities = [];
    } else {
      throw err;
    }
  }
}

function renderTopbar() {
  const devBadge = document.getElementById("devBadge");
  const bar = document.getElementById("identityBar");
  if (devBadge) {
    devBadge.style.display = ctx.devMode ? "inline-block" : "none";
  }
  if (!bar) return;

  if (ctx.devMode) {
    const curKey = ctx.identities.find((i) => i.user_id === ctx.me?.user_id)?.key || "";
    const opts = [
      `<option value="">-- 选择测试身份 --</option>`,
      ...ctx.identities.map((i) => `<option value="${esc(i.key)}" ${i.key === curKey ? "selected" : ""}>${esc(i.label)}</option>`),
    ].join("");
    bar.innerHTML = `<span>当前身份</span><select id="devIdentitySelect">${opts}</select>`;
    bar.querySelector("#devIdentitySelect")?.addEventListener("change", async (ev) => {
      const key = ev.target.value;
      if (!key) return;
      await handleSwitchIdentity(key);
    });
  } else if (ctx.me) {
    bar.innerHTML = `<span>${esc(ctx.me.tenant_name)} · ${esc(ctx.me.display_name)}</span>`;
  } else {
    bar.innerHTML = `<span class="muted">未登录</span>`;
  }
}

async function handleSwitchIdentity(key) {
  if (switching) return;
  switching = true;
  beginPage();
  closeDialog();
  document.querySelectorAll(".toast").forEach((el) => el.remove());
  ctx.me = null;
  document.getElementById("app").textContent = "正在切换身份…";
  document.getElementById("identityBar").textContent = "";
  try {
    const res = await switchDevIdentity(key);
    ctx.me = await getMe();
    toast(`已切换身份：${res.label}`);
  } catch (err) {
    toast(err.detail || err.message || "切换身份失败");
  } finally {
    switching = false;
    renderTopbar();
  }
  if (location.hash !== "#/projects") location.hash = "#/projects";
  else await route();
}

function renderUnauthenticated(root) {
  if (!ctx.devMode) {
    root.innerHTML = `
      <div class="panel" style="max-width:540px;margin:40px auto">
        <h2>需要登录后使用</h2>
        <div class="hint" style="font-size:13px;margin-top:8px">当前服务按正式环境运行，请先完成登录后访问工作台。</div>
      </div>
    `;
    return;
  }
  const btns = ctx.identities.map((i) =>
    `<button type="button" data-pick-identity="${esc(i.key)}">${esc(i.label)}</button>`
  ).join("");
  root.innerHTML = `
    <div class="panel" style="max-width:600px;margin:40px auto">
      <h2>选择开发期测试身份</h2>
      <div class="sub" style="margin-top:6px">本地开发模式：选择一个测试企业与人员进入工作台。</div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:16px">${btns}</div>
    </div>
  `;
  root.querySelectorAll("[data-pick-identity]").forEach((btn) => {
    btn.addEventListener("click", () => handleSwitchIdentity(btn.getAttribute("data-pick-identity")));
  });
}

async function route() {
  if (switching) return;
  const signal = beginPage();
  closeDialog();
  const root = document.getElementById("app");
  if (!root) return;

  if (!ctx.me) {
    renderUnauthenticated(root);
    return;
  }

  const hash = (location.hash || "#/projects").toLowerCase();
  try {
    if (hash === "#/projects" || hash === "" || hash === "#/") {
      await renderProjectsPage(root);
      return;
    }
    if (hash === "#/new") {
      await renderNewProjectPage(root);
      return;
    }
    if (hash === "#/new-drill") {
      await renderNewDrillPage(root);
      return;
    }
    const runMatch = hash.match(/^#\/projects\/([0-9a-f-]+)\/runs\/([0-9a-f-]+)(\/results)?$/i);
    if (runMatch) {
      const render = runMatch[3] ? renderRunResultsPage : renderRunProgressPage;
      await render(root, runMatch[1], runMatch[2], signal);
      return;
    }
    const projMatch = hash.match(/^#\/projects\/([0-9a-f-]+)(?:\/(checkpoints|outline|addendum|settings))?$/i);
    if (projMatch) {
      const render = { settings: renderProjectSettingsPage, checkpoints: renderCheckpointsPage, outline: renderOutlinePage, addendum: renderAddendumPage }[projMatch[2]?.toLowerCase()]
        || renderProjectDetailPage;
      await render(root, projMatch[1], ctx, signal);
      return;
    }
    location.hash = "#/projects";
  } catch (err) {
    if (signal.aborted) return;
    if (err.status === 401) {
      ctx.me = null;
      renderTopbar();
      renderUnauthenticated(root);
      return;
    }
    root.innerHTML = `
      <div class="crumb"><a href="#/projects">返回我的投标项目</a></div>
      <div class="err-box">${esc(err.detail || err.message || "页面加载失败")}</div>
    `;
  }
}

async function init() {
  const brand = document.getElementById("brandHome");
  if (brand) {
    brand.addEventListener("click", () => {
      location.hash = "#/projects";
    });
    brand.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") location.hash = "#/projects";
    });
  }
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeDialog();
  });
  window.addEventListener("hashchange", () => {
    route();
  });

  const root = document.getElementById("app");
  try {
    await bootstrapAuth();
    renderTopbar();
    await route();
  } catch (err) {
    if (root) {
      root.innerHTML = `<div class="err-box">${esc(err.detail || err.message || "初始化失败")}</div>`;
    }
  }
}

init();
