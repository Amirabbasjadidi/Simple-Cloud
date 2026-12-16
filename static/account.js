"use strict";

const T = SC.t;
const { qrImage } = SC;
document.getElementById("password-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const current = document.getElementById("current-password");
  const next = document.getElementById("new-password");
  const repeat = document.getElementById("confirm-password");
  if (next.value !== repeat.value) {
    SC.toast(T("The new passwords do not match."), "error");
    repeat.focus();
    return;
  }
  try {
    await SC.api("/api/account/password", {
      method: "POST", json: { current_password: current.value, new_password: next.value },
    });
    SC.toast(T("Password changed."), "success");
    e.target.reset();
    if (document.querySelector(".alert-warning")) setTimeout(() => (window.location.href = "/files"), 800);
  } catch (err) {
    SC.toast(err.message, "error");
  }
});

/* Two-factor authentication */
(() => {
  document.getElementById("totp-start")?.addEventListener("click", async (e) => {
    try {
      const r = await SC.api("/api/account/totp/setup", { method: "POST" });
      document.getElementById("totp-qr").replaceChildren(qrImage(r.uri, 200, ""));
      document.getElementById("totp-secret").textContent = r.secret.replace(/(.{4})/g, "$1 ").trim();
      document.getElementById("totp-setup").hidden = false;
      e.target.hidden = true;
      document.getElementById("tfa-code").focus();
    } catch (err) {
      SC.toast(err.message, "error");
    }
  });
  document.getElementById("totp-enable-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await SC.api("/api/account/totp/enable", { method: "POST", json: { code: document.getElementById("tfa-code").value } });
      SC.toast(T("Two-factor authentication is on."), "success");
      setTimeout(() => location.reload(), 800);
    } catch (err) {
      SC.toast(err.message, "error");
    }
  });
  document.getElementById("totp-disable-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await SC.api("/api/account/totp/disable", { method: "POST", json: {
        password: document.getElementById("tfa-off-password").value, code: document.getElementById("tfa-off-code").value } });
      SC.toast(T("Two-factor authentication is off."), "success");
      setTimeout(() => location.reload(), 800);
    } catch (err) {
      SC.toast(err.message, "error");
    }
  });
})();

/* Network drive: \server\share address, sign-in name and a separate drive password. */
(() => {
  const card = document.getElementById("drive-card");
  if (!card) return;
  const $ = (id) => document.getElementById(id);
  const form = $("drive-password-form");

  async function load() {
    let d;
    try {
      d = await SC.api("/api/drive");
    } catch (err) {
      SC.toast(err.message, "error");
      return;
    }
    if (!d.available) return;
    card.hidden = false;
    const [badge, cls, text] = !d.enabled
      ? [T("Off"), "", T("The network drive isn't turned on for your account. Ask your administrator.")]
      : !d.password_set
        ? [T("Not set up"), "badge-warning", T("Set a drive password below, then connect from your computer.")]
        : [T("Ready"), "badge-success", T("Drive password set on {date}.", { date: new Date(d.password_set_at * 1000).toLocaleString(SC.lang) })];
    $("drive-badge").className = `badge ${cls}`.trim();
    $("drive-badge").textContent = badge;
    $("drive-status-text").textContent = text;
    $("drive-details").hidden = !d.enabled;
    if (d.enabled) {
      $("drive-address").textContent = d.address;
      $("drive-login").textContent = d.login;
    }
  }

  $("drive-copy").addEventListener("click", () => SC.copy($("drive-address").textContent,
    { done: T("Address copied."), title: T("Network drive"), label: T("Copy this address") }));

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const next = $("drive-new");
    const repeat = $("drive-repeat");
    if (next.value !== repeat.value) {
      SC.toast(T("The new passwords do not match."), "error");
      repeat.focus();
      return;
    }
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      await SC.api("/api/drive/password", { method: "POST", json: { current_password: $("drive-current").value, password: next.value } });
      SC.toast(T("Drive password saved."), "success");
      form.reset();
      load();
    } catch (err) {
      SC.toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  load();
})();

/* Devices: pair a phone with a QR code, list and sign out devices. Admins also pair the admin app,
   after the password (and 2FA code) again; its code works only in the admin app. */
(() => {
  const list = document.getElementById("device-list");
  if (!list) return;
  const { api, toast, el } = SC;
  const dlg = document.getElementById("device-dialog");
  const status = document.getElementById("device-status");
  const newCode = document.getElementById("device-new-code");
  const q = (name) => (SC.lang === "fa" ? `«⁨${name}⁩»` : `“⁨${name}⁩”`);
  let known = new Set();
  let poll = null;
  let expiry = null;
  let adminCreds = null;  // set while pairing the admin app

  const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString(SC.lang) : T("never"));

  async function load() {
    try {
      const { devices } = await api("/api/devices");
      known = new Set(devices.map((d) => d.id));
      list.replaceChildren(...(devices.length ? devices.map((d) => el("li", { class: "share-row" },
        el("div", { class: "share-info" },
          el("strong", { dir: "auto", text: d.name },
            d.admin ? [" ", el("span", { class: "badge badge-primary", text: T("Admin app") })] : null),
          el("span", { class: "muted", text: [d.platform, d.app_version, `${T("Last used")}: ${when(d.last_seen)}`].filter(Boolean).join(" · ") })),
        el("div", { class: "row-actions" },
          el("button", { type: "button", class: "btn btn-sm btn-danger-ghost", text: T("Sign out"),
            "aria-label": `${T("Sign out")}: ${d.name}`, onclick: () => revoke(d) }))))
        : [el("li", { class: "muted", text: T("No devices yet.") })]));
      return devices;
    } catch (e) {
      list.replaceChildren(el("li", { class: "error", role: "alert", text: e.message }));
      return [];
    }
  }

  async function revoke(d) {
    if (!(await SC.confirm(`${q(d.name)} ${T("will be signed out. To use it again, pair it again.")}`,
      { title: T("Sign out device?"), confirmText: T("Sign out"), danger: true }))) return;
    try {
      await api(`/api/devices/${d.id}`, { method: "DELETE" });
      toast(T("Device signed out."), "success");
      load();
    } catch (e) { toast(e.message, "error"); }
  }

  function tick() {
    const left = Math.round((expiry - Date.now()) / 1000);
    if (left <= 0) {
      status.textContent = adminCreds ? T("This code has expired. Close this window and add the admin app again.")
        : T("This code has expired.");
      newCode.hidden = Boolean(adminCreds);  // a new admin code needs the password (and a fresh 2FA code) again
      document.getElementById("device-qr").replaceChildren();
      stop();
      return;
    }
    // Whole minutes only: a live region that changed every second would keep interrupting.
    const text = T("Waiting for the app… the code works for about {n} more minutes.", { n: SC.num(Math.ceil(left / 60)) });
    if (status.textContent !== text) status.textContent = text;
  }

  async function check() {
    tick();
    if (!poll) return;
    const devices = await api("/api/devices").catch(() => null);
    const added = devices?.devices.find((d) => !known.has(d.id));
    if (added) {
      stop();
      dlg.close();
      toast(`${q(added.name)} ${T("is now connected.")}`, "success");
      load();
    }
  }

  function stop() { clearInterval(poll); poll = null; }

  function show(p) {
    newCode.hidden = true;
    document.getElementById("device-qr").replaceChildren(
      qrImage(p.uri, 220, T("QR code for pairing the app. The same code is written below.")));
    document.getElementById("device-server").textContent = p.server;
    document.getElementById("device-code").textContent = p.code;
    expiry = Date.now() + (p.expires_at * 1000 - Date.now());
    stop();
    poll = setInterval(check, 3000);
    tick();
  }

  async function start() {
    newCode.hidden = true;
    addBtn.disabled = newCode.disabled = true;  // one pairing request at a time
    document.getElementById("device-qr").replaceChildren();
    document.getElementById("device-code").textContent = "";
    status.textContent = T("Loading…");
    try {
      const p = await api("/api/devices/pairing", { method: "POST", json: adminCreds || {} });
      show(p);
    } catch (e) {
      toast(e.message, "error");
    } finally {
      addBtn.disabled = newCode.disabled = false;
    }
  }

  function setKind(admin) {
    dlg.querySelectorAll("[data-kind]").forEach((li) => { li.hidden = li.dataset.kind !== (admin ? "admin" : "user"); });
    const title = document.getElementById("device-dialog-title");
    title.textContent = admin ? title.dataset.admin : title.dataset.user;
  }

  // Open at once (the QR space is reserved), then fetch: immediate feedback on the tap.
  async function open() {
    adminCreds = null;
    setKind(false);
    const listed = load();  // the current devices, so the new one can be recognised
    SC.openDialog(dlg).then(() => { stop(); adminCreds = null; });
    await listed;
    start();
  }

  newCode.addEventListener("click", start);
  const addBtn = document.getElementById("device-add");
  addBtn.addEventListener("click", open);

  const auth = document.getElementById("admin-auth-dialog");
  if (auth) {
    const form = document.getElementById("admin-auth-form");
    const err = document.getElementById("admin-auth-error");
    const pw = document.getElementById("admin-auth-password");
    const code = document.getElementById("admin-auth-code");  // only when 2FA is on
    const submit = document.getElementById("admin-auth-submit");
    document.getElementById("device-add-admin").addEventListener("click", () => {
      form.reset();
      err.hidden = true;
      auth.showModal();
      pw.focus();
    });
    auth.querySelector('button[value="cancel"]').addEventListener("click", () => auth.close());
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const creds = { admin: true, password: pw.value, code: code ? code.value.trim() : undefined };
      if (!creds.password || (code && !creds.code)) {
        err.textContent = T("Enter your password and the current code.");
        err.hidden = false;
        (creds.password ? code : pw).focus();
        return;
      }
      submit.disabled = true;
      submit.setAttribute("aria-busy", "true");
      try {
        // Checked here, so a wrong password shows next to the fields; the code itself comes after.
        const listed = load();
        const p = await api("/api/devices/pairing", { method: "POST", json: creds });
        auth.close();
        adminCreds = creds;
        setKind(true);
        SC.openDialog(dlg).then(() => { stop(); adminCreds = null; });
        await listed;
        show(p);
      } catch (ex) {
        err.textContent = ex.message;
        err.hidden = false;
        if (code) code.value = "";
        pw.focus();
      } finally {
        submit.disabled = false;
        submit.removeAttribute("aria-busy");
      }
    });
  }
  load();
})();
