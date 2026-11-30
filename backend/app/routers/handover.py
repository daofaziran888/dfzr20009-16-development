"""借展交接专用路由：从展览排期的展项导出借展交接单。

通用的列表/导出/动作接口仍由 resource 路由按 loan_handover 模块分派，
这里只提供「从展项导出」的领域入口。
"""
from __future__ import annotations

from fastapi import APIRouter

from app.schemas import ActionResult
from app.services.loan_handover import LoanHandoverService

router = APIRouter(prefix="/api/exhibition", tags=["借展交接"])


@router.post("/{exhibition_id}/loan-handover/export", response_model=ActionResult)
def export_loan_handover(exhibition_id: int) -> ActionResult:
    """从指定展项导出借展交接单，固化作品、展馆与签收权限快照。"""
    service = LoanHandoverService()
    entry, message = service.export_for_exhibition(exhibition_id)
    return ActionResult(ok=entry is not None, message=message, entry=entry)
