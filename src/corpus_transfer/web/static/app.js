/* corpus-transfer web UI behaviour. Works without a build step; every page also works without JS. */
(function () {
  "use strict";
  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  /* --- mobile sidebar */
  var toggle = $("[data-sidebar-toggle]");
  if (toggle) toggle.addEventListener("click", function () { $(".sidebar").classList.toggle("open"); });

  /* --- file inputs */
  function human(n) {
    var u = ["B", "KB", "MB", "GB"], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i ? n.toFixed(1) : n) + " " + u[i];
  }
  $$(".file-drop").forEach(function (box) {
    var input = $("input[type=file]", box), name = $(".file-drop-name", box);
    function show() {
      var f = input.files && input.files[0];
      box.classList.toggle("has-file", !!f);
      if (box.parentNode) box.parentNode.classList.toggle("has-file", !!f);
      if (name) name.textContent = f ? f.name + " · " + human(f.size) : "";
    }
    input.addEventListener("change", show);
    var clear = box.parentNode && $(".file-drop-clear", box.parentNode);
    if (clear) clear.addEventListener("click", function (ev) {
      ev.preventDefault();
      input.value = "";  // drop the chosen file; the field is empty again
      input.dispatchEvent(new Event("change", { bubbles: true }));
      input.focus();
    });
    ["dragenter", "dragover"].forEach(function (e) { box.addEventListener(e, function () { box.classList.add("drag"); }); });
    ["dragleave", "drop"].forEach(function (e) { box.addEventListener(e, function () { box.classList.remove("drag"); }); });
    show();
  });

  /* --- segmented panes */
  $$("[data-segmented]").forEach(function (group) {
    var scope = group.closest("form") || document;
    function apply() {
      var checked = $("input:checked", group);
      $$("[data-pane]", scope).forEach(function (pane) {
        var on = checked && pane.dataset.pane === checked.value;
        pane.hidden = !on;
        // hidden fields are not submitted, so the other source cannot win by accident
        $$("input, select, textarea", pane).forEach(function (el) { el.disabled = !on; });
      });
    }
    $$("input", group).forEach(function (r) { r.addEventListener("change", apply); });
    apply();
  });

  /* --- forms: confirm, busy, upload progress */
  $$("form").forEach(function (form) {
    form.addEventListener("submit", function (ev) {
      var msg = form.dataset.confirm;
      if (msg && !form._confirmed) {
        ev.preventDefault();
        askConfirm(msg, function () { form._confirmed = true; if (form.requestSubmit) form.requestSubmit(ev.submitter || undefined); else form.submit(); });
        return;
      }
      form._confirmed = false;
      var btn = ev.submitter || $("button[type=submit]", form);
      if (form.hasAttribute("data-upload") && window.FormData && window.XMLHttpRequest) {
        ev.preventDefault();
        upload(form, btn);
        return;
      }
      if (btn) setTimeout(function () { btn.classList.add("is-busy"); btn.disabled = true; }, 0);
    });
  });

  function upload(form, btn) {
    var data = new FormData(form);
    if (btn && btn.name) data.append(btn.name, btn.value);
    var box = $(".upload-status", form), bar = box && $(".progress i", box), txt = box && $(".up-text", box), pct = box && $(".up-pct", box);
    var total = 0;
    $$("input[type=file]", form).forEach(function (i) { if (i.files[0] && !i.disabled) total += i.files[0].size; });
    if (btn) { btn.classList.add("is-busy"); btn.disabled = true; }
    if (box) box.classList.add("on");
    var xhr = new XMLHttpRequest();
    xhr.open(form.method || "POST", form.action);
    xhr.setRequestHeader("Accept", "text/html");
    xhr.upload.onprogress = function (e) {
      if (!box || !e.lengthComputable) return;
      var p = Math.round(e.loaded / e.total * 100);
      bar.parentNode.classList.add("determinate");
      bar.style.width = p + "%";
      pct.textContent = p + "%";
      txt.textContent = p < 100 ? "Uploading " + human(e.loaded) + " of " + human(e.total) : "Upload complete, starting the task…";
    };
    xhr.onload = function () {
      if (xhr.status < 400 && xhr.responseURL) { window.location.href = xhr.responseURL; return; }
      document.open(); document.write(xhr.responseText); document.close();
    };
    xhr.onerror = function () {
      if (btn) { btn.classList.remove("is-busy"); btn.disabled = false; }
      if (txt) txt.textContent = "The upload failed (network error). Check the connection and try again.";
    };
    if (txt) txt.textContent = total ? "Uploading " + human(total) + "…" : "Sending…";
    xhr.send(data);
  }

  /* --- live task status */
  $$("[data-job]").forEach(function (el) {
    var id = el.dataset.job, mode = el.dataset.done || "reload";
    function set(sel, txt) { var n = $(sel, el); if (n) n.textContent = txt; }
    function badge(st) {
      var b = $(".st", el); if (!b) return;
      var tone = { queued: "info", running: "info", done: "success", failed: "danger" }[st] || "neutral";
      b.className = "badge badge-" + tone + " st";
      var icon = b.firstElementChild;
      if (icon) icon.className = (st === "queued" || st === "running") ? "spinner" : "dot";
      set(".st-text", st);
    }
    function tick() {
      fetch("/jobs/" + id + ".json", { cache: "no-store", credentials: "same-origin" }).then(function (r) {
        if (!r.ok) throw new Error(r.status); return r.json();
      }).then(function (j) {
        badge(j.status);
        if (j.stage) set(".sg", j.stage);
        set(".el", j.elapsed_s + " s");
        var bar = $(".progress", el);
        if (bar && j.progress != null) { bar.classList.add("determinate"); bar.firstElementChild.style.width = Math.round(j.progress * 100) + "%"; }
        set(".pct", j.progress != null && !j.done ? Math.round(j.progress * 100) + "%" : "");
        set(".qpos", j.status === "queued" ? (j.workers_online === 0 ? "Waiting: no worker is online" : (j.queue_position ? "Position " + j.queue_position + " in the queue" : "")) : "");
        var hb = $(".hb", el);
        if (hb) {
          if (j.status === "running" && j.heartbeat_s != null) {
            hb.innerHTML = '<svg class="ic" aria-hidden="true"><use href="#i-heart"></use></svg> ' +
              (j.heartbeat_s > 12 ? "no signal from the worker for " : "worker alive · last signal ") + Math.round(j.heartbeat_s) + " s" + (j.heartbeat_s > 12 ? "" : " ago");
            hb.classList.toggle("stale", j.heartbeat_s > 12);
          } else { hb.textContent = ""; }
        }
        if (j.done) { var c = $(".job-cancel", el); if (c) c.remove(); }
        if (!j.done) { setTimeout(tick, 1500); return; }
        if (bar) bar.style.display = "none";
        if (j.status === "failed") {
          if ($(".er", el)) { set(".er", j.error || "failed"); el.classList.add("is-failed"); if (el.classList.contains("job-card")) { setTimeout(function () { window.location.reload(); }, 1200); } return; }
          window.location.reload(); return;
        }
        el.classList.add("is-done");
        if (mode === "go" && j.result_url) { window.location.href = j.result_url; } else { window.location.reload(); }
      }).catch(function () { setTimeout(tick, 4000); });
    }
    tick();
  });

  /* --- modals */
  function openModal(d) {
    if (!d) return;
    if (typeof d.showModal === "function") { if (!d.open) d.showModal(); } else { d.setAttribute("open", ""); }
    document.body.classList.add("modal-open");
    var first = $("input:not([type=hidden]):not([disabled]), select, textarea", d);
    if (first && first.type !== "file") setTimeout(function () { first.focus(); }, 30);
  }
  function closeModal(d) {
    if (!d) return;
    if (typeof d.close === "function") d.close(); else d.removeAttribute("open");
  }
  $$("dialog.modal").forEach(function (d) {
    d.addEventListener("close", function () { if (!$("dialog.modal[open]")) document.body.classList.remove("modal-open"); });
    // a click on the backdrop (outside the box) closes the dialog unless an upload is running
    d.addEventListener("mousedown", function (e) {
      if (e.target !== d || $(".upload-status.on", d)) return;
      var r = d.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) closeModal(d);
    });
    d.addEventListener("cancel", function (e) { if ($(".upload-status.on", d)) e.preventDefault(); });
  });
  document.addEventListener("click", function (e) {
    var t = e.target.closest("[data-modal]");
    if (t) {
      e.preventDefault();
      var m = t.closest("details.menu"); if (m) m.removeAttribute("open");
      openModal(document.getElementById(t.dataset.modal));
      return;
    }
    var c = e.target.closest("[data-close]");
    if (c) { e.preventDefault(); closeModal(c.closest("dialog")); }
  });
  var toOpen = $("dialog.modal[data-open]");
  if (toOpen) openModal(toOpen);
  if (window.location.hash && /^#[\w-]+$/.test(window.location.hash)) {
    var h = document.getElementById(window.location.hash.slice(1));
    if (h && h.tagName === "DIALOG") openModal(h);
  }

  var confirmDlg = document.getElementById("confirm-dialog"), confirmCb = null;
  function askConfirm(msg, cb) {
    if (!confirmDlg || typeof confirmDlg.showModal !== "function") { if (window.confirm(msg)) cb(); return; }
    $(".confirm-text", confirmDlg).textContent = msg;
    confirmCb = cb;
    openModal(confirmDlg);
    setTimeout(function () { $(".confirm-ok", confirmDlg).focus(); }, 30);
  }
  if (confirmDlg) $(".confirm-ok", confirmDlg).addEventListener("click", function () {
    var cb = confirmCb; confirmCb = null; closeModal(confirmDlg); if (cb) cb();
  });

  /* --- format pickers: upload hints */
  var hintsEl = document.getElementById("format-hints"), hints = {};
  try { hints = hintsEl ? JSON.parse(hintsEl.textContent) : {}; } catch (e) { hints = {}; }
  $$("select[data-format-select]").forEach(function (sel) {
    function apply() {
      var h = hints[sel.value] || {};
      var a = sel.dataset.hint && document.getElementById(sel.dataset.hint);
      var b = sel.dataset.schemaHint && document.getElementById(sel.dataset.schemaHint);
      if (a) a.textContent = h.input || "";
      if (b) b.textContent = h.schema || "";
    }
    sel.addEventListener("change", apply);
    apply();
  });

  /* --- format editor: options of the chosen base */
  $$("select[data-base-switch]").forEach(function (sel) {
    var scope = sel.closest("form") || document;
    function apply() {
      $$("[data-base-pane]", scope).forEach(function (pane) {
        var on = pane.dataset.basePane === sel.value;
        pane.hidden = !on;
        $$("input, select, textarea", pane).forEach(function (el) { el.disabled = !on; });
      });
    }
    sel.addEventListener("change", apply);
    apply();
  });

  /* --- mapping table */
  var table = $("[data-mapping]");
  if (table) {
    var rows = $$("tbody tr", table), filter = $("#map-filter"), only = $("#map-only-review"), counter = $("[data-review-count]");
    function refresh() {
      var q = (filter && filter.value || "").trim().toLowerCase(), pending = 0;
      rows.forEach(function (tr) {
        var action = $("select[name^='action::']", tr).value, needs = action === "manual_review";
        if (needs) pending++;
        tr.classList.toggle("needs-review", needs);
        var tgt = $("[name^='target::']", tr);
        if (tgt) tgt.classList.toggle("is-off", action === "drop" || action === "manual_review");
        var match = !q || tr.dataset.search.indexOf(q) >= 0;
        tr.hidden = !match || (only && only.checked && !needs);
      });
      if (counter) {
        counter.textContent = pending ? pending + (pending === 1 ? " label still needs" : " labels still need") + " a decision (manual_review)" : "Every label has a decision.";
        counter.className = pending ? "grow warn-text" : "grow ok-text";
      }
    }
    rows.forEach(function (tr) { $("select[name^='action::']", tr).addEventListener("change", refresh); });
    if (filter) filter.addEventListener("input", refresh);
    if (only) only.addEventListener("change", refresh);
    refresh();
  }

  /* --- close menus on outside click */
  document.addEventListener("click", function (e) {
    $$("details.menu[open]").forEach(function (m) { if (!m.contains(e.target)) m.removeAttribute("open"); });
  });
})();
