// BugsFinder demo site - raises a JavaScript error and logs console noise on load.
(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", function () {
    // Intentional: this identifier does not exist, so the handler throws.
    renderCartTotals();

    fetch("/api/stock")
      .then(function (response) { return response.json(); })
      .then(function (data) { console.log(data); })
      .catch(function (error) { console.error("stock lookup failed", error.message); });
  });

  console.error("Failed to load cart totals: inventory endpoint returned 503");
})();
