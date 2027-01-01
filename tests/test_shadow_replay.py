"""**影子回放**（完整規劃 8.3a）。

**新守衛上線前先拿歷史交件回放試擋**：只記錄「本來會擋」不真擋，
誤擋為零才啟用（8.3b 的升級流程第 3 步）。

**這個檔守三件事**（§14.6 的 8.3 案例）：
1. 回放報告的筆數正確（總筆數＝餵進去的交件筆數、會被擋筆數正確）。
2. **回放後正本資料庫逐表筆數不變**——回放跑在**副本**上，正本一格都不能動。
3. 依賴當下狀態的守衛（宣告 `needs_state`）→ 報告標「近似」並說明原因。

**為什麼正本一格都不能動**（8.3a 第 1 點寫死）：
候選守衛可能有「登記證據」之類的副作用；回放如果寫進正本，
歷史交件就會被改動 → 回放結果不可信，而且正本已經髒了。
所以**先把資料庫複製一份到暫存檔，全部回放在副本上跑**。

**守衛函式的簽名**比照 `workflow.py` 既有守衛：`guard_fn(conn, work, payload)`
→ `(gaps, data)`；`gaps` 是缺口代碼清單。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import store, workflow  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

#: `rule_pipeline` 是第三期（8.1b）才會建的模組。
#: **不能**用頂層 `from fbf_engine import rule_pipeline`——
#: 模組還沒建的那一瞬間，整個檔案在**收集階段**就爆掉，
#: 連「其餘案例各自紅」都看不到（顆粒度全失）。
#: 改成防護式匯入：每個案例自己先斷言「功能還沒建」，紅的原因清楚指向施工。
try:
    from fbf_engine import rule_pipeline  # noqa: E402
except ImportError:  # pragma: no cover - 第三期施工前都走這裡
    rule_pipeline = None


#: 這個測試專用守衛給的缺口代碼（**不是引擎的缺口代碼**——
#: 它只是候選守衛的「擋人理由」，用來確認回放有把守衛的判斷帶出來）。
DEMO_GAP = "demo.candidate_guard_blocked"


def _make_guard(gap_code=DEMO_GAP):
    """做一支候選守衛。

    **簽名故意寫得寬**（`*args`）：只吃最後一個位置參數當 payload。
    這樣不管實作者用 `guard(conn, work, payload)` 還是別的等價呼叫形狀，
    這個守衛都拿得到 payload → 測試不會因為「呼叫形狀猜錯」紅。

    **擋的判準**用一個**沒有任何交件會有**的欄位 → 這支守衛擋全部
    （回放的交件形狀各異：design 有 solutions、build 有 outputs……
    用「少了 outputs 就擋」這種判準會漏掉 build 那筆）。
    """
    def guard(*args, **kwargs):
        payload = args[-1] if args else kwargs.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        gaps = []
        if not payload.get("always_missing_marker"):
            gaps.append(gap_code)
        return gaps, {}
    return guard


def _pick(report, *names):
    """從報告裡挑一個欄位（容忍同義鍵名）。"""
    if not isinstance(report, dict):
        return None
    for name in names:
        if name in report:
            return report[name]
    return None


def _values_text(report):
    """把報告裡的**值**攤平成文字（不看鍵名）。

    為什麼不看鍵名：鍵名本身可能含「近似」兩個字
    （例如「是否近似」）→ 只看鍵名會把「沒有標近似」誤判成「標了近似」。
    """
    parts = []

    def walk(obj):
        if isinstance(obj, dict):
            for value in obj.values():
                walk(value)
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                walk(value)
        elif isinstance(obj, str):
            parts.append(obj)
        else:
            parts.append(str(obj))

    walk(report)
    return "\n".join(parts)


def _item_gaps(item):
    """被擋清單裡某一筆的缺口代碼（清單或單一字串都收）。"""
    if not isinstance(item, dict):
        return []
    raw = item.get("gaps")
    if raw is None:
        raw = item.get("gap")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(one) for one in raw]
    return [str(raw)]


class ShadowReplayHarness(Harness):
    """共用輔助：造交件、算逐表筆數。"""

    def seed_applied_submissions(self):
        """走三棒 → 造出三筆**過去放行**的交件（`status='applied'`）。

        影子回放撈的就是「`status='applied'` 的交件（過去放行的）」。
        """
        self.make_work()
        self.coordinator.tick()
        self.submit(workflow.DESIGN, self.design_payload(), "ses_thinker")
        self.submit(workflow.ACCEPTANCE_DESIGN, self.acceptance_payload(),
                    "ses_planner")
        self.submit(workflow.BUILD, self.build_payload(), "ses_worker")
        return self.applied_submissions()

    def applied_submissions(self):
        return self.conn.execute(
            "SELECT id, work_id, stage FROM submissions WHERE status = 'applied'"
            " ORDER BY id").fetchall()

    def table_counts(self):
        """**每一張表的筆數**（回放前後要一模一樣）。"""
        names = [row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%'").fetchall()]
        counts = {}
        for name in names:
            counts[name] = self.conn.execute(
                "SELECT COUNT(*) AS n FROM %s" % name).fetchone()["n"]  # noqa: S608  # 理由：表名來自 sqlite_master（引擎內部常數），不是外部輸入
        return counts

    def table_content(self):
        """**每一張表的內容指紋**（不只是筆數——欄位值被改了也要抓得到）。"""
        names = [row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()]
        out = {}
        for name in names:
            rows = self.conn.execute(
                "SELECT * FROM %s ORDER BY rowid" % name).fetchall()  # noqa: S608  # 理由：表名來自 sqlite_master（引擎內部常數），不是外部輸入
            out[name] = [tuple(row) for row in rows]
        return out


class TestShadowReplayReport(ShadowReplayHarness):
    """8.3 案例一：**回放報告筆數正確**。"""

    def test_回放報告筆數正確(self):
        """總筆數＝餵進去的交件筆數；會被擋筆數＝守衛擋下的筆數。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()
        submissions = self.applied_submissions()
        self.assertEqual(len(submissions), 3, "測試前提不對：交件不是三筆")

        # **守衛擋全部**（design／acceptance_design／build 三筆都沒有 outputs）。
        report = rule_pipeline.shadow_replay(self.conn, _make_guard())
        total = _pick(report, "total", "total_count", "totals")
        blocked = _pick(report, "blocked", "blocked_count", "would_block",
                        "blocked_count_total")
        self.assertEqual(total, len(submissions),
                         "總筆數要等於餵進去的交件筆數")
        self.assertEqual(blocked, len(submissions),
                         "會被擋的筆數要等於守衛擋下的筆數")

        items = _pick(report, "blocked_items", "items", "blocked_list",
                      "blocked_submissions", "would_block_items")
        self.assertIsNotNone(items, "報告要有被擋清單")
        self.assertEqual(len(items), len(submissions),
                         "被擋清單的筆數要等於會被擋的筆數")

        # **清單裡每一筆都要說得出：交件編號／工單／階段／缺口代碼**。
        by_id = {row["id"]: row for row in submissions}
        for item in items:
            self.assertIn("submission_id", item, "被擋清單要帶交件編號")
            self.assertIn("work_id", item, "被擋清單要帶工單")
            self.assertIn("stage", item, "被擋清單要帶階段")
            self.assertIn(DEMO_GAP, _item_gaps(item),
                          "被擋清單要帶守衛給的缺口代碼")
            source = by_id.get(item["submission_id"])
            self.assertIsNotNone(source, "被擋清單的交件編號要真的存在")
            self.assertEqual(item["work_id"], source["work_id"])
            self.assertEqual(item["stage"], source["stage"])

    def test_守衛不擋的時候被擋筆數是零(self):
        """合法交件不該被擋——擋了就代表候選守衛抓錯人。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()

        def pass_guard(*args, **kwargs):
            """一支「不擋」的守衛。"""
            return [], {}
        report = rule_pipeline.shadow_replay(self.conn, pass_guard)
        total = _pick(report, "total", "total_count", "totals")
        blocked = _pick(report, "blocked", "blocked_count", "would_block")
        self.assertEqual(total, 3)
        self.assertEqual(blocked, 0, "沒有擋任何筆")


class TestShadowReplayKeepsTheOriginalClean(ShadowReplayHarness):
    """8.3 案例二（**重點案例**）：**回放後正本逐表筆數不變**。"""

    def test_回放後正本逐表筆數不變(self):
        """回放跑在**副本**上：正本每一張表的筆數跑完前後完全一樣。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()
        before = self.table_counts()

        # 這支守衛**會寫資料**（模擬「守衛有登記證據之類的副作用」）。
        # 副作用要落在副本上 → 正本不該多任何一列。
        def writing_guard(conn, work, payload):
            store.journal(conn, "shadow_replay.demo", work["id"], actor="test",
                          detail={"note": "測試：守衛有副作用"})
            return [DEMO_GAP], {}

        report = rule_pipeline.shadow_replay(self.conn, writing_guard)
        self.assertIsNotNone(report)
        after = self.table_counts()
        self.assertEqual(before, after,
                         "回放後正本資料庫的筆數變了——回放必須跑在副本上")

    def test_回放不會把正本的交件狀態改掉(self):
        """回放不准在正本上動交件（那會讓「歷史交件」這份資產失真）。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()
        before = [dict(row) for row in self.conn.execute(
            "SELECT id, status, gaps FROM submissions ORDER BY id").fetchall()]
        rule_pipeline.shadow_replay(self.conn, _make_guard())
        after = [dict(row) for row in self.conn.execute(
            "SELECT id, status, gaps FROM submissions ORDER BY id").fetchall()]
        self.assertEqual(before, after, "回放改到正本的交件了")

    def test_回放後正本內容一字不差(self):
        """**內容**也要一模一樣（不只是筆數）。

        2027-01-01 稽核補的洞：只比筆數 → `UPDATE ... SET status` 照樣過關。
        **例外**：§10.9.11 要求的「誤擋後候選狀態要變」是**刻意**的寫入
        （回放的守衛沒有 `candidate_id` → 這裡不該有任何寫入）。
        """
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()
        before = self.table_content()
        rule_pipeline.shadow_replay(self.conn, _make_guard())
        after = self.table_content()
        self.assertEqual(before, after,
                         "回放後正本的**內容**變了（不只是筆數）")


class TestShadowReplayApproximation(ShadowReplayHarness):
    """8.3 案例三：**需狀態的守衛標「近似」**。"""

    def test_需狀態的守衛標近似並說明原因(self):
        """`needs_state` 為真 → 報告標「近似」並說明原因（不要用猜的）。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()
        guard = _make_guard()
        guard.needs_state = True
        report = rule_pipeline.shadow_replay(self.conn, guard)
        flag = _pick(report, "approximate", "is_approximate", "approx")
        text = _values_text(report)
        self.assertTrue(bool(flag) or "近似" in text,
                        "依賴當下狀態的守衛 → 回放報告必須標「近似」")
        reason = _pick(report, "approximate_reason", "reason", "note",
                       "approximation_reason")
        self.assertTrue((reason or "").strip(),
                        "標了近似就要說明原因（為什麼是近似）")

    def test_不需狀態的守衛不標近似(self):
        """`needs_state` 未宣告或為假 → **不標**近似（完整回放）。"""
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()
        report = rule_pipeline.shadow_replay(self.conn, _make_guard())
        flag = _pick(report, "approximate", "is_approximate", "approx")
        self.assertFalse(bool(flag),
                         "只看交件內容的守衛可以完整回放，不該標近似")
        self.assertNotIn("近似", _values_text(report),
                         "不需狀態的守衛，回放報告不該出現「近似」")


class TestShadowReplayStageFilter(ShadowReplayHarness):
    """`stage` 參數：只回放某一棒的交件（8.3a 的簽名第三個參數）。"""

    def test_指定階段只回放那一棒(self):
        self.assertIsNotNone(rule_pipeline, "rule_pipeline 還沒建立")
        self.seed_applied_submissions()
        report = rule_pipeline.shadow_replay(self.conn, _make_guard(),
                                             stage=workflow.BUILD)
        total = _pick(report, "total", "total_count", "totals")
        blocked = _pick(report, "blocked", "blocked_count", "would_block")
        self.assertEqual(total, 1, "只回放 build 棒 → 只有一筆")
        self.assertEqual(blocked, 1)


class TestShadowReplayGapContract(unittest.TestCase):
    """**缺口代碼三件套**（§14.7 通用條款）：常數 ＋ 說明文字。"""

    def test_每個缺口代碼都有常數跟說明文字(self):
        """新缺口代碼要齊三件套：`workflow.py` 定義常數、`GAP_HINTS` 加說明。"""
        missing = []
        for name, value in vars(workflow).items():
            if not name.startswith("GAP_") or not isinstance(value, str):
                continue
            if "." not in value:
                continue
            if not (workflow.GAP_HINTS.get(value) or "").strip():
                missing.append(value)
        self.assertEqual(missing, [], "有缺口代碼沒有說明文字")


if __name__ == "__main__":
    unittest.main()
