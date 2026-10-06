/* Casamigo Pulse v20 — hydrate the localized CMS shell and render news photo galleries. */
(() => {
  "use strict";

  const ROOT = "[data-casamigo-pulse]";
  const DAYS = 30;
  const LIMIT = 100;
  const POLL_MS = 15000;
  const RUNTIME_KEY = "__casamigoPulseV20Runtime";
  const PHOTO_GALLERY_CACHE = new WeakMap();
  const COPY = {
    en: {
      connected: "CONNECTED", disconnected: "DISCONNECTED", lastSync: "LAST SYNC", feedLost: "FEED CONNECTION LOST",
      feedReconnecting: "WIRE RECONNECTING", dateUnknown: "DATE UNAVAILABLE", timeUnknown: "TIME UNKNOWN",
      justNow: "JUST NOW", minutesAgo: n => `${n}M AGO`, hoursAgo: n => `${n}H AGO`, noRecentDocs: "NO RECENT DOCS",
      checkBack: "CHECK BACK SOON", noPriceSignal: "NO PRICE SIGNAL", noMatchedPrice: "No matched price",
      documentUnavailable: "The source document text is not available for this record.",
      updateFallback: "Development update", updateCategory: "Update", cityFallback: "Riviera Maya", catalogFallback: "CATALOG",
      newDocument: n => `${n} new document${n === 1 ? "" : "s"}`, arrived: () => "arrived on the wire",
      imageFallback: "Development update", photoCount: n => `${n} ${n === 1 ? "PHOTO" : "PHOTOS"}`,
      galleryLabel: "Construction photo gallery", previousPhoto: "Previous photo", nextPhoto: "Next photo",
      photoAlt: (index, total) => `Construction photo ${index} of ${total}`
    },
    es: {
      connected: "CONECTADO", disconnected: "DESCONECTADO", lastSync: "ÚLTIMA ACTUALIZACIÓN", feedLost: "SE PERDIÓ LA CONEXIÓN DEL FEED",
      feedReconnecting: "RECONECTANDO EL FEED", dateUnknown: "FECHA NO DISPONIBLE", timeUnknown: "HORA NO DISPONIBLE",
      justNow: "HACE UN MOMENTO", minutesAgo: n => `HACE ${n} MIN`, hoursAgo: n => `HACE ${n} H`, noRecentDocs: "SIN DOCUMENTOS RECIENTES",
      checkBack: "VUELVE A CONSULTAR PRONTO", noPriceSignal: "SIN SEÑAL DE PRECIO", noMatchedPrice: "Sin precio coincidente",
      documentUnavailable: "El texto del documento fuente no está disponible para este registro.",
      updateFallback: "Actualización del desarrollo", updateCategory: "Actualización", cityFallback: "Riviera Maya", catalogFallback: "CATÁLOGO",
      newDocument: n => `${n} documento${n === 1 ? " nuevo" : "s nuevos"}`,
      arrived: n => n === 1 ? "llegó al feed" : "llegaron al feed",
      imageFallback: "Actualización del desarrollo", photoCount: n => `${n} ${n === 1 ? "FOTO" : "FOTOS"}`,
      galleryLabel: "Galería de fotos de construcción", previousPhoto: "Foto anterior", nextPhoto: "Foto siguiente",
      photoAlt: (index, total) => `Foto de construcción ${index} de ${total}`
    }
  };

  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const finite = value => typeof value === "number" && Number.isFinite(value);
  const norm = value => String(value || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").trim().toLowerCase();
  const safeUrl = value => {
    if (!value) return "";
    try { const url = new URL(value || "", document.baseURI); return ["https:", "http:"].includes(url.protocol) ? url.href : ""; }
    catch (_) { return ""; }
  };
  const itemKey = item => String(item.slug || `${item.development_name || ""}|${item.short_title || ""}|${item.timestamp || ""}`);
  const currency = () => {
    try { return String(localStorage.getItem("siteCurrency") || "USD").toUpperCase(); }
    catch (_) { return "USD"; }
  };

  function localeFor(root) {
    const language = String(root.getAttribute("lang") || root.dataset.locale || document.documentElement.lang || "en").toLowerCase();
    return language.startsWith("es") ? "es" : "en";
  }

  function numberFormat(locale, value, options = {}) {
    return finite(value) ? new Intl.NumberFormat(locale === "es" ? "es-MX" : "en-US", options).format(value) : "—";
  }

  function compact(locale, value) {
    return numberFormat(locale, value, {notation: "compact", maximumFractionDigits: 1});
  }

  function when(locale, value) {
    const copy = COPY[locale];
    if (!value || !Number.isFinite(Date.parse(value))) return copy.timeUnknown;
    const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(value)) / 60000));
    if (minutes < 1) return copy.justNow;
    if (minutes < 60) return copy.minutesAgo(minutes);
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return copy.hoursAgo(hours);
    return new Date(value).toLocaleDateString(locale === "es" ? "es-MX" : "en-US", {timeZone: "UTC", month: "short", day: "numeric"}).toUpperCase();
  }

  function clock(locale, value) {
    return value && Number.isFinite(Date.parse(value))
      ? new Date(value).toLocaleTimeString(locale === "es" ? "es-MX" : "en-US", {hour: "2-digit", minute: "2-digit"})
      : "—";
  }

  function safeDocument(host, html) {
    if (!html) return false;
    const source = new DOMParser().parseFromString(String(html), "text/html");
    const allow = new Set(["P", "BR", "STRONG", "B", "EM", "I", "UL", "OL", "LI", "H2", "H3", "H4", "BLOCKQUOTE", "A", "IMG", "TABLE", "THEAD", "TBODY", "TR", "TH", "TD"]);
    const clone = node => {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent || "");
      if (node.nodeType !== Node.ELEMENT_NODE || ["SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "FORM", "SVG"].includes(node.tagName)) return document.createDocumentFragment();
      if (!allow.has(node.tagName)) {
        const fragment = document.createDocumentFragment();
        [...node.childNodes].forEach(child => fragment.append(clone(child)));
        return fragment;
      }
      const output = document.createElement(node.tagName.toLowerCase());
      if (node.tagName === "A") {
        const href = safeUrl(node.getAttribute("href"));
        if (href) { output.href = href; output.target = "_blank"; output.rel = "noopener noreferrer"; }
      }
      if (node.tagName === "IMG") {
        const src = safeUrl(node.getAttribute("src"));
        if (!src) return document.createDocumentFragment();
        output.src = src; output.alt = (node.getAttribute("alt") || "").slice(0, 300); output.loading = "lazy";
      }
      [...node.childNodes].forEach(child => output.append(clone(child)));
      return output;
    };
    [...source.body.childNodes].forEach(child => host.append(clone(child)));
    return Boolean(host.childNodes.length);
  }

  function collectGalleryPhotos(item) {
    if (!item || typeof item !== "object") return [];
    const cached = PHOTO_GALLERY_CACHE.get(item);
    if (cached) return cached;

    const explicit = [];
    const explicitUrls = new Set();
    const addExplicit = (value, alt) => {
      const src = safeUrl(value);
      if (!src || explicitUrls.has(src)) return;
      explicitUrls.add(src);
      explicit.push({src, alt: String(alt || item.image_alt || "").trim().slice(0, 300)});
    };
    const fieldGallery = Array.isArray(item.gallery)
      ? item.gallery
      : (typeof item.gallery === "string" ? [item.gallery] : []);
    fieldGallery.forEach(photo => {
      if (typeof photo === "string") addExplicit(photo, item.image_alt);
      else if (photo && typeof photo === "object") {
        addExplicit(photo.url || photo.src || photo.image_url, photo.alt || photo.alt_text || item.image_alt);
      }
    });

    const bodyPhotos = [];
    const bodyUrls = new Set();
    if (item.html_body) {
      try {
        const source = new DOMParser().parseFromString(String(item.html_body), "text/html");
        source.querySelectorAll("img").forEach(image => {
          const src = safeUrl(image.getAttribute("src"));
          if (!src || bodyUrls.has(src)) return;
          bodyUrls.add(src);
          bodyPhotos.push({src, alt: String(image.getAttribute("alt") || "").trim().slice(0, 300)});
        });
      } catch (_) { /* malformed source HTML must not prevent the reader from rendering */ }
    }

    // A lone listing hero is not a construction gallery. News-processor image
    // batches always populate `gallery`; old HTML galleries are detected by
    // their multiple inline images.
    if (!explicit.length && bodyPhotos.length < 2) {
      PHOTO_GALLERY_CACHE.set(item, []);
      return [];
    }

    const photos = [];
    const seen = new Set();
    const add = (srcValue, alt) => {
      const src = safeUrl(srcValue);
      if (!src || seen.has(src)) return;
      seen.add(src);
      photos.push({src, alt: String(alt || item.image_alt || "").trim().slice(0, 300)});
    };
    if (explicit.length) add(item.main_image, item.image_alt);
    explicit.forEach(photo => add(photo.src, photo.alt));
    bodyPhotos.forEach(photo => add(photo.src, photo.alt));
    PHOTO_GALLERY_CACHE.set(item, photos);
    return photos;
  }

  function createPhotoGallery(photos, locale) {
    const copy = COPY[locale];
    const gallery = el("section", undefined, "pulse-photo-gallery");
    gallery.setAttribute("role", "region");
    gallery.setAttribute("aria-label", copy.galleryLabel);
    gallery.setAttribute("aria-roledescription", locale === "es" ? "carrusel" : "carousel");
    gallery.tabIndex = 0;

    const count = el("span", copy.photoCount(photos.length), "pulse-photo-gallery__count");
    const track = el("div", undefined, "pulse-photo-gallery__track");
    const viewport = el("div", undefined, "pulse-photo-gallery__viewport");
    track.setAttribute("role", "list");
    photos.forEach((photo, index) => {
      const slide = el("figure", undefined, "pulse-photo-gallery__slide");
      slide.setAttribute("role", "listitem");
      const image = el("img");
      image.className = "pulse-photo-gallery__image";
      image.src = photo.src;
      image.alt = photo.alt || copy.photoAlt(index + 1, photos.length);
      image.loading = "lazy";
      image.decoding = "async";
      slide.append(image);
      track.append(slide);
    });
    viewport.append(track);
    gallery.append(count, viewport);

    if (photos.length > 1) {
      const controls = el("div", undefined, "pulse-photo-gallery__controls");
      const makeControl = (direction, label, glyph) => {
        const button = el("button", glyph, `pulse-photo-gallery__button pulse-photo-gallery__button--${direction}`);
        button.type = "button";
        button.setAttribute("aria-label", label);
        button.addEventListener("click", () => {
          const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
          track.scrollBy({left: (direction === "next" ? 1 : -1) * Math.max(track.clientWidth * 0.86, 1),
            behavior: reduceMotion ? "auto" : "smooth"});
        });
        return button;
      };
      controls.append(makeControl("previous", copy.previousPhoto, "‹"), makeControl("next", copy.nextPhoto, "›"));
      viewport.append(controls);
    }
    return gallery;
  }

  function validateSnapshot(data) {
    if (!data || data.schema_version !== 1 || !Array.isArray(data.metrics) || !Array.isArray(data.markets) ||
        !Array.isArray(data.weekly_observations) || !data.coverage || !Number.isFinite(Date.parse(data.as_of))) {
      throw new Error("Unsupported Pulse snapshot");
    }
    return data;
  }

  function captureShell(root) {
    const query = selector => root.querySelector(selector);
    const ticker = key => query(`[data-pulse-ticker="${key}"]`);
    const feed = query("[data-pulse-feed]");
    const reader = query("[data-pulse-reader]");
    const content = {
      mast: query(".pulse-masthead"), feed, reader,
      marketSelect: query("[data-pulse-market-select]"), homeSelect: query("[data-pulse-unit-select]"),
      search: query("[data-pulse-search]"), categoryList: query("[data-pulse-category-list]"),
      readerBack: query("[data-pulse-reader-back]"), sync: query("[data-pulse-sync]"),
      syncIndicator: query("[data-pulse-sync-indicator]"), syncText: query("[data-pulse-sync-text]"),
      retry: query("[data-pulse-retry]"), archiveLink: query("[data-pulse-archive-link]"), alert: query("[data-pulse-alert]"),
      feedSummary: query("[data-pulse-feed-summary]"), feedTemplate: feed?.querySelector("[data-pulse-feed-template]"),
      emptyOnlineTemplate: query("template[data-pulse-feed-empty-online]"),
      emptyOfflineTemplate: query("template[data-pulse-feed-empty-offline]"),
      readerEmptyTemplate: reader?.querySelector("[data-pulse-reader-empty]"),
      readerDocumentTemplate: query("template[data-pulse-reader-document-template]"),
      connected: query("[data-pulse-connected]"),
      tickers: {active: ticker("active"), events: ticker("events"), moved: ticker("moved"), price: ticker("price"), updated: ticker("updated")},
      price: {
        value: query("[data-pulse-price-value]"), unit: query("[data-pulse-price-unit]"), city: query("[data-pulse-price-city]"),
        covered: query("[data-pulse-price-covered]"), total: query("[data-pulse-price-total]"), percent: query("[data-pulse-price-percent]")
      }
    };
    const required = [content.mast, content.feed, content.reader, content.marketSelect, content.homeSelect, content.search,
      content.categoryList, content.readerBack, content.syncIndicator, content.syncText, content.retry, content.archiveLink, content.alert,
      content.feedSummary, content.feedTemplate, content.emptyOnlineTemplate, content.emptyOfflineTemplate,
      content.readerEmptyTemplate, content.readerDocumentTemplate, content.connected, ...Object.values(content.tickers),
      ...Object.values(content.price)];
    if (required.some(value => !value)) throw new Error("Pulse CMS shell is incomplete");
    content.feedTemplate = content.feedTemplate.cloneNode(true);
    content.readerEmptyTemplate = content.readerEmptyTemplate.cloneNode(true);
    return content;
  }

  function setSync(content, state, message) {
    const online = state.feedOnline;
    content.syncIndicator.textContent = online ? "●" : "×";
    content.syncIndicator.className = online ? "pulse-sync-on" : "pulse-sync-off";
    content.syncText.textContent = message;
    content.connected.textContent = online ? COPY[state.locale].connected : COPY[state.locale].disconnected;
  }

  function syncMasthead(root, mast) {
    const siteNav = document.querySelector(".navbar");
    const update = () => {
      if (!root.isConnected) return;
      root.style.setProperty("--pulse-topbar-height", `${Math.ceil(mast.getBoundingClientRect().height)}px`);
      const navStyle = siteNav ? getComputedStyle(siteNav) : null;
      const navHeight = navStyle && ["sticky", "fixed"].includes(navStyle.position) ? siteNav.getBoundingClientRect().height : 0;
      root.style.setProperty("--pulse-site-nav-height", `${Math.ceil(navHeight)}px`);
    };
    update();
    if (window.ResizeObserver) {
      new ResizeObserver(update).observe(mast);
      if (siteNav) new ResizeObserver(update).observe(siteNav);
    }
  }

  function addMarketOptions(snapshot, content, state) {
    [...content.marketSelect.querySelectorAll("[data-pulse-market-city]")].forEach(option => option.remove());
    const cities = snapshot.markets.filter(row => row.scope === "city").sort((a, b) => b.total_developments - a.total_developments);
    cities.forEach(row => {
      const option = el("option", row.city);
      option.value = row.city;
      option.dataset.pulseMarketCity = "";
      content.marketSelect.append(option);
    });
    const units = Array.isArray(snapshot.available_units)
      ? snapshot.available_units
      : [...content.homeSelect.options].map(option => option.value);
    [...content.homeSelect.querySelectorAll("[data-pulse-unit]")].forEach(option => {
      option.hidden = !units.includes(option.value);
      option.disabled = option.hidden;
    });
    state.unit = units.includes("1_bed") ? "1_bed" : units[0] || content.homeSelect.options[0]?.value || "general";
    content.homeSelect.value = state.unit;
  }

  function attachControls(root, snapshot, state, content, loadInitial) {
    content.marketSelect.addEventListener("change", () => {
      state.city = content.marketSelect.value;
      state.selected = "";
      root.querySelector(".pulse-news-desk")?.classList.remove("is-reading");
      if (state.snapshot) render(root, state.snapshot, state, content);
    });
    content.homeSelect.addEventListener("change", () => {
      state.unit = content.homeSelect.value;
      if (state.snapshot) render(root, state.snapshot, state, content);
    });
    content.search.addEventListener("input", () => {
      state.query = content.search.value.trim();
      state.selected = "";
      root.querySelector(".pulse-news-desk")?.classList.remove("is-reading");
      if (state.snapshot) render(root, state.snapshot, state, content);
    });
    content.categoryList.querySelectorAll(".pulse-category-button").forEach(button => {
      button.addEventListener("click", () => {
        state.category = button.dataset.category;
        state.selected = "";
        root.querySelector(".pulse-news-desk")?.classList.remove("is-reading");
        if (state.snapshot) render(root, state.snapshot, state, content);
      });
    });
    content.readerBack.addEventListener("click", () => root.querySelector(".pulse-news-desk")?.classList.remove("is-reading"));
    content.retry.addEventListener("click", event => {
      event.preventDefault();
      if (state.refreshNow) state.refreshNow();
      else loadInitial();
    });
    content.retry.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        content.retry.click();
      }
    });
    content.marketSelect.value = state.city;
    if (snapshot) addMarketOptions(snapshot, content, state);
  }

  function updateItems(payload, state, initial = false) {
    const items = Array.isArray(payload?.items) ? payload.items.filter(item => item && typeof item === "object") : [];
    const incoming = new Set(items.map(itemKey));
    state.newKeys = initial ? new Set() : new Set(items.filter(item => !state.known.has(itemKey(item))).map(itemKey));
    state.known = incoming;
    state.items = items;
    state.count = finite(payload?.count) ? payload.count : items.length;
    state.developmentCount = finite(payload?.development_count)
      ? payload.development_count
      : new Set(items.map(item => item.development_name).filter(Boolean)).size;
    state.lastSync = new Date();
  }

  function filteredItems(state) {
    const query = norm(state.query);
    return state.items.filter(item => {
      const matchesCity = !state.city || norm(item.city) === norm(state.city);
      const matchesCategory = state.category === "All activity" || norm(item.category) === norm(state.category);
      const matchesQuery = !query || norm(`${item.short_title} ${item.development_name} ${item.twitter_summary} ${item.city}`).includes(query);
      return matchesCity && matchesCategory && matchesQuery;
    });
  }

  function selectedMetric(snapshot, state) {
    const scope = state.city ? "city" : "global";
    return snapshot.metrics.find(row => row.currency === currency() && row.unit_type === state.unit && row.scope === scope && (!state.city || row.city === state.city));
  }

  function unitLabel(content, unit) {
    return content.homeSelect.querySelector(`option[value="${CSS.escape(unit)}"]`)?.textContent || unit;
  }

  function marketLabel(content, state) {
    return state.city || content.marketSelect.querySelector("[data-pulse-all-markets]")?.textContent || "";
  }

  function render(root, snapshot, state, content) {
    if (!root.isConnected) return;
    const copy = COPY[state.locale];
    const items = filteredItems(state);
    const active = items.find(item => itemKey(item) === state.selected) || items[0] || null;
    state.selected = active ? itemKey(active) : "";
    content.marketSelect.value = state.city;
    setSync(content, state, state.feedOnline ? `${copy.lastSync} ${clock(state.locale, state.lastSync)}` : copy.feedLost);

    const cityLabel = marketLabel(content, state).toUpperCase();
    const eventTicker = content.tickers.events;
    const movedTicker = content.tickers.moved;
    const priceTicker = content.tickers.price;
    const updatedTicker = content.tickers.updated;
    content.tickers.active.querySelector("[data-pulse-ticker-value]").textContent = compact(state.locale, snapshot.coverage.active_developments);
    eventTicker.querySelector("[data-pulse-ticker-value]").textContent = compact(state.locale, state.count);
    movedTicker.querySelector("[data-pulse-ticker-value]").textContent = compact(state.locale, state.developmentCount);
    movedTicker.querySelector("[data-pulse-ticker-note]").textContent = cityLabel;
    updatedTicker.querySelector("[data-pulse-ticker-value]").textContent = active ? when(state.locale, active.timestamp) : copy.noRecentDocs;
    updatedTicker.querySelector("[data-pulse-ticker-note]").textContent = active
      ? `${active.category || copy.updateFallback.toUpperCase()} · ${clock(state.locale, active.timestamp)}`
      : copy.checkBack;

    const metric = selectedMetric(snapshot, state);
    const unit = unitLabel(content, state.unit);
    const price = metric?.median_price_sqm
      ? `${numberFormat(state.locale, metric.median_price_sqm, {maximumFractionDigits: 0})} ${currency()}/m²`
      : "";
    priceTicker.querySelector("[data-pulse-ticker-value]").textContent = price || copy.noPriceSignal;
    priceTicker.querySelector("[data-pulse-price-observations]").textContent = compact(state.locale, metric?.development_count || 0);
    priceTicker.querySelector("[data-pulse-price-unit-note]").textContent = unit.toLocaleUpperCase(state.locale === "es" ? "es-MX" : "en-US");
    content.price.value.textContent = price || copy.noMatchedPrice;
    content.price.unit.textContent = unit;
    content.price.city.textContent = cityLabel;
    const coverage = metric?.development_count || 0;
    const total = state.city
      ? snapshot.markets.find(row => row.scope === "city" && row.city === state.city)?.total_developments || 0
      : snapshot.coverage.active_developments || 0;
    content.price.covered.textContent = numberFormat(state.locale, coverage);
    content.price.total.textContent = numberFormat(state.locale, total);
    content.price.percent.textContent = String(total ? Math.round(coverage / total * 100) : 0);

    const counts = state.items.reduce((acc, item) => { const key = item.category || "General"; acc[key] = (acc[key] || 0) + 1; return acc; }, {});
    content.categoryList.querySelectorAll(".pulse-category-button").forEach(button => {
      const category = button.dataset.category;
      const count = category === "All activity" ? state.items.length : counts[category] || 0;
      button.querySelector(".pulse-category-count").textContent = compact(state.locale, count);
      button.classList.toggle("is-active", state.category === category);
      button.setAttribute("aria-pressed", String(state.category === category));
    });

    content.feedSummary.querySelector("[data-pulse-feed-scope]").textContent = cityLabel;
    content.feedSummary.querySelector("[data-pulse-feed-count]").textContent = compact(state.locale, items.length);
    content.feed.replaceChildren(content.feedSummary);
    if (!items.length) {
      const emptyTemplate = state.feedOnline ? content.emptyOnlineTemplate : content.emptyOfflineTemplate;
      content.feed.append(emptyTemplate.content.cloneNode(true));
    } else {
      items.slice(0, 50).forEach((item, index) => content.feed.append(createFeedRow(item, index, state, content, root, snapshot)));
    }
    if (state.newKeys.size) {
      content.alert.hidden = false;
      content.alert.replaceChildren(
        el("span", "+", "pulse-alert-plus"),
        el("strong", copy.newDocument(state.newKeys.size)),
        el("span", copy.arrived(state.newKeys.size), "pulse-alert-copy")
      );
      content.newAlertTimer && clearTimeout(content.newAlertTimer);
      content.newAlertTimer = setTimeout(() => { content.alert.hidden = true; }, 8000);
    } else {
      content.alert.hidden = true;
    }
    content.retry.hidden = !state.retryAvailable;
    renderReader(content, active, state);
  }

  function createFeedRow(item, index, state, content, root, snapshot) {
    const key = itemKey(item);
    const row = content.feedTemplate.cloneNode(true);
    row.removeAttribute("data-pulse-feed-template");
    row.className = `pulse-wire-row${key === state.selected ? " is-selected" : ""}${state.newKeys.has(key) ? " is-new" : ""}`;
    row.setAttribute("aria-pressed", String(key === state.selected));
    row.style.setProperty("--wire-order", String(index));
    row.querySelector("[data-pulse-row-when]").textContent = when(state.locale, item.timestamp);
    row.querySelector("[data-pulse-row-clock]").textContent = clock(state.locale, item.timestamp);
    const category = item.category || COPY[state.locale].updateCategory;
    const categoryNode = row.querySelector("[data-pulse-row-category]");
    categoryNode.textContent = category;
    categoryNode.className = `pulse-wire-category cat-${norm(category).replace(/\s+/g, "-")}`;
    row.querySelector("[data-pulse-row-city]").textContent = (item.city || COPY[state.locale].cityFallback).toLocaleUpperCase(state.locale === "es" ? "es-MX" : "en-US");
    row.querySelector("[data-pulse-row-development]").textContent = (item.development_name || COPY[state.locale].catalogFallback).toLocaleUpperCase(state.locale === "es" ? "es-MX" : "en-US");
    row.querySelector("[data-pulse-row-headline]").textContent = item.short_title || item.development_name || COPY[state.locale].updateFallback;
    row.querySelector("[data-pulse-row-deck]").textContent = item.twitter_summary || COPY[state.locale].documentUnavailable;
    const photoCount = collectGalleryPhotos(item).length;
    if (photoCount) {
      const photoIndicator = el("span", COPY[state.locale].photoCount(photoCount), "pulse-photo-indicator");
      row.querySelector(".pulse-wire-meta")?.append(photoIndicator);
    }
    const pdf = safeUrl(item.pdf_url);
    row.querySelector("[data-pulse-open-record]").hidden = Boolean(pdf);
    row.querySelector("[data-pulse-open-pdf]").hidden = !pdf;
    row.addEventListener("click", () => {
      state.selected = key;
      if (window.matchMedia("(max-width: 700px)").matches) root.querySelector(".pulse-news-desk")?.classList.add("is-reading");
      render(root, snapshot, state, content);
    });
    return row;
  }

  function dateLabel(locale, value) {
    return value && Number.isFinite(Date.parse(value))
      ? new Date(value).toLocaleDateString(locale === "es" ? "es-MX" : "en-US", {timeZone: "UTC", year: "numeric", month: "short", day: "numeric"})
      : COPY[locale].dateUnknown;
  }

  function renderReader(content, item, state) {
    if (!item) {
      content.reader.replaceChildren(content.readerEmptyTemplate.cloneNode(true));
      return;
    }
    const fragment = content.readerDocumentTemplate.content.cloneNode(true);
    const query = selector => fragment.querySelector(selector);
    const locale = state.locale;
    query("[data-pulse-reader-category]").textContent = item.category || COPY[locale].updateCategory.toLocaleUpperCase(locale === "es" ? "es-MX" : "en-US");
    query("[data-pulse-reader-time]").textContent = when(locale, item.timestamp);
    query("[data-pulse-reader-title]").textContent = item.short_title || item.development_name || COPY[locale].updateFallback;
    query("[data-pulse-reader-development]").textContent = item.development_name || COPY[locale].cityFallback;
    query("[data-pulse-reader-context]").textContent = `${item.city || COPY[locale].cityFallback} · ${dateLabel(locale, item.timestamp)}`;
    const summary = query("[data-pulse-reader-summary]");
    summary.textContent = item.twitter_summary || "";
    summary.hidden = !item.twitter_summary;
    const sourceBody = query("[data-pulse-source-body]");
    const hasBody = safeDocument(sourceBody, item.html_body);
    if (!hasBody) sourceBody.append(el("p", item.twitter_summary || COPY[locale].documentUnavailable));
    const photos = collectGalleryPhotos(item);
    if (photos.length) {
      const galleryUrls = new Set(photos.map(photo => photo.src));
      sourceBody.querySelectorAll("img").forEach(image => {
        if (galleryUrls.has(safeUrl(image.getAttribute("src")))) image.remove();
      });
      sourceBody.append(createPhotoGallery(photos, locale));
    }
    const image = safeUrl(item.main_image);
    const imageNode = query("[data-pulse-reader-image]");
    if (!photos.length && image && !sourceBody.querySelector("img")) {
      imageNode.src = image;
      imageNode.alt = (item.image_alt || item.short_title || COPY[locale].imageFallback).slice(0, 300);
      imageNode.hidden = false;
    } else imageNode.remove();
    const pdf = safeUrl(item.pdf_url);
    query("[data-pulse-source-kind]").querySelector("[data-pulse-record-source]")?.toggleAttribute("hidden", Boolean(pdf));
    query("[data-pulse-source-kind]").querySelector("[data-pulse-pdf-source]")?.toggleAttribute("hidden", !pdf);
    const frame = query("[data-pulse-pdf-frame]");
    const sourceLink = query("[data-pulse-source-link]");
    if (pdf) {
      frame.src = pdf;
      frame.hidden = false;
      sourceLink.href = pdf;
      sourceLink.hidden = false;
    } else { frame.remove(); sourceLink.remove(); }
    const listing = safeUrl(item.property_url);
    const listingLink = query("[data-pulse-listing-link]");
    if (listing) {
      listingLink.href = listing;
      listingLink.hidden = false;
    } else listingLink.remove();
    content.reader.replaceChildren(fragment);
  }

  function startRefresh(root, snapshot, state, content, feedUrl) {
    let busy = false;
    const refresh = async () => {
      if (busy || document.visibilityState === "hidden" || !root.isConnected) return;
      busy = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 12000);
      try {
        const response = await fetch(feedUrl, {credentials: "omit", cache: "no-store", signal: controller.signal});
        if (!response.ok) throw new Error(`Feed ${response.status}`);
        updateItems(await response.json(), state);
        state.feedOnline = true;
        state.retryAvailable = false;
        render(root, snapshot, state, content);
      } catch (_) {
        state.feedOnline = false;
        state.retryAvailable = true;
        state.newKeys = new Set();
        setSync(content, state, COPY[state.locale].feedReconnecting);
        content.retry.hidden = false;
        if (!state.items.length) render(root, snapshot, state, content);
      } finally {
        busy = false;
        clearTimeout(timeout);
      }
    };
    state.refreshNow = refresh;
    state.refreshTimer = setInterval(refresh, POLL_MS);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") refresh(); });
    window.addEventListener("casamigo:currency-change", () => render(root, snapshot, state, content));
    window.addEventListener("storage", event => { if (event.key === "siteCurrency") render(root, snapshot, state, content); });
  }

  function mount(root) {
    const runtime = window[RUNTIME_KEY] || (window[RUNTIME_KEY] = {roots: new WeakSet(), activeRoot: null, mountCount: 0});
    if (runtime.roots.has(root)) return;
    if (runtime.activeRoot && runtime.activeRoot !== root && runtime.activeRoot.isConnected) return;
    runtime.roots.add(root);
    runtime.activeRoot = root;
    runtime.mountCount += 1;

    const locale = localeFor(root);
    const state = {
      locale, city: "", unit: "1_bed", category: "All activity", query: "", selected: "", items: [], known: new Set(),
      newKeys: new Set(), lastSync: null, feedOnline: true, retryAvailable: false, snapshot: null, refreshNow: null
    };
    let content;
    try {
      content = captureShell(root);
    } catch (_) {
      return;
    }
    root.classList.add("pulse-terminal-root");
    document.documentElement.classList.add("pulse-app-lock");
    document.body?.classList.add("pulse-app-lock");
    const alignViewport = () => {
      if (!root.isConnected || !root.parentElement) return;
      root.style.marginLeft = "0px";
      const normalLeft = root.getBoundingClientRect().left;
      root.style.marginLeft = `${-normalLeft}px`;
    };
    alignViewport();
    window.addEventListener("resize", alignViewport, {passive: true});
    if (window.ResizeObserver && root.parentElement) new ResizeObserver(alignViewport).observe(root.parentElement);
    syncMasthead(root, content.mast);

    const loadInitial = async () => {
      state.retryAvailable = false;
      content.retry.hidden = true;
      try {
        const source = new URL(root.dataset.source || "pulse.json", document.baseURI);
        if (!["http:", "https:"].includes(source.protocol)) throw new Error("Invalid Pulse source");
        const feedUrl = new URL(root.dataset.newsSource || "/api/news/feed", source.origin);
        feedUrl.searchParams.set("days", String(DAYS));
        feedUrl.searchParams.set("limit", String(LIMIT));
        content.archiveLink.href = feedUrl.href;
        const [snapshotPayload, feedPayload] = await Promise.all([
          fetch(source, {credentials: "omit", cache: "no-store"}).then(response => { if (!response.ok) throw new Error(`Snapshot ${response.status}`); return response.json(); }),
          fetch(feedUrl, {credentials: "omit", cache: "no-store"})
            .then(response => { if (!response.ok) throw new Error(`Feed ${response.status}`); return response.json(); })
            .catch(() => ({items: [], count: 0, __feedFailed: true}))
        ]);
        if (!root.isConnected) return;
        const snapshot = validateSnapshot(snapshotPayload);
        state.snapshot = snapshot;
        addMarketOptions(snapshot, content, state);
        updateItems(feedPayload, state, true);
        state.feedOnline = !feedPayload.__feedFailed;
        state.retryAvailable = Boolean(feedPayload.__feedFailed);
        render(root, snapshot, state, content);
        if (!state.refreshTimer) startRefresh(root, snapshot, state, content, feedUrl);
      } catch (_) {
        if (!root.isConnected) return;
        state.feedOnline = false;
        state.retryAvailable = true;
        setSync(content, state, COPY[state.locale].feedLost);
        content.retry.hidden = false;
      }
    };
    attachControls(root, null, state, content, loadInitial);
    loadInitial();
  }

  const start = () => document.querySelectorAll(ROOT).forEach(mount);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, {once: true});
  else start();
})();
