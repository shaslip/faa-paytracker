import os
import sys
import sqlite3
import tempfile
import unittest
import pandas as pd

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(REPO_ROOT, "server", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import ingest
import models
import logic


class ShutdownLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_payroll.db")
        self._orig_models_db = models.DB_NAME
        self._orig_ingest_db = ingest.DB_NAME
        models.DB_NAME = self.db_path
        ingest.DB_NAME = self.db_path

        conn = ingest.setup_database()
        conn.close()
        models.setup_database()

    def tearDown(self):
        models.DB_NAME = self._orig_models_db
        ingest.DB_NAME = self._orig_ingest_db
        self.tmp_dir.cleanup()

    def _set_std_schedule(self, year):
        rows = []
        for dow in range(7):
            is_work = 1 <= dow <= 5  # Tue-Sat 07:00-15:00
            rows.append({
                "day_of_week": dow,
                "start_time": "07:00" if is_work else None,
                "end_time": "15:00" if is_work else None,
            })
        models.save_user_schedule(pd.DataFrame(rows), year)

    def _add_stub(self, pay_date, period_ending, gross_pay, total_ded, net_pay, earnings=None, deductions=None, leave=None):
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute(
            """INSERT INTO paystubs (pay_date, period_ending, net_pay, gross_pay, total_deductions, agency, remarks, file_source, pay_period_num)
               VALUES (?, ?, ?, ?, ?, 'FAA', '', 'test.html', 1)""",
            (pay_date, period_ending, net_pay, gross_pay, total_ded),
        )
        sid = c.lastrowid
        for e in (earnings or []):
            c.execute(
                """INSERT INTO earnings (paystub_id, type, rate, hours_current, hours_adjusted, amount_current, amount_adjusted, amount_ytd)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 0.0)""",
                (sid, e["type"], e.get("rate", 0.0), e.get("hours_current", 0.0), e.get("hours_adjusted", 0.0), e.get("amount_current", 0.0), e.get("amount_adjusted", 0.0)),
            )
        for d in (deductions or []):
            c.execute(
                """INSERT INTO deductions (paystub_id, type, amount_current, amount_adjusted, amount_ytd)
                   VALUES (?, ?, ?, ?, 0.0)""",
                (sid, d["type"], d.get("amount_current", 0.0), d.get("amount_adjusted", 0.0)),
            )
        for lv in (leave or []):
            c.execute(
                """INSERT INTO leave_balances (paystub_id, type, balance_start, earned_current, used_current, advanced, balance_end)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (sid, lv["type"], lv.get("balance_start", 0.0), lv.get("earned_current", 0.0), lv.get("used_current", 0.0), lv.get("advanced", 0.0), lv.get("balance_end", 0.0)),
            )
        conn.commit()
        conn.close()
        return sid

    def test_shutdown_episode_settles_and_ignores_future_raises_and_post_shutdown_stubs(self):
        self._set_std_schedule(2025)
        self._set_std_schedule(2026)

        self._add_stub(
            "2025-09-30", "2025-09-20", 8000.00, 2500.00, 5500.00,
            earnings=[{"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00}],
        )
        self._add_stub(
            "2025-10-14", "2025-10-04", 6400.00, 2000.00, 4400.00,
            earnings=[{"type": "Regular", "rate": 100.00, "hours_current": 64.0, "amount_current": 6400.00}],
            leave=[{"type": "Gov Shutdown-Excepted", "used_current": 16.0}],
        )
        ts_oct18 = models.load_timesheet_v2("2025-10-18")
        models.save_timesheet_v2("2025-10-18", ts_oct18)
        self._add_stub(
            "2025-10-28", "2025-10-18", 0.00, 200.00, 0.00,
            leave=[{"type": "Gov Shutdown-Excepted", "used_current": 80.0}],
        )
        self._add_stub(
            "2025-11-12", "2025-11-01", 18600.00, 8000.00, 10600.00,
            earnings=[
                {"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00},
                {"type": "Controller Incentive Pay", "rate": 6.25, "hours_current": 80.0, "hours_adjusted": 80.0, "amount_current": 500.00, "amount_adjusted": 500.00},
                {"type": "Gov Shutdn-Excepted Retro Pay", "hours_adjusted": 96.0, "amount_adjusted": 9600.00},
            ],
        )
        self._add_stub(
            "2025-11-25", "2025-11-15", 10100.00, 3500.00, 6600.00,
            earnings=[
                {"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00},
                {"type": "Holiday-Worked", "hours_current": 8.0, "hours_adjusted": 8.0, "amount_current": 800.00, "amount_adjusted": 800.00},
                {"type": "Controller Incentive Pay", "rate": 6.25, "hours_current": 80.0, "amount_current": 500.00},
            ],
        )
        self._add_stub(
            "2026-06-10", "2026-05-30", 14800.00, 5000.00, 9800.00,
            earnings=[
                {"type": "Regular", "rate": 110.00, "hours_current": 80.0, "hours_adjusted": 600.0, "amount_current": 8800.00, "amount_adjusted": 66000.00},
                {"type": "Regular", "rate": 100.00, "hours_current": 0.0, "hours_adjusted": -600.0, "amount_current": 0.00, "amount_adjusted": -60000.00},
            ],
        )
        models.save_timesheet_v2("2026-05-30", pd.DataFrame([{"Date": "2026-05-19", "Start": "07:00", "End": "15:00", "Leave_Type": None, "OJTI": 0.0, "CIC": 0.0}]))

        episodes = logic.detect_shutdown_episodes()
        self.assertEqual(len(episodes), 1)
        ep = episodes[0]
        self.assertFalse(ep["is_active"])
        self.assertTrue(ep["is_settled"])
        self.assertEqual(ep["settled_reason"], "auto")
        self.assertEqual(ep["episode_start"], "2025-10-04")
        self.assertEqual(ep["episode_end"], "2025-11-15")
        self.assertAlmostEqual(ep["balance"], 0.0, places=2)
        self.assertEqual(list(ep["ledger_df"]["Period Ending"]), ["2025-10-04", "2025-10-18", "2025-11-01", "2025-11-15"])
        self.assertTrue(logic.generate_shutdown_ledger(None, None, None, None, None).empty)

    def test_active_shutdown_estimates_from_std_schedule_and_supports_manual_reconcile(self):
        self._set_std_schedule(2025)
        self._add_stub(
            "2025-09-16", "2025-09-06", 8000.00, 2500.00, 5500.00,
            earnings=[{"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00}],
        )
        # Unsaved $0.00 shutdown check -> immediately active using Std Schedule
        self._add_stub(
            "2025-09-30", "2025-09-20", 0.00, 200.00, 0.00,
            leave=[{"type": "Gov Shutdown-Excepted", "used_current": 80.0}],
        )
        eps = logic.detect_shutdown_episodes()
        self.assertEqual(len(eps), 1)
        self.assertTrue(eps[0]["is_active"])
        self.assertFalse(eps[0]["can_mark_reconciled"])
        self.assertAlmostEqual(eps[0]["balance"], -8000.00, places=2)
        self.assertIn("Std Sched Est.", eps[0]["ledger_df"].iloc[0]["Status"])

        # Backpay check leaves -$200 shortfall, normal 80h resumed -> can_mark_reconciled=True
        self._add_stub(
            "2025-10-14", "2025-10-04", 15800.00, 5000.00, 10800.00,
            earnings=[
                {"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00},
                {"type": "Gov Shutdn-Excepted Retro Pay", "hours_adjusted": 78.0, "amount_adjusted": 7800.00},
            ],
        )
        eps = logic.detect_shutdown_episodes()
        self.assertTrue(eps[0]["is_active"])
        self.assertTrue(eps[0]["can_mark_reconciled"])

        models.mark_shutdown_reconciled("2025-09-20", "2025-10-04")
        # Subsequent normal check should not be added to closed episode
        self._add_stub(
            "2025-10-28", "2025-10-18", 8800.00, 2800.00, 6000.00,
            earnings=[
                {"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00},
                {"type": "Holiday-Worked", "hours_current": 8.0, "amount_current": 800.00},
            ],
        )
        eps = logic.detect_shutdown_episodes()
        self.assertFalse(eps[0]["is_active"])
        self.assertEqual(eps[0]["settled_reason"], "manual")
        self.assertEqual(eps[0]["episode_end"], "2025-10-04")

        models.unmark_shutdown_reconciled("2025-09-20")
        self.assertTrue(logic.detect_shutdown_episodes()[0]["is_active"])

    def test_zero_net_from_deductions_is_not_shutdown(self):
        self._set_std_schedule(2025)
        self._add_stub(
            "2025-01-14", "2025-01-04", 8000.00, 2500.00, 5500.00,
            earnings=[{"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00}],
        )
        # 100% TSP/deductions -> net_pay == 0.00, but 80h Regular gross paid in full
        self._add_stub(
            "2025-01-28", "2025-01-18", 8000.00, 8000.00, 0.00,
            earnings=[{"type": "Regular", "rate": 100.00, "hours_current": 80.0, "amount_current": 8000.00}],
        )
        self.assertEqual(logic.detect_shutdown_episodes(), [])

    def test_run_full_audit_handles_advance_pay_memo_formats(self):
        # 1. 2025 format: Advance Pay in Earnings excluded from Gross Pay, deducted in Total Deductions
        sid_2025 = self._add_stub(
            "2025-11-25", "2025-11-15", 27664.96, 17583.29, 10081.67,
            earnings=[
                {"type": "Regular", "rate": 100.43, "hours_current": 80.0, "amount_current": 8034.40},
                {"type": "Advance Pay", "amount_adjusted": 8998.00},
                {"type": "Gov Shutdn-Excepted Retro Pay", "hours_adjusted": 195.465, "amount_adjusted": 19630.56},
            ],
            deductions=[{"type": "Advance Pay - Deduction", "amount_adjusted": 8998.00}],
        )
        self.assertEqual(logic.run_full_audit(models.get_full_paystub_data(sid_2025)), {})

        # 2. 2019 format: Advance Pay included in Gross Pay, backed out of Net Pay outside Total Deductions
        sid_2019 = self._add_stub(
            "2019-02-12", "2019-02-02", 17184.57, 9352.96, 4359.61,
            earnings=[
                {"type": "Regular", "rate": 52.83, "hours_current": 80.0, "amount_current": 4226.40},
                {"type": "Advance Pay", "amount_adjusted": 3472.00},
                {"type": "Gov Shutdn Retro Pay", "hours_adjusted": 160.0, "amount_adjusted": 9486.17},
            ],
            deductions=[{"type": "Advance Pay - Deduction", "amount_adjusted": 3472.00}],
        )
        self.assertEqual(logic.run_full_audit(models.get_full_paystub_data(sid_2019)), {})

        # 3. Genuine mismatch is still flagged
        sid_bad = self._add_stub(
            "2025-12-09", "2025-11-29", 8000.00, 2500.00, 5000.00,
            earnings=[{"type": "Regular", "rate": 100.00, "hours_current": 70.0, "amount_current": 7000.00}],
        )
        flags = logic.run_full_audit(models.get_full_paystub_data(sid_bad))
        self.assertIn("gross_pay", flags)
        self.assertIn("net_pay", flags)


if __name__ == "__main__":
    unittest.main()
