# Pullbox Design System

**Approved baseline · 2027-01-01** · Adam Hernandez · [Sort Header · 2027-01-01](#sort-header) · [Shared tables · 2027-01-02](#shared-table-decisions)

Use this guide to choose a shared component, see it in context and check what must survive a change. It covers the authenticated application, setup, sign-in, recovery and reader.

**Start here** · [Find an owner](#finding-the-owner) · [Resolve a conflict](#hierarchy-of-authority) · [Review a change](#review-checklist)

- **Foundations** · [1. How to use this guide](#1-how-to-use-this-guide) · [2. Visual foundations](#2-visual-foundations) · [3. Interaction and content](#3-interaction-and-content) · [4. Application shell](#4-application-shell)
- **Components** · [5. Actions and form controls](#5-actions-and-form-controls) · [6. Tables and collections](#6-tables-and-collections) · [7. Status, feedback and live work](#7-status-feedback-and-live-work) · [8. Dialogs and inspectors](#8-dialogs-and-inspectors)
- **Workflows and delivery** · [9. Library and discovery](#9-library-and-discovery) · [10. Files, queues and administration](#10-files-queues-and-administration) · [11. Reading and the comic reader](#11-reading-and-the-comic-reader) · [12. Engineering and review](#12-engineering-and-review) · [13. Component inventory](#13-component-inventory)

## 1. How to use this guide

The current guide covers 78 component families and 40 annotated references. The [shared table decisions](#shared-table-decisions) revise the January 1 baseline. The standards and examples are frozen together. Use them to review implementation changes. A change to the standard requires explicit approval, a new revision date and updates to the affected inventory entries, examples and checks. Record any narrower departure under [Exceptions](#exceptions).

The guide describes the approved target. Source links identify current implementations and migration sites. [Check readiness](#finding-the-owner) before using an interface. **Future** marks ideas outside the current commitment.

Start with [Button](#button) or [Sort Header](#sort-header) for a worked example. Each **Inventory** link takes you to the family’s owner, existing callers and migration checks.

The annotated screenshots are browser-rendered references with illustrative records. Some combine states or crop a workspace. Use the numbered text below each image at any zoom or open the full-size reference. In shell, header and status examples, plain two-digit numbers identify notes. Filled badges show actual counts. A screenshot cannot establish live behavior or verify a measurement.

1. **Start with the task.** Give the main list, browser or artwork the available space. Keep hierarchy visible through alignment, typography and whitespace. Reserve containers for boundaries that help someone act.
2. **Use one implementation per interaction.** Find the existing owner, configure it or compose it. Every exception needs [justification](#exceptions). A different page, theme, input device or transport alone does not warrant another base.
3. **Preserve context.** Let people keep reading, reviewing and editing while data changes. Make consequences and recovery visible where a decision happens. Favor reading over acquisition when a readable copy is available.
4. **Keep Pullbox recognizable.** Retain the comic spines, accented O, cover art, expressive page typography and circular sidebar chevron. Keep dense working surfaces quiet enough to let that character show.

### Hierarchy of authority

When two references disagree, use the highest applicable rule. Correct the lower reference in the same review.

| Priority | Source | What it decides |
| --- | --- | --- |
| 1 | Approved behavior and accessibility | What an action affects, when it succeeds, how to recover, keyboard and touch access, and [no flash](#no-flash). Preserve data, permissions and safety guarantees in the linked domain contracts. |
| 2 | Shared component specifications and design tokens | Which [owner](#finding-the-owner) to use, supported options, semantics, metrics, colors and interaction states. |
| 3 | Workflow compositions and [documented exceptions](#exceptions) | How to combine those controls, supply data and choose permitted variants. Each exception names the rule it varies and applies only in the recorded scope. It cannot waive behavior or accessibility requirements. |
| 4 | Annotated screenshots | Visual hierarchy, alignment and examples of the rules above. |
| 5 | Existing implementations and migration examples | Where to look for callers, tests and behavior to preserve during consolidation. |

For example, [Issue Search](#issue-search-and-acquisition) chooses the set of releases. [Sort Header](#sort-header) orders that set. Keep rejected releases out of Matches. If two rules at the same level still disagree, resolve the conflict in the shared standard before introducing a variation.

### No flash

**Inventory** · [Reading and Dashboard refresh continuity](#s1-reading-and-dashboard-refresh-continuity)

**High priority and a release check.** Preserve the [boot sequence and fixed shell](../../src/pullbox/ui/templates/base.html). Resolve family, appearance, density and saved desktop width before first paint. Suppress boot transitions until Alpine and fonts are ready. Keep existing content visible during boosted navigation. Swap the prepared destination and matching dock together. Never show a blank content frame, wrong theme, jumping sidebar or an initial burst of transitions.

Reserve cover dimensions and keep the previous image until the replacement for that identity has decoded. Keep the current view until the next view is ready. For [automatic table updates](#live-updates), replace the results together and preserve the scroll offset. Restore focus, eligible checks, inspection, disclosures, safe open menus and edits by record ID. A changed record must never inherit another record’s data. Apply these rules with motion enabled and reduced, including when preferences change.

**Regression priority** · Reading and Dashboard have reported flashes. Use Series and Story Arcs as continuity references. Check cold and warm entry, slow artwork, automatic refresh, navigation in both directions, density and theme changes. Inspect a sequence of frames through the change. A final screenshot alone cannot establish continuity.

## 2. Visual foundations

[Theme and appearance](#theme-and-appearance) · [Typography](#typography) · [Spacing and density](#spacing-and-density) · [Corners and depth](#corners-and-depth)

### Theme and appearance

**Inventory** · [Theme family and appearance](#v1-theme-family-and-appearance)

In **Settings → Display**, show paired light and dark previews for each family. Preserve **Pullbox Classic** and the existing appearance on upgrade. Start new installations with **Printer’s Ink**, **System** and **Standard** density. Choose **Light**, **Dark** or **System** independently of family. System alone follows the device. The header sun or moon selects a fixed Light or Dark appearance, including when leaving System. Reselect System in Display to resume following the device.

Family, appearance and density save immediately and independently. On confirmed failure restore just the affected preference. Resolve them before first paint through authentication, recovery and reading. Preserve original artwork colors. Date format and other staged fields stay in the [form draft](#saving-and-side-effects). Changing density with a date edit pending leaves one unsaved change. Reset restores the date and keeps the new density.

![Side-by-side Classic and Printer’s Ink previews in Light and Dark, plus the separate appearance selector.](design-system/palettes.png)

[Open theme families at full size](design-system/palettes.png)

1. **Pullbox Classic** · Keep existing users on ivory and navy with blue actions.
2. **Printer’s Ink** · Use yellow for actions and ochre for the current section on paper. Keep progress neutral.
3. **Independent choice** · Apply both choices before first paint. A family change keeps the appearance.

Keep one semantic color layer in [the source stylesheet](../../src/pullbox/ui/static/css/input.css). These are the reviewed palette values, including the current navy Classic dark direction and the new warm paper and printer’s black pair. Validate each role against its actual adjacent surface. A palette value alone does not guarantee accessible contrast.

| Role | Classic light | Classic dark | Ink light | Ink dark |
| --- | --- | --- | --- | --- |
| App | `#F6F1E8` | `#101824` | `#F9F6EC` | `#181818` |
| Shell | `#FBF6EE` | `#141E2C` | `#F2EFE5` | `#20201F` |
| Card | `#FFFCF7` | `#172231` | `#FFFCF3` | `#262624` |
| Raised | `#FFFFFF` | `#1D2A3D` | `#FFFEF9` | `#31302D` |
| Input | `#FFFDFA` | `#132030` | `#FFFEF9` | `#121211` |
| Primary text | `#1E1A17` | `#F7F1E8` | `#201F1C` | `#F9F6ED` |
| Secondary text | `#51473D` | `#CBD5E1` | `#47463F` | `#DAD7CD` |
| Tertiary text | `#74675B` | `#9AAABA` | `#625E56` | `#B9B7AF` |
| Primary action | `#2F5E8C` | `#8FB9EE` | `#F4C83F` | `#F3CA55` |
| Link | `#2F5E8C` | `#8FB9EE` | `#715000` | `#F5D374` |
| On primary action | `#F7F1E8` | `#101824` | `#201B0E` | `#1A1813` |
| Brand accent | `#855E3D` | `#C6A17B` | `#AB321E` | `#FF816B` |
| Success | `#2E6A4F` | `#68B88B` | `#18613C` | `#86DEAA` |
| Warning | `#8A5A1F` | `#D7A15B` | `#834306` | `#FFAD70` |
| Danger | `#B24432` | `#E38473` | `#9F2331` | `#FF969A` |
| Information | `#2F5E8C` | `#8FB9EE` | `#155285` | `#91C8FC` |

Use the surface roles for app, shell, card, raised surface, input and overlay. Keep hover, pressed, selected, focus, control edges and scrims separate from text, brand, action and semantic status colors. Use one-to-one utility aliases such as `bg-pb-base` for the app, `bg-pb-surface` for the shell, `bg-pb-card` for a card, `bg-pb-input` for an input, `text-pb-text` and `text-pb-text-sec` for primary and secondary text. Keep raw palette utilities, page-specific hex values and hardcoded dark overrides out of callers.

Printer’s Ink uses yellow for the primary action and neutral progress and gauges. On paper, yellow against the shell measures only 1.38 to 1. Keep the dark label and `#755713` edge on the yellow button. Use ochre for essential active marks, focus and links. Underline prose links. Preserve the multicolor spines across palettes.

**Interaction colors** · Define these roles once in the same layer. Roles with matching values remain independent. Read each column vertically, including the label color on a filled destructive action.

| Role | Classic light | Classic dark | Ink light | Ink dark |
| --- | --- | --- | --- | --- |
| Primary hover | `#416B94` | `#84ABDC` | `#E1B83B` | `#DFBA4F` |
| Primary pressed | `#477097` | `#80A6D6` | `#DBB339` | `#D9B54D` |
| On danger | `#FFFFFF` | `#101824` | `#FFFEF9` | `#181818` |
| Control edge | `#7A7168` | `#808A97` | `#75746C` | `#91908B` |
| Selected surface | `#E2E2DF` | `#202C3D` | `#EBE5D4` | `#342F24` |
| Current edge, check, active sort arrow | `#2F5E8C` | `#8FB9EE` | `#715000` | `#F5D374` |
| Focus ring | `#2F5E8C` | `#8FB9EE` | `#715000` | `#F5D374` |

Use secondary text for inactive sort marks. For neutral hover and press, mix 5% and 8% primary text respectively into the underlying surface in sRGB. Keep the selected check or current edge visible. Use primary text for a pressed label within a selected row. Tint a badge with 11% of its semantic color over Card. For a tinted notice or toast use 14% over Card, primary text for the message and the semantic symbol. Preserve the resting fill and label on danger actions, strengthening the inner edge on hover and press. Check [contrast and focus](#focus-and-accessibility) against the actual neighbor, including inside selected rows.

**Text on selected rows** · Use primary text for values and secondary text for supporting metadata. In Classic light, secondary text on the selected surface measures 6.98 to 1. Tertiary text (4.22), brand accent (4.41) and danger text (4.30) fall below 4.5 to 1 there. Keep all three out of normal text on that surface. Use the link role for destinations and primary text on press. In [overflow menus](#menus-and-disclosures), put destructive commands last. If a danger-outline action must stay visible, give the button its own opaque Card fill and use the danger label on that fill. Keep the row tint and check visible. Test selection together with hover, press and keyboard focus in all four palettes.

### Typography

**Inventory** · [Typography and hierarchy](#v2-typography-and-hierarchy)

![Syne page identity, DM Sans interface text and fixed-width JetBrains Mono values.](design-system/type.png)

[Open type hierarchy at full size](design-system/type.png)

1. **Page title** · Keep the issue designation intact. Use the accent sparingly.
2. **Hierarchy** · Give sections room. Leave labels at their intended size in Compact.
3. **Live values** · Align like values on the right. Preserve issue suffixes and leading zeros.

| Role | Family | Size / line height | Weight |
| --- | --- | --- | --- |
| Page and record title | Syne | 24 / 32, 22px on phones | 700 |
| Dialog and inspector title | DM Sans | 18 / 24 | 700 |
| Section heading, issue subtitle | DM Sans | 16 / 22 | 600, 500 |
| Synopsis, biography and long explanations | DM Sans | 16 / 24 | 400 |
| Labels, buttons, links, tabs and row titles | DM Sans | 14 / 20 | 500 |
| Interface copy, values and table cells | DM Sans | 14 / 20 | 400 |
| Column headings, gauge labels | DM Sans | 13 / 18 | 600, 500 |
| Help, secondary metadata, errors and tooltip body | DM Sans | 13 / 18 | 400 |
| Short status labels | DM Sans | 12 / 16 | 600 |
| Navigation group names | DM Sans | 11 / 16 | 600, uppercase |
| Bounded counts | JetBrains Mono | 11 / 16 | 600 |
| Numeric columns and changing progress | JetBrains Mono | 13 / 18 | 500 |
| Paths, identifiers and logs | JetBrains Mono | 13 / 18 | 400 |
| Summary and gauge values | JetBrains Mono | 18 / 24 | 600 |

Use the [bundled fonts](../../src/pullbox/ui/static/fonts). Keep prose near 65 characters per line. Preserve full text under enlargement and localization. The bundled DM Sans has proportional digits. Use JetBrains Mono for adjacent comparisons and live numbers so **11,111** and **88,888** occupy equal space. Keep ordinary text in DM Sans. Define each role once and preserve type across densities.

### Spacing and density

**Inventory** · [Density, spacing and control geometry](#v3-density-spacing-and-control-geometry)

![Pointer layouts use 48px standard rows and 44px or 40px compact rows. Touch data rows containing actions require 52px.](design-system/density.png)

[Open table density at full size](design-system/density.png)

1. **Default density** · Use a 40px heading above 48px data rows. Compact headings use 36px.
2. **Rows with actions** · Allow 4px above and below a 36px action. Touch data rows with actions need at least 52px.
3. **Text only** · Use 40px in Compact and 48px in Standard. Keep text at 14px in both.

| Owner | Measurement |
| --- | --- |
| Page | Desktop 24px sides and 20px above the title. Phone 16px sides and top. |
| Pane | Add 16px inside its boundary. At a desktop page edge the title starts at 24px and the pane content at 40px. |
| Form and toolbar | 6px to help or validation, 8px between related controls, 16px between fields or groups, 24px between sections. |
| Scroll region | One 24px end buffer above the dock. Avoid duplicate buffers on the last child. |
| Control | Standard 40px, Compact 36px. Match adjacent heights. |
| Data row | Standard 48px, Compact 40px for text or 44px with controls. Touch data rows with actions start at 52px. |

**Standard** is the default. Apply **Compact** immediately and persist it per user across supported tables and lists. Keep that preference through reflow, protect touch dimensions and retain position, selection, focus and expansion. A compact toolbar or table action can use its specified size independently. Keep type at its specified size. Heights are minimums for controls and data rows. [Touch requirements](#focus-and-accessibility) take precedence over density.

### Corners and depth

**Inventory** · [Shape, separators and elevation](#v4-shape-separators-and-elevation)

| Treatment | Use |
| --- | --- |
| Square | Page, permanent shell, split panes, docked inspector and full-screen editor |
| 6px | Cover artwork |
| 8px | Buttons, fields, menus, tooltips and toasts |
| 12px | Independent containers with a clear purpose, such as job cards in Activity |
| 16px | Centered dialogs and the top of temporary bottom sheets |
| Intentional shapes | Status pills, round avatars, radio controls, tracks and the existing [sidebar chevron](#sidebar) |

Use shared 1px borders at subtle, structural and interactive strengths. One owner draws a shared edge. Let space separate sections and a fine horizontal rule separate data rows. Reserve heavier strokes for focus and selection. Keep corners identical across densities.

Use three elevation levels. Permanent content stays flat. Anchored menus, popovers, tooltips and toasts get a restrained shadow. Blocking dialogs get the strongest shadow. Centralize stacking for shell, inspectors, menus, dialogs, tooltips and toasts. A child overlay belongs to its owning layer. Do not invent a local shadow or stacking value to escape an incorrect container.

[Back to contents](#pullbox-design-system)

## 3. Interaction and content

[Motion](#motion) · [Focus and accessibility](#focus-and-accessibility) · [Responsive behavior](#responsive-behavior) · [Language and formatting](#language-and-formatting)

### Motion

**Inventory** · [Motion, focus and interaction states](#v5-motion-focus-and-interaction-states)

| Duration | Apply to |
| --- | --- |
| Immediate | Press, focus, page navigation, tab content, first paint, theme changes, completion and per-file reset |
| 140ms | Hover colors, anchored fades, active tab color, toast and dialog exits |
| 180ms | Switch thumb, toast and dialog entrances, inspector content and ordinary progress changes |
| 200ms | Deliberate sidebar width change and temporary drawers |
| 1s per turn | The single shared foreground spinner |

Define timing and easing centrally. Fade anchored overlays and dialogs in place. Slide only a temporary drawer or sheet from its edge. Reserve a docked inspector’s width once and fade its content, keeping the workspace still. Move sidebar and content together on deliberate collapse or expansion. Apply automatic breakpoint changes immediately. Stop accepting input when a closing action starts and return focus independently of animation.

Update counts immediately. Skip interpolation during rapid changes and allow reversal. Keep tooltip delay and toast lifetime separate. With reduced motion use immediate changes and static loading feedback. Never animate a polling refresh or fade out a page.

### Focus and accessibility

**Inventory** · [Motion, focus and interaction states](#v5-motion-focus-and-interaction-states)

![Secondary metadata stays legible on selected rows. Details has a focus ring and only the current folder has a leading edge.](design-system/states.png)

[Open selection and focus at full size](design-system/states.png)

1. **Multi-select** · Use a check and tint for selection. Keep secondary text legible on the tint.
2. **2px ring · 2px gap** · Focus stays on Details. A single row action appears directly.
3. **One current item** · Reserve the leading edge for a single current location.

- Target WCAG 2.2 AA. Provide skip navigation, named landmarks, one main heading and a logical reading and focus order. Use native links for destinations and buttons for commands. Name icons, expose state and pair color with text, checks or shapes.
- Reserve the leading accent edge for the current navigation destination or folder. Show a saved choice with a check and tint, and a highlighted suggestion with an inset outline. Keep hover quieter than selection. Separate a momentary press, persistent toggle, current location and multiselection. Use a pointer for enabled actions, a text cursor for editing and selection, and an unavailable cursor only where the control really is disabled. Keep an explanation available. Confine waiting feedback to its owner.
- Use an immediate 2px focus outline with a 2px gap. Inset where clipping would hide it. Protect focus from sticky surfaces and verify forced colors. Check normal text at 4.5 to 1 and essential control edges, symbols and states at 3 to 1 against adjacent colors.
- Use the [navigation and tab rules](#segments-and-filters). Respect text composition, native editing and browser shortcuts. A single keystroke acts on one layer only.
- Escape goes to the innermost active control first. Let [search](#search-and-recent-terms) clear a highlighted suggestion before dismissing its popup. Subsequent presses close one menu, panel or dialog at a time, respecting dirty exits. Return focus to the opener, resolving it by stable identity after replacement. If it disappeared, use the next equivalent action, then the previous one, then the section heading. Trap focus only in blocking surfaces.
- Give every drag, swipe and long press a keyboard and single-pointer alternative. On a touch-capable layout, including a wide tablet with a keyboard, reserve independent targets at least 44 × 44px. Use 44px fields and 44px rows for choices and navigation. A 36px or 40px button may retain its visible size inside a 44px target. Expand the layout before hit regions overlap. Touch data rows with commands need at least 52px.
- Announce a requested start, meaningful phase, outcome or failure once. Keep percentages available on demand. Use an assertive alert only for an urgent problem. Polls, prefetches and duplicate confirmations stay silent.

### Responsive behavior

**Inventory** · [Responsive shell and available width](#v6-responsive-shell-and-available-width)

Use the phone drawer below 640 CSS px, the tablet drawer from 640px through 1,023px and desktop navigation from **1,024px inclusive**. These thresholds change navigation. Input capability still determines [touch spacing](#focus-and-accessibility). Components measure the usable width inside their host. Share breakpoint definitions and document the content that needs each additional threshold. Keep one implementation through phone, tablet, desktop, split view and zoom.

1. Preserve identity, context and direct access to [one or two row actions](#row-action-placement). With more commands, retain the primary action and **More**. Give paths another line if necessary. Let peer actions wrap deliberately within content. Keep shell bars on one line.
2. Move secondary columns under identity or into Properties, retaining their labels. Use a short stacked list if every value matters. Reserve local horizontal scrolling for true two-dimensional comparison and purposeful strips. Keep the page and footer free of horizontal scrolling at 320 CSS px.
3. Budget a working minimum for each pane. In Library Browser reserve 480px for files including padding, 400px for Properties, 260px for the tree and 48px for the two outer gutters. Preserve repeated inspection. Use the temporary rail, then **Folders**, then separate Properties when docking no longer fits.
4. Size editors to visible height above the on-screen keyboard. Keep the focused field and Save reachable. Scroll the fields first and let the title scroll in very short views. Preserve the draft, caret, selected item and artwork across rotation.

| Desktop viewport | Navigation | Folders | Properties | File list |
| --- | --- | --- | --- | --- |
| 1,120px | 72px rail | Button | 400px | 600px |
| 1,280px | 72px rail | 260px tree | 400px | 500px |
| 1,440px | 240px sidebar | 260px tree | 400px | 492px |

These examples assume an expanded preference. Recalculate from available room and honor the user’s saved width when space returns.

### Language and formatting

**Inventory** · [Terminology and value formatting](#v7-terminology-and-value-formatting)

Keep established destination names. Use sentence case for other headings, actions, labels and statuses. Preserve proper names, catalog spelling, acronyms and issue designations. Punctuate complete sentences. Use a single ellipsis for ongoing work. Prefer one clear verb. Retain necessary objects and qualifiers such as **Grab anyway** and **Clear history**. Align visible labels with accessible names.

| Concept | Shared convention and regression example |
| --- | --- |
| Location | A folder has a path. A library root is its top folder. Preserve exact keys in commands, configuration and logs. |
| Calendar | Use **In-store date**, **Cover date** and **Added to library** according to meaning. Keep date-only values stable across time zones and preserve partial precision and uncertainty. |
| Time | Follow display, zone, clock and seconds preferences. Use completed elapsed units in Activity, such as **12 min ago** for 12m 45s. Make the exact time keyboard and touch accessible. Use exact timestamps in History and preserve log offsets. |
| Numbers | Group quantities and use the correct singular or plural. Write **#1000** and **1,000 issues**. Keep years, IDs, suffixes and leading zeros intact. |
| Sizes and rates | Use KiB, MiB, GiB and TiB, and the same units per second. 41,943,040 bytes → **40.0 MiB**. 786,432 bytes per second → **768 KiB/s**. Include exact bytes in Properties and close comparisons. |
| Duration and ETA | Show **1h 2m 5s** elapsed. Use seconds below a minute and rounded minutes above it. Carry into hours, so 7,199s → **About 2h left**. Distinguish **Estimating…** from **Unavailable**. |
| Missing values | Zero is measured. **Unknown** means missing metadata, **Unavailable** a failed lookup, **Never** a confirmed absence of runs and **Not scheduled** an unscheduled task. Name an inapplicable dash **Not applicable**. |
| Progress | Show **99%** at 19,999 of 20,000. At 20,000 processed the file count can reach **100%** while the job still says **Finalizing**. Confirm the job outcome separately. |

Use the same input and output cases in Python, Jinja and JavaScript. Keep stored values and behavior unchanged during presentation changes. Verify actual units before changing labels, including [release limits](../../src/pullbox/ui/templates/partials/settings_search.html) and [scoring](../../src/pullbox/services/search_scoring.py). Follow the [copy guide](UI_COPY_STYLE_STANDARDS.md) and [metadata contract](METADATA_DATA_CONTRACT.md) for underlying meaning.

[Back to contents](#pullbox-design-system)

## 4. Application shell

**Inventory** · [App shell](#1-app-shell)

[Sidebar](#sidebar) · [Header](#header) · [Page headings and tools](#page-headings-and-tools) · [Permanent footer](#permanent-footer)

Keep one fixed shell for authenticated workspaces. [Setup, sign-in and standalone recovery](#authentication-and-access) render independently. The [base template](../../src/pullbox/ui/templates/base.html) owns its framing and `#content` remains the main vertical scroll region. Keep `html` and `body` stationary. Replace workspace content for tabs and filters. Keep the global header, sidebar and footer stable. Give only genuinely independent panes their own scroll regions.

![The 240px sidebar and 72px rail keep the same round edge chevron. Search is first on desktop. The badge on the circled bars is the Activity count. Mobile opens a drawer.](design-system/shell.png)

[Open sidebar widths and phone header at full size](design-system/shell.png)

1. **Expanded · 240px** · Keep the round chevron at the sidebar edge. Search library leads the desktop header.
2. **Collapsed · 72px** · Reverse the chevron. The rail keeps its icons, counters and active state.
3. **Drawer · 240 or 304px** · Keep the labeled Add menu. More holds Help & support and Donate.

### Sidebar

**Inventory** · [App shell](#1-app-shell)

**Keep the existing round collapse and expand button.** The sidebar owns the single desktop toggle in both widths. Keep it available as the navigation list scrolls. Preserve the [button and rotating chevron](../../src/pullbox/ui/templates/partials/app_sidebar.html#L244), [edge placement and finish](../../src/pullbox/ui/static/css/input.css#L7952) and `sidebar-collapse-toggle` test hook. Retain the 28px circle, 14px glyph, thin rim and small shadow. Its top is 72px from the top of the sidebar and the outside edge projects 12px into the workspace. The left chevron says **Collapse sidebar**. Reverse it and change the accessible name and tooltip to **Expand sidebar** on the rail. Reserve a 44px hit area on touch layouts. In the rail, start adjacent links below that area when they cannot fit beside it.

This is a scoped shell exception. The round control makes the movable edge easy to recognize and preserves Pullbox’s character. The shell owner checks both orientations, focus visibility, pointer clearance, reduced motion and width restoration. **No desktop hamburger, navigation dropdown or second toggle.** Search library is the first header action.

| Context | Presentation | Behavior |
| --- | --- | --- |
| Desktop, 1,024px and wider | Saved 240px sidebar or 72px rail | Keep both permanently available. Allow temporary collapse for an inspector without overwriting the preference. |
| Tablet · 640–1,023px | 304px labeled overlay | Menu opens the drawer. Scroll destinations independently and dismiss on navigation or Escape. |
| Phone · below 640px | Slim 240px labeled overlay | Leave at least 56px outside when sizing to a narrow viewport. Use 44px touch rows. |

The shell owns the [destination data](../../src/pullbox/ui/templates/partials/app_sidebar.html#L4) and [section order](../../src/pullbox/ui/templates/partials/app_sidebar.html#L237). The [sidebar renderer](../../src/pullbox/ui/templates/components/sidebar_nav.html) draws the supplied links and sections. Consolidate the data and order into one shell registry for labels, URLs, symbols, groups, visibility, active descendants and count sources. Use it in the sidebar, rail and drawer.

Keep the current destination visible on opening, expanding and returning. Preserve position across refreshes. Respect permissions and conditional destinations such as Reading. Expose the active link with `aria-current`, a quiet tint and a 3px leading accent.

![All 18 selected sidebar icons grouped by destination, from Dashboard to Health.](design-system/navigation.png)

[Open navigation symbols at full size](design-system/navigation.png)

1. **One registry** · Use these same 20px symbols in the sidebar, rail and narrow drawer.
2. **Related destinations** · Reading gets the open book. Pull List gets the checklist. What’s New gets the calendar.
3. **Two creation actions** · Reuse the layers and connected path in Add. Only direct creation shortcuts carry a plus.

| Group in order | Approved destinations and symbols in order |
| --- | --- |
| Standalone | **Dashboard** four panes |
| Library | **Series** stacked layers · **Story Arcs** connected path · **Reading** open book · **Library Browser** folder |
| Releases | **Pull List** checklist · **What’s New** calendar |
| Acquisition | **Downloads** cloud with down arrow · **Processing** linked squares with directional arrows · **Intervention** alert inbox · **Search History** magnifier and clock · **Blocklist** barred circle · **Import** arrow into folder |
| Administration | **Utilities** wrench · **Settings** sliders · **Security** padlock · **System** server · **Health** pulse |

Dashboard stands alone without a group label. Pointer-only desktop links use 36px rows, 20px line icons with the reviewed 1.85 stroke, 14px labels and compact 11px uppercase group headings. Use 44px rows in both drawers and on touch-enabled desktops. Keep mark, wordmark and small mono version in the expanded brand area. The rail keeps the mark, symbols, upper-right count badges and status LED. Provide a right-side tooltip and accessible label with the full count. Keep shell status text at the bottom of expanded navigation. The page dock serves a separate purpose.

### Header

**Inventory** · [App shell](#1-app-shell)

![Search and matching Add shortcuts, circled Activity bars with a count of 3, appearance, Help, Donate and a person icon opening the Account menu.](design-system/header.png)

[Open header shortcuts at full size](design-system/header.png)

1. **Search or add** · Search stays local. Each Add shortcut opens its own destination.
2. **One Activity count** · The circled bars open the job list. Keep one count. The sun or moon sets a fixed appearance.
3. **Person icon** · Keep the name and sign-out action inside the menu.

Keep the global bar **48px high, one row**. Use compact 36px icon buttons with 16px glyphs, accessible names, tooltips, visible focus and 44px touch targets. Keep page names in the workspace. Check every action at 320px without overlaps or horizontal scrolling.

- **Desktop left** · Search library opens [local search](#library-search-and-profiles).
- **Desktop right, in order** · Add Series, Add Story Arc, Activity, appearance, Help & support, Donate, Account. Reuse the sidebar layers and connected path with a small plus for the two [Add destinations](#adding-a-series-or-story-arc). Use a circled question mark, heart and person for the last three actions.
- **Phone and tablet** · Menu and a labeled Add menu on the left. Activity, appearance, Account and More on the right. Put Search library first in the drawer. Add contains both destinations. More contains Help & support and Donate.
- **Account** · Show only the person in the bar. Put the signed-in name, My account, Automatic updates and Sign out in its menu.
- **Activity** · Three vertical bars inside a circle open the [scrolling list of detailed job cards](#progress-and-activity).
- **Appearance** · Name the sun or moon for the action it will take.

**Narrow header** · Keep one row. When the full Add treatment no longer fits, remove its decorative plus and keep **Add** with the chevron. At 320px, allow 8px on each side, five 44px icon targets and a 77px Add target. The remaining 7px separates the groups. Center 16px glyphs in those targets. If enlarged text needs more space, move appearance into More before sacrificing the Add label or a touch target. Verify both the 320px example and a 1,024px touch tablet.

### Page headings and tools

**Inventory** · [Tool headers and launchers](#6-tool-headers-and-launchers) · [Select mode and bulk actions](#9-select-mode-and-bulk-actions)

Use one `h1` in the normal page gutter, with a 68px default desktop title row. Allow complete titles to wrap. Preserve user and catalog capitalization. Accent a complete word of a predefined multiword title or a distinct issue designation, never a fragment of a word. Reading and Settings stay single-color. Use a 14px secondary subtitle only when it explains a real consequence or next step. Reclaim unused space.

Keep **Dashboard**, **Series**, **Downloads**, **Utilities** and **Library Browser** consistent with navigation. Tabs change the view within a destination. Keep relevant collection totals beside the title and one main page action at the far right. On phones prioritize a compact summary and avoid duplicating Add from the global bar.

| Region | Responsibility |
| --- | --- |
| Page heading | Page-wide Add, Import or another primary action. Keep infrequent commands in More. |
| Tabs | Peer views below the title. Preserve the active destination on return. |
| Browse toolbar | Search and filters left. View and Select right. Keep Clear filters local. |
| Selection toolbar | Replace browse tools in place. Keep the title and layout steady. |
| Column headings | Applied order and the next sort action. |
| Dock | Pagination, page size, progress, identity and relevant status. |

For long results, let the page title scroll away while tools and column headings stay visible. In Library Browser, keep the page title above the folder and file panes while each pane scrolls. Place **Clear history** in the [Page actions menu](#query-filters-and-pagination) and confirm the affected records across filters.

### Permanent footer

**Inventory** · [Docks and summary strips](#10-docks-and-summary-strips)

Give **every page in the authenticated shell** one meaningful, nonempty 48px row on the shell surface. Keep it present through loading, first use, no results, errors, paging and navigation. Never wrap, grow, introduce horizontal scrolling or add a page-footer Details dropdown. Keep device safe-area clearance outside the row. The full-window reader and blocking surfaces own their controls while active.

Prioritize active work or unsaved changes, then pagination and results, then record, section or workflow identity, then useful totals. Mirror the [selection count](#switches-and-selection) while bulk actions are active, even when the toolbar is visible. Keep this copy outside live announcements. Repeat other key information when the heading has scrolled away. Drop optional labels and statistics before navigation or task context. Show stale status with the last good data on refresh failure. A new destination can always show its own name and current phase.

| Page | Full-width example | Narrow fallback |
| --- | --- | --- |
| Library Browser | Night Signal · 16 files · 1 selected | Night Signal · 1 selected |
| Search awaiting a reply | Add Series · Searching for Night Signal… | Add Series · Searching… |
| Reading | Continue · 26–50 of 87 · navigation · Per page | 2 of 4 with previous and next |
| Import | 8,024 of 20,000 files · 40% · About 1h 40m left | Import · 40% |
| Settings | Media management · 3 unsaved changes | 3 unsaved changes |
| Empty list | Watching · 0 series | Watching · 0 |

Keep form actions, dialog footers and reader controls independent of the page dock. The shared header owns global actions. The [dock](../../src/pullbox/ui/templates/components/page_dock.html) owns placement, responsive priority and paging slots. Each status item owns its icon, label, value and tone. Pages supply meaningful values and supported actions. Keep secondary embedded pagination with its own results.

[Back to contents](#pullbox-design-system)

## 5. Actions and form controls

**Commands** · [Button](#button) · [Command outcomes](#command-outcomes) · [Action icons](#action-icons) · [Tooltips and Copy](#tooltips-and-copy)

**Inputs** · [Field anatomy and validation](#field-anatomy-and-validation) · [Credentials](#credentials) · [Dropdowns and comboboxes](#dropdowns-and-comboboxes) · [Search and recent terms](#search-and-recent-terms)

**Choices** · [Switches and selection](#switches-and-selection) · [Segments and filters](#segments-and-filters) · [Menus and disclosures](#menus-and-disclosures) · [Editable lists](#editable-lists)

**Forms** · [Sections and actions](#form-sections-and-actions) · [Saving and side effects](#saving-and-side-effects)

Use these contracts when changing controls. Source links point to existing implementations and migration sites. A linked template can still differ from the standard. Preserve form names, submitted values, request targets, event bindings and test hooks when consolidating callers.

### Button

**Inventory** · [Labeled buttons](#11-labeled-buttons) · [Compact action buttons](#12-compact-action-buttons)

![Add client in both sizes. The focused pending button keeps its width and uses an 18px spinner.](design-system/button.png)

[Open button sizes at full size](design-system/button.png)

1. **Standard** · 40px high with 16px horizontal padding, an 18px icon and an 8px gap.
2. **Compact** · 36px high with 12px horizontal padding, a 16px icon and the same 8px gap. Both sizes use 8px corners.
3. **Pending** · Keep focus and width steady. Block repeat submissions. Show the spinner after 200ms.

Use Button for a command. Use a link with a real destination for navigation, even when the link looks like a button. Give each action area one obvious next step. If a series has something to read, **Continue** takes priority over **Search wanted**.

| Variant | Treatment | Use |
|---|---|---|
| Primary | Filled accent | The main action, such as Save or Continue |
| Secondary | Neutral visible outline | A peer action, such as Test, Browse or Mark read |
| Quiet | No resting border or fill | A low-emphasis action such as Done or a dialog close button |
| Danger outline | Neutral outline, danger label and icon | Start removal and inspect its consequences |
| Danger | Solid danger fill | Commit a specific consequence, such as Remove series or Discard changes |

Put warnings in the surrounding copy. Use the existing button variant that fits the outcome. Give a destructive confirmation safe initial focus. Prefer one word when scope is obvious. Name the object when several are possible or the consequence is hard to reverse.

| Size | Height | Horizontal padding | Icon or spinner | Icon only |
|---|---:|---:|---:|---:|
| Standard | 40px | 16px | 18px | 40 × 40px |
| Compact | 36px | 12px | 16px | 36 × 36px |

Use DM Sans 14px/20px at 500, 8px corners and an 8px gap between icon and label. Lead with the action icon. Reserve a trailing chevron for a choice or menu. Match adjacent heights. Group compact outlined row actions with 4px gaps. On touch layouts reserve independent 44px targets. Touch data rows with actions need at least 52px. When space is tight, reflow [row actions](#row-action-placement) before reducing target size. Keep both buttons visible when there are two.

**Behavior** · Use a native button with an explicit type. Support Enter and Space. Distinguish hover, active press, keyboard focus and a lasting toggle state. Use `aria-pressed` only for a toggle. Keep the 2px focus ring visible with a 2px offset or inset it where clipped. Explain an unavailable action next to its prerequisite.

**Pending** · Keep the native button in the tab order while the request is pending. Set `aria-busy="true"` and `aria-disabled="true"` immediately. Applying native `disabled` to a focused button can drop focus. Use native `disabled` for unmet prerequisites before activation. ARIA alone cannot prevent submission. Guard pointer activation, Enter, Space, shortcuts and form submission with the same operation guard.

**Waiting feedback** · After 200ms of foreground waiting, replace the leading icon with the shared spinner or reserve its space for a text-only action. Keep width stable through labels such as **Adding…**. Use one indicator per operation. A standalone spinner remains available at 16px when there is no owning button. A standard dialog button still uses 18px. Rotate once per second and provide static feedback for reduced motion. End foreground feedback when the request settles. Use [command outcomes](#command-outcomes) to decide which controls become available.

**Focus after submission** · Clear the busy state when the request settles. Remove the temporary disabled state when the command is eligible again. On confirmed failure keep focus on the retryable action unless [validation](#field-anatomy-and-validation) needs the first invalid field. On an unknown outcome keep the write blocked and make **Check status** available. If the focused action is replaced, move focus to its successor, such as **Check status**. If the user moved elsewhere, leave focus there. Announce the outcome once outside the busy control.

**Composition** · The component owns dimensions, icon size, accessible naming, focus and pending presentation. The caller supplies intent, label, form behavior, availability, request state and outcome. The request handler also guards against repeat submission. This proposed Jinja call illustrates the target. Callers choose a size. They cannot override the icon dimensions, padding or radius. The current [button styles](../../src/pullbox/ui/static/css/input.css#L436) still have multiple callers.

```jinja
{{ button(label="Add client", variant="primary", size="standard",
          icon="plus", type="submit", busy=adding, disabled=invalid) }}
```

| Caller | Action | Enable when |
|---|---|---|
| [Client form](../../src/pullbox/ui/templates/partials/settings_clients.html#L1064) | Add client · primary submit | Required fields are complete and the current connection test passed |
| [Display settings](../../src/pullbox/ui/templates/partials/settings_ui.html#L132) | Save · primary button | The draft differs from the saved values |
| [Intervention](../../src/pullbox/ui/templates/partials/intervention_results.html#L146) | Approve · secondary button | A match is selected and no bulk operation is pending |

Use the [selection toolbar](../../src/pullbox/ui/templates/components/select_mode_toolbar.html) to show one [selection count](#switches-and-selection) beside the actions. The dock mirrors it. Distinguish **Select visible** from **Select all matching**. Keep **Approve** and **Reject** neutral, **Clear selection** secondary and **Done** quiet. Done exits selection mode. On Reading cards use **Continue** as primary, **Mark read** as secondary and a bookmark toggle for **Want to read**. Keep commands out of filter chips.

**Check** · Delay a submission, click twice and press Enter. Verify one request, a stable width and no spinner on a fast response. Repeat with keyboard activation. Check focus after failure, replacement by **Check status** and tabbing away before the response. Recheck [Intervention selection](../../tests/e2e/test_intervention_page.py#L666) with the shorter labels and a refreshed list.

![One toolbar count gives Approve and Reject their scope. Outlined Remove opens a confirmation with a filled Remove series action.](design-system/actions.png)

[Open action groups at full size](design-system/actions.png)

1. **Local importance** · Use one primary action per decision. Give a competing action an outline.
2. **Selection provides scope** · Show the count once in the toolbar. Keep Approve and Reject neutral.
3. **Two different moments** · Outline the trigger. Fill the final destructive action in its confirmation dialog.

### Command outcomes

**Inventory** · [Labeled buttons](#11-labeled-buttons)

![The same Grab attempt shows Retry after a refusal, Check status for a lost reply and a Downloads link on acceptance.](design-system/outcomes.png)

[Open command outcomes at full size](design-system/outcomes.png)

1. **Retry the failed request** · Keep the chosen release. Offer Retry only when the client has confirmed it did not accept the job.
2. **Resolve the first attempt** · Check the original job before enabling another Grab for this issue. Other issues remain available.
3. **Follow the job** · End foreground loading. Show the same job in Activity and Downloads without issuing a new request.

The page guards each operation by the affected record or reviewed set. Cover every entry point, including Enter, bulk actions, other rows and an open inspector. Block only competing commands. Keep unrelated records usable.

- **Confirmed failure** · Keep the input and explain what failed beside the action. Allow another write after correction or a retryable failure. For partial work, retry only the confirmed unfinished subset.
- **Unknown outcome** · After a lost reply or timeout, retain the draft and original attempt. Show **Check status** with the affected identity. Block another write until the server confirms the outcome. Keep the guard and recovery path if the result is still unknown.
- **Accepted** · Confirm once, apply the confirmed change or hand the job ID to [Activity and Queue](#progress-and-activity). Stop the button spinner. Recheck eligibility before another write. A running job can still prevent a duplicate.

**Check** · Let Grab reach the server, drop the response and try Enter and another release for that issue. Only one download may start. **Check status** must find the first job. A failed progress read offers **Check again** for that job.

### Action icons

**Inventory** · [Icons, tooltips and copy](#13-icons-tooltips-and-copy)

![Automatic search, Manual search and Copied feedback with 13px tooltips and visible focus.](design-system/tools.png)

[Open action tooltips at full size](design-system/tools.png)

1. **A consequential shortcut** · Use the bolt and describe the outcome. Keep essential warnings visible.
2. **A review step** · Use a magnifier. Show the same tooltip on keyboard focus and hover.
3. **Two seconds** · Retain focus and the original value. Keep the changing icon in place.

Reuse one drawing per meaning. For ordinary action icons use a 24 × 24 view box, 2-unit stroke, round caps and joins, and inherited color. Button chooses the rendered size. Hide decorative SVGs from assistive technology and name the control independently.

**Extend before use** · The [shared `ui_icon` macro](../../src/pullbox/ui/templates/components/settings_shell.html#L3) currently recognizes `warning`, `lock`, `key`, `check` and `shield`. Other names [fall back to a right arrow](../../src/pullbox/ui/templates/components/settings_shell.html#L24). The drawings below are approved additions to that owner. Verify each named drawing at 16px and 18px before migrating callers. Test an unknown key explicitly so the fallback cannot pass as the intended symbol.

| Action and proposed key | Drawing and meaning |
|---|---|
| Automatic search · `automatic_search` | Lightning bolt. Can queue a download automatically. Explain any change to skipped issues before activation. |
| Manual search · `manual_search` | Magnifier. Opens results for review before grabbing. |
| Activity · `activity` | Three unequal vertical bars inside a circle. Open the job list. Reserve the bare pulse for Health. |
| Properties / Details · `info` | Circled i. Fill the active button while its inspector is open. |
| More · `more` | Horizontal ellipsis for a row. A labeled toolbar trigger uses a trailing down chevron. |
| Retry · `retry` | One circular arrow repeats a confirmed failed request. Use [Check status](#command-outcomes) if acceptance is uncertain. |
| Refresh · `refresh` | Two opposing curved arrows fetch current information. Refreshing a view never starts a maintenance job. |
| Download / Delete · `download` / `delete` | Rounded downward arrow into a tray / tapered bin with interior lines |
| Test connection · `test_connection` | Symmetric paired arcs around a round center dot |
| Move up / Move down · `move_up` / `move_down` | Directional arrows. Reserve chevrons for navigation, disclosures and labeled choice or menu triggers. |

Keep previous and next **page** controls visually distinct from previous and next **issue** controls. Show unfamiliar or consequential action labels wherever possible, especially on touch. In a dense [issue row](../../src/pullbox/ui/templates/partials/issue_row.html#L100), verify keyboard users can distinguish the two searches before either runs.

### Tooltips and Copy

**Inventory** · [Icons, tooltips and copy](#13-icons-tooltips-and-copy)

Use the [shared overlay](../../src/pullbox/ui/static/js/pullbox.js#L353) on hover and focus. Center it above the trigger, or to the right of a collapsed rail. Reposition around viewport edges and escape clipping containers. Keep it available while hovered and dismiss with Escape. For truncated values, show the full value only after measuring overflow. Make essential explanations available without hover. Avoid duplicate native title hints.

Use 13px/18px DM Sans at 400. For descriptive help, use a 600 heading at the same size with a 3px gap. Allow 8px vertical and 12px horizontal padding, an 8px radius and 8px trigger clearance.

Copy the entire underlying value. An icon suits paths and IDs. Label **Copy** for keys and prominent actions. After success, announce it and show a check or **Copied** for two seconds without resizing. Test a clipped path and a denied clipboard request. Show a visible failure and keep the value available for manual selection.

### Field anatomy and validation

**Inventory** · [Text, multiline and validation](#14-text-multiline-and-validation) · [Numeric range inputs](#f1-numeric-range-inputs) · [Date input and expiry](#f2-date-input-and-expiry)

![Text field anatomy, an invalid port with a correction, and a readable path with Copy.](design-system/fields.png)

[Open field anatomy at full size](design-system/fields.png)

1. **One label** · Connect the label and required state to the field. Keep a 6px gap to the help line.
2. **Local recovery** · Keep the input intact. Explain exactly how to correct it below the field.
3. **Available to copy** · Preserve contrast and focus. A disabled field would skip the tab sequence.

Build text inputs and textareas on the same [field structure](../../src/pullbox/ui/templates/components/form_field.html). Use 40px standard, 36px compact or 44px touch height, 8px corners, 12px horizontal padding and 14px text. Offer multiline fields with three, four or five visible rows and vertical resizing. Support units, technical monospace values, source information and field locks without replacing the label.

1. Associate a visible 14px medium label with a unique control ID. Explain the red required asterisk once per form and expose the requirement programmatically.
2. Leave 6px between elements. On error, mark the border, set `aria-invalid` and place a 13px regular message with an icon immediately below the control. Keep the 13px regular help text below the error. Reference both by ID through `aria-describedby`.
3. Preserve edits on failure. Reveal any hidden section and focus the first invalid field. Keep read-only text legible, selectable and submitted. Use plain text and Copy for reference-only values. Mute disabled controls, explain why and omit them from submission.

**Percentage range.** Associate a native range with its visible label and live percentage output. Expose the unit in its accessible value. [Confidence blend](../../src/pullbox/ui/templates/partials/settings_search.html#L124) spans 0–100%. [Import match threshold](../../src/pullbox/ui/templates/partials/import_step_source.html#L1179) spans 50–100%. Both advance by five percentage points. Test arrows, Home and End against each field’s own bounds.

**Expiry date.** Keep [API key expiry](../../src/pullbox/ui/templates/partials/security_api_access.html#L37) optional with a labeled native date input and today as the minimum. Preserve a calendar date without a time-zone conversion. Check blank, yesterday and today using keyboard entry as well as the picker.

### Credentials

**Inventory** · [Credentials](#15-credentials)

![Test saved targets library.example. The masked value is a newly typed replacement for books.example, verified with Test draft.](design-system/credentials.png)

[Open credential testing at full size](design-system/credentials.png)

1. **Saved indicator** · Show that a credential exists. Never prefill the previous secret.
2. **In-field reveal** · Replace starts empty. Use Show API key or Hide API key for this draft.
3. **Verification** · An edit invalidates the test. A late result can only verify its own draft.

Show **Saved** for a stored password. For a key or token, include a safe suffix only if supplied. **Replace** opens an empty draft. Keep saved state separate from the editable value. Place the eye inside the field, with an open eye named **Show password** and a slashed eye named **Hide password**. Name each field independently, for example **Show API key** and **Hide API key**. Show masking dots only for an entered draft. Share one requirements checklist across password and confirmation, fitting it into two columns when space permits.

Show the destination beside each test. **Test saved** uses the saved credential only with its saved destination. **Test draft** uses the displayed draft configuration where supported. A server or endpoint change requires a fresh credential before testing that destination. Never forward the stored credential to the new destination. Disable an unavailable test with the reason beside it.

Bind verification to the exact tested snapshot. Any relevant edit invalidates it. **Save** commits the replacement after any required test passes. Until Save succeeds the previous connection remains in effect. **Cancel** discards the draft and remasks the field. Give removal its own destructive action. For a newly generated key, explain one-time visibility and provide Copy.

Check the [credential form](../../src/pullbox/ui/templates/partials/settings_comicvine_access.html#L22) and [provider test flow](../../src/pullbox/ui/templates/partials/settings_metadata.html#L171) by changing the destination during a test. Verify the new destination receives nothing until a new key is supplied. A late success must never verify the newer value or replace a stored credential.

### Dropdowns and comboboxes

**Inventory** · [Dropdown and listbox](#16-dropdown-and-listbox)

![The saved choice All formats has a check. The inset outline highlights Night Signal · 2024 without choosing it. Recent terms align with the search text.](design-system/choices.png)

[Open dropdowns and search at full size](design-system/choices.png)

1. **Select** · A check and tint mark the saved value. Keep the leading edge for navigation.
2. **Combobox** · An inset outline marks the active result. Enter commits its ID. Include the year in its name.
3. **Search** · Align recent terms with the query. Recalling a term leaves submission to the user.

For fixed values, use [dropdown_select](../../src/pullbox/ui/templates/components/dropdown_select.html#L22) with an associated label, unique trigger ID, form name and explicit default or placeholder. Avoid silently accepting the first option. This example uses the current macro signature and assumes a separate label for the trigger.

```jinja
{{ dropdown_select(name="format", value="cbz", trigger_id="format-choice",
                   options=[("cbz", "CBZ"), ("cbr", "CBR")], size="compact") }}
```

Match trigger and row heights at 40px or 36px with a pointer and 44px on touch layouts. Use a trailing 18px or 16px chevron. Leave a 4px trigger gap. Give the menu a 1px border, low shadow, 8px corners, 4px vertical inset and 12px row sides. Show the committed choice with a full-width tint, medium label and trailing check. Give the active option a distinct inset 2px outline, including when it is already checked. Keep hover neutral. Reserve the leading edge for navigation. Widen before wrapping long options, leaving 12px viewport clearance.

- Through ten selectable values, support typeahead. From eleven, open with an empty filter and the current selection intact. Trim and match case-insensitively, prioritizing exact values and aliases, then prefixes, then partial matches.
- Arrows, Home and End move through enabled choices, skipping group headings. Enter commits, Escape cancels and Tab closes and moves on. Clearing a filter restores all options. Show waiting, no matches and a retryable failure distinctly.
- Use an editable combobox when free text is valid. Require **Add** for creation. Autocomplete edits the active token at the caret. In a multi-value field keep earlier choices intact. Use the same remote timing and stale-response handling as Search.

**Editable suggestions** · Give the labeled input `role="combobox"`, `aria-autocomplete="list"`, `aria-expanded` reflecting visibility and `aria-controls` pointing to its own popup. Give the popup `role="listbox"` and each suggestion `role="option"` with a stable ID unique to that instance and record. Include the distinguishing year or publisher in the accessible name. Keep DOM focus and the caret in the input. Set `aria-activedescendant` to the visible highlighted option and scroll it into view. Use `aria-selected` to expose the selected option separately. Moving the highlight alone never changes the saved record ID.

Clear the active reference before hiding the list or removing that option. Preserve the saved value and ignore stale replies. Announce loading, no results or failure once, without repeating each spoken option. Apply the same pattern to [search suggestions](#search-and-recent-terms). Plain filters without suggestions remain ordinary search inputs.

**Check** · With a keyboard and screen reader, move between Night Signal · 2024 and Night Signal · 1997. Hear the year on each move. Press Escape to clear the highlight, then again to close. A late reply must leave the list closed and the saved ID unchanged. Reopen and press Enter on 1997. Verify only its ID is committed.

Retain the [Reader’s mobile fit selector](../../src/pullbox/ui/templates/components/reader_dialog.html#L288) for native touch selection and a 44px reading-order control. Test a filtered selection followed by Escape and inspect the submitted value.

### Search and recent terms

**Inventory** · [Search and recent terms](#17-search-and-recent-terms)

The shared search field handles local, remote and submit modes. Consolidate [recent terms](../../src/pullbox/ui/templates/components/search_history_field.html) into the native input. Verify any indirect callers before removing a separate implementation. Preview combines suggestions with explicit submission. Run local filtering immediately and remote filtering after 300ms, allowing text composition to finish. Ignore stale responses. Submit with Enter or Search. Keep the caret and draft stable during updates.

Use a leading lens for live filtering and a trailing Clear only with content. Align recent terms with the query using the same 12px inset, 16px icon slot and 8px gap. Avoid repeating the lens beside a labeled Search button. **Clear** cancels pending work, restores results once, retains focus and preserves other filters and recent terms.

| Key or action | Result |
| --- | --- |
| Arrow keys | Highlight an available suggestion. Keep typing focus in the field. |
| Enter | Activate the highlighted item. Without a highlight, submit the query in submit mode or run the live filter immediately. Let composition finish first. |
| Recall a term | Fill the field. Local filters may update. Wait for an explicit submission before sending a provider request. |
| Escape | Clear an active highlight first. With none, close the suggestion list. Once closed let the parent handle the next press. Preserve the draft. |
| Tab | Close the list and follow normal focus order without choosing a suggestion. |

Record explicit submissions. Recalling a term alone never adds a second history entry. Keep 12 per user and context, most recent first, deduplicated without regard to case. Allow individual removal and scoped **Clear all**. Disable recent terms in diagnostics. Keep operational Search History separate. Test clearing while a remote response is in flight.

The parent controls width, query and action. The native input owns its label, clear behavior, focus and optional history. The [existing macro](../../src/pullbox/ui/templates/components/search_field.html#L9) accepts this local use. Bind the filter to the caller’s model and give every rendered instance its own ID.

```jinja
{{ search_field(input_id="issue-filter", mode="local",
                model="query", aria_label="Filter issues", size="compact") }}
```

### Switches and selection

**Inventory** · [Select mode and bulk actions](#9-select-mode-and-bulk-actions) · [Switches, checkboxes and radios](#18-switches-checkboxes-and-radios)

Use a 36 × 20px switch with a 16px thumb for an immediately persisted binary preference. Keep its label stable and clickable, help selectable and touch target at least 44px. Use neutral off and accent on. Space toggles. Guard pending updates and restore the prior state on confirmed failure. Follow [command outcomes](#command-outcomes) on an uncertain result. Use a checkbox for a staged choice and a pressed button for a toolbar toggle.

**Monitoring** · Story Arc monitoring can use a switch. For a series, pair **Monitored** with **Pause**, and **Paused** with **Resume**. Use neutral actions. Share one [resume impact review](../../src/pullbox/ui/templates/components/series_monitor_modal.html) across entry points. For a mixed selection show how many series will actually change. Show the combined consequence before resuming and preserve owned issues, manual skips and downloads.

Use themed native 16px checkboxes with 4px corners and circular 16px radios. Group mutually exclusive choices under a legend, associate requirements and errors with the group and offer **None** where clearing is valid. Space toggles a checkbox. Arrows change a radio selection.

For [row selection](../../tests/e2e/test_series_page.py#L1274) toggle independently without modifiers. Shift adds a range. The heading checkbox reflects eligible visible rows only. Use an empty box for none, a dash and mixed state for some, and a check for all. Disable it when none qualify. Retain IDs through paging and sorting, resetting the range anchor when order changes. Clear selection when a change to the collection query changes the scope. A file picker, import review or metadata preview that filters the same set retains chosen IDs across filtering and paging. Report hidden choices. At a hard picker limit disable additional choices and keep deselection available. A [command limit](#selection-and-bulk-actions) restricts only that command.

**Selection count** · Derive one count from all eligible checked IDs. Identify any smaller [affected subset](#selection-and-bulk-actions) before the command runs. Show it once in the selection toolbar and mirror it in the [permanent dock](#permanent-footer). Keep action labels short. Announce a changed count through one persistent status region in the toolbar. Keep the dock text available to read without a second live region. Paging, inspection and refresh must stay silent when the count is unchanged.

### Segments and filters

**Inventory** · [Tabs, segments and chips](#8-tabs-segments-and-chips) · [Choice cards, scopes and ranges](#19-choice-cards-scopes-and-ranges)

Use the proposed `choice_group` for exclusive modes such as List and Grid. Join native radios in a 40px or 36px group with 8px outer corners. Use arrow keys and leave a repeated selection unchanged. Label similar modes such as List and Compact. When space runs out, use a dropdown with the same value. Illustrated theme and import-source choices retain the same single-choice semantics.

**Extend before use** · [`filter_chip_bar`](../../src/pullbox/ui/templates/components/chip_bars.html#L51) currently renders links. Use the same owner for toggleable restrictions, extended to render native buttons with `aria-pressed`. Show a check on each active choice in a multi-select set. Keep counts stable and active filters removable. **Clear filters** preserves search and order. Reserve [Reset and Restore defaults](#saving-and-side-effects) for editable settings.

**Check** · Tab to a filter. Space and Enter each toggle it once, retain focus and update the visible check and spoken pressed state together. A failed request restores the last applied state and count. Destination links keep their native keyboard behavior.

Use [workspace_tabs](../../src/pullbox/ui/templates/components/chip_bars.html#L14) with native links for destinations with their own routes, even when styled as tabs. Tab reaches each link. Enter follows it and opening in another tab works. Use Back for return and steps for progress.

For peer panels within a page, use the proposed `tab_group` with one Tab stop, an underline and a selected state. A shareable query or fragment can restore a panel such as **Files** on issue details. Arrows select ready local content immediately. For expensive panels, arrows move focus and Enter or Space activates. Home and End reach the first and last options. Keep counts stable. Restore the requested panel on direct entry, Back and Forward without writing a new history entry during restoration.

### Menus and disclosures

**Inventory** · [Menus and disclosure](#20-menus-and-disclosure)

Use one **More** menu with two trigger presentations. In tight rows or icon-only tools use a horizontal ellipsis with an accessible name and tooltip of **More**. In a labeled toolbar use **More** followed by a down chevron. Use one trigger per scope. Preserve access to the same commands when available width changes. Follow [row action placement](#row-action-placement) for the split between direct and overflow commands. Expose `aria-haspopup="menu"` and `aria-expanded` on the trigger.

Use one flat command menu at a time. In row menus pair every command with its icon and visible label. [Context shortcuts](#row-action-placement) use that same command set. Use 14px medium labels, 36px pointer rows or 44px touch rows, 16px icons, 12px sides, 4px panel padding, 8px corners and neutral inset hover. Separate destructive actions at the end.

Use a popover for richer content or controls. Share anchor positioning, collision handling and outside dismissal. Move through commands with Up and Down, reach the ends with Home and End and activate with Enter or Space. Tab leaves the menu. Use normal Tab order in a popover. Close anchored command menus when the page scrolls beneath them. Keep internal scrolling usable. Check that Escape closes only the innermost layer and returns focus to its trigger.

Reserve inline disclosure for [one or two adjacent lines](#choosing-a-container) without controls. Use a button with a right or down chevron and `aria-expanded`. Reveal errors inside collapsed sections. Move repeated inspection to an inspector.

### Editable lists

**Inventory** · [Reordering and removable values](#21-reordering-and-removable-values)

Replace the [legacy reorder chevrons](../../src/pullbox/ui/templates/components/order_chevrons.html#L2) with compact up and down arrows named for the row. Disable the unavailable direction at each end. Dragging is optional. Offer **Move to** for long lists. Keep a stable row ID and follow the moved or added item with focus.

Distinguish sorting a view from editing the stored order. Show whether each change applies immediately or waits for Save. Use shared column labels on wide forms and labeled stacked inputs on narrow ones. Use neutral removable values with 13px text, 36px minimum height and a 16px × in a 36px target, expanded to 44px for touch. Name the value in the remove action. Check that Undo restores the original position and Reset restores the saved list.

### Form sections and actions

**Inventory** · [Sections, rows and footers](#22-sections-rows-and-footers)

Compose [section headings, settings rows and footers](../../src/pullbox/ui/templates/components/settings_shell.html#L61) on one flat surface. Separate groups with space or dividers. Document the functional reason for any nested surface. Use 16px semibold headings and optional 13px descriptions. Standard rows use 24px sides and 16px vertical padding. Compact rows use 16px and 10px respectively.

Align labels and help on the left and switches at the right. Stack controls below labels when constrained. Place Test and Browse beside their fields. Keep short-form actions inline and long-form actions visible in a sticky row. Keep the action row on one line and move supporting copy into the body. Align actions right with 8px gaps, primary last. Test narrow layouts with a long validation message above the actions. Keep the permanent page footer independent.

### Saving and side effects

**Inventory** · [Save and reset](#23-save-and-reset) · [Settings with side effects](#24-settings-with-side-effects)

Save related fields together and isolate independent forms. Exclude [immediate preferences](#theme-and-appearance) from Save, Reset, exit warnings and the dirty count. Compare a normalized draft with its saved baseline. Disable Save and hide Reset until changed. Show the changed count. Ctrl/Cmd+S submits the active editor. On success advance the baseline to the **submitted snapshot**. Later edits stay dirty. Preserve drafts on failure and apply [command outcomes](#command-outcomes) to every submission.

**Reset** confirms discarding edits and restores saved values in this form. **Restore defaults** stages default values for the editable fields in scope and waits for Save. **Cancel** abandons editing. **Close** dismisses a view. Protect dirty exits, including Back and dismissal, with **Keep editing** as the default and **Discard changes** as the explicit alternative. Use the browser’s unload protection where applicable.

Show inherited values and their source. Identify the affected scope, destination and when a change takes effect. **Save** persists configuration. **Sync** uses saved settings. **Save & sync** commits first and starts work only after success. Refresh a stale impact preview and reconfirm it. If completion is uncertain, check the outcome before retrying. If saving succeeded and sync failed, retry only sync.

Check the [client save handler](../../src/pullbox/ui/templates/partials/settings_clients.html#L1527) alongside [dirty tracking](../../src/pullbox/ui/static/js/pullbox.js#L22483). Edit again during a slow save, then simulate a validation failure. Neither a resolved error handler nor an older success should mark the newer draft clean.

[Back to contents](#pullbox-design-system)

## 6. Tables and collections

[Shared table decisions](#shared-table-decisions) · [Data table](#data-table) · [Cells](#cells-and-row-actions) · [Row actions](#row-action-placement) · [Selection](#selection-and-bulk-actions) · [Sort Header](#sort-header) · [Query and paging](#query-filters-and-pagination) · [Result states](#table-result-states) · [Live updates](#live-updates)

### Shared table decisions

**Approved 2027-01-02.** Use one configurable table for full-page and embedded results. The Sort Header pilot covers three callers. The remaining standards below are implementation targets. Keep the existing [authority order](#hierarchy-of-authority) and [justify exceptions](#exceptions).

| Decision | Shared responsibility | Feature responsibility |
| --- | --- | --- |
| [Structure, widths and anatomy](#data-table) | One ordered set of columns drives headings, cells, sizing, reflow and state rows. | Supply stable keys, priorities, values, named cell content and meaningful groups. |
| [Toolbar and results](#query-filters-and-pagination) | Keep one applied query and one set of paging rules across views. | Define filters, data source, supported ordering, totals and continuation. |
| [Selection and actions](#selection-and-bulk-actions) | Track selected IDs independently of [row commands](#row-action-placement), menus and inspection. | Define applicability, eligibility, limits, consequences and the operation itself. |
| [Loading](#table-result-states) and [refresh](#live-updates) | Keep the previous view until ready, show honest states and reconcile by ID. | Supply the fetch, cadence, current facts and failed scope. |

Library Browser can follow a link, Download History can request a fragment and Issue Search can sort loaded releases locally. All three use the same column and interaction rules. Apply filtering and sorting to the intended set before paging. Avoid a second table renderer for a different transport.

### Data table

**Inventory** · [Table frames](#25-table-frames) · [Purpose-specific tables](#26-purpose-specific-tables)

![Tideline is checked. Each issue exposes Read or Continue and Details. The toolbar and single-row dock both show 1 selected.](design-system/table.png)

[Open issue table at full size](design-system/table.png)

1. **Partial selection** · A dash means some eligible rows on this page are checked. Only the toolbar announces the count.
2. **Two direct actions** · Reading and Details are both visible. The labeled More menu belongs to the selection.
3. **One line · 48px** · Repeat the count in the dock. Keep Previous disabled on page 1 and Per page at the right.

Use one native table for comparing records across columns. Give the main table the workspace. A secondary table can sit inside an existing section and inherit its surface. Use a list of labeled properties for one file, a diagnostic list for checks with explanations and a comparison matrix for values from multiple sources. Reserve a spreadsheet-style grid for a task that actually needs cell navigation and editing.

| Minimum geometry | Standard | Compact |
| --- | --- | --- |
| Column header | 40px | 36px |
| Text row | 48px | 40px |
| Row with actions | 48px | 44px |
| Horizontal cell padding | 16px | 12px |

Use 14px body text at either density. Allow rows to grow for wrapped content and art. Touch data rows with actions need at least 52px with independent 44px targets. Give interactive column headings 44px on touch layouts. Use one subtle horizontal divider per row, a slightly differentiated header with a 1px lower border and distinct hover, focus and selected treatments. Vertical rules and striping need a specific comparison problem to solve.

Give the table a caption or a name tied to its heading. Use scoped column headers and make the identifying cell the row header even when a checkbox precedes it. Combine [selection](#selection-and-bulk-actions), [Sort Header](#sort-header) and named cells in the frame. Keep ordering handles with the feature that owns the sequence.

Start with [the shared table macro](../../src/pullbox/ui/templates/components/mission_control_table.html) and [its Series caller](../../src/pullbox/ui/templates/partials/series_results_body.html). Consolidate parallel frames such as [Download History](../../src/pullbox/ui/templates/partials/download_history_results.html) and [Utility Queue](../../src/pullbox/ui/templates/partials/utilities_queue.html). Keep the query and data access with the caller.

### Column widths and order

Measure the table after the sidebar, folder tree, inspector and gutters take their space. Resolve widths from column roles and the available space. At the same width, density and enabled columns, a long name, new folder, page change, filter, refresh or empty state must leave column edges in place.

| Order | Sizing and priority |
| --- | --- |
| Selection, then optional short disclosure | Reserve the control target and padding. Center a checkbox in the first column. Omit unused columns. |
| Identity | Take the remaining space with a useful minimum. Keep the cover with the title and supporting context. |
| Comparable values, state and metadata | Use common minimum, preferred and maximum widths per type. Include padding, label and trailing sort icon. Group fields by task and keep like quantities together. |
| Actions | Reserve the widest supported group for this view and input type. Keep its right edge fixed even when a row offers fewer commands. |

Use the same ordered keys for visibility, width, alignment, headings, cells and the visible span of group, detail and state rows. Shrink bounded columns to their limits, then move secondary values under identity or into labeled details. Retain a sort selector and direction if the active heading disappears. Never measure the longest result or target a field by ordinal position. Manual resizing and saved column widths remain deferred.

![A Series table separates monitoring from publication status and aligns Owned and Read. A narrow view keeps the same counts and moves monitoring and status below the title.](design-system/table-anatomy.png)

[Open table anatomy at full size](design-system/table-anatomy.png)

1. **Identity** · A 32 × 48px cover, title and publisher with year share one cell. A long title leaves the other columns in place.
2. **Separate measures** · Monitoring describes intent. Status describes publication. Owned uses all issues and Read uses readable issues.
3. **Less space** · Move secondary context below the title. Keep the quantities aligned and preserve the same record actions.

Keep monitoring and publication state in separate fields. Omit the ambiguous SYS dot. Show **Owned** as owned issues over total issues and **Read** as read issues over readable issues.

Use a flat table for [What’s New](#releases-and-monitoring) and sort the whole week. For Pull List → Releases, keep in-store dates in order and sort within each group. Use a row-group heading and repeat the date and count when a group continues on another page. Exclude headings from result counts. For long lists let the title scroll away and keep tools and headings visible. In [Library Browser](#library-browser-and-path-selection) scroll each pane independently below the page title.

**Check** · Move Size ahead of Quality and narrow the table until Quality moves into details. Verify Size still aligns, its sort works and a state row spans the remaining columns. Repeat after opening and closing a 400px inspector with long and short titles.

### Cells and row actions

**Inventory** · [Table identity and value cells](#s2-table-identity-and-value-cells) · [Record navigation and row actions](#s3-record-navigation-and-row-actions)

| Cell | Contract |
| --- | --- |
| Identity | Left-align a 14px medium title over 13px regular context. Group publisher, year and edition unless users compare them directly. Default to two title lines and one context line. |
| Cover | Use a 32 × 48px thumbnail when recognition helps. Allow a 64px row. Reserve the same space with a quiet book symbol on failure. Omit decorative art in operational tables. |
| Value | Left-align text, dates, status and issue designations. Right-align counts, sizes, prices and percentages in 13px/18px JetBrains Mono 500. Align the heading’s label and icon as a unit with its values. Keep ownership and reading progress separate. |
| Technical | Use 13px mono for paths and IDs. Preserve the filename suffix and extension. Shorten intermediate directories first. Retain the original for keyboard and touch access. Show complete wrapping paths for consequential decisions. |
| Controls | Center selection and standalone indicators. Align actions to the right. Use [row action placement](#row-action-placement). Reserve a stable right edge for direct controls and overflow. |

Never truncate the only distinguishing value, issue number, count, percentage or badge. On narrow screens group secondary data under identity, keep one or two actions visible and expose displaced values in details. Confine sideways scrolling to an actual comparison that would lose meaning if stacked.

A title link opens the record, a checkbox changes selection, and a row command affects only that record. Leave blank space inert and text selectable. A context menu is an optional shortcut to the same record commands. In [Library Browser](../../src/pullbox/ui/templates/pages/library.html), expose **Properties** to touch and keyboard users. Use a leading disclosure only for the short exception in [Choosing a container](#choosing-a-container).

Keep four states independent.

| State | Visible cue and effect |
| --- | --- |
| Focus | Ring on the active control. Tabbing through commands never checks a row. |
| Inspection | Mark the open Properties control with a filled icon and expose its expanded state. Moving the inspector preserves all checks. |
| Selection | Checkbox and tint. Only eligible checked IDs contribute to the bulk count and payload. |
| Disclosure | Expanded state on its trigger. Preserve by record ID through a sort or refresh. |

### Row action placement

**Inventory** · [Row actions](#s3-record-navigation-and-row-actions) · [Menus](#20-menus-and-disclosure) · [History details](#28-history-details)

Count the commands that apply to this record after checking its state and permissions. A checkbox, title link and the More trigger do not count as commands. Hide inapplicable commands. Keep a temporarily unavailable command in its place and explain the prerequisite.

| Applicable commands | What the row shows, including on phones |
| --- | --- |
| None | No action trigger. Keep alignment with the other rows. |
| One | The action itself. A read-only file shows **Properties**. |
| Two | **Show both buttons directly. Omit More.** Reflow the group below identity if needed. |
| Three or more | Up to two frequent actions and a horizontal **…** for the rest. When space is tight keep the essential action and move lower-priority commands into **More**. |

![A read-only file offers Properties. A held match shows View in Downloads and Details directly. A failed download shows Retry, Details and an open More menu for Block release and Remove entry.](design-system/row-actions.png)

[Open row actions at full size](design-system/row-actions.png)

1. **One command** · A read-only file has Properties alone. Leave out More.
2. **Two commands** · View in Downloads and Details stay visible together, including on a phone.
3. **Overflow** · Retry and Details stay in the row. The menu contains only the remaining commands, with removal last.

Prioritize **Continue** or **Read** on owned issues. Distinguish **Automatic search** with the bolt from **Manual search** with the magnifier. Keep **Approve** and **Reject** neutral and adjacent. Even a sole **Remove entry** remains a direct, outlined trigger with the usual [confirmation](#confirmation-and-deletion). Preserve 36px compact buttons, 16px glyphs, 4px gaps and independent 44px touch targets. Give each icon an accessible action name with record context and a [tooltip](#tooltips-and-copy).

Use one feature command definition for the row, [command menu](#menus-and-disclosures) and [inspector](#inspector). More lists the remaining commands once, without repeating direct buttons. Right-click or Shift+F10 on a record can offer its full applicable set, including direct actions, in the same order. Preserve native menus for links, editable controls and selected text. Never require a context gesture. A row shortcut always targets that one record, even with other rows checked. Only the selection toolbar acts on checked records.

Bind every entry point to the record ID and command. Recheck eligibility at execution. Share the [pending and uncertain outcome guard](#command-outcomes) across surfaces while unrelated rows stay usable. On reordering, keep an open menu with its original record when safe. Dismiss it if the trigger vanishes or a move could put a different command under the pointer. Cancel an unsafe press. Escape restores focus to the same record’s trigger or the nearest surviving control when it is gone.

### Selection and bulk actions

**Inventory** · [Bulk toolbar](#9-select-mode-and-bulk-actions) · [Checkboxes](#18-switches-checkboxes-and-radios)

Use **Select** for occasional work in Series, Story Arcs and Library Browser. Keep checkboxes visible in review queues such as Intervention and the Ready import set. In both modes use the [same checkbox model](#switches-and-selection). Click, tap or Space toggles one row. Shift adds the eligible range among displayed rows. Reset its anchor when the order or visible set changes.

![Intervention starts with four selected. Two approvals succeed. Cinder needs review. Tideline stays checked for Retry and the dock shows 1 selected.](design-system/table-selection.png)

[Open bulk outcomes at full size](design-system/table-selection.png)

1. **Four selected** · Approve and Reject have equal weight. The toolbar and dock share one count.
2. **Two need attention** · Remove successful records from the selection. Review the skipped issue separately.
3. **One safe retry** · Keep only the confirmed failure checked. A lost reply would require Check status instead.

**Select visible** adds eligible records on this page. **Select all matching** explicitly extends to the current filtered set across pages. Show its total and allow exclusions. Freeze that scope, exclude new arrivals and recheck eligibility before execution. Report any change before applying a reviewed action. Clearing the heading unchecks only this page. In file pickers distinguish **Select 3 matches** from **Select all 40 in folder**. Offer **Select all ready** only for the reviewed import set. A new collection scope clears checks. Filtering a fixed review set keeps them and reports the hidden count.

Replace the browse toolbar in place while selecting. **Clear selection** removes all checks and stays in Select mode. **Done** clears and exits that mode. In a persistent review queue, clearing the last check restores the browse tools and keeps the checkboxes. Mirror the exact count in the dock and announce it once from the toolbar. Put secondary bulk commands under labeled **More**. A record becoming ineligible or disappearing drops out immediately. Summarize the changed count and reason once. Never add another record in its place.

- **Mixed eligibility** · Show how many records each command affects. For Series, **Pause** affects monitored records and **Resume** affects paused ones. Review the combined impact before resuming. With 125 series selected, the [100-series deletion limit](../../src/pullbox/schemas/series.py#L141) disables only Delete. Explain the limit and keep other applicable commands available.
- **Mixed outcome** · Release successful checks, keep confirmed retryable failures checked and separate records needing individual review. For two approvals, one skipped and one failed, only the failed record is ready for retry. When acceptance is unknown use **Check status** on the original attempt. Prevent duplicate submissions across surfaces.
- **Queued work** · Show one accepted job in Queue and Activity. Let the user navigate away. Revalidate the reviewed scope before a consequential change.

**Check** · Select file 011, open Properties for 012 and Tab to Properties for 013 without activating it. The focus ring moves to 013 while the filled icon and inspector stay on 012. The heading shows a dash. The toolbar and dock both show **1 selected**. Hear the count once when checking 011 and no repeat during inspection or focus changes. See the [three simultaneous states](design-system/library.png). The bulk command still targets 011 alone. Now open 013, deliver the reply for 012 last, then sort. Keep 013 open. Closing returns focus to 013, with only 011 checked.

### Sort Header

**Inventory** · [Sorting](#27-sorting)

![The icon stays to the right of Size in the inactive, descending and ascending states. Rejected retains a separate order.](design-system/sort-header.png)

[Open Sort Header at full size](design-system/sort-header.png)

1. **Inactive column** · The marker stays to the right of Size. The first action puts the largest file first.
2. **Descending** · The arrow shows the applied order. The button offers “Size, sort ascending.”
3. **Ascending** · Sorting changes Matches alone. Rejected keeps its own order and position.

**Size** sorted largest first shows a down arrow and announces the **applied** order on the column. The focused control offers the **next** action, “Size, sort ascending.” Keep both facts in sync with the displayed rows.

| State | Visual | Column semantics |
| --- | --- | --- |
| Fixed | Plain label | No sort control |
| Sortable, inactive | Muted two-way marker | Omit `aria-sort` |
| Ascending | Accent up arrow | `aria-sort="ascending"` on the `th` |
| Descending | Accent down arrow | `aria-sort="descending"` on the `th` |

Use sentence case, DM Sans 600 at 13px/18px. **Place the sort icon immediately to the right of every sortable label.** Keep that position for the inactive, ascending and descending states. Right-align numeric values and the complete heading in columns such as Items and Size. Hide the decorative arrow from assistive technology. One active column owns `aria-sort`. Keep the control visible without hover.

**Shared call** from [Download History](../../src/pullbox/ui/templates/partials/download_history_results.html#L23). The [shared template](../../src/pullbox/ui/templates/components/sort_header.html) owns icon placement for links, partial requests and local actions.

```text
sort_header(column, sort, history_href, test_id=id, control_id=id,
            target="#downloads-history-results")
```

The component renders a scoped heading and a real control, computes the next direction and owns the marker, accessible name and focus treatment. The caller supplies applied state, initial direction, alignment and one action strategy. It owns the query, routing, result grouping and successful state change.

| Caller | Activation and verification |
| --- | --- |
| [Library Browser](../../src/pullbox/ui/templates/pages/library.html#L208) | Use a link. Enter follows it. Opening the destination in another tab preserves the folder and requests the new order. |
| [Download History](../../src/pullbox/ui/templates/partials/download_history_results.html#L23) | Use a button. Enter or Space requests the partial update. From a filtered later page, verify page 1, matching URL, unchanged filters and restored focus. Keep the old rows and arrow on failure. |
| [Issue Search](../../src/pullbox/ui/templates/pages/issue_search.html) | Use a button for local ordering within the active tab. Reverse Size twice in Matches, switch to Rejected and back. Each tab keeps its own order and position. Sorting never moves a release between them. |

Start names A–Z, dates newest first and quantities highest first. Use workflow order for status and natural numbering for issues, so #2 precedes #10 ascending. Keep missing values last in either direction. Zero is a value. Compare sizes in the same underlying unit, keep equal values stable and apply formatting only for display. Preserve [route sorting](../../tests/ui/test_downloads_ui_routes.py#L840), [folder links](../../tests/ui/test_library_presenters.py#L8) and [Search History shell stability](../../tests/e2e/test_search_history_page.py#L233) while adding cross-table keyboard checks.

**Pilot coverage** · [Browser checks](../../tests/e2e/test_sort_header.py) verify icon placement and keyboard focus in Library Browser and Download History. The [Issue Search fixture](../../tests/e2e/test_issue_search_sort.py) exercises independent tab ordering. The [dedicated page tests](../../tests/e2e/test_issue_search_workspace.py) cover accepted arrivals, partial failures, focus and tab position.

### Query, filters and pagination

**Inventory** · [Numbered pagination](#29-numbered-pagination) · [Continuation and offsets](#30-continuation-and-offsets)

![Download History keeps search and filters beside the results. Its wide dock shows page 6. The narrow version moves Per page above the results and offers a direct jump.](design-system/table-tools.png)

[Open result controls at full size](design-system/table-tools.png)

1. **Page scope** · Clear filters preserves search and order. Page actions → Clear history applies across filters.
2. **Page 6 of 20** · Activate the current page to jump. Changing from 25 to 50 per page keeps result 126 visible on page 3.
3. **Narrow dock** · Move Per page to the result tools. Keep the editable page number and both directions in one 48px row.

Share one applied query across list and grid. Keep pending input separate. Combine the latest search, filters and sort even when a keystroke and heading activation overlap. Preserve the prior rows, counts, order, page, URL and dock on a failed request. Commit successful changes together. Keep focus on the initiating control. Where column headings are unavailable use a sort field selector and adjacent direction control. Apply local search, dropdowns and chips immediately. Wait until text composition finishes. Debounce remote typing by 300ms and run immediately on Enter. Reserve **Apply** and **Cancel** for costly or interdependent changes. Ignore superseded responses.

Keep frequent filters visible. Under **More filters**, expose hidden active values as removable chips until the corresponding controls are visible. Clearing a field or chip affects only itself. **Clear filters** preserves search and order. **Clear search and filters** removes both constraints and retains order. Keep summary counts near the heading. Keep search and filters on the left. Place the view switch and **Select** on the right. Use [selection tools](#selection-and-bulk-actions) in the same space for bulk work. Keep the review queue’s browse tools available until the first check.

| Workspace | Frequent controls in order | Clear history confirmation across all filters |
| --- | --- | --- |
| Download History | Search releases, Status, Client | Clear failed and cancelled entries. Keep pending imports and recoveries. |
| Import History | Search imports, Result, Client | Clear finished records. Keep active jobs, unresolved recoveries and files. |
| Search History | Search history, Type, Confidence | Clear finished searches. Keep running searches. |
| [Issue Search](#issue-search-and-acquisition) | One local **Filter results** beside Matches and Rejected, above the tabs when narrow | No history action. Filter both loaded sets, show matching and loaded counts per tab and keep the chosen tab. Never start a provider search. |

| Change | Results and selection |
| --- | --- |
| Sort | Return the active results to page 1. Preserve selected IDs and clear the range anchor. |
| Search or filter | Return to page 1 and clear selection when the collection scope changes. [Filtering a fixed review set](#switches-and-selection) preserves the chosen subset. |
| Page | Scroll results to the top. Retain eligible selections. |
| Per page | Keep the first visible record in view on its new page. |
| Table or grid | Preserve query, page, size and selection. |
| Back or an explicit URL | Restore requested state. A fresh sidebar visit starts the default collection with saved view and page-size preferences. |

Place the range at left, navigation in the middle and **Per page** at right in the [permanent dock](#permanent-footer). Keep embedded paging local. Share the [pager](../../src/pullbox/ui/templates/components/pagination.html) and the same page-number examples with client-rendered lists. Offer 25, 50 and 100, default 25, including Reading. Preserve existing valid saved sizes and URLs. Dense logs may start at 50 and offer 250. Embedded lists may use a fixed size and provider batches may impose limits. Avoid unbounded **All**.

Show all numbers through seven pages. Beyond that keep first, last, current and immediate neighbors, using noninteractive ellipses for gaps. Mark the active page with `aria-current="page"`. Use 36px controls with [independent touch targets](#focus-and-accessibility), 14px medium numerals and 16px chevrons named **Previous page** and **Next page**. Disable boundary controls in place. Activate the current number to jump and select its value for editing. When narrow, keep the chevrons and an editable **6 of 20**. Move **Per page** to the results tools if necessary. Enter commits a whole number in range. Explain an invalid entry and its allowed range above the dock without growing it. Escape restores the current value and focus. Blur cancels without moving focus back. Both clear the error.

On one page keep the count and adjustable page size without navigation. At zero show the scope and confirmed count without paging. An unpaged folder may show its name, file count and total size. If the last page empties, use the last valid page. Preserve prior results on failure with **Retry**. With [unknown provider totals](../../src/pullbox/ui/templates/components/metadata_result_tools.html#L50), page through loaded results and use **Load more** to fetch another batch. State the scope of local sorts and filters. Keep **Load more** available even at zero local matches if another batch exists. For a sequential cursor expose only the supported previous and next actions and the known position. Omit a speculative total, last page and direct jump.

### Table result states

**Inventory** · [Empty and loading views](#34-empty-and-loading-views) · [Live refresh](#36-refresh-and-live-regions)

![First load reserves the columns, a filtered empty result offers Clear filters, and a failed refresh keeps the last confirmed download with its timestamp and Retry.](design-system/table-states.png)

[Open table result states at full size](design-system/table-states.png)

1. **First load** · Reserve the real columns with static placeholders. Keep the dock useful without guessing a count.
2. **Confirmed zero** · Clear only the active constraints. Keep the order and show the scope in the dock.
3. **Refresh failed** · Keep the last confirmed rows and timestamp. Retry the read without repeating the operation.

Keep the frame, tools, headings and dock stable. Use the same state rendering for page loads, fragments and local results. Span the visible columns for a message. Follow [command outcomes](#command-outcomes) for writes.

| Evidence | What to display |
| --- | --- |
| No accepted data yet | Mark the results busy, announce loading once and hide the static skeleton from assistive technology. Keep fake rows out of counts, focus and selection. |
| Successful first use or inactivity | Offer a useful action such as **Add series** for an empty collection. Use quiet text for an idle queue or an empty folder. |
| Successful filtered zero | Offer **Clear search**, **Clear filters** or **Clear search and filters** according to the applied constraints. |
| Interrupted or failed read, no usable rows | Explain **Interrupted**, **Incomplete** or **Unavailable** and offer a scoped Retry. Withhold a final zero. |
| Partial results | Keep successful rows usable. Mark the count as partial, name the failed sources and retry only the affected source. |
| Repeat read | Keep the previous accepted view. Routine updates are silent. On failure mark the view stale, show the last success time and keep Retry near the results. A deliberate Retry owns its pending feedback. |

[Back to contents](#pullbox-design-system)

## 7. Status, feedback and live work

**Read status** · [Status and counts](#status-and-counts) · [Metrics and gauges](#metrics-and-gauges) · [Progress and Activity](#progress-and-activity)

**Respond** · [Loading, empty and error states](#loading-empty-and-error-states) · [Notices and toasts](#notices-and-toasts) · [Undo](#undo-and-recovery)

**Stay current** · [Live updates](#live-updates)

### Status and counts

**Inventory** · [Pills, status and counts](#31-pills-status-and-counts)

![Ownership fraction and gauge, an Activity badge for two jobs needing review, and separate reading progress at 70 percent.](design-system/status.png)

[Open status and counts at full size](design-system/status.png)

1. **48px ring · 4px stroke** · Give the fraction and percentage in text. Hide the ring for an unknown total.
2. **Status and count** · Two jobs need review, so Activity shows 2. This count takes priority over running jobs.
3. **4px inline progress** · Keep reading separate from ownership. Round incomplete progress down.

The feature supplies the entity type and facts. One shared mapping, proposed as `status_map`, translates each entity and state into a label, tone, symbol and precedence for tables, inspectors, filters, Activity and summaries. The [status badge](../../src/pullbox/ui/templates/components/status_badge.html) renders that result without an action. Add a new state to the mapping and test every consumer. Use **Unknown** with neutral styling for an unrecognized state.

| Entity | Principal state and separate facts |
| --- | --- |
| Issue or file | For a combined issue summary prioritize a blocking problem or required review, then active acquisition, ownership, intent and availability. Keep independent facts such as reading position and monitoring in their own fields. An owned, partially read issue under review still counts as owned. |
| Series or future release | **Monitored** or **Paused** describes the series. [Watching](#watch-activation) belongs to future interest. [Wanted and Missing](#releases-and-monitoring) can overlap and must never be summed. |
| Job | Show a confirmed outcome or its actual phase. Prioritize required decisions over routine activity in summaries. A lost connection changes freshness, never the recorded outcome. |

| Part | Standard |
| --- | --- |
| Badge | Tinted pill, 22px minimum, sentence case, 12px semibold. Add a 14px symbol for warning or failure. |
| Indicator | Steady 6px dot with text, or a distinct exception symbol. Avoid pulse and glow. |
| Count | 20px high, 11px/16px JetBrains Mono 600 digits. Show an exact zero for empty results. Hide a confirmed zero on activity and attention icons. Keep unknown counts distinct. |
| Icon count | 18px at upper right. Limit display to 99+ only when constrained. Provide the exact count and scope in the accessible name and on inspection. |

Use neutral for waiting or inactive, blue for working or informational, green for healthy or complete, amber for attention or usable stale data and red for blocked or failed. Attention takes precedence on Activity. With two jobs needing action and three running, show **2** and explain both groups inside.

### Metrics and gauges

**Inventory** · [Gauges and totals](#32-gauges-and-totals)

Pair a 13px medium DM Sans label with an 18px semibold JetBrains Mono value, grouped digits and explicit units. Separate related totals with spacing or dividers. Use an inline pair in tight spaces. Match the count, filters and scope at the destination. Label a subtotal that covers only one page.

For ownership, use a single 48px ring with a 4px stroke beside a fraction and percentage. In Classic use blue for partial and green for complete. Printer’s Ink keeps gauges and bars neutral and expresses status separately. Compare rows with 4px bars. Use text in the dock. With an incomplete catalog, show **9 owned · Total unknown** and omit the ratio. Never round incomplete ownership to 100%.

See [Dashboard](../../src/pullbox/ui/templates/partials/dashboard_briefing.html#L16) and [Pull List](../../src/pullbox/ui/templates/partials/pull_list_header.html#L6). On narrow Pull List layouts keep two key totals visible and move remaining figures to **Totals** in the body.

### Progress and Activity

**Inventory** · [Progress and jobs](#33-progress-and-jobs)

![8,024 of 20,000 files imported with overall and current file progress, elapsed time, ETA and the same job in Activity.](design-system/jobs.png)

[Open job progress at full size](design-system/jobs.png)

1. **Overall · 6px** · Keep count, percentage, elapsed time and ETA visible during scan and import.
2. **Current file · 4px** · Name the file and operation. Reset this bar immediately for the next file.
3. **Same job in Activity** · Keep both bars and timing in the scrolling list. Show paging controls only for multiple pages.

Use a solid rounded 6px overall bar and 4px subordinate bar. For both [scan and import](../../src/pullbox/ui/templates/partials/import_step_progress.html#L265), show total progress and current file progress together. Include the file, current action, completed count out of total, percentage, elapsed time, ETA and speed where available. Use JetBrains Mono 500 at 13px/18px for changing values.

Name each progress bar separately. Set `aria-valuenow` only for measurable work. Until then show the phase and known counts without a sweeping animation. Show **&lt;1%** for small positive amounts. Allow totals to grow and reserve 100% for the completed measure. Job completion requires a confirmed outcome. Show waiting, paused, retrying, finalizing, cancelling and rollback phases explicitly. Replace progress with outcomes at the end. Forty processed could mean 37 imported, two skipped and one failed.

Share each job ID across its workspace, queue and [Activity](../../src/pullbox/ui/templates/base.html#L437). The popover is 384px wide on desktop and fits the available mobile width. Pin its heading above the scrolling list. Show the job count. Pin a pager below the list only when there are more than 20 jobs, with 20 per page. Keep the detailed operation cards here. Each groups its own progress, source message and commands. Scan and import cards retain both bars, counts, file action and timing. Put attention first, retain access to every running job and show recent completions.

Offer secondary **Pause** or **Resume** when supported and quiet **View**. Explain what cancellation discards, rolls back or leaves saved before committing. Close Activity mid-import, navigate away and reopen it. The same job must continue with current counts.

### Loading, empty and error states

**Inventory** · [Empty and loading views](#34-empty-and-loading-views)

![Focus stays on the pending Save button. A failed progress check offers Check again. A tinted toast offers Undo.](design-system/feedback.png)

[Open loading and feedback at full size](design-system/feedback.png)

1. **One owner** · Keep focus and width stable. Use one spinner until the action ends or Activity takes over.
2. **Status is unknown** · Check the existing job. Resubmitting could start a second import.
3. **Tinted toast** · Offer Undo for a reversible action. Pause the timer on focus or hover.

Acknowledge input immediately. For commands, follow the [pending button](#button) rules for focus and repeat submissions. After 200ms, use one shared spinner for an unresolved foreground action. Use 16px standalone or in a compact button and 18px in a 40px button, including in dialogs. Reserve the full width for the pending label and spinner. Rotate once per second, static with reduced motion. A button spinner covers that action. Skip a second spinner in the body. End loading on error or job handoff. Background work belongs in Activity.

| Situation | Response |
| --- | --- |
| Predictable first load | Reserve geometry with a static skeleton. For a short unstructured wait use a labeled spinner as in [search loading](../../src/pullbox/ui/templates/components/comicvine_search_loading.html). |
| Refresh | Preserve visible data, covers and focus without flashing. Keep routine polling silent. Clear stale identity when switching records. |
| Successful empty result | On first use offer a next action with a restrained 32px icon. Use quiet text for inactivity. Offer the [appropriate clear action](#table-result-states) for narrowed results. |
| Partial or failed read | Identify the affected scope, effect and remedy. Retain usable data, query and edits. **Retry** only the failed read. |
| Failed progress read | Keep the job ID and last known status. Offer **Check again**. Reserve **Import failed** for a confirmed failure. |
| Uncertain write | Keep the original attempt and offer **Check status**. Follow [command outcomes](#command-outcomes) before any competing submission. |

### Notices and toasts

**Inventory** · [Alerts, notices and toasts](#35-alerts-notices-and-toasts)

Give each outcome one visible message and one announcement at the nearest useful scope. Show validation beside the field with a 16px icon. Use a tinted section or page notice for shared problems. Reserve a single banner below the header for verified application-wide conditions. Use 14px messages, a 14px semibold heading with 18px icon when needed and 13px supporting copy. See [settings notices](../../src/pullbox/ui/templates/components/settings_shell.html#L81).

Prefer local **Saved**, the changed monitoring state or the new Activity entry when those already confirm success. Keep errors, required restarts and recovery actions available in place. **Close** hides a message, **Dismiss** acknowledges it and **Resolve** addresses its cause.

Use a [toast](../../src/pullbox/ui/static/js/pullbox.js#L22254) for brief confirmation away from its source. Tint the surface by tone. Cap width at 320px with 8px corners, 14px text, an 18px icon and quiet close. Show at most two at lower right with 16px clearance from edge and dock. On phones center one above the keyboard, safe area and actions. Subtract 16px from each side of the usable width before applying the cap. At 320px with no side cutouts the toast is 288px wide.

Allow five seconds, pausing on hover, focus or hidden tabs. Support immediate dismissal and reduced motion. Combine repeated outcomes, drop stale messages and defer unrelated feedback during dialogs or reading. Announce once at the destination after navigation. Keep **Undo** reachable elsewhere.

### Undo and recovery

**Inventory** · [Notices](#35-alerts-notices-and-toasts) · [Reading state](#r2-reading-progress-and-completion) · [Matching](#42-matching-and-pickers) · [Preferences](#r3-reader-controls-and-preferences) · [Editable lists](#21-reordering-and-removable-values)

The five-second timer dismisses the toast only. Keep recovery beside the affected item while its last reversible change is still current. Recheck identity, permission and version before restoring. A newer change to that state supersedes Undo. Explain the conflict and show the current value instead of overwriting it. Unrelated edits have no effect.

- **Reading progress, completion or bookmark** · Use **Undo** on the issue or, after completion, in **Reading → Read**. Restore the previous position, completion and bookmark together. The next reading-state change for that user and issue ends recovery.
- **Rejected match** · Use **Undo rejection** in [Rejected matches](#intervention-and-matching) while the rejection exists. Restore eligibility without acquiring a file. Independent blocks stay in force.
- **Reader display preference** · Keep **Undo** in Preferences for the last change in the same scope. A new change in that scope or the end of the reader session ends recovery.
- **Staged removal or reordering** · Offer **Undo** in the editable list. Restore the item and its prior position until the edit is superseded, saved or discarded.

A destructive command with no supported reversal must explain that consequence before execution. Never substitute a temporary toast for a required decision.

### Live updates

**Inventory** · [Refresh and live regions](#36-refresh-and-live-regions)

Default **Automatic updates** on in Account. Sync the [preference](../../src/pullbox/ui/static/js/pullbox.js#L22022) across tabs. When paused, offer **Resume** and a manual **Refresh** read. Jobs continue. Explicit user actions still show results immediately. Distinguish commands like **Run checks** and **Refresh metadata** that start work.

Use one shared scheduler with per-view state. Features supply cadence and the fetch. Prevent overlap and reject replies for superseded queries, attempts or identities, including their effects on counts and messages. Poll active queues every 2–3 seconds, idle queues every 15–30 seconds, open Activity every 3 seconds and summaries every 30 seconds unless a dedicated event stream supplies updates. Schedule after completion. Suspend hidden reads and fetch once on return when enabled. Ignore stale responses. While paused or disconnected retain the confirmed state and timestamp. Replace stale speed and ETA with **Unavailable**. On failure offer a local **Retry**, then back off. Restore estimates only after a fresh measurement.

![Two snapshots sorted by progress show Cinder passing Night Signal while focus follows Night Signal. A completed job leaves the active count and offers View history.](design-system/table-live.png)

[Open live table changes at full size](design-system/table-live.png)

1. **Before refresh** · Downloads are sorted by progress. Details has focus on Night Signal.
2. **Next update** · Cinder moves ahead immediately. Keep the same scroll distance. Focus follows Night Signal.
3. **Completed in use** · Keep the row while it is in use. Remove it from active totals and open the same attempt in History.

**Live tables** · Prepare the changed results offscreen while the current view remains visible. Replace the results region, order and associated counts together as soon as ready, including during hover. Skip unchanged renders. Never blank the table, animate rows moving, show a polling spinner or wait for an Apply order command. Preserve the numeric scroll offset within the new bounds. A record may move relative to the viewport. [Changing page size](#query-filters-and-pagination) deliberately preserves the first visible record instead.

Keep presses, focus, inspection, open actions, expansion, eligible checks and drafts attached to stable IDs. Never deliver a pending click or key to the record now under it. Follow [menu safety](#row-action-placement). Flag a conflict on an edited field while accepting unrelated changes. Announce meaningful transitions once, without narrating each poll.

| Change | When it becomes visible |
| --- | --- |
| Ordinary rows arrive, leave or change order | Apply the current sort on every accepted update. Drop missing or ineligible checks immediately with one explanation and revised count. Reset the range anchor on reorder. |
| Late releases arrive in [Issue Search](#issue-search-and-acquisition) | The [documented exception](#exceptions) holds additions behind **Show N new**. Accept them into their assigned tabs in the current sort, preserving offset and eligible IDs. A fresh search replaces that snapshot. |
| A job finishes | Immediately remove it from active totals and offer **View history** by attempt ID. Retain its terminal row while focused, inspected, checked or hosting open actions. Retire obsolete commands and drop ineligible checks even if the row stays visible. Release it when the last interaction ends. History access never waits for a timer. |
| User returns or reconnects | Fetch once if enabled. Reconcile by stable ID and apply the same rules. Manual reads and command results still work while paused. |
| Logs arrive | Follow only at the bottom. Offer **Jump to latest** and a separate stream pause. |

Test the [download](../../src/pullbox/ui/templates/partials/download_queue.html#L30) and [processing](../../src/pullbox/ui/templates/partials/pp_queue.html#L6) queues against the same [pause preference](../../tests/e2e/test_accessibility.py#L276) while a menu is open. Complete a job, disconnect and resume without moving the user’s focus.

[Back to contents](#pullbox-design-system)

## 8. Dialogs and inspectors

**Container** · [Choosing a container](#choosing-a-container) · [Inspector](#inspector) · [Dialog frame](#dialog-frame)

**Decisions and devices** · [Confirmation and deletion](#confirmation-and-deletion) · [Mobile dialogs](#mobile-dialogs)

### Choosing a container

**Inventory** · [Dialog frame and host](#37-dialog-frame-and-host) · [Metadata editors](#47-metadata-editors)

| Task | Surface |
| --- | --- |
| Explain a value | Prefer secondary text. Justify a disclosure only for one or two optional lines without controls, lists, nested surfaces or independent scrolling. |
| Make one bounded decision | Center a dialog, for example to confirm a manual match. |
| Inspect consecutive items | Dock one right inspector for file properties, history or release diagnostics. |
| Work across steps or return later | Use dedicated pages for the [Series and Issue editors](#metadata-and-providers), chapter ordering and manual Issue Search, including on phones. Support opening in another tab and returning to filters, selection, expansion and scroll. Automatic search starts directly. |

### Inspector

**Inventory** · [History details](#28-history-details) · [File and folder picking](#40-file-and-folder-picking) · [Metadata editors](#47-metadata-editors)

Dock a 400px panel beside the resized workspace between the continuous header and footer. Use a 72px contextual header, 20px insets and independent body scrolling. Reuse the panel when another record opens. On the trigger for the inspected identity, show the open state and set `aria-expanded="true"` with `aria-controls` pointing to the inspector. Clear the former trigger’s expanded state when switching records. Keep [checked rows](#cells-and-row-actions) independent. Opening Properties never changes the bulk scope.

Keep the docked inspector nonmodal. Allow repeated inspection from the table without closing it. Reuse this body for Download History errors and release evidence. Change the identity immediately when switching records, clear the previous details and accept a reply only for the current open request. Ignore late replies after switching or closing. Keep loading and Retry local to the inspector. On removal, invalidate its commands and never silently open the next record. On close, restore focus to the current trigger by ID or a logical surviving results control.

Collapse the 240px navigation to its 72px rail temporarily when needed. Restore the prior preference on close and respect manual changes. Retain the folder tree while space allows. Preserve the useful minimum for the task, such as 480px for the [Library file list](../../src/pullbox/ui/templates/pages/library.html#L338) with identity and **Properties**. If docking would crowd the work, center the same content in a dialog or use full screen on mobile. Verify that closing after several [history](../../src/pullbox/ui/templates/partials/download_history_results.html#L160) inspections restores focus by record ID.

### Dialog frame

**Inventory** · [Dialog frame and host](#37-dialog-frame-and-host)

Use one frame for [provider linking](../../src/pullbox/ui/templates/components/provider_link_dialog.html#L6), [review](../../src/pullbox/ui/templates/partials/story_arc_review_dialog.html#L11) and confirmation. Callers supply title, optional context, body, actions, validation and dismissal policy. The frame owns layout, accessible naming, focus containment and restoration, inert background and scrolling.

| Part | Specification |
| --- | --- |
| Shell | Center at 448px for decisions, 576px for forms or 896px for comparison. Leave 16px viewport clearance on all sides. Use the card surface, 16px radius, 1px border, overlay shadow and 4px backdrop blur. Scrim opacity is 72% in dark mode and 42% in light mode. |
| Header | 56px simple or 72px contextual. Use 18px/24px DM Sans 700 and optional 14px regular context. Keep identity visible and repeat long identifying text in full in the body. A guided task can use an 18px icon in a 36px tinted square with 8px corners and a brief category. Keep routine and destructive titles plain. |
| Body | Use 20px padding, 16px horizontal on narrow screens. Allow 16px between fields, 24px between sections and at most two related columns. Scroll the body or the results below fixed controls, never both. |
| Footer | Pin one 56px row. Separate header and footer from body with 1px rules. Match body insets. Right-align 40px buttons with 8px corners and gaps. Use the [narrow decision rule](#mobile-dialogs) when the actions no longer fit. Keep **Cancel** before **Save** in visual and keyboard order. Put destructive initiation at far left and **Test** by its fields. |

Use a quiet 40px close control with an 18px glyph and a 44px touch target. Read-only footers need only neutral **Close**. Route all exits through one policy. Escape first closes an open child control. Permit backdrop dismissal only when safe. Replace content for discard confirmation instead of stacking dialogs. Escape there restores the draft. Explain any temporary exit restriction while committing. Retain input on failure.

### Confirmation and deletion

**Inventory** · [Confirm or review](#38-confirm-or-review) · [Deletion scope and recovery](#39-deletion-scope-and-recovery)

![Two independent confirmations showing records-only removal and a safe return to editing.](design-system/confirm.png)

[Open confirmations at full size](design-system/confirm.png)

1. **Scope before execution** · Default to records only. State what happens on disk. Recheck the selected scope before removal.
2. **One dialog at a time** · Keep the draft available until the decision is final. Focus the safe action first.

Give the [confirmation dialog](../../src/pullbox/ui/templates/components/confirm_modal.html#L120) an explicit neutral or destructive intent. State scope, consequences and recoverability. Focus the safe choice first. Omit the corner close on a simple choice. Pair **Keep running** with **Cancel import**, or **Keep editing** with **Discard changes**. Reserve solid destructive treatment for execution.

Use one confirmation for routine deletion. Require acknowledgment for linked arc impact and typing **CLEAR** for permanent import history removal. Typing never submits automatically. For [Series deletion](../../src/pullbox/ui/templates/components/series_delete_modal.html#L65) use one radio group. Default to records only. Offer records and files, then records, files and folders. Update counts, impact and complete paths on demand. Revalidate the reviewed scope before committing. Block stale decisions and reset acknowledgment when scope changes.

Distinguish **Detach file** (keep the file), **Move files to Trash**, **Delete permanently** and **Remove record** for a missing file. Default to skipping conflicts and make the effect on **Keep wanted** explicit for the last copy.

### Mobile dialogs

**Inventory** · [Dialog frame and host](#37-dialog-frame-and-host) · [Metadata editors](#47-metadata-editors)

![A short centered decision, a sort sheet and a full-screen dialog for a bounded Story Arc metadata edit.](design-system/mobile.png)

[Open mobile dialogs at full size](design-system/mobile.png)

1. **Centered confirmation** · Use Compact only when Standard cannot fit. Both actions retain a 44px hit area.
2. **Bottom sheet** · Keep a visible dismissal control. A swipe must always be optional.
3. **Full screen** · Keep a short Story Arc edit above the keyboard. Series and Issue editors stay on dedicated pages.

Center brief decisions. Use a bottom sheet with 16px upper corners for reversible choices, with a visible exit and no custom swipe requirement. Use a full-screen dialog for detailed inspection or a bounded form that needs typing space, such as correcting a Story Arc title. Keep dedicated editors on their own routes at every width. Keep close in the header, with a single row of actions when needed. Omit duplicate read-only footers. On a device, rotate with the keyboard open and a validation error present. Keep the record, draft, scroll and caret, with the active field and actions reachable above the keyboard and safe edges.

**Narrow decision rule** · At 320px, two 16px outer margins leave a 288px dialog. After its borders and 16px insets, the actions have 254px. **Keep editing** and **Discard changes** need about 268px at Standard. Use Compact for the pair, about 252px including the gap. Center both 36px buttons in separate 44px targets inside the same 56px footer. Keep the 40px close control with an 18px glyph where a close control is present.

If enlarged or translated labels still cannot fit, use a full-screen decision. Put the complete choices in the scrollable body if needed and omit the redundant action row. Never wrap a footer, shorten a consequence, reduce type or compromise touch clearance. The application dock stays a separate 48px row.

[Back to contents](#pullbox-design-system)

## 9. Library and discovery

**Workspaces** · [Workspace boundaries](#workspace-boundaries) · [Dashboard](#dashboard) · [Cover grids and lists](#cover-grids-and-lists)

**Records** · [Detail pages](#detail-pages) · [Editions and artwork](#editions-and-artwork) · [Metadata and providers](#metadata-and-providers)

**Discovery** · [Library search and profiles](#library-search-and-profiles) · [Adding a series or story arc](#adding-a-series-or-story-arc) · [Story arc order and updates](#story-arc-order-and-updates)

**Pull List** · [Releases and monitoring](#releases-and-monitoring) · [Watch activation](#watch-activation)

These are the target workflows. Source links locate existing implementations that may still differ. The [metadata contract](METADATA_DATA_CONTRACT.md) governs record identity, relationships, eligible sources and writes. Show only actions the user and current record support.

### Workspace boundaries

**Inventory** · [Registry workspace](#3-registry-workspace)

When the table, gallery or browser is the task, let it occupy the page. Put the title first, then context or tabs, any necessary controls and the results. Share the [workspace](../../src/pullbox/ui/templates/components/mission_control_workspace.html) and [table](../../src/pullbox/ui/templates/components/mission_control_table.html) structure. Separate regions with space, alignment and dividers. Give a subordinate table a boundary only when it clarifies ownership, such as files affected by one operation. Avoid nested cards.

**Check** the same workspace with one row and 500. Its edges, title and scroll owner should stay put.

### Dashboard

**Inventory** · [Dashboard and Health](#7-dashboard-and-health)

![Refresh dashboard uses two arrows. Library totals sit above a wide layout with Continue reading on the left and operational priorities on the right.](design-system/dashboard.png)

[Open Dashboard at full size](design-system/dashboard.png)

1. **Library overview** · Show collection totals first. The two arrows refresh the dashboard without starting a job.
2. **Continue reading** · Reuse the same reading controls. Stack the columns when space is limited.
3. **Operations** · Put decisions first, active work second and recent outcomes last.

Lead with a compact Library Overview. Pair a 48px ownership gauge with the exact owned fraction. Separate series and monitored counts, [Wanted and active acquisitions](#releases-and-monitoring), library size and free space. Put detailed breakdowns lower down. Label search yield with its reporting period and denominator. Derive totals from the same data as their destinations.

On wide screens, give Continue Reading roughly 40% and operations 60%, with one page scrollbar. Show up to four 96 × 144 covers. Stack when space runs out. On phones prioritize two headline metrics and two reading items with 84px-wide covers. Reclaim an empty shelf. Offer Add Series and import on first run. An established, quiet library needs no setup prompt.

Order operations by the work they need. Put blocked dependencies, storage problems and pending decisions in Needs attention. Link In progress to running work and Recent activity to recorded outcomes. Show a problem once, with its next action.

**Check** · Name the two-arrow button **Refresh dashboard**. Activate it while reading the second column of the [Dashboard](../../src/pullbox/ui/templates/pages/dashboard.html). Preserve the visible item, controls and position as counts change.

### Cover grids and lists

**Inventory** · [Grid, list and reading cards](#50-grid-list-and-reading-cards)

Share one cover frame, caption and action model across [Series](../../src/pullbox/ui/templates/partials/series_results_body.html), [Story Arcs](../../src/pullbox/ui/templates/partials/story_arc_results_body.html) and [Reading](../../src/pullbox/ui/templates/partials/reading_issue_card.html). Fit the full artwork into a reserved 2∶3 frame with a 6px radius. Start at 176px wide with 20px gaps on desktop and two columns with 12px gaps on phones. Keep title, year, publisher, ownership and exceptions such as Paused or Review in the caption. Keep More accessible without hover.

Open details from catalog artwork and the reader from reading artwork. Give selection its own checkbox. Standard list rows use 32 × 48 thumbnails in 64px rows. Prefer text for operational history. Remember the view per workspace. Preserve query, sort, filters, selection by ID, page size, position and focus through a view change.

**No flash is a release requirement.** Match the stable Series and Story Arcs behavior on Reading and Dashboard, where flashes have been reported. Keep existing content during refresh, decode visible replacements before swapping, defer offscreen artwork and reserve the same area on failure. Test a slow image, a failed refresh and a return from the reader.

### Detail pages

**Inventory** · [Detail heroes and covers](#51-detail-heroes-and-covers) · [Detail content and related records](#w1-detail-content-and-related-records)

![A 144px cover, a separate reading area, three detail tabs and text credit rows.](design-system/detail.png)

[Open detail header at full size](design-system/detail.png)

1. **144 × 216px** · Preserve cover proportions. Keep secondary facts beside the artwork.
2. **Dedicated reading area** · Keep Continue first on wide screens. Stack when it no longer fits.
3. **Three peer tabs** · Use text rows for credits. Open a profile inspector for portraits and context.

Use one record header. Place the title above 144 × 216 enlargable artwork and supporting details. Preserve capitalization, wrap long titles, accent the issue designation and use a 16px medium issue subtitle. Omit absent details. Keep the return destination and list state.

On wide layouts a vertical divider sets off reading. Prioritize Read or Continue over management and acquisition. If the bookmarked copy is unavailable, offer another readable copy when possible. Reclaim the space when reading is disabled. Stack on narrow screens. Let the header scroll away and keep three peer tabs accessible.

| Record | Default tab | Metadata | Files |
| --- | --- | --- | --- |
| [Series](../../src/pullbox/ui/templates/pages/series_detail.html) | Issues with filtering and catalog review | Series fields, alternate names and sources | Folder, files and rescan |
| [Issue](../../src/pullbox/ui/templates/pages/issue_detail.html) | Overview with synopsis, covers, credits, characters and story arcs | Issue fields, editions and sources | Individual copies and assignments |
| [Story Arc](../../src/pullbox/ui/templates/pages/story_arc_detail.html) | Reading order with reading progress | Arc fields and sources | Managed copies and sync |

Use compact text credit rows. Preserve bylines, roles and accepted identities. Reserve portraits and richer context for the inspector. Keep the record and relevant ownership, page or chapter progress in the footer.

For a shared record page, [tabs](#segments-and-filters) can restore **Files** from the URL. Keep one tab stop and require activation before loading a remote panel. Use a normal link for a separate destination, including a link to this record’s Files view from elsewhere.

**Check** a deep link to Files and a failed credits request. Honor the requested tab, isolate the failure and restore each tab’s filters, selection, focus and position on return.

### Editions and artwork

**Inventory** · [Variant count and gallery identity](#d4-variant-count-and-gallery-identity) · [Edition gallery and artwork selection](#w2-edition-gallery-and-artwork-selection)

![A single full-width row shows seven of fourteen covers, including a missing image, with arrows and a separate artwork choice.](design-system/gallery.png)

[Open cover gallery at full size](design-system/gallery.png)

1. **One horizontal row** · Fit complete covers across the available width. Scroll or use the arrows to see the rest.
2. **Preserve every edition** · Keep Cover F in its place even without art. Open an edition for more information.
3. **Independent choices** · Choose artwork changes the display cover. File assignment stays with the copy.

After the synopsis, show one horizontal strip when accepted alternates exist. Start with the primary, then variants and reprints. Fit complete covers across the available width. Recalculate when the inspector opens. Keep the selected item visible and align the last group to the end. A small set can share a row with credits. Hide navigation when everything fits. Support touch, trackpad, arrow buttons and keyboard without looping, autoplay or downward expansion.

Use two caption lines for designation, printing and ratio. Show binding, attribution, identifiers and credits in the inspector. Reuse the [cover viewer](../../src/pullbox/ui/templates/components/cover_modal.html). Distinguish art available on request from missing art. Never substitute a different edition silently. Use the saved variant name from core metadata consistently across the strip, copy picker and exports. After an edition merge or split, flag affected copy assignments for review.

In discovery without a local issue, show the reported total without a dead gallery link. Preserve unknown versus zero. Exclude the primary from alternate counts. A verified edition still counts when its thumbnail is missing.

**Check** five accepted alternates, one missing image and eight provider results. The gallery link says **5 variants**. Label the provider total separately. Changing display artwork leaves the [file assignment](../../src/pullbox/ui/templates/partials/issue_detail_library_file.html) and physical ownership intact. A file can remain Unidentified until the user explicitly saves an edition choice. Reading can show the copy’s own cover.

### Metadata and providers

**Inventory** · [Sources and provider links](#46-sources-and-provider-links) · [Metadata editors](#47-metadata-editors)

![The Issue editor shows provider ID links, last successful updates, verification and Unlink. Its inspector compares one field at a time.](design-system/provider.png)

[Open provider comparison at full size](design-system/provider.png)

1. **Effective value** · Show the effective value once. Link each provider ID and show when the last update succeeded.
2. **Field comparison** · Compare one difference at a time. Preserve precision and provenance.
3. **Draft before Save** · Preview what will change. Applying a draft choice never writes a file.

**Editor host** · Reuse [`editor_fields`](../../src/pullbox/ui/templates/components/metadata_editor.html#L55) for the controls, locks, provenance and draft values. Give Series and Issue edits their own URLs. Retire the dialog wrappers on those routes. Keep the [shared dialog frame](#dialog-frame) for a short Story Arc metadata edit such as a title or publisher correction. Use the [full-screen form](#mobile-dialogs) for that same task on a phone. Chapter ordering and multi-step work stay on dedicated pages.

**Check** · Open the Series and Issue editors in a new tab. In a separate same-tab test, change a field, use Back and choose **Keep editing**. Verify the draft and caret survive, then return to the original filters, selection and scroll after a confirmed exit. Editing a Story Arc title must leave chapter order and files untouched.

Show effective values first in the [metadata editor](../../src/pullbox/ui/templates/components/metadata_editor.html). Offer All fields and Differences. List a field once and compare alternatives in its 400px inspector. Omit a global Compare action on Linked providers.

- Name the actual source, including a copied or pinned value’s original provider. Show **Verified providers** for historical agreement without a recorded choice, From series for inheritance, Custom for a manual edit and Library for an unattributed saved value. Identify Pullbox derivations. Distinguish Not set and Cleared. Show Locked independently. Preserve a source change even when text matches. Separate unlocking from resetting to inheritance.
- Resolve genuine conflicts explicitly. Preview the result and destination, including the exact combined value when supported. If the record changes before Save, retain the draft and recheck affected fields.
- Link each provider ID to its external record. Show verification, last success and a quiet Unlink. Keep the exact timestamp accessible. Use the same field and provider rows in the Series and Issue editors. Keep suggestions separate. Use the [link dialog](../../src/pullbox/ui/templates/components/provider_link_dialog.html) to verify the run, publisher, year, issue, printing or chapters as appropriate. Preview values lost, replaced or retained, downstream effects and future link exclusions before unlinking.
- Test connection checks availability. Fetch values prepares proposals. Refresh metadata applies eligible changes. Report subsequent file sync independently. Retain saved values through outages, retry the failed source and send stale identities to review.

Provide Global, Core metadata, Issue catalogs, Artwork and Story arcs priorities. Show the effective global order or a custom order. Preserve custom drafts, retain disabled providers’ positions and omit unsupported choices. GCD Local and API share identity but can rank separately. Choose eligible values per field. Reordering alone writes no metadata.

**Check** an unavailable preferred source. Keep its protected saved values, manual edits, locks and deliberate clears intact.

### Library search and profiles

**Inventory** · [Global library search and exploration](#d1-global-library-search-and-exploration)

Search local library records and accepted relationships. Include titles and aliases, issue designations, series, arcs, creator bylines and roles, characters and incarnations, teams, universes, locations, publishers, imprints and exact ISBN or UPC. Leave descriptive text to advanced search and paths to Library Browser.

Group up to eight suggestions by entity. Represent distinct issues once. Promote a clear winner once while keeping the other groups accessible. Popularity alone cannot resolve ambiguity. Enter opens all results for an ambiguous query. Arrow keys and Enter open an explicit selection. Follow the [shared search keys](#search-and-recent-terms) for Escape and recent terms. Dismissing suggestions must leave the query intact.

Search opens an addressable profile. A contextual credit opens an [inspector](#inspector), full-screen on phones. Migrate the [existing profile dialog](../../src/pullbox/ui/templates/components/profile_dialog.html) to that pattern. Open profile carries filters into the same [exploration results](../../src/pullbox/ui/templates/partials/subject_issues.html). Separate membership totals from ownership. Keep labels without accepted identity keys as plain text.

**Check** Batman across titles and characters. Jonathan Hickman or Earth-616 may warrant a top match when identity is unambiguous.

### Adding a series or story arc

**Inventory** · [Discovery results](#44-discovery-results) · [Add and find records](#45-add-and-find-records)

Keep Search library local. Carry the query into provider discovery only on request. Expose direct desktop shortcuts for [Add Series](../../src/pullbox/ui/templates/pages/add_series.html) and [Add Story Arc](../../src/pullbox/ui/templates/pages/story_arc_add.html). On mobile place Search library first in the navigation drawer and group the two destinations under Add.

Share flat result rows and merge only verified identities. Open an existing record. Review opens an intermediate decision. Add commits. Review the series destination and search policy in a dialog. Give arc membership and order room on the dedicated page.

**Check** a return from contextual matching. Restore the originating record, query and selection. Recheck for a concurrent add before committing.

### Story arc order and updates

**Inventory** · [Story arc review](#53-story-arc-review)

Keep reading primary. Enter **Manage order** explicitly. Stage chapter moves with drag, directional controls or a position across pages. Offer Undo, Cancel and Save. Save changes the logical order. Inspect additions without losing place.

Treat managed file moves separately. Offer only supported adjacent moves. [Preview](#operation-previews-and-conflicts) affected paths, protect library originals and let a failed file sync resume without repeating the order edit.

Use provider order for a new arc only with reliable ordering evidence. Record which source field establishes sequence. Identity and response order alone cannot establish placement. Preserve existing choices. A monitored arc accepts verified new chapters automatically. Insert at a verified provider position or append in custom order and flag placement for review. Preview switching back to provider order. Preserve exclusions, skipped chapters and local edits. A provider omission alone cannot remove a chapter. Treat secondary sources as reference. Check [catalog ordering](../../src/pullbox/services/story_arc_catalog.py) before relying on response order.

Show running sync in Activity and group completed additions by arc in Recent activity. Blue New clears for that reader on viewing. Amber Review persists until resolution and also appears in Needs attention. Both can apply to one chapter. Notifications are deferred until after v2.0.

**Check** an insertion before the current chapter. Flag the earlier addition and keep the bookmark on the same issue and page. Viewing the addition leaves reading progress intact.

### Releases and monitoring

**Inventory** · [Pull List and release navigation](#d2-pull-list-and-release-navigation)

Use a weekly list as the only calendar. Move between available weeks and return directly to This week. Align statuses and actions across standard and compact rows. Preserve week, filters and return position. Distinguish an empty week from unavailable release data.

| View | Columns in display order |
| --- | --- |
| What’s New | Release, Issue, Publisher, In-store date, Variants, Pulls, Rating, Price, Status, Action |
| Pull List · Releases | Release, Issue, Publisher, In-store date, From, Variants, Status, Action |
| Pull List · Monitoring | Series, Owned / total, Wanted, Active, Missing, Status, Actions |
| Pull List · Watching | Series, Year, Publisher, In-store date, Library, Status, Action |

Keep What’s New flat across the week. Group Pull List releases by in-store date with a count. Sort within groups, repeat the heading across page boundaries and count each issue once. From shows Series, Story arc or Both. Group variants with the primary release. Keep the date column and move rescheduled items to the correct week.

On [Monitoring](../../src/pullbox/ui/templates/partials/pull_list_results_body.html), pair the owned fraction with a 4px bar. Show Monitored or Paused and expose Search wanted, Pause or Resume as applicable. Wanted describes acquisition intent. Active counts queued, paused, downloading and processing work. Missing counts released gaps without a registered copy or active acquisition. Keep Missing as a measure only. Use the [issue status mapping](#status-and-counts) for a combined summary. Monitoring remains a separate series state.

**Check** a series with seven of nine issues owned. With one upcoming and one released gap, both wanted and neither active, show 7 / 9 owned, 2 Wanted, 0 Active and 1 Missing.

### Watch activation

**Inventory** · [Watch activation and identity](#d3-watch-activation-and-identity)

![One release before Watch, while Watching, and In library after automatic activation.](design-system/watch.png)

[Open Watch activation at full size](design-system/watch.png)

1. **Before the date** · Offer Watch for a verified future run. These are three moments for the same release.
2. **Watching** · Show the destination library. Cancel clears the Watch and restores the ordinary release row.
3. **On the due refresh** · Add once as Monitored. No second publication signal is needed.

Offer Watch for an eligible future run. Show **Watching**, its destination and **Cancel**. Cancel clears the Watch and returns the release to its ordinary state. For an existing run show In library and View. After release, offer Add for a known eligible run. Reserve Find series for a real identity conflict, such as two catalog records pointing to different runs. Keep resolution on the existing row.

On the first scheduled refresh on or after the eligible primary release’s current in-store date, automatically add the verified run as **Monitored**. Do not ask for a second publication flag or a manual exact-match decision. The date is sufficient publication evidence. Respect postponements and retry temporary outages. Recheck identity, primary catalog issue, permissions, writable destination, duplicates and paused runs. A variant alone cannot activate a Watch. Successful activation moves the run from Watching to Monitoring. Keep internal lifecycle labels such as Promoted and Cancelled out of the UI. Normal release matching follows separately.

**Migration check** · The [publication check](../../src/pullbox/services/whats_new_actions.py), [refresh service](../../src/pullbox/services/whats_new_refresh_service.py) and [Watch tests](../../tests/integration/metadata_identity/test_watch_release_refresh.py) still reflect an additional publication gate. Test activation on the in-store date, a postponed date and a concurrent manual add. Preserve the other safeguards.

[Back to contents](#pullbox-design-system)

## 10. Files, queues and administration

**Files** · [Library Browser and path selection](#library-browser-and-path-selection) · [File metadata and maintenance](#file-metadata-and-maintenance) · [Operation previews and conflicts](#operation-previews-and-conflicts)

**Acquisition** · [Issue Search and acquisition](#issue-search-and-acquisition) · [Downloads and Processing](#downloads-and-processing) · [Intervention and matching](#intervention-and-matching)

**Maintenance** · [Collection import](#collection-import) · [Utilities](#utilities)

**Administration** · [Settings](#settings) · [Authentication and access](#authentication-and-access) · [System and Health](#system-and-health)

Each operation owns its scope, eligibility rules and recovery. Reuse the same selection controls, preview, status language, progress and job identity from launch through history. Keep the initiating record and the affected files identifiable throughout.

### Library Browser and path selection

**Inventory** · [File and folder picking](#40-file-and-folder-picking)

![File 011 is checked, 012 has a filled Properties icon and an open 400px inspector, and 013 has keyboard focus. The toolbar and dock show 1 selected.](design-system/library.png)

[Open Library Browser at full size](design-system/library.png)

1. **Shared title inset** · Use the entire page. The folder tree begins below the title and stays inside the workspace.
2. **Folder and file panes** · Keep the current path visible. Use 36px folder rows with a pointer. Move the tree to Folders when space is tight.
3. **400px inspector** · File 011 is checked. The filled icon marks 012. Focus on 013 leaves both unchanged.

Align the [Library Browser](../../src/pullbox/ui/templates/pages/library.html) title at the normal 24px desktop inset above both panes. Start the tree below the heading. Scroll folders and files independently. Use 36px folder rows on pointer-only layouts. On touch screens, including wide tablets, give the chevron and folder name separate targets at least 44px high and wide. The chevron expands a branch and the name navigates. Keep root and current folder in the breadcrumb. Put hidden ancestors in a menu. Preserve filename extensions and support copying the full path.

Properties updates one 400px docked inspector. Fill the Properties icon for the open file. Reserve the leading edge for the current folder and the ring for keyboard focus. Keep checked IDs independent. Opening or closing Properties leaves the checked count in the dock unchanged. Temporarily collapse desktop navigation to the rail and move the tree to **Folders** as needed to retain at least 480px for files. When that no longer fits, use the single-file fallback and full-screen details on phones. Show properties even for unmatched files. Keep **Properties** visible. Pair it directly with a sole second action. For a writable file with several management actions, use [More](#row-action-placement) for Rename, Rename automatically, eligible conversion and Delete. A read-only file with only Properties has no More.

Use the same tree and list in the [picker](../../src/pullbox/ui/templates/components/file_browser.html). Leave management commands in the browser. Support an editable path and Browse, Use this folder, a radio choice with Choose file, or explicit multi-selection with Add 3. Distinguish selecting matching files from selecting all files in a folder. Explain recursion, overlapping folders and permissions before handoff.

**Check** the picker with three files selected across two folders. Keep the total and scope visible through filtering, reveal hidden selections and restore the caller’s focus on return. In the browser, inspect an unchecked file while another is checked. Run the [selection, inspection and focus check](#selection-and-bulk-actions). The toolbar and dock still report **1 selected**.

### File metadata and maintenance

**Inventory** · [File metadata and maintenance](#48-file-metadata-and-maintenance)

Identify the managed primary, additional copy, referenced original or arc copy before offering writes. Show the destination and available operations for each. **Save** updates the library record. **Update comic** writes selected embedded XML. Show a shared field once when documents agree and separate mappings when values conflict. **Write series.json** targets one series folder. Distinguish creation, update, current, skipped, read-only and review outcomes. Rescan checks registration. Sync propagates supported changes.

Start a bulk update with no fields chosen. Preview eligible files in the background. Start **each new preview with zero selected files**. **Select visible** covers eligible rows on this page. **Select all ready** selects the exact eligible IDs across pages in the reviewed scope. Keep the chosen subset and report hidden selections while filtering or paging the same preview. Omit protected values and ineligible copies. Require a nonempty, explicit selection before writing.

**Migration check** · The [current selection logic](../../src/pullbox/ui/static/js/series-metadata-propagation.js) preselects files. Apply the empty start alongside the [propagation rules](SERIES_METADATA_PROPAGATION.md). Interrupt a partial write. Resume the original job with the same approved IDs and completed outcomes. Retry only verified unfinished writes. A canceled preview grants no write approval.

### Operation previews and conflicts

**Inventory** · [File maintenance](#48-file-metadata-and-maintenance) · [Selection](#9-select-mode-and-bulk-actions) · [Confirmation](#38-confirm-or-review) · [Deletion and recovery](#39-deletion-scope-and-recovery)

For a single change stack Current and Proposed, show the common path once and highlight changed parts. For batches use a comparison table with a status per file. Separate warnings, naming conflicts, blockers and unchanged items. Mark both sources when two files resolve to the same destination. Never overwrite implicitly.

Resolve or remove blocked hand-picked items before proceeding. For a folder or whole library, summarize eligible and excluded totals and allow eligible work to proceed. Filters change the view only. Use the exact execution count on **Queue**.

Bind approval to the reviewed fields, source files, versions, options, destinations and selected IDs. Changing the selection requires a fresh confirmation. If the inputs, paths or evidence change, keep draft resolutions, mark the preview stale and refresh it before approval. Recheck before execution. Cancel stops unfinished work. Report completed changes separately and offer rollback only where supported. [Check status](#command-outcomes) for uncertain writes before retrying.

**Check** a destination created after preview. Stop that collision and expose a revised decision. Distinguish moving to Trash, Delete permanently, Detach file and Remove record by what happens to disk contents and library registration.

### Issue Search and acquisition

**Inventory** · [Acquisition and result actions](#49-acquisition-and-result-actions)

![One Filter results field serves both tabs. Grab and Review each sit beside a direct Details button. Retry Atlas NZB and Show 3 new remain separate.](design-system/acquisition.png)

[Open Issue Search at full size](design-system/acquisition.png)

1. **One results table** · Filter both tabs locally. Sort Matches and Rejected independently.
2. **Partial success** · Retry only the failed source. Show 3 new accepts late releases into this search.
3. **Scope before acquisition** · Pair Grab or Review with Details. A pack covering extra issues needs review.

Open [manual issue search](../../src/pullbox/ui/templates/pages/issue_search.html) on its dedicated page. Reuse one [sortable table](#sort-header) across all sources. Start in **Matches**. **Rejected** uses the same columns. Use one [Filter results field](#query-filters-and-pagination) across both tabs. Sort within each tab and retain its order and position when switching. Keep [incoming results](../../src/pullbox/ui/templates/partials/issue_search_results.html) in their assigned tab.

Retain release identity, coverage, source, size and source-specific availability such as seeds or Direct Connect slots. Merge only proven duplicates. Show evidence, confidence and rejection reasons in the inspector. **Automatic search** applies acquisition rules. **Manual search** lets the user choose. **Find alternative** returns to relevant candidates. **Download** saves an owned file.

| Result | Row action and consequence |
| --- | --- |
| Eligible single issue without a warning | **Grab** submits once. |
| Additional issues in a pack, uncertain coverage, replacement or permitted override | **Review** opens one decision showing requested issue, actual coverage, source, destination and consequences together. Name the final action, such as **Grab pack** or **Replace copy**. Keep an existing copy until its replacement passes validation. A pack never guarantees every issue will import. |
| Blocked or ineligible without an override | Explain the reason. Prevent submission, including from the inspector. |

Recheck eligibility at commit. While a submission is pending or uncertain, guard every competing acquisition for the affected issue across rows and details. Apply the shared [command outcomes](#command-outcomes). On acceptance show **Download queued** and link to [Downloads](#downloads-and-processing). Recheck the issue’s active acquisition before allowing another Grab.

**Check** slow and failed sources. Name each failed source and retry only that source. Keep successful rows stable and offer [Show N new](#live-updates) with the count. After all sources settle, open **Rejected** once if there are rejections and no matches, unless the user has chosen a tab. A filter hiding matches must never switch tabs. Preserve the originating issue and query.

### Downloads and Processing

**Inventory** · [Queues and history](#4-queues-and-history)

Keep [Downloads](../../src/pullbox/ui/templates/partials/download_queue.html) and [Processing](../../src/pullbox/ui/templates/partials/pp_queue.html) separate. Share Queue and History, link related job IDs and retain prior attempts. Show transfer rates and meaningful remaining time for active transfers. Distinguish paused and unknown progress. Show processing stages and affected files. Apply [row action placement](#row-action-placement). A failed download can expose Retry and Details directly with additional commands in More. Open technical history in the [shared inspector](#inspector).

Follow [live updates](#live-updates). Keep a completed job visible while it is selected, focused, under inspection or has an open menu. Exclude it from active totals immediately. Offer **View history** for that attempt without delay and release the row once those conditions clear. **Pause updates** affects the view only. On disconnect, retain the last confirmed stage with its timestamp and suppress stale speed and ETA.

- **Reconnect** links the verified original client job after an uncertain submission. **Clear hold** leaves any transfer running and sends nothing. **Remove entry** affects history only. **Cancel download** asks the client to stop and can affect partial files.
- **Switch source** opens one dialog with the next ranked verified source preselected. Allow another eligible choice. Show lost progress and possible quota cost before confirmation. Skipping a route for this release leaves unrelated releases available.

**Check** a stale queue after reconnecting. Revalidate the job before changing it and retry only the failed stage where supported.

### Intervention and matching

**Inventory** · [Matching and pickers](#42-matching-and-pickers)

Use [Intervention](../../src/pullbox/ui/templates/pages/intervention.html) for acquisition decisions and the [matching queue](../../src/pullbox/ui/templates/pages/matching_queue.html) for file identity and recovery. Give Rejected matches its own tab. Keep active review, recovery and history distinct. Lead comparisons with mismatches. Make confidence secondary and provide All fields for verification.

Apply the [same scope](../../src/pullbox/ui/templates/partials/intervention_list.html#L226) wherever these commands appear. Skip redundant review acknowledgments. Clearing history leaves active decisions and blocks intact.

| Command | Scope and recovery |
| --- | --- |
| Approve | Accept this acquisition. Revalidate the release and show any combined [review](#issue-search-and-acquisition) once. Bulk decisions identify eligible items and separate individual reviews. |
| Reject | Exclude this title for the current issue only. **Undo rejection** in **Rejected matches** restores eligibility for future searches. It preserves independent blocks and starts no download. |
| Block release | Confirm the exact release title and the impact across **all issues and sources**. Manage the block in **Blocklist**. Keep route-specific exclusions separate. |

**Check** an incorrect candidate. Provide manual resolution. Match file registers ownership without changing file contents. Assign issue stages an import decision. Link issue associates a provider identity. Return to the next unresolved item while retaining filters.

### Collection import

**Inventory** · [Import review and recovery](#41-import-review-and-recovery)

![After one assignment, Review import shows nine selected files to copy into /comics and one already owned. Open issue leads to replacement.](design-system/import.png)

[Open import review at full size](design-system/import.png)

1. **Count each file once** · Resolve the ambiguous file to reach 9 Ready. Import only the Ready files explicitly selected.
2. **Replacement starts here** · Open the issue, choose Import file and compare the two copies before replacing anything.
3. **Summarize the selection** · Confirm the mode, destination and totals by reason. Check owned files in Excluded.

Keep the five stages of Source, Analyze, Review, Import and Finish. Support folder and Mylar3 sources. Explain **Copy into library** and **Keep in place** before scanning. Preserve the [import safeguards and recovery state](IMPORT_REVIEW_RECOVERY.md) through navigation and interruption. The following three tabs replace the older Step 3 presentation and **Import all ready comics** shortcut. Keep existing identity, archive, destination and signed review checks.

| Tab | Membership and action |
| --- | --- |
| Review | Files awaiting a decision. Compare metadata and copies before assigning an issue. Keep missing Mylar references visible with their own count, outside available file totals. |
| Ready | Eligible files. Import only explicitly selected IDs. **Select all ready** covers eligible files across pages. Show selection changes from an assignment. Preserve the chosen subset across filtering. Newly eligible files never join silently. |
| Excluded | Already owned, duplicate, skipped or blocked files, with reasons and applicable remedies. A similar name alone cannot establish an identical copy. |

Count each available source file once, even within mixed series. Filter by reason. Start **replacement** at Excluded → Already owned → Open issue → Import file → Choose file → Replace file. Compare both copies and explain the consequence for the original. Return to the same review position and revalidate the affected records.

**Review import** summarizes the selected total, handling mode, destination and exclusions by reason, including pending decisions and Ready files left unchecked. For **Copy into library**, show the destination root. For **Keep in place**, say that files remain at their original paths and only library registrations change. Let the user return to Review, Ready or Excluded to inspect each reason without losing the selection. Bind approval to that selection, mode and destination. Recheck all three before execution.

**Finish** shows actual imported, failed and excluded totals by reason. Count registrations for in-place imports. Show the count and link to that import’s [Follow-up](IMPORT_REVIEW_RECOVERY.md#import-follow-up) for pending, unselected and failed work. Leave individual records in review or job detail. Omit unrelated database checks.

**Check partial selection** · Start with 8 Ready, 1 Review and 1 already owned. Leave the unresolved match in Review and select 7 Ready files. Confirm 7 included and 3 excluded with reasons. Change the destination and verify the previous approval expires. Approve the revised summary and let one selected file fail. Finish reports 6 imported, 1 failed and 3 excluded. The failed file, unselected file and unresolved match count as 3 in Follow-up. The owned file needs no action.

During both [scan and import](../../src/pullbox/ui/templates/partials/import_step_progress.html), show a 6px overall bar and 4px current-file bar. Include completed count out of total, percentage, filename, current action, elapsed time and ETA. Indicate indeterminate work honestly while measurements are unavailable. Keep the same job accessible from [Activity](#progress-and-activity) and Queue.

**Check** a 20,000-file import with one slow archive. Its current action and progress should remain visible while the completed count stands still. Leave, return and resume after interruption without double-counting completed files or adding newly eligible files.

### Utilities

**Inventory** · [Tool headers and launchers](#6-tool-headers-and-launchers) · [Combined metadata utility](#d5-combined-metadata-utility)

Use a flat launcher grouped by purpose, two columns when space permits, with Tools, Queue and History. **Queue every execution**, including quick runs and heavy previews. Local filtering, validation and reviewing saved results remain immediate. Confirm acceptance in place with **View job**. The user can leave or follow the same job in Queue and Activity. Recover it from History. Offer cancel, resume and retry only when supported.

Use one **Library metadata** entry for [Reconcile](../../src/pullbox/ui/templates/pages/utilities_reconciliation.html) and [Refresh library metadata](../../src/pullbox/ui/templates/pages/utilities_enrichment.html). Group tasks by **Series and issues**, **People and characters** and **Record checks**. Identify which operation each task invokes before queueing. Keep the [metadata contract](METADATA_DATA_CONTRACT.md) and separate approvals for each operation.

| Operation | Scope and effect |
| --- | --- |
| Refresh library metadata | Fetch provider values. Default to Missing values only. Require opt-in for eligible existing values and preserve manual values, locks and deliberate clears. |
| Reconcile | Review saved library evidence offline. Apply only reviewed changes within the completed scope after rechecking source, locks and record version. |

Hand off only completed Refresh records to Reconcile. Never extend an issue selection to its siblings. Reopen saved comparisons without rereading files. Separate verified gaps, disagreements, protected fields, optional cleanup and file-only differences. Recheck the original file and checksum before saving. A manual decision, including keeping the library value, is protected. A verified gap fill retains its embedded source. Save decisions, provenance and receipt together. Compare again before resolving remaining fields on that record.

Neither operation authorizes file writes, new links or catalog expansion. In [conflict review](../../src/pullbox/ui/templates/partials/metadata_conflicts.html), preserve the saved run and decisions. Keep the original evidence visible when grouping identical values or verified aliases. A recommended value remains unselected until accepted.

**[Synchronize library metadata](../../src/pullbox/ui/templates/pages/utilities_synchronize.html)** is a separate, explicit library-to-files operation. Preview the resulting values and destinations for series.json and managed comics. Manual approval is independent of automatic write settings. Recheck identity, revision, field decision, size protections and checksum. Preserve ownership, unsupported fields and nested XML. Retry without fetching providers, converting comics or accepting file values back into the library.

**Check** a stale proposal after a manual edit. Preserve the edit, identify affected proposals and return to the existing job for review.

### Settings

**Inventory** · [Admin pages](#5-admin-pages)

![Flat Display settings with aligned controls, a dirty form action row and an independent 48px footer.](design-system/settings.png)

[Open Display settings at full size](design-system/settings.png)

1. **Flat sections** · Use one heading, aligned control edges and a single divider per boundary.
2. **Explicit draft** · Only Date format is pending. Reset restores its saved value.
3. **Independent footer** · Preserve useful context in the single-line dock. Form actions stay with the form.

Use grouped text navigation, **Find a setting** and a compact grouped destination picker on mobile. Preserve all ten [settings destinations](../../src/pullbox/ui/templates/partials/settings_tabs.html).

| Group | Destinations |
| --- | --- |
| Application | General, Display |
| Library | Media management, Metadata |
| Acquisition | Search, Indexers, Download clients, Direct downloads, Challenge resolvers |
| Maintenance | Utility defaults |

Group settings by save scope. Apply [theme, appearance and density](#theme-and-appearance) immediately. Date and time formats stay in the draft until **Save**. **Reset** restores saved values only within that draft. Preserve edits during navigation.

Follow [credential testing](#credentials). Distinguish **Test saved** and **Test draft** and identify the destination. A changed server requires a new credential before testing. Keep the saved configuration until Save succeeds. Relevant edits invalidate earlier test results. Show inherited values, fallbacks, read-only environment overrides and unmet prerequisites. Hide genuinely unavailable capabilities. Keep execution in Utilities.

**Check** every existing setting key against its destination, including conditional controls omitted from examples. Detect concurrent changes before saving and keep local input available for resolution.

### Authentication and access

**Inventory** · [Standalone and recovery](#2-standalone-and-recovery)

Use illustrated split [sign-in](../../src/pullbox/ui/templates/pages/login.html) on desktop and a centered form on mobile. Reserve illustration space and avoid flashing the authenticated shell. Show [initial setup](../../src/pullbox/ui/templates/pages/setup_initial.html) requirements as a checklist. Keep account identity, My account and Sign out in the person menu.

Keep setup, sign-in and [standalone recovery](../../src/pullbox/ui/templates/pages/database_unavailable.html) independent of authenticated navigation and the page dock. Recovery must still show the problem and a keyboard-accessible **Retry this page** link when scripts, styles, fonts or normal shell data fail. Retry reads the page safely. Never replay an interrupted write.

Give each [credential](#credentials) a dedicated action and explicit saved state. Verify changes where required. Explain when a generated value is visible only once and provide Copy before dismissal. State the impact of revocation. Keep File safety and Audit log accessible in [Security](../../src/pullbox/ui/templates/pages/security.html).

**Check** session expiry mid-edit. Return to the original destination after sign-in, recover safe draft fields and request sensitive values again. Recheck permissions and saved state before repeating a write.

### System and Health

**Inventory** · [Logs and job detail](#43-logs-and-job-detail)

Keep About, Backups, Tasks, Log files and Support under [System](../../src/pullbox/ui/templates/pages/system.html). Keep [Health](../../src/pullbox/ui/templates/pages/health.html) available as a diagnostic destination. Show versions, last check and data freshness. Distinguish stale, unavailable and Not checked. Refresh retrieves known state. Run checks starts diagnostics. Run starts a task.

Show backup compatibility, SQLite or PostgreSQL recovery requirements, restart impact and the recovery path before consequential actions. Preserve diagnostic history and return context across links. Give [logs](../../src/pullbox/ui/templates/components/log_viewer.html) the full workspace with an inspector. Preserve filters and reading position and count new entries while the user reads earlier events.

**Check** an interrupted operation with an unknown outcome. Use [Check status](#command-outcomes) before offering another write. Keep the original attempt and its diagnostics reachable.

[Back to contents](#pullbox-design-system)

## 11. Reading and the comic reader

**Library** · [Reading workspace](#reading-workspace) · [Reading progress](#reading-progress)

**Reader** · [Controls](#reader-controls) · [Page layout and gestures](#page-layout-and-gestures) · [Navigation](#reader-navigation) · [Recovery](#reader-recovery)

### Reading workspace

**Inventory** · [Reading workspace and lists](#r1-reading-workspace-and-lists)

Share the Continue row between [Reading](../../src/pullbox/ui/templates/pages/reading.html) and [Dashboard](../../src/pullbox/ui/templates/partials/dashboard_continue_reading.html). Keep uncropped art, issue designation, context, progress and one primary action. Use 260px as a starting column width. At 320px use one row per item with art beside identity and progress, then actions below both. Apply [row action placement](#row-action-placement) and preserve separate 44px targets. Use the [cover grid](#cover-grids-and-lists) for Want to read and a compact history for Read. Keep the dock meaningful and apply [no flash](#no-flash) on every update.

![Continue rows with full covers and separate progress, completion and bookmark actions.](design-system/reading.png)

[Open reading rows at full size](design-system/reading.png)

1. **Stable entry** · Open Continue on a fresh visit. Leave it selected even when empty.
2. **Shared reading row** · Keep the art and progress stable across Reading and Dashboard.
3. **Phone · 320px** · Place actions below the cover and progress. Keep 44px touch targets and a single line in the dock.

| Tab | Behavior |
| --- | --- |
| Continue | Default on fresh entry even when empty. Offer a shortcut to Want to read. Honor explicit links and return state. |
| Want to read | Prefer covers. Offer the compact list and filter by file availability. Removing a bookmark keeps progress. |
| Read | Use a compact dated history. Preserve completion when a reader opens the cover again. |
| Lists · future | Expose a dedicated tab when persistence exists. Support multiple memberships, preserve CBL order and retain position on completion. Removal affects just that list. |

### Reading progress

**Inventory** · [Reading progress and completion](#r2-reading-progress-and-completion)

![Tideline #12 stays bookmarked on page 8 while the reader inspects page 24. Undo after Mark read restores both.](design-system/position.png)

[Open reading progress at full size](design-system/position.png)

1. **Last saved position** · The issue is bookmarked. Continue opens page 8.
2. **Inspection only** · Close now and Continue still opens page 8. Mark read is an explicit choice.
3. **Confirmed completion** · After a successful save, Undo in Reading → Read restores page 8 and the bookmark together.

The [reading state](../../src/pullbox/services/reader_state_service.py) belongs to the current user and issue. Every entry point shares the latest confirmed position, independently of each series, arc or list’s resume location. Protect newer progress against late saves from other sessions. Keep progress private and defer disruptive moves while a row has focus.

| Confirmed state | Action | Progress |
| --- | --- | --- |
| Unread | Read | None |
| In progress | Continue | Page 17 of 24 · 70% · 4px track |
| Read | Reread | Retain the earlier completion |
| Rereading | Continue | Separate active position and 4px track |
| File unavailable | Open issue | Explain availability. Retain position, completion, bookmarks and lists. |

Treat the displayed page, pending save and confirmed resume point separately. Only a decoded, settled reading position can request a save. Only a successful save advances confirmed progress. Preserve the previous state during failure or uncertainty.

| Interaction | What changes |
| --- | --- |
| Turn forward onto the last page | Complete the issue once the save succeeds. Merely exposing another page in a spread never advances progress. A one-page issue requires explicit completion. |
| Jump directly to the last page | Offer **Return to place** and **Mark read**. Inspecting that page, backgrounding or closing must preserve the prior reading position and bookmark. |
| Mark read | Confirm completion and remove the Want to read bookmark together. Leave list memberships intact. |
| Mark unread | Clear completion and start fresh. |
| Reset progress | Clear the active position while retaining prior completion and bookmarks. A reread has its own position. |

Offer [Undo](#undo-and-recovery) on the issue. Outside the reader, use a tinted toast when a changed row disappears. Keep it available from **Read** for a completed issue that has left Continue. Restore the exact prior position, completion and bookmark together. Never erase a newer change.

When a file changes, revalidate the copy, edition and page mapping. Equal page counts alone cannot prove compatibility. Preserve the earlier position and ask where to resume if the mapping is uncertain. Count series and arcs against the complete tracked collection. Nine available issues all read out of twelve means **9 of 12 read** and **9 available**.

### Reader controls

**Inventory** · [Reader and profile dialogs](#52-reader-and-profile-dialogs) · [Reader controls and preferences](#r3-reader-controls-and-preferences)

Use one [full-window reader](../../src/pullbox/ui/templates/components/reader_dialog.html). Default **Toolbar layout** to **Split** with two 48px toolbars. The upper bar carries close, identity, context, fullscreen and options. Lower controls handle navigation, sizing, zoom, direction and visibility. Offer **Single** and **Floating** with the same behavior. Use available margins automatically and restore a readable toolbar background when artwork fills the space. Preserve artwork scale and position as controls appear or disappear.

On a narrow phone retain Close, a short issue designation, previous and next, page entry and **More**. Open the complete title and reading order from the issue designation. Move sizing, zoom, direction, visibility, Preferences and Help into More as needed. Keep page turns separate from issue changes. Verify 44px touch targets in all three layouts.

![Split reader controls, a centered page with margin navigation and the temporary hide command.](design-system/reader.png)

[Open reader controls at full size](design-system/reader.png)

1. **Toolbar layout · Split** · Choose Single, Split or Floating independently of the page layout.
2. **Use available margins** · Keep the page still when controls hide. Separate zoom from displayed page.
3. **Hide now** · Click or tap the center, press T or Tab, or use Show controls to restore.

Default to **Auto-hide** after **5 seconds**. Offer **5, 10 or 30 seconds** and **Always show**. Suspend hiding while controls have focus, a menu is active or an error needs action. **Hide now** is temporary in every layout. Keep controls hidden during page turns. Restore with one center click or tap, **T**, **Tab** or the accessible **Show controls** action. Resume the saved visibility policy. Teach restoration in Help and on first use without leaving a persistent button over artwork.

Use a sliders control to open **Preferences** in a 400px inspector when it fits, full-screen on phones. Group choices under **Display**, **Controls** and **Reading**. Label **Toolbar layout** and **Page layout** separately and illustrate toolbar choices. Apply changes immediately with a brief indication of scope. Keep [Undo](#undo-and-recovery) for the last change in Preferences. Confirm **Restore browser defaults** for this account in this browser only. Preserve account settings, series directions and progress. Keep reading possible if persistence fails. Handle missing, outdated or unavailable preference storage with safe defaults. Apply remotely changed preferences on the next open.

| Scope | What survives |
| --- | --- |
| Account | Progress, completion, Want to read, reading-order bookmarks, default direction and character shortcut preference |
| Account and series | **Use default**, **Left to right** or **Right to left**. Explicit choices survive changes to the account default. Re-evaluate on crossover issues. Never change library or ComicInfo metadata. |
| Account and issue | A correction for page pairing in the archive |
| This browser, isolated by account | Toolbar layout, visibility, delay, margins, page layout, default fit, edge taps, swipe and double-tap preferences |
| Current view or session | Toolbar fit changes, zoom, pan, Hide now and fullscreen. Retain the exact view while backgrounded. Reopen with saved choices applied before the artwork appears. |

Use the same reader for import and alternative-copy previews. Inherit display preferences, isolate temporary changes and suppress progress, completion, bookmarks and reading-order transitions.

### Page layout and gestures

**Inventory** · [Reader fit, spreads and gestures](#r4-reader-fit-spreads-and-gestures)

Default **Page layout** to **Single** and sizing to **Fit page**. Also offer Fit width, Fit height and Actual size in one control. Retain the native mobile fit selector as a narrow exception. Start zoom from actual rendered scale. Restore the chosen fit on page turn. Preserve the logical page and point of interest through resize, orientation and layout changes.

Double pairs eligible pages. Auto adapts to orientation and available width. Keep covers and existing spreads alone. Allow pairing correction. Treat 480px fitted width per page as a trial value to verify on tablets. Mirror placement, arrows, zones and swipes in right-to-left reading. Keep lettering and images unchanged.

![Aligned arrows above Previous page and Next page mark the outer zones. Left-to-right reading uses 30 percent for previous, 40 percent for visibility and 30 percent for next.](design-system/gestures.png)

[Open reader gestures at full size](design-system/gestures.png)

1. **Previous** · Reverse the outer actions in right-to-left reading.
2. **Restore controls** · One center tap always provides a way back. Tab also reveals the controls.
3. **Next** · Pan or pinch takes precedence. Releasing a zoom never turns a page.

- Align both directional arrows above their labels, including when mirrored. For left-to-right reading, the left 30% goes back, the center 40% toggles controls and the right 30% goes forward. Allow disabling edge turns, swipes and double-tap independently. With edge taps off the whole reading surface can reveal controls.
- Require a deliberate horizontal swipe. One gesture produces one turn. Validate the initial 48px minimum travel, 700ms maximum duration and 230ms tap disambiguation on physical tablets. Margins, controls and keyboard input stay immediate.
- Double-tap any artwork detail to enlarge around it. Repeat to restore the previous fit. Pinch around the midpoint. Drag to pan enlarged artwork. Disable gesture turns during zoom and pan. Keep explicit page, zoom and optional directional pan buttons available.
- Never turn from vertical scroll, a mouse wheel, an interrupted swipe, pinch release, pan release, menu dismissal or a control press. Provide a visible Help button and **?** with Gestures and Keyboard sections reflecting direction and enabled inputs. Supplied transcripts and page descriptions remain future capabilities.

| Focused reader shortcut | Action |
| --- | --- |
| Left / Right arrows | Turn according to direction or pan enlarged art |
| Space / Page Down, Shift + Space / Page Up | Next or previous page or spread |
| Home / End | First or last page |
| G / P / O / T | Enter page, browse pages, choose reading order, toggle controls |
| W / H / 0 | Fit width, height or page |
| + / − | Zoom in or out |
| R / F / ? / Escape | Direction, fullscreen, help or close the innermost layer |

Protect system shortcuts and native field, button and thumbnail behavior. Allow character shortcuts to be disabled. Only panning and zoom repeat when held. Announce a settled page once. Test keyboard-only and buttons-only reading, VoiceOver, TalkBack, reduced motion and enlarged text in both directions and all toolbar layouts.

### Reader navigation

**Inventory** · [Reader navigation and recovery](#r5-reader-navigation-and-recovery)

Show previous and next controls, editable page number, total and **Pages**. Count from one including the cover. Use **8 of 24** or **8–9 of 24**. Entering either page opens the correct spread. Pages opens a horizontal thumbnail strip centered on the current page, with an expanded grid for larger books. Indicate both pages in a spread. Preserve the selection and scroll when switching views. Browsing thumbnails leaves progress untouched.

Inherit series, [story arc](../../tests/e2e/test_reader_arc_order.py) or future list order. Identify neighboring issues, including their series. Changing order preserves position and zoom. Put completion actions in controls or margins. After confirmed completion offer Undo and Read next, or Undo and Close at the end of the order. Never advance automatically. Name unavailable chapters and the proposed alternative before skipping. Restore the originating page, query, focus and scroll on exit.

### Reader recovery

**Inventory** · [Reader navigation and recovery](#r5-reader-navigation-and-recovery)

1. Open immediately at the requested position. Keep the first 200ms quiet, then show a foreground spinner with text. After 2.5s explain the delay and offer cancellation. Avoid showing the cover while resuming a later page.
2. Keep current art and number visible until the final requested page is decoded. From page 8, four quick advances should display page 12 directly. Load both halves of a spread together. For issue changes confirm the pending save, fetch the new issue, decode its destination and swap title, navigation and artwork together. Guard against duplicate transitions and stale responses.
3. Prefetch the next likely view in the actual direction of travel. Cancel obsolete speculation after jumps. Use bounded decoded storage alongside revision-specific private caches. Load lightweight thumbnails near the viewport. Suspend speculation when backgrounded and save only an eligible pending position. Downloading whole issues for offline reading is outside this workflow.
4. Keep speculative failures silent. Retry a failed thumbnail locally. For a requested page, keep the last good view and offer Retry in margins or the lower bar. Retry a temporarily busy service once. Identify unreadable pages and make bypass explicit. Revalidate replaced files. Use a full-screen error only with no usable content.
5. On a confirmed save failure, show the last confirmed position and **Retry** in a persistent notice. If the response was lost, substitute [Check status](#command-outcomes) for Retry. Retain the pending position and keep available pages readable. On reconnect reconcile the original attempt and check for newer progress before retrying. On exit keep the appropriate recovery action alongside **Close anyway** and **Cancel**. Closing never promotes unconfirmed progress. If only the arc bookmark failed, confirm the issue progress separately and retry just the bookmark.

**Check** a jump from saved page 8 to page 24 of 24 in an unfinished, bookmarked issue. Close without marking read. Reopen on page 8. Then turn from 23 to 24 with a failed save. Keep the issue incomplete and bookmarked until confirmation. Also test a slow spread, repeated turns, a failed chapter transition and a late save from another device. Verify no flash.

[Back to contents](#pullbox-design-system)

## 12. Engineering and review

[Ownership and reuse](#ownership-and-reuse) · [Exceptions](#exceptions) · [Migration and enforcement](#migration-and-enforcement) · [Review checklist](#review-checklist)

### Ownership and reuse

**Inventory** · [Catalog ownership, exceptions and enforcement](#v8-catalog-ownership-exceptions-and-enforcement)

Use [the inventory](#finding-the-owner) to locate the design standard and engineering owner together. Use [Button](#button) and [Sort Header](#sort-header) as the model. Lead each standard with its purpose and an annotated example when one clarifies the interaction. Link the same example from the inventory. Use an observable scenario for rules a still image cannot show. Follow with real entry points, supported options, one usage example, ownership, variants, keyboard and responsive behavior, prohibited uses, scoped exceptions and observable checks. Link source and related tests. Identify proposed interfaces and checks that still need coverage.

| Layer | Owns | Keep outside |
| --- | --- | --- |
| Shared control | Native semantics, dimensions, icon scale, internal state, focus, accessible names, loading and interaction | Route names, permissions policy, source-specific decisions and caller-specific flags |
| Composition | Related controls, alignment, available width, responsive priority and slots | Local copies of control CSS, events, markup and sizing rules |
| Page or feature | Applied state, data, domain eligibility, actions, transport, navigation, request handling and outcomes | Private reimplementations of controls already available |
| Shell | Navigation, preferences, status placement, scroll boundaries and overlay hosts | Record-specific decisions and hardcoded page results |

1. **Look for an owner.** Check the [inventory](#13-component-inventory), [component templates](../../src/pullbox/ui/templates/components), callers, [source styles](../../src/pullbox/ui/static/css/input.css) and [behavior](../../src/pullbox/ui/static/js/pullbox.js). Reuse, configure, compose, then extend the shared implementation if necessary. Only a genuinely different interaction warrants a separate base.
2. **Share the smallest complete interaction.** A sortable heading supports a native link, a partial request and local sorting. A single shared search input supports local, submitted and remote queries. A dialog frame accepts feature content. Reserve a shared full grid for genuinely common data, selection and navigation requirements.
3. **Keep one predictable entry point.** Match the catalog key, Jinja macro and import with a descriptive `snake_case` name. Keep tightly coupled helpers together. Document rendering, tokens, behavior, tests and actual consumers. Resolve old names to the existing owner before adding a macro.
4. **Keep one source of applied state.** The component reports intent. The page supplies confirmed results and handles [command outcomes](#command-outcomes). Reconcile on partial replacement. Preserve names, IDs, hidden values, forms, URLs, event bindings, HTMX targets and test hooks. Keep each instance’s interaction state independent. Multiple controls for the same record share the submission guard. Initialize and clean up handlers on swaps and reopen. Two controls on one page must never double-submit.
5. **Check the impact of changing a default.** Review each consumer, amend this guide and its examples, and verify the affected workflows across themes, densities, input methods and sizes. Shared behavior belongs in its owner. Avoid equivalent page-local variants behind a different class name.

**Before creating a component** · A proposed key reserves one shared entry point. Locate the closest implementation and extend it or establish the missing base there. Record the import or runtime entry, options, consumers, duplicate portions to retire, tests and any scoped exception in [the inventory](#finding-the-owner). Mark the owner usable only after verifying the referenced interface. A feature composed of existing controls needs no new base.

### Exceptions

**Inventory** · [Catalog ownership, exceptions and enforcement](#v8-catalog-ownership-exceptions-and-enforcement)

Every exception records the user need, exact scope, why existing variants and composition fall short, owner and verification. A temporary exception includes its removal condition. A legacy copy alone supplies no justification.

| Exception | Reason and scope | Owner and observable check |
| --- | --- | --- |
| [Late Issue Search arrivals](#issue-search-and-acquisition) | Providers finish at different times. Inserting unseen releases mid-comparison would change the set being reviewed. Only these new candidates wait for **Show N new**. | Issue Search. Check separate tab assignments and orders, local filters, retained offset and one acceptance. Regular queues still update immediately. |
| [Circular sidebar control](#sidebar) | The existing small round chevron identifies the movable edge in either desktop width. | Shell. Verify two directions, one control, keyboard focus, larger touch area and no duplicate header action. |
| Single-action 44px navigation row | The entire row is a touch target. There is no adjacent command within it. | Navigation. Check one activation per row. Touch data rows with actions keep the 52px minimum. |
| [Reader fit](#page-layout-and-gestures) | The focused reader can retain its native phone fit picker for direct touch selection. | Reader. Verify all four modes and correct restored fit. Keep standard dropdowns elsewhere. |
| [Activity job cards](#progress-and-activity) | Each independently actionable operation needs unambiguous boundaries in the shared scrolling list. | Activity. Open several running jobs and verify each command references its own job. |
| [Immediate reader preferences](#reader-controls) | Reversible display changes need in-place preview. | Reader. Verify Undo, persistence scope and failure recovery without affecting progress. |
| [Narrow decision actions](#mobile-dialogs) | When standard actions exceed the usable width, allow Compact for that confirmation row. | Dialog frame. Check 320px, both 44px targets, safe focus, long translations and the full-screen fallback. |

### Migration and enforcement

The [Sort Header](#sort-header) pilot covers [Library Browser, Download History and Issue Search](#27-sorting). Preserve folder URLs and filtered partial requests. Test local ordering separately in Matches and Rejected. Verify the new behavior with the [pilot checks](#sort-header-pilot).

Use the [shared table decisions](#shared-table-decisions) for subsequent table work. Consolidate Button, Search and dropdowns by family. Inventory direct imports, includes, indirect and dynamic callers, client-created controls and tests. Migrate consumers incrementally. Track remaining copies and stop adding new ones once the shared base is ready. Retire an old implementation only after checking all paths.

**Audit provenance** · The 2026-12-31 component audit covered 107 design reviews. It started from `3241d133c4` and closed on `d81f706b` with local metadata edits in the `pp-size-approval` worktree. The audit recorded 519 templates and 118 macros, including 13 sort macros alongside hand-built headings. See the [family classifications](#finding-the-owner). The audit references used the 2027-01-01 checkout at `aab6858d`. Updated table references include the shared Sort Header pilot.

These counts describe that audit. Before removal, trace the 41 templates without a known reference and eight shared macros without a direct call. A missing direct call does not establish disuse. Include the subsequent [metadata comparison](../../src/pullbox/ui/templates/partials/metadata_conflicts.html) and [synchronization](../../src/pullbox/ui/templates/pages/utilities_synchronize.html) templates in the same review, selection and job checks.

**Enforcement target** · Automatically block confirmed new violations, such as a proven duplicate owner, forbidden raw colors, obsolete imports or broken rendered interaction contracts. Send ambiguous duplication to human review. Test rendered output and behavior as well as source. Follow [code standards](CODE_STANDARDS.md), [accessibility standards](ACCESSIBILITY_STANDARDS.md) and domain contracts. These are requirements for implementation changes. This document does not install checks or change the tests.

| Existing expectation to revisit | Protect during implementation |
| --- | --- |
| [Dock heights and overflow](../../tests/ui/test_footer_dock_contract.py), pending [series](../../tests/e2e/test_add_series_pending_results.py) and [arc](../../tests/e2e/test_pending_story_arc_results.py) results | Exactly one nonempty, non-scrolling 48px dock in the assembled shell. Preserve usable content space and navigation. Partial responses can omit shell markup. |
| [Replacement selection](../../tests/e2e/test_series_page.py) and [bulk labels](../../tests/e2e/test_intervention_page.py) | Toggle independently and retain IDs across sorting and paging. Verify exact payloads for neutral Approve and Reject. |
| [Preselected files](../../tests/e2e/test_series_metadata_propagation.py) | Start empty. Select one eligible copy deliberately. Assert only that copy changes and protected fields stay intact. |
| [Unit formatting](../../tests/ui/test_ui_formatters.py) | 1,536 bytes displays as 1.5 KiB. Verify parity on live updates and unchanged operational thresholds. |
| [Watch activation](../../tests/integration/metadata_identity/test_watch_release_refresh.py) and [discovery actions](../../tests/api/test_whats_new_watch_api.py) | Run a due refresh twice with verified identity and no second flag. Expect exactly one monitored series. Test rescheduling, disabled sources, identity collisions, existing runs and variant-only input separately. |
| [Import lanes](../../tests/e2e/test_import_nested_repair.py), [Properties](../../tests/ui/test_library_ui_routes.py), [manual search host](../../tests/e2e/test_series_detail_page.py#L684) and [tooltip dismissal](../../tests/e2e/test_series_detail_page.py#L711) | Update expected tabs and containers with the implementation. Preserve recovery, scope, focus return, conflicts and acquisition protections. |
| [Cached releases](../../tests/ui/test_whats_new_ui_routes.py) and [security fragments](../../tests/ui/test_security_shell_ui_routes.py) | Distinguish a usable stale result from failure. Check the complete shell after each partial update. |

### Review checklist

Use [Every change](#every-change) for each implementation review. Add the checks for [affected interactions](#affected-interactions) or the [Sort Header pilot](#sort-header-pilot) when applicable. Use [release checks](#release-checks) for release qualification and [reference updates](#reference-updates) when revising this guide.

### Every change

- [ ] Confirm the [owner](#finding-the-owner), supported options, real import, affected callers and any [exception](#exceptions).
- [ ] Compare the changed behavior with the standard and the linked tests. Update obsolete assertions while preserving their protections. Record uncovered behavior.
- [ ] Check affected surfaces in both theme families, light and dark, and both densities. Measure contrast on the actual backgrounds.
- [ ] Verify keyboard order, visible focus and return, accessible names, native semantics and screen reader output. Check mouse and physical touch targets.

### Affected interactions

- [ ] **Inputs and choices** · Check validation, clean and dirty states, spoken active suggestions, filter keys and rollback. Protect unsaved work.
- [ ] **Commands** · Exercise pending focus, repeated activation and [each outcome](#command-outcomes). Confirm retry cannot duplicate a write.
- [ ] **Lists and inspectors** · Verify the affected IDs, focus, selection, scroll, menus and previews across updates. Hear a changed selection count once.
- [ ] **Table structure** · Hide or move a column by key. Check alignment, spans, focused sort, the 48px dock, a direct jump and a page-size change in both densities.
- [ ] **Action count** · Try zero, one, two and three or more commands on desktop and phone. Check two direct buttons, no empty More, the full context set and one guard across row, menu and inspector.
- [ ] **Bulk scope** · Mix eligible and blocked records. Check page versus all matching, exclusions, late arrivals, changed eligibility, individual follow-up and uncertain writes.
- [ ] **Live tables** · Reorder under hover and between press and release. Keep numeric scroll, focus and inspector identity. Check a late details reply, terminal handoff, disconnect, pause and the Issue Search exception.
- [ ] **Dynamic components** · Render twice, swap and reopen. Check unique IDs, cleanup, one event per action, rapid changes and stale replies.
- [ ] **Data and permissions** · Cover empty, filtered, partial, unavailable, permission-limited, failed and successful results where applicable.
- [ ] **Layout** · Check reflow at 320px and intermediate widths, enlarged text, forced colors, reduced motion and the on-screen keyboard. Repeat the relevant release checks when shared layout changes.

### Sort Header pilot

Use the [same control](#sort-header) for all three callers. The [linked tests](#27-sorting) cover pieces of the current behavior. Add and verify these cases during migration.

- [ ] **Library Browser** · Enter follows the folder link. Opening it in another tab retains the path and new order.
- [ ] **Download History** · Enter or Space issues one request. Keep filters, reset paging, update the URL and return focus. A failed request preserves rows and the applied marker.
- [ ] **Issue Search** · Reverse Size twice in Matches. Change Rejected independently, then revisit both tabs. Each retains its order, rows and scroll position.
- [ ] **All three** · Verify the icon stays to the right of the label for every sort state, including right-aligned numeric columns. Check the applied `aria-sort`, next-action name, tie order, missing values and focus after repeated renders.

### Release checks

- [ ] **Continuity** · Check [no flash](#no-flash) frame by frame on cold and warm entry, navigation and refresh.
- [ ] **Shell** · Verify [every dock state](#permanent-footer), including loading, empty, error, partial updates and narrow layouts.
- [ ] **Responsive layout** · Test both sides of each breakpoint, including 639, 640, 1,023 and 1,024px. Include tablet split view, rotation, ultrawide and short screens, and actual 200% and 400% zoom.
- [ ] **Import** · Run a 20,000-file scan and import with a slow archive and failed status read. Navigate away and return. Verify [both progress bars and the same job](#progress-and-activity) in the workspace, Activity and queue.

### Reference updates

- [ ] When a table decision is approved, revise its rule, affected inventory, numbered references and shared table plan together. Keep implementation evidence separate from approval.
- [ ] As each family ships, prepare annotated captures of its verified implementation. Check the [hierarchy of authority](#hierarchy-of-authority), dimensions, sort markers, check states and sample identities before approving a revised baseline.
- [ ] Remove real credentials, private paths and personal data. Update the screenshot, numbered key, full-size link and alt text together.
- [ ] At 320px, follow the standard to its owner, example, tests and migration check, then return without horizontal scrolling. Read retry and Undo limits in the same flow as the action.

[Back to contents](#pullbox-design-system)

## 13. Component inventory

### Finding the owner

- [Workspace and navigation](#workspace-and-navigation) · [Actions and fields](#actions-and-fields)
- [Tables and feedback](#tables-and-feedback) · [Dialogs, review and recovery](#dialogs-review-and-recovery)
- [Add records and manage the library](#add-records-and-manage-the-library) · [Library search, releases and Watch](#library-search-releases-and-watch)
- [Reading and refresh continuity](#reading-and-refresh-continuity) · [Foundations and detail surfaces](#foundations-and-detail-surfaces)
- [Specialized fields](#specialized-fields)

Choose a family. **Standard** defines the approved interaction. **Example** opens the full-size image. Read the numbered notes in the standard or follow **Notes** when another section holds the example.

**Owner** identifies where the interaction belongs. Import a linked macro from its [component template](../../src/pullbox/ui/templates/components), for example `{% from "components/search_field.html" import search_field %}`. Other links identify includes, runtime functions, styles or related standards.

**Readiness** applies to the named capability. **Available** means the documented interface exists for that use. Check its behavior against the target. **Extend** identifies an existing owner missing a required behavior. **Proposed** reserves a shared interface still to be built. For unmarked sites, verify the interface before reuse. Publish the verified entry point before migrating callers. A composition can reuse existing controls while its feature owns data, eligibility and requests.

**Related tests** link to existing checks, including tests for older behavior. **Migration and check** describes the target to verify. Compare each assertion with that target, add missing coverage and follow the [review checklist](#review-checklist). Verify the results against the current build. Preserve pages, routes and domain logic. Retire only the duplicated portions. Follow [ownership](#ownership-and-reuse), [documented exceptions](#exceptions) and [migration checks](#migration-and-enforcement).

The [audit labels](#migration-and-enforcement) describe 53 original families and 25 additions. **Shared** (3) had one main implementation, **Partial** (39) shared some behavior, **Parallel** (29) had competing implementations, **Gap** (5) lacked a capability or shared base and **Verify** (2) needed a direct check. Verify current compliance separately.

### Workspace and navigation

- **Workspace** · [Shell](#1-app-shell) · [Standalone](#2-standalone-and-recovery) · [Registry](#3-registry-workspace)
- **Pages** · [Queues](#4-queues-and-history) · [Admin](#5-admin-pages) · [Tools](#6-tool-headers-and-launchers) · [Dashboard and Health](#7-dashboard-and-health)
- **Controls** · [Tabs and filters](#8-tabs-segments-and-chips) · [Bulk actions](#9-select-mode-and-bulk-actions) · [Docks](#10-docks-and-summary-strips)

#### 1. App shell

**Standard** · [Application shell](#4-application-shell) · Audit · *Partial* · [Example · Sidebar destinations and icons](design-system/navigation.png) · [Notes](#sidebar)

- **Owner** · [`base.html`](../../src/pullbox/ui/templates/base.html) with [`sidebar_section`](../../src/pullbox/ui/templates/components/sidebar_nav.html#L90) and [`sidebar_link`](../../src/pullbox/ui/templates/components/sidebar_nav.html#L16). The shell owns both desktop widths and the drawer. **Extend** the [destination data](../../src/pullbox/ui/templates/partials/app_sidebar.html#L4) into one ordered registry. Keep [rendering](../../src/pullbox/ui/templates/components/sidebar_nav.html) separate.
- **Existing sites** · [Shell](../../src/pullbox/ui/templates/base.html) · [Section order](../../src/pullbox/ui/templates/partials/app_sidebar.html#L237) · [Navigation behavior](../../src/pullbox/ui/static/js/pullbox.js) · [Header](#header)
- **Related tests** · [Narrow header](../../tests/e2e/test_sidebar_shell.py#L38) · [Collapse stability](../../tests/e2e/test_sidebar_shell.py#L429)
- **Migration and check** · Reuse the edge chevron under [Sidebar](#sidebar) in both widths. Check icon choices, Search first, Account and the drawer at 320px.

#### 2. Standalone and recovery

**Standard** · [Authentication and access](#authentication-and-access) · Audit · *Partial*

- **Owner** · Proposed `standalone_shell` for setup, sign-in and recovery with [fields](#field-anatomy-and-validation) and [notices](#notices-and-toasts).
- **Existing sites** · [Login](../../src/pullbox/ui/templates/pages/login.html) · [Recovery](../../src/pullbox/ui/templates/pages/database_unavailable.html)
- **Related tests** · [Sign-in shell](../../tests/e2e/test_login_page.py#L16) · [Asset independence](../../tests/e2e/test_login_page.py#L34)
- **Migration and check** · Remove repeated framing. Verify recovery can explain the problem and offer a next action without the normal assets or shell.

#### 3. Registry workspace

**Standard** · [Workspace boundaries](#workspace-boundaries) · Audit · *Parallel* · [Example · Full-page Library Browser](design-system/library.png) · [Notes](#library-browser-and-path-selection)

- **Owner** · [`mission_control_workspace`](../../src/pullbox/ui/templates/components/mission_control_workspace.html#L1) for heading, browse or select toolbar and results. Use [`workspace_header`](../../src/pullbox/ui/templates/components/admin_workspace.html#L3) for the page title.
- **Existing sites** · [Workspace](../../src/pullbox/ui/templates/components/mission_control_workspace.html) · [Pull List](../../src/pullbox/ui/templates/pages/pull_list.html)
- **Related tests** · [Pull List frame](../../tests/ui/test_pull_list_ui_routes.py#L197) · [Library shell](../../tests/ui/test_library_ui_routes.py#L21)
- **Migration and check** · Replace registry wrappers. Keep Releases grouped by in-store date and align Library Browser above both panes.

#### 4. Queues and history

**Standard** · [Downloads and Processing](#downloads-and-processing) · Audit · *Parallel* · [Example · Handoff to Downloads](design-system/outcomes.png) · [Notes](#command-outcomes)

- **Owner** · Downloads and Processing share a [workspace](#workspace-boundaries), [tabs](#segments-and-filters), a [table](#data-table) and job [progress](#progress-and-activity). Each queue supplies stages and actions.
- **Existing sites** · [Downloads](../../src/pullbox/ui/templates/partials/download_queue.html) · [Processing](../../src/pullbox/ui/templates/partials/pp_queue.html)
- **Related tests** · [Download recovery](../../tests/ui/test_downloads_ui_routes.py#L363) · [Processing history refresh](../../tests/e2e/test_post_processing_page.py#L330)
- **Migration and check** · Keep attempt identity across Queue and History. Verify immediate History access, exclusion from active totals and interaction-based [retention](#live-updates).

#### 5. Admin pages

**Standard** · [Settings](#settings) · Audit · *Partial* · [Example · Settings navigation](design-system/settings.png)

- **Owner** · Use [`workspace_header`](../../src/pullbox/ui/templates/components/admin_workspace.html#L3) for titles and [`workspace_nav_shell`](../../src/pullbox/ui/templates/components/admin_workspace.html#L36) for category links.
- **Existing sites** · [Workspace](../../src/pullbox/ui/templates/components/admin_workspace.html) · [Categories](../../src/pullbox/ui/templates/partials/settings_tabs.html)
- **Related tests** · [Settings deep links](../../tests/e2e/test_settings_page.py#L535) · [Category switches](../../tests/e2e/test_settings_page.py#L383)
- **Migration and check** · Replace separate category frames. Test a deep link and a dirty form during a destination change.

#### 6. Tool headers and launchers

**Standard** · [Utilities](#utilities) · Audit · *Partial* · [Example · Reopening a job from Activity](design-system/jobs.png) · [Notes](#progress-and-activity)

- **Owner** · [`utility_workflow_header`](../../src/pullbox/ui/templates/components/utility_workflow.html#L1) fills the [workspace](#workspace-boundaries) heading with tool identity and Back. Show job [progress](#progress-and-activity).
- **Existing sites** · [Workflow](../../src/pullbox/ui/templates/components/utility_workflow.html) · [Launcher](../../src/pullbox/ui/templates/partials/utilities_overview.html)
- **Related tests** · [Tool back link](../../tests/e2e/test_utilities_page.py#L3546) · [Queue and Activity](../../tests/e2e/test_utility_activity_qualification.py#L71)
- **Migration and check** · Retire custom title treatments. Queue every run and reopen the same job from Activity.

#### 7. Dashboard and Health

**Standard** · [Dashboard](#dashboard) · Audit · *Partial* · [Example · Dashboard priorities](design-system/dashboard.png)

- **Owner** · Dashboard and Health share [metrics](#metrics-and-gauges) and [live updates](#live-updates). Each supplies its own data.
- **Existing sites** · [Totals](../../src/pullbox/ui/templates/partials/dashboard_scoreboard.html) · [Health](../../src/pullbox/ui/templates/partials/health_status.html)
- **Related tests** · [Dashboard briefing](../../tests/e2e/test_dashboard_page.py#L57) · [Health refresh](../../tests/e2e/test_health_page.py#L77)
- **Migration and check** · Replace local totals. Keep reading and priorities visible on a short laptop. Check [Health](#system-and-health) freshness.

#### 8. Tabs, segments and chips

**Standard** · [Segments and filters](#segments-and-filters) · Audit · *Parallel* · [Example · Matches and Rejected tabs](design-system/acquisition.png) · [Notes](#issue-search-and-acquisition)

- **Owner** · [`workspace_tabs`](../../src/pullbox/ui/templates/components/chip_bars.html#L14) for destinations. **Extend** [`filter_chip_bar`](../../src/pullbox/ui/templates/components/chip_bars.html#L51) from links to native toggle buttons for restrictions. Proposed `tab_group` for panels. Use [choice groups](#segments-and-filters) for modes.
- **Existing sites** · [Chips](../../src/pullbox/ui/templates/components/chip_bars.html) · [Intervention](../../src/pullbox/ui/templates/partials/intervention_tabs.html)
- **Related tests** · [Current queue tab](../../tests/e2e/test_intervention_page.py#L527) · [Tab and filter changes](../../tests/e2e/test_post_processing_page.py#L38)
- **Migration and check** · Replace chip styling on navigation. Check link history and tab arrows separately. Verify one Space activation, `aria-pressed` and failed-filter rollback. Preserve Rejected matches.

#### 9. Select mode and bulk actions

**Standard** · [Selection and bulk actions](#selection-and-bulk-actions) · Audit · *Partial* · [Example · Bulk outcomes](design-system/table-selection.png) · [Notes](#selection-and-bulk-actions)

- **Owner** · Extend [`select_mode_toolbar`](../../src/pullbox/ui/templates/components/select_mode_toolbar.html#L1) with one shared selection model for optional and persistent checkboxes. The feature supplies eligibility and limits.
- **Existing sites** · [Toolbar](../../src/pullbox/ui/templates/components/select_mode_toolbar.html) · [Intervention](../../src/pullbox/ui/templates/partials/intervention_results.html)
- **Related tests** · [Visible and matching sets](../../tests/e2e/test_series_page.py#L1325) · [Bulk summary after polling](../../tests/e2e/test_intervention_page.py#L545)
- **Migration and check** · Test visible and frozen matching sets, exclusions, hidden choices, late arrivals, action limits and partial success. Keep Approve and Reject neutral. Compare toolbar, [dock](#permanent-footer) and submitted IDs. Announce changes once. Revalidate [previews](#operation-previews-and-conflicts).

#### 10. Docks and summary strips

**Standard** · [Permanent footer](#permanent-footer) · Audit · *Parallel* · [Example · Selection count in the dock](design-system/table.png) · [Notes](#data-table)

- **Owner** · [`page_dock`](../../src/pullbox/ui/templates/components/page_dock.html#L11) with status items and an optional [pager](#query-filters-and-pagination). Fold [`status_dock`](../../src/pullbox/ui/templates/components/page_dock.html#L35) into its status-only mode.
- **Existing sites** · [Dock](../../src/pullbox/ui/templates/components/page_dock.html) · [Tests](../../tests/ui/test_footer_dock_contract.py)
- **Related tests** · [Wrapping](../../tests/ui/test_footer_dock_contract.py#L44) · [Dock replacement](../../tests/e2e/test_sidebar_shell.py#L579)
- **Migration and check** · Verify one useful 48px row through loading, stale, empty and narrow states. Move page size before crowding navigation. Mirror the [toolbar count](#9-select-mode-and-bulk-actions) silently.

[Back to families](#finding-the-owner)

### Actions and fields

- **Actions** · [Button](#11-labeled-buttons) · [Compact actions](#12-compact-action-buttons) · [Icons and copy](#13-icons-tooltips-and-copy) · [Menus](#20-menus-and-disclosure)
- **Fields** · [Text](#14-text-multiline-and-validation) · [Credentials](#15-credentials) · [Dropdowns](#16-dropdown-and-listbox) · [Search](#17-search-and-recent-terms)
- **Choices** · [Toggles and selection](#18-switches-checkboxes-and-radios) · [Scopes](#19-choice-cards-scopes-and-ranges) · [Editable lists](#21-reordering-and-removable-values)
- **Forms** · [Sections](#22-sections-rows-and-footers) · [Save and Reset](#23-save-and-reset) · [Side effects](#24-settings-with-side-effects)

#### 11. Labeled buttons

**Standard** · [Button](#button) · Audit · *Parallel* · [Example · Button sizes and pending state](design-system/button.png)

- **Owner** · Proposed `button` for primary, secondary, quiet, danger outline and danger. Caller supplies intent and outcome.
- **Existing sites** · [Styles](../../src/pullbox/ui/static/css/input.css) · [Bulk actions](../../src/pullbox/ui/templates/partials/intervention_results.html)
- **Related tests** · [Pending controls](../../tests/e2e/test_metron_settings.py#L285) · [Lost reply](../../tests/e2e/test_metron_settings.py#L209)
- **Migration and check** · Retire hand-built actions. Keep width and keyboard focus stable while pending. Press Enter twice and verify one request. Test failure and a lost reply without stealing focus. Share the [foreground spinner](#loading-empty-and-error-states).

#### 12. Compact action buttons

**Standard** · [Button](#button) · Audit · *Parallel* · [Example · Compact search and copy actions](design-system/tools.png) · [Notes](#action-icons)

- **Owner** · Use [Button](#button) with standard or compact size, icon and accessible name. Keep the [sidebar exception](#exceptions) scoped.
- **Existing sites** · [Styles](../../src/pullbox/ui/static/css/input.css) · [Reader](../../src/pullbox/ui/templates/components/reader_dialog.html)
- **Related tests** · [Small remove action](../../tests/e2e/test_utilities_page.py#L2285) · [Icon button names](../../tests/e2e/test_accessibility.py#L88)
- **Migration and check** · Remove icon-only copies. Derive glyph size. Verify focus and separate touch targets.

#### 13. Icons, tooltips and copy

**Standard** · [Action icons](#action-icons) · [Tooltips and Copy](#tooltips-and-copy) · Audit · *Parallel* · [Example · Search icons, tooltips and Copy](design-system/tools.png)

- **Owner** · **Extend** [`ui_icon`](../../src/pullbox/ui/templates/components/settings_shell.html#L3). Only `warning`, `lock`, `key`, `check` and `shield` are named today. Implement and verify the [additional keys](#action-icons) before using them. Reuse [`global-tooltip-host`](../../src/pullbox/ui/templates/base.html#L811). Proposed `copy_action` uses [Button](#button) and one clipboard handler.
- **Existing sites** · [Icons](../../src/pullbox/ui/templates/components/settings_shell.html) · [File path](../../src/pullbox/ui/templates/partials/issue_detail_library_file.html)
- **Related tests** · [Copy path tooltip](../../tests/e2e/test_issue_detail_page.py#L1053) · [Search tooltip dismissal](../../tests/e2e/test_series_detail_page.py#L703)
- **Migration and check** · Replace duplicate drawings and tooltip bubbles. Distinguish [Automatic search and Manual search](#action-icons). Check Activity, Retry and Refresh against the approved symbols and the fallback arrow. Test denied clipboard access.

#### 14. Text, multiline and validation

**Standard** · [Field anatomy and validation](#field-anatomy-and-validation) · Audit · *Parallel* · [Example · Field anatomy and error placement](design-system/fields.png)

- **Owner** · [`form_field`](../../src/pullbox/ui/templates/components/form_field.html#L4) for text, multiline, help, required and error. Delegate fixed choices to [dropdowns](#dropdowns-and-comboboxes).
- **Existing sites** · [Field](../../src/pullbox/ui/templates/components/form_field.html) · [Editor](../../src/pullbox/ui/templates/components/metadata_editor.html)
- **Related tests** · [Field error binding](../../tests/ui/test_form_field_ui.py#L36) · [Editor validation and draft](../../tests/e2e/test_issue_metadata_editor.py#L347)
- **Migration and check** · Extend the shared label and feedback bindings before replacing field wrappers. Render two instances with unique IDs.

#### 15. Credentials

**Standard** · [Credentials](#credentials) · Audit · *Parallel* · [Example · Saved and replacement credentials](design-system/credentials.png)

- **Owner** · Proposed `credential_field` uses [fields](#field-anatomy-and-validation) and [icon buttons](#button) for a saved or draft password, key or token.
- **Existing sites** · [Clients](../../src/pullbox/ui/templates/partials/settings_clients.html) · [Comic Vine](../../src/pullbox/ui/templates/partials/settings_comicvine_access.html)
- **Related tests** · [Saved token lifecycle](../../tests/e2e/test_metron_settings.py#L89) · [Recheck after edits](../../tests/e2e/test_metron_settings.py#L122)
- **Migration and check** · Replace per-form reveal logic. Require a new secret for a changed server. Ignore a late test result.

#### 16. Dropdown and listbox

**Standard** · [Dropdowns and comboboxes](#dropdowns-and-comboboxes) · Audit · *Partial* · [Example · Selected and highlighted options](design-system/choices.png)

- **Owner** · **Available** [`dropdown_select`](../../src/pullbox/ui/templates/components/dropdown_select.html#L22) for fixed choices, with optional filtering via `search_label`. Proposed `combobox` for editable values and token completion.
- **Existing sites** · [Select](../../src/pullbox/ui/templates/components/dropdown_select.html) · [Reader](../../src/pullbox/ui/templates/components/reader_dialog.html)
- **Related tests** · [Shared select](../../tests/ui/test_form_field_ui.py#L17) · [Escape in an editor](../../tests/e2e/test_series_metadata_editor.py#L811)
- **Migration and check** · Replace local listboxes. Test two same-name records by year. Verify the spoken highlight follows the active option, Escape preserves the saved value and Enter commits the correct ID. Preserve the [native reader fit exception](#exceptions).

#### 17. Search and recent terms

**Standard** · [Search and recent terms](#search-and-recent-terms) · Audit · *Partial* · [Example · Search and recent terms](design-system/choices.png) · [Notes](#dropdowns-and-comboboxes)

- **Owner** · **Available** [`search_field`](../../src/pullbox/ui/templates/components/search_field.html#L9) for local, remote and submit modes with an optional history key.
- **Existing sites** · [Search](../../src/pullbox/ui/templates/components/search_field.html) · [History](../../src/pullbox/ui/templates/components/search_history_field.html)
- **Related tests** · [Recall a query](../../tests/e2e/test_series_page.py#L1759) · [Clear search](../../tests/e2e/test_series_page.py#L1847)
- **Migration and check** · Migrate `search_history_field`. Align history terms with the input text. Check scoped history, Clear, focus, composition and late replies. Verify one [local filter](#query-filters-and-pagination) across both Issue Search tabs. Use the [combobox](#dropdowns-and-comboboxes) rules for active suggestions.

#### 18. Switches, checkboxes and radios

**Standard** · [Switches and selection](#switches-and-selection) · Audit · *Parallel* · [Example · Partial checkbox selection](design-system/table.png) · [Notes](#data-table)

- **Owner** · Proposed `switch_control` for immediate changes. Use native checkboxes and radios within [fields](#field-anatomy-and-validation) for staged choices.
- **Existing sites** · [Series](../../src/pullbox/ui/templates/pages/series_list.html) · [Deletion](../../src/pullbox/ui/templates/components/deletion_intent.html)
- **Related tests** · [Selection modifiers](../../tests/e2e/test_series_page.py#L1219) · [Toggle hit area](../../tests/ui/test_footer_dock_contract.py#L138)
- **Migration and check** · Replace styled copies. Check rollback, Space, mixed selection and additive Shift ranges. Keep series Pause and Resume.

#### 19. Choice cards, scopes and ranges

**Standard** · [Segments and filters](#segments-and-filters) · Audit · *Partial* · [Example · Theme family and appearance choices](design-system/palettes.png) · [Notes](#theme-and-appearance)

- **Owner** · Proposed `choice_group` uses native [radios](#switches-and-selection). Render as segments or illustrated choices.
- **Existing sites** · [Import](../../src/pullbox/ui/templates/partials/import_step_source.html) · [Appearance](../../src/pullbox/ui/templates/partials/settings_ui.html)
- **Related tests** · [Layout preview](../../tests/e2e/test_import_collection_page.py#L3154) · [Theme choices](../../tests/e2e/test_settings_page.py#L1577)
- **Migration and check** · Replace independent mode controls. Show one selection and retain its value when switching to a [dropdown](#dropdowns-and-comboboxes). See [F1 for ranges](#f1-numeric-range-inputs).

#### 20. Menus and disclosure

**Standard** · [Menus and disclosures](#menus-and-disclosures) · Audit · *Parallel* · [Example · Account menu](design-system/header.png) · [Notes](#header)

- **Owner** · Proposed `popover` owns placement and dismissal. Its command menu mode supplies one flat [row menu](#row-action-placement) for overflow and context activation. Use a native button for short disclosures.
- **Existing sites** · [Add](../../src/pullbox/ui/templates/components/header_add_menu.html) · [Review](../../src/pullbox/ui/templates/partials/import_review_row_menu.html)
- **Related tests** · [Add menu keyboard use](../../tests/e2e/test_sidebar_shell.py#L755) · [Library context menu](../../tests/e2e/test_library_page.py#L109)
- **Migration and check** · Retire local copies. Test icons and labels, Shift+F10, native context menus, Escape and safe dismissal during reorder. Distinguish the row ellipsis from the toolbar chevron.

#### 21. Reordering and removable values

**Standard** · [Editable lists](#editable-lists) · Audit · *Partial*

- **Owner** · Proposed `order_controls` combines [icon buttons](#button) with stable row IDs. Name each separate remove button.
- **Existing sites** · [Movement](../../src/pullbox/ui/templates/components/order_chevrons.html) · [Names](../../src/pullbox/ui/templates/partials/series_detail_alternate_names_list.html)
- **Related tests** · [Priority order](../../tests/e2e/test_settings_page.py#L83) · [Focus at list ends](../../tests/e2e/test_story_arc_catalog_page.py#L966)
- **Migration and check** · Retire `order_chevrons`. Check movement limits, focus and Undo after removal. Check [Undo](#undo-and-recovery) before Save.

#### 22. Sections, rows and footers

**Standard** · [Form sections and actions](#form-sections-and-actions) · Audit · *Partial* · [Example · Settings rows and action bar](design-system/settings.png) · [Notes](#settings)

- **Owner** · [`section_header`](../../src/pullbox/ui/templates/components/settings_shell.html#L31), [`settings_row`](../../src/pullbox/ui/templates/components/settings_shell.html#L61) and [`settings_footer`](../../src/pullbox/ui/templates/components/settings_shell.html#L75) for heading, label and action slots.
- **Existing sites** · [Structure](../../src/pullbox/ui/templates/components/settings_shell.html) · [Clients](../../src/pullbox/ui/templates/partials/settings_clients.html)
- **Related tests** · [Settings spacing](../../tests/e2e/test_settings_page.py#L588) · [Save button alignment](../../tests/e2e/test_settings_page.py#L790)
- **Migration and check** · Replace repeated containers. Check one owner per gap, label bindings and a single action row.

#### 23. Save and reset

**Standard** · [Saving and side effects](#saving-and-side-effects) · Audit · *Parallel* · [Example · Reset and Save for a draft](design-system/settings.png) · [Notes](#settings)

- **Owner** · [`dirtyForm`](../../src/pullbox/ui/static/js/pullbox.js#L22433) tracks staged edits. Use [Button](#button) and [form rows](#form-sections-and-actions) for Save and Reset.
- **Existing sites** · [Clients](../../src/pullbox/ui/templates/partials/settings_clients.html) · [Indexers](../../src/pullbox/ui/templates/partials/settings_indexers.html)
- **Related tests** · [Dirty gating](../../tests/e2e/test_settings_page.py#L617) · [Save and reset](../../tests/e2e/test_settings_page.py#L1433)
- **Migration and check** · Retire independent dirty checks. Preserve later edits on success and drafts on failure. Reset restores the saved snapshot.

#### 24. Settings with side effects

**Standard** · [Saving and side effects](#saving-and-side-effects) · Audit · *Partial* · [Example · Test saved and Test draft](design-system/credentials.png) · [Notes](#credentials)

- **Owner** · Settings combines [credentials](#credentials), [save state](#saving-and-side-effects) and job [progress](#progress-and-activity). Each form owns destination, draft revision and impact.
- **Existing sites** · [Appearance](../../src/pullbox/ui/templates/partials/settings_ui.html) · [Media](../../src/pullbox/ui/templates/partials/settings_media.html)
- **Related tests** · [Saved connection test](../../tests/e2e/test_metron_settings.py#L322) · [Root removal preview](../../tests/e2e/test_settings_page.py#L105)
- **Migration and check** · Separate Test saved and Test draft. Invalidate stale previews. Retry only a failed sync after a successful save.

[Back to families](#finding-the-owner)

### Tables and feedback

- **Tables** · [Frames](#25-table-frames) · [Specialized tables](#26-purpose-specific-tables) · [Sort Header](#27-sorting) · [Details](#28-history-details)
- **Results** · [Pagination](#29-numbered-pagination) · [Continuation](#30-continuation-and-offsets) · [Status](#31-pills-status-and-counts) · [Gauges](#32-gauges-and-totals)
- **Feedback** · [Progress](#33-progress-and-jobs) · [Loading and errors](#34-empty-and-loading-views) · [Notices](#35-alerts-notices-and-toasts) · [Live updates](#36-refresh-and-live-regions)

#### 25. Table frames

**Standard** · [Data table](#data-table) · Audit · *Parallel* · [Example · Issues table and dock](design-system/table.png)

- **Owner** · Extend [`mission_control_table`](../../src/pullbox/ui/templates/components/mission_control_table.html#L1) with one [ordered column definition](#column-widths-and-order), named cells, density, state rows, selection and actions. Features supply data and policy.
- **Existing sites** · [Frame](../../src/pullbox/ui/templates/components/mission_control_table.html) · [History](../../src/pullbox/ui/templates/partials/download_history_results.html)
- **Related tests** · [History table](../../tests/ui/test_downloads_ui_routes.py#L602) · [Narrow queue actions](../../tests/e2e/test_intervention_page.py#L851)
- **Migration and check** · Replace parallel frames. Verify stable column edges on long names, group spans after reordering and consistent narrow reflow on full, partial and local renders.

#### 26. Purpose-specific tables

**Standard** · [Data table](#data-table) · Audit · *Parallel* · [Example · File table and one-record inspector](design-system/library.png) · [Notes](#library-browser-and-path-selection)

- **Owner** · Use the [table](#data-table) for comparisons. Put a description list in the [inspector](#inspector) for one record.
- **Existing sites** · [Comparison](../../src/pullbox/ui/templates/partials/intervention_comparison.html) · [Library](../../src/pullbox/ui/templates/pages/library.html)
- **Related tests** · [Match evidence](../../tests/e2e/test_intervention_page.py#L429) · [Properties access](../../tests/e2e/test_library_page.py#L109)
- **Migration and check** · Verify flat weeks and grouped dates across pages. Remove one-record grids. Check labels after reflow and keyboard access to file details.

#### 27. Sorting

**Standard** · [Sort Header](#sort-header) · Audit · *Parallel* · [Example · Sort states](design-system/sort-header.png)

- **Owner** · [`sort_header`](../../src/pullbox/ui/templates/components/sort_header.html) places the icon after the label for links, partial requests and local actions. The caller owns applied order.
- **Existing sites** · [History](../../src/pullbox/ui/templates/partials/download_history_results.html) · [Library](../../src/pullbox/ui/templates/pages/library.html) · [Issue Search](../../src/pullbox/ui/templates/pages/issue_search.html)
- **Related tests** · [Rendered label and icon order](../../tests/ui/test_sort_header_contract.py) · [Visual placement and keyboard focus](../../tests/e2e/test_sort_header.py) · [Folder URLs](../../tests/ui/test_library_presenters.py#L8) · [History sorting](../../tests/ui/test_downloads_ui_routes.py#L840) · [Issue Search counts](../../tests/ui/test_search_results_ui.py#L1060) · [Per-tab order](../../tests/e2e/test_issue_search_workspace.py#L93)
- **Migration and check** · Replace remaining local sort macros and bare heading clicks. Verify [icon placement, keyboard activation, failure and independent tab order](#sort-header-pilot).

#### 28. History details

**Standard** · [Inspector](#inspector) · Audit · *Partial* · [Example · Inspection with a separate selection](design-system/library.png) · [Notes](#library-browser-and-path-selection)

- **Owner** · Proposed `inspector` for history, file and field details. Reuse its body in a [dialog](#dialog-frame) when docking fails.
- **Existing sites** · [Downloads](../../src/pullbox/ui/templates/partials/download_history_results.html) · [Tools](../../src/pullbox/ui/templates/partials/utilities_history_results.html)
- **Related tests** · [History error details](../../tests/ui/test_downloads_ui_routes.py#L701) · [Visible row tracking](../../tests/e2e/test_intervention_page.py#L811)
- **Migration and check** · Replace long error disclosures. Inspect 012 then 013, deliver 012 last and close after sorting. Restore focus to 013 and preserve checks.

#### 29. Numbered pagination

**Standard** · [Query, filters and pagination](#query-filters-and-pagination) · Audit · *Parallel* · [Example · Wide and narrow docks](design-system/table-tools.png) · [Notes](#query-filters-and-pagination)

- **Owner** · [`pagination`](../../src/pullbox/ui/templates/components/pagination.html#L8) for numbered navigation in the [dock](#permanent-footer) or an embedded list. Adapt [`local_pagination`](../../src/pullbox/ui/templates/components/pagination.html#L115) to the same control.
- **Existing sites** · [Pager](../../src/pullbox/ui/templates/components/pagination.html) · [Preview](../../src/pullbox/ui/static/js/story-arc-preview.js)
- **Related tests** · [Single page](../../tests/e2e/test_series_page.py#L1024) · [Page size and URL](../../tests/e2e/test_pull_list_page.py#L87)
- **Migration and check** · Retire separate number generators. Check server and client parity, zero and one page, boundary states, invalid jumps, blur and record 126 on a size change.

#### 30. Continuation and offsets

**Standard** · [Query, filters and pagination](#query-filters-and-pagination) · Audit · *Partial*

- **Owner** · Use the [pager](#query-filters-and-pagination) for loaded records and [Button](#button) to load more. The provider or log view owns its cursor.
- **Existing sites** · [Provider](../../src/pullbox/ui/templates/components/metadata_result_tools.html) · [Logs](../../src/pullbox/ui/templates/components/log_viewer.html)
- **Related tests** · [Provider paging](../../tests/e2e/test_metadata_series_search.py#L793) · [Sort across loaded results](../../tests/ui/test_metadata_series_search.py#L314)
- **Migration and check** · Preserve offsets and prior rows. Keep Load more available with no matches in a partial set. Never invent a total for sequential navigation.

#### 31. Pills, status and counts

**Standard** · [Status and counts](#status-and-counts) · Audit · *Parallel* · [Example · Review status and Activity count](design-system/status.png)

- **Owner** · [`status_badge`](../../src/pullbox/ui/templates/components/status_badge.html#L2) renders one mapped state. Proposed `status_map` sets labels and tones by entity and state. Proposed `count_badge` shows totals.
- **Existing sites** · [Badge](../../src/pullbox/ui/templates/components/status_badge.html) · [Results](../../src/pullbox/ui/templates/partials/whats_new_results_inner.html)
- **Related tests** · [Activity count](../../tests/e2e/test_activity_refresh.py#L301) · [Health pills](../../tests/e2e/test_settings_page.py#L819)
- **Migration and check** · Move local mappings into the shared registry. Check neutral waiting, amber stale results and separate ownership and reading facts.

#### 32. Gauges and totals

**Standard** · [Metrics and gauges](#metrics-and-gauges) · Audit · *Parallel* · [Example · Ownership gauge and totals](design-system/status.png) · [Notes](#status-and-counts)

- **Owner** · Proposed `metric` for values and totals with an optional gauge. Caller supplies unit and known denominator.
- **Existing sites** · [Dashboard](../../src/pullbox/ui/templates/partials/dashboard_briefing.html) · [Pull List](../../src/pullbox/ui/templates/partials/pull_list_header.html)
- **Related tests** · [Dashboard gauges](../../tests/e2e/test_dashboard_page.py#L243) · [Health totals](../../tests/e2e/test_health_page.py#L227)
- **Migration and check** · Replace local rings and totals. Test empty and incomplete catalogs separately.

#### 33. Progress and jobs

**Standard** · [Progress and Activity](#progress-and-activity) · Audit · *Parallel* · [Example · Overall and file progress](design-system/jobs.png)

- **Owner** · Proposed `progress_bar` supports overall, subordinate and unknown progress. Activity and Queue share the same job ID.
- **Existing sites** · [Activity](../../src/pullbox/ui/templates/base.html) · [Import](../../src/pullbox/ui/templates/partials/import_step_progress.html)
- **Related tests** · [Import counters](../../tests/e2e/test_import_performance_progress.py#L29) · [Activity progress](../../tests/e2e/test_sidebar_shell.py#L281)
- **Migration and check** · Replace job-specific tracks. Check two bars on both scan and import. Keep [all Activity cards](#exceptions) reachable.

#### 34. Empty and loading views

**Standard** · [Loading, empty and error states](#loading-empty-and-error-states) · Audit · *Parallel* · [Example · First load and recovery](design-system/table-states.png) · [Notes](#table-result-states)

- **Owner** · Proposed `spinner` for button or standalone foreground work. Proposed `result_state` for loading, empty and failed reads.
- **Existing sites** · [Series](../../src/pullbox/ui/templates/partials/series_results_body.html) · [Search](../../src/pullbox/ui/templates/components/comicvine_search_loading.html)
- **Related tests** · [Pending search](../../tests/ui/test_metadata_series_search.py#L155) · [Failed search](../../tests/ui/test_metadata_series_search.py#L195)
- **Migration and check** · Remove custom spinners. Verify the foreground delay, job handoff, hidden placeholders, filtered zero, partial failure and [stale results](#table-result-states).

#### 35. Alerts, notices and toasts

**Standard** · [Notices and toasts](#notices-and-toasts) · [Undo](#undo-and-recovery) · Audit · *Parallel* · [Example · Notice and tinted Undo toast](design-system/feedback.png) · [Notes](#loading-empty-and-error-states)

- **Owner** · Unify [`alert_banner`](../../src/pullbox/ui/templates/components/settings_shell.html#L81) and [`inline_alert`](../../src/pullbox/ui/templates/components/settings_shell.html#L104) as placements of one notice. Use [`showToast`](../../src/pullbox/ui/static/js/pullbox.js#L22254) for transient outcomes.
- **Existing sites** · [Toast](../../src/pullbox/ui/templates/partials/toast.html) · [Runtime](../../src/pullbox/ui/static/js/pullbox.js)
- **Related tests** · [Rejection toast](../../tests/ui/test_intervention_ui.py#L1741) · [Notice expiry](../../tests/e2e/test_story_arc_link_review_modal.py#L517)
- **Migration and check** · Retire duplicate notices. Announce once. Test dismissal, pause and an Undo path after the toast expires. Apply the [recovery limits](#undo-and-recovery) of the affected state.

#### 36. Refresh and live regions

**Standard** · [Live updates](#live-updates) · Audit · *Partial* · [Example · Reordering and completion](design-system/table-live.png) · [Notes](#live-updates)

- **Owner** · Extend [`liveUpdatesController`](../../src/pullbox/ui/static/js/pullbox.js#L22041) and [`pullboxLiveUpdatesEnabled`](../../src/pullbox/ui/static/js/pullbox.js#L21681) with shared scheduling and reconciliation. Only [Issue Search](#issue-search-and-acquisition) holds late candidates.
- **Existing sites** · [Downloads](../../src/pullbox/ui/templates/partials/download_queue.html) · [Processing](../../src/pullbox/ui/templates/partials/pp_queue.html)
- **Related tests** · [Pause persistence](../../tests/e2e/test_accessibility.py#L276) · [Return to a visible tab](../../tests/e2e/test_activity_refresh.py#L169)
- **Migration and check** · Retire independent pause flags. Test cross-tab pause, one read on return, safe reorder, numeric scroll, terminal rows, protected edits, stale replies and rates.

[Back to families](#finding-the-owner)

### Dialogs, review and recovery

- **Dialogs** · [Frame](#37-dialog-frame-and-host) · [Confirm](#38-confirm-or-review) · [Delete](#39-deletion-scope-and-recovery)
- **Review** · [File pickers](#40-file-and-folder-picking) · [Import](#41-import-review-and-recovery) · [Matching](#42-matching-and-pickers) · [Logs](#43-logs-and-job-detail)

#### 37. Dialog frame and host

**Standard** · [Dialog frame](#dialog-frame) · Audit · *Parallel* · [Example · Mobile dialog layouts](design-system/mobile.png) · [Notes](#mobile-dialogs)

- **Owner** · Proposed `dialog_frame` for simple and contextual headers, body and footer. Hosts supply content and exit policy.
- **Existing sites** · [Arc review](../../src/pullbox/ui/templates/partials/story_arc_review_dialog.html) · [Linking](../../src/pullbox/ui/templates/components/provider_link_dialog.html)
- **Related tests** · [Arc review scroll](../../tests/e2e/test_story_arc_link_review_modal.py#L412) · [Reader focus](../../tests/e2e/test_accessibility.py#L202)
- **Migration and check** · Converge [`modal.html`](../../src/pullbox/ui/templates/components/modal.html) and feature shells. Check focus, scroll, busy exits, compact actions and [mobile layouts](#mobile-dialogs).

#### 38. Confirm or review

**Standard** · [Confirmation and deletion](#confirmation-and-deletion) · Audit · *Parallel* · [Example · Safe initial focus](design-system/confirm.png)

- **Owner** · [`pbConfirm`](../../src/pullbox/ui/templates/components/confirm_modal.html) for short neutral or destructive decisions. Render it in the same [dialog](#dialog-frame) frame as evidence review.
- **Existing sites** · [Confirm](../../src/pullbox/ui/templates/components/confirm_modal.html) · [Review](../../src/pullbox/ui/templates/partials/import_review_gate.html)
- **Related tests** · [Cancel focus and Escape](../../tests/e2e/test_accessibility.py#L115) · [Cancel without submitting](../../tests/e2e/test_whats_new_grab.py#L259)
- **Migration and check** · Keep a single confirmation host. Test safe initial focus and dismissal without submitting. Recheck [operation previews](#operation-previews-and-conflicts) before approval.

#### 39. Deletion scope and recovery

**Standard** · [Confirmation and deletion](#confirmation-and-deletion) · Audit · *Partial* · [Example · Series removal scope](design-system/confirm.png)

- **Owner** · Use the [dialog](#dialog-frame) frame with [`deletion_impact.html`](../../src/pullbox/ui/templates/components/deletion_impact.html) for series or [`deletion_intent.html`](../../src/pullbox/ui/templates/components/deletion_intent.html) for files.
- **Existing sites** · [Series](../../src/pullbox/ui/templates/components/series_delete_modal.html) · [File](../../src/pullbox/ui/templates/components/file_delete_modal.html)
- **Related tests** · [Series folder scope](../../tests/e2e/test_series_page.py#L1613) · [File approval](../../tests/e2e/test_issue_detail_page.py#L334)
- **Migration and check** · Remove duplicate frames. Default series removal to records only. Invalidate approval on changed impact. Use [operation previews](#operation-previews-and-conflicts) for file conflicts.

#### 40. File and folder picking

**Standard** · [Library Browser and path selection](#library-browser-and-path-selection) · Audit · *Partial* · [Example · Folder navigation and file selection](design-system/library.png)

- **Owner** · [`file_browser.html`](../../src/pullbox/ui/templates/components/file_browser.html) for single or multiple files or folders. Proposed `folder_tree` shares navigation with Library Browser.
- **Existing sites** · [Browser](../../src/pullbox/ui/templates/components/file_browser.html) · [Library](../../src/pullbox/ui/templates/pages/library.html)
- **Related tests** · [Mobile folder picker](../../tests/e2e/test_utilities_page.py#L2468) · [Multiple folders](../../tests/e2e/test_utilities_page.py#L3460)
- **Migration and check** · Replace separate tree controls. Keep management out of pickers. Restore focus after Properties.

#### 41. Import review and recovery

**Standard** · [Collection import](#collection-import) · Audit · *Partial* · [Example · Import review and exclusions](design-system/import.png)

- **Owner** · [`importReviewData`](../../src/pullbox/ui/static/js/pullbox.js#L7608) owns review state. Use [tabs](#segments-and-filters), [selection](#switches-and-selection), [progress](#progress-and-activity) and [confirmation](#confirmation-and-deletion) by job and file ID.
- **Existing sites** · [Tabs](../../src/pullbox/ui/templates/partials/import_review_lane_rail.html) · [Review](../../src/pullbox/ui/templates/partials/import_review_gate.html)
- **Related tests** · [Review refresh](../../tests/e2e/test_import_review_workspace.py#L421) · [Progress after reload](../../tests/e2e/test_import_performance_progress.py#L29)
- **Migration and check** · Replace lane navigation. Import only selected Ready files. Verify exclusion reasons and recovery on a 20,000-file run. Confirm mode and destination again after a change.

#### 42. Matching and pickers

**Standard** · [Intervention and matching](#intervention-and-matching) · Audit · *Partial* · [Example · Distinguishing same-name matches](design-system/choices.png) · [Notes](#dropdowns-and-comboboxes)

- **Owner** · [`matching_issue`](../../src/pullbox/ui/templates/components/matching_issue.html#L1) displays identity and evidence. Use [comboboxes](#dropdowns-and-comboboxes) for lookup and the [inspector](#inspector) for comparison.
- **Existing sites** · [Review](../../src/pullbox/ui/templates/partials/matching_review.html) · [Issue picker](../../src/pullbox/ui/templates/partials/enrichment_issue_picker.html)
- **Related tests** · [Comparison before assignment](../../tests/e2e/test_library_manual_matching.py#L38) · [Picker eligibility](../../tests/ui/test_matching_ui_routes.py#L105)
- **Migration and check** · Replace duplicate identity views. Recheck stale evidence and separate matching, staging and linking. Check [Undo rejection](#undo-and-recovery) independently of acquisition.

#### 43. Logs and job detail

**Standard** · [System and Health](#system-and-health) · Audit · *Shared* · [Example · Job details in Activity](design-system/jobs.png) · [Notes](#progress-and-activity)

- **Owner** · [`log_viewer`](../../src/pullbox/ui/templates/components/log_viewer.html#L18) with search, filters and paging. Show job details in the [inspector](#inspector).
- **Existing sites** · [Viewer](../../src/pullbox/ui/templates/components/log_viewer.html) · [Job detail](../../src/pullbox/ui/templates/partials/utilities_history_job_detail.html)
- **Related tests** · [Shared log viewer](../../tests/e2e/test_system_page.py#L550) · [Job history polling](../../tests/e2e/test_utilities_page.py#L1085)
- **Migration and check** · Keep import logs on the same viewer. Check reconnect, scroll position and pending entry count.

[Back to families](#finding-the-owner)

<a id="catalog-and-discovery"></a>

### Add records and manage the library

- **Add and acquire** · [Results](#44-discovery-results) · [Add and find records](#45-add-and-find-records) · [Acquisition](#49-acquisition-and-result-actions)
- **Metadata** · [Providers](#46-sources-and-provider-links) · [Editors](#47-metadata-editors) · [Files](#48-file-metadata-and-maintenance)
- **Library** · [Grids and lists](#50-grid-list-and-reading-cards) · [Details](#51-detail-heroes-and-covers) · [Reader and profiles](#52-reader-and-profile-dialogs) · [Story arcs](#53-story-arc-review)

#### 44. Discovery results

**Standard** · [Adding a series or story arc](#adding-a-series-or-story-arc) · Audit · *Parallel* · [Example · In-library release state](design-system/watch.png) · [Notes](#watch-activation)

- **Owner** · Proposed `discovery_result` combines [covers](#cover-grids-and-lists) and [status](#status-and-counts). Providers supply identity, availability and source links.
- **Existing sites** · [Series](../../src/pullbox/ui/templates/components/comicvine_result_card.html) · [Arcs](../../src/pullbox/ui/templates/partials/story_arc_catalog_results.html)
- **Related tests** · [Series source selection](../../tests/e2e/test_metadata_series_search.py#L793) · [Arc result layout](../../tests/e2e/test_story_arc_catalog_page.py#L225)
- **Migration and check** · Retire provider-specific card shells. Verify the same in-library state across sources.

<a id="45-add-find-and-watch"></a>

#### 45. Add and find records

**Standard** · [Adding a series or story arc](#adding-a-series-or-story-arc) · Audit · *Partial* · [Example · Separate Add shortcuts](design-system/header.png) · [Notes](#header)

- **Owner** · Add Series and Add Story Arc share [search](#search-and-recent-terms) and [results](#adding-a-series-or-story-arc). For future interest see [Watch activation and identity](#d3-watch-activation-and-identity).
- **Existing sites** · [Series](../../src/pullbox/ui/templates/pages/add_series.html) · [Arcs](../../src/pullbox/ui/templates/pages/story_arc_add.html)
- **Related tests** · [Series review before Add](../../tests/e2e/test_metadata_series_search.py#L64) · [Arc preview and Add](../../tests/e2e/test_story_arc_catalog_page.py#L787)
- **Migration and check** · Keep separate destinations. Review previews a choice. Add commits it.

#### 46. Sources and provider links

**Standard** · [Metadata and providers](#metadata-and-providers) · Audit · *Partial* · [Example · Linked providers and field comparison](design-system/provider.png)

- **Owner** · [`provider_row`](../../src/pullbox/ui/templates/components/metadata_sources_card.html#L18) for source identity. [`entity_link_dialog`](../../src/pullbox/ui/templates/components/provider_link_dialog.html#L30) for verification and the [inspector](#inspector) for field evidence.
- **Existing sites** · [Series](../../src/pullbox/ui/templates/partials/series_metadata_links.html) · [Issues](../../src/pullbox/ui/templates/partials/issue_metadata_links.html)
- **Related tests** · [Series unlink scope](../../tests/e2e/test_series_metadata_links.py#L18) · [Issue unlink preview](../../tests/e2e/test_issue_metadata_links.py#L213)
- **Migration and check** · Unify series and issue rows. Compare one field at a time. Preserve exclusions and locks through unlink and refresh.

#### 47. Metadata editors

**Standard** · [Metadata and providers](#metadata-and-providers) · Audit · *Shared* · [Example · Issue editor and draft inspector](design-system/provider.png)

- **Owner** · Share [`editor_fields`](../../src/pullbox/ui/templates/components/metadata_editor.html#L55) across hosts. Use [dedicated pages](#choosing-a-container) for Series and Issue. Adapt [`editor_dialog`](../../src/pullbox/ui/templates/components/metadata_editor.html#L5) to the [dialog frame](#dialog-frame) for short Story Arc edits only. Keep chapter ordering and multi-step work on a page.
- **Existing sites** · [Editor](../../src/pullbox/ui/templates/components/metadata_editor.html) · [Series](../../src/pullbox/ui/templates/partials/series_metadata_editor.html#L9) · [Issue](../../src/pullbox/ui/templates/partials/issue_library_editor.html) · [Story Arc](../../src/pullbox/ui/templates/partials/story_arc_metadata_editor.html#L4)
- **Related tests** · [Reversible field locks](../../tests/e2e/test_series_metadata_editor.py#L346) · [Issue validation and drafts](../../tests/e2e/test_issue_metadata_editor.py#L347)
- **Migration and check** · Retire the Series and Issue dialog hosts. Test opening in a new tab and returning with Back. Preserve field locks, intentional blanks and drafts through Undo and failed saves.

#### 48. File metadata and maintenance

**Standard** · [File metadata and maintenance](#file-metadata-and-maintenance) · [Previews](#operation-previews-and-conflicts) · Audit · *Partial* · [Example · Checked and inspected files](design-system/library.png) · [Notes](#library-browser-and-path-selection)

- **Owner** · File maintenance combines [selection](#switches-and-selection) and [progress](#progress-and-activity) with the metadata [editor](#metadata-and-providers). The workflow owns file IDs, fields and destination.
- **Existing sites** · [Preview](../../src/pullbox/ui/static/js/series-metadata-propagation.js) · [Tests](../../tests/e2e/test_series_metadata_propagation.py)
- **Related tests** · [Current preview selection](../../tests/e2e/test_series_metadata_propagation.py#L74) · [Protected titles](../../tests/e2e/test_series_metadata_propagation.py#L194)
- **Migration and check** · Start empty. Preserve checked copies when filtering. Invalidate approval on any change to the write scope. Check [conflict recovery](#operation-previews-and-conflicts) after a destination changes.

#### 49. Acquisition and result actions

**Standard** · [Issue Search and acquisition](#issue-search-and-acquisition) · Audit · *Parallel* · [Example · Grab, Review and source retry](design-system/acquisition.png)

- **Owner** · Issue Search uses [tabs](#segments-and-filters), one [table](#data-table) and [Sort Header](#sort-header). [`mountIssueSearchActions`](../../src/pullbox/ui/static/js/issue-search-actions.js#L6) guards both tabs and details.
- **Existing sites** · [Workspace](../../src/pullbox/ui/templates/pages/issue_search.html) · [Results](../../src/pullbox/ui/templates/partials/issue_search_results.html)
- **Related tests** · [Manual search host](../../tests/e2e/test_series_detail_page.py#L684) · [Tooltip dismissal](../../tests/e2e/test_series_detail_page.py#L711) · [Acquisition actions](../../tests/e2e/test_issue_search_actions.py)
- **Migration and check** · Verify local filtering, per-issue Grab, review of risky packs, [accepted arrivals](../../tests/e2e/test_issue_search_workspace.py) and [independent retries by source](../../tests/ui/test_issue_search_retry.py).

#### 50. Grid, list and reading cards

**Standard** · [Cover grids and lists](#cover-grids-and-lists) · Audit · *Partial* · [Example · Reading rows at two widths](design-system/reading.png) · [Notes](#reading-workspace)

- **Owner** · Proposed `cover_item` for grid and list identity. Use [reading rows](#reading-workspace) for reading actions.
- **Existing sites** · [Series](../../src/pullbox/ui/templates/partials/series_results_body.html) · [Reading](../../src/pullbox/ui/templates/partials/reading_results.html)
- **Related tests** · [List and grid progress](../../tests/e2e/test_series_page.py#L713) · [Missing cover](../../tests/e2e/test_reading_page.py#L26)
- **Migration and check** · Remove duplicate artwork wrappers. Check a missing cover, alternate views and unchanged progress.

#### 51. Detail heroes and covers

**Standard** · [Detail pages](#detail-pages) · Audit · *Parallel* · [Example · Cover and reading actions](design-system/detail.png)

- **Owner** · Proposed `detail_header` owns title, 144px artwork and action slots. Reuse [covers](#cover-grids-and-lists) and the actions from [reading rows](#reading-workspace).
- **Existing sites** · [Series](../../src/pullbox/ui/templates/partials/series_detail_hero.html) · [Issues](../../src/pullbox/ui/templates/partials/issue_detail_hero.html)
- **Related tests** · [Long series titles](../../tests/ui/test_series_detail_ui_routes.py#L205) · [Issue cover and actions](../../tests/ui/test_issue_detail_ui_routes.py#L289)
- **Migration and check** · Replace hero copies. Check long titles, missing artwork and reading priority across record types.

#### 52. Reader and profile dialogs

**Standard** · [Reader controls](#reader-controls) · Audit · *Shared* · [Example · Reader shell](design-system/reader.png)

- **Owner** · Use the [reader](#reader-controls) for both sessions and previews. Adapt [`profile_dialog`](../../src/pullbox/ui/templates/components/profile_dialog.html#L3) to the [inspector](#inspector) or [dialog](#dialog-frame).
- **Existing sites** · [Preview](../../src/pullbox/ui/templates/partials/import_collection_body.html) · [Profile](../../src/pullbox/ui/templates/components/profile_dialog.html)
- **Related tests** · [Import preview and return](../../tests/e2e/test_import_review_workspace.py#L286) · [Creator profile](../../tests/e2e/test_creator_profile.py#L190)
- **Migration and check** · Keep previews out of reading history. Verify [profile exploration](#library-search-and-profiles) restores focus.

#### 53. Story arc review

**Standard** · [Story arc order and updates](#story-arc-order-and-updates) · Audit · *Partial*

- **Owner** · Arc review combines [reordering](#editable-lists), [status](#status-and-counts) and [confirmation](#confirmation-and-deletion). The arc owns placement and exclusions.
- **Existing sites** · [Comparison](../../src/pullbox/ui/templates/pages/story_arc_linked_comparison.html) · [Catalog](../../src/pullbox/services/story_arc_catalog.py)
- **Related tests** · [Provider order preview](../../tests/e2e/test_story_arc_catalog_page.py#L89) · [Reviewed order on refresh](../../tests/e2e/test_story_arc_catalog_page.py#L379)
- **Migration and check** · Refresh twice. Preserve skips, the bookmarked issue and custom positions. Review file moves separately.

[Back to families](#finding-the-owner)

<a id="discovery-metadata-and-specialized-fields"></a>

### Library search, releases and Watch

- **Discovery** · [Library search](#d1-global-library-search-and-exploration) · [Pull List](#d2-pull-list-and-release-navigation) · [Watch](#d3-watch-activation-and-identity)
- **Metadata** · [Variants](#d4-variant-count-and-gallery-identity) · [Library utility](#d5-combined-metadata-utility)
- **Fields** · [Range and date controls](#specialized-fields)

#### D1. Global library search and exploration

**Standard** · [Library search and profiles](#library-search-and-profiles) · Audit · *Gap* · [Example · Library search and lookups](design-system/choices.png) · [Notes](#dropdowns-and-comboboxes)

- **Owner** · Use [search](#search-and-recent-terms) to open an addressable [profile](#library-search-and-profiles). A credit opens the [inspector](#inspector).
- **Existing sites** · [Shell](../../src/pullbox/ui/templates/base.html) · [Subjects](../../src/pullbox/ui/templates/partials/subject_issues.html)
- **Related tests** · [Saved subject links](../../tests/ui/test_issue_subject_links.py#L17) · [Profile navigation](../../tests/e2e/test_creator_profile.py#L190)
- **Migration and check** · Avoid a separate search field. Show a top match only for a clear winner. Check ambiguous titles and names.

#### D2. Pull List and release navigation

**Standard** · [Releases and monitoring](#releases-and-monitoring) · Audit · *Partial* · [Example · Release date and Watching state](design-system/watch.png) · [Notes](#watch-activation)

- **Owner** · Pull List uses the [workspace](#workspace-boundaries), [tabs](#segments-and-filters) and a [table](#data-table). Derive Watching from [Watch](#watch-activation).
- **Existing sites** · [Pull List](../../src/pullbox/ui/templates/partials/pull_list_results_body.html) · [Series](../../src/pullbox/ui/templates/partials/series_detail_actions.html)
- **Related tests** · [Monitoring changes](../../tests/e2e/test_pull_list_page.py#L103) · [Watching and cancellation](../../tests/e2e/test_whats_new_watch.py#L78)
- **Migration and check** · Retain separate Releases, Monitoring and Watching views. Check in-store date groups and Monitoring totals.

#### D3. Watch activation and identity

**Standard** · [Watch activation](#watch-activation) · Audit · *Partial* · [Example · Watch through activation](design-system/watch.png)

- **Owner** · Watch owns future interest, identity and due dates through the refresh service. For immediate additions see [Add and find records](#45-add-and-find-records). Render actionable state through [status](#status-and-counts) and [Button](#button).
- **Existing sites** · [Refresh](../../src/pullbox/services/whats_new_refresh_service.py) · [Tests](../../tests/integration/metadata_identity/test_watch_release_refresh.py)
- **Related tests** · [Legacy publication gate](../../tests/integration/metadata_identity/test_watch_release_refresh.py#L344) · [Cancellation during refresh](../../tests/integration/metadata_identity/test_watch_release_refresh.py#L527)
- **Migration and check** · Activate verified identities on the in-store date. Refresh twice and test duplicate protection.

#### D4. Variant count and gallery identity

**Standard** · [Editions and artwork](#editions-and-artwork) · Audit · *Partial* · [Example · Editions with missing artwork](design-system/gallery.png)

- **Owner** · The variant registry supplies accepted editions to the [gallery](#editions-and-artwork). Keep provider totals separate.
- **Existing sites** · [Editions](../../src/pullbox/services/whats_new_editions.py) · [Registry](../../src/pullbox/services/variant_registry.py)
- **Related tests** · [Logical issue grouping](../../tests/ui/test_whats_new_ui_routes.py#L861) · [Artwork versus editions](../../tests/unit/test_issue_cover_listings.py#L28)
- **Migration and check** · Count accepted alternates including missing art. Exclude the primary and verify zero versus unknown.

#### D5. Combined metadata utility

**Standard** · [Utilities](#utilities) · Audit · *Parallel* · [Example · Metadata refresh in Activity](design-system/jobs.png) · [Notes](#progress-and-activity)

- **Owner** · Refresh library metadata and Reconcile share a [tool header](#utilities), job [progress](#progress-and-activity) and a metadata [editor](#metadata-and-providers).
- **Existing sites** · [Routes](../../src/pullbox/ui/utilities_routes.py) · [Current tool](../../src/pullbox/ui/templates/pages/utilities_enrichment.html)
- **Related tests** · [Library enrichment](../../tests/e2e/test_utilities_enrichment.py#L828) · [Reconciliation choices](../../tests/e2e/test_reconcile_metadata.py#L298)
- **Migration and check** · Retire separate launchers. Queue each execution once. Preserve protected fields. Keep Synchronize library metadata separate.

[Back to families](#finding-the-owner)

### Specialized fields

- [Numeric ranges](#f1-numeric-range-inputs) · [Dates and expiry](#f2-date-input-and-expiry)

#### F1. Numeric range inputs

**Standard** · [Field anatomy and validation](#field-anatomy-and-validation) · Audit · *Gap*

- **Owner** · Use [fields](#field-anatomy-and-validation) with a native range, output and caller-supplied bounds and step.
- **Existing sites** · [Search](../../src/pullbox/ui/templates/partials/settings_search.html) · [Import](../../src/pullbox/ui/templates/partials/import_step_source.html)
- **Related tests** · [Import threshold validation](../../tests/unit/test_import_schemas.py#L195) · [Confidence percentage conversion](../../tests/unit/test_configurable_scoring.py#L594)
- **Migration and check** · Check live percentage, keyboard steps and both endpoints for each field.

#### F2. Date input and expiry

**Standard** · [Field anatomy and validation](#field-anatomy-and-validation) · Audit · *Verify*

- **Owner** · Use [fields](#field-anatomy-and-validation) with a native date and a calendar minimum supplied by the caller.
- **Existing sites** · [Expiry](../../src/pullbox/ui/templates/partials/security_api_access.html)
- **Related tests** · [Minimum date markup](../../tests/ui/test_security_shell_ui_routes.py#L122)
- **Migration and check** · Test blank, yesterday and today without shifting the calendar date.

[Back to families](#finding-the-owner)

### Reading and refresh continuity

- **Reading** · [Workspace](#r1-reading-workspace-and-lists) · [Progress](#r2-reading-progress-and-completion) · [Controls](#r3-reader-controls-and-preferences)
- **Reader** · [Page fit and gestures](#r4-reader-fit-spreads-and-gestures) · [Navigation](#r5-reader-navigation-and-recovery)
- **Continuity** · [Refresh](#s1-reading-and-dashboard-refresh-continuity) · [Table cells](#s2-table-identity-and-value-cells) · [Row actions](#s3-record-navigation-and-row-actions)

#### R1. Reading workspace and lists

**Standard** · [Reading workspace](#reading-workspace) · Audit · *Partial* · [Example · Continue reading on desktop and phone](design-system/reading.png)

- **Owner** · [`reading_issue_card.html`](../../src/pullbox/ui/templates/partials/reading_issue_card.html) supplies reading rows to Reading and Dashboard using [reading state](#reading-progress).
- **Existing sites** · [Workspace](../../src/pullbox/ui/templates/pages/reading.html) · [Card](../../src/pullbox/ui/templates/partials/reading_issue_card.html)
- **Related tests** · [Keyboard access and reflow](../../tests/e2e/test_reading_page.py#L50) · [Card actions](../../tests/ui/test_reading_ui_routes.py#L227)
- **Migration and check** · Share progress, commands and history. Reflow actions at 260px. Preserve progress in future lists.

#### R2. Reading progress and completion

**Standard** · [Reading progress](#reading-progress) · Audit · *Partial* · [Example · Saved position, completion and Undo](design-system/position.png)

- **Owner** · [`readingStateActions`](../../src/pullbox/ui/static/js/pullbox.js#L816) and the reading state service own user and issue updates.
- **Existing sites** · [Runtime](../../src/pullbox/ui/static/js/pullbox.js) · [State](../../src/pullbox/services/reader_state_service.py)
- **Related tests** · [Deliberate completion](../../tests/e2e/test_issue_detail_page.py#L804) · [Failed reread](../../tests/e2e/test_issue_detail_page.py#L846)
- **Migration and check** · Reopen page 8 after jumping to 24. Clear the bookmark only after completion saves. Test [Undo](#undo-and-recovery) after the toast expires.

#### R3. Reader controls and preferences

**Standard** · [Reader controls](#reader-controls) · Audit · *Partial* · [Example · Split controls and Hide now](design-system/reader.png)

- **Owner** · [`reader_dialog.html`](../../src/pullbox/ui/templates/components/reader_dialog.html) and [`readerMixin`](../../src/pullbox/ui/static/js/pullbox.js#L19051) own Toolbar layout, visibility and preferences.
- **Existing sites** · [Controls](../../src/pullbox/ui/templates/components/reader_dialog.html) · [Runtime](../../src/pullbox/ui/static/js/pullbox.js)
- **Related tests** · [Preferences across issues](../../tests/e2e/test_issue_detail_page.py#L422) · [Hidden controls](../../tests/e2e/test_issue_detail_page.py#L933)
- **Migration and check** · Keep one reader for Single, Split and Floating. Restore hidden controls and preserve focused actions. Verify [Undo](#undo-and-recovery) within its scope and session.

#### R4. Reader fit, spreads and gestures

**Standard** · [Page layout and gestures](#page-layout-and-gestures) · Audit · *Partial* · [Example · Tap zones and gesture priority](design-system/gestures.png)

- **Owner** · The [reader](#reader-controls) owns Page layout, fit, direction, gestures and keyboard commands.
- **Existing sites** · [Reader](../../src/pullbox/ui/templates/components/reader_dialog.html) · [Gestures](../../src/pullbox/ui/static/js/pullbox.js)
- **Related tests** · [Direction and sizing](../../tests/e2e/test_issue_detail_page.py#L721) · [Swipe and center tap](../../tests/e2e/test_issue_detail_page.py#L933)
- **Migration and check** · Test spread pairing, pinch release and panning after rotation. Check the [phone fit exception](#exceptions).

#### R5. Reader navigation and recovery

**Standard** · [Reader navigation](#reader-navigation) · Audit · *Partial* · [Example · Page navigation controls](design-system/reader.png) · [Notes](#reader-controls)

- **Owner** · The [reader](#reader-controls) owns navigation and decoding. Use [reading state](#reading-progress) for confirmed progress.
- **Existing sites** · [Reader](../../src/pullbox/ui/templates/components/reader_dialog.html) · [Runtime](../../src/pullbox/ui/static/js/pullbox.js)
- **Related tests** · [Retry in place](../../tests/e2e/test_issue_detail_page.py#L913) · [Failed issue switch](../../tests/e2e/test_issue_detail_page.py#L523)
- **Migration and check** · Retain the last good page. Test [recovery](#reader-recovery) after failed transitions, cache changes and offline saves.

#### S1. Reading and Dashboard refresh continuity

**Standard** · [No flash](#no-flash) · Audit · *Verify* · [Example · Continue reading on Dashboard](design-system/dashboard.png) · [Notes](#dashboard)

- **Owner** · The [shell](#4-application-shell), [reading rows](#reading-workspace) and [live updates](#live-updates) share identity and swap timing.
- **Existing sites** · [Reading](../../src/pullbox/ui/templates/partials/reading_results.html) · [Dashboard](../../src/pullbox/ui/templates/partials/dashboard_continue_reading.html)
- **Related tests** · [Reading fragment refresh](../../tests/e2e/test_reading_page.py#L78) · [Dashboard shell stability](../../tests/e2e/test_dashboard_page.py#L57)
- **Migration and check** · Block flashes. Compare slow refresh frame by frame with Series and Story Arcs. Add frame checks across navigation, refresh and theme changes.

#### S2. Table identity and value cells

**Standard** · [Cells and row actions](#cells-and-row-actions) · Audit · *Parallel* · [Example · Series identity and aligned quantities](design-system/table-anatomy.png) · [Notes](#column-widths-and-order)

- **Owner** · Proposed `identity_cell` and `value_cell` within the [table](#data-table) use [covers](#cover-grids-and-lists) and [formatters](#language-and-formatting) for artwork and values.
- **Existing sites** · [Releases](../../src/pullbox/ui/templates/partials/whats_new_release_tables.html) · [History](../../src/pullbox/ui/templates/partials/download_history_results.html)
- **Related tests** · [Missing issue numbers](../../tests/ui/test_whats_new_ui_routes.py#L464) · [Live download sizes](../../tests/e2e/test_downloads_page.py#L125)
- **Migration and check** · Verify separate Owned and Read measures, monitoring and publication status, long paths, missing art, unknown sizes and issue suffixes.

#### S3. Record navigation and row actions

**Standard** · [Cells and row actions](#cells-and-row-actions) · Audit · *Partial* · [Example · One, two and overflow actions](design-system/row-actions.png) · [Notes](#row-action-placement)

- **Owner** · Proposed `row_actions` composes [buttons](#button) and [command menus](#20-menus-and-disclosure) from the same record commands used by the [inspector](#inspector). Keep record links and selection independent.
- **Existing sites** · [Library](../../src/pullbox/ui/templates/pages/library.html) · [History](../../src/pullbox/ui/templates/partials/download_history_results.html)
- **Related tests** · [Folder navigation](../../tests/e2e/test_library_page.py#L93) · [File properties](../../tests/e2e/test_library_manual_matching.py#L83) · [Narrow result actions](../../tests/e2e/test_issue_search_workspace.py#L223) · [Shared submission guard](../../tests/e2e/test_issue_search_actions.py#L59)
- **Migration and check** · Retire whole-row activation. Verify zero to three or more actions on phones and desktops, direct pairs, one submission guard, native context shortcuts and [focus by ID](#library-browser-and-path-selection).

[Back to families](#finding-the-owner)

### Foundations and detail surfaces

- **Appearance** · [Themes](#v1-theme-family-and-appearance) · [Type](#v2-typography-and-hierarchy) · [Spacing](#v3-density-spacing-and-control-geometry) · [Shape](#v4-shape-separators-and-elevation)
- **Behavior** · [Motion and focus](#v5-motion-focus-and-interaction-states) · [Reflow](#v6-responsive-shell-and-available-width) · [Language](#v7-terminology-and-value-formatting) · [Ownership](#v8-catalog-ownership-exceptions-and-enforcement)
- **Details** · [Content](#w1-detail-content-and-related-records) · [Artwork](#w2-edition-gallery-and-artwork-selection)

#### V1. Theme family and appearance

**Standard** · [Theme and appearance](#theme-and-appearance) · Audit · *Gap* · [Example · Theme families in light and dark](design-system/palettes.png)

- **Owner** · The [shell](#4-application-shell) and Display settings share proposed `appearance` state for family and mode.
- **Existing sites** · [Settings](../../src/pullbox/ui/templates/partials/settings_ui.html) · [Shell](../../src/pullbox/ui/templates/base.html)
- **Related tests** · [Theme choices](../../tests/e2e/test_settings_page.py#L1577) · [Theme toggle tooltip](../../tests/e2e/test_series_page.py#L298)
- **Migration and check** · Remove per-page palette decisions. Verify Classic and Printer’s Ink before first paint, including a manual override of System. Check [selected-row text](#theme-and-appearance) across all four palettes.

#### V2. Typography and hierarchy

**Standard** · [Typography](#typography) · Audit · *Partial* · [Example · Title, text and numeric values](design-system/type.png)

- **Owner** · [`input.css`](../../src/pullbox/ui/static/css/input.css) owns type roles for interface, identity and technical values.
- **Existing sites** · [Styles](../../src/pullbox/ui/static/css/input.css) · [Import](../../src/pullbox/ui/templates/partials/import_step_source.html)
- **Related tests** · [Table heading typography](../../tests/e2e/test_downloads_page.py#L1197) · [Pagination typography](../../tests/e2e/test_add_series_page.py#L372)
- **Migration and check** · Retire local size rules. Match column alignment to the value type.

#### V3. Density, spacing and control geometry

**Standard** · [Spacing and density](#spacing-and-density) · Audit · *Partial* · [Example · Standard and Compact rows](design-system/density.png)

- **Owner** · [`input.css`](../../src/pullbox/ui/static/css/input.css) owns spacing and control geometry. The [shell](#4-application-shell) applies density.
- **Existing sites** · [Styles](../../src/pullbox/ui/static/css/input.css) · [Shell](../../src/pullbox/ui/templates/base.html)
- **Related tests** · [Footer spacing ownership](../../tests/ui/test_footer_dock_contract.py#L65) · [Save button heights](../../tests/e2e/test_settings_page.py#L790)
- **Migration and check** · Keep type stable in Compact. Verify 40px and 36px table headers and one owner for each outer gap. On touch layouts, apply the 52px minimum to data rows with actions.

#### V4. Shape, separators and elevation

**Standard** · [Corners and depth](#corners-and-depth) · Audit · *Partial* · [Example · Raised menus and field borders](design-system/choices.png) · [Notes](#dropdowns-and-comboboxes)

- **Owner** · [`input.css`](../../src/pullbox/ui/static/css/input.css) owns radius, divider and shadow roles by surface.
- **Existing sites** · [Styles](../../src/pullbox/ui/static/css/input.css)
- **Related tests** · [Legacy toolbar corners](../../tests/e2e/test_downloads_page.py#L572)
- **Migration and check** · Remove repeated card frames. Keep workspaces flat and reserve elevation for floating layers.

#### V5. Motion, focus and interaction states

**Standard** · [Motion](#motion) · Audit · *Partial* · [Example · Focus, selection and location](design-system/states.png) · [Notes](#focus-and-accessibility)

- **Owner** · [`input.css`](../../src/pullbox/ui/static/css/input.css) owns motion and state styles. Each control owns focus and keyboard behavior.
- **Existing sites** · [Styles](../../src/pullbox/ui/static/css/input.css) · [Tests](../../tests/e2e/test_navigation.py)
- **Related tests** · [Reduced motion](../../tests/e2e/test_issue_detail_page.py#L1035) · [Focus during refresh](../../tests/e2e/test_series_detail_page.py#L267)
- **Migration and check** · Replace local transitions. Verify [focus, selection and current location](#focus-and-accessibility) separately. Check forced colors, reduced motion and focus during pending actions.

#### V6. Responsive shell and available width

**Standard** · [Responsive behavior](#responsive-behavior) · Audit · *Partial* · [Example · Desktop and mobile navigation](design-system/shell.png) · [Notes](#4-application-shell)

- **Owner** · The [shell](#4-application-shell) owns navigation. Each composition measures available space.
- **Existing sites** · [Shell](../../src/pullbox/ui/templates/base.html) · [Styles](../../src/pullbox/ui/static/css/input.css)
- **Related tests** · [Narrow header](../../tests/e2e/test_sidebar_shell.py#L38) · [Collapsed and mobile navigation](../../tests/e2e/test_sidebar_shell.py#L174)
- **Migration and check** · Test 320px and both sides of 1,024px with touch. Fit the inspector by usable width and restore navigation on close.

#### V7. Terminology and value formatting

**Standard** · [Language and formatting](#language-and-formatting) · Audit · *Parallel* · [Example · Issue labels and live values](design-system/type.png) · [Notes](#typography)

- **Owner** · [`formatters.py`](../../src/pullbox/ui/formatters.py) owns display formats. Use the same cases for server and live output.
- **Existing sites** · [Formatters](../../src/pullbox/ui/formatters.py) · [Tests](../../tests/ui/test_ui_formatters.py)
- **Related tests** · [Legacy size units](../../tests/ui/test_ui_formatters.py#L16) · [Issue numbers](../../tests/ui/test_ui_formatters.py#L29)
- **Migration and check** · Replace local conversions. Check zero, unknown, binary units, partial dates, issue suffixes, Processing and Automatic search.

#### V8. Catalog ownership, exceptions and enforcement

**Standard** · [Ownership and reuse](#ownership-and-reuse) · Audit · *Partial* · [Example · Sort Header pilot](design-system/sort-header.png) · [Notes](#sort-header)

- **Owner** · The engineering chapter defines the consolidation rules. This inventory names each entry point.
- **Existing sites** · [History](../../src/pullbox/ui/templates/partials/download_history_results.html) · [Search](../../src/pullbox/ui/templates/partials/issue_search_results.html)
- **Related tests** · [Pilot folder links](../../tests/ui/test_library_presenters.py#L8) · [History sorting](../../tests/ui/test_downloads_ui_routes.py#L840)
- **Migration and check** · Pilot [Sort Header](#sort-header) across three callers. Verify keyboard use and cleanup. Add separate checks for duplicate owners and exception handling. The pilot tests cover callers only. Document and test each exception.

#### W1. Detail content and related records

**Standard** · [Detail pages](#detail-pages) · Audit · *Gap* · [Example · Detail tabs and credit rows](design-system/detail.png)

- **Owner** · Detail pages share the [detail header](#detail-pages), [tabs](#segments-and-filters) and [inspector](#inspector). The record type supplies its primary work and related data.
- **Existing sites** · [Series](../../src/pullbox/ui/templates/pages/series_detail.html) · [Arcs](../../src/pullbox/ui/templates/pages/story_arc_detail.html)
- **Related tests** · [Series tab continuity](../../tests/e2e/test_series_detail_page.py#L574) · [Issue tab continuity](../../tests/e2e/test_issue_detail_page.py#L1134)
- **Migration and check** · Check primary work, Metadata and Files on all three record types. Preserve deep links.

#### W2. Edition gallery and artwork selection

**Standard** · [Editions and artwork](#editions-and-artwork) · Audit · *Gap* · [Example · Cover strip and artwork choice](design-system/gallery.png)

- **Owner** · Proposed `edition_strip` uses [editions](#editions-and-artwork) for counts, [covers](#cover-grids-and-lists) for artwork and [`cover_modal.html`](../../src/pullbox/ui/templates/components/cover_modal.html) for viewing.
- **Existing sites** · [Viewer](../../src/pullbox/ui/templates/components/cover_modal.html) · [Covers](../../src/pullbox/api/v1/covers.py)
- **Related tests** · [Variant artwork fallback](../../tests/integration/metadata_identity/test_variant_artwork.py#L97) · [Copy-specific covers](../../tests/e2e/test_file_variant.py#L112)
- **Migration and check** · Replace expanding galleries. Test keyboard navigation, one-row reflow and unchanged file identity after artwork selection.

[Back to families](#finding-the-owner) · [Back to contents](#pullbox-design-system)
