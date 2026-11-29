"use strict";

const T = SC.t;

/* A QR code with whole pixels per module and the standard 4-module white quiet zone (ISO/IEC
   18004), as big as fits in maxPx: scaling to a fixed size blurred the modules and made scanning
   from a monitor unreliable. */
function qrImage(text, maxPx, alt) {
  const qr = qrcode(0, "M");  // vendored qrcode-generator
  qr.addData(text);
  qr.make();
  const modules = qr.getModuleCount() + 8;  // + 4 quiet-zone modules on each side
  const cell = Math.max(2, Math.floor(maxPx / modules));
  return SC.el("img", { src: qr.createDataURL(cell, cell * 4), alt, width: cell * modules, height: cell * modules });
}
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

/* Devices: pair a phone with a QR code, list and sign out devices. */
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

  const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString(SC.lang) : T("never"));

  async function load() {
    try {
      const { devices } = await api("/api/devices");
      known = new Set(devices.map((d) => d.id));
      list.replaceChildren(...(devices.length ? devices.map((d) => el("li", { class: "share-row" },
        el("div", { class: "share-info" },
          el("strong", { dir: "auto", text: d.name }),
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
      status.textContent = T("This code has expired.");
      newCode.hidden = false;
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

  async function start() {
    newCode.hidden = true;
    addBtn.disabled = newCode.disabled = true;  // one pairing request at a time
    document.getElementById("device-qr").replaceChildren();
    document.getElementById("device-code").textContent = "";
    status.textContent = T("Loading…");
    try {
      const p = await api("/api/devices/pairing", { method: "POST" });
      document.getElementById("device-qr").replaceChildren(
        qrImage(p.uri, 220, T("QR code for pairing the app. The same code is written below.")));
      document.getElementById("device-server").textContent = p.server;
      document.getElementById("device-code").textContent = p.code;
      expiry = Date.now() + (p.expires_at * 1000 - Date.now());
      stop();
      poll = setInterval(check, 3000);
      tick();
    } catch (e) {
      toast(e.message, "error");
    } finally {
      addBtn.disabled = newCode.disabled = false;
    }
  }

  newCode.addEventListener("click", start);
  const addBtn = document.getElementById("device-add");
  addBtn.addEventListener("click", async () => {
    // Open at once (the QR space is reserved), then fetch: immediate feedback on the tap.
    const listed = load();  // the current devices, so the new one can be recognised
    SC.openDialog(dlg).then(stop);
    await listed;
    start();
  });
  load();
})();
