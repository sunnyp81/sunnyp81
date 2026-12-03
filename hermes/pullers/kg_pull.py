"""Daily Google Knowledge Graph entity check.

For every entity in kg_watchlist.json, searches the Knowledge Graph
Search API and records whether Google has an entity for it, which MID,
its rank for its own name, resultScore, types, and description source.
Then follows the MID into Wikidata (P646/P2671) to record whether a
Wikidata item and an English Wikipedia article exist for it.
Auth = plain API key in KG_API_KEY (no OAuth); Wikimedia needs none.

Writes data/kg/YYYY-MM-DD/kg__<name>__check.json + _summary.json. The
digest turns these into trends/kg.csv and alerts when an entity
disappears, changes MID, or slips in rank.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import REPO_ROOT
from shared.logging import die, log
from shared.paths import snapshot_path, summary_path, today_utc

ENDPOINT = "https://kgsearch.googleapis.com/v1/entities:search"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
WIKI_UA = {"User-Agent": os.environ.get("WIKI_USER_AGENT", "hermes-kg/1.0 (GitHub Actions; httpx)")}
KG_API_KEY = os.environ.get("KG_API_KEY", "")
WATCHLIST = Path(os.environ.get("KG_WATCHLIST", REPO_ROOT / "kg_watchlist.json"))


def _mid(raw: str) -> str:
    s = raw.strip().removeprefix("kg:")
    return s if s.startswith("/") else "/" + s


def _domain(u: str | None) -> str:
    if not u:
        return ""
    return (urlparse(u if "//" in u else f"//{u}").hostname or "").lower().removeprefix("www.")


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _search(client: httpx.Client, params: list[tuple[str, str]]) -> list[dict]:
    r = client.get(ENDPOINT, params=[("key", KG_API_KEY), *params], timeout=30.0)
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            msg = r.text
        raise httpx.HTTPError(f"{r.status_code}: {msg}")
    out = []
    for item in r.json().get("itemListElement") or []:
        res = item.get("result") or {}
        det = res.get("detailedDescription") or {}
        out.append({
            "mid": _mid(res["@id"]) if res.get("@id") else None,
            "name": res.get("name"),
            "types": [t for t in res.get("@type") or [] if t != "Thing"],
            "description": res.get("description"),
            "description_source_url": det.get("url"),
            "url": res.get("url"),
            "score": item.get("resultScore"),
        })
    return out


def wikidata_link(client: httpx.Client, mid: str) -> dict:
    """MID -> Wikidata QID + enwiki article, via P646 (Freebase) / P2671 (KG)."""
    base = {"format": "json", "formatversion": "2"}
    r = client.get(WIKIDATA_API, headers=WIKI_UA, timeout=30.0, params={
        **base, "action": "query", "list": "search", "srlimit": 1,
        "srsearch": f"haswbstatement:P646={mid}|P2671={mid}"})
    r.raise_for_status()
    hits = (r.json().get("query") or {}).get("search") or []
    if not hits:
        return {"wikidata_qid": None, "wikipedia_url": None}
    qid = hits[0]["title"]
    r = client.get(WIKIDATA_API, headers=WIKI_UA, timeout=30.0, params={
        **base, "action": "wbgetentities", "ids": qid, "props": "sitelinks/urls|claims"})
    r.raise_for_status()
    e = (r.json().get("entities") or {}).get(qid) or {}
    return {
        "wikidata_qid": qid,
        "wikipedia_url": ((e.get("sitelinks") or {}).get("enwiki") or {}).get("url"),
        "wikidata_has_official_website": bool((e.get("claims") or {}).get("P856")),
    }


def check(client: httpx.Client, ent: dict) -> dict:
    name = ent["name"]
    params = [("query", name), ("limit", "20")] + [("types", t) for t in ent.get("types") or []]
    results = _search(client, params)
    want_mid = _mid(ent["mid"]) if ent.get("mid") else ""
    want_dom = _domain(ent.get("domain"))

    idx, by = None, None
    for rule in ("mid", "domain", "name"):
        for i, e in enumerate(results):
            if (rule == "mid" and want_mid and e["mid"] == want_mid) or \
               (rule == "domain" and want_dom and want_dom in {_domain(e["url"]), _domain(e["description_source_url"])}) or \
               (rule == "name" and _norm(e["name"]) == _norm(name)):
                idx, by = i, rule
                break
        if idx is not None:
            break

    entity = results[idx] if idx is not None else None
    mid_resolves = None
    if want_mid:
        mid_resolves = by == "mid" or bool(_search(client, [("ids", want_mid), ("limit", "1")]))

    wiki: dict = {}
    if entity and entity["mid"]:
        try:
            wiki = wikidata_link(client, entity["mid"])
        except (httpx.HTTPError, ValueError, KeyError) as e:
            wiki = {"wiki_error": str(e)}

    return {
        **wiki,
        "name": name,
        "found": entity is not None,
        "matched_by": by,
        "rank": idx + 1 if idx is not None else None,
        "entity": entity,
        "pinned_mid": want_mid or None,
        "pinned_mid_resolves": mid_resolves,
        "same_name_competitors": sum(1 for e in results if e is not entity and _norm(e["name"]) == _norm(name)),
        "top_results": results[:5],
    }


def main() -> None:
    argparse.ArgumentParser().parse_args()
    if not KG_API_KEY:
        die("missing_kg_api_key", hint="Set KG_API_KEY (Google Cloud API key with Knowledge Graph Search API enabled).")
    try:
        entities = json.loads(WATCHLIST.read_text()).get("entities") or []
    except (OSError, ValueError) as e:
        die("kg_watchlist_unreadable", path=str(WATCHLIST), error=str(e))
    if not entities:
        log("kg_watchlist_empty", path=str(WATCHLIST))
        return

    day = today_utc()
    log("kg_pull_start", day=day, entities=len(entities))
    summary: dict = {"day": day, "entities": []}
    errors = 0

    with httpx.Client() as client:
        for ent in entities:
            if not ent.get("name"):
                continue
            log("kg_check", name=ent["name"])
            try:
                res = check(client, ent)
            except httpx.HTTPError as e:
                errors += 1
                summary["entities"].append({"name": ent["name"], "error": str(e)})
                continue
            snapshot_path("kg", "kg", ent["name"], "check", day).write_text(json.dumps(res, default=str))
            e = res["entity"] or {}
            summary["entities"].append({
                "name": res["name"],
                "found": res["found"],
                "mid": e.get("mid"),
                "rank": res["rank"],
                "score": e.get("score"),
                "types": e.get("types"),
                "matched_by": res["matched_by"],
                "pinned_mid": res["pinned_mid"],
                "pinned_mid_resolves": res["pinned_mid_resolves"],
                "wikidata_qid": res.get("wikidata_qid"),
                "wikipedia_url": res.get("wikipedia_url"),
                **({"wiki_error": res["wiki_error"]} if res.get("wiki_error") else {}),
            })

    summary["entity_count"] = len(summary["entities"])
    summary["found_count"] = sum(1 for e in summary["entities"] if e.get("found"))
    summary_path("kg", day).write_text(json.dumps(summary, indent=2, default=str))
    log("kg_pull_done", day=day, found=summary["found_count"], of=summary["entity_count"], errors=errors)
    if errors and errors == len(entities):
        die("kg_all_checks_failed")


if __name__ == "__main__":
    main()
