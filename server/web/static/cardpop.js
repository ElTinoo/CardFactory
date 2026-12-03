import { clear, el } from "./ui.js";

// The panel of the cards behind a passage: shown while hovering it, kept open by a click or a tap. At the bottom on a phone.

const CLOSE_DELAY = 250;  // the time to go from the passage to the panel

/** `content(keys)` gives the nodes to show; `onchange(keys)` (null when closed) lets the caller light the passages up. */
export function cardPop({ content, onchange }) {
  let keys = null, anchor = null, pinned = false, timer = null;
  const body = el("div", { class: "stack" });
  const node = el("div", { class: "card-pop", role: "dialog", "aria-label": "Cartes de ce passage", hidden: true },
    el("button", { type: "button", class: "card-pop-close", "aria-label": "Fermer", onclick: () => close(true) }, "×"), body);

  function position() {
    node.style.left = node.style.top = node.style.maxHeight = "";
    if (matchMedia("(max-width: 640px)").matches || !anchor?.isConnected) return;  // the style sheet places it
    // Never over the passage: below if it fits, else on the side with more room, scrolling inside.
    const a = anchor.getBoundingClientRect(), gap = 6, header = 72;
    const under = innerHeight - a.bottom - gap - 8, over = a.top - gap - header;
    const below = node.offsetHeight <= under || under >= over;
    node.style.maxHeight = `${Math.max(120, Math.min(520, below ? under : over))}px`;
    node.style.left = `${Math.max(8, Math.min(a.left, innerWidth - node.offsetWidth - 8))}px`;
    node.style.top = `${below ? a.bottom + gap : a.top - gap - node.offsetHeight}px`;
  }
  function reveal() {  // on a phone, the passage stays in sight above the panel
    if (!matchMedia("(max-width: 640px)").matches) return;
    const hidden = anchor.getBoundingClientRect().bottom + 16 - node.getBoundingClientRect().top;
    if (hidden > 0) scrollBy({ top: hidden });
  }
  function open(newKeys, newAnchor, pin) {
    clearTimeout(timer);
    if (pinned && !pin) return;
    const same = keys && !node.hidden && newAnchor === anchor;
    [keys, anchor, pinned] = [newKeys, newAnchor, pin];
    node.classList.toggle("pinned", pinned);
    if (same) { if (pin) reveal(); return; }
    node.hidden = false;
    clear(body, content(keys));
    node.scrollTop = 0;
    position();
    if (pin) reveal();
    onchange(keys);
  }
  function close(back = false) {
    clearTimeout(timer);
    if (node.hidden) return;
    const from = anchor;
    node.hidden = true;
    [keys, anchor, pinned] = [null, null, false];
    onchange(null);
    if (back && from?.isConnected) from.focus?.({ preventScroll: true });
  }
  const later = () => { clearTimeout(timer); if (!pinned) timer = setTimeout(() => close(), CLOSE_DELAY); };

  node.addEventListener("pointerenter", () => clearTimeout(timer));
  node.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") later(); });
  const alive = (fn) => function handler(e) {  // listeners on the page go away with the panel
    if (!node.isConnected) { for (const t of ["pointerdown", "keydown", "scroll"]) document.removeEventListener(t, handler, true); return; }
    if (!node.hidden) fn(e);
  };
  document.addEventListener("pointerdown", alive((e) => { if (!node.contains(e.target) && !e.target.closest?.("[data-cards]")) close(); }), true);
  document.addEventListener("keydown", alive((e) => { if (e.key === "Escape") { e.stopPropagation(); close(true); } }), true);
  document.addEventListener("scroll", alive((e) => { if (!node.contains(e.target)) position(); }), true);

  return {
    node, close,
    refresh() { if (!node.hidden) clear(body, content(keys)); },
    /** Make a passage open the panel; `first`: the one reached with the keyboard among those of the same cards. */
    bind(target, ids, first) {
      target.dataset.cards = ids.join(" ");
      target.addEventListener("pointerenter", (e) => { if (e.pointerType === "mouse") open(ids, target, false); });
      target.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") later(); });
      target.addEventListener("click", () => open(ids, target, true));
      if (!first) return target;
      target.tabIndex = 0;
      target.setAttribute("role", "button");
      target.setAttribute("aria-label", ids.length === 1 ? "Voir la carte de ce passage" : `Voir les ${ids.length} cartes de ce passage`);
      target.addEventListener("keydown", (e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        e.preventDefault();
        open(ids, target, true);
        node.querySelector("button.small, button")?.focus();
      });
      return target;
    },
  };
}
