#!/usr/bin/env python3
"""Live HTTP smoke run for the requisition-weight ledger.

Starts nothing itself; point it at a running service (default
http://127.0.0.1:8077) and it walks through:

1. stocktake backfill of two direct requisitions (with one re-fill);
2. enable rejection for a third missing requisition (returns 领用方 batch no),
   then backfill and a successful enable;
3. normal packing during stocktake / post-enable;
4. grams required for enabled batches, atomic rejection on shortage;
5. remaining grams afterwards.

Concurrency is exercised separately by ``tests/test_reconcile.py`` and
``scripts/smoke_concurrent.py``.
"""
from __future__ import annotations

import json
import os
import sys

import httpx

B = os.environ.get("BASE_URL", "http://127.0.0.1:8077")


def show(label: str, r: httpx.Response) -> dict:
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = r.text
    print(f"== {label}  [{r.status_code}]")
    print(json.dumps(body, ensure_ascii=False, indent=1))
    return body if isinstance(body, dict) else {}


def main() -> int:
    with httpx.Client(base_url=B, timeout=30) as c:
        show("状态", c.get("/status"))

        show("P0 成品批", c.post("/operations/pack", json={
            "seq": 1, "line": "A", "product_batch_no": "P0",
            "refs": [], "label_allergens": []}))

        show("P1 直接领用 P0（盘点前，未填克数）", c.post("/operations/pack", json={
            "seq": 2, "line": "A", "product_batch_no": "P1",
            "refs": [{"kind": "rework", "ref_no": "P0"}],
            "label_allergens": []}))

        show("P2 直接领用 P0（盘点前，未填克数）", c.post("/operations/pack", json={
            "seq": 3, "line": "B", "product_batch_no": "P2",
            "refs": [{"kind": "rework", "ref_no": "P0"}],
            "label_allergens": []}))

        show("盘点补记 P1=30g", c.post("/reconcile/P0/requisitions",
                                     json={"consumer_batch_no": "P1", "grams": 30}))
        show("盘点改填 P1=40g（同一笔可改）", c.post("/reconcile/P0/requisitions",
                                               json={"consumer_batch_no": "P1", "grams": 40}))

        body = show("缺 P2 时启用核销（应拒绝并返回领用方批号）",
                    c.post("/reconcile/P0/enable", json={"total_grams": 100}))
        assert body["detail"]["missing_requisitions"][0]["consumer_batch_no"] == "P2"

        show("补记 P2=25g", c.post("/reconcile/P0/requisitions",
                                 json={"consumer_batch_no": "P2", "grams": 25}))
        show("P3 装盒（照常登记，未领用 P0）", c.post("/operations/pack", json={
            "seq": 4, "line": "B", "product_batch_no": "P3",
            "refs": [], "label_allergens": []}))

        body = show("启用核销 P0=100g", c.post("/reconcile/P0/enable",
                                            json={"total_grams": 100}))
        assert body["remaining_grams"] == 35

        show("已启用批次装盒不填克数（应拒绝）", c.post("/operations/pack", json={
            "seq": 5, "line": "A", "product_batch_no": "P4",
            "refs": [{"kind": "rework", "ref_no": "P0"}],
            "label_allergens": []}))

        show("P4 领用 P0 12g", c.post("/operations/pack", json={
            "seq": 5, "line": "A", "product_batch_no": "P4",
            "refs": [{"kind": "rework", "ref_no": "P0", "grams": 12}],
            "label_allergens": []}))

        show("P5 领用 P0 999g（应整笔拒绝）", c.post("/operations/pack", json={
            "seq": 6, "line": "B", "product_batch_no": "P5",
            "refs": [{"kind": "rework", "ref_no": "P0", "grams": 999}],
            "label_allergens": []}))

        body = show("P0 剩余克数", c.get("/reconcile/P0"))
        assert body["remaining_grams"] == 23
        assert body["used_grams"] == 77

        body = show("P0 领用台账", c.get("/reconcile/P0/requisitions"))
        assert {e["consumer_batch_no"]: e["grams"] for e in body["entries"]} == {
            "P1": 40, "P2": 25, "P4": 12}

        show("重复启用（应拒绝）", c.post("/reconcile/P0/enable",
                                        json={"total_grams": 100}))

        ops = c.get("/operations").json()
        assert [o["seq"] for o in ops] == [1, 2, 3, 4, 5], [o["seq"] for o in ops]
        assert ops[-1]["product_batch_no"] == "P4"

    print("\nSMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
