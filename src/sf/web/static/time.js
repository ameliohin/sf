// Times in the viewer's own time zone. The server writes every time as UTC, in a
// <time class="when" datetime="…Z"> that reads "2026-12-27 14:10 UTC" without this script.
// Run on load, and on every piece of page HTMX swaps in (live updates, boosted links).
(function () {
  "use strict";
  var pad = function (n) { return (n < 10 ? "0" : "") + n; };
  var zone = "";
  try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { /* old browser */ }

  function localize(root) {
    var all = (root || document).querySelectorAll("time.when[datetime]");
    for (var i = 0; i < all.length; i++) {
      var el = all[i];
      if (el.dataset.local) continue;
      var d = new Date(el.getAttribute("datetime"));
      if (isNaN(d.getTime())) continue;
      el.textContent = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
        " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
      el.title = d.toString() + (zone ? " (" + zone + ")" : "");
      el.dataset.local = "1";
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { localize(document); });
  } else {
    localize(document);
  }
  document.addEventListener("htmx:load", function (event) { localize(event.target); });
})();
