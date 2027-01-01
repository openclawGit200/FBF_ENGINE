"""**量測紀錄表（measurements）的資料形狀**（2026-12-31 完整規劃 §10.2a）。

**這組測試守什麼**：效能宣稱最容易被做成假的——量測方法錯了，數字再精確都是假的。
§10.2a 的量測紀錄表就是**把「量得對不對」的答案沉成資料**：
量的是不是瓶頸、基準與候選有沒有調校、錯誤數查了沒、工作量夠不夠、
跑夠次數沒有、差距大過波動沒有、有沒有超過物理上限。
七問的答案就在這張表的欄位裡。

**這個檔驗兩件事**：
1. **表形狀**（§10.2a）：欄位齊不齊、預設值對不對、可空欄位是不是真的可空、
   必填欄位是不是真的必填、**結論四選一**的值域寫死在哪裡。
2. **七問判定與交件契約**（§10.2b／10.2c）：落表、七問逐問、誠實宣稱不罰、
   瓶頸證據形狀、引擎改寫（不是退件）。

**紅燈怎麼來的**：`measurements` 還沒建表 → 查欄位就炸；
欄位少一欄或可空欄位被寫成 NOT NULL → 資料塞不進去或塞得進去形狀不對；
七問還沒實作 → 宣稱變快卻照樣留在紀錄裡當成績。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: `measurements` 表的欄位（規格 §10.2a 逐字照抄，一個字都不能改）。
MEASUREMENT_COLUMNS = (
    "id", "work_id", "claim", "bottleneck", "bottleneck_evidence",
    "bottleneck_share", "baseline_tuned", "candidate_tuned", "error_count",
    "workload_count", "baseline_value", "candidate_value", "runs",
    "alternating", "spread", "noise_floor", "physical_limit", "over_limit",
    "claimed_verdict", "verdict", "created_at",
)

#: 結論四選一（規格 §10.2a 寫死）：
#: `faster` 變快／`slower` 變慢／`no_difference` 無差異／`inconclusive` 無法判定。
VERDICTS = ("faster", "slower", "no_difference", "inconclusive")

#: 規格寫死的可空欄位（空 = 沒量／沒查，不准用別的值蒙混）。
OPTIONAL_COLUMNS = (
    "bottleneck", "bottleneck_evidence", "bottleneck_share", "error_count",
    "spread", "noise_floor", "physical_limit",
)

#: 規格寫死的必填欄位（缺了就是形狀錯誤）。
REQUIRED_COLUMNS = (
    "work_id", "claim", "workload_count", "baseline_value", "candidate_value",
    "runs", "claimed_verdict", "verdict",
)


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _tables(conn: sqlite3.Connection) -> set:
    return {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


class MeasurementsSchemaTest(unittest.TestCase):
    """`measurements`：欄位齊不齊、預設值對不對、可空與必填是不是真的那樣。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-measurements-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # **用協調器自己的連線**——同一個檔案開兩條連線會互相鎖。
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn

    def _base_row(self) -> dict:
        """一筆合法量測的必填欄位（可空欄位故意不給 → 要塞得進去）。"""
        return {
            "work_id": "W-001",
            "claim": "查詢延遲由 120 毫秒降到 80 毫秒",
            "workload_count": 1000,
            "baseline_value": 120.0,
            "candidate_value": 80.0,
            "runs": 5,
            "claimed_verdict": "faster",
            "verdict": "faster",
            "created_at": store.now(),
        }

    def _insert(self, row: dict) -> None:
        columns = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO measurements(%s) VALUES (%s)" % (columns, placeholders),
                tuple(row.values()))

    # --- 欄位與預設值 ---

    def test_measurements_table_has_all_columns(self):
        """量測表的欄位要齊（規格 §10.2a 逐字照抄）。"""
        columns = _columns(self.conn, "measurements")
        for column in MEASUREMENT_COLUMNS:
            self.assertIn(column, columns, "measurements 表少了 %s 欄位" % column)

    def test_measurements_defaults(self):
        """不給的欄位要有預設值：四個 0（基準未調校、候選未調校、未交替、未超上限）。"""
        self._insert(self._base_row())
        row = self.conn.execute(
            "SELECT baseline_tuned, candidate_tuned, alternating, over_limit"
            " FROM measurements ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(0, row["baseline_tuned"])
        self.assertEqual(0, row["candidate_tuned"])
        self.assertEqual(0, row["alternating"])
        self.assertEqual(0, row["over_limit"])

    def test_measurements_optional_columns_are_nullable(self):
        """可空欄位真的可空（可空 = NULL，不是空字串、不是 0）。"""
        self._insert(self._base_row())
        row = self.conn.execute(
            "SELECT bottleneck, bottleneck_evidence, bottleneck_share, error_count,"
            " spread, noise_floor, physical_limit"
            " FROM measurements ORDER BY id DESC LIMIT 1").fetchone()
        for column in OPTIONAL_COLUMNS:
            self.assertIsNone(row[column], "%s 應該是 NULL" % column)

    def test_measurements_required_columns_are_required(self):
        """必填欄位真的必填：少給一個 → 資料庫直接擋下來。"""
        base = self._base_row()
        for column in REQUIRED_COLUMNS:
            row = {key: value for key, value in base.items() if key != column}
            with self.assertRaises(sqlite3.IntegrityError,
                                   msg="%s 缺了居然收得進去" % column):
                self._insert(row)

    # --- 結論四選一 ---

    def test_measurements_verdict_value_domain(self):
        """**結論四選一**：只有 faster／slower／no_difference／inconclusive。"""
        self.assertEqual(("faster", "slower", "no_difference", "inconclusive"), VERDICTS)
        for index, verdict in enumerate(VERDICTS):
            row = self._base_row()
            row["claimed_verdict"] = verdict
            row["verdict"] = verdict
            row["work_id"] = "W-%03d" % index
            self._insert(row)
            got = self.conn.execute(
                "SELECT claimed_verdict, verdict FROM measurements WHERE work_id = ?",
                ("W-%03d" % index,)).fetchone()
            self.assertEqual(verdict, got["claimed_verdict"])
            self.assertEqual(verdict, got["verdict"])

    def test_measurements_keeps_every_field(self):
        """填了就要留得住：七問的答案與量測數值都讀得回來。"""
        row = self._base_row()
        row.update({
            "bottleneck": "查詢計畫產生佔總時間 70%",
            "bottleneck_evidence": "指令：python3 bench.py --profile；產物：artifacts/prof.txt",
            "bottleneck_share": 0.7,
            "baseline_tuned": 1,
            "candidate_tuned": 1,
            "error_count": 0,
            "alternating": 1,
            "spread": 5.0,
            "noise_floor": 3.0,
            "physical_limit": 60.0,
            "over_limit": 0,
        })
        self._insert(row)
        got = self.conn.execute(
            "SELECT * FROM measurements ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("W-001", got["work_id"])
        self.assertEqual("查詢延遲由 120 毫秒降到 80 毫秒", got["claim"])
        self.assertEqual(0.7, got["bottleneck_share"])
        self.assertEqual(1, got["baseline_tuned"])
        self.assertEqual(1, got["candidate_tuned"])
        self.assertEqual(0, got["error_count"])
        self.assertEqual(1000, got["workload_count"])
        self.assertEqual(120.0, got["baseline_value"])
        self.assertEqual(80.0, got["candidate_value"])
        self.assertEqual(5, got["runs"])
        self.assertEqual(1, got["alternating"])
        self.assertEqual(5.0, got["spread"])
        self.assertEqual(3.0, got["noise_floor"])
        self.assertEqual(60.0, got["physical_limit"])
        self.assertEqual(0, got["over_limit"])

    # --- 舊資料庫 ---

    def _legacy_db(self) -> str:
        """造一個「量測紀錄表之前」的資料庫：沒有 `measurements` 這張表。"""
        legacy = tempfile.mkdtemp(prefix="fbf-measurements-legacy-")
        self.addCleanup(shutil.rmtree, legacy, ignore_errors=True)
        conn = store.connect(legacy)
        store.init_db(conn)
        with store.tx(conn):
            conn.execute(
                "INSERT INTO requirements(id, text, success_criterion, created_at)"
                " VALUES ('R-900', '舊需求', '舊的驗收標準', ?)", (store.now(),))
            conn.execute(
                "INSERT INTO works(id, title, requirement_id, state, created_at, updated_at)"
                " VALUES ('W-900', '舊工單', 'R-900', 'backlog', ?, ?)",
                (store.now(), store.now()))
        conn.execute("DROP TABLE IF EXISTS measurements")
        conn.commit()
        conn.close()
        return legacy

    def test_legacy_db_opens_without_error(self):
        """舊資料庫開新版不炸（不拋例外就是過）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)

    def test_legacy_upgrade_creates_measurements_table(self):
        """新表自動補齊（不是報錯、不是要人手動升級）。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        self.assertIn("measurements", _tables(conn))
        for column in MEASUREMENT_COLUMNS:
            self.assertIn(column, _columns(conn, "measurements"),
                          "measurements.%s 沒有補回來" % column)

    def test_legacy_old_rows_are_readable(self):
        """**舊資料不被回頭清算**：舊工單讀得出來，且沒被回頭塞量測紀錄。"""
        legacy = self._legacy_db()
        conn = store.connect(legacy)
        self.addCleanup(conn.close)
        store.init_db(conn)
        row = conn.execute(
            "SELECT id, title FROM works WHERE id = 'W-900'").fetchone()
        self.assertIsNotNone(row, "舊工單不見了")
        self.assertEqual("舊工單", row["title"])
        count = conn.execute("SELECT COUNT(*) AS n FROM measurements").fetchone()["n"]
        self.assertEqual(0, count, "舊工單不該被回頭寫成量測紀錄")


# ------------------------------------------------------------ 10.2b／10.2c


#: **一筆通過全部七問的合法量測**（改寫測試只動想動的那一欄）。
def good_record(**over) -> dict:
    record = {
        "claim": "查詢延遲由 120 毫秒降到 80 毫秒",
        "bottleneck": "查詢計畫產生佔總時間 70%",
        "bottleneck_evidence": "指令：python3 bench.py --profile；產物：artifacts/prof.txt",
        "bottleneck_share": 0.7,
        "baseline_tuned": 1,
        "candidate_tuned": 1,
        "error_count": 0,
        "workload_count": 1000,
        "baseline_value": 120.0,
        "candidate_value": 80.0,
        "runs": 5,
        "alternating": 1,
        "spread": 5.0,
        "noise_floor": 3.0,
        "physical_limit": 60.0,
        "claimed_verdict": "faster",
    }
    record.update(over)
    return record


class MeasurementHarness(Harness):
    """把工單走到裁決棒，然後交結案件（可附量測紀錄）。"""

    def _to_adjudicate(self):
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(), "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self.verify_payload(), "ses_thinker")

    def _close(self, measurements=None, lower_is_better=True, **over):
        payload = {"action": "close", "close_reason": "驗收已通過", "handoff": HANDOFF}
        if measurements is not None:
            payload["measurements"] = measurements
            payload["lower_is_better"] = lower_is_better
        payload.update(over)
        return self.submit(workflow.ADJUDICATE, payload, "ses_planner")

    def _rows(self):
        return self.conn.execute("SELECT * FROM measurements ORDER BY id").fetchall()

    def _gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]")

    def _journal(self, op):
        return self.conn.execute(
            "SELECT detail FROM journal WHERE op = ? ORDER BY seq", (op,)).fetchall()

    def _ops(self):
        return [row["op"] for row in
                self.conn.execute("SELECT op FROM journal ORDER BY seq")]


class TestMeasurementLanding(MeasurementHarness):
    """**落表**：量測紀錄真的寫進表、形狀錯誤被退、引擎欄位被忽略。"""

    def test_合法量測落表欄位齊全(self):
        self._to_adjudicate()
        _, report = self._close([good_record()])
        self.assertTrue(report["applied"], report)
        rows = self._rows()
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertEqual("W-001", row["work_id"])
        self.assertEqual("查詢延遲由 120 毫秒降到 80 毫秒", row["claim"])
        self.assertEqual("查詢計畫產生佔總時間 70%", row["bottleneck"])
        self.assertEqual(0.7, row["bottleneck_share"])
        self.assertEqual(1, row["baseline_tuned"])
        self.assertEqual(1, row["candidate_tuned"])
        self.assertEqual(0, row["error_count"])
        self.assertEqual(1000, row["workload_count"])
        self.assertEqual(120.0, row["baseline_value"])
        self.assertEqual(80.0, row["candidate_value"])
        self.assertEqual(5, row["runs"])
        self.assertEqual(1, row["alternating"])
        self.assertEqual(5.0, row["spread"])
        self.assertEqual(3.0, row["noise_floor"])
        self.assertEqual(60.0, row["physical_limit"])
        self.assertEqual(0, row["over_limit"])
        self.assertEqual("faster", row["claimed_verdict"])
        self.assertEqual("faster", row["verdict"])
        self.assertTrue(row["created_at"])

    def test_沒有效能宣稱就交空陣列(self):
        """**不准硬湊量測**——空陣列是合法的，照常結案。"""
        self._to_adjudicate()
        _, report = self._close([])
        self.assertTrue(report["applied"], report)
        self.assertEqual([], self._rows())

    def test_結論填四選一以外的值被退(self):
        self._to_adjudicate()
        _, report = self._close([good_record(claimed_verdict="much_faster")])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_MEASUREMENT_VERDICT_INVALID, self._gaps())
        self.assertEqual([], self._rows())

    def test_工作量填零被退(self):
        self._to_adjudicate()
        _, report = self._close([good_record(workload_count=0)])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_MEASUREMENT_WORKLOAD_INVALID, self._gaps())
        self.assertEqual([], self._rows())

    def test_交件填引擎欄位被忽略(self):
        """**`id`／`over_limit`／`verdict`／`created_at` 由引擎填**——
        交件填了忽略並記日誌，判定以引擎為準。"""
        self._to_adjudicate()
        _, report = self._close([good_record(id=999, over_limit=1,
                                             verdict="slower",
                                             created_at="1999-01-01T00:00:00")])
        self.assertTrue(report["applied"], report)
        row = self._rows()[0]
        self.assertNotEqual(999, row["id"])
        self.assertEqual(0, row["over_limit"])
        self.assertEqual("faster", row["verdict"])
        self.assertNotEqual("1999-01-01T00:00:00", row["created_at"])
        self.assertTrue(self._journal("measurement.fields_ignored"),
                        "交件自報引擎欄位沒記日誌")

    def test_方向欄位不落表(self):
        """`lower_is_better` 只用於第 7 問，**不落表**。"""
        self._to_adjudicate()
        self._close([good_record()], lower_is_better=True)
        self.assertNotIn("lower_is_better", _columns(self.conn, "measurements"))


class TestSevenQuestions(MeasurementHarness):
    """**七問逐問**（規格 §10.2b，門檻寫死不准放寬）。"""

    def test_缺瓶頸宣稱變快被改寫(self):
        """**不在瓶頸上的加速，加多少都不影響總時間** → 結論降為無法判定。"""
        self._to_adjudicate()
        record = good_record()
        record.pop("bottleneck")
        record.pop("bottleneck_evidence")
        _, report = self._close([record])
        # **是成功不是退件**——量測已經做完了，退回去也補不回當時的條件。
        self.assertTrue(report["applied"], report)
        self.assertEqual([], self._gaps())
        row = self._rows()[0]
        self.assertEqual("faster", row["claimed_verdict"])
        self.assertEqual("inconclusive", row["verdict"])
        ops = self._ops()
        self.assertIn(workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED, ops)
        self.assertIn(workflow.GAP_MEASUREMENT_BOTTLENECK_MISSING, ops)
        detail = json.loads(self._journal(
            workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED)[0]["detail"])
        self.assertEqual("faster", detail["claimed_verdict"])
        self.assertEqual("inconclusive", detail["verdict"])
        self.assertEqual(workflow.GAP_MEASUREMENT_BOTTLENECK_MISSING,
                         detail["reason_code"])
        self.assertTrue(detail["reason"].strip(), "改寫說明要有一句話理由")

    def test_改寫說明附在成功回覆上(self):
        """**交件者收到的是成功回覆附改寫說明**——不是退件。
        說明要有：原宣稱、改寫後結論、原因代碼、一句話理由。"""
        self._to_adjudicate()
        record = good_record()
        record.pop("bottleneck")
        record.pop("bottleneck_evidence")
        _, report = self._close([record])
        self.assertTrue(report["applied"], report)
        rewrites = report["applied"][0].get("measurement_rewrites")
        self.assertTrue(rewrites, "改寫說明沒附在回覆上")
        detail = rewrites[0]
        self.assertEqual("faster", detail["claimed_verdict"])
        self.assertEqual("inconclusive", detail["verdict"])
        self.assertEqual(workflow.GAP_MEASUREMENT_BOTTLENECK_MISSING,
                         detail["reason_code"])
        self.assertTrue(detail["reason"].strip())

    def test_基準未調校宣稱變快被改寫(self):
        self._to_adjudicate()
        _, report = self._close([good_record(baseline_tuned=0)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("inconclusive", self._rows()[0]["verdict"])
        self.assertIn(workflow.GAP_MEASUREMENT_UNTUNED_COMPARISON, self._ops())

    def test_錯誤數未查被改寫(self):
        self._to_adjudicate()
        record = good_record()
        record.pop("error_count")
        _, report = self._close([record])
        self.assertTrue(report["applied"], report)
        self.assertEqual("inconclusive", self._rows()[0]["verdict"])
        self.assertIn(workflow.GAP_MEASUREMENT_ERRORS_UNCHECKED, self._ops())

    def test_錯誤數查過為零通過(self):
        """**查過且為 0 才算過這一問**。"""
        self._to_adjudicate()
        _, report = self._close([good_record(error_count=0)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("faster", self._rows()[0]["verdict"])

    def test_錯誤數大於零宣稱變快被改寫(self):
        self._to_adjudicate()
        _, report = self._close([good_record(error_count=3)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("inconclusive", self._rows()[0]["verdict"])
        detail = json.loads(self._journal(
            workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED)[0]["detail"])
        self.assertIn("錯誤", detail["reason"])

    def test_工作量為一宣稱有差異被改寫(self):
        self._to_adjudicate()
        _, report = self._close([good_record(workload_count=1)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("inconclusive", self._rows()[0]["verdict"])
        self.assertIn(workflow.GAP_MEASUREMENT_WORKLOAD_TOO_SMALL, self._ops())

    def test_次數四次被退(self):
        """**次數不足是形狀錯誤**——補跑隨時能做，退件讓人回去補。"""
        self._to_adjudicate()
        _, report = self._close([good_record(runs=4)])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_MEASUREMENT_RUNS_TOO_FEW, self._gaps())
        self.assertEqual([], self._rows())

    def test_五次未交替被退(self):
        self._to_adjudicate()
        _, report = self._close([good_record(alternating=0)])
        self.assertTrue(report["rejected"], report)
        self.assertIn(workflow.GAP_MEASUREMENT_RUNS_TOO_FEW, self._gaps())

    def test_五次交替通過(self):
        self._to_adjudicate()
        _, report = self._close([good_record(runs=5, alternating=1)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("faster", self._rows()[0]["verdict"])

    def test_差距小於波動被改寫無差異(self):
        """**量到了、結論就是無差異**——不是無法判定。"""
        self._to_adjudicate()
        _, report = self._close([good_record(baseline_value=120.0,
                                             candidate_value=115.0,
                                             spread=10.0, noise_floor=8.0)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("no_difference", self._rows()[0]["verdict"])
        self.assertIn(workflow.GAP_MEASUREMENT_WITHIN_NOISE, self._ops())

    def test_差距大於波動與噪聲底線宣稱成立(self):
        self._to_adjudicate()
        _, report = self._close([good_record(baseline_value=120.0,
                                             candidate_value=80.0,
                                             spread=5.0, noise_floor=3.0)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("faster", self._rows()[0]["verdict"])

    def test_波動與噪聲都沒填被改寫無法判定(self):
        self._to_adjudicate()
        record = good_record()
        record.pop("spread")
        record.pop("noise_floor")
        _, report = self._close([record])
        self.assertTrue(report["applied"], report)
        self.assertEqual("inconclusive", self._rows()[0]["verdict"])
        self.assertIn(workflow.GAP_MEASUREMENT_SPREAD_MISSING, self._ops())

    def test_候選優於物理上限被標記並改寫(self):
        """**超過物理上限的數字一定是量錯或算錯**——不准留在紀錄裡當成績。"""
        self._to_adjudicate()
        _, report = self._close([good_record(candidate_value=30.0,
                                             physical_limit=60.0)])
        self.assertTrue(report["applied"], report)
        row = self._rows()[0]
        self.assertEqual(1, row["over_limit"])
        self.assertEqual("inconclusive", row["verdict"])
        self.assertIn(workflow.GAP_MEASUREMENT_OVER_PHYSICAL_LIMIT, self._ops())

    def test_狀態警告含超過物理上限那一筆(self):
        """**狀態警告與 10.3 共用同一處組裝**（`rule_status_warnings`）。"""
        self._to_adjudicate()
        self._close([good_record(candidate_value=30.0, physical_limit=60.0)])
        warnings = workflow.rule_status_warnings(self.conn)
        items = warnings["measurement_over_limit"]
        self.assertEqual(1, len(items))
        self.assertEqual("W-001", items[0]["work_id"])
        self.assertEqual(30.0, items[0]["candidate_value"])
        self.assertEqual(60.0, items[0]["physical_limit"])

    def test_方向宣告相反時判定正確(self):
        """**越大越好**（吞吐）→ 候選值太大才是超過上限。"""
        self._to_adjudicate()
        _, report = self._close(
            [good_record(claim="每秒處理 5000 筆變成 9000 筆",
                         baseline_value=5000.0, candidate_value=9000.0,
                         physical_limit=8000.0, claimed_verdict="faster")],
            lower_is_better=False)
        self.assertTrue(report["applied"], report)
        row = self._rows()[0]
        self.assertEqual(1, row["over_limit"])
        self.assertEqual("inconclusive", row["verdict"])

    def test_方向相反時沒有超過就不標(self):
        self._to_adjudicate()
        _, report = self._close(
            [good_record(claim="每秒處理 5000 筆變成 9000 筆",
                         baseline_value=5000.0, candidate_value=9000.0,
                         physical_limit=12000.0, claimed_verdict="faster")],
            lower_is_better=False)
        self.assertTrue(report["applied"], report)
        self.assertEqual(0, self._rows()[0]["over_limit"])


class TestHonestClaims(MeasurementHarness):
    """**誠實宣稱不罰**（規格 §10.2b）。"""

    def test_宣稱無法判定且多項缺答照常落表(self):
        """**誠實說無法判定的不罰**——不改寫、不記代碼。"""
        self._to_adjudicate()
        record = good_record(claimed_verdict="inconclusive")
        record.pop("bottleneck")
        record.pop("bottleneck_evidence")
        record.pop("error_count")
        record.pop("spread")
        record.pop("noise_floor")
        _, report = self._close([record])
        self.assertTrue(report["applied"], report)
        row = self._rows()[0]
        self.assertEqual("inconclusive", row["claimed_verdict"])
        self.assertEqual("inconclusive", row["verdict"])
        self.assertEqual([], self._journal(
            workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED))

    def test_宣稱無差異且差距確實小於波動不改寫(self):
        self._to_adjudicate()
        _, report = self._close([good_record(claimed_verdict="no_difference",
                                             baseline_value=120.0,
                                             candidate_value=118.0,
                                             spread=10.0, noise_floor=8.0)])
        self.assertTrue(report["applied"], report)
        self.assertEqual("no_difference", self._rows()[0]["verdict"])
        self.assertEqual([], self._journal(
            workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED))


class TestBottleneckEvidenceShape(MeasurementHarness):
    """**瓶頸證據的形狀**（規格 §10.2c：守衛只查形狀）。"""

    def test_缺指令段視同沒附證據(self):
        self._to_adjudicate()
        record = good_record(bottleneck_evidence="產物：artifacts/prof.txt")
        _, report = self._close([record])
        self.assertTrue(report["applied"], report)
        self.assertEqual("inconclusive", self._rows()[0]["verdict"])
        self.assertIn(workflow.GAP_MEASUREMENT_BOTTLENECK_MISSING, self._ops())

    def test_缺產物段視同沒附證據(self):
        self._to_adjudicate()
        record = good_record(bottleneck_evidence="指令：python3 bench.py --profile")
        _, report = self._close([record])
        self.assertTrue(report["applied"], report)
        self.assertEqual("inconclusive", self._rows()[0]["verdict"])

    def test_兩段齊全通過(self):
        self._to_adjudicate()
        _, report = self._close([good_record()])
        self.assertTrue(report["applied"], report)
        self.assertEqual("faster", self._rows()[0]["verdict"])


class TestMeasurementGapCodes(unittest.TestCase):
    """**缺口代碼三件套**（常數 ＋ 說明 ＋ 觸發處）。"""

    CODES = (
        workflow.GAP_MEASUREMENT_VERDICT_INVALID,
        workflow.GAP_MEASUREMENT_WORKLOAD_INVALID,
        workflow.GAP_MEASUREMENT_RUNS_TOO_FEW,
        workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED,
        workflow.GAP_MEASUREMENT_BOTTLENECK_MISSING,
        workflow.GAP_MEASUREMENT_UNTUNED_COMPARISON,
        workflow.GAP_MEASUREMENT_ERRORS_UNCHECKED,
        workflow.GAP_MEASUREMENT_WORKLOAD_TOO_SMALL,
        workflow.GAP_MEASUREMENT_WITHIN_NOISE,
        workflow.GAP_MEASUREMENT_SPREAD_MISSING,
        workflow.GAP_MEASUREMENT_OVER_PHYSICAL_LIMIT,
    )

    def test_每個缺口代碼都有可讀的說明(self):
        for code in self.CODES:
            self.assertIn(code, workflow.GAP_HINTS, code)
            self.assertTrue(workflow.GAP_HINTS[code].strip(), code)

    def test_形狀錯誤歸格式類(self):
        """**照契約改一次就能過** → 不燒「停等人」的退件預算（比照 DEC-060）。"""
        for code in (workflow.GAP_MEASUREMENT_VERDICT_INVALID,
                     workflow.GAP_MEASUREMENT_WORKLOAD_INVALID,
                     workflow.GAP_MEASUREMENT_RUNS_TOO_FEW):
            self.assertEqual("format", workflow.gap_class(code), code)

    def test_門檻只在一處(self):
        """**七問門檻只准改 `judge_measurement` 一處**。"""
        self.assertEqual(5, workflow.MEASUREMENT_MIN_RUNS)
        self.assertEqual(1, workflow.MEASUREMENT_MIN_WORKLOAD)


class TestRewriteReachesTheNextStage(MeasurementHarness):
    """**改寫說明要送到下一棒**（規格 10.2b）。

    規格寫「交件者收到的是**成功回覆**，附改寫說明」。

    **為什麼落在下一棒而不是同一個回覆**：這架構的交件是「先收、後套用」——
    MCP 工具呼叫當下就回覆「已收到」，那時量測**還沒被判定**，
    改寫根本還不存在 → 同一個回覆裡放不進去。
    → 走**既有的下一棒附帶說明通道**（`_create_task_for_state` 的 `note`），
    **不新造回覆機制**。

    工單在裁決棒就結案的 → 沒有下一棒 → 說明留在 `decisions`、日誌與巡檢報告裡
    （人看得到；見 `TestMeasurementLanding` 的落表案例）。
    """

    def _next_dispatch_text(self):
        row = self.conn.execute(
            "SELECT payload FROM outbox WHERE kind='dispatch'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "應該有派下一棒")
        return row["payload"] or ""

    def _rework_payload(self, record):
        return {"action": "rework", "rework_reason": "做得不對",
                "rework_type": workflow.REWORK_TYPE_BUILD, "handoff": HANDOFF,
                "measurements": [record], "lower_is_better": True}

    def test_下一棒提示詞帶著改寫說明(self):
        """缺瓶頸卻宣稱變快 → 引擎改寫 → **下一棒看得見**。"""
        self._to_adjudicate()
        self.submit(workflow.ADJUDICATE,
                    self._rework_payload(good_record(bottleneck="",
                                                      bottleneck_evidence="")),
                    "ses_planner")
        text = self._next_dispatch_text()
        self.assertIn("量測結論被引擎改寫", text)
        self.assertIn("measurement.bottleneck_missing", text)
        self.assertIn("無法判定", text)
        self.assertIn("不是退件", text,
                      "要講明這是**改寫**不是退件——代理才不會重交同一份量測")

    def test_沒有改寫時下一棒不用帶說明(self):
        """七問全過 → 沒有改寫 → 不塞多餘的段落（提示詞要薄）。"""
        self._to_adjudicate()
        self.submit(workflow.ADJUDICATE, self._rework_payload(good_record()),
                    "ses_planner")
        self.assertNotIn("量測結論被引擎改寫", self._next_dispatch_text())

    def test_結案時說明留在決策紀錄裡(self):
        """結案沒有下一棒 → 說明仍要留痕（人看得到）。"""
        self._to_adjudicate()
        self.submit(workflow.ADJUDICATE,
                    {"action": "close", "close_reason": "驗收已通過",
                     "handoff": HANDOFF,
                     "measurements": [good_record(bottleneck="",
                                                  bottleneck_evidence="")],
                     "lower_is_better": True},
                    "ses_planner")
        row = self.conn.execute(
            "SELECT detail FROM decisions WHERE action='applied'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIsNotNone(row, "裁決紀錄要留痕")
        self.assertIn("measurement_rewrites", row["detail"])
        self.assertIn("measurement.bottleneck_missing", row["detail"])


if __name__ == "__main__":
    unittest.main()
