// 动画是单向反馈。路由、上传和表单提交都不等待动画完成。
function animateAllowed(el) {
  return el?.isConnected && typeof el.animate === 'function' &&
    !document.hidden && !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

// 页面只在路由完成时展开一次，不跟随进度轮询反复播放。
export function revealPage(root) {
  if (!animateAllowed(root)) return;
  const surface = root.querySelector('.page-head, .panel, .err-box');
  surface?.animate([
    { opacity: .4, transform: 'perspective(840px) translateY(9px) rotateX(-5deg)', transformOrigin: '50% 0' },
    { opacity: 1, transform: 'none', transformOrigin: '50% 0' },
  ], { duration: 280, easing: 'cubic-bezier(.2,.8,.25,1)' });
}

// 只使用原控件的几何位置，不截取任何业务文字、文件名或输入内容。
export function dissolve(el) {
  if (!animateAllowed(el)) return;
  const { left, top, width, height } = el.getBoundingClientRect();
  if (!width || !height) return;
  const strip = document.createElement('div');
  strip.className = 'ink-particles';
  strip.setAttribute('aria-hidden', 'true');
  strip.style.left = left + 'px';
  strip.style.top = top + 'px';
  document.body.appendChild(strip);
  for (let i = 0; i < 18; i++) {
    const dot = document.createElement('i');
    dot.style.left = width * (i + .5) / 18 + 'px';
    dot.style.top = height * (.25 + .45 * (i % 3) / 2) + 'px';
    strip.appendChild(dot);
    dot.animate([
      { opacity: .95, transform: 'scale(1)' },
      { opacity: 0, transform: `translate(${(i - 8) * 3}px, ${-18 - (i * 17) % 45}px) rotate(95deg) scale(.1)` },
    ], { duration: 430 + i % 5 * 34, delay: i * 4, easing: 'ease-out', fill: 'both' });
  }
  setTimeout(() => strip.remove(), 700);
}
