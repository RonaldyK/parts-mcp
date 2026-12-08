"""JLCPCB parts search, backed by the jlcparts static data files.

jlcparts (https://github.com/yaqwsx/jlcparts) has no server API. Its GitHub workflow
rebuilds the JLCPCB catalogue three times a day and publishes static files to
https://yaqwsx.github.io/jlcparts/data/:

  manifest.json              categories, shard lists, file sha256s, search-index layout
  attributes-lut.json.gz     [name, {format, primary, values: {key: [value, unit_kind]}}]
  components-*.jsonl.gz      1000 parts per shard; first line is the column schema
  lookup-NNNNN.json.gz       {"C1234": shard file} for LCSC numbers in a 100k bucket
  search-trigrams-*.tsv.gz   "gram \t lcsc \t shard \t text" rows for full-text search
  search-index.tsv.gz        "lcsc \t shard \t text" for every part (fallback)

This module downloads only the files a query needs, caches them on disk keyed by
sha256 (so a new data build is picked up automatically), and searches them locally.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import math
import os
import re
import time
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path
from typing import Any, Iterable

import httpx

DATA_URL = os.environ.get("JLC_DATA_URL", "https://yaqwsx.github.io/jlcparts/data").rstrip("/")
CACHE_DIR = Path(os.environ.get("JLC_CACHE_DIR", Path(__file__).resolve().parent / ".jlc_cache"))
MANIFEST_MAX_AGE_S = 6 * 3600
MAX_CACHED_ROWS = 120_000  # parsed rows kept in memory across shards
DOWNLOAD_CONCURRENCY = 8


class JlcError(Exception):
    pass


# --------------------------------------------------------------------------
# Units: formatting and parsing
# --------------------------------------------------------------------------

_SI_UNITS = {
    "resistance": "Ω", "voltage": "V", "current": "A", "power": "W", "energy": "J",
    "capacitance": "F", "frequency": "Hz", "data_rate": "bps", "slew_rate": "V/s",
    "melting_i2t": "A²s", "luminous_intensity": "cd", "radiant_intensity": "W/sr",
    "magnetic_flux_density": "T", "length": "m", "inductance": "H", "charge": "C",
    "time": "s", "voltage_noise_density": "V/√Hz", "voltage_temperature_drift": "V/°C",
    "power_temperature_drift": "W/°C",
}
_SUFFIX_UNITS = {
    "percentage": "%", "ppm": " ppm", "temperature": "°C", "kelvin": " K", "angle": "°",
    "decibel": " dB", "decibel_milliwatt": " dBm", "temperature_coefficient": " ppm/°C",
    "lsb": " LSB", "rotational_speed": " rpm", "area_mm2": " mm²",
}
_NUMERIC_KINDS = set(_SI_UNITS) | set(_SUFFIX_UNITS) | {"count", "ratio", "data_size", "awg"}
_PREFIXES = [(1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p"), (1e-15, "f")]
_PARSE_PREFIX = {"G": 1e9, "M": 1e6, "k": 1e3, "K": 1e3, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _fmt_num(v: float) -> str:
    return f"{v:.4g}"


def format_quantity(value: Any, kind: str) -> str:
    if value in (None, "NaN") or (isinstance(value, float) and not math.isfinite(value)):
        return "-"
    if not _is_num(value):
        return str(value)
    if kind in _SI_UNITS:
        unit = _SI_UNITS[kind]
        if value == 0:
            return f"0{unit}"
        for scale, prefix in _PREFIXES:
            if abs(value) >= scale * 0.99995:
                return f"{_fmt_num(value / scale)}{prefix}{unit}"
        return f"{value:.3g}{unit}"
    if kind in _SUFFIX_UNITS:
        return f"{_fmt_num(value)}{_SUFFIX_UNITS[kind]}"
    return _fmt_num(value) if isinstance(value, float) else str(value)


def parse_quantity(text: Any) -> float:
    """Parse '10uF', '25V', '4.7k', '100 mΩ', '1e-6' or a number into a base-unit float."""
    if _is_num(text):
        return float(text)
    s = str(text).strip().replace(",", "")
    m = re.match(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([GMkKmuµμnpf]?)", s)
    if not m:
        raise JlcError(f"Cannot parse a number from {text!r}. Use e.g. 10uF, 25V, 4.7k or 0.1.")
    value = float(m.group(1))
    prefix = m.group(2)
    if prefix:
        # SI convention: m = milli, M = mega. "5mm" -> 0.005 (lengths are stored in metres).
        value *= _PARSE_PREFIX[prefix]
    return value


# --------------------------------------------------------------------------
# Attribute helpers
# --------------------------------------------------------------------------


def format_attribute(attr: dict[str, Any]) -> str:
    fmt = attr.get("format") or "${" + str(attr.get("primary")) + "}"
    values = attr.get("values") or {}
    # Symmetric ranges such as tolerance "-10% ~ 10%" read better as "±10%".
    keys = list(values)
    if len(keys) == 2:
        lo = next((k for k in keys if k.endswith(" min")), None)
        hi = next((k for k in keys if k.endswith(" max")), None)
        if lo and hi and _is_num(values[lo][0]) and _is_num(values[hi][0]) and values[lo][0] == -values[hi][0] != 0:
            return "±" + format_quantity(values[hi][0], values[hi][1])

    def repl(m: re.Match[str]) -> str:
        v = values.get(m.group(1))
        return format_quantity(v[0], v[1]) if v else "-"

    return re.sub(r"\$\{([^}]+)\}", repl, fmt)


def attribute_number(attr: dict[str, Any]) -> float | None:
    values = attr.get("values") or {}
    primary = attr.get("primary")
    if primary not in values:
        return None
    val, kind = values[primary][0], values[primary][1]
    if primary.endswith(" min"):
        hi = values.get(primary[:-4] + " max")
        if hi and _is_num(hi[0]) and _is_num(val) and val == -hi[0]:
            return abs(hi[0])
    if kind in _NUMERIC_KINDS and _is_num(val):
        return float(val)
    return None


def attribute_text_value(attr: dict[str, Any]) -> str:
    values = attr.get("values") or {}
    primary = attr.get("primary")
    if primary in values and not _is_num(values[primary][0]):
        return str(values[primary][0])
    return format_attribute(attr)


# --------------------------------------------------------------------------
# Data store
# --------------------------------------------------------------------------


class JlcData:
    def __init__(self) -> None:
        self._http = httpx.AsyncClient(timeout=120.0, follow_redirects=True)
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
        self.manifest: dict[str, Any] | None = None
        self._manifest_loaded_at = 0.0
        self.lut: list[Any] = []
        self.categories: dict[int, dict[str, Any]] = {}
        self._shards: OrderedDict[str, tuple[dict[str, int], list[list[Any]]]] = OrderedDict()
        self._cached_rows = 0

    # ---- files ---------------------------------------------------------------

    async def _download(self, url: str) -> bytes:
        async with self._sem:
            resp = await self._http.get(url)
        if resp.status_code != 200:
            raise JlcError(f"jlcparts download failed ({resp.status_code}): {url}")
        return resp.content

    @staticmethod
    def _decompress(data: bytes) -> bytes:
        return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data

    def _cache_path(self, name: str) -> Path:
        sha = ((self.manifest or {}).get("files", {}).get(name) or {}).get("sha256", "nosha")
        return CACHE_DIR / f"{sha[:16]}_{name}"

    async def _file_bytes(self, name: str) -> bytes:
        path = self._cache_path(name)
        if path.exists():
            return self._decompress(path.read_bytes())
        data = await self._download(f"{DATA_URL}/{name}")
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)
        return self._decompress(data)

    async def ensure_loaded(self) -> None:
        if self.manifest and time.time() - self._manifest_loaded_at < MANIFEST_MAX_AGE_S:
            return
        async with self._lock:
            if self.manifest and time.time() - self._manifest_loaded_at < MANIFEST_MAX_AGE_S:
                return
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            mpath = CACHE_DIR / "manifest.json"
            try:
                raw = await self._download(f"{DATA_URL}/manifest.json")
                mpath.write_bytes(raw)
            except (httpx.HTTPError, JlcError):
                if not mpath.exists():
                    raise
                raw = mpath.read_bytes()  # offline: fall back to the last manifest
            manifest = json.loads(self._decompress(raw))
            old_created = (self.manifest or {}).get("created")
            self.manifest = manifest
            self._manifest_loaded_at = time.time()
            self.categories = {c["id"]: c for c in manifest["categories"]}
            if manifest.get("created") != old_created:
                self._shards.clear()
                self._cached_rows = 0
            self.lut = json.loads(await self._file_bytes(manifest["attributesLut"]))
            self._prune_cache()

    def _prune_cache(self) -> None:
        """Delete cached files that belong to an older data build."""
        files = (self.manifest or {}).get("files", {})
        keep = {self._cache_path(n).name for n in files} | {"manifest.json"}
        for p in CACHE_DIR.iterdir():
            if p.is_file() and p.name not in keep:
                try:
                    p.unlink()
                except OSError:
                    pass

    # ---- shards --------------------------------------------------------------

    async def shard(self, name: str) -> tuple[dict[str, int], list[list[Any]]]:
        if name in self._shards:
            self._shards.move_to_end(name)
            return self._shards[name]
        text = (await self._file_bytes(name)).decode("utf-8")
        lines = [ln for ln in text.splitlines() if ln]
        schema = json.loads(lines[0])
        rows = [json.loads(ln) for ln in lines[1:]]
        self._shards[name] = (schema, rows)
        self._cached_rows += len(rows)
        while self._cached_rows > MAX_CACHED_ROWS and len(self._shards) > 1:
            _, (_, old_rows) = self._shards.popitem(last=False)
            self._cached_rows -= len(old_rows)
        return schema, rows

    async def rows_from_shards(self, names: Iterable[str], keep: dict[str, set[str]] | None = None) -> list["Part"]:
        names = list(dict.fromkeys(names))
        loaded = await asyncio.gather(*(self.shard(n) for n in names))
        out: list[Part] = []
        for name, (schema, rows) in zip(names, loaded):
            wanted = keep.get(name) if keep is not None else None
            li = schema["lcsc"]
            for r in rows:
                if wanted is None or r[li] in wanted:
                    out.append(Part(self, schema, r))
        return out

    # ---- lookup and search -----------------------------------------------------

    async def find_shard_for(self, lcsc: str) -> str | None:
        assert self.manifest
        num = int(lcsc[1:])
        bucket = str(num // int(self.manifest.get("lookupBucketSize", 100000)))
        fname = (self.manifest.get("lookupBuckets") or {}).get(bucket)
        if not fname:
            return None
        lookup = json.loads(await self._file_bytes(fname))
        return lookup.get(lcsc)

    async def get_part(self, lcsc: str) -> "Part | None":
        await self.ensure_loaded()
        lcsc = normalize_lcsc(lcsc)
        shard = await self.find_shard_for(lcsc)
        if not shard:
            return None
        parts = await self.rows_from_shards([shard], {shard: {lcsc}})
        return parts[0] if parts else None

    async def text_search(self, words: list[str]) -> dict[str, set[str]]:
        """Return {shard: {lcsc,...}} for parts whose index text contains every word."""
        assert self.manifest
        tri = self.manifest.get("searchTrigrams") or {}
        gram_size = int(tri.get("gramSize", 3))
        best = None
        for w in words:
            for i in range(0, len(w) - gram_size + 1):
                g = w[i:i + gram_size]
                b = (tri.get("buckets") or {}).get(g)
                if b is None:
                    # Not every trigram is indexed (e.g. ones with punctuation), so skip it,
                    # as the jlcparts frontend does; the final substring check still applies.
                    continue
                if best is None or b["rows"] < best[1]["rows"]:
                    best = (g, b)
        matches: dict[str, set[str]] = defaultdict(set)
        if best:
            gram, bucket = best
            text = (await self._file_bytes(bucket["file"])).decode("utf-8")
            prefix = gram + "\t"
            for line in text.splitlines():
                if not line.startswith(prefix):
                    continue
                parts = line.split("\t", 3)
                if len(parts) == 4 and all(w in parts[3] for w in words):
                    matches[parts[2]].add(parts[1])
        else:
            text = (await self._file_bytes(self.manifest["searchIndex"])).decode("utf-8")
            for line in text.splitlines():
                parts = line.split("\t", 2)
                if len(parts) == 3 and all(w in parts[2] for w in words):
                    matches[parts[1]].add(parts[0])
        return matches


def normalize_lcsc(lcsc: str) -> str:
    s = lcsc.strip().upper()
    if not re.fullmatch(r"C\d+", s):
        if s.isdigit():
            return "C" + s
        raise JlcError(f"{lcsc!r} is not an LCSC/JLCPCB part number (expected e.g. C1523).")
    return s


# --------------------------------------------------------------------------
# Part wrapper
# --------------------------------------------------------------------------


class Part:
    __slots__ = ("_data", "_schema", "_row", "_attrs")

    def __init__(self, data: JlcData, schema: dict[str, int], row: list[Any]) -> None:
        self._data, self._schema, self._row = data, schema, row
        self._attrs: dict[str, dict[str, Any]] | None = None

    def _get(self, key: str) -> Any:
        i = self._schema.get(key)
        return self._row[i] if i is not None and i < len(self._row) else None

    @property
    def lcsc(self) -> str:
        return self._get("lcsc")

    @property
    def mpn(self) -> str:
        return self._get("mfr") or ""

    @property
    def description(self) -> str:
        return self._get("description") or ""

    @property
    def stock(self) -> int:
        return self._get("stock") or 0

    @property
    def category_id(self) -> int | None:
        return self._get("subcategory")

    @property
    def attributes(self) -> dict[str, dict[str, Any]]:
        if self._attrs is None:
            lut = self._data.lut
            out: dict[str, dict[str, Any]] = {}
            for aid in self._get("attributes") or []:
                if 0 <= aid < len(lut):
                    name, attr = lut[aid]
                    out[name] = attr
            self._attrs = out
        return self._attrs

    def attribute(self, name: str) -> dict[str, Any] | None:
        attrs = self.attributes
        if name in attrs:
            return attrs[name]
        low = name.lower()
        for k, v in attrs.items():
            if k.lower() == low:
                return v
        return None

    @property
    def library_type(self) -> str:
        a = self.attributes.get("Basic/Extended")
        return attribute_text_value(a) if a else "Extended"

    @property
    def manufacturer(self) -> str | None:
        a = self.attributes.get("Manufacturer")
        return attribute_text_value(a) if a else None

    @property
    def price_tiers(self) -> list[dict[str, Any]]:
        return self._get("price") or []

    def unit_price(self, qty: int) -> float | None:
        tiers = [t for t in self.price_tiers if _is_num(t.get("price"))]
        if not tiers:
            return None
        for t in tiers:
            lo = t.get("qFrom") or 0
            hi = t.get("qTo")
            if qty >= lo and (hi is None or qty <= hi):
                return t["price"]
        return tiers[0]["price"] if qty < (tiers[0].get("qFrom") or 0) else tiers[-1]["price"]

    def search_text(self) -> str:
        return f"{self.lcsc} {self.mpn} {self.description}".lower()

    def to_dict(self, quantity: int, full: bool = False) -> dict[str, Any]:
        cat = self._data.categories.get(self.category_id or -1) or {}
        skip = {"Basic/Extended", "Manufacturer"}
        attrs = {k: format_attribute(v) for k, v in self.attributes.items() if k not in skip}
        attrs = {k: v for k, v in attrs.items() if v not in ("-", "")}
        tiers = [
            {"qty_from": t.get("qFrom"), "qty_to": t.get("qTo"), "unit_price_usd": t.get("price")}
            for t in self.price_tiers
        ]
        out: dict[str, Any] = {
            "lcsc": self.lcsc,
            "manufacturer_part_number": self.mpn,
            "manufacturer": self.manufacturer,
            "description": self.description,
            "category": f"{cat.get('category')} / {cat.get('subcategory')}" if cat else None,
            "category_id": self.category_id,
            "library_type": self.library_type,
            "stock": self.stock,
            "quantity": quantity,
            "unit_price_usd": self.unit_price(quantity),
            "price_tiers": tiers if full else tiers[:4],
            "attributes": attrs,
            "datasheet_url": self._get("datasheet"),
            "jlcpcb_url": f"https://jlcpcb.com/parts/componentSearch?searchTxt={self.lcsc}",
            "lcsc_url": f"https://www.lcsc.com/search?q={self.lcsc}",
        }
        if full:
            out["solder_joints"] = self._get("joints")
            img = self._get("img")
            if img:
                out["image_url"] = f"https://assets.lcsc.com/images/lcsc/900x900/{img}"
        return {k: v for k, v in out.items() if v not in (None, [], {})}


# --------------------------------------------------------------------------
# Query helpers used by the MCP tools
# --------------------------------------------------------------------------


def resolve_categories(data: JlcData, category: str | int | None) -> list[int]:
    if category is None or category == "":
        return []
    if isinstance(category, int) or str(category).strip().isdigit():
        cid = int(category)
        if cid not in data.categories:
            raise JlcError(f"Unknown JLCPCB category id {cid}. Use jlc_list_categories.")
        return [cid]
    needle = str(category).strip().lower()
    exact = [c["id"] for c in data.categories.values() if c["subcategory"].lower() == needle]
    if exact:
        return exact
    found = [
        c for c in data.categories.values()
        if needle in f"{c['category']} / {c['subcategory']}".lower()
    ]
    if not found:
        raise JlcError(f"No JLCPCB category matches {category!r}. Use jlc_list_categories to browse.")
    if len(found) > 12:
        sample = ", ".join(f"{c['id']}={c['subcategory']}" for c in found[:12])
        raise JlcError(
            f"{len(found)} categories match {category!r}; be more specific or pass an id. First matches: {sample}"
        )
    return [c["id"] for c in found]


def attribute_matches(part: Part, flt: dict[str, Any]) -> bool:
    attr = part.attribute(flt["name"])
    if attr is None:
        return False
    if flt.get("min") is not None or flt.get("max") is not None:
        num = attribute_number(attr)
        if num is None:
            return False
        if flt.get("min") is not None and num < parse_quantity(flt["min"]) * (1 - 1e-9):
            return False
        if flt.get("max") is not None and num > parse_quantity(flt["max"]) * (1 + 1e-9):
            return False
    if flt.get("equals") is not None:
        target = str(flt["equals"]).strip().lower()
        num = attribute_number(attr)
        if num is not None and re.match(r"^\s*[-+]?[\d.]", target):
            try:
                t = parse_quantity(target)
                if not math.isclose(num, t, rel_tol=1e-6, abs_tol=1e-15):
                    return False
            except JlcError:
                return False
        elif target not in (attribute_text_value(attr).lower(), format_attribute(attr).lower()):
            return False
    if flt.get("contains") is not None:
        if str(flt["contains"]).lower() not in format_attribute(attr).lower():
            return False
    return True


def same_attribute(a: dict[str, Any], b: dict[str, Any]) -> bool:
    na, nb = attribute_number(a), attribute_number(b)
    if na is not None and nb is not None:
        return math.isclose(na, nb, rel_tol=1e-6, abs_tol=1e-15)
    return format_attribute(a).lower() == format_attribute(b).lower()


def library_ok(part: Part, library_type: str) -> bool:
    if library_type == "basic":
        return part.library_type == "Basic"
    if library_type == "basic_or_preferred":
        return part.library_type in ("Basic", "Preferred")
    return True


_LIB_RANK = {"Basic": 0, "Preferred": 1}


def sort_parts(parts: list[Part], sort_by: str, quantity: int) -> list[Part]:
    def price(p: Part) -> float:
        v = p.unit_price(quantity)
        return v if v is not None else float("inf")

    if sort_by == "price":
        return sorted(parts, key=price)
    if sort_by == "stock":
        return sorted(parts, key=lambda p: -p.stock)
    if sort_by == "basic_then_price":
        return sorted(parts, key=lambda p: (_LIB_RANK.get(p.library_type, 2), price(p)))
    return parts


def summarize_attributes(parts: list[Part], wanted: set[str] | None, max_values: int) -> list[dict[str, Any]]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    nums: dict[str, list[float]] = defaultdict(list)
    for p in parts:
        for name, attr in p.attributes.items():
            if name in ("Manufacturer",) or (wanted and name.lower() not in wanted):
                continue
            counts[name][format_attribute(attr)] += 1
            n = attribute_number(attr)
            if n is not None:
                nums[name].append(n)
    out = []
    for name, c in sorted(counts.items(), key=lambda kv: -sum(kv[1].values())):
        entry: dict[str, Any] = {
            "name": name,
            "parts_with_value": sum(c.values()),
            "distinct_values": len(c),
            "top_values": [{"value": v, "count": n} for v, n in c.most_common(max_values)],
        }
        if nums.get(name):
            kind = None
            for p in parts:
                a = p.attributes.get(name)
                if a and a.get("primary") in (a.get("values") or {}):
                    kind = a["values"][a["primary"]][1]
                    break
            entry["numeric_range"] = [format_quantity(min(nums[name]), kind or ""), format_quantity(max(nums[name]), kind or "")]
        out.append(entry)
    return out
