import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.db_manager import DBManager
from app.services.item_metrics_monitor import metrics_overview, record_metrics


class ItemMetricsMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DBManager(str(Path(self.tmp.name) / "metrics.db"))
        self.db.save_cookie("acc", "unb=1")
        self.db.save_item_info("acc", "item", {"title": "练字字帖排版学习工程", "price": "1.00"})

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_daily_snapshot_upserts_and_computes_delta(self):
        item = self.db.get_item_info("acc", "item")
        with self.db.lock, self.db.conn:
            self.db.conn.execute(
                "INSERT INTO item_metrics_snapshots(cookie_id,item_id,browse_count,want_count,item_status,recorded_date) VALUES(?,?,?,?,?,?)",
                ("acc", "item", 10, 2, 0, "2026-11-29"),
            )
        detail = {"browse_count": 15, "want_count": 4, "item_status": 0, "listing_status": "on_sale"}
        self.assertTrue(record_metrics(self.db, "acc", item, detail, "2026-11-30", False))
        self.assertTrue(record_metrics(self.db, "acc", item, {**detail, "browse_count": 18}, "2026-11-30", False))
        overview = metrics_overview(self.db, "acc", datetime(2026, 11, 30).date())
        self.assertEqual(overview["browse_today"], 8)
        self.assertEqual(overview["want_today"], 2)
        self.assertEqual(overview["on_sale"], 1)
        with self.db.lock:
            count = self.db.conn.execute("SELECT COUNT(*) FROM item_metrics_snapshots WHERE recorded_date='2026-11-30'").fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
