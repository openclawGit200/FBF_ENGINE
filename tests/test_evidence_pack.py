"""**6.2 證據包**（2026-12-31 完整規劃 6.2a）。

**這組測試守什麼**：結案後的建議憑印象就會變空話。
引擎先從資料庫把證據算出來，每一項有編號、有定義、有分母。
**沒有證據的建議守衛退回**（6.3a）——所以證據包的數值要對。

**三條硬規則**（測試都釘住）：

1. **分母要寫清楚**：每個比率型項目都帶「分母是什麼」。
2. **樣本門檻**：分母小於 5 一律標「樣本不足，不下結論」。
3. **覆寫表要標近似**：`works`／`checks` 只留最新狀態 →
   用它們算出來的是現況快照，`approximate` 標真、註明「非歷史總量」。
"""
import json
import shutil
import tempfile
import unittest

from fbf_engine import evidence_pack, project, store


def _item(pack, code):
    for item in pack["items"]:
        if item["id"] == code:
            return item
    raise AssertionError("證據包沒有 %s" % code)


class EvidencePack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-evidence-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.conn = store.connect(self.tmp)
        store.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.code = project.current_code(self.conn)
        self._seed_requirement()
        self._seed_works()

    def _seed_requirement(self):
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO requirements(id,text,success_criterion,confirmed_at,created_at)"
                " VALUES('R-001','做東西','做出來',?,?)",
                (store.now(), store.now()))

    def _seed_works(self):
        """六張工單（分母要 ≥ 5 才不下結論）。"""
        with store.tx(self.conn):
            for index in range(6):
                work_id = "W-%03d" % (index + 1)
                self.conn.execute(
                    "INSERT INTO works(id,title,requirement_id,state,project_code,"
                    " skill,rework_count,rework_type,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (work_id, "標題%d" % index, "R-001", "closed", self.code,
                     "技能A" if index % 2 == 0 else None,
                     index % 2, "施工錯" if index % 2 else None,
                     store.now(), store.now()))

    def _seed_rejections(self):
        """五筆退件（E1/E2/E3 的分母）。"""
        with store.tx(self.conn):
            for _index in range(5):
                self.conn.execute(
                    "INSERT INTO rejection_log(target_kind,target_id,stage,role,"
                    " gaps,fields,reason,project_code,created_at)"
                    " VALUES('work','W-001','design','PLANNER',?,?,?,?,?)",
                    (json.dumps(["check.field_missing", "check.evidence_missing"]),
                     json.dumps(["checks"]), "少東西", self.code, store.now()))

    def _seed_submissions(self):
        with store.tx(self.conn):
            for index in range(5):
                status = "applied" if index < 3 else "rejected"
                self.conn.execute(
                    "INSERT INTO submissions(id,task_id,work_id,expected_version,"
                    " session_id,stage,payload,status,gaps,project_code,"
                    " created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("S-%06d" % index, "T-%d" % index, "W-001", 1, "sess", "design",
                     "{}", status, "[]", self.code, store.now(), store.now()))

    def _seed_checks_and_results(self):
        with store.tx(self.conn):
            for index in range(6):
                check_id = "AC-%02d" % (index + 1)
                layer = "logic" if index < 3 else "chain"
                self.conn.execute(
                    "INSERT INTO checks(work_id,id,requirement_id,method,required,"
                    " execution_kind,layer,created_at)"
                    " VALUES('W-001',?,'R-001','跑測試',1,'test',?,?)",
                    (check_id, layer, store.now()))
                self.conn.execute(
                    "INSERT INTO results(work_id,check_id,round,status,reason,"
                    " evidence_id,project_code,created_at)"
                    " VALUES('W-001',?,1,?,?,NULL,?,?)",
                    (check_id, "PASS" if index < 4 else "FAIL", "結果",
                     self.code, store.now()))

    # ------------------------------------------------------------ 形狀

    def test_pack_has_all_items_with_fixed_order(self):
        """證據包逐項齊全、編號順序固定。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        codes = evidence_pack.pack_ids(pack)
        self.assertEqual("E1", codes[0])
        self.assertEqual("E23", codes[-1])
        self.assertEqual(23, len(codes))
        for item in pack["items"]:
            for key in ("id", "title", "definition", "value",
                        "sample_size", "approximate", "note"):
                self.assertIn(key, item, item.get("id"))

    def test_every_ratio_has_denominator_definition(self):
        """比率型項目都要寫明分母。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        for code in ("E1", "E2", "E4", "E5", "E6", "E9", "E10", "E15"):
            item = _item(pack, code)
            self.assertIn("分母", item["definition"], code)

    def test_small_sample_is_marked(self):
        """分母小於 5 要標「樣本不足，不下結論」。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        self.assertIn("樣本不足", _item(pack, "E1")["note"])

    def test_snapshot_items_are_approximate(self):
        """覆寫表算出來的項目要標近似。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        for code in ("E5", "E7", "E9", "E10", "E15"):
            item = _item(pack, code)
            self.assertTrue(item["approximate"], code)
            self.assertIn("現況快照", item["note"], code)

    def test_accumulated_items_are_not_approximate(self):
        """用累積紀錄的項目不標近似。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        for code in ("E1", "E2", "E3", "E4"):
            self.assertFalse(_item(pack, code)["approximate"], code)

    # ------------------------------------------------------------ 逐項數值

    def test_e1_counts_gaps(self):
        """E1 退件缺口分佈：一筆退件多個缺口各計一次。"""
        self._seed_rejections()
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        item = _item(pack, "E1")
        counts = {entry["name"]: entry["count"] for entry in item["value"]}
        self.assertEqual(5, counts["check.field_missing"])
        self.assertEqual(5, counts["check.evidence_missing"])
        self.assertEqual(5, item["sample_size"])
        self.assertNotIn("樣本不足", item["note"])

    def test_e2_counts_fields(self):
        """E2 退件欄位分佈。"""
        self._seed_rejections()
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        item = _item(pack, "E2")
        counts = {entry["name"]: entry["count"] for entry in item["value"]}
        self.assertEqual(5, counts["checks"])

    def test_e3_by_stage_and_role(self):
        """E3 退件按階段與角色。"""
        self._seed_rejections()
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        value = _item(pack, "E3")["value"]
        stages = {entry["name"]: entry["count"] for entry in value["by_stage"]}
        roles = {entry["name"]: entry["count"] for entry in value["by_role"]}
        self.assertEqual(5, stages["design"])
        self.assertEqual(5, roles["PLANNER"])

    def test_e4_first_pass_rate(self):
        """E4 一次交件通過率：applied 除以總數，並列各狀態筆數。"""
        self._seed_submissions()
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        value = _item(pack, "E4")["value"]
        self.assertEqual(5, _item(pack, "E4")["sample_size"])
        self.assertEqual(3, value["passed"])
        self.assertAlmostEqual(0.6, value["rate"], places=3)
        self.assertEqual(2, value["by_status"]["rejected"])

    def test_e5_layer_distribution(self):
        """E5 條款三層分佈。"""
        self._seed_checks_and_results()
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        counts = {entry["name"]: entry["count"] for entry in _item(pack, "E5")["value"]}
        self.assertEqual(3, counts["logic"])
        self.assertEqual(3, counts["chain"])

    def test_e6_pass_rate_by_layer(self):
        """E6 驗收通過率按層。"""
        self._seed_checks_and_results()
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        value = _item(pack, "E6")["value"]
        by_layer = {entry["layer"]: entry for entry in value}
        self.assertEqual(3, by_layer["logic"]["passed"])
        self.assertEqual(3, by_layer["logic"]["total"])
        self.assertEqual(1, by_layer["chain"]["passed"])

    def test_e9_rework(self):
        """E9 重工次數與類型。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        value = _item(pack, "E9")["value"]
        self.assertEqual(3, value["total_rework"])

    def test_e15_by_skill(self):
        """E15 技能使用：技能為空的工單單獨一組。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        value = _item(pack, "E15")["value"]
        by_skill = {entry["skill"]: entry for entry in value}
        self.assertEqual(3, by_skill["技能A"]["works"])
        self.assertEqual(3, by_skill["（未指定）"]["works"])

    def test_e16_lists_open_items(self):
        """E16 歷輪建議：`status='open'` 的逐筆列。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO engine_improvements(review_id,target,suggestion,reason,"
                " status,created_at) VALUES('PRJ-1','引擎','加個守衛','理由','open',?)",
                (store.now(),))
            self.conn.execute(
                "INSERT INTO skill_improvements(review_id,skill,target,suggestion,"
                " reason,status,created_at)"
                " VALUES('PRJ-1','SK','段','改寫','理由','done',?)",
                (store.now(),))
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        value = _item(pack, "E16")["value"]
        self.assertEqual(1, len(value["open_items"]))
        self.assertIn("引擎", value["open_items"][0]["target"])

    def test_e19_and_e21_from_error_cleanups(self):
        """E19/E21 讀錯誤清除紀錄。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO error_cleanups(work_id,project_code,pattern,search_terms,"
                " search_scope,found_count,cleaned_count,kept_count,judgments,"
                " rule_location,comment_removed_count,comment_before,comment_after,"
                " residual_count,created_at)"
                " VALUES('W-001',?,'定時器錯誤','[\"setTimeout\"]','全庫',10,8,2,"
                "'[]','workflow.py:guard',3,100,97,0,?)",
                (self.code, store.now()))
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        e19 = _item(pack, "E19")["value"]
        self.assertEqual(10, e19["found"])
        self.assertEqual(8, e19["cleaned"])
        self.assertEqual(0, e19["residual"])
        e21 = _item(pack, "E21")["value"]
        self.assertEqual(3, e21["removed"])
        self.assertEqual(100, e21["before"])
        self.assertEqual(97, e21["after"])

    # ------------------------------------------------------------ 分輪

    def test_old_rows_without_project_code_are_estimated(self):
        """舊列（`project_code` 空）用時間區間切，並標推估筆數。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO rejection_log(target_kind,target_id,stage,role,gaps,"
                " fields,reason,created_at)"
                " VALUES('work','W-001','design','PLANNER','[\"x.y\"]','[\"f\"]','',?)",
                (store.now(),))
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        item = _item(pack, "E1")
        self.assertIn("時間區間推估", item["note"])
        counts = {entry["name"]: entry["count"] for entry in item["value"]}
        self.assertEqual(1, counts["x.y"])

    def test_rows_outside_the_window_do_not_leak_in(self):
        """**時間區間外的舊列不准混進本輪**。

        `AND` 的優先度比 `OR` 高——括號少一對，
        「所有 NULL 的列」就會全部洩漏進本輪。
        """
        with store.tx(self.conn):
            # 一筆 NULL project_code、日期在**本輪之前**的舊列。
            self.conn.execute(
                "INSERT INTO project_codes(code,seq,state,reason,created_at)"
                " VALUES('PRJ-OLD',1,'closed','舊輪','2000-01-01')")
            self.conn.execute(
                "INSERT INTO rejection_log(target_kind,target_id,stage,role,gaps,"
                " fields,reason,project_code,created_at)"
                " VALUES('work','W-999','design','PLANNER','[\"ancient.gap\"]',"
                "'[\"f\"]','',NULL,'2000-06-01')")
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        counts = {entry["name"]: entry["count"] for entry in _item(pack, "E1")["value"]}
        self.assertNotIn("ancient.gap", counts,
                         "窗口外的舊列洩漏進本輪了")

    def test_e22_handles_real_tasks_and_submissions(self):
        """E22 要能處理真的有派工與結案交件的資料（時間差是字串，要解析）。"""
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, stage, status, created_at, updated_at)"
                " VALUES('T-100','W-001','build','done',?,?)",
                ("2026-01-01T10:00:00", "2026-01-01T10:00:00"))
            self.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, expected_version,"
                " session_id, stage, payload, status, gaps, project_code,"
                " created_at, updated_at)"
                " VALUES('S-900','T-100','W-001',1,'s','build','{}','applied','[]',?,"
                "'2026-01-01T10:30:00','2026-01-01T10:30:00')",
                (self.code,))
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        item = _item(pack, "E22")
        self.assertNotIn("失敗", item["note"])
        groups = item["value"]
        self.assertTrue(groups)
        rounds = groups[0]["rounds"]
        self.assertTrue(rounds)
        self.assertEqual(1800.0, rounds[0]["avg_duration"])

    def test_summary_is_one_line_per_item(self):
        """摘要表每項一行（帶進提示詞的是這段）。"""
        pack = evidence_pack.build_evidence_pack(self.conn, self.code)
        summary = evidence_pack.pack_summary(pack)
        lines = [line for line in summary.split("\n") if line.strip()]
        self.assertEqual(23, len(lines))
        self.assertTrue(lines[0].startswith("E1 "))

    def test_old_db_opens_without_crash(self):
        """舊資料庫開新版不炸，證據包照樣產得出來。"""
        old = tempfile.mkdtemp(prefix="fbf-evidence-old-")
        self.addCleanup(shutil.rmtree, old, ignore_errors=True)
        old_conn = store.connect(old)
        old_conn.executescript(store.SCHEMA)
        old_conn.execute(
            "INSERT INTO requirements(id,text,success_criterion,created_at)"
            " VALUES('R-1','舊','做出來',?)", (store.now(),))
        old_conn.execute(
            "INSERT INTO works(id,title,requirement_id,state,created_at,updated_at)"
            " VALUES('W-1','舊','R-1','closed',?,?)",
            (store.now(), store.now()))
        old_conn.commit()
        old_conn.close()

        fresh = store.connect(old)
        self.addCleanup(fresh.close)
        store.init_db(fresh)
        pack = evidence_pack.build_evidence_pack(fresh, fresh.execute(
            "SELECT value FROM settings WHERE key='project_code'").fetchone()["value"])
        self.assertEqual(23, len(pack["items"]))


if __name__ == "__main__":
    unittest.main()
