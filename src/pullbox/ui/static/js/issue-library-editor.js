/* Both destinations use Save. Only a verified, expected XML plan can skip manual review. */
function issueLibraryEditor(id, managed) {
  const endpoint = "/api/v1/issues/" + id + "/metadata-editor";
  const controls = metadataEditorControls(endpoint, "issue");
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
    {key: "store_date", label: "Store date", input_type: "date"},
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
    fileBusy: false, fileError: "", preview: null, review: null, choicesDirty: false,
    destroy() { this.disposed = true; this.generation++; this.sourceGeneration++; },
    resetDraft() {
      this.original = null; this.drafts = {}; this.error = ""; this.stale = false;
      this.file = null; this.fileBusy = false; this.fileError = ""; this.mode = "library";
      this.preview = null; this.review = null;
    },
    dismiss() { this.dismissEditor(); },
    showEditor() { this.review = null; this.preview = null; this.navigate("editor"); },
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
    hasUnsavedChanges() { return this.changes().length > 0; },
    libraryOnlyPages() {
      const text = this.drafts.page_count?.value || "";
      return text.endsWith("?") || /\.\d*[1-9]/.test(text);
    },
    canSave() {
      return !this.busy && !this.stale && !this.confirmingDiscard && this.hasUnsavedChanges()
        && (this.mode === "library" || !!this.file)
        && !this.changes().some(field => this.drafts[field.key].badNumber);
    },
    payload() {
      const edits = {};
      for (const field of this.changes()) {
        const draft = this.drafts[field.key];
        const protect = this.locked(field);
        let source = draft.source;
        if (source === "unchanged") source = !protect ? "reset" : field.current ? "library" : "clear";
        edits[field.key] = {source, protect};
        if (field.key === "content_rating" && draft.value) {
          if (draft.classification !== (draft.value === field.current ? this.original.confirmed_classification || "auto" : "auto"))
            edits.content_rating.classification = draft.classification;
        }
        if (source === "custom") {
          edits[field.key].value = String(draft.value);
          if (draft.selection) edits[field.key].selection = draft.selection;
        }
      }
      return {edits, library_revision: this.original.revision};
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
        if (original === this.original && this.open) this.file = data;
      } catch (error) {
        if (original === this.original && this.open) this.fileError = error.message;
      } finally { if (original === this.original) this.fileBusy = false; }
    },
    sameFile(plan) {
      return !!this.file?.editor_file_revision && plan?.file_id === this.file.file_id
        && plan.editor_file_revision === this.file.editor_file_revision;
    },
    reviewReason() {
      if (!this.preview) return "";
      if (!this.preview.ready) {
        if (this.preview.conflicts?.some(row => !row.selected && row.key.startsWith("series.")))
          return "The file still has conflicts. Use Write file metadata on the issue to resolve the series values. You can still save your edits to the library only.";
        return "The file still has conflicts. Go back and select the values to keep. For other XML fields, open Write file metadata and expand Advanced fields.";
      }
      if (this.preview.editor_file_revision && !this.sameFile(this.preview))
        return "The comic file changed since you opened the editor. Review the new file changes before applying.";
      if (!this.file?.ready || this.file.conflicts?.length || this.preview.conflicts?.length
          || this.preview.editor_fields?.some(row => row.differs && this.review?.edits[row.key.replace(/^issue\./, "")]))
        return "The library and embedded metadata disagreed. Review the proposed values before applying.";
      if (this.preview.changes?.some(change => change.field === "Document"))
        return "This save will add missing XML metadata to the comic. Review the new document contents before applying.";
      if (this.preview.rating_confirmation) return "";
      return "Check the proposed file changes before applying. They may affect more than the fields you edited.";
    },
    async save() {
      if (!this.canSave()) return;
      const body = this.payload();
      this.busy = true; this.error = "";
      this.saving = this.mode === "library" || Object.keys(body.edits).every(key =>
        ["publication_date", "indicia_publisher", "cover_brands", "publication_frequency"].includes(key)
        || (key === "page_count" && this.libraryOnlyPages()));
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
        this.preview = data; this.review = body;
        if (!data.rating_confirmation && data.editor_direct_save === true && data.ready && data.editor_changed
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
      if (this.busy || !this.preview?.ready || !this.preview.editor_changed || !this.review) return;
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
