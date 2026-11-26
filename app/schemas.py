"""Pydantic request / response schemas."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


def _aware_utc(v: datetime | None) -> datetime | None:
    """SQLite drops tzinfo on round-trip; treat stored timestamps as UTC."""
    if isinstance(v, datetime) and v.tzinfo is None:
        return v.replace(tzinfo=timezone.utc)
    return v

LINE_A = "A"
LINE_B = "B"
LINES = (LINE_A, LINE_B)


def _positive_grams(**kwargs) -> Any:
    """A requisition weight is always a positive whole number of grams."""
    return Field(strict=True, gt=0, examples=[30], **kwargs)


# ---------- ingredient ----------
class IngredientIn(BaseModel):
    batch_no: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=128)
    allergens: list[str] = Field(default_factory=list)

    @field_validator("allergens")
    @classmethod
    def _dedup(cls, v: list[str]) -> list[str]:
        return sorted({a.strip() for a in v if a.strip()})


class IngredientOut(IngredientIn):
    id: int


# ---------- refs ----------
class PackRefIn(BaseModel):
    kind: Literal["ingredient", "rework"]
    ref_no: str = Field(min_length=1, max_length=64)
    #: 直接领用正整数克数；仅当所领用成品批已启用核销时必填（装盒）
    grams: int | None = _positive_grams(default=None)


class PackRefOut(PackRefIn):
    pass


# ---------- operations ----------
class PackIn(BaseModel):
    seq: int = Field(ge=1)
    line: Literal["A", "B"]
    product_batch_no: str = Field(min_length=1, max_length=64)
    refs: list[PackRefIn] = Field(default_factory=list)
    label_allergens: list[str] = Field(default_factory=list)

    @field_validator("refs")
    @classmethod
    def _grams_only_for_rework(cls, v: list[PackRefIn]) -> list[PackRefIn]:
        for ref in v:
            if ref.kind == "ingredient" and ref.grams is not None:
                raise ValueError(
                    "grams applies only to rework refs (a direct requisition of "
                    "a finished product batch)")
        return v

    @field_validator("label_allergens")
    @classmethod
    def _dedup_label(cls, v: list[str]) -> list[str]:
        return sorted({a.strip() for a in v if a.strip()})


class CleanIn(BaseModel):
    seq: int = Field(ge=1)
    line: Literal["A", "B"]
    passed: bool


class OperationOut(BaseModel):
    id: int
    seq: int
    line: str
    op_type: str
    product_batch_no: str | None
    label_allergens: list[str] | None
    actual_allergens: list[str] | None
    actual_paths: list[list[str]] | None
    on_hold: bool | None
    passed: bool | None
    refs: list[PackRefOut]


# ---------- hold list ----------
class HoldItem(BaseModel):
    product_batch_no: str
    seq: int
    line: str
    missing_on_label: list[str]          # 漏标：实际含有但标签未印的过敏原
    missing_fields: list[str]            # 缺项：批号 / 用料 / 标签过敏原未填
    trace_paths: list[list[str]]         # 每个漏标过敏原追到原料的路径
    unknown_refs: list[str]              # 引用了不存在的用料/成品批号


class HoldListOut(BaseModel):
    generated: bool
    items: list[HoldItem]
    held_batch_count: int


# ---------- correction ----------
class CorrectCleanIn(BaseModel):
    passed: bool


class CorrectCleanOut(BaseModel):
    seq: int
    line: str
    previous_passed: bool
    new_passed: bool
    changed: bool
    examined_batch_nos: list[str]        # 实查批号：波及范围内真正复核到的成品批
    examined_count: int
    hold_list: HoldListOut
    message: str


# ---------- requisition weight ledger (盘点补记 + 启用核销) ----------
class WeighIn(BaseModel):
    """盘点时给已有成品批补记/改填一笔直接领用。

    The batch whose ledger is filled in is the URL path ``batch_no``;
    ``consumer_batch_no`` is the 领用方 product batch that directly took it.
    """

    consumer_batch_no: str = Field(min_length=1, max_length=64)
    grams: int = _positive_grams()


class WeighOut(BaseModel):
    product_batch_no: str
    consumer_batch_no: str
    grams: int
    updated_at: datetime
    enabled: bool

    @field_validator("updated_at")
    @classmethod
    def _tz_updated_at(cls, v: datetime) -> datetime:
        return _aware_utc(v)


class ReconcileEnableIn(BaseModel):
    """启用核销：填该批最初可供回配的总克数。"""

    total_grams: int = _positive_grams()


class MissingRequisitionItem(BaseModel):
    consumer_batch_no: str
    registered_grams: int


class ReconcileEnableOut(BaseModel):
    batch_no: str
    total_grams: int
    registered_grams: int
    remaining_grams: int
    requisition_count: int
    missing_requisitions: list[MissingRequisitionItem]
    enabled_at: datetime

    @field_validator("enabled_at")
    @classmethod
    def _tz_enabled_at(cls, v: datetime | None) -> datetime | None:
        return _aware_utc(v)


class ReconcileRemainderOut(BaseModel):
    batch_no: str
    enabled: bool
    total_grams: int | None = None
    used_grams: int | None = None
    remaining_grams: int | None = None
    enabled_at: datetime | None = None

    @field_validator("enabled_at")
    @classmethod
    def _tz_enabled_at(cls, v: datetime | None) -> datetime | None:
        return _aware_utc(v)


class RequisitionEntry(BaseModel):
    consumer_batch_no: str
    grams: int | None
    recorded: bool


class RequisitionLedgerOut(BaseModel):
    batch_no: str
    enabled: bool
    total_grams: int | None = None
    registered_grams: int
    remaining_grams: int | None = None
    entries: list[RequisitionEntry]


class StatusOut(BaseModel):
    operation_count: int
    ingredient_count: int
    lines: dict[str, dict]
