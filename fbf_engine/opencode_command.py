"""**OpenCode 的斜線指令**（`/FBF_ENGINE_MCP`）與它依賴的 skill 註冊。

## 為什麼要有這個模組

OpenCode 裡有**兩種**不同的東西，觸發方式完全不同：

| 東西 | 誰觸發 | 怎麼用 |
|---|---|---|
| **skill** | **模型自己決定**要不要載入 | 模型看到描述相符就用 `skill` 工具載入 |
| **斜線指令** | **人打字** | `/FBF_ENGINE_MCP` → 展開成提示詞送進 session |

所以「把這套方法裝成 skill」**不會**讓 `/FBF_ENGINE_MCP` 存在——
實測：`/api/skill` 列得到它、`/api/command` 列不到。
想要那個斜線指令，得**另外放一個指令檔**。

指令檔放哪：跟 OpenCode 設定檔**同一層**的 `command/` 目錄
（實測 `command/` 與 `commands/` 都會被掃描；指令名＝**檔名去掉 `.md`**）。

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

#: 指令名＝指令檔名去掉 `.md`（OpenCode 的規則）。
COMMAND_NAME = "FBF_ENGINE_MCP"

#: 指令檔名。
COMMAND_FILENAME = COMMAND_NAME + ".md"

#: skill 的 id＝skill 目錄名（OpenCode 的規則：**大小寫敏感**）。
#: 與指令同名不是巧合——人在 TUI 打 `/FBF_ENGINE_MCP` 要能對到同一個東西。
SKILL_ID = COMMAND_NAME

#: 指令檔的模板。`{skill_path}` 在安裝時換成規則正本檔的實際路徑；
#: `$ARGUMENTS` **不換**——那是 OpenCode 自己展開的參數佔位符。
TEMPLATE = """---
description: "啟動 FBF ENGINE 工作流（PLANNER／THINKER／WORKER 三段接力）"
---

第一個動作：用 `skill` 工具載入 `FBF_ENGINE_MCP`（輸入 `{"id": "FBF_ENGINE_MCP"}`）。
那是這個引擎的**行為規則正本**——載入之後完全照它辦事，不要憑印象另找規則。

若 `skill` 工具回報找不到這個 skill，就直接讀這個檔案（同一份正本）：
{skill_path}

接著照規則開工：還沒加入專案就先 `fbflow_project_join`；
已經加入就先 `fbflow_register` 認領席位，然後等引擎派工。

這次要處理的事（沒有就照規則等派工）：$ARGUMENTS
"""


def command_dir(config_file: str) -> str:
    """**指令目錄**：跟 OpenCode 設定檔同一層的 `command/`。"""
    return os.path.join(os.path.dirname(os.path.abspath(config_file)), "command")


def skill_dir(config_file: str) -> str:
    """**skill 目錄**：跟 OpenCode 設定檔同一層的 `skills/`。"""
    return os.path.join(os.path.dirname(os.path.abspath(config_file)), "skills")


def render(skill_path: str = "") -> str:
    """把模板換成真正要寫出去的內容。"""
    return TEMPLATE.replace("{skill_path}", skill_path or "（找不到 SKILL.md）")


def _backup(path: str) -> str:
    """覆寫前先備份（檔名加時間戳），回傳備份路徑。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = "%s.bak-%s" % (path, stamp)
    shutil.copy2(path, target)
    return target


def install_command(config_file: str, skill_path: str = "") -> Dict[str, Any]:
    """建立（或更新）`/FBF_ENGINE_MCP` 指令檔。

    **內容一模一樣時不動它**（不寫、不備份）——重跑安裝不該製造垃圾。
    內容不同才覆寫，而且**覆寫前一定先備份**。
    """
    directory = command_dir(config_file)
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


def ensure_skill(config_file: str, skill_source: str, library: str = "") -> Dict[str, Any]:
    """確保 `FBF_ENGINE_MCP` 這個 skill 有註冊。

    **skill id＝目錄名**（OpenCode 的規則）→ 所以要有一個叫
    `FBF_ENGINE_MCP` 的目錄，裡面放 `SKILL.md`。

    **指定了共用 skill 庫時**（`library` 非空）：實體只放在共用庫一份，
    OpenCode 的 skill 目錄**指向那一份** → 所有 harness 共用同一個 skill。

    **沒給共用庫時**（預設）：沿用舊行為——
    - 已經是指向引擎 `SKILL.md` 的連結 → 不動它。
    - 是指向別處的連結 → **先備份**它指向的檔案，再重新連到引擎的正本
      （規則改了卻讀到舊的，比沒有還糟）。
    - 是實體檔 → 不動它（使用者自己放的），回報原因。
    """
    if library:
        root = os.path.dirname(os.path.abspath(skill_source))
        installed = skill_library.install_skill(SKILL_ID, {
            "SKILL.md": skill_source,
            "README.md": os.path.join(root, "README.md"),
            "工作流正本.md": os.path.join(root, "spec", "FBF ENGINE工作流.md"),
        }, library=library)
        pointed = skill_library.point_harness(
            os.path.join(skill_dir(config_file), SKILL_ID), installed.get("path", ""))
        return {"ok": True, "path": pointed.get("path", ""),
                "created": installed.get("created", False),
                "library": installed.get("path", ""),
                "backup": pointed.get("backup", ""),
                "reason": pointed.get("reason", "")}
    target_dir = os.path.join(skill_dir(config_file), SKILL_ID)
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
