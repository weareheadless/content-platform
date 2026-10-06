/*
 * CMS-safe runtime for the Cities template.
 *
 * The Rich Text field receives the hydrated <main>, but not the local page's
 * <dialog> elements or its embedded package script. push_city_brochure_html.py
 * writes a small data-ci-manifest attribute so this runtime can restore the
 * two interactions without depending on executable markup in Rich Text.
 */
(() => {
  const ROOT = ".ci-generated-city-html";
  const $ = (selector, root = document) => root.querySelector(selector);
  let modal;
  let activeRoot;
  let previousFocus;

  const styleText = `
.ci-webflow-modal{position:fixed;inset:0;z-index:2147483000;display:grid;place-items:center;padding:1rem;background:rgba(0,0,0,.68);opacity:1;transition:opacity .18s ease}
.ci-webflow-modal[hidden]{display:none}
.ci-webflow-modal__panel{background:#fff;color:#161616;max-height:min(88vh,48rem);max-width:42rem;overflow:auto;position:relative;width:min(100%,42rem);padding:clamp(1.35rem,4vw,2.5rem);border-radius:1.25rem;box-shadow:0 1.5rem 5rem rgba(0,0,0,.28)}
.ci-webflow-modal__close{position:absolute;right:1rem;top:.85rem;background:transparent;border:0;color:#68645f;cursor:pointer;font-size:1.8rem;line-height:1;padding:.25rem}
.ci-webflow-modal__close:hover,.ci-webflow-modal__close:focus-visible{color:#ff6314}
.ci-webflow-modal__kicker{color:#ff6314;font-size:.65rem;font-weight:750;letter-spacing:.09em;margin:0 2rem .75rem 0;text-transform:uppercase}
.ci-webflow-modal__title{font-size:clamp(1.8rem,4vw,3rem);font-weight:650;letter-spacing:-.07em;line-height:.95;margin:0 2rem 1.25rem 0}
.ci-webflow-modal__body{font-size:.85rem;line-height:1.5}
.ci-webflow-modal__facts{display:grid;gap:1px;background:rgba(0,0,0,.14);grid-template-columns:repeat(2,minmax(0,1fr));margin-bottom:1.2rem}
.ci-webflow-modal__fact{background:#fff;padding:.8rem}.ci-webflow-modal__fact span{color:#68645f;display:block;font-size:.62rem;text-transform:uppercase}.ci-webflow-modal__fact strong{display:block;font-size:1.1rem;letter-spacing:-.04em;margin-top:.25rem}
.ci-webflow-modal__label{color:#161616;font-size:.65rem;font-weight:750;letter-spacing:.07em;margin:1.3rem 0 .5rem;text-transform:uppercase}
.ci-webflow-modal__body ul{color:#68645f;margin:0 0 1.2rem;padding-left:1.1rem}.ci-webflow-modal__body li+li{margin-top:.45rem}
.ci-webflow-modal__signals{border-top:1px solid rgba(0,0,0,.14);display:grid;gap:.55rem 1rem;grid-template-columns:repeat(2,minmax(0,1fr));margin-top:1rem;padding-top:.9rem}.ci-webflow-modal__signal{color:#68645f;display:flex;font-size:.72rem;gap:.5rem;justify-content:space-between}.ci-webflow-modal__signal strong{color:#161616}
.ci-webflow-modal__link{background:#000;border:1px solid #000;border-radius:999px;color:#fff;display:inline-flex;font-size:.7rem;font-weight:700;margin-top:.35rem;padding:.7rem 1rem;text-decoration:none}.ci-webflow-modal__link:hover,.ci-webflow-modal__link:focus-visible{background:#ff6314;border-color:#ff6314}
.ci-generated-city-html .ci-news-card{background:#fff;border:1px solid rgba(0,0,0,.14);border-radius:1rem;display:flex;flex-direction:column;min-width:0;padding:1.15rem}.ci-generated-city-html .ci-news-card--accent{background:#ff6314;border-color:#ff6314;color:#000}.ci-generated-city-html .ci-news-card__top,.ci-generated-city-html .ci-news-card__foot{align-items:center;display:flex;gap:.5rem;justify-content:space-between}.ci-generated-city-html .ci-news-card__tag,.ci-generated-city-html .ci-news-card__date{font-size:.62rem;font-weight:750;letter-spacing:.06em;text-transform:uppercase}.ci-generated-city-html .ci-news-card__tag{color:#ff6314}.ci-generated-city-html .ci-news-card--accent .ci-news-card__tag{color:#000}.ci-generated-city-html .ci-news-card__date{color:#68645f}.ci-generated-city-html .ci-news-card--accent .ci-news-card__date{color:rgba(0,0,0,.62)}.ci-generated-city-html .ci-news-card h3{font-size:1.15rem;font-weight:700;letter-spacing:-.04em;line-height:1.08;margin:2rem 0 .65rem}.ci-generated-city-html .ci-news-card p{color:#68645f;font-size:.78rem;line-height:1.55;margin:0}.ci-generated-city-html .ci-news-card__reason-label{color:#161616!important;font-size:.62rem!important;font-weight:750;letter-spacing:.07em;margin-bottom:.25rem!important;text-transform:uppercase}.ci-generated-city-html .ci-news-card--accent p{color:rgba(0,0,0,.72)}.ci-generated-city-html .ci-news-card__foot{border-top:1px solid rgba(0,0,0,.14);margin-top:auto;padding-top:.85rem}.ci-generated-city-html .ci-news-card--accent .ci-news-card__foot{border-color:rgba(0,0,0,.2)}.ci-generated-city-html .ci-news-card__source{color:#68645f;font-size:.65rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.ci-generated-city-html .ci-news-card__quality{color:#68645f;display:block;font-size:.58rem;font-weight:700;letter-spacing:.04em;margin-top:.2rem;text-transform:uppercase}.ci-generated-city-html .ci-news-card__link{color:#000;font-size:.65rem;font-weight:750;text-decoration:none;white-space:nowrap}.ci-generated-city-html .ci-news-card:not(.ci-news-card--accent) .ci-news-card__link{color:#ff6314}.ci-generated-city-html .ci-news-card--accent .ci-news-card__source{color:rgba(0,0,0,.68)}
@media(max-width:620px){.ci-webflow-modal{padding:.65rem}.ci-webflow-modal__panel{border-radius:1rem;padding:1.2rem}.ci-webflow-modal__facts{grid-template-columns:1fr}.ci-webflow-modal__signals{grid-template-columns:1fr}}
`;

  function addStyles() {
    if (document.getElementById("ci-webflow-runtime-styles")) return;
    const style = document.createElement("style");
    style.id = "ci-webflow-runtime-styles";
    style.textContent = styleText;
    document.head.appendChild(style);
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function safeUrl(value) {
    try {
      const url = new URL(value);
      return url.protocol === "https:" ? url.href : "#";
    } catch (_error) {
      return "#";
    }
  }

  function number(value, decimals = 0) {
    const numeric = Number(value);
    return Number.isFinite(numeric)
      ? new Intl.NumberFormat("en-US", { maximumFractionDigits: decimals }).format(numeric)
      : "Not reported";
  }

  function money(value) {
    const numeric = Number(value);
    return Number.isFinite(numeric)
      ? new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 }).format(numeric)
      : null;
  }

  function dateLabel(value) {
    const date = new Date(value);
    return Number.isNaN(date.getTime())
      ? "Not reported"
      : new Intl.DateTimeFormat("en-US", { day: "2-digit", month: "short", year: "numeric" }).format(date);
  }

  function idFor(listing) {
    return String(listing.property_listing_id || listing.property_slug || listing.development_key || listing.development_name || "");
  }

  function manifest(root) {
    try {
      return JSON.parse(root?.dataset.ciManifest || "{}");
    } catch (_error) {
      return {};
    }
  }

  function ensureModal() {
    if (modal) return modal;
    modal = document.createElement("div");
    modal.className = "ci-webflow-modal";
    modal.hidden = true;
    modal.setAttribute("aria-hidden", "true");
    modal.innerHTML = `<div class="ci-webflow-modal__panel" role="dialog" aria-modal="true" aria-labelledby="ci-webflow-modal-title" tabindex="-1"><button class="ci-webflow-modal__close" type="button" aria-label="Close">×</button><p class="ci-webflow-modal__kicker"></p><h2 class="ci-webflow-modal__title" id="ci-webflow-modal-title"></h2><div class="ci-webflow-modal__body"></div></div>`;
    document.body.appendChild(modal);
    modal.addEventListener("click", (event) => {
      if (event.target === modal || event.target.closest("[data-ci-modal-close]")) closeModal();
    });
    $(".ci-webflow-modal__close", modal).setAttribute("data-ci-modal-close", "true");
    return modal;
  }

  function closeModal() {
    if (!modal) return;
    modal.hidden = true;
    modal.setAttribute("aria-hidden", "true");
    document.body.classList.remove("ci-webflow-modal-open");
    if (previousFocus && typeof previousFocus.focus === "function") previousFocus.focus();
    previousFocus = null;
  }

  function showModal({ kicker, title, body }) {
    const instance = ensureModal();
    $(".ci-webflow-modal__kicker", instance).textContent = kicker;
    $(".ci-webflow-modal__title", instance).textContent = title;
    $(".ci-webflow-modal__body", instance).innerHTML = body;
    instance.hidden = false;
    instance.setAttribute("aria-hidden", "false");
    document.body.classList.add("ci-webflow-modal-open");
    $(".ci-webflow-modal__panel", instance).focus();
  }

  function listingBody(listing, fallbackCard) {
    if (!listing) return `<p>${escapeHtml(fallbackCard?.textContent || "Details are not available in this snapshot.")}</p>`;
    const low = money(listing.price_usd_min);
    const high = money(listing.price_usd_max);
    const price = listing.pricing_on_request ? "Pricing on request" : low && high && low !== high ? `${low}–${high}` : low || high || "Not reported";
    const sizeLow = Number(listing.size_m2_min);
    const sizeHigh = Number(listing.size_m2_max);
    const size = Number.isFinite(sizeLow) && Number.isFinite(sizeHigh) && sizeLow !== sizeHigh
      ? `${number(sizeLow, 2)}–${number(sizeHigh, 2)} m²`
      : Number.isFinite(sizeLow) ? `${number(sizeLow, 2)} m²` : Number.isFinite(sizeHigh) ? `${number(sizeHigh, 2)} m²` : "Not reported";
    const facts = [["Current price", price], ["Observed size", size], ["Analyst read", listing.analyst_rating || "Not reported"], ["Selection score", number(listing.selection_score, 1)], ["Shortlist rank", listing.selection_rank ? `#${number(listing.selection_rank)}` : "Not reported"], ["Record updated", dateLabel(listing.last_updated)]];
    const labels = { data_completeness: "Data completeness", data_freshness: "Data freshness", neighborhood_signal: "Neighborhood signal", portfolio_diversity: "Portfolio fit", price_position: "Price position", property_quality: "Property quality", thesis_fit: "Thesis fit" };
    const scores = Object.entries(listing.score_breakdown || {}).filter(([, value]) => Number.isFinite(Number(value)));
    const scoreMarkup = scores.length ? `<p class="ci-webflow-modal__label">Selection signals</p><div class="ci-webflow-modal__signals">${scores.map(([key, value]) => `<div class="ci-webflow-modal__signal"><span>${escapeHtml(labels[key] || key.replace(/_/g, " "))}</span><strong>${number(value, 1)}</strong></div>`).join("")}</div>` : "";
    const link = safeUrl(listing.public_url);
    return `<div class="ci-webflow-modal__facts">${facts.map(([label, value]) => `<div class="ci-webflow-modal__fact"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join("")}</div>${scoreMarkup}${link !== "#" ? `<a class="ci-webflow-modal__link" href="${escapeHtml(link)}" target="_blank" rel="noopener">Open full property page ↗</a>` : ""}`;
  }

  function openListing(root, id, trigger) {
    const data = manifest(root);
    const listing = (data.listings || []).find((row) => idFor(row) === String(id));
    const card = [...root.querySelectorAll("[data-listing-id]")].find((row) => row.getAttribute("data-listing-id") === String(id));
    previousFocus = trigger;
    showModal({ kicker: "Selected development", title: listing?.development_name || card?.querySelector("h3")?.textContent || "Selected development", body: listingBody(listing, card) });
  }

  function openInsight(root, type, trigger) {
    const data = manifest(root);
    let values = Array.isArray(data.insights?.[type]) ? data.insights[type] : [];
    if (!values.length) values = [...root.querySelectorAll(`#${type}-list li`)].map((item) => item.textContent.trim()).filter(Boolean);
    previousFocus = trigger;
    showModal({ kicker: type === "headwinds" ? "Headwinds" : "Tailwinds", title: type === "headwinds" ? "What needs underwriting" : "What is helping the market", body: values.length ? `<ul>${values.map((value) => `<li>${escapeHtml(value)}</li>`).join("")}</ul>` : "<p>No additional insight is available in this snapshot.</p>" });
  }

  function bind() {
    if (!document.querySelector(ROOT) || document.documentElement.dataset.ciRuntimeBound) return;
    document.documentElement.dataset.ciRuntimeBound = "true";
    addStyles();
    ensureModal();
    document.addEventListener("click", (event) => {
      const trigger = event.target.closest("[data-quick-view], [data-insight-view]");
      if (!trigger) return;
      const root = trigger.closest(ROOT);
      if (!root) return;
      event.preventDefault();
      if (trigger.dataset.quickView) openListing(root, trigger.dataset.quickView, trigger);
      else openInsight(root, trigger.dataset.insightView, trigger);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeModal();
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind, { once: true });
  else bind();
})();
