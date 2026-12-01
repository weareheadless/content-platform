"""Wix Blog REST adapter. This module does not call Webflow APIs or publish the site."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from dotenv import load_dotenv

from .errors import WeeklyArticleError

REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")
BLOG_COLLECTION = "Blog/Posts"
POST_PAGE_SIZE = 100
POST_MAX_PAGES = 20
POST_MAX_INVENTORY = POST_PAGE_SIZE * POST_MAX_PAGES


def post_fingerprint(post: Mapping[str, Any]) -> str:
    identity = {
        key: post.get(key) for key in (
            "id", "title", "excerpt", "slug", "firstPublishedDate", "lastPublishedDate",
            "contentText", "richContent", "seoData", "categoryIds", "tagIds", "heroImage",
            "hasUnpublishedChanges",
        )
    }
    payload = json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def draft_fingerprint(draft: Mapping[str, Any]) -> str:
    identity = {
        key: draft.get(key) for key in (
            "id", "title", "excerpt", "seoSlug", "editedDate", "richContent",
            "seoData", "categoryIds", "tagIds", "heroImage", "hasUnpublishedChanges",
        )
    }
    payload = json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def seo_metadata(post: Mapping[str, Any]) -> tuple[str, str]:
    tags = ((post.get("seoData") or {}).get("tags") or [])
    title = ""
    description = ""
    for tag in tags:
        if not isinstance(tag, Mapping):
            continue
        if tag.get("type") == "title":
            title = str(tag.get("children") or "")
        elif tag.get("type") == "meta" and ((tag.get("props") or {}).get("name") == "description"):
            description = str((tag.get("props") or {}).get("content") or "")
    return title, description


def _tag_slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(label or "").casefold()).strip("-")


def _utm(url: str, source: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({"utm_source": "casamigo", "utm_medium": "referral"})
    return urlunparse(parsed._replace(query=urlencode(query)))


def _post_url(post: Mapping[str, Any]) -> str | None:
    value = post.get("url") or {}
    if isinstance(value, Mapping):
        base = str(value.get("base") or "https://www.susimacdonald.com").strip()
        path = str(value.get("path") or "").strip()
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        return base.rstrip("/") + ("/" + path.lstrip("/") if path else "")
    return str(value) if value else None


class WixBlogApi:
    """Small, explicit adapter for the Susi MacDonald Wix Blog REST APIs."""

    def __init__(self, *, api_key=None, site_id=None, session=None, api_base=None):
        self.api_key = api_key or os.getenv("WIX_API_KEY")
        # The site to read and write. `WIX_SITE_ID` is the Editor project, which
        # is legacy: the public site reads its blog from the Headless project
        # (`WIX_CMS_SITE_ID`). A post written to the Editor project therefore
        # never reaches the live site — the 2026-11 posts existed in the Editor
        # blog and 404'd on www.susimacdonald.com while their Headless twins
        # served the page. Prefer the CMS project, and fall back to the old id
        # only on a host that has not been given one yet.
        self.site_id = (
            site_id
            or os.getenv("WIX_CMS_SITE_ID")
            or os.getenv("WIX_SITE_ID")
        )
        self.api_base = (api_base or os.getenv("WIX_API_BASE") or "https://www.wixapis.com").rstrip("/")
        self.session = session or requests.Session()
        if not self.api_key or not self.site_id:
            raise WeeklyArticleError("Wix Blog API key and site ID are required")
        self.headers = {"Authorization": self.api_key, "wix-site-id": self.site_id,
                        "Content-Type": "application/json"}

    def request(self, method, path, *, params=None, payload=None):
        try:
            response = self.session.request(method, self.api_base + path, headers=self.headers,
                                            params=params, json=payload, timeout=40)
        except requests.RequestException as exc:
            raise WeeklyArticleError(f"Wix Blog request failed ({type(exc).__name__})") from exc
        if response.status_code >= 400:
            raise WeeklyArticleError(f"Wix Blog API returned HTTP {response.status_code}")
        try:
            return response.json() if response.content else {}
        except ValueError as exc:
            raise WeeklyArticleError("Wix Blog returned an unreadable response") from exc

    def _list_cursor_pages(self, path: str, collection_key: str, *, fieldsets=None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor = None
        for _page_index in range(POST_MAX_PAGES):
            paging = {"limit": POST_PAGE_SIZE}
            if cursor:
                paging["cursor"] = cursor
            response = self.request(
                "POST", path,
                payload={"query": {"cursorPaging": paging}, "fieldsets": fieldsets or []},
            )
            page_rows = response.get(collection_key)
            if not isinstance(page_rows, list):
                raise WeeklyArticleError(f"Wix Blog {collection_key} inventory had an invalid response")
            rows.extend(row for row in page_rows if isinstance(row, dict))
            if len(rows) > POST_MAX_INVENTORY:
                raise WeeklyArticleError("Wix Blog inventory exceeded the safe pagination limit")
            metadata = response.get("pagingMetadata") or {}
            next_cursor = (metadata.get("cursors") or {}).get("next")
            if not metadata.get("hasNext"):
                return rows
            if not isinstance(next_cursor, str) or not next_cursor:
                raise WeeklyArticleError("Wix Blog pagination reports more records without a next cursor")
            cursor = next_cursor
        raise WeeklyArticleError("Wix Blog inventory is incomplete; pagination limit reached")

    def list_published_posts(self) -> list[dict[str, Any]]:
        """Read the complete published Blog inventory from Wix's Posts API."""
        return self._list_cursor_pages("/v3/posts/query", "posts", fieldsets=["SEO", "URL"])

    def list_draft_posts(self) -> list[dict[str, Any]]:
        """Include drafts in coverage checks; unpublished editorial work is never treated as live."""
        return self._list_cursor_pages("/blog/v3/draft-posts/query", "draftPosts")

    def get_post(self, post_id: str) -> dict[str, Any]:
        if not post_id:
            raise WeeklyArticleError("Wix Blog post ID is required")
        fields = ["CONTENT_TEXT", "RICH_CONTENT", "SEO", "URL"]
        response = self.request("GET", f"/v3/posts/{post_id}", params=[("fieldsets", value) for value in fields])
        post = response.get("post")
        if not isinstance(post, dict) or str(post.get("id") or "") != str(post_id):
            raise WeeklyArticleError("Wix Blog post readback did not match the requested post ID")
        return post

    def get_post_summary(self, post_id: str) -> dict[str, Any]:
        if not post_id:
            raise WeeklyArticleError("Wix Blog post ID is required")
        response = self.request("GET", f"/v3/posts/{post_id}", params=[("fieldsets", "CONTENT_TEXT")])
        post = response.get("post")
        if not isinstance(post, dict) or str(post.get("id") or "") != str(post_id):
            raise WeeklyArticleError("Wix Blog content summary did not match the requested post ID")
        return post

    def get_draft_post(self, draft_id: str) -> dict[str, Any]:
        if not draft_id:
            raise WeeklyArticleError("Wix Blog draft ID is required")
        response = self.request("GET", f"/blog/v3/draft-posts/{draft_id}",
                                params=[("fieldsets", "RICH_CONTENT")])
        draft = response.get("draftPost")
        if not isinstance(draft, dict) or str(draft.get("id") or "") != str(draft_id):
            raise WeeklyArticleError("Wix Blog draft readback did not match the requested draft ID")
        return draft

    def categories(self) -> list[dict[str, Any]]:
        return self.request("GET", "/blog/v3/categories",
                            params={"language": "en", "paging.limit": 100}).get("categories") or []

    def tags(self) -> list[dict[str, Any]]:
        return self.request("GET", "/blog/v3/tags",
                            params={"language": "en", "paging.limit": 100}).get("tags") or []

    def create_tag(self, label: str) -> dict[str, Any]:
        response = self.request("POST", "/blog/v3/tags", payload={
            "label": label, "language": "en", "slug": _tag_slug(label),
        })
        tag = response.get("tag")
        if not isinstance(tag, dict) or not tag.get("id"):
            raise WeeklyArticleError(f"Wix did not return the created blog tag {label}")
        return tag

    def author_member_id(self, nickname="Susi MacDonald") -> str:
        response = self.request("GET", "/members/v1/members", params={
            "fieldsets": "PUBLIC", "paging.limit": 100,
        })
        matches = [member for member in response.get("members") or []
                   if str((member.get("profile") or {}).get("nickname") or "").casefold() == nickname.casefold()]
        if len(matches) != 1 or not matches[0].get("id"):
            raise WeeklyArticleError(f"Wix Blog author member {nickname!r} is missing or ambiguous")
        return str(matches[0]["id"])

    def existing_slug(self, slug: str) -> bool:
        response = self.request("POST", "/wix-data/v2/items/query", payload={
            "dataCollectionId": BLOG_COLLECTION,
            "query": {"filter": {"slug": slug}, "paging": {"limit": 1, "offset": 0}},
            "publishPluginOptions": {"includeDraftItems": True},
        })
        return bool(response.get("dataItems"))

    def published_slug(self, slug: str) -> bool:
        return any(str(post.get("slug") or "") == slug for post in self.list_published_posts())

    def import_image(self, photo: Mapping[str, Any], article_slug: str) -> dict[str, Any]:
        photo_url = str(photo["urls"]["regular"])
        parsed = urlparse(photo_url)
        if parsed.hostname != "images.unsplash.com":
            raise WeeklyArticleError("Unsplash returned an unexpected image host")
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query.update({"w": "1600", "q": "85", "fit": "max", "fm": "jpg"})
        import_url = urlunparse(parsed._replace(query=urlencode(query)))
        response = self.request("POST", "/site-media/v1/files/import", payload={
            "url": import_url, "mediaType": "IMAGE", "mimeType": "image/jpeg",
            "displayName": f"{article_slug}-cover.jpg", "private": False,
            "labels": ["Unsplash", "Weekly Market Intelligence"],
        })
        file = response.get("file") or {}
        if not file.get("id"):
            raise WeeklyArticleError("Wix image import returned no media ID")
        user = photo.get("user") or {}
        return {
            "media_id": str(file["id"]), "url": str(file.get("url") or import_url),
            "width": int(photo.get("width") or 1600), "height": int(photo.get("height") or 900),
            "alt_text": str(photo.get("alt_description") or photo.get("description")
                             or "Coastal real estate and landscape in the Riviera Maya"),
            "photographer": str(user.get("name") or "Unsplash contributor"),
            "photographer_url": _utm(str((user.get("links") or {}).get("html")
                                           or photo["links"]["html"]), "photographer-portfolio"),
            "photo_url": _utm(str(photo["links"]["html"]), "photo-page"),
        }

    def create_and_publish(self, draft: dict[str, Any], slug: str) -> dict[str, Any]:
        if self.existing_slug(slug):
            if self.published_slug(slug):
                return {"status": "already_exists", "slug": slug, "verified": True}
            raise WeeklyArticleError(
                f"an unpublished Wix Blog draft already uses slug {slug}; resolve it before retrying"
            )
        response = self.request("POST", "/blog/v3/draft-posts", payload={
            "draftPost": draft, "publish": False,
        })
        created = response.get("draftPost") or {}
        draft_id = created.get("id") or created.get("_id") or response.get("postId")
        if not draft_id:
            raise WeeklyArticleError("Wix Blog create-draft returned no draft ID")
        staged = self.get_draft_post(str(draft_id))
        if (staged.get("title") != draft.get("title")
                or str(staged.get("seoSlug") or "") != slug
                or not (staged.get("richContent") or {}).get("nodes")):
            raise WeeklyArticleError("new Wix Blog draft did not pass readback before publish")
        published = self.publish_draft(str(draft_id))
        post_id = str(published["post_id"])
        matches = [post for post in self.list_published_posts() if post.get("slug") == slug]
        if len(matches) != 1:
            raise WeeklyArticleError("published Blog Post was not uniquely found on readback")
        if str(matches[0].get("id") or "") != post_id:
            raise WeeklyArticleError("published Blog Post ID did not match Wix's publish response")
        saved = self.get_post(post_id)
        if saved.get("title") != draft["title"]:
            raise WeeklyArticleError("published Blog Post title did not match readback")
        if saved.get("slug") != slug or not saved.get("firstPublishedDate"):
            raise WeeklyArticleError("published Blog Post slug/date identity did not match readback")
        if not (saved.get("richContent") or {}).get("nodes"):
            raise WeeklyArticleError("published Blog Post rich content is missing on readback")
        saved_title, saved_description = seo_metadata(saved)
        requested_seo = draft.get("seoData") or {}
        requested_title = next((tag.get("children") for tag in requested_seo.get("tags", [])
                                if tag.get("type") == "title"), None)
        requested_description = next((tag.get("props", {}).get("content") for tag in requested_seo.get("tags", [])
                                       if tag.get("type") == "meta"
                                       and tag.get("props", {}).get("name") == "description"), None)
        if requested_title and saved_title != requested_title:
            raise WeeklyArticleError("published Blog Post SEO title did not match readback")
        if requested_description and saved_description != requested_description:
            raise WeeklyArticleError("published Blog Post SEO description did not match readback")
        return {"status": "published_new", "post_id": post_id, "draft_id": str(draft_id),
                "slug": slug, "url": _post_url(saved), "verified": True, "title": saved.get("title")}

    def publish_draft(self, draft_id: str) -> dict[str, Any]:
        if not draft_id:
            raise WeeklyArticleError("Wix Blog draft ID is required for publication")
        response = self.request("POST", f"/blog/v3/draft-posts/{draft_id}/publish")
        post_id = response.get("postId")
        if not isinstance(post_id, str) or not post_id:
            raise WeeklyArticleError("Wix Blog draft publish returned no published post ID")
        return {"post_id": post_id}

    def create_as_draft(self, draft: dict[str, Any], slug: str) -> dict[str, Any]:
        if self.existing_slug(slug):
            if self.published_slug(slug):
                return {"status": "already_exists", "slug": slug, "verified": True}
            raise WeeklyArticleError(
                f"an unpublished Wix Blog draft already uses slug {slug}; review it instead of duplicating it"
            )
        response = self.request("POST", "/blog/v3/draft-posts", payload={
            "draftPost": draft, "publish": False,
        })
        created = response.get("draftPost") or {}
        draft_id = str(created.get("id") or created.get("_id") or "")
        if not draft_id:
            raise WeeklyArticleError("Wix Blog create-draft returned no draft ID")
        saved = self.get_draft_post(draft_id)
        if (saved.get("title") != draft.get("title") or not saved.get("richContent")
                or str(saved.get("seoSlug") or "") != slug):
            raise WeeklyArticleError("Wix Blog draft did not pass readback")
        return {"status": "draft_created", "draft_id": draft_id,
                "slug": str(saved.get("seoSlug") or slug), "verified": True,
                "title": saved.get("title")}

    @staticmethod
    def _update_payload(draft: Mapping[str, Any], post: Mapping[str, Any], post_id: str) -> dict[str, Any]:
        payload = {
            "id": post_id, "title": draft["title"], "excerpt": draft["excerpt"],
            "featured": bool(post.get("featured")),
            "categoryIds": list(draft.get("categoryIds") or post.get("categoryIds") or []),
            "memberId": str(post.get("memberId") or draft.get("memberId") or ""),
            "hashtags": list(post.get("hashtags") or draft.get("hashtags") or []),
            "commentingEnabled": bool(post.get("commentingEnabled", True)),
            "tagIds": list(draft.get("tagIds") or post.get("tagIds") or []),
            "relatedPostIds": list(post.get("relatedPostIds") or []),
            "language": str(post.get("language") or "en"),
            "richContent": draft["richContent"],
            "seoData": draft.get("seoData") or post.get("seoData") or {},
            "seoSlug": str(post.get("slug") or ""),
        }
        if post.get("firstPublishedDate"):
            payload["firstPublishedDate"] = post["firstPublishedDate"]
        hero = draft.get("heroImage") or post.get("heroImage")
        if isinstance(hero, dict) and hero.get("id"):
            payload["heroImage"] = {"id": hero["id"], "url": hero.get("url", ""),
                                     "altText": hero.get("altText") or hero.get("alt_text") or ""}
        return payload

    def update_existing_post(self, post_id: str, draft: dict[str, Any], *, publish: bool,
                             expected_fingerprint: str) -> dict[str, Any]:
        before = self.get_post(post_id)
        if before.get("hasUnpublishedChanges"):
            raise WeeklyArticleError("target Wix Blog post already has unpublished changes; review it first")
        if post_fingerprint(before) != expected_fingerprint:
            raise WeeklyArticleError("target Wix Blog post changed during article research; refusing to overwrite")
        update = self._update_payload(draft, before, post_id)
        staged_response = self.request(
            "PATCH", f"/blog/v3/draft-posts/{post_id}",
            payload={"draftPost": update, "action": "UPDATE_PUBLICATION"},
        )
        staged = staged_response.get("draftPost") or {}
        staged_id = str(staged.get("id") or staged.get("_id") or "")
        if not staged_id:
            raise WeeklyArticleError("Wix did not return the staged publication-draft ID")
        if not publish:
            saved_draft = self.get_draft_post(staged_id)
            if (not saved_draft.get("richContent") or saved_draft.get("title") != draft["title"]
                    or str(saved_draft.get("seoSlug") or "") != str(before.get("slug") or "")):
                raise WeeklyArticleError("staged Wix Blog update did not pass draft readback")
            return {"status": "update_draft_created", "post_id": post_id,
                    "draft_id": staged_id, "slug": before.get("slug"), "verified": True}
        published = self.publish_draft(staged_id)
        published_id = str(published["post_id"])
        live = self.get_post(published_id)
        if (live.get("title") != draft["title"] or live.get("slug") != before.get("slug")
                or live.get("firstPublishedDate") != before.get("firstPublishedDate")
                or live.get("hasUnpublishedChanges") or not (live.get("richContent") or {}).get("nodes")):
            raise WeeklyArticleError("published Wix Blog update failed identity/content readback")
        saved_title, saved_description = seo_metadata(live)
        requested_seo = draft.get("seoData") or {}
        requested_title = next((tag.get("children") for tag in requested_seo.get("tags", [])
                                if tag.get("type") == "title"), None)
        requested_description = next((tag.get("props", {}).get("content") for tag in requested_seo.get("tags", [])
                                       if tag.get("type") == "meta"
                                       and tag.get("props", {}).get("name") == "description"), None)
        if ((requested_title and saved_title != requested_title)
                or (requested_description and saved_description != requested_description)):
            raise WeeklyArticleError("published Wix Blog update SEO metadata did not match readback")
        return {"status": "updated_existing", "post_id": published_id,
                "original_post_id": post_id, "draft_id": staged_id,
                "slug": live.get("slug"), "url": _post_url(live), "verified": True}

    @staticmethod
    def _unpublished_draft_payload(draft: Mapping[str, Any], current: Mapping[str, Any],
                                   draft_id: str) -> dict[str, Any]:
        payload = {
            "id": draft_id,
            "title": draft["title"], "excerpt": draft["excerpt"],
            "featured": bool(current.get("featured")),
            "categoryIds": list(draft.get("categoryIds") or current.get("categoryIds") or []),
            "memberId": str(current.get("memberId") or draft.get("memberId") or ""),
            "hashtags": list(current.get("hashtags") or draft.get("hashtags") or []),
            "commentingEnabled": bool(current.get("commentingEnabled", True)),
            "tagIds": list(draft.get("tagIds") or current.get("tagIds") or []),
            "relatedPostIds": list(current.get("relatedPostIds") or []),
            "language": str(current.get("language") or "en"),
            "richContent": draft["richContent"],
            "seoData": draft.get("seoData") or current.get("seoData") or {},
            "seoSlug": str(current.get("seoSlug") or draft.get("seoSlug") or ""),
        }
        hero = draft.get("heroImage") or current.get("heroImage")
        if isinstance(hero, Mapping) and hero.get("id"):
            payload["heroImage"] = {"id": hero["id"], "url": hero.get("url", ""),
                                    "altText": hero.get("altText") or ""}
        return payload

    def update_unpublished_draft(self, draft_id: str, draft: dict[str, Any], *, publish: bool,
                                 expected_fingerprint: str) -> dict[str, Any]:
        current = self.get_draft_post(draft_id)
        if draft_fingerprint(current) != expected_fingerprint:
            raise WeeklyArticleError("target Wix Blog draft changed during article research; refusing to overwrite")
        update = self._unpublished_draft_payload(draft, current, draft_id)
        response = self.request("PATCH", f"/blog/v3/draft-posts/{draft_id}",
                                payload={"draftPost": update, "action": "UPDATE"})
        saved = response.get("draftPost") or {}
        returned_id = str(saved.get("id") or saved.get("_id") or draft_id)
        saved = self.get_draft_post(returned_id)
        if (saved.get("title") != draft["title"]
                or str(saved.get("seoSlug") or "") != str(current.get("seoSlug") or "")
                or not (saved.get("richContent") or {}).get("nodes")):
            raise WeeklyArticleError("Wix Blog draft update failed readback")
        if not publish:
            return {"status": "draft_updated", "draft_id": returned_id,
                    "slug": saved.get("seoSlug"), "verified": True}
        published = self.publish_draft(returned_id)
        post_id = str(published["post_id"])
        live = self.get_post(post_id)
        if (live.get("title") != draft["title"] or live.get("slug") != current.get("seoSlug")
                or not live.get("firstPublishedDate") or live.get("hasUnpublishedChanges")
                or not (live.get("richContent") or {}).get("nodes")):
            raise WeeklyArticleError("published Wix Blog draft failed live post readback")
        return {"status": "published_new", "post_id": post_id,
                "source_draft_id": returned_id, "slug": live.get("slug"),
                "url": _post_url(live), "verified": True}
