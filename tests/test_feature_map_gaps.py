"""**功能地圖的缺漏補測**（2026-12-31 完整規劃 §10.4b–10.4e 實作稽核）。

**這組測試守什麼**：§10.4 的功能地圖與維護迴圈「66 個案例全綠」，
但唯讀稽核抓出 **13 個缺漏**——測試綠了，規格寫死的行為卻沒實作。
這組測試把那些行為寫成**可觀察的斷言**：
守衛沒擋、停派沒生效、跨輪污染、提示詞被截……
每一條缺漏都該紅；實作者把規格補上就轉綠。

**這組測試不准做的事**：
- 不准放寬斷言來消紅燈（紅燈的理由必須是「缺漏真的存在」）。
- 不准修改 `fbf_engine/` 的任何實作——這些案例只負責讓缺漏**現形**。
- 沙盤沿用 `tests/test_feature_map.py` 的 `FeatureMapHarness`
  （席位、地圖列的種法、兩波派工的驅動方式都��那一份），
  不重造一套。

**13 條缺漏對照**（見各測試類別的 docstring）：
1. 退件上限「停派」失效 → 無限重派迴圈。
2. 第一波一棒都沒派出去時，第二波維護棒照樣被派。
3. 人的出口（宣告跳過維護）沒有任何 CLI／MCP 入口。
4. 健康檢查與看板沒按 `project_code` 過濾 → 跨輪污染。
5. `outcome` 留空被當成合法值。
6. `outcome='clean'` 帶非空 `changed_files` 被接受。
7. 掃描提示詞的「全文帶入」被截斷。
8. 盤點棒（地圖為空）的 `drift='changed'` 沒有守衛強制。
9. 兩個新缺口代碼沒做三件套（常數／`GAP_HINTS`／觸發處）。
10. 「同一時間只准一次維護」用 settings 鍵代理，規格寫死的查詢是死碼。
11. 30 天／60 天門檻的邊界（規格本身有歧義 → 只釘 29／31 與 59／61，
    那一對既有案例已在本檔外，本檔不重複寫）。
12. 維護波提示詞的段落順序與規格「依序」不符。
13. 地圖為空時，維護波提示詞沒有「依盤點清單建立新列」的指示。
"""
from __future__ import annotations

import argparse
import contextlib
import inspect
import io
import time
import unittest

from fbf_engine import dashboard, engine, mcp_server, project, prompts, store, workflow
from tests.test_feature_map import FeatureMapHarness

#: 兩個新缺口代碼（§14.7 的三件套：常數／`GAP_HINTS` 說明／觸發處回傳）。
#: 這兩個值現在只以字面量活在 `engine.py`，`workflow.py` 沒有對應常數。
NEW_GAP_CODES = ("feature_map.rejected", "feature_map.scan_shape")

#: 別輪的專案代碼（測試跨輪污染用）。
OTHER_ROUND_CODE = "PRJ-OTHER-ROUND"


def _error_text(exc: BaseException) -> str:
    """**把退件例外攤平成一段文字**（`GuardRejection` 帶代碼／欄位／細節）。"""
    parts = [str(exc)]
    message = getattr(exc, "message", "")
    details = getattr(exc, "details", None)
    if message:
        parts.append(str(message))
    if details:
        parts.append(str(details))
    return " ".join(parts)


def _cli_leaf_commands():
    """**`fbf.py` 指令樹的葉節點**：`[(argv 前綴, 葉 parser, func)]`。

    **為什麼要自己走一遍**：`fbf.py` 有兩千多行，而且子命令名還會變
    （`cleanup skip`、`rule add`……形狀都不一樣）→ 綁死名字會爛掉。
    這裡走 `build_parser()` 造出來的 parser 樹，
    葉節點就是「真的有一個 `func` 要跑」的那一層。
    """
    import fbf  # **延遲匯入**：CLI 模組只在真的需要時才載入。

    found = []

    def walk(action, prefix):
        for name, sub in action.choices.items():
            nested = [a for a in sub._actions
                      if isinstance(a, argparse._SubParsersAction)]
            if nested:
                for one in nested:
                    walk(one, prefix + [name])
                continue
            func = sub.get_default("func")
            if func is not None:
                found.append((list(prefix) + [name], sub, func))

    parser = fbf.build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            walk(action, [])
    return parser, found


class FeatureMapGapsHarness(FeatureMapHarness):
    """**沿用既有沙盤**（`tests/test_feature_map.py` 的 `FeatureMapHarness`）。

    這裡只補稽核要用的幾個小工具：
    別輪的地圖列、塞住思考者席位、開著的掃描棒、壞掉的掃描交件。
    """

    # -- 稽核用的準備 -------------------------------------------------

    def _other_round_row(self, feature="別輪功能", status="verified",
                         days=61):
        """**插一列別輪（不同 `project_code`）的地圖**。

        用途：健康檢查與看板都該只看本輪（§10.4a 的 `project_code`
        是「哪一輪專案的地圖」）。
        """
        stamp = store.now(time.time() - days * 86400) if days else None
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO feature_map(feature, sub_features, reach_path,"
                " operation, observable_end_state, side_effects, last_verified_at,"
                " status, project_code, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (feature, "[]", "別輪後台 → 別輪報表", "按別的鈕",
                 "別輪的結果狀態", '["寫入別輪的表"]', stamp,
                 status, OTHER_ROUND_CODE, store.now()))
        return self.conn.execute(
            "SELECT * FROM feature_map WHERE project_code = ?"
            " ORDER BY id DESC LIMIT 1", (OTHER_ROUND_CODE,)).fetchone()

    def _block_thinker_seats(self):
        """**讓所有思考者席位都忙著**（派不出掃描棒）。

        席位忙＝名下有開著的單（`stage` 不是 `capacity`）。
        `work_id` 故意留空 → 不會被算成「進行中的工單棒次」
        （那條規則會把維護整個延後，測的就不是同一件事了）。
        """
        sessions = [row["session_id"] for row in self.conn.execute(
            "SELECT session_id FROM roles WHERE role = 'THINKER'"
            " AND status = 'active' ORDER BY session_id").fetchall()]
        self.assertTrue(sessions, "沙盤裡沒有思考者席位")
        with store.tx(self.conn):
            for session_id in sessions:
                task_id = store.next_id(self.conn, "tasks", "T", 6)
                self.conn.execute(
                    "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                    " assigned_session, assigned_role, status, created_at, updated_at)"
                    " VALUES (?,NULL,NULL,NULL,?,?,?, 'open', ?, ?)",
                    (task_id, workflow.DESIGN, session_id, "THINKER",
                     store.now(), store.now()))
        return sessions

    def _open_scan_task(self, run="RUN-OLD", session_id="ses_thinker"):
        """**造一棒開著的掃描棒**（不經過派工）。"""
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at,"
                " feature_map_id, feature_map_run)"
                " VALUES (?,NULL,NULL,NULL,?,?,?, 'open', ?, ?, NULL, ?)",
                (task_id, workflow.STAGE_FEATURE_MAP_SCAN, session_id,
                 "THINKER", store.now(), store.now(), run))
        return task_id

    def _submit_bad_scan(self, task):
        """**交一棒壞掉的掃描**（`drift` 不在三值內 → 退件）。"""
        return self.coordinator.apply_feature_map_scan(
            task["id"], task["assigned_session"],
            {"task_id": task["id"], "feature_map_id": task["feature_map_id"],
             "drift": "drifted", "detail": "哪裡不符"})

    def _stale_problems(self, problems):
        """**過期警告**（只挑功能地圖那一類的 `stale`）。"""
        return [problem for problem in problems
                if problem.get("code") == workflow.GAP_FEATURE_MAP_STALE
                and problem.get("kind") == "feature_map"]


class FeatureMapRejectionStopTest(FeatureMapGapsHarness):
    """**缺漏 1：退件上限「停派」失效 → 無限重派迴圈**（規格 §10.4c）。

    規格寫死：「掃描棒與維護棒退件上限各 3 次，超過**停派**並進健康警告」。
    現況：引擎在第 3 次退件時只把那一棒收掉，**沒有**標成「已停派」
    → 下一趟 tick 看到 run 還在 → 又派一棒新的 → 退件 → 再收掉 → 迴圈。
    """

    def _reject_scan_three_times(self):
        """**同一列地圖的掃描棒退件 3 次**（退到上限 → 那一棒被收掉）。"""
        self._map_row("功能甲")
        self._close_project()
        self.coordinator.tick()
        tasks = self._scan_tasks()
        self.assertEqual(1, len(tasks), "結案後沒有派掃描棒")
        task = tasks[0]
        for _ in range(3):
            with self.assertRaises(ValueError,
                                   msg="壞掉的掃描交件竟然被接受了"):
                self._submit_bad_scan(task)
        status = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task["id"],)).fetchone()["status"]
        self.assertEqual("cancelled", status, "退件 3 次還開著那一棒")
        return task

    def test_rejected_scan_is_not_redispatched_after_the_limit(self):
        """**退件到上限 → 之後不再派新的掃描棒**（停派真的生效）。"""
        self._reject_scan_three_times()
        before = len(self._scan_tasks())
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertEqual(before, len(self._scan_tasks()),
                         "退件滿 3 次還在重派掃描棒（停派沒生效 → 無限迴圈）")

    def test_rejection_stop_enters_health_warning(self):
        """**退件到上限 → 進健康警告**（代碼 `feature_map.rejected`）。"""
        self._reject_scan_three_times()
        problems = self.coordinator.health_check()
        codes = [problem["code"] for problem in problems]
        self.assertIn("feature_map.rejected", codes, "停派沒有進健康警告")

    def test_rejection_stop_warning_says_engine_stops_dispatching(self):
        """**健康警告要說清楚「引擎不再重派」**（不然人會被誤導）。"""
        self._reject_scan_three_times()
        problems = self.coordinator.health_check()
        messages = [problem["message"] for problem in problems
                    if problem["code"] == "feature_map.rejected"]
        self.assertTrue(messages, "停派沒有進健康警告")
        self.assertTrue(
            any(word in message for message in messages for word in
                ("不再重派", "不會再重派", "停止重派", "不重派", "不再派")),
            "健康警告沒說引擎不再重派：%s" % messages)


class FeatureMapWaveOrderTest(FeatureMapGapsHarness):
    """**缺漏 2：第一波一棒都沒派出去時，第二波維護棒照樣被派**（規格 §10.4c）。

    規格寫死：「第一波全部交齊（本次維護編號的掃描棒全部完成）後，
    引擎派一棒維護」。
    現況：pending 只算「已存在的 scan 任務」，
    沒有檢查這次維護到底有沒有 scan 任務
    → 第一波完全沒派成時 pending=0 → 直接派維護棒（提示詞帶 0 筆掃描結果）。
    """

    def test_no_maintenance_task_without_any_scan_task(self):
        """**掃描棒一棒都沒派成 → 不准派維護棒**。"""
        self._map_row("功能甲")
        self._close_project()
        self._block_thinker_seats()
        self.coordinator.tick()
        self.assertEqual(0, len(self._scan_tasks()),
                         "席位滿的時候本來就不該派得出掃描棒")
        self.assertEqual(0, len(self._maintenance_tasks()),
                         "第一波一棒都沒派出去就派了維護棒（提示詞帶 0 筆掃描結果）")


class FeatureMapHumanExitTest(FeatureMapGapsHarness):
    """**缺漏 3：人的出口（宣告跳過維護）沒有任何 CLI／MCP 入口**（規格 §10.4c）。

    規格寫死：「附人的出口（人宣告本次跳過維護，理由記 `journal`……）」。
    現況：`engine.skip_feature_map_maintenance()` 有方法也有單元測試，
    **但沒有任何 CLI／MCP 入口** → 人用不到。
    同類型的 `skip_error_cleanup` 有 CLI 入口（`fbf.py` 的 `cleanup skip`）。

    **這組測試不綁死是哪一個入口**：
    CLI（比照 `skip_error_cleanup` 的形狀）或 MCP 工具，**有其一即可**。
    """

    def _find_human_entry(self):
        """**找人的入口**：先找 CLI 指令，再找 MCP 工具；都沒有回 `None`。"""
        try:
            parser, commands = _cli_leaf_commands()
        except Exception:                       # noqa: BLE001  # CLI 形狀變了就是沒有入口
            parser, commands = None, []
        for path, leaf, func in commands:
            try:
                source = inspect.getsource(func)
            except (OSError, TypeError):
                source = ""
            if "skip_feature_map_maintenance" in source:
                return ("cli", parser, path, leaf)
        server = mcp_server.MCPServer()
        for tool in mcp_server.TOOLS:
            name = tool["name"]
            if "feature_map" not in name:
                continue
            handler = getattr(server, "_tool_" + name[len("fbflow_"):], None)
            if handler is None:
                continue
            try:
                source = inspect.getsource(handler)
            except (OSError, TypeError):
                source = ""
            if "skip" in name or "skip_feature_map_maintenance" in source:
                return ("mcp", server, name, handler)
        return None

    def test_human_skip_has_cli_or_mcp_entry(self):
        """**人的出口要有 CLI／MCP 入口**（引擎方法人不會直接呼叫）。"""
        entry = self._find_human_entry()
        self.assertIsNotNone(
            entry,
            "沒有任何 CLI／MCP 入口可以讓人宣告跳過功能地圖維護"
            "（引擎方法 `skip_feature_map_maintenance` 人用不到）")

    def test_human_skip_entry_stops_dispatching(self):
        """**人宣告跳過（走入口）→ 之後不再重派維護**。"""
        entry = self._find_human_entry()
        self.assertIsNotNone(entry, "找不到人的入口（CLI／MCP 都沒有）")
        kind = entry[0]
        if kind == "cli":
            _, parser, path, leaf = entry
            argv = self._cli_argv(leaf, "測試跳過維護")
            try:
                args = parser.parse_args(list(path) + argv)
            except SystemExit as exc:           # noqa: PERF203  # CLI 參數形狀不對
                self.fail("CLI 入口的參數形狀解析失敗（%s）：%s"
                          % (path, exc))
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = args.func(args)
            self.assertEqual(0, code, "CLI 入口回報失敗：%s" % buffer.getvalue())
        else:
            _, server, name, handler = entry
            tool = next(t for t in mcp_server.TOOLS if t["name"] == name)
            args = self._mcp_args(tool)
            result = handler(self.coordinator, "", args)
            self.assertTrue(result.get("ok", False),
                            "MCP 入口回報失敗：%s" % result)
        code = project.current_code(self.conn)
        self.assertEqual(code, store.get_setting(self.conn,
                                                 engine.SETTING_FM_SKIPPED, ""),
                         "人宣告跳過沒有寫下「本輪跳過」")
        ops = [row["op"] for row in self.conn.execute(
            "SELECT op FROM journal").fetchall()]
        self.assertIn("feature_map.skipped", ops, "跳過的理由沒有記 journal")
        self.coordinator.tick()
        self.assertEqual(0, len(self._scan_tasks()),
                         "人宣告跳過了還派掃描棒")

    def _cli_argv(self, leaf, reason):
        """**組出 CLI 的參數**（理由欄位名不綁死：抓名字裡有 `reason` 的）。"""
        argv = []
        for action in leaf._actions:
            if not action.option_strings:
                continue
            names = [item for item in action.option_strings
                     if item.startswith("--")]
            if not names:
                continue
            name = names[0]
            if "reason" in name or "why" in name:
                argv += [name, reason]
            elif action.required:
                argv += [name, reason]
        argv += ["--project", self.tmp]
        return argv

    def _mcp_args(self, tool):
        """**組出 MCP 工具的參數**（欄位名不綁死：理由給理由、專案碼給專案碼）。"""
        reason = "測試跳過維護"
        code = project.current_code(self.conn)
        args = {}
        for key in tool.get("allowed", []):
            if "reason" in key or "why" in key or "message" in key:
                args[key] = reason
            elif "project" in key:
                args[key] = code
            else:
                args[key] = ""
        return args


class FeatureMapRoundScopeTest(FeatureMapGapsHarness):
    """**缺漏 4：健康檢查與看板沒按 `project_code` 過濾**（規格 §10.4a／10.4d）。

    規格寫死：`project_code` 是「哪一輪專案的地圖」，
    §10.4d 的過期警告與看板都是**本輪**的現況。
    現況：過期警告的查詢 `WHERE status='verified'` 沒有 `project_code` 條件
    → 別輪的列也會被改成 `stale` 並產生警告；
    看板的查詢同樣沒過濾 → 計數混入別輪的列。
    """

    def test_health_check_does_not_expire_other_round_rows(self):
        """**別輪的 `verified` 列不報過期、也不被改成 `stale`**。"""
        row = self._other_round_row()
        problems = self.coordinator.health_check()
        for problem in self._stale_problems(problems):
            self.assertNotIn("別輪功能", str(problem.get("message", "")),
                             "別輪的地圖列被報過期了")
            self.assertNotEqual(str(row["id"]), str(problem.get("id")),
                                "別輪的地圖列被報過期了")
        got = self.conn.execute(
            "SELECT status FROM feature_map WHERE id = ?",
            (row["id"],)).fetchone()
        self.assertEqual("verified", got["status"],
                         "別輪的地圖列被改成 stale 了（跨輪污染）")

    def test_dashboard_counts_exclude_other_round_rows(self):
        """**看板的逐狀態列數只算本輪**。"""
        self._other_round_row()
        state = dashboard.collect_state(self.conn)
        counts = state["feature_map"]["counts"]
        self.assertEqual(0, counts["verified"],
                         "看板把別輪的列算進本輪的 verified 了")
        self.assertEqual(0, len(state["feature_map"]["stale"]),
                         "看板的過期列清單混入別輪的列")


class FeatureMapOutcomeGuardTest(FeatureMapGapsHarness):
    """**缺漏 5／6：維護交件的 `outcome` 守衛不嚴**（規格 §10.4c）。

    規格寫死：`outcome` **只能是** `clean`／`modified`／`blocked`；
    `clean` 的定義是「全部列實走通過且地圖無需修改」→ **`changed_files`
    必須是空陣列**。
    現況：`if outcome and outcome not in FEATURE_MAP_OUTCOMES:` → 空字串通過；
    `clean` 帶非空 `changed_files` 也沒人擋。
    """

    def test_empty_outcome_is_rejected(self):
        """**`outcome` 留空 → 退件（而且要指名是哪個欄位不合法）**。"""
        row = self._map_row()
        task_id = self._open_maintenance_task()
        payload = self._maintenance_payload([self._verified_row(row["id"])],
                                            outcome="")
        with self.assertRaises(ValueError,
                               msg="outcome 留空竟然被接受了") as ctx:
            self.coordinator.apply_feature_map_maintenance(
                task_id, "ses_planner", payload)
        self.assertIn("outcome", _error_text(ctx.exception),
                      "退件沒有指名是非法的 `outcome`")
        got = self.conn.execute(
            "SELECT status, last_verified_at FROM feature_map WHERE id = ?",
            (row["id"],)).fetchone()
        self.assertEqual("stale", got["status"], "被退件的交件還落表了")
        self.assertIsNone(got["last_verified_at"])

    def test_clean_outcome_with_changed_files_is_rejected(self):
        """**`clean` 帶非空 `changed_files` → 退件**（地圖沒改就不准有改檔）。"""
        row = self._map_row()
        task_id = self._open_maintenance_task()
        payload = self._maintenance_payload(
            [self._verified_row(row["id"])], outcome="clean",
            changed_files=["docs/feature-map/匯出月報表.md"])
        with self.assertRaises(ValueError,
                               msg="`clean` 帶著改檔清單竟然被接受了") as ctx:
            self.coordinator.apply_feature_map_maintenance(
                task_id, "ses_planner", payload)
        self.assertIn("changed_files", _error_text(ctx.exception),
                      "退件沒有指名是 `changed_files` 不合法")
        got = self.conn.execute(
            "SELECT status, last_verified_at FROM feature_map WHERE id = ?",
            (row["id"],)).fetchone()
        self.assertEqual("stale", got["status"], "被退件的交件還落表了")
        self.assertIsNone(got["last_verified_at"])


class FeatureMapInventoryScanGuardTest(FeatureMapGapsHarness):
    """**缺漏 8：盤點棒（地圖為空）的 `drift='changed'` 沒有守衛強制**（規格 §10.4c）。

    規格寫死：地圖為空時「只派一棒掃描……交件 `drift` **固定交 `changed`**」。
    現況：只有提示詞寫，引擎沒守衛 → 實測交 `drift='none'` 被接受。
    """

    def test_inventory_scan_rejects_drift_none(self):
        """**地圖為空的那一棒 → 交 `drift='none'` 要被退件**。"""
        self._close_project()               # **地圖是空的**
        self.coordinator.tick()
        tasks = self._scan_tasks()
        self.assertEqual(1, len(tasks), "地圖為空時沒有派盤點棒")
        task = tasks[0]
        self.assertIsNone(task["feature_map_id"], "這棒不是盤點棒")
        with self.assertRaises(ValueError,
                               msg="盤點棒交 `drift='none'` 竟然被接受了"):
            self.coordinator.apply_feature_map_scan(
                task["id"], task["assigned_session"],
                {"task_id": task["id"], "feature_map_id": None,
                 "drift": "none", "detail": ""})
        got = self.conn.execute(
            "SELECT status FROM tasks WHERE id = ?",
            (task["id"],)).fetchone()
        self.assertNotEqual("done", got["status"],
                            "被退件的盤點交件還被當成交件成功")


class FeatureMapPromptGapTest(unittest.TestCase):
    """**缺漏 7／12／13：提示詞**（規格 §10.4c／10.4e）。

    - **7**：掃描波要「功能名、路徑、操作、結果狀態、副作用**全文帶入**」
      → 現況用 `_clip` 截（路徑截到 90 字），掃描棒看不到完整路徑。
    - **12**：維護波「依序：全部掃描結果逐列帶入；串行實走要求；……」
      → 現況掃描結果排在「串行實走」**之後**。
    - **13**：地圖為空時，維護波要「依盤點清單**建立新列**」；
      交件格式範例的 `feature_map_id` 不能寫死成 `1`。
    """

    def _row(self, reach_path="後台 → 報表 → 選月份 → 按匯出"):
        return {"feature_map_id": 1, "feature": "匯出月報表",
                "reach_path": reach_path, "operation": "選月份後按匯出",
                "observable_end_state": "下載到檔案，列數與畫面總數相同",
                "side_effects": ["寫入 reports 資料表"]}

    def test_scan_prompt_carries_the_full_reach_path(self):
        """**掃描提示詞的路徑要全文帶入**（不准截斷成 `…`）。"""
        long_path = " → ".join(
            "進入第%02d層的功能入口並確認匯出按鈕位置" % index
            for index in range(1, 13))
        self.assertGreater(len(long_path), 200, "測試資料不夠長，測不到截斷")
        text = prompts.render_feature_map_prompt(
            "T-001", wave="scan", rows=[self._row(reach_path=long_path)])
        self.assertIn(long_path, text,
                      "掃描提示詞把路徑截斷了（掃描棒的工作就是照著路徑走）")
        self.assertLess(len(text) + len(workflow.SESSION_IDLE_RULE),
                        workflow.PROMPT_LIMIT,
                        "測試資料把提示詞灌爆了（上限是硬上限）")

    def test_maintenance_prompt_puts_scan_results_before_serial_walk(self):
        """**維護波：全部掃描結果排在「串行實走」之前**（規格寫死的依序）。"""
        text = prompts.render_feature_map_prompt(
            "T-002", wave="maintenance", rows=[self._row()],
            scan_results=[{"feature_map_id": 1, "drift": "changed",
                           "detail": "路徑換成設定頁"}])
        scan_at = self._first_index(text, ("掃描結果", "第一波"))
        serial_at = self._first_index(text, ("串行實走", "一列走完才走下一列"))
        self.assertLess(scan_at, serial_at,
                        "維護波提示詞的順序不符：掃描結果排在串行實走之後")

    def test_empty_map_maintenance_prompt_says_build_new_rows(self):
        """**地圖為空 → 維護波要說「依盤點清單建立新列」**。"""
        text = prompts.render_feature_map_prompt(
            "T-002", wave="maintenance", rows=[],
            scan_results=[{"feature_map_id": None, "drift": "changed",
                           "detail": "盤點清單：入口甲、入口乙"}])
        self.assertTrue(
            any(word in text for word in
                ("建立新列", "建立新的列", "新增列", "新建列", "新增功能列")),
            "地圖為空時，維護波提示詞沒有「依盤點清單建立新列」的指示")
        parts = text.split("交件格式", 1)
        self.assertEqual(2, len(parts), "維護波提示詞沒有交件格式段")
        self.assertNotIn('"feature_map_id": 1', parts[1],
                         "交件格式範例把 `feature_map_id` 寫死成 1"
                         "（新增列的 `feature_map_id` 要給空值）")

    @staticmethod
    def _first_index(text, words):
        """**第一個出現的字串位置**（找不到就爆 → 測試自己寫錯時看得出來）。"""
        found = [text.index(word) for word in words if word in text]
        if not found:
            raise AssertionError("提示詞裡找不到任何一個：%s" % (words,))
        return min(found)


class FeatureMapGapCodeTest(unittest.TestCase):
    """**缺漏 9：兩個新缺口代碼沒做三件套**（規格 §14.7）。

    現況：`engine.py` 用了兩個字面量代碼
    ——`feature_map.rejected`（退件到上限的健康警告）
    與 `feature_map.scan_shape`（掃描波形狀錯）——
    兩者在 `workflow.py` **沒有**常數、**沒有** `GAP_HINTS` 說明。
    三件套＝`workflow.py` 常數＋`GAP_HINTS` 說明＋觸發處回傳。
    """

    def test_new_gap_codes_have_workflow_constants(self):
        """**兩個代碼都要有 `workflow.py` 的常數**（不猜常數名，用字串值找）。"""
        for code in NEW_GAP_CODES:
            names = [name for name, value in vars(workflow).items()
                     if isinstance(value, str) and value == code
                     and name.isupper()
                     and ("GAP" in name or "FEATURE_MAP" in name)]
            self.assertTrue(names,
                            "`workflow.py` 沒有 %s 的常數（三件套缺第一件）" % code)

    def test_new_gap_codes_have_gap_hints(self):
        """**兩個代碼都要有 `GAP_HINTS` 說明**（三件套缺第二件）。"""
        for code in NEW_GAP_CODES:
            self.assertIn(code, workflow.GAP_HINTS,
                          "%s 沒有 `GAP_HINTS` 說明（三件套缺第二件）" % code)
            self.assertTrue(str(workflow.GAP_HINTS[code]).strip(),
                            "%s 的 `GAP_HINTS` 說明是空的" % code)


class FeatureMapSingleRunTest(FeatureMapGapsHarness):
    """**缺漏 10：「同一時間只准一次維護」靠 settings 鍵代理**（規格 §10.4c）。

    規格寫死：「已有未完成的掃描棒或維護棒（`tasks` 裡 `stage` 是兩個新階段
    且 `status='open'`）就不再觸發新的」。
    現況：實際用 settings 鍵（`feature_map_run`）判斷，
    規格寫死的 `tasks` 查詢函式是死碼 → 設定鍵一被清掉就會重複派。
    """

    def test_open_scan_task_blocks_dispatch_even_if_settings_cleared(self):
        """**有開著的掃描棒 → 不准再派新的**（就算 settings 的維護編號被清掉）。"""
        self._map_row("功能甲")
        self._close_project()
        self._open_scan_task(run="RUN-OLD")
        with store.tx(self.conn):
            store.set_setting(self.conn, engine.SETTING_FM_RUN, "")
            store.set_setting(self.conn, engine.SETTING_FM_MAINTENANCE_FOR, "")
        self.coordinator.tick()
        self.assertEqual(1, len(self._scan_tasks()),
                         "有開著的掃描棒還派了新的掃描棒")
        self.assertEqual(0, len(self._maintenance_tasks()),
                         "有開著的掃描棒還派了維護棒")


if __name__ == "__main__":
    unittest.main()
