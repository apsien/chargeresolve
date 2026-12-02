// Site analytics: counts visits to the home page and the tour (/try) with Umami, without
// cookies (components/analytics.tsx adds it to those pages). Umami's script and its reports
// go through this app's own /stats (app/stats), so the page names no other host.
//
// Only the home page and the tour are counted: moving on within the app, to the console for
// example, sends nothing.
(function () {
  var script = document.currentScript;
  var websiteId = script && script.getAttribute("data-website-id");
  if (!websiteId || window.__chargeresolveAnalytics) {
    return;
  }
  window.__chargeresolveAnalytics = true;

  var counted = /^\/(try)?\/?$/;
  window.chargeresolveAnalyticsFilter = function (type, payload) {
    return counted.test(new URL(payload.url, location.origin).pathname) ? payload : null;
  };

  var umami = document.createElement("script");
  umami.defer = true;
  umami.src = "/stats/script.js";
  umami.setAttribute("data-website-id", websiteId);
  umami.setAttribute("data-host-url", "/stats");
  umami.setAttribute("data-before-send", "chargeresolveAnalyticsFilter");
  document.head.appendChild(umami);
})();
