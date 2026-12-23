(function () {
  "use strict";
  var base = window.location.pathname.replace(/\/+$/, "");
  var out = document.getElementById("pd-json");
  var status = document.getElementById("pd-status");
  var btnNew = document.getElementById("pd-new");
  var btnVerify = document.getElementById("pd-verify");
  var btnDownload = document.getElementById("pd-download");
  if (!out) return;

  function show(msg, ok) {
    status.textContent = msg;
    status.style.color = ok ? "#3ddc84" : "#ff8a8a";
  }

  function pretty(v) {
    return JSON.stringify(v, null, 2);
  }

  btnNew.addEventListener("click", function () {
    show("Signing a fresh record\u2026", true);
    fetch(base + "/record", { credentials: "omit" })
      .then(function (r) { return r.json(); })
      .then(function (rec) {
        out.value = pretty(rec);
        var v = rec.verification || {};
        show("Signed. Server check: Ed25519 " + (v.ed25519 ? "\u2713" : "\u2717") +
             " \u00b7 ML-DSA-65 " + (v.mldsa ? "\u2713" : "\u2717") +
             " \u00b7 key id " + (v.kid_match ? "\u2713" : "\u2717"), !!v.ok);
      })
      .catch(function () { show("Could not load a record. Try again.", false); });
  });

  btnVerify.addEventListener("click", function () {
    var body;
    try { body = JSON.parse(out.value); }
    catch (e) { show("That is not valid JSON.", false); return; }
    show("Verifying\u2026", true);
    fetch(base + "/verify", {
      method: "POST",
      credentials: "omit",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    })
      .then(function (r) { return r.json(); })
      .then(function (v) {
        show("Payload hash " + (v.payload_hash_ok ? "\u2713" : "\u2717") +
             " \u00b7 key id " + (v.kid_match ? "\u2713" : "\u2717") +
             " \u00b7 Ed25519 " + (v.ed25519 ? "\u2713" : "\u2717") +
             " \u00b7 ML-DSA-65 " + (v.mldsa ? "\u2713" : "\u2717") +
             " \u2192 " + (v.ok ? "VALID" : "REJECTED"), !!v.ok);
      })
      .catch(function () { show("Verify request failed.", false); });
  });

  btnDownload.addEventListener("click", function () {
    if (!out.value) { show("Sign a record first.", false); return; }
    var blob = new Blob([out.value], { type: "application/json" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "sincor-signed-authorization-record.json";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 500);
  });
})();
