/* Both destinations use Save. Only a verified, expected XML plan can skip manual review. */
function issueLibraryEditor(id, managed, sync = {}) {
  const endpoint = "/api/v1/issues/" + id + "/metadata-editor";
  const controls = metadataEditorControls(endpoint, "issue");
  const xml = issueEditorDraftState("issue-xml-");
  const valueLabel = (key, value) =>
    key === "manga" && value === "YesAndRightToLeft" ? "Yes (right to left)" : value;
  const definitions = [
    {key: "title", label: "Title", input_type: "text", max_length: 500},
    {key: "alternative_number", label: "Alternative issue number", input_type: "text", max_length: 255,
      reason: "Another number printed on this issue. It does not change the tracked number or crossover position."},
    {key: "alternate_series", label: "Crossover series", input_type: "text", max_length: 255,
      reason: "A second series or event. This does not move the issue or change a story arc."},
    {key: "alternate_number", label: "Crossover position", input_type: "text", max_length: 255,
      reason: "The issue's place in the crossover, such as 003-B."},
    {key: "alternate_count", label: "Crossover total", input_type: "text",
      reason: "Number of issues in the crossover. Use -1 for unknown or leave blank to clear."},
    {key: "series_groups", label: "Series groups", input_type: "textarea", max_length: 32767,
      reason: "One group per line, without commas. These labels do not change the issue's series or story arcs."},
    {key: "genres", label: "Genres", input_type: "textarea", max_length: 32767,
      reason: "One genre per line, without commas."},
    {key: "tags", label: "Tags", input_type: "textarea", max_length: 32767,
      reason: "One tag per line, without commas."},
    {key: "collection_title", label: "Collection title", input_type: "text", max_length: 4096,
      reason: "The collection this issue belongs to. This does not rename the issue or series."},
    {key: "black_and_white", label: "Black and white", input_type: "select"},
    {key: "manga", label: "Manga", input_type: "select",
      reason: "Describes this issue. It does not change your reader settings."},
    {key: "manga_volume", label: "Manga volume", input_type: "text", max_length: 4096,
      reason: "A label such as 007-B. This does not change the series volume or reading direction."},
    {key: "page_count", label: "Catalog page count", input_type: "text", max_length: 12,
      reason: "Use up to three decimal places. Add ? for an uncertain count, for example 32.5?."},
    {key: "cover_date", label: "Cover date", input_type: "date"},
    {key: "publication_date", label: "Publication date", input_type: "text", max_length: 255,
      reason: "Library only. Enter YYYY, YYYY-MM, YYYY-MM-DD or the printed wording, such as December 2009."},
    {key: "store_date", label: "Store date", input_type: "date",
      reason: "Written to MetronInfo.xml only. The cover date is unchanged."},
    {key: "content_rating", label: "Content rating", input_type: "text", max_length: 128},
    {key: "imprint", label: "Imprint", input_type: "text", max_length: 255,
      reason: "The publishing label for this issue. This does not change the series publisher."},
    {key: "indicia_publisher", label: "Indicia publisher", input_type: "text", max_length: 255,
      reason: "Library only. The publisher named in the legal notice inside this issue, not the series publisher."},
    {key: "cover_brands", label: "Cover brands", input_type: "textarea", max_length: 32767,
      reason: "Library only. Enter one brand or logo per line, in cover order."},
    {key: "publication_frequency", label: "Publication frequency", input_type: "text", max_length: 255,
      reason: "Library only. Use the wording printed in this issue, such as monthly or twice a year."},
    {key: "isbn", label: "ISBN", input_type: "text", max_length: 40},
    {key: "upc", label: "UPC", input_type: "text", max_length: 40},
    {key: "gtin", label: "GTIN", input_type: "text", max_length: 40},
    {key: "prices", label: "Cover prices", input_type: "textarea", max_length: 200000,
      reason: "One price per line, for example US 3.99 USD or 4.99 CAD. MetronInfo requires a country and stores only country and amount."},
    {key: "main_character_or_team", label: "Main character or team", input_type: "text", max_length: 255,
      reason: "Choose a name from the cast or type one. This does not change the cast list."},
    {key: "description", label: "Summary", input_type: "textarea", max_length: 200000},
    {key: "notes", label: "Notes", input_type: "textarea", max_length: 4096,
      reason: "Publication notes, not the story summary. File identity markers stay in their original XML document."},
    {key: "review", label: "Review", input_type: "textarea", max_length: 20000,
      reason: "Separate from the summary. Saving to the comic file includes this text in ComicInfo.xml."},
    {key: "credits", label: "Creator credits", input_type: "textarea", max_length: 200000,
      reason: "Enter one creator per line as Name | Role."},
  ];
  return {
    ...xml,
    ...controls,
    initialDraft(field) {
      const draft = controls.initialDraft.call(this, field);
      if (field.key === "content_rating") {
        draft.classification = this.original.confirmed_classification || "auto";
      }
      return draft;
    },
    directEdit(field, badNumber = false) {
      controls.directEdit.call(this, field, badNumber);
      if (["isbn", "upc"].includes(field.key) && this.drafts.gtin?.source === field.key && !this.drafts[field.key].value)
        this.drafts.gtin = this.initialDraft(this.fields().find(f => f.key === "gtin"));
      this.drafts[field.key].autoFilled = false;
      this.drafts[field.key].combined = false;
      if (field.key === "content_rating") {
        const draft = this.drafts.content_rating;
        draft.classification = draft.value === field.current ? this.original.confirmed_classification || "auto" : "auto";
      }
    },
    classificationOptions() {
      const labels = Object.keys(this.original?.classification_labels || {});
      const text = this.drafts.content_rating.value;
      return [{value: "auto", label: labels.includes(text) ? "Automatic: " + text : "Unclassified"}]
        .concat(labels.map(value => ({value, label: value})));
    },
    fileRatings() {
      const draft = this.drafts.content_rating;
      if (this.mode !== "file" || !draft?.value || draft.source === "unchanged") return null;
      const key = draft.classification === "auto" ? draft.value : draft.classification;
      const labels = this.original?.classification_labels?.[key];
      return Array.isArray(labels) ? labels : null;
    },
    ratingChanged() {
      const draft = this.drafts.content_rating;
      if (draft.source === "custom" || draft.source === "clear") return;
      const changed = draft.classification !== (this.original.confirmed_classification || "auto");
      draft.source = changed ? "library" : "unchanged";
    },
    original: null, saving: false, stale: false, mode: "library", file: null,
    seriesChoices: {}, additionalOpen: false,
    fileBusy: false, fileError: "", preview: null, review: null, choicesDirty: false,
    destroy() { this.disposed = true; this.generation++; this.sourceGeneration++; },
    resetDraft() {
      this.original = null; this.drafts = {}; this.error = ""; this.stale = false;
      this.file = null; this.fileBusy = false; this.fileError = ""; this.mode = managed && sync.comics ? "file" : "library";
      this.preview = null; this.review = null;
      this.seriesChoices = {};
      this.additionalOpen = false; this.editorDrafts = {}; this.choicesDirty = false;
    },
    dismiss() { this.dismissEditor(); },
    showEditor() { this.review = null; this.preview = this.file; this.navigate("editor"); },
    canSaveLibraryInstead() {
      return this.mode === "file" && !this.busy && !this.fileBusy && !this.fileChoiceCount() && !this.projectingBarcode()
        && (this.fileError || this.file?.conflicts?.length || this.file?.converts_to_cbz
          || this.file?.rating_confirmation || this.preview?.rating_confirmation || this.error);
    },
    seriesConflicts() {
      return (this.file?.conflicts || []).filter(row => row.key.startsWith("series."));
    },
    issueConflicts() {
      return (this.file?.conflicts || []).filter(row =>
        !row.key.startsWith("series.") && !this.drafts[this.conflictField(row)]?.autoFilled);
    },
    syncFills() {
      // An untouched suggestion belongs to the file review, not a library-only edit.
      for (const row of this.file?.conflicts || []) {
        if (!row.fill_source) continue;
        const key = this.conflictField(row);
        const field = this.fields().find(f => f.key === key);
        const draft = this.drafts[key];
        if (!field || !draft || this.locked(field) || field.overridden) continue;
        if (this.mode !== "file") {
          if (draft.autoFilled) this.drafts[key] = this.initialDraft(field);
          continue;
        }
        if (draft.source !== "unchanged" || draft.badNumber || draft.value || field.current) continue;
        const choice = this.choices(field).find(item => item.key === row.fill_source);
        if (!choice?.selection?.proof) continue;
        this.directEditFromSource(field, choice);
        draft.autoFilled = true;
      }
    },
    filledFields() {
      return this.fields().filter(field => this.drafts[field.key]?.autoFilled)
        .map(field => field.label + " from " + this.drafts[field.key].selectionLabel);
    },
    switchMode(mode) {
      this.additionalOpen = false;
      this.mode = mode;
      this.error = "";
      this.syncFills();
    },
    conflictOptions(row) {
      const options = row.options || [];
      return row.combined_value ? [...options, {source: "combine", value: row.combined_value}] : options;
    },
    pendingChoices() {
      if (this.mode !== "file" || this.screen !== "editor") return [];
      return this.issueConflicts().filter(row => !this.resolved(row)
        && this.drafts[this.conflictField(row)] && row.options?.length);
    },
    changeStatus() {
      const hidden = this.hiddenSelections();
      if (hidden.length) return hidden.map(f => f.label).join(", ") +
        (hidden.length === 1 ? " is pending." : " are pending.") + " Expand Additional file fields to review before saving.";
      const pending = this.pendingChoices();
      if (pending.length) return "The following fields require resolution: " + pending.map(row => row.label).join(", ") + ".";
      return this.syncOnly() ? "Review file changes before writing." : this.changeLabel(this.changes().length + this.fileChoiceCount());
    },
    resolved(row) {
      const source = this.selectedConflict(row);
      return !!source && source !== "unchanged";
    },
    conflictField(row) {
      const match = this.file?.editor_fields?.find(field => field.key === row.key || field.xml_conflict_key === row.key);
      return (match?.key || row.key).replace(/^issue\./, "");
    },
    selectedConflict(row) {
      if (row.key.startsWith("series.")) return this.seriesChoices[row.key];
      const key = this.conflictField(row);
      const draft = this.drafts[key];
      const extra = this.editorDrafts["issue." + key];
      if (extra?.selected) return extra.source;
      if (draft?.combined) return "combine";
      return draft?.selection?.source || draft?.source;
    },
    selectConflict(row, option) {
      if (this.busy || option.selectable === false) return;
      if (row.key.startsWith("series.")) {
        this.seriesChoices[row.key] = option.source;
        return;
      }
      const key = this.conflictField(row);
      const field = this.fields().find(f => f.key === key);
      if (!field) {
        const draft = this.editorDrafts["issue." + key];
        if (draft && this.selectableConflict(row, option)) {
          draft.selected = true;
          draft.source = option.source;
        }
        return;
      }
      const draft = this.drafts[key];
      if (option.source === "library") {
        this.drafts[key] = {...this.initialDraft(field), protection: draft.protection,
          source: field.current ? "library" : "clear"};
      } else {
        if (option.source === "combine" && row.combined_value && this.selectableConflict(row, option)) {
          this.directEditFromSource(field, {value: row.combined_value, label: "Combine", selection: null});
          draft.combined = true;
          return;
        }
        const selected = this.choices(field).find(item => item.key === option.source);
        if (!selected || this.locked(field)) return;
        this.directEditFromSource(field, selected);
      }
    },
    directEditFromSource(field, option) {
      const draft = this.drafts[field.key];
      draft.value = option.value;
      this.directEdit(field);
      draft.source = "custom"; draft.selection = option.selection; draft.selectionLabel = option.label;
    },
    selectableConflict(row, option) {
      if (option.selectable === false) return false;
      if (row.key.startsWith("series.")) return true;
      const key = this.conflictField(row);
      const field = this.fields().find(f => f.key === key);
      if (!field) {
        const xmlField = this.file?.editor_fields?.find(f => f.key === "issue." + key);
        return xmlField?.editable && this.editorOptions(xmlField).some(o => o.value === option.source);
      }
      if (option.source === "combine")
        return !!row.combined_value && !this.locked(field);
      return option.source === "library" || (!this.locked(field) && this.choices(field).some(c => c.key === option.source));
    },
    conflictValue(row, option) {
      return row.key === "series.series_type" && option.value === "standard" ? "Single Issue" : option.value;
    },
    fileChoiceCount() {
      return Object.keys(this.seriesChoices).length + Object.values(this.editorDrafts).filter(d => d.selected).length;
    },
    syncOnly() {
      return this.mode === "file" && !!this.file && !this.file.unchanged && !this.changes().length && !this.checkedEditorFields().length;
    },
    // Keep one draft per field. Structured file-only edits still use the XML serializer.
    editorFields() {
      return (this.file?.editor_fields || []).filter(field =>
        field.editable && field.key.startsWith("issue.") && !definitions.some(d => "issue." + d.key === field.key));
    },
    initializeFields() {
      xml.initializeFields.call(this, {editor_fields: this.editorFields()});
      for (const draft of Object.values(this.editorDrafts)) draft.source = "unchanged";
    },
    selectFileField(field) {
      const draft = this.editorDrafts[field.key];
      draft.selected = draft.source !== "unchanged";
      this.choicesDirty = true;
    },
    hiddenSelections() {
      if (this.additionalOpen) return [];
      return this.checkedEditorFields().filter(field => {
        const source = this.editorDrafts[field.key].source;
        return !this.issueConflicts().some(row =>
          field.key === "issue." + this.conflictField(row) && row.options.some(o => o.source === source));
      });
    },
    barcodeSources() {
      if (this.mode !== "file" || !this.file) return [];
      return ["isbn", "upc"].filter(key => {
        const draft = this.drafts[key];
        if (draft?.source !== "unchanged") return !!draft?.value;
        const field = this.file.editor_fields?.find(f => f.key === "issue." + key);
        return field?.options?.some(o => o.source === "MetronInfo.xml" && o.selectable !== false && o.value);
      });
    },
    useBarcode(field, key) {
      const draft = this.drafts.gtin;
      if (this.busy || this.locked(field)) return;
      if (draft.source === key) return this.undoValue(field);
      if (draft.source !== "unchanged" && !this.projectingBarcode()) return;
      draft.source = key;
      draft.selectionLabel = "Metron " + key.toUpperCase() + " (calculated on preview)";
    },
    projectingBarcode() {
      return ["isbn", "upc"].includes(this.drafts.gtin?.source);
    },
    creditHelp() {
      return this.file?.editor_fields?.find(row => row.key === "issue.credits" && row.supported_credit_roles?.length);
    },
    canApply() {
      if (this.busy || this.choicesDirty || !this.preview?.ready || !this.preview.editor_changed || !this.review) return false;
      try { return JSON.stringify(this.payload()) === JSON.stringify(this.review); }
      catch { return false; }
    },
    fields() {
      if (!this.original) return [];
      return definitions.map(field => ({
        ...field, editable: true, can_clear: true, read_only: false,
        options: (this.original.flag_choices?.[field.key] || []).map(value => ({
          value, label: valueLabel(field.key, value),
        })),
        current: this.original.values[field.key] ?? "",
        current_source_label: this.original.source_labels[field.key],
        overridden: this.original.protected_fields.includes(field.key),
      }));
    },
    choices(field) {
      const row = this.file?.editor_fields?.find(item => item.key === "issue." + field.key);
      const choices = this.providerChoices(field.key);
      for (const option of row?.options || []) {
        if (!option.value || option.selectable === false) continue;
        if (option.source === "library") {
          if (row.differs && this.mode === "file")
            choices.push({key: "library", label: "Library", value: option.value, library: true,
              displayValue: valueLabel(field.key, option.value)});
        } else {
          choices.push({
            key: option.source, label: option.source, value: option.value,
            displayValue: valueLabel(field.key, option.value),
            selection: option.proof ? {source: option.source, proof: option.proof} : null,
          });
        }
      }
      if (field.key === "main_character_or_team") {
        const addNames = (items, label) => {
          for (const {kind, value, selection} of items || []) {
            choices.push({
              key: selection.source + ":" + selection.proof,
              label: (label || selection.source) + " (" + kind + ")",
              value, selection,
            });
          }
        };
        for (const provider of this.compared) addNames(provider.featured_choices, provider.label);
        addNames(row?.featured_choices);
      }
      return choices;
    },
    changes() {
      return this.fields().filter(field => {
        const draft = this.drafts[field.key];
        return draft && (draft.source !== "unchanged" || this.locked(field) !== field.overridden);
      });
    },
    hasUnsavedChanges() {
      return !!this.fileChoiceCount() || this.changes().some(field =>
        !this.drafts[field.key].autoFilled || this.locked(field) !== field.overridden);
    },
    libraryOnlyPages() {
      const text = this.drafts.page_count?.value || "";
      return text.endsWith("?") || /\.\d*[1-9]/.test(text);
    },
    canSave() {
      return !this.busy && !this.stale && !this.confirmingDiscard && !this.hiddenSelections().length && !this.pendingChoices().length
        && (this.mode === "file" ? !!this.file && (this.changes().length || this.fileChoiceCount() || !this.file.unchanged)
          : !!this.changes().length && !this.fileChoiceCount())
        && !this.changes().some(field => this.drafts[field.key].badNumber);
    },
    payload() {
      const edits = {};
      for (const field of this.changes()) {
        const draft = this.drafts[field.key];
        const protect = this.locked(field);
        let source = draft.source;
        if (source === "unchanged") source = !protect ? "reset" : field.current ? "library" : "clear";
        edits[field.key] = field.key === "gtin" && this.projectingBarcode() ? {source} : {source, protect};
        if (field.key === "content_rating" && draft.value) {
          if (draft.classification !== (draft.value === field.current ? this.original.confirmed_classification || "auto" : "auto"))
            edits.content_rating.classification = draft.classification;
        }
        if (source === "custom") {
          edits[field.key].value = String(draft.value);
          if (draft.selection) edits[field.key].selection = draft.selection;
        }
      }
      const body = {edits, library_revision: this.original.revision};
      if (this.mode === "file") {
        const extra = this.editorEdits();
        if (extra.age_rating && edits.content_rating)
          throw new Error("Choose Content rating or the additional Age rating, not both in one save.");
        Object.assign(edits, extra);
        if (Object.keys(this.seriesChoices).length) {
          body.series_choices = {...this.seriesChoices};
        }
        if (!Object.keys(edits).length) body.sync_file = true;
        if (body.sync_file || body.series_choices || this.projectingBarcode() || Object.keys(extra).length
            || Object.values(this.drafts).some(d => d.autoFilled || d.combined))
          body.file_revision = this.file.editor_file_revision;
      }
      return body;
    },
    sendToFile(detail) {
      return !window.dispatchEvent(new CustomEvent("issue-file-review", {
        cancelable: true, detail: {id, trigger: this.trigger, ...detail},
      }));
    },
    async show() {
      this.trigger = document.activeElement;
      if (managed && this.sendToFile({resume: true})) return;
      const generation = ++this.generation;
      this.resetDraft();
      this.open = true; this.busy = true;
      this.navigate("editor");
      try {
        const data = await this.request(endpoint + "/library");
        if (generation !== this.generation) return;
        this.original = data;
        this.drafts = Object.fromEntries(this.fields().map(field => [field.key, this.initialDraft(field)]));
        this.loadSources();
        if (managed) this.loadFile(data.revision);
      } catch (error) {
        if (generation === this.generation) this.error = error.message;
      } finally { if (generation === this.generation) this.busy = false; }
    },
    async loadFile(revision) {
      const original = this.original;
      this.fileBusy = true;
      try {
        const data = await this.request(endpoint + "/preview", {edits: {}, library_revision: revision});
        if (original === this.original && this.open) {
          this.file = data;
          this.preview = data;
          this.initializeFields();
          this.syncFills();
        }
      } catch (error) {
        if (original === this.original && this.open) this.fileError = error.message;
      } finally { if (original === this.original) this.fileBusy = false; }
    },
    sameFile(plan) {
      return !!this.file?.editor_file_revision && plan?.file_id === this.file.file_id
        && plan.editor_file_revision === this.file.editor_file_revision;
    },
    previewValue(field) {
      if (field.key === "gtin" && this.projectingBarcode()) {
        return this.preview?.editor_fields?.find(f => f.key === "issue.gtin")?.proposed || "Check file changes";
      }
      return this.drafts[field.key]?.value || "Empty";
    },
    reviewReason() {
      if (!this.preview) return "";
      if (!this.preview.ready) {
        return "The file still has conflicts. Go back to choose the values to keep. Your edits are still here.";
      }
      if (this.preview.editor_file_revision && !this.sameFile(this.preview))
        return "The comic file changed since you opened the editor. Review the new file changes before applying.";
      if (!this.file?.ready || this.file.conflicts?.length || this.preview.conflicts?.length
          || this.preview.editor_fields?.some(row => row.differs && this.review?.edits[row.key.replace(/^issue\./, "")]))
        return "The library and embedded metadata disagreed. Review the proposed values before applying.";
      if (this.preview.changes?.some(change => change.field === "Document"))
        return "This save will add missing XML metadata to the comic. Review the new document contents before applying.";
      if (this.preview.unchanged && this.preview.editor_changed) return "Only the library will change. The comic file will not be rewritten.";
      if (this.preview.rating_confirmation) return "";
      return "Check the proposed file changes before applying. They may affect more than the fields you edited.";
    },
    async save() {
      if (!this.canSave()) return;
      let body;
      try { body = this.payload(); } catch (error) { this.error = error.message; return; }
      this.busy = true; this.error = "";
      this.saving = this.mode === "library" || (!body.sync_file && !body.series_choices && Object.keys(body.edits).every(key =>
        ["publication_date", "indicia_publisher", "cover_brands", "publication_frequency"].includes(key)
        || (key === "page_count" && this.libraryOnlyPages())));
      const generation = this.generation;
      const original = this.original;
      try {
        if (this.saving) {
          await this.request(endpoint + "/library", body, "PATCH");
          if (!this.disposed) window.location.reload();
          return;
        }
        const data = await this.request(endpoint + "/preview", body);
        if (generation !== this.generation || !this.open || this.confirmingDiscard) return;
        if (this.mode !== "file" || JSON.stringify(this.payload()) !== JSON.stringify(body)) {
          this.error = "Your edits changed during the file check. Save again to check the latest values.";
          return;
        }
        this.preview = data; this.review = body; this.choicesDirty = false;
        if (!body.sync_file && !body.series_choices && !this.projectingBarcode() && !this.checkedEditorFields().length && !data.rating_confirmation && data.editor_direct_save === true && data.ready && data.editor_changed
            && this.file?.ready && !data.converts_to_cbz && this.sameFile(data)
            && !this.file.conflicts?.length && !data.conflicts?.length) {
          this.submitFile();
          return;
        }
        this.navigate("preview");
      } catch (error) {
        if (generation !== this.generation) return;
        this.stale = this.saving && (!error.status || error.status >= 500);
        this.error = this.stale ? "Could not confirm the save. Reopen the editor to check the saved values." : error.message;
      } finally {
        if (original === this.original) {
          this.busy = false; this.saving = false;
        }
      }
    },
    apply() {
      if (!this.canApply()) return;
      if (this.preview.rating_confirmation)
        this.review = {...this.review, confirmed_rating: this.preview.rating_confirmation};
      this.submitFile();
    },
    submitFile() {
      if (this.sendToFile({preview: this.preview, review: this.review})) this.dismiss();
      else this.error = "A file job is pending. Close the editor and check its status.";
    },
  };
}
