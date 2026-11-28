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
| POST/GET | `/workers/{wid}/conflicts` | 跨订单重复计酬冲突（救单预留也参与） |
| POST/GET | `/orders`、`/orders/{id}` | 订单（含冻结单价） |
| POST | `/rescue-plans` | 缺勤救单：整批求解可救回订单与具体换岗 |
| POST | `/rescue-plans/{id}/decisions` | 接手工人确认/拒绝本方案的全部新安排 |
| POST | `/rescue-plans/{id}/withdraw` | 调度撤回方案并释放全部预留 |
| POST | `/rescue-plans/{id}/publish` | 整批发布（原子生效，不能只改一部分） |
| GET | `/rescue-plans`、`/rescue-plans/{id}` | 方案查询（状态、换岗、未救回、预留、确认） |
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
| POST/GET | `/voucher-batches` | 发放券批 / 查询券批（含剩余额度） |
| GET | `/voucher-batches/{id}` | 单个券批 |
| POST | `/voucher-batches/{id}/disable` | 停用整批剩余额度（不破坏已锁定订单） |
| POST | `/orders/{id}/voucher-lock` | 登记该单的服务类别与需用份数（按客户+全部锁定单整体校验） |
| DELETE | `/orders/{id}/voucher-lock` | 首次报到前取消锁定（也支持 `POST .../voucher-lock/cancel`） |
| GET | `/orders/{id}/voucher` | 订单用券状态：锁定 / 已核销 / 已退回 / 不用券 |
| GET | `/orders/{id}/voucher-redemption` | 该单核销明细（实际各批扣了多少份） |
| GET | `/voucher-redemptions` | 按客户/订单/状态查询核销记录 |
| GET | `/voucher-redemptions/{id}` | 单条核销明细 |
| POST | `/voucher-redemptions/{id}/refund` | 整笔退回一次（只能退回实际扣减的批次） |
| POST | `/orders/{id}/voucher-refund` | 按订单整笔退回 |
| GET | `/orders/{id}/voucher-refund`、`/voucher-refunds/{id}` | 退款结果查询 |

错误统一为：

```json
{"error": {"code": "...", "message": "...", "details": {...}}}
```

常见 `details.code`：`worker_time_overlap`、`same_worker_both_roles`、`role_schedule_overlap`、`period_overlap`、`period_already_settled`、`no_outstanding_difference`、`no_payable_minutes`、`incomplete_coverage`、`rescue_order_ineligible`、`rescue_reservation_held`、`rescue_reservation_overlap`、`rescue_plan_not_active`、`rescue_plan_not_fully_confirmed`、`rescue_plan_not_executable`、`rescue_decision_locked`、`worker_not_in_plan`、`voucher_insufficient`、`voucher_already_locked`、`voucher_lock_not_found`、`voucher_order_already_reported`、`voucher_already_redeemed`、`voucher_redemption_infeasible`、`voucher_batch_disable_breaks_locks`、`voucher_batch_already_disabled`、`voucher_already_refunded`。

## 服务券（voucher）

客服按客户发放成批服务券：每批指定整数份数、可用于哪些服务类别、可用预约日期区间。日期区间按 **UTC 日期半开** `[start_date, end_date)`，**以订单预约开始日期**判断（不看扣券请求的日期）。原有不用券的订单照常派工、报到和计酬。

* **登记占用（锁定）**：订单首次报到前，可登记一个服务类别与需用份数。系统按"该客户全部未核销券 + 全部已锁定订单"做整体可行性校验（二分图最大流）：只要新订单和所有已锁定订单的类别、日期、份数能被未核销券**同时**满足，锁定就成功。一单可跨多批凑份数；**不会**因为较早订单先占住某批就拒绝本来可以满足的新订单。校验失败不写入任何数据，已锁定名额不变（接口幂等：同一类别份数重试返回原锁定）。
* **取消**：首次报到前可取消锁定，该单恢复为不用券。首次报到成功后锁定即已核销，不能取消。
* **停用券批**：只能停用整批剩余额度；仅当停用后未核销券仍能兑现**全部已锁定订单**时成功。已核销记录不变，停用批已扣的份数退回时不会再变成可用。
* **核销**：用券订单**首次成功报到**时一次性核销整单份数，并在同一事务内记录实际各扣哪一批多少份。选源时为所有仍锁定订单保留可行分配，因此不会让其他已锁定订单失去兑现资格；另一个岗位报到、重复报到或重试都不会重复扣券。用券核销失败则报到一并回滚。
* **退回**：每单的已核销份数可**整笔退回一次**，只能退回实际扣减的批次，之后仍按原类别和日期规则使用；已停用批次收回的份额不恢复可用。退回不改写报到、派工证据与计酬（不产生派工/报到新版本、不改动结算行）。
* 核销来源行只追加：历史的实际扣券批次不随其他订单的锁定、核销、停用或退回而重排。
* 所有锁定、取消、停用、报到核销、退回都在 `BEGIN IMMEDIATE` 事务内执行，并发下不会超发、重复扣券或重复退回。

## 缺勤救单（rescue plan）

调度针对一批（最多 12 个）尚未到预约起点、无报到记录、每岗恰有一条与预约区间一致的双岗派工、且两岗为不同工人的订单，提交缺勤工人与请假时段、以及每个订单各岗的候选工人。系统按半开区间比较时间，并满足：

* **整批目标按字典序优化**：先最大化救回（受影响且两岗全程有人）的订单数，再最小化换岗岗位数；同等方案任选其一。
* 每个岗位只能保留原工人，或由该岗候选中的一人全程接手；一个受影响订单只有两岗都安排妥当才算救回，否则原派工一项不变。未受影响订单照常保住，仅在借出工人时补位。
* 新接手时段不得与该工人在本批最终班表、批外现行派工或其他未发布救单方案的预留重叠（半开区间首尾相接不算重叠）；缺勤工人不能在请假时段内接手任何新岗位；只有本方案实际换走的原派工才会让出时段。
* 可沿多张订单借人，但每个被借空的岗位都必须补到人。

方案创建后处于 `open`，返回每个订单的具体换岗（原工人→新工人）、救回/未救回订单与待确认工人。每位接手工人对其在本方案的**全部**新安排一次性确认；确认成功即写入该工人的时段预留，普通派工/派工更正与其他救单确认都不能再占用这些分钟，而原派工在发布前仍可用于日常业务。任一接手人拒绝、调度撤回或方案失效，都会释放全部预留且不留残余；确认接口幂等，重试不会重复占用。所有接手人确认后方案变为 `confirmed`，调度可一次发布整批：发布在一个事务内追加派工新版本（旧版本只追加、不改写），全部成功或全部不生效，并再次校验预约起点、报到、原派工是否被更正、预留/派工重叠与双岗不同人；任一前提不满足则整批不生效、方案置为 `invalid` 并释放预留。发布后新派工才可用于报到和计酬，历史派工、报到与已记账金额均不被改写。报到和证据更正本身不等救单确认，会直接令相关在途方案失效。

方案状态：`open`（待确认）、`confirmed`（全部确认，待发布）、`published`（已发布）、`withdrawn`（调度撤回）、`rejected`（工人拒绝）、`invalid`（前提被破坏/发布守卫失败）。

## 数据模型
* 只追加：`assignment_versions`、`attendance_versions`（`superseded_by` 指向新版本）。
* 全局证据计数：`evidence_state.version`，每次更正 +1，与更正同事务。
* 结算/差额：`settlements`、`settlement_lines`、`settlement_sources`；`adjustments`、`adjustment_lines`、`adjustment_sources`。金额与证据快照写入后只读。
* 救单：`rescue_plans`（方案与状态、请求/解的快照）、`rescue_plan_absences`、`rescue_plan_orders`、`rescue_plan_swaps`（含基线版本号）、`rescue_confirmations`（每位接手工人一条决定）、`rescue_reservations`（未发布方案持有的工人分钟，发布或终结即删除）。
* 服务券：`voucher_batches`（客户、份数、类别、UTC 日期半开区间、状态、停用时收回的剩余额度）；`voucher_order_locks`（订单锁定的类别与份数，仅一条 `locked`，其余为 `cancelled`/`redeemed`/`refunded` 历史）；`voucher_redemptions` + `voucher_redemption_lines`（每单一次核销，明细冻结实际扣减批次与份数，只追加）；`voucher_refunds` + `voucher_refund_lines`（每单最多一次整笔退回，指向原扣减批次，`restored` 标记该批是否恢复可用）。

时间统一存为**整数分钟**（UTC epoch 分钟），区间一律半开 `[start, end)`，因此不会出现浮点误差或边界重复计费。
