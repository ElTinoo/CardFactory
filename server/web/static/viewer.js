// The page viewer: a page of the document full screen, to read it. Pages one after the other (buttons, arrow keys),
// three sizes: the whole page, the width of the screen, twice that (zoomed in, rendered larger).
import { el, clear } from "./ui.js";

const SIZES = [
  { key: "fit", label: "Page entière", width: 1440 },
  { key: "width", label: "Largeur", width: 1440 },
  { key: "zoom", label: "Zoom ×2", width: 2400 },
];
let size = "width";  // kept from one opening to the next

export function pageViewer({ docId, pages, start, title }) {
  let at = Math.max(0, pages.indexOf(start));
  const src = (n) => `/api/documents/${docId}/pages/${n}/image?w=${SIZES.find((s) => s.key === size).width}&f=jpg`;
  const img = el("img", { class: "viewer-page", alt: "" });
  const stage = el("div", { class: "viewer-stage" }, img);
  const label = el("span", { class: "viewer-at" });
  const prev = el("button", { type: "button", class: "small", "aria-label": "Page précédente", onclick: () => go(at - 1) }, "‹");
  const next = el("button", { type: "button", class: "small", "aria-label": "Page suivante", onclick: () => go(at + 1) }, "›");
  const sizes = el("div", { class: "row viewer-sizes", role: "group", "aria-label": "Taille" });
  const close = el("button", { type: "button", class: "small", onclick: () => dialog.close() }, "Fermer");
  const dialog = el("dialog", { class: "viewer", tabindex: "-1", "aria-label": `Pages de « ${title} »` },
    el("div", { class: "viewer-bar row" }, el("strong", { class: "viewer-title" }, title), label, prev, next,
      el("span", { class: "spacer" }), sizes, close),
    stage);

  function drawSizes() {
    clear(sizes, ...SIZES.map((s) => el("button", { type: "button", class: `small chip${s.key === size ? " active" : ""}`,
      "aria-pressed": String(s.key === size), onclick: () => { size = s.key; show(); } }, s.label)));
  }
  function show() {
    const n = pages[at];
    stage.className = `viewer-stage size-${size}`;
    img.src = src(n);
    img.alt = `Page ${n}`;
    label.textContent = `Page ${n} · ${at + 1} / ${pages.length}`;
    prev.disabled = at === 0;
    next.disabled = at === pages.length - 1;
    dialog.scrollTo(0, 0);
    drawSizes();
    if (at + 1 < pages.length) new Image().src = src(pages[at + 1]);  // the next one is ready when asked
  }
  function go(i) {
    if (i < 0 || i >= pages.length || i === at) return;
    at = i;
    show();
  }
  dialog.addEventListener("keydown", (e) => {
    if (e.target.closest("button") && (e.key === " " || e.key === "Enter")) return;
    if (e.key === "ArrowRight" || e.key === "PageDown" && size === "fit") { go(at + 1); e.preventDefault(); }
    else if (e.key === "ArrowLeft" || e.key === "PageUp" && size === "fit") { go(at - 1); e.preventDefault(); }
    else if (e.key === "+" || e.key === "=") { size = size === "fit" ? "width" : "zoom"; show(); }
    else if (e.key === "-") { size = size === "zoom" ? "width" : "fit"; show(); }
  });
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  show();
  dialog.showModal();
  dialog.focus();
  return dialog;
}
