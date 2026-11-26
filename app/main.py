"""FastAPI application entrypoint."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .database import init_db
from .routers import router


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="中央厨房装盒线过敏原暂扣系统",
    description=(
        "录入原料批次过敏原与 A/B 两条装盒线作业，按全班统一工序号排列；"
        "成品经用料、回配与本线残留继承过敏原；支持清洗复验更正、"
        "波及批次实查与暂扣清单生成。\n\n"
        "**配重核销**：盘点时在 `POST /reconcile/{成品批号}/requisitions` 按领用方"
        "成品批号补记/改填直接领用的正整数克数；`POST /reconcile/{成品批号}/enable` "
        "填该批最初可供回配的总克数启用核销，漏记则返回领用方批号；启用后装盒领用"
        "该批须填克数，余量不足整笔拒绝，`GET /reconcile/{成品批号}` 查剩余克数。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)

app.include_router(router)


@app.get("/", tags=["status"])
def root():
    return {"service": "allergen-hold", "docs": "/docs"}
