function storyArcReviewPage(url) {
  return {
    expanded: false, loaded: false, busy: false, failed: false, records: [],
    cursors: [0], nextPage: null, retryPage: [0],
    toggleReview() {
      this.expanded = !this.expanded;
      if (this.expanded && !this.loaded) this.readPage([0]);
    },
    async readPage(cursors) {
      if (this.busy) return;
      this.busy = true;
      this.failed = false;
      this.retryPage = cursors;
      try {
        const response = await fetch(url + '?after=' + cursors.at(-1), {cache: 'no-store'});
        if (!response.ok) throw new Error();
        const page = await response.json();
        this.records = page.items;
        this.nextPage = page.next_after;
        this.cursors = cursors;
        this.loaded = true;
      } catch {
        this.failed = true;
      } finally {
        this.busy = false;
      }
    },
  };
}

function storyArcReviewDialog() {
  return {
    feedback: detailNotice(),
    destroy() { this.feedback.clear(); },
    refreshing: false,
    async refreshDetails(id) {
      if (this.refreshing || this.phase) return;
      this.feedback.clear();
      this.refreshing = true;
      this.notice = "Refreshing Story Arc metadata...";
      try {
        const response = await fetch("/story-arcs/" + id + "/metadata-editor/refresh", {
          method: "POST", headers: {"X-CSRF-Token": readCsrfTokenFromBody()},
        });
        const result = await response.json();
        if (!response.ok) {
          this.notice = _extractApiErrorMessage(response, result, "Could not refresh Story Arc metadata.");
          return;
        }
        const target = new URL(window.location.href);
        target.searchParams.set("notice", "metadata-saved");
        window.location.assign(target.href);
      } catch {
        this.notice = "Could not confirm the refresh. Reload this page to check your metadata.";
      } finally { this.refreshing = false; }
    },
    phase: '', notice: '', xhr: null, opener: null, picking: false, unlinking: false,
    start(event) {
      if (event.detail.target !== this.$refs.content) return;
      if (this.phase === 'saving') { event.preventDefault(); return; }
      this.xhr = event.detail.xhr;
      this.picking = event.detail.elt.hasAttribute('data-arc-link-picker');
      this.unlinking = event.detail.elt.hasAttribute('data-arc-unlink');
      this.phase = event.detail.requestConfig.verb === 'post' ? 'saving' : 'loading';
      if (!this.$refs.dialog.open) {
        this.feedback.clear();
        this.notice = '';
        this.opener = event.detail.elt;
        this.$refs.dialog.showModal();
      }
      this.$refs.title.focus({preventScroll: true});
    },
    finish(event) {
      if (event.detail.xhr !== this.xhr) return;
      this.xhr = null;
      this.phase = event.detail.successful ? 'ready' : 'failed';
    },
    close() {
      if (this.phase === 'saving') return;
      const pending = this.xhr;
      this.xhr = null;
      pending?.abort();
      this.$refs.dialog.close();
      this.$refs.content.replaceChildren();
      this.phase = '';
      this.opener?.focus({preventScroll: true});
    },
    linked() {
      if (this.phase !== 'saving') return;
      this.xhr = null;
      this.phase = '';
      this.close();
      this.feedback.show('Provider linked.');
      this.$refs.heading.focus({preventScroll: true});
    },
  };
}

function storyArcMetadataEditor(id) {
  const endpoint = "/story-arcs/" + id + "/metadata-editor";
  const definitions = [
    {key: "title", label: "Title", input_type: "text", max_length: 500},
    {key: "publisher", label: "Publisher", input_type: "text", max_length: 255},
    {key: "description", label: "Description", input_type: "textarea", max_length: 200000},
  ];
  return {
    ...metadataEditorControls(endpoint, "Story Arc"),
    original: null, saving: false, stale: false,
    destroy() { this.disposed = true; this.generation++; this.sourceGeneration++; },
    resetDraft() {
      this.original = null; this.drafts = {}; this.stale = false; this.error = "";
    },
    dismiss() { this.dismissEditor(); },
    fields() {
      if (!this.original) return [];
      return definitions.map(field => {
        const managed = field.key === "title" && this.original.title_locked;
        return {
          ...field, options: [], editable: true, can_clear: field.key !== "title",
          current: this.original[field.key] ?? "",
          current_source_label: this.original.source_labels[field.key],
          overridden: this.original.protected_fields.includes(field.key),
          read_only: managed,
          reason: managed ? "The title is used by managed arc copies or links and cannot be renamed here." : "",
        };
      });
    },
    choices(field) { return this.providerChoices(field.key); },
    changes() {
      return this.fields().filter(field => {
        const draft = this.drafts[field.key];
        return draft && (draft.source !== "unchanged" || this.locked(field) !== field.overridden);
      });
    },
    hasUnsavedChanges() { return this.changes().length > 0; },
    saveStatus() { return this.changeLabel(this.changes().length); },
    canSave() {
      return !this.busy && !this.stale && !this.confirmingDiscard && this.hasUnsavedChanges()
        && Boolean(this.drafts.title?.value.trim())
        && this.fields().every(field => this.drafts[field.key].value.length <= field.max_length);
    },
    async show() {
      const generation = ++this.generation;
      this.trigger = document.activeElement;
      this.resetDraft();
      this.open = true; this.busy = true;
      this.navigate("editor");
      try {
        const data = await this.request(endpoint);
        if (generation !== this.generation) return;
        this.original = data;
        this.drafts = Object.fromEntries(this.fields().map(field => [field.key, this.initialDraft(field)]));
        this.loadSources();
      } catch (error) {
        if (generation === this.generation) this.error = error.message;
      } finally { if (generation === this.generation) this.busy = false; }
    },
    async save() {
      if (!this.canSave()) return;
      const body = {expected_revision: this.original.revision, protection: {}};
      for (const field of this.changes()) {
        const draft = this.drafts[field.key];
        if (draft.source !== "unchanged") body[field.key] = draft.value;
        if (draft.selection) (body.selections ??= {})[field.key] = draft.selection;
        body.protection[field.key] = this.locked(field);
      }
      this.busy = true; this.saving = true; this.error = "";
      try {
        await this.request(endpoint, body, "PATCH");
        if (this.disposed) return;
        const target = new URL(window.location.href);
        target.searchParams.set("notice", "metadata-saved");
        window.history.replaceState(window.history.state, "", target);
        window.location.reload();
      } catch (error) {
        this.stale = error.status === 409 || !error.status;
        this.error = error.status ? error.message :
          "Could not confirm the save. Reopen the editor to check the saved values.";
        this.busy = false; this.saving = false;
      }
    },
  };
}

function storyArcDetail() {
  return {
    consumeArcNotice() {
      const url = new URL(window.location.href);
      if (!url.searchParams.has("notice")) return;
      url.searchParams.delete("notice");
      window.history.replaceState(window.history.state, "", url);
    },
    coverModalOpen: false, coverModalUrl: '', reordering: false, reorderError: '',
    deletePreview: null, deletePhase: '', deleteError: '', deleteUrl: '', deleteGeneration: 0,
    showPaths: false, pathItems: [], pathCursors: [0], pathNext: null, pathBusy: false, pathError: '', pathRetry: [0],
    selectedPaths: [], selectedMembers: [], selectedSeries: [], seriesFiles: [], allowShared: false, cleanupReview: null,
    get fileCount() { return this.selectedPaths.length + this.selectedMembers.length + this.seriesFiles.length; },
    get selectionCount() { return this.fileCount + this.selectedSeries.length; },
    focusChapterReview(button) {
      const focus = () => {
        if (button.isConnected && document.activeElement === document.body) button.focus();
      };
      if (!document.body.hasAttribute('data-shell-pending')) return focus();
      // The shell is hidden during startup; a native autofocus at that point is lost.
      const observer = new MutationObserver(() => {
        observer.disconnect();
        focus();
      });
      observer.observe(document.body, { attributes: true, attributeFilter: ['data-shell-pending'] });
    },
    reviewDelete(arcId) {
      if (this.$refs.deleteDialog.open) return;
      this.deleteUrl = '/story-arcs/' + Number(arcId) + '/delete';
      this.$refs.deleteDialog.showModal();
      this.$refs.deleteCancel.focus();
      this.loadDeletePreview();
    },
    closeDelete() {
      if (this.deletePhase === 'deleting') return;
      ++this.deleteGeneration;
      this.$refs.deleteDialog.close();
      this.$refs.deleteOpener?.focus({preventScroll: true});
    },
    async loadDeletePreview() {
      const generation = ++this.deleteGeneration;
      this.deletePreview = null;
      this.deleteError = '';
      this.deletePhase = 'loading';
      this.showPaths = false;
      this.selectedPaths = [];
      this.selectedMembers = [];
      this.selectedSeries = [];
      this.seriesFiles = [];
      this.allowShared = false;
      this.cleanupReview = null;
      this.pathBusy = false;
      this.pathItems = [];
      this.pathCursors = [0];
      this.pathNext = null;
      this.pathError = '';
      try {
        const response = await fetch(this.deleteUrl + '/preview', {cache: 'no-store'});
        if (!response.ok) throw new Error();
        const preview = await response.json();
        if (generation === this.deleteGeneration) this.deletePreview = preview;
      } catch {
        if (generation === this.deleteGeneration) this.deleteError = 'Could not load the deletion preview.';
      } finally {
        if (generation === this.deleteGeneration) this.deletePhase = '';
      }
    },
    async togglePaths() {
      this.showPaths = !this.showPaths;
      if (this.showPaths && !this.pathItems.length && !this.pathBusy) await this.loadPaths([0]);
    },
    async loadPaths(cursors) {
      if (this.pathBusy) return;
      const generation = this.deleteGeneration;
      this.pathBusy = true;
      this.pathRetry = cursors;
      this.pathError = '';
      try {
        const response = await fetch(this.deleteUrl + '/placements?after=' + cursors.at(-1), {cache: 'no-store'});
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (generation !== this.deleteGeneration) return;
        this.pathItems = data.items;
        this.pathNext = data.next_after;
        this.pathCursors = cursors;
      } catch {
        if (generation === this.deleteGeneration) this.pathError = 'Could not load the arc files.';
      } finally {
        if (generation === this.deleteGeneration) this.pathBusy = false;
      }
    },
    selectPath(id, selected) {
      this.cleanupReview = null;
      this.deleteError = '';
      this.allowShared = false;
      this.selectedPaths = selected ? [...this.selectedPaths, id] : this.selectedPaths.filter(x => x !== id);
    },
    selectMember(id, selected) {
      this.cleanupReview = null;
      this.deleteError = '';
      this.allowShared = false;
      this.selectedMembers = selected ? [...this.selectedMembers, id] : this.selectedMembers.filter(x => x !== id);
    },
    selectSeries(id, selected) {
      this.cleanupReview = null;
      this.deleteError = '';
      this.allowShared = false;
      this.selectedSeries = selected ? [...this.selectedSeries, id] : this.selectedSeries.filter(x => x !== id);
      if (!selected) this.seriesFiles = this.seriesFiles.filter(x => x.series !== id);
    },
    selectSeriesFile(series, file, selected) {
      this.cleanupReview = null;
      this.deleteError = '';
      this.allowShared = false;
      this.seriesFiles = this.seriesFiles.filter(x => x.file !== file);
      if (selected && this.selectedSeries.includes(series)) this.seriesFiles.push({series, file});
    },
    async recoverMember() {
      if (this.deletePhase || !this.deletePreview?.pending_member_cleanup) return;
      this.deletePhase = 'deleting';
      try {
        const response = await fetch(this.deleteUrl + '/recover/' + encodeURIComponent(this.deletePreview.pending_member_cleanup.operation), {
          method: 'POST', headers: {'X-CSRF-Token': readCsrfTokenFromBody()},
        });
        const result = await response.json();
        if (!response.ok || !result.job_id) throw new Error(typeof result.detail === 'string' ? result.detail : 'Refresh the cleanup preview and try again.');
        window.location.assign('/utilities?tab=queue');
      } catch (error) {
        this.deleteError = error.message;
      } finally {
        this.deletePhase = '';
      }
    },
    async confirmCleanup() {
      if (this.deletePhase || this.deleteError || !this.selectionCount || (this.cleanupReview?.shared_arcs?.length && !this.allowShared)) return;
      const confirm = !!this.cleanupReview;
      const generation = this.deleteGeneration;
      this.deletePhase = confirm ? 'deleting' : 'reviewing';
      try {
        const response = await fetch(this.deleteUrl + (confirm ? '/cleanup' : '/cleanup/preview'), {
          method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': readCsrfTokenFromBody()},
          body: JSON.stringify({ids: this.selectedPaths, member_ids: this.selectedMembers, ...(this.selectedSeries.length ? {series_ids: this.selectedSeries, series_file_ids: this.seriesFiles.map(x => x.file)} : {}), ...(confirm ? {token: this.cleanupReview.token, allow_shared: this.allowShared} : {})}),
        });
        const result = await response.json();
        if (generation !== this.deleteGeneration) return;
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Review the selected files again.');
        if (confirm && result.job_id) window.location.assign('/utilities?tab=queue');
        else if (!confirm && result.token) {
          for (const key of ['name', 'entries', 'issues', 'series', 'files', 'shared_issues', 'placements', 'managed_placements', 'referenced_placements']) {
            if (this.deletePreview[key] !== result.impact[key]) throw new Error('The arc changed. Refresh the preview before selecting files again.');
          }
          this.cleanupReview = result;
        }
        else throw new Error('Pullbox could not confirm the request. Refresh the preview.');
      } catch (error) {
        if (generation === this.deleteGeneration) this.deleteError = error.message;
      } finally {
        if (generation === this.deleteGeneration) this.deletePhase = '';
      }
    },
    async confirmDelete() {
      if (this.selectionCount) return this.confirmCleanup();
      if (this.deletePhase || !this.deletePreview?.token || this.deleteError) return;
      this.deletePhase = 'deleting';
      try {
        const response = await fetch(this.deleteUrl, {
          method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': readCsrfTokenFromBody()},
          body: JSON.stringify({token: this.deletePreview.token}),
        });
        const result = await response.json();
        if (!response.ok || result.deleted !== true) {
          throw new Error(typeof result.detail === 'string' ? result.detail : 'Deletion could not be confirmed. Refresh before trying again.');
        }
        window.location.assign('/story-arcs?notice=arc-deleted');
      } catch (error) {
        this.deleteError = error instanceof TypeError || error instanceof SyntaxError
          ? 'Pullbox could not confirm the request. Refresh the page before trying again.'
          : error.message;
      } finally {
        this.deletePhase = '';
      }
    },
    beginReorder(event) {
      if (!event.detail.elt?.matches('[data-story-arc-move]')) return;
      if (this.reordering) { event.preventDefault(); return; }
      this.reordering = true;
      this.reorderError = '';
    },
    reorderRequestFinished(event) {
      if (!event.detail.elt?.matches('[data-story-arc-move]')) return;
      if (event.detail.successful) return;
      this.reordering = false;
      this.reorderError = 'The new order could not be confirmed. Refresh the page to check the saved order before trying again.';
    },
    finishReorder(detail) {
      this.reordering = false;
      this.$nextTick(() => {
        const row = this.$root.querySelector(`[data-membership-id="${Number(detail.membershipId)}"]`);
        const direction = detail.direction === 'up' ? 'up' : 'down';
        const button = row?.querySelector(`[data-order-direction="${direction}"]`);
        const target = button?.disabled ? row.querySelector('[data-order-direction]:not(:disabled)') : button;
        target?.focus({ preventScroll: true });
        if (detail.pageChanged) row?.scrollIntoView({ block: 'nearest' });
      });
    },
    submitMove(button, direction) {
      if (this.reordering || button.disabled) return;
      button.form.elements.direction.value = direction;
      button.form.requestSubmit();
    },
  };
}
