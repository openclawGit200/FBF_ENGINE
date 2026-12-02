"""**送達狀態不明要能收斂**（2026-12-01）。

**問題**：宿主終端通道的「送達狀態不明」以前**永遠收斂不了**。

- `hostterm.delivery_state()` 只會回 `delivered`／`unknown`
  → 讀不到 transcript 就永遠是 `unknown`
  → 引擎每一輪 tick 都重查一次 → 一個死 handle 可以累積幾十筆
  `dispatch.verify unknown`，而且**永遠不會變成「沒送達」**。

**根因（比上面更早一步）**：送達狀態的映射是照 OpenCode 原生通道寫的：

```
status = OUT_DELIVERED if result["state"] == "submitted" else OUT_SUBMITTED
```

但**宿主終端通道的語義相反**：
`delivered`＝宿主看到回合開始（確定送達）、`submitted`＝輸入被接受但看不到回合
（**還不確定**）→ 舊寫法把「還不確定」洗成「確定送達」→ **從此沒有人再去核對**。

**修法**：宿主 CLI 有 durable prompt receipt——送出時回一個 `requestId`，
**同一個 id 重播只回放結果、不會再送一次**（`--retry-request <id>`）
→ 引擎把它存進 outbox，之後就能**問宿主本人**那一筆到底送達沒有。

這個檔案守四件事：

1. **hostterm.send 把 receipt 接住**（含 `delivered`／`submitted`／`failed` 的區分）。
2. **hostterm.observe 用同一個 request id 重播**（冪等，不會再送一次）。
3. **引擎把 receipt 存進 outbox**，並在重送之前先觀察。
4. **既有正本要能遷移**（加欄位，不重來）。

測試不碰真的宿主 CLI：用替身取代 `_run`。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import engine, hostterm, platform, receipts, store  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402

TERM = "term_test_thinker"


def _envelope(send_info, ok=True, error=None):
    """造一個宿主 CLI 的 `--json` 回應外殼。"""
    if ok:
        return {"ok": True, "result": {"send": send_info}}
    return {"ok": False, "error": error or {"code": "x", "message": "boom"}}


def _prompt(request_id="req-1", stages=("input_accepted", "turn_started"),
            observation="observed", provider="claude-code",
            incarnation="inc-1"):
    return {"requestId": request_id, "stages": list(stages),
            "observation": observation, "provider": provider,
            "processIncarnation": incarnation, "generation": 1,
            "baselineWorkingSequence": 0}


class TestHosttermReceipt(unittest.TestCase):
    """**hostterm.send 要把宿主的 durable receipt 接住。**"""

    def setUp(self):
        self.calls = []
        self._real_run = hostterm._run
        self._real_resolve_cli = hostterm.resolve_cli
        hostterm.resolve_cli = lambda explicit="": explicit or "test-host-cli"
        self.addCleanup(self._restore)

    def _restore(self):
        hostterm._run = self._real_run
        hostterm.resolve_cli = self._real_resolve_cli

    def _fake_run(self, envelope):
        def run(cli, args, timeout=30):
            self.calls.append(list(args))
            # **`_run` 回的是外殼裡的 `result`**（不是整個外殼）。
            if not envelope.get("ok"):
                error = envelope.get("error") or {}
                raise hostterm.HostCommandError(
                    "宿主 CLI 回錯（%s）：%s" % (error.get("code", "?"),
                                              error.get("message", "")),
                    code=str(error.get("code") or ""),
                    data=error.get("data") or {})
            return envelope.get("result") or {}
        hostterm._run = run

    # ---------------------------------------------------------------- 測試

    def test_receipt_is_returned(self):
        """送出成功 → 回傳 request id 與觀測結果（引擎要存起來）。"""
        self._fake_run(_envelope({"accepted": True, "prompt": _prompt()}))
        result = hostterm.send(TERM, "派工內容")
        self.assertEqual(result["request_id"], "req-1")
        self.assertEqual(result["observation"], "observed")
        self.assertEqual(result["process_incarnation"], "inc-1")
        self.assertEqual(result["state"], "delivered")

    def test_accepted_but_no_turn_is_submitted_not_delivered(self):
        """**輸入被接受但看不到回合 → 不確定，不是確定送達。**

        這是舊 bug 的核心：把「還不確定」當成確定 → 從此沒有人再去核對。
        """
        self._fake_run(_envelope({
            "accepted": True,
            "prompt": _prompt(stages=("input_accepted",), observation="unknown")}))
        result = hostterm.send(TERM, "派工內容")
        self.assertEqual(result["state"], "submitted")

    def test_incarnation_replaced_is_a_definite_failure(self):
        """**終端行程被換掉 → 確定沒送達**（不是狀態不明）。"""
        self._fake_run(_envelope({
            "accepted": True,
            "prompt": _prompt(stages=("input_accepted",),
                              observation="incarnation_replaced")}))
        with self.assertRaises(hostterm.HostSendError) as ctx:
            hostterm.send(TERM, "派工內容")
        self.assertEqual(ctx.exception.state, "failed")

    def test_stale_handle_is_a_definite_failure(self):
        """**終端 handle 已經沒了 → 確定沒送達**（不是「查不到」）。"""
        self._fake_run(_envelope(
            {}, ok=False,
            error={"code": "terminal_handle_stale", "message": "handle 沒了"}))
        with self.assertRaises(hostterm.HostSendError) as ctx:
            hostterm.send(TERM, "派工內容")
        self.assertEqual(ctx.exception.state, "failed",
                         "handle 失效是確定結果，不該被當成狀態不明")

    def test_old_host_has_no_usable_request_id(self):
        """舊宿主沒有 durable receipt → 不給假的 id（沒有 id 就不能重播）。"""
        self._fake_run(_envelope({
            "accepted": True,
            "prompt": _prompt(request_id="unsupported-old-host",
                              stages=("input_accepted",),
                              observation="unsupported", provider="old-host")}))
        result = hostterm.send(TERM, "派工內容")
        self.assertEqual(result["request_id"], "")
        self.assertEqual(result["state"], "submitted")


class TestHosttermObserve(unittest.TestCase):
    """**observe 用同一個 request id 重播 → 冪等，不會再送一次。**"""

    def setUp(self):
        self.calls = []
        self._real_run = hostterm._run
        self._real_resolve_cli = hostterm.resolve_cli
        hostterm.resolve_cli = lambda explicit="": explicit or "test-host-cli"
        self.addCleanup(self._restore)

    def _restore(self):
        hostterm._run = self._real_run
        hostterm.resolve_cli = self._real_resolve_cli

    def _fake_run(self, envelope):
        def run(cli, args, timeout=30):
            self.calls.append(list(args))
            # **`_run` 回的是外殼裡的 `result`**（不是整個外殼）。
            if not envelope.get("ok"):
                error = envelope.get("error") or {}
                raise hostterm.HostCommandError(
                    "宿主 CLI 回錯（%s）：%s" % (error.get("code", "?"),
                                              error.get("message", "")),
                    code=str(error.get("code") or ""),
                    data=error.get("data") or {})
            return envelope.get("result") or {}
        hostterm._run = run

    def test_observe_uses_the_retry_request_flag(self):
        """觀察必須帶 `--retry-request <id>` → 宿主只回放、不重送。"""
        self._fake_run(_envelope({"accepted": True, "prompt": _prompt()}))
        result = hostterm.observe(TERM, "派工內容", "req-1")
        args = self.calls[0]
        self.assertIn("--retry-request", args)
        self.assertEqual(args[args.index("--retry-request") + 1], "req-1")
        self.assertEqual(args[args.index("--text") + 1], "派工內容")
        self.assertEqual(result["state"], "delivered")

    def test_observe_reports_not_delivered_when_the_process_was_replaced(self):
        """行程被換掉 → 觀察結果是「確定沒送達」→ 引擎可以改送。"""
        self._fake_run(_envelope({
            "accepted": True,
            "prompt": _prompt(stages=("input_accepted",),
                              observation="incarnation_replaced")}))
        result = hostterm.observe(TERM, "派工內容", "req-1")
        self.assertEqual(result["state"], "failed")

    def test_observe_without_request_id_is_refused(self):
        """沒有 id 就沒有這條路 → 明確拒絕（不要假裝觀察過）。"""
        with self.assertRaises(hostterm.HostSendError):
            hostterm.observe(TERM, "派工內容", "")


class TestEngineStoresReceipt(Harness):
    """**引擎要把 receipt 存進 outbox，並在重送前先觀察。**"""

    def setUp(self):
        super().setUp()
        self.sends = []
        self.observes = []
        self._real_observe = platform.observe_hostterm
        self.addCleanup(self._restore_observe)
        platform.observe_hostterm = self._fake_observe

    def _restore_observe(self):
        platform.observe_hostterm = self._real_observe

    def _fake_send(self, state="delivered", request_id="req-1",
                   observation="observed", stages=("input_accepted", "turn_started")):
        def send(root, row, text, **kwargs):
            self.sends.append((row.get("session_id"), text))
            return {"state": state, "channel": "host_terminal", "detail": "test",
                    "request_id": request_id, "process_incarnation": "inc-1",
                    "observation": observation, "stages": list(stages),
                    "provider": "claude-code"}
        platform.send_to_session = send

    def _fake_observe(self, root, row, text, request_id, **kwargs):
        self.observes.append((row.get("session_id"), text, request_id))
        return {"state": "delivered", "channel": "host_terminal",
                "detail": "觀察到回合開始", "request_id": request_id,
                "process_incarnation": "inc-1", "observation": "observed",
                "stages": ["input_accepted", "turn_started"], "provider": "claude-code"}

    def _seed_host_outbox(self, status="queued", payload="派工內容",
                          request_id="", payload_sha256=None):
        """一筆送給宿主終端的派工。"""
        digest = payload_sha256
        if digest is None and request_id:
            digest = engine.Coordinator._payload_digest(payload)
        with store.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO outbox(task_id, kind, recipient_session, recipient_role,"
                " target_id, payload, status, attempts, created_at, updated_at,"
                " next_attempt_at, last_error, request_id, payload_sha256)"
                " VALUES ('T-1','dispatch',?, 'THINKER','W-001',?,?,0,?,?,NULL,'',?,?)",
                (TERM, payload, status, store.now(), store.now(), request_id, digest))
            return int(cur.lastrowid)

    def _flush(self):
        report = {"dispatched": [], "errors": [], "deferred": []}
        self.coordinator._flush_outbox(report)
        return report

    def _outbox(self, row_id):
        return self.conn.execute(
            "SELECT * FROM outbox WHERE id = ?", (row_id,)).fetchone()

    # ---------------------------------------------------------------- 測試

    def test_receipt_is_stored_after_a_send(self):
        """送出後 → request id 與雜湊都進 outbox（下一輪才有辦法觀察）。"""
        self._fake_send()
        row_id = self._seed_host_outbox()
        self._flush()
        row = self._outbox(row_id)
        self.assertEqual(row["request_id"], "req-1")
        self.assertEqual(row["delivery_observation"], "observed")
        self.assertEqual(row["payload_sha256"],
                         engine.Coordinator._payload_digest("派工內容"))
        self.assertEqual(row["status"], "delivered")

    def test_unobserved_send_is_not_marked_delivered(self):
        """**看不到回合 → 不該標成已送達**（舊 bug：把不確定洗成確定）。"""
        self._fake_send(state="submitted", observation="unknown",
                        stages=("input_accepted",))
        row_id = self._seed_host_outbox()
        self._flush()
        self.assertEqual(self._outbox(row_id)["status"], "submitted",
                         "看不到回合就標 delivered → 從此沒有人再核對")

    def test_unknown_delivery_is_observed_before_resending(self):
        """**送達不明 → 先問宿主本人（冪等重播），不要直接重送。**"""
        row_id = self._seed_host_outbox(status="unknown", request_id="req-1")
        self._flush()
        self.assertEqual(len(self.observes), 1, "應該先重播觀察一次")
        self.assertEqual(self.observes[0][2], "req-1")
        self.assertEqual(self.sends, [], "觀察期間不該又送一次")
        self.assertEqual(self._outbox(row_id)["status"], "delivered")

    def test_observation_is_skipped_when_the_payload_changed(self):
        """**內容變了 → 不是同一筆 → 不敢重播**（id 綁在內容上）。"""
        self._seed_host_outbox(status="unknown", request_id="req-1",
                               payload="被改過的內容",
                               payload_sha256="0" * 64)
        self._flush()
        self.assertEqual(self.observes, [], "內容不一致卻還去重播 → 可能送錯")

    def test_not_delivered_observation_resends(self):
        """觀察結果是「確定沒送達」→ 可以重送（送達狀態收斂了）。"""
        def observe(root, row, text, request_id, **kwargs):
            self.observes.append((row.get("session_id"), text, request_id))
            return {"state": "failed", "channel": "host_terminal",
                    "detail": "行程被換掉", "request_id": request_id,
                    "process_incarnation": "inc-2",
                    "observation": "incarnation_replaced",
                    "stages": ["input_accepted"], "provider": "claude-code"}
        platform.observe_hostterm = observe
        self._fake_send(state="submitted", observation="unknown",
                        stages=("input_accepted",))
        row_id = self._seed_host_outbox(status="unknown", request_id="req-1")
        self._flush()
        self.assertEqual(len(self.observes), 1)
        self.assertEqual(len(self.sends), 1, "確定沒送達 → 應該重送一次")
        self.assertNotEqual(self._outbox(row_id)["status"], "unknown")


class TestHealthStuckFloor(Harness):
    """**「停滯」的起算點＝它真的可以動的時刻**（2026-12-01 live 修正）。

    live 實測 13:51:06：W-009 結案 → W-010 在**同一秒**被派出去，
    健康巡檢卻報「W-010 停在 backlog 已 296 分鐘沒有任何提交」
    → 那是**從 W-010 被建立**開始算的（它在 backlog 等前置那段時間不該計時）。
    """

    def _stuck_problems(self):
        return [p for p in self.coordinator.health_check() if p["code"] == "stuck"]

    def _seed_pair(self, age_minutes=296):
        """前置單（已結案）＋ 下游單（還沒交件、停在 backlog）。"""
        old = store.now(store.now_epoch() - age_minutes * 60)
        work_id = self.make_work()
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET created_at = ?, updated_at = ?,"
                " state = 'closed' WHERE id = ?", (old, old, work_id))
            down = self.coordinator.create_work(
                "下游單", "R-001", "內容", [], depends_on=[work_id])
            self.conn.execute(
                "UPDATE works SET created_at = ?, updated_at = ?, state = 'backlog'"
                " WHERE id = ?", (old, old, down))
        return work_id, down

    def test_a_just_unblocked_work_is_not_reported_as_stuck(self):
        """**剛解除封鎖的單不算停滯**（它才剛剛可以動）。"""
        _pre, down = self._seed_pair()
        # 前置**現在**才結案 → 下游單的起算點是「現在」
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE works SET updated_at = ? WHERE id = ?",
                (store.now(), self.conn.execute(
                    "SELECT id FROM works WHERE state='closed' AND depends_on='[]'"
                ).fetchone()["id"]))
        problems = self._stuck_problems()
        self.assertEqual([p for p in problems if p["id"] == down], [],
                         "剛解除封鎖的單被誤報成停滯")

    def test_a_work_blocked_for_a_long_time_is_reported(self):
        """對照組：前置**早**就結案、這張單還是不動 → 該報停滯。"""
        _pre, down = self._seed_pair(age_minutes=600)
        problems = [p for p in self._stuck_problems() if p["id"] == down]
        self.assertEqual(len(problems), 1,
                         "前置早已結案 → 這張單真的不動 → 應該報停滯")


class TestMigration(Harness):
    """**既有正本要能補欄位**（不能要求重建資料庫）。"""

    def test_old_outbox_table_gets_the_new_columns(self):
        """舊 schema 的 outbox → 初始化後補上 receipt 相關欄位。"""
        old_root = tempfile.mkdtemp(prefix="fbf-old-schema-")
        self.addCleanup(shutil.rmtree, old_root, ignore_errors=True)
        conn = store.connect(old_root)
        try:
            conn.executescript(
                "DROP TABLE IF EXISTS outbox;"
                "CREATE TABLE outbox ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,"
                " kind TEXT NOT NULL, recipient_session TEXT, recipient_role TEXT,"
                " target_id TEXT, payload TEXT NOT NULL, status TEXT NOT NULL,"
                " attempts INTEGER NOT NULL DEFAULT 0, deferrals INTEGER NOT NULL DEFAULT 0,"
                " next_attempt_at TEXT, last_error TEXT,"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL);")
            store.migrate_schema(conn)
            columns = set(r[1] for r in conn.execute(
                "PRAGMA table_info(outbox)").fetchall())
        finally:
            conn.close()
        for name in ("request_id", "process_incarnation", "delivery_observation",
                     "delivery_stages", "payload_sha256"):
            self.assertIn(name, columns, "既有正本沒有補上 %s" % name)


if __name__ == "__main__":
    unittest.main()
