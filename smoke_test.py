"""Quick live check of every tool against the Digi-Key API.

Run:  uv run python smoke_test.py
"""

import asyncio
import json

import digikey_mcp as dk

TEST_PART = "GRM21BR61E106KA73L"  # Murata 10uF 25V 0805 X5R


def show(title, data, chars=1500):
    print(f"\n=== {title} ===")
    text = json.dumps(data, indent=1, default=str)
    print(text[:chars] + ("\n... (truncated)" if len(text) > chars else ""))


async def run(name, coro):
    try:
        return await coro
    except Exception as e:  # noqa: BLE001
        print(f"\n=== {name} FAILED: {type(e).__name__}: {e}")
        return None


async def main():
    print(f"Host: {dk.HOST}  Locale: {dk.LOCALE_SITE}/{dk.LOCALE_LANGUAGE}/{dk.LOCALE_CURRENCY}")

    r = await run("search_parts", dk.search_parts("10uF 25V 0805 ceramic capacitor", limit=3, in_stock_only=True))
    if r:
        show("search_parts", r)

    d = await run("get_part_details", dk.get_part_details(TEST_PART))
    if d:
        show("get_part_details", d)

    f0 = await run("get_search_filters (categories)", dk.get_search_filters("10uF 25V 0805"))
    if f0:
        show("get_search_filters (categories)", f0, 800)

    cat_id = (d or {}).get("category_id")
    f = await run(
        "get_search_filters (params)",
        dk.get_search_filters(category_id=cat_id, parameters=["Capacitance"], value_contains="10 µF"),
    )
    if f:
        show("get_search_filters (params)", f, 1200)

    if f and f.get("parametric_filters"):
        pf = f["parametric_filters"][0]
        vid = next((v["value_id"] for v in pf["values"] if v["value"].strip() == "10 µF"), None)
        if vid:
            r2 = await run(
                "search_parts (parametric)",
                dk.search_parts(
                    "", limit=3, in_stock_only=True, category_id=cat_id, sort_by="Price",
                    parameter_filters=[dk.ParameterFilter(parameter_id=pf["parameter_id"], value_ids=[vid])],
                ),
            )
            if r2:
                show("search_parts (parametric)", {
                    "total": r2["total_matches"],
                    "parts": [(p["manufacturer_part_number"], p["parameters"].get("Capacitance"), p.get("unit_price")) for p in r2["products"]],
                })

    s = await run("find_substitutes", dk.find_substitutes(TEST_PART, include_recommended=True))
    if s:
        show("find_substitutes", s)

    m = await run("find_similar_parts (list)", dk.find_similar_parts(TEST_PART))
    if m:
        show("find_similar_parts (list)", m, 1200)

    m2 = await run(
        "find_similar_parts (match)",
        dk.find_similar_parts(
            TEST_PART,
            match_parameters=["Capacitance", "Voltage - Rated", "Package / Case", "Temperature Coefficient"],
            limit=3,
        ),
    )
    if m2:
        show("find_similar_parts (match)", m2)

    p = await run("get_price_for_quantity", dk.get_price_for_quantity(TEST_PART, 100))
    if p:
        show("get_price_for_quantity", p)


if __name__ == "__main__":
    asyncio.run(main())
