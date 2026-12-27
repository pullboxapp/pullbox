/* Explicit series-field propagation; selecting fields never starts a write. */
function seriesMetadataPropagation(seriesId) {
  const endpoint = "/api/v1/series/" + seriesId + "/metadata-propagation";
  return {
    open: false, busy: false, error: "", loadError: "", fields: [], selected: [], report: null,
    page: 1, timer: null, disposed: false, trigger: null, approved: false, generation: 0,
    options: [{key:"title",label:"Series name"}, {key:"publisher",label:"Publisher"},
      {key:"language",label:"Language"}, {key:"format",label:"Publication format"},
      {key:"sort_title",label:"Series sort name"}, {key:"year_start",label:"Series start year"},
      {key:"volume",label:"Series volume"}, {key:"volume_count",label:"Total volumes"},
      {key:"publication_titles",label:"Alternate publication titles"}],
    init() { this.load(); },
    destroy() { this.disposed = true; this.generation++; clearTimeout(this.timer); },
    async request(url, body) {
      const response = await fetch(url, body === undefined ? {cache:"no-store"} : {
        method:"POST", headers:{"Content-Type":"application/json", "X-CSRF-Token":readCsrfTokenFromBody()}, body:JSON.stringify(body)});
      const data = await response.json();
      if (!response.ok) throw new Error(_extractApiErrorMessage(response, data, "Could not check comic metadata. Try again."));
      return data;
    },
    async show() {
      this.trigger = document.activeElement; this.open = true;
      this.$nextTick(() => this.$refs.dialog.focus({preventScroll:true}));
      if (!this.report && !this.busy) {
        this.busy = true;
        try { await this.load(); } finally { this.busy = false; }
      }
    },
    close() {
      this.open = false;
      const target = this.trigger?.isConnected && this.trigger.getClientRects().length
        ? this.trigger : document.getElementById("series-metadata-edit-" + seriesId);
      target?.focus({preventScroll:true});
    },
    needsReview() {
      if (this.active()) return this.paused();
      return !!(this.report?.retryable || (this.report?.job?.state === "FAILED" && !this.report?.sync_resolved)
        || this.count("attention") || this.count("unfinished") || this.count("cancelled")
        || (this.report?.mode === "preview" && this.count("ready")));
    },
    notice() {
      if (this.loadError) return this.loadError;
      if (this.active()) return this.statusText();
      if (!this.needsReview()) return "";
      const count = this.count("attention");
      if (count) return count === 1 ? "1 comic file needs review." : count + " comic files need review.";
      if (this.report?.mode === "preview" && this.count("ready")) return "Comic file changes are ready for review.";
      return "Comic file synchronization did not finish.";
    },
    active() { return !!this.report && this.report.job && !["COMPLETED","FAILED","CANCELLED"].includes(this.report.job.state); },
    paused() { return this.report?.job?.state === "PAUSED"; },
    statusText() {
      if (this.paused()) return this.report.mode === "preview"
        ? "Preview paused. Resume to finish checking files." : "Update paused. Resume to finish the approved files.";
      if (!this.active()) return this.summary();
      if (this.report.job.state === "CANCELLING") return "Cancelling unfinished files...";
      if (this.report.mode === "sync") return "Checking and synchronizing comic files...";
      return this.report.mode === "preview" ? "Checking comic files..." : "Updating approved files...";
    },
    ready() { return this.report && this.report.mode === "preview" && !this.active() && this.approved; },
    invalidate() { this.approved = false; },
    editSeriesMetadata() {
      const editor = document.getElementById("series-metadata-edit-" + seriesId);
      if (!editor || editor.disabled) { this.error = "The series editor is not ready yet. Try again shortly."; return; }
      this.error = ""; this.invalidate(); this.close();
      this.$nextTick(() => { editor.focus({preventScroll:true}); editor.click(); });
    },
    count(key) { return this.report && this.report.counts ? this.report.counts[key] || 0 : 0; },
    summary() {
      const cancelled = this.count("cancelled") ? "; " + this.count("cancelled") + " cancelled" : "";
      const unfinished = this.count("unfinished") ? "; " + this.count("unfinished") + " not finished" : "";
      return (this.report && this.report.mode !== "preview" ? this.count("written") + " updated; " + this.count("current") + " already current; " + this.count("attention") + " need attention" :
        this.count("ready") + " ready; " + this.count("current") + " already current; " + this.count("attention") + " need attention") + cancelled + unfinished;
    },
    toggle(id) { this.selected = this.selected.includes(id) ? this.selected.filter(value => value !== id) : this.selected.concat([id]); },
    async load() {
      clearTimeout(this.timer); const generation = ++this.generation;
      try {
        const data = await this.request(endpoint + "/job?page=" + this.page);
        if (this.disposed || generation !== this.generation) return;
        this.loadError = "";
        const previous = this.report && this.report.job;
        this.report = data.job ? data : null;
        this.$dispatch("series-file-report", data.job ? {
          id: data.job.id, state: data.sync_resolved ? "COMPLETED" : data.job.state,
          active: this.active(), attention: this.count("attention"), review: this.needsReview(),
        } : null);
        if (data.job && (!previous || previous.id !== data.job.id)) {
          this.fields = data.fields || []; this.selected = data.ready_ids || []; this.approved = data.mode === "preview";
        } else if (data.job && data.mode === "preview" && previous && ["QUEUED","RUNNING","PAUSED","CANCELLING"].includes(previous.state)) {
          this.selected = data.ready_ids || [];
        }
      } catch (error) { if (!this.disposed && generation === this.generation) this.loadError = error.message; }
      if (this.disposed || generation !== this.generation) return;
      if (this.active()) this.timer = setTimeout(() => this.load(), 1200);
    },
    async start(action, body) {
      if (this.busy || this.active()) return;
      this.busy = true; this.error = "";
      try {
        await this.request(endpoint + "/" + action, body);
        if (this.disposed) return;
        this.report = null; this.page = 1; this.selected = []; this.approved = false;
        await this.load();
      } catch (error) { if (!this.disposed) this.error = error.message; }
      finally { if (!this.disposed) this.busy = false; }
    },
    preview() { if (this.fields.length) return this.start("preview", {fields:this.fields}); },
    write() { if (this.ready() && this.selected.length) return this.start("write", {job_id:this.report.job.id, issue_ids:this.selected}); },
    retry() { if (this.report && this.report.retryable) return this.start("retry", {job_id:this.report.job.id}); },
    allowSize(target, remember) {
      if (this.report?.mode !== "sync" || !target.size_review || this.loadError) return;
      const decision = {job_id:this.report.job.id, issue_id:target.issue_id};
      if (remember) decision.include_rescan = true;
      return this.start(remember ? "allow-size-for-file" : "allow-size-once", decision);
    },
    sizeText(review) {
      const bytes = value => value.toLocaleString("en-US") + " bytes";
      return "Expanded: " + bytes(review.expanded_bytes) + ". Limit: " + bytes(review.limit_bytes) + ".";
    },
    async control(action) {
      if (this.busy || !this.active() || (action === "resume" && !this.paused())) return;
      this.busy = true; this.error = "";
      try { await this.request("/api/v1/utilities/jobs/" + this.report.job.id + "/" + action, {}); await this.load(); }
      catch (error) { this.error = error.message; }
      finally { this.busy = false; }
    },
    async turnPage(delta) { this.page += delta; await this.load(); },
    label(outcome) { return {ready:"Ready to update", current:"Already current", written:"Updated", attention:"Needs attention", unfinished:"Not finished", cancelled:"Cancelled", pending:"Pending", running:"Working"}[outcome] || outcome; },
    escape(event) { if (this.open) { event.preventDefault(); event.stopPropagation(); this.close(); } },
    trapFocus(event) {
      if (!this.open) return;
      const elements = Array.from(this.$refs.dialog.querySelectorAll('button:not([disabled]), input:not([disabled]), a[href], summary, [tabindex="0"]')).filter(el => el.getClientRects().length > 0);
      const first = elements[0], last = elements[elements.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === this.$refs.dialog)) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || document.activeElement === this.$refs.dialog)) { event.preventDefault(); first.focus(); }
    },
  };
}

function fileCoverChoice(issueId, fileId, saved) {
  return {
    savedCover: saved,
    coverChoice: saved.choice,
    coverCleared: false,
    coverSaving: false,
    coverError: "",
    coverLabel(item) {
      const details = [];
      if (item.printing && !/\bprinting\b/i.test(item.name)) details.push("Printing " + item.printing);
      else if (!item.printing && item.is_reprint && !/\breprint\b/i.test(item.name)) details.push("Reprint");
      if (item.providers) details.push(item.providers);
      return details.length ? item.name + " (" + details.join(", ") + ")" : item.name;
    },
    coverOptions() {
      return [
        { value: "unidentified", label: "Unidentified" },
        ...this.savedCover.options.map(item => ({
          value: String(item.id),
          label: this.coverLabel(item),
        })),
      ];
    },
    coverStatus() {
      if (this.savedCover.status === "review") return "The previous cover match changed. Choose a cover again or keep it unidentified.";
      if (this.savedCover.status === "manual") {
        return this.coverChoice === this.savedCover.choice ? "Manually selected" : "Saved: " + this.coverLabel(this.savedCover);
      }
      return this.coverChoice === this.savedCover.choice ? "Unidentified" : "Saved: Unidentified";
    },
    async saveCover() {
      if (this.coverSaving) return;
      this.coverSaving = true;
      this.coverError = "";
      try {
        const response = await fetch("/api/v1/issues/" + issueId + "/files/" + fileId + "/variant", {
          method: "PUT",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() },
          body: JSON.stringify({ revision: this.savedCover.revision, choice: this.coverChoice }),
        });
        if (!response.ok) {
          this.coverError = _extractApiErrorMessage(response, await response.json(), "Could not save the cover. Reload the issue and try again.");
          return;
        }
        const updated = await response.json();
        if (updated === null) {
          this.coverCleared = true;
          return;
        }
        this.savedCover = updated;
        this.coverChoice = updated.choice;
      } catch {
        this.coverError = "Could not confirm the cover choice. Reload the issue and check it.";
      } finally {
        this.coverSaving = false;
      }
    },
  };
}

function syncSizeExemption(issueId, fileId) {
  return {
    busy: false, removed: false, error: "",
    async revoke() {
      if (this.busy || this.removed) return;
      this.busy = true;
      this.error = "";
      try {
        const response = await fetch("/api/v1/issues/" + issueId + "/metadata-sync/size-exemption/" + fileId, {
          method: "DELETE", headers: {"X-CSRF-Token": readCsrfTokenFromBody()},
        });
        if (response.status !== 204) {
          this.error = _extractApiErrorMessage(await response.json(), "Could not remove the exemption. Try again.");
          return;
        }
        this.removed = true;
      } catch {
        this.error = "Could not remove the exemption. Try again.";
      } finally {
        this.busy = false;
      }
    },
  };
}
