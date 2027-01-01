"""FBF ENGINE 的 **MCP 介面層**：session 與正本之間唯一的門。

規格第 11 節（契約）：
- 所有工具回覆同一外殼：
  成功 `{"ok": true, "data": {...}}`
  失敗 `{"ok": false, "code": "穩定代碼", "message": "人可讀說明", "details": {...}}`
- **失敗不得偷偷改正本。**
- 工具的 `project` 由 host 綁定，**不讓 session 自報路徑**。
- 每個寫入工具都要求有效 task、符合角色、`expected_version` 等於正本版本。
- MCP 在入口檢查型別、欄目白名單與大小上限，**再交 workflow**。

---

## 兩個範圍（這是本檔最重要的設計）

| 範圍 | 誰的東西 | 放哪 |
|---|---|---|
| **MCP 安裝範圍** | 引擎程式碼。**沒有任何專案資料，也沒有專案註冊表** | MCP 根目錄 |
| **專案範圍** | 工單、角色、需求、憑證、回執 | **加入這個 MCP 的那個專案自己的目錄** |

**安裝 MCP 不需要任何專案、任何角色。** 安裝只是把引擎的入口放進 OpenCode 設定。

某個專案要用這個 MCP 推動工作流時，它才**自己加入**：
1. 在自己的 `opencode.json` 裡加這個 MCP，並帶 `FBF_PROJECT_ROOT=<該專案>`；
2. 建立角色席位（`fbf.py role add`），session 才認領（`fbflow_register`）。

**「交付目錄」永遠是那個加入的專案的目錄**——不是 MCP 根目錄，
也不是另外開一個專用目錄。

---

## 身分：兩道

1. **host 綁定（主證據）**：OpenCode 在 `CallToolRequest.params._meta["ai.opencode/sessionID"]`
   帶入呼叫者的 session id。這是 host 塞的，**不是 session 自報的**。
   （備援：環境變數 `FBF_SESSION_TOKEN` 對到專案憑證表。）
2. **session UUID（附加校驗）**：註冊時由 MCP 發給該 session，
   **只出現在它自己的私有提示詞裡**；資料庫只存雜湊。

**兩道都過才放行寫入。** 缺任一 → `G-SESSION-UNVERIFIED`。

**人類控制命令（init／requirement confirm／engine status／engine tick --once／
awaiting list／awaiting resolve／project close）不在這裡**——它們走 CLI，
不得掛在 session 可見的 MCP 工具上。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

from . import (compact, engine, office, paths, project, project_state, prompts,
               store, workflow)

#: MCP 協定版本
PROTOCOL_VERSION = "2024-11-05"

#: 伺服器識別
SERVER_NAME = "fbf-engine-mcp"
SERVER_VERSION = "1.1.0"

#: 環境變數：host 綁定的專案根（**專案層** opencode.json 設定它）
ENV_PROJECT_ROOT = "FBF_PROJECT_ROOT"

#: 環境變數：host 綁定的 session token（備援的身分來源）
ENV_SESSION_TOKEN = "FBF_SESSION_TOKEN"  # noqa: S105  # 理由：這是狀態字串或環境變數名，不是密碼

#: 環境變數：宿主終端 handle（host CLI 設定給終端裡的程式，模型改不了）
#: → 與 OpenCode `_meta` 同級的**主證據**：host 綁定。
ENV_TERMINAL_HANDLE = "ORCA_TERMINAL_HANDLE"

#: 憑證檔（人類寫的，模型碰不到）
CREDENTIALS_DIR = ".fbf"
CREDENTIALS_FILE = "credentials.json"

#: OpenCode 在 tools/call 裡帶 session id 的位置
META_SESSION_KEY = "ai.opencode/sessionID"

#: payload 大小上限（1 MiB）
MAX_PAYLOAD_BYTES = 1024 * 1024

#: 穩定錯誤代碼
CODE_UNKNOWN_FIELD = "INPUT-UNKNOWN-FIELD"
CODE_CONTENT_MISSING = "CONTENT-MISSING"
CODE_TASK_STALE = "TASK-STALE"
CODE_ROLE_DENIED = "ROLE-DENIED"
CODE_SESSION_UNVERIFIED = "G-SESSION-UNVERIFIED"

#: `G-SESSION-UNVERIFIED` 的訊息——**一定要寫出下一步**。
#:
#: 這個錯最常見的原因是「session 註冊時拿到的專屬 UUID 不在目前的上下文裡」
#: （多半被上下文收合清掉了；那組 UUID **只存在於對話裡**，正本只存雜湊
#: → 引擎**給不回舊值**）。
#:
#: 實測 2026-12-01：角色只會回報「我拿不到 UUID」然後停擺 → 那張單卡死，
#: 最後要人把 UUID 貼回去。**出路就在引擎手裡**：重新認領（`fbflow_register`）
#: 會發一組新的 UUID → 訊息裡直接寫出來，不要讓角色去猜或回報上來。
SESSION_UNVERIFIED_MESSAGE = (
    "UUID 不符或沒帶。這個 session 在註冊時拿到一組專屬 UUID，"
    "每次寫入都要帶上它（只有你知道）。"
    "**如果你現在的上下文裡沒有那組 UUID**（多半是上下文收合把它清掉了；"
    "正本只存雜湊、引擎給不回舊值）→ 呼叫 "
    "`fbflow_register(role=<你的角色>, short_name=<你的簡稱>)` 重新認領席位，"
    "它會回給你一組新的專屬 UUID，然後立刻用新的 UUID 重交這一次。")
CODE_PROJECT_UNRESOLVED = "G-PROJECT-UNRESOLVED"
CODE_PROJECT_NOT_INITIALIZED = "G-PROJECT-NOT-INITIALIZED"
CODE_PROJECT_CORRUPTED = "G-PROJECT-CORRUPTED"
CODE_RECEIPT_PENDING = "RECEIPT-PENDING"
CODE_INPUT_INVALID = "INPUT-INVALID"
CODE_WORK_REJECTED = "WORK-REJECTED"
CODE_WORK_SUPERSEDED = "WORK-SUPERSEDED"
CODE_WORK_SUPERSEDE_DENIED = "WORK-SUPERSEDE-DENIED"
CODE_NOT_FOUND = "NOT-FOUND"
CODE_INTERNAL = "INTERNAL"


def ok(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "data": data}


def _force_utf8(stream: Any, errors: str = "strict") -> None:
    """把一個文字流設成 UTF-8（stdio 契約要求）。

    已經是 UTF-8 就什麼都不做；不支援 `reconfigure` 的流（例如測試注入的
    `io.StringIO`）直接略過。**這裡不能看環境變數**——stdio 契約要求的就是
    UTF-8，讓 `PYTHONIOENCODING` 或主控台字碼頁決定會讓握手在某些機器上壞掉。
    """
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is None:
        return
    try:
        reconfigure(encoding="utf-8", errors=errors)
    except (ValueError, OSError, LookupError):
        pass


def fail(code: str, message: str, **details: Any) -> Dict[str, Any]:
    return {"ok": False, "code": code, "message": message, "details": details}


def _gap_code_of(message: str) -> str:
    """**從守衛的訊息裡取出缺口代碼**。

    守衛的訊息格式是「`<缺口代碼>`：<說明>」——取不到就當一般輸入問題。
    """
    head = str(message or "").split("：", 1)[0].strip()
    return head if head in workflow.GAP_HINTS else CODE_CONTENT_MISSING


# ---------------------------------------------------------------- 工具定義

def _schema(properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


_STR = {"type": "string"}
_INT = {"type": "integer"}
_OBJ = {"type": "object"}
_ARR = {"type": "array"}

#: 工具表。每個工具都有：誰能呼叫、參數白名單、必填欄位。
#: **這份表同時是 MCP `tools/list` 的來源**——不另寫一份 schema 文件。
TOOLS: List[Dict[str, Any]] = [
    {
        "name": "fbflow_project_join",
        "title": "把這個專案加入 FBF ENGINE",
        "description": (
            "讓目前工作目錄成為一個 FBF 專案：建立正本（fbf_engine.db）、"
            "建立 PLANNER／THINKER／WORKER 三個席位、把這個 MCP 寫進該專案的"
            "設定檔（帶 FBF_PROJECT_ROOT），並把這個 session 綁到該專案。"
            "**新專案的第一個動作就是這個**——呼叫後其他工具才會開始工作。"
            "只能加入目前工作目錄或它的子目錄；不給路徑就用目前工作目錄。"
            "已經是專案時不會洗掉既有資料，只會補上缺的部分。"),
        "for_roles": None,
        "allowed": {"project_root", "name"},
        "required": [],
        "inputSchema": _schema({
            "project_root": _STR,
            "name": _STR,
        }, []),
    },
    {
        "name": "fbflow_register",
        "title": "註冊角色",
        "description": "把這個 session 綁到本專案的一個角色席位，取回專屬提示詞（含專屬 UUID）。"
                       "**每個 session 只能註冊一次。**",
        "for_roles": None,
        "allowed": {"role", "short_name", "agent"},
        "required": ["role", "short_name"],
        "inputSchema": _schema({
            "role": {"type": "string", "enum": ["PLANNER", "THINKER", "WORKER"]},
            "short_name": _STR,
            "agent": _STR,
        }, ["role", "short_name"]),
    },
    {
        "name": "fbflow_request_seat_release",
        "title": "請人釋放席位",
        "description": "席位被別的 session 占著、你要接手時，**請人釋放**它。"
                       "這個工具**只送出請求，不會自己釋放**："
                       "引擎會把問題送到你的通道（宿主終端或這個 OpenCode session），"
                       "**人**回覆同意之後，引擎才會釋放席位、並保留給你；"
                       "之後你再呼叫 `fbflow_register` 認領它。"
                       "席位是空的話不用呼叫這裡——直接 `fbflow_register`。"
                       "（為什麼要人點頭：釋放等於宣告「那個 session 不行了」，"
                       "那是人的判斷，不是機器的。）",
        "for_roles": None,
        "allowed": {"role", "short_name", "reason"},
        "required": ["role", "short_name", "reason"],
        "inputSchema": _schema({
            "role": {"type": "string", "enum": ["PLANNER", "THINKER", "WORKER"]},
            "short_name": _STR,
            "reason": _STR,
        }, ["role", "short_name", "reason"]),
    },
    {
        "name": "fbflow_read",
        "title": "讀取正本",
        "description": "讀工單／ISSUE／里程碑／需求／工作指示的角色可見正本快照（含 version 與交接）。",
        "for_roles": None,
        "allowed": {"target_kind", "target_id"},
        "required": ["target_kind", "target_id"],
        "inputSchema": _schema({
            "target_kind": {"type": "string",
                            "enum": ["work", "issue", "milestone", "requirement",
                                     "instruction"]},
            "target_id": _STR,
        }, ["target_kind", "target_id"]),
    },
    {
        "name": "fbflow_report_work",
        "title": "回報工單這一棒",
        "description": "交出這一棒的成果。**不轉狀態**——狀態只由協調器推進。"
                       "同一組參數重送會回傳原本的 submission ID（冪等）。",
        "for_roles": None,
        "allowed": {"task_id", "work_id", "expected_version", "stage", "payload",
                    "message_id", "session_uuid"},
        "required": ["task_id", "work_id", "expected_version", "payload",
                     "message_id"],
        "inputSchema": _schema({
            "task_id": _STR,
            "work_id": _STR,
            "expected_version": _INT,
            "stage": {"type": "string",
                      "description": "可留空：引擎依 task_id 判斷這一棒"
                                     "（提示詞不帶工作狀態，spec 第 70 行）"},
            "payload": _OBJ,
            "message_id": _STR,
            "session_uuid": {"type": "string",
                             "description": "註冊時發給你的專屬 UUID（只有你知道）"},
        }, ["task_id", "work_id", "expected_version", "payload", "message_id",
            "session_uuid"]),
    },
    {
        "name": "fbflow_report_issue",
        "title": "回報 ISSUE 這一棒",
        "description": "交出 ISSUE 這一棒的處理結果。**不轉狀態**。",
        "for_roles": None,
        "allowed": {"task_id", "issue_id", "expected_version", "stage", "payload",
                    "message_id", "session_uuid"},
        "required": ["task_id", "issue_id", "expected_version", "payload",
                     "message_id"],
        "inputSchema": _schema({
            "task_id": _STR,
            "issue_id": _STR,
            "expected_version": _INT,
            "stage": {"type": "string",
                      "description": "可留空：引擎依 task_id 判斷這一棒"},
            "payload": _OBJ,
            "message_id": _STR,
            "session_uuid": _STR,
        }, ["task_id", "issue_id", "expected_version", "payload", "message_id",
            "session_uuid"]),
    },
    {
        "name": "fbflow_report_milestone",
        "title": "回報里程碑檢視",
        "description": "段末對照 outcome 的結果。動作只可選 continue／add_work／await_human。",
        "for_roles": None,
        "allowed": {"task_id", "milestone_id", "expected_version", "action", "reason",
                    "new_works", "session_uuid"},
        "required": ["task_id", "milestone_id", "expected_version", "action"],
        "inputSchema": _schema({
            "task_id": _STR,
            "milestone_id": _STR,
            "expected_version": _INT,
            "action": {"type": "string", "enum": list(workflow.MS_REVIEW_ACTIONS)},
            "reason": _STR,
            "new_works": _ARR,
            "session_uuid": _STR,
        }, ["task_id", "milestone_id", "expected_version", "action", "session_uuid"]),
    },
    {
        "name": "fbflow_report_project_review",
        "title": "回報專案結案檢視",
        "description": "**專案層級**的結案判定：把產出跟任務目標比一比。"
                       "動作只可選 complete（達成→標專案結案）／add_work（未達成→補工單）／"
                       "await_human（停下等人）。"
                       "**同一個回報也要交引擎改善建議**（improvements）——"
                       "這是結案後的引擎復盤，依據是退件紀錄。"
                       "**動作是 complete 時還要交 `log_reconciliation`**（逐項對帳本輪的"
                       "岔路：logged／backfilled／not_a_decision）——漏了會被整批退回。",
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "expected_version", "action", "reason",
                    "new_works", "improvements", "log_reconciliation", "session_uuid"},
        "required": ["task_id", "expected_version", "action", "session_uuid"],
        "inputSchema": _schema({
            "task_id": _STR,
            "expected_version": _INT,
            "action": {"type": "string", "enum": list(workflow.PR_REVIEW_ACTIONS)},
            "reason": _STR,
            "new_works": {"type": "array",
                          "description": "action=add_work 時要補的工單："
                                         "[{title, requirement_id, content, expected_outputs, "
                                         "validation_layers?, layer_ownership?}]。"
                                         "**validation_layers 建議填**（這張單要驗哪幾層）；"
                                         "不填就用該需求宣告的層。"},
            "improvements": {"type": "array",
                             "description": "引擎改善建議（復盤產出）："
                                            "[{target, suggestion, reason}]；沒有就交 []"},
            "log_reconciliation": {
                "type": "array",
                "description": "**結案對帳**（action=complete 時必填）："
                               "陣列逐項對應派工提示詞裡的對帳清單每一個 key，"
                               "每筆 {key, status, log_id, backfill, reason}。"
                               "status 只能 logged（已有紀錄，給 log_id）／"
                               "backfilled（漏記，現在補，給 backfill）／"
                               "not_a_decision（不是岔路決定，給 reason）。",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": _STR,
                        "status": {"type": "string",
                                   "enum": list(workflow.LOG_RECONCILIATION_STATUSES)},
                        "log_id": _INT,
                        "backfill": _OBJ,
                        "reason": _STR,
                    },
                    "required": ["key", "status"],
                },
            },
            "session_uuid": _STR,
        }, ["task_id", "expected_version", "action", "session_uuid"]),
    },
    {
        "name": "fbflow_report_post_close",
        "title": "回報結案後的改善詢問結果",
        "description": "**專案結案後**引擎主動問的三個問題，你問完 USER 後回報結果："
                       "①MCP 改善意見 ②搭配 SKILL 的改善意見 "
                       "③從這次工作分析出新的 SKILL。"
                       "**USER 說不要的那一項就不要給**（省略那個 key）；"
                       "全部不要就交 {}。",
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "expected_version", "answers", "session_uuid"},
        "required": ["task_id", "expected_version", "answers", "session_uuid"],
        "inputSchema": _schema({
            "task_id": _STR,
            "expected_version": _INT,
            "answers": {"type": "object",
                        "description": "USER 的選擇與內容："
                                       "{mcp_improvements: [{target, suggestion, reason}],"
                                       " skill_improvements: [{skill, target, suggestion, reason}],"
                                       " new_skill: {name, purpose, source}}。"
                                       "USER 不要的就省略那個 key。"},
            "session_uuid": _STR,
        }, ["task_id", "expected_version", "answers", "session_uuid"]),
    },
    {
        "name": "fbflow_rule_review_complete",
        "title": "交規則審查的結果（逐筆候選判定）",
        "description": (
            "**規則審查**（2027-01-01 完整規劃 8.2a）：候選規則**逐筆**判定——"
            "升級成守衛（機械可判）、判成技能（判斷題）、還是判否決（附理由）。\n"
            "**漏一筆就退件**（`rule.unjudged`）；長期沒投遞的經驗也要逐筆判"
            "保留或退場。\n"
            "**強度階梯**（由強到弱）：architecture 架構 → type_lint 型別或靜態檢查 →"
            " test 測試 → doc 文件一行。選了較弱的一級，`weaker_reasons` 要**逐級**"
            "寫明更上面每一級為什麼做不到。\n"
            "判 `guard` 要達門檻（出現 ≥3 次且跨 ≥2 張工單，或人裁示過）；"
            "判 `skill` 只能是 `doc`；`type_lint` 的 `error_message_fix` 要寫明修法"
            "（改用／改成／不要用）。\n"
            "**新候選若與既有守衛或經驗提醒矛盾，要在 `conflicts` 裡明示衝突點"
            "並請人裁決，不准靜默並存。**"),
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "expected_version", "judgments", "session_uuid"},
        "required": ["task_id", "expected_version", "judgments", "session_uuid"],
        "inputSchema": _schema({
            "task_id": _STR,
            "expected_version": _INT,
            "judgments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "candidate_id": {"type": "integer",
                                         "description": "候選規則編號"},
                        "verdict": {"type": "string",
                                    "enum": ["guard", "skill", "reject"]},
                        "strength_level": {"type": "string",
                                            "enum": ["architecture", "type_lint",
                                                     "test", "doc"]},
                        "weaker_reasons": {
                            "type": "object",
                            "description": "選了較弱的一級時，逐級寫明更強級別"
                                           "為什麼做不到（鍵是級別名）"},
                        "error_message_fix": _STR,
                        "reject_reason": _STR,
                        "counterexample": _STR,
                        "confidence": {"type": "number"},
                        "category": {"type": "string"},
                        "conflicts": {"type": "array",
                                      "description": "與既有守衛或經驗提醒的矛盾點"
                                                     "（要請人裁決）"},
                        "note_id": {"type": "integer",
                                    "description": "長期沒投遞的經驗編號"
                                                   "（verdict 填 keep／retire）"},
                    },
                },
                "description": "逐筆候選的判定清單；漏判任一筆就退件。",
            },
            "session_uuid": _STR,
        }, ["task_id", "expected_version", "judgments", "session_uuid"]),
    },
    {
        "name": "fbflow_requirement_draft",
        "title": "儲存需求草稿",
        "description": "儲存或更新待人確認的需求草稿。更新須提供正本版本。"
                       "**validation_layers 必填**：這需求要驗到哪一層"
                       "（邏輯／鏈路／產出）——層級屬於需求，GRILL 訪談時問清楚、"
                       "隨需求凍結，PLANNER 不得自行決定。"
                       "**premortem 必填**：事前驗尸倒推的 3 個死因與對策——"
                       "需求沒倒推過最致命的死因，就不該被確認。",
        "for_roles": ["PLANNER"],
        "allowed": {"text", "criterion", "validation_layers",
                    "premortem", "requirement_id", "expected_version"},
        "required": ["text", "criterion"],
        "inputSchema": _schema({
            "text": _STR,
            "criterion": _STR,
            "validation_layers": {
                "type": "array", "items": {"type": "string"},
                "description": ("這需求要驗到哪一層：logic（邏輯，mock 可驗）／"
                                "chain（鏈路，上下游真的動，必須真打）／"
                                "output（產出，真產出＋人工看）。"
                                "含「history 真的回 X」「API 真的收到」字樣的條款"
                                "**必須**含 chain——引擎會擋。"),
            },
            "premortem": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"cause": _STR, "mitigation": _STR},
                    "required": ["cause", "mitigation"],
                },
                "description": ("事前驗尸：**剛好 3 筆**，每筆是"
                                "{cause: 什麼事會讓這整件事歸零, "
                                "mitigation: 對策}。對策要能寫進需求或成為"
                                "要問人的問題——引擎會擋不完整或數量不對的。"),
            },
            "requirement_id": _STR,
            "expected_version": {"type": "integer"}},
            ["text", "criterion", "validation_layers"]),
    },
    {
        "name": "fbflow_grill_notes_complete",
        "title": "交出訪談紀錄",
        "description": (
            "**交出這一輪的 GRILL ME 訪談紀錄**（2026-12-29 DEC-062）："
            "幾輪問了什麼、使用者怎麼答、還有什麼沒問完。"
            "形狀：{\"covers\":[\"R-001\"],\"rounds\":[{\"questions\":[{\"id\","
            "\"question\",\"recommendation\",\"answer\"}],\"open\":[],"
            "\"assumptions\":[]}]}。"
            "**`covers` 必填**＝這一場訪談決定了哪幾條需求（**可以涵蓋多條**，"
            "一次問完不要拆成很多場；專案層級的第一次訪談寫空陣列）。"
            "列到不存在的需求 → `grill.cover_unknown`；"
            "沒涵蓋這一棒被派去訪談的那條 → `grill.target_not_covered`。"
            "**`open` 與 `assumptions` 必須是陣列**——"
            "不為空**不會擋你收尾**（訪談結束由你判斷），"
            "但**人會在確認需求之前看到你寫了什麼**→ 誠實寫出來。"
            "**`answer` 要逐字引用使用者的回話**（不是你的轉述）。"
            "沒有交件 → 需求不准被確認。"
            "**引擎管下限，模型管上限**：它只擋資料錯誤"
            "（沒交、形狀不對、答案空白、id 不存在）；"
            "訪談「多深入、多徹底」只有智能與使用者管得了。"),
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "interview"},
        "required": ["task_id", "interview"],
        "inputSchema": _schema({"task_id": _STR, "interview": _OBJ},
                                ["task_id", "interview"]),
    },
    {
        "name": "fbflow_decompose_complete",
        "title": "完成拆單",
        "description": "提交拆單完成。引擎確認每項有效需求已有工單才放行。",
        "for_roles": ["PLANNER"],
        "allowed": {"task_id"},
        "required": ["task_id"],
        "inputSchema": _schema({"task_id": _STR}, ["task_id"]),
    },
    {
        "name": "fbflow_design_notes_complete",
        "title": "交出設計決策回報",
        "description": ("**交出這一關的產出**（2026-12-29 使用者指示）："
                        "GRILL ME 之後、拆單之前，把你想到、但需求裡沒寫的"
                        "**品味與設計決策**（附上考慮過的其他選項）交給使用者。"
                        "交完這一棒結束，**下一段（拆單）才會被派**。"
                        "notes 放給使用者看的那份清單原文"
                        "（真的沒有，也要明講「沒有」）。"
                        "**design_decisions**（2026-12-31 完整規劃 10.9.9）："
                        "每項決策逐項填三個判準——"
                        "state_owner（狀態歸誰管）、one_way（是不是單向門）、"
                        "caller_knowledge（呼叫者要知道什麼）；缺一項交不進去。"),
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "notes", "design_decisions"},
        "required": ["task_id", "notes"],
        "inputSchema": _schema({
            "task_id": _STR,
            "notes": _STR,
            "design_decisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": True,
                    "required": ["title", "state_owner", "one_way",
                                 "caller_knowledge"],
                    "properties": {
                        "title": _STR,
                        "state_owner": _STR,
                        "one_way": {"type": "boolean"},
                        "caller_knowledge": _STR,
                    },
                },
                "description": ("設計決策清單（可以空陣列——真的沒有設計決策時，"
                                "notes 要明講「沒有」）。"),
            },
        }, ["task_id", "notes"]),
    },
    {
        "name": "fbflow_report_capacity",
        "title": "回報產能諮詢的答案",
        "description": "**回報使用者對「要不要多開席位」的決定**（2026-12-04 DEC-025）。"
                       "引擎看到「席位閒著、待做的單全卡在前置依賴」時會派一棒給 PLANNER，"
                       "PLANNER **去問使用者**之後，用這個工具把答案帶回來。"
                       "`decision` 只能是四個："
                       "`add_seats`（要加席位，note 必須寫明角色與數量，例如「WORKER ×1」）／"
                       "`keep_as_is`（照現況）／"
                       "`open_parallel_work`（要另外開一張不依賴前置的單）／"
                       "`relax_dependency`（要放寬 depends_on 語意＝改規格）。"
                       "**使用者還沒回答就不要呼叫**——沒回答不是「不用」。",
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "decision", "note"},
        "required": ["task_id", "decision"],
        "inputSchema": _schema({
            "task_id": _STR,
            "decision": {"type": "string",
                         "enum": ["add_seats", "keep_as_is",
                                  "open_parallel_work", "relax_dependency"]},
            "note": _STR,
        }, ["task_id", "decision"]),
    },
    {
        "name": "fbflow_work_create",
        "title": "建立工單",
        "description": "建立一張工單（狀態 backlog）。需求必須已由人類確認。"
                       "`skill`＝搭配的專案 SKILL（spec：PLANNER 填寫）。"
                       "**validation_layers 必填**：這張單驗哪幾層，"
                       "必須是需求的層級的子集；需求宣告但這張單不驗的層，"
                       "要用 `layer_ownership` 指明歸屬哪張單（沒歸屬＝責任真空，引擎會擋）。",
        "for_roles": ["PLANNER"],
        "allowed": {"title", "requirement_id", "content", "expected_outputs",
                    "milestone_id", "skill", "depends_on", "contract_on",
                    "validation_layers", "layer_ownership", "work_kind",
                    "shared_files", "reused_tool_ids"},
        "required": ["title", "requirement_id", "content"],
        "inputSchema": _schema({
            "title": _STR,
            "requirement_id": _STR,
            "content": _STR,
            "expected_outputs": _ARR,
            "depends_on": {"type": "array", "items": {"type": "string"},
                           "description": "必須先結案的既有工單 ID"},
            "contract_on": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": ("契約先行（DUMMY）依賴：「前置工單 ID → 契約摘要」。"
                                "用在相依但可並行的單——等的是前置的**契約**"
                                "（介面／資料格式／假產出），不是等它結案；"
                                "前置還在做的時候這張單就能開工。"
                                "但**必須另外開一張一致性比對工單**"
                                "（depends_on 列出全部相關工單）比對真實產出。"),
            },
            "validation_layers": {
                "type": "array", "items": {"type": "string"},
                "description": ("這張單驗哪幾層：logic（邏輯）／chain（鏈路）／"
                                "output（產出）。必須是需求宣告的層的子集。"),
            },
            "layer_ownership": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": ("需求宣告、但這張單不驗的層，歸屬哪張單："
                                "「層 → 工單 ID」（例 {\"chain\": \"W-011\"}）。"
                                "每一層都要有歸屬方——沒有歸屬＝責任真空，"
                                "「上游說成功、下游沒動作」就是這樣發生的。"),
            },
            "milestone_id": _STR,
            "skill": {"type": "string",
                      "description": "搭配的專案 SKILL（這張單用哪一套方法做）"},
            "work_kind": {"type": "string",
                          "enum": ["feature", "bugfix", "refactor"],
                          "description": "工單種類：feature（新功能）／"
                                         "bugfix（修錯誤）／refactor（重構）。"
                                         "**修錯誤的單結案前必須先清除錯誤示例**。"},
            "shared_files": {
                "type": "array", "items": {"type": "string"},
                "description": ("**這張單會寫、且可能與別人重疊的檔案**"
                                "（2026-12-31 完整規劃 10.9.5）——"
                                "切單先把檔案範圍分開，能不重疊就不要重疊；"
                                "分不開的檔案在這裡宣告，"
                                "引擎會讓寫同一檔案的**施工棒串行**。"
                                "**不要漏報來換平行**（漏報＝兩名施工者同時寫同一檔案）。"),
            },
            "reused_tool_ids": {
                "type": "array", "items": {"type": "integer"},
                "description": ("**這張單復用了哪些已登記的工具**"
                                "（2027-01-01 完整規劃 8.8b）——"
                                "填登記表裡的**工具編號**（不是名稱）。"
                                "結案時引擎對這些工具的使用次數加一。"
                                "**引用不存在的編號會被退件**（`tool.unknown`）。"),
            },
        }, ["title", "requirement_id", "content", "validation_layers"]),
    },
    {
        "name": "fbflow_work_update",
        "title": "原地修改待辦工單（還沒派工的那張）",
        "description": (
            "**這張工單還在待辦（沒派工、沒交件、沒證據）** → 可以直接改內容，"
            "不必為它開一張假單。\n"
            "**只能改四個欄位**：title、content、expected_outputs、validation_layers；"
            "其他欄位不接受（已發出的工單不准偷改規格）。\n"
            "**前提**：工單還在待辦、沒有開著的派工、沒被取代。\n"
            "**理由必填**（會寫進 journal：改前改後＋理由）。"),
        "for_roles": ["PLANNER"],
        "allowed": {"work_id", "fields", "reason", "session_uuid"},
        "required": ["work_id", "fields", "reason", "session_uuid"],
        "inputSchema": _schema({
            "work_id": _STR,
            "fields": {
                "type": "object",
                "additionalProperties": True,
                "description": ("要改的欄位（只准 title／content／expected_outputs／"
                               "validation_layers）："
                               "{\"title\": \"...\", \"content\": \"...\", "
                               "\"expected_outputs\": [...], "
                               "\"validation_layers\": [\"logic\"]}"),
            },
            "reason": _STR,
            "session_uuid": _STR,
        }, ["work_id", "fields", "reason", "session_uuid"]),
    },
    {
        "name": "fbflow_work_supersede",
        "title": "把已發出的工單標成已取代（需求變了 → 開新工單）",
        "description": (
            "**需求或做法變了，而那張工單已經發出去** → **不要改那張工單**，"
            "照新需求開新工單（fbflow_work_create），再把舊工單標成已取代。"
            "這裡只做標記與停工：舊工單的**內容與狀態不動**、"
            "開著的 task 會被取消、之後不再被派工、交件也會被擋。"
            "取代者必須是剛開的新工單（不能已結案、不能自己已被取代）。\n"
            "**純取消**：`replacement_work_ids` 給**空陣列**＝這張單不需要了、"
            "直接取消（理由必填，會寫進正本）——不必為它開假單。\n"
            "**契約依賴**：有下游工單的 `contract_on` 指向本單時，要帶 "
            "`contract_dependents_ack`（每筆 {work_id, note}）逐一承認。\n"
            "**層歸屬**：有下游工單把某一層歸屬給本單時，取代者要宣告驗那一層，"
            "或用 `layer_reassign`（層 → 新歸屬工單 ID）指新的接手者。"),
        "for_roles": ["PLANNER"],
        "allowed": {"work_id", "replacement_work_ids", "reason", "session_uuid",
                    "contract_dependents_ack", "layer_reassign"},
        "required": ["work_id", "replacement_work_ids", "reason", "session_uuid"],
        "inputSchema": _schema({
            "work_id": _STR,
            "replacement_work_ids": _ARR,
            "reason": _STR,
            "session_uuid": _STR,
            "contract_dependents_ack": _ARR,
            "layer_reassign": _OBJ,
        }, ["work_id", "replacement_work_ids", "reason", "session_uuid"]),
    },
    {
        "name": "fbflow_glossary_revise",
        "title": "修訂詞彙表裡某個術語的定義",
        "description": (
            "**詞彙表裡的定義要改**（跟人確認過之後）→ 用這個工具改。\n"
            "舊的那一列會**標成退場**（歷史留著）、**新增一列新的**（生效中），"
            "並在 journal 記一筆 `glossary.revise`（含舊定義、新定義、原因）。\n"
            "`aliases` 可以省略——省略就**沿用舊的別名**。\n"
            "**只有規劃者能呼叫**——詞彙是規劃層的判斷，不是施工層的。"),
        "for_roles": ["PLANNER"],
        "allowed": {"term", "definition", "reason", "aliases"},
        "required": ["term", "definition", "reason"],
        "inputSchema": _schema({
            "term": _STR,
            "definition": _STR,
            "reason": _STR,
            "aliases": {"type": "array", "items": {"type": "string"},
                        "description": "別名（省略＝沿用舊的）"},
        }, ["term", "definition", "reason"]),
    },
    {
        "name": "fbflow_decision_record",
        "title": "寫一筆給人看的決策紀錄",
        "description": (
            "**決定了什麼、為什麼、放棄了什麼、改主意的成本**——寫成決策紀錄，"
            "留在正本裡（`decision_records` 表）。\n"
            "**三條件守衛**（不成立就退件，別硬寫）：\n"
            "1. `alternatives` 至少一筆非空字串（真的是取捨、有被否決的方案）；\n"
            "2. `cost_to_reverse` 必填（之後改主意要付什麼代價）；\n"
            "3. `reason` 必填（沒寫下來後人會疑惑為什麼這樣做）。\n"
            "**取代舊決策**：帶 `supersedes_id` → 舊的那筆標成已取代、"
            "指向這一筆。"),
        "for_roles": None,
        "allowed": {"title", "decision", "alternatives", "reason",
                    "cost_to_reverse", "requirement_id", "work_id",
                    "project_code", "supersedes_id"},
        # **只有 `title`／`decision` 進必填**：`alternatives`／`reason`／
        # `cost_to_reverse` 缺了要**走守衛**（回缺口代碼 `decision.*`），
        # 不是被輸入檢查擋掉（那樣角色只會看到「缺欄位」，不知道缺的是哪一條）。
        "required": ["title", "decision"],
        "inputSchema": _schema({
            "title": _STR,
            "decision": _STR,
            "alternatives": {"type": "array", "items": {"type": "string"},
                            "description": "被否決的方案（至少一筆非空字串）"},
            "reason": _STR,
            "cost_to_reverse": _STR,
            "requirement_id": _STR,
            "work_id": _STR,
            "project_code": _STR,
            "supersedes_id": {"type": "integer",
                              "description": "要取代的決策紀錄編號"},
        }, ["title", "decision"]),
    },
    {
        "name": "fbflow_error_cleanup_report",
        "title": "交錯誤清除紀錄（修錯誤的工單結案前必交）",
        "description": (
            "**修完錯誤要立刻刪掉錯誤示例，再寫成永久規則。**\n"
            "代理會把庫裡現成的寫法當樣板抄襲——錯誤修法若留在庫裡，"
            "五週後可能被複製到上百處。**先寫規則、再刪示例**，順序不可換。\n"
            "這裡交的是「逐處判定」的紀錄：搜了什麼、每處清或留（保留要寫理由）、"
            "清完重搜還剩多少、永久規則寫在哪。\n"
            "`work_kind='bugfix'` 的工單**結案前沒有這筆會被擋**。"),
        "for_roles": ["PLANNER", "THINKER", "WORKER"],
        "allowed": {"work_id", "pattern", "search_terms", "search_scope",
                    "found_count", "cleaned_count", "kept_count", "judgments",
                    "rule_candidate_id", "rule_location", "comment_removed_count",
                    "comment_before", "comment_after", "residual_count",
                    "session_uuid"},
        "required": ["work_id", "pattern", "search_terms", "search_scope",
                     "found_count", "cleaned_count", "kept_count", "judgments",
                     "session_uuid"],
        "inputSchema": _schema({
            "work_id": _STR,
            "pattern": {"type": "string",
                        "description": "錯誤型態一句話（逐字沿用既有寫法，"
                                       "10.3b 的計數靠逐字相同）"},
            "search_terms": {"type": "array", "items": {"type": "string"},
                             "description": "全庫搜尋用的字串陣列（至少一筆）"},
            "search_scope": _STR,
            "found_count": {"type": "integer", "description": "搜到幾處"},
            "cleaned_count": {"type": "integer", "description": "清了幾處"},
            "kept_count": {"type": "integer", "description": "保留幾處（正當用法）"},
            "judgments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                        "verdict": {"type": "string", "enum": ["clean", "keep"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["location", "verdict"],
                },
                "description": "逐處判定，筆數必須等於 found_count；"
                               "判定保留的必須寫 reason",
            },
            "rule_candidate_id": {"type": "integer",
                                  "description": "候選規則編號（跟 rule_location 二擇一）"},
            "rule_location": {"type": "string",
                              "description": "永久規則寫在哪（守衛代碼／"
                                             "靜態檢查規則名／測試檔名）"},
            "comment_removed_count": {"type": "integer"},
            "comment_before": {"type": "integer"},
            "comment_after": {"type": "integer"},
            "residual_count": {"type": "integer",
                               "description": "清除後重搜仍殘留的數（必須是重搜結果）"},
            "session_uuid": _STR,
        }, ["work_id", "pattern", "search_terms", "search_scope", "found_count",
            "cleaned_count", "kept_count", "judgments", "session_uuid"]),
    },
    {
        "name": "fbflow_error_cleanup_complete",
        "title": "交結案總清的結果（本輪錯誤型態逐型清除紀錄）",
        "description": (
            "**結案總清**（專案結案前的一次全庫大掃除）："
            "把這一輪修過的錯誤，在整個專案裡的同型用法清乾淨。\n"
            "**先寫規則、再刪示例**——順序不可換。\n"
            "`records` 每筆是一種錯誤型態的清除紀錄，"
            "**必須涵蓋本輪全部修錯誤工單的型態**（漏一型會被退件）。\n"
            "每筆的 `judgments` 必須逐處判定、筆數等於 `found_count`、"
            "保留的要寫理由、要有永久規則、`residual_count` 必須為零。"),
        "for_roles": ["WORKER"],
        "allowed": {"task_id", "records", "summary", "session_uuid"},
        "required": ["task_id", "records", "session_uuid"],
        "inputSchema": _schema({
            "task_id": _STR,
            "records": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "work_id": {"type": "string"},
                        "pattern": {"type": "string"},
                        "search_terms": {"type": "array", "items": {"type": "string"}},
                        "search_scope": {"type": "string"},
                        "found_count": {"type": "integer"},
                        "cleaned_count": {"type": "integer"},
                        "kept_count": {"type": "integer"},
                        "judgments": {"type": "array"},
                        "rule_candidate_id": {"type": "integer"},
                        "rule_location": {"type": "string"},
                        "comment_removed_count": {"type": "integer"},
                        "comment_before": {"type": "integer"},
                        "comment_after": {"type": "integer"},
                        "residual_count": {"type": "integer"},
                    },
                    "required": ["work_id", "pattern", "search_terms", "search_scope",
                                 "found_count", "cleaned_count", "kept_count",
                                 "judgments"],
                },
            },
            "summary": {"type": "object",
                        "description": "加總覽：型態數、清除處數、保留處數、"
                                       "註解前後總數、永久規則清單"},
            "session_uuid": _STR,
        }, ["task_id", "records", "session_uuid"]),
    },
    {
        "name": "fbflow_issue_create",
        "title": "發起 ISSUE",
        "description": "回報一個阻礙或需要裁決的問題。只處理「目前工單無法往前」"
                       "或「需要 PLANNER 裁決」，不承載一般聊天。",
        "for_roles": ["WORKER", "THINKER"],
        "allowed": {"work_id", "trigger_kind", "problem", "location", "tried", "impact",
                    "question", "completion_criteria"},
        "required": ["work_id", "trigger_kind", "problem", "location", "tried", "impact",
                     "question", "completion_criteria"],
        "inputSchema": _schema({
            "work_id": _STR,
            "trigger_kind": {"type": "string",
                             "enum": ["work_blocked", "needs_decision"]},
            "problem": _STR,
            "location": _STR,
            "tried": _STR,
            "impact": _STR,
            "question": _STR,
            "completion_criteria": _STR,
        }, ["work_id", "trigger_kind", "problem", "location", "tried", "impact",
            "question", "completion_criteria"]),
    },
    {
        "name": "fbflow_milestone_create",
        "title": "建立里程碑",
        "description": "建立一段任務。outcome 必須在派第一張單前寫定。"
                       "**必須宣告這一段交付哪條需求**（requirement_ids，至少一條已確認需求）——"
                       "沒有需求的段落不會有任何工單，會把後面的段擋死（空里程碑＝引擎停擺）。",
        "for_roles": ["PLANNER"],
        "allowed": {"seq", "name", "outcome", "requirement_ids"},
        "required": ["seq", "name", "outcome", "requirement_ids"],
        "inputSchema": _schema({
            "seq": _INT,
            "name": _STR,
            "outcome": _STR,
            "requirement_ids": {"type": "array", "items": _STR, "min_items": 1,
                                "description": "這一段要交付哪幾條需求（需求 id；"
                                               "必須已有人確認，且不能已被別的里程碑認領）"},
        }, ["seq", "name", "outcome", "requirement_ids"]),
    },
    {
        "name": "fbflow_status",
        "title": "看自己的狀態",
        "description": "自己的 tasks、待處理缺口、目前里程碑，"
                       "還有**辦公室網址**（`office.url`——人問「辦公室在哪／現在長什麼樣」"
                       "就用它回覆；`office.running` 是 false 就說還沒開）。",
        "for_roles": None,
        "allowed": set(),
        "required": [],
        "inputSchema": _schema({}, []),
    },
    {
        "name": "fbflow_verification_run",
        "title": "重跑一條驗證檢查",
        "description": (
            "**重跑一條已登記的形式驗證檢查**（工單狀態機的性質）。\n"
            "會跑兩次：正常模式（必須通過）＋能失敗示範模式"
            "（必須抓到反例、結束碼非零）——**兩者都成立才算通過**。\n"
            "通過後這一列變成 `active`，才可以被交件引用。\n"
            "**不准把重跑指令改成白名單以外的指令**（引擎會拒絕執行）。"),
        "for_roles": None,
        "allowed": {"check_id", "session_uuid"},
        "required": ["check_id", "session_uuid"],
        "inputSchema": _schema({
            "check_id": _INT,
            "session_uuid": {
                "type": "string",
                "description": "註冊時發給你的專屬 UUID（只有你知道）"},
        }, ["check_id", "session_uuid"]),
    },
    {
        "name": "fbflow_verification_revise",
        "title": "修訂或退場一條驗證檢查",
        "description": (
            "**改驗證檢查的性質文字**（`property_text`）或把它**退場**（`retire`）。\n"
            "改性質文字要附變更理由，**而且要人批准**：\n"
            "`fbf.py verification approve-property --id <編號> --reason \"<理由>\"`。\n"
            "**一次批准只對這一次、這個文字有效**（改一個字就要重新批准）。\n"
            "改完這一列會變 `stale`、能失敗示範清空——"
            "**必須重跑加重新示範才能再被引用**。\n"
            "退場（`retire`）要附理由；退場後不准改回 `active`。"),
        "for_roles": None,
        "allowed": {"check_id", "property_text", "reason", "retire",
                    "covered_files", "can_fail_demo", "session_uuid"},
        "required": ["check_id", "session_uuid"],
        "inputSchema": _schema({
            "check_id": _INT,
            "property_text": {
                "type": "string",
                "description": "新的性質陳述（一句話）。改它要人批准。"},
            "reason": {"type": "string",
                       "description": "變更理由（改性質或退場都要填）"},
            "retire": {"type": "boolean",
                       "description": "退場這一列（不可逆；要恢復就種一列新的）"},
            "covered_files": {
                "type": "array",
                "description": "涵蓋範圍（只准白名單內的檔案與函式）"},
            "can_fail_demo": {
                "type": "object",
                "description": ("能失敗示範（四欄：variant／counterexample／"
                                "command／observed_exit，observed_exit 必須非零）")},
            "session_uuid": {
                "type": "string",
                "description": "註冊時發給你的專屬 UUID（只有你知道）"},
        }, ["check_id", "session_uuid"]),
    },
    {
        "name": "fbflow_execution_log_append",
        "title": "記一列決策紀錄（只追加）",
        "description": (
            "**遇到岔路決定（選案、改範圍、放棄某條路）時記一列**——"
            "決定、理由、證據指標，之後查得到「當時為什麼這樣選、證據在哪」。\n"
            "**只追加**：寫錯了不准改、不准刪，補一列新的（`supersedes_id` 指向舊列），"
            "舊列留著。紀錄永久留存可查。\n"
            "**證據指標只有三種格式**：`commit:<提交編號>`、"
            "`file:<相對路徑>:<行號>`、`artifact:<相對路徑>`——"
            "自由文字不算，引擎會退。\n"
            "岔路決定列（stage 不是 run_start／review／reconciliation）"
            "**必須有 reason 與 evidence_ref**。\n"
            "`ts` 與 `run_marker` 由引擎自己填，不用也不能帶。"),
        "for_roles": None,
        "allowed": {"stage", "work_id", "decision", "reason", "evidence_ref",
                    "outcome", "supersedes_id", "session_uuid"},
        "required": ["decision", "session_uuid"],
        "inputSchema": _schema({
            "stage": {"type": "string",
                      "description": "發生在哪一棒（工單階段名／專案檢視／復盤；"
                                     "查不到就留空）"},
            "work_id": _STR,
            "decision": {"type": "string",
                         "description": "一句話寫明決定了什麼（不准只寫「已處理」）"},
            "reason": {"type": "string",
                       "description": "為什麼這樣選（岔路決定必填："
                                      "寫被否決的選項與否決理由）"},
            "evidence_ref": {"type": "string",
                             "description": "證據指標：`commit:<提交編號>`／"
                                            "`file:<相對路徑>:<行號>`／"
                                            "`artifact:<相對路徑>`（岔路決定必填）"},
            "outcome": _STR,
            "supersedes_id": {"type": "integer",
                              "description": "這一列取代哪一列舊紀錄（不是更正就留空）"},
            "session_uuid": {
                "type": "string",
                "description": "註冊時發給你的專屬 UUID（只有你知道）"},
        }, ["decision", "session_uuid"]),
    },
    {
        "name": "fbflow_execution_log_review",
        "title": "寫一列跨模型審查紀錄",
        "description": (
            "**結案前必須有一列跨模型審查紀錄**，而且最新一列要通過。\n"
            "**審查要由另一個模型做**——不准自己審自己"
            "（審查者模型名不能跟 `current_model` 相同）。\n"
            "審查列形狀：`stage='review'`、`work_id` 留空、"
            "`decision='跨模型審查：<審查者模型名>'`、"
            "`reason` 寫需注意段落清單（**沒有要注重的就恰好寫「無需注意」四個字**，"
            "多一個字少一個字都不算）、`outcome` 只能 `pass`／`attention`。\n"
            "發現要注重的段落時，先處理（補工單或補紀錄更正），"
            "再寫一列新的 `pass`——**不要改舊的審查列**。"),
        "for_roles": None,
        "allowed": {"reviewer_model", "reason", "outcome", "evidence_ref",
                    "session_uuid"},
        "required": ["reviewer_model", "reason", "outcome", "session_uuid"],
        "inputSchema": _schema({
            "reviewer_model": {"type": "string",
                               "description": "審查者模型名（不准跟目前模型相同）"},
            "reason": {"type": "string",
                       "description": "需注意段落清單（逐段寫哪一段、注意什麼），"
                                      "或恰好「無需注意」四個字"},
            "outcome": {"type": "string", "enum": ["pass", "attention"],
                        "description": "pass（無需注意）／attention（有需注意段落）"},
            "evidence_ref": {"type": "string",
                             "description": "證據指標（可空；填了就照三種格式驗）"},
            "session_uuid": {
                "type": "string",
                "description": "註冊時發給你的專屬 UUID（只有你知道）"},
        }, ["reviewer_model", "reason", "outcome", "session_uuid"]),
    },
    {
        "name": "fbflow_ticket_create",
        "title": "開一張決策票",
        "description": (
            "**走完這張地圖之前，有什麼還不知道？**→ 開一張決策票。\n"
            "票是輕量的：開票、領票、解決或關閉（**不塞進工單的十狀態**）。\n"
            "`type` 只能是：\n"
            "- `research` 查資料（**查完要有訪談票被它擋著**，不然是白查）；\n"
            "- `prototype` 原型（**要人參與**）；\n"
            "- `grilling` 訪談（**要人參與**）；\n"
            "- `task` 手工準備（要人給資料：資料、路徑、權限）。\n"
            "`blocked_by` 是**擋著這張票的票**（可以多張）——"
            "沒有被擋、又在等別人的票，就是**前線票**。"),
        "for_roles": None,
        "allowed": {"map_id", "type", "title", "question", "assets", "blocked_by"},
        "required": ["map_id", "type", "title", "question"],
        "inputSchema": _schema({
            "map_id": _STR,
            "type": {"type": "string",
                     "enum": list(engine.TICKET_TYPES),
                     "description": "查資料／原型／訪談／手工準備"},
            "title": _STR,
            "question": _STR,
            "assets": {"type": "array", "items": {"type": "string"},
                       "description": "附件路徑或連結（只放連結，不放內文）"},
            "blocked_by": {"type": "array", "items": {"type": "string"},
                           "description": "擋著這張票的票編號（可以多張）"},
        }, ["map_id", "type", "title", "question"]),
    },
    {
        "name": "fbflow_input_ticket_create",
        "title": "開一張手工準備票（要人給資料）",
        "description": (
            "**這條驗收條款要人給資料** → 開一張手工準備票，"
            "把票編號填進條款的 `input_ticket_id`。\n"
            "**一張票可以給多條條款用**（一次投放解多條）。\n"
            "票掛在**需求的地圖**下：需求還沒掛地圖 → **引擎自動建一張**"
            "（目的地用需求標題、狀態 walking），不會因為沒地圖就開不了票。\n"
            "`input_path` 選填：填了（**專案根內的相對路徑**）→ "
            "資料放進來、引擎偵測到就自動解決這張票；"
            "含 `..` 或絕對路徑 → 退件 `ticket.input_path_invalid`。"),
        "for_roles": None,
        "allowed": {"requirement_id", "title", "question", "input_path"},
        "required": ["requirement_id", "title", "question"],
        "inputSchema": _schema({
            "requirement_id": _STR,
            "title": _STR,
            "question": _STR,
            "input_path": {"type": "string",
                           "description": "資料要放的相對路徑（專案根內；選填）"},
        }, ["requirement_id", "title", "question"]),
    },
    {
        "name": "fbflow_reverify_complete",
        "title": "交補驗結果",
        "description": (
            "**手工準備票的資料到了 → 把那些條款重跑一次** → 交補驗結果。\n"
            "`results` 每筆：`{\"id\": \"條款編號\", \"status\": \"PASS／FAIL／PARTIAL／"
            "NOT_RUN\", \"reason\": \"為什麼\", \"evidence\": {\"path\": \"相對路徑\", "
            "\"size\": 12, \"sha256\": \"...\"}}`。\n"
            "結果寫回原工單的驗收紀錄（**新一輪**）。\n"
            "**不合格不會重開已結案的工單**——引擎會開問題單，由規劃者裁決。"),
        "for_roles": ["THINKER"],
        "allowed": {"task_id", "results"},
        "required": ["task_id", "results"],
        "inputSchema": _schema({
            "task_id": _STR,
            "results": _ARR,
        }, ["task_id", "results"]),
    },
    {
        "name": "fbflow_ticket_claim",
        "title": "領一張決策票",
        "description": (
            "**我要處理這張票** → 領票。\n"
            "**只有 `status='open'` 且前置票全部 `resolved` 的票能領**"
            "（前置票沒解決 → 退件 `ticket.already_claimed`）。"),
        "for_roles": None,
        "allowed": {"ticket_id"},
        "required": ["ticket_id"],
        "inputSchema": _schema({
            "ticket_id": _STR,
        }, ["ticket_id"]),
    },
    {
        "name": "fbflow_ticket_resolve",
        "title": "解決一張決策票",
        "description": (
            "**這張票的問題有答案了** → 解決它。\n"
            "**三條硬守衛**（不過就退件，別硬寫）：\n"
            "1. `answer` 必填——**所有型別**都要記下事實"
            "（資料放哪個路徑、幾列、權限開通了沒…）；\n"
            "2. `grilling`／`prototype` 票**必須附人的證據**"
            "（`human_evidence`：人的原話或確認紀錄）——**代理不准代答**；\n"
            "3. `research` 票**必須有訪談票被它擋著**。\n"
            "**一棒一票**：同一個派工棒次最多解一張票（查資料票例外，可並行）。"),
        "for_roles": None,
        "allowed": {"ticket_id", "answer", "human_evidence", "task_id"},
        "required": ["ticket_id", "answer"],
        "inputSchema": _schema({
            "ticket_id": _STR,
            "answer": _STR,
            "human_evidence": _STR,
            "task_id": _STR,
        }, ["ticket_id", "answer"]),
    },
    {
        "name": "fbflow_ticket_close_oos",
        "title": "把一張決策票超界關閉",
        "description": (
            "**這張票超出這趟地圖要走的路** → 超界關閉。\n"
            "**必須附理由**（理由會寫進票的 `answer`，也會寫成地圖上的「確定不做」）。\n"
            "**超界關閉的票不進已定決策清單**。"),
        "for_roles": None,
        "allowed": {"ticket_id", "reason"},
        "required": ["ticket_id", "reason"],
        "inputSchema": _schema({
            "ticket_id": _STR,
            "reason": _STR,
        }, ["ticket_id", "reason"]),
    },
    {
        "name": "fbflow_chart_map_complete",
        "title": "交畫地圖結果",
        "description": (
            "**地圖畫好了** → 交件（畫地圖棒）。\n"
            "交件內容：`destination`、`notes`、`fog`（每筆一句話描述）、"
            "`tickets`（每筆含 type／title／question／blocked_by）、"
            "`out_of_scope`（每筆含描述與理由）。\n"
            "**四條硬守衛**（不過就退件，別硬寫）：\n"
            "1. **畫圖棒不准解決票**——票不准帶 `answer` 或 `status=\"resolved\"`；\n"
            "2. **無迷霧不建地圖**——`fog` 空且票不超過 3 張 → 請改走直接拆單；\n"
            "3. `blocked_by` 只能指向同一份交件裡的票，不能成環；\n"
            "4. 迷霧描述**同時含問號與選項字樣** → 太鋒利，請開成決策票。"),
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "chart"},
        "required": ["task_id", "chart"],
        "inputSchema": _schema({
            "task_id": _STR,
            "chart": _OBJ,
        }, ["task_id", "chart"]),
    },
    {
        "name": "fbflow_rechart_complete",
        "title": "交畢業迷霧結果",
        "description": (
            "**迷霧交代完了** → 交件（畢業迷霧棒）。\n"
            "三個陣列：`graduate`（迷霧編號＋新票定義）、`out_of_scope`"
            "（迷霧編號＋理由）、`still_fog`（迷霧編號＋一句為什麼還講不鋒利）。\n"
            "**三個陣列合起來必須涵蓋全部還在迷霧中的項目**——漏一筆就退件。"),
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "graduate", "out_of_scope", "still_fog"},
        "required": ["task_id"],
        "inputSchema": _schema({
            "task_id": _STR,
            "graduate": _ARR,
            "out_of_scope": _ARR,
            "still_fog": _ARR,
        }, ["task_id"]),
    },
    {
        "name": "fbflow_map_abandon",
        "title": "放棄這張地圖",
        "description": (
            "**這張地圖走不下去，人決定放棄** → 放棄。\n"
            "**只有人透過規劃者轉達才能放棄**；`reason` 必填（理由會寫進 journal）。\n"
            "放棄後：地圖標 `abandoned`、需求的地圖關聯清空、**拆單閘門解除**。\n"
            "**已解決的票與決策紀錄保留，不刪除。**"),
        "for_roles": ["PLANNER"],
        "allowed": {"map_id", "reason"},
        "required": ["map_id", "reason"],
        "inputSchema": _schema({
            "map_id": _STR,
            "reason": _STR,
        }, ["map_id", "reason"]),
    },
    {
        "name": "fbflow_replan_complete",
        "title": "交重規劃結果",
        "description": (
            "**看過剛結案的內容，要重排工單** → 交件（重規劃棒）。\n"
            "`actions` 每筆三選一：\n"
            "1. `{\"kind\": \"create\", ...}`：新增工單"
            "（欄位同 fbflow_work_create）；\n"
            "2. `{\"kind\": \"supersede\", \"work_id\", \"replacement_work_ids\", "
            "\"reason\"}`：取代；\n"
            "3. `{\"kind\": \"cancel\", \"work_id\", \"reason\"}`：取消"
            "（這張單不需要了，取代者留空）。\n"
            "**可以交空陣列**（看過了、不調整）——但**一定要附 `reason`**"
            "說明為什麼不調整，否則退件 `replan.no_reason`。\n"
            "**任一筆動作失敗 → 整批退回**（不會部分套用），"
            "退件會指名第幾筆、哪個缺口代碼。"),
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "actions", "reason"},
        "required": ["task_id"],
        "inputSchema": _schema({
            "task_id": _STR,
            "actions": _ARR,
            "reason": _STR,
        }, ["task_id"]),
    },
    {
        "name": "fbflow_feature_map_scan_complete",
        "title": "交功能地圖掃描結果",
        "description": (
            "**第一波掃描交件**（功能地圖維護，規格 §10.4b）。\n"
            "掃描棒**唯讀**：只查漂移——不准改地圖、不准改產品、"
            "不准為了掃描而寫入產品資料。\n"
            "`drift` 三值：`none`（路徑／操作／結果狀態與地圖相符）、"
            "`changed`（還走得到，但已與地圖不同）、"
            "`broken`（走不到或操作失敗）。\n"
            "`drift` 不是 `none` 時 `detail` 必填："
            "寫明實際看到的事實、哪一步與地圖不符。\n"
            "需要寫入才能確認的 → 交 `drift='broken'`，"
            "`detail` 寫「需寫入確認，留給維護棒」。"),
        "for_roles": ["THINKER"],
        "allowed": {"task_id", "feature_map_id", "drift", "detail"},
        "required": ["task_id", "drift"],
        "inputSchema": _schema({
            "task_id": _STR,
            "feature_map_id": _INT,
            "drift": _STR,
            "detail": _STR,
        }, ["task_id", "drift"]),
    },
    {
        "name": "fbflow_feature_map_complete",
        "title": "交功能地圖維護結果",
        "description": (
            "**第二波維護交件**（功能地圖維護，規格 §10.4b）。\n"
            "`outcome` 三選一：`clean`（全部列實走通過且地圖無需修改，"
            "`changed_files` 必須是空陣列）、`modified`（地圖有更新，"
            "**一次維護至多一支變更**）、`blocked`（有列走不通且原因在產品本身）。\n"
            "`rows` 每筆 11 欄：feature_map_id、status、feature、sub_features、"
            "reach_path、operation、observable_end_state、side_effects、proof、"
            "prerequisite、attempted_paths。\n"
            "標 `verified` 的列**證明五件缺一不可**（缺任何一件就退件）。\n"
            "**整批驗證**：任一列不過守衛 → 整批退回（不會部分落表）。\n"
            "**維護棒不准改產品程式**——改到地圖範圍外的檔案會整批被退。"),
        "for_roles": ["PLANNER"],
        "allowed": {"task_id", "outcome", "rows", "changed_files", "summary"},
        "required": ["task_id"],
        "inputSchema": _schema({
            "task_id": _STR,
            "outcome": _STR,
            "rows": _ARR,
            "changed_files": _ARR,
            "summary": _STR,
        }, ["task_id"]),
    },
    {
        "name": "fbflow_feature_map_skip",
        "title": "宣告跳過本輪功能地圖維護",
        "description": (
            "**跳過本輪功能地圖維護**（功能地圖維護，規格 §10.4c 的人的出口）。\n"
            "掃描棒／維護棒**退件滿 3 次就停派**——引擎不再重派，要人裁決；"
            "這一支就是那個出口。\n"
            "`reason` **必填**：理由會寫進 `journal`（查得到為什麼跳過）。\n"
            "宣告跳過 → 進行中的掃描棒／維護棒收掉、"
            "`feature_map_last_maintenance_at` 照常更新（不會天天重派）。"),
        "for_roles": ["PLANNER"],
        "allowed": {"reason"},
        "required": ["reason"],
        "inputSchema": _schema({
            "reason": _STR,
        }, ["reason"]),
    },
    # ------------------------------------------------------------ 競賽（10.7）
    {
        "name": "fbflow_arena_open",
        "title": "開一場設計競賽",
        "description": (
            "**開一場設計競賽**（2026-12-31 完整規劃 §10.7）——"
            "需求層級的重大選型才走競賽（三名候選各自提案 → "
            "一名不同模型的評判者依事先定死的標準評分 → 合成結論）。\n"
            "**只有 PLANNER 能呼叫**；一般工單照既有解法設計棒走，不要開競賽。\n"
            "`trigger_reason` 形狀寫死（四個鍵全要）："
            "`top_level_dirs`（受影響的頂層目錄名，去重後至少 2 個＝跨模組）、"
            "`irreversible_kind`（空字串，或 data_structure／external_interface／"
            "deletion_path）、`affected_paths`（受影響路徑）、"
            "`detail`（一句話講清為什麼這次值得競賽）。\n"
            "**兩條觸發判準都不成立 → 退回 `arena.trigger_not_met`**"
            "（照一般解法設計棒走）。\n"
            "`scoring_criteria` 形狀寫死：**3 至 5 筆**，每筆 `{name, weight, "
            "description}`，**權重加總必須等於 100**；開場時定死，之後不准改。"
            "不合格 → 退回 `arena.criteria_invalid`。\n"
            "**候選與評判用哪個模型不由你指定**——引擎從設定表讀；"
            "參數裡帶模型名稱一律忽略並在 journal 留痕。"),
        "for_roles": ["PLANNER"],
        "allowed": {"requirement_id", "trigger_reason", "scoring_criteria",
                    "model"},
        "required": ["requirement_id", "trigger_reason", "scoring_criteria"],
        "inputSchema": _schema({
            "requirement_id": _STR,
            "trigger_reason": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "top_level_dirs": {"type": "array", "items": {"type": "string"},
                                       "description": "受影響的頂層目錄名（不含斜線）"},
                    "irreversible_kind": {"type": "string",
                                          "enum": ["", "data_structure",
                                                   "external_interface",
                                                   "deletion_path"]},
                    "affected_paths": {"type": "array", "items": {"type": "string"}},
                    "detail": {"type": "string",
                               "description": "一句話講清為什麼這次選型值得競賽"},
                },
                "required": ["top_level_dirs", "irreversible_kind",
                             "affected_paths", "detail"],
            },
            "scoring_criteria": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string"},
                        "weight": {"type": "integer"},
                        "description": {"type": "string"},
                    },
                    "required": ["name", "weight", "description"],
                },
                "description": "3 至 5 筆評分標準；權重加總必須等於 100",
            },
            "model": {"type": "string",
                      "description": "（不填）模型由引擎從設定表讀，這裡帶了會被忽略"},
        }, ["requirement_id", "trigger_reason", "scoring_criteria"]),
    },
    {
        "name": "fbflow_arena_candidate_complete",
        "title": "交出競賽候選方案",
        "description": (
            "**交出你這一份候選方案**（2026-12-31 完整規劃 §10.7d）。\n"
            "`candidate` 六個欄位全要：`version`（方案版本號）、"
            "`method`（用什麼方法得出：查了什麼、試了什麼）、`summary`（一句話方案）、"
            "`design`（方案全文）、`tradeoffs`（這個取向犧牲了什麼）、"
            "`risks`（最可能在哪裡出事）。\n"
            "**缺 `version` 或 `method` → 整份丟棄**（不退件重寫：引擎不猜），"
            "這一棒維持開著等你重交。\n"
            "**你自填的 `model` 一律忽略**——落表的是引擎派工紀錄的模型"
            "（引擎會在 journal 留痕）。\n"
            "**你的提示詞裡沒有評分標準，也不要去猜標準**——照你的取向提方案。"),
        "for_roles": ["PLANNER", "THINKER", "WORKER"],
        "allowed": {"task_id", "candidate"},
        "required": ["task_id", "candidate"],
        "inputSchema": _schema({
            "task_id": _STR,
            "candidate": {
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "version": {"type": "string"},
                    "method": {"type": "string"},
                    "summary": {"type": "string"},
                    "design": {"type": "string"},
                    "tradeoffs": {"type": "string"},
                    "risks": {"type": "string"},
                },
                "required": ["version", "method", "summary", "design",
                             "tradeoffs", "risks"],
            },
        }, ["task_id", "candidate"]),
    },
    {
        "name": "fbflow_arena_judge_complete",
        "title": "交出競賽評判結論",
        "description": (
            "**交出你這一份評判結論**（2026-12-31 完整規劃 §10.7e）。\n"
            "七個參數全要：`version`（結論版本號）、`method`（用什麼方法評的）、"
            "`scores`（`{\"0\": 分數, \"1\": 分數, \"2\": 分數}`，"
            "三個鍵都要有、每個是 0–100 的整數）、"
            "`requirement_unclear`（需求本身不清楚就填 true）、"
            "`grafted_items`（**1 至 2 筆**，每筆 `{from_candidate, item, reason}`，"
            "`from_candidate` 是候選序號 0–2）、"
            "`synthesis`（合成結論全文）。\n"
            "**缺 `version` 或 `method` → 整份丟棄**（這一棒維持開著等你重交）。\n"
            "嫁接項空陣列或超過 2 筆 → 退回 `arena.graft_missing`；"
            "分數缺鍵或超出 0–100 → 退回 `arena.score_invalid`。\n"
            "**分數差距大或需求不清楚就誠實寫出來**——引擎自己算分歧，"
            "不准為了避開分歧把分數湊近。"),
        "for_roles": ["PLANNER", "THINKER", "WORKER"],
        "allowed": {"task_id", "version", "method", "scores",
                    "requirement_unclear", "grafted_items", "synthesis"},
        "required": ["task_id", "version", "method", "scores",
                     "requirement_unclear", "grafted_items", "synthesis"],
        "inputSchema": _schema({
            "task_id": _STR,
            "version": _STR,
            "method": _STR,
            "scores": {"type": "object",
                       "additionalProperties": {"type": "integer"},
                       "description": "候選序號字串 → 百分制總分"},
            "requirement_unclear": {"type": "boolean"},
            "grafted_items": {"type": "array",
                              "items": {"type": "object",
                                        "additionalProperties": True}},
            "synthesis": _STR,
        }, ["task_id", "version", "method", "scores",
            "requirement_unclear", "grafted_items", "synthesis"]),
    },
]


# ---------------------------------------------------------------- 伺服器

class MCPServer:
    """stdio MCP 伺服器。**多專案**：不綁死任何一個專案。"""

    def __init__(self, project_root: str = "", endpoint: str = "",
                 interval_seconds: int = 30, binary: str = "opencode",
                 resident: bool = True):
        self.default_root = os.path.abspath(os.path.expanduser(project_root)) if project_root else ""
        self.endpoint = endpoint
        self.interval = interval_seconds
        self.binary = binary
        self.resident_enabled = resident
        self._coordinators: Dict[str, Any] = {}
        self._residents: Dict[str, Any] = {}
        #: 某個專案現在**開不了**的原因（已結案／磁碟不在／讀不到）。
        #: 呼叫端拿它回一句人話，而不是回「這個目錄還不是 FBF 專案」。
        self._unavailable: Dict[str, str] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------ 專案

    def coordinator_for(self, root: str) -> Optional[Any]:
        """取得（並記住）某個專案的協調器。

        **沒有初始化過的目錄不是專案**——不會自動建立資料庫。
        安裝 MCP 不應該在某個目錄留下正本。

        **已結案的專案不服務**（2026-12-25 使用者規則：「專案狀態結案了，
        就不該再去找那個專案」）。判斷看結案標記（不碰 DB）——
        連「磁碟現在不在」也擋（否則會走進失效的 vnode → SIGBUS，
        實測 5 次，見 research/2026-12-25-disk-unmount-sigbus.md）。
        """
        root = os.path.abspath(os.path.expanduser(root))
        with self._lock:
            if root in self._coordinators:
                # **已經在服務的連線**：先確認正本還讀得到。讀不到就收掉它——
                # 磁碟走了之後留著這條連線，只會在下次寫入時整個爆掉。
                reachable, reason = store.db_reachable(root)
                if not reachable:
                    self._coordinators.pop(root, None)
                    resident = self._residents.pop(root, None)
                    if resident is not None:
                        try:
                            resident.stop()
                        except Exception:  # noqa: BLE001, S110  # 理由：常駐行程停不掉就當它停了：不能因此擋住其他專案
                            pass
                    self._unavailable[root] = reason
                    return None
                return self._coordinators[root]
            if paths.is_under_mcp_root(root):
                # **安裝目錄不存放專案資料**——不拿它當專案根。
                return None
            if not os.path.isdir(root):
                # **不是「不是專案」，是「那個磁碟現在不在」**——要講清楚，
                # 否則人會以為這個資料夾從來沒有專案。
                self._unavailable[root] = (
                    "專案目錄不見了——磁碟可能未掛載或已被移除：%s" % root)
                return None
            closed = project_state.closed_info(root)
            if closed:
                self._unavailable[root] = (
                    "%s——引擎不再服務已結案的專案（要繼續請 `fbf.py project reopen`）"
                    % project_state.describe(root))
                return None
            if not os.path.isfile(store.db_path(root)):
                return None
            reachable, reason = store.db_reachable(root)
            if not reachable:
                self._unavailable[root] = reason
                return None
            coordinator = engine.Coordinator(root, endpoint=self.endpoint, binary=self.binary)
            self._coordinators[root] = coordinator
            if self.resident_enabled:
                from . import coordinator as coordinator_module
                resident = coordinator_module.Resident(
                    coordinator, interval_seconds=self.interval)
                if resident.start():
                    self._residents[root] = resident
            return coordinator

    def resolve_project(self, project_code: str = "",
                        session_id: str = "") -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """決定這次呼叫屬於哪個專案。回傳 (root, error)。

        **專案是 host 綁定的，session 選不了**（規格第 11 節）：
        1. `FBF_PROJECT_ROOT` 環境變數——**那個專案自己的 `opencode.json` 設定它**。
        2. **這個 session 自己呼叫過 `fbflow_project_join`**——它宣告
           「我現在就在這個專案裡工作」，所以當下這條連線立刻服務該專案。
        3. 啟動目錄（cwd），且它確實是個 FBF 專案。
        4. 都不行 → 明確報錯，**不猜、不自動建立**。
        """
        env_root = os.environ.get(ENV_PROJECT_ROOT, "").strip()
        if env_root:
            root = os.path.abspath(os.path.expanduser(env_root))
            if paths.is_under_mcp_root(root):
                # 綁到安裝目錄 = 沒綁專案。安裝目錄不存放專案資料。
                return None, fail(
                    CODE_PROJECT_UNRESOLVED,
                    "FBF_PROJECT_ROOT 指向引擎的安裝目錄（%s），"
                    "那裡不存放專案資料。請改成真正那個專案的目錄。" % root)
            closed = project_state.closed_info(root)
            if closed:
                # **已結案的專案：引擎不該再去找它**（2026-12-25 使用者規則）。
                return None, fail(
                    CODE_PROJECT_UNRESOLVED,
                    "%s——引擎不再服務已結案的專案"
                    "（要繼續請 `fbf.py project reopen`）"
                    % project_state.describe(root))
            return root, None

        if session_id:
            bound = project.session_root(session_id)
            if bound:
                if paths.is_under_mcp_root(bound):
                    return None, fail(
                        CODE_PROJECT_UNRESOLVED,
                        "這個 session 綁的專案指向引擎的安裝目錄（%s），"
                        "那裡不存放專案資料。請重新呼叫 fbflow_project_join。" % bound)
                if not os.path.isdir(bound):
                    return None, fail(
                        CODE_PROJECT_UNRESOLVED,
                        "這個 session 綁的專案目錄不見了：%s"
                        "（請重新呼叫 fbflow_project_join 綁到現存的專案）" % bound)
                closed = project_state.closed_info(bound)
                if closed:
                    return None, fail(
                        CODE_PROJECT_UNRESOLVED,
                        "這個 session 綁的專案已結案（%s）——引擎不再服務它"
                        "（要繼續請 `fbf.py project reopen`）"
                        % project_state.describe(bound))
                return bound, None

        cwd = os.path.abspath(os.getcwd())
        if not paths.is_under_mcp_root(cwd) and os.path.isfile(store.db_path(cwd)):
            return cwd, None
        return None, fail(
            CODE_PROJECT_UNRESOLVED,
            "這個 MCP 連線沒有綁任何專案。**在這個專案的目錄下呼叫 "
            "`fbflow_project_join`** 就能把它加入 FBF ENGINE（會建立正本、"
            "三個角色席位，並把這個 MCP 寫進該專案的設定檔）。"
            "也可以讓該專案在自己的 opencode.json 裡加入這個 MCP 並設定 "
            "FBF_PROJECT_ROOT（用 `fbf.py join --project <該專案>` 可以自動寫好）。")

    # ------------------------------------------------------------ 身分

    def host_session_id(self, params: Dict[str, Any]) -> str:
        """OpenCode 帶進來的呼叫者 session id（host 綁定，不是自報的）。"""
        meta = params.get("_meta")
        if isinstance(meta, dict):
            value = meta.get(META_SESSION_KEY)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def credentials(self, root: str) -> Dict[str, Any]:
        path = os.path.join(root, CREDENTIALS_DIR, CREDENTIALS_FILE)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {"sessions": {}}
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
            return {"sessions": {}}
        return data

    def _credential_roots(self, root: str = "") -> List[str]:
        """可能要查憑證表的專案根。

        **MCP 根目錄不記任何專案**，所以候選只有兩個：
        這個連線綁的專案（env），與啟動目錄。
        """
        roots: List[str] = []
        if root:
            roots.append(os.path.abspath(root))
        env_root = os.environ.get(ENV_PROJECT_ROOT, "").strip()
        if env_root:
            candidate = os.path.abspath(os.path.expanduser(env_root))
            if candidate not in roots:
                roots.append(candidate)
        cwd = os.path.abspath(os.getcwd())
        if cwd not in roots:
            roots.append(cwd)
        return roots

    def identity(self, params: Dict[str, Any], root: str = "") -> Dict[str, Any]:
        """這個連線是誰？

        1. OpenCode 的 `_meta` session id（**host 綁定，主證據**）。
        2. 宿主終端 handle（`ORCA_TERMINAL_HANDLE`，**host 綁定，主證據**）——
           host CLI 設給終端內程式的環境變數，模型改不了；值就是 roles 表裡的
           `session_id`（auto-enroll 綁的就是它）。
        3. 備援：`FBF_SESSION_TOKEN` 對到專案憑證表（也是 host 綁定）。
        4. 都沒有 → 寫入工具關閉。
        """
        session_id = self.host_session_id(params)
        if session_id:
            return {"ok": True, "session_id": session_id, "source": "host-meta"}
        handle = os.environ.get(ENV_TERMINAL_HANDLE, "").strip()
        if handle:
            return {"ok": True, "session_id": handle, "source": "host-terminal"}
        token = os.environ.get(ENV_SESSION_TOKEN, "").strip()
        if token:
            for candidate in self._credential_roots(root):
                record = self.credentials(candidate).get("sessions", {}).get(token)
                if isinstance(record, dict) and record.get("session_id"):
                    return {"ok": True, "session_id": str(record["session_id"]),
                            "source": "env-token", "project_root": candidate}
        return fail(CODE_SESSION_UNVERIFIED,
                    "無法證明這個連線所屬 session（沒有 host 綁定的 session id）")

    # ------------------------------------------------------------ 輸入檢查

    def _validate(self, tool: Dict[str, Any], args: Dict[str, Any],
                  params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """型別、欄位白名單、必填、大小。**不合格就不進 workflow。**"""
        if not isinstance(args, dict):
            return fail(CODE_INPUT_INVALID, "參數必須是物件")
        for key in args:
            if key not in tool["allowed"]:
                return fail(CODE_UNKNOWN_FIELD, "不認識的欄位：%s" % key,
                            allowed=sorted(tool["allowed"]))
        for key in tool["required"]:
            if key not in args or args[key] in (None, ""):
                # **交件類工具缺欄位 → 回「這一棒正確的參數」**（2026-12-05）。
                #
                # live 實測（PRJ-M3MRFT）：PLANNER 把 task_id／work_id 塞在
                # `payload` 裡面 → 舊訊息只講「缺欄位：task_id」→
                # 模型不知道自己的 task_id 送到哪裡去、也不知道正確值是什麼
                # → 連續退件 → 整張單停擺。
                # → 現在直接把**引擎派給它的那一棒提示詞裡的值**給它照抄。
                # **不放寬任何驗證**：仍然是 CONTENT-MISSING、仍然要它自己改對。
                if tool["name"] in ("fbflow_report_work", "fbflow_report_issue"):
                    hint = self._report_param_help(tool["name"], args, params or {})
                    if hint is not None:
                        return hint
                return fail(CODE_CONTENT_MISSING, "缺欄位：%s" % key,
                            required=list(tool["required"]))
        try:
            size = len(json.dumps(args, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError):
            return fail(CODE_INPUT_INVALID, "參數無法序列化")
        if size > MAX_PAYLOAD_BYTES:
            return fail(CODE_INPUT_INVALID,
                        "參數太大（%d bytes，上限 %d）" % (size, MAX_PAYLOAD_BYTES))
        schema = tool["inputSchema"]
        for key, spec in schema.get("properties", {}).items():
            if key not in args:
                continue
            expected = spec.get("type")
            value = args[key]
            if expected == "string" and not isinstance(value, str):
                return fail(CODE_INPUT_INVALID, "%s 必須是字串" % key)
            if expected == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
                return fail(CODE_INPUT_INVALID, "%s 必須是整數" % key)
            if expected == "object" and not isinstance(value, dict):
                # **payload 送成字串**（2026-12-01 live 實測）。
                #
                # 模型有時會把長 payload **序列化成字串**送出來 →
                # 這裡是**型別檢查**，所以訊息只會說「必須是物件」，
                # 角色看不懂就會去猜「是不是某些符號壞掉」
                # （實測：WORKER 為此反覆用不同字元試探、每次退件燒一版，
                #  最後把退件上限用光 → 整張單停擺）。
                #
                # 現在：**先嘗試解析**——能解析成物件就**照收**
                # （寬容只在這裡，不改任何契約；解析後的物件照樣被完整驗證）；
                # 解析不了才回錯，而且**講清楚是什麼問題、怎麼修**。
                if isinstance(value, str):
                    try:
                        parsed = json.loads(value)
                    except ValueError as exc:
                        return fail(
                            CODE_INPUT_INVALID,
                            "%s 必須是 JSON 物件（你送的是字串，%d 字元，且不是"
                            "合法 JSON：%s）。請直接送物件，不要先 json.dumps 成字串。"
                            % (key, len(value), exc),
                            got="string", length=len(value))
                    if not isinstance(parsed, dict):
                        return fail(
                            CODE_INPUT_INVALID,
                            "%s 必須是 JSON 物件（你送的是字串，解析後是 %s）。"
                            "請直接送物件，不要先 json.dumps 成字串。"
                            % (key, type(parsed).__name__),
                            got="string")
                    args[key] = parsed
                    continue
                return fail(
                    CODE_INPUT_INVALID,
                    "%s 必須是物件（你送的是 %s）。請直接送物件，"
                    "不要先 json.dumps 成字串。"
                    % (key, type(value).__name__),
                    got=type(value).__name__)
            if expected == "array" and not isinstance(value, list):
                return fail(CODE_INPUT_INVALID, "%s 必須是陣列" % key)
            if "enum" in spec and value not in spec["enum"]:
                return fail(CODE_INPUT_INVALID, "%s 只接受：%s" % (key, ", ".join(spec["enum"])))
        return None

    def _role_gate(self, tool: Dict[str, Any], role: str) -> Optional[Dict[str, Any]]:
        allowed = tool.get("for_roles")
        if not allowed:
            return None
        if role not in allowed:
            return fail(CODE_ROLE_DENIED, "這個工具只開放給：%s" % ", ".join(allowed),
                        your_role=role)
        return None

    # ------------------------------------------------------------ 工具實作

    def _report_param_help(self, name: str, args: Dict[str, Any],
                           params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """**交件參數放錯位置時，回「這一棒正確的參數」**（2026-12-05）。

        **病根（live 實測，PRJ-M3MRFT）**：PLANNER 三次 `fbflow_report_work`
        全被引擎回 `CONTENT-MISSING`「缺欄位：task_id」——
        但它**有送 task_id**，只是塞在 `payload` 裡面
        （`{expected_version, message_id, payload:{task_id,work_id,...}, stage}`）。

        **舊訊息為什麼救不了它**：「缺欄位：task_id」只講**引擎缺什麼**，
        不講**你那個 task_id 送到哪裡去了**、**這張單現在這一棒該用什麼值**
        → 模型只能猜 → 連續退件 → 整張單停擺。

        **這裡只改錯誤訊息，不改契約、不自動容錯**（使用者 2026-12-05 裁決）：
        引擎仍然拒收，模型仍然要自己改對再交；但訊息要**把正確值給它**——
        正確值取自**引擎實際派給它的那一棒提示詞**（outbox 的 dispatch 內容），
        所以它照抄就對。

        **解析不出來就回 None** → 呼叫端照原本的 CONTENT-MISSING 回應
        （不因為想幫忙而放寬任何東西）。
        """
        try:
            return self._report_param_help_inner(name, args, params)
        except Exception:  # noqa: BLE001  # 理由：這個提示是額外的好意：失敗就少一句提示
            # **這個提示是「額外的好意」，不是必要路徑**——
            # 它壞掉（資料庫鎖住、連線中斷）**不得**讓整個呼叫變 INTERNAL
            # （那會把原本清楚的 CONTENT-MISSING 變成看不懂的錯誤）。
            # → 出錯就回 None，呼叫端照原本的 CONTENT-MISSING 回應。
            return None

    def _report_param_help_inner(self, name: str, args: Dict[str, Any],
                                 params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """`_report_param_help` 的實際內容（例外由外層擋）。"""
        identity = self.identity(params)
        if not identity.get("ok"):
            return None
        session_id = identity["session_id"]
        root, problem = self.resolve_project("", session_id)
        if problem:
            return None
        coordinator = self.coordinator_for(root)
        if coordinator is None:
            return None
        conn = coordinator.conn
        task = conn.execute(
            "SELECT * FROM tasks WHERE assigned_session = ? AND status = 'open'"
            " ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
        if task is None:
            return None
        row = conn.execute(
            "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'dispatch'"
            " ORDER BY id DESC LIMIT 1", (task["id"],)).fetchone()
        text = row["payload"] if row else ""
        if not text:
            # **沒有派工訊息就退到喚醒訊息**——角色也可能是被喚醒的，
            # 那時它手上的 message_id 來自喚醒訊息。
            row = conn.execute(
                "SELECT payload FROM outbox WHERE task_id = ? AND kind = 'wakeup'"
                " ORDER BY id DESC LIMIT 1", (task["id"],)).fetchone()
            text = row["payload"] if row else ""
        if not text:
            return None

        def _pick(pattern: str) -> str:
            match = re.search(pattern, text, re.M)
            return match.group(1).strip() if match else ""

        correct = {
            "task_id": _pick(r"^task_id:\s*(\S+)\s*$"),
            "work_id": _pick(r"^work_id:\s*(\S+)\s*$"),
            "issue_id": _pick(r"^issue_id:\s*(\S+)\s*$"),
            "expected_version": _pick(r"^expected_version:\s*(\S+)\s*$"),
            "message_id": _pick(r"^message_id:\s*(\S+)\s*$"),
        }
        # **缺哪些欄位，依「這個工具真的有的必填欄位」算**
        # （`fbflow_report_issue` 沒有 `work_id`、有 `issue_id`；
        #  用錯清單會叫模型去補一個這個工具根本不接受的欄位）。
        tool = next((t for t in TOOLS if t["name"] == name), None)
        if tool is None:
            return None
        missing = [key for key in tool["required"]
                   if key not in args or args[key] in (None, "")]
        # **`session_uuid` 不列入**：它缺時有專屬訊息（重新認領），
        #  混在這裡只會模糊焦點。
        missing = [key for key in missing if key != "session_uuid"]
        if not missing:
            return None
        parts = ["缺欄位：%s" % "、".join(missing),
                 "**%s 要放在工具呼叫的最上層參數**（`payload` 裡的同名字"
                 "不算——`payload` 只放這一棒要交的內容）。" % "／".join(missing)]
        if correct.get("task_id"):
            # **只列這個工具真的有的欄位**（不叫模型去補不存在的欄位）。
            pairs = ["%s=%s" % (key, correct[key]) for key in ("task_id", "work_id", "issue_id", "expected_version",
                        "message_id") if key in tool["allowed"] and correct.get(key)]
            if pairs:
                parts.append("這一棒（%s）正確的值是：%s。請照抄後重交。"
                             % (correct["task_id"], "、".join(pairs)))
        return fail(CODE_CONTENT_MISSING, "。".join(parts),
                    missing=missing, correct=correct)

    def call_tool(self, name: str, args: Dict[str, Any],
                  params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        tool = next((t for t in TOOLS if t["name"] == name), None)
        if tool is None:
            return fail(CODE_NOT_FOUND, "沒有這個工具：%s" % name)

        problem = self._validate(tool, args, params)
        if problem:
            return problem

        identity = self.identity(params)
        if not identity.get("ok"):
            return fail(identity.get("code", CODE_SESSION_UNVERIFIED),
                        identity.get("message", "無法證明連線所屬 session"),
                        details=identity.get("details", {}))
        session_id = identity["session_id"]

        if name == "fbflow_project_join":
            # **加入專案要在解析專案之前跑**：這正是「還沒綁專案」時的入口。
            return self._tool_project_join(args, session_id)

        root, problem = self.resolve_project(str(args.get("project_code") or ""), session_id)
        if problem:
            return problem
        handler = getattr(self, "_tool_" + name[len("fbflow_"):], None)
        if handler is None:
            return fail(CODE_NOT_FOUND, "沒有這個工具：%s" % name)
        try:
            coordinator = self.coordinator_for(root)
            if coordinator is None:
                reason = self._unavailable.get(root)
                if reason:
                    return fail(CODE_PROJECT_UNRESOLVED, reason)
                return fail(CODE_PROJECT_NOT_INITIALIZED,
                            "這個目錄還不是 FBF 專案（沒有 %s）：%s"
                            % (store.DB_FILENAME, root))

            # 與 resident tick 共用同一把鎖，涵蓋查詢、取回結果及交易。
            with coordinator.conn._fbf_lock:
                # **每次被呼叫都回報一次這個 server 的引擎版本**（2026-11-26）。
                # 這是「這個 session 手上的工具清單是舊版還是新版」**唯一準確的
                # 訊號**——它報的就是自己這一份程式碼。
                # → 舊 server 報舊版號 → 引擎判它落後 → 提醒人重連；
                # → 重連後新 server 報新版號 → 不再提醒（**自我修正**）。
                coordinator.note_session_engine_version(session_id)
                if name != "fbflow_register":
                    role = self._role_of(coordinator, session_id)
                    problem = self._role_gate(tool, role)
                    if problem:
                        return problem
                return handler(coordinator, session_id, args)
        except sqlite3.DatabaseError as exc:
            # **正本損毀** → 明確回報並給可行動作，不要變成 INTERNAL
            # （那是「程式壞了」，不是「你的正本壞了」）。
            # 暫時性的 DB 錯誤（例如 locked）仍走 INTERNAL。
            if store.is_corrupted(exc):
                return fail(CODE_PROJECT_CORRUPTED,
                            "專案正本損毀或無法讀取（%s）：%s。"
                            "請先從備份還原 %s，再繼續；引擎不會往壞掉的正本寫入。"
                            % (exc, root, store.DB_FILENAME))
            return fail(CODE_INTERNAL, "資料庫錯誤：%s" % exc)
        except Exception as exc:  # noqa: BLE001  # 理由：工具執行失敗要回穩定錯誤碼，不是讓例外往上炸
            return fail(CODE_INTERNAL, "工具執行失敗：%s" % exc)

    def _role_of(self, coordinator: Any, session_id: str) -> str:
        row = coordinator.conn.execute(
            "SELECT role FROM roles WHERE session_id = ?", (session_id,)).fetchone()
        return row["role"] if row else ""

    # -- 加入專案 -------------------------------------------------------

    def _tool_project_join(self, args: Dict[str, Any], session_id: str) -> Dict[str, Any]:
        """**新專案加入這個引擎**——session 呼叫的第一個動作。

        這是唯一一個「還沒綁專案也能呼叫」的工具：它自己決定要加入哪個目錄，
        並把**這個 session** 綁到那個專案上（當下就能繼續用其他工具）。
        """
        cwd = os.path.abspath(os.getcwd())
        try:
            root = project.resolve_join_target(
                cwd, str(args.get("project_root") or ""))
            info = project.join_project(
                root, name=str(args.get("name") or ""),
                python_command=paths.resolve_python_command())
        except project.JoinError as exc:
            return fail(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001  # 理由：加入專案失敗要回穩定錯誤碼
            return fail(CODE_INTERNAL, "加入專案失敗：%s" % exc)

        project.bind_session(session_id, root)
        info["bound_session"] = session_id
        info["next"] = [
            "呼叫 fbflow_register(role=PLANNER|THINKER|WORKER, short_name=P1|T1|W1)"
            " 認領席位，取得你的私有提示詞（含專屬 UUID）。",
            "之後一律用 MCP 工具，不要用 CLI。",
            "這個專案的 %s 與 %s 已寫入帶 FBF_PROJECT_ROOT 的 MCP 設定；"
            "之後在這個目錄開的新 session 會自動綁到這個專案。"
            % (info.get("config") or "", info.get("claude_config") or ""),
        ]
        return ok(info)

    # -- 註冊 ---------------------------------------------------------

    def _tool_register(self, coordinator: Any, session_id: str,
                       args: Dict[str, Any]) -> Dict[str, Any]:
        """認領一個角色席位，換取自己的私有提示詞（含專屬 UUID）。"""
        project_code = store.get_setting(coordinator.conn, "project_code", "")

        bound = self.coordinator_bind(coordinator, str(args["role"]).upper(),
                                      str(args["short_name"]), session_id,
                                      str(args.get("agent") or "opencode"), project_code)
        if not bound.get("ok"):
            return fail(bound.get("code", CODE_ROLE_DENIED), bound.get("message", ""))

        uuid_value = prompts.issue_uuid(coordinator.conn, session_id)
        prompt = prompts.render_session_prompt(coordinator.conn, session_id, project_code)
        return ok({
            "role": bound["role"],
            "short_name": bound["short_name"],
            "session_id": session_id,
            "session_uuid": uuid_value,
            "project_code": project_code,
            "tools": [t["name"] for t in TOOLS],
            "prompt": prompt,
        })

    def _tool_request_seat_release(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**請人釋放席位**——只建立請求（敲門），不執行釋放。

        真正的釋放在引擎那邊：`_process_seat_release_requests` 會把問題送到
        通道，等**人**回覆同意才動席位（DEC-023）。
        這是「人類命令不得掛在 session 可見的 MCP 工具上」的守住方式——
        session 拿不到釋放權。
        """
        result = coordinator.request_seat_release(
            session_id, str(args["role"]).upper(), str(args["short_name"]),
            str(args.get("reason") or ""))
        if not result.get("ok"):
            return fail(result.get("code", CODE_CONTENT_MISSING),
                        result.get("message", "請人釋放席位失敗"))
        return ok(result)

    def coordinator_bind(self, coordinator: Any, role: str, short_name: str,
                         session_id: str, agent: str, project_code: str) -> Dict[str, Any]:
        """薄包裝，讓測試可以攔。"""
        return coordinator.bind_role(role, short_name, session_id,
                                      agent=agent, project_code=project_code)

    # -- 讀取 ---------------------------------------------------------

    def _tool_read(self, coordinator: Any, session_id: str,
                   args: Dict[str, Any]) -> Dict[str, Any]:
        kind = str(args["target_kind"])
        target_id = str(args["target_id"])
        conn = coordinator.conn
        if kind == "work":
            work = workflow.load_work(conn, target_id)
            if work is None:
                return fail(CODE_NOT_FOUND, "找不到工單 %s" % target_id)
            checks = workflow.current_checks(conn, target_id)
            results = workflow.results_for(conn, target_id)
            solutions = workflow.current_solutions(conn, target_id)
            handoff = conn.execute(
                "SELECT * FROM handoffs WHERE work_id = ? ORDER BY id DESC LIMIT 1",
                (target_id,)).fetchone()
            is_thinker = self._role_of(coordinator, session_id) not in ("PLANNER", "WORKER")
            if is_thinker:
                build = json.loads(work.pop("build_result", None) or "{}")
                work["build_result"] = {"outputs": build.get("outputs", [])}
                if handoff and handoff["from_state"] in (workflow.BUILD, workflow.REWORK_BUILD):
                    handoff = None
            return ok({
                "kind": "work",
                "work": work,
                "version": work["version"],
                "state": work["state"],
                # **這一棒要交的欄位**——取消工單檔案層後，這是角色的唯一來源。
                "contract": workflow.stage_contract(work["state"]),
                "last_rejection": {} if is_thinker else workflow.last_rejection(conn, "work", target_id),
                "checks": checks,
                "results": results,
                # **待人測清單**（2026-12-24 DEC-053）：`execution_kind=manual`
                # 的條款＝需要真實資源、功能完成後由人測 → 開發流程不判定。
                "manual_tests": workflow.pending_manual_checks(conn, target_id),
                "solutions": solutions,
                "handoff": json.loads(handoff["payload"]) if handoff else {},
                "handoff_from_state": handoff["from_state"] if handoff else "",
                "handoff_to_state": handoff["to_state"] if handoff else "",
                # **先前同類工作的經驗（WI）**——拆成多張工單時，
                # 前面那張踩過的坑要帶到後面那幾張。
                #
                # **分流由 `workflow.instructions_for` 一處判定**（8.5b）：
                # 格式類全部角色都投遞（含思考者）；判斷類維持現行範圍。
                "instructions": workflow.instructions_for(
                    conn, work, limit=workflow.WI_MAX_IN_PROMPT,
                    role=self._role_of(coordinator, session_id),
                    state=str(work.get("state") or "")),
            })
        if kind == "issue":
            issue = workflow.load_issue(conn, target_id)
            if issue is None:
                return fail(CODE_NOT_FOUND, "找不到 ISSUE %s" % target_id)
            return ok({"kind": "issue", "issue": issue, "version": issue["version"],
                       "state": issue["state"],
                       "contract": workflow.issue_stage_contract(issue["state"]),
                       "last_rejection": workflow.last_rejection(conn, "issue", target_id)})
        if kind == "requirement":
            requirement = conn.execute(store.SQL_REQUIREMENT_BY_ID,
                                       (target_id,)).fetchone()
            if requirement is None:
                return fail(CODE_NOT_FOUND, "找不到需求 %s" % target_id)
            # **訪談紀錄要人看得到**（2026-12-29 補充指示）：
            # 整列回傳（本來就有 `interview` 欄位）＋ 另外給一份**解析好的**
            # （`interview` 欄位是 JSON 字串，不解析的話人看的是一坨字串）。
            raw = dict(requirement)
            interview = None
            if (raw.get("interview") or "").strip():
                try:
                    interview = json.loads(raw["interview"])
                except (TypeError, ValueError):
                    interview = None
            return ok({"kind": "requirement",
                       "requirement": raw,
                       # **逐題的問與答**（人一眼看得出問了什麼、答了什麼）
                       "interview": interview,
                       "interview_summary": workflow.interview_summary(interview),
                       "confirmed": bool(requirement["confirmed_at"])})
        if kind == "instruction":
            # **工作指示（WI）**：跨工單的經驗庫。
            # THINKER 的解法設計要保持獨立，不能從其他讀取路徑取得 WI。
            if self._role_of(coordinator, session_id) not in ("PLANNER", "WORKER"):
                if target_id == "all":
                    return ok({"kind": "instruction", "instructions": []})
                work = workflow.load_work(conn, target_id)
                if work is None:
                    return fail(CODE_NOT_FOUND, "找不到工單 %s" % target_id)
                return ok({"kind": "instruction", "work_id": target_id,
                           "instructions": []})
            # target_id 可以是工單 id（看這張單匹配到哪些），
            # 也可以是 `all`（看全部）。
            if target_id == "all":
                rows = conn.execute(
                    store.SQL_WORK_INSTRUCTIONS).fetchall()
                return ok({"kind": "instruction", "instructions": [
                    {"id": r["id"], "work_id": r["work_id"],
                     "tags": json.loads(r["tags"] or "[]"),
                     "problem": r["problem"], "solution": r["solution"]}
                    for r in rows]})
            work = workflow.load_work(conn, target_id)
            if work is None:
                return fail(CODE_NOT_FOUND, "找不到工單 %s" % target_id)
            return ok({"kind": "instruction", "work_id": target_id,
                       "instructions": workflow.instructions_for(
                           conn, work, limit=workflow.WI_MAX_IN_PROMPT)})
        milestone = conn.execute(store.SQL_MILESTONE_BY_ID,
                                 (target_id,)).fetchone()
        if milestone is None:
            return fail(CODE_NOT_FOUND, "找不到里程碑 %s" % target_id)
        return ok({"kind": "milestone", "milestone": dict(milestone)})

    # -- 回報 ---------------------------------------------------------

    def _tool_report_work(self, coordinator: Any, session_id: str,
                          args: Dict[str, Any]) -> Dict[str, Any]:
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        task = store.fetch_task(conn, str(args["task_id"]))
        if task is None:
            return fail(CODE_TASK_STALE, "找不到這個 task")
        if task["assigned_session"] != session_id:
            return fail(CODE_ROLE_DENIED, "這個 task 不是派給你的")
        work = workflow.load_work(conn, str(args["work_id"]))
        if work is None:
            return fail(CODE_NOT_FOUND, "找不到工單 %s" % args["work_id"])
        if work.get("superseded_by"):
            # **這張單已經作廢**——需求或做法變了，PLANNER 照新需求開了新工單。
            # 收下這筆交件只會讓正本記錄一件沒人要做的事。
            return fail(CODE_WORK_SUPERSEDED,
                        "工單 %s 已被新工單取代（%s）：%s。"
                        "改需求要開新工單，不要在這張單上繼續交件。"
                        % (args["work_id"], work.get("superseded_by") or "",
                           work.get("supersede_reason") or ""))
        if task["status"] != "open":
            # **task 已經不是開著的**（2026-12-01 live 實測）。
            #
            # 退件後引擎會把舊 task 收掉、另開一個新的重派 →
            # 角色若還拿舊 task 來交，舊寫法會**照收**，
            # 然後在核對時回一句莫名其妙的「message 已被用過」，
            # 把真正的問題（task 已作廢）藏起來。
            # 實測：角色為此把退件次數用光、整張單停擺。
            return fail(CODE_TASK_STALE,
                        "這個 task %s 已經作廢（退件後引擎會用新的 task 重派給你）"
                        "——請用**最新派工提示詞**裡的 task_id 與 message_id 重交。"
                        % task["id"])
        if int(work["version"]) != int(args["expected_version"]):
            return fail(CODE_TASK_STALE, "版本不符（正本是 %d，你送的是 %d）"
                        % (int(work["version"]), int(args["expected_version"])),
                        current_version=int(work["version"]))
        result = coordinator.submit_work(
            str(args["task_id"]), str(args["work_id"]), int(args["expected_version"]),
            session_id, str(args.get("stage") or ""), dict(args["payload"]),
            str(args["message_id"]))
        if result.get("status") == engine.SUB_UNVERIFIED:
            return fail(CODE_RECEIPT_PENDING, "這筆提交正在等平台回執。結束本輪回覆，由 MCP 核對並派工，禁止 sleep、輪詢或重交",
                        submission_id=result.get("submission_id"))
        return ok({"submission_id": result["submission_id"], "status": result["status"],
                   "idempotent": result.get("idempotent", False),
                   "note": "已收到。交件後結束本輪回覆，等待 MCP 傳入下一棒提示詞。禁止 sleep 或輪詢狀態。"})

    def _tool_report_issue(self, coordinator: Any, session_id: str,
                           args: Dict[str, Any]) -> Dict[str, Any]:
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        task = store.fetch_task(conn, str(args["task_id"]))
        if task is None:
            return fail(CODE_TASK_STALE, "找不到這個 task")
        if task["assigned_session"] != session_id:
            return fail(CODE_ROLE_DENIED, "這個 task 不是派給你的")
        issue = workflow.load_issue(conn, str(args["issue_id"]))
        if issue is None:
            return fail(CODE_NOT_FOUND, "找不到 ISSUE %s" % args["issue_id"])
        if int(issue["version"]) != int(args["expected_version"]):
            return fail(CODE_TASK_STALE, "版本不符（正本是 %d，你送的是 %d）"
                        % (int(issue["version"]), int(args["expected_version"])),
                        current_version=int(issue["version"]))
        result = coordinator.submit_issue(
            str(args["task_id"]), str(args["issue_id"]), int(args["expected_version"]),
            session_id, str(args.get("stage") or ""), dict(args["payload"]),
            str(args["message_id"]))
        return ok({"submission_id": result["submission_id"], "status": result["status"],
                   "idempotent": result.get("idempotent", False),
                   "note": "已收到。交件後結束本輪回覆，等待 MCP 傳入下一棒提示詞。禁止 sleep 或輪詢狀態。"})

    def _tool_report_milestone(self, coordinator: Any, session_id: str,
                               args: Dict[str, Any]) -> Dict[str, Any]:
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        result = coordinator.apply_milestone_review(
            str(args["task_id"]), str(args["milestone_id"]),
            int(args["expected_version"]), session_id, str(args["action"]),
            str(args.get("reason") or ""), list(args.get("new_works") or []))
        return result

    def _tool_report_project_review(self, coordinator: Any, session_id: str,
                                    args: Dict[str, Any]) -> Dict[str, Any]:
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        reconciliation = args.get("log_reconciliation")
        if str(args.get("action") or "") == workflow.PR_COMPLETE and reconciliation is None:
            # **10.6c：結案必交對帳**——不准跳過對帳先結案。
            return fail(workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "動作是 complete（結案）時**必須**交 log_reconciliation："
                        "陣列逐項對應派工提示詞裡對帳清單的每一個 key，"
                        "每筆 {key, status, log_id, backfill, reason}"
                        "（status 只能 logged／backfilled／not_a_decision）。")
        result = coordinator.apply_project_review(
            str(args["task_id"]), int(args["expected_version"]), session_id,
            str(args["action"]), str(args.get("reason") or ""),
            list(args.get("new_works") or []),
            list(args.get("improvements") or []),
            list(reconciliation or []) if isinstance(reconciliation, list) else None)
        return result

    def _tool_report_post_close(self, coordinator: Any, session_id: str,
                                args: Dict[str, Any]) -> Dict[str, Any]:
        """**結案後的改善詢問結果**（PLANNER 問完 USER 回報上來）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        answers = args.get("answers")
        if not isinstance(answers, dict):
            answers = {}
        return coordinator.apply_post_close(
            str(args["task_id"]), int(args["expected_version"]), session_id,
            answers)

    # -- 建立 ---------------------------------------------------------

    def _tool_rule_review_complete(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**交規則審查的結果**（8.2a）——逐筆候選的判定。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        judgments = args.get("judgments")
        if not isinstance(judgments, list):
            return fail(CODE_CONTENT_MISSING, "judgments 必須是逐筆判定的清單")
        result = coordinator.apply_rule_review(
            str(args["task_id"]), int(args["expected_version"]), session_id, judgments)
        if not result.get("ok"):
            return fail(result.get("code", CODE_CONTENT_MISSING),
                        result.get("message", ""),
                        details=result.get("details", {}))
        return ok(result.get("data", {}))

    def _tool_requirement_draft(self, coordinator: Any, session_id: str,
                                args: Dict[str, Any]) -> Dict[str, Any]:
        text, criterion = args["text"].strip(), args["criterion"].strip()
        if not text or not criterion:
            return fail(CODE_INPUT_INVALID, "需求及完成條件不可空白")
        # **驗證層級是硬門檻**（2026-12-02 DEC-022）：
        # 層級屬於需求 → 必須宣告；而且條款的措辭不能跟宣告打架。
        layers_raw = args.get("validation_layers")
        problem = workflow.layer_input_problem(layers_raw)
        if problem:
            return fail(CODE_INPUT_INVALID, problem)
        layers = workflow.normalize_layers(layers_raw)
        conflict = workflow.criterion_layer_conflict(criterion, layers)
        if conflict:
            return fail(CODE_INPUT_INVALID, conflict)
        # **事前驗尸是硬門檻**（2026-12-12 DEC-031）：
        # 需求沒被倒推過最致命的死因 → 不准存成待確認的草稿。
        # 數量固定 3、每筆要有死因與對策（程式擋，不靠提示詞概率）。
        premortem_raw = args.get("premortem")
        premortem_problem = workflow.premortem_problem(premortem_raw)
        if premortem_problem:
            return fail(CODE_INPUT_INVALID, premortem_problem)
        premortem = workflow.normalize_premortem(premortem_raw)
        conn = coordinator.conn
        requirement_id = args.get("requirement_id")
        premortem_json = json.dumps(premortem, ensure_ascii=False)
        with store.tx(conn):
            if requirement_id:
                cursor = conn.execute(
                    "UPDATE requirements SET text=?, success_criterion=?,"
                    " validation_layers=?, premortem=?, draft_version=draft_version+1"
                    " WHERE id=? AND confirmed_at IS NULL AND draft_version=?",
                    (text, criterion, json.dumps(layers, ensure_ascii=False),
                     premortem_json, requirement_id, args.get("expected_version")))
                if cursor.rowcount != 1:
                    return fail(CODE_WORK_REJECTED, "草稿版本已變更或已確認")
            else:
                requirement_id = store.next_id(conn, "requirements", "R", 3)
                while conn.execute("SELECT 1 FROM requirements WHERE id=?", (requirement_id,)).fetchone():
                    requirement_id = store.next_id(conn, "requirements", "R", 3)
                conn.execute("INSERT INTO requirements(id,text,success_criterion,"
                             "validation_layers,premortem,created_at,draft_version)"
                             " VALUES(?,?,?,?,?,?,1)",
                             (requirement_id, text, criterion,
                              json.dumps(layers, ensure_ascii=False),
                              premortem_json, store.now()))
            row = conn.execute("SELECT * FROM requirements WHERE id=?", (requirement_id,)).fetchone()
            return ok({"requirement": dict(row)})

    def _tool_grill_notes_complete(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**GRILL ME 訪談交件**（2026-12-29 DEC-062）。

        形狀不合格 → 回缺口代碼與「要改哪一欄」（角色才改得對）。
        """
        try:
            coordinator.complete_grill_notes(args["task_id"], session_id,
                                            args.get("interview"))
        except ValueError as exc:
            return fail(CODE_WORK_REJECTED, str(exc))
        return ok({"task_id": args["task_id"]})

    def _tool_decompose_complete(self, coordinator: Any, session_id: str,
                                  args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            coordinator.complete_decompose(args["task_id"], session_id)
        except ValueError as exc:
            return fail(CODE_WORK_REJECTED, str(exc))
        return ok({"task_id": args["task_id"]})

    def _tool_design_notes_complete(self, coordinator: Any, session_id: str,
                                    args: Dict[str, Any]) -> Dict[str, Any]:
        """**「設計決策回報」交件**（2026-12-29 使用者指示）。

        交完 → 那一棒結束 → 下一段（拆單）才會被派。
        """
        decisions = args.get("design_decisions")
        if decisions is not None and not isinstance(decisions, list):
            return fail(CODE_CONTENT_MISSING,
                        "design_decisions 必須是陣列（每筆 {title, state_owner, "
                        "one_way, caller_knowledge}）")
        try:
            coordinator.complete_design_notes(
                args["task_id"], session_id, str(args.get("notes") or ""),
                design_decisions=decisions)
        except ValueError as exc:
            return fail(_gap_code_of(str(exc)), str(exc))
        return ok({"task_id": args["task_id"]})

    # -- 競賽（10.7）-----------------------------------------------------

    def _tool_arena_open(self, coordinator: Any, session_id: str,
                         args: Dict[str, Any]) -> Dict[str, Any]:
        """**開一場設計競賽**（2026-12-31 完整規劃 10.7b）。

        失敗一律帶**缺口代碼**（`<缺口代碼>：<說明>`）→ 呼叫端看得懂要改哪裡。
        """
        try:
            result = coordinator.open_design_arena(
                str(args["requirement_id"]), args.get("trigger_reason"),
                args.get("scoring_criteria"), session_id=session_id,
                ignored_model=str(args.get("model") or ""))
        except ValueError as exc:
            return fail(_gap_code_of(str(exc)), str(exc))
        return ok(result)

    def _tool_arena_candidate_complete(self, coordinator: Any, session_id: str,
                                       args: Dict[str, Any]) -> Dict[str, Any]:
        """**競賽候選交件**（10.7d）。"""
        try:
            result = coordinator.complete_arena_candidate(
                str(args["task_id"]), session_id, args.get("candidate"))
        except ValueError as exc:
            return fail(_gap_code_of(str(exc)), str(exc))
        return ok(result)

    def _tool_arena_judge_complete(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**競賽評判交件**（10.7e）。"""
        try:
            result = coordinator.complete_arena_judge(
                str(args["task_id"]), session_id,
                str(args.get("version") or ""), str(args.get("method") or ""),
                args.get("scores"), args.get("requirement_unclear"),
                args.get("grafted_items"), str(args.get("synthesis") or ""))
        except ValueError as exc:
            return fail(_gap_code_of(str(exc)), str(exc))
        return ok(result)

    def _tool_report_capacity(self, coordinator: Any, session_id: str,
                              args: Dict[str, Any]) -> Dict[str, Any]:
        """**PLANNER 把使用者的答案帶回來**（2026-12-04 DEC-025）。

        **session 拿不到「開席位的權力」**：這個工具只是**回報**——
        真正建席位的是引擎，而且**只在人明確同意之後**才做
        （跟 DEC-023 的席位釋放同一個形狀：只能敲門，不能自己開門）。
        """
        try:
            result = coordinator.report_capacity(
                str(args["task_id"]), session_id, str(args["decision"]),
                str(args.get("note") or ""))
        except ValueError as exc:
            return fail(CODE_WORK_REJECTED, str(exc))
        return ok(result)

    def _tool_work_create(self, coordinator: Any, session_id: str,
                          args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            contracts = args.get("contract_on")
            if contracts is not None and not isinstance(contracts, dict):
                raise ValueError("contract_on 必須是「前置工單 ID → 契約摘要」的物件")
            ownership = args.get("layer_ownership")
            if ownership is not None and not isinstance(ownership, dict):
                raise ValueError("layer_ownership 必須是「層 → 工單 ID」的物件")
            shared = args.get("shared_files")
            if shared is not None and not isinstance(shared, list):
                raise ValueError("shared_files 必須是檔案路徑的陣列")
            reused = args.get("reused_tool_ids")
            if reused is not None and not isinstance(reused, list):
                raise ValueError("reused_tool_ids 必須是工具編號的陣列")
            work_id = coordinator.create_work(
                str(args["title"]), str(args["requirement_id"]), str(args["content"]),
                list(args.get("expected_outputs") or []),
                str(args.get("milestone_id") or ""),
                skill=str(args.get("skill") or ""), depends_on=args.get("depends_on"),
                contract_on=contracts,
                validation_layers=args.get("validation_layers"),
                layer_ownership=ownership,
                work_kind=str(args.get("work_kind") or ""),
                shared_files=[str(item) for item in (shared or [])],
                reused_tool_ids=reused)
        except (ValueError, TypeError) as exc:
            # 需求未確認、里程碑必須指定這類**可判定**的拒絕 → 回穩定代碼，
            # 不要變成 INTERNAL（那是「程式壞了」，不是「你還不能做這件事」）。
            return fail(CODE_WORK_REJECTED, str(exc))
        work = workflow.load_work(coordinator.conn, work_id)
        return ok({"work_id": work_id, "state": work["state"] if work else "",
                   "version": work["version"] if work else 1})

    def _tool_work_update(self, coordinator: Any, session_id: str,
                          args: Dict[str, Any]) -> Dict[str, Any]:
        """**原地修改待辦工單**（規劃 §4.5a）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        fields = args.get("fields")
        if not isinstance(fields, dict):
            return fail(CODE_CONTENT_MISSING,
                        "fields 必須是物件（要改的欄位與新值）")
        try:
            result = coordinator.update_backlog_work(
                str(args["work_id"]), fields,
                str(args.get("reason") or ""), session_id=session_id)
        except ValueError as exc:
            return fail(CODE_WORK_REJECTED, str(exc))
        result["note"] = ("這張工單還在待辦、沒有派工出去，所以直接改內容；"
                          "版本已加一，journal 留了改前改後與理由。")
        return ok(result)

    def _tool_work_supersede(self, coordinator: Any, session_id: str,
                             args: Dict[str, Any]) -> Dict[str, Any]:
        """**把已發出的工單標成已取代**（需求變了 → 開新工單）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        replacements = args.get("replacement_work_ids")
        if replacements is None or not isinstance(replacements, list):
            return fail(CODE_CONTENT_MISSING,
                        "replacement_work_ids 必須是陣列"
                        "（**空陣列＝純取消**：這張單不需要了，直接取消並寫理由）")
        ack = args.get("contract_dependents_ack")
        if ack is not None and not isinstance(ack, list):
            return fail(CODE_CONTENT_MISSING,
                        "contract_dependents_ack 必須是陣列"
                        "（每筆 {work_id, note}）")
        reassign = args.get("layer_reassign")
        if reassign is not None and not isinstance(reassign, dict):
            return fail(CODE_CONTENT_MISSING,
                        "layer_reassign 必須是「層 → 新歸屬工單 ID」的物件")
        try:
            result = coordinator.supersede_work(
                str(args["work_id"]), [str(x) for x in replacements],
                str(args.get("reason") or ""), session_id=session_id,
                contract_dependents_ack=ack, layer_reassign=reassign)
        except ValueError as exc:
            return fail(CODE_WORK_SUPERSEDE_DENIED, str(exc))
        if result.get("cancelled"):
            result["note"] = ("這張工單已**取消**（沒有取代者）：內容與狀態沒有被改動，"
                              "但它不再被派工、也不再接受交件。")
        else:
            result["note"] = ("舊工單的內容與狀態沒有被改動，只被標記為已取代並停止派工。"
                              "接下來把新工單走完即可。")
        return ok(result)

    def _tool_glossary_revise(self, coordinator: Any, session_id: str,
                              args: Dict[str, Any]) -> Dict[str, Any]:
        """**修訂詞彙表裡某個術語的定義**（規格 §2.2c）。"""
        aliases = args.get("aliases")
        if aliases is not None and not isinstance(aliases, list):
            return fail(CODE_CONTENT_MISSING,
                        "aliases 必須是陣列（省略＝沿用舊的別名）")
        try:
            result = coordinator.revise_glossary_term(
                str(args["term"]), str(args["definition"]), str(args["reason"]),
                aliases=aliases, session_id=session_id)
        except ValueError as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("舊的那一列已標成退場、新的那一列生效中；"
                          "journal 留了一筆 `glossary.revise`。")
        return ok(result)

    def _tool_decision_record(self, coordinator: Any, session_id: str,
                              args: Dict[str, Any]) -> Dict[str, Any]:
        """**寫一筆給人看的決策紀錄**（規格 §2.3b）。

        **三條件守衛**：缺被否決方案／缺成本／缺理由 → 退件，
        缺口代碼原樣回給角色（`decision.*`）。
        """
        supersedes = args.get("supersedes_id")
        try:
            result = coordinator.record_decision_record(
                title=str(args["title"]),
                decision=str(args["decision"]),
                alternatives=args.get("alternatives"),
                reason=str(args["reason"]),
                cost_to_reverse=str(args["cost_to_reverse"]),
                requirement_id=str(args.get("requirement_id") or ""),
                work_id=str(args.get("work_id") or ""),
                project_code=str(args.get("project_code") or ""),
                supersedes_id=supersedes,
                session_id=session_id)
        except workflow.GuardRejection as exc:
            # **守衛退件**：缺口代碼原樣回傳（角色才知道要補哪一欄）。
            return fail(exc.code, exc.message, **exc.details)
        except (ValueError, TypeError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("這筆決策紀錄已落正本（`decision_records`）；"
                          "取代舊決策時舊的那筆已標成已取代。")
        return ok(result)

    # -- 探路層：決策票（2026-12-31 完整規劃 3.3b）--------------------

    def _seat_of(self, coordinator: Any, session_id: str) -> str:
        """**這個 session 占的席位**（`角色/簡稱`）。

        **席位不准自報**——從正本的 `roles` 表查出來才算數。
        """
        row = coordinator.conn.execute(
            "SELECT role, short_name FROM roles WHERE session_id = ?",
            (session_id,)).fetchone()
        if row is None:
            return ""
        return "%s/%s" % (row["role"], row["short_name"])

    def _ticket_missing(self, coordinator: Any, ticket_id: str) -> Optional[Dict[str, Any]]:
        """找不到這張票 → 回 `NOT-FOUND`（不要讓它變成「內容不合格」）。"""
        row = coordinator.conn.execute(
            "SELECT id FROM decision_tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            return fail(CODE_NOT_FOUND, "找不到決策票 %s" % (ticket_id or "（空）"))
        return None

    def _tool_ticket_create(self, coordinator: Any, session_id: str,
                            args: Dict[str, Any]) -> Dict[str, Any]:
        """**開一張決策票**（規格 §3.3b）。"""
        assets = args.get("assets")
        if assets is not None and not isinstance(assets, list):
            return fail(CODE_CONTENT_MISSING, "assets 必須是陣列（連結或路徑）")
        blocked_by = args.get("blocked_by")
        if blocked_by is not None and not isinstance(blocked_by, list):
            return fail(CODE_CONTENT_MISSING, "blocked_by 必須是陣列（票編號）")
        map_id = str(args["map_id"])
        if coordinator.conn.execute(
                "SELECT id FROM maps WHERE id = ?", (map_id,)).fetchone() is None:
            return fail(CODE_NOT_FOUND, "找不到地圖 %s" % map_id)
        try:
            result = engine.create_ticket(
                coordinator.conn, map_id, str(args["type"]),
                str(args["title"]), str(args["question"]),
                assets=assets, blocked_by=blocked_by, session_id=session_id)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("這張票已開出（`decision_tickets`）；"
                          "它現在是**前線票**，等著被領。")
        return ok(result)

    def _tool_input_ticket_create(self, coordinator: Any, session_id: str,
                                  args: Dict[str, Any]) -> Dict[str, Any]:
        """**開一張手工準備票**（規格 §5.1a／§5.4a）。

        票掛在**需求的地圖**下；需求沒掛地圖 → 引擎自動建一張。
        """
        try:
            result = engine.create_ticket(
                coordinator.conn, "", "task",
                str(args["title"]), str(args["question"]),
                session_id=session_id,
                input_path=str(args.get("input_path") or ""),
                requirement_id=str(args["requirement_id"]))
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("這張手工準備票已開出（`type='task'`）。"
                          "把票編號填進驗收條款的 `input_ticket_id`——"
                          "**一張票可以給多條條款用**。")
        return ok(result)

    def _tool_reverify_complete(self, coordinator: Any, session_id: str,
                                args: Dict[str, Any]) -> Dict[str, Any]:
        """**補驗交件**（規格 §5.4c）。"""
        results = args.get("results")
        if not isinstance(results, list):
            return fail(CODE_CONTENT_MISSING, "results 必須是陣列")
        try:
            result = coordinator.complete_reverify(
                str(args["task_id"]), session_id, {"results": results})
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("補驗結果已寫回驗收紀錄（新一輪）。"
                          "不合格的條款**不會重開已結案的工單**——"
                          "引擎已開問題單，由規劃者裁決。")
        return ok(result)

    def _tool_ticket_claim(self, coordinator: Any, session_id: str,
                            args: Dict[str, Any]) -> Dict[str, Any]:
        """**領一張決策票**（規格 §3.3b 守衛 6）。"""
        ticket_id = str(args["ticket_id"])
        problem = self._ticket_missing(coordinator, ticket_id)
        if problem:
            return problem
        seat = self._seat_of(coordinator, session_id)
        if not seat:
            return fail(CODE_ROLE_DENIED,
                        "這個 session 還沒有席位——先呼叫 `fbflow_register` 認領席位，"
                        "才知道這張票是誰領的。")
        try:
            result = engine.claim_ticket(coordinator.conn, ticket_id, seat,
                                         session_id=session_id)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        return ok(result)

    def _tool_ticket_resolve(self, coordinator: Any, session_id: str,
                             args: Dict[str, Any]) -> Dict[str, Any]:
        """**解決一張決策票**（規格 §3.3b 守衛 1／2／3／5、§3.3c）。"""
        ticket_id = str(args["ticket_id"])
        problem = self._ticket_missing(coordinator, ticket_id)
        if problem:
            return problem
        try:
            result = engine.resolve_ticket(
                coordinator.conn, ticket_id, str(args["answer"]),
                human_evidence=str(args.get("human_evidence") or ""),
                task_id=str(args.get("task_id") or ""), session_id=session_id)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("這張票已解決（`status='resolved'`）→ "
                          "**已定決策清單**是查已解決的票即時生成的。")
        return ok(result)

    def _tool_ticket_close_oos(self, coordinator: Any, session_id: str,
                                args: Dict[str, Any]) -> Dict[str, Any]:
        """**把一張決策票超界關閉**（規格 §3.3b 守衛 4）。"""
        ticket_id = str(args["ticket_id"])
        problem = self._ticket_missing(coordinator, ticket_id)
        if problem:
            return problem
        try:
            result = engine.close_ticket_oos(
                coordinator.conn, ticket_id, str(args["reason"]),
                session_id=session_id)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("這張票已超界關閉（`status='closed_oos'`）；"
                          "同一張地圖已多一筆「確定不做」——"
                          "**超界關閉的票不進已定決策清單**。")
        return ok(result)

    def _tool_chart_map_complete(self, coordinator: Any, session_id: str,
                                 args: Dict[str, Any]) -> Dict[str, Any]:
        """**畫地圖交件**（規格 §3.5a）。

        守衛不過 → 回缺口代碼與「要改哪一欄」（角色才改得對）。
        """
        chart = args.get("chart")
        if not isinstance(chart, dict):
            return fail(CODE_CONTENT_MISSING, "chart 必須是物件（地圖交件內容）")
        try:
            result = coordinator.complete_chart_map(
                str(args["task_id"]), session_id, chart)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("地圖已開始行進（`status='walking'`）；"
                          "迷霧與決策票已落表——**接下來是前線派工**。")
        return ok(result)

    def _tool_rechart_complete(self, coordinator: Any, session_id: str,
                               args: Dict[str, Any]) -> Dict[str, Any]:
        """**畢業迷霧交件**（規格 §3.5c）。"""
        payload: Dict[str, Any] = {}
        for key in ("graduate", "out_of_scope", "still_fog"):
            value = args.get(key)
            if value is None:
                continue
            if not isinstance(value, list):
                return fail(CODE_CONTENT_MISSING, "%s 必須是陣列" % key)
            payload[key] = value
        try:
            result = coordinator.complete_rechart(
                str(args["task_id"]), session_id, payload)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("迷霧的去向已記錄；**還在迷霧的話下一趟會再派一棒**"
                          "（連續 2 次畢業不出來就停派、列入狀態警告）。")
        return ok(result)

    def _tool_map_abandon(self, coordinator: Any, session_id: str,
                          args: Dict[str, Any]) -> Dict[str, Any]:
        """**放棄地圖**（規格 §3.6b）：只有人透過規劃者轉達才能放棄。"""
        map_id = str(args["map_id"])
        if coordinator.conn.execute(
                "SELECT id FROM maps WHERE id = ?", (map_id,)).fetchone() is None:
            return fail(CODE_NOT_FOUND, "找不到地圖 %s" % map_id)
        try:
            result = engine.abandon_map(coordinator.conn, map_id,
                                        str(args["reason"]), session_id=session_id)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("地圖已放棄（`status='abandoned'`）、需求的地圖關聯已清空"
                          "→ **拆單閘門解除**；已解決的票與決策紀錄保留不刪。")
        return ok(result)

    def _tool_replan_complete(self, coordinator: Any, session_id: str,
                              args: Dict[str, Any]) -> Dict[str, Any]:
        """**重規劃交件**（規格 §4.2b）。

        守衛不過 → 回缺口代碼與「要改哪一欄」（角色才改得對）。
        """
        actions = args.get("actions")
        if actions is None:
            actions = []
        if not isinstance(actions, list):
            return fail(CODE_CONTENT_MISSING, "actions 必須是陣列")
        payload = {"actions": actions, "reason": str(args.get("reason") or "")}
        try:
            result = coordinator.complete_replan(
                str(args["task_id"]), session_id, payload)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("工單已照交件調整（新增／取代／取消）；"
                          "沒有調整的話，理由也記進 journal 了。")
        return ok(result)

    def _tool_feature_map_scan_complete(self, coordinator: Any, session_id: str,
                                        args: Dict[str, Any]) -> Dict[str, Any]:
        """**功能地圖掃描交件**（規格 §10.4b）。

        守衛不過 → 回缺口代碼與「要改哪一欄」（角色才改得對）。
        """
        payload = {
            "task_id": str(args["task_id"]),
            "feature_map_id": args.get("feature_map_id"),
            "drift": str(args.get("drift") or ""),
            "detail": str(args.get("detail") or ""),
        }
        try:
            result = coordinator.apply_feature_map_scan(
                payload["task_id"], session_id, payload)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("漂移已記錄（**掃描棒唯讀**：地圖與產品都沒動）；"
                          "第一波全部交齊後，引擎會派一棒維護。")
        return ok(result)

    def _tool_feature_map_complete(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**功能地圖維護交件**（規格 §10.4b）。

        **整批驗證**：任一列不過守衛 → 整批退回（不會部分落表）。
        """
        rows = args.get("rows")
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            return fail(CODE_CONTENT_MISSING, "rows 必須是逐列結果的陣列")
        changed_files = args.get("changed_files")
        if changed_files is None:
            changed_files = []
        if not isinstance(changed_files, list):
            return fail(CODE_CONTENT_MISSING, "changed_files 必須是檔案清單的陣列")
        payload = {
            "task_id": str(args["task_id"]),
            "outcome": str(args.get("outcome") or ""),
            "rows": rows,
            "changed_files": [str(item) for item in changed_files],
            "summary": str(args.get("summary") or ""),
        }
        try:
            result = coordinator.apply_feature_map_maintenance(
                payload["task_id"], session_id, payload)
        except workflow.GuardRejection as exc:
            return fail(exc.code, exc.message, **exc.details)
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        result["note"] = ("地圖已照交件更新（**只動地圖**）；"
                          "上次維護時間已更新 → 30 天內不會再派維護。")
        return ok(result)

    def _tool_feature_map_skip(self, coordinator: Any, session_id: str,
                               args: Dict[str, Any]) -> Dict[str, Any]:
        """**宣告跳過本輪功能地圖維護**（規格 §10.4c 的人的出口）。

        退件滿 3 次就停派、要人裁決——這一支就是那個出口。
        """
        try:
            result = coordinator.skip_feature_map_maintenance(
                str(args.get("reason") or ""))
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        if not result.get("ok"):
            return fail(result.get("code", CODE_CONTENT_MISSING),
                        result.get("message", "跳過功能地圖維護失敗"))
        result["note"] = ("已宣告跳過本輪功能地圖維護（理由記 journal）；"
                          "引擎不再重派這輪的掃描棒／維護棒。")
        return ok(result)

    def _tool_error_cleanup_report(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**交錯誤清除紀錄**（修錯誤的工單結案前必交）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        judgments = args.get("judgments")
        if not isinstance(judgments, list):
            return fail(CODE_CONTENT_MISSING, "judgments 必須是逐處判定的清單")
        try:
            result = coordinator.report_error_cleanup(
                session_id, str(args["work_id"]), str(args.get("pattern") or ""),
                [str(x) for x in (args.get("search_terms") or [])],
                str(args.get("search_scope") or ""),
                int(args.get("found_count") or 0),
                int(args.get("cleaned_count") or 0),
                int(args.get("kept_count") or 0),
                judgments,
                args.get("rule_candidate_id"),
                str(args.get("rule_location") or ""),
                int(args.get("comment_removed_count") or 0),
                args.get("comment_before"),
                args.get("comment_after"),
                int(args.get("residual_count") or 0))
        except (TypeError, ValueError) as exc:
            return fail(CODE_CONTENT_MISSING, str(exc))
        if not result.get("ok"):
            return fail(result.get("code", CODE_CONTENT_MISSING),
                        result.get("message", ""),
                        details=result.get("details", {}))
        return ok(result.get("data", {}))

    def _tool_error_cleanup_complete(self, coordinator: Any, session_id: str,
                                      args: Dict[str, Any]) -> Dict[str, Any]:
        """**交結案總清的結果**（本輪錯誤型態逐型清除紀錄）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        records = args.get("records")
        if not isinstance(records, list):
            return fail(CODE_CONTENT_MISSING, "records 必須是逐型的清除紀錄清單")
        result = coordinator.apply_error_cleanup(
            str(args["task_id"]), 1, session_id, records, args.get("summary"))
        if not result.get("ok"):
            return fail(result.get("code", CODE_CONTENT_MISSING),
                        result.get("message", ""),
                        details=result.get("details", {}))
        return ok(result.get("data", {}))

    def _tool_issue_create(self, coordinator: Any, session_id: str,
                           args: Dict[str, Any]) -> Dict[str, Any]:
        role = self._role_of(coordinator, session_id)
        issue_id = coordinator.create_issue(
            str(args["work_id"]), session_id, role,
            str(args["trigger_kind"]), str(args["problem"]), str(args["location"]),
            str(args["tried"]), str(args["impact"]), str(args["question"]),
            str(args.get("completion_criteria") or ""))
        issue = workflow.load_issue(coordinator.conn, issue_id)
        return ok({"issue_id": issue_id, "state": issue["state"] if issue else ""})

    def _tool_milestone_create(self, coordinator: Any, session_id: str,
                               args: Dict[str, Any]) -> Dict[str, Any]:
        wanted = args.get("requirement_ids")
        if not isinstance(wanted, list) or not wanted:
            return fail("milestone.no_requirement",
                        "里程碑必須宣告它交付哪條需求（requirement_ids 至少一條）——"
                        "沒有需求的段落不會有任何工單，會把後面的段擋死")
        milestone_id = coordinator.create_milestone(
            int(args["seq"]), str(args["name"]), str(args["outcome"]),
            [str(r) for r in wanted])
        return ok({"milestone_id": milestone_id})

    # -- 狀態 ---------------------------------------------------------

    def _tool_status(self, coordinator: Any, session_id: str,
                     args: Dict[str, Any]) -> Dict[str, Any]:
        conn = coordinator.conn
        tasks = conn.execute(
            "SELECT * FROM tasks WHERE assigned_session = ? AND status = 'open'"
            " ORDER BY created_at", (session_id,)).fetchall()
        current = conn.execute(
            store.SQL_MILESTONE_NEXT).fetchone()
        awaiting = coordinator.awaiting_list()
        # 已確認需求清單：PLANNER 的 decompose 需要它取得 requirement_id。
        # 沒有這個就得到「我無法確定哪些需求被確認」然後回頭問人（實測踩過）。
        requirements = conn.execute(
            store.SQL_REQUIREMENT_CONFIRMED).fetchall()
        works = conn.execute(
            "SELECT id, title, state, version FROM works WHERE state <> 'closed'"
            " AND COALESCE(superseded_by, '') = '' ORDER BY id").fetchall()
        # **被取代的工單也要看得見**——不然人會以為它還在跑。
        superseded = conn.execute(
            "SELECT id, title, state, superseded_by, supersede_reason FROM works"
            " WHERE COALESCE(superseded_by, '') <> '' ORDER BY id").fetchall()
        return ok({
            "session_id": session_id,
            "role": self._role_of(coordinator, session_id),
            "tasks": [dict(t) for t in tasks],
            "confirmed_requirements": [dict(r) for r in requirements],
            "open_works": [dict(w) for w in works],
            "superseded_works": [dict(w) for w in superseded],
            "current_milestone": dict(current) if current else None,
            "awaiting": awaiting,
            # **引擎的聲音**：派不出去、沒有人接手的單子。
            # 沒有這一段的話，「沒人接手」只存在於引擎記憶體裡，
            # 人問引擎也問不到 → 單子靜靜卡著，沒有人知道要開 session
            # （live 實測：2026-11-23 00:43~10:41 零訊息、10 小時零提交）。
            "unassigned": coordinator.unassigned_targets(),
            # **卡在訪談的需求**（2026-12-29 使用者指示）：
            # 被派了太多次訪談棒、一直沒被 `covers` 涵蓋 → 引擎停止重派 →
            # **人要看得到**（人可用 `requirement confirm --interview-file` 補）。
            "interview_stalled": coordinator.interview_stalled_requirements(),
            # **卡在設計決策回報的需求**（規劃 §2.4b）：
            # 被派了太多次設計決策回報棒、一直沒回報 → 引擎停止重派 →
            # **人要看得到**（人可用 `design-notes complete --file` 補）。
            "design_notes_stalled": coordinator.design_notes_stalled_requirements(),
            # **待人事項**（2025-12-31 完整規劃 5.3a）：三類逐筆列
            # （待人測條款／未解決的手工準備票／等人裁決事項）。
            # 數量為零時給空清單，不省略欄位。
            "pending_human": workflow.pending_human_items(conn),
            # **地圖現況**（2026-12-31 完整規劃 3.4b）：每張**未清空**地圖
            # 列目的地、狀態、前線票數、迷霧數、已解決票數。
            # **全清空時給空清單，不省略欄位**（要能一眼看出「真的沒有」）。
            "maps": engine.maps_status(conn),
            # **規則總帳的狀態警告**（2026-12-31 完整規劃 10.3c）：
            # 豁免到期（逐筆列規則、錯誤類別、到期日、批准人）、
            # 退場兩表狀態不一致、棘輪超出基準。
            # **引擎不自動改狀態**——警告不清除直到人用指令改狀態。
            "rule_warnings": workflow.rule_status_warnings(conn),
            # **巡檢結果**：哪張單有問題（停滯、派不到、等人太久…）。
            "health": coordinator.health_check(),
            # **上下文收合紀錄**：哪個 session 什麼時候 compact 過、
            # 引擎又叫它收合過幾次（來源：detected＝宿主紀錄、requested＝引擎要求）。
            "compacts": compact.ledger_snapshot(conn),
            # **目前用哪一種收合方式**（compact＝壓縮／reset＝清空對話）。
            "compact_mode": compact.mode_of(conn),
            # **這個 session 連的引擎是不是舊版**（2026-11-26）。
            # 舊版 → 新增的 MCP 工具它看不到也用不了 → 要人重連。
            # 放在這裡是因為 **status 是每輪都會呼叫的工具**，
            # 提示詞有 1,500 字上限，沒空間放這種提醒。
            "engine": coordinator.session_engine_status(session_id),
            # **辦公室開在哪**：辦公室是 `fbf.py office` 起的另一個行程，
            # 網址只有那個行程知道 → 沒有這一段，session 答不出「辦公室在哪」
            # （實測：PLANNER 找不到開啟辦公室的指令，規格裡也沒寫）。
            "office": office.lookup_office(coordinator.root),
        })

    # -- 驗證檢查 ---------------------------------------------------

    def _tool_verification_run(self, coordinator: Any, session_id: str,
                               args: Dict[str, Any]) -> Dict[str, Any]:
        """**重跑一條驗證檢查**（10.5c）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        try:
            check_id = int(args.get("check_id"))
        except (TypeError, ValueError):
            return fail(CODE_INPUT_INVALID, "check_id 必須是整數。")
        result = engine.run_verification_check(conn, coordinator.root, check_id)
        if not result.get("ok"):
            return fail(result.get("code", CODE_INTERNAL), result.get("message", ""),
                        output=result.get("output", ""))
        return ok(result)

    def _tool_verification_revise(self, coordinator: Any, session_id: str,
                                  args: Dict[str, Any]) -> Dict[str, Any]:
        """**修訂或退場一條驗證檢查**（10.5d）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        try:
            check_id = int(args.get("check_id"))
        except (TypeError, ValueError):
            return fail(CODE_INPUT_INVALID, "check_id 必須是整數。")
        row = conn.execute("SELECT * FROM verification_checks WHERE id = ?",
                           (check_id,)).fetchone()
        if row is None:
            return fail("verification.not_found",
                        "沒有這一條驗證檢查：%s" % check_id)
        reason = str(args.get("reason") or "").strip()

        # **退場**（10.5d）：要附理由；退場不需人批准；**不准改回 active**。
        if bool(args.get("retire")):
            if not reason:
                return fail("verification.retire_reason_missing",
                            "退場必須附理由（放棄引用不等於放寬性質）。")
            conn.execute("UPDATE verification_checks SET status = 'retired'"
                         " WHERE id = ?", (check_id,))
            store.journal(conn, "verification.retired", str(check_id),
                          actor=session_id, detail={"check_id": check_id,
                                                    "reason": reason})
            return ok({"check_id": check_id, "status": "retired", "reason": reason,
                       "note": "這一列已退場，不再被引用；要恢復就種一列新的。"})

        if row["status"] == "retired":
            return fail("verification.retired",
                        "這一條已退場，不准改回來（要恢復就種一列新的）。")

        # **涵蓋範圍白名單**（10.5b）：超出範圍 → 退件，代碼要對。
        covered_files = args.get("covered_files")
        if covered_files is not None:
            problem = workflow.verification_scope_problem(covered_files)
            if problem:
                return fail(workflow.GAP_VERIFICATION_SCOPE_EXCEEDED, problem)

        # **能失敗示範**（10.5b）：四欄齊全且結束碼非零才算有示範。
        demo = args.get("can_fail_demo")
        if demo is not None and not workflow.verification_demo_complete(demo):
            return fail(workflow.GAP_VERIFICATION_CAN_FAIL_MISSING,
                        "能失敗示範缺欄或示範結束碼為零 → 視同沒有示範。"
                        "四欄：variant／counterexample／command／observed_exit。")

        new_text = args.get("property_text")
        changed = False
        if new_text is not None:
            normalized = workflow.normalize_property_text(new_text)
            current = workflow.normalize_property_text(row["property_text"])
            if normalized and normalized != current:
                # **改弱性質要理由＋人批准**（10.5d）。
                if not reason:
                    return fail(workflow.GAP_VERIFICATION_PROPERTY_WEAKENED,
                                "改性質文字要附變更理由。")
                key = workflow.verification_approval_key(check_id, normalized)
                if not store.get_setting(conn, key):
                    # **記下代理提的是哪一句** → 人批准時才知道要簽哪個雜湊。
                    store.set_setting(conn,
                                      workflow.verification_proposal_key(check_id),
                                      normalized)
                    return fail(
                        workflow.GAP_VERIFICATION_PROPERTY_WEAKENED,
                        "改性質文字要**人批准**：請人先跑 "
                        "`fbf.py verification approve-property --id %d --reason \"<理由>\"`"
                        "（批准只對這一次、這個文字有效）。" % check_id)
                # **用掉就刪**（一次批准只對一次）。
                conn.execute("DELETE FROM settings WHERE key = ?", (key,))
                conn.execute(
                    "UPDATE verification_checks SET property_text = ?,"
                    " status = 'stale', can_fail_demo = NULL WHERE id = ?",
                    (normalized, check_id))
                store.journal(conn, "verification.property_changed", str(check_id),
                              actor=session_id,
                              detail={"check_id": check_id, "reason": reason,
                                      "before": current, "after": normalized})
                changed = True

        if demo is not None and not changed:
            conn.execute("UPDATE verification_checks SET can_fail_demo = ?"
                         " WHERE id = ?",
                         (json.dumps(demo, ensure_ascii=False), check_id))
        return ok({
            "check_id": check_id,
            "property_changed": changed,
            "note": ("性質文字改了 → 這一列變 `stale`、能失敗示範清空；"
                     "必須重跑加重新示範才能再被引用。"
                     if changed else "已更新。"),
        })

    # -- 只追加決策紀錄 -----------------------------------------------

    def _tool_execution_log_append(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**記一列決策紀錄**（10.6b）——只追加，寫錯了要補新列取代。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        supersedes = args.get("supersedes_id")
        try:
            supersedes_id = int(supersedes) if supersedes not in (None, "") else None
        except (TypeError, ValueError):
            return fail(CODE_INPUT_INVALID, "supersedes_id 必須是整數（或不帶）。")
        try:
            with store.tx(conn):
                log_id = workflow.append_execution_log(
                    conn, str(args.get("stage") or ""), str(args.get("decision") or ""),
                    reason=str(args.get("reason") or ""),
                    evidence_ref=str(args.get("evidence_ref") or ""),
                    work_id=str(args.get("work_id") or "") or None,
                    outcome=str(args.get("outcome") or ""),
                    supersedes_id=supersedes_id)
        except ValueError as exc:
            return fail(_gap_code_of(str(exc)), str(exc))
        return ok({"log_id": log_id,
                   "run_marker": workflow.current_execution_marker(conn),
                   "note": ("已記一列。**只追加**：寫錯了要補一列新的"
                            "（supersedes_id 指向這一列），不准改、不准刪。")})

    def _tool_execution_log_review(self, coordinator: Any, session_id: str,
                                   args: Dict[str, Any]) -> Dict[str, Any]:
        """**寫一列跨模型審查紀錄**（10.6d）。"""
        conn = coordinator.conn
        if not prompts.check_uuid(conn, session_id, str(args.get("session_uuid") or "")):
            return fail(CODE_SESSION_UNVERIFIED, SESSION_UNVERIFIED_MESSAGE)
        reviewer_model = str(args.get("reviewer_model") or "").strip()
        reason = str(args.get("reason") or "").strip()
        outcome = str(args.get("outcome") or "").strip()
        problem = workflow.execution_log_review_problem(conn, reviewer_model,
                                                         reason, outcome)
        if problem:
            return fail(workflow.GAP_LOG_REVIEW_MISSING, problem)
        try:
            with store.tx(conn):
                log_id = workflow.append_execution_log(
                    conn, workflow.LOG_STAGE_REVIEW,
                    "%s%s" % (workflow.LOG_REVIEW_DECISION_PREFIX, reviewer_model),
                    reason=reason,
                    evidence_ref=str(args.get("evidence_ref") or ""),
                    outcome=outcome)
        except ValueError as exc:
            return fail(_gap_code_of(str(exc)), str(exc))
        return ok({"log_id": log_id,
                   "run_marker": workflow.current_execution_marker(conn),
                   "note": ("審查列已記。**不准改舊的審查列**——"
                            "要重審就再寫一列新的。")})

    # ------------------------------------------------------------ JSON-RPC

    def handle(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """處理一則 JSON-RPC 訊息。通知（沒有 id）回 None。"""
        method = message.get("method")
        message_id = message.get("id")
        params = message.get("params") or {}

        if method == "initialize":
            result = self._initialize(params)
        elif method == "notifications/initialized":
            return None
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [
                {"name": t["name"], "title": t.get("title", ""),
                 "description": t["description"],
                 "inputSchema": t["inputSchema"]} for t in TOOLS]}
        elif method == "tools/call":
            result = self._tools_call(params)
        else:
            if message_id is None:
                return None
            return {"jsonrpc": "2.0", "id": message_id,
                    "error": {"code": -32601, "message": "method not found: %s" % method}}

        if message_id is None:
            return None
        return {"jsonrpc": "2.0", "id": message_id, "result": result}

    def _initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """`initialize` 沒有 session 上下文（OpenCode 只在 tools/call 帶 `_meta`），
        所以這裡回**通用**說明；屬於這個 session 的私有提示詞由
        `fbflow_register` 回傳（那才是「逐 session 渲染」的地方）。"""
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "FBF ENGINE（MCP）：多 session 接力完成一張工單，狀態只由協調器推進。\n"
                "第一步：確認這個專案已加入——呼叫 fbflow_project_join"
                "（建立正本與三個角色席位，並把這個 session 綁到這個專案；"
                "已經加入過就只補缺的部分，不會洗掉既有資料）。\n"
                "第二步：呼叫 fbflow_register（帶 role、short_name）"
                "綁定角色並取得你的私有提示詞（含專屬 UUID）。\n"
                "專案由 host 綁定，不要在參數裡指定專案。\n"
                "之後一律用 MCP 工具，不要用 CLI。\n"
                "寫入工具要帶 session_uuid（你註冊時拿到的，只有你知道）。\n"
                "規則正本在 %s/SKILL.md 與 %s/spec/FBF ENGINE工作流.md——動工前先讀。"
                % (paths.mcp_root(), paths.mcp_root())
            ),
        }

    def _tools_call(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = str(params.get("name") or "")
        args = params.get("arguments")
        if not isinstance(args, dict):
            args = {}
        envelope = self.call_tool(name, args, params)
        text = json.dumps(envelope, ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}],
                "isError": not envelope.get("ok", False)}

    # ------------------------------------------------------------ 迴圈

    def serve(self, stdin=None, stdout=None) -> None:
        """stdio 迴圈（newline-delimited JSON-RPC）。

        **stdio 傳輸必須是 UTF-8**（MCP 契約）。Windows 的預設主控台編碼
        不是 UTF-8（cp950／cp437…），不強制就會送出**主機端解不掉的位元組**——
        回應裡的中文直接變成亂碼，握手失敗。所以這裡主動把三個標準流設成
        UTF-8，不受環境變數（`PYTHONIOENCODING`）或主控台字碼頁影響。
        """
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        _force_utf8(stdin, errors="replace")
        _force_utf8(stdout, errors="strict")
        _force_utf8(sys.stderr, errors="replace")
        # MCP 程序開始服務就啟動排程，無須等待 session 呼叫工具。
        root = os.environ.get(ENV_PROJECT_ROOT, "").strip() or self.default_root
        if not root:
            root, _ = self.resolve_project()
        if root:
            self.coordinator_for(root)
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            response = self.handle(message)
            if response is None:
                continue
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()

    def close(self) -> None:
        for root in list(self._residents):
            try:
                self._residents[root].stop(close=False)
            except Exception:  # noqa: BLE001, S110  # 理由：關閉路徑：停不掉就跳過，不影響其他清理
                pass
        for root in list(self._coordinators):
            try:
                self._coordinators[root].close()
            except Exception:  # noqa: BLE001, S110  # 理由：關閉路徑：關不掉就跳過，不影響其他清理
                pass


def main(argv: Optional[List[str]] = None) -> int:
    """進入點：`python -m fbf_engine.mcp_server`（不帶參數也可跑）。

    安裝器寫進設定的啟動命令用的是**當時跑安裝器的那個 Python**——
    不要假設它叫 `python3`。
    """
    import argparse
    parser = argparse.ArgumentParser(description="FBF ENGINE MCP server（stdio）")
    parser.add_argument("--project", default="",
                        help="綁定單一專案（不給就是多專案模式）")
    parser.add_argument("--endpoint", default="", help="OpenCode server endpoint")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--no-resident", action="store_true",
                        help="不啟動常駐協調器（只當 MCP 介面）")
    args = parser.parse_args(argv)

    server = MCPServer(args.project, endpoint=args.endpoint,
                       interval_seconds=args.interval,
                       resident=not args.no_resident)
    try:
        server.serve()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
