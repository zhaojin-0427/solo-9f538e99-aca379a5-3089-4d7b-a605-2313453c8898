"""FastAPI routes for the central-kitchen allergen hold system."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from . import crud, ledger
from .database import get_db
from .engine import affected_closure
from .models import IngredientBatch, Operation
from .schemas import (
    CorrectCleanIn,
    CorrectCleanOut,
    HoldListOut,
    IngredientIn,
    IngredientOut,
    OperationOut,
    PackIn,
    CleanIn,
    ReconcileEnableIn,
    ReconcileEnableOut,
    ReconcileRemainderOut,
    RequisitionLedgerOut,
    StatusOut,
    WeighIn,
    WeighOut,
)

router = APIRouter()


def _raise_ledger(exc: ledger.LedgerError) -> None:
    raise HTTPException(exc.status_code, detail=exc.detail)


def _busy() -> HTTPException:
    return HTTPException(503, "database busy; please retry")


# ---------------- ingredients ----------------
@router.post("/ingredients", response_model=IngredientOut, status_code=201,
             tags=["ingredients"])
def create_ingredient(data: IngredientIn, db: Session = Depends(get_db)):
    if db.scalar(select(IngredientBatch).where(IngredientBatch.batch_no == data.batch_no)):
        raise HTTPException(409, f"ingredient batch {data.batch_no} already exists")
    row = IngredientBatch(**data.model_dump())
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@router.get("/ingredients", response_model=list[IngredientOut], tags=["ingredients"])
def list_ingredients(db: Session = Depends(get_db)):
    return list(db.scalars(select(IngredientBatch).order_by(IngredientBatch.id)).all())


# ---------------- operations ----------------
def _check_seq_free(db: Session, seq: int) -> None:
    if db.scalar(select(Operation.id).where(Operation.seq == seq)):
        raise HTTPException(409, f"seq {seq} already used; operations must stay shift-ordered")


def _require_product(db: Session, batch_no: str) -> None:
    if db.scalar(select(Operation.id).where(
            Operation.op_type == "pack",
            Operation.product_batch_no == batch_no)) is None:
        raise HTTPException(404, f"finished product batch {batch_no} not found")


@router.post("/operations/pack", response_model=OperationOut, status_code=201,
             tags=["operations"])
def create_pack(data: PackIn, db: Session = Depends(get_db)):
    """Pack one finished batch (装盒).

    A ``rework`` ref that takes from a write-off enabled batch must carry a
    positive integer ``grams``; the deduction and the packing commit together,
    so a shortage on any batch rejects the whole packing. Refs from batches
    without write-off keep working without ``grams``.
    """
    try:
        # Take the write lock first (before any read) so remaining-grams reads
        # see the latest committed state and concurrent packings serialize.
        ledger.lock(db)
        _check_seq_free(db, data.seq)
        if db.scalar(select(Operation.id).where(
                Operation.product_batch_no == data.product_batch_no)):
            raise HTTPException(
                409, f"product batch {data.product_batch_no} already exists")
        op = crud.add_pack(db, data)
        db.flush()
        ledger.check_and_consume(
            db, data.product_batch_no, [r for r in data.refs if r.kind == "rework"])
        crud.recompute_and_persist(db)
        db.commit()
    except ledger.LedgerError as exc:
        db.rollback()  # no operation and no deduction take effect
        _raise_ledger(exc)
    except OperationalError:
        db.rollback()
        raise _busy()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "conflicting operation")
    db.refresh(op)
    return crud.serialize_operation(op)


@router.post("/operations/clean", response_model=OperationOut, status_code=201,
             tags=["operations"])
def create_clean(data: CleanIn, db: Session = Depends(get_db)):
    _check_seq_free(db, data.seq)
    op = crud.add_clean(db, data)
    db.flush()
    crud.recompute_and_persist(db)
    db.commit()
    db.refresh(op)
    return crud.serialize_operation(op)


@router.get("/operations", response_model=list[OperationOut], tags=["operations"])
def list_operations(db: Session = Depends(get_db)):
    ops = db.scalars(select(Operation).order_by(Operation.seq)).all()
    return [crud.serialize_operation(op) for op in ops]


# ---------------- hold list ----------------
@router.get("/holds", response_model=HoldListOut, tags=["holds"])
def get_holds(db: Session = Depends(get_db)):
    packs = crud.recompute_and_persist(db)
    db.commit()
    return crud.build_hold_list(packs)


# ---------------- cleaning correction ----------------
@router.post("/operations/clean/{seq}/correct", response_model=CorrectCleanOut,
             tags=["correction"])
def correct_cleaning(seq: int, data: CorrectCleanIn, db: Session = Depends(get_db)):
    """Correct one cleaning conclusion.

    Only batches reachable afterwards (same-line residue chain, then transitive
    rework including across lines) are re-examined and their batch numbers
    returned. The new conclusion and the regenerated hold list take effect in
    one transaction; on failure the previous result stays in force.
    """
    op = db.scalar(select(Operation).where(Operation.seq == seq))
    if op is None or op.op_type != "clean":
        raise HTTPException(404, f"cleaning operation with seq {seq} not found")

    previous_passed = bool(op.passed)
    changed = previous_passed != data.passed

    try:
        if changed:
            op.passed = data.passed
        # Full-shift recompute inside one transaction; rollback restores both
        # the cleaning conclusion and every previously persisted verdict.
        packs = crud.recompute_and_persist(db)

        edges = crud.get_rework_edges(packs)
        examined = affected_closure(seq, op.line, packs, edges)
        hold_list = crud.build_hold_list(packs)
        db.commit()
    except Exception:
        db.rollback()  # previous cleaning result and hold verdicts stay in force
        raise HTTPException(500, "correction failed; previous cleaning result retained")

    return CorrectCleanOut(
        seq=seq,
        line=op.line,
        previous_passed=previous_passed,
        new_passed=bool(op.passed),
        changed=changed,
        examined_batch_nos=examined,
        examined_count=len(examined),
        hold_list=hold_list,
        message=("conclusion unchanged" if not changed
                 else f"cleaning corrected; {len(examined)} batches re-examined, hold list regenerated"),
    )


# ---------------- requisition weight ledger ----------------
@router.post("/reconcile/{batch_no}/requisitions", response_model=WeighOut,
             status_code=201, tags=["reconcile"])
def weigh_requisition(batch_no: str, data: WeighIn, db: Session = Depends(get_db)):
    """Stocktake: add or re-fill one direct requisition weight of ``batch_no``.

    ``consumer_batch_no`` is the requisitioning product batch. The same pair
    may be filled again while stocktaking, which overwrites the previous number.
    """
    _require_product(db, batch_no)
    try:
        return ledger.weigh(db, batch_no, data.consumer_batch_no, data.grams)
    except ledger.LedgerError as exc:
        db.rollback()
        _raise_ledger(exc)
    except OperationalError:
        db.rollback()
        raise _busy()


@router.get("/reconcile/{batch_no}/requisitions", response_model=RequisitionLedgerOut,
            tags=["reconcile"])
def requisition_ledger(batch_no: str, db: Session = Depends(get_db)):
    """Direct requisitions of ``batch_no`` and their registered weights."""
    _require_product(db, batch_no)
    try:
        return ledger.ledger_view(db, batch_no)
    except ledger.LedgerError as exc:
        _raise_ledger(exc)


@router.post("/reconcile/{batch_no}/enable", response_model=ReconcileEnableOut,
             status_code=201, tags=["reconcile"])
def enable_reconcile(batch_no: str, data: ReconcileEnableIn,
                     db: Session = Depends(get_db)):
    """Enable write-off once for a batch with its original reworkable total."""
    _require_product(db, batch_no)
    try:
        return ledger.enable(db, batch_no, data.total_grams)
    except ledger.LedgerError as exc:
        db.rollback()
        _raise_ledger(exc)
    except OperationalError:
        db.rollback()
        raise _busy()


@router.get("/reconcile/{batch_no}", response_model=ReconcileRemainderOut,
            tags=["reconcile"])
def reconcile_remainder(batch_no: str, db: Session = Depends(get_db)):
    """Remaining grams of an enabled batch (or ``enabled=false``)."""
    _require_product(db, batch_no)
    try:
        return ledger.remainder(db, batch_no)
    except ledger.LedgerError as exc:
        _raise_ledger(exc)


# ---------------- status ----------------
@router.get("/status", response_model=StatusOut, tags=["status"])
def status(db: Session = Depends(get_db)):
    ops = list(db.scalars(select(Operation)).all())
    lines = {}
    for line in ("A", "B"):
        line_ops = [o for o in ops if o.line == line]
        cleans = [o for o in line_ops if o.op_type == "clean"]
        lines[line] = {
            "operation_count": len(line_ops),
            "last_clean_passed": cleans[-1].passed if cleans else None,
        }
    ingredient_count = db.scalar(select(func.count()).select_from(IngredientBatch)) or 0
    return StatusOut(
        operation_count=len(ops),
        ingredient_count=ingredient_count,
        lines=lines,
    )
