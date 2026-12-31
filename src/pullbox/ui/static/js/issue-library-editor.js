/* Keep the existing comparison and XML review format at the editor boundary. */
function issueBylines() {
  const scope = role => role === "cover" || role.startsWith("cover ") ? "cover" : "issue";
  return {
    byline: null,
    creditRows(value = this.drafts.credits?.value) {
      const draft = this.drafts.credits;
      return (value || "").split("\n").filter(line => line.trim()).map(line => {
        const at = line.lastIndexOf("|");
        const name = (at < 0 ? line : line.slice(0, at)).trim();
        const roles = at < 0 ? [] : line.slice(at + 1).split(",").map(r => r.trim().toLowerCase()).filter(Boolean);
        const assigned = this.original.creator_options?.assigned || {};
        const id = Object.hasOwn(draft.profiles || {}, name) ? draft.profiles[name]
          : Object.hasOwn(assigned, name) ? assigned[name] : undefined;
        const fallback = this.original.creator_options?.stale?.includes(name) ? "stale" : "auto";
        return {name, roles, line, profile: id === null ? "local" : id ? String(id) : fallback};
      });
    },
    creditProfile(key) {
      return this.original?.creator_options?.profiles.find(p => String(p.id) === key);
    },
    profileChoices() {
      const options = [{value: "local", label: "Keep local"}];
      if (this.byline?.profile === "stale") options.push({value:"stale", label:"Review profile", disabled:true});
      if (this.byline?.index >= 0) options.push({value: "auto", label: "Automatic matching"});
      for (const p of this.original.creator_options?.profiles || []) {
        const alias = p.aliases.length ? " (" + p.aliases.join(", ") + ")" : "";
        options.push({value: String(p.id), label: p.name + alias + " · " + p.label + " · " + p.roles.join(", ")});
      }
      return options;
    },
    bylineRoleLabels() {
      return this.original?.creator_options?.roles || {};
    },
    creditFileNote(row) {
      const aliases = this.original.creator_options?.xml_aliases || {};
      const library = [], mapped = [];
      for (const role of row.roles) {
        if (Object.hasOwn(aliases, role)) mapped.push(role + " as " + aliases[role]);
        else if (!Object.hasOwn(this.bylineRoleLabels()[scope(role)] || {}, role)) library.push(role);
      }
      return [library.length ? "Library only: " + library.join(", ") + "." : "",
        mapped.length ? "MetronInfo: " + mapped.join("; ") + "." : ""].filter(Boolean).join(" ");
    },
    assistSuggestion(entry) {
      const hints = this.original?.creator_options?.role_suggestions || {};
      if (!entry || entry.profile !== "auto" || !Object.hasOwn(hints, entry.name)) return null;
      const hint = hints[entry.name];
      const partner = hint.role === "color assists" ? "colorist" : "inker";
      return entry.roles.length === 2 && entry.roles.includes("assistant") && entry.roles.includes(partner)
        ? {label: this.bylineRoleLabels().issue[hint.role], ...hint} : null;
    },
    useAssistRole() {
      const hint = this.assistSuggestion(this.byline);
      if (!hint) return;
      this.byline.roles = this.byline.roles.map(role => role === "assistant" ? hint.role : role);
      this.$nextTick(() => document.getElementById("credit-role")?.focus());
    },
    roleChoices(entry) {
      const roles = this.bylineRoleLabels()[entry.target] || {};
      return [{value: "", label: "Choose role", disabled: true},
        ...Object.entries(roles).map(([value, label]) => ({value, label, disabled: entry.roles.includes(value)}))];
    },
    pickCreditRole() {
      const entry = this.byline;
      if (entry.role && !entry.roles.includes(entry.role)) entry.roles.push(entry.role);
      entry.role = "";
    },
    startCredit(index) {
      const row = this.creditRows()[index];
      this.byline = {index, name: row?.name || "", profile: row?.profile || "local",
        roles: row?.roles || [], target: scope(row?.roles[0] || ""), role: ""};
      this.$nextTick(() => document.getElementById(index < 0 ? "credit-profile" : "credit-name")?.focus());
    },
    pickCreditProfile() {
      const p = this.creditProfile(this.byline.profile);
      if (!p) return;
      if (!this.byline.name.trim() || this.byline.name === this.byline.suggested) {
        this.byline.name = p.name;
        this.byline.suggested = p.name;
      }
      if (p.targets.length === 1) this.byline.target = p.targets[0];
    },
    creditProblem() {
      const entry = this.byline;
      if (!entry) return "";
      const name = entry.name.trim();
      if (!name || name.includes("|")) return "Enter a credited name without a vertical bar.";
      if (this.creditRows().some((r, i) => i !== entry.index && r.name.toLowerCase() === name.toLowerCase()))
        return "That name is already credited. Edit its roles or use a distinct name.";
      if (!entry.roles.length) return "Add at least one role.";
      if (entry.roles.join(", ").length > 100) return "These roles exceed the 100-character limit.";
      const original = this.creditRows(this.original.values.credits || "").find(row => row.name === name);
      if (entry.roles.some(r => !Object.hasOwn(this.bylineRoleLabels()[scope(r)], r) && !original?.roles.includes(r)))
        return "An unlisted role can only stay with its original credited name.";
      const p = this.creditProfile(entry.profile);
      if (entry.profile !== "auto" && this.original.creator_options?.identified?.includes(name))
        return "This name already identifies a creator. Keep automatic matching or use a distinct byline.";
      if (entry.profile !== "local" && entry.profile !== "auto" && (!p || entry.roles.some(r => !p.targets.includes(scope(r)))))
        return "Choose a profile verified for these targets or keep the credit local.";
      return "";
    },
    finishCredit(index = this.byline?.index) {
      this.byline = null;
      this.$nextTick(() => (document.getElementById("edit-credit-" + index) || document.getElementById("issue-editor-value-credits"))?.focus());
    },
    updateCredits(field, removeIndex = null) {
      if (this.busy || this.locked(field) || (removeIndex === null && this.creditProblem())) return;
      const rows = this.creditRows();
      const draft = this.drafts.credits;
      const profiles = new Map(Object.entries(draft.profiles || {}));
      const index = removeIndex ?? this.byline.index;
      if (index >= 0) profiles.delete(rows[index].name);
      const lines = rows.map(r => r.line);
      if (removeIndex !== null) lines.splice(index, 1);
      else {
        const name = this.byline.name.trim();
        const line = name + " | " + [...this.byline.roles].sort().join(", ");
        if (index < 0) lines.push(line);
        else lines[index] = line;
        const profile = this.byline.profile;
        profiles.set(name, profile === "local" ? null : profile === "auto" ? profile : Number(profile));
      }
      draft.value = lines.join("\n");
      this.directEdit(field);
      draft.profiles = Object.fromEntries(profiles);
      if (profiles.size) draft.source = "custom";
      this.finishCredit(index);
    },
  };
}

function issueCastEditor() {
  const key = text => text.trim().normalize("NFKC").toLowerCase().replace(/\s+/g, " ");
  return {
    castEdit: null,
    castRows() {
      const draft = this.drafts.characters;
      const view = this.original?.character_options;
      const options = new Map((view?.profiles || []).map(p => [String(p.id), p]));
      return (draft?.value || "").split("\n").filter(name => name.trim()).map(name => {
        const original = Object.hasOwn(view?.assigned || {}, name) ? view.assigned[name]
          : view?.stale.includes(name) ? "stale" : "auto";
        const selected = Object.hasOwn(draft.profiles || {}, name) ? draft.profiles[name] : original;
        const profile = selected === null ? "local" : String(selected);
        const automatic = Object.hasOwn(view?.automatic || {}, name) ? view.automatic[name] : null;
        const person = options.get(profile);
        const label = person?.label || (profile === "local" ? "Kept local"
          : profile === "stale" ? "Review lost link" : automatic ? "Matched automatically" : "");
        return {name, profile, label, group: person?.group || (profile === "auto" ? automatic : null)};
      });
    },
    characterChoices() {
      const options = [{value:"local", label:"Keep local"}];
      if (this.castEdit?.profile === "stale") options.push({value:"stale", label:"Review lost link", disabled:true});
      if (this.castEdit?.index >= 0) options.push({value:"auto", label:"Automatic matching"});
      for (const p of this.original.character_options?.profiles || []) {
        const aliases = p.aliases.length ? " (" + p.aliases.join(", ") + ")" : "";
        options.push({value:String(p.id), label:[p.name + aliases, p.label, p.roles.join(", ")].filter(Boolean).join(" · ")});
      }
      return options;
    },
    startCharacter(index) {
      const row = this.castRows()[index];
      this.castEdit = {index, name:row?.name || "", profile:row?.profile || "local"};
      this.$nextTick(() => document.getElementById(index < 0 ? "cast-profile" : "cast-name")?.focus());
    },
    selectedCharacter() {
      return this.original.character_options?.profiles.find(p => String(p.id) === this.castEdit?.profile);
    },
    pickCharacter() {
      const p = this.selectedCharacter(), entry = this.castEdit;
      if (p && (!entry.name.trim() || entry.name === entry.suggested)) {
        entry.name = entry.suggested = p.name;
      }
    },
    characterProblem() {
      const entry = this.castEdit;
      if (!entry) return "";
      const name = entry.name.trim();
      if (!name) return "Enter the name to show on this issue.";
      if (entry.profile === "stale") return "Choose a verified profile or keep the name local.";
      const others = this.castRows().filter((_, i) => i !== entry.index);
      if (others.some(r => key(r.name) === key(name))) return "Use a distinct name for each character.";
      if (entry.profile !== "auto" && this.original.character_options?.identified.includes(name))
        return "This name already has a provider ID. Keep automatic matching or use a distinct name.";
      const person = this.selectedCharacter();
      if (person && others.some(r => r.group === person.group)) return "This profile already belongs to another name on this issue.";
      return "";
    },
    finishCharacter(index = this.castEdit?.index) {
      this.castEdit = null;
      this.$nextTick(() => (document.getElementById("edit-character-" + index) || document.getElementById("issue-editor-value-characters"))?.focus());
    },
    updateCast(field, remove = null) {
      if (this.busy || this.locked(field) || (remove === null && this.characterProblem())) return;
      const draft = this.drafts.characters, names = this.castRows().map(row => row.name);
      const profiles = new Map(Object.entries(draft.profiles || {}));
      const index = remove ?? this.castEdit.index;
      if (index >= 0) profiles.delete(names[index]);
      if (remove !== null) names.splice(index, 1);
      else {
        const name = this.castEdit.name.trim(), id = this.castEdit.profile;
        if (index < 0) names.push(name);
        else names[index] = name;
        profiles.set(name, id === "local" ? null : id === "auto" ? "auto" : Number(id));
      }
      draft.value = names.join("\n");
      this.directEdit(field);
      draft.profiles = Object.fromEntries(profiles);
      if (profiles.size) draft.source = "custom";
      this.finishCharacter(index);
    },
  };
}

function issueSubjectEditor() {
  const normalize = value => value.trim().normalize("NFKC").toLowerCase().replace(/\s+/g, " ");
  const pair = row => [row.name.trim(), (row.designation || "").trim() || null];
  return {
    savedSubject(field, row) {
      const [name, designation] = pair(row);
      return this.original.subject_options?.[field.key]?.members.find(m =>
        m.name === name && m.designation === designation);
    },
    resetSubjects(field, draft) {
      const rows = field.row ? draft.value : (draft.value || "").split("\n").map(name => ({name}));
      draft.subjectRows = rows.map(entry => {
        const row = this.universeRow(entry);
        row.profile = this.savedSubject(field, row)?.profile || "local";
        return row;
      });
    },
    subjectOptions(field, row) {
      const options = [{value:"local", label:"Keep local"}];
      for (const p of this.original.subject_options?.[field.key]?.profiles || []) {
        const name = p.designation ? p.name + " (" + p.designation + ")" : p.name;
        options.push({value:p.key, label:name + " · " + p.label});
      }
      if (row.profile !== "local" && !options.some(o => o.value === row.profile))
        options.push({value:row.profile, label:"Review lost link", disabled:true});
      return options;
    },
    pickSubject(field, row) {
      const selected = this.original.subject_options[field.key].profiles.find(p => p.key === row.profile);
      if (selected && !row.name.trim()) {
        row.name = selected.name;
        if (!row.designation) row.designation = selected.designation || "";
      }
      this.changeSubjects(field);
    },
    renameSubject(field, row, property, value) {
      const original = this.savedSubject(field, row);
      row[property] = value;
      const saved = this.savedSubject(field, row);
      // A typed provider ID belongs to the exact name and designation, not its slot.
      if (original?.native || original?.identity_label === "Review lost link") row.profile = "local";
      if (saved?.native) row.profile = saved.profile;
      this.changeSubjects(field);
    },
    subjectProblem(field) {
      const draft = this.drafts[field.key];
      if (!draft?.subjectRows || draft.selection) return "";
      const names = new Set(), profiles = new Set();
      for (const row of draft.subjectRows) {
        const [name, designation] = pair(row);
        if (!name) {
          if (draft.subjectRows.length === 1 && !designation && row.profile === "local") continue;
          return "Enter a name for each row or remove the empty row.";
        }
        const key = JSON.stringify([normalize(name), normalize(designation || "")]);
        if (names.has(key)) return field.row ? "Use each name and designation only once." : "Use each name only once.";
        names.add(key);
        if (row.profile !== "local") {
          if (profiles.has(row.profile)) return "Use each identity only once on this issue.";
          profiles.add(row.profile);
        }
      }
      return "";
    },
    subjectChoices(field) {
      const choices = [];
      for (const row of this.drafts[field.key].subjectRows) {
        const [name, designation] = pair(row);
        const profile = row.profile === "local" ? null : row.profile;
        if (name && profile !== (this.savedSubject(field,row)?.profile ?? null))
          choices.push({name, designation, profile});
      }
      return choices;
    },
    changeSubjects(field) {
      const draft = this.drafts[field.key], rows = draft.subjectRows;
      draft.value = field.row ? rows.map(r => this.universeRow(r)) : rows.map(r => r.name.trim()).join("\n");
      draft.autoFilled = draft.combined = false;
      this.directEdit(field, false, true);
      if (this.subjectChoices(field).length) draft.source = "custom";
    },
    moveSubject(field, index, offset) {
      const rows = this.drafts[field.key].subjectRows;
      if (offset) this.moveEditorRow(rows, index, offset);
      else rows.splice(index, 1);
      this.changeSubjects(field);
      this.focusSubject(field, Math.min(index + offset, rows.length - 1));
    },
    addSubject(field) {
      const rows = this.drafts[field.key].subjectRows;
      rows.push({...this.universeRow(), profile:"local"});
      this.focusSubject(field, rows.length - 1);
    },
    focusSubject(field, index) {
      this.$nextTick(() => document.getElementById("subject-" + field.key + "-" + index)?.focus());
    },
  };
}

/* Both destinations use Save. Only a verified, expected XML plan can skip manual review. */
function issueLibraryEditor(id, managed, sync = {}) {
  const endpoint = "/api/v1/issues/" + id + "/metadata-editor";
  const controls = metadataEditorControls(endpoint, "issue");
  const bookFields = ["volume_designation", "volume_number"];
  const xml = issueEditorDraftState("issue-xml-");
  const definitions = [
    {key: "title", label: "Title", input_type: "text", max_length: 500},
    {key: "alternative_number", label: "Alternative issue number", input_type: "text", max_length: 255,
      reason: "A secondary issue number, including legacy numbering across series relaunches."},
    {key: "genres", label: "Genres", input_type: "textarea", max_length: 32767},
    {key: "keywords", label: "Keywords", input_type: "textarea", max_length: 32767,
      reason: "Library only. Enter one keyword per line. Commas stay part of the keyword."},
    {key: "page_count", label: "Catalog page count", input_type: "text", max_length: 12,
      reason: "Use up to three decimal places. Add ? for an uncertain count, for example 32.5?."},
    {key: "cover_date", label: "Cover date", input_type: "date"},
    {key: "publication_date", label: "Publication date", input_type: "text", max_length: 255,
      reason: "Library only. Enter YYYY, YYYY-MM, YYYY-MM-DD or the printed wording, such as December 2009."},
    {key: "store_date", label: "Store date", input_type: "date",
      reason: "Written to MetronInfo.xml only. The cover date is unchanged."},
    {key: "foc_date", label: "Final order cutoff", input_type: "date",
      reason: "Library only. The deadline for retailers to adjust orders. This does not schedule a download."},
    {key: "content_rating", label: "Content rating", input_type: "text", max_length: 128},
    {key: "imprint", label: "Imprint", input_type: "text", max_length: 255, seriesOverride: true,
      reason: "The publishing label for this issue. This does not change the series publisher."},
    {key: "indicia_publisher", label: "Indicia publisher", input_type: "text", max_length: 255,
      reason: "Library only. The publisher named in the legal notice inside this issue, not the series publisher."},
    {key: "cover_brands", label: "Cover brands", input_type: "textarea", max_length: 32767,
      reason: "Library only. Enter one brand or logo per line, in cover order."},
    {key: "distribution", label: "Distribution", input_type: "publication", seriesOverride: true,
      reason: "Leave unset to follow the series. Lock an empty value to prevent inheritance."},
    {key: "publication_type", label: "Publication type", input_type: "publication", physical: true},
    {key: "issue_designation", label: "Issue designation", input_type: "publication", physical: true},
    {key: "publication_edition", label: "Edition", input_type: "publication", physical: true},
    {key: "volume_designation", label: "Volume designation", input_type: "publication", physical: true,
      reason: "The label on this book. Both volume fields lock together."},
    {key: "volume_number", label: "Volume number", input_type: "number", physical: true,
      reason: "This book's number, not the series run or issue number."},
    {key: "publication_binding", label: "Binding", input_type: "publication", physical: true},
    {key: "construction", label: "Construction", input_type: "publication", physical: true},
    {key: "cover_color", label: "Cover color", input_type: "publication", physical: true},
    {key: "interior_color", label: "Interior color", input_type: "publication", physical: true,
      xmlKey: "issue.black_and_white"},
    {key: "cover_type", label: "Cover type", input_type: "publication", physical: true},
    {key: "paper_stock", label: "Paper stock", input_type: "publication", physical: true},
    {key: "dimensions", label: "Dimensions", input_type: "preset", physical: true,
      customLabel: "Custom measurements", customId: "issue-measurements"},
    {key: "publication_frequency", label: "Publication frequency", input_type: "preset", physical: true,
      customLabel: "Custom wording", customId: "issue-printed-frequency",
      reason: "Library only. Choose a schedule or enter the wording printed in this issue."},
    {key: "isbn", label: "ISBN", input_type: "text", max_length: 40},
    {key: "upc", label: "UPC", input_type: "text", max_length: 40},
    {key: "gtin", label: "GTIN", input_type: "text", max_length: 40},
    {key: "distributor_sku", label: "Distributor SKU", input_type: "text", max_length: 40,
      reason: "Library only. Enter the distributor's order code for this edition, not the retail barcode."},
    {key: "prices", label: "Cover prices", input_type: "textarea", max_length: 200000,
      reason: "One price per line, such as 3.99 USD or 4.99 CAD. For shared currencies, include the country for MetronInfo.xml, such as FR 4.99 EUR."},
    {key: "description", label: "Summary", input_type: "textarea", max_length: 200000},
    {key: "notes", label: "Notes", input_type: "textarea", max_length: 4096,
      reason: "Publication notes, not the story summary. File identity markers stay in their original XML document."},
    {key: "review", label: "Review", input_type: "textarea", max_length: 20000,
      reason: "Separate from the summary. Saving to the comic file includes this text in ComicInfo.xml."},
    {key: "credits", label: "Creator credits", input_type: "textarea", max_length: 200000,
      reason: "Choose the target before adding each role. Profile names and other issues stay unchanged."},
  ];
  const lineList = (key, label) => ({key, label, input_type: "textarea", reason: "One entry per line."});
  const appearances = [
    {...lineList("characters", "Characters"), castEditor: true,
      reason: "Names apply to this issue only. Provider profiles and story roles stay unchanged."},
    {key:"teams", label:"Teams", input_type:"textarea", subject:"Team"},
    {key:"locations", label:"Locations", input_type:"textarea", subject:"Location"},
    {key:"universes", label:"Universes", input_type:"universes", row:"universe", subject:"Universe"},
  ];
  const arcs = {key: "story_arcs", label: "Story arcs", input_type: "arcs", row: "arc",
    reason: "Editing these labels does not change tracked chapters or reading order."};
  const references = {key: "web_links", label: "Reference links", input_type: "links", row: "link"};
  const additional = [
    {key: "scan_information", label: "Scan information", input_type: "textarea"},
    {key: "community_rating", label: "Community rating", input_type: "text", decimal: true,
      reason: "Enter a score from 0 to 5 with up to two decimal places."},
    {...lineList("story_titles", "Story titles"),
      reason: "One title per line in reading order. Editing this list does not rename the issue or change indexed stories, credits or appearances."},
    lineList("reprints", "Reprints"),
  ];
  const appearanceKeys = new Set(appearances.map(field => field.key));
  const extraKeys = new Set(additional.map(field => field.key));
  // Do not compare or parse the formatted labels. Parentheses are valid in names.
  const rowSignature = (field, rows) => JSON.stringify(rows.map(row => {
    if (field.row === "link") return [row.url || "", !!row.primary];
    return [row.name || "", String(row.position ?? row.designation ?? "")];
  }));
  return {
    ...xml,
    ...controls,
    ...issueBylines(),
    ...issueCastEditor(),
    ...issueSubjectEditor(),
    rowsFor(field, rows) {
      const entries = rows?.length ? rows : [{}];
      return entries.map(row => this[field.row + "Row"](row));
    },
    rowValues(field, rows) {
      if (field.row === "arc") return this.arcValues(rows);
      if (field.row === "universe") return this.universeValues(rows);
      if (rows.some(row => !row.url.trim())) throw new Error("Enter a URL for each reference link.");
      return rows.map(row => ({url: row.url.trim(), primary: row.primary}));
    },
    choose(field, option) {
      if (option.priceOptions) {
        if (this.busy || this.locked(field) || field.read_only) return;
        this.expandedField = null;
        this.drafts.prices.pricePrompt = option.priceOptions;
        this.$nextTick(() => document.getElementById("locg-price-options")?.focus());
        return;
      }
      if (this.drafts[field.key]?.cleanup && !this.locked(field) && !this.busy) this.undoValue(field);
      if (field.row) option = {...option, value: this.rowsFor(field, option.rows)};
      controls.choose.call(this, field, option);
      if (field.input_type === "preset") this.syncPreset(field, this.drafts[field.key]);
      if (field.key === "content_rating" && !this.busy && !this.locked(field)) this.showRatingChoice(option);
    },
    confirmPrice(field, choice) {
      this.drafts.prices.pricePrompt = null;
      if (choice) {
        this.choose(field, {label: "LOCG", value: choice.value,
          selection: {source: "locg", proof: choice.proof}});
      } else {
        document.getElementById("compare-prices")?.focus();
      }
    },
    toggleProtection(field) {
      if (field.key === "prices") this.drafts.prices.pricePrompt = null;
      controls.toggleProtection.call(this, field);
      if (bookFields.includes(field.key)) {
        const other = this.fields().find(item => bookFields.includes(item.key) && item.key !== field.key);
        if (other && this.locked(other) !== this.locked(field)) controls.toggleProtection.call(this, other);
      }
    },
    bookNumberError() {
      const number = this.drafts.volume_number;
      const designation = this.drafts.volume_designation;
      if (!number || !designation) return "";
      if (number.badNumber || (number.value !== "" && !/^(?=\d{1,6}$)0*[1-9]\d*$/.test(number.value)))
        return "Enter a volume number from 1 to 999999 in Physical publication details.";
      if (!!designation.value !== (number.value !== ""))
        return "Set or clear both Volume designation and Volume number in Physical publication details.";
      return "";
    },
    primaryPage() {
      const draft = this.drafts.web_links;
      if (!draft || draft.value.some(row => row.primary)) return null;
      return draft.provider || this.original?.provider_links?.[0]?.namespace;
    },
    choosePage(field, provider) {
      const draft = this.drafts.web_links;
      draft.provider = provider;
      for (const row of draft.value) row.primary = false;
      this.updateRows(field);
    },
    updateRows(field) {
      const draft = this.drafts[field.key];
      const rows = draft.value;
      const saved = this.original.structured?.[field.key] || [];
      const empty = !rows.length || (rows.length === 1 && !rows[0].url && !rows[0].primary
        && !rows[0].name && !rows[0].position && !rows[0].designation);
      draft.source = empty ? (saved.length ? "clear" : "unchanged")
        : rowSignature(field, rows) === rowSignature(field, saved) ? "unchanged" : "custom";
      if (field.row === "link") {
        if (rows.some(row => row.primary)) draft.provider = null;
        if (draft.source === "unchanged" && draft.provider !== (this.original.primary_provider || null))
          draft.source = "library";
      }
      draft.selection = draft.selectionLabel = null;
    },
    initialDraft(field) {
      const draft = controls.initialDraft.call(this, field);
      if (field.input_type === "preset") this.syncPreset(field, draft);
      if (field.row) draft.value = this.rowsFor(field, this.original.structured?.[field.key]);
      if (field.subject) this.resetSubjects(field, draft);
      if (field.row === "link") draft.provider = this.original.primary_provider || null;
      return draft;
    },
    syncPreset(field, draft) {
      const custom = draft.value && !field.options.some(option => option.value === draft.value);
      draft.preset = custom ? "custom" : draft.value;
      draft.customText = custom ? draft.value : "";
    },
    presetOptions(field) {
      return [...this.valueOptions(field), {value: "custom", label: field.customLabel}];
    },
    selectPreset(field) {
      const draft = this.drafts[field.key];
      draft.value = draft.preset === "custom" ? draft.customText : draft.preset;
      this.directEdit(field);
      if (draft.preset === "custom") this.$nextTick(() => document.getElementById(field.customId)?.focus());
    },
    presetError() {
      const missing = draft => draft?.preset === "custom" && !draft.value.trim();
      if (missing(this.drafts.dimensions)) return "Enter the width and height in Physical publication details, or choose another size.";
      if (missing(this.drafts.publication_frequency)) return "Enter the printed frequency in Physical publication details, or choose a schedule.";
      return "";
    },
    directEdit(field, badNumber = false, fromRows = false) {
      const draft = this.drafts[field.key];
      if (field.subject && !fromRows) this.resetSubjects(field, draft);
      if (field.castEditor) {
        delete draft.profiles;
        this.castEdit = null;
      }
      if (field.key === "credits") {
        draft.profiles = {};
        this.byline = null;
      }
      if (draft.preset === "custom") draft.customText = draft.value;
      if (field.key === "prices") this.drafts.prices.pricePrompt = null;
      if (field.row) return this.updateRows(field);
      controls.directEdit.call(this, field, badNumber);
      if (this.drafts[field.key].cleanup) {
        this.drafts.notes.cleanup = false;
        this.drafts.description.cleanup = false;
      }
      if (["isbn", "upc"].includes(field.key) && this.drafts.gtin?.source === field.key && !this.drafts[field.key].value)
        this.drafts.gtin = this.initialDraft(this.fields().find(f => f.key === "gtin"));
      this.drafts[field.key].autoFilled = false;
      this.drafts[field.key].combined = false;
      if (field.key === "content_rating") this.drafts.content_rating.originalLabel = null;
    },
    undoValue(field) {
      if (this.drafts[field.key].cleanup) {
        const other = this.fields().find(f => f.key === (field.key === "notes" ? "description" : "notes"));
        if (!this.locked(other)) controls.undoValue.call(this, other);
        else this.drafts[other.key].cleanup = false;
      }
      controls.undoValue.call(this, field);
    },
    ratingLabel(text) {
      const key = text?.trim().toLowerCase();
      if (key === "unknown") return "Unknown";
      const aliases = this.original?.rating_aliases;
      return aliases && Object.hasOwn(aliases, key) ? aliases[key] : text;
    },
    ratingClass(value) {
      // The server retains an explicit classification while the saved wording is unchanged.
      return (value === this.original.values.content_rating && this.original.confirmed_classification)
        || this.ratingLabel(value);
    },
    ratingGroups(row) {
      const groups = new Map();
      const providers = this.providerChoices("content_rating").map(o => ({
        source: o.key, label: o.label, value: o.value,
      }));
      // Keep the library wording first, then a signed file choice, then provider evidence.
      for (const option of [...row.options, ...providers]) {
        const rating = this.ratingClass(option.value);
        const existing = groups.get(rating);
        let label = this.conflictLabel(row, option);
        if (option.source === "library") {
          const origin = this.savedSourceLabel("content_rating");
          if (origin && origin !== "None" && origin !== label) label += " (" + origin + ")";
        }
        if (option.value !== rating) label += ": " + option.value;
        if (!existing) {
          groups.set(rating, {...option, rating, supporters: [label], sources: [option.source]});
        } else {
          existing.supporters.push(label);
          existing.sources.push(option.source);
          if (existing.selectable === false && option.selectable !== false)
            Object.assign(existing, option, {selectable: true});
        }
      }
      return Array.from(groups.values());
    },
    showRatingChoice(option) {
      // A source proof covers the literal label, not its normalized display text.
      const draft = this.drafts.content_rating;
      draft.originalLabel = option.value;
      draft.value = this.ratingLabel(option.value);
    },
    fileRatings() {
      const draft = this.drafts.content_rating;
      if (this.mode !== "file" || !draft || ["unchanged", "reset"].includes(draft.source)) return null;
      if (draft.source === "clear") return [null, null];
      const key = this.ratingClass(draft.originalLabel ?? (draft.source === "library"
        ? this.original.values.content_rating : draft.value));
      const labels = this.original?.classification_labels?.[key];
      return Array.isArray(labels) ? labels : null;
    },
    ratingOutcome(row, index) {
      const name = index ? "MetronInfo.xml" : "ComicInfo.xml";
      const before = row.options.find(o => o.source === name)?.value;
      const pair = this.fileRatings();
      if (!pair) return name + ": Unchanged";
      return name + ": " + (pair[index] ?? (before ? "Remove " + before : "Not set"));
    },
    reviewedRating(index) {
      const result = this.preview?.rating_result;
      const label = result ? (index ? result.metroninfo : result.comicinfo) : this.fileRatings()?.[index];
      return (index ? "MetronInfo.xml: " : "ComicInfo.xml: ") + (label ?? "Not set");
    },
    previewProtected(field) {
      if (field.key === "content_rating" && this.preview?.rating_result)
        return this.preview.rating_result.protected;
      return this.locked(field) || (field.key === "gtin" && this.projectingBarcode());
    },
    original: null, saving: false, stale: false, mode: "library", file: null,
    numberChoice: "",
    copyPreview: null, copyChoices: {},
    seriesChoices: {}, physicalOpen: false, overridesOpen: false, additionalOpen: false, showIds: false, removePublisherId: false,
    confirmIdRemoval: false,
    fileBusy: false, fileError: "", preview: null, review: null, choicesDirty: false,
    destroy() { this.disposed = true; this.generation++; this.sourceGeneration++; },
    resetDraft() {
      this.castEdit = null;
      this.byline = null;
      this.numberChoice = "";
      this.original = null; this.drafts = {}; this.error = ""; this.stale = false;
      this.file = null; this.fileBusy = false; this.fileError = ""; this.mode = managed && sync.comics ? "file" : "library";
      this.preview = null; this.review = null;
      this.seriesChoices = {};
      this.copyPreview = null; this.copyChoices = {};
      this.removePublisherId = false;
      this.confirmIdRemoval = false;
      this.physicalOpen = false; this.overridesOpen = false;
      this.additionalOpen = false; this.showIds = false; this.choicesDirty = false;
    },
    dismiss() { this.dismissEditor(); },
    showEditor() { this.review = null; this.preview = this.file; this.navigate("editor"); },
    canSaveLibraryInstead() {
      return this.mode === "file" && !this.busy && !this.fileBusy && !this.fileChoiceCount() && !this.projectingBarcode()
        && (this.fileError || this.copyPreview || this.file?.provider_ids?.length || this.file?.conflicts?.length || this.file?.converts_to_cbz
          || this.file?.rating_confirmation || this.preview?.rating_confirmation || this.error);
    },
    comparingCopies() { return this.mode === "file" && !!this.file?.comicinfo_copies; },
    copySourceLabel(source) {
      return {first: "First list", second: "Second list", combine: "Combine"}[source];
    },
    missingCopies() {
      return (this.file?.comicinfo_copies?.conflicts || []).filter(row => !this.copyChoices[row.field]);
    },
    mergeSelection() {
      return {digest: this.copyPreview.comicinfo_copies.digest, choices: {...this.copyChoices}};
    },
    compareAgain() {
      if (this.busy || this.editorDirty()) return;
      this.switchMode("library");
      this.file = this.preview = this.copyPreview;
      this.switchMode("file");
      this.navigate("editor");
    },
    async continueCopies() {
      const generation = this.generation;
      this.busy = true; this.error = "";
      try {
        const data = await this.request(endpoint + "/preview", {
          library_revision: this.original.revision, edits: {}, comicinfo_merge: this.mergeSelection(),
        });
        if (generation !== this.generation || !this.open) return;
        this.file = this.preview = data;
        this.syncFills();
        this.navigate("editor");
      } catch (error) {
        if (generation === this.generation) this.error = error.message;
      } finally { this.busy = false; }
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
        if (draft.source !== "unchanged" || draft.badNumber) continue;
        // A proven formatting repair can restore an existing, untouched Summary.
        const summaryRepair = key === "description" && draft.value === field.current;
        if ((draft.value || field.current) && !field.inherited && !summaryRepair) continue;
        const choice = this.choices(field).find(item => item.key === row.fill_source);
        if (!choice?.selection?.proof) continue;
        this.directEditFromSource(field, choice);
        draft.autoFilled = true;
      }
    },
    filledFields() {
      const fills = this.fields().filter(field => this.drafts[field.key]?.autoFilled)
        .map(field => field.label + " from " + this.drafts[field.key].selectionLabel);
      const repair = this.mode === "file" && this.file?.verified_repair;
      if (repair === "summary_note" && !this.changes().some(f => ["description", "notes"].includes(f.key)))
        fills.push("Library Summary kept; on-sale citation preserved in Notes.");
      if (repair === "mature_rating" && !this.changes().some(f => f.key === "content_rating"))
        fills.push("Mature 17+ from ComicInfo.xml; Mature in MetronInfo.xml.");
      if (repair === "embedded_rating" && !this.changes().some(f => f.key === "content_rating")) {
        const rating = this.file.editor_fields.find(row => row.key === "issue.content_rating");
        if (rating?.proposed) fills.push("Content rating: " + rating.proposed + " from ComicInfo.xml.");
      }
      if (this.mode === "file" && this.file?.credit_additions?.length && !this.changes().some(f => f.key === "credits"))
        fills.push("Creator credits from the library: " + this.file.credit_additions.join("; ") + ".");
      if (this.mode === "file" && this.file?.verified_credit_additions?.length && !this.changes().some(f => f.key === "credits"))
        fills.push("Verified creator credits from ComicInfo.xml: " + this.file.verified_credit_additions.join("; ") + ".");
      return fills;
    },
    switchMode(mode) {
      this.mode = mode;
      this.error = "";
      this.syncFills();
    },
    scalarGroups(row) {
      const groups = new Map();
      for (const option of row.options) {
        const canonical = row.options.find(o => o.source === option.equivalent_to) || option;
        const label = this.conflictLabel(row, option)
          + (option.value !== canonical.value ? " (" + option.value + ")" : "");
        let group = groups.get(canonical.value);
        if (!group) {
          group = {...canonical, sources: [], labels: []};
          groups.set(canonical.value, group);
        }
        // Keep the actual selectable source and signed value, not the displayed alias.
        if (group.selectable === false && canonical.selectable !== false)
          Object.assign(group, canonical, {selectable: true});
        group.sources.push(option.source);
        group.labels.push(label);
        group.label = group.labels.join(", ");
      }
      return Array.from(groups.values());
    },
    scalarResults() {
      const labels = {"issue.description": "Summary", "issue.cover_date": "Cover date", "series.publisher": "Publisher"};
      const results = [];
      for (const [key, values] of Object.entries(this.preview?.scalar_results || {})) {
        const groups = new Map();
        for (const [name, value] of [["Library", values.library], ["ComicInfo.xml", values.comicinfo], ["MetronInfo.xml", values.metroninfo]]) {
          if (!groups.has(value)) groups.set(value, []);
          groups.get(value).push(name);
        }
        for (const [value, names] of groups) {
          const sources = names.length > 1 ? names.slice(0, -1).join(", ") + " and " + names.at(-1) : names[0];
          results.push({label: labels[key] + ": " + sources, value: value ?? "Not set"});
        }
      }
      return results;
    },
    scalarImpact(row) {
      if (!this.resolved(row) || this.screen !== "editor") return "";
      if (row.key === "series.publisher") return "Both XML files will use this publisher. The shared series will not change.";
      if (row.key === "issue.description" && this.selectedConflict(row) === "cleanup")
        return "The library and both XML files will use the cleaned-up Summary and Notes.";
      if (row.summary_cleanup)
        return "The library and both XML files will use this Summary. Extra text from other versions will not move into Notes.";
      if (["issue.description", "issue.cover_date"].includes(row.key))
        return "The library and both XML files will use this " + row.label + ".";
      return "";
    },
    conflictOptions(row) {
      const options = ["issue.description", "issue.cover_date", "series.publisher"].includes(row.key)
        ? this.scalarGroups(row) : (row.options || []);
      if (row.key === "xml.AgeRating") return this.ratingGroups(row);
      if (row.summary_cleanup) {
        const existing = options.filter(o => o.source !== "library" || this.original?.values?.description);
        return [...existing, {source: "cleanup", value: row.summary_cleanup.summary}];
      }
      return row.combined_value ? [...options, {source: "combine", value: row.combined_value}] : options;
    },
    conflictLabel(row, option) {
      if (option.rating) return option.rating;
      if (option.label) return option.label;
      if (option.source === "library") return "Library";
      if (option.source === "cleanup") return "Cleaned-up Summary";
      if (option.source === "combine" && row.key === "xml.Locations") return "Cleaned-up Locations";
      if (option.source === "combine") return row.suggest_combine ? "Combine (suggested)" : "Combine";
      return option.source;
    },
    creditWarning(row) {
      if (this.mode !== "file") return "";
      const losses = row
        ? row.options.find(o => o.source === this.selectedConflict(row))?.credit_removals
        : this.preview?.credit_removals;
      return losses?.length ? "This would remove creator credits: " + losses.join("; ") + "." : "";
    },
    pendingChoices() {
      if (this.mode !== "file" || this.screen !== "editor") return [];
      return [...this.issueConflicts(), ...this.seriesConflicts()].filter(row => !this.resolved(row)
        && (row.key.startsWith("series.") || this.drafts[this.conflictField(row)]) && this.conflictOptions(row).length);
    },
    changeStatus() {
      if (this.original?.number_conflict)
        return this.numberChoice ? "Only the library will change." : "Choose which number to keep.";
      if (this.comparingCopies()) {
        const missing = this.missingCopies().map(row => row.field);
        return missing.length ? "The following fields require resolution: " + missing.join(", ") + "."
          : "Ready to compare with the library. Nothing has been saved.";
      }
      if (this.review?.remove_provider_id) return "Confirm the ID to remove from this comic.";
      if (this.review?.correct_provider_id) return "Review the provider ID before writing.";
      if (this.mode === "file" && this.file?.provider_ids?.length) return "Review provider IDs before syncing this comic.";
      const numberError = this.bookNumberError();
      if (numberError) return numberError;
      const presetError = this.presetError();
      if (presetError) return presetError;
      const hidden = this.hiddenSelections();
      if (hidden.length) return hidden.map(f => f.label).join(", ") +
        (hidden.length === 1 ? " is pending." : " are pending.") + " Expand Additional file fields to review before saving.";
      const pending = this.pendingChoices();
      if (pending.length) return "The following fields require resolution: " + pending.map(row => this.conflictTitle(row)).join(", ") + ".";
      return this.syncOnly() ? "Review file changes before writing." : this.changeLabel(this.changes().length + this.fileChoiceCount());
    },
    resolved(row) {
      const source = this.selectedConflict(row);
      return !!source && source !== "unchanged";
    },
    conflictField(row) {
      if (row.key === "xml.AgeRating") return "content_rating";
      if (row.key === "xml.BlackAndWhite" || row.key === "issue.black_and_white") return "interior_color";
      const match = this.file?.editor_fields?.find(field => field.key === row.key || field.xml_conflict_key === row.key);
      return (match?.key || row.key).replace(/^issue\./, "");
    },
    selectedConflict(row) {
      if (row.key.startsWith("series.")) return this.seriesChoices[row.key];
      const key = this.conflictField(row);
      const draft = this.drafts[key];
      if (draft?.cleanup) return "cleanup";
      if (draft?.combined) return "combine";
      if (row.key === "xml.Stories" && draft?.source === "clear" && !this.original.values.story_titles?.length)
        return "library";
      return draft?.selection?.source || draft?.source;
    },
    conflictChecked(row, option) {
      const source = this.selectedConflict(row);
      return option.sources ? option.sources.includes(source) : source === option.source;
    },
    selectConflict(row, option) {
      if (this.busy || option.selectable === false) return;
      if (row.key.startsWith("series.")) {
        this.seriesChoices[row.key] = option.source;
        return;
      }
      const key = this.conflictField(row);
      const field = this.fields().find(f => f.key === key);
      if (!field) return;
      if (option.source === "cleanup") {
        if (!this.selectableConflict(row, option)) return;
        const notes = this.fields().find(f => f.key === "notes");
        const original = this.choices(field).find(item => ["ComicInfo.xml", "MetronInfo.xml"].includes(item.key)
          && item.selection?.proof && item.value === option.value);
        if (field.current === option.value) {
          this.drafts[key] = {...this.initialDraft(field), protection: this.drafts[key].protection, source: "library"};
        } else {
          this.directEditFromSource(field, original || {value: option.value, label: "Cleaned-up Summary", selection: null});
        }
        this.directEditFromSource(notes, {value: row.summary_cleanup.notes, label: "Notes after cleanup", selection: null});
        this.drafts.description.cleanup = true;
        this.drafts.notes.cleanup = true;
        return;
      }
      if (this.drafts[key].cleanup) this.undoValue(field);
      const draft = this.drafts[key];
      if (option.source === "library") {
        this.drafts[key] = {...this.initialDraft(field), protection: draft.protection,
          source: field.current ? "library" : "clear"};
      } else {
        if (option.source === "combine" && row.combined_value && this.selectableConflict(row, option)) {
          this.directEditFromSource(field, {value: row.combined_value, label: this.conflictLabel(row, option), selection: null});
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
      draft.value = field.row ? this.rowsFor(field, option.rows) : option.value;
      this.directEdit(field);
      draft.source = "custom"; draft.selection = option.selection; draft.selectionLabel = option.label;
      if (field.key === "content_rating") this.showRatingChoice(option);
    },
    selectableConflict(row, option) {
      if (option.selectable === false) return false;
      if (row.key.startsWith("series.")) return true;
      const key = this.conflictField(row);
      const field = this.fields().find(f => f.key === key);
      if (!field || field.read_only) return false;
      if (option.source === "cleanup") {
        const notes = this.fields().find(f => f.key === "notes");
        return !!row.summary_cleanup && !this.locked(field) && !this.locked(notes)
          && (this.drafts.notes.source === "unchanged" || !!this.drafts.notes.cleanup);
      }
      if (option.source === "combine")
        return !!row.combined_value && !this.locked(field);
      return option.source === "library" || (!this.locked(field) && this.choices(field).some(c => c.key === option.source));
    },
    conflictTitle(row) {
      return this.conflictField(row) === "interior_color" ? "Interior color" : row.label;
    },
    interiorChoice(option) {
      return option.source === "library" ? this.original.values.interior_color
        : this.original.comicinfo_colors?.[option.value];
    },
    conflictValue(row, option) {
      if (option.supporters) return option.supporters.join("\n");
      if (row.key === "xml.Stories" && option.source === "library" && !option.value)
        return "Keep this list empty and remove the file's story titles.";
      if (this.conflictField(row) === "interior_color")
        return this.original.publication_options.interior_color[this.interiorChoice(option)] || option.value;
      return row.key === "series.series_type" && option.value === "standard" ? "Single Issue" : option.value;
    },
    fileChoiceCount() {
      return Object.keys(this.seriesChoices).length;
    },
    syncOnly() {
      return this.mode === "file" && !!this.file && !this.file.unchanged && !this.changes().length;
    },
    extraField(key) { return extraKeys.has(key); },
    unavailableOptions(key) {
      const row = this.file?.editor_fields?.find(item => item.key === "issue." + key);
      return (row?.options || []).filter(option => option.selectable === false);
    },
    hasExtraChanges() {
      return this.changes().some(field => field.requiresFileReview);
    },
    hiddenSelections() {
      if (this.additionalOpen) return [];
      return this.changes().filter(field => field.additional && !this.drafts[field.key].autoFilled
        && !this.issueConflicts().some(row => field.key === this.conflictField(row)
          && this.conflictOptions(row).some(o => o.source === this.selectedConflict(row))));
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
    canApply() {
      if (this.busy || this.choicesDirty || !this.preview?.ready || !this.preview.editor_changed || !this.review) return false;
      if (this.preview.publisher_id_removal && !this.removePublisherId) return false;
      if (this.review.remove_provider_id) return this.confirmIdRemoval && this.preview.provider_ids?.[0]?.removable
        && !this.hasUnsavedChanges() && this.sameFile(this.preview);
      if (this.review.correct_provider_id) return !this.hasUnsavedChanges() && this.sameFile(this.preview);
      try { return JSON.stringify(this.payload()) === JSON.stringify(this.review); }
      catch { return false; }
    },
    fields() {
      if (!this.original) return [];
      const fields = [...definitions, ...appearances, arcs, references, ...additional];
      const xmlFields = new Map((this.file?.editor_fields || []).map(row => [row.key, row]));
      return fields.filter(field => !["publication", "preset"].includes(field.input_type)
        || this.original.publication_options?.[field.key]).map(field => {
        const row = xmlFields.get(field.xmlKey || "issue." + field.key);
        const isExtra = extraKeys.has(field.key);
        const appearance = appearanceKeys.has(field.key);
        const reviewed = isExtra || appearance || !!field.row || field.key === "interior_color";
        const inFile = this.mode === "file" && row;
        const values = this.original.flag_choices?.[field.key];
        const saved = this.original.values[field.key] ?? "";
        const inherited = field.input_type === "publication"
          ? this.original.inherited_codes?.[field.key] : this.original.inherited_values?.[field.key];
        const current = saved || inherited || "";
        const multiple = !current && ["distribution", "publication_edition"].includes(field.key)
          && this.original.publication_notes?.[field.key];
        return {
          ...field, appearance, additional: isExtra, editable: true, can_clear: !multiple,
          requiresFileReview: reviewed,
          read_only: !!(inFile && reviewed && (!row.editable || row.reset_only)),
          reset_only: !!(inFile && row.reset_only),
          primary_link_locked: !!(inFile && row.primary_link_locked),
          reason: (inFile && reviewed && (!field.physical || !row.editable) && row.reason) || this.original.publication_notes?.[field.key] || field.reason,
          options: field.input_type === "publication" || field.input_type === "preset"
            ? Object.entries(this.original.publication_options[field.key]).map(([value, label]) => ({value, label}))
            : (values || []).map(value => ({value, label: value})),
          current: field.key === "content_rating" ? this.ratingLabel(current) : current,
          current_source_label: this.savedSourceLabel(field.key),
          inherited: !saved && !!inherited,
          overridden: this.original.protected_fields.includes(field.key),
        };
      });
    },
    savedSourceLabel(key) {
      const label = this.original.source_labels[key];
      if (key === "web_links" && this.original.provider_links?.length)
        return this.original.structured?.web_links?.length ? "Verified providers and custom links" : "Verified providers";
      const count = this.original.community_rating_count;
      if (key !== "community_rating" || !count || !label) return label;
      return label + " (" + count + (count === 1 ? " vote)" : " votes)");
    },
    chapterTotal(entry) {
      const saved = this.original?.structured?.story_arcs?.find(row =>
        row.name === entry.name && String(row.position) === entry.position);
      return saved && this.original.arc_totals?.[entry.name];
    },
    crossoverLabels() {
      const library = this.original?.values || {};
      const embedded = key => this.file?.editor_fields?.find(row => row.key === "issue." + key)
        ?.options?.find(option => option.source === "ComicInfo.xml" && option.selectable !== false)?.value;
      const labels = [];
      for (const [source, read] of [["Library", key => library[key]], ["ComicInfo.xml", embedded]]) {
        const name = read("alternate_series"), number = read("alternate_number"), total = read("alternate_count");
        if (!name && !number && !total) continue;
        const label = [name, number && "#" + number, total && total !== "-1" && "of " + total].filter(Boolean).join(" ");
        if (!label || labels.some(item => item.label === label)) continue;
        const compatible = name && !name.includes(",") && (!number || /^[1-9][0-9]{0,9}$/.test(number));
        labels.push({source, label, rows: compatible ? [{name, position: number ? Number(number) : null}] : null});
      }
      return labels;
    },
    choices(field) {
      const row = this.file?.editor_fields?.find(item => item.key === (field.xmlKey || "issue." + field.key));
      const choices = this.providerChoices(field.key).filter(option => !field.row || option.rows?.length);
      if (field.input_type === "publication") {
        for (const option of choices) option.displayValue = this.original.publication_options[field.key][option.value];
      }
      if (field.key === "prices") {
        const priceOptions = this.compared.find(provider => provider.source === "locg")?.price_options;
        if (priceOptions) choices.push({key: "locg", label: "LOCG", priceOptions,
          displayValue: priceOptions.display + " (choose country and currency)"});
      }
      for (const option of row?.options || []) {
        if (!option.value || option.selectable === false) continue;
        if (field.row && !option.rows?.length) continue;
        const value = field.key === "interior_color" ? this.interiorChoice(option) : option.value;
        if (!value) continue;
        const displayValue = this.original.publication_options?.[field.key]?.[value] || value;
        if (option.source === "library") {
          if (row.differs && this.mode === "file")
            choices.push({key: "library", label: "Library", value, rows: option.rows, library: true, displayValue});
        } else {
          choices.push({
            key: option.source, label: option.source, value, rows: option.rows, displayValue,
            selection: option.proof ? {source: option.source, proof: option.proof,
              ...(option.rating_count != null ? {rating_count: option.rating_count} : {})} : null,
          });
        }
      }
      if (field.key === "alternative_number" && this.original.summary_legacy_number
          && this.drafts.description?.source === "unchanged" && !this.locked(field)) {
        const value = this.original.summary_legacy_number;
        if (!choices.some(option => option.value === value))
          choices.push({key: "summary-legacy", label: "Legacy number from Summary", value, displayValue: value});
      }
      if (field.key === "story_arcs") {
        for (const {source, label, rows} of this.crossoverLabels()) {
          if (rows) choices.push({key: "crossover:" + source, label: source + " crossover", rows,
            displayValue: label, value: label});
        }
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
      return !!Object.keys(this.copyChoices).length || this.editorDirty();
    },
    editorDirty() {
      if (this.byline || this.castEdit) return true;
      if (this.original?.number_conflict) return !!this.numberChoice;
      return !!this.fileChoiceCount() || this.changes().some(field =>
        !this.drafts[field.key].autoFilled || this.locked(field) !== field.overridden);
    },
    canSave() {
      if (this.byline || this.castEdit) return false;
      if (this.original?.number_conflict)
        return !!this.numberChoice && !this.busy && !this.stale && !this.confirmingDiscard;
      if (this.comparingCopies()) return !this.busy && !this.confirmingDiscard && !this.missingCopies().length;
      if (appearances.some(f => f.subject && this.subjectProblem(f))) return false;
      if (this.mode === "file" && this.file?.provider_ids?.length) return false;
      return !this.busy && !this.stale && !this.confirmingDiscard && !this.drafts.prices?.pricePrompt
        && !this.bookNumberError() && !this.presetError() && !this.hiddenSelections().length && !this.pendingChoices().length
        && (this.mode === "file" ? !!this.file && (this.changes().length || this.fileChoiceCount() || !this.file.unchanged)
          : !!this.changes().length && !this.fileChoiceCount())
        && !this.changes().some(field => this.drafts[field.key].badNumber);
    },
    payload() {
      if (this.original?.number_conflict)
        return {library_revision: this.original.revision, number_choice: this.numberChoice};
      const edits = {};
      for (const field of this.changes()) {
        const draft = this.drafts[field.key];
        const protect = this.locked(field);
        let source = draft.source;
        const pin = field.inherited && source === "unchanged" && protect;
        if (pin) source = "custom";
        if (source === "unchanged") source = !protect ? "reset" : field.current ? "library" : "clear";
        if (field.key === "story_arcs" && this.original.inherited_arcs && source === "library" && protect)
          source = "custom";
        edits[field.key] = field.key === "gtin" && this.projectingBarcode() ? {source} : {source, protect};
        if (field.row === "link" && draft.provider !== (this.original.primary_provider || null))
          edits.web_links.primary_provider = draft.provider || "auto";
        if (source === "custom") {
          if (pin) edits[field.key].pin_inherited = true;
          edits[field.key].value = field.row ? this.rowValues(field, draft.value) : String(draft.originalLabel ?? draft.value);
          if (draft.selection) edits[field.key].selection = draft.selection;
          if (field.subject && !draft.selection && this.original.subject_options?.[field.key]) {
            const choices = this.subjectChoices(field);
            if (choices.length) edits[field.key].subjects = {revision:this.original.subject_options[field.key].revision, choices};
          }
          if (field.key === "credits" && draft.profiles && this.original.creator_options && !draft.selection)
            edits.credits.billing = {revision: this.original.creator_options.revision, profiles: draft.profiles};
          if (field.castEditor && draft.profiles && this.original.character_options && !draft.selection)
            edits.characters.cast = {revision: this.original.character_options.revision, profiles: draft.profiles};
        }
      }
      // Bind an unchanged partner to the saved book, never to the parent series volume.
      if (bookFields.some(key => edits[key])) {
        for (const key of bookFields) {
          if (!edits[key]) edits[key] = {source: "library", protect: this.original.protected_fields.includes(key)};
        }
      }
      const body = {edits, library_revision: this.original.revision};
      if (this.mode === "file") {
        if (Object.keys(this.seriesChoices).length) {
          body.series_choices = {...this.seriesChoices};
        }
        if (!Object.keys(edits).length) body.sync_file = true;
        if (this.copyPreview) body.comicinfo_merge = this.mergeSelection();
        if (body.comicinfo_merge || body.sync_file || body.series_choices || this.file?.optional_summary || this.projectingBarcode() || this.hasExtraChanges()
            || this.drafts.content_rating?.source !== "unchanged"
            || Object.values(this.drafts).some(d => d.autoFilled || d.combined || d.cleanup))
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
        if (data.number_conflict) {
          this.mode = "library";
          return;
        }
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
          if (data.comicinfo_copies) this.copyPreview = data;
          this.syncFills();
        }
      } catch (error) {
        if (original === this.original && this.open) this.fileError = error.message;
      } finally { if (original === this.original) this.fileBusy = false; }
    },
    idLabel(row) {
      return {gcd: "GCD", metron: "Metron", comicvine: "Comic Vine", locg: "LOCG"}[row.namespace] || row.namespace;
    },
    compareId(row) {
      if (this.busy || this.hasUnsavedChanges()) return;
      this.dismiss();
      this.$nextTick(() => window.dispatchEvent(new CustomEvent("compare-issue-provider", {
        detail: {id, namespace: row.namespace, embedded: row.embedded},
      })));
    },
    async previewIdCorrection(remove = false) {
      if (this.busy || this.hasUnsavedChanges() || !this.file?.provider_ids?.[0]?.[remove ? "removable" : "correctable"]) return;
      this.confirmIdRemoval = false;
      const body = {edits: {}, library_revision: this.original.revision,
        file_revision: this.file.editor_file_revision, sync_file: true,
        [remove ? "remove_provider_id" : "correct_provider_id"]: true};
      const generation = this.generation;
      this.busy = true; this.error = "";
      try {
        const data = await this.request(endpoint + "/preview", body);
        if (generation !== this.generation || !this.open) return;
        if (this.hasUnsavedChanges() || !this.sameFile(data) || !data.ready)
          throw new Error("The file or draft changed. Reopen the editor and check the provider IDs again.");
        this.review = body; this.preview = data; this.choicesDirty = false;
        this.navigate("preview");
      } catch (error) {
        if (generation === this.generation) this.error = error.message;
      } finally { if (generation === this.generation) this.busy = false; }
    },
    sameFile(plan) {
      return !!this.file?.editor_file_revision && plan?.file_id === this.file.file_id
        && plan.editor_file_revision === this.file.editor_file_revision;
    },
    previewValue(field) {
      if (field.input_type === "publication")
        return this.original.publication_options[field.key][this.drafts[field.key]?.value] || "Empty";
      if (field.key === "gtin" && this.projectingBarcode()) {
        return this.preview?.editor_fields?.find(f => f.key === "issue.gtin")?.proposed || "Check file changes";
      }
      if (field.row) return this.preview?.editor_fields?.find(f => f.key === "issue." + field.key)?.proposed || "Empty";
      return this.drafts[field.key]?.value || "Empty";
    },
    reviewReason() {
      if (this.review?.remove_provider_id)
        return "Only this ID will be removed. Library links, other metadata and comic pages stay unchanged.";
      if (this.review?.correct_provider_id)
        return "Only the issue ID in MetronInfo.xml will change. Other metadata and comic pages stay unchanged.";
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
      if (this.comparingCopies()) return this.continueCopies();
      let body;
      try { body = this.payload(); } catch (error) { this.error = error.message; return; }
      this.busy = true; this.error = "";
      this.saving = this.mode === "library" || (!body.comicinfo_merge && !body.sync_file && !body.series_choices && Object.keys(body.edits).every(key =>
        ["publication_date", "indicia_publisher", "cover_brands", "publication_frequency",
          "page_count", "keywords", "foc_date", "cover_type", "dimensions", "paper_stock",
          "volume_number", "distributor_sku"].includes(key) || (key !== "interior_color" && Object.hasOwn(this.original.publication_options || {}, key))));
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
        this.removePublisherId = false;
        this.preview = data; this.review = body; this.choicesDirty = false;
        if (!body.sync_file && !body.series_choices && !this.projectingBarcode() && !this.hasExtraChanges() && !data.rating_confirmation && !data.publisher_id_removal && data.editor_direct_save === true && data.ready && data.editor_changed
            && this.file?.ready && !data.converts_to_cbz && this.sameFile(data)
            && !this.file.optional_summary && !this.file.conflicts?.length && !data.conflicts?.length) {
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
      if (this.preview.publisher_id_removal)
        this.review = {...this.review, confirmed_publisher_id: this.preview.publisher_id_removal.id};
      this.submitFile();
    },
    submitFile() {
      if (this.sendToFile({preview: this.preview, review: this.review})) this.dismiss();
      else this.error = "A file job is pending. Close the editor and check its status.";
    },
  };
}
