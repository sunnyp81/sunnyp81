"""Remote HTTP MCP for the Google Knowledge Graph Search API + Wikipedia/Wikidata.

Wraps https://kgsearch.googleapis.com/v1/entities:search — the public,
read-only window onto Google's Knowledge Graph. Auth = a plain Google
Cloud API key in `KG_API_KEY` (enable "Knowledge Graph Search API" on
the project first). Client-side auth to this server = bearer token in
`MCP_API_KEY`.

What it's good for in SEO work:
  - does a brand / person / product have a Knowledge Graph entity yet?
  - what MID (`/m/...` or `/g/...`) is it, and what types has Google
    assigned (Organization, Person, LocalBusiness, ...)?
  - which source is Google using for the description (usually Wikipedia)?
  - who else is competing for the same name (disambiguation)?

Plus Wikipedia/Wikidata extraction (no key needed, see wiki.py): article
text split into sections, categories, Wikidata facts (official site,
founders, social profiles, sameAs IDs), and the MID -> Wikidata ->
Wikipedia bridge that ties them to the Knowledge Graph.

Every KG result is flattened into a stable shape (see `_normalise`) with a
`kgmid_search_url` you can open to see the knowledge panel directly.
"""

from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.routing import Route

import wiki
from auth import BearerAuth

KG_ENDPOINT = "https://kgsearch.googleapis.com/v1/entities:search"
KG_API_KEY = os.environ.get("KG_API_KEY", "")
MAX_LIMIT = 500  # API hard cap per request

# DNS-rebinding protection off — we front with a bearer token, and
# blocking the Fly hostname prevents any remote client from connecting.
mcp = FastMCP(
    "google-knowledge-graph",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


# -- API plumbing ---------------------------------------------------------


def _call(params: list[tuple[str, str]]) -> dict[str, Any]:
    """GET entities:search. `params` is a list of pairs because `ids`,
    `types` and `languages` are repeated query params."""
    if not KG_API_KEY:
        raise RuntimeError("KG_API_KEY env var not set")
    with httpx.Client(timeout=30.0) as c:
        r = c.get(KG_ENDPOINT, params=[("key", KG_API_KEY), *params])
    if r.status_code >= 400:
        # Google puts the useful bit (bad type, API not enabled, quota)
        # in error.message — surface it instead of a bare status code.
        try:
            msg = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            msg = r.text
        raise RuntimeError(f"Knowledge Graph API {r.status_code}: {msg}")
    return r.json()


def _mid(raw_id: str) -> str:
    """'kg:/m/0dl567' -> '/m/0dl567'. Accepts bare MIDs too."""
    s = raw_id.strip()
    if s.startswith("kg:"):
        s = s[3:]
    if not s.startswith("/"):
        s = "/" + s
    return s


def _normalise(item: dict[str, Any]) -> dict[str, Any]:
    res = item.get("result") or {}
    detailed = res.get("detailedDescription") or {}
    image = res.get("image") or {}
    mid = _mid(res["@id"]) if res.get("@id") else None
    return {
        "mid": mid,
        "name": res.get("name"),
        "types": [t for t in (res.get("@type") or []) if t != "Thing"] or res.get("@type") or [],
        "description": res.get("description"),
        "detailed_description": detailed.get("articleBody"),
        "description_source_url": detailed.get("url"),
        "description_license": detailed.get("license"),
        "url": res.get("url"),
        "image_url": image.get("contentUrl"),
        "image_source_url": image.get("url"),
        "score": item.get("resultScore"),
        "kgmid_search_url": f"https://www.google.com/search?kgmid={quote(mid, safe='/')}" if mid else None,
    }


def _search(
    query: str | None = None,
    ids: list[str] | None = None,
    types: list[str] | None = None,
    languages: list[str] | None = None,
    limit: int = 10,
    prefix: bool = False,
) -> list[dict[str, Any]]:
    params: list[tuple[str, str]] = []
    if query:
        params.append(("query", query))
    for i in ids or []:
        params.append(("ids", _mid(i)))
    for t in types or []:
        params.append(("types", t))
    for lang in languages or []:
        params.append(("languages", lang))
    params.append(("limit", str(max(1, min(int(limit), MAX_LIMIT)))))
    if prefix:
        params.append(("prefix", "true"))
    data = _call(params)
    return [_normalise(i) for i in data.get("itemListElement") or []]


def _domain(u: str | None) -> str:
    if not u:
        return ""
    host = urlparse(u if "//" in u else f"//{u}").hostname or ""
    return host.lower().removeprefix("www.")


def _norm_name(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


# -- tools ----------------------------------------------------------------


@mcp.tool()
def search_entities(
    query: str,
    types: list[str] | None = None,
    languages: list[str] | None = None,
    limit: int = 10,
    prefix: bool = False,
) -> list[dict[str, Any]]:
    """Search Google's Knowledge Graph for entities matching a string.

    Args:
        query: free-text name, e.g. "Taylor Swift" or "Acme Ltd".
        types: optional schema.org type filter, e.g. ["Organization"],
            ["Person"], ["LocalBusiness"], ["Product"]. Results must match
            at least one.
        languages: ISO 639 codes, e.g. ["en-GB"]. Default is English.
        limit: max results (1-500, default 10).
        prefix: True = prefix match ("Acm" finds "Acme"), for autocomplete.

    Returns entities ranked by resultScore (higher = stronger match),
    each with mid, name, types, descriptions, source URL, image, and a
    kgmid_search_url that opens the knowledge panel on google.com.
    """
    return _search(query=query, types=types, languages=languages, limit=limit, prefix=prefix)


@mcp.tool()
def lookup_entities(ids: list[str], languages: list[str] | None = None) -> list[dict[str, Any]]:
    """Fetch specific entities by Knowledge Graph MID.

    Args:
        ids: MIDs in any form: "/m/0dl567", "/g/11b6vx6k1r", "kg:/m/0dl567".
            Up to a few hundred per call.
        languages: optional ISO 639 codes for the returned text.

    Missing entries mean Google no longer serves that MID (merged or
    removed) — worth knowing if it's your brand's entity.
    """
    if not ids:
        return []
    return _search(ids=ids, languages=languages, limit=len(ids))


@mcp.tool()
def check_entity(
    name: str,
    domain: str | None = None,
    types: list[str] | None = None,
    expected_mid: str | None = None,
    languages: list[str] | None = None,
) -> dict[str, Any]:
    """Does this brand / person / thing have a Knowledge Graph entity?

    The SEO question in one call: searches for `name`, then decides which
    result (if any) is *yours* using, in order of confidence:
      1. `expected_mid` matches a result's MID,
      2. `domain` matches the entity's url or description source,
      3. exact (case/punctuation-insensitive) name match.

    Args:
        name: the entity name as people would search it.
        domain: your site, e.g. "example.co.uk" — strongest signal for
            organisations/brands since the entity url usually points there.
        types: optional schema.org type filter, e.g. ["Organization"].
        expected_mid: if you already know your MID, confirms it still
            resolves and still ranks for the name.
        languages: optional ISO 639 codes.

    Returns {found, matched_by, rank, entity, competitors, notes}.
    `competitors` = other entities sharing the name (disambiguation risk).
    """
    results = _search(query=name, types=types, languages=languages, limit=20)
    want_domain = _domain(domain) if domain else ""
    want_mid = _mid(expected_mid) if expected_mid else ""
    want_name = _norm_name(name)

    match_idx, matched_by = None, None
    for rule in ("mid", "domain", "name"):
        for i, e in enumerate(results):
            if rule == "mid" and want_mid and e["mid"] == want_mid:
                pass
            elif rule == "domain" and want_domain and want_domain in {
                _domain(e["url"]),
                _domain(e["description_source_url"]),
            }:
                pass
            elif rule == "name" and _norm_name(e["name"]) == want_name:
                pass
            else:
                continue
            match_idx, matched_by = i, rule
            break
        if match_idx is not None:
            break

    notes: list[str] = []
    entity = results[match_idx] if match_idx is not None else None

    if want_mid and matched_by != "mid":
        # Not in the top 20 for the name — check the MID still exists at all.
        direct = _search(ids=[want_mid], languages=languages, limit=1)
        if direct:
            notes.append(f"{want_mid} still exists but doesn't rank in the top 20 for '{name}'.")
            if entity is None:
                entity, matched_by = direct[0], "mid_lookup"
        else:
            notes.append(f"{want_mid} no longer resolves — entity may have been merged or removed.")

    if entity:
        if want_domain and want_domain not in {_domain(entity["url"]), _domain(entity["description_source_url"])}:
            notes.append(f"Entity url is {entity['url'] or 'unset'} — not {want_domain}. Add sameAs/url in schema markup.")
        if not entity["detailed_description"]:
            notes.append("No detailed description (no Wikipedia-style source) — panel will be thin.")
        if match_idx not in (None, 0):
            notes.append(f"Ranks #{match_idx + 1} for its own name; '{results[0]['name']}' takes #1.")
    elif not results:
        notes.append("No Knowledge Graph results at all for this name.")
    else:
        notes.append("Results exist for this name but none look like yours.")

    competitors = [
        {k: e[k] for k in ("mid", "name", "types", "description", "url", "score")}
        for e in results
        if e is not entity and _norm_name(e["name"]) == want_name
    ]
    return {
        "found": entity is not None,
        "matched_by": matched_by,
        "rank": (match_idx + 1) if match_idx is not None else None,
        "entity": entity,
        "competitors": competitors,
        "notes": notes,
    }


@mcp.tool()
def compare_entities(names: list[str], types: list[str] | None = None) -> list[dict[str, Any]]:
    """Top Knowledge Graph hit for each of several names, side by side.

    Handy for 'which of these competitors have an entity, and how strong?'.
    Returns one row per name: {query, found, mid, name, types, score,
    description, url}.
    """
    out = []
    for n in names:
        try:
            hits = _search(query=n, types=types, limit=1)
        except RuntimeError as e:
            out.append({"query": n, "found": False, "error": str(e)})
            continue
        h = hits[0] if hits else {}
        out.append(
            {
                "query": n,
                "found": bool(hits),
                **{k: h.get(k) for k in ("mid", "name", "types", "score", "description", "url")},
            }
        )
    return out


# -- Wikipedia / Wikidata -------------------------------------------------


@mcp.tool()
def wikipedia_search(query: str, lang: str = "en", limit: int = 10) -> list[dict[str, Any]]:
    """Full-text search Wikipedia articles.

    Args:
        query: search text.
        lang: Wikipedia edition, e.g. "en", "de", "fr".
        limit: 1-50.

    Returns title, pageid, snippet, wordcount and url per hit.
    """
    return wiki.search(query, lang=lang, limit=limit)


@mcp.tool()
def wikipedia_extract(
    title: str, lang: str = "en", intro_only: bool = False, max_chars: int = 20000
) -> dict[str, Any]:
    """Extract an article's knowledge as clean plain text.

    Follows redirects. Returns: url, short_description, wikidata_qid,
    is_disambiguation, intro (lead section), sections [{heading, level,
    text}], section_headings (full outline even if truncated), visible
    categories, last_edited, length_bytes.

    Args:
        title: article title (as in the URL, spaces or underscores).
        lang: Wikipedia edition.
        intro_only: just the lead section — cheap, good for definitions.
        max_chars: cap on section text returned (outline is always full).
    """
    return wiki.extract(title, lang=lang, intro_only=intro_only, max_chars=max_chars)


@mcp.tool()
def wikidata_entity(id_or_title: str, lang: str = "en") -> dict[str, Any]:
    """Structured facts for a Wikidata item.

    Args:
        id_or_title: a QID ("Q312") or a Wikipedia article title in `lang`.
        lang: label language / which Wikipedia to resolve titles against.

    Returns label, description, aliases, wikipedia_url, the languages it
    has Wikipedia articles in, and `facts`: instance_of, official_website,
    freebase_id / google_kg_id (the KG MIDs), country, headquarters,
    inception, founded_by, ceo, industry, parent_organization, occupation,
    social/profile IDs (twitter, facebook, instagram, youtube, linkedin,
    github, crunchbase) — exactly the sameAs targets for schema markup.
    """
    return wiki.entity(id_or_title, lang=lang)


@mcp.tool()
def entity_profile(
    mid: str | None = None, name: str | None = None, lang: str = "en", include_article: bool = True
) -> dict[str, Any]:
    """One-shot knowledge profile: Knowledge Graph + Wikidata + Wikipedia.

    Give a MID (preferred) or a name. Resolves:
      KG entity -> Wikidata QID (via P646/P2671) -> Wikipedia article.
    If there's no MID mapping, falls back to the KG description's
    Wikipedia source URL, then to the name.

    Returns {kg, wikidata, wikipedia, gaps}. `gaps` lists what's missing
    (no Wikidata item, no official website on Wikidata, Wikidata item
    not linked to the MID, no Wikipedia article...) — the entity-SEO to-do list.
    """
    if not mid and not name:
        raise ValueError("give mid or name")
    gaps: list[str] = []

    kg = None
    if mid:
        hits = _search(ids=[mid], languages=[lang], limit=1)
        kg = hits[0] if hits else None
        if not kg:
            gaps.append(f"MID {_mid(mid)} not served by the Knowledge Graph API.")
    else:
        hits = _search(query=name, languages=[lang], limit=1)
        kg = hits[0] if hits else None
        if not kg:
            gaps.append(f"No Knowledge Graph entity for '{name}'.")

    qid = None
    if kg and kg["mid"]:
        qid = wiki.qid_for_mid(kg["mid"])
        if not qid:
            gaps.append(f"No Wikidata item carries {kg['mid']} (P646/P2671) — the KG<->Wikidata link is missing.")

    wp_title = None
    src = (kg or {}).get("description_source_url") or ""
    m = re.match(r"https?://([a-z\-]+)\.wikipedia\.org/wiki/(.+)", src)
    if not qid and m:
        wp_title = unquote(m.group(2)).replace("_", " ")

    wd = None
    if qid:
        wd = wiki.entity(qid, lang=lang)
    elif wp_title or name:
        wd = wiki.entity(wp_title or name, lang=lang)
        if not wd.get("found"):
            wd = None
    if not wd:
        gaps.append("No Wikidata item found.")
    else:
        f = wd["facts"]
        if "official_website" not in f:
            gaps.append("Wikidata item has no official website (P856).")
        if kg and kg["mid"] and kg["mid"] not in (f.get("freebase_id", []) + f.get("google_kg_id", [])):
            gaps.append(f"Wikidata {wd['qid']} doesn't list {kg['mid']} — add P2671/P646.")
        if not any(k in f for k in ("twitter", "facebook", "instagram", "linkedin_company", "linkedin_person", "youtube_channel")):
            gaps.append("Wikidata item has no social profile IDs.")

    wp = None
    title = None
    if wd and wd.get("wikipedia_url"):
        title = unquote(wd["wikipedia_url"].rsplit("/wiki/", 1)[-1])
    title = title or wp_title
    if title:
        wp = wiki.extract(title, lang=lang, intro_only=not include_article)
    if not wp or not wp.get("found"):
        gaps.append(f"No {lang} Wikipedia article.")
        wp = None

    return {"kg": kg, "wikidata": wd, "wikipedia": wp, "gaps": gaps}


async def _health(_request):
    return JSONResponse({"ok": True, "server": "google-knowledge-graph+wikipedia", "key_set": bool(KG_API_KEY)})


def build_app():
    app = mcp.streamable_http_app()
    app.router.routes.insert(0, Route("/health", _health))
    app.add_middleware(BearerAuth)
    return app


app = build_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
