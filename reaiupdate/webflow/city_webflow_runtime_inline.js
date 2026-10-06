(() => {
  const rootSelector = ".ci-generated-city-html";
  let overlay;
  let restoreFocus;

  const esc = (value) => String(value ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#039;");
  const safeUrl = (value) => {
    try {
      const url = new URL(value);
      return url.protocol === "https:" ? url.href : "#";
    } catch (_error) { return "#"; }
  };
  const num = (value, decimals = 0) => {
    const valueNumber = Number(value);
    return Number.isFinite(valueNumber)
      ? new Intl.NumberFormat("en-US", { maximumFractionDigits: decimals }).format(valueNumber)
      : "Not reported";
  };
  const money = (value) => {
    const valueNumber = Number(value);
    return Number.isFinite(valueNumber)
      ? new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 }).format(valueNumber)
      : null;
  };
  const dateLabel = (value) => {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "Not reported" : new Intl.DateTimeFormat("en-US", { day: "2-digit", month: "short", year: "numeric" }).format(date);
  };
  const dataFor = (root) => {
    try { return JSON.parse(root.dataset.ciManifest || "{}"); } catch (_error) { return {}; }
  };
  const idFor = (listing) => String(listing.property_listing_id || listing.property_slug || listing.development_key || listing.development_name || "");

  const addStyles = () => {
    if (document.getElementById("ci-webflow-runtime-styles")) return;
    const style = document.createElement("style");
    style.id = "ci-webflow-runtime-styles";
    style.textContent = `.ci-webflow-modal{position:fixed;inset:0;z-index:2147483000;display:grid;place-items:center;padding:1rem;background:rgba(0,0,0,.68)}.ci-webflow-modal[hidden]{display:none}.ci-webflow-modal__panel{background:#fff;color:#161616;max-height:88vh;max-width:42rem;overflow:auto;position:relative;width:min(100%,42rem);padding:clamp(1.25rem,4vw,2.5rem);border-radius:1.25rem;box-shadow:0 1.5rem 5rem rgba(0,0,0,.28)}.ci-webflow-modal__close{position:absolute;right:1rem;top:.8rem;background:transparent;border:0;color:#68645f;cursor:pointer;font-size:1.8rem;line-height:1;padding:.25rem}.ci-webflow-modal__close:hover,.ci-webflow-modal__close:focus-visible{color:#ff6314}.ci-webflow-modal__kicker{color:#ff6314;font-size:.65rem;font-weight:750;letter-spacing:.09em;margin:0 2rem .75rem 0;text-transform:uppercase}.ci-webflow-modal__title{font-size:clamp(1.8rem,4vw,3rem);font-weight:650;letter-spacing:-.07em;line-height:.95;margin:0 2rem 1.25rem 0}.ci-webflow-modal__body{font-size:.85rem;line-height:1.5}.ci-webflow-modal__facts{display:grid;gap:1px;background:rgba(0,0,0,.14);grid-template-columns:repeat(2,minmax(0,1fr));margin-bottom:1.2rem}.ci-webflow-modal__fact{background:#fff;padding:.8rem}.ci-webflow-modal__fact span{color:#68645f;display:block;font-size:.62rem;text-transform:uppercase}.ci-webflow-modal__fact strong{display:block;font-size:1.1rem;letter-spacing:-.04em;margin-top:.25rem}.ci-webflow-modal__body ul{color:#68645f;margin:0 0 1.2rem;padding-left:1.1rem}.ci-webflow-modal__body li+li{margin-top:.45rem}.ci-webflow-modal__link{background:#000;border:1px solid #000;border-radius:999px;color:#fff;display:inline-flex;font-size:.7rem;font-weight:700;margin-top:.35rem;padding:.7rem 1rem;text-decoration:none}.ci-webflow-modal__link:hover,.ci-webflow-modal__link:focus-visible{background:#ff6314;border-color:#ff6314}.ci-generated-city-html .ci-news-card{background:#fff;border:1px solid rgba(0,0,0,.14);border-radius:1rem;display:flex;flex-direction:column;min-width:0;padding:1.15rem}.ci-generated-city-html .ci-news-card--accent{background:#ff6314;border-color:#ff6314;color:#000}.ci-generated-city-html .ci-news-card__top,.ci-generated-city-html .ci-news-card__foot{align-items:center;display:flex;gap:.5rem;justify-content:space-between}.ci-generated-city-html .ci-news-card__tag,.ci-generated-city-html .ci-news-card__date{font-size:.62rem;font-weight:750;letter-spacing:.06em;text-transform:uppercase}.ci-generated-city-html .ci-news-card__tag{color:#ff6314}.ci-generated-city-html .ci-news-card--accent .ci-news-card__tag{color:#000}.ci-generated-city-html .ci-news-card__date{color:#68645f}.ci-generated-city-html .ci-news-card h3{font-size:1.15rem;font-weight:700;letter-spacing:-.04em;line-height:1.08;margin:2rem 0 .65rem}.ci-generated-city-html .ci-news-card p{color:#68645f;font-size:.78rem;line-height:1.55;margin:0}.ci-generated-city-html .ci-news-card__reason-label{color:#161616!important;font-size:.62rem!important;font-weight:750;letter-spacing:.07em;margin-bottom:.25rem!important;text-transform:uppercase}.ci-generated-city-html .ci-news-card--accent p{color:rgba(0,0,0,.72)}.ci-generated-city-html .ci-news-card__foot{border-top:1px solid rgba(0,0,0,.14);margin-top:auto;padding-top:.85rem}.ci-generated-city-html .ci-news-card__source{color:#68645f;font-size:.65rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.ci-generated-city-html .ci-news-card__quality{display:block;font-size:.58rem;font-weight:700;letter-spacing:.04em;margin-top:.2rem;text-transform:uppercase}.ci-generated-city-html .ci-news-card__link{color:#ff6314;font-size:.65rem;font-weight:750;text-decoration:none;white-space:nowrap}@media(max-width:620px){.ci-webflow-modal{padding:.65rem}.ci-webflow-modal__panel{border-radius:1rem;padding:1.2rem}.ci-webflow-modal__facts{grid-template-columns:1fr}}`;
    document.head.appendChild(style);
  };

  const ensureModal = () => {
    if (overlay) return overlay;
    overlay = document.createElement("div");
    overlay.className = "ci-webflow-modal";
    overlay.hidden = true;
    overlay.setAttribute("aria-hidden", "true");
    overlay.innerHTML = `<div class="ci-webflow-modal__panel" role="dialog" aria-modal="true" aria-labelledby="ci-webflow-modal-title" tabindex="-1"><button class="ci-webflow-modal__close" type="button" aria-label="Close">×</button><p class="ci-webflow-modal__kicker"></p><h2 class="ci-webflow-modal__title" id="ci-webflow-modal-title"></h2><div class="ci-webflow-modal__body"></div></div>`;
    document.body.appendChild(overlay);
    overlay.querySelector(".ci-webflow-modal__close").addEventListener("click", close);
    overlay.addEventListener("click", (event) => { if (event.target === overlay) close(); });
    return overlay;
  };
  function close() {
    if (!overlay) return;
    overlay.hidden = true;
    overlay.setAttribute("aria-hidden", "true");
    document.body.classList.remove("ci-webflow-modal-open");
    if (restoreFocus && typeof restoreFocus.focus === "function") restoreFocus.focus();
    restoreFocus = null;
  }
  const show = (kicker, title, body, trigger) => {
    const current = ensureModal();
    current.querySelector(".ci-webflow-modal__kicker").textContent = kicker;
    current.querySelector(".ci-webflow-modal__title").textContent = title;
    current.querySelector(".ci-webflow-modal__body").innerHTML = body;
    current.hidden = false;
    current.setAttribute("aria-hidden", "false");
    document.body.classList.add("ci-webflow-modal-open");
    restoreFocus = trigger;
    current.querySelector(".ci-webflow-modal__panel").focus();
  };
  const listingBody = (listing, card) => {
    if (!listing) return `<p>${esc(card?.textContent || "Details are not available in this snapshot.")}</p>`;
    const low = money(listing.price_usd_min), high = money(listing.price_usd_max);
    const price = listing.pricing_on_request ? "Pricing on request" : low && high && low !== high ? `${low}–${high}` : low || high || "Not reported";
    const lowSize = Number(listing.size_m2_min), highSize = Number(listing.size_m2_max);
    const size = Number.isFinite(lowSize) && Number.isFinite(highSize) && lowSize !== highSize ? `${num(lowSize, 2)}–${num(highSize, 2)} m²` : Number.isFinite(lowSize) ? `${num(lowSize, 2)} m²` : Number.isFinite(highSize) ? `${num(highSize, 2)} m²` : "Not reported";
    const facts = [["Current price", price], ["Observed size", size], ["Analyst read", listing.analyst_rating || "Not reported"], ["Selection score", num(listing.selection_score, 1)], ["Shortlist rank", listing.selection_rank ? `#${num(listing.selection_rank)}` : "Not reported"], ["Record updated", dateLabel(listing.last_updated)]];
    const href = safeUrl(listing.public_url);
    return `<div class="ci-webflow-modal__facts">${facts.map(([label, value]) => `<div class="ci-webflow-modal__fact"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join("")}</div>${href === "#" ? "" : `<a class="ci-webflow-modal__link" href="${esc(href)}" target="_blank" rel="noopener">Open full property page ↗</a>`}`;
  };
  const openListing = (root, id, trigger) => {
    const data = dataFor(root);
    const listing = (data.listings || []).find((row) => idFor(row) === String(id));
    const card = [...root.querySelectorAll("[data-listing-id]")].find((row) => row.getAttribute("data-listing-id") === String(id));
    show("Selected development", listing?.development_name || card?.querySelector("h3")?.textContent || "Selected development", listingBody(listing, card), trigger);
  };
  const openInsight = (root, type, trigger) => {
    const data = dataFor(root);
    let values = Array.isArray(data.insights?.[type]) ? data.insights[type] : [];
    if (!values.length) values = [...root.querySelectorAll(`#${type}-list li`)].map((item) => item.textContent.trim()).filter(Boolean);
    const title = type === "headwinds" ? "What needs underwriting" : "What is helping the market";
    show(type === "headwinds" ? "Headwinds" : "Tailwinds", title, values.length ? `<ul>${values.map((value) => `<li>${esc(value)}</li>`).join("")}</ul>` : "<p>No additional insight is available in this snapshot.</p>", trigger);
  };
  const init = () => {
    if (!document.querySelector(rootSelector) || document.documentElement.dataset.ciRuntimeBound) return;
    document.documentElement.dataset.ciRuntimeBound = "true";
    addStyles();
    ensureModal();
    document.addEventListener("click", (event) => {
      const trigger = event.target.closest("[data-quick-view], [data-insight-view]");
      if (!trigger) return;
      const root = trigger.closest(rootSelector);
      if (!root) return;
      event.preventDefault();
      if (trigger.dataset.quickView) openListing(root, trigger.dataset.quickView, trigger);
      else openInsight(root, trigger.dataset.insightView, trigger);
    });
    document.addEventListener("keydown", (event) => { if (event.key === "Escape") close(); });
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init, { once: true });
  else init();
})();
