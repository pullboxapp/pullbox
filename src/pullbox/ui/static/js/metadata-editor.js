function genrePicker(names) {
  const labels = [...new Set(Object.values(names))];
  const canonical = name => Object.hasOwn(names, name.toLowerCase()) ? names[name.toLowerCase()] : name;
  return {
    genreList(field) {
      const value = this.drafts[field.key]?.value || "";
      return [...new Set(value.split("\n").filter(Boolean).map(canonical))];
    },
    genreOptions(field, query = "") {
      const selected = new Set(this.genreList(field).map(label => label.toLowerCase()));
      const raw = query.trim();
      const term = canonical(raw).toLowerCase();
      const items = labels.filter(label => label.toLowerCase().includes(term))
        .map(label => ({value: label, label, disabled: selected.has(label.toLowerCase())}));
      if (!term) items.unshift({value: "", label: "Add genre", disabled: true});
      else if (!Object.hasOwn(names, term) && !selected.has(term) && !raw.includes(",") && raw.length <= 255)
        items.push({value: raw, label: "Add " + raw, disabled: false});
      return items;
    },
    changeGenre(field, label, remove = false) {
      if (this.busy || this.locked(field) || field.read_only) return;
      const items = this.genreList(field);
      this.drafts[field.key].value = (remove ? items.filter(item => item !== label) : [...items, label]).join("\n");
      this.directEdit(field);
    },
  };
}

/* Shared editor interactions. Each editor owns its draft payload and save workflow. */
function metadataEditorControls(endpoint, entity) {
  return {
    open: false, screen: "editor", busy: false, error: "", drafts: {},
    compared: [], expandedField: null, canFetch: false,
    loadingSources: false, sourceGeneration: 0, sourceMessage: "", locgCursor: null,
    confirmingDiscard: false, discardTrigger: null, trigger: null,
    generation: 0, disposed: false,
    async request(url, body, method = "POST") {
      const response = await fetch(url, body === undefined ? { cache: "no-store" } : {
        method, headers: { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() },
        body: JSON.stringify(body),
      });
      if (!response.ok) {
        const data = await _readJsonBody(response);
        throw Object.assign(new Error(_extractApiErrorMessage(response, data, "Could not check " + entity + " metadata. Try again.")), { status: response.status });
      }
      return response.json();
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
    close() {
      if (this.saving) return;
      if (this.confirmingDiscard) return this.keepEditing();
      if (this.hasUnsavedChanges()) {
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
      this.resetDraft();
      this.dismiss();
    },
    dismissEditor() {
      this.open = false;
      this.screen = "editor";
      this.sourceGeneration++; this.locgCursor = null; this.loadingSources = false; this.expandedField = null;
      this.generation += 1;
      if (this.trigger && this.trigger.isConnected) this.trigger.focus({ preventScroll: true });
    },
    async loadSources(remote = false, refreshLocg = false) {
      if (remote && (this.loadingSources || !this.canFetch)) return;
      const generation = ++this.sourceGeneration;
      let cursor = remote ? this.locgCursor : null;
      this.locgCursor = null;
      this.loadingSources = true; this.sourceMessage = "";
      if (!remote) { this.compared = []; this.canFetch = false; }
      try {
        // Bound the work per click. Only the initial comparison contacts other providers.
        const pageLimit = 8;
        for (let page = 0; page < pageLimit; page++) {
          const body = cursor ? {locg_cursor: cursor} : refreshLocg ? {locg_refresh: true} : remote ? {} : undefined;
          const result = await this.request(endpoint + "/sources", body);
          if (this.disposed || generation !== this.sourceGeneration) return;
          if (cursor || refreshLocg) {
            this.compared = this.compared.filter(row => row.source !== "locg").concat(result.sources);
          } else {
            this.compared = remote ? this.compared.filter(row => row.source.endsWith("_local")).concat(result.sources) : result.sources;
            this.canFetch = result.can_fetch;
          }
          if (!remote) {
            if (!this.canFetch) this.sourceMessage = "No enabled API is available for a verified " + entity + " link.";
            return;
          }
          const locg = result.sources.find(row => row.source === "locg");
          cursor = locg?.locg_cursor;
          if (!cursor) {
            this.sourceMessage = locg && locg.status !== "ok" ? "" : "Provider comparison finished.";
            return;
          }
          if (this.screen !== "editor" || this.confirmingDiscard || this.busy) break;
          this.sourceMessage = "Checking the next LOCG catalog page…";
        }
        this.locgCursor = cursor;
        this.sourceMessage = "More catalog pages are available. Continue the LOCG lookup to check the next group.";
      } catch (error) {
        if (!this.disposed && generation === this.sourceGeneration) this.sourceMessage = error.message;
      } finally {
        if (!this.disposed && generation === this.sourceGeneration) this.loadingSources = false;
      }
    },
    providerChoices(name) {
      return this.compared.map(row => ({
        key: row.source, label: row.field_labels?.[name] || row.label, value: row.values[name],
        rows: row.structured?.[name],
        selection: row.proofs?.[name] ? {
          source: row.source, proof: row.proofs[name], resource_ids: row.resource_ids?.[name],
        } : null,
      }))
        .filter(option => option.value != null && option.value !== "");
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
      if (this.busy || this.locked(field) || field.read_only) return;
      const draft = this.drafts[field.key];
      draft.value = field.input_type === "titles" ? (option.titles || []).map(row => this.titleRow(row)) : option.value;
      if (field.input_type === "titles") this.showTitles(true);
      this.directEdit(field);
      if (option.library) draft.source = "library";
      // A user can correct the saved source without changing the displayed text.
      if (option.selection) {
        draft.selection = option.selection;
        draft.selectionLabel = option.label;
        draft.source = "custom";
      }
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
    toggleProtection(field) {
      const draft = this.drafts[field.key];
      const next = !this.locked(field, draft);
      draft.protection = next === field.overridden ? null : next;
      if (next && this.expandedField === field.key) this.expandedField = null;
      if (!next) draft.lockConflict = false;
      this.invalidate?.();
    },
    directEdit(field, badNumber = false) {
      if (this.busy || this.locked(field) || field.read_only) return;
      const draft = this.drafts[field.key];
      const titles = rows => rows.map(row => [row.name ?? "", row.language ?? "en"]);
      const isTitles = field.input_type === "titles";
      const empty = isTitles ? !draft.value.length : draft.value == null || draft.value === "";
      const changed = badNumber || (isTitles
        ? !(empty && !field.title_draft?.length) && JSON.stringify(titles(draft.value)) !== JSON.stringify(titles(field.title_draft?.length ? field.title_draft : [{}]))
        : String(draft.value ?? "") !== String(field.current ?? ""));
      draft.badNumber = badNumber;
      draft.selection = null;
      draft.selectionLabel = null;
      draft.source = !changed ? "unchanged" : empty && field.can_clear && !badNumber ? "clear" : "custom";
      this.invalidate?.();
    },
    valueOptions(field) {
      if (field.input_type === "publication" && field.inherited && !this.locked(field)) {
        return [{value: "", label: "Series: " + field.inherited}, ...field.options];
      }
      return [{ value: "", label: field.can_clear && field.current ? "No value" : "Choose a value", disabled: !field.can_clear }].concat(field.options);
    },
    undoValue(field) {
      const draft = this.drafts[field.key];
      if (this.busy || draft.source === "unchanged") return;
      this.drafts[field.key] = { ...this.initialDraft(field), protection: draft.protection };
      this.invalidate?.();
    },
    changeLabel(count) {
      if (!count) return "Edit a field to begin";
      return count === 1 ? "1 unsaved change" : count + " unsaved changes";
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
