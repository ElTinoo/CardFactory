// Small DOM helpers. Card contents come from the LLM: untrusted. They are only ever
// inserted as text (textContent / text nodes), never as HTML.

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === undefined || child === null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function clear(node, ...children) {
  node.replaceChildren(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const CLOZE = /\{\{c(\d+)::(.*?)(?:::(.*?))?\}\}/gs;

/** Cloze text with each deletion highlighted (and its hint, if any). */
export function clozeNodes(text) {
  const out = [];
  let last = 0;
  for (const m of text.matchAll(CLOZE)) {
    out.push(text.slice(last, m.index));
    out.push(el("span", { class: "deletion", title: m[3] ? `indice : ${m[3]}` : `c${m[1]}` }, m[2]));
    last = m.index + m[0].length;
  }
  out.push(text.slice(last));
  return out;
}

export function isCloze(fields) {
  return Object.values(fields).some((v) => /\{\{c\d+::/.test(v));
}

/** A described figure, as cards show it. */
export function figureImage(docId, zoneId) {
  return el("img", { class: "card-figure", src: `/api/documents/${docId}/zones/${zoneId}/image`, alt: "Schéma de la carte", loading: "lazy" });
}

/** A card: question / cloze text first, then the other non-empty fields. */
export function cardView(draft) {
  const entries = Object.entries(draft.fields);
  const cloze = isCloze(draft.fields);
  const [, first] = entries[0] || ["", ""];
  const box = el("div", { class: "card-face" });
  box.append(el("div", { class: "q" }, cloze ? clozeNodes(first) : first));
  for (const [name, value] of entries.slice(1)) {
    if (!value) continue;
    box.append(el("div", { class: "a" }, cloze ? el("span", { class: "field-name" }, `${name} : `) : null, value));
  }
  if (draft.zone_id) box.append(figureImage(draft.document_id, draft.zone_id));  // under the answer, as in Anki
  return box;
}

/** The fields and tags of a card, to edit: `values()` gives what the API expects. Ctrl+Enter saves, Escape cancels. */
export function cardForm(draft, { save, cancel }) {
  const inputs = {};
  const form = el("form", { class: "edit-form" });
  for (const [name, value] of Object.entries(draft.fields)) {
    const id = `field-${name.replace(/\W+/g, "-")}`;
    inputs[name] = el("textarea", { name, id, rows: Math.min(8, Math.max(2, value.split("\n").length + 1)) });
    inputs[name].value = value;
    form.append(el("label", { for: id }, name), inputs[name]);
  }
  const tags = el("input", { name: "tags", id: "field-tags", value: draft.tags });
  form.append(el("label", { for: "field-tags" }, "Tags"), tags);
  form.addEventListener("submit", (e) => { e.preventDefault(); save(); });
  form.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save(); }
    if (e.key === "Escape") { e.stopPropagation(); cancel(); }
  });
  const values = () => ({ fields: Object.fromEntries(Object.entries(inputs).map(([k, t]) => [k, t.value])), tags: tags.value });
  return { form, values, focus: () => Object.values(inputs)[0].focus() };
}

export const STATUS_LABELS = {
  uploaded: "Déposé",
  extracting: "Extraction…",
  chunked: "Découpé",
  error: "Erreur",
  generating: "Génération…",
  in_review: "À relire",
  validated: "Validé",
  in_anki: "Dans Anki",
  to_review: "À relire",
  accepted: "Gardée",
  edited: "Modifiée",
  rejected: "Rejetée",
};

export function badge(status) {
  return el("span", { class: `badge badge-${status}` }, STATUS_LABELS[status] || status);
}

export function ago(seconds) {
  if (seconds < 90) return "à l'instant";
  if (seconds < 3600) return `il y a ${Math.round(seconds / 60)} min`;
  if (seconds < 86400 * 2) return `il y a ${Math.round(seconds / 3600)} h`;
  return `il y a ${Math.round(seconds / 86400)} j`;
}

export function toast(message, kind = "info") {
  const host = document.getElementById("toasts");
  const node = el("div", { class: `toast toast-${kind}`, role: kind === "error" ? "alert" : "status" }, message);
  host.append(node);
  setTimeout(() => node.remove(), kind === "error" ? 6000 : 3000);
}
