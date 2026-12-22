/* ResolveDesk: FALLBACK demo screen (plain JS, no build, no CDN).
 *
 * Run it (the service allows CORS from http://localhost:4200 by default):
 *   cd frontend-lite && python -m http.server 4200      then open http://localhost:4200
 *
 * Rules kept here:
 *  - The role is chosen only by the X-Demo-User header (AUTH_MODE=demo). The server filters the response.
 *  - Everything is rendered from `stage` and from whatever GET /cases/{id} returns for that role.
 *  - Server text is never put into innerHTML: every node is built with textContent.
 */
(function () {
  "use strict";

  var API = "http://localhost:8000";
  var POLL_MS = 3000;
  var DEMO_TEXT = {
    A: { channel: "phone", onBehalfOf: true,
         text: "Client called. Their approver stopped getting Work Order reminders. Not sure since when." },
    B: { channel: "email", onBehalfOf: false,
         text: "Subject: Same reminder many times. Since yesterday our approvers get the same 'still awaiting your action' push two or three times every interval for one order. The order was re-requested once. Please check." }
  };
  var STEPS = [
    ["intake", "Received"], ["triage", "Reviewed"], ["needs_input", "Details needed"],
    ["investigating", "Being checked"], ["diagnosed", "Concluding"], ["done", "Report ready"]
  ];
  var RUNNING = { intake: 1, triage: 1, investigating: 1, diagnosed: 1 };
  var CHECKLIST = {
    stepsClear: "Steps are clear", codeLocation: "Code location found",
    trackerMatch: "Past issue (IssueTracker) matches", configSupports: "Configuration supports it",
    sourcesAgree: "Sources agree"
  };
  var OUTCOME = {
    low_confidence: "Low confidence", likely_cause: "Likely cause", already_fixed: "Already fixed",
    config: "Configuration", not_a_bug: "Not a bug", change_request: "Change request"
  };

  var state = { role: "csm", caseId: null, data: null, sig: "", tab: null, drafts: {},
                gen: 0, timer: null, busy: false };

  // ---------------------------------------------------------------- tiny DOM helpers (textContent only)

  function h(tag, props) {
    var node = document.createElement(tag);
    props = props || {};
    Object.keys(props).forEach(function (k) {
      var v = props[k];
      if (v === null || v === undefined || v === false) { return; }
      if (k === "class") { node.className = v; }
      else if (k === "text") { node.textContent = String(v); }
      else if (k.slice(0, 2) === "on") { node.addEventListener(k.slice(2), v); }
      else { node.setAttribute(k, v === true ? "" : String(v)); }
    });
    for (var i = 2; i < arguments.length; i++) { add(node, arguments[i]); }
    return node;
  }
  function add(parent, kid) {
    if (kid === null || kid === undefined || kid === false) { return; }
    if (Array.isArray(kid)) { kid.forEach(function (k) { add(parent, k); }); return; }
    parent.appendChild(typeof kid === "object" ? kid : document.createTextNode(String(kid)));
  }
  function $(id) { return document.getElementById(id); }
  function when(iso) {
    if (!iso) { return ""; }
    var d = new Date(iso);
    return isNaN(d.getTime()) ? String(iso) : d.toLocaleString();
  }
  function store(key, value) {
    try { if (value === undefined) { return sessionStorage.getItem(key); } sessionStorage.setItem(key, value); }
    catch (e) { /* storage may be blocked; the screen still works */ }
    return null;
  }

  // ---------------------------------------------------------------- API

  function api(method, path, body) {
    var opts = { method: method, headers: { "X-Demo-User": state.role } };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(API + path, opts).then(function (res) {
      return res.text().then(function (txt) {
        var parsed = null;
        try { parsed = txt ? JSON.parse(txt) : null; } catch (e) { parsed = null; }
        if (!res.ok) {
          var detail = parsed && parsed.detail;
          if (Array.isArray(detail)) { detail = detail.map(function (d) { return d.msg; }).join("; "); }
          var err = new Error(detail || ("HTTP " + res.status));
          err.status = res.status;
          throw err;
        }
        return parsed;
      });
    });
  }

  function banner(message) {
    var b = $("banner");
    if (!message) { b.hidden = true; b.textContent = ""; return; }
    b.textContent = message;
    b.hidden = false;
  }
  function explain(err) {
    if (err.status === undefined) { return "Cannot reach the service at " + API + ". Is it running?"; }
    return "Service says (" + err.status + "): " + err.message;
  }

  // ---------------------------------------------------------------- demo user switch

  function setRole(role) {
    state.role = role === "client" ? "client" : "csm";
    store("liteRole", state.role);
    ["csm", "client"].forEach(function (r) {
      $("user-" + r).setAttribute("aria-pressed", String(r === state.role));
    });
    state.tab = null;
    if (state.caseId) { loadCase(true); }
  }

  // ---------------------------------------------------------------- log a client issue

  function fillDemo(which) {
    var d = DEMO_TEXT[which];
    $("f-demo").value = which;
    $("f-channel").value = d.channel;
    $("f-behalf").checked = d.onBehalfOf;
    $("f-text").value = d.text;
  }

  function submitIssue(ev) {
    ev.preventDefault();
    var btn = $("log-submit");
    var demo = $("f-demo").value;
    var body = {
      orgId: parseInt($("f-org").value, 10) || undefined,
      reporter: $("f-reporter").value.trim(),
      channel: $("f-channel").value,
      onBehalfOf: $("f-behalf").checked,
      text: $("f-text").value.trim()
    };
    if (demo) { body.demoCase = demo; }
    if (!body.reporter || !body.text) { banner("Reporter and text are required."); return; }
    btn.disabled = true;
    api("POST", "/cases", body).then(function (res) {
      banner("");
      openCase(res.caseId);
    }).catch(function (err) { banner(explain(err)); })
      .then(function () { btn.disabled = false; });
  }

  // ---------------------------------------------------------------- opening and polling a case

  function openCase(id) {
    id = String(id || "").trim();
    if (!id) { return; }
    if (location.hash !== "#/case/" + id) { location.hash = "#/case/" + id; return; }
    startCase(id);
  }

  function startCase(id) {
    stopPolling();
    state.caseId = id;
    state.data = null;
    state.sig = "";
    state.tab = null;
    state.drafts = {};
    $("open-id").value = id;
    $("case-empty").hidden = true;
    $("case-view").hidden = false;
    $("case-view").replaceChildren(h("p", { class: "muted", text: "Loading " + id + "…" }));
    loadCase(true);
    state.timer = setInterval(function () { loadCase(false); }, POLL_MS);
  }

  function stopPolling() {
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
    state.gen++;
  }

  function loadCase(force) {
    if (!state.caseId) { return; }
    var gen = ++state.gen;
    var id = state.caseId;
    api("GET", "/cases/" + encodeURIComponent(id)).then(function (data) {
      if (gen !== state.gen || id !== state.caseId) { return; }  // a newer request or another case won
      banner("");
      var sig = state.role + "|" + JSON.stringify(data);
      if (force || sig !== state.sig) {
        state.sig = sig;
        state.data = data;
        render();
      }
    }).catch(function (err) {
      if (gen !== state.gen) { return; }
      banner(explain(err));
      if (err.status === 404 || err.status === 403) { stopPolling(); }
    });
  }

  // ---------------------------------------------------------------- rendering (from `stage`)

  function render() {
    var d = state.data;
    var root = $("case-view");
    if (!d) { return; }
    var keep = focusSnapshot();
    var csm = state.role === "csm";
    var stage = d.stage;

    var kids = [header(d, csm)];

    if (csm) { kids.push(h("h3", { text: "Timeline" }), timeline(d)); }
    else { kids.push(h("h3", { text: "Progress" }), clientSteps(stage)); }

    kids.push(h("h3", { text: "What was reported" }), h("p", { class: "quote", text: (d.intake && d.intake.text) || "" }));

    if (stage === "failed") {
      kids.push(h("div", { class: "notice bad", role: "alert",
        text: csm ? "The analysis failed: " + (d.error || "no detail returned") : "Something went wrong while looking into this. The team has been told." }));
    }
    if (stage === "change_request") {
      kids.push(h("div", { class: "notice", text: "This looks like a change request rather than a fault. It has been passed on for review." }));
    }

    kids.push(questionsSection(d, csm));

    if (csm && d.diagnosis && (stage === "diagnosed" || stage === "done")) { kids.push(diagnosisCard(d)); }
    if (stage === "done" || (d.report && (d.report.clientMd || d.report.internalMd))) { kids.push(reportSection(d, csm)); }

    var messages = (d.messages || []).filter(function (m) { return m; });
    if (messages.length) { kids.push(h("h3", { text: "Messages" }), messagesBlock(messages)); }

    root.replaceChildren.apply(root, kids.filter(Boolean));
    focusRestore(keep);
  }

  function header(d, csm) {
    var meta = h("div", { class: "case-meta" },
      h("span", { class: "pill", text: d.caseId }),
      h("span", { class: "pill " + stagePill(d.stage), text: "Stage: " + d.stage }),
      csm && d.version !== undefined ? h("span", { class: "muted small", text: "v" + d.version }) : null,
      h("span", { class: "tag", text: csm ? "CSM view" : "Client view" }),
      RUNNING[d.stage] ? h("span", { class: "muted small", text: "working…" }) : null);
    return h("div", { class: "case-head" }, h("h2", { text: d.title || "(untitled case)" }), meta);
  }
  function stagePill(stage) {
    if (stage === "done") { return "pill-ok"; }
    if (stage === "failed") { return "pill-bad"; }
    if (stage === "needs_input" || stage === "change_request") { return "pill-warn"; }
    return "";
  }

  function timeline(d) {
    var items = d.timeline || [];
    if (!items.length) { return h("p", { class: "muted", text: "No steps yet." }); }
    return h("ol", { class: "timeline" }, items.map(function (t) {
      return h("li", null,
        h("span", { class: "dot " + (t.status || "done") }),
        h("div", null,
          h("div", null, h("strong", { text: t.stage }), t.detail ? " · " + t.detail : ""),
          h("div", { class: "when", text: when(t.at) })));
    }));
  }

  function clientSteps(stage) {
    var idx = -1;
    STEPS.forEach(function (s, i) { if (s[0] === stage) { idx = i; } });
    return h("ol", { class: "steps" }, STEPS.map(function (s, i) {
      return h("li", { class: i < idx || stage === "done" ? "past" : (i === idx ? "now" : "") , text: s[1] });
    }));
  }

  // ---- questions

  function questionsSection(d, csm) {
    var qs = d.questions || [];
    var stage = d.stage;
    if (!qs.length && stage !== "needs_input") { return null; }

    var answered = qs.filter(function (q) { return q.answer !== null && q.answer !== undefined && q.answer !== ""; });
    var open = qs.filter(function (q) { return answered.indexOf(q) < 0; });
    var wrap = h("div", null, h("h3", { text: "Questions" }));

    if (csm && stage === "needs_input" && open.length) {
      wrap.appendChild(h("p", { class: "muted small", text: "Answer what you can. The answers are recorded on the client's behalf and the analysis continues." }));
      var form = h("div", { id: "q-form" });
      var inputs = [];
      open.forEach(function (q) {
        var area = h("textarea", { rows: 2, "data-qid": q.id, maxlength: 5000, "aria-label": "Answer to " + q.text,
          oninput: function (e) { state.drafts[q.id] = e.target.value; } });
        area.value = state.drafts[q.id] || "";
        inputs.push(area);
        var useBtn = q.suggestedAnswer ? h("button", { type: "button", class: "btn", text: "Use suggestion",
          onclick: function () { area.value = q.suggestedAnswer; state.drafts[q.id] = q.suggestedAnswer; area.focus(); } }) : null;
        form.appendChild(h("div", { class: "question" },
          h("div", { class: "q-text", text: q.text }),
          q.why ? h("div", { class: "why", text: "Why we ask: " + q.why }) : null,
          area,
          useBtn ? h("div", { class: "actions", style: "margin-top:8px" }, useBtn,
            h("span", { class: "muted small", text: "Suggestion: " + q.suggestedAnswer })) : null));
      });
      var cont = h("button", { type: "button", class: "btn btn-primary", text: "Continue",
        onclick: function () { submitAnswers(open, false, [cont, skip]); } });
      var skip = h("button", { type: "button", class: "btn", text: "Continue without answers",
        onclick: function () { submitAnswers(open, true, [cont, skip]); } });
      form.appendChild(h("div", { class: "actions" }, cont, skip));
      wrap.appendChild(form);
    } else if (stage === "needs_input") {
      wrap.appendChild(h("div", { class: "notice warn",
        text: "We need a few more details from the support team before we can go further. This page updates by itself." }));
    }

    if (answered.length) {
      wrap.appendChild(h("h3", { text: "Answered" }));
      answered.forEach(function (q) {
        wrap.appendChild(h("div", { class: "question" },
          h("div", { class: "q-text", text: q.text }),
          h("p", { class: "answer", text: q.answer })));
      });
    }
    return wrap;
  }

  function submitAnswers(open, continueWithout, buttons) {
    var answers = [];
    if (!continueWithout) {
      open.forEach(function (q) {
        var v = (state.drafts[q.id] || "").trim();
        if (v) { answers.push({ questionId: q.id, answer: v }); }
      });
      if (!answers.length) { banner("Type at least one answer, or choose Continue without answers."); return; }
    }
    buttons.forEach(function (b) { b.disabled = true; });
    api("POST", "/cases/" + encodeURIComponent(state.caseId) + "/answers",
        { answers: answers, continueWithout: !!continueWithout })
      .then(function () { banner(""); state.drafts = {}; loadCase(true); })
      .catch(function (err) { banner(explain(err)); buttons.forEach(function (b) { b.disabled = false; }); });
  }

  // ---- diagnosis card (CSM only: the server never sends it to a client)

  function diagnosisCard(d) {
    var dg = d.diagnosis;
    var conf = dg.confidence || "low";
    var checklist = dg.checklist || {};
    var evidence = d.evidence || [];
    var card = h("div", { class: "diag" },
      h("div", { class: "diag-head" },
        h("strong", { text: OUTCOME[dg.outcome] || dg.outcome || "Diagnosis" }),
        h("span", { class: "pill " + (conf === "high" ? "pill-ok" : conf === "medium" ? "pill-warn" : "pill-bad"),
                    text: "Confidence: " + conf })));

    card.appendChild(h("h3", { text: "Checklist" }));
    card.appendChild(h("ul", { class: "checklist" }, Object.keys(checklist).map(function (k) {
      var v = checklist[k];
      return h("li", null,
        h("span", { class: "mark " + (v === true ? "yes" : v === false ? "no" : "unk"), text: v === true ? "✓" : v === false ? "✗" : "–" }),
        CHECKLIST[k] || k, v === null ? h("span", { class: "muted", text: " (not checked)" }) : null);
    })));

    if (dg.rootCause) { card.appendChild(h("p", null, h("strong", { text: "Root cause: " }), dg.rootCause)); }
    var hyps = dg.hypotheses || [];
    if (hyps.length) {
      card.appendChild(h("h3", { text: "Hypotheses" }));
      card.appendChild(h("ul", null, hyps.map(function (x) {
        return h("li", null, x.statement, (x.evidenceIds || []).length
          ? h("span", { class: "muted", text: " [" + x.evidenceIds.join(", ") + "]" }) : null);
      })));
    }

    card.appendChild(h("h3", { text: "Evidence" }));
    if (!evidence.length) { card.appendChild(h("p", { class: "muted", text: "No evidence recorded." })); }
    evidence.forEach(function (e) { card.appendChild(evidenceItem(e)); });

    if (dg.nextAction) {
      card.appendChild(h("div", { class: "next" },
        h("strong", { text: "Next action · " + (dg.nextAction.owner || "?") + ": " }), dg.nextAction.action || ""));
    }
    return card;
  }

  function evidenceItem(e) {
    var outcomeText = { found: "found", empty: "searched, nothing found",
                        denied: "could not check (denied)", timeout: "could not check (timed out)" }[e.outcome] || e.outcome;
    var pill = e.outcome === "found" ? "pill-ok" : e.outcome === "empty" ? "" : "pill-warn";
    return h("div", { class: "evidence" },
      h("div", null, h("span", { class: "pill" , text: e.id + " · " + e.kind }), " ",
        h("span", { class: "pill " + pill, text: outcomeText })),
      e.ref ? h("div", { class: "ref", text: e.ref }) : null,
      e.claim ? h("div", { text: e.claim }) : null,
      e.excerpt ? h("pre", { class: "excerpt", text: e.excerpt }) : null);
  }

  // ---- report view

  function reportSection(d, csm) {
    var r = d.report || {};
    var parts = csm ? ["internal", "client"] : ["client"];
    if (!state.tab || parts.indexOf(state.tab) < 0) { state.tab = parts[0]; }
    var text = state.tab === "internal" ? r.internalMd : r.clientMd;
    var wrap = h("div", null, h("h3", { text: "Report" }));

    if (csm) {
      wrap.appendChild(h("div", { class: "tabs", role: "tablist" }, parts.map(function (p) {
        return h("button", { type: "button", class: "tab", role: "tab", "aria-selected": String(p === state.tab),
          text: p === "internal" ? "Internal" : "Client",
          onclick: function () { state.tab = p; render(); } });
      })));
    }
    if (!text) {
      wrap.appendChild(h("p", { class: "muted", text: "The report is not ready yet." }));
      return wrap;
    }
    var tab = state.tab;
    wrap.appendChild(h("div", { class: "report-tools" },
      h("button", { type: "button", class: "btn", text: "Copy", onclick: function (ev) { copyText(text, ev.target); } }),
      h("button", { type: "button", class: "btn", text: "Download .md",
        onclick: function () { download(d.caseId + "-" + tab + ".md", text); } }),
      csm && tab === "client" && (r.privacyFlags || []).length
        ? h("span", { class: "muted small", text: "Privacy flags: " + r.privacyFlags.join(", ") }) : null));
    wrap.appendChild(markdown(text));
    return wrap;
  }

  function copyText(text, btn) {
    var done = function (ok) {
      var old = btn.textContent;
      btn.textContent = ok ? "Copied" : "Copy failed";
      setTimeout(function () { btn.textContent = old; }, 1500);
    };
    function legacy() {  // works where the async clipboard API is blocked
      var t = h("textarea", { style: "position:fixed;opacity:0" });
      t.value = text;
      document.body.appendChild(t);
      t.select();
      var ok = false;
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      document.body.removeChild(t);
      done(ok);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, legacy);
      return;
    }
    legacy();
  }

  function download(name, text) {
    var url = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=utf-8" }));
    var a = h("a", { href: url, download: name });
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  // Minimal Markdown to DOM: headings, bullets, paragraphs, **bold**, `code`. Never uses innerHTML.
  function markdown(md) {
    var box = h("div", { class: "md" });
    var list = null, para = [];
    function flushPara() {
      if (para.length) { box.appendChild(h("p", null, inline(para.join(" ")))); para = []; }
    }
    String(md).replace(/\r\n/g, "\n").split("\n").forEach(function (line) {
      var m;
      if ((m = /^\s{0,3}#{1,6}\s+(.*)$/.exec(line))) { flushPara(); list = null; box.appendChild(h("h4", null, inline(m[1]))); }
      else if ((m = /^\s*[-*]\s+(.*)$/.exec(line))) {
        flushPara();
        if (!list) { list = h("ul"); box.appendChild(list); }
        list.appendChild(h("li", null, inline(m[1])));
      }
      else if (/^\s*$/.test(line)) { flushPara(); list = null; }
      else { list = null; para.push(line.trim()); }
    });
    flushPara();
    return box;
  }
  function inline(text) {
    var out = [], re = /(\*\*[^*]+\*\*|`[^`]+`)/g, last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) { out.push(text.slice(last, m.index)); }
      var tok = m[0];
      out.push(tok.charAt(0) === "`" ? h("code", { text: tok.slice(1, -1) }) : h("strong", { text: tok.slice(2, -2) }));
      last = m.index + tok.length;
    }
    if (last < text.length) { out.push(text.slice(last)); }
    return out;
  }

  // ---- messages

  function messagesBlock(messages) {
    return h("div", null, messages.map(function (m) {
      return h("div", { class: "msg" },
        h("div", { class: "who", text: m.author + (m.onBehalfOf ? " (on behalf of the client)" : "") +
                                       (m.visibility === "internal" ? " · internal" : "") + " · " + when(m.at) }),
        h("div", { class: "body", text: m.text }));
    }));
  }

  // ---- keep typing and focus when a poll re-renders the page

  function focusSnapshot() {
    var a = document.activeElement;
    if (a && a.getAttribute && a.getAttribute("data-qid")) {
      return { qid: a.getAttribute("data-qid"), start: a.selectionStart, end: a.selectionEnd };
    }
    return null;
  }
  function focusRestore(snap) {
    if (!snap) { return; }
    var areas = document.querySelectorAll("textarea[data-qid]");
    for (var i = 0; i < areas.length; i++) {
      if (areas[i].getAttribute("data-qid") === snap.qid) {
        areas[i].focus();
        try { areas[i].setSelectionRange(snap.start, snap.end); } catch (e) { /* not selectable */ }
      }
    }
  }

  // ---------------------------------------------------------------- start up

  function route() {
    var m = /^#\/case\/(.+)$/.exec(location.hash);
    if (m) { startCase(decodeURIComponent(m[1])); }
  }

  document.addEventListener("DOMContentLoaded", function () {
    $("user-csm").addEventListener("click", function () { setRole("csm"); });
    $("user-client").addEventListener("click", function () { setRole("client"); });
    $("fill-a").addEventListener("click", function () { fillDemo("A"); });
    $("fill-b").addEventListener("click", function () { fillDemo("B"); });
    $("log-form").addEventListener("submit", submitIssue);
    $("open-form").addEventListener("submit", function (e) { e.preventDefault(); openCase($("open-id").value); });
    window.addEventListener("hashchange", route);
    setRole(store("liteRole") || "csm");
    route();
  });
})();
