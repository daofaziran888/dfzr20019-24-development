"""日报更正 HTTP 路由契约：直接调用路由函数，覆盖成功与 404/校验失败路径。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.correction_feature import (
    CorrectionApply,
    CorrectionPublish,
    anomaly_adoption,
    apply_correction,
    correction_backlog,
    correction_candidates,
    get_correction,
    list_corrections,
    publish_correction,
)
from app.seed import SEED_ROWS
from app.services import service_for
from app.store import store


class CorrectionRouterTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "WORKBENCH_DB": str(Path(self.temp) / "workbench.sqlite3"),
            "DISPATCH_DB": str(Path(self.temp) / "dispatch.sqlite3"),
        }))
        store.path = Path(os.environ["WORKBENCH_DB"])
        store.path.parent.mkdir(parents=True, exist_ok=True)
        store._pending_corrections = []
        with sqlite3.connect(store.path) as db:
            store.create_schema(db)
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False))
                 for name, rows in SEED_ROWS.items()],
            )
        self.stats = service_for("stats")
        self.anom = service_for("anomaly_detect")
        self.stat, _ = self.stats.create_entry({
            "统计时段": "D9", "接收读数": "100", "异常批数": 4
        })
        self.stats.run_action(self.stat["id"], "生成快照")
        self.anomaly, _ = self.anom.create_entry({
            "批次编号": "B-1", "异常类型": "位移", "偏离阈值": "3mm", "发生时段": "D9"
        })
        self.anom.run_action(self.anomaly["id"], "撤回记录")

    def test_apply_publish_and_query_route(self):
        result = apply_correction(CorrectionApply(
            anomaly_ids=[self.anomaly["id"]], operator="值守甲", remark="复核差额"
        ))
        self.assertTrue(result.ok)
        code = result.entry["code"]
        self.assertEqual(result.entry["items"][0]["review_result"], "误报")

        published = publish_correction(CorrectionPublish(code=code))
        self.assertTrue(published.ok)
        self.assertEqual(published.entry["status"], "已发布")

        fetched = get_correction(code)
        self.assertEqual(fetched["code"], code)
        self.assertEqual(fetched["after_count"], 3)
        self.assertEqual(len(fetched["items"]), 1)

        listing = list_corrections(stat_id=self.stat["id"], status="已发布")
        self.assertEqual([row["code"] for row in listing], [code])

        candidates = correction_candidates(self.stat["id"])
        self.assertTrue(candidates["ok"])
        self.assertEqual(candidates["count"], 0)

    def test_adoption_and_backlog_routes(self):
        view = anomaly_adoption(self.anomaly["id"])
        self.assertTrue(view["closed"])
        self.assertTrue(view["correctable"])
        self.assertFalse(view["adopted"])

        result = apply_correction(CorrectionApply(anomaly_ids=[self.anomaly["id"]]))
        publish_correction(CorrectionPublish(code=result.entry["code"]))

        view = anomaly_adoption(self.anomaly["id"])
        self.assertTrue(view["adopted"])
        self.assertFalse(view["correctable"])
        self.assertEqual(view["receipts"][0]["period"], "D9")
        self.assertEqual(correction_backlog(period="D9")["count"], 0)

    def test_unknown_correction_returns_404(self):
        with self.assertRaises(HTTPException) as error:
            get_correction("RC-4040")
        self.assertEqual(error.exception.status_code, 404)

        with self.assertRaises(HTTPException) as error:
            correction_candidates(999_999)
        self.assertEqual(error.exception.status_code, 404)

        with self.assertRaises(HTTPException) as error:
            anomaly_adoption(999_999)
        self.assertEqual(error.exception.status_code, 404)

    def test_invalid_apply_returns_failed_action_result(self):
        result = apply_correction(CorrectionApply(anomaly_ids=[999_999]))
        self.assertFalse(result.ok)
        self.assertIn("不存在", result.message)
        self.assertIsNone(result.entry)


if __name__ == "__main__":
    unittest.main()
