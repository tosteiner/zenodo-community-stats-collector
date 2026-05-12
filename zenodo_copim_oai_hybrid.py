#!/usr/bin/env python3
"""
Hybrid Zenodo community exporter.

This script:
- Enumerates all records in a Zenodo community via OAI-PMH.
- Extracts the publication date from OAI-PMH metadata.
- Normalizes publication date to YYYY-MM-DD.
- Enriches each record with Zenodo REST API fields, including usage stats.
- Writes a CSV with:
    resource_type, title, url, doi, publication_date, views, downloads
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from sickle import Sickle
from sickle.iterator import OAIItemIterator


OAI_BASE = "https://zenodo.org/oai2d"
API_BASE = "https://zenodo.org/api/records"


def make_session(token: Optional[str] = None) -> requests.Session:
    session = requests.Session()
    retries = Retry(
        total=8,
        connect=5,
        read=5,
        status=8,
        backoff_factor=2.0,
        allowed_methods=frozenset(["GET"]),
        status_forcelist=[429, 500, 502, 503, 504],
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    headers = {
        "Accept": "application/json, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.8",
        "User-Agent": "zenodo-oai-hybrid-export/1.2 (+https://github.com/)",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    session.headers.update(headers)
    return session


def polite_sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def coalesce(*values: Any) -> Any:
    for v in values:
        if v not in (None, ""):
            return v
    return None


def nested_get(obj: Dict[str, Any], *path: str) -> Any:
    cur: Any = obj
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def first_str(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, dict):
                for key in ("date", "dateInformation", "value"):
                    nested = item.get(key)
                    if isinstance(nested, str) and nested.strip():
                        return nested.strip()
    return None


def normalize_date(date_str: Optional[str]) -> Optional[str]:
    """
    Normalize date-like strings to YYYY-MM-DD.

    Partial dates are resolved to the earliest representable date:
    - YYYY -> YYYY-01-01
    - YYYY-MM -> YYYY-MM-01
    """
    if not date_str:
        return None

    value = date_str.strip()
    if not value:
        return None

    embedded = re.search(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", value)
    if not embedded:
        return None

    candidate = embedded.group(0)

    try:
        dt = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d")
    except Exception:
        pass

    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", candidate)
    if m:
        return candidate

    m = re.match(r"^(\d{4})-(\d{2})$", candidate)
    if m:
        return f"{m.group(1)}-{m.group(2)}-01"

    m = re.match(r"^(\d{4})$", candidate)
    if m:
        return f"{m.group(1)}-01-01"

    return None


def parse_record_id_from_oai_identifier(identifier: str) -> Optional[str]:
    m = re.search(r"oai:zenodo\.org:(\d+)$", identifier or "")
    return m.group(1) if m else None


def parse_record_id_from_metadata(metadata: Dict[str, Any]) -> Optional[str]:
    identifiers = metadata.get("identifier", []) or []
    for value in identifiers:
        if not isinstance(value, str):
            continue
        m = re.search(r"/records/(\d+)$", value.rstrip("/"))
        if m:
            return m.group(1)
    return None


def parse_publication_date_from_oai_metadata(metadata: Dict[str, Any]) -> Optional[str]:
    candidates = [
        first_str(metadata.get("dates")),
        first_str(metadata.get("date")),
        first_str(metadata.get("available")),
        first_str(metadata.get("created")),
        first_str(metadata.get("publicationYear")),
    ]
    for candidate in candidates:
        normalized = normalize_date(candidate)
        if normalized:
            return normalized
    return None


def parse_publication_date_from_rest_record(record: Dict[str, Any]) -> Optional[str]:
    return normalize_date(coalesce(
        nested_get(record, "metadata", "publication_date"),
        nested_get(record, "metadata", "publication_date", "date"),
    ))


def iter_oai_record_ids_with_pubdate(
    community_set: str,
    metadata_prefix: str,
    pause_seconds: float,
) -> Iterable[Tuple[str, Optional[str]]]:
    sickle = Sickle(OAI_BASE)
    records: OAIItemIterator = sickle.ListRecords(
        metadataPrefix=metadata_prefix,
        set=community_set,
    )
    seen: Set[str] = set()
    count = 0

    for record in records:
        header = getattr(record, "header", None)
        if header is not None and getattr(header, "deleted", False):
            continue

        metadata = getattr(record, "metadata", {}) or {}
        record_id = None

        if header is not None:
            record_id = parse_record_id_from_oai_identifier(getattr(header, "identifier", ""))

        if not record_id:
            record_id = parse_record_id_from_metadata(metadata)

        if not record_id or record_id in seen:
            continue

        publication_date = parse_publication_date_from_oai_metadata(metadata)
        seen.add(record_id)
        count += 1

        if count % 25 == 0:
            print(f"[info] harvested {count} OAI record IDs so far", file=sys.stderr)

        yield record_id, publication_date

        if pause_seconds > 0:
            time.sleep(min(pause_seconds, 0.2))

    print(f"[info] harvested {count} unique OAI record IDs total", file=sys.stderr)


def get_json(session: requests.Session, url: str, params: Optional[Dict[str, Any]], pause_seconds: float) -> Dict[str, Any]:
    response = session.get(url, params=params or {}, timeout=60)

    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        wait_s = float(retry_after) if retry_after and retry_after.isdigit() else max(5.0, pause_seconds * 3)
        print(f"[warn] 429 from Zenodo; sleeping {wait_s:.1f}s and retrying once...", file=sys.stderr)
        time.sleep(wait_s)
        response = session.get(url, params=params or {}, timeout=60)

    response.raise_for_status()
    payload = response.json()
    polite_sleep(pause_seconds)
    return payload


def fetch_record(session: requests.Session, record_id: str, pause_seconds: float) -> Dict[str, Any]:
    return get_json(session, f"{API_BASE}/{record_id}", None, pause_seconds)


def parse_resource_type(record: Dict[str, Any]) -> Optional[str]:
    md = record.get("metadata", {})
    rt = md.get("resource_type")
    if isinstance(rt, dict):
        return coalesce(rt.get("title"), rt.get("type"), rt.get("subtype"), rt.get("id"))
    return coalesce(nested_get(md, "resource_type", "id"), nested_get(md, "resource_type", "type"))


def parse_title(record: Dict[str, Any]) -> Optional[str]:
    return coalesce(nested_get(record, "metadata", "title"), record.get("title"))


def parse_url(record: Dict[str, Any]) -> Optional[str]:
    links = record.get("links", {})
    return coalesce(links.get("self_html"), links.get("html"), record.get("doi_url"))


def parse_doi(record: Dict[str, Any]) -> Optional[str]:
    return coalesce(
        record.get("doi"),
        nested_get(record, "metadata", "doi"),
        nested_get(record, "pids", "doi", "identifier"),
    )


def parse_views(record: Dict[str, Any]) -> Optional[int]:
    stats = record.get("stats", {})
    candidates = [
        stats.get("views"),
        stats.get("unique_views"),
        nested_get(stats, "all_versions", "views"),
        nested_get(stats, "all_versions", "unique_views"),
    ]
    for value in candidates:
        if isinstance(value, int):
            return value
    return None


def parse_downloads(record: Dict[str, Any]) -> Optional[int]:
    stats = record.get("stats", {})
    candidates = [
        stats.get("downloads"),
        stats.get("unique_downloads"),
        nested_get(stats, "all_versions", "downloads"),
        nested_get(stats, "all_versions", "unique_downloads"),
    ]
    for value in candidates:
        if isinstance(value, int):
            return value
    return None


def export_csv(
    community: str,
    community_set: Optional[str],
    metadata_prefix: str,
    output_path: str,
    token: Optional[str],
    pause_seconds: float,
) -> int:
    session = make_session(token=token)
    resolved_set = community_set or f"user-{community}"
    print(f"[info] using OAI set: {resolved_set}", file=sys.stderr)
    print(f"[info] using OAI metadataPrefix: {metadata_prefix}", file=sys.stderr)

    rows: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    harvested = list(iter_oai_record_ids_with_pubdate(
        community_set=resolved_set,
        metadata_prefix=metadata_prefix,
        pause_seconds=pause_seconds,
    ))

    for idx, (record_id, oai_publication_date) in enumerate(harvested, start=1):
        print(f"[info] REST enrichment {idx}/{len(harvested)}: record {record_id}", file=sys.stderr)
        record = fetch_record(session, record_id=record_id, pause_seconds=pause_seconds)

        canonical_id = str(coalesce(record.get("id"), record_id))
        if canonical_id in seen_ids:
            continue
        seen_ids.add(canonical_id)

        publication_date = coalesce(
            parse_publication_date_from_rest_record(record),
            oai_publication_date,
        )

        rows.append({
            "resource_type": parse_resource_type(record),
            "title": parse_title(record),
            "url": parse_url(record),
            "doi": parse_doi(record),
            "publication_date": publication_date,
            "views": parse_views(record),
            "downloads": parse_downloads(record),
        })

    if not rows:
        raise RuntimeError(f"No records returned for OAI set '{resolved_set}'.")

    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["resource_type", "title", "url", "doi", "publication_date", "views", "downloads"],
        )
        writer.writeheader()
        writer.writerows(rows)

    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export Zenodo community records to CSV via OAI-PMH + REST.")
    parser.add_argument("--community", default="copim", help="Zenodo community identifier (default: copim)")
    parser.add_argument("--set", dest="community_set", default=None, help="Explicit OAI set spec, e.g. user-copim")
    parser.add_argument("--metadata-prefix", default="oai_datacite", help="OAI metadataPrefix (default: oai_datacite)")
    parser.add_argument("--output", default="copim_zenodo_deposits_full.csv", help="Output CSV path")
    parser.add_argument("--token", default=os.environ.get("ZENODO_TOKEN"), help="Optional Zenodo access token")
    parser.add_argument("--pause-seconds", type=float, default=2.2, help="Delay between REST API requests")

    args = parser.parse_args()

    try:
        count = export_csv(
            community=args.community,
            community_set=args.community_set,
            metadata_prefix=args.metadata_prefix,
            output_path=args.output,
            token=args.token,
            pause_seconds=args.pause_seconds,
        )
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    print(f"[done] wrote {count} records to {args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
