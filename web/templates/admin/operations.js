(() => {
  const initialUrl = new URL(window.location.href);
  const initialPage = Number.parseInt(initialUrl.searchParams.get("page") || "1", 10);
  const state = {
    page: Number.isFinite(initialPage) && initialPage > 0 ? initialPage : 1,
    pageSize: 50,
    lastEventId: 0,
    events: [],
    hidden: false,
    statusFilter: initialUrl.searchParams.get("status") || "",
    quickRow: null,
    quickMatch: null,
  };

  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => [...document.querySelectorAll(selector)];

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
    return new Intl.DateTimeFormat(undefined, {
      month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
    }).format(date);
  }

  function longTime(value) {
    if (!value) return "--";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat(undefined, {
      year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
    }).format(date);
  }

  function statusChip(value, fallback = "unknown") {
    const text = value || fallback;
    return make("span", `status-chip status-${safeClass(text)}`, label(text));
  }

  function publicationAction(row) {
    const action = row.publication_action || {};
    if (action.state) return action;
    // Older projections did not persist this field. A ready MCP is still a
    // valid target for the composite action while the projection catches up.
    if (row.mcp_state === "ready" || row.mcp_state === "published") {
      return {
        state: "ready",
        label: row.mcp_state === "published" ? "Republish listing" : "Publish listing",
      };
    }
    return { state: "review_required", label: "Review state" };
  }

  function showNotice(message, kind = "success") {
    const notice = $("#ops-notice");
    if (!notice) return;
    notice.textContent = message;
    notice.className = `notice ${kind}`;
    notice.hidden = !message;
  }

  function setConnection(connected, asOf) {
    const dot = $("#ops-live-dot");
    const title = $("#ops-connection");
    const detail = $("#ops-as-of");
    if (dot) dot.className = `live-dot ${connected ? "" : "is-error"}`.trim();
    if (title) title.textContent = connected ? "Live projection" : "Connection issue";
    if (detail && asOf) detail.textContent = `Snapshot ${shortTime(asOf)}`;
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

  function currentFilters() {
    return {
      q: $("#ops-query")?.value.trim() || "",
      city: $("#ops-city")?.value.trim() || "",
      status: state.statusFilter,
      source_state: $("#ops-source-state")?.value || "",
      mcp_state: $("#ops-mcp-state")?.value || "",
      webflow_state: $("#ops-webflow-state")?.value || "",
      missing_field: $("#ops-missing-field")?.value || "",
      recent_change: $("#ops-recent-change")?.checked ? "true" : "false",
    };
  }

  function queueUrl() {
    const params = new URLSearchParams();
    const filters = currentFilters();
    Object.entries(filters).forEach(([key, value]) => {
      if (value && value !== "false") params.set(key, value);
    });
    if (state.page > 1) params.set("page", String(state.page));
    const query = params.toString();
    return `${window.location.pathname}${query ? `?${query}` : ""}`;
  }

  function detailUrl(slug) {
    const params = new URLSearchParams({ return_to: queueUrl() });
    return `/operations/${encodeURIComponent(slug)}?${params.toString()}`;
  }

  function detailSectionUrl(slug, section) {
    return `${detailUrl(slug)}${section || ""}`;
  }

  function syncUrl() {
    window.history.replaceState({}, "", queueUrl());
  }

  function restoreFiltersFromUrl() {
    const params = initialUrl.searchParams;
    $("#ops-query").value = params.get("q") || "";
    $("#ops-city").value = params.get("city") || "";
    $("#ops-source-state").value = params.get("source_state") || "";
    $("#ops-mcp-state").value = params.get("mcp_state") || "";
    $("#ops-webflow-state").value = params.get("webflow_state") || "";
    $("#ops-missing-field").value = params.get("missing_field") || "";
    $("#ops-recent-change").checked = ["true", "1"].includes(params.get("recent_change"));
  }

  function restoreNoticeFromUrl() {
    const error = initialUrl.searchParams.get("error");
    const notice = initialUrl.searchParams.get("notice");
    if (error) showNotice(error, "error");
    else if (notice) showNotice(notice);
  }

  function renderSummary(payload) {
    const counts = payload.counts || {};
    const sourceStates = payload.source_health?.states || {};
    const sourceAttention = sourceStates.unavailable || 0;
    setSystem("system-source", sourceAttention ? "attention" : (payload.source_health?.last_success ? "healthy" : "waiting"), sourceAttention ? `${sourceAttention} need review` : (payload.source_health?.last_success ? `last ${shortTime(payload.source_health.last_success)}` : "no successful scan"));
    const scanner = payload.scanner;
    setSystem("system-scanner", scanner?.status || "waiting", scanner?.stage ? label(scanner.stage) : (scanner?.updated_at ? `last ${shortTime(scanner.updated_at)}` : "no run yet"));
    const mcpStates = payload.mcp_states || {};
    setSystem("system-mcp", (mcpStates.blocked || 0) ? "attention" : ((mcpStates.ready || 0) + (mcpStates.published || 0) ? "ready" : "waiting"), (mcpStates.blocked || 0) ? `${mcpStates.blocked} blocked` : `${(mcpStates.ready || 0) + (mcpStates.published || 0)} ready or published`);
    setSystem("system-jobs", (counts.failed_jobs || 0) ? "attention" : ((counts.active_jobs || 0) ? "running" : "quiet"), `${counts.active_jobs || 0} active / ${counts.failed_jobs || 0} failed`);
    const webflowStates = payload.webflow_states || {};
    const webflowNeedsReview = (webflowStates.blocked || 0) + (webflowStates.absent || 0);
    setSystem("system-webflow", webflowNeedsReview ? "attention" : ((webflowStates.ready || 0) + (webflowStates.published || 0) ? "ready" : "waiting"), webflowNeedsReview ? `${webflowNeedsReview} need identity/readiness review` : `${(webflowStates.ready || 0) + (webflowStates.published || 0)} ready or published`);
    $("#metric-new-upstream").textContent = counts.new_upstream ?? 0;
    $("#metric-source-changes").textContent = counts.source_changes ?? 0;
    $("#metric-needs-mcp").textContent = counts.needs_mcp ?? 0;
    $("#metric-mcp-ready").textContent = counts.mcp_ready ?? 0;
    $("#metric-needs-webflow").textContent = counts.needs_webflow ?? 0;
    $("#metric-webflow-ready").textContent = counts.webflow_ready ?? 0;
    $("#metric-active-jobs").textContent = counts.active_jobs ?? 0;
    $("#metric-failed-jobs").textContent = `${counts.failed_jobs ?? 0} failed recently`;
    $("#metric-failed-count").textContent = counts.failed_jobs ?? 0;
    setConnection(true, payload.as_of);
  }

  function setSystem(id, status, detail) {
    const item = $(`#${id}`);
    if (!item) return;
    const dot = item.querySelector(".system-state-dot");
    const title = item.querySelector("strong");
    const copy = item.querySelector("em");
    if (dot) dot.className = `system-state-dot system-${safeClass(status)}`;
    if (title) title.textContent = label(status);
    if (copy) copy.textContent = detail || "--";
    item.classList.toggle("is-attention", ["attention", "failed", "unavailable"].includes(status));
    item.classList.toggle("is-ready", ["healthy", "ready", "succeeded"].includes(status));
  }

  function issueLabel(issue) {
    const labels = {
      city_required: "Set city",
      location_required: "Confirm map location",
      region_required: "Set region",
      price_required: "Add price",
      description_required: "Add description",
      images_required: "Review marketing images",
      mapping_required: "Verify source mapping",
      source_snapshot_required: "Review source snapshot",
      source_unavailable: "Restore source access",
      local_data_stale: "Refresh local data",
      review_required: "Resolve review blocker",
      webflow_configuration_required: "Review Webflow configuration",
      webflow_pipeline_blocked: "Review Webflow pipeline",
    };
    return labels[issue?.code] || "Review issue";
  }

  function issueTarget(issue) {
    const code = issue?.code || "";
    if (code === "location_required" || code === "city_required") return "#location";
    if (code === "price_required" || code === "description_required" || code === "images_required") return "#mcp-draft-heading";
    if (code.startsWith("webflow_")) return "#webflow-match-review";
    if (code === "mapping_required" || code.startsWith("source_") || code === "local_data_stale") return "#source-detail-heading";
    return "#detail-readiness";
  }

  function quickNextAction(row) {
    const slug = row.dev_slug || row.slug;
    const action = publicationAction(row);
    if (action.state === "ready" || action.state === "failed") {
      return { kind: "publish", label: action.label || "Publish listing", slug };
    }
    if (action.state === "review_required") {
      const issue = (action.issues || [])[0];
      return {
        kind: "link",
        label: issueLabel(issue),
        href: detailSectionUrl(slug, issueTarget(issue)),
      };
    }
    if (row.source_state !== "up_to_date") {
      return { kind: "link", label: "Review source", href: detailSectionUrl(slug, "#source-detail-heading") };
    }
    if (row.gmaps_lat == null || row.gmaps_lng == null) {
      return { kind: "link", label: "Confirm map location", href: detailSectionUrl(slug, "#location") };
    }
    if (row.mcp_state === "blocked") {
      return { kind: "link", label: "Review readiness", href: detailSectionUrl(slug, "#detail-readiness") };
    }
    if (["absent", "blocked"].includes(row.webflow_state)) {
      return { kind: "link", label: "Review Property Listing", href: detailSectionUrl(slug, "#webflow-match-review") };
    }
    return { kind: "link", label: "Open review", href: detailUrl(slug) };
  }

  function addQuickLink(parent, text, href, className = "button secondary") {
    const link = make("a", className, text);
    link.href = href;
    parent.appendChild(link);
    return link;
  }

  function renderQuickMatch(parent, row, match) {
    const section = make("section", "quick-action-section");
    section.appendChild(make("h3", "", "Property Listing identity"));
    if (!match || match.loading) {
      section.appendChild(make("p", "quick-loading", "Checking likely existing listings…"));
      parent.appendChild(section);
      return;
    }
    if (match.status !== "ok") {
      section.appendChild(make("p", "", match.reason || "Property Listings could not be checked right now."));
      addQuickLink(section, "Open identity review", detailSectionUrl(row.dev_slug || row.slug, "#webflow-match-review"));
      parent.appendChild(section);
      return;
    }

    const current = match.current;
    if (current) {
      section.appendChild(make("p", "", `Current listing: ${current.name || current.item_id}${current.location ? ` / ${current.location}` : ""}.`));
    }
    const candidates = match.candidates || [];
    if (!candidates.length) {
      section.appendChild(make("p", "", current ? "No other likely listing candidates were found." : "No likely existing listing was found; the detail view can create a staged listing when readiness allows."));
      addQuickLink(section, "Open identity review", detailSectionUrl(row.dev_slug || row.slug, "#webflow-match-review"));
      parent.appendChild(section);
      return;
    }

    section.appendChild(make("p", "", `${candidates.length} possible existing listing${candidates.length === 1 ? "" : "s"} found.`));
    const list = make("div", "quick-candidate-list");
    candidates.forEach((candidate) => {
      const card = make("article", "quick-candidate");
      card.appendChild(make("strong", "", candidate.name || candidate.item_id));
      const location = [candidate.location, candidate.developer].filter(Boolean).join(" / ");
      card.appendChild(make("small", "", `${location || "Location not available"} / ${candidate.match_reason || "candidate match"}`));
      if (candidate.linked_to_dev_name) {
        card.appendChild(make("small", "", `Currently linked to ${candidate.linked_to_dev_name}.`));
      }
      const actions = make("div", "quick-action-buttons");
      const takeover = Boolean(candidate.linked_to_dev_slug);
      const linkButton = make("button", "button secondary", takeover ? "Take over" : "Link this listing");
      linkButton.type = "button";
      linkButton.addEventListener("click", () => applyQuickMatch(row, candidate, takeover ? "takeover" : "link", linkButton));
      actions.appendChild(linkButton);
      const distinct = make("button", "button secondary", "Keep separate");
      distinct.type = "button";
      distinct.addEventListener("click", () => applyQuickMatch(row, candidate, "distinct", distinct));
      actions.appendChild(distinct);
      card.appendChild(actions);
      list.appendChild(card);
    });
    section.appendChild(list);
    parent.appendChild(section);
  }

  function renderQuickActions(row, match) {
    const body = $("#ops-quick-body");
    const subtitle = $("#ops-quick-subtitle");
    if (!body) return;
    clear(body);
    const slug = row.dev_slug || row.slug;
    const content = make("div", "quick-actions-content");
    const next = quickNextAction(row);
    subtitle.textContent = `${row.name || slug} / ${slug}`;

    const nextSection = make("section", "quick-action-section");
    nextSection.appendChild(make("h3", "", "Next safe action"));
    nextSection.appendChild(make("p", "", next.kind === "publish" ? "The reviewed publication preflight passed." : "Resolve the first blocker before attempting publication."));
    const nextButtons = make("div", "quick-action-buttons");
    if (next.kind === "publish") {
      const publish = make("button", "button sync-button", next.label);
      publish.type = "button";
      publish.addEventListener("click", () => publishListing(row, publish));
      nextButtons.appendChild(publish);
    } else {
      addQuickLink(nextButtons, next.label, next.href);
    }
    addQuickLink(nextButtons, "Open full review", detailUrl(slug));
    nextSection.appendChild(nextButtons);
    content.appendChild(nextSection);

    const states = make("section", "quick-action-section");
    states.appendChild(make("h3", "", "Current state"));
    const stateList = make("div", "quick-state-list");
    stateList.appendChild(statusChip(row.source_state, "source unknown"));
    stateList.appendChild(statusChip(`mcp ${row.mcp_state || "unknown"}`));
    stateList.appendChild(statusChip(`webflow ${row.webflow_state || "unknown"}`));
    states.appendChild(stateList);
    const action = publicationAction(row);
    if (action.issues?.length) {
      const issues = make("ul", "quick-action-issues");
      action.issues.slice(0, 6).forEach((issue) => issues.appendChild(make("li", "", issue.message || issueLabel(issue))));
      states.appendChild(issues);
    }
    content.appendChild(states);

    renderQuickMatch(content, row, match);
    const links = make("section", "quick-action-section");
    links.appendChild(make("h3", "", "Review surfaces"));
    const linkButtons = make("div", "quick-action-buttons");
    addQuickLink(linkButtons, "Map location", detailSectionUrl(slug, "#location"));
    addQuickLink(linkButtons, "Review documents", detailSectionUrl(slug, "#document-review-heading"));
    addQuickLink(linkButtons, "Open audit trail", detailSectionUrl(slug, "#timeline-heading"));
    links.appendChild(linkButtons);
    content.appendChild(links);
    body.appendChild(content);
  }

  async function applyQuickMatch(row, candidate, decision, button) {
    const slug = row.dev_slug || row.slug;
    const takeover = decision === "takeover";
    const prompt = takeover
      ? `Take over the Property Listing currently linked to ${candidate.linked_to_dev_name || candidate.linked_to_dev_slug}?`
      : decision === "distinct"
        ? "Keep this candidate separate and allow a new listing to be created?"
        : "Link this Property Listing to the development?";
    if (!window.confirm(prompt)) return;
    button.disabled = true;
    try {
      const path = decision === "distinct"
        ? `/api/ops/developments/${encodeURIComponent(slug)}/webflow-match/decision`
        : `/api/ops/developments/${encodeURIComponent(slug)}/webflow-match/link`;
      const body = decision === "distinct"
        ? { item_id: candidate.item_id, decision, actor: "local-admin" }
        : { item_id: candidate.item_id, replace_existing: takeover, actor: "local-admin" };
      await request(path, { method: "POST", body: JSON.stringify(body) });
      showNotice(decision === "distinct" ? "Candidate marked as separate." : "Property Listing link saved.");
      const latest = await request(`/api/ops/developments/${encodeURIComponent(slug)}/state`);
      state.quickRow = { ...state.quickRow, ...latest.state };
      state.quickMatch = await request(`/api/ops/developments/${encodeURIComponent(slug)}/webflow-match`);
      renderQuickActions(state.quickRow, state.quickMatch);
      await Promise.allSettled([loadDevelopments(), loadSummary(), loadJobs()]);
    } catch (error) {
      showNotice(error.message, "error");
      button.disabled = false;
    }
  }

  function closeQuickActions() {
    const dialog = $("#ops-quick-dialog");
    if (dialog?.open) dialog.close();
    state.quickRow = null;
    state.quickMatch = null;
  }

  function openQuickActions(row) {
    const dialog = $("#ops-quick-dialog");
    if (!dialog) return;
    state.quickRow = row;
    state.quickMatch = { loading: true };
    renderQuickActions(row, state.quickMatch);
    if (!dialog.open) dialog.showModal();
    const slug = row.dev_slug || row.slug;
    request(`/api/ops/developments/${encodeURIComponent(slug)}/webflow-match`)
      .then((match) => {
        if (state.quickRow !== row && state.quickRow?.dev_slug !== slug) return;
        state.quickMatch = match;
        renderQuickActions(state.quickRow, match);
      })
      .catch((error) => {
        state.quickMatch = { status: "error", reason: error.message };
        renderQuickActions(state.quickRow, state.quickMatch);
      });
  }

  function renderDevelopments(payload) {
    const body = $("#ops-development-rows");
    const rows = payload.rows || [];
    clear(body);
    if (!rows.length) {
      const cell = make("td", "ops-empty", "No developments match these filters.");
      cell.colSpan = 7;
      body.appendChild(make("tr")).appendChild(cell);
    } else {
      rows.forEach((row) => {
        const slug = row.dev_slug || row.slug;
        const tr = make("tr");

        const development = make("td", "development-cell");
        const link = make("a");
         link.href = detailUrl(slug);
        link.appendChild(make("strong", "", row.name || slug));
        const locationLabel = row.city || row.location || row.zone || "Location not set";
        const mapNote = row.gmaps_lat == null || row.gmaps_lng == null ? " / map location needed" : "";
        link.appendChild(make("small", "", `${locationLabel}${mapNote} / ${slug}`));
        development.appendChild(link);
        tr.appendChild(development);

        const source = make("td");
        source.appendChild(statusChip(row.source_state, "not_observed"));
        source.appendChild(make("small", "cell-meta", `${row.source_changes_count || 0} tracked change${row.source_changes_count === 1 ? "" : "s"}`));
        tr.appendChild(source);

        const local = make("td");
        local.appendChild(statusChip(row.data_state, "absent"));
        local.appendChild(make("small", "cell-meta", `${row.discovered_images_count || 0} discovered image${row.discovered_images_count === 1 ? "" : "s"}`));
        tr.appendChild(local);

        const mcp = make("td");
        mcp.appendChild(statusChip(row.mcp_state, "blocked"));
        mcp.appendChild(make("small", "cell-meta", `${row.mcp_blocker_count || 0} blocker${row.mcp_blocker_count === 1 ? "" : "s"}`));
        tr.appendChild(mcp);

        const webflow = make("td");
        const webflowLabel = row.webflow_state === "absent" ? "needs review" : row.webflow_state;
        webflow.appendChild(statusChip(webflowLabel, "needs review"));
        webflow.appendChild(make("small", "cell-meta", row.webflow_state === "absent" ? "discover remote identity" : `${row.webflow_blocker_count || 0} blocker${row.webflow_blocker_count === 1 ? "" : "s"}`));
        tr.appendChild(webflow);

        const change = make("td", "last-change", shortTime(row.last_significant_change_at));
        change.title = longTime(row.last_significant_change_at);
        tr.appendChild(change);

          const open = make("td", "open-cell action-cell");
          const quick = make("button", "button secondary small-button ops-quick-trigger", "Open quick actions");
          quick.type = "button";
          quick.addEventListener("click", () => openQuickActions(row));
          open.appendChild(quick);
          open.appendChild(make("small", "cell-meta action-next", `Next: ${quickNextAction(row).label}`));
          const openLink = make("a", "row-arrow", "→");
          openLink.href = detailUrl(slug);
         openLink.setAttribute("aria-label", `Open ${row.name || slug}`);
         open.appendChild(openLink);
         const action = publicationAction(row);
         if (["ready", "failed"].includes(action.state)) {
           const publish = make("button", "button secondary small-button", action.state === "failed" ? "Retry" : "Publish");
           publish.type = "button";
           publish.addEventListener("click", () => publishListing(row, publish));
           open.appendChild(publish);
         } else if (action.state === "review_required") {
           const review = make("a", "button secondary small-button", action.label || "Review required");
            review.href = detailUrl(slug);
           open.appendChild(review);
         } else if (["publishing", "published"].includes(action.state)) {
           open.appendChild(make("small", "cell-meta action-state", action.label || label(action.state)));
         }
        tr.appendChild(open);
        body.appendChild(tr);
      });
    }

    const total = Number(payload.total || 0);
    const first = total ? ((payload.page - 1) * payload.page_size) + 1 : 0;
    const last = Math.min(payload.page * payload.page_size, total);
    $("#ops-result-count").textContent = total ? `${first}-${last} of ${total}` : "0 results";
    $("#ops-page-label").textContent = `Page ${payload.page || 1}`;
    $("#ops-prev").disabled = (payload.page || 1) <= 1;
    $("#ops-next").disabled = last >= total;
  }

  function renderScanner(payload) {
    const run = payload.active || payload.latest;
    const status = run?.status || "not observed";
    const statusElement = statusChip(status);
    statusElement.id = "scanner-status";
    $("#scanner-status").replaceWith(statusElement);
    const detail = $("#scanner-detail");
    if (detail) {
      if (!run) detail.textContent = "No scanner run has been observed yet.";
      else if (payload.active) detail.textContent = `Run #${run.id} is ${label(run.status)}${run.stage ? `: ${label(run.stage)}` : ""}.`;
      else detail.textContent = `Last run #${run.id} ${label(run.status)}${run.stage ? ` at ${label(run.stage)}` : ""}.`;
    }
    $("#scanner-run-id").textContent = run?.id ? `#${run.id}` : "--";
    $("#scanner-target-count").textContent = run?.targets_total ?? run?.folders_seen ?? run?.files_seen ?? "--";
    $("#scanner-completed-at").textContent = shortTime(run?.completed_at || run?.finished_at || run?.updated_at);
  }

  function renderDaily(payload) {
    const statusElement = statusChip(payload.status || "unknown");
    statusElement.id = "daily-status";
    $("#daily-status")?.replaceWith(statusElement);
    const headline = $("#daily-headline");
    if (headline) headline.textContent = payload.headline || "No daily summary available.";
    const container = $("#daily-actions");
    if (!container) return;
    clear(container);
    const actions = payload.actions || [];
    if (!actions.length) {
      container.appendChild(make("p", "ops-empty", "No actions recorded for this period."));
      return;
    }
    actions.slice(0, 6).forEach((action) => {
      const item = make("article", "ops-event");
      const line = make("div", "event-line");
      line.appendChild(statusChip(action.priority || "info"));
      line.appendChild(make("strong", "", action.action || action.summary || "Review operation"));
      item.appendChild(line);
      const subject = action.summary || action.observed_name || action.dev_slug || action.job_type || action.source_key;
      if (subject) item.appendChild(make("small", "", subject));
      container.appendChild(item);
    });
    if (actions.length > 6) {
      container.appendChild(make("p", "ops-empty", `${actions.length - 6} more actions available in the API.`));
    }
  }

  function renderInbox(memberships) {
    const container = $("#source-inbox");
    const rows = memberships || [];
    $("#inbox-count").textContent = rows.length;
    clear(container);
    if (!rows.length) {
      container.appendChild(make("p", "ops-empty", "No new BaseTotal folders."));
      return;
    }
    rows.slice(0, 8).forEach((membership) => {
      const item = make("article", "inbox-item");
      item.appendChild(make("strong", "", membership.observed_name || membership.source_key));
      item.appendChild(make("small", "", `${membership.source_key} / first seen ${shortTime(membership.first_seen_at)}`));
      const actions = make("div", "inbox-actions");
      const add = make("button", "button secondary", "Add candidate");
      add.type = "button";
      add.addEventListener("click", () => sourceAction(membership.source_key, "add"));
      actions.appendChild(add);
      const map = make("button", "button secondary", "Map existing");
      map.type = "button";
      map.addEventListener("click", () => {
        const slug = window.prompt("Development slug to map this folder to:");
        if (slug) sourceAction(membership.source_key, "map", { dev_slug: slug.trim() });
      });
      actions.appendChild(map);
      const ignore = make("button", "button secondary", "Ignore");
      ignore.type = "button";
      ignore.addEventListener("click", () => {
        const reason = window.prompt("Why should this source be ignored?");
        if (reason) sourceAction(membership.source_key, "ignore", { reason: reason.trim() });
      });
      actions.appendChild(ignore);
      item.appendChild(actions);
      container.appendChild(item);
    });
    if (rows.length > 8) container.appendChild(make("p", "ops-empty", `${rows.length - 8} more sources available in the API.`));
  }

  function renderEvents(events) {
    const container = $("#ops-events");
    clear(container);
    const recent = (events || []).slice(-8).reverse();
    if (!recent.length) {
      container.appendChild(make("p", "ops-empty", "Waiting for events."));
      return;
    }
    recent.forEach((event) => {
      const item = make("article", "ops-event");
      const line = make("div", "event-line");
      line.appendChild(make("strong", "", event.summary || label(event.event_type)));
      line.appendChild(statusChip(event.severity || "info"));
      item.appendChild(line);
      item.appendChild(make("small", "", `${event.dev_slug || event.source || "system"} / ${shortTime(event.occurred_at)}`));
      container.appendChild(item);
    });
  }

  function renderJobs(jobs) {
    const container = $("#ops-jobs");
    const visible = (jobs || []).filter((job) => ["queued", "running", "failed", "review_required"].includes(job.status)).slice(0, 12);
    $("#ops-job-count").textContent = `${(jobs || []).filter((job) => ["queued", "running"].includes(job.status)).length} active`;
    clear(container);
    if (!visible.length) {
      container.appendChild(make("p", "ops-empty", "No active or failed jobs."));
      return;
    }
    visible.forEach((job) => {
      const item = make("article", "ops-job");
      item.appendChild(statusChip(job.status));
      const main = make("div");
      const title = make("strong");
      if (job.dev_slug) {
        const link = make("a", "", `${label(job.job_type)} / ${job.dev_slug}`);
         link.href = detailUrl(job.dev_slug);
        title.appendChild(link);
      } else title.textContent = label(job.job_type);
      main.appendChild(title);
      main.appendChild(make("small", "", `${job.stage ? `${label(job.stage)} / ` : ""}${shortTime(job.updated_at || job.created_at)}`));
      item.appendChild(main);
       if (job.status === "failed") {
         const retry = make("button", "button secondary small-button", "Retry");
        retry.type = "button";
         retry.addEventListener("click", () => retryJob(job.id));
         item.appendChild(retry);
       } else if (job.status === "review_required") {
         item.appendChild(make("small", "cell-meta", "Operator review required"));
       }
      container.appendChild(item);
    });
  }

  async function loadSummary() {
    const payload = await request("/api/ops/summary");
    renderSummary(payload);
  }

  async function loadDevelopments() {
    syncUrl();
    const params = new URLSearchParams({ page: String(state.page), page_size: String(state.pageSize), ...currentFilters() });
    const payload = await request(`/api/ops/developments?${params}`);
    renderDevelopments(payload);
  }

  async function loadScanner() {
    const payload = await request("/api/ops/scanner");
    renderScanner(payload);
  }

  async function loadDaily() {
    const payload = await request("/api/ops/scanner/daily");
    renderDaily(payload);
  }

  async function loadInbox() {
    const payload = await request("/api/ops/basetotal/inbox");
    renderInbox(payload.memberships);
  }

  async function loadEvents() {
    const payload = await request(`/api/ops/events?after_id=${state.lastEventId}&limit=100`);
    const incoming = payload.events || [];
    if (incoming.length) {
      state.lastEventId = Math.max(state.lastEventId, ...incoming.map((event) => Number(event.id) || 0));
      state.events = [...state.events, ...incoming].slice(-100);
      renderEvents(state.events);
    }
  }

  async function loadJobs() {
    const payload = await request("/api/ops/jobs");
    renderJobs(payload.jobs);
  }

  async function sourceAction(sourceKey, action, body = {}) {
    try {
      await request(`/api/ops/basetotal/${encodeURIComponent(sourceKey)}/${action}`, {
        method: "POST", body: JSON.stringify({ actor: "local-admin", ...body }),
      });
      showNotice(action === "ignore" ? "Source ignored." : "Source action saved.");
      await Promise.allSettled([loadInbox(), loadDevelopments(), loadSummary()]);
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  async function publishListing(row, button) {
    const slug = row.dev_slug || row.slug;
    button.disabled = true;
    button.textContent = "Queueing...";
    try {
      const payload = await request(`/api/ops/developments/${encodeURIComponent(slug)}/publish-listing`, {
        method: "POST",
        body: JSON.stringify({ confirmation: `publish-listing:${slug}`, actor: "local-admin" }),
      });
      showNotice(`Listing publication queued as job #${payload.job?.id || "?"}.`);
      await Promise.allSettled([loadDevelopments(), loadSummary(), loadJobs()]);
    } catch (error) {
      showNotice(error.message, "error");
      button.disabled = false;
      button.textContent = row.publication_action?.state === "failed" ? "Retry" : "Publish";
    }
  }

  async function retryJob(jobId) {
    try {
      await request(`/api/ops/jobs/${jobId}/retry`, { method: "POST" });
      showNotice(`Job #${jobId} queued for retry.`);
      await loadJobs();
    } catch (error) {
      showNotice(error.message, "error");
    }
  }

  async function requestScanner() {
    const button = $("#run-scanner");
    if (button) button.disabled = true;
    try {
      const payload = await request("/api/ops/scanner/run", {
        method: "POST", body: JSON.stringify({ actor: "local-admin" }),
      });
      showNotice(payload.run?.already_active ? "A scanner run is already in progress." : "Source check queued.");
      await loadScanner();
    } catch (error) {
      showNotice(error.message, "error");
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function refreshInitial() {
    try {
      await Promise.all([loadSummary(), loadDevelopments(), loadScanner(), loadDaily(), loadInbox(), loadEvents(), loadJobs()]);
    } catch (error) {
      setConnection(false);
      showNotice(error.message, "error");
    }
  }

  async function refreshPoll() {
    if (state.hidden) return;
    const results = await Promise.allSettled([loadSummary(), loadScanner(), loadDaily(), loadEvents(), loadJobs()]);
    if (results.every((result) => result.status === "rejected")) {
      setConnection(false);
    }
  }

  $("#ops-filters")?.addEventListener("submit", (event) => {
    event.preventDefault();
    state.statusFilter = "";
    state.page = 1;
    loadDevelopments().catch((error) => showNotice(error.message, "error"));
  });

  $("#ops-clear-filters")?.addEventListener("click", () => {
    state.statusFilter = "";
    $("#ops-query").value = "";
    $("#ops-city").value = "";
    $("#ops-source-state").value = "";
    $("#ops-mcp-state").value = "";
    $("#ops-webflow-state").value = "";
    $("#ops-missing-field").value = "";
    $("#ops-recent-change").checked = false;
    state.page = 1;
    loadDevelopments().catch((error) => showNotice(error.message, "error"));
  });

  $$("[data-filter]").forEach((button) => button.addEventListener("click", () => {
    const filter = button.dataset.filter;
    if (filter === "source_new") {
      state.statusFilter = "";
      showNotice("New BaseTotal sources are listed in the Source inbox.");
      loadInbox().catch((error) => showNotice(error.message, "error"));
      return;
    }
    if (filter === "failed_jobs") {
      state.statusFilter = "";
      showNotice("Failed jobs are listed in the Jobs in motion tray.");
      loadJobs().catch((error) => showNotice(error.message, "error"));
      return;
    }
    state.statusFilter = filter === "webflow_needs" ? "webflow_needs" : (filter === "source_changes" ? "source_changes" : "");
    $("#ops-source-state").value = "";
    $("#ops-mcp-state").value = filter === "mcp_blocked" ? "blocked" : (filter === "mcp_ready" ? "ready" : "");
    $("#ops-webflow-state").value = filter === "webflow_ready" ? "ready" : "";
    state.page = 1;
    loadDevelopments().catch((error) => showNotice(error.message, "error"));
  }));

  $("#ops-prev")?.addEventListener("click", () => {
    if (state.page <= 1) return;
    state.page -= 1;
    loadDevelopments().catch((error) => showNotice(error.message, "error"));
  });
  $("#ops-next")?.addEventListener("click", () => {
    state.page += 1;
    loadDevelopments().catch((error) => showNotice(error.message, "error"));
  });
  $("[data-ops-quick-close]")?.addEventListener("click", closeQuickActions);
  $("#ops-quick-dialog")?.addEventListener("click", (event) => {
    if (event.target === event.currentTarget) closeQuickActions();
  });
  $("#run-scanner")?.addEventListener("click", requestScanner);
  document.addEventListener("visibilitychange", () => {
    state.hidden = document.hidden;
    if (!state.hidden) {
      refreshPoll();
      loadDevelopments().catch(() => {});
      loadInbox().catch(() => {});
    }
  });

  restoreFiltersFromUrl();
  restoreNoticeFromUrl();
  refreshInitial();
  window.setInterval(refreshPoll, 3000);
  window.setInterval(() => {
    if (!state.hidden) loadSummary().catch(() => {});
  }, 30000);
  window.setInterval(() => {
    if (!state.hidden) loadDaily().catch(() => {});
  }, 30000);
  window.setInterval(() => {
    if (!state.hidden) loadDevelopments().catch(() => {});
  }, 30000);
  window.setInterval(() => {
    if (!state.hidden) loadInbox().catch(() => {});
  }, 15000);
})();
