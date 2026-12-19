"use strict";

/* Destructive-action confirmations. The queue works with JS disabled; this is an extra. */
document.addEventListener("submit", function (event) {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  const message = form.dataset.confirm;
  if (message && !window.confirm(message)) event.preventDefault();
});

/* ------------------------------------------------------------------ drag & drop
 * Pointer events, not HTML5 DnD: the same code path works with a mouse and a finger.
 * Ordering is persisted as the full id list for the lane, so the server can reject
 * a stale tab instead of silently dropping rows.
 */

const DRAG_THRESHOLD = 4;
let drag = null;

function afterElement(list, y) {
  const items = Array.from(list.querySelectorAll(".qitem:not(.dragging)"));
  let closest = null;
  let closestOffset = Number.NEGATIVE_INFINITY;
  for (const item of items) {
    const box = item.getBoundingClientRect();
    const offset = y - box.top - box.height / 2;
    if (offset < 0 && offset > closestOffset) {
      closestOffset = offset;
      closest = item;
    }
  }
  return closest;
}

function autoScroll(y) {
  const margin = 64;
  const speed = 12;
  if (y < margin) window.scrollBy(0, -speed);
  else if (y > window.innerHeight - margin) window.scrollBy(0, speed);
}

async function persist(list) {
  const ids = Array.from(list.querySelectorAll(".qitem")).map(function (el) {
    return Number(el.dataset.id);
  });
  try {
    const res = await fetch("/queue/reorder", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ lane: list.dataset.lane, ids: ids }),
      keepalive: true,
    });
    if (!res.ok) {
      const body = await res.json().catch(function () { return {}; });
      throw new Error(body.error || "HTTP " + res.status);
    }
    // The server may have paused the runner and lifted a new head above the drop
    // point, so the DOM order is no longer the truth. Reload rather than guess.
    window.location.reload();
  } catch (err) {
    console.error("reorder failed:", err);
    window.alert("Could not save the new order: " + err.message);
    window.location.reload();
  }
}

document.addEventListener("pointerdown", function (event) {
  if (typeof event.button === "number" && event.button !== 0) return;
  const handle = event.target.closest("[data-drag]");
  if (!handle) return;
  const item = handle.closest(".qitem");
  const list = item ? item.parentElement : null;
  if (!item || !list || !list.dataset.lane) return;

  drag = { item: item, list: list, handle: handle, id: event.pointerId, y0: event.clientY, moved: false };
  try { handle.setPointerCapture(event.pointerId); } catch (e) {}
  document.documentElement.classList.add("is-dragging");
  event.preventDefault();
});

document.addEventListener("pointermove", function (event) {
  if (!drag || event.pointerId !== drag.id) return;
  if (!drag.moved && Math.abs(event.clientY - drag.y0) < DRAG_THRESHOLD) return;
  if (!drag.moved) {
    drag.moved = true;
    drag.item.classList.add("dragging");
  }
  const after = afterElement(drag.list, event.clientY);
  if (after === null) drag.list.appendChild(drag.item);
  else drag.list.insertBefore(drag.item, after);
  autoScroll(event.clientY);
});

function endDrag(event) {
  if (!drag) return;
  if (event && typeof event.pointerId === "number" && event.pointerId !== drag.id) return;
  const current = drag;
  drag = null;
  document.documentElement.classList.remove("is-dragging");
  current.item.classList.remove("dragging");
  try { current.handle.releasePointerCapture(event.pointerId); } catch (e) {}
  if (current.moved) persist(current.list);
}

document.addEventListener("pointerup", endDrag);
document.addEventListener("pointercancel", endDrag);

/* Reset-limit dropdown: native <details> opens it; close on outside click or Esc. */
document.querySelectorAll("details.reset-menu").forEach(function (menu) {
  document.addEventListener("click", function (event) {
    if (menu.open && !menu.contains(event.target)) menu.open = false;
  });
  menu.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && menu.open) {
      menu.open = false;
      const summary = menu.querySelector("summary");
      if (summary) summary.focus();
    }
  });
});

/* ------------------------------------------------------------------ config filter
 * No term: the panels behave normally (collapsed by default, click to open).
 * A term: flatten every panel into one list of matching keys — the group chrome is
 * irrelevant while searching, and forcing panels open would bury the hits in headers.
 * The open/closed state the operator had is remembered and restored when cleared.
 */
(function () {
  const input = document.getElementById("cfg-q");
  if (!input) return;
  const wrap = document.querySelector("[data-config-groups]");
  if (!wrap) return;
  const groups = Array.from(wrap.querySelectorAll(".cfg-group"));
  const rows = Array.from(wrap.querySelectorAll("tr[data-search]"));
  const count = document.getElementById("cfg-count");
  const empty = document.getElementById("cfg-empty");
  const total = rows.length;
  let savedOpen = null;      // group open states before the filter took over

  function keyCount(n) {
    return n + (n === 1 ? " key" : " keys");
  }

  function apply() {
    const terms = input.value.toLowerCase().split(/\s+/).filter(Boolean);

    if (!terms.length) {
      wrap.classList.remove("is-filtering");
      for (const row of rows) row.hidden = false;
      for (const group of groups) {
        group.hidden = false;
        if (savedOpen !== null && group.dataset.group in savedOpen) {
          group.open = savedOpen[group.dataset.group];
        }
        const label = group.querySelector(".cfg-n");
        if (label) label.textContent = keyCount(group.querySelectorAll("tr[data-search]").length);
      }
      savedOpen = null;
      if (count) count.textContent = keyCount(total);
      if (empty) empty.hidden = true;
      return;
    }

    if (savedOpen === null) {
      savedOpen = {};
      for (const group of groups) savedOpen[group.dataset.group] = group.open;
    }
    wrap.classList.add("is-filtering");

    let shown = 0;
    for (const row of rows) {
      const hit = terms.every(function (t) { return row.dataset.search.indexOf(t) !== -1; });
      row.hidden = !hit;
      if (hit) shown++;
    }
    for (const group of groups) {
      const visible = group.querySelectorAll("tr[data-search]:not([hidden])").length;
      group.hidden = visible === 0;
      group.open = visible > 0;
    }
    if (count) count.textContent = shown + " of " + keyCount(total);
    if (empty) empty.hidden = shown !== 0 || total === 0;
  }

  input.addEventListener("input", apply);
  input.addEventListener("keydown", function (event) {
    // Esc clears even where the browser's own search-clear does not fire an input.
    if (event.key === "Escape" && input.value) {
      input.value = "";
      apply();
    }
  });
  apply();
})();
