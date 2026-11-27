"""工序血缘解析与重量口径的共享实现。

过去杀青的上游称重（``FixingService`` / ``Pipeline.advance_batch``）和萎凋确认时的
重量计算各自在 ``store.get_lineage`` 上遍历一遍，笔数一多就容易出现口径漂移。
这里把"从批次血缘里找采摘、找萎凋、逐级扣减损耗"收拢成唯一入口：

* :func:`compute_lineage_weight` —— 工序推进使用的逐级扣减口径；
* :func:`compute_after_loss` —— 萎凋失水率 / 杀青失重率共用的单步口径；
* :func:`picking_nodes` / :func:`withering_nodes` —— 只读的血缘取数。

所有函数都保持原有算法与舍入（``round(..., 3)``），不改变任何业务字段的含义。
"""
from __future__ import annotations

from typing import Any

from app.store import store


# 制茶工序顺序（下游模块按顺序消费上游产出）
PROCESS_ORDER = [
    "picking",       # 鲜叶采摘
    "withering",     # 萎凋
    "fixing",        # 杀青
    "rolling",       # 揉捻
    "fermentation",  # 发酵
    "drying",        # 干燥
    "grading",       # 精制分级
    "blending",      # 拼配
    "packing",       # 包装
    "trace_code",    # 溯源码段
    "shipment",      # 发运交接
]

# 工序中文名称
PROCESS_NAMES = {
    "picking": "鲜叶采摘",
    "withering": "萎凋",
    "fixing": "杀青",
    "rolling": "揉捻",
    "fermentation": "发酵",
    "drying": "干燥",
    "grading": "精制分级",
    "blending": "拼配",
    "packing": "包装",
    "trace_code": "溯源码段",
    "shipment": "发运交接",
}

# 每道工序在血缘重量链上的损耗字段与系数。
# drying 只按含水率的一半扣减，这是历史口径，不能改。
LOSS_RULES: dict[str, tuple[str, float]] = {
    "withering": ("失水率", 1.0),
    "fixing": ("失重率", 1.0),
    "drying": ("含水率", 0.5),
    "grading": ("碎末比例", 1.0),
}


def picking_nodes(batch_no: str) -> list[dict[str, Any]]:
    """返回该批次中的采摘来源候选。"""
    return batch_module_nodes(batch_no, "picking")


def withering_nodes(batch_no: str) -> list[dict[str, Any]]:
    """返回该批次中的萎凋实称候选；同一批次可能有多筐。"""
    return batch_module_nodes(batch_no, "withering")


def batch_module_nodes(batch_no: str, module: str) -> list[dict[str, Any]]:
    """返回批次中某工序的来源节点：先血缘登记顺序，再补齐标了同批次号的记录。

    旧记录可能只写了批次号而没有登记血缘，称重来源仍应能找到并由操作员确认。
    """
    result: list[dict[str, Any]] = []
    seen: set[int] = set()
    for node in store.get_lineage(batch_no):
        if node["module"] != module:
            continue
        entry_id = int(node["entry_id"])
        seen.add(entry_id)
        result.append(node)
    for row in store.rows(module):
        entry_id = int(row.get("id", 0))
        if entry_id in seen:
            continue
        if str(row.get("批次号") or "").strip() != batch_no:
            continue
        result.append({"module": module, "entry_id": entry_id, "data": dict(row)})
    return result


def raw_picking_weight(batch_no: str) -> float | None:
    """取批次血缘里第一条采摘记录的鲜叶重量（沿用原有取数顺序）。"""
    for node in store.get_lineage(batch_no):
        if node["module"] == "picking":
            return store.parse_weight(node.get("data", {}).get("鲜叶重量", 0))
    return None


def apply_loss(weight: float, module: str, data: dict[str, Any]) -> float:
    """按工序损耗规则扣减一次重量，保留原有 ``round(..., 3)``。"""
    rule = LOSS_RULES.get(module)
    if rule is None:
        return weight
    field, factor = rule
    loss = store.parse_weight(data.get(field, 0)) / 100.0
    return round(weight * (1.0 - loss * factor), 3)


def compute_lineage_weight(batch_no: str,
                           current_entry: dict[str, Any] | None = None) -> float:
    """从批次血缘链中层层计算当前工序后的物料重量。

    与重构前的 ``Pipeline._compute_current_weight`` 完全一致：以采摘鲜叶重量为起点，
    按血缘登记顺序依次应用萎凋 / 杀青 / 干燥 / 分级损耗，每一步单独舍入到 3 位。
    没有采摘记录时退回当前记录上的鲜叶重量。
    """
    lineage = store.get_lineage(batch_no)
    for node in lineage:
        if node["module"] != "picking":
            continue
        weight = store.parse_weight(node.get("data", {}).get("鲜叶重量", 0))
        for item in lineage:
            weight = apply_loss(weight, item["module"], item.get("data", {}))
        return max(weight, 0.0)

    if current_entry is not None:
        return store.parse_weight(current_entry.get("鲜叶重量", 0))
    return 0.0


def compute_after_loss(input_weight: float, loss_rate_pct: float) -> float:
    """单步损耗口径：``round(投入重量 * (1 - 损耗率/100), 3)``。

    萎凋失水率、杀青失重率共用；算法与舍入跟重构前逐字一致。
    """
    return round(input_weight * (1.0 - loss_rate_pct / 100.0), 3)


def loss_field_for(module: str) -> str | None:
    """返回工序对应的损耗字段名，没有损耗字段返回 ``None``。"""
    rule = LOSS_RULES.get(module)
    return rule[0] if rule else None
