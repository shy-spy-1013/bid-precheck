import {
  createAdminUser, currentPageSignal, listAdminUsers, resetAdminUserPassword, updateAdminUser,
} from "../api.js";
import { closeDialog, esc, openDialog, toast } from "../ui.js";

const heading = `<div class="crumb"><a href="#/projects">返回我的投标项目</a></div>
  <div class="page-head"><h1>企业账号管理</h1></div>`;
const denied = `${heading}<section class="panel">
  <p>仅企业管理员可访问此页面</p>
  <a class="result-link" href="#/projects">返回我的投标项目</a>
</section>`;

function passwordError(password) {
  if (!password.trim()) return "请输入密码，不能全为空格";
  return Array.from(password).length < 8 ? "密码至少需要 8 位" : "";
}

export function openAccountDialog({
  title, description, mode, signal, submit, success, onSaved, onForbidden,
}) {
  if (signal.aborted) return;
  openDialog(`<form id="accountDialog" method="post" novalidate role="dialog" aria-labelledby="accountTitle">
    <h2 id="accountTitle">${esc(title)}</h2>
    ${description ? `<p class="sub">${esc(description)}</p>` : ""}
    ${mode === "confirm" ? "" : `<div class="account-form">
      ${mode === "change" ? `<label>原密码<input name="oldPassword" type="password" autocomplete="current-password" required></label>` : ""}
      <label>新密码（至少 8 位）<input name="newPassword" type="password" autocomplete="new-password" minlength="8" required></label>
      <label>确认新密码<input name="confirmPassword" type="password" autocomplete="new-password" required></label>
    </div>`}
    <div role="alert"></div>
    <div class="foot">
      <button type="button">取消</button>
      <button type="submit" class="primary">${mode === "confirm" ? "确认" : "保存"}</button>
    </div>
  </form>`);
  const form = document.getElementById("accountDialog");
  const cancel = form.querySelector('[type="button"]'), save = form.querySelector('[type="submit"]');
  const error = form.querySelector('[role="alert"]');
  cancel.addEventListener("click", closeDialog);
  form.querySelector("input")?.focus();
  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    if (save.disabled || signal.aborted || !form.isConnected) return;
    const { oldPassword, newPassword, confirmPassword } = form.elements;
    error.textContent = "";
    if (mode !== "confirm") {
      error.textContent = (oldPassword && !oldPassword.value.trim() && "请输入原密码")
        || passwordError(newPassword.value)
        || (!confirmPassword.value && "请再次输入新密码")
        || (newPassword.value !== confirmPassword.value && "两次输入的新密码不一致") || "";
      if (error.textContent) return;
    }
    save.disabled = cancel.disabled = true;
    try {
      await submit(oldPassword?.value, newPassword?.value);
    } catch (err) {
      if (signal.aborted) return;
      if (err.status === 403 && onForbidden) return onForbidden();
      error.textContent = err.detail || "操作未成功，请重试";
      save.disabled = cancel.disabled = false;
      return;
    }
    if (signal.aborted) return;
    if (form.isConnected) closeDialog();
    if (success) toast(success);
    return onSaved?.();
  });
}

const createForm = `<section class="panel">
  <h2>新增成员</h2>
  <form id="createUser" class="account-form" method="post" novalidate>
    <label>姓名<input name="display_name" required autocomplete="off"></label>
    <label>邮箱<input type="email" name="email" required autocomplete="off"></label>
    <label>部门（选填）<input name="department" autocomplete="off"></label>
    <label>账号角色<select name="role">
      <option value="member">普通成员</option><option value="admin">企业管理员</option>
    </select></label>
    <label>初始密码（至少 8 位）<input name="password" type="password" minlength="8" autocomplete="new-password" required></label>
    <button class="primary" type="submit">新增成员</button>
    <div role="alert"></div>
  </form>
</section>`;

function userRow(user, index, self) {
  const admin = user.is_tenant_admin, active = user.status === "active";
  return `<tr>
    <td data-label="姓名">${esc(user.display_name)} ${self ? '<span class="pill blue">我</span>' : ""}</td>
    <td data-label="邮箱">${esc(user.email || "—")}</td><td data-label="部门">${esc(user.department || "—")}</td>
    <td data-label="角色">${admin ? '<span class="pill blue">企业管理员</span>' : '<span class="pill gray">普通成员</span>'}</td>
    <td data-label="状态">${active ? '<span class="pill green">在职</span>' : '<span class="pill gray">已停用</span>'}</td>
    <td data-label="操作">
      <button class="link" data-user="${index}" data-action="role">${admin ? "转为普通成员" : "设为管理员"}</button>
      <button class="link" data-user="${index}" data-action="status"${self ? ' disabled title="不能停用当前登录账号"' : ""}>${active ? "停用" : "重新启用"}</button>
      <button class="link" data-user="${index}" data-action="reset">重置密码</button>
    </td>
  </tr>`;
}

export async function renderAdminUsersPage(root, ctx, signal = currentPageSignal()) {
  if (signal.aborted) return;
  if (!ctx.me?.is_tenant_admin) {
    root.innerHTML = denied;
    return;
  }
  root.innerHTML = `${heading}${createForm}
    <section class="panel members-panel">
      <div class="panel-head"><h2>成员列表</h2></div>
      <div id="userList"></div>
    </section>`;
  const form = root.querySelector("#createUser"), list = root.querySelector("#userList");
  const me = ctx.me.user_id;
  let revision = 0;
  function loseAccess() {
    if (signal.aborted) return;
    revision++;
    closeDialog();
    ctx.onAdminAccessLost?.();
    root.innerHTML = denied;
  }

  async function refresh() {
    const request = ++revision;
    list.innerHTML = '<p class="load-status" role="status">正在加载成员列表…</p>';
    let users;
    try {
      users = await listAdminUsers(signal);
    } catch (err) {
      if (signal.aborted || request !== revision) return;
      if (err.status === 403) return loseAccess();
      list.innerHTML = `<div class="err-box">${esc(err.detail || "无法读取成员列表，请刷新重试")}</div>`;
      return;
    }
    if (signal.aborted || request !== revision) return;
    list.innerHTML = `<div class="table-wrap"><table>
      <thead><tr><th>姓名</th><th>邮箱</th><th>部门</th><th>角色</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${users.map((user, i) => userRow(user, i, user.id === me)).join("")}</tbody>
    </table></div>`;
    list.querySelectorAll("[data-user]").forEach(button => button.addEventListener("click", () => {
      if (button.disabled || signal.aborted || request !== revision) return;
      const { user, action } = button.dataset;
      edit(users[user], action, button.textContent);
    }));
  }

  function edit(user, action, title) {
    const self = user.id === me;
    const target = [user.display_name, user.email].filter(Boolean).join(" · ");
    const common = { title, signal, onForbidden: loseAccess };
    if (action === "reset") {
      openAccountDialog({
        ...common, mode: "reset",
        description: `为「${target}」重置密码后，${self ? "你" : "该成员"}需要重新登录。`,
        submit: (_, password) => resetAdminUserPassword(user.id, password, signal),
        success: self ? null : "密码已重置，该成员需重新登录",
        onSaved: self ? ctx.onOwnPasswordReset : null,
      });
      return;
    }
    const role = action === "role";
    if (!role && self) return;
    const change = role ? { is_tenant_admin: !user.is_tenant_admin }
      : { status: user.status === "active" ? "disabled" : "active" };
    const question = role ? `确定将「${target}」${title}吗？` : `确定${title}「${target}」的账号吗？`;
    openAccountDialog({
      ...common, mode: "confirm",
      description: question + (self ? "你将无法再管理企业账号。" : ""),
      submit: () => updateAdminUser(user.id, change, signal),
      success: role ? "账号角色已更新" : "账号状态已更新",
      onSaved: self ? loseAccess : refresh,
    });
  }

  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    const button = form.querySelector("button"), error = form.querySelector('[role="alert"]');
    if (button.disabled || signal.aborted || !form.isConnected) return;
    const fields = form.elements;
    const body = {
      display_name: fields.display_name.value.trim(), email: fields.email.value.trim(),
      department: fields.department.value.trim() || null, is_tenant_admin: fields.role.value === "admin",
      password: fields.password.value,
    };
    error.textContent = !body.display_name ? "请填写姓名"
      : !/^[^@\s]+@[^@\s]+$/.test(body.email) ? "请填写有效的邮箱地址" : passwordError(body.password);
    if (error.textContent) return;
    button.disabled = true;
    try {
      await createAdminUser(body, signal);
      if (signal.aborted || !form.isConnected) return;
      form.reset();
      toast("已新增成员");
      await refresh();
    } catch (err) {
      if (signal.aborted) return;
      if (err.status === 403) return loseAccess();
      error.textContent = err.detail || "新增成员失败，请重试";
    } finally {
      button.disabled = false;
    }
  });
  await refresh();
}
