"""Live check of the get_datasheet tool.

Run:  uv run python datasheet_smoke_test.py
"""

import asyncio
import json
import sys
import time

import digikey_mcp as dk

sys.stdout.reconfigure(encoding="utf-8")


async def step(title, coro, chars=900):
    t = time.perf_counter()
    try:
        r = await coro
    except Exception as e:  # noqa: BLE001
        print(f"\n=== {title} -> {type(e).__name__} ({time.perf_counter() - t:.1f}s): {e}")
        return None
    text = json.dumps(r, indent=1, ensure_ascii=False)
    print(f"\n=== {title} ({time.perf_counter() - t:.1f}s) ===\n" + text[:chars] + ("\n..." if len(text) > chars else ""))
    return r


async def main():
    await step("JLC C1525, first pages (markdown)", dk.get_datasheet(part_number="C1525", max_chars=1500))
    await step("JLC C1525, search 'rated voltage'", dk.get_datasheet(part_number="C1525", search="rated voltage"), 700)
    await step("JLC C1525, page 4 as markdown", dk.get_datasheet(part_number="C1525", pages="4", max_chars=2500), 2500)

    r = await step("Digi-Key CL05B104KP5VPNC, page 1 as markdown", dk.get_datasheet(part_number="CL05B104KP5VPNC", pages="1"), 2200)
    if r:
        text = r["content"][0]["text"]
        print("\n  check: rated voltage 10V present:", "10V" in text,
              "| image-text dimensions present:", "1.00±0.05" in text,
              "| table rows present:", text.count("\n|") > 5)
    t = time.perf_counter()
    await dk.get_datasheet(part_number="CL05B104KP5VPNC", pages="1")
    print(f"  check: repeat of page 1 served from cache in {time.perf_counter() - t:.2f}s")

    await step("Digi-Key CL05B104KP5VPNC, page 2 as plain text", dk.get_datasheet(part_number="CL05B104KP5VPNC", pages="2", format="text", max_chars=600), 900)
    await step("max_chars budget stops early", dk.get_datasheet(part_number="C1525", pages="1-40", max_chars=3000), 400)
    await step("non-PDF link (should fail cleanly)", dk.get_datasheet(url="https://example.com/"))


if __name__ == "__main__":
    asyncio.run(main())
