"""inkgrind-13 · 失败测乙：研磨看板把二号釜画成双格都亮的修复口径。

乙写法正确性口径：
  * 落败工票只留一条影子排队条（state=shadow，接口 202）；
  * 胜出工票原子升正，成为二号釜唯一正式牌（state=effective）；
  * 研磨看板的二号釜占用格只许亮一盏（lit_count=1, dual_lit=False），
    影子条只能进排队区，绝不能画成第二盏占用灯；
  * 胜者释放后，队首影子条原子升正，看板亮格随之唯一切换。

红期预期：/api/board 尚无 kettle_occupancy 占用格数据、/claim 不存在，
本文件先红；实现后全绿。
"""

from __future__ import annotations

import backend.sqlite_boot as boot


KETTLE_NO = 2


def _db_rows(sql: str, params=()):
    conn = boot.get_database().conn
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def _create_lot(client, headers, code: str, hue: str) -> int:
    r = client.post(
        "/api/lots", headers=headers, json={"lot_code": code, "hue_name": hue}
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _board_cell(client, headers, kettle_no=KETTLE_NO):
    board = client.get("/api/board", headers=headers)
    assert board.status_code == 200, board.text
    occupancy = board.json().get("kettle_occupancy")
    assert isinstance(occupancy, list), "看板必须下发 kettle_occupancy 占用格数据"
    cell = next((c for c in occupancy if c["kettle_no"] == kettle_no), None)
    assert cell is not None, f"看板占用格缺少 {kettle_no} 号釜"
    return cell


def test_board_payload_carries_occupancy_grid(client, auth_headers):
    """研磨看板服务必须为每台釜画占用格（红态时该字段缺失）。"""
    cell = _board_cell(client, auth_headers)
    for key in ("kettle_no", "label", "lit_cells", "lit_count", "dual_lit",
                "shadow_strips", "queue_count"):
        assert key in cell, f"二号釜占用格缺少字段 {key}"
    assert cell["lit_count"] == 0  # 全新临时库，二号釜尚无牌


def test_yi_duel_board_lights_exactly_one_cell(client, auth_headers):
    """乙口径决斗后：看板二号釜只亮胜者一格；败者是影子条不是第二盏灯。"""
    lot_win = _create_lot(client, auth_headers, "IG-F13-YI-W", "乙口径胜票")
    lot_lose = _create_lot(client, auth_headers, "IG-F13-YI-L", "乙口径败票")

    win = client.post(
        f"/api/kettles/{KETTLE_NO}/claim",
        headers=auth_headers,
        json={"lot_id": lot_win, "policy": "yi"},
    )
    assert win.status_code == 200, win.text
    assert win.json()["outcome"] == "effective"

    lose = client.post(
        f"/api/kettles/{KETTLE_NO}/claim",
        headers=auth_headers,
        json={"lot_id": lot_lose, "policy": "yi"},
    )
    assert lose.status_code == 202, lose.text
    lose_body = lose.json()
    assert lose_body["outcome"] == "queued_shadow"
    assert lose_body["card"]["state"] == "shadow"
    assert lose_body["card"]["lot_id"] == lot_lose

    # 牌匣：一张正式牌 + 一条影子排队条
    tray = client.get(f"/api/kettles/{KETTLE_NO}/claims", headers=auth_headers).json()
    cards = tray["cards"]
    effective = [c for c in cards if c["state"] == "effective"]
    shadow = [c for c in cards if c["state"] == "shadow"]
    assert len(effective) == 1 and effective[0]["lot_id"] == lot_win
    assert len(shadow) == 1 and shadow[0]["lot_id"] == lot_lose
    assert shadow[0]["queue_pos"] == 1

    # 研磨看板占用格：核心断言——不得双格都亮
    cell = _board_cell(client, auth_headers)
    assert cell["lit_count"] == 1, f"二号釜亮格数应为 1，实际 {cell['lit_count']}"
    assert cell["dual_lit"] is False, "二号釜被画成双格都亮（假绿/双牌症状）"
    assert len(cell["lit_cells"]) == 1
    assert cell["lit_cells"][0]["lot_id"] == lot_win
    assert cell["queue_count"] == 1
    assert cell["shadow_strips"][0]["lot_id"] == lot_lose
    # 影子条绝不能出现在亮格列表里
    assert all(c["lot_id"] != lot_lose for c in cell["lit_cells"])

    # 看板批次卡：只有胜者批次绑定二号釜；影子工票不得冒充已占釜号
    board = client.get("/api/board", headers=auth_headers).json()
    lot_cards = {c["id"]: c for col in board["columns"] for c in col["cards"]}
    assert lot_cards[lot_win]["kettle_no"] == KETTLE_NO
    assert lot_cards[lot_lose]["kettle_no"] is None

    # 调度队列不得把影子条排成第二支队：影子批次仍在研磨中，不在可调度队列
    queue = client.get("/api/dispatch/queue", headers=auth_headers).json()["queue"]
    q_ids = [q["lot_id"] for q in queue]
    assert len(q_ids) == len(set(q_ids)), "调度队列出现重复队项（裂成两队）"
    assert lot_lose not in q_ids and lot_win not in q_ids

    # 数据库唯一正式牌索引口径
    n_eff = _db_rows(
        "SELECT COUNT(*) AS c FROM kettle_claim_cards WHERE kettle_no=? AND state='effective'",
        (KETTLE_NO,),
    )[0]["c"]
    assert n_eff == 1


def test_yi_shadow_head_promotes_atomically_after_release(client, auth_headers):
    """胜者释放二号釜后，队首影子条原子升正，看板亮格唯一切换给败票。"""
    lot_win = _create_lot(client, auth_headers, "IG-F13-YI-PW", "升正前胜")
    lot_next = _create_lot(client, auth_headers, "IG-F13-YI-PN", "影子升正")
    client.post(f"/api/kettles/{KETTLE_NO}/claim", headers=auth_headers,
                 json={"lot_id": lot_win, "policy": "yi"}).raise_for_status()
    queued = client.post(f"/api/kettles/{KETTLE_NO}/claim", headers=auth_headers,
                         json={"lot_id": lot_next, "policy": "yi"})
    assert queued.status_code == 202, queued.text

    release = client.post(
        f"/api/kettles/{KETTLE_NO}/claim/release",
        headers=auth_headers,
        json={"lot_id": lot_win},
    )
    assert release.status_code == 200, release.text
    rel = release.json()
    assert rel["outcome"] == "promoted"
    assert rel["card"]["state"] == "effective"
    assert rel["card"]["lot_id"] == lot_next

    cell = _board_cell(client, auth_headers)
    assert cell["lit_count"] == 1 and cell["dual_lit"] is False
    assert cell["lit_cells"][0]["lot_id"] == lot_next
    assert cell["queue_count"] == 0

    k2 = client.get("/api/kettles", headers=auth_headers).json()["kettles"]
    k2 = next(k for k in k2 if k["kettle_no"] == KETTLE_NO)
    assert k2["occupied_lot_id"] == lot_next

    # 新胜者再释放且无排队者：二号釜回到全灭，正式占用行清空
    release2 = client.post(
        f"/api/kettles/{KETTLE_NO}/claim/release",
        headers=auth_headers,
        json={"lot_id": lot_next},
    )
    assert release2.status_code == 200, release2.text
    assert release2.json()["outcome"] == "released"
    cell2 = _board_cell(client, auth_headers)
    assert cell2["lit_count"] == 0
    k2 = client.get("/api/kettles", headers=auth_headers).json()["kettles"]
    k2 = next(k for k in k2 if k["kettle_no"] == KETTLE_NO)
    assert k2["occupied_lot_id"] is None
