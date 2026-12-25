"""**共用 skill 庫**：所有 harness（Claude Code／OpenCode／MiniMax Code…）指向同一份 skill。

## 為什麼要有這個

原本每個 harness 各自在自己的設定目錄裡放一份 skill 註冊
（`~/.claude/skills/FBF_ENGINE_MCP/`、`~/.config/opencode/skills/FBF_ENGINE_MCP/`…），
裡面是指向引擎正本的連結。**看起來各有一份，實際上是散落各處的捷徑森林**：

- 想找「我的 skill 在哪」得翻三個目錄；
- 每次重新安裝都會在三處各留一份備份檔（實測：`SKILL.md.bak-*` 累積了三份）；
- harness 越多，連結越多，越容易各自指向不同的地方。

**改成一個共用庫**：實體檔案只放在 `<庫>/<skill id>/` 一處，
每個 harness 的 skill 目錄**指向那一份** → 規則改了所有 harness 同步生效。

## 庫的路徑從哪來

1. 環境變數 `FBF_SKILL_LIBRARY`（最直接，開新終端機也有效）；
2. 否則讀使用者層級設定檔 `~/.config/fbf-engine/settings.json` 的 `skill_library`；
3. 都沒有 → **空字串** → 沿用舊行為（skill 直接放進 harness 目錄）。

**沒有設定就不改行為**——這是預設值，不是例外。

## 誰的 skill 放進來

這個模組**只管引擎自己的 skill**（`FBF_ENGINE_MCP`）。
其他第三方 skill（`~/.agents/skills/` 那一整池，有自己的更新機制與版本鎖）
**不動**——把它們搬進來會跟原本的更新機制打架。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any, Dict, List

#: 環境變數名：指定共用 skill 庫的位置。
ENV_SKILL_LIBRARY = "FBF_SKILL_LIBRARY"

#: 這個 skill 的 id＝skill 目錄名（所有 harness 的規則一致）。
SKILL_ID = "FBF_ENGINE_MCP"

#: 使用者層級設定檔（放共用庫路徑等「這台機器的設定」）。
SETTINGS_DIR = os.path.join(".config", "fbf-engine")
SETTINGS_FILE = "settings.json"


def settings_path() -> str:
    """使用者層級設定檔的完整路徑。"""
    return os.path.join(os.path.expanduser("~"), SETTINGS_DIR, SETTINGS_FILE)


def _read_settings() -> Dict[str, Any]:
    path = settings_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def library_dir() -> str:
    """共用庫的路徑；沒有設定就回空字串（沿用舊行為）。

    環境變數優先於設定檔——臨時換一個庫測試時不必改設定。
    """
    env = os.environ.get(ENV_SKILL_LIBRARY, "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    value = str(_read_settings().get("skill_library") or "").strip()
    if value:
        return os.path.abspath(os.path.expanduser(value))
    return ""


def set_library(path: str) -> str:
    """把共用庫路徑寫進使用者層級設定檔，回傳實際寫入的路徑。

    寫入前先備份既有設定檔（覆寫既有設定要有退路）。
    """
    target = os.path.abspath(os.path.expanduser(path.strip()))
    settings = _read_settings()
    settings["skill_library"] = target
    dest = settings_path()
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isfile(dest):
        shutil.copy2(dest, _stamped(dest))
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, ensure_ascii=False, indent=2)
    return target


def clear_library() -> bool:
    """把設定檔裡的共用庫路徑拿掉（環境變數仍然優先）。

    回傳 `True`＝有拿掉；`False`＝本來就沒設定。
    """
    settings = _read_settings()
    if "skill_library" not in settings:
        return False
    settings.pop("skill_library")
    dest = settings_path()
    if os.path.isfile(dest):
        shutil.copy2(dest, _stamped(dest))
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, ensure_ascii=False, indent=2)
    return True


def skill_home(skill_id: str, library: str = "") -> str:
    """共用庫裡某個 skill 的資料夾路徑。

    **空字串就是「沒有庫」**——不會偷偷改用設定檔裡的那個。
    要用設定檔裡的路徑，呼叫端自己先問 `library_dir()`。
    """
    if not library:
        return ""
    return os.path.join(library, skill_id)


def install_skill(skill_id: str, files: Dict[str, str],
                  library: str = "") -> Dict[str, Any]:
    """在共用庫裡建立（或更新）一個 skill 資料夾。

    `files`＝`{檔名: 正本路徑}`。**每個檔案都是指向正本的連結**——
    實體檔只有一份（引擎裡那份），庫裡只是捷徑，所以規則改了立刻生效。

    回傳 `{"ok", "path", "created", "links", "skipped"}`。
    """
    home = skill_home(skill_id, library)
    if not home:
        return {"ok": False, "path": "", "created": False, "links": [],
                "skipped": [], "reason": "沒有設定共用 skill 庫"}
    os.makedirs(home, exist_ok=True)
    links: List[str] = []
    skipped: List[str] = []
    for name, source in files.items():
        if not source or not os.path.exists(source):
            skipped.append(name)
            continue
        target = os.path.join(home, name)
        if os.path.islink(target):
            if os.path.realpath(target) == os.path.realpath(source):
                links.append(name)
                continue
            os.remove(target)
        elif os.path.exists(target):
            # **實體檔不動**（使用者自己放的）——只回報，不覆蓋。
            skipped.append(name)
            continue
        os.symlink(source, target)
        links.append(name)
    return {"ok": True, "path": home, "created": True, "links": links,
            "skipped": skipped}


def point_harness(harness_skill_dir: str, library_skill_dir: str) -> Dict[str, Any]:
    """讓 harness 的 skill 目錄指向共用庫裡的那一份。

    - 已經指向共用庫 → 不動它。
    - 原本是實體資料夾或別處的連結 → **先改名備份**再換成指向共用庫的連結。
    """
    if not library_skill_dir:
        return {"ok": False, "path": harness_skill_dir, "changed": False,
                "backup": "", "reason": "沒有設定共用 skill 庫"}
    if os.path.islink(harness_skill_dir):
        if os.path.realpath(harness_skill_dir) == os.path.realpath(library_skill_dir):
            return {"ok": True, "path": harness_skill_dir, "changed": False,
                    "backup": "", "reason": "已經指向共用庫"}
        backup = _backup_dir(harness_skill_dir)
        os.symlink(library_skill_dir, harness_skill_dir)
        return {"ok": True, "path": harness_skill_dir, "changed": True,
                "backup": backup, "reason": "原本指向別處，已改指向共用庫"}
    if os.path.isdir(harness_skill_dir):
        backup = _backup_dir(harness_skill_dir)
        os.symlink(library_skill_dir, harness_skill_dir)
        return {"ok": True, "path": harness_skill_dir, "changed": True,
                "backup": backup, "reason": "原本是散落的 skill 資料夾，已改指向共用庫"}
    os.makedirs(os.path.dirname(harness_skill_dir), exist_ok=True)
    os.symlink(library_skill_dir, harness_skill_dir)
    return {"ok": True, "path": harness_skill_dir, "changed": True,
            "backup": "", "reason": "已指向共用庫"}


def harness_skill_dirs() -> Dict[str, str]:
    """各 harness 的 skill 目錄（使用者層級）。

    - `claude`：Claude Code（`~/.claude/skills/`）
    - `opencode`：OpenCode（`~/.config/opencode/skills/`，跟設定檔同一層）
    - `opencode-legacy`：舊版 OpenCode 的全域目錄（`~/.opencode/skills/`）
    - `minimax`：MiniMax Code（`~/.minimax/skills/`）

    官方文件（opencode.ai/docs/skills）列的掃描位置：
    `~/.config/opencode/skills`、`~/.claude/skills`、`~/.agents/skills`（相容）、
    專案層 `.opencode/skills`／`.claude/skills`／`.agents/skills`。
    所以**第三方那一池 skill 放在 `~/.agents/skills`**，把它指到共用庫，
    三個 harness 就都讀同一份實體（見 README §3.3b）。
    """
    home = os.path.expanduser("~")
    return {
        "claude": os.path.join(home, ".claude", "skills"),
        "opencode": os.path.join(home, ".config", "opencode", "skills"),
        "opencode-legacy": os.path.join(home, ".opencode", "skills"),
        "minimax": os.path.join(home, ".minimax", "skills"),
    }


def describe(path: str) -> str:
    """描述某個 skill 目錄現在是什麼狀態（給人看的）。"""
    if not os.path.exists(path) and not os.path.islink(path):
        return "不存在"
    if os.path.islink(path):
        return "指向 %s" % os.path.realpath(path)
    return "實體目錄"


def _stamped(path: str) -> str:
    """檔名加時間戳（備份用）。"""
    return "%s.bak-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))


def _backup_dir(path: str) -> str:
    """把一個目錄（或連結）改名當備份（回傳新路徑）。"""
    target = _stamped(path)
    shutil.move(path, target)
    return target
