(function () {
  "use strict";

  var LIVE_MARKET_SNAPSHOT =
    "https://static.casamigo.net/assets/blog-data/live-market.json";
  var marketListingItems = [];
  var marketListingIndex = {};
  var marketSnapshotRequested = false;

  function isRetiredEditorialUrl(value) {
    if (!value) return false;
    try {
      var parsed = new URL(value, window.location.origin);
      return (
        parsed.pathname.indexOf("/property-news/") === 0 ||
        parsed.pathname.indexOf("/post/") === 0
      );
    } catch (_) {
      return false;
    }
  }

  function localizedPath(path) {
    return window.location.pathname.indexOf("/es/") === 0 ? "/es" + path : path;
  }

  function normalizedLabel(value) {
    var text = String(value || "").toLowerCase();
    if (text.normalize) text = text.normalize("NFKD");
    return text.replace(/[\u0300-\u036f]/g, "").replace(/[^a-z0-9]+/g, " ").trim();
  }

  function isIndividualListingUrl(value) {
    if (!value) return false;
    try {
      var parsed = new URL(value, window.location.origin);
      var path = parsed.pathname.replace(/^\/es(?=\/)/, "");
      return (
        (parsed.hostname === "www.casamigo.net" || parsed.hostname === "casamigo.net") &&
        /^\/property\/[^/]+\/?$/.test(path)
      );
    } catch (_) {
      return false;
    }
  }

  function isSpecificArchiveUrl(value) {
    if (!value) return false;
    try {
      var parsed = new URL(value, window.location.origin);
      var path = parsed.pathname.replace(/^\/es(?=\/)/, "");
      return (
        (parsed.hostname === "www.casamigo.net" || parsed.hostname === "casamigo.net") &&
        /^\/post\/[^/]+\/?$/.test(path)
      );
    } catch (_) {
      return false;
    }
  }

  function localizedArchiveUrl(value) {
    if (!value || window.location.pathname.indexOf("/es/") !== 0) {
      return value;
    }
    try {
      var parsed = new URL(value, window.location.origin);
      if (parsed.pathname.indexOf("/es/") === 0) return value;
      if (parsed.origin !== window.location.origin && parsed.origin !== "https://www.casamigo.net") {
        return value;
      }
      return localizedPath(parsed.pathname) + parsed.search + parsed.hash;
    } catch (_) {
      return value;
    }
  }

  function listingForMarketLink(link) {
    var label = normalizedLabel(link.textContent);
    var row = link.closest("li");
    var rowLabel = normalizedLabel(row ? row.textContent : "");
    var match = null;

    marketListingItems.some(function (item) {
      var development = normalizedLabel(item.development_name || item.development);
      var title = normalizedLabel(item.title || item.short_title);
      var listing = item.listing_url;
      if (!listing || !isIndividualListingUrl(listing)) return false;
      if (development && (label === development || rowLabel.indexOf(development) !== -1)) {
        match = listing;
        return true;
      }
      if (title && (label === title || rowLabel.indexOf(title) !== -1)) {
        match = listing;
        return true;
      }
      return false;
    });

    if (!match) {
      Object.keys(marketListingIndex)
        .sort(function (left, right) {
          return right.length - left.length;
        })
        .some(function (development) {
          if (
            (label === development || rowLabel.indexOf(development) !== -1) &&
            isIndividualListingUrl(marketListingIndex[development])
          ) {
            match = marketListingIndex[development];
            return true;
          }
          return false;
        });
    }

    return match;
  }

  function loadListingSnapshot() {
    if (marketSnapshotRequested) return;
    marketSnapshotRequested = true;
    fetch(LIVE_MARKET_SNAPSHOT + "?v=20260929", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("listing snapshot unavailable");
        return response.json();
      })
      .then(function (payload) {
        marketListingItems = Array.isArray(payload.items) ? payload.items : [];
        marketListingIndex =
          payload.listing_index && typeof payload.listing_index === "object"
            ? payload.listing_index
            : {};
        repairMarketBriefLinks();
      })
      .catch(function () {
        // An unavailable snapshot must never trigger a generic /properties link.
      });
  }

  /*
   * Editorial cleanup and link normalisation.
   *
   * Pulse documents belong in the Weekly Market Briefs block. Older posts and
   * cached Webflow pages may still contain the retired live-context panel, so
   * remove it client-side while the next CMS publish replaces the markup.
   * This script also repairs Webflow archive anchors that were published with
   * href="#" by copying the card's specific canonical /post/<slug> URL.
   */

  function removeLegacyLivePanels() {
    document
      .querySelectorAll("[data-blog-live-panel], .casa-blog-live-panel")
      .forEach(function (panel) {
        panel.remove();
      });
  }

  function loadEditorialOverrides() {
    // The old page-template stylesheet is still present on a few CMS routes
    // and is loaded after the site stylesheet. Remove stale copies first, then
    // append the current scoped correction even when Webflow's cached head code
    // cannot be edited in the current workspace.
    document
      .querySelectorAll(
        'link[data-casamigo-editorial-overrides], link[href*="/assets/blog-data/reading-layer.css"], link[href*="/assets/blog-data/blog-article-reading-layer."]'
      )
      .forEach(function (link) {
        link.remove();
      });

    var stylesheet = document.createElement("link");
    stylesheet.rel = "stylesheet";
    stylesheet.href =
      "https://static.casamigo.net/assets/blog-data/reading-layer.css?v=849c77afae-1";
    stylesheet.setAttribute("data-casamigo-editorial-overrides", "");
    document.head.appendChild(stylesheet);
  }

  function repairArchiveLinks() {
    document.querySelectorAll(".uui-blog02_item").forEach(function (card) {
      var canonical = card.querySelector("a.link-block-4[href]");
      var href = canonical && canonical.getAttribute("href");
      href = isSpecificArchiveUrl(href) ? localizedArchiveUrl(href) : "";

      var title = card.querySelector(
        ".uui-blog02_title-link h3, .uui-heading-xsmall-2, .uui-heading-xsmall"
      );
      var titleText = title ? title.textContent.trim() : "Open market brief";

      card
        .querySelectorAll(
          ".uui-blog02_category-link, .uui-blog02_title-link, .uui-button-link"
        )
        .forEach(function (link) {
          var existingHref = link.getAttribute("href");
          if (!isSpecificArchiveUrl(existingHref)) {
            if (href) {
              link.setAttribute("href", href);
            } else {
              link.removeAttribute("href");
            }
          }
          if (href && isSpecificArchiveUrl(existingHref)) {
            link.setAttribute("href", localizedArchiveUrl(existingHref));
          }
        });

      if (canonical) {
        if (href) {
          canonical.setAttribute("href", href);
        } else {
          canonical.removeAttribute("href");
        }
        if (href && canonical.getAttribute("aria-label") !== titleText) {
          canonical.setAttribute("aria-label", titleText);
        }
        if (href && canonical.getAttribute("title") !== titleText) {
          canonical.setAttribute("title", titleText);
        }
      }
    });
  }

  function repairMarketBriefLinks() {
    document
      .querySelectorAll(
        ".section-8 #market-briefs + div a, .section-8 .casa-blog-market-briefs a"
      )
      .forEach(function (link) {
        var href = link.getAttribute("href");
        if (isIndividualListingUrl(href)) {
          link.setAttribute("data-casamigo-listing-link", "true");
          link.removeAttribute("data-casamigo-unresolved");
          return;
        }

        var target = listingForMarketLink(link);
        if (target) {
          link.setAttribute("href", target);
          link.setAttribute("data-casamigo-listing-link", "true");
          link.removeAttribute("data-casamigo-unresolved");
          link.setAttribute("title", "View the individual CasaMigo listing");
          return;
        }

        // Do not misdirect an unresolved brief to the listings index.
        link.removeAttribute("href");
        link.removeAttribute("title");
        link.setAttribute("data-casamigo-unresolved", "listing");
      });
  }

  function removePlaceholderCollectionCards() {
    // Never delete CMS records in the browser. A missing image or optional
    // field is a content/data-quality issue, not permission for the runtime to
    // remove a property from the collection. Keeping every item also prevents
    // locale-specific first-card gaps while the CMS records are corrected.
    return;
  }

  loadEditorialOverrides();
  removeLegacyLivePanels();
  repairArchiveLinks();
  repairMarketBriefLinks();
  loadListingSnapshot();
  removePlaceholderCollectionCards();

  // Webflow/Finsweet can hydrate or clone CMS nodes after this script runs.
  // A short, bounded observer keeps the fixes intact without a scroll handler.
  var observer = new MutationObserver(function () {
    removeLegacyLivePanels();
    repairArchiveLinks();
    repairMarketBriefLinks();
    removePlaceholderCollectionCards();
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });
  window.setTimeout(function () {
    observer.disconnect();
  }, 5000);
})();

(function(){
  /* Properties market widgets hydration (ticker + sidebar + toolbar context).
     Scripts inside CMS Rich Text fields are stripped by Webflow, so the
     hydration lives in this shared editorial bundle. Self-guards against
     double init and no-ops on pages without the widget markup. */
(() => {
  'use strict';
  if (window.CasamigoPropertiesPulse?.initialized) return;
  window.CasamigoPropertiesPulse = {initialized:true};
  const es = document.documentElement.lang?.toLowerCase().startsWith('es') || /^\/es(?:\/|$)/.test(location.pathname);
  const C = es ? {ticker:'PULSO DEL MERCADO',tickerAria:'Pulso de precios de la Riviera Maya',stamp:'INSTANTÁNEA PULSE',last:'ÚLTIMA INSTANTÁNEA PULSE',connecting:'PULSE · CONECTANDO',loading:'Cargando datos Pulse',sample:'Muestra de precios reciente',limited:'Muestra de precios limitada',coverage:'Cobertura de precios',dev:'desarrollos',regional:'Riviera Maya · mercado completo',active:'desarrollos activos',priced:'con precios actuales',history:'con historial de precios',select:'Elige una ciudad en los filtros para ver su panorama.',open:'Ver datos del mercado →',outlook:'panorama de ciudad',noPrice:'Sin muestra de precios confiable',count:'desarrollos con precio',noSnapshot:'No hay una instantánea Pulse actual para esta ciudad.',refreshing:'El informe semanal se está actualizando; las observaciones Pulse se muestran por separado.',price:'Instantánea de precios Pulse para esta zona.',explore:'Ver análisis de',general:'general',bed:'recámara',beds:'recámaras',median:'mediana'} : {ticker:'MARKET PULSE',tickerAria:'Riviera Maya live city price snapshots',stamp:'PULSE SNAPSHOT',last:'LAST PULSE SNAPSHOT',connecting:'PULSE · CONNECTING',loading:'Loading Pulse data',sample:'Recent price sample',limited:'Price sample limited',coverage:'Price coverage',dev:'developments',regional:'Riviera Maya · all markets',active:'active developments',priced:'with current prices',history:'with price history',select:'Select a city above for a focused outlook.',open:'Open market data →',outlook:'city outlook',noPrice:'No reliable price sample',count:'developments priced',noSnapshot:'No current Pulse snapshot for this city.',refreshing:'Weekly city brief is refreshing; Pulse observations are shown separately.',price:'Pulse price snapshot for this area.',explore:'Explore',general:'general',bed:'bedroom',beds:'bedrooms',median:'median'};
  const UNITS = {general:C.general,studio:es?'estudio':'studio','1_bed':'1 '+C.bed,'2_bed':'2 '+C.beds,'3_bed':'3 '+C.beds,'4_bed':'4 '+C.beds,penthouse:es?'penthouse':'penthouse',villa:es?'villa':'villa'};
  const API='https://static.casamigo.net/api/news/home-market-desk', KEY='casamigo-home-market-desk-v1', MAX_AGE=86400000;
  const $=s=>document.querySelector(s), fmt=n=>Number.isFinite(Number(n))?new Intl.NumberFormat(es?'es-MX':'en-US',{maximumFractionDigits:0}).format(Number(n)):'—';
  const norm=s=>String(s||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().trim().replace(/[^a-z0-9]+/g,'-').replace(/^-|-$/g,'');
  const time=s=>s&&Number.isFinite(Date.parse(s))?new Intl.DateTimeFormat(es?'es-MX':'en-US',{timeZone:'UTC',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit',timeZoneName:'short'}).format(new Date(s)):'—';
  let data=null,busy=false;
  function cache(){try{const x=JSON.parse(localStorage.getItem(KEY)||'null');return x?.desk?.schema_version===1&&Array.isArray(x.desk.cities)&&Date.now()-x.saved_at<=MAX_AGE?x.desk:null}catch(_){return null}}
  function best(city){const currency=/\bMXN\b/i.test($('.prefs-pill-btn')?.textContent||'')?'MXN':'USD',rows=(city?.pulse_metrics||[]).filter(x=>x&&x.median_price_sqm!=null&&Number(x.development_count)>0);rows.sort((a,b)=>((b.unit_type==='1_bed'?4:0)+(b.currency===currency?2:0)+(Number(b.development_count)||0)/100)-((a.unit_type==='1_bed'?4:0)+(a.currency===currency?2:0)+(Number(a.development_count)||0)/100));return rows[0]||null}
  function selected(){const s=$('#field-Location'),v=s?.value||'',label=s?.selectedOptions?.[0]?.textContent||v,k=norm(v);if(!k||/^(all|any|select|choose|all-locations|all-cities)$/.test(k))return null;return data.cities.find(x=>norm(x.slug)===k||norm(x.city)===k||norm(x.city)===norm(label))||{city:label,slug:k,brief_status:'not_in_pulse',pulse_metrics:[]}}
  function render(stale=false){const asof=$('[data-properties-pulse-asof]');if(asof)asof.textContent=data?`${stale?C.last:C.stamp} · ${time(data.pulse_as_of)}`:C.connecting;document.querySelectorAll('[data-pulse-city]').forEach(el=>{const city=data?.cities.find(x=>x.slug===el.dataset.pulseCity),value=el.querySelector('[data-pulse-city-value]'),sample=el.querySelector('[data-pulse-city-sample]');if(!value)return;const m=best(city);value.textContent=m?`${UNITS[m.unit_type]||C.general} · ${fmt(m.median_price_sqm)} ${m.currency}/m² · n=${fmt(m.development_count)}`:city?.brief_status==='current'&&city.pricing_coverage?.total?`${C.coverage} ${fmt(city.pricing_coverage.priced)}/${fmt(city.pricing_coverage.total)} ${C.dev}`:city?C.limited:C.loading;if(sample)sample.textContent=m?`n=${fmt(m.development_count)} ${C.dev}`:C.sample;if(city&&el instanceof HTMLAnchorElement)el.href=`${es?'/es':''}/cities/${encodeURIComponent(city.slug)}`});const ticker=$('.properties-pulse-ticker');if(ticker){ticker.setAttribute('aria-label',C.tickerAria);const h=ticker.querySelector('[data-pulse-ticker-label]');if(h)h.textContent=C.ticker}const a=$('[data-pulse-widget-asof]'),title=$('[data-pulse-widget-title]'),main=$('[data-pulse-widget-main]'),detail=$('[data-pulse-widget-detail]'),note=$('[data-pulse-widget-note]'),link=$('[data-pulse-widget-link]');if(a)a.textContent=`${C.stamp} · ${time(data?.pulse_as_of)}`;if(!title)return;if(!data){title.textContent=C.regional;if(main)main.textContent=C.connecting;if(detail)detail.textContent='';if(note)note.textContent=C.loading;if(link){link.textContent=C.open;link.href=es?'/es/pulse':'/pulse'}return}const city=selected(),m=best(city);if(!city){title.textContent=C.regional;if(main)main.textContent=`${fmt(data.regional?.active_developments)} ${C.active}`;if(detail)detail.textContent=`${fmt(data.regional?.priced_developments)} ${C.priced} · ${fmt(data.regional?.history_developments)} ${C.history}`;if(note)note.textContent=C.select;if(link){link.textContent=C.open;link.href=es?'/es/pulse':'/pulse'}return}title.textContent=`${city.city} · ${C.outlook}`;if(main)main.textContent=m?`${fmt(m.median_price_sqm)} ${m.currency}/m²`:city.pricing_coverage?.total&&city.brief_status==='current'?`${fmt(city.pricing_coverage.percent)}% ${C.priced}`:C.noPrice;if(detail)detail.textContent=m?`${UNITS[m.unit_type]||C.general} ${C.median} · n=${fmt(m.development_count)} ${C.dev}`:city.brief_status==='current'&&city.pricing_coverage?.total?`${fmt(city.pricing_coverage.priced)}/${fmt(city.pricing_coverage.total)} ${C.count}`:C.noPrice;if(note)note.textContent=city.brief_status==='refresh_failed'?C.refreshing:city.brief_status==='current'?C.price:C.noSnapshot;if(link){link.textContent=`${C.explore} ${city.city} →`;link.href=`${es?'/es':''}/cities/${encodeURIComponent(city.slug)}`}}
  async function refresh(){if(busy||document.visibilityState==='hidden')return;busy=true;try{const r=await fetch(API,{credentials:'omit',cache:'no-store'}),fresh=await r.json();if(!r.ok||fresh?.schema_version!==1||!Array.isArray(fresh.cities))throw Error('Pulse unavailable');data=fresh;try{localStorage.setItem(KEY,JSON.stringify({saved_at:Date.now(),desk:fresh}))}catch(_){}render(false)}catch(_){if(!data)data=cache();render(true)}finally{busy=false}}
  function init(){data=cache();render(true);$('#wf-form-Fitler-Form')?.addEventListener('change',e=>{if(e.target?.id==='field-Location'&&data)render(false)});refresh();setInterval(refresh,300000);document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')refresh()})}
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init,{once:true});else init();
})();
})();
