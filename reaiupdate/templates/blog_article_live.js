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
