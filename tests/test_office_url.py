"""**辦公室網址要答得出來**（2026-12-24）。

**病根**：辦公室是 `fbf.py office` 起的**另一個行程**，網址只有那個行程知道。
session 從 MCP 看不到它 → 人問「辦公室在哪」時，PLANNER 答不出來，
規格裡也沒寫（實測：PLANNER 找不到開啟辦公室的指令）。

**這個檔守三件事**：

1. 辦公室啟動 → 位址被登記；停止 → 登記被撤掉（不留死網址）。
2. `fbflow_status` 的回覆裡有 `office` 欄位（session 的唯一入口）。
3. 沒起辦公室 → `running` 為 false、`url` 為空——**不給人打不開的位址**。
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import mcp_server, office, store  # noqa: E402
from tests.test_fbf_engine import Harness  # noqa: E402


class TestOfficeRegistry(Harness):
    """位址登記。"""

    def setUp(self):
        super().setUp()
        # 登記檔在**全域** `~/.fbflow`——測試不能寫到真的使用者目錄，
        # 把它指到暫存目錄（`office.ENV_OFFICE_REGISTRY`）。
        self._real_registry_env = os.environ.get(office.ENV_OFFICE_REGISTRY)
        os.environ[office.ENV_OFFICE_REGISTRY] = os.path.join(
            self.tmp, "office-registry.json")
        self.addCleanup(self._restore_registry_env)

    def _restore_registry_env(self):
        if self._real_registry_env is None:
            os.environ.pop(office.ENV_OFFICE_REGISTRY, None)
        else:
            os.environ[office.ENV_OFFICE_REGISTRY] = self._real_registry_env

    def test_辦公室被強制中止就當沒開(self):
        """行程被殺 → 登記是死網址 → 不能給人一個打不開的位址。"""
        office.register_office(self.tmp, "http://127.0.0.1:8790/office")
        # 假裝它是別的行程（pid 不存在）。
        path = office.registry_path()
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        for record in data.values():
            record["pid"] = 999999
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        found = office.lookup_office(self.tmp)
        self.assertFalse(found["running"])
        self.assertEqual(found["url"], "")

    def test_沒開就說沒開而且不給網址(self):
        found = office.lookup_office(self.tmp)
        self.assertFalse(found["running"])
        self.assertEqual(found["url"], "")

    def test_啟動會登記網址停止會撤掉(self):
        server = office.OfficeServer(self.tmp, host="127.0.0.1", port=0)
        self.addCleanup(server.stop)
        server.start()
        found = office.lookup_office(self.tmp)
        self.assertTrue(found["running"])
        self.assertTrue(found["url"].startswith("http://127.0.0.1:"))
        self.assertIn("/office", found["url"])
        server.stop()
        after = office.lookup_office(self.tmp)
        self.assertFalse(after["running"])
        self.assertEqual(after["url"], "")


class TestStatusCarriesOfficeUrl(Harness):
    """`fbflow_status` 的回覆要帶辦公室網址。"""

    def setUp(self):
        super().setUp()
        # 登記檔指到暫存目錄——測試不碰使用者家目錄裡的狀態檔。
        self._real_registry_env = os.environ.get(office.ENV_OFFICE_REGISTRY)
        os.environ[office.ENV_OFFICE_REGISTRY] = os.path.join(
            self.tmp, "office-registry.json")
        self.addCleanup(self._restore_registry_env)

    def _restore_registry_env(self):
        if self._real_registry_env is None:
            os.environ.pop(office.ENV_OFFICE_REGISTRY, None)
        else:
            os.environ[office.ENV_OFFICE_REGISTRY] = self._real_registry_env

    def _status(self):
        server = mcp_server.MCPServer(project_root=self.tmp, resident=False)
        self.addCleanup(server.close)
        coordinator = server.coordinator_for(self.tmp)
        self.assertIsNotNone(coordinator, "測試專案應該能取得協調器")
        return server._tool_status(coordinator, "ses_planner", {})

    def test_沒開辦公室時回running_false(self):
        data = self._status()["data"]
        self.assertIn("office", data)
        self.assertFalse(data["office"]["running"])
        self.assertEqual(data["office"]["url"], "")

    def test_開了辦公室就帶著網址(self):
        server = office.OfficeServer(self.tmp, host="127.0.0.1", port=0)
        self.addCleanup(server.stop)
        server.start()
        data = self._status()["data"]
        self.assertTrue(data["office"]["running"])
        self.assertIn("/office", data["office"]["url"])
        self.assertEqual(data["office"]["url"], server.url)


if __name__ == "__main__":
    unittest.main()
