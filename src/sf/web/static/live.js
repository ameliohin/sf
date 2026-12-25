// Live updates (ARCHITECTURE.md §8.7). The server sends a `change` event whenever what the
// pages show changes; the page then reloads its content in place. If you are typing or
// have unsent text in a form, it doesn't: a notice offers the reload instead.
(function () {
  "use strict";
  var url = document.body.dataset.live;
  if (!url || !window.EventSource) return;
  var timer = null;
  var pending = false;

  // Sections you opened or closed on this page stay that way when it reloads in place.
  // Keyed by the section's id, else its summary text without numbers (counts change).
  var toggled = {};
  var toggledPath = location.pathname;

  function key(details) {
    if (details.id) return "#" + details.id;
    var summary = details.querySelector(":scope > summary");
    return summary ? summary.textContent.replace(/[0-9]+/g, "").replace(/\s+/g, " ").trim() : null;
  }

  document.addEventListener("click", function (event) {
    var summary = event.target.closest && event.target.closest("summary");
    var details = summary && summary.parentElement;
    if (!details || details.tagName !== "DETAILS" || !document.getElementById("main").contains(details)) return;
    if (toggledPath !== location.pathname) { toggled = {}; toggledPath = location.pathname; }
    var k = key(details);
    if (k) toggled[k] = !details.open;  // the click hasn't toggled it yet
  });

  function restore() {
    if (toggledPath !== location.pathname) { toggled = {}; toggledPath = location.pathname; return; }
    var all = document.querySelectorAll("#main details");
    for (var i = 0; i < all.length; i++) {
      var k = key(all[i]);
      if (k && Object.prototype.hasOwnProperty.call(toggled, k)) all[i].open = toggled[k];
    }
  }

  function busy() {
    var active = document.activeElement;
    if (active && active.matches("textarea, select, input:not([type=hidden]):not([type=submit])")) {
      return true;
    }
    var fields = document.querySelectorAll("#main textarea, #main input[type=text], #main input:not([type])");
    for (var i = 0; i < fields.length; i++) {
      if (fields[i].value !== fields[i].defaultValue) return true;
    }
    return false;
  }

  function notice() {
    if (document.getElementById("live-notice")) return;
    var bar = document.createElement("div");
    bar.id = "live-notice";
    bar.className = "live-notice";
    bar.setAttribute("role", "status");
    bar.textContent = "This page has changed. ";
    var button = document.createElement("button");
    button.type = "button";
    button.className = "link";
    button.textContent = "Reload";
    button.addEventListener("click", function () { refresh(true); });
    bar.appendChild(button);
    document.body.appendChild(bar);
  }

  function refresh(force) {
    timer = null;
    if (document.hidden) { pending = true; return; }
    if (!force && busy()) { notice(); return; }
    var bar = document.getElementById("live-notice");
    if (bar) bar.remove();
    pending = false;
    // `?queued=` only marks the page you landed on after a button: its "recorded" notice
    // is stale once something changed, so the refreshed page goes without it.
    var params = new URLSearchParams(location.search);
    if (params.has("queued")) {
      params.delete("queued");
      var query = params.toString();
      history.replaceState(history.state, "", location.pathname + (query ? "?" + query : "") + location.hash);
    }
    // Header (badges) and content, without touching history or scroll position.
    window.htmx.ajax("GET", location.pathname + location.search,
                     { target: "#page", select: "#page", swap: "outerHTML show:none" })
      .then(restore);
  }

  var source = new EventSource(url);
  source.addEventListener("change", function () {
    if (!timer) timer = setTimeout(refresh, 1000);
  });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && pending) refresh(false);
  });
})();
