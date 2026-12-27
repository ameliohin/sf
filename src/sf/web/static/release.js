// Open pages follow a release (roadmap 7.6). Live updates and boosted links swap only
// `#page`, so a tab would keep the stylesheet and scripts it first loaded. `#page`
// carries a hash of every static file; when a swapped-in page has a different one, a
// new release changed them, and the whole page loads again.
(function () {
  "use strict";
  function current() {
    var page = document.getElementById("page");
    return page ? page.dataset.assets : null;
  }
  var loaded = current();
  document.addEventListener("htmx:afterSettle", function () {
    var now = current();
    if (loaded && now && now !== loaded) location.reload();
  });
})();
