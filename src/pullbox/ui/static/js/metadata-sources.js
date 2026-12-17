function gcdLocalSettings(seed, csrf) {
  return {
    gcdBase: seed, gcdPath: seed?.settings?.database_path || '', gcdBusy: false,
    gcdError: '', gcdMessage: '', gcdController: null, gcdAlive: true,
    gcdCatalogRows: [], gcdCatalogError: false, gcdCatalogGeneration: 0,
    gcdCatalogChecking: false, gcdCatalogNotice: '',
    gcdRestoring: false,
    init() { this.loadCatalogs(); },
    async loadCatalogs(announce = false) {
      const generation = ++this.gcdCatalogGeneration;
      this.gcdCatalogChecking = true;
      this.gcdCatalogNotice = '';
      const states = {
        matches: 'File matches the size and file attributes recorded at validation.',
        changed: 'File changed since validation. Validate the mounted dump again before using it.',
        missing: 'File missing. Check the mount or validate a replacement.',
        unavailable: 'File could not be checked. Check the mount and refresh catalog status.',
        not_checked: 'File not checked while GCD is disabled.',
      };
      try {
        const response = await fetch('/api/v1/metadata/sources/gcd_local/catalogs', {
          cache: 'no-store', signal: AbortSignal.timeout(15000),
        });
        if (!response.ok) throw new Error('load');
        const data = await response.json();
        if (!this.gcdAlive || generation !== this.gcdCatalogGeneration) return;
        this.gcdCatalogRows = [['current', 'Last validated catalog'], ['previous', 'Previous catalog']]
          .filter(([key]) => data[key])
          .map(([key, label]) => ({...data[key], key, label, revision: data.revision, stateLabel: states[data[key].file_state]}));
        this.gcdCatalogError = false;
        if (announce) this.gcdCatalogNotice = 'Catalog status refreshed.';
      } catch (_) {
        if (!this.gcdAlive || generation !== this.gcdCatalogGeneration) return;
        this.gcdCatalogRows = []; this.gcdCatalogError = true;
      } finally {
        if (this.gcdAlive && generation === this.gcdCatalogGeneration) this.gcdCatalogChecking = false;
      }
    },
    destroy() { this.gcdAlive = false; this.gcdController?.abort(); },
    cancelGcd() { this.gcdController?.abort(); },
    prioritiesUpdated(detail) {
      const policy = detail?.policies?.find(item => item.source === 'gcd_local');
      if (policy && this.gcdBase?.revision === detail.previousRevisions?.gcd_local) {
        this.gcdBase = JSON.parse(JSON.stringify(policy));
        this.loadCatalogs();
      }
    },
    async reloadGcd() {
      if (this.gcdBusy) return;
      this.gcdBusy = true;
      try {
        const response = await fetch('/api/v1/metadata/sources');
        if (!response.ok) throw new Error('load');
        const data = await response.json();
        if (!this.gcdAlive) return;
        this.gcdBase = data.find(item => item.source === 'gcd_local');
        this.gcdPath = this.gcdBase?.settings?.database_path || '';
        this.gcdError = ''; this.gcdMessage = '';
        this.loadCatalogs();
      } catch (_) {
        if (this.gcdAlive) this.gcdError = 'Could not load GCD settings. Your draft is kept; retry.';
      } finally { this.gcdBusy = false; }
    },
    canRestore(catalog) {
      return catalog.key === 'previous' && catalog.file_state === 'matches' && this.gcdBase?.enabled
        && catalog.revision === this.gcdBase.revision && this.gcdPath.trim() === this.gcdBase.settings.database_path;
    },
    async saveGcd(enabled, restore = null) {
      if (this.gcdBusy) return;
      if (restore && !this.canRestore(restore)) return;
      const base = this.gcdBase;
      this.gcdRestoring = Boolean(restore);
      this.gcdBusy = true; this.gcdError = ''; this.gcdMessage = '';
      this.gcdController = new AbortController();
      const timeout = setTimeout(() => this.gcdController?.abort(), 310000);
      try {
        const url = '/api/v1/metadata/sources/gcd_local' + (restore ? '/catalogs/restore' : '');
        const response = await fetch(url, {
          method: restore ? 'POST' : 'PUT', signal: this.gcdController.signal,
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
          body: JSON.stringify(restore ? {revision: restore.revision, previous_sha256: restore.sha256}
            : {revision: base.revision, enabled, priority: base.priority,
            domain_priorities: base.domain_priorities,
            settings: enabled ? {database_path: this.gcdPath.trim()} : base.settings}),
        });
        const data = await response.json();
        if (!this.gcdAlive) return;
        if (!response.ok) {
          this.gcdError = !restore && response.status === 409
            ? 'GCD settings changed in another session. Load saved GCD settings before retrying.'
            : typeof data.detail === 'string' ? data.detail : 'GCD validation failed. Check the dump and retry.';
          return;
        }
        this.gcdBase = data;
        this.gcdPath = data.settings.database_path || '';
        this.gcdMessage = restore ? 'Previous catalog restored. GCD Local searches now use ' + restore.file_name + '.'
          : enabled ? 'GCD is enabled. You can search, preview and add series.' : 'GCD is disabled. The database and its saved path are unchanged.';
        window.dispatchEvent(new CustomEvent('metadata-credentials-updated', {
          detail: {source: 'gcd_local', previousRevision: base.revision, policy: data},
        }));
      } catch (_) {
        if (this.gcdAlive) this.gcdError = restore
          ? 'Could not confirm the restore. Load saved GCD settings to see which catalog is active before retrying.'
          : 'Validation stopped or the connection was lost. Load saved GCD settings to confirm the current source before retrying.';
      } finally {
        clearTimeout(timeout); this.gcdController = null; this.gcdBusy = false; this.gcdRestoring = false;
        if (this.gcdAlive) this.loadCatalogs();
      }
    },
  };
}

function metadataRetryDuration(seconds) {
  if (!/^[1-9]\d{0,5}$/.test(seconds) || Number(seconds) > 7 * 86400) return '';
  return seconds + (Number(seconds) === 1 ? ' second' : ' seconds');
}

function gcdProductionApiSettings(seed, csrf, credentialOrigin) {
  const clone = value => JSON.parse(JSON.stringify(value));
  const upgradeMessage = 'This server does not support these GCD credential controls. Update or restart Pullbox, then reload Metadata settings.';
  return {
    base: clone(seed), enabled: Boolean(seed?.enabled), token: '', verified: '', suffix: '', testingToken: false, confirmingRemoval: false,
    busy: false, error: '', message: '', conflict: false, alive: true, controllers: new Set(), signInOpen: false,
    username: '', password: '',
    clearSignIn() { this.username = ''; this.password = ''; },
    init() { this.loadHint(); },
    destroy() { this.alive = false; this.token = this.verified = ''; this.clearSignIn(); this.controllers.forEach(c => c.abort()); },
    toggleSignIn(open = !this.signInOpen) {
      this.signInOpen = open;
      if (!open) this.clearSignIn();
    },
    async loadHint() {
      const revision = this.base.revision;
      this.suffix = '';
      if (!this.base.credential_configured) return;
      try {
        const result = await this.request('/api/v1/metadata/sources/gcd_api_v2/production/token-hint');
        if (this.alive && result.ok && result.data.revision === revision && this.base.revision === revision)
          this.suffix = result.data.suffix || '';
      } catch (_) { /* Keep the saved credential masked if the hint is unavailable. */ }
    },
    get dirty() {
      return this.enabled !== this.base.enabled || Boolean(this.token);
    },
    get signInBlocked() {
      return this.conflict || Boolean(this.token) || this.confirmingRemoval || (this.base.enabled && !this.enabled);
    },
    get needsCredential() {
      return this.enabled && !this.base.credential_configured && !this.token;
    },
    prioritiesUpdated(detail) {
      const policy = detail?.policies?.find(item => item.source === 'gcd_api_v2');
      if (policy && this.base.revision === detail.previousRevisions?.gcd_api_v2) {
        this.base = clone(policy);
      }
    },
    async request(url, options = {}) {
      const controller = new AbortController();
      this.controllers.add(controller);
      const timeout = setTimeout(() => controller.abort(), 20000);
      try {
        const response = await fetch(url, {...options, signal: controller.signal,
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf,
            ...(credentialOrigin && {'X-GCD-Credential-Origin': credentialOrigin})}});
        return {
          ok: response.ok, status: response.status, data: response.ok ? await response.json() : null,
          retryDuration: metadataRetryDuration(response.headers.get('Retry-After')),
        };
      } finally { clearTimeout(timeout); this.controllers.delete(controller); }
    },
    async reload() {
      if (this.busy) return;
      this.busy = true;
      try {
        const response = await this.request('/api/v1/metadata/sources');
        if (!this.alive) return;
        if (!response.ok) throw new Error('load');
        this.base = clone(response.data.find(item => item.source === 'gcd_api_v2'));
        this.enabled = this.base.enabled;
        this.token = ''; this.verified = ''; this.loadHint(); this.clearSignIn(); this.conflict = false;
        this.error = ''; this.message = 'Saved GCD API settings loaded.';
        window.dispatchEvent(new CustomEvent('metadata-source-health-loaded', {detail: response.data}));
      } catch (_) {
        if (this.alive) this.error = 'Could not load GCD API settings. Your draft is kept; retry.';
      } finally { this.busy = false; }
    },
    resetCheck() { this.verified = ''; this.error = ''; this.message = ''; },
    async testToken() {
      if (this.busy || this.conflict || (!this.token && !this.base.credential_configured)) return;
      this.resetCheck();
      const draft = this.token, revision = this.base.revision;
      if (draft && (!/^[\x21-\x7e]+$/.test(draft) || draft.length > 4096 || draft.startsWith('enc:'))) {
        this.error = 'Enter your GCD API token without spaces or line breaks.'; return;
      }
      this.busy = this.testingToken = true;
      try {
        const result = await this.request('/api/v1/metadata/sources/gcd_api_v2/production/test-token', {
          method: 'POST', body: JSON.stringify({revision, ...(draft && {credential: draft})}),
        });
        if (!this.alive || this.base.revision !== revision || this.token !== draft) return;
        if (result.status === 409) {
          this.conflict = true; this.error = 'GCD API settings changed. Load saved GCD API settings before retrying.';
        } else if (result.status === 404 || result.status === 405) this.error = upgradeMessage;
        else if (result.ok && result.data.status === 'ok') {
          this.verified = draft;
          this.message = draft ? 'Token verified. Select Save token to keep it.' : 'Saved token verified.';
        } else {
          const messages = {authentication_failed: 'GCD rejected the token.', rate_limited: 'GCD is rate-limited.', timeout: 'The GCD token check timed out.'};
          const wait = metadataRetryDuration(result.data?.retry_after_seconds);
          this.error = (messages[result.data?.status] || 'Could not verify the GCD token.') + (wait ? ' Wait at least ' + wait + ' before retrying.' : '') + ' Saved settings are unchanged.';
        }
      } catch (_) {
        if (this.alive) this.error = 'Could not test the token. Saved settings are unchanged.';
      } finally { this.busy = this.testingToken = false; }
    },
    async removeToken() {
      if (this.busy || this.confirmingRemoval || this.conflict || !this.base.credential_configured) return;
      const revision = this.base.revision;
      this.confirmingRemoval = true;
      try {
        if (await pbConfirm({title: 'Remove the saved token and disable GCD API?', message: 'GCD Local and your metadata source order will stay unchanged.', confirmText: 'Remove token', destructive: true})
            && this.alive && this.base.revision === revision) await this.save(true);
      } finally { this.confirmingRemoval = false; }
    },
    async save(remove = false) {
      if (this.busy || this.conflict || (remove ? !this.base.credential_configured : !this.dirty)) return;
      this.error = ''; this.message = '';
      if (!remove && this.needsCredential) {
        this.error = 'Enter a token before enabling GCD API, or select Sign in with GCD instead.'; return;
      }
      if (!remove && this.token && this.token !== this.verified) return;
      const base = clone(this.base);
      this.busy = true;
      try {
        const response = await this.request('/api/v1/metadata/sources/gcd_api_v2/production', {
          method: 'PUT', body: JSON.stringify({revision: base.revision, enabled: !remove && this.enabled,
            priority: base.priority, domain_priorities: base.domain_priorities, settings: base.settings,
            ...(this.token && !remove ? {credential: this.token} : {}), clear_credential: remove}),
        });
        if (!this.alive) return;
        if (response.status === 409) {
          this.conflict = true;
          this.error = 'GCD API settings changed in another session. Your draft is kept. Load saved GCD API settings before retrying.';
          return;
        }
        if (response.status === 404 || response.status === 405) {
          this.error = upgradeMessage; return;
        }
        if (!response.ok) throw new Error('save');
        this.base = clone(response.data); this.enabled = this.base.enabled;
        this.token = ''; this.verified = ''; this.loadHint(); this.conflict = false;
        this.message = remove ? 'Token removed. GCD API is disabled.' : 'GCD API settings saved.';
        window.dispatchEvent(new CustomEvent('metadata-credentials-updated', {
          detail: {source: 'gcd_api_v2', previousRevision: base.revision, policy: response.data},
        }));
      } catch (_) {
        if (this.alive) {
          this.conflict = true;
          this.error = 'Could not save GCD API settings. Your draft is kept. Load saved settings to confirm before retrying.';
        }
      } finally { this.busy = false; }
    },
    async signIn() {
      if (!this.signInOpen || this.busy || this.signInBlocked || !this.username || !this.password) return;
      const base = clone(this.base);
      const input = {revision: base.revision, username: this.username, password: this.password};
      this.busy = true; this.error = ''; this.message = ''; this.clearSignIn();
      try {
        const pending = this.request('/api/v1/metadata/sources/gcd_api_v2/production/sign-in', {
          method: 'POST', body: JSON.stringify(input),
        });
        input.username = ''; input.password = '';
        const response = await pending;
        if (!this.alive) return;
        if (response.status === 409) {
          this.conflict = true;
          this.error = 'GCD API settings changed. Your sign-in fields were cleared. Load saved GCD API settings before retrying.';
          return;
        }
        if (!response.ok) {
          const wait = response.retryDuration && 'Wait ' + response.retryDuration + ' before signing in again.';
          const messages = new Map([
            [400, 'GCD did not accept the sign-in or token. Check your GCD credentials. The saved source is unchanged.'],
            [404, upgradeMessage],
            [405, upgradeMessage],
            [429, 'GCD is rate-limited. ' + (wait || 'Wait before signing in again.') + ' The saved source is unchanged.'],
            [502, 'GCD sign-in or its connection check failed. ' + (wait || 'Try again later.') + ' The saved source is unchanged.'],
            [504, 'GCD sign-in or its connection check timed out. Try again later. The saved source is unchanged.'],
          ]);
          if (!messages.has(response.status)) throw new Error('sign-in');
          this.error = messages.get(response.status);
          return;
        }
        this.base = clone(response.data); this.enabled = this.base.enabled;
        this.token = ''; this.verified = ''; this.loadHint(); this.conflict = false;
        this.message = 'GCD connected. A verified token is saved; your username and password were not saved.';
        window.dispatchEvent(new CustomEvent('metadata-credentials-updated', {
          detail: {source: 'gcd_api_v2', previousRevision: base.revision, policy: response.data},
        }));
      } catch (_) {
        if (this.alive) {
          this.conflict = true;
          this.error = 'The connection was lost. Your sign-in fields were cleared. Load saved GCD API settings to confirm before retrying.';
        }
      } finally { input.username = ''; input.password = ''; this.clearSignIn(); this.busy = false; }
    },
  };
}

function metadataSourceSettings(seed, csrf) {
  const clone = value => JSON.parse(JSON.stringify(value));
  const labels = {
    comicvine_local: 'ComicVine Local Catalog', comicvine_api: 'ComicVine API',
    metron_api: 'Metron', gcd_local: 'GCD Local Database', gcd_api_v2: 'GCD API', locg: 'LOCG',
  };
  return {
    sources: clone(seed), savedSources: clone(seed), order: [], domainOrders: {},
    domains: {core: 'Core metadata', issues: 'Issue catalogs', artwork: 'Artwork', story_arcs: 'Story arcs'},
    labels, saving: false, testing: null, message: '', error: '', conflict: false,
    healthMessage: '', controllers: new Set(), alive: true, savedOrder: '', refreshing: false,
    metronBase: null, metronEnabled: false, metronToken: '', metronSuffix: '', metronVerified: '', metronTesting: false,
    metronSaving: false, metronError: '', metronMessage: '', metronConflict: false,
    quotaNow: Date.now(), quotaTimer: null,
    healthRefreshPending: false,
    retryOpen: false, retrySource: null, retryPage: {items: [], total: 0, offset: 0, limit: 10, has_more: false},
    retryController: null, retryError: '',
    get retryLoading() { return Boolean(this.retryController); },
    retriesOpenFor(source) { return this.retryOpen && this.retrySource === source; },
    init() {
      this.accept(seed);
      this.acceptMetron(seed.find(item => item.source === 'metron_api'));
      this.$watch('sources', () => this.scheduleQuotaExpiry());
      this.scheduleQuotaExpiry();
    },
    get metronQuota() {
      return this.sources.find(item => item.source === 'metron_api')?.quota;
    },
    get metronAuthNotice() {
      const item = this.sources.find(row => row.source === 'metron_api');
      if (!item?.enabled || item.account?.status !== 'authentication_failed') return '';
      return this.holdMessage(item);
    },
    scheduleQuotaExpiry() {
      clearTimeout(this.quotaTimer);
      this.quotaNow = Date.now();
      const deadlines = Object.values(this.metronQuota || {}).map(row => Date.parse(row?.reset_at))
        .filter(at => at > this.quotaNow);
      if (deadlines.length) this.quotaTimer = setTimeout(
        () => this.scheduleQuotaExpiry(), Math.min(2147483647, Math.min(...deadlines) - this.quotaNow + 1)
      );
    },
    metronWindows() {
      const rows = [];
      for (const [key, label] of [['burst', 'Minute:'], ['daily', 'Daily:']]) {
        const row = this.metronQuota?.[key];
        if (row && Date.parse(row.reset_at) > this.quotaNow) rows.push({
          label, detail: row.remaining.toLocaleString() + ' of ' + row.limit.toLocaleString() +
            ' remaining. Resets ' + this.dateLabel(row.reset_at) + '.',
        });
      }
      return rows;
    },
    destroy() {
      clearTimeout(this.quotaTimer);
      this.alive = false; this.metronToken = ''; this.metronVerified = '';
      this.controllers.forEach(controller => controller.abort());
    },
    get busy() { return this.saving || this.testing || this.refreshing || this.metronSaving || this.metronTesting; },
    get metronDirty() {
      return Boolean(this.metronBase && (this.metronEnabled !== this.metronBase.enabled ||
        this.metronToken));
    },
    acceptMetron(item) {
      this.metronBase = item ? clone(item) : null;
      this.metronEnabled = Boolean(item?.enabled);
      this.metronToken = ''; this.metronVerified = ''; this.metronSuffix = '';
      if (item?.credential_configured) this.loadMetronHint(item.revision);
      this.metronError = ''; this.metronMessage = ''; this.metronConflict = false;
    },
    async loadMetronHint(revision) {
      try {
        const response = await this.request('/api/v1/metadata/sources/metron_api/token-hint');
        if (this.alive && response.ok && this.metronBase?.revision === revision && response.data.revision === revision)
          this.metronSuffix = response.data.suffix || '';
      } catch (_) { /* Keep the token masked when the hint is unavailable. */ }
    },
    resetMetronCheck() {
      this.metronVerified = ''; this.metronMessage = ''; this.metronError = '';
    },
    async testMetronToken() {
      if (this.busy || this.metronConflict || !this.metronBase) return;
      this.resetMetronCheck();
      const draft = this.metronToken, revision = this.metronBase.revision;
      if (draft && (!/^[\x21-\x7e]+$/.test(draft) || draft.length > 4096 || draft.startsWith('enc:'))) {
        this.metronError = 'Enter the API token from your Metron account, without spaces or line breaks.';
        return;
      }
      if (!draft && !this.metronBase.credential_configured) return;
      this.metronTesting = true;
      try {
        const response = await this.request('/api/v1/metadata/sources/metron_api/test-token', {
          method: 'POST', body: JSON.stringify({revision, ...(draft && {credential: draft})}),
        });
        if (!this.alive || draft !== this.metronToken || revision !== this.metronBase?.revision) return;
        if (response.status === 409) {
          this.metronConflict = true;
          this.metronError = 'Metron settings changed. Load saved Metron settings before retrying.';
        } else if (response.ok && response.data.status === 'ok') {
          this.metronVerified = draft;
          this.metronMessage = draft ? 'Token verified. Select Save token to keep it.' : 'Saved token verified.';
        } else if (response.ok) {
          this.metronError = response.data.status === 'authentication_failed'
            ? (draft ? 'Authentication failed. Check the token you entered. Your saved settings have not changed.'
                     : 'Authentication required. Check your token in Metron before testing again.')
            : 'Token check: ' + this.testOutcome(response.data) + '.';
          const wait = metadataRetryDuration(response.data.retry_after_seconds);
          if (wait) this.metronError += ' Wait at least ' + wait + ' before retrying.';
        } else throw new Error('test');
      } catch (_) {
        if (this.alive) this.metronError = 'Could not test the token. The saved settings are unchanged.';
      } finally {
        this.metronTesting = false;
        if (this.metronBase.enabled) this.healthRefreshPending = true;
        this.flushHealthRefresh();
      }
    },
    async removeMetron() {
      if (this.busy || this.metronConflict || !this.metronBase?.credential_configured) return;
      const revision = this.metronBase.revision;
      if (await pbConfirm({title: 'Remove the saved token and disable Metron?', message: 'Your metadata source order will stay the same.', confirmText: 'Remove token', destructive: true})
          && this.alive && this.metronBase?.revision === revision) await this.saveMetron(true);
    },
    async saveMetron(remove = false) {
      if (this.busy || this.metronConflict || (remove ? !this.metronBase?.credential_configured : !this.metronDirty)) return;
      this.metronError = ''; this.metronMessage = '';
      if (!remove && this.metronEnabled && !this.metronToken && !this.metronBase.credential_configured) {
        this.metronError = 'Enter a token before enabling Metron.';
        return;
      }
      if (!remove && this.metronToken && this.metronVerified !== this.metronToken) return;
      this.metronSaving = true;
      const base = clone(this.metronBase);
      try {
        const response = await this.request('/api/v1/metadata/sources/metron_api', {
          method: 'PUT', body: JSON.stringify({
            revision: base.revision, enabled: !remove && this.metronEnabled,
            priority: base.priority, domain_priorities: base.domain_priorities, settings: base.settings,
            ...(this.metronToken && !remove ? {credential: this.metronToken} : {}),
            clear_credential: remove,
          }),
        });
        if (!this.alive) return;
        if (response.status === 409) {
          this.metronConflict = true;
          this.metronError = 'Metron settings changed in another session. Your draft is kept. Load saved Metron settings before trying again.';
          return;
        }
        if ([400, 401, 403, 404, 405, 422, 429].includes(response.status)) {
          this.metronError = 'Could not save Metron settings. Your draft is kept; check the settings and retry.';
          return;
        }
        if (!response.ok) throw new Error('save');
        const policy = response.data;
        const current = this.sources.find(item => item.source === 'metron_api');
        const descriptor = {...current, ...policy, quota: null, account: null, availability: policy.configuration_status ||
          (!policy.enabled ? 'disabled' : !policy.credential_configured ? 'unconfigured' : null)};
        this.sources = this.sources.map(item => item.source === 'metron_api' ? descriptor : item);
        // Only advance the priority revision when that draft saw the same policy.
        this.savedSources = this.savedSources.map(item =>
          item.source === 'metron_api' && item.revision === base.revision ? clone(descriptor) : item);
        this.acceptMetron(policy);
        this.healthRefreshPending = true;
        this.healthMessage = '';
        this.metronMessage = remove ? 'Token removed. Metron is disabled.' : 'Metron settings saved.';
      } catch (_) {
        if (this.alive) {
          this.metronConflict = true;
          this.metronError = 'Could not confirm the save. Load saved Metron settings before retrying.';
        }
      } finally { this.metronSaving = false; this.flushHealthRefresh(); }
    },
    async reloadMetron() {
      if (this.busy) return;
      this.metronSaving = true;
      try {
        const response = await this.request('/api/v1/metadata/sources');
        if (!response.ok) throw new Error('load');
        if (!this.alive) return;
        this.sources = response.data;
        this.acceptMetron(response.data.find(item => item.source === 'metron_api'));
        this.healthMessage = '';
      } catch (_) {
        if (this.alive) this.metronError = 'Could not load Metron settings. Your draft is kept; check the connection and retry.';
      } finally { this.metronSaving = false; this.flushHealthRefresh(); }
    },
    flushHealthRefresh() {
      if (this.alive && this.healthRefreshPending && !this.busy) {
        this.healthRefreshPending = false;
        this.refreshHealth();
      }
    },
    sourceUpdated(detail) {
      if (detail?.policy && detail.policy.source === detail.source) {
        const current = this.sources.find(item => item.source === detail.source);
        const descriptor = {...current, ...detail.policy};
        if (current && detail.policy.revision > current.revision && Object.hasOwn(detail.policy, 'availability')) {
          // The save confirms access for this revision, not the old credential's account health.
          descriptor.account = null;
          this.sources = this.sources.map(item => item.source === detail.source ? descriptor : item);
        }
        // A same-page save may advance its own baseline, not an unseen external edit.
        this.savedSources = this.savedSources.map(item =>
          item.source === detail.source && item.revision === detail.previousRevision
            ? clone(descriptor) : item);
      }
      this.refreshHealth();
    },
    eligible(domain) {
      return this.order.filter(source => {
        if (source === 'locg') return domain === 'core' || domain === 'artwork';
        return domain !== 'artwork' || source !== 'gcd_local';
      });
    },
    accept(data) {
      this.sources = clone(data);
      this.savedSources = clone(data);
      this.restoreOrder(data);
    },
    restoreOrder(data) {
      // LOCG participates in priority, not API credential or connection-test rows.
      const locg = data.find(item => item.locg_priority)?.locg_priority;
      const ranked = [...data, {source: 'locg', priority: 1001, domain_priorities: {}, ...locg}];
      ranked.sort((a, b) => a.priority - b.priority || a.source.localeCompare(b.source));
      this.order = ranked.map(item => item.source);
      this.domainOrders = {};
      for (const domain of Object.keys(this.domains)) {
        if (data.some(item => Object.hasOwn(item.domain_priorities, domain))) {
          this.domainOrders[domain] = this.eligible(domain).sort((a, b) => {
            const left = ranked.find(item => item.source === a);
            const right = ranked.find(item => item.source === b);
            return (left.domain_priorities[domain] ?? left.priority) -
              (right.domain_priorities[domain] ?? right.priority) || a.localeCompare(b);
          });
        }
      }
      this.savedOrder = this.signature();
    },
    signature() {
      return JSON.stringify({order: this.order, domain_orders: Object.fromEntries(
        Object.keys(this.domains).filter(domain => this.domainOrders[domain]).map(domain => [domain, this.domainOrders[domain]])
      )});
    },
    get dirty() {
      return this.signature() !== this.savedOrder;
    },
    move(domain, index, direction) {
      if (this.busy) return;
      const order = domain === 'global' ? this.order : this.domainOrders[domain];
      const target = index + direction;
      if (!order || target < 0 || target >= order.length) return;
      const focused = document.activeElement;
      const row = focused?.closest('[data-source-row]');
      [order[index], order[target]] = [order[target], order[index]];
      this.message = '';
      if (row && this.$root.contains(row)) {
        this.$nextTick(() => {
          const button = focused.disabled ? row.querySelector('button:not(:disabled)') : focused;
          button?.focus({preventScroll: true});
        });
      }
    },
    toggleDomain(domain, enabled) {
      if (this.busy) return;
      if (enabled) this.domainOrders[domain] = this.eligible(domain);
      else delete this.domainOrders[domain];
      this.message = '';
    },
    reset() {
      if (this.busy) return;
      this.restoreOrder(this.savedSources);
      this.message = ''; this.error = ''; this.conflict = false;
    },
    async request(url, options = {}, controller = new AbortController()) {
      this.controllers.add(controller);
      const timeout = setTimeout(() => controller.abort(), 20000);
      try {
        const response = await fetch(url, {
          ...options, signal: controller.signal,
          headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
        });
        const data = await response.json();
        return {ok: response.ok, status: response.status, data};
      } finally {
        clearTimeout(timeout);
        this.controllers.delete(controller);
      }
    },
    async save() {
      if (this.busy || !this.dirty) return;
      this.saving = true; this.error = ''; this.message = ''; this.conflict = false;
      const revisions = Object.fromEntries(this.savedSources.map(item => [item.source, item.revision]));
      try {
        const response = await this.request('/api/v1/metadata/priorities', {
          method: 'PUT', body: JSON.stringify({
            order: this.order, domain_orders: this.domainOrders,
            revisions,
          }),
        });
        if (response.status === 409) {
          this.conflict = true;
          this.error = 'Settings changed in another session. Your draft is kept. Load saved priority before trying again.';
          return;
        }
        if (!response.ok) throw new Error('save');
        const data = response.data;
        if (!this.alive) return;
        const previous = this.savedSources.find(item => item.source === 'metron_api');
        if (this.metronBase?.revision === previous?.revision) {
          this.metronBase = clone(data.find(item => item.source === 'metron_api'));
        }
        this.accept(data);
        window.dispatchEvent(new CustomEvent('metadata-priorities-updated', {
          detail: {previousRevisions: revisions, policies: data},
        }));
        this.message = 'Metadata priority saved.';
      } catch (_) {
        if (this.alive) this.error = 'Could not save metadata priority. Your draft is kept; check the connection and retry.';
      } finally { this.saving = false; this.flushHealthRefresh(); }
    },
    async reload() {
      if (this.busy) return;
      this.saving = true;
      try {
        const response = await this.request('/api/v1/metadata/sources');
        if (!response.ok) throw new Error('load');
        const data = response.data;
        if (!this.alive) return;
        this.accept(data); this.error = ''; this.conflict = false; this.message = '';
      } catch (_) {
        if (this.alive) this.error = 'Could not load saved priority. Your draft is kept; check the connection and retry.';
      } finally { this.saving = false; this.flushHealthRefresh(); }
    },
    status(item) {
      if (!item.capabilities.length && item.availability !== 'feature_disabled') return 'Not available in this build';
      return this.statusLabel(item.availability || item.account?.status || item.last_status || 'not_checked');
    },
    testOutcome(outcome) {
      if (outcome.status === 'timeout') {
        if (outcome.timeout_phase === 'connect') return 'Could not connect to Metron before the timeout';
        if (outcome.timeout_phase === 'read') return 'Connected to Metron, but the response timed out';
        if (outcome.timeout_phase === 'local') return 'The check ran out of time in Pullbox';
      }
      return this.statusLabel(outcome.status);
    },
    statusLabel(state) {
      return {
        ok: 'Ready', empty: 'Ready', disabled: 'Disabled', feature_disabled: 'Disabled by a deployment setting',
        not_implemented: 'Not available in this build', unconfigured: 'Not configured',
        invalid_configuration: 'Configuration needs attention', authentication_failed: 'Authentication required',
        rate_limited: 'Rate limited', timeout: 'Timed out', unavailable: 'Unavailable',
        incompatible_response: 'Unexpected provider response', unsupported: 'Not supported',
        not_checked: 'Not checked yet',
      }[state] || 'Needs attention';
    },
    dateLabel(value) { return value ? window._pb.formatFull(value) : ''; },
    holdMessage(item) {
      if (item.availability) return '';
      const account = item.account;
      if (item.source === 'metron_api' && account?.status === 'authentication_failed') {
        const pause = 'Metron rejected the saved token. Automatic requests are paused.';
        const wait = account.probe_until && new Date(account.probe_until) > new Date()
          ? ' If the check fails, wait until ' + this.dateLabel(account.probe_until) + ' before testing again.' : '';
        return pause + ' Check the token in Metron, then select Test token. If you enter a replacement, select Save token after it passes.' + wait;
      }
      if (account?.probe_until && new Date(account.probe_until) > new Date()) return 'A connection check is in progress.';
      if (account?.status === 'authentication_failed') return 'Automatic requests are paused. Check saved access, then test the connection to resume waiting work.';
      if (account?.retry_at && new Date(account.retry_at) > new Date()) return 'Requests can resume after ' + this.dateLabel(account.retry_at) + '. Other sources can still run.';
      return '';
    },
    retryState(row) {
      return {
        ready: 'Ready for the next scheduled run',
        waiting: 'Waiting until ' + this.dateLabel(row.retry_at),
        authentication_required: 'Check saved access, then test the connection',
        source_disabled: 'Enable and configure this source to resume',
      }[row.state] || 'Needs attention';
    },
    async toggleRetries(source, trigger) {
      this.retryController?.abort();
      this.retryController = null;
      if (this.retriesOpenFor(source)) {
        this.retryOpen = false;
        this.$nextTick(() => {
          if (this.retryOpen) return;
          const stillHasWork = this.sources.some(item => item.source === source && item.deferred_work > 0);
          const button = source === null || stillHasWork ? trigger : this.$refs.allRetriesToggle;
          button?.focus({preventScroll: true});
        });
        return;
      }
      this.retrySource = source; this.retryOpen = true;
      this.retryPage = {items: [], total: 0, offset: 0, limit: 10, has_more: false};
      await this.loadRetries(0);
    },
    async loadRetries(offset) {
      if (!this.retryOpen || this.retryLoading) return;
      const controller = new AbortController();
      this.retryController = controller; this.retryError = '';
      const query = new URLSearchParams({limit: '10', offset: String(offset)});
      if (this.retrySource) query.set('source', this.retrySource);
      try {
        const response = await this.request('/api/v1/metadata/retries?' + query, {}, controller);
        if (!response.ok) throw new Error('load');
        if (this.alive && this.retryController === controller) this.retryPage = response.data;
      } catch (_) {
        if (this.alive && this.retryController === controller) this.retryError = 'Could not load deferred work. Check the connection and retry.';
      } finally { if (this.retryController === controller) this.retryController = null; }
    },
    canTest(item) { return item.enabled && item.capabilities.length > 0 && !item.availability; },
    applyHealth(rows) {
      this.sources = rows.map(item => {
        const current = this.sources.find(row => row.source === item.source);
        return current && current.revision > item.revision ? current : item;
      });
    },
    async refreshHealth() {
      if (this.busy) { this.healthRefreshPending = true; return; }
      this.refreshing = true;
      try {
        const response = await this.request('/api/v1/metadata/sources');
        if (!response.ok) throw new Error('load');
        if (this.alive) this.applyHealth(response.data);
      } catch (_) {
        if (this.alive) this.healthMessage = 'Could not refresh source status. Reload Metadata settings to check the saved configuration.';
      } finally { this.refreshing = false; this.flushHealthRefresh(); }
    },
    async test(item) {
      if (this.busy || !this.canTest(item)) return;
      this.testing = item.source;
      this.healthMessage = 'Checking ' + this.labels[item.source] + '...';
      try {
        const response = await this.request('/api/v1/metadata/sources/' + item.source + '/test', {method: 'POST'});
        if (!response.ok) throw new Error('test');
        const data = response.data;
        if (!this.alive) return;
        if (!data.recorded) {
          this.healthMessage = 'Settings changed during this check. Test the saved configuration again.';
          return;
        }
        item.last_status = data.outcome.status;
        this.healthMessage = this.labels[item.source] + ': ' + this.testOutcome(data.outcome) + '.';
        const wait = metadataRetryDuration(data.outcome.retry_after_seconds);
        if (wait) this.healthMessage += ' Wait at least ' + wait + ' before retrying.';
      } catch (_) {
        if (this.alive) this.healthMessage = 'Could not check ' + this.labels[item.source] + '. Check the connection and retry.';
      } finally {
        this.testing = null;
        await this.refreshHealth();
        if (this.retryOpen && !this.retryLoading) await this.loadRetries(this.retryPage.offset);
        this.flushHealthRefresh();
      }
    },
  };
}
