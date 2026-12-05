"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS

# 这些模块的写事务除了自身快照表外，还会维护更正回执等关联表。
CORRECTION_MODULES = frozenset({"anomaly_detect", "stats"})


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        self._pending_corrections: list[dict] = []
        with closing(self.connect()) as db, db:
            self.create_schema(db)
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    @staticmethod
    def create_schema(db):
        """建表语句集中维护，运行期与测试用例共用，避免结构漂移。"""
        db.execute(
            "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
        )
        # 日报更正发布单：按业务编号唯一，发布中断后可凭原编号重放。
        db.execute(
            "CREATE TABLE IF NOT EXISTS stats_corrections ("
            "id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, "
            "stat_id INTEGER NOT NULL, period TEXT NOT NULL, "
            "delta INTEGER NOT NULL, before_count INTEGER NOT NULL, "
            "after_count INTEGER NOT NULL, operator TEXT, remark TEXT, "
            "status TEXT NOT NULL, created_at TEXT NOT NULL, published_at TEXT)"
        )
        # 更正单与所采用复核结果（异常事件）的关联。
        db.execute(
            "CREATE TABLE IF NOT EXISTS correction_items ("
            "correction_id INTEGER NOT NULL, anomaly_id INTEGER NOT NULL, "
            "batch_no TEXT, review_result TEXT, "
            "PRIMARY KEY (correction_id, anomaly_id))"
        )
        # 差额回执：每条已结异常只在其原统计期间被采信一次。
        db.execute(
            "CREATE TABLE IF NOT EXISTS correction_receipts ("
            "anomaly_id INTEGER NOT NULL, stat_id INTEGER NOT NULL, "
            "correction_id INTEGER NOT NULL, period TEXT NOT NULL, "
            "batch_no TEXT, review_result TEXT, published_at TEXT NOT NULL, "
            "PRIMARY KEY (anomaly_id, stat_id))"
        )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            self._pending_corrections = []
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
                if module in CORRECTION_MODULES:
                    self._flush_corrections(db)
            finally:
                self.active.reset(token)
                # 事务回滚或提交后都清空暂存，避免污染下一次请求。
                self._pending_corrections = []

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}

    # ---- 日报更正发布 -------------------------------------------------

    def _connection(self):
        active = self.active.get()
        return active[0] if active else None

    @staticmethod
    def _dicts(cur):
        keys = [column[0] for column in cur.description]
        return [dict(zip(keys, found)) for found in cur.fetchall()]

    @staticmethod
    def _items_for(db, correction_id):
        cur = db.execute(
            "SELECT anomaly_id, batch_no, review_result FROM correction_items "
            "WHERE correction_id=? ORDER BY anomaly_id",
            (correction_id,),
        )
        return Store._dicts(cur)

    def _flush_corrections(self, db):
        pending = getattr(self, "_pending_corrections", None)
        if not pending:
            return
        for record in pending:
            kind = record["kind"]
            if kind == "correction_upsert":
                row = record["row"]
                db.execute(
                    "INSERT INTO stats_corrections"
                    "(id, code, stat_id, period, delta, before_count, after_count, "
                    "operator, remark, status, created_at, published_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(code) DO UPDATE SET delta=excluded.delta, "
                    "before_count=excluded.before_count, after_count=excluded.after_count, "
                    "operator=excluded.operator, remark=excluded.remark, "
                    "status=excluded.status, published_at=excluded.published_at",
                    (
                        row["id"], row["code"], row["stat_id"], row["period"],
                        row["delta"], row["before_count"], row["after_count"],
                        row.get("operator"), row.get("remark"), row["status"],
                        row["created_at"], row.get("published_at"),
                    ),
                )
                db.execute(
                    "DELETE FROM correction_items WHERE correction_id=?", (row["id"],)
                )
                db.executemany(
                    "INSERT INTO correction_items"
                    "(correction_id, anomaly_id, batch_no, review_result) "
                    "VALUES (?,?,?,?)",
                    [
                        (row["id"], item["anomaly_id"], item.get("batch_no"),
                         item.get("review_result"))
                        for item in record["items"]
                    ],
                )
                for receipt in record["receipts"]:
                    db.execute(
                        "INSERT OR IGNORE INTO correction_receipts"
                        "(anomaly_id, stat_id, correction_id, period, batch_no, "
                        "review_result, published_at) VALUES (?,?,?,?,?,?,?)",
                        (
                            receipt["anomaly_id"], row["stat_id"], row["id"],
                            row["period"], receipt.get("batch_no"),
                            receipt.get("review_result"), row["published_at"],
                        ),
                    )

    def _stage(self, record):
        """登记一条待落库的更正写操作，随当前模块事务一起提交。"""
        self._pending_corrections.append(record)

    def stage_correction(self, row, items, receipts):
        self._stage({
            "kind": "correction_upsert",
            "row": row,
            "items": items,
            "receipts": receipts,
        })

    def correction_by_code(self, code):
        db = self._connection()
        own = False
        if db is None:
            db_context = closing(self.connect())
            db = db_context.__enter__()
            own = True
        try:
            cur = db.execute(
                "SELECT * FROM stats_corrections WHERE code=?", (code,)
            )
            rows = self._dicts(cur)
            if not rows:
                return None
            row = rows[0]
            row["items"] = self._items_for(db, row["id"])
            return row
        finally:
            if own:
                db_context.__exit__(None, None, None)

    def list_corrections(self, stat_id=None, status=None):
        db = self._connection()
        own = False
        if db is None:
            db_context = closing(self.connect())
            db = db_context.__enter__()
            own = True
        try:
            sql = "SELECT * FROM stats_corrections WHERE 1=1"
            params: list = []
            if stat_id is not None:
                sql += " AND stat_id=?"
                params.append(stat_id)
            if status:
                sql += " AND status=?"
                params.append(status)
            sql += " ORDER BY id"
            rows = self._dicts(db.execute(sql, params))
            for row in rows:
                row["items"] = self._items_for(db, row["id"])
            return rows
        finally:
            if own:
                db_context.__exit__(None, None, None)

    def next_correction_id(self):
        db = self._connection()
        own = False
        if db is None:
            db_context = closing(self.connect())
            db = db_context.__enter__()
            own = True
        try:
            found = db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM stats_corrections"
            ).fetchone()[0]
            return int(found) + 1
        finally:
            if own:
                db_context.__exit__(None, None, None)

    def receipt_for(self, anomaly_id, stat_id):
        db = self._connection()
        own = False
        if db is None:
            db_context = closing(self.connect())
            db = db_context.__enter__()
            own = True
        try:
            rows = self._dicts(db.execute(
                "SELECT * FROM correction_receipts WHERE anomaly_id=? AND stat_id=?",
                (anomaly_id, stat_id),
            ))
            return rows[0] if rows else None
        finally:
            if own:
                db_context.__exit__(None, None, None)

    def receipts_for_anomaly(self, anomaly_id):
        db = self._connection()
        own = False
        if db is None:
            db_context = closing(self.connect())
            db = db_context.__enter__()
            own = True
        try:
            return self._dicts(db.execute(
                "SELECT * FROM correction_receipts WHERE anomaly_id=? "
                "ORDER BY published_at",
                (anomaly_id,),
            ))
        finally:
            if own:
                db_context.__exit__(None, None, None)


store = Store()
