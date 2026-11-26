"""Tests for the requisition weight ledger: stocktake backfill, write-off
enablement, packing-time deduction and concurrency safety."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.environ["DB_PATH"] = tmp.name
    import sys
    for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[name]

    from app import database, main
    database.init_db()
    with TestClient(main.app) as c:
        yield c
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(tmp.name + suffix)
        except FileNotFoundError:
            pass


def _pack(client, seq, line, product, refs, labels=None):
    return client.post("/operations/pack", json={
        "seq": seq, "line": line, "product_batch_no": product,
        "refs": refs, "label_allergens": labels or []})


def _base_batches(client):
    """P0 is an earlier finished batch later requisitioned by P1 and P2."""
    r = _pack(client, 1, "A", "P0", [])
    assert r.status_code == 201, r.text
    r = _pack(client, 2, "A", "P1", [{"kind": "rework", "ref_no": "P0"}])
    assert r.status_code == 201, r.text
    r = _pack(client, 3, "B", "P2", [{"kind": "rework", "ref_no": "P0"}])
    assert r.status_code == 201, r.text


# ---------------- stocktake backfill ----------------
def test_backfill_then_enable_and_remainder(client):
    _base_batches(client)

    # missing weights are reported with the consumer batch number
    r = client.post("/reconcile/P0/enable", json={"total_grams": 100})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert [m["consumer_batch_no"] for m in detail["missing_requisitions"]] == ["P1", "P2"]
    assert detail["registered_grams"] == 0
    # nothing was enabled by the failed attempt
    assert client.get("/reconcile/P0").json()["enabled"] is False

    # backfill both, then refill one during stocktaking
    assert client.post("/reconcile/P0/requisitions",
                       json={"consumer_batch_no": "P1", "grams": 30}).status_code == 201
    r = client.post("/reconcile/P0/requisitions",
                    json={"consumer_batch_no": "P2", "grams": 25})
    assert r.status_code == 201
    r = client.post("/reconcile/P0/requisitions",
                    json={"consumer_batch_no": "P1", "grams": 40})
    assert r.status_code == 201
    # timestamps stay timezone-aware even after the SQLite round-trip
    assert r.json()["updated_at"].endswith(("Z", "+00:00"))

    ledger = client.get("/reconcile/P0/requisitions").json()
    assert ledger["enabled"] is False
    assert {e["consumer_batch_no"]: e["grams"] for e in ledger["entries"]} == {
        "P1": 40, "P2": 25}

    r = client.post("/reconcile/P0/enable", json={"total_grams": 100})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["registered_grams"] == 65
    assert body["remaining_grams"] == 35
    assert body["requisition_count"] == 2

    rem = client.get("/reconcile/P0").json()
    assert rem == {**rem, "enabled": True, "total_grams": 100,
                   "used_grams": 65, "remaining_grams": 35}
    assert rem["enabled_at"]
    assert rem["enabled_at"].endswith(("Z", "+00:00"))


def test_enable_rejects_usage_over_total_and_keeps_records(client):
    _base_batches(client)
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P1", "grams": 80})
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P2", "grams": 30})
    r = client.post("/reconcile/P0/enable", json={"total_grams": 100})
    assert r.status_code == 409
    assert r.json()["detail"]["excess_grams"] == 10
    # backfilled records survive the rejection and can be corrected
    ledger = client.get("/reconcile/P0/requisitions").json()
    assert {e["consumer_batch_no"]: e["grams"] for e in ledger["entries"]} == {
        "P1": 80, "P2": 30}
    assert client.get("/reconcile/P0").json()["enabled"] is False


def test_enable_only_once_and_ledger_frozen(client):
    _base_batches(client)
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P1", "grams": 10})
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P2", "grams": 10})
    assert client.post("/reconcile/P0/enable", json={"total_grams": 100}).status_code == 201

    r = client.post("/reconcile/P0/enable", json={"total_grams": 200})
    assert r.status_code == 409
    assert "only once" in r.json()["detail"]["message"]
    # records are frozen after enablement
    r = client.post("/reconcile/P0/requisitions",
                    json={"consumer_batch_no": "P1", "grams": 11})
    assert r.status_code == 409


def test_backfill_validation(client):
    _base_batches(client)
    assert client.post("/reconcile/P0/requisitions",
                       json={"consumer_batch_no": "P1", "grams": 0}).status_code == 422
    assert client.post("/reconcile/P0/requisitions",
                       json={"consumer_batch_no": "P1", "grams": 2.5}).status_code == 422
    assert client.post("/reconcile/P0/requisitions",
                       json={"consumer_batch_no": "P1", "grams": "4"}).status_code == 422
    # consumer without a direct requisition of P0
    r = client.post("/reconcile/P0/requisitions",
                    json={"consumer_batch_no": "P0", "grams": 4})
    assert r.status_code in (409, 422)
    assert client.post("/reconcile/GHOST/requisitions",
                       json={"consumer_batch_no": "P1", "grams": 4}).status_code == 404


# ---------------- packing after enablement ----------------
def _enabled_p0(client, total=100, p1=30, p2=20):
    _base_batches(client)
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P1", "grams": p1})
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P2", "grams": p2})
    r = client.post("/reconcile/P0/enable", json={"total_grams": total})
    assert r.status_code == 201, r.text


def test_packing_from_enabled_batch_requires_grams(client):
    _enabled_p0(client)
    r = _pack(client, 4, "A", "P3", [{"kind": "rework", "ref_no": "P0"}])
    assert r.status_code == 422
    # nothing was registered
    assert client.get("/operations").json()[-1]["seq"] == 3

    for bad in (0, -5, 1.5, "7", True):
        r = _pack(client, 4, "A", "P3",
                  [{"kind": "rework", "ref_no": "P0", "grams": bad}])
        assert r.status_code == 422, (bad, r.text)

    r = _pack(client, 4, "A", "P3",
              [{"kind": "rework", "ref_no": "P0", "grams": 12}])
    assert r.status_code == 201, r.text
    assert r.json()["refs"] == [{"kind": "rework", "ref_no": "P0", "grams": 12}]
    assert client.get("/reconcile/P0").json()["remaining_grams"] == 50 - 12


def test_packing_rejected_when_insufficient_leaves_no_trace(client):
    _enabled_p0(client, total=100, p1=30, p2=20)  # remaining 50
    # a second enabled batch, only 5 g left
    _pack(client, 4, "B", "Q0", [])
    _pack(client, 5, "B", "Q1", [{"kind": "rework", "ref_no": "Q0"}])
    client.post("/reconcile/Q0/requisitions", json={"consumer_batch_no": "Q1", "grams": 5})
    assert client.post("/reconcile/Q0/enable", json={"total_grams": 10}).status_code == 201

    # P0 has enough, Q0 does not: the whole packing must fail atomically
    r = _pack(client, 6, "A", "P4", [
        {"kind": "rework", "ref_no": "P0", "grams": 10},
        {"kind": "rework", "ref_no": "Q0", "grams": 9},
    ])
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["batch_no"] == "Q0" and detail["remaining_grams"] == 5

    assert client.get("/reconcile/P0").json()["remaining_grams"] == 50
    assert client.get("/reconcile/Q0").json()["remaining_grams"] == 5
    assert [o["seq"] for o in client.get("/operations").json()] == [1, 2, 3, 4, 5]
    assert client.get("/operations").json()[-1]["product_batch_no"] == "Q1"


def test_non_enabled_batch_still_packs_without_grams(client):
    _base_batches(client)
    r = _pack(client, 4, "A", "P3", [{"kind": "rework", "ref_no": "P1"}])
    assert r.status_code == 201
    assert r.json()["refs"] == [{"kind": "rework", "ref_no": "P1", "grams": None}]
    # grams are optional before enablement and simply join the open ledger
    r = _pack(client, 5, "A", "P4",
              [{"kind": "rework", "ref_no": "P1", "grams": 10}])
    assert r.status_code == 201
    ledger = client.get("/reconcile/P1/requisitions").json()
    assert {e["consumer_batch_no"]: e["grams"] for e in ledger["entries"]} == {"P3": None, "P4": 10}
    # ingredient refs never take grams
    r = _pack(client, 6, "A", "P5",
              [{"kind": "ingredient", "ref_no": "I1", "grams": 10}])
    assert r.status_code == 422


def test_refill_after_packing_and_enable_uses_latest(client):
    """Stocktaking refills after a packing was already registered."""
    _base_batches(client)
    # P1/P2 packed before, weights refilled twice
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P1", "grams": 5})
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P2", "grams": 5})
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P1", "grams": 60})
    # packing still works while stocktaking
    assert _pack(client, 4, "B", "P3", [{"kind": "rework", "ref_no": "P0"}]).status_code == 201
    # the new P3 requisition also needs a weight before enabling
    r = client.post("/reconcile/P0/enable", json={"total_grams": 200})
    assert [m["consumer_batch_no"] for m in r.json()["detail"]["missing_requisitions"]] == ["P3"]
    client.post("/reconcile/P0/requisitions", json={"consumer_batch_no": "P3", "grams": 15})
    r = client.post("/reconcile/P0/enable", json={"total_grams": 200})
    assert r.status_code == 201
    assert r.json()["registered_grams"] == 80
    assert r.json()["remaining_grams"] == 120

    # refs on the earlier packing show the refilled weight
    ops = {o["seq"]: o for o in client.get("/operations").json()}
    assert ops[2]["refs"][0]["grams"] == 60


# ---------------- real-server concurrency ----------------
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_up(client, url, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if client.get(url).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError("server did not start")


def test_concurrent_requisitions_never_overdraw(tmp_path):
    """Many simultaneous packings race for a 20 g batch: at most 20 succeed."""
    import httpx

    db_path = tmp_path / "conc.db"
    port = _free_port()
    env = {**os.environ, "DB_PATH": str(db_path),
           "PYTHONPATH": os.pathsep.join(
               p for p in (os.getcwd(), os.environ.get("PYTHONPATH", "")) if p)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=os.getcwd(), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60) as c:
            _wait_up(c, "/status")
            c.post("/operations/pack", json={
                "seq": 1, "line": "A", "product_batch_no": "P0",
                "refs": [], "label_allergens": []}).raise_for_status()
            c.post("/operations/pack", json={
                "seq": 2, "line": "A", "product_batch_no": "P1",
                "refs": [{"kind": "rework", "ref_no": "P0"}],
                "label_allergens": []}).raise_for_status()
            c.post("/reconcile/P0/requisitions",
                   json={"consumer_batch_no": "P1", "grams": 1}).raise_for_status()
            c.post("/reconcile/P0/enable",
                   json={"total_grams": 20}).raise_for_status()

            from concurrent.futures import ThreadPoolExecutor

            def attempt(i: int) -> int:
                r = c.post("/operations/pack", json={
                    "seq": 100 + i, "line": "B", "product_batch_no": f"C{i}",
                    "refs": [{"kind": "rework", "ref_no": "P0", "grams": 1}],
                    "label_allergens": []})
                return r.status_code

            with ThreadPoolExecutor(max_workers=12) as pool:
                codes = list(pool.map(attempt, range(60)))

            assert codes.count(201) == 19, codes.count(201)
            assert set(codes) <= {201, 409}, set(codes)

            rem = c.get("/reconcile/P0").json()
            assert rem["remaining_grams"] == 0
            assert rem["used_grams"] == 20
            # exactly the successful consumptions were registered
            ops = c.get("/operations").json()
            consumers = [o["product_batch_no"] for o in ops if o["seq"] >= 100]
            assert len(consumers) == 19
            ledger = c.get("/reconcile/P0/requisitions").json()
            assert len(ledger["entries"]) == 20  # P1 + 19 packed batches
    finally:
        proc.terminate()
        proc.wait(timeout=20)
