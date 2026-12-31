"""**7.2 結案後提示詞改寫：逐項問，不問是非題**（2026-12-31 完整規劃 7.2a）。

**這組測試守什麼**：結案後那棒如果還是問三個是非題（「要不要改善引擎？」），
代理就會挑最不負責任的答案填（通常全不要），復盤變成儀式。

所以提示詞的結構寫死：**證據表 → 歷輪未處理 → 逐項問 → 三類產出格式 → 宣告不要**。
少了任何一段，代理就少了指引——這不是風格問題，是復盤品質問題。

**這個檔守五件事**：
1. 證據編號行要真的在提示詞裡（代理要能引用編號，6.3 的引用守衛才收得住）。
2. 歷輪未處理的建議要**逐筆**列出（防重複提同一件事）。
3. 逐項指示的關鍵句在（逐項、引用編號、否決也要記錄）。
4. 三類產出的欄位格式與 `user_words` 的說明在（代理才知道怎麼交）。
5. 沒有證據包時提示詞**不會炸**，而且明講本輪沒資料。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest

from fbf_engine import engine, project, store, workflow


def _pack(project_code, with_history=True):
    """造一份證據包（含 E16 歷輪未處理清單）。"""
    items = [
        {"id": "E1", "title": "本輪工單數", "value": 3},
        {"id": "E2", "title": "退件次數", "value": 1},
    ]
    if with_history:
        items.append({
            "id": "E16", "title": "歷輪未處理建議",
            "value": {"open_items": [
                {"id": "EI-1", "kind": "mcp_improvements",
                 "target": "engine.prompts", "created_at": "2026-12-30T10:00:00"},
                {"id": "EI-2", "kind": "skill_improvements",
                 "target": "sk.build", "created_at": "2026-12-30T11:00:00"},
            ]},
        })
    return {"project_code": project_code, "items": items}


class PostClosePromptTest(unittest.TestCase):
    """結案後提示詞的結構。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-pcr-prompt-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.coordinator = engine.Coordinator(self.tmp)
        self.addCleanup(self.coordinator.close)
        self.conn = self.coordinator.conn
        self.code = project.current_code(self.conn)

    def _prompt(self, pack):
        return self.coordinator._post_close_prompt(1, "T-001", pack)

    def test_evidence_rows_are_in_prompt(self):
        """證據編號行要在提示詞裡——代理要能引用編號。"""
        text = self._prompt(_pack(self.code))
        self.assertIn("E1", text)
        self.assertIn("E2", text)
        self.assertIn("本輪證據", text)

    def test_evidence_summary_has_title_and_value(self):
        """證據行要帶標題與數值，不能只有編號。"""
        text = self._prompt(_pack(self.code))
        self.assertIn("本輪工單數", text)
        self.assertIn("退件次數", text)

    def test_history_is_listed_item_by_item(self):
        """歷輪未處理的建議要逐筆列出（防重複提）。"""
        text = self._prompt(_pack(self.code))
        self.assertIn("歷輪未處理的建議", text)
        self.assertIn("EI-1", text)
        self.assertIn("EI-2", text)
        self.assertIn("engine.prompts", text)

    def test_empty_history_says_none(self):
        """沒有歷輪建議時要明講「沒有」，不准假裝有。"""
        text = self._prompt(_pack(self.code, with_history=False))
        self.assertIn("歷輪未處理的建議", text)
        self.assertIn("（沒有）", text)

    def test_item_by_item_instructions_present(self):
        """逐項指示的關鍵句在。"""
        text = self._prompt(_pack(self.code))
        self.assertIn("逐項", text)
        self.assertIn("引用哪個證據編號", text)
        self.assertIn("否決", text)

    def test_three_output_shapes_present(self):
        """三類產出的欄位格式要寫出來。"""
        text = self._prompt(_pack(self.code))
        for key in workflow.PCR_ANSWERS:
            self.assertIn(key, text)
        self.assertIn("user_words", text)
        self.assertIn("declined", text)
        self.assertIn("rejected", text)

    def test_no_pack_does_not_crash(self):
        """沒有證據包也不能炸——而且要明講本輪沒資料。"""
        text = self._prompt(None)
        self.assertIn("本輪沒有證據資料", text)

    def test_prompt_is_json_free_of_placeholders(self):
        """提示詞不該帶著未填的佔位符出去。"""
        text = self._prompt(_pack(self.code))
        self.assertNotIn("TODO", text)
        self.assertNotIn("{{", text)

    def test_review_pack_json_shape(self):
        """證據包存進資料庫時要能被讀回來（回報時的引用守衛靠它）。"""
        pack = _pack(self.code)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO post_close_reviews(id,state,version,answers,evidence_pack,"
                " created_at,updated_at) VALUES(?,?,1,'{}',?,?,?)",
                (project.post_close_id(self.conn), workflow.PCR_ASKED,
                 json.dumps(pack, ensure_ascii=False), store.now(), store.now()))
        row = self.conn.execute(
            "SELECT evidence_pack FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()
        restored = json.loads(row["evidence_pack"])
        self.assertEqual(["E1", "E2", "E16"],
                         [item["id"] for item in restored["items"]])


if __name__ == "__main__":
    unittest.main()
