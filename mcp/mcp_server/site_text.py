"""Per-site listing copy frozen against a canonical brief and fact subset."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import db, llm_chain

WRITER_VERSION = "2026-12-22"
_FACT_KEYS = (
    "developer", "propertyTypes", "townSlug", "neighbourhoodSlug", "propertyDetails",
    "bedroomsMin", "bedroomsMax", "bathrooms", "sizeM2Min", "sizeM2Max",
    "lotAreaM2Min", "lotAreaM2Max", "totalUnits", "unitTypes", "amenities",
)
_TEXT_FIELDS = ("summary", "brief")
_BANNED = re.compile(
    r"\b(?:presale|pre-sale|resale|preventa|reventa|sold|vendid\w*|available|"
    r"disponible\w*|delivery|handover|entrega\w*|yield|rendimiento\w*|roi|"
    r"plusval[ií]a|appreciation|investment|inversi[oó]n|luxury|lujo|paradise|"
    r"para[ií]so|exclusive|exclusivo\w*|unique|[uú]nico|dream|sue[ñn]o)\b",
    re.IGNORECASE,
)
_MARKER = re.compile(
    r"\$|US\$|\bUSD\b|\bMXN\b|\bpesos?\b|\bdollars?\b|\bd[oó]lares?\b|"
    r"/\s*m²|\bper\s+m2\b|\bpor\s+m2\b|%", re.IGNORECASE,
)
_NUMBER = re.compile(r"(?<![\w])\d(?:[\d.,]*\d)?(?![\w])")


def load_brief(site_id: str) -> dict:
    path = Path(__file__).resolve().parents[1] / "site_briefs" / f"{site_id}.json"
    try:
        brief = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"brief not found for site {site_id}") from exc
    if not isinstance(brief, dict) or brief.get("site_id") != site_id:
        raise ValueError(f"invalid brief for site {site_id}")
    return brief


def text_facts(facts: dict) -> dict:
    out = {key: facts.get(key) for key in _FACT_KEYS if facts.get(key) not in (None, "", [], {})}
    slug = out.get("townSlug")
    if isinstance(slug, str):
        words = slug.replace("-", " ").title().split()
        out["town"] = " ".join(w.lower() if w.lower() in {"del", "de", "la", "las", "los", "el"} and i else w
                               for i, w in enumerate(words))
    return out


def input_hash(name: str, facts_subset: dict, brief: dict) -> str:
    value = {"name": name, "facts": facts_subset, "brief": brief, "writer": WRITER_VERSION}
    if facts_subset.get("propertyDetails"):
        value["detail_writer"] = 3
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _numeric_value(text: str) -> float | None:
    s = text.replace(" ", "")
    if "," in s and "." in s:
        # Last separator is decimal; the other is grouping.
        decimal = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        tail = s.rsplit(sep, 1)[-1]
        if len(tail) == 3:  # grouping separator
            s = s.replace(sep, "")
        else:
            s = s.replace(sep, ".")
    try:
        return float(s)
    except ValueError:
        return None


def check_text(copy: dict, facts_subset: dict, name: str | None = None) -> list[str]:
    findings = []
    allowed = set()
    # Digits that are part of the listing's own name ("Casa 22") are supported.
    for match in _NUMBER.finditer(name or ""):
        number = _numeric_value(match.group())
        if number is not None:
            allowed.add(number)
    def add_numbers(value):
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, (int, float)):
            allowed.add(float(value))
        elif isinstance(value, (list, tuple)):
            for item in value: add_numbers(item)
        elif isinstance(value, dict):
            for item in value.values(): add_numbers(item)
    add_numbers(facts_subset)
    for detail in facts_subset.get("propertyDetails", []):
        for locale in ("en", "es"):
            allowed.update(_numeric_value(n) for n in _NUMBER.findall(detail[locale]))
    if isinstance(copy, dict):
        for locale in ("en", "es"):
            block = copy.get(locale)
            for field in _TEXT_FIELDS:
                value = block.get(field) if isinstance(block, dict) else None
                label = f"{locale}.{field}"
                if not isinstance(value, str) or not value.strip():
                    findings.append(f"{label}: missing or empty text")
                    continue
                for match in _NUMBER.finditer(value):
                    number = _numeric_value(match.group())
                    if number is not None and number not in allowed:
                        findings.append(f"{label}: unsupported number {match.group()}")
                # A year in the listing's own name ("Spirit 1978") is the name,
                # not a date claim.
                unnamed = value.replace(name, " ") if name else value
                if re.search(r"\b(?:19|20)\d{2}\b", unnamed):
                    findings.append(f"{label}: year")
                if _MARKER.search(value):
                    findings.append(f"{label}: price or currency marker {_MARKER.search(value).group()!r}")
                for word in sorted({m.group() for m in _BANNED.finditer(value)}):
                    findings.append(f"{label}: banned word {word!r} (rephrase without it)")
                count = len(re.findall(r"\b[\wáéíóúüñ]+\b", value, re.IGNORECASE))
                low, high = (25, 180 + 20 * len(facts_subset.get("propertyDetails", []))) if field == "summary" else (10, 80)
                if not low <= count <= high:
                    findings.append(f"{label}: word count outside {low}-{high}")
    else:
        findings.append("copy: invalid object")
    return findings


def _connect(conn):
    if conn is not None:
        return conn
    db.init_db()
    return db.get_conn()


def _frozen_row(conn, slug, site_id, digest):
    return conn.execute(
        "SELECT copy_json FROM site_texts WHERE dev_slug=? AND site_id=? AND input_hash=?",
        (slug, site_id, digest),
    ).fetchone()


def frozen_site_text(slug: str, name: str, facts: dict, site_id: str, conn=None) -> dict | None:
    brief = load_brief(site_id)
    subset = text_facts(facts)
    row = _frozen_row(_connect(conn), slug, site_id, input_hash(name, subset, brief))
    return json.loads(row["copy_json"] if hasattr(row, "keys") else row[0]) if row else None


def write_site_text(slug: str, name: str, facts: dict, site_id: str, *, conn=None, chat=None) -> dict:
    conn = _connect(conn)
    brief = load_brief(site_id)
    subset = text_facts(facts)
    digest = input_hash(name, subset, brief)
    row = _frozen_row(conn, slug, site_id, digest)
    if row:
        return {"copy": json.loads(row["copy_json"] if hasattr(row, "keys") else row[0]),
                "reused": True, "findings": []}
    facts_json = {"name": name, **subset}
    instruction = (
        "Write listing text in English and Spanish natively (not a translation), using only these facts. "
        "Follow the brief sections and never rules. Summary paragraphs are separated by a blank line. "
        'Return ONLY JSON {"en":{"summary":"...","brief":"..."},"es":{"summary":"...","brief":"..."}}.\n'
        f"Brief JSON:\n{json.dumps(brief, ensure_ascii=False)}\nFacts JSON:\n{json.dumps(facts_json, ensure_ascii=False)}"
    )
    details = subset.get("propertyDetails", [])
    if details:
        instruction += (
            "\nFor this detailed record, override summary length and figure restrictions. "
            "Use as many short paragraphs as necessary. Convey every propertyDetails entry "
            "in BOTH summaries, merging overlaps without repetition. Keep dimensions, counts, "
            "connections, assignments, services and qualifiers. Distinguish present layout "
            "from possible changes. Lead with the home type, built area and location. "
            "Use complete sentences with subjects and finite verbs; no fragments. "
            "Use the property name and put its area before its type in English. "
            "State conversion potential once using can or puede and naming the room "
            "and what it can become. Prefer concrete verbs like opens onto or da a; drop "
            "promotional adverbs such as fluidly or easily. No filler or invented uses. "
            "For each locale include a "
            "coverage array alongside summary and brief: one exact contiguous excerpt from "
            "that summary per propertyDetails entry, in input order, proving it is covered.")
    messages = [{"role": "user", "content": instruction}]
    model = None
    result_text = None
    findings = []
    for attempt in range(2):
        if chat is not None:
            result_text = chat(messages)
        else:
            providers = llm_chain.chain()
            result, _ = llm_chain.chat(
                messages=messages,
                payload={"temperature": 0.3, "thinking": {"type": "disabled"},
                         "response_format": {"type": "json_object"}},
                providers=providers, purpose="site_text", ref=f"{site_id}:{digest[:12]}", dev_slug=slug)
            result_text = llm_chain.content_of(result)
            model = getattr(result, "model", None) or (result.get("model") if isinstance(result, dict) else None)
        try:
            cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", str(result_text), flags=re.I)
            raw = json.loads(cleaned)
            # Keep only the four strings the contract carries.
            parsed = {loc: {field: (raw.get(loc) or {}).get(field) for field in _TEXT_FIELDS}
                      for loc in ("en", "es")} if isinstance(raw, dict) else None
            findings = check_text(parsed, subset, name) if parsed else ["copy: invalid object"]
            if details and not findings:
                for loc in ("en", "es"):
                    coverage = raw[loc].get("coverage")
                    if (not isinstance(coverage, list) or len(coverage) != len(details)
                            or any(not isinstance(q, str) or not q.strip()
                                   or q not in parsed[loc]["summary"] for q in coverage)):
                        findings.append(f"{loc}: provide one verbatim summary excerpt per detail")
        except (ValueError, TypeError, AttributeError):
            parsed = None
            findings = ["copy: invalid JSON"]
        if parsed is not None and not findings:
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """INSERT INTO site_texts
                   (dev_slug,site_id,input_hash,writer_version,brief_version,copy_json,model,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (slug, site_id, digest, WRITER_VERSION, str(brief.get("version") or ""),
                 json.dumps(parsed, ensure_ascii=False, separators=(",", ":")), model, now))
            conn.commit()
            return {"copy": parsed, "reused": False, "findings": []}
        if attempt == 0:
            messages = [*messages, {"role": "assistant", "content": str(result_text)},
                        {"role": "user", "content": "Correct the full JSON output. Findings: "
                         + json.dumps(findings, ensure_ascii=False)}]
    return {"copy": None, "reused": False, "findings": findings}
