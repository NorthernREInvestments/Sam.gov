/* Sam Operations: tab switching + unsaved-change warnings (no framework). */
(function () {
  function activate(root, name) {
    if (!name) return;
    root.querySelectorAll("[data-ops-tab]").forEach(function (btn) {
      var on = btn.getAttribute("data-ops-tab") === name;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    root.querySelectorAll("[data-ops-panel]").forEach(function (panel) {
      var on = panel.getAttribute("data-ops-panel") === name;
      if (on) panel.removeAttribute("hidden");
      else panel.setAttribute("hidden", "hidden");
    });
    try {
      var url = new URL(window.location.href);
      url.searchParams.set("tab", name);
      window.history.replaceState(null, "", url.pathname + url.search + url.hash);
    } catch (e) {}
  }

  document.querySelectorAll("[data-ops-tabset]").forEach(function (root) {
    var params = new URLSearchParams(window.location.search);
    var initial =
      params.get("tab") ||
      root.getAttribute("data-default-tab") ||
      "overview";
    activate(root, initial);
    root.querySelectorAll("[data-ops-tab]").forEach(function (btn) {
      btn.addEventListener("click", function (e) {
        e.preventDefault();
        activate(root, btn.getAttribute("data-ops-tab"));
      });
      btn.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activate(root, btn.getAttribute("data-ops-tab"));
        }
      });
    });
  });

  var dirty = false;
  document.querySelectorAll("form[data-warn-unsaved]").forEach(function (form) {
    form.addEventListener("input", function () {
      dirty = true;
    });
    form.addEventListener("change", function () {
      dirty = true;
    });
    form.addEventListener("submit", function () {
      dirty = false;
    });
  });
  window.addEventListener("beforeunload", function (e) {
    if (!dirty) return;
    e.preventDefault();
    e.returnValue = "";
  });

  // Mobile: hide sticky top menu on scroll down so content is usable;
  // reveal again on scroll up.
  (function () {
    var header = document.querySelector("header.topnav");
    if (!header) return;
    var lastY = window.scrollY || 0;
    var ticking = false;
    var delta = 0;
    function apply() {
      ticking = false;
      var y = window.scrollY || 0;
      var dy = y - lastY;
      lastY = y;
      if (y < 24) {
        header.classList.remove("is-collapsed");
        delta = 0;
        return;
      }
      delta += dy;
      if (delta > 18) {
        header.classList.add("is-collapsed");
        delta = 0;
      } else if (delta < -12) {
        header.classList.remove("is-collapsed");
        delta = 0;
      }
    }
    window.addEventListener(
      "scroll",
      function () {
        if (!ticking) {
          ticking = true;
          window.requestAnimationFrame(apply);
        }
      },
      { passive: true }
    );
  })();
})();
