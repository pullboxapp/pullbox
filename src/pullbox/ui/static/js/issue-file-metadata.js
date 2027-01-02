/* Preview and approve one managed comic; native conversion is explicit. */
function issueEditorDraftState(fieldIdPrefix) {
  return {
    fieldIdPrefix: fieldIdPrefix, allFields: false, editorDrafts: {}, editorRowId: 0, choicesDirty: false,
    lastEditorDocument: "",
    initializeFields: function (data) {
      this.allFields = false; this.editorDrafts = {}; this.lastEditorDocument = "";
      (data.editor_fields || []).filter(field => field.editable).forEach(field => {
        var hasLibrary = this.editorOptions(field).some(option => option.value === "library");
        this.editorDrafts[field.key] = { selected: false, source: hasLibrary ? "library" : "unchanged", value: this.initialEditorValue(field) };
      });
    },
    editorFields: function () {
      return (this.preview ? this.preview.editor_fields || [] : []).filter(field =>
        this.allFields || field.differs || (field.selected && !this.choicesDirty) || (this.editorDrafts[field.key] && this.editorDrafts[field.key].selected));
    },
    editorValueLabel: function (field, value) {
      return field.key === "issue.manga" && value === "YesAndRightToLeft" ? "Yes (right to left)" : value;
    },
    editorOptions: function (field) {
      var options = [{ value: "unchanged", label: "Leave unchanged" }];
      if (field.reset_only) return options.concat({ value: "reset", label: "Remove manual override" });
      for (const option of field.options || []) {
        if (option.selectable !== false && option.value != null && String(option.value).trim() !== "")
          options.push({ value: option.source, label: option.source === "library" ? "Keep library value" : option.source });
      }
      if (field.key === "issue.gtin") {
        for (const key of ["isbn", "upc"]) {
          const native = this.preview?.editor_fields?.find(row => row.key === "issue." + key);
          const draft = this.editorDrafts["issue." + key];
          const selected = draft?.selected && !["reset", "unchanged"].includes(draft.source);
          const available = selected ? draft.source !== "clear" && (draft.source !== "custom" || draft.value.trim())
            : native?.options.some(option => option.source === "MetronInfo.xml" && option.selectable !== false && option.value);
          if (available) options.push({ value: key, label: "Use Metron " + key.toUpperCase() });
        }
      }
      options.push({ value: "custom", label: "Enter correction" }, { value: "clear", label: "Clear value" });
      if (field.overridden) options.push({ value: "reset", label: "Remove manual override" });
      return options;
    },
    initialEditorValue: function (field) {
      if (field.input_type === "links") {
        const entries = field.link_draft?.length ? field.link_draft : [{}];
        return entries.map(entry => this.linkRow(entry));
      }
      if (field.input_type === "prices") {
        const rows = field.price_draft?.length ? field.price_draft : [{}];
        return rows.map(entry => this.priceRow(entry));
      }
      if (field.input_type === "universes") {
        const rows = field.universe_draft?.length ? field.universe_draft : [{}];
        return rows.map(entry => this.universeRow(entry));
      }
      if (field.input_type === "arcs") {
        return (field.arc_draft && field.arc_draft.length ? field.arc_draft : [{ name: "", position: null }])
          .map(entry => this.arcRow(entry));
      }
      const usesEmbeddedDraft = field.xml_conflict_key || field.key === "issue.credits";
      if (!usesEmbeddedDraft || (field.allowed_values && field.allowed_values.length) || field.current || field.overridden) return field.current || "";
      var files = field.options.filter(option => option.source !== "library");
      return files.length && files.every(option => option.selectable !== false && option.value === files[0].value)
        ? files[0].value : "";
    },
    arcRow: function (entry = {}) {
      return { key: ++this.editorRowId, name: entry.name || "", position: entry.position == null ? "" : String(entry.position) };
    },
    universeRow: function (entry = {}) {
      return { key: ++this.editorRowId, name: entry.name || "", designation: entry.designation || "" };
    },
    priceRow: function (entry = {}) {
      return { key: ++this.editorRowId, country: entry.country || "", amount: entry.amount || "" };
    },
    linkRow: function (entry = {}) {
      return { key: ++this.editorRowId, url: entry.url || "", primary: entry.primary === true };
    },
    setPrimaryLink: function (rows, row, checked) {
      for (const item of rows) item.primary = checked && item.key === row.key;
      this.choicesDirty = true;
    },
    priceValues: function (rows) {
      if (!rows.length) throw new Error("Choose Clear value to remove all cover prices.");
      return rows.map(row => {
        const code = row.country.trim(), amount = row.amount.trim();
        if (!/^[A-Za-z]{2}$/.test(code)) throw new Error("Enter a two-letter country code for each price.");
        if (!/^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$/.test(amount))
          throw new Error("Enter each amount as a decimal, without a currency symbol or thousands separator.");
        return { country: code.toUpperCase(), amount };
      });
    },
    moveEditorRow: function (rows, index, offset) {
      const target = index + offset;
      if (this.busy || target < 0 || target >= rows.length) return;
      rows.splice(target, 0, rows.splice(index, 1)[0]);
      this.choicesDirty = true;
    },
    universeValues: function (rows) {
      if (!rows.length) throw new Error("Choose Clear value to remove all universes.");
      return rows.map(row => {
        const name = row.name.trim(), designation = row.designation.trim();
        if (!name) throw new Error("Each universe needs a name. The designation is optional.");
        return { name: name, designation: designation || null };
      });
    },
    arcValues: function (rows) {
      if (!rows.length) throw new Error("Choose Clear value to remove all embedded arcs.");
      return rows.map(row => {
        if (!row.name.trim() || row.name.includes(",")) throw new Error("Each arc needs a name without commas.");
        if (row.position !== "" && (!/^\d{1,10}$/.test(row.position) || Number(row.position) < 1))
          throw new Error("Enter a positive whole arc position or leave it blank.");
        return { name: row.name, position: row.position === "" ? null : Number(row.position) };
      });
    },
    selectEditorFields: function (selected) {
      (this.preview.editor_fields || []).filter(field => field.editable).forEach(field => { this.editorDrafts[field.key].selected = selected; });
      this.choicesDirty = true;
    },
    checkedEditorFields: function () {
      return (this.preview?.editor_fields || []).filter(field => field.editable && this.editorDrafts[field.key]?.selected);
    },
    pendingDocumentFields: function (source) {
      return this.checkedEditorFields().filter(field => this.editorDrafts[field.key].source !== source &&
        this.editorOptions(field).some(option => option.value === source));
    },
    useEditorDocument: function (source) {
      if (this.busy || !["ComicInfo.xml", "MetronInfo.xml"].includes(source)) return;
      const fields = this.pendingDocumentFields(source);
      if (!fields.length) return;
      for (const field of fields) this.editorDrafts[field.key].source = source;
      this.lastEditorDocument = source;
      this.choicesDirty = true;
    },
    editorDocumentSummary: function () {
      if (!this.lastEditorDocument) return "";
      const fields = this.checkedEditorFields();
      if (!fields.length) return "";
      const count = fields.filter(field => this.editorDrafts[field.key].source === this.lastEditorDocument).length;
      return count + " of " + fields.length + " checked " + (fields.length === 1 ? "field uses " : "fields use ") + this.lastEditorDocument + ".";
    },
    editorEdits: function () {
      var edits = {};
      Object.keys(this.editorDrafts).forEach(key => {
        var draft = this.editorDrafts[key];
        if (!draft.selected || draft.source === "unchanged") return;
        const edit = { source: draft.source };
        if (draft.source === "custom") {
          if (key === "issue.story_arcs") edit.value = this.arcValues(draft.value);
          else if (key === "issue.universes") edit.value = this.universeValues(draft.value);
          else if (key === "issue.prices") edit.value = this.priceValues(draft.value);
          else if (key === "issue.web_links") {
            if (!draft.value.length) throw new Error("Choose Clear value to remove all reference links.");
            if (draft.value.some(row => !row.url.trim())) throw new Error("Enter a URL for each reference link.");
            edit.value = draft.value.map(row => ({ url: row.url.trim(), primary: row.primary }));
          }
          else edit.value = draft.value;
        }
        edits[key.slice(6)] = edit;
      });
      return edits;
    },
  };
}

function issueFileMetadata(issueId, fromHistory = false) {
  var endpoint = issueId ? "/api/v1/issues/" + issueId + "/file-metadata" : "";
  return {
    ...issueEditorDraftState("editor-"),
    recovery: !issueId, resolved: false, editor: false, downloadReview: false,
    open: false, busy: false, error: "", preview: null, job: null, choices: {}, choicesDirty: false,
    timer: null, disposed: false, trigger: null, generation: 0, jobGeneration: 0, jobError: "",
    editReceipt: null, unconfirmed: false, missingReceipt: false, sharedReview: null, alternateReview: null,
    init: function () { if (endpoint) this.loadJob(); },
    destroy: function () { this.disposed = true; this.generation += 1; clearTimeout(this.timer); },
    request: async function (url, body) {
      var response = await fetch(url, body === undefined ? { cache: "no-store" } : {
        method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": readCsrfTokenFromBody() }, body: JSON.stringify(body),
      });
      if (!response.ok) {
        const data = await _readJsonBody(response);
        throw Object.assign(new Error(_extractApiErrorMessage(response, data, "Could not check file metadata. Try again.")), { status: response.status });
      }
      return response.json();
    },
    active: function () { return !!this.job && ["QUEUED", "RUNNING", "PAUSING", "CANCELLING"].includes(this.job.state); },
    refreshStatus(detail) {
      if (detail.id !== issueId || this.open || this.unconfirmed || this.active() || this.job?.state === "PAUSED") return;
      this.jobGeneration++;
      this.editReceipt = null; this.job = null; this.jobError = "";
      if (detail.state === "queued") this.loadJob();
    },
    loadJob: async function () {
      clearTimeout(this.timer);
      var generation = this.jobGeneration;
      var wasActive = this.active();
      try {
        var data = await this.request(endpoint + "/job" + (this.editReceipt ? "?editor_request_id=" + this.editReceipt.id : ""));
        if (this.disposed || generation !== this.jobGeneration) return;
        if (this.editReceipt && (!data || !Object.hasOwn(data, "job") || (data.job !== null && (!data.job?.id || !data.job.state))))
          throw new Error("Could not check this edit. Check again when the library is available.");
        if (this.editReceipt && !data.job) {
          this.unconfirmed = true; this.missingReceipt = true; this.job = null;
          return;
        }
        const wasUnconfirmed = this.unconfirmed;
        this.unconfirmed = false; this.missingReceipt = false;
        this.jobError = "";
        this.job = data.job;
        if (this.recovery) this.resolved = !!data.resolved;
        if ((wasActive || wasUnconfirmed) && this.job && this.job.state === "COMPLETED") {
          if (this.recovery) return;
          window.dispatchEvent(new CustomEvent("issue-file-metadata-complete"));
          var target = document.getElementById("issue-metadata-content");
          if (target) await htmx.ajax("GET", "/htmx/issues/" + issueId + "/metadata", { target: target, swap: "morph:outerHTML" });
        }
      } catch (error) {
        if (!this.disposed && generation === this.jobGeneration) {
          if (!this.open && !this.recovery) this.jobError = error.message;
          else this.error = this.unconfirmed ? "Could not check this edit. Check again when the library is available." : error.message;
        }
      }
      if (!this.disposed && this.active()) this.timer = setTimeout(() => this.loadJob(), 1000);
    },
    showRecovery: async function (pendingId, downloadReview = false) {
      if (!this.recovery || this.busy || !Number.isSafeInteger(pendingId) || pendingId <= 0) return;
      clearTimeout(this.timer);
      this.jobGeneration += 1;
      this.generation += 1;
      this.downloadReview = downloadReview;
      endpoint = (this.downloadReview ? "/api/v1/downloads/" : "/api/v1/intervention/") + pendingId + "/file-metadata";
      this.editor = false; this.editorDrafts = {}; this.allFields = false; this.choicesDirty = false;
      this.preview = null; this.job = null; this.choices = {}; this.error = ""; this.resolved = false;
      this.trigger = document.activeElement;
      this.open = true; this.busy = true;
      this.$nextTick(() => this.$refs.dialog.focus({ preventScroll: true }));
      if (!this.downloadReview) await this.loadJob();
      this.busy = false;
      if (this.open && !this.active() && !this.resolved && !(this.job && this.job.state === "PAUSED")) await this.loadPreview();
    },
    // The editor hands the approved draft to the existing job and receipt controls.
    acceptReview(event) {
      const { id, trigger, preview, review, resume } = event.detail;
      if (id !== issueId || this.busy || this.open || event.defaultPrevented) return;
      const pending = this.unconfirmed || this.active() || this.job?.state === "PAUSED";
      if (resume && !pending) return;
      if (!resume && (pending || !review)) return;
      event.preventDefault();
      this.trigger = trigger;
      this.open = true;
      this.$nextTick(() => {
        if (this.open) (this.$refs.checkEdit || this.$refs.dialog).focus({ preventScroll: true });
      });
      if (resume) return;
      this.jobGeneration++;
      this.error = ""; this.job = null; this.editReceipt = null;
      this.alternateReview = null;
      this.editor = true; this.preview = preview; this.sharedReview = review;
      this.choices = {}; this.choicesDirty = false;
      this.initializeFields(preview);
      this.write();
    },
    show: async function () {
      if (this.busy) return;
      this.trigger = document.activeElement;
      this.open = true;
      this.$nextTick(() => this.$refs.dialog.focus({ preventScroll: true }));
      if (this.unconfirmed || this.active() || this.job?.state === "PAUSED") return;
      this.editor = false; this.alternateReview = null;
      await this.loadPreview();
    },
    async toggleAdvanced() {
      if (this.busy || this.recovery || this.sharedReview || this.job || this.unconfirmed || this.preview?.converts_to_cbz) return;
      // The two previews use different endpoints and approval keys. Never mix their drafts.
      const other = this.alternateReview;
      this.alternateReview = {
        preview: this.preview, choices: this.choices, choicesDirty: this.choicesDirty,
        error: this.error, editReceipt: this.editReceipt,
      };
      this.editor = !this.editor;
      if (other) Object.assign(this, other);
      else await this.loadPreview();
    },
    get hiddenAdvancedChanges() {
      return !this.editor && !!this.alternateReview && Object.values(this.editorDrafts).some(row => row.selected);
    },
    close: function () {
      this.open = false;
      this.generation += 1;
      if (this.trigger && this.trigger.isConnected) this.trigger.focus({ preventScroll: true });
      if (this.recovery && this.resolved) htmx.trigger(document.body, fromHistory ? "post-processing:refresh" : "intervention:refresh");
    },
    backToEditor() {
      if (!this.sharedReview || this.busy || this.unconfirmed || this.active() || this.job?.state === "PAUSED") return;
      this.close();
      window.dispatchEvent(new CustomEvent("issue-editor-back", { detail: issueId }));
    },
    choose: function (key, source) {
      this.choices[key] = source;
      this.choicesDirty = true;
    },
    confirmsDownloadChoices: function (choices, conflicts) {
      const reviewed = conflicts.filter(row => row.selected != null);
      return reviewed.length === Object.keys(choices).length && reviewed.every(row => {
        if (choices[row.key] !== row.selected) return false;
        const prior = this.preview?.conflicts?.find(item => item.key === row.key);
        const before = prior?.options.find(option => option.source === row.selected);
        const after = row.options.find(option => option.source === row.selected);
        return before?.selectable && after?.selectable && before.value === after.value;
      });
    },
    canWrite: function () {
      return !this.unconfirmed && !this.hiddenAdvancedChanges && !!this.preview && this.preview.ready !== false && !this.choicesDirty && (this.recovery || !this.editor || this.preview.editor_changed);
    },
    recoveryChoiceMissing: function (conflict, field) {
      if (!this.choicesDirty) return conflict.selected == null;
      if (!field) return !conflict.options.some(o => o.selectable && o.source === this.choices[conflict.key]);
      const draft = this.editorDrafts[field.key];
      if (!draft?.selected || draft.source === "unchanged") return true;
      if (draft.source !== "custom") return false;
      if (field.allowed_values?.length) return !field.allowed_values.includes(draft.value);
      return Array.isArray(draft.value) ? !draft.value.length : !String(draft.value ?? "").trim();
    },
    get recoveryFooterHint() {
      const preview = this.preview;
      if (!this.open || !this.recovery || this.downloadReview || !preview || preview.replacement_required || this.job || this.unconfirmed) return "";
      if (this.busy) return "Waiting for the current request to finish.";
      if (this.canWrite()) return "";

      const missing = new Set();
      for (const conflict of preview.conflicts || []) {
        const field = this.editor && preview.editor_fields?.find(f => f.key === conflict.key || f.xml_conflict_key === conflict.key);
        if (this.recoveryChoiceMissing(conflict, field)) missing.add(field?.label || conflict.label);
      }
      if (missing.size) return "Choices needed: " + [...missing].join(", ") + ".";
      if (this.error) return "Check the review error above before trying again.";
      if (this.choicesDirty) return "Click Update preview to check your choices.";
      return "Review the unresolved metadata before finishing recovery.";
    },
    conflictChoices: function () {
      var conflicts = this.preview ? this.preview.conflicts || [] : [];
      return !this.editor ? conflicts : this.recovery ? conflicts.filter(row => row.key.startsWith("series.")) : [];
    },
    reviewEndpoint: function () {
      return this.editor && !this.recovery ? endpoint.replace("/file-metadata", "/metadata-editor") : endpoint;
    },
    replacementUrl: function (action) {
      if (!this.preview || !Number.isSafeInteger(this.preview.issue_id)) return "#";
      return action === "search" ? recoverySearchUrl(this.preview.issue_id, fromHistory)
        : "/issues/" + this.preview.issue_id + "?replacement=import";
    },
    dismissReplacement: async function () {
      if (this.busy || !this.recovery || !this.preview || !this.preview.replacement_required) return;
      this.open = false;
      await this.$nextTick();
      var confirmed = await pbConfirm({ title: "Dismiss recovery?", message: "This removes the recovery notification. It does not fix or delete the incomplete file, change ownership, or blocklist the release.", confirmText: "Dismiss recovery" });
      if (!confirmed) {
        this.open = true;
        this.$nextTick(() => this.$refs.dialog.focus({ preventScroll: true }));
        return;
      }
      this.busy = true;
      try {
        await this.request(endpoint + "/dismiss", {});
        this.resolved = true;
        this.close();
      } catch (error) {
        this.error = error.message;
        this.open = true;
        this.$nextTick(() => this.$refs.dialog.focus({ preventScroll: true }));
      }
      finally { this.busy = false; }
    },
    loadPreview: async function (reset = true, editRecovery = this.editor) {
      if (this.busy) return;
      clearTimeout(this.timer);
      this.jobGeneration += 1;
      var generation = ++this.generation;
      this.busy = true; this.error = "";
      this.choicesDirty = true;
      var choices = reset ? {} : Object.assign({}, this.choices);
      if (reset && this.recovery && editRecovery && !this.editor) {
        Object.keys(this.choices).filter(key => key.startsWith("series.")).forEach(key => { choices[key] = this.choices[key]; });
      }
      if (reset && !this.recovery) { this.job = null; this.preview = null; this.editReceipt = null; this.sharedReview = null; }
      try {
        var edits = reset ? {} : this.editorEdits();
        var body = Object.keys(choices).length ? { choices: choices } : {};
        if (this.recovery && editRecovery) body.editor = { edits: edits };
        else if (this.recovery && !this.downloadReview && reset) body.offer_field_repair = true;
        else if (this.editor) body = this.sharedReview || { edits: edits };
        var data = await this.request(this.reviewEndpoint() + "/preview", body);
        if (this.disposed || generation !== this.generation) return;
        if (this.downloadReview && !this.confirmsDownloadChoices(choices, data.conflicts || [])) {
          throw new Error("The preview did not confirm your selected source and value. Update the preview again, or reopen the review if the file changed. Nothing was queued.");
        }
        this.preview = data; this.job = null;
        if (this.recovery) this.editor = !!(data.editor_fields && data.editor_fields.length);
        if (this.editor && reset) {
          this.initializeFields(data);
        }
        this.choices = {};
        (data.conflicts || []).forEach(conflict => { if (conflict.selected) this.choices[conflict.key] = conflict.selected; });
        this.choicesDirty = false;
      } catch (error) { if (generation === this.generation) this.error = error.message; }
      finally { if (!this.disposed) this.busy = false; }
    },
    write: async function () {
      if (this.busy || !this.canWrite() || this.active()) return;
      this.busy = true; this.error = "";
      let submittingEdit = false;
      try {
        var approval = { review_key: this.preview.review_key };
        if (this.downloadReview) {
          approval.expanded_bytes = this.preview.expanded_bytes;
          approval.limit_bytes = this.preview.limit_bytes;
        }
        if (this.editor && this.recovery) approval.editor = { edits: this.editorEdits() };
        else if (this.editor) Object.assign(approval, this.sharedReview || { edits: this.editorEdits() });
        if ((!this.editor || this.recovery) && Object.keys(this.choices).length) approval.choices = Object.assign({}, this.choices);
        if (this.editor && !this.recovery) {
          if (this.editReceipt?.key !== approval.review_key) {
            const bytes = crypto.getRandomValues(new Uint8Array(16));
            this.editReceipt = { key: approval.review_key, id: Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("") };
          }
          approval.request_id = this.editReceipt.id;
          this.jobGeneration += 1;
          submittingEdit = true;
        }
        var result = await this.request(this.reviewEndpoint() + "/write", approval);
        if (this.disposed) return;
        if (this.downloadReview) {
          this.close();
          showToast({ message: "Queued to finish post-processing.", level: "success" });
          htmx.trigger(document.body, "post-processing:refresh");
          return;
        }
        if (submittingEdit && (!result?.job_id || !result.state)) throw new Error("Missing job receipt.");
        if (submittingEdit) this.$dispatch("issue-file-metadata-accepted");
        this.jobGeneration += 1;
        this.job = { id: result.job_id, state: result.state, percent: 0, message: "Queued", error: null };
        await this.loadJob();
      } catch (error) {
        if (!this.disposed) {
          if (submittingEdit && (!error.status || error.status >= 500 || error.status === 408)) {
            this.unconfirmed = true; this.missingReceipt = false;
          } else this.error = error.message;
        }
      }
      finally {
        if (!this.disposed) {
          this.busy = false;
          if (this.unconfirmed) this.$nextTick(() => {
            if (this.open && this.unconfirmed) this.$refs.checkEdit?.focus();
          });
        }
      }
    },
    checkEdit: async function () {
      if (this.busy || !this.unconfirmed) return;
      this.busy = true; this.error = ""; this.missingReceipt = false;
      try { await this.loadJob(); }
      finally { if (!this.disposed) this.busy = false; }
    },
    reviewMissingEdit: async function () {
      if (this.busy || !this.unconfirmed || !this.missingReceipt) return;
      this.unconfirmed = false; this.missingReceipt = false;
      await this.loadPreview(false);
    },
    cancel: async function () {
      if (this.busy || !this.active()) return;
      this.busy = true;
      try { await this.request("/api/v1/utilities/jobs/" + this.job.id + "/cancel", {}); await this.loadJob(); }
      catch (error) { if (!this.disposed) this.error = error.message; }
      finally { if (!this.disposed) this.busy = false; }
    },
    trapFocus: function (event) {
      if (!this.open) return;
      var elements = Array.from(this.$refs.dialog.querySelectorAll('button:not([disabled]), input:not([disabled]), textarea:not([disabled]), a[href], [tabindex="0"]')).filter(el => el.getClientRects().length > 0);
      var first = elements[0], last = elements[elements.length - 1];
      if (!first) { event.preventDefault(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === this.$refs.dialog)) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && (document.activeElement === last || document.activeElement === this.$refs.dialog)) { event.preventDefault(); first.focus(); }
    },
  };
}
