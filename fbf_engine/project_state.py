"""專案的「結案」狀態——**不碰 DB 就能知道**。

為什麼要多這一份（2026-12-25）：

- **規則**：專案結案了，引擎**不該再去找那個專案**。
- 但「已結案」這件事必須在**不開 DB** 的情況下也知道——磁碟被強制卸載時，
  開 DB 會把行程直接送進 SIGBUS（實測 5 次，見
  `research/2026-12-25-disk-unmount-sigbus.md`）。所以結案時在專案根
  留一份 `fbf_engine.closed.json`：它比 DB 小、比 DB 安全、而且不依賴
  DB 還在不在。
- 這份檔案同時是「這個專案又開始用了」的開關：`join`（加入專案）與
  `reopen`（開新專案）都會把它清掉——**專案重新被工作，就重新被指向**。

這個模組**不 import store**：store 的交易守門要用到這裡的判斷，
反過來就會循環相依。判斷「正本還讀得到嗎」放在 store（它知道 DB 路徑）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

#: 結案標記的檔名（放在專案根目錄，跟正本 DB 平級）。
MARKER_NAME = "fbf_engine.closed.json"


def marker_path(project_root: str) -> str:
    """結案標記的絕對路徑。"""
    root = os.path.abspath(os.path.expanduser(project_root))
    return os.path.join(root, MARKER_NAME)


def read_marker(project_root: str) -> Optional[Dict[str, Any]]:
    """讀結案標記。沒有、讀不到、格式不對 → None（視為沒有標記）。"""
    try:
        with open(marker_path(project_root), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def closed_info(project_root: str) -> Optional[Dict[str, Any]]:
    """這個專案已結案的資訊；沒有結案 → None。"""
    data = read_marker(project_root)
    if not data or not data.get("closed_at"):
        return None
    return data


def is_closed(project_root: str) -> bool:
    """這個專案是否已結案（依標記檔，不碰 DB）。"""
    return closed_info(project_root) is not None


def write_marker(project_root: str, payload: Dict[str, Any]) -> str:
    """寫下結案標記。回傳路徑。"""
    path = marker_path(project_root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return path


def clear_marker(project_root: str) -> bool:
    """清掉結案標記（專案又被工作）。回傳有沒有清掉。"""
    path = marker_path(project_root)
    if not os.path.isfile(path):
        return False
    try:
        os.remove(path)
    except OSError:
        return False
    return True


def describe(project_root: str) -> str:
    """給人看的結案說明（放進錯誤訊息）。"""
    info = closed_info(project_root)
    if not info:
        return ""
    when = info.get("closed_at") or "（時間不明）"
    who = info.get("closed_by") or "（人不明）"
    code = info.get("project_code") or ""
    return "專案已於 %s 結案（結案者：%s%s）" % (
        when, who, "，專案代碼 %s" % code if code else "")
