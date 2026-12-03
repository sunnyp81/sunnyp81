"""Wikipedia + Wikidata knowledge extraction (no auth needed).

The Knowledge Graph's descriptions mostly come from Wikipedia, and
Wikidata holds the cross-walk from Google's MIDs to everything else:
  P646  = Freebase ID          (/m/... MIDs)
  P2671 = Google Knowledge Graph ID (/g/... MIDs)
so MID -> Wikidata QID -> Wikipedia article is a two-call hop.

Wikimedia asks API clients to send a descriptive User-Agent; set
WIKI_USER_AGENT to add contact info if you want to.
"""

from __future__ import annotations

import html
import os
import re
from typing import Any

import httpx

USER_AGENT = os.environ.get("WIKI_USER_AGENT", "kg-mcp/1.0 (self-hosted MCP server; httpx)")
WIKIDATA_API = "https://www.wikidata.org/w/api.php"

# Wikidata properties worth surfacing for entity SEO. Item-valued ones
# get their labels resolved in one batched call.
PROPS: dict[str, str] = {
    "P31": "instance_of",
    "P279": "subclass_of",
    "P856": "official_website",
    "P646": "freebase_id",
    "P2671": "google_kg_id",
    "P17": "country",
    "P159": "headquarters",
    "P131": "located_in",
    "P571": "inception",
    "P112": "founded_by",
    "P169": "ceo",
    "P452": "industry",
    "P749": "parent_organization",
    "P1128": "employees",
    "P106": "occupation",
    "P27": "citizenship",
    "P569": "date_of_birth",
    "P19": "place_of_birth",
    "P108": "employer",
    "P69": "educated_at",
    "P2002": "twitter",
    "P2013": "facebook",
    "P2003": "instagram",
    "P2397": "youtube_channel",
    "P4264": "linkedin_company",
    "P6634": "linkedin_person",
    "P2037": "github",
    "P3417": "quora_topic",
    "P2088": "crunchbase_org_id",
}


def _client() -> httpx.Client:
    return httpx.Client(timeout=30.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True)


def _wp_api(lang: str) -> str:
    if not re.fullmatch(r"[a-z\-]{2,12}", lang):
        raise ValueError(f"bad language code: {lang!r}")
    return f"https://{lang}.wikipedia.org/w/api.php"


def _get(url: str, params: dict[str, Any]) -> dict[str, Any]:
    with _client() as c:
        r = c.get(url, params={"format": "json", "formatversion": "2", **params})
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"{url}: {data['error'].get('info') or data['error']}")
    return data


def _strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or ""))


# -- Wikipedia ------------------------------------------------------------


def search(query: str, lang: str = "en", limit: int = 10) -> list[dict[str, Any]]:
    data = _get(
        _wp_api(lang),
        {"action": "query", "list": "search", "srsearch": query, "srlimit": max(1, min(int(limit), 50))},
    )
    return [
        {
            "title": h.get("title"),
            "pageid": h.get("pageid"),
            "snippet": _strip_html(h.get("snippet", "")),
            "wordcount": h.get("wordcount"),
            "url": f"https://{lang}.wikipedia.org/wiki/{(h.get('title') or '').replace(' ', '_')}",
        }
        for h in (data.get("query") or {}).get("search", [])
    ]


_HEADING = re.compile(r"^(={2,6})\s*(.*?)\s*\1\s*$", re.M)


def _sections(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Split a plaintext extract (exsectionformat=wiki) into intro + sections."""
    parts = _HEADING.split(text)
    intro = parts[0].strip()
    out = []
    for i in range(1, len(parts) - 2, 3):
        body = parts[i + 2].strip()
        out.append({"heading": parts[i + 1], "level": len(parts[i]) - 1, "text": body})
    return intro, out


def extract(title: str, lang: str = "en", intro_only: bool = False, max_chars: int = 20000) -> dict[str, Any]:
    params: dict[str, Any] = {
        "action": "query",
        "titles": title,
        "redirects": 1,
        "prop": "extracts|pageprops|info|categories|description",
        "explaintext": 1,
        "exsectionformat": "wiki",
        "ppprop": "wikibase_item|disambiguation",
        "inprop": "url",
        "cllimit": "max",
        "clshow": "!hidden",
    }
    if intro_only:
        params["exintro"] = 1
    data = _get(_wp_api(lang), params)
    q = data.get("query") or {}
    pages = q.get("pages") or []
    if not pages or pages[0].get("missing") or pages[0].get("invalid"):
        return {"found": False, "title": title, "lang": lang}
    p = pages[0]
    text = p.get("extract") or ""
    intro, sections = _sections(text)

    truncated = False
    budget = max(1000, int(max_chars)) - len(intro)
    kept = []
    for s in sections:
        if not s["text"]:
            continue  # parent heading with only subsections, or References etc.
        if budget <= 0:
            truncated = True
            break
        if len(s["text"]) > budget:
            s = {**s, "text": s["text"][:budget].rstrip() + " …"}
            truncated = True
        budget -= len(s["text"])
        kept.append(s)

    props = p.get("pageprops") or {}
    return {
        "found": True,
        "title": p.get("title"),
        "requested_title": title,
        "redirected_from": next((r["from"] for r in q.get("redirects", []) if r.get("to") == p.get("title")), None),
        "lang": lang,
        "url": p.get("fullurl"),
        "pageid": p.get("pageid"),
        "short_description": p.get("description"),
        "is_disambiguation": "disambiguation" in props,
        "wikidata_qid": props.get("wikibase_item"),
        "last_edited": p.get("touched"),
        "length_bytes": p.get("length"),
        "intro": intro,
        "sections": kept,
        "section_headings": [s["heading"] for s in sections],
        "categories": [c["title"].split(":", 1)[-1] for c in p.get("categories", [])],
        "truncated": truncated,
    }


# -- Wikidata -------------------------------------------------------------


def _snak_value(snak: dict[str, Any]) -> Any:
    dv = (snak.get("datavalue") or {}).get("value")
    if dv is None:
        return None
    if isinstance(dv, dict):
        if "id" in dv:
            return {"qid": dv["id"]}
        if "time" in dv:
            return dv["time"].lstrip("+").split("T")[0]
        if "amount" in dv:
            return dv["amount"].lstrip("+")
        if "text" in dv:
            return dv["text"]
    return dv


def entity(id_or_title: str, lang: str = "en") -> dict[str, Any]:
    """Wikidata item by QID, or by Wikipedia article title in `lang`."""
    params: dict[str, Any] = {
        "action": "wbgetentities",
        "props": "labels|descriptions|aliases|claims|sitelinks/urls",
        "languages": f"{lang}|en",
    }
    if re.fullmatch(r"[Qq]\d+", id_or_title.strip()):
        params["ids"] = id_or_title.strip().upper()
    else:
        params["sites"] = f"{lang}wiki"
        params["titles"] = id_or_title
        params["normalize"] = 1
    data = _get(WIKIDATA_API, params)
    ents = [e for e in (data.get("entities") or {}).values() if "missing" not in e]
    if not ents:
        return {"found": False, "query": id_or_title}
    e = ents[0]

    def pick(d: dict) -> Any:
        v = d.get(lang) or d.get("en") or {}
        return v.get("value") if isinstance(v, dict) else None

    facts: dict[str, list[Any]] = {}
    for pid, key in PROPS.items():
        vals = [_snak_value(c.get("mainsnak") or {}) for c in (e.get("claims") or {}).get(pid, [])
                if c.get("rank") != "deprecated"]
        vals = [v for v in vals if v is not None]
        if vals:
            facts[key] = vals

    # Resolve item-valued facts to labels in one call (max 50 ids).
    qids = sorted({v["qid"] for vs in facts.values() for v in vs if isinstance(v, dict)})[:50]
    if qids:
        lab = _get(WIKIDATA_API, {"action": "wbgetentities", "ids": "|".join(qids),
                                  "props": "labels", "languages": f"{lang}|en"})
        names = {q: pick(x.get("labels") or {}) for q, x in (lab.get("entities") or {}).items()}
        for key, vs in facts.items():
            facts[key] = [{"qid": v["qid"], "label": names.get(v["qid"])} if isinstance(v, dict) else v for v in vs]

    sitelinks = e.get("sitelinks") or {}
    aliases = (e.get("aliases") or {}).get(lang) or (e.get("aliases") or {}).get("en") or []
    return {
        "found": True,
        "qid": e.get("id"),
        "url": f"https://www.wikidata.org/wiki/{e.get('id')}",
        "label": pick(e.get("labels") or {}),
        "description": pick(e.get("descriptions") or {}),
        "aliases": [a.get("value") for a in aliases],
        "facts": facts,
        "wikipedia_url": (sitelinks.get(f"{lang}wiki") or sitelinks.get("enwiki") or {}).get("url"),
        "wikipedia_languages": sorted(k[:-4] for k in sitelinks if k.endswith("wiki") and k != "commonswiki"),
        "sitelink_count": len(sitelinks),
    }


def qid_for_mid(mid: str) -> str | None:
    """Google KG MID (/m/... or /g/...) -> Wikidata QID, via P646/P2671."""
    data = _get(WIKIDATA_API, {
        "action": "query",
        "list": "search",
        "srsearch": f"haswbstatement:P646={mid}|P2671={mid}",
        "srlimit": 1,
    })
    hits = (data.get("query") or {}).get("search") or []
    return hits[0]["title"] if hits else None
