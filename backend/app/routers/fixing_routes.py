"""杀青上游称重路由：预览、办理与来源回查。

办理和预览都走 :mod:`app.services.weighing` 的一致读取；缺少萎凋选择时返回
``missing`` / ``candidates``，操作员补选 ``withering_entry_id`` 后可以重试。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.services import service_for
from app.services.fixing import FixingService
from app.services.weighing import MissingWitheringSelection, SourceError

router = APIRouter(prefix="/api/fixing", tags=["杀青上游称重"])


def _fixing() -> FixingService:
    service = service_for("fixing")
    assert isinstance(service, FixingService)
    return service


@router.post("/{entry_id}/preview-weighing")
def preview_weighing(
    entry_id: int,
    withering_entry_id: int | None = Query(default=None),
) -> dict[str, Any]:
    """预览本次杀青采用的采摘量、萎凋失水率与投入重量。"""
    return _fixing().preview_weighing(entry_id, withering_entry_id)


@router.post("/{entry_id}/record")
def record_fixing(
    entry_id: int,
    request_id: str = Query(default=""),
    withering_entry_id: int | None = Query(default=None),
) -> dict[str, Any]:
    """办理一次杀青：一致读取上游称重、写入、再读取下游节点。"""
    return _fixing().record_fixing(entry_id, request_id, withering_entry_id)


@router.get("/{entry_id}/weighing-source")
def weighing_source(entry_id: int) -> dict[str, Any]:
    """按记录里保存的称重凭据回查本次采摘与萎凋来源。"""
    return _fixing().verify_weighing_source(entry_id)
