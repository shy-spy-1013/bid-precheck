import {
  addProjectMember, currentPageSignal, getProject, listProjectMembers, listTenantUsers,
  purgeProject, removeProjectMember, updateProjectMemberRole,
} from "../api.js";
import { esc, formatBeijingTime, roleLabel, toast } from "../ui.js";

const roleOptions = selected => ["tech", "commercial", "admin"].map(role =>
  `<option value="${role}" ${selected === role ? "selected" : ""}>${roleLabel(role)}</option>`).join("");
const contact = user => esc([user.department, user.email].filter(Boolean).join(" · ") || "—");
const writable = project => project.my_role === "admin" && !project.purged_at;

function membersPanel(members, candidates, admin) {
  return `<section class="panel members-panel">
    <div class="panel-head"><h2>项目成员（${members.length}）</h2></div>
    ${admin ? `<form id="addMember" class="stage-actions">
      <label>添加成员 <select id="memberUser" required>
        <option value="">${candidates.length ? "请选择同事" : "暂无可添加的同事"}</option>
        ${candidates.map(u => `<option value="${esc(u.id)}">${esc(u.display_name)} · ${contact(u)}</option>`).join("")}
      </select></label>
      <label>角色 <select id="memberRole">${roleOptions("tech")}</select></label>
      <button type="submit" class="primary" ${candidates.length ? "" : "disabled"}>添加成员</button>
    </form>` : ""}
    <div class="table-wrap"><table>
      <thead><tr><th>姓名</th><th>部门 / 邮箱</th><th>角色</th>${admin ? "<th>操作</th>" : ""}</tr></thead>
      <tbody>${members.map((m, index) =>
        `<tr><td data-label="姓名">${esc(m.display_name)}</td><td data-label="联系方式">${contact(m)}</td>
          ${admin ? `<td data-label="角色"><select aria-label="${esc(m.display_name)}的角色" data-role="${index}">${roleOptions(m.role)}</select></td>
            <td data-label="操作"><button class="danger" data-remove="${index}">移出成员</button></td>`
          : `<td data-label="角色">${esc(roleLabel(m.role))}</td>`}</tr>`).join("")}</tbody>
    </table></div><div id="memberError" role="alert"></div></section>`;
}

function purgePanel(project, result) {
  const pending = result?.physical_cleanup_pending;
  return `<section class="panel purge-panel"><h2>结标后清理文件</h2>
    <ul><li>清理后将永久删除原 PDF、解析文字、检索索引、报价明细及操作记录详情。</li>
      <li>操作记录主表与结论摘要保留。</li>
      <li>数据库自动备份保留期与外部大模型服务商留存规则按正式环境策略执行。</li></ul>
    ${project.purged_at ? `<div class="banner subdued">${pending ? "已标记清理" : "已完成结标清理"} ·
        ${esc(formatBeijingTime(project.purged_at))} · 项目只读</div>
        ${result ? `<p>已删除 ${esc(result.storage_deleted_count)} 个存储对象。</p>` : ""}
        ${pending ? '<div role="alert" class="err-box">已标记清理并遮蔽敏感内容，后台仍需完成剩余物理清理，请通知管理员核查</div>' : ""}`
      : !writable(project) ? '<p class="sub">只有项目负责人可以执行结标清理</p>' :
        `<form id="purgeForm"><label for="confirmName">请完整输入项目名称「<b>${esc(project.name)}</b>」</label>
          <div class="stage-actions"><input id="confirmName" autocomplete="off" required>
            <button id="purgeButton" type="submit" disabled>确认永久清理</button></div>
          <div id="purgeError" role="alert"></div></form>`}
  </section>`;
}

export async function renderProjectSettingsPage(root, projectId, ctx, signal = currentPageSignal()) {
  if (signal.aborted) return;
  root.innerHTML = '<p class="load-status" role="status">正在加载项目成员…</p>';
  const [project, members] = await Promise.all([getProject(projectId, signal), listProjectMembers(projectId, signal)]);
  if (signal.aborted) return;
  if (project.id !== projectId) throw new Error("项目信息不符，请返回项目重新选择");
  const admin = writable(project);
  const users = admin ? await listTenantUsers(signal) : [];
  if (signal.aborted) return;
  const existing = new Set(members.map(member => member.user_id));
  const candidates = users.filter(u => !existing.has(u.id));
  function draw(result) {
    root.innerHTML = `<div class="crumb"><a href="#/projects">我的投标项目</a> /
        <a href="#/projects/${esc(projectId)}">${esc(project.name)}</a> / 项目设置</div>
      <div class="page-head"><h1>项目成员与结标清理</h1></div>
      ${membersPanel(members, candidates, writable(project))}
      ${purgePanel(project, result)}`;
  }
  draw();
  if (!admin) return;

  const find = key => root.querySelector(key);
  const input = find("#confirmName"), button = find("#purgeButton");
  let busy = false;
  function validate() {
    button.disabled = busy || input.value !== project.name;
  }
  function lock(value) {
    busy = value;
    root.querySelectorAll(".members-panel select, .members-panel button, #confirmName").forEach(el => {
      el.disabled = value || (!candidates.length && el.type === "submit");
    });
    validate();
  }
  async function change(request, leaving = false) {
    if (busy || signal.aborted) return;
    lock(true);
    const error = find("#memberError");
    error.textContent = "";
    try {
      await request();
    } catch (err) {
      if (signal.aborted) return;
      error.textContent = err.detail || "无法修改成员，请刷新后重试";
      lock(false);
      return;
    }
    if (signal.aborted) return;
    toast("项目成员已更新");
    if (leaving) {
      location.hash = "#/projects";
      return;
    }
    try {
      await renderProjectSettingsPage(root, projectId, ctx, signal);
    } catch {
      if (!signal.aborted) root.innerHTML = '<div class="err-box">修改已保存，请刷新查看最新成员。</div>';
    }
  }
  find("#addMember").addEventListener("submit", ev => {
    ev.preventDefault();
    const user_id = find("#memberUser").value, role = find("#memberRole").value;
    if (user_id) return change(() => addProjectMember(projectId, { user_id, role }, signal));
  });
  root.querySelectorAll("[data-role]").forEach(select => select.addEventListener("change", () => {
    const member = members[select.dataset.role], role = select.value;
    select.value = member.role;
    if (role !== member.role) return change(() => updateProjectMemberRole(projectId, member.user_id, role, signal));
  }));
  root.querySelectorAll("[data-remove]").forEach(remove => remove.addEventListener("click", () => {
    const member = members[remove.dataset.remove];
    if (!window.confirm(`确认将「${member.display_name}」移出项目？移出后将无法访问本项目。`)) return;
    return change(() => removeProjectMember(projectId, member.user_id, signal), member.user_id === ctx.me?.user_id);
  }));
  input.addEventListener("input", validate);
  find("#purgeForm").addEventListener("submit", async ev => {
    ev.preventDefault();
    if (busy || signal.aborted || input.value !== project.name ||
        !window.confirm(`确认永久清理「${project.name}」？文件与敏感明细删除后无法恢复。`)) return;
    lock(true);
    try {
      const result = await purgeProject(projectId, input.value, signal);
      if (signal.aborted) return;
      project.purged_at = result.purged_at;
      draw(result);
    } catch (err) {
      if (signal.aborted) return;
      find("#purgeError").textContent = err.detail || "清理结果暂时无法确认，请刷新后查看";
      lock(false);
    }
  });
}
