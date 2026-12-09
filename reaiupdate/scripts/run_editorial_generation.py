#!/usr/bin/env python3
"""Ask the editorial service for this week's article, from a pinned manifest.

The weekly lane used to run the local Editorial CLI, which read twelve URLs of
its own. It now does what every other caller does: composes one `manifest/1` at
the evidence provider for the tenant and project it already has, pins its digest
in the brief, and calls `POST /v1/generations` over HTTP. Delivery stays where it
was — the service's `wix_blog` adapter publishes and reads back — so this script
never writes to the site itself.

Two modes, and the cheap one is the proof:

    --preflight  compose the manifest, write the brief it *would* send, print the
                 digest, the pins and the gap list, and stop before
                 POST /v1/generations. No paid generation, no publishing.
    (default)    post the generation, poll it, write the envelope for the report.

One composition per assignment, not one per attempt: a brief that already pins a
digest is reused (a re-run of a held post is the same evidence, and the same
idempotency key with a different payload is a conflict on purpose). `--recompose`
asks for a new composition and is what a fresh week does.

The credential split follows the plan: one provider token for every tenant
(`EVIDENCE_PROVIDER_TOKEN`, the tenant travels in the body), and the service's
own bearer (`EDITORIAL_TOKEN`) for this lane, which the host configures. Neither
is read from a flag — an argument is visible to every process on the box.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:  # the lane's venv has it; the failure below is a code, not a traceback
    import httpx
except ImportError:  # pragma: no cover - exercised only by a broken venv
    httpx = None  # type: ignore[assignment]

DEFAULT_PROVIDER_URL = "https://evidence.weareheadless.com"
DEFAULT_EDITORIAL_URL = "http://127.0.0.1:8790"

# A generation is finished when it will not change on its own. `ready` and
# `awaiting_approval` are finished generations that did not publish, and they are
# reported as such rather than waited on forever.
TERMINAL = {"published", "ready", "awaiting_approval", "held", "failed", "cancelled"}


class LaneError(RuntimeError):
    """The lane cannot continue. `code` is stable; `message` says which call."""

    def __init__(self, code: str, message: str, *, status: int = 0) -> None:
        self.code = code
        self.message = message
        self.status = status
        super().__init__(f"{code}: {message}")


# -- HTTP --------------------------------------------------------------------


def _call(
    method: str,
    url: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    timeout: float = 60.0,
    code_prefix: str,
    what: str,
) -> dict[str, Any]:
    """One JSON call, with the failure named and never returned as {}.

    httpx rather than urllib on purpose: Cloudflare answers this host's WAF with
    `403 Error 1010` ("blocked ... based on your browser's signature") for
    urllib's TLS fingerprint, and a 403 that reads like an authorisation problem
    is exactly the kind of failure that would be debugged as a wrong token. The
    editorial service's own provider client uses httpx for the same reason.
    """
    if httpx is None:  # pragma: no cover - the lane's venv has httpx
        raise LaneError("lane_transport_missing", "the lane needs httpx to call the provider")
    headers = {
        "accept": "application/json",
        "authorization": f"Bearer {token}",
        "cache-control": "no-store",
    }
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.request(method, url, json=body, params=params, headers=headers)
    except httpx.TimeoutException as exc:
        raise LaneError(
            f"{code_prefix}_timeout", f"{what}: {method} {url} timed out after {timeout:g}s"
        ) from exc
    except httpx.HTTPError as exc:
        raise LaneError(
            f"{code_prefix}_unreachable", f"{what}: {method} {url} failed: {exc}"
        ) from exc
    if response.status_code >= 400:
        raise LaneError(
            f"{code_prefix}_refused",
            f"{what}: {method} {url} answered {response.status_code} "
            f"{_detail(response)}".strip(),
            status=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise LaneError(
            f"{code_prefix}_bad_response", f"{what}: the answer is not JSON"
        ) from exc
    if not isinstance(payload, dict):
        raise LaneError(f"{code_prefix}_bad_response", f"{what}: the answer is not an object")
    return payload


def _detail(response) -> str:
    """The provider's own ``error/1`` code and message, when it sent one."""
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200].strip()
    error = (payload or {}).get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return f"{error.get('code') or ''}: {error.get('message') or ''}".strip(": ")
    return json.dumps(payload)[:200]


# -- the manifest ------------------------------------------------------------


def manifest_request(
    brief: dict[str, Any], *, tenant: str, project: str, now: datetime
) -> dict[str, Any]:
    """The provider's frozen `manifest_request`, from the assignment.

    The commissioned topic is the scope: the city the lead story came from, the
    keyword the piece is measured on and the languages it publishes in. The
    assignment instant travels as the window's end — the route takes `createdAt`
    from its own clock, so it cannot be sent — and the same instant is what the
    brief's idempotency key already names.
    """
    metadata = brief.get("metadata") or {}
    topic = brief.get("topic") or {}
    topics: list[str] = []
    for candidate in (topic.get("primary_keyword"), topic.get("cluster")):
        value = str(candidate or "").strip()
        if value and value not in topics:
            topics.append(value)
    languages = [str(locale) for locale in (brief.get("locales") or ["en"])][:4] or ["en"]
    return {
        "schemaVersion": "manifest/1",
        "kind": "manifest_request",
        "tenantId": tenant,
        # The site is the platform's statement. This lane knows a tenant and a
        # project; naming a site it did not read would be a claim.
        "siteId": None,
        "projectId": project,
        "purpose": str(brief.get("deliverable") or "article"),
        "scope": {
            "market": None,
            "city": str(metadata.get("lead_city") or "").strip() or None,
            "topics": topics[:20],
            "languages": languages,
            "window": {
                "from": (now - timedelta(days=7)).astimezone(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "to": now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            },
        },
    }


def compose(
    request: dict[str, Any], *, provider_url: str, provider_token: str
) -> dict[str, str]:
    answer = _call(
        "POST",
        f"{provider_url.rstrip('/')}/v1/manifests",
        token=provider_token,
        body=request,
        timeout=120.0,
        code_prefix="provider",
        what="composing the manifest",
    )
    manifest_id = str(answer.get("id") or "")
    manifest_hash = str(answer.get("hash") or "")
    if not manifest_id or not manifest_hash.startswith("sha256:"):
        raise LaneError(
            "provider_bad_response",
            f"the provider composed a manifest but did not answer {{id, hash}}: {answer}",
        )
    return {"id": manifest_id, "hash": manifest_hash}


def read_post(*, post_id: str, editorial_url: str, editorial_token: str) -> dict[str, Any]:
    """Read one post with its artifacts, including their `sources`.

    The generation envelope carries each artifact's typed document but not the
    sources it rests on, because an envelope answers "what did this generation
    produce" and a source list is provenance. A destination that must resolve a
    citation needs the post view, and this is that one call — the same
    transport, error codes and backoff discipline as every other call here.
    """
    payload = _call(
        "GET",
        f"{editorial_url.rstrip('/')}/v1/posts/{quote(post_id, safe='')}",
        token=editorial_token,
        timeout=60.0,
        code_prefix="editorial",
        what=f"reading post {post_id}",
    )
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict):
        raise LaneError(
            "editorial_bad_response",
            f"post {post_id} answered no artifacts object",
        )
    return payload


def read_manifest(*, tenant: str, manifest_hash: str, provider_url: str, provider_token: str) -> dict[str, Any]:
    document = _call(
        "GET",
        f"{provider_url.rstrip('/')}/v1/manifests/{quote(manifest_hash, safe='')}",
        token=provider_token,
        params={"tenantId": tenant},
        timeout=60.0,
        code_prefix="provider",
        what=f"reading manifest {manifest_hash}",
    )
    if str(document.get("hash") or "") != manifest_hash:
        raise LaneError(
            "provider_bad_response",
            f"the provider served {document.get('hash')!r} for {manifest_hash!r}",
        )
    return document


def pin(brief: dict[str, Any], manifest_hash: str) -> int:
    """Pin the digest and drop the URLs the manifest now supplies.

    A brief may not name both (the service refuses it), and keeping twelve URLs
    next to a pinned manifest would be a second, contradictory statement about
    what the piece may quote. Returns how many URLs were dropped, so the run
    reports what it gave up instead of hiding it.
    """
    evidence = brief.setdefault("evidence", {})
    dropped = len(evidence.get("source_urls") or [])
    evidence.pop("source_urls", None)
    evidence.pop("bundle_path", None)
    evidence["manifest_hash"] = manifest_hash
    return dropped


def summary_of(document: dict[str, Any]) -> dict[str, Any]:
    passages = [row for row in document.get("passages") or [] if isinstance(row, dict)]
    withheld = sum(1 for row in passages if row.get("internalUseOnly"))
    sources = {str(row.get("sourceId") or "") for row in passages if row.get("sourceId")}
    expires_at = str(document.get("expiresAt") or "")
    return {
        "manifest": {
            "id": document.get("id"),
            "hash": document.get("hash"),
            "createdAt": document.get("createdAt"),
            "expiresAt": expires_at,
        },
        "pins": document.get("pins") or {},
        "gaps": document.get("gaps") or [],
        "passages": len(passages),
        "sources": len(sources - {""}),
        "internal_withheld": withheld,
        "expired": _expired(expires_at),
    }


def _expired(value: str) -> bool:
    if not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed <= datetime.now(timezone.utc)


# -- the generation ----------------------------------------------------------


def generate(
    brief: dict[str, Any],
    *,
    editorial_url: str,
    editorial_token: str,
    poll_seconds: float,
    timeout_seconds: float,
) -> dict[str, Any]:
    envelope = _call(
        "POST",
        f"{editorial_url.rstrip('/')}/v1/generations",
        token=editorial_token,
        body=brief,
        timeout=60.0,
        code_prefix="editorial",
        what="creating the generation",
    )
    request_id = str(envelope.get("requestId") or "")
    if not request_id:
        raise LaneError("editorial_bad_response", "the service did not answer a requestId")
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    while str(envelope.get("state") or "") not in TERMINAL:
        if time.monotonic() > deadline:
            raise LaneError(
                "editorial_timeout",
                f"generation {request_id} was still {envelope.get('state')!r} after "
                f"{timeout_seconds:g}s",
            )
        time.sleep(max(0.1, poll_seconds))
        envelope = _call(
            "GET",
            f"{editorial_url.rstrip('/')}/v1/generations/{quote(request_id, safe='')}",
            token=editorial_token,
            timeout=60.0,
            code_prefix="editorial",
            what=f"reading generation {request_id}",
        )
    return envelope


def _failure_envelope(error: LaneError) -> dict[str, Any]:
    """A report the monitor can read, when the lane never got an envelope."""
    return {
        "schemaVersion": "generation/1",
        "state": "failed",
        "outcome": "failed",
        "artifactsAvailable": False,
        "artifacts": [],
        "evidence": {},
        "evidenceSource": None,
        "delivery": {},
        "error": str(error),
    }


# -- the lane ----------------------------------------------------------------


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brief", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=None, help="where the envelope is written")
    parser.add_argument("--preflight", action="store_true", help="compose and stop")
    parser.add_argument("--recompose", action="store_true", help="compose even if the brief pins one")
    parser.add_argument("--tenant", default="", help="override the brief's tenant (disposable runs)")
    parser.add_argument("--project", default=os.getenv("CRAWLSEO_PROJECT_ID", ""))
    parser.add_argument("--destination-adapter", default="", help="override the adapter (sandbox runs)")
    parser.add_argument("--provider-url", default=os.getenv("EVIDENCE_PROVIDER_URL", DEFAULT_PROVIDER_URL))
    parser.add_argument("--editorial-url", default=os.getenv("EDITORIAL_URL", DEFAULT_EDITORIAL_URL))
    parser.add_argument("--poll-seconds", type=float, default=15.0)
    parser.add_argument("--timeout-seconds", type=float, default=0.0)
    args = parser.parse_args(argv)

    output = args.output or args.brief.parent / "weekly_run.json"
    provider_token = os.getenv("EVIDENCE_PROVIDER_TOKEN", "").strip()
    editorial_token = os.getenv("EDITORIAL_TOKEN", "").strip()
    now = datetime.now(timezone.utc)

    try:
        brief = json.loads(args.brief.read_text(encoding="utf-8"))
        if args.tenant:
            # A disposable run says so in the brief, so the document matches the
            # tenant it was composed for instead of claiming another one.
            brief["tenant"] = args.tenant
        if args.destination_adapter:
            brief.setdefault("destination", {})["adapter"] = args.destination_adapter
        tenant = str(brief.get("tenant") or "")
        if not tenant:
            raise LaneError("lane_invalid_brief", "the brief names no tenant")
        project = (args.project or "").strip()
        if not project:
            raise LaneError(
                "lane_project_missing",
                "a manifest is composed for one project; set CRAWLSEO_PROJECT_ID or --project",
            )
        if not provider_token:
            raise LaneError(
                "lane_provider_missing",
                "EVIDENCE_PROVIDER_TOKEN is not set, so no manifest can be composed",
            )
        if not args.preflight and not editorial_token:
            # Asked before anything is composed: a run that cannot reach the
            # service must not leave a composition behind that looks like work.
            raise LaneError(
                "lane_editorial_missing",
                "EDITORIAL_TOKEN is not set, so the generation cannot be requested",
            )

        pinned = str((brief.get("evidence") or {}).get("manifest_hash") or "")
        if pinned and not args.recompose:
            # One composition per assignment. A re-run of a held post keeps the
            # evidence it was commissioned with — and the brief's idempotency key
            # still names the same request instead of conflicting with it.
            document = read_manifest(
                tenant=tenant,
                manifest_hash=pinned,
                provider_url=args.provider_url,
                provider_token=provider_token,
            )
            composed = {"id": document.get("id"), "hash": pinned, "reused": True}
        else:
            request = manifest_request(brief, tenant=tenant, project=project, now=now)
            pinned_pair = compose(
                request, provider_url=args.provider_url, provider_token=provider_token
            )
            document = read_manifest(
                tenant=tenant,
                manifest_hash=pinned_pair["hash"],
                provider_url=args.provider_url,
                provider_token=provider_token,
            )
            composed = {**pinned_pair, "reused": False}

        dropped = pin(brief, str(document.get("hash") or pinned))
        _write(args.brief, brief)
        report = {
            "mode": "preflight" if args.preflight else "generation",
            "tenant": tenant,
            "project": project,
            "brief": str(args.brief),
            **summary_of(document),
            "dropped_source_urls": dropped,
            "composed": composed,
        }

        if args.preflight:
            # Stop before POST /v1/generations: no paid generation, no publish.
            report["would_post_to"] = f"{args.editorial_url.rstrip('/')}/v1/generations"
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0

        timeout = args.timeout_seconds
        if timeout <= 0:
            policy = brief.get("policy") or {}
            deadline = float(policy.get("deadline_seconds") or 900)
            timeout = deadline * max(1, len(brief.get("locales") or ["en"])) + 300
        envelope = generate(
            brief,
            editorial_url=args.editorial_url,
            editorial_token=editorial_token,
            poll_seconds=args.poll_seconds,
            timeout_seconds=timeout,
        )
        _write(output, envelope)
        report.update(
            {
                "post_id": envelope.get("requestId"),
                "state": envelope.get("state"),
                "outcome": envelope.get("outcome"),
                "evidence": (envelope.get("evidence") or {}).get("status"),
                "delivery": (envelope.get("delivery") or {}).get("state"),
                "next_actions": envelope.get("nextActions") or [],
                "envelope": str(output),
            }
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if envelope.get("error"):
            print(f"error: {envelope['error']}", file=sys.stderr)
        return 0 if envelope.get("state") == "published" else 1

    except LaneError as exc:
        if not args.preflight:
            # A preflight is not a run: it must not leave a failed report behind
            # for the health monitor to read.
            _write(output, _failure_envelope(exc))
        print(json.dumps({"mode": "preflight" if args.preflight else "generation",
                          "error": str(exc)}, ensure_ascii=False, indent=2))
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
