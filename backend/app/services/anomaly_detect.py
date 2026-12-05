"""异常检测领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

复核办结后的异常通过日报更正差额回执记录采信情况：
- 已确认/已撤回均视为办结，未办结的异常不能进入更正扣数；
- 每条异常在其原统计期间最多被一次日报更正采信；
- 未被采信的已结异常保留在「仍可更正清单」中，供接班人继续申请。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 办结状态 -> 对外展示的复核结果。撤回即复核为误报。
REVIEW_RESULT = {"已确认": "异常确认", "已撤回": "误报"}
DONE_STATUSES = tuple(REVIEW_RESULT)


class AnomalyDetectService(BaseModuleService):
    MODULE = "anomaly_detect"
    ENTITY = "异常事件"
    OPERATION_TERM = "标记异常"
    ACTION_HOLD = None
    LIST_FIELDS = ["批次编号", "异常类型", "偏离阈值", "发生时段", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["批次编号", "异常类型", "偏离阈值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"标记异常": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def review_result_of(self, entry: dict[str, Any]) -> str | None:
        return REVIEW_RESULT.get(entry.get("status"))

    def is_closed(self, entry: dict[str, Any]) -> bool:
        return entry.get("status") in DONE_STATUSES

    def originating_stat(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """跨天复核也要指向原统计期间：按发生时段找已发布日报。"""
        period = entry.get("发生时段")
        for row in store.rows("stats"):
            if row.get("统计时段") == period and row.get("status") == "已确认":
                return row
        return None

    def adoption_view(self, anomaly_id: int) -> dict[str, Any] | None:
        """给出单条异常的采信回执，标明本次结案被哪次日报更正采信。"""
        entry = self.get_entry(anomaly_id)
        if entry is None:
            return None
        receipts = store.receipts_for_anomaly(anomaly_id)
        stat = self.originating_stat(entry)
        return {
            "anomaly": entry,
            "closed": self.is_closed(entry),
            "review_result": self.review_result_of(entry),
            "origin_stat_id": stat["id"] if stat else None,
            "receipts": receipts,
            "adopted": bool(receipts),
            "correctable": self._correctable(entry, stat),
        }

    def _correctable(
        self, entry: dict[str, Any], stat: dict[str, Any] | None = None
    ) -> bool:
        if not self.is_closed(entry):
            return False
        stat = stat if stat is not None else self.originating_stat(entry)
        if stat is None:
            return False
        return store.receipt_for(entry["id"], stat["id"]) is None

    def correction_backlog(self, period: str | None = None) -> list[dict[str, Any]]:
        """仍可更正清单：已办结、原日报已发布、尚未被任何更正采信的异常。"""
        backlog: list[dict[str, Any]] = []
        for entry in store.rows(self.MODULE):
            if period is not None and entry.get("发生时段") != period:
                continue
            stat = self.originating_stat(entry)
            if not self._correctable(entry, stat):
                continue
            backlog.append({
                "anomaly_id": entry["id"],
                "批次编号": entry.get("批次编号"),
                "发生时段": entry.get("发生时段"),
                "status": entry.get("status"),
                "review_result": self.review_result_of(entry),
                "origin_stat_id": stat["id"],
            })
        return backlog
