"use strict";

(() => {
  const { api, toast, el, formatBytes } = SC;
  const tbody = document.getElementById("users-body");
  const T = SC.t;
  const drive = tbody.closest("table").dataset.drive === "1";
  let allUsers = [];

  async function load() {
    try {
      const { users } = await api("/api/admin/users");
      allUsers = users;
      tbody.replaceChildren(...users.map(row));
    } catch (e) {
      tbody.replaceChildren(el("tr", {}, el("td", { colspan: 8, class: "error", text: e.message })));
    }
  }

  async function patch(u, body, okMessage) {
    try {
      const r = await api(`/api/admin/users/${u.id}`, { method: "PATCH", json: body });
      if (r.temporary_password) {
        await SC.confirm(`${T("Temporary password for")} ${u.username}: ${r.temporary_password}`,
          { title: T("Password reset"), confirmText: T("Done") });
      } else if (okMessage) {
        toast(okMessage, "success");
      }
      load();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  // The admin picks MB or GB; the API takes MB. 1 GB = 1024 MB, as the sizes everywhere are shown.
  const toMb = (value, unit) => (value === "" ? null : Math.round(Number(value) * (unit === "gb" ? 1024 : 1)));
  const unitSelect = (unit, label) => {
    const s = el("select", { class: "input-sm unit-select", "aria-label": label },
      el("option", { value: "mb", text: T("MB") }), el("option", { value: "gb", text: T("GB") }));
    s.value = unit;
    return s;
  };

  function row(u) {
    const mb = u.quota_bytes ? u.quota_bytes / 1048576 : null;
    const inGb = mb === null || mb >= 1024;  // an empty field offers GB
    const quota = el("input", {
      type: "number", min: 0, step: "any", class: "input-sm", value: mb === null ? "" : inGb ? +(mb / 1024).toFixed(2) : Math.round(mb),
      "aria-label": `${T("Quota for")} ${u.username}`, placeholder: "∞",
    });
    const unit = unitSelect(inGb ? "gb" : "mb", `${T("Quota unit for")} ${u.username}`);
    const save = () => patch(u, { quota_mb: toMb(quota.value, unit.value) }, T("Quota updated."));
    quota.addEventListener("change", save);
    unit.addEventListener("change", () => quota.value !== "" && save());
    const unlimited = el("input", { type: "checkbox", checked: u.fetch_unlimited,
      "aria-label": `${T("No URL download limit for")} ${u.username}` });
    unlimited.addEventListener("change", () => patch(u, { fetch_unlimited: unlimited.checked }, T("URL download limit updated.")));
    let driveCell = null;
    if (drive) {
      const box = el("input", { type: "checkbox", checked: u.drive_enabled, "aria-label": `${T("Network drive for")} ${u.username}` });
      box.addEventListener("change", () => patch(u, { drive_enabled: box.checked },
        box.checked ? T("Network drive turned on.") : T("Network drive turned off.")));
      driveCell = el("td", { "data-label": T("Network drive") },
        el("label", { class: "check" }, box, el("span", { text: T("On") })),
        u.drive_enabled && !u.drive_password_set ? el("span", { class: "muted", text: ` · ${T("no drive password yet")}` }) : null);
    }
    const actions = el("div", { class: "row-actions" },
      el("button", { class: "btn btn-sm", type: "button", disabled: u.is_self,
        onclick: () => patch(u, { disabled: !u.disabled }, u.disabled ? T("User enabled.") : T("User disabled.")),
        text: u.disabled ? T("Enable") : T("Disable") }),
      el("button", { class: "btn btn-sm", type: "button", disabled: u.is_self,
        onclick: () => patch(u, { is_admin: !u.is_admin }, T("Role updated.")),
        text: u.is_admin ? T("Remove admin") : T("Make admin") }),
      el("button", { class: "btn btn-sm", type: "button",
        onclick: async () => {
          if (await SC.confirm(`${T("Reset the password of")} ${u.username}?`, { confirmText: T("Reset") }))
            patch(u, { reset_password: true });
        }, text: T("Reset password") }),
      u.totp_enabled ? el("button", { class: "btn btn-sm", type: "button",
        onclick: async () => {
          if (await SC.confirm(`${T("Turn off two-factor authentication for")} ${u.username}?`, { confirmText: T("Turn off") }))
            patch(u, { reset_2fa: true }, T("Two-factor authentication turned off."));
        }, text: T("Reset 2FA") }) : null,
      el("button", { class: "btn btn-sm btn-danger", type: "button", disabled: u.is_self,
        onclick: () => remove(u), text: T("Delete") }),
    );
    const usage = `${formatBytes(u.used_bytes)} · ${SC.num(u.file_count)} ${T("files")}`;
    const status = u.disabled ? ["Disabled", "badge-danger"]
      : (u.must_change_password ? ["Must change password", "badge-warning"] : ["Active", "badge-success"]);
    return el("tr", {},
      el("th", { scope: "row" }, el("span", { dir: "auto", text: u.username }), u.is_self ? el("span", { class: "muted", text: ` (${T("you")})` }) : null),
      el("td", { "data-label": T("Role") }, el("span", { class: `badge ${u.is_admin ? "badge-primary" : ""}`, text: u.is_admin ? T("Admin") : T("User") })),
      el("td", { "data-label": T("Status") }, el("span", { class: `badge ${status[1]}`, text: T(status[0]) })),
      el("td", { "data-label": T("Usage") }, el("span", { text: usage }),
        u.quota_bytes && u.used_bytes > u.quota_bytes ? el("span", { class: "badge badge-danger", text: T("Over quota") }) : null),
      el("td", { "data-label": T("Quota") }, el("div", { class: "quota-field" }, quota, unit)),
      el("td", { "data-label": T("URL download limit") },
        el("label", { class: "check" }, unlimited, el("span", { text: T("No limit") }))),
      driveCell,
      el("td", {}, actions));
  }

  /* ---------- URL download size limit ---------- */
  const limitForm = document.getElementById("fetch-limit-form");
  const limitInput = document.getElementById("fetch-limit");
  const timeoutInput = document.getElementById("fetch-timeout");
  api("/api/admin/settings").then((s) => {
    limitInput.value = s.fetch_limit_mb ?? "";
    timeoutInput.value = s.fetch_timeout_minutes ?? "";
  }).catch((e) => toast(e.message, "error"));
  limitForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = limitForm.querySelector("button");
    btn.disabled = true;
    try {
      await api("/api/admin/settings", { method: "PATCH", json: {
        fetch_limit_mb: limitInput.value || null, fetch_timeout_minutes: timeoutInput.value || null } });
      toast(T("Settings saved."), "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  /* ---------- play-in-another-app link lifetime ---------- */
  const streamForm = document.getElementById("stream-form");
  const streamHours = document.getElementById("stream-hours");
  api("/api/admin/settings").then((s) => { streamHours.value = s.stream_hours; })
    .catch((e) => toast(e.message, "error"));
  streamForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = streamForm.querySelector("button");
    btn.disabled = true;
    try {
      await api("/api/admin/settings", { method: "PATCH", json: { stream_hours: streamHours.value } });
      toast(T("Settings saved."), "success");
    } catch (err) {
      toast(err.message, "error");
      streamHours.focus();
    } finally {
      btn.disabled = false;
    }
  });

  /* ---------- network drive default ---------- */
  const driveDefault = document.getElementById("drive-default");
  if (driveDefault) {
    api("/api/admin/settings").then((s) => {
      driveDefault.querySelector(`input[value="${s.drive_default}"]`).checked = true;
    }).catch((e) => toast(e.message, "error"));
    driveDefault.addEventListener("change", async (e) => {
      try {
        await api("/api/admin/settings", { method: "PATCH", json: { drive_default: e.target.value } });
        toast(T("Settings saved."), "success");
        load();  // the users' effective on/off follows the new default
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  /* ---------- delete-user dialog ---------- */
  const NEW = "__new__";  // the "+ New user…" option
  const $ = (id) => document.getElementById(id);
  const dlg = $("delete-dialog");
  const select = $("delete-to");
  const search = $("delete-search");
  const minPassword = Number($("nu-password").getAttribute("minlength")) || 8;
  const defaultQuota = Number(dlg.dataset.defaultQuota) || null;
  let deleting = null;  // the user row being deleted
  let candidates = [];

  const iso = (s) => `⁨${s}⁩`;  // keeps a Latin username in place inside a Persian sentence
  const mode = () => dlg.querySelector('input[name="files"]:checked').value;
  const receiver = () => candidates.find((c) => String(c.id) === select.value) || null;

  function fillSelect() {
    const term = search.value.trim().toLowerCase();
    const keep = select.value;
    const shown = candidates.filter((c) => !term || c.username.toLowerCase().includes(term));
    // Option text cannot hold markup, so the admin "badge" is a text suffix.
    select.replaceChildren(el("option", { value: NEW, text: T("+ New user…") }),
      ...shown.map((c) => el("option", { value: String(c.id), dir: "auto",
        text: c.username + (c.is_admin ? ` · ${T("Admin")}` : "") + (c.disabled ? ` · ${T("Disabled")}` : "") })));
    if ([...select.options].some((o) => o.value === keep)) select.value = keep;
    else if (term && shown.length) select.value = String(shown[0].id);
    sync();
  }

  function sync() {
    const transfer = mode() === "transfer";
    const isNew = select.value === NEW;
    $("transfer-box").setAttribute("aria-disabled", String(!transfer));
    for (const f of $("transfer-box").querySelectorAll("input, select, button")) f.disabled = !transfer;
    $("new-user-fields").hidden = !isNew;
    // Quota preview: the transfer is allowed, but say so before confirming.
    const warn = $("delete-quota-warning");
    const r = receiver();
    const quota = isNew ? defaultQuota : r?.quota_bytes;
    const after = (isNew ? 0 : r?.used_bytes || 0) + deleting.used_bytes;
    const over = transfer && quota && after > quota;
    warn.hidden = !over;
    if (over) {
      warn.replaceChildren(SC.icon("alert"), el("span", { text: T("{name} would use {after} of a {quota} quota. The transfer is allowed, but they will be over their quota.", {
        name: iso(isNew ? ($("nu-username").value.trim() || T("The new user")) : r.username),
        after: formatBytes(after), quota: formatBytes(quota) }) }));
    }
  }

  function showError(msg) {
    $("delete-error").textContent = msg || "";
    $("delete-error").hidden = !msg;
  }

  function body() {
    if (!deleting.file_count) return {};  // nothing to move: just delete
    if (mode() === "delete") return { files: "delete" };
    if (select.value !== NEW) return { files: "transfer", to: receiver().username };
    return { files: "transfer", new_user: { username: $("nu-username").value.trim(), password: $("nu-password").value,
      must_change_password: $("nu-must-change").checked } };
  }

  function check(b) {  // the server checks again; this only saves a round trip. Returns [message, field].
    for (const id of ["nu-username", "nu-password"]) $(id).removeAttribute("aria-invalid");
    if (!b.new_user) return null;
    if (!b.new_user.username) return [T("Enter a username for the new user."), $("nu-username")];
    if (b.new_user.password.length < minPassword) {
      return [T("The password must be at least {n} characters.", { n: SC.num(minPassword) }), $("nu-password")];
    }
    return null;
  }

  dlg.querySelectorAll('input[name="files"]').forEach((r) => r.addEventListener("change", sync));
  select.addEventListener("change", () => { sync(); if (select.value === NEW) $("nu-username").focus(); });
  search.addEventListener("input", fillSelect);
  $("nu-username").addEventListener("input", sync);
  $("nu-show").addEventListener("click", (e) => {
    const b = e.currentTarget;
    const show = b.getAttribute("aria-pressed") !== "true";
    $("nu-password").type = show ? "text" : "password";
    b.setAttribute("aria-pressed", String(show));
    b.setAttribute("aria-label", show ? T("Hide password") : T("Show password"));
    b.title = b.getAttribute("aria-label");
  });

  async function remove(u) {
    deleting = u;
    const hasFiles = u.file_count > 0;
    $("delete-summary").textContent = hasFiles
      ? `${T("{name} has {count} files ({size}).", { name: iso(u.username), count: SC.num(u.file_count), size: formatBytes(u.used_bytes) })} ${T("This cannot be undone.")}`
      : `${T("{name} has no files. Only the account is deleted.", { name: iso(u.username) })} ${T("This cannot be undone.")}`;
    $("delete-files").hidden = !hasFiles;
    // fresh state for every user
    dlg.querySelector('input[name="files"][value="transfer"]').checked = true;
    search.value = "";
    $("nu-username").value = "";
    $("nu-password").value = "";
    $("nu-password").type = "password";
    $("nu-show").setAttribute("aria-pressed", "false");
    $("nu-must-change").checked = true;
    showError("");
    candidates = allUsers.filter((c) => c.id !== u.id)
      .sort((a, b) => a.username.localeCompare(b.username, SC.lang));
    $("delete-search-field").hidden = candidates.length <= 8;
    select.value = "";
    fillSelect();
    if (candidates.length) select.value = String(candidates[0].id);  // an existing user is the usual choice
    sync();
    // The dialog stays open after an error so nothing typed is lost; Cancel/Escape leaves it.
    let focusOnOpen = null;
    for (;;) {
      const answered = SC.openDialog(dlg);  // showModal() has run when this returns
      if (focusOnOpen) { focusOnOpen.focus(); focusOnOpen = null; }
      if (!(await answered)) break;
      const b = body();
      const problem = check(b);
      if (problem) {
        showError(problem[0]);
        problem[1].setAttribute("aria-invalid", "true");
        focusOnOpen = problem[1];
        continue;
      }
      try {
        const r = await api(`/api/admin/users/${u.id}`, { method: "DELETE", json: b });
        toast(T("User deleted."), "success");
        if (r.over_quota) toast(T("{name} is now over their quota.", { name: iso(r.receiver) }), "error", 8000);
        load();
        break;
      } catch (e) {
        showError(e.message);
        focusOnOpen = $("delete-error");  // brings it into view in a tall dialog; role=alert reads it
      }
    }
  }

  document.getElementById("create-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/admin/users", { method: "POST", json: {
        username: document.getElementById("new-username").value.trim(),
        password: document.getElementById("new-password").value,
        quota_mb: toMb(document.getElementById("new-quota").value, document.getElementById("new-quota-unit").value),
        is_admin: document.getElementById("new-admin").checked,
      } });
      toast(T("User created. They must change the password at first login."), "success");
      e.target.reset();
      load();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  load();
})();

/* System / storage dashboard */
(() => {
  const root = document.getElementById("system");
  if (!root) return;
  const { api, toast, el, formatBytes, num } = SC;
  const T = SC.t;
  const $ = (id) => document.getElementById(id);
  const when = (sec) => new Date(sec * 1000).toLocaleString(SC.lang);
  const pct = (v) => (v === null || v === undefined ? "—" : `${num(v, 1)}%`);
  let users = [];
  let sort = { key: "used", dir: "descending" };
  let pollTimer = null;

  const WARNINGS = {
    over_allocated: (w) => T("{allocated} is allocated in quotas, but only {available} is available (free space plus current cloud data). If users fill their quotas, the disk will run out.",
      { allocated: formatBytes(w.allocated), available: formatBytes(w.available) }),
    unlimited_users: (w) => T("Users with an unlimited quota can fill the whole disk: {users}.", { users: w.users.join(SC.lang === "fa" ? "، " : ", ") }),
    low_disk: (w) => T("Only {free} ({pct}) is free on the upload disk (warning below {threshold}%).",
      { free: formatBytes(w.free), pct: pct(w.free_pct), threshold: num(w.threshold) }),
    backup_missing: () => T("No database backup was found in the backup folder."),
    backup_old: (w) => T("The newest database backup is {age} hours old (more than {limit} hours).",
      { age: num(w.age_hours, 1), limit: num(w.limit) }),
    backup_not_writable: (w) => T("The backup folder {folder} is not writable by the Simple Cloud service. Re-run the installer or fix the folder's permissions.", { folder: w.folder }),
    backup_timer_off: () => T("The nightly database backup timer is off."),
  };

  function renderWarnings(list) {
    $("system-warnings").replaceChildren(...list.map((w) => el("div", { class: `alert ${w.code === "over_allocated" || w.code === "backup_not_writable" || w.code === "low_disk" ? "alert-error" : ""}`, role: "alert" },
      SC.icon("alert"), el("span", { text: (WARNINGS[w.code] || (() => w.code))(w) }))));
  }

  function renderDisk(d) {
    const segs = $("disk-bar").children;
    [d.cloud, d.other, d.free].forEach((v, i) => { segs[i].style.inlineSize = `${d.total ? (100 * v) / d.total : 0}%`; });
    $("disk-bar").setAttribute("aria-label", `${T("Disk usage")}: ${T("Simple Cloud files")} ${formatBytes(d.cloud)}, ${T("Other data on this disk")} ${formatBytes(d.other)}, ${T("Free")} ${formatBytes(d.free)}`);
    $("disk-cloud").textContent = formatBytes(d.cloud);
    $("disk-other").textContent = formatBytes(d.other);
    $("disk-free").textContent = `${formatBytes(d.free)} (${pct(d.free_pct)})`;
    $("disk-total").textContent = T("{used} of {total} used", { used: formatBytes(d.used), total: formatBytes(d.total) });
  }

  function renderAllocation(a) {
    $("alloc-quota").textContent = formatBytes(a.quota_total);
    $("alloc-capacity").textContent = formatBytes(a.capacity);
    $("alloc-available").textContent = formatBytes(a.available);
    $("alloc-unlimited").textContent = a.unlimited_users.length ? a.unlimited_users.join(SC.lang === "fa" ? "، " : ", ") : T("None");
    $("alloc-quota").classList.toggle("error", a.over_available);
  }

  function renderUsers() {
    const k = sort.key;
    const sign = sort.dir === "ascending" ? 1 : -1;
    const rows = [...users].sort((x, y) => {
      const a = x[k] ?? (k === "quota" ? Infinity : -1);
      const b = y[k] ?? (k === "quota" ? Infinity : -1);
      return sign * (typeof a === "string" ? a.localeCompare(b) : a - b);
    });
    root.querySelectorAll("#usage-table th[data-sort]").forEach((th) =>
      (th.dataset.sort === k ? th.setAttribute("aria-sort", sort.dir) : th.removeAttribute("aria-sort")));
    $("usage-body").replaceChildren(...rows.map((u) => el("tr", {},
      el("th", { scope: "row" }, el("span", { dir: "auto", text: u.username }),
        u.disabled ? el("span", { class: "badge badge-danger", text: T("Disabled") }) : null),
      el("td", { class: "num", "data-label": T("Used"), text: `${formatBytes(u.used)} · ${num(u.file_count)} ${T("files")}` }),
      el("td", { class: "num", "data-label": T("Quota"), text: u.quota ? formatBytes(u.quota) : T("Unlimited") }),
      el("td", { class: "num", "data-label": T("% of quota"), text: pct(u.pct_quota) }),
      el("td", { class: "num", "data-label": T("% of disk"), text: pct(u.pct_disk) }),
      el("td", { class: "num", "data-label": T("Share of cloud data"), text: pct(u.pct_cloud) }))));
  }

  root.querySelectorAll("#usage-table th[data-sort] .sort").forEach((b) => b.addEventListener("click", () => {
    const key = b.closest("th").dataset.sort;
    sort = { key, dir: sort.key === key && sort.dir === "descending" ? "ascending" : (key === "username" && sort.key !== key ? "ascending" : "descending") };
    renderUsers();
  }));

  function renderLargest(list) {
    $("largest-body").replaceChildren(...(list.length ? list.map((f) => el("tr", {},
      el("th", { scope: "row" }, el("span", { dir: "auto", text: f.name })),
      el("td", { "data-label": T("Owner"), dir: "auto", text: f.owner }),
      el("td", { class: "num", "data-label": T("Size"), text: formatBytes(f.size) }),
      el("td", { "data-label": T("Uploaded"), text: SC.formatDate(f.created_at) })))
      : [el("tr", {}, el("td", { colspan: 4, class: "muted", text: T("No files yet.") }))]));
  }

  function renderBackups(b) {
    $("bk-last").textContent = b.last
      ? `${when(b.last)} (${T("{age} hours ago", { age: num(b.age_hours, 1) })})` : T("Never");
    $("bk-timer").textContent = b.timer === null ? T("Unknown (not a systemd install)") : (b.timer ? T("On (daily at 03:00)") : T("Off"));
    $("bk-folder").textContent = b.folder;
    $("bk-keep").textContent = T("Keeps the newest {n}", { n: num(b.keep) });
    $("bk-count").textContent = T("{n} database backups", { n: num(b.count) });
    $("bk-body").replaceChildren(...b.archives.map((a) => el("tr", {},
      el("td", { dir: "ltr", text: a.name }), el("td", { text: when(a.mtime) }), el("td", { class: "num", text: formatBytes(a.size) }))));
    $("backup-now").disabled = !b.writable;
  }

  function renderRun(run) {
    const busy = run && run.status === "running";
    $("backup-progress").hidden = !busy;
    $("backup-now").setAttribute("aria-busy", String(busy));
    if (busy) $("backup-now").disabled = true;
    if (!run) { $("backup-run").textContent = ""; return busy; }
    const name = run.path ? run.path.split(/[\\/]/).pop() : "";
    $("backup-run").textContent = busy ? T("Backing up…")
      : run.status === "done" ? `${T("Last manual backup finished")}: ${name} · ${when(run.finished_at)}`
        : `${T("Backup failed")}: ${T(run.error || "")}`;
    $("backup-run").className = run.status === "failed" ? "error" : "muted";
    return busy;
  }

  async function load() {
    root.setAttribute("aria-busy", "true");
    try {
      const d = await api("/api/admin/system");
      users = d.users;
      renderWarnings([...d.warnings, ...d.backups.warnings]);
      renderDisk(d.disk);
      renderAllocation(d.allocation);
      renderUsers();
      renderLargest(d.largest);
      renderBackups(d.backups);
      if (renderRun(d.backup_run)) poll();
      $("system-updated").textContent = `${T("Updated")} ${when(d.generated_at)} · ${T("Figures are refreshed at most once a minute.")}`;
    } catch (e) {
      $("system-warnings").replaceChildren(el("div", { class: "alert alert-error", role: "alert" }, SC.icon("alert"), el("span", { text: e.message })));
    } finally {
      root.setAttribute("aria-busy", "false");
    }
  }

  async function poll() {
    clearTimeout(pollTimer);
    try {
      const { run } = await api("/api/admin/backup");
      if (renderRun(run)) { pollTimer = setTimeout(poll, 1000); return; }
      toast(run.status === "done" ? T("Database backup finished.") : `${T("Backup failed")}: ${T(run.error || "")}`,
        run.status === "done" ? "success" : "error");
      load();
    } catch (e) {
      pollTimer = setTimeout(poll, 3000);
    }
  }

  $("backup-now").addEventListener("click", async () => {
    $("backup-now").disabled = true;
    try {
      const { run } = await api("/api/admin/backup", { method: "POST" });
      renderRun(run);
      poll();
    } catch (e) {
      toast(e.message, "error");
      if (e.data?.run) { renderRun(e.data.run); poll(); } else $("backup-now").disabled = false;
    }
  });

  load();
})();

/* Android app: upload the APK, release notes, minimum version */
(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("apk-upload-form");
  if (!form) return;
  const { api, toast, formatBytes } = SC;
  const T = SC.t;
  const bar = $("apk-progress");

  function render(a) {
    $("apk-none").hidden = Boolean(a);
    $("apk-info").hidden = !a;
    for (const f of $("apk-info-form").elements) f.disabled = !a;
    if (!a) return;
    $("apk-version").textContent = `${a.version_name} (${a.version_code})`;
    $("apk-size").textContent = formatBytes(a.size);
    $("apk-sha").textContent = a.sha256;
    $("apk-date").textContent = new Date(a.uploaded_at * 1000).toLocaleString(SC.lang);
    $("apk-notes-fa").value = a.notes.fa || "";
    $("apk-notes-en").value = a.notes.en || "";
    const m = a.min_version_code;  // 10001 -> "1.0.1" (major*10000 + minor*100 + patch)
    $("apk-min").value = m ? `${Math.floor(m / 10000)}.${Math.floor(m / 100) % 100}.${m % 100}` : "";
  }

  async function load() {
    try {
      render(await api("/api/app/android"));
    } catch (e) {
      if (e.status === 404) render(null); else toast(e.message, "error");
    }
  }

  function progress(pct) {
    bar.firstElementChild.style.inlineSize = `${pct}%`;
    bar.setAttribute("aria-valuenow", String(Math.round(pct)));
  }

  // XHR, not fetch: upload progress for a file of tens of MB.
  function send(file, force) {
    return new Promise((resolve, reject) => {
      const body = new FormData();
      body.append("apk", file);
      if (force) body.append("force", "1");
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/admin/app/android");
      xhr.setRequestHeader("X-CSRFToken", SC.csrf);
      xhr.responseType = "json";
      xhr.upload.onprogress = (e) => { if (e.lengthComputable) progress((100 * e.loaded) / e.total); };
      xhr.onload = () => {
        const d = xhr.response || {};
        if (xhr.status < 400 && d.success !== false) { resolve(d); return; }
        const err = new Error(d.error ? T(d.error) : `${T("Request failed")} (HTTP ${xhr.status})`);
        err.status = xhr.status;
        err.data = d;
        reject(err);
      };
      xhr.onerror = () => reject(new Error(T("Request failed")));
      xhr.send(body);
    });
  }

  /* Upload by hand or from GitHub: attempt(force) sends the request; an older version asks first. */
  async function install(btn, attempt, { indeterminate = false } = {}) {
    const buttons = [$("apk-upload"), $("apk-github")];
    buttons.forEach((b) => { b.disabled = true; });
    btn.setAttribute("aria-busy", "true");
    bar.classList.toggle("progress-indeterminate", indeterminate);
    bar.hidden = false;
    progress(0);
    if (indeterminate) bar.removeAttribute("aria-valuenow");  // no percentage to report
    if (indeterminate) $("apk-status").textContent = T("Downloading the latest release from GitHub…");
    try {
      let r;
      try {
        r = await attempt(false);
      } catch (err) {
        if (!err.data?.downgrade) throw err;
        const ok = await SC.confirm(T("Version {uploaded} is older than the current version {current}. Phones that already have the newer version will not be offered it. Replace the current APK anyway?",
          { uploaded: err.data.uploaded, current: err.data.current }), { title: T("Older version"), confirmText: T("Replace"), danger: true });
        if (!ok) return;
        progress(0);
        r = await attempt(true);
      }
      render(r.app);
      form.reset();
      toast(r.unchanged ? T("Version {version} is already the current one.", { version: r.app.version_name })
        : T("Android app {version} uploaded.", { version: r.app.version_name }), "success");
    } catch (err) {
      toast(err.message, "error", 10000);
    } finally {
      buttons.forEach((b) => { b.disabled = false; });
      btn.removeAttribute("aria-busy");
      bar.hidden = true;
      $("apk-status").textContent = "";
    }
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const file = $("apk-file").files[0];
    if (!file) { toast(T("Choose an APK file."), "error"); $("apk-file").focus(); return; }
    install($("apk-upload"), (force) => send(file, force));
  });

  $("apk-github").addEventListener("click", (e) => install(e.currentTarget,
    (force) => api("/api/admin/app/android/github", { method: "POST", json: { force } }), { indeterminate: true }));

  $("apk-info-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = e.target.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
      const r = await api("/api/admin/app/android", { method: "PATCH", json: {
        notes: { fa: $("apk-notes-fa").value, en: $("apk-notes-en").value },
        min_version_code: $("apk-min").value.trim() || null } });
      render(r.app);
      toast(T("Settings saved."), "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  load();
})();

/* The admin app's APK: fetched from GitHub into the server, so the admin's phone can install it from here. */
(() => {
  const $ = (id) => document.getElementById(id);
  const btn = $("admin-apk-github");
  if (!btn) return;
  const { api, toast, formatBytes } = SC;
  const T = SC.t;

  function render(a) {
    $("admin-apk-none").hidden = Boolean(a);
    $("admin-apk-info").hidden = !a;
    $("admin-apk-download").hidden = !a;
    if (!a) return;
    $("admin-apk-version").textContent = `${a.version_name} (${a.version_code})`;
    $("admin-apk-size").textContent = formatBytes(a.size);
    $("admin-apk-date").textContent = new Date(a.uploaded_at * 1000).toLocaleString(SC.lang);
  }

  async function load() {
    try {
      render(await api("/api/admin/app/admin"));
    } catch (e) {
      if (e.status === 404) render(null); else toast(e.message, "error");
    }
  }

  const fetchLatest = (force) => api("/api/admin/app/admin/github", { method: "POST", json: { force } });

  btn.addEventListener("click", async () => {
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    $("admin-apk-status").textContent = T("Downloading the latest release from GitHub…");
    try {
      let r;
      try {
        r = await fetchLatest(false);
      } catch (err) {
        if (!err.data?.downgrade) throw err;
        const ok = await SC.confirm(T("Version {uploaded} is older than the current version {current}. Phones that already have the newer version will not be offered it. Replace the current APK anyway?",
          { uploaded: err.data.uploaded, current: err.data.current }), { title: T("Older version"), confirmText: T("Replace"), danger: true });
        if (!ok) return;
        r = await fetchLatest(true);
      }
      render(r.app);
      toast(r.unchanged ? T("Version {version} is already the current one.", { version: r.app.version_name })
        : T("Admin app {version} downloaded.", { version: r.app.version_name }), "success");
    } catch (err) {
      toast(err.message, "error", 10000);
    } finally {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      $("admin-apk-status").textContent = "";
    }
  });

  load();
})();
