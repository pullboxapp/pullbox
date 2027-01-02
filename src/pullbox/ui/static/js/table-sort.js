const mounted = new WeakMap();

function compare(left, right, direction) {
  if (left === right) return 0;
  if (left == null) return 1;
  if (right == null) return -1;
  return left < right ? -direction : direction;
}

/** Mount an accepted snapshot. The caller supplies stable row keys and typed sort values. */
export function mountLocalSort(table) {
  if (mounted.has(table)) return mounted.get(table);

  const body = table.tBodies[0];
  const rows = new Map();
  const headers = Array.from(table.tHead.querySelectorAll("button[data-local-sort]"), button => ({
    button,
    states: JSON.parse(button.dataset.sortStates),
  }));
  let sort = null;

  function render() {
    // Map insertion order is the original relevance order, including after a column change.
    const ordered = Array.from(rows.values());
    if (sort) {
      const { key, direction } = sort;
      ordered.sort((a, b) => compare(a.values[key], b.values[key], direction));
    }
    body.replaceChildren(...ordered.map(item => item.row));
  }

  function accept(batch) {
    for (const row of batch) {
      const key = row.dataset.rowKey;
      if (!key) throw new Error("A local sort row requires a stable key");
      if (!rows.has(key)) rows.set(key, { row, values: JSON.parse(row.dataset.sortValues) });
    }
    // The server already rendered the initial order. Keep it intact on mount and replay.
    if (rows.size !== body.rows.length) render();
  }

  accept(body.rows);
  for (const { button, states } of headers) {
    button.addEventListener("click", () => {
      const applied = button.value;
      const state = states[applied];
      if (!state?.order) return;
      sort = { key: button.dataset.localSort, direction: state.order === "descending" ? -1 : 1 };
      render();
      for (const header of headers) {
        const next = header.states[applied] ?? header.states[""];
        const control = header.button;
        const cell = control.closest("th");
        if (next.order) cell.setAttribute("aria-sort", next.order);
        else cell.removeAttribute("aria-sort");
        control.value = next.next;
        control.setAttribute("aria-label", next.label);
        control.querySelector("svg path").setAttribute("d", next.path);
      }
    });
  }
  function remove(key) {
    const entry = rows.get(key);
    if (!entry) return;
    rows.delete(key);
    entry.row.remove();
  }

  const controller = { accept, remove };
  mounted.set(table, controller);
  return controller;
}
