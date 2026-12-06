"""清洗未完成禁开下一色相。"""

from __future__ import annotations

from typing import Any


class WashGateError(RuntimeError):
    pass


def assert_kettle_wash_ready(kettle: dict[str, Any]) -> None:
    """挂牌/占釜前的清洗闸：没洗完的釜不得发牌占用。

    inkgrind-13 跨服务口径：清洗闸与抢釜发牌联动，
    避免「没洗完的釜也挂牌」。
    """
    if not kettle.get("wash_complete"):
        raise WashGateError(
            f"釜 {kettle.get('kettle_no')} 清洗未完成，禁止挂牌占釜；"
            "请先完成清洗并通过清洗闸"
        )


def assert_wash_before_hue_switch(kettle: dict[str, Any], next_hue: str) -> None:
    if not kettle.get("wash_complete"):
        raise WashGateError("清洗未完成，禁止切换下一色相")
    last = kettle.get("last_wash_hue")
    if last and last != next_hue and not kettle.get("wash_complete"):
        raise WashGateError(f"上一色相 {last} 清洗未完成")


def wash_complete_payload(kettle_no: int, hue: str) -> dict[str, Any]:
    return {"kettle_no": kettle_no, "target_hue": hue, "wash_complete": True}