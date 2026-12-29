function seriesCompletion() {
  return {
    plan: null, error: '', loading: false, saving: false,
    id: null, selection: null, trigger: null, controller: null,
    review(event) {
      if (this.$refs.completion.open || !/^[1-9][0-9]*$/.test(event.detail.seriesId)) return;
      this.trigger = event.target;
      this.id = event.detail.seriesId;
      this.selection = { source: event.detail.source, external_id: event.detail.externalId };
      this.$refs.completion.showModal();
      this.$refs.completionTitle.focus();
      this.request(false);
    },
    confirmLabel() {
      const count = this.plan?.additions.length;
      if (this.saving) return 'Completing...';
      return count ? 'Add ' + count + (count === 1 ? ' issue' : ' issues') : 'Mark complete';
    },
    async request(apply) {
      if (this.saving || this.loading || (apply && !this.plan)) return;
      const controller = new AbortController();
      this.controller = controller;
      this.error = '';
      this.loading = !apply;
      this.saving = apply;
      const payload = apply ? {
        source: this.plan.source, external_id: this.plan.external_id, token: this.plan.token,
      } : this.selection;
      try {
        const url = '/api/v1/series/' + this.id + '/completion' + (apply ? '' : '/preview');
        const response = await fetch(url, {
          method: 'POST', signal: controller.signal,
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': readCsrfTokenFromBody() },
          body: JSON.stringify(payload),
        });
        const data = await response.json();
        if (controller.signal.aborted) return;
        if (!response.ok) {
          this.error = data.error?.message || (typeof data.detail === 'string' ? data.detail : 'Review the series and try again.');
          this.plan = null;
        } else if (apply) {
          window.location.assign('/series/' + this.id);
          return;
        } else {
          this.plan = data;
        }
      } catch {
        if (controller.signal.aborted) return;
        this.plan = null;
        this.error = apply ? 'Could not confirm the result. Check Series Details before trying again.'
          : 'Could not load the issue catalog. Retry the preview.';
      }
      this.loading = this.saving = false;
      this.$nextTick(() => {
        if (!controller.signal.aborted) this.$refs.completionTitle.focus();
      });
    },
    dismiss() {
      if (this.saving) return;
      this.controller?.abort();
      this.loading = false;
      this.plan = null;
      this.$refs.completion.close();
      this.trigger?.focus();
    },
    destroy() { this.controller?.abort(); },
  };
}

function safeSeriesCoverUrl(value) {
  if (typeof value === 'string' && /^\/api\/v1\/metadata\/artwork\/[a-f0-9]{32}$/.test(value)) return value;
  if (typeof value === 'string' && /^\/htmx\/series\/locg-cover\/[1-9][0-9]{0,17}$/.test(value)) return value;
  if (typeof value !== 'string' || value.length > 4096 || /[\s\x00-\x1f]/.test(value)) return '';
  try {
    const url = new URL(value);
    const path = decodeURIComponent(url.pathname);
    if (url.protocol !== 'https:' || (url.port && url.port !== '443') ||
        url.username || url.password || url.search || url.hash ||
        path.split('/').includes('..') || /[\\\x00-\x1f]/.test(path)) return '';
    const metron = ['metron.cloud', 'static.metron.cloud'].includes(url.hostname);
    return (metron ? path.startsWith('/media/') :
      ['comicvine.gamespot.com', 'comicvine.com'].includes(url.hostname) ||
      url.hostname.endsWith('.cbsistatic.com')) ? value : '';
  } catch (_) { return ''; }
}

function metadataSeriesCover(config = {}) {
  return {
    coverUrl: '', coverLoaded: false, coverState: 'pending',
    coverDisposed: false, coverVisible: false, coverController: null, coverObserver: null,
    init() {
      this.coverObserver = new IntersectionObserver(entries => {
        this.coverVisible = entries[entries.length - 1].isIntersecting;
        if (this.coverVisible) this.queueSeriesCover(this);
      });
      this.coverObserver.observe(this.$el);
    },
    destroy() {
      this.coverDisposed = true;
      this.coverObserver?.disconnect();
      this.coverController?.abort();
    },
    async loadCover() {
      if (this.coverDisposed || !this.coverVisible || !this.$el.isConnected) return;
      this.coverObserver.disconnect();
      const controller = new AbortController();
      this.coverController = controller;
      const timeout = setTimeout(() => controller.abort(), 15000);
      this.coverState = 'loading';
      try {
        const locg = this.$el.dataset.coverSource === 'locg';
        if (locg || this.$el.dataset.coverSource === 'gcd_api_v2') {
          const { coverSeriesId: id, coverSourceRevision: revision } = this.$el.dataset;
          if (!/^[1-9][0-9]{0,17}$/.test(id) || (!locg && !/^[0-9]{1,18}$/.test(revision))) return;
          const img = this.$el.querySelector('[data-metadata-series-cover]');
          if (!img) return;
          // Keep one visible-row lookup in flight. The image never receives the GCD ticket.
          const loaded = await new Promise(resolve => {
            const signal = controller.signal;
            signal.addEventListener('abort', () => resolve(false), { once: true });
            img.addEventListener('load', () => resolve(true), { once: true, signal });
            img.addEventListener('error', () => resolve(false), { once: true, signal });
            this.coverUrl = locg ? `/htmx/series/locg-cover/${id}`
              : `/api/v1/metadata/gcd/series/${id}/thumbnail?revision=${revision}`;
          });
          controller.abort();
          if (!loaded) this.coverUrl = '';
          return;
        }
        const response = await fetch('/api/v1/metadata/series/issues', {
          method: 'POST', signal: controller.signal,
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': readCsrfTokenFromBody(), 'X-Pullbox-Thumbnail': '1' },
          body: JSON.stringify({
            source: 'metron_api', external_id: config.externalId || this.$el.dataset.coverSeriesId,
            source_revision: config.sourceRevision ?? Number(this.$el.dataset.coverSourceRevision), page: 1,
          }),
        });
        if (!response.ok || this.coverDisposed) return;
        const data = await response.json();
        if (this.coverDisposed || !this.$el.isConnected) return;
        if (data.status === 'ok') this.coverUrl = safeSeriesCoverUrl(data.series_cover_url);
      } catch (_) {
        // Artwork is optional; a failed lookup must never interrupt search or Add.
      } finally {
        clearTimeout(timeout);
        if (!this.coverDisposed && !this.coverUrl) this.coverState = 'unavailable';
      }
    },
  };
}

function pendingLocalMatches(formId, localPath) {
  let cleanup;
  return {
    init() {
      const slot = this.$el;
      const form = document.getElementById(formId);
      const targetSelector = form.getAttribute('hx-target');
      const searchPath = new URL(form.action).pathname;
      const listeners = new AbortController();
      let pendingSearch;
      let clearCurrent = () => {};
      const reset = () => clearCurrent();
      form.addEventListener('input', () => {
        pendingSearch?.abort();
        reset();
      }, { signal: listeners.signal });
      document.addEventListener('htmx:beforeHistorySave', reset, { signal: listeners.signal });
      document.addEventListener('htmx:beforeRequest', event => {
        const { xhr, target, pathInfo } = event.detail;
        if (!target?.matches(targetSelector)) return;
        reset();
        // The submitted form and the full-search link encode the same search differently.
        const url = new URL(pathInfo.finalRequestPath, window.location.href);
        if (url.origin !== window.location.origin || url.pathname !== searchPath) return;
        const params = url.searchParams;
        const q = (params.get('q') || '').trim();
        if (q.length < 2 || (params.get('source') || 'all') !== 'all' || params.has('page')) return;
        const local = new URLSearchParams({ q });
        if (form.elements.sort) {
          local.set('sort', params.get('sort') || 'relevance');
          if (params.get('search_mode') !== 'preview') local.set('submitted', 'true');
        }
        pendingSearch = xhr;
        const holder = document.createElement('div');
        const timer = setTimeout(async () => {
          slot.replaceChildren(holder);
          try {
            await htmx.ajax('GET', localPath + '?' + local, {
              source: holder, target: holder, swap: 'innerHTML',
            });
          } catch (_) { return; } // The combined search owns all final outcomes.
          if (!holder.isConnected || !holder.querySelector('section') || form.elements.q.value.trim() !== q) return;
          slot.hidden = false;
          target.hidden = true;
        }, 200);
        const clear = () => {
          if (clearCurrent !== clear) return;
          clearCurrent = () => {};
          pendingSearch = null;
          clearTimeout(timer);
          if (holder.isConnected) {
            htmx.trigger(holder, 'htmx:abort');
            holder.remove();
          }
          slot.hidden = true;
          target.hidden = false;
        };
        clearCurrent = clear;
        xhr.addEventListener('loadend', clear, { once: true });
      }, { signal: listeners.signal });
      // A search belonging to the discarded page must not push a later history entry.
      cleanup = () => { listeners.abort(); pendingSearch?.abort(); reset(); };
    },
    destroy() { cleanup?.(); },
  };
}

function addSeries(config = {}) {
  return {
    ...locgCatalogControls(),
    showModal: false,
    adding: false,
    previewLoading: false,
    previewReady: false,
    previewFailed: false,
    previewSequence: 0,
    previewController: null,
    disposed: false,
    trigger: null,
    addError: '',
    createSeriesJson: false,
    sidecarReviewId: null,
    selectedSource: '',
    selectedExternalId: '',
    sourceRevision: null,
    catalogReview: null,
    locg: null,
    reviewPage: 0,
    selectedTitle: '',
    selectedPublisher: '',
    selectedYear: null,
    selectedIssueCount: null,
    selectedVolume: null,
    selectedCoverUrl: '',
    selectedDescription: '',
    selectedFolderPreview: '',
    libraryRootId: config.libraryRootId || null,
    folderPreview: '',
    coverQueue: [],
    coverWorker: false,
    rootPaths: config.rootPaths || {},
    rootLabel: config.rootLabel || '',
    afterSeriesAdded: null,
    existingReleaseSeriesId: null,
    linkingWatch() { return Boolean(this.existingReleaseSeriesId && this.releaseContext?.active_watch_id); },

    previewLabel: 'Loading preview...',

    preserveResultYear() {
      const tools = document.querySelector('#add-series-results [data-result-tools]');
      const form = document.getElementById('add-series-search-form');
      if (!tools || !form) return;
      const params = new URL(tools.getAttribute('hx-get'), location.href).searchParams;
      if (params.get('q') !== form.elements.q.value.trim() ||
          (params.get('source') || 'all') !== form.elements.source.value) return;
      form.addEventListener('htmx:configRequest', ({detail}) => {
        detail.parameters.result_year = tools.elements.result_year.value;
        detail.headers['X-Pullbox-Filter-Results'] = '1';
        if (params.has('search_mode')) detail.parameters.search_mode = params.get('search_mode');
      }, { once: true });
    },

    async loadLocgCounts(marker) {
      const ticket = marker.dataset.countTicket;
      if (!/^[a-f0-9]{32}$/.test(ticket)) return;
      try {
        const response = await fetch('/htmx/series/locg-counts/' + ticket, {
          cache: 'no-store', redirect: 'error', mode: 'same-origin',
        });
        if (!response.ok) return;
        const counts = await response.json();
        if (!marker.isConnected || marker.dataset.countTicket !== ticket || this.disposed) return;
        for (const slot of marker.parentElement.querySelectorAll('[data-locg-count-for]')) {
          const count = counts[slot.dataset.locgCountFor];
          if (!Number.isSafeInteger(count) || count < 1) continue;
          slot.textContent = count + (count === 1 ? ' issue' : ' issues');
          slot.hidden = false;
        }
      } catch (_) {
        // Search hints are optional. Add validates the complete catalog independently.
      }
    },

    async loadLocgPreview(signal, sequence) {
      const selection = this.locg;
      const params = new URLSearchParams({ q: selection.q, series_id: selection.series_id });
      if (selection.publication_id) params.set('publication_id', selection.publication_id);
      // Each step is a bounded request. Closing the shared dialog stops pagination.
      for (let page = 1; ; page++) {
        params.set('page', page);
        this.previewLabel = selection.publication_id
          ? 'Checking edition...' : 'Loading issue catalog, page ' + page + '...';
        const response = await fetch('/htmx/series/locg-issues?' + params, {
          signal, cache: 'no-store', redirect: 'error', mode: 'same-origin',
          headers: { 'X-Pullbox-Catalog-Steps': '1' },
        });
        const data = await response.json();
        if (sequence !== this.previewSequence || this.disposed || !this.showModal) return;
        if (!response.ok) throw new Error(data.notice || 'Could not verify LOCG results. Search again.');
        if (data.catalog_progress) {
          if (!await this.waitForCatalog(data.catalog_progress) || signal.aborted) return;
          page = data.catalog_progress.next_page - 1;
          continue;
        }
        if (data.has_next && data.page === page && !selection.publication_id) continue;
        if (!data.add || data.title !== this.selectedTitle || data.add.root_id !== Number(this.libraryRootId)) {
          throw new Error(data.notice || 'The result or library destination changed. Search again.');
        }
        this.locg = { ...selection, ...data.add, notice: data.notice };
        this.selectedIssueCount = data.issue_count;
        this.selectedFolderPreview = data.add.folder;
        this.rootLabel = data.add.root_label;
        this.updateFolderPreview();
        this.previewReady = true;
        return;
      }
    },

    sourceLabel() {
      return {
        locg: 'LOCG (experimental)',
        comicvine_local: 'ComicVine Local Catalog', comicvine_api: 'ComicVine API',
        metron_api: 'Metron', gcd_local: 'GCD Local Database', gcd_api_v2: 'GCD API',
      }[this.selectedSource] || 'Metadata source';
    },

    queueSeriesCover(cover) {
      this.coverQueue = this.coverQueue.filter(item =>
        item.coverVisible && !item.coverDisposed && item.$el.isConnected);
      if (this.coverQueue.length < 20 && !this.coverQueue.some(item => item.$el === cover.$el)) {
        this.coverQueue.push(cover);
      }
      this.processSeriesCovers();
    },

    async processSeriesCovers() {
      if (this.coverWorker || this.disposed || this.showModal) return;
      this.coverWorker = true;
      try {
        while (this.coverQueue.length && !this.disposed && !this.showModal) {
          await this.coverQueue.shift().loadCover();
        }
      } finally { this.coverWorker = false; }
    },

    destroy() {
      this.disposed = true;
      this.endCatalogWait();
      this.coverQueue = [];
      this.previewSequence++;
      this.previewController?.abort();
    },

    closeModal() {
      if (!this.showModal || this.adding) return;
      const refreshAfterReview = !!this.sidecarReviewId;
      this.endCatalogWait();
      this.showModal = false;
      this.locg = null;
      this.existingReleaseSeriesId = null;
      this.createSeriesJson = false;
      this.sidecarReviewId = null;
      this.previewSequence++;
      this.previewController?.abort();
      this.previewLoading = false;
      this.previewReady = false;
      const trigger = this.trigger?.isConnected && this.trigger !== document.body
        ? this.trigger : document.querySelector('[data-testid="add-series-search-input"]');
      trigger?.focus({ preventScroll: true });
      this.processSeriesCovers();
      if (refreshAfterReview) this.refreshAddResults();
    },

    refreshAddResults() {
      const form = document.getElementById('add-series-search-form');
      if (!this.afterSeriesAdded && form && window.htmx) htmx.trigger(form, 'submit');
    },

    trapFocus(event) {
      const dialog = this.$refs.dialog;
      const controls = [...dialog.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), a[href], [tabindex="0"]')]
        .filter(node => node.getClientRects().length > 0);
      const first = controls[0], last = controls[controls.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog)) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || document.activeElement === dialog)) {
        event.preventDefault(); first.focus();
      }
    },

    previewFailure(status, retryAfter) {
      const reasons = {
        disabled: 'This source is disabled. Enable it in Metadata settings, then retry.',
        feature_disabled: 'This source is disabled by a deployment setting. See Metadata settings for setup instructions.',
        unconfigured: 'Configure this source in Metadata settings, then retry.',
        authentication_failed: 'Check this source\'s credentials in Metadata settings, then retry.',
        not_found: 'This series is no longer available from the selected source.',
        rate_limited: 'This source is rate limited.' + (Number.isSafeInteger(retryAfter) && retryAfter > 0 ? ' Retry in ' + retryAfter + (retryAfter === 1 ? ' second.' : ' seconds.') : ' Try again later.'),
        timeout: 'This source took too long to respond. Retry the preview.',
      };
      return reasons[status] || 'The preview could not be verified. Retry or check Metadata settings.';
    },

    async loadPreview(retry = false) {
      if (this.adding || !this.showModal) return;
      this.previewController?.abort();
      const controller = new AbortController();
      this.previewController = controller;
      const sequence = ++this.previewSequence;
      const source = this.selectedSource, externalId = this.selectedExternalId;
      this.previewLoading = true;
      this.previewLabel = 'Loading preview...';
      this.previewReady = false;
      this.previewFailed = false;
      this.sourceRevision = null;
      this.catalogReview = null;
      this.reviewPage = 0;
      this.addError = '';
      try {
        if (this.locg?.release) {
          await this.loadReleaseCatalog(controller.signal, sequence);
          return;
        }
        if (retry && config.retryDefaultRoot && !this.libraryRootId) {
          const response = await fetch('/api/v1/config/library-roots', {
            signal: controller.signal, cache: 'no-store',
          });
          if (!response.ok) throw new Error('Library roots could not be checked. Retry the preview.');
          const roots = await response.json();
          if (sequence !== this.previewSequence || this.disposed || !this.showModal) return;
          if (!Array.isArray(roots)) throw new Error('Library roots could not be checked. Retry the preview.');
          const root = roots.find(r => r.is_default_managed_destination && r.enabled &&
            r.allow_managed_writes && r.available && r.writable);
          if (root) {
            this.libraryRootId = root.id;
            this.rootLabel = root.path + ' - ' + root.name;
          }
        }
        const rootId = Number(this.libraryRootId);
        if (!Number.isSafeInteger(rootId) || rootId < 1) {
          throw new Error('Choose an enabled managed library root in Media Management, then retry.');
        }
        if (this.locg) {
          await this.loadLocgPreview(controller.signal, sequence);
          return;
        }
        const response = await fetch('/api/v1/metadata/series/preview', {
          method: 'POST', signal: controller.signal,
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': readCsrfTokenFromBody() },
          body: JSON.stringify({ source, external_id: externalId, library_root_id: rootId, ...(retry ? { revalidate: true } : {}) }),
        });
        const data = await response.json();
        if (sequence !== this.previewSequence || this.disposed || !this.showModal) return;
        if (!response.ok) throw new Error(data.error?.message || (typeof data.detail === 'string' ? data.detail : 'Preview failed. Retry the preview.'));
        const profile = data.series?.data;
        if (data.series?.status !== 'ok') throw new Error(this.previewFailure(data.series?.status, data.series?.retry_after_seconds));
        if (data.source !== source || data.external_id !== externalId ||
            profile?.source !== source || profile?.external_id !== externalId ||
            !profile.title || !Number.isSafeInteger(data.source_revision) || data.source_revision < 0) {
          throw new Error('The preview identity changed. Search again before adding this series.');
        }
        this.selectedTitle = profile.title;
        this.selectedPublisher = profile.publisher || '';
        this.selectedYear = profile.year_start || null;
        this.selectedVolume = profile.volume ?? null;
        this.selectedIssueCount = profile.issue_count ?? null;
        this.selectedCoverUrl = safeSeriesCoverUrl(profile.image_url);
        if (data.issues?.status !== 'ok' || !data.issues.data ||
            !Number.isSafeInteger(data.issues.data.total) || data.issues.data.total < 0) {
          throw new Error(this.previewFailure(data.issues?.status, data.issues?.retry_after_seconds));
        }
        if (typeof data.folder_preview !== 'string' || !data.folder_preview.trim()) {
          throw new Error('The folder preview could not be verified. Retry the preview.');
        }
        this.selectedFolderPreview = data.folder_preview;
        this.updateFolderPreview();
        this.selectedIssueCount = data.issues.data.total;
        this.sourceRevision = data.source_revision;
        this.catalogReview = data.catalog_review || null;
        this.previewReady = true;
      } catch (error) {
        if (sequence !== this.previewSequence || this.disposed || !this.showModal) return;
        this.addError = error.name === 'AbortError' ? 'Preview cancelled. Retry the preview.' : error.message;
        this.previewFailed = true;
      } finally {
        if (sequence === this.previewSequence && !this.disposed) this.previewLoading = false;
      }
    },

    updateFolderPreview() {
      if (!this.selectedTitle) {
        this.folderPreview = '';
        return;
      }
      if (this.selectedFolderPreview) {
        this.folderPreview = this.selectedFolderPreview;
        return;
      }
      const year = this.selectedYear || 'Unknown';
      this.folderPreview = this.selectedTitle + ' (' + year + ')';
    },

    addSeriesToLibrary() {
      if (this.adding || this.sidecarReviewId || !this.previewReady || !this.libraryRootId || (this.catalogReview && !this.catalogReview.supported_count)) return;
      this.adding = true;
      this.addError = '';

      const body = {
        source: this.selectedSource,
        external_id: this.selectedExternalId,
        source_revision: this.sourceRevision,
        library_root_id: this.libraryRootId ? parseInt(this.libraryRootId, 10) : null,
      };
      if (this.catalogReview) body.catalog_review_token = this.catalogReview.token;
      if (this.createSeriesJson) body.create_series_json = true;
      if (this.releaseContext?.selection) body.whats_new_selection = this.releaseContext.selection;
      if (this.existingReleaseSeriesId) body.whats_new_existing_link = {
        series_id: this.existingReleaseSeriesId, watch_id: this.releaseContext.active_watch_id ?? null,
      };

      const selection = this.locg;
      const endpoint = selection?.release ? '/api/v1/whats-new/locg-add'
        : selection ? '/htmx/series/locg-add' : '/api/v1/series';
      fetch(endpoint, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': readCsrfTokenFromBody(),
        },
        body: JSON.stringify(selection?.release ? {
          selection: selection.release, token: selection.token, create_series_json: body.create_series_json,
        } : selection ? {
          q: selection.q, series_id: selection.series_id, token: selection.token,
          publication_id: selection.publication_id || undefined,
          create_series_json: body.create_series_json,
        } : body),
      })
        .then(async res => {
          const data = await res.json();
          if (!res.ok) throw new Error((data.error && data.error.message) || (typeof data.detail === 'string' ? data.detail : 'Failed to add series.'));
          return { data, sidecar: res.headers.get('X-Pullbox-Series-Json') };
        })
        .then(({ data, sidecar }) => {
          this.adding = false;
          if (this.disposed) return;
          if (typeof this.afterSeriesAdded === 'function') this.afterSeriesAdded(data);
          if (body.create_series_json && sidecar !== 'created' && sidecar !== 'existing' && Number.isSafeInteger(data.id) && data.id > 0) {
            this.sidecarReviewId = data.id;
            this.$nextTick(() => requestAnimationFrame(() => {
              if (this.showModal && this.sidecarReviewId) this.$refs.sidecarReviewLink?.focus();
            }));
          } else {
            this.closeModal();
            const suffix = sidecar === 'created' ? ' Created series.json.' :
              sidecar === 'existing' ? ' No new folder or series.json was created.' : '';
            const message = body.whats_new_existing_link
              ? 'Release linked to "' + data.title + '".'
              : '"' + (data.title || this.selectedTitle) + '" is in your library.' + suffix;
            if (typeof showToast === 'function') showToast({ message, level: 'success' });
            if (config.chapterReturn) {
              window.location.assign(config.chapterReturn);
              return;
            }
            this.refreshAddResults();
          }
        })
        .catch(err => {
          if (this.disposed) return;
          this.addError = err.message;
          this.adding = false;
          this.sourceRevision = null;
          this.catalogReview = null;
          this.folderPreview = '';
          this.selectedFolderPreview = '';
          this.previewReady = false;
          this.previewFailed = true;
        });
    },
  };
}

function importMetronSeries(config) {
  const shared = addSeries();
  return {
    ...shared,
    importJobId: config.jobId,
    importSeriesId: null,
    importContextReady: false,

    async openImportPreview(detail) {
      if (detail.jobId !== this.importJobId || this.adding || this.showModal) return;
      this.importSeriesId = detail.seriesId;
      this.trigger = detail.trigger;
      this.showModal = true;
      this.selectedTitle = 'Provider series';
      this.selectedSource = '';
      this.selectedExternalId = '';
      this.selectedPublisher = this.selectedCoverUrl = this.selectedFolderPreview = '';
      this.selectedYear = this.selectedIssueCount = null;
      this.folderPreview = this.rootLabel = this.addError = '';
      this.libraryRootId = null;
      this.previewReady = this.previewFailed = this.importContextReady = false;
      this.$nextTick(() => this.$refs.dialog.focus({ preventScroll: true }));
      await this.loadPreview();
    },

    async loadPreview(retry = false) {
      if (this.adding || !this.showModal) return;
      if (this.importContextReady) return shared.loadPreview.call(this, retry);
      this.previewController?.abort();
      const controller = new AbortController();
      this.previewController = controller;
      const sequence = ++this.previewSequence;
      const timeout = setTimeout(() => controller.abort(), 30000);
      this.previewLoading = true;
      this.previewFailed = false;
      this.addError = '';
      try {
        const response = await fetch(`/import/${this.importJobId}/series/${this.importSeriesId}/identity-preview${config.followUp ? '?follow_up=true' : ''}`, { signal: controller.signal });
        const data = await response.json();
        if (sequence !== this.previewSequence || this.disposed || !this.showModal) return;
        if (!response.ok) throw new Error(data.detail || data.error?.message || 'This import changed. Close the preview and review it again.');
        if (!['metron_api', 'gcd_local', 'gcd_api_v2'].includes(data.source) || !/^[1-9][0-9]*$/.test(data.external_id)) throw new Error('The provider identity could not be verified. Review the source.');
        this.selectedSource = data.source;
        this.selectedExternalId = data.external_id;
        this.selectedTitle = data.title;
        this.libraryRootId = data.library_root_id;
        this.rootLabel = data.root_label;
        this.importContextReady = true;
      } catch (error) {
        if (sequence !== this.previewSequence || this.disposed || !this.showModal) return;
        this.addError = error.name === 'AbortError' ? 'Import lookup timed out. Retry the preview.' : error.message;
        this.previewFailed = true;
      } finally {
        clearTimeout(timeout);
        if (sequence === this.previewSequence) this.previewLoading = false;
      }
      if (this.importContextReady && this.showModal && !this.disposed) await shared.loadPreview.call(this, retry);
    },

    afterSeriesAdded() {
      const detail = { jobId: this.importJobId, seriesId: this.importSeriesId };
      queueMicrotask(() => window.dispatchEvent(new CustomEvent('import:metron-added', { detail })));
    },
  };
}

function importLibrarySeriesSearch(config) {
  const review = importReviewSeriesChoiceData(config);
  const shared = config.exactFollowUp ? importMetronSeries(config) : addSeries(config);
  return {
    ...review,
    ...shared,
    addedSeries: null,
    close(force) {
      if (this.showModal || this.adding) return;
      htmx.trigger(document.getElementById('cv-search-modal'), 'htmx:abort');
      review.close.call(this, force);
    },
    closeModal() {
      if (!this.showModal || this.adding) return;
      shared.closeModal.call(this);
      // The search panel must be visible again before Firefox can accept focus.
      this.$nextTick(() => requestAnimationFrame(() => {
        const target = this.addedSeries ? this.$refs.chooseAdded : this.trigger;
        if (!this.showModal && !this.disposed && target?.isConnected) target.focus({ preventScroll: true });
      }));
    },
    previewResult(button) {
      selectResult({
        source: button.dataset.source, externalId: button.dataset.externalId,
        title: button.dataset.title,
      }, button, this);
    },
    afterSeriesAdded(data) {
      this.addedSeries = { id: data.id, title: data.title || this.selectedTitle, source: this.selectedSource, externalId: this.selectedExternalId };
    },
    chooseAddedSeries() {
      if (!Number.isSafeInteger(this.addedSeries?.id) || this.addedSeries.id < 1 || this.selecting) return;
      this.selecting = true;
      this.error = '';
      performHtmxSwap('GET', `/import/${config.jobId}/series/${config.seriesId}/review-library?library_series_id=${this.addedSeries.id}${config.followUp ? '&follow_up=true' : ''}`, {
        target: '#cv-search-modal', swap: 'innerHTML',
      }).catch(() => {
        this.error = 'The series was added, but this review could not reload. Reopen Choose library series; no files were selected.';
      }).finally(() => { this.selecting = false; });
    },
  };
}

function selectResult(payload, sourceEl = null, targetComponent = null) {
  const resolvedPayload = (typeof payload === 'number' || typeof payload === 'string')
    ? {
        externalId: sourceEl?.dataset.seriesExternalId || String(payload),
        source: sourceEl?.dataset.seriesSource || 'comicvine_api',
        locg: sourceEl?.dataset.seriesSource === 'locg' ? {
          q: sourceEl.dataset.locgQuery, series_id: sourceEl.dataset.locgParent,
          publication_id: sourceEl.dataset.locgPublication,
        } : null,
        title: sourceEl?.dataset.seriesTitle || '',
        publisher: sourceEl?.dataset.seriesPublisher || '',
        year: sourceEl?.dataset.seriesYear ? Number(sourceEl.dataset.seriesYear) : null,
        issueCount: sourceEl?.dataset.seriesIssueCount ? Number(sourceEl.dataset.seriesIssueCount) : null,
        coverUrl: sourceEl?.closest('[data-testid="add-series-result-card"]')
          ?.querySelector('[data-metadata-series-cover]')?.getAttribute('src') || sourceEl?.dataset.seriesCoverUrl || '',
        description: sourceEl?.dataset.seriesDescription || '',
        folderPreview: sourceEl?.dataset.seriesFolderPreview || '',
      }
    : payload;
  const el = document.getElementById('add-series-app');
  const component = targetComponent || Alpine.$data(el);
  if (component.adding) return;
  component.trigger = sourceEl || document.activeElement;
  component.selectedSource = resolvedPayload.source || 'comicvine_api';
  component.locg = resolvedPayload.locg || null;
  component.selectedExternalId = String(resolvedPayload.externalId || resolvedPayload.id || '');
  component.selectedTitle = resolvedPayload.title || '';
  component.selectedPublisher = resolvedPayload.publisher || '';
  component.selectedYear = resolvedPayload.year || null;
  component.selectedIssueCount = resolvedPayload.issueCount ?? null;
  component.selectedCoverUrl = safeSeriesCoverUrl(resolvedPayload.coverUrl);
  component.selectedDescription = resolvedPayload.description || '';
  component.selectedFolderPreview = resolvedPayload.folderPreview || '';
  component.addError = '';
  component.showModal = true;
  component.updateFolderPreview();
  component.$nextTick(() => requestAnimationFrame(() => {
    if (component.showModal && !component.disposed) {
      component.$refs.dialog.focus({ preventScroll: true });
    }
  }));
  component.selectedVolume = null;
  component.loadPreview();
}
