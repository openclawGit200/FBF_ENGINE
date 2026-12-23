"""**OpenCode 斜線指令**的守門測試（2026-12-04，DEC-028）。

## 為什麼要守

`/FBF_ENGINE_MCP` 是**人打字才會出現**的入口：

- **skill** 是模型自己決定要不要載入 → 裝了 skill **不會**讓斜線指令存在。
- **斜線指令**是 `command/`（或 `commands/`）目錄裡的 `.md` 檔，
  指令名＝**檔名去掉 `.md`**（OpenCode 的規則）。

所以這裡守的是：

1. 指令檔名剛好是 `FBF_ENGINE_MCP.md`（改名就等於沒有 `/FBF_ENGINE_MCP`）。
2. 指令 body **保留** `$ARGUMENTS`（那是 OpenCode 自己展開的佔位符，
   被替換掉等於吃掉了使用者的輸入）。
3. 指令 body **不內嵌規則**，只叫 session 去載入 skill 正本。
4. **覆寫前一定備份**；**內容相同時不寫不備份**（重跑安裝不製造垃圾）。
5. skill 連結指向引擎正本；指向別處要先備份再改連；實體檔不動。

每個案例都可以**把函式換回舊行為**來驗證會紅。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from fbf_engine import opencode_command


class CommandInstallTests(unittest.TestCase):
    """指令檔的建立、備份、與內容。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-oc-cmd-")
        self.config = os.path.join(self.tmp, "opencode.json")
        with open(self.config, "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        self.skill_source = os.path.join(self.tmp, "SKILL.md")
        with open(self.skill_source, "w", encoding="utf-8") as fh:
            fh.write("# 正本\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _command_file(self) -> str:
        return os.path.join(self.tmp, "command", "FBF_ENGINE_MCP.md")

    def test_指令檔名剛好是_FBF_ENGINE_MCP_md(self) -> None:
        """指令名＝檔名去掉 `.md` → 檔名錯了 `/FBF_ENGINE_MCP` 就不存在。"""
        opencode_command.install_command(self.config, self.skill_source)
        self.assertTrue(os.path.isfile(self._command_file()))
        self.assertEqual(opencode_command.COMMAND_NAME, "FBF_ENGINE_MCP")

    def test_指令檔放在設定檔同一層的_command_目錄(self) -> None:
        """OpenCode 掃的是「設定檔同層」的 `command/`。"""
        result = opencode_command.install_command(self.config, self.skill_source)
        self.assertEqual(os.path.dirname(result["path"]),
                         os.path.join(self.tmp, "command"))

    def test_檔案有_frontmatter_與_description(self) -> None:
        """frontmatter 是 OpenCode 認得的那份（`description` 給人看）。"""
        opencode_command.install_command(self.config, self.skill_source)
        with open(self._command_file(), encoding="utf-8") as fh:
            body = fh.read()
        self.assertTrue(body.startswith("---\n"))
        self.assertIn("description:", body)

    def test_保留_ARGUMENTS_佔位符(self) -> None:
        """`$ARGUMENTS` 是 OpenCode 自己展開的，掉了就是吃掉使用者的輸入。"""
        opencode_command.install_command(self.config, self.skill_source)
        with open(self._command_file(), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("$ARGUMENTS", body)

    def test_指令只叫醒_skill_不內嵌規則(self) -> None:
        """規則正本只有一份（引擎的 SKILL.md），指令負責把它叫醒。"""
        opencode_command.install_command(self.config, self.skill_source)
        with open(self._command_file(), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("FBF_ENGINE_MCP", body)
        self.assertIn("skill", body)
        # 正本內容不該被複製進指令（否則規則改了就會不同步）
        self.assertNotIn("# 正本", body)

    def test_第一次安裝建立檔案且不備份(self) -> None:
        result = opencode_command.install_command(self.config, self.skill_source)
        self.assertTrue(result["changed"])
        self.assertEqual(result["backup"], "")
        self.assertEqual([n for n in os.listdir(os.path.join(self.tmp, "command"))
                          if ".bak-" in n], [])

    def test_內容不同時先備份再覆寫(self) -> None:
        """覆寫既有指令前一定要留一份。"""
        target = self._command_file()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("舊指令內容\n")
        result = opencode_command.install_command(self.config, self.skill_source)
        self.assertTrue(result["changed"])
        self.assertTrue(result["backup"])
        self.assertTrue(os.path.isfile(result["backup"]))
        with open(result["backup"], encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "舊指令內容\n")

    def test_內容相同時不寫也不備份(self) -> None:
        """重跑安裝不該製造垃圾檔。"""
        opencode_command.install_command(self.config, self.skill_source)
        result = opencode_command.install_command(self.config, self.skill_source)
        self.assertFalse(result["changed"])
        self.assertEqual(result["backup"], "")
        self.assertEqual([n for n in os.listdir(os.path.join(self.tmp, "command"))
                          if ".bak-" in n], [])


class EnsureSkillTests(unittest.TestCase):
    """skill 註冊（`skills/FBF_ENGINE_MCP/SKILL.md`）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-oc-skill-")
        self.config = os.path.join(self.tmp, "opencode.json")
        with open(self.config, "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        self.skill_source = os.path.join(self.tmp, "SKILL.md")
        with open(self.skill_source, "w", encoding="utf-8") as fh:
            fh.write("# 正本\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _link(self) -> str:
        return os.path.join(self.tmp, "skills", "FBF_ENGINE_MCP", "SKILL.md")

    def test_沒有時建立連結到引擎正本(self) -> None:
        result = opencode_command.ensure_skill(self.config, self.skill_source)
        self.assertTrue(result["created"])
        self.assertTrue(os.path.islink(self._link()))
        self.assertEqual(os.path.realpath(self._link()),
                         os.path.realpath(self.skill_source))

    def test_已經連到正本時不動(self) -> None:
        opencode_command.ensure_skill(self.config, self.skill_source)
        result = opencode_command.ensure_skill(self.config, self.skill_source)
        self.assertFalse(result["created"])

    def test_指向別處時先備份再改連(self) -> None:
        """規則改了卻讀到舊的，比沒有還糟 → 要改連，但先留一份。"""
        other = os.path.join(self.tmp, "other-SKILL.md")
        with open(other, "w", encoding="utf-8") as fh:
            fh.write("舊正本\n")
        os.makedirs(os.path.dirname(self._link()), exist_ok=True)
        os.symlink(other, self._link())
        result = opencode_command.ensure_skill(self.config, self.skill_source)
        self.assertTrue(result["created"])
        self.assertTrue(result["backup"])
        self.assertTrue(os.path.isfile(result["backup"]))
        self.assertEqual(os.path.realpath(self._link()),
                         os.path.realpath(self.skill_source))

    def test_實體檔不動(self) -> None:
        """使用者自己放的檔案，引擎不應該覆蓋。"""
        os.makedirs(os.path.dirname(self._link()), exist_ok=True)
        with open(self._link(), "w", encoding="utf-8") as fh:
            fh.write("我自己寫的\n")
        result = opencode_command.ensure_skill(self.config, self.skill_source)
        self.assertFalse(result["created"])
        with open(self._link(), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "我自己寫的\n")


if __name__ == "__main__":
    unittest.main()
