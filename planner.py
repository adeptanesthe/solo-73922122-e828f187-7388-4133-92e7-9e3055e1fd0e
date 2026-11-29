"""Ethereum EIP-1559 block-scheduling planner (pure Python, no third-party deps).

The wallet operator supplies the first block's base fee, a fixed gas target and
up to 10 synthetic payments (sender, nonce, fixed gas usage, per-gas fee cap and
a deadline block 1..4).  The planner schedules the next four blocks and maximises
how many payments land at or before their deadline.

Rules modelled
--------------
* Per sender, scheduling starts at that sender's smallest supplied nonce and
  proceeds through contiguous nonces.  A gap in the supplied nonces blocks that
  nonce and every later nonce of the sender.  Inside one block the transactions
  follow the same per-sender nonce order.
* A block may use at most ``2 * target_gas`` gas.  Empty blocks are allowed.
* A transaction may enter a block only when ``fee_cap >= base_fee`` of that
  block.  An overdue transaction may still enter a later block so the sender's
  nonce chain keeps moving; it just does not count as on time.
* Base fee of the next block follows EIP-1559 from this block's gas usage
  (integer wei arithmetic, increase has the spec's ``max(delta, 1)`` floor)::

      target = target_gas
      if gas_used > target:    next = base_fee + max(base_fee*(gas_used-target)//target//8, 1)
      elif gas_used < target:  next = base_fee - base_fee*(target-gas_used)//target//8
      else:                    next = base_fee

* Objective: maximise the count of payments included in a block numbered at or
  before their deadline.  The search is exhaustive with memoisation, so the
  count is a true optimum under these rules.  Ties are broken deterministically
  (more payments scheduled, then lexicographically smaller block contents), so
  identical input always yields an identical plan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, List, Optional, Sequence, Tuple


BLOCK_COUNT = 4
MAX_TX = 10
MAX_UINT256 = (1 << 256) - 1
BASE_FEE_MAX_CHANGE_DENOMINATOR = 8


class PlanError(ValueError):
    """Invalid user input; the message is shown to the operator."""


@dataclass(frozen=True)
class Payment:
    index: int
    sender: str
    nonce: int
    gas: int
    fee_cap: int
    deadline: int


@dataclass
class BlockResult:
    number: int
    base_fee: int
    gas_used: int
    gas_limit: int
    tx_indices: List[int]
    base_fee_next: Optional[int]
    on_time: List[bool] = field(default_factory=list)


@dataclass
class PlanResult:
    blocks: List[BlockResult]
    on_time: List[int]           # included at or before deadline
    late: List[int]              # included after deadline
    unplaced: List[int]          # never scheduled within the four blocks
    on_time_count: int
    optimal: bool                # True: result of exhaustive search


# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------

def _parse_int(raw, name: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool):
        raise PlanError(f"{name} 必须是整数")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip().replace("_", "").replace(",", "")
        if text == "":
            raise PlanError(f"{name} 不能为空")
        try:
            value = int(text, 10)
        except ValueError:
            raise PlanError(f"{name} 必须是十进制整数（收到 {raw!r}）")
    else:
        raise PlanError(f"{name} 必须是整数")
    if value < lo or value > hi:
        raise PlanError(f"{name} 必须在 {lo} 到 {hi} 之间")
    return value


def parse_inputs(payload: dict) -> Tuple[int, int, List[Payment]]:
    """Validate a raw request body, return (base_fee, target_gas, payments)."""
    if not isinstance(payload, dict):
        raise PlanError("请求体必须是 JSON 对象")
    base_fee = _parse_int(payload.get("base_fee"), "首块基础费", 0, MAX_UINT256)
    target_gas = _parse_int(payload.get("target_gas"), "Gas 目标", 1, MAX_UINT256)

    raw_payments = payload.get("payments")
    if not isinstance(raw_payments, list):
        raise PlanError("payments 必须是数组")
    if len(raw_payments) == 0:
        raise PlanError("至少需要一笔付款")
    if len(raw_payments) > MAX_TX:
        raise PlanError(f"最多支持 {MAX_TX} 笔付款（收到 {len(raw_payments)} 笔）")

    payments: List[Payment] = []
    seen: Dict[Tuple[str, int], int] = {}
    for i, raw in enumerate(raw_payments):
        if not isinstance(raw, dict):
            raise PlanError(f"第 {i + 1} 笔付款必须是对象")
        sender = raw.get("sender")
        if not isinstance(sender, str) or not sender.strip():
            raise PlanError(f"第 {i + 1} 笔付款：发送方不能为空")
        sender = sender.strip()
        if len(sender) > 80:
            raise PlanError(f"第 {i + 1} 笔付款：发送方名称过长（最多 80 字符）")
        nonce = _parse_int(raw.get("nonce"), f"第 {i + 1} 笔付款的 nonce", 0, MAX_UINT256)
        gas = _parse_int(raw.get("gas"), f"第 {i + 1} 笔付款的 Gas 用量", 1, MAX_UINT256)
        fee_cap = _parse_int(raw.get("fee_cap"), f"第 {i + 1} 笔付款的费率上限", 0, MAX_UINT256)
        deadline = _parse_int(raw.get("deadline"), f"第 {i + 1} 笔付款的截止块", 1, BLOCK_COUNT)
        key = (sender, nonce)
        if key in seen:
            raise PlanError(
                f"第 {i + 1} 笔付款与第 {seen[key] + 1} 笔重复："
                f"发送方 {sender} 的 nonce {nonce}"
            )
        seen[key] = i
        payments.append(Payment(i, sender, nonce, gas, fee_cap, deadline))
    return base_fee, target_gas, payments


# --------------------------------------------------------------------------
# EIP-1559 base fee
# --------------------------------------------------------------------------

def next_base_fee(base_fee: int, gas_used: int, target_gas: int) -> int:
    """Next base fee from this block's gas usage (EIP-1559 integer rules)."""
    if gas_used == target_gas:
        return base_fee
    if gas_used > target_gas:
        delta = (
            base_fee * (gas_used - target_gas)
        ) // target_gas // BASE_FEE_MAX_CHANGE_DENOMINATOR
        if delta < 1:
            delta = 1  # spec: increase is at least 1 wei
        return base_fee + delta
    delta = (
        base_fee * (target_gas - gas_used)
    ) // target_gas // BASE_FEE_MAX_CHANGE_DENOMINATOR
    nxt = base_fee - delta
    return nxt if nxt > 0 else 0


# --------------------------------------------------------------------------
# Per-sender nonce chains
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class _SenderChain:
    name: str
    txs: Tuple[Payment, ...]      # contiguous run starting at the minimum nonce
    blocked: Tuple[Payment, ...]  # supplied, but unreachable because of a gap


def _build_chains(payments: Sequence[Payment]) -> List[_SenderChain]:
    by_sender: Dict[str, List[Payment]] = {}
    for p in payments:
        by_sender.setdefault(p.sender, []).append(p)
    chains: List[_SenderChain] = []
    for name in sorted(by_sender):
        txs = sorted(by_sender[name], key=lambda p: p.nonce)
        run: List[Payment] = []
        blocked: List[Payment] = []
        expected: Optional[int] = None
        for p in txs:
            if expected is None:
                expected = p.nonce
            if p.nonce == expected:
                run.append(p)
                expected += 1
            elif p.nonce > expected:
                blocked.append(p)  # nonce gap: this and later nonces are stuck
        chains.append(_SenderChain(name, tuple(run), tuple(blocked)))
    return chains


# --------------------------------------------------------------------------
# Exhaustive search
# --------------------------------------------------------------------------

def _plan(
    base_fee: int,
    target_gas: int,
    payments: Sequence[Payment],
) -> Tuple[Tuple[Tuple[int, ...], ...], int]:
    """Exhaustive search; returns (block contents, maximum on-time count)."""
    gas_limit = 2 * target_gas
    chains = _build_chains(payments)
    sender_pos = {ch.name: i for i, ch in enumerate(chains)}
    tx_by_index = {p.index: p for p in payments}
    chain_txs = [ch.txs for ch in chains]

    def options_for(ci: int, start: int, fee: int) -> List[Tuple[Tuple[int, ...], int]]:
        """Prefix lengths of this sender's remaining chain affordable at `fee`."""
        opts: List[Tuple[Tuple[int, ...], int]] = [((), 0)]
        gas = 0
        idxs: List[int] = []
        for k in range(start, len(chain_txs[ci])):
            p = chain_txs[ci][k]
            if p.fee_cap < fee:
                break  # unaffordable -> this and later nonces blocked here
            gas += p.gas
            if gas > gas_limit:
                break
            idxs.append(p.index)
            opts.append((tuple(idxs), gas))
        return opts

    def block_options(counts: Tuple[int, ...], fee: int):
        per_sender = [options_for(ci, counts[ci], fee) for ci in range(len(chains))]
        result: List[Tuple[Tuple[int, ...], int]] = []

        def combine(ci: int, chosen: Tuple[int, ...], gas: int) -> None:
            if ci == len(per_sender):
                result.append((chosen, gas))
                return
            for idxs, g in per_sender[ci]:
                if gas + g <= gas_limit:
                    combine(ci + 1, chosen + idxs, gas + g)

        combine(0, (), 0)
        return result

    @lru_cache(maxsize=None)
    def rec(step: int, counts: Tuple[int, ...], fee: int):
        """Best (on-time, scheduled, plan) for blocks step..4 from this state."""
        if step > BLOCK_COUNT:
            return (0, 0, ())
        best_obj = None
        best_plan: Tuple[Tuple[int, ...], ...] = ()
        for contents, gas in block_options(counts, fee):
            new_counts = list(counts)
            for i in contents:
                new_counts[sender_pos[tx_by_index[i].sender]] += 1
            nxt = next_base_fee(fee, gas, target_gas)
            sub_on, sub_total, sub_plan = rec(step + 1, tuple(new_counts), nxt)
            here = sum(1 for i in contents if step <= tx_by_index[i].deadline)
            obj = (here + sub_on, len(contents) + sub_total)
            plan = (contents,) + sub_plan
            if (
                best_obj is None
                or obj > best_obj
                or (obj == best_obj and plan < best_plan)
            ):
                best_obj = obj
                best_plan = plan
        return (best_obj[0], best_obj[1], best_plan)

    on_time, _scheduled, contents = rec(1, tuple(0 for _ in chains), base_fee)
    return contents, on_time


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------

def plan(base_fee: int, target_gas: int, payments: Sequence[Payment]) -> PlanResult:
    contents, on_time_count = _plan(base_fee, target_gas, payments)
    gas_limit = 2 * target_gas
    blocks: List[BlockResult] = []
    included: List[int] = []
    on_time: List[int] = []
    late: List[int] = []
    fee = base_fee
    for step in range(1, BLOCK_COUNT + 1):
        idxs = list(contents[step - 1]) if step - 1 < len(contents) else []
        gas_used = sum(payments[i].gas for i in idxs)
        flags: List[bool] = []
        for i in idxs:
            included.append(i)
            if payments[i].deadline >= step:
                on_time.append(i)
                flags.append(True)
            else:
                late.append(i)
                flags.append(False)
        nxt = next_base_fee(fee, gas_used, target_gas)
        blocks.append(
            BlockResult(
                number=step,
                base_fee=fee,
                gas_used=gas_used,
                gas_limit=gas_limit,
                tx_indices=idxs,
                base_fee_next=nxt,
                on_time=flags,
            )
        )
        fee = nxt

    placed = set(included)
    unplaced = sorted(p.index for p in payments if p.index not in placed)
    return PlanResult(
        blocks=blocks,
        on_time=sorted(on_time),
        late=sorted(late),
        unplaced=unplaced,
        on_time_count=len(on_time),
        optimal=True,
    )


def unplaced_reason(
    index: int, payments: Sequence[Payment], blocks: Sequence[BlockResult], target_gas: int
) -> str:
    """Best-effort explanation for a payment that was not scheduled."""
    p = payments[index]
    chains = {ch.name: ch for ch in _build_chains(payments)}
    chain = chains[p.sender]
    if any(p.index == q.index for q in chain.blocked):
        return "nonce 不连续：该发送方更小的 nonce 未提供，无法从最小 nonce 连续入块"
    if p.gas > 2 * target_gas:
        return f"Gas 用量 {p.gas} 超过单块上限 {2 * target_gas}"
    if all(b.base_fee > p.fee_cap for b in blocks):
        return "四块基础费均高于该笔费率上限"
    return "受 Gas 容量或 nonce 先后限制，未被选入这 4 个区块"


def result_to_dict(
    res: PlanResult, payments: Sequence[Payment], target_gas: int, wire: bool = True
) -> dict:
    def tx(i: int) -> dict:
        p = payments[i]
        return {
            "index": p.index,
            "label": f"P{p.index + 1}",
            "sender": p.sender,
            "nonce": p.nonce,
            "gas": p.gas,
            "fee_cap": p.fee_cap,
            "deadline": p.deadline,
        }

    block_of: Dict[int, int] = {}
    for b in res.blocks:
        for i in b.tx_indices:
            block_of[i] = b.number

    not_on_time = []
    for i in sorted(set(res.late) | set(res.unplaced)):
        item = tx(i)
        if i in block_of:
            item["status"] = "late"
            item["block"] = block_of[i]
            item["reason"] = (
                f"已逾期：第 {block_of[i]} 块入块，截止为第 {payments[i].deadline} 块"
            )
        else:
            item["status"] = "unplaced"
            item["block"] = None
            item["reason"] = unplaced_reason(i, payments, res.blocks, target_gas)
        not_on_time.append(item)

    out = {
        "on_time_count": res.on_time_count,
        "total_count": len(payments),
        "optimal": res.optimal,
        "blocks": [
            {
                "number": b.number,
                "base_fee": b.base_fee,
                "gas_used": b.gas_used,
                "gas_limit": b.gas_limit,
                "base_fee_next": b.base_fee_next,
                "txs": [
                    dict(tx(i), on_time=flag)
                    for i, flag in zip(b.tx_indices, b.on_time)
                ],
            }
            for b in res.blocks
        ],
        "not_on_time": not_on_time,
    }
    if not wire:
        return out
    # Wei quantities can exceed JavaScript's safe integer range; send them as
    # exact decimal strings.  Counts and block numbers stay integers.
    big_fields = {
        "base_fee", "base_fee_next", "gas_limit", "gas_used", "fee_cap", "gas", "nonce"
    }

    def encode(v):
        if isinstance(v, dict):
            return {
                k: (str(x) if k in big_fields and isinstance(x, int) and not isinstance(x, bool) else encode(x))
                for k, x in v.items()
            }
        if isinstance(v, list):
            return [encode(x) for x in v]
        return v

    return encode(out)
