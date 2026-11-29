# 4 区块付款试排（EIP-1559）+ 补发跟踪

离线 Flask 网页：给定首块基础费、固定 Gas 目标和至多 10 笔合成付款，试排接下来的
4 个区块，找出「按期入块笔数」最多的方案，并列出每块基础费、块内交易顺序和未按期的付款。

试排结果中的任意一笔付款可纳入**补发跟踪**：登记原交易/同 nonce 替代交易哈希、维护每个
nonce 的当前链上回执、在条件满足时用新 nonce 开补发单并模拟广播。回执与补发单保存在
SQLite，容器重启后可续办。

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000>。页面不引用任何外部资源，可在隔离网络中运行。
SQLite 数据库位于命名卷 `tracking-data`（容器内 `/data/tracking.sqlite3`），
`docker compose down` 不会删除卷，重启后跟踪状态保留；`docker compose down -v` 才会清空。

本地（无 Docker）运行：

```bash
python3 -m pip install -r requirements.txt
PORT=8000 python3 app.py
```

本地默认数据库为 `./data/tracking.sqlite3`，可用环境变量 `TRACKING_DB` 覆盖。

## 输入与规则

- 首块基础费、Gas 目标：整数 wei/Gas。
- 每笔付款：发送方、nonce、固定 Gas 用量、每单位 Gas 费率上限（wei/Gas）、截止块（1～4）。
- 同一发送方从所填最小 nonce 起按连续编号入块；同块内也按「发送方 → nonce」顺序。
  缺少某个 nonce 时，该缺号及其之后的 nonce 无法入块。
- 每块 Gas 上限 = 2 × 目标 Gas；允许空块。
- 只有费率上限 ≥ 本块基础费的交易才能入块。逾期付款仍可入块，以便接续 nonce。
- 基础费递推（整数 wei，向下取整）：

  ```
  用量 > 目标：base' = base + max(base·(used-target)//target//8, 1)
  用量 < 目标：base' = base - base·(target-used)//target//8
  用量 = 目标：base' = base
  ```

- 目标：最大化按期笔数。求解器对 4 个区块做带记忆化的穷举，因此结果是该规则下的
  最优值；同分时先比较排入总笔数，再按块内容字典序确定唯一结果（可复现）。

## 试算样例

页面「试算样例」下拉框可直接载入 `samples/` 下的文件，也可 `curl` 调用：

```bash
curl -s -X POST http://localhost:8000/api/plan \
  -H 'Content-Type: application/json' \
  -d @samples/01-standard.json | python3 -m json.tool
```

| 样例 | 场景 | 按期/总数 |
| --- | --- | --- |
| `01-standard.json` | 4 个发送方，截止块分散，1 笔逾期 | 5 / 6 |
| `02-capacity.json` | 单块 Gas 容量紧张，互相挤占 | 5 / 6 |
| `03-empty-first-block.json` | 首块基础费过高，先空块等基础费下降 | 2 / 3 |
| `04-gap-and-oversize.json` | nonce 缺号 + 单笔超过块上限 | 3 / 5 |

## 补发跟踪规则

- 从试排结果点「纳入跟踪」（或直接调 API）登记一笔付款；同一 `(发送方, nonce)` 不重复跟踪。
- 可登记该笔**原交易**哈希，也可登记**同 nonce 的替代交易**哈希；哈希全局唯一，
  `0x` 十六进制哈希按小写规范化。登记哈希即视为该 nonce「已广播」。
- 每个 `(付款, nonce)` 只认一条当前链回执：可对同号已登记交易标记**成功/失败**（再次
  提交即更正覆盖），也可**清除回执**。
- 开补发单条件：**每个已广播 nonce 都有失败回执**，且补发使用**从未广播过的新 nonce**；
  同一付款同时只能有一张待发单。
- 回执更正/清除使条件不成立时，待发单**自动撤回**（记录撤回原因）；已广播的单留档不动。
- 填交易哈希模拟广播时按**当前回执再核对**一次；已撤回的单即使之后恢复资格也不能广播，
  一张单只能广播一次。成功广播会登记一笔 `reissue` 交易，其 nonce 计入「已广播」。
- **重复付款风险提示**：某 nonce 已有成功回执，而另一已广播 nonce 也成功或仍无回执时，
  快照与页面给出风险条目（仅提示，不阻断操作）。
- 全部状态落在 SQLite 四张表（`payments` / `transactions` / `receipts` /
  `reissue_orders`），进程重启后从库中重建视图。

## API

试排：

- `POST /api/plan`：请求体 `{"base_fee": int|str, "target_gas": int|str, "payments": [...]}`。
  金额字段在响应中以十进制字符串返回（避免 JS 大整数精度丢失），计数与块号为整数。
- `GET /api/samples/<file>`：读取样例。
- `GET /healthz`：容器健康检查。

补发跟踪（业务错误统一返回 HTTP 400 + `{"error": ...}`）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/tracking` | 全部付款的跟踪快照（交易、回执、补发单、风险提示） |
| POST | `/api/tracking/payments` | 纳入跟踪一笔付款 |
| POST | `/api/tracking/payments/<pid>/transactions` | 登记原交易/替代交易哈希 |
| POST | `/api/tracking/payments/<pid>/receipts` | 登记/更正回执（`status=success|failure`） |
| DELETE | `/api/tracking/payments/<pid>/receipts/<nonce>` | 清除某 nonce 的当前回执 |
| POST | `/api/tracking/payments/<pid>/orders` | 用新 nonce 开补发单 |
| POST | `/api/tracking/orders/<oid>/broadcast` | 填哈希模拟广播（按当前回执再核对） |

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试包含 EIP-1559 递推、输入校验、nonce 顺序/缺号、容量与空块、接口层，以及
与一份独立暴力求解器在随机输入上的最优值对拍；补发跟踪部分（`test_tracker.py`、
`test_app_tracking.py`）覆盖回执登记/更正/清除、开单资格、自动撤回、撤回单不可广播、
广播前再核对、一张单一次广播、重复付款风险、SQLite 重启续办，以及回执更正与广播
交错的端到端剧本。
