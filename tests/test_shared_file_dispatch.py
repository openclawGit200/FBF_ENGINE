"""**先分開再串行：共享檔案不並行的施工者**（2026-12-31 完整規劃 §10.9.5）。

**為什麼要有這個檔**：
能分開的先分開平行做；分不開的（兩張單會寫同一個檔案）就串行。
**同一檔案同一時間只准一名施工者寫**——而且要在**派工時**就擋，
不准事後靠合併冲突收拾。

**這個檔守四件事**：

1. **建單可以宣告共享檔案**（`create_work(..., shared_files=[...])`）。
2. **同一個檔案有人在寫 → 第二張單不派施工棒**（工單留在原狀態、
   下一趟巡檢再試），而且巡檢要講清楚是哪個檔案被哪張單占用。
3. **非施工棒（設計／驗收設計／驗收／裁決）不擋**——它們不寫檔案。
4. **路徑比對前一律正規化**（`./a.py` 與 `a.py` 是同一個檔案）；
   **沒宣告共享檔案但預期產出含同一路徑 → 一樣要擋**。

**紅燈怎麼來的**：沒有守衛 → 第二張單照樣派出去（兩個施工者同時寫同一個檔案）。
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class SharedFileHarness(Harness):
    """共用輔助：造兩張會寫同一個檔案的工單。"""

    def setUp(self):
        super().setUp()
        # **第二個 WORKER 席位**：派工閘門是「一個 session 手上只有一張單」
        # （使用者裁決 2026-11-27「一張一張派」）→ 只有一個 WORKER 席位時，
        # 第二張施工單會因為「席位忙」而派不出去 → 測到的就不是共享檔案守衛了。
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at)"
                " VALUES ('WORKER', 'W2', 'ses_worker2', 'opencode', 'active', '', '', ?)",
                (store.now(),))

    # ------------------------------------------------------------ 造工單

    def _make_work(self, title, shared_files=(), expected_outputs=(),
                   state=workflow.BUILD):
        """建一張工單，直接放進 `state`（當成「這一棒正等著被派」）。

        **直接放狀態是為了走「補派」那條路**（`_dispatch_pending`）：
        它是**兩條派工路徑的公共收口**——守衛不論寫在 `_dispatch_pending`
        還是寫在派工建立處，這一條路都測得到。
        """
        paths = [str(item) for item in (shared_files or [])]
        kwargs = {}
        if "shared_files" in inspect.signature(
                engine.Coordinator.create_work).parameters:
            kwargs["shared_files"] = paths
        work_id = self.coordinator.create_work(
            title, "R-001", "把東西做出來", list(expected_outputs), **kwargs)
        if paths and not kwargs:
            # **建單參數還沒施工** → 直接把宣告寫進欄位（守衛本體照樣測得到）。
            self._declare_shared_files(work_id, paths)
        self._force_state(work_id, state)
        return work_id

    def _declare_shared_files(self, work_id, shared_files):
        """把宣告寫進 `works.shared_files`（建單參數還沒施工時的後路）。"""
        paths = [str(item) for item in (shared_files or [])]
        if not paths:
            return
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET shared_files = ? WHERE id = ?",
                (json.dumps(paths, ensure_ascii=False), work_id))

    def _make_work_with_sources(self, title, shared_files):
        """造一張**已經走過設計與驗收方式設計**的工單。

        **為什麼要這樣繞**：引擎有「該關該填的沒填就不離開那關」的守衛
        → 站在驗收／裁決關的工單必須真的有 `solutions` 與 `checks`，
        否則引擎會把它退回設計關（那一棒就變成設計棒了，測的就不是原意）。
        """
        work_id = self.coordinator.create_work(
            title, "R-001", "把東西做出來", [])
        paths = [str(item) for item in (shared_files or [])]
        if paths and "shared_files" not in inspect.signature(
                engine.Coordinator.create_work).parameters:
            self._declare_shared_files(work_id, paths)
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker",
                    work_id=work_id)
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner", work_id=work_id)
        # **施工棒不是我們要測的那一棒** → 收掉它。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE work_id = ?"
                " AND status = 'open'", (work_id,))
        return work_id

    def _force_state(self, work_id, state):
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET state = ?, assigned_session = NULL,"
                " assigned_role = NULL WHERE id = ?", (state, work_id))

    # ------------------------------------------------------------ 查

    def _open_build_task(self, work_id):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND stage = ? AND status = 'open'",
            (work_id, workflow.BUILD)).fetchone()

    def _open_task_of(self, work_id, stage):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE work_id = ? AND stage = ? AND status = 'open'",
            (work_id, stage)).fetchone()

    def _problems(self, code):
        return [item for item in self.coordinator.health_check()
                if item.get("code") == code]

    def _journal(self, op):
        return self.conn.execute(
            "SELECT target_id, detail FROM journal WHERE op = ? ORDER BY seq",
            (op,)).fetchall()


class SharedFileApiTest(SharedFileHarness):
    """**建單參數**：可以宣告這張單會寫、且可能與別人重疊的檔案。"""

    def test_create_work_accepts_shared_files(self):
        """`create_work` 要多一個選填的 `shared_files` 陣列參數。"""
        params = inspect.signature(engine.Coordinator.create_work).parameters
        self.assertIn(
            "shared_files", params,
            "建單參數要能宣告共享檔案（規格 10.9.5：建單參數加選填 shared_files 陣列）",
        )

    def test_the_column_exists_and_defaults_to_an_empty_list(self):
        """`works.shared_files` 與 `tasks.shared_files` 都要在（欄位形狀）。"""
        for table in ("works", "tasks"):
            columns = {row["name"] for row in self.conn.execute(
                "PRAGMA table_info(%s)" % table)}
            self.assertIn("shared_files", columns, "%s 表少了 shared_files 欄位" % table)
        self._make_work("沒宣告的工單")
        row = self.conn.execute(
            "SELECT shared_files FROM works WHERE id = 'W-001'").fetchone()
        self.assertIn(row["shared_files"], ("[]", None),
                      "沒宣告的工單，共享檔案要是空清單")


class SharedFileDispatchTest(SharedFileHarness):
    """**守衛本體**：同一個檔案同一時間只准一名施工者寫。"""

    def test_the_second_work_waits_and_the_first_one_keeps_going(self):
        """兩張單寫同一個檔案 → 第二張不派、第一張照跑、第一張完成後下一趟自動派出來。"""
        first = self._make_work("甲單", ["app/core.py"])
        second = self._make_work("乙單", ["app/core.py"])
        self.coordinator.tick()

        self.assertIsNotNone(self._open_build_task(first),
                             "第一張的施工棒要派得出去")
        self.assertIsNone(self._open_build_task(second),
                          "同一個檔案有人在寫 → 第二張不該派施工棒")

        # **工單留在原狀態**（沒有掉進別的狀態、也沒有被收掉）。
        self.assertEqual(self.state(second), workflow.BUILD)

        # **巡檢問題清單**要有一筆，訊息要指名是哪個檔案。
        problems = self._problems("dispatch.shared_file_multi_writer")
        self.assertTrue(problems,
                        "巡檢要報出共享檔案衝突（缺口代碼 dispatch.shared_file_multi_writer）")
        self.assertIn("app/core.py", problems[0]["message"],
                      "訊息要寫明哪個檔案被占用")
        self.assertEqual(problems[0]["id"], second,
                         "問題要掛在**被擋住的那張單**上")

        # **journal** 要留下「在等誰」的紀錄（含重疊檔案與擋住它的工單）。
        rows = self._journal("dispatch.shared_file_wait")
        self.assertTrue(rows, "要留下等待的紀錄（journal op dispatch.shared_file_wait）")
        detail = rows[-1]["detail"] or ""
        self.assertIn("app/core.py", detail, "紀錄要寫明重疊的檔案")
        self.assertIn(first, detail + (rows[-1]["target_id"] or ""),
                      "紀錄要寫明是哪張單占用著")

        # **第一張施工完成 → 下一趟第二張就派得出去**（不需人介入）。
        task = self._open_build_task(first)
        self.submit(workflow.BUILD, self.build_payload(),
                    task["assigned_session"], work_id=first)
        self.assertIsNotNone(self._open_build_task(second),
                             "占用者完成後，下一趟就要把第二張派出來")

    def test_different_files_are_dispatched_together(self):
        """共享檔案不重疊 → 兩張單的施工棒**同時**派得出去。"""
        first = self._make_work("甲單", ["app/one.py"])
        second = self._make_work("乙單", ["app/two.py"])
        self.coordinator.tick()
        self.assertIsNotNone(self._open_build_task(first))
        self.assertIsNotNone(self._open_build_task(second),
                             "檔案不重疊 → 不用排隊，兩張一起派")

    def test_a_designer_does_not_block_another_build(self):
        """占用者處於**設計**狀態（非施工）→ 不擋另一張的施工派工。"""
        self._assert_non_build_occupier_does_not_block(workflow.DESIGN)

    def test_an_acceptance_designer_does_not_block_another_build(self):
        """占用者處於**驗收設計**狀態 → 不擋。"""
        self._assert_non_build_occupier_does_not_block(workflow.ACCEPTANCE_DESIGN)

    def test_a_verifier_does_not_block_another_build(self):
        """占用者處於**驗收**狀態 → 不擋（驗收不寫檔案）。"""
        self._assert_non_build_occupier_does_not_block(workflow.VERIFY)

    def test_an_adjudicator_does_not_block_another_build(self):
        """占用者處於**裁決**狀態 → 不擋。"""
        self._assert_non_build_occupier_does_not_block(workflow.ADJUDICATE)

    def _assert_non_build_occupier_does_not_block(self, stage):
        if stage in (workflow.VERIFY, workflow.ADJUDICATE):
            occupier = self._make_work_with_sources("佔用者", ["app/core.py"])
            self._force_state(occupier, stage)
        else:
            occupier = self._make_work("佔用者", ["app/core.py"], state=stage)
        other = self._make_work("另一張", ["app/core.py"], state=workflow.BUILD)
        self.coordinator.tick()
        self.assertIsNotNone(self._open_task_of(occupier, stage),
                             "佔用者那一棒要派得出去")
        self.assertIsNotNone(
            self._open_build_task(other),
            "非施工棒（%s）不寫檔案 → 不該擋另一張的施工派工" % stage,
        )

    def test_the_same_path_written_differently_is_still_blocked(self):
        """`./a.py` 與 `a.py` 正規化後是同一個檔案 → 一樣要擋。"""
        first = self._make_work("甲單", ["./a.py"])
        second = self._make_work("乙單", ["a.py"])
        self.coordinator.tick()
        self.assertIsNotNone(self._open_build_task(first))
        self.assertIsNone(self._open_build_task(second),
                          "路徑寫法不同但正規化後相同 → 視為同一檔案照樣要擋")

    def test_expected_output_paths_are_treated_as_shared_files(self):
        """沒宣告共享檔案、但**預期產出含同一路徑** → 第二張施工派工一樣要擋。"""
        outputs = [{"path": "app/core.py"}]
        first = self._make_work("甲單", [], expected_outputs=outputs)
        second = self._make_work("乙單", [], expected_outputs=outputs)
        self.coordinator.tick()
        self.assertIsNotNone(self._open_build_task(first))
        self.assertIsNone(
            self._open_build_task(second),
            "預期產出裡看起來像路徑的元素也要併入比對 → 一樣要擋",
        )
        problems = self._problems("dispatch.shared_file_multi_writer")
        self.assertTrue(problems, "巡檢也要報出來")
        self.assertIn("app/core.py", problems[0]["message"])


if __name__ == "__main__":
    unittest.main()
