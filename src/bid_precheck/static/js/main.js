import {
  beginPage, changePassword, currentPageSignal, getDevIdentities, getMe, loginWithPassword,
  logout, setSessionExpiredHandler, switchDevIdentity,
} from "./api.js";
import { openAccountDialog, renderAdminUsersPage } from "./pages/admin_users.js";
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

import { dissolve, revealPage } from "./motion.js";

const ctx = {
  me: null,
  devMode: false,
  identities: [],
  onAdminAccessLost() {
    ctx.me.is_tenant_admin = false;
    renderTopbar();
  },
  onOwnPasswordReset: () => handleLogout(true),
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

  let identity = "";
  if (ctx.devMode) {
    const curKey = ctx.identities.find(i => i.user_id === ctx.me?.user_id)?.key;
    const opts = ctx.identities.map(i =>
      `<option value="${esc(i.key)}" ${i.key === curKey ? "selected" : ""}>${esc(i.label)}</option>`
    ).join("");
    identity = `<label for="devIdentitySelect">当前身份</label>
      <select id="devIdentitySelect"><option value="">${ctx.me && !curKey
        ? esc(ctx.me.tenant_name + " · " + ctx.me.display_name) : "选择测试身份"}</option>${opts}</select>`;
  } else if (ctx.me) {
    identity = `<span class="identity-name">${esc(ctx.me.tenant_name)} · ${esc(ctx.me.display_name)}</span>`;
  }
  bar.innerHTML = identity + (ctx.me ? `
    ${ctx.me.is_tenant_admin ? '<a href="#/admin/users">企业账号管理</a>' : ""}
    <button type="button" id="changePassword">修改密码</button>
    <button type="button" id="logout">退出登录</button>` : "");
  bar.querySelector("#devIdentitySelect")?.addEventListener("change", ev => {
    if (ev.target.value) return handleSwitchIdentity(ev.target.value);
  });
  bar.querySelector("#changePassword")?.addEventListener("click", () => openAccountDialog({
    title: "修改密码", mode: "change", signal: currentPageSignal(),
    submit: changePassword, success: "密码已修改",
  }));
  bar.querySelector("#logout")?.addEventListener("click", () => handleLogout());
}

function clearSessionView() {
  const signal = beginPage();
  closeDialog();
  document.querySelectorAll(".toast").forEach(el => el.remove());
  ctx.me = null;
  renderTopbar();
  renderUnauthenticated(document.getElementById("app"), signal);
}

setSessionExpiredHandler(() => {
  if (ctx.me && !switching) clearSessionView();
});

async function handleLogout(passwordReset = false) {
  if (switching) return;
  switching = true;
  beginPage();
  closeDialog();
  document.getElementById("app").textContent = "正在退出登录…";
  document.getElementById("identityBar").textContent = "";
  try {
    await logout();
  } catch (err) {
    if (!passwordReset && err.status !== 401) {
      switching = false;
      renderTopbar();
      await route();
      toast("退出未成功，请检查网络后重试");
      return;
    }
  }
  switching = false;
  clearSessionView();
  if (passwordReset) toast("密码已重置，该成员需重新登录");
}

function goToProjects() {
  if (location.hash !== "#/projects") location.hash = "#/projects";
  else return route();
}

async function handleSwitchIdentity(key) {
  if (switching) return;
  switching = true;
  beginPage();
  closeDialog();
  document.querySelectorAll(".toast").forEach(el => el.remove());
  document.getElementById("app").textContent = "正在切换身份…";
  document.getElementById("identityBar").textContent = "";
  try {
    // 邮箱登录的会话优先于测试身份，切换前先清除。
    if (ctx.me) await logout();
    ctx.me = null;
    const res = await switchDevIdentity(key);
    ctx.me = await getMe();
    toast(`已切换身份：${res.label}`);
  } catch (err) {
    toast(err.detail || "切换身份失败");
  } finally {
    switching = false;
    renderTopbar();
  }
  return goToProjects();
}

function renderUnauthenticated(root, signal) {
  const formHtml = `<form id="loginForm" class="account-form" method="post" novalidate>
    <label>邮箱<input type="email" name="email" autocomplete="username" placeholder="请输入邮箱" required></label>
    <label>密码<input type="password" name="password" autocomplete="current-password" placeholder="请输入密码" required></label>
    <div role="alert"></div>
    <button type="submit" class="primary">登录</button>
  </form>`;
  root.innerHTML = ctx.devMode ? `
    <section class="panel login-panel dev-login">
      <h1>选择测试身份</h1>
      <div class="stage-actions card-actions">${ctx.identities.map(i =>
        `<button type="button" data-pick-identity="${esc(i.key)}">${esc(i.label)}</button>`
      ).join("")}</div>
      <details><summary>使用邮箱和密码登录</summary>${formHtml}</details>
    </section>` : `
    <div class="login-layout">
      <div class="blueprint" aria-hidden="true">
        <img src="/static/review.svg" alt="" width="540" height="440">
        <div class="blueprint-legend"><span>拆解招标文件</span><i></i><span>核对要点</span><i></i><span>交标前检查</span></div>
      </div>
      <section class="login-panel">
        <h1>登录投标工作台</h1>
        <div class="sub">请使用企业分配的账号登录</div>
        ${formHtml}
      </section>
    </div>`;
  root.querySelectorAll("[data-pick-identity]").forEach(btn => {
    btn.addEventListener("click", () => handleSwitchIdentity(btn.dataset.pickIdentity));
  });
  const form = root.querySelector("#loginForm");
  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    if (switching || signal.aborted) return;
    const email = form.elements.email.value.trim(), password = form.elements.password.value;
    const error = form.querySelector('[role="alert"]');
    if (!email || !password.trim()) {
      error.textContent = "请填写邮箱和密码";
      return;
    }
    const button = form.querySelector("button");
    switching = button.disabled = true;
    button.textContent = "正在登录…";
    error.textContent = "";
    try {
      const me = await loginWithPassword(email, password);
      if (signal.aborted) return;
      ctx.me = me;
    } catch (err) {
      if (!signal.aborted) error.textContent = err.detail || "登录失败，请重试";
      return;
    } finally {
      switching = button.disabled = false;
      button.textContent = "登录";
    }
    dissolve(button);
    form.reset();
    renderTopbar();
    return goToProjects();
  });
}

async function route() {
  if (switching) return;
  const signal = beginPage();
  closeDialog();
  const root = document.getElementById("app");
  if (!root) return;

  if (!ctx.me) {
    renderUnauthenticated(root, signal);
    return;
  }

  const hash = (location.hash || "#/projects").toLowerCase();
  try {
    if (hash === "#/projects" || hash === "" || hash === "#/") {
      await renderProjectsPage(root);
      return;
    }
    if (hash === "#/admin/users") {
      await renderAdminUsersPage(root, ctx, signal);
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
      clearSessionView();
      return;
    }
    root.innerHTML = `
      <div class="crumb"><a href="#/projects">返回我的投标项目</a></div>
      <div class="err-box">${esc(err.detail || err.message || "页面加载失败")}</div>
    `;
  } finally {
    if (!signal.aborted) revealPage(root);
  }
}

async function init() {
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeDialog();
  });
  window.addEventListener("hashchange", () => {
    window.scrollTo?.({ top: 0, behavior: "instant" });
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
