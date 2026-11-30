"""借展交接领域服务。

借展交接单从展览排期的展项导出，固化导出时点的作品与展馆快照，
列清借出编号、展馆和签收权限，供库房核验后办理实际签收。

业务约束：
- 交接文件只能为其列明的作品和展馆办理实际签收；展项后续更正作品后，
  旧单（即使已验收）与当前展项不一致，不能再签出原作品，须退回并等待新单。
- 已取消且未在库房受理（验收）的交接单不能用于签出原作品。
- 已经完成的借出仍可凭原文件核对归还，归还不受展项后续版本影响，
  收回动作必须落到相应原借出。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class LoanHandoverService(BaseModuleService):
    MODULE = "loan_handover"
    ENTITY = "借展交接单"
    OPERATION_TERM = "实际签收"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "借出编号", "展览名称", "展馆", "作品名称", "签收权限",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["借出编号", "展览名称", "展馆", "作品名称", "签收权限"]
    STATUS_ORDER = ["待验收", "已验收", "已签出", "已归还", "已取消"]
    ACTION_RULES = {
        "库房验收": "已验收",
        "实际签收": "已签出",
        "核对归还": "已归还",
        "取消交接": "已取消",
    }
    DEFAULT_SIGN_AUTHORITY = "库房签收专员核单签收，司机扫码出门"

    # ------------------------------ 登记与导出 ------------------------------

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 交接单必须挂在具体展项下，并以展项快照为准
        exhibition_id = values.get("exhibition_id")
        if exhibition_id is None or str(exhibition_id).strip() == "":
            return None, ["借展交接单须从展项导出，缺少 exhibition_id"]
        exhibition = store.find("exhibition", self._as_int(exhibition_id))
        if exhibition is None:
            return None, [f"关联展项ID {exhibition_id} 不存在，无法导出借展交接单"]
        entry = self._build_entry(exhibition, values or {})
        store.rows(self.MODULE).append(entry)
        return entry, []

    def export_for_exhibition(self, exhibition_id: int) -> tuple[dict[str, Any] | None, str]:
        """从展项导出借展交接单，固化当前展项的作品、展馆与版本快照。"""
        with store.edit(self.MODULE):
            exhibition = store.find("exhibition", exhibition_id)
            if exhibition is None:
                return None, f"展项 {exhibition_id} 不存在，无法导出借展交接单"
            if exhibition.get("status") == "已撤回":
                return None, f"展项 {exhibition.get('展览名称', '')} 已撤回，不能导出借展交接单"
            if not exhibition.get("artifact_id"):
                return None, f"展项 {exhibition.get('展览名称', '')} 未关联参展作品，无法导出借展交接单"
            entry = self._build_entry(exhibition, {})
            rows = store.rows(self.MODULE)
            rows.append(entry)
        return entry, f"借展交接单 {entry['借出编号']} 已从展项 {exhibition.get('展览名称', '')} 导出"

    def _build_entry(self, exhibition: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
        rows = store.rows(self.MODULE)
        next_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        artifact = store.find("artifact", exhibition.get("artifact_id"))
        entry: dict[str, Any] = {
            "id": next_id,
            "status": "待验收",
            "pending": True,
            "abnormal": False,
            "借出编号": overrides.get("借出编号") or f"LOAN-{next_id:04d}",
            "登记编号": f"HAND-{next_id:04d}",
            "展览名称": exhibition.get("展览名称", ""),
            "展馆": exhibition.get("展出场馆", ""),
            "作品名称": exhibition.get("参展作品", ""),
            "签收权限": overrides.get("签收权限") or self.DEFAULT_SIGN_AUTHORITY,
            "负责人": overrides.get("负责人") or exhibition.get("负责人", ""),
            "生效版本": exhibition.get("生效版本", "v1.0"),
            "备注说明": overrides.get("备注说明") or "",
            # 导出时点的快照引用：签收只能核对该快照对应的作品与展馆
            "exhibition_id": exhibition.get("id"),
            "artifact_id": exhibition.get("artifact_id"),
            "artifact_登记编号": (artifact or {}).get("登记编号", ""),
            "exhibition_version": exhibition.get("生效版本", "v1.0"),
            "warehouse_accepted": False,
            "actual_handover": None,
            "actual_return": None,
        }
        return entry

    # ------------------------------ 动作流转 ------------------------------

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action, values or {})
        # 实际签收/核对归还需要把原借出的交接结果回写到作品收录，使用独立事务
        if result[0] is not None and action in ("实际签收", "核对归还"):
            self._sync_artifact_loan(result[0], action)
        return result

    def _run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "库房验收":
            if entry["status"] != "待验收":
                return None, f"交接单 {entry['借出编号']} 当前状态为 {entry['status']}，仅待验收单可由库房登记受理"
            entry["status"] = "已验收"
            entry["warehouse_accepted"] = True
            entry["pending"] = False
            return entry, f"库房已登记收到交接单 {entry['借出编号']}，可凭单办理签收"

        if action == "取消交接":
            if entry["status"] in ("已签出", "已归还"):
                return None, f"交接单 {entry['借出编号']} 已办理实际借出，不能取消"
            if entry["status"] == "已取消":
                return None, f"交接单 {entry['借出编号']} 已是取消状态"
            entry["status"] = "已取消"
            entry["pending"] = False
            entry["abnormal"] = True
            return entry, f"交接单 {entry['借出编号']} 已取消"

        if action == "实际签收":
            return self._sign_out(entry)

        if action == "核对归还":
            return self._return_loan(entry)

        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _sign_out(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        loan_no = entry["借出编号"]
        # 交接文件只能为其列明的作品和展馆办理实际签收
        if entry["status"] == "已取消":
            return None, f"交接单 {loan_no} 已取消，不能用于签出作品"
        if not entry.get("warehouse_accepted"):
            return None, f"交接单 {loan_no} 未在库房登记验收，不能办理实际签收"
        if entry["status"] != "已验收":
            return None, f"交接单 {loan_no} 当前状态为 {entry['status']}，无法办理实际签收"

        exhibition = store.find("exhibition", entry.get("exhibition_id"))
        if exhibition is None:
            return None, f"交接单 {loan_no} 关联展项已不存在，无法核对签收"
        # 展项已更正作品或版本：已验收的旧单也不能签出原作品，须退回等待新单
        if exhibition.get("artifact_id") != entry.get("artifact_id"):
            return None, (
                f"展项已更正参展作品，交接单 {loan_no} 列明的 {entry.get('作品名称', '')} "
                f"与当前作品 {exhibition.get('参展作品', '')} 不一致，须退回原单并等待新交接单"
            )
        if exhibition.get("生效版本") != entry.get("exhibition_version"):
            return None, (
                f"展项版本已由 {entry.get('exhibition_version')} 变更为 {exhibition.get('生效版本')}，"
                f"交接单 {loan_no} 失效，须退回并等待新交接单"
            )
        if exhibition.get("展出场馆") != entry.get("展馆"):
            return None, (
                f"交接单 {loan_no} 列明展馆 {entry.get('展馆', '')} 与展项当前展馆 "
                f"{exhibition.get('展出场馆', '')} 不一致，不能办理签收"
            )

        artifact = store.find("artifact", entry.get("artifact_id"))
        if artifact is None:
            return None, f"交接单 {loan_no} 列明作品已不存在，无法签收"
        if artifact.get("active_loan_id"):
            return None, (
                f"作品 {artifact.get('作品名称', '')} 已有未归还借出 "
                f"{artifact.get('active_loan_no', '')}，不能重复签出"
            )

        entry["status"] = "已签出"
        entry["pending"] = False
        entry["actual_handover"] = {
            "借出编号": loan_no,
            "artifact_id": artifact["id"],
            "展馆": entry["展馆"],
        }
        return entry, f"已按交接单 {loan_no} 签出 {artifact.get('作品名称', '')}，司机可扫码出门"

    def _return_loan(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        loan_no = entry["借出编号"]
        # 已完成的借出凭原文件核对归还，不受展项后续版本影响
        if entry["status"] != "已签出":
            return None, f"交接单 {loan_no} 当前状态为 {entry['status']}，仅已签出借出可核对归还"
        if not entry.get("actual_handover"):
            return None, f"交接单 {loan_no} 没有实际签收记录，无法办理归还"
        entry["status"] = "已归还"
        entry["pending"] = False
        entry["actual_return"] = {
            "借出编号": loan_no,
            "artifact_id": entry["actual_handover"].get("artifact_id"),
        }
        return entry, f"已按原借出编号 {loan_no} 核对归还 {entry.get('作品名称', '')}"

    def _sync_artifact_loan(self, entry: dict[str, Any], action: str) -> None:
        """把交接/归还结果回写到作品收录，收回动作落到相应原借出。"""
        artifact_id = entry.get("artifact_id")
        if not artifact_id:
            return
        with store.edit("artifact"):
            artifact = store.find("artifact", artifact_id)
            if artifact is None:
                return
            history = list(artifact.get("loan_history") or [])
            if action == "实际签收":
                artifact["active_loan_id"] = entry["id"]
                artifact["active_loan_no"] = entry["借出编号"]
                history.append({
                    "借出编号": entry["借出编号"],
                    "交接单id": entry["id"],
                    "展馆": entry.get("展馆", ""),
                    "状态": "已签出",
                })
            else:
                # 仅当当前活跃借出正是本单时才收回，确保收回落到相应原借出
                if artifact.get("active_loan_id") == entry["id"]:
                    artifact["active_loan_id"] = None
                    artifact["active_loan_no"] = None
                matched = False
                for record in reversed(history):
                    if record.get("交接单id") == entry["id"]:
                        record["状态"] = "已归还"
                        matched = True
                        break
                if not matched:
                    history.append({
                        "借出编号": entry["借出编号"],
                        "交接单id": entry["id"],
                        "展馆": entry.get("展馆", ""),
                        "状态": "已归还",
                    })
            artifact["loan_history"] = history

    # ------------------------------ 统计 ------------------------------

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["warehouse_accepted"] = sum(1 for r in rows if r.get("warehouse_accepted"))
        base["on_loan"] = sum(1 for r in rows if r.get("status") == "已签出")
        base["returned"] = sum(1 for r in rows if r.get("status") == "已归还")
        return base

    @staticmethod
    def _as_int(value: Any) -> int:
        return int(value) if not isinstance(value, int) else value
