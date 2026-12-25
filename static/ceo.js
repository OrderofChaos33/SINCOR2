(function () {
  "use strict";
  var base = window.location.pathname.replace(/\/+$/, "");
  var token = base.split("/").pop();
  var $ = function (id) { return document.getElementById(id); };

  // PWA manifest + service worker (scoped to this private path).
  var m = $("ceo-manifest");
  if (m) m.href = base + "/manifest.webmanifest";
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register(base + "/sw.js", { scope: base + "/" }).catch(function () {});
  }

  function fmtUsd(v) {
    if (v === null || v === undefined) return "—";
    return "$" + Number(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function num(v) { return (v === null || v === undefined) ? "—" : v; }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function ago(iso) {
    if (!iso) return "";
    var t = Date.parse(iso); if (isNaN(t)) return iso;
    var min = Math.round((Date.now() - t) / 60000);
    if (min < 1) return "just now";
    if (min < 60) return min + "m ago";
    if (min < 2880) return Math.round(min / 60) + "h ago";
    return Math.round(min / 1440) + "d ago";
  }

  var pending = [];

  function render(d) {
    $("upd").textContent = "updated " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    $("errs").innerHTML = (d.errors || []).map(function (e) {
      return '<div class="err">' + esc(e) + "</div>";
    }).join("");

    var rev = d.revenue || {};
    $("rev-t").textContent = fmtUsd(rev.today_usd);
    $("rev-ts").textContent = "all time " + fmtUsd(rev.all_time_usd) +
      (rev.pending_paypal_orders ? " · " + rev.pending_paypal_orders + " checkout links open" +
        (rev.last_open_checkout_at ? " (last " + ago(rev.last_open_checkout_at) + ")" : "") : "");
    $("rev-7").textContent = fmtUsd(rev.last_7_days_usd);
    $("rev-7s").textContent = "30d " + fmtUsd(rev.last_30_days_usd);

    var o = d.outreach || {};
    $("os-t").textContent = num(o.ok ? o.sent_today : null);
    $("os-ts").textContent = o.ok ? "via Resend" : "no metrics yet";
    $("os-7").textContent = num(o.ok ? (o.sent_7d + (o.followups_7d || 0)) : null);
    $("os-c").textContent = num(o.ok ? o.contacted_7d : null);
    $("os-r").textContent = num(o.ok ? o.replies_7d : null);
    var vs = o.variants || {};
    $("os-rs").textContent = Object.keys(vs).length ? Object.keys(vs).map(function (k) {
      return k + " " + vs[k].sent + "/" + vs[k].replied;
    }).join(" · ") + " (sent/replied)" : "no variant data";
    if (o.last_cycle_at) {
      $("os-l").textContent = o.last_cycle_sent + " sent · " + ago(o.last_cycle_at);
      $("os-ls").textContent = (o.recent_cycles || []).slice(0, 5).map(function (c) {
        return esc(ago(c.at)) + ": " + c.sent;
      }).join(" · ");
      $("ocycles").innerHTML = (o.recent_cycles || []).map(function (c) {
        return '<div class="row"><div class="m">' + esc(ago(c.at)) + " · " + esc(c.detail || "") + "</div></div>";
      }).join("");
    } else {
      $("os-l").textContent = "—";
      $("os-ls").textContent = "cycle telemetry starts with the next send cycle";
      $("ocycles").innerHTML = '<div class="row"><div class="m">No cycles recorded yet.</div></div>';
    }

    var e = d.engine || {};
    $("q").textContent = num(e.queue_in_settlement);
    $("qs").textContent = e.by_state ? Object.keys(e.by_state).map(function (k) {
      return k + " " + e.by_state[k];
    }).join(" · ") : "";
    $("ag").textContent = num(e.agents_active_24h);
    $("b2d").innerHTML = num(e.minutes_bid_to_assigned_24h) + "<small>min</small>";
    $("b2ds").textContent = "bid → assigned, median, last 24h";
    $("p2d").innerHTML = num(e.minutes_posted_to_done_24h) + "<small>min</small>";
    $("sph").textContent = num(e.settled_per_hour_6h);
    $("pph").textContent = num(e.posted_per_hour_6h);

    var p = d.pipeline || {};
    $("lt").textContent = num(p.leads_total);
    $("lts").textContent = p.leads_by_stage ? Object.keys(p.leads_by_stage).map(function (k) {
      return k + " " + p.leads_by_stage[k];
    }).join(" · ") : "";
    $("lc").textContent = num(p.leads_active);

    $("conv").innerHTML = (p.conversations || []).length ? p.conversations.map(function (c) {
      return '<div class="row"><div>' + esc(c.org || c.email) +
        '<span class="pill ' + (c.outcome === "declined" ? "bad" : c.outcome ? "gold" : "") + '">' +
        esc(c.outcome || c.last_direction || "") + "</span></div>" +
        '<div class="m">' + esc(c.subject || "") + " · " + esc(ago(c.last_at)) +
        " · " + c.messages + " msgs</div></div>";
    }).join("") : '<div class="row"><div class="m">No logged threads yet.</div></div>';
    var r = d.replies || {};
    var hb = r.heartbeat || {};
    var hbTxt = hb.status ? ("poller: " + hb.status + (hb.age_min != null ? " · " + Math.round(hb.age_min) + "m ago" : "")) : "poller: no heartbeat yet";
    if (r.enabled || r.replied_7d) {
      $("conv").innerHTML = '<div class="row"><div>Auto-replies (5-min SLA)<span class="pill gold">' +
        (r.enabled ? "on" : "off") + '</span></div><div class="m">' + r.replied_7d +
        " answered in 7d · " + (r.needs_human || []).length + " need you" +
        (r.last_inbound_at ? " · last inbound " + ago(r.last_inbound_at) : "") +
        " · " + esc(hbTxt) + "</div></div>" +
        $("conv").innerHTML;
    }

    var t = d.treasury || {};
    $("tr").innerHTML = fmtUsd(t.usdc) + "<small>USDC</small>";
    $("trs").textContent = (t.eth === null ? "ETH —" : t.eth + " ETH") +
      " · " + (t.address || "") + (t.error ? " · " + t.error : "");

    var c = d.checks || {};
    function chk(label, ok, extra) {
      var cls = ok === true ? "ok" : (ok === false ? "bad" : "");
      return '<div class="chk"><span>' + esc(label) + '</span><span class="pill ' + cls + '">' +
        esc(extra || (ok === true ? "on" : ok === false ? "off" : "?")) + "</span></div>";
    }
    $("checks").innerHTML =
      chk("PayPal checkout", c.paypal_rest_configured, c.paypal_rest_configured ? "live" : "off") +
      chk("Outreach postal address", c.outreach_postal_address_set, c.outreach_postal_address_set ? "set" : "unset → cold cycle off") +
      chk("Activity engine", c.activity_engine_enabled, e.fresh_minutes !== undefined ? "snap " + num(e.fresh_minutes) + "m" : undefined) +
      chk("Auto-reply (2-min poll)", c.reply_responder_enabled && (c.zoho_app_password_len || 0) >= 16,
        c.reply_responder_enabled ? ((c.zoho_app_password_len || 0) >= 16 ? "armed" : "Zoho creds invalid") : "off") +
      chk("Zoho app password", (c.zoho_app_password_len || 0) >= 16, c.zoho_app_password_len ? c.zoho_app_password_len + " of 16 chars" : "missing") +
      chk("Resend webhook", c.resend_webhook_configured, c.resend_webhook_configured ? "live" : "missing secret") +
      chk("Sending mailboxes", (c.outreach_mailboxes || 0) > 0, (c.outreach_mailboxes || 0) + " in ramp");

    var apps = d.approvals || [];
    function pill(a) {
      if (a.status === "pending") return '<span class="pill gold">waiting on you</span>';
      if (a.status === "acknowledged") return '<span class="pill">you marked done · checking</span>';
      if (a.status === "resolved") return '<span class="pill ok">done ' + esc(ago(a.decided_at)) + "</span>";
      return '<span class="pill ok">approved ' + esc(ago(a.decided_at)) + "</span>";
    }
    function rowHtml(a) {
      var link = a.link ? ' <a class="lk" target="_blank" rel="noopener" href="' + esc(a.link) + '">' +
        esc(a.link_label || "Open") + " &rarr;</a>" : "";
      return '<div class="row"><div>' + esc(a.title) + pill(a) + '</div><div class="m">' +
        esc(a.detail) + link + "</div></div>";
    }
    var isOpen = function (a) { return a.status === "pending" || a.status === "acknowledged"; };
    var openItems = apps.filter(isOpen);
    var closed = apps.filter(function (a) { return !isOpen(a); });
    $("apps").innerHTML = (openItems.length ? openItems.map(rowHtml).join("")
      : '<div class="row"><div class="m">Nothing waiting on you.</div></div>') +
      (closed.length ? '<div class="row"><div class="m">Cleared: ' +
        closed.slice(0, 6).map(function (a) { return esc(a.title); }).join(" · ") + "</div></div>" : "");
    pending = apps.filter(function (a) { return a.status === "pending"; });

    var cur = pending[0];
    var btn = $("ga-btn");
    if (cur) {
      $("ga-t").textContent = cur.title;
      $("ga-d").textContent = cur.detail;
      btn.classList.remove("empty");
    } else {
      $("ga-t").textContent = "Nothing waiting on you";
      $("ga-d").textContent = "Every decision is approved and every action is cleared. New items appear here within a minute.";
      btn.classList.add("empty");
    }
  }

  function load() {
    fetch(base + "/data", { credentials: "omit", cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(render)
      .catch(function () { $("upd").textContent = "offline — retrying"; });
  }

  // Hold-to-confirm GO AHEAD.
  var btn = $("ga-btn"), fill = $("ga-fill"), timer = null, start = 0;
  var HOLD_MS = 1500;
  function stopHold() { if (timer) { clearInterval(timer); timer = null; } fill.style.width = "0%"; }
  function startHold(ev) {
    if (ev) ev.preventDefault();
    if (!pending.length) { load(); return; }
    start = Date.now();
    timer = setInterval(function () {
      var pct = Math.min(100, (Date.now() - start) / HOLD_MS * 100);
      fill.style.width = pct + "%";
      if (pct >= 100) { stopHold(); send(); }
    }, 30);
  }
  function send() {
    var cur = pending[0]; if (!cur) return;
    if (navigator.vibrate) navigator.vibrate(40);
    fetch(base + "/approve", {
      method: "POST", credentials: "omit",
      headers: { "Content-Type": "application/json", "X-CEO-Confirm": "hold-to-confirm" },
      body: JSON.stringify({ key: cur.key })
    }).then(function (r) { return r.json(); }).then(function (res) {
      $("ga-t").textContent = res.changed ? (cur.kind === "action" ? "Marked done: " + cur.title : "Approved: " + cur.title) : "Already decided";
      setTimeout(load, 400);
    }).catch(function () { $("ga-t").textContent = "Approval failed — try again"; });
  }
  btn.addEventListener("pointerdown", startHold);
  btn.addEventListener("pointerup", stopHold);
  btn.addEventListener("pointerleave", stopHold);
  btn.addEventListener("pointercancel", stopHold);
  btn.addEventListener("contextmenu", function (e) { e.preventDefault(); });

  load();
  setInterval(load, 30000);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) load();
  });
})();
