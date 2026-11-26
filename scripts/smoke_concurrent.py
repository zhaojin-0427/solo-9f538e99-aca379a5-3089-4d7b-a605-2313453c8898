#!/usr/bin/env python3
"""Concurrent packing trial against a live service.

Seeds P0 with 20 g enabled for write-off, then fires 60 simultaneous packings
that each requisition 1 g. Asserts exactly 20 succeed, the rest are rejected
with 409, remaining grams hit 0, and only successful packings were registered.
"""
from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import httpx

B = os.environ.get("BASE_URL", "http://127.0.0.1:8077")
WORKERS = int(os.environ.get("WORKERS", "12"))
TRIES = int(os.environ.get("TRIES", "60"))
GRAMS = int(os.environ.get("TOTAL_GRAMS", "20"))


def post(c: httpx.Client, path: str, body: dict) -> httpx.Response:
    return c.post(path, json=body)


def main() -> int:
    with httpx.Client(base_url=B, timeout=60) as c:
        c.post("/operations/pack", json={
            "seq": 1, "line": "A", "product_batch_no": "P0",
            "refs": [], "label_allergens": []}).raise_for_status()
        c.post("/operations/pack", json={
            "seq": 2, "line": "A", "product_batch_no": "P1",
            "refs": [{"kind": "rework", "ref_no": "P0"}],
            "label_allergens": []}).raise_for_status()
        c.post("/reconcile/P0/requisitions",
               json={"consumer_batch_no": "P1", "grams": 1}).raise_for_status()
        r = c.post("/reconcile/P0/enable", json={"total_grams": GRAMS + 1})
        r.raise_for_status()

        def attempt(i: int) -> int:
            resp = post(c, "/operations/pack", {
                "seq": 100 + i, "line": "B", "product_batch_no": f"C{i}",
                "refs": [{"kind": "rework", "ref_no": "P0", "grams": 1}],
                "label_allergens": []})
            return resp.status_code

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            codes = list(pool.map(attempt, range(TRIES)))

        ok = codes.count(201)
        other = sorted(set(codes) - {201, 409})
        rem = c.get("/reconcile/P0").json()
        ops = c.get("/operations").json()
        registered = [o["product_batch_no"] for o in ops if o["seq"] >= 100]
        ledger = c.get("/reconcile/P0/requisitions").json()

        summary = {
            "success": ok,
            "rejected_409": codes.count(409),
            "unexpected": other,
            "remaining_grams": rem["remaining_grams"],
            "used_grams": rem["used_grams"],
            "registered_consumer_batches": len(registered),
            "ledger_entries": len(ledger["entries"]),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=1))

        assert ok == GRAMS, summary
        assert other == [], summary
        assert rem["remaining_grams"] == 0 and rem["used_grams"] == GRAMS + 1, summary
        assert len(registered) == GRAMS, summary
        assert len(ledger["entries"]) == GRAMS + 1, summary

    print("\nCONCURRENCY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
