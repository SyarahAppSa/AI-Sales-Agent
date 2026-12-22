/* ويدجت مفتاح: <script src="https://…/widget.js" async></script> */
(() => {
  if (window.__miftah) return;
  window.__miftah = 1;
  const base = new URL(document.currentScript.src).origin;
  const start = () => {
    const root = document.createElement('div').attachShadow ? document.createElement('div') : null;
    if (!root) return;
    const s = root.attachShadow({ mode: 'open' });
    s.innerHTML = `<style>
      button{position:fixed;inset-block-end:20px;right:20px;width:62px;height:62px;border-radius:50%;border:0;background:#7E3DFA;cursor:pointer;z-index:2147483000;display:grid;place-items:center;box-shadow:0 8px 24px rgba(27,21,48,.28)}
      button:hover{background:#5F25CC}button:focus-visible{outline:3px solid #C9B6F7;outline-offset:3px}
      svg{width:30px;height:30px;fill:none;stroke:#fff;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
      iframe{position:fixed;bottom:94px;right:20px;width:400px;height:min(680px,calc(100dvh - 114px));border:0;border-radius:20px;background:#fff;box-shadow:0 16px 48px rgba(27,21,48,.3);z-index:2147483000}
      iframe[hidden]{display:none}
      @media(max-width:520px){iframe{inset:0 0 auto 0;width:100%;height:calc(100dvh - 92px);border-radius:0 0 20px 20px}button{bottom:14px}}
    </style><button type="button" aria-label="تحدث مع مفتاح" aria-expanded="false"></button>`;
    const b = s.querySelector('button');
    const icon = open => { b.innerHTML = open ? '<svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18"/></svg>' : '<svg viewBox="0 0 24 24"><path d="M21 12a8 8 0 0 1-12 7l-6 2 2-5.500A8 8 0 1 1 21 12z"/></svg>'; b.setAttribute('aria-expanded', open); b.setAttribute('aria-label', open ? 'إغلاق مفتاح' : 'تحدث مع مفتاح'); };
    let f;
    const toggle = () => {
      if (!f) { f = document.createElement('iframe'); f.src = base + '/'; f.title = 'مفتاح من سيارة آب'; f.allow = 'microphone; autoplay; clipboard-write'; f.hidden = true; s.append(f); }
      f.hidden = !f.hidden; icon(!f.hidden);
    };
    b.onclick = toggle;
    s.addEventListener('keydown', e => { if (e.key === 'Escape' && f && !f.hidden) { toggle(); b.focus(); } });
    icon(false);
    document.body.append(root);
  };
  document.body ? start() : addEventListener('DOMContentLoaded', start);
})();
