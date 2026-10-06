/* Development-specific news documents for Webflow property detail pages. */
(() => {
  "use strict";

  const root = document.querySelector("[data-casamigo-listing-news]");
  if (!root || root.dataset.newsMounted) return;
  root.dataset.newsMounted = "true";

  const slug = decodeURIComponent(location.pathname.replace(/\/+$/, "").split("/").pop() || "");
  const apiOrigin = root.dataset.apiOrigin || location.origin;
  const endpoint = new URL(`/api/news/listing/${encodeURIComponent(slug)}`, apiOrigin);
  endpoint.searchParams.set("limit", "30");
  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const safeUrl = value => {
    try {
      const url = new URL(value, location.href);
      return ["http:", "https:"].includes(url.protocol) ? url.href : "";
    } catch (_) { return ""; }
  };
  const formatDate = value => Number.isFinite(Date.parse(value || ""))
    ? new Date(value).toLocaleDateString(undefined, {timeZone: "UTC", year: "numeric", month: "short", day: "numeric"})
    : "Date unavailable";
  const richText = (target, markup) => {
    if (!markup) return false;
    const parsed = new DOMParser().parseFromString(String(markup), "text/html");
    const allowed = new Set(["P", "BR", "STRONG", "B", "EM", "I", "UL", "OL", "LI", "H2", "H3", "H4", "BLOCKQUOTE", "A", "IMG", "TABLE", "THEAD", "TBODY", "TR", "TH", "TD"]);
    const clone = node => {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent || "");
      if (node.nodeType !== Node.ELEMENT_NODE || ["SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "FORM", "SVG"].includes(node.tagName)) return document.createDocumentFragment();
      if (!allowed.has(node.tagName)) {
        const fragment = document.createDocumentFragment();
        [...node.childNodes].forEach(child => fragment.append(clone(child)));
        return fragment;
      }
      const out = document.createElement(node.tagName.toLowerCase());
      if (node.tagName === "A") {
        const href = safeUrl(node.getAttribute("href"));
        if (href) { out.href = href; out.target = "_blank"; out.rel = "noopener noreferrer"; }
      }
      if (node.tagName === "IMG") {
        const src = safeUrl(node.getAttribute("src"));
        if (!src) return document.createDocumentFragment();
        out.src = src; out.alt = (node.getAttribute("alt") || "").slice(0, 300); out.loading = "lazy";
      }
      [...node.childNodes].forEach(child => out.append(clone(child)));
      return out;
    };
    [...parsed.body.childNodes].forEach(child => target.append(clone(child)));
    return Boolean(target.childNodes.length);
  };

  function render(payload) {
    const items = Array.isArray(payload.items) ? payload.items : [];
    root.replaceChildren();
    const heading = el("header", null, "listing-news-heading");
    const title = el("h2", "Development updates");
    const status = el("span", "● LIVE", "listing-news-live");
    heading.append(title, status);
    root.append(heading, el("p", "Construction, pricing, inventory and promotions published for this development.", "listing-news-intro"));
    if (!items.length) {
      root.append(el("p", "No analyzed development updates have been published yet.", "listing-news-empty"));
      return;
    }
    const list = el("div", null, "listing-news-list");
    items.forEach(item => {
      const article = el("article", null, "listing-news-item");
      const meta = el("div", null, "listing-news-meta");
      meta.append(el("span", item.category || "Update", "listing-news-category"), el("time", formatDate(item.timestamp)));
      const h3 = el("h3", item.short_title || `${payload.listing} update`);
      const summary = el("p", item.twitter_summary || "An update was recorded for this development.", "listing-news-summary");
      article.append(meta, h3, summary);
      const details = el("details", null, "listing-news-document");
      details.append(el("summary", "Read the update document"));
      const body = el("div", null, "listing-news-document-body");
      richText(body, item.html_body);
      const pdf = safeUrl(item.pdf_url);
      if (pdf) {
        const preview = el("iframe", null, "listing-news-pdf");
        preview.src = pdf;
        preview.title = `${item.short_title || "Development update"} source document`;
        preview.loading = "lazy";
        preview.setAttribute("referrerpolicy", "no-referrer");
        body.append(preview);
        const open = el("a", "Open original PDF ↗");
        open.href = pdf; open.target = "_blank"; open.rel = "noopener noreferrer";
        body.append(open);
      }
      details.append(body);
      article.append(details);
      list.append(article);
    });
    root.append(list);
  }

  const refresh = async () => {
    try {
      const response = await fetch(endpoint, {credentials: "omit", cache: "no-store"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      render(await response.json());
    } catch (_) {
      if (!root.querySelector(".listing-news-error")) root.append(el("p", "Development updates are temporarily unavailable.", "listing-news-error"));
    }
  };
  refresh();
  window.setInterval(() => { if (document.visibilityState === "visible") refresh(); }, 60000);
})();
