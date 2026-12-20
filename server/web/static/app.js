import { api, del, download, get, offline, patch, post, put, upload } from "./api.js";
import { cardPop } from "./cardpop.js";
import { maskEditor } from "./masks.js";
import { pageViewer } from "./viewer.js";
import { ago, cardForm, cardView, clear, clozeNodes, el, figureImage, isCloze, toast } from "./ui.js";

// CardFactory PWA. Card text comes from an LLM: it is only ever inserted as text (el() / text nodes).

const main = document.getElementById("main");
const banner = document.getElementById("banner");
const pills = document.getElementById("status-pills");
let pollTimer = null;
let keyHandler = null;

// --- routing: #/  #/doc/12[/parts|/read[/7]|/generation|/text|/advanced|/prepare[/part/2]]  #/review/12  #/settings[/worker|…] ----

const routes = [
  [/^#?\/?$/, () => documentsView()],
  [/^#\/doc\/(\d+)(?:\/(parts|cards|document|prepare|generation|text|advanced))?(?:\/part\/(\d+))?$/,
    (id, section, part) => documentView(Number(id), section || null, part == null ? null : Number(part))],
  [/^#\/doc\/(\d+)\/read(?:\/(\d+))?$/, (id, page) => documentView(Number(id), "read", null, page == null ? null : Number(page))],
  [/^#\/review\/(\d+)(?:\/part\/(\d+))?$/, (id, part) => reviewView(Number(id), part == null ? null : Number(part))],
  [/^#\/settings(?:\/([a-z]+))?$/, (section) => settingsView(section)],
  [/^#\/profiles$/, () => profilesView()],
  [/^#\/profiles\/(new|\d+)$/, (id) => profileEditor(id === "new" ? null : Number(id))],
  [/^#\/lab(?:\/(trials|sets|drafts))?$/, (tab) => labView(tab || "trials")],
  [/^#\/lab\/trials\/(\d+)$/, (id) => trialView(Number(id))],
  [/^#\/lab\/sets\/new$/, () => testSetEditor()],
  [/^#\/lab\/sets\/(\d+)$/, (id) => testSetView(Number(id))],
  [/^#\/lab\/drafts\/(\d+)$/, (id) => profileEditor(null, Number(id))],
  [/^#\/journal$/, () => journalView()],
  [/^#\/status$/, () => { location.hash = "#/"; openStatus(); return Promise.resolve(); }],  // the old status page
];

const maskDrafts = new Map(); // figures with hidden labels: the masks changed and not saved yet, by figure
const settingsDraft = new Map(); // settings typed and not saved yet, kept from one section to another

// Each navigation has its number: a view still loading from before (a refresh answered late) must not draw over the
// page opened since. `here()` at the start of a view, then `if (!stillHere()) return;` after each wait.
let routeSeq = 0;
const here = () => { const seq = routeSeq; return () => seq === routeSeq; };

function route() {
  routeSeq += 1;
  clearTimeout(pollTimer);
  if (keyHandler) document.removeEventListener("keydown", keyHandler);
  keyHandler = null;
  const hash = location.hash || "#/";
  document.body.classList.remove("prep-wide");  // the preparation's own layout: it puts it back if kept
  const section = ["#/settings", "#/profiles", "#/lab"].find((h) => hash.startsWith(h)) || "#/";
  if (section !== "#/settings") settingsDraft.clear();
  for (const link of document.querySelectorAll("header.top nav a")) {
    const active = link.getAttribute("href") === section;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  }
  for (const [pattern, view] of routes) {
    const m = hash.match(pattern);
    if (m) return view(...m.slice(1)).catch(showError);
  }
  location.hash = "#/";
}

function showError(e) {
  if (e && e.status === 401) return;
  clear(main, el("div", { class: "panel" }, el("p", { class: "warn" }, e.message || String(e))));
}

let pollingAt = 0;  // the view follows something running: the status pills too
function poll(fn, ms = 4000) {
  pollingAt = Date.now();
  clearTimeout(pollTimer);
  const stillHere = here();
  pollTimer = setTimeout(() => { if (stillHere()) fn().catch(showError); }, ms);
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

// --- status pills (worker, Anki) and their panel; the banner for what needs attention -------------

let overviewCache = null;
let statusOpen = false;

function duration(s) {
  return s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")}` : `${Math.floor(s / 3600)} h ${String(Math.floor(s / 60) % 60).padStart(2, "0")}`;
}

// A time left, rounded: the model's thinking varies a lot from one chunk to the next.
function approx(s) {
  if (s < 60) return "moins d'une minute";
  const m = s < 1200 ? Math.ceil(s / 60) : Math.ceil(s / 300) * 5;
  return m < 60 ? `environ ${m} min` : `environ ${Math.floor(m / 60)} h${m % 60 ? ` ${String(m % 60).padStart(2, "0")}` : ""}`;
}

const QUEUE_WHAT = { cards: "Cartes", reading: "Lecture", figure: "Description d'un schéma", match: "Schéma et cartes déjà faites", occlusion: "Étiquettes d'une image", trial: "Essai", other: "Tâches" };

function batchLabel(b) {
  const what = QUEUE_WHAT[b.what] || QUEUE_WHAT.other;
  if (!b.title) return what;
  return b.what === "trial" ? `${what} « ${b.title} »` : `${what} de « ${b.title} »`;
}

function batchLeft(b) {
  const n = b.total - b.done - b.failed;
  return b.remaining_seconds == null ? `${plural(n, "tâche", "tâches")} à faire` : `reste ${approx(b.remaining_seconds)}`;
}

// The queue in the worker's panel: each launch, oldest first (the worker's order), its bar and its time left.
function queueSection(q) {
  if (!q || !q.batches.length) return null;
  const head = q.remaining_seconds == null ? "Estimation du temps après quelques tâches mesurées."
    : q.batches.length > 1 ? `Tout sera fini dans ${approx(q.remaining_seconds)}.` : null;
  return el("section", { class: "queue", "aria-label": "File d'attente" }, el("h3", {}, "File d'attente"),
    head ? el("p", { class: "tiny muted" }, head) : null,
    el("ol", { class: "queue-list" }, q.batches.map((b, i) => el("li", { class: "queue-item" },
      el("div", { class: "row small" }, el("span", { class: "queue-label" }, batchLabel(b)), el("span", { class: "spacer" }),
        el("span", { class: "muted nowrap" }, b.running || i === 0 ? batchLeft(b) : `en attente · ${batchLeft(b)}`)),
      el("progress", { max: b.total || 1, value: b.done + b.failed, "aria-label": `${batchLabel(b)} : ${b.done + b.failed} sur ${b.total}` }),
      el("div", { class: "row" }, el("span", { class: "tiny muted" }, `${b.done + b.failed} / ${b.total} tâches${b.failed ? `, dont ${b.failed} en échec` : ""}`),
        el("span", { class: "spacer" }),
        el("button", { type: "button", class: "small quiet danger", "aria-label": `Arrêter : ${batchLabel(b)}`, onclick: async (e) => {
          e.stopPropagation();
          const what = b.what === "reading" ? "Les pages non lues redeviendront « à lire »."
            : b.what === "cards" ? "Les morceaux non générés passeront en échec : « Relancer les morceaux en échec » reprendra."
            : "Ce qui n'est pas fait ne le sera pas.";
          if (!confirm(`Arrêter « ${batchLabel(b)} » ? ${what} La tâche en cours sur le worker va jusqu'au bout, sans être gardée.`)) return;
          try { const r = await post(`/queue/${b.batch}/stop`); toast(`${plural(r.stopped, "tâche arrêtée", "tâches arrêtées")}.`); }
          catch (err) { toast(err.message, "error"); }
          refreshStatus();
          route();
        } }, "Arrêter"))))));
}

function workerState(o) {
  const w = o.worker;
  const waiting = o.jobs.pending + o.jobs.leased;
  if (!w) return { cls: waiting ? "down" : "", text: "Aucun worker ne s'est encore présenté." };
  if (w.seconds_ago > 120) return { cls: waiting ? "down" : "", text: `Worker « ${w.id} » absent, dernier passage ${ago(w.seconds_ago)}.` };
  const act = w.activity;
  if (act) {
    const what = act.kind === "ocr" ? `lecture ${act.page ? `de la page ${act.page}` : "d'une image"}` : act.kind === "generate" ? "génération de cartes" : "comparaison de cartes";
    const on = act.document ? ` de « ${act.document} »` : "";
    const since = act.seconds >= 5 ? `, depuis ${duration(act.seconds)}` : "";
    const q = o.queue, first = q && q.batches[0];
    const left = q && q.remaining_seconds != null && q.batches.length ? `, reste ${approx(q.remaining_seconds).replace(/^environ /, "~")}` : "";
    const bar = first ? { max: first.total || 1, value: first.done + first.failed } : null;
    return act.phase === "loading"
      ? { cls: "busy loading", short: `chargement du modèle${left}`, bar, text: `Worker « ${w.id} » : chargement du modèle en mémoire${since}, pour la ${what}${on}.` }
      : { cls: "busy", short: `au travail${left}`, bar, text: `Worker « ${w.id} » au travail : ${what}${on}${since}.` };
  }
  if (w.gpu_free === false) return { cls: "waiting", text: `Worker « ${w.id} » en attente : ${w.gpu_reason || "GPU occupé"}.` };
  return { cls: "ok", text: `Worker « ${w.id} » disponible, passage ${ago(w.seconds_ago)}.` };
}

function ankiState(o) {
  const a = o.anki;
  if (!a.configured) return { cls: "", text: "Synchro non configurée : téléchargez vos cartes en fichier .apkg depuis chaque document." };
  if (a.last_error) return { cls: "down", text: `Synchro Anki : ${a.last_error}` };
  if (!a.ready) return { cls: "waiting", text: "Collection Anki pas encore téléchargée." };
  return { cls: "ok", text: a.last_sync_at ? `Dernière synchro ${ago(o.now - a.last_sync_at)}.` : "Prête." };
}

function renderPills(o) {
  const w = workerState(o), a = ankiState(o);
  const pill = (label, state) => el("button", { type: "button", class: "pill", "aria-expanded": String(statusOpen),
    "aria-label": `${label} : ${state.text}`, onclick: toggleStatus },
    el("span", { class: `dot ${state.cls}`, "aria-hidden": "true" }), el("span", { class: "pill-label" }, label),
    state.short ? el("span", { class: "pill-label pill-state" }, state.short) : null,
    state.bar ? el("progress", { class: "pill-bar", max: state.bar.max, value: state.bar.value, "aria-hidden": "true" }) : null);
  // redrawn every few seconds: the panel and its queue keep where they were scrolled to
  const scrolled = [".status-panel", ".queue-list"].map((sel) => pills.querySelector(sel)?.scrollTop || 0);
  clear(pills, pill("Worker", w), pill("Anki", a), statusOpen ? statusPanel(o, w, a) : null);
  [".status-panel", ".queue-list"].forEach((sel, i) => { const node = pills.querySelector(sel); if (node) node.scrollTop = scrolled[i]; });
}

function statusPanel(o, w, a) {
  const sync = el("button", { type: "button", class: "small", disabled: !o.anki.configured || o.anki.busy, onclick: async () => {
    sync.disabled = true;
    try { const r = await post("/anki/sync"); toast(`Synchro : ${r.result === "full_download" ? "collection téléchargée" : "faite"}.`); }
    catch (e) { toast(e.message, "error"); }
    refreshStatus();
  } }, "Synchroniser maintenant");
  const vendor = o.worker && o.worker.gpu_vendor
    ? `Contrôle ${o.worker.gpu_vendor}${o.worker.gpu_card ? `, carte ${o.worker.gpu_card}` : ""}` : "";
  return el("div", { class: "status-panel", role: "dialog", "aria-label": "État" },
    el("section", {}, el("h3", {}, "Worker"), el("p", { class: "small" }, w.text),
      vendor ? el("p", { class: "tiny muted" }, vendor) : null,
      el("p", { class: "tiny muted" }, `Jobs en attente : ${o.jobs.pending} · en cours : ${o.jobs.leased} · échoués : ${o.jobs.failed}`),
      el("p", { class: "small" }, el("a", { href: "#/journal" }, "Voir le journal"))),
    queueSection(o.queue),
    el("section", {}, el("h3", {}, "Anki"), el("p", { class: "small" }, a.text), el("div", { class: "row" }, sync)),
    el("section", {}, el("div", { class: "row" }, el("span", { class: "spacer" }),
      el("button", { type: "button", class: "small quiet", onclick: async () => {
        await api("POST", "/auth/logout", {}).catch(() => {});
        location.href = "/login";
      } }, "Se déconnecter"))));
}

function toggleStatus() {
  statusOpen = !statusOpen;
  if (overviewCache) renderPills(overviewCache);
  if (statusOpen) refreshStatus();
}
function openStatus() { if (!statusOpen) toggleStatus(); }

document.addEventListener("click", (e) => {
  // composedPath: the clicked pill may already have been redrawn (and detached) by its own handler
  if (statusOpen && !e.composedPath().includes(pills)) { statusOpen = false; if (overviewCache) renderPills(overviewCache); }
});
document.addEventListener("keydown", (e) => {
  if (statusOpen && e.key === "Escape") { statusOpen = false; if (overviewCache) renderPills(overviewCache); }
});

let statusAt = 0;
async function refreshStatus() {
  statusAt = Date.now();
  try {
    const o = await get("/overview");
    overviewCache = o;
    renderPills(o);
    const waiting = o.jobs.pending + o.jobs.leased;
    const messages = [];
    if (waiting && (!o.worker || o.worker.seconds_ago > 120)) {
      messages.push(o.worker
        ? `${plural(waiting, "job attend", "jobs attendent")} le worker, dernier passage ${ago(o.worker.seconds_ago)}.`
        : `${plural(waiting, "job attend", "jobs attendent")} : aucun worker ne s'est encore présenté.`);
    }
    if (o.anki.configured && o.anki.last_error) messages.push(`Synchro Anki : ${o.anki.last_error}`);
    banner.textContent = messages.join(" ");
    return o;
  } catch (e) { return null; /* the offline banner handles it */ }
}

offline.listeners.push((isOffline) => {
  document.body.classList.toggle("is-offline", isOffline);
  if (isOffline) banner.textContent = "Hors ligne : le serveur ne répond pas.";
  else refreshStatus();
});

// --- the journal of the tasks: what happened to each one, attempt by attempt ----------------------

const JOURNAL_WHAT = { facts: "Faits", cards: "Cartes", single: "Cartes", trial: "Essai du laboratoire", match: "Schéma et cartes déjà faites",
  page: "Lecture", zone: "Zone entourée", occlusion: "Étiquettes d'une image", embed: "Comparaison de cartes" };
const JOURNAL_END = ["done", "retry", "failed", "stopped"];
const stored = (key) => { try { return localStorage.getItem(key) === "1"; } catch { return false; /* private mode */ } };
const store = (key, on) => { try { localStorage.setItem(key, on ? "1" : ""); } catch { /* private mode */ } };
let journalOpen = false;  // in a document: kept from one tab to the next

const seconds = (s) => (s < 60 ? `${Math.round(s)} s` : duration(Math.round(s)));
function clockTime(at, now) {
  const d = new Date(at * 1000), today = new Date(now * 1000).toDateString() === d.toDateString();
  return `${today ? "" : `${d.toLocaleDateString("fr-FR", { day: "2-digit", month: "2-digit" })} `}${d.toLocaleTimeString("fr-FR")}`;
}
const journalPages = (j) => (!j.pages ? "" : j.pages[0] === j.pages[1] ? `p. ${j.pages[0]}` : `p. ${j.pages[0]}–${j.pages[1]}`);
const answerText = (e) => `Réponse${e.seconds == null ? "" : ` en ${seconds(e.seconds)}`}${e.tokens_out == null ? "" : ` (${e.tokens_out} tokens)`}`;

function eventText(e, j) {
  if (e.event === "leased") return `Essai ${e.attempt} : envoyé au modèle ${j.model}`;
  if (e.event === "loading") return "Chargement du modèle en mémoire…";
  if (e.event === "running") return "Modèle chargé, réponse en cours";
  if (e.event === "answer") return answerText(e);
  if (e.event === "done") return `✓ Terminé${e.detail ? ` : ${e.detail}` : ""}`;
  if (e.event === "retry") return `⚠ Essai ${e.attempt} refusé : ${reason(e.detail)}. La tâche sera réessayée.`;
  if (e.event === "failed") return `✗ Échec : ${reason(e.detail)}`;
  return `Arrêtée : ${e.detail}`;
}
const reason = (detail) => (detail || "raison inconnue").replace(/^résultat invalide : /, "");
const eventClass = (e) => (e === "retry" ? "warned" : e === "failed" ? "bad" : e === "done" ? "good" : "");

// One line per event, in the order of the clock. A task from before the journal has its end only.
function simpleLines(data, all) {
  const lines = [];
  for (const j of data.jobs) {
    const label = [`Tâche ${j.id}`, JOURNAL_WHAT[j.what], all && j.title ? `« ${j.title} »` : null, j.chunk ? `morceau ${j.chunk}` : null, journalPages(j) || null].filter(Boolean).join(" · ");
    const events = j.events.length ? j.events : j.finished_at ? [{ event: j.status, at: j.finished_at, attempt: j.attempts, detail: j.note }] : [];
    for (const e of events) lines.push({ at: e.at, cls: eventClass(e.event), label, text: eventText(e, j) });
  }
  return lines.sort((a, b) => a.at - b.at);  // stable: the events of a same second stay in order
}

// One line per request (an attempt of a task).
function requestLines(data, all) {
  const lines = [];
  for (const j of data.jobs) {
    const attempts = [...new Set(j.events.map((e) => e.attempt))];
    for (const n of attempts.length ? attempts : [j.attempts]) {
      const events = j.events.filter((e) => e.attempt === n);
      const answer = events.find((e) => e.event === "answer"), end = events.findLast((e) => JOURNAL_END.includes(e.event));
      const last = n === j.attempts;
      const state = end?.event || (!last ? "retry" : j.status);
      const note = end ? end.detail : last ? j.note : null;
      const took = answer?.seconds != null ? ` ${seconds(answer.seconds)}` : "";
      const result = state === "done" ? `✓${took}${note ? ` · ${note}` : ""}`
        : state === "retry" ? `⚠ essai ${n} refusé${took ? ` (${took.trim()})` : ""} : ${reason(note)}`
          : state === "failed" ? `✗ échec${n > 1 ? ` à l'essai ${n}` : ""} : ${reason(note)}`
            : state === "stopped" ? `arrêtée : ${note}`
              : state === "leased" ? `… en cours${j.started_at ? `, ${seconds(Math.max(0, data.now - j.started_at))}` : ""}${n > 1 ? ` (essai ${n})` : ""}` : "… en attente";
      lines.push({ key: `${j.id}/${n}`, job: j, at: events[0]?.at ?? j.started_at ?? j.finished_at ?? 0, events, answer, result, cls: eventClass(state),
        place: `[${j.n}/${j.total}]`, what: [JOURNAL_WHAT[j.what], all && j.title ? `« ${j.title} »` : null, journalPages(j) || null].filter(Boolean).join(" · "),
        excerpt: j.excerpt, asksAnswer: last && ["failed", "retry"].includes(state) && (!!answer || !events.length) });
    }
  }
  return lines.sort((a, b) => a.at - b.at);
}

/** The journal of a document (or of every one: `docId` null), following the tasks while it is on the page. */
function journalPanel(docId = null) {
  const all = docId == null;
  let problems = false, detailed = stored("journal-detailed"), withExcerpts = false, data = null, drawn = "", timer = null, asked = 0;
  const opened = new Set(), answers = new Map();  // the lines unfolded, the answers asked for: kept when the list is redrawn
  const list = el("ol", { class: "journal-list", "aria-label": "Journal des tâches" });
  const status = el("p", { class: "small journal-status", role: "status" });
  const check = (id, label, on, change) => el("label", { class: "row small check", for: id }, el("input", { type: "checkbox", id, checked: on,
    onchange: (e) => change(e.target.checked) }), label);
  const excerptsBox = check("journal-excerpts", "Inclure les extraits dans la copie", false, (on) => { withExcerpts = on; });
  excerptsBox.hidden = !detailed;
  const node = el("div", { class: "journal-panel" },
    el("div", { class: "row journal-tools" },
      check("journal-problems", "Problèmes seulement", false, (on) => { problems = on; refresh(); }),
      check("journal-detailed", "Détaillé", detailed, (on) => { detailed = on; store("journal-detailed", on); excerptsBox.hidden = !on; if (data) draw(); refresh(); }),
      excerptsBox, el("span", { class: "spacer" }),
      el("button", { type: "button", class: "small", id: "journal-copy", onclick: copy }, "Copier")),
    status, list);

  async function copy() {
    if (!data) return;
    const lines = detailed
      ? requestLines(data, all).flatMap((l) => [[clockTime(l.at, data.now), l.place, l.what, withExcerpts && l.excerpt ? `« ${l.excerpt} »` : null, l.result].filter(Boolean).join("  "),
        ...l.events.map((e) => `    ${clockTime(e.at, data.now)}  ${eventText(e, l.job)}`)])
      : simpleLines(data, all).map((l) => `${clockTime(l.at, data.now)}  ${l.label}  ${l.text}`);
    try { await navigator.clipboard.writeText([status.textContent, ...lines].filter(Boolean).join("\n")); toast("Journal copié."); }
    catch { toast("Copie refusée par le navigateur : sélectionnez le texte du journal.", "error"); }
  }

  // Why nothing moves, or what the worker is on.
  function statusLine(o) {
    const running = data.jobs.filter((j) => j.status === "leased").length;
    const again = data.jobs.filter((j) => j.status === "pending").length;
    const waiting = data.waiting + again;
    if (!running && !waiting) return "Aucune tâche en cours.";
    const parts = [running ? `${plural(running, "tâche", "tâches")} en cours` : null, waiting ? `${plural(waiting, "tâche", "tâches")} en attente` : null];
    const counts = `${parts.filter(Boolean).join(", ")}.`;
    if (!o) return counts;
    const models = [...data.waiting_models, ...data.jobs.filter((j) => j.status === "pending").map((j) => j.model)];
    const missing = o.worker && o.worker.seconds_ago <= 120 && o.worker.models.length ? [...new Set(models)].filter((m) => !o.worker.models.includes(m)) : [];
    return `${counts} ${workerState(o).text}${missing.length ? ` Modèle absent du worker : ${missing.join(", ")}.` : ""}`;
  }

  function requestRow(l) {
    const a = l.answer || {};
    const facts = [["Tâche", `${l.job.id}, modèle ${l.job.model}`], ["Tokens envoyés", a.tokens_in], ["Tokens reçus", a.tokens_out],
      ["Chargement du modèle", a.load_seconds == null ? null : `${String(a.load_seconds).replace(".", ",")} s`],
      ["Arrêt du modèle", a.done_reason === "length" ? "limite de tokens atteinte" : a.done_reason === "stop" ? "réponse finie" : a.done_reason]].filter(([, v]) => v != null);
    const slot = el("div", {});
    const showAnswer = () => clear(slot, answers.get(l.job.id) ? el("pre", {}, answers.get(l.job.id)) : el("p", { class: "muted small" }, "Le modèle n'a rien répondu."));
    if (answers.has(l.job.id)) showAnswer();
    const row = el("details", { class: "journal-row model-answer", open: opened.has(l.key), ontoggle: () => { if (row.open) opened.add(l.key); else opened.delete(l.key); } },
      el("summary", {}, el("span", { class: "journal-time" }, l.at ? clockTime(l.at, data.now) : ""), el("span", { class: "journal-place" }, l.place),
        el("span", { class: "journal-what" }, l.what), l.excerpt ? el("span", { class: "journal-excerpt" }, `« ${l.excerpt} »`) : null,
        el("span", { class: `journal-result ${l.cls}` }, l.result)),
      el("dl", { class: "journal-facts small" }, facts.map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, String(v))))),
      el("ul", { class: "small" }, l.events.map((e) => el("li", { class: eventClass(e.event) }, `${clockTime(e.at, data.now)}  ${eventText(e, l.job)}`))),
      l.asksAnswer ? el("button", { type: "button", class: "small", onclick: async () => {
        try { answers.set(l.job.id, (await get(`/journal/${l.job.id}/answer`)).answer); showAnswer(); } catch (e) { toast(e.message, "error"); }
      } }, "Voir la dernière réponse du modèle") : null, slot);
    return el("li", {}, row);
  }

  function draw() {
    const signature = JSON.stringify([data.jobs, data.more, problems, detailed, data.jobs.some((j) => j.status === "leased") && detailed ? data.now : 0]);
    if (signature === drawn) return;  // nothing new: a selection in the list stays
    drawn = signature;
    const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 40, top = list.scrollTop;
    const rows = detailed ? requestLines(data, all).map(requestRow)
      : simpleLines(data, all).map((l) => el("li", { class: "journal-line" }, el("span", { class: "journal-time" }, clockTime(l.at, data.now)),
        el("span", { class: "journal-what" }, l.label), el("span", { class: `journal-result ${l.cls}` }, l.text)));
    clear(list, data.more ? el("li", { class: "tiny muted" }, "Les tâches plus anciennes ne sont pas montrées.") : null,
      rows.length ? rows : el("li", { class: "small muted" }, problems ? "Aucun problème." : "Aucune tâche lancée pour l'instant."));
    list.scrollTop = atEnd ? list.scrollHeight : top;  // follows the end, unless the user went up
  }

  async function refresh() {
    clearTimeout(timer);
    const mine = ++asked;
    const query = new URLSearchParams({ problems, excerpts: detailed, ...(all ? {} : { document_id: docId }) });
    try {
      const [next, o] = await Promise.all([get(`/journal?${query}`), refreshStatus()]);
      if (mine !== asked || !node.isConnected) return;  // another filter asked since, or the panel is closed
      data = next;
      draw();
      status.textContent = statusLine(o);
    } catch (e) { if (mine !== asked || !node.isConnected) return; status.textContent = e.message; }
    const busy = data && (data.waiting || data.jobs.some((j) => ["leased", "pending"].includes(j.status)));
    timer = setTimeout(() => { if (node.isConnected) refresh(); }, busy ? 2500 : 6000);
  }
  setTimeout(refresh);
  return node;
}

// In a document, under its head: folded, opened when wanted.
function journalBox(id) {
  const slot = el("div", {});
  const box = el("details", { class: "journal", open: journalOpen, ontoggle: () => {
    journalOpen = box.open;
    if (!box.open) clear(slot); else if (!slot.firstChild) slot.append(journalPanel(id));
  } }, el("summary", { class: "small" }, "Voir le journal des tâches"), slot);
  return box;
}

async function journalView() {
  clear(main, el("a", { href: "#/", class: "small" }, "← Vos documents"), el("h1", {}, "Journal des tâches"),
    el("p", { class: "small muted" }, "Ce que le modèle a fait, essai par essai, tous documents confondus. Gardé 30 jours."),
    el("section", { class: "panel" }, journalPanel()));
}

// --- stages of a document ----------------------------------------------------------------------

const STAGE = {
  uploaded: { label: "Extraction…", band: "", step: 1 },
  extracting: { label: "Extraction…", band: "", step: 1 },
  error: { label: "Erreur", band: "stage-error", step: 1, failed: true },
  chunked: { label: "Prêt à générer", band: "", step: 2 },
  generating: { label: "Génération en cours", band: "stage-running", step: 2 },
  in_review: { label: "À relire", band: "stage-review", step: 3 },
  validated: { label: "Relu, à envoyer", band: "stage-ready", step: 4 },
  in_anki: { label: "Dans Anki", band: "stage-anki", step: 5 },
};
const ankiSync = () => !overviewCache || overviewCache.anki.configured;
// `toExport`: kept cards new or changed since the last .apkg file (0 = all exported).
function stageOf(status, toSend, toExport, kept, doc) {
  if (status === "chunked" && doc && !doc.chunk_count && doc.ocr_pages) return { label: "Texte à lire", band: "", step: 1 };
  if (status === "validated" && !kept) return { label: "Relu", band: "stage-anki", step: 4 };
  if (status === "validated" && toSend && !toExport) return { label: "Exporté", band: "stage-anki", step: 5 };
  if (status === "validated" && !ankiSync()) return { ...STAGE.validated, label: "Relu, à télécharger" };
  return STAGE[status] || { label: status, band: "", step: 0 };
}

function fiche(band, ...children) {
  return el("article", { class: "fiche" }, el("div", { class: `band ${band}`, "aria-hidden": "true" }),
    el("div", { class: "body" }, ...children));
}

// The progress of a document, part by part (app/parts.py PHASES): how many parts are at each step.
const PHASES = [
  ["prepare", "à préparer", "à préparer"], ["ready", "prête à générer", "prêtes à générer"], ["running", "en génération", "en génération"],
  ["review", "à relire", "à relire"], ["reviewed", "relue", "relues"], ["anki", "dans Anki", "dans Anki"]];
const PHASE_OF = { prepare: "prepare", ready: "ready", changed: "ready", generating: "running", failed: "running",
  review: "review", send: "reviewed", done: "reviewed", anki: "anki", aside: "aside" };
function phaseCounts(parts) {
  const out = { prepare: 0, ready: 0, running: 0, review: 0, reviewed: 0, anki: 0, aside: 0 };
  for (const p of parts) if (PHASE_OF[p.state]) out[PHASE_OF[p.state]] += 1;
  return out;
}

// A bar in segments, one per step, and its legend ("3 à relire · 12 dans Anki · 2 hors plan").
function progressBar(counts, { legend = true } = {}) {
  if (!counts) return null;
  const total = PHASES.reduce((n, [k]) => n + counts[k], 0);
  if (!total && !counts.aside) return null;
  const words = PHASES.filter(([k]) => counts[k]).map(([k, one, many]) => [k, `${counts[k]} ${counts[k] === 1 ? one : many}`]);
  const bar = el("div", { class: "phase-bar", role: "img", "aria-label": `Parties : ${words.map((w) => w[1]).join(", ") || "aucune dans le plan"}` },
    PHASES.filter(([k]) => counts[k]).map(([k]) => {
      const seg = el("span", { class: `phase-seg phase-${k}` });
      seg.style.flexGrow = String(counts[k]);  // CSSOM: the CSP refuses style attributes
      return seg;
    }));
  const text = legend ? el("p", { class: "phase-legend small" },
    words.map(([k, w]) => el("span", {}, el("i", { class: `phase-dot phase-${k}`, "aria-hidden": "true" }), w)),
    counts.aside ? el("span", { class: "muted" }, `${counts.aside} hors plan`) : null) : null;
  return el("div", { class: "phase" }, total ? bar : null, text);
}

// --- documents ----------------------------------------------------------------------------------

async function documentsView() {
  const stillHere = here();
  if (docDrag) return poll(documentsView);  // a card is being moved: the page is rebuilt after
  const [docs] = await Promise.all([get("/documents"), refreshStatus()]);
  if (!stillHere()) return;
  if (docDrag) return poll(documentsView);
  const running = docs.filter((d) => d.status === "generating");
  const progress = Object.fromEntries(await Promise.all(running.map(async (d) => [d.id, await get(`/documents/${d.id}/generation`)])));
  if (!stillHere()) return;
  const input = fileInput();
  const head = el("div", { class: "page-head" },
    el("div", {}, el("h1", {}, "Vos documents"),
      el("p", { class: "muted" }, "Déposez un PDF ou des photos de pages : le texte est découpé, transformé en cartes, puis vous relisez avant l'envoi dans Anki. Un document exporté de CardFactory (.cardfactory) se dépose de la même façon.")),
    el("button", { type: "button", class: "primary", onclick: () => input.click() }, "+ Déposer un document"), input);
  const grid = docs.length
    ? el("div", { class: "doc-grid", id: "doc-grid" }, docs.map((d) => docCard(d, progress[d.id])))
    : el("div", { class: "empty" }, el("p", {}, "Aucun document pour l'instant."),
        el("p", { class: "small" }, "Déposez un PDF ou des photos avec le bouton ci-dessus, ou faites-les glisser sur la page. Plusieurs photos déposées ensemble forment un seul document, dans l'ordre de leurs noms."));
  const o = overviewCache;
  const version = o?.version ? el("p", { class: "small muted app-version" },
    `CardFactory ${o.version}${o.revision ? ` · révision ${o.revision}` : ""}`) : null;
  clear(main, head, uploadStatus, grid, version);
  if (docs.length > 1) sortable(grid);
  if (docs.some((d) => ["uploaded", "extracting", "generating"].includes(d.status))) poll(documentsView);
}

function docCard(d, gen) {
  const stage = stageOf(d.status, d.drafts_to_send, d.drafts_to_export, d.drafts_kept, d);
  const inPlan = d.progress ? PHASES.reduce((n, [k]) => n + d.progress[k], 0) : 0;
  const meta = [d.pages ? plural(d.pages, "page", "pages") : null,
    inPlan > 1 ? plural(inPlan, "partie", "parties") : null,
    d.drafts_total ? plural(d.drafts_total, "carte", "cartes") : null].filter(Boolean).join(" · ");
  let big = null, action = null, bar = null;
  const go = (label, hash, primary = false) => el("button", { type: "button", class: primary ? "primary" : "", onclick: () => { location.hash = hash; } }, label);
  switch (d.status) {
    case "in_review":
      big = [d.drafts_to_review, d.drafts_to_review === 1 ? "carte à relire" : "cartes à relire"];
      action = go("Relire", `#/review/${d.id}`, true);
      break;
    case "generating":
      big = gen ? [`${Math.round(100 * gen.chunks.done / (gen.chunks_total || 1))} %`, "généré"] : ["…", "génération"];
      bar = gen ? el("progress", { max: gen.chunks_total || 1, value: gen.chunks.done, "aria-label": "Génération" }) : null;
      break;
    case "chunked":
      if (!d.chunk_count && d.drafts_kept && !d.texts_to_validate) {  // only figures with hidden labels
        big = [d.drafts_kept, d.drafts_kept === 1 ? "carte sur schéma" : "cartes sur schéma"];
        action = go("Ouvrir", `#/doc/${d.id}`, true);
        break;
      }
      if (d.texts_to_validate || (!d.chunk_count && d.ocr_pages)) {
        big = d.texts_to_validate ? [d.texts_to_validate, d.texts_to_validate === 1 ? "texte lu à valider" : "textes lus à valider"]
          : [d.ocr_pages, d.ocr_pages === 1 ? "page à lire" : "pages à lire"];
        action = go(d.texts_to_validate ? "Vérifier le texte" : "Lire les pages", `#/doc/${d.id}/prepare`, true);
        break;
      }
      if (inPlan > 1) {
        const ready = d.progress.ready;
        big = ready ? [ready, ready === 1 ? "partie prête à générer" : "parties prêtes à générer"] : [inPlan, "parties"];
        action = go(ready ? "Choisir quoi générer" : "Voir les parties", `#/doc/${d.id}/parts`, !!ready);
      } else {
        big = [d.pages || "", d.pages === 1 ? "page prête à générer" : "pages prêtes à générer"];
        action = go("Générer les cartes", `#/doc/${d.id}/generation`, true);
      }
      break;
    case "validated":
      if (d.drafts_kept && !d.drafts_to_export) big = [d.drafts_kept, d.drafts_kept === 1 ? "carte exportée" : "cartes exportées"];
      else if (d.drafts_kept && !ankiSync()) {
        big = [d.drafts_to_export, d.drafts_to_export === 1 ? "carte à télécharger" : "cartes à télécharger"];
        action = go("Télécharger pour Anki", `#/doc/${d.id}`, true);
      } else if (d.drafts_to_send) {
        big = [d.drafts_to_send, d.drafts_to_send === 1 ? "carte à envoyer" : "cartes à envoyer"];
        action = go("Envoyer vers Anki", `#/doc/${d.id}`, true);
      } else big = [d.drafts_kept, d.drafts_kept === 1 ? "carte gardée" : "cartes gardées"];
      break;
    case "in_anki":
      big = [d.drafts_kept, d.drafts_kept === 1 ? "carte dans Anki" : "cartes dans Anki"];
      break;
    case "error":
      big = ["!", "extraction impossible"];
      action = go("Voir", `#/doc/${d.id}/advanced`);
      break;
    default:
      big = ["…", "extraction en cours"];
  }
  return el("div", { class: "doc-card", "data-id": d.id, "aria-roledescription": "document déplaçable" }, fiche(stage.band,
    el("span", { class: "eyebrow" }, stage.label),
    el("a", { class: "title", href: `#/doc/${d.id}` }, d.title || d.filename),
    meta ? el("span", { class: "small muted" }, meta) : null,
    d.readings_failed ? el("a", { class: "small warn", href: `#/doc/${d.id}/prepare`, onclick: () => { failuresOpen = true; } },
      plural(d.readings_failed, "lecture en échec", "lectures en échec")) : null,
    d.reader_page ? el("a", { class: "small", href: `#/doc/${d.id}/read/${d.reader_page}` }, `Reprendre la lecture p. ${d.reader_page}`) : null,
    el("div", { class: "grow" }),
    inPlan > 1 || d.progress?.aside ? progressBar(d.progress)
      : el("div", { class: "big" }, el("strong", {}, String(big[0])), el("span", { class: "small muted" }, big[1])),
    bar, action));
}

// The order of the documents, chosen by the user: a card is moved with the pointer (it follows it, a placeholder shows
// where it will land, the other cards slide), by a long press on a touch screen, or with Alt + arrows on the keyboard.
let docDrag = null;  // the move going on: the documents view waits for its end before rebuilding the page
const DRAG_START = 6;  // px before a press becomes a move (a click stays a click)
const LONG_PRESS = 400;  // ms, touch screens: shorter, the page scrolls

function saveOrder(grid) {
  const ids = [...grid.querySelectorAll(".doc-card[data-id]")].map((n) => Number(n.dataset.id));
  return api("PUT", "/documents/order", { ids }).catch((e) => { toast(e.message, "error"); route(); });
}

// Moves the other cards smoothly from where they were (FLIP) after the DOM changed in `change`.
function slide(grid, change) {
  const cards = [...grid.querySelectorAll(".doc-card:not(.dragging)")];
  const before = new Map(cards.map((n) => [n, n.getBoundingClientRect()]));
  change();
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  for (const n of cards) {
    const a = before.get(n), b = n.getBoundingClientRect();
    const dx = a.left - b.left, dy = a.top - b.top;
    if (dx || dy) n.animate([{ transform: `translate(${dx}px, ${dy}px)` }, { transform: "none" }], { duration: 180, easing: "ease-out" });
  }
}

function sortable(grid) {
  grid.addEventListener("keydown", (e) => {
    if (!e.altKey || !["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(e.key)) return;
    const card = e.target.closest(".doc-card");
    if (!card) return;
    e.preventDefault();
    const back = e.key === "ArrowUp" || e.key === "ArrowLeft";
    const other = back ? card.previousElementSibling : card.nextElementSibling;
    if (!other) return;
    const focus = document.activeElement;
    slide(grid, () => (back ? other.before(card) : other.after(card)));
    focus.focus();
    saveOrder(grid);
  });

  grid.addEventListener("pointerdown", (e) => {
    const card = e.target.closest(".doc-card");
    if (!card || docDrag || (e.pointerType === "mouse" && e.button !== 0) || e.target.closest("input, textarea, select")) return;
    const start = { x: e.clientX, y: e.clientY };
    const touch = e.pointerType !== "mouse";
    let timer = null, moved = false;
    const state = { card, id: e.pointerId, grab: null, holder: null, x: e.clientX, y: e.clientY, index: [...grid.children].indexOf(card), scroll: 0 };

    const begin = () => {
      const r = card.getBoundingClientRect();
      state.grab = { dx: start.x - r.left, dy: start.y - r.top };
      state.holder = el("div", { class: "doc-placeholder", "aria-hidden": "true" });
      state.holder.style.height = `${r.height}px`;  // CSSOM: the CSP refuses style attributes
      card.after(state.holder);
      Object.assign(card.style, { width: `${r.width}px`, height: `${r.height}px`, left: `${r.left}px`, top: `${r.top}px` });
      card.classList.add("dragging");
      document.body.classList.add("doc-dragging");
      docDrag = state;
      if (touch && navigator.vibrate) navigator.vibrate(15);
      try { card.setPointerCapture(state.id); } catch { /* already released */ }
      follow();
      tick();
    };
    // the card under the pointer: the placeholder goes before it (first half of the card) or after it
    // where a card is in the layout, not where its slide shows it now (the grid is the offset parent)
    const at = (n) => {
      const g = grid.getBoundingClientRect();
      const left = g.left + grid.clientLeft + n.offsetLeft, top = g.top + grid.clientTop + n.offsetTop;
      return { left, top, right: left + n.offsetWidth, bottom: top + n.offsetHeight, width: n.offsetWidth, height: n.offsetHeight };
    };
    const place = () => {
      const target = [...grid.querySelectorAll(".doc-card:not(.dragging)")].find((n) => {
        const r = at(n);
        return state.x >= r.left && state.x <= r.right && state.y >= r.top && state.y <= r.bottom;
      });
      if (!target) return;
      const r = at(target);
      const sameRow = Math.abs(r.top - at(state.holder).top) < r.height / 2;
      const after = sameRow ? state.x > r.left + r.width / 2 : state.y > r.top + r.height / 2;
      if ((after ? target.nextElementSibling : target.previousElementSibling) === state.holder) return;  // already there
      slide(grid, () => (after ? target.after(state.holder) : target.before(state.holder)));
    };
    const follow = () => {
      card.style.left = `${state.x - state.grab.dx}px`;
      card.style.top = `${state.y - state.grab.dy}px`;
      place();
    };
    // near the top or the bottom of the window, the page scrolls under the card
    const tick = () => {
      if (docDrag !== state) return;
      const edge = 60, h = window.innerHeight;
      const speed = state.y < edge ? -(edge - state.y) / 3 : state.y > h - edge ? (state.y - (h - edge)) / 3 : 0;
      if (speed) { window.scrollBy(0, speed); place(); }
      requestAnimationFrame(tick);
    };
    const finish = (cancel) => {
      clearTimeout(timer);
      removeEventListener("pointermove", move);
      removeEventListener("pointerup", up);
      removeEventListener("pointercancel", up);
      removeEventListener("keydown", key);
      card.removeEventListener("touchmove", hold);
      if (docDrag !== state) return;
      docDrag = null;
      document.body.classList.remove("doc-dragging");
      // the card never left its place in the page: cancelled, only the placeholder goes
      if (cancel) state.holder.remove(); else state.holder.replaceWith(card);
      card.classList.remove("dragging");
      card.removeAttribute("style");
      if (!cancel && [...grid.children].indexOf(card) !== state.index) saveOrder(grid);
      // the click that ends a move opens nothing
      const swallow = (c) => { c.stopPropagation(); c.preventDefault(); };
      addEventListener("click", swallow, { capture: true, once: true });
      setTimeout(() => removeEventListener("click", swallow, true), 300);
    };
    const move = (m) => {
      if (m.pointerId !== state.id) return;
      state.x = m.clientX; state.y = m.clientY;
      if (docDrag === state) { m.preventDefault(); follow(); return; }
      if (Math.hypot(m.clientX - start.x, m.clientY - start.y) > (touch ? 8 : DRAG_START)) {
        moved = true;
        if (touch) finish(true); else begin();  // a touch that moves before the long press: the page scrolls
      }
    };
    const up = (u) => { if (u.pointerId === state.id) finish(u.type === "pointercancel"); };
    const key = (k) => { if (k.key === "Escape" && docDrag === state) { k.preventDefault(); finish(true); } };
    const hold = (t) => { if (docDrag === state) t.preventDefault(); };  // no scrolling while a card is held
    addEventListener("pointermove", move, { passive: false });
    addEventListener("pointerup", up);
    addEventListener("pointercancel", up);
    addEventListener("keydown", key);
    card.addEventListener("touchmove", hold, { passive: false });
    if (touch) timer = setTimeout(() => { if (!moved) begin(); }, LONG_PRESS);
  });
  grid.addEventListener("contextmenu", (e) => { if (docDrag) e.preventDefault(); });  // the long press menu
  grid.addEventListener("dragstart", (e) => e.preventDefault());  // the browser's own drag of links and images
}

// Upload: the button, and files dropped anywhere on the page. Images sent together make one document.
const uploadStatus = el("div", { class: "upload-progress", hidden: true },
  el("progress", { max: 1, value: 0, "aria-label": "Envoi du document" }), el("span", { class: "small nowrap" }, "Envoi…"));

function fileInput() {
  const input = el("input", { type: "file", accept: "application/pdf,.pdf,image/jpeg,image/png,.cardfactory", multiple: true, id: "file-input", hidden: true });
  input.addEventListener("change", () => { const files = [...input.files]; input.value = ""; sendFiles(files); });
  return input;
}

async function sendFiles(files) {
  const images = files.filter((f) => /^image\/(jpeg|png)$/.test(f.type))
    .sort((a, b) => a.name.localeCompare(b.name, "fr", { numeric: true }));
  const others = files.filter((f) => !images.includes(f));  // PDFs, and documents exported from CardFactory
  const docs = [];
  for (const item of [...others, ...(images.length ? [images] : [])]) docs.push(await sendFile(item));
  const sent = docs.filter(Boolean);
  if (docs.length === 1 && sent.length) location.hash = `#/doc/${sent[0].id}`;
  else if (sent.length) { if (location.hash === "#/") route(); else location.hash = "#/"; }
}

async function sendFile(file) {
  const name = Array.isArray(file) ? (file.length > 1 ? `${file.length} images` : file[0].name) : file.name;
  const bar = uploadStatus.querySelector("progress");
  uploadStatus.hidden = false;
  try {
    if (!Array.isArray(file) && /\.cardfactory$/i.test(file.name)) {
      const r = await upload(file, (p) => { bar.value = p; }, "/api/documents/import");
      toast(`« ${r.title} » importé${r.profile ? `, avec le profil « ${r.profile} »` : ""}.${r.anki === "kept" ? " Ses cartes restent liées à leurs notes Anki."
        : r.anki === "dropped" ? " Ses cartes ne sont plus liées à Anki : ces notes appartiennent déjà à un document ici." : ""}${r.pdf ? "" : " Le fichier ne contenait pas le PDF."}`);
      return r;
    }
    const doc = await upload(file, (p) => { bar.value = p; });
    toast(`« ${name} » déposé : extraction en cours.`);
    return doc;
  } catch (e) {
    toast(`« ${name} » : ${e.status === 409 ? "ce document a déjà été déposé." : e.message}`, "error");
    return null;
  } finally {
    uploadStatus.hidden = true;
    bar.value = 0;
  }
}

let dragDepth = 0;
document.addEventListener("dragenter", (e) => { if (e.dataTransfer?.types.includes("Files")) { dragDepth += 1; document.body.classList.add("dragging"); } });
document.addEventListener("dragleave", () => { dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) document.body.classList.remove("dragging"); });
document.addEventListener("dragover", (e) => { if (e.dataTransfer?.types.includes("Files")) e.preventDefault(); });
document.addEventListener("drop", (e) => {
  if (!e.dataTransfer?.files.length) return;
  e.preventDefault();
  dragDepth = 0;
  document.body.classList.remove("dragging");
  sendFiles([...e.dataTransfer.files]);
});

// --- one document -------------------------------------------------------------------------------

// Four tabs; the settings gather the fine preparation, the generation, the cut text and the rest.
const TABS = [["read", "Lire"], ["parts", "Parties"], ["cards", "Cartes"], ["settings", "Réglages"]];
const SETTINGS = [["prepare", "Préparation"], ["generation", "Génération"], ["text", "Texte découpé"], ["advanced", "Avancé"]];
const tabOf = (section) => (section === "document" ? "cards" : SETTINGS.some(([k]) => k === section) ? "settings" : section);
const REST = ["in_review", "validated", "in_anki"];  // generated, nothing running
const BEFORE_CARDS = ["uploaded", "extracting", "chunked", "error"];
const BEFORE_PARTS = ["uploaded", "extracting", "error"];

async function documentView(id, section, part = null, page = null) {
  const stillHere = here();
  const asked = section;  // none: chosen once the document is chunked
  const [doc, gen, review, overview, similar, reading] = await Promise.all([
    get(`/documents/${id}`), get(`/documents/${id}/generation`), get(`/documents/${id}/review`), refreshStatus(),
    get(`/documents/${id}/similar`).catch(() => ({})),  // a help for the review: the page works without it
    get(`/documents/${id}/reading`),
  ]);
  const parts = BEFORE_PARTS.includes(gen.status) ? [] : await get(`/documents/${id}/parts`);
  if (!stillHere()) return;
  for (const d of review.drafts) d.similar = similar[d.id] || [];
  const status = gen.status;
  // No section in the address: the parts when there are several, else the preparation until there are cards, then the cards.
  section = section || (parts.length > 1 ? "parts" : BEFORE_CARDS.includes(status) ? "prepare" : "cards");
  if (section !== "prepare") part = null;
  const title = doc.title || doc.filename;
  const total = review.drafts.length;
  const ctx = { id, doc, gen, review, overview, status, title, total, parts, part, page, reading };
  // The figures with hidden labels count as kept cards, one per mask, once validated.
  const countCards = (occlusions) => {
    const cards = (test) => occlusions.filter((o) => o.validated && test(o)).reduce((n, o) => n + o.masks.length, 0);
    ctx.figures = { kept: cards(() => true), inAnki: cards((o) => o.anki_state !== "none") };
    const kept = review.drafts.filter((d) => ["accepted", "edited"].includes(d.status));
    ctx.counts = {};
    for (const d of review.drafts) ctx.counts[d.status] = (ctx.counts[d.status] || 0) + 1;
    ctx.kept = kept.length + ctx.figures.kept;
    ctx.toSend = kept.filter((d) => d.anki_state !== "synced").length + cards((o) => o.anki_state !== "synced" || !o.media_synced);
    ctx.toExport = kept.filter((d) => !d.exported_at).length + cards((o) => !o.exported_at);
  };
  countCards(reading.occlusions);
  ctx.refreshFiche = async (occlusions) => {  // without losing the place in the page
    if (occlusions) countCards(occlusions);
    [ctx.doc, ctx.parts] = await Promise.all([get(`/documents/${id}`), BEFORE_PARTS.includes(ctx.status) ? [] : get(`/documents/${id}/parts`)]);
    ctx.status = ctx.doc.status;
    document.querySelector(".doc-head")?.replaceWith(docHead(ctx));
  };

  const panel = el("div", { class: "doc-main" });
  const tab = part != null ? "parts" : tabOf(section);  // a part's preparation: from the parts
  const nav = el("nav", { class: "doc-tabs", "aria-label": "Sections du document" }, TABS.map(([key, label]) => {
    const n = key === "cards" ? total : key === "parts" && parts.length > 1 ? parts.length : null;
    return el("a", { href: `#/doc/${id}${key === "cards" ? "/cards" : key === "settings" ? "/prepare" : `/${key}`}`, class: key === tab ? "active" : "",
      "aria-current": key === tab ? "page" : null }, label, n ? el("span", { class: "count" }, String(n)) : null);
  }));
  const sub = tab === "settings" ? el("nav", { class: "row sub-tabs", "aria-label": "Réglages" }, SETTINGS.map(([key, label]) =>
    el("a", { class: `chip${key === section ? " active-chip" : ""}`, href: `#/doc/${id}/${key}`, "aria-current": key === section ? "page" : null }, label))) : null;
  clear(main,
    el("a", { href: "#/", class: "small" }, "← Vos documents"),
    docHead(ctx), journalBox(id), nav, sub,
    el("div", { class: "doc-layout" }, el("aside", { class: "doc-side" }), panel));
  await renderSection(section, ctx, panel);
  if (!stillHere()) return;
  // the reader works on the layout of the last cut, and waits by itself for the first one
  if (["uploaded", "extracting"].includes(status) && section !== "read") poll(() => documentView(id, asked, part), 2000);
  if (status === "generating" && section !== "read") poll(() => refreshGenerating(ctx, section, panel));  // the reader keeps its page
  else if (section === "parts" && parts.some((p) => p.reading)) poll(() => refreshParts(ctx, panel), 4000);
}

// The head of a document: its name, where its cards go, its progress part by part, and the next thing to do.
function docHead(c) {
  const counts = phaseCounts(c.parts);
  const inPlan = PHASES.reduce((n, [k]) => n + counts[k], 0);
  const meta = [c.doc.pages ? plural(c.doc.pages, "page", "pages") : null, c.total ? plural(c.total, "carte", "cartes") : null].filter(Boolean).join(" · ");
  const stage = stageOf(c.status, c.toSend, c.toExport, c.kept, c.doc);
  return el("header", { class: "doc-head" },
    el("div", { class: "doc-head-main" },
      el("span", { class: "eyebrow doc-stage" }, stage.label),
      titleEditor(c),
      el("div", { class: "row small muted doc-meta" }, meta ? el("span", {}, meta) : null, c.doc.deck ? deckEditor(c) : null),
      c.doc.error ? el("p", { class: "warn small" }, c.doc.error) : null,
      inPlan > 1 || counts.aside ? progressBar(counts) : null),
    nextStep(c));
}

// One thing to do next, the most useful first; a button that does it (or leads to it).
function nextStep(c) {
  const counts = phaseCounts(c.parts);
  const several = c.parts.length > 1;
  const go = (label, hash, primary = true) => el("button", { type: "button", class: primary ? "primary" : "", onclick: () => { location.hash = hash; } }, label);
  const failed = c.parts.reduce((n, p) => n + (p.read_failed?.length || 0), 0);
  let text, detail = null, action = null, bar = null;
  const g = c.gen;
  if (["uploaded", "extracting"].includes(c.status)) text = "Découpage du document en cours…";
  else if (c.status === "error") { text = "Le document n'a pas pu être découpé."; action = go("Voir le détail", `#/doc/${c.id}/advanced`, false); }
  else if (c.status === "generating") {
    text = `Génération en cours : ${Math.round(100 * g.chunks.done / (g.chunks_total || 1))} %`;
    bar = el("progress", { max: g.chunks_total || 1, value: g.chunks.done, "aria-label": "Génération" });
    if (c.counts.to_review) action = go(`Relire ${plural(c.counts.to_review, "carte", "cartes")}`, `#/review/${c.id}`);
  } else if (c.counts.to_review) { text = `Relecture : ${c.total - c.counts.to_review} / ${plural(c.total, "carte", "cartes")}`; action = go(`Relire ${plural(c.counts.to_review, "carte", "cartes")}`, `#/review/${c.id}`); }
  else if (c.doc.texts_to_validate) {
    text = plural(c.doc.texts_to_validate, "texte lu par le modèle à vérifier", "textes lus par le modèle à vérifier");
    const at = toCheck(c.reading);
    action = at ? go("Vérifier", `#/doc/${c.id}/read/${at}`) : el("button", { type: "button", class: "primary", onclick: () => toPreparation(c.id) }, "Vérifier");
  } else if (c.status === "chunked" && !c.doc.chunk_count && c.kept) {  // only figures with hidden labels
    text = plural(c.kept, "carte sur schéma", "cartes sur schéma");
    action = ankiSync() && c.toSend ? sendButton(c, true) : exportButton(c, true);
  } else if (c.status === "chunked" && !c.doc.chunk_count) {
    text = c.doc.ocr_pages ? "Pages scannées : à faire lire par le modèle" : "Aucun texte à générer";
    const unread = c.doc.ocr_pages ? (c.doc.page_info || []).find((x) => x.needs_ocr && !x.excluded && c.reading?.pages?.[x.page_no]?.text == null) : null;
    action = unread ? go("Lire les pages", `#/doc/${c.id}/read/${unread.page_no}`)
      : el("button", { type: "button", class: "primary", onclick: () => toPreparation(c.id) }, "Préparer le texte");
  } else if (several && counts.ready) {
    text = plural(counts.ready, "partie prête à générer", "parties prêtes à générer");
    action = go("Choisir les parties", `#/doc/${c.id}/parts`);
  } else if (c.status === "chunked") { text = "Prêt à générer"; action = go("Générer les cartes", `#/doc/${c.id}/generation`); }
  else if (!several && c.gen.changes && REST.includes(c.status)) { text = "Le texte a changé depuis la génération"; action = go("Mettre à jour", `#/doc/${c.id}/generation`); }
  else if (c.toSend && ankiSync()) { text = plural(c.toSend, "carte relue à envoyer", "cartes relues à envoyer"); action = sendButton(c, true); }
  else if (c.kept && c.toExport && !ankiSync()) { text = plural(c.toExport, "carte à télécharger pour Anki", "cartes à télécharger pour Anki"); action = exportButton(c, true); }
  else if (counts.prepare) { text = plural(counts.prepare, "partie à préparer", "parties à préparer"); action = go("Voir les parties", `#/doc/${c.id}/parts`); }
  else if (c.status === "in_anki") text = "Tout est dans Anki.";
  else text = "Rien à faire pour l'instant.";
  const more = [
    c.doc.reader_page ? el("a", { href: `#/doc/${c.id}/read/${c.doc.reader_page}` }, `Reprendre la lecture p. ${c.doc.reader_page}`) : null,
    c.parts.length === 1 && !c.doc.auto_parts && !c.total && c.doc.pages >= 4 && !BEFORE_PARTS.includes(c.status)
      ? el("a", { href: `#/doc/${c.id}/parts` }, "Découper en parties") : null,
    failed ? el("a", { class: "warn", href: `#/doc/${c.id}/prepare`, onclick: () => { failuresOpen = true; } }, plural(failed, "lecture en échec", "lectures en échec")) : null,
    // not while cards are reviewed: the head would grow under the reviewer's hand
    c.kept && !c.counts.to_review && !action?.querySelector?.("button") && !(action?.textContent || "").startsWith("Télécharger")
      ? el("button", { type: "button", class: "link small", onclick: async () => {
        try { const h = await download(`/documents/${c.id}/apkg`); toast(`Fichier de ${plural(Number(h.get("X-Card-Count")), "carte", "cartes")} prêt : ouvrez-le avec Anki pour l'importer.`); }
        catch (e) { toast(e.message, "error"); }
      } }, "Télécharger pour Anki (.apkg)") : null,
  ].filter(Boolean);
  return el("section", { class: "next-step", "aria-label": "Prochaine étape" },
    el("span", { class: "eyebrow" }, "Prochaine étape"),
    el("strong", { class: "next-text" }, text), detail ? el("p", { class: "small muted" }, detail) : null, bar, action,
    more.length ? el("div", { class: "row small next-more" }, ...more) : null);
}

// The displayed name, editable in place (the PDF file name stays as it is).
function titleEditor(c) {
  const show = () => el("div", { class: "row title-row" }, el("h1", { class: "doc-title" }, c.title),
    el("button", { type: "button", class: "link small", "aria-label": "Renommer le document", onclick: () => wrap.replaceChildren(form()) }, "Renommer"));
  const form = () => {
    const input = el("input", { id: "doc-title", value: c.title, maxlength: 200, "aria-label": "Nom du document" });
    const f = el("form", { class: "row" }, input,
      el("button", { type: "submit", class: "small primary" }, "Enregistrer"),
      el("button", { type: "button", class: "small quiet", onclick: () => wrap.replaceChildren(show()) }, "Annuler"));
    f.addEventListener("submit", async (e) => {
      e.preventDefault();
      try { await patch(`/documents/${c.id}`, { title: input.value }); toast("Document renommé."); route(); }
      catch (err) { toast(err.message, "error"); }
    });
    f.addEventListener("keydown", (e) => { if (e.key === "Escape") wrap.replaceChildren(show()); });
    setTimeout(() => { input.focus(); input.select(); });
    return f;
  };
  const wrap = el("div", {}, show());
  return wrap;
}

const DECK_HINT = "Un paquet existant ou un nouveau ; « :: » pour un sous-paquet, ex. Cours::Chapitre 1.";

// Suggestions for a deck field (list="deck-names"): the collection's decks, and those of the other documents.
async function deckNames() {
  const [decks, docs] = await Promise.all([get("/anki/decks").catch(() => []), get("/documents").catch(() => [])]);
  const names = new Set([...decks.map((d) => d.name), ...docs.map((d) => d.deck).filter(Boolean)]);
  return el("datalist", { id: "deck-names" }, [...names].sort((a, b) => a.localeCompare(b)).map((n) => el("option", { value: n })));
}

// Where the cards go in Anki: can change at any time, for the cards that are not there yet.
function deckEditor(c) {
  const gone = c.figures.inAnki || c.review.drafts.filter((d) => d.anki_state !== "none" || d.exported_at).length;
  const show = () => el("p", { class: "small deck-line" }, "Paquet : ", el("strong", {}, c.doc.deck), " ",
    el("button", { type: "button", class: "link small", "aria-label": "Changer le paquet Anki",
      onclick: async () => wrap.replaceChildren(form(await deckNames())) }, "Changer"));
  const form = (names) => {
    const input = el("input", { id: "doc-deck", value: c.doc.deck, maxlength: 300, list: "deck-names", autocomplete: "off", "aria-label": "Paquet Anki" });
    const f = el("form", { class: "stack-tight" }, input, names, el("p", { class: "tiny muted" }, DECK_HINT),
      gone ? el("p", { class: "tiny muted" }, "Les cartes déjà dans Anki ne sont pas déplacées : faites-le dans Anki.") : null,
      el("div", { class: "row" }, el("button", { type: "submit", class: "small primary" }, "Enregistrer"),
        el("button", { type: "button", class: "small quiet", onclick: () => wrap.replaceChildren(show()) }, "Annuler")));
    f.addEventListener("submit", async (e) => {
      e.preventDefault();
      try { const d = await patch(`/documents/${c.id}`, { deck: input.value }); toast(`Paquet : ${d.deck}`); route(); }
      catch (err) { toast(err.message, "error"); }
    });
    f.addEventListener("keydown", (e) => { if (e.key === "Escape") wrap.replaceChildren(show()); });
    setTimeout(() => { input.focus(); input.select(); });
    return f;
  };
  const wrap = el("div", {}, show());
  return wrap;
}

// The kept cards as a file for Anki (no sync server needed). Importing it again adds no duplicate.
function exportButton(c, primary) {
  const again = c.toExport && c.toExport < c.kept ? el("p", { class: "tiny muted" },
    `${plural(c.toExport, "carte nouvelle ou modifiée", "cartes nouvelles ou modifiées")} depuis le dernier fichier.`) : null;
  const button = el("button", { type: "button", class: primary ? "primary" : "", onclick: async () => {
    button.disabled = true;
    try {
      const headers = await download(`/documents/${c.id}/apkg`);
      toast(`Fichier de ${plural(Number(headers.get("X-Card-Count")), "carte", "cartes")} prêt : ouvrez-le avec Anki pour l'importer.`);
    } catch (e) { toast(e.message, "error"); }
    route();
  } }, "Télécharger pour Anki (.apkg)");
  return el("div", { class: "stack-tight" }, button, again);
}

function sendButton(c, primary) {
  const button = el("button", { type: "button", class: primary ? "primary" : "", onclick: async () => {
    button.disabled = true;
    try {
      const r = await post(`/documents/${c.id}/send-to-anki`);
      const parts = [`${plural(r.added, "carte ajoutée", "cartes ajoutées")} à Anki`];
      if (r.already_present) parts.push(`${r.already_present} déjà présente(s)`);
      toast(parts.join(", ") + ".");
      for (const e of r.errors) toast(`${e.draft_id ? `Carte ${e.draft_id}` : "Schéma"} : ${e.reason}`, "error");
      if (r.second_sync_error) toast(`Ajoutées localement ; la synchro reprendra plus tard (${r.second_sync_error}).`, "error");
    } catch (e) { toast(e.message, "error"); }
    route();
  } }, `Envoyer ${plural(c.toSend, "carte", "cartes")} vers Anki`);
  return button;
}

async function renderSection(section, c, panel) {
  if (section === "parts") return clear(panel, await partsSection(c));
  if (section === "generation") return clear(panel, await generationSection(c));
  if (section === "document") return clear(panel, await documentSection(c));
  if (section === "text") return clear(panel, await textSection(c));
  if (section === "prepare") return clear(panel, await prepareSection(c));
  if (section === "read") return clear(panel, await readerSection(c));
  if (section === "advanced") return clear(panel, advancedSection(c));
  return clear(panel, cardsSection(c));
}

// Cards: filters, a grid of small cards, and a selection for bulk decisions.
const FILTERS = [
  ["to_review", "À relire", (d) => d.status === "to_review"],
  ["kept", "Gardées", (d) => ["accepted", "edited"].includes(d.status)],
  ["rejected", "Rejetées", (d) => d.status === "rejected"],
  ["anki", "Dans Anki", (d) => d.anki_state === "synced"],
  ["similar", "Doublons possibles", maybeDuplicate],
  ["all", "Toutes", () => true],
];
// Settled once this card is rejected, or reviewed and only close to rejected ones.
function maybeDuplicate(d) {
  return d.status !== "rejected" && (d.similar || []).some((s) => d.status === "to_review" || s.state !== "rejected");
}
let cardFilter = "to_review";

// The parts of the document: reviewed, and generated again, one by one.
function partsPanel(c) {
  if (!c.parts.length || (c.parts.length === 1 && !REST.includes(c.status))) return null;
  const profiles = get("/profiles").catch(() => []);
  const row = (p) => {
    const total = Object.values(p.cards).reduce((a, b) => a + b, 0);
    const waiting = p.cards.to_review || 0;
    const box = el("div", { class: "part-row" });
    const show = () => clear(box,
      el("div", { class: "part-name" }, el("strong", {}, p.name),
        el("span", { class: "small muted" }, ` · p. ${p.pages[0]}${p.pages[1] !== p.pages[0] ? `–${p.pages[1]}` : ""}`)),
      el("span", { class: "small" }, total ? `${total - waiting} / ${plural(total, "carte relue", "cartes relues")}` : "aucune carte"),
      p.busy ? el("span", { class: "tag" }, "génération en cours") : null,
      p.failed ? el("span", { class: "tag warn-tag" }, plural(p.failed, "morceau en échec", "morceaux en échec")) : null,
      el("span", { class: "spacer" }),
      waiting ? el("button", { type: "button", class: "small primary", onclick: () => { location.hash = `#/review/${c.id}/part/${p.no}`; } }, `Relire ${waiting}`) : null,
      REST.includes(c.status) ? el("button", { type: "button", class: "small", onclick: () => ask() }, "Régénérer") : null);
    const ask = async () => {
      const list = await profiles;
      const pick = el("select", { id: `regen-profile-${p.no}`, "aria-label": "Profil" },
        list.map((x) => el("option", { value: x.id, selected: x.id === c.doc.profile_id }, x.name)));
      const kept = total - waiting;
      const go = el("button", { type: "button", class: "small primary", onclick: async () => {
        go.disabled = true;
        try {
          const r = await post(`/documents/${c.id}/parts/${p.no}/regenerate`, { replace: p.replace, profile_id: Number(pick.value) });
          toast(`Génération lancée : ${plural(r.jobs, "morceau", "morceaux")}.`);
          location.hash = `#/doc/${c.id}/generation`;
        } catch (e) { toast(e.message, "error"); go.disabled = false; }
      } }, p.replace ? `Régénérer et remplacer ${plural(p.replace, "carte", "cartes")}` : "Régénérer");
      clear(box, el("div", { class: "stack-tight grow" },
        el("strong", {}, `Régénérer « ${p.name} »`),
        el("p", { class: "small" }, [
          p.replace ? `${plural(p.replace, "carte pas encore relue sera supprimée", "cartes pas encore relues seront supprimées")}.` : null,
          kept ? `${plural(kept, "carte déjà relue reste", "cartes déjà relues restent")} ; une nouvelle carte trop proche sera signalée comme doublon possible.` : null,
          `${plural(p.chunks, "morceau", "morceaux")} à envoyer au modèle.`].filter(Boolean).join(" ")),
        el("div", { class: "row small" }, el("label", { for: `regen-profile-${p.no}` }, "Profil"), pick),
        el("div", { class: "row" }, go, el("button", { type: "button", class: "small quiet", onclick: show }, "Annuler"))));
      go.focus();
    };
    show();
    return box;
  };
  const inAnki = c.review.drafts.some((d) => d.anki_state !== "none" || d.exported_at);
  const subdecks = c.doc.deck ? el("label", { class: "row small check" },
    el("input", { type: "checkbox", id: "subdecks", checked: c.doc.subdecks, onchange: async (e) => {
      try { await patch(`/documents/${c.id}`, { subdecks: e.target.checked }); route(); }
      catch (err) { toast(err.message, "error"); e.target.checked = !e.target.checked; }
    } }), `Un sous-paquet Anki par partie (${c.doc.deck}::${c.parts[0].name}…)`,
    inAnki ? el("span", { class: "muted" }, " — les cartes déjà envoyées ou exportées ne bougent pas") : null) : null;
  return el("div", { class: "panel stack-tight", id: "parts-panel" }, el("h3", {}, c.parts.length > 1 ? `${c.parts.length} parties` : "Partie"),
    ...c.parts.map(row), subdecks,
    el("p", { class: "tiny muted" }, "Les parties suivent les grands titres ; corrigez-les dans la préparation, outil « Parties »."));
}

// The parts, each prepared, generated and reviewed on its own (app/parts.py): a fiche per part, its state and next step.
const PART_STATE = {
  generating: ["Génération en cours", "stage-running"], failed: ["En échec", "stage-error"], prepare: ["À préparer", ""],
  ready: ["Prête à générer", ""], changed: ["Texte modifié", "stage-review"], review: ["À relire", "stage-review"],
  send: ["Relue, à envoyer", "stage-ready"], anki: ["Dans Anki", "stage-anki"], done: ["Relue", "stage-anki"], empty: ["Sans texte", ""],
  aside: ["Hors plan", ""],
};
const pagesOf = (p) => `p. ${p.pages[0]}${p.pages[1] !== p.pages[0] ? `–${p.pages[1]}` : ""}`;

// The parts as a table of contents: a line each, its state and one action; several chosen at once for one action.
const PART_FILTERS = [
  ["all", "Toutes", () => true],
  ["todo", "À faire", (p) => ["prepare", "ready", "changed", "failed"].includes(p.state)],
  ["review", "À relire", (p) => p.state === "review"],
  ["done", "Terminées", (p) => ["send", "done", "anki"].includes(p.state)],
];
let partFilter = "all";
const partsChosen = { doc: null, nos: new Set() };  // kept while the view is drawn again (a part being read, generated)

async function partsSection(c) {
  const profiles = await get("/profiles").catch(() => []);
  const parts = c.parts;
  if (partsChosen.doc !== c.id) { partsChosen.doc = c.id; partsChosen.nos = new Set(); }
  const chosen = partsChosen.nos;
  for (const no of [...chosen]) if (!parts.some((p) => p.no === no)) chosen.delete(no);
  const aside = parts.filter((p) => p.state === "aside");
  const inPlan = parts.filter((p) => p.state !== "aside");
  const adding = el("div", { class: "part-add", hidden: true });
  const head = el("div", { class: "row parts-head" }, el("h2", {}, "Parties"),
    el("span", { class: "spacer" }),
    c.doc.purged_at ? null : el("button", { type: "button", class: "small", id: "plan-parts", onclick: () => { planForm(c, adding); } }, "Plan des parties"),
    c.doc.purged_at ? null : el("button", { type: "button", class: "small", id: "add-part", onclick: () => { addPartForm(c, adding); } }, "+ Ajouter une partie"));
  if (!PART_FILTERS.some(([k, , f]) => k === partFilter && inPlan.some(f))) partFilter = "all";
  const chips = el("div", { class: "row", role: "group", "aria-label": "Filtrer les parties" },
    PART_FILTERS.filter(([k, , f]) => k === "all" || inPlan.some(f)).map(([k, label, f]) => el("button", { type: "button", class: "chip",
      "aria-pressed": String(k === partFilter), onclick: () => { partFilter = k; route(); } }, `${label} ${inPlan.filter(f).length}`)));
  const shown = inPlan.filter(PART_FILTERS.find(([k]) => k === partFilter)[2]);
  const bar = el("div", { class: "bulk-bar parts-bar", hidden: true });
  const extra = el("div", { class: "part-add", hidden: true });  // the form of the chosen parts
  const updateBar = () => {
    const list = parts.filter((p) => chosen.has(p.no));
    bar.hidden = !list.length;
    for (const box of document.querySelectorAll(".part-line input.part-pick")) box.checked = chosen.has(Number(box.dataset.no));
    if (!list.length) return;
    const toGenerate = list.filter((p) => ["ready", "changed", "aside"].includes(p.state));
    const canAside = list.filter((p) => !p.aside && !p.busy && !Object.values(p.cards).some(Boolean));
    const canPlan = list.filter((p) => p.aside && !p.busy);
    const flag = (label, which, value) => el("button", { type: "button", class: "small", onclick: async (e) => {
      e.target.disabled = true;
      try { await setPartsFlag(c, which, "aside", value); chosen.clear(); toast("Plan modifié : redécoupage en cours."); route(); }
      catch (err) { toast(err.message, "error"); e.target.disabled = false; }
    } }, label);
    clear(bar, el("span", { class: "small" }, plural(list.length, "partie choisie", "parties choisies")), el("span", { class: "spacer" }),
      toGenerate.length ? el("button", { type: "button", class: "small", onclick: () => generateManyForm(c, toGenerate, profiles, extra) },
        `Générer ${toGenerate.length === list.length ? "" : `(${toGenerate.length})`}`.trim()) : null,
      c.doc.purged_at || !canAside.length ? null : flag("Mettre hors plan", canAside, true),
      c.doc.purged_at || !canPlan.length ? null : flag("Mettre dans le plan", canPlan, false),
      el("button", { type: "button", class: "small", onclick: () => { chosen.clear(); updateBar(); extra.hidden = true; } }, "Annuler"));
  };
  const pick = (p, on) => { if (on) chosen.add(p.no); else chosen.delete(p.no); updateBar(); };
  const ready = inPlan.filter((p) => p.state === "ready");
  const quick = ready.length > 1 ? el("button", { type: "button", class: "link small", onclick: () => { for (const p of ready) chosen.add(p.no); updateBar(); } },
    `Choisir les ${ready.length} prêtes`) : null;
  const index = new Map(parts.map((p, i) => [p.no, i + 1]));
  const list = el("div", { class: "part-list", role: "list", "aria-label": "Parties dans le plan" },
    shown.length ? shown.map((p) => partLine(c, p, profiles, index.get(p.no), pick)) : el("p", { class: "muted small empty-line" }, "Aucune partie."));
  const asideBox = aside.length ? el("details", { class: "aside-parts" },
    el("summary", {}, `${plural(aside.length, "partie hors plan", "parties hors plan")} · ${plural(aside.reduce((n, p) => n + p.pages[1] - p.pages[0] + 1, 0), "page", "pages")}`),
    el("p", { class: "tiny muted" }, "Pas générées, sauf si vous le demandez."),
    el("div", { class: "part-list", role: "list", "aria-label": "Parties hors plan" }, aside.map((p) => partLine(c, p, profiles, index.get(p.no), pick)))) : null;
  const strict = c.doc.strict_parts ? null : el("div", { class: "panel stack-tight", id: "strict-panel" },
    el("strong", {}, "Traiter les parties séparément"),
    el("p", { class: "small" }, "Ce document date d'avant les parties indépendantes : un passage peut encore chevaucher deux parties, et une génération verrouille tout le document. "
      + "Une fois les parties séparées, vous générez une partie pendant que vous en préparez une autre. Les passages à cheval sur deux parties seront redécoupés : leurs cartes pas encore relues seront régénérées à la mise à jour de la partie, les cartes relues restent."),
    el("div", {}, el("button", { type: "button", onclick: async (e) => {
      e.target.disabled = true;
      try {
        const layout = await get(`/documents/${c.id}/layout`);
        await api("PUT", `/documents/${c.id}/preparation`, { ...layout.rules, strict_parts: true });
        toast("Parties séparées : redécoupage en cours.");
        route();
      } catch (err) { toast(err.message, "error"); e.target.disabled = false; }
    } }, "Séparer les parties")));
  const inAnkiAlready = c.review.drafts.some((d) => d.anki_state !== "none" || d.exported_at);
  const subdecks = c.doc.deck ? el("label", { class: "row small check" },
    el("input", { type: "checkbox", id: "subdecks", checked: c.doc.subdecks, onchange: async (e) => {
      try { await patch(`/documents/${c.id}`, { subdecks: e.target.checked }); route(); }
      catch (err) { toast(err.message, "error"); e.target.checked = !e.target.checked; }
    } }), `Un sous-paquet Anki par partie (${c.doc.deck}::${parts[0].name}…)`,
    inAnkiAlready ? el("span", { class: "muted" }, " — les cartes déjà envoyées ou exportées ne bougent pas") : null) : null;
  setTimeout(updateBar);
  const pickFromLine = (p) => { if (chosen.has(p.no)) chosen.delete(p.no); else chosen.add(p.no); updateBar(); };
  const tl = c.doc.pages > 1 ? timeline(c, pickFromLine) : null;
  return [head, adding, strict, partsSource(c, adding, tl), tl,
    el("div", { class: "row" }, chips, el("span", { class: "spacer" }), quick), extra, list, asideBox, subdecks, bar,
    el("p", { class: "tiny muted" }, "Les parties suivent les grands titres, ou le plan que vous écrivez (« Plan des parties » : de telle page à telle page, tel sujet). "
      + "Cochez des parties pour les générer ou les mettre hors plan ensemble. Pendant qu'une partie est générée, seules ses pages sont verrouillées.")];
}

async function refreshParts(c, panel, again = true) {
  if (!panel.isConnected || panel.querySelector(".part-form")) { if (again) poll(() => refreshParts(c, panel), 4000); return; }
  c.parts = await get(`/documents/${c.id}/parts`);
  if (!panel.isConnected) return;
  const view = await partsSection(c);
  if (!panel.isConnected) return;
  clear(panel, view);
  document.querySelector(".doc-head")?.replaceWith(docHead(c));
  if (again && c.parts.some((p) => p.reading)) poll(() => refreshParts(c, panel), 4000);
}

// The parts and their pages: an overview of the whole document (a segment per part, a frame where the strip below is),
// and a strip of page thumbnails grouped by part. A border between two parts is dragged to another page; "Couper" and a
// click on a page start a new part there; a part's name goes to its line in the list (Shift: chooses it).
const pageImage = (c, page, w) => `/api/documents/${c.id}/pages/${page}/image?w=${w}&f=jpg`;

// The first page (from `from`, in [from, to]) whose text read by the model, or a zone's, waits to be checked.
function toCheck(reading, from = 1, to = Infinity) {
  const pages = [...Object.entries(reading?.pages || {}).filter(([, e]) => e.text != null && !e.validated).map(([k]) => Number(k)),
    ...(reading?.zones || []).filter((z) => z.text != null && !z.validated).map((z) => z.page)].filter((k) => k >= from && k <= to);
  return pages.length ? Math.min(...pages) : null;
}

function timeline(c, pick) {
  const n = c.doc.pages;
  const parts = c.parts.filter((p) => p.pages[0] >= 1);
  const editable = !c.doc.purged_at;
  let cutting = false;
  // the pages shown in each part: a page shared by two parts (the next one starts inside it) shows in the first one
  const shared = (p) => parts.some((q) => q !== p && q.pages[1] === p.pages[0]);
  const shownFrom = (p) => p.pages[0] + (shared(p) ? 1 : 0);
  const at = (x) => (x - 1) / n * 100;
  const place = (node, left, width) => { node.style.left = `${left}%`; if (width != null) node.style.width = `${width}%`; };
  const row = (no) => document.querySelector(`.part-line[data-part="${no}"]`);
  const busyAt = (p) => !!p && (p.busy || p.state === "generating");
  const goLine = (p, e) => {
    if (e?.shiftKey) return pick(p);
    const line = row(p.no);
    if (!line) return;
    line.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    line.classList.remove("flash"); void line.offsetWidth; line.classList.add("flash");
  };
  const highlight = (p, on) => { row(p.no)?.classList.toggle("hl", on); };

  // the overview: the whole document, and the frame of the strip
  const overview = el("div", { class: "tl-track", "aria-hidden": "true" });
  for (const p of parts) {
    const seg = el("div", { class: `tl-seg phase-${PHASE_OF[p.state] || "none"}${p.aside ? " aside" : ""}`, "data-part": p.no });
    place(seg, at(p.pages[0] + (shared(p) ? 0.5 : 0)), (p.pages[1] - p.pages[0] + 1 - (shared(p) ? 0.5 : 0)) / n * 100);
    overview.append(seg);
  }
  const frame = el("div", { class: "tl-frame" });
  overview.append(frame);

  // the strip: a group per part, its name, its pages
  const strip = el("div", { class: "tl-strip", tabindex: "-1" });
  const inner = el("div", { class: "tl-strip-inner" });
  strip.append(inner);
  const cells = new Map();  // page → its thumbnail
  const groups = [];
  for (const p of parts) {
    const phase = PHASE_OF[p.state] || "none";
    const pagesBox = el("div", { class: "tl-pages" });
    for (let k = shownFrom(p); k <= p.pages[1]; k++) {
      const cell = el("button", { type: "button", class: "tl-page", "data-page": k, "aria-label": `Page ${k} — ${p.name}`, onclick: (e) => onPage(p, k, e) },
        el("img", { src: pageImage(c, k, 160), alt: "", loading: "lazy", decoding: "async" }), el("span", {}, String(k)));
      cells.set(k, cell);
      pagesBox.append(cell);
    }
    const group = el("div", { class: `tl-group phase-${phase}${p.aside ? " aside" : ""}`, "data-part": p.no },
      el("button", { type: "button", class: "tl-name", title: `${p.name} · ${pagesOf(p)}`, onclick: (e) => goLine(p, e) },
        el("span", {}, p.name), el("span", { class: "muted" }, ` ${pagesOf(p)}`)),
      pagesBox);
    group.addEventListener("mouseenter", () => highlight(p, true));
    group.addEventListener("mouseleave", () => highlight(p, false));
    groups.push(group);
    inner.append(group);
  }

  // a click on a page: in "Couper", a new part from its top; else the reader, there
  async function onPage(p, page, e) {
    if (!cutting) {
      if (e.shiftKey) return pick(p);
      location.hash = `#/doc/${c.id}/read/${page}`;
      return;
    }
    if (busyAt(p)) return toast("Cette partie est en cours de génération.", "error");
    if (page === p.pages[0] && !shared(p)) return toast(`Une partie commence déjà en haut de la page ${page}.`, "error");
    const name = prompt(`Nom de la partie qui commence à la page ${page} (et de son sous-paquet) :`, "");
    if (name === null) return;
    try { await cutAt(c, page, name.trim()); toast("Partie ajoutée : redécoupage en cours."); route(); }
    catch (err) { toast(err.message, "error"); }
  }

  // the borders: a handle before each group but the first
  const marker = el("div", { class: "tl-marker", hidden: true, "aria-hidden": "true" });
  inner.append(marker);
  const nearestBorder = (clientX, min, max) => {  // the page whose left edge is nearest the pointer
    let best = min, dist = Infinity;
    for (let k = min; k <= max; k++) {
      const cell = cells.get(k);
      if (!cell) continue;
      const d = Math.abs(cell.getBoundingClientRect().left - clientX);
      if (d < dist) { dist = d; best = k; }
    }
    return best;
  };
  parts.forEach((p, i) => {
    if (!i) return;
    const prev = parts[i - 1], next = parts[i + 1];
    const min = shownFrom(prev) + (shared(prev) ? 0 : 1) - (shared(prev) ? 0 : 0);
    const lo = Math.max(prev.pages[0] + 1, min);
    const hi = next ? next.pages[0] - (shared(next) ? 0 : 1) : n;
    const locked = !editable || busyAt(p) || busyAt(prev);
    const from = shownFrom(p);
    const handle = el("div", { class: `tl-border${locked ? " locked" : ""}`, role: locked ? null : "slider", tabindex: locked ? -1 : 0,
      "aria-label": `Début de « ${p.name} »`, "aria-valuemin": lo, "aria-valuemax": hi, "aria-valuenow": from, "aria-valuetext": `page ${from}`,
      title: locked ? (editable ? "Partie en cours de génération" : "") : `Début de « ${p.name} » : glissez pour le déplacer` });
    groups[i].before(handle);
    if (locked) return;
    let target = from, dragging = false;
    const show = () => {
      const cell = cells.get(target);
      marker.hidden = !cell;
      if (cell) marker.style.left = `${cell.offsetLeft + cell.parentElement.offsetLeft + cell.closest(".tl-group").offsetLeft - 5}px`;
      handle.setAttribute("aria-valuenow", target);
      handle.setAttribute("aria-valuetext", `page ${target}`);
      for (const [k, cell2] of cells) cell2.classList.toggle("moving", target < from ? k >= target && k < from : k >= from && k < target);
      clear(note, el("strong", {}, `« ${p.name} » commencera à la page ${target}`), ` · « ${prev.name} » : ${pagesName(prev.pages[0], target - 1)}`);
      note.hidden = target === from;
    };
    const reset = () => { target = from; show(); marker.hidden = true; note.hidden = true; };
    const apply = async () => {
      dragging = false;
      handle.classList.remove("dragging");
      if (target === from) return reset();
      const cards = [p, prev].reduce((k, q) => k + Object.values(q.cards).reduce((a, b) => a + b, 0), 0);
      if (cards && !confirm(`« ${p.name} » commencera à la page ${target}. Les cartes pas encore relues des passages qui changent de partie seront régénérées à la mise à jour. Continuer ?`)) return reset();
      try { await moveStart(c, p, target); toast("Partie déplacée : redécoupage en cours."); route(); }
      catch (err) { toast(err.message, "error"); route(); }
    };
    const follow = (clientX) => {
      const r = strip.getBoundingClientRect();  // near an edge: the strip scrolls along
      if (clientX < r.left + 40) strip.scrollLeft -= 14;
      else if (clientX > r.right - 40) strip.scrollLeft += 14;
      target = nearestBorder(clientX, lo, hi);
      show();
    };
    handle.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      dragging = true;
      handle.classList.add("dragging");
      handle.setPointerCapture(e.pointerId);
      follow(e.clientX);
    });
    handle.addEventListener("pointermove", (e) => { if (dragging) follow(e.clientX); });
    handle.addEventListener("pointerup", () => { if (dragging) apply(); });
    handle.addEventListener("pointercancel", () => { dragging = false; handle.classList.remove("dragging"); reset(); });
    handle.addEventListener("keydown", (e) => {
      const step = { ArrowLeft: -1, ArrowRight: 1, PageDown: -10, PageUp: 10 }[e.key];
      if (step) {
        e.preventDefault();
        target = Math.min(hi, Math.max(lo, target + step));
        show();
        cells.get(target)?.scrollIntoView({ block: "nearest", inline: "nearest" });
      } else if (e.key === "Enter") { e.preventDefault(); apply(); }
      else if (e.key === "Escape") reset();
    });
  });

  // the frame follows the strip; the overview moves the strip (a click, or dragged)
  const visible = () => {
    const r = strip.getBoundingClientRect();
    let first = null, last = null;
    for (const [k, cell] of cells) {
      const b = cell.getBoundingClientRect();
      if (b.right > r.left && b.left < r.right) { if (first == null) first = k; last = k; }
    }
    return [first ?? 1, last ?? n];
  };
  const drawFrame = () => {
    const [a, b] = visible();
    place(frame, at(a), (b - a + 1) / n * 100);
  };
  let frameTick = 0;
  strip.addEventListener("scroll", () => { if (!frameTick) frameTick = requestAnimationFrame(() => { frameTick = 0; drawFrame(); }); }, { passive: true });
  const goPage = (page) => {
    let k = page;
    while (k > 1 && !cells.has(k)) k -= 1;
    const cell = cells.get(k);
    if (!cell) return;
    const r = strip.getBoundingClientRect(), b = cell.getBoundingClientRect();
    strip.scrollLeft += b.left + b.width / 2 - (r.left + r.width / 2);
  };
  const pageAt = (clientX) => {
    const r = overview.getBoundingClientRect();
    return Math.min(n, Math.max(1, Math.floor((clientX - r.left) / r.width * n) + 1));
  };
  let panning = false;
  overview.addEventListener("pointerdown", (e) => { panning = true; overview.setPointerCapture(e.pointerId); goPage(pageAt(e.clientX)); });
  overview.addEventListener("pointermove", (e) => { if (panning) goPage(pageAt(e.clientX)); });
  overview.addEventListener("pointerup", () => { panning = false; });

  const note = el("p", { class: "small tl-note", hidden: true, role: "status" });
  const cut = editable ? el("button", { type: "button", class: "small chip", id: "tl-cut", "aria-pressed": "false", onclick: () => {
    cutting = !cutting;
    cut.setAttribute("aria-pressed", String(cutting));
    box.classList.toggle("cutting", cutting);
    clear(note, cutting ? "Cliquez la page où commence la nouvelle partie." : "");
    note.hidden = !cutting;
  } }, "✂ Couper") : null;
  const box = el("section", { class: "timeline", "aria-label": "Frise des parties" },
    el("div", { class: "row tl-bar" }, el("strong", { class: "small" }, "Frise"),
      el("span", { class: "tiny muted" }, editable
        ? "Une page ouvre la liseuse ; glissez une frontière entre deux parties pour la déplacer ; « Couper » pour en créer une."
        : "Une page ouvre la liseuse."),
      el("span", { class: "spacer" }), cut),
    overview, strip, note);
  setTimeout(drawFrame);
  return box;
}

// The pages of one part, larger, under its line: a click opens the reader there; "✂" starts a new part at a page.
const PAGES_SHOWN = 24;
const partsOpen = { doc: null, nos: new Set() };

function partPages(c, p, box, limit = PAGES_SHOWN) {
  const info = new Map((c.doc.page_info || []).map((x) => [x.page_no, x]));
  const read = c.reading?.pages || {};
  const shared = c.parts.some((q) => q !== p && q.pages[1] === p.pages[0]);
  const from = p.pages[0], to = p.pages[1];
  const pages = [];
  for (let k = from; k <= to && pages.length < limit; k++) pages.push(k);
  const mark = (k) => {
    const pg = info.get(k), r = read[k];
    if (pg?.excluded) return ["exclue", "muted-tag"];
    if (r?.job === "failed") return ["lecture en échec", "warn-tag"];
    if (r?.job === "waiting" || r?.job === "running") return ["en lecture", ""];
    if (r?.text != null) return r.validated ? ["lue", "ok-tag"] : ["lue, à vérifier", "warn-tag"];
    if (pg?.needs_ocr) return ["à lire", ""];
    return null;
  };
  clear(box, el("div", { class: "pp-grid" }, pages.map((k) => {
    const m = mark(k);
    const first = k === from && !shared;
    return el("figure", { class: "pp-page" },
      el("a", { href: `#/doc/${c.id}/read/${k}`, "aria-label": `Lire la page ${k}` },
        el("img", { src: pageImage(c, k, 320), alt: "", loading: "lazy", decoding: "async" })),
      el("figcaption", { class: "row small" }, el("span", {}, `p. ${k}`), m ? el("span", { class: `tag ${m[1]}` }, m[0]) : null,
        el("span", { class: "spacer" }),
        first || c.doc.purged_at || p.busy ? null : el("button", { type: "button", class: "link small pp-cut", title: `Nouvelle partie à partir de la page ${k}`,
          "aria-label": `Nouvelle partie à partir de la page ${k}`, onclick: async () => {
            const name = prompt(`Nom de la partie qui commence à la page ${k} (et de son sous-paquet) :`, "");
            if (name === null) return;
            try { await cutAt(c, k, name.trim()); toast("Partie ajoutée : redécoupage en cours."); route(); }
            catch (err) { toast(err.message, "error"); }
          } }, "✂")));
  })), to - from + 1 > pages.length ? el("button", { type: "button", class: "small", onclick: () => partPages(c, p, box, limit + PAGES_SHOWN * 2) },
    `Voir les ${Math.min(PAGES_SHOWN * 2, to - from + 1 - pages.length)} pages suivantes (${to - from + 1 - pages.length} restantes)`) : null);
}

// How the document is cut in parts: the user's choice (a new document is one part). At its level-1 headings, by a plan
// written, or by hand on the timeline; the headings' cutting can be stopped.
function partsSource(c, adding, tl) {
  if (c.doc.purged_at) return null;
  const several = c.parts.length > 1;
  const setAuto = async (value, button) => {
    const cards = c.parts.some((p) => Object.values(p.cards).some(Boolean));
    if (cards && !confirm(value ? "Les grands titres vont créer des parties. Les cartes pas encore relues des passages qui changent de partie seront régénérées à la mise à jour. Continuer ?"
      : "Les grands titres ne créeront plus de parties (vos coupures restent). Les cartes pas encore relues des passages qui changent de partie seront régénérées à la mise à jour. Continuer ?")) return;
    button.disabled = true;
    try {
      const layout = await get(`/documents/${c.id}/layout`);
      await api("PUT", `/documents/${c.id}/preparation`, { ...layout.rules, auto_parts: value });
      toast(value ? "Découpage aux grands titres : redécoupage en cours." : "Les grands titres ne coupent plus : redécoupage en cours.");
      route();
    } catch (err) { toast(err.message, "error"); button.disabled = false; }
  };
  const byHeadings = (label) => { const b = el("button", { type: "button", class: "small", id: "auto-parts-on", onclick: () => setAuto(true, b) }, label); return b; };
  const plan = el("button", { type: "button", class: "small", onclick: () => planForm(c, adding) }, "Écrire le plan");
  const byHand = tl ? el("button", { type: "button", class: "small", onclick: () => {
    tl.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    const cut = tl.querySelector("#tl-cut");
    if (cut?.getAttribute("aria-pressed") === "false") cut.click();
  } }, "Couper sur la frise") : null;
  if (!several && !c.doc.auto_parts) {
    return el("section", { class: "panel stack-tight parts-source", "aria-label": "Découper le document" },
      el("strong", {}, "Tout le document forme une seule partie."),
      el("p", { class: "small muted" }, "Découpez-le si vous voulez générer, relire et envoyer ses chapitres séparément (un sous-paquet Anki chacun, si vous le souhaitez)."),
      el("div", { class: "row" }, byHeadings("Depuis les grands titres"), plan, byHand));
  }
  if (c.doc.auto_parts) {
    const stop = el("button", { type: "button", class: "link small", id: "auto-parts-off", onclick: () => setAuto(false, stop) }, "Ne plus couper aux grands titres");
    return el("p", { class: "small muted parts-source-line" }, several ? "Les grands titres du document créent des parties. " : "Aucun grand titre n'a créé de partie. ", stop);
  }
  return el("p", { class: "small muted parts-source-line" }, "Parties découpées à la main. ",
    byHeadings("Couper aussi aux grands titres"));
}

// A new part at the top of a page (the part that holds it is cut in two).
async function cutAt(c, page, name) {
  const layout = await get(`/documents/${c.id}/layout`);
  const y = layout.pages[page - 1]?.read ? 10 : 0;
  await api("PUT", `/documents/${c.id}/preparation`, { ...layout.rules, cuts: [...(layout.rules.cuts || []), { page, y, cut: true, name }] });
}

// A part made to start at the top of another page: the user's cut moved; a heading's part, stopped at its heading and
// started at the page (with its name and flags).
async function moveStart(c, p, page) {
  const layout = await get(`/documents/${c.id}/layout`);
  const cuts = (layout.rules.cuts || []).map((x) => ({ ...x }));
  const start = layout.pages.flatMap((q) => q.parts || []).find((x) => x.no === p.no);
  if (!start || start.auto === null) throw new Error("La première partie commence avec le document.");
  const y = layout.pages[page - 1]?.read ? 10 : 0;
  const near = (x) => x.page === start.page && Math.abs(x.y - start.y) <= 1;
  const own = start.auto === false ? cuts.find((x) => near(x) && x.cut === true) : null;
  if (own) Object.assign(own, { page, y });
  else {
    const old = cuts.find(near);
    cuts.push({ page, y, cut: true, name: old?.name || p.name, aside: !!(old?.aside || p.aside), marked_only: !!(old?.marked_only || p.marked_only) });
    if (old) Object.assign(old, { cut: false, name: "", aside: false, marked_only: false });
    else cuts.push({ page: start.page, y: start.y, cut: false, name: "" });
  }
  await api("PUT", `/documents/${c.id}/preparation`, { ...layout.rules, cuts });
}

// A click elsewhere closes the menu of a part.
document.addEventListener("click", (e) => {
  for (const d of document.querySelectorAll(".part-menu[open]")) if (!d.contains(e.target)) d.open = false;
});

// One line of the table of contents: its number, name and pages, its state, one action, and a menu for the rest.
function partLine(c, p, profiles, index, pick) {
  const [label] = PART_STATE[p.state] || [p.state];
  const total = Object.values(p.cards).reduce((a, b) => a + b, 0);
  const waiting = p.cards.to_review || 0;
  const done = p.chunks - p.busy - p.failed - p.not_started;
  const prepHash = `#/doc/${c.id}/prepare/part/${p.no}`;
  const item = el("div", { class: "part-item", role: "listitem" });
  const form = el("div", { class: "part-extra" });
  const go = (text, hash) => el("button", { type: "button", class: "small", onclick: () => { location.hash = hash; } }, text);
  let action = null, info = null;
  switch (p.state) {
    case "generating":
      info = el("progress", { max: p.chunks || 1, value: done, "aria-label": `Génération de « ${p.name} »` });
      break;
    case "failed":
      action = el("button", { type: "button", class: "small", onclick: async () => {
        try { const r = await post(`/documents/${c.id}/retry-failed`); toast(`${plural(r.jobs, "passage relancé", "passages relancés")}.`); route(); }
        catch (e) { toast(e.message, "error"); }
      } }, "Relancer");
      break;
    case "prepare":
      info = p.to_validate ? plural(p.to_validate, "texte lu à vérifier", "textes lus à vérifier")
        : p.reading ? plural(p.reading, "page en lecture", "pages en lecture") : plural(p.to_read, "page à lire", "pages à lire");
      action = go(p.to_validate ? "Vérifier" : "Lire", p.to_validate ? `#/doc/${c.id}/read/${toCheck(c.reading, p.pages[0], p.pages[1]) || p.pages[0]}`
        : `#/doc/${c.id}/read/${p.pages[0]}`);
      break;
    case "ready": case "aside":
      action = el("button", { type: "button", class: "small", onclick: () => generateForm(c, p, profiles, form, false) }, "Générer");
      break;
    case "changed":
      info = "texte modifié depuis la génération";
      action = el("button", { type: "button", class: "small", onclick: () => generateForm(c, p, profiles, form, false) }, "Mettre à jour");
      break;
    case "review":
      action = el("button", { type: "button", class: "small", onclick: () => { location.hash = `#/review/${c.id}/part/${p.no}`; } }, `Relire ${waiting}`);
      break;
    case "send":
      action = go(ankiSync() ? "Envoyer" : "Télécharger", `#/doc/${c.id}/cards`);
      break;
    case "empty":
      info = "sans texte";
      action = go("Préparer", prepHash);
      break;
  }
  const failedAt = p.read_failed?.length ? el("a", { href: prepHash, class: "warn", onclick: () => {
    failuresOpen = true;
    prepScroll = { doc: c.id, page: p.read_failed[0], y: -1 };
  } }, plural(p.read_failed.length, "lecture en échec", "lectures en échec")) : null;
  const menu = [
    el("a", { href: `#/doc/${c.id}/read/${p.pages[0]}` }, "Lire"),
    el("a", { href: prepHash }, "Préparer"),
    total ? el("a", { href: `#/review/${c.id}/part/${p.no}` }, "Voir les cartes") : null,
    total && !p.busy && REST.concat("generating").includes(c.status) && c.doc.profile_id != null && (c.doc.strict_parts || REST.includes(c.status))
      ? el("button", { type: "button", onclick: () => generateForm(c, p, profiles, form, true) }, "Régénérer") : null,
    c.doc.purged_at || p.busy ? null : p.aside ? flagButton(c, [p], "Mettre dans le plan", false) : total ? null : flagButton(c, [p], "Mettre hors plan", true),
  ].filter(Boolean);
  const more = el("details", { class: "part-menu" }, el("summary", { "aria-label": `Autres actions pour « ${p.name} »`, title: "Autres actions" }, "⋯"),
    el("div", { class: "menu" }, ...menu));
  more.addEventListener("toggle", () => {  // one menu open at a time
    if (more.open) for (const d of document.querySelectorAll(".part-menu[open]")) if (d !== more) d.open = false;
  });
  more.querySelector(".menu").addEventListener("click", (e) => { if (e.target.closest("a, button")) more.open = false; });
  const meta = [pagesOf(p), total ? (waiting && p.state !== "review" ? `${plural(total, "carte", "cartes")}, ${waiting} à relire` : plural(total, "carte", "cartes")) : null,
    typeof info === "string" ? info : null, p.aside && p.state !== "aside" ? "hors plan" : null].filter(Boolean).join(" · ");
  const phase = PHASE_OF[p.state];
  const seg = (on) => {
    document.querySelector(`.tl-seg[data-part="${p.no}"]`)?.classList.toggle("hl", on);
    document.querySelector(`.tl-group[data-part="${p.no}"]`)?.classList.toggle("hl", on);
  };
  item.addEventListener("mouseenter", () => seg(true));
  item.addEventListener("mouseleave", () => seg(false));
  if (partsOpen.doc !== c.id) { partsOpen.doc = c.id; partsOpen.nos = new Set(); }
  const pagesBox = el("div", { class: "part-pages", hidden: !partsOpen.nos.has(p.no) });
  const fold = el("button", { type: "button", class: "part-fold", "aria-expanded": String(partsOpen.nos.has(p.no)),
    "aria-label": `Pages de « ${p.name} »`, title: "Voir les pages", onclick: () => {
      const open = !partsOpen.nos.has(p.no);
      if (open) partsOpen.nos.add(p.no); else partsOpen.nos.delete(p.no);
      fold.setAttribute("aria-expanded", String(open));
      pagesBox.hidden = !open;
      if (open) partPages(c, p, pagesBox); else clear(pagesBox);
    } }, "▸");
  if (partsOpen.nos.has(p.no)) partPages(c, p, pagesBox);
  item.append(el("div", { class: `part-line${p.state === "aside" ? " aside" : ""}`, "data-part": p.no },
    el("input", { type: "checkbox", class: "part-pick", "data-no": p.no, "aria-label": `Choisir « ${p.name} »`, onchange: (e) => pick(p, e.target.checked) }),
    fold,
    el("div", { class: "part-what" },
      el("a", { class: "pl-name", href: total ? `#/review/${c.id}/part/${p.no}` : `#/doc/${c.id}/read/${p.pages[0]}` }, p.name),
      el("span", { class: "small muted" }, meta, failedAt ? " · " : null, failedAt),
      info instanceof Node ? info : null),
    el("span", { class: `part-state${phase ? ` phase-text-${phase}` : ""}` }, phase ? el("i", { class: `phase-dot phase-${phase}`, "aria-hidden": "true" }) : null, label),
    el("div", { class: "part-act" }, action),
    more), pagesBox, form);
  return item;
}

const flagButton = (c, list, label, value) => el("button", { type: "button", onclick: async (e) => {
  e.target.disabled = true;
  try { await setPartsFlag(c, list, "aside", value); toast("Plan modifié : redécoupage en cours."); route(); }
  catch (err) { toast(err.message, "error"); e.target.disabled = false; }
} }, label);

// Several parts generated at once: one profile (and, the first time, the deck) for all.
async function generateManyForm(c, list, profiles, box) {
  if (list.length === 1) return generateForm(c, list[0], profiles, box, false);
  const first = c.doc.profile_id == null;
  const pick = el("select", { id: "parts-profile", "aria-label": "Profil" },
    profiles.map((x) => el("option", { value: x.id, selected: first ? x.default : x.id === c.doc.profile_id }, x.name)));
  const profileDeck = () => (profiles.find((x) => x.id === Number(pick.value)) || { deck: "" }).deck
    .split("{document}").join(c.title.split("::").join(" - "));
  const deck = first ? el("input", { id: "parts-deck", list: "deck-names", maxlength: 300, value: c.doc.deck || profileDeck(), autocomplete: "off", "aria-label": "Paquet Anki" }) : null;
  if (deck) pick.addEventListener("change", () => { deck.value = profileDeck(); });
  const lost = list.reduce((n, p) => n + p.replace_gone, 0);
  const pages = list.reduce((n, p) => n + p.pages[1] - p.pages[0] + 1, 0);
  const go = el("button", { type: "button", class: "small primary", onclick: async () => {
    go.disabled = true;
    let jobs = 0, firstDone = !first;
    for (const p of list) {
      try {
        jobs += (await post(`/documents/${c.id}/parts/${p.no}/generate`, { replace: p.replace_gone, profile_id: Number(pick.value),
          ...(deck && !firstDone ? { deck: deck.value } : {}) })).jobs;
        firstDone = true;
      } catch (err) { toast(`« ${p.name} » : ${err.message}`, "error"); }
    }
    if (jobs) toast(`Génération lancée : ${plural(list.length, "partie", "parties")}.`);
    partsChosen.nos.clear();
    route();
  } }, `Générer ${plural(list.length, "partie", "parties")}`);
  box.hidden = false;
  clear(box, el("div", { class: "panel stack-tight part-form" },
    el("strong", {}, `Générer ${plural(list.length, "partie", "parties")}`),
    el("p", { class: "small" }, [`${list.map((p) => p.name).slice(0, 4).join(", ")}${list.length > 4 ? "…" : ""} (${plural(pages, "page", "pages")}).`,
      lost ? `${plural(lost, "carte pas encore relue sera remplacée", "cartes pas encore relues seront remplacées")}.` : null].filter(Boolean).join(" ")),
    el("div", { class: "row small" }, el("label", { for: "parts-profile" }, "Profil"), pick),
    deck ? [el("label", { for: "parts-deck", class: "small" }, "Paquet Anki du document"), deck, await deckNames()] : null,
    el("div", { class: "row" }, go, el("button", { type: "button", class: "small quiet", onclick: () => { box.hidden = true; } }, "Annuler"))));
  go.focus();
}

// A flag of parts (aside: out of the plan): on the user's rule where each starts, made if it has none (a heading's part, the first).
async function setPartsFlag(c, list, key, value) {
  const layout = await get(`/documents/${c.id}/layout`);
  const cuts = (layout.rules.cuts || []).map((x) => ({ ...x }));
  const starts = layout.pages.flatMap((q) => q.parts || []);
  for (const p of list) {
    const start = starts.find((x) => x.no === p.no);
    let rule = !start || start.auto === null ? cuts.find((x) => x.page === 0)
      : cuts.find((x) => x.page === start.page && Math.abs(x.y - start.y) <= 1 && x.cut !== false);
    if (!rule) {
      rule = !start || start.auto === null ? { page: 0, y: 0, cut: null, name: "" } : { page: start.page, y: start.y, cut: null, name: "" };
      cuts.push(rule);
    }
    rule[key] = value;
  }
  await api("PUT", `/documents/${c.id}/preparation`, { ...layout.rules, cuts });
}
const setPartFlag = (c, p, key, value) => setPartsFlag(c, [p], key, value);

// "15-17 Convention de Chicago", "18 à 21 : Navigabilité", "22 Immatriculation": a subject per line.
const PLAN_LINE = /^\s*(\d+)\s*(?:(?:-|–|—|à|a)\s*(\d+))?\s*[:.–—-]?\s*(.*)$/i;
function parsePlan(text) {
  const out = [];
  for (const line of text.split("\n")) {
    if (!line.trim()) continue;
    const m = PLAN_LINE.exec(line);
    if (!m) return { error: `Ligne illisible : « ${line.trim()} » (attendu : « 15-17 Nom du sujet »).` };
    out.push({ first: Number(m[1]), last: Number(m[2] || m[1]), name: m[3].trim() });
  }
  return { rows: out };
}
const pagesName = (a, b) => (a === b ? `p. ${a}` : `p. ${a}–${b}`);

// The cuts of a plan: a part per subject, from the top of its first page; the pages between (or before, after) make
// parts out of the plan. Level-1 headings no longer start parts. Error message, or the rules to save.
function planRules(rows, layout, pages) {
  const sorted = [...rows].sort((a, b) => a.first - b.first);
  for (const [i, r] of sorted.entries()) {
    if (!(r.first >= 1 && r.last >= r.first && r.last <= pages)) return { error: `Plage invalide : ${r.first}–${r.last} (le document a ${pages} pages).` };
    if (i && r.first <= sorted[i - 1].last) return { error: `Les plages ${pagesName(sorted[i - 1].first, sorted[i - 1].last)} et ${pagesName(r.first, r.last)} se chevauchent.` };
  }
  if (!sorted.length) return { error: "Ajoutez au moins un sujet." };
  const top = (page) => (layout.pages[page - 1]?.read ? 10 : 0);
  const name = (r) => (r.name || `Pages ${r.first}–${r.last}`).replace(/\s+/g, " ").slice(0, 100);
  const out = (a, b) => `Hors plan, ${pagesName(a, b)}`;
  const cuts = [sorted[0].first === 1 ? { page: 0, y: 0, cut: null, name: name(sorted[0]) }
    : { page: 0, y: 0, cut: null, name: out(1, sorted[0].first - 1), aside: true }];
  let aside = 0;
  for (const [i, r] of sorted.entries()) {
    if (r.first > 1) cuts.push({ page: r.first, y: top(r.first), cut: true, name: name(r) });
    const next = sorted[i + 1]?.first ?? pages + 1;
    if (r.last + 1 < next) {
      cuts.push({ page: r.last + 1, y: top(r.last + 1), cut: true, name: out(r.last + 1, next - 1), aside: true });
      aside += 1;
    }
  }
  if (sorted[0].first > 1) aside += 1;
  return { rules: { ...layout.rules, cuts, auto_parts: false }, subjects: sorted.length, aside };
}

// The plan of the parts, written by the user: "de la page… à la page…, tel sujet", or pasted as a list.
function planForm(c, box) {
  const rows = el("div", { class: "stack-tight plan-rows" });
  const row = (r = {}) => {
    const first = el("input", { type: "number", class: "page-input plan-first", min: 1, max: c.doc.pages, value: r.first ?? "", "aria-label": "De la page" });
    const last = el("input", { type: "number", class: "page-input plan-last", min: 1, max: c.doc.pages, value: r.last ?? "", "aria-label": "À la page" });
    const name = el("input", { class: "plan-name", maxlength: 100, value: r.name ?? "", placeholder: "ex. Convention de Chicago", autocomplete: "off", "aria-label": "Sujet" });
    const line = el("div", { class: "row small plan-row" }, el("span", {}, "Pages"), first, el("span", {}, "à"), last, name,
      el("button", { type: "button", class: "small quiet", "aria-label": "Retirer ce sujet", onclick: () => line.remove() }, "×"));
    first.addEventListener("change", () => { if (!last.value) last.value = first.value; });
    rows.append(line);
    return first;
  };
  const read = () => [...rows.querySelectorAll(".plan-row")].map((x) => ({
    first: Math.floor(Number(x.querySelector(".plan-first").value)), last: Math.floor(Number(x.querySelector(".plan-last").value || x.querySelector(".plan-first").value)),
    name: x.querySelector(".plan-name").value.trim() })).filter((r) => r.first || r.last || r.name);
  const fill = (list) => { clear(rows); list.forEach((r) => row(r)); if (!list.length) row(); };
  fill(c.parts.filter((p) => !p.aside && c.parts.length > 1).map((p) => ({ first: p.pages[0], last: p.pages[1], name: p.name })));

  const paste = el("textarea", { id: "plan-paste", rows: 6, placeholder: "15-17 Convention de Chicago\n18-21 Navigabilité\n22-30 Immatriculation", "aria-label": "Liste des sujets" });
  const pasteBox = el("div", { class: "stack-tight", hidden: true }, el("label", { for: "plan-paste", class: "small" }, "Une ligne par sujet : ses pages, puis son nom."), paste,
    el("div", { class: "row" }, el("button", { type: "button", class: "small", onclick: () => {
      const r = parsePlan(paste.value);
      if (r.error) return toast(r.error, "error");
      fill(r.rows);
      pasteBox.hidden = true;
    } }, "Utiliser cette liste")));
  const form = el("form", { class: "panel stack-tight part-form plan-form" },
    el("strong", {}, "Plan des parties"),
    el("p", { class: "small muted" }, "Une partie par sujet, de sa première à sa dernière page. Les pages hors de ces plages sont gardées à part, dans des parties « hors plan » qui ne sont générées que si vous le demandez. "
      + "Les grands titres ne créent plus de parties ; vous ajustez ensuite dans la préparation."),
    rows,
    el("div", { class: "row" },
      el("button", { type: "button", class: "small", onclick: () => row().focus() }, "+ Ajouter un sujet"),
      el("button", { type: "button", class: "small quiet", onclick: () => { pasteBox.hidden = !pasteBox.hidden; if (!pasteBox.hidden) paste.focus(); } }, "Coller une liste")),
    pasteBox,
    el("div", { class: "row" }, el("button", { class: "small primary" }, "Enregistrer le plan"),
      el("button", { type: "button", class: "small quiet", onclick: () => { box.hidden = true; } }, "Annuler")));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const layout = await get(`/documents/${c.id}/layout`);
      const plan = planRules(read(), layout, c.doc.pages);
      if (plan.error) return toast(plan.error, "error");
      const cards = c.parts.some((p) => Object.values(p.cards).some(Boolean));
      if (!confirm(`${plural(plan.subjects, "sujet", "sujets")}${plan.aside ? `, ${plural(plan.aside, "plage hors plan", "plages hors plan")}` : ""}. Les parties actuelles sont remplacées.`
        + (cards ? " Les cartes pas encore relues des passages qui changent de partie seront régénérées à la mise à jour ; les cartes relues restent." : ""))) return;
      await api("PUT", `/documents/${c.id}/preparation`, plan.rules);
      toast("Plan enregistré : redécoupage en cours.");
      route();
    } catch (err) { toast(err.message, "error"); }
  });
  clear(box, form);
  box.hidden = false;
  rows.querySelector("input")?.focus();
}

// A new part from the top of a page (read or not), named by the user; or placed exactly in the preparation.
function addPartForm(c, box) {
  const page = el("input", { type: "number", id: "new-part-page", class: "page-input", min: 2, max: c.doc.pages, required: true });
  const name = el("input", { id: "new-part-name", maxlength: 100, placeholder: "ex. Chapitre 3", autocomplete: "off" });
  const form = el("form", { class: "panel stack-tight part-form" },
    el("strong", {}, "Nouvelle partie"),
    el("div", { class: "row small" }, el("label", { for: "new-part-page" }, "Elle commence en haut de la page"), page,
      el("label", { for: "new-part-name" }, "et s'appelle"), name),
    el("p", { class: "tiny muted" }, "La partie qui contient cette page est coupée en deux. Pour la commencer au milieu d'une page, placez-la dans la préparation."),
    el("div", { class: "row" }, el("button", { type: "submit", class: "small primary" }, "Ajouter"),
      el("button", { type: "button", class: "small", onclick: () => { prepTool = "parts"; location.hash = `#/doc/${c.id}/prepare`; } }, "Placer dans la préparation"),
      el("button", { type: "button", class: "small quiet", onclick: () => { box.hidden = true; } }, "Annuler")));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const n = Math.floor(Number(page.value));
    if (!(n >= 2 && n <= c.doc.pages)) return toast(`Indiquez une page entre 2 et ${c.doc.pages}.`, "error");
    try {
      const layout = await get(`/documents/${c.id}/layout`);
      const p = layout.pages[n - 1];
      const y = p.read ? 10 : 0;
      const cuts = layout.rules.cuts || [];
      if (cuts.some((x) => x.page === n && x.cut && x.y <= y + 1) || (p.parts || []).some((x) => x.top)) {
        return toast(`Une partie commence déjà en haut de la page ${n}.`, "error");
      }
      await api("PUT", `/documents/${c.id}/preparation`, { ...layout.rules, cuts: [...cuts, { page: n, y, cut: true, name: name.value.trim() }] });
      toast("Partie ajoutée : redécoupage en cours.");
      route();
    } catch (err) { toast(err.message, "error"); }
  });
  clear(box, form);
  box.hidden = false;
  page.focus();
}

// Generate a part: the first time, the profile and the deck of the document; again, its cards not reviewed are replaced.
async function generateForm(c, p, profiles, box, again) {
  const first = c.doc.profile_id == null;
  const pick = el("select", { id: `part-profile-${p.no}`, "aria-label": "Profil" },
    profiles.map((x) => el("option", { value: x.id, selected: first ? x.default : x.id === c.doc.profile_id }, x.name)));
  const profileDeck = () => (profiles.find((x) => x.id === Number(pick.value)) || { deck: "" }).deck
    .split("{document}").join(c.title.split("::").join(" - "));
  const deck = first ? el("input", { id: `part-deck-${p.no}`, list: "deck-names", maxlength: 300, value: c.doc.deck || profileDeck(), autocomplete: "off", "aria-label": "Paquet Anki" }) : null;
  if (deck) pick.addEventListener("change", () => { deck.value = profileDeck(); });
  const lost = again ? p.replace : p.replace_gone;
  const kept = Object.values(p.cards).reduce((a, b) => a + b, 0) - (p.cards.to_review || 0);
  const chunks = again ? p.chunks : p.not_started;
  const go = el("button", { type: "button", class: "small primary", onclick: async () => {
    go.disabled = true;
    try {
      const r = again
        ? await post(`/documents/${c.id}/parts/${p.no}/regenerate`, { replace: lost, profile_id: Number(pick.value) })
        : await post(`/documents/${c.id}/parts/${p.no}/generate`, { replace: lost, profile_id: Number(pick.value), ...(deck ? { deck: deck.value } : {}) });
      toast(r.jobs ? `Génération lancée : ${plural(r.jobs, "morceau", "morceaux")}.` : `${plural(r.deleted, "carte supprimée", "cartes supprimées")}.`);
      route();
    } catch (e) { toast(e.message, "error"); go.disabled = false; }
  } }, lost ? `${again ? "Régénérer" : "Générer"} et remplacer ${plural(lost, "carte", "cartes")}` : again ? "Régénérer" : "Générer");
  clear(box, el("div", { class: "panel stack-tight part-form" },
    el("strong", {}, `${again ? "Régénérer" : "Générer"} « ${p.name} »`),
    el("p", { class: "small" }, [
      chunks ? `${plural(chunks, "morceau", "morceaux")} à envoyer au modèle.` : null,
      lost ? `${plural(lost, "carte pas encore relue sera supprimée", "cartes pas encore relues seront supprimées")}.` : null,
      kept ? `${plural(kept, "carte déjà relue reste", "cartes déjà relues restent")}.` : null].filter(Boolean).join(" ")),
    el("div", { class: "row small" }, el("label", { for: `part-profile-${p.no}` }, "Profil"), pick),
    deck ? [el("label", { for: `part-deck-${p.no}`, class: "small" }, "Paquet Anki du document"), deck, await deckNames()] : null,
    el("div", { class: "row" }, go, el("button", { type: "button", class: "small quiet", onclick: () => route() }, "Annuler"))));
  go.focus();
}

// Two views of the cards: the list, and the document they come from.
const cardsHead = (c, view) => el("div", { class: "row" }, el("h2", {}, "Cartes"), el("span", { class: "spacer" }),
  el("nav", { class: "row", "aria-label": "Vue des cartes" }, [["cards", "Liste"], ["document", "Document"]].map(([key, label]) =>
    el("a", { class: `chip view-chip${key === view ? " active-chip" : ""}`, href: `#/doc/${c.id}/${key}`, "aria-current": key === view ? "page" : null }, label))));

function cardsSection(c) {
  const drafts = c.review.drafts;
  const figures = c.figures.kept ? el("p", { class: "small" }, `${plural(c.figures.kept, "carte", "cartes")} sur schéma, dans `,
    el("a", { href: `#/doc/${c.id}/prepare` }, "la préparation"), ".") : null;
  if (!drafts.length) {
    const text = c.status === "generating" ? "Les cartes apparaîtront ici au fil de la génération."
      : c.status === "chunked" ? "Aucune carte pour l'instant : lancez la génération." : "Aucune carte.";
    return [el("h2", {}, "Cartes"), figures, el("div", { class: "empty" }, text)];
  }
  if (!drafts.some(FILTERS.find((f) => f[0] === cardFilter)[2])) cardFilter = "all";
  let inPart = null;  // only the cards of this part
  const partPick = c.parts.length > 1 ? el("select", { id: "card-part", "aria-label": "Partie", onchange: (e) => {
    inPart = e.target.value === "" ? null : Number(e.target.value); selected.clear(); draw();
  } }, el("option", { value: "" }, "Toutes les parties"), c.parts.map((p) => el("option", { value: p.no }, p.name))) : null;
  const selected = new Set();
  const grid = el("div", { class: "card-grid" });
  const bar = el("div", { class: "bulk-bar", hidden: true });
  const chips = el("div", { class: "row", role: "group", "aria-label": "Filtrer les cartes" });

  const bulk = (action, label) => el("button", { type: "button", class: "small", onclick: async () => {
    try {
      const r = await post("/drafts/bulk", { ids: [...selected], action });
      toast(`${plural(r.updated, "carte", "cartes")} : ${label.toLowerCase()}.`);
      route();
    } catch (e) { toast(e.message, "error"); }
  } }, label);
  const updateBar = () => {
    bar.hidden = !selected.size;
    clear(bar, el("span", { class: "small" }, `${plural(selected.size, "carte sélectionnée", "cartes sélectionnées")}`),
      el("span", { class: "spacer" }), bulk("accept", "Garder"), bulk("reject", "Rejeter"), bulk("reset", "Remettre à relire"),
      el("button", { type: "button", class: "small", onclick: () => { selected.clear(); draw(); } }, "Annuler"));
  };
  const draw = () => {
    const test = FILTERS.find((f) => f[0] === cardFilter)[2];
    const pool = inPart == null ? drafts : drafts.filter((d) => d.part_no === inPart);
    const shown = pool.filter(test);
    clear(chips, FILTERS.filter(([key, , f]) => key !== "similar" || drafts.some(f)).map(([key, label, f]) => el("button", { type: "button", class: "chip", "aria-pressed": String(key === cardFilter),
      onclick: () => { cardFilter = key; selected.clear(); draw(); } }, `${label} ${pool.filter(f).length}`)),
      el("span", { class: "spacer" }), partPick,
      shown.some((d) => d.anki_state === "none") ? el("button", { type: "button", class: "link small", onclick: () => {
        for (const d of shown) if (d.anki_state === "none") selected.add(d.id);
        draw();
      } }, "Tout sélectionner") : null);
    clear(grid, shown.map((d) => miniCard(d, selected, () => { draw(); })));
    updateBar();
  };
  draw();
  return [cardsHead(c, "cards"), c.parts.length === 1 ? partsPanel(c) : null, figures, chips, grid, bar];
}

const STATUS_TAG = { accepted: "Gardée", edited: "Modifiée", rejected: "Rejetée", to_review: "À relire" };

function miniCard(d, selected, redraw) {
  const fields = Object.values(d.fields);
  const cloze = isCloze(d.fields);
  const first = fields[0] || "";
  const rest = fields.slice(1).filter(Boolean).join("\n");
  const frozen = d.anki_state !== "none";
  const box = frozen ? null : el("input", { type: "checkbox", checked: selected.has(d.id), "aria-label": "Sélectionner la carte",
    onchange: (e) => { if (e.target.checked) selected.add(d.id); else selected.delete(d.id); redraw(); } });
  return el("article", { class: `mini${selected.has(d.id) ? " selected" : ""}` },
    el("div", { class: "meta" }, box, el("span", {}, d.note_type), el("span", { class: "spacer" }),
      d.importance ? el("span", {}, `importance ${d.importance}`) : null),
    el("div", { class: "q" }, cloze ? clozeNodes(first) : first),
    rest ? el("div", { class: "a" }, rest) : null,
    d.zone_id ? el("div", { class: "mini-figure" }, figureImage(d.document_id, d.zone_id)) : null,
    el("div", { class: "row" },
      el("span", { class: "tag" }, STATUS_TAG[d.status] || d.status),
      d.anki_state === "synced" ? el("span", { class: "tag anki" }, "Dans Anki") : null,
      d.exported_at && d.anki_state === "none" ? el("span", { class: "tag anki" }, "Exportée") : null,
      d.anki_state === "added_local" ? el("span", { class: "tag" }, "Envoi en cours") : null,
      d.suggested_zone_id ? el("span", { class: "tag" }, "schéma proposé") : null,
      d.passage_gone ? el("span", { class: "tag" }, "ancien texte") : null,
      d.excerpt_found === false ? el("span", { class: "tag warn-tag" }, "extrait non retrouvé") : null),
    maybeDuplicate(d) ? similarBox(d) : null);
}

// The figure under a card's answer: add, change or remove one of the document's described figures (`figs`:
// GET /documents/{id}/figures), those of the card's pages first. `onchange(draft)` gets the card as saved.
function figureControls(d, figs, onchange) {
  if (d.anki_state !== "none" || (!d.zone_id && !figs.length)) return null;
  const wrap = el("div", { class: "figure-controls" });
  const set = async (zoneId) => {
    try { onchange(await put(`/drafts/${d.id}/figure`, { zone_id: zoneId })); } catch (e) { toast(e.message, "error"); }
  };
  const [from, to] = [d.pages[0] || 0, d.pages[1] || d.pages[0] || 0];
  const away = (f) => f.page < from || f.page > to;
  const sorted = [...figs].sort((x, y) => away(x) - away(y) || x.page - y.page);
  const proposed = !d.zone_id && figs.find((f) => f.id === d.suggested_zone_id);
  const buttons = () => clear(wrap, proposed ? el("div", { class: "figure-proposal" },
    figureImage(d.document_id, proposed.id),
    el("div", { class: "stack-tight" },
      el("p", { class: "small" }, el("strong", {}, "Schéma proposé"), ` (p. ${proposed.page}), décrit après la carte : le modèle pense qu'il l'illustre.`),
      el("div", { class: "row" },
        el("button", { type: "button", class: "small primary", onclick: () => set(proposed.id) }, "Ajouter sous la réponse"),
        el("button", { type: "button", class: "small quiet", onclick: async () => {
          try { await del(`/drafts/${d.id}/figure-suggestion`); d.suggested_zone_id = null; onchange(d); } catch (e) { toast(e.message, "error"); }
        } }, "Ignorer")))) : null, el("div", { class: "row" },
    figs.some((f) => f.id !== d.zone_id) ? el("button", { type: "button", class: "small", onclick: picker }, d.zone_id ? "Changer le schéma" : proposed ? "Choisir un autre schéma" : "Ajouter un schéma") : null,
    d.zone_id ? el("button", { type: "button", class: "small quiet", onclick: () => set(null) }, "Retirer le schéma") : null));
  const picker = () => clear(wrap,
    el("p", { class: "small muted" }, "Le schéma s'affiche sous la réponse. Ceux des pages de la carte d'abord :"),
    el("div", { class: "figure-picker" }, sorted.map((f) => el("button", {
      type: "button", class: `figure-choice${f.id === d.zone_id ? " current" : ""}${away(f) ? " away" : ""}`,
      "aria-pressed": String(f.id === d.zone_id), "aria-label": `Schéma page ${f.page} : ${f.text.slice(0, 80)}`, onclick: () => set(f.id),
    }, figureImage(d.document_id, f.id), el("span", { class: "tiny" }, `p. ${f.page} · ${f.text.slice(0, 60)}`)))),
    el("button", { type: "button", class: "small quiet", onclick: buttons }, "Annuler"));
  buttons();
  return wrap;
}

// Lessons (app/lessons.py): an edited or rejected card shown to the model by its profile's next generations.
const LESSON_REASONS = ["trop évidente", "hors sujet", "fausse", "mal formulée", "trop longue"];

/** In an edit form: "Apprendre de cette correction", with an optional reason. value(): null (no lesson) or the reason. */
function lessonField(d) {
  const reason = el("input", { id: `lesson-reason-${d.id}`, class: "lesson-reason", maxlength: 300, list: "lesson-reasons",
    placeholder: "Pourquoi ? (facultatif)", value: d.lesson?.reason || "", hidden: !d.lesson, "aria-label": "Raison de la correction" });
  const box = el("input", { type: "checkbox", id: `lesson-${d.id}`, checked: !!d.lesson, onchange: () => { reason.hidden = !box.checked; } });
  const node = el("div", { class: "lesson-field stack-tight" },
    el("label", { class: "row small check", for: `lesson-${d.id}` }, box, "Apprendre de cette correction (montrée au modèle par ce profil)"),
    reason, el("datalist", { id: "lesson-reasons" }, LESSON_REASONS.map((r) => el("option", { value: r }))));
  return { node, value: () => (box.checked ? reason.value.trim() : null) };
}

/** After the decision: make, keep or drop the card's lesson. `lesson`: undefined (untouched), null (none) or the reason. */
async function saveLesson(d, lesson) {
  try {
    if (lesson != null) await post(`/drafts/${d.id}/lesson`, { reason: lesson });
    else if (lesson === null && d.lesson) await del(`/drafts/${d.id}/lesson`);
  } catch (e) { toast(`Leçon non enregistrée : ${e.message}`, "error"); }
}

/** A rejected card: why, in one tap; it becomes a lesson. `done(reason)` once saved. */
function lessonChips(d, done) {
  const wrap = el("div", { class: "lesson-chips row" });
  const make = async (reason) => {
    try { await post(`/drafts/${d.id}/lesson`, { reason }); done(reason); } catch (e) { toast(e.message, "error"); }
  };
  const other = () => {
    const input = el("input", { class: "lesson-reason", maxlength: 300, placeholder: "Pourquoi ?", "aria-label": "Raison du rejet" });
    clear(wrap, input, el("button", { type: "button", class: "small primary", onclick: () => make(input.value.trim()) }, "Enregistrer"));
    input.addEventListener("keydown", (e) => { e.stopPropagation(); if (e.key === "Enter") make(input.value.trim()); });
    input.focus();
  };
  clear(wrap, LESSON_REASONS.map((r) => el("button", { type: "button", class: "chip small", onclick: () => make(r) }, r)),
    el("button", { type: "button", class: "chip small", onclick: other }, "autre…"));
  return wrap;
}

const SIMILAR_STATE = { to_review: "à relire", kept: "déjà gardée", rejected: "déjà rejetée", anki: "déjà dans Anki" };

// The cards and Anki notes close to this one (app/similar.py): informs, decides nothing.
function similarBox(d, open = false) {
  if (!d.similar || !d.similar.length) return null;
  const best = d.similar[0];
  return el("details", { class: "similar", open },
    el("summary", { class: "small" }, el("strong", {}, `Ressemble à une carte ${SIMILAR_STATE[best.state] || ""}`),
      d.similar.length > 1 ? ` et à ${plural(d.similar.length - 1, "autre", "autres")}` : ""),
    d.similar.map((s) => el("div", { class: "similar-card" },
      el("p", { class: "small similar-text" }, s.text),
      el("p", { class: "tiny muted" }, [`${Math.round(s.score * 100)} %`, SIMILAR_STATE[s.state],
        s.document ? `document « ${s.document} »` : s.deck ? `paquet ${s.deck}` : null].filter(Boolean).join(" · ")))));
}

// Generation: choose a profile, or follow the progress chunk by chunk.
const STAGES = { facts: "passe 1 (faits)", cards: "passe 2 (cartes)", single: "génération" };

async function generationSection(c) {
  if (c.status === "chunked") {
    const unread = [c.doc.ocr_pages ? plural(c.doc.ocr_pages, "page sans texte", "pages sans texte") : null,
      c.doc.texts_to_validate ? plural(c.doc.texts_to_validate, "texte lu à valider", "textes lus à valider") : null].filter(Boolean).join(", ");
    const missing = unread ? el("p", { class: "small warn" }, `${unread} : ce qui n'est pas lu et validé ne donne aucune carte. `,
      el("a", { href: `#/doc/${c.id}/prepare` }, "Ouvrir la préparation")) : null;
    if (!c.doc.chunk_count) return [el("h2", {}, "Génération"), el("div", { class: "empty" }, missing || "Ce document n'a aucun texte à envoyer.")];
    const profiles = await get("/profiles");
    const select = el("select", { id: "profile", "aria-label": "Profil" },
      profiles.map((p) => el("option", { value: p.id, selected: p.default }, `${p.name} — ${p.description || p.deck}`)));
    // The profile's deck, editable for this document; a typed name survives a change of profile.
    const profileDeck = () => (profiles.find((p) => p.id === Number(select.value)) || { deck: "" }).deck
      .split("{document}").join(c.title.split("::").join(" - "));
    const deck = el("input", { id: "deck", list: "deck-names", maxlength: 300, value: c.doc.deck || profileDeck(), autocomplete: "off" });
    let typed = deck.value !== profileDeck();  // a figure with hidden labels already has a deck, maybe chosen by the user
    deck.addEventListener("input", () => { typed = deck.value.trim() !== ""; });
    select.addEventListener("change", () => { if (!typed) deck.value = profileDeck(); });
    const go = el("button", { type: "button", class: "primary", onclick: async () => {
      go.disabled = true;
      try {
        const r = await post(`/documents/${c.id}/generate`, { profile_id: Number(select.value), deck: deck.value });
        toast(`Génération lancée : ${plural(r.jobs, "morceau", "morceaux")}.`);
        location.hash = `#/doc/${c.id}/generation`;
        route();
      } catch (e) { toast(e.message, "error"); go.disabled = false; }
    } }, "Lancer la génération");
    return [el("h2", {}, "Génération"), el("div", { class: "panel stack" },
      el("label", { for: "profile", class: "small" }, "Profil de génération (langue, objectif, types de carte)"),
      el("div", { class: "row" }, select),
      el("label", { for: "deck", class: "small" }, "Paquet Anki"), deck, await deckNames(),
      el("p", { class: "tiny muted" }, DECK_HINT),
      el("div", {}, go),
      el("p", { class: "small muted" }, `${plural(c.doc.chunk_count, "morceau de texte sera envoyé", "morceaux de texte seront envoyés")} au worker${c.doc.chunk_count === 1 ? "" : ", un par un"}.`), missing)];
  }
  if (!["generating", ...REST].includes(c.status) || !(c.gen.chunks_total || c.gen.changes)) {
    return [el("h2", {}, "Génération"), el("div", { class: "empty" },
      c.status === "error" ? "L'extraction a échoué : voir la section Avancé." : "Extraction en cours…")];
  }
  return [el("h2", {}, "Génération"), changesPanel(c),
    el("div", { class: "panel stack", id: "generation-panel" }, ...generationProgress(c, c.gen, c.overview))];
}

// The preparation changed since the cards were generated: what will be done, and with which cards, before doing it.
function changesPanel(c) {
  const ch = c.gen.changes;
  if (!ch || !REST.includes(c.status)) return null;
  const lost = plural(ch.replaced, "carte pas encore relue", "cartes pas encore relues");
  const label = ch.chunks ? `Générer ${plural(ch.chunks, "morceau modifié", "morceaux modifiés")}` : `Supprimer ${lost}`;
  const go = el("button", { type: "button", class: "primary", onclick: async () => {
    if (ch.replaced && !confirm(`${lost[0].toUpperCase()}${lost.slice(1)} ${ch.replaced === 1 ? "vient" : "viennent"} de l'ancien texte et ${ch.replaced === 1 ? "sera supprimée" : "seront supprimées"}. Continuer ?`)) return;
    go.disabled = true;
    try {
      const r = await post(`/documents/${c.id}/generate-changes`, { replace: ch.replaced });
      toast(r.jobs ? `Génération lancée : ${plural(r.jobs, "morceau", "morceaux")}.` : `${plural(r.deleted, "carte supprimée", "cartes supprimées")}.`);
      route();
    } catch (e) { toast(e.message, "error"); go.disabled = false; }
  } }, label);
  return el("div", { class: "panel stack", id: "changes-panel" },
    el("h3", {}, c.parts.length > 1 ? "Des parties ont du texte sans cartes" : "Le texte a changé depuis la génération"),
    c.parts.length > 1 ? el("p", { class: "small" }, "Parties jamais générées ou texte modifié : vous pouvez aussi les générer une à une dans ",
      el("a", { href: `#/doc/${c.id}/parts` }, "Parties"), ".") : null,
    el("ul", { class: "small" },
      ch.chunks ? el("li", {}, `${plural(ch.chunks, "morceau nouveau ou modifié", "morceaux nouveaux ou modifiés")} à envoyer au modèle, avec le même profil.`) : null,
      ch.replaced ? el("li", {}, `${lost}, de l'ancien texte : ${ch.replaced === 1 ? "supprimée" : "supprimées"} à ce moment-là. Pour en garder, relisez-les d'abord.`) : null,
      ch.kept ? el("li", {}, `${plural(ch.kept, "carte déjà relue", "cartes déjà relues")} de l'ancien texte : rien ne change pour ${ch.kept === 1 ? "elle" : "elles"}.`) : null,
      el("li", {}, "Les cartes des autres morceaux ne bougent pas.")),
    el("div", {}, go));
}

function workerLine(overview, gen) {
  const w = overview && overview.worker;
  if (!w) return "Aucun worker ne s'est encore présenté : les morceaux attendent.";
  if (w.seconds_ago > 120) return `Worker « ${w.id} » absent, dernier passage ${ago(w.seconds_ago)} : les morceaux attendent son retour.`;
  if (gen.running.length) return `Worker « ${w.id} » au travail.`;
  if (w.gpu_free === false) return `Worker « ${w.id} » en attente : ${w.gpu_reason || "GPU occupé"}.`;
  return `Worker « ${w.id} » disponible, passage ${ago(w.seconds_ago)}.`;
}

function generationProgress(c, gen, overview) {
  const k = gen.chunks;
  const nodes = [el("div", { class: "row" },
    el("progress", { max: gen.chunks_total, value: k.done, "aria-label": "Morceaux terminés", class: "grow-bar" }),
    el("strong", { class: "nowrap" }, `${k.done} / ${gen.chunks_total} morceaux`))];
  const lines = [];
  for (const r of gen.running) {
    lines.push(`En cours : morceau ${r.chunk}, ${STAGES[r.stage] || r.stage}${r.attempt > 1 ? ` (essai ${r.attempt})` : ""}.`);
  }
  if (gen.waiting.length) {
    const second = gen.waiting.filter((w) => w.stage === "cards").length;
    lines.push(`En attente : ${plural(gen.waiting.length, "morceau", "morceaux")}${second ? `, dont ${second} prêt(s) pour la passe 2` : ""}.`);
  }
  if (k.failed) lines.push(`En échec : ${plural(k.failed, "morceau", "morceaux")}, après plusieurs essais.`);
  lines.push(`Cartes générées : ${gen.drafts}.`);
  if (gen.status === "generating") lines.push(workerLine(overview, gen));
  else lines.push(k.failed ? "Génération terminée, avec des morceaux en échec." : "Génération terminée.");
  if (k.not_started && gen.status !== "generating") lines[lines.length - 1] = `Pas encore générés : ${plural(k.not_started, "morceau", "morceaux")}.`;
  nodes.push(...lines.map((t) => el("p", { class: "small" }, t)));
  if (k.failed && !gen.jobs_pending) {
    nodes.push(el("div", {}, el("button", { type: "button", onclick: async () => {
      try { const r = await post(`/documents/${c.id}/retry-failed`); toast(`${plural(r.jobs, "morceau relancé", "morceaux relancés")}.`); route(); }
      catch (e) { toast(e.message, "error"); }
    } }, "Relancer les morceaux en échec")));
  }
  return nodes;
}

// While generating, only the progress (fiche and current section) refreshes; the page is rebuilt at the end.
async function refreshGenerating(c, section, panel) {
  if (!panel.isConnected) return;
  const [gen, overview] = await Promise.all([get(`/documents/${c.id}/generation`), refreshStatus()]);
  if (!panel.isConnected) return;  // another page was opened meanwhile
  if (gen.status !== "generating") return documentView(c.id, section, c.part);
  if (section === "parts") await refreshParts(c, panel, false);
  const box = document.getElementById("generation-panel");
  if (box) clear(box, ...generationProgress(c, gen, overview));
  c.gen = gen;
  c.parts = await get(`/documents/${c.id}/parts`);
  if (!panel.isConnected) return;
  document.querySelector(".doc-head")?.replaceWith(docHead(c));
  poll(() => refreshGenerating(c, section, panel));
}

// The cards on the passages they come from: the review, document in hand.
// State of a passage: the first of these that one of its cards is in.
const CARD_STATES = ["to_review", "edited", "accepted", "rejected"];

async function documentSection(c) {
  const drafts = new Map(c.review.drafts.map((d) => [d.id, d]));
  const head = [cardsHead(c, "document")];
  if (!drafts.size) return [...head, el("div", { class: "empty" }, "Aucune carte pour l'instant.")];
  const [data, reading, placement] = await Promise.all([get(`/documents/${c.id}/layout`), get(`/documents/${c.id}/reading`),
    get(`/documents/${c.id}/placement`)]);
  if (!data.pages.length) return [...head, el("div", { class: "empty" }, "Les pages ne sont plus disponibles : le PDF d'origine a été purgé.")];
  const figs = reading.zones.filter((z) => z.validated).map((z) => ({ id: z.id, page: z.page, text: z.text }));
  let cardShown = null;  // only the cards in this state
  const pageNodes = new Map();

  const filters = el("div", { class: "row", role: "group", "aria-label": "Filtrer les cartes" });
  function drawFilters() {
    const chip = (state, label, n) => el("button", { type: "button", class: `chip${state ? ` card-chip ${state}` : ""}`, "aria-pressed": String(cardShown === state),
      onclick: () => { cardShown = state; pop.close(); drawFilters(); for (const n of pageNodes.keys()) drawPage(n); } }, `${label} ${n}`);
    const count = (state) => [...drafts.values()].filter((d) => d.status === state).length;
    clear(filters, chip(null, "Toutes", drafts.size),
      chip("to_review", "À relire", count("to_review")), chip("accepted", "Gardées", count("accepted")),
      chip("edited", "Modifiées", count("edited")), chip("rejected", "Rejetées", count("rejected")));
  }
  // Of a page: {lines: {index: ids}, ranges: [[start, end, id]] (text read by the model), zones: {id: ids}, ids}.
  function cardsOn(n) {
    const out = { lines: {}, ranges: [], zones: {}, ids: new Set() };
    for (const [key, places] of Object.entries(placement.cards)) {
      const id = Number(key), draft = drafts.get(id);
      if (!draft || (cardShown && draft.status !== cardShown)) continue;
      for (const place of places) {
        if (place.page !== n) continue;
        out.ids.add(id);
        for (const i of place.lines || []) (out.lines[i] ||= []).push(id);
        for (const [from, to] of place.ranges || []) out.ranges.push([from, to, id]);
        if (place.zone) (out.zones[place.zone] ||= []).push(id);
      }
    }
    return out;
  }
  const stateOf = (ids) => CARD_STATES.find((s) => ids.some((id) => drafts.get(id).status === s));
  const pop = cardPop({
    content: (ids) => ids.map((id) => popCard(drafts.get(id))),
    onchange: (ids) => {
      for (const node of list.querySelectorAll("[data-cards]")) {
        node.classList.toggle("hot", !!ids && node.dataset.cards.split(" ").some((id) => ids.includes(Number(id))));
      }
    },
  });
  function popCard(d) {
    const box = el("article", { class: `pop-card ${d.status}` });
    const act = async (action, extra = {}) => {
      try {
        Object.assign(d, await patch(`/drafts/${d.id}`, { action, ...extra }));
        for (const n of new Set((placement.cards[d.id] || []).map((p) => p.page))) drawPage(n);
        drawFilters();
        pop.refresh();
        await c.refreshFiche(reading.occlusions);
        return true;
      } catch (e) { toast(e.message, "error"); return false; }
    };
    const button = (label, action, cls = "") => el("button", { type: "button", class: `small ${cls}`, onclick: () => act(action) }, label);
    const edit = () => {
      const lesson = lessonField(d);
      const save = async () => {
        if (!(await act("edit", f.values()))) return;
        await saveLesson(d, lesson.value());
        Object.assign(d, await get(`/drafts/${d.id}`));
        pop.refresh();
      };
      const f = cardForm(d, { save, cancel: show });
      f.form.append(lesson.node);
      clear(box, f.form, el("div", { class: "row" }, el("button", { type: "button", class: "small primary", onclick: save }, "Enregistrer et garder"),
        el("button", { type: "button", class: "small quiet", onclick: show }, "Annuler")));
      f.focus();
    };
    const show = () => clear(box,
      el("div", { class: "row small" }, el("span", { class: `tag card-tag ${d.status}` }, STATUS_TAG[d.status]),
        d.anki_state === "none" ? null : el("span", { class: "tag anki" }, d.anki_state === "synced" ? "Dans Anki" : "Envoi en cours"),
        el("span", { class: "spacer" }), el("span", { class: "muted" }, d.note_type)),
      cardView(d), figureControls(d, figs, (saved) => { Object.assign(d, saved); show(); pop.refresh(); }),
      maybeDuplicate(d) ? similarBox(d) : null,
      d.anki_state !== "none" ? el("p", { class: "tiny muted" }, "Déjà dans Anki : elle se modifie là-bas.") : el("div", { class: "row" },
        ["accepted", "edited"].includes(d.status) ? null : button("Garder", "accept", "primary"),
        el("button", { type: "button", class: "small", onclick: edit }, "Modifier"),
        d.status === "rejected" ? null : button("Rejeter", "reject", "quiet danger"),
        d.status === "to_review" ? null : button("Remettre à relire", "reset", "quiet")),
      d.status === "rejected" && d.anki_state === "none" ? (d.lesson
        ? el("p", { class: "tiny muted" }, `Leçon retenue${d.lesson.reason ? ` : « ${d.lesson.reason} »` : ""}.`)
        : el("details", { class: "small" }, el("summary", {}, "En faire une leçon"),
          lessonChips(d, async () => { Object.assign(d, await get(`/drafts/${d.id}`)); pop.refresh(); }))) : null);
    show();
    return box;
  }
  /** The text of a page read by the model, its passages opening their cards. */
  function textWithCards(text, ranges) {
    const cuts = [...new Set([0, text.length, ...ranges.flatMap(([from, to]) => [from, to])])].sort((a, b) => a - b);
    const seen = new Set();
    return el("pre", { class: "chunk-text text-cards" }, cuts.slice(0, -1).map((from, i) => {
      const part = text.slice(from, cuts[i + 1]);
      const ids = [...new Set(ranges.filter(([a, b]) => a <= from && from < b).map((r) => r[2]))];
      if (!ids.length) return part;
      return pop.bind(el("span", { class: `card-text ${stateOf(ids)}` }, part), ids, firstOf(seen, ids));
    }));
  }
  const firstOf = (seen, ids) => { const key = ids.join(" "); const first = !seen.has(key); seen.add(key); return first; };

  function drawPage(n) {
    const p = data.pages[n - 1], read = reading.pages[n], on = cardsOn(n), seen = new Set();
    const overlay = el("div", { class: "prep-overlay" });
    for (const [i, ids] of Object.entries(on.lines)) {
      overlay.append(box(pop.bind(el("div", { class: `prep-line card ${stateOf(ids)}` }), ids, firstOf(seen, ids)), p.lines[i], p));
    }
    for (const z of reading.zones.filter((x) => x.page === n && on.zones[x.id])) {
      const ids = on.zones[z.id];
      overlay.append(box(pop.bind(el("div", { class: `prep-zone card ${stateOf(ids)}` }, el("span", { class: "zone-label" }, "schéma décrit")), ids, true), z, p));
    }
    const figures = reading.occlusions.filter((o) => o.page === n && o.validated);
    for (const o of figures) {
      overlay.append(box(el("a", { class: "prep-zone occlude", href: `#/doc/${c.id}/prepare`, title: "Ouvrir dans la préparation" },
        el("span", { class: "zone-label" }, `étiquettes cachées : ${plural(o.masks.length, "carte", "cartes")}`)), o, p));
    }
    const img = el("img", { src: `/api/documents/${c.id}/pages/${n}/image?w=960`, alt: `Page ${n}`, loading: "lazy",
      width: 960, height: Math.round(960 * p.height / p.width) });
    const hasText = read?.validated && read.text != null;
    clear(pageNodes.get(n),
      el("div", { class: "row prep-head" }, el("strong", {}, `Page ${n}`),
        el("span", { class: "tag" }, on.ids.size ? plural(on.ids.size, "carte", "cartes") : "aucune carte"),
        el("span", { class: "spacer" }), enlarge(c, data.pages, n)),
      el("div", { class: hasText ? "prep-read" : "" }, el("div", { class: "prep-sheet" }, img, overlay),
        hasText ? textWithCards(read.text, on.ranges) : null));
  }

  const list = el("div", { class: "prep-pages" });
  for (const p of data.pages) {
    const node = el("section", { class: "prep-page", "aria-label": `Page ${p.page}` });
    pageNodes.set(p.page, node);
    list.append(node);
    drawPage(p.page);
  }
  drawFilters();
  return [...head,
    el("p", { class: "small muted" }, "Survolez ou touchez un passage coloré pour voir ses cartes. Un passage sans couleur n'en a donné aucune.",
      placement.unplaced.length ? ` ${plural(placement.unplaced.length, "carte", "cartes")} sans passage retrouvé : voir la liste.` : null),
    el("div", { class: "panel prep-tools" }, filters), list, pop.node];
}

function box(node, b, p) {  // position in % of the page, through the CSSOM (no inline style attribute)
  node.style.left = `${(b.x0 / p.width) * 100}%`;
  node.style.top = `${(b.y0 / p.height) * 100}%`;
  node.style.width = `${((b.x1 - b.x0) / p.width) * 100}%`;
  node.style.height = `${((b.y1 - b.y0) / p.height) * 100}%`;
  return node;
}

/** The rest of a page where only some zones are kept, hatched like a page excluded. `holes`: the zones left clear. */
function veil(holes, p) {
  const node = el("div", { class: "prep-veil", "aria-hidden": "true" });
  const at = (from, to, size) => (size - (to - from) < 0.01 ? "0%" : `${(from / (size - (to - from))) * 100}%`);  // of the room left, as CSS counts it
  const n = holes.length;
  Object.assign(node.style, {  // the whole page, less the holes together (they may overlap)
    maskImage: Array(n + 1).fill("linear-gradient(#000, #000)").join(", "),
    maskRepeat: "no-repeat",
    maskComposite: ["exclude", ...Array(n).fill("add")].join(", "),
    maskSize: ["100% 100%", ...holes.map((z) => `${((z.x1 - z.x0) / p.width) * 100}% ${((z.y1 - z.y0) / p.height) * 100}%`)].join(", "),
    maskPosition: ["0% 0%", ...holes.map((z) => `${at(z.x0, z.x1, p.width)} ${at(z.y0, z.y1, p.height)}`)].join(", "),
  });
  return node;
}

/** A page whose text comes from the model (read, or to be read): its zones are read by the model too. */
const readByModel = (p, reading) => !!(p.needs_ocr || p.read || reading.pages[p.page]?.text != null);

/** The veil of a page where zones are kept, null without any: the rest gives nothing, but the images circled (`others`:
 * more zones left clear). The rules count on the page's own text only. */
function keepVeil(p, rules, reading, others = []) {
  const mine = reading.zones.filter((z) => z.page === p.page);
  const keeps = readByModel(p, reading) ? mine.filter((z) => z.kind === "keep") : rules.zones.filter((z) => z.page === p.page && z.mode === "keep");
  return keeps.length ? veil([...keeps, ...mine.filter((z) => (z.kind || "figure") === "figure"), ...others], p) : null;
}

// The reader: the document a page at a time, large, to read it and circle what matters as you go (docs/design.md §7).
// "Garder": only what is circled counts on the page; "Important": everything stays, the circled passage is covered first.
// A page with its own text gets a rule zone (applied at once); a page read by the model, or to be read, gets a zone of
// its own that the model transcribes (`kind` keep or important). Rules are saved by themselves, a moment after the
// last change or when the page is turned.
let readerTool = matchMedia("(pointer: coarse)").matches ? "none" : null;  // null: by the part (keep where only the circled counts)
const READER_TOOLS = [["keep", "Garder"], ["important", "Important"], ["figure", "Image"], ["none", "Aucun"]];
// What a figure circled is for: its image goes under the answer of the cards it shows either way.
const PURPOSES = [
  ["illustrate", "Illustrer le texte", "L'image accompagne les cartes faites à partir du texte ; elle ne donne pas de cartes à elle seule."],
  ["learn", "Apprendre l'image", "Sa description donne aussi ses propres cartes, avec l'image sous la réponse."],
];
const PURPOSE_TAG = { illustrate: "illustre le texte", learn: "à apprendre" };

// The choice of what a figure is for (chips); `set` is called with the key chosen.
function purposeChips(current, set, disabled = false) {
  return el("div", { class: "chips", role: "group", "aria-label": "À quoi sert cette image" }, PURPOSES.map(([key, label, hint]) =>
    el("button", { type: "button", class: `chip${current === key ? " active-chip" : ""}`, "aria-pressed": String(current === key),
      title: hint, disabled, onclick: () => { if (current !== key) set(key); } }, label)));
}
const INTEREST = { keep: "gardée", important: "importante" };

async function readerSection(c) {
  const stillHere = here();
  let [data, reading] = await Promise.all([get(`/documents/${c.id}/layout`), get(`/documents/${c.id}/reading`)]);
  if (!stillHere()) return [];
  const total = data.pages.length;
  if (!total) {
    poll(async () => route(), 2000);
    return [el("p", { class: "muted" }, "Le document est en cours de découpage…")];
  }
  const rules = data.rules;
  rules.pages ||= {}; rules.zones ||= []; rules.cuts ||= [];
  let n = Math.min(total, Math.max(1, c.page || c.doc.reader_page || 1));
  let saveTimer = null, saving = false, pending = false, placeTimer = null;
  let newFigure = null;  // a figure just circled, waiting for its purpose and its caption: {page, z, purpose}
  const typed = new Map();  // page → its text as corrected, not saved yet (kept when the view is drawn again)
  const root = el("div", { class: "reader" });
  const status = el("span", { class: "small muted reader-saved", role: "status" });

  const lockedAt = (k) => (data.busy_pages || {})[String(k)] || (data.purged ? "le PDF d'origine a été purgé" : null);
  const partOf = (k) => (data.parts || []).find((p) => k >= p.pages[0] && k <= p.pages[1]) || null;
  const startOf = (part) => data.pages.flatMap((q) => q.parts || []).find((x) => x.no === part.no) || null;
  // The user's rule where a part starts (page 0: the first part), made if it has none.
  function partRule(part, make = false) {
    const start = startOf(part);
    const first = !start || start.auto === null;
    let rule = first ? rules.cuts.find((x) => x.page === 0)
      : rules.cuts.find((x) => x.page === start.page && Math.abs(x.y - start.y) <= 1 && x.cut !== false);
    if (!rule && make) {
      rule = first ? { page: 0, y: 0, cut: null, name: "" } : { page: start.page, y: start.y, cut: null, name: "" };
      rules.cuts.push(rule);
    }
    return rule;
  }
  const markedOnly = (part) => !!(part && (partRule(part)?.marked_only ?? part.marked_only));
  const tool = () => readerTool || (markedOnly(partOf(n)) ? "keep" : "important");

  async function saveNow() {
    clearTimeout(saveTimer);
    if (!pending || saving) return;
    saving = true; pending = false;
    status.textContent = "Enregistrement…";
    try {
      await api("PUT", `/documents/${c.id}/preparation`, rules);
      status.textContent = "Enregistré";
      setTimeout(refreshLayout, 2500);  // the parts as cut again
    } catch (e) {
      toast(e.message, "error");
      status.textContent = "Non enregistré";
    } finally {
      saving = false;
      if (pending) saveNow();
    }
  }
  const changed = () => { pending = true; status.textContent = "Modifié"; clearTimeout(saveTimer); saveTimer = setTimeout(saveNow, 1500); draw(); };
  window.addEventListener("hashchange", () => { saveNow(); }, { once: true });

  async function refreshLayout() {
    if (!root.isConnected || pending || saving) return;
    const fresh = await get(`/documents/${c.id}/layout`).catch(() => null);
    if (!fresh || !root.isConnected || pending || saving) return;
    if (["uploaded", "extracting"].includes(fresh.status)) { setTimeout(refreshLayout, 2000); return; }
    Object.assign(data, { pages: fresh.pages, parts: fresh.parts, busy_pages: fresh.busy_pages });
    draw();
  }
  async function refreshReading() {
    const next = await get(`/documents/${c.id}/reading`).catch(() => null);
    if (!next || !root.isConnected) return;
    const was = `${reading.active}/${reading.to_validate}`;
    reading = next;
    c.reading = next;
    if (was !== `${next.active}/${next.to_validate}`) c.refreshFiche?.();  // the next step follows the readings
    if (!document.activeElement?.matches?.(".reader-text")) draw();  // not while the user types
    if (reading.active) poll(refreshReading, 3000);
    else setTimeout(refreshLayout, 2500);  // a passage kept or found: the document is cut again
  }

  function go(k) {
    k = Math.min(total, Math.max(1, k));
    if (k === n) return;
    saveNow();
    n = k;
    history.replaceState(null, "", `#/doc/${c.id}/read/${n}`);
    clearTimeout(placeTimer);
    placeTimer = setTimeout(() => put(`/documents/${c.id}/reader`, { page: n }).catch(() => {}), 600);
    draw();
    const top = root.getBoundingClientRect().top + window.scrollY - 80;  // the page from its top, under the header
    if (window.scrollY > top) window.scrollTo({ top });
  }
  const src = (k) => `/api/documents/${c.id}/pages/${k}/image?w=1440&f=jpg`;

  async function addZone(p, z) {
    const kind = tool();
    if (kind === "figure") {  // any page: a figure is a zone of its own, its image cut out of the page
      newFigure = { page: p.page, z, purpose: newFigure?.purpose || "illustrate" };
      draw();
      setTimeout(() => document.getElementById("figure-caption")?.focus());
      return;
    }
    if (!readByModel(p, reading)) {  // the page's own text: a rule, applied at the next cut
      rules.zones.push({ page: p.page, mode: kind, x0: z.x0, y0: z.y0, x1: z.x1, y1: z.y1 });
      changed();
      return;
    }
    try {
      await post(`/documents/${c.id}/zones`, { page: p.page, kind, ...z });
      await refreshReading();
    } catch (e) { toast(e.message, "error"); }
  }

  function drawing(overlay, p) {
    let start = null, temp = null;
    const at = (e) => {
      const r = overlay.getBoundingClientRect();
      return [Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * p.width, Math.max(0, Math.min(1, (e.clientY - r.top) / r.height)) * p.height];
    };
    overlay.addEventListener("pointerdown", (e) => {
      if (tool() === "none" || lockedAt(p.page) || e.button !== 0 || e.target.closest("button")) return;
      e.preventDefault();
      start = at(e);
      temp = el("div", { class: `prep-zone ${tool() === "figure" ? "describe" : tool()} drawing` });
      overlay.append(temp);
      overlay.setPointerCapture(e.pointerId);
    });
    overlay.addEventListener("pointermove", (e) => {
      if (!start) return;
      const [x, y] = at(e);
      box(temp, { x0: Math.min(start[0], x), y0: Math.min(start[1], y), x1: Math.max(start[0], x), y1: Math.max(start[1], y) }, p);
    });
    overlay.addEventListener("pointerup", (e) => {
      if (!start) return;
      const [x, y] = at(e);
      const z = { x0: Math.min(start[0], x), y0: Math.min(start[1], y), x1: Math.max(start[0], x), y1: Math.max(start[1], y) };
      start = null;
      temp.remove();
      if (z.x1 - z.x0 < 4 || z.y1 - z.y0 < 4) return;  // a click
      for (const k of Object.keys(z)) z[k] = Math.round(z[k] * 10) / 10;
      addZone(p, z);
    });
    overlay.addEventListener("pointercancel", () => { temp?.remove(); start = null; });
    // a swipe turns the page, when no tool draws
    let swipe = null;
    overlay.addEventListener("touchstart", (e) => { swipe = tool() === "none" && e.touches.length === 1 ? [e.touches[0].clientX, e.touches[0].clientY] : null; }, { passive: true });
    overlay.addEventListener("touchend", (e) => {
      if (!swipe) return;
      const dx = e.changedTouches[0].clientX - swipe[0], dy = e.changedTouches[0].clientY - swipe[1];
      if (Math.abs(dx) > 60 && Math.abs(dx) > 2 * Math.abs(dy)) go(n + (dx < 0 ? 1 : -1));
      swipe = null;
    });
  }

  // The zones read by the model on this page (passages kept, important ones): their state, and the text to check.
  function interestPanel(z, i) {
    const name = `Zone ${INTEREST[z.kind]} ${i + 1}`;
    const url = `/documents/${c.id}/zones/${z.id}`;
    const busy = ["waiting", "running"].includes(z.job);
    const head = el("div", { class: "row" }, el("strong", {}, name),
      busy ? el("span", { class: "tag" }, z.job === "waiting" ? "lecture en attente" : "lecture en cours…") : null,
      z.kind === "keep" && z.text != null ? el("span", { class: `tag${z.validated ? "" : " warn-tag"}` }, z.validated ? "validée" : "à valider") : null,
      z.kind === "important" && z.found === true ? el("span", { class: "tag" }, "retrouvée dans le texte de la page") : null,
      z.kind === "important" && z.found === false ? el("span", { class: "tag warn-tag" }, "introuvable dans le texte de la page") : null,
      el("span", { class: "spacer" }),
      lockedAt(z.page) ? null : el("button", { type: "button", class: "small quiet danger", onclick: async () => {
        try { await del(url); await refreshReading(); } catch (e) { toast(e.message, "error"); }
      } }, "Retirer"));
    const out = el("div", { class: "panel stack-tight interest", role: "group", "aria-label": `${name}, page ${z.page}` }, head,
      z.job === "failed" ? failureNote(z, "La lecture") : null);
    if (z.kind === "important" && z.found == null && z.text != null) {
      out.append(el("p", { class: "small muted" }, "La page n'est pas encore lue : une fois son texte lu et validé, ce passage y sera surligné."));
    }
    if (z.kind === "keep" && z.text != null && !lockedAt(z.page)) {
      const area = el("textarea", { class: "read-text", "aria-label": `Texte lu de la ${name.toLowerCase()}`, spellcheck: "true" });
      area.value = z.text;
      out.append(area, el("div", { class: "row" },
        el("button", { type: "button", class: "small primary", onclick: async () => {
          try { await api("PUT", `${url}/text`, { text: area.value, validated: true }); toast("Passage validé : il rejoint le texte du document."); await refreshReading(); }
          catch (e) { toast(e.message, "error"); }
        } }, z.validated ? "Enregistrer la correction" : "Valider ce texte"),
        el("span", { class: "tiny muted" }, "Comparez avec l'image, surtout les chiffres.")));
    }
    return out;
  }

  // A figure just circled: what it is for, and its description (the user's caption, or the model's).
  function newFigurePanel() {
    const f = newFigure;
    const caption = el("input", { type: "text", id: "figure-caption", maxlength: 300, placeholder: "Ex. : circuit de piste main gauche",
      onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); save(true); } else if (e.key === "Escape") cancel(); } });
    const cancel = () => { newFigure = null; draw(); };
    async function save(withCaption) {
      const text = caption.value.trim();
      if (withCaption && !text) { caption.focus(); return toast("Écrivez une légende, ou faites décrire l'image par le modèle.", "error"); }
      try {
        const res = await post(`/documents/${c.id}/zones`, { page: f.page, kind: "figure", purpose: f.purpose, ...f.z, text: withCaption ? text : null });
        newFigure = null;
        toast(withCaption ? `Image ajoutée${res.proposed_to ? " : elle sera proposée aux cartes déjà faites qu'elle illustre, dans la relecture" : ""}.`
          : "Description demandée au modèle : vous la vérifierez ici.");
        await refreshReading();
      } catch (e) { toast(e.message, "error"); }
    }
    return el("section", { class: "panel stack-tight figure-new", "aria-label": `Nouvelle image, page ${f.page}` },
      el("strong", {}, "Nouvelle image"),
      el("div", { class: "row" }, el("span", { class: "small" }, "À quoi sert-elle ?"), purposeChips(f.purpose, (key) => { f.purpose = key; draw(); })),
      el("p", { class: "tiny muted" }, PURPOSES.find(([k]) => k === f.purpose)[2]),
      el("label", { class: "small", for: "figure-caption" }, f.purpose === "illustrate"
        ? "Ce qu'elle montre, en quelques mots : le modèle s'en sert pour choisir les cartes qu'elle illustre."
        : "Sa description : ce qu'il faut en retenir. Tapez-la, ou laissez le modèle la rédiger (vous la vérifierez)."),
      caption,
      el("div", { class: "row" },
        el("button", { type: "button", class: "primary small", onclick: () => save(true) }, "Enregistrer avec cette légende"),
        el("button", { type: "button", class: "small", onclick: () => save(false) }, "Faire décrire par le modèle"),
        el("span", { class: "spacer" }),
        el("button", { type: "button", class: "small quiet", onclick: cancel }, "Annuler")));
  }

  // A figure of this page: what it is for, its description to check, its state.
  function figureCard(z, i) {
    const name = `Image ${i + 1}`;
    const url = `/documents/${c.id}/zones/${z.id}`;
    const busy = ["waiting", "running"].includes(z.job);
    const locked = lockedAt(z.page);
    const out = el("div", { class: "panel stack-tight figure", role: "group", "aria-label": `${name}, page ${z.page}` },
      el("div", { class: "row" }, el("strong", {}, name),
        z.job ? el("span", { class: `tag${z.job === "failed" ? " warn-tag" : ""}` }, FIGURE_JOB[z.job]) : null,
        z.text != null ? el("span", { class: `tag${z.validated ? "" : " warn-tag"}` }, z.validated ? "validée" : "à valider") : null,
        el("span", { class: "spacer" }),
        locked ? null : el("button", { type: "button", class: "small quiet danger", onclick: async () => {
          if (z.text != null && !confirm("Retirer cette image et sa description ?")) return;
          try { await del(url); await refreshReading(); } catch (e) { toast(e.message, "error"); }
        } }, "Retirer")),
      el("div", { class: "row" }, purposeChips(z.purpose, async (key) => {
        try {
          const res = await put(`${url}/purpose`, { purpose: key });
          if (res.changed) toast(key === "illustrate" ? "L'image illustre le texte : sa description ne donne plus de cartes." : "Sa description donnera aussi ses propres cartes.");
          await refreshReading();
        } catch (e) { toast(e.message, "error"); }
      }, !!locked || busy)),
      z.job === "failed" ? failureNote(z, "La description") : null);
    if (z.text != null && !locked) {
      const area = el("textarea", { class: "read-text figure-text", rows: 2, "aria-label": `Description de l'${name.toLowerCase()}`, spellcheck: "true" });
      area.value = z.text;
      out.append(area, el("div", { class: "row" },
        el("button", { type: "button", class: `small${z.validated ? "" : " primary"}`, onclick: async () => {
          try {
            const res = await put(`${url}/text`, { text: area.value, validated: true });
            toast(`${name} validée.${res?.proposed_to ? " Elle sera proposée aux cartes déjà faites qu'elle illustre, dans la relecture." : ""}`);
            await refreshReading();
          } catch (e) { toast(e.message, "error"); }
        } }, z.validated ? "Enregistrer la correction" : "Valider cette description"),
        z.validated ? null : el("span", { class: "tiny muted" }, "Vérifiez ce que le modèle a vu : il peut mal suivre une flèche.")));
    }
    return out;
  }

  // The text of the page read by the model: checked here, beside the image, then validated.
  function pageTextPanel(read, locked) {
    const k = n;
    const url = `/documents/${c.id}/pages/${k}/text`;
    const area = el("textarea", { class: "read-text reader-text", "aria-label": `Texte lu de la page ${k}`, spellcheck: "true", disabled: !!locked,
      oninput: () => typed.set(k, area.value) });
    area.value = typed.get(k) ?? read.text;
    const save = async (next) => {
      try {
        await put(url, { text: area.value, validated: true });
        typed.delete(k);
        toast(read.validated ? "Correction enregistrée." : `Page ${k} validée : son texte rejoint le document.`);
        await refreshReading();
        if (next) go(toCheck(reading, k + 1, partOf(k)?.pages[1] ?? total) || k + 1);
      } catch (e) { toast(e.message, "error"); }
    };
    const nextToCheck = toCheck(reading, k + 1, partOf(k)?.pages[1] ?? total);
    return el("section", { class: "panel stack-tight reader-read", "aria-label": `Texte lu de la page ${k}` },
      el("div", { class: "row" }, el("strong", {}, "Texte lu par le modèle"),
        el("span", { class: `tag${read.validated ? "" : " warn-tag"}` }, read.validated ? "validé" : "à vérifier"),
        read.edited ? el("span", { class: "tag" }, "corrigé") : null),
      read.validated ? null : el("p", { class: "tiny muted" }, "Comparez avec l'image, surtout les chiffres, les unités et les noms propres : seul un texte validé sert aux cartes."),
      area,
      locked ? null : el("div", { class: "row" },
        read.validated ? el("button", { type: "button", class: "small", onclick: () => save(false) }, "Enregistrer la correction")
          : el("button", { type: "button", class: "primary small", id: "reader-validate", onclick: () => save(true) },
            nextToCheck ? "Valider et page suivante à vérifier →" : "Valider ce texte"),
        read.validated || !nextToCheck ? null : el("button", { type: "button", class: "small", onclick: () => save(false) }, "Valider"),
        el("span", { class: "spacer" }),
        el("button", { type: "button", class: "small quiet", onclick: async () => {
          if (!confirm("Faire relire la page par le modèle ? Le texte actuel et vos corrections seront remplacés.")) return;
          typed.delete(k);
          try { await post(`/documents/${c.id}/reading`, { pages: [k] }); await refreshReading(); } catch (e) { toast(e.message, "error"); }
        } }, "Relire avec le modèle")));
  }

  // The pages of the part still without text, read at once; the texts left to check, one click away.
  function partReading(part, only) {
    if (!part || only) return null;
    const unread = [], running = [];
    for (let k = part.pages[0]; k <= part.pages[1]; k++) {
      const q = data.pages[k - 1], r = reading.pages[k];
      if (!q?.needs_ocr || rules.pages[k] === "exclude" || r?.text != null) continue;
      (["waiting", "running"].includes(r?.job) ? running : unread).push(k);
    }
    const check = toCheck(reading, part.pages[0], part.pages[1]);
    const toValidate = Object.entries(reading.pages).filter(([k, e]) => Number(k) >= part.pages[0] && Number(k) <= part.pages[1] && e.text != null && !e.validated).length;
    if (!unread.length && !running.length && !toValidate) return null;
    const locked = lockedAt(n);
    return el("div", { class: "row small reader-todo" },
      unread.length ? el("span", {}, plural(unread.length, "page sans texte", "pages sans texte"), " dans cette partie") : null,
      unread.length && !locked ? el("button", { type: "button", class: "small", id: "reader-read-part", onclick: async (e) => {
        if (unread.length > 10 && !confirm(`Le modèle lit environ une page toutes les 25 s : ${unread.length} pages prendront environ ${Math.ceil(unread.length * 25 / 60)} min. Les lancer ?`)) return;
        e.target.disabled = true;
        try { await post(`/documents/${c.id}/reading`, { pages: unread }); toast(`${plural(unread.length, "page", "pages")} en lecture.`); await refreshReading(); }
        catch (err) { toast(err.message, "error"); e.target.disabled = false; }
      } }, unread.length === 1 ? "La lire" : `Les lire (${unread.length})`) : null,
      running.length ? el("span", { class: "muted" }, plural(running.length, "page en lecture", "pages en lecture")) : null,
      toValidate ? el("span", {}, plural(toValidate, "texte à vérifier", "textes à vérifier")) : null,
      check && check !== n ? el("button", { type: "button", class: "small", onclick: () => go(check) }, `Aller à la page ${check}`) : null);
  }

  async function endOfPart(part, slot) {
    const fresh = (await get(`/documents/${c.id}/parts`).catch(() => [])).find((x) => x.no === part.no);
    if (!fresh) return toast("Le document est en cours de découpage : réessayez dans un instant.", "error");
    if (fresh.state === "prepare") return toast(fresh.to_validate ? `Il reste ${plural(fresh.to_validate, "texte lu", "textes lus")} à valider dans cette partie.` : "Des pages de cette partie sont encore en lecture.", "error");
    if (!["ready", "changed", "aside"].includes(fresh.state)) return toast(`« ${fresh.name} » : ${(PART_STATE[fresh.state] || [fresh.state])[0].toLowerCase()}.`);
    generateForm(c, fresh, await get("/profiles").catch(() => []), slot, false);
  }

  function draw() {
    const p = data.pages[n - 1];
    const part = partOf(n);
    const locked = lockedAt(n);
    const read = reading.pages[n];
    const only = markedOnly(part);
    const ruleZones = rules.zones.filter((z) => z.page === n);
    const modelZones = reading.zones.filter((z) => z.page === n && z.kind !== "figure");
    const figures = reading.zones.filter((z) => z.page === n && z.kind === "figure");
    const excluded = rules.pages[n] === "exclude";

    const overlay = el("div", { class: "prep-overlay reader-overlay" });
    if (!excluded) overlay.append(keepVeil(p, rules, reading, newFigure?.page === n ? [newFigure.z] : []) || "");
    ruleZones.forEach((z) => {
      if (!["keep", "important", "exclude"].includes(z.mode)) return;
      overlay.append(box(el("div", { class: `prep-zone ${z.mode}` },
        el("span", { class: "zone-label" }, { keep: "gardée", important: "importante", exclude: "exclue" }[z.mode]),
        locked ? null : el("button", { type: "button", class: "zone-remove", "aria-label": "Retirer la zone", onclick: (e) => {
          e.stopPropagation(); rules.zones.splice(rules.zones.indexOf(z), 1); changed();
        } }, "×")), z, p));
    });
    modelZones.forEach((z, i) => overlay.append(box(el("div", { class: `prep-zone ${z.kind}` },
      el("span", { class: "zone-label" }, `${INTEREST[z.kind]} ${i + 1}`)), z, p)));
    figures.forEach((z, i) => overlay.append(box(el("div", { class: "prep-zone describe" }, el("span", { class: "zone-label" }, `image ${i + 1}`)), z, p)));
    if (newFigure && newFigure.page !== n) newFigure = null;
    if (newFigure) overlay.append(box(el("div", { class: "prep-zone describe drawing" }, el("span", { class: "zone-label" }, "nouvelle image")), newFigure.z, p));
    drawing(overlay, p);
    document.body.classList.toggle("prep-drawing", tool() !== "none" && !locked);

    const pageInput = el("input", { type: "number", id: "reader-page", class: "page-input", min: 1, max: total, value: n, "aria-label": "Page",
      onchange: (e) => go(Math.floor(Number(e.target.value)) || n) });
    const slider = el("input", { type: "range", class: "reader-slider", min: 1, max: total, value: n, "aria-label": "Aller à la page",
      onchange: (e) => go(Number(e.target.value)) });
    const nav = el("div", { class: "row reader-nav" },
      el("button", { type: "button", id: "reader-prev", disabled: n === 1, onclick: () => go(n - 1), "aria-label": "Page précédente" }, "←"),
      el("span", { class: "small" }, "Page"), pageInput, el("span", { class: "small muted" }, `/ ${total}`),
      el("button", { type: "button", id: "reader-next", disabled: n === total, onclick: () => go(n + 1), "aria-label": "Page suivante" }, "→"),
      slider, status);

    const tools = el("div", { class: "row reader-tools" },
      el("span", { class: "small" }, "Entourer :"),
      el("div", { class: "chips", role: "group", "aria-label": "Ce que fait une zone entourée" }, READER_TOOLS.map(([key, label]) =>
        el("button", { type: "button", class: `chip${tool() === key ? " active-chip" : ""}`, "aria-pressed": String(tool() === key),
          title: { keep: "Seul ce qui est entouré compte sur la page", important: "Tout reste ; l'entouré est couvert en priorité par les cartes",
            figure: "Une image à mettre sur les cartes, sous la réponse", none: "Lire seulement (sur téléphone, glissez pour tourner la page)" }[key],
          onclick: () => { readerTool = key; draw(); } }, label))),
      el("span", { class: "spacer" }),
      locked ? null : el("button", { type: "button", class: "small", onclick: () => {
        const y = p.read ? 10 : 0;
        if (rules.cuts.some((x) => x.page === n && x.cut && x.y <= y + 1) || (p.parts || []).some((x) => x.top)) return toast(`Une partie commence déjà en haut de la page ${n}.`, "error");
        const name = prompt("Nom de la nouvelle partie (et de son sous-paquet) :", "");
        if (name == null) return;
        rules.cuts.push({ page: n, y, cut: true, name: name.trim().replace(/\s+/g, " ").slice(0, 100), marked_only: only || undefined });
        toast(`Nouvelle partie à partir de la page ${n}.`);
        changed();
      } }, "Nouvelle partie ici"),
      locked ? null : el("button", { type: "button", class: "small quiet", onclick: () => {
        if (excluded) delete rules.pages[n]; else rules.pages[n] = "exclude";
        changed();
      } }, excluded ? "Réintégrer la page" : "Exclure la page"));

    const partLine = part ? el("div", { class: "row reader-part" },
      el("strong", {}, part.name), el("span", { class: "small muted" }, pagesOf(part)),
      part.aside ? el("span", { class: "tag" }, "hors plan") : null,
      el("label", { class: "row small check" }, el("input", { type: "checkbox", id: "marked-only", checked: only, disabled: !!locked, onchange: (e) => {
        partRule(part, true).marked_only = e.target.checked;
        changed();
      } }), "Seulement ce que j'entoure")) : null;

    const notes = [
      locked ? el("p", { class: "small warn" }, `Page en lecture seule : ${locked}.`) : null,
      excluded ? el("p", { class: "small warn" }, "Page exclue : rien n'en sort.") : null,
      only && !excluded ? el("p", { class: "small muted" }, "Dans cette partie, seul ce que vous entourez avec « Garder » donne des cartes.") : null,
      p.needs_ocr && !only && !excluded && read?.text == null && !["waiting", "running"].includes(read?.job)
        ? el("div", { class: "row small" }, el("span", {}, "Page sans texte : le modèle doit la lire pour qu'elle compte (ou entourez ce qui vous intéresse)."),
          locked ? null : el("button", { type: "button", class: "small", onclick: async () => {
            try { await post(`/documents/${c.id}/reading`, { pages: [n] }); await refreshReading(); } catch (e) { toast(e.message, "error"); }
          } }, "Lire avec le modèle")) : null,
      ["waiting", "running"].includes(read?.job) ? el("p", { class: "small muted" }, read.job === "waiting" ? "Lecture de la page en attente…" : "Lecture de la page en cours…") : null,
      read?.job === "failed" ? failureNote({ ...read, page: n }, "La lecture") : null,
    ];
    const last = part && n === part.pages[1];
    const slot = el("div", { class: "part-add" });
    const end = last ? el("div", { class: "panel row reader-end" },
      el("span", {}, "Fin de « ", el("strong", {}, part.name), " »."),
      el("span", { class: "spacer" }),
      el("button", { type: "button", class: "primary small", onclick: () => endOfPart(part, slot) }, "Générer cette partie")) : null;

    clear(root,
      el("div", { class: "reader-bar panel stack-tight" }, nav, partLine, partReading(part, only), tools),
      ...notes,
      el("div", { class: `reader-duo${read?.text != null && !excluded ? " with-text" : ""}` },
        el("div", { class: `prep-sheet reader-sheet${excluded ? " out" : ""}` },
          el("img", { src: src(n), alt: `Page ${n}`, class: "prep-img", width: 1440, height: Math.round(1440 * p.height / p.width) }), overlay),
        read?.text != null && !excluded && !["waiting", "running"].includes(read.job) ? pageTextPanel(read, locked) : null),
      newFigure ? newFigurePanel() : null,
      ...figures.map(figureCard),
      ...modelZones.map(interestPanel),
      end, slot,
      el("div", { class: "row reader-foot" },
        el("button", { type: "button", disabled: n === 1, onclick: () => go(n - 1) }, "← Page précédente"),
        el("span", { class: "spacer" }),
        el("button", { type: "button", class: "primary", disabled: n === total, onclick: () => go(n + 1) }, "Page suivante →")));
    if (n < total) new Image().src = src(n + 1);  // ready when the page is turned
  }

  keyHandler = (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey || ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
    if (e.key === "ArrowRight" || e.key === "PageDown" || (e.key === " " && !e.shiftKey)) go(n + 1);
    else if (e.key === "ArrowLeft" || e.key === "PageUp" || (e.key === " " && e.shiftKey)) go(n - 1);
    else return;
    e.preventDefault();
  };
  document.addEventListener("keydown", keyHandler);
  draw();
  if (reading.active) poll(refreshReading, 3000);
  if (c.page == null) history.replaceState(null, "", `#/doc/${c.id}/read/${n}`);
  return [el("h2", { id: "reader-title" }, "Lire"), root];
}

// Preparation: the pages as images, what the extraction did drawn over them, and the user's corrections
// (exclude or force in a page; draw zones to exclude, to keep only, or to restore). Saved rules re-chunk.
let prepTool = null;  // the tool the preparation opens with (from "Ajouter une partie")
// The entry of the table of contents clicked last: the current one until the user scrolls by himself.
let tocPinned = null;
const unpinToc = () => { tocPinned = null; };
addEventListener("wheel", unpinToc, { passive: true });
addEventListener("touchmove", unpinToc, { passive: true });
addEventListener("keydown", (e) => { if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(e.key)) unpinToc(); });
addEventListener("hashchange", unpinToc);
let prepScroll = null;  // the place it opens at (a heading of another part, from the table of contents)
const PREP_MODES = [
  ["view", "Consulter"],
  ["exclude", "Exclure une zone"],
  ["keep", "Ne garder que"],
  ["restore", "Réintégrer une zone"],
  ["describe", "Décrire un schéma"],
  ["occlude", "Cacher les étiquettes"],
  ["parts", "Parties"],
];
const PAGE_REASONS = { toc: "sommaire", blank: "page vide", user: "exclue par vous" };
const READ_JOB = { waiting: "lecture en attente", running: "lecture en cours…", failed: "lecture échouée" };
const FIGURE_JOB = { waiting: "description en attente", running: "description en cours…", failed: "description échouée" };
const OCCLUSION_JOB = { waiting: "repérage en attente", running: "repérage en cours…", failed: "repérage échoué" };

// Why a reading by the model failed (`what`: "La lecture"…): its error, the attempts, what it likely means, and the last
// answer the model gave, as text (it comes from the model).
function failureNote(e, what) {
  const f = e.failure || {};
  const error = e.error || "";
  const why = error.startsWith("réservation expirée") ? "Le worker n'a pas rendu de résultat à temps : il s'est peut-être arrêté, ou le modèle est trop lent pour cette page."
    : error.startsWith("moteur") ? "Le moteur du modèle a renvoyé une erreur (modèle absent, mémoire insuffisante…). Le journal du worker en dit plus."
      : f.done_reason === "length" ? "Le modèle a atteint la longueur maximale de réponse sans finir : la page est peut-être très dense, ou il s'est mis à répéter le même passage."
        : error.includes("n'est pas du JSON") && f.answer ? "La réponse s'arrête au milieu : le modèle s'est sans doute mis à répéter la même chose, et le moteur l'a interrompu. Relancez la lecture, ou entourez les passages utiles avec « Garder »."
        : error.startsWith("résultat invalide") ? "Le modèle a répondu, mais pas dans la forme attendue."
          : null;
  return el("div", { class: "failure stack-tight" },
    el("p", { class: "small warn" }, `${what} a échoué${f.attempts > 1 ? ` après ${f.attempts} essais` : ""} : ${error}`),
    why ? el("p", { class: "small muted" }, why) : null,
    f.answer != null ? el("details", { class: "small model-answer" },
      el("summary", {}, `Dernière réponse du modèle${f.output_tokens ? ` (${f.output_tokens} tokens)` : ""}`),
      f.answer.trim() ? el("pre", {}, f.answer) : el("p", { class: "muted" }, "Réponse vide.")) : null);
}
let failuresOpen = false;  // the list of the readings that failed, open (from a card that links to it)
const DECISION_LABEL = { repeated: "en-tête ou pied de page répété", page_number: "numéro de page", user: "zone exclue par vous",
  unmarked: "hors des zones gardées (seul ce que vous entourez compte dans cette partie)" };

async function prepareSection(c) {
  if (["uploaded", "extracting"].includes(c.status)) {
    return [el("h2", {}, "Préparation"), el("div", { class: "empty" }, "Découpage en cours… la préparation s'affichera ensuite.")];
  }
  const [data, first] = await Promise.all([get(`/documents/${c.id}/layout`), get(`/documents/${c.id}/reading`)]);
  let reading = first;
  if (!data.pages.length) {
    return [el("h2", {}, "Préparation"), el("div", { class: "empty" }, "Aperçu indisponible : relancez le découpage (section Avancé).")];
  }
  const saved = JSON.stringify(data.rules);
  const rules = JSON.parse(saved);
  rules.cuts ||= [];
  const locked = data.locked;
  // Strict parts: only the pages of the parts being generated are locked (and the pages next to them).
  const busyPages = data.busy_pages || {};
  const lockedAt = (n) => locked || (busyPages[n] ? `la partie « ${busyPages[n]} » est en cours de génération` : null);
  // One part only (#/doc/<id>/prepare/part/<no>): its pages, and the way to the parts next to it.
  const inParts = (data.parts || []).length > 1 ? data.parts : [];
  const at = c.part == null ? -1 : inParts.findIndex((x) => x.no === c.part);
  const span = at >= 0 ? inParts[at] : null;
  const shownPages = span ? data.pages.filter((p) => p.page >= span.pages[0] && p.page <= span.pages[1]) : data.pages;
  // During a generation, the pages without a validated text can still be read; their texts wait for its end.
  const canRead = !data.purged && (!locked || data.status === "generating");
  document.body.classList.remove("prep-drawing");  // left on by a tool, in another document
  let mode = "view";
  const pageNodes = new Map();
  const edits = new Map();  // page → text being corrected, not saved yet

  const dirty = () => JSON.stringify({ ...rules, cuts: rules.cuts.length ? rules.cuts : undefined }) !== saved;
  const save = el("button", { type: "button", class: "primary", disabled: true, onclick: async () => {
    if (edits.size) return toast("Validez ou annulez d'abord les corrections de texte en cours.", "error");  // the masks stay (maskDrafts)
    save.disabled = true;
    try {
      await api("PUT", `/documents/${c.id}/preparation`, rules);
      toast("Règles enregistrées : redécoupage en cours.");
      route();
    } catch (e) { toast(e.message, "error"); refreshBar(); }
  } }, "Enregistrer et redécouper");
  const reset = el("button", { type: "button", class: "quiet", disabled: true, onclick: () => {
    Object.assign(rules, JSON.parse(saved));
    for (const n of pageNodes.keys()) drawPage(n);
    refreshBar();
  } }, "Annuler les changements");
  const changes = el("span", { class: "small muted" });
  const bar = el("div", { class: "bulk-bar prep-bar", hidden: true }, changes, el("span", { class: "spacer" }), reset, save);
  const refreshBar = () => {
    const d = dirty();
    save.disabled = reset.disabled = !d || !!locked;
    bar.hidden = !d;
    const nPages = Object.keys(rules.pages).length, nZones = rules.zones.length;
    const nCuts = rules.cuts.filter((x) => x.page).length;
    drawToc();
    changes.textContent = `${plural(nPages, "règle de page", "règles de page")} · ${plural(nZones, "zone", "zones")}${nCuts ? ` · ${plural(nCuts, "changement de partie", "changements de partie")}` : ""}${d ? " · non enregistré" : ""}`;
  };

  // Large format: the pages across the screen, read at first sight and marked with the same tools (kept between visits).
  const wide = () => document.body.classList.contains("prep-wide");
  // The zoom (50 to 300 %): the width of the pages, sharper images past what the screen needs.
  let zoom = 100;
  try { zoom = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Number(localStorage.getItem("prep-zoom")) || 100)); } catch { /* private mode */ }
  document.body.style.setProperty("--prep-zoom", String(zoom / 100));
  const pageSrc = (n) => {
    const need = (wide() ? 1100 : 700) * zoom / 100 * (window.devicePixelRatio || 1);
    return `/api/documents/${c.id}/pages/${n}/image?w=${need > 1440 ? 2400 : need > 960 ? 1440 : 960}`;
  };
  function setZoom(z, { load = true } = {}) {
    zoom = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Math.round(z / ZOOM_STEP) * ZOOM_STEP));
    document.body.style.setProperty("--prep-zoom", String(zoom / 100));
    slider.value = String(zoom);
    zoomLabel.textContent = `${zoom} %`;
    try { localStorage.setItem("prep-zoom", String(zoom)); } catch { /* private mode */ }
    if (load) for (const img of list.querySelectorAll("img.prep-img")) img.src = pageSrc(Number(img.dataset.page));
  }
  const slider = el("input", { type: "range", id: "prep-zoom", min: ZOOM_MIN, max: ZOOM_MAX, step: ZOOM_STEP, value: zoom,
    "aria-label": "Zoom des pages", oninput: () => setZoom(Number(slider.value), { load: false }), onchange: () => setZoom(Number(slider.value)) });
  const zoomLabel = el("button", { type: "button", class: "small quiet zoom-value", title: "Revenir à 100 %", onclick: () => setZoom(100) }, `${zoom} %`);
  const zoomBox = el("div", { class: "row zoom-box", role: "group", "aria-label": "Zoom" },
    el("button", { type: "button", class: "small", "aria-label": "Dézoomer", onclick: () => setZoom(zoom - 25) }, "−"),
    slider,
    el("button", { type: "button", class: "small", "aria-label": "Zoomer", onclick: () => setZoom(zoom + 25) }, "+"),
    zoomLabel);
  function setWide(on, page) {
    document.body.classList.toggle("prep-wide", on);
    try { localStorage.setItem("prep-wide", on ? "1" : ""); } catch { /* private mode */ }
    for (const n of pageNodes.keys()) drawPage(n);
    drawModes();
    const target = page && pageNodes.get(page);
    if (target) requestAnimationFrame(() => target.scrollIntoView({ block: "start" }));
  }
  try { document.body.classList.toggle("prep-wide", localStorage.getItem("prep-wide") === "1"); } catch { /* private mode */ }

  const modeChips = el("div", { class: "row", role: "group", "aria-label": "Outil", id: "prep-tools" });
  const partsHint = el("p", { class: "small parts-hint", hidden: true },
    "Nouvelle partie : cliquez sur la page, juste au-dessus de la ligne où elle doit commencer (sur une page sans texte, elle commence en haut de la page). "
    + "Dans le sommaire, « + » en commence une à un titre. « Renommer » nomme une partie, × la fusionne avec la précédente. Enregistrez ensuite.");
  function setMode(key) {
    mode = key;
    drawModes();
    document.body.classList.toggle("prep-drawing", mode !== "view");
    document.body.classList.toggle("prep-parts", mode === "parts");
    partsHint.hidden = mode !== "parts";
  }
  const drawModes = () => clear(modeChips, PREP_MODES.map(([key, label]) => el("button", { type: "button", class: "chip",
    "aria-pressed": String(mode === key), disabled: key === "occlude" ? data.purged : !!locked && key !== "view",
    onclick: () => setMode(key) }, label)),
    el("div", { class: "row prep-view-tools" }, zoomBox,
      el("button", { type: "button", class: "chip", id: "prep-wide", "aria-pressed": String(wide()), onclick: () => {
        const visible = [...pageNodes.entries()].find(([, node]) => node.getBoundingClientRect().bottom > 140);
        setWide(!wide(), visible && visible[0]);
      } }, wide() ? "Quitter le grand format" : "Grand format")));
  drawModes();

  const from = el("input", { type: "number", min: 1, max: data.pages.length, id: "keep-from", class: "page-input", placeholder: "1" });
  const to = el("input", { type: "number", min: 1, max: data.pages.length, id: "keep-to", class: "page-input", placeholder: String(data.pages.length) });
  const range = el("div", { class: "row small" }, el("label", { for: "keep-from" }, "Ne garder que les pages"), from,
    el("label", { for: "keep-to" }, "à"), to,
    el("button", { type: "button", class: "small", disabled: !!locked, onclick: () => {
      const a = Number(from.value || 1), b = Number(to.value || data.pages.length);
      if (!(a >= 1 && b >= a && b <= data.pages.length)) return toast("Plage de pages invalide.", "error");
      for (const p of data.pages) {
        if (p.page < a || p.page > b) rules.pages[p.page] = "exclude";
        else if (rules.pages[p.page] === "exclude") delete rules.pages[p.page];
        drawPage(p.page);
      }
      refreshBar();
    } }, "Appliquer"));

  // Big documents: a part every N pages, from the top of the page (pages not read yet included), named after its pages.
  const every = el("input", { type: "number", id: "cut-every", class: "page-input", min: 1, max: data.pages.length, value: 20 });
  const cutEvery = el("div", { class: "row small" }, el("label", { for: "cut-every" }, "Couper toutes les"), every, el("span", {}, "pages"),
    el("button", { type: "button", class: "small", disabled: !!locked, onclick: () => {
      const n = Math.floor(Number(every.value));
      if (!(n >= 1 && n < data.pages.length)) return toast("Indiquez un nombre de pages plus petit que le document.", "error");
      let added = 0;
      const name = (a) => { const b = Math.min(a + n - 1, data.pages.length); return a === b ? `Page ${a}` : `Pages ${a}–${b}`; };
      // the first part too: before any heading (its name: a rule on page 0), or a heading at the top of page 1
      const head = data.pages.flatMap((q) => q.parts || [])[0];
      if (!head || head.auto === null) { if (!rules.cuts.some((x) => x.page === 0)) rules.cuts.push({ page: 0, y: 0, cut: null, name: name(1) }); }
      else if (head.page === 1 && !ruleAt(1, head.y)) { rules.cuts.push({ page: 1, y: head.y, cut: null, name: name(1) }); drawPage(1); }
      for (let page = 1 + n; page <= data.pages.length; page += n) {
        if (lockedAt(page) || lockedAt(page - 1)) continue;
        const y = data.pages[page - 1].read ? 10 : 0;
        if (rules.cuts.some((x) => x.page === page && x.y <= 1 + y)) continue;
        rules.cuts.push({ page, y, cut: true, name: name(page) });
        added += 1;
        drawPage(page);
      }
      refreshBar();
      toast(added ? `${plural(added, "coupure ajoutée", "coupures ajoutées")} : enregistrez pour redécouper.` : "Aucune coupure à ajouter.");
    } }, "Ajouter les coupures"));
  const autoParts = el("label", { class: "row small check" }, el("input", { type: "checkbox", id: "auto-parts", checked: rules.auto_parts !== false,
    disabled: !!locked, onchange: (e) => {
      if (e.target.checked && JSON.parse(saved).auto_parts === undefined) delete rules.auto_parts;
      else rules.auto_parts = e.target.checked;
      refreshBar();
    } }), "Les grands titres créent des parties (enregistrez pour redécouper)");
  const planBox = el("div", { class: "part-add", hidden: true });
  const planRow = el("div", { class: "row small" }, el("span", {}, "Vous connaissez déjà les sujets et leurs pages ?"),
    el("button", { type: "button", class: "small", id: "prep-plan", disabled: !!locked, onclick: () => {
      if (dirty()) return toast("Enregistrez ou annulez d'abord vos changements.", "error");
      planForm(c, planBox);
    } }, "Plan des parties"));

  function pageState(p) {
    const rule = rules.pages[p.page];
    if (rule === "exclude") return { out: true, reason: PAGE_REASONS.user };
    const read = reading.pages[p.page];
    if (read?.text != null) return { out: !read.validated, reason: read.validated ? "lue par le modèle, validée" : "lue par le modèle, à valider" };
    if (rule === "include") return { out: false, reason: "réintégrée par vous" };
    if (p.excluded && p.excluded !== "user") return { out: true, reason: PAGE_REASONS[p.excluded] };
    if (p.needs_ocr) return { out: true, unread: true, reason: "sans texte : à lire par le modèle" };
    return { out: false, reason: "" };
  }

  function drawPage(n) {
    const node = pageNodes.get(n);
    if (!node) return;  // not in the part shown
    const locked = lockedAt(n);
    const p = data.pages[n - 1];
    const state = pageState(p);
    const rule = rules.pages[n];
    let toggle = null;
    const read = reading.pages[n];
    const hasText = read?.text != null;
    if (!locked) {
      if (rule) toggle = el("button", { type: "button", class: "small quiet", onclick: () => { delete rules.pages[n]; drawPage(n); refreshBar(); } }, "Annuler la règle");
      else if (state.out && !hasText && !p.needs_ocr) toggle = el("button", { type: "button", class: "small", onclick: () => { rules.pages[n] = "include"; drawPage(n); refreshBar(); } }, "Réintégrer la page");
      else toggle = el("button", { type: "button", class: "small", onclick: () => { rules.pages[n] = "exclude"; drawPage(n); refreshBar(); } }, "Exclure la page");
    }
    const out = state.out && !hasText && !state.unread;
    const overlay = el("div", { class: "prep-overlay" });
    if (!out && rule !== "exclude") overlay.append(keepVeil(p, rules, reading, occlusionsOn(reading, n)) || "");
    for (const line of p.lines) {
      let cls = null, title = null;
      if (DECISION_LABEL[line.decision]) { cls = `removed ${line.decision}`; title = DECISION_LABEL[line.decision]; }
      else if (line.heading && !state.out) { cls = "heading"; title = `titre de niveau ${line.heading}`; }
      if (!cls) continue;
      overlay.append(box(el("div", { class: `prep-line ${cls}`, title }), line, p));
    }
    rules.zones.forEach((z, i) => {
      if (z.page !== n) return;
      const zone = box(el("div", { class: `prep-zone ${z.mode}` },
        el("span", { class: "zone-label" }, { exclude: "exclue", keep: "gardée seule", restore: "réintégrée", important: "importante" }[z.mode]),
        locked ? null : el("button", { type: "button", class: "zone-remove", "aria-label": "Supprimer la zone", onclick: (e) => {
          e.stopPropagation(); rules.zones.splice(i, 1); drawPage(n); refreshBar();
        } }, "×")), z, p);
      overlay.append(zone);
    });
    for (const marker of partMarkers(p)) overlay.append(marker);
    const figures = zonesOn(reading, n);
    figures.forEach((z, i) => overlay.append(box(el("div", { class: "prep-zone describe" }, el("span", { class: "zone-label" }, `schéma ${i + 1}`)), z, p)));
    const interest = interestOn(reading, n);
    interest.forEach((z, i) => overlay.append(box(el("div", { class: `prep-zone ${z.kind}` }, el("span", { class: "zone-label" }, `${INTEREST[z.kind]} ${i + 1}`)), z, p)));
    const hidden = occlusionsOn(reading, n);
    hidden.forEach((o, i) => overlay.append(box(el("div", { class: "prep-zone occlude" }, el("span", { class: "zone-label" }, `étiquettes cachées ${i + 1}`)), o, p)));
    drawing(overlay, p, n);
    const img = el("img", { src: pageSrc(n), alt: `Page ${n}`, loading: "lazy", class: "prep-img", "data-page": n,
      width: 960, height: Math.round(960 * p.height / p.width) });
    clear(node,
      el("div", { class: "row prep-head" }, el("strong", {}, `Page ${n}`),
        read?.job ? el("span", { class: `tag${read.job === "failed" ? " warn-tag" : ""}`, title: read.error }, READ_JOB[read.job]) : null,
        state.reason ? el("span", { class: `tag${state.out && !state.unread ? " warn-tag" : ""}` }, state.reason) : null,
        p.chunks.length ? el("span", { class: "small muted" }, `morceau${p.chunks.length > 1 ? "x" : ""} ${p.chunks.map((k) => k + 1).join(", ")}`) : null,
        el("span", { class: "spacer" }), wide() ? null : el("button", { type: "button", class: "small quiet", "aria-label": `Agrandir la page ${n}`,
          onclick: () => setWide(true, n) }, "Agrandir"), readButton(n, read, rule), toggle),
      read?.job === "failed" ? failureNote(read, "La lecture") : null,
      el("div", { class: hasText ? "prep-read" : "" },
        el("div", { class: "prep-view" }, el("div", { class: `prep-sheet${out ? " out" : ""}` }, img, overlay)),
        hasText ? pageEditor(n, read) : null),
      ...figures.map(figurePanel), ...interest.map(interestPanel), ...hidden.map(occlusionPanel));
  }

  // Parts: where they start (level-1 headings, or the user's cuts), saved or not yet. A cut points at the first line at or
  // below its `y`; on a page read by the model, at its first block (y 10).
  const near = (a, b) => Math.abs(a - b) <= 1;
  const ruleAt = (page, y) => rules.cuts.find((x) => x.page === page && near(x.y, y));
  const partNo = (part) => (inParts.findIndex((x) => x.no === part.no) + 1) || part.no + 1;
  // What can be done to a part starting on page `page` (the markers on the page and the table of contents share it).
  function partOps(part, page) {
    const first = part.auto === null;
    const rule = first ? rules.cuts.find((x) => x.page === 0) : ruleAt(page, part.y);
    return {
      first, rule, name: rule?.name || part.name, merged: rule?.cut === false, user: part.auto === false, aside: !!rule?.aside,
      setAside: (v) => {
        if (rule) rule.aside = v;
        else rules.cuts.push(first ? { page: 0, y: 0, cut: null, name: "", aside: v } : { page, y: part.y, cut: null, name: "", aside: v });
      },
      setName: (v) => {
        if (first) { if (rule) rule.name = v; else rules.cuts.push({ page: 0, y: 0, cut: null, name: v }); }
        else if (rule) rule.name = v;
        else rules.cuts.push({ page, y: part.y, cut: null, name: v });
      },
      merge: () => {  // with the part before: a cut of the user's goes, a heading's part is merged away
        if (part.auto === false) rules.cuts.splice(rules.cuts.indexOf(rule), 1);
        else if (rule) { rule.cut = false; rule.name = ""; }
        else rules.cuts.push({ page, y: part.y, cut: false, name: "" });
      },
      unmerge: () => rules.cuts.splice(rules.cuts.indexOf(rule), 1),
    };
  }
  const pendingCuts = (p) => rules.cuts.filter((x) => x.page === p.page && x.cut && !(p.parts || []).some((s) => near(s.y, x.y)));
  const partLocked = (page) => locked || lockedAt(page) || lockedAt(page - 1);  // a part starting here: the one before changes too
  const askName = (current) => {
    const name = prompt("Nom de la partie (et de son sous-paquet) :", current);
    return name == null ? null : name.trim().replace(/\s+/g, " ").slice(0, 100);
  };
  // A new part from this line (y: its middle; 0: the top of a page without text), named after it.
  function addCut(page, y, name = "") {
    if (ruleAt(page, y) || (data.pages[page - 1].parts || []).some((s) => near(s.y, y))) return false;
    rules.cuts.push({ page, y, cut: true, name: name.slice(0, 100) });
    drawPage(page);
    refreshBar();
    return true;
  }

  function partMarkers(p) {
    const locked = partLocked(p.page);
    const out = [];
    const marker = (y, label, cls, actions) => {
      const top = p.read ? 0 : Math.max(0, y - 9);
      const node = box(el("div", { class: `part-cut ${cls}` }, el("span", { class: "part-label" }, label, ...actions)),
        { x0: 0, x1: p.width, y0: top, y1: top + 1 }, p);
      return node;
    };
    const rename = (current, set) => locked ? null : el("button", { type: "button", class: "part-action", onclick: (e) => {
      e.stopPropagation();
      const name = askName(current);
      if (name == null) return;
      set(name);
      drawPage(p.page);
      refreshBar();
    } }, "Renommer");
    const remove = (title, fn) => locked ? null : el("button", { type: "button", class: "part-action", "aria-label": title, title, onclick: (e) => {
      e.stopPropagation(); fn(); drawPage(p.page); refreshBar();
    } }, "×");
    const asideButton = (ops) => locked ? null : el("button", { type: "button", class: "part-action", onclick: (e) => {
      e.stopPropagation(); ops.setAside(!ops.aside); drawPage(p.page); refreshBar();
    } }, ops.aside ? "Dans le plan" : "Hors plan");
    for (const part of p.parts || []) {
      const ops = partOps(part, p.page);
      if (ops.merged) {
        out.push(marker(part.y, `Fusionnée avec la partie précédente : ${part.name}`, "merged", [remove("Garder cette partie", ops.unmerge)]));
        continue;
      }
      out.push(marker(part.y, `Partie ${partNo(part)} : ${ops.name}${ops.aside ? " (hors plan)" : ""}`, `${ops.user ? "user" : ""}${ops.aside ? " aside" : ""}`,
        [rename(ops.name, ops.setName), asideButton(ops), ops.first ? null : remove("Fusionner avec la partie précédente", ops.merge)]));
    }
    for (const rule of pendingCuts(p)) {
      out.push(marker(rule.y, `Nouvelle partie${rule.name ? ` : ${rule.name}` : ""} (après enregistrement)`, "pending",
        [rename(rule.name, (v) => { rule.name = v; }), remove("Retirer cette coupure", () => rules.cuts.splice(rules.cuts.indexOf(rule), 1))]));
    }
    return out;
  }

  function readButton(n, read, rule) {
    const locked = lockedAt(n);
    if ((locked && !(canRead && !read?.validated)) || rule === "exclude" || ["waiting", "running"].includes(read?.job)) return null;
    const again = read?.text != null;
    return el("button", { type: "button", class: `small${again ? " quiet" : ""}`, onclick: async () => {
      if (again && !confirm("Relire cette page ? Le texte actuel et vos corrections seront remplacés.")) return;
      edits.delete(n);
      await startReading([n]);
    } }, again ? "Relire avec le modèle" : "Lire avec le modèle");
  }

  // A text read by the model (a page, or a figure), corrected then validated by the user. `key`: page number or "z<id>".
  function textEditor(key, read, { url, remove, label, hint, removeLabel, removeAsk, done }) {
    const n = Number(String(key).startsWith("z") ? read.page : key);
    const locked = lockedAt(n);
    const area = el("textarea", { class: "read-text", "aria-label": label, disabled: !!locked, spellcheck: "true" });
    area.value = edits.get(key) ?? read.text;
    const ok = el("button", { type: "button", class: "small primary", onclick: async () => {
      try {
        const res = await api("PUT", url, { text: area.value, validated: true });
        edits.delete(key);
        await refreshReading();
        toast(typeof done === "function" ? done(res) : done);
      } catch (e) { toast(e.message, "error"); }
    } }, read.validated ? "Enregistrer la correction" : "Valider ce texte");
    const undo = el("button", { type: "button", class: "small quiet", onclick: () => { edits.delete(key); drawPage(n); } }, "Annuler");
    const refresh = () => { ok.disabled = read.validated && !edits.has(key); undo.hidden = !edits.has(key); };
    area.addEventListener("input", () => { if (area.value === read.text) edits.delete(key); else edits.set(key, area.value); refresh(); });
    refresh();
    return el("div", { class: "stack-tight" },
      el("p", { class: "tiny muted" }, hint),
      area,
      locked ? null : el("div", { class: "row" }, ok, undo, el("span", { class: "spacer" }),
        el("button", { type: "button", class: "small quiet danger", onclick: async () => {
          if (!confirm(removeAsk)) return;
          try { await del(remove); edits.delete(key); await refreshReading(); } catch (e) { toast(e.message, "error"); }
        } }, removeLabel)));
  }

  const pageEditor = (n, read) => textEditor(n, read, {
    url: `/documents/${c.id}/pages/${n}/text`, remove: `/documents/${c.id}/pages/${n}/text`, label: `Texte lu de la page ${n}`,
    hint: "Comparez avec l'image, surtout les chiffres. # = titre, ## = sous-titre, une ligne vide sépare les paragraphes, <mark>…</mark> entoure un passage surligné.",
    removeLabel: "Retirer ce texte", removeAsk: "Retirer le texte lu de cette page ?", done: `Page ${n} validée : son texte rejoint le document.` });

  // Figures: zones drawn by the user, described by the model; the description is added to the page's text.
  const zonesOn = (r, n) => r.zones.filter((z) => z.page === n && (z.kind || "figure") === "figure");
  // Zones circled in the reader on a page read by the model: a passage kept alone (its text checked like a page's), or an
  // important one (found in the page's text, nothing to check).
  const interestOn = (r, n) => r.zones.filter((z) => z.page === n && z.kind && z.kind !== "figure");
  function interestPanel(z, i) {
    const name = `Zone ${INTEREST[z.kind]} ${i + 1}`;
    const url = `/documents/${c.id}/zones/${z.id}`;
    const locked = lockedAt(z.page);
    const panel = el("div", { class: "panel stack-tight interest", "aria-label": `${name}, page ${z.page}`, role: "group" },
      el("div", { class: "row" }, el("strong", {}, name),
        z.job ? el("span", { class: `tag${z.job === "failed" ? " warn-tag" : ""}` }, READ_JOB[z.job]) : null,
        z.kind === "important" && z.found != null ? el("span", { class: `tag${z.found ? "" : " warn-tag"}` },
          z.found ? "retrouvée dans le texte de la page" : "introuvable dans le texte de la page") : null,
        el("span", { class: "spacer" }),
        locked ? null : el("button", { type: "button", class: "small quiet danger", onclick: async () => {
          try { await del(url); await refreshReading(); } catch (e) { toast(e.message, "error"); }
        } }, "Retirer")),
      z.job === "failed" ? failureNote(z, "La lecture") : null);
    if (z.kind === "keep" && z.text != null) {
      panel.append(textEditor(`z${z.id}`, z, { url: `${url}/text`, remove: url, label: `Texte lu de la ${name.toLowerCase()}, page ${z.page}`,
        hint: "Seuls les passages gardés de cette page rejoignent le document. Comparez avec l'image, surtout les chiffres.",
        removeLabel: "Retirer cette zone", removeAsk: "Retirer cette zone et son texte ?", done: `${name} validée : son texte rejoint le document.` }));
    }
    return panel;
  }

  async function addFigure(z) {
    try {
      await post(`/documents/${c.id}/zones`, z);
      toast("Description demandée au modèle.");
      await refreshReading();
    } catch (e) { toast(e.message, "error"); }
  }

  function figurePanel(z, i) {
    const name = `Schéma ${i + 1}`;
    const url = `/documents/${c.id}/zones/${z.id}`;
    const busy = ["waiting", "running"].includes(z.job);
    const locked = lockedAt(z.page);
    return el("div", { class: "panel stack-tight figure", "aria-label": `${name}, page ${z.page}`, role: "group" },
      el("div", { class: "row" }, el("strong", {}, name),
        z.job ? el("span", { class: `tag${z.job === "failed" ? " warn-tag" : ""}` }, FIGURE_JOB[z.job]) : null,
        z.text != null ? el("span", { class: `tag${z.validated ? "" : " warn-tag"}` }, z.validated ? "validé" : "à valider") : null,
        el("span", { class: "spacer" }),
        locked || busy ? null : el("button", { type: "button", class: "small quiet", onclick: async () => {
          if (z.text != null && !confirm("Décrire à nouveau ? Le texte actuel et vos corrections seront remplacés.")) return;
          edits.delete(`z${z.id}`);
          try { await post(`${url}/reading`); await refreshReading(); } catch (e) { toast(e.message, "error"); }
        } }, z.text != null ? "Décrire à nouveau" : "Décrire"),
        locked || z.text != null ? null : el("button", { type: "button", class: "small quiet danger", onclick: async () => {
          try { await del(url); await refreshReading(); } catch (e) { toast(e.message, "error"); }
        } }, "Retirer")),
      el("div", { class: "row" }, purposeChips(z.purpose, async (key) => {
        try { await put(`${url}/purpose`, { purpose: key }); await refreshReading(); } catch (e) { toast(e.message, "error"); }
      }, !!locked || busy), el("span", { class: "tiny muted" }, PURPOSES.find(([k]) => k === z.purpose)?.[2] || "")),
      z.job === "failed" ? failureNote(z, "La description") : null,
      z.text != null ? textEditor(`z${z.id}`, z, { url: `${url}/text`, remove: url, label: `Description du ${name.toLowerCase()}, page ${z.page}`,
        hint: "Vérifiez les valeurs et les liens entre les éléments : le modèle peut mal suivre une flèche. Ce texte s'ajoute à celui de la page.",
        removeLabel: "Retirer ce schéma", removeAsk: "Retirer ce schéma et sa description ?", done: (res) => `${name} validé : sa description s'ajoute à la page ${z.page}.`
          + (res?.proposed_to ? ` Le modèle cherche, parmi ${plural(res.proposed_to, "carte déjà faite", "cartes déjà faites")} de cette page, celles qu'il illustre : il vous sera proposé dans la relecture.` : "") }) : null);
  }

  // Figures whose labels are hidden (Image Occlusion): the model proposes the masks, the user corrects and validates them.
  const occlusionsOn = (r, n) => r.occlusions.filter((o) => o.page === n);

  async function addKept({ page, x0, y0, x1, y1 }) {  // as in the reader
    try {
      await post(`/documents/${c.id}/zones`, { page, kind: "keep", x0, y0, x1, y1 });
      toast("Lecture du passage demandée au modèle.");
      await refreshReading();
    } catch (e) { toast(e.message, "error"); }
  }
  async function addOcclusion(z) {
    try {
      await post(`/documents/${c.id}/occlusions`, z);
      toast("Repérage des étiquettes demandé au modèle.");
      await refreshReading();
    } catch (e) { toast(e.message, "error"); }
  }

  function occlusionPanel(o, i) {
    const name = `Étiquettes cachées ${i + 1}`;
    const url = `/occlusions/${o.id}`;
    const busy = ["waiting", "running"].includes(o.job);
    const fixed = o.anki_state !== "none" || data.purged;
    const act = async (fn, done) => {
      try { await fn(); maskDrafts.delete(o.id); if (done) toast(done); await refreshReading(); await c.refreshFiche(reading.occlusions); }
      catch (e) { toast(e.message, "error"); }
    };
    const again = fixed || busy ? null : el("button", { type: "button", class: "small quiet", onclick: () => {
      if (o.masks?.length && !confirm("Proposer à nouveau ? Les caches actuels seront remplacés.")) return;
      act(() => post(`${url}/locate`));
    } }, o.masks ? "Proposer à nouveau" : "Proposer des caches");
    const byHand = o.masks || fixed ? null : el("button", { type: "button", class: "small quiet",
      onclick: () => act(() => api("PUT", url, { masks: [], title: o.title, hide_all: o.hide_all, validated: false })) }, "Placer les caches moi-même");
    const remove = fixed ? null : el("button", { type: "button", class: "small quiet danger", onclick: () => {
      if (o.masks?.length && !confirm("Retirer ce schéma et ses caches ?")) return;
      act(() => del(url));
    } }, "Retirer");
    const head = el("div", { class: "row" }, el("strong", {}, name),
      o.job ? el("span", { class: `tag${o.job === "failed" ? " warn-tag" : ""}` }, OCCLUSION_JOB[o.job]) : null,
      o.masks ? el("span", { class: `tag${o.validated ? "" : " warn-tag"}` }, o.validated ? `validé : ${plural(o.masks.length, "carte", "cartes")}` : "à valider") : null,
      o.anki_state === "none" ? null : el("span", { class: "tag anki" }, o.anki_state === "synced" && o.media_synced ? "Dans Anki" : "Envoi en cours"),
      el("span", { class: "spacer" }), byHand, again, remove);
    const panel = el("div", { class: "panel stack-tight occlusion", "aria-label": `${name}, page ${o.page}`, role: "group" }, head,
      o.job === "failed" ? failureNote(o, "Le repérage") : null);
    if (!o.masks) return panel;

    const draft = maskDrafts.get(o.id) || { masks: o.masks.map((m) => ({ ...m })), title: o.title, hide_all: o.hide_all };
    const changed = () => { maskDrafts.set(o.id, draft); refresh(); };
    const title = el("input", { type: "text", id: `occlusion-title-${o.id}`, value: draft.title, maxlength: 200, disabled: fixed,
      oninput: (e) => { draft.title = e.target.value; changed(); } });
    const all = el("input", { type: "checkbox", checked: draft.hide_all, disabled: fixed, onchange: (e) => { draft.hide_all = e.target.checked; changed(); } });
    const ok = el("button", { type: "button", class: "small primary", onclick: () =>
      act(() => api("PUT", url, { ...draft, validated: true }), `Schéma validé : ${plural(draft.masks.length, "carte prête", "cartes prêtes")} pour Anki.`) });
    const undo = el("button", { type: "button", class: "small quiet", onclick: () => { maskDrafts.delete(o.id); drawPage(o.page); } }, "Annuler");
    const refresh = () => {
      const dirty = maskDrafts.has(o.id);
      ok.textContent = o.validated ? "Enregistrer la correction" : `Valider : ${plural(draft.masks.length, "carte", "cartes")}`;
      ok.disabled = !draft.masks.length || (o.validated && !dirty);
      undo.hidden = !dirty;
    };
    refresh();
    panel.append(
      fixed ? "" : el("p", { class: "tiny muted" }, o.masks.length || draft.masks.length
        ? "Chaque cache donne une carte. Vérifiez qu'il couvre toute l'étiquette, et retirez ceux qui n'apprennent rien."
        : "Aucune étiquette repérée : placez les caches vous-même."),
      maskEditor({ src: `/api${url}/image`, alt: draft.title || name, masks: draft.masks, disabled: fixed, onchange: changed }),
      el("label", { class: "small", for: `occlusion-title-${o.id}` }, "Titre affiché au-dessus du schéma"), title,
      el("label", { class: "row small check" }, all, "Cacher aussi les autres étiquettes pendant la question"));
    if (!fixed) panel.append(el("div", { class: "row" }, ok, undo));
    return panel;
  }

  async function startReading(pages) {
    try {
      const r = await post(`/documents/${c.id}/reading`, { pages });
      toast(r.jobs ? `Lecture demandée : ${plural(r.jobs, "page", "pages")}.` : "Aucune page à lire.");
      await refreshReading();
    } catch (e) { toast(e.message, "error"); }
  }

  // Only the pages whose state changed are drawn again: the scroll and the text being corrected stay put.
  async function refreshReading() {
    const before = reading;
    reading = await get(`/documents/${c.id}/reading`);
    if (!list.isConnected) return;
    for (const n of pageNodes.keys()) {
      const part = (r) => JSON.stringify([r.pages[n], r.zones.filter((z) => z.page === n), occlusionsOn(r, n)]);
      if (part(before) !== part(reading)) drawPage(n);
    }
    drawReading();
    if (reading.active) poll(refreshReading, 3000);
  }

  const readingPanel = el("div", { class: "panel row", id: "reading-panel" });
  // The readings that failed, in the whole document, in page order: each one leads to its page, where its note says why.
  function failures() {
    const out = Object.entries(reading.pages).filter(([, e]) => e.job === "failed")
      .map(([n, e]) => ({ page: Number(n), name: `Page ${n}`, e }));
    for (const n of new Set([...reading.zones, ...reading.occlusions].map((z) => z.page))) {
      zonesOn(reading, n).forEach((z, i) => z.job === "failed" && out.push({ page: n, name: `Schéma ${i + 1}, page ${n}`, e: z, panel: ".figure" }));
      interestOn(reading, n).forEach((z, i) => z.job === "failed"
        && out.push({ page: n, name: `Zone ${INTEREST[z.kind]} ${i + 1}, page ${n}`, e: z, panel: ".interest" }));
      occlusionsOn(reading, n).forEach((o, i) => o.job === "failed"
        && out.push({ page: n, name: `Étiquettes cachées ${i + 1}, page ${n}`, e: o, panel: ".occlusion" }));
    }
    return out.sort((a, b) => a.page - b.page);
  }
  function goToFailure(f) {
    const node = pageNodes.get(f.page);
    const target = f.panel ? [...(node?.querySelectorAll(f.panel) || [])].find((x) => x.getAttribute("aria-label") === f.name) : node;
    if (!target) return goTo(f.page, -1);  // a page of another part
    if (f.panel) target.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    else goTo(f.page, -1);  // under the sticky tools
    target.classList.remove("flash");
    void target.offsetWidth;  // restart the animation
    target.classList.add("flash");
  }
  function drawReading() {
    const unread = shownPages.filter((p) => p.needs_ocr && rules.pages[p.page] !== "exclude" && reading.pages[p.page]?.text == null
      && !["waiting", "running"].includes(reading.pages[p.page]?.job)).map((p) => p.page);
    // the texts to validate of the pages shown, not locked by a generation
    const toValidate = [...Object.entries(reading.pages).map(([n, e]) => ({ ...e, page: Number(n) })), ...reading.zones]
      .filter((e) => e.text != null && !e.validated && pageNodes.has(e.page) && !lockedAt(e.page)).length;
    const failed = failures();
    readingPanel.hidden = !failed.length && ((!canRead && !reading.active) || !(unread.length || reading.active || toValidate));
    const again = failed.filter((f) => !f.panel && pageNodes.has(f.page) && !lockedAt(f.page)).map((f) => f.page);
    const short = (t) => (t.length > 140 ? `${t.slice(0, 140)}…` : t);
    const failList = failed.length ? el("details", { class: "failures", open: failuresOpen, ontoggle: (e) => { failuresOpen = e.target.open; } },
      el("summary", { class: "small warn" }, `${plural(failed.length, "lecture en échec", "lectures en échec")} : voir où et pourquoi`),
      el("ul", { class: "failure-list" }, ...failed.map((f) => el("li", {},
        el("button", { type: "button", class: "link small", onclick: () => goToFailure(f) }, f.name),
        el("span", { class: "small muted" }, ` · ${short(f.e.error || "")}`)))),
      canRead && again.length ? el("button", { type: "button", class: "small", onclick: () => startReading(again) },
        again.length === 1 ? "Relire la page en échec" : `Relire les ${again.length} pages en échec`) : null) : null;
    const scanned = unread.length && unread.length === data.pages.length && !span;
    // A big document is read a few pages at a time: the first ones still without text, in order.
    // the number typed survives the panel drawn again (a poll, the layout read again)
    const count = el("input", { type: "number", id: "read-count", class: "page-input", min: 1, max: unread.length,
      value: Math.min(Number(readingPanel.dataset.count) || 10, unread.length), "aria-label": "Nombre de pages à lire",
      oninput: (e) => { readingPanel.dataset.count = e.target.value; } });
    const range = canRead && unread.length > 10 ? el("span", { class: "row small" }, "Lire", count, `${unread.length > 1 ? "pages" : "page"} des ${unread.length} restantes`,
      el("button", { type: "button", class: "small", onclick: () => {
        const n = Math.floor(Number(count.value));
        if (!(n >= 1)) return toast("Indiquez un nombre de pages.", "error");
        startReading(unread.slice(0, n));
      } }, "Lire")) : null;
    clear(readingPanel,
      scanned ? el("p", { class: "small reading-note" }, "Ce document est scanné : aucune page n'a de texte. Le modèle de vision doit lire chaque page, une à une, puis vous vérifiez le texte lu. Pour un gros document, lisez d'abord quelques pages pour juger du résultat.") : null,
      el("span", { class: "small" }, [
        unread.length ? `${plural(unread.length, "page sans texte", "pages sans texte")} à lire` : null,
        reading.active ? `${plural(reading.active, "lecture en cours ou en attente", "lectures en cours ou en attente")} du worker` : null,
        toValidate ? plural(toValidate, "texte lu à valider", "textes lus à valider") : null].filter(Boolean).join(" · ")),
      el("span", { class: "spacer" }),
      reading.active ? el("button", { type: "button", class: "small quiet", onclick: async () => {
        try { await del(`/documents/${c.id}/reading`); await refreshReading(); } catch (e) { toast(e.message, "error"); }
      } }, "Annuler la lecture") : null,
      !locked && toValidate > 1 ? el("button", { type: "button", class: "small", onclick: async () => {
        if (edits.size) return toast("Validez ou annulez d'abord vos corrections en cours.", "error");
        if (!confirm(`Valider ${toValidate} textes sans les vérifier un par un ? Une erreur de lecture donnerait une carte fausse.`)) return;
        try {
          const pages = span ? `?first=${span.pages[0]}&last=${span.pages[1]}` : "";
          const res = await post(`/documents/${c.id}/reading/validate${pages}`);
          await refreshReading();
          if (res.proposed_to) toast("Les schémas validés seront proposés aux cartes déjà faites qu'ils illustrent, dans la relecture.");
        } catch (e) { toast(e.message, "error"); }
      } }, "Tout valider") : null,
      range,
      canRead && unread.length ? el("button", { type: "button", class: `small${range ? "" : " primary"}`, onclick: () => {
        if (unread.length > 10 && !confirm(`Lire les ${unread.length} pages ? Le modèle les lit une à une : cela peut prendre longtemps.`)) return;
        startReading(unread);
      } },
        unread.length === 1 ? "Lire la page sans texte" : `Lire les ${unread.length} pages sans texte`) : null,
      failList);
  }


  function drawing(overlay, p, n) {
    const locked = lockedAt(n);
    let start = null, temp = null;
    const at = (e) => {
      const r = overlay.getBoundingClientRect();
      return [Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * p.width,
        Math.max(0, Math.min(1, (e.clientY - r.top) / r.height)) * p.height];
    };
    overlay.addEventListener("pointerdown", (e) => {
      if (mode === "parts" && !locked && !lockedAt(n - 1) && e.button === 0 && !e.target.closest("button")) {
        e.preventDefault();
        // the line the part will start at (the server takes the first one at or below the cut)
        const below = p.lines.filter((l) => l.decision === "kept").map((l) => (l.y0 + l.y1) / 2).find((m) => m >= at(e)[1] - 1);
        // a page without a line kept (not read yet, or the end of a page): the part starts at the top of this page
        addCut(n, p.read ? 10 : below ?? 0);
        return;
      }
      if (mode === "view" || (locked && mode !== "occlude") || e.button !== 0 || e.target.closest("button")) return;
      e.preventDefault();
      start = at(e);
      temp = el("div", { class: `prep-zone ${mode} drawing` });
      overlay.append(temp);
      overlay.setPointerCapture(e.pointerId);
    });
    overlay.addEventListener("pointermove", (e) => {
      if (!start) return;
      const [x, y] = at(e);
      box(temp, { x0: Math.min(start[0], x), y0: Math.min(start[1], y), x1: Math.max(start[0], x), y1: Math.max(start[1], y) }, p);
    });
    const end = (e) => {
      if (!start) return;
      const [x, y] = at(e);
      const z = { page: n, ...(["describe", "occlude"].includes(mode) ? {} : { mode }), x0: Math.min(start[0], x), y0: Math.min(start[1], y), x1: Math.max(start[0], x), y1: Math.max(start[1], y) };
      start = null;
      temp.remove();
      if (z.x1 - z.x0 < 4 || z.y1 - z.y0 < 4) return;  // a click, not a zone
      for (const k of ["x0", "y0", "x1", "y1"]) z[k] = Math.round(z[k] * 10) / 10;
      if (mode === "describe") { addFigure(z); return; }  // not a rule: sent at once
      if (mode === "occlude") { addOcclusion(z); return; }
      if (mode === "keep" && readByModel(p, reading)) { addKept(z); return; }  // a rule would do nothing there
      rules.zones.push(z);
      drawPage(n);
      refreshBar();
    };
    overlay.addEventListener("pointerup", end);
    overlay.addEventListener("pointercancel", () => { if (temp) temp.remove(); start = null; });
  }

  // The table of contents, like Word's navigation pane: the parts and the headings under them, in the side column (in the
  // large format too); a click goes there (to the part's own preparation if the page is not shown), the place being read
  // is highlighted, a part can be folded, "+" starts a part at a heading.
  const tocList = el("ol", { class: "toc-list", "aria-label": "Sommaire du document" });
  const toc = el("details", { class: "toc panel", open: !matchMedia("(max-width: 900px)").matches },
    el("summary", {}, el("strong", {}, "Sommaire"), el("span", { class: "tiny muted" }, " titres et parties")), tocList);
  const folded = new Set();
  let tocItems = [];  // {li, page, y} in reading order
  function tocEntries() {
    const out = [];
    for (const p of data.pages) {
      const marks = [];
      for (const part of p.parts || []) marks.push({ kind: "part", part, page: p.page, y: part.auto === null ? -1 : part.y });
      for (const rule of pendingCuts(p)) marks.push({ kind: "new", rule, page: p.page, y: rule.y });
      for (const line of p.lines) {
        const y = (line.y0 + line.y1) / 2;
        if (line.heading && line.heading <= 3 && !(p.parts || []).some((s) => s.auto !== null && near(s.y, y)) && !pendingCuts(p).some((r) => near(r.y, y)))
          marks.push({ kind: "heading", line, page: p.page, y });
      }
      marks.sort((a, b) => a.y - b.y);
      out.push(...marks);
    }
    if (out[0]?.kind !== "part") {  // the first part, before any heading, is not in the layout
      out.unshift({ kind: "part", part: { no: 0, auto: null, y: 0, name: inParts[0]?.name || c.title }, page: 1, y: -1 });
    }
    return out;
  }
  const scrollMargin = () => (document.querySelector("header.top")?.offsetHeight || 64) + (document.querySelector(".prep-tools")?.offsetHeight || 0) + 16;
  // Where a place of the document is, in the window (null: its page is not shown).
  function placeTop(page, y) {
    const node = pageNodes.get(page);
    if (!node) return null;
    const p = data.pages[page - 1];
    const sheet = node.querySelector(".prep-sheet");
    if (!sheet || p.read || y < 0) return node.getBoundingClientRect().top;
    const r = sheet.getBoundingClientRect();
    return r.top + (Math.min(y, p.height) / p.height) * r.height - 12;
  }
  function goTo(page, y) {
    const top = placeTop(page, y);
    if (top == null) {  // another part: its own preparation, then this place
      const where = inParts.find((x) => page >= x.pages[0] && page <= x.pages[1]);
      prepScroll = { doc: c.id, page, y };
      location.hash = where ? `#/doc/${c.id}/prepare/part/${where.no}` : `#/doc/${c.id}/prepare`;
      return;
    }
    const smooth = !matchMedia("(prefers-reduced-motion: reduce)").matches;
    tocPinned = { page, y };  // highlighted at once, and while the page scrolls to it (a heading near the end never reaches the top)
    markCurrent();
    window.scrollTo({ top: window.scrollY + top - scrollMargin(), behavior: smooth ? "smooth" : "auto" });
  }
  function drawToc() {
    const entries = tocEntries();
    const rows = [];
    tocItems = [];
    let no = 0, fold = false;
    for (const e of entries) {
      const locked = partLocked(e.page);
      const at = el("button", { type: "button", class: "toc-go", onclick: () => goTo(e.page, e.y) });
      let li;
      if (e.kind === "part" || e.kind === "new") {
        const key = `${e.page}:${Math.round(e.y)}`;
        fold = folded.has(key);
        const ops = e.kind === "part" ? partOps(e.part, e.page) : null;
        if (ops?.merged) {
          fold = false;
          at.append(el("span", {}, e.part.name), el("span", { class: "tiny muted" }, " · fusionnée"));
          li = el("li", { class: "toc-h1 toc-merged" }, at, locked ? null : el("button", { type: "button", class: "toc-act", title: "Garder cette partie",
            "aria-label": `Garder la partie ${e.part.name}`, onclick: () => { ops.unmerge(); drawPage(e.page); refreshBar(); } }, "↺"));
        } else {
          no += 1;
          const name = ops ? ops.name : (e.rule.name || "nouvelle partie");
          at.append(el("span", { class: "toc-no" }, e.kind === "new" ? "+" : String(no)), el("span", {}, name),
            el("span", { class: "tiny muted" }, ` p. ${e.page}${ops?.aside ? " · hors plan" : ""}${e.kind === "new" ? " · à enregistrer" : ""}`));
          const toggle = el("button", { type: "button", class: "toc-fold", "aria-expanded": String(!fold), "aria-label": `${fold ? "Déplier" : "Replier"} ${name}`,
            onclick: () => { if (folded.has(key)) folded.delete(key); else folded.add(key); drawToc(); } }, fold ? "▸" : "▾");
          const rename = locked ? null : el("button", { type: "button", class: "toc-act", title: "Renommer", "aria-label": `Renommer ${name}`, onclick: () => {
            const v = askName(name);
            if (v == null) return;
            if (ops) ops.setName(v); else e.rule.name = v;
            drawPage(e.page); refreshBar();
          } }, "✎");
          const remove = locked || ops?.first ? null : el("button", { type: "button", class: "toc-act",
            title: ops ? "Fusionner avec la partie précédente" : "Retirer cette coupure", "aria-label": `${ops ? "Fusionner" : "Retirer"} ${name}`, onclick: () => {
              if (ops) ops.merge(); else rules.cuts.splice(rules.cuts.indexOf(e.rule), 1);
              drawPage(e.page); refreshBar();
            } }, "×");
          li = el("li", { class: `toc-part${e.kind === "new" ? " toc-new" : ""}${ops?.aside ? " toc-aside" : ""}` }, toggle, at, rename, remove);
        }
      } else {
        if (fold) continue;
        at.append(el("span", {}, e.line.text));
        const add = locked ? null : el("button", { type: "button", class: "toc-act toc-add", title: "Commencer une nouvelle partie à ce titre",
          "aria-label": `Nouvelle partie à « ${e.line.text} »`, onclick: () => { if (addCut(e.page, e.y, e.line.text)) toast("Nouvelle partie ajoutée : enregistrez pour redécouper."); } }, "+");
        li = el("li", { class: `toc-h${e.line.heading + 1}` }, at, add);
      }
      rows.push(li);
      tocItems.push({ li, page: e.page, y: e.y });
    }
    clear(tocList, rows, rows.length > 1 ? null : el("li", { class: "tiny muted toc-empty" }, "Aucun titre repéré : ajoutez des parties avec l'outil « Parties »."));
    markCurrent();
  }
  // The place being read: the last entry above the top of the pages.
  let currentLi = null;
  function markCurrent() {
    const line = scrollMargin() + 8;
    let current = tocPinned && tocItems.find((it) => it.page === tocPinned.page && it.y === tocPinned.y);
    if (!current) for (const it of tocItems) {
      const top = placeTop(it.page, it.y);
      if (top == null) continue;
      if (top <= line) current = it; else break;
    }
    const li = current?.li || null;
    if (li === currentLi && li?.isConnected) return;
    currentLi?.classList.remove("current");
    currentLi?.querySelector(".toc-go")?.removeAttribute("aria-current");
    currentLi = li;
    if (!li) return;
    li.classList.add("current");
    li.querySelector(".toc-go").setAttribute("aria-current", "location");
    if (li.offsetTop < tocList.scrollTop || li.offsetTop + li.offsetHeight > tocList.scrollTop + tocList.clientHeight) {
      tocList.scrollTop = li.offsetTop - tocList.clientHeight / 3;
    }
  }
  let tocFrame = 0;
  const onScroll = () => {
    if (!tocList.isConnected) { removeEventListener("scroll", onScroll); return; }
    if (!tocFrame) tocFrame = requestAnimationFrame(() => { tocFrame = 0; markCurrent(); });
  };
  addEventListener("scroll", onScroll, { passive: true });
  document.querySelector(".doc-side")?.append(toc);

  const list = el("div", { class: "prep-pages" });
  for (const p of shownPages) {
    const node = el("section", { class: "prep-page", "aria-label": `Page ${p.page}` });
    pageNodes.set(p.page, node);
    list.append(node);
    drawPage(p.page);
  }
  refreshBar();
  drawReading();
  if (reading.active) poll(refreshReading, 3000);
  if (prepTool) { setMode(prepTool); prepTool = null; }
  if (prepScroll?.doc === c.id) {  // a place chosen in the table of contents of another part
    const { page, y } = prepScroll;
    prepScroll = null;
    requestAnimationFrame(() => requestAnimationFrame(() => goTo(page, y)));
  }
  const busyNames = [...new Set(Object.values(busyPages))];
  const neighbour = (i, text) => i >= 0 && i < inParts.length
    ? el("a", { href: `#/doc/${c.id}/prepare/part/${inParts[i].no}`, class: "small" }, text) : el("span", {});
  const partNav = span ? el("nav", { class: "row panel part-nav", "aria-label": "Parties" },
    neighbour(at - 1, `← ${inParts[at - 1]?.name || ""}`),
    el("span", { class: "spacer" }),
    el("span", { class: "small" }, el("strong", {}, span.name), ` · partie ${at + 1} / ${inParts.length} · ${pagesOf(span)} · `,
      el("a", { href: `#/doc/${c.id}/prepare` }, "tout le document")),
    el("span", { class: "spacer" }),
    neighbour(at + 1, `${inParts[at + 1]?.name || ""} →`)) : null;
  return [
    el("h2", { id: "prep-title", tabindex: "-1" }, span ? `Préparation · ${span.name}` : "Préparation"),
    partNav,
    c.part != null && !span ? el("p", { class: "small warn" }, "Cette partie n'existe plus : voici tout le document.") : null,
    busyNames.length && !locked ? el("div", { class: "panel small busy-parts" },
      `${busyNames.length === 1 ? `La partie « ${busyNames[0]} » est` : `Les parties ${busyNames.map((x) => `« ${x} »`).join(", ")} sont`} en cours de génération : `
      + `${busyNames.length === 1 ? "ses pages, et celles qui la touchent, sont verrouillées" : "leurs pages, et celles qui les touchent, sont verrouillées"} jusqu'à la fin ; leurs pages sans texte peuvent quand même être lues, vous vérifierez leur texte une fois la génération finie. Le reste du document se prépare normalement.`) : null,
    c.gen.changes && REST.includes(c.status) ? el("div", { class: "panel row small" }, el("span", {}, "Le texte a changé depuis la génération."),
      el("a", { href: `#/doc/${c.id}/generation` }, "Mettre à jour les cartes")) : null,
    readingPanel,
    locked ? el("div", { class: "panel small" }, `Préparation verrouillée : ${locked}.${data.purged ? "" : " « Cacher les étiquettes » d'un schéma reste possible."}${locked && canRead ? " Les pages sans texte peuvent quand même être lues : vous vérifierez leur texte une fois la génération finie." : ""}`,
      c.total ? [" ", el("a", { href: `#/doc/${c.id}/document` }, "Voir les cartes sur le document")] : null) : el("p", { class: "small muted" },
      c.total ? ["Des cartes existent déjà : vous pouvez quand même changer le texte. Seuls les morceaux modifiés seront à générer, quand vous le déciderez, et les cartes déjà relues restent. ",
        el("a", { href: `#/doc/${c.id}/document` }, "Voir les cartes sur le document"), ". "] : null,
      "Ce que l'outil retire est surligné en rouge, les titres repérés en bleu. Excluez des pages, ou choisissez un outil puis dessinez une zone sur la page. Les règles s'appliquent au prochain découpage. Pour un schéma, une carte ou une photo utile, « Décrire un schéma » demande au modèle un texte, que vous vérifiez ; « Cacher les étiquettes » en fait des cartes où il faut retrouver chaque étiquette à sa place. « Parties » découpe le document en parties, une par sous-paquet Anki si vous le voulez : cliquez juste au-dessus d'une ligne pour qu'une partie commence là, × pour fusionner une partie avec la précédente."),
    el("div", { class: "panel stack" }, locked || span ? null : range, locked || span ? null : planRow, locked || span ? null : planBox, locked || span ? null : cutEvery, locked || span ? null : autoParts,
      el("div", { class: "row small prep-legend" },
        el("span", { class: "legend removed" }, "retiré par l'outil"), el("span", { class: "legend heading" }, "titre"),
        el("span", { class: "legend zone-exclude" }, "zone exclue"), el("span", { class: "legend zone-keep" }, "zone gardée seule"),
        el("span", { class: "legend zone-restore" }, "zone réintégrée"),
        el("span", { class: "legend zone-describe" }, "schéma décrit"), el("span", { class: "legend zone-occlude" }, "étiquettes cachées"))),
    el("div", { class: "panel prep-tools" }, modeChips, partsHint),  // stays visible above the pages
    list,
    locked ? null : bar,
  ];
}

async function textSection(c) {
  const chunks = c.doc.chunk_count ? await get(`/documents/${c.id}/chunks`) : [];
  if (!chunks.length) return [el("h2", {}, "Texte découpé"), el("div", { class: "empty" }, "Pas encore de texte découpé.")];
  return [el("h2", {}, "Texte découpé"),
    el("p", { class: "small muted" }, "Le document est découpé en morceaux d'après ses titres ; chaque morceau est envoyé au modèle séparément. Les passages que vous avez surlignés ne sont jamais écartés par le tri ; le reste est trié comme d'habitude."),
    ...chunks.map((k) => el("details", { class: "panel" },
      el("summary", {}, el("strong", {}, `Morceau ${k.idx + 1}`), ` · p. ${k.page_start}–${k.page_end} · ${k.heading_path || "—"} · ${k.tokens} tokens`,
        k.read_pages.length ? el("span", { class: "tag" }, `lu par le modèle : p. ${k.read_pages.join(", ")}`) : null,
        k.text.includes("<mark>") ? " " : null, k.text.includes("<mark>") ? el("span", { class: "tag warn-tag" }, "passages surlignés") : null),
      el("pre", { class: "chunk-text" }, highlight(k.text))))];
}

function ankiBox(c) {
  const inAnki = c.figures.inAnki + c.review.drafts.filter((d) => d.anki_state !== "none").length;
  if (!inAnki) return null;
  return el("label", { class: "row small check" }, el("input", { type: "checkbox", id: "delete-anki" }),
    `Supprimer aussi les ${plural(inAnki, "carte envoyée", "cartes envoyées")} dans Anki (y compris si vous les avez modifiées dans Anki)`);
}

function advancedSection(c) {
  const excluded = c.doc.page_info.filter((p) => p.excluded).map((p) => p.page_no);
  const ocr = c.doc.page_info.filter((p) => p.needs_ocr).map((p) => p.page_no);
  const info = [];
  if (excluded.length) info.push(`Pages écartées (sommaire, vides) : ${excluded.join(", ")}.`);
  if (ocr.length) info.push(`Pages sans texte, à lire dans la préparation : ${ocr.join(", ")}.`);
  if (c.doc.purged_at) info.push(`PDF d'origine purgé le ${new Date(c.doc.purged_at * 1000).toLocaleDateString("fr-FR")}.`);
  else if (c.doc.purge_after) info.push(`Le PDF d'origine sera purgé après le ${new Date(c.doc.purge_after * 1000).toLocaleDateString("fr-FR")}.`);
  const target = el("input", { type: "number", id: "target-tokens", min: 200, max: 100000, step: 100, placeholder: String(c.doc.chunk_target_tokens || 1500) });
  return [el("h2", {}, "Avancé"),
    info.length ? el("div", { class: "panel stack" }, info.map((t) => el("p", { class: "small" }, t))) : null,
    el("div", { class: "panel stack" }, el("h3", {}, "Redécouper"),
      el("p", { class: "small muted" }, "Des morceaux plus petits donnent des cartes plus ciblées. Si des cartes existent déjà, presque tous les morceaux seront à générer à nouveau ; les cartes déjà relues restent."),
      el("label", { for: "target-tokens", class: "small" }, "Taille cible des morceaux (tokens)"),
      el("div", { class: "row" }, target, el("button", { type: "button", onclick: async () => {
        try {
          await post(`/documents/${c.id}/reextract`, target.value ? { target_tokens: Number(target.value) } : {});
          toast("Redécoupage lancé.");
          location.hash = `#/doc/${c.id}`;
        } catch (e) { toast(e.message, "error"); }
      } }, "Redécouper"))),
    exportPanel(c),
    el("div", { class: "panel stack" }, el("h3", {}, "Supprimer le document"),
      el("p", { class: "small muted" }, c.total
        ? `Supprime le PDF, le texte et les ${c.total} cartes de l'outil. Les cartes déjà envoyées restent dans Anki.`
        : "Supprime le PDF et son texte découpé."),
      ankiBox(c),
      el("div", {}, el("button", { type: "button", class: "danger", onclick: async () => {
        const inAnki = c.figures.inAnki + c.review.drafts.filter((d) => d.anki_state !== "none").length;
        const withAnki = inAnki && document.getElementById("delete-anki")?.checked;
        const warn = c.total ? `\n\n${plural(c.total, "carte sera supprimée", "cartes seront supprimées")} de l'outil` +
          (inAnki ? (withAnki ? `, et ${plural(inAnki, "carte", "cartes")} de votre collection Anki (définitif, sur tous vos appareils).`
            : ` (${plural(inAnki, "carte reste", "cartes restent")} dans Anki).`) : ".") : "";
        if (!confirm(`Supprimer « ${c.title} » ?${warn}`)) return;
        try {
          await del(`/documents/${c.id}${withAnki ? "?anki=true" : ""}`);
          toast(withAnki ? "Document et cartes Anki supprimés." : "Document supprimé.");
          location.hash = "#/";
        }
        catch (e) { toast(e.message, "error"); }
      } }, "Supprimer")))];
}

// Export (app/transfer.py): the document and all that was done on it, in one .cardfactory file.
function exportPanel(c) {
  const anki = el("input", { type: "checkbox", id: "export-anki" });
  const go = el("button", { type: "button", onclick: async () => {
    go.disabled = true;
    try { await download(`/documents/${c.id}/export${anki.checked ? "?anki=true" : ""}`, { method: "GET", fallback: "document.cardfactory" }); }
    catch (e) { toast(e.message, "error"); }
    finally { go.disabled = false; }
  } }, "Exporter le document");
  return el("div", { class: "panel stack" }, el("h3", {}, "Exporter"),
    el("p", { class: "small muted" }, "Un fichier .cardfactory avec tout le document : le PDF, la préparation, les textes lus, les schémas, le texte découpé et les cartes, relues ou non. Déposé sur la page des documents, ici ou sur une autre installation, il redonne le document tel quel, avec son profil."),
    el("label", { class: "row check small", for: "export-anki" }, anki,
      el("span", {}, "Garder le lien avec Anki : pour une sauvegarde ou un déménagement vers la même collection Anki. Sans lui, pour partager : les cartes sont comme jamais envoyées.")),
    el("div", {}, go));
}

// --- review of one document, one card at a time ----------------------------------------------------

function icon(path, size, width = 2.5) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  for (const [k, v] of Object.entries({ width: size, height: size, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": width, "aria-hidden": "true" })) svg.setAttribute(k, v);
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", path);
  svg.append(p);
  return svg;
}
const PATHS = { reject: "M18 6L6 18M6 6l12 12", keep: "M20 6L9 17l-5-5", edit: "M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z", back: "M15 18l-6-6 6-6" };
const SWIPE = 110;  // px to decide

async function reviewView(id, part = null) {  // part: only the cards of this part of the document
  const [data, figs] = await Promise.all([get(`/documents/${id}/review?status=to_review${part == null ? "" : `&part=${part}`}`),
    get(`/documents/${id}/figures`)]);
  const queue = data.drafts.map((d) => d.id);
  const total = Object.values(data.counts).reduce((a, b) => a + b, 0);
  const history = [];
  let index = 0;
  let editing = false;
  let busy = false;  // a decision is being saved: ignore further key presses, taps and swipes
  let rejected = null;  // the card just rejected: it may become a lesson

  const counter = el("div", { class: "small muted" });
  const bar = el("div");
  const root = el("div", { class: "stack" });
  clear(main, el("div", { class: "review" },
    el("div", { class: "review-head" },
      el("a", { class: "back", href: `#/doc/${id}`, "aria-label": "Retour au document" }, icon(PATHS.back, 20, 2)),
      el("div", {}, el("div", { class: "display strong" }, data.document.title),
        data.part ? el("div", { class: "review-part" }, `Partie : ${data.part}`) : null, counter),
      el("span", { class: "spacer" }), el("a", { class: "review-view", href: `#/doc/${id}/document` }, "Vue document")),
    el("div", { class: "review-progress", "aria-hidden": "true" }, bar),
    root));

  async function show() {
    editing = false;
    const reviewed = total - (queue.length - index);
    bar.style.width = `${total ? (reviewed / total) * 100 : 100}%`;
    if (index >= queue.length) {
      counter.textContent = "Relecture terminée";
      clear(root, fiche("stage-anki", el("h1", {}, "Relecture terminée"),
        el("p", {}, part == null ? "Toutes les cartes de ce document ont été relues." : "Toutes les cartes de cette partie ont été relues."),
        el("div", { class: "row" },
          el("button", { type: "button", class: "primary", onclick: () => { location.hash = `#/doc/${id}`; } }, "Retour au document"),
          history.length ? el("button", { type: "button", class: "link", onclick: undo }, "Annuler la dernière décision") : null)));
      return;
    }
    counter.textContent = `Relecture · carte ${reviewed + 1} sur ${total}`;
    const draft = await get(`/drafts/${queue[index]}`);
    const excerpt = draft.source_excerpt
      ? el("details", { class: "excerpt", open: draft.excerpt_found === false },
          el("summary", { class: "small" }, el("strong", {}, `Extrait source · p. ${draft.pages[0]}${draft.pages[1] && draft.pages[1] !== draft.pages[0] ? `–${draft.pages[1]}` : ""}`)),
          draft.excerpt_found === false ? el("p", { class: "warn small" }, "Extrait non retrouvé dans le texte : vérifier la carte.") : null,
          el("p", { class: "small quote" }, `« ${draft.source_excerpt} »`),
          el("details", {}, el("summary", { class: "small muted" }, "Texte complet du morceau"),
            el("pre", { class: "chunk-text" }, highlight(draft.chunk_text, draft.source_excerpt))))
      : null;
    const face = cardView(draft);
    const card = el("article", { class: "fiche review-card" },
      el("div", { class: "band stage-review", "aria-hidden": "true" }),
      el("div", { class: "body" },
        el("div", { class: "row eyebrow" }, el("span", {}, draft.note_type), el("span", { class: "spacer" }), el("span", {}, `importance ${draft.importance ?? "?"}`)),
        face, figureControls(draft, figs, () => show()), similarBox(draft, true), excerpt),
      el("span", { class: "swipe-label keep", "aria-hidden": "true" }, "GARDER"),
      el("span", { class: "swipe-label reject", "aria-hidden": "true" }, "REJETER"));
    const actions = el("div", { class: "review-actions actions" },
      el("button", { type: "button", class: "round reject", "aria-label": "Rejeter (R ou ←)", onclick: () => decide(draft, "reject") }, icon(PATHS.reject, 28)),
      el("button", { type: "button", class: "round edit", "aria-label": "Modifier (M)", onclick: () => edit(draft, card, actions) }, icon(PATHS.edit, 22, 2)),
      el("button", { type: "button", class: "round keep", "aria-label": "Garder (G ou →)", onclick: () => decide(draft, "accept") }, icon(PATHS.keep, 30)));
    swipe(card, draft);
    clear(root, rejectedOffer(), card, actions,
      el("p", { class: "keys" }, el("span", { class: "keys-touch" }, "Glissez la fiche : → garder · ← rejeter."),
        el("span", { class: "keys-kbd" }, " Clavier : G ou → garder · M modifier · R ou ← rejeter · U annuler")),
      history.length ? el("div", { class: "center" }, el("button", { type: "button", class: "link", onclick: undo }, "Annuler la dernière décision")) : null);
  }

  // Above the next card: why the last one was rejected, in one tap (it becomes a lesson of the profile).
  function rejectedOffer() {
    if (!rejected) return null;
    const d = rejected;
    const box = el("div", { class: "panel lesson-offer stack-tight", role: "status" });
    clear(box, el("p", { class: "small" }, "Carte rejetée. Pour que le modèle évite ce genre de carte, dites pourquoi :"),
      lessonChips(d, (reason) => clear(box, el("p", { class: "small" }, `Leçon retenue${reason ? ` : « ${reason} »` : ""}. `,
        el("button", { type: "button", class: "link", onclick: async () => {
          try { await del(`/drafts/${d.id}/lesson`); box.remove(); } catch (e) { toast(e.message, "error"); }
        } }, "Annuler")))));
    return box;
  }

  function swipe(card, draft) {
    let startX = null, dx = 0, pointer = null;
    const labels = { keep: card.querySelector(".swipe-label.keep"), reject: card.querySelector(".swipe-label.reject") };
    card.addEventListener("pointerdown", (e) => {
      if (busy || editing || e.button !== 0 || e.target.closest("summary, details, button, a, pre")) return;
      startX = e.clientX; dx = 0; pointer = e.pointerId;
    });
    card.addEventListener("pointermove", (e) => {
      if (startX === null || e.pointerId !== pointer) return;
      dx = e.clientX - startX;
      if (Math.abs(dx) < 8) return;
      if (!card.classList.contains("dragging")) { card.classList.add("dragging"); card.setPointerCapture(pointer); }
      card.style.transform = `translateX(${dx}px) rotate(${dx / 30}deg)`;
      labels.keep.style.opacity = String(Math.max(0, Math.min(1, dx / SWIPE)));
      labels.reject.style.opacity = String(Math.max(0, Math.min(1, -dx / SWIPE)));
    });
    const end = () => {
      if (startX === null) return;
      startX = null;
      card.classList.remove("dragging");
      if (Math.abs(dx) >= SWIPE) {
        card.style.transform = `translateX(${dx > 0 ? 600 : -600}px) rotate(${dx > 0 ? 20 : -20}deg)`;
        card.style.opacity = "0";
        decide(draft, dx > 0 ? "accept" : "reject", {}, true);
      } else {
        card.style.transform = "";
        labels.keep.style.opacity = labels.reject.style.opacity = "0";
      }
    };
    card.addEventListener("pointerup", end);
    card.addEventListener("pointercancel", end);
  }

  async function decide(draft, action, extra = {}, swiped = false, lesson = undefined) {
    if (busy) return;
    busy = true;
    try {
      await patch(`/drafts/${draft.id}`, { action, ...extra });
      await saveLesson(draft, lesson);
      history.push(draft.id);
      index += 1;
      rejected = action === "reject" ? draft : null;
      await show();
    } catch (e) { toast(e.message, "error"); if (swiped) await show(); }  // a refused edit keeps its form
    finally { busy = false; }
  }

  async function undo() {
    if (busy || !history.length) return;
    busy = true;
    const last = history.pop();
    try {
      await patch(`/drafts/${last}`, { action: "reset" });
      index = queue.indexOf(last);
      rejected = null;
      await show();
    } catch (e) { toast(e.message, "error"); history.push(last); }
    finally { busy = false; }
  }

  function edit(draft, card, actions) {
    editing = true;
    const lesson = lessonField(draft);
    const save = () => decide(draft, "edit", f.values(), false, lesson.value());
    const f = cardForm(draft, { save, cancel: () => show() });
    f.form.append(lesson.node);
    clear(card.querySelector(".body"), card.querySelector(".body").firstChild, f.form);
    clear(actions,
      el("button", { type: "button", class: "primary", onclick: save }, "Enregistrer et garder"),
      el("button", { type: "button", onclick: () => show() }, "Annuler la modification"));
    f.focus();
  }

  keyHandler = (e) => {
    if (editing || e.ctrlKey || e.metaKey || e.altKey || ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
    const buttons = root.querySelectorAll(".actions button");
    const key = e.key.toLowerCase();
    if (key === "g" || e.key === "ArrowRight") buttons[2]?.click();
    else if (key === "m") buttons[1]?.click();
    else if (key === "r" || e.key === "ArrowLeft") buttons[0]?.click();
    else if (key === "u") undo();
    else return;
    e.preventDefault();
  };
  document.addEventListener("keydown", keyHandler);
  await show();
}

/** The chunk text, with the passages the learner highlighted (<mark> tags) and the quoted excerpt, piece by piece
    when it has cuts ("A […] B"); text nodes only. */
function highlight(marked, excerpt = "") {
  const learner = [];
  let text = "";
  for (const part of marked.split(/(<\/?mark>)/)) {
    if (part === "<mark>") learner.push([text.length, Infinity]);
    else if (part === "</mark>") { if (learner.length) learner[learner.length - 1][1] = text.length; } else text += part;
  }
  const lower = text.toLowerCase();
  const find = (piece) => { const at = piece ? lower.indexOf(piece.toLowerCase()) : -1; return at < 0 ? null : [at, at + piece.length]; };
  const whole = find((excerpt || "").trim());
  const quoted = whole ? [whole] : (excerpt || "").split(/\[\s*(?:…|\.{3})\s*\]|\(\s*(?:…|\.{3})\s*\)|…|\.{3}/)
    .map((p) => p.trim()).filter((p) => p.length >= 8).map(find).filter(Boolean);
  const cuts = [...new Set([0, text.length, ...[...learner, ...quoted].flat().map((n) => Math.min(n, text.length))])].sort((a, b) => a - b);
  const inside = (ranges, at) => ranges.some(([from, to]) => from <= at && at < to);
  return cuts.slice(0, -1).map((from, i) => {
    const piece = text.slice(from, cuts[i + 1]);
    const [byLearner, isQuote] = [inside(learner, from), inside(quoted, from)];
    return byLearner || isQuote
      ? el("mark", { class: byLearner ? (isQuote ? "learner quoted" : "learner") : "quoted" }, piece) : piece;
  });
}

// --- start ----------------------------------------------------------------------------------------

window.addEventListener("hashchange", route);
route();
// Every 20 s; every 4 s while the worker works, jobs wait or the view follows something running.
setInterval(() => {
  if (document.hidden) return;
  const o = overviewCache, busy = Date.now() - pollingAt < 10000 || (o && (o.worker?.activity || o.jobs.pending + o.jobs.leased));
  if (busy || Date.now() - statusAt > 20000) refreshStatus();
}, 4000);
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});

// --- settings ------------------------------------------------------------------------------

const CHOICES = { on: "Activé", off: "Désactivé" };
const SECTION_HELP = {
  generation: "Le modèle qui lit vos documents et écrit les cartes.",
  documents: "De l'import d'un PDF jusqu'à sa suppression.",
  similar: "Les doublons possibles, signalés pendant la relecture.",
  worker: "Le programme qui fait tourner le modèle sur la machine équipée du GPU. Une valeur fixée dans son worker.env reste prioritaire.",
  sessions: "La durée de votre connexion à cette interface.",
  server: "Ces valeurs viennent du fichier .env du serveur et ne se modifient pas ici.",
};

function settingInput(s) {
  const value = s.value ?? "";
  const attrs = { name: s.key, id: `set-${s.key}` };
  if (s.choices.length) {
    const options = (s.value === null ? [""] : []).concat(s.choices);
    const name = (c) => (c === "" ? "par défaut" : s.choices.includes("on") ? CHOICES[c] : c);
    return el("select", attrs, options.map((c) => el("option", { value: c, selected: c === value }, name(c))));
  }
  attrs.value = value;
  if (s.type === "int") {
    Object.assign(attrs, { type: "number", step: 1, inputmode: "numeric" });
    if (s.ge !== undefined) attrs.min = s.ge;
    if (s.gt !== undefined) attrs.min = s.gt + 1;
    if (s.le !== undefined) attrs.max = s.le;
    if (s.lt !== undefined) attrs.max = s.lt - 1;
  } else {
    attrs.type = "text";
  }
  if (s.value === null) attrs.placeholder = s.key.startsWith("worker_") ? "par défaut" : "—";
  return el("input", attrs);
}

function readInput(input, s) {
  const raw = input.value.trim();
  if (raw === "") return null;
  return s.type === "int" ? Number(raw) : raw;
}

// Label and help on the left, value on the right; where the value comes from, only when it is not the default.
function settingRow(s, workerInfo, onReset) {
  const short = s.key.replace(/^worker_/, "");
  const pinned = s.key.startsWith("worker_") && workerInfo && workerInfo.pinned.includes(short);
  const standard = s.default === null ? null : `défaut : ${CHOICES[s.default] || s.default}`;
  return el("div", { class: "param" },
    el("div", { class: "param-text" },
      el("label", { for: `set-${s.key}` }, s.label),
      s.help ? el("p", { class: "muted small" }, s.help) : null,
      pinned ? el("p", { class: "warn small" },
        `Fixé sur la machine du worker « ${workerInfo.id} » (${workerInfo.effective[short]}) : ce réglage ne s'y applique pas.`) : null),
    el("div", { class: "param-value" },
      el("div", { class: "param-input" }, settingInput(s), s.unit ? el("span", { class: "muted small" }, s.unit) : null),
      s.origin === "default" ? null : el("div", { class: "param-origin small muted" },
        s.origin === "env" ? "fixé dans le fichier .env" : ["modifié ici", standard].filter(Boolean).join(" · "),
        s.origin === "ui" ? el("button", { type: "button", class: "small quiet", onclick: () => onReset(s.key) }, "Rétablir") : null)));
}

async function settingsView(current = "generation") {
  const data = await get("/settings");
  const sections = new Map();
  for (const s of data.settings) {
    if (!sections.has(s.section)) sections.set(s.section, { label: s.section_label, groups: new Map(), items: [] });
    const section = sections.get(s.section);
    section.items.push(s);
    section.groups.set(s.group, [...(section.groups.get(s.group) || []), s]);
  }
  if (current !== "server" && !sections.has(current)) { location.hash = "#/settings"; return; }

  const links = new Map([...sections].map(([key, { label }]) => [key, label]).concat([["server", "Serveur"]]));
  const dots = new Map();
  const nav = el("nav", { class: "section-nav settings-nav", "aria-label": "Sections des paramètres" }, [...links].map(([key, label]) => {
    dots.set(key, el("span", { class: "unsaved", title: "Modifications non enregistrées" }, "non enregistré"));
    return el("a", { href: `#/settings/${key}`, class: key === current ? "active" : "", "aria-current": key === current ? "page" : null },
      el("span", {}, label), dots.get(key));
  }));
  const drawDots = () => {
    for (const [key, dot] of dots) dot.hidden = !(sections.get(key)?.items || []).some((s) => settingsDraft.has(s.key));
  };

  const panel = el("div", { class: "doc-main" }, el("div", {},
    el("h2", { class: "settings-title" }, links.get(current)), el("p", { class: "muted" }, SECTION_HELP[current])));
  panel.append(...(current === "server" ? serverInfo(data.info) : [settingsForm(current, sections.get(current), data.worker, drawDots)]));
  drawDots();
  clear(main, el("h1", {}, "Paramètres"), el("div", { class: "doc-layout" }, el("aside", { class: "doc-side settings-side" }, nav), panel));
  nav.scrollLeft = nav.querySelector(".active").offsetLeft - nav.offsetLeft - 20; // a phone shows the menu on one line
}

function settingsForm(key, section, workerInfo, onEdit) {
  const save = async (changes) => {
    try {
      await api("PUT", "/settings", changes);
      for (const k of Object.keys(changes)) settingsDraft.delete(k);
      toast("Paramètres enregistrés.");
      if (form.isConnected) settingsView(key).catch(showError);
    } catch (e) { toast(e.message, "error"); }
  };
  const cancel = el("button", { class: "quiet", type: "button", onclick: () => {
    for (const s of section.items) settingsDraft.delete(s.key);
    settingsView(key).catch(showError);
  } }, "Annuler");
  const actions = el("div", { class: "row settings-actions" }, el("span", { class: "spacer" }), cancel,
    el("button", { class: "primary", type: "submit" }, "Enregistrer"));
  const form = el("form", { class: "settings-form", "data-section": key },
    [...section.groups].map(([title, items]) => el("section", { class: "panel" },
      el("h3", {}, title),
      items.map((s) => settingRow(s, workerInfo, (k) => save({ [k]: null }))))),
    actions);
  for (const s of section.items) if (settingsDraft.has(s.key)) form.elements[s.key].value = settingsDraft.get(s.key);

  const refresh = () => {
    actions.hidden = !section.items.some((s) => settingsDraft.has(s.key));
    onEdit();
  };
  form.addEventListener("input", (e) => {
    const s = section.items.find((x) => x.key === e.target.name);
    if (readInput(e.target, s) === s.value) settingsDraft.delete(s.key); else settingsDraft.set(s.key, e.target.value);
    refresh();
  });
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    save(Object.fromEntries(section.items.filter((s) => settingsDraft.has(s.key)).map((s) => [s.key, readInput(form.elements[s.key], s)])));
  });
  refresh();
  return form;
}

function serverInfo(i) {
  const group = (title, rows) => el("section", { class: "panel" }, el("h3", {}, title), rows.map(([label, value]) =>
    el("div", { class: "param" }, el("div", { class: "param-text" }, label), el("div", { class: "param-value info" }, String(value ?? "—")))));
  return [
    group("Fichiers", [["Base de données", i.paths.database], ["Journal de la base", i.journal_mode], ["Documents", i.paths.files],
      ["Copie de la collection Anki", i.paths.collection], ["Profils", i.paths.profiles]]),
    group("Synchronisation Anki", [["Serveur", i.anki.endpoint || "non configuré"], ["Compte", i.anki.username]]),
    group("Secrets", Object.entries(i.secrets).map(([k, ok]) => [k, ok ? "configuré" : "absent"])),
    group("Versions", [["CardFactory", i.versions.cardfactory], ["Anki", i.versions.anki], ["pymupdf", i.versions.pymupdf],
      ["Moteur du modèle", i.engine]]),
  ];
}


// --- profiles -----------------------------------------------------------------------------------

const LANGUAGES = { fr: "français", en: "anglais", source: "langue du document" };
const STRATEGIES = { two_pass: "deux passes (faits puis cartes)", single: "une passe" };

async function profilesView() {
  const profiles = await get("/profiles");
  const action = (label, cls, fn) => el("button", { type: "button", class: `small ${cls}`, onclick: fn }, label);
  const cards = profiles.map((p) => el("div", { class: "doc-card" }, fiche(p.origin === "ui" ? "stage-ready" : "",
    el("div", { class: "row" }, el("span", { class: "eyebrow" }, p.origin === "ui" ? "Personnel" : "Fourni"),
      p.default ? el("span", { class: "tag" }, "par défaut") : null),
    el("a", { class: "title", href: `#/profiles/${p.id}` }, p.name),
    p.description ? el("p", { class: "small muted" }, p.description) : null,
    el("p", { class: "small" }, `Paquet ${p.deck} · ${LANGUAGES[p.language] || p.language} · ${STRATEGIES[p.strategy] || p.strategy}`),
    el("p", { class: "small muted" }, p.documents ? `Utilisé par ${plural(p.documents, "document", "documents")}` : "Pas encore utilisé"),
    el("div", { class: "grow" }),
    el("div", { class: "row" },
      action("Modifier", "", () => { location.hash = `#/profiles/${p.id}`; }),
      action("Exporter", "quiet", async () => {
        try { await download(`/profiles/${p.id}/export`, { method: "GET", fallback: `${p.name}.yaml` }); } catch (e) { toast(e.message, "error"); }
      }),
      action("Dupliquer", "quiet", async () => {
        try { const c = await post(`/profiles/${p.id}/duplicate`); toast(`Copie « ${c.name} » créée.`); location.hash = `#/profiles/${c.id}`; }
        catch (e) { toast(e.message, "error"); }
      }),
      p.documents ? null : action("Supprimer", "danger", async () => {
        if (!confirm(`Supprimer le profil « ${p.name} » ?`)) return;
        try { await del(`/profiles/${p.id}`); toast("Profil supprimé."); route(); } catch (e) { toast(e.message, "error"); }
      })))));
  clear(main,
    el("div", { class: "page-head" },
      el("div", {}, el("h1", {}, "Profils"),
        el("p", { class: "muted" }, "Un profil dit pour qui et pourquoi générer des cartes : paquet, langue, objectif, types de carte et consignes.")),
      el("div", { class: "row" }, importProfile(),
        el("button", { type: "button", class: "primary", onclick: () => { location.hash = "#/profiles/new"; } }, "+ Nouveau profil"))),
    el("div", { class: "doc-grid" }, cards));
}

// A profile file (an export, with its lessons, or a profiles/*.yaml file): a new profile.
function importProfile() {
  const input = el("input", { type: "file", accept: ".yaml,.yml,application/yaml,text/yaml", id: "profile-file", hidden: true });
  input.addEventListener("change", async () => {
    const file = input.files[0];
    input.value = "";
    if (!file) return;
    try {
      const r = await upload(file, () => {}, "/api/profiles/import");
      toast(`Profil « ${r.name} » importé${r.lessons ? ` avec ${plural(r.lessons, "leçon", "leçons")}` : ""}${r.renamed ? " (nom déjà pris : numéroté)" : ""}.`);
      route();
    } catch (e) { toast(e.message, "error"); }
  });
  return el("span", {}, input, el("button", { type: "button", onclick: () => input.click() }, "Importer un profil"));
}

const EMPTY_PROFILE = { name: "", description: "", deck: "CardFactory", language: "fr", goal: "", strategy: "two_pass",
  note_types: ["Basic", "Cloze"], source_field: null, tags: [], min_importance: 3, max_cards_per_chunk: 25,
  temperature: 0.3, instructions: "", examples: [], prompt_version: null };
const STOCK_FIELDS = { basic: ["Front", "Back"], cloze: ["Text", "Back Extra"] };

function promptSelect(p, info) {
  const values = [...new Set([...info.versions, ...(p.prompt_version ? [p.prompt_version] : [])])];
  const s = el("select", { id: "pf-prompt_version" },
    el("option", { value: "", selected: !p.prompt_version }, `actuelle (${info.current})`),
    values.map((v) => el("option", { value: v, selected: p.prompt_version === v }, v)));
  s.addEventListener("change", () => { p.prompt_version = s.value || null; });
  return s;
}

async function profileEditor(id, draftId = null) {
  const draft = draftId ? await get(`/lab/drafts/${draftId}`) : null;
  const [profile, decks, notetypes, promptInfo] = await Promise.all([
    draft ? Promise.resolve({ ...structuredClone(EMPTY_PROFILE), ...draft.spec })
      : id ? get(`/profiles/${id}`) : Promise.resolve(structuredClone(EMPTY_PROFILE)),
    get("/anki/decks").catch(() => []), get("/anki/notetypes").catch(() => []),
    get("/prompts").catch(() => ({ versions: [], current: "" })),
  ]);
  const p = structuredClone(profile);
  const usable = notetypes.filter((n) => n.stock_kind !== 6);
  const fieldsOf = (name) => {
    const nt = usable.find((n) => n.name === name) || (() => {
      const same = usable.filter((n) => n.stock_kind === { basic: 1, cloze: 5 }[name.toLowerCase()]);
      return same.find((n) => !n.name.startsWith("CardFactory ")) || same[0];  // ours come from importing a .apkg file
    })();
    return nt ? nt.fields : STOCK_FIELDS[name.toLowerCase()] || ["Front", "Back"];
  };
  const field = (label, input, help) => el("div", { class: "setting" },
    el("label", { class: "setting-label", for: input.id }, label), input, help ? el("p", { class: "small muted" }, help) : null);
  const text = (key, attrs = {}) => {
    const i = el("input", { id: `pf-${key}`, value: p[key] ?? "", ...attrs });
    i.addEventListener("input", () => { p[key] = i.value; });
    return i;
  };
  const area = (key, rows) => {
    const t = el("textarea", { id: `pf-${key}`, rows });
    t.value = p[key] || "";
    t.addEventListener("input", () => { p[key] = t.value; });
    return t;
  };
  const select = (key, options) => {
    const s = el("select", { id: `pf-${key}` }, Object.entries(options).map(([v, l]) => el("option", { value: v, selected: p[key] === v }, l)));
    s.addEventListener("change", () => { p[key] = s.value; });
    return s;
  };
  const number = (key, min, max, step = 1) => {
    const i = el("input", { id: `pf-${key}`, type: "number", min, max, step, value: p[key] });
    i.addEventListener("input", () => { p[key] = i.value === "" ? null : Number(i.value); });
    return i;
  };

  const deckList = el("datalist", { id: "deck-list" }, decks.map((d) => el("option", { value: d.name })));
  const tags = el("input", { id: "pf-tags", value: (p.tags || []).join(" ") });
  tags.addEventListener("input", () => { p.tags = tags.value.split(/\s+/).filter(Boolean); });

  // note types: the collection's (Image Occlusion excluded), plus those the profile names already
  const ntNames = [...new Set([...usable.map((n) => n.name), ...p.note_types])];
  const ntBox = el("div", { class: "row", id: "pf-note_types", role: "group", "aria-label": "Types de note" },
    ntNames.map((name) => {
      const cb = el("input", { type: "checkbox", checked: p.note_types.includes(name), id: `nt-${name}` });
      cb.addEventListener("change", () => {
        p.note_types = cb.checked ? [...p.note_types, name] : p.note_types.filter((n) => n !== name);
        drawExamples();
      });
      return el("label", { class: "row small check", for: `nt-${name}` }, cb, name);
    }));
  const source = text("source_field", { placeholder: "aucun" });
  source.addEventListener("input", () => { p.source_field = source.value.trim() || null; });

  const examples = el("div", { class: "stack" });
  function drawExamples() {
    clear(examples, p.examples.map((ex, i) => {
      const nt = el("select", { "aria-label": "Type de note de l'exemple" },
        [...new Set([...p.note_types, ex.note_type])].map((n) => el("option", { value: n, selected: n === ex.note_type }, n)));
      nt.addEventListener("change", () => {
        const values = Object.values(ex.fields);
        ex.note_type = nt.value;
        ex.fields = Object.fromEntries(fieldsOf(nt.value).map((f, k) => [f, values[k] || ""]));
        drawExamples();
      });
      const imp = el("input", { type: "number", min: 1, max: 5, value: ex.importance ?? 4, "aria-label": "Importance", class: "page-input" });
      imp.addEventListener("input", () => { ex.importance = Number(imp.value); });
      const names = [...new Set([...fieldsOf(ex.note_type), ...Object.keys(ex.fields)])];
      return el("div", { class: "panel stack" },
        el("div", { class: "row" }, el("strong", {}, `Exemple ${i + 1}`), nt, el("label", { class: "small" }, "importance"), imp,
          el("span", { class: "spacer" }),
          el("button", { type: "button", class: "small quiet", onclick: () => { p.examples.splice(i, 1); drawExamples(); } }, "Retirer")),
        names.map((f) => {
          const t = el("textarea", { rows: 2, "aria-label": f });
          t.value = ex.fields[f] || "";
          t.addEventListener("input", () => { ex.fields[f] = t.value; });
          return el("label", { class: "small stack-tight" }, f, t);
        }));
    }), el("div", {}, el("button", { type: "button", class: "small", onclick: () => {
      const nt = p.note_types[0] || "Basic";
      p.examples.push({ note_type: nt, importance: 4, fields: Object.fromEntries(fieldsOf(nt).map((f) => [f, ""])) });
      drawExamples();
    } }, "+ Ajouter un exemple")));
  }
  drawExamples();

  const save = el("button", { type: "submit", class: "primary" }, id || draft ? "Enregistrer" : "Créer le profil");
  const label = el("input", { id: "pf-label", value: draft ? draft.label : "", maxlength: 120 });
  const form = el("form", { class: "stack" },
    el("div", { class: "panel" }, el("h2", {}, "Identité"),
      draft ? field("Nom du brouillon", label, "Le nom de profil ci-dessous est celui du profil qui recevra le brouillon s'il est adopté.") : null,
      field("Nom (minuscules, chiffres, - et _)", text("name", { required: true, pattern: "[a-z0-9][a-z0-9_\\-]{0,63}", maxlength: 64 })),
      field("Description", text("description")),
      field("Paquet Anki", text("deck", { list: "deck-list", required: true }), `${DECK_HINT} « {document} » est remplacé par le nom du document, ex. Cours::{document}.`), deckList,
      field("Langue des cartes", select("language", LANGUAGES))),
    el("div", { class: "panel" }, el("h2", {}, "Ce qu'il faut apprendre"),
      field("Objectif d'apprentissage", area("goal", 3), "Qui apprend et pourquoi : c'est le critère qui décide ce qui mérite une carte."),
      field("Consignes supplémentaires", area("instructions", 4), "Facultatif : ce que le modèle doit privilégier ou éviter.")),
    el("div", { class: "panel" }, el("h2", {}, "Cartes"),
      field("Types de note", ntBox, usable.length ? "Les types de votre collection Anki. Image Occlusion se prépare sur un schéma du document, pas dans un profil." : "Collection Anki pas encore téléchargée : « Basic » et « Cloze » désignent les types d'origine."),
      field("Champ source (rempli par l'outil)", source, "Nom d'un champ qui recevra « titre — pages » ; vide : aucun."),
      field("Tags", tags, "Séparés par des espaces ; « src::document » est ajouté automatiquement."),
      field("Stratégie", select("strategy", STRATEGIES), "Deux passes : le modèle choisit d'abord les faits, puis écrit les cartes (meilleure qualité, mesurée)."),
      field("Importance minimale (1 à 5)", number("min_importance", 1, 5)),
      field("Cartes au plus par morceau", number("max_cards_per_chunk", 1, 60)),
      field("Température", number("temperature", 0, 2, 0.1), "Plus bas : plus fidèle au texte."),
      field("Version du prompt de base", promptSelect(p, promptInfo), "Les fichiers de prompts/<version>/ ; par défaut, la version actuelle.")),
    el("div", { class: "panel" }, el("h2", {}, "Exemples de bonnes cartes"),
      el("p", { class: "small muted" }, "Ils montrent la forme attendue. Ne les prenez pas dans les documents que vous évaluez."), examples),
    el("div", { class: "bulk-bar" }, el("span", { class: "small" }, draft ? "Brouillon : le profil ne change pas avant l'adoption"
        : id ? `Profil ${profile.origin === "ui" ? "personnel" : "fourni (deviendra personnel)"}` : "Nouveau profil"),
      el("span", { class: "spacer" }),
      el("button", { type: "button", onclick: () => { location.hash = draft ? "#/lab/drafts" : "#/profiles"; } }, "Annuler"), save));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(Object.keys(EMPTY_PROFILE).map((k) => [k, p[k]]));
    body.examples = (p.examples || []).map((x) => ({ note_type: x.note_type, importance: x.importance ?? 4, fields: x.fields }));
    body.prompt_version = p.prompt_version || null;
    save.disabled = true;
    try {
      if (draft) {
        const out = await api("PUT", `/lab/drafts/${draft.id}`, { label: label.value, spec: body });
        toast(`Brouillon « ${out.label} » enregistré.`);
        location.hash = "#/lab/drafts";
        return;
      }
      const out = id ? await api("PUT", `/profiles/${id}`, body) : await post("/profiles", body);
      toast(`Profil « ${out.name} » enregistré.`);
      location.hash = "#/profiles";
    } catch (err) { toast(err.message, "error"); save.disabled = false; }
  });
  clear(main, el("a", { href: draft ? "#/lab/drafts" : "#/profiles", class: "small" }, draft ? "← Brouillons" : "← Profils"),
    el("h1", { class: "editor-title" }, draft ? `Brouillon ${draft.label}` : id ? `Profil ${profile.name}` : "Nouveau profil"), form,
    id && !draft ? await lessonsPanel(id) : null);
}


const ZOOM_MIN = 50, ZOOM_MAX = 300, ZOOM_STEP = 5;

// "Agrandir": the page full screen, then the others from there (viewer.js).
function enlarge(c, pages, n) {
  return el("button", { type: "button", class: "small quiet", "aria-label": `Agrandir la page ${n}`, onclick: () =>
    pageViewer({ docId: c.id, pages: pages.map((p) => p.page), start: n, title: c.title }) }, "Agrandir");
}

// "Préparer le texte": opens the preparation, or, already there, goes back to its top (what is left to read, the tools) (the same hash routes nothing).
function toPreparation(id) {
  const hash = `#/doc/${id}/prepare`;
  const top = document.getElementById("prep-title");
  if (location.hash !== hash || !top) { location.hash = hash; return; }
  top.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  top.focus({ preventScroll: true });
}

// The profile's lessons (app/lessons.py): what the model sees, switched on or off, deleted. Saved at once, apart from the form.
async function lessonsPanel(profileId) {
  const panel = el("div", { class: "panel stack", id: "lessons-panel" });
  const fieldsText = (fields) => Object.entries(fields || {}).filter(([, v]) => v).map(([k, v]) => `${k} : ${v}`).join("\n");
  async function draw() {
    const data = await get(`/profiles/${profileId}/lessons`);
    const shown = new Set(data.lessons.filter((x) => x.active).slice(0, data.max).map((x) => x.id));
    const row = (x) => {
      const state = !x.active ? "désactivée" : shown.has(x.id) ? "vue par le modèle" : `trop ancienne : le modèle voit les ${data.max} plus récentes`;
      const toggle = el("input", { type: "checkbox", id: `lesson-on-${x.id}`, checked: x.active, onchange: async () => {
        try { await patch(`/lessons/${x.id}`, { active: toggle.checked }); await draw(); } catch (e) { toast(e.message, "error"); toggle.checked = !toggle.checked; }
      } });
      return el("article", { class: `lesson${x.active ? "" : " off"}` },
        el("div", { class: "row small" }, el("span", { class: `tag${x.kind === "reject" ? " warn-tag" : ""}` }, x.kind === "edit" ? "Corrigée" : "Rejetée"),
          x.reason ? el("strong", {}, x.reason) : el("span", { class: "muted" }, "sans raison"),
          el("span", { class: "spacer" }), el("span", { class: "muted" }, `${x.note_type} · ${new Date(x.created_at * 1000).toLocaleDateString("fr-FR")}`)),
        el("div", { class: `lesson-cards${x.after ? " pair" : ""}` },
          el("pre", { class: "lesson-card before" }, fieldsText(x.before)),
          x.after ? el("pre", { class: "lesson-card after" }, fieldsText(x.after)) : null),
        el("div", { class: "row small" }, el("label", { class: "row check", for: `lesson-on-${x.id}` }, toggle, "Montrer au modèle"),
          el("span", { class: "muted" }, `(${state})`), el("span", { class: "spacer" }),
          el("button", { type: "button", class: "small quiet danger", onclick: async () => {
            if (!confirm("Supprimer cette leçon ?")) return;
            try { await del(`/lessons/${x.id}`); await draw(); } catch (e) { toast(e.message, "error"); }
          } }, "Supprimer")));
    };
    clear(panel, el("h2", {}, "Leçons"),
      el("p", { class: "small muted" }, `Les cartes que vous avez corrigées ou rejetées en demandant au modèle d'en tenir compte. Il voit les ${data.max} plus récentes, actives, à chaque génération avec ce profil. Pour mesurer leur effet : un essai du Laboratoire avec et sans elles.`),
      data.lessons.length ? data.lessons.map(row)
        : el("p", { class: "small" }, "Aucune leçon pour l'instant : en relisant, cochez « Apprendre de cette correction », ou dites pourquoi une carte est rejetée."));
  }
  await draw();
  return panel;
}


// --- laboratory ---------------------------------------------------------------------------------

const LAB_TABS = [["trials", "Essais"], ["sets", "Jeux d'essai"], ["drafts", "Brouillons"]];

function labHead(tab, action) {
  return [el("div", { class: "page-head" },
    el("div", {}, el("h1", {}, "Laboratoire"),
      el("p", { class: "muted" }, "Comparez des profils, des brouillons et des versions du prompt sur des jeux d'essai, à l'aveugle, avant de les adopter.")),
    action),
  el("div", { class: "row lab-tabs", role: "tablist" }, LAB_TABS.map(([key, label]) =>
    el("a", { href: `#/lab/${key}`, class: `chip${key === tab ? " active-chip" : ""}`, role: "tab", "aria-selected": String(key === tab) }, label)))];
}

async function labView(tab) {
  if (tab === "sets") return labSets();
  if (tab === "drafts") return labDrafts();
  const stillHere = here();
  const [trials, sets, profiles, drafts] = await Promise.all([get("/lab/trials"), get("/lab/sets"), get("/profiles"), get("/lab/drafts")]);
  if (!stillHere()) return;
  const form = trialForm(sets, profiles, drafts);
  const list = trials.length ? el("div", { class: "doc-grid" }, trials.map((t) => {
    const p = t.progress;
    const state = !p.finished ? ["stage-running", `Génération ${p.done} / ${p.total}`]
      : t.n_variants === 2 && !t.revealed ? ["stage-review", `À noter : ${t.preferences} / ${t.items} morceaux`]
      : ["stage-anki", "Résultats"];
    return el("div", { class: "doc-card" }, fiche(state[0],
      el("span", { class: "eyebrow" }, state[1]),
      el("a", { class: "title", href: `#/lab/trials/${t.id}` }, t.name),
      el("p", { class: "small muted" }, t.labels ? t.labels.join(" contre ") : "A contre B, à l'aveugle"),
      p.failed ? el("p", { class: "small warn" }, `${p.failed} échec(s)`) : null,
      el("div", { class: "grow" }),
      el("button", { type: "button", onclick: () => { location.hash = `#/lab/trials/${t.id}`; } }, p.finished ? "Ouvrir" : "Suivre")));
  })) : el("div", { class: "empty" }, "Aucun essai pour l'instant.");
  clear(main, ...labHead("trials"), form, el("h2", { class: "lab-sub" }, "Essais"), list);
  if (trials.some((t) => !t.progress.finished)) poll(() => labView("trials"), 6000);
}

function variantSelect(id, profiles, drafts, optional) {
  return el("select", { id },
    optional ? el("option", { value: "" }, "(aucune : tester une seule variante)") : null,
    el("optgroup", { label: "Profils" }, profiles.flatMap((p) => [
      el("option", { value: `profile:${p.id}`, selected: !optional && p.default }, p.lessons ? `${p.name} (avec ses ${plural(p.lessons, "leçon", "leçons")})` : p.name),
      p.lessons ? el("option", { value: `profile-bare:${p.id}` }, `${p.name}, sans ses leçons`) : null])),
    drafts.length ? el("optgroup", { label: "Brouillons" }, drafts.flatMap((d) => [
      el("option", { value: `draft:${d.id}` }, d.lessons ? `${d.label} (avec les ${plural(d.lessons, "leçon", "leçons")} du profil)` : d.label),
      d.lessons ? el("option", { value: `draft-bare:${d.id}` }, `${d.label}, sans les leçons`) : null])) : null);
}

function trialForm(sets, profiles, drafts) {
  if (!sets.length) {
    return el("div", { class: "panel" }, el("p", {}, "Pour lancer un essai, créez d'abord un jeu d'essai."),
      el("div", {}, el("button", { type: "button", class: "primary", onclick: () => { location.hash = "#/lab/sets/new"; } }, "Créer un jeu d'essai")));
  }
  const name = el("input", { id: "trial-name", required: true, maxlength: 120, placeholder: "ex. Consignes plus courtes" });
  const set = el("select", { id: "trial-set" }, sets.map((s) => el("option", { value: s.id }, `${s.name} (${plural(s.size, "morceau", "morceaux")})`)));
  const a = variantSelect("trial-a", profiles, drafts, false);
  const b = variantSelect("trial-b", profiles, drafts, true);
  const go = el("button", { type: "submit", class: "primary" }, "Lancer l'essai");
  const form = el("form", { class: "panel stack" }, el("h2", {}, "Nouvel essai"),
    el("div", { class: "grid-2" },
      el("label", { class: "stack-tight small" }, "Nom", name), el("label", { class: "stack-tight small" }, "Jeu d'essai", set),
      el("label", { class: "stack-tight small" }, "Variante 1", a), el("label", { class: "stack-tight small" }, "Variante 2 (comparaison à l'aveugle)", b)),
    el("p", { class: "small muted" }, "Les cartes de l'essai sont générées par le worker comme une vraie génération, mais ne vont ni dans vos documents ni dans Anki."),
    el("div", {}, go));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const ref = (v) => {
      const [kind, id] = v.split(":");
      if (kind.endsWith("-bare")) return { kind: kind.replace("-bare", ""), id: Number(id), lessons: false };
      return { kind, id: Number(id) };
    };
    const variants = [ref(a.value)].concat(b.value ? [ref(b.value)] : []);
    if (variants.length === 2 && a.value === b.value) return toast("Choisissez deux variantes différentes.", "error");
    go.disabled = true;
    try {
      const t = await post("/lab/trials", { name: name.value, test_set_id: Number(set.value), variants });
      toast(`Essai « ${t.name} » lancé.`);
      location.hash = `#/lab/trials/${t.id}`;
    } catch (err) { toast(err.message, "error"); go.disabled = false; }
  });
  return form;
}

const RATING_LABELS = [["keep", "Garder"], ["edit", "À retoucher"], ["reject", "Rejeter"]];

async function trialView(id) {
  const stillHere = here();
  const t = await get(`/lab/trials/${id}`);
  if (!stillHere()) return;
  const p = t.progress;
  const head = [el("a", { href: "#/lab", class: "small" }, "← Laboratoire"),
    el("div", { class: "page-head lab-trial-head" },
      el("div", {}, el("h1", {}, t.name),
        el("p", { class: "muted small" }, t.blind ? "Comparaison à l'aveugle : les jeux sont présentés dans un ordre tiré au hasard pour chaque morceau."
          : t.variants.map((v, i) => `${t.n_variants === 2 ? `Variante ${i + 1} : ` : ""}${v.label} (prompt ${v.prompt_version})`).join(" · "))),
      el("button", { type: "button", class: "danger small", onclick: async () => {
        if (!confirm(`Supprimer l'essai « ${t.name} » et ses notes ?`)) return;
        try { await del(`/lab/trials/${id}`); toast("Essai supprimé."); location.hash = "#/lab"; } catch (e) { toast(e.message, "error"); }
      } }, "Supprimer"))];
  const parts = [...head];
  if (!p.finished) {
    parts.push(el("div", { class: "panel stack" },
      el("div", { class: "row" }, el("progress", { max: p.total, value: p.done, class: "grow-bar", "aria-label": "Résultats reçus" }),
        el("strong", {}, `${p.done} / ${p.total}`)),
      el("p", { class: "small" }, p.running ? "Le worker génère les cartes de l'essai…" : "En attente du worker…"),
      p.failed ? el("p", { class: "small warn" }, `${p.failed} échec(s) après plusieurs essais.`) : null));
  } else if (p.failed) {
    parts.push(el("p", { class: "small warn" }, `${p.failed} résultat(s) manquant(s) : génération en échec.`));
  }
  if (t.scores) parts.push(scoresPanel(t));
  if (t.blind && p.finished) {
    const rated = t.items.filter((it) => it.preference).length;
    parts.push(el("div", { class: "panel row" }, el("span", { class: "small" }, `${rated} / ${t.items.length} morceaux notés`),
      el("span", { class: "spacer" }),
      el("button", { type: "button", class: "primary", onclick: async () => {
        if (rated < t.items.length && !confirm("Tous les morceaux ne sont pas notés. Lever l'aveugle quand même ?")) return;
        try { await post(`/lab/trials/${id}/reveal`); route(); } catch (e) { toast(e.message, "error"); }
      } }, "Lever l'aveugle")));
  }
  parts.push(...t.items.map((it, i) => trialItem(t, it, i)));
  clear(main, parts);
  if (!p.finished) poll(() => trialView(id), 5000);
}

function columnName(t, position, output) {
  if (t.blind) return `Jeu ${position + 1}`;
  if (t.n_variants === 1) return "Cartes";
  return `${t.variants[output.variant].label}`;
}

function trialItem(t, it, index) {
  const save = (path, body) => api("PUT", `/lab/trials/${t.id}/${path}`, body).catch((e) => toast(e.message, "error"));
  const columns = it.outputs.map((o, position) => {
    const cards = o.cards === null ? [el("p", { class: "small muted" }, "Pas encore de résultat.")]
      : !o.cards.length ? [el("p", { class: "small muted" }, "Aucune carte : rien de retenu dans ce morceau.")]
      : o.cards.map((c, j) => {
        const group = el("div", { class: "row rating", role: "group", "aria-label": "Note de la carte" });
        const draw = (value) => clear(group, RATING_LABELS.map(([key, label]) => el("button", { type: "button",
          class: `chip small rate-${key}`, "aria-pressed": String(value === key), onclick: () => {
            const next = value === key ? null : key;
            save("rating", { item_id: it.id, variant: o.variant, card: j, rating: next });
            o.ratings[j] = next;
            draw(next);
          } }, label)));
        draw(o.ratings[j]);
        const fields = Object.values(c.fields);
        const cloze = isCloze(c.fields);
        return el("article", { class: "mini" },
          el("div", { class: "meta" }, el("span", {}, c.note_type), el("span", { class: "spacer" }), el("span", {}, `importance ${c.importance}`)),
          el("div", { class: "q" }, cloze ? clozeNodes(fields[0] || "") : fields[0] || ""),
          fields.slice(1).filter(Boolean).length ? el("div", { class: "a" }, fields.slice(1).filter(Boolean).join("\n")) : null,
          c.excerpt_found === false ? el("span", { class: "tag warn-tag" }, "extrait non retrouvé") : null,
          group);
      });
    const dropped = Object.values(o.dropped || {}).reduce((a, b) => a + b, 0);
    return el("section", { class: "lab-column stack" },
      el("h3", {}, columnName(t, position, o), o.cards ? el("span", { class: "muted small" }, ` · ${plural(o.cards.length, "carte", "cartes")}`) : null),
      dropped ? el("p", { class: "tiny muted" }, `${plural(dropped, "carte écartée", "cartes écartées")} par la validation`) : null,
      ...cards);
  });
  const prefs = el("div", { class: "row", role: "group", "aria-label": "Préférence" });
  const drawPrefs = () => clear(prefs, el("span", { class: "small" }, "Préférence :"),
    [...it.outputs.map((o, position) => [String(o.variant), columnName(t, position, o)]), ["tie", "Égalité"]].map(([value, label]) =>
      el("button", { type: "button", class: "chip small", "aria-pressed": String(it.preference === value), onclick: () => {
        it.preference = it.preference === value ? null : value;
        save("preference", { item_id: it.id, preference: it.preference, note: note.value });
        drawPrefs();
      } }, label)));
  const note = el("textarea", { rows: 2, "aria-label": "Commentaire", placeholder: "Commentaire (faits manquants, défauts…)" });
  note.value = it.note || "";
  note.addEventListener("change", () => save("preference", { item_id: it.id, preference: it.preference, note: note.value }));
  if (t.n_variants === 2) drawPrefs();
  return el("article", { class: "panel stack lab-item" },
    el("div", { class: "row" }, el("strong", {}, `Morceau ${index + 1}`),
      el("span", { class: "small muted" }, `${it.doc_title} · ${it.heading_path || "—"} · p. ${it.pages[0]}${it.pages[1] && it.pages[1] !== it.pages[0] ? `–${it.pages[1]}` : ""}`)),
    el("details", {}, el("summary", { class: "small" }, "Texte du morceau"), el("pre", { class: "chunk-text" }, highlight(it.text))),
    el("div", { class: `lab-columns cols-${t.n_variants}` }, columns),
    t.n_variants === 2 ? prefs : null, t.n_variants === 2 ? note : null);
}

function scoresPanel(t) {
  const pct = (x) => (x === null || x === undefined ? "—" : `${Math.round(x * 100)} %`);
  const rows = [
    ["Cartes gardées par morceau", (s) => s.keep_per_item ?? "—"],
    ["Gardées ou à retoucher par morceau", (s) => s.useful_per_item ?? "—"],
    ["Cartes produites par morceau", (s) => s.cards_per_item],
    ["Garder / retoucher / rejeter", (s) => `${s.rated.keep} / ${s.rated.edit} / ${s.rated.reject}`],
    ["Morceaux préférés (égalités)", (s) => `${s.preferred} (${s.ties})`],
    ["Écartées par la validation", (s) => s.dropped],
    ["Extraits retrouvés", (s) => pct(s.excerpt_found)],
    ["Préambule nommant la source", (s) => pct(s.form.preamble)],
    ["Questions doubles", (s) => pct(s.form.multi_question)],
    ["Réponses en liste", (s) => pct(s.form.list_answers)],
  ];
  const adopt = t.variants ? t.variants.map((v, i) => v.kind === "draft" ? el("button", { type: "button", class: "small", onclick: async () => {
    if (!confirm(`Adopter « ${v.label} » : le profil prendra ces réglages ?`)) return;
    try { await post(`/lab/drafts/${v.id}/adopt`); toast("Brouillon adopté : le profil est à jour."); } catch (e) { toast(e.message, "error"); }
  } }, `Adopter ${t.n_variants === 2 ? `la variante ${i + 1}` : "ce brouillon"}`) : null) : [];
  return el("div", { class: "panel stack" }, el("h2", {}, "Résultats"),
    el("div", { class: "table-wrap" }, el("table", { class: "scores" },
      el("thead", {}, el("tr", {}, el("th", {}, ""), t.scores.map((s) => el("th", { scope: "col" }, s.label)))),
      el("tbody", {}, rows.map(([label, f]) => el("tr", {}, el("th", { scope: "row" }, label), t.scores.map((s) => el("td", {}, String(f(s))))))))),
    el("p", { class: "tiny muted" }, `Critère principal : les cartes gardées par morceau. Calculé sur ${t.scores[0].reviewed} morceau(x) noté(s) sur ${t.items.length} ; les autres ne comptent pas.`),
    el("div", { class: "row" }, adopt));
}

async function labSets() {
  const sets = await get("/lab/sets");
  const list = sets.length ? el("div", { class: "doc-grid" }, sets.map((s) => el("div", { class: "doc-card" }, fiche("",
    el("span", { class: "eyebrow" }, s.mode === "random" ? "Tirage au hasard" : "Sélection à la main"),
    el("a", { class: "title", href: `#/lab/sets/${s.id}` }, s.name),
    el("p", { class: "small" }, plural(s.size, "morceau", "morceaux")),
    el("p", { class: "small muted" }, s.documents.join(" · ")),
    el("div", { class: "grow" }),
    el("div", { class: "row" },
      el("button", { type: "button", class: "small", onclick: () => { location.hash = `#/lab/sets/${s.id}`; } }, "Voir"),
      el("button", { type: "button", class: "small danger", onclick: async () => {
        if (!confirm(`Supprimer le jeu d'essai « ${s.name} » ?`)) return;
        try { await del(`/lab/sets/${s.id}`); toast("Jeu d'essai supprimé."); route(); } catch (e) { toast(e.message, "error"); }
      } }, "Supprimer")))))) : el("div", { class: "empty" }, "Aucun jeu d'essai pour l'instant.");
  clear(main, ...labHead("sets", el("button", { type: "button", class: "primary", onclick: () => { location.hash = "#/lab/sets/new"; } }, "+ Nouveau jeu d'essai")), list);
}

async function testSetView(id) {
  const s = await get(`/lab/sets/${id}`);
  clear(main, el("a", { href: "#/lab/sets", class: "small" }, "← Jeux d'essai"),
    el("h1", { class: "editor-title" }, s.name),
    el("p", { class: "muted small" }, `${s.mode === "random" ? "Tirage au hasard" : "Sélection à la main"} · ${plural(s.size, "morceau", "morceaux")}`),
    ...s.items.map((it, i) => el("details", { class: "panel" },
      el("summary", {}, el("strong", {}, `Morceau ${i + 1}`), ` · ${it.doc_title} · ${it.heading_path || "—"} · ${Math.round(it.text.length / 4)} tokens`),
      el("pre", { class: "chunk-text" }, highlight(it.text)))));
}

async function testSetEditor() {
  const docs = (await get("/documents")).filter((d) => d.chunk_count);
  const name = el("input", { id: "set-name", required: true, maxlength: 120, placeholder: "ex. Procédures, 8 morceaux" });
  let mode = "random";
  const size = el("input", { id: "set-size", type: "number", min: 1, max: 100, value: 8, class: "page-input" });
  const chosen = new Set(), chunks = new Set();
  const body = el("div", { class: "stack" });
  const modes = el("div", { class: "row", role: "group", "aria-label": "Mode" });
  const drawModes = () => clear(modes, [["random", "Tirage au hasard"], ["manual", "Sélection à la main"]].map(([key, label]) =>
    el("button", { type: "button", class: "chip", "aria-pressed": String(mode === key), onclick: () => { mode = key; drawModes(); draw(); } }, label)));
  async function draw() {
    if (mode === "random") {
      clear(body, el("label", { class: "row small", for: "set-size" }, "Nombre de morceaux", size),
        el("p", { class: "small muted" }, "Répartis entre les documents cochés, en évitant les morceaux trop courts."),
        ...docs.map((d) => {
          const cb = el("input", { type: "checkbox", checked: chosen.has(d.id), id: `set-doc-${d.id}` });
          cb.addEventListener("change", () => { if (cb.checked) chosen.add(d.id); else chosen.delete(d.id); });
          return el("label", { class: "row small check", for: `set-doc-${d.id}` }, cb, `${d.title || d.filename} (${plural(d.chunk_count, "morceau", "morceaux")})`);
        }));
    } else {
      clear(body, el("p", { class: "small muted" }, "Ouvrez un document et cochez les morceaux à inclure."),
        ...docs.map((d) => {
          const det = el("details", { class: "panel" }, el("summary", {}, `${d.title || d.filename} (${plural(d.chunk_count, "morceau", "morceaux")})`));
          det.addEventListener("toggle", async () => {
            if (!det.open || det.dataset.loaded) return;
            det.dataset.loaded = "1";
            for (const c of await get(`/documents/${d.id}/chunks`)) {
              const cb = el("input", { type: "checkbox", checked: chunks.has(c.id), id: `set-chunk-${c.id}` });
              cb.addEventListener("change", () => { if (cb.checked) chunks.add(c.id); else chunks.delete(c.id); });
              det.append(el("label", { class: "row small check chunk-pick", for: `set-chunk-${c.id}` }, cb,
                el("span", {}, el("strong", {}, `Morceau ${c.idx + 1}`), ` · ${c.heading_path || "—"} · ${c.tokens} tokens — ${c.text.slice(0, 140)}…`)));
            }
          });
          return det;
        }));
    }
  }
  drawModes();
  draw();
  const go = el("button", { type: "submit", class: "primary" }, "Créer le jeu d'essai");
  const form = el("form", { class: "panel stack" }, el("label", { class: "stack-tight small", for: "set-name" }, "Nom", name), modes, body, el("div", {}, go));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    go.disabled = true;
    try {
      const s = await post("/lab/sets", mode === "random"
        ? { name: name.value, mode, size: Number(size.value), document_ids: [...chosen] }
        : { name: name.value, mode, chunk_ids: [...chunks] });
      toast(`Jeu d'essai « ${s.name} » créé : ${plural(s.size, "morceau", "morceaux")}.`);
      location.hash = "#/lab/sets";
    } catch (err) { toast(err.message, "error"); go.disabled = false; }
  });
  clear(main, el("a", { href: "#/lab/sets", class: "small" }, "← Jeux d'essai"), el("h1", { class: "editor-title" }, "Nouveau jeu d'essai"),
    docs.length ? form : el("div", { class: "empty" }, "Déposez et découpez d'abord un document."));
}

async function labDrafts() {
  const [drafts, profiles] = await Promise.all([get("/lab/drafts"), get("/profiles")]);
  const byId = Object.fromEntries(profiles.map((p) => [p.id, p.name]));
  const pick = el("select", { id: "draft-profile", "aria-label": "Profil de départ" }, profiles.map((p) => el("option", { value: p.id, selected: p.default }, p.name)));
  const create = el("div", { class: "row" }, pick, el("button", { type: "button", class: "primary", onclick: async () => {
    try { const d = await post("/lab/drafts", { profile_id: Number(pick.value) }); location.hash = `#/lab/drafts/${d.id}`; }
    catch (e) { toast(e.message, "error"); }
  } }, "+ Nouveau brouillon"));
  const list = drafts.length ? el("div", { class: "doc-grid" }, drafts.map((d) => el("div", { class: "doc-card" }, fiche("stage-ready",
    el("span", { class: "eyebrow" }, `Brouillon de ${byId[d.profile_id] || "profil supprimé"}`),
    el("a", { class: "title", href: `#/lab/drafts/${d.id}` }, d.label),
    el("p", { class: "small muted" }, `Prompt ${d.spec.prompt_version || "actuel"} · ${STRATEGIES[d.spec.strategy] || d.spec.strategy}`),
    el("div", { class: "grow" }),
    el("div", { class: "row" },
      el("button", { type: "button", class: "small", onclick: () => { location.hash = `#/lab/drafts/${d.id}`; } }, "Modifier"),
      el("button", { type: "button", class: "small quiet", onclick: async () => {
        if (!confirm(`Adopter « ${d.label} » : le profil ${byId[d.profile_id] || ""} prendra ces réglages ?`)) return;
        try { await post(`/lab/drafts/${d.id}/adopt`); toast("Brouillon adopté : le profil est à jour."); } catch (e) { toast(e.message, "error"); }
      } }, "Adopter"),
      el("button", { type: "button", class: "small danger", onclick: async () => {
        if (!confirm(`Supprimer le brouillon « ${d.label} » ?`)) return;
        try { await del(`/lab/drafts/${d.id}`); route(); } catch (e) { toast(e.message, "error"); }
      } }, "Supprimer")))))) : el("div", { class: "empty" }, "Aucun brouillon pour l'instant.");
  clear(main, ...labHead("drafts", create),
    el("p", { class: "small muted" }, "Un brouillon est une copie modifiable d'un profil (consignes, exemples, stratégie, version du prompt…). Le profil ne change qu'à l'adoption."),
    list);
}
