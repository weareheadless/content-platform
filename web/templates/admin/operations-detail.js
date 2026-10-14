(() => {
  const root = document.querySelector("[data-dev-slug]");
  if (!root) return;
  const slug = root.dataset.devSlug;
  const returnTo = root.dataset.returnTo || "/operations";
  const drafts = { mcp: null, webflow: null };
  const dirtyTargets = new Set();
  const dirtyJsonTargets = new Set();
  let imageReview = [];
  let imageReviewDirty = false;
  let imageReplacementTarget = null;
  let locationDirty = false;
  let sourceDocuments = [];
  let documentCategoryOptions = [];
  const documentChanges = new Map();
  let documentReviewDirty = false;
  let documentExtractionJob = null;
  let currentState = null;

  const $ = (selector) => document.querySelector(selector);

  function make(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = text;
    return element;
  }

  function clear(element) {
    while (element && element.firstChild) element.removeChild(element.firstChild);
  }

  function safeClass(value) {
    return String(value || "unknown").toLowerCase().replace(/[^a-z0-9_-]+/g, "-");
  }

  function label(value) {
    return String(value || "unknown").replace(/_/g, " ");
  }

  function shortTime(value) {
    if (!value) return "--";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }).format(date);
  }

  function longTime(value) {
    if (!value) return "--";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }).format(date);
  }

  function statusChip(value, fallback = "unknown") {
    const text = value || fallback;
    return make("span", `status-chip status-${safeClass(text)}`, label(text));
  }

  function showNotice(message, kind = "success") {
    const notice = $("#detail-notice");
    if (!notice) return;
    notice.textContent = message;
    notice.className = `notice ${kind}`;
    notice.hidden = !message;
  }

  async function request(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Accept": "application/json", ...(options.body ? { "Content-Type": "application/json" } : {}) },
      ...options,
    });
    let payload = {};
    try { payload = await response.json(); } catch (_) { /* empty error body */ }
    if (!response.ok) {
      const detail = payload.detail;
      const message = typeof detail === "string" ? detail : (detail && detail.error) || payload.message;
      throw new Error(message || `Request failed (${response.status})`);
    }
    return payload;
  }

  function normalizeDraft(payload) {
    const candidate = payload.draft || payload;
    const row = candidate && candidate.generated_payload && candidate.id != null
      ? candidate : null;
    const source = row || payload.draft || payload;
    return {
      row: row || null,
      generated: source.generated_payload || payload.generated_payload || {},
      effective: source.effective_payload || payload.effective_payload || {},
      overrides: source.overrides || payload.overrides || {},
      validation: source.validation || payload.validation || {},
      provenance: source.provenance || payload.provenance || {},
      fieldManifest: source.field_manifest || payload.field_manifest || (source.effective_payload || payload.effective_payload || {}).field_manifest || [],
    };
  }

  function renderState(state) {
    currentState = state;
    const city = state.city || "Location not set";
    $("#detail-subtitle").textContent = `${city} / ${slug}`;
    $("#detail-source-state").textContent = label(state.source_state);
    $("#detail-source-meta").textContent = state.source_last_success_at ? `last healthy ${shortTime(state.source_last_success_at)}` : "no healthy snapshot";
    $("#detail-mcp-state").textContent = label(state.mcp_state);
    $("#detail-mcp-meta").textContent = `${state.mcp_blocker_count || 0} blockers / revision ${state.mcp_draft_revision || "--"}`;
    $("#detail-webflow-state").textContent = label(state.webflow_state);
    $("#detail-webflow-meta").textContent = `${state.webflow_blocker_count || 0} blockers / revision ${state.webflow_draft_revision || "--"}`;
    $("#detail-images").textContent = `${state.usable_images_count || 0} usable`;
    $("#detail-images-meta").textContent = `${state.selected_images_count || 0} selected / ${state.discovered_images_count || 0} discovered`;
    $("#legacy-detail-link").href = `/dev/${encodeURIComponent(slug)}?return_to=${encodeURIComponent(returnTo)}`;
    renderPublicationAction(state.publication_action || {});
    // The MCP worker can finish after the draft panels have loaded. Re-evaluate
    // the per-target controls whenever the live projection changes so the
    // Webflow CTA does not remain stale while the top-level action is ready.
    updatePublishButtons();
  }

  function renderPublicationIssues(issues) {
    const container = $("#publication-action-issues");
    if (!container) return;
    clear(container);
    const entries = Array.isArray(issues) ? issues : [];
    if (!entries.length) {
      container.hidden = true;
      return;
    }
    entries.forEach((entry) => {
      const item = make("div", "validation-item");
      item.appendChild(make("b", "", "Blocked"));
      item.appendChild(make("span", "", entry.message || entry.code || "Review required"));
      container.appendChild(item);
    });
    container.hidden = false;
  }

  function renderPublicationAction(action) {
    const panel = $(".detail-publication-action");
    const button = $("#publish-listing");
    const fullButton = $("#full-republish-listing");
    const detail = $("#publication-action-detail");
    if (!panel || !button || !fullButton || !detail) return;
    renderPublicationIssues(action.issues);
    const state = action.state || "review_required";
    panel.classList.toggle("is-review", ["review_required", "auto_blocked"].includes(state));
    panel.classList.toggle("is-published", ["published", "auto_sync"].includes(state));
    button.textContent = action.label || "Review publication state";
    button.dataset.actionState = state;
    button.disabled = !["ready", "failed", "review_required", "auto_blocked"].includes(state)
      || Boolean(action.automatic && state === "failed");
    fullButton.disabled = !["ready", "failed", "published"].includes(state);
    fullButton.textContent = "Full republish";
    if (state === "publishing") {
      detail.textContent = action.stage
        ? `The durable publication job is running: ${label(action.stage)}.`
        : "The durable publication job is running. This page will update automatically.";
    } else if (state === "published") {
      detail.textContent = "The current reviewed MCP and Webflow snapshot has been published and remotely verified.";
    } else if (state === "auto_sync") {
      detail.textContent = "This listing is live. New source documents and extracted values update MCP and Webflow automatically.";
    } else if (state === "auto_blocked") {
      detail.textContent = "Automatic updates are paused until the blocker below is resolved. The current live listing remains unchanged.";
    } else if (state === "failed") {
      detail.textContent = action.automatic
        ? "The automatic update failed after its saved checkpoints. Retry it from the Jobs panel; no first-publish action is needed."
        : "The last publication attempt failed after its saved checkpoints. Retry will resume safely from the immutable snapshot.";
    } else if (state === "review_required") {
      detail.textContent = action.issue_count
        ? `${action.issue_count} issue${action.issue_count === 1 ? "" : "s"} must be reviewed before publication.`
        : "Review the readiness or Property Listing match before publication.";
    } else {
      detail.textContent = "The action will validate the saved MCP snapshot, stage the Property Listing, and publish only after remote verification.";
    }
  }

  function scrollToPublicationReview() {
    const section = currentState?.publication_action?.review_section;
    const target = section === "matches"
      ? $("#webflow-match-review") || $("#webflow-match-results")
      : section === "webflow"
        ? $("#webflow-draft-heading")
        : $("#detail-readiness");
    if (target) {
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.setAttribute("tabindex", "-1");
      target.focus({ preventScroll: true });
    }
    const issueCount = currentState?.publication_action?.issue_count || 0;
    showNotice(issueCount
      ? `Review ${issueCount} publication issue${issueCount === 1 ? "" : "s"} below before publishing.`
      : "Review the publication state below before publishing.", "info");
    if (section === "matches") loadWebflowMatch().catch((error) => showNotice(error.message, "error"));
  }

  function renderReadiness(validation) {
    const container = $("#detail-readiness");
    clear(container);
    const checks = validation?.checks || {};
    const checkLabels = {
      city: "City", location: "Map location", region: "Region", price: "Price and currency",
      description: "Description", images: "Marketing images", source: "Current source",
    };
    const blockers = validation?.blockers || [];
    const warnings = validation?.warnings || [];
    Object.entries(checkLabels).forEach(([key, name]) => {
      const good = checks[key] === true;
      const item = make("div", `readiness-item ${good ? "is-good" : ""}`.trim());
      item.appendChild(make("span", "check-icon", good ? "✓" : "!"));
      const text = make("div");
      text.appendChild(make("strong", "", name));
      const blocker = blockers.find((entry) => entry.code === `${key}_required`)
        || blockers.find((entry) => entry.field && entry.field.toLowerCase().includes(key));
      text.appendChild(make("small", "", good ? "Passes the current gate" : (blocker?.message || "Needs operator review")));
      item.appendChild(text);
      container.appendChild(item);
    });
    warnings.slice(0, 4).forEach((entry) => {
      const item = make("div", "readiness-item is-warning");
      item.appendChild(make("span", "check-icon", "~"));
      const text = make("div");
      text.appendChild(make("strong", "", entry.code || "Review"));
      text.appendChild(make("small", "", entry.message || "Additional review required"));
      item.appendChild(text);
      container.appendChild(item);
    });
    if (!container.children.length) container.appendChild(make("p", "ops-empty", "No readiness checks returned."));
  }

  function documentCategoryLabel(value) {
    const option = documentCategoryOptions.find((entry) => entry.value === value);
    return option?.label || label(value);
  }

  function formatBytes(value) {
    const bytes = Number(value);
    if (!Number.isFinite(bytes) || bytes <= 0) return null;
    if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function updateDocumentSaveButton() {
    const button = $("#document-save");
    if (!button) return;
    button.disabled = !documentChanges.size;
  }

  function extractionStatusLabel(value) {
    return {
      complete: "Stored result",
      not_run: "Eligible / not run",
      not_applicable: "Not applicable",
      unavailable: "No local source",
    }[value] || label(value || "unknown");
  }

  function updateDocumentExtractionControls() {
    const button = $("#document-extract");
    const status = $("#document-extraction-status");
    const active = documentExtractionJob && ["queued", "running"].includes(documentExtractionJob.status);
    if (button) {
      button.disabled = active || !sourceDocuments.length;
      button.textContent = active ? "Extraction running..." : "Force extraction";
    }
    if (!status) return;
    if (!documentExtractionJob) {
      status.textContent = "Extraction idle";
      status.className = "ops-count";
      return;
    }
    const jobId = documentExtractionJob.id ? ` #${documentExtractionJob.id}` : "";
    status.textContent = `${label(documentExtractionJob.status)}${jobId}${documentExtractionJob.stage ? ` / ${label(documentExtractionJob.stage)}` : ""}`;
    status.className = `ops-count extraction-job-status status-${safeClass(documentExtractionJob.status)}`;
  }

  function markDocumentsDirty() {
    documentReviewDirty = documentChanges.size > 0;
    if (documentReviewDirty) dirtyTargets.add("documents");
    else dirtyTargets.delete("documents");
    updateDocumentSaveButton();
    updatePublishButtons();
  }

  function renderDocumentReview(payload) {
    sourceDocuments = payload.documents || [];
    documentCategoryOptions = payload.category_options || [];
    documentExtractionJob = payload.extraction_job || null;
    const container = $("#document-review");
    clear(container);
    const counts = payload.counts || {};
    const count = $("#document-review-count");
    if (count) {
      const total = counts.documents ?? sourceDocuments.length;
      const pending = counts.needs_extraction ? ` / ${counts.needs_extraction} eligible pending` : "";
      count.textContent = `${total} document${total === 1 ? "" : "s"}${counts.manual_overrides ? ` / ${counts.manual_overrides} manual` : ""}${pending}`;
    }
    if (!sourceDocuments.length) {
      container.appendChild(make("p", "ops-empty", "No source documents returned."));
      updateDocumentExtractionControls();
      updateDocumentSaveButton();
      return;
    }

    sourceDocuments.forEach((doc) => {
      const id = doc.drive_file_id;
      const pendingType = documentChanges.get(id);
      const item = make("article", `document-review-item ${doc.effective_type !== doc.doc_type ? "is-suggested" : ""}`.trim());

      const source = make("div", "document-source");
      const title = make("div", "document-title");
      if (doc.file_url) {
        const link = make("a", "document-name", doc.drive_name || id);
        link.href = doc.file_url;
        link.target = "_blank";
        link.rel = "noopener";
        title.appendChild(link);
      } else title.appendChild(make("strong", "document-name", doc.drive_name || id));
      const sourceState = doc.doc_type_override ? "Manual override" : doc.category_source === "detected" ? "Detected from source" : "Catalog category";
      title.appendChild(statusChip(sourceState, "Catalog"));
      source.appendChild(title);
       const meta = [doc.drive_path || "Root", doc.mime_type, formatBytes(doc.size_bytes), doc.modified_time ? shortTime(doc.modified_time) : null].filter(Boolean);
       source.appendChild(make("small", "document-meta", meta.join(" / ")));
       const extraction = make("small", "document-extraction");
       extraction.appendChild(statusChip(doc.extraction_status, "unknown"));
       extraction.appendChild(document.createTextNode(` ${extractionStatusLabel(doc.extraction_status)}`));
       source.appendChild(extraction);
       const signals = [];
       if (doc.has_extraction) {
         signals.push(`extracted as ${documentCategoryLabel(doc.extraction_type)}`);
         if (doc.extracted_fields?.length) signals.push(`fields: ${doc.extracted_fields.map(label).join(", ")}`);
         else signals.push("stored result has no populated fields");
       }
       if (doc.signals?.has_price_range) signals.push("price evidence");
       if (doc.signals?.has_financing_plan) signals.push("financing evidence");
       if (!doc.has_text && doc.has_local_file) signals.push("file only");
       source.appendChild(make("small", "document-signals", signals.length ? signals.join(" / ") : doc.extraction_status === "not_run" ? "Eligible extraction has not run" : "No extraction signals"));
       if (doc.effective_type !== doc.doc_type && !doc.doc_type_override) {
         source.appendChild(make("small", "document-suggestion", `Automatic suggestion: ${documentCategoryLabel(doc.effective_type)}`));
       }
       const visibility = make("label", "document-visibility");
       const visibilityToggle = document.createElement("input");
       visibilityToggle.type = "checkbox";
       visibilityToggle.checked = doc.publicly_shareable !== false;
       visibilityToggle.setAttribute("aria-label", `Share ${doc.drive_name || id} in public listing data`);
       visibilityToggle.addEventListener("change", async () => {
         const nextVisibility = visibilityToggle.checked;
         if (nextVisibility && !window.confirm(`Make ${doc.drive_name || id} available in public catalog/listing data?`)) {
           visibilityToggle.checked = false;
           return;
         }
         visibilityToggle.disabled = true;
         try {
           await request(`/api/ops/developments/${encodeURIComponent(slug)}/documents/${encodeURIComponent(id)}/visibility`, {
             method: "PATCH",
             body: JSON.stringify({ publicly_shareable: nextVisibility, actor: "local-admin" }),
           });
           doc.publicly_shareable = nextVisibility;
           showNotice(nextVisibility
             ? "Source file is included in public catalog/listing data."
             : "Source file is hidden from public catalog/listing data; public projections now omit it.");
           await Promise.allSettled([loadDocuments(), loadState(), loadDraft("mcp")]);
         } catch (error) {
           visibilityToggle.checked = !nextVisibility;
           showNotice(error.message, "error");
         } finally {
           visibilityToggle.disabled = false;
         }
       });
       visibility.appendChild(visibilityToggle);
       visibility.appendChild(document.createTextNode(" Share in public listing data"));
       source.appendChild(visibility);
       item.appendChild(source);

      const category = make("div", "document-category");
      const categoryLabel = make("label", "document-category-label", "Catalog category");
      const select = make("select", "document-category-select");
      select.setAttribute("aria-label", `Category for ${doc.drive_name || id}`);
      documentCategoryOptions.forEach((option) => {
        const optionElement = make("option", "", option.label);
        optionElement.value = option.value;
        optionElement.selected = (pendingType || doc.doc_type) === option.value;
        select.appendChild(optionElement);
      });
      select.addEventListener("change", (event) => {
        if (event.target.value === doc.doc_type) documentChanges.delete(id);
        else documentChanges.set(id, event.target.value);
        markDocumentsDirty();
        showNotice(documentChanges.size ? "Document category changes are unsaved." : "Document category changes reverted.", "info");
      });
      categoryLabel.appendChild(select);
      category.appendChild(categoryLabel);
      category.appendChild(make("small", "document-current", `Current: ${documentCategoryLabel(doc.doc_type)}`));
      item.appendChild(category);
      container.appendChild(item);
     });
    updateDocumentExtractionControls();
    updateDocumentSaveButton();
  }

  function renderDocumentError(error) {
    sourceDocuments = [];
    documentExtractionJob = null;
    const container = $("#document-review");
    clear(container);
    const count = $("#document-review-count");
    if (count) count.textContent = "Unavailable";
    const message = make("p", "document-load-error", `Could not load source documents: ${error.message}`);
    container.appendChild(message);
    const retry = make("button", "button secondary small-button", "Retry loading documents");
    retry.type = "button";
    retry.addEventListener("click", async () => {
      retry.disabled = true;
      retry.textContent = "Loading...";
      await loadDocuments();
    });
    container.appendChild(retry);
    updateDocumentExtractionControls();
  }

  function renderValidation(target, validation) {
    const container = $(`#${target}-validation`);
    clear(container);
    const blockers = validation?.blockers || [];
    const warnings = validation?.warnings || [];
    [...blockers.map((entry) => ({ ...entry, warning: false })), ...warnings.map((entry) => ({ ...entry, warning: true }))].slice(0, 8).forEach((entry) => {
      const item = make("div", `validation-item ${entry.warning ? "is-warning" : ""}`.trim());
      item.appendChild(make("b", "", entry.warning ? "Warning" : "Blocked"));
      item.appendChild(make("span", "", entry.message || entry.code || "Review required"));
      container.appendChild(item);
    });
    if (!blockers.length && !warnings.length) container.appendChild(make("div", "validation-item is-good", "Validation passes with no warnings."));
  }

  function renderFieldManifest(manifest, fields) {
    const container = $("#webflow-field-manifest");
    clear(container);
    if (!manifest?.length) {
      container.appendChild(make("p", "ops-empty", "No Property Listing field manifest returned."));
      return;
    }
    const head = make("div", "field-manifest-head");
    head.appendChild(make("strong", "", "Property Listing field manifest"));
    head.appendChild(make("small", "", "The publication boundary is explicit for every known field."));
    container.appendChild(head);
    const list = make("div", "field-manifest-list");
    manifest.forEach((entry) => {
      const row = make("div", "field-manifest-row");
      const name = make("div");
      name.appendChild(make("strong", "", entry.field_name || entry.logical_name || "Unknown field"));
      name.appendChild(make("small", "", entry.logical_name || ""));
      row.appendChild(name);
      row.appendChild(statusChip(entry.kind, "optional"));
      const present = fields && fields[entry.field_name] !== undefined && fields[entry.field_name] !== null && fields[entry.field_name] !== "";
      row.appendChild(make("small", present ? "field-present" : "field-empty", present ? "Proposed value" : (entry.kind === "preserved-historical" ? "Preserve remote value" : "Not generated")));
      list.appendChild(row);
    });
    container.appendChild(list);
  }

  function renderWebflowMatch(payload) {
    const summary = $("#webflow-match-summary");
    const results = $("#webflow-match-results");
    clear(summary);
    clear(results);
    const state = payload.match_state || payload.status || "unavailable";
    const stateLabels = {
      linked: "Linked",
      stale_link: "Stale link",
      ambiguous: "Ambiguous",
      candidate: "Candidate found",
      unmatched: "No candidate",
      disabled: "Unavailable",
      error: "Unavailable",
    };
    summary.appendChild(statusChip(stateLabels[state] || state, "Unavailable"));
    const details = payload.status === "ok"
      ? `${payload.property_items || 0} active Property Listings checked`
      : (payload.reason || "Property Listing discovery is unavailable.");
    summary.appendChild(make("span", "", details));

    if (payload.status !== "ok") {
      results.appendChild(make("p", "ops-empty", details));
      return;
    }
    if (payload.current) {
      const current = make("div", "match-current");
      current.appendChild(make("span", "match-label", "Current local link"));
      current.appendChild(make("strong", "", payload.current.name || payload.current.item_id));
      current.appendChild(make("small", "", [payload.current.location, payload.current.slug, payload.current.link_state].filter(Boolean).join(" / ") || "Remote item link recorded"));
      results.appendChild(current);
    }

    const candidates = payload.candidates || [];
    if (candidates.length) {
      results.appendChild(make("div", "match-section-label", payload.current ? "Other possible matches" : (state === "ambiguous" ? "Review these possible matches" : "Possible match")));
      candidates.forEach((candidate) => results.appendChild(renderMatchCandidate(candidate, false)));
    }
    const excluded = payload.excluded_candidates || [];
    if (excluded.length) {
      results.appendChild(make("div", "match-section-label", "Previously marked distinct"));
      excluded.forEach((candidate) => results.appendChild(renderMatchCandidate(candidate, true)));
    }
    if (!payload.current && !candidates.length && !excluded.length) {
      results.appendChild(make("p", "ops-empty", "No similar Property Listing was found. A new staged listing can be considered after MCP readiness review."));
    }
    if (!payload.current) {
      const stage = make("div", "webflow-stage-action");
      stage.appendChild(make("strong", "", "No reviewed Property Listing yet"));
      stage.appendChild(make("small", "", "Create the complete listing as a staged Webflow item. It will not publish automatically."));
      const button = make("button", "button secondary small-button", "Create staged listing");
      button.id = "webflow-stage";
      button.type = "button";
      button.addEventListener("click", stageWebflowListing);
      stage.appendChild(button);
      results.appendChild(stage);
    }
  }

  function renderMatchCandidate(candidate, excluded) {
    const item = make("article", `match-candidate ${excluded ? "is-excluded" : ""}`.trim());
    const head = make("div", "match-candidate-head");
    const identity = make("div");
    identity.appendChild(make("strong", "", candidate.name || candidate.item_id));
    identity.appendChild(make("small", "", [candidate.location, candidate.slug].filter(Boolean).join(" / ") || "Location needs confirmation"));
    head.appendChild(identity);
    const score = typeof candidate.score === "number" ? `${Math.round(candidate.score * 100)}% ${candidate.confidence || ""}` : label(candidate.confidence || "review");
    head.appendChild(statusChip(score, "review"));
    item.appendChild(head);
    item.appendChild(make("p", "match-reason", candidate.match_reason || "Name similarity requires review."));
    if (candidate.linked_to_dev_slug) {
      item.appendChild(make("small", "match-owner", `Currently linked to ${candidate.linked_to_dev_name || candidate.linked_to_dev_slug}`));
    }
    if (candidate.decision_reason) item.appendChild(make("small", "match-owner", candidate.decision_reason));
    const actions = make("div", "match-actions");
    if (excluded) {
      const restore = make("button", "button secondary small-button", "Restore for review");
      restore.type = "button";
      restore.addEventListener("click", () => decideWebflowCandidate(candidate, "restore"));
      actions.appendChild(restore);
    } else {
      const link = make("button", "button secondary small-button", candidate.linked_to_dev_slug ? "Take over" : "Link this listing");
      link.type = "button";
      link.addEventListener("click", () => linkWebflowCandidate(candidate, Boolean(candidate.linked_to_dev_slug)));
      actions.appendChild(link);
      const distinct = make("button", "button secondary small-button", "Mark distinct");
      distinct.type = "button";
      distinct.addEventListener("click", () => decideWebflowCandidate(candidate, "distinct"));
      actions.appendChild(distinct);
    }
    item.appendChild(actions);
    return item;
  }

  function displayValue(value) {
    if (value === null || value === undefined || value === "") return "Not set";
    if (typeof value === "string") return value;
    return JSON.stringify(value);
  }

  function safeImageUrl(value) {
    if (!value || typeof value !== "string") return null;
    if (value.startsWith("/")) return value;
    try {
      const parsed = new URL(value, window.location.origin);
      return ["http:", "https:"].includes(parsed.protocol) ? parsed.href : null;
    } catch (_) {
      return null;
    }
  }

  function normalizeImageOrder() {
    const selected = imageReview.filter((image) => image.selected);
    const unselected = imageReview.filter((image) => !image.selected);
    imageReview = [...selected, ...unselected];
    let primaryAssigned = false;
    imageReview.forEach((image) => {
      image.primary = Boolean(image.selected && !primaryAssigned);
      primaryAssigned = primaryAssigned || image.selected;
    });
  }

  function markImageReviewDirty() {
    const wasDirty = imageReviewDirty;
    imageReviewDirty = true;
    dirtyTargets.add("mcp");
    const save = $("#mcp-images-save");
    if (save) save.disabled = false;
    updatePublishButtons();
    if (!wasDirty) showNotice("Gallery changed but not saved. Click Save gallery.", "info");
  }

  function hasUnsavedPublishChanges(target) {
    return dirtyJsonTargets.has(target)
      || (target === "mcp" && imageReviewDirty)
      || (target === "webflow" && dirtyTargets.has("mcp"))
      || dirtyTargets.has("location")
      || documentReviewDirty;
  }

  function canPublishWebflowThroughListingWorkflow() {
    const validation = drafts.webflow?.validation || {};
    const actionState = currentState?.publication_action?.state;
    return validation.valid === true
      && validation.direct_publishable !== true
      && ["ready", "failed"].includes(actionState);
  }

  function updatePublishButtons() {
    ["mcp", "webflow"].forEach((target) => {
      const button = $(`#${target}-publish`);
      const draft = drafts[target];
      if (!button) return;
      const directPublishable = target !== "webflow"
        || draft?.validation?.direct_publishable === true;
      const listingWorkflow = target === "webflow"
        && canPublishWebflowThroughListingWorkflow();
      if (target === "webflow") {
        button.textContent = listingWorkflow ? "Publish listing" : "Publish Webflow";
        if (listingWorkflow) {
          button.title = "Create or resolve the Property Listing, then publish Webflow.";
        } else {
          button.removeAttribute("title");
        }
      }
      button.disabled = draft?.validation?.valid !== true
        || (!directPublishable && !listingWorkflow)
        || hasUnsavedPublishChanges(target);
    });
  }

  function commitImageReview(mutator) {
    if (dirtyJsonTargets.has("mcp")) {
      showNotice("Save MCP JSON overrides before changing the gallery.", "error");
      return;
    }
    mutator();
    imageReplacementTarget = null;
    normalizeImageOrder();
    markImageReviewDirty();
    renderImageReview();
  }

  function renderImageReview() {
    const container = $("#mcp-image-review");
    clear(container);
    if (!imageReview.length) {
      container.appendChild(make("p", "ops-empty", "No image candidates returned."));
      return;
    }
    const selectedCount = imageReview.filter((image) => image.selected).length;
    const selectedImages = imageReview.filter((image) => image.selected);
    const recommendedImages = imageReview
      .filter((image) => image.recommended && image.usable)
      .sort((left, right) => (left.recommendation_rank || 999) - (right.recommendation_rank || 999));
    if (currentState) {
      currentState.selected_images_count = selectedCount;
      $("#detail-images").textContent = `${currentState.usable_images_count || 0} usable`;
      $("#detail-images-meta").textContent = `${selectedCount} selected / ${currentState.discovered_images_count || imageReview.length} discovered`;
    }
    if (drafts.mcp?.effective) {
      renderMcpPreview({
        ...drafts.mcp.effective,
        gallery: imageReview.filter((image) => image.selected).map((image) => ({
          id: image.id, name: image.name, url: image.url,
          caption: image.caption || "", category: image.category,
        })),
      });
    }
    const head = make("div", "image-review-summary");
    head.appendChild(make("span", "", `${selectedCount} selected / ${imageReview.filter((image) => image.usable).length} usable / ${imageReview.length} discovered`));
    head.appendChild(make("small", "", selectedCount >= 8
      ? "Gallery full. Use Include to swap an included image. The first selected image is primary."
      : "Suggested order uses vision captions and scene diversity; use arrows to set the primary photo."));
    if (recommendedImages.length) {
      const useSuggested = make("button", "button secondary small-button", "Use suggested gallery");
      useSuggested.type = "button";
      const selectedIds = selectedImages.map((image) => image.id).join("|");
      const recommendedIds = recommendedImages.map((image) => image.id).join("|");
      useSuggested.disabled = selectedIds === recommendedIds;
      useSuggested.title = "Replace the current selection with the vision-caption-ranked, scene-diverse recommendation.";
      useSuggested.addEventListener("click", () => commitImageReview(() => {
        const suggestedIds = new Set(recommendedImages.map((image) => image.id));
        imageReview.forEach((image) => { image.selected = suggestedIds.has(image.id); });
        imageReview = [
          ...recommendedImages,
          ...imageReview.filter((image) => !suggestedIds.has(image.id)),
        ];
      }));
      head.appendChild(useSuggested);
    }
    container.appendChild(head);
    imageReview.forEach((image) => {
      const item = make("article", `image-review-item ${image.selected ? "is-selected" : image.usable ? "is-available" : "is-rejected"}`.trim());
      item.dataset.imageId = image.id;
      const thumb = make("div", "image-review-thumb");
      const src = safeImageUrl(image.url);
      if (src) {
        const preview = make("img");
        preview.src = src;
        preview.alt = image.caption || image.name || "Source image";
        preview.loading = "lazy";
        thumb.appendChild(preview);
      } else thumb.appendChild(make("span", "preview-image-missing", "No preview"));
      item.appendChild(thumb);

      const body = make("div", "image-review-body");
      const title = make("div", "image-review-title");
      title.appendChild(make("strong", "", image.name || image.id));
      if (image.primary) title.appendChild(make("span", "primary-label", "Primary"));
      if (image.recommended) {
        const badge = make("span", "recommendation-label", `Suggested ${image.recommendation_rank || ""}`.trim());
        badge.title = image.recommendation_reason || "Ranked by vision-caption scene diversity.";
        title.appendChild(badge);
      }
      if (!image.usable) title.appendChild(make("span", "rejection-label", "Rejected"));
      body.appendChild(title);
      if (image.rejection_reason) body.appendChild(make("small", "image-rejection", image.rejection_reason));
      else if (image.recommended && image.recommendation_reason) {
        body.appendChild(make("small", "image-recommendation", image.recommendation_reason));
      }
      const captionLabel = make("label", "image-caption");
      captionLabel.appendChild(make("span", "", "Public caption"));
      const caption = make("input");
      caption.type = "text";
      caption.value = image.caption || "";
      caption.maxLength = 240;
      caption.disabled = !image.usable;
      caption.setAttribute("aria-label", `Caption for ${image.name || image.id}`);
      caption.addEventListener("input", (event) => {
        image.caption = event.target.value;
        markImageReviewDirty();
      });
      captionLabel.appendChild(caption);
      body.appendChild(captionLabel);
      if (!image.selected && image.usable && imageReplacementTarget === image && selectedImages.length) {
        const replacement = make("div", "image-replacement");
        const replacementLabel = make("label", "");
        replacementLabel.appendChild(make("span", "", "Replace included image"));
        const select = make("select");
        select.setAttribute("aria-label", `Included image to replace with ${image.name || image.id}`);
        selectedImages.forEach((selectedImage) => {
          const option = make("option", "", selectedImage.name || selectedImage.id);
          option.value = selectedImage.id;
          select.appendChild(option);
        });
        replacementLabel.appendChild(select);
        replacement.appendChild(replacementLabel);
        const replacementActions = make("div", "image-replacement-actions");
        const replace = make("button", "button secondary small-button", "Replace selected");
        replace.type = "button";
        replace.addEventListener("click", () => {
          const selectedImage = selectedImages.find((candidate) => candidate.id === select.value);
          if (!selectedImage) return;
          commitImageReview(() => {
            const selectedIndex = imageReview.indexOf(selectedImage);
            const incomingIndex = imageReview.indexOf(image);
            selectedImage.selected = false;
            image.selected = true;
            [imageReview[selectedIndex], imageReview[incomingIndex]] = [
              imageReview[incomingIndex], imageReview[selectedIndex],
            ];
          });
        });
        replacementActions.appendChild(replace);
        const cancel = make("button", "button secondary small-button", "Cancel");
        cancel.type = "button";
        cancel.addEventListener("click", () => {
          imageReplacementTarget = null;
          renderImageReview();
        });
        replacementActions.appendChild(cancel);
        replacement.appendChild(replacementActions);
        body.appendChild(replacement);
      }
      item.appendChild(body);

      const controls = make("div", "image-review-controls");
      const toggle = make("button", "button secondary small-button", !image.usable
        ? "Rejected" : image.selected ? "Exclude" : "Include");
      toggle.type = "button";
      toggle.disabled = !image.usable && !image.selected;
      if (!image.usable) toggle.title = image.rejection_reason || "This image is not eligible for the marketing gallery.";
      toggle.addEventListener("click", () => {
        if (!image.selected && selectedCount >= 8) {
          imageReplacementTarget = image;
          renderImageReview();
          showNotice(`Choose an included image to replace with ${image.name || "this image"}.`, "info");
          return;
        }
        commitImageReview(() => { image.selected = !image.selected; });
      });
      controls.appendChild(toggle);
      const up = make("button", "button secondary small-button", "Up");
      up.type = "button";
      up.disabled = !image.selected || image.primary;
      up.addEventListener("click", () => commitImageReview(() => {
        const selected = imageReview.filter((candidate) => candidate.selected);
        const index = selected.indexOf(image);
        [selected[index - 1], selected[index]] = [selected[index], selected[index - 1]];
        imageReview = [...selected, ...imageReview.filter((candidate) => !candidate.selected)];
      }));
      controls.appendChild(up);
      const down = make("button", "button secondary small-button", "Down");
      down.type = "button";
      down.disabled = !image.selected || selectedImages.indexOf(image) === selectedImages.length - 1;
      down.addEventListener("click", () => commitImageReview(() => {
        const selected = imageReview.filter((candidate) => candidate.selected);
        const index = selected.indexOf(image);
        [selected[index], selected[index + 1]] = [selected[index + 1], selected[index]];
        imageReview = [...selected, ...imageReview.filter((candidate) => !candidate.selected)];
      }));
      controls.appendChild(down);
      const primary = make("button", "button secondary small-button", "Make primary");
      primary.type = "button";
      primary.disabled = !image.selected || image.primary;
      primary.addEventListener("click", () => commitImageReview(() => {
        const selected = imageReview.filter((candidate) => candidate.selected && candidate !== image);
        imageReview = [image, ...selected, ...imageReview.filter((candidate) => !candidate.selected)];
      }));
      controls.appendChild(primary);
      item.appendChild(controls);
      container.appendChild(item);
    });
  }

  function renderMcpPreview(payload) {
    const container = $("#mcp-public-preview");
    clear(container);
    const development = payload.development || {};
    const structured = payload.structured || {};
    const head = make("div", "public-preview-head");
    const identity = make("div");
    identity.appendChild(make("h3", "", development.name || slug));
    identity.appendChild(make("p", "preview-location", [development.location, development.zone].filter(Boolean).join(" / ") || "Location not set"));
    head.appendChild(identity);
    head.appendChild(make("strong", "preview-price", displayValue(structured.price_range || development.price_range)));
    container.appendChild(head);
    const description = structured.description || development.summary;
    if (description) container.appendChild(make("p", "public-preview-copy", description));
    const gallery = payload.gallery || [];
    if (gallery.length) {
      const galleryElement = make("div", "preview-gallery");
      gallery.slice(0, 5).forEach((image) => {
        const figure = make("figure");
        const src = safeImageUrl(image.url);
        if (src) {
          const imageElement = make("img");
          imageElement.src = src;
          imageElement.alt = image.caption || image.name || "Development image";
          imageElement.loading = "lazy";
          figure.appendChild(imageElement);
        } else figure.appendChild(make("div", "preview-image-missing", "No preview"));
        figure.appendChild(make("figcaption", "", image.caption || image.name || "Selected image"));
        galleryElement.appendChild(figure);
      });
      container.appendChild(galleryElement);
    } else container.appendChild(make("p", "ops-empty", "No selected marketing images."));
  }

  function plainText(value) {
    if (typeof value !== "string") return displayValue(value);
    const parsed = new DOMParser().parseFromString(value, "text/html");
    return parsed.body.textContent.trim() || "Not set";
  }

  function renderWebflowPreview(payload) {
    const container = $("#webflow-rendered-preview");
    clear(container);
    const fields = payload.fields || {};
    const fieldKeys = Object.keys(fields);
    if (!fieldKeys.length) {
      container.appendChild(make("p", "ops-empty", "No Webflow fields generated."));
      return;
    }
    const list = make("dl", "preview-fields");
    fieldKeys.slice(0, 12).forEach((key) => {
      const row = make("div", "preview-field");
      row.appendChild(make("dt", "", key));
      const value = fields[key];
      row.appendChild(make("dd", "", /html|introduction|neighborhood|thesis|related/i.test(key) ? plainText(value) : displayValue(value)));
      list.appendChild(row);
    });
    container.appendChild(list);
  }

  function renderDraft(target, normalized) {
    drafts[target] = normalized;
    const row = normalized.row;
    const validation = normalized.validation || {};
    const status = row
      ? (row.status === "draft" && validation.valid ? "ready" : (row.status || (validation.valid ? "ready" : "draft")))
      : "preview";
    const awaitingLink = target === "webflow"
      && validation.valid === true
      && validation.direct_publishable === false;
    const statusElement = statusChip(status);
    statusElement.id = `${target}-draft-status`;
    $(`#${target}-draft-status`).replaceWith(statusElement);
    const revision = row?.revision || 0;
    const hash = row?.content_hash ? ` / ${row.content_hash.slice(0, 12)}` : "";
    $(`#${target}-draft-meta`).textContent = row
      ? `Revision ${revision}${hash} / ${label(status)}${target === "webflow" && normalized.effective.mcp_revision ? ` / MCP ${normalized.effective.mcp_revision}` : ""}`
      : validation.valid === true
        ? awaitingLink
          ? "Ready for listing publication. The pipeline will create the Property Listing link before Webflow publication."
          : "Ready to publish. Publish will save this preview as a revision first."
        : "Generated view only. Generate / refresh to create a saved revision.";
    $(`#${target}-overrides`).value = JSON.stringify(normalized.overrides || {}, null, 2);
    $(`#${target}-payload`).textContent = JSON.stringify(normalized.effective || {}, null, 2);
    renderValidation(target, validation);
    if (target === "mcp") renderMcpPreview(normalized.effective || {});
    if (target === "webflow") {
      renderWebflowPreview(normalized.effective || {});
      renderFieldManifest(normalized.fieldManifest, normalized.effective?.fields || {});
    }
    updatePublishButtons();
  }

  function renderTimeline(payload) {
    const events = payload.events || [];
    const jobs = payload.jobs || [];
    const container = $("#detail-timeline");
    clear(container);
    const timeline = [
      ...events.map((event) => ({ when: event.occurred_at, title: event.summary || label(event.event_type), detail: `${event.source || "system"}${event.event_type ? ` / ${label(event.event_type)}` : ""}`, state: event.severity || "info" })),
      ...jobs.map((job) => ({ when: job.updated_at || job.created_at, title: `${label(job.job_type)} / ${label(job.status)}`, detail: `${job.stage ? `${label(job.stage)} / ` : ""}job #${job.id}`, state: job.status, job })),
    ].sort((left, right) => String(right.when || "").localeCompare(String(left.when || ""))).slice(0, 40);
    $("#timeline-count").textContent = `${timeline.length} event${timeline.length === 1 ? "" : "s"}`;
    if (!timeline.length) {
      container.appendChild(make("p", "ops-empty", "No events yet."));
      return;
    }
    timeline.forEach((entry) => {
      const item = make("article", "timeline-event");
      const time = make("time", "", shortTime(entry.when));
      time.title = longTime(entry.when);
      item.appendChild(time);
      const main = make("div");
      main.appendChild(make("strong", "", entry.title));
      main.appendChild(make("small", "", entry.detail));
      item.appendChild(main);
      if (entry.job?.status === "failed") {
        const retry = make("button", "button secondary small-button", "Retry");
        retry.type = "button";
        retry.addEventListener("click", () => retryJob(entry.job.id));
        item.appendChild(retry);
      } else item.appendChild(statusChip(entry.state));
      container.appendChild(item);
    });
  }

  async function loadState() {
    const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/state`);
    renderState(payload.state || {});
    $("#detail-connection").textContent = "Live projection";
    $("#detail-as-of").textContent = `Snapshot ${shortTime(payload.as_of)}`;
    $("#detail-live-dot").className = "live-dot";
  }

  async function loadTimeline() {
    const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/timeline`);
    renderTimeline(payload);
  }

  async function loadDraft(target) {
    const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/drafts/${target}`);
    const normalized = normalizeDraft(payload);
    renderDraft(target, normalized);
    if (target === "mcp") renderReadiness(normalized.validation);
  }

  async function loadImages() {
    const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/images`);
    imageReview = payload.images || [];
    imageReplacementTarget = null;
    imageReviewDirty = false;
    const save = $("#mcp-images-save");
    if (save) save.disabled = true;
    normalizeImageOrder();
    renderImageReview();
  }

  async function loadDocuments() {
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/documents`);
      renderDocumentReview(payload);
    } catch (error) {
      renderDocumentError(error);
    }
  }

  async function forceDocumentExtraction() {
    if (!sourceDocuments.length) return;
    if (documentReviewDirty) {
      showNotice("Save document category changes before forcing extraction.", "error");
      return;
    }
    const button = $("#document-extract");
    if (button) {
      button.disabled = true;
      button.textContent = "Queueing...";
    }
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/documents/extract`, {
        method: "POST",
        body: JSON.stringify({ actor: "local-admin" }),
      });
      documentExtractionJob = payload.job || null;
      updateDocumentExtractionControls();
      const jobId = payload.job?.id ? ` as job #${payload.job.id}` : "";
      showNotice(payload.status === "already_active" ? `Extraction is already running${jobId}.` : `Forced extraction queued${jobId}.`);
      await Promise.allSettled([loadState(), loadTimeline(), loadDocuments()]);
    } catch (error) {
      showNotice(error.message, "error");
      updateDocumentExtractionControls();
    }
  }

  function validLocation(latitude, longitude) {
    return Number.isFinite(latitude) && Number.isFinite(longitude)
      && latitude >= -90 && latitude <= 90
      && longitude >= -180 && longitude <= 180;
  }

  function updateLocationPreview(latitude, longitude) {
    const frame = $("#ops-google-map-preview");
    if (!frame) return;
    frame.src = `https://www.google.com/maps?q=${latitude},${longitude}&z=17&output=embed`;
    frame.hidden = false;
  }

  function updateLocationSaveButton() {
    const button = $("#ops-location-save");
    if (!button) return;
    button.disabled = !validLocation(
      Number($("#ops-location-latitude")?.value),
      Number($("#ops-location-longitude")?.value),
    );
  }

  function setLocationPoint(latitude, longitude, address = null) {
    latitude = Number(latitude);
    longitude = Number(longitude);
    if (!validLocation(latitude, longitude)) {
      showLocationStatus("That is not a valid latitude/longitude pair.", "error");
      return;
    }
    $("#ops-location-latitude").value = latitude.toFixed(7);
    $("#ops-location-longitude").value = longitude.toFixed(7);
    if (address !== null) $("#ops-location-address").value = address;
    updateLocationPreview(latitude, longitude);
    locationDirty = true;
    dirtyTargets.add("location");
    updateLocationSaveButton();
    showLocationStatus("Point selected. Confirm the map preview, then save the location.", "success");
  }

  function showLocationStatus(message, kind = "") {
    const status = $("#ops-location-status");
    if (!status) return;
    status.textContent = message;
    status.className = `map-status ${kind}`.trim();
  }

  function renderLocation(location) {
    const latitude = location?.latitude;
    const longitude = location?.longitude;
    const hasPoint = validLocation(Number(latitude), Number(longitude));
    $("#ops-location-latitude").value = hasPoint ? Number(latitude).toFixed(7) : "";
    $("#ops-location-longitude").value = hasPoint ? Number(longitude).toFixed(7) : "";
    $("#ops-location-address").value = location?.address || "";
    if (hasPoint) {
      updateLocationPreview(Number(latitude), Number(longitude));
      const link = $("#location-google-link");
      link.href = `https://www.google.com/maps/search/?api=1&query=${latitude},${longitude}`;
      link.hidden = false;
      showLocationStatus(`Confirmed ${location.address || "map point"}.`, "success");
    } else {
      $("#ops-google-map-preview").hidden = true;
      $("#location-google-link").hidden = true;
      showLocationStatus("No confirmed map point yet.");
    }
    $("#ops-location-saved").textContent = location?.updated_at
      ? `Last saved: ${longTime(location.updated_at)}` : "";
    updateLocationSaveButton();
  }

  function renderLocationResults(results) {
    const container = $("#ops-location-results");
    clear(container);
    (results || []).forEach((result) => {
      const button = make("button", "search-result");
      button.type = "button";
      button.appendChild(make("strong", "", result.name || result.address || "Unnamed place"));
      button.appendChild(make("small", "", result.address || ""));
      button.addEventListener("click", () => {
        setLocationPoint(result.latitude, result.longitude, result.address || result.name || "");
        clear(container);
      });
      container.appendChild(button);
    });
  }

  async function loadLocation() {
    const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/location`);
    if (!locationDirty) renderLocation(payload.location || {});
  }

  async function searchLocation(event) {
    event.preventDefault();
    const query = $("#ops-google-search")?.value.trim();
    if (!query) return;
    const results = $("#ops-location-results");
    results.textContent = "Searching Google...";
    showLocationStatus("Searching Google Maps...");
    try {
      const payload = await request(`/api/google-search?q=${encodeURIComponent(query)}`);
      clear(results);
      renderLocationResults(payload.results || []);
      if (!(payload.results || []).length) {
        results.appendChild(make("p", "muted", "No results found. Try a more specific query or paste a map URL."));
        showLocationStatus("No Google results found.", "error");
      } else showLocationStatus("Choose the correct Google result to place the point.");
    } catch (error) {
      clear(results);
      showLocationStatus(error.message, "error");
    }
  }

  async function parseLocationUrl(event) {
    event.preventDefault();
    const value = $("#ops-map-url")?.value.trim();
    if (!value) return;
    showLocationStatus("Reading Google Maps URL...");
    try {
      const payload = await request(`/api/parse-map-url?url=${encodeURIComponent(value)}`);
      setLocationPoint(payload.latitude, payload.longitude);
    } catch (error) {
      showLocationStatus(error.message, "error");
    }
  }

  async function saveLocation(event) {
    event.preventDefault();
    const latitude = Number($("#ops-location-latitude")?.value);
    const longitude = Number($("#ops-location-longitude")?.value);
    if (!validLocation(latitude, longitude)) {
      showLocationStatus("Choose or enter a valid map point before saving.", "error");
      return;
    }
    const button = $("#ops-location-save");
    button.disabled = true;
    button.textContent = "Saving...";
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/location`, {
        method: "PATCH",
        body: JSON.stringify({
          latitude, longitude,
          address: $("#ops-location-address")?.value.trim() || null,
          actor: "local-admin",
        }),
      });
      locationDirty = false;
      dirtyTargets.delete("location");
      renderLocation(payload.location || {});
      showNotice("Location saved. Refresh the drafts before publishing.");
      await Promise.allSettled([
        loadLocation(), loadState(), loadTimeline(), loadDraft("mcp"), loadDraft("webflow"),
      ]);
    } catch (error) {
      showLocationStatus(error.message, "error");
      showNotice(error.message, "error");
    } finally {
      button.textContent = "Save location";
      updateLocationSaveButton();
    }
  }

  async function loadWebflowMatch() {
    const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/webflow-match`);
    renderWebflowMatch(payload);
  }

  async function refresh() {
    try {
      await Promise.all([loadState(), loadTimeline(), loadLocation(), loadDraft("mcp"), loadDraft("webflow"), loadImages(), loadDocuments(), loadWebflowMatch()]);
    } catch (error) {
      $("#detail-connection").textContent = "Connection issue";
      $("#detail-live-dot").className = "live-dot is-error";
      showNotice(error.message, "error");
    }
  }

  function readOverrides(target) {
    try {
      const value = JSON.parse($(`#${target}-overrides`).value || "{}");
      if (!value || Array.isArray(value) || typeof value !== "object") throw new Error("Overrides must be a JSON object.");
      return value;
    } catch (error) {
      showNotice(`Invalid ${target} overrides: ${error.message}`, "error");
      return null;
    }
  }

  async function draftAction(target, action) {
    const current = drafts[target];
    const row = current?.row;
    let body = {};
    const button = target === "mcp" && action === "generate" ? $("#mcp-generate") : null;
    if (action === "generate" && (dirtyJsonTargets.has(target) || (target === "mcp" && imageReviewDirty))) {
      showNotice(`Save ${target === "mcp" ? "MCP" : "Webflow"} changes before regenerating the draft.`, "error");
      return;
    }
    if (action === "save") {
      if (target === "mcp" && imageReviewDirty) {
        showNotice("Save the gallery before saving MCP JSON overrides.", "error");
        return;
      }
      const overrides = readOverrides(target);
      if (!overrides) return;
      body = { revision: row?.revision || 0, overrides, actor: "local-admin" };
    } else if (row?.revision) body.revision = row.revision;
    if (button) {
      button.disabled = true;
      button.textContent = "Refreshing...";
    }
    try {
      const path = action === "save"
        ? `/api/ops/developments/${encodeURIComponent(slug)}/drafts/${target}`
        : `/api/ops/developments/${encodeURIComponent(slug)}/drafts/${target}/generate`;
      const payload = await request(path, {
        method: action === "save" ? "PATCH" : "POST",
        body: JSON.stringify(body),
      });
      renderDraft(target, normalizeDraft(payload.draft || payload));
      if (target === "mcp") renderReadiness(drafts.mcp.validation);
      dirtyTargets.delete(target);
      if (action === "save") dirtyJsonTargets.delete(target);
      if (action === "generate" && target === "mcp") {
        const revision = payload.draft?.revision || drafts.mcp?.row?.revision;
        showNotice(`MCP draft refreshed${revision ? ` as revision ${revision}` : ""}. No extraction job was created.`);
      } else showNotice(`${target === "mcp" ? "MCP" : "Webflow"} draft saved.`);
      if (target === "mcp") await loadImages();
      await Promise.allSettled([
        loadState(), loadTimeline(),
        ...(target === "mcp" ? [loadDraft("mcp"), loadDocuments()] : []),
      ]);
    } catch (error) {
      showNotice(error.message, "error");
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = "Refresh MCP draft";
      }
    }
  }

  async function saveGallery() {
    if (!imageReview.length) return;
    if (dirtyJsonTargets.has("mcp")) {
      showNotice("Save MCP JSON overrides before saving the gallery.", "error");
      return;
    }
    const revision = drafts.mcp?.row?.revision || 0;
    const button = $("#mcp-images-save");
    if (button) {
      button.disabled = true;
      button.textContent = "Saving...";
    }
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/drafts/mcp/gallery`, {
        method: "PATCH",
        body: JSON.stringify({
          revision,
          actor: "local-admin",
          images: imageReview.filter((image) => image.selected).map((image) => ({ id: image.id, caption: image.caption || "" })),
        }),
      });
      const normalized = normalizeDraft(payload.draft || payload);
      renderDraft("mcp", normalized);
      renderReadiness(normalized.validation);
      imageReviewDirty = false;
      dirtyTargets.delete("mcp");
      await loadImages();
      await loadState();
      showNotice("MCP gallery saved.");
    } catch (error) {
      showNotice(error.message, "error");
    } finally {
      if (button) {
        button.textContent = "Save gallery";
        button.disabled = !imageReviewDirty;
      }
    }
  }

  async function saveDocumentCategories() {
    if (!documentChanges.size) return;
    const button = $("#document-save");
    if (button) {
      button.disabled = true;
      button.textContent = "Saving...";
    }
    try {
      const changes = [...documentChanges.entries()].map(([drive_file_id, doc_type]) => ({
        drive_file_id, doc_type,
      }));
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/documents`, {
        method: "PATCH",
        body: JSON.stringify({ changes, actor: "local-admin" }),
      });
      documentChanges.clear();
      documentReviewDirty = false;
      dirtyTargets.delete("documents");
      renderDocumentReview(payload);
      showNotice("Document categories saved and the MCP draft refreshed. Review it before publishing.");
      await Promise.allSettled([
        loadState(), loadTimeline(), loadDraft("mcp"), loadDraft("webflow"), loadDocuments(),
      ]);
    } catch (error) {
      showNotice(error.message, "error");
      updateDocumentSaveButton();
    } finally {
      if (button) button.textContent = "Save category changes";
      updateDocumentSaveButton();
    }
  }

  async function linkWebflowCandidate(candidate, replaceExisting) {
    const action = replaceExisting ? "take over" : "link";
    if (!window.confirm(`Confirm ${action} of Property Listing "${candidate.name || candidate.item_id}"?`)) return;
    try {
      await request(`/api/ops/developments/${encodeURIComponent(slug)}/webflow-match/link`, {
        method: "POST",
        body: JSON.stringify({ item_id: candidate.item_id, replace_existing: replaceExisting, actor: "local-admin" }),
      });
      showNotice("Property Listing link saved for review.");
      await Promise.all([loadWebflowMatch(), loadState(), loadTimeline(), loadDraft("webflow")]);
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  async function stageWebflowListing() {
    const button = $("#webflow-stage");
    if (button) {
      button.disabled = true;
      button.textContent = "Queueing...";
    }
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/webflow-stage`, {
        method: "POST",
        body: JSON.stringify({ actor: "local-admin" }),
      });
      showNotice(`Staged Property Listing pipeline queued as job #${payload.job?.id || "?"}. It will not publish automatically.`);
      await Promise.allSettled([loadState(), loadTimeline()]);
    } catch (error) {
      showNotice(error.message, "error");
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = "Create staged listing";
      }
    }
  }

  async function publishListing() {
    const action = currentState?.publication_action || {};
    if (["review_required", "auto_blocked"].includes(action.state)) {
      scrollToPublicationReview();
      return;
    }
    if (action.automatic) return;
    if (!["ready", "failed"].includes(action.state)) return;
    if (dirtyTargets.size) {
      showNotice("Save all draft and location changes before publishing the listing.", "error");
      return;
    }
    const button = $("#publish-listing");
    button.disabled = true;
    button.textContent = "Queueing...";
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/publish-listing`, {
        method: "POST",
        body: JSON.stringify({
          confirmation: `publish-listing:${slug}`,
          actor: "local-admin",
        }),
      });
      showNotice(`Listing publication queued as job #${payload.job?.id || "?"}.`);
      await Promise.allSettled([loadState(), loadTimeline()]);
    } catch (error) {
      showNotice(error.message, "error");
      await loadState().catch(() => {});
    }
  }

  async function fullRepublishListing() {
    const action = currentState?.publication_action || {};
    if (!["ready", "failed", "published"].includes(action.state)) return;
    if (dirtyTargets.size) {
      showNotice("Save all draft and location changes before republishing the listing.", "error");
      return;
    }
    if (!window.confirm(
      "Full republish will regenerate all rich listing sections and republish the current MCP snapshot. Continue?",
    )) return;
    const button = $("#full-republish-listing");
    button.disabled = true;
    button.textContent = "Queueing...";
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/publish-listing`, {
        method: "POST",
        body: JSON.stringify({
          confirmation: `full-republish:${slug}`,
          full_republish: true,
          actor: "local-admin",
        }),
      });
      showNotice(`Full listing republish queued as job #${payload.job?.id || "?"}.`);
      await Promise.allSettled([loadState(), loadTimeline()]);
    } catch (error) {
      showNotice(error.message, "error");
      await loadState().catch(() => {});
    }
  }

  let wixPreview = null;

  function renderWixBlockers(blockers) {
    const target = $("#wix-sync-blockers");
    clear(target);
    (blockers || []).forEach((message) => target.appendChild(make("p", "validation-item is-blocked", message)));
  }

  async function loadWixPreview() {
    const button = $("#wix-preview");
    const syncButton = $("#wix-sync");
    if (button) { button.disabled = true; button.textContent = "Loading preview…"; }
    if (syncButton) syncButton.disabled = true;
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/wix-preview`);
      wixPreview = payload;
      $("#wix-sync-payload").textContent = JSON.stringify(payload.fields || {}, null, 2);
      const prior = payload.last_sync_status
        ? ` Previous attempt: ${payload.last_sync_status}${payload.last_sync_error ? ` — ${payload.last_sync_error}` : ""}.`
        : "";
      $("#wix-sync-meta").textContent = `${payload.field_count || 0} mapped fields; ${payload.media_images_available || 0} source images available.${payload.action === "update" ? ` Linked Wix item ${payload.linked_item_id}.` : " A Wix match will be resolved safely at sync time."}${prior}`;
      $("#wix-sync-state").textContent = payload.last_sync_status === "publish_blocked"
        ? "Wix publish blocked"
        : payload.can_sync ? `Ready to ${payload.action}` : "Blocked";
      renderWixBlockers(payload.blockers || []);
      if (syncButton) syncButton.disabled = !payload.can_sync;
      if (payload.can_sync) {
        showNotice("Wix payload preview loaded. Review it before queuing the separate Wix write.");
      } else {
        showNotice((payload.blockers || []).join("; ") || "Wix sync is not ready.", "error");
      }
    } catch (error) {
      wixPreview = null;
      $("#wix-sync-meta").textContent = error.message;
      renderWixBlockers([error.message]);
      showNotice(error.message, "error");
    } finally {
      if (button) { button.disabled = false; button.textContent = "Refresh Wix preview"; }
    }
  }

  async function queueWixSync() {
    if (!wixPreview || !wixPreview.can_sync) {
      showNotice("Load a ready Wix preview before syncing.", "error");
      return;
    }
    if (!window.confirm(`Queue ${wixPreview.action} for ${wixPreview.development_name} on Susie Macdonald Wix? This writes to Wix immediately when the job runs.`)) return;
    const button = $("#wix-sync");
    button.disabled = true;
    button.textContent = "Queueing…";
    try {
      const result = await request(`/api/ops/developments/${encodeURIComponent(slug)}/wix-sync`, {
        method: "POST",
        body: JSON.stringify({ confirmation: `sync-wix:${slug}`, actor: "local-admin" }),
      });
      showNotice(`Wix sync queued as job #${result.job?.id || "?"}.`);
      await Promise.allSettled([loadTimeline(), loadWixPreview()]);
    } catch (error) {
      showNotice(error.message, "error");
      button.disabled = false;
      button.textContent = "Sync to Wix";
    }
  }

  async function decideWebflowCandidate(candidate, decision) {
    const action = decision === "distinct" ? "mark this listing as distinct" : "restore this listing for review";
    if (!window.confirm(`Confirm: ${action}?`)) return;
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/webflow-match/decision`, {
        method: "POST",
        body: JSON.stringify({ item_id: candidate.item_id, decision, actor: "local-admin" }),
      });
      const resumed = payload.resumed_jobs || [];
      showNotice(
        decision === "distinct"
          ? resumed.length
            ? `Listing marked distinct. Publication resumed as job #${resumed[0].id}.`
            : payload.match_review_ready === true
              ? "Listing marked distinct. It can now be created as a new staged listing."
              : "Listing marked distinct. Any remaining matches still need review."
          : "Listing restored for review.",
      );
      await Promise.all([loadWebflowMatch(), loadState(), loadTimeline(), loadDraft("webflow")]);
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  async function publish(target) {
    let row = drafts[target]?.row;
    const name = target === "mcp" ? "MCP" : "Webflow";
    if (hasUnsavedPublishChanges(target)) {
      showNotice(`Save ${name} changes before publishing.`, "error");
      return;
    }
    if (target === "webflow"
        && drafts[target]?.validation?.direct_publishable !== true) {
      if (canPublishWebflowThroughListingWorkflow()) {
        // A Webflow draft without a reviewed Property Listing identity cannot
        // be sent to the direct endpoint. Use the explicit composite workflow
        // instead; it creates/resolves that identity before publishing Webflow.
        await publishListing();
        return;
      }
      showNotice("Webflow publication requires a reviewed Property Listing link. Use Publish listing to create it first.", "error");
      return;
    }
    if (!row) {
      if (drafts[target]?.validation?.valid !== true) {
        showNotice(`${name} is not ready to publish. Review the blockers below.`, "error");
        return;
      }
      if (!window.confirm(`Publish the current approved ${name} preview? This will save it as a revision first.`)) return;
      try {
        const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/drafts/${target}/generate`, {
          method: "POST",
          body: JSON.stringify({ actor: "local-admin" }),
        });
        const normalized = normalizeDraft(payload.draft || payload);
        renderDraft(target, normalized);
        if (target === "mcp") {
          renderReadiness(normalized.validation);
          await loadImages();
        }
        dirtyTargets.delete(target);
        await loadState();
        row = normalized.row;
      } catch (error) {
        showNotice(error.message, "error");
        return;
      }
    } else if (!window.confirm(`Publish this approved ${name} revision? This action writes the ${name} publication.`)) return;
    if (!row) return;
    const body = {
      draft_id: row.id, revision: row.revision, content_hash: row.content_hash,
      actor: "local-admin",
    };
    if (target === "webflow") body.confirmation = true;
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/drafts/${target}/publish`, {
        method: "POST", body: JSON.stringify(body),
      });
      showNotice(`${name} publication queued as job #${payload.job?.id || "?"}.`);
      await Promise.allSettled([loadState(), loadTimeline(), loadDraft(target)]);
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  async function loadDiff() {
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/drafts/webflow/diff`);
      const details = $("#webflow-diff-details");
      const diff = payload.diff || {};
      $("#webflow-diff").textContent = JSON.stringify(diff, null, 2);
      details.hidden = false;
      details.open = true;
      showNotice(`${Object.keys(diff).length} Webflow field${Object.keys(diff).length === 1 ? "" : "s"} differ from the remote listing.`);
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  async function retryJob(jobId) {
    try {
      await request(`/api/ops/jobs/${jobId}/retry`, { method: "POST" });
      showNotice(`Job #${jobId} queued for retry.`);
      await loadTimeline();
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  $("#mcp-generate")?.addEventListener("click", () => draftAction("mcp", "generate"));
  $("#mcp-save")?.addEventListener("click", () => draftAction("mcp", "save"));
  $("#mcp-images-save")?.addEventListener("click", saveGallery);
  $("#document-extract")?.addEventListener("click", forceDocumentExtraction);
  $("#document-save")?.addEventListener("click", saveDocumentCategories);
  $("#mcp-publish")?.addEventListener("click", () => publish("mcp"));
  $("#webflow-generate")?.addEventListener("click", () => draftAction("webflow", "generate"));
  $("#webflow-save")?.addEventListener("click", () => draftAction("webflow", "save"));
  $("#webflow-publish")?.addEventListener("click", () => publish("webflow"));
  $("#webflow-diff-link")?.addEventListener("click", loadDiff);
  $("#webflow-discover")?.addEventListener("click", loadWebflowMatch);
  $("#webflow-stage")?.addEventListener("click", stageWebflowListing);
  $("#publish-listing")?.addEventListener("click", publishListing);
  $("#full-republish-listing")?.addEventListener("click", fullRepublishListing);
  $("#wix-preview")?.addEventListener("click", loadWixPreview);
  $("#wix-sync")?.addEventListener("click", queueWixSync);
  $("#ops-google-search-form")?.addEventListener("submit", searchLocation);
  $("#ops-map-url-form")?.addEventListener("submit", parseLocationUrl);
  $("#ops-location-form")?.addEventListener("submit", saveLocation);
  ["#ops-location-latitude", "#ops-location-longitude", "#ops-location-address"].forEach((selector) => {
    $(selector)?.addEventListener("input", () => {
      locationDirty = true;
      dirtyTargets.add("location");
      updateLocationSaveButton();
      updatePublishButtons();
    });
  });
  ["#mcp-overrides", "#webflow-overrides"].forEach((selector) => {
    $(selector)?.addEventListener("input", () => {
      const target = selector.includes("mcp") ? "mcp" : "webflow";
      dirtyTargets.add(target);
      dirtyJsonTargets.add(target);
      updatePublishButtons();
    });
  });
  window.addEventListener("beforeunload", (event) => {
    if (!dirtyTargets.size) return;
    event.preventDefault();
    event.returnValue = "";
  });

  refresh();
  window.setInterval(() => {
    if (document.hidden) return;
    const documentRefresh = documentExtractionJob ? loadDocuments() : Promise.resolve();
    Promise.allSettled([loadState(), loadTimeline(), documentRefresh]);
  }, 3000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });
})();
