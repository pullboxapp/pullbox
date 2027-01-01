/* Explicit provider linking; searches and previews never add a library series. */
// Wait between successful pages in the UI, not inside a long-lived HTTP request.
// The server enforces the shared budget again even after an immediate Resume.
function locgCatalogControls() {
  let timer, finish;
  return {
    catalogStep: null, catalogPaused: false, catalogSeconds: 0,
    catalogSummary() {
      const page = this.catalogStep;
      if (!page) return "";
      const count = page.total ? page.checked + " of " + page.total : page.checked;
      return "LOCG: " + count + " catalog entries checked, including variants.";
    },
    endCatalogWait(proceed = false) {
      clearInterval(timer);
      this.catalogStep = null;
      this.catalogPaused = false;
      if (finish) finish(proceed);
      finish = null;
    },
    toggleCatalog() {
      if (this.catalogPaused) this.endCatalogWait(true);
      else {
        clearInterval(timer);
        this.catalogPaused = true;
      }
    },
    waitForCatalog(page, paused = false) {
      this.endCatalogWait();
      this.catalogStep = page;
      this.catalogPaused = paused;
      this.catalogSeconds = page.wait_seconds;
      return new Promise(resolve => {
        finish = resolve;
        if (paused) return;
        const due = Date.now() + page.wait_seconds * 1000;
        timer = setInterval(() => {
          this.catalogSeconds = Math.max(0, Math.ceil((due - Date.now()) / 1000));
          if (!this.catalogSeconds) this.endCatalogWait(true);
        }, 1000);
      });
    },
  };
}

function seriesMatchReview(seriesId) {
  const labels = {
    comicvine_api: "Comic Vine API", comicvine_local: "Comic Vine Local",
    metron_api: "Metron", gcd_api_v2: "GCD API", gcd_local: "GCD Local", locg: "LOCG",
  };
  return {
    selectedMatch: null, matchSaving: false, matchStart: 0, matchTrigger: null,
    matchRows() {
      return this.seriesRun?.matches || [];
    },
    matchSummary() {
      const count = this.matchRows().length;
      return count + (count === 1 ? " provider match needs review." : " provider matches need review.");
    },
    matchLabel(row) {
      return labels[row.source] + (row.external_id ? " · " + row.external_id : "");
    },
    matchReason(row) {
      if (row.linked_id) return "Already linked to ID " + row.linked_id + ". Check the current link before replacing it.";
      if (!row.external_id) return "The earlier refresh did not save the provider ID. Compare the issue in Link provider.";
      if (row.source === "locg") return "The LOCG catalog did not provide enough evidence to confirm this issue.";
      return "The number matches, but no shared issue ID confirmed the match.";
    },
    openMatches() {
      this.matchStart = 0;
      this.$refs.matchesDialog.showModal();
      this.$refs.matchesTitle.focus();
    },
    closeMatches() {
      if (this.matchSaving) return;
      this.selectedMatch = this.matchTrigger = null;
      this.$refs.matchesDialog.close();
      const target = this.matchRows().length && !this.syncActive() && !this.syncUnavailable
        ? this.$refs.reviewMatches : this.$refs.linkProvider;
      target?.focus({preventScroll: true});
    },
    matchPage(offset) {
      const last = Math.floor(Math.max(0, this.matchRows().length - 1) / 20) * 20;
      this.matchStart = Math.max(0, Math.min(last, offset));
      this.$refs.matchesBody.scrollTop = 0;
    },
    backToMatches() {
      if (this.matchSaving) return;
      // Back removes its own Alpine scope, so resolve the parent refs before leaving it.
      const {matchesDialog, matchesTitle} = this.$refs;
      const trigger = this.matchTrigger;
      this.matchTrigger = null;
      this.selectedMatch = null;
      this.$nextTick(() => {
        if (!matchesDialog.open || this.selectedMatch) return;
        const target = trigger?.isConnected ? trigger : matchesTitle;
        target.focus({preventScroll: true});
      });
    },
    matchPicker() {
      const owner = this;
      const row = owner.selectedMatch;
      const picker = issueMetadataLinks(row.issue_id);
      return {
        ...picker,
        // The nested issue controller must not inherit the series status loader.
        readSync: null,
        async init() {
          await this.load();
          if (this.disposed || !owner.selectedMatch) return;
          const alternate = {
            gcd_local: "gcd_api_v2", gcd_api_v2: "gcd_local",
            comicvine_local: "comicvine_api", comicvine_api: "comicvine_local",
          }[row.source];
          const provider = this.sources.find(item => item.source === row.source)
            || this.sources.find(item => item.source === alternate);
          if (this.linksUnavailable || !provider || this.current.series_id !== seriesId ||
              this.current.issue_number_text !== row.number ||
              (row.parent_id && provider.series_external_id !== row.parent_id)) {
            this.error = "The issue or provider link changed or is unavailable. Open the issue to check its links.";
            return;
          }
          this.source = provider.source;
          await this.preview({source: this.source, external_id: row.external_id});
          if (!this.disposed) this.$refs.reviewHeading?.focus();
        },
        async saveMatch() {
          if (owner.matchSaving) return;
          owner.matchSaving = true;
          try { await this.confirm(); }
          finally { owner.matchSaving = false; }
        },
        async afterLinked(result) {
          await owner.readSync();
          if (owner.disposed) return;
          owner.matchSaving = false;
          owner.matchTrigger = null;
          owner.backToMatches();
          if (owner.syncUnavailable || !owner.matchRows().length) owner.closeMatches();
          else owner.matchPage(owner.matchStart);
          if (result.fill_skipped) owner.linkWarning = this.linkOutcome(result);
          else owner.feedback.show("Issue #" + row.number + " linked to " + labels[row.source] + ".");
          window.dispatchEvent(new CustomEvent("series-link-enriched", {detail: seriesId}));
        },
      };
    },
  };
}

function seriesMetadataLinks(seriesId) {
  const key = "pullbox.locg.catalog." + seriesId;
  return {
    ...metadataEntityLinks("series", seriesId),
    ...seriesMatchReview(seriesId),
    continuingLinks: false,
    seriesRun: null, syncBusy: false, syncUnavailable: false, syncRead: 0, syncTimer: null,
    syncReading: false,
    syncVisibilityChanged() {
      clearTimeout(this.syncTimer);
      if (!document.hidden && !this.syncReading && (this.syncActive() || this.matchRows().length)) {
        void this.readSync();
      }
    },
    syncActive() {
      return !!this.seriesRun && !["finished", "failed", "cancelled"].includes(this.seriesRun.phase);
    },
    syncNeedsAttention() {
      const run = this.seriesRun;
      if (this.syncActive()) return !!(run.paused && (run.pause_error || run.locg_access));
      return !!run && (run.phase === "failed" || run.can_retry || run.failures?.length ||
        run.review || run.locg_access || run.locg_unreleased || run.notices?.length || run.matches?.length);
    },
    syncFailureLabel(item) {
      return "#" + item.number + " · " + item.provider + ": " + item.message;
    },
    syncSettingsLinks() {
      const run = this.seriesRun;
      if (!run) return [];
      const anchors = {
        "ComicVine Local": "comicvine-catalog", "ComicVine API": "comicvine-access",
        Metron: "metron-access", "GCD Local": "gcd-local-access",
        "GCD API": "gcd-api-access", LOCG: "locg-diagnostics"
      };
      const access = ["authentication_failed", "invalid_configuration", "unconfigured",
        "unavailable", "disabled", "configuration", "paused"];
      const messages = this.syncActive() ? [run.pause_error || ""] : (run.notices || []);
      const failures = this.syncActive() ? [] : (run.failures || []);
      return Object.entries(anchors).filter(([name]) =>
        !(name === "LOCG" && run.locg_access) &&
        (messages.some(text => text.startsWith(name + ":") &&
          (run.pause_error || /settings/i.test(text))) ||
          failures.some(item => item.provider === name && access.includes(item.code)))
      ).map(([name, anchor]) => ({
        label: name.replace("ComicVine", "Comic Vine") + " settings",
        href: "/settings?tab=metadata#" + anchor
      }));
    },
    locgDeferredLabel() {
      const run = this.seriesRun;
      if (!run?.locg_unreleased) return "";
      const examples = run.locg_examples || [];
      const list = examples.length ? ": #" + examples.join(", #") : "";
      const more = examples.length && run.locg_unreleased > examples.length ? " and more" : "";
      return "LOCG details skipped in this run" + list + more +
        ". Use Refresh metadata again to include them.";
    },
    async readSync(action = null) {
      if (this.disposed || this.syncBusy) return;
      if (action) this.feedback.clear();
      clearTimeout(this.syncTimer);
      const read = ++this.syncRead;
      this.syncReading = true;
      if (action) this.syncBusy = true;
      try {
        const state = await this.request("/api/v1/series/" + seriesId + "/metadata-sync",
          action ? {action, run_id: this.seriesRun.run_id} : undefined);
        if (this.disposed || read !== this.syncRead) return;
        const active = this.syncActive() && this.seriesRun.run_id === state?.run_id;
        const updated = state?.catalog_updated && (!active || !this.seriesRun.catalog_updated);
        // A refresh can finish during the redirect. Consume its one-visit marker once.
        const fresh = this.refreshSyncQueued;
        if (fresh) this.refreshSyncQueued = false;
        this.seriesRun = state;
        const url = new URL(window.location.href);
        if (state?.phase === "finished" && url.searchParams.get("review_matches") === state.run_id) {
          url.searchParams.delete("review_matches");
          window.history.replaceState(window.history.state, "", url);
          if (this.matchRows().length) this.$nextTick(() => this.openMatches());
        }
        if (this.$refs.matchesDialog?.open && !this.selectedMatch) {
          if (!this.matchRows().length || this.syncActive()) this.closeMatches();
          else this.matchPage(this.matchStart);
        }
        this.syncUnavailable = false;
        if (updated && (active || fresh)) {
          window.dispatchEvent(new CustomEvent("series-catalog-complete", {detail: seriesId}));
        }
        if (state?.sidecar_outcome && (active || fresh)) {
          this.sidecarOutcome = state.sidecar_outcome;
          this.sidecarCounts = this.parseSidecarCounts(JSON.stringify(state.sidecar_counts));
        }
        if (!document.hidden && this.syncActive() && !state.paused) {
          this.syncTimer = setTimeout(() => this.readSync(), state.waiting ? 10000 : 3000);
        }
        if ((active || fresh) && state?.phase === "finished") {
          this.locgReview = (state.failures || [])
            .filter(item => item.provider === "LOCG" && item.code === "no_link")
            .map(item => ({ id: item.issue_id, number: item.number }));
          this.locgReviewOpen = false;
          this.locgReviewStart = 0;
          window.dispatchEvent(new CustomEvent("series-link-enriched", {detail: seriesId}));
          if (!state.retrying) void this.load();
        }
      } catch {
        if (!this.disposed && read === this.syncRead) this.syncUnavailable = true;
      } finally {
        if (read === this.syncRead) this.syncReading = false;
        if (action) this.syncBusy = false;
      }
    },
    saveCatalogStep(value) {
      // Store only the UI's intent. Offsets and ownership come from the server.
      try {
        if (value) sessionStorage.setItem(key, JSON.stringify(value));
        else sessionStorage.removeItem(key);
      } catch { /* Private browsing may disable storage. */ }
    },
    restoreCatalogStep() {
      let saved;
      try { saved = JSON.parse(sessionStorage.getItem(key)); } catch { return; }
      if (!saved || this.catalogStep || this.refreshing || this.continuingLinks) return;
      if (!this.identities.some(i => i.namespace === "locg" && !i.edition_issue_id && i.external_id === saved.page?.parent_id)) {
        this.saveCatalogStep(null);
        return;
      }
      void this.nextCatalogStep(saved.page, saved.link, true);
    },
    async nextCatalogStep(page, link, paused = false) {
      this.saveCatalogStep({ page, link });
      if (!await this.waitForCatalog(page, paused) || this.disposed) return;
      if (!link) return this.startSeriesRefresh(page);
      this.continuingLinks = true;
      this.error = "";
      try {
        const result = await this.request("/api/v1/series/" + seriesId + "/metadata-links/locg/continue", {
          parent_id: page.parent_id,
        });
        if (this.disposed) return;
        if (result.catalog_progress) {
          void this.nextCatalogStep(result.catalog_progress, true);
        } else {
          this.saveCatalogStep(null);
          this.locgReview = result.review_issues || [];
          this.locgReviewStart = 0;
          this.locgReviewOpen = false;
          this.showLinkOutcome(result);
          void this.readSync();
        }
      } catch (error) {
        if (!this.disposed) {
          this.error = error.message;
          void this.nextCatalogStep(page, true, true);
        }
      } finally { this.continuingLinks = false; }
    },
    startSeriesRefresh(previous = null) {
      this.feedback.clear();
      this.linkWarning = "";
      this.refreshMetadata((page, failed, message, queued) => {
        if (this.disposed) return;
        if (queued) {
          this.saveCatalogStep(null);
          this.seriesRun = queued;
          this.locgReview = [];
          void this.readSync();
          return;
        }
        if (page) void this.nextCatalogStep(page, false);
        else if (failed && previous) void this.nextCatalogStep(previous, false, true);
        else this.saveCatalogStep(null);
        // A blocked refresh never starts a new run. Replace only the earlier
        // notice for this issue; don't display both it and a second toast.
        if (!failed || this.seriesRun?.phase !== "finished") return false;
        const issue = /^GCD (?:API|Local) lists issue ID (\d+) as unnumbered \[nn\]\./;
        const id = issue.exec(message)?.[1];
        const notices = this.seriesRun.notices;
        if (!id || !notices?.some(text => issue.exec(text)?.[1] === id)) return false;
        this.seriesRun.notices = [...notices.filter(text => issue.exec(text)?.[1] !== id), message];
        return true;
      });
    },
  };
}

function gcdLocalMiss(status) {
  return ["unavailable", "invalid_configuration", "timeout", "not_found", "unconfigured"].includes(status);
}

function interventionSeriesLink(seriesId, eligibleSources, editionQuery) {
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
      if (editionQuery) this.query = editionQuery;
      var eligible = this.sources.filter(item => eligibleSources.includes(item.source));
      var hasLocal = eligible.some(item => item.source === "gcd_local");
      this.sources = eligible.filter(item => !(hasLocal && item.source === "gcd_api_v2"))
        .map(item => ["gcd_local", "gcd_api_v2"].includes(item.source) ? { ...item, label: "GCD" } : item);
      this.source = this.sources.length ? this.sources[0].source : "";
      if (this.linksUnavailable) this.error = "Could not load the available providers. Cancel and try again.";
      this.$nextTick(() => {
        if (this.picking) (this.source ? this.$refs.linkQuery : this.$refs.cancelPick).focus();
      });
    },
    shorterTitle: function () {
      if (!["gcd_local", "gcd_api_v2"].includes(this.source) || !this.searched || this.offset || this.results.length) return "";
      var title = this.query.trim();
      var shorter = title.replace(/\s+\S+$/, "");
      shorter = shorter.replace(/[\s:\u2013\u2014-]+$/, "");
      return shorter && shorter !== title && /[\p{L}\p{N}]/u.test(shorter) ? shorter : "";
    },
    searchShorter: function () {
      var title = this.shorterTitle();
      if (!title || this.busy) return;
      this.query = title;
      this.$refs.linkQuery.focus();
      this.search();
    },
    cancelPick: function () {
      if (this.linking) return;
      this.open = this.picking = false;
      this.readGeneration++;
      this.resetSearch();
      this.$nextTick(() => requestAnimationFrame(() => {
        if (!this.disposed && !this.picking && !this.linked) this.$refs.pick?.focus();
      }));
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
  const issue = metadataEntityLinks("issues", issueId);
  return {
    ...issue,
    choosingEdition: false,
    closeLink() {
      if (this.choosingEdition && this.linking) return;
      this.choosingEdition = false;
      issue.closeLink.call(this);
    },
    editionPicker() {
      const owner = this;
      const picker = metadataEntityLinks("series", owner.current.series_id);
      return {
        ...picker,
        open: true, loading: false, source: "locg",
        sources: [{ source: "locg", label: "LOCG (experimental)", edition_only: true }],
        query: owner.current.series_title,
        init() {
          this.$nextTick(() => this.$refs.backToProviders?.focus({ preventScroll: true }));
          void this.search();
        },
        async findSeriesPage(offset) {
          const page = await picker.findSeriesPage.call(this, offset);
          // Even if the series has changed, never offer its parent as an issue match.
          page.results = page.results.filter(row => row.edition_parent_id || row.browse_editions);
          return page;
        },
        backToProviders() {
          owner.choosingEdition = false;
          owner.$nextTick(() => owner.$refs.chooseEdition?.focus({ preventScroll: true }));
        },
        conflict() {
          if (this.candidate && (this.candidate.current.issue_id !== issueId ||
              !this.candidate.candidate.edition_parent_id)) {
            return "This book's issue changed. Close the dialog and reload the issue before linking.";
          }
          return picker.conflict.call(this);
        },
        async confirm() {
          if (owner.linking) return;
          owner.linking = true;
          try { await picker.confirm.call(this); }
          finally { owner.linking = false; }
        },
        async afterLinked() {
          await owner.load();
          if (owner.disposed) return;
          owner.linking = false;
          owner.resetSearch();
          owner.feedback.show("LOCG edition linked to this book and its only issue.");
          owner.closeLink();
        },
      };
    },
    comparing: null,
    async compareEmbedded(detail) {
      if (detail.id !== issueId || this.disposed || this.open || this.busy) return;
      if (this.loading || this.linksUnavailable) await this.load();
      if (this.disposed || this.open || this.linksUnavailable) return;
      const provider = this.sources.find(item => item.source === detail.namespace + "_local")
        || this.sources.find(item => item.source.startsWith(detail.namespace + "_"));
      this.resetSearch();
      if (provider) this.source = provider.source;
      this.openLink();
      if (!provider) {
        this.error = "This provider isn't available. Check Metadata settings and the series link.";
        return;
      }
      this.comparing = detail;
      await this.browseIssues(0);
      if (this.comparing !== null && this.open && this.searched && !this.nextProviderPage) {
        const exact = this.providerRows.filter(row => this.matchesNumber(row));
        if (exact.length && exact.length <= this.pageSize) this.setMatches(exact);
      }
    },
  };
}

// Provider cursors address remote batches. Only the visible 20-row window uses offset.
function metadataMatches(issueMode) {
  const natural = new Intl.Collator("en", { numeric: true, sensitivity: "accent" });
  const title = row => row.title.trim().replace(/^(the|an|a)\s+/i, "");
  const number = row => row.issue_number_key || row.issue_number_text;
  const year = row => issueMode
    ? Number((row.cover_date || row.store_date || "").slice(0, 4)) || row.year
    : row.year_start;
  const yearKey = row => String(year(row) || "unknown");
  const identity = row => [row.source, row.edition_parent_id || (row.browse_editions ? "browse" : "series"), row.external_id].join(":");
  function compareIssues(left, right) {
    if (left.format_label && right.format_label) return natural.compare(title(left), title(right));
    const a = /^([+-]?(?:\d+\.?\d*|\.\d+))(.*)$/.exec(number(left));
    const b = /^([+-]?(?:\d+\.?\d*|\.\d+))(.*)$/.exec(number(right));
    if (a && b) return Number(a[1]) - Number(b[1]) || natural.compare(a[2], b[2]);
    if (a || b) return a ? -1 : 1;
    return natural.compare(number(left), number(right));
  }
  function compare(left, right) {
    if (!issueMode && !!left.release_revision !== !!right.release_revision) return left.release_revision ? -1 : 1;
    return (issueMode ? compareIssues(left, right) : natural.compare(title(left), title(right)))
      || (year(left) || 10000) - (year(right) || 10000);
  }
  return {
    pageSize: 20, offset: 0, results: [], providerRows: [], nextProviderPage: null,
    resultYear: "", resultYears: [], matchCount: 0, resultNotice: "",
    matchesNumber(row) {
      return issueMode && number(row) === this.current.issue_number_text;
    },
    displayIssueNumber(row) {
      const alternate = row.alternative_number_choice || row.alternative_number;
      return row.gcd_number || row.issue_number_text + (alternate ? " (" + alternate + ")" : "");
    },
    setMatches(rows, next = null, append = false, notice = "") {
      const known = new Set(append ? this.providerRows.map(identity) : []);
      const added = rows.filter(row => !known.has(identity(row)));
      // A provider page may replace a What's New suggestion for the same ID.
      const all = append === "merge"
        ? [...new Map([...this.providerRows, ...rows].map(row => [identity(row), row])).values()]
        : append ? [...this.providerRows, ...added] : added;
      this.providerRows = all.sort(compare);
      this.nextProviderPage = next;
      this.resultNotice = notice;
      const years = [...new Set(all.map(yearKey))].sort((a, b) => (Number(b) || 0) - (Number(a) || 0));
      if (!append || !years.includes(this.resultYear)) this.resultYear = "";
      this.resultYears = [{ value: "", label: "All years" }, ...years.map(value => ({
        value, label: value === "unknown" ? "Unknown" : value,
      }))];
      this.showMatches(append ? this.offset : 0, append ? known : null);
    },
    showMatches(start, known = null) {
      const matches = this.resultYear ? this.providerRows.filter(row => yearKey(row) === this.resultYear) : this.providerRows;
      this.matchCount = matches.length;
      if (known) {
        const firstNew = matches.findIndex(row => !known.has(identity(row)));
        if (firstNew >= 0) start = Math.floor(firstNew / this.pageSize) * this.pageSize;
      }
      start = Math.min(start, Math.floor(Math.max(0, matches.length - 1) / this.pageSize) * this.pageSize);
      this.offset = start;
      this.results = matches.slice(start, start + this.pageSize);
    },
    movePage(step) {
      this.showMatches(this.offset + step * this.pageSize);
      this.$nextTick(() => this.$refs.matchTools?.scrollIntoView({ block: "nearest" }));
    },
  };
}

function metadataEntityLinks(kind, localId) {
  var issueMode = kind === "issues";
  var endpoint = "/api/v1/" + kind + "/" + localId + "/metadata-links";
  return {
    ...locgCatalogControls(),
    ...metadataMatches(issueMode),
    unlinkEntity: issueMode ? "issue" : "series", unlinkEndpoint: endpoint,
    unlinkBusy() {
      return this.loading || this.busy || this.linking || this.refreshingIssue || this.unlinkSaving ||
        (!issueMode && (this.refreshing || this.syncActive() || !!this.catalogStep || this.continuingLinks));
    },
    unlinkTarget: null, unlinkReview: null, unlinkError: "", unlinkSaving: false, unlinkVersion: 0,
    unlinkFields(fields) {
      const names = { credits: "Creator credits", description: "Summary", image_url: "Cover", page_count: "Catalog page count", web_links: "Reference links" };
      return fields.map(key => names[key] || key[0].toUpperCase() + key.slice(1).replaceAll("_", " ")).join(", ");
    },
    async previewUnlink(identity, button) {
      if (this.unlinkTarget || this.open || this.unlinkBusy()) return;
      const version = ++this.unlinkVersion;
      this.trigger = button;
      this.unlinkTarget = { namespace: identity.namespace, external_id: identity.edition_external_id || identity.external_id };
      this.unlinkEntity = issueMode || identity.edition_issue_id ? "issue" : "series";
      this.unlinkEndpoint = identity.edition_issue_id
        ? "/api/v1/issues/" + identity.edition_issue_id + "/metadata-links" : endpoint;
      this.unlinkReview = null;
      this.unlinkError = "";
      this.$nextTick(() => this.$refs.unlinkDialog.focus({ preventScroll: true }));
      try {
        const result = await this.request(this.unlinkEndpoint + "/unlink/preview", this.unlinkTarget);
        if (version === this.unlinkVersion && !this.disposed) this.unlinkReview = result;
      } catch (error) {
        if (version === this.unlinkVersion && !this.disposed) this.unlinkError = error.message;
      }
    },
    closeUnlink() {
      if (this.unlinkSaving || !this.unlinkTarget) return;
      this.unlinkVersion++;
      this.unlinkTarget = null;
      this.unlinkReview = null;
      this.$nextTick(() => this.trigger?.focus({ preventScroll: true }));
    },
    async confirmUnlink() {
      if (!this.unlinkReview || this.unlinkSaving || this.unlinkError) return;
      this.unlinkSaving = true;
      try {
        await this.request(this.unlinkEndpoint + "/unlink/confirm",
          { ...this.unlinkTarget, review_key: this.unlinkReview.review_key });
        if (!this.disposed) window.location.reload();
      } catch (error) {
        this.unlinkSaving = false;
        this.unlinkReview = null;
        this.unlinkError = error.message;
      }
    },
    open: false, loading: true, linksUnavailable: false, readGeneration: 0,
    busy: false, linkStatus: "", error: "", feedback: detailNotice(), linkWarning: "", trigger: null, retryTarget: null,
    startLinkAction(message) {
      this.linkStatus = message;
      this.busy = true;
      this.error = "";
    },
    current: {}, identities: [], sources: [], source: "", query: "",
    locgHints: {}, locgPending: false, locgVersion: 0,
    editionParent: null, checkSingle: false, canLinkLocgEdition: false,
    locgReview: [], locgReviewOpen: false, locgReviewStart: 0,
    locgPage: 0, candidate: null, searched: false, resultSource: "", editionMatch: null,
    gcdApiAvailable: false,
    generation: 0, disposed: false, linking: false, refreshingIssue: false, syncReview: false,
    syncReviewReason: "", numberConflict: false,
    canRefresh: false, syncing: false,
    init: async function () {
      await this.load();
      if (this.disposed || this.linksUnavailable || this.loading || this.open ||
          location.pathname !== "/" + kind + "/" + localId) return;
      const review = /^#link-provider=(comicvine_local|gcd_local|locg)$/.exec(location.hash);
      if (!issueMode && !review) this.restoreCatalogStep();
      if (!review) return;
      history.replaceState(history.state, "", location.pathname + location.search);
      if (!this.sources.some(item => item.source === review[1])) {
        this.error = "This provider is already linked or no longer available. Preview again to check the remaining links.";
        this.$refs.linkProvider.focus();
        return;
      }
      this.source = review[1];
      this.openLink();
    },
    destroy: function () { this.feedback.clear(); clearTimeout(this.syncTimer); this.disposed = true; this.generation += 1; this.endCatalogWait(); },
    request: async function (url, body) {
      var response = await fetch(url, body === undefined ? { cache: "no-store" } : {
        method: "POST", headers: {
          "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody(),
          ...(url.includes("/locg/") ? { "X-Pullbox-Catalog-Steps": "1" } : {}),
          ...(!issueMode && this.readSync && url.endsWith("/confirm")
            ? { "X-Pullbox-Series-Sync": "background" } : {}),
        },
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
        this.numberConflict = !!data.number_conflict;
        this.identities = data.identities;
        this.gcdApiAvailable = data.sources.some(item => item.source === "gcd_api_v2");
        this.sources = data.sources.map(item => item.source === "gcd_local" && this.gcdApiAvailable
          ? { ...item, label: "GCD Local, then API" } : item);
        if (this.readSync) void this.readSync();
        this.canRefresh = !!data.can_refresh;
        this.canLinkLocgEdition = !!data.can_link_locg_edition;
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
    clearLocgHints: function () {
      this.locgVersion += 1;
      this.locgHints = {};
      this.locgPending = false;
    },
    loadLocgHints: async function (ticket) {
      this.clearLocgHints();
      if (!this.results.length || this.results[0].release_revision || this.results[0].format_label || (!issueMode && !ticket)) return;
      const version = this.locgVersion;
      this.locgPending = true;
      try {
        const hints = {};
        if (issueMode) {
          const external_id = this.results[0].external_id;
          hints[external_id] = await this.request(endpoint + "/locg/details", {
            parent_id: this.locgParent(), external_id,
          });
        } else {
          if (!/^[0-9a-f]{32}$/.test(ticket)) return;
          const counts = await this.request("/htmx/series/locg-counts/" + ticket);
          for (const [id, count] of Object.entries(counts)) {
            if (Number.isSafeInteger(count) && count > 0) hints[id] = { issue_count: count };
          }
        }
        if (!this.disposed && version === this.locgVersion) this.locgHints = hints;
      } catch {
        // Extra details are optional. The cached match remains reviewable.
      } finally {
        if (!this.disposed && version === this.locgVersion) this.locgPending = false;
      }
    },
    needsEditionConfirmation() {
      return !!(this.candidate?.edition_support || this.candidate?.edition_conflict);
    },
    editionDetails(facts) {
      if (!facts) return "";
      const partial = facts.partial_store_date || facts.gcd_store_date_partial;
      return [facts.format_label, facts.year,
        facts.store_date && "Store date: " + window._pb.formatCalendarDate(facts.store_date),
        !facts.store_date && partial && "Store date: " + partial + " (partial)",
        facts.page_count && facts.page_count + " catalog pages",
        facts.file_pages && facts.file_pages + " file pages"].filter(Boolean).join(" · ");
    },
    describe: function (series) {
      if (issueMode && series.format_label) return this.editionDetails(series);
      if (series.source === "locg") {
        if (!issueMode && series.release_revision) return ["Cached from What's New", series.year_start,
          series.publisher].filter(Boolean).join(" · ");
        if (series.check_single) return "No labeled editions. Check whether LOCG lists just one primary publication.";
        if (series.browse_editions) return [series.publisher, series.year_start, "Choose a publication from this series"].filter(Boolean).join(" · ");
        if (series.edition_parent_id) return [series.publisher, series.format_label,
          series.store_date ? window._pb.formatCalendarDate(series.store_date) : series.year_start, "1 issue"].filter(Boolean).join(" · ");
        const hints = this.locgHints[series.external_id] || {};
        if (issueMode) {
          if (series.release_revision) {
            return ["Cached from What's New", series.store_date && window._pb.formatCalendarDate(series.store_date),
              series.price].filter(Boolean).join(" · ");
          }
          const released = hints.release_date ? window._pb.formatCalendarDate(hints.release_date)
            : series.year ? "Published " + series.year : "Publication year unknown";
          const pages = hints.page_count ? hints.page_count + (hints.page_count === 1 ? " page" : " pages")
            : this.locgPending ? "Loading details..." : "Page count unknown";
          return [released, pages, hints.price].filter(Boolean).join(" · ");
        }
        const count = series.issue_count ?? hints.issue_count;
        return [series.year_start || "Year unknown", series.publisher || "Publisher unknown",
          count ? count + (count === 1 ? " issue" : " issues") : this.locgPending ? "Checking issue count..." : "Issue count unknown"].join(" · ");
      }
      if (issueMode && series.issue_number_text === "[nn]") return this.editionDetails(series) || "Unnumbered edition";
      if (issueMode) return [series.cover_date || "Cover date unknown", series.page_count == null ? "Page count unknown" : series.page_count + " pages"].join(" · ");
      return [series.year_start || "Year unknown", series.publisher || "Publisher unknown", series.format_label,
        series.store_date && window._pb.formatCalendarDate(series.store_date),
        series.issue_count == null ? "Issue count unknown" : series.issue_count + (series.issue_count === 1 ? " issue" : " issues")].filter(Boolean).join(" · ");
    },
    openLink: function () {
      if (this.loading || this.linksUnavailable) return;
      this.feedback.clear();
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
      if (this.source === "locg") this.resetSearch();
      this.locgPage = 0;
      if (issueMode && this.comparing) {
        this.comparing = null;
        this.resetSearch();
      }
      this.generation += 1;
      if (!this.linking) this.busy = false;
      var target = this.linksUnavailable ? this.retryTarget : this.trigger;
      this.$nextTick(() => requestAnimationFrame(() => {
        if (!this.open && !this.disposed && target && target.isConnected) target.focus({ preventScroll: true });
      }));
    },
    resetSearch: function () {
      if (issueMode) this.endCatalogWait();
      this.clearLocgHints();
      this.generation += 1;
      this.busy = false;
      this.setMatches([]);
      this.candidate = null;
      this.editionMatch = null;
      this.searched = false;
      this.resultSource = "";
      this.error = "";
    },
    readSeriesPage: async function (source, query, offset, fallback = false) {
      if (source === "locg") return this.request(endpoint + "/locg/search", {
        query, limit: 1000, ...(typeof offset === "string"
          ? { more_ticket: offset, offset: this.providerRows.filter(row => !row.release_revision).length }
          : { offset: offset || 0 }),
        ...(this.editionParent ? { selected: this.editionParent, check_single: this.checkSingle } : {}),
      });
      var data = await this.request("/api/v1/metadata/search", {
        query, sources: [source], limit_per_source: 100,
        offsets: { [source]: offset || 0 }, search_mode: "full",
      });
      var outcome = data.sources.find(item => item.source === source);
      if (fallback && outcome && gcdLocalMiss(outcome.status) && !data.results.length &&
          !outcome.rejected_results && !outcome.truncated && outcome.next_offset == null) {
        return { results: [], outcome };
      }
      if (!outcome || (outcome.status !== "ok" && outcome.status !== "empty")) {
        var label = { gcd_local: "GCD Local", gcd_api_v2: "The GCD API" }[source] || "This provider";
        throw new Error(data.access_notices?.[source] || label + " is unavailable. Check Metadata settings or try again later.");
      }
      return { results: data.results, outcome };
    },
    findSeriesPage: async function (offset, generation) {
      if (!["gcd_local", "gcd_api_v2"].includes(this.source)) {
        return this.readSeriesPage(this.source, this.query.trim(), offset);
      }
      var query = this.query.trim();
      // Pagination stays with the catalog that returned the results, including Previous to page 1.
      var source = offset !== undefined && this.resultSource ? this.resultSource : this.source;
      const fallback = source === "gcd_local" && offset === undefined && this.gcdApiAvailable;
      var page = await this.readSeriesPage(source, query, offset, fallback);
      if (this.disposed || generation !== this.generation) return page;
      function completeMiss({ outcome, results }) {
        return !results.length && outcome.status === "empty" && outcome.total === 0 &&
          !outcome.truncated && !outcome.rejected_results && outcome.next_offset == null;
      }
      if (fallback && (completeMiss(page) || gcdLocalMiss(page.outcome.status))) {
        page = await this.readSeriesPage("gcd_api_v2", query, 0);
      }
      if (!offset && !page.results.length && !completeMiss(page)) {
        throw new Error("GCD did not return a complete search result. Try searching again.");
      }
      return page;
    },
    search: async function (offset) {
      if (issueMode) return this.browseIssues(offset || 0);
      if (this.busy || !this.source || !this.query.trim()) return;
      if (offset === undefined) {
        this.editionParent = null;
        this.checkSingle = false;
        this.resetSearch();
      }
      var generation = ++this.generation;
      if (!this.results.length) this.searched = false;
      this.startLinkAction(this.checkSingle ? "Checking single issue" : this.editionParent
        ? "Loading editions" : offset ? "Loading more results" : "Searching for series");
      try {
        var page = await this.findSeriesPage(offset, generation);
        if (this.disposed || generation !== this.generation) return;
        const notice = page.notice || (page.outcome.truncated && !page.outcome.next_offset
          ? "Only part of the catalog was returned. Narrow your search for more matches." : "");
        this.setMatches(page.results, page.outcome.next_offset ?? (page.more_ticket || null),
          typeof offset === "string" ? "merge" : !!offset, notice);
        this.resultSource = page.outcome.source;
        this.candidate = null;
        this.searched = true;
        if (this.source === "locg") void this.loadLocgHints(page.count_ticket);
      } catch (error) { if (generation === this.generation) this.error = error.message; }
      finally { if (generation === this.generation) this.busy = false; }
    },
    locgParent: function () {
      return this.sources.find(item => item.source === "locg").series_external_id;
    },
    browseLocg: async function (generation) {
      const parent_id = this.locgParent();
      this.searched = false;
      this.setMatches([]);
      this.locgPage = 1;
      try {
        while (!this.disposed && generation === this.generation) {
          const data = await this.request(endpoint + "/locg/candidates", { parent_id, page: this.locgPage });
          if (this.disposed || generation !== this.generation) return;
          if (data.catalog_progress) {
            if (!await this.waitForCatalog(data.catalog_progress)) return;
            this.locgPage = data.catalog_progress.next_page;
            continue;
          }
          if (!data.next_page) {
            this.setMatches(data.results);
            this.searched = true;
            void this.loadLocgHints();
            return;
          }
          this.locgPage = data.next_page;
        }
      } finally {
        if (generation === this.generation) this.locgPage = 0;
      }
    },
    browseIssues: async function (page) {
      if (this.busy || !this.source) return;
      var generation = ++this.generation;
      this.startLinkAction(page ? "Loading more issues" : "Loading provider issues");
      try {
        if (this.source === "locg") return await this.browseLocg(generation);
        let source = page && this.resultSource ? this.resultSource : this.source;
        var data = await this.request(endpoint + "/candidates", { source, page: page || 1 });
        if (this.disposed || generation !== this.generation) return;
        if (!page && source === "gcd_local" && this.gcdApiAvailable &&
            (gcdLocalMiss(data.status) || data.status === "empty") &&
            !data.data?.results?.length && !data.data?.truncated && !data.data?.next_page) {
          source = "gcd_api_v2";
          data = await this.request(endpoint + "/candidates", { source, page: 1 });
        }
        if (this.disposed || generation !== this.generation) return;
        this.resultSource = source;
        if (data.status === "unconfigured") {
          var selected = this.sources.find(item => item.source === this.source);
          var others = this.sources.filter(item => item.source !== this.source);
          var action = others.length === 1 ? "Select " + others[0].label + " under Provider, then browse again."
            : others.length ? "Select another linked provider, then browse again."
            : "Configure it in Metadata settings, then browse again.";
          throw new Error((selected ? selected.label : "This provider") + " is not configured. " + action);
        }
        if (data.status !== "ok" && data.status !== "empty") throw new Error("This provider could not load the issue list. Check Metadata settings or try again later.");
        this.editionMatch = data.edition_comparison || null;
        this.setMatches(data.data?.results || [], data.data?.next_page, !!page,
          data.data?.truncated && !data.data.next_page ? "Only part of the issue list was returned." : "");
        this.searched = true;
        this.candidate = null;
      } catch (error) { if (generation === this.generation) this.error = error.message; }
      finally { if (generation === this.generation) this.busy = false; }
    },
    preview: async function (result) {
      if (this.busy) return;
      if (result.browse_editions) {
        this.editionParent = result.external_id;
        this.checkSingle = !!result.check_single;
        return this.search(0);
      }
      var generation = ++this.generation;
      this.startLinkAction(result.edition_parent_id || result.format_label
        ? "Checking edition match" : issueMode ? "Checking issue match" : "Checking series match");
      try {
        const choice = result.source === "locg" ? {
          external_id: result.external_id,
          ...(result.edition_parent_id ? { edition_parent_id: result.edition_parent_id } : {}),
          ...(result.release_revision ? { release_revision: result.release_revision } : {}),
          ...(issueMode ? { parent_id: this.locgParent() } : { query: this.query.trim() }),
        } : null;
        var data = choice ? await this.request(endpoint + "/locg/preview", choice)
          : await this.request(endpoint + "/preview", { source: result.source, external_id: result.external_id });
        if (choice) data.locgSelection = choice;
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
    showLinkOutcome(result) {
      const needsAttention = result.fill_skipped || result.issue_links?.unavailable ||
        result.issue_links?.unmatched || (!issueMode && !result.sync_queued && !result.issue_links && !result.edition && !result.catalog_progress);
      const text = this.linkOutcome(result);
      this.linkWarning = needsAttention ? text : "";
      this.feedback.show(needsAttention ? "" : text);
    },
    linkOutcome: function (result) {
      const locg = result.source === "locg";
      if (locg && issueMode) return "LOCG issue linked. No metadata or files changed.";
      if (locg && result.edition) return "LOCG edition linked to this book and its only issue.";
      if (result.sync_queued) return locg ? "LOCG series linked." : "Provider linked.";
      if (result.catalog_progress) return "LOCG series linked. Checking existing issues.";
      const message = [locg ? "LOCG series linked." : "Provider linked."];
      const issues = result.issue_links;
      if (issues?.unavailable) {
        message.push("Pullbox could not check the issue catalog. No issue links changed.");
        if (locg) return message.join(" ") + " Open an issue and choose Link provider to review it individually.";
      } else if (issues) {
        if (issues.linked) message.push("Linked " + issues.linked + " existing " + (issues.linked === 1 ? "issue." : "issues."));
        if (locg && issues.unmatched) {
          message.push(issues.unmatched + (issues.unmatched === 1 ? " issue needs review." : " issues need review."));
        } else if (issues.unmatched) {
          const examples = issues.examples.map(number => "#" + number).join(", ");
          const more = issues.unmatched > issues.examples.length ? " and " + (issues.unmatched - issues.examples.length) + " more" : "";
          message.push("Not linked: " + examples + more + ". Open each issue and choose Link provider to review it.");
        }
      }
      if (!issueMode) {
        if (result.filled_fields) message.push("Filled " + result.filled_fields + " missing library " + (result.filled_fields === 1 ? "field." : "fields."));
        if (!issues || issues.unavailable) message.push("Use Refresh metadata to retry incomplete checks.");
        return message.join(" ");
      }
      if (result.fill_skipped) {
        message.push("Pullbox could not verify the metadata. No fields or files changed. Use Refresh metadata to check again.");
      } else if (result.filled_fields) {
        message.push("Filled " + result.filled_fields + " missing library " + (result.filled_fields === 1 ? "field." : "fields.") + " Files are unchanged.");
      } else if ((issues && !issues.unavailable) || (issueMode && result.filled_fields === 0)) {
        message.push("No library fields or files changed.");
      } else {
        message.push("Use Refresh metadata to fill metadata gaps.");
        if (issueMode) message.push("Files and issue numbers are unchanged.");
      }
      return message.join(" ");
    },
    confirm: async function () {
      if (this.busy || !this.candidate || this.conflict()) return;
      var candidate = this.candidate;
      this.startLinkAction(candidate.candidate.edition_parent_id || candidate.candidate.format_label
        ? "Linking edition" : issueMode ? "Linking issue" : "Linking series and checking existing issues");
      this.linking = true;
      try {
        const result = candidate.locgSelection
          ? await this.request(endpoint + "/locg/confirm", { ...candidate.locgSelection, fingerprint: candidate.review.fingerprint })
          : await this.request(endpoint + "/confirm", {
          event_id: candidate.review.event_id, fingerprint: candidate.review.fingerprint,
          review_revision: candidate.review.review_revision, source_revision: candidate.source_revision,
          ...(issueMode && this.needsEditionConfirmation() ? { confirm_edition: true } : {}),
        });
        if (this.disposed) return;
        if (this.afterLinked) { await this.afterLinked(result); return; }
        if (result.sync_queued) {
          this.refreshSyncQueued = true;
          this.refreshSourceNotices = [];
          this.sidecarOutcome = "";
          this.sidecarCounts = null;
        }
        await this.load();
        this.candidate = null;
        this.setMatches([]);
        this.searched = false;
        const reviewFile = issueMode && this.comparing && this.open;
        this.locgReview = result.review_issues || [];
        this.locgReviewOpen = false;
        this.locgReviewStart = 0;
        this.showLinkOutcome(result);
        this.clearLocgHints();
        this.closeLink();
        if (result.catalog_progress) void this.nextCatalogStep(result.catalog_progress, true);
        if (!issueMode && result.filled_fields) {
          window.dispatchEvent(new CustomEvent("series-link-enriched", { detail: localId }));
        }
        if (reviewFile) this.$nextTick(() => window.dispatchEvent(new CustomEvent("issue-editor-back", {detail: localId})));
        if (issueMode && result.filled_fields) {
          try { await this.reloadIssueDetails(); }
          catch (_) {
            if (!this.disposed) {
              this.feedback.clear();
              this.linkWarning = this.linkOutcome(result) + " Reload the page to see the saved values.";
            }
          }
        }
      } catch (error) { if (!this.disposed) this.error = error.message; }
      finally { this.busy = false; this.linking = false; }
    },
    reloadIssueDetails: async function () {
      const target = document.getElementById("issue-metadata-content");
      if (target) await htmx.ajax("GET", "/htmx/issues/" + localId + "/metadata", { target: target, swap: "morph:outerHTML" });
    },
    refreshIssueMetadata: async function () {
      if (this.refreshingIssue || this.loading || this.linksUnavailable || !this.canRefresh) return;
      this.refreshingIssue = true;
      this.feedback.clear();
      this.linkWarning = "";
      this.error = "";
      try {
        var result = await this.request("/api/v1/issues/" + localId + "/refresh-metadata", {});
        if (this.disposed) return;
        await this.reloadIssueDetails();
        if (this.disposed) return;
        await this.load();
        if (result.outcomes.length || result.notices?.length) {
          this.linkWarning = ["Metadata refreshed with available providers."].concat(result.notices || []).join(" ");
        } else {
          this.feedback.show(result.file_sync ? "Issue metadata refreshed." :
            "Issue metadata refreshed. Your edits, reading progress and files were preserved.");
        }
        this.syncReview = result.file_sync === "review";
        this.syncReviewReason = this.syncReview ? (result.file_sync_reason || "") : "";
        if (result.file_sync) {
          window.dispatchEvent(new CustomEvent("issue-sync-result", {detail:{id:localId, state:result.file_sync}}));
        }
      } catch (error) { if (!this.disposed) this.error = error.message; }
      finally { if (!this.disposed) this.refreshingIssue = false; }
    },
    trapFocus: function (event, dialog = this.open && this.$refs.linkDialog) {
      if (!dialog) return;
      var elements = Array.from(dialog.querySelectorAll('button:not([disabled]), input:not([disabled]), a[href], [tabindex="0"]')).filter(el => el.getClientRects().length > 0);
      var first = elements[0], last = elements[elements.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === this.$refs.reviewHeading || document.activeElement === dialog)) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || document.activeElement === dialog)) { event.preventDefault(); first.focus(); }
    },
  };
}
