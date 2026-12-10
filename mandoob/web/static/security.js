/* حماية العرض من جهة المتصفح — ردع واقعي، لا ادعاء بمنع مؤكد.
   على الويب لا توجد وسيلة موثوقة لمنع التصوير أو تسجيل الشاشة؛ المتاح: علامة مائية، تعتيم عند مغادرة النافذة،
   وتسجيل مؤشرات (PrintScreen/النسخ) كمخالفة للردع — بلا إيقاف تلقائي. المالك (owner) مُستثنى. */
(function () {
  "use strict";
  var P = window.SECPOLICY || {};
  if (P.owner) return; // المالك: لا علامة ولا تعتيم ولا مؤشرات

  function beacon(kind) {
    try {
      var fd = new FormData();
      fd.append("kind", kind);
      fd.append("page", location.pathname);
      if (navigator.sendBeacon) navigator.sendBeacon("/security/hint", fd);
      else fetch("/security/hint", { method: "POST", body: fd, keepalive: true, credentials: "same-origin" });
    } catch (e) {}
  }

  /* 1) التعتيم عند مغادرة النافذة أو فقد التركيز (يقلّل التقاط المحتوى في المعاينات والتسجيل) */
  if (P.blur) {
    var ov = document.createElement("div");
    ov.setAttribute("aria-hidden", "true");
    ov.style.cssText =
      "position:fixed;inset:0;z-index:2147483646;background:#0b0710;color:#fff;display:none;" +
      "align-items:center;justify-content:center;font:600 15px/1.6 Tahoma,Arial;text-align:center;padding:24px";
    ov.textContent = "المحتوى محمي — عُدّ إلى النافذة لمتابعة العرض";
    function show() { ov.style.display = "flex"; }
    function hide() { ov.style.display = "none"; }
    document.addEventListener("DOMContentLoaded", function () { document.body.appendChild(ov); });
    document.addEventListener("visibilitychange", function () { document.hidden ? show() : hide(); });
    window.addEventListener("blur", show);
    window.addEventListener("focus", hide);
  }

  /* 2) مؤشرات محاولات التصوير/النسخ — تسجيل فقط (مُقنّن في الخادم) */
  if (P.hints) {
    document.addEventListener("keyup", function (e) {
      if (e.key === "PrintScreen") beacon("screenshot");
    });
    document.addEventListener("keydown", function (e) {
      var k = (e.key || "").toLowerCase();
      if ((e.ctrlKey || e.metaKey) && (k === "p")) beacon("screenshot"); // طباعة/حفظ كـPDF
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && (k === "s" || k === "3" || k === "4" || k === "5")) beacon("screenshot");
    });
    document.addEventListener("copy", function (e) {
      try {
        var sel = (window.getSelection ? String(window.getSelection()) : "");
        if (sel && sel.length > 40) beacon("copy"); // نسخ كتلة كبيرة من البيانات
      } catch (x) {}
    });
  }

  /* 3) إثراء بيانات الجلسة مرة واحدة (المقاس والمنطقة الزمنية فقط — بلا بيانات حساسة) */
  try {
    var done = sessionStorage.getItem("sec_enriched");
    if (!done) {
      sessionStorage.setItem("sec_enriched", "1");
      var fd = new FormData();
      fd.append("screen", (screen.width || 0) + "x" + (screen.height || 0));
      try { fd.append("tz", Intl.DateTimeFormat().resolvedOptions().timeZone || ""); } catch (x) {}
      fetch("/security/enrich", { method: "POST", body: fd, credentials: "same-origin" }).catch(function () {});
    }
  } catch (e) {}

  /* 4) التحديث اللحظي لمركز الرقابة (يعمل فقط داخل صفحة /security) */
  var mount = document.getElementById("sec-live");
  if (mount) {
    var sound = null;
    function ping() {
      try { if (!sound) sound = new (window.AudioContext || window.webkitAudioContext)(); var o = sound.createOscillator(), g = sound.createGain();
        o.connect(g); g.connect(sound.destination); o.frequency.value = 880; g.gain.value = 0.05; o.start(); setTimeout(function () { o.stop(); }, 350); } catch (e) {}
    }
    var lastAlert = mount.getAttribute("data-last") || "";
    function poll() {
      fetch("/security/feed.json", { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d) return;
          setText("sec-online", d.online);
          if (d.counts) { setText("sec-pending", d.counts.pending); setText("sec-crit", d.counts.critical_24h); setText("sec-high", d.counts.high_24h); }
          var banner = document.getElementById("sec-alert");
          if (d.alert && banner) {
            banner.textContent = "🚨 " + d.alert.text;
            banner.style.display = "block";
            banner.className = "sec-alert " + (d.alert.critical ? "crit" : "high");
            if (String(d.alert.id) !== lastAlert) { lastAlert = String(d.alert.id); if (d.alert.critical) ping(); }
          }
        }).catch(function () {});
    }
    function setText(id, v) { var el = document.getElementById(id); if (el && v != null) el.textContent = v; }
    poll();
    setInterval(poll, 7000);
  }
})();
