"""杀青工序领域服务：记录杀青参数，校验锅温与投叶量范围，校验上游萎凋。

杀青的投入重量不再是"随手从血缘里取一个数"，而是通过
:func:`app.services.weighing.read_weighing` 做一次**一致读取**：同一次办理里
同时读该批前序的萎凋记录和采摘量，并把来源引用与称重版本写进记录，事后可以
回查复核。来源缺失、未读全、读取期间被更正时不发布正式结果。
"""
from __future__ import annotations
from typing import Any

from app.services import weighing
from app.services.base import BaseModuleService
from app.store import store


class FixingService(BaseModuleService):
    MODULE = "fixing"
    ENTITY = "杀青记录"
    OPERATION_TERM = "记录杀青"
    LIST_FIELDS = ["锅温设定", "杀青时长", "投叶量", "失重率", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["锅温设定", "杀青时长", "投叶量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"记录杀青": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    # 称重凭据在杀青记录上的字段名（对外结构保持稳定，便于回查）
    CREDENTIAL_FIELD = "称重凭据"

    def validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        temp = store.parse_weight(values.get("锅温设定", "0"))
        if temp < 180:
            errors.append("锅温设定不得低于180℃")
        elif temp > 350:
            errors.append("锅温设定不得高于350℃")
        leaf_weight = store.parse_weight(values.get("投叶量", "0"))
        if leaf_weight <= 0:
            errors.append("投叶量必须大于0")
        weight_loss = store.parse_weight(values.get("失重率", "0"))
        if weight_loss < 0 or weight_loss > 50:
            errors.append("杀青失重率应在0-50%之间")
        # 上游工序校验
        upstream_module = values.get("上游工序")
        upstream_id = values.get("上游记录ID")
        if upstream_module and upstream_id is not None:
            upstream = store.find(upstream_module, int(upstream_id))
            if upstream is None:
                errors.append(f"上游记录 {upstream_module}/{upstream_id} 不存在")
            elif upstream.get("status") != "已确认":
                errors.append(f"上游记录 {upstream_module}/{upstream_id} 未确认，不能进行杀青")
        return errors

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """通用动作入口：记录杀青统一走一致读取，避免绕过上游称重核验。"""
        if action == self.OPERATION_TERM:
            result = self.record_fixing(entry_id)
            return result.get("entry"), result.get("message", "")
        return super().run_action(entry_id, action)

    def on_confirm(self, entry: dict[str, Any], action: str) -> tuple[bool, str | None]:
        """杀青确认后计算重量和产出（失重率算法与舍入沿用原实现）。"""
        if action == "记录杀青":
            upstream_weight = store.parse_weight(entry.get("上游重量", "0"))
            loss_rate = store.parse_weight(entry.get("失重率", "0"))
            if upstream_weight > 0 and loss_rate > 0:
                entry["产出重量"] = self.calc_weight_after_fixing(upstream_weight, loss_rate)
        return True, None

    def calc_weight_after_fixing(self, input_weight: float, loss_rate: float) -> float:
        """根据投入重量和失重率计算杀青后重量。"""
        return round(input_weight * (1.0 - loss_rate / 100.0), 3)

    def get_upstream_withering(self, entry_id: int) -> dict[str, Any] | None:
        """获取杀青记录的上游萎凋记录（原有回查口径不变）。"""
        row = store.find(self.MODULE, entry_id)
        if row is None:
            return None
        upstream_module = row.get("上游工序")
        upstream_id = row.get("上游记录ID")
        if upstream_module and upstream_id is not None:
            return store.find(upstream_module, int(upstream_id))
        return None

    # ── 上游称重一致读取 ──

    def _batch_no_for(self, row: dict[str, Any]) -> str:
        """定位本次办理使用的批次号。

        旧草稿可能只写了批次号；也兼容只写了上游萎凋记录的草稿。
        """
        batch_no = str(row.get("批次号") or "").strip()
        if batch_no:
            return batch_no
        upstream_module = row.get("上游工序")
        upstream_id = row.get("上游记录ID")
        if upstream_module and upstream_id is not None:
            upstream = store.find(str(upstream_module), int(upstream_id))
            if upstream is not None:
                return str(upstream.get("批次号") or "").strip()
        return ""

    def _selected_withering(self, row: dict[str, Any],
                            withering_entry_id: int | None) -> int | None:
        """本次办理指定使用的萎凋实称。

        优先级：调用方显式补选 > 记录上已明确写着的上游萎凋（例如工序推进自动
        交棒的记录）> 不指定（由一致读取判断是否唯一）。
        """
        if withering_entry_id is not None:
            return int(withering_entry_id)
        upstream_module = row.get("上游工序")
        upstream_id = row.get("上游记录ID")
        if upstream_module == "withering" and upstream_id is not None:
            return int(upstream_id)
        return None

    def preview_weighing(self, entry_id: int,
                         withering_entry_id: int | None = None) -> dict[str, Any]:
        """预览本次杀青将采用的称重来源与投入重量。

        同批有多筐萎凋实称且未指定时，返回 ``ok=False``，在 ``missing`` 中明确
        列出缺少选择的是哪几条萎凋记录，并给出候选，绝不默认取第一筐。
        """
        row = store.find(self.MODULE, entry_id)
        if row is None:
            return {"ok": False, "entry_id": entry_id, "reason": "entry_missing",
                    "message": f"杀青记录 {entry_id} 不存在"}
        batch_no = self._batch_no_for(row)
        if not batch_no:
            return {"ok": False, "entry_id": entry_id, "reason": "batch_missing",
                    "missing": [{"module": "fixing", "entry_id": entry_id,
                                 "field": "批次号", "reason": "missing"}],
                    "message": f"杀青记录 {entry_id} 缺少批次号，无法定位上游萎凋和采摘来源"}
        try:
            read = weighing.read_weighing(
                batch_no, self._selected_withering(row, withering_entry_id))
        except weighing.SourceError as exc:
            return self._source_failure(entry_id, batch_no, exc)
        loss_rate = store.parse_weight(row.get("失重率", "0"))
        return {
            "ok": True,
            "entry_id": entry_id,
            "batch_no": batch_no,
            "message": f"已读取批次 {batch_no} 的采摘与萎凋来源，投入重量 {read.input_weight}kg",
            "preview": {
                "batch_no": batch_no,
                "input_weight": read.input_weight,
                "loss_rate": loss_rate,
                "output_weight": self.calc_weight_after_fixing(read.input_weight, loss_rate),
                "weighing_version": read.weighing_version,
                "sources": read.sources(),
                "credential": read.credential(),
            },
            "withering_entry_id": read.withering_id,
        }

    def record_fixing(self, entry_id: int, request_id: str = "",
                      withering_entry_id: int | None = None) -> dict[str, Any]:
        """办理一次杀青：一致读取上游称重 → 写入 → 下游读取。

        返回结构统一为 ``{ok, message, entry?, credential?, sources?, missing?,
        candidates?, reason?}``，路由层不需要再猜业务原因。
        同一个 ``request_id`` 或已确认的杀青记录不会写入第二次；下游节点读取失败
        只影响本次调用的返回，已经写入的称重凭据与提交事实保持原样。
        """
        # 1) 幂等：同一个办理请求直接复用上次写入的数据与来源。
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached:
                return {
                    "ok": True,
                    "deduplicated": True,
                    "message": f"幂等: {cached.get('message', '已执行')}",
                    "entry": cached.get("entry"),
                    "credential": cached.get("credential"),
                    "sources": cached.get("sources"),
                    "downstream": cached.get("downstream", []),
                }

        row = store.find(self.MODULE, entry_id)
        if row is None:
            return {"ok": False, "reason": "entry_missing",
                    "message": f"杀青记录 {entry_id} 不存在或已归档"}

        credential = row.get(self.CREDENTIAL_FIELD)
        if row.get("status") == "已确认":
            if not isinstance(credential, dict) or not credential:
                # 历史已确认记录（没有称重凭据）：沿用原来的动作口径，不改写任何字段。
                entry, message = super().run_action(entry_id, self.OPERATION_TERM)
                return {"ok": entry is not None, "deduplicated": True,
                        "message": message, "entry": entry}
            # 已确认的记录属于已发布事实：按原数据回放，不再改写来源或重量。
            return {
                "ok": True,
                "deduplicated": True,
                "message": f"杀青记录 {entry_id} 已确认，不重复写入",
                "entry": row,
                "credential": credential,
                "sources": credential.get("sources"),
                "downstream": self._read_downstream(
                    str(credential.get("batch_no") or row.get("批次号") or ""), entry_id),
            }

        if store.is_frozen(self.MODULE, entry_id):
            reason = store.get_frozen_reason(self.MODULE, entry_id)
            return {"ok": False, "reason": "frozen",
                    "message": f"杀青记录 {entry_id} 已被冻结（原因：{reason}），不允许记录"}

        batch_no = self._batch_no_for(row)
        if not batch_no:
            return {"ok": False, "reason": "batch_missing",
                    "missing": [{"module": "fixing", "entry_id": entry_id,
                                 "field": "批次号", "reason": "missing"}],
                    "message": f"杀青记录 {entry_id} 缺少批次号，无法定位上游萎凋和采摘来源"}

        # 2) 一致读取该批前序的萎凋记录和采摘量；读不全不发布。
        try:
            read = weighing.read_weighing(
                batch_no, self._selected_withering(row, withering_entry_id))
        except weighing.SourceError as exc:
            return self._source_failure(entry_id, batch_no, exc)

        # 3) 写入本次凭据与称重口径（失重率算法与舍入保持不变）。
        saved = dict(row)
        loss_rate = store.parse_weight(row.get("失重率", "0"))
        credential = read.credential()
        row["批次号"] = batch_no
        row["上游工序"] = "withering"
        row["上游记录ID"] = read.withering_id
        row["上游重量"] = read.input_weight
        row["鲜叶重量"] = str(read.picking_weight)
        row[self.CREDENTIAL_FIELD] = credential
        row["称重版本"] = credential["weighing_version"]
        row["称重来源"] = credential["sources"]

        # 状态机、冻结检查和事件日志沿用统一动作实现（直接走基类，避免再次进入一致读取）。
        confirmed, message = super().run_action(entry_id, self.OPERATION_TERM)
        if confirmed is None:
            # run_action 拒绝时回滚本次来源写入，避免留下半截凭据。
            row.clear()
            row.update(saved)
            return {"ok": False, "reason": "action_rejected", "message": message}

        downstream = self._read_downstream(batch_no, entry_id)

        # 4) 下游读取完成后再登记幂等缓存；写入事实已经持久化。
        if request_id:
            store.record_idempotent(request_id, {
                "entry": dict(confirmed),
                "message": message,
                "credential": credential,
                "sources": credential["sources"],
                "downstream": downstream,
            })
        return {
            "ok": True,
            "message": (
                f"{message}，本次投入重量 {read.input_weight}kg，"
                f"称重版本 {credential['weighing_version']}"
            ),
            "entry": confirmed,
            "credential": credential,
            "sources": credential["sources"],
            "downstream": downstream,
        }

    def verify_weighing_source(self, entry_id: int) -> dict[str, Any]:
        """回查杀青记录保存的称重来源与当前上游是否还能互相复核。

        除了按凭据里的来源引用重算版本，还把杀青记录自身的称重口径（上游记录、
        投入重量）和上游萎凋回查结果放在一起核对，确认"这次输入"没被换掉。
        """
        row = store.find(self.MODULE, entry_id)
        if row is None:
            return {"ok": False, "reason": "entry_missing",
                    "message": f"杀青记录 {entry_id} 不存在或已归档"}
        stored = row.get(self.CREDENTIAL_FIELD)
        if not isinstance(stored, dict) or not stored:
            return {"ok": False, "reason": "credential_missing",
                    "message": f"杀青记录 {entry_id} 没有可回查的称重凭据",
                    "upstream": self.get_upstream_withering(entry_id)}
        result = weighing.verify_credential(stored)
        upstream = self.get_upstream_withering(entry_id)
        stored_withering = (stored.get("sources") or {}).get("withering", {}) or {}
        stored_picking = (stored.get("sources") or {}).get("picking", {}) or {}
        checks = {
            "upstream_module": row.get("上游工序") == stored_withering.get("module"),
            "upstream_entry": row.get("上游记录ID") == stored_withering.get("entry_id"),
            "input_weight": row.get("上游重量") == stored.get("input_weight"),
            "picking_weight": (
                store.parse_weight(row.get("鲜叶重量", 0))
                == stored_picking.get("weight")
            ),
            "upstream_readable": upstream is not None,
            "upstream_entry_matches": (
                upstream is not None and int(upstream.get("id", -1))
                == int(stored_withering.get("entry_id", -2))
            ),
        }
        result["checks"] = checks
        result["consistent"] = all(checks.values())
        result["upstream"] = {
            "entry_id": (upstream or {}).get("id"),
            "失水率": (upstream or {}).get("失水率"),
            "目前登记的投入重量": row.get("上游重量"),
        }
        return {"ok": True, "message": "称重来源回查完成", **result}

    # ── 内部辅助 ──

    def _read_downstream(self, batch_no: str, entry_id: int) -> list[dict[str, Any]]:
        """读取批次中杀青之后的下游节点（供办理结果返回）。

        这里刻意做成独立方法：下游节点读取故障不能改变已经落库的杀青事实，
        也不应影响其它工序的读取与处理；读不到的节点以 ``readable=False`` 标出，
        其余节点照常返回。
        """
        downstream = []
        try:
            nodes = store.get_batch_lineage_nodes(batch_no)
        except Exception as exc:  # 下游血缘读取失败：本次办理照常完成
            return [{"module": "*", "entry_id": 0, "readable": False,
                     "error": str(exc)}]
        seen_fixing = False
        for node in nodes:
            if node["module"] == "fixing" and int(node["entry_id"]) == entry_id:
                seen_fixing = True
                continue
            if not seen_fixing:
                continue
            try:
                row = store.find(node["module"], int(node["entry_id"]))
            except Exception as exc:
                downstream.append({
                    "module": node["module"], "entry_id": node["entry_id"],
                    "readable": False, "error": str(exc),
                })
                continue
            downstream.append({
                "module": node["module"],
                "entry_id": node["entry_id"],
                "status": (row or {}).get("status", ""),
                "readable": row is not None,
            })
        return downstream

    def _source_failure(self, entry_id: int, batch_no: str,
                        exc: weighing.SourceError) -> dict[str, Any]:
        return {
            "ok": False,
            "entry_id": entry_id,
            "batch_no": batch_no,
            "reason": exc.reason,
            "published": False,
            "message": exc.message,
            "missing": exc.missing,
            "candidates": exc.candidates,
        }
