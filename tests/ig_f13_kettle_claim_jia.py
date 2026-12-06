"""inkgrind-13 · 失败测甲：分散釜服务「牌匣」的甲写法口径。

主链路：双路抢研磨釜占用（二号釜 / kettle_no=2）。
甲写法正确性口径：
  * 占釜发牌与釜况绑定在同一数据库事务；
  * 落败的那张工票整体回滚，牌匣里不留它的牌；
  * 正式占用行 kettle_units.occupied_lot_id 零改（只指向胜出工票）。

红期预期：/api/kettles/{no}/claim 与牌匣接口尚不存在，本文件先红；
实现后本文件必须全绿，且不允许用单点 hack 凑绿。
"""

from __future__ import annotations

import pytest

import backend.sqlite_boot as boot


KETTLE_NO = 2


def _db_rows(sql: str, params=()):
    conn = boot.get_database().conn
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def _claim(client, headers, lot_id, policy="jia", kettle_no=KETTLE_NO):
    return client.post(
        f"/api/kettles/{kettle_no}/claim",
        headers=headers,
        json={"lot_id": lot_id, "policy": policy},
    )


def _create_lot(client, headers, code: str, hue: str = "甲口径红票") -> int:
    r = client.post(
        "/api/lots", headers=headers, json={"lot_code": code, "hue_name": hue}
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_jia_duel_card_tray_has_exactly_one_effective_card(client, auth_headers):
    """两张工票先后按甲口径抢二号釜：胜出发牌生效，落败 409 回滚。

    红态症状（修复前）：牌匣/投料登记里两张已生效牌都挂在二号釜。
    修复后口径：牌匣中本次决斗只有一张 effective 牌，落败工票零牌行。
    """
    lot_a = _create_lot(client, auth_headers, "IG-F13-JIA-A")
    lot_b = _create_lot(client, auth_headers, "IG-F13-JIA-B")

    win = _claim(client, auth_headers, lot_a, "jia")
    assert win.status_code == 200, win.text
    win_body = win.json()
    assert win_body["outcome"] == "effective"
    assert win_body["card"]["state"] == "effective"
    assert win_body["card"]["lot_id"] == lot_a

    lose = _claim(client, auth_headers, lot_b, "jia")
    assert lose.status_code == 409, lose.text
    assert "占用" in lose.json()["detail"] or "牌" in lose.json()["detail"]

    tray = client.get(f"/api/kettles/{KETTLE_NO}/claims", headers=auth_headers)
    assert tray.status_code == 200, tray.text
    cards = tray.json()["cards"]

    effective = [c for c in cards if c["state"] == "effective"]
    assert len(effective) == 1, f"牌匣已生效牌应为 1 张，实际 {len(effective)}：{effective}"
    assert effective[0]["lot_id"] == lot_a

    # 甲口径：落败工票事务回滚，牌匣里根本没有它的牌行
    assert [c for c in cards if c["lot_id"] == lot_b] == []

    # 正式占用行零改：二号釜只认胜出工票
    kettles = client.get("/api/kettles", headers=auth_headers).json()["kettles"]
    k2 = next(k for k in kettles if k["kettle_no"] == KETTLE_NO)
    assert k2["occupied_lot_id"] == lot_a

    # 数据库层唯一正式牌约束同样成立（防 API 层假绿）
    rows = _db_rows(
        "SELECT COUNT(*) AS c FROM kettle_claim_cards WHERE kettle_no=? AND state='effective'",
        (KETTLE_NO,),
    )
    assert rows[0]["c"] == 1
    loser_rows = _db_rows(
        "SELECT COUNT(*) AS c FROM kettle_claim_cards WHERE kettle_no=? AND lot_id=?",
        (KETTLE_NO, lot_b),
    )
    assert loser_rows[0]["c"] == 0


def test_jia_claim_is_atomic_with_feed_registration(client, auth_headers):
    """老发牌口 /feed 也必须走同一事务：落败工票的投料登记一并回滚。"""
    lot_win = _create_lot(client, auth_headers, "IG-F13-JIA-F1", "甲投料胜")
    lot_lose = _create_lot(client, auth_headers, "IG-F13-JIA-F2", "甲投料败")

    first = client.post(
        f"/api/kettles/{KETTLE_NO}/feed",
        headers=auth_headers,
        json={
            "lot_id": lot_win,
            "channel": "A",
            "wet_weight_g": 120,
            "solvent_reduction_g": 8,
            "same_pen_aligned": True,
        },
    )
    assert first.status_code == 200, first.text

    # 用 B 路绕过「单通道」闸，专门压釜级占用争用
    second = client.post(
        f"/api/kettles/{KETTLE_NO}/feed",
        headers=auth_headers,
        json={
            "lot_id": lot_lose,
            "channel": "B",
            "wet_weight_g": 90,
            "solvent_reduction_g": 4,
            "same_pen_aligned": True,
        },
    )
    assert second.status_code == 409, second.text

    # 落败工票的投料登记随事务回滚，牌匣也无其牌
    feeds = _db_rows(
        "SELECT COUNT(*) AS c FROM feed_registrations WHERE lot_id=?", (lot_lose,)
    )
    assert feeds[0]["c"] == 0
    cards = _db_rows(
        "SELECT COUNT(*) AS c FROM kettle_claim_cards WHERE lot_id=?", (lot_lose,)
    )
    assert cards[0]["c"] == 0

    k2 = client.get(f"/api/kettles/{KETTLE_NO}", headers=auth_headers).json()["kettle"]
    assert k2["occupied_lot_id"] == lot_win


def test_wash_gate_blocks_card_issuance_for_unwashed_kettle(client, auth_headers):
    """清洗闸服务：没洗完的釜不得挂牌占釜（二号釜之外用三号釜压这条边）。"""
    # 三号釜种子 aligned=false 且 wash_complete=false；先对中，只留清洗未完成
    align = client.post(
        "/api/kettles/3/align", headers=auth_headers, json={"aligned": True}
    )
    assert align.status_code == 200, align.text

    lot_w = _create_lot(client, auth_headers, "IG-F13-JIA-W", "未洗釜红票")
    blocked = _claim(client, auth_headers, lot_w, "jia", kettle_no=3)
    assert blocked.status_code == 422, blocked.text
    assert "清洗" in blocked.json()["detail"]

    # 被拦后牌匣/占用行必须零痕迹
    rows = _db_rows(
        "SELECT COUNT(*) AS c FROM kettle_claim_cards WHERE kettle_no=3 AND lot_id=?",
        (lot_w,),
    )
    assert rows[0]["c"] == 0
    k3 = client.get("/api/kettles/3", headers=auth_headers).json()["kettle"]
    assert k3["occupied_lot_id"] is None
    assert k3["wash_complete"] is False

    # 清洗完成后同一工票可以正常挂牌
    done = client.post(
        "/api/wash/complete", headers=auth_headers, json={"kettle_no": 3, "passed": True}
    )
    assert done.status_code == 200, done.text
    ok = _claim(client, auth_headers, lot_w, "jia", kettle_no=3)
    assert ok.status_code == 200, ok.text
    assert ok.json()["outcome"] == "effective"


@pytest.mark.parametrize("policy", ["jia"])
def test_claim_endpoint_requires_auth(client, policy):
    r = client.post(
        f"/api/kettles/{KETTLE_NO}/claim", json={"lot_id": 1, "policy": policy}
    )
    assert r.status_code == 401
