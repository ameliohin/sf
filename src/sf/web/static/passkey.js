// Passkeys (WebAuthn) for the login and account pages. The server sends the options as
// JSON with base64url fields; the browser API wants ArrayBuffers, and back again.
(function () {
  "use strict";
  function b64urlToBuf(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) s += "=";
    var bin = atob(s), out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  }
  function bufToB64url(buf) {
    var bytes = new Uint8Array(buf), bin = "";
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function csrf() {
    var tag = document.querySelector("input[name=csrf_token]");
    return tag ? tag.value : "";
  }
  function post(url, body) {
    return fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: JSON.stringify(body || {})
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.error || data.detail || ("HTTP " + r.status));
        return data;
      });
    });
  }
  function encode(cred) {
    var r = cred.response, out = {
      id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
      clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      response: { clientDataJSON: bufToB64url(r.clientDataJSON) }
    };
    if (r.attestationObject) {
      out.response.attestationObject = bufToB64url(r.attestationObject);
      if (r.getTransports) out.response.transports = r.getTransports();
    } else {
      out.response.authenticatorData = bufToB64url(r.authenticatorData);
      out.response.signature = bufToB64url(r.signature);
      if (r.userHandle) out.response.userHandle = bufToB64url(r.userHandle);
    }
    if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
    return out;
  }
  function showError(e) {
    var box = document.querySelector("[data-passkey-error]");
    if (!box) return;
    box.textContent = (e && e.name === "NotAllowedError") ? "Cancelled, or the passkey wasn't allowed." : String(e.message || e);
    box.hidden = false;
  }

  function login(button) {
    var next = button.closest("[data-passkey-login]").dataset.next || "/";
    post("/login/passkey/options").then(function (o) {
      o.challenge = b64urlToBuf(o.challenge);
      (o.allowCredentials || []).forEach(function (c) { c.id = b64urlToBuf(c.id); });
      return navigator.credentials.get({ publicKey: o });
    }).then(function (cred) {
      return post("/login/passkey", { credential: encode(cred), next: next });
    }).then(function (data) { location.assign(data.redirect || "/"); }).catch(showError);
  }

  function add() {
    var name = (document.querySelector("[data-passkey-name]") || {}).value || "";
    post("/account/passkeys/options").then(function (o) {
      o.challenge = b64urlToBuf(o.challenge);
      o.user.id = b64urlToBuf(o.user.id);
      (o.excludeCredentials || []).forEach(function (c) { c.id = b64urlToBuf(c.id); });
      return navigator.credentials.create({ publicKey: o });
    }).then(function (cred) {
      return post("/account/passkeys", { credential: encode(cred), name: name });
    }).then(function (data) { location.assign(data.redirect || "/account"); }).catch(showError);
  }

  function init() {
    var ok = !!(window.PublicKeyCredential && navigator.credentials);
    document.querySelectorAll("[data-passkey-login], [data-passkey-add]").forEach(function (el) {
      el.hidden = !ok;
    });
    var note = document.querySelector("[data-passkey-unsupported]");
    if (note) note.hidden = ok;
  }
  document.addEventListener("click", function (e) {
    var button = e.target.closest("[data-passkey-action]");
    if (!button) return;
    e.preventDefault();
    if (button.dataset.passkeyAction === "login") login(button); else add();
  });
  document.addEventListener("DOMContentLoaded", init);
  document.addEventListener("htmx:afterSettle", init);
})();
