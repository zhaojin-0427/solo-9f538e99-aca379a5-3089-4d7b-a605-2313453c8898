# 中央厨房装盒线过敏原暂扣系统

清洗复验未通过时，定位需要暂扣的盒饭：管理两条装盒线（A/B）的班次作业，
按全班统一工序号排列，自动传播过敏原（原料、回配、线体残留），支持清洗结论
更正与波及批次实查，并生成暂扣清单。

## 业务规则

1. **原料批次**：登记批号与过敏原清单。
2. **统一工序号 `seq`**：两条线的装盒与清洗共用一个递增序号，时间线按 `seq` 排列；
   序号不可重复。
3. **装盒**：录入成品批号、用料批号（原料或更早成品的回配）、标签过敏原。
   成品实际过敏原 = 直接原料 ∪ 回配成品 ∪ **本线残留**；本批的全部过敏原
   随后留在本线。回配可指向更早的任意成品（含跨线）。
4. **开班无残留**：两线开班时残留均为空。
5. **清洗**：合格 → 清空本线残留；不合格 → 残留保留。清洗不改变已产出的成品，
   清洗前的成品在之后被回配时仍可带入过敏原。
6. **暂扣判定**：
   - 漏标：实际含有的过敏原未印在标签上；
   - 缺项：未填用料批号或标签过敏原；
   - 每条漏标过敏原都附追到原料的路径，如
     `P-B2 → rework:P-A2 → residue:P-A1 → ingredient:I-EGG → egg`；
   - 引用了不存在的原料/成品批号也列入暂扣并标注。
7. **清洗更正**：只复核更正之后能经「本线残留」或「回配（可跨线、传递）」
   波及到的批次，响应中返回**实查批号**（`examined_batch_nos`）。新清洗结论与
   暂扣清单在**同一事务**生效；更正失败则回滚，沿用原结果。

## 配重核销（领用克数账）

回配（`kind=rework`）即领用更早的成品批。领用方要为每笔**直接领用**登记正整数
克数，核销后按克数扣减该成品批最初可供回配的总克数。

8. **盘点补记**：领料员在 `/docs`（`POST /reconcile/{成品批号}/requisitions`）
   给已有成品批补记配重量，`consumer_batch_no` 填**领用方的成品批号**，
   `grams` 为直接领用的正整数克数。同一笔可反复改填，以最后一次为准；
   盘点期间照常登记装盒。
9. **启用核销**（`POST /reconcile/{成品批号}/enable`）：填该批最初可供回配的
   总克数。核对截至启用提交时已登记的全部直接领用：
   - 有漏记 → 返回 `409`，`detail.missing_requisitions` 列出**领用方批号**；
   - 已登记用量超过总克数 → `409`；两种拒绝都不启用、已补记录全部保留；
   - 通过后 `remaining_grams = 总克数 − 已登记用量`。
   每批**只启用一次**；之后台账冻结，重复启用返回 `409`。
   启用后可查剩余克数：`GET /reconcile/{成品批号}`。
10. **装盒扣量**：领用**已启用核销**的批次，`refs[]` 必须带正整数 `grams`；未启用
    的批次照旧录入（克数留空，记账走盘点补记）。扣量走条件 UPDATE，并发领用也
    不会超量；任一批余量不足则整笔装盒 `409`，装盒登记与各批扣量都不生效。
    成功时装盒与各批扣量在同一事务提交。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/reconcile/{batch_no}/requisitions` | 盘点补记/改填一笔直接领用克数 |
| GET  | `/reconcile/{batch_no}/requisitions` | 该批直接领用台账（含未补记项） |
| POST | `/reconcile/{batch_no}/enable` | 启用核销（只一次，核对漏记与超量） |
| GET  | `/reconcile/{batch_no}` | 已启用批次的剩余克数 |

### 配重示例

```bash
# 盘点补记：领用方 P1 直接领用了 P0 40 克（同一笔可再填覆盖）
curl -X POST localhost:8000/reconcile/P0/requisitions -H 'Content-Type: application/json' \
  -d '{"consumer_batch_no":"P1","grams":40}'

# 缺漏记时返回 409 + 领用方批号；补齐后启用核销 P0（最初可供回配 100 克）
curl -X POST localhost:8000/reconcile/P0/enable -H 'Content-Type: application/json' \
  -d '{"total_grams":100}'

# 已启用批次装盒必须填克数；未启用批次照旧
curl -X POST localhost:8000/operations/pack -H 'Content-Type: application/json' \
  -d '{"seq":5,"line":"A","product_batch_no":"P4",
       "refs":[{"kind":"rework","ref_no":"P0","grams":12}]}'

# 剩余克数
curl localhost:8000/reconcile/P0
```

## 启动（Docker Compose）

```bash
docker compose up --build
# API:  http://localhost:8000
# 文档: http://localhost:8000/docs   （可直接录入/调试）
```

SQLite 数据文件位于卷 `kitchen_data` 内的 `/data/kitchen.db`。

## 本地开发（无 Docker 时）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DB_PATH=./dev.db uvicorn app.main:app --reload
pytest -q
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/ingredients` | 登记原料批次及过敏原 |
| GET  | `/ingredients` | 原料批次列表 |
| POST | `/operations/pack` | 装盒作业（成品批号、用料、标签过敏原；已启用批次须填克数） |
| POST | `/operations/clean` | 清洗作业及合格结论 |
| GET  | `/operations` | 按工序号列出全部作业及计算结果 |
| GET  | `/holds` | 暂扣清单（漏标、缺项、追原料路径、未知引用） |
| POST | `/operations/clean/{seq}/correct` | 更正清洗结论，返回实查批号与新清单 |
| POST | `/reconcile/{batch_no}/requisitions` | 盘点补记/改填一笔直接领用克数 |
| GET  | `/reconcile/{batch_no}/requisitions` | 该批直接领用台账（含未补记项） |
| POST | `/reconcile/{batch_no}/enable` | 启用核销（只一次，核对漏记与超量） |
| GET  | `/reconcile/{batch_no}` | 已启用批次的剩余克数 |
| GET  | `/status` | 班次与两线状态 |

### 示例

```bash
# 原料
curl -X POST localhost:8000/ingredients -H 'Content-Type: application/json' \
  -d '{"batch_no":"I-EGG","name":"蛋液","allergens":["egg"]}'

# 装盒（seq 为全班统一工序号）
curl -X POST localhost:8000/operations/pack -H 'Content-Type: application/json' \
  -d '{"seq":1,"line":"A","product_batch_no":"P-A1",
       "refs":[{"kind":"ingredient","ref_no":"I-EGG"}],
       "label_allergens":["egg"]}'

# 清洗（合格）
curl -X POST localhost:8000/operations/clean -H 'Content-Type: application/json' \
  -d '{"seq":2,"line":"A","passed":true}'

# 回配更早成品（kind=rework，可跨线）
curl -X POST localhost:8000/operations/pack -H 'Content-Type: application/json' \
  -d '{"seq":3,"line":"B","product_batch_no":"P-B2",
       "refs":[{"kind":"rework","ref_no":"P-A1"}],"label_allergens":[]}'

# 更正清洗结论：只复核波及批次，返回实查批号，清单一同生效
curl -X POST localhost:8000/operations/clean/2/correct \
  -H 'Content-Type: application/json' -d '{"passed":false}'
```

## 测试

`tests/test_api.py` 含 11 个端到端用例，覆盖：开班无残留、原料继承、漏标/缺项、
未知批号、工序号冲突、残留与合格清洗、清洗前成品经回配带入、**跨线回配的清洗
更正（实查批号闭包 + 追原料路径 + 再改回）**、更正失败沿用原结果等。

`tests/test_reconcile.py` 覆盖配重核销：盘点补记与改填、漏记/超量拒绝启用、
只启用一次与台账冻结、启用前后装盒的克数规则、多批不足时整笔拒绝不留痕，
以及**真实 uvicorn 服务上 60 个并发装盒抢 20 克的扣量一致性**。

```bash
pytest -q
# 对真实 HTTP 服务试跑（服务已在运行）：
python3 scripts/smoke_ledger.py      # 盘点补记 + 启用核销 + 装盒扣量
python3 scripts/smoke_concurrent.py  # 并发扣量
python3 scripts/smoke.sh             # 过敏原暂扣与清洗更正
```

## 目录结构

```
app/
  main.py        FastAPI 入口（/docs）
  routers.py     路由、清洗更正事务、装盒扣量入口
  schemas.py     请求/响应模型（克数为严格正整数）
  models.py      SQLite ORM（原料、作业、用料引用、配重台账、核销）
  engine.py      纯函数传播引擎（残留/回配/路径/波及闭包）
  ledger.py      配重台账：盘点补记、启用核销、装盒条件扣量
  crud.py        DB 与引擎桥接、全量重算与持久化
  database.py    SQLite engine/session（WAL + busy_timeout）
tests/           pytest 端到端测试
scripts/         smoke.sh / smoke_ledger.py / smoke_concurrent.py
docker-compose.yml / Dockerfile
```
