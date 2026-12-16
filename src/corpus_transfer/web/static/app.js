/* corpus-transfer web UI behaviour. Works without a build step; every page also works without JS. */
(function () {
  "use strict";
  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  /* a page drawn as the answer to a form says where it really lives; reloading it then works */
  var pageUrl = document.body.dataset.pageUrl;
  if (pageUrl && window.history.replaceState) window.history.replaceState(null, "", pageUrl);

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

  /* --- filterable tables (report) */
  $$("[data-table-filter]").forEach(function (bar) {
    var table = $(bar.dataset.tableFilter), text = $("[data-filter-text]", bar), count = $("[data-filter-count]", bar);
    if (!table) return;
    var rows = $$("tbody tr", table), attrs = $$("[data-filter-attr]", bar);
    function apply() {
      var q = (text && text.value || "").trim().toLowerCase(), shown = 0;
      rows.forEach(function (tr) {
        var ok = !q || tr.textContent.toLowerCase().indexOf(q) >= 0;
        attrs.forEach(function (sel) { if (sel.value && tr.dataset[sel.dataset.filterAttr] !== sel.value) ok = false; });
        tr.hidden = !ok;
        if (ok) shown++;
      });
      if (count) count.textContent = shown + " of " + rows.length + " shown";
    }
    if (text) text.addEventListener("input", apply);
    attrs.forEach(function (sel) { sel.addEventListener("change", apply); });
    apply();
  });

  /* --- Hugging Face import (datasets page) */
  $$("form[data-hub]").forEach(function (form) {
    var q = $("[data-hub-q]", form), any = $("[data-hub-any]", form), list = $("[data-hub-results]", form);
    var status = $("[data-hub-status]", form), stepS = $("[data-hub-search]", form), stepC = $("[data-hub-config]", form);
    var cstatus = $("[data-hub-cstatus]", form), fields = $("[data-hub-fields]", form), go = $("[data-hub-go]", form);
    var cfg = $("[data-hub-cfg]", form), tok = $("[data-hub-tok]", form), tag = $("[data-hub-tag]", form);
    var splits = $("[data-hub-splits]", form), names = $("[data-hub-tagnames]", form);
    var source = $("[data-hub-source]", form), filebox = $("[data-hub-filebox]", form), files = $("[data-hub-files]", form);
    var rowName = $("[data-hub-dname]", form), fileName = $("[data-hub-dname2]", form);
    var SOURCES = {
      viewer: "Rows come from the Hugging Face dataset viewer, 100 at a time, and are converted as they arrive.",
      parquet: "The dataset viewer cannot read this dataset, but the Hub keeps a Parquet copy of it. It is read row group by row group and converted as it arrives; the original files are not downloaded.",
      files: "Neither the dataset viewer nor a Parquet copy is available. Choose the data files to download and say which format they are in.",
      chosen: "The repository's files are downloaded as they are. Choose the data files and the format they are in; files in a format corpus-transfer does not read (for example Parquet or CSV) cannot be used."
    };
    var sw = $("[data-hub-switch]", form), toFiles = $("[data-hub-tofiles]", form), toRows = $("[data-hub-torows]", form);
    var via = $("[data-hub-via]", form);
    toFiles.addEventListener("click", function () { describe($("[data-hub-id]", form).value, "", "files"); });
    toRows.addEventListener("click", function () { describe($("[data-hub-id]", form).value, ""); });
    function mb(n) { return n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB"; }
    function setMode(mode) {
      // only the fields of the chosen way are sent with the form
      fields.hidden = mode === "files"; filebox.hidden = mode !== "files";
      $$("input, select", fields).forEach(function (n) { n.disabled = mode === "files"; });
      $$("input, select", filebox).forEach(function (n) { n.disabled = mode !== "files"; });
    }
    var timer = null, seq = 0, info = null;

    function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
    function num(n) { return n == null ? "?" : Number(n).toLocaleString("en-US"); }
    function getJSON(url) {
      return fetch(url, { credentials: "same-origin", cache: "no-store" }).then(function (r) {
        return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || ("error " + r.status)); return j; });
      });
    }
    function options(sel, items, chosen) {
      sel.innerHTML = "";
      items.forEach(function (v) { var o = el("option", "", v); o.value = v; if (v === chosen) o.selected = true; sel.appendChild(o); });
    }

    function search() {
      var text = q.value.trim(), my = ++seq;
      if (text.length < 2) { list.innerHTML = ""; status.textContent = "Type at least two letters. Results are sorted by downloads."; return; }
      status.textContent = "Searching…";
      getJSON("/datasets/hub/search?q=" + encodeURIComponent(text) + (any.checked ? "&any_task=1" : "")).then(function (j) {
        if (my !== seq) return;
        list.innerHTML = "";
        status.textContent = j.results.length ? j.results.length + " dataset(s)" + (any.checked ? "" : " tagged token classification") :
          (any.checked ? "No dataset found." : "No token classification dataset found. Tick “any task” to see all.");
        j.results.forEach(function (d) {
          var li = el("li"), b = el("button", "hub-item"); b.type = "button";
          var top = el("div", "hub-item-top"); top.appendChild(el("b", "", d.id));
          if (d.gated) top.appendChild(el("span", "badge badge-warning", "gated"));
          b.appendChild(top);
          b.appendChild(el("div", "muted small", "↓ " + num(d.downloads) + " downloads · ♥ " + num(d.likes) +
            (d.tasks.length ? " · " + d.tasks.join(", ") : "") + (d.languages.length ? " · " + d.languages.join(", ") : "")));
          b.addEventListener("click", function () { pick(d.id); });
          li.appendChild(b); list.appendChild(li);
        });
      }).catch(function (e) { if (my === seq) status.textContent = "Search failed: " + e.message; });
    }
    q.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(search, 350); });
    q.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); clearTimeout(timer); search(); } });
    any.addEventListener("change", search);

    function describe(id, config, mode) {
      go.disabled = true; fields.hidden = true; filebox.hidden = true; source.hidden = true; sw.hidden = true;
      via.value = mode || "";
      cstatus.className = "hub-status muted"; cstatus.textContent = "Reading the configs, splits and features…";
      getJSON("/datasets/hub/describe?id=" + encodeURIComponent(id) + (config ? "&config=" + encodeURIComponent(config) : "") + (mode ? "&via=" + mode : "")).then(function (j) {
        info = j;
        source.hidden = false; source.className = "alert alert-info hub-source";
        source.textContent = SOURCES[j.can_rows ? "chosen" : j.source] || "";
        sw.hidden = !j.can_rows; toFiles.hidden = true; toRows.hidden = !j.can_rows;
        if (j.source === "files") {
          cstatus.className = "hub-status"; cstatus.textContent = "";
          files.innerHTML = "";
          j.files.forEach(function (f) {
            var lab = el("label", "check hub-file"), cb = el("input"); cb.type = "checkbox"; cb.name = "file"; cb.value = f.path;
            cb.checked = j.files.length === 1; cb.addEventListener("change", ready);
            lab.appendChild(cb); lab.appendChild(el("span", "grow mono", f.path)); lab.appendChild(el("span", "muted", mb(f.size)));
            files.appendChild(lab);
          });
          setMode("files"); ready(); return;
        }
        setMode("rows");
        options(cfg, j.configs, j.config);
        splits.innerHTML = "";
        var hasTrain = j.splits.some(function (s) { return s.name === "train"; });
        j.splits.forEach(function (s, i) {
          var lab = el("label", "check hub-split"), cb = el("input"); cb.type = "checkbox"; cb.name = "split"; cb.value = s.name;
          cb.checked = hasTrain ? s.name === "train" : i === 0; cb.addEventListener("change", ready);
          lab.appendChild(cb); lab.appendChild(document.createTextNode(" " + s.name + " "));
          lab.appendChild(el("span", "muted", s.rows == null ? "" : "(" + num(s.rows) + " rows)"));
          splits.appendChild(lab);
        });
        options(tok, j.token_fields, j.token_fields[0]);
        options(tag, j.tag_fields.map(function (t) { return t.name; }), j.tag_fields.length ? j.tag_fields[0].name : null);
        showNames();
        if (!j.usable) {
          source.hidden = true; fields.hidden = true;
          cstatus.className = "alert alert-warning";
          cstatus.textContent = j.mismatch ? "The lists in " + j.mismatch + " (and the other list fields) do not line up: " +
            "in the first rows they have different lengths, so they are not tokens with one tag each. " +
            "This dataset does not look like token classification (it may be a list of names or keywords). " +
            "If the repository holds annotation files in a supported format, download them instead." :
            "This config holds the fields " + (j.fields || []).join(", ") +
            ", but no list of tokens with a list of tags, so it has no annotations that corpus-transfer can read from rows. " +
            "corpus-transfer moves annotated corpora (labelled spans and relations); a dataset of questions and answers, " +
            "or of text with one label per document, has nothing to convert. If the repository holds annotation files " +
            "in a supported format (BRAT, BioC, CoNLL, JSON spans…), download them instead.";
          if (j.hub_library) { sw.hidden = false; toFiles.hidden = false; toRows.hidden = true; }
        } else { cstatus.className = "hub-status"; cstatus.textContent = j.partial ? "The dataset viewer has only part of this config; the row counts are of that part." : ""; }
        ready();
      }).catch(function (e) { source.hidden = true; cstatus.className = "alert alert-danger"; cstatus.textContent = e.message; });
    }
    function showNames() {
      var t = info && info.tag_fields.filter(function (x) { return x.name === tag.value; })[0];
      names.textContent = t ? (t.names.length ? "Tags: " + t.names.join(", ") : "Tags are stored as text in this field.") : "";
    }
    function ready() {
      if (info && info.source === "files") { go.disabled = !$$("input[name=file]:checked", form).length; return; }
      go.disabled = !(info && info.usable && $$("input[name=split]:checked", form).length && tok.value && tag.value);
    }
    function pick(id) {
      $("[data-hub-id]", form).value = id; $("[data-hub-name]", form).textContent = id;
      $("[data-hub-link]", form).href = "https://huggingface.co/datasets/" + id;
      rowName.value = ""; fileName.value = "";
      stepS.hidden = true; stepC.hidden = false; describe(id, "");
    }
    cfg.addEventListener("change", function () { describe($("[data-hub-id]", form).value, cfg.value); });
    tag.addEventListener("change", function () { showNames(); ready(); });
    tok.addEventListener("change", ready);
    $("[data-hub-back]", form).addEventListener("click", function () { info = null; go.disabled = true; stepC.hidden = true; stepS.hidden = false; q.focus(); });
  });

  /* --- dataset picker (new run): mine, shared with me, public; searched and paged on the server */
  $$("[data-ds-picker]").forEach(function (box) {
    var value = $("[data-ds-value]", box), chosen = $("[data-ds-chosen]", box), browse = $("[data-ds-browse]", box);
    var list = $("[data-ds-results]", box), q = $("[data-ds-q]", box), more = $("[data-ds-more]", box);
    var status = $("[data-ds-status]", box), scope = "mine", page = 1, seq = 0, timer = null, loaded = false;
    var EMPTY = { mine: "You have no dataset yet.", shared: "No dataset is shared with you.", public: "No public dataset." };
    function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
    function meta(d) {
      var bits = [d.format_title];
      if (!d.mine && d.owner_name) bits.push("by " + d.owner_name);
      if (d.docs != null) bits.push(Number(d.docs).toLocaleString("en-US") + " docs · " + d.labels + " labels");
      bits.push(d.size);
      return bits.join(" · ");
    }
    function load(append) {
      var my = ++seq;
      if (!append) { page = 1; list.innerHTML = ""; }
      status.textContent = "Loading…"; more.hidden = true;
      fetch("/datasets/pick?scope=" + scope + "&page=" + page + "&q=" + encodeURIComponent(q.value.trim()),
            { credentials: "same-origin", cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (my !== seq) return;
          if (j.error) { status.textContent = j.error; return; }
          j.items.forEach(function (d) {
            var li = el("li"), b = el("button", "ds-item"); b.type = "button"; b.setAttribute("role", "option");
            if (d.id === value.value) b.classList.add("on");
            var top = el("div", "ds-item-top"); top.appendChild(el("b", "", d.name));
            if (d.mine && d.visibility === "public") top.appendChild(el("span", "badge badge-success", "public"));
            b.appendChild(top); b.appendChild(el("div", "muted small", meta(d)));
            if (d.note) b.appendChild(el("div", "muted small ds-note", d.note));
            b.addEventListener("click", function () { pick(d); });
            li.appendChild(b); list.appendChild(li);
          });
          var shown = list.children.length;
          status.textContent = j.total ? shown + " of " + j.total.toLocaleString("en-US") : (q.value.trim() ? "Nothing matches." : EMPTY[scope]);
          more.hidden = !j.more;
          loaded = true;
        }).catch(function () { if (my === seq) status.textContent = "Could not load the datasets."; });
    }
    function pick(d) {
      value.value = d.id;
      $("[data-ds-cname]", box).textContent = d.name;
      $("[data-ds-cmeta]", box).textContent = meta(d);
      chosen.hidden = false; browse.hidden = true;
    }
    $$("[data-scope]", box).forEach(function (b) {
      b.addEventListener("click", function () {
        scope = b.dataset.scope;
        $$("[data-scope]", box).forEach(function (x) { x.setAttribute("aria-selected", x === b ? "true" : "false"); });
        load(false);
      });
    });
    q.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(function () { load(false); }, 300); });
    q.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); clearTimeout(timer); load(false); } });
    more.addEventListener("click", function () { page += 1; load(true); });
    $("[data-ds-change]", box).addEventListener("click", function () {
      chosen.hidden = true; browse.hidden = false; if (!loaded) load(false); q.focus();
    });
    if (!browse.hidden) load(false);
    var form = box.closest("form");
    if (form) form.addEventListener("submit", function (e) {
      if (!value.disabled && !value.value) { e.preventDefault(); e.stopImmediatePropagation(); status.textContent = "Choose a dataset first."; q.focus(); }
    }, true);
  });

  /* --- copy a value; select a read-only field on focus; save a choice as soon as it changes */
  $$("[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var src = $(b.dataset.copy); if (!src) return;
      src.select();
      var done = function () { var t = b.lastChild; var old = t.textContent; t.textContent = " Copied"; setTimeout(function () { t.textContent = old; }, 1500); };
      if (navigator.clipboard) navigator.clipboard.writeText(src.value).then(done, function () { document.execCommand("copy"); done(); });
      else { document.execCommand("copy"); done(); }
    });
  });
  $$("[data-select-all]").forEach(function (i) { i.addEventListener("focus", function () { i.select(); }); });
  $$("[data-autosubmit]").forEach(function (i) {
    i.addEventListener("change", function () { var f = i.form; if (f.requestSubmit) f.requestSubmit(); else f.submit(); });
  });

  /* --- close menus on outside click */
  document.addEventListener("click", function (e) {
    $$("details.menu[open]").forEach(function (m) { if (!m.contains(e.target)) m.removeAttribute("open"); });
  });
})();
