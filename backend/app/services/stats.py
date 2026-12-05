"""运行统计领域服务：统计快照与日报更正发布。

日报（统计快照）发布后不允许直接改写；复核导致异常批数变化时，按差额发起
「日报更正」：
- 更正单列出所采用的复核结果，发布后原日报与旧总数原样保留、仍可查询；
- 同一异常在同一日报期间只影响一次计数（差额回执唯一）；
- 跨天复核按异常的发生时段指向原统计期间；
- 尚未办结的异常不能扣数；
- 更正号唯一且可重放，发布中断后凭原编号即可确认已结项是否进入更正。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.anomaly_detect import AnomalyDetectService
from app.services.base import BaseModuleService
from app.store import store

DRAFT = "待发布"
PUBLISHED = "已发布"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class StatsService(BaseModuleService):
    MODULE = "stats"
    ENTITY = "统计快照"
    OPERATION_TERM = "生成快照"
    ACTION_HOLD = None
    LIST_FIELDS = ["统计时段", "接收读数", "异常批数", "投递成功率", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["统计时段", "接收读数", "异常批数"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"生成快照": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def __init__(self) -> None:
        self.anomalies = AnomalyDetectService()

    # ---- 查询 ----------------------------------------------------------

    def get_correction(self, code: str) -> dict[str, Any] | None:
        return store.correction_by_code(code.strip())

    def list_corrections(
        self, stat_id: int | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        return store.list_corrections(stat_id=stat_id, status=status)

    def correction_candidates(self, stat_id: int) -> dict[str, Any]:
        """某份已发布日报当前仍可更正的已结异常清单（差额候选）。"""
        stat = store.find(self.MODULE, stat_id)
        if stat is None:
            return {"ok": False, "message": f"统计快照 {stat_id} 不存在或已归档",
                    "items": []}
        items = self.anomalies.correction_backlog(period=stat.get("统计时段"))
        items = [item for item in items if item["origin_stat_id"] == stat_id]
        return {"ok": True, "stat_id": stat_id, "period": stat.get("统计时段"),
                "count": len(items), "items": items}

    # ---- 申请（生成/续用更正号）---------------------------------------

    def apply_correction(
        self,
        anomaly_ids: list[int],
        *,
        code: str | None = None,
        resume: bool = False,
        operator: str | None = None,
        remark: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        ids = [int(value) for value in anomaly_ids] if anomaly_ids else []
        if not ids:
            return None, "至少选择一项已办结异常才能申请更正"
        if len(set(ids)) != len(ids):
            return None, "更正申请中存在重复的异常编号"

        with store.edit(self.MODULE):
            existing = store.correction_by_code(code.strip()) if code else None
            if code and resume and existing is None:
                return None, f"日报更正号 {code} 不存在，无法凭原编号恢复"
            if existing and existing["status"] == PUBLISHED:
                return existing, "日报更正已发布，不能改写；可凭该编号查询采信结果"

            target_stat: dict[str, Any] | None = None
            items: list[dict[str, Any]] = []
            for anomaly_id in ids:
                entry = store.find(self.anomalies.MODULE, anomaly_id)
                if entry is None:
                    return None, f"异常事件 {anomaly_id} 不存在或已归档"
                if not self.anomalies.is_closed(entry):
                    return None, (
                        f"异常事件 {anomaly_id} 尚未办结（{entry.get('status')}），不能扣数"
                    )
                origin = self.anomalies.originating_stat(entry)
                if origin is None:
                    return None, (
                        f"异常事件 {anomaly_id} 的发生时段 {entry.get('发生时段')} "
                        "没有已发布日报，无法指向原统计期间"
                    )
                if store.receipt_for(anomaly_id, origin["id"]) is not None:
                    return None, (
                        f"异常事件 {anomaly_id} 在该日报期间已被更正采信，"
                        "同一异常同一期间只影响一次计数"
                    )
                # 已在待发布更正中的异常不得重复进入另一张更正单，
                # 避免发布中断期间出现互相竞争的草稿。
                busy = next(
                    (
                        draft["code"]
                        for draft in store.list_corrections(
                            stat_id=origin["id"], status=DRAFT
                        )
                        if any(
                            item["anomaly_id"] == anomaly_id for item in draft["items"]
                        )
                    ),
                    None,
                )
                if busy and busy != (existing["code"] if existing else None):
                    return None, (
                        f"异常事件 {anomaly_id} 已进入待发布更正 {busy}，"
                        "请凭该编号发布或改单后再申请"
                    )
                if target_stat is None:
                    target_stat = origin
                elif origin["id"] != target_stat["id"]:
                    return None, "一份更正只能指向同一份日报（同一统计期间）"
                items.append({
                    "anomaly_id": anomaly_id,
                    "batch_no": entry.get("批次编号"),
                    "review_result": self.anomalies.review_result_of(entry),
                })

            before = _to_int(target_stat.get("异常批数"))
            if before is None:
                return None, (
                    f"日报 {target_stat['id']} 的异常批数「{target_stat.get('异常批数')}」"
                    "不是整数，无法计算差额"
                )
            delta = len(items)
            if existing is not None and existing["stat_id"] != target_stat["id"]:
                return None, "日报更正号已绑定其他日报，不能改指其他统计期间"

            now = _now()
            if existing is None:
                correction_id = store.next_correction_id()
                new_code = code.strip() if code else f"RC-{correction_id:04d}"
                row = {
                    "id": correction_id,
                    "code": new_code,
                    "stat_id": target_stat["id"],
                    "period": target_stat.get("统计时段"),
                    "delta": delta,
                    "before_count": before,
                    "after_count": before - delta,
                    "operator": operator,
                    "remark": remark,
                    "status": DRAFT,
                    "created_at": now,
                    "published_at": None,
                }
            else:
                row = dict(existing)
                row.update({
                    "delta": delta,
                    "before_count": before,
                    "after_count": before - delta,
                    "operator": operator or existing.get("operator"),
                    "remark": remark or existing.get("remark"),
                    "status": DRAFT,
                    "published_at": None,
                })
            # 草稿阶段只落更正单与采用项，回执在发布成功时才生效。
            store.stage_correction(row, items, receipts=[])
            row["items"] = items
            return row, f"日报更正 {row['code']} 已登记，差额 {delta} 项，待发布"

    # ---- 发布 ----------------------------------------------------------

    def publish_correction(
        self, code: str
    ) -> tuple[dict[str, Any] | None, str]:
        code = code.strip()
        with store.edit(self.MODULE):
            correction = store.correction_by_code(code)
            if correction is None:
                return None, f"日报更正号 {code} 不存在"
            if correction["status"] == PUBLISHED:
                # 发布中断后的重放：原编号原样返回已采信结果。
                return correction, f"日报更正 {code} 已发布，本次为重放查询"

            stat = store.find(self.MODULE, correction["stat_id"])
            if stat is None:
                return None, f"原日报 {correction['stat_id']} 不存在或已归档"
            if stat.get("status") != "已确认":
                return None, f"原日报 {correction['stat_id']} 未处于已发布状态，不能更正"

            # 发布前重新核验：采用最新复核结果，并挡住期间新出现的重复采信。
            items: list[dict[str, Any]] = []
            for saved in correction["items"]:
                anomaly_id = saved["anomaly_id"]
                entry = store.find(self.anomalies.MODULE, anomaly_id)
                if entry is None:
                    return None, f"异常事件 {anomaly_id} 不存在或已归档"
                if not self.anomalies.is_closed(entry):
                    return None, (
                        f"异常事件 {anomaly_id} 尚未办结（{entry.get('status')}），不能扣数"
                    )
                if entry.get("发生时段") != correction["period"]:
                    return None, (
                        f"异常事件 {anomaly_id} 的发生时段与原统计期间 "
                        f"{correction['period']} 不一致"
                    )
                if store.receipt_for(anomaly_id, stat["id"]) is not None:
                    return None, (
                        f"异常事件 {anomaly_id} 已被其他更正采信，"
                        "同一异常同一期间只影响一次计数"
                    )
                items.append({
                    "anomaly_id": anomaly_id,
                    "batch_no": entry.get("批次编号"),
                    "review_result": self.anomalies.review_result_of(entry),
                })

            before = _to_int(stat.get("异常批数"))
            if before is None:
                return None, (
                    f"日报 {stat['id']} 的异常批数「{stat.get('异常批数')}」"
                    "不是整数，无法计算差额"
                )
            delta = len(items)
            after = before - delta
            if after < 0:
                return None, (
                    f"更正差额 {delta} 大于当前异常批数 {before}，更正后不能为负数"
                )

            published_at = _now()
            row = dict(correction)
            row.update({
                "delta": delta,
                "before_count": before,
                "after_count": after,
                "status": PUBLISHED,
                "published_at": published_at,
            })
            receipts = [
                {
                    "anomaly_id": item["anomaly_id"],
                    "batch_no": item["batch_no"],
                    "review_result": item["review_result"],
                }
                for item in items
            ]
            store.stage_correction(row, items, receipts)
            # 快照账面与异常办结保持一致：原日报记录仍在，仅更新计数与版本备注。
            stat["异常批数"] = after
            stat["备注说明"] = self._append_correction_note(
                stat.get("备注说明"), code, delta
            )
            row["items"] = items
            return row, (
                f"日报更正 {code} 已发布：异常批数 {before} -> {after}，"
                f"差额 -{delta}"
            )

    @staticmethod
    def _append_correction_note(note: Any, code: str, delta: int) -> str:
        prefix = f"已按{code}更正差额-{delta}"
        text = str(note or "").strip()
        if not text:
            return prefix
        if prefix in text:
            return text
        return f"{text}；{prefix}"
