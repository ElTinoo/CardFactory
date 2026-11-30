import { api, del, get, offline, patch, post, upload } from "./api.js";
import { ago, badge, cardView, clear, clozeNodes, el, STATUS_LABELS, toast } from "./ui.js";

const main = document.getElementById("main");
const banner = document.getElementById("banner");
let pollTimer = null;
let keyHandler = null;

// --- routing (#/, #/doc/12, #/review/12, #/status) --------------------------------------

const routes = [
  [/^#?\/?$/, documentsView],
  [/^#\/doc\/(\d+)$/, documentView],
  [/^#\/review\/(\d+)$/, reviewView],
  [/^#\/status$/, statusView],
  [/^#\/settings$/, settingsView],
];

function route() {
  clearTimeout(pollTimer);
  if (keyHandler) document.removeEventListener("keydown", keyHandler);
  keyHandler = null;
  const hash = location.hash || "#/";
  for (const link of document.querySelectorAll("header.top nav a")) {
    link.classList.toggle("active", hash === link.getAttribute("href") || (hash.startsWith("#/doc") && link.getAttribute("href") === "#/"));
  }
  for (const [pattern, view] of routes) {
    const m = hash.match(pattern);
    if (m) return view(...m.slice(1).map(Number)).catch(showError);
  }
  location.hash = "#/";
}

function showError(e) {
  if (e && e.status === 401) return;
  clear(main, el("div", { class: "panel" }, el("p", { class: "warn" }, e.message || String(e))));
}

function poll(fn, ms = 4000) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(fn, ms);
}

// --- banner: worker and Anki state ----------------------------------------------------

async function refreshBanner() {
  try {
    const o = await get("/overview");
    const waiting = o.jobs.pending + o.jobs.leased;
    const messages = [];
    if (waiting && (!o.worker || o.worker.seconds_ago > 120)) {
      messages.push(o.worker
        ? `${waiting} job(s) en attente du worker, dernier passage ${ago(o.worker.seconds_ago)}.`
        : `${waiting} job(s) en attente : aucun worker ne s'est encore présenté.`);
    }
    if (o.anki.configured && o.anki.last_error) messages.push(`Synchro Anki : ${o.anki.last_error}`);
    banner.textContent = messages.join(" ");
  } catch (e) { /* offline banner handles it */ }
}

offline.listeners.push((isOffline) => {
  document.body.classList.toggle("is-offline", isOffline);
  if (isOffline) banner.textContent = "Hors ligne : le serveur ne répond pas.";
  else refreshBanner();
});

// --- documents --------------------------------------------------------------------------

async function documentsView() {
  const docs = await get("/documents");
  const list = el("ul", { class: "doc-list" });
  for (const d of docs) {
    const extra = [];
    if (d.pages) extra.push(`${d.pages} p.`);
    if (d.chunk_count) extra.push(`${d.chunk_count} morceau(x)`);
    if (d.ocr_pages) extra.push(`${d.ocr_pages} p. à lire en OCR`);
    if (d.drafts_total) extra.push(`${d.drafts_to_review} / ${d.drafts_total} cartes à relire`);
    list.append(el("li", {},
      el("a", { class: "title", href: `#/doc/${d.id}` }, d.title || d.filename),
      badge(d.status),
      el("span", { class: "muted small" }, extra.join(" · ")),
      d.drafts_to_review ? el("a", { href: `#/review/${d.id}` }, "Relire") : null,
    ));
  }
  if (!docs.length) list.append(el("li", { class: "muted" }, "Aucun document pour l'instant."));
  clear(main, el("h1", {}, "Documents"), uploadPanel(), el("div", { class: "panel" }, list));
  if (docs.some((d) => ["uploaded", "extracting", "generating"].includes(d.status))) poll(documentsView);
  refreshBanner();
}

function uploadPanel() {
  const input = el("input", { type: "file", accept: "application/pdf,.pdf", id: "file-input" });
  const bar = el("progress", { max: 1, value: 0, hidden: true });
  const drop = el("label", { class: "drop", for: "file-input" }, "Déposer un PDF ici, ou cliquer pour le choisir", input);
  input.hidden = true;
  async function send(file) {
    if (!file) return;
    bar.hidden = false;
    try {
      const doc = await upload(file, (p) => { bar.value = p; });
      toast(`« ${file.name} » déposé : extraction en cours.`);
      location.hash = `#/doc/${doc.id}`;
    } catch (e) {
      toast(e.status === 409 ? "Ce document a déjà été déposé." : e.message, "error");
    } finally {
      bar.hidden = true;
      input.value = "";
    }
  }
  input.addEventListener("change", () => send(input.files[0]));
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); send(e.dataTransfer.files[0]); });
  return el("div", { class: "panel" }, drop, bar);
}

// --- one document -------------------------------------------------------------------------

async function documentView(id) {
  const [doc, gen, data, profiles, overview] = await Promise.all([
    get(`/documents/${id}`), get(`/documents/${id}/generation`), get(`/documents/${id}/review`), get("/profiles"),
    get("/overview"),
  ]);
  const status = gen.status;
  const title = doc.title || doc.filename;
  const info = [`${doc.pages ?? "?"} p.`, `${doc.chunk_count} morceau(x)`];
  const excluded = doc.page_info.filter((p) => p.excluded).map((p) => p.page_no);
  const ocr = doc.page_info.filter((p) => p.needs_ocr).map((p) => p.page_no);
  if (excluded.length) info.push(`pages écartées : ${excluded.join(", ")}`);
  if (ocr.length) info.push(`à lire en OCR (v0.3) : ${ocr.join(", ")}`);
  if (doc.purged_at) info.push(`PDF d'origine purgé le ${new Date(doc.purged_at * 1000).toLocaleDateString("fr-FR")}`);
  else if (doc.purge_after) info.push(`PDF purgé après le ${new Date(doc.purge_after * 1000).toLocaleDateString("fr-FR")}`);

  const parts = [
    el("div", { class: "row" }, el("h1", {}, title), badge(status)),
    el("p", { class: "muted small" }, info.join(" · ")),
  ];
  if (doc.error) parts.push(el("div", { class: "panel" }, el("p", { class: "warn" }, doc.error)));

  // generation
  const gp = el("div", { class: "panel" }, el("h2", {}, "Génération"));
  if (status === "chunked") {
    const select = el("select", { "aria-label": "Profil" },
      profiles.map((p) => el("option", { value: p.id, selected: p.default }, `${p.name} — ${p.description || p.deck}`)));
    const go = el("button", { class: "primary", onclick: async () => {
      go.disabled = true;
      try {
        const r = await post(`/documents/${id}/generate`, { profile_id: Number(select.value) });
        toast(`${r.jobs} job(s) créés.`);
        route();
      } catch (e) { toast(e.message, "error"); go.disabled = false; }
    } }, "Générer les cartes");
    gp.append(el("div", { class: "row" }, select, go));
  } else if (["generating", "in_review", "validated", "in_anki"].includes(status) && gen.chunks_total) {
    gp.append(...generationProgress(id, gen, overview));
  } else {
    gp.append(el("p", { class: "muted" }, status === "error" ? "L'extraction a échoué." : "Extraction en cours…"));
  }
  parts.push(gp);

  // cards
  if (data.drafts.length) parts.push(draftsPanel(id, data));

  // chunks and maintenance
  const chunks = el("details", { class: "panel" }, el("summary", {}, `Morceaux de texte (${doc.chunk_count})`));
  chunks.addEventListener("toggle", async () => {
    if (!chunks.open || chunks.dataset.loaded) return;
    chunks.dataset.loaded = "1";
    for (const c of await get(`/documents/${id}/chunks`)) {
      chunks.append(el("details", {}, el("summary", { class: "small" }, `#${c.idx} · p. ${c.page_start}–${c.page_end} · ${c.heading_path || "—"} · ${c.tokens} tokens`),
        el("pre", { class: "chunk" }, c.text)));
    }
  }, { once: false });
  parts.push(chunks);

  const target = el("input", { type: "number", min: 200, max: 100000, step: 100, placeholder: "tokens", "aria-label": "Taille cible des morceaux" });
  const maint = el("details", { class: "panel" }, el("summary", {}, "Maintenance"),
    el("div", { class: "row" },
      target,
      el("button", { onclick: async () => {
        try {
          await post(`/documents/${id}/reextract`, target.value ? { target_tokens: Number(target.value) } : {});
          toast("Redécoupage lancé."); route();
        } catch (e) { toast(e.message, "error"); }
      } }, "Redécouper"),
      el("span", { class: "spacer" }),
      el("button", { class: "danger", onclick: async () => {
        if (!confirm(`Supprimer « ${title} » ?`)) return;
        try { await del(`/documents/${id}`); toast("Document supprimé."); location.hash = "#/"; }
        catch (e) { toast(e.message, "error"); }
      } }, "Supprimer")));
  parts.push(maint);

  clear(main, parts);
  if (["uploaded", "extracting"].includes(status)) poll(() => documentView(id).catch(showError));
  // While generating, only the progress panel is refreshed: the cards list and its selection stay put.
  if (status === "generating") poll(() => refreshGeneration(id, gp).catch(showError));
  refreshBanner();
}

const STAGES = { facts: "passe 1 (faits)", cards: "passe 2 (cartes)", single: "génération" };

function workerLine(overview, gen) {
  const w = overview.worker;
  if (!w) return "Aucun worker ne s'est encore présenté : les morceaux attendent.";
  if (w.seconds_ago > 120) return `Worker « ${w.id} » absent, dernier passage ${ago(w.seconds_ago)} : les morceaux attendent son retour.`;
  if (gen.running.length) return `Worker « ${w.id} » au travail.`;
  if (w.gpu_free === false) return `Worker « ${w.id} » en attente : ${w.gpu_reason || "GPU occupé"}.`;
  return `Worker « ${w.id} » disponible, passage ${ago(w.seconds_ago)}.`;
}

function generationProgress(id, gen, overview) {
  const c = gen.chunks;
  const nodes = [
    el("div", { class: "row" },
      el("progress", { max: gen.chunks_total, value: c.done, "aria-label": "Morceaux terminés" }),
      el("span", { class: "small nowrap" }, `${c.done} / ${gen.chunks_total} morceaux`)),
  ];
  const lines = [];
  for (const r of gen.running) {
    lines.push(`En cours : morceau ${r.chunk}, ${STAGES[r.stage] || r.stage}${r.attempt > 1 ? ` (essai ${r.attempt})` : ""}.`);
  }
  if (gen.waiting.length) {
    const second = gen.waiting.filter((w) => w.stage === "cards").length;
    lines.push(`En attente : ${gen.waiting.length} morceau(x)${second ? `, dont ${second} prêt(s) pour la passe 2` : ""}.`);
  }
  if (c.failed) lines.push(`En échec : ${c.failed} morceau(x), après plusieurs essais.`);
  lines.push(`Cartes générées : ${gen.drafts}.`);
  if (gen.status === "generating") lines.push(workerLine(overview, gen));
  else lines.push(c.failed ? "Génération terminée, avec des morceaux en échec." : "Génération terminée.");
  nodes.push(...lines.map((t) => el("p", { class: "small" }, t)));
  if (c.failed && !gen.jobs_pending) {
    nodes.push(el("button", { onclick: async () => {
      try { const r = await post(`/documents/${id}/retry-failed`); toast(`${r.jobs} morceau(x) relancé(s).`); route(); }
      catch (e) { toast(e.message, "error"); }
    } }, "Relancer les morceaux en échec"));
  }
  return nodes;
}

async function refreshGeneration(id, panel) {
  if (!panel.isConnected) return;  // the user left the page
  const [gen, overview] = await Promise.all([get(`/documents/${id}/generation`), get("/overview")]);
  if (gen.status !== "generating") return documentView(id);  // finished: show the cards
  clear(panel, el("h2", {}, "Génération"), ...generationProgress(id, gen, overview));
  poll(() => refreshGeneration(id, panel).catch(showError));
}

function draftsPanel(id, data) {
  const counts = data.counts;
  const summary = Object.entries(counts).map(([s, n]) => `${STATUS_LABELS[s] || s} : ${n}`).join(" · ");
  const selected = new Set();
  const table = el("table", {}, el("thead", {}, el("tr", {},
    el("th", {}, el("input", { type: "checkbox", "aria-label": "Tout sélectionner", onchange: (e) => {
      for (const box of table.querySelectorAll("tbody input")) { box.checked = e.target.checked; box.dispatchEvent(new Event("change")); }
    } })),
    el("th", {}, "Carte"), el("th", { class: "col-type" }, "Type"), el("th", { class: "col-imp" }, "Imp."),
    el("th", {}, "Statut"))));
  const body = el("tbody");
  for (const d of data.drafts) {
    const first = Object.values(d.fields)[0] || "";
    const box = el("input", { type: "checkbox", "aria-label": "Sélectionner", onchange: (e) => {
      if (e.target.checked) selected.add(d.id); else selected.delete(d.id);
    } });
    const short = first.length > 160 ? first.slice(0, 160) + "…" : first;
    body.append(el("tr", {}, el("td", {}, box), el("td", { class: "preview" }, clozeNodes(short)),
      el("td", { class: "col-type" }, d.note_type), el("td", { class: "col-imp" }, d.importance ?? ""),
      el("td", {}, badge(d.status), " ", ankiBadge(d.anki_state))));
  }
  table.append(body);
  const bulk = (action, label) => el("button", { onclick: async () => {
    if (!selected.size) return toast("Aucune carte sélectionnée.");
    try { const r = await post("/drafts/bulk", { ids: [...selected], action }); toast(`${r.updated} carte(s) : ${label}.`); route(); }
    catch (e) { toast(e.message, "error"); }
  } }, label);
  const ready = data.drafts.filter((d) => ["accepted", "edited"].includes(d.status) && d.anki_state === "none").length;
  const send = el("button", { class: counts.to_review ? "" : "primary", onclick: async () => {
    send.disabled = true;
    try {
      const r = await post(`/documents/${id}/send-to-anki`);
      const parts = [`${r.added} carte(s) ajoutée(s) à Anki`];
      if (r.already_present) parts.push(`${r.already_present} déjà présente(s)`);
      toast(parts.join(", ") + ".");
      for (const e of r.errors) toast(`Carte ${e.draft_id} : ${e.reason}`, "error");
      if (r.second_sync_error) toast(`Ajoutées localement ; la synchro reprendra plus tard (${r.second_sync_error}).`, "error");
    } catch (e) { toast(e.message, "error"); }
    route();
  } }, `Envoyer vers Anki (${ready})`);
  return el("div", { class: "panel" },
    el("div", { class: "row" }, el("h2", {}, "Cartes"), el("span", { class: "muted small" }, summary), el("span", { class: "spacer" }),
      ready ? send : null,
      counts.to_review ? el("a", { href: `#/review/${id}` }, el("button", { class: "primary" }, "Relire")) : null),
    el("div", { class: "row small" }, "Sélection :", bulk("accept", "garder"), bulk("reject", "rejeter"), bulk("reset", "remettre à relire")),
    el("div", { class: "table-wrap" }, table));
}

function ankiBadge(state) {
  if (state === "synced") return el("span", { class: "badge badge-in_anki" }, "Dans Anki");
  if (state === "added_local") return el("span", { class: "badge" }, "Envoi en cours");
  return null;
}

// --- review, one card at a time ------------------------------------------------------------

async function reviewView(id) {
  const data = await get(`/documents/${id}/review?status=to_review`);
  const queue = data.drafts.map((d) => d.id);
  const total = Object.values(data.counts).reduce((a, b) => a + b, 0);
  const history = [];  // [{id, previous status}] for undo
  let index = 0;
  let editing = false;
  let busy = false;  // a decision is being saved: ignore further key presses or taps

  const root = el("div");
  clear(main, el("div", { class: "review" },
    el("div", { class: "row back" }, el("a", { href: `#/doc/${id}` }, `← ${data.document.title}`)), root));

  async function show() {
    editing = false;
    if (index >= queue.length) {
      clear(root, el("div", { class: "panel" }, el("h1", {}, "Relecture terminée"),
        el("p", {}, "Toutes les cartes de ce document ont été relues."),
        el("div", { class: "row" },
          history.length ? el("button", { onclick: undo }, "Annuler la dernière décision") : null,
          el("a", { href: `#/doc/${id}` }, el("button", { class: "primary" }, "Retour au document")))));
      return;
    }
    const draft = await get(`/drafts/${queue[index]}`);
    const done = total - (queue.length - index);
    const excerpt = draft.source_excerpt
      ? el("div", { class: "excerpt" },
          draft.excerpt_found === false ? el("div", { class: "warn" }, "⚠ Extrait non retrouvé dans le texte : vérifier la carte.") : null,
          `« ${draft.source_excerpt} »`)
      : null;
    const source = el("details", {}, el("summary", { class: "small muted" }, `Texte complet · p. ${draft.pages[0]}–${draft.pages[1]}`),
      el("pre", { class: "chunk" }, highlight(draft.chunk_text, draft.source_excerpt)));
    const card = el("div", { class: "card" },
      el("div", { class: "meta" }, el("span", {}, draft.note_type), el("span", {}, `importance ${draft.importance ?? "?"}`),
        el("span", {}, draft.heading_path || ""), el("span", { class: "spacer" }), el("span", {}, `${done + 1} / ${total}`)),
      cardView(draft), excerpt, source);
    const actions = el("div", { class: "actions" },
      el("button", { class: "keep", onclick: () => decide(draft, "accept") }, "Garder"),
      el("button", { class: "edit", onclick: () => edit(draft, card, actions) }, "Modifier"),
      el("button", { class: "reject", onclick: () => decide(draft, "reject") }, "Rejeter"),
      el("button", { onclick: undo, disabled: !history.length }, "Annuler"));
    clear(root, card, actions, el("p", { class: "keys" }, "Clavier : G ou → garder · M modifier · R ou ← rejeter · U annuler"));
  }

  async function decide(draft, action, extra = {}) {
    if (busy) return;
    busy = true;
    try {
      await patch(`/drafts/${draft.id}`, { action, ...extra });
      history.push(draft.id);
      index += 1;
      await show();
    } catch (e) { toast(e.message, "error"); }
    finally { busy = false; }
  }

  async function undo() {
    if (busy || !history.length) return;
    busy = true;
    const last = history.pop();
    try {
      await patch(`/drafts/${last}`, { action: "reset" });
      index = queue.indexOf(last);
      await show();
    } catch (e) { toast(e.message, "error"); history.push(last); }
    finally { busy = false; }
  }

  function edit(draft, card, actions) {
    editing = true;
    const inputs = {};
    const form = el("form", { class: "edit-form" });
    for (const [name, value] of Object.entries(draft.fields)) {
      inputs[name] = el("textarea", { name, rows: Math.min(8, Math.max(2, value.split("\n").length + 1)) });
      inputs[name].value = value;
      form.append(el("label", {}, name), inputs[name]);
    }
    const tags = el("input", { name: "tags", value: draft.tags, "aria-label": "Tags" });
    form.append(el("label", {}, "Tags"), tags);
    const save = async (e) => {
      e && e.preventDefault();
      const fields = Object.fromEntries(Object.entries(inputs).map(([k, t]) => [k, t.value]));
      await decide(draft, "edit", { fields, tags: tags.value });
    };
    form.addEventListener("submit", save);
    form.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) save(e);
      if (e.key === "Escape") show();
    });
    clear(card, card.firstChild, form);
    clear(actions,
      el("button", { class: "keep", onclick: save }, "Enregistrer"),
      el("button", { onclick: () => show() }, "Annuler la modification"));
    Object.values(inputs)[0].focus();
  }

  keyHandler = (e) => {
    if (editing || e.ctrlKey || e.metaKey || e.altKey || ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
    const buttons = root.querySelectorAll(".actions button");
    const key = e.key.toLowerCase();
    if (key === "g" || e.key === "ArrowRight") buttons[0]?.click();
    else if (key === "m") buttons[1]?.click();
    else if (key === "r" || e.key === "ArrowLeft") buttons[2]?.click();
    else if (key === "u") undo();
    else return;
    e.preventDefault();
  };
  document.addEventListener("keydown", keyHandler);
  await show();
}

/** The chunk text with the quoted excerpt highlighted (text nodes only). */
function highlight(text, excerpt) {
  if (!excerpt) return text;
  const at = text.toLowerCase().indexOf(excerpt.toLowerCase().trim());
  if (at < 0) return text;
  const end = at + excerpt.trim().length;
  return [text.slice(0, at), el("mark", {}, text.slice(at, end)), text.slice(end)];
}

// --- status ----------------------------------------------------------------------------------

async function statusView() {
  const [o, profiles] = await Promise.all([get("/overview"), get("/profiles")]);
  const anki = o.anki;
  const sync = el("button", { class: "primary", disabled: !anki.configured || anki.busy, onclick: async () => {
    sync.disabled = true;
    try { const r = await post("/anki/sync"); toast(`Synchro : ${r.result === "full_download" ? "collection téléchargée" : "faite"}.`); }
    catch (e) { toast(e.message, "error"); }
    statusView().catch(showError);
  } }, "Synchroniser maintenant");
  clear(main,
    el("h1", {}, "État"),
    el("div", { class: "panel" }, el("h2", {}, "Worker"),
      o.worker
        ? el("p", {}, `${o.worker.id} · dernier passage ${ago(o.worker.seconds_ago)} · `
            + `GPU ${o.worker.gpu_free ? "libre" : `occupé${o.worker.gpu_reason ? ` (${o.worker.gpu_reason})` : ""}`}`
            + (o.worker.gpu_vendor ? ` · contrôle ${o.worker.gpu_vendor}${o.worker.gpu_card ? `, carte ${o.worker.gpu_card}` : ""}` : ""))
        : el("p", { class: "muted" }, "Aucun worker ne s'est encore présenté."),
      el("p", { class: "small muted" }, `Jobs en attente : ${o.jobs.pending} · en cours : ${o.jobs.leased} · échoués : ${o.jobs.failed}`)),
    el("div", { class: "panel" }, el("h2", {}, "Anki"),
      anki.configured
        ? el("p", {}, anki.last_sync_at ? `Dernière synchro ${ago(o.now - anki.last_sync_at)} : ${anki.last_error || anki.last_result}` : "Pas encore synchronisé.")
        : el("p", { class: "muted" }, "Synchro non configurée (ANKI_SYNC_ENDPOINT…)."),
      sync),
    el("div", { class: "panel" }, el("h2", {}, "Profils"),
      el("ul", {}, profiles.map((p) => el("li", {}, el("b", {}, p.name), ` — ${p.description || ""} (paquet ${p.deck}, ${p.language}, ${p.strategy})`)))),
    el("div", { class: "panel" }, el("button", { onclick: async () => {
      await api("POST", "/auth/logout", {}).catch(() => {});
      location.href = "/login";
    } }, "Se déconnecter")));
}

// --- start ----------------------------------------------------------------------------------

window.addEventListener("hashchange", route);
route();
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});

// --- settings ------------------------------------------------------------------------------

const ORIGINS = { default: "par défaut", env: "variable d'environnement", ui: "modifié ici" };

function settingInput(s) {
  const value = s.value ?? "";
  if (s.choices.length) {
    const options = (s.value === null ? [""] : []).concat(s.choices);
    return el("select", { name: s.key, "aria-label": s.label },
      options.map((c) => el("option", { value: c, selected: c === value }, c === "" ? "(valeur du worker)" : c)));
  }
  const attrs = { name: s.key, "aria-label": s.label, value };
  if (s.type === "int") {
    Object.assign(attrs, { type: "number", step: 1, inputmode: "numeric" });
    if (s.ge !== undefined) attrs.min = s.ge;
    if (s.gt !== undefined) attrs.min = s.gt + 1;
    if (s.le !== undefined) attrs.max = s.le;
    if (s.lt !== undefined) attrs.max = s.lt - 1;
  } else {
    attrs.type = "text";
  }
  if (s.value === null) attrs.placeholder = s.key.startsWith("worker_") ? "valeur du worker" : "—";
  return el("input", attrs);
}

function readInput(input, s) {
  const raw = input.value.trim();
  if (raw === "") return null;
  return s.type === "int" ? Number(raw) : raw;
}

function settingRow(s, workerInfo, onReset) {
  const short = s.key.replace(/^worker_/, "");
  const pinned = s.key.startsWith("worker_") && workerInfo && workerInfo.pinned.includes(short);
  const notes = [ORIGINS[s.origin]];
  if (s.origin === "ui" && s.default !== null) notes.push(`défaut : ${s.default}`);
  if (pinned) notes.push(`fixé sur la machine du worker « ${workerInfo.id} » (${workerInfo.effective[short]}) : ce réglage ne s'y applique pas`);
  return el("div", { class: "setting" },
    el("label", { class: "setting-label" }, s.label, s.unit ? el("span", { class: "muted" }, ` (${s.unit})`) : null),
    el("div", { class: "row" }, settingInput(s),
      s.origin === "ui" ? el("button", { type: "button", class: "small", onclick: () => onReset(s.key) }, "Rétablir") : null),
    s.help ? el("p", { class: "muted small" }, s.help) : null,
    el("p", { class: `small ${pinned ? "warn" : "muted"}` }, notes.join(" · ")));
}

async function settingsView() {
  const data = await get("/settings");
  const save = async (changes) => {
    try { await api("PUT", "/settings", changes); toast("Paramètres enregistrés."); settingsView().catch(showError); }
    catch (e) { toast(e.message, "error"); }
  };
  const reset = (key) => save({ [key]: null });

  const sections = new Map();
  for (const s of data.settings) {
    if (!sections.has(s.section)) sections.set(s.section, { label: s.section_label, items: [] });
    sections.get(s.section).items.push(s);
  }
  const panels = [];
  for (const [key, section] of sections) {
    const form = el("form", { class: "panel settings-form", "data-section": key },
      el("h2", {}, section.label),
      key === "worker" ? el("p", { class: "muted small" },
        "Envoyés au worker à chaque passage. Une valeur fixée dans son worker.env reste prioritaire.") : null,
      section.items.map((s) => settingRow(s, data.worker, reset)),
      el("div", { class: "row" }, el("span", { class: "spacer" }), el("button", { class: "primary", type: "submit" }, "Enregistrer")));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const changes = {};
      for (const s of section.items) {
        const value = readInput(form.elements[s.key], s);
        if (value !== s.value) changes[s.key] = value;
      }
      if (!Object.keys(changes).length) return toast("Aucun changement.");
      save(changes);
    });
    panels.push(form);
  }

  const i = data.info;
  const line = (label, value) => el("p", { class: "small" }, el("span", { class: "muted" }, `${label} : `), String(value ?? "—"));
  const info = el("div", { class: "panel" }, el("h2", {}, "Configuration du serveur (lecture seule)"),
    el("p", { class: "muted small" }, "Ces valeurs viennent du fichier .env du serveur et ne se modifient pas ici."),
    line("Base de données", `${i.paths.database} (journal ${i.journal_mode})`),
    line("Fichiers", i.paths.files),
    line("Copie de la collection Anki", i.paths.collection),
    line("Profils", i.paths.profiles),
    line("Serveur de synchro Anki", i.anki.endpoint ? `${i.anki.endpoint} (compte ${i.anki.username})` : "non configuré"),
    line("Moteur LLM", i.engine),
    line("Secrets", Object.entries(i.secrets).map(([k, ok]) => `${k} ${ok ? "configuré" : "absent"}`).join(" · ")),
    line("Versions", `CardFactory ${i.versions.cardfactory} · Anki ${i.versions.anki} · pymupdf ${i.versions.pymupdf}`));

  clear(main, el("h1", {}, "Paramètres"), panels, info);
}
