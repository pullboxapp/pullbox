import { mountLocalSort } from "./table-sort.js";
import { mountIssueSearchActions } from "./issue-search-actions.js";

// The page owns one accepted snapshot. Only the two fetch paths below contact sources.
function mountWorkspace(root) {
  const request = new AbortController();
  const cleanActions = mountIssueSearchActions(root);
  const get = selector => root.querySelector(selector);
  const status = get("[data-search-status]");
  const progress = get('[data-testid="issue-search-dc-status"]');
  const failures = get("[data-search-failures]");
  const show = get("[data-show-new]");
  const filter = get("input[type=search]");
  const inspector = get("[data-release-inspector]");
  const details = get("[data-release-content]");
  const close = get("[data-close-inspector]");
  const pending = new Map();
  const known = new Set();
  const blockedTitles = new Set();
  const groups = new Map();
  const tabs = Array.from(root.querySelectorAll('[role="tab"]'));
  let manualTab = false;
  let initial = true;
  let selected;
  let logId;
  let elapsed = 0;

  for (const tab of tabs) {
    const panel = get("#" + tab.getAttribute("aria-controls"));
    const table = panel.querySelector("table");
    const id = panel.id.slice("panel-".length);
    groups.set(id, {
      tab, panel, source: table.tBodies[0], sort: mountLocalSort(table),
      dock: document.getElementById("issue-search-" + id),
    });
  }

  function clearInspector(restore = false) {
    if (!selected) return;
    selected.setAttribute("aria-expanded", "false");
    selected.closest("tr").removeAttribute("data-selected");
    inspector.hidden = true;
    details.replaceChildren();
    if (restore && selected.isConnected) selected.focus();
    selected = null;
  }

  function inspect(button) {
    if (selected === button) return clearInspector(true);
    clearInspector();
    const row = button.closest("tr");
    selected = button;
    selected.setAttribute("aria-expanded", "true");
    row.setAttribute("data-selected", "");
    inspector.dataset.rowKey = row.dataset.rowKey;
    details.replaceChildren(row.querySelector("template").content.cloneNode(true));
    details.querySelector(".issue-review-controls").append(row.lastElementChild.firstElementChild.cloneNode(true));
    inspector.hidden = false;
    inspector.scrollTop = 0;
    root.dispatchEvent(new Event("issue-search:accepted"));
    close.focus({ preventScroll: true });
  }
  close.addEventListener("click", () => clearInspector(true));
  root.addEventListener("keydown", event => {
    if (event.key === "Escape" && selected && !event.defaultPrevented) {
      event.preventDefault();
      clearInspector(true);
    }
  });
  root.addEventListener("click", event => {
    const button = event.target.closest("[data-inspect]");
    if (button) inspect(button);
  });

  function activate(tab) {
    clearInspector();
    for (const group of groups.values()) {
      const active = group.tab === tab;
      group.tab.setAttribute("aria-selected", String(active));
      group.tab.tabIndex = active ? 0 : -1;
      group.panel.hidden = !active;
    }
  }
  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => {
      manualTab = true;
      activate(tab);
    });
    tab.addEventListener("keydown", event => {
      const index = { ArrowRight: (i + 1) % tabs.length, ArrowLeft: (i + tabs.length - 1) % tabs.length,
        Home: 0, End: tabs.length - 1 }[event.key];
      if (index === undefined) return;
      event.preventDefault();
      tabs[index].click();
      tabs[index].focus();
    });
  });

  function refresh() {
    const text = filter.value.trim().toLowerCase();
    for (const group of groups.values()) {
      let count = 0;
      for (const row of group.source.rows) {
        row.hidden = Boolean(text) && !row.textContent.toLowerCase().includes(text);
        if (!row.hidden) count++;
      }
      const total = group.source.rows.length;
      const label = text ? count + " of " + total : String(total);
      group.tab.querySelector("span").textContent = label;
      group.dock.textContent = label;
      const empty = group.panel.querySelector("[data-empty]");
      empty.hidden = count > 0 || initial;
      empty.textContent = text ? "No releases match this filter."
        : group === groups.get("matches") ? "No matching releases found." : "No rejected releases.";
    }
    if (selected?.closest("tr").hidden) clearInspector();
    show.hidden = !pending.size;
    show.textContent = "Show " + pending.size + " new";
    status.textContent = initial ? "Searching sources…" : failures.children.length ? "Partial results"
      : !known.size ? "No results found" : "Search complete";
    if (!initial && elapsed) status.textContent += " · " + elapsed + "ms";
  }
  filter.addEventListener("input", refresh);

  function accept() {
    for (const [name, group] of groups) {
      const batch = Array.from(pending.values()).filter(row => row.dataset.group === name);
      if (!batch.length) continue;
      const y = group.panel.scrollTop;
      const x = group.panel.scrollLeft;
      group.sort.accept(batch);
      group.panel.scrollTo(x, y);
    }
    pending.clear();
    refresh();
    root.dispatchEvent(new Event("issue-search:accepted"));
  }
  show.addEventListener("click", () => {
    accept();
    tabs.find(tab => tab.tabIndex === 0).focus({ preventScroll: true });
  });
  root.addEventListener("issue-search:blocked", event => {
    const {title} = event.detail;
    blockedTitles.add(title);
    clearInspector();
    for (const group of groups.values()) {
      for (const row of group.source.querySelectorAll("tr")) {
        if (row.querySelector("[data-inspect]").textContent === title) group.sort.remove(row.dataset.rowKey);
      }
    }
    for (const [key, row] of pending) {
      if (row.querySelector("[data-inspect]").textContent === title) pending.delete(key);
    }
    refresh();
    filter.focus();
  });

  function receive(html, late) {
    const fragment = document.createElement("template");
    fragment.innerHTML = html;
    const batch = fragment.content.querySelector("[data-search-batch]");
    if (!batch) throw new Error("No results batch");
    if (!late) logId = batch.dataset.searchLogId;
    elapsed += Number(batch.dataset.searchMs) || 0;
    const notices = batch.querySelectorAll("[data-failure]");
    failures.append(...notices);
    if (initial) {
      for (const button of failures.querySelectorAll("button")) button.disabled = true;
    }
    if (!notices.length && batch.hasAttribute("data-partial")) {
      const notice = document.createElement("span");
      notice.textContent = "Some sources returned incomplete results.";
      failures.append(notice);
    }
    const hold = late && known.size > 0;
    for (const row of batch.querySelector("[data-search-rows]").content.querySelectorAll("tr")) {
      if (known.has(row.dataset.rowKey) || blockedTitles.has(row.querySelector("[data-inspect]").textContent)) continue;
      known.add(row.dataset.rowKey);
      pending.set(row.dataset.rowKey, row);
    }
    if (!hold) accept();
    else refresh();
  }

  function endpoint(resource, params = {}) {
    const url = new URL("/htmx/issues/" + root.dataset.issueId + "/" + resource, location.origin);
    if (root.dataset.releaseSelection) url.searchParams.set("release_selection", root.dataset.releaseSelection);
    for (const [key, value] of Object.entries(params)) if (value) url.searchParams.set(key, value);
    return url;
  }

  async function fetchSource(resource, params) {
    const response = await fetch(endpoint(resource, params), { signal: request.signal, cache: "no-store" });
    if (!response.ok || response.redirected) throw new Error(String(response.status));
    return response;
  }

  function reportProgress(step) {
    const messages = {
      cooldown: "Direct Connect search will resume in {seconds} seconds to respect the 45-second hub cooldown.",
      starting: "Starting Direct Connect…", queued: "AirDC++ queued this search.",
      collecting: "Collecting Direct Connect results…", finishing: "Finishing Direct Connect…",
      zero_hubs: "No open hubs. Check your AirDC++ connections.",
    };
    if (step.state === "cooldown") {
      // Announce the wait once, without reading every tick to a screen reader.
      progress.setAttribute("aria-live", progress.dataset.cooldown ? "off" : "polite");
      progress.dataset.cooldown = "true";
    } else {
      delete progress.dataset.cooldown;
      progress.setAttribute("aria-live", "polite");
    }
    progress.textContent = (messages[step.state] || messages.collecting)
      .replace("{seconds}", String(Number(step.remaining_seconds) || 0));
  }

  async function directConnect(source, previous) {
    reportProgress({state: "starting"});
    try {
      const response = await fetchSource("dc-search-results", {retry_source: source, search_log_id: previous});
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = "";
      for (;;) {
        const {done, value} = await reader.read();
        if (done) throw new Error("Direct Connect interrupted");
        buffer = (buffer + value).replaceAll("\r\n", "\n");
        const frames = buffer.split("\n\n");
        buffer = frames.pop();
        for (const frame of frames) {
          if (!frame.startsWith("data:")) continue;
          const data = JSON.parse(frame.slice(5));
          if (data.kind === "progress") reportProgress(data.progress);
          if (data.kind === "results") {
            receive(data.html, true);
            return;
          }
        }
      }
    } finally {
      progress.textContent = "";
    }
  }

  failures.addEventListener("click", async event => {
    const retry = event.target.closest("[data-retry-source]");
    if (!retry || retry.disabled || initial) return;
    const source = retry.dataset.retrySource;
    const previous = retry.dataset.retryLogId;
    const notice = retry.closest("[data-failure]");
    for (const button of failures.querySelectorAll("button")) button.disabled = true;
    retry.setAttribute("aria-busy", "true");
    try {
      if (source.startsWith("dc:")) await directConnect(source, previous);
      else {
        const result = await fetchSource("search-results", {retry_source: source, retry_log_id: previous});
        receive(await result.text(), true);
      }
      notice.remove();
      (show.hidden ? filter : show).focus({preventScroll: true});
    } catch (error) {
      if (error.message === "409") {
        notice.textContent = "This source is no longer available. Run a new search.";
      } else {
        notice.querySelector("span").textContent = "Retry failed. Your results are unchanged.";
      }
    } finally {
      retry.removeAttribute("aria-busy");
      for (const button of failures.querySelectorAll("button")) button.disabled = false;
      refresh();
    }
  });

  function unavailable(message) {
    const notice = document.createElement("span");
    notice.setAttribute("role", "alert");
    notice.textContent = message;
    failures.append(notice);
  }

  async function run() {
    const dc = fetchSource("dc-search-status").then(response => response.json()).catch(() => null);
    try {
      const results = await fetchSource("search-results");
      receive(await results.text(), false);
    } catch (error) {
      if (error.message === "409") {
        unavailable("The selected release has changed. Return to What’s New to refresh it.");
        return;
      }
      unavailable("Search interrupted. Reload to search again.");
    }
    const state = await dc;
    if (!state) unavailable("Direct Connect status unavailable.");
    if (state?.available) await directConnect(null, logId);
  }
  run().catch(() => unavailable("Direct Connect was interrupted.")).finally(() => {
    initial = false;
    for (const button of failures.querySelectorAll("button")) button.disabled = false;
    root.setAttribute("aria-busy", "false");
    if (!manualTab && !groups.get("matches").source.rows.length &&
        groups.get("rejected").source.rows.length &&
        !Array.from(pending.values()).some(row => row.dataset.group === "matches")) {
      activate(groups.get("rejected").tab);
    }
    refresh();
  });
  function dispose(event) {
    if (event.persisted || (event.type === "htmx:beforeCleanupElement" && event.target !== root)) return;
    request.abort();
    cleanActions();
    window.removeEventListener("pagehide", dispose);
    root.removeEventListener("htmx:beforeCleanupElement", dispose);
  }
  root.addEventListener("htmx:beforeCleanupElement", dispose);
  window.addEventListener("pagehide", dispose);
}

const workspace = document.querySelector('[data-testid="issue-search-page"]');
if (workspace) mountWorkspace(workspace);
