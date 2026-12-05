"""日报更正发布契约：差额申请、发布、回执与中断恢复。

每个用例使用独立 sqlite 文件，避免与示例库和其他用例互相污染。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.services import service_for
from app.seed import SEED_ROWS
from app.store import store


class CorrectionTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "WORKBENCH_DB": str(Path(self.temp) / "workbench.sqlite3"),
            "DISPATCH_DB": str(Path(self.temp) / "dispatch.sqlite3"),
        }))
        # store 是模块级单例，切换到本用例的临时库并重建表结构。
        store.path = Path(os.environ["WORKBENCH_DB"])
        store.path.parent.mkdir(parents=True, exist_ok=True)
        store._pending_corrections = []
        self._reinit_store()
        self.stats = service_for("stats")
        self.anom = service_for("anomaly_detect")

    @staticmethod
    def _reinit_store():
        with sqlite3.connect(store.path) as db:
            store.create_schema(db)
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def publish_daily(self, period: str, anomaly_count: int, code: str | None = None):
        values = {"统计时段": period, "接收读数": "100", "异常批数": anomaly_count}
        if code:
            values["登记编号"] = code
        entry, missing = self.stats.create_entry(values)
        self.assertEqual(missing, [])
        entry, message = self.stats.run_action(entry["id"], "生成快照")
        self.assertEqual(entry["status"], "已确认")
        return entry

    def add_anomaly(self, batch_no: str, period: str):
        entry, missing = self.anom.create_entry({
            "批次编号": batch_no,
            "异常类型": "位移超限",
            "偏离阈值": "3mm",
            "发生时段": period,
        })
        self.assertEqual(missing, [])
        return entry

    def close_anomaly(self, anomaly_id: int, false_alarm: bool):
        action = "撤回记录" if false_alarm else "标记异常"
        entry, message = self.anom.run_action(anomaly_id, action)
        self.assertEqual(entry["status"], "已撤回" if false_alarm else "已确认")
        return entry


class DailyCorrectionTests(CorrectionTestBase):
    def setUp(self):
        super().setUp()
        # 日报 D9：异常批数 4，对应四条 D9 期间异常。
        self.d9 = self.publish_daily("D9", 4, code="D9")
        self.anomalies = [
            self.add_anomaly(f"B-{idx}", "D9") for idx in range(1, 5)
        ]
        self.ids = [row["id"] for row in self.anomalies]

    def test_open_anomaly_cannot_be_deducted(self):
        entry, message = self.stats.apply_correction(self.ids[:2])
        self.assertIsNone(entry)
        self.assertIn("尚未办结", message)
        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 4)

    def test_d9_review_delta_correction_and_immutable_snapshot(self):
        # 复核员把第一项改成误报；另一复核员同时刻办结另外一件。
        self.close_anomaly(self.ids[0], false_alarm=True)
        self.close_anomaly(self.ids[1], false_alarm=False)
        self.close_anomaly(self.ids[2], false_alarm=False)

        backlog = self.anom.correction_backlog(period="D9")
        self.assertEqual(sorted(item["anomaly_id"] for item in backlog), self.ids[:3])

        # 值守人员按差额申请更正，无须手工改写异常批数。
        correction, message = self.stats.apply_correction(
            self.ids[:2], operator="值守甲"
        )
        self.assertIsNotNone(correction)
        self.assertEqual(correction["status"], "待发布")
        self.assertEqual(correction["delta"], 2)
        self.assertEqual(correction["before_count"], 4)
        self.assertEqual(correction["after_count"], 2)
        self.assertEqual(correction["stat_id"], self.d9["id"])
        self.assertEqual(correction["period"], "D9")
        # 更正号列出所采用的复核结果。
        results = {item["anomaly_id"]: item["review_result"]
                   for item in correction["items"]}
        self.assertEqual(results[self.ids[0]], "误报")
        self.assertEqual(results[self.ids[1]], "异常确认")
        code = correction["code"]

        # 草稿阶段不产生回执，原日报账面保持 4。
        self.assertEqual(store.receipt_for(self.ids[0], self.d9["id"]), None)
        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 4)

        published, message = self.stats.publish_correction(code)
        self.assertEqual(published["status"], "已发布")
        self.assertIn("4 -> 2", message)

        # 发布后原 D9 仍可查询，记录未被删除，只是计数与备注更新。
        d9_after = self.stats.get_entry(self.d9["id"])
        self.assertEqual(d9_after["登记编号"], "D9")
        self.assertEqual(d9_after["status"], "已确认")
        self.assertEqual(d9_after["异常批数"], 2)
        self.assertIn(code, d9_after["备注说明"])

        # 差额回执标出本次结案被哪次日报采信。
        for anomaly_id in self.ids[:2]:
            receipt = store.receipt_for(anomaly_id, self.d9["id"])
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt["correction_id"], published["id"])
            self.assertEqual(receipt["period"], "D9")

        # 未被纳入本轮的第三件仍在接班人清单里，仍可更正。
        backlog = self.anom.correction_backlog(period="D9")
        self.assertEqual([item["anomaly_id"] for item in backlog], [self.ids[2]])
        view = self.anom.adoption_view(self.ids[2])
        self.assertTrue(view["correctable"])
        self.assertFalse(view["adopted"])

        # 第四件尚未办结，不在可更正清单。
        view4 = self.anom.adoption_view(self.ids[3])
        self.assertFalse(view4["correctable"])

    def test_same_anomaly_counts_once_per_period(self):
        self.close_anomaly(self.ids[0], false_alarm=True)
        first, _ = self.stats.apply_correction([self.ids[0]])
        self.stats.publish_correction(first["code"])

        # 已采信异常不能再次扣数。
        again, message = self.stats.apply_correction([self.ids[0]])
        self.assertIsNone(again)
        self.assertIn("只影响一次", message)

        # 同一异常也不会出现在仍可更正清单。
        self.assertNotIn(
            self.ids[0],
            [item["anomaly_id"] for item in self.anom.correction_backlog(period="D9")],
        )

    def test_competing_draft_corrections_are_rejected(self):
        self.close_anomaly(self.ids[0], false_alarm=True)
        first, _ = self.stats.apply_correction([self.ids[0]])
        # 发布中断期间，同一异常不允许进入另一张更正单。
        second, message = self.stats.apply_correction([self.ids[0]])
        self.assertIsNone(second)
        self.assertIn(first["code"], message)

    def test_replay_by_original_code_after_interrupted_publish(self):
        self.close_anomaly(self.ids[0], false_alarm=True)
        correction, _ = self.stats.apply_correction([self.ids[0]])
        code = correction["code"]

        # 发布中断：落库阶段失败，整笔事务回滚。
        def boom(db):
            raise sqlite3.OperationalError("simulated outage")
        original_flush = store._flush_corrections
        store._flush_corrections = boom
        with self.assertRaises(sqlite3.OperationalError):
            self.stats.publish_correction(code)
        store._flush_corrections = original_flush

        # 回执未生成、计数未变、更正仍是待发布。
        self.assertEqual(store.receipt_for(self.ids[0], self.d9["id"]), None)
        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 4)
        self.assertEqual(self.stats.get_correction(code)["status"], "待发布")

        # 凭原编号确认两项（此处一项）是否已进入更正，并完成恢复发布。
        resumed, message = self.stats.publish_correction(code)
        self.assertEqual(resumed["status"], "已发布")
        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 3)
        self.assertIsNotNone(store.receipt_for(self.ids[0], self.d9["id"]))

        # 已发布后再次发布是幂等重放，不重复扣数。
        replay, message = self.stats.publish_correction(code)
        self.assertEqual(replay["status"], "已发布")
        self.assertIn("重放", message)
        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 3)

    def test_apply_with_original_code_reuses_correction_number(self):
        self.close_anomaly(self.ids[0], false_alarm=True)
        first, _ = self.stats.apply_correction([self.ids[0]], code="RC-D9-1")
        self.assertEqual(first["code"], "RC-D9-1")
        # 中断后用同一编号重新申请，续用原记录而不是新建。
        second, message = self.stats.apply_correction([self.ids[0]], code="RC-D9-1")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["code"], "RC-D9-1")

        # 已发布的编号不能再改单。
        self.stats.publish_correction("RC-D9-1")
        again, message = self.stats.apply_correction([self.ids[0]], code="RC-D9-1")
        self.assertEqual(again["status"], "已发布")
        self.assertIn("不能改写", message)

        # 未知编号直接拒绝（凭原编号恢复模式）。
        self.close_anomaly(self.ids[1], false_alarm=False)
        missing, message = self.stats.apply_correction(
            [self.ids[1]], code="NOPE-9", resume=True
        )
        self.assertIsNone(missing)
        self.assertIn("不存在", message)

    def test_cross_day_review_points_to_origin_period(self):
        # D10 才复核一条 D9 异常，更正必须指向 D9 而不是 D10。
        d10 = self.publish_daily("D10", 1, code="D10")
        self.close_anomaly(self.ids[3], false_alarm=True)
        view = self.anom.adoption_view(self.ids[3])
        self.assertEqual(view["origin_stat_id"], self.d9["id"])

        correction, _ = self.stats.apply_correction([self.ids[3]])
        self.assertEqual(correction["stat_id"], self.d9["id"])
        self.assertEqual(correction["period"], "D9")
        self.stats.publish_correction(correction["code"])

        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 3)
        # D10 日报不受影响。
        self.assertEqual(self.stats.get_entry(d10["id"])["异常批数"], 1)

    def test_multiple_correction_rounds_and_lookup(self):
        for anomaly_id in self.ids:
            self.close_anomaly(anomaly_id, false_alarm=False)
        first, _ = self.stats.apply_correction(self.ids[:2])
        self.stats.publish_correction(first["code"])
        second, _ = self.stats.apply_correction(self.ids[2:])
        self.stats.publish_correction(second["code"])

        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 0)
        listed = self.stats.list_corrections(stat_id=self.d9["id"])
        self.assertEqual([row["code"] for row in listed],
                         [first["code"], second["code"]])
        self.assertTrue(all(row["status"] == "已发布" for row in listed))

        fetched = self.stats.get_correction(first["code"])
        self.assertEqual(len(fetched["items"]), 2)
        self.assertEqual(
            self.stats.list_corrections(status="待发布"), []
        )

    def test_correction_requires_published_origin_report(self):
        draft_stat, _ = self.stats.create_entry({
            "统计时段": "D11", "接收读数": "1", "异常批数": 1
        })
        anomaly = self.add_anomaly("B-D11", "D11")
        self.close_anomaly(anomaly["id"], false_alarm=True)
        entry, message = self.stats.apply_correction([anomaly["id"]])
        self.assertIsNone(entry)
        self.assertIn("没有已发布日报", message)
        # 草稿日报仍可查候选接口，只是没有可采信项。
        result = self.stats.correction_candidates(draft_stat["id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["items"], [])

    def test_mixed_periods_in_one_application_rejected(self):
        d10 = self.publish_daily("D10", 2, code="D10")
        a_d9 = self.add_anomaly("B-D9", "D9")
        a_d10 = self.add_anomaly("B-D10", "D10")
        self.close_anomaly(a_d9["id"], false_alarm=True)
        self.close_anomaly(a_d10["id"], false_alarm=True)
        entry, message = self.stats.apply_correction([a_d9["id"], a_d10["id"]])
        self.assertIsNone(entry)
        self.assertIn("同一份日报", message)

    def test_duplicate_and_empty_application_payloads(self):
        self.close_anomaly(self.ids[0], false_alarm=True)
        entry, message = self.stats.apply_correction(
            [self.ids[0], self.ids[0]]
        )
        self.assertIsNone(entry)
        self.assertIn("重复", message)
        entry, message = self.stats.apply_correction([])
        self.assertIsNone(entry)
        self.assertIn("至少选择一项", message)

    def test_publish_revalidates_latest_review_state(self):
        self.close_anomaly(self.ids[0], false_alarm=True)
        correction, _ = self.stats.apply_correction([self.ids[0]])
        # 申请之后异常被退回非办结状态，发布必须重新核验并拒绝扣数。
        self.anom.run_action(self.ids[0], "提交确认")
        published, message = self.stats.publish_correction(correction["code"])
        self.assertIsNone(published)
        self.assertIn("尚未办结", message)
        self.assertEqual(self.stats.get_entry(self.d9["id"])["异常批数"], 4)
        self.assertEqual(self.stats.get_correction(correction["code"])["status"],
                         "待发布")


if __name__ == "__main__":
    unittest.main()
