"""杀青上游称重的一致读取与称重凭据。

杀青的投入重量来自"该批前序的萎凋记录 + 采摘量"。这两份来源分别存在不同的记录里，
中途还可能被更正（例如萎凋失水率被回改）。如果先读批次号、再分别读重量，就可能把
更正前后的两个时间片段拼进同一次写入。

这里提供一次**一致读取**：

1. 先解析批次血缘，确定本次使用的采摘记录与萎凋记录（多筐萎凋必须显式选择，
   不能拿列表第一筐顶替）；
2. 读取两份来源并计算内容版本；
3. 再读一遍版本做核对，版本漂移就整轮重读，而不是拼接；
4. 重读次数用尽仍不稳定，或来源缺失/未读全，则抛 :class:`SourceIncompleteError`，
   调用方不得发布正式结果。

读取结果 :class:`WeighingRead` 里带有可回查的来源引用与称重版本，写入杀青记录后
可以通过 :func:`verify_credential` 与当前来源互相复核。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable

from app.services import lineage
from app.store import store


class SourceError(Exception):
    """称重来源不可用：调用方不能发布正式结果。"""

    def __init__(self, message: str, *, missing: list[dict[str, Any]] | None = None,
                 candidates: list[dict[str, Any]] | None = None,
                 reason: str = "source_unavailable") -> None:
        super().__init__(message)
        self.message = message
        self.missing = missing or []
        self.candidates = candidates or []
        self.reason = reason


class SourceIncompleteError(SourceError):
    """采摘量或萎凋记录缺失、字段读不全。"""

    def __init__(self, message: str, *, missing: list[dict[str, Any]] | None = None,
                 candidates: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message, missing=missing, candidates=candidates,
                         reason="source_incomplete")


class MissingWitheringSelection(SourceError):
    """同批有多筐萎凋实称，必须由操作员指定本次使用哪一条。"""

    def __init__(self, message: str, *, candidates: list[dict[str, Any]]) -> None:
        super().__init__(message, missing=[
            {"module": "withering", "reason": "ambiguous", **item}
            for item in candidates
        ], candidates=candidates, reason="missing_withering_selection")


class SourceChangedError(SourceError):
    """读取过程中来源被更正，无法得到同一时刻的一致快照。"""

    def __init__(self, message: str, *, missing: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message, missing=missing, reason="source_changed")


# 读取步骤观察点：仅用于测试注入"批次号已读、重量尚未读完时上游被更正"的时序。
ReadStepHook = Callable[[str], None]
_read_step_hooks: list[ReadStepHook] = []


def add_read_step_hook(hook: ReadStepHook) -> None:
    """注册一致读取的步骤观察点。"""
    _read_step_hooks.append(hook)


def clear_read_step_hooks() -> None:
    _read_step_hooks.clear()


def _notify(step: str) -> None:
    for hook in list(_read_step_hooks):
        hook(step)


# 参与版本摘要的字段：只要这些字段改动，就视为来源已更正。
PICKING_VERSION_FIELDS = ("鲜叶重量", "采摘日期", "批次号", "登记编号", "status")
WITHERING_VERSION_FIELDS = ("失水率", "产出重量", "批次号", "登记编号",
                            "上游工序", "上游记录ID", "status")


def entry_version(module: str, row: dict[str, Any] | None) -> str:
    """对一条来源记录的内容取稳定摘要，作为"称重版本"的来源部分。"""
    if row is None:
        return ""
    fields = WITHERING_VERSION_FIELDS if module == "withering" else PICKING_VERSION_FIELDS
    payload = {"module": module, "id": row.get("id")}
    for name in sorted(fields):
        payload[name] = row.get(name)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _strict_weight(value: Any) -> float | None:
    """解析重量/百分比：空值视为未填（``None``），不可解析的文本视为没读全（``None``）。"""
    if value is None:
        return None
    text = str(value).replace("kg", "").replace("斤", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except (ValueError, TypeError):
        return None


def _legacy_loss(value: Any) -> float | None:
    """萎凋失水率的读取口径。

    老记录（尤其工序推进自动生成的草稿）可能没有失水率字段，历史口径按 0 处理，
    这里保持原样；但字段写了却读不成数字，说明来源没读全，必须拦住。
    """
    if value is None:
        # 字段根本不存在（工序推进自动生成的旧草稿没有失水率）→ 沿用历史口径 0。
        return 0.0
    text = str(value).strip()
    if not text:
        # 字段存在但为空：来源写了一笔却没读全，不能当 0 放行。
        return None
    return _strict_weight(text)


def _source_ref(module: str, entry_id: int, version: str) -> dict[str, Any]:
    return {"module": module, "entry_id": entry_id, "version": version}


@dataclass
class WeighingRead:
    """一次一致读取的结果（不可发布前先在这里核验）。"""

    batch_no: str
    picking_id: int
    picking_weight: float
    picking_version: str
    withering_id: int
    withering_loss: float
    withering_version: str
    input_weight: float
    withering_recorded_weight: float | None = None
    attempts: int = 1

    @property
    def weighing_version(self) -> str:
        raw = "|".join([
            str(self.picking_id), self.picking_version,
            str(self.withering_id), self.withering_version,
            f"{self.input_weight:.3f}",
        ])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def sources(self) -> dict[str, Any]:
        return {
            "picking": {
                **_source_ref("picking", self.picking_id, self.picking_version),
                "weight": self.picking_weight,
            },
            "withering": {
                **_source_ref("withering", self.withering_id, self.withering_version),
                "loss_rate": self.withering_loss,
                "recorded_weight": self.withering_recorded_weight,
            },
        }

    def credential(self) -> dict[str, Any]:
        """可直接写进杀青记录、也可回查核对的称重凭据。"""
        return {
            "batch_no": self.batch_no,
            "weighing_version": self.weighing_version,
            "input_weight": self.input_weight,
            "sources": self.sources(),
        }


def _withering_candidates(batch_no: str) -> list[dict[str, Any]]:
    candidates = []
    for node in lineage.withering_nodes(batch_no):
        row = node.get("data", {})
        candidates.append({
            "entry_id": int(node["entry_id"]),
            "登记编号": row.get("登记编号", ""),
            "失水率": row.get("失水率", ""),
            "产出重量": row.get("产出重量", ""),
            "status": row.get("status", ""),
        })
    return candidates


def resolve_withering_entry(batch_no: str, withering_entry_id: int | None) -> int:
    """确定本次杀青使用的萎凋记录；多筐未指定时拒绝猜测。"""
    nodes = lineage.withering_nodes(batch_no)
    ids = [int(node["entry_id"]) for node in nodes]
    if withering_entry_id is not None:
        selected = int(withering_entry_id)
        if selected not in ids:
            raise SourceIncompleteError(
                f"萎凋记录#{selected} 不属于批次 {batch_no}，不能作为本次杀青的称重来源",
                missing=[{
                    "module": "withering",
                    "entry_id": selected,
                    "reason": "not_in_batch",
                }],
                candidates=_withering_candidates(batch_no),
            )
        return selected
    if not ids:
        raise SourceIncompleteError(
            f"批次 {batch_no} 缺少萎凋记录，无法取得杀青投入重量",
            missing=[{"module": "withering", "reason": "missing"}],
        )
    if len(ids) > 1:
        candidates = _withering_candidates(batch_no)
        labels = "、".join(
            f"萎凋记录#{item['entry_id']}"
            f"（{item['登记编号'] or '无登记编号'}，失水率 {item['失水率']}）"
            for item in candidates
        )
        raise MissingWitheringSelection(
            f"批次 {batch_no} 有 {len(ids)} 条萎凋实称记录：{labels}；"
            f"缺少萎凋记录选择，请先指定本次杀青使用哪一条，不能默认取列表第一筐",
            candidates=candidates,
        )
    return ids[0]


def _read_once(batch_no: str, withering_entry_id: int | None) -> WeighingRead:
    # 第一步：先读批次号对应的来源清单（采摘 / 萎凋）。
    picking_refs = lineage.picking_nodes(batch_no)
    _notify("batch")
    withering_id = resolve_withering_entry(batch_no, withering_entry_id)
    if not picking_refs:
        raise SourceIncompleteError(
            f"批次 {batch_no} 缺少采摘记录，无法取得杀青投入重量",
            missing=[{"module": "picking", "reason": "missing"}],
        )
    picking_id = int(picking_refs[0]["entry_id"])

    # 第二步：在同一个读取窗口内读完采摘量与萎凋失水率。
    picking_row = store.find("picking", picking_id)
    withering_row = store.find("withering", withering_id)
    _notify("weights")

    missing: list[dict[str, Any]] = []
    if picking_row is None:
        missing.append({"module": "picking", "entry_id": picking_id, "reason": "missing"})
    if withering_row is None:
        missing.append({"module": "withering", "entry_id": withering_id, "reason": "missing"})
    if missing:
        raise SourceIncompleteError(
            f"批次 {batch_no} 的上游称重来源未读全，不能发布正式结果："
            + "、".join(f"{m['module']}#{m.get('entry_id')}" for m in missing),
            missing=missing,
        )

    picking_weight = _strict_weight(picking_row.get("鲜叶重量"))
    withering_loss = _legacy_loss(withering_row.get("失水率"))
    if picking_weight is None or picking_weight <= 0:
        missing.append({"module": "picking", "entry_id": picking_id,
                        "reason": "weight_unreadable", "field": "鲜叶重量"})
    if withering_loss is None:
        missing.append({"module": "withering", "entry_id": withering_id,
                        "reason": "field_unreadable", "field": "失水率"})
    if missing:
        raise SourceIncompleteError(
            f"批次 {batch_no} 的上游称重来源未读全，不能发布正式结果："
            + "、".join(
                f"{m['module']}#{m.get('entry_id')}.{m.get('field', '')}".rstrip(".")
                for m in missing
            ),
            missing=missing,
        )
    assert picking_weight is not None and withering_loss is not None

    picking_version = entry_version("picking", picking_row)
    withering_version = entry_version("withering", withering_row)
    recorded_weight = _strict_weight(withering_row.get("产出重量"))

    # 第三步：核对读取期间版本没有漂移；漂移说明只读到了半截，整轮重来。
    _notify("verify")
    stable_picking = entry_version("picking", store.find("picking", picking_id))
    stable_withering = entry_version("withering", store.find("withering", withering_id))
    if stable_picking != picking_version or stable_withering != withering_version:
        raise SourceChangedError(
            f"批次 {batch_no} 的上游来源在读取过程中被更正，本次不发布，请重新办理",
            missing=[{"module": "withering", "entry_id": withering_id,
                      "reason": "changed_during_read"}],
        )

    input_weight = lineage.compute_after_loss(picking_weight, withering_loss)
    return WeighingRead(
        batch_no=batch_no,
        picking_id=picking_id,
        picking_weight=picking_weight,
        picking_version=picking_version,
        withering_id=withering_id,
        withering_loss=withering_loss,
        withering_version=withering_version,
        input_weight=input_weight,
        withering_recorded_weight=recorded_weight,
    )


def read_weighing(batch_no: str, withering_entry_id: int | None = None,
                  *, attempts: int = 3) -> WeighingRead:
    """一致读取杀青上游称重；不稳定时整轮重读，不拼接不同时间的片段。"""
    if not str(batch_no or "").strip():
        raise SourceIncompleteError("缺少批次号，无法读取杀青上游称重来源")
    last_error: SourceError | None = None
    for attempt in range(1, max(attempts, 1) + 1):
        try:
            result = _read_once(batch_no, withering_entry_id)
            result.attempts = attempt
            return result
        except SourceChangedError as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


def verify_credential(stored: dict[str, Any]) -> dict[str, Any]:
    """按记录里保存的凭据回查当前来源，返回是否还能互相复核。

    输出来源引用与读取时一致（module/entry_id/version），不会把当前值当成历史值。
    """
    sources = stored.get("sources", {}) or {}
    picking = sources.get("picking", {}) or {}
    withering = sources.get("withering", {}) or {}
    picking_row = store.find("picking", int(picking.get("entry_id", 0) or 0))
    withering_row = store.find("withering", int(withering.get("entry_id", 0) or 0))
    current = {
        "picking": entry_version("picking", picking_row),
        "withering": entry_version("withering", withering_row),
    }
    verified = bool(picking_row and withering_row
                    and current["picking"] == picking.get("version")
                    and current["withering"] == withering.get("version"))
    return {
        "verified": verified,
        "stored": stored,
        "current_versions": current,
        "picking": {
            "entry_id": picking.get("entry_id"),
            "version": picking.get("version"),
            "current_version": current["picking"],
            "current_weight": picking_row.get("鲜叶重量") if picking_row else None,
        },
        "withering": {
            "entry_id": withering.get("entry_id"),
            "version": withering.get("version"),
            "current_version": current["withering"],
            "current_loss_rate": withering_row.get("失水率") if withering_row else None,
        },
        "weighing_version": stored.get("weighing_version", ""),
        "input_weight": stored.get("input_weight"),
    }
