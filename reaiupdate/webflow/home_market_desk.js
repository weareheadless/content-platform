/* Buyer-first homepage market desk: evidence should lead to a home or a call. */
(() => {
  "use strict";

  const ROOT_SELECTOR = ".cri-root";
  const BASE = new URL("./", document.currentScript?.src || document.baseURI);
  const API = "https://static.casamigo.net";
  const BRIEF_URL = new URL("/api/news/home-market-desk", API);
  const NEWS_URL = new URL("/api/news/feed?days=30&limit=100", API);
  const DESK_CACHE_KEY = "casamigo-home-market-desk-v2";
  const DESK_CACHE_MAX_AGE = 24 * 60 * 60 * 1000;
  const LOCALE_ES = (document.documentElement.lang || "").toLowerCase().startsWith("es")
    || /^\/es(?:\/|$)/.test(window.location.pathname);
  const LOCALE = LOCALE_ES ? "es-MX" : "en-US";
  const UNITS = LOCALE_ES ? {
    general: "General", studio: "Estudio", "1_bed": "1 recámara", "2_bed": "2 recámaras",
    "3_bed": "3 recámaras", "4_bed": "4 recámaras", penthouse: "Penthouse", villa: "Villa"
  } : {
    general: "General", studio: "Studio", "1_bed": "1 bedroom", "2_bed": "2 bedrooms",
    "3_bed": "3 bedrooms", "4_bed": "4 bedrooms", penthouse: "Penthouse", villa: "Villa"
  };
  const CONFIDENCE = LOCALE_ES ? {High: "Alta", Medium: "Media", Low: "Baja", Grounded: "Fundamentado"} : {};
  const CATEGORY = LOCALE_ES ? {
    General: "General", Price: "Precio", Construction: "Construcción", Inventory: "Inventario",
    Promo: "Promoción", Showroom: "Showroom", Financing: "Financiamiento", Market: "Mercado"
  } : {};

  const COPY = LOCALE_ES ? {
    priceOnRequest: "Precio a solicitud",
    askPrice: "Solicita el precio actual",
    dateUnavailable: "Fecha no disponible",
    recent: "Reciente",
    today: "Hoy",
    yesterday: "Ayer",
    daysAgo: days => days === 1 ? "Hace 1 día" : `Hace ${days} días`,
    checking: "Consultando…",
    snapshotUnavailable: "HORA DE LA INSTANTÁNEA NO DISPONIBLE",
    pulseSnapshotLong: value => `INSTANTÁNEA PULSE · ${value}`,
    developmentLevel: "precios de venta a nivel desarrollo",
    tracked: (coverage, active) => `${coverage}% de ${active} registrados`,
    noReliableSample: "Sin muestra actual fiable",
    heroPriceNote: (city, unit, count) => `${city} · precio medio de venta de ${unit} · n=${count} desarrollos`,
    heroNoSample: city => `${city} · sin una muestra fiable de precios para este tipo de vivienda`,
    chooseMarket: "Elige un mercado",
    lastSnapshot: "ÚLTIMA INSTANTÁNEA · RECONECTANDO",
    connected: "DATOS DE MERCADO CONECTADOS",
    sourceUpdate: name => `${name} · actualización`,
    noRecentNote: "No hay una nota reciente de precio o construcción.",
    documentsChecked: count => `${count} documentos revisados`,
    invalidResponse: "Respuesta inválida del resumen de ciudad",
    lastLoadedBrief: "ÚLTIMO RESUMEN CARGADO · RECONECTANDO",
    cityBrief: date => `RESUMEN DE CIUDAD · ${date}`,
    cityBriefPriceOnly: "RESUMEN DE CIUDAD · SOLO DATOS DE PRECIO",
    marketContext: "CONTEXTO DE MERCADO",
    weeklyBrief: "RESUMEN SEMANAL DE CIUDAD",
    selectMarket: "Elige un mercado",
    currentMarket: "Contexto actual del mercado",
    noThesis: "No hay una tesis fundamentada de la ciudad en esta instantánea.",
    noCurrentBrief: "El resumen fundamentado más reciente no está disponible para este mercado. Las observaciones actuales de precios del catálogo se muestran por separado.",
    noReliablePrice: "Sin muestra de precios coincidente y fiable",
    priceSupport: (count, unit) => `${count} desarrollos observados · ${unit}`,
    selectedHomeType: "tipo de vivienda seleccionado",
    changeFilters: "Cambia la moneda o el tipo de vivienda, o explora los anuncios siguientes.",
    coverage: (priced, total) => `${priced} de ${total} desarrollos tienen un rango de precio actual utilizable. Esto no es disponibilidad por unidad.`,
    headwindFallback: "Revisa la cobertura de fuentes y los detalles por unidad antes de decidir.",
    tailwindFallback: "Las señales de investigación aparecerán cuando haya un resumen actual de la ciudad.",
    confidence: (confidence, sources) => `${confidence} · ${sources} fuentes fundamentadas`,
    pulseOnly: "Solo observaciones del catálogo Pulse",
    pulseSnapshot: date => `Instantánea Pulse ${date}`,
    listingLabel: count => `${count} DESARROLLOS · SELECCIÓN DE CIUDAD`,
    exploreCity: city => `Explora ${city}`,
    exploreMarket: "Explora este mercado",
    contactCopy: city => `Hablemos de precios, documentos y las ventajas y desventajas en ${city}.`,
    yourMarket: "tu mercado",
    development: "Desarrollo",
    publishedListing: "ANUNCIO PUBLICADO",
    viewDevelopment: name => `Ver ${name}`,
    emptyShortlist: "La selección de la ciudad no está suficientemente actualizada. Explora el catálogo de propiedades en vivo.",
    feedChecked: time => `Feed revisado ${time}`,
    liveFeed: "Feed de investigación en vivo",
    update: "ACTUALIZACIÓN",
    updateTitle: name => `actualización de ${name}`,
    updateSummary: "Abre el anuncio de la propiedad para leer el documento de actualización.",
    readUpdate: "Leer actualización en el anuncio ↗",
    openPdf: "Abrir PDF de la fuente ↗",
    tryAgain: "Intentar de nuevo",
    requestFailed: "La solicitud falló",
    grounded: "Fundamentado"
  } : {
    priceOnRequest: "Price on request",
    askPrice: "Ask for current pricing",
    dateUnavailable: "Date unavailable",
    recent: "Recent",
    today: "Today",
    yesterday: "Yesterday",
    daysAgo: days => `${days} days ago`,
    checking: "Checking…",
    snapshotUnavailable: "SNAPSHOT TIME UNAVAILABLE",
    pulseSnapshotLong: value => `PULSE SNAPSHOT · ${value}`,
    developmentLevel: "development-level asking prices",
    tracked: (coverage, active) => `${coverage}% of ${active} tracked`,
    noReliableSample: "No reliable current sample",
    heroPriceNote: (city, unit, count) => `${city} · ${unit} median asking price · n=${count} developments`,
    heroNoSample: city => `${city} · no reliable matched asking-price sample for this home type`,
    chooseMarket: "Choose a market",
    lastSnapshot: "LAST SNAPSHOT · RECONNECTING",
    connected: "MARKET DATA CONNECTED",
    sourceUpdate: name => `${name} source update`,
    noRecentNote: "No recent price or construction note available.",
    documentsChecked: count => `${count} documents checked`,
    invalidResponse: "Invalid city brief response",
    lastLoadedBrief: "LAST LOADED BRIEF · RECONNECTING",
    cityBrief: date => `CITY BRIEF · ${date}`,
    cityBriefPriceOnly: "CITY BRIEF · PRICE DATA ONLY",
    marketContext: "MARKET CONTEXT",
    weeklyBrief: "WEEKLY CITY BRIEF",
    selectMarket: "Select a market",
    currentMarket: "Current market context",
    noThesis: "No grounded city thesis is available in this snapshot.",
    noCurrentBrief: "The latest grounded city brief is not available for this market. Current catalog price observations are shown separately.",
    noReliablePrice: "No reliable matching price sample",
    priceSupport: (count, unit) => `${count} developments observed · ${unit}`,
    selectedHomeType: "selected home type",
    changeFilters: "Change the currency or home type, or browse the listings below.",
    coverage: (priced, total) => `${priced} of ${total} developments have a usable current price range. This is not unit availability.`,
    headwindFallback: "Review source coverage and unit-level details before deciding.",
    tailwindFallback: "Research signals will appear when a current city brief is available.",
    confidence: (confidence, sources) => `${confidence} · ${sources} grounded sources`,
    pulseOnly: "Pulse catalog observations only",
    pulseSnapshot: date => `Pulse snapshot ${date}`,
    listingLabel: count => `${count} DEVELOPMENTS · CITY SHORTLIST`,
    exploreCity: city => `Explore ${city}`,
    exploreMarket: "Explore this market",
    contactCopy: city => `Talk through pricing, documents, and the trade-offs in ${city}.`,
    yourMarket: "your market",
    development: "Development",
    publishedListing: "PUBLISHED LISTING",
    viewDevelopment: name => `View ${name}`,
    emptyShortlist: "The city shortlist is not current enough to feature. Browse the live property catalog instead.",
    feedChecked: time => `Feed checked ${time}`,
    liveFeed: "Live research feed",
    update: "UPDATE",
    updateTitle: name => `${name} update`,
    updateSummary: "Open the property listing to read the update document.",
    readUpdate: "Read update on listing ↗",
    openPdf: "Open source PDF ↗",
    tryAgain: "Try again",
    requestFailed: "Request failed",
    grounded: "Grounded"
  };

  let root = null;
  let model = {desk: null, news: [], newsCount: null, newsFetched: false, city: "playa-del-carmen", currency: "USD", unit: "1_bed", lastNewsSync: null, briefOffline: false};
  let refreshBusy = false;
  let briefRefreshBusy = false;
  let hero = null;
  let rootReady = false;
  let scaffoldObserver = null;
  let bootStarted = false;
  let deskLoadFailed = false;

  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const safeUrl = value => {
    try {
      const url = new URL(value || "", document.baseURI);
      return ["https:", "http:"].includes(url.protocol) ? url.href : "";
    } catch (_) { return ""; }
  };
  const number = value => Number.isFinite(Number(value)) ? new Intl.NumberFormat(LOCALE, {maximumFractionDigits: 0}).format(Number(value)) : "—";
  const money = (min, max, onRequest) => {
    if (onRequest) return COPY.priceOnRequest;
    const format = n => Number.isFinite(Number(n)) ? `$${number(n)}` : "";
    const low = format(min), high = format(max);
    if (low && high && low !== high) return `${low}–${high} USD`;
    return low ? `${low} USD` : high ? `${high} USD` : COPY.askPrice;
  };
  const normal = text => String(text || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").trim().toLowerCase();
  const dateLabel = value => value && Number.isFinite(Date.parse(value))
    ? new Date(value).toLocaleDateString(LOCALE, {timeZone: "UTC", day: "numeric", month: "short", year: "numeric"})
    : COPY.dateUnavailable;
  const ago = value => {
    if (!value || !Number.isFinite(Date.parse(value))) return COPY.recent;
    const days = Math.max(0, Math.floor((Date.now() - Date.parse(value)) / 86400000));
    return days === 0 ? COPY.today : days === 1 ? COPY.yesterday : COPY.daysAgo(days);
  };
  const clock = value => value instanceof Date && Number.isFinite(value.getTime())
    ? value.toLocaleTimeString(LOCALE, {hour: "2-digit", minute: "2-digit"})
    : COPY.checking;
  const translatedCity = city => (LOCALE_ES && city?.translations?.es) ? city.translations.es : {};
  const translatedListing = item => (LOCALE_ES && item?.translations?.es) ? item.translations.es : {};
  const cityText = (city, key, fallback) => translatedCity(city)[key] || city?.[key] || fallback;
  const cityList = (city, key) => {
    const translated = translatedCity(city)[key];
    return Array.isArray(translated) && translated.length ? translated : (city?.[key] || []);
  };
  const confidenceLabel = city => {
    const translated = translatedCity(city).research_confidence;
    if (translated) return translated;
    const raw = city?.research_confidence || "";
    return CONFIDENCE[raw] || raw || COPY.grounded;
  };
  const listingText = (item, key, fallback) => translatedListing(item)[key] || item?.[key] || fallback;
  const categoryLabel = value => CATEGORY[value] || value || COPY.update;

  function readDeskCache() {
    try {
      const saved = JSON.parse(localStorage.getItem(DESK_CACHE_KEY) || "null");
      const age = Date.now() - Number(saved?.saved_at);
      return saved?.desk?.schema_version === 1 && Array.isArray(saved.desk.cities) && age >= 0 && age <= DESK_CACHE_MAX_AGE
        ? saved.desk : null;
    } catch (_) { return null; }
  }

  function writeDeskCache(desk) {
    try { localStorage.setItem(DESK_CACHE_KEY, JSON.stringify({saved_at: Date.now(), desk})); } catch (_) {}
  }

  function selectAvailableCity(desk) {
    if (desk?.cities?.some(item => item.slug === model.city && item.brief_status === "current" && item.listings?.length)) return;
    model.city = desk?.cities?.find(item => item.brief_status === "current" && item.listings?.length)?.slug || desk?.cities?.[0]?.slug || "";
  }

  function ensureStyles() {
    const href = new URL("home_market_desk.css", BASE).href;
    if ([...document.querySelectorAll('link[rel="stylesheet"]')].some(link => link.href === href)) return;
    const link = document.createElement("link"); link.rel = "stylesheet"; link.href = href;
    document.head.append(link);
  }

  function setupHero() {
    const content = document.querySelector(".section-home-hero .content-box.home-hero");
    const band = document.querySelector(".hmd-hero-band");
    if (!content || !band) return false;
    const rail = band.querySelector(".chr-rail");
    const panel = band.querySelector(".hmd-hero-live");
    const changed = hero?.content !== content || hero?.band !== band || hero?.rail !== rail || hero?.panel !== panel;
    const intro = content.querySelector(".text-block-20");
    if (intro) intro.classList.add("hmd-hero-intro");
    hero = {content, intro, rail, panel, band};
    const citySelect = band.querySelector("[data-hmd-hero-city]");
    if (citySelect && citySelect.dataset.hmdBound !== "true") {
      citySelect.dataset.hmdBound = "true";
      citySelect.addEventListener("change", () => { model.city = citySelect.value; render(); });
    }
    return changed;
  }

  function heroPriceMetric(city) {
    const rows = (city?.pulse_metrics || []).filter(row => row && row.median_price_sqm !== null && row.median_price_sqm !== undefined && Number.isFinite(Number(row.median_price_sqm)) && Number(row.development_count) > 0);
    rows.sort((a, b) => {
      const score = row => (row.unit_type === model.unit ? 4 : 0) + (row.currency === model.currency ? 2 : 0) + Math.min(Number(row.development_count) || 0, 100) / 100;
      return score(b) - score(a);
    });
    return rows[0] || null;
  }

  function heroSourceNote() {
    const excluded = /\b(inventory|availability|units?|sold|reserved)\b/i;
    return model.news
      .filter(item => /price|construction|financing|general|market/i.test(String(item.category || "")))
      .filter(item => !excluded.test([item.short_title, item.twitter_summary, item.category].join(" ")))
      .sort((a, b) => (Date.parse(b.timestamp) || 0) - (Date.parse(a.timestamp) || 0))[0] || null;
  }

  function heroSnapshotStamp(value) {
    if (!value || !Number.isFinite(Date.parse(value))) return COPY.snapshotUnavailable;
    return COPY.pulseSnapshotLong(new Date(value).toLocaleString(LOCALE, {timeZone: "UTC", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZoneName: "short"}));
  }

  function renderHero() {
    if (!hero) return;
    if (model.desk) {
      const regional = model.desk.regional || {};
      const active = Number(regional.active_developments);
      const priced = Number(regional.priced_developments);
      const coverage = Number.isFinite(active) && active > 0 && Number.isFinite(priced) ? Math.round((priced / active) * 100) : null;
      const activeNode = hero.rail?.querySelector("[data-hmd-active]");
      const pricedNode = hero.rail?.querySelector("[data-hmd-priced]");
      const coverageNode = hero.rail?.querySelector("[data-hmd-coverage]");
      if (activeNode) activeNode.textContent = Number.isFinite(active) ? number(active) : "—";
      if (pricedNode) pricedNode.textContent = Number.isFinite(priced) ? number(priced) : "—";
      if (coverageNode) coverageNode.textContent = coverage === null ? COPY.developmentLevel : COPY.tracked(coverage, number(active));

      if (hero.panel) {
        const citySelect = hero.panel.querySelector("[data-hmd-hero-city]");
        const cities = model.desk.cities || [];
        cities.forEach(city => {
          const option = [...(citySelect?.options || [])].find(candidate => candidate.value === city.slug);
          if (option) option.textContent = city.city;
        });
        if (citySelect && cities.some(city => city.slug === model.city)) citySelect.value = model.city;

        const selected = cities.find(city => city.slug === model.city) || null;
        const metric = heroPriceMetric(selected);
        const priceValue = hero.panel.querySelector("[data-hmd-hero-price]");
        const priceNote = hero.panel.querySelector("[data-hmd-hero-price-note]");
        if (priceValue) priceValue.textContent = metric ? `${number(metric.median_price_sqm)} ${metric.currency}/m²` : COPY.noReliableSample;
        if (priceNote) priceNote.textContent = metric
          ? COPY.heroPriceNote(selected.city, UNITS[metric.unit_type] || "General", number(metric.development_count))
          : COPY.heroNoSample(selected?.city || COPY.chooseMarket);
        const state = hero.panel.querySelector("[data-hmd-hero-state]");
        if (state) state.textContent = model.briefOffline ? COPY.lastSnapshot : COPY.connected;
        const asOf = hero.panel.querySelector("[data-hmd-hero-asof]");
        if (asOf) asOf.textContent = heroSnapshotStamp(model.desk.pulse_as_of);
      }
    }

    if (model.newsFetched) {
      const newsCount = hero.rail?.querySelector("[data-hmd-news-count]");
      if (newsCount) newsCount.textContent = number(model.newsCount ?? model.news.length);
      if (!hero.panel) return;
      const signal = heroSourceNote();
      const signalTitle = hero.panel.querySelector("[data-hmd-source-title]");
      const signalMeta = hero.panel.querySelector("[data-hmd-source-meta]");
      const signalLink = hero.panel.querySelector("[data-hmd-source-link]");
      if (signal) {
        if (signalTitle) signalTitle.textContent = signal.short_title || COPY.sourceUpdate(signal.development_name || signal.city);
        if (signalMeta) signalMeta.textContent = `${signal.city || "Riviera Maya"} · ${ago(signal.timestamp)}`;
        const href = safeUrl(signal.pdf_url) || safeUrl(signal.property_url);
        if (signalLink && href) {
          signalLink.href = href;
          signalLink.target = "_blank";
          signalLink.rel = "noopener noreferrer";
          signalLink.hidden = false;
        } else if (signalLink) signalLink.hidden = true;
      } else {
        if (signalTitle) signalTitle.textContent = COPY.noRecentNote;
        if (signalMeta) signalMeta.textContent = COPY.documentsChecked(number(model.newsCount ?? model.news.length));
        if (signalLink) signalLink.hidden = true;
      }
    }
  }

  function market(city) {
    return model.desk?.cities?.find(item => item.slug === model.city) || city || null;
  }

  async function refreshNews() {
    if (refreshBusy || document.visibilityState === "hidden") return;
    refreshBusy = true;
    try {
      const feed = await fetchJson(NEWS_URL, {timeoutMs: 4500, retries: 0});
      model.news = Array.isArray(feed.items) ? feed.items : [];
      model.newsCount = Number.isFinite(Number(feed.count)) ? Number(feed.count) : model.news.length;
      model.newsFetched = true;
      model.lastNewsSync = new Date();
      render();
    } catch (_) {
      // Keep the verified city brief and listings visible when news is offline.
    } finally { refreshBusy = false; }
  }

  function acceptDesk(desk) {
    if (!desk || desk.schema_version !== 1 || !Array.isArray(desk.cities)) throw new Error(COPY.invalidResponse);
    model.desk = desk;
    deskLoadFailed = false;
    root?.removeAttribute("aria-busy");
    root?.removeAttribute("data-hmd-offline");
    const error = root?.querySelector("[data-hmd-error]"); if (error) error.hidden = true;
    model.briefOffline = false;
    selectAvailableCity(desk);
    writeDeskCache(desk);
    render();
  }

  async function loadDesk() {
    try {
      const fresh = await fetchJson(BRIEF_URL, {timeoutMs: 6500, retries: 1});
      acceptDesk(fresh);
    } catch (_) {
      if (model.desk) {
        model.briefOffline = true;
        render();
      } else { deskLoadFailed = true; renderError(); }
    }
  }

  async function refreshBriefs() {
    if (briefRefreshBusy || document.visibilityState === "hidden") return;
    briefRefreshBusy = true;
    try {
      const fresh = await fetchJson(BRIEF_URL, {timeoutMs: 6500, retries: 1});
      acceptDesk(fresh);
    } catch (_) {
      if (model.desk && !model.briefOffline) {
        model.briefOffline = true;
        render();
      }
    } finally { briefRefreshBusy = false; }
  }

  function render() {
    renderHero();
    if (!root || !model.desk) return;
    const city = market(null), cities = model.desk.cities || [];
    const nav = root.querySelector("[data-hmd-city-nav]");
    if (nav && nav.dataset.bound !== "true") {
      nav.dataset.bound = "true";
      nav.querySelectorAll(".hmd-city-tab").forEach(button => button.addEventListener("click", () => { model.city = button.dataset.city; render(); }));
    }
    root.querySelectorAll(".hmd-city-tab").forEach(button => {
      const item = cities.find(c => c.slug === button.dataset.city);
      button.classList.toggle("is-active", button.dataset.city === model.city);
      button.setAttribute("aria-pressed", String(button.dataset.city === model.city));
      const small = button.querySelector("small");
      if (small) small.textContent = item?.brief_status === "current"
        ? `${item.listings?.length || 0} ${LOCALE_ES ? "desarrollos" : "developments"}`
        : String(item?.brief_status || "").replaceAll("_", " ");
    });
    const set = (selector, value) => { const node = root.querySelector(selector); if (node) node.textContent = value ?? ""; };
    set("[data-hmd-updated]", model.briefOffline ? COPY.lastLoadedBrief : city?.as_of ? COPY.cityBrief(dateLabel(city.as_of)) : COPY.cityBriefPriceOnly);
    set("[data-hmd-active-stat]", number(model.desk.regional?.active_developments));
    set("[data-hmd-priced-stat]", `${number(model.desk.regional?.priced_developments)} / ${number(model.desk.regional?.active_developments)}`);
    set("[data-hmd-news-stat]", number(model.newsCount ?? model.news.length));
    set("[data-hmd-brief-city]", city?.city?.toUpperCase() || COPY.marketContext);
    const current = city?.brief_status === "current";
    const status = root.querySelector("[data-hmd-status]");
    if (status) {
      status.textContent = current ? COPY.weeklyBrief : String(city?.brief_status || COPY.selectMarket).replaceAll("_", " ").toUpperCase();
      status.className = `hmd-status${current ? " is-current" : " is-muted"}`;
    }
    set("[data-hmd-market-state]", current ? cityText(city, "market_state", COPY.currentMarket) : COPY.currentMarket);
    set("[data-hmd-thesis]", current ? cityText(city, "thesis", COPY.noThesis) : COPY.noCurrentBrief);
    const currency = root.querySelector("[data-hmd-currency]"), unit = root.querySelector("[data-hmd-unit]");
    if (currency) { currency.value = model.currency; currency.onchange = () => { model.currency = currency.value; render(); }; }
    if (unit) { if (!unit.options.length) Object.entries(UNITS).forEach(([key, label]) => { const o = el("option", label); o.value = key; unit.append(o); }); unit.value = model.unit; unit.onchange = () => { model.unit = unit.value; render(); }; }
    const metric = (city?.pulse_metrics || []).find(row => row.currency === model.currency && row.unit_type === model.unit) || null;
    set("[data-hmd-median]", metric?.median_price_sqm ? `${number(metric.median_price_sqm)} ${metric.currency}/m²` : COPY.noReliablePrice);
    set("[data-hmd-price-support]", metric ? COPY.priceSupport(number(metric.development_count), UNITS[model.unit] || COPY.selectedHomeType) : COPY.changeFilters);
    set("[data-hmd-price-coverage]", city?.pricing_coverage?.total ? COPY.coverage(number(city.pricing_coverage.priced), number(city.pricing_coverage.total)) : "");
    ["tailwinds", "headwinds"].forEach((key, index) => {
      const box = root.querySelector(index ? "[data-hmd-headwinds]" : "[data-hmd-tailwinds]");
      const rows = current ? cityList(city, key) : [];
      if (box) {
        const list = box.querySelector("ul");
        list.replaceChildren(...(rows.length
          ? rows.slice(0, 2).map(text => el("li", text))
          : [el("li", index ? COPY.headwindFallback : COPY.tailwindFallback)]));
        box.hidden = false;
      }
    });
    set("[data-hmd-confidence]", current ? COPY.confidence(confidenceLabel(city), number(city.grounding_source_count)) : COPY.pulseOnly);
    set("[data-hmd-pulse-asof]", COPY.pulseSnapshot(dateLabel(model.desk.pulse_as_of)));
    const gaps = root.querySelector("[data-hmd-gaps]");
    if (gaps) { gaps.hidden = !(current && cityList(city, "known_gaps").length); gaps.querySelector("ul").replaceChildren(...cityList(city, "known_gaps").map(g => el("li", g))); }
    set("[data-hmd-listing-label]", COPY.listingLabel(number(city?.listings?.length || 0)));
    set("[data-hmd-listing-title]", current ? COPY.exploreCity(city.city) : COPY.exploreMarket);
    const browse = safeUrl(city?.browse_url) || "https://www.casamigo.net/properties";
    root.querySelectorAll("[data-hmd-browse], [data-hmd-contact-browse]").forEach(a => a.href = browse);
    set("[data-hmd-contact-copy]", COPY.contactCopy(city?.city || COPY.yourMarket));
    const listingHost = root.querySelector("[data-hmd-listings]");
    if (listingHost) {
      const template = listingHost.querySelector("[data-hmd-property-template]");
      const listings = city?.listings || [];
      if (template) {
        template.hidden = true; template.style.display = "none";
        listingHost.querySelectorAll(".hmd-property:not([data-hmd-property-template])").forEach(n => n.remove());
        listings.slice(0, 4).forEach((item, i) => {
          const card = template.cloneNode(true);
          card.hidden = false; card.style.removeProperty("display"); card.removeAttribute("data-hmd-property-template");
          card.classList.toggle("is-lead", i === 0);
          card.querySelector("[data-hmd-property-name]").textContent = item.name || COPY.development;
          card.querySelector("[data-hmd-property-neighborhood]").textContent = item.neighborhood || "Riviera Maya";
          card.querySelector("[data-hmd-property-category]").textContent = listingText(item, "editorial_category", COPY.publishedListing);
          card.querySelector("[data-hmd-property-price]").textContent = money(item.price_usd_min, item.price_usd_max, item.pricing_on_request);
          const image = card.querySelector("[data-hmd-property-img]");
          const imageUrl = safeUrl(item.image_url);
          if (image) {
            image.removeAttribute("src");
            if (imageUrl) image.src = imageUrl;
            image.alt = listingText(item, "image_alt", "");
          }
          const url = safeUrl(item.url) || "https://www.casamigo.net/properties";
          card.querySelectorAll("[data-hmd-property-image], [data-hmd-property-link]").forEach(a => a.href = url);
          card.querySelector("[data-hmd-property-image]").setAttribute("aria-label", COPY.viewDevelopment(item.name || COPY.development));
          const badge = card.querySelector("[data-hmd-property-badge]");
          if (badge) { badge.hidden = !listingText(item, "brief_label", ""); badge.textContent = listingText(item, "brief_label", ""); }
          listingHost.append(card);
        });
      }
      let empty = root.querySelector("[data-hmd-empty]");
      if (!listings.length) {
        if (!empty) { empty = el("p", "", "hmd-empty-shortlist"); empty.dataset.hmdEmpty = ""; listingHost.after(empty); }
        empty.textContent = COPY.emptyShortlist; empty.hidden = false;
      } else if (empty) empty.hidden = true;
    }
    const relevant = model.news.filter(item => normal(item.city) === normal(city?.city));
    const names = new Set((city?.listings || []).map(item => normal(item.name)));
    const updates = [...relevant, ...model.news.filter(item => names.has(normal(item.development_name)) && !relevant.includes(item))].slice(0, 3);
    set("[data-hmd-update-sync]", model.lastNewsSync ? COPY.feedChecked(clock(model.lastNewsSync)) : COPY.liveFeed);
    const noUpdates = root.querySelector("[data-hmd-no-updates]"); if (noUpdates) noUpdates.hidden = updates.length > 0;
    const updateHost = root.querySelector("[data-hmd-updates]");
    if (updateHost) {
      const template = updateHost.querySelector("[data-hmd-update-template]");
      if (template) {
        template.hidden = true; template.style.display = "none";
        updateHost.querySelectorAll(".hmd-update-row:not([data-hmd-update-template])").forEach(n => n.remove());
        updates.forEach(item => {
          const row = template.cloneNode(true);
          row.hidden = false; row.style.removeProperty("display"); row.removeAttribute("data-hmd-update-template");
          row.querySelector("[data-hmd-update-category]").textContent = categoryLabel(item.category);
          row.querySelector("[data-hmd-update-time]").textContent = ago(item.timestamp);
          row.querySelector("[data-hmd-update-title]").textContent = item.short_title || COPY.updateTitle(item.development_name || city?.city);
          row.querySelector("[data-hmd-update-summary]").textContent = item.twitter_summary || COPY.updateSummary;
          const links = row.querySelector("[data-hmd-update-links]");
          links.replaceChildren();
          const addLink = (url, text, blank) => {
            const href = safeUrl(url); if (!href) return;
            const a = el("a", text);
            a.href = href;
            if (blank) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
            links.append(a);
          };
          addLink(item.property_url, COPY.readUpdate, false);
          addLink(item.pdf_url, COPY.openPdf, true);
          updateHost.append(row);
        });
      }
    }
  }

  async function fetchJson(url, {timeoutMs = 6500, retries = 1} = {}) {
    let lastError = new Error(COPY.requestFailed);
    for (let attempt = 0; attempt <= retries; attempt += 1) {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const response = await fetch(url, {credentials: "omit", cache: "no-store", signal: controller.signal});
        if (!response.ok) throw new Error(`${COPY.requestFailed} (${response.status})`);
        return await response.json();
      } catch (error) {
        lastError = error;
      } finally { clearTimeout(timeout); }
      if (attempt < retries) await new Promise(resolve => setTimeout(resolve, 300 * (attempt + 1)));
    }
    throw lastError;
  }

  function renderLoading() {
    if (!root) return;
    root.setAttribute("aria-busy", "true");
    hideSeedTemplates();
  }

  function hideSeedTemplates() {
    root?.querySelectorAll("[data-hmd-property-template], [data-hmd-update-template]").forEach(template => {
      template.hidden = true;
      template.style.display = "none";
    });
  }

  function renderError() {
    if (!root) return;
    root.removeAttribute("aria-busy"); root.dataset.hmdOffline = "true";
    hideSeedTemplates();
    const error = root.querySelector("[data-hmd-error]"); if (error) error.hidden = false;
    const retry = root.querySelector("[data-hmd-retry]");
    if (retry && !retry.dataset.bound) {
      retry.dataset.bound = "true";
      retry.addEventListener("click", async () => {
        retry.disabled = true; retry.textContent = COPY.checking;
        try { acceptDesk(await fetchJson(BRIEF_URL, {timeoutMs: 6500, retries: 1})); if (error) error.hidden = true; }
        catch (_) { retry.disabled = false; retry.textContent = COPY.tryAgain; }
      });
    }
  }

  function deskScaffoldReady() {
    return Boolean(root && ["[data-hmd-city-nav]", "[data-hmd-brief-city]", "[data-hmd-listings]", "[data-hmd-updates]"]
      .every(selector => root.querySelector(selector)));
  }

  function bindRootActions() {
    const call = root?.querySelector("[data-hmd-contact-call]");
    if (call && call.dataset.hmdBound !== "true") {
      call.dataset.hmdBound = "true";
      call.addEventListener("click", () => document.querySelector(".book-pill-btn")?.click());
    }
  }

  function syncScaffolds() {
    const candidate = document.querySelector("[data-hmd-root]") || document.querySelector(ROOT_SELECTOR) || document.querySelector(".home-market-desk");
    const rootChanged = Boolean(candidate && candidate !== root);
    if (rootChanged) {
      root = candidate;
      rootReady = false;
    }
    bindRootActions();
    const heroChanged = setupHero();
    const ready = deskScaffoldReady();
    const scaffoldReadyNow = ready && !rootReady;
    rootReady = ready;

    if (root && !model.desk) { if (deskLoadFailed) renderError(); else renderLoading(); }
    if (model.desk && (rootChanged || scaffoldReadyNow || heroChanged)) render();
    else if (model.newsFetched && heroChanged) renderHero();
  }

  function observeScaffolds() {
    if (scaffoldObserver || !document.body) return;
    scaffoldObserver = new MutationObserver(() => syncScaffolds());
    scaffoldObserver.observe(document.body, {childList: true, subtree: true});
  }

  function boot() {
    if (bootStarted) { syncScaffolds(); return; }
    bootStarted = true;
    ensureStyles();
    observeScaffolds();
    syncScaffolds();
    const saved = readDeskCache();
    if (saved) {
      model.desk = saved;
      model.briefOffline = true;
      selectAvailableCity(saved);
      render();
    } else if (root) renderLoading();
    loadDesk();
    refreshNews();
    setInterval(refreshNews, 60000);
    setInterval(refreshBriefs, 300000);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") { refreshNews(); refreshBriefs(); } });
    return true;
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot, {once: true});
  else boot();
})();
