/* Reviewed series corrections; comic metadata is deliberately outside this workflow. */
function seriesMetadataEditor(seriesId) {
  const endpoint = "/api/v1/series/" + seriesId + "/metadata-editor";
  let languages;
  return {
    open: false, screen: "editor", busy: false, checkingJob: true, error: "", preview: null, drafts: {},
    compared: [], fileChoices: {}, expandedField: null, canFetch: false,
    loadingSources: false, sourceGeneration: 0, sourceMessage: "",
    mode: "library_and_sidecars", reviewedInputs: null, applyVolume: false,
    openingLibrary: null, openingDestination: null, needsLatest: false, offerReload: false, confirmVolume: false,
    unconfirmed: null, savedValues: null, nextTitleRow: 0, titlesOpen: false,
    confirmingDiscard: false, discardTrigger: null, writePending: false,
    job: null, jobTargets: [], jobWarnings: [], retryable: false, editorLoadPending: false,
    trigger: null, timer: null, generation: 0, jobGeneration: 0, disposed: false,
    init() {
      this.loadJob().finally(() => { this.checkingJob = false; });
      this.$watch("busy", busy => {
        if (busy || !this.editorLoadPending) return;
        this.editorLoadPending = false;
        if (!this.disposed && this.open && this.screen === "editor" && !this.preview) this.loadPreview({ reset: true });
      });
    },
    destroy() { this.disposed = true; this.generation += 1; this.jobGeneration += 1; clearTimeout(this.timer); },
    async request(url, body) {
      const response = await fetch(url, body === undefined ? { cache: "no-store" } : {
        method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() },
        body: JSON.stringify(body),
      });
      if (!response.ok) {
        const data = await _readJsonBody(response);
        throw Object.assign(new Error(_extractApiErrorMessage(response, data, "Could not check series metadata. Try again.")), { status: response.status });
      }
      return response.json();
    },
    async show() {
      this.trigger = document.activeElement;
      this.open = true;
      await this.showEditor();
    },
    navigate(screen) {
      this.screen = screen;
      this.expandedField = null;
      this.$nextTick(() => {
        if (!this.open) return;
        this.$refs.dialog.querySelector(".modal-body").scrollTop = 0;
        this.$refs.dialog.focus({ preventScroll: true });
      });
    },
    async showEditor() {
      this.titlesOpen = false;
      this.navigate("editor");
      this.loadSources();
      if (!this.preview) {
        if (this.busy) this.editorLoadPending = true;
        else await this.loadPreview({ reset: true });
      }
    },
    close() {
      if (this.confirmingDiscard) return this.keepEditing();
      if (!this.writePending && !this.unconfirmed && Object.keys(this.inputs().edits).length) {
        // A preview already in flight must not proceed to a write behind the prompt.
        this.generation++;
        this.discardTrigger = document.activeElement;
        this.expandedField = null;
        this.confirmingDiscard = true;
        this.$nextTick(() => this.$refs.keepEditing.focus());
        return;
      }
      this.dismiss();
    },
    keepEditing() {
      this.confirmingDiscard = false;
      const trigger = this.discardTrigger;
      this.discardTrigger = null;
      if (this.screen !== "editor") return this.showEditor();
      this.$nextTick(() => {
        const dialog = this.$refs.dialog;
        (dialog.contains(trigger) && trigger.getClientRects().length ? trigger : dialog).focus({ preventScroll: true });
      });
    },
    discardChanges() {
      if (!this.confirmingDiscard) return;
      this.confirmingDiscard = false; this.discardTrigger = null;
      this.preview = null; this.drafts = {}; this.fileChoices = {};
      this.reviewedInputs = null; this.applyVolume = false;
      this.needsLatest = false; this.offerReload = false; this.error = "";
      this.dismiss();
    },
    dismiss() {
      this.open = false;
      this.screen = "editor";
      this.sourceGeneration++; this.loadingSources = false; this.expandedField = null;
      this.confirmVolume = false;
      this.generation += 1;
      if (this.trigger && this.trigger.isConnected) this.trigger.focus({ preventScroll: true });
    },
    volumeSelected() {
      const field = this.preview?.editor_fields.find(field => field.key === "series.series_type");
      const draft = field && this.drafts[field.key];
      if (!draft || this.editSource(field) === "reset") return false;
      const value = draft.source === "custom" ? draft.value : draft.source === "unchanged" ? field.current : field.sources.find(source => source.token === draft.source)?.value;
      return value === "volume";
    },
    invalidate() {
      this.reviewedInputs = null;
      this.confirmVolume = false;
      if (!this.volumeSelected()) this.applyVolume = false;
    },
    async changeDestination() {
      this.invalidate();
      if (this.mode !== "library_only" && this.preview?.mode === "library_only" && !this.needsLatest) {
        await this.loadPreview({ reset: true, keepDraft: true, switching: true });
      }
    },
    titleRow(title = {}) { return { key: ++this.nextTitleRow, name: title.name || "", language: title.language || "en" }; },
    titleLanguages(current) {
      if (!languages) {
        // ISO 639-1 codes keep the existing two-letter file and API representation.
        const codes = `aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs
          ca ce ch co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy
          ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja jv
          ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv
          mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or os
          pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr ss st su sv sw
          ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi vo wa wo xh yi yo za zh zu`;
        const names = new Intl.DisplayNames(["en"], { type: "language" });
        languages = codes.split(/\s+/).map(value => ({ value, label: names.of(value) }))
          .sort((a, b) => a.label.localeCompare(b.label, "en"));
      }
      // Preserve unrecognized codes restored from a saved snapshot.
      return languages.some(item => item.value === current) ? languages :
        [{ value: current, label: current.toUpperCase() }, ...languages];
    },
    titleLabel(field) {
      const count = this.drafts[field.key].value.filter(row => row.name.trim()).length;
      return count ? field.label + " (" + count + ")" : field.label;
    },
    showTitles(open) {
      this.titlesOpen = open;
      if (open) this.$nextTick(() => this.$refs.titlesSection?.closest("fieldset").scrollIntoView({ block: "nearest" }));
    },
    addTitle(field) {
      const rows = this.drafts[field.key].value;
      rows.push(this.titleRow());
      this.directEdit(field);
      this.$nextTick(() => this.$refs.titlesSection?.querySelector("tr:last-child [data-publication-title]")?.focus());
    },
    moveTitle(field, index, step) {
      const rows = this.drafts[field.key].value;
      const next = index + step;
      if (this.busy || this.locked(field) || next < 0 || next >= rows.length) return;
      rows.splice(next, 0, rows.splice(index, 1)[0]); this.directEdit(field);
    },
    fields() {
      const fields = (this.preview?.editor_fields || []).filter(field => field.editable);
      return fields.sort((a, b) => Number(a.input_type === "titles") - Number(b.input_type === "titles"));
    },
    async loadSources(remote = false) {
      if (remote && (this.loadingSources || !this.canFetch)) return;
      const generation = ++this.sourceGeneration;
      this.loadingSources = true; this.sourceMessage = "";
      if (!remote) { this.compared = []; this.canFetch = false; }
      try {
        const result = await this.request(endpoint + "/sources", remote ? {} : undefined);
        if (this.disposed || generation !== this.sourceGeneration) return;
        this.compared = remote ? this.compared.filter(row => row.source.endsWith("_local")).concat(result.sources) : result.sources;
        this.canFetch = result.can_fetch;
        this.sourceMessage = remote ? "Provider comparison finished." :
          !result.can_fetch ? "No enabled API is available for a verified series link." : "";
      } catch (error) {
        if (!this.disposed && generation === this.sourceGeneration) this.sourceMessage = error.message;
      } finally {
        if (!this.disposed && generation === this.sourceGeneration) this.loadingSources = false;
      }
    },
    choices(field) {
      const name = field.key.slice(7), files = this.fileChoices[field.key] || [];
      const choices = this.compared.map(row => ({ key: row.source, label: row.label, value: row.values[name] }));
      for (const file of files) choices.push({ key: file.token, label: files.length > 1 ? file.label : "series.json", value: file.value, titles: file.titles });
      if (files.some(file => file.value !== field.current) && this.mode !== "library_only") {
        choices.push({ key: "library", label: "Library", value: field.current, titles: field.title_draft, library: true });
      }
      return choices.filter(option => option.value != null && option.value !== "");
    },
    toggleSources(field, last = false) {
      this.expandedField = this.expandedField === field.key ? null : field.key;
      if (!this.expandedField) return;
      this.$nextTick(() => {
        if (this.expandedField !== field.key) return;
        this.positionSources();
        const menu = document.getElementById("source-choices-" + field.key);
        const items = menu.querySelectorAll("button:enabled");
        items[last ? items.length - 1 : 0]?.focus({ preventScroll: true });
      });
    },
    positionSources() {
      if (!this.expandedField) return;
      const trigger = document.getElementById("compare-" + this.expandedField);
      const panel = document.getElementById("source-choices-" + this.expandedField);
      if (!trigger || !panel) return;
      const anchor = trigger.getBoundingClientRect(), row = trigger.parentElement.getBoundingClientRect();
      const bounds = trigger.closest(".modal-body").getBoundingClientRect();
      if (anchor.bottom <= bounds.top || anchor.top >= bounds.bottom) { this.expandedField = null; return; }
      const gap = 4, gutter = 8;
      const below = window.innerHeight - anchor.bottom - gap - gutter, above = anchor.top - gap - gutter;
      const up = below < Math.min(panel.scrollHeight, 320) && above > below;
      Object.assign(panel.style, {
        left: row.left + "px", width: (anchor.right - row.left) + "px",
        top: up ? "auto" : (anchor.bottom + gap) + "px",
        bottom: up ? (window.innerHeight - anchor.top + gap) + "px" : "auto",
        maxHeight: Math.min(320, Math.max(0, up ? above : below)) + "px",
      });
    },
    navigateSources(event) {
      const items = Array.from(event.currentTarget.querySelectorAll("button:enabled"));
      if (!items.length) return;
      const index = items.indexOf(document.activeElement);
      const next = { Home: 0, End: items.length - 1, ArrowDown: (index + 1) % items.length,
        ArrowUp: (index - 1 + items.length) % items.length }[event.key];
      if (next !== undefined) { event.preventDefault(); items[next].focus(); }
      if (event.key === "Tab") {
        document.getElementById("compare-" + this.expandedField)?.focus({ preventScroll: true });
        this.expandedField = null;
      }
    },
    choose(field, option) {
      if (this.busy || this.locked(field)) return;
      const draft = this.drafts[field.key];
      draft.value = field.input_type === "titles" ? (option.titles || []).map(row => this.titleRow(row)) : option.value;
      if (field.input_type === "titles") this.showTitles(true);
      this.directEdit(field);
      if (option.library) draft.source = "library";
      this.expandedField = null;
      this.$nextTick(() => document.getElementById("compare-" + field.key)?.focus());
    },
    initialDraft(field) {
      const value = field.input_type === "titles"
        ? (field.title_draft?.length ? field.title_draft : [{}]).map(row => this.titleRow(row)) : field.current;
      return { protection: null, source: "unchanged", value };
    },
    locked(field, draft = this.drafts[field.key]) {
      return draft?.protection ?? field.overridden;
    },
    editSource(field, draft = this.drafts[field.key]) {
      if (!draft) return "unchanged";
      if (draft.source !== "unchanged") return draft.source;
      const locked = this.locked(field, draft);
      return locked === field.overridden ? "unchanged" : !locked ? "reset" : field.current ? "library" : "clear";
    },
    toggleProtection(field) {
      const draft = this.drafts[field.key];
      const next = !this.locked(field, draft);
      draft.protection = next === field.overridden ? null : next;
      if (next && this.expandedField === field.key) this.expandedField = null;
      if (!next) draft.lockConflict = false;
      this.invalidate();
    },
    directEdit(field, badNumber = false) {
      if (this.busy || this.locked(field)) return;
      const draft = this.drafts[field.key];
      const titles = rows => rows.map(row => [row.name ?? "", row.language ?? "en"]);
      const isTitles = field.input_type === "titles";
      const empty = isTitles ? !draft.value.length : draft.value == null || draft.value === "";
      const changed = badNumber || (isTitles
        ? !(empty && !field.title_draft?.length) && JSON.stringify(titles(draft.value)) !== JSON.stringify(titles(field.title_draft?.length ? field.title_draft : [{}]))
        : String(draft.value ?? "") !== String(field.current ?? ""));
      draft.badNumber = badNumber;
      draft.source = !changed ? "unchanged" : empty && field.can_clear && !badNumber ? "clear" : "custom";
      this.invalidate();
    },
    valueOptions(field) {
      return [{ value: "", label: field.can_clear && field.current ? "No value" : "Choose a value", disabled: !field.can_clear }].concat(field.options);
    },
    undoValue(field) {
      const draft = this.drafts[field.key];
      if (this.busy || draft.source === "unchanged") return;
      this.drafts[field.key] = { ...this.initialDraft(field), protection: draft.protection };
      this.invalidate();
    },
    inputs() {
      const edits = {};
      (this.preview ? this.preview.editor_fields : []).filter(field => field.editable).forEach(field => {
        const draft = this.drafts[field.key];
        const source = this.editSource(field, draft);
        if (source === "unchanged") return;
        let edit;
        if (source === "custom") {
          let value = draft.value;
          if (field.input_type === "titles") value = value.map(row => ({ name: row.name.trim(), language: row.language.trim().toLowerCase() }));
          if (field.input_type === "number" && String(value).trim() && Number.isSafeInteger(Number(value))) value = Number(value);
          edit = { action: "set", value: value };
        } else if (["library", "clear", "reset"].includes(source)) edit = { action: source };
        else edit = { action: "sidecar", source };
        if (source !== "reset" && !this.locked(field, draft)) edit.protect_from_refresh = false;
        edits[field.key.slice(7)] = edit;
      });
      if (this.applyVolume && this.volumeSelected() && !edits.series_type) {
        const type = this.fields().find(field => field.key === "series.series_type");
        edits.series_type = this.locked(type) ? { action: "library" } : { action: "library", protect_from_refresh: false };
      }
      return { mode: this.mode, edits: edits, ...(this.applyVolume && this.volumeSelected() ? { apply_volume_to_issues: true } : {}) };
    },
    saveStatus() {
      const count = Object.keys(this.inputs().edits).length;
      if (!count) return "Edit a field to begin";
      const conflict = this.fields().find(field => this.drafts[field.key]?.lockConflict);
      if (conflict) return "Unlock " + conflict.label + " or undo its value change; the field was locked elsewhere.";
      if (this.confirmVolume) return "Issues to change to Volume: " + this.preview.volume_issue_count + ".";
      return count === 1 ? "1 unsaved change" : count + " unsaved changes";
    },
    canSave() {
      return this.screen === "editor" && !this.confirmingDiscard && !this.busy && !this.checkingJob && !this.unconfirmed && !this.jobBlocksSave() && !this.needsLatest &&
        !Object.values(this.drafts).some(draft => draft.lockConflict) && Object.keys(this.inputs().edits).length > 0;
    },
    async save() {
      if (!this.canSave()) return;
      if (this.confirmVolume && this.canWrite()) return this.write();
      if (!await this.loadPreview() || !this.open || !this.canWrite()) return;
      if (this.inputs().apply_volume_to_issues) {
        if (!Number.isSafeInteger(this.preview.volume_issue_count) || this.preview.volume_issue_count < 0) {
          this.error = "Pullbox could not verify the number of eligible issues. Nothing was saved.";
          return;
        }
        this.confirmVolume = true;
        this.$nextTick(() => this.$refs.confirmation.focus());
      } else await this.write();
    },
    canWrite() {
      return this.screen === "editor" && !this.confirmingDiscard && !this.busy && !this.checkingJob && !this.unconfirmed && !this.jobBlocksSave() && this.preview && this.preview.ready && this.preview.editor_changed &&
        this.reviewedInputs === JSON.stringify(this.inputs());
    },
    async loadPreview({ reset = false, keepDraft = false, switching = false } = {}) {
      if (this.busy || this.checkingJob || (!reset && this.jobBlocksSave())) return;
      const generation = ++this.generation;
      this.busy = true; this.error = ""; this.invalidate();
      const body = reset ? { mode: this.mode, edits: {} } : this.inputs();
      const signature = JSON.stringify(body);
      const titles = body.edits.publication_titles;
      if (titles?.action === "set" && (!titles.value.length || titles.value.some(row => !row.name || !/^[a-z]{2}$/.test(row.language)))) {
        this.titlesOpen = true;
        this.error = "Enter a title and choose a language for each row, or remove all rows to clear the titles.";
        this.busy = false;
        this.$nextTick(() => Array.from(this.$refs.dialog.querySelectorAll("[data-publication-title]:enabled"))
          .find(input => !input.value.trim())?.focus());
        return;
      }
      const invalid = this.fields().find(field => body.edits[field.key.slice(7)]?.action === "set" &&
        (this.drafts[field.key]?.badNumber || (!field.can_clear && !String(this.drafts[field.key].value ?? "").trim())));
      if (invalid) {
        this.error = this.drafts[invalid.key].badNumber ? "Enter a valid number for " + invalid.label + "." : invalid.label + " cannot be cleared.";
        this.busy = false; return;
      }
      const missingChoice = (this.preview ? this.preview.editor_fields : []).find(field => {
        const edit = body.edits[field.key.slice(7)];
        return field.options.length && edit && edit.action === "set" && !field.options.some(option => option.value === edit.value);
      });
      if (missingChoice) {
        this.error = "Choose a value for " + missingChoice.label + ".";
        this.busy = false;
        return;
      }
      try {
        const readFiles = body.mode === "library_only" && (reset || !this.preview);
        const data = await this.request(endpoint + "/preview" + (readFiles ? "?include_file_sources=true" : ""), body);
        if (this.disposed || generation !== this.generation) return;
        const initialize = reset || !this.preview;
        if (!data.library_key || (body.mode !== "library_only" && !data.destination_key)) {
          this.error = "The editor could not verify the latest metadata. Reload the page before saving.";
          return false;
        }
        const destinationChanged = body.mode !== "library_only" && data.destination_key !== this.openingDestination &&
          !(switching && this.openingDestination === null);
        if ((!initialize || switching) && (data.library_key !== this.openingLibrary || destinationChanged)) {
          const fields = data.editor_fields.filter(field => {
            const previous = this.preview.editor_fields.find(old => old.key === field.key);
            return !previous || previous.current !== field.current || previous.overridden !== field.overridden;
          }).map(field => field.label);
          const changes = [];
          if (data.library_key !== this.openingLibrary) changes.push(fields.length ? fields.join(", ") : "library metadata");
          if (destinationChanged) changes.push("series.json write locations or file data");
          this.error = "Changed since you opened the editor: " + changes.join("; ") + ". Nothing was saved. Review the latest values before saving.";
          this.needsLatest = true;
          return false;
        }
        const previousFields = this.preview?.editor_fields || [];
        if (readFiles || body.mode !== "library_only") {
          this.fileChoices = Object.fromEntries(data.editor_fields.map(field =>
            [field.key, field.sources.filter(row => row.token !== "library")]));
        }
        this.preview = data;
        if (initialize) {
          const previous = keepDraft ? this.drafts : {};
          this.openingLibrary = data.library_key;
          this.openingDestination = data.destination_key;
          this.needsLatest = false;
          this.offerReload = false;
          this.drafts = {};
          if (!keepDraft) this.applyVolume = false;
          data.editor_fields.filter(field => field.editable).forEach(field => {
            const draft = previous[field.key];
            const prior = previousFields.find(old => old.key === field.key);
            const source = draft && prior ? this.editSource(prior, draft) : "unchanged";
            if (source === "unchanged" || source === "reset") {
              this.drafts[field.key] = this.initialDraft(field);
              if (source === "reset" && field.overridden) this.drafts[field.key].protection = false;
            } else if (source === "library" && field.current !== prior.current) {
              this.drafts[field.key] = { ...draft, source: "custom" };
            } else if (source === "clear" && field.current !== prior.current) {
              this.drafts[field.key] = { ...draft, source: "clear" };
            } else this.drafts[field.key] = draft;
            if (draft && prior && draft.source !== "unchanged" && !prior.overridden && field.overridden && !this.locked(prior, draft)) {
              this.drafts[field.key].protection = null;
              this.drafts[field.key].lockConflict = true;
            } else if (!field.overridden) this.drafts[field.key].lockConflict = false;
          });
        }
        if (JSON.stringify(this.inputs()) !== signature) return false;
        if (Object.keys(body.edits).length && !data.ready) {
          this.error = "There are no changes to save. Review the current field values.";
          return false;
        }
        this.reviewedInputs = signature;
        return true;
      } catch (error) {
        if (!this.disposed && generation === this.generation) {
          this.error = error.message;
          if (error.status === 409 && this.preview && !reset) this.offerReload = true;
        }
      }
      finally { if (!this.disposed) this.busy = false; }
    },
    active() { return !!this.job && ["QUEUED", "RUNNING", "PAUSING", "CANCELLING"].includes(this.job.state); },
    jobBlocksSave() { return this.active() || ["PAUSED", "ROLLING_BACK"].includes(this.job?.state); },
    async refreshSeries() {
      const target = document.querySelector('[data-testid="series-detail-hero"]');
      try {
        if (target) await htmx.ajax("GET", "/series/" + seriesId, {
          target: target, select: '[data-testid="series-detail-hero"]', swap: "morph:outerHTML",
        });
      } catch (_) {
        if (!this.disposed) this.error = "Library changes are saved, but the page could not refresh. Reload to see the latest values.";
      }
      if (!this.disposed) window.dispatchEvent(new CustomEvent("series-metadata-editor-saved"));
    },
    async loadJob() {
      clearTimeout(this.timer);
      const generation = this.jobGeneration;
      const wasActive = this.active();
      try {
        const data = await this.request(endpoint + "/job");
        if (this.disposed || generation !== this.jobGeneration) return;
        this.job = data.job;
        this.jobWarnings = data.warnings || [];
        this.jobTargets = data.targets || []; this.retryable = !!data.retryable;
        if (wasActive && this.job && !this.active()) await this.refreshSeries();
      } catch (error) { if (!this.disposed && generation === this.jobGeneration) this.error = error.message; }
      if (!this.disposed && generation === this.jobGeneration && this.active()) this.timer = setTimeout(() => this.loadJob(), 1000);
    },
    async write() {
      if (!this.canWrite()) return;
      this.busy = true; this.error = "";
      const approval = Object.assign({}, this.inputs(), { review_key: this.preview.review_key });
      const reviewed = this.preview.editor_fields.filter(field => field.selected)
        .map(({ key, label, proposed }) => ({ key, label, proposed }));
      this.invalidate();
      let acknowledged = false;
      const generation = this.generation;
      this.writePending = true;
      try {
        const result = await this.request(endpoint + "/write", approval);
        if (this.disposed) return;
        if (!result || !result.job_id || result.library_saved !== true) throw new Error("Missing save confirmation.");
        acknowledged = true;
        this.jobGeneration += 1;
        this.job = { id: result.job_id, state: result.state, percent: 0, message: "Library changes are saved.", error: null };
        this.preview = null; this.drafts = {}; this.fileChoices = {};
        this.jobTargets = []; this.jobWarnings = []; this.retryable = false;
        if (this.open && generation === this.generation) this.navigate("results");
        else if (this.open) this.editorLoadPending = true;
        await this.refreshSeries();
        await this.loadJob();
      } catch (error) {
        if (this.disposed) return;
        if (!acknowledged && (!error.status || error.status >= 500 || error.status === 408)) {
          this.unconfirmed = reviewed;
          this.savedValues = null;
          this.error = "Pullbox could not confirm whether your changes were saved. Check the saved values before applying anything again.";
          if (this.open && generation === this.generation) this.screen = "unconfirmed";
        } else {
          this.error = error.message;
          if (error.status === 409) this.needsLatest = true;
        }
      }
      finally { if (!this.disposed) { this.writePending = false; this.busy = false; } }
    },
    async checkSavedValues() {
      if (this.busy || !this.unconfirmed) return;
      this.busy = true; this.error = ""; this.savedValues = null;
      try {
        const data = await this.request(endpoint + "/preview", { mode: "library_only", edits: {} });
        if (this.disposed) return;
        this.savedValues = this.unconfirmed.map(field => {
          const saved = data.editor_fields.find(candidate => candidate.key === field.key);
          if (!saved) throw new Error("Could not check all the selected fields. Check again when the library is available.");
          return { ...field, current: saved.current, overridden: saved.overridden };
        });
      } catch (error) { if (!this.disposed) this.error = error.message; }
      finally { if (!this.disposed) this.busy = false; }
    },
    async reviewAfterCheck() {
      if (this.busy || !this.savedValues) return;
      this.unconfirmed = null; this.savedValues = null;
      this.navigate("editor");
      await this.loadPreview({ reset: true, keepDraft: true });
    },
    async retry() {
      if (this.busy || !this.job || !this.retryable || this.active()) return;
      this.busy = true; this.error = "";
      try {
        const result = await this.request(endpoint + "/retry", { job_id: this.job.id });
        if (this.disposed) return;
        this.jobGeneration += 1;
        this.job = { id: result.job_id, state: result.state, percent: 0, message: "Library changes are saved. File updates are queued.", error: null };
        this.retryable = false;
        await this.loadJob();
      } catch (error) { if (!this.disposed) this.error = error.message; }
      finally { if (!this.disposed) this.busy = false; }
    },
    async cancel() {
      if (this.busy || !this.active() || this.job.state === "CANCELLING") return;
      this.busy = true; this.error = "";
      try { await this.request("/api/v1/utilities/jobs/" + this.job.id + "/cancel", {}); await this.loadJob(); }
      catch (error) { if (!this.disposed) this.error = error.message; }
      finally { if (!this.disposed) this.busy = false; }
    },
    blockedFolders() {
      return this.mode === "library_and_sidecars" && this.preview?.mode === this.mode
        ? this.preview.targets.filter(target => target.action === "blocked") : [];
    },
    folderWarningDetail(reason) {
      if (reason?.startsWith("This folder or series.json ")) return reason.slice("This folder ".length);
      return reason ? "will be left unchanged. " + reason : "will be left unchanged.";
    },
    targetNeedsAttention(target) {
      return ["skipped", "blocked", "failed", "rollback_failed", "cancelled"].includes(String(target.state || target.action || "").toLowerCase());
    },
    targetLabel(target) {
      const state = String(target.action || target.state || "").toLowerCase();
      return { create: "Create series.json", update: "Update series.json", unchanged: "Up to date", blocked: "Left unchanged",
        written: "Written", completed: "Written", failed: "Needs attention", pending: "Pending", queued: "Queued",
        running: "Writing", cancelled: "Cancelled", cancelling: "Cancelling", skipped: "Left unchanged" }[state] || state;
    },
    escape(event) {
      if (!this.open) return;
      if (this.confirmingDiscard) {
        event.preventDefault(); event.stopPropagation(); this.keepEditing(); return;
      }
      if (this.expandedField) {
        const key = this.expandedField;
        this.expandedField = null; event.preventDefault(); event.stopPropagation();
        document.getElementById("compare-" + key)?.focus(); return;
      }
      const dropdown = event.target.closest('[data-dropdown-select]');
      if (event.target.closest('[data-dropdown-select-panel]') || (dropdown && dropdown.querySelector('[aria-expanded="true"]'))) return;
      event.preventDefault(); event.stopPropagation(); this.close();
    },
    trapFocus(event) {
      if (!this.open || event.target.closest('[data-dropdown-select-panel]')) return;
      const dialog = this.confirmingDiscard ? this.$refs.discardDialog : this.$refs.dialog;
      const elements = Array.from(dialog.querySelectorAll('button:enabled, input:enabled, textarea:enabled, a[href], summary, [tabindex="0"]'))
        .filter(el => el.getClientRects().length > 0);
      const first = elements[0], last = elements[elements.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog)) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || document.activeElement === this.$refs.dialog)) { event.preventDefault(); first.focus(); }
    },
  };
}
