"""**驗收綁修補指紋**（2026-12-31 完整規劃 §10.9.6）。

**為什麼要有這個檔**：
驗收結論綁定**被驗的那份修補內容**——驗收後檔案又被改，結論自動失效，
必須重驗（不准「順手修一下」再結案）。
而且**施工者與驗收者必須是不同的人**：換工作階段不算換人。

**這個檔守四件事**：

1. **指紋由引擎算**：驗收套用時算一次，寫進本輪**每一列**驗收結果，
   同一輪全部同一個值；交件者自填的指紋**一律忽略**。
2. **`verify.patch_changed`**：驗收後產出被改（或被刪）→ 裁決結案被退；
   重新驗收一輪後就放行。
3. **舊結果指紋為空不擋**；**產出清單為空的工單不適用**。
4. **`verify.same_actor`**：施工者與驗收者是同一個人（角色＋簡稱相同）→ 退件。

**紅燈怎麼來的**：沒有守衛 → 驗收後改了產出照样結案（結論早就失效了）。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import HANDOFF, Harness  # noqa: E402


class PatchFingerprintHarness(Harness):
    """共用輔助：把工單走到驗收／裁決。"""

    def _to_verify(self, checks=1):
        """走到驗收棒（驗收已套用、裁決棒還沒交）。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self._acceptance_payload(checks),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        self.submit(workflow.VERIFY, self._verify_payload(checks), "ses_thinker")

    def _acceptance_payload(self, checks=1):
        payload = self.acceptance_payload()
        for index in range(2, checks + 1):
            payload["checks"].append({
                "id": "AC-%02d" % index, "requirement_id": "R-001",
                "method": "跑測試", "scope": "全部", "threshold": "100%",
                "evidence": "out.txt", "required": True,
                "execution_kind": "test"})
        return payload

    def _verify_payload(self, checks=1, **over):
        payload = self.verify_payload()
        path = os.path.join(self.tmp, "out.txt")
        size, digest = store.file_fingerprint(path)
        for index in range(2, checks + 1):
            payload["results"].append({
                "id": "AC-%02d" % index, "status": "PASS", "reason": "符合",
                "evidence": {"path": "out.txt", "size": size, "sha256": digest}})
        payload.update(over)
        return payload

    # ------------------------------------------------------------ 產出檔案

    def _output_path(self):
        return os.path.join(self.tmp, "out.txt")

    def _rewrite_output(self, text="改了產出"):
        with open(self._output_path(), "w", encoding="utf-8") as fh:
            fh.write(text)

    def _delete_output(self):
        os.remove(self._output_path())

    # ------------------------------------------------------------ 交件

    def _close(self):
        payload = {"action": "close", "close_reason": "驗收已通過",
                   "handoff": HANDOFF}
        return self.submit(workflow.ADJUDICATE, payload, "ses_planner")

    def _last_gaps(self):
        row = self.conn.execute(
            "SELECT gaps FROM submissions WHERE status = 'rejected'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["gaps"] or "[]") if row else []

    def _submit_stage(self, stage, payload, work_id="W-001"):
        """用**那一棒自己的席位**交件（不要硬寫 session id）。"""
        task = self.open_task(work_id, stage)
        self.assertIsNotNone(task, "找不到 %s 階段的待辦" % stage)
        # **每筆提交要用不同的 message_id**（比照 `Harness.submit`）：
        # 沒帶 message_id 會被既有的回執守衛（`receipt.message_id_missing`）擋下——
        # 那條是回執核對的老規則（規格第 7 節），跟本檔要驗的修補指紋無關。
        self._message_counter += 1
        result = self.coordinator.submit_work(
            task["id"], work_id, self.version(work_id), task["assigned_session"],
            stage, payload, "msg-%04d" % self._message_counter)
        self.coordinator.tick()
        return result

    def _rework_and_reverify(self):
        """走一次重工支線 → 重新驗收一輪（round +1）。"""
        payload = {"action": "rework", "rework_reason": "產出被改過了，要重驗",
                   "rework_type": workflow.REWORK_TYPE_BUILD, "handoff": HANDOFF}
        self.submit(workflow.ADJUDICATE, payload, "ses_planner")
        self._submit_rework_design("重做一次")
        self._submit_stage(workflow.REWORK_BUILD, self.build_payload())
        self._submit_stage(workflow.VERIFY, self.verify_payload())


class PatchFingerprintApiTest(PatchFingerprintHarness):
    """**引擎要自己算指紋**（交件者不填）。"""

    def test_the_engine_has_a_fingerprint_function(self):
        """`workflow.patch_fingerprint(conn, project_root, work)` 要存在。"""
        self.assertTrue(
            hasattr(workflow, "patch_fingerprint"),
            "引擎要自己算修補指紋（規格 10.9.6：workflow.patch_fingerprint）",
        )
        self.assertTrue(callable(workflow.patch_fingerprint))

    def test_the_column_exists(self):
        """`results.patch_fingerprint` 要在（可空）。"""
        columns = {row["name"] for row in self.conn.execute(
            "PRAGMA table_info(results)")}
        self.assertIn("patch_fingerprint", columns,
                      "results 表少了 patch_fingerprint 欄位")


class PatchFingerprintTest(PatchFingerprintHarness):
    """**守衛本體**：驗收結論綁住被驗的那份內容。"""

    def test_every_result_row_of_the_round_carries_the_same_fingerprint(self):
        """驗收套用後，本輪**每列**結果都有指紋，而且**同一個值**。"""
        self._to_verify(checks=2)
        rows = self.conn.execute(
            "SELECT check_id, round, patch_fingerprint FROM results"
            " WHERE work_id = 'W-001'").fetchall()
        self.assertEqual(2, len(rows), "兩條條款就要有兩列結果")
        values = {row["patch_fingerprint"] for row in rows}
        self.assertEqual(1, len(values), "同一輪的指紋要是一樣的")
        value = rows[0]["patch_fingerprint"]
        self.assertTrue(value, "指紋不能是空的")
        self.assertRegex(value, r"[0-9a-f]{64}",
                         "指紋是整份文字的 sha256（64 個十六進位字元）")

    def test_the_stored_fingerprint_is_the_one_the_engine_computes(self):
        """落表的值＝引擎算的值（不是別人塞的）。"""
        self._to_verify()
        work = workflow.load_work(self.conn, "W-001")
        expected = workflow.patch_fingerprint(self.conn, self.tmp, work)
        row = self.conn.execute(
            "SELECT patch_fingerprint FROM results WHERE work_id = 'W-001'"
        ).fetchone()
        self.assertEqual(expected, row["patch_fingerprint"])

    def test_the_close_passes_when_nothing_changed(self):
        """產出沒被改 → 裁決結案照常通過。"""
        self._to_verify()
        _, report = self._close()
        self.assertTrue(report["applied"], report)
        self.assertNotIn("verify.patch_changed", self._last_gaps())

    def test_a_changed_output_blocks_the_close(self):
        """驗收後改了產出檔案 → 裁決結案被退（`verify.patch_changed`）。"""
        self._to_verify()
        self._rewrite_output("驗收後又順手改了一下")
        _, report = self._close()
        self.assertTrue(report["rejected"], report)
        self.assertIn("verify.patch_changed", self._last_gaps())

    def test_a_deleted_output_blocks_the_close(self):
        """驗收後**刪掉**產出檔案 → 一樣被退。"""
        self._to_verify()
        self._delete_output()
        _, report = self._close()
        self.assertTrue(report["rejected"], report)
        self.assertIn("verify.patch_changed", self._last_gaps())

    def test_reverifying_makes_the_close_pass_again(self):
        """重新驗收一輪 → 結論重新有效 → 結案通過。"""
        self._to_verify()
        self._rewrite_output("驗收後又順手改了一下")
        _, report = self._close()
        self.assertTrue(report["rejected"],
                        "驗收後改了產出 → 結案要先被擋下來")
        self._rework_and_reverify()
        _, report = self._close()
        self.assertTrue(report["applied"], report)

    def test_an_old_result_without_a_fingerprint_does_not_block(self):
        """舊結果指紋為空 → 這條守衛不追溯、不擋。"""
        self._to_verify()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE results SET patch_fingerprint = NULL WHERE work_id = 'W-001'")
        _, report = self._close()
        self.assertTrue(report["applied"], report)

    def test_a_work_without_outputs_is_out_of_scope(self):
        """產出清單是空的工單 → 指紋是空字串 → 本守衛不適用。"""
        self._to_verify()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET build_result = ? WHERE id = 'W-001'",
                (json.dumps({"done": ["做了"], "unfinished": [],
                             "selfcheck": "跑過測試", "outputs": []},
                            ensure_ascii=False),))
        _, report = self._close()
        self.assertTrue(report["applied"], report)

    def test_a_self_filled_fingerprint_is_ignored(self):
        """交件自填指紋 → 忽略，落表的是引擎算的值。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        payload = self.verify_payload(patch_fingerprint="0" * 64)
        self.submit(workflow.VERIFY, payload, "ses_thinker")
        row = self.conn.execute(
            "SELECT patch_fingerprint FROM results WHERE work_id = 'W-001'"
        ).fetchone()
        self.assertNotEqual("0" * 64, row["patch_fingerprint"],
                            "交件者自填的指紋不准落表")
        work = workflow.load_work(self.conn, "W-001")
        self.assertEqual(workflow.patch_fingerprint(self.conn, self.tmp, work),
                         row["patch_fingerprint"],
                         "落表的要是引擎自己算的指紋")


class SameActorTest(PatchFingerprintHarness):
    """**施工者與驗收者要是不同的人**（換工作階段不算換人）。"""

    def test_the_builder_cannot_verify_their_own_work(self):
        """施工者與驗收者同一個人（角色＋簡稱相同）→ 退件 `verify.same_actor`。"""
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        # **把驗收棒交給施工者那個人**（工作階段不同、同一個人）。
        task = self.open_task(stage=workflow.VERIFY)
        self.assertIsNotNone(task)
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE tasks SET assigned_session = ? WHERE id = ?",
                ("ses_worker", task["id"]))
        _, report = self.submit(workflow.VERIFY, self.verify_payload(), "ses_worker")
        self.assertTrue(report["rejected"], report)
        self.assertIn("verify.same_actor", self._last_gaps())

    def test_another_person_can_verify(self):
        """不同人驗收 → 通過。"""
        self._to_verify()
        gaps = self._last_gaps()
        self.assertNotIn("verify.same_actor", gaps,
                         "不同人驗收不該被這條守衛擋")
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE stage = ? AND work_id = 'W-001'",
            (workflow.VERIFY,)).fetchone()
        self.assertEqual("done", row["status"], "驗收棒要收掉")


if __name__ == "__main__":
    unittest.main()
