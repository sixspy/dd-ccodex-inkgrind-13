#!/usr/bin/env python3
"""inkgrind-13 · race_ig_f13_claim_duel

并发双请求：两张工票同时来抢二号釜（kettle_no=2，分散釜乙）。

正确性口径（两套发牌不得混用）：
  * policy=jia（甲写法）：占釜发牌与釜况绑在同一数据库事务里；
    落败工票事务回滚，牌匣不留牌，正式占用行零改 → 一个 200、一个 409。
  * policy=yi（乙写法）：胜出工票原子升正为唯一正式牌（state=effective）；
    落败工票只留一条影子排队条（state=shadow，202），排队条绝不冒充已占。

铁律：一釜一张牌，第二张只能排队（或按甲口径回滚）。

用法：
  python race_ig_f13_claim_duel.py --base-url http://127.0.0.1:13511 --policy yi
  python race_ig_f13_claim_duel.py --policy jia
退出码 0 表示争用结果符合口径，1 表示出现双牌/双亮/双队等假绿。
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:13511"
KETTLE_NO = 2

# 两张工票的两个身份：优先 mixer01/mixer02（种子含二号研磨员），
# 旧库只有 mixer01 时自动回退，保证红期复现脚本也能跑。
IDENTITY_PAIRS: tuple[tuple[str, str], ...] = (
    ("mixer01", "mixer01"),
    ("mixer02", "mixer02"),
)


@dataclass
class DuelVerdict:
    policy: str
    kettle_no: int
    statuses: dict[str, int] = field(default_factory=dict)
    outcomes: dict[str, str] = field(default_factory=dict)
    tickets: list[dict[str, Any]] = field(default_factory=list)
    effective_cards: list[dict[str, Any]] = field(default_factory=list)
    shadow_strips: list[dict[str, Any]] = field(default_factory=list)
    board_cell: dict[str, Any] | None = None
    checks: list[tuple[str, bool, str]] = field(default_factory=list)
    prep_drained: int = 0

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, bool(ok), detail))

    def render(self) -> str:
        lines = [
            "=" * 72,
            f"inkgrind-13 抢釜决斗 · 二号釜 · 发牌口径={self.policy}",
            "-" * 72,
            f"  决斗前清理旧牌链：释放并升正 {self.prep_drained} 张旧正式牌",
        ]
        for t in self.tickets:
            lines.append(
                f"  工票 {t['tag']} lot={t['lot_id']} code={t['lot_code']} "
                f"身份={t['username']} -> HTTP {self.statuses.get(t['tag'])} "
                f"outcome={self.outcomes.get(t['tag'], '-')}"
            )
        lines.append("-" * 72)
        lines.append(f"  牌匣已生效牌（effective）: {len(self.effective_cards)} 张")
        for c in self.effective_cards:
            lines.append(
                f"    - {c.get('card_no')} lot={c.get('lot_id')} "
                f"by={c.get('claimed_by')} state={c.get('state')}"
            )
        lines.append(f"  影子排队条（shadow）: {len(self.shadow_strips)} 条")
        for c in self.shadow_strips:
            lines.append(
                f"    - {c.get('card_no')} lot={c.get('lot_id')} "
                f"pos={c.get('queue_pos')} by={c.get('claimed_by')} state={c.get('state')}"
            )
        if self.board_cell is not None:
            bc = self.board_cell
            lines.append(
                f"  研磨看板二号釜亮格: lit_count={bc.get('lit_count')} "
                f"dual_lit={bc.get('dual_lit')} queue={bc.get('queue_count')}"
            )
        lines.append("-" * 72)
        for name, ok, detail in self.checks:
            lines.append(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")
        lines.append("=" * 72)
        lines.append("  裁决: " + ("符合口径 —— 一釜一张牌，第二张已排队/回滚" if self.ok else "违反口径 —— 出现双牌/双亮/双队"))
        return "\n".join(lines)


def login_identity(client: httpx.Client, base_url: str, preferred: tuple[str, str]) -> tuple[dict[str, str], str]:
    """登录一个身份；首选失败则回退 mixer01。"""
    for username, password in (preferred, IDENTITY_PAIRS[0]):
        try:
            r = client.post(
                f"{base_url}/api/auth/login",
                json={"username": username, "password": password},
                timeout=10,
            )
            if r.status_code == 200:
                token = r.json()["token"]
                return {"Authorization": f"Bearer {token}"}, username
        except httpx.HTTPError:
            continue
    raise RuntimeError("无法登录任何工票身份（mixer01/mixer02）")


def create_lot(client: httpx.Client, base_url: str, headers: dict[str, str], code: str, hue: str) -> int:
    r = client.post(
        f"{base_url}/api/lots",
        headers=headers,
        json={"lot_code": code, "hue_name": hue},
        timeout=10,
    )
    r.raise_for_status()
    return int(r.json()["id"])


def drain_kettle(client: httpx.Client, base_url: str, headers: dict[str, str], kettle_no: int) -> int:
    """决斗前清空二号釜上一轮的正式牌链。

    每次 release 会把队首影子原子升正，因此循环释放直到没有 effective 牌；
    这样脚本可对同一数据库重复运行。全新库为空操作；旧版服务无 release 口时静默跳过。
    """
    drained = 0
    for _ in range(32):
        r = client.get(f"{base_url}/api/kettles/{kettle_no}/claims", headers=headers, timeout=10)
        if r.status_code != 200:
            break
        cards = r.json().get("cards", [])
        eff = next((c for c in cards if c.get("state") == "effective"), None)
        if eff is None:
            break
        rel = client.post(
            f"{base_url}/api/kettles/{kettle_no}/claim/release",
            headers=headers,
            json={"lot_id": eff.get("lot_id")},
            timeout=10,
        )
        if rel.status_code != 200:
            break
        drained += 1
    return drained


def run_duel(
    base_url: str = DEFAULT_BASE_URL,
    policy: str = "yi",
    kettle_no: int = KETTLE_NO,
    *,
    users: tuple[tuple[str, str], ...] = IDENTITY_PAIRS,
    timeout: float = 20.0,
) -> DuelVerdict:
    """对指定服务并发发起两张工票的抢釜请求，并核对五页中的关键三处事实。"""
    if policy not in ("jia", "yi"):
        raise ValueError("policy 只能是 jia 或 yi")
    verdict = DuelVerdict(policy=policy, kettle_no=kettle_no)
    stamp = time.time_ns() % 1_000_000

    with httpx.Client(base_url=base_url) as client:
        h_a, u_a = login_identity(client, base_url, users[0])
        h_b, u_b = login_identity(client, base_url, users[1] if len(users) > 1 else users[0])

        verdict.prep_drained = drain_kettle(client, base_url, h_a, kettle_no)

        code_a = f"F13{policy[0].upper()}A{stamp:06d}"[-24:]
        code_b = f"F13{policy[0].upper()}B{stamp:06d}"[-24:]
        lot_a = create_lot(client, base_url, h_a, code_a, "决斗工票甲")
        lot_b = create_lot(client, base_url, h_b, code_b, "决斗工票乙")
        verdict.tickets = [
            {"tag": "A", "lot_id": lot_a, "lot_code": code_a, "username": u_a, "headers": h_a},
            {"tag": "B", "lot_id": lot_b, "lot_code": code_b, "username": u_b, "headers": h_b},
        ]

        barrier = threading.Barrier(2)
        lock = threading.Lock()

        def fire(tag: str, ticket: dict[str, Any]) -> None:
            barrier.wait()  # 两路同时放行，最大化争用窗口
            try:
                r = client.post(
                    f"{base_url}/api/kettles/{kettle_no}/claim",
                    headers=ticket["headers"],
                    json={"lot_id": ticket["lot_id"], "policy": policy},
                    timeout=timeout,
                )
                body: dict[str, Any] = {}
                try:
                    body = r.json()
                except ValueError:
                    body = {"detail": r.text[:200]}
                with lock:
                    verdict.statuses[tag] = r.status_code
                    verdict.outcomes[tag] = str(body.get("outcome") or body.get("detail") or "")
                    ticket["response"] = body
            except Exception as exc:  # noqa: BLE001 - 脚本要把异常变成裁决证据
                with lock:
                    verdict.statuses[tag] = -1
                    verdict.outcomes[tag] = f"EXC {exc!r}"

        threads = [
            threading.Thread(target=fire, args=("A", verdict.tickets[0]), name="f13-claim-A"),
            threading.Thread(target=fire, args=("B", verdict.tickets[1]), name="f13-claim-B"),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout + 5)

        # 牌匣（分散釜服务）——诊断接口缺失/异常也要落成裁决证据，不能直接抛栈
        claims = client.get(
            f"{base_url}/api/kettles/{kettle_no}/claims", headers=h_a, timeout=10
        )
        try:
            tray = claims.json() if claims.status_code == 200 else {"cards": []}
        except ValueError:
            tray = {"cards": []}
        cards = tray.get("cards", [])
        duel_lot_ids = {lot_a, lot_b}
        verdict.effective_cards = [
            c for c in cards if c.get("state") == "effective" and c.get("lot_id") in duel_lot_ids
        ]
        verdict.shadow_strips = [
            c for c in cards if c.get("state") == "shadow" and c.get("lot_id") in duel_lot_ids
        ]
        all_effective = [c for c in cards if c.get("state") == "effective"]

        # 研磨看板占用格
        board = client.get(f"{base_url}/api/board", headers=h_a, timeout=10)
        try:
            board_payload = board.json() if board.status_code == 200 else {}
        except ValueError:
            board_payload = {}
        occupancy = board_payload.get("kettle_occupancy", [])
        verdict.board_cell = next(
            (cell for cell in occupancy if cell.get("kettle_no") == kettle_no), None
        )

        # 调度队列不得因影子条裂成两队 / 不得出现重复 lot
        queue = client.get(f"{base_url}/api/dispatch/queue", headers=h_a, timeout=10)
        try:
            queue_payload = queue.json() if queue.status_code == 200 else {"queue": []}
        except ValueError:
            queue_payload = {"queue": []}
        q_items = queue_payload.get("queue", [])
        q_lot_ids = [q.get("lot_id") for q in q_items]
        queue_no_dup = len(q_lot_ids) == len(set(q_lot_ids))
        shadow_not_dispatched = all(qid not in duel_lot_ids for qid in q_lot_ids)

    # ---- 口径核对 ----
    status_a = verdict.statuses.get("A")
    status_b = verdict.statuses.get("B")
    status_pair = sorted(s for s in (status_a, status_b) if s is not None)

    verdict.add("两请求均有 HTTP 响应（无 5xx/异常）",
                all(s in (200, 202, 409, 422) for s in (status_a, status_b)),
                f"statuses={verdict.statuses}")

    if policy == "jia":
        verdict.add("甲口径：一个胜出 200，一个落败 409 回滚",
                    status_pair == [200, 409], f"status_pair={status_pair}")
        verdict.add("甲口径：牌匣中本次决斗仅 1 张已生效牌",
                    len(verdict.effective_cards) == 1,
                    f"effective={[c.get('lot_id') for c in verdict.effective_cards]}")
        loser_lots = duel_lot_ids - {c.get("lot_id") for c in verdict.effective_cards}
        verdict.add("甲口径：落败工票回滚，牌匣无其任何牌行",
                    not any(c.get("lot_id") in loser_lots for c in cards),
                    f"loser_lots={loser_lots}")
        verdict.add("全局唯一正式牌约束（二号釜 effective 总数=1）",
                    len(all_effective) == 1, f"all_effective={len(all_effective)}")
    else:
        verdict.add("乙口径：胜出 200 effective，落败 202 留影子条",
                    status_pair == [200, 202], f"status_pair={status_pair}")
        verdict.add("乙口径：牌匣中 1 张已生效唯一牌",
                    len(verdict.effective_cards) == 1,
                    f"effective={[c.get('lot_id') for c in verdict.effective_cards]}")
        verdict.add("乙口径：落败工票只留 1 条影子排队条",
                    len(verdict.shadow_strips) == 1,
                    f"shadow={[c.get('lot_id') for c in verdict.shadow_strips]}")
        verdict.add("全局唯一正式牌约束（二号釜 effective 总数=1）",
                    len(all_effective) == 1, f"all_effective={len(all_effective)}")

    bc = verdict.board_cell or {}
    verdict.add("研磨看板二号釜只亮一格（lit_count=1，dual_lit=False）",
                bc.get("lit_count") == 1 and bc.get("dual_lit") is False,
                f"board={bc.get('lit_count')} lit / dual={bc.get('dual_lit')}")
    verdict.add("看板亮格牌与胜出工票一致",
                bool(verdict.effective_cards)
                and bool(bc.get("lit_cells"))
                and bc["lit_cells"][0].get("lot_id") == verdict.effective_cards[0].get("lot_id"),
                "")
    verdict.add("调度队列无重复队项（不裂成两队）", queue_no_dup, f"queue_len={len(q_lot_ids)}")
    verdict.add("影子排队条不混入可调度队列（排队条不许冒充已占/可调度）",
                shadow_not_dispatched, "")

    return verdict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="inkgrind-13 二号釜双工票并发抢牌决斗")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="服务地址，默认 %(default)s")
    parser.add_argument("--policy", choices=("jia", "yi"), default="yi",
                        help="发牌口径：jia=事务回滚；yi=影子排队（默认）")
    parser.add_argument("--kettle-no", type=int, default=KETTLE_NO)
    args = parser.parse_args(argv)

    verdict = run_duel(args.base_url, args.policy, args.kettle_no)
    print(verdict.render())
    return 0 if verdict.ok else 1


if __name__ == "__main__":
    sys.exit(main())
