"""**共用 skill 庫**的守門測試（2026-12-25，DEC-054）。

## 為什麼要守

共用庫的整套設計只值一句話：**實體只有一份，各 harness 都指過去**。
一旦壞掉，症狀很噁心：規則改了，某個 harness 還在讀舊的（或讀到不存在的），
而且要翻三個目錄才找得到原因。所以守住下面幾件事：

1. **沒有設定就沒有改變**（`library` 參數預設空字串 → 沿用舊行為）。
2. **庫裡放的是連結**，指向引擎正本——不是複製一份（否則規則會分叉）。
3. **harness 目錄指向庫**；原本是散落的實體資料夾 → **先改名備份**再換連結。
4. **使用者自己放的實體檔不動**。
5. 設定檔寫入前先備份。

每個案例都可以**把函式換回舊行為**來驗證會紅。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from fbf_engine import claude_command, opencode_command, skill_library


class LibraryDirTests(unittest.TestCase):
    """庫的路徑從哪來：環境變數 → 設定檔 → 空字串。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-lib-")
        self._home = os.environ.get("HOME")
        self._env = os.environ.get(skill_library.ENV_SKILL_LIBRARY)
        os.environ["HOME"] = self.tmp

    def tearDown(self) -> None:
        if self._home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._home
        if self._env is None:
            os.environ.pop(skill_library.ENV_SKILL_LIBRARY, None)
        else:
            os.environ[skill_library.ENV_SKILL_LIBRARY] = self._env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_都沒設定時回空字串(self) -> None:
        """預設＝不改變既有行為。"""
        os.environ.pop(skill_library.ENV_SKILL_LIBRARY, None)
        self.assertEqual(skill_library.library_dir(), "")

    def test_設定檔的路徑會被讀到(self) -> None:
        os.environ.pop(skill_library.ENV_SKILL_LIBRARY, None)
        skill_library.set_library(self.tmp)
        self.assertEqual(skill_library.library_dir(),
                         os.path.abspath(self.tmp))

    def test_環境變數優先於設定檔(self) -> None:
        """臨時換一個庫測試時不必改設定檔。"""
        other = os.path.join(self.tmp, "other")
        skill_library.set_library(other)
        os.environ[skill_library.ENV_SKILL_LIBRARY] = self.tmp
        self.assertEqual(skill_library.library_dir(), os.path.abspath(self.tmp))

    def test_寫入設定檔前先備份(self) -> None:
        """覆寫既有設定要有退路。"""
        skill_library.set_library(self.tmp)
        skill_library.set_library(self.tmp)
        backups = [n for n in os.listdir(os.path.dirname(
            skill_library.settings_path())) if ".bak-" in n]
        self.assertTrue(backups)

    def test_寫進設定檔的內容是_json(self) -> None:
        skill_library.set_library(self.tmp)
        with open(skill_library.settings_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["skill_library"], os.path.abspath(self.tmp))

    def test_clear會拿掉設定(self) -> None:
        skill_library.set_library(self.tmp)
        self.assertTrue(skill_library.clear_library())
        os.environ.pop(skill_library.ENV_SKILL_LIBRARY, None)
        self.assertEqual(skill_library.library_dir(), "")

    def test_本來就沒設定時_clear回_false(self) -> None:
        os.environ.pop(skill_library.ENV_SKILL_LIBRARY, None)
        self.assertFalse(skill_library.clear_library())


class InstallSkillTests(unittest.TestCase):
    """庫裡的 skill 資料夾：連結，不是複製。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-lib-inst-")
        self.library = os.path.join(self.tmp, "library")
        self.source = os.path.join(self.tmp, "SKILL.md")
        with open(self.source, "w", encoding="utf-8") as fh:
            fh.write("# 正本\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_建立的是指向正本的連結(self) -> None:
        """複製一份會分叉——規則改了只有一份跟得上。"""
        result = skill_library.install_skill(
            skill_library.SKILL_ID, {"SKILL.md": self.source}, library=self.library)
        target = os.path.join(self.library, skill_library.SKILL_ID, "SKILL.md")
        self.assertTrue(result["ok"])
        self.assertTrue(os.path.islink(target))
        self.assertEqual(os.path.realpath(target), os.path.realpath(self.source))

    def test_沒有設定庫時不動作(self) -> None:
        result = skill_library.install_skill(
            skill_library.SKILL_ID, {"SKILL.md": self.source}, library="")
        self.assertFalse(result["ok"])

    def test_使用者自己放的實體檔不動(self) -> None:
        home = os.path.join(self.library, skill_library.SKILL_ID)
        os.makedirs(home)
        target = os.path.join(home, "SKILL.md")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("我自己寫的\n")
        skill_library.install_skill(
            skill_library.SKILL_ID, {"SKILL.md": self.source}, library=self.library)
        with open(target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "我自己寫的\n")


class PointHarnessTests(unittest.TestCase):
    """harness 目錄指向庫。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-lib-point-")
        self.library_skill = os.path.join(self.tmp, "library", "FBF_ENGINE_MCP")
        os.makedirs(self.library_skill)
        self.harness = os.path.join(self.tmp, "skills", "FBF_ENGINE_MCP")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_指向庫(self) -> None:
        result = skill_library.point_harness(self.harness, self.library_skill)
        self.assertTrue(result["changed"])
        self.assertTrue(os.path.islink(self.harness))
        self.assertEqual(os.path.realpath(self.harness),
                         os.path.realpath(self.library_skill))

    def test_已經指向庫時不動(self) -> None:
        skill_library.point_harness(self.harness, self.library_skill)
        result = skill_library.point_harness(self.harness, self.library_skill)
        self.assertFalse(result["changed"])

    def test_原本是散落的實體資料夾會先備份(self) -> None:
        """散落的捷徑森林是這次要收拾掉的東西——但要先留退路。"""
        os.makedirs(self.harness)
        with open(os.path.join(self.harness, "SKILL.md"), "w",
                  encoding="utf-8") as fh:
            fh.write("# 舊的\n")
        result = skill_library.point_harness(self.harness, self.library_skill)
        self.assertTrue(result["backup"])
        self.assertTrue(os.path.isfile(
            os.path.join(result["backup"], "SKILL.md")))
        self.assertTrue(os.path.islink(self.harness))


class HarnessWiringTests(unittest.TestCase):
    """兩個 harness 的 `ensure_skill` 在有庫時都指向庫。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="fbf-lib-wire-")
        self._home = os.environ.get("HOME")
        os.environ["HOME"] = self.tmp
        self.library = os.path.join(self.tmp, "library")
        self.root = os.path.join(self.tmp, "engine")
        os.makedirs(os.path.join(self.root, "spec"))
        self.skill_source = os.path.join(self.root, "SKILL.md")
        with open(self.skill_source, "w", encoding="utf-8") as fh:
            fh.write("# 正本\n")
        with open(os.path.join(self.root, "README.md"), "w",
                  encoding="utf-8") as fh:
            fh.write("# 說明\n")
        self.config = os.path.join(self.tmp, "opencode.json")
        with open(self.config, "w", encoding="utf-8") as fh:
            fh.write("{}\n")

    def tearDown(self) -> None:
        if self._home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_opencode_指向庫(self) -> None:
        opencode_command.ensure_skill(self.config, self.skill_source,
                                       library=self.library)
        target = os.path.join(self.tmp, "skills", "FBF_ENGINE_MCP")
        self.assertTrue(os.path.islink(target))
        self.assertEqual(os.path.realpath(target),
                         os.path.realpath(os.path.join(
                             self.library, skill_library.SKILL_ID)))

    def test_claude_指向庫(self) -> None:
        claude_command.ensure_skill(self.skill_source, library=self.library)
        target = os.path.join(self.tmp, ".claude", "skills", "FBF_ENGINE_MCP")
        self.assertTrue(os.path.islink(target))
        self.assertEqual(os.path.realpath(target),
                         os.path.realpath(os.path.join(
                             self.library, skill_library.SKILL_ID)))

    def test_不給庫時沿用舊行為(self) -> None:
        """沒有庫 → skill 直接連到引擎正本（舊行為，不能變）。"""
        opencode_command.ensure_skill(self.config, self.skill_source)
        link = os.path.join(self.tmp, "skills", "FBF_ENGINE_MCP", "SKILL.md")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.realpath(link),
                         os.path.realpath(self.skill_source))


if __name__ == "__main__":
    unittest.main()
