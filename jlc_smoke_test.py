"""Live check of the JLCPCB (jlcparts) tools.

Run:  uv run python jlc_smoke_test.py
"""

import asyncio
import json
import sys
import time

import digikey_mcp as dk

sys.stdout.reconfigure(encoding="utf-8")


def show(title, data, chars=1400):
    text = json.dumps(data, indent=1, ensure_ascii=False, default=str)
    print(f"\n=== {title} ===\n" + text[:chars] + ("\n... (truncated)" if len(text) > chars else ""))


async def step(title, coro, chars=1400):
    t = time.perf_counter()
    try:
        r = await coro
    except Exception as e:  # noqa: BLE001
        print(f"\n=== {title} FAILED ({time.perf_counter() - t:.1f}s): {type(e).__name__}: {e}")
        return None
    show(f"{title} ({time.perf_counter() - t:.1f}s)", r, chars)
    return r


async def main():
    await step("list_categories 'capacitor'", dk.jlc_list_categories("ceramic"), 900)
    await step("get_part C1523", dk.jlc_get_part("C1523", quantity=100), 1500)
    await step("keyword search 'AMS1117 3.3'", dk.jlc_search_parts("AMS1117 3.3", limit=3), 1500)
    await step(
        "category attributes MLCC (Rated Voltage, Package)",
        dk.jlc_get_category_attributes("Multilayer Ceramic Capacitors MLCC - SMD/SMT", attributes=["Rated Voltage", "Package", "Capacitance"], max_values=6),
        1500,
    )
    r = await step(
        "parametric: 10uF >=25V 0805 MLCC, basic",
        dk.jlc_search_parts(
            category="Multilayer Ceramic Capacitors MLCC - SMD/SMT",
            attribute_filters=[
                dk.JlcAttributeFilter(name="Capacitance", equals="10uF"),
                dk.JlcAttributeFilter(name="Rated Voltage", min="25V"),
                dk.JlcAttributeFilter(name="Package", equals="0805"),
            ],
            library_type="basic",
            quantity=100,
            limit=3,
        ),
        1500,
    )
    await step(
        "similar to C1523 (Basic only)",
        dk.jlc_find_similar_parts("C1523", match_attributes=["Capacitance", "Rated Voltage", "Package"], library_type="basic", limit=3),
        1200,
    )
    await step("MPN cross-check GRM21BR61E106KA73L", dk.jlc_search_parts("GRM21BR61E106KA73L", min_stock=0, limit=2), 900)
    await step("cached repeat of parametric search", dk.jlc_search_parts(category=49, attribute_filters=[dk.JlcAttributeFilter(name="Rated Voltage", min="50V")], limit=1), 300)


if __name__ == "__main__":
    asyncio.run(main())
