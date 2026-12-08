"""Digi-Key part search MCP server.

Exposes Digi-Key's Product Information API v4 (2-legged OAuth / client
credentials) as MCP tools for finding parts that meet requirements and
finding substitutes.

Configuration comes from environment variables, or a .env file next to
this script:
    DIGIKEY_CLIENT_ID       (required)
    DIGIKEY_CLIENT_SECRET   (required)
    DIGIKEY_SANDBOX         "true" to use sandbox-api.digikey.com (default false)
    DIGIKEY_LOCALE_SITE     e.g. US, AU, UK (default US)
    DIGIKEY_LOCALE_LANGUAGE e.g. en (default en)
    DIGIKEY_LOCALE_CURRENCY e.g. USD, AUD (default USD)
    DIGIKEY_ACCOUNT_ID      optional Digi-Key account number (gives your own pricing)
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlparse

import httpx
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

load_dotenv(Path(__file__).resolve().parent / ".env")

import datasheets  # noqa: E402  (reads DATASHEET_* settings from the environment loaded above)
import jlc  # noqa: E402  (reads JLC_* settings from the environment loaded above)

CLIENT_ID = os.environ.get("DIGIKEY_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("DIGIKEY_CLIENT_SECRET", "").strip()
USE_SANDBOX = os.environ.get("DIGIKEY_SANDBOX", "false").strip().lower() in ("1", "true", "yes")
LOCALE_SITE = os.environ.get("DIGIKEY_LOCALE_SITE", "US").strip()
LOCALE_LANGUAGE = os.environ.get("DIGIKEY_LOCALE_LANGUAGE", "en").strip()
LOCALE_CURRENCY = os.environ.get("DIGIKEY_LOCALE_CURRENCY", "USD").strip()
ACCOUNT_ID = os.environ.get("DIGIKEY_ACCOUNT_ID", "").strip()

HOST = "https://sandbox-api.digikey.com" if USE_SANDBOX else "https://api.digikey.com"
API_BASE = "/products/v4"

_SITE_DOMAINS = {
    "US": "www.digikey.com",
    "AU": "www.digikey.com.au",
    "NZ": "www.digikey.co.nz",
    "CA": "www.digikey.ca",
    "UK": "www.digikey.co.uk",
    "DE": "www.digikey.de",
    "JP": "www.digikey.jp",
}
SITE_ORIGIN = "https://" + _SITE_DOMAINS.get(LOCALE_SITE.upper(), "www.digikey.com")

# Keep per-request HTTP logs out of the MCP client's log.
logging.getLogger("httpx").setLevel(logging.WARNING)


def _abs_url(url: str | None) -> str | None:
    if not url:
        return url
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return SITE_ORIGIN + url
    return url


# --------------------------------------------------------------------------
# HTTP client with token caching
# --------------------------------------------------------------------------


class DigiKeyClient:
    def __init__(self) -> None:
        self._http = httpx.AsyncClient(base_url=HOST, timeout=30.0)
        self._token: str | None = None
        self._token_expires_at = 0.0

    async def _get_token(self, force_refresh: bool = False) -> str:
        if not force_refresh and self._token and time.time() < self._token_expires_at - 60:
            return self._token
        if not CLIENT_ID or not CLIENT_SECRET:
            raise ToolError(
                "Digi-Key credentials are missing. Set DIGIKEY_CLIENT_ID and "
                "DIGIKEY_CLIENT_SECRET in the .env file next to digikey_mcp.py."
            )
        resp = await self._http.post(
            "/v1/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "client_credentials",
            },
        )
        if resp.status_code != 200:
            raise ToolError(f"Digi-Key token request failed ({resp.status_code}): {resp.text[:500]}")
        body = resp.json()
        self._token = body["access_token"]
        self._token_expires_at = time.time() + int(body.get("expires_in", 600))
        return self._token

    def _headers(self, token: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "X-DIGIKEY-Client-Id": CLIENT_ID,
            "X-DIGIKEY-Locale-Site": LOCALE_SITE,
            "X-DIGIKEY-Locale-Language": LOCALE_LANGUAGE,
            "X-DIGIKEY-Locale-Currency": LOCALE_CURRENCY,
            "Accept": "application/json",
        }
        if ACCOUNT_ID:
            headers["X-DIGIKEY-Account-Id"] = ACCOUNT_ID
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        resp: httpx.Response | None = None
        for attempt in range(2):
            token = await self._get_token(force_refresh=attempt > 0)
            resp = await self._http.request(
                method,
                API_BASE + path,
                params=params,
                json=json_body,
                headers=self._headers(token),
            )
            if resp.status_code != 401:
                break
        assert resp is not None

        if resp.status_code == 429:
            retry = resp.headers.get("Retry-After")
            raise ToolError(
                "Digi-Key rate limit exceeded." + (f" Retry after {retry} seconds." if retry else "")
            )
        if resp.status_code == 404:
            detail = _problem_detail(resp)
            hint = (
                " The part number matches several Digi-Key products: use search_parts with it as keywords "
                "and pass the exact Digi-Key part number instead."
                if "duplicate" in detail.lower() else ""
            )
            raise ToolError(f"Not found on Digi-Key: {detail}{hint}")
        if resp.status_code >= 400:
            raise ToolError(f"Digi-Key API error {resp.status_code}: {_problem_detail(resp)}")
        return resp.json()


def _problem_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:500]
    if isinstance(body, dict):
        parts = [str(body[k]) for k in ("title", "detail") if body.get(k)]
        if body.get("errors"):
            parts.append(str(body["errors"]))
        if parts:
            return " | ".join(parts)
    return str(body)[:500]


def _pn(product_number: str) -> str:
    """URL-encode a part number for use in a path segment."""
    return quote(product_number.strip(), safe="")


client = DigiKeyClient()


# --------------------------------------------------------------------------
# Response slimming: keep what matters for choosing a part
# --------------------------------------------------------------------------


def _category_path(cat: dict[str, Any] | None) -> tuple[str | None, int | None]:
    """Walk Category -> ChildCategories to the leaf. Returns ("A > B > C", leaf_id).
    Parametric filtering only works on the leaf category id."""
    names: list[str] = []
    leaf_id: int | None = None
    while cat:
        if cat.get("Name"):
            names.append(cat["Name"])
        leaf_id = cat.get("CategoryId", leaf_id)
        children = cat.get("ChildCategories") or cat.get("Children") or []
        cat = children[0] if children else None
    return (" > ".join(names) or None), leaf_id


def _price_breaks(breaks: list[dict[str, Any]] | None, limit: int | None) -> list[dict[str, Any]]:
    out = [
        {"qty": b.get("BreakQuantity"), "unit_price": b.get("UnitPrice")}
        for b in (breaks or [])
    ]
    return out if limit is None else out[:limit]


def _variation(v: dict[str, Any], full: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "digikey_part_number": v.get("DigiKeyProductNumber"),
        "packaging": (v.get("PackageType") or {}).get("Name"),
        "quantity_available": v.get("QuantityAvailableforPackageType"),
        "minimum_order_qty": v.get("MinimumOrderQuantity"),
        "price_breaks": _price_breaks(v.get("StandardPricing"), None if full else 3),
    }
    if v.get("MyPricing"):
        out["my_price_breaks"] = _price_breaks(v.get("MyPricing"), None if full else 3)
    if v.get("MarketPlace"):
        out["marketplace"] = True
        out["supplier"] = (v.get("Supplier") or {}).get("Name")
    if full:
        if v.get("StandardPackage"):
            out["standard_package"] = v.get("StandardPackage")
        if v.get("DigiReelFee"):
            out["digireel_fee"] = v.get("DigiReelFee")
    return out


def slim_product(p: dict[str, Any], full: bool = False) -> dict[str, Any]:
    cat_path, cat_id = _category_path(p.get("Category"))
    desc = p.get("Description") or {}
    out: dict[str, Any] = {
        "manufacturer_part_number": p.get("ManufacturerProductNumber"),
        "manufacturer": (p.get("Manufacturer") or {}).get("Name"),
        "description": desc.get("ProductDescription"),
        "detailed_description": desc.get("DetailedDescription"),
        "category": cat_path,
        "category_id": cat_id,
        "series": (p.get("Series") or {}).get("Name"),
        "status": (p.get("ProductStatus") or {}).get("Status"),
        "quantity_available": p.get("QuantityAvailable"),
        "unit_price": p.get("UnitPrice"),
        "datasheet_url": _abs_url(p.get("DatasheetUrl")),
        "product_url": _abs_url(p.get("ProductUrl")),
        "parameters": {
            prm.get("ParameterText"): prm.get("ValueText")
            for prm in (p.get("Parameters") or [])
            if prm.get("ParameterText") and prm.get("ValueText") not in (None, "", "-")
        },
        "variations": [_variation(v, full) for v in (p.get("ProductVariations") or [])],
    }
    flags = [k for k in ("Discontinued", "EndOfLife", "Ncnr") if p.get(k)]
    if flags:
        out["flags"] = flags
    if full:
        cls = p.get("Classifications") or {}
        out["classifications"] = {
            "rohs": cls.get("RohsStatus"),
            "reach": cls.get("ReachStatus"),
            "msl": cls.get("MoistureSensitivityLevel"),
            "eccn": cls.get("ExportControlClassNumber"),
            "htsus": cls.get("HtsusCode"),
        }
        out["manufacturer_lead_weeks"] = p.get("ManufacturerLeadWeeks")
        out["normally_stocking"] = p.get("NormallyStocking")
        out["photo_url"] = _abs_url(p.get("PhotoUrl"))
        out["other_names"] = p.get("OtherNames")
        out["parameter_ids"] = [
            {
                "parameter_id": prm.get("ParameterId"),
                "name": prm.get("ParameterText"),
                "value_id": prm.get("ValueId"),
                "value": prm.get("ValueText"),
            }
            for prm in (p.get("Parameters") or [])
        ]
    else:
        out.pop("detailed_description", None)
    return {k: v for k, v in out.items() if v not in (None, [], {})}


# --------------------------------------------------------------------------
# Keyword search body builder
# --------------------------------------------------------------------------


class ParameterFilter(BaseModel):
    parameter_id: int = Field(description="ParameterId from get_search_filters")
    value_ids: list[str] = Field(
        description="One or more ValueIds for this parameter (OR-ed together) from get_search_filters"
    )


SortField = Literal[
    "None",
    "Price",
    "QuantityAvailable",
    "Manufacturer",
    "ManufacturerProductNumber",
    "DigiKeyProductNumber",
    "MinimumQuantity",
    "ProductStatus",
    "Packaging",
]


def _build_keyword_body(
    keywords: str,
    limit: int,
    offset: int,
    in_stock_only: bool,
    rohs_compliant_only: bool,
    has_datasheet: bool,
    exclude_marketplace: bool,
    minimum_quantity_available: int | None,
    category_id: int | None,
    manufacturer_ids: list[int] | None,
    parameter_filters: list[ParameterFilter] | None,
    sort_by: str,
    sort_order: str,
) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    search_opts = []
    if in_stock_only:
        search_opts.append("InStock")
    if rohs_compliant_only:
        search_opts.append("RohsCompliant")
    if has_datasheet:
        search_opts.append("HasDatasheet")
    if search_opts:
        filters["SearchOptions"] = search_opts
    if exclude_marketplace:
        filters["MarketPlaceFilter"] = "ExcludeMarketPlace"
    if minimum_quantity_available:
        filters["MinimumQuantityAvailable"] = minimum_quantity_available
    if manufacturer_ids:
        filters["ManufacturerFilter"] = [{"Id": str(m)} for m in manufacturer_ids]
    if parameter_filters:
        if category_id is None:
            raise ToolError("parameter_filters require category_id (parametric filters are per category).")
        filters["ParameterFilterRequest"] = {
            "CategoryFilter": {"Id": str(category_id)},
            "ParameterFilters": [
                {"ParameterId": pf.parameter_id, "FilterValues": [{"Id": v} for v in pf.value_ids]}
                for pf in parameter_filters
            ],
        }
    elif category_id is not None:
        filters["CategoryFilter"] = [{"Id": str(category_id)}]

    body: dict[str, Any] = {
        "Keywords": keywords,
        "Limit": limit,
        "Offset": offset,
        "FilterOptionsRequest": filters,
    }
    if sort_by != "None":
        body["SortOptions"] = {"Field": sort_by, "SortOrder": sort_order}
    return body


# --------------------------------------------------------------------------
# MCP server and tools
# --------------------------------------------------------------------------

mcp = MCPServer(
    name="parts",
    instructions=(
        "Search Digi-Key and the JLCPCB assembly parts library for electronic components and substitutes.\n\n"
        "DIGI-KEY tools (search_parts, get_search_filters, get_part_details, find_substitutes, "
        "find_similar_parts, get_price_for_quantity):\n"
        "1. search_parts with descriptive keywords (e.g. '10uF 25V 0805 ceramic capacitor').\n"
        "2. For precise requirements, call get_search_filters with the same keywords to find the leaf "
        "category, then with that category_id to get ParameterIds/ValueIds, then search_parts again with "
        "category_id and parameter_filters.\n"
        "3. get_part_details for full specs, all packaging options and price breaks.\n"
        "Substitutes: find_substitutes (Digi-Key's cross-reference list) and find_similar_parts "
        "(exact match on chosen specs in the same category).\n"
        f"Digi-Key prices are in {LOCALE_CURRENCY} for site {LOCALE_SITE}.\n\n"
        "JLCPCB tools (jlc_*), for parts JLCPCB can assemble; LCSC numbers look like C1523:\n"
        "- jlc_search_parts: keywords and/or category, plus attribute_filters with numeric ranges in "
        "SI units (e.g. {name:'Rated Voltage', min:'25V'}). Use jlc_list_categories and "
        "jlc_get_category_attributes to learn category ids and exact attribute names first.\n"
        "- Basic parts have no extended-part setup fee at JLCPCB; Preferred parts usually also avoid it. "
        "Prefer them when they meet the requirements.\n"
        "- To check whether a Digi-Key part is available at JLCPCB, call jlc_search_parts with its "
        "manufacturer part number as keywords.\n"
        "- jlc_find_similar_parts finds same-category alternatives matching chosen attributes.\n"
        "JLCPCB prices are in USD. Data comes from the jlcparts project and is refreshed a few times a day.\n\n"
        "DATASHEETS: get_datasheet downloads a part's datasheet PDF (by LCSC number, Digi-Key/manufacturer "
        "part number, or URL), saves it locally and returns its text. For specific facts (pinout, absolute "
        "maximum ratings, DC bias derating, package dimensions) use search='...' first, then read the "
        "matching pages with pages='...', rather than reading the whole document."
    ),
)

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


@mcp.tool(annotations=READ_ONLY)
async def search_parts(
    keywords: Annotated[str, Field(description="Search text: part number, or description like '3.3V LDO SOT-23 500mA'")],
    limit: Annotated[int, Field(ge=1, le=50, description="Results to return (1-50)")] = 10,
    offset: Annotated[int, Field(ge=0, description="Paging offset")] = 0,
    in_stock_only: bool = False,
    rohs_compliant_only: bool = False,
    has_datasheet: bool = False,
    exclude_marketplace: Annotated[bool, Field(description="Exclude third-party marketplace listings")] = True,
    minimum_quantity_available: Annotated[int | None, Field(description="Only parts with at least this much stock")] = None,
    category_id: Annotated[int | None, Field(description="Restrict to a Digi-Key category (from get_search_filters or a result's category_id)")] = None,
    manufacturer_ids: Annotated[list[int] | None, Field(description="Manufacturer IDs from get_search_filters")] = None,
    parameter_filters: Annotated[list[ParameterFilter] | None, Field(description="Parametric filters; requires category_id")] = None,
    sort_by: SortField = "None",
    sort_order: Literal["Ascending", "Descending"] = "Ascending",
) -> dict[str, Any]:
    """Search Digi-Key for parts by keyword, with optional stock, category, manufacturer and parametric filters.
    Returns each part's key specs, stock, price and packaging options."""
    body = _build_keyword_body(
        keywords, limit, offset, in_stock_only, rohs_compliant_only, has_datasheet,
        exclude_marketplace, minimum_quantity_available, category_id, manufacturer_ids,
        parameter_filters, sort_by, sort_order,
    )
    data = await client.request("POST", "/search/keyword", json_body=body)
    products = data.get("Products") or []
    result: dict[str, Any] = {
        "total_matches": data.get("ProductsCount"),
        "offset": offset,
        "returned": len(products),
        "products": [slim_product(p) for p in products],
    }
    exact = data.get("ExactMatches") or []
    if exact:
        result["exact_matches"] = [slim_product(p) for p in exact]
    return result


@mcp.tool(annotations=READ_ONLY)
async def get_search_filters(
    keywords: Annotated[str, Field(description="Same keywords you would search with (can be empty if category_id is given)")] = "",
    category_id: Annotated[
        int | None,
        Field(description="Leaf category to get parametric filters for (e.g. 60 = Ceramic Capacitors). Omit to first discover which categories the keywords fall into."),
    ] = None,
    in_stock_only: bool = False,
    parameters: Annotated[
        list[str] | None,
        Field(description="Only return these parameters (by name, case-insensitive), e.g. ['Capacitance', 'Package / Case']"),
    ] = None,
    value_contains: Annotated[
        str | None,
        Field(description="Only return values whose text contains this (case-insensitive), e.g. '0805' or 'µF'"),
    ] = None,
    max_values_per_parameter: Annotated[int, Field(ge=1, le=1000)] = 25,
) -> dict[str, Any]:
    """Get the filter options for a search, to use with search_parts(category_id=..., parameter_filters=...).

    Without category_id: returns the leaf categories the keywords' results fall into, plus manufacturers.
    With a leaf category_id: also returns parametric filters (parameter_id + value_ids) and
    manufacturer / packaging / status options. Use `parameters` and `value_contains` to find
    specific values, since some parameters (e.g. Capacitance) have hundreds of values."""

    def _top(items: list[dict[str, Any]] | None, n: int) -> list[dict[str, Any]]:
        items = sorted(items or [], key=lambda x: x.get("ProductCount") or 0, reverse=True)
        return [{"id": i.get("Id"), "name": i.get("Value"), "count": i.get("ProductCount")} for i in items[:n]]

    if category_id is None:
        # Digi-Key only returns parametric filters for a leaf category, and does not return
        # a category breakdown, so sample the top results to see which categories they are in.
        body = _build_keyword_body(
            keywords, 50, 0, in_stock_only, False, False, True, None, None, None, None, "None", "Ascending",
        )
        data = await client.request("POST", "/search/keyword", json_body=body)
        counts: Counter[tuple[int | None, str | None]] = Counter()
        for p in data.get("Products") or []:
            path, leaf = _category_path(p.get("Category"))
            counts[(leaf, path)] += 1
        return {
            "total_matches": data.get("ProductsCount"),
            "categories_in_top_50_results": [
                {"category_id": cid, "category": path, "results": n} for (cid, path), n in counts.most_common()
            ],
            "manufacturers": _top((data.get("FilterOptions") or {}).get("Manufacturers"), 40),
            "next_step": "Call get_search_filters again with a category_id to get parametric filters.",
        }

    body = _build_keyword_body(
        keywords, 1, 0, in_stock_only, False, False, True, None, category_id, None, None, "None", "Ascending",
    )
    data = await client.request("POST", "/search/keyword", json_body=body)
    fo = data.get("FilterOptions") or {}

    wanted = {p.strip().lower() for p in parameters} if parameters else None
    needle = value_contains.lower() if value_contains else None
    params = []
    for pf in fo.get("ParametricFilters") or []:
        name = pf.get("ParameterName") or ""
        if wanted and name.lower() not in wanted:
            continue
        values = pf.get("FilterValues") or []
        if needle:
            values = [v for v in values if needle in (v.get("ValueName") or "").lower()]
        entry: dict[str, Any] = {
            "parameter_id": pf.get("ParameterId"),
            "name": name,
            "total_values": len(values),
            "values": [
                {"value_id": v.get("ValueId"), "value": v.get("ValueName"), "count": v.get("ProductCount")}
                for v in values[:max_values_per_parameter]
            ],
        }
        if len(values) > max_values_per_parameter:
            entry["truncated"] = True
        params.append(entry)

    result: dict[str, Any] = {
        "category_id": category_id,
        "total_matches": data.get("ProductsCount"),
        "parametric_filters": params,
        "manufacturers": _top(fo.get("Manufacturers"), 40),
        "packaging": _top(fo.get("Packaging"), 15),
        "status": _top(fo.get("Status"), 10),
    }
    if not fo.get("ParametricFilters"):
        result["note"] = (
            "No parametric filters returned. This usually means category_id is a parent category; "
            "call without category_id to find the leaf categories."
        )
    return result


@mcp.tool(annotations=READ_ONLY)
async def get_part_details(
    product_number: Annotated[str, Field(description="Digi-Key or manufacturer part number")],
) -> dict[str, Any]:
    """Full details for one part: every parameter (with ParameterIds/ValueIds), all packaging
    options with complete price breaks, compliance info, lead time and datasheet."""
    data = await client.request("GET", f"/search/{_pn(product_number)}/productdetails")
    product = data.get("Product") or data
    return slim_product(product, full=True)


@mcp.tool(annotations=READ_ONLY)
async def find_substitutes(
    product_number: Annotated[str, Field(description="Digi-Key or manufacturer part number")],
    include_recommended: Annotated[bool, Field(description="Also include Digi-Key's 'recommended products' list")] = False,
) -> dict[str, Any]:
    """Digi-Key's own substitute / cross-reference list for a part (e.g. direct, similar,
    upgrade, manufacturer-recommended), with stock and price."""
    data = await client.request("GET", f"/search/{_pn(product_number)}/substitutions")
    # Digi-Key lists one row per packaging (reel, cut tape, Digi-Reel); merge them per part.
    merged: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    for s in data.get("ProductSubstitutes") or []:
        mfr = (s.get("Manufacturer") or {}).get("Name")
        key = (s.get("ManufacturerProductNumber"), mfr)
        entry = merged.get(key)
        if entry is None:
            try:
                price: float | str | None = float(s["UnitPrice"]) if s.get("UnitPrice") else None
            except ValueError:
                price = s.get("UnitPrice")
            entry = merged[key] = {
                "substitute_type": s.get("SubstituteType"),
                "manufacturer_part_number": s.get("ManufacturerProductNumber"),
                "manufacturer": mfr,
                "description": s.get("Description"),
                "unit_price": price,
                "product_url": _abs_url(s.get("ProductUrl")),
                "digikey_part_numbers": [],
            }
        if s.get("DigiKeyProductNumber"):
            entry["digikey_part_numbers"].append(s["DigiKeyProductNumber"])
    subs = list(merged.values())
    result: dict[str, Any] = {
        "part": product_number,
        "substitute_count": len(subs),
        "substitutes": subs,
    }
    if subs:
        result["note"] = (
            "Stock levels are not included in Digi-Key's substitute list; use get_part_details "
            "on a substitute to check stock and full pricing."
        )
    if include_recommended:
        rec = await client.request(
            "GET", f"/search/{_pn(product_number)}/recommendedproducts", params={"limit": 10}
        )
        recs = []
        for group in rec.get("Recommendations") or []:
            for r in group.get("RecommendedProducts") or []:
                recs.append({
                    "manufacturer_part_number": r.get("ManufacturerProductNumber"),
                    "manufacturer": r.get("ManufacturerName"),
                    "digikey_part_number": r.get("DigiKeyProductNumber"),
                    "description": r.get("ProductDescription"),
                    "quantity_available": r.get("QuantityAvailable"),
                    "unit_price": r.get("UnitPrice"),
                    "product_url": _abs_url(r.get("ProductUrl")),
                })
        result["recommended"] = recs
    if not subs:
        result["note"] = (
            "Digi-Key lists no substitutes for this part. Try find_similar_parts to search "
            "the same category for parts with matching specs."
        )
    return result


@mcp.tool(annotations=READ_ONLY)
async def find_similar_parts(
    product_number: Annotated[str, Field(description="Digi-Key or manufacturer part number to find alternatives for")],
    match_parameters: Annotated[
        list[str] | None,
        Field(description=(
            "Names of the parameters that must match exactly, e.g. ['Capacitance', 'Voltage - Rated', "
            "'Package / Case']. Case-insensitive. Omit to get the list of the part's parameters to choose from."
        )),
    ] = None,
    keywords: Annotated[str, Field(description="Optional extra keywords to narrow results")] = "",
    in_stock_only: bool = True,
    limit: Annotated[int, Field(ge=1, le=50)] = 15,
    sort_by: SortField = "Price",
) -> dict[str, Any]:
    """Find alternative parts in the same Digi-Key category whose chosen specs match the given part
    exactly (a parametric cross-reference). Call once without match_parameters to see which
    parameters are available, then again with the ones that matter for your design."""
    data = await client.request("GET", f"/search/{_pn(product_number)}/productdetails")
    product = data.get("Product") or data
    cat_path, cat_id = _category_path(product.get("Category"))
    params = product.get("Parameters") or []
    original_mpn = product.get("ManufacturerProductNumber")

    available = [
        {"name": p.get("ParameterText"), "value": p.get("ValueText")}
        for p in params
        if p.get("ParameterText") and p.get("ValueId") not in (None, "")
    ]
    if not match_parameters:
        return {
            "part": original_mpn,
            "category": cat_path,
            "category_id": cat_id,
            "matchable_parameters": available,
            "next_step": "Call find_similar_parts again with match_parameters set to the names that must match.",
        }

    wanted = {m.strip().lower() for m in match_parameters}
    filters: list[ParameterFilter] = []
    matched: dict[str, str] = {}
    for p in params:
        name = (p.get("ParameterText") or "").strip()
        if name.lower() in wanted and p.get("ParameterId") is not None and p.get("ValueId") not in (None, ""):
            filters.append(ParameterFilter(parameter_id=p["ParameterId"], value_ids=[str(p["ValueId"])]))
            matched[name] = p.get("ValueText")
    unmatched = sorted(wanted - {n.lower() for n in matched})
    if not filters:
        raise ToolError(
            f"None of {match_parameters} match this part's parameters. Available: "
            + ", ".join(a["name"] for a in available)
        )

    body = _build_keyword_body(
        keywords, limit + 1, 0, in_stock_only, False, False, True, None, cat_id, None, filters,
        sort_by, "Ascending",
    )
    res = await client.request("POST", "/search/keyword", json_body=body)
    candidates = [
        slim_product(p) for p in (res.get("Products") or [])
        if p.get("ManufacturerProductNumber") != original_mpn
    ][:limit]
    out: dict[str, Any] = {
        "part": original_mpn,
        "category": cat_path,
        "matched_on": matched,
        "total_matches": res.get("ProductsCount"),
        "alternatives": candidates,
    }
    if unmatched:
        out["ignored_parameters"] = unmatched
    return out


@mcp.tool(annotations=READ_ONLY)
async def get_price_for_quantity(
    product_number: Annotated[str, Field(description="Digi-Key or manufacturer part number")],
    quantity: Annotated[int, Field(ge=1, description="Quantity you want to buy")],
) -> dict[str, Any]:
    """Pricing options for buying a specific quantity of a part (across packaging types),
    including extended price. Useful for comparing cost of candidates at your build quantity."""
    data = await client.request("GET", f"/search/{_pn(product_number)}/pricingbyquantity/{quantity}")

    def _options(opts: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        out = []
        for o in opts or []:
            out.append({
                "pricing_option": o.get("PricingOption"),
                "total_quantity": o.get("TotalQuantityPriced"),
                "total_price": o.get("TotalPrice"),
                "lines": [
                    {
                        "digikey_part_number": l.get("DigiKeyProductNumber"),
                        "packaging": (l.get("PackageType") or {}).get("Name"),
                        "quantity": l.get("QuantityPriced"),
                        "unit_price": l.get("UnitPrice"),
                        "extended_price": l.get("ExtendedPrice"),
                        "minimum_order_qty": l.get("MinimumOrderQuantity"),
                    }
                    for l in o.get("Products") or []
                ],
            })
        return sorted(out, key=lambda x: x["total_price"] if x["total_price"] is not None else float("inf"))

    result: dict[str, Any] = {
        "part": data.get("ManufacturerPartNumber") or product_number,
        "manufacturer": (data.get("Manufacturer") or {}).get("Name"),
        "requested_quantity": data.get("RequestedQuantity", quantity),
        "currency": LOCALE_CURRENCY,
        "options_cheapest_first": _options(data.get("StandardPricingOptions")),
        "product_url": _abs_url(data.get("ProductUrl")),
    }
    if data.get("MyPricingOptions"):
        result["my_pricing_options"] = _options(data.get("MyPricingOptions"))
    return result


# --------------------------------------------------------------------------
# JLCPCB (via jlcparts static data)
# --------------------------------------------------------------------------

jlc_data = jlc.JlcData()


class JlcAttributeFilter(BaseModel):
    name: str = Field(description="Attribute name as shown by jlc_get_category_attributes, e.g. 'Rated Voltage', 'Capacitance', 'Package'")
    min: float | str | None = Field(default=None, description="Minimum, with SI prefix/unit allowed: '25V', '10uF', '4.7k', '0.1'")
    max: float | str | None = Field(default=None, description="Maximum, same format as min")
    equals: str | None = Field(default=None, description="Exact value: a number with units ('100nF') or text ('X7R', '0402')")
    contains: str | None = Field(default=None, description="Case-insensitive substring of the displayed value")


JlcLibrary = Literal["any", "basic", "basic_or_preferred"]
JlcSort = Literal["basic_then_price", "price", "stock", "none"]


async def _jlc(coro: Any) -> Any:
    try:
        return await coro
    except jlc.JlcError as e:
        raise ToolError(str(e)) from e
    except httpx.HTTPError as e:
        raise ToolError(f"Could not reach the jlcparts data site: {e}") from e


def _jlc_meta() -> dict[str, Any]:
    return {"data_as_of": (jlc_data.manifest or {}).get("created")}


@mcp.tool(annotations=READ_ONLY)
async def jlc_search_parts(
    keywords: Annotated[str, Field(description="Words that must all appear in the LCSC number, manufacturer part number or description, e.g. 'AMS1117 3.3' or 'C1523'. Can be empty when category is given.")] = "",
    category: Annotated[str | int | None, Field(description="JLCPCB category id or name, e.g. 49 or 'Multilayer Ceramic Capacitors MLCC - SMD/SMT' (from jlc_list_categories)")] = None,
    attribute_filters: Annotated[list[JlcAttributeFilter] | None, Field(description="Requirements on attributes; all must match")] = None,
    library_type: Annotated[JlcLibrary, Field(description="'basic' = no extended-part fee; 'basic_or_preferred' also allows Preferred parts")] = "any",
    min_stock: Annotated[int, Field(ge=0, description="Only parts with at least this much JLCPCB stock")] = 1,
    quantity: Annotated[int, Field(ge=1, description="Quantity used to pick the price tier for sorting and unit_price_usd")] = 1,
    sort_by: JlcSort = "basic_then_price",
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """Search the JLCPCB assembly parts library (via jlcparts) by keywords, category and attribute requirements.
    Returns LCSC numbers, Basic/Extended/Preferred library type, stock, price at the given quantity,
    and attributes."""

    async def run() -> dict[str, Any]:
        await jlc_data.ensure_loaded()
        words = [w.lower() for w in keywords.split() if w]
        cat_ids = jlc.resolve_categories(jlc_data, category)
        if not words and not cat_ids:
            raise jlc.JlcError("Give keywords, a category, or both.")

        if cat_ids:
            shards = [s for cid in cat_ids for s in jlc_data.categories[cid]["shards"]]
            parts = await jlc_data.rows_from_shards(shards)
            if words:
                parts = [p for p in parts if all(w in p.search_text() for w in words)]
        else:
            matches = await jlc_data.text_search(words)
            if sum(len(v) for v in matches.values()) > 60000:
                raise jlc.JlcError("Too many keyword matches; add a category or more specific keywords.")
            parts = await jlc_data.rows_from_shards(matches.keys(), matches)

        flts = [f.model_dump() for f in attribute_filters or []]
        unknown = []
        if flts and parts:
            names = {n.lower() for p in parts[:2000] for n in p.attributes}
            unknown = [f["name"] for f in flts if f["name"].lower() not in names]
        selected = [
            p for p in parts
            if p.stock >= min_stock
            and jlc.library_ok(p, library_type)
            and all(jlc.attribute_matches(p, f) for f in flts)
        ]
        selected = jlc.sort_parts(selected, sort_by, quantity)
        result: dict[str, Any] = {
            "total_matches": len(selected),
            "candidates_before_filters": len(parts),
            "returned": min(limit, len(selected)),
            "parts": [p.to_dict(quantity) for p in selected[:limit]],
            **_jlc_meta(),
        }
        if cat_ids:
            result["categories_searched"] = [
                f"{c} = {jlc_data.categories[c]['category']} / {jlc_data.categories[c]['subcategory']}" for c in cat_ids
            ]
        if unknown:
            result["warning"] = (
                f"No candidate has attribute(s) {unknown}; check exact names with jlc_get_category_attributes."
            )
        return result

    return await _jlc(run())


@mcp.tool(annotations=READ_ONLY)
async def jlc_list_categories(
    search: Annotated[str, Field(description="Filter by text in the category or subcategory name, e.g. 'capacitor', 'LDO', 'MOSFET'. Empty lists the top-level groups.")] = "",
) -> dict[str, Any]:
    """List JLCPCB part categories with ids and part counts."""

    async def run() -> dict[str, Any]:
        await jlc_data.ensure_loaded()
        cats = list(jlc_data.categories.values())
        if not search.strip():
            groups: Counter[str] = Counter()
            subs: Counter[str] = Counter()
            for c in cats:
                groups[c["category"]] += c["componentCount"]
                subs[c["category"]] += 1
            return {
                "top_level_groups": [
                    {"category": g, "parts": n, "subcategories": subs[g]} for g, n in groups.most_common()
                ],
                "next_step": "Call again with search='<group or keyword>' to get subcategory ids.",
                **_jlc_meta(),
            }
        needle = search.strip().lower()
        found = [c for c in cats if needle in f"{c['category']} / {c['subcategory']}".lower()]
        found.sort(key=lambda c: -c["componentCount"])
        return {
            "matches": len(found),
            "categories": [
                {"category_id": c["id"], "category": c["category"], "subcategory": c["subcategory"], "parts": c["componentCount"]}
                for c in found[:100]
            ],
            **_jlc_meta(),
        }

    return await _jlc(run())


@mcp.tool(annotations=READ_ONLY)
async def jlc_get_category_attributes(
    category: Annotated[str | int, Field(description="JLCPCB category id or name")],
    attributes: Annotated[list[str] | None, Field(description="Only summarise these attribute names")] = None,
    in_stock_only: bool = True,
    library_type: JlcLibrary = "any",
    max_values: Annotated[int, Field(ge=1, le=200)] = 15,
) -> dict[str, Any]:
    """Summarise the attributes of parts in a JLCPCB category: exact attribute names, most common
    values and numeric ranges. Use this to write attribute_filters for jlc_search_parts."""

    async def run() -> dict[str, Any]:
        await jlc_data.ensure_loaded()
        cat_ids = jlc.resolve_categories(jlc_data, category)
        shards = [s for cid in cat_ids for s in jlc_data.categories[cid]["shards"]]
        parts = await jlc_data.rows_from_shards(shards)
        parts = [p for p in parts if (not in_stock_only or p.stock > 0) and jlc.library_ok(p, library_type)]
        wanted = {a.lower() for a in attributes} if attributes else None
        return {
            "categories": [
                f"{c} = {jlc_data.categories[c]['category']} / {jlc_data.categories[c]['subcategory']}" for c in cat_ids
            ],
            "parts_considered": len(parts),
            "library_types": dict(Counter(p.library_type for p in parts)),
            "attributes": jlc.summarize_attributes(parts, wanted, max_values),
            **_jlc_meta(),
        }

    return await _jlc(run())


@mcp.tool(annotations=READ_ONLY)
async def jlc_get_part(
    lcsc: Annotated[str, Field(description="LCSC / JLCPCB part number, e.g. C1523")],
    quantity: Annotated[int, Field(ge=1)] = 1,
) -> dict[str, Any]:
    """Full details of one JLCPCB part: all attributes, every price tier, stock, library type,
    datasheet and links."""

    async def run() -> dict[str, Any]:
        part = await jlc_data.get_part(lcsc)
        if part is None:
            raise jlc.JlcError(
                f"{lcsc} is not in the jlcparts catalogue (it may be out of stock for a long time or not "
                "offered for assembly). Try jlc_search_parts with its manufacturer part number."
            )
        return {**part.to_dict(quantity, full=True), **_jlc_meta()}

    return await _jlc(run())


@mcp.tool(annotations=READ_ONLY)
async def jlc_find_similar_parts(
    lcsc: Annotated[str, Field(description="LCSC / JLCPCB part number to find alternatives for")],
    match_attributes: Annotated[
        list[str] | None,
        Field(description="Attribute names that must have the same value, e.g. ['Capacitance', 'Rated Voltage', 'Package']. Omit to list the part's attributes."),
    ] = None,
    library_type: JlcLibrary = "any",
    min_stock: Annotated[int, Field(ge=0)] = 1,
    quantity: Annotated[int, Field(ge=1)] = 1,
    sort_by: JlcSort = "basic_then_price",
    limit: Annotated[int, Field(ge=1, le=50)] = 15,
) -> dict[str, Any]:
    """Find JLCPCB alternatives in the same category whose chosen attributes match the given part,
    e.g. to swap an Extended part for a Basic one. Call without match_attributes first to see the
    part's attributes."""

    async def run() -> dict[str, Any]:
        part = await jlc_data.get_part(lcsc)
        if part is None:
            raise jlc.JlcError(f"{lcsc} is not in the jlcparts catalogue.")
        attrs = {k: v for k, v in part.attributes.items() if k not in ("Manufacturer", "Basic/Extended")}
        if not match_attributes:
            return {
                "part": part.to_dict(quantity),
                "matchable_attributes": {k: jlc.format_attribute(v) for k, v in attrs.items()},
                "next_step": "Call again with match_attributes set to the names that must match.",
                **_jlc_meta(),
            }
        chosen: dict[str, dict[str, Any]] = {}
        missing = []
        for name in match_attributes:
            a = part.attribute(name)
            if a is None:
                missing.append(name)
            else:
                chosen[name] = a
        if not chosen:
            raise jlc.JlcError(f"Part has none of {match_attributes}. Its attributes: {', '.join(attrs)}")

        cat = jlc_data.categories.get(part.category_id or -1)
        if not cat:
            raise jlc.JlcError("Part's category is not in the current data build.")
        candidates = await jlc_data.rows_from_shards(cat["shards"])
        selected = []
        for p in candidates:
            if p.lcsc == part.lcsc or p.stock < min_stock or not jlc.library_ok(p, library_type):
                continue
            if all((pa := p.attribute(n)) is not None and jlc.same_attribute(a, pa) for n, a in chosen.items()):
                selected.append(p)
        selected = jlc.sort_parts(selected, sort_by, quantity)
        out: dict[str, Any] = {
            "part": f"{part.lcsc} {part.mpn} ({part.library_type})",
            "category": f"{cat['category']} / {cat['subcategory']}",
            "matched_on": {n: jlc.format_attribute(a) for n, a in chosen.items()},
            "total_matches": len(selected),
            "alternatives": [p.to_dict(quantity) for p in selected[:limit]],
            **_jlc_meta(),
        }
        if missing:
            out["ignored_attributes"] = missing
        return out

    return await _jlc(run())


# --------------------------------------------------------------------------
# Datasheets
# --------------------------------------------------------------------------


_datasheet_url_cache: dict[tuple[str, str], tuple[str, str]] = {}


async def _datasheet_url_for(part_number: str, source: str) -> tuple[str, str]:
    """Return (url, where_it_came_from) for a part number (remembered for this server process)."""
    key = (part_number.strip().upper(), source)
    if key not in _datasheet_url_cache:
        _datasheet_url_cache[key] = await _lookup_datasheet_url(part_number, source)
    return _datasheet_url_cache[key]


async def _lookup_datasheet_url(part_number: str, source: str) -> tuple[str, str]:
    pn = part_number.strip()
    looks_lcsc = re.fullmatch(r"[Cc]\d+", pn) is not None
    if source == "jlc" or (source == "auto" and looks_lcsc):
        try:
            part = await jlc_data.get_part(pn)
        except jlc.JlcError:
            part = None
        if part is not None:
            url = part._get("datasheet")
            if url:
                return url, f"JLCPCB {part.lcsc} ({part.mpn})"
            if source == "jlc":
                raise ToolError(f"JLCPCB has no datasheet link for {part.lcsc}.")
        elif source == "jlc":
            raise ToolError(f"{pn} is not in the JLCPCB (jlcparts) catalogue.")
    data = await client.request("GET", f"/search/{_pn(pn)}/productdetails")
    product = data.get("Product") or data
    url = product.get("DatasheetUrl")
    if not url:
        raise ToolError(f"Digi-Key has no datasheet link for {pn}.")
    return url, f"Digi-Key {product.get('ManufacturerProductNumber') or pn}"


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_datasheet(
    part_number: Annotated[str | None, Field(description="LCSC number (e.g. C1525), Digi-Key part number or manufacturer part number")] = None,
    url: Annotated[str | None, Field(description="Datasheet URL to fetch directly (e.g. a datasheet_url from a search result)")] = None,
    source: Annotated[Literal["auto", "digikey", "jlc"], Field(description="Where to look up the datasheet link; auto = JLCPCB for C-numbers, else Digi-Key")] = "auto",
    search: Annotated[str | None, Field(description="Find this text (case-insensitive) and return snippets with page numbers instead of full pages")] = None,
    pages: Annotated[str | None, Field(description="Pages to return, 1-based, e.g. '1-3,7'. Default: first 3 pages")] = None,
    format: Annotated[
        Literal["markdown", "text"],
        Field(description="'markdown' keeps tables and text inside images (about 1s per page the first time, then cached); 'text' is faster plain text"),
    ] = "markdown",
    max_chars: Annotated[int, Field(ge=1000, le=100_000, description="Maximum characters of page text to return")] = 20_000,
) -> dict[str, Any]:
    """Download a part's datasheet PDF, save it locally (cached), and return its pages as Markdown
    (tables preserved) so specs can be read directly. Use `search` to locate a topic (e.g.
    'Absolute Maximum', 'pin', 'DC bias'; returns plain-text snippets with page numbers), then
    `pages` to read those pages."""
    if not url and not part_number:
        raise ToolError("Give a part_number or a url.")
    origin = "given URL"
    if not url:
        url, origin = await _datasheet_url_for(part_number or "", source)
    label = part_number or Path(urlparse(url).path).stem or "datasheet"
    try:
        pdf_path, cached = await datasheets.download(_abs_url(url) or url, label)
        texts = await asyncio.to_thread(datasheets.page_texts, pdf_path)
        selected = markdown = None
        if not search:
            selected = datasheets.select_pages(texts, pages, max_chars, format)
            if format == "markdown" and selected:
                markdown = await datasheets.page_markdown(pdf_path, selected)
        result = datasheets.build_result(
            pdf_path, texts, pages=pages, search=search, max_chars=max_chars,
            fmt=format, selected=selected, markdown=markdown,
        )
    except datasheets.DatasheetError as e:
        raise ToolError(f"{e} (datasheet link: {url})") from e
    return {"datasheet_url": _abs_url(url) or url, "source": origin, "cached": cached, **result}


# --------------------------------------------------------------------------
# Entry point: stdio (Claude Code / Claude Desktop) or HTTP (ChatGPT, remote clients)
# --------------------------------------------------------------------------


class _BearerAuth:
    """Reject HTTP requests without 'Authorization: Bearer <token>' (when a token is configured)."""

    def __init__(self, app: Any, token: str) -> None:
        self.app, self.token = app, token

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and self.token:
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            if headers.get("authorization", "") != f"Bearer {self.token}":
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await self.app(scope, receive, send)


def run_http(host: str, port: int) -> None:
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    path = "/" + os.environ.get("MCP_HTTP_PATH", "/mcp").strip().strip("/")
    allowed = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if "*" in allowed:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    else:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "127.0.0.1", "localhost", *allowed],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", *(f"https://{h}" for h in allowed)],
        )
    app: Any = mcp.streamable_http_app(
        streamable_http_path=path, stateless_http=True, transport_security=security, host=host,
    )
    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    if token:
        app = _BearerAuth(app, token)

    import sys
    print(f"Parts MCP server (HTTP) on http://{host}:{port}{path}", file=sys.stderr)
    print("  bearer token: " + ("required" if token else "not set"), file=sys.stderr)
    print("  extra allowed hosts: " + (", ".join(allowed) or "none (localhost only)"), file=sys.stderr)
    uvicorn.run(app, host=host, port=port, log_level="warning")


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Digi-Key + JLCPCB parts search MCP server")
    parser.add_argument("--http", action="store_true", help="Serve over streamable HTTP instead of stdio")
    parser.add_argument("--host", default=os.environ.get("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MCP_PORT", "8000")))
    args = parser.parse_args()
    if args.http:
        run_http(args.host, args.port)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
