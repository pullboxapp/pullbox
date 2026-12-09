/* Explicit provider linking; searches and previews never add a library series. */
function seriesMetadataLinks(seriesId) {
  return metadataEntityLinks("series", seriesId);
}

function interventionSeriesLink(seriesId, eligibleSources) {
  return {
    ...seriesMetadataLinks(seriesId),
    reviewing: false, picking: false, linked: false, recheckFailed: false,
    init: function () {}, // Load the picker only when the operator opens it.
    pick: async function () {
      this.picking = true;
      this.resetSearch();
      this.sources = [];
      this.open = true;
      await this.load();
      if (!this.picking || this.disposed) return;
      this.sources = this.sources.filter(item => eligibleSources.includes(item.source));
      this.source = this.sources.length ? this.sources[0].source : "";
      if (this.linksUnavailable) this.error = "Could not load the available providers. Cancel and try again.";
      this.$nextTick(() => (this.source ? this.$refs.linkQuery : this.$refs.cancelPick).focus());
    },
    cancelPick: function () {
      if (this.linking) return;
      this.open = this.picking = false;
      this.readGeneration++;
      this.resetSearch();
      this.$nextTick(() => this.$refs.pick.focus());
    },
    afterLinked: function () {
      this.open = this.picking = false;
      this.linked = true;
      this.$nextTick(() => {
        this.$refs.recheckButton.focus();
        this.$refs.recheck.requestSubmit();
      });
    },
  };
}

function issueMetadataLinks(issueId) {
  return metadataEntityLinks("issues", issueId);
}

function metadataEntityLinks(kind, localId) {
  var issueMode = kind === "issues";
  var endpoint = "/api/v1/" + kind + "/" + localId + "/metadata-links";
  return {
    open: false, loading: true, linksUnavailable: false, readGeneration: 0,
    busy: false, error: "", message: "", trigger: null, retryTarget: null,
    current: {}, identities: [], sources: [], source: "", query: "",
    results: [], candidate: null, searched: false, offset: 0, nextOffset: null,
    generation: 0, disposed: false, linking: false, refreshing: false,
    origins: [], canRefresh: false, syncing: false, providerRows: [], providerPage: 0, providerStart: 0, pageStarts: {}, nextProviderPage: null,
    init: function () { this.load(); },
    destroy: function () { this.disposed = true; this.generation += 1; },
    request: async function (url, body) {
      var response = await fetch(url, body === undefined ? { cache: "no-store" } : {
        method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() },
        body: JSON.stringify(body),
      });
      var data = await response.json();
      if (!response.ok) throw new Error(_extractApiErrorMessage(response, data, "Could not load provider metadata. Try again."));
      return data;
    },
    load: async function (retryButton) {
      if (retryButton && this.loading) return;
      var read = ++this.readGeneration;
      this.loading = true;
      try {
        var data = await this.request(endpoint);
        if (this.disposed || read !== this.readGeneration) return;
        var returnFocus = retryButton && document.activeElement === retryButton;
        this.current = data.current;
        this.identities = data.identities;
        this.sources = data.sources;
        this.origins = data.origins || [];
        this.canRefresh = !!data.can_refresh;
        this.syncing = !!data.syncing;
        this.source = this.sources.length ? this.sources[0].source : "";
        this.query = this.current.title;
        this.linksUnavailable = false;
        this.error = "";
        if (returnFocus) this.$nextTick(() => {
          if (!this.disposed && (document.activeElement === document.body || document.activeElement === retryButton)) this.$refs.linkProvider.focus({ preventScroll: true });
        });
      } catch {
        if (!this.disposed && read === this.readGeneration) this.linksUnavailable = true;
      } finally {
        if (!this.disposed && read === this.readGeneration) this.loading = false;
      }
    },
    label: function (namespace) { return { comicvine: "ComicVine", metron: "Metron", gcd: "GCD", locg: "LOCG" }[namespace] || namespace; },
    sourceOptions: function () { return this.sources.map(item => ({ value: item.source, label: item.label })); },
    describe: function (series) {
      if (issueMode) return [series.cover_date || "Cover date unknown", series.page_count == null ? "Page count unknown" : series.page_count + " pages"].join(" · ");
      return [series.year_start || "Year unknown", series.publisher || "Publisher unknown", series.issue_count === null ? "Issue count unknown" : series.issue_count + " issues"].join(" · ");
    },
    openLink: function () {
      if (this.loading || this.linksUnavailable) return;
      this.trigger = this.$refs.linkProvider;
      this.retryTarget = this.$refs.retryLinks;
      this.open = true;
      this.error = "";
      this.$nextTick(() => requestAnimationFrame(() => {
        if (this.open && !this.disposed) (this.sources.length && !this.candidate && !issueMode ? this.$refs.linkQuery : this.$refs.linkDialog).focus({ preventScroll: true });
      }));
    },
    closeLink: function () {
      if (!this.open) return;
      this.open = false;
      this.generation += 1;
      if (!this.linking) this.busy = false;
      var target = this.linksUnavailable ? this.retryTarget : this.trigger;
      this.$nextTick(() => requestAnimationFrame(() => {
        if (!this.open && !this.disposed && target && target.isConnected) target.focus({ preventScroll: true });
      }));
    },
    resetSearch: function () {
      this.generation += 1;
      this.busy = false;
      this.results = [];
      this.candidate = null;
      this.searched = false;
      this.nextOffset = null;
      this.offset = 0;
      this.providerRows = [];
      this.providerPage = 0;
      this.providerStart = 0;
      this.pageStarts = {};
      this.nextProviderPage = null;
      this.error = "";
    },
    search: async function (offset) {
      if (issueMode) return this.browseIssues(offset || 0);
      if (this.busy || !this.source || !this.query.trim()) return;
      var generation = ++this.generation;
      if (!this.results.length) this.searched = false;
      this.busy = true;
      this.error = "";
      try {
        var data = await this.request("/api/v1/metadata/search", {
          query: this.query.trim(), sources: [this.source], limit_per_source: 10,
          offsets: { [this.source]: offset || 0 }, search_mode: "full",
        });
        if (this.disposed || generation !== this.generation) return;
        var outcome = data.sources.find(item => item.source === this.source);
        if (!outcome || (outcome.status !== "ok" && outcome.status !== "empty")) {
          throw new Error((outcome && data.access_notices?.[this.source]) || "This provider is unavailable. Check Metadata settings or try again later.");
        }
        this.results = data.results;
        this.offset = offset || 0;
        this.nextOffset = outcome.next_offset;
        this.candidate = null;
        this.searched = true;
      } catch (error) { if (generation === this.generation) this.error = error.message; }
      finally { if (generation === this.generation) this.busy = false; }
    },
    browseIssues: async function (offset) {
      if (this.busy || !this.source) return;
      var generation = ++this.generation;
      this.busy = true;
      this.error = "";
      try {
        var providerPage = this.providerPage || 1;
        var providerStart = this.providerStart;
        if (offset === 0) { providerPage = 1; providerStart = 0; }
        else if (offset < this.providerStart) {
          providerPage -= 1;
          providerStart = this.pageStarts[providerPage];
        } else if (offset >= this.providerStart + this.providerRows.length) {
          providerPage = this.nextProviderPage;
          providerStart = offset;
        }
        if (this.providerPage !== providerPage) {
          var data = await this.request(endpoint + "/candidates", { source: this.source, page: providerPage });
          if (this.disposed || generation !== this.generation) return;
          if (data.status === "unconfigured") {
            var selected = this.sources.find(item => item.source === this.source);
            var others = this.sources.filter(item => item.source !== this.source);
            var action = others.length === 1 ? "Select " + others[0].label + " under Provider, then browse again."
              : others.length ? "Select another linked provider, then browse again."
              : "Configure it in Metadata settings, then browse again.";
            throw new Error((selected ? selected.label : "This provider") + " is not configured. " + action);
          }
          if (data.status !== "ok" && data.status !== "empty") throw new Error("This provider could not load the issue list. Check Metadata settings or try again later.");
          this.providerRows = data.data ? data.data.results : [];
          this.nextProviderPage = data.data ? data.data.next_page : null;
          this.providerPage = providerPage;
          this.providerStart = providerStart;
          this.pageStarts[providerPage] = providerStart;
        }
        var start = offset - this.providerStart;
        this.results = this.providerRows.slice(start, start + 10);
        this.offset = offset;
        this.nextOffset = start + 10 < this.providerRows.length ? offset + 10 : (this.nextProviderPage ? this.providerStart + this.providerRows.length : null);
        this.searched = true;
        this.candidate = null;
      } catch (error) { if (generation === this.generation) this.error = error.message; }
      finally { if (generation === this.generation) this.busy = false; }
    },
    previousIssueOffset: function () {
      if (this.offset > this.providerStart) return Math.max(this.providerStart, this.offset - 10);
      var previousStart = this.pageStarts[this.providerPage - 1] || 0;
      return previousStart + Math.floor((this.providerStart - previousStart - 1) / 10) * 10;
    },
    preview: async function (result) {
      if (this.busy) return;
      var generation = ++this.generation;
      this.busy = true;
      this.error = "";
      try {
        var data = await this.request(endpoint + "/preview", { source: result.source, external_id: result.external_id });
        if (this.disposed || generation !== this.generation) return;
        this.candidate = data;
        this.$nextTick(() => requestAnimationFrame(() => {
          if (this.open && this.candidate) this.$refs.reviewHeading.focus({ preventScroll: true });
        }));
      } catch (error) { if (generation === this.generation) this.error = error.message; }
      finally { if (generation === this.generation) this.busy = false; }
    },
    conflict: function () {
      if (!this.candidate) return "";
      var review = this.candidate.review;
      if (review.owner_local_id && review.owner_local_id !== localId) return "This provider record is already linked to another library " + (issueMode ? "issue" : "series") + ". No records will be merged.";
      if (review.current_external_id && review.current_external_id !== review.external_id) return "This " + (issueMode ? "issue" : "series") + " already has a different match for this provider. No match will be replaced.";
      return "";
    },
    confirm: async function () {
      if (this.busy || !this.candidate || this.conflict()) return;
      this.busy = true;
      this.error = "";
      var candidate = this.candidate;
      this.linking = true;
      try {
        await this.request(endpoint + "/confirm", {
          event_id: candidate.review.event_id, fingerprint: candidate.review.fingerprint,
          review_revision: candidate.review.review_revision, source_revision: candidate.source_revision,
        });
        if (this.disposed) return;
        if (this.afterLinked) { this.afterLinked(); return; }
        await this.load();
        this.candidate = null;
        this.results = [];
        this.searched = false;
        this.message = "Provider linked. Use Refresh metadata to fill metadata gaps. Files and issue " + (issueMode ? "numbers" : "matches") + " are unchanged.";
        this.closeLink();
      } catch (error) { if (!this.disposed) this.error = error.message; }
      finally { this.busy = false; this.linking = false; }
    },
    refreshMetadata: async function () {
      if (this.refreshing || this.loading || this.linksUnavailable || !this.canRefresh) return;
      this.refreshing = true;
      this.message = "";
      this.error = "";
      try {
        var result = await this.request("/api/v1/issues/" + localId + "/refresh-metadata", {});
        if (this.disposed) return;
        var target = document.getElementById("issue-metadata-content");
        if (target) await htmx.ajax("GET", "/htmx/issues/" + localId + "/metadata", { target: target, swap: "morph:outerHTML" });
        if (this.disposed) return;
        await this.load();
        this.message = result.outcomes.length
          ? ["Metadata refreshed with available providers."].concat(result.notices || []).join(" ")
          : "Issue metadata refreshed. Your edits, reading progress and files were preserved.";
      } catch (error) { if (!this.disposed) this.error = error.message; }
      finally { if (!this.disposed) this.refreshing = false; }
    },
    originLabel: function (origin) {
      if (origin.user_override) return "Your edit";
      if (origin.passive_release) return "LOCG release context";
      return { comicvine_local: "ComicVine Local", comicvine_api: "ComicVine API", metron_api: "Metron", gcd_local: "GCD Local", gcd_api_v2: "GCD API v2" }[origin.source] || "Existing library metadata";
    },
    trapFocus: function (event) {
      if (!this.open) return;
      var elements = Array.from(this.$refs.linkDialog.querySelectorAll('button:not([disabled]), input:not([disabled]), a[href], [tabindex="0"]')).filter(el => el.getClientRects().length > 0);
      var first = elements[0], last = elements[elements.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === this.$refs.reviewHeading || document.activeElement === this.$refs.linkDialog)) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || document.activeElement === this.$refs.linkDialog)) { event.preventDefault(); first.focus(); }
    },
  };
}
