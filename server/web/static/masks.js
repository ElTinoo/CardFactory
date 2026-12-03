import { clear, el } from "./ui.js";

// The mask editor of a figure (Image Occlusion): rectangles over the image, in fractions of it. Mouse, finger or keyboard.

const MIN = 0.012;  // smallest side when drawing or resizing
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const round = (v) => Math.round(v * 10000) / 10000;

/** `masks` is edited in place; `onchange()` after each change. Returns the node. */
export function maskEditor({ src, alt, masks, disabled, onchange }) {
  let selected = -1, adding = false;
  const layer = el("div", { class: "mask-layer" });
  const img = el("img", { src, alt, draggable: "false" });
  img.addEventListener("error", () => { sheet.replaceChildren(el("p", { class: "small muted mask-gone" }, "Image indisponible : le PDF d'origine a été purgé.")); });
  const sheet = el("div", { class: `mask-sheet${disabled ? " fixed" : ""}` }, img, layer);
  const tools = el("div", { class: "row small" });
  const changed = () => { draw(); onchange(); };

  const at = (e) => {
    const r = layer.getBoundingClientRect();
    return [clamp((e.clientX - r.left) / r.width, 0, 1), clamp((e.clientY - r.top) / r.height, 0, 1)];
  };
  const place = (node, m) => {  // through the CSSOM (the CSP refuses inline style attributes)
    node.style.left = `${m.x0 * 100}%`;
    node.style.top = `${m.y0 * 100}%`;
    node.style.width = `${(m.x1 - m.x0) * 100}%`;
    node.style.height = `${(m.y1 - m.y0) * 100}%`;
  };
  const move = (m, dx, dy) => {
    dx = clamp(dx, -m.x0, 1 - m.x1);
    dy = clamp(dy, -m.y0, 1 - m.y1);
    return { ...m, x0: round(m.x0 + dx), x1: round(m.x1 + dx), y0: round(m.y0 + dy), y1: round(m.y1 + dy) };
  };
  const resize = (m, dx, dy) => ({ ...m, x1: round(clamp(m.x1 + dx, Math.min(1, m.x0 + MIN), 1)), y1: round(clamp(m.y1 + dy, Math.min(1, m.y0 + MIN), 1)) });

  /** Follow the pointer from `e` on: `update(x, y)` at each move, `done(moved)` at the end (a cancelled gesture too). */
  function follow(e, update, done) {
    e.preventDefault();
    e.stopPropagation();
    const id = e.pointerId;
    let moved = false;
    layer.setPointerCapture(id);
    const onMove = (ev) => { if (ev.pointerId === id) { moved = true; update(...at(ev)); } };
    const onEnd = (ev) => {
      if (ev.pointerId !== id) return;
      layer.removeEventListener("pointermove", onMove);
      layer.removeEventListener("pointerup", onEnd);
      layer.removeEventListener("pointercancel", onEnd);
      done(moved);
    };
    layer.addEventListener("pointermove", onMove);
    layer.addEventListener("pointerup", onEnd);
    layer.addEventListener("pointercancel", onEnd);
  }

  function drag(e, i, change) {
    if (disabled || adding || e.button !== 0) return;
    const [x, y] = at(e), before = masks[i];
    const node = layer.children[i];
    selected = i;
    for (const n of layer.children) n.classList.toggle("selected", n === node);
    drawTools();
    follow(e, (nx, ny) => { masks[i] = change(before, nx - x, ny - y); place(node, masks[i]); },
      (moved) => { if (moved) changed(); else draw(); layer.children[i]?.focus({ preventScroll: true }); });
  }

  layer.addEventListener("pointerdown", (e) => {
    if (disabled || e.button !== 0) return;
    if (!adding) { if (e.target === layer && selected >= 0) { selected = -1; draw(); } return; }
    const [x, y] = at(e);
    const temp = el("div", { class: "mask selected" });
    let m = null;
    layer.append(temp);
    follow(e, (nx, ny) => {
      m = { label: "", x0: round(Math.min(x, nx)), y0: round(Math.min(y, ny)), x1: round(Math.max(x, nx)), y1: round(Math.max(y, ny)) };
      place(temp, m);
    }, () => {
      temp.remove();
      if (!m || m.x1 - m.x0 < MIN || m.y1 - m.y0 < MIN) return;  // a tap, not a mask
      masks.push(m);
      selected = masks.length - 1;
      changed();
    });
  });

  const remove = (i) => { masks.splice(i, 1); selected = -1; changed(); };

  function keys(e, i) {
    const step = e.altKey ? 0.002 : 0.01;
    const delta = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[e.key];
    if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); remove(i); return; }
    if (!delta) return;
    e.preventDefault();
    masks[i] = (e.shiftKey ? resize : move)(masks[i], ...delta);
    changed();
    layer.children[i].focus({ preventScroll: true });
  }

  function draw() {
    clear(layer, masks.map((m, i) => {
      const name = `Cache ${i + 1}${m.label ? ` : ${m.label}` : ""}`;
      const node = el("div", { class: `mask${i === selected ? " selected" : ""}`, title: name, "aria-label": name, role: "button",
        tabindex: disabled ? null : 0, onpointerdown: (e) => drag(e, i, move), onkeydown: (e) => keys(e, i),
        onfocus: () => { if (selected !== i && !disabled) { selected = i; for (const n of layer.children) n.classList.toggle("selected", n === node); drawTools(); } } },
        el("span", { class: "mask-number", "aria-hidden": "true" }, String(i + 1)),
        disabled ? null : el("span", { class: "mask-handle", "aria-hidden": "true", onpointerdown: (e) => drag(e, i, resize) }));
      place(node, m);
      return node;
    }));
    drawTools();
  }

  function drawTools() {
    sheet.classList.toggle("adding", adding);
    if (disabled) return;
    const m = masks[selected];
    clear(tools,
      el("button", { type: "button", class: "chip", "aria-pressed": String(adding), onclick: () => { adding = !adding; selected = -1; draw(); } }, "Ajouter des caches"),
      m ? el("button", { type: "button", class: "small quiet danger", onclick: () => remove(selected) }, `Supprimer le cache ${selected + 1}`) : null,
      el("span", { class: "muted" }, adding ? "Dessinez un rectangle sur chaque étiquette à cacher."
        : m ? (m.label ? `« ${m.label} »` : "") : "Touchez un cache pour le déplacer ; son coin le redimensionne."));
  }

  draw();
  return el("div", { class: "stack-tight" }, sheet, disabled ? null : tools);
}
