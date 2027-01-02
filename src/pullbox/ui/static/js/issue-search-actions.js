// A queued direct attempt is durable. AirDC++ can return a 201 for an
// ambiguous mutation, so only a confirmed client state proves delivery there.
const confirmed = new Set(["sent", "downloading", "paused", "finalizing", "post_processing", "completed"]);

// The page owns one issue. A request for any release guards both tabs and the inspector.
export function mountIssueSearchActions(root) {
  const notice = root.querySelector("[data-acquisition-status]");
  const message = notice.querySelector("[data-acquisition-message]");
  const check = notice.querySelector("[data-check-grab]");
  const downloads = notice.querySelector("a");
  const keyOf = button => button.closest("[data-row-key]")?.dataset.rowKey;
  let state = "ready";
  let selected;
  let disposed = false;

  function refresh() {
    for (const button of root.querySelectorAll("[data-release-action], [data-block-title]")) {
      const pending = state === "pending" && button === selected.button;
      button.disabled = !pending && state !== "ready";
      if (pending) button.setAttribute("aria-disabled", "true");
      else {
        button.removeAttribute("aria-disabled");
        if (button.hasAttribute("aria-busy")) {
          // An inspector opened during submission can inherit a busy row button.
          button.removeAttribute("aria-busy");
          const spinner = button.querySelector("[data-grab-spinner]");
          if (spinner) spinner.hidden = true;
        }
      }
      if (state === "queued" && button.hasAttribute("data-release-action") && keyOf(button) === selected.key) {
        button.querySelector("[data-grab-label]").textContent = "Queued";
      }
    }
  }

  function outcome(next, text) {
    if (disposed) return;
    const restoreFocus = [selected.button, check, document.body].includes(document.activeElement);
    state = next;
    refresh();
    notice.hidden = !text;
    message.setAttribute("role", next === "queued" || selected.block ? "status" : "alert");
    message.textContent = text;
    downloads.hidden = !["queued", "uncertain", "active"].includes(next);
    check.hidden = next !== "uncertain";
    if (text && !selected.block) {
      root.dispatchEvent(new CustomEvent("issue-search:outcome", {
        detail: { state: next === "ready" ? "failed" : next, issueId: selected.issueId },
      }));
    }
    if (restoreFocus) {
      const focus = next === "uncertain" ? check : !downloads.hidden ? downloads
        : next === "blocked" ? message : selected.button;
      focus.focus({ preventScroll: true });
    }
  }

  function unknown() {
    outcome("uncertain", "Could not confirm the download of " + selected.title + ".");
  }

  async function checkStatus() {
    if (state !== "uncertain" || check.disabled) return;
    check.disabled = true;
    try {
      const response = await fetch("/api/v1/downloads/queue", { cache: "no-store" });
      if (response.ok) {
        const queue = await response.json();
        const active = queue.find(job => job.issue_id === selected.issueId
          && (selected.downloadId ? job.id === selected.downloadId : job.title === selected.title)
          && confirmed.has(job.state));
        if (active) {
          outcome("queued", "Download queued");
          return;
        }
      }
    } catch {
      // A failed read or absent queue entry cannot establish that the submission failed.
    } finally {
      check.disabled = false;
    }
    check.textContent = "Check again";
    unknown();
  }

  async function grab(action) {
    const result = action.result;
    const route = result.direct_attempt_id ? "direct-grab" : result.dc_route_token ? "dc-grab" : "grab";
    const endpoint = action.selection
      ? "/api/v1/whats-new/grab"
      : "/api/v1/issues/" + action.issueId + "/" + route;
    const headers = { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() };
    if (action.expectedFile) headers["X-Pullbox-Expected-File"] = action.expectedFile;
    let response;
    try {
      response = await fetch(endpoint, {
        method: "POST", headers,
        body: JSON.stringify(action.selection ? { selection: action.selection, result } : result),
        signal: AbortSignal.timeout(60000),
      });
    } catch {
      unknown();
      return;
    }
    const body = await _readJsonBody(response) || {};
    if (response.ok && !response.redirected) {
      if (confirmed.has(body.status) || (route === "direct-grab" && body.status === "queued")) {
        outcome("queued", "Download queued");
      } else {
        selected.downloadId = body.download_id;
        unknown();
      }
      return;
    }
    const detail = _extractApiErrorMessage(response, body, "Grab failed.");
    if (response.status === 409 && /already has an? (?:active )?(?:download|Grab request)/i.test(detail)) {
      outcome("active", detail);
      return;
    }
    if (response.redirected || response.status === 408
        || (response.status >= 500 && !([502, 503].includes(response.status) && body.detail))
        || /did not confirm|unconfirmed|check downloads|submission hold/i.test(detail)) {
      unknown();
      return;
    }
    if ([401, 403].includes(response.status)
        || /library copy changed|before searching again|already has a library file|reload what's new/i.test(detail)) {
      outcome("blocked", detail);
      return;
    }
    outcome("ready", detail);
  }

  async function block(button) {
    try {
      await _postBlocklist("/api/v1/blocklist", readCsrfTokenFromBody(), {
        release_title: button.dataset.blockTitle,
        issue_id: Number(button.dataset.issueId),
        series_id: Number(button.dataset.seriesId),
      });
    } catch (error) {
      outcome("ready", error.message || "Failed to block release.");
      return;
    }
    if (disposed) return;
    root.dispatchEvent(new CustomEvent("issue-search:blocked", {
      detail: { key: selected.key, title: button.dataset.blockTitle },
    }));
    outcome("ready", "Release blocked.");
  }

  async function activate(event) {
    const button = event.target.closest("button[data-release-action], button[data-block-title]");
    if (!button || button.disabled || state !== "ready") return;
    const blocking = button.hasAttribute("data-block-title");
    const action = blocking ? {} : JSON.parse(button.dataset.releaseAction);
    selected = { ...action, key: keyOf(button), button, block: blocking };
    const review = blocking ? {
      title: "Block release?", confirmText: "Block",
      message: "Hide " + button.dataset.blockTitle + " from future search results?",
    } : action.review;
    state = "pending";
    refresh();
    if (review) {
      const confirmed = await window.pbConfirm(review);
      if (disposed) return;
      if (document.activeElement?.closest("#pb-confirm-dialog")) button.focus({ preventScroll: true });
      if (!confirmed || !root.contains(button) || keyOf(button) !== selected.key) {
        outcome("ready", "");
        return;
      }
    }
    notice.hidden = true;
    button.setAttribute("aria-busy", "true");
    const spinner = button.querySelector("[data-grab-spinner]");
    const timer = setTimeout(() => { if (spinner) spinner.hidden = false; }, 200);
    try {
      if (blocking) await block(button);
      else await grab(action);
    } finally {
      clearTimeout(timer);
      if (spinner) spinner.hidden = true;
      button.removeAttribute("aria-busy");
    }
  }

  root.addEventListener("click", activate);
  root.addEventListener("issue-search:accepted", refresh);
  check.addEventListener("click", checkStatus);
  return () => {
    disposed = true;
    root.removeEventListener("click", activate);
    root.removeEventListener("issue-search:accepted", refresh);
    check.removeEventListener("click", checkStatus);
  };
}
