// 在首次绘制前只恢复外观偏好。禁用站点存储不影响当前窗口切换。
(() => {
  const root = document.documentElement;
  const key = 'bid-precheck.appearance';
  try {
    if (localStorage.getItem(key) === 'dark') root.dataset.theme = 'dark';
  } catch { /* 部分隐私模式不允许站点存储 */ }

  document.addEventListener('DOMContentLoaded', () => {
    // 小屏把账号动作收进独立面板。切页、按 Esc 或焦点离开时自动收起。
    const trigger = document.getElementById('accountKey');
    const menu = document.getElementById('identityBar');
    const open = () => trigger.getAttribute('aria-expanded') === 'true';
    const close = (restore = false) => {
      if (!open()) return;
      trigger.setAttribute('aria-expanded', 'false');
      if (restore) trigger.focus({ preventScroll: true });
    };
    trigger.addEventListener('click', () => trigger.setAttribute('aria-expanded', String(!open())));
    document.addEventListener('keydown', ev => { if (ev.key === 'Escape') close(true); });
    document.addEventListener('click', ev => {
      if (trigger.contains(ev.target)) return;
      if (!menu.contains(ev.target)) close();
      else if (ev.target.closest('button, a')) close(true);
    }, true);
    document.addEventListener('focusin', ev => {
      if (!menu.contains(ev.target) && ev.target !== trigger) close();
    });
    window.addEventListener('hashchange', () => close());
    matchMedia('(max-width: 840px)').addEventListener('change', () => close());

    const button = document.getElementById('themeKey');
    const describe = () => {
      button.title = root.dataset.theme === 'dark' ? '切换到浅色模式' : '切换到深色模式';
      button.setAttribute('aria-label', button.title);
    };
    describe();
    button.addEventListener('click', () => {
      const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
      root.dataset.theme = next;
      describe();
      try { localStorage.setItem(key, next); } catch { /* 本次选择仍生效 */ }
      if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
      document.querySelector('.theme-reflection')?.remove();
      const mirror = document.createElement('i');
      mirror.setAttribute('aria-hidden', 'true');
      mirror.className = 'theme-reflection';
      document.body.append(mirror);
      setTimeout(() => mirror.remove(), 540);
    });
  }, { once: true });
})();
