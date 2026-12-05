/* Price-list uploads. Large catalogs (Grainger is ~365 MB) show progress
   instead of a tab spinner with no feedback, and refuse an over-limit file
   before the browser starts sending it. */
(function () {
  var allowed = /\.(csv|tsv|txt|xlsx|xls|xlsm|pdf)$/i;

  document.querySelectorAll("form[data-catalog-upload]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      var input = form.querySelector('input[type="file"]');
      if (!input || !input.files || !input.files.length) return;
      e.preventDefault();
      var file = input.files[0];
      var max = parseInt(form.getAttribute("data-max-bytes") || "0", 10);
      var wrap = form.querySelector("[data-catalog-progress]");
      var bar = form.querySelector("[data-catalog-bar]");
      var status = form.querySelector("[data-catalog-status]");
      var btn = form.querySelector('button[type="submit"]');

      function say(msg) {
        if (wrap) wrap.style.display = "block";
        if (status) status.textContent = msg;
      }

      if (!allowed.test(file.name || "")) {
        say("Use a .csv, .xlsx, .xls, .xlsm, .tsv, or .pdf file. “" + file.name + "” was not uploaded.");
        return;
      }
      if (max && file.size > max) {
        var got = Math.max(1, Math.round(file.size / 1048576));
        var cap = Math.max(1, Math.round(max / 1048576));
        say("This file is " + got + " MB. The limit is " + cap + " MB, so it was not uploaded. Export a smaller CSV or split the list.");
        return;
      }

      if (btn) btn.disabled = true;
      if (bar) bar.style.width = "0%";
      say("Starting upload… keep this tab open.");

      var xhr = new XMLHttpRequest();
      xhr.open("POST", form.action);
      xhr.upload.onprogress = function (ev) {
        if (ev.lengthComputable && ev.total) {
          var pct = Math.round((ev.loaded / ev.total) * 100);
          if (bar) bar.style.width = pct + "%";
          say(
            "Uploading… " +
              pct +
              "% (" +
              Math.round(ev.loaded / 1048576) +
              " of " +
              Math.round(ev.total / 1048576) +
              " MB). Keep this tab open."
          );
        } else {
          say("Uploading… " + Math.round(ev.loaded / 1048576) + " MB sent. Keep this tab open.");
        }
      };
      xhr.upload.onload = function () {
        if (bar) bar.style.width = "100%";
        say("File received. Saving it now…");
      };
      xhr.onload = function () {
        if (xhr.status >= 200 && xhr.status < 400 && xhr.responseURL) {
          window.location = xhr.responseURL;
          return;
        }
        if (btn) btn.disabled = false;
        say("Upload did not finish (server response " + xhr.status + "). Nothing was imported. Try again.");
      };
      xhr.onerror = function () {
        if (btn) btn.disabled = false;
        say("Upload stopped — the connection dropped. Nothing was saved. Keep this tab open until the bar reaches 100%, then try again.");
      };
      xhr.send(new FormData(form));
    });
  });
})();
