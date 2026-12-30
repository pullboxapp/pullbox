/* Durable, non-destructive series folder reconciliation. */
function seriesRescan(seriesId) {
  return {
    open: false, busy: false, loading: false, reviewing: false, error: "", sizeStatus: "",
    report: { job: null, counts: {}, items: [], page: 1, pages: 0 },
    timer: null, disposed: false, trigger: null, pendingPage: null, fileReport: null,
    requestedJob: new URLSearchParams(window.location.search).get("rescan"),
    init: function () {
      this.loadReport(1);
      if (this.requestedJob) this.showReport();
    },
    destroy: function () {
      this.disposed = true;
      clearTimeout(this.timer);
    },
    request: async function (url, options) {
      var response = await fetch(url, options || { cache: "no-store" });
      var data = await response.json();
      if (!response.ok) throw new Error((data.error && data.error.message) || data.detail || "Rescan request failed.");
      return data;
    },
    showReport: function (trigger) {
      this.trigger = trigger;
      this.open = true;
      this.$nextTick(() => requestAnimationFrame(() => {
        if (!this.open || this.disposed) return;
        const dialog = this.$refs.dialog;
        if (!dialog.contains(document.activeElement)) dialog.focus({ preventScroll: true });
      }));
    },
    closeReport: function () {
      this.open = false;
      const fallback = this.report.job ? this.$refs.results : this.$refs.rescanFolder;
      const target = this.trigger?.isConnected && !this.trigger.disabled ? this.trigger : fallback;
      target?.focus({ preventScroll: true });
    },
    syncStatus() {
      const sync = this.report.sync;
      if (!sync) return "";
      const current = this.fileReport?.id === sync.id ? this.fileReport : sync;
      if (current.state === "PAUSED") return "Comic file synchronization paused.";
      if (current.active) return "Synchronizing metadata for " + sync.total + (sync.total === 1 ? " comic." : " comics.");
      if (current.attention) return current.attention + (current.attention === 1 ? " comic file needs review." : " comic files need review.");
      if (current.state !== "COMPLETED") return "Comic file synchronization did not finish. Registrations were kept.";
      return "Comic file synchronization complete.";
    },
    reviewSync() {
      const id = this.report.sync.id;
      this.closeReport();
      this.$nextTick(() => this.$dispatch("review-rescan-sync", id));
    },
    trapFocus: function (event) {
      if (!this.open) return;
      var elements = Array.from(this.$refs.dialog.querySelectorAll('button:not([disabled]), a[href], [tabindex="0"]'))
        .filter(function (el) { return el.getClientRects().length > 0; });
      var first = elements[0], last = elements[elements.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === this.$refs.dialog)) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || document.activeElement === this.$refs.dialog)) {
        event.preventDefault(); first.focus();
      }
    },
    start: async function (trigger) {
      if (this.busy || (this.report.job && this.report.job.active)) return;
      this.busy = true;
      this.sizeStatus = "";
      this.error = "";
      try {
        var data = await this.request("/api/v1/series/" + seriesId + "/rescan", {
          method: "POST", headers: { "X-CSRF-Token": readCsrfTokenFromBody() },
        });
        this.requestedJob = data.job_id;
        this.showReport(trigger);
        await this.loadReport(1);
      } catch (err) {
        this.error = err.message;
        this.showReport(trigger);
      } finally { this.busy = false; }
    },
    loadReport: async function (page) {
      if (this.disposed) return;
      if (this.loading) { this.pendingPage = page || 1; return; }
      this.loading = true;
      clearTimeout(this.timer);
      try {
        var query = new URLSearchParams({ page: page || 1 });
        if (this.requestedJob) query.set("job_id", this.requestedJob);
        var data = await this.request("/api/v1/series/" + seriesId + "/rescan?" + query);
        if (this.disposed) return;
        var finishedNewJob = data.job && !data.job.active &&
          (!this.report.job || this.report.job.active || this.report.job.id !== data.job.id);
        this.report = data;
        this.error = "";
        if (finishedNewJob) {
          this.$dispatch("series-files-rescanned");
          if (data.sync && data.sync.id !== this.fileReport?.id) this.$dispatch("rescan-sync-ready");
        }
      } catch (err) { this.error = err.message; }
      finally {
        this.loading = false;
        if (!this.disposed && this.pendingPage !== null) {
          var pending = this.pendingPage;
          this.pendingPage = null;
          this.timer = setTimeout(() => this.loadReport(pending), 0);
        } else if (!this.disposed && ((this.report.job && this.report.job.active) || this.error)) {
          this.timer = setTimeout(() => this.loadReport(this.report.page), 3000);
        }
      }
    },
    sizeText: function (review) {
      return "Expanded: " + review.expanded_bytes.toLocaleString("en-US") +
        " bytes. Limit: " + review.limit_bytes.toLocaleString("en-US") + " bytes.";
    },
    allowSize: async function (item, remember) {
      if (this.busy || this.loading || this.reviewing || this.report.job.active || !item.size_review) return;
      this.busy = true;
      this.error = "";
      this.sizeStatus = "Checking this file and verifying its checksum...";
      try {
        var result = await this.request("/api/v1/series/" + seriesId + "/rescan/allow-size", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() },
          body: JSON.stringify({ job_id: this.report.job.id, item_id: item.id, remember: remember }),
        });
        if (this.disposed) return;
        this.sizeStatus = result.outcome !== "unchanged" ? "This comic still needs review." :
          remember ? "File verified. Size exemption saved for Rescan and metadata sync." :
          "File verified for this rescan only.";
        var previous = this.report.items.length === 1 && this.report.page > 1;
        await this.loadReport(previous ? this.report.page - 1 : this.report.page);
        if (this.open) this.$refs.dialog.focus({ preventScroll: true });
      } catch (err) {
        this.sizeStatus = "";
        this.error = err.message;
      } finally { this.busy = false; }
    },
    reviewFile: async function (path) {
      if (this.reviewing) return;
      this.reviewing = true;
      try {
        var data = await this.request("/api/v1/import", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() },
          body: JSON.stringify({ source_path: path, file_paths: [path], source_type: "filesystem", file_handling_mode: "in_place" }),
        });
        window.location.assign("/import?tab=collection&resume_job_id=" + encodeURIComponent(data.id));
      } catch (err) { this.error = err.message; }
      finally { this.reviewing = false; }
    },
  };
}
