"""Download datasheet PDFs, cache them locally, and extract their text for the AI to read.

Hybrid extraction:
  * Plain text (pypdf) for the whole document: fast, used for search. Cached as <name>.pages.json.
  * Markdown (pymupdf4llm) only for the pages actually returned: keeps tables and text inside
    images, which plain text often scrambles or drops. Cached per page as <name>.md.json.

Markdown conversion runs in a child process because pymupdf4llm/MuPDF can print to stdout,
which would corrupt an MCP stdio connection, and so a slow conversion can't block the server.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

DATASHEET_DIR = Path(os.environ.get("DATASHEET_DIR", Path(__file__).resolve().parent / "datasheets"))
MAX_MB = float(os.environ.get("DATASHEET_MAX_MB", "60"))
MARKDOWN_TIMEOUT_S = float(os.environ.get("DATASHEET_MARKDOWN_TIMEOUT_S", "240"))
MARKDOWN_TO_PLAIN_RATIO = 1.3  # Markdown is ~20-30% longer than plain text for the same page
USER_AGENT = "Mozilla/5.0 (compatible; parts-mcp/1.0; datasheet fetch)"


class DatasheetError(Exception):
    pass


def _safe_name(label: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("._")
    return (s or "datasheet")[:80]


def _paths(url: str, label: str) -> tuple[Path, Path]:
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    base = DATASHEET_DIR / f"{_safe_name(label)}_{h}"
    return base.with_suffix(".pdf"), base.with_suffix(".pages.json")


async def download(url: str, label: str) -> tuple[Path, bool]:
    """Return (pdf_path, was_cached). Raises DatasheetError for non-PDF or failed downloads."""
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise DatasheetError(f"Not a downloadable http(s) URL: {url!r}")

    pdf_path, _ = _paths(url, label)
    if pdf_path.exists() and pdf_path.stat().st_size > 0:
        return pdf_path, True

    DATASHEET_DIR.mkdir(parents=True, exist_ok=True)
    limit = int(MAX_MB * 1024 * 1024)
    tmp = pdf_path.with_suffix(".pdf.part")
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=90.0, headers={"User-Agent": USER_AGENT}) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise DatasheetError(
                        f"Datasheet download failed (HTTP {resp.status_code}) from {resp.url.host}. "
                        "The manufacturer site may block automated downloads; open the link in a browser instead."
                    )
                declared = int(resp.headers.get("content-length") or 0)
                if declared > limit:
                    raise DatasheetError(f"Datasheet is {declared / 1e6:.0f} MB, over the {MAX_MB:.0f} MB limit (DATASHEET_MAX_MB).")
                size = 0
                first = b""
                with tmp.open("wb") as f:
                    async for chunk in resp.aiter_bytes():
                        if not first:
                            first = chunk[:1024]
                            if b"%PDF" not in first:
                                ctype = resp.headers.get("content-type", "unknown")
                                raise DatasheetError(
                                    f"The link returned {ctype}, not a PDF (often a manufacturer web page or a "
                                    f"bot check). Open it in a browser: {url}"
                                )
                        size += len(chunk)
                        if size > limit:
                            raise DatasheetError(f"Datasheet is over the {MAX_MB:.0f} MB limit (DATASHEET_MAX_MB).")
                        f.write(chunk)
        if size == 0:
            raise DatasheetError("The datasheet link returned an empty file.")
        tmp.replace(pdf_path)
    except httpx.HTTPError as e:
        raise DatasheetError(f"Could not download the datasheet: {type(e).__name__}: {e}") from e
    finally:
        if tmp.exists():
            tmp.unlink()
    return pdf_path, False


def page_texts(pdf_path: Path) -> list[str]:
    """Extracted text per page, cached as JSON next to the PDF."""
    cache = pdf_path.with_suffix(".pages.json")
    if cache.exists() and cache.stat().st_mtime >= pdf_path.stat().st_mtime:
        return json.loads(cache.read_text(encoding="utf-8"))

    import logging

    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)  # malformed-PDF warnings are common and harmless
    try:
        reader = PdfReader(str(pdf_path))
        if reader.is_encrypted:
            reader.decrypt("")
        texts = []
        for page in reader.pages:
            try:
                texts.append(page.extract_text() or "")
            except Exception:  # noqa: BLE001  one bad page shouldn't lose the rest
                texts.append("")
    except Exception as e:  # noqa: BLE001
        raise DatasheetError(f"Downloaded the PDF but could not read it: {type(e).__name__}: {e}") from e
    cache.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    return texts


def parse_pages(spec: str, count: int) -> list[int]:
    """'1-3,7' -> [0,1,2,6] (1-based input, clamped to the page count)."""
    out: list[int] = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise DatasheetError(f"Bad page range {part!r}; use e.g. '1-3,7'.")
        lo = int(m.group(1))
        hi = int(m.group(2) or lo)
        out.extend(p - 1 for p in range(lo, hi + 1) if 1 <= p <= count)
    return sorted(set(out))


def _clean(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --------------------------------------------------------------------------
# Markdown (per page, child process, cached)
# --------------------------------------------------------------------------


def clean_markdown(md: str) -> str:
    """Trim pymupdf4llm output: drop emphasis/highlight noise, unwrap image-text blocks."""
    md = re.sub(r"</?mark>", "", md)
    md = md.replace("**", "")
    md = re.sub(r"(?m)^(#+\s*)_(.+?)_\s*$", r"\1\2", md)

    def picture(m: re.Match[str]) -> str:
        body = m.group(1).replace("<br>", "\n").strip()
        return f"[text from image]\n{body}\n[/text from image]" if body else ""

    md = re.sub(r"<!-- Start of picture text -->\s*(.*?)\s*<!-- End of picture text -->", picture, md, flags=re.S)
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def _md_cache_path(pdf_path: Path) -> Path:
    return pdf_path.with_suffix(".md.json")


def _load_md_cache(pdf_path: Path) -> dict[str, str]:
    cache = _md_cache_path(pdf_path)
    if cache.exists() and cache.stat().st_mtime >= pdf_path.stat().st_mtime:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            return {}
    return {}


async def page_markdown(pdf_path: Path, indices: list[int]) -> dict[int, str]:
    """Markdown for the given 0-based pages, converting only pages not already cached."""
    cache = _load_md_cache(pdf_path)
    missing = [i for i in indices if str(i) not in cache]
    if missing:
        out = pdf_path.with_name(f"{pdf_path.stem}.md-{os.getpid()}-{secrets.token_hex(4)}.part.json")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(Path(__file__).resolve()), "--to-markdown",
            str(pdf_path), str(out), ",".join(map(str, missing)),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), MARKDOWN_TIMEOUT_S)
        except (asyncio.TimeoutError, TimeoutError):
            proc.kill()
            await proc.wait()
            out.unlink(missing_ok=True)
            raise DatasheetError(
                f"Markdown conversion took over {MARKDOWN_TIMEOUT_S:.0f}s; ask for fewer pages or use format='text'."
            )
        try:
            if proc.returncode != 0 or not out.exists():
                tail = err.decode("utf-8", errors="replace").strip()[-400:]
                raise DatasheetError(f"Markdown conversion failed: {tail or 'no error output'}. Use format='text'.")
            new = json.loads(out.read_text(encoding="utf-8"))
        finally:
            out.unlink(missing_ok=True)
        cache = {**_load_md_cache(pdf_path), **new}  # re-read in case another call added pages
        _md_cache_path(pdf_path).write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return {i: cache.get(str(i), "") for i in indices}


def _markdown_worker(pdf: str, out: str, pages_csv: str) -> None:
    """Runs in the child process: convert pages and write {page_index: markdown} as JSON."""
    import pymupdf
    import pymupdf4llm

    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    pages = [int(p) for p in pages_csv.split(",") if p]
    chunks = pymupdf4llm.to_markdown(pdf, pages=pages, page_chunks=True, use_ocr=False)
    result: dict[str, str] = {}
    for chunk, requested in zip(chunks, pages):
        number = (chunk.get("metadata") or {}).get("page_number")
        idx = number - 1 if isinstance(number, int) else requested
        result[str(idx)] = clean_markdown(chunk.get("text") or "")
    Path(out).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------
# Result building
# --------------------------------------------------------------------------


def select_pages(texts: list[str], pages: str | None, max_chars: int, fmt: str) -> list[int]:
    """Pages to return: the requested range, or the first 3; stop once the size budget is used."""
    idx = parse_pages(pages, len(texts)) if pages else list(range(min(len(texts), 3)))
    ratio = MARKDOWN_TO_PLAIN_RATIO if fmt == "markdown" else 1.0
    chosen, used = [], 0.0
    for i in idx:
        chosen.append(i)
        used += len(_clean(texts[i])) * ratio
        if used >= max_chars:
            break
    return chosen


def build_result(
    pdf_path: Path,
    texts: list[str],
    *,
    pages: str | None,
    search: str | None,
    max_chars: int,
    fmt: str = "text",
    selected: list[int] | None = None,
    markdown: dict[int, str] | None = None,
) -> dict[str, Any]:
    count = len(texts)
    chars_with_text = sum(len(t.strip()) for t in texts)
    result: dict[str, Any] = {
        "file": str(pdf_path),
        "pages": count,
        "size_mb": round(pdf_path.stat().st_size / 1e6, 2),
    }
    if count and chars_with_text < 50 * count:
        result["warning"] = (
            "Little or no text could be extracted; this PDF is probably scanned images. "
            "Open the file to read it."
        )

    if search:
        needle = search.lower()
        hits = []
        for i, t in enumerate(texts):
            low = t.lower()
            start = 0
            while (pos := low.find(needle, start)) != -1 and len(hits) < 25:
                a, b = max(0, pos - 300), min(len(t), pos + len(needle) + 300)
                hits.append({"page": i + 1, "snippet": _clean(t[a:b])})
                start = pos + len(needle)
        result["search"] = search
        result["matches"] = len(hits)
        result["hits"] = hits
        result["pages_with_matches"] = sorted({h["page"] for h in hits})
        if hits:
            result["tip"] = (
                "Snippets are plain text and can scramble tables. Read the matching pages with "
                f"pages='{','.join(map(str, result['pages_with_matches'][:5]))}' to get them as Markdown."
            )
        else:
            result["note"] = "No matches. Try a shorter term or another wording (e.g. 'DC bias', 'Absolute Maximum')."
        return result

    requested = parse_pages(pages, count) if pages else list(range(min(count, 3)))
    idx = selected if selected is not None else select_pages(texts, pages, max_chars, fmt)
    out_pages = []
    used = 0
    truncated = False
    for i in idx:
        md = (markdown or {}).get(i) if fmt == "markdown" else None
        t = md if md else _clean(texts[i])
        if used + len(t) > max_chars:
            t = t[: max(0, max_chars - used)]
            truncated = True
        entry: dict[str, Any] = {"page": i + 1, "text": t}
        if fmt == "markdown" and not md:
            entry["format"] = "text"  # Markdown conversion produced nothing for this page
        out_pages.append(entry)
        used += len(t)
        if truncated:
            break
    result["format"] = fmt
    result["returned_pages"] = [p["page"] for p in out_pages]
    result["content"] = out_pages
    if truncated or len(out_pages) < len(requested) or (not pages and count > len(requested)):
        result["note"] = (
            f"Showing {len(out_pages)} of {count} pages"
            + (" (size limit reached; raise max_chars or ask for fewer pages)" if truncated or len(out_pages) < len(requested) else "")
            + ". Use pages='4-6' to read more or search='...' to find a topic."
        )
    return result


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--to-markdown":
    _markdown_worker(sys.argv[2], sys.argv[3], sys.argv[4])
