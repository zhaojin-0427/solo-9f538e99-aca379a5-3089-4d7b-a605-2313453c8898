"""Requisition-weight ledger: stocktake backfill and write-off enablement.

Business rules
--------------
* A packed finished batch can be requisitioned by later batches (``rework``
  refs). The requisitioner records, per consumer product batch, the positive
  whole number of grams directly taken.
* During stocktaking, entries for a not-yet-enabled batch can be added and
  re-filled (same pair overwrites). All other operations stay available.
* Write-off is enabled once per batch with the total grams originally
  available for rework. Every direct requisition registered up to the moment
  of the enable request must have a weight; a missing weight is reported with
  the consumer's product batch number and blocks enablement. Registered usage
  above the total also blocks it. Backfilled rows are never discarded.
* After enablement, packing that requisitions the batch must supply a positive
  gram weight and the amount is deducted. Before enablement packing keeps
  working without a weight (an optional weight just joins the open ledger).
  Deductions are atomic and conditional, so concurrent packs can never
  overdraw; if any batch is short, the whole pack is rejected and no
  operation or deduction takes effect.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import BatchReconcile, Operation, PackRef, RequisitionWeight
from .schemas import (
    ReconcileEnableOut,
    ReconcileRemainderOut,
    RequisitionEntry,
    RequisitionLedgerOut,
    WeighOut,
)


class LedgerError(Exception):
    """A ledger rule violation with an HTTP status and JSON detail."""

    def __init__(self, status_code: int, detail):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def lock(db: Session) -> None:
    """Serialize ledger mutations on SQLite's single writer.

    SQLite acquires the database write lock on the first write of a
    transaction. Bumping a guaranteed-present counter row takes that lock up
    front (``init_db`` seeds it), so every later read in this transaction sees
    the last committed ledger state. A failed ``UPDATE`` would leave the lock
    untaken, which is why the row is seeded at startup.
    """
    db.execute(
        text("UPDATE ledger_lock SET touch_count = touch_count + 1 WHERE id = 1")
    )


def _product_op(db: Session, batch_no: str) -> Operation | None:
    return db.scalar(
        select(Operation).where(
            Operation.op_type == "pack",
            Operation.product_batch_no == batch_no,
        )
    )


def _reconcile_row(db: Session, batch_no: str) -> BatchReconcile | None:
    return db.scalar(
        select(BatchReconcile).where(BatchReconcile.batch_no == batch_no)
    )


def _weight_row(db: Session, batch_no: str, consumer: str) -> RequisitionWeight | None:
    return db.scalar(
        select(RequisitionWeight).where(
            RequisitionWeight.consumed_batch_no == batch_no,
            RequisitionWeight.consumer_batch_no == consumer,
        )
    )


def _direct_consumers(db: Session, batch_no: str) -> list[str]:
    """Consumer product batches that directly requisitioned ``batch_no``."""
    rows = db.scalars(
        select(Operation.product_batch_no)
        .join(PackRef, PackRef.operation_id == Operation.id)
        .where(PackRef.kind == "rework", PackRef.ref_no == batch_no)
        .order_by(Operation.seq)
    ).all()
    return [r for r in rows if r]


def _set_ref_grams(db: Session, batch_no: str, consumer: str, grams: int) -> None:
    """Mirror the ledger weight onto the packing ref for display."""
    ref = db.scalar(
        select(PackRef)
        .join(Operation, PackRef.operation_id == Operation.id)
        .where(
            PackRef.kind == "rework",
            PackRef.ref_no == batch_no,
            Operation.product_batch_no == consumer,
        )
    )
    if ref is not None:
        ref.grams = grams


def _upsert_weight(db: Session, batch_no: str, consumer: str, grams: int) -> RequisitionWeight:
    row = _weight_row(db, batch_no, consumer)
    if row is None:
        row = RequisitionWeight(
            consumed_batch_no=batch_no,
            consumer_batch_no=consumer,
            grams=grams,
            updated_at=_now(),
        )
        db.add(row)
    else:
        row.grams = grams
        row.updated_at = _now()
    _set_ref_grams(db, batch_no, consumer, grams)
    db.flush()
    return row


# ---------------- stocktake backfill ----------------
def weigh(
    db: Session,
    product_batch_no: str,
    consumer_batch_no: str,
    grams: int,
) -> WeighOut:
    """Add or re-fill one direct requisition weight while stocktaking."""
    lock(db)

    if product_batch_no == consumer_batch_no:
        raise LedgerError(422, "a batch cannot requisition itself")

    if _reconcile_row(db, product_batch_no) is not None:
        raise LedgerError(
            409,
            f"batch {product_batch_no} already has write-off enabled; the ledger is frozen",
        )

    # existence of both batches was already checked by the route
    if _product_op(db, consumer_batch_no) is None:
        raise LedgerError(404, f"consumer product batch {consumer_batch_no} not found")

    edge = db.scalar(
        select(PackRef)
        .join(Operation, PackRef.operation_id == Operation.id)
        .where(
            PackRef.kind == "rework",
            PackRef.ref_no == product_batch_no,
            Operation.product_batch_no == consumer_batch_no,
        )
    )
    if edge is None:
        raise LedgerError(
            409,
            f"consumer batch {consumer_batch_no} has no direct requisition of "
            f"{product_batch_no} recorded",
        )

    row = _upsert_weight(db, product_batch_no, consumer_batch_no, grams)
    db.commit()
    return WeighOut(
        product_batch_no=row.consumed_batch_no,
        consumer_batch_no=row.consumer_batch_no,
        grams=row.grams,
        updated_at=row.updated_at,
        enabled=False,
    )


# ---------------- enable write-off ----------------
def enable(db: Session, batch_no: str, total_grams: int) -> ReconcileEnableOut:
    """Enable write-off for one batch, checking every registered requisition."""
    lock(db)

    if _product_op(db, batch_no) is None:
        raise LedgerError(404, f"finished product batch {batch_no} not found")

    existing = _reconcile_row(db, batch_no)
    if existing is not None:
        raise LedgerError(409, {
            "message": f"batch {batch_no} already has write-off enabled (only once)",
            "batch_no": batch_no,
            "total_grams": existing.total_grams,
            "remaining_grams": existing.remaining_grams,
            "enabled_at": existing.enabled_at.isoformat() if existing.enabled_at else None,
        })

    consumers = _direct_consumers(db, batch_no)
    weights = {
        row.consumer_batch_no: row
        for row in db.scalars(
            select(RequisitionWeight).where(
                RequisitionWeight.consumed_batch_no == batch_no
            )
        ).all()
    }

    missing = [c for c in consumers if c not in weights]
    registered = sum(row.grams for row in weights.values())

    if missing:
        raise LedgerError(409, {
            "message": "missing requisition weights; backfill them before enabling",
            "batch_no": batch_no,
            "missing_requisitions": [
                {"consumer_batch_no": c, "registered_grams": 0} for c in missing
            ],
            "registered_grams": registered,
        })
    if registered > total_grams:
        raise LedgerError(409, {
            "message": "registered requisitions exceed the total grams",
            "batch_no": batch_no,
            "total_grams": total_grams,
            "registered_grams": registered,
            "excess_grams": registered - total_grams,
        })

    row = BatchReconcile(
        batch_no=batch_no,
        total_grams=total_grams,
        remaining_grams=total_grams - registered,
        enabled_at=_now(),
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise LedgerError(409, f"batch {batch_no} already has write-off enabled (only once)")

    out = ReconcileEnableOut(
        batch_no=batch_no,
        total_grams=row.total_grams,
        registered_grams=registered,
        remaining_grams=row.remaining_grams,
        requisition_count=len(consumers),
        missing_requisitions=[],
        enabled_at=row.enabled_at,
    )
    db.commit()
    return out


# ---------------- packing-time checks/deductions ----------------
def check_and_consume(db: Session, product_batch_no: str, rework_refs: list) -> None:
    """Validate and deduct all rework requisitions of one packing.

    ``product_batch_no`` is the consumer (领用方) batch being packed; the refs
    are ``PackRefIn`` objects with ``kind == "rework"``. Must be called after
    :func:`lock` and before the operation is committed; any error rolls back
    the caller's whole transaction.
    """
    for ref in rework_refs:
        batch_no = ref.ref_no
        reconcile = _reconcile_row(db, batch_no)

        if reconcile is None:
            # Not enabled: packing behaves as before and grams are optional.
            # If supplied, they simply join this batch's open stocktake ledger.
            if ref.grams is not None and _product_op(db, batch_no) is not None:
                _upsert_weight(db, batch_no, product_batch_no, ref.grams)
            continue

        if ref.grams is None:
            raise LedgerError(
                422,
                f"requisition of write-off enabled batch {batch_no} requires "
                "a positive integer gram weight",
            )
        # The conditional UPDATE below re-reads the freshest remaining inside
        # this locked transaction, so concurrent packs cannot overdraw.
        res = db.execute(
            text(
                "UPDATE batch_reconciles "
                "SET remaining_grams = remaining_grams - :g "
                "WHERE batch_no = :b AND remaining_grams >= :g"
            ),
            {"g": ref.grams, "b": batch_no},
        )
        if res.rowcount != 1:
            remaining = db.scalar(
                text("SELECT remaining_grams FROM batch_reconciles WHERE batch_no = :b"),
                {"b": batch_no},
            )
            raise LedgerError(409, {
                "message": f"insufficient remaining grams for batch {batch_no}; "
                           "the whole packing is rejected",
                "batch_no": batch_no,
                "requested_grams": ref.grams,
                "remaining_grams": remaining,
            })
        _upsert_weight(db, batch_no, product_batch_no, ref.grams)


# ---------------- queries ----------------
def remainder(db: Session, batch_no: str) -> ReconcileRemainderOut:
    if _product_op(db, batch_no) is None:
        raise LedgerError(404, f"finished product batch {batch_no} not found")
    row = _reconcile_row(db, batch_no)
    if row is None:
        return ReconcileRemainderOut(batch_no=batch_no, enabled=False)
    used = row.total_grams - row.remaining_grams
    return ReconcileRemainderOut(
        batch_no=batch_no,
        enabled=True,
        total_grams=row.total_grams,
        used_grams=used,
        remaining_grams=row.remaining_grams,
        enabled_at=row.enabled_at,
    )


def ledger_view(db: Session, batch_no: str) -> RequisitionLedgerOut:
    if _product_op(db, batch_no) is None:
        raise LedgerError(404, f"finished product batch {batch_no} not found")

    consumers = _direct_consumers(db, batch_no)
    weights = {
        row.consumer_batch_no: row
        for row in db.scalars(
            select(RequisitionWeight).where(
                RequisitionWeight.consumed_batch_no == batch_no
            )
        ).all()
    }
    entries = [
        RequisitionEntry(
            consumer_batch_no=c,
            grams=weights[c].grams if c in weights else None,
            recorded=c in weights,
        )
        for c in consumers
    ]
    registered = sum(row.grams for row in weights.values())
    row = _reconcile_row(db, batch_no)
    return RequisitionLedgerOut(
        batch_no=batch_no,
        enabled=row is not None,
        total_grams=row.total_grams if row else None,
        registered_grams=registered,
        remaining_grams=row.remaining_grams if row else None,
        entries=entries,
    )
