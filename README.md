# 4 区块付款试排（EIP-1559）

离线 Flask 网页：给定首块基础费、固定 Gas 目标和至多 10 笔合成付款，试排接下来的
4 个区块，找出「按期入块笔数」最多的方案，并列出每块基础费、块内交易顺序和未按期的付款。

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000>。页面不引用任何外部资源，可在隔离网络中运行。

本地（无 Docker）运行：

```bash
python3 -m pip install -r requirements.txt
PORT=8000 python3 app.py
```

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

## API

- `POST /api/plan`：请求体 `{"base_fee": int|str, "target_gas": int|str, "payments": [...]}`。
  金额字段在响应中以十进制字符串返回（避免 JS 大整数精度丢失），计数与块号为整数。
- `GET /api/samples/<file>`：读取样例。
- `GET /healthz`：容器健康检查。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试包含 EIP-1559 递推、输入校验、nonce 顺序/缺号、容量与空块、接口层，以及
与一份独立暴力求解器在随机输入上的最优值对拍。
