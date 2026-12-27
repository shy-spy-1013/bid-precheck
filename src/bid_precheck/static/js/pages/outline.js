import { currentPageSignal, exportOutlineFile, getProject, getProjectOutline } from "../api.js";
import { esc, toast } from "../ui.js";

export async function renderOutlinePage(root, projectId, ctx, signal = currentPageSignal()) {
  if (signal.aborted) return;
  root.innerHTML = '<div class="load-status" role="status">正在加载投标文件目录…</div>';
  const [project, outline] = await Promise.all([
    getProject(projectId, signal), getProjectOutline(projectId, signal),
  ]);
  if (signal.aborted) return;
  const base = `#/projects/${encodeURIComponent(projectId)}`;
  const chapters = outline?.chapters || [];
  const disabled = chapters.length ? "" : "disabled";
  root.innerHTML = `
    <div class="crumb"><a href="${base}">返回项目详情</a> / 投标文件目录</div>
    <div class="page-head"><h1>${esc(project.name)} · 投标文件目录</h1>
      <a href="${base}/checkpoints">查看要点表 →</a></div>
    <section class="panel">
      <div class="panel-head"><h2>共 ${chapters.length} 章</h2>
        <div class="stage-actions">
          <button data-export="docx" class="primary" ${disabled}>导出 Word（.docx）</button>
          <button data-export="md" ${disabled}>导出 Markdown（.md）</button>
        </div>
      </div>
      <div class="banner info">目录结构按招标文件自动整理，如需微调请导出 Word 后离线修改</div>
      ${chapters.length ? `<ol class="outline-list">${chapters.map(item => `
        <li><div class="stage-actions"><b>${esc(item.title)}</b>
          <span class="pill blue">${item.owner_role === "tech" ? "技术部分" : "商务部分"}</span>
          <span class="pill ${item.required === false ? "gray" : "green"}">${item.required === false ? "选填" : "必备"}</span>
        </div><div class="hint">招标原文 · ${esc(item.file_name || "招标文件")} 第 ${esc(item.source_page)} 页</div></li>
      `).join("")}</ol>` : '<div class="warn-box">尚未生成投标文件目录，请先在项目页完成招标文件拆解</div>'}
    </section>`;

  root.querySelectorAll("[data-export]").forEach(button => {
    button.addEventListener("click", async () => {
      if (button.disabled || !chapters.length || signal.aborted) return;
      button.disabled = true;
      try {
        const { blob, filename } = await exportOutlineFile(projectId, button.dataset.export, signal);
        if (signal.aborted) return;
        const link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      } catch (err) {
        if (!signal.aborted) toast(err.detail || "导出失败，请重试");
      } finally {
        button.disabled = false;
      }
    });
  });
}
