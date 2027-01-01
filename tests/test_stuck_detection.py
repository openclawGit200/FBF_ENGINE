"""**卡住偵測看副作用**（2026-12-31 完整規劃 §10.8）。

**這個檔守 §10.8f 的 12 條案例**：卡住判定只看有沒有產生副作用
（狀態變更／交件被收下／證據登記／檔案指紋變化），
**不看執行者說了什麼**。

**時間不要真的等**：所有案例都直接把 `works.last_side_effect_at`
（或 `created_at`）寫成「N 小時前」的字串；門檻的邊界靠**凍結時鐘**
（`mock.patch("time.time")`）重現 → 測試結果由測試決定，不由機器當下狀態決定。

**這個檔只讀引擎、不寫引擎**：功能還沒施工 → 這些測試現在是紅的
（紅的原因是「功能不存在」，不是測試寫錯）。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import unittest
from collections import defaultdict
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402

#: **狀態警告代碼**（§10.8c）——健康警告，**不是**退件缺口。
#: 斷言的是**回傳的字串**，不是 Python 常數名。
STUCK_CODE = "work.stuck_no_side_effect"

#: **日誌代碼**（§10.8b／10.8c／10.8d）。
JOURNAL_STUCKED = "work.stuck_no_side_effect"
JOURNAL_FIELD_IGNORED = "work.side_effect_field_ignored"
JOURNAL_CLEARED = "work.stuck_cleared_by_side_effect"
JOURNAL_CONTINUED = "work.stuck_continued"
JOURNAL_REPLACED = "work.stuck_executor_replaced"
JOURNAL_TASK_STALLED = "task.stalled"

#: **門檻寫死**（§10.8c）：施工棒 4 小時、其他棒 2 小時。
#: **嚴格大於**門檻才標，恰好等於不標。
BUILD_THRESHOLD_HOURS = 4
OTHER_THRESHOLD_HOURS = 2


class StuckHarness(Harness):
    """卡住偵測的共用沙盤：凍結時鐘、種出「有開著派工」的工單。"""

    # ------------------------------------------------------------ 時鐘

    @contextlib.contextmanager
    def frozen(self, epoch=None):
        """**凍結時鐘** → 門檻邊界（恰好 4 小時）可以重現。

        引擎的時間來源是 `time.time()`／`store.now()`（後者也是走
        `time.time()`）→ 凍結 `time.time` 就把「現在」固定住。
        """
        moment = int(epoch if epoch is not None else time.time())
        with mock.patch("time.time", return_value=moment):
            yield moment

    # ------------------------------------------------------------ 種資料

    def seed_work(self, state=workflow.BUILD, stage="", role="WORKER",
                  session="ses_worker", hours_ago=5.0, epoch=None,
                  awaiting_human=0, open_task=True, baseline_null=False,
                  task_hours_ago=0.0):
        """種一張**有開著派工**的工單，並把副作用基準時間寫成「N 小時前」。

        `baseline_null=True` → `last_side_effect_at` 留空（模擬**舊工單**：
        舊資料庫的工單兩個新欄位有預設值 → 偵測基準要退回 `created_at`）。
        """
        work_id = self.make_work()
        stage = stage or state
        moment = int(epoch if epoch is not None else time.time())
        baseline = None if baseline_null else store.now(moment - hours_ago * 3600)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ?, assigned_role = ?, assigned_session = ?,"
                " awaiting_human = ?, awaiting_reason = NULL, last_side_effect_at = ?,"
                " created_at = ?, updated_at = ? WHERE id = ?",
                (state, role, session, awaiting_human, baseline,
                 store.now(moment - hours_ago * 3600), store.now(moment), work_id))
            if open_task:
                task_id = store.next_id(self.conn, "tasks", "T", 6)
                self.conn.execute(
                    "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session,"
                    " assigned_role, status, created_at, updated_at)"
                    " VALUES (?,?,NULL,?,?,?, 'open', ?, ?)",
                    (task_id, work_id, stage, session, role,
                     store.now(moment - task_hours_ago * 3600), store.now(moment)))
        return work_id

    def seed_extra_seat(self, role="THINKER", short_name="T2",
                        session="ses_thinker2"):
        """再種一個席位 → 換執行者時有別人可以接。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at) VALUES (?,?,?,?, 'active','','',?)",
                (role, short_name, session, "opencode", store.now()))
        return session

    def set_side_effect_at(self, work_id, value):
        """直接寫副作用基準時間（「N 小時前」的字串）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET last_side_effect_at = ? WHERE id = ?",
                (value, work_id))
        return value

    # ------------------------------------------------------------ 引擎呼叫

    def detect(self):
        """**跑一趟卡住偵測**（引擎的巡檢方法 → 契約名）。

        `report` 給 `defaultdict(list)` → 引擎要寫 `report["xxx"].append(...)`
        或 `report["xxx"] = ...` 都不會炸。
        """
        report = defaultdict(list)
        self.coordinator._detect_stuck_works(report)
        return report

    # ------------------------------------------------------------ 查詢

    def work_row(self, work_id):
        return self.conn.execute(
            "SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()

    def stuck_flag(self, work_id):
        row = self.work_row(work_id)
        return int(row["stuck_flag"] or 0)

    def side_effect_at(self, work_id):
        row = self.work_row(work_id)
        return row["last_side_effect_at"] or ""

    def open_task_of(self, work_id):
        """這張單**現在開著**的那一棒（基類的 `open_task` 另有用途 → 不覆寫它）。"""
        return self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND status = 'open'"
            " ORDER BY created_at DESC", (work_id,)).fetchone()

    def journal_rows(self, op, work_id=""):
        sql = "SELECT * FROM journal WHERE op = ?"
        args = [op]
        if work_id:
            sql += " AND target_id = ?"
            args.append(work_id)
        return self.conn.execute(sql + " ORDER BY seq", args).fetchall()

    def journal_count(self, op, work_id=""):
        return len(self.journal_rows(op, work_id))

    def journal_detail(self, op, work_id=""):
        rows = self.journal_rows(op, work_id)
        if not rows:
            return ""
        try:
            return json.loads(rows[-1]["detail"] or "{}")
        except (TypeError, ValueError):
            return ""

    # ------------------------------------------------------------ 呈現面

    def health_stuck_problems(self, work_id=""):
        """巡檢問題清單裡**卡住工單**的問題列（代碼／種類／編號／訊息／分鐘數）。"""
        return [problem for problem in self.coordinator.health_check()
                if problem.get("code") == STUCK_CODE
                and (not work_id or problem.get("id") == work_id)]

    def pending_blob(self):
        return json.dumps(workflow.pending_human_items(self.conn), ensure_ascii=False)

    def pending_rows(self, work_id):
        """待人類清單裡提到這張單的列（跨類別 → 不綁死第五類的名字）。"""
        rows = []
        for value in workflow.pending_human_items(self.conn).values():
            if not isinstance(value, list):
                continue
            for entry in value:
                if not isinstance(entry, dict):
                    continue
                if work_id in json.dumps(entry, ensure_ascii=False):
                    rows.append(entry)
        return rows

    def code_visible(self):
        """**狀態警告代碼**有沒有露出來。

        §10.8c：觸發處是 `health_check` 的問題清單與狀態查詢；
        §10.8d：卡住工單進待人類清單。
        → **兩個地方任一有**就算數（斷言不綁死只在一處）。
        """
        if self.health_stuck_problems():
            return True
        return STUCK_CODE in self.pending_blob()

    def mentions(self, work_id):
        """這張單目前**有沒有被當成卡住工單呈現**（待人類清單或巡檢問題清單任一）。"""
        if self.health_stuck_problems(work_id):
            return True
        return bool(self.pending_rows(work_id))

    def pending_mentions(self, work_id):
        """這張單目前**有沒有在待人類清單裡**（不綁死第五類的欄位名）。"""
        return bool(self.pending_rows(work_id))


# ---------------------------------------------------------------- 案例 1

class TestThresholdBuild(StuckHarness):
    """**案例 1**：施工中工單最後副作用 4 小時又 1 分鐘前 → 標卡住；恰好 4 小時不標。"""

    def test_超過四小時會被標卡住(self):
        """施工棒門檻 4 小時：**超過**門檻 → `stuck_flag=1`。"""
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=BUILD_THRESHOLD_HOURS + 1.0 / 60,
                                     epoch=moment)
            self.detect()
        self.assertEqual(self.stuck_flag(work_id), 1,
                         "施工中工單 4 小時又 1 分鐘沒有副作用 → 應該標卡住")
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 1,
                         "標卡住要寫一筆日誌（work.stuck_no_side_effect）")
        blob = json.dumps(self.journal_detail(JOURNAL_STUCKED, work_id),
                           ensure_ascii=False)
        self.assertIn(work_id, blob, "日誌要寫得出是哪一張單")
        self.assertTrue(self.code_visible(),
                        "狀態查詢或巡檢問題清單要含 %s" % STUCK_CODE)
        self.assertTrue(self.mentions(work_id), "卡住工單要進待人類清單")

    def test_恰好四小時不標(self):
        """**恰好等於門檻不標**（嚴格大於才標）→ 凍結時鐘才測得出來。"""
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=BUILD_THRESHOLD_HOURS, epoch=moment)
            self.detect()
        self.assertEqual(self.stuck_flag(work_id), 0,
                         "恰好 4 小時沒有副作用 → 不標卡住（門檻是嚴格大於）")
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 0)


# ---------------------------------------------------------------- 案例 2

class TestThresholdByStage(StuckHarness):
    """**案例 2**：門檻**看棒別**——設計棒 2 小時、施工棒 4 小時。"""

    def test_設計中超過兩小時被標(self):
        """設計棒門檻 2 小時 → 2 小時又 1 分鐘前 → 標卡住。"""
        with self.frozen() as moment:
            work_id = self.seed_work(
                state=workflow.DESIGN, stage=workflow.DESIGN,
                role="THINKER", session="ses_thinker",
                hours_ago=OTHER_THRESHOLD_HOURS + 1.0 / 60, epoch=moment)
            self.detect()
        self.assertEqual(self.stuck_flag(work_id), 1,
                         "設計中工單 2 小時又 1 分鐘沒有副作用 → 應該標卡住")
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 1)

    def test_施工中三小時不標(self):
        """施工棒門檻 4 小時 → 3 小時前 → **不**標（門檻不同）。"""
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=3.0, epoch=moment)
            self.detect()
        self.assertEqual(self.stuck_flag(work_id), 0,
                         "施工中工單 3 小時沒有副作用 → 門檻 4 小時 → 不標卡住")
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 0)


# ---------------------------------------------------------------- 案例 3

class TestDetectionScope(StuckHarness):
    """**案例 3**：待派工／已結案／已標待人類／沒有開著派工 → 都不標。"""

    def _not_stuck(self, **kwargs):
        with self.frozen() as moment:
            work_id = self.seed_work(epoch=moment, **kwargs)
            self.detect()
        self.assertEqual(self.stuck_flag(work_id), 0)
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 0)
        return work_id

    def test_待派工不標(self):
        """`backlog` 還沒派給任何人 → 等前置不算卡住。"""
        self._not_stuck(state=workflow.BACKLOG, role="", session="",
                        hours_ago=48.0, open_task=False)

    def test_已結案不標(self):
        """已結案的單不再偵測。"""
        self._not_stuck(state=workflow.CLOSED, hours_ago=48.0, open_task=False)

    def test_已標待人類不標(self):
        """已標待人類處理的單 → 不重複標。"""
        self._not_stuck(hours_ago=48.0, awaiting_human=1)

    def test_沒有開著派工不標(self):
        """沒有開著的派工 → 那是**派工問題**，不混進卡住。"""
        self._not_stuck(hours_ago=48.0, open_task=False)


# ---------------------------------------------------------------- 案例 4

class TestSideEffectTriggers(StuckHarness):
    """**案例 4**：四個副作用觸發處——交件被收下／退件／證據登記／重複登記。"""

    def test_交件被收下會更新副作用時間(self):
        """**交件被引擎收下並套用** → `last_side_effect_at` 更新。"""
        with self.frozen() as moment:
            self.make_work()
            self.coordinator.tick()
            old = self.set_side_effect_at("W-001", store.now(moment - 3600))
            self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.assertEqual(self.state("W-001"), workflow.ACCEPTANCE_DESIGN,
                         "交件本身要照常通過（被套用）")
        self.assertNotEqual(self.side_effect_at("W-001"), old,
                            "交件被收下 → 副作用時間要更新")

    def test_被退件的交件不更新副作用時間(self):
        """**被退件的交件不算副作用** → 不准靠交爛件刷時間。

        對照組：同一張單**先成功交一次**（副作用時間會更新），
        再交一份壞的（要被退）→ 基準時間**不得**被退件刷新。
        """
        with self.frozen() as moment:
            self.make_work()
            self.coordinator.tick()
            old = self.set_side_effect_at("W-001", store.now(moment - 5400))
            self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
            after_ok = self.side_effect_at("W-001")
            self.assertNotEqual(after_ok, old,
                                "對照組：交件被收下 → 副作用時間要更新")
            # 這一棒（驗收方式設計）缺 selection／checks → 守衛退件
            self.submit(workflow.ACCEPTANCE_DESIGN, {"handoff": HANDOFF},
                        "ses_planner")
        row = self.conn.execute(
            "SELECT gaps FROM submissions WHERE work_id = 'W-001'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertTrue((row["gaps"] or "").strip(), "這份交件應該被退件")
        self.assertEqual(self.side_effect_at("W-001"), after_ok,
                         "被退件的交件 → 副作用時間不更新")

    def test_證據登記會更新副作用時間(self):
        """**證據登記成功**（`check_stage` → `register_evidence`）→ 更新。"""
        with self.frozen() as moment:
            work_id = self.seed_work(state=workflow.BUILD, stage=workflow.BUILD)
            old = self.set_side_effect_at(work_id, store.now(moment - 3600))
            work = workflow.load_work(self.conn, work_id)
            gaps, data = workflow.check_stage(
                self.conn, work, workflow.BUILD, self.build_payload(),
                self.tmp, "ses_worker")
        self.assertTrue(data.get("outputs"), "證據應該登記成功（%s）" % (gaps,))
        self.assertNotEqual(self.side_effect_at(work_id), old,
                            "證據登記 → 副作用時間要更新")

    def test_同路徑同雜湊重複登記不更新(self):
        """**同路徑同雜湊重複登記**（且沒有其他新證據）→ 不更新。"""
        with self.frozen() as moment:
            work_id = self.seed_work(state=workflow.BUILD, stage=workflow.BUILD)
            work = workflow.load_work(self.conn, work_id)
            payload = self.build_payload()
            # 第一次：這個路徑第一次登記 → 指紋變化 → 副作用時間要更新
            first = self.set_side_effect_at(work_id, store.now(moment - 5400))
            workflow.check_stage(self.conn, work, workflow.BUILD, payload,
                                 self.tmp, "ses_worker")
            after_first = self.side_effect_at(work_id)
            self.assertNotEqual(after_first, first,
                                "第一次登記這個路徑 → 指紋變化 → 副作用時間要更新")
            # 第二次：同路徑同雜湊、沒有其他新證據 → 不更新
            second = self.set_side_effect_at(work_id, store.now(moment - 7200))
            workflow.check_stage(self.conn, work, workflow.BUILD, payload,
                                 self.tmp, "ses_worker")
        self.assertEqual(self.side_effect_at(work_id), second,
                         "同一份證據重複登記 → 不准拿來刷副作用時間")


# ---------------------------------------------------------------- 案例 5

class TestExecutorCannotFakeSideEffect(StuckHarness):
    """**案例 5**：交件內容自填 `last_side_effect_at`／`stuck_flag` → 剝掉、忽略、記錄。"""

    def test_自填副作用欄位會被忽略(self):
        """交件自己填副作用欄位 → **剝掉忽略**，交件本身照常通過。"""
        fake_time = "2030-01-01T00:00:00"
        with self.frozen():
            self.make_work()
            self.coordinator.tick()
            self.submit(workflow.DESIGN,
                        self.design_payload(last_side_effect_at=fake_time,
                                            stuck_flag=1),
                        "ses_thinker")
        self.assertEqual(self.state("W-001"), workflow.ACCEPTANCE_DESIGN,
                         "填了副作用欄位**不准退件** → 交件照常通過")
        self.assertNotEqual(self.side_effect_at("W-001"), fake_time,
                            "執行者填的副作用時間要剝掉忽略")
        self.assertEqual(self.stuck_flag("W-001"), 0,
                         "執行者填的 stuck_flag 要剝掉忽略")
        rows = self.journal_rows(JOURNAL_FIELD_IGNORED, "W-001")
        self.assertTrue(rows, "被忽略的欄位要寫一筆日誌（%s）" % JOURNAL_FIELD_IGNORED)
        blob = " ".join(row["detail"] or "" for row in rows)
        self.assertIn(fake_time, blob, "日誌要含被忽略的值")

    def test_契約不列副作用欄位(self):
        """交件契約不列 `last_side_effect_at`／`stuck_flag` → 代理看不到這兩欄。"""
        contract = workflow.stage_contract(workflow.BUILD)
        field_specs = contract.get("field_specs") or {}
        self.assertNotIn("last_side_effect_at", field_specs)
        self.assertNotIn("stuck_flag", field_specs)
        self.assertNotIn("last_side_effect_at", contract.get("required") or [])
        self.assertNotIn("stuck_flag", contract.get("required") or [])
        self.assertNotIn("last_side_effect_at", workflow.FIELD_STANDARDS)
        self.assertNotIn("stuck_flag", workflow.FIELD_STANDARDS)


# ---------------------------------------------------------------- 案例 6

class TestSideEffectClearsStuck(StuckHarness):
    """**案例 6**：已標卡住的工單產生副作用 → 旗標歸零、清單不再列它、留清除紀錄。"""

    def test_副作用會清掉卡住旗標(self):
        """卡住後自己恢復了 → `stuck_flag` 歸零、待人類清單自動消失、留清除紀錄。"""
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=BUILD_THRESHOLD_HOURS + 1.0,
                                     epoch=moment)
            self.detect()
            self.assertEqual(self.stuck_flag(work_id), 1)
            self.assertTrue(self.mentions(work_id),
                            "卡住工單要先進待人類清單")
            workflow.touch_side_effect(self.conn, work_id)
        self.assertEqual(self.stuck_flag(work_id), 0,
                         "產生副作用 → 卡住旗標要歸零")
        self.assertEqual(self.journal_count(JOURNAL_CLEARED, work_id), 1,
                         "清除卡住要寫一筆日誌（%s）" % JOURNAL_CLEARED)
        self.assertFalse(self.pending_mentions(work_id),
                         "卡住解除 → 待人類清單不再列它")
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 1,
                         "清除卡住不影響原本那筆標記紀錄")


# ---------------------------------------------------------------- 案例 7

class TestDetectOnlyOnce(StuckHarness):
    """**案例 7**：連續兩趟巡檢都逾時 → 日誌只記一筆、清單只列一次。"""

    def test_連續兩趟只記一筆(self):
        """同一件事**不准灌爆正本**：日誌一筆、清單一列。"""
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=BUILD_THRESHOLD_HOURS + 1.0,
                                     epoch=moment)
            self.detect()
            self.detect()
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 1,
                         "連續兩趟巡檢都逾時 → 只記一筆標記")
        self.assertLessEqual(len(self.pending_rows(work_id)), 1,
                             "待人類清單只列一次")
        self.assertLessEqual(len(self.health_stuck_problems(work_id)), 1,
                             "巡檢問題清單只列一次")


# ---------------------------------------------------------------- 案例 8

class TestHumanContinue(StuckHarness):
    """**案例 8**：人選**繼續** → 旗標歸零、基準時間更新、派工不動；再逾時重新標。"""

    def test_人選繼續(self):
        """`awaiting_resolve(work_id, "continue", 理由)`。"""
        reason = "先讓他做完這一棒再看"
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=BUILD_THRESHOLD_HOURS + 1.0,
                                     epoch=moment)
            self.detect()
            self.assertEqual(self.stuck_flag(work_id), 1)
            old_base = self.side_effect_at(work_id)
            task_before = self.open_task_of(work_id)
            result = self.coordinator.awaiting_resolve(work_id, "continue", reason)
        self.assertTrue(result.get("ok"), "人選繼續要成功：%r" % (result,))
        self.assertEqual(self.stuck_flag(work_id), 0, "選繼續 → 旗標歸零")
        self.assertNotEqual(self.side_effect_at(work_id), old_base,
                            "選繼續 → 基準時間要更新（給執行者一個完整的新窗口）")
        task_after = self.open_task_of(work_id)
        self.assertIsNotNone(task_after, "選繼續 → 派工不動")
        self.assertEqual(task_after["id"], task_before["id"])
        self.assertEqual(task_after["assigned_session"], task_before["assigned_session"])
        rows = self.journal_rows(JOURNAL_CONTINUED, work_id)
        self.assertTrue(rows, "選繼續要寫一筆日誌（%s）" % JOURNAL_CONTINUED)
        self.assertIn(reason, rows[-1]["detail"] or "", "日誌要含人的理由")

    def test_繼續之後再逾時重新標記(self):
        """選繼續之後再逾時 → **照樣重新標卡住、重新進清單**。"""
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=BUILD_THRESHOLD_HOURS + 1.0,
                                     epoch=moment)
            self.detect()
            self.coordinator.awaiting_resolve(work_id, "continue", "先繼續")
            # 時間再往前走 → 又逾時
            self.set_side_effect_at(
                work_id, store.now(moment - (BUILD_THRESHOLD_HOURS + 1.0) * 3600))
            self.detect()
        self.assertEqual(self.stuck_flag(work_id), 1,
                         "選繼續之後又逾時 → 重新標卡住")
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, work_id), 2,
                         "重新標記要再記一筆（第一次標記＋重新標記）")


# ---------------------------------------------------------------- 案例 9

class TestHumanReplaceExecutor(StuckHarness):
    """**案例 9**：人選**換執行者** → 取消派工、狀態不變、寫交接、不派回原執行者。"""

    def test_換執行者會取消派工並寫交接(self):
        """`awaiting_resolve(work_id, "replace_executor", 理由)`。"""
        reason = "換人做，這棒太慢"
        with self.frozen() as moment:
            work_id = self.seed_work(
                state=workflow.DESIGN, stage=workflow.DESIGN,
                role="THINKER", session="ses_thinker",
                hours_ago=OTHER_THRESHOLD_HOURS + 1.0, epoch=moment)
            self.detect()
            task_before = self.open_task_of(work_id)
            result = self.coordinator.awaiting_resolve(
                work_id, "replace_executor", reason)
        self.assertTrue(result.get("ok"), "人選換執行者要成功：%r" % (result,))
        self.assertEqual(self.state(work_id), workflow.DESIGN, "換執行者 → 狀態不變")
        self.assertEqual(self.stuck_flag(work_id), 0, "換執行者 → 旗標歸零")
        old_task = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_before["id"],)).fetchone()
        self.assertNotEqual(old_task["status"], "open", "換執行者 → 原派工要取消")
        assigned = self.work_row(work_id)["assigned_session"]
        self.assertIn(assigned, (None, ""), "換執行者 → assigned_session 要清空")
        rows = self.conn.execute(
            "SELECT * FROM handoffs WHERE work_id = ? ORDER BY id DESC",
            (work_id,)).fetchall()
        self.assertTrue(rows, "換執行者 → 要寫交接紀錄（handoffs）")
        payload = json.loads(rows[0]["payload"] or "{}")
        for field in workflow.HANDOFF_FIELDS:
            self.assertIn(field, payload, "交接欄位要齊全（少：%s）" % field)
        self.assertIn(reason, json.dumps(payload, ensure_ascii=False),
                      "交接要帶上人的換人理由")
        rows = self.journal_rows(JOURNAL_REPLACED, work_id)
        self.assertTrue(rows, "換執行者 → 要寫一筆日誌（%s）" % JOURNAL_REPLACED)
        blob = rows[-1]["detail"] or ""
        self.assertIn(reason, blob, "日誌要含人的理由")
        self.assertTrue("ses_thinker" in blob or "T1" in blob,
                        "日誌要含原執行者")

    def test_新派工不派回原執行者(self):
        """有別的執行者 → 換完之後**不派回原來那個人**。"""
        with self.frozen() as moment:
            self.seed_extra_seat()
            work_id = self.seed_work(
                state=workflow.DESIGN, stage=workflow.DESIGN,
                role="THINKER", session="ses_thinker",
                hours_ago=OTHER_THRESHOLD_HOURS + 1.0, epoch=moment)
            self.detect()
            result = self.coordinator.awaiting_resolve(
                work_id, "replace_executor", "換人")
            self.assertTrue(result.get("ok"), "人選換執行者要成功：%r" % (result,))
            self.coordinator.tick()
        task = self.open_task_of(work_id)
        self.assertIsNotNone(task, "有別的執行者 → 換完要重新派工")
        self.assertNotEqual(task["assigned_session"], "ses_thinker",
                            "不准派回原執行者充數")

    def test_沒有別的執行者就留著未派工(self):
        """沒有別的執行者 → 留著未派工，**不准派回原執行者**。"""
        with self.frozen() as moment:
            work_id = self.seed_work(
                state=workflow.DESIGN, stage=workflow.DESIGN,
                role="THINKER", session="ses_thinker",
                hours_ago=OTHER_THRESHOLD_HOURS + 1.0, epoch=moment)
            self.detect()
            result = self.coordinator.awaiting_resolve(
                work_id, "replace_executor", "換人")
            self.assertTrue(result.get("ok"), "人選換執行者要成功：%r" % (result,))
            self.coordinator.tick()
        task = self.open_task_of(work_id)
        self.assertIsNone(task, "沒有別的執行者 → 留著未派工（不准派回原執行者）")
        self.assertEqual(self.state(work_id), workflow.DESIGN, "狀態不變")
        assigned = self.work_row(work_id)["assigned_session"]
        self.assertIn(assigned, (None, ""), "assigned_session 要清空")


# ---------------------------------------------------------------- 案例 10

class TestActionsRequireStuckFlag(StuckHarness):
    """**案例 10**：對**沒標卡住**的工單用這兩個動作 → 回傳錯誤且不改欄位。"""

    def test_沒標卡住就不能繼續或換執行者(self):
        """兩個動作**只對 `stuck_flag=1` 的工單有效**。

        對照組：同一個動作對**已標卡住**的工單有效 →
        這樣「回傳錯誤」才是因為「這張單沒標卡住」，不是因為動作不存在。
        """
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=5.0, epoch=moment)
            # 對照組：標卡住 → 動作可用
            self.detect()
            self.assertEqual(self.stuck_flag(work_id), 1,
                             "對照組：這張單要先標卡住")
            ok_continue = self.coordinator.awaiting_resolve(
                work_id, "continue", "先繼續")
            self.assertTrue(ok_continue.get("ok"),
                            "對照組：已標卡住的工單可以選繼續：%r" % (ok_continue,))
            # 反題：沒標卡住 → 兩個動作都回傳錯誤
            self.set_side_effect_at(work_id, store.now(moment - 60))
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE works SET stuck_flag = 0 WHERE id = ?", (work_id,))
            before = dict(self.work_row(work_id))
            result_continue = self.coordinator.awaiting_resolve(
                work_id, "continue", "理由")
            result_replace = self.coordinator.awaiting_resolve(
                work_id, "replace_executor", "理由")
        self.assertFalse(result_continue.get("ok"),
                         "沒標卡住 → 選繼續要回傳錯誤")
        self.assertFalse(result_replace.get("ok"),
                         "沒標卡住 → 選換執行者要回傳錯誤")
        after = dict(self.work_row(work_id))
        self.assertEqual(after["state"], before["state"], "沒標卡住 → 狀態不變")
        self.assertEqual(int(after["stuck_flag"] or 0), 0,
                         "沒標卡住 → stuck_flag 不變")
        self.assertEqual(after["last_side_effect_at"], before["last_side_effect_at"],
                         "沒標卡住 → 副作用時間不變")
        self.assertEqual(after["assigned_session"], before["assigned_session"],
                         "沒標卡住 → 派工不變")


# ---------------------------------------------------------------- 案例 11

class TestDetachVsStuck(StuckHarness):
    """**案例 11**：掉線偵測收掉死棒的同一趟 → 卡住偵測不重複標；基準時間不重置。"""

    def test_掉線收掉死棒那一趟不重複標(self):
        """先掉線、後卡住 → 同一張單**不准被雙重處置**。

        兩張單：
        - `W-001`：**死棒**（那一棒 2 小時沒交件）→ 掉線偵測收掉它；
          它同時也逾時 → 但同一趟**不准**被卡住偵測再標一次。
        - `W-002`：**正常逾時**（有開著派工、副作用 5 小時前）→ 該被標卡住。
        """
        with self.frozen() as moment:
            dead = self.seed_work(
                state=workflow.DESIGN, stage=workflow.DESIGN,
                role="THINKER", session="ses_thinker",
                hours_ago=OTHER_THRESHOLD_HOURS + 3.0, epoch=moment,
                task_hours_ago=2.0)
            stale = self.seed_work(
                state=workflow.BUILD, stage=workflow.BUILD,
                role="WORKER", session="ses_worker",
                hours_ago=BUILD_THRESHOLD_HOURS + 1.0, epoch=moment)
            before = self.side_effect_at(dead)
            self.coordinator.tick()
        self.assertTrue(self.journal_count(JOURNAL_TASK_STALLED),
                        "這一趟應該由掉線偵測收掉死棒")
        self.assertEqual(self.stuck_flag(dead), 0,
                         "掉線偵測收掉死棒的同一趟 → 卡住偵測不重複標這張單")
        self.assertEqual(self.journal_count(JOURNAL_STUCKED, dead), 0,
                         "掉線偵測收掉死棒的同一趟 → 不准再標一筆卡住")
        self.assertEqual(self.side_effect_at(dead), before,
                         "重派不是副作用 → 基準時間不重置")
        self.assertEqual(self.stuck_flag(stale), 1,
                         "同一趟裡真正逾時的那張單要照樣被標卡住")


# ---------------------------------------------------------------- 案例 12

class TestLegacyDatabase(StuckHarness):
    """**案例 12**：舊資料庫開新版不炸；舊工單兩欄有預設值；基準退回建立時間。"""

    def test_舊資料庫開新版不炸且兩欄有預設值(self):
        """`works` 表有兩個新欄位，舊工單的預設值照舊。"""
        columns = {row["name"]: row for row in self.conn.execute(
            "PRAGMA table_info(works)").fetchall()}
        self.assertIn("last_side_effect_at", columns)
        self.assertIn("stuck_flag", columns)
        # **新工單從建單起算**（§10.8b）：建單時就把副作用基準時間填成建單時間。
        work_id = self.make_work()
        row = self.work_row(work_id)
        self.assertEqual(int(row["stuck_flag"] or 0), 0, "新欄位預設值是 0（未卡住）")
        self.assertTrue(row["last_side_effect_at"],
                        "建單時要把副作用基準時間填成建單時間")
        age = self._seconds_between(row["last_side_effect_at"], row["created_at"])
        self.assertLessEqual(age, 60,
                             "副作用基準時間要等於建單時間（相差 %d 秒）" % age)

    def _seconds_between(self, first, second):
        """兩個時間字串相差幾秒（格式：`YYYY-MM-DDTHH:MM:SS`）。"""
        import datetime
        fmt = "%Y-%m-%dT%H:%M:%S"
        return abs(int((datetime.datetime.strptime(first[:19], fmt)
                        - datetime.datetime.strptime(second[:19], fmt)).total_seconds()))

    def test_舊工單的偵測基準退回建立時間(self):
        """舊工單 `last_side_effect_at` 是空的 → 基準退回 `created_at`。"""
        with self.frozen() as moment:
            work_id = self.seed_work(hours_ago=BUILD_THRESHOLD_HOURS + 1.0,
                                     epoch=moment, baseline_null=True)
            self.detect()
        self.assertEqual(self.side_effect_at(work_id), "",
                         "舊工單的 last_side_effect_at 留空")
        self.assertEqual(self.stuck_flag(work_id), 1,
                         "舊工單沒有副作用時間 → 退回建立時間算 → 逾時要標卡住")


if __name__ == "__main__":
    unittest.main()
