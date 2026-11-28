# 家政公司内部计酬后端

FastAPI + SQLite 的**内部计酬**服务（不接工资系统）。负责：订单派工、现场报到、有效工时计算、按账期结算、事后更正与差额补扣。

## 运行

```bash
python3 -m pip install --user fastapi uvicorn pydantic   # 依赖
HOMECARE_DB=./data/homecare.db python3 -m uvicorn app.main:app --reload
# 文档：http://127.0.0.1:8000/docs
```

测试：

```bash
python3 -m pytest tests -q
```

## 计酬规则（实现要点）

### 1. 双岗与有效分钟

* 每单两个岗位：`primary`（主作业）、`review`（复核），**必须两名不同工人**。派工与更正时都校验，同一人不能在两个岗位。
* 每个岗位可分段派工，但**同订单同岗位**的派工时段不得重叠（否则无法唯一确定来源），交接点可首尾相接。
* 一名工人实际有效的一分钟，必须同时落在三者交集内：

  ```
  订单预约区间 ∩ 该工人本岗位派工区间 ∩ 该工人到场区间(报到,离开)
  ```

* **是否计酬还要求对方岗位在同一分钟有在场者**：只有两岗都在场，这一分钟才付钱。只有计划、没有报到/离开，一分钱都不计。
* 没有双岗同时覆盖的时段在 `GET /orders/{id}/timeline` 里标为 `pending_explanation`（含缺失岗位、在场人员、分钟数），**永不计酬**，也不使用计划时长兜底。

### 2. 价 格冻结

订单创建时写入 `primary_price_cents_per_minute` / `review_price_cents_per_minute` 和 `prices_frozen_at`，没有修改接口。派工要求订单已存在，因此在派工前价格已经冻结。计酬来源（source）与结算行都记录当时单价。

### 3. 同一工人同一分钟不重复计酬

* 每个工人的所有跨订单计酬来源被合并检测：任意一分钟被 **≥2 个来源**覆盖即为冲突。
* 冲突在 `GET /workers/{id}/conflicts`、`GET /orders/{id}/conflicts` 和账期预览中完整列出（时段 + 每个来源的 assignment/attendance 版本）。
* 存在冲突时 `POST /settlements` 返回 **409**，`details.code = worker_time_overlap`，并列出重叠来源。**不会**按录入顺序挑一单结算。
* 计划层面的跨单重叠派工只产生 `warnings`（不阻止录入），真正阻止结算的是**实际到场分钟**的重叠，这正是"不同订单的有效工时不能重复付同一分钟"。

### 4. 账期与结算

* 账期是半开区间 `[start_date, end_date)`（日期按 UTC 零点换算成分钟），账期之间不得重叠（`409 / period_overlap`）。
* 一笔结算 = 一名工人 + 一个账期，可跨多订单；同一（工人, 账期）只能结算一次。
* 结算写入 `settlements`（不可变总额）+ `settlement_lines`（按订单×岗位）+ `settlement_sources`（精确到每段的证据版本）。
* 结算时记录全局 `evidence_version` 与 **证据快照**（当时有效的 assignment/attendance 版本行 + 计算结果），并给出 `evidence_digest`（SHA-256，规范化 JSON）。`GET /settlements/{id}/verify` 可重算校验。
* 如果账期内存在待解释时段，预览和结算响应都会返回 `unpaid_pending_explanation`；这些分钟不会被付款。

### 5. 事后更正

* 派工更正：`PATCH /assignments/{id}` 追加新版本并标记旧版本 `superseded_by`，不覆盖历史。改工人会同时退休旧工人的报到记录。
* 报到更正：`PATCH /assignments/{id}/attendance`，同样追加版本。
* 所有更正与结算/差额都在 `BEGIN IMMEDIATE` 事务内执行，因此**一笔结算或调整对应完整的证据版本**，不会读到更新一半的数据（见 `tests/test_concurrency.py`）。

### 6. 已结账金额不动 + 差额调整

* 更正导致已结账工人（或搭档）可计分钟变化时，**原结算行与总额不变**。
* 调用 `POST /settlements/{id}/adjust` 计算"当前证据应得"与"已入账"的差额（可正可负），写入独立的 `adjustments` + `adjustment_lines` + `adjustment_sources`，并同样固定证据版本/快照。
* 重复更正时只结清**尚未调整的差额**：基线 = 原结算行 + 已登记的 adjustment 中每个订单×岗位的最新 `new_*` 值。因此第二次更正只补剩余部分，不会重复补发。
* 没有尚存差额时返回 `409 / no_outstanding_difference`。
* 差额结算同样受冲突规则约束（冲突时 409）。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST/GET | `/workers` | 工人 |
| POST/GET | `/orders`、`/orders/{id}` | 订单（含冻结单价） |
| GET | `/orders/{id}/timeline` | 分段状态：effective / pending_explanation / conflict_same_worker，及未计酬段 |
| GET | `/orders/{id}/conflicts` | 订单内冲突与待解释段 |
| POST | `/orders/{id}/dispatch` | 一次登记双岗派工（校验不同人、同岗不重叠、跨单重叠警告） |
| GET | `/orders/{id}/assignments` | 当前派工与报到 |
| PATCH | `/assignments/{id}` | 派工更正（追加版本） |
| GET | `/assignments/{id}/history` | 派工及报到的全部版本 |
| POST | `/assignments/{id}/check-in` / `check-out` | 现场报到/离开 |
| PATCH | `/assignments/{id}/attendance` | 报到证据更正 |
| GET | `/assignments/{id}/attendance` | 报到版本历史 |
| GET | `/orders/{id}/workers/{wid}/sources` | 某工人在某单的有效分钟来源 |
| GET | `/workers/{wid}/sources` | 某工人的有效分钟来源（可带 `period_id`/`order_id`） |
| GET | `/workers/{wid}/conflicts` | 跨订单重复计酬冲突 |
| POST/GET | `/periods` | 账期（不重叠） |
| GET | `/workers/{wid}/periods/{pid}/preview` | 账期计酬预览（含不可付时段、冲突） |
| POST/GET | `/settlements` | 结算（跨订单） |
| GET | `/settlements/{id}` | 结算详情：行、来源、证据快照、调整 |
| GET | `/settlements/{id}/verify` | 重算证据摘要 |
| POST | `/settlements/{id}/adjust` | 登记差额（只结剩余差额） |
| GET | `/settlements/{id}/adjustments` | 差额历史 |

错误统一为：

```json
{"error": {"code": "...", "message": "...", "details": {...}}}
```

常见 `details.code`：`worker_time_overlap`、`same_worker_both_roles`、`role_schedule_overlap`、`period_overlap`、`period_already_settled`、`no_outstanding_difference`、`no_payable_minutes`、`incomplete_coverage`。

## 数据模型

* 只追加：`assignment_versions`、`attendance_versions`（`superseded_by` 指向新版本）。
* 全局证据计数：`evidence_state.version`，每次更正 +1，与更正同事务。
* 结算/差额：`settlements`、`settlement_lines`、`settlement_sources`；`adjustments`、`adjustment_lines`、`adjustment_sources`。金额与证据快照写入后只读。

时间统一存为**整数分钟**（UTC epoch 分钟），区间一律半开 `[start, end)`，因此不会出现浮点误差或边界重复计费。
