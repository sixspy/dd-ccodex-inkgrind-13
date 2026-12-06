"""双路抢研磨釜占用（inkgrind-13 / 规则 R13）。

铁律：一釜一张正式牌，第二张只能排队（乙）或整笔回滚（甲）。

两套发牌口径严格分离，不得混用：

* ``jia``（甲写法）：占釜发牌与釜况绑定在**同一数据库事务**里。
  争抢落败的工票抛 :class:`KettleClaimError`，事务整体回滚——
  牌匣里不留落败牌行，``kettle_units.occupied_lot_id`` 正式占用行零改。
* ``yi``（乙写法）：胜出工票在事务内原子写入唯一 ``effective`` 正式牌并
  切换釜况；落败工票只写一条 ``shadow`` 影子排队条（接口 202）。
  影子条永远不是占用；胜者释放后队首影子条在同一事务内原子升正。

数据库层由部分唯一索引
``ux_kettle_effective_card ON kettle_claim_cards(kettle_no) WHERE state='effective'``
兜底：即使应用层锁失效，同一釜也不可能出现两张已生效牌。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from backend.sqlite_boot import fetch_all, fetch_one

CARD_EFFECTIVE = "effective"  # 唯一正式牌（已生效 / 升正）
CARD_SHADOW = "shadow"  # 影子排队条（不得冒充已占）
CARD_RELEASED = "released"  # 已释放的历史牌

POLICY_JIA = "jia"
POLICY_YI = "yi"
POLICIES = (POLICY_JIA, POLICY_YI)


class KettleClaimError(RuntimeError):
    """抢釜失败（口径冲突）。``status_code`` 供 API 层映射 HTTP 状态。"""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _card_dict(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in ("id", "kettle_no", "lot_id", "queue_pos"):
        if key in data and data[key] is not None:
            data[key] = int(data[key])
    return data


def _kettle_brief(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    d = dict(row)
    return {
        "kettle_no": d["kettle_no"],
        "label": d.get("label"),
        "aligned": bool(d.get("aligned")),
        "occupied_lot_id": d.get("occupied_lot_id"),
        "channel_a_open": bool(d.get("channel_a_open")),
        "channel_b_open": bool(d.get("channel_b_open")),
        "solvent_valve_ok": bool(d.get("solvent_valve_ok")),
        "last_wash_hue": d.get("last_wash_hue"),
        "wash_complete": bool(d.get("wash_complete")),
    }


def assert_kettle_not_double_claimed(kettle: dict[str, Any], requesting_lot_id: int) -> None:
    """旧版空桩校验，保留兼容；新链路以 :func:`apply_claim_locked` 的事务裁决为准。"""
    occ = kettle.get("occupied_lot_id")
    if occ is not None and occ != requesting_lot_id:
        raise KettleClaimError(f"釜 {kettle.get('kettle_no')} 已被批次 {occ} 占用")


def claim_kettle(kettle: dict[str, Any], lot_id: int) -> dict[str, Any]:
    """旧版纯内存 helper，保留兼容。"""
    updated = dict(kettle)
    updated["occupied_lot_id"] = lot_id
    return updated


@contextmanager
def claim_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """对抢釜写事务加写锁并保证原子提交/回滚。

    使用 ``BEGIN IMMEDIATE`` 让并发请求在 SQLite 写锁上串行化，
    配合 ``busy_timeout`` 等待前一个决斗事务提交。
    """
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _next_card_no(conn: sqlite3.Connection, kettle_no: int, kind: str) -> str:
    prefix = f"K{kettle_no}-{kind}-"
    row = conn.execute(
        """
        SELECT card_no FROM kettle_claim_cards
        WHERE kettle_no=? AND card_no LIKE ?
        ORDER BY id DESC LIMIT 1
        """,
        (kettle_no, prefix + "%"),
    ).fetchone()
    seq = 1
    if row is not None:
        try:
            seq = int(str(row["card_no"]).rsplit("-", 1)[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    return f"{prefix}{seq:04d}"


def _shadow_queue(conn: sqlite3.Connection, kettle_no: int) -> list[dict[str, Any]]:
    return fetch_all(
        conn,
        """
        SELECT c.*, l.lot_code AS lot_code, l.hue_name AS hue_name
        FROM kettle_claim_cards c
        LEFT JOIN ink_lots l ON l.id = c.lot_id
        WHERE c.kettle_no=? AND c.state=?
        ORDER BY c.queue_pos ASC, c.id ASC
        """,
        (kettle_no, CARD_SHADOW),
    )


def apply_claim_locked(
    conn: sqlite3.Connection,
    *,
    kettle_no: int,
    lot_id: int,
    policy: str,
    actor_username: str = "",
    actor_display: str = "",
    channel: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """在已开启的 ``claim_transaction`` 内执行发牌裁决（不自行提交）。

    返回 ``{"outcome", "card", "kettle", "queue_position"}``。
    甲口径落败时抛 :class:`KettleClaimError`，由外层事务回滚。
    """
    if policy not in POLICIES:
        raise KettleClaimError(f"未知发牌口径：{policy}", status_code=422)
    now = now or _now()

    kettle = conn.execute(
        "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
    ).fetchone()
    if kettle is None:
        raise KettleClaimError(f"釜 {kettle_no} 不存在", status_code=404)
    lot = conn.execute(
        "SELECT * FROM ink_lots WHERE id=?", (lot_id,)
    ).fetchone()
    if lot is None:
        raise KettleClaimError(f"批次 {lot_id} 不存在", status_code=404)

    effective = conn.execute(
        "SELECT * FROM kettle_claim_cards WHERE kettle_no=? AND state=?",
        (kettle_no, CARD_EFFECTIVE),
    ).fetchone()

    # 同一工票重复抢同一釜：幂等返回已生效牌，不重复发牌。
    if effective is not None and int(effective["lot_id"]) == int(lot_id):
        return {
            "outcome": "already_effective",
            "card": _card_dict(effective),
            "kettle": _kettle_brief(kettle),
            "queue_position": None,
        }

    if effective is not None:
        owner = fetch_one(
            conn, "SELECT lot_code FROM ink_lots WHERE id=?", (effective["lot_id"],)
        )
        owner_code = owner["lot_code"] if owner else f"lot-{effective['lot_id']}"
        base_msg = (
            f"釜 {kettle_no} 已有唯一正式牌 {effective['card_no']}"
            f"（工票 {owner_code}），一釜一张牌，第二张只能排队"
        )
        if policy == POLICY_JIA:
            # 甲写法：落败工票整笔回滚，牌匣零牌行、正式占用行零改。
            raise KettleClaimError(
                base_msg + "；甲口径：落败工票事务回滚，正式占用行零改",
                status_code=409,
            )

        # 乙写法：落败工票只留影子排队条。
        pos_row = conn.execute(
            """
            SELECT COALESCE(MAX(queue_pos), 0) + 1 AS next_pos
            FROM kettle_claim_cards
            WHERE kettle_no=? AND state=?
            """,
            (kettle_no, CARD_SHADOW),
        ).fetchone()
        queue_pos = int(pos_row["next_pos"])
        card_no = _next_card_no(conn, kettle_no, "SHD")
        cur = conn.execute(
            """
            INSERT INTO kettle_claim_cards(
                card_no,kettle_no,lot_id,policy,state,queue_pos,channel,
                claimed_by,claimed_by_name,detail,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                card_no,
                kettle_no,
                lot_id,
                POLICY_YI,
                CARD_SHADOW,
                queue_pos,
                channel,
                actor_username,
                actor_display,
                f"乙口径影子排队：等待 {effective['card_no']} 释放后升正",
                now,
            ),
        )
        card = conn.execute(
            "SELECT * FROM kettle_claim_cards WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        return {
            "outcome": "queued_shadow",
            "card": _card_dict(card),
            "kettle": _kettle_brief(kettle),
            "queue_position": queue_pos,
        }

    # 釜无正式牌：本工票原子发唯一正式牌并切换釜况。
    card_no = _next_card_no(conn, kettle_no, "EFF")
    cur = conn.execute(
        """
        INSERT INTO kettle_claim_cards(
            card_no,kettle_no,lot_id,policy,state,queue_pos,channel,
            claimed_by,claimed_by_name,detail,created_at,promoted_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            card_no,
            kettle_no,
            lot_id,
            policy,
            CARD_EFFECTIVE,
            None,
            channel,
            actor_username,
            actor_display,
            f"{ '甲' if policy == POLICY_JIA else '乙'}口径胜出：原子取得二号釜唯一牌",
            now,
            now,
        ),
    )
    card_id = cur.lastrowid
    conn.execute(
        "UPDATE kettle_units SET occupied_lot_id=? WHERE kettle_no=?",
        (lot_id, kettle_no),
    )
    conn.execute(
        "UPDATE ink_lots SET kettle_no=?, updated_at=? WHERE id=?",
        (kettle_no, now, lot_id),
    )
    card = conn.execute(
        "SELECT * FROM kettle_claim_cards WHERE id=?", (card_id,)
    ).fetchone()
    kettle_after = conn.execute(
        "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
    ).fetchone()
    return {
        "outcome": "effective",
        "card": _card_dict(card),
        "kettle": _kettle_brief(kettle_after),
        "queue_position": None,
    }


def issue_claim(conn: sqlite3.Connection, **kwargs: Any) -> dict[str, Any]:
    """开事务执行一次完整发牌（API 层使用独立连接时调用）。"""
    with claim_transaction(conn):
        return apply_claim_locked(conn, **kwargs)


def release_claim(
    conn: sqlite3.Connection,
    *,
    kettle_no: int,
    lot_id: int | None = None,
    actor_username: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    """释放釜上唯一正式牌；若有影子队首，同一事务内原子升正。"""
    now = now or _now()
    with claim_transaction(conn):
        effective = conn.execute(
            "SELECT * FROM kettle_claim_cards WHERE kettle_no=? AND state=?",
            (kettle_no, CARD_EFFECTIVE),
        ).fetchone()
        if effective is None:
            raise KettleClaimError(f"釜 {kettle_no} 当前没有生效中的正式牌可释放", 409)
        if lot_id is not None and int(effective["lot_id"]) != int(lot_id):
            raise KettleClaimError(
                f"工票 {lot_id} 不是釜 {kettle_no} 的持牌工票 "
                f"（当前持牌 lot={effective['lot_id']}）",
                409,
            )

        released_card = _card_dict(effective)
        conn.execute(
            "UPDATE kettle_claim_cards SET state=?, released_at=? WHERE id=?",
            (CARD_RELEASED, now, effective["id"]),
        )
        conn.execute(
            "UPDATE kettle_units SET occupied_lot_id=NULL WHERE kettle_no=?",
            (kettle_no,),
        )

        nxt = conn.execute(
            """
            SELECT * FROM kettle_claim_cards
            WHERE kettle_no=? AND state=?
            ORDER BY queue_pos ASC, id ASC LIMIT 1
            """,
            (kettle_no, CARD_SHADOW),
        ).fetchone()

        if nxt is None:
            return {
                "outcome": "released",
                "card": None,
                "released_card": released_card,
                "kettle": _kettle_brief(
                    conn.execute(
                        "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
                    ).fetchone()
                ),
            }

        # 队首影子条原子升正：先释旧牌已腾出部分唯一索引，再把影子置为 effective。
        conn.execute(
            """
            UPDATE kettle_claim_cards
            SET state=?, promoted_at=?, queue_pos=NULL,
                detail=COALESCE(detail,'') || '；释放队首后原子升正'
            WHERE id=?
            """,
            (CARD_EFFECTIVE, now, nxt["id"]),
        )
        conn.execute(
            "UPDATE kettle_units SET occupied_lot_id=? WHERE kettle_no=?",
            (nxt["lot_id"], kettle_no),
        )
        conn.execute(
            "UPDATE ink_lots SET kettle_no=?, updated_at=? WHERE id=?",
            (kettle_no, now, nxt["lot_id"]),
        )
        promoted = conn.execute(
            "SELECT * FROM kettle_claim_cards WHERE id=?", (nxt["id"],)
        ).fetchone()
        kettle_after = conn.execute(
            "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
        ).fetchone()
        return {
            "outcome": "promoted",
            "card": _card_dict(promoted),
            "released_card": released_card,
            "kettle": _kettle_brief(kettle_after),
            "actor": actor_username,
        }


def list_claim_cards(conn: sqlite3.Connection, kettle_no: int) -> dict[str, Any]:
    """分散釜服务的「牌匣」：某釜全部牌行 + 已生效牌 + 影子排队队。"""
    cards = fetch_all(
        conn,
        """
        SELECT c.*, l.lot_code AS lot_code, l.hue_name AS hue_name
        FROM kettle_claim_cards c
        LEFT JOIN ink_lots l ON l.id = c.lot_id
        WHERE c.kettle_no=?
        ORDER BY c.id ASC
        """,
        (kettle_no,),
    )
    return {
        "kettle_no": kettle_no,
        "cards": cards,
        "effective": [c for c in cards if c["state"] == CARD_EFFECTIVE],
        "shadow_queue": [c for c in cards if c["state"] == CARD_SHADOW],
    }


def occupancy_grid(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """研磨看板服务的「占用格」数据：每釜一盏/多盏亮格对应 effective 牌。

    正常口径下每釜 ``lit_count`` 恒为 1；``dual_lit`` 是双牌故障的显式信号，
    供看板与测试在红态/回归时一眼识别「二号釜双格都亮」。
    """
    kettles = fetch_all(conn, "SELECT * FROM kettle_units ORDER BY kettle_no")
    grid: list[dict[str, Any]] = []
    for kettle in kettles:
        lit_cells = fetch_all(
            conn,
            """
            SELECT c.card_no, c.lot_id, c.kettle_no, c.state, c.policy,
                   c.claimed_by, c.claimed_by_name, c.promoted_at,
                   l.lot_code AS lot_code, l.hue_name AS hue_name
            FROM kettle_claim_cards c
            LEFT JOIN ink_lots l ON l.id = c.lot_id
            WHERE c.kettle_no=? AND c.state=?
            ORDER BY c.id ASC
            """,
            (kettle["kettle_no"], CARD_EFFECTIVE),
        )
        shadow_strips = fetch_all(
            conn,
            """
            SELECT c.card_no, c.lot_id, c.kettle_no, c.state, c.queue_pos,
                   c.claimed_by, c.claimed_by_name, c.created_at,
                   l.lot_code AS lot_code, l.hue_name AS hue_name
            FROM kettle_claim_cards c
            LEFT JOIN ink_lots l ON l.id = c.lot_id
            WHERE c.kettle_no=? AND c.state=?
            ORDER BY c.queue_pos ASC, c.id ASC
            """,
            (kettle["kettle_no"], CARD_SHADOW),
        )
        grid.append(
            {
                "kettle_no": kettle["kettle_no"],
                "label": kettle["label"],
                "aligned": bool(kettle["aligned"]),
                "wash_complete": bool(kettle["wash_complete"]),
                "formal_occupied_lot_id": kettle["occupied_lot_id"],
                "lit_cells": lit_cells,
                "lit_count": len(lit_cells),
                "dual_lit": len(lit_cells) > 1,
                "shadow_strips": shadow_strips,
                "queue_count": len(shadow_strips),
            }
        )
    return grid
