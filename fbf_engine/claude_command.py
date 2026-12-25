"""**Claude Code 的斜線指令**（`/FBF_ENGINE_MCP`）與它依賴的 skill 註冊。

## 為什麼要獨立一個模組

引擎的席位有兩種宿主：**OpenCode** 與 **Claude Code**。
兩邊的「斜線指令檔放哪」規則不同：

| 宿主 | 指令檔目錄 | skill 目錄 |
|---|---|---|
| OpenCode | `~/.config/opencode/command/` | `~/.config/opencode/skills/` |
| Claude Code | `~/.claude/commands/` | `~/.claude/skills/` |

**Claude Code 沒有 `commands/` 目錄時，`/FBF_ENGINE_MCP` 就不存在**——
送過去只會被當成普通文字（實測：`~/.claude/commands/` 整個目錄都沒建立）。
全域喚醒靠的就是這條指令 → 沒有它，喚醒就只是打字。

## 指令本體不重複規則

規則正本只有一份（引擎的 `SKILL.md`），指令只負責**把它叫醒**。
規則改了，指令不用跟著改——所以指令檔很短。

**紅線**：指令不叫 session 去跑 `fbf.py`（人類通道），
只叫它用 MCP 工具（session 自己的通道）。
"""
from __future__ import annotations

import os
import shutil
import time
from typing import Any, Dict

from . import skill_library

#: 指令名＝指令檔名去掉 `.md`（兩邊的規則一致）。
COMMAND_NAME = "FBF_ENGINE_MCP"

#: 指令檔名。
COMMAND_FILENAME = COMMAND_NAME + ".md"

#: skill 的 id＝skill 目錄名（Claude Code 的規則）。
SKILL_ID = COMMAND_NAME

#: 指令檔的模板。`{skill_path}` 在安裝時換成規則正本檔的實際路徑；
#: `$ARGUMENTS` **不換**——那是 Claude Code 自己展開的參數佔位符。
TEMPLATE = """---
description: "啟動 FBF ENGINE 工作流（PLANNER／THINKER／WORKER 三段接力）"
---

第一個動作：用 `skill` 工具載入 `FBF_ENGINE_MCP`。
那是這個引擎的**行為規則正本**——載入之後完全照它辦事，不要憑印象另找規則。

若 `skill` 工具回報找不到這個 skill，就直接讀這個檔案（同一份正本）：
{skill_path}

接著照規則開工：還沒加入專案就先 `fbflow_project_join`；
已經加入就先 `fbflow_register` 認領席位，然後等引擎派工。

這次要處理的事（沒有就照規則等派工）：$ARGUMENTS
"""


def home_dir() -> str:
    """使用者家目錄（`~`）。"""
    return os.path.expanduser("~")


def command_dir() -> str:
    """**指令目錄**：Claude Code 的使用者層級 `commands/`。"""
    return os.path.join(home_dir(), ".claude", "commands")


def skill_dir() -> str:
    """**skill 目錄**：Claude Code 的使用者層級 `skills/`。"""
    return os.path.join(home_dir(), ".claude", "skills")


def command_path() -> str:
    """指令檔的完整路徑（引擎送喚醒前會檢查它存不存在）。"""
    return os.path.join(command_dir(), COMMAND_FILENAME)


def command_exists() -> bool:
    """**這個 session 的宿主認得 `/FBF_ENGINE_MCP` 嗎？**

    沒有指令檔 → 送過去只是普通文字 → 那是噪音，不是喚醒。
    """
    return os.path.isfile(command_path())


def render(skill_path: str = "") -> str:
    """把模板換成真正要寫出去的內容。"""
    return TEMPLATE.replace("{skill_path}", skill_path or "（找不到 SKILL.md）")


def _backup(path: str) -> str:
    """覆寫前先備份（檔名加時間戳），回傳備份路徑。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = "%s.bak-%s" % (path, stamp)
    shutil.copy2(path, target)
    return target


def install_command(skill_path: str = "") -> Dict[str, Any]:
    """建立（或更新）`/FBF_ENGINE_MCP` 指令檔。

    **內容一模一樣時不動它**（不寫、不備份）——重跑安裝不該製造垃圾。
    內容不同才覆寫，而且**覆寫前一定先備份**。
    """
    directory = command_dir()
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, COMMAND_FILENAME)
    body = render(skill_path)
    existing = ""
    if os.path.isfile(target):
        with open(target, encoding="utf-8") as fh:
            existing = fh.read()
    if existing == body:
        return {"ok": True, "command": COMMAND_NAME, "path": target,
                "backup": "", "changed": False}
    backup = _backup(target) if existing else ""
    with open(target, "w", encoding="utf-8") as fh:
        fh.write(body)
    return {"ok": True, "command": COMMAND_NAME, "path": target,
            "backup": backup, "changed": True}


def ensure_skill(skill_source: str, library: str = "") -> Dict[str, Any]:
    """確保 `FBF_ENGINE_MCP` 這個 skill 有註冊（Claude Code 的 `skills/`）。

    **指定了共用 skill 庫時**（`library` 非空）：
    實體只放在共用庫一份，Claude Code 的 skill 目錄**指向那一份**
    → 所有 harness 共用同一個 skill（規則改了全部同步生效）。

    **沒給共用庫時**（預設）：沿用舊行為——
    - 已經是指向引擎 `SKILL.md` 的連結 → 不動它。
    - 是指向別處的連結 → **先備份**它指向的檔案，再重新連到引擎的正本
      （規則改了卻讀到舊的，比沒有還糟）。
    - 是實體檔 → 不動它（使用者自己放的），回報原因。

    共用庫由呼叫端（CLI）決定，**這裡不自己去讀設定**——
    行為要可預測，也要能測。
    """
    if library:
        root = os.path.dirname(os.path.abspath(skill_source))
        installed = skill_library.install_skill(SKILL_ID, {
            "SKILL.md": skill_source,
            "README.md": os.path.join(root, "README.md"),
            "工作流正本.md": os.path.join(root, "spec", "FBF ENGINE工作流.md"),
        }, library=library)
        pointed = skill_library.point_harness(
            os.path.join(skill_dir(), SKILL_ID), installed.get("path", ""))
        return {"ok": True, "path": pointed.get("path", ""),
                "created": installed.get("created", False),
                "library": installed.get("path", ""),
                "backup": pointed.get("backup", ""),
                "reason": pointed.get("reason", "")}
    target_dir = os.path.join(skill_dir(), SKILL_ID)
    target = os.path.join(target_dir, "SKILL.md")
    if os.path.islink(target):
        if os.path.realpath(target) == os.path.realpath(skill_source):
            return {"ok": True, "path": target, "created": False,
                    "reason": "已經連到引擎的 SKILL.md"}
        backup = ""
        if os.path.isfile(target):
            backup = _backup(target)
        os.remove(target)
        os.makedirs(target_dir, exist_ok=True)
        os.symlink(skill_source, target)
        return {"ok": True, "path": target, "created": True, "backup": backup,
                "reason": "原本指向別處，已改連引擎的 SKILL.md"}
    if os.path.exists(target):
        return {"ok": True, "path": target, "created": False,
                "reason": "既有實體檔，沒有動它"}
    os.makedirs(target_dir, exist_ok=True)
    os.symlink(skill_source, target)
    return {"ok": True, "path": target, "created": True, "backup": ""}
