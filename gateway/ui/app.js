// The gateway's management page. It uses only /admin/v1 (see /admin/v1/openapi.json),
// builds every element with the DOM (no HTML from data) and loads nothing from elsewhere.
"use strict";

const API = "/admin/v1";
const $ = (id) => document.getElementById(id);

function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && typeof value !== "string") node[key] = value;
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined && child !== false) {
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
  }
  return node;
}

function notice(text, bad) {
  const box = $("notice");
  box.textContent = text || "";
  box.className = bad ? "bad" : "";
}

async function call(method, path, body) {
  const headers = { "accept": "application/json" };
  if (method !== "GET") headers["x-gateway-ui"] = "1";
  if (body !== undefined) headers["content-type"] = "application/json";
  const answer = await fetch(API + path, {
    method, headers, credentials: "same-origin", cache: "no-store",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let found = {};
  try { found = await answer.json(); } catch { found = {}; }
  if (answer.status === 401 && path !== "/session") { showSignIn(); throw new Error("Sign in first."); }
  if (!answer.ok) throw new Error((found.error && found.error.message) || found.error || `Error ${answer.status}`);
  return found;
}

async function act(label, work) {
  notice(`${label}…`);
  try {
    const result = await work();
    notice(`${label}: done.`);
    await refresh();
    return result;
  } catch (error) {
    notice(`${label}: ${error.message}`, true);
    return null;
  }
}

function yesNo(value) { return value ? "yes" : "no"; }

// A link only to an https address; anything else is shown as text, never followed.
function link(url) {
  const text = String(url || "");
  return /^https:\/\/[^\s"'<>]+$/.test(text)
    ? el("a", { href: text, target: "_blank", rel: "noopener noreferrer" }, text)
    : el("code", {}, text);
}

// -- signing in --------------------------------------------------------------------

function showSignIn() {
  $("sign-in").hidden = false;
  $("panels").hidden = true;
  $("sign-out").hidden = true;
  $("password").focus();
}

$("sign-in-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await call("POST", "/session", { password: $("password").value });
    $("password").value = "";
    $("sign-in").hidden = true;
    notice("");
    await refresh();
    $("main").focus();
  } catch (error) {
    notice(error.message, true);
  }
});

$("sign-out").addEventListener("click", async () => {
  await call("DELETE", "/session").catch(() => null);
  showSignIn();
});

// -- models --------------------------------------------------------------------------

function scoreInput(model, key) {
  return el("input", {
    type: "number", min: "0", max: "100", step: "1", value: model.scores ? model.scores[key] : "",
    "aria-label": `${key} score of ${model.id}`,
    onchange: (event) => act(`Score of ${model.id}`, () => call("POST", `/models/${encodeURIComponent(model.id)}/settings`,
      { [key]: event.target.value === "" ? null : Number(event.target.value) })),
  });
}

function flagInput(model, key, label) {
  return el("input", {
    type: "checkbox", checked: Boolean(model[key]), "aria-label": `${label}: ${model.id}`,
    onchange: (event) => act(`${label} for ${model.id}`, () => call("POST", `/models/${encodeURIComponent(model.id)}/settings`,
      { [key]: event.target.checked })),
  });
}

function modelActions(model) {
  const id = encodeURIComponent(model.id);
  const buttons = [el("button", { type: "button", onclick: () => act(`Check ${model.id}`, async () => {
    const found = await call("POST", `/models/${id}/check`);
    if (!found.ok) throw new Error(found.error);
    return found;
  }) }, "Check")];
  if (model.class === "local") {
    buttons.push(model.loaded
      ? el("button", { type: "button", onclick: () => act(`Unload ${model.id}`, () => call("POST", `/models/${id}/unload`)) }, "Unload")
      : el("button", { type: "button", onclick: () => act(`Load ${model.id}`, () => call("POST", `/models/${id}/load`)) }, "Load"));
  }
  return el("div", { class: "row" }, buttons);
}

function renderModels(found) {
  const models = found.models.filter((m) => !m.alias);
  const aliases = found.models.filter((m) => m.alias);
  $("aliases").replaceChildren(aliases.length ? el("div", { class: "wrap" }, el("table", {},
    el("caption", {}, "Aliases now"),
    el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Alias"), el("th", { scope: "col" }, "Stands for"))),
    el("tbody", {}, aliases.map((a) => el("tr", {}, el("td", {}, el("code", {}, a.id)), el("td", {}, el("code", {}, a.resolves_to))))),
  )) : el("p", { class: "muted" }, "No alias resolves yet: no model is signed in, loaded or allowed for aliases."));

  const groups = [["local", "Local"], ["subscription", "Subscriptions"], ["cloud", "Cloud"]];
  $("models").replaceChildren(...groups.map(([cls, title]) => {
    const rows = models.filter((m) => m.class === cls);
    if (!rows.length) return el("p", { class: "muted" }, `${title}: none offered.`);
    return el("div", { class: "wrap" }, el("table", {},
      el("caption", {}, title),
      el("thead", {}, el("tr", {}, ["Model", "Status", "Context", "Tools", "Performance", "Price", "Value", "In aliases", "Visible", "Actions"]
        .map((h) => el("th", { scope: "col" }, h)))),
      el("tbody", {}, rows.map((m) => el("tr", {},
        el("th", { scope: "row" }, el("code", {}, m.id), m.scored_by ? el("div", { class: "hint" }, m.scored_by) : null),
        el("td", {}, cls === "local" ? (m.loaded ? "loaded" : "not loaded") : (m.available ? "available" : "unavailable")),
        el("td", { class: "num" }, m.context_tokens || "–"),
        el("td", {}, yesNo(m.tools)),
        el("td", {}, scoreInput(m, "performance")),
        el("td", {}, scoreInput(m, "price")),
        el("td", { class: "num" }, m.scores ? m.scores.price_performance : "–"),
        el("td", {}, flagInput(m, "in_aliases", "In aliases")),
        el("td", {}, flagInput(m, "visible", "Visible")),
        el("td", {}, modelActions(m)),
      ))),
    ));
  }));
}

// -- local downloads -----------------------------------------------------------------

let polling = null;
// With several engines, which one the model table is about ("": the first).
let chosenEngine = "";
const ofEngine = (path) => (chosenEngine ? `${path}?engine=${encodeURIComponent(chosenEngine)}` : path);

function enginePicker(engines) {
  if (engines.length < 2) return null;
  const select = el("select", { onchange: (event) => { chosenEngine = event.target.value; refresh(); } },
    engines.map((e) => el("option", { value: e.name }, e.name)));
  select.value = chosenEngine || engines[0].name;
  return el("label", {}, "Engine ", select);
}

function renderDiscovered(list, verification) {
  if (!list.length) return null;
  const scanState = {
    incomplete_coverage: "beyond ClamAV’s whole-file limit",
    scanner_disabled: "scanner disabled",
    pending: "scan pending",
  };
  const enabled = verification && !["checking", "scanner_disabled"].includes(verification.state);
  const rows = list.map((candidate) => {
    const revision = candidate.revision ? `${candidate.revision.slice(0, 12)}…` : candidate.reference;
    const details = [candidate.checked_at, candidate.license, candidate.requirements?.architecture].filter(Boolean);
    const canVerify = enabled && candidate.state === "fresh" && candidate.artifacts.some((file) => file.pin_state === "pinned");
    const artifacts = candidate.artifacts.map((artifact) => {
      const description = [
        el("code", {}, artifact.file),
        artifact.size_bytes ? ` · ${(artifact.size_bytes / 1e9).toFixed(2)} GB` : " · missing size or hash",
        canVerify ? "" : ` · ${scanState[artifact.malware_scan.state]}`,
      ];
      return el("li", {}, canVerify && artifact.pin_state === "pinned"
        ? el("label", {}, el("input", { type: "checkbox", name: "artifact", value: artifact.file }), ...description)
        : el("span", {}, ...description));
    });
    const listing = artifacts.length ? el("ul", {}, ...artifacts) : null;
    const action = canVerify ? el("form", { onsubmit: (event) => {
      event.preventDefault();
      const files = new FormData(event.currentTarget).getAll("artifact");
      if (!files.length || files.length > 16) {
        notice("Select between one and sixteen artifacts to verify.", true);
        return;
      }
      act("Queue artifact verification", () => call("POST", ofEngine("/local/admission"), {
        repository: candidate.repository, revision: candidate.revision, files,
      }));
    } }, listing, el("button", { type: "submit" }, "Verify selected artifacts")) : listing;
    return el("details", { class: "card" },
      el("summary", {}, `${candidate.repository} @ ${revision} (${candidate.state})`),
      el("p", {}, candidate.error || candidate.admission_reason),
      details.length ? el("p", {}, details.join(" · ")) : null,
      action);
  });
  return el("div", {}, el("h3", {}, "Discovered revisions"), ...rows);
}

function renderVerification(verification) {
  if (!verification || verification.state === "idle" || verification.state === "scanner_disabled") return null;
  const items = (verification.artifacts || []).map((artifact) => {
    const scan = artifact.malware_scan;
    let summary = artifact.reason || artifact.state.replaceAll("_", " ");
    if (scan?.state === "no_findings") summary = `No findings in this scan · ${scan.scanner} ${scan.scanner_version} · ${scan.rules_version}`;
    else if (scan?.findings?.length) summary = `Findings · ${scan.findings.join(", ")}`;
    else if (scan?.reason) summary = scan.reason;
    const coverage = scan?.covered_bytes ? ` · ${scan.covered_bytes.toLocaleString()} bytes scanned` : "";
    const when = scan?.scanned_at ? ` · ${new Date(scan.scanned_at).toLocaleString()}` : "";
    return el("li", {}, el("code", {}, decodeURIComponent(artifact.url.split("/").pop())), ` · ${summary}${coverage}${when}`);
  });
  return el("div", {},
    el("h3", {}, "Artifact verification"),
    el("p", {}, `${verification.repository} @ ${verification.revision.slice(0, 12)}…`),
    el("p", {}, verification.state === "checking" ? "Checking selected artifacts" :
      verification.artifacts_verified ? "Selected artifacts verified in quarantine" : verification.error || "Verification blocked"),
    items.length ? el("ul", {}, ...items) : null);
}

function renderLocal(found, engines) {
  if (!found) {
    $("local").replaceChildren(...[enginePicker(engines), el("p", { class: "muted" }, "This gateway has no engine, or the engine has no control API.")].filter(Boolean));
    return;
  }
  const busy = found.models.some((m) => m.download && m.download.state === "downloading") ||
    found.discovery_verification?.state === "checking";
  clearTimeout(polling);
  if (busy) polling = setTimeout(refresh, 3000);
  const memory = found.memory_mb ? `${Math.round(found.memory_mb / 1024)} GB memory` : "memory unknown";
  $("local").replaceChildren(
    ...[enginePicker(engines)].filter(Boolean),
    el("p", {}, `The engine has ${memory}${found.gpu ? " and a GPU" : ""}.`),
    malwareScan(found.malware_scan),
    el("div", { class: "wrap" }, el("table", {},
      el("caption", {}, "Model table"),
      el("thead", {}, el("tr", {}, ["Model", "Size", "Needs", "Fits", "State", "Checks", "Action"].map((h) => el("th", { scope: "col" }, h)))),
      el("tbody", {}, found.models.map((m) => {
        const d = m.download || {};
        let state = m.offered ? `offered (${m.state})` : (m.downloaded ? "downloaded, not offered" : "not downloaded");
        if (d.state === "downloading") state = el("span", {}, el("progress", { max: String(d.total), value: String(d.bytes), "aria-label": `Download of ${m.id}` }), ` ${Math.round((100 * d.bytes) / d.total)} %`);
        if (d.state === "failed") state = el("span", { class: "bad" }, `failed: ${d.error}`);
        const action = m.offered
          ? (m.fixed ? el("span", { class: "muted" }, "set by the configuration")
            : el("button", { type: "button", onclick: () => act(`Remove ${m.id}`, () => call("DELETE", ofEngine(`/local/models/${encodeURIComponent(m.id)}`))) }, "Remove"))
          : el("button", { type: "button", disabled: d.state === "downloading", onclick: () => act(`Download ${m.id}`, () => call("POST", ofEngine("/local/models"), { id: m.id })) }, "Download");
        return el("tr", {},
          el("th", { scope: "row" }, el("code", {}, m.id), m.name ? el("div", { class: "hint" }, m.name) : null),
          el("td", { class: "num" }, `${(m.size_bytes / 1e9).toFixed(1)} GB`),
          el("td", {}, `${Math.round(m.memory_mb / 1024)} GB${m.gpu ? ", GPU" : ""}`),
          el("td", { class: m.fits ? "good" : "bad" }, yesNo(m.fits)),
          el("td", {}, state),
          el("td", {}, checks(m)),
          el("td", {}, action));
      })),
    )),
  );
  const discovery = renderDiscovered(found.discovery || [], found.discovery_verification);
  if (discovery) $("local").append(discovery);
  const verification = renderVerification(found.discovery_verification);
  if (verification) $("local").append(verification);
  const refused = Object.entries(found.refused || {});
  $("refused").replaceChildren(refused.length ? el("div", { class: "wrap" }, el("table", {},
    el("caption", {}, "Refused files"),
    el("thead", {}, el("tr", {}, ["Model", "Reason", "Hugging Face scan"].map((h) => el("th", { scope: "col" }, h)))),
    el("tbody", {}, refused.map(([id, r]) => el("tr", {},
      el("th", { scope: "row" }, el("code", {}, id)),
      el("td", { class: "bad" }, r.error || ""),
      el("td", {}, (r.hugging_face_scan || {}).status || "not given")))),
  )) : "");
}

// Whether ClamAV scans downloaded files (INFERENCE_MALWARE_SCAN), and how old its
// signatures are. Off by default.
function malwareScan(scan) {
  if (!scan || !scan.enabled) return el("p", { class: "muted" }, "ClamAV scan of downloaded files: off.");
  const names = Object.entries(scan.signatures || {}).map(([k, v]) => `${k} ${v.version}`).join(", ");
  const age = scan.age_days === null || scan.age_days === undefined ? "no signatures" : `signatures ${scan.age_days} days old (${names})`;
  const limit = `files over ${(scan.max_file_bytes / 2 ** 30).toFixed(1)} GiB are not scanned`;
  return el("p", {},
    "ClamAV scan of downloaded files: on, ", el("span", { class: scan.ready ? "good" : "bad" }, age), `; ${limit}.`,
    scan.problem ? el("span", { class: "bad" }, ` ${scan.problem}: downloads it would scan are refused.`) : null);
}

// ClamAV's result for a file, if it scanned or should have.
function clamav(result) {
  if (!result) return null;
  if (result.result === "clean") return el("div", { class: "hint" }, "scanned by ClamAV: ", el("span", { class: "good" }, "clean"));
  if (result.result === "found") return el("div", { class: "hint" }, "scanned by ClamAV: ", el("span", { class: "bad" }, `found ${result.signature}`));
  return el("div", { class: "hint" }, result.reason || `ClamAV: ${result.result}`);
}

// What the checks found for a file: passed or refused, the shipped template's hash and
// findings (the engine uses a reviewed one all the same), Hugging Face's own scan and,
// when it is on, ClamAV's.
function checks(m) {
  const c = m.checks;
  if (!c) return el("span", { class: "muted" }, m.downloaded ? "checked when it is used" : "before the download");
  const shipped = Object.entries(((c.after || c.before || {}).templates) || {});
  const scan = ((c.before || {}).hugging_face_scan || {}).status;
  return el("div", {},
    el("span", { class: c.result === "passed" ? "good" : "bad" }, c.result === "passed" ? "passed" : `${c.result}: ${c.reason || ""}`),
    el("div", { class: "hint" }, `template ${m.template || "?"} (reviewed)`),
    ...shipped.map(([name, t]) => el("div", { class: "hint" },
      `shipped ${name}: ${t.sha256.slice(0, 12)}…`, t.flags.length ? el("span", { class: "bad" }, ` ${t.flags.map((f) => f.flag).join(", ")}`) : " no findings")),
    scan ? el("div", { class: "hint" }, `Hugging Face scan: ${scan}`) : null,
    clamav(c.clamav));
}

let templatesLoaded = false;

async function fillTemplates() {
  if (templatesLoaded) return;
  const found = await call("GET", ofEngine("/local/templates")).catch(() => null);
  if (!found) return;
  templatesLoaded = true;
  $("h-template").replaceChildren(...found.templates.map((t) => el("option", { value: t.name }, `${t.name}: ${t.for}`)));
  $("hub-form").hidden = false;
}

$("hub-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const body = { repository: $("h-repo").value.trim(), file: $("h-file").value.trim(), template: $("h-template").value };
  if ($("h-rev").value.trim()) body.revision = $("h-rev").value.trim();
  if ($("h-id").value.trim()) body.id = $("h-id").value.trim();
  const done = await act(`Check and download ${body.file}`, () => call("POST", ofEngine("/local/models"), body));
  if (done) form.reset();
});

// -- subscriptions -------------------------------------------------------------------

function refreshModels(source) {
  return el("button", { type: "button", onclick: () => act(
    `Refresh models for ${source.label || source.name}`,
    () => call("POST", `/models/refresh?source=${encodeURIComponent(source.name)}`)) }, "Refresh models");
}

function catalogStatus(catalog) {
  if (!catalog) return null;
  const text = catalog.state === "stale" ? "Model listing is stale" :
    catalog.state === "fresh" ? "Model listing refreshed" : "Model listing unavailable";
  return el("div", { class: "hint" },
    text, catalog.checked_at ? ` (${new Date(catalog.checked_at).toLocaleString()})` : "",
    catalog.state !== "unavailable" && catalog.access === "unconfirmed" ? ". Unconfirmed access." : "",
    catalog.error ? `. ${catalog.error}` : "");
}

function renderSubs(list) {
  $("subs").replaceChildren(...list.map((b) => {
    const signIn = async () => {
      const found = await act(`Sign in to ${b.label}`, () => call("POST", `/subscriptions/${b.name}/sign-in`));
      if (!found || found.signed_in) return;
      const steps = el("div", { class: "card", role: "region", "aria-label": `Signing in to ${b.label}` },
        el("p", {}, "Open ", link(found.url), " and sign in."));
      if (found.code) steps.append(el("p", {}, "Enter this code there: ", el("strong", { class: "code" }, found.code)));
      if (found.needs_code) {
        const input = el("input", { id: `code-${b.name}`, autocomplete: "off", required: true });
        steps.append(el("form", { onsubmit: (event) => { event.preventDefault(); act(`Code for ${b.label}`, () => call("POST", `/subscriptions/${b.name}/code`, { code: input.value })); } },
          el("label", { for: `code-${b.name}` }, "The code Google shows afterwards"), input, el("button", { type: "submit" }, "Send")));
      } else {
        steps.append(el("p", { class: "hint" }, "This page shows the account once the sign-in is done."));
      }
      $(`sub-${b.name}`).append(steps);
      setTimeout(refresh, 5000);
    };
    return el("div", { class: "card", id: `sub-${b.name}` },
      el("h3", {}, b.label),
      el("p", {}, b.signed_in ? el("span", { class: "good" }, `Signed in${b.account ? ` as ${b.account}` : ""}`) : "Not signed in"),
      b.limited ? el("p", { class: "bad" }, `Limit reached since ${b.limited.since}: ${b.limited.message}`) : null,
      b.error ? el("p", { class: "bad" }, b.error) : null,
      b.signed_in ? catalogStatus(b.catalog) : null,
      el("div", { class: "row" },
        b.signed_in ? el("button", { type: "button", onclick: () => act(`Sign out of ${b.label}`, () => call("POST", `/subscriptions/${b.name}/sign-out`)) }, "Sign out")
          : el("button", { type: "button", onclick: signIn }, "Sign in"),
        b.signed_in && b.catalog ? refreshModels(b) : null));
  }));
  if (!list.length) $("subs").append(el("p", { class: "muted" }, "No subscription backend is enabled."));
}

// -- cloud connections ---------------------------------------------------------------

let presets = [];

function renderCloud(list) {
  $("cloud").replaceChildren(list.length ? el("div", { class: "wrap" }, el("table", {},
    el("caption", {}, "Connections"),
    el("thead", {}, el("tr", {}, ["Name", "API", "Address", "State", "Action"].map((h) => el("th", { scope: "col" }, h)))),
    el("tbody", {}, list.map((c) => el("tr", {},
      el("th", { scope: "row" }, el("code", {}, c.name)),
      el("td", {}, c.kind || "–"),
      el("td", {}, c.base_url || "–"),
      el("td", { class: c.error || c.limited ? "bad" : "good" }, c.limited ? `limit reached: ${c.limited.message}` : (c.catalog ? "Connected" : c.error || "ready"), catalogStatus(c.catalog)),
      el("td", {}, c.ready && c.catalog ? refreshModels(c) : null, el("button", { type: "button", onclick: () => { if (confirm(`Remove ${c.name} and its key?`)) act(`Remove ${c.name}`, () => call("DELETE", `/connections/${c.name}`)); } }, "Remove")),
    ))),
  )) : el("p", { class: "muted" }, "No cloud connection yet."));
}

function fillPresets() {
  const select = $("c-preset");
  select.replaceChildren(el("option", { value: "" }, "Other (any address)"), ...presets.map((p) => el("option", { value: p.preset }, p.preset)));
}

$("c-preset").addEventListener("change", (event) => {
  const chosen = presets.find((p) => p.preset === event.target.value);
  if (!chosen) return;
  $("c-id").value = chosen.preset;
  $("c-kind").value = chosen.kind;
  $("c-base").value = chosen.base_url;
});

$("cloud-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const body = {
    id: $("c-id").value, kind: $("c-kind").value, base_url: $("c-base").value, api_key: $("c-key").value,
    models: $("c-models").value.split(",").map((s) => s.trim()).filter(Boolean),
  };
  $("c-key").value = "";
  const done = await act(`Add ${body.id}`, () => call("POST", "/connections", body));
  if (done) form.reset();
});

// -- health --------------------------------------------------------------------------

function renderHealth(status, errors) {
  const engine = status.engine;
  $("health").replaceChildren(...[
    el("p", {}, engine ? (engine.ready ? el("span", { class: "good" }, "The engine answers.") : el("span", { class: "bad" }, `The engine does not answer: ${engine.error || ""}`)) : "No local engine."),
    engine && !engine.ready && /certificate/.test(engine.error || "") ? el("button", { type: "button", onclick: () => act("Trust the engine again", () => call("POST", "/engine/trust")) }, "Trust the engine's new certificate") : null,
    engine && engine.engines.length > 1 ? el("ul", {}, engine.engines.map((e) => el("li", { class: e.ready ? "good" : "bad" }, `${e.name}: ${e.ready ? "answers" : `does not answer: ${e.error || ""}`}`))) : null,
    el("p", {}, `Scopes: the model API lists ${status.scopes.default} unless asked; the client key reaches ${status.scopes.key}.`),
  ].filter(Boolean));
  $("errors").replaceChildren(errors.length ? el("div", { class: "wrap" }, el("table", {},
    el("caption", {}, "Recent errors"),
    el("thead", {}, el("tr", {}, ["Time (UTC)", "Where", "Message"].map((h) => el("th", { scope: "col" }, h)))),
    el("tbody", {}, errors.map((e) => el("tr", {}, el("td", {}, e.time), el("td", {}, e.where), el("td", {}, e.message)))),
  )) : el("p", { class: "muted" }, "No errors recently."));
}

// -- all -----------------------------------------------------------------------------

async function refresh() {
  let status;
  try {
    status = await call("GET", "/status");
  } catch (error) {
    if ($("sign-in").hidden) notice(error.message, true);
    return;
  }
  $("sign-in").hidden = true;
  $("panels").hidden = false;
  $("sign-out").hidden = false;
  $("version").textContent = `version ${status.version}`;
  const [models, subs, connections, errors, local, found] = await Promise.all([
    call("GET", "/models?scope=cloud"),
    call("GET", "/subscriptions"),
    call("GET", "/connections"),
    call("GET", "/errors"),
    status.engine ? call("GET", ofEngine("/local/models")).catch(() => null) : Promise.resolve(null),
    presets.length ? Promise.resolve(null) : call("GET", "/connections/presets"),
  ]);
  if (found) { presets = found.presets; fillPresets(); }
  renderModels(models);
  renderLocal(local, status.engine ? status.engine.engines : []);
  if (local && !local.fixed) fillTemplates();
  renderSubs(subs.subscriptions);
  renderCloud(connections.connections);
  renderHealth(status, errors.errors);
}

refresh();
