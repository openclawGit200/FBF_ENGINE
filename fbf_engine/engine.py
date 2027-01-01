"""FBF ENGINE 的**協調層**：對照正本、套用提交、佇列派工、重試與計數。

這一層是**常駐進程的心臟**。它持有 timer、持有租約、持有狀態機的唯一寫入權。
MCP 只是它的介面（規格第 6 節）。

**最重要的一條**：同一個 submission 只能被套用一次。
做到這件事靠三件事同時成立：
1. `submissions` 對 (task_id, session_id, stage, expected_version) 有 UNIQUE 約束；
2. 狀態更新用 `WHERE id=? AND version=?` 的樂觀鎖，更新筆數 0 → 標 `stale`；
3. 租約世代在每次寫入前驗證——舊進程不能寫進新進程的世代。

交易順序（規格第 6 節，逐字照做）：
    取候選 submission → **交易外**查平台回執
    BEGIN IMMEDIATE
        重讀 task、work.version、指派、submission.status、租約世代
        不符      → submission=stale
        回執不足  → submission=unverified
        守衛不過  → submission=rejected
        全通過    → 寫內容／結果、version+1、下一 task/outbox、decision、applied
    COMMIT
    **交易外**送 outbox；送後回寫結果

**平台呼叫一律不得在 SQLite 交易內**（會把寫鎖握住不放）。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import (claude_command, compact, evidence_pack, hostact, hostterm,  # noqa: E501
               opencode_command, paths, platform, project, project_state, prompts,
               receipts, rule_pipeline, store, workflow)

#: outbox 狀態。詞彙沿用既有 INFORM 通道（v1 專案的 `workflow_outbox` 表），
#: 讓兩套系統對同一件事的描述一致：
#: `queued`（待送）→ `sending`（送出中）→ `submitted`（平台已接受，未確認）
#: → `delivered`（已確認收到）；失敗 `failed`；狀態不明 `unknown`。
OUT_QUEUED = "queued"
OUT_SENDING = "sending"
OUT_SUBMITTED = "submitted"
OUT_DELIVERED = "delivered"
OUT_FAILED = "failed"
OUT_UNKNOWN = "unknown"

#: submission 狀態
SUB_PENDING = "pending"
SUB_APPLIED = "applied"
SUB_STALE = "stale"
SUB_UNVERIFIED = "unverified"
SUB_REJECTED = "rejected"
#: 回執等到截止仍未核對 → 這筆提交**到期了**（終態，不再被 tick 重查）。
#: 跟 `rejected`（內容退件、可補件重交）不同：平台回執對不上就證明不了任何事，
#: 留著每輪重查會**無限重查、卡死流程**（W-004／W-013 的 `receipt.unverified`
#: 就是這樣卡住的）→ 標 `expired`、作廢舊 task、換新 task 重試；
#: 重試達上限就標待人處理，留**可見的人工出口**。
SUB_EXPIRED = "expired"

#: 派送退避（秒）。指數退避，最多 5 次。
BACKOFF_SECONDS = (5, 15, 45, 135, 300)

#: presence 暫緩（忙碌／查不到）時的最大暫緩次數。
#: 超過就不必再等，直接標待人處理——**不允許無限等待**（規格第 6 節）。
#: 預設 240 × 30 秒 = 2 小時。本地模型比雲端慢得多，「忙碌」是常態，
#: 所以這個上限要寬鬆；但它必須存在，否則沒人會知道有張單卡在派不出去。
MAX_DEFERRALS = 240

#: unverified 提交的重查期限（秒）
UNVERIFIED_DEADLINE_SECONDS = 600

#: 回執被別的提交用過（永久性問題 → 退回要求重交，不是重試）
REASON_RECEIPT_MESSAGE_REUSED = "receipt.message_reused"

#: 席位被占住卻超過這個小時數沒有活動 → 標成 `stale`（孤兒席位的線索）。
#: 這是**線索**，不是自動釋放——釋放是人的決定。
SEAT_STALE_HOURS = 12


def _idle_hours(timestamp: str) -> float:
    """從時間字串算出「距今幾小時」。沒有紀錄 → 回 -1（= 從來沒有活動）。"""
    if not timestamp:
        return -1.0
    try:
        moment = time.strptime(timestamp, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return -1.0
    return max(0.0, (time.time() - time.mktime(moment)) / 3600.0)

#: 一次 tick 的最大提交處理數（避免單趟卡住整個循環）
MAX_SUBMISSIONS_PER_TICK = 50


def _age_minutes(timestamp: Optional[str]) -> float:
    """從時間字串算出「距今幾分鐘」。沒有紀錄或格式不對 → 回 0。"""
    if not timestamp:
        return 0.0
    try:
        moment = time.strptime(timestamp[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return 0.0
    return max(0.0, (time.time() - time.mktime(moment)) / 60.0)


def _parse_seat_request(note: str) -> Tuple[str, int]:
    """**從人的回覆裡讀出「要加哪個角色、幾個席位」**（2026-12-04 DEC-025）。

    **形狀**：`"WORKER ×1"`、`"WORKER x2"`、`"WORKER"`（→ 1 個）、`"worker 兩個"`。
    讀不出角色 → 回 `("", 0)`（呼叫端要把它變成一句清楚的錯誤訊息）。

    **為什麼要解析自由文字**：PLANNER 是 agent，它把人的話轉述過來，
    轉述的形式無法完全預期 → 這裡接受幾種常見寫法，
    但**只認得出角色與數量，其他一律當沒說**（寧可問清楚，不要猜錯了開錯席位）。

    **數字要比對「×N」而不是抓到第一個數字**（2026-12-04）：
    人的回覆裡常夾帶別的編號——例如「使用者說：加一個 WORKER，
    另外 W-001 那張也要看一下」→ **第一個數字是 001，不是數量**。
    → 所以：**先找「×N／xN／乘 N」這種明確的數量寫法**，
    找不到才退回中文數量詞，最後才用裸數字。
    """
    text = str(note or "").strip()
    if not text:
        return "", 0
    role = ""
    for candidate in ("WORKER", "PLANNER", "THINKER"):
        if re.search(r"\b%s\b" % candidate, text, re.IGNORECASE):
            role = candidate
            break
    if not role:
        return "", 0
    # **先找明確的數量寫法**（×2、x3、乘 4）——它不會跟別的編號混淆。
    match = re.search(r"[×xX*＊]\s*(\d+)", text)
    if not match:
        match = re.search(r"乘\s*(\d+)", text)
    if match:
        try:
            return role, max(1, int(match.group(1)))
        except ValueError:
            return role, 1
    # **中文數量詞**。
    for pattern, count in ((r"(三|3)\s*個", 3), (r"(兩|2|二)\s*個", 2),
                            (r"(double|two)", 2), (r"(triple|three)", 3)):
        if re.search(pattern, text, re.IGNORECASE):
            return role, count
    # **最後才用裸數字**——而且要排除看起來像工單編號的（W-001、CA-002…）。
    bare = re.search(r"(?<![A-Za-z-])(\d+)(?![A-Za-z-])", text)
    if bare:
        try:
            return role, max(1, int(bare.group(1)))
        except ValueError:
            return role, 1
    return role, 1


def _dict_list(value: Any) -> List[Dict[str, Any]]:
    """把可能是陣列的東西整理成「只含 dict 的清單」。

    **模型交來的形狀不可信**：可能是 None、單一 dict、字串、陣列。
    一律先整理成清單再處理——不整理就會在迭代時炸掉。
    """
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, dict)]


def _json_list(value: Any) -> List[Any]:
    """把 JSON 陣列字串整理成陣列（形狀不可信；壞掉就當空陣列）。"""
    if isinstance(value, list):
        return list(value)
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _string_list(value: Any) -> List[str]:
    """把證據引用整理成「字串清單」（模型交來的形狀不可信）。"""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _int_or_none(value: Any) -> Optional[int]:
    """把交件裡的編號讀成整數（讀不出來回 None——不是 0 號）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _conflicts_resolved(conflicts: List[Any]) -> bool:
    """**衝突有沒有人的裁決結果**（8.5c）。

    **沒有裁決結果 → 候選狀態停在 `validating`，不准升級。**
    裁決結果寫在衝突物件的 `resolution`／`decision`／`human_decision` 其中一欄。
    """
    for item in conflicts:
        if not isinstance(item, dict):
            continue
        for key in ("resolution", "decision", "human_decision"):
            if str(item.get(key) or "").strip():
                return True
    return False


def start_new_project(conn: sqlite3.Connection, actor: str = "human",
                      reason: str = "") -> Dict[str, Any]:
    """**專案已結案、又有了新工作 → 開一個新專案（發新的專案代碼）。**

    **使用者裁決（2026-11-28）**：

    1. 走**專案建立流程** → 一個新專案代碼。
    2. **專案已結案**（不管復盤做完沒）→ **只要開新工單，就視為新專案** →
       新的專案代碼。

    **為什麼要換代碼**（這次改動真正要修的洞）：
    以前「這個專案是誰」是**寫死的** `PRJ-001` ＋ `settings.closed_at`，
    專案代碼只是拿來顯示的 → 復盤產出**跨輪累積、從不清空**，
    復盤的**輸入**（退件紀錄）也不分輪 → PLANNER 每一輪都在重講上一輪的故事，
    還漏掉這一輪真正該反思的退件（實測 2026-11-27：同一件事記了 3 次、
    本輪的 4 筆退件一筆沒提）。

    **現在**：專案代碼就是生命週期的錨點——
    結案審、結案後詢問、復盤產出全部掛在**當前代碼**上 → 每一輪自然分開。

    **不動的**：已結案的工單、上一輪的結案理由（那是歷史，不是錯了要清掉）。

    **做成模組層函式**（不用 Coordinator 方法）：它只需要 `conn`，
    而「人下指令」這條路徑走的是 CLI、拿不到 Coordinator。
    """
    with store.tx(conn):
        old_code = project.current_code(conn)
        # **還沒結案 → 不開新的**：現在這一輪還在跑，開新的等於把
        # 正在進行的工作切掉。判準是「這個專案代碼封存了沒有」
        # （不是 `closed_at`——那個會被清掉，判準必須耐得住）。
        if not project.is_closed(conn, old_code):
            return {"ok": True, "reopened": False, "project_code": old_code,
                    "message": "這個專案還沒結案，不用開新的"}
        previous = conn.execute(
            "SELECT reason FROM project_reviews WHERE id = ?", (old_code,)).fetchone()
        previous_reason = previous["reason"] if previous else ""
        new_code = project.issue_code(conn, reason=reason or "專案有了新工作")
        store.set_setting(conn, "closed_at", "")
        store.set_setting(conn, "closed_by", "")
        # **收掉上一輪還開著的單**——它們問的是「上一輪的工作」。
        # 不收的話它們會**擋住新的結案檢視**（`_maybe_review_project` 會看到
        # 「還有開著的 task」就停）——實測就卡在這裡。
        stale: List[str] = []
        for stage, op in ((workflow.STAGE_POST_CLOSE, "post_close.cancel"),
                          (workflow.STAGE_PROJECT_REVIEW, "project_review.cancel")):
            for r in conn.execute(
                    store.SQL_TASK_IDS_OPEN_BY_STAGE,
                    (stage,)).fetchall():
                store.cancel_task(conn, r["id"])
                store.journal(conn, op, r["id"], actor=actor,
                              detail={"reason": "專案重新開案", "project_code": new_code})
                stale.append(r["id"])
        store.journal(conn, "project.open", new_code, actor=actor,
                      detail={"reason": reason or "專案有了新工作",
                              "previous_code": old_code,
                              "previous_reason": previous_reason,
                              "cancelled_tasks": stale})
    # **專案又被工作 → 又可以被指向**（與結案時的解除綁定相反）：
    # 清掉結案標記，並把這個專案的綁定寫回來。
    root = store.project_root_of(conn)
    rebound = []
    if root:
        project_state.clear_marker(root)
        command = paths.resolve_python_command()
        for name, merge in (("opencode.json", paths.merge_server),
                            (".mcp.json", paths.merge_claude)):
            config = os.path.join(root, name)
            if os.path.isfile(config):
                merge(config, project_root=root, python_command=command)
                rebound.append(config)
    return {"ok": True, "reopened": True, "project_code": new_code,
            "previous_code": old_code,
            "rebound_configs": rebound,
            "message": "已開新專案（代碼 %s）——下一輪 tick 會派結案檢視" % new_code}


class _StaleSubmission(Exception):
    """套用時樂觀鎖沒中（版本被別人改過）→ **整筆交易回滾**、標 `stale`。

    不能就地 `return`：`apply_stage`／`record_handoff` 已經寫進去了，
    留著就是半套用的狀態。丟例外讓 `store.tx` 回滾，再在交易外標 stale。
    """

#: 同一個階段最多退件幾次（超過就標待人處理，不允許無限繞圈）。
#:
#: 退件是**流程迴圈**不是資源配額——它數的是「這張單在同一棒上被退幾次」。
#: 三次還改不過來，通常是契約理解錯了，要人介入。
MAX_STAGE_REJECTIONS = 3

#: 同一階段**格式類退件**（表格／欄位／形狀沒填對）最多幾次才升級成人看得見的議題。
#:
#: 為什麼要有這個上限（2026-12-26 DEC-060）：
#: 使用者裁示「MCP 退的件不計入退件計數」——格式類退件**不再燒掉**
#: `MAX_STAGE_REJECTIONS` 那个「停等人」的預算。但**不能完全沒有上限**：
#: 角色一直填錯就會無限繞圈、一直重派、一直燒 token。
#:
#: 所以格式類退件走**另一個預算**：到這個數才停下來，
#: 而且停下來時**附上「錯在哪一欄、照什麼改」**（不是一句「請裁決」）。
MAX_STAGE_FORMAT_ROUNDS = 6

# ---------------------------------------------------------------- 功能地圖（§10.4）
#
# **地圖不是文件裝飾，是維護時逐項實走的清單**（2026-12-31 完整規劃 10.4）：
# 走得通才算已驗證；走不通就明說到不了或被擋住——
# **不准用「程式碼看起來有這個功能」代替實走**。
#
# 這裡放**觸發與落表**；證明標準與交件形狀的守衛在 `workflow.py`；
# 提示詞在 `prompts.py`；過期警告與看板在 `health_check`／`dashboard.py`。

#: **兩個門檻寫死**（規格 §10.4c／10.4d：不准自行調整）。
#: 30 天＝距上次維護超過就觸發一次維護；
#: 60 天＝`verified` 的列多久沒實走驗證就改 `stale`。
FEATURE_MAP_MAINTENANCE_DAYS = 30
FEATURE_MAP_STALE_DAYS = 60

#: **功能地圖維護的 settings 鍵**（規格 §10.4c／10.4d 寫死）。
#: `feature_map_maintenance_for`＝已觸發維護的專案代碼（同一輪只觸發一次）。
SETTING_FM_MAINTENANCE_FOR = "feature_map_maintenance_for"
#: `feature_map_last_maintenance_at`＝上次維護完成時間。
SETTING_FM_LAST_MAINTENANCE_AT = "feature_map_last_maintenance_at"
#: `feature_map_git_baseline`＝維護棒派工時的 `git status --porcelain` 路徑清單。
SETTING_FM_GIT_BASELINE = "feature_map_git_baseline"
#: **本輪維護編號**（掃描棒與維護棒共用同一個；引擎組裝，格式＝專案代碼＋觸發時間）。
SETTING_FM_RUN = "feature_map_run"
#: **人宣告跳過本輪維護**（理由記 journal；`last_maintenance_at` 照常更新）。
SETTING_FM_SKIPPED = "feature_map_skipped"

#: **維護棒不准改的檔案範圍**（專案根目錄下）——地圖文件本身。
#: 加上經工具更新的 `feature_map` 表本身（那不是檔案，不在這個清單裡）。
FEATURE_MAP_DOC_DIR = "docs/feature-map/"

#: **掃描棒／維護棒退件上限各 3 次**（超過停派並進健康警告）。
FEATURE_MAP_MAX_REJECTIONS = 3

#: **同一條需求最多被派幾次訪談棒**（2026-12-29 使用者指示）。
#:
#: **為什麼要有這個上限**：2026-12-29 使用者指示「GRILL ME 階段由 PLANNER
#: 決定是否結束」→ `grill.target_not_covered`（這一棒被派去訪談的需求，
#: 交件的 `covers` 卻沒涵蓋它）**改成不阻擋**（引擎不該替 PLANNER 判斷）。
#: 但那會留下一個**無限迴圈**：那一條需求永遠是「未確認且未訪談」
#: → 永遠被派 → PLANNER 可能一直不涵蓋它 → **席位空轉、燒 token、
#: 而且沒有任何錯誤訊號**。
#:
#: **為什麼是 3**：跟 `MAX_STAGE_REJECTIONS`（退件上限）同一個數字——
#: 三次還弄不清楚，就不是「再試一次」會好的事，需要**人介入**
#: （人要自己用 `requirement confirm --interview-file` 補上訪談紀錄）。
#: 少於 3 次太嚴（一次沒涵蓋就停＝正常流程被擋住）；
#: 多於 3 次只是多燒幾輪 token、不會讓結果不同。
#:
#: **「被涵蓋過就歸零」**：需求一旦被 `covers` 涵蓋（訪談紀錄寫進去了），
#: 它就不再是待訪談的 → 計數歸零，不會被舊的失敗次數拖累。
GRILL_MAX_DISPATCHES = 3

#: **設計決策回報棒的重派上限**（規劃 §2.4a）。
#:
#: 為什麼要上限：這一關**硬擋拆單**（`_design_notes_covered`）→
#: 規劃者不交件 → 拆單永遠不派 → 而且沒有任何訊號浮到人面前。
#: 訪談棒已有完整防線（重派上限 3 次＋卡住進狀態），這一關比照辦理。
#:
#: **「被回報過就歸零」**：計數自上次被回報（`design_notes.close`）之後起算，
#: 回報了就歸零 → 不會被舊的失敗次數拖累。
DESIGN_NOTES_MAX_DISPATCHES = 3

#: 「設計決策回報」關卡在 GRILL ME 之後、拆單之前；**完成才派拆單**——
#: 順序是使用者指定的規則，不是順便。
#:
#: **「完成」的判斷綁在「當前這批未拆單的需求」上**，不是整個專案一次
#: （見 `_design_notes_covered`）。用整個專案一次的計數器會讓**既有專案**
#: 之後新增需求時卡死：這一關永遠不會再被派、拆單又被閘住。

#: 同一張單、同一棒，被「逾時收掉」幾次就**停止自動重派**（改標待人裁決）。
#:
#: 為什麼要有這個上限（2026-12-14 DEC-032）：歸屬鎖會把重派**送回原席位**，
#: 壞掉的 session（context locked）就會一直吃到自己派給自己的單子，
#: 單子原地打轉、既不前進也沒人知道 → 這裡用「同一張單自上次交件後被收掉 3 次」
#: 當安全閥：停自動重派、標待人裁決（人工出口）。
STALLED_REDISPATCH_LIMIT = 3

#: **角色完全沒動靜多久**（秒）→ 引擎收掉那一棒並重派。
#:
#: 這是「最後一個會讓單子靜靜卡住的洞」：其他重派路徑都假設角色會回應。
#: 計時基準是**角色最近一次交件**，不是某一棒的建立時間——
#: 同一個 session 排了多棒時，後面幾棒是「在排隊」而不是「失聯」。
#:
#: **必須大於 `WAKE_UP_SECONDS`**（2026-11-28 使用者裁決「session 閒置
#: 30 分鐘才提示下一步」）：兩者**共用同一個計時基準**（`_activity_baseline`），
#: 而且 `tick()` 裡**喚醒排在收掉之前**——門檻一樣的話，兩件事會在
#: **同一分鐘**發生：引擎一邊喊「現在輪到你了」，一邊把那棒收掉重派 →
#: 角色同時收到**催促＋全新派工**兩則訊息（更吵），
#: 而且「喚醒」的存在意義（在放棄之前先推一把）直接消失。
#: 這裡留 **30 分鐘的差距**：閒置 30 分鐘時先推一把，60 分鐘才真的放棄。
ROLE_STALL_SECONDS = 60 * 60

#: **模型端停滯多久才記一個健康事件**（秒）。
#:
#: 「等模型回應」**不算**「沒在動」——實測（2026-11-25批次處理）：
#: WORKER 被判了 15 次逾時，但每一分鐘它的 transcript 都有紀錄，
#: 最後一筆全是模型請求（`api-request`）；其中 4 次是模型端直接回錯
#: （`API Error: 422 … content safety screening`）。
#: 引擎把「等模型」當「失聯」→ 殺掉 task、重派，還把 4 張新派工
#: 一次插進它正跑的對話裡。
#:
#: 但模型端**真的卡死**（很久都不回）時也要讓人知道 → 記健康事件，
#: **但不收掉 task**（不是 agent 的錯，不該殺掉別人正在做的事）。
MODEL_STALL_SECONDS = 3 * 60 * 60

#: **查不到宿主紀錄時，門檻乘幾倍**——保守：寧可晚點催，也不要誤殺。
UNKNOWN_ACTIVITY_MULTIPLIER = 2

#: 一張單多久沒有任何提交就算「停滯」（分鐘）——巡檢用。
STUCK_MINUTES = 45

#: 待人處理停多久算「等人太久」（分鐘）——巡檢用。
AWAITING_TOO_LONG_MINUTES = 240

#: **單張工單的施工時間上限**（Lean 的小批量；2026-12-01）。
#:
#: spec 早就寫了這條（「單張工單的施工時間原則上不超過 30 分鐘」
#: ——**判斷依據，不是硬門檻**），但它一直沒有任何後果：
#: live 實測 W-010 的 build 棒跑了 100 分鐘 → 後面 4 張單全部排隊等它。
#: 這裡把它變成**可量測、可回報**的東西（`_oversized_work_problems`）。
WORK_SIZE_LIMIT_MINUTES = 30

#: **產能諮詢**（2026-12-04 DEC-025）：席位閒著、單子卡在前置依賴 →
#: 引擎派一棒給 PLANNER 去問人「要不要多開席位」。
#:
#: 人（透過 PLANNER）可以回覆的決定——**只認這四種**，
#: 其他一律拒（不要讓 session 塞自由文字進來自己解讀）。
CAPACITY_DECISIONS = {"add_seats", "keep_as_is", "open_parallel_work",
                       "relax_dependency"}

#: **同一個問題不要反覆問**：人回覆過之後多久內不再主動敲門（分鐘）。
#:
#: 為什麼要有冷卻：人被問一次還不動，引擎每 30 秒再問一次 → 變成騷擾，
#: 而且人會開始忽略引擎的訊息（比不問更糟）。
CAPACITY_COOLDOWN_MINUTES = 30

#: **沒人回覆的產能諮詢多久之後自己過期**（分鐘）。
#:
#: 為什麼要過期：諮詢棒是「敲門」，不會用 `fbflow_report_work` 交件
#: → 在逾時回收那條路徑上它必然看起來像「不回應」。
#: 而它也不能永遠 pending：**有一張 pending，引擎就不會再問第二次**
#: → 那個產能問題會被這張沒人管的諮詢**永久擋住**。
#:
#: 過期 ≠ 放棄：過期之後（冷卻期也過了）引擎才會再問一次。
CAPACITY_ADVISORY_EXPIRE_MINUTES = 120

#: 一張單自上次交件之後被「逾時收掉重派」幾次，就算「根本沒在試」（巡檢用）。
#:
#: 這個門檻不是隨便抓的數字：實測（2026-11-27）專案結案檢視被連續收掉重派
#: **18 次**，每一輪只寫一句「逾時重派」→ 人完全看不出來是
#: **交件的 MCP 工具被 deny 規則擋掉**。三次就足以判定「不是運氣不好」。
REDISPATCH_STALL_THRESHOLD = 3

#: 每一類單子「交件」要呼叫的 MCP 工具——**巡檢提醒用**。
#:
#: 為什麼要記在程式裡（而不是寫在提示詞裡）：交不出去時要能直接說出
#: **該呼叫哪個工具、task_id 是多少**。只說「請交件」等於把診斷推回給人。
#: 簽名照 `mcp_server.py` 的工具定義，兩邊不一致就會教錯人。
REPORT_TOOL_BY_KIND = {
    "work": "fbflow_report_work(task_id, work_id, expected_version, payload, message_id)",
    "issue": "fbflow_report_issue(task_id, issue_id, expected_version, payload, message_id)",
    "milestone": "fbflow_report_milestone(task_id, milestone_id, expected_version,"
                 " action, reason, session_uuid)",
    "project_review": "fbflow_report_project_review(task_id, expected_version, action,"
                      " reason, new_works, improvements, session_uuid)",
    "post_close": "fbflow_report_post_close(task_id, expected_version, answers, session_uuid)",
}

#: 巡檢訊息裡各類單子的中文名。
TARGET_LABEL_BY_KIND = {
    "work": "工單",
    "issue": "ISSUE",
    "milestone": "里程碑檢視",
    "project_review": "專案結案檢視",
    "post_close": "結案後復盤",
}


def target_kind_of(row: Any) -> Tuple[str, str]:
    """一列 task 屬於**哪一類單、哪一張單**。

    一張單可以走很多棒（design／verify／…），但它永遠是「工單」或「ISSUE」；
    里程碑檢視、專案結案檢視、結案後復盤則是**專案層級**的單。
    巡檢要知道「該呼叫哪個回報工具」，就得先把這張單歸類。
    """
    for kind, column in (("work", "work_id"), ("issue", "issue_id"),
                         ("milestone", "milestone_id"),
                         ("project_review", "project_review_id"),
                         ("post_close", "post_close_id")):
        value = row[column]
        if value:
            return kind, value
    return "", ""

#: session **閒置多久才提示下一步**（秒）——「提示下一步」＝**喚醒**。
#:
#: 喚醒的訊息會告訴角色「現在輪到誰做、這張單、這一棒是什麼」，
#: 所以它是在 session 已經沒有任何動作之後，引擎再推一把。
#:
#: **2026-11-28 使用者裁決**：由 10 分鐘延長到 **30 分鐘**
#: ——閒置中的 session 不要被太早吵到。
#:
#: ⚠️ **必須小於 `ROLE_STALL_SECONDS`**（逾時收掉重派）：兩個機制共用同一個
#: 計時基準，門檻一樣會在同一分鐘一起發生 → 變成「催促＋收掉」同時上。
#: 現在是 30 分鐘推一把、60 分鐘才放棄。
WAKE_UP_SECONDS = 30 * 60

#: 同一棒最多喚醒幾次（避免一直叫）。
MAX_WAKE_UPS = 3

# ---------------------------------------------------------------- 全域喚醒
#
#: **全域喚醒**：所有席位都沒在動、而單子還沒結案 → 送 `/FBF_ENGINE_MCP`
#: 給**每一個**席位，讓它們自己回來讀正本、認領席位、重新開工
#: （使用者要求 2026-12-15）。
#:
#: **它補的是哪個洞**：單棒喚醒（`_wake_up_idle_roles`）只在「**有一棒開著**」
#: 時才會推一把。如果所有棒都交完了、單子卻卡在某個狀態（例如等 owner 派工），
#: 就**沒有任何一棒存在** → 單棒喚醒機制完全看不到這個洞 → 整個系統靜靜停住。
#:
#: **門檻故意保守**：全域喚醒會同時打擾所有席位，代價比其他喚醒大，
#: 所以門檻比單棒喚醒更嚴（也更難洗版）。
GLOBAL_WAKE_IDLE_SECONDS = 10 * 60

#: 兩次全域喚醒之間至少隔多久（秒）——**洗版防線**。
GLOBAL_WAKE_REPEAT_SECONDS = 30 * 60

#: 全域喚醒最多做幾輪（防洗版的最後一道牆）。
#: 用完之後引擎**不再送**，而是在巡檢裡回報「全域喚醒已用完，等人處理」。
GLOBAL_WAKE_MAX_ROUNDS = 3

#: **全域喚醒送出去的指令**（斜線指令本身）。
#:
#: 指令名只有一份（`opencode_command.COMMAND_NAME`）→ 指令檔改名時這裡跟著對。
#: 送的是**指令本身、沒有說明文字**：斜線指令必須是「訊息開頭、單獨一行」
#: 才會被宿主當指令執行（多一行說明，指令就失效了）。
GLOBAL_WAKE_COMMAND = "/" + opencode_command.COMMAND_NAME

#: 兩次喚醒之間至少隔多久（秒）。
#:
#: ⚠️ **這是「已經開始催之後」的間隔**，不是「閒置多久才開始催」
#: （那是 `WAKE_UP_SECONDS`）。所以現在的節奏是：
#: 閒置 30 分鐘 → 第 1 次；之後每 10 分鐘再推一次，最多 3 次；
#: 60 分鐘時引擎放棄那一棒、收掉重派。
WAKE_UP_REPEAT_SECONDS = 10 * 60

#: **閒置落定期**（秒）：session 多久沒有任何活動，才算「真的閒下來了」。
#:
#: 為什麼要有這一道：使用者提醒——「MCP 一派單，session 就去 compact」
#: 是壞的。剛交完件、剛被派過單的 session **此刻沒有開著的 task**，
#: 但它一點都不閒——它正要接下一棒、或正在等回執。
#: 落定期讓提醒只落在**真的閒置一陣子**的 session 上。
COMPACT_IDLE_SECONDS = 10 * 60

#: 回執核對到期（`UNVERIFIED_DEADLINE_SECONDS`）之後，**換新 task 重試**的次數上限。
#: 超過 → 工單標 `awaiting_human`（reason=`receipt_timeout`），留可見的人工出口。
#: 不做上限就會無限「過期 → 重試 → 過期」，流程原地打轉且沒有人知道。
MAX_RECEIPT_EXPIRIES = 3

#: SUBAGENT context 核對到期後，換新 task 重試的次數上限。
#: 超過 → 工單標 `awaiting_human`（reason=`context_timeout`）。
#: 這一組是**獨立的**：回執到期與 context 到期是兩件事，各算各的。
MAX_CONTEXT_EXPIRIES = 3

#: ISSUE 未結案的退回上限（spec 第 4(b) 步：「**連續兩次** ISSUE 單未能結案，
#: 流程停下來等人類裁決」）。
MAX_ISSUE_RETURNS = 2

#: **舊正本裡那兩列的固定 ID**（2026-11-28 起不再拿來控管生命週期）。
#:
#: 以前「這個專案是誰」是**寫死的** `PRJ-001` ＋ `settings.closed_at`，
#: 專案代碼只是拿來顯示的 → 復盤產出**跨輪累積、從不清空**，
#: 復盤的**輸入**（退件紀錄）也不分輪 → PLANNER 每一輪都在重講上一輪的
#: 故事，還漏掉這一輪真正該反思的退件。
#:
#: 現在**專案代碼才是生命週期的錨點**：
#: - 結案審的 ID ＝當前專案代碼（`project.review_id(conn)`）
#: - 結案後詢問的 ID ＝同代碼的 `PCR-` 版本（`project.post_close_id(conn)`）
#:
#: 這兩個常數**只留給舊資料遷移**（見 `project.ensure_rows`）：
#: 升級前的正本裡那一列 `PRJ-001` 要**補登**到第一代專案代碼上，
#: 否則那個專案會看起來「從來沒結案過」。
LEGACY_PROJECT_REVIEW_ID = project.LEGACY_REVIEW_ID
LEGACY_POST_CLOSE_REVIEW_ID = project.LEGACY_POST_CLOSE_ID

#: 派工提示詞裡帶多少筆退件紀錄給 PLANNER 復盤（太多就看不清重點）。
MAX_REJECTION_SUMMARY = 30


#: 協調器版本。**會寫進租約的 owner**——
#: 這樣「現在跑的是不是新版」可以直接從正本看出來，不用猜
#: （實務上踩過：舊行程活著，新程式碼改了也沒人重載 → 整包卡住）。
#:
#: 格式：**只能用數字與底線**（不含 `-`）——owner 是用 `-` 分段解析的。
#:
#: **改了引擎就要換版本號**：新版靠它判斷「持有者是不是舊版」並強制接手 ✓
#: （同版本不會搶 → 舊行程會一直霸著租約，新程式碼永遠載入不了 ✓）。
ENGINE_VERSION = "20261224a"


def role_of_stage(kind: str, stage: str) -> str:
    """這一棒是**哪個角色**的活（回歸屬鎖用）。"""
    if kind == "work":
        return (workflow.WORK_STATES.get(stage) or {}).get("role") or ""
    return (workflow.ISSUE_STATES.get(stage) or {}).get("role") or ""


def owner_session_for(conn: sqlite3.Connection, kind: str, target_id: str,
                       stage: str, role: str = "") -> str:
    """**這張單在「這個角色」上一次的承接席位**（跨棒也算）。

    「這個角色」＝**這一棒的角色**。例：`rework_build` 的角色是 WORKER →
    找這張單**上一次由 WORKER 做的棒**（通常是 `build`）→ 那個席位就是主人。

    ## 為什麼跨棒也算（2026-12-16 live 實測）

    舊規則只認「**同一棒**」（build 重派回 build 的主人）。
    結果：W-039 的 build 棒在 W1 手上**還在跑背景工作**時，
    `rework_build` 因為「沒有同棒前例」→ **沒有主人** → 被派給 W2
    → **同一張單同時兩個 WORKER 在做**，而且 W2 手上沒有 build 的任何前因後果。

    改成「同一角色跨棒」之後：`rework_build` 的主人是 W1
    → W1 忙 → **這張單等它**，不派給別人 ✓；
    W1 不在了（關掉／被釋放）→ 鎖失效，改派別人 ✓。

    ⚠️ **跨角色不跨**：驗收棒（THINKER）跟施工棒（WORKER）是不同角色 → 各自有主人。

    **模組層級的函式**：辦公室頁面（`office.py`）要顯示「這張單在等誰」，
    必須跟引擎用**同一套**判準——畫面不能說謊。
    """
    if not role:
        role = role_of_stage(kind, stage)
    column = "work_id" if kind == "work" else "issue_id"
    if role:
        row = conn.execute(
            "SELECT assigned_session FROM tasks WHERE %s = ? AND assigned_role = ?"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            " ORDER BY created_at DESC, id DESC LIMIT 1" % column,
            (target_id, role)).fetchone()
        if row is not None and (row["assigned_session"] or ""):
            return row["assigned_session"]
    # **沒有同角色的前棒** → 退回「同一棒」的舊規則。
    row = conn.execute(
        store.SQL_TASK_LAST_ASSIGNED_BY_COLUMN % column,
        (target_id, stage)).fetchone()
    return (row["assigned_session"] or "") if row else ""


# ---------------------------------------------------------------- 10.5 形式驗證

#: **重跑指令的白名單**（10.5b 寫死；逐字比對，不在白名單不准跑）。
VERIFICATION_RUN_COMMANDS = workflow.VERIFICATION_RUN_COMMANDS

#: **能失敗示範的四欄**（10.5b 寫死；缺任何一欄＝沒有示範）。
VERIFICATION_DEMO_FIELDS = workflow.VERIFICATION_DEMO_FIELDS

#: **重跑的逾時秒數**（10.5c 寫死：120 秒）。
VERIFICATION_RUN_TIMEOUT = 120


def _function_source_hash(source: str, function_name: str) -> str:
    """**某個函式的原始碼片段的雜湊**（空字串＝找不到或解析失敗）。

    **雜湊算法寫死**（10.5c）：用 `ast` 找出函式的定義節點，
    取該函式的原始碼片段，統一換行符號後算 SHA-256 十六進位字串。

    **取「整行」而不是 `ast.get_source_segment`**：那個 API 只算到**最後一個
    token** 的結尾——行尾的註解不是 token，會被整段截掉，
    「只在最後一行加註解」這種改動就偵測不到（錨點會有盲點）。
    """
    if not source:
        return ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ""
    lines = source.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == function_name:
            start = node.lineno
            for decorator in node.decorator_list:
                start = min(start, decorator.lineno)
            end = node.end_lineno or start
            text = "\n".join(lines[start - 1:end])
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            return hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ""


def verification_covered_hashes(project_root: str,
                                covered_files: Any) -> Dict[str, str]:
    """**涵蓋範圍裡每個函式的原始碼雜湊**（鍵是「路徑:函式名」）。

    **不准用整個檔案的雜湊**（`engine.py` 八千多行，改任何地方都讓檢查過期，
    錨點就失去意義）；**也不准用修改時間**（不可靠）。

    函式不存在、檔案不存在、解析失敗 → **該鍵的值填空字串**。
    """
    hashes: Dict[str, str] = {}
    if isinstance(covered_files, str):
        try:
            covered_files = json.loads(covered_files or "[]")
        except ValueError:
            covered_files = []
    if not isinstance(covered_files, list):
        return hashes
    for item in covered_files:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if not path:
            continue
        source = ""
        if project_root:
            try:
                with open(os.path.join(project_root, path),
                          "r", encoding="utf-8") as handle:
                    source = handle.read()
            except OSError:
                source = ""
        functions = item.get("functions") or []
        if not isinstance(functions, list):
            continue
        for name in functions:
            hashes["%s:%s" % (path, name)] = _function_source_hash(source, str(name))
    return hashes


def refresh_verification_staleness(conn: sqlite3.Connection,
                                   project_root: str) -> List[int]:
    """**偵測過期**：涵蓋的函式原始碼變了 → 這一列改成 `stale`。

    **只偵測 `status='active'` 的列**——`retired` 的不偵測、不復活；
    `stale` 的本來就過期，不用再算。

    呼叫時機（10.5c 寫死三處）：每趟 `tick` 開頭（派工之前）、
    任何引用檢查的交件驗證之前。**看板組裝之前不跑**
    （看板只讀狀態，不要在看板裡算雜湊）。
    """
    changed: List[int] = []
    rows = conn.execute(
        "SELECT id, covered_files, covered_hashes FROM verification_checks"
        " WHERE status = 'active' ORDER BY id").fetchall()
    for row in rows:
        try:
            covered = json.loads(row["covered_files"] or "[]")
            stored = json.loads(row["covered_hashes"] or "{}")
        except ValueError:
            covered, stored = [], {}
        if not isinstance(stored, dict):
            stored = {}
        current = verification_covered_hashes(project_root, covered)
        differing = [key for key, value in current.items()
                     if not value or stored.get(key) != value]
        # **存的鍵比現在多**（涵蓋範圍被改小）→ 也是不同。
        extra = [key for key in stored if key not in current]
        if not differing and not extra:
            continue
        conn.execute("UPDATE verification_checks SET status = 'stale' WHERE id = ?",
                     (row["id"],))
        store.journal(conn, "verification.stale", str(row["id"]), actor="engine",
                      detail={"check_id": int(row["id"]),
                              "changed_functions": sorted(differing + extra)})
        changed.append(int(row["id"]))
    return changed


def _verification_script_path(project_root: str, argv: List[str]) -> str:
    """**檢查程式放哪**（相對路徑先看專案裡有沒有，沒有就看引擎附的那一份）。

    指令形狀寫死是相對路徑（`tools/verify_work_state_machine.py`），
    但被檢查的專案未必是引擎自己的專案 → 專案裡沒有就用引擎帶的那份
    （**檢查的是引擎的程式碼**，本來就該用引擎那份）。
    """
    engine_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for token in argv:
        if not token.endswith(".py"):
            continue
        candidate = os.path.join(project_root, token)
        if os.path.isfile(candidate):
            return candidate
        fallback = os.path.join(engine_root, token)
        if os.path.isfile(fallback):
            return fallback
        return candidate
    return ""


def _current_commit(project_root: str) -> str:
    """**目前的版本庫提交編號**（跑不了就留空——這欄只是給人看的錨點）。"""
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project_root,
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip()


def _set_check_result(conn: sqlite3.Connection, check_id: int, result: str,
                      status: str) -> None:
    """**把重跑結果落表**（只動結果欄，不動性質文字與涵蓋範圍）。"""
    conn.execute(
        "UPDATE verification_checks SET last_result = ?, status = ?,"
        " last_run_at = ? WHERE id = ?",
        (result, status, store.now(), check_id))


def run_verification_check(conn: sqlite3.Connection, project_root: str,
                           check_id: int) -> Dict[str, Any]:
    """**重跑一條檢查並落表**（10.5c）。

    **先逐字比對 `run_command` 是否在白名單內**，不在就拒絕執行。
    **不准用 shell 拼指令**——拆成參數陣列直接執行，
    工作目錄是專案根目錄，逾時 120 秒。

    **依序跑兩次**：先正常模式，再 `--can-fail-demo` 模式。

    **落表規則（寫死）**：
    - 正常模式結束碼為零 **且** 示範模式結束碼非零 **且** 印出反例
      → `status='active'`、`last_result='pass'`、更新雜湊、寫提交編號、
      記下示範四欄。
    - 正常模式非零 → `last_result='fail'`、`status='stale'`。
    - 執行本身出錯（逾時、指令不存在）→ `last_result='error'`、`status='stale'`。

    **重跑不准順手改 `property_text` 或 `covered_files`。**
    """
    row = conn.execute("SELECT * FROM verification_checks WHERE id = ?",
                       (check_id,)).fetchone()
    if row is None:
        return {"ok": False, "code": "verification.not_found",
                "message": "沒有這一條驗證檢查：%s" % check_id}
    if row["status"] == "retired":
        return {"ok": False, "code": "verification.retired",
                "message": "這一條檢查已退場，不准再跑（要恢復就種一列新的）。"}
    command = (row["run_command"] or "").strip()
    if command not in VERIFICATION_RUN_COMMANDS:
        return {"ok": False, "code": "verification.command_not_allowed",
                "message": "重跑指令不在白名單內，不准執行：%s" % command}

    argv = command.split()
    demo_command = command.replace("--check", "--can-fail-demo", 1)
    demo_argv = demo_command.split()
    script = _verification_script_path(project_root, argv)
    demo_script = _verification_script_path(project_root, demo_argv)
    normal_argv = [argv[0], script] + argv[2:] if script else argv
    demo_argv = [demo_argv[0], demo_script] + demo_argv[2:] if demo_script else demo_argv

    try:
        normal = subprocess.run(normal_argv, cwd=project_root, capture_output=True,
                                 text=True, timeout=VERIFICATION_RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        _set_check_result(conn, check_id, "error", "stale")
        return {"ok": False, "code": "verification.timeout",
                "message": "重跑逾時（%d 秒）。" % VERIFICATION_RUN_TIMEOUT}
    except (OSError, ValueError) as exc:
        _set_check_result(conn, check_id, "error", "stale")
        return {"ok": False, "code": "verification.exec_failed",
                "message": "重跑失敗：%s" % exc}

    try:
        demo = subprocess.run(demo_argv, cwd=project_root, capture_output=True,
                              text=True, timeout=VERIFICATION_RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        _set_check_result(conn, check_id, "error", "stale")
        return {"ok": False, "code": "verification.timeout",
                "message": "能失敗示範逾時（%d 秒）。" % VERIFICATION_RUN_TIMEOUT}
    except (OSError, ValueError) as exc:
        _set_check_result(conn, check_id, "error", "stale")
        return {"ok": False, "code": "verification.exec_failed",
                "message": "能失敗示範執行失敗：%s" % exc}

    demo_output = demo.stdout or ""
    counterexamples = [line for line in demo_output.splitlines()
                       if line.startswith("COUNTEREXAMPLE:")]
    variant = ""
    for line in demo_output.splitlines():
        if line.startswith("VARIANT: "):
            variant = line[len("VARIANT: "):].strip()
            break

    if normal.returncode == 0 and demo.returncode != 0 and counterexamples:
        covered = json.loads(row["covered_files"] or "[]")
        hashes = verification_covered_hashes(project_root, covered)
        demo_payload = {
            "variant": variant or "（檢查程式沒說明故意弄壞了什麼）",
            "counterexample": "\n".join(counterexamples),
            "command": demo_command,
            "observed_exit": int(demo.returncode),
        }
        conn.execute(
            "UPDATE verification_checks SET status = 'active', last_result = 'pass',"
            " covered_hashes = ?, synced_commit = ?, can_fail_demo = ?,"
            " last_run_at = ? WHERE id = ?",
            (json.dumps(hashes, ensure_ascii=False),
             _current_commit(project_root),
             json.dumps(demo_payload, ensure_ascii=False),
             store.now(), check_id))
        store.journal(conn, "verification.rerun", str(check_id), actor="engine",
                      detail={"check_id": int(check_id), "result": "pass"})
        return {"ok": True, "check_id": int(check_id), "result": "pass",
                "status": "active", "can_fail_demo": demo_payload,
                "output": (normal.stdout or "")[-2000:]}

    if normal.returncode != 0:
        _set_check_result(conn, check_id, "fail", "stale")
        store.journal(conn, "verification.rerun", str(check_id), actor="engine",
                      detail={"check_id": int(check_id), "result": "fail",
                              "exit": int(normal.returncode)})
        return {"ok": False, "code": "verification.failed",
                "message": "檢查沒通過（結束碼 %d）。" % normal.returncode,
                "output": ((normal.stdout or "") + (normal.stderr or ""))[-2000:]}

    # **正常模式過了，但示範沒抓到反例** → 這條檢查還沒證明抓得到壞程式，
    # 不能算通過（同步只能由「重跑通過」產生）。
    _set_check_result(conn, check_id, "fail", "stale")
    store.journal(conn, "verification.rerun", str(check_id), actor="engine",
                  detail={"check_id": int(check_id), "result": "fail",
                          "reason": "can-fail-demo-did-not-catch"})
    return {"ok": False, "code": "verification.demo_not_caught",
            "message": "正常模式通過，但能失敗示範沒抓到反例 → 這條檢查還沒證明"
                       "抓得到壞掉的程式，不能算通過。",
            "output": demo_output[-2000:]}


def ensure_verification_checks(conn: sqlite3.Connection,
                               project_root: str) -> List[int]:
    """**第一次在這個專案裡種下三條檢查**（10.5b）。

    **只在同時含 `fbf_engine/workflow.py` 與 `fbf_engine/engine.py` 的專案裡種**——
    不要在別人的專案裡塞引擎自己的檢查。

    **已存在同 `property_text` 的列不重複種。**
    **種下時 `status='stale'`、`covered_hashes` 算好填入、`last_result` 留空**
    ——種下不等於通過，跑過才算。
    """
    if not project_root:
        return []
    for path in workflow.VERIFICATION_COVERED_FILES:
        if not os.path.isfile(os.path.join(project_root, path)):
            return []
    covered = [{"path": path,
                "functions": list(workflow.VERIFICATION_WHITELIST[path])}
               for path in workflow.VERIFICATION_COVERED_FILES]
    hashes = verification_covered_hashes(project_root, covered)
    created: List[int] = []
    for property_text, name in workflow.VERIFICATION_SEED_PROPERTIES:
        row = conn.execute(
            "SELECT id FROM verification_checks WHERE property_text = ?",
            (property_text,)).fetchone()
        if row is not None:
            continue
        command = "python3 tools/verify_work_state_machine.py --check %s" % name
        conn.execute(
            "INSERT INTO verification_checks(property_text, covered_files,"
            " covered_hashes, scope_limit, run_command, synced_commit,"
            " can_fail_demo, status, last_run_at, last_result, created_at)"
            " VALUES (?,?,?,?,?,NULL,NULL,'stale',NULL,NULL,?)",
            (property_text,
             json.dumps(covered, ensure_ascii=False),
             json.dumps(hashes, ensure_ascii=False),
             workflow.VERIFICATION_SCOPE_LIMIT,
             command, store.now()))
        created.append(int(conn.execute("SELECT last_insert_rowid()").fetchone()[0]))
    return created


# ---------------------------------------------------------------- 只追加決策紀錄（10.6）

def _log_rows_mention(rows: List[Dict[str, Any]], work_id: str = "",
                      keyword: str = "") -> bool:
    """**這一項在紀錄裡提過了嗎**（近似判定：工單編號 ＋ 決定關鍵字）。

    規格 10.6c：`logged` 是**近似判定**——清單上要註明「已記判定為近似，逐項確認」。
    """
    for row in rows:
        if work_id and str(row.get("work_id") or "") == work_id:
            return True
        text = "%s %s" % (row.get("decision") or "", row.get("reason") or "")
        if work_id and work_id in text:
            return True
        if keyword and keyword in text:
            return True
    return False


def build_log_reconciliation(conn: sqlite3.Connection,
                             project_code: str) -> List[Dict[str, Any]]:
    """**結案對帳清單**（2026-12-31 完整規劃 10.6c）。

    逐項編號 `K1`、`K2`……**順序固定**（五類）：
    1. 本輪每張被取代或取消的工單。
    2. 本輪每次裁決退回重工。
    3. 本輪每筆門檻修訂核准。
    4. 本輪退件缺口前五名（附缺口代碼與次數）。
    5. 本輪選案不是最佳案的工單。

    每項是 `{key, title, detail, logged}`；`logged` 是布林（**近似判定**）。
    **查不到的不要編。**
    """
    # **分輪切法照規格 6.1**：`project_code` 等於本輪代碼的列算本輪；
    # 沒輪次欄位的表（handoffs／threshold_approvals）用時間區間切
    # （本輪 `project_codes.created_at` 起算）。
    row = conn.execute("SELECT created_at FROM project_codes WHERE code = ?",
                       (project_code,)).fetchone()
    since = (row["created_at"] if row is not None else "") or ""
    if not since:
        marker = workflow.current_execution_marker(conn)
        since = marker.split("@", 1)[1] if "@" in marker else ""
    rows = workflow.execution_log_rows(conn, project_code)
    items: List[Dict[str, Any]] = []

    def add(title: str, detail: str, keyword: str = "", work_id: str = "") -> None:
        items.append({
            "key": "K%d" % (len(items) + 1),
            "title": title,
            "detail": detail,
            "logged": _log_rows_mention(rows, work_id, keyword),
        })

    # ① 本輪每張被取代或取消的工單
    for row in conn.execute(
            "SELECT id, title, superseded_by, supersede_reason, updated_at FROM works"
            " WHERE (project_code = ? OR updated_at >= ?)"
            " AND COALESCE(superseded_by,'') <> ''"
            " ORDER BY id", (project_code, since)).fetchall():
        replaced = str(row["superseded_by"] or "")
        cancelled = replaced.strip() in ("", "[]")
        add("工單 %s %s" % (row["id"], "被取消" if cancelled else "被取代"),
            "取代者：%s；理由：%s；時間：%s"
            % ("（無＝取消）" if cancelled else replaced,
               row["supersede_reason"] or "未寫", row["updated_at"] or ""),
            keyword="取代", work_id=row["id"])

    # ② 本輪每次裁決退回重工（查 handoffs 與工單重工計數）
    rework_ids: List[str] = []
    for row in conn.execute(
            "SELECT work_id, from_state, to_state, created_at FROM handoffs"
            " WHERE created_at >= ? AND to_state IN (?,?,?) ORDER BY id",
            (since, workflow.REWORK_DESIGN, workflow.REWORK_ACCEPTANCE_DESIGN,
             workflow.REWORK_BUILD)).fetchall():
        rework_ids.append(str(row["work_id"]))
        add("工單 %s 裁決退回重工" % row["work_id"],
            "從 %s 退到 %s；時間：%s"
            % (row["from_state"] or "-", row["to_state"] or "-",
               row["created_at"] or ""),
            keyword="重工", work_id=str(row["work_id"]))
    for row in conn.execute(
            "SELECT id, title, rework_count, updated_at FROM works"
            " WHERE (project_code = ? OR updated_at >= ?) AND rework_count > 0"
            " ORDER BY id", (project_code, since)).fetchall():
        if str(row["id"]) in rework_ids:
            continue
        add("工單 %s 裁決退回重工" % row["id"],
            "重工計數 %d；時間：%s" % (int(row["rework_count"] or 0),
                                      row["updated_at"] or ""),
            keyword="重工", work_id=str(row["id"]))

    # ③ 本輪每筆門檻修訂核准
    for row in conn.execute(
            "SELECT id, work_id, check_id, reason, approved_by, created_at"
            " FROM threshold_approvals WHERE created_at >= ?"
            " ORDER BY created_at, id", (since,)).fetchall():
        add("門檻修訂核准 %s" % row["id"],
            "工單 %s；check %s；核准人：%s；理由：%s；時間：%s"
            % (row["work_id"], row["check_id"], row["approved_by"] or "-",
               row["reason"] or "-", row["created_at"] or ""),
            keyword=str(row["check_id"]), work_id=str(row["work_id"]))

    # ④ 本輪退件缺口前五名（附缺口代碼與次數）
    counts: Dict[str, int] = {}
    for row in conn.execute(
            "SELECT gaps FROM rejection_log"
            " WHERE project_code = ? OR ((project_code IS NULL OR project_code = '')"
            " AND created_at >= ?) ORDER BY id", (project_code, since)).fetchall():
        try:
            gaps = json.loads(row["gaps"] or "[]")
        except (TypeError, ValueError):
            gaps = []
        for code in gaps if isinstance(gaps, list) else []:
            key = str(code)
            counts[key] = counts.get(key, 0) + 1
    for code, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]:
        add("退件缺口 %s" % code, "本輪退件 %d 次" % count, keyword=code)

    # ⑤ 本輪選案不是最佳案的工單
    for row in conn.execute(
            "SELECT id, title, selection, updated_at FROM works"
            " WHERE (project_code = ? OR updated_at >= ?)"
            " AND COALESCE(selection,'') <> '' ORDER BY id",
            (project_code, since)).fetchall():
        try:
            selection = json.loads(row["selection"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(selection, dict):
            continue
        chosen = str(selection.get("solution_id") or "")
        if not chosen:
            continue
        solutions = workflow.current_solutions(conn, str(row["id"]))
        index = workflow.solution_selectors(solutions).get(chosen)
        if index is None:
            continue
        priority = str(solutions[index].get("priority") or "")
        if priority == "best":
            continue
        best = [s for s in solutions if str(s.get("priority") or "") == "best"]
        add("工單 %s 選案不是最佳案" % row["id"],
            "選了 %s（優先序：%s）；最佳案：%s；理由：%s；時間：%s"
            % (chosen, priority or "未標",
               (best[0].get("id") if best else "（沒有 best 案）"),
               str(selection.get("reason") or "未寫"), row["updated_at"] or ""),
            keyword="選案", work_id=str(row["id"]))

    return items


class Coordinator:
    """常駐協調器。持有正本連線與租約。"""

    def __init__(self, project_root: str, owner: str = "",
                 endpoint: str = "", binary: str = "opencode",
                 verifier: Optional[Any] = None):
        self.root = os.path.abspath(os.path.expanduser(project_root))
        self.owner = owner or ("fbf-%d-%s-%s" % (os.getpid(), uuid.uuid4().hex[:8],
                                                  ENGINE_VERSION))
        self.binary = binary
        #: 回執核對器。**預設走真實平台**；測試才注入替身。
        #: 注入替身不影響正式路徑，但**不得**用它宣稱真實平台已驗收。
        self.verifier = verifier
        #: **每個執行緒一條連線**（見 `conn` 屬性）。
        self._local = threading.local()
        self._conns: List[sqlite3.Connection] = []
        self._conn_lock = threading.Lock()
        self._closed = False
        store.init_db(self.conn)
        self.generation = 0
        #: 明確指定的 endpoint（CLI 傳入的）優先於設定值。
        self._endpoint = endpoint or ""
        #: **背景續約**（見 `_start_lease_renewer`）——tick 可能比 TTL 還久。
        self._renew_thread: Optional[threading.Thread] = None
        self._renew_stop = threading.Event()
        self.lease_renew_interval = max(1.0, store.LEASE_TTL_SECONDS / 3.0)

    @property
    def endpoint(self) -> str:
        """OpenCode server 位址。

        **每輪重讀設定**——人在專案裡補上 endpoint 之後，
        正在跑的 MCP 伺服器**不必重啟**就會用新的。
        （之前是啟動時讀一次，改了設定要重啟整個 OpenCode 才知道。）
        """
        if self._endpoint:
            return self._endpoint
        return store.get_setting(self.conn, "opencode_endpoint", "")

    @endpoint.setter
    def endpoint(self, value: str) -> None:
        self._endpoint = value or ""

    @property
    def conn(self) -> sqlite3.Connection:
        """**這個執行緒自己的**連線。

        **背景 tick 執行緒與 MCP 請求執行緒不能共用同一條 sqlite3 連線。**
        CPython 用 `SQLITE_OPEN_NOMUTEX` 開連線——底層不再替這條連線序列化，
        兩個執行緒同時用它是**未定義行為**：實測在 macOS 上是 SIGSEGV（沒有
        Python traceback），輕一點的變形是「file is not a database」（正本被寫壞）。

        每個執行緒各開一條連線指向**同一個檔案**：跨連線的並行交給 SQLite
        自己的檔案鎖（WAL ＋ `busy_timeout`）✓；邏輯層的保護照舊是版本號與租約。
        """
        if self._closed:
            raise RuntimeError("協調器已關閉")
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = store.connect(self.root)
            with self._conn_lock:
                self._conns.append(conn)
            self._local.conn = conn
        return conn

    # ------------------------------------------------------------ 租約

    def acquire(self) -> bool:
        """取得租約。拿不到就回 False（不要靜默搶）。

        **例外：持有者跑的是舊版引擎 → 強制接手。**
        否則舊行程會一直霸著租約，新版的修正永遠載入不了
        （實測：改了程式碼、舊行程還活著 → 整包卡住）。
        世代 +1 會讓舊行程的續約立刻失敗 → 舊行程自動收手 ✓。

        **「持有者是舊版」要在正常取得之前就先看**：正常取得的路徑
        （租約到期 → 誰先來誰拿到）會讓**舊行程在空窗期搶走租約** →
        這個專案又被舊版程式碼驅動（實測：23:01 舊版 MCP server 搶走，
        23:02 才被新版搶回來——中間那一分鐘跑的是舊邏輯）。
        """
        with store.tx(self.conn):
            generation = None
            previous = self._current_holder()
            if previous and self._holder_is_older():
                generation = store.acquire_lease(self.conn, self.owner, force=True)
                if generation is not None:
                    store.journal(self.conn, "coordinator.takeover", actor=self.owner,
                                  detail={"previous": previous,
                                          "generation": generation})
            if generation is None:
                generation = store.acquire_lease(self.conn, self.owner)
            if generation is None:
                self.generation = 0
                return False
            self.generation = generation
            store.journal(self.conn, "coordinator.acquire", actor=self.owner,
                          detail={"generation": generation})
            self._start_lease_renewer()
            return True

    # ------------------------------------------------------------ 背景續約

    def _start_lease_renewer(self) -> None:
        """**背景續約**——tick 可能比租約 TTL 還久。

        live 實測（2026-11-23 23:00~23:05）：派工要等宿主 CLI 提交（最多 30 秒）、
        回執核對與 delivery_state 也會等 → **一趟 tick 可能超過 30 秒的 TTL**。
        續約只在 tick 之間做 → 租約在 tick 中途過期 → 另一個行程（常常是
        **舊版**的 MCP server）搶走租約 → 同一個專案被兩個版本同時驅動，
        新版的修正被舊版蓋掉（實測：新版修正只在持有租約的那幾十秒有效）。

        **持有者活著就應該續約**——這正是租約的意思。續約失敗（別人接手）
        就安靜放棄，主迴圈下一輪會重新搶。
        """
        if self._renew_thread is not None:
            return
        self._renew_stop.clear()
        self._renew_thread = threading.Thread(target=self._renew_loop,
                                              name="fbf-lease-renew", daemon=True)
        self._renew_thread.start()

    def _renew_loop(self) -> None:
        while not self._closed and not self._renew_stop.is_set():
            try:
                if self.generation:
                    with store.tx(self.conn):
                        store.renew_lease(self.conn, self.owner, self.generation)
            except sqlite3.Error:
                pass
            except store.StoreUnavailable:
                # **正本讀不到**（磁碟未掛載／被移除）→ 沒有租約可續。
                # 續約續不了就等於放掉（TTL 到期自然過期，別人接手）→ 停止續約，
                # 不要讓這個背景執行緒帶著例外死掉（那會在測試裡變成警告雜訊）。
                self._renew_stop.set()
                self.generation = 0
            self._renew_stop.wait(self.lease_renew_interval)

    def _stop_lease_renewer(self) -> None:
        self._renew_stop.set()
        thread = self._renew_thread
        self._renew_thread = None
        if thread is not None:
            thread.join(timeout=2)

    def _current_holder(self) -> str:
        lease = store.read_lease(self.conn)
        return lease["owner"] if lease else ""

    def _holder_is_older(self) -> bool:
        """現在的租約持有者是不是跑著**比較舊**的引擎版本？

        **沒有版本字樣 → 算舊的**（那是加版本標記之前的行程 ✓）。
        """
        holder = self._current_holder()
        if not holder:
            return False
        parts = holder.rsplit("-", 1)
        if len(parts) != 2:
            return True           # 沒有版本 → 版本標記之前 → 讓它退位
        try:
            return parts[1] < ENGINE_VERSION
        except TypeError:
            return False

    def renew(self) -> bool:
        if not self.generation:
            return False
        with store.tx(self.conn):
            return store.renew_lease(self.conn, self.owner, self.generation)

    def _lease_ok(self) -> bool:
        return store.lease_valid(self.conn, self.owner, self.generation)

    def close(self) -> None:
        """關掉**所有**執行緒的連線（每個執行緒一條）。"""
        self._stop_lease_renewer()
        with self._conn_lock:
            conns = list(self._conns)
            self._conns = []
            self._closed = True
        for index, conn in enumerate(conns):
            if index == 0:
                try:
                    with store.tx(conn):
                        store.release_lease(conn, self.owner, self.generation)
                except sqlite3.Error:
                    pass
                except store.StoreUnavailable:
                    # **正本讀不到**（磁碟未掛載）→ 放掉租約做不到。
                    # 不用怕：租約有 TTL（30 秒），時間到自然過期，別人接手。
                    pass
            try:
                conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------ 查詢

    def work(self, work_id: str) -> Optional[Dict[str, Any]]:
        return workflow.load_work(self.conn, work_id)

    def issue(self, issue_id: str) -> Optional[Dict[str, Any]]:
        return workflow.load_issue(self.conn, issue_id)

    def release_role(self, role: str, short_name: str, reason: str = "",
                     actor: str = "human") -> Dict[str, Any]:
        """**釋放席位**，讓另一個 session 可以接管。

        為什麼需要這條路：席位的綁定本來**沒有生命週期**——
        session 意外中斷（機器重開、程式崩了、被關掉）之後，席位就永遠被占著，
        沒有任何 session 能認領它，整條流程就此卡住，而且**沒有任何地方會顯示
        為什麼卡住**。`session revoke` 以前只改 `status`、留著 `session_id`，
        席位一樣占著——那個指令等於沒有出口。

        這是**人類控制面**的動作（規格第 7 節：人類命令不暴露給 session）：
        由人確認「那個 session 真的不行了」之後才釋放。
        釋放會一併清掉該 session 的 UUID 雜湊——新主人會拿到新的 UUID。

        **釋放會一併作廢該 session 名下所有 open task**。
        為什麼：session 已中斷，它名下「正在做的那一棒」不會再有 session
        接手（派工是照 roles 表的 session 派的；席位釋放後新主人是**新的**
        session，不會收到那個舊 task）。留着 open task 的話，
        `_dispatch_pending` 看到「已有開啟任務」就跳過那張工單 → **工單靜靜卡住**。
        作廢後，下一趟 tick 的 `_dispatch_pending` 會為該工單的下一棒
        建**新的** task、派給新認領的 session → 流程接回去。
        """
        role = (role or "").strip().upper()
        short_name = (short_name or "").strip()
        if not role or not short_name:
            return {"ok": False, "code": "CONTENT-MISSING",
                    "message": "角色與簡稱都要有"}
        cancelled = 0
        with store.tx(self.conn):
            row = self.conn.execute(
                store.SQL_ROLE_BY_ROLE_AND_NAME,
                (role, short_name)).fetchone()
            if row is None:
                return {"ok": False, "code": "ROLE-SLOT-NOT-FOUND",
                        "message": "沒有這個角色席位：%s／%s" % (role, short_name)}
            previous = row["session_id"] or ""
            self.conn.execute(
                "UPDATE roles SET session_id = NULL, uuid_sha256 = NULL,"
                " status = 'active', updated_at = ? WHERE role = ? AND short_name = ?",
                (store.now(), role, short_name))
            dropped = 0
            if previous:
                cancelled = store.cancel_tasks_of_session(self.conn, previous)
                # **沒送出去的派工也要清**（與 `_rebind_by_title` 同一條路）：
                # 收件人是已死的 session → 送不出去，只會每 30 秒重查一次、
                # 一直累積 `unknown`，還可能誤把工單標成待人處理。
                # 喚醒類的 outbox **查不到對應 task** → 不會被「task 已關閉」
                # 那條孤兒檢查撿到 → 只能在這裡清。
                dropped = self.conn.execute(
                    store.SQL_OUTBOX_FAIL_BY_SESSION,
                    (OUT_FAILED, "session 已釋放，遺留派工", store.now(), previous,
                     OUT_QUEUED, OUT_UNKNOWN, OUT_SENDING)).rowcount
            store.journal(self.conn, "role.release", "%s/%s" % (role, short_name),
                          actor=actor, session_id=previous,
                          detail={"reason": reason, "previous_session": previous,
                                  "cancelled_open_tasks": cancelled,
                                  "dropped_outbox": dropped})
        note = "席位已釋放。新的 session 現在可以呼叫 fbflow_register 認領它。"
        if cancelled:
            note += " 同時作廢了該 session 名下 %d 個 open task；" \
                   "下一趟 tick 會為受影響的工單重派新 task。" % cancelled
        if dropped:
            note += " 另外作廢了 %d 筆還沒送出的派工（收件人已死）。" % dropped
        if not previous:
            # **席位本來就空著** → 說清楚，不要看起來像「釋放了什麼」。
            # （實測：指令讀寫到錯的正本時，席位列存在但沒綁 session，
            #   回報「ok」＋`released_session: ""` → 人以為釋放了，其實沒動到。）
            note = ("這個席位本來就沒有 session 占著，**沒有東西可釋放**"
                    "（若你預期它被某個 session 占著，請確認這道指令讀的是"
                    "同一份專案正本）。")
        return {"ok": True, "role": role, "short_name": short_name,
                "released_session": previous, "was_occupied": bool(previous),
                "cancelled_tasks": cancelled, "dropped_outbox": dropped,
                "note": note}

    def seat_status(self) -> List[Dict[str, Any]]:
        """每個席位現在是誰占著、最後一次活動是什麼時候。

        **孤兒席位要看得見**：session 中斷後席位還被占著，流程會**靜靜地卡住**
        （沒有錯誤、沒有待人處理項，只是不再推進）。這裡把「被占住卻很久沒活動」
        標成 `stale`，讓人知道該釋放它。
        """
        threshold = store.limit_of(self.conn, "seat_stale_hours", 12)
        rows = self.conn.execute(
            "SELECT * FROM roles ORDER BY role, short_name").fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            session_id = row["session_id"] or ""
            last_activity = ""
            if session_id:
                last_activity = self.conn.execute(
                    store.SQL_JOURNAL_LAST_TS,
                    (session_id,)).fetchone()["ts"] or ""
            idle_hours = _idle_hours(last_activity)
            out.append({
                "role": row["role"], "short_name": row["short_name"],
                "session_id": session_id, "status": row["status"],
                "claimed": bool(session_id),
                "bound_at": row["updated_at"] or "",
                "last_activity": last_activity,
                "idle_hours": idle_hours,
                "stale": bool(session_id) and idle_hours >= threshold,
            })
        return out

    # ------------------------------------------------------------ 席位釋放請求

    def request_seat_release(self, requester_session: str, role: str,
                             short_name: str, reason: str) -> Dict[str, Any]:
        """**session 請人釋放一個被占住的席位**（2026-12-04，DEC-023）。

        **為什麼需要這條路**：席位被別的 session 占著時，`fbflow_register`
        只會回 `ROLE-SLOT-TAKEN`，而唯一的出口是「人去跑
        `fbf.py role release`」——**人要剛好在螢幕前，流程才走得下去**
        （實測 2026-12-04：連續兩次認領都被擋在同一個席位上）。

        這裡**只建立請求**（敲門），不釋放：
        - 真正的釋放由引擎在**收到人的同意**之後才做
          （`_process_seat_release_requests`）。
        - 這是「人類命令不得掛在 session 可見的 MCP 工具上」的守住方式：
          session 拿不到釋放權，只能請人。
        """
        role = (role or "").strip().upper()
        short_name = (short_name or "").strip()
        reason = (reason or "").strip()
        requester_session = (requester_session or "").strip()
        if not role or not short_name:
            return {"ok": False, "code": "CONTENT-MISSING",
                    "message": "角色與簡稱都要有"}
        if not reason:
            return {"ok": False, "code": "reason.missing",
                    "message": "要寫原因：人要知道為什麼要釋放這個席位"}
        with store.tx(self.conn):
            seat = self.conn.execute(
                store.SQL_ROLE_BY_ROLE_AND_NAME,
                (role, short_name)).fetchone()
            if seat is None:
                return {"ok": False, "code": "ROLE-SLOT-NOT-FOUND",
                        "message": "沒有這個角色席位：%s／%s" % (role, short_name)}
            holder = seat["session_id"] or ""
            if holder == requester_session:
                return {"ok": False, "code": "SEAT-OWNED",
                        "message": "這個席位已經是你的了，不用請人釋放。"}
            if not holder:
                return {"ok": False, "code": "SEAT-FREE",
                        "message": "這個席位現在是空的——直接呼叫 fbflow_register "
                                   "認領即可，不用請人釋放。"}
            pending = self.conn.execute(
                "SELECT * FROM seat_release_requests"
                " WHERE role = ? AND short_name = ? AND status = 'pending'",
                (role, short_name)).fetchone()
            if pending is not None:
                return {"ok": True, "request_id": pending["id"],
                        "status": pending["status"],
                        "asked_at": pending["asked_at"] or "",
                        "role": role, "short_name": short_name, "holder": holder,
                        "note": "這個席位已經有一個待處理的釋放請求（%s），沿用它。"
                                % pending["id"]}
            request_id = store.next_id(self.conn, "seat_release", "SR", 3)
            now = store.now()
            self.conn.execute(
                "INSERT INTO seat_release_requests(id, role, short_name,"
                " requester_session, reason, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                (request_id, role, short_name, requester_session, reason, now, now))
            store.journal(self.conn, "seat.release.request", request_id,
                          session_id=requester_session,
                          detail={"role": role, "short_name": short_name,
                                  "holder": holder, "reason": reason})
        return {"ok": True, "request_id": request_id, "status": "pending",
                "role": role, "short_name": short_name, "holder": holder,
                "note": "請求已建立。引擎會把問題送到 %s 的通道，"
                        "人回覆同意之後才會真的釋放這個席位。"
                        % self._seat_release_channel_label(requester_session)}

    def seat_release_requests(self, status: str = "") -> List[Dict[str, Any]]:
        """席位釋放請求（**人看得到的那一份**）。"""
        sql = "SELECT * FROM seat_release_requests"
        args: List[Any] = []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        sql += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(sql, args)]

    def _seat_release_channel(self, session_id: str) -> Tuple[str, str]:
        """請人的問題要走哪個通道？

        - 請求人是**宿主終端**（`term_…`）→ 問題直接打進那個終端。
        - 請求人是 **OpenCode session**（`ses_…`）→ 走 OpenCode 原生通道
          （那個 session 本來就在某個終端裡跑，問題會出現在那個終端上）。

        兩條路都讀得回「使用者輸入」→ 才算人的回覆。
        """
        if platform.is_host_handle(session_id):
            return ("host_terminal", session_id)
        return ("opencode_native", session_id)

    def _seat_release_channel_label(self, session_id: str) -> str:
        channel, _ = self._seat_release_channel(session_id)
        return {"host_terminal": "宿主終端", "opencode_native": "OpenCode session"}[channel]

    def _seat_release_question(self, req: Dict[str, Any]) -> str:
        """問人的那段話。

        **要人回的那句一定要放在開頭**：核對時只認「開頭是『同意 SR-001』」
        的回覆 → 這段問題自己帶著「同意 SR-001」也不會被誤判成同意 ✓。
        """
        holder = self.conn.execute(
            store.SQL_ROLE_SESSION_BY_ROLE_AND_NAME,
            (req["role"], req["short_name"])).fetchone()
        holder_id = (holder["session_id"] if holder else "") or "（查不到）"
        return (
            "【請人裁決｜席位釋放 %s】\n"
            "席位 %s／%s 目前由 %s 占著。\n"
            "請求人：%s\n理由：%s\n\n"
            "若同意釋放，請在這個終端輸入下面這句（**必須是訊息的開頭**）：\n"
            "同意 %s\n"
            "若不同意，請輸入：\n"
            "拒絕 %s\n\n"
            "（人回覆之後，引擎才會釋放這個席位，並保留給請求人；"
            "在回覆之前什麼都不會動。）"
            % (req["id"], req["role"], req["short_name"], holder_id,
               req["requester_session"], req["reason"], req["id"], req["id"]))

    def _ask_human_for_seat_release(self, req: Dict[str, Any],
                                    report: Dict[str, Any]) -> None:
        """把「請人裁決」的問題送進請求人的通道。"""
        request_id = req["id"]
        channel, target = self._seat_release_channel(req["requester_session"])
        text = self._seat_release_question(req)
        try:
            if channel == "host_terminal":
                platform.send_hostterm(self.root,
                                       {"session_id": target, "delivery_handle": target},
                                       text, cli="", wait_submit=30)
            else:
                platform.send_opencode(self.root, target, text, workdir=self.root,
                                       binary=self.binary, wait=False,
                                       endpoint=self.endpoint)
        except platform.DispatchError as exc:
            report["errors"].append("%s: 問題送不進通道：%s" % (request_id, exc))
            return
        with store.tx(self.conn):
            now = store.now()
            self.conn.execute(
                "UPDATE seat_release_requests SET ask_channel = ?, ask_target = ?,"
                " asked_at = ?, updated_at = ? WHERE id = ?",
                (channel, target, now, now, request_id))
        store.journal(self.conn, "seat.release.ask", request_id,
                      detail={"channel": channel, "target": target})
        report.setdefault("seat_release_asked", []).append(request_id)

    def _seat_release_reply(self, req: Dict[str, Any]) -> Tuple[str, str]:
        """讀通道裡的回覆 → `('approved' | 'denied' | 'none', 原文)`。

        **只有使用者輸入、而且開頭是「同意 SR-001」／「拒絕 SR-001」才算數。**
        agent 自己的回覆不算——它一定會回答那個問題（DEC-023 的信任邊界）。
        """
        request_id = req["id"]
        channel = req.get("ask_channel") or ""
        target = req.get("ask_target") or ""
        texts: List[str] = []
        if channel == "host_terminal":
            texts.extend(str(item.get("text") or "") for item in hostterm.user_messages(target))
        elif channel == "opencode_native":
            try:
                texts.extend(receipts.user_texts(
                    receipts.session_messages(self.endpoint, target, self.binary)))
            except Exception:  # noqa: BLE001  # 理由：讀不到對話就當沒有訊息：單筆失敗不拖垮這一趟
                texts = []
        for raw in reversed(texts):
            line = raw.strip()
            if line.startswith("同意 %s" % request_id):
                return ("approved", line[:500])
            if line.startswith("拒絕 %s" % request_id):
                return ("denied", line[:500])
        return ("none", "")

    def _apply_seat_release(self, req: Dict[str, Any], approved: bool,
                            reply: str, report: Dict[str, Any]) -> None:
        """**人核准之後，引擎才動席位**。

        核准時做**兩件事、中間不留空位**：
        1. 釋放席位（作廢舊 session 的 open task、清掉沒送出的派工）；
        2. **直接把席位綁給請求人**。

        為什麼不能「只釋放、留給 session 自己搶」：
        空出來的席位會在**下一拍**被自動認領填回那個終端 handle
        （實測 2026-12-04：釋放後 17 秒就被搶回，session 再次被擋）。
        """
        request_id = req["id"]
        role = req["role"]
        short_name = req["short_name"]
        requester = req["requester_session"]
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE seat_release_requests SET status = ?, reply_text = ?,"
                " decided_at = ?, updated_at = ? WHERE id = ?",
                ("approved" if approved else "denied", reply, store.now(),
                 store.now(), request_id))
        if not approved:
            store.journal(self.conn, "seat.release.denied", request_id,
                          session_id=requester, detail={"reply": reply})
            report.setdefault("seat_release_denied", []).append(request_id)
            return
        released = self.release_role(
            role, short_name,
            reason="人已同意釋放（%s）" % request_id, actor="human")
        agent = platform.agent_opencode
        if platform.is_host_handle(requester):
            host_agent = self._host_agent_of(requester)
            agent = host_agent or platform.agent_claude
        bound = self.bind_role(role, short_name, requester, agent=agent,
                               project_code=store.get_setting(self.conn, "project_code", ""))
        store.journal(self.conn, "seat.release.approved", request_id,
                      session_id=requester,
                      detail={"role": role, "short_name": short_name,
                              "released": released.get("released_session", ""),
                              "bound": bound.get("ok", False),
                              "reply": reply})
        report.setdefault("seat_release_approved", []).append(request_id)

    def _process_seat_release_requests(self, report: Dict[str, Any]) -> None:
        """**問人 → 讀回覆 → 執行**（2026-12-04，DEC-023）。

        這是「人核准」真正發生的地方，**每一趟 tick 都會走一次**。
        """
        for req in self.seat_release_requests("pending"):
            try:
                if not req.get("asked_at"):
                    self._ask_human_for_seat_release(req, report)
                else:
                    verdict, reply = self._seat_release_reply(req)
                    if verdict == "approved":
                        self._apply_seat_release(req, True, reply, report)
                    elif verdict == "denied":
                        self._apply_seat_release(req, False, reply, report)
            except Exception as exc:  # noqa: BLE001  # 理由：單筆失敗不拖垮這一趟
                report["errors"].append("%s: %s" % (req.get("id"), exc))

    def _current_milestone(self) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            store.SQL_MILESTONE_NEXT).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ 席位對位

    def _project_name(self) -> str:
        """這個專案的名字（`settings.name`，沒有就用專案資料夾名）。

        **經過 `sanitize_project_name`**——標題裡放的就是這個形式，
        比較時兩邊才會一致。
        """
        name = store.get_setting(self.conn, "name", "").strip()
        return platform.sanitize_project_name(name or os.path.basename(self.root))

    def _seat_title(self, role: str, short_name: str) -> str:
        """這個專案的席位標題：`<專案>/<ROLE>/<SHORT>`。

        **帶專案名是為了跨專案不撞**：宿主裡所有專案的終端都在同一份
        終端清單裡，標題沒有專案段就會把 A 專案的席位綁到 B 專案的終端。
        """
        return platform.seat_title(role, short_name, self._project_name())

    def _session_in_project(self, row: Dict[str, Any],
                            parsed: Optional[Dict[str, str]] = None) -> bool:
        """這個 host session 是不是**本專案**的？

        **跨專案誤綁的防線**（實測：兩個專案各開一組終端，舊專案的席位
        換綁時只看標題，會把席位綁到**別的專案**的終端 → 提示詞送進
        錯目錄的工作階段）。

        兩種證據，**缺一不可**：

        1. **專案名**（標題的專案段）：必須等於本專案名。標題有專案段時，
           這是專案身分；再對照終端路徑（必須是本專案或其上層工作區）。
        2. **終端路徑**（標題**沒有**專案段＝舊格式時的唯一證據）：
           必須是本專案根目錄**或其上層工作區**。

        兩個證據都缺 → **不能證明 → 不算本專案**（寧可不綁，也不要誤綁）。
        """
        if parsed is None:
            parsed = platform.parse_seat_title(row.get("pane_title") or "")
        proj = (parsed.get("project") or "").strip()
        worktree = str(row.get("worktree_path") or "").strip()

        if proj:
            # 標題已指明專案 → 名稱必須對得上
            if proj.casefold() != self._project_name().casefold():
                return False
            if worktree and not self._path_in_project(worktree):
                return False
            return True

        # 舊格式標題（沒有專案段）→ 只能靠終端路徑認，而且必須**正好等於**本專案
        # （放寬到上層會認錯：同一個工作區裡可能同時有別的專案）
        if not worktree:
            return False
        try:
            wp = os.path.realpath(os.path.expanduser(worktree))
            root = os.path.realpath(self.root)
        except OSError:
            return False
        return wp == root

    def _path_in_project(self, worktree: str) -> bool:
        """終端所在的路徑是不是本專案（或其上層資料夾）？"""
        try:
            wp = os.path.realpath(os.path.expanduser(worktree))
            root = os.path.realpath(self.root)
        except OSError:
            return False
        return wp == root or root.startswith(wp + os.sep)

    def _enroll_host_sessions(self) -> None:
        """把 host CLI 裡現在開著的 session 對到 roles 表的席位。

        兩件事，順序不能顛倒：

        **1. 先依標題重新對位（重啟後修復）**

        宿主重啟後 terminal handle 全部換新，但 `roles.session_id` 還是舊的
        ——舊 handle 在宿主裡已經不存在，派工永遠送不到，而 auto-enroll
        只填空席位、不會覆蓋被死 handle 占著的席位，流程就此**靜靜卡住**
        （實測：8 小時、151 次驗證、deferral 累積到 65，沒有任何錯誤訊息）。

        修法：席位標題 `<專案>/<ROLE>/<SHORT_NAME>`（例如
        `產品研究/PLANNER/P1`）由宿主保管在 tab layout 裡，**跨重啟存活**
        （用 `terminal rename` 設；leaf 標題會被 agent 的 TUI 用 OSC 覆寫，
        不能當身分）。tick 掃到「標題對得上、且該席位綁的 handle 已經不在
        宿主清單」→ 換綁到新 handle，並作廢該 session 名下的 open task /
        未送出的 outbox，讓 `_dispatch_pending` 為下一棒重派。

        **標題比對有兩層**：角色／簡稱（大小寫不拘，`thinker/t1` 也算）
        ＋ **專案名**（跨專案不撞）。

        **2. 再填空席位（首次入席）**

        session 不在角色表裡永遠不會收到提示詞（`_pick_session` 只從 roles
        讀）→ 這裡只加，不會誤派。我們不主動建席位——人類先用
        `fbf.py role add` 建好，這裡只把 session 填進 `session_id IS NULL` 的席位。

        **填空也依標題優先**：標題對得上某個空席位就先綁那個；只有連
        標題都讀不到的 session 才依序填空——否則會依列舉順序亂綁
        （實測：thinker 的終端被綁成 PLANNER）。
        """
        try:
            sessions = platform.scan_host_sessions(cli="")
        except Exception:  # noqa: BLE001  # 理由：掃不到主機 session 就當沒有：不能因此中斷 tick
            return
        if not sessions:
            return

        live_handles = {row.get("handle") or "" for row in sessions}
        self._rebind_by_title(sessions, live_handles)
        self._release_dead_seats(live_handles)

        for row in sessions:
            handle = row.get("handle") or ""
            if not handle:
                continue
            parsed = platform.parse_seat_title(row.get("pane_title") or "")
            # **不是本專案的 session → 不碰**（跨專案誤綁的防線）
            if not self._session_in_project(row, parsed):
                continue
            # **這個終端裡的 agent 用 session id 認身分 → 席位綁給它的 handle 沒用**
            # （實測 2026-12-04：OpenCode 終端被 auto-enroll 綁成 W1，
            #  那個 session 的 `fbflow_register` 永遠被 `ROLE-SLOT-TAKEN` 擋，
            #  而它其實就是唯一能用那個席位的人。）
            # 這種終端**不參與自動認領**——席位留空，等它自己呼叫 `fbflow_register`。
            agent_identity = str(row.get("agent_identity") or "").strip().lower()
            if agent_identity and agent_identity not in platform.HANDLE_IDENTITY_AGENTS:
                continue
            # 已經綁到別的角色 → 不改綁，但**把 tab 標題補成新格式**
            #（帶專案名），這樣宿主重啟後才有專案段的證據可對位。
            existing = self.conn.execute(
                store.SQL_ROLE_BY_SESSION, (handle,)).fetchone()
            if existing:
                wanted = self._seat_title(existing["role"], existing["short_name"])
                if wanted != str(row.get("pane_title") or "").strip():
                    platform.rename_host_session(handle, wanted)
                continue
            # **標題指定了席位 → 就綁那個席位**（大小寫不拘）。
            # 標題指定了但沒有這個席位 → **不綁**（寧可空著，也不要猜錯角色）。
            if parsed.get("role") and parsed.get("short_name"):
                slot = self.conn.execute(
                    "SELECT role, short_name FROM roles"
                    " WHERE (session_id IS NULL OR session_id = '')"
                    "   AND UPPER(role) = ? AND UPPER(short_name) = ? LIMIT 1",
                    (parsed["role"].upper(), parsed["short_name"].upper())).fetchone()
                if slot is None:
                    continue
            else:
                # 連標題都讀不出來 → 只能依序填空（沒有別的線索）
                slot = self.conn.execute(
                    "SELECT role, short_name FROM roles"
                    " WHERE session_id IS NULL OR session_id = ''"
                    " ORDER BY role, short_name LIMIT 1").fetchone()
            if slot is None:
                continue
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE roles SET session_id = ?, agent = ?, status = 'active',"
                    " updated_at = ? WHERE role = ? AND short_name = ?",
                    (handle, agent_identity or platform.agent_claude, store.now(), slot["role"], slot["short_name"]))
                store.journal(self.conn, "role.bind", "%s/%s" % (slot["role"], slot["short_name"]),
                              session_id=handle, detail={"auto_enroll": "host_cli",
                                                         "pane_title": row.get("pane_title") or ""})
            # 設好標題，宿主重啟後這個席位才認得出來（失敗無害，不影響綁定）。
            platform.rename_host_session(handle,
                                         self._seat_title(slot["role"], slot["short_name"]))

    def _rebind_by_title(self, sessions: List[Dict[str, Any]],
                         live_handles: set) -> int:
        """依席位標題把死掉的 handle 換成宿主裡現在活著的 handle。

        指到孤兒席位的代價：那些席位會**一直**是個死 id，每次 tick 都派不出去。
        所以判準要保守——四件事同時成立才換綁：

        1. 該席位現在綁的 handle 不在宿主清單裡（真的死了）
        2. 宿主裡有一個 session 的 tab 標題，**角色／簡稱**對得上
           （大小寫不拘：`thinker/t1` 與 `THINKER/T1` 視為同一個）
        3. 該 session 的**專案**對得上本專案（標題的專案段，或終端所在路徑）
        4. 那個 session 還沒有被別的席位佔走

        任何一項不成立就不動。回傳實際換綁的席位數。
        """
        #: (專案, 角色, 簡稱) → 該標題的 session 清單（多個專案可能同名）
        by_title: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for row in sessions:
            parsed = platform.parse_seat_title(row.get("pane_title") or "")
            if not parsed.get("role") or not parsed.get("short_name"):
                continue
            key = (parsed["project"].casefold(), parsed["role"].upper(),
                   parsed["short_name"].upper())
            by_title.setdefault(key, []).append(row)

        if not by_title:
            return 0

        bound = 0
        rows = self.conn.execute(
            store.SQL_ROLES_WITH_SESSION).fetchall()
        project_name = self._project_name().casefold()
        for slot in rows:
            current = slot["session_id"] or ""
            if current in live_handles:
                continue                      # 還活著，不動
            # **只換綁「終端 handle → 終端 handle」**（2026-12-04，DEC-023）。
            #
            # 席位現在綁的可能是 **MCP session id**（`ses_…`）——那是某個
            # OpenCode session 自己認領的席位（`fbflow_register` 的結果）。
            # 那個 id **本來就不在宿主清單裡**（它不是終端 handle），
            # 拿「不在清單裡」當「handle 死了」的證據 → 會把別人認領的席位
            # 搶回終端 handle（實測 2026-12-04：席位被搶走，那個 session
            # 當場失去席位，`fbflow_register` 從此被擋）。
            if not platform.is_host_handle(current):
                continue                      # 不是 handle → 不是「handle 死了」
            label = self._seat_title(slot["role"], slot["short_name"])
            # 候選：先看「本專案」的標題，再看舊格式（沒有專案段）。
            # **每個候選都要過 `_session_in_project`**——跨專案同名標題時，
            # 別讓別的專案的終端被選中。
            candidate = None
            for proj in (project_name, ""):
                for row in by_title.get((proj, slot["role"].upper(),
                                         slot["short_name"].upper()), []):
                    if self._session_in_project(row):
                        candidate = row
                        break
                if candidate is not None:
                    break
            if candidate is None:
                continue                      # 宿主裡沒有本專案的這個席位
            new_handle = candidate.get("handle") or ""
            if not new_handle or new_handle == current:
                continue
            # 那個 handle 已經被別的席位認走了 → 讓它去，別搶
            if self.conn.execute(
                    "SELECT 1 FROM roles WHERE session_id = ? AND NOT (role = ? AND short_name = ?)",
                    (new_handle, slot["role"], slot["short_name"])).fetchone():
                continue
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE roles SET session_id = ?, agent = ?, uuid_sha256 = NULL,"
                    " status = 'active', updated_at = ? WHERE role = ? AND short_name = ?",
                    (new_handle, platform.agent_claude, store.now(),
                     slot["role"], slot["short_name"]))
                # 舊 session 名下的 open task 不會再有 session 接手（派工照 roles
                # 的 session 派，新主人是新 session）→ 留著會讓 `_dispatch_pending`
                # 以為工單已經有人在辦，永遠不再派。作廢它，讓下一趟重派。
                cancelled = store.cancel_tasks_of_session(self.conn, current)
                # 還沒送出的派工同樣作廢（收件人已經不在了，硬送只會累積錯誤）
                dropped = self.conn.execute(
                    store.SQL_OUTBOX_FAIL_BY_SESSION,
                    (OUT_FAILED, "session 已隨宿主重啟消失", store.now(), current,
                     OUT_QUEUED, OUT_UNKNOWN, OUT_SENDING)).rowcount
                # 把 still-pending 的派工收件人換成新 handle——否則重試時仍用死 handle。
                self.conn.execute(
                    "UPDATE outbox SET recipient_session = ?, updated_at = ?"
                    " WHERE recipient_session = ? AND status IN (?,?)",
                    (new_handle, store.now(), current, OUT_FAILED, OUT_UNKNOWN))
                store.journal(self.conn, "role.rebind", label,
                              session_id=new_handle,
                              detail={"previous_session": current,
                                      "pane_title": label,
                                      "cancelled_open_tasks": cancelled,
                                      "dropped_outbox": dropped})
            bound += 1
        return bound

    def _release_dead_seats(self, live_handles: set) -> int:
        """**席位的終端已經不在宿主裡 → 自動釋放**（2026-12-15 DEC-042）。

        病根（live 實測 2026-12-15，W-034）：W3 的終端被關掉之後，
        `roles` 表還記著那個 handle → 席位變成**孤兒席位**。接著：

        1. 它名下那棒 open task 讓派工閘門 `_seat_is_free` 認為它「忙」；
        2. 歸屬鎖（DEC-032）看到「歸屬席位還在但忙」→ 判 `owner_busy` →
           這一棒**只等它、不派給別人**；
        3. 兩條疊起來 = 那一棒**永遠不會有人做**，也沒有任何錯誤訊息
           （實測：W-034 靜靜卡了 2 小時 43 分，只有一筆 `health.problem`）。

        `_rebind_by_title` 只救得回「宿主裡還有同標題 session」的情形；
        **終端被整個關掉**時沒有候選 → 死 handle 會永遠留在 roles 表裡。

        這裡補上那一半：**handle 不在宿主清單 → 當成席位已死**，
        釋放它、作廢名下 open task、清掉沒送出的派工 → 下一趟 tick
        就會為受影響的工單改派給還活著的席位。

        **保守起見只釋放「名下有 open task」的席位**：
        閒置但缺席的席位不會擋住任何流程，留著不動（它的終端若回來，
        `_rebind_by_title` 仍會依標題換綁）。

        **還要「連續兩趟都看不到」才釋放**：
        宿主掃描可能瞬時不完整（某個 CLI 沒回來）→ 一次不見就釋放是誤傷。
        第一趟只記錄（journal `role.seat_missing`），第二趟仍不見才釋放。
        """
        rows = self.conn.execute(
            store.SQL_ROLES_WITH_SESSION).fetchall()
        released = 0
        for slot in rows:
            handle = slot["session_id"] or ""
            # **不是終端 handle → 是 MCP session id**，本來就不在宿主清單裡，
            # 不能拿「不在清單裡」當「死了」的證據（與 `_rebind_by_title` 同理）。
            if not platform.is_host_handle(handle):
                continue
            if handle in live_handles:
                continue                     # 還活著，不動
            pending = self.conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE assigned_session = ?"
                " AND status = 'open'", (handle,)).fetchone()["n"]
            if not pending:
                continue                     # 閒置缺席：不擋流程，留著
            flag = "seat_missing:%s" % handle
            seen = self.conn.execute(
                store.SQL_COUNTER_VALUE, (flag,)).fetchone()
            if seen is None or int(seen["value"]) < 1:
                # **第一次不見 → 只記錄，不釋放**（掃描可能瞬時不完整）。
                with store.tx(self.conn):
                    self.conn.execute(
                        "INSERT OR REPLACE INTO counters(name, value) VALUES (?, 1)",
                        (flag,))
                    store.journal(
                        self.conn, "role.seat_missing",
                        "%s/%s" % (slot["role"], slot["short_name"]),
                        session_id=handle,
                        detail={"previous_session": handle,
                                "open_tasks": pending})
                continue
            result = self.release_role(
                slot["role"], slot["short_name"],
                reason="宿主終端已消失（引擎自動釋放）：%s" % handle,
                actor="engine")
            if result.get("ok"):
                released += 1
                with store.tx(self.conn):
                    self.conn.execute(
                        "DELETE FROM counters WHERE name = ?", (flag,))
                    store.journal(
                        self.conn, "role.release.dead",
                        "%s/%s" % (slot["role"], slot["short_name"]),
                        session_id=handle,
                        detail={"previous_session": handle,
                                "cancelled_open_tasks": pending,
                                "live_handles": len(live_handles)})
        return released

    def _seat_candidates(self, role: str) -> List[Dict[str, Any]]:
        """這個角色**有哪些席位**，依派工優先序排好。

        優先序（規格第 6 節）：**未完成工單數最少 → 最久未被指派 → session ID 字典序**。
        """
        rows = self.conn.execute(
            "SELECT r.session_id AS session_id, r.role AS role, r.short_name AS short_name,"
            "       r.workdir AS workdir,"
            "       (SELECT COUNT(*) FROM works w WHERE w.assigned_session = r.session_id"
            "          AND w.state <> 'closed' AND w.awaiting_human = 0) AS load,"
            "       (SELECT MAX(w.updated_at) FROM works w WHERE w.assigned_session = r.session_id)"
            "         AS last_assigned"
            " FROM roles r WHERE r.role = ? AND r.status = 'active'"
            "   AND r.session_id IS NOT NULL AND r.session_id <> ''", (role,)).fetchall()
        ordered = sorted(rows, key=lambda r: (int(r["load"]),
                                             (r["last_assigned"] or ""),
                                             str(r["session_id"])))
        return [dict(r) for r in ordered]

    def _pick_session(self, role: str) -> Optional[Dict[str, Any]]:
        """這個角色現在**有沒有席位**（不看忙不忙）。

        **「有席位」≠「可以派」**——派工要用 `_pick_free_session`。
        這裡只回答「這個人認領席位了嗎」，給席位對位與
        `unassigned_targets`（有沒有人可以去接手）用。
        """
        rows = self._seat_candidates(role)
        return rows[0] if rows else None

    def _pick_free_session(self, role: str) -> Optional[Dict[str, Any]]:
        """派工對象：**只挑現在可以接單的席位**。

        沒有閒置席位就回 None → 這張單**等下一趟 tick**再派，
        不硬塞給正在忙的人（使用者裁決 2026-11-27：「一張一張派」）。
        """
        for row in self._seat_candidates(role):
            if self._seat_is_free(row["role"], row["session_id"]):
                return row
        return None

    # ------------------------------------------------------- 歸屬鎖（2026-12-14 DEC-032）

    def _owner_session(self, kind: str, target_id: str, stage: str) -> str:
        """**這張單在「這個角色」上一次的承接席位**（跨棒也算）。

        見模組層級的 `owner_session_for()`——辦公室頁面也要用同一套判準
        （畫面不能說謊：引擎等誰，頁面就要顯示等誰）。
        """
        return owner_session_for(self.conn, kind, target_id, stage)

    def _owner_session_legacy(self, kind: str, target_id: str, stage: str) -> str:
        """**舊規則：只認「同一棒」**（保留給對照與除錯用）。

        ⚠️ 這是 2026-12-14 DEC-032 的原樣：**跨棒不算歸屬**。
        live 實測 2026-12-16 證實它會讓「同一張單同時兩個 WORKER 在做」
        → 現在改用 `owner_session_for()`（同角色跨棒）。
        """
        column = "work_id" if kind == "work" else "issue_id"
        row = self.conn.execute(
            store.SQL_TASK_LAST_ASSIGNED_BY_COLUMN % column,
            (target_id, stage)).fetchone()
        return (row["assigned_session"] or "") if row else ""

    def _seat_row(self, session_id: str, role: str = "") -> Optional[Dict[str, Any]]:
        """這個 session **現在還是這台機器上的席位嗎**（歸屬鎖能不能續）。"""
        if not session_id:
            return None
        row = self.conn.execute(
            "SELECT session_id, role, short_name, workdir, status FROM roles"
            " WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        if (row["status"] or "") != "active":
            return None
        if role and (row["role"] or "").upper() != role.upper():
            return None
        return dict(row)

    def _owner_lock_state(self, kind: str, target_id: str, stage: str) -> str:
        """這張單的**歸屬鎖現在是什麼狀態**。

        - `""`：沒有歸屬（第一次派這一棒）或歸屬席位空閒 → 照一般規則。
        - `owner_busy`：歸屬席位**還在**，但它現在忙 → **這一棒等它**，不派給別人。
        - `owner_gone`：歸屬席位**已經不在**（解綁／換綁／換人）→ 鎖失效，照一般規則挑人。
        """
        owner = self._owner_session(kind, target_id, stage)
        if not owner:
            return ""
        role = self._role_of_stage(kind, stage)
        if not role or role == "initiator":
            return ""            # 沒有席位可挑的棒（ISSUE 的驗證棒交給原發起者）
        seat = self._seat_row(owner, role)
        if seat is None:
            return "owner_gone"
        if self._seat_is_free(seat["role"], owner):
            return ""
        return "owner_busy"

    def _role_of_stage(self, kind: str, stage: str) -> str:
        """這一棒是**哪個角色**的活（回歸屬鎖用）。"""
        return role_of_stage(kind, stage)

    def _pick_session_for_stage(self, role: str, kind: str, target_id: str,
                                stage: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """選這一棒交給誰。回傳 `(席位, 歸屬鎖狀態)`。

        **歸屬鎖（2026-12-14 DEC-032）**：同一張單的**同一棒**重派時，
        優先回到**上一棒做的那個席位**——因為它手上已經有前因後果
        （做過的檔案、踩過的坑、退件理由）。換人重做＝整包重做一遍。

        回傳的歸屬鎖狀態：

        - `""`：沒有歸屬（第一次派這一棒）→ 照一般規則挑人。
        - `owner_used`：派給了**歸屬席位**（它還在且空閒）。
        - `owner_busy`：歸屬席位**還在但忙著** → `(None, …)`，
          **這一棒等它**，絕不派給別人（那正是「兩席接力重做」的成因）。
        - `owner_gone`：歸屬席位**已經不在**（解綁／換綁／換人）→ 鎖失效，
          照一般規則挑人（人換了，不算重複開工）。
        """
        owner = self._owner_session(kind, target_id, stage)
        if owner:
            seat = self._seat_row(owner, role)
            if seat is not None:
                if self._seat_is_free(seat["role"], owner):
                    return seat, "owner_used"
                return None, "owner_busy"
            return self._pick_free_session(role), "owner_gone"
        return self._pick_free_session(role), ""

    def _journal_owner_lock(self, kind: str, target_id: str, stage: str,
                            owner: str, state: str) -> None:
        """歸屬鎖的決定要**留得下來**（journal 是唯一不被覆蓋的紀錄）。

        `owner_busy` 是**會反覆發生**的狀態（每一趟 tick 都會再撞一次）
        → 用 counters 去重，只記第一次（否則 journal 會被洗爆——
        live 實測已經有 dispatch.verify 一天灌 12104 筆的問題）。
        `owner_used`／`owner_gone` 是一次性事件 → 每次都記。
        """
        op = {"owner_busy": "dispatch.owner_locked",
              "owner_used": "dispatch.owner_kept",
              "owner_gone": "dispatch.owner_released"}[state]
        flag = "owner_lock_journaled:%s:%s:%s:%s" % (kind, target_id, stage, state)
        with store.tx(self.conn):
            if state == "owner_busy":
                if not store.counter_mark_once(self.conn, flag):
                    return
            store.journal(self.conn, op, target_id, session_id=owner,
                          detail={"kind": kind, "stage": stage, "owner_session": owner,
                                  "state": state})

    def _notify_owner_locked(self, kind: str, target_id: str, stage: str,
                             report: Dict[str, Any]) -> None:
        """**這張單被歸屬鎖住 → 等原席位，不派人**（要讓人看得懂它為什麼不動）。"""
        owner = self._owner_session(kind, target_id, stage)
        role = self._role_of_stage(kind, stage)
        self._journal_owner_lock(kind, target_id, stage, owner, "owner_busy")
        report.setdefault("deferred_dispatch", []).append(
            {"kind": kind, "target": target_id, "state": stage,
             "role": role, "owner_locked": True})

    def _seat_presence(self, session_id: str) -> str:
        """這個 session 現在忙不忙（`busy`／`idle`／`unknown`）。

        **宿主認得最准**：它直接說這個 agent 正在跑還是不在跑
        （`hostterm.scan_sessions()` 收的 `state` 欄位）。
        說不出來（沒接 agent、純 shell、宿主認不出來）→ `unknown`
        ——**不要猜**。
        """
        if not session_id:
            return hostterm.UNKNOWN
        presence = hostterm.presence_of_handle(self._host_sessions(), session_id)
        if presence != hostterm.UNKNOWN:
            return presence
        row = self.conn.execute(
            store.SQL_ROLE_AGENT_BY_SESSION, (session_id,)).fetchone()
        agent = ((row["agent"] if row else "") or "").strip().lower()
        if agent == "opencode":
            return platform.presence_of(self.endpoint, session_id, self.binary)
        return presence

    def _seat_is_free(self, role: str, session_id: str) -> bool:
        """**派工閘門**：這個 session 現在可以接單嗎。

        兩道條件（任何一道不成立 → 不派）：

        1. **正本**：手上沒有開著的單（有一張在做 → 不是閒置）。
        2. **宿主**：現在不是在忙（宿主說它正在跑回合 → 忙）。

        **查不到宿主狀態 → 不擋**（`unknown`）：正本那一道已經擋住
        「手上還有單」的情況；再擋會讓整條流程卡住，卻沒有任何證據說它忙。
        寧可派出去（頂多重疊一次），也不要靜靜停擺。

        為什麼要有第 2 條（使用者裁決 2026-11-27）：
        「一張一張派」不只是「一個人同時只有一張單」——
        **剛交完件、回合還沒結束**的 session 也不算閒置。
        這時候塞新單下去，提示詞會插進正在跑的那一回合，
        agent 就在同一個回合裡連做兩張 → **拆單變成沒有意義**
        （三小時的工作拆成六張，session 還是一次做完）。
        """
        if not role or not session_id:
            return False
        inflight = self.conn.execute(
            store.SQL_TASK_COUNT_OPEN_BY_ASSIGNEE, (session_id, workflow.STAGE_CAPACITY)
        ).fetchone()["n"]
        if inflight:
            return False
        presence = self._seat_presence(session_id)
        if presence == hostterm.BUSY:
            return False
        # **第三道：真的閒著嗎？**（2026-12-16 live 實測）
        #
        # 宿主 agent 狀態（`agent list` 的 `state`）只描述**回合**——回合結束就是 `done`，
        # 即使那個 agent 還在等自己的背景工作（背景 bash／子代理）。
        # live 實測：W-039 的 build 棒交件後，W1 的向量建置還在背景跑，
        # 引擎看它「回合結束」→ 以為它閒著 → **把同一張單派給另一個 WORKER**。
        #
        # `tui-idle` 描述的是**終端還有沒有活** → 那一層看得到。
        #
        # ⚠️ **只問「宿主掃描確實認得」的終端**：
        # - 掃描認得 → 這個 handle 真的存在 → 值得問；
        # - 掃描不認得 → 我們對這個終端一無所知 → 不問、也不猜
        #   （問了也只拿回一個錯的答案，代價還是一整次 CLI 呼叫）。
        # 只對**宿主終端**問（OpenCode 的 session 沒有這個 handle）。
        if platform.is_host_handle(session_id) and self._host_knows(session_id) \
                and hostterm.tui_idle(session_id) == hostterm.BUSY:
            return False
        return True

    def _host_knows(self, session_id: str) -> bool:
        """宿主這一趟的掃描認得這個終端嗎？"""
        for row in self._host_sessions():
            if str(row.get("handle") or "") == session_id:
                return True
        return False

    def _seat_block_reason(self, role: str) -> str:
        """派不出去的原因（給人看）：`""`／`no_seat`／`busy`。

        - `no_seat`：這個角色根本沒人認領席位 → 要人去開 session。
        - `busy`：席位有人，但**現在不能接單**（手上已有單、或正在跑回合）
          → 不用找人，等下一趟 tick 就會再派。
        """
        if not self._seat_candidates(role):
            return "no_seat"
        if self._pick_free_session(role) is not None:
            return ""
        return "busy"

    # ------------------------------------------------------------ 建立

    def create_milestone(self, seq: int, name: str, outcome: str,
                         requirement_ids: Optional[List[str]] = None) -> str:
        """建立里程碑。**outcome 必須在派第一張單前寫定**。

        **它必須宣告這一段交付哪條需求**（2026-12-24，live 實測 NEXTFLOW-MVP）。

        **為什麼**：空里程碑（本來就沒有任何工單的段落）會讓整條工作流卡死——
        它擋住後面的段，卻不會觸發段末對照自己收掉
        → 沒有棒、沒人在等、單子卻沒結案 → **引擎靜靜停擺**。
        所以**根本不該讓它存在**（使用者裁決 2026-12-24：
        「沒有工單的里程碑在 MCP 就要用程式碼鎖死，不能出現」）。

        **鎖鏈**：里程碑宣告需求 → 拆單時每條需求都要有工單 →
        工單只能掛在宣告它的那個里程碑 → **里程碑底下必然有工單**。

        規則：
        - `requirement_ids` **至少一條**；
        - 每條需求都要存在**且已有人確認**（沒人確認的需求不能當段的依據）。

        （同一條需求可以出現在多段——一條大需求拆成兩段施工是合理的；
        真正要守的是「**每個里程碑底下都要有工單**」，由拆單放行守門把關。）
        """
        wanted = [str(r).strip() for r in (requirement_ids or []) if str(r).strip()]
        if not wanted:
            raise ValueError(
                "里程碑必須宣告它交付哪條需求（requirement_ids 至少一條）——"
                "沒有需求的段落不會有任何工單，會把後面的段擋死")
        if len(set(wanted)) != len(wanted):
            raise ValueError("requirement_ids 裡有重複的需求")
        with store.tx(self.conn):
            for rid in wanted:
                row = self.conn.execute(
                    "SELECT id, confirmed_at FROM requirements WHERE id = ?",
                    (rid,)).fetchone()
                if row is None:
                    raise ValueError("需求不存在：%s" % rid)
                if not (row["confirmed_at"] or "").strip():
                    raise ValueError("需求還沒有人確認，不能當里程碑的依據：%s" % rid)
            milestone_id = store.next_id(self.conn, "milestones", "MS", 3)
            self.conn.execute(
                "INSERT INTO milestones(id, seq, name, outcome, state, review_count,"
                " created_at, updated_at) VALUES (?,?,?,?,?,0,?,?)",
                (milestone_id, int(seq), name, outcome, workflow.MS_OPEN,
                 store.now(), store.now()))
            for rid in wanted:
                self.conn.execute(
                    "INSERT INTO milestone_requirements(milestone_id, requirement_id)"
                    " VALUES (?,?)", (milestone_id, rid))
            store.journal(self.conn, "milestone.create", milestone_id,
                          detail={"seq": seq, "requirements": wanted})
            return milestone_id

    def create_work(self, title: str, requirement_id: str, content: str,
                    expected_outputs: List[Any], milestone_id: str = "",
                    role: str = "", skill: str = "", depends_on: Optional[List[str]] = None,
                    contract_on: Optional[Dict[str, str]] = None,
                    validation_layers: Optional[List[str]] = None,
                    layer_ownership: Optional[Dict[str, str]] = None,
                    work_kind: str = "",
                    shared_files: Optional[List[str]] = None,
                    reused_tool_ids: Optional[List[int]] = None) -> str:
        """建立工單（狀態 `backlog`）。

        `skill`＝**搭配的專案 SKILL**（spec：PLANNER 填寫工作名稱、內容、解法、
        驗收方式、搭配的專案 SKILL）。它會寫進工單檔案與每一棒派工提示詞。

        `contract_on`＝**契約先行（DUMMY）依賴**：`{"<前置工單ID>": "<契約摘要>"}`。
        它的意思是「我等的是這張前置單的**契約**（介面／資料格式／假產出），
        不是等它**結案**」→ 前置還在做的時候，這張單就能開工。
        對應的解法：先照契約做（可並行），最後用一張「一致性比對」工單比對真實產出。

        `validation_layers`／`layer_ownership`＝**驗證層級**（2026-12-02 DEC-022）。
        見 `_guard_validation_layers()`。

        `shared_files`＝**這張單會寫、且可能與別人重疊的檔案**（10.9.5）——
        宣告後，寫同一個檔案的**施工棒**會被引擎排成串行。

        `reused_tool_ids`＝**這張單復用了哪些已登記的工具**（8.8b）——
        結案時引擎對陣列裡每個工具 `use_count` 加一、`last_used_at` 更新；
        **引用不存在的工具編號 → 建單時就退件 `tool.unknown`**。
        """
        # **專案已結案 ＋ 開新工單 ＝ 新專案**（使用者裁決 2026-11-28）：
        # 「專案已結案，不管是不是復盤完了，只要開新工單，就視為新專案」
        # → 發一個**新的專案代碼**。
        #
        # 為什麼要在**建立這張工單之前**換代碼：這張工單屬於新的一輪，
        # 所以它要記新代碼（`works.project_code`）。
        #
        # 為什麼掛在這裡：這是**所有**開單路徑的收口——
        # 分解、需求變了開新單、里程碑補工單、專案結案檢視補工單，
        # 全都走這裡。掛在別處就會漏掉某條路。
        with store.tx(self.conn):
            requirement = self.conn.execute(
                store.SQL_REQUIREMENT_BY_ID, (requirement_id,)).fetchone()
            if requirement is None:
                raise ValueError("找不到需求 %s" % requirement_id)
            if not requirement["confirmed_at"]:
                raise ValueError("需求 %s 尚未經人類確認，不能建工單" % requirement_id)
            has_milestone = self.conn.execute(
                "SELECT COUNT(*) AS n FROM milestones").fetchone()["n"]
            if has_milestone and not milestone_id:
                raise ValueError("此專案有里程碑，工單必須指定 milestone_id")
            if milestone_id:
                # **工單必須掛在「宣告它那條需求」的里程碑上**（2026-12-24）。
                #
                # 這是「空里程碑不能出現」的鎖鏈第三環：
                # 里程碑宣告需求 → 拆單時每條需求都要有工單 → 工單只能掛在
                # 宣告它的那一段 → **里程碑底下必然有工單**。
                #
                # **舊里程碑沒有宣告**（2026-12-24 之前建的）→ 不追溯、不擋。
                declared = self.conn.execute(
                    "SELECT requirement_id FROM milestone_requirements"
                    " WHERE milestone_id = ?", (milestone_id,)).fetchall()
                if declared:
                    allowed = {r["requirement_id"] for r in declared}
                    if requirement_id not in allowed:
                        raise ValueError(
                            "需求 %s 不屬於里程碑 %s（它宣告的是 %s）"
                            % (requirement_id, milestone_id, "、".join(sorted(allowed))))
            work_id = store.next_id(self.conn, "works", "W", 3)
            dependencies = [] if depends_on is None else depends_on
            if not isinstance(dependencies, list):
                raise TypeError("depends_on 必須是工單 ID 陣列")
            for predecessor in dependencies:
                if not isinstance(predecessor, str):
                    raise TypeError("前置工單 ID 必須是字串")
                row = self.conn.execute(
                    "SELECT w.superseded_by, m.seq FROM works w LEFT JOIN milestones m"
                    " ON m.id=w.milestone_id WHERE w.id=?", (predecessor,)).fetchone()
                if row is None or row["superseded_by"]:
                    raise ValueError("前置工單不存在或已被取代：" + predecessor)
                if milestone_id and row["seq"] is not None and self.conn.execute(
                    "SELECT 1 FROM milestones WHERE id=? AND seq<?",
                    (milestone_id, row["seq"])).fetchone():
                    raise ValueError("前置工單位於較晚的里程碑：" + predecessor)
            # **契約先行（DUMMY）依賴**（2026-12-01）。
            # 形狀：`{"<前置工單ID>": "<契約摘要>"}`。
            #
            # **驗什麼**：
            # 1. 鍵必須是字串、值必須是非空字串（契約摘要不能空——
            #    空契約等於沒契約，下游會無從依循）。
            # 2. 必須指向**既有且未被取代**的工單（跟 depends_on 同一套檢查）。
            # 3. **不能同時出現在 `depends_on`**：同一張前置「既等結案又等契約」
            #    是自相矛盾（等結案就已經包含了契約）→ 直接擋下並說清楚。
            contract_deps: Dict[str, str] = {}
            for predecessor, summary in (contract_on or {}).items():
                if not isinstance(predecessor, str) or not predecessor:
                    raise ValueError("契約依賴的前置工單 ID 必須是非空字串")
                if not isinstance(summary, str) or not summary.strip():
                    raise ValueError(
                        "契約依賴 %s 必須附上契約摘要（介面／資料格式／假產出）"
                        "——空的契約等於沒契約" % predecessor)
                row = self.conn.execute(
                    "SELECT superseded_by FROM works WHERE id=?", (predecessor,)).fetchone()
                if row is None or row["superseded_by"]:
                    raise ValueError("契約依賴的前置工單不存在或已被取代：" + predecessor)
                if predecessor in dependencies:
                    raise ValueError(
                        "前置工單 %s 不能同時出現在 depends_on 與 contract_on"
                        "——depends_on 是等它結案，contract_on 是照它的契約先開工"
                        "（要等結案就已經包含契約了）" % predecessor)
                contract_deps[predecessor] = summary
            # **驗證層級守衛**（2026-12-02 DEC-022）。
            # 見 `_guard_validation_layers()`：層級屬於需求、不得由切單時自決。
            work_layers, ownership = self._guard_validation_layers(
                requirement, validation_layers, layer_ownership)
            if project.is_closed(self.conn):
                start_new_project(self.conn, actor="engine",
                                  reason="專案已結案 → 開新專案")
            code = project.current_code(self.conn)
            # **工單種類**（2026-12-31 完整規劃 7.5a）：
            # feature（新功能）／bugfix（修錯誤）／refactor（重構）。
            # `bugfix` 的工單**結案前必須先清除錯誤示例**（見 7.5b 的守衛）。
            # 不填預設 feature；填其他值直接拒絕（不猜）。
            kind = (work_kind or "feature").strip() or "feature"
            if kind not in workflow.WORK_KINDS:
                raise ValueError("work_kind 只能是 %s（收到 %r）"
                                 % ("／".join(workflow.WORK_KINDS), kind))
            # **10.9.5：共享檔案宣告**——建單時就說清這張單會寫哪些檔案。
            declared_shared = [str(item) for item in (shared_files or [])
                               if str(item).strip()]
            # **8.8b：復用工具引用**——引用不存在的工具編號就在建單時擋掉
            # （記一個沒有的引用，結案時的使用次數會記到不存在的東西上）。
            declared_tools = self._check_reused_tool_ids(reused_tool_ids)
            self.conn.execute(
                "INSERT INTO works(id, title, requirement_id, milestone_id, state, version,"
                " assigned_role, content, expected_outputs, skill, project_code, depends_on,"
                " contract_on, validation_layers, layer_ownership, work_kind, risk_flags,"
                " last_side_effect_at, shared_files, reused_tool_ids, created_at, updated_at)"
                " VALUES (?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (work_id, title, requirement_id, milestone_id or None, workflow.BACKLOG,
                 role or None, content, json.dumps(expected_outputs or [], ensure_ascii=False),
                 skill or None, code, json.dumps(list(dict.fromkeys(dependencies))),
                 json.dumps(contract_deps, ensure_ascii=False),
                 json.dumps(work_layers, ensure_ascii=False),
                 json.dumps(ownership, ensure_ascii=False),
                 kind,
                 json.dumps(workflow.compute_risk_flags(expected_outputs, []),
                            ensure_ascii=False),
                 # **10.8b：建單時就把副作用基準時間填成建單時間**——
                 # 新工單從建單起算（舊工單欄位留空 → 偵測時退回建立時間）。
                 store.now(),
                 json.dumps(declared_shared, ensure_ascii=False),
                 json.dumps(declared_tools, ensure_ascii=False),
                 store.now(), store.now()))
            store.journal(self.conn, "work.create", work_id,
                          detail={"requirement_id": requirement_id,
                                  "milestone_id": milestone_id,
                                  "project_code": code,
                                  "contract_on": contract_deps,
                                  "validation_layers": work_layers,
                                  "layer_ownership": ownership})
        # **新工單 → 收掉還開著的「專案結案檢視」單**（2026-11-27 使用者裁決
        # 「一張一張派」之後加的）。
        #
        # 為什麼要收：那張單的**前提**是「所有工單都結案了」——
        # 現在有新工單，前提就不成立。它還開著就會**佔住 PLANNER 的席位**，
        # 而席位被佔住 → 後面所有該 PLANNER 做的棒都派不出去（實測：
        # WI 測試裡第二張單卡在「找不到 acceptance_design 的待辦」）。
        # 結案檢視會在所有工單都結案時**重新派**（`_maybe_review_project`），
        # 所以收掉它不會漏掉判定。
        self._cancel_stale_project_review(work_id)
        # **新工單＝新局面** → 全域喚醒的輪數預算歸零（2026-12-17）。
        # 否則上一個局面的 3 輪會連坐這個局面 → 新的停擺永遠喚不醒。
        self._reset_global_wake_budget()
        return work_id

    def _check_reused_tool_ids(self, raw: Any) -> List[int]:
        """**校驗建單時引用的復用工具編號**（8.8b）。

        **引用不存在的工具編號 → 退件 `tool.unknown`**：
        記一個沒有的引用，結案時的使用次數就會記到不存在的東西上。
        """
        if raw is None:
            return []
        if not isinstance(raw, (list, tuple)):
            raise TypeError("reused_tool_ids 必須是工具編號的陣列")
        out: List[int] = []
        for item in raw:
            try:
                tool_id = int(item)
            except (TypeError, ValueError):
                raise TypeError("reused_tool_ids 只能是工具編號（整數）") from None
            if tool_id in out:
                continue
            row = self.conn.execute(
                "SELECT id FROM reusable_tools WHERE id = ?", (tool_id,)).fetchone()
            if row is None:
                raise ValueError(
                    "%s：引用不存在的工具編號 %d——先查登記表，"
                    "要復用就用它真正的編號" % (workflow.GAP_TOOL_UNKNOWN, tool_id))
            out.append(tool_id)
        return out

    def _bump_reused_tools(self, work: Dict[str, Any]) -> List[int]:
        """**工單結案 → 引用的工具使用次數加一**（8.8b）。

        `works.reused_tool_ids` 裡的每個工具：`use_count` 加一、
        `last_used_at` 更新。**退場只改狀態、不刪列**（8.8a）。
        """
        raw = work.get("reused_tool_ids")
        try:
            ids = json.loads(raw or "[]")
        except (TypeError, ValueError):
            ids = []
        if not isinstance(ids, list):
            ids = []
        now = store.now()
        touched: List[int] = []
        for item in ids:
            try:
                tool_id = int(item)
            except (TypeError, ValueError):
                continue
            cursor = self.conn.execute(
                "UPDATE reusable_tools SET use_count = use_count + 1,"
                " last_used_at = ?, updated_at = ? WHERE id = ?",
                (now, now, tool_id))
            if cursor.rowcount:
                touched.append(tool_id)
        return touched

    def update_backlog_work(self, work_id: str, fields: Dict[str, Any],
                            reason: str, session_id: str = "") -> Dict[str, Any]:
        """**原地修改待辦工單**（規劃 §4.5a）。

        **為什麼准改**：已發出的工單不改內容是刻意裁決（2026-11-25），
        但**待辦**狀態的工單還沒派工、沒交件、沒證據 → 改它不違反那個裁決的理由。

        **准改的欄位只有四個**：`title`、`content`、`expected_outputs`、
        `validation_layers`。其他欄位出現在參數裡 → 退件
        `work.update_field_forbidden`。

        **前置條件全部成立才准改**：工單狀態是待辦、沒有開著的派工
        （`tasks` 表查不到 `status='open'` 且指向本單的列）、未被取代。
        任一不成立 → 退件 `work.update_not_backlog`。

        **`validation_layers` 改動仍走既有層守衛**（`_guard_validation_layers`），
        不複製一份判準。

        **理由必填**（退件 `work.update_reason_missing`）；改完 `version` 加一，
        `journal` 記 `work.updated`（含改前改後與理由）。
        """
        allowed = ("title", "content", "expected_outputs", "validation_layers")
        work_id = str(work_id or "").strip()
        reason = str(reason or "").strip()
        if not work_id:
            raise ValueError("work_id 不能空白")
        if not reason:
            raise ValueError("%s：修改工單必須說明為什麼改——"
                             "理由會寫進 journal（改前改後＋理由），"
                             "事後查得到是誰改的、為什麼改。"
                             % workflow.GAP_WORK_UPDATE_REASON_MISSING)
        changes = dict(fields or {})
        forbidden = sorted(k for k in changes if k not in allowed)
        if forbidden:
            raise ValueError("%s：只能改 %s 這幾欄（收到 %s）——"
                             "已發出的工單本來就不該偷改內容，"
                             "要改範圍就照需求變了開新單。"
                             % (workflow.GAP_WORK_UPDATE_FIELD_FORBIDDEN,
                                "／".join(allowed), "、".join(forbidden)))
        with store.tx(self.conn):
            work = store.fetch_work(self.conn, work_id)
            if work is None:
                raise ValueError("找不到工單 %s" % work_id)
            if work["state"] != workflow.BACKLOG or work["superseded_by"]:
                raise ValueError("%s：只有**待辦**工單能原地改"
                                 "（這張是 %s%s）——已派工或已結案的工單"
                                 "改內容＝偷偷改規格。"
                                 % (workflow.GAP_WORK_UPDATE_NOT_BACKLOG,
                                    work["state"],
                                    "、已被取代" if work["superseded_by"] else ""))
            open_task = self.conn.execute(
                "SELECT id FROM tasks WHERE work_id = ? AND status = 'open' LIMIT 1",
                (work_id,)).fetchone()
            if open_task:
                raise ValueError("%s：這張工單已經有開著的派工（%s）——"
                                 "已發出去的工單不准原地改。"
                                 % (workflow.GAP_WORK_UPDATE_NOT_BACKLOG,
                                    open_task["id"]))
            before = {
                "title": work["title"],
                "content": work["content"],
                "expected_outputs": work["expected_outputs"],
                "validation_layers": work["validation_layers"],
            }
            after = dict(before)
            if "title" in changes:
                after["title"] = str(changes["title"] or "")
            if "content" in changes:
                after["content"] = str(changes["content"] or "")
            if "expected_outputs" in changes:
                outputs = changes["expected_outputs"]
                if not isinstance(outputs, list):
                    raise ValueError("expected_outputs 必須是陣列")
                after["expected_outputs"] = json.dumps(outputs, ensure_ascii=False)
            if "validation_layers" in changes:
                requirement = self.conn.execute(
                    store.SQL_REQUIREMENT_BY_ID, (work["requirement_id"],)).fetchone()
                try:
                    ownership = json.loads(work["layer_ownership"] or "{}")
                except (TypeError, ValueError):
                    ownership = {}
                # **既有層守衛**（不要複製一份判準）。
                layers, ownership = self._guard_validation_layers(
                    requirement, changes["validation_layers"], ownership)
                after["validation_layers"] = json.dumps(layers, ensure_ascii=False)
                after["layer_ownership"] = json.dumps(ownership, ensure_ascii=False)
            self.conn.execute(
                "UPDATE works SET title = ?, content = ?, expected_outputs = ?,"
                " validation_layers = ?, layer_ownership = ?, version = version + 1,"
                " updated_at = ? WHERE id = ?",
                (after["title"], after["content"], after["expected_outputs"],
                 after["validation_layers"], after.get("layer_ownership",
                                                      work["layer_ownership"]),
                 store.now(), work_id))
            store.journal(self.conn, "work.updated", work_id, session_id=session_id,
                          detail={"before": before, "after": after, "reason": reason})
        row = store.fetch_work(self.conn, work_id)
        return {"work_id": work_id, "version": int(row["version"]) if row else 1,
                "before": before, "after": after, "reason": reason}

    def _guard_validation_layers(self, requirement: Any,
                                 validation_layers: Optional[List[str]],
                                 layer_ownership: Optional[Dict[str, str]]
                                 ) -> Tuple[List[str], Dict[str, str]]:
        """**驗證層級守衛**（2026-12-02 DEC-022）→ 回 `(本單的層, 層歸屬表)`。

        **這是「能限死就限死」的地方**：spec 說「層級是需求的一部分，
        不是 PLANNER 切單時能自己決定的細節」——所以這裡**不是提示詞提醒，
        是程式擋**。擋不住才會漏到「驗收 PASS 但上線即壞」。

        **三條規則**：
        1. **本單必須宣告層級**，且必須是**需求宣告層級的子集**
           ——不能驗需求沒宣告的東西（那是自己加戲）。
        2. **需求宣告、但本單不驗的層，必須指明歸屬哪張單**
           ——沒歸屬＝責任真空（「上游說成功、下游沒動作」）。
        3. 歸屬的層必須是需求宣告過的層（不能亂指）。

        **舊需求（宣告為空）怎麼辦**：**不擋**。
        引擎升版前確認的需求沒有層級欄位 → 硬擋等於擋掉所有既有流程。
        但**新草稿**（走 `fbflow_requirement_draft`）一律要宣告 → 新流程全部有層級。
        """
        try:
            required_layers = workflow.normalize_layers(
                json.loads(requirement["validation_layers"] or "[]"))
        except (TypeError, ValueError):
            required_layers = []
        # **舊需求沒有層級 → 不擋**（見 docstring）。
        if not required_layers:
            return [], {}

        problem = workflow.layer_input_problem(validation_layers)
        if problem:
            raise ValueError(
                "%s（需求 %s 宣告要驗 %s）"
                % (problem, requirement["id"],
                   workflow.layer_names(required_layers)))
        work_layers = workflow.normalize_layers(validation_layers)

        outside = [l for l in work_layers if l not in required_layers]
        if outside:
            raise ValueError(
                "這張單要驗 %s 層，但需求 %s 只宣告 %s 層——"
                "不能驗需求沒宣告的層（層級屬於需求，不在切單時自決）"
                % (workflow.layer_names(outside),
                   requirement["id"],
                   workflow.layer_names(required_layers)))

        ownership: Dict[str, str] = {}
        if not isinstance(layer_ownership or {}, dict):
            raise TypeError("layer_ownership 必須是「層 → 工單 ID」的物件")
        for layer, owner in (layer_ownership or {}).items():
            if layer not in required_layers:
                raise ValueError(
                    "layer_ownership 指了 %s 層，但需求 %s 只宣告 %s 層"
                    % (layer, requirement["id"],
                       workflow.layer_names(required_layers)))
            if not isinstance(owner, str) or not owner.strip():
                raise ValueError("layer_ownership 的 %s 層必須指明歸屬哪張工單" % layer)
            ownership[layer] = owner.strip()

        # **需求宣告的每一層都要有歸屬方**——本單自己驗的算一種。
        # **同需求其他工單已宣告的層也算**（拆單是多張單一起cover一條需求的）。
        covered = set(work_layers) | set(ownership)
        for row in self.conn.execute(
                "SELECT validation_layers FROM works WHERE requirement_id=?"
                " AND COALESCE(superseded_by,'')=''", (requirement["id"],)).fetchall():
            try:
                covered.update(workflow.normalize_layers(
                    json.loads(row["validation_layers"] or "[]")))
            except (TypeError, ValueError):
                pass
        uncovered = [l for l in required_layers if l not in covered]
        if uncovered:
            raise ValueError(
                "需求 %s 宣告要驗 %s 層，但沒有人負責——"
                "每一層都要有歸屬方：這張單驗它，或用 layer_ownership 指明哪張單驗"
                "（沒有歸屬＝責任真空：上游說成功、下游沒動作，沒人發現）"
                % (requirement["id"],
                   workflow.layer_names(uncovered)))
        return work_layers, ownership

    def _cancel_stale_project_review(self, work_id: str) -> List[str]:
        """收掉還開著的「專案結案檢視」單（前提已不成立：專案又有新工單）。"""
        cancelled: List[str] = []
        with store.tx(self.conn):
            stale = [r["id"] for r in self.conn.execute(
                store.SQL_TASK_IDS_OPEN_BY_STAGE,
                (workflow.STAGE_PROJECT_REVIEW,)).fetchall()]
            for task_id in stale:
                store.cancel_task(self.conn, task_id)
                store.journal(self.conn, "project_review.cancel", task_id,
                              actor="engine",
                              detail={"reason": "專案有了新工單 %s" % work_id,
                                      "stage": workflow.STAGE_PROJECT_REVIEW})
                cancelled.append(task_id)
            # **專案審查停在「等人裁決」→ 開了新工單就要重開一輪**（2026-12-17 修）。
            #
            # live 實測：PRJ-CWBMGC 在 2026-12-15 19:44 停在 `awaiting_human`
            # （問人三件事），使用者裁決後開了 W-039 → W-039 已結案。
            # 但 `project_reviews.state` 一直停在 `awaiting_human`
            # → `_maybe_review_project` 直接 return → **專案永遠結不了案**，
            # 而且畫面上看不出任何異狀。
            #
            # 為什麼開新工單就能重開：那張檢視單的**前提**是「所有工單都結案了」，
            # 現在有新工單 → 前提不成立（跟上面收掉檢視單是同一個理由）。
            # 人既然用「開新工單」表達了新的局面 → 舊的裁決問題交給下一輪審視重問。
            row = self.conn.execute(
                store.SQL_PROJECT_REVIEW_STATE_BY_ID,
                (project.review_id(self.conn),)).fetchone()
            if row is not None and row["state"] == workflow.PR_AWAITING:
                self.conn.execute(
                    store.SQL_PROJECT_REVIEW_SET_STATE,
                    (workflow.PR_REOPENED, store.now(), project.review_id(self.conn)))
                store.journal(self.conn, "project_review.reopen", project.review_id(self.conn),
                              actor="engine",
                              detail={"reason": "專案有了新工單 %s → 原「等人裁決」的前提已變，"
                                                "重開一輪專案審視" % work_id})
        return cancelled

    def _cancel_project_review_task(self, reason: str) -> List[str]:
        """收掉開著的「專案結案檢視」棒（前提不成立）。"""
        cancelled: List[str] = []
        with store.tx(self.conn):
            for row in self.conn.execute(
                    store.SQL_TASK_IDS_OPEN_BY_STAGE,
                    (workflow.STAGE_PROJECT_REVIEW,)).fetchall():
                task_id = row["id"]
                store.cancel_task(self.conn, task_id)
                store.journal(self.conn, "project_review.cancel", task_id, actor="engine",
                              detail={"reason": reason, "stage": workflow.STAGE_PROJECT_REVIEW})
                cancelled.append(task_id)
        return cancelled

    def supersede_work(self, work_id: str, replacement_work_ids: List[str],
                       reason: str, session_id: str = "",
                       contract_dependents_ack: Optional[List[Any]] = None,
                       layer_reassign: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """**把一張已發出的工單標成「已被取代」**——需求變了或做法要改。

        **已發出的工單不改內容、不改狀態**（使用者裁決 2026-11-25：
        改已發出的工單太麻煩，改成「照新需求開新工單」）。
        這裡只做三件事：

        1. **標記**：寫下被哪些新工單取代、為什麼（內容與狀態不動）。
        2. **停工**：取消這張單開著的 task——角色不該再做一張已作廢的單。
        3. **退場**：之後不再被派工；交件也會被擋（訊息說明為什麼）。

        `replacement_work_ids`＝**新開的工單**（必須存在、不能已結案、
        不能自己已被取代——取代鏈只留一層）。

        **版本號不動**：bump 會讓還在施工的角色收到看不懂的
        `TASK-STALE`；交件路徑另有專門的「已被取代」訊息。

        **4.3a 純取消**：`replacement_work_ids` **可以給空陣列** →
        語意是「這張單不需要了，直接取消」。理由必填
        （缺口代碼 `work.cancel_reason_missing`）→ 理由寫進正本
        （`supersede_reason`）。**其餘效果同取代**：取消開著的派工、
        不再派工、交件被擋。
        → 為什麼要這一條：取代強制至少一張取代者，不需要的單只能開假單；
        假單會進流水線、走十狀態、污染覆蓋檢查。

        **4.4a 契約依賴**：取代／取消前掃全部未結案工單的 `contract_on`
        → 找到指向本單的 → **不直接擋**，但要求交件帶
        `contract_dependents_ack`（逐一列出下游編號並附處理說明）→
        缺列或缺說明 → 退件 `work.contract_dependent_unacked`。
        理由：契約依賴本來就允許先行施工，硬擋會破壞契約先行的用途；
        但**不准靜默漂移**（下游照舊契約施工、引擎不警告）。

        **4.4b 層歸屬**：取代／取消前掃全部未結案工單的 `layer_ownership`
        → 找到指向本單的 → 取代者要嘛宣告驗同一層，要嘛用
        `layer_reassign` 指新的歸屬工單 → 都不滿足 → 退件
        `work.layer_owner_missing`。取代完成後**立刻重跑層覆蓋檢查**
        → 不過 → 整筆取代退回（`layer.uncovered`）。
        """
        work_id = str(work_id or "").strip()
        reason = str(reason or "").strip()
        replacements = [str(x).strip() for x in (replacement_work_ids or [])
                        if str(x).strip()]
        if not work_id:
            raise ValueError("work_id 不能空白")
        if not reason:
            if not replacements:
                # **4.3a 純取消也要理由**——取消是裁決，不是消失。
                raise ValueError(
                    "%s：純取消（不指定取代者）必須說明為什麼取消——"
                    "理由會寫進正本（supersede_reason），事後查得到。"
                    % workflow.GAP_WORK_CANCEL_REASON_MISSING)
            raise ValueError("必須說明為什麼被取代（需求變了／做法變了）")

        with store.tx(self.conn):
            work = store.fetch_work(self.conn, work_id)
            if work is None:
                raise ValueError("找不到工單 %s" % work_id)
            if work["state"] == workflow.CLOSED:
                raise ValueError("工單 %s 已結案——結案是歷史，不能被取代" % work_id)
            if work["superseded_by"]:
                raise ValueError("工單 %s 已經被取代了（%s）"
                                 % (work_id, work["superseded_by"]))
            dependent = self.conn.execute(
                "SELECT w.id FROM works w, json_each(w.depends_on) d WHERE d.value=?"
                " AND COALESCE(w.superseded_by,'')='' AND w.state<>? LIMIT 1",
                (work_id, workflow.CLOSED)).fetchone()
            if dependent:
                raise ValueError("請先替換仍依賴此前置工單的工單：" + dependent["id"])
            for rid in replacements:
                if rid == work_id:
                    raise ValueError("工單不能取代自己")
                row = store.fetch_work(self.conn, rid)
                if row is None:
                    raise ValueError("找不到取代者工單 %s" % rid)
                if row["state"] == workflow.CLOSED:
                    raise ValueError("取代者 %s 已結案，不能當取代者" % rid)
                if row["superseded_by"]:
                    raise ValueError("取代者 %s 本身已被取代——取代鏈只留一層" % rid)

            # **4.4a 契約依賴的下游**（規劃 §4.4a）→ 必須被明示承認。
            contract_dependents = self._contract_dependents_of(work_id)
            ack_rows = self._check_contract_dependents_ack(
                contract_dependents, contract_dependents_ack)
            # **4.4b 層歸屬**（規劃 §4.4b）→ 取代／取消後要有人接手。
            layer_owners = self._layer_owners_of(work_id)
            reassigned = self._check_layer_reassign(layer_owners, replacements,
                                                     layer_reassign)

            cancelled = store.cancel_tasks_of_work(self.conn, work_id)
            self.conn.execute(
                "UPDATE works SET superseded_by = ?, supersede_reason = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(replacements, ensure_ascii=False), reason,
                 store.now(), work_id))
            store.journal(self.conn, "work.supersede", work_id, session_id=session_id,
                          detail={"replaced_by": replacements, "reason": reason,
                                  "cancelled_tasks": cancelled,
                                  # **純取消**：取代者是空的 → 語意是「取消」。
                                  "cancelled": not replacements,
                                  # **4.4a 承認紀錄寫進取代紀錄**。
                                  "contract_dependents_ack": ack_rows,
                                  # **4.4b 層歸屬的新接手者**。
                                  "layer_reassign": reassigned})
            # **10.6b：工單被取代／取消 → 自動記一列**
            # （查不到階段的岔路 → `stage` 留空，場合寫在 `decision` 裡）。
            workflow.log_auto_decision(
                self.conn, {"id": work_id}, "",
                "工單被取消" if not replacements else "工單被取代",
                "取代者：%s；理由：%s"
                % ("、".join(replacements) if replacements else "（無＝取消）", reason))
            # **層歸屬轉移**（規劃 §4.4b）：原本把某一層歸屬給本單的那些工單
            # → 改指新的接手者（取代者宣告的那一層，或 `layer_reassign` 指的那張）。
            # 不轉移 → 取代完那一層就沒有歸屬方 → 責任真空。
            if reassigned:
                for row in self.conn.execute(
                        "SELECT id, layer_ownership FROM works"
                        " WHERE state <> ? AND COALESCE(superseded_by,'') = ''"
                        " AND COALESCE(layer_ownership,'{}') <> '{}'",
                        (workflow.CLOSED,)).fetchall():
                    try:
                        ownership = json.loads(row["layer_ownership"] or "{}")
                    except (TypeError, ValueError):
                        continue
                    changed = False
                    for layer, owner in list(ownership.items()):
                        if owner == work_id and layer in reassigned:
                            ownership[layer] = reassigned[layer]
                            changed = True
                    if changed:
                        self.conn.execute(
                            "UPDATE works SET layer_ownership = ?, updated_at = ?"
                            " WHERE id = ?",
                            (json.dumps(ownership, ensure_ascii=False),
                             store.now(), row["id"]))
            # **取代／取消完成後立刻重跑層覆蓋檢查**（規劃 §4.4b）
            # → 沒有歸屬＝責任真空 → 整筆取代退回（交易會回滾）。
            try:
                self._guard_layer_coverage()
            except ValueError as exc:
                raise ValueError("%s：%s"
                                 % (workflow.GAP_LAYER_UNCOVERED, exc)) from exc
        return {"work_id": work_id, "superseded_by": replacements, "reason": reason,
                "cancelled_tasks": cancelled,
                "cancelled": not replacements,
                "contract_dependents_ack": ack_rows,
                "layer_reassign": reassigned}

    def _contract_dependents_of(self, work_id: str) -> List[str]:
        """**契約依賴這張單的下游工單**（未結案、未被取代）。

        契約先行（DUMMY）本來就允許下游先開工 → 取代時**不擋**，
        但要找出來讓交件者明示承認（規劃 §4.4a）。
        """
        out: List[str] = []
        for row in self.conn.execute(
                "SELECT id, contract_on FROM works"
                " WHERE state <> ? AND COALESCE(superseded_by,'') = ''"
                " AND COALESCE(contract_on,'{}') <> '{}'",
                (workflow.CLOSED,)).fetchall():
            try:
                contract = json.loads(row["contract_on"] or "{}")
            except (TypeError, ValueError):
                continue
            if work_id in (contract or {}):
                out.append(row["id"])
        return out

    def _check_contract_dependents_ack(self, dependents: List[str],
                                       ack: Optional[List[Any]]) -> List[Dict[str, str]]:
        """**契約依賴必須被明示承認**（規劃 §4.4a）。

        `ack` ＝ 每筆 `{"work_id": ..., "note": "處理說明"}`；
        少了編號或少了說明 → 退件並指名漏了哪幾張。
        """
        if not dependents:
            return []
        given: Dict[str, str] = {}
        for item in (ack or []):
            if isinstance(item, dict):
                wid = str(item.get("work_id") or "").strip()
                note = str(item.get("note") or "").strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                wid = str(item[0]).strip()
                note = str(item[1]).strip()
            else:
                continue
            if wid:
                given[wid] = note
        missing = [d for d in dependents if d not in given]
        no_note = [d for d in dependents if d in given and not given[d]]
        if missing or no_note:
            raise ValueError(
                "%s：這些工單的契約依賴指向本單（取代／取消它們的前置）：%s——"
                "契約依賴可以先行施工，但**不准靜默漂移**："
                "交件帶 contract_dependents_ack（每筆 {work_id, note}，"
                "note 寫清楚下游怎麼處理）逐一承認。"
                % (workflow.GAP_WORK_CONTRACT_DEPENDENT_UNACKED,
                   "、".join(missing + no_note)))
        return [{"work_id": d, "note": given[d]} for d in dependents]

    def _layer_owners_of(self, work_id: str) -> List[Tuple[str, str]]:
        """**層歸屬指向這張單的地方** → 逐筆 `(層名, 歸屬方工單 id)`。"""
        out: List[Tuple[str, str]] = []
        for row in self.conn.execute(
                "SELECT id, layer_ownership FROM works"
                " WHERE state <> ? AND COALESCE(superseded_by,'') = ''",
                (workflow.CLOSED,)).fetchall():
            try:
                ownership = json.loads(row["layer_ownership"] or "{}")
            except (TypeError, ValueError):
                continue
            for layer, owner in (ownership or {}).items():
                if owner == work_id:
                    out.append((layer, row["id"]))
        return out

    def _check_layer_reassign(self, owners: List[Tuple[str, str]],
                              replacements: List[str],
                              layer_reassign: Optional[Dict[str, str]]
                              ) -> Dict[str, str]:
        """**層歸屬要有人接手**（規劃 §4.4b）。

        接手的方式兩種：取代者自己宣告驗那一層、或 `layer_reassign`
        指一張**存在、未結案、宣告了那一層**的新歸屬工單。
        """
        result: Dict[str, str] = {}
        for layer, _owner_work in owners:
            for rid in replacements:
                layers = self._work_layers_of(rid)
                if layer in layers:
                    result[layer] = rid
                    break
            if layer in result:
                continue
            new_owner = str((layer_reassign or {}).get(layer) or "").strip()
            if not new_owner:
                continue
            row = store.fetch_work(self.conn, new_owner)
            if row is None or row["state"] == workflow.CLOSED or row["superseded_by"]:
                continue
            if layer in self._work_layers_of(new_owner):
                result[layer] = new_owner
        missing = [layer for layer, _ in owners if layer not in result]
        if missing:
            raise ValueError(
                "%s：層 %s 的歸屬指向本單——取代／取消它之前要有人接手："
                "要嘛取代者宣告驗這一層，要嘛用 layer_reassign 指一張"
                "存在、未結案、宣告了這一層的新歸屬工單。"
                % (workflow.GAP_WORK_LAYER_OWNER_MISSING,
                   workflow.layer_names(missing)))
        return result

    def _work_layers_of(self, work_id: str) -> List[str]:
        """一張工單宣告驗哪幾層。"""
        row = self.conn.execute(
            "SELECT validation_layers FROM works WHERE id = ?", (work_id,)).fetchone()
        if row is None:
            return []
        try:
            return workflow.normalize_layers(
                json.loads(row["validation_layers"] or "[]"))
        except (TypeError, ValueError):
            return []

    def create_issue(self, work_id: str, initiator_session: str, initiator_role: str,
                      trigger_kind: str, problem: str, location: str, tried: str,
                      impact: str, question: str,
                      completion_criteria: str = "") -> str:
        """建立 ISSUE（狀態 `raised`）。

        `completion_criteria`＝**ISSUE 完成要求**（spec 的 ISSUE 單模板）：
        達成什麼效果才算解決。
        """
        with store.tx(self.conn):
            issue_id = store.next_id(self.conn, "issues", "IS", 3)
            self.conn.execute(
                "INSERT INTO issues(id, work_id, initiator_session, initiator_role, state,"
                " trigger_kind, problem, location, tried, impact, question,"
                " completion_criteria, linked_work_ids,"
                " payload, version, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                (issue_id, work_id or None, initiator_session, initiator_role,
                 workflow.ISSUE_RAISED, trigger_kind, problem, location, tried, impact,
                 question, completion_criteria or None, "[]", "{}", store.now(), store.now()))
            store.journal(self.conn, "issue.create", issue_id,
                          detail={"work_id": work_id, "trigger_kind": trigger_kind})
        return issue_id

    def _host_agent_of(self, session_id: str) -> str:
        """宿主說這個終端跑的是哪個 agent（`claude`／`opencode`…）。

        **只有宿主終端（`term_…`）查得到**；查不到就回 ""（不要猜）。
        """
        if not session_id or not platform.is_host_handle(session_id):
            return ""
        for row in self._host_sessions():
            if str(row.get("handle") or "") == session_id:
                return str(row.get("agent_identity") or "").strip().lower()
        return ""

    def bind_role(self, role: str, short_name: str, session_id: str,
                  agent: str = "opencode", project_code: str = "",
                  workdir: str = "") -> Dict[str, Any]:
        """把一個**角色席位**認領給某個 session。

        流程（管理員先確認簡稱，Session 只認領既有席位）：
        1. 人類先建席位：`fbf.py role add --role PLANNER --short-name P1`
           → `roles` 表一列，`session_id` 為 NULL（席位空著）。
        2. session 呼叫 `fbflow_register` → 這裡把席位綁到它的 session id。

        **空席位不能被亂認領**：席位必須先由人類建好，否則任何 session
        都能自稱 PLANNER。席位已被別的 session 綁走 → 拒絕。
        """
        role = (role or "").strip().upper()
        short_name = (short_name or "").strip()
        session_id = (session_id or "").strip()
        if not role or not short_name or not session_id:
            return {"ok": False, "code": "CONTENT-MISSING",
                    "message": "角色、簡稱、session id 都要有"}
        with store.tx(self.conn):
            row = self.conn.execute(
                store.SQL_ROLE_BY_ROLE_AND_NAME,
                (role, short_name)).fetchone()
            if row is None:
                return {"ok": False, "code": "ROLE-SLOT-NOT-FOUND",
                        "message": "沒有這個角色席位：%s／%s（請先讓管理員用 "
                                   "`fbf.py role add` 建起來）" % (role, short_name)}
            if row["session_id"] and row["session_id"] != session_id:
                return {"ok": False, "code": "ROLE-SLOT-TAKEN",
                        "message": "這個席位已經被 session %s 認領，無法搶走。"
                                   "若那個 session 已經中斷（機器重開、程式崩了），"
                                   "請讓人跑 `fbf.py role release --role %s "
                                   "--short-name %s` 釋放席位，再用新的 session 認領。"
                                   % (row["session_id"], role, short_name)}
            # **席位是宿主終端 → agent 由宿主說了算**（2026-11-27）。
            #
            # session **自報**的 agent 可能是錯的：實測宿主終端裡的 Claude Code
            # 終端自報成 `opencode` → 引擎拿錯的通道去查它的對話紀錄 →
            # 收合紀錄永遠讀不到 → 每次都以為「沒收過」→ 每 30 分鐘重複問一次。
            # **宿主知道那個終端跑的是什麼** → 聽它的。
            host_agent = self._host_agent_of(session_id)
            if host_agent:
                agent = host_agent
            self.conn.execute(
                "UPDATE roles SET session_id = ?, agent = ?, status = 'active',"
                " project_code = ?, workdir = COALESCE(NULLIF(workdir,''), ?),"
                " engine_version = ?, updated_at = ? WHERE role = ? AND short_name = ?",
                (session_id, agent or "opencode", project_code or "", workdir or "",
                 ENGINE_VERSION, store.now(), role, short_name))
            store.journal(self.conn, "role.bind", "%s/%s" % (role, short_name),
                          session_id=session_id,
                          detail={"project_code": project_code,
                                  "agent": agent or "opencode",
                                  "agent_source": "host" if host_agent else "self",
                                  "engine_version": ENGINE_VERSION})
        # 把 tab 標題設成席位名，重啟後才有東西可以對位（失敗不影響綁定）。
        if platform.is_host_handle(session_id):
            platform.rename_host_session(session_id,
                                         self._seat_title(role, short_name))
        return {"ok": True, "role": role, "short_name": short_name,
                "session_id": session_id, "project_code": project_code}

    def session_engine_status(self, session_id: str) -> Dict[str, Any]:
        """**這個 session 連的引擎是不是舊版？**

        **為什麼需要**：session 的 MCP server 是**它啟動時那一版**的程式碼。
        改了引擎之後，還活著的 session 仍是舊版 → **新的 MCP 工具它看不到、
        也用不了**（實測 2026-11-26：改了引擎，session 是前天開的 →
        `fbflow_report_post_close` 根本不存在，結案後的改善詢問提示詞送到了，
        PLANNER 卻回報不了）。

        **怎麼判**：`roles.engine_version` 記的是**最近一次聽到這個 session
        說話時**的引擎版本（由 `note_session_engine_version` 寫入）。
        引擎升級了 → 那個 session 手上的 server 還是舊版 → 它說話時報的
        還是舊版號 → 需要重連。

        **為什麼是「最近一次說話」而不是「認領席位時」**（2026-11-26 實測）：
        認領席位時記版本有兩個致命問題——
        1. **重連後不會更新**：session 重連（MCP server 換成新程式碼）不會
           重新認領席位 → 席位上留的還是舊版號 → 引擎會**永遠**誤判它落後
           → 一直催重連，而它早就重連完了。
        2. **放過最該提醒的那批**：版本欄位是這一版才加的 → 之前綁定的
           session 記的是空值 → 判成「不落後」→ **正好漏掉最舊的那幾個**。

        → 改成由**正在服務的 MCP server 每次被呼叫時**回報自己的版本
        （`mcp_server` → `note_session_engine_version`）：
        舊 server 回報舊版號 → 判落後 → 提醒重連；
        重連後新 server 回報新版號 → 不再提醒。**自我修正，不需要人介入**。

        **重連只能由人做**（2026-11-26 實測）：引擎可以把
        `/mcp reconnect fbf-engine` 送進宿主終端，但那會走 bracketed paste
        → **斜線指令不會被當指令執行**（PID 不變，實測過）。
        宿主 CLI 也沒有「重連 MCP」的子指令。
        → 所以引擎的責任是**把這件事講清楚**，讓 session 裡的 agent 轉告人。
        """
        row = self.conn.execute(
            store.SQL_ROLE_ENGINE_VERSION_BY_SESSION,
            (session_id,)).fetchone()
        if row is None:
            # 還沒認領席位 → 用「未知」而不是「舊版」（它可能根本沒連上）。
            return {"engine_version": None, "current_engine_version": ENGINE_VERSION,
                    "stale": False, "hint": ""}
        seen = (row["engine_version"] or "").strip()
        # **沒有版本號＝從沒回報過**（版本欄位是 2026-11-26 才加的，
        # 之前綁定的 session 記的是空值）→ **那正是最舊的那批**，
        # 不能因為「讀不到版本」就說它不落後。
        # 判定：只要**說得出版本**且跟現在不同 → 落後。
        # 說不出（沒綁席位／還沒說過話）→ 不催（可能根本沒連上）。
        stale = bool(seen) and seen != ENGINE_VERSION
        hint = ""
        if stale:
            # **要短**（2026-11-26）：這段會被塞進派工提示詞，而提示詞有
            # 字數上限；落後的 session 每一次派工都會多帶這一段。
            # 重連只能由人做（bracketed paste 擋掉斜線指令），所以要講清楚
            # 「請**人**執行」——agent 自己做不到。
            hint = ("⚠ 引擎已升版（你的 %s → 現在 %s）：MCP 工具清單可能是舊的，"
                    "請人執行 `/mcp reconnect fbf-engine`（你無法自己重連）。"
                    % (seen, ENGINE_VERSION))
        return {"engine_version": seen or None,
                "current_engine_version": ENGINE_VERSION,
                "stale": stale, "hint": hint}

    def note_session_engine_version(self, session_id: str) -> None:
        """**記下「這個 session 剛才說話時用的是哪一版引擎」**。

        **為什麼要在「說話時」記**（2026-11-26 實測發現的兩個坑）：
        - 認領席位時記 → **重連後不會更新**（重連不重新認領席位）
          → 引擎會永遠誤判它落後 → 一直催重連，而它早就重連完了。
        - 版本欄位是這一版才加的 → **之前綁定的 session 記的是空值**
          → 判成「不落後」→ 正好放過最舊、最需要提醒的那幾個。

        **由正在服務的 MCP server 呼叫**（`mcp_server.call_tool`）——
        它報的就是**自己這一份程式碼**的版本，最準。
        → 舊 server 報舊版號 → 判落後 → 提醒重連；
        → 重連後新 server 報新版號 → 不再提醒。**自我修正**。

        **寫入要輕**：每個工具呼叫都會走到這裡 → 不能每次都開交易。
        所以先讀後寫、只在**不一樣**時才寫。
        """
        if not session_id:
            return
        row = self.conn.execute(
            store.SQL_ROLE_ENGINE_VERSION_BY_SESSION,
            (session_id,)).fetchone()
        if row is None:
            return
        if (row["engine_version"] or "").strip() == ENGINE_VERSION:
            return                      # 已經是同一版 → 不用寫
        try:
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE roles SET engine_version = ? WHERE session_id = ?",
                    (ENGINE_VERSION, session_id))
        except sqlite3.DatabaseError:
            # **寫入失敗不該擋住工具呼叫**——版本記錄只是提醒用的線索。
            pass

    # ------------------------------------------------------------ 提交

    def _stage_of_task(self, task_id: str, stage: str) -> str:
        """這一棒是什麼？

        **提示詞不帶工作狀態**（spec 第 70 行），所以角色可能不知道 stage；
        留空就**依 task_id 從任務表查出來**——task 本身就是「這一棒」，
        不需要另外問角色。帶錯 stage 的機會因此少一個。
        """
        if stage:
            return stage
        row = self.conn.execute("SELECT stage FROM tasks WHERE id = ?",
                                (task_id,)).fetchone()
        return (row["stage"] if row else "") or ""

    def _submit(self, kind: str, task_id: str, target_id: str, expected_version: int,
                session_id: str, stage: str, payload: Dict[str, Any],
                message_id: str = "") -> Dict[str, Any]:
        """寫一筆 submission（**不改狀態**）——工單與 ISSUE 共用同一條。

        同一組 (task_id, session_id, stage, expected_version) 重送 →
        回傳原本的 submission ID（冪等）。

        `stage` 可以留空 → 依 `task_id` 查出這一棒（提示詞不帶狀態）。

        `kind` 只決定兩件事：掛在 `work_id` 還是 `issue_id`、
        以及 journal 要不要多記 `expected_version`（工單有、ISSUE 沒有）。
        """
        stage = self._stage_of_task(task_id, stage)
        if not stage:
            raise ValueError("查不到 task %s 的 stage，請帶 stage 或確認 task_id" % task_id)
        with store.tx(self.conn):
            existing = self.conn.execute(
                "SELECT * FROM submissions WHERE task_id = ? AND session_id = ?"
                " AND stage = ? AND expected_version = ?",
                (task_id, session_id, stage, int(expected_version))).fetchone()
            if existing is not None:
                return {"submission_id": existing["id"], "status": existing["status"],
                        "idempotent": True,
                        "gaps": json.loads(existing["gaps"] or "[]")}
            submission_id = store.next_id(self.conn, "submissions", "S", 6)
            is_work = kind == "work"
            self.conn.execute(
                "INSERT INTO submissions(id, task_id, work_id, issue_id, expected_version,"
                " session_id, stage, payload, message_id, status, gaps, project_code,"
                " created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (submission_id, task_id, target_id if is_work else None,
                 None if is_work else target_id, int(expected_version), session_id,
                 stage, json.dumps(payload or {}, ensure_ascii=False), message_id,
                 SUB_PENDING, "[]", project.current_code(self.conn),
                 store.now(), store.now()))
            detail: Dict[str, Any] = {"task_id": task_id, "stage": stage}
            if is_work:
                detail["expected_version"] = expected_version
            store.journal(self.conn, "submission.create", submission_id,
                          session_id=session_id, detail=detail)
            return {"submission_id": submission_id, "status": SUB_PENDING,
                    "idempotent": False, "gaps": []}

    def submit_work(self, task_id: str, work_id: str, expected_version: int,
                    session_id: str, stage: str, payload: Dict[str, Any],
                    message_id: str = "") -> Dict[str, Any]:
        """session 交件（工單）。**這裡只寫 submission，不改狀態。**"""
        return self._submit("work", task_id, work_id, expected_version, session_id,
                            stage, payload, message_id)

    def submit_issue(self, task_id: str, issue_id: str, expected_version: int,
                     session_id: str, stage: str, payload: Dict[str, Any],
                     message_id: str = "") -> Dict[str, Any]:
        """session 交件（ISSUE）。**這裡只寫 submission，不改狀態。**"""
        return self._submit("issue", task_id, issue_id, expected_version, session_id,
                            stage, payload, message_id)

    # ------------------------------------------------------------ tick

    def tick(self) -> Dict[str, Any]:
        """一趟協調。回傳這一趟做了什麼（給 CLI 與測試看）。"""
        report: Dict[str, Any] = {"applied": [], "stale": [], "unverified": [],
                                  "expired": [], "expired_capacity": [],
                                  "rejected": [], "dispatched": [],
                                  "deferred": [], "deferred_dispatch": [],
                                  "milestones": [], "awaiting": [],
                                  "project_reviews": [], "errors": [], "stuck": []}
        # **宿主終端快照每趟重掃**（終端會開關，handle 會變）。
        self._host_sessions_cache = None
        if not self.generation:
            if not self.acquire():
                report["errors"].append("lease-held-by-other")
                return report

        # host 裡現在開著的 session，都登入 roles 表（auto-enroll）——
        # 這樣 host 裡的 Claude Code / OpenCode session 都能當執行平台用。
        self._enroll_host_sessions()

        # **形式驗證錨點**（10.5b／10.5c）：**每趟 tick 開頭、派工之前**——
        # 先種下（第一次進這個專案時），再偵測過期（程式改了 → 檢查自動失效）。
        ensure_verification_checks(self.conn, self.root)
        refresh_verification_staleness(self.conn, self.root)

        # 0-0) **席位釋放請求**：session 敲門 → 引擎問人 → 人回覆 → 引擎才動席位。
        #      放在 auto-enroll 之後：核准時引擎會**直接綁給請求人**，
        #      不留空位（留空會被下一拍的自動認領搶走）。
        self._process_seat_release_requests(report)

        # 0) 專案啟動：GRILL → **設計決策回報** → DECOMPOSE（第 1 段是人類 join 三個席位）：
        #    沒已確認需求 → 派 GRILL（釐清＋複述＋問同意），**不建工單**；
        #    需求已確認 → 收掉 grill → 派「設計決策回報」
        #    （2026-12-29 使用者指示：把 PLANNER 訪談時想到、但需求裡沒寫的
        #      **品味與設計決策**交給人看，附上考慮過的其他選項）
        #    → 那一關完成，才派 DECOMPOSE（分解並建工單）。
        self._dispatch_grill(report)
        # **競賽（10.7）**：進行中的競賽 → 補派還沒派出去的候選；
        # 三名候選交齊 → 派評判棒（湊不到席位就等下一趟）。
        self._dispatch_arena(report)
        # **探路層（§3.5／§3.6）**：訪談說要地圖 → 建地圖 → 畫地圖棒 →
        # 前線派工 → 畢業迷霧棒 → 地圖清空。**排在拆單之前**——
        # 地圖還沒清空就不准拆單（§3.6a）。
        #
        # **建地圖排在「設計決策回報」之前**：需求一旦掛上地圖就不走那一關
        # （§3.5a：needs_map=true → 走地圖那一條路；needs_map=false → 照現行流程）。
        self._open_maps_for_needs_map()
        self._dispatch_design_notes(report)
        self._dispatch_chart_map(report)
        self._dispatch_map_frontier(report)
        self._dispatch_rechart(report)
        self._auto_clear_maps()
        self._dispatch_decompose(report)

        # 1) 候選提交：pending 與 unverified 都要看（unverified 是等回執）
        #    expired 是終態（回執等到期、已換新 task 重試）→ 不再重查。
        rows = self.conn.execute(
            "SELECT * FROM submissions WHERE status IN (?,?) ORDER BY created_at LIMIT ?",
            (SUB_PENDING, SUB_UNVERIFIED, MAX_SUBMISSIONS_PER_TICK)).fetchall()
        for row in rows:
            try:
                self._process_submission(dict(row), report)
            except sqlite3.DatabaseError:
                # **正本損毀**不是「這一筆失敗」——往上報，讓常駐迴圈停下來，
                # 不要埋在逐筆錯誤裡繼續往壞掉的正本寫。
                raise
            except _StaleSubmission:
                # 樂觀鎖沒中（套用前版本被改過）→ 交易已回滾 → 標 stale，
                # **不重試套用**（規格第 4 節）。
                with store.tx(self.conn):
                    self._mark_submission(row["id"], SUB_STALE, ["work.version_mismatch"])
                report["stale"].append(row["id"])
            except Exception as exc:  # noqa: BLE001  # 理由：單筆失敗不拖垮整趟
                report["errors"].append("%s: %s" % (row["id"], exc))
            # **中途續租約**：一趟 tick 可能包含大量平台 I/O（回執查核、送達查核），
            # 時間可能超過租約 TTL（30 秒）。不續約 → 另一個行程接手 →
            # 舊行程還在跑 → 雙寫入者。續不到就收手（舊的世代已不屬於我們）。
            if not self.renew():
                self.generation = 0
                report["errors"].append("lease-lost-mid-tick")
                return report

        # 1b) 「該關該填的沒填，就不離開那關」：來源欄位沒建過的單退回源頭。
        self._enforce_source_prerequisites(report)

        # 1c) **退件卻沒有重新派工**的舊 task → 收掉，讓這張單重新被派。
        self._heal_rejected_tasks(report)

        # 1d) **角色不回應** → 先喚醒（再推一把），逾時才收掉重派。
        self._wake_up_idle_roles(report)
        redispatched = self._expire_stalled_tasks(report)

        # 1d-1) **卡住偵測**（10.8c）：太久沒有副作用 → 標卡住、進待人類清單。
        # 排在**掉線偵測之後、派工之前**；掉線偵測剛重派過的單**跳過**
        # （同一張單不准被雙重處置）。
        self._detect_stuck_works(report, redispatched)

        # 1d-2) **全域喚醒**：沒有任何一棒開著、但單子還沒結案、
        # 而且所有席位都沒在動 → 喚醒所有席位（2026-12-15 使用者要求）。
        # 排在喚醒／逾時收掉之後 → 那兩套先有機會把局面救回來。
        self._global_wake_all_sessions(report)

        # 1e) **巡檢**：哪張單有問題 → 引擎自己說（journal＋報告）。
        self._run_health_check(report)

        # 2) 派工（里程碑順序）
        #
        # **投放偵測排在派工之前**（規格 5.4b）：資料放好了 → 票自動解決
        # → 補驗棒才有東西可派。偵測本身不占席位，只是把票的狀態更新掉。
        self._detect_input_drops(report)
        # **補驗棒**（規格 5.4c）：票解決了 → 引用它的條款要重驗一次。
        # 排在偵測之後（要有已解決的票才派得出來）。
        self._dispatch_reverify(report)
        #
        # **重規劃棒排在工單派工之前、訪談與拆單之後**（規格 §4.2a）：
        # 它排在這裡才看得到**本趟 tick 剛結案的工單**（交件是在上面第 1 步套用的）。
        # 它佔的是 PLANNER 席位 → 排在工單派工之前，
        # 才不會跟真正的驗收棒搶同一個席位（搶不到就等下一趟）。
        self._dispatch_replan(report)
        self._dispatch_pending(report)

        # 2b) ISSUE 派工（PLANNER 處理 → 關聯工單 → 發起者驗證／退回）
        self._dispatch_issues(report)

        # 2c) **產能諮詢**（2026-12-04 DEC-025）：席位閒著、單子卡在前置依賴
        # → **主動敲 PLANNER 的門，讓它去問人要不要多開席位**。
        # （光有巡檢報告不夠：journal 是給事後查的，當下沒有人看見。）
        #
        # **位置很重要：排在派工之後**（2026-12-04）。
        # 這一棒會**佔住 PLANNER 的席位**（它要去問人）→ 如果排在派工前面，
        # PLANNER 就先被諮詢棒占住 → **真正的驗收棒派不出去**。
        # 實測（守門測試 test_dependency_and_scoped_acceptance）：
        # 諮詢棒搶席位 → PLANNER 的 acceptance_design 棒找不到待辦。
        # → **先派正事，產能閒置才有餘裕去問。**
        self._dispatch_capacity_advisory(report)

        # 2d) **沒人回覆的產能諮詢自己過期**（2026-12-04 DEC-025）：
        # 諮詢棒不是「要交的活」→ 不會被逾時回收那條路徑收掉
        # → 要自己過期，否則它會永久擋住「再問一次」。
        self._expire_capacity_advisories(report)

        # 3) 里程碑檢視
        # 3-0) **每趟都重新檢查一次里程碑還能不能段末對照**（2026-12-17 修）。
        #
        # 原本 `_maybe_review_milestone()` 只在「一張工單剛結案」那一刻呼叫
        # → 那一刻若還有別的單沒結案（含**已被取代、狀態不會變**的單），
        # 里程碑就永遠停在 `open`，之後**再沒有人回頭看它**
        # → 段末對照棒永遠不派。
        #
        # live 實測 2026-12-17 07:50：MS-004 的單都做完了，
        # 但引擎改去派了**專案審視**棒（順序反了：段末對照還沒做就談專案結案）。
        for row in self.conn.execute(
                "SELECT id FROM milestones WHERE state = ?", (workflow.MS_OPEN,)).fetchall():
            self._maybe_review_milestone(row["id"])
        # **舊的、從來沒有任何工單的里程碑 → 自動收掉**（2026-12-24）。
        # 放在這裡（在段末對照之前）：空段會擋住後面的段，先清掉再談段末對照。
        self._void_empty_legacy_milestones(report)
        self._review_milestones(report)
        # 3-0b) **段末對照還沒做 → 先前搶跑的專案審視棒要收掉**（2026-12-17 修）。
        #
        # 專案審視的前提是「所有單都結案了、段末對照也做完了」。
        # 若段末對照還在進行中，先前那根專案審視棒的前提就不成立
        # → 收掉它（跟 `_cancel_stale_project_review` 同一個道理），
        # 段末對照做完後 `_maybe_review_project` 會重新派。
        if self.conn.execute(
                store.SQL_MILESTONE_COUNT_BY_STATE,
                (workflow.MS_REVIEWING,)).fetchone()["n"]:
            self._cancel_project_review_task(
                "還有里程碑在段末對照中 → 專案結案判定的前提不成立")

        # 3b) **專案結案檢視**（與里程碑無關）：
        #     所有單據都結案了 → 通知 PLANNER 對照產出與任務目標 → 判定結案。
        self._maybe_review_project(report)

        # 3b-1) **結案總清**（2026-12-31 完整規劃 7.5c）：
        #       結案判定通過 → 先派總清棒（清除錯誤示例）→ 總清完成才派復盤棒。
        #       沒有修錯誤工單也沒有殘留 → 不派（不要空轉）。
        self._maybe_dispatch_error_cleanup(report)

        # 3b-2) **結案後的改善詢問**（2026-11-26 使用者裁決）：
        #       專案判定結案 → 主動問一次要不要產生改善意見或新 SKILL。
        #       問完就結束（`post_close_reviews.state = answered`），不會反覆問。
        self._maybe_ask_post_close(report)

        # 3b-2-1) **規則審查棒**（2027-01-01 完整規劃 8.2a）：
        #         復盤完成、還有 `status='candidate'` 的候選 → 派棒給規劃者
        #         逐筆判定升級或否決。**沒有候選就不派**——不要空轉。
        self._maybe_dispatch_rule_review(report)

        # 3b-3) **功能地圖維護**（2026-12-31 完整規劃 10.4c）：
        #       結案後或距上次維護超過 30 天 → 觸發一次維護（兩波）。
        #       **排在 `_maybe_ask_post_close` 之後、`_flush_outbox` 之前**，
        #       不插進派工主流程搶席位。
        self._maybe_dispatch_feature_map_maintenance(report)
        self._dispatch_feature_map_wave2(report)

        # 3c) **上下文收合提醒**：沒有工作可以做的 session，
        #     離上一次 compact 已經有一段時間 → 叫它 /compact 收合上下文。
        #     放在派工之後 → 這一趟才剛被派到單的 session 不會被叫去 compact。
        self._nudge_compact(report)

        # 4) 送出 outbox（交易外）——**派工前再驗一次租約**：
        # outbox 派送不經過 `_lease_ok()`，租約中途被接手時會變成**兩個行程
        # 同時向 session 發提示詞**（重複派工）。
        if not self._lease_ok():
            report["errors"].append("lease-lost-before-flush")
            return report
        self._flush_outbox(report)

        return report

    def _process_submission(self, submission: Dict[str, Any],
                            report: Dict[str, Any]) -> None:
        """處理一筆提交。"""
        scan_id = uuid.uuid4().hex[:12]

        # --- 交易外：查平台回 -----------------------------------------
        receipt = self._verify_receipt(submission)
        if receipt is not None:
            with store.tx(self.conn):
                store.journal(self.conn, "receipt.verify", submission["work_id"] or submission["issue_id"],
                              session_id=submission["session_id"],
                              detail={"submission_id": submission["id"], "task_id": submission["task_id"],
                                      "message_id": submission.get("message_id"),
                                      "source": "injected" if self.verifier else "opencode",
                                      "verified": bool(receipt.get("verified")),
                                      "reason": receipt.get("reason"),
                                      "platform": receipt.get("platform"),
                                      "model_id": receipt.get("model_id"),
                                      "context_id": receipt.get("context_id"),
                                      "finish": receipt.get("finish"),
                                      "reason_detail": receipt.get("reason_detail") or "",
                                      "platform_detail": receipt.get("detail") or {}})
        if receipt is not None and not receipt.get("verified"):
            if receipt.get("permanent"):
                # 永久性問題（回執被別的提交用過等）：重試沒用，退回要求重交。
                kind, target_id, from_state = self._target_of(submission)
                gaps = [receipt.get("reason") or "receipt.unverified"]
                with store.tx(self.conn):
                    self._mark_submission(submission["id"], SUB_REJECTED, gaps)
                    store.record_decision(self.conn, scan_id, "rejected",
                                          target_id=target_id,
                                          from_state=from_state,
                                          submission_id=submission["id"],
                                          gaps=gaps,
                                          detail={"reason": receipt.get("reason_detail", "")})
                    # 退回 → 版本 +1，讓角色重讀後可以用新的 message_id 再交
                    self._bump_work_version(submission)
                report["rejected"].append(submission["id"])
                # **重新派一棒**：角色交完就結束回合，沒人通知就會靜靜卡住。
                # `reason_detail` 帶上「撞到哪個提交／任務」——角色才知道要換成哪一個。
                self._redispatch_rejected(submission, gaps, scan_id, report,
                                          detail=receipt.get("reason_detail", ""))
                return
            # 回執還沒到（或對不上）：
            # - 未到截止 → 標 unverified，下一輪再查
            # - **到了截止** → 標 `awaiting_human`（reason=`receipt_timeout`），
            #   留**可見的人工出口**（規格第 11 節：「逾時標 awaiting_human 並保存原
            #   submission，不自動宣稱失敗」）。
            #   **不叫角色重做**：重做＝角色那幾十分鐘的工全部白花
            #   （實測：`receipt.unverified` 退回補齊，角色重交又被退，純浪費）。
            #   這筆提交與它的 task 都**留著**——證據晚到就自動套用，
            #   角色不用再交一次。
            deadline = self._deadline_of(submission)
            if deadline is not None and deadline < time.time():
                self._receipt_timeout(submission, receipt, scan_id, report)
                return
            with store.tx(self.conn):
                self.conn.execute(
                    store.SQL_SUBMISSION_SET_STATUS,
                    (SUB_UNVERIFIED,
                     json.dumps([receipt.get("reason") or "receipt.unverified"]),
                     store.now(), submission["id"]))
                store.record_decision(self.conn, scan_id, "unverified",
                                      target_id=submission["work_id"] or submission["issue_id"],
                                      submission_id=submission["id"],
                                      gaps=[receipt.get("reason") or "receipt.unverified"],
                                      detail={"reason": receipt.get("reason_detail", "")})
            report["unverified"].append(submission["id"])
            return

        # **回執核對通過 → 解除「回執逾時」的停等人標記**。
        # 那個標記是「等回執等到放棄」；回執既然到了，就沒有東西需要人處理了。
        # 不解除的話：下一棒（PLANNER）的 task 建不出來、退件後的重交也派不出去
        # → 工單靜靜卡住、沒有錯誤訊息（最難查的那種）。
        if receipt is not None and receipt.get("verified") and submission.get("work_id"):
            with store.tx(self.conn):
                self._clear_awaiting(submission["work_id"])

        # --- 交易內：重讀、核對、套用 ---------------------------------
        with store.tx(self.conn):
            if not self._lease_ok():
                report["errors"].append("lease-lost")
                return
            row = self.conn.execute(store.SQL_SUBMISSION_BY_ID,
                                    (submission["id"],)).fetchone()
            if row is None or row["status"] != submission["status"]:
                return  # 別的 tick 已經處理過
            task = store.fetch_task(self.conn, submission["task_id"])
            if task is None or task["status"] != "open":
                self._mark_submission(submission["id"], SUB_STALE, ["task.not_open"])
                report["stale"].append(submission["id"])
                return
            if task["assigned_session"] != submission["session_id"]:
                self._mark_submission(submission["id"], SUB_STALE, ["task.not_assigned"])
                report["stale"].append(submission["id"])
                return

            if submission["issue_id"]:
                self._apply_issue_submission(submission, task, receipt, scan_id, report)
            else:
                self._apply_work_submission(submission, task, receipt, scan_id, report)

    def _bump_expiry_count(self, target_id: str) -> int:
        """這張單的「回執到期」次數 +1（回傳新次數）。

        計數器名稱：`receipt_expires:<work_id>` / `receipt_expires:<issue_id>`——
        跟清停等人時重置的那個名字一致。
        """
        name = "receipt_expires:%s" % target_id
        self.conn.execute(store.SQL_COUNTER_INSERT_ZERO, (name,))
        self.conn.execute(store.SQL_COUNTER_INCREMENT, (name,))
        return store.counter_value(self.conn, name)

    def _receipt_timeout(self, submission: Dict[str, Any],
                         receipt: Dict[str, Any], scan_id: str,
                         report: Dict[str, Any]) -> None:
        """回執等到截止仍未核對 → **停等人，不要叫角色重做**。

        **為什麼不再自動重派**（舊行為：作廢 task → 換新 task → 叫角色「退回補齊、
        用新的 message_id 重交」）：那等於把角色那幾十分鐘的工全部丟掉，
        而且常常連續丟三次（實測 W-002／W-003／W-004 都這樣）——
        **純浪費時間，不是在工作**。

        現在（規格第 11 節）：
        1. 這筆 submission **原封不動留著**（還在 `unverified`），
           證據晚到就自動套用 → **角色不用再交一次**；
        2. task 也留著開著 → 不會被「角色沒動靜」那條路收掉重派；
        3. 工單（或 ISSUE）標 `awaiting_human=receipt_timeout` →
           進 `awaiting list`，**人看得見**；
        4. 人裁決：`grant_more`（繼續等證據）／`revise`（真的要重做）／
           `abort`（收掉）。
        """
        target_id = submission.get("work_id") or submission.get("issue_id") or ""
        is_issue = bool(submission.get("issue_id"))
        count = self._bump_expiry_count(target_id)
        limit = store.limit_of(self.conn, "max_receipt_expires", MAX_RECEIPT_EXPIRIES)
        reason = receipt.get("reason") or "receipt.unverified"
        detail = receipt.get("reason_detail") or ""
        with store.tx(self.conn):
            store.record_decision(self.conn, scan_id, "receipt_timeout",
                                  target_id=target_id,
                                  submission_id=submission["id"],
                                  gaps=[reason],
                                  detail={"reason": detail,
                                          "timeout_count": count,
                                          "max_receipt_expires": limit})
            # **停等人**：這張單在等人裁決，不是「忘了回應」。
            if is_issue:
                self.conn.execute(
                    store.SQL_ISSUE_SET_AWAITING,
                    ("receipt_timeout", store.now(), submission["issue_id"]))
            else:
                store.mark_work_awaiting(self.conn, submission["work_id"], "receipt_timeout")
            report["awaiting"].append({"target": target_id,
                                       "reason": "receipt_timeout",
                                       "receipts": count,
                                       "detail": detail})
        report["expired"].append(submission["id"])

    # ------------------------------------------------------------ 工作單套用

    def _apply_work_submission(self, submission: Dict[str, Any], task: sqlite3.Row,
                               receipt: Optional[Dict[str, Any]], scan_id: str,
                               report: Dict[str, Any]) -> None:
        work = workflow.load_work(self.conn, submission["work_id"])
        if work is None:
            self._mark_submission(submission["id"], SUB_STALE, ["work.missing"])
            report["stale"].append(submission["id"])
            return

        # 版本不符 → stale，不重試套用
        if int(work["version"]) != int(submission["expected_version"]):
            self._mark_submission(submission["id"], SUB_STALE, ["work.version_mismatch"])
            store.record_decision(self.conn, scan_id, "stale", target_id=work["id"],
                                  from_state=work["state"], submission_id=submission["id"],
                                  gaps=["work.version_mismatch"],
                                  detail={"expected": submission["expected_version"],
                                          "actual": work["version"]})
            report["stale"].append(submission["id"])
            return

        # 角色不符 → 退回
        state_role = workflow.WORK_STATES.get(work["state"], {}).get("role")
        if state_role and state_role != task["assigned_role"]:
            self._mark_submission(submission["id"], SUB_REJECTED, ["role.denied"])
            store.record_decision(self.conn, scan_id, "rejected", target_id=work["id"],
                                  from_state=work["state"], submission_id=submission["id"],
                                  gaps=["role.denied"])
            report["rejected"].append(submission["id"])
            return

        payload = json.loads(submission["payload"] or "{}")
        # **10.8b：副作用欄位只由引擎寫入**——
        # 交件者自填的 `last_side_effect_at`／`stuck_flag` → **剝掉、忽略、留痕**，
        # **不退件**（交件本身照常驗證）。
        ignored = {key: payload.pop(key) for key in
                   ("last_side_effect_at", "stuck_flag") if key in payload}
        if ignored:
            store.journal(self.conn, workflow.JOURNAL_SIDE_EFFECT_FIELD_IGNORED,
                          work["id"], actor="executor", detail=ignored)
        # **10.9.3：括號期限不准交件者自己延** → 一律忽略並留痕。
        if "bracket_expires_at" in payload:
            claimed = payload.pop("bracket_expires_at")
            store.journal(self.conn, workflow.JOURNAL_BRACKET_EXPIRY_IGNORED,
                          work["id"], actor="executor",
                          detail={"bracket_expires_at": claimed})
        # **10.9.6：修補指紋由引擎算，交件者自填的忽略並留痕**——
        # 指紋算法寫死、引擎計算（交件者填的不採信）。
        for result in payload.get("results") or []:
            if not isinstance(result, dict):
                continue
            if "patch_fingerprint" in result:
                claimed = result.pop("patch_fingerprint")
                store.journal(self.conn, "result.patch_fingerprint_ignored",
                              work["id"], actor="executor",
                              detail={"check_id": result.get("id") or "",
                                      "patch_fingerprint": claimed})
        # **交件者自報風險 → 忽略並記一筆**（2026-12-31 完整規劃 10.1a）：
        # 自報風險等於**讓被檢查的人決定要不要被檢查** → 標記一律以引擎計算為準。
        # **不退件**（防弱模型填錯格式整批卡住），只在日誌記一筆。
        if work["state"] == workflow.ADJUDICATE and payload.get("risk_flags") is not None:
            store.journal(self.conn, "work.risk_ignored", work["id"], actor="adjudicate",
                          detail={"risk_flags": payload.get("risk_flags")})
        gaps, data = workflow.check_stage(self.conn, work, work["state"], payload,
                                          self.root, submission["session_id"])

        # **9.3 閘門 2：驗收時**——引擎自己重跑白名單指令並比對。
        gaps = list(gaps) + self._lint_verify_gaps(work, payload)

        if gaps:
            # **逐欄位解說**：哪個欄位不標準、為什麼、標準是什麼、範例。
            # **門檻／required 被放寬**另外逐條附上「人要走的下一步」
            # （2026-11-30，補引擎缺口②：不可達的門檻要有出路）。
            details = (workflow.explain_form(work["state"], payload)
                       + workflow.explain_threshold_revision(self.conn, work, payload)
                       + workflow.explain_check_fields(work, payload)
                       # **10.9.12 決策文件**：指名缺哪個鍵、超了多少字。
                       + workflow.explain_human_doc(work, payload)
                       + workflow.explain_result_fields(payload)
                       # **引用守衛的逐條說明**（10.5d）：指名哪個編號、
                       # 為什麼不行、怎麼補。
                       + workflow.explain_verification(self.conn, payload, self.root)
                       # **強制升級**（10.3b）：逐條指名同型錯誤第幾次出現、
                       # 現有強制方式是什麼、升級缺哪一欄。
                       + workflow.explain_rule_enforcement(self.conn, work, payload)
                       # **靜態檢查**（9.3）：缺什麼欄位、哪一行的豁免沒理由。
                       + workflow.explain_lint_gaps(self.root, payload)
                       # **10.9.4 證據太舊**：指名哪條條款的證據多舊。
                       + workflow.explain_evidence_stale(self.conn, work)
                       # **10.9.3 舊路徑還沒清完**：列出還沒清的路徑。
                       + workflow.explain_legacy_remains(work, payload)
                       # **10.9.10 刪文件前先強制**：指名哪份文件缺強制機制。
                       + workflow.explain_doc_delete_enforcement(
                           self.conn, payload, self.root)
                       # **10.9.7 自加驗收條款**：指名新增了哪幾條、要怎麼補。
                       + workflow.explain_check_source_role(
                           self.conn, work, payload, submission["session_id"]))
            self._mark_submission(submission["id"], SUB_REJECTED, gaps, details)
            store.record_decision(self.conn, scan_id, "rejected", target_id=work["id"],
                                  from_state=work["state"], submission_id=submission["id"],
                                  gaps=gaps, detail={"gap_details": details})
            # 記錄一次退回 → 工單版本 +1，讓角色重讀後再交（避免同一版本無限重送）
            store.bump_version(self.conn, "works", work["id"], int(work["version"]))
            report["rejected"].append(submission["id"])
            # **退件不等於卡住**：要重新派一棒並把缺什麼講清楚，
            # 否則沒有人知道要重交 → 工單原地不動、沒有錯誤訊息。
            self._redispatch_after_rejection(work, task, gaps, scan_id, report,
                                             details=details)
            return

        # 全通過 → 套用
        try:
            # **10.9.7：交件者當下綁的角色**（新增條款的來源角色）。
            workflow.apply_stage(
                self.conn, work, work["state"], data,
                source_role=workflow.role_of_session(self.conn,
                                                     submission["session_id"]))
        except ValueError as exc:
            # **套用階段被擋 → 也要重新派工**。
            # 原本只標 rejected、升版本就 return → 角色交完就結束回合、
            # 沒有人通知它要重交 → **這張單靜靜卡住**（live 實測：W-002／W-003
            # 卡在 rework_design 兩小時，缺口是 `apply.rejected`）。
            gaps = [workflow.GAP_APPLY_REJECTED]
            self._mark_submission(submission["id"], SUB_REJECTED, gaps)
            store.record_decision(self.conn, scan_id, "rejected", target_id=work["id"],
                                  from_state=work["state"], submission_id=submission["id"],
                                  gaps=gaps, detail={"error": str(exc)})
            store.bump_version(self.conn, "works", work["id"], int(work["version"]))
            report["rejected"].append(submission["id"])
            self._redispatch_after_rejection(work, task, gaps, scan_id, report,
                                             detail=str(exc))
            return

        target, extra = workflow.next_state_for(self.conn, work, work["state"], data)

        # **10.8b：交件被引擎收下並套用 → 這是一種副作用**（狀態沒換也算）。
        # 退件的交件**不算**（那條路徑在下面就 return 了，不會走到這裡）。
        workflow.touch_side_effect(self.conn, work["id"])

        # **10.8d 換過執行者 → 這張單往前走一棒就解除「不准派回原來那個人」**。
        if target and target != work["state"]:
            store.set_setting(self.conn, self._stuck_excluded_key(work["id"]), "")

        # **10.9.2／8.8a：復用工具登記落表**（`verified` 已由引擎依驗收結果定好）。
        self._register_reusable_tools(work, data.get("reusable_tools") or [])
        # **8.8b：這張單引用了哪些工具 → 結案時使用次數加一、`last_used_at` 更新**。
        if data.get("action") == "close":
            self._bump_reused_tools(work)

        # **10.9.1：前提檢驗結論是「前提錯了」→ 引擎自動開一張問題單**給規劃者。
        # **工單內容不由引擎自動改**（改不改單由規劃者裁決）。
        self._maybe_open_premise_issue(work, data.get("premise_check"))
        if data.get("premise_check"):
            # **已檢驗完成 → 這一道閘門的失敗計數歸零**（下一輪重新計數）。
            record = data["premise_check"]
            self._counter_set(self._premise_counter_name(
                work["id"], record.get("gate_stage") or "",
                record.get("gap_code") or ""), 0)

        # 交接檔
        handoff = payload.get("handoff") if isinstance(payload, dict) else None
        workflow.record_handoff(self.conn, work["id"], work["state"], target or work["state"],
                                task["assigned_role"] or "",
                                (workflow.WORK_STATES.get(target or "", {}) or {}).get("role") or "",
                                handoff if isinstance(handoff, dict) else {})

        updates = dict(extra)
        if target:
            updates["state"] = target
        if target == workflow.CLOSED:
            updates["verdict"] = workflow.compute_verdict(self.conn, work["id"])
        # **承重事實與確定性階梯**（2026-12-31 完整規劃 10.1a／10.1b）：
        # 裁決交件要落表——承重事實、證明等級與依據、**風險標記取聯集**
        # （建單預判的標記不准被這一次洗掉）。
        if work["state"] == workflow.ADJUDICATE:
            updates["risk_flags"] = json.dumps(
                workflow.merge_risk_flags(
                    workflow.stored_risk_flags(work),
                    workflow.compute_risk_flags(
                        work.get("expected_outputs"),
                        payload.get("changed_files"),
                        payload.get("changed_symbols"))),
                ensure_ascii=False)
            if data.get("action") == "close":
                updates["load_bearing_fact"] = data.get("load_bearing_fact") or None
                updates["proof_level"] = data.get("proof_level")
                updates["proof_evidence"] = json.dumps(
                    data.get("proof_evidence") or [], ensure_ascii=False)
                updates["unproven"] = 1 if data.get("unproven") else 0
        # **強制升級落表建列**（2026-12-31 完整規劃 10.3b）：
        # 裁決交件附了升級 → **引擎在總帳建一列**（`status='active'`）。
        # 形狀已由守衛驗過（欄位齊、強度比現有最高更強），這裡只負責落表。
        if work["state"] == workflow.ADJUDICATE and data.get("action") == "close":
            for upgrade in (data.get("enforcement_upgrades") or []):
                self._record_rule_upgrade(upgrade, work, submission["session_id"])
        # **量測紀錄落表**（2026-12-31 完整規劃 10.2b／10.2c）：
        # 裁決交件附了量測紀錄 → **引擎照七問判定後落表**。
        # 形狀錯誤（結論不合法／工作量不合法／次數不足）已經被守衛退件，
        # 走到這裡的都是**可以落表的**——結論被降級的照樣落表（原宣稱保留）。
        measurement_rewrites: List[Dict[str, Any]] = []
        if work["state"] == workflow.ADJUDICATE:
            measurement_rewrites = self._record_measurements(
                work, payload, submission["session_id"])
        # 樂觀鎖：**更新 0 筆 = 這一筆提交過期了**（有人在守衛跑的同時改過版本）。
        # 之前沒檢查 rowcount → 競爭時仍照樣 mark applied、建下一棒、寫回執
        # → 兩個來源的更新疊在一起，狀態機被推歪。ISSUE 路徑本來有檢查，這裡補上。
        if updates:
            assignments = ", ".join("%s = ?" % k for k in updates)
            cursor = self.conn.execute(
                "UPDATE works SET %s, version = version + 1, updated_at = ?"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
                " WHERE id = ? AND version = ?" % assignments,
                tuple(updates.values()) + (store.now(), work["id"], int(work["version"])))
        else:
            cursor = self.conn.execute(
                "UPDATE works SET version = version + 1, updated_at = ?"
                " WHERE id = ? AND version = ?",
                (store.now(), work["id"], int(work["version"])))
        if cursor.rowcount != 1:
            # 競爭或過期提交 → 標 stale，**不重試套用**（規格第 4 節）。
            # 注意：上面的 apply_stage／record_handoff 可能已寫進去了——
            # 它們只在「內容是這一棒的產出」時改動，且由同一交易包著；
            # 回到交易開頭就會 ROLLBACK（store.tx 的例外路徑不適用這裡，
            # 所以用 mark stale 標記，讓下一棒重讀正本後再做）。
            raise _StaleSubmission("works version mismatch at apply time")

        store.mark_task_done(self.conn, task["id"])
        self._mark_submission(submission["id"], SUB_APPLIED, [])

        receipt_id = ""
        if receipt:
            receipt_id = self._record_receipt(submission, receipt)
        decision_detail: Dict[str, Any] = {"stage": work["state"]}
        if measurement_rewrites:
            # **量測結論被改寫的紀錄**（10.2b）——裁決紀錄裡要看得見
            # 原宣稱與改寫後結論的差（不准只記原宣稱）。
            decision_detail["measurement_rewrites"] = measurement_rewrites
        store.record_decision(self.conn, scan_id, "applied", target_id=work["id"],
                              from_state=work["state"], to_state=target or work["state"],
                              submission_id=submission["id"], receipt_id=receipt_id,
                              detail=decision_detail)
        store.journal(self.conn, "work.advance", work["id"], session_id=submission["session_id"],
                      detail={"from": work["state"], "to": target})

        # **明說未證明就結案**（2026-12-31 完整規劃 10.1b／10.1c）：
        # 理由寫進日誌 → 待人類清單才列得出「未證明理由與待證條件」。
        # **解除只能走人的指令**（`fbf.py work confirm-proof`），這裡只記不撤。
        if updates.get("unproven"):
            store.journal(self.conn, workflow.JOURNAL_UNPROVEN, work["id"],
                          actor="adjudicate",
                          detail={"unproven_reason": data.get("unproven_reason") or "",
                                  "proof_level": data.get("proof_level"),
                                  "load_bearing_fact": data.get("load_bearing_fact") or ""})

        applied_entry = {"submission": submission["id"], "work": work["id"],
                         "from": work["state"], "to": target}
        # **量測結論被引擎改寫 → 回覆附改寫說明**（10.2b）：
        # 原宣稱、改寫後結論、原因代碼、一句話理由——**這是成功不是退件**
        # （量測已經做完了，退回去也補不回當時的條件）。
        if measurement_rewrites:
            applied_entry["measurement_rewrites"] = measurement_rewrites
        report["applied"].append(applied_entry)

        # 這一棒成功推進 → 下一棒拿到**完整**的回執重試配額。
        # `receipt_expires` 是「這張單累计到期幾次」，若跨棒帶走，上一棒的
        # 到期會把下一棒直接逼進 `awaiting_human`（W-001 实测：已推進到
        # rework_build、計數卻仍是 3，下一次到期即卡死）。推進就清零，讓每棒
        # 都有 `max_receipt_expires` 次補齊機會，而不是被上一棒吃掉。
        if target and target != workflow.CLOSED:
            store.counter_reset(self.conn, "receipt_expires:%s" % work["id"])

        # 先保留下一棒的狀態，席位尚未認領時由後續 tick 補派。
        if target and target != workflow.CLOSED:
            self._create_task_for_state(
                work["id"], target, self.conn, bump=False,
                note=self._measurement_rewrite_note(measurement_rewrites))
        elif target == workflow.CLOSED:
            self._maybe_review_milestone(work.get("milestone_id"))
        # **有進展 → 局面變了 → 全域喚醒預算歸零**（2026-12-17）。
        # 沒有這條：一次停擺燒完 3 輪 → 之後所有新的停擺都喚不醒。
        self._reset_global_wake_budget()

    # ------------------------------------------- 8.8a／10.9.2 復用工具登記

    def _register_reusable_tools(self, work: Dict[str, Any],
                                 tools: List[Dict[str, Any]]) -> int:
        """**復用工具登記落表**（8.8a）。

        `verified` **由引擎依驗收結果決定**（守衛已驗過），
        `proof_unit`／`proof_rerun_result` 一起落表（10.9.2）。
        """
        if not tools:
            return 0
        code = work.get("project_code") or project.current_code(self.conn)
        count = 0
        for item in tools:
            rerun = item.get("proof_rerun_result")
            if isinstance(rerun, dict):
                rerun = json.dumps(rerun, ensure_ascii=False)
            self.conn.execute(
                "INSERT INTO reusable_tools(name, source_work_id, project_code,"
                " interface, location, verified, use_count, last_used_at, status,"
                " proof_unit, proof_rerun_result, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,0,NULL,'active',?,?,?,?)",
                (item.get("name") or "", work.get("id") or "", code,
                 item.get("interface") or "", item.get("location") or "",
                 int(item.get("verified") or 0), item.get("proof_unit") or None,
                 rerun, store.now(), store.now()))
            count += 1
        return count

    # ------------------------------------------- 10.9.1 前提攻擊（自動開問題單）

    def _maybe_open_premise_issue(self, work: Dict[str, Any],
                                   record: Optional[Dict[str, Any]]) -> str:
        """前提檢驗結論是「前提錯了」→ **自動開一張問題單**給規劃者。

        **工單內容不由引擎自動改**（改不改單由規劃者裁決）。
        另一個結論（前提對、做法錯）→ 不開問題單。
        """
        if not record:
            return ""
        if record.get("verdict") != workflow.PREMISE_VERDICT_WRONG:
            return ""
        problem = ("前提錯了：%s" % (record.get("premise") or "（未寫）"))
        location = ("工單 %s／%s 棒／缺口代碼 %s"
                    % (work.get("id") or "", record.get("gate_stage") or "?",
                       record.get("gap_code") or "?"))
        return self.create_issue(
            work.get("id") or "", "", "", "needs_decision",
            problem, location,
            "（引擎自動開單：同一道閘門失敗兩次，前提檢驗結論是前提錯了）",
            "這張單的前提不成立 → 原本的做法要改。",
            "前提錯了，要不要改成別的前提？改了之後這張單怎麼走？",
            "前提改成正確的（或確認不用改），並讓這張單能照新前提往前走。")

    # ------------------------------------------------------------ 9.2b／9.3 靜態檢查

    def _lint_language(self) -> str:
        """**這個專案是哪一門語言**（9.2b 的偵測規則寫死在 workflow）。"""
        return workflow.lint_language_of(self.root)

    def _lint_obligation(self) -> bool:
        """**這個專案有沒有靜態檢查義務**（＝根目錄有沒有對應的設定檔）。"""
        return workflow.project_lint_obligation(self.root)

    def _run_lint_check(self) -> Optional[Dict[str, Any]]:
        """**跑白名單指令**（9.3 閘門 2／3）。

        **只跑白名單裡的固定指令**——**不執行交件帶來的 `command` 字串**
        （那是任意命令執行）。

        回傳 `{"count", "violations", "tool", "command"}`；
        **指令不存在／輸出看不懂 → 回 None**（**不擋**：環境沒有這個工具，
        不是代理的錯——只記日誌）。
        """
        language = self._lint_language()
        command = workflow.lint_check_command_of(language)
        if not command or not self.root:
            return None
        try:
            proc = subprocess.run(command, cwd=self.root, capture_output=True,
                                  text=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return None
        try:
            data = json.loads(proc.stdout or "[]")
        except (TypeError, ValueError):
            return None
        if not isinstance(data, list):
            return None
        violations: List[Dict[str, Any]] = []
        for item in data:
            violations.extend(self._normalize_lint_violations(item))
        return {"count": len(violations), "violations": violations,
                "tool": workflow.lint_tool_of(language),
                "command": " ".join(command)}

    @staticmethod
    def _normalize_lint_violations(item: Any) -> List[Dict[str, Any]]:
        """**把工具的輸出整理成同一種形狀**（ruff 與 eslint 的 JSON 不一樣）。

        形狀：`{"file", "line", "code", "message"}`。
        """
        data = item if isinstance(item, dict) else {}
        # **eslint**：`{"filePath": ..., "messages": [{line, ruleId, message}]}`
        messages = data.get("messages")
        if isinstance(messages, list):
            out = []
            for message in messages:
                one = message if isinstance(message, dict) else {}
                out.append({"file": str(data.get("filePath") or ""),
                            "line": int(one.get("line") or 0),
                            "code": str(one.get("ruleId") or ""),
                            "message": str(one.get("message") or "")})
            return out
        # **ruff**：`{"code", "message", "filename", "location": {"row"}}`
        location = data.get("location") if isinstance(data.get("location"), dict) else {}
        return [{"file": str(data.get("filename") or ""),
                 "line": int(location.get("row") or 0),
                 "code": str(data.get("code") or ""),
                 "message": str(data.get("message") or "")}]

    def _lint_verify_gaps(self, work: Dict[str, Any],
                          payload: Dict[str, Any]) -> List[str]:
        """**9.3 閘門 2：驗收時**——引擎自己重跑並比對。

        - 驗收交件**沒有** `lint_result` → `lint.result_missing`。
        - 重跑結果與**施工交件的宣稱**或**驗收交件的宣稱**不一致 →
          `lint.result_mismatch`（防宣稱造假）。
        - 指令不存在 → **不擋**（只記日誌）。

        **只在有靜態檢查義務的專案啟動**；`add_work` 類動作不受影響。
        """
        if work["state"] != workflow.VERIFY:
            return []
        if not self._lint_obligation():
            return []
        gaps: List[str] = []
        # **形狀與違規數**（跟施工交件同一份規則：沒填＝沒跑過；還有違規不收）。
        gaps.extend(workflow.lint_result_gaps(payload))
        result = workflow.lint_result_value(payload)
        report = self._run_lint_check()
        if report is None:
            store.journal(self.conn, "lint.tool_unavailable", work["id"],
                          detail={"stage": work["state"],
                                  "note": "環境沒有這個檢查工具，不是代理的錯"})
            return sorted(set(gaps))
        claimed = result.get("violations") if result else None
        # **9.4：驗收重跑也是觸發次數的來源**（引擎自己跑的結果，不採信自報）。
        workflow.record_lint_triggers(self.conn, project.current_code(self.conn),
                                      report.get("violations") or [])
        for label, value in (("施工交件", self._build_lint_claim(work["id"])),
                             ("驗收交件", claimed)):
            if isinstance(value, bool) or not isinstance(value, int):
                continue
            if int(value) != int(report["count"]):
                store.journal(self.conn, "lint.result_mismatch", work["id"],
                              detail={"source": label, "claimed": int(value),
                                      "rerun": int(report["count"]),
                                      "command": report["command"]})
                gaps.append(workflow.GAP_LINT_RESULT_MISMATCH)
                break
        return sorted(set(gaps))

    def _build_lint_claim(self, work_id: str) -> Optional[int]:
        """**施工交件宣稱的違規數**（閘門 2 比對用）。

        取這張單**最近一筆已套用的施工交件**裡的 `lint_result.violations`；
        沒有就回 None（不拿它比對）。
        """
        row = self.conn.execute(
            "SELECT payload FROM submissions WHERE work_id = ?"
            " AND stage IN (?, ?) AND status = ?"
            " ORDER BY created_at DESC LIMIT 1",
            (work_id, workflow.BUILD, workflow.REWORK_BUILD, SUB_APPLIED)).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            return None
        value = workflow.lint_result_value(payload).get("violations")
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return int(value)

    def _previous_project_codes(self, code: str, count: int = 2) -> List[str]:
        """**這一輪之前的前幾輪代碼**（由新到舊；沒有就空清單）。"""
        row = self.conn.execute(
            "SELECT seq FROM project_codes WHERE code = ?", (code,)).fetchone()
        if row is None:
            return []
        rows = self.conn.execute(
            "SELECT code FROM project_codes WHERE seq < ? ORDER BY seq DESC LIMIT ?",
            (int(row["seq"]), int(count))).fetchall()
        return [str(item["code"]) for item in rows]

    def _lint_report_of(self, code: str) -> Dict[str, Any]:
        """**某一輪的靜態檢查報告**（settings `lint_report:<代碼>`；沒有就空）。"""
        try:
            raw = store.get_setting(self.conn, "lint_report:%s" % code, "")
        except sqlite3.DatabaseError:
            return {}
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _refresh_lint_report(self) -> Dict[str, Any]:
        """**全庫跑一次檢查**（9.3 閘門 3）→ 結果落進設定（證據包 E20 讀它）。

        順便記**豁免總數、本輪新增豁免數、規則數**（9.3 的濫用警告要靠它）。
        """
        code = project.current_code(self.conn)
        language = self._lint_language()
        check = self._run_lint_check()
        waivers = workflow.lint_scan_waivers(self.root)
        previous = self._lint_report_of(
            (self._previous_project_codes(code, 1) or [""])[0])
        known = set(str(item.get("key") or "") for item in
                    (previous.get("waiver_items") or []))
        new_waivers = [item for item in waivers
                       if str(item.get("key") or "") not in known]
        try:
            rules = int(self.conn.execute(
                "SELECT COUNT(*) AS n FROM lint_rules WHERE status = 'active'"
            ).fetchone()["n"])
        except sqlite3.DatabaseError:
            rules = 0
        report = {
            "language": language,
            "tool": workflow.lint_tool_of(language),
            "checked": check is not None,
            "violations": (check or {}).get("violations") or [],
            "violation_count": int((check or {}).get("count") or 0),
            "waiver_total": len(waivers),
            "waiver_new": len(new_waivers),
            "waiver_items": waivers,
            "waiver_new_items": new_waivers,
            "rules": rules,
            "at": store.now(),
            "epoch": time.time(),
        }
        with store.tx(self.conn):
            store.set_setting(self.conn, "lint_report:%s" % code,
                              json.dumps(report, ensure_ascii=False))
        # **9.4：觸發次數由引擎自己跑出來的違規清單累計**（不靠代理自報）。
        workflow.record_lint_triggers(self.conn, code, report.get("violations") or [])
        return report

    def _lint_blocking_violations(self) -> int:
        """**還有幾筆靜態檢查違規擋著復盤棒**（9.3 閘門 3）。

        沒有違規 → 0（放行）。有違規 → **重跑一次**（代理可能剛清掉）
        → 回傳現在的違規筆數。

        **重跑有節流**（一分鐘一次）——tick 會一直跑，沒有節流會每趟都拉一次工具。
        """
        if not self._lint_obligation():
            return 0
        code = project.current_code(self.conn)
        report = self._lint_report_of(code)
        count = int(report.get("violation_count") or 0)
        if count <= 0:
            return 0
        last = float(report.get("epoch") or 0)
        if time.time() - last < 60:
            return count
        fresh = self._refresh_lint_report()
        return int(fresh.get("violation_count") or 0)

    def _register_existing_lint_rules(self, language: str) -> int:
        """**把既有規則登記進 `lint_rules`**（9.2b）——**冪等**。

        同一條規則重複登記不產生重複列；**不動專案自己的設定檔**。
        """
        code = project.current_code(self.conn)
        tool = workflow.lint_tool_of(language)
        rows = workflow.lint_existing_rules(self.root, language)
        added = 0
        pending: List[Tuple[str, str]] = []
        for rule_code, fix in rows:
            exists = self.conn.execute(
                "SELECT id FROM lint_rules WHERE project_code IS ?"
                " AND rule_code = ? AND tool = ?",
                (code, rule_code, tool)).fetchone()
            if exists is None:
                pending.append((rule_code, fix))
        if not pending:
            return 0
        with store.tx(self.conn):
            for rule_code, fix in pending:
                self.conn.execute(
                    "INSERT INTO lint_rules(id, project_code, rule_code, tool,"
                    " error_message_fix, status, created_at)"
                    " VALUES (?,?,?,?,?, 'active', ?)",
                    (store.next_id(self.conn, "lint_rules", "LNT", 3), code,
                     rule_code, tool, fix, store.now()))
                added += 1
        if added:
            store.journal(self.conn, "lint_rules.registered", code,
                          detail={"tool": tool, "added": added,
                                  "rules": [rule for rule, _ in rows]})
        return added

    def _lint_setup_needed(self) -> bool:
        """**這個專案要不要先建靜態檢查基礎**（9.2b）。

        三個條件全成立才要：
        1. 專案語言**有工具**（其他語言不建工具）；
        2. **專案根目錄沒有對應的設定檔**。
        """
        language = self._lint_language()
        if language == workflow.LANG_OTHER:
            return False
        config = workflow.lint_config_file_of(language)
        if not config:
            return False
        return not os.path.isfile(os.path.join(self.root, config))

    def _lint_setup_ready(self) -> bool:
        """**施工單現在能不能派**（9.2b）：靜態檢查基礎建好了沒有。

        - **其他語言**（9.2b 不建工具）→ 永遠可以派。
        - **有對應的設定檔** → 可以派（既有設定檔不動它，只登記規則）。
        - **沒有設定檔、而且這個專案適用建基礎** → **不可以派**（要先建基礎）。
        """
        if not self._lint_setup_needed():
            return True
        return False

    def _ensure_lint_setup(self, report: Optional[Dict[str, Any]] = None) -> bool:
        """**9.2b：派第一張施工單之前，先看有沒有靜態檢查基礎**。

        回傳 True＝可以派施工單；False＝**暫緩派施工單**（已派一棒建基礎）。

        - **不是引擎自己開的專案** → 這裡的事不管（§9.2 的適用範圍）。
        - **已有設定檔的專案**：不派建基礎棒，**只把既有規則登記進表**。
        - **沒有設定檔**：先派一棒建基礎（WORKER），設定檔建好才派施工單。
        - **其他語言**：不建工具（9.2b）→ 沒有義務，也不派建基礎棒。
        """
        # 1) 建好了 → 把建基礎棒收掉（引擎看檔案判定完成）。
        self._close_finished_lint_setup()
        # 2) 有沒有施工單等著要派？沒有 → 不用管這件事。
        pending = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works w WHERE w.state = ?"
            " AND w.awaiting_human = 0 AND COALESCE(w.superseded_by, '') = ''"
            " AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.work_id = w.id"
            " AND t.status = 'open')", (workflow.BUILD,)).fetchone()["n"]
        if not pending:
            return True
        language = self._lint_language()
        if language == workflow.LANG_OTHER:
            # 其他語言不建工具 → 登記表留一列 `tool='none'` 並註明（9.2b）。
            self._register_existing_lint_rules(language)
            return True
        if not self._lint_setup_needed():
            # **已有設定檔：不動它，只登記既有規則。**
            self._register_existing_lint_rules(language)
            return True
        # 3) 沒有設定檔 → 先派一棒建基礎（**不重複派**）。
        self._dispatch_lint_setup(report, language)
        return False

    def _close_finished_lint_setup(self) -> None:
        """**建基礎棒完成 → 收掉它**（引擎看對應設定檔有沒有出現）。"""
        rows = self.conn.execute(
            store.SQL_TASK_IDS_OPEN_BY_STAGE,
            (workflow.STAGE_LINT_SETUP,)).fetchall()
        if not rows:
            return
        language = self._lint_language()
        config = workflow.lint_config_file_of(language)
        if not config:
            return
        if not os.path.isfile(os.path.join(self.root, config)):
            return
        with store.tx(self.conn):
            for row in rows:
                store.mark_task_done(self.conn, row["id"])
                store.journal(self.conn, "lint_setup.done", row["id"],
                              detail={"config": config, "language": language})
        self._register_existing_lint_rules(language)

    def _dispatch_lint_setup(self, report: Dict[str, Any],
                             language: str) -> Optional[str]:
        """**派一棒「建靜態檢查基礎」**（9.2b）——派給 WORKER。"""
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_LINT_SETUP,)).fetchone()["n"]:
            return None            # 已經有一棒開著 → **不重複派**
        assigned = self._pick_free_session("WORKER")
        if assigned is None:
            return None
        tool = workflow.lint_tool_of(language)
        config = workflow.lint_config_file_of(language)
        rules = workflow.lint_initial_rules_of(language)
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_LINT_SETUP,
                 assigned["session_id"], "WORKER", store.now(), store.now()))
            text = prompts.render_lint_setup_prompt(
                task_id, self.root, language, tool, config, rules)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "WORKER", task_id, text)
            store.journal(self.conn, "lint_setup.dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"language": language, "tool": tool,
                                  "config": config, "rules": rules})
        if report is not None:
            report.setdefault("dispatched", []).append(
                {"lint_setup": task_id, "task": task_id})
        return task_id

    # ------------------------------------------------------------ ISSUE 套用

    def _apply_issue_submission(self, submission: Dict[str, Any], task: sqlite3.Row,
                                receipt: Optional[Dict[str, Any]], scan_id: str,
                                report: Dict[str, Any]) -> None:
        issue = workflow.load_issue(self.conn, submission["issue_id"])
        if issue is None:
            self._mark_submission(submission["id"], SUB_STALE, ["issue.missing"])
            report["stale"].append(submission["id"])
            return
        if int(issue["version"]) != int(submission["expected_version"]):
            self._mark_submission(submission["id"], SUB_STALE, ["issue.version_mismatch"])
            report["stale"].append(submission["id"])
            return

        # 角色核對：ISSUE 每一棒都有指定責任角色。
        # `adjudicating` 的責任人是**原發起者**，不是 PLANNER。
        expected_role = (workflow.ISSUE_STATES.get(issue["state"]) or {}).get("role")
        if expected_role == "initiator":
            expected_role = issue["initiator_role"] or ""
        if expected_role and (task["assigned_role"] or "") != expected_role:
            self._mark_submission(submission["id"], SUB_REJECTED, ["role.denied"])
            store.record_decision(self.conn, scan_id, "rejected", target_id=issue["id"],
                                  from_state=issue["state"], submission_id=submission["id"],
                                  gaps=["role.denied"])
            report["rejected"].append(submission["id"])
            return

        payload = json.loads(submission["payload"] or "{}")
        gaps, data = self._check_issue_stage(issue, payload)
        if gaps:
            details = workflow.explain_form(issue["state"], payload, issue=True)
            self._mark_submission(submission["id"], SUB_REJECTED, gaps, details)
            store.record_decision(self.conn, scan_id, "rejected", target_id=issue["id"],
                                  from_state=issue["state"], submission_id=submission["id"],
                                  gaps=gaps, detail={"gap_details": details})
            # 退回 → ISSUE 版本 +1，讓角色重讀後可以再交（避免同一版本無限重送）
            store.bump_version(self.conn, "issues", issue["id"], int(issue["version"]))
            report["rejected"].append(submission["id"])
            # 同樣要重新派一棒（見 `_redispatch_after_rejection`）
            self._redispatch_issue_after_rejection(issue, task, gaps, scan_id, report,
                                                   details=details)
            return

        target = data["next"]
        returned = bool(data.get("returned"))

        # 轉位必須在轉移表裡（workflow.py 是唯一的轉移表）
        if target not in (workflow.ISSUE_TRANSITIONS.get(issue["state"]) or ()):
            self._mark_submission(submission["id"], SUB_REJECTED, ["issue.transition_invalid"])
            store.record_decision(self.conn, scan_id, "rejected", target_id=issue["id"],
                                  from_state=issue["state"], submission_id=submission["id"],
                                  gaps=["issue.transition_invalid"])
            report["rejected"].append(submission["id"])
            return

        # 交件內容寫回正本。**只寫 ISSUE 自己的欄位**——
        # ISSUE 不得暗中改母工單的驗收條件。
        # **合併，不要整份蓋掉**：ISSUE 的解法清單在 designing 棒交上來，
        # 蓋掉之後下一棒就看不到「案號」對照表了。
        merged_payload = dict(json.loads(issue.get("payload") or "{}") or {})
        merged_payload.update(payload or {})
        updates: Dict[str, Any] = {"payload": json.dumps(merged_payload, ensure_ascii=False)}
        if str(payload.get("completion_criteria") or "").strip():
            updates["completion_criteria"] = str(payload["completion_criteria"])
        if str(payload.get("countermeasure") or "").strip():
            updates["countermeasure"] = str(payload["countermeasure"])
        if payload.get("selection"):
            updates["selection"] = json.dumps(payload["selection"], ensure_ascii=False)
        if str(payload.get("answer") or "").strip():
            updates["answer"] = str(payload["answer"])
        if payload.get("linked_work_ids"):
            updates["linked_work_ids"] = json.dumps(payload["linked_work_ids"],
                                                     ensure_ascii=False)
        if str(payload.get("return_reason") or "").strip():
            updates["return_reason"] = str(payload["return_reason"])
        if returned:
            updates["return_count"] = int(issue["return_count"] or 0) + 1
        updates["state"] = target

        assignments = ", ".join("%s = ?" % k for k in updates)
        cursor = self.conn.execute(
            "UPDATE issues SET %s, version = version + 1, updated_at = ?"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            " WHERE id = ? AND version = ?" % assignments,
            tuple(updates.values()) + (store.now(), issue["id"], int(issue["version"])))
        if cursor.rowcount != 1:
            self._mark_submission(submission["id"], SUB_STALE, ["issue.version_mismatch"])
            report["stale"].append(submission["id"])
            return

        store.mark_task_done(self.conn, task["id"])
        self._mark_submission(submission["id"], SUB_APPLIED, [])
        store.record_decision(self.conn, scan_id, "applied", target_id=issue["id"],
                              from_state=issue["state"], to_state=target,
                              submission_id=submission["id"],
                              detail={"returned": returned,
                                      "return_count": updates.get("return_count")})
        report["applied"].append({"submission": submission["id"], "issue": issue["id"],
                                  "from": issue["state"], "to": target})

        if returned:
            # 退回：累計次數；還能退就交回處理中，退到上限就標待人處理。
            self._after_issue_return(issue, int(updates["return_count"]), scan_id, report)
        else:
            # 向前推進（不是退回）＝換新一棒 → 重置回執重試配額。
            # 退回是同一棒內的重試，保留原配額；推進才給全新機會。
            store.counter_reset(self.conn, "receipt_expires:%s" % issue["id"])
        # 其他轉態的下一棒由 `_dispatch_issues` 派（同一趟 tick 就會派）。

    def _check_issue_stage(self, issue: Dict[str, Any],
                           payload: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
        """ISSUE 的交件守衛（spec 第 4(b) 步的流程）。

        - **發起中**：問題、位置、已試方法、影響、要誰決定什麼、**完成要求**。
        - **解法設計中**：兩個**獨立** SUBAGENT 各提一案（跟工單 design 棒同一條硬約束）。
        - **對策中**：PLANNER 選哪一案 ＋ **對策**（要怎麼修）。
        - **依對策施工中**：WORKER 的產物與自檢。
        - **結案中**：原發起者附 `resolution` 結案，或附 `return_reason` **退回**
          （回到解法設計，重複整個流程）；退回次數累計，達上限標待人處理。
        """
        gaps: List[str] = []
        state = issue["state"]
        if state == workflow.ISSUE_RAISED:
            gaps.extend(workflow.GAP_ISSUE_FIELD_MISSING for field in ("trigger_kind", "problem", "location", "tried", "impact",
                          "question", "completion_criteria") if not str(payload.get(field) or "").strip())
        elif state == workflow.ISSUE_DESIGNING:
            gaps.extend(workflow.issue_solution_gaps(payload))
        elif state == workflow.ISSUE_HANDLING:
            # `selection` 可能是**字串**（角色交錯型別）→ 正規化成 dict 才不會
            # 在 `.get()` 上炸掉整趟 tick。
            selection = workflow.normalize_selection(payload.get("selection"))
            selected = str((selection or {}).get("solution_id") or "").strip()
            if not selected:
                gaps.append(workflow.GAP_ISSUE_FIELD_MISSING)
            else:
                # **選案用「案號」**（見 ISSUE 檔案的解法表）——指不到就是錯的。
                issue_solutions = (json.loads(issue.get("payload") or "{}") or {}).get("solutions")
                selectors = workflow.solution_selectors(
                    [item for item in (issue_solutions or []) if isinstance(item, dict)])
                if selectors and selected not in selectors:
                    gaps.append(workflow.GAP_ISSUE_FIELD_MISSING)
            if not str(payload.get("countermeasure") or "").strip():
                gaps.append(workflow.GAP_ISSUE_FIELD_MISSING)
        elif state == workflow.ISSUE_BUILDING:
            if not (payload.get("outputs") or []):
                gaps.append(workflow.GAP_ISSUE_FIELD_MISSING)
            if not str(payload.get("selfcheck") or "").strip():
                gaps.append(workflow.GAP_ISSUE_FIELD_MISSING)
        elif state == workflow.ISSUE_ADJUDICATING:
            has_resolution = bool(str(payload.get("resolution") or "").strip())
            has_return = bool(str(payload.get("return_reason") or "").strip())
            if not has_resolution and not has_return:
                gaps.append(workflow.GAP_ISSUE_FIELD_MISSING)

        max_return = store.limit_of(self.conn, "max_return", MAX_ISSUE_RETURNS)
        if state == workflow.ISSUE_DESIGNING and int(issue["return_count"] or 0) >= max_return:
            gaps.append(workflow.GAP_ISSUE_RETURN_LIMIT)

        if gaps:
            return gaps, {}
        if state == workflow.ISSUE_RAISED:
            return [], {"next": workflow.ISSUE_DESIGNING}
        if state == workflow.ISSUE_DESIGNING:
            return [], {"next": workflow.ISSUE_HANDLING,
                        "solutions": payload.get("solutions") or []}
        if state == workflow.ISSUE_HANDLING:
            return [], {"next": workflow.ISSUE_BUILDING,
                        "selection": payload.get("selection") or {},
                        "countermeasure": str(payload.get("countermeasure") or "")}
        if state == workflow.ISSUE_BUILDING:
            return [], {"next": workflow.ISSUE_ADJUDICATING}
        # 結案中：附了原因 → 退回（重複整個流程）；否則 → 結案
        if str(payload.get("return_reason") or "").strip():
            return [], {"next": workflow.ISSUE_DESIGNING, "returned": True}
        return [], {"next": workflow.ISSUE_CLOSED}

    # ------------------------------------------------------------ ISSUE 派工

    def _after_issue_return(self, issue: Dict[str, Any], new_count: int,
                             scan_id: str, report: Dict[str, Any]) -> None:
        """退回之後：**還能退就交回處理中，退到上限就標待人處理**（規格第 8 節）。

        「標待人處理」是這條路唯一的出口——流程不會自己繞下去。
        """
        max_return = store.limit_of(self.conn, "max_return", MAX_ISSUE_RETURNS)
        if new_count >= max_return:
            with store.tx(self.conn):
                self.conn.execute(
                    store.SQL_ISSUE_SET_AWAITING,
                    ("issue_return_limit", store.now(), issue["id"]))
                store.record_decision(self.conn, scan_id, "issue.awaiting_human",
                                      target_id=issue["id"],
                                      detail={"return_count": new_count,
                                              "max_return": max_return})
            report["awaiting"].append({"issue": issue["id"], "return_count": new_count,
                                       "reason": "issue_return_limit"})
            return
        # **重派到「退回後要去的那一棒」**（ISSUE_DESIGNING：重複整個流程——
        # spec 第 4(b) 步「未生效就在同一張單上重複上一個流程」）。
        # 寫死 ISSUE_HANDLING 會讓 task 的 stage 跟 issue 的 state 不一致
        # → 角色交的那一棒跟引擎等的不是同一棒 → 退件、流程卡住。
        task_id = self._create_task_for_issue_state(issue["id"], workflow.ISSUE_DESIGNING)
        if task_id:
            report["dispatched"].append({"issue": issue["id"], "task": task_id})

    def _create_task_for_issue_state(self, issue_id: str, state: str,
                                     note: str = "") -> Optional[str]:
        """為 ISSUE 的下一棒建立 task 與 outbox。

        誰接（規格第 8 節）：
        - `handling`／`building` → PLANNER（回答或建立關聯工單）。
        - `adjudicating` → **原發起者**（驗證結果，結案或附原因退回）。
        """
        issue = workflow.load_issue(self.conn, issue_id)
        if issue is None:
            return None
        contract = workflow.ISSUE_STATES.get(state) or {}
        role = contract.get("role")
        if not role:
            return None
        if role == "initiator":
            session_id = issue["initiator_session"] or ""
            assigned_role = issue["initiator_role"] or ""
        else:
            # **只派給現在能接單的席位**（2026-11-27 使用者裁決）：
            # 席位有人但正在忙 → 這張 ISSUE 等下一趟 tick，不塞進別人的回合。
            #
            # **歸屬鎖（2026-12-14 DEC-032）**：同一張 ISSUE 的同一棒重派時，
            # 回到上一棒做的那個席位 → 不用讓另一席從頭再做一遍。
            assigned, lock = self._pick_session_for_stage(role, "issue", issue_id, state)
            if assigned is None:
                if lock == "owner_busy":
                    self._journal_owner_lock("issue", issue_id, state,
                                             self._owner_session("issue", issue_id, state),
                                             "owner_busy")
                return None
            if lock in ("owner_used", "owner_gone"):
                self._journal_owner_lock("issue", issue_id, state,
                                         self._owner_session("issue", issue_id, state),
                                         lock)
            session_id = assigned["session_id"]
            assigned_role = role
        if not session_id:
            return None
        # **延後派工的說明**（席位忙時先存起來，補派時要帶上）。
        stashed = self._peek_pending_note(self.conn, "issue", issue_id)
        if stashed and not note:
            note = stashed
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT,
                (task_id, None, issue_id, None, state, session_id, assigned_role,
                 store.now(), store.now()))
            issue = workflow.load_issue(self.conn, issue_id) or issue
            text = self._issue_prompt(
                issue, state, task_id,
                note or self._pending_rejection_note(self.conn, "issue", issue_id))
            self._enqueue_outbox(self.conn, task_id, "dispatch", session_id,
                                 assigned_role, issue_id, text)
            if stashed:
                self._clear_pending_note(self.conn, "issue", issue_id)
        return task_id

    def _skill_of_issue(self, issue: Dict[str, Any]) -> str:
        """ISSUE 搭配的專案 SKILL＝**母工單的**那個（spec：依專案 SKILL 解法）。"""
        work_id = issue.get("work_id")
        if not work_id:
            return ""
        work = workflow.load_work(self.conn, str(work_id))
        return (work or {}).get("skill") or ""

    def _issue_prompt(self, issue: Dict[str, Any], state: str,
                      task_id: str = "", note: str = "") -> str:
        """組 ISSUE 的派工提示詞。

        **必須帶 `task_id`**——回執核對靠它把平台訊息與這次任務對上
        （規格第 7 節）。少了它，ISSUE 的提交**永遠核不過回執**、
        流程會卡在第一筆，而且沒有錯誤訊息。

        **不含工作狀態**：問題、已試方法、完成要求由角色自己查
        `fbflow_read(target_kind=issue)`；這一棒要交的欄位直接列在訊息裡。
        """
        lines = [
            "【FBF ENGINE ISSUE 派工】",
            "task_id: %s" % task_id,
            "issue_id: %s" % issue["id"],
            "expected_version: %d" % int(issue.get("version") or 1),
            "專案 SKILL：%s" % (self._skill_of_issue(issue) or "（未指定）"),
            "",
            "先讀這張 ISSUE 的**正本快照**（問題、已試方法、完成要求）："
            "fbflow_read(target_kind=issue, target_id=%s)。" % issue["id"],
            "",
            "## 現在這一棒：要交的東西",
            "",
        ]
        lines.extend(prompts.contract_lines(workflow.issue_stage_contract(state), brief=True))
        method_notes = prompts.issue_method_note(state)
        if method_notes:
            lines.append("")
            lines.append("## 方法（怎麼做這件事）")
            lines.extend("- %s" % item for item in method_notes)
        lines += [
            "",
            "## 怎麼交",
            "用 MCP 工具回報（不是 CLI）。",
            "  fbflow_report_issue(task_id, issue_id, expected_version, payload, message_id)",
            "  - payload 要含上面「現在這一棒」列出的每一個欄位。",
            "  - stage 可留空：引擎依 task_id 判斷這一棒。",
            "",
            "讀取：",
            "  fbflow_read(target_kind=issue, target_id=%s)" % issue["id"],
            "  fbflow_status()",
        ]
        if note:
            lines += ["", note]
        return "\n".join(lines)

    def _linked_works_closed(self, issue: Dict[str, Any]) -> bool:
        """關聯工單是不是都結案了。

        規格第 8 節：「關聯工單全結案後，原發起者驗證結果」——
        還沒結案就交給發起者驗收，等於讓他驗一個沒做完的東西。
        """
        try:
            linked = json.loads(issue.get("linked_work_ids") or "[]")
        except (TypeError, ValueError):
            linked = []
        if not isinstance(linked, list) or not linked:
            return True
        for work_id in linked:
            row = self.conn.execute(
                "SELECT state FROM works WHERE id = ?", (str(work_id),)).fetchone()
            if row is None or row["state"] != workflow.CLOSED:
                return False
        return True

    def _dispatch_issues(self, report: Dict[str, Any]) -> None:
        """把沒有在跑的 ISSUE 派出去（spec 第 4(b) 步）。

        - `raised`：發起者已經把問題交上來 → 引擎推進到**解法設計中**，交給 THINKER。
        - `designing`：THINKER 出兩個獨立 SUBAGENT 的解法。
        - `handling`：PLANNER 選一案並填**對策**。
        - `building`：WORKER 依對策執行並自檢。
        - `adjudicating`：**等關聯工單全部結案**才交給原發起者驗證。
        - 已標待人處理（退回達上限）→ 不派工，等人裁決。
        """
        rows = self.conn.execute(
            "SELECT * FROM issues WHERE state <> ? AND awaiting_human = 0 ORDER BY id",
            (workflow.ISSUE_CLOSED,)).fetchall()
        for row in rows:
            issue = dict(row)
            if self.conn.execute(
                    store.SQL_TASK_COUNT_OPEN_BY_ISSUE,
                    (issue["id"],)).fetchone()["n"]:
                continue
            state = issue["state"]
            if state == workflow.ISSUE_RAISED:
                # 發起者已交問題 → 引擎推進到解法設計中（這一棒沒有要交件的內容）
                with store.tx(self.conn):
                    self.conn.execute(
                        "UPDATE issues SET state = ?, version = version + 1, updated_at = ?"
                        " WHERE id = ? AND version = ?",
                        (workflow.ISSUE_DESIGNING, store.now(), issue["id"],
                         int(issue["version"])))
                state = workflow.ISSUE_DESIGNING
            elif state == workflow.ISSUE_ADJUDICATING and not self._linked_works_closed(issue):
                continue
            task_id = self._create_task_for_issue_state(issue["id"], state)
            if task_id:
                report["dispatched"].append({"issue": issue["id"], "task": task_id})
            else:
                role = (workflow.ISSUE_STATES.get(state) or {}).get("role") or ""
                # **歸屬鎖（DEC-032）**：仍歸屬某席位、那席位現在忙 → 等它。
                if self._owner_lock_state("issue", issue["id"], state) == "owner_busy":
                    self._notify_owner_locked("issue", issue["id"], state, report)
                    continue
                if role and role != "initiator":
                    # **席位忙 ≠ 沒人接手**（2026-11-27 使用者裁決「一張一張派」）：
                    # 忙 → 等下一趟 tick；沒人認領席位 → 才要出聲找人。
                    if self._seat_block_reason(role) == "busy":
                        self._notify_deferred("issue", issue["id"], state, role, report)
                    else:
                        self._notify_unassigned("issue", issue["id"], state, role, report)

    # ------------------------------------------------------------ 回執

    def _verify_receipt(self, submission: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """查平台回執。**查不到不等於完成。**

        回執核對要五項全中（規格第 7 節）：task_id 對得上、message 由被指派 session 產生、
        時間在派工後、平台標示完成、**message_id 未被其他 submission 使用**。
        缺任一項 → `unverified`，不建立可信 run，不推進。

        **沒有 message_id 也算缺項**（回執無從核對），不是「免驗」。

        回傳的 dict 帶一個 `permanent` 旗標：
        - `permanent=False`（預設）→ 暫時性，標 `unverified`，下一輪再查。
        - `permanent=True` → 重試沒用（回執被別的提交用過），要退回要求重交。
        """
        message_id = submission.get("message_id") or ""
        if not message_id:
            return {"verified": False, "reason": "receipt.message_id_missing",
                    "permanent": True,
                    "reason_detail": "提交沒有帶平台 message ID，無法核對回執"}

        # 這條回執必須是「這一筆提交專屬」的。
        # message_id 被別的 submission 用過 → 這不是可信回執（規格第 7 節）。
        reused = self.conn.execute(
            "SELECT id FROM submissions WHERE message_id = ? AND id <> ? LIMIT 1",
            (message_id, submission["id"])).fetchone()
        if reused is not None:
            return {"verified": False, "reason": REASON_RECEIPT_MESSAGE_REUSED,
                    "permanent": True,
                    "reason_detail": "message %s 已被提交 %s 用過"
                                      % (message_id, reused["id"])}
        existing = self.conn.execute(
            "SELECT id, task_id FROM receipts WHERE session_id = ? AND message_id = ?",
            (submission["session_id"], message_id)).fetchone()
        if existing is not None and existing["task_id"] != submission["task_id"]:
            return {"verified": False, "reason": REASON_RECEIPT_MESSAGE_REUSED,
                    "permanent": True,
                    "reason_detail": "message %s 已被任務 %s 的回執用過"
                                      % (message_id, existing["task_id"])}

        task = store.fetch_task(self.conn, submission["task_id"])
        if task is None:
            return None
        role_row = self.conn.execute(
            store.SQL_ROLE_BY_SESSION, (submission["session_id"],)).fetchone()
        agent = (role_row["agent"] if role_row else "opencode") or "opencode"
        # 路由跟派工同一套規則：看 handle 前綴，不看 roles.agent
        # （THINKER 席位 agent 欄記 opencode、實際卻是 host 終端裡的 Claude——
        #  照 agent 欄路由會拿 term_ handle 去問 OpenCode，永遠 unverified）。
        if platform.is_host_handle(submission["session_id"]):
            agent = "claude"
        if self.verifier is not None:
            verify = self.verifier
        else:
            verify = receipts.verifier_for(agent)
        dispatched_at = self._dispatched_at(task["id"])
        submitted_at = submission["created_at"]
        try:
            result = verify(self.endpoint, submission["session_id"], message_id,
                             task["id"], dispatched_at, submitted_at, self.binary)
        except Exception as exc:  # noqa: BLE001  # 理由：回執查詢失敗要把原例外寫出來（不能只寫『查詢失敗』）
            # **把例外寫出來**（2026-12-04 live 實測）：舊版只寫「回執查詢失敗」
            # → 「程式壞了」跟「平台查不到」長得一樣 → 流程靜靜卡住，
            # 日誌裡只有 `unverified`，看不出真正原因是程式炸了。
            return {"verified": False, "reason": receipts.UNVERIFIED,
                    "reason_detail": "回執查詢失敗：%s: %s"
                                     % (type(exc).__name__, exc)}
        if isinstance(result, dict):
            result.setdefault("permanent", False)
        return result

    def _dispatched_at(self, task_id: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT created_at FROM outbox WHERE task_id = ? ORDER BY id LIMIT 1",
            (task_id,)).fetchone()
        return row["created_at"] if row else None

    def _record_receipt(self, submission: Dict[str, Any],
                        receipt: Dict[str, Any]) -> str:
        """寫下可信回執。

        **唯一鍵衝突時要回傳既有那筆的真實 ID**——
        回傳剛產生但根本沒寫進去的 ID，會讓裁決紀錄指向一筆不存在的回執。
        （重用情形已經在 `_verify_receipt` 擋掉；這裡是防禦性處理。）
        """
        receipt_id = "R-" + uuid.uuid4().hex[:12]
        message_id = receipt.get("message_id") or ""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO receipts(id, task_id, session_id, message_id, model_id,"
            " context_id, completed_at, verified_at) VALUES (?,?,?,?,?,?,?,?)",
            (receipt_id, submission["task_id"], submission["session_id"],
             message_id, receipt.get("model_id") or "",
             receipt.get("context_id") or "", receipt.get("finish") or "",
             store.now()))
        if cur.rowcount == 0:
            row = self.conn.execute(
                "SELECT id FROM receipts WHERE session_id = ? AND message_id = ?",
                (submission["session_id"], message_id)).fetchone()
            return row["id"] if row else ""
        return receipt_id

    def _bump_work_version(self, submission: Dict[str, Any]) -> None:
        """退回時讓**目標單**版本 +1——角色才能用新的 message_id / 新版本重交。

        **ISSUE 也必須 +1**（原本只處理 works）：ISSUE 退件後版本不動 →
        角色用同一個版本重交 → 撞上 `(task_id, session_id, stage, expected_version)`
        的唯一約束 → `submit_issue` 回傳原本那筆（已退件的）submission →
        **這張 ISSUE 再也推不動**（實測會卡死）。
        """
        work_id = submission.get("work_id")
        if work_id:
            row = self.conn.execute(store.SQL_WORK_VERSION_BY_ID,
                                    (work_id,)).fetchone()
            if row is not None:
                store.bump_version(self.conn, "works", work_id, int(row["version"]))
            return
        issue_id = submission.get("issue_id")
        if issue_id:
            row = self.conn.execute("SELECT version FROM issues WHERE id = ?",
                                    (issue_id,)).fetchone()
            if row is not None:
                store.bump_version(self.conn, "issues", issue_id, int(row["version"]))

    def _deadline_of(self, submission: Dict[str, Any]) -> Optional[float]:
        row = self.conn.execute("SELECT created_at FROM submissions WHERE id = ?",
                                (submission["id"],)).fetchone()
        if row is None:
            return None
        try:
            started = time.mktime(time.strptime(row["created_at"], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            return None
        return started + UNVERIFIED_DEADLINE_SECONDS

    def _mark_submission(self, submission_id: str, status: str,
                         gaps: List[str],
                         details: Optional[List[Dict[str, Any]]] = None) -> None:
        self.conn.execute(
            store.SQL_SUBMISSION_SET_STATUS,
            (status, json.dumps(gaps, ensure_ascii=False), store.now(), submission_id))
        if status == SUB_REJECTED:
            # **每一次退件都留下 LOG**（使用者規則 2026-11-24）：
            # 退件單據的完整副本、退件原因、為了哪個欄位退件、退的是誰的件。
            self._write_rejection_log(submission_id, gaps, details or [])
        if status in (SUB_APPLIED, SUB_REJECTED, SUB_STALE):
            # **角色有回應 → 逾時連續計數歸零**（2026-12-14 DEC-032 的安全閥）。
            # 連續被收掉 3 次才停，是要抓「一直不交件」；
            # 交件被退件**也是回應**（它有在做事，只是做得不對）→ 不該被算進去。
            row = self.conn.execute(
                "SELECT work_id, issue_id FROM submissions WHERE id = ?",
                (submission_id,)).fetchone()
            if row is not None:
                if row["work_id"]:
                    self._reset_stall_streak("work", row["work_id"])
                elif row["issue_id"]:
                    self._reset_stall_streak("issue", row["issue_id"])

    def _write_rejection_log(self, submission_id: str, gaps: List[str],
                             details: List[Dict[str, Any]]) -> None:
        """寫一筆**退件 LOG**（`rejection_log` 表）。

        **為什麼要這張表**：退件紀錄原本只散在 `decisions.detail` 與 `submissions.gaps`，
        「退的是誰的件、為了哪個欄位退、當下那份單據長什麼樣」都要自己拼 →
        拼不出來就沒辦法復盤（復盤要拿退件紀錄當證據）。

        欄位對應（使用者指定）：
        - **退件單據的完整副本** → `target_snapshot`（工單／ISSUE 當下的整列）
          ＋ `payload`（被退的那次交件內容）。
        - **退件原因** → `reason`（缺口代碼的人可讀說明）＋ `gaps`（原始代碼）。
        - **為了哪個欄位退件** → `fields`（逐欄位解說裡的欄位名）。
        - **退的是誰的件** → `session_id` ＋ `role` ＋ `short_name`。
        """
        row = self.conn.execute(store.SQL_SUBMISSION_BY_ID,
                                (submission_id,)).fetchone()
        if row is None:
            return
        target_kind = "issue" if row["issue_id"] else "work"
        target_id = row["work_id"] or row["issue_id"] or ""
        if target_kind == "work":
            snapshot = workflow.load_work(self.conn, target_id) or {}
        else:
            snapshot = workflow.load_issue(self.conn, target_id) or {}
        seat = self.conn.execute(
            "SELECT role, short_name FROM roles WHERE session_id = ?",
            (row["session_id"],)).fetchone()
        fields: List[str] = [str(item["field"]) for item in details if isinstance(item, dict) and item.get("field")]
        reason = "；".join(workflow.GAP_HINTS.get(gap, gap) for gap in gaps)
        self.conn.execute(
            "INSERT INTO rejection_log(target_kind, target_id, submission_id, stage,"
            " session_id, role, short_name, gaps, fields, reason, payload,"
            " target_snapshot, details, project_code, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (target_kind, target_id, submission_id, row["stage"] or "",
             row["session_id"] or "",
             (seat["role"] if seat else ""),
             (seat["short_name"] if seat else ""),
             json.dumps(list(gaps), ensure_ascii=False),
             json.dumps(fields, ensure_ascii=False),
             reason, row["payload"] or "{}",
             json.dumps(snapshot, ensure_ascii=False, default=str),
             json.dumps(details, ensure_ascii=False, default=str),
             project.current_code(self.conn),
             store.now()))
        if target_kind == "work":
            self._maybe_trigger_premise_check(target_id, row["stage"] or "", gaps)

    # ------------------------------------------- 10.9.1 前提攻擊（觸發）

    def _premise_counter_name(self, work_id: str, stage: str,
                              gap_code: str) -> str:
        return "premise_failures:%s:%s:%s" % (work_id, stage, gap_code)

    def _maybe_trigger_premise_check(self, work_id: str, stage: str,
                                     gaps: List[str]) -> bool:
        """**同一道閘門第二次失敗 → 觸發前提檢驗**（10.9.1）。

        判準寫死：同一張工單、同一棒（階段）、同一缺口代碼，
        在 `rejection_log` 累計出現第 **2** 次時觸發。
        第 1 次不觸發；不同棒或不同代碼各算各的。
        同一張單**已有待檢驗紀錄**時不重複觸發、不覆寫。
        **已檢驗完成後重新計數**（完成那一筆會把該計數歸零）。
        """
        work = workflow.load_work(self.conn, work_id)
        if work is None or not stage:
            return False
        record = workflow.premise_record(work)
        if record.get("status") == workflow.PREMISE_STATUS_PENDING:
            return False
        for code in gaps:
            if not code:
                continue
            name = self._premise_counter_name(work_id, stage, code)
            count = self._counter_value(name) + 1
            self._counter_set(name, count)
            if count < 2:
                continue
            payload = {
                "status": workflow.PREMISE_STATUS_PENDING,
                "gate_stage": stage,
                "gap_code": code,
                "failure_count": count,
                "triggered_at": store.now(),
                "premise": "",
                "evidence": "",
                "verdict": "",
                "checked_at": "",
            }
            self.conn.execute(
                "UPDATE works SET premise_check = ?, updated_at = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), store.now(), work_id))
            store.journal(self.conn, workflow.JOURNAL_PREMISE_CHECK_TRIGGERED,
                          work_id, detail={"work_id": work_id,
                                           "gate_stage": stage,
                                           "gap_code": code,
                                           "failure_count": count})
            return True
        return False

    def _clear_awaiting(self, work_id: str) -> None:
        """解除工單的「停等人」標記。

        **為什麼套用成功就要解除**：那個標記是「這一棒卡住了，等人來處理」。
        這一棒既然已經收件、驗過回執、並往前推進，就沒有東西需要人處理了。

        不解除的後果很靜默：下一棒（例如 PLANNER）的 task 建不出來
        （`_create_task_for_state` 看到 `awaiting_human` 就回頭），
        工單就停在原地、沒有錯誤訊息、也沒有下一個人接手——最難查的那種卡住。
        """
        self.conn.execute(
            "UPDATE works SET awaiting_human = 0, awaiting_reason = NULL, updated_at = ?"
            " WHERE id = ? AND awaiting_human <> 0",
            (store.now(), work_id))

    def _rejection_note(self, gaps: List[str], kind: str = "work",
                        detail: str = "",
                        details: Optional[List[Dict[str, str]]] = None,
                        task_hint: str = "") -> str:
        """退件說明：**哪個欄位不標準、為什麼、標準是什麼、範例長什麼樣**。

        光丟缺口代碼不夠——角色看不懂就改不對（規格第 5 節：
        穩定缺口代碼、缺哪個欄位與可行下一步）。

        `details` 來自 `workflow.explain_form()`：它照**同一份契約**逐欄位檢查
        這一筆交件，所以講的就是守衛真正擋下的那一格。

        `task_hint` 說明 task_id 從哪裡來——派工訊息裡有 task_id，
        但**喚醒訊息刻意不帶 task_id**（帶了會被回執核對當成假回執），
        那邊要改成「用 fbflow_status() 查」。
        """
        noun = "ISSUE" if kind == "issue" else "工單"
        hint = task_hint or "用上面那個 task_id"
        lines = ["【退件】這一棒被退回，請依下面的缺口重新交件（%s）：" % hint]
        explained = set()
        # **總判類的缺口**（verdict.fail／partial）：不是表單欄位問題，
        # 但同樣要講清楚「哪個欄位、為什麼、標準是什麼」。
        verdict_details = []
        for gap in gaps:
            item = workflow.explain_verdict(gap)
            if item is not None:
                verdict_details.append(item)
        for item in (verdict_details or []) + list(details or []):
            explained.add(item.get("code") or "")
            lines.append("  - 欄位 `%s`：%s"
                         % (item.get("field") or "?", item.get("problem") or "不標準"))
            standard = item.get("standard") or ""
            if standard:
                lines.append("      標準：%s" % standard)
            example = item.get("example") or ""
            if example:
                lines.append("      範例：%s" % example)
        for gap in gaps:
            if gap in explained:
                continue
            hint = workflow.GAP_HINTS.get(gap, "")
            lines.append("  - %s%s" % (gap, ("｜" + hint) if hint else ""))
        if detail:
            lines.append("  引擎實際擋下的原因：%s" % detail)
        lines.append("%s 版本已 +1；請先用 fbflow_read 重新讀%s，"
                     "再照「現在某一棒」段落列的欄位重交。"
                     % (noun, noun))
        lines.append("**表單以外的欄位是附加項**——引擎不檢查它們，"
                     "也不會因為它們退件；把表單裡的欄位照標準填好就行。")
        return "\n".join(lines)

    def _target_of(self, submission: Dict[str, Any]) -> Tuple[str, str, str]:
        """這一筆提交屬於哪一張單、它現在是什麼狀態。"""
        if submission.get("work_id"):
            work = workflow.load_work(self.conn, submission["work_id"])
            return "work", submission["work_id"], (work or {}).get("state", "")
        issue_id = submission.get("issue_id")
        if issue_id:
            issue = workflow.load_issue(self.conn, issue_id)
            return "issue", issue_id, (issue or {}).get("state", "")
        return "", "", ""

    def _redispatch_rejected(self, submission: Dict[str, Any], gaps: List[str],
                              scan_id: str, report: Dict[str, Any],
                              detail: str = "") -> None:
        """**退回不等於卡住**：永久性問題被退件後，要重新派一棒並講清楚缺什麼。

        沒有這一步：角色交完就結束回合（它只收到「已收到」），
        沒有人告訴它「要重交」→ 單子靜靜停住、沒有錯誤訊息。
        守衛退件走的 `_redispatch_after_rejection` 就是這件事；
        **回執／context 永久失敗這一條路原本漏了**（實測會卡死）。

        `detail` 是引擎實際擋下的原因（例：message X 已被提交 S-000016 用過）
        ——**要帶給角色**，否則它只知道「換一個 id」卻不知道原來那個撞到誰。
        """
        task = store.fetch_task(self.conn, submission["task_id"])
        if task is None:
            return
        kind, target_id, _state = self._target_of(submission)
        if kind == "work":
            work = workflow.load_work(self.conn, target_id)
            if work is not None:
                self._redispatch_after_rejection(work, task, gaps, scan_id, report,
                                                 detail=detail)
        elif kind == "issue":
            issue = workflow.load_issue(self.conn, target_id)
            if issue is not None:
                self._redispatch_issue_after_rejection(issue, task, gaps, scan_id, report)

    def _human_decision_base(self, kind: str, target_id: str) -> int:
        """**上一次人類裁決的 decision 序號**（沒有就用 0）。

        用途：退件上限只算「人類裁決之後」的退件次數。

        **為什麼要這樣算**（2026-12-01 live 實測）：人裁決「再給一次機會」，
        舊寫法卻把**全部歷史**退件算進來 → 上限早已被過去用完
        → 人明明放行了，下一次退件**立刻**又停 → **「再給一次機會」其實給了 0 次**。
        """
        row = self.conn.execute(
            "SELECT MAX(id) AS last FROM decisions"
            " WHERE action LIKE 'awaiting.%' AND target_id = ?",
            (target_id,)).fetchone()
        try:
            return int(row["last"] or 0)
        except (TypeError, ValueError):
            return 0

    def _rejection_count(self, kind: str, target_id: str, state: str) -> int:
        """**這一階段被退件幾次**（會讓引擎停等人裁決的那種退件）。

        **只算「內容退件」**（2026-12-01 live 實測）：`receipt.message_reused`
        是**重放防護**——角色用同一個 message_id 又交了一次。
        那是「傳輸層沒照契約走」，**不是內容不合格**；把它算進上限，
        角色手滑重交一次就會燒光退件預算 → 真正做好的工作被引擎判死
        （實測：W-010 在 rework_build 被退 4 次，其中 2 次是重放防護，
        上限 3 → 直接標待人處理、停派）。

        **2026-12-26 使用者裁示（DEC-060）：格式類退件也不計。**
        引擎守衛退的**表格／欄位／形狀**問題不該燒掉「停等人」的預算——
        否則**一次表格填錯**就讓工作流停下來等人裁決，而那個裁決要人跑一條
        CLI 指令（live 實例 W-014：verify 的 evidence 形狀不符 → 連退 4 次 →
        標待人裁決 → **卡了 12 小時**才有人發現）。

        也只算**人類裁決之後**的退件（見 `_human_decision_base`）。
        """
        base = self._human_decision_base(kind, target_id)
        rows = self.conn.execute(
            "SELECT gaps FROM decisions WHERE action = 'rejected'"
            " AND target_id = ? AND from_state = ? AND id > ?",
            (target_id, state, base)).fetchall()
        count = 0
        for row in rows:
            gaps = json.loads(row["gaps"] or "[]")
            if any(workflow.gap_class(gap) == "content" for gap in gaps):
                count += 1
        return count

    def _format_rejection_count(self, kind: str, target_id: str, state: str) -> int:
        """**這一階段被「格式類」退件幾次**（表格沒填對那一類）。

        **為什麼要有這個數**（2026-12-26 DEC-060）：
        格式類退件不計入「停等人」預算——但**不能完全沒有上限**，
        否則角色一直填錯就會無限繞圈。這個數是**防呆**用的，
        超過它才升級成人看得見的議題（見 `_redispatch_stage_rejection`）。
        """
        base = self._human_decision_base(kind, target_id)
        rows = self.conn.execute(
            "SELECT gaps FROM decisions WHERE action = 'rejected'"
            " AND target_id = ? AND from_state = ? AND id > ?",
            (target_id, state, base)).fetchall()
        count = 0
        for row in rows:
            gaps = json.loads(row["gaps"] or "[]")
            classes = set(workflow.gap_class(gap) for gap in gaps)
            if "content" not in classes and "format" in classes:
                count += 1
        return count

    @staticmethod
    def _field_hint(details: Optional[List[Dict[str, str]]]) -> str:
        """把逐欄位解說壓成一段「照這樣改」的提示（2026-12-26 DEC-060）。

        **為什麼要這段**：格式類退件停下來時，若只丟一句「請裁決」，
        人得自己回去猜哪一欄、什麼形狀才算對——那正是這次卡 12 小時的原因。
        停下來時**直接附上標準與範例**。
        """
        lines: List[str] = []
        for item in (details or [])[:3]:
            field = item.get("field") or "?"
            problem = item.get("problem") or "不標準"
            lines.append("  - 欄位 `%s`：%s" % (field, problem))
            standard = item.get("standard") or ""
            if standard:
                lines.append("      標準：%s" % standard)
            example = item.get("example") or ""
            if example:
                lines.append("      範例：%s" % example)
        if not lines:
            return ""
        return ("這是**表格形狀**問題（不是工作本身有問題）——照下面改就好：\n"
                + "\n".join(lines))

    def _notify_awaiting_human(self, kind: str, target_id: str, state: str,
                                reason_code: str, count: int,
                                report: Dict[str, Any],
                                what: str = "被退件",
                                hint: str = "") -> None:
        """**引擎自己把單子停等人裁決 → 要問人，不是靜靜停住**（2026-12-01）。

        live 實測 17:04：W-010 因退件上限被標 `submit_rejected`，
        **journal 裡沒有任何一筆**（錯誤只寫進 tick 報告，會被下一輪覆蓋）
        → 停擺了一個多小時完全沒人知道，是人自己去查出來的。

        現在：寫 journal（每個 (單, 狀態) 只記一次）＋ 把**可執行的下一步**
        寫進訊息裡（跟 DEC-014 決策 6 同一個原則：訊息必須說清楚下一步）。

        `hint`（2026-12-26 DEC-060）：**格式類**退件停下來時，
        要附上「錯在哪一欄、照什麼改」——那是**契約形狀**問題，
        不是工作有問題；只丟一句「請裁決」會讓人無從下手。
        """
        label = "工單" if kind != "issue" else "ISSUE"
        message = ("%s %s 在 %s %s %d 次，引擎已停止派工等人裁決。"
                   "放行指令：`python3 fbf.py --project <專案路徑> awaiting resolve"
                   " --id %s --action revise --reason \"<理由>\"`"
                   % (label, target_id, state, what, count, target_id))
        if hint:
            message = "%s\n%s" % (message, hint)
        flag = "awaiting_notified:%s:%s:%s" % (kind, target_id, state)
        with store.tx(self.conn):
            if store.counter_mark_once(self.conn, flag):
                store.journal(self.conn, "%s.awaiting_human" % kind, target_id,
                              detail={"kind": kind, "state": state,
                                      "reason_code": reason_code,
                                      "rejections": count, "message": message})
        report["errors"].append(message)

    def _mark_awaiting_stalled(self, kind: str, target_id: str, task: sqlite3.Row,
                               streak: int, report: Dict[str, Any]) -> None:
        """**連續逾時收掉達上限 → 標待人裁決**（2026-12-14 DEC-032 的安全閥）。

        與退件上限（`MAX_STAGE_REJECTIONS`）同一個形狀：流程轉不出去時，
        不要無限期繞圈 —— 停下來、寫 journal、**把可執行的下一步說給人聽**。
        """
        table = "works" if kind == "work" else "issues"
        state = task["stage"] or ""
        with store.tx(self.conn):
            self.conn.execute(
                store.SQL_WORK_SET_TABLE_AWAITING % table,
                ("stalled_limit", store.now(), target_id))
        self._notify_awaiting_human(kind, target_id, state, "stalled_limit",
                                     streak, report, what="被逾時收掉")

    def _redispatch_stage_rejection(self, kind: str, target: Dict[str, Any],
                                    task: sqlite3.Row, gaps: List[str], scan_id: str,
                                    report: Dict[str, Any], detail: str = "",
                                    details: Optional[List[Dict[str, str]]] = None
                                    ) -> None:
        """退件後**重新派一棒**（同一階段、同一角色），並把缺什麼講清楚。

        **為什麼一定要有這一步**：守衛是在 tick 裡跑的，角色交件當下只會收到
        「已收到，狀態由協調器推進」。退件結果是**事後**才有的——
        沒有重新派工，沒有人知道要重交，工單就靜靜停在原地、沒有錯誤訊息。

        退件次數有上限（不允許無限繞圈）：超過就標待人處理。

        工單與 ISSUE 走同一條流程，差別只有目的地：哪張表、哪句訊息、
        以及用哪一個派工函式（`_create_task_for_state` 對
        `_create_task_for_issue_state`）。
        """
        is_work = kind == "work"
        target_id = target["id"]
        state = target["state"]
        count = self._rejection_count(kind, target_id, state)
        format_count = self._format_rejection_count(kind, target_id, state)
        # **兩種預算**（2026-12-26 DEC-060）：
        # - 內容類退件（門檻被放寬、層級不歸屬…）→ 照舊 3 次上限 → 停等人。
        # - 格式類退件（表格沒填對）→ **不計入上面那個預算**；
        #   走自己的預算（MAX_STAGE_FORMAT_ROUNDS），到上限才升級，
        #   而且升級時**附上「錯在哪一欄、照什麼改」**。
        content_over = count > MAX_STAGE_REJECTIONS
        format_over = (not content_over) and format_count > MAX_STAGE_FORMAT_ROUNDS
        if content_over or format_over:
            reason_code = "submit_rejected" if content_over else "format_loop"
            with store.tx(self.conn):
                self.conn.execute(
                    store.SQL_WORK_SET_TABLE_AWAITING
                    % ("works" if is_work else "issues"),
                    (reason_code, store.now(), target_id))
                # **收掉那一棒 → 釋放席位**（2026-12-14 DEC-033）。
                #
                # **為什麼要收**：這張單現在**等人裁決**，不是「還在等角色交件」。
                # 留著開著的 task 會讓那個席位看起來「手上還有單」→
                # 依「一張一張派」，**其他單的同一個角色就都派不出去**。
                #
                # live 實測（2026-12-14 17:24～18:17）：W-031 的 verify 棒退件
                # 達上限 → task 留著開著 → THINKER 席位被占住 → W-030 的 verify 棒
                # 整整等了一小時，最後靠人裁決 + `_heal_rejected_tasks` 才自癒。
                #
                # **收掉不會丟失工作**：那一棒交過的內容都在正本與 rejection_log，
                # 人裁決之後引擎會**重新派同一棒**（版本 +1，角色重讀正本再交）。
                if task is not None and task["id"]:
                    store.cancel_task(self.conn, task["id"])
                    store.journal(self.conn, "task.awaiting_decision", task["id"],
                                  session_id=task["assigned_session"],
                                  detail={"kind": kind, "target_id": target_id,
                                          "state": state, "rejections": count,
                                          "format_rejections": format_count,
                                          "reason": reason_code})
            if is_work:
                report["errors"].append(
                    "工單 %s 在 %s 階段%s，標待人處理"
                    "（那一棒已收掉、席位已釋放；裁決後會重派同一棒）"
                    % (target_id, state,
                       ("退件 %d 次" % count) if content_over
                       else ("格式退件 %d 次" % format_count)))
            else:
                report["errors"].append(
                    "ISSUE %s %s，標待人處理"
                    "（那一棒已收掉、席位已釋放；裁決後會重派同一棒）"
                    % (target_id, ("退件 %d 次" % count) if content_over
                       else ("格式退件 %d 次" % format_count)))
            self._notify_awaiting_human(
                kind, target_id, state, reason_code,
                count if content_over else format_count, report,
                what=("被退件" if content_over else "被退件（都是表格形狀問題）"),
                hint=("" if content_over else self._field_hint(details)))
            return

        # 舊的那一棒收掉（角色改交新的 task）
        with store.tx(self.conn):
            store.cancel_task(self.conn, task["id"])

        note = self._rejection_note(gaps, kind, detail if is_work else "", details)
        if is_work:
            task_id = self._create_task_for_state(target_id, state, self.conn,
                                                  bump=False, note=note)
        else:
            task_id = self._create_task_for_issue_state(target_id, state, note=note)
        if task_id:
            report["dispatched"].append({kind: target_id, "task": task_id,
                                         "note": "rejected"})
        else:
            # **席位忙 → 這一趟派不出去 → 退件理由不能跟著消失**
            # （2026-11-30，補引擎缺口①）。
            #
            # **為什麼要存**：退件理由是角色下一次重交時**唯一**的線索。
            # 沒有這行 → 席位一忙，角色下一次拿到的是一句沒頭沒尾的提示詞
            # → 它交出同樣的東西再被退一次 → 白繞一圈。
            # （逾時重派那一路本來就有存，見 `_redispatch_stalled_task`；
            #  **退件這一路漏了** → 兩條路徑不一致，資訊在延後中遺失。）
            self._stash_pending_note(kind, target_id, note)

    def _redispatch_after_rejection(self, work: Dict[str, Any], task: sqlite3.Row,
                                    gaps: List[str], scan_id: str,
                                    report: Dict[str, Any],
                                    detail: str = "",
                                    details: Optional[List[Dict[str, str]]] = None
                                    ) -> None:
        """工單退件後重新派一棒（流程見 `_redispatch_stage_rejection`）。"""
        self._redispatch_stage_rejection("work", work, task, gaps, scan_id, report,
                                         detail, details)

    def _redispatch_issue_after_rejection(self, issue: Dict[str, Any], task: sqlite3.Row,
                                          gaps: List[str], scan_id: str,
                                          report: Dict[str, Any],
                                          details: Optional[List[Dict[str, str]]] = None
                                          ) -> None:
        """ISSUE 退件後重新派一棒（理由與工單同一套）。"""
        self._redispatch_stage_rejection("issue", issue, task, gaps, scan_id, report,
                                         "", details)

    # ------------------------------------------------------------ 派工

    def _pending_rejection_note(self, conn: sqlite3.Connection, kind: str,
                                target_id: str, task_hint: str = "") -> str:
        """這張單有沒有「退件了、還沒重交過」？有的話把缺什麼帶進派工提示詞。

        **為什麼要在派工時講**：角色讀不到上一輪的對話，提示詞又不帶狀態
        （spec 第 70 行）——沒有這段，它會以為自己還沒交過，然後交出同樣的東西。
        live 實測：THINKER 收到重派後回「引擎壞了，我不重交」，
        因為派工裡沒有說清楚「上次被退是因為重用上一輪的 context id」。
        """
        info = workflow.last_rejection(conn, kind, target_id)
        if not info:
            return ""
        return self._rejection_note(info.get("gaps") or [], kind,
                                    info.get("error") or "",
                                    info.get("gap_details") or [],
                                    task_hint=task_hint)

    def _pending_note_key(self, kind: str, target_id: str) -> str:
        return "pending_note:%s:%s" % (kind, target_id)

    def _stash_pending_note(self, kind: str, target_id: str, note: str) -> None:
        """**延後派工的說明先存起來**（2026-11-27）。

        席位忙 → 這張單這一趟派不出去 → 說明（例：逾時重派的原因）
        會跟著消失。存進正本，之後補派時再帶上——**資訊不因為延後而遺失**。
        """
        if not note:
            return
        with store.tx(self.conn):
            store.set_setting(self.conn, self._pending_note_key(kind, target_id), note)

    def _peek_pending_note(self, conn: sqlite3.Connection, kind: str,
                            target_id: str) -> str:
        """看有沒有「延後派工要帶的說明」（不清掉）。"""
        return store.get_setting(conn, self._pending_note_key(kind, target_id), "")

    def _clear_pending_note(self, conn: sqlite3.Connection, kind: str,
                             target_id: str) -> None:
        conn.execute("DELETE FROM settings WHERE key = ?",
                     (self._pending_note_key(kind, target_id),))

    def _create_task_for_state(self, work_id: str, state: str,
                               conn: sqlite3.Connection,
                               bump: bool = True,
                               note: str = "") -> Optional[str]:
        """為下一個狀態建立 task 與 outbox，並把工單轉到該狀態。

        `bump=True` 會一併把工單版本 +1（派工本身就是一次狀態變更）；
        `bump=False` 用在「套用提交的同一個交易裡」，那裡版本已經 +1 過了。

        `note` 是附加在派工提示詞尾端的說明（退件時用來講清楚缺什麼）。
        """
        role = (workflow.WORK_STATES.get(state) or {}).get("role")
        if not role:
            return None
        # **9.2b：靜態檢查基礎還沒建好 → 不派施工單**（先派建基礎棒）。
        # 派施工單的兩條路（`_apply_work_submission` 直接建下一棒、
        # `_dispatch_pending` 補派）**都走這裡** → 不會漏。
        if state == workflow.BUILD:
            if not self._lint_setup_ready():
                return None
            # **已有設定檔的專案：不動設定檔，只把既有規則登記進表**（冪等）。
            self._register_existing_lint_rules(self._lint_language())
        work = workflow.load_work(conn, work_id)
        if work is None:
            return None
        if int(work.get("awaiting_human") or 0):
            return None

        # **10.9.5：先分開再串行**——同一個檔案同一時間只准一名施工者寫。
        #
        # 只有**施工棒**（`build`／`rework_build`）受這條管：
        # 設計／驗收設計／驗收／裁決都不寫檔案 → 不檢查、也不被擋。
        #
        # 被擋時：**這一棒不派**，工單留在原狀態，下一趟巡檢再試；
        # 占用者完成或取消後，下一趟自動派得出去（不需要人介入）。
        shared_files: List[str] = []
        if state in (workflow.BUILD, workflow.REWORK_BUILD):
            shared_files = workflow.shared_files_of(work, self.root)
            holders = self._open_build_holders(conn, exclude_work_id=work_id)
            overlap: List[str] = []
            blocked_by = ""
            for holder in holders:
                common = sorted(set(shared_files) & set(holder["files"]))
                if common:
                    overlap.extend(common)
                    if not blocked_by:
                        blocked_by = holder["work_id"]
            if overlap:
                store.journal(conn, workflow.JOURNAL_SHARED_FILE_WAIT, work_id,
                              detail={"files": sorted(set(overlap)),
                                      "blocked_by": blocked_by,
                                      "stage": state,
                                      "note": "同一個檔案有人在寫 → 這一棒先不派"})
                return None

        # **只派給現在能接單的席位**（2026-11-27 使用者裁決）：
        # 席位有人但正在忙 → 這張單等下一趟 tick（`_dispatch_pending` 會再來）。
        #
        # **歸屬鎖（2026-12-14 DEC-032）**：同一張單的**同一棒**重派時，
        # 回到上一棒做的那個席位 → 它手上有前因後果（做過的檔案、踩過的坑），
        # 不用讓另一席整包重做一遍。
        assigned, lock = self._pick_session_for_stage(role, "work", work_id, state)
        # **10.8d 換過執行者 → 不准派回原來那個人**（不准派回原執行者充數）。
        # 沒有別的可用席位時 → 留著未派工，等人處理。
        excluded = store.get_setting(self.conn, self._stuck_excluded_key(work_id), "")
        if assigned is not None and excluded and assigned["session_id"] == excluded:
            assigned = self._pick_free_session_excluding([role], {excluded})
            lock = "owner_replaced"
        if assigned is None:
            if lock == "owner_busy":
                # 歸屬席位還在、但它現在忙 → **這一棒等它**，不派給別人。
                # （派給別人＝兩席接力重做，就是 DEC-032 記的那個病。）
                self._journal_owner_lock("work", work_id, state,
                                         self._owner_session("work", work_id, state),
                                         "owner_busy")
            return None
        if lock in ("owner_used", "owner_gone"):
            # `owner_used`：回到原席位（這就是防重複開工的那一下）。
            # `owner_gone`：歸屬席位已經不在（解綁／換綁）→ 鎖失效，改派別人。
            # 這**不算**重複開工：原來那個人已經不在這台機器上了。
            self._journal_owner_lock("work", work_id, state,
                                     self._owner_session("work", work_id, state),
                                     lock)
        # **延後派工的說明**：之前因為席位忙沒派出去、說明先存在正本裡
        # → 這一棒補派時要把它帶上（資訊不因為延後而遺失）。
        stashed = self._peek_pending_note(conn, "work", work_id)
        if stashed and not note:
            note = stashed
        task_id = store.next_id(conn, "tasks", "T", 6)
        conn.execute(
            "INSERT INTO tasks(id, work_id, issue_id, stage, assigned_session, assigned_role,"
            " status, shared_files, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?, 'open', ?, ?, ?)",
            (task_id, work_id, None, state, assigned["session_id"], role,
             json.dumps(shared_files, ensure_ascii=False),
             store.now(), store.now()))
        conn.execute(
            "UPDATE works SET state = ?, assigned_session = ?, assigned_role = ?,"
            " version = version + ?, updated_at = ? WHERE id = ?",
            (state, assigned["session_id"], role, 1 if bump else 0, store.now(), work_id))

        # 重讀工單：版本剛 +1，提示詞要帶的是**新版本**。
        work = workflow.load_work(conn, work_id) or work

        # WORKER 的產出放在**自己簡稱**命名的資料夾（spec 第 71 行）。
        output_dir = ""
        if role == "WORKER":
            short_name = assigned.get("short_name") or ""
            output_dir = ("%s/" % short_name) if short_name else ""

        contract = workflow.stage_contract(state)
        # **帶上前人的經驗（WI）**：同一批工作拆成多張工單時，
        # 前面那張踩過的坑要帶到後面那幾張（2026-11-26 使用者裁決）。
        #
        # **投遞範圍由 `workflow.instructions_for` 一處判定**（8.5b）：
        # 格式類（`kind='contract'`）全部角色都投遞（含思考者）；
        # 判斷類維持現行投遞範圍（WORKER 棒與 PLANNER 的驗收方式設計棒）。
        # 這裡只把「我是誰、現在哪一棒」交給它判。
        instructions = workflow.instructions_for(conn, work, role=role, state=state)
        # **引擎版本落後 → 提醒人重連**（2026-11-26）。
        # 這個 session 的 MCP server 是它啟動時那一版；引擎升級後它仍是舊版
        # → 新增的工具它看不到也用不了。
        engine_hint = ""
        status = self.session_engine_status(assigned["session_id"])
        if status.get("stale"):
            engine_hint = status.get("hint") or ""
        extra = note or self._pending_rejection_note(conn, "work", work_id)
        # **本專案既有的錯誤型態清單**（2026-12-31 完整規劃 10.3b 的裁決提示詞）：
        # 修錯誤的工單在裁決棒要**逐字沿用**既有的型態寫法——
        # 清單直接帶在提示詞裡，代理就不會自己改寫型態躲計數。
        if (state == workflow.ADJUDICATE
                and str(work.get("work_kind") or "") == workflow.WORK_KIND_BUGFIX):
            patterns_text = prompts.render_error_patterns(self.conn)
            if patterns_text:
                extra = ("%s\n\n%s" % (extra, patterns_text)) if extra else patterns_text
        # **驗證段落**（10.5e）：只插在施工、驗收、裁決三棒；
        # **沒有任何檢查列時整段不出現**（不要印空段落）。
        if state in workflow.VERIFICATION_GUARD_STAGES:
            checks = conn.execute(
                "SELECT id, property_text, status, last_result"
                " FROM verification_checks ORDER BY id").fetchall()
            verification_text = prompts.render_verification_prompt(
                [dict(row) for row in checks])
            if verification_text:
                extra = ("%s\n\n%s" % (extra, verification_text)) if extra else verification_text
        # **10.6e：設計、施工、裁決三棒各加一句「岔路要記列」的固定句**
        # （規格逐字照抄；其他段落不要動）。
        if state in (workflow.DESIGN, workflow.BUILD, workflow.ADJUDICATE):
            extra = (("%s\n\n%s" % (extra, prompts.LOG_DECISION_REMINDER))
                     if extra else prompts.LOG_DECISION_REMINDER)
        # **9.1c：施工棒加一句固定句**（規格逐字照抄；其他棒不加）。
        if state == workflow.BUILD:
            extra = (("%s\n\n%s" % (extra, prompts.LINT_RULE_REMINDER))
                     if extra else prompts.LINT_RULE_REMINDER)
        # **2.2d 的詞彙投遞**：**設計棒與驗收設計棒**帶上術語表
        # （工單內容與驗收條款用術語時，意思以此表為準）。
        # **字數有上限**（`prompts.GLOSSARY_MAX_CHARS`）→ 提示詞不會爆掉；
        # 真的爆掉＝整段被安全篩選擋下、角色什麼都收不到。
        # 空間不夠時被擠掉的是**先前的經驗（WI）**，不是這段（比照
        # `platform.build_dispatch_text` 的回填順序）。
        if state in (workflow.DESIGN, workflow.ACCEPTANCE_DESIGN):
            glossary_text = prompts.render_glossary_terms(conn)
            if glossary_text:
                extra = (("%s\n\n%s" % (extra, glossary_text))
                         if extra else glossary_text)
        # **10.8e：卡住判定固定句**（規格逐字照抄；派工提示詞**只加這一句**，
        # 其他棒次不要重複加）。
        extra = (("%s\n\n%s" % (extra, prompts.STUCK_SIDE_EFFECT_REMINDER))
                 if extra else prompts.STUCK_SIDE_EFFECT_REMINDER)
        # **10.9.4：冪等寫檔固定句**（只加在施工棒／重工施工棒）。
        if state in (workflow.BUILD, workflow.REWORK_BUILD):
            extra = (("%s\n\n%s" % (extra, prompts.IDEMPOTENT_WRITE_REMINDER))
                     if extra else prompts.IDEMPOTENT_WRITE_REMINDER)
        # **10.9.6：驗收結論綁定產出內容**（施工棒與驗收棒各一句，原文照抄）。
        if state in (workflow.BUILD, workflow.REWORK_BUILD):
            extra = (("%s\n\n%s" % (extra, prompts.BUILD_PATCH_FROZEN_REMINDER))
                     if extra else prompts.BUILD_PATCH_FROZEN_REMINDER)
        if state == workflow.VERIFY:
            extra = (("%s\n\n%s" % (extra, prompts.VERIFY_PATCH_BOUND_REMINDER))
                     if extra else prompts.VERIFY_PATCH_BOUND_REMINDER)
        # **10.9.7：完成標準就是全部標準**（施工棒與驗收棒，原文照抄）。
        if state in (workflow.BUILD, workflow.REWORK_BUILD, workflow.VERIFY):
            extra = (("%s\n\n%s" % (extra, prompts.CHECK_STANDARD_REMINDER))
                     if extra else prompts.CHECK_STANDARD_REMINDER)
        # **10.9.3：可驗證單位括號固定句**（只加在施工棒／重工施工棒）。
        if state in (workflow.BUILD, workflow.REWORK_BUILD):
            extra = (("%s\n\n%s" % (extra, prompts.BRACKET_REMINDER))
                     if extra else prompts.BRACKET_REMINDER)
        # **10.9.2：復用工具登記固定句**（只加在裁決棒）。
        if state == workflow.ADJUDICATE:
            extra = (("%s\n\n%s" % (extra, prompts.TOOL_PROOF_REMINDER))
                     if extra else prompts.TOOL_PROOF_REMINDER)
        # **10.9.1：待檢驗前提的提示段落**（**條件式**——沒有待檢驗前提就不加，
        # 不准常駐佔篇幅）。
        premise_text = prompts.render_premise_check_prompt(
            workflow.premise_record(work))
        if premise_text:
            extra = (("%s\n\n%s" % (extra, premise_text))
                     if extra else premise_text)
        # **8.8b：設計棒帶上復用工具清單**（切單或設計前先查這張表）。
        #
        # **設計棒的提示詞有字數硬上限**（`workflow.PROMPT_LIMIT`）→
        # 先量一次「不帶工具時還剩多少空間」，再決定帶幾條；
        # 放不下就整段不帶（寧可少帶，不可讓提示詞爆掉——
        # 爆掉＝整段被安全篩選擋下，角色什麼都收不到）。
        if state == workflow.DESIGN:
            extra = self._with_reusable_tools(
                extra, task_id, state, work, contract, role,
                work.get("skill") or "", output_dir, engine_hint)
        text = platform.build_dispatch_text(
            {"id": task_id, "stage": state}, work, contract, role, extra,
            skill=work.get("skill") or "",
            output_dir=output_dir,
            method_notes=prompts.method_note(state),
            instructions=instructions,
            engine_hint=engine_hint)
        self._enqueue_outbox(conn, task_id, "dispatch", assigned["session_id"], role,
                             work_id, text)
        # **說明已經帶出去了** → 清掉存的那份（否則下一棒會重複帶）。
        if stashed:
            self._clear_pending_note(conn, "work", work_id)
        return task_id

    def _with_reusable_tools(self, extra: str, task_id: str, state: str,
                             work: Dict[str, Any], contract: Dict[str, Any],
                             role: str, skill: str, output_dir: str,
                             engine_hint: str) -> str:
        """**設計棒帶上復用工具清單**（8.8b）。

        **字數有硬上限**（`workflow.PROMPT_LIMIT`）→ 先量一次
        「不帶工具時還剩多少空間」，再決定帶幾條工具；
        **剩下的那一半留給 WI**（WI 是唯一可以按預算縮減的段落）。
        連標題都放不下就整段不帶。
        """
        if not prompts.render_reusable_tools_section(self.conn):
            return extra
        base = platform.build_dispatch_text(
            {"id": task_id, "stage": state}, work, contract, role, extra,
            skill=skill, output_dir=output_dir,
            method_notes=prompts.method_note(state),
            instructions=None, engine_hint=engine_hint)
        room = (workflow.PROMPT_LIMIT - len(base)
                - len(workflow.SESSION_IDLE_RULE) - 2)
        section = prompts.render_reusable_tools_section(
            self.conn, budget=max(room // 2, 0))
        if not section:
            return extra
        return ("%s\n\n%s" % (extra, section)) if extra else section

    # ------------------------------------------- 10.9.5 共享檔案（先分開再串行）
    def _open_build_holders(self, conn: sqlite3.Connection,
                            exclude_work_id: str = "") -> List[Dict[str, Any]]:
        """**其他開著的施工派工**（它們正在寫哪些檔案）。

        **只有施工棒算占用者**——設計／驗收設計／驗收／裁決不寫檔案，
        不算占用（規格 10.9.5）。
        """
        rows = conn.execute(
            "SELECT id, work_id, shared_files FROM tasks"
            " WHERE status = 'open' AND stage IN (?, ?)",
            (workflow.BUILD, workflow.REWORK_BUILD)).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            work_id = row["work_id"] or ""
            if exclude_work_id and work_id == exclude_work_id:
                continue
            files = self._task_shared_files(conn, row)
            if files:
                out.append({"task_id": row["id"], "work_id": work_id,
                            "files": files})
        return out

    def _task_shared_files(self, conn: sqlite3.Connection,
                            row: Any) -> List[str]:
        """**這一棒會寫的檔案**（派工紀錄 `tasks.shared_files`）。

        派工紀錄沒有 → 退回用工單的宣告 ＋ 預期產出裡像路徑的元素重算。
        """
        raw = row["shared_files"] if "shared_files" in row.keys() else ""
        try:
            files = json.loads(raw or "[]")
        except (TypeError, ValueError):
            files = []
        if not files:
            work = workflow.load_work(conn, row["work_id"]) if row["work_id"] else None
            if work:
                files = workflow.shared_files_of(work, self.root)
        return [str(item) for item in files if str(item).strip()]

    def _shared_file_multi_writer_problems(self) -> List[Dict[str, Any]]:
        """**共享檔案衝突的巡檢問題列**（10.9.5）。

        掃「**在等施工棒**（卡在 build／rework_build、沒有開著的派工）」
        且「有別張單正在寫同一個檔案」的工單。
        """
        rows = self.conn.execute(
            "SELECT id, state FROM works WHERE state IN (?, ?)"
            " AND COALESCE(superseded_by, '') = ''",
            (workflow.BUILD, workflow.REWORK_BUILD)).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            work_id = row["id"]
            if self.conn.execute(
                    "SELECT 1 FROM tasks WHERE work_id = ? AND status = 'open'",
                    (work_id,)).fetchone():
                continue          # 已經派出去了 → 不是「在等」
            work = workflow.load_work(self.conn, work_id)
            if work is None:
                continue
            files = workflow.shared_files_of(work, self.root)
            if not files:
                continue
            for holder in self._open_build_holders(self.conn,
                                                   exclude_work_id=work_id):
                common = sorted(set(files) & set(holder["files"]))
                if not common:
                    continue
                out.append({
                    "code": workflow.GAP_SHARED_FILE_MULTI_WRITER,
                    "kind": "work", "id": work_id,
                    "message": ("工單 %s 在等施工棒：檔案 %s 正被工單 %s 的施工者寫"
                                "（同一個檔案同一時間只准一名施工者寫）→ "
                                "等對方完成後下一趟自動派出來。"
                                % (work_id, "、".join(common),
                                   holder["work_id"] or "?")),
                    "age_minutes": 0})
                break
        return out

    def _enqueue_outbox(self, conn: sqlite3.Connection, task_id: str, kind: str,                        session_id: str, role: str, target_id: str, text: str) -> int:
        if kind not in ("compact", "global_wake"):
            # **收合提示詞不加收尾規則**：宿主終端那一路的 payload 是
            # **斜線指令本身**（現在只剩 `/compact`；`/clear` 已拿掉，
            # 它會清空對話、把 session 的專屬 UUID 一起清掉），
            # 斜線指令必須是
            # 「訊息開頭、單獨一行」才會被宿主當指令執行（官方文件：
            # a command is only recognized at the start of your message）→
            # 多一行說明，指令就失效了。
            #
            # **全域喚醒同理**：payload 是 `/FBF_ENGINE_MCP` 指令本身，
            # 加任何說明都會讓它變成普通文字。
            text += "\n\n" + workflow.SESSION_IDLE_RULE
        cur = conn.execute(
            "INSERT INTO outbox(task_id, kind, recipient_session, recipient_role, target_id,"
            " payload, status, attempts, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,0,?,?)",
            (task_id, kind, session_id, role, target_id, text, OUT_QUEUED,
             store.now(), store.now()))
        return int(cur.lastrowid)

    def _grill_pending_requirements(self) -> List[str]:
        """**還沒訪談過、也還沒被確認**的需求 id（依序）。

        這是「這一棒該問什麼」的清單 → 提示詞要把它交給 PLANNER，
        讓它**一次問完**（2026-12-29 決策 2：一場訪談可以涵蓋多條需求）。

        **競賽分歧的需求也要在清單裡**（2026-12-31 完整規劃 10.7e）：
        有 `returned_to_grill` 的競賽、且其後**沒有訪談完成紀錄**的需求 →
        即使已確認、即使訪談過，也要再派一場訪談（把分歧點問清楚）。
        """
        rows = self.conn.execute(
            "SELECT id FROM requirements WHERE confirmed_at IS NULL"
            " AND COALESCE(interview,'')='' ORDER BY id").fetchall()
        ids = [row["id"] for row in rows]
        for requirement_id in self._arena_divergence_requirements():
            if requirement_id not in ids:
                ids.append(requirement_id)
        return ids

    def _grill_target(self) -> Optional[str]:
        """這一棒要訪談**哪條需求**；回 None 代表「不用派」。

        **2026-12-29 DEC-062（這是本輪最大的改動）**：
        舊規則是「**沒有已確認需求**才派 grill」→ 使用者自己先寫好需求再丟進引擎，
        GRILL ME 就**完全不會發生**（live 實測：`tasks` stage='grill' 0 列、
        `submissions` 含 grill 0 筆、`journal` 沒有任何 grill op）。
        新規則：

        1. 有**未確認且未訪談**的需求 → 派（目標＝其中一條）。
        2. 專案還**沒有任何需求** → 派第一次的**專案層級**訪談（目標＝空字串）。
        3. 其餘（需求都訪談過／都確認了／已經訪談過一次專案層級的）→ 不派。

        **為什麼 2 要記在 journal**（避免死循環）：專案層級的訪談交件後，
        若需求還沒建出來 → 條件 2 會一直成立 → 每趟 tick 都重派 → 一直繞圈。
        → 交件時在 journal 記 `grill.notes`（requirement_id 為空），
        這裡看到有過就不再派。

        **退件預算用完的目標不再派**（2026-12-29 決策 2）：
        `grill.target_not_covered` 被退太多次 → 那一棒已收掉、已標待人裁決
        → 這裡跳過它 → **不會無限重派**。
        """
        pending = self._grill_pending_requirements()
        for requirement_id in pending:
            if self._grill_rejection_count(requirement_id) > MAX_STAGE_REJECTIONS:
                continue          # 停等人裁決中 → 不再派
            # **反覆不涵蓋 → 不再派**（2026-12-29 使用者指示）：
            # `target_not_covered` 不阻擋（結束由 PLANNER 判斷），
            # 但沒有上限就會無限重派 → 席位空轉、燒 token、沒有錯誤訊號。
            if self._grill_dispatch_count(requirement_id) >= GRILL_MAX_DISPATCHES:
                self._note_grill_stalled(requirement_id)
                continue          # 超過上限 → 不再派（等人手動補訪談）
            return requirement_id
        if pending:
            return None          # 有待訪談的需求，但都停等人了 → 不派
        total = self.conn.execute(
            "SELECT COUNT(*) AS n FROM requirements").fetchone()["n"]
        if int(total or 0):
            return None          # 有需求、但沒有一條待訪談 → 這段結束
        if self._project_interview_done():
            return None          # 專案層級訪談做過了 → 不要一直重派
        if self._grill_rejection_count("") > MAX_STAGE_REJECTIONS:
            return None          # 專案層級訪談退件太多次 → 停等人裁決
        return ""                # 空字串＝專案層級的第一次訪談

    def _grill_dispatch_count(self, requirement_id: str) -> int:
        """這一條需求**被派過幾次訪談棒**（**自從上次被涵蓋之後**）。

        **被涵蓋過就歸零**（2026-12-29 使用者指示）：需求一旦被 `covers` 涵蓋
        （訪談紀錄寫進去了），它就不再是待訪談的 → 舊的失敗次數不該拖累它。

        **依據**：journal 的 `grill.dispatch`（detail 帶 `requirement_id`）
        與 `grill.notes`（detail 帶 `covers`／`requirements_written`）。
        """
        base = self._grill_covered_seq(requirement_id)
        rows = self.conn.execute(
            "SELECT seq, detail FROM journal WHERE op = 'grill.dispatch'"
            " AND seq > ?", (base,)).fetchall()
        count = 0
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if (detail.get("requirement_id") or "").strip() == requirement_id:
                count += 1
        return count

    def _grill_covered_seq(self, requirement_id: str) -> int:
        """這一條需求**最近一次被涵蓋**的 journal seq（沒有 → 0）。"""
        best = 0
        rows = self.conn.execute(
            "SELECT seq, detail FROM journal WHERE op = 'grill.notes'").fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            written = detail.get("requirements_written") or []
            covers = detail.get("covers") or []
            if requirement_id in written or requirement_id in covers:
                best = max(best, int(row["seq"]))
        return best

    def interview_stalled_requirements(self) -> List[Dict[str, Any]]:
        """**卡在訪談的需求**（被派太多次、一直沒被涵蓋）→ 讓人看得到。

        **人的出口**：`fbf.py requirement confirm --id <需求 ID>
        --interview-file <檔>` 手動補上訪談紀錄 → 那條需求就不再卡住。
        """
        out: List[Dict[str, Any]] = []
        for requirement_id in self._grill_pending_requirements():
            dispatches = self._grill_dispatch_count(requirement_id)
            if dispatches >= GRILL_MAX_DISPATCHES:
                out.append({"requirement_id": requirement_id,
                            "dispatches": dispatches,
                            "reason": "grill.interview_stalled",
                            "hint": "用 `fbf.py requirement confirm --id %s"
                                    " --interview-file <檔>` 手動補訪談紀錄"
                                    % requirement_id})
        return out

    def _note_grill_stalled(self, requirement_id: str) -> None:
        """**卡住了 → 留痕一次**（journal `grill.interview_stalled`）。

        **只留一次**：同一條需求不會每趟 tick 都寫一筆。
        """
        dispatches = self._grill_dispatch_count(requirement_id)
        if dispatches < GRILL_MAX_DISPATCHES:
            return
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'grill.interview_stalled'"
            " AND target_id = ?", (requirement_id,)).fetchall()
        if rows:
            return
        with store.tx(self.conn):
            store.journal(self.conn, "grill.interview_stalled", requirement_id,
                          detail={"requirement_id": requirement_id,
                                  "dispatches": dispatches,
                                  "limit": GRILL_MAX_DISPATCHES,
                                  "note": "這一條需求被派了 %d 次訪談棒都沒被涵蓋"
                                          " → 不再派了（避免無限迴圈）；"
                                          "人可以手動補訪談紀錄。" % dispatches})

    def _grill_rejection_count(self, key: str) -> int:
        """這一場訪談被**內容類**退件幾次（key＝需求 id；專案層級＝空字串）。

        **沿用既有的退件預算機制**（2026-12-26 DEC-060）：
        退件記在 `decisions`（action='rejected'、from_state='grill'），
        分類照 `workflow.gap_class` → **只有內容類才燒預算**
        （形狀沒填對照契約改一次就能過 → 不該讓工作流停下來等人）。
        """
        rows = self.conn.execute(
            "SELECT gaps FROM decisions WHERE action = 'rejected'"
            " AND target_id = ? AND from_state = ?",
            (key, workflow.STAGE_GRILL)).fetchall()
        count = 0
        for row in rows:
            try:
                gaps = json.loads(row["gaps"] or "[]")
            except (TypeError, ValueError):
                continue
            if any(workflow.gap_class(gap) == "content" for gap in gaps):
                count += 1
        return count

    def _project_interview_done(self) -> bool:
        """**專案層級的訪談**做過了沒有（journal 的 `grill.notes`，無需求 id）。"""
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'grill.notes'"
            " ORDER BY seq DESC").fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not (detail.get("requirement_id") or "").strip():
                return True
        return False

    def _grill_requirement_of(self, task_id: str) -> str:
        """這一棒訪談的是**哪條需求**（派工時記在 journal 的 `grill.dispatch`）。

        **需求不在了就不綁**（不要綁錯需求）→ 退回專案層級。
        """
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'grill.dispatch'"
            " AND target_id = ? ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        if row is None:
            return ""
        try:
            requirement_id = (json.loads(row["detail"] or "{}")
                               .get("requirement_id") or "").strip()
        except (TypeError, ValueError):
            return ""
        if not requirement_id:
            return ""
        if not self.conn.execute("SELECT 1 FROM requirements WHERE id = ?",
                                 (requirement_id,)).fetchone():
            return ""
        return requirement_id

    def _grill_needed(self) -> bool:
        """專案是否還需要 GRILL（派訪談棒）。

        **2026-12-29 DEC-062**：判定從「沒有已確認需求」改成
        「有未確認且**未訪談**的需求」或「專案還沒做過第一次訪談」。
        （見 `_grill_target` 的說明。）
        """
        return self._grill_target() is not None

    def _dispatch_grill(self, report: Dict[str, Any]) -> None:
        """四段啟動的第 2 段：派 GRILL 給 PLANNER（訪談→複述→交件）。

        - 已有 open 的 grill task → 不重派。
        - **2026-12-29 DEC-062**：派工條件見 `_grill_target`
          （有未確認且未訪談的需求 → 派；專案還沒訪談過 → 派第一次的）。
        - PLANNER 席位沒綁 session → 等下一輪（`_pick_session` 回 None）。
        - 這是 task 不是 work——`_dispatch_pending` 只掃 works，不會重複。
        """
        target = self._grill_target()
        if target is None:
            # 沒有待訪談的需求 → 收掉還開著的 grill task
            #（需求已確認就是這段的完成訊號）。
            with store.tx(self.conn):
                open_ids = [r["id"] for r in self.conn.execute(
                    store.SQL_TASK_IDS_OPEN_BY_STAGE,
                    (workflow.STAGE_GRILL,)).fetchall()]
                for task_id in open_ids:
                    store.mark_task_done(self.conn, task_id)
                    store.journal(self.conn, "grill.close", task_id,
                                  detail={"reason": "requirement.confirmed"})
            return
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_GRILL,)).fetchone()["n"]:
            return
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return  # PLANNER 沒席位、或正在忙 → 下一輪再試
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_GRILL,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            text = prompts.render_grill_prompt(
                task_id, self.root, self._grill_pending_requirements(),
                target,
                # **競賽分歧**：這一棒是為了問清楚某一場競賽的分歧 →
                # 提示詞帶分歧紀錄、候選摘要與分數、合成結論（10.7e）。
                self._arena_grill_context(target))
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", task_id, text)
            store.journal(self.conn, "grill.dispatch", task_id,
                          session_id=assigned["session_id"],
                          # **這一棒訪談的是哪條需求**（2026-12-29 DEC-062）：
                          # task 表沒有欄位可放 → 記在 journal（task schema 不動）。
                          detail={"requirement_id": target})
        report["dispatched"].append({"grill": task_id, "task": task_id})

    def _arena_grill_context(self, requirement_id: str) -> str:
        """**訪談棒的競賽分歧段**（沒有分歧 → 空字串，整段不出現）。"""
        arena_id = self._arena_divergence_arena(requirement_id)
        if not arena_id:
            return ""
        return prompts.render_arena_divergence_section(arena_id, self.root)

    def _dispatch_arena(self, report: Dict[str, Any]) -> None:
        """**競賽的巡檢**（10.7d／10.7e）。

        - 湊不齊三個不同工作階段的候選 → 這一趟補派（缺的那名等著）。
        - 三名候選交齊但還沒派評判 → 這一趟派評判。
        """
        rows = self.conn.execute(
            "SELECT id FROM design_arena WHERE status = 'open' ORDER BY id").fetchall()
        for row in rows:
            arena_id = str(row["id"])
            candidates = self._arena_candidate_records(arena_id)
            if len(candidates) < workflow.ARENA_CANDIDATE_COUNT:
                models = []
                try:
                    models, _judge = self._arena_models()
                except ValueError:
                    models = []
                if models:
                    for task_id in self._dispatch_arena_candidates(arena_id, models):
                        report["dispatched"].append({"arena_candidate": task_id,
                                                     "task": task_id})
            judge_task = self._arena_maybe_dispatch_judge(arena_id)
            if judge_task:
                report["dispatched"].append({"arena_judge": judge_task,
                                             "task": judge_task})

    def _dispatch_design_notes(self, report: Dict[str, Any]) -> None:
        """**設計決策回報**關卡（2026-12-29 使用者指示）：GRILL 之後、拆單之前。

        使用者要的是「PLANNER 想到、但需求裡沒寫的**品味與設計決策**」，
        附上考慮過的其他選項——那是訪談過程裡才看得到、需求草稿不會記的東西。

        **2026-12-29 使用者指示**：訪談**結束就接這一關**，**不等人確認需求**。
        → targets 的來源多了一個：**有訪談紀錄的需求**（`requirements.interview` 非空）
        → 訪談交件（covers R-001）→ 下一趟 tick 就派這一關 → PLANNER 把清單交給人看
        → 使用者看完再跑 `requirement confirm` → 引擎才派拆單
        （拆單的「需求已確認」條件**不變**）。

        **為什麼這樣不會讓 live NEXTFLOW-MVP 被要求補報歷史需求**：
        那 7 條需求**既沒有訪談紀錄、也已有工單** → 三個來源都不命中 → 不派。

        **守衛（全部機器可查，不靠提示詞自覺）**：
        - 沒有「該回報的需求」→ 不派（三個來源都扣掉已回報過的）。
        - 還有 open 的 decompose task → 不派（**別在進行中的流程中間插一關**）。
        - 還有 open 的 design_notes task → 不重派。
        - PLANNER 席位沒空閒 → 等下一輪。
        """
        targets = self._design_notes_candidates()
        skipped = [rid for rid in self._skipped_requirements() if rid in set(targets)]
        # **派太多次就不再派**（規劃 §2.4a）：這一關硬擋拆單 →
        # 規劃者不交件就永遠卡住 → 必須有上限＋讓人看得見。
        stalled = self._design_notes_stalled_ids(targets)
        for rid in stalled:
            self._note_design_notes_stalled(rid)
        targets = [rid for rid in targets if rid not in set(stalled)]
        if not targets:
            return
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_DECOMPOSE,)).fetchone()["n"]:
            return
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_DESIGN_NOTES,)).fetchone()["n"]:
            return
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return  # PLANNER 沒席位、或正在忙 → 下一輪再試
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_DESIGN_NOTES,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            text = prompts.render_design_notes_prompt(
                task_id, self.root, targets,
                [rid for rid in targets if rid in skipped],
                stalled=[{"requirement_id": rid,
                          "dispatches": self._design_notes_dispatch_count(rid)}
                         for rid in stalled])
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", task_id, text)
            store.journal(self.conn, "design_notes.dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"requirements": targets})
        report["dispatched"].append({"design_notes": task_id, "task": task_id})

    def _dispatch_decompose(self, report: Dict[str, Any]) -> None:
        """四段啟動的第 4 段：人類同意（需求已確認）→ 提示 PLANNER 分解建工單。

        守衛（全部機器可查，不靠提示詞自覺）：
        - 沒有已確認需求 → 不派（第 2 段還沒完成）。
        - 有尚未涵蓋的有效需求才派，完成由 PLANNER 交件。
        - 已有 open 的 decompose task → 不重派。
        - PLANNER 席位沒綁 session → 等下一輪。
        """
        confirmed = self.conn.execute(
            store.SQL_REQUIREMENT_COUNT_CONFIRMED
        ).fetchone()["n"]
        if not confirmed:
            return
        pending = self._undecomposed_requirements()
        if not pending:
            return
        # **地圖還沒清空 → 不派拆單**（2026-12-31 完整規劃 §3.6a）。
        # 需求掛了地圖、地圖 `status` 不是 `cleared` → 這一棒不准派。
        # （沒掛地圖的需求照現行流程，不受影響。）
        if self._map_blocked_requirements(pending):
            return
        # **設計決策回報還沒完成 → 不派拆單**（2026-12-29 使用者指示的關卡順序）。
        # 那一關是「GRILL 之後、下一階段之前」——順序是規則的一部分。
        #
        # 判斷綁在**這批需求**上（`_design_notes_covered`）→ 既有專案之後
        # 新增需求時，這一關會被派；完成才放行拆單（不會卡死在閘裡）。
        #
        # **卡住就放行**（規劃 §2.4c）：硬擋加無暴露是最壞組合 →
        # 達上限的需求放行拆單，但**帶警告**（停滯變成可見的風險）。
        stalled: List[Dict[str, Any]] = []
        if not self._design_notes_covered(pending):
            reported = self._reported_requirements()
            uncovered = [rid for rid in pending if rid not in reported]
            stalled_ids = set(self._design_notes_stalled_ids(uncovered))
            if not set(uncovered) <= stalled_ids:
                return          # 還有「沒回報又沒卡住」的 → 照舊硬擋
            stalled = [{"requirement_id": rid,
                        "dispatches": self._design_notes_dispatch_count(rid)}
                       for rid in uncovered]
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_DECOMPOSE,)).fetchone()["n"]:
            return
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return  # PLANNER 沒席位、或正在忙 → 下一輪再試
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_DECOMPOSE,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            text = prompts.render_decompose_prompt(task_id, self.root,
                                                    stalled_design_notes=stalled,
                                                    glossary=prompts.render_glossary_terms(self.conn),
                                                    maps_context=self._decompose_map_context(pending),
                                                    tools_section=prompts.render_reusable_tools_section(self.conn))
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", task_id, text)
            store.journal(self.conn, "decompose.dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"requirements": pending,
                                  "confirmed": self._confirmed_requirement_ids()})
            if stalled:
                # **放行留痕**（規劃 §2.4c）：拆單是在「設計決策回報卡住」的
                # 前提下發出去的 → 事後查得到是誰、哪幾條需求放行的。
                store.journal(self.conn, "design_notes.bypassed", task_id,
                              session_id=assigned["session_id"],
                              detail={"requirements":
                                      [item["requirement_id"] for item in stalled],
                                      "dispatches":
                                      {item["requirement_id"]: item["dispatches"]
                                       for item in stalled},
                                      "note": "設計決策回報卡住（達上限）→ "
                                              "放行拆單並帶警告。"})
        report["dispatched"].append({"decompose": task_id, "task": task_id})

    def _undecomposed_requirements(self) -> List[str]:
        return [row["id"] for row in self.conn.execute(
            "SELECT r.id FROM requirements r WHERE r.confirmed_at IS NOT NULL"
            " AND COALESCE(r.superseded_by,'')='' AND NOT EXISTS"
            " (SELECT 1 FROM works w WHERE w.requirement_id=r.id"
            " AND COALESCE(w.superseded_by,'')='') ORDER BY r.id")]

    def _reported_requirements(self) -> Set[str]:
        """**已經被回報過設計決策**的需求（journal 的 `design_notes.close`）。

        判斷綁在**需求**上，不是「整個專案做過一次」——那樣會讓**既有專案**
        之後新增需求時卡死：這一關因為「已經有工單」而永遠不會再被派、
        拆單又被閘住 → 需求永遠拆不了單。
        """
        reported: Set[str] = set()
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.close'"
            " ORDER BY seq DESC").fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            reported.update(detail.get("requirements") or [])
        return reported

    def _interviewed_requirements(self) -> List[str]:
        """**有訪談紀錄**的需求（`requirements.interview` 非空）。

        **這是「訪談結束就接設計決策回報」的來源**（2026-12-29 使用者指示）：
        訪談交件 → 那一條需求有訪談紀錄 → **下一趟 tick 就派那一關**
        → 不必等使用者確認需求。

        **既有專案不受影響**：live NEXTFLOW-MVP 那 7 條需求**沒有訪談紀錄**
        → 這個來源不命中 → 不會被要求補報歷史需求。
        """
        return [row["id"] for row in self.conn.execute(
            "SELECT id FROM requirements WHERE COALESCE(interview,'')<>''"
            " ORDER BY id")]

    def _skipped_requirements(self) -> List[str]:
        """**被跳過回報**的需求（decompose 進行中才確認的那幾條）。

        那一棒不可能回報它（守衛明講「進行中不插關」），但它照樣被拆成工單
        → 事後要補報，否則這一關的覆蓋有破口。記在 journal 的 `design_notes.skip`。
        """
        skipped: List[str] = []
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.skip'").fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            for rid in detail.get("requirements") or []:
                if rid not in skipped:
                    skipped.append(rid)
        return skipped

    def _confirmed_requirement_ids(self) -> List[str]:
        """所有已確認、且沒被取代的需求。"""
        return [row["id"] for row in self.conn.execute(
            "SELECT id FROM requirements WHERE confirmed_at IS NOT NULL"
            " AND COALESCE(superseded_by,'')='' ORDER BY id")]

    def _requirements_confirmed_after_dispatch(self, task_id: str) -> List[str]:
        """**這一棒派工之後才被確認**的需求（＝進行中才來的那些）。

        用**集合差異**判斷，不用時間戳——同一秒內確認的需求會被時間戳漏掉。
        """
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'decompose.dispatch' AND target_id = ?"
            " ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        if row is None:
            return []
        try:
            known = set(json.loads(row["detail"] or "{}").get("confirmed") or [])
        except (TypeError, ValueError):
            known = set()
        return [rid for rid in self._confirmed_requirement_ids()
                if rid not in known]

    def _design_notes_covered(self, pending: List[str]) -> bool:
        """**這批需求**是不是已經回報過設計決策。"""
        if not pending:
            return False
        return not (set(pending) - self._reported_requirements())

    def _design_notes_dispatch_count(self, requirement_id: str) -> int:
        """這一條需求**被派過幾次設計決策回報棒**（**自上次被回報之後**）。

        **被回報過就歸零**（比照訪談棒）：需求一旦有 `design_notes.close`
        的紀錄，它就不再需要回報 → 舊的失敗次數不該拖累它。

        **依據**：journal 的 `design_notes.dispatch`（detail 帶 `requirements`）
        與 `design_notes.close`（detail 帶 `requirements`）。
        """
        base = self._design_notes_reported_seq(requirement_id)
        rows = self.conn.execute(
            "SELECT seq, detail FROM journal WHERE op = 'design_notes.dispatch'"
            " AND seq > ?", (base,)).fetchall()
        count = 0
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if requirement_id in (detail.get("requirements") or []):
                count += 1
        return count

    def _design_notes_reported_seq(self, requirement_id: str) -> int:
        """這一條需求**最近一次被回報**的 journal seq（沒有 → 0）。"""
        best = 0
        rows = self.conn.execute(
            "SELECT seq, detail FROM journal WHERE op = 'design_notes.close'"
        ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if requirement_id in (detail.get("requirements") or []):
                best = max(best, int(row["seq"]))
        return best

    def _design_notes_stalled_ids(self, candidates: Optional[List[str]] = None) -> List[str]:
        """**卡在設計決策回報的需求**（派太多次、一直沒被回報）。

        `candidates` ＝ 要檢查的需求清單；沒給就用「還沒回報過的需求」。
        """
        if candidates is None:
            candidates = self._design_notes_candidates()
        out: List[str] = []
        for rid in candidates:
            if rid in out:
                continue
            if self._design_notes_dispatch_count(rid) >= DESIGN_NOTES_MAX_DISPATCHES:
                out.append(rid)
        return out

    def design_notes_stalled_requirements(self) -> List[Dict[str, Any]]:
        """**卡在設計決策回報的需求**（規劃 §2.4b）→ 讓人看得到。

        **人的出口**：`fbf.py design-notes complete --id <需求 ID>
        --file <檔>` 手動補上回報 → 那條需求就不再卡住。
        """
        out: List[Dict[str, Any]] = [{"requirement_id": rid,
                        "dispatches": self._design_notes_dispatch_count(rid),
                        "reason": "design_notes.stalled",
                        "hint": "用 `fbf.py design-notes complete --id %s"
                                " --file <檔>` 手動補設計決策回報" % rid} for rid in self._design_notes_stalled_ids()]
        return out

    def _note_design_notes_stalled(self, requirement_id: str) -> None:
        """**卡住了 → 留痕一次**（journal `design_notes.stalled`）。

        **只留一次**：同一條需求不會每趟 tick 都寫一筆。
        """
        dispatches = self._design_notes_dispatch_count(requirement_id)
        if dispatches < DESIGN_NOTES_MAX_DISPATCHES:
            return
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.stalled'"
            " AND target_id = ?", (requirement_id,)).fetchall()
        if rows:
            return
        with store.tx(self.conn):
            store.journal(self.conn, "design_notes.stalled", requirement_id,
                          detail={"requirement_id": requirement_id,
                                  "dispatches": dispatches,
                                  "limit": DESIGN_NOTES_MAX_DISPATCHES,
                                  "note": "這一條需求被派了 %d 次設計決策回報棒都沒被回報"
                                          " → 不再派了（避免無限迴圈）；"
                                          "拆單會帶警告放行，人可手動補回報。"
                                          % dispatches})

    def _design_notes_candidates(self) -> List[str]:
        """**還沒回報過設計決策的需求**（三個來源，依序）。

        - pending：已確認、還沒拆成工單。
        - skipped：decompose 進行中才確認的（事後補報）。
        - interviewed：有訪談紀錄的（訪談結束就接這一關，不等人確認需求）。
        """
        reported = self._reported_requirements()
        pending = [rid for rid in self._undecomposed_requirements()
                   if rid not in reported]
        skipped = [rid for rid in self._skipped_requirements()
                   if rid not in reported]
        interviewed = [rid for rid in self._interviewed_requirements()
                       if rid not in reported]
        targets = pending + [rid for rid in skipped if rid not in pending]
        targets += [rid for rid in interviewed if rid not in targets]
        # **正在走地圖旅程的需求不在這一關**（2026-12-31 完整規劃 §3.5a）：
        # `needs_map=true` → 走地圖那一條路（畫地圖 → 前線 → 畢業）；
        # `needs_map=false` → 照現行流程走設計決策回報與拆單。
        # **地圖清空（或被放棄）之後就回到現行流程**——那一關照跑，拆單才放行。
        journey = self._map_journey_requirements()
        return [rid for rid in targets if rid not in journey]

    def _map_journey_requirements(self) -> Set[str]:
        """**正在走地圖旅程的需求**（地圖還沒清空、也沒被放棄）。

        這些需求**不在「設計決策回報」那一關**——它們先走地圖。
        """
        out: Set[str] = set()
        for row in self.conn.execute(
                "SELECT r.id AS id, m.status AS status FROM requirements r"
                " JOIN maps m ON m.id = r.map_id"
                " WHERE COALESCE(r.map_id,'') <> ''").fetchall():
            if str(row["status"] or "") in ("cleared", "abandoned"):
                continue
            out.add(str(row["id"]))
        return out

    def _design_notes_requirements_of(self, task_id: str) -> List[str]:
        """這一棒處理的是哪幾條需求（派工時記在 journal 的 `requirements`）。

        沒有這筆記錄（例如舊版派的）→ 退回「當下未拆單的需求」。
        """
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'design_notes.dispatch'"
            " AND target_id = ? ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        if row is not None:
            try:
                requirements = json.loads(row["detail"] or "{}").get("requirements") or []
            except (TypeError, ValueError):
                requirements = []
            if requirements:
                return list(requirements)
        return self._undecomposed_requirements()

    # ----------------------------------------- 產能諮詢（DEC-025）

    def _dispatch_capacity_advisory(self, report: Dict[str, Any]) -> None:
        """**席位閒著 + 單子卡住 → 派一棒給 PLANNER，讓它去問人**（2026-12-04）。

        **為什麼要這條**（live 實測 2026-12-04 17:56）：
        巡檢**早就報了**「席位 PLANNER、THINKER 閒著，待做的單全都卡在前置工單
        沒結案→ 產能白放」——但 **journal 是給事後查的，當下沒有人看見**。
        結果：兩個席位各自閒了一個多小時，**沒有任何人問「要不要多開席位」**。

        → 所以光有「量測」不夠，**要有人去敲門**。
        這裡派的那一棒就是敲門：PLANNER 拿到提示詞 → **去問人**
        「要不要多開一個 WORKER 席位／要不要放寬 depends_on／要不要開不依賴前置的單」
        → 用 `fbflow_report_capacity` 回報人的決定 → 引擎才執行。

        **守衛（不靠提示詞自覺）**：
        - 已有 pending 的諮詢 → 不重派（人只該收到一個問題）。
        - 沒有閒置席位、或沒有卡住的單 → 不派（沒有要問的）。
        - 上一張諮詢剛被回覆過（冷卻期內）→ 不派（同一個問題不要反覆問）。
        - PLANNER 席位沒有空閒的 → 等下一輪（它自己正忙著）。

        **這裡不做「多開席位」**：那是**人的決定**，引擎只負責問。
        """
        # 已經有一張在等人回覆 → 不再問第二次。
        if self.conn.execute(
                "SELECT COUNT(*) AS n FROM capacity_advisories WHERE status = 'pending'"
        ).fetchone()["n"]:
            return
        idle_roles = self._idle_roles()
        if not idle_roles:
            return
        blocked = self._blocked_by_dependencies()
        if not blocked:
            return
        # **冷卻**：剛回覆過的（尤其人說「不要」）不要馬上再問同一個問題。
        last = self.conn.execute(
            "SELECT decided_at FROM capacity_advisories"
            " WHERE status = 'answered' ORDER BY id DESC LIMIT 1").fetchone()
        if last and last["decided_at"]:
            if _age_minutes(last["decided_at"]) < CAPACITY_COOLDOWN_MINUTES:
                return
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return  # PLANNER 沒席位、或正在忙 → 下一輪再試
        # **PLANNER 自己也不能有待辦**（2026-12-04）。
        #
        # **為什麼**：這一棒會**佔住 PLANNER 的席位**（它要去問人）→
        # 如果 PLANNER 手上本來就有一張單等著做，佔住它的結果是
        # **那一張單永遠派不出去**。
        # 實測（守門測試 test_dependency_and_scoped_acceptance）：
        # 諮詢棒搶在前面 → PLANNER 的 acceptance_design 棒找不到待辦 → 流程卡住。
        #
        # → **先派正事，產能閒置才有餘裕去問。**
        if not self._seat_is_idle("PLANNER", assigned["session_id"]):
            return
        question = ("席位 %s 閒著，但待做的單（%s）全都卡在前置工單沒結案"
                    "→ 沒有能並行做的單，產能白放。要不要多開席位？"
                    % ("、".join(idle_roles), "、".join(blocked[:8])))
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            advisory_id = store.next_id(self.conn, "capacity_advisories", "CA", 3)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_CAPACITY,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            self.conn.execute(
                "INSERT INTO capacity_advisories(id, task_id, idle_roles, blocked_works,"
                " question, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?, 'pending', ?, ?)",
                (advisory_id, task_id, json.dumps(idle_roles), json.dumps(blocked),
                 question, store.now(), store.now()))
            text = prompts.render_capacity_prompt(task_id, advisory_id, self.root,
                                                   idle_roles, blocked, question)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", advisory_id, text)
            store.journal(self.conn, "capacity.advisory", advisory_id,
                          session_id=assigned["session_id"],
                          detail={"task_id": task_id, "idle_roles": idle_roles,
                                  "blocked_works": blocked, "question": question})
        report["dispatched"].append({"capacity_advisory": advisory_id, "task": task_id})

    def capacity_advisories(self, status: str = "") -> List[Dict[str, Any]]:
        """**產能諮詢的紀錄**（2026-12-04 DEC-025）。

        給人看「現在有沒有人在問產能的事、等誰回覆」用的
        （避免問題送出去沒有人看見——那正是這條路徑要修的洞）。
        """
        sql = "SELECT * FROM capacity_advisories"
        args: List[Any] = []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        rows = self.conn.execute(sql + " ORDER BY id", args).fetchall()
        result: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["idle_roles"] = json.loads(item.get("idle_roles") or "[]")
            item["blocked_works"] = json.loads(item.get("blocked_works") or "[]")
            result.append(item)
        return result

    def _expire_capacity_advisories(self, report: Dict[str, Any]) -> None:
        """**沒人回覆的產能諮詢自己過期**（2026-12-04 DEC-025）。

        **為什麼需要**：諮詢棒是「敲門」，**不會**用 `fbflow_report_work` 交件
        → 在逾時回收那條路徑上它必然看起來像「不回應」。
        但它也不能永遠 pending：**有一張 pending，引擎就不會再問第二次**
        → 問題會被這張沒人管的諮詢**永久擋住**。

        → 所以它自己過期：過期後（且冷卻期也過了）引擎才會再問一次。

        **為什麼不是「一直等」**：人被問過一次就忘了（很常見）→ 一直等下去
        等於這個問題永遠沒被解決。過期重問，比卡死好。
        """
        rows = self.conn.execute(
            "SELECT id, task_id, created_at FROM capacity_advisories"
            " WHERE status = 'pending'").fetchall()
        for row in rows:
            if _age_minutes(row["created_at"]) < CAPACITY_ADVISORY_EXPIRE_MINUTES:
                continue
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE capacity_advisories SET status='expired', updated_at=?"
                    " WHERE id=?", (store.now(), row["id"]))
                if row["task_id"]:
                    self.conn.execute(
                        "UPDATE tasks SET status='cancelled', updated_at=?"
                        " WHERE id=? AND status='open'",
                        (store.now(), row["task_id"]))
                store.journal(self.conn, "capacity.expired", row["id"],
                              detail={"task_id": row["task_id"] or "",
                                      "reason": "沒有人回覆產能諮詢"})
            report["expired_capacity"].append(row["id"])

    def report_capacity(self, task_id: str, session_id: str, decision: str,
                             note: str = "") -> Dict[str, Any]:
        """**PLANNER 回報人的決定**（人問過了、答案回來了）。

        `decision` 是人（透過 PLANNER）的答案：
        - `add_seats`：要加席位（`note` 寫明加哪個角色、幾個，例如「WORKER ×1」）。
        - `keep_as_is`：不加，照現況走（**最常見的答案**——人可能覺得產能夠用）。
        - `open_parallel_work`：要 PLANNER 另外開一張**不依賴前置**的單。
        - `relax_dependency`：要**放寬 depends_on 語意**（spec 變更 → 人的裁決）。

        **這裡只做「加席位」**：放寬 spec 與開新單都是 PLANNER／人的判斷，
        引擎把它記下來（journal）讓人看得見，但不自己動 spec。
        """
        decision = str(decision or "").strip()
        if decision not in CAPACITY_DECISIONS:
            raise ValueError("decision 必須是：" + "／".join(sorted(CAPACITY_DECISIONS)))
        # **先驗證、後消耗**（2026-12-04）。
        #
        # **為什麼**：諮詢是**一次性的機會**——回覆之後它就 answered，
        # 引擎要等冷卻期才會再問一次。
        # 如果先標成 answered 才發現「note 寫不清要加哪個角色」，
        # **這次機會就被白白消耗掉了**，人明明答了，引擎卻當成沒答。
        # → 所以：**先確認這次回覆能不能執行**，不行就**原地退回**，
        # 讓 PLANNER 問清楚再回一次。
        if decision == "add_seats":
            role, count = _parse_seat_request(note)
            if not role:
                raise ValueError(
                    "要加席位的話，note 必須寫清楚加哪個角色、幾個"
                    "（例如「WORKER ×1」）——這次回覆沒有消耗掉，"
                    "請問清楚再回一次")
        with store.tx(self.conn):
            task = self.conn.execute(
                "SELECT * FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
                (task_id, workflow.STAGE_CAPACITY, session_id)).fetchone()
            if task is None:
                raise ValueError("找不到這個 session 的產能諮詢任務")
            # **過期 ≠ 有人回覆過**（2026-12-05 使用者裁決）。
            #
            # 舊版只查 `status='pending'` → 查不到就一律說「已經有人回覆過了」。
            # live 實測（2026-12-04 23:55）：PLANNER 用 `fbflow_report_capacity`
            # 回報人的答案（keep_as_is），引擎卻回「這張產能諮詢已經有人回覆過了」
            # ——但**根本沒有人回覆過**，那張 advisory 是 `expired`（兩小時沒人理）。
            # → PLANNER 因此誤判「這筆結掉了」，人的決定**沒有留下任何紀錄**。
            #
            # 現在**照實際狀態分開講**：
            # - `answered` → 真的有人回覆過了。
            # - `expired`  → 沒有人回覆過，只是**過期**；而且**不准補報**
            #   （過期的單子不開放補報：引擎會在冷卻期後重新發起一張新的）。
            advisory = self.conn.execute(
                "SELECT * FROM capacity_advisories WHERE task_id=?"
                " ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
            if advisory is None:
                raise ValueError("找不到這張產能諮詢")
            if advisory["status"] == "answered":
                raise ValueError(
                    "這張產能諮詢已經有人回覆過了（決策：%s）"
                    % (advisory["decision"] or "（沒寫）"))
            if advisory["status"] == "expired":
                raise ValueError(
                    "這張產能諮詢已經**過期**——它沒有被回覆過（過期不等於有人回覆）。"
                    "過期的單子不開放補報——引擎會在冷卻期過後重新發起一張新的，"
                    "請在那張新的上面回報。")
            if advisory["status"] != "pending":
                raise ValueError("這張產能諮詢現在是 %s，不能回報"
                                % (advisory["status"] or "（不明）"))
            self.conn.execute(
                "UPDATE capacity_advisories SET status='answered', decision=?,"
                " decision_note=?, decided_at=?, updated_at=? WHERE id=?",
                (decision, str(note or ""), store.now(), store.now(), advisory["id"]))
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "capacity.decision", advisory["id"],
                          session_id=session_id,
                          detail={"decision": decision, "note": str(note or ""),
                                  "idle_roles": json.loads(advisory["idle_roles"] or "[]"),
                                  "blocked_works": json.loads(advisory["blocked_works"] or "[]")})
        result = self._apply_capacity_decision(advisory["id"], decision, str(note or ""))
        return result

    def _apply_capacity_decision(self, advisory_id: str, decision: str,
                                  note: str) -> Dict[str, Any]:
        """**照人的決定做事**（`add_seats` → 建立空席位）。

        **為什麼引擎可以直接建席位**：席位本來就**該由人建**
        （`fbf.py role add` 的註解寫得很清楚），而**人已經明確說了要加**——
        這裡只是把那個決定**落地**，不是引擎自己決定要不要加人。
        建立的席位**沒有綁定任何 session** → 仍然要有人（或 session 的
        `fbflow_register`）去認領它。
        """
        created: List[str] = []
        if decision == "add_seats":
            role, count = _parse_seat_request(note)
            if not role:
                raise ValueError(
                    "要加席位的話，note 必須寫清楚加哪個角色、幾個"
                    "（例如「WORKER ×1」）")
            with store.tx(self.conn):
                for _ in range(max(1, count)):
                    short_name = self._next_free_short_name(role)
                    self.conn.execute(
                        "INSERT INTO roles(role, short_name, session_id, agent, status,"
                        " project_code, workdir, created_at, updated_at)"
                        " VALUES (?,?,NULL,?, 'active', ?, '', ?, ?)",
                        (role, short_name, "opencode",
                         store.get_setting(self.conn, "project_code", ""),
                         store.now(), store.now()))
                    store.journal(self.conn, "role.slot", "%s/%s" % (role, short_name),
                                  actor="capacity.advisory",
                                  detail={"advisory_id": advisory_id})
                    created.append("%s/%s" % (role, short_name))
        return {"advisory_id": advisory_id, "decision": decision,
                "created_seats": created,
                "note": ("已建立空席位 %s（還沒有人認領；要有 session 呼叫 "
                         "fbflow_register 認領才會開工）" % "、".join(created)
                         if created else
                         "已記錄你的決定；引擎不動 spec、不自己開新單。")}

    def _next_free_short_name(self, role: str) -> str:
        """**這個角色下一個沒被占用的簡稱**（W1、W2、W3…）。

        **前綴取自角色**（WORKER→W、PLANNER→P、THINKER→T）——
        跟人建立席位時的習慣一致（`fbf.py role add --role WORKER --short-name W1`）。

        已存在的簡稱（含已釋放、還開著的）都不重複 → 席位編號一路累加，
        不會出現「W1 釋放後又冒出另一個 W1」。
        """
        prefix = {"WORKER": "W", "PLANNER": "P", "THINKER": "T"}.get(role, "X")
        used = {str(row["short_name"]) for row in self.conn.execute(
            "SELECT short_name FROM roles WHERE role = ?", (role,)).fetchall()}
        index = 1
        while ("%s%d" % (prefix, index)) in used:
            index += 1
        return "%s%d" % (prefix, index)

    def complete_design_notes(self, task_id: str, session_id: str,
                              notes: str,
                              design_decisions: Optional[List[Any]] = None
                              ) -> None:
        """**「設計決策回報」交件**（2026-12-29 使用者指示）。

        這一關完成 → 下一段（拆單）才會被派。

        `notes` ＝ 給使用者看的那份清單原文。**引擎把它存進 journal**——
        對話會被壓縮、會被關掉，正本得留下痕跡（這是引擎一貫的做法：
        重要的事不只存在對話裡）。

        `design_decisions` ＝ **結構化的設計決策清單**（2026-12-31 完整規劃 10.9.9）——
        每筆四鍵必填（`title`／`state_owner`／`one_way`／`caller_knowledge`）。
        **缺任一判準 → 整份退回**（`design_note.criteria_missing`）。

        journal 裡同時記下**這一棒處理的是哪幾條需求**（`requirements`）——
        「回報過沒有」的判斷就靠它（見 `_design_notes_covered`）。
        """
        if not (notes or "").strip():
            raise ValueError("要交出清單（真的沒有，也要明講「沒有」）")
        # **10.9.9：每項決策都要附三個判準**——缺一項交不進去。
        decisions = list(design_decisions or [])
        problem = workflow.design_decision_problem(decisions)
        if problem:
            raise ValueError("%s：%s" % (workflow.GAP_DESIGN_NOTE_CRITERIA_MISSING,
                                         problem))
        with store.tx(self.conn):
            task = self.conn.execute(
                "SELECT status FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
                (task_id, workflow.STAGE_DESIGN_NOTES, session_id)).fetchone()
            if task is None or task["status"] not in ("open", "done"):
                raise ValueError("找不到此 session 的設計決策回報任務")
            if task["status"] == "done":
                return
            requirements = self._design_notes_requirements_of(task_id)
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "design_notes.close", task_id,
                          session_id=session_id,
                          detail={"notes": notes, "requirements": requirements,
                                  "design_decisions": decisions})

    def record_design_notes(self, requirement_ids: List[str], notes: str,
                            session_id: str = "") -> Dict[str, Any]:
        """**人手动補設計決策回報**（規劃 §2.4b 的人類出口）。

        這一關卡住時（派滿 `DESIGN_NOTES_MAX_DISPATCHES` 次都沒回報）→
        引擎不再重派 → 人可以自己把那份清單寫下來補上。
        **寫進 journal 的 `design_notes.close`** → 「回報過沒有」的判斷
        （`_reported_requirements`）就認它 → 那條需求不再卡住。

        **只追加**（跟 `complete_design_notes` 同一種紀錄形狀），
        補上之後計數歸零（`_design_notes_dispatch_count` 自上次回報起算）。
        """
        ids = [str(x).strip() for x in (requirement_ids or []) if str(x).strip()]
        if not ids:
            raise ValueError("要指定需求編號（--id）")
        if not (notes or "").strip():
            raise ValueError("要交出清單（真的沒有，也要明講「沒有」）")
        with store.tx(self.conn):
            for rid in ids:
                if not self.conn.execute(
                        "SELECT 1 FROM requirements WHERE id = ?", (rid,)).fetchone():
                    raise ValueError("找不到需求 %s" % rid)
            store.journal(self.conn, "design_notes.close", ids[0],
                          session_id=session_id, actor="human",
                          detail={"notes": notes, "requirements": ids,
                                  "note": "人手动補設計決策回報"})
        return {"ok": True, "requirements": ids}

    def complete_grill_notes(self, task_id: str, session_id: str,
                             interview: Any) -> None:
        """**GRILL ME 訪談交件**（2026-12-29 DEC-062）。

        **為什麼要有交件**：訪談原本「沒有 payload 要交」→ 正本裡零痕跡 →
        需求可以被跳過確認、GRILL ME 可以從未被跑過（live 實測）。
        現在訪談要**交件**才收尾 → 正本留得下痕跡、需求確認才有依據。

        **這裡守的是「程序完整性」，不是「訪談夠不夠」**（2026-12-29 補充指示）：
        引擎沒有智能 → 它**判斷不了**「這場訪談夠不夠」。
        它只確認「PLANNER 有沒有把自己還沒解決的點誠實寫下來」
        （形狀不對就不收，缺口代碼逐條指出缺哪一欄）。
        「夠不夠」由 **PLANNER**（frontier 空了沒）與**人**（對不對）判斷。

        **留痕，不阻擋**：`answer` 跟 `recommendation` 一模一樣的題目
        （使用者可能只是照建議按了同意）→ 記進 journal
        `grill.answer_echoes_recommendation`，讓人在 confirm 前看得到。

        **`covers`（2026-12-29 決策 2）**：一場訪談**可以涵蓋多條需求** →
        對 `covers` 裡**存在且未確認**的每一條需求，都把訪談紀錄寫進去
        → 那些需求「已訪談過」→ 不再各自被派一場訪談。

        **結束時機由 PLANNER 決定（2026-12-29 使用者指示）**：
        「GRILL ME 階段由 PLANNER 決定是否結束」→ **引擎不准用
        「還有未決項」「沒涵蓋目標」去擋結束**（那是引擎在替 PLANNER
        判斷「夠不夠」，與「引擎沒有智能」直接衝突）。
        → 那些只**留痕**（journal ＋ 訪談紀錄）→ **人在確認之前看得到**。
        **保留阻擋的**是**資料錯誤**：形狀不對（shape_invalid／
        no_questions／question_unanswered）、`covers` 裡有不存在的 id。

        **引擎管下限，模型管上限**：這裡**沒有任何數量門檻**
        （沒有「至少 N 題」「每題至少 N 字」「至少 M 輪」）——
        那種門檻等於**引擎在管上限**，規定訪談要多少才准收尾。
        下限只有「至少 1 題、答案非空」這種**改一次就能過**的資料檢查。
        """
        # **先確認這一棒是你的**（連棒都不對 → 不算退件、不燒預算）。
        task = self.conn.execute(
            "SELECT status FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
            (task_id, workflow.STAGE_GRILL, session_id)).fetchone()
        if task is None or task["status"] not in ("open", "done"):
            raise ValueError("找不到此 session 的 GRILL 訪談任務")
        if task["status"] == "done":
            return
        gaps, details = workflow.check_interview(interview)
        blocking = workflow.blocking_interview_gaps(gaps)
        if blocking:
            self._reject_grill(task_id, session_id, blocking)
            raise ValueError(workflow.interview_problem_text(
                blocking, [d for d in details if d.get("code") in blocking]))
        covers = workflow.interview_covers(interview)
        unknown = [rid for rid in covers
                   if not self.conn.execute(
                       "SELECT 1 FROM requirements WHERE id = ?", (rid,)).fetchone()]
        if unknown:
            # **資料錯誤**（id 打錯）→ 擋。這不是判斷。
            self._reject_grill(task_id, session_id,
                               [workflow.GAP_GRILL_COVER_UNKNOWN])
            raise ValueError(
                "`covers` 裡有不存在的需求：%s——只列真的存在的需求 id。"
                % "、".join(unknown))
        requirement_id = self._grill_requirement_of(task_id)
        # **2.2b**：詞彙落表前先比對——**同一個術語已有不同定義 → 整場退回**。
        # 這一步在寫任何東西之前做完 → 不會有「套用一半」的狀況。
        glossary_items = workflow.interview_glossary(interview)
        conflicts = self._glossary_conflicts(glossary_items)
        if conflicts:
            self._reject_grill(task_id, session_id,
                               [workflow.GAP_GLOSSARY_DEFINITION_CONFLICT])
            raise ValueError(
                "`%s`：%s——詞彙表裡**這個術語已經有另一個定義**"
                "（%s）。**整場交件退回**（不會偷偷覆蓋你的版本）。"
                "**先跟人確認哪個定義才對**；確定要用新的，"
                "就改用詞彙修訂工具（fbflow_glossary_revise："
                "term／definition／reason）改掉舊定義，"
                "再用原本的訪談紀錄重新交件。"
                % (workflow.GAP_GLOSSARY_DEFINITION_CONFLICT,
                   "、".join(item["term"] for item in conflicts),
                   "；".join("「%s」既有：%s" % (item["term"], item["existing"])
                             for item in conflicts)))
        if requirement_id and requirement_id not in covers:
            # **不阻擋**（2026-12-29 使用者指示）：結束時機由 PLANNER 決定 →
            # 引擎不准用「沒涵蓋」去擋結束 → **訪談照收、只留痕**。
            # 那一條需求還是「未確認且未訪談」→ **下一趟會再被派一棒訪談**。
            with store.tx(self.conn):
                store.journal(self.conn, "grill.target_not_covered", task_id,
                              session_id=session_id,
                              detail={"requirement_id": requirement_id,
                                      "covers": covers,
                                      "note": "訪談照收（結束由 PLANNER 判斷）；"
                                              "這一條需求沒被涵蓋 → "
                                              "下一趟會再被派一棒訪談。"})
        with store.tx(self.conn):
            # **寫進被涵蓋的每一條需求**（存在且**未確認**；已確認的不追溯）。
            #
            # **競賽分歧的例外**（2026-12-31 完整規劃 10.7e）：這條需求有
            # `returned_to_grill` 的競賽 → 訪談紀錄**照寫**（不寫就會一直被
            # 重派同一場分歧訪談），但**不動 `confirmed_at`**（需求已經確認過了，
            # 分歧訪談不是重新確認需求）。
            written: List[str] = []
            divergence_done: List[Dict[str, str]] = []
            for rid in covers:
                row = self.conn.execute(
                    "SELECT confirmed_at FROM requirements WHERE id = ?",
                    (rid,)).fetchone()
                if row is None:
                    continue
                arena_id = self._arena_divergence_arena(rid)
                if (row["confirmed_at"] or "").strip() and not arena_id:
                    continue
                self.conn.execute(
                    "UPDATE requirements SET interview = ? WHERE id = ?",
                    (json.dumps(interview, ensure_ascii=False), rid))
                written.append(rid)
                if arena_id:
                    divergence_done.append({"arena_id": arena_id,
                                            "requirement_id": rid})
            # **2.2b**：詞彙一起落表（與訪談紀錄**同一個交易**）。
            # 出處需求：這一棒被派去訪談的那條需求；
            # 專案層級的訪談 → 只涵蓋一條需求時就記那一條（不猜）。
            glossary_requirement = requirement_id or (
                covers[0] if len(covers) == 1 else "")
            self._apply_glossary(glossary_items, glossary_requirement)
            store.mark_task_done(self.conn, task_id)
            # **正本痕跡**：訪談紀錄整份存 journal（`requirement_id` 空的
            # 就是「專案層級訪談」——不綁錯需求）。
            store.journal(self.conn, "grill.notes", task_id,
                          session_id=session_id,
                          detail={"interview": interview,
                                  "requirement_id": requirement_id,
                                  "covers": covers,
                                  "requirements_written": written})
            # **競賽分歧的訪談做完了**（10.7e）：綁競賽編號留痕 →
            # 這場分歧訪談不會再被重派一次。
            for item in divergence_done:
                store.journal(self.conn, "arena.grill_done", task_id,
                              session_id=session_id,
                              detail={"arena_id": item["arena_id"],
                                      "requirement_id": item["requirement_id"],
                                      "note": "分歧訪談完成；要不要再競賽由規劃者決定"
                                              "（另開新場，觸發判準照 10.7b 重驗）。"})
            # **未決項／假設：上限資訊的可見化**（2026-12-29 使用者指示）。
            # 訪談可以帶著未決項結束（結束由 PLANNER 判斷——引擎管下限、模型管上限）
            # → 引擎**不拿它做通過／不通過的判斷**，只把「還沒解決什麼」
            # **交給人看** → 人在確認之前自己判斷「夠不夠」。
            unresolved = workflow.interview_unresolved(interview)
            if unresolved:
                store.journal(self.conn, "grill.unresolved_declared", task_id,
                              session_id=session_id,
                              detail={"requirement_id": requirement_id,
                                      "rounds": unresolved,
                                      "count": sum(len(item["open"])
                                                   + len(item["assumptions"])
                                                   for item in unresolved),
                                      "note": "上限資訊的可見化：不擋收尾"
                                              "（結束由 PLANNER 判斷）；"
                                              "人會在確認之前看到這些內容。"})
            # **不誠實訊號：上限資訊的可見化**（2026-12-29 補充指示）。
            # 引擎分不出「使用者真的同意」跟「使用者根本沒回話」→
            # 它只指出「這兩段字一樣」，**判斷交給人**（引擎不拿它擋收尾）。
            for echo in workflow.interview_answer_echoes(interview):
                store.journal(self.conn, "grill.answer_echoes_recommendation",
                              task_id, session_id=session_id,
                              detail={"requirement_id": requirement_id,
                                      "question_id": echo["question_id"],
                                      "round": echo["round"]})

    # ------------------------------------------------------------ 競賽（10.7）

    def _arena_dispatch_record(self, task_id: str,
                               op: str = "arena.dispatch") -> Dict[str, Any]:
        """派工紀錄（journal）→ 這一棒對應哪場競賽、哪一名候選、哪個模型。"""
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = ? AND target_id = ?"
            " ORDER BY seq DESC LIMIT 1", (op, task_id)).fetchone()
        if row is None:
            return {}
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            return {}
        return detail if isinstance(detail, dict) else {}

    def _arena_candidate_records(self, arena_id: str) -> Dict[int, Dict[str, Any]]:
        """這場競賽**已派出去的候選**（序號 → 派工紀錄）。"""
        out: Dict[int, Dict[str, Any]] = {}
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'arena.dispatch' ORDER BY seq"
        ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict) or detail.get("arena_id") != arena_id:
                continue
            try:
                index = int(detail.get("candidate_index"))
            except (TypeError, ValueError):
                continue
            out[index] = detail
        return out

    def _arena_judge_task_id(self, arena_id: str) -> str:
        """這場競賽的**評判棒** task id（沒有 → 空字串）。"""
        rows = self.conn.execute(
            "SELECT target_id, detail FROM journal WHERE op = 'arena.judge_dispatch'"
            " ORDER BY seq").fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(detail, dict) and detail.get("arena_id") == arena_id:
                return str(row["target_id"] or "")
        return ""

    def _pick_free_session_excluding(self, roles: Sequence[str],
                                     used: Set[str]) -> Optional[Dict[str, Any]]:
        """挑一個**現在可以接單**、而且不在 `used` 裡的席位。

        競賽的三名候選與評判者都要「不同的工作階段」→ 這裡一個一個挑，
        挑過的 session 進 `used` → 下一名自然換人。
        """
        for role in roles:
            for row in self._seat_candidates(role):
                session_id = str(row.get("session_id") or "")
                if not session_id or session_id in used:
                    continue
                if self._seat_is_free(row.get("role") or role, session_id):
                    return row
        return None

    def _arena_validate_trigger(self, trigger_reason: Any) -> Dict[str, Any]:
        """**驗證觸發理由**（10.7b，形狀寫死）。

        兩條判準任一成立才准開場：
        1. **跨模組**：`top_level_dirs` 去重後至少 2 個。
        2. **不可逆**：`irreversible_kind` 是三種之一，且 `affected_paths` 至少一筆。

        形狀錯 → **同一個缺口代碼**（`arena.trigger_not_met`），訊息指名哪個鍵錯
        （規格明講：不為形狀錯誤另發代号碼）。
        """
        code = workflow.GAP_ARENA_TRIGGER_NOT_MET
        if not isinstance(trigger_reason, dict):
            raise ValueError(  # noqa: TRY004  # 理由：守衛訊息要帶缺口代碼；競賽守衛一律用 ValueError（MCP 層接的就是 ValueError）
                "%s：`trigger_reason` 必須是物件（四個鍵全要：top_level_dirs／"
                "irreversible_kind／affected_paths／detail）。" % code)
        for key in ("top_level_dirs", "irreversible_kind", "affected_paths", "detail"):
            if key not in trigger_reason:
                raise ValueError(
                    "%s：`trigger_reason` 少了「%s」這個鍵（四個鍵全要）。"
                    % (code, key))
        dirs = trigger_reason["top_level_dirs"]
        if (not isinstance(dirs, list) or not dirs
                or not all(isinstance(item, str) and item.strip() for item in dirs)):
            raise ValueError(
                "%s：`top_level_dirs` 必須是非空字串陣列（受影響的頂層目錄名）。" % code)
        for item in dirs:
            if "/" in item or "\\" in item or item.strip() in (".", ".."):
                raise ValueError(
                    "%s：`top_level_dirs` 的「%s」不合法——只寫目錄名本身，"
                    "不含斜線、不含 . 或 ..。" % (code, item))
        kind = trigger_reason["irreversible_kind"]
        if not isinstance(kind, str) or (kind != "" and kind not in
                                         workflow.ARENA_IRREVERSIBLE_KINDS):
            raise ValueError(
                "%s：`irreversible_kind` 只能是空字串或 %s。"
                % (code, "／".join(workflow.ARENA_IRREVERSIBLE_KINDS)))
        paths = trigger_reason["affected_paths"]
        if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
            raise ValueError("%s：`affected_paths` 必須是字串陣列。" % code)
        detail = trigger_reason["detail"]
        if not isinstance(detail, str) or not detail.strip():
            raise ValueError(
                "%s：`detail` 要是一句話（講清為什麼這次選型值得競賽）。" % code)
        cross = len(set(item.strip() for item in dirs)) >= 2
        irreversible = kind in workflow.ARENA_IRREVERSIBLE_KINDS and len(paths) >= 1
        if not (cross or irreversible):
            raise ValueError(
                "%s：兩條觸發判準都不成立——跨模組要列出至少兩個頂層目錄"
                "（現在只有 %s）；不可逆要指明種類、受影響路徑與理由"
                "（現在的種類是「%s」、路徑 %d 筆）。都不成立的話，"
                "這次選型照一般解法設計棒走，不要開競賽。"
                % (code, "、".join(dirs), kind or "（空字串）", len(paths)))
        label = "跨模組" if cross else "不可逆"
        return {
            # **落表的形狀**（四個鍵，規格寫死）：`trigger_reason` **原樣落表**
            # （§10.7b：「開場時由引擎驗證後原樣落表」）——`detail` 記的是
            # 呼叫端給的那句「為什麼這次選型值得競賽」，**不是**引擎推導的
            # 標籤。標籤（跨模組／不可逆）另外放在 `label`，journal 的
            # `arena.opened` 會帶它，兩邊都不丟資訊。
            "stored": {"top_level_dirs": [item.strip() for item in dirs],
                       "irreversible_kind": kind,
                       "affected_paths": list(paths),
                       "detail": detail},
            "original": {"top_level_dirs": [item.strip() for item in dirs],
                         "irreversible_kind": kind,
                         "affected_paths": list(paths),
                         "detail": detail.strip()},
            "label": label,
        }

    def _arena_validate_criteria(self, scoring_criteria: Any) -> List[Dict[str, Any]]:
        """**驗證評分標準**（10.7c：3 至 5 筆、權重加總 100）。"""
        code = workflow.GAP_ARENA_CRITERIA_INVALID
        if not isinstance(scoring_criteria, list):
            raise ValueError(  # noqa: TRY004  # 理由：守衛訊息要帶缺口代碼；競賽守衛一律用 ValueError（MCP 層接的就是 ValueError）
                "%s：`scoring_criteria` 必須是陣列（%d 至 %d 筆）。"
                % (code, workflow.ARENA_CRITERIA_MIN, workflow.ARENA_CRITERIA_MAX))
        if not (workflow.ARENA_CRITERIA_MIN <= len(scoring_criteria)
                <= workflow.ARENA_CRITERIA_MAX):
            raise ValueError(
                "%s：評分標準是 %d 筆——必須 %d 至 %d 筆。"
                % (code, len(scoring_criteria), workflow.ARENA_CRITERIA_MIN,
                   workflow.ARENA_CRITERIA_MAX))
        items: List[Dict[str, Any]] = []
        total = 0
        for number, item in enumerate(scoring_criteria, start=1):
            if not isinstance(item, dict):
                raise ValueError("%s：第 %d 筆不是物件。" % (code, number))  # noqa: TRY004  # 理由：守衛訊息要帶缺口代碼；競賽守衛一律用 ValueError
            name = item.get("name")
            weight = item.get("weight")
            description = item.get("description")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(
                    "%s：第 %d 筆的 `name` 要是非空字串（標準名稱）。" % (code, number))
            if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
                raise ValueError(
                    "%s：第 %d 筆的 `weight` 必須是正整數。" % (code, number))
            if not isinstance(description, str) or not description.strip():
                raise ValueError(
                    "%s：第 %d 筆的 `description` 要是非空字串（怎麼判定）。"
                    % (code, number))
            items.append({"name": name.strip(), "weight": int(weight),
                          "description": description.strip()})
            total += int(weight)
        if total != workflow.ARENA_CRITERIA_WEIGHT_TOTAL:
            raise ValueError(
                "%s：權重加總是 %d——必須等於 %d。"
                % (code, total, workflow.ARENA_CRITERIA_WEIGHT_TOTAL))
        return items

    def _arena_models(self) -> Tuple[List[str], str]:
        """**候選與評判的模型**（從設定表讀；10.7d／10.7e）。

        設定只能由人改 → 代理不准自己寫設定表；設定不對就退回缺口代碼。
        """
        code = workflow.GAP_ARENA_MODEL_UNCONFIGURED
        raw = str(store.get_setting(self.conn, "arena_candidate_models", "") or "").strip()
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = None
        models: List[str] = []
        if isinstance(parsed, list):
            models = [str(item).strip() for item in parsed]
        if (not isinstance(parsed, list)
                or len(models) != workflow.ARENA_CANDIDATE_COUNT
                or not all(models)):
            raise ValueError(
                "%s：設定表 `arena_candidate_models` 要是 JSON 陣列、**恰好 %d 個**"
                "模型名稱字串（現在讀到 %d 個）。設定只能由人改——請人在設定表"
                "填好三名候選模型與評判模型。" % (code, workflow.ARENA_CANDIDATE_COUNT,
                                              len(models)))
        judge = str(store.get_setting(self.conn, "arena_judge_model", "") or "").strip()
        if not judge:
            raise ValueError(
                "%s：設定表 `arena_judge_model` 還沒填（評判者用的模型名稱）。" % code)
        lowered = {item.lower() for item in models}
        if judge.lower() in lowered:
            raise ValueError(
                "%s：評判模型「%s」跟其中一名候選模型相同——評判者必須與三名候選"
                "都不同模型。請人改設定表（`arena_candidate_models`／"
                "`arena_judge_model`）。" % (workflow.GAP_ARENA_JUDGE_SAME_MODEL, judge))
        return models, judge

    def open_design_arena(self, requirement_id: str, trigger_reason: Any,
                          scoring_criteria: Any, session_id: str = "",
                          ignored_model: str = "") -> Dict[str, Any]:
        """**開一場設計競賽**（2026-12-31 完整規劃 10.7b）。

        成功 → `{"ok": True, "arena_id": ...}` 並**立刻派三名候選**。
        失敗 → 丟 `ValueError("`<缺口代碼>：<說明>`")`
        （MCP 層轉成失敗外殼；**不建列、不派工**）。
        """
        requirement_id = str(requirement_id or "").strip()
        if not self.conn.execute("SELECT 1 FROM requirements WHERE id = ?",
                                 (requirement_id,)).fetchone():
            raise ValueError(
                "找不到需求 %s——競賽是**需求層級**的動作，不開在工單上。"
                % requirement_id)
        trigger = self._arena_validate_trigger(trigger_reason)
        criteria = self._arena_validate_criteria(scoring_criteria)
        models, judge_model = self._arena_models()
        existing = self.conn.execute(
            "SELECT id, status FROM design_arena WHERE requirement_id = ?"
            " AND status IN ('open','judged') ORDER BY id", (requirement_id,)).fetchall()
        if existing:
            row = existing[-1]
            raise ValueError(
                "%s：這條需求已經有過競賽（%s，狀態 %s）——要推翻請走需求取代或"
                "決策紀錄取代，不要重開競賽洗掉舊結論。"
                % (workflow.GAP_ARENA_ALREADY_JUDGED, row["id"], row["status"]))
        with store.tx(self.conn):
            arena_id = store.next_id(self.conn, "arena", "ARENA", 3)
            stamp = store.now()
            self.conn.execute(
                "INSERT INTO design_arena(id, requirement_id, trigger_reason,"
                " scoring_criteria, candidates, judge, grafted_items, synthesis,"
                " divergence, status, created_at, updated_at)"
                " VALUES (?,?,?,?, '[]', '', '[]', '', '', 'open', ?, ?)",
                (arena_id, requirement_id,
                 json.dumps(trigger["stored"], ensure_ascii=False),
                 json.dumps(criteria, ensure_ascii=False), stamp, stamp))
            store.journal(self.conn, "arena.opened", arena_id, session_id=session_id,
                          detail={"arena_id": arena_id,
                                  "requirement_id": requirement_id,
                                  "trigger": trigger["original"],
                                  "trigger_label": trigger["label"],
                                  "criteria_count": len(criteria)})
            if str(ignored_model or "").strip():
                store.journal(
                    self.conn, "arena.model_ignored", arena_id, session_id=session_id,
                    detail={"ignored_model": str(ignored_model).strip(),
                            "note": "候選與評判用哪個模型由設定表決定，"
                                    "呼叫端指定的模型一律忽略。"})
        # **接著立刻派三名候選**（10.7b／10.7d）。
        self._dispatch_arena_candidates(arena_id, models)
        return {"ok": True, "arena_id": arena_id, "requirement_id": requirement_id,
                "status": "open", "judge_model": judge_model}

    def _dispatch_arena_candidates(self, arena_id: str,
                                   models: List[str]) -> List[str]:
        """**派三名候選**（10.7d）。

        - 三名候選必須派給**三個不同的工作階段**；湊不到就少派一名，
          下一趟巡檢再補（**不准同一個工作階段連做兩份**）。
        - 每名候選用**自己的模型**（設定表來的，依序對應候選序號）。
        """
        dispatched = self._arena_candidate_records(arena_id)
        used = {str(item.get("session") or "") for item in dispatched.values()}
        task_ids: List[str] = []
        for index in range(workflow.ARENA_CANDIDATE_COUNT):
            if index in dispatched:
                continue
            assigned = self._pick_free_session_excluding(
                ("THINKER", "WORKER", "PLANNER"), used)
            if assigned is None:
                break               # 湊不到 → 等下一趟巡檢再派
            model = models[index] if index < len(models) else ""
            with store.tx(self.conn):
                task_id = store.next_id(self.conn, "tasks", "T", 6)
                self.conn.execute(
                    "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                    " assigned_session, assigned_role, status, dispatch_shape,"
                    " created_at, updated_at)"
                    " VALUES (?,NULL,NULL,NULL,?,?,?, 'open','arena',?,?)",
                    (task_id, workflow.STAGE_ARENA_CANDIDATE,
                     assigned["session_id"], assigned.get("role") or "",
                     store.now(), store.now()))
                text = prompts.render_arena_candidate_prompt(
                    arena_id, index, self.root)
                self._enqueue_outbox(self.conn, task_id, "dispatch",
                                     assigned["session_id"], assigned.get("role") or "",
                                     task_id, text)
                store.journal(
                    self.conn, "arena.dispatch", task_id,
                    session_id=assigned["session_id"],
                    detail={"arena_id": arena_id, "candidate_index": index,
                            "model": model, "task_id": task_id,
                            "session": assigned["session_id"]})
            used.add(str(assigned["session_id"]))
            task_ids.append(task_id)
        return task_ids

    def _dispatch_arena_judge(self, arena_id: str, judge_model: str) -> str:
        """**派評判棒**（10.7e）。

        三名候選交齊才派；**評判必須派給與三名候選都不同的工作階段**；
        湊不到就等（不准候選自己評自己）。
        """
        if self._arena_judge_task_id(arena_id):
            return self._arena_judge_task_id(arena_id)
        used = {str(item.get("session") or "")
                for item in self._arena_candidate_records(arena_id).values()}
        assigned = self._pick_free_session_excluding(
            ("PLANNER", "WORKER", "THINKER"), used)
        if assigned is None:
            return ""
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, dispatch_shape,"
                " created_at, updated_at)"
                " VALUES (?,NULL,NULL,NULL,?,?,?, 'open','arena',?,?)",
                (task_id, workflow.STAGE_ARENA_JUDGE, assigned["session_id"],
                 assigned.get("role") or "", store.now(), store.now()))
            text = prompts.render_arena_judge_prompt(arena_id, self.root)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], assigned.get("role") or "",
                                 task_id, text)
            store.journal(self.conn, "arena.judge_dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"arena_id": arena_id, "model": judge_model,
                                  "task_id": task_id,
                                  "session": assigned["session_id"]})
        return task_id

    def _arena_maybe_dispatch_judge(self, arena_id: str) -> str:
        """**三名候選交齊 → 自動派評判棒**（10.7d：不需要再呼叫任何工具）。"""
        arena = self.conn.execute(
            "SELECT candidates, status FROM design_arena WHERE id = ?",
            (arena_id,)).fetchone()
        if arena is None or arena["status"] != "open":
            return ""
        try:
            candidates = json.loads(arena["candidates"] or "[]")
        except (TypeError, ValueError):
            candidates = []
        indexes = set()
        for item in candidates:
            try:
                indexes.add(int(item.get("candidate_index")))
            except (TypeError, ValueError):
                continue
        if len(indexes) < workflow.ARENA_CANDIDATE_COUNT:
            return ""
        judge_model = str(store.get_setting(self.conn, "arena_judge_model", "") or "").strip()
        if not judge_model:
            return ""          # 設定被清掉了 → 不派（等 人 設定回來）
        return self._dispatch_arena_judge(arena_id, judge_model)

    def complete_arena_candidate(self, task_id: str, session_id: str,
                                 candidate: Any) -> Dict[str, Any]:
        """**競賽候選交件**（10.7d）。

        - **回傳完整性**（10.9.8）：缺 `version` 或 `method` → 呼叫
          `workflow.check_arena_return` → **整份丟棄**（不寫入、不改狀態、
          這一棒維持開著），journal 記 `dispatch.return_discarded`。
        - **自填的 `model` 一律忽略**（落表的是派工紀錄的模型），但在 journal 留痕。
        """
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND stage = ? AND assigned_session = ?",
            (task_id, workflow.STAGE_ARENA_CANDIDATE, session_id)).fetchone()
        if task is None:
            raise ValueError(
                "找不到此 session 的候選任務（%s）——task_id 是不是候選那一棒派的？"
                % task_id)
        dispatch = self._arena_dispatch_record(task_id)
        arena_id = str(dispatch.get("arena_id") or "")
        try:
            index = int(dispatch.get("candidate_index"))
        except (TypeError, ValueError) as exc:
            raise ValueError("這一棒沒有候選序號的派工紀錄——引擎沒有派過這名候選。") from exc
        model = str(dispatch.get("model") or "")
        arena = self.conn.execute(
            "SELECT * FROM design_arena WHERE id = ?", (arena_id,)).fetchone()
        if arena is None:
            raise ValueError("找不到這一場競賽（%s）。" % arena_id)
        if arena["status"] != "open":
            raise ValueError(
                "%s：這一場競賽已經是終態（%s）——不准再交件。"
                % (workflow.GAP_ARENA_ALREADY_JUDGED, arena["status"]))
        if task["status"] == "done":
            return {"ok": True, "arena_id": arena_id, "candidate_index": index,
                    "already": True}
        payload = candidate if isinstance(candidate, dict) else {}
        missing = list(workflow.check_arena_return(payload))
        missing.extend(field for field in ("summary", "design", "tradeoffs", "risks")
                       if not str(payload.get(field) or "").strip())
        if missing:
            with store.tx(self.conn):
                store.journal(
                    self.conn, "dispatch.return_discarded", task_id,
                    session_id=session_id,
                    detail={"stage": workflow.STAGE_ARENA_CANDIDATE,
                            "arena_id": arena_id, "candidate_index": index,
                            "missing": missing,
                            "note": "競賽形狀的回傳缺欄位 → 整份丟棄"
                                    "（不寫入、不改狀態；這一棒維持開著）"})
            raise ValueError(
                "%s：候選交件缺 %s——**整份丟棄**（不寫入、不改狀態；"
                "這一棒維持開著，補齊再交一次）。"
                % (workflow.GAP_DISPATCH_RETURN_INCOMPLETE, "、".join(missing)))
        entry = {"candidate_index": index, "model": model,
                 "version": str(payload.get("version") or "").strip(),
                 "method": str(payload.get("method") or "").strip(),
                 "summary": str(payload.get("summary") or "").strip(),
                 "design": str(payload.get("design") or "").strip(),
                 "tradeoffs": str(payload.get("tradeoffs") or "").strip(),
                 "risks": str(payload.get("risks") or "").strip(),
                 "score": None}
        with store.tx(self.conn):
            try:
                candidates = json.loads(arena["candidates"] or "[]")
            except (TypeError, ValueError):
                candidates = []
            replaced = False
            for position, item in enumerate(candidates):
                try:
                    same = int(item.get("candidate_index")) == index
                except (TypeError, ValueError):
                    same = False
                if same:
                    candidates[position] = entry
                    replaced = True
                    break
            if not replaced:
                candidates.append(entry)
            candidates.sort(key=lambda item: int(item.get("candidate_index") or 0))
            self.conn.execute(
                "UPDATE design_arena SET candidates = ?, updated_at = ? WHERE id = ?",
                (json.dumps(candidates, ensure_ascii=False), store.now(), arena_id))
            store.mark_task_done(self.conn, task_id)
            store.journal(
                self.conn, "arena.candidate_returned", task_id, session_id=session_id,
                detail={"arena_id": arena_id, "candidate_index": index,
                        "model": model,
                        "self_reported_model": str(payload.get("model") or "").strip(),
                        "ignored_self_reported_model":
                            str(payload.get("model") or "").strip(),
                        "note": "交件者自填的模型一律忽略；落表的是派工紀錄的模型。"})
        # **三名交齊 → 立刻派評判棒**。
        judge_task = self._arena_maybe_dispatch_judge(arena_id)
        return {"ok": True, "arena_id": arena_id, "candidate_index": index,
                "model": model, "judge_task_id": judge_task}

    def _arena_validate_scores(self, scores: Any) -> Dict[str, int]:
        """**驗證分數**（10.7e：三個鍵、0 至 100 的整數）。"""
        code = workflow.GAP_ARENA_SCORE_INVALID
        if not isinstance(scores, dict):
            raise ValueError("%s：`scores` 必須是物件（三個候選序號鍵）。" % code)  # noqa: TRY004  # 理由：守衛訊息要帶缺口代碼；競賽守衛一律用 ValueError
        out: Dict[str, int] = {}
        for index in range(workflow.ARENA_CANDIDATE_COUNT):
            key = str(index)
            if key not in scores:
                raise ValueError(
                    "%s：`scores` 少了「%s」這個鍵（三個候選都要有分數）。" % (code, key))
            value = scores[key]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(  # noqa: TRY004  # 理由：守衛訊息要帶缺口代碼；競賽守衛一律用 ValueError
                    "%s：`scores` 的「%s」必須是整數（現在是 %s）。"
                    % (code, key, type(value).__name__))
            if value < 0 or value > 100:
                raise ValueError(
                    "%s：`scores` 的「%s」是 %d——分數是 0 至 100 的百分制。"
                    % (code, key, value))
            out[key] = int(value)
        return out

    def _arena_validate_grafts(self, grafted_items: Any) -> List[Dict[str, Any]]:
        """**驗證嫁接項**（10.7e：1 至 2 筆、欄位齊全、序號 0 至 2）。"""
        code = workflow.GAP_ARENA_GRAFT_MISSING
        if not isinstance(grafted_items, list):
            raise ValueError("%s：`grafted_items` 必須是陣列（1 至 2 筆）。" % code)  # noqa: TRY004  # 理由：守衛訊息要帶缺口代碼；競賽守衛一律用 ValueError
        if not (workflow.ARENA_GRAFT_MIN <= len(grafted_items)
                <= workflow.ARENA_GRAFT_MAX):
            raise ValueError(
                "%s：嫁接項是 %d 筆——必須 %d 至 %d 筆（把值得保留的先記下來，"
                "不准交空陣列）。" % (code, len(grafted_items), workflow.ARENA_GRAFT_MIN,
                                    workflow.ARENA_GRAFT_MAX))
        out: List[Dict[str, Any]] = []
        for number, item in enumerate(grafted_items, start=1):
            if not isinstance(item, dict):
                raise ValueError("%s：第 %d 筆嫁接項不是物件。" % (code, number))  # noqa: TRY004  # 理由：守衛訊息要帶缺口代碼；競賽守衛一律用 ValueError
            source = item.get("from_candidate")
            if isinstance(source, bool) or not isinstance(source, int) \
                    or source < 0 or source >= workflow.ARENA_CANDIDATE_COUNT:
                raise ValueError(
                    "%s：第 %d 筆的 `from_candidate` 要是候選序號 0 至 %d。"
                    % (code, number, workflow.ARENA_CANDIDATE_COUNT - 1))
            for field in ("item", "reason"):
                if not str(item.get(field) or "").strip():
                    raise ValueError(
                        "%s：第 %d 筆的 `%s` 不能空白。" % (code, number, field))
            out.append({"from_candidate": int(source),
                        "item": str(item.get("item") or "").strip(),
                        "reason": str(item.get("reason") or "").strip()})
        return out

    def complete_arena_judge(self, task_id: str, session_id: str, version: str,
                             method: str, scores: Any, requirement_unclear: Any,
                             grafted_items: Any, synthesis: str) -> Dict[str, Any]:
        """**競賽評判交件**（10.7e）。

        - **回傳完整性**（10.9.8）：缺 `version` 或 `method` → 整份丟棄。
        - **分數形狀**（`arena.score_invalid`）與**嫁接守衛**（`arena.graft_missing`）
          不合格 → 競賽維持 `open`，這一棒可以重交。
        - **分歧由引擎算**（交件者不准自己宣告）：最高分減最低分 ≥ 40 分，
          或 `requirement_unclear` 為真 → `returned_to_grill`（退回訪談）。
        """
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND stage = ? AND assigned_session = ?",
            (task_id, workflow.STAGE_ARENA_JUDGE, session_id)).fetchone()
        if task is None:
            raise ValueError(
                "找不到此 session 的評判任務（%s）——task_id 是不是評判那一棒派的？"
                % task_id)
        dispatch = self._arena_dispatch_record(task_id, "arena.judge_dispatch")
        arena_id = str(dispatch.get("arena_id") or "")
        model = str(dispatch.get("model") or "")
        arena = self.conn.execute(
            "SELECT * FROM design_arena WHERE id = ?", (arena_id,)).fetchone()
        if arena is None:
            raise ValueError("找不到這一場競賽（%s）。" % arena_id)
        if arena["status"] != "open":
            raise ValueError(
                "%s：這一場競賽已經是終態（%s）——不准再交件。"
                % (workflow.GAP_ARENA_ALREADY_JUDGED, arena["status"]))
        if task["status"] == "done":
            return {"ok": True, "arena_id": arena_id, "already": True}
        missing = list(workflow.check_arena_return(
            {"version": version, "method": method}))
        if missing:
            with store.tx(self.conn):
                store.journal(
                    self.conn, "dispatch.return_discarded", task_id,
                    session_id=session_id,
                    detail={"stage": workflow.STAGE_ARENA_JUDGE,
                            "arena_id": arena_id, "missing": missing,
                            "note": "競賽形狀的回傳缺欄位 → 整份丟棄"
                                    "（不寫入、不改狀態；這一棒維持開著）"})
            raise ValueError(
                "%s：評判交件缺 %s——**整份丟棄**（不寫入、不改狀態；"
                "這一棒維持開著，補齊再交一次）。"
                % (workflow.GAP_DISPATCH_RETURN_INCOMPLETE, "、".join(missing)))
        score_map = self._arena_validate_scores(scores)
        grafts = self._arena_validate_grafts(grafted_items)
        unclear = (requirement_unclear if isinstance(requirement_unclear, bool)
                   else str(requirement_unclear or "").strip().lower()
                   in ("true", "1", "yes"))
        values = [score_map[str(index)]
                  for index in range(workflow.ARENA_CANDIDATE_COUNT)]
        max_score = max(values)
        min_score = min(values)
        spread = max_score - min_score
        diverged = spread >= workflow.ARENA_DIVERGENCE_SPREAD or unclear
        divergence = {"max_score": max_score, "min_score": min_score,
                      "spread": spread, "requirement_unclear": bool(unclear),
                      "diverged": bool(diverged)}
        judge = {"model": model, "version": str(version or "").strip(),
                 "method": str(method or "").strip(),
                 "scores": score_map, "requirement_unclear": bool(unclear)}
        with store.tx(self.conn):
            try:
                candidates = json.loads(arena["candidates"] or "[]")
            except (TypeError, ValueError):
                candidates = []
            for item in candidates:
                try:
                    index = int(item.get("candidate_index"))
                except (TypeError, ValueError):
                    continue
                if str(index) in score_map:
                    item["score"] = score_map[str(index)]
            self.conn.execute(
                "UPDATE design_arena SET candidates = ?, judge = ?, grafted_items = ?,"
                " synthesis = ?, divergence = ?, status = ?, updated_at = ?"
                " WHERE id = ?",
                (json.dumps(candidates, ensure_ascii=False),
                 json.dumps(judge, ensure_ascii=False),
                 json.dumps(grafts, ensure_ascii=False),
                 str(synthesis or "").strip(),
                 json.dumps(divergence, ensure_ascii=False),
                 "returned_to_grill" if diverged else "judged",
                 store.now(), arena_id))
            store.mark_task_done(self.conn, task_id)
            store.journal(
                self.conn, "arena.returned_to_grill" if diverged else "arena.judged",
                arena_id, session_id=session_id,
                detail={"arena_id": arena_id,
                        "requirement_id": arena["requirement_id"],
                        "divergence": divergence,
                        "scores": score_map,
                        "grafted_items": grafts,
                        "synthesis": str(synthesis or "").strip()})
        return {"ok": True, "arena_id": arena_id, "status": arena["status"],
                "divergence": divergence}

    def _arena_divergence_arena(self, requirement_id: str) -> str:
        """這條需求**還沒訪談完**的分歧競賽編號（沒有 → 空字串）。"""
        if not requirement_id:
            return ""
        rows = self.conn.execute(
            "SELECT id FROM design_arena WHERE requirement_id = ?"
            " AND status = 'returned_to_grill' ORDER BY id", (requirement_id,)).fetchall()
        for row in rows:
            if not self._arena_grill_done(row["id"]):
                return str(row["id"])
        return ""

    def _arena_grill_done(self, arena_id: str) -> bool:
        """這場競賽的分歧訪談**做完了沒有**。"""
        rows = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'arena.grill_done'").fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(detail, dict) and detail.get("arena_id") == arena_id:
                return True
        return False

    def _arena_divergence_requirements(self) -> List[str]:
        """**還沒訪談完的分歧需求**（要再派一場訪談的那幾條）。

        規格 §10.7e：即使已確認、即使訪談過，只要有 `returned_to_grill` 的競賽
        且其後沒有訪談完成紀錄 → 就要再派一場訪談。
        """
        rows = self.conn.execute(
            "SELECT id, requirement_id FROM design_arena"
            " WHERE status = 'returned_to_grill' ORDER BY id").fetchall()
        out: List[str] = []
        for row in rows:
            requirement_id = str(row["requirement_id"] or "")
            if not requirement_id or requirement_id in out:
                continue
            if not self._arena_grill_done(str(row["id"])):
                out.append(requirement_id)
        return out

    def _glossary_conflicts(self, items: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """**詞彙落表前的衝突檢查**（規格 §2.2b）。

        回傳 `[{"term": ..., "given": ..., "existing": ...}, ...]`——
        同一個術語在詞彙表裡**已有另一個定義**的那些筆。

        **只比生效中的列**（`status='active'`）——退場的舊定義不算數
        （那正是修訂工具（2.2c）留下來的形狀）。
        """
        conflicts: List[Dict[str, str]] = []
        for item in items:
            row = self.conn.execute(
                "SELECT definition FROM glossary WHERE term = ? AND status = 'active'",
                (item["term"],)).fetchone()
            if row is None:
                continue
            existing = str(row["definition"] or "").strip()
            if existing != item["definition"]:
                conflicts.append({"term": item["term"],
                                  "given": item["definition"],
                                  "existing": existing})
        return conflicts

    def _apply_glossary(self, items: List[Dict[str, Any]],
                        requirement_id: str = "") -> None:
        """**把訪談交件裡的詞彙落表**（規格 §2.2b）。

        規則：
        - **術語不存在 → 新增一列**。
        - **已存在且定義相同 → 只更新 `updated_at`**（不新增列）。
        - **已存在但定義不同 → 整場退回**（在 `_glossary_conflicts` 擋掉，
          這裡走不到）。

        **呼叫端必須已經在同一個交易裡**——詞彙與訪談紀錄要一起成、
        一起敗（不能套用一半）。
        """
        if not items:
            return
        project_code = store.get_setting(self.conn, "project_code", "")
        for item in items:
            row = self.conn.execute(
                "SELECT id FROM glossary WHERE term = ? AND status = 'active'",
                (item["term"],)).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO glossary(term, definition, aliases, requirement_id,"
                    " project_code, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (item["term"], item["definition"],
                     json.dumps(item.get("aliases") or [], ensure_ascii=False),
                     requirement_id or None, project_code,
                     store.now(), store.now()))
                continue
            self.conn.execute(
                "UPDATE glossary SET updated_at = ? WHERE id = ?",
                (store.now(), row["id"]))

    def revise_glossary_term(self, term: str, definition: str, reason: str,
                             aliases: Optional[List[str]] = None,
                             session_id: str = "") -> Dict[str, Any]:
        """**修訂一個術語的定義**（規格 §2.2c）。

        行為：舊定義那列 `status` 改 `retired`、**新增一列新定義**（生效中），
        journal 記一筆 `glossary.revise`（含**舊定義、新定義、原因**）。

        **為什麼不是直接改那一列**：改寫等於把歷史抹掉 →
        「這個詞以前是什麼意思」就查不到了。退場＋新增 → 舊的留著、新的生效。

        **`aliases` 省略 → 沿用舊的**（規格 §2.2c）。
        """
        term = str(term or "").strip()
        definition = str(definition or "").strip()
        reason = str(reason or "").strip()
        if not term:
            raise ValueError("要修訂哪個術語？`term` 不能空白。")
        if not definition:
            raise ValueError("新定義不能空白——`definition` 要一句話講清意思。")
        if not reason:
            raise ValueError(
                "修訂要寫理由——`reason` 會記進 journal"
                "（人要看得到為什麼改這個定義）。")
        with store.tx(self.conn):
            row = self.conn.execute(
                "SELECT id, definition, aliases, requirement_id, project_code"
                " FROM glossary WHERE term = ? AND status = 'active'",
                (term,)).fetchone()
            if row is None:
                raise ValueError(
                    "詞彙表裡沒有生效中的術語「%s」——"
                    "要修訂得先有這個術語（訪談交件帶 `glossary` 就會建立它）。"
                    % term)
            old_definition = str(row["definition"] or "")
            names = self._glossary_aliases(row["aliases"], aliases)
            stamp = store.now()
            self.conn.execute(
                "UPDATE glossary SET status = 'retired', updated_at = ? WHERE id = ?",
                (stamp, row["id"]))
            cursor = self.conn.execute(
                "INSERT INTO glossary(term, definition, aliases, requirement_id,"
                " project_code, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (term, definition,
                 json.dumps(names, ensure_ascii=False),
                 row["requirement_id"], row["project_code"], stamp, stamp))
            new_id = cursor.lastrowid
            store.journal(self.conn, "glossary.revise", term,
                          session_id=session_id,
                          detail={"term": term,
                                  "old_definition": old_definition,
                                  "new_definition": definition,
                                  "reason": reason,
                                  "retired_id": row["id"],
                                  "new_id": new_id})
        return {"term": term, "old_definition": old_definition,
                "new_definition": definition, "retired_id": row["id"],
                "new_id": new_id}

    @staticmethod
    def _glossary_aliases(stored: Any, given: Optional[List[str]]) -> List[str]:
        """修訂後的別名：**沒給就沿用舊的**（規格 §2.2c）。"""
        if given is not None:
            return [str(item).strip() for item in given
                    if isinstance(item, str) and item.strip()]
        try:
            names = json.loads(stored or "[]")
        except (TypeError, ValueError):
            names = []
        if not isinstance(names, list):
            return []
        return [str(item).strip() for item in names
                if isinstance(item, str) and item.strip()]

    def record_decision_record(self, title: str, decision: str, alternatives: Any,
                               reason: str, cost_to_reverse: str,
                               requirement_id: str = "", work_id: str = "",
                               project_code: str = "", supersedes_id: Any = None,
                               session_id: str = "") -> Dict[str, Any]:
        """**寫一筆給人看的決策紀錄**（規格 §2.3b）。

        **注意**：這跟既有的 `store.record_decision` **不是同一件事**——
        後者是引擎的**狀態推進紀錄**（`decisions` 表），這個是
        **給人看的決策紀錄**（`decision_records` 表）。

        **三條件守衛**（規格 §2.3）：
        (1) 之後改主意成本高 → `cost_to_reverse` 必填；
        (2) 沒寫下來人會疑惑 → `reason` 必填；
        (3) 是真的取捨、有被否決的替代方案 → `alternatives` 至少一筆非空字串。
        **三條全過才落表**——不成立就不寫，避免沉積。

        **取代舊決策**：帶 `supersedes_id` 時，舊列 `status` 改 `superseded`、
        `superseded_by` 指向新列。
        """
        title = str(title or "").strip()
        decision = str(decision or "").strip()
        reason = str(reason or "").strip()
        cost = str(cost_to_reverse or "").strip()
        if not title:
            raise ValueError("決策紀錄要有一個標題——`title` 不能空白。")
        if not decision:
            raise ValueError(
                "決策紀錄要寫清楚**決定了什麼**——`decision` 不能空白。")
        # (3) 是真的取捨 → **被否決的方案至少一筆非空字串**。
        names = self._decision_alternatives(alternatives)
        if not names:
            raise workflow.GuardRejection(
                workflow.GAP_DECISION_ALTERNATIVES_MISSING,
                "`%s`：決策紀錄**沒有被否決的替代方案**——"
                "「真的是取捨」才寫得成決策紀錄。"
                "`alternatives` 至少要有一筆非空字串"
                "（寫得出「也考慮過 X，但因為 Y 沒選」）。"
                % workflow.GAP_DECISION_ALTERNATIVES_MISSING,
                field="alternatives")
        # (1) 之後改主意成本高 → **改主意的成本必填**。
        if not cost:
            raise workflow.GuardRejection(
                workflow.GAP_DECISION_COST_MISSING,
                "`%s`：決策紀錄**沒寫改主意的成本**——"
                "`cost_to_reverse` 要用一句話說明「之後要改主意要付什麼代價」。"
                % workflow.GAP_DECISION_COST_MISSING,
                field="cost_to_reverse")
        # (2) 沒寫下來人會疑惑 → **理由必填**。
        if not reason:
            raise workflow.GuardRejection(
                workflow.GAP_DECISION_REASON_MISSING,
                "`%s`：決策紀錄**沒寫為什麼這樣選**——`reason` 要說明理由，"
                "否則後人只會看到結論、看不到道理。"
                % workflow.GAP_DECISION_REASON_MISSING,
                field="reason")
        with store.tx(self.conn):
            old = None
            if supersedes_id not in (None, ""):
                old = self.conn.execute(
                    "SELECT id FROM decision_records WHERE id = ?",
                    (supersedes_id,)).fetchone()
                if old is None:
                    raise ValueError(
                        "要取代的決策紀錄 %s 不存在——"
                        "先查清楚要取代的是哪一筆。" % supersedes_id)
            cursor = self.conn.execute(
                "INSERT INTO decision_records(title, decision, alternatives, reason,"
                " cost_to_reverse, requirement_id, work_id, project_code, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (title, decision, json.dumps(names, ensure_ascii=False), reason,
                 cost, requirement_id or None, work_id or None,
                 project_code or None, store.now()))
            new_id = cursor.lastrowid
            if old is not None:
                self.conn.execute(
                    "UPDATE decision_records SET status = 'superseded',"
                    " superseded_by = ? WHERE id = ?", (new_id, old["id"]))
            store.journal(self.conn, "decision.record", str(new_id),
                          session_id=session_id,
                          detail={"title": title, "decision": decision,
                                  "alternatives": names, "reason": reason,
                                  "cost_to_reverse": cost,
                                  "requirement_id": requirement_id,
                                  "work_id": work_id,
                                  "project_code": project_code,
                                  "supersedes_id": old["id"] if old else None})
        return {"id": new_id, "title": title, "status": "active",
                "supersedes_id": old["id"] if old else None}

    @staticmethod
    def _decision_alternatives(alternatives: Any) -> List[str]:
        """**被否決的方案**：至少一筆**非空字串**才算數（規格 §2.3b）。"""
        if not isinstance(alternatives, list):
            return []
        return [str(item).strip() for item in alternatives
                if isinstance(item, str) and item.strip()]

    def _reject_grill(self, task_id: str, session_id: str,
                      gaps: List[str]) -> None:
        """**訪談退件**：記進 `decisions`（照 DEC-060 的既有機制）＋ 預算用完就停等人。

        **為什麼記在 `decisions`**：既有的退件預算機制讀的就是這張表
        （`gap_class` → 只有**內容類**才燒預算）→ **不新增計數器、不新增表**。

        **追認（2026-12-29 使用者指示）**：原本**只有工單／ISSUE 階段**有退件預算
        （讀 `decisions` ＋ `works.awaiting_human`）；這裡是**同一套機制第一次用在
        task-only 階段**（訪談棒）——**同一張表、同一個常數
        （`MAX_STAGE_REJECTIONS`）、同一個分類函式（`workflow.gap_class`）**，
        沒有另做一套。差別只有一處：task 級沒有 `awaiting_human` 欄位可寫
        → 用 journal（`task.awaiting_decision`）留痕 ＋ 引擎停止重派。

        **預算用完怎麼辦**（照工單那條路走）：
        收掉那一棒（釋放席位）＋ journal `task.awaiting_decision` →
        引擎不再派這條需求的訪談棒（`_grill_target` 會跳過它）
        → **不會無限重派**，等人裁決。

        ⚠️ **2026-12-29 使用者指示後**：現在會被退件的只剩**資料錯誤**
        （形狀不對、`covers` 裡有不存在的 id）——「還有未決項」「沒涵蓋目標」
        **不再退件**（結束時機由 PLANNER 判斷），所以這個預算只在
        「資料一直寫錯」時才會用得上。
        """
        requirement_id = self._grill_requirement_of(task_id)
        key = requirement_id          # 專案層級的訪談 → 空字串
        with store.tx(self.conn):
            store.record_decision(
                self.conn, uuid.uuid4().hex[:12], "rejected",
                target_id=key, from_state=workflow.STAGE_GRILL, gaps=gaps,
                detail={"task_id": task_id, "session_id": session_id,
                        "requirement_id": requirement_id})
            count = self._grill_rejection_count(key)
            if count > MAX_STAGE_REJECTIONS:
                store.cancel_task(self.conn, task_id)
                store.journal(self.conn, "task.awaiting_decision", task_id,
                              session_id=session_id,
                              detail={"kind": "grill", "target_id": key,
                                      "state": workflow.STAGE_GRILL,
                                      "rejections": count,
                                      "reason": "submit_rejected"})
                store.journal(self.conn, "grill.awaiting_decision",
                              key or task_id, session_id=session_id,
                              detail={"task_id": task_id, "rejections": count,
                                      "gaps": gaps,
                                      "requirement_id": requirement_id,
                                      "note": "訪談被退太多次 → 停等人裁決；"
                                              "人可以自己用 `fbf.py requirement "
                                              "confirm --id <需求 ID> "
                                              "--interview-file <檔>` 交件。"})

    def complete_decompose(self, task_id: str, session_id: str) -> None:
        with store.tx(self.conn):
            task = self.conn.execute(
                "SELECT status FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
                (task_id, workflow.STAGE_DECOMPOSE, session_id)).fetchone()
            if task is None or task["status"] not in ("open", "done"):
                raise ValueError("找不到此 session 的拆單任務")
            if task["status"] == "done":
                return
            missing = self._undecomposed_requirements()
            if missing:
                raise ValueError("尚未建工單的需求：" + "、".join(missing))
            # **層級全體覆蓋檢查**（2026-12-02 DEC-022）——
            # 拆單結束前，需求宣告的**每一層**都必須有歸屬方。
            #
            # **為什麼在這裡檢查**：建單是**逐張**的，那時候其他單可能還沒建
            # → 「誰負責這層」要等全部建完才知道。
            # **沒有歸屬＝責任真空**（實例 W-010：鏈路層沒人負責，
            # 驗收 PASS 但上線即壞，8.5 小時白燒）。
            self._guard_layer_coverage()
            self._guard_milestones_have_works()
            # **這一棒進行中才確認的需求**（2026-12-29 修正）：
            # 守衛明講「進行中不插關」→ 那一關不會為它跑 → 它照樣被拆成工單，
            # 卻沒有人回報過它的設計決策。記下來，事後補報（否則覆蓋有破口）。
            skipped = self._requirements_confirmed_after_dispatch(task_id)
            if skipped:
                store.journal(self.conn, "design_notes.skip", task_id,
                              session_id=session_id,
                              detail={"requirements": skipped})
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "decompose.close", task_id, session_id=session_id)

    def _guard_milestones_have_works(self) -> None:
        """**每個里程碑底下都要有工單**（2026-12-24，live 實測 NEXTFLOW-MVP）。

        **病根**：空里程碑（本來就沒有任何工單的段落）會讓整條工作流卡死——
        它擋住後面的段，卻不會觸發段末對照自己收掉 →
        沒有棒、沒人在等、單子卻沒結案 → **引擎靜靜停擺**。

        **兩道鎖**（使用者裁決 2026-12-24：「沒有工單的里程碑在 MCP 就要用
        程式碼鎖死，不能出現」）：
        1. **建立時**：`fbflow_milestone_create` 必須宣告它交付哪條需求
           → 沒有需求的段落建不出來（見 `create_milestone`）；
        2. **放行時**（這裡）：每個里程碑宣告的需求都必須有工單，
           而且工單必須掛在**那個里程碑**底下
           → 宣告了需求卻沒拆出工單 → 拆單不放行。

        沒有第 2 道，第 1 道只是「宣告」——宣告了卻不拆，段落還是空的。
        """
        for row in self.conn.execute(
                "SELECT m.id AS milestone_id, r.requirement_id FROM milestones m"
                " JOIN milestone_requirements r ON r.milestone_id = m.id"
                " WHERE m.state <> ?", (workflow.MS_DONE,)).fetchall():
            has_work = self.conn.execute(
                "SELECT COUNT(*) AS n FROM works WHERE milestone_id = ?"
                " AND requirement_id = ? AND COALESCE(superseded_by, '') = ''",
                (row["milestone_id"], row["requirement_id"])).fetchone()["n"]
            if not int(has_work or 0):
                raise ValueError(
                    "里程碑 %s 宣告要交付需求 %s，但底下沒有任何工單——"
                    "這一段是空的，會把後面的段擋死。請為它建工單，"
                    "或改用別的里程碑。" % (row["milestone_id"], row["requirement_id"]))

    def _guard_layer_coverage(self) -> None:
        """**每一層都要有歸屬方**——沒有歸屬就是責任真空（2026-12-02 DEC-022）。

        **這是「層級」最後一道閘**：前面幾道管「宣告得對不對」，
        這一道管「**有沒有人負責**」——
        需求宣告要驗三層，但工單只驗了一層、另外兩層沒人接 → 拆單不算完成。

        **舊需求（沒有宣告層級）不擋**——升版不影響既有流程。
        """
        for req in self.conn.execute(
                "SELECT id, validation_layers FROM requirements"
                " WHERE confirmed_at IS NOT NULL AND COALESCE(superseded_by,'')=''"
        ).fetchall():
            try:
                declared = workflow.normalize_layers(json.loads(req["validation_layers"] or "[]"))
            except (TypeError, ValueError):
                declared = []
            if not declared:
                continue
            covered = set()
            for work in self.conn.execute(
                    "SELECT id, validation_layers, layer_ownership FROM works"
                    " WHERE requirement_id=? AND COALESCE(superseded_by,'')=''"
            , (req["id"],)).fetchall():
                try:
                    covered.update(workflow.normalize_layers(
                        json.loads(work["validation_layers"] or "[]")))
                except (TypeError, ValueError):
                    pass
                try:
                    ownership = json.loads(work["layer_ownership"] or "{}")
                except (TypeError, ValueError):
                    ownership = {}
                for layer, owner in (ownership or {}).items():
                    # **歸屬指向的工單必須真的存在、而且真的有驗那一層**。
                    target = self.conn.execute(
                        "SELECT requirement_id, validation_layers, superseded_by"
                        " FROM works WHERE id=?", (owner,)).fetchone()
                    if target is None:
                        raise ValueError(
                            "需求 %s 的 %s 層歸屬到工單 %s，但那張工單不存在"
                            % (req["id"], workflow.LAYER_LABELS.get(layer, layer) + "（%s）" % layer, owner))
                    if target["requirement_id"] != req["id"]:
                        raise ValueError(
                            "需求 %s 的 %s 層歸屬到工單 %s，但那張工單屬於需求 %s；"
                            "歸屬必須是同一需求的工單"
                            % (req["id"], workflow.LAYER_LABELS.get(layer, layer) + "（%s）" % layer,
                               owner, target["requirement_id"]))
                    if target["superseded_by"]:
                        raise ValueError(
                            "需求 %s 的 %s 層歸屬到工單 %s，但那張工單已被取代"
                            % (req["id"], workflow.LAYER_LABELS.get(layer, layer) + "（%s）" % layer, owner))
                    try:
                        target_layers = workflow.normalize_layers(
                            json.loads(target["validation_layers"] or "[]"))
                    except (TypeError, ValueError):
                        target_layers = []
                    if layer not in target_layers:
                        raise ValueError(
                            "需求 %s 的 %s 層歸屬到工單 %s，但那張工單沒有宣告驗這一層"
                            % (req["id"], workflow.LAYER_LABELS.get(layer, layer) + "（%s）" % layer, owner))
                    covered.add(layer)
            uncovered = [l for l in declared if l not in covered]
            if uncovered:
                raise ValueError(
                    "需求 %s 宣告要驗 %s 層，但沒有任何工單負責——"
                    "每一層都要有歸屬方（沒有歸屬＝責任真空："
                    "上游說成功、下游沒動作，沒有人發現）"
                    % (req["id"],
                       workflow.layer_names(uncovered)))

    def unassigned_targets(self) -> List[Dict[str, Any]]:
        """**派不出去、沒有人接手的單子**——由引擎自己說出來。

        live 實測（2026-11-23 00:43~10:41）：角色沒認領席位 → 派工送不出去、
        10 小時零提交，而引擎**完全沒有留下任何訊息**（journal 只有
        dispatch.verify）。沒有訊息就沒有人知道要開 session → 靜靜卡到天亮。

        這份清單是**引擎的聲音**：MCP 的 `fbflow_status` 會帶出去，
        人只要問引擎就知道哪張單在等人。
        """
        out: List[Dict[str, Any]] = []
        works = self.conn.execute(
            "SELECT id, state FROM works WHERE state <> ? AND awaiting_human = 0"
            " AND COALESCE(superseded_by, '') = ''"
            " AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.work_id = works.id"
            " AND t.status = 'open') ORDER BY id", (workflow.CLOSED,)).fetchall()
        for row in works:
            # 待派工的單子下一棒是「解法設計中」（跟 `_dispatch_pending` 同一套算法）。
            stage = workflow.DESIGN if row["state"] == workflow.BACKLOG else row["state"]
            role = (workflow.WORK_STATES.get(stage) or {}).get("role") or ""
            if not role or self._pick_session(role) is not None:
                continue
            out.append({"kind": "work", "id": row["id"], "state": row["state"],
                        "role": role,
                        "message": "工單 %s 在 %s 沒有可用席位（%s 沒人認領），派不出去"
                                   % (row["id"], row["state"], role)})
        issues = self.conn.execute(
            "SELECT id, state FROM issues WHERE state <> ? AND awaiting_human = 0"
            " AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.issue_id = issues.id"
            " AND t.status = 'open') ORDER BY id", (workflow.ISSUE_CLOSED,)).fetchall()
        for row in issues:
            role = (workflow.ISSUE_STATES.get(row["state"]) or {}).get("role") or ""
            if not role or role == "initiator" or self._pick_session(role) is not None:
                continue
            out.append({"kind": "issue", "id": row["id"], "state": row["state"],
                        "role": role,
                        "message": "ISSUE %s 在 %s 沒有可用席位（%s 沒人認領），派不出去"
                                   % (row["id"], row["state"], role)})
        return out

    def health_check(self) -> List[Dict[str, Any]]:
        """**巡檢：哪張單有問題**——由引擎自己判斷、自己說。

        live 實測（2026-11-23 一天）：四段空白合計 20.2 小時（佔 89%），
        每一段的樣子都不一樣，但共同點是**沒有人知道**：
        沒席位、session 死掉、退件沒重派、停滯、等裁決。
        引擎不能只會派工與收件——**它要會看**。

        回傳每個問題一筆：code／kind／id／message／age_minutes。
        """

        def _age(ts: Optional[str]) -> float:
            return _age_minutes(ts)

        # 1) 派不出去：沒有席位
        problems: List[Dict[str, Any]] = [{"code": "no_seat", "kind": item["kind"], "id": item["id"],
                             "message": item["message"], "age_minutes": 0} for item in self.unassigned_targets()]

        # 2) 有開著的 task，但派工送不到（session 不在角色表 → 換過人或死掉了）
        rows = self.conn.execute(
            store.SQL_TASK_OPEN_ROWS).fetchall()
        for row in rows:
            bound = self.conn.execute(
                "SELECT session_id FROM roles WHERE role = ? AND session_id IS NOT NULL"
                " AND session_id <> ''", (row["assigned_role"] or "",)).fetchall()
            handles = {r["session_id"] for r in bound}
            if row["assigned_session"] not in handles:
                target = row["work_id"] or row["issue_id"] or ""
                problems.append({
                    "code": "undeliverable", "kind": "work" if row["work_id"] else "issue",
                    "id": target, "task_id": row["task_id"],
                    "message": "%s 的 %s 棒派給了 %s，但這個 session 不在角色表上"
                               "（session 換掉或死掉）→ 派工送不到"
                               % (target, row["stage"], row["assigned_session"] or "（無）"),
                    "age_minutes": int(_age(row["created_at"]))})

        # 3) 停滯：很久沒有任何提交（也不在等人裁決、沒有在途提交）
        works = self.conn.execute(
            "SELECT w.id, w.state, w.awaiting_human, w.awaiting_reason,"
            " w.created_at, w.updated_at,"
            " w.depends_on,"
            " (SELECT MAX(s.created_at) FROM submissions s WHERE s.work_id = w.id) AS last_sub,"
            " (SELECT COUNT(*) FROM submissions s WHERE s.work_id = w.id"
            "  AND s.status IN (?,?)) AS inflight"
            " FROM works w WHERE w.state <> ? AND COALESCE(w.superseded_by, '') = ''",
            (SUB_PENDING, SUB_UNVERIFIED, workflow.CLOSED)).fetchall()
        for row in works:
            if int(row["awaiting_human"] or 0):
                age = _age(row["updated_at"])
                # **立刻問人**（2026-12-01）。
                #
                # 以前這裡只在「超過 4 小時（AWAITING_TOO_LONG_MINUTES）」才報
                # → 引擎自己把單子停等人裁決之後，**整整一個多小時沒有任何訊息**
                # （實測 17:04 W-010 因退件上限停住，人是後來自己查才發現的）。
                #
                # 現在：**停下來等裁決的那一刻就報**，並且把放行指令寫進訊息
                # → 人看到就知道要跑哪一行。
                problems.append({
                    "code": "awaiting_decision", "kind": "work", "id": row["id"],
                    "message": "工單 %s 停下來等人裁決（原因：%s，已等 %.0f 分鐘）。"
                               "放行指令：`python3 fbf.py --project <專案路徑> awaiting"
                               " resolve --id %s --action revise --reason \"<理由>\"`"
                               % (row["id"], row["awaiting_reason"] or "?",
                                  age, row["id"]),
                    "age_minutes": int(age)})
                if age >= AWAITING_TOO_LONG_MINUTES:
                    problems.append({
                        "code": "awaiting_too_long", "kind": "work", "id": row["id"],
                        "message": "工單 %s 標了待人處理但已經 %.0f 分鐘沒人裁決"
                                   % (row["id"], age),
                        "age_minutes": int(age)})
                continue
            if int(row["inflight"] or 0):
                continue          # 引擎自己還在處理這張單的提交
            # **在等前置工單 → 不是停滯**（2026-11-30，補引擎缺口①）。
            # 前置沒結案，它本來就不該有提交 → 報成「停滯、可能是 session 關了」
            # **是假的**（live 實測：W-008 停在 backlog 被誤報 45 分鐘，
            # 真相只是它等 W-007 結案）→ 人會去查錯的方向。
            # 前置自己的問題會由它自己那一筆回報 → 這裡不重複報。
            if self._waiting_predecessors(row["id"], row["depends_on"]):
                continue
            # **起算點＝它「真的可以動」的時刻**（2026-12-01）。
            #
            # live 實測 13:51:06：W-009 結案 → W-010 在**同一秒**被派出去，
            # 但健康巡檢報「W-010 停在 backlog 已 296 分鐘沒有任何提交」
            # → **假的**：它在 backlog 等前置的那段時間**不該計時**
            #（那時它本來就動不了）；296 分鐘是從 W-010 **被建立**算起的。
            #
            # → 起算點取「最晚的那個前置結案時間」與「最後一次提交／最後更新」
            #   之中**最新**的那個 → 剛解除封鎖的單不會被誤報成停滯。
            #
            # **2026-12-05 修掉「取錯值」的 bug**：舊版寫成
            # `floor = last_sub or updated_at or created_at`
            # —— `or` 取的是**第一個非空**，也就是**最舊**的那個
            # （與上面註解寫的「最新」**正好相反**）。
            # live 實測（PRJ-M3MRFT）：W-006 在 21:59 交過件（last_sub）、
            # 07:51 才被重新派棒（updated_at）→ 舊版取 21:59 →
            # 報「停在 adjudicate 已 **597 分鐘**沒有任何提交」，
            # 真相是那一棒**才剛派出去 4 分鐘**（人根本沒來得及做）。
            # → 改成**取最新**（max）。
            floor = max(row["last_sub"] or "", row["updated_at"] or "",
                        row["created_at"] or "")
            for dep_closed in self._predecessor_close_times(row["depends_on"]):
                if dep_closed > (floor or ""):
                    floor = dep_closed
            age = _age(floor)
            if age >= STUCK_MINUTES:
                problems.append({
                    "code": "stuck", "kind": "work", "id": row["id"],
                    "message": "工單 %s 停在 %s 已 %.0f 分鐘沒有任何提交"
                               "（這一棒輪到 %s；席位很久沒動靜的話可能是 session 關了）"
                               % (row["id"], row["state"], age,
                                  self._role_of_work(row["state"]) or "?"),
                    "age_minutes": int(age)})

        issues = self.conn.execute(
            "SELECT i.id, i.state, i.awaiting_human, i.awaiting_reason,"
            " i.created_at, i.updated_at,"
            " (SELECT MAX(s.created_at) FROM submissions s WHERE s.issue_id = i.id) AS last_sub,"
            " (SELECT COUNT(*) FROM submissions s WHERE s.issue_id = i.id"
            "  AND s.status IN (?,?)) AS inflight"
            " FROM issues i WHERE i.state <> ?",
            (SUB_PENDING, SUB_UNVERIFIED, workflow.ISSUE_CLOSED)).fetchall()
        for row in issues:
            if int(row["awaiting_human"] or 0):
                age = _age(row["updated_at"])
                # **立刻問人**（2026-12-01，同 works 那一段的理由）。
                problems.append({
                    "code": "awaiting_decision", "kind": "issue", "id": row["id"],
                    "message": "ISSUE %s 停下來等人裁決（原因：%s，已等 %.0f 分鐘）。"
                               "放行指令：`python3 fbf.py --project <專案路徑> awaiting"
                               " resolve --id %s --action revise --reason \"<理由>\"`"
                               % (row["id"], row["awaiting_reason"] or "?",
                                  age, row["id"]),
                    "age_minutes": int(age)})
                if age >= AWAITING_TOO_LONG_MINUTES:
                    problems.append({
                        "code": "awaiting_too_long", "kind": "issue", "id": row["id"],
                        "message": "ISSUE %s 標了待人處理但已經 %.0f 分鐘沒人裁決"
                                   % (row["id"], age),
                        "age_minutes": int(age)})
                continue
            if int(row["inflight"] or 0):
                continue
            age = _age(row["last_sub"] or row["updated_at"] or row["created_at"])
            if age >= STUCK_MINUTES:
                problems.append({
                    "code": "stuck", "kind": "issue", "id": row["id"],
                    "message": "ISSUE %s 停在 %s 已 %.0f 分鐘沒有任何提交"
                               % (row["id"], row["state"], age),
                    "age_minutes": int(age)})

        # 4) 連續被收掉重派、卻一次都沒交件——「根本沒在試」。
        problems.extend(self._redispatch_no_submit_problems())
        # 5) **席位閒著，但沒有一張單能並行做**（2026-12-01）。
        problems.extend(self._seat_blocked_problems())
        # 6) **單張太大**（Lean 的小批量）—— 實際施工時間超過 30 分鐘。
        problems.extend(self._oversized_work_problems())
        # 7) **照 DUMMY 開工卻沒有一致性比對** —— 落差沒人發現（2026-12-01）。
        problems.extend(self._dummy_without_comparison())
        # 8) **叫不醒 → 先講原因**（2026-12-02）：喚醒用完仍沒交件。
        problems.extend(self._unwakeable_problems())
        # 9) **里程碑閘擋住，而且當前段落沒東西可做**（2026-12-24）：
        #    沒有棒、沒人在等、單子卻沒結案 → 引擎靜靜停擺，必須講出原因。
        problems.extend(self._milestone_gate_problems())
        # 10) **卡住工單**（10.8c）：太久沒有副作用 → 人可以選換執行者或繼續。
        problems.extend(self._stuck_work_problems())
        # 11) **括號逾時**（10.9.3）：暫時壞掉的期限過了、舊路徑還沒清完。
        problems.extend(self._bracket_expired_problems())
        # 12) **共享檔案衝突**（10.9.5）：同一個檔案有人在寫 → 這張單在等。
        problems.extend(self._shared_file_multi_writer_problems())
        return problems

    # ------------------------------------------- 10.8c 卡住工單的巡檢問題

    def _stuck_work_problems(self) -> List[Dict[str, Any]]:
        """**卡住工單的問題列**（10.8c 的狀態警告代碼）。

        呈現形狀比照既有巡檢問題（代碼、種類、編號、訊息、已持續分鐘數）。
        **這是狀態警告，不是退件缺口**——不准拿這個代碼去退任何交件。
        """
        rows = self.conn.execute(
            "SELECT id, state, title, last_side_effect_at, created_at, assigned_role"
            " FROM works WHERE stuck_flag = 1 AND state <> ?",
            (workflow.CLOSED,)).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            baseline = row["last_side_effect_at"] or row["created_at"] or ""
            age = _age_minutes(baseline)
            out.append({
                "code": workflow.GAP_STUCK_NO_SIDE_EFFECT,
                "kind": "work", "id": row["id"],
                "message": "工單 %s 停在 %s 已 %.0f 分鐘沒有任何副作用"
                           "（最後副作用時間 %s）→ 人可以選換執行者或繼續"
                           % (row["id"], row["state"] or "?", age, baseline),
                "age_minutes": int(age)})
        return out

    # ------------------------------------------- 10.9.3 括號逾時的巡檢問題

    def _bracket_expired_problems(self) -> List[Dict[str, Any]]:
        """**括號逾時的問題列**（10.9.3）。

        掃「`bracket_expires_at` 非空、已逾時、且舊路徑未清完」的未結案工單。
        **警告不改狀態、不標待人類**——結案守衛才是硬擋。
        """
        rows = self.conn.execute(
            "SELECT id, state, title, bracket_expires_at, build_result,"
            " legacy_paths_deleted FROM works"
            " WHERE bracket_expires_at IS NOT NULL AND bracket_expires_at <> ''"
            "  AND state <> ?", (workflow.CLOSED,)).fetchall()
        out: List[Dict[str, Any]] = []
        now = time.time()
        for row in rows:
            expires = row["bracket_expires_at"] or ""
            try:
                stamp = time.mktime(time.strptime(expires[:19], "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                continue
            if stamp >= now:
                continue
            remaining = workflow.legacy_paths_remaining(dict(row))
            if not remaining:
                continue
            overdue = (now - stamp) / 3600.0
            out.append({
                "code": workflow.GAP_BRACKET_EXPIRED,
                "kind": "work", "id": row["id"],
                "message": "工單 %s 的暫時壞掉已逾時 %.0f 小時（期限 %s），"
                           "還沒清的舊路徑：%s"
                           % (row["id"], overdue, expires, "、".join(remaining)),
                "age_minutes": int(overdue * 60)})
        return out

    # ------------------------------------------------- 單張太大（Lean）

    def _oversized_work_problems(self) -> List[Dict[str, Any]]:
        """**實際施工時間超過 30 分鐘的單 → 回報**（2026-12-01，Lean 的小批量）。

        spec 早就有這條規則（`spec/FBF ENGINE工作流.md`）：
        「分拆時另一個依據是**單張工單的施工時間原則上不超過 30 分鐘**
        （判斷依據，不是硬門檻）」。

        **但它一直沒有任何後果**——live 實測 2026-12-01：
        W-010 的 build 棒跑了 **100 分鐘**（原則的 3.3 倍）、verify 48 分鐘，
        整張單從頭到尾 3 小時 37 分 → **後面 4 張單（depends_on 它）全部排隊等它**。

        Lean 的第一課是**先量測**：看不到批量大小，就不會有人去拆。
        這裡量的是**實際**時間（task 建立 → 交件完成），不是角色自估。

        **只報未結案的單**：已結案的單再大也改不了，要報的是「**現在還能拆**」那些。
        """
        problems: List[Dict[str, Any]] = []
        rows = self.conn.execute(
            "SELECT t.id AS task_id, t.work_id, t.stage, t.created_at, t.updated_at,"
            " w.state AS work_state"
            " FROM tasks t JOIN works w ON w.id = t.work_id"
            " WHERE t.status = 'done' AND t.work_id IS NOT NULL"
            " AND w.state <> ?", (workflow.CLOSED,)).fetchall()
        latest: Dict[str, Any] = {}
        for row in rows:
            try:
                started = time.mktime(time.strptime(row["created_at"][:19],
                                                   "%Y-%m-%dT%H:%M:%S"))
                ended = time.mktime(time.strptime(row["updated_at"][:19],
                                                 "%Y-%m-%dT%H:%M:%S"))
            except (TypeError, ValueError):
                continue
            minutes = (ended - started) / 60.0
            if minutes < WORK_SIZE_LIMIT_MINUTES:
                continue
            work_id = str(row["work_id"])
            previous = latest.get(work_id)
            if previous is None or minutes > previous["minutes"]:
                latest[work_id] = {"minutes": minutes, "stage": row["stage"],
                                   "task_id": row["task_id"]}
        for work_id, info in latest.items():
            problems.append({
                "code": "work_too_big", "kind": "work", "id": work_id,
                "message": "工單 %s 上一棒（%s）實際花了 %.0f 分鐘"
                           "（spec 原則：單張不超過 %d 分鐘）"
                           "→ 這張單太大，拆小一點，後面的單才不用排隊等它。"
                           % (work_id, info["stage"], info["minutes"],
                              WORK_SIZE_LIMIT_MINUTES),
                "age_minutes": int(info["minutes"])})
        return problems

    # ----------------------------------------- 叫不醒：先講原因，再問人

    def _unwakeable_problems(self) -> List[Dict[str, Any]]:
        """**喚醒用完卻仍沒交件的單 → 回報「為什麼叫不醒」**（2026-12-02）。

        **這是 DEC-017 的同一族**：引擎自己判死時要**問人**，
        但**問人之前要先說清楚原因**——否則人只看到「又卡了」。

        **live 實測（PRJ-8BW3EJ，12-01）**：W-013 那棒被喚醒 3 次後，
        引擎靜靜放棄 → **接下來 7 小時零事件**（journal 全空），
        人完全不知道卡在哪。實際原因是宿主回執只有 `input_accepted`
        （文字送進去了）但**沒有 `turn_started`**（回合沒起來）
        → 代理卡在權限提示／更新提示那種要人按鍵的畫面上。

        **判準**：某一棒喚醒次數已用完（`MAX_WAKE_UPS`）、
        至今仍沒有交件 → 診斷成因並回報。

        **回報要含三樣**：① 是哪張單哪一棒；② **為什麼叫不醒**（成因）；
        ③ **下一步該做什麼**（`hostact.CAUSE_EXPLANATIONS`）。
        """
        problems: List[Dict[str, Any]] = []
        rows = self.conn.execute(
            store.SQL_TASK_OPEN_ROWS).fetchall()
        for row in rows:
            task_id = row["task_id"]
            count = self._counter_value("wakeups:%s" % task_id)
            if count < MAX_WAKE_UPS:
                continue
            # 這一棒自己已有交件在途 → 角色有在做事，不用問。
            inflight = self.conn.execute(
                store.SQL_SUBMISSION_COUNT_OPEN_BY_TASK, (task_id, SUB_PENDING, SUB_UNVERIFIED)
            ).fetchone()["n"]
            if inflight:
                continue
            cause = self._diagnose_wakeup_failure(row, count)
            explanation = hostact.explain_wakeup_failure(cause)
            target_id = row["work_id"] or row["issue_id"] or ""
            problems.append({
                "code": "unwakeable", "kind": "work" if row["work_id"] else "issue",
                "id": target_id,
                "message": "%s 這一棒（%s）已經喚醒 %d 次仍沒交件"
                           "→ **為什麼叫不醒**：%s"
                           % (target_id, row["stage"], count, explanation),
                "cause": cause,
                "age_minutes": int(_age_minutes(row["created_at"]))})
        return problems

    # ------------------------------------- 席位閒著、單卻都卡在前置依賴

    def _seat_blocked_problems(self) -> List[Dict[str, Any]]:
        """**席位閒著、但所有待做的單都卡在前置依賴上 → 問人**（2026-12-01）。

        **為什麼要問**：live 實測 2026-12-01 一天——
        `客戶產品搜尋網站` 的 W-011～W-014 全部 `depends_on` 在 W-010（或其下游），
        而 W-010 從 13:51 跑到 17:28 → 整段時間**只有一張單在進行**：

        | 席位 | 08:00-17:35 手上真的有單的時間 |
        |---|---|
        | WORKER | 280 分鐘（49%） |
        | THINKER | 127 分鐘（22%） |
        | PLANNER | 85 分鐘（15%） |

        **兩個席位幾乎整天閒著**，但引擎**完全看不見這件事**
        （它只會報「有單沒人接」的 `no_seat`，不會報「人閒著但沒單可做」）。

        **要問人，因為解法是設計裁決，不是引擎能自己決定的**：
        - 拆一張**不依賴**前置的單 → 可以並行做（PLANNER 的決定）；
        - 放寬 `depends_on` 的語意（spec 現況：「必須先結案的工單」）
          → **要改規格**，是人的裁決。

        **判準**：有閒置的席位（`_seat_is_idle`）**且**有卡在前置依賴上的單
        → 那些單現在誰都接不到（連鎖），而席位在空轉 → 產能白放。
        """
        seats = self.conn.execute(
            store.SQL_ROLES_ACTIVE).fetchall()
        idle_roles = [seat["role"] for seat in seats
                      if seat["role"] and seat["session_id"]
                      and self._seat_is_idle(seat["role"], seat["session_id"])]
        if not idle_roles:
            return []
        blocked = self._blocked_by_dependencies()
        if not blocked:
            # 真的沒單可做 → 等新單，不是問題。
            return []
        return [{
            "code": "seat_blocked_by_dependencies", "kind": "project",
            "id": "workflow",
            "message": "席位 %s 閒著，但待做的單（%s）全都卡在前置工單沒結案"
                       "→ 沒有能並行做的單，產能白放。"
                       "要嘛再開一張**不依賴**前置的單讓它們並行，"
                       "要嘛裁決放寬 depends_on（spec 現況是「前置必須先結案」）。"
                       % ("、".join(idle_roles), "、".join(blocked[:8])),
            "idle_roles": idle_roles,
            "blocked_works": blocked,
            "age_minutes": 0}]

    def _blocked_by_dependencies(self) -> List[str]:
        """**卡在前置依賴上、所以誰都接不到的工單**（2026-12-04 DEC-025）。

        **為什麼要抽成共用**：巡檢（`_seat_blocked_problems`）要報它，
        產能諮詢（`_dispatch_capacity_advisory`）也要拿它當「被卡的單」清單。
        兩邊**必須用同一套判準** → 否則會出現「巡檢說卡住、但諮詢說沒卡住」
        這種自相矛盾（live 實測 2026-12-04 17:56：兩邊讀的是同一件事）。

        判準：前置工單還沒結案 → 這張單現在誰都接不到
        （與 `_dispatch_pending` 的 depends_on 判斷同義）。
        """
        blocked: List[str] = [str(row["id"]) for row in self.conn.execute(
                store.SQL_WORK_LIVE_IDS,
                (workflow.CLOSED,)).fetchall() if self._waiting_predecessors(row["id"], row["depends_on"])]
        return blocked

    def _idle_roles(self) -> List[str]:
        """**現在真的閒著（手上沒有可接的單）的席位角色**（2026-12-04 DEC-025）。

        與 `_seat_blocked_problems` 用同一套判準（`_seat_is_idle`）。
        """
        seats = self.conn.execute(
            store.SQL_ROLES_ACTIVE).fetchall()
        return [seat["role"] for seat in seats
                if seat["role"] and seat["session_id"]
                and self._seat_is_idle(seat["role"], seat["session_id"])]

    # --------------------------------- 契約先行（DUMMY）缺一致性比對

    def _dummy_without_comparison(self) -> List[Dict[str, Any]]:
        """**用了 DUMMY 開工，卻沒有一致性比對工單** → 問人（2026-12-01）。

        **為什麼要問**：契約先行（DUMMY）的代價是「下游照著**假產出**做」。
        如果最後沒有人拿**真實產出**去比對，落差會**沒人發現**——
        下游可能整份做在錯誤的假設上，而且已經結案、已經往下游流下去。

        → 這是引擎紅線（不得靜靜卡住／不得靜靜壞掉）的同一種情況：
        **引擎看得見這個洞，就要出聲。**

        **判準**：有工單用了 `contract_on`（軟依賴）→
        必須存在一張工單的 `depends_on` **同時列出**那張單與它的軟依賴前置
        （那就是「一致性比對」工單：等真的產出來比對）。

        **不報的情況**：比對單已經存在（`depends_on` 有把相關工單都列進去）。
        """
        rows = self.conn.execute(
            "SELECT id, depends_on, contract_on, state FROM works"
            " WHERE state <> ? AND COALESCE(superseded_by, '') = '' AND awaiting_human = 0"
            " AND COALESCE(contract_on, '{}') <> '{}'",
            (workflow.CLOSED,)).fetchall()
        problems: List[Dict[str, Any]] = []
        for row in rows:
            try:
                soft = json.loads(row["contract_on"] or "{}")
            except ValueError:
                soft = {}
            if not soft:
                continue
            needed = set(soft.keys()) | {str(row["id"])}
            covered = False
            for other in self.conn.execute(
                    "SELECT depends_on FROM works WHERE state <> ?"
                    " AND COALESCE(superseded_by, '') = '' AND COALESCE(awaiting_human,0)=0",
                    (workflow.CLOSED,)).fetchall():
                try:
                    deps = set(json.loads(other["depends_on"] or "[]"))
                except ValueError:
                    deps = set()
                if needed <= deps:
                    covered = True
                    break
            if covered:
                continue
            problems.append({
                "code": "dummy_without_comparison", "kind": "work", "id": row["id"],
                "message": "工單 %s 是照前置（%s）的**假產出（DUMMY）**開工的，"
                           "但沒有任何工單把 %s 與那些前置一起列進 depends_on"
                           "→ 沒有「一致性比對」工單，真實產出跟 DUMMY 的落差沒人會發現。"
                           "要嘛開一張比對工單（depends_on 列出 %s），"
                           "要嘛把 %s 的 contract_on 拿掉、改用 depends_on 等前置結案。"
                           % (row["id"], "、".join(sorted(soft.keys())),
                              "、".join(sorted(needed)), row["id"], row["id"]),
                "age_minutes": 0})
        return problems

    # ------------------------------------------------- 連續重派卻沒交件

    def _last_report_ts(self, kind: str, target_id: str) -> str:
        """這一類單**最近一次真的交件**的時間（沒有交過就是空字串）。

        「交件」的正本憑據是 journal／submissions 裡的紀錄，不是計數欄位——
        `project_reviews.review_count` 是在**派工**時累加的（`review_count=21`
        代表「派了 21 輪」，不代表「交件 21 次」），拿它當交件依據會整個誤判。
        """
        if kind == "work":
            row = self.conn.execute(
                "SELECT MAX(created_at) AS t FROM submissions WHERE work_id = ?",
                (target_id,)).fetchone()
        elif kind == "issue":
            row = self.conn.execute(
                "SELECT MAX(created_at) AS t FROM submissions WHERE issue_id = ?",
                (target_id,)).fetchone()
        elif kind == "milestone":
            row = self.conn.execute(
                "SELECT MAX(ts) AS t FROM journal WHERE op = 'milestone.review'"
                " AND target_id = ?", (target_id,)).fetchone()
        elif kind == "project_review":
            # **只有「回報動作」才算交件**：`project_review.dispatch`（引擎派的）
            # 與 `project_review.reopen`（引擎重開的）都不算。
            actions = ["project_review.%s" % a for a in workflow.PR_REVIEW_ACTIONS]
            row = self.conn.execute(
                "SELECT MAX(ts) AS t FROM journal WHERE op IN (%s) AND target_id = ?"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
                % ",".join("?" * len(actions)), actions + [target_id]).fetchone()
        else:
            row = self.conn.execute(
                "SELECT MAX(ts) AS t FROM journal WHERE op = 'post_close.answered'"
                " AND target_id = ?", (target_id,)).fetchone()
        return (row["t"] or "") if row else ""

    def _stall_streak(self, kind: str, target_id: str) -> int:
        """這張單**連續**被逾時收掉幾次（自上次成功交件或人工放行之後算起）。

        為什麼要另外記一個連續計數（DEC-032 的安全閥）：
        `journal` 裡的 stalled 紀錄是永久的，靠它算「自上次交件後幾次」，
        人工放行之後**不會歸零** → 放行完馬上又被同一個門檻絆住。
        所以另外記一個可重置的連續計數：交件成功重置、人工放行重置。
        """
        return store.counter_value(self.conn, "stall_streak:%s:%s" % (kind, target_id))

    def _bump_stall_streak(self, kind: str, target_id: str) -> int:
        name = "stall_streak:%s:%s" % (kind, target_id)
        with store.tx(self.conn):
            self.conn.execute(
                "INSERT INTO counters(name, value) VALUES (?, 1)"
                " ON CONFLICT(name) DO UPDATE SET value = value + 1", (name,))
        return self._stall_streak(kind, target_id)

    def _reset_stall_streak(self, kind: str, target_id: str) -> None:
        with store.tx(self.conn):
            store.counter_reset(self.conn, "stall_streak:%s:%s" % (kind, target_id))

    def _stalls_since_last_report(self, kind: str, target_id: str) -> Tuple[int, str]:
        """這張單**自上次交件之後**被「逾時收掉重派」了幾次（以及最後一次的時間）。"""
        column = {"work": "work_id", "issue": "issue_id", "milestone": "milestone_id",
                  "project_review": "project_review_id",
                  "post_close": "post_close_id"}[kind]
        rows = self.conn.execute(
            "SELECT j.ts AS ts FROM journal j JOIN tasks t ON t.id = j.target_id"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            " WHERE j.op = 'task.stalled' AND t.%s = ?" % column,
            (target_id,)).fetchall()
        last = self._last_report_ts(kind, target_id)
        hits = [(r["ts"] or "") for r in rows if not last or (r["ts"] or "") > last]
        return len(hits), (max(hits) if hits else "")

    def _redispatch_no_submit_problems(self) -> List[Dict[str, Any]]:
        """**連續被收掉重派、卻一次都沒交件**——這是「根本沒在試」的訊號。

        跟「停滯」不同：停滯是「交過件、但後來不動」；
        這裡是「引擎一直派、一直收，就是沒有任何一筆提交回來」。

        **為什麼要單獨抓這一題**：實測（2026-11-27）專案結案檢視被連續收掉
        重派 **18 次**，每一輪只留一句「逾時重派」→ 人看不出來真正的原因是
        **交件的 MCP 工具被 deny 規則擋掉**（角色拿到提示詞卻交不回去）。
        所以這一題要直接說出：**該呼叫哪個工具、task_id 是多少、去哪裡看 deny**。

        判定：**自這張單上一次真的交件之後**，被收掉重派 ≥ 門檻。
        只看「現在還有開著的單」——已經收掉的舊單不算數。
        """
        problems: List[Dict[str, Any]] = []
        rows = self.conn.execute(
            "SELECT id, work_id, issue_id, milestone_id, project_review_id,"
            " post_close_id, stage, assigned_role FROM tasks"
            " WHERE status = 'open'").fetchall()
        now = time.time()
        for row in rows:
            kind, target_id = target_kind_of(row)
            if not kind:
                continue
            count, last_ts = self._stalls_since_last_report(kind, target_id)
            if count < REDISPATCH_STALL_THRESHOLD:
                continue
            label = TARGET_LABEL_BY_KIND.get(kind, kind)
            tool = REPORT_TOOL_BY_KIND.get(kind, "")
            age = 0.0
            if last_ts:
                try:
                    age = (now - time.mktime(time.strptime(last_ts[:19],
                                                           "%Y-%m-%dT%H:%M:%S"))) / 60.0
                except ValueError:
                    age = 0.0
            problems.append({
                "code": "redispatch_no_submit", "kind": kind, "id": target_id,
                "task_id": row["id"],
                "message": (
                    "%s %s 自上次交件後被連續收掉重派 %d 次、一次都沒交件"
                    "（角色 %s 拿到提示詞卻交不回去；目前開著的單 %s）。"
                    "交件要用 MCP 工具 %s（task_id 用 %s）。"
                    "交不出去最常見的原因是工具被 deny 規則擋掉 → "
                    "檢查專案層 .claude/settings.local.json 的 permissions.deny，"
                    "以及 ~/.claude/settings.json 的 allow 清單"
                    "（deny 永遠蓋過 allow）；也可能是這個 session 根本沒收到提示詞。"
                    % (label, target_id, count, row["assigned_role"] or "?", row["id"],
                       tool, row["id"])),
                "age_minutes": int(age)})
        # 5) **功能地圖過期**（規格 §10.4d）：
        #    `verified` 的列 60 天沒實走驗證（或從沒驗過）→ 改成 `stale` 並報問題。
        problems.extend(self._feature_map_health_problems())
        return problems

    def _feature_map_health_problems(self) -> List[Dict[str, Any]]:
        """**功能地圖的過期警告**（規格 §10.4d）。

        **這是健康警告，不是退件**——代碼 `feature_map.stale`
        **不進交件守衛**（規格 §12 明寫）。
        """
        problems: List[Dict[str, Any]] = []
        code = project.current_code(self.conn)
        for row in self.conn.execute(
                "SELECT id, feature, last_verified_at FROM feature_map"
                " WHERE status = 'verified' AND project_code = ?",
                (code,)).fetchall():
            stamp = row["last_verified_at"] or ""
            days = _age_minutes(stamp) / 1440.0
            # **超過 60 天**（規格 §10.4d 寫的是「超過」——門檻值本身不動）。
            if stamp and days <= FEATURE_MAP_STALE_DAYS:
                continue
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE feature_map SET status = 'stale', updated_at = ?"
                    " WHERE id = ?", (store.now(), row["id"]))
            problems.append({
                "code": workflow.GAP_FEATURE_MAP_STALE, "kind": "feature_map",
                "id": str(row["id"]),
                "message": ("功能地圖第 %s 列「%s」已經 %.0f 天沒實走驗證"
                            "（或從來沒驗過）→ 狀態改成 `stale`。"
                            "補法：等下次維護或結案後維護時照著路徑實走一遍。"
                            % (row["id"], row["feature"] or "?", days)),
                "age_minutes": int(days * 1440)})
        # **距上次維護超過 30 天、但因工單進行中延後** → 一樣要報（寫明延後原因）。
        days = self._feature_map_days_since_maintenance(code)
        if days is not None and days > FEATURE_MAP_MAINTENANCE_DAYS:
            in_flight = self._feature_map_work_in_flight()
            if in_flight:
                problems.append({
                    "code": workflow.GAP_FEATURE_MAP_STALE, "kind": "feature_map",
                    "id": code,
                    "message": ("距上次功能地圖維護已經 %.0f 天，但還有 %d 棒工單在跑"
                                "→ 維護延後（避免維護的實操干擾施工中的產品）。"
                                "補法：等工單跑完，下一趟 tick 就會派維護。"
                                % (days, in_flight)),
                    "age_minutes": int(days * 1440)})
        # **退件到上限 → 停派**（規格 §10.4c：要人裁決，附人的出口）。
        for row in self.conn.execute(
                "SELECT target_id, from_state, COUNT(*) AS n FROM decisions"
                " WHERE action = 'rejected' AND from_state IN (?,?)"
                " GROUP BY target_id, from_state HAVING n >= ?",
                (workflow.STAGE_FEATURE_MAP_SCAN,
                 workflow.STAGE_FEATURE_MAP_MAINTENANCE,
                 FEATURE_MAP_MAX_REJECTIONS)).fetchall():
            problems.extend([{
                "code": workflow.GAP_FEATURE_MAP_REJECTED, "kind": "feature_map",
                "id": str(row["target_id"]),
                "message": ("功能地圖的 %s 棒被退件 %d 次 → 已停派"
                            "（**引擎不再重派**），要人裁決。"
                            "補法：人宣告跳過本輪維護（理由記 journal），"
                            "或修好那一列再重新觸發。"
                            % (row["from_state"], row["n"])),
                "age_minutes": 0}])
        return problems

    def _run_health_check(self, report: Dict[str, Any]) -> None:
        """每趟 tick 巡檢一次；**新問題寫進正本**（journal），其餘只更新狀態。

        寫 journal 是為了「事後查得到」；不重複寫同一個問題是為了不灌爆正本。
        """
        problems = self.health_check()
        report["health"] = problems
        for problem in problems:
            flag = "health:%s:%s:%s" % (problem["code"], problem["kind"], problem["id"])
            with store.tx(self.conn):
                if not store.counter_mark_once(self.conn, flag):
                    continue
                store.journal(self.conn, "health.problem", problem["id"],
                              detail={"code": problem["code"], "kind": problem["kind"],
                                      "message": problem["message"],
                                      "age_minutes": problem.get("age_minutes", 0)})
            report["errors"].append(problem["message"])

    def _notify_unassigned(self, kind: str, target_id: str, state: str,
                           role: str, report: Dict[str, Any]) -> None:
        """把「沒有人接手」**寫進正本**（journal）——每個 (單, 狀態) 只記一次。

        引擎的聲音要留得下來：tick 報告會被下一次覆蓋，只有 journal 會留著，
        事後查得到「這張單在這個狀態上等過人、而且當時沒人接手」。
        """
        message = ("工單 %s 在 %s 沒有可用席位（%s 沒人認領），派不出去"
                   % (target_id, state, role))
        if kind == "issue":
            message = ("ISSUE %s 在 %s 沒有可用席位（%s 沒人認領），派不出去"
                       % (target_id, state, role))
        flag = "no_seat_notified:%s:%s:%s" % (kind, target_id, state)
        with store.tx(self.conn):
            if not store.counter_mark_once(self.conn, flag):
                return
            store.journal(self.conn, "dispatch.no_seat", target_id,
                          detail={"kind": kind, "state": state, "role": role,
                                  "message": message})
        report["errors"].append(message)

    def _milestone_live_works(self, milestone_id: str) -> int:
        """這個里程碑底下**還活著的工單**有幾張（未結案、未被取代）。"""
        row = self.conn.execute(
            store.SQL_WORK_COUNT_LIVE_BY_MILESTONE,
            (milestone_id, workflow.CLOSED)).fetchone()
        return int(row["n"] or 0)

    def _note_milestone_gate(self, work: Dict[str, Any], current: Dict[str, Any],
                             report: Dict[str, Any]) -> None:
        """**里程碑閘擋住派工 → 講出原因**（2026-12-24 live 實測）。

        **病根**：當前里程碑底下**一張工單都沒有**時，這一段不會有任何棒開著
        → 段末對照不會觸發 → 里程碑不會收掉 → 後面的段永遠輪不到 →
        **沒有棒、沒人在等、單子卻沒結案** → 引擎靜靜停擺，
        而且 tick 報告裡什麼痕跡都沒有（`deferred_dispatch` 也是空的）。

        live 實測：`NEXTFLOW-MVP` 的 MS-002 底下 0 張工單，
        W-013 掛在 MS-003 → 被里程碑閘擋住、派不出去。

        **要講的兩件事**：① 被誰擋住；② 當前里程碑底下有沒有活工單
        （有 → 只是還沒輪到；沒有 → 這一段沒東西可做，要人裁決）。
        """
        mine = work.get("milestone_id") or ""
        live = self._milestone_live_works(current["id"])
        message = ("工單 %s 掛在 %s，但當前里程碑是 %s（底下 %d 張活著的工單）"
                   "→ 里程碑閘擋住，現在不派"
                   % (work["id"], mine or "（未掛）", current["id"], live))
        flag = "milestone_gate:%s:%s" % (current["id"], work["id"])
        with store.tx(self.conn):
            if store.counter_mark_once(self.conn, flag):
                store.journal(self.conn, "dispatch.milestone_gate", work["id"],
                              detail={"milestone": current["id"],
                                      "work_milestone": mine,
                                      "live_works": live, "message": message})
        report.setdefault("deferred_dispatch", []).append(
            {"kind": "work", "target": work["id"], "state": work["state"],
             "role": "", "reason": message})

    def _milestone_gate_problems(self) -> List[Dict[str, Any]]:
        """**里程碑閘擋住而且當前段落沒有東西可做 → 問人**（2026-12-24）。

        判準（全成立才算）：
        1. 還有工單沒結案；
        2. **沒有任何開著的棒**（有棒 → 有人在做，這不是停擺）；
        3. 當前里程碑底下**沒有任何活著的工單**（這一段沒有東西可做）；
        4. 有工單被里程碑閘擋在後面的段（派不出去）。

        **為什麼要問人**：解法是設計裁決，引擎不能自己決定——
        要嘛補一張當前里程碑的工單，要嘛讓這一段收掉（里程碑檢視 → 下一段），
        要嘛把那張單改掛到當前里程碑。哪一條對，是 PLANNER／人的判斷。
        """
        problems: List[Dict[str, Any]] = []
        current = self._current_milestone()
        if current is None:
            return problems
        open_work = self.conn.execute(
            store.SQL_WORK_COUNT_LIVE,
            (workflow.CLOSED,)).fetchone()["n"]
        if not int(open_work or 0):
            return problems
        open_tasks = self.conn.execute(
            store.SQL_TASK_COUNT_OPEN).fetchone()["n"]
        if int(open_tasks or 0):
            return problems
        if self._milestone_live_works(current["id"]):
            return problems
        blocked = self.conn.execute(
            "SELECT id, title, milestone_id FROM works"
            " WHERE state <> ? AND COALESCE(superseded_by, '') = ''"
            " AND (milestone_id IS NULL OR milestone_id <> '')",
            (workflow.CLOSED,)).fetchall()
        blocked = [dict(r) for r in blocked
                   if (r["milestone_id"] or "") != current["id"]]
        if not blocked:
            return problems
        ids = "、".join(r["id"] for r in blocked)
        problems.append({
            "code": "milestone_gate", "kind": "milestone", "id": current["id"],
            "message": ("里程碑 %s（%s）底下**沒有任何活著的工單** → 這一段沒東西可做；"
                        "而 %s 掛在後面的段 → 被里程碑閘擋住、派不出去。"
                        "沒有棒開著、沒人在等、單子卻沒結案 → **引擎停擺**。"
                        "需要人裁決：補一張 %s 的工單／讓這一段收掉（里程碑檢視）"
                        "／把那張單改掛到 %s。"
                        % (current["id"], current["name"] or "", ids,
                           current["id"], current["id"])),
            "blocked_works": ids,
            "age_minutes": 0})
        return problems

    def _void_empty_legacy_milestones(self, report: Dict[str, Any]) -> None:
        """**舊的、從來沒有任何工單的里程碑 → 自動收掉**（2026-12-24）。

        **為什麼需要**：2026-12-24 之前建立的里程碑沒有「宣告需求」這件事，
        所以可能留下一段**底下永遠不會有工單**的段落（live 實測 NEXTFLOW-MVP
        的 MS-002：18:22 的 W-012 掛在 MS-003，卻被 MS-002 擋住 →
        沒有棒、沒人在等、單子卻沒結案 → 引擎靜靜停擺）。

        **為什麼是「自動收掉」而不是問人**：使用者裁決 2026-12-24——
        「**空里程碑本來就不該出現**」。既然它不該存在，遇到了就清掉，
        讓流程往前；**不刪資料**（只標成 done，journal 留下原因）。

        **只收「舊的」**：新建立的里程碑一定宣告了需求 → 不會被這裡碰到
        （宣告了需求卻沒拆出工單 → 由拆單放行守門擋下，不是這裡）。
        """
        rows = self.conn.execute(
            "SELECT id, name FROM milestones WHERE state = ?", (workflow.MS_OPEN,)
        ).fetchall()
        for row in rows:
            milestone_id = row["id"]
            declared = self.conn.execute(
                "SELECT COUNT(*) AS n FROM milestone_requirements WHERE milestone_id = ?",
                (milestone_id,)).fetchone()["n"]
            if int(declared or 0):
                continue
            has_work = self.conn.execute(
                store.SQL_WORK_COUNT_BY_MILESTONE,
                (milestone_id,)).fetchone()["n"]
            if int(has_work or 0):
                continue
            # 這一張單都沒有、也沒宣告需求 → 這一段沒有內容 → 收掉。
            with store.tx(self.conn):
                self.conn.execute(
                    store.SQL_MILESTONE_SET_STATE,
                    (workflow.MS_DONE, store.now(), milestone_id))
                store.journal(self.conn, "milestone.void", milestone_id,
                              detail={"reason": "這一段底下從來沒有任何工單，"
                                                "而且沒宣告需求 → 自動收掉，"
                                                "讓後面的段能往前"})
            report.setdefault("voided_milestones", []).append(
                {"milestone": milestone_id, "name": row["name"] or "",
                 "reason": "底下沒有任何工單 → 自動收掉"})

    def _notify_deferred(self, kind: str, target_id: str, state: str,
                         role: str, report: Dict[str, Any]) -> None:
        """**席位忙 → 延後派工**（2026-11-27 使用者裁決「一張一張派」）。

        跟 `_notify_unassigned` 分開是因為**處置完全不同**：

        - 沒人認領席位 → 要人去開 session → 進 `errors`（要出聲）。
        - 席位有人但正在忙 → **不用叫人**，等下一趟 tick 就會再派
          → 只留 journal（同一張單同一個狀態只記一次，避免每 30 秒洗一次），
          並在 tick 報告的 `deferred_dispatch` 裡留一份現況。
        """
        flag = "dispatch_deferred:%s:%s:%s" % (kind, target_id, state)
        message = ("工單 %s 在 %s 等一等：%s 正在忙，做完才派下一張"
                   % (target_id, state, role or "該角色"))
        with store.tx(self.conn):
            if store.counter_mark_once(self.conn, flag):
                store.journal(self.conn, "dispatch.deferred", target_id,
                              detail={"kind": kind, "state": state, "role": role,
                                      "message": message})
        report.setdefault("deferred_dispatch", []).append(
            {"kind": kind, "target": target_id, "state": state, "role": role})

    def _dispatch_pending(self, report: Dict[str, Any]) -> None:
        """派發目前里程碑中尚無開啟任務的工單。"""
        # **9.2b：派第一張施工單之前，先看有沒有靜態檢查基礎。**
        # 沒有 → 先派「建靜態檢查基礎」棒，**暫緩派施工單**。
        lint_ready = self._ensure_lint_setup(report)
        rows = self.conn.execute(
            "SELECT * FROM works w WHERE state <> ? AND awaiting_human = 0"
            " AND COALESCE(w.superseded_by, '') = ''"
            " AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.work_id = w.id"
            " AND t.status = 'open') ORDER BY w.id",
            (workflow.CLOSED,)).fetchall()
        for row in rows:
            work = dict(row)
            with store.tx(self.conn):
                if work["state"] == workflow.BACKLOG and self.conn.execute(
                    "SELECT 1 FROM tasks WHERE stage=? AND status='open'",
                    (workflow.STAGE_DECOMPOSE,)).fetchone():
                    continue
                if work["depends_on"] != "[]" and self.conn.execute(
                    "SELECT 1 FROM json_each(?) d JOIN works p ON p.id=d.value"
                    " WHERE p.state <> ? OR COALESCE(p.superseded_by,'') <> '' LIMIT 1",
                    (work["depends_on"], workflow.CLOSED)).fetchone():
                    continue
                # **契約先行（DUMMY）依賴不阻擋派工**（2026-12-01）。
                #
                # 這是 DUMMY 機制的**核心**：軟依賴的前置還在做的時候，
                # 這張單照樣可以派出來（照契約施工）→ 席位不必空轉。
                #
                # **但契約必須真的存在**：contract_on 記的是「前置的契約摘要」，
                # 沒有它就等於無契約可依 → 那就不能派（擋下來，別讓下游瞎猜）。
                if work.get("contract_on") and work["contract_on"] != "{}":
                    contracts = json.loads(work["contract_on"] or "{}")
                    if any(not str(v or "").strip() for v in contracts.values()):
                        continue
                current = self._current_milestone()
                if current is not None:
                    mine = work.get("milestone_id")
                    if mine and mine != current["id"]:
                        # **里程碑閘擋住**：這張單掛在後面的段 → 現在不能派。
                        #
                        # **為什麼要把原因講出來**（2026-12-24 live 實測）：
                        # 當前里程碑底下**一張工單都沒有**時，這一段永遠不會觸發
                        # 段末對照 → 里程碑不會收掉 → 後面的段永遠輪不到 →
                        # 沒有棒、沒人在等、單子卻沒結案 → 引擎靜靜停擺，
                        # 而且 tick 報告裡什麼痕跡都沒有。
                        self._note_milestone_gate(work, current, report)
                        continue  # 還沒輪到這一段
                backlog = work["state"] == workflow.BACKLOG
                # **派工前的最後一道過濾**（10.5b）：用 `dispatchable` 判定
                # 「這張單現在可不可以派」——查詢形狀不改，這裡是第二道防線。
                open_tasks = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE work_id = ?"
                    " AND status = 'open'", (work["id"],)).fetchone()["n"]
                if not workflow.dispatchable(work["state"],
                                             work.get("superseded_by") or "",
                                             int(open_tasks)):
                    continue
                stage = workflow.DESIGN if backlog else work["state"]
                if stage == workflow.BUILD and not lint_ready:
                    # **9.2b：靜態檢查基礎還沒建好 → 暫緩派施工單。**
                    # （建基礎棒已經派了；設定檔出現後引擎會收掉它再派施工單。）
                    continue
                task_id = self._create_task_for_state(work["id"], stage, self.conn, bump=backlog)
            if task_id:
                report["dispatched"].append({"work": work["id"], "task": task_id})
            else:
                role = (workflow.WORK_STATES.get(stage) or {}).get("role") or ""
                # **歸屬鎖（DEC-032）**：這張單仍歸屬某席位、那席位現在忙 →
                # **等它**，不是「沒人接手」（別去叫人多開一個 session）。
                if self._owner_lock_state("work", work["id"], stage) == "owner_busy":
                    self._notify_owner_locked("work", work["id"], stage, report)
                    continue
                # **分兩種情形**（2026-11-27 使用者裁決「一張一張派」）：
                # - `busy`：席位有人，但正在忙 → **不用找人**，等下一趟 tick。
                # - `no_seat`：根本沒人認領席位 → **要出聲**，沒有人知道要開 session。
                if self._seat_block_reason(role or "") == "busy":
                    self._notify_deferred("work", work["id"], stage, role, report)
                    continue
                # **沒有人接手要出聲**——不能靜靜卡住。
                # live 實測（2026-11-23 00:43~10:41）：角色沒認領席位 →
                # 派工送不出去、10 小時零提交，**引擎完全沒有留下任何訊息**
                # （journal 只有 dispatch.verify）。沒有訊息就沒有人知道要開 session。
                self._notify_unassigned("work", work["id"], stage, role or "該角色", report)

    def _heal_rejected_tasks(self, report: Dict[str, Any]) -> None:
        """**退件卻沒有重新派工**的舊 task → 收掉，讓這張單重新被派。

        為什麼需要這條自癒：正常的退件路徑會「收掉舊 task ＋ 建新 task」，
        所以「task 還開著、而且它自己的提交被退件」= 異常
        （退件路徑漏了重新派工時就長這樣）。

        live 實測（2026-11-23 20:18）：W-002／W-003 的 rework_design 提交被
        `apply.rejected` 擋下，舊路徑沒有重新派工 → task 一直開著、
        角色沒人通知 → 兩小時零動作。有了這條，引擎自己就會收掉重派。

        **已標待人處理的不動**：那時單子是在等人裁決，不是「忘了重派」。
        """
        rows = self.conn.execute(
            "SELECT t.id AS task_id FROM tasks t"
            " LEFT JOIN works w ON w.id = t.work_id"
            " LEFT JOIN issues i ON i.id = t.issue_id"
            " WHERE t.status = 'open'"
            " AND COALESCE(w.awaiting_human, 0) = 0"
            " AND COALESCE(i.awaiting_human, 0) = 0"
            " AND EXISTS (SELECT 1 FROM submissions s WHERE s.task_id = t.id"
            "             AND s.status = 'rejected')").fetchall()
        for row in rows:
            with store.tx(self.conn):
                store.cancel_task(self.conn, row["task_id"])
            report["dispatched"].append({"task": row["task_id"],
                                         "note": "healed-rejected"})

    def _counter_value(self, name: str) -> int:
        return store.counter_value(self.conn, name)

    def _counter_set(self, name: str, value: int) -> None:
        self.conn.execute("INSERT INTO counters(name, value) VALUES (?, ?)"
                          " ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                          (name, int(value)))

    def _reset_global_wake_budget(self) -> None:
        """**把全域喚醒的輪數預算歸零**（2026-12-17 修 live 永久靜默）。

        **原本的 bug**：輪數計數器 `global_wake_rounds` 一旦用滿 3 輪，
        **永遠不會再重設** → 那一次停擺之後，引擎再也無法用全域喚醒救場，
        之後任何新的停擺都會安靜死去（live 實測 2026-12-17 03:53 之後）。

        **什麼時候該歸零**：**局面變了**就該給新的預算。
        - 開了新工單 → 新的局面（要人做新的事）；
        - 有工單往前推進（套用了一份交件）→ 有進展，之前的停擺已不同。

        這不是放寬門檻：洗版防線（GLOBAL_WAKE_REPEAT_SECONDS 30 分鐘間隔、
        每輪最多送一次）**照舊**；歸零只是讓「上一個局面的 3 輪」不會
        連坐「下一個局面」。
        """
        if not self._counter_value("global_wake_rounds"):
            return
        with store.tx(self.conn):
            self._counter_set("global_wake_rounds", 0)
            # 「用完了」那條留痕旗標也要一起清 → 否則下次用完又不會寫 journal。
            self._counter_set("global_wake_exhausted_logged", 0)
            store.journal(self.conn, "global_wake.budget_reset", "",
                          detail={"reason": "局面變了（新工單／有進展）→ 喚醒預算歸零"})

    # ------------------------------------------------------------ 宿主活動

    def _host_sessions(self) -> List[Dict[str, Any]]:
        """這一趟的宿主終端快照（**每趟只掃一次**）。"""
        cached = getattr(self, "_host_sessions_cache", None)
        if cached is None:
            try:
                cached = platform.scan_host_sessions()
            except Exception:  # noqa: BLE001  # 理由：掃不到就當沒有快取
                cached = []
            self._host_sessions_cache = cached
        return cached

    def _host_activity(self, session_id: str) -> Dict[str, Any]:
        """**這個 session 最後在幹嘛**（在等模型？在跑工具？回合已結束？查不到？）

        查不到就回 `unknown`——**不要猜**。呼叫端自己決定怎麼處理
        （「查不到」不等於「沒在動」）。
        """
        if not session_id:
            return {"state": hostact.STATE_UNKNOWN, "at": None, "source": "none"}
        row = self.conn.execute(
            store.SQL_ROLE_AGENT_BY_SESSION, (session_id,)).fetchone()
        agent = (row["agent"] if row else "") or ""
        return hostact.session_activity(
            session_id, agent, endpoint=self.endpoint, binary=self.binary,
            host_sessions=self._host_sessions())

    def _diagnose_wakeup_failure(self, row: Dict[str, Any], wakeup_count: int) -> str:
        """**為什麼叫不醒？** → 診斷成因、寫 journal、回報給人（2026-12-02）。

        **為什麼要這樣**：引擎的紅線是「不得靜靜卡住」。
        但**問人之前要先說清楚是為什麼叫不醒**——
        光說「又卡了」，人只會再花時間找原因；
        說清楚「代理卡在權限提示的畫面上，等你按鍵」，
        人一看就懂該做什麼。

        **診斷用證據，不用猜**：
        1. 宿主回執的 stage／observation（這幾筆喚醒送出去時存下來的）；
        2. transcript 判出的 agent 狀態（等模型／跑工具／收合／閒置）；
        3. 宿主 session 清單裡找不找得到這個 session。

        回傳成因代碼（`hostact.CAUSE_*`）。
        """
        task_id = row["task_id"]
        session_id = row["assigned_session"] or ""
        target_id = row["work_id"] or row["issue_id"] or ""

        # 證據一：這幾筆喚醒送出去時，宿主回了什麼 stage。
        stages: List[str] = []
        observation = ""
        for item in self.conn.execute(
                "SELECT delivery_stages, delivery_observation FROM outbox"
                " WHERE kind = 'wakeup' AND target_id = ?"
                " ORDER BY id DESC LIMIT 1", (target_id,)).fetchall():
            stages = json.loads(item["delivery_stages"] or "[]")
            observation = item["delivery_observation"] or ""
            break

        # 證據二：這個 session 現在在做什麼（等模型／跑工具／收合）。
        activity = self._host_activity(session_id)
        host_state = str(activity.get("state") or hostact.STATE_UNKNOWN)

        # 證據三：宿主清單裡還找不找得到這個 session。
        session_found = True
        if session_id:
            session_found = any(
                str(s.get("handle") or "") == session_id
                for s in self._host_sessions())

        cause = hostact.classify_wakeup_failure({
            "stages": stages,
            "observation": observation,
            "host_state": host_state,
            "session_found": session_found,
        })

        with store.tx(self.conn):
            # **只在成因變化時才寫 journal**——否則每 tick 都寫一遍會灌爆 journal。
            # **雜湊要穩定**：Python 的 `hash()` 每個行程的鹽不同，
            # resident 一重啟就算不出同一個值 → 會重複寫 journal。
            # **+1** 是為了讓 0 保留給「還沒記過」→ 第一次一定會寫。
            fingerprint = int(hashlib.sha256(cause.encode("utf-8")).hexdigest()[:8], 16) + 1
            seen = self._counter_value("wakeup_cause:%s" % task_id)
            if seen != fingerprint:
                self._counter_set("wakeup_cause:%s" % task_id, fingerprint)
                store.journal(self.conn, "wakeup.exhausted", target_id,
                              session_id=session_id,
                              detail={"task_id": task_id, "cause": cause,
                                      "wakeup_count": wakeup_count,
                                      "stages": stages,
                                      "host_state": host_state,
                                      "session_found": session_found,
                                      "explanation": hostact.explain_wakeup_failure(cause)})
        return cause

    def _activity_baseline(self, baseline: str, activity: Dict[str, Any]) -> float:
        """計時基準：**正本的交件時間**與**宿主的最後活動時間**取較晚者。

        為什麼要取較晚者：agent 可能一直有動作（跑批次、跟模型往返）
        卻還沒交件——這時正本的交件時間很舊，但**它沒有卡住**。
        用較晚者當起點 → 不會把「正在做事」誤判成「失聯」。
        """
        epoch = 0.0
        if baseline:
            try:
                epoch = time.mktime(time.strptime(baseline[:19], "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                epoch = 0.0
        at = activity.get("at")
        if at:
            epoch = max(epoch, float(at))
        return epoch

    def _wake_up_idle_roles(self, report: Dict[str, Any]) -> None:
        """**依照單據狀態判斷現在是誰該做；沒有人在做就喚醒他。**

        角色收到派工就結束回合（規格：交件收到確認就收工）→ 引擎只能靠
        **再推一把**把它叫回來。這就是「喚醒」。

        live 實測（2026-11-23 一天）：三張單有很長一段時間是「派了、沒人回」，
        角色不再動作、單子就停在那裡（健康巡檢抓得到，但**光說不叫沒用**）。

        **喚醒提示詞裡不能出現 task_id**：回執核對（`hostterm.verify_host`）
        會把「user 項含 task_id、且之後有 assistant 回覆」當成這一棒已交件
        → 喚醒帶 task_id 會造成**假回執**，引擎會誤以為有人交了。
        所以喚醒用**獨立錨點**（outbox 的 task_id 欄放這個錨點），
        送達狀態靠它核對，不會碰到真的 task_id。
        """
        now = time.time()
        rows = self.conn.execute(
            "SELECT t.id AS task_id, t.work_id, t.issue_id, t.stage, t.assigned_session,"
            "       t.assigned_role, t.created_at, t.updated_at"
            " FROM tasks t WHERE t.status = 'open'").fetchall()
        for row in rows:
            task_id = row["task_id"]
            # 這一棒自己已經有提交在途 → 角色有在做事，不用叫
            inflight = self.conn.execute(
                store.SQL_SUBMISSION_COUNT_OPEN_BY_TASK, (task_id, SUB_PENDING, SUB_UNVERIFIED)).fetchone()["n"]
            if inflight:
                continue
            count = self._counter_value("wakeups:%s" % task_id)
            if count >= MAX_WAKE_UPS:
                # **喚醒用完 → 先診斷「為什麼叫不醒」，再問人**（2026-12-02）。
                #
                # **舊行為**：`continue` 靜靜跳過 → 引擎從此再也不看這一棒，
                # 也不寫 journal、也不在 health_check 回報 →
                # live 實測（PRJ-8BW3EJ）：W-013 那棒被喚醒 3 次後，
                # **接下來 7 小時零事件**，人只看到「又卡了」，
                # 完全不知道真正原因是「代理卡在權限提示／更新提示，等人按鍵」。
                #
                # → 現在：**診斷成因 → 寫 journal → 在 health_check 回報原因與下一步**。
                #   診斷要用**證據**（宿主回執的 stage／observation、
                #   transcript 判出的 agent 狀態），不是猜。
                self._diagnose_wakeup_failure(row, count)
                continue
            last = self._counter_value("wakeup_at:%s" % task_id)
            if last and now - float(last) < WAKE_UP_REPEAT_SECONDS:
                continue
            # 這個角色最近有沒有別的動作？（同一個 session 可能在忙別的單）
            role_row = self.conn.execute(
                store.SQL_SUBMISSION_LAST_BY_ROLE,
                (row["assigned_role"] or "",)).fetchone()
            last_activity = max([x for x in [
                (row["updated_at"] or ""), (row["created_at"] or ""),
                (role_row["t"] or "")] if x] or [""])
            # **宿主側判型**（使用者裁決 2026-11-25）：
            # 只有「完全沒動靜」才催——**在等模型、在跑工具、剛被壓縮**
            # 都不算沒動靜（實測：15 次誤判，agent 每一分鐘都還有紀錄，
            # 最後一筆全是模型請求，其中 4 次是模型端直接回錯）。
            activity = self._host_activity(row["assigned_session"] or "")
            state = str(activity.get("state") or hostact.STATE_UNKNOWN)
            if hostact.is_alive(state):
                # 還活著 → **不催**（插訊息會打斷它正在做的事）。
                # 但模型端卡太久 → 記一個健康事件（**不收掉 task**）。
                at = activity.get("at")
                if at and now - float(at) > MODEL_STALL_SECONDS:
                    with store.tx(self.conn):
                        store.journal(self.conn, "health.model_stalled", task_id,
                                      session_id=row["assigned_session"],
                                      detail={"role": row["assigned_role"], "state": state,
                                              "idle_minutes": int((now - float(at)) // 60)})
                continue
            since = self._activity_baseline(last_activity, activity)
            if not since:
                continue
            if now - since < WAKE_UP_SECONDS:
                continue
            # **查不到宿主紀錄** → 門檻加倍（保守：寧可晚點催，也不要誤殺）。
            if state == hostact.STATE_UNKNOWN:
                if now - since < WAKE_UP_SECONDS * UNKNOWN_ACTIVITY_MULTIPLIER:
                    continue

            # 目標單現在是什麼狀態、該誰做 → 喚醒訊息要講清楚
            target_id = row["work_id"] or row["issue_id"] or ""
            state = ""
            title = ""
            if row["work_id"]:
                work = workflow.load_work(self.conn, row["work_id"])
                if work:
                    state = work.get("state") or ""
                    title = work.get("title") or ""
            else:
                issue = workflow.load_issue(self.conn, row["issue_id"])
                if issue:
                    state = issue.get("state") or ""
            stage_title = (workflow.WORK_STATES.get(row["stage"]) or {}).get("title") or row["stage"]

            count += 1
            anchor = "WU%s" % hashlib.sha1(  # noqa: S324  # 理由：只用來比對內容（指紋／去重），不是安全用途
                ("%s:%d" % (task_id, count)).encode("utf-8")).hexdigest()[:12]
            # **這一輪的 message_id 也由引擎發**（agent 照抄就不會撞車——
            # 實測 2026-11-25：agent 自己編的 id 重複 → 被 receipt.message_reused 退件）。
            # 它是雜湊，**不含真的 task_id** → 不會造成假回執。
            version = ""
            if row["work_id"]:
                wrow = self.conn.execute(
                    store.SQL_WORK_VERSION_BY_ID, (row["work_id"],)).fetchone()
                version = wrow["version"] if wrow else ""
            message_id = platform.dispatch_message_id(
                {"id": task_id, "created_at": row["created_at"]}, {"version": version})
            # **喚醒要帶三樣東西**：這一棒要交什麼（契約）、現況從哪裡查
            # （fbflow_read）、上一次被退的話為什麼被退、要怎麼改。
            # 舊版只叫角色「照工單檔案的『現在這一棒』交件」——檔案層取消後
            # 那句話指向一份**不再更新**的舊檔，角色會照著舊狀態做事
            # （live 實測 2026-11-24：PLANNER 收到喚醒後去讀舊工單檔，
            #  搞不清楚自己要交什麼，最後什麼都沒交）。
            if row["work_id"]:
                contract = workflow.stage_contract(row["stage"] or "")
            else:
                contract = workflow.issue_stage_contract(row["stage"] or "")
            text = ("【FBF ENGINE 喚醒】這一棒還沒交件，現在**輪到 %s** 做。\n"
                    "單據：%s（%s）\n"
                    "這一棒：%s\n"
                    "message_id：%s（交件時用這個）\n"
                    "錨點：%s（請在回覆裡帶上這段，引擎才知道有送達）\n"
                    % (row["assigned_role"] or "該角色", target_id,
                       title or state, stage_title, message_id, anchor))
            if contract:
                text += "\n## 現在這一棒：要交的東西\n\n"
                text += "\n".join(prompts.contract_lines(contract, brief=True)) + "\n"
            kind = "work" if row["work_id"] else "issue"
            target_kind = "work" if row["work_id"] else "issue"
            text += ("\n## 怎麼交\n"
                     "1. fbflow_status() 看你的待辦（裡面有這一棒的 task_id）。\n"
                     "2. fbflow_read(target_kind=%s, target_id=%s) 讀正本快照"
                     "（內容、驗收方式、既有解法）。\n"
                     "3. 用 fbflow_report_%s 回報（task_id 用步驟 1 的那個）。\n"
                     % (target_kind, target_id, "work" if row["work_id"] else "issue"))
            rejection = self._pending_rejection_note(
                self.conn, kind, target_id,
                task_hint="task_id 用 fbflow_status() 查你的待辦（喚醒訊息不帶 task_id）")
            if rejection:
                text += "\n" + rejection + "\n"
            with store.tx(self.conn):
                self._counter_set("wakeups:%s" % task_id, count)
                self._counter_set("wakeup_at:%s" % task_id, int(now))
                self._enqueue_outbox(self.conn, anchor, "wakeup",
                                     row["assigned_session"], row["assigned_role"] or "",
                                     target_id, text)
                store.journal(self.conn, "wakeup.send", target_id,
                              session_id=row["assigned_session"],
                              detail={"task_id": task_id, "stage": row["stage"],
                                      "role": row["assigned_role"], "anchor": anchor,
                                      "count": count})
            report["dispatched"].append({"task": task_id, "note": "wakeup",
                                         "anchor": anchor})

    # ------------------------------------------------------------ 收合上下文

    def _role_of_work(self, state: str) -> str:
        """這張單現在**等誰**做。

        `backlog` 的下一棒是「解法設計」→ 等 THINKER（派工時就是這樣算的）。
        """
        stage = workflow.DESIGN if state == workflow.BACKLOG else state
        return (workflow.WORK_STATES.get(stage) or {}).get("role") or ""

    def _waiting_predecessors(self, work_id: str, depends_on: Any) -> List[str]:
        """這張單**還在等哪些前置工單**（沒結案的、或已被取代的）。

        **為什麼要有**（2026-11-30，補引擎缺口①）：
        前置工單沒結案 → 這張單本來就**不該**有提交。
        沒有這條判斷 → 健康巡檢會把它報成「停滯、可能 session 關了」，
        **那是假的**（live 實測 11-30：W-008 停在 backlog 被誤報 45 分鐘，
        真相只是它等 W-007 結案）→ 人會照著錯的方向去查。

        **判斷與派工用的是同一套條件**（見 `_dispatch_pending`）：
        前置只要「沒結案」或「已被取代」→ 這張單就還不能派。
        """
        raw = depends_on or "[]"
        if isinstance(raw, str):
            try:
                ids = json.loads(raw)
            except ValueError:
                ids = []
        else:
            ids = list(raw)
        waiting: List[str] = []
        for dep in ids:
            row = self.conn.execute(
                "SELECT state, superseded_by FROM works WHERE id = ?", (dep,)).fetchone()
            if row is None:
                continue
            if row["state"] != workflow.CLOSED or (row["superseded_by"] or ""):
                waiting.append(str(dep))
        return waiting

    def _seat_is_idle(self, role: str, session_id: str) -> bool:
        """**看單據狀態**判定這個 session 現在有沒有工作可以做。

        1. 這個 session 自己有開著的 task → 有工作（不算閒置）。
        2. 有單據正處於「等這個角色做」的狀態，而且**還沒有人做**
           → 引擎下一趟 tick 就會派給它（或同角色的別人）→ 不算閒置。
        3. **但那張單的前置工單還沒結案 → 它現在誰都接不到**
           → 引擎**不會**派（`_dispatch_pending` 的 depends_on 判斷）
           → 不算「等一下就有事做」。
        4. 都沒有 → 它現在沒事做（單據都在別人手上、或都結束了）。
        """
        if not role or not session_id:
            return False
        inflight = self.conn.execute(
            store.SQL_TASK_COUNT_OPEN_BY_ASSIGNEE, (session_id, workflow.STAGE_CAPACITY)
        ).fetchone()["n"]
        if inflight:
            return False
        for row in self.conn.execute(
                store.SQL_WORK_LIVE_IDS,
                (workflow.CLOSED,)).fetchall():
            if self._role_of_work(row["state"]) != role:
                continue
            # **前置工單還沒結案 → 這張單現在誰都接不到**
            # （與 `_dispatch_pending` 用**同一套**條件，見該處的 depends_on 判斷）。
            #
            # 2026-12-01 live 實測：THINKER 的 W-010～W-014 全部排在 W-009 之後，
            # W-009 還在 WORKER 手上 → 引擎卻判定「THINKER 有活要幹」→ 永遠不收合它
            # → 它的上下文一路長到宿主視窗的門檻 → 宿主自己收合 → 專屬 UUID 跟著不見
            # → 那個 session 之後每次寫入都被 `G-SESSION-UNVERIFIED` 擋
            # → **永久失能**（這正是 2026-12-01 拿掉 `/clear` 的原因）。
            #
            # **被前置卡住的單不算「等一下就有事做」**——它要等的是別人，不是這個席位。
            if self._waiting_predecessors(row["id"], row["depends_on"]):
                continue
            taken = self.conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE work_id = ? AND status = 'open'",
                (row["id"],)).fetchone()["n"]
            if not taken:
                # 這張單等這個角色、而且還沒有人做 → 它等一下就有事做。
                return False
        for row in self.conn.execute(
                store.SQL_ISSUE_LIVE_IDS,
                (workflow.ISSUE_CLOSED,)).fetchall():
            issue_role = (workflow.ISSUE_STATES.get(row["state"]) or {}).get("role") or ""
            if issue_role != role:
                continue
            taken = self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_ISSUE,
                (row["id"],)).fetchone()["n"]
            if not taken:
                return False
        return True

    def _session_last_submission(self, session_id: str) -> str:
        """這個 session 最近一次**交件**的時間（沒有就回 ""）。

        用它判斷「自上次收合之後，這個 session 有沒有又做事」——
        只靠引擎自己記的「上次要求收合」不足以分辨
        「它又做了一張單（上下文又長了）」與「它從那之後就沒動過」。
        """
        if not session_id:
            return ""
        row = self.conn.execute(
            "SELECT MAX(created_at) AS ts FROM submissions WHERE session_id = ?",
            (session_id,)).fetchone()
        return (row["ts"] or "") if row else ""

    def _session_last_activity(self, session_id: str) -> str:
        """這個 session 最近一次有動作的時間（journal／派工／任務）。"""
        row = self.conn.execute(
            store.SQL_JOURNAL_LAST_TS,
            (session_id,)).fetchone()
        stamps = [row["ts"] or ""]
        for sql, params in (
                ("SELECT MAX(updated_at) AS ts FROM outbox WHERE recipient_session = ?",
                 (session_id,)),
                ("SELECT MAX(updated_at) AS ts FROM tasks WHERE assigned_session = ?",
                 (session_id,))):
            other = self.conn.execute(sql, params).fetchone()
            stamps.append(other["ts"] or "")
        return max(stamps)

    # ------------------------------------------------------------ 全域喚醒

    def _seat_is_quiet(self, seat: Dict[str, Any], now: float,
                       host_sessions: List[Dict[str, Any]]) -> Tuple[bool, str]:
        """**這個席位現在「沒在動」嗎？**（全域喚醒用）

        回傳 `(是不是沒在動, 原因)`。**只有 `True` 才能算沒在動**。

        判「有在動」的來源（保守優先，寧可少喚醒）：

        1. **宿主 presence 說 busy** → 有人正在跑 → 不算沒在動。
        2. **宿主活動判型是活著的**（等模型／跑工具／收合）→ 不算沒在動。
        3. 引擎側的活動基準（journal／outbox／task）離現在太近 → 不算沒在動。

        **查不到（unknown）→ 門檻加倍**：Claude 席位的 transcript 常常讀不到，
        這時寧可晚點喚醒，也不要誤判成「沒在動」而吵醒所有人。
        """
        session_id = seat["session_id"] or ""
        presence = hostterm.presence_of_handle(host_sessions, session_id)
        if presence == hostterm.BUSY:
            return False, "busy"
        activity = self._host_activity(session_id)
        state = str(activity.get("state") or hostact.STATE_UNKNOWN)
        if hostact.is_alive(state):
            return False, state
        baseline = self._activity_baseline(
            self._session_last_activity(session_id), activity)
        if not baseline:
            # **完全沒有活動基準** → 不知道它閒置多久 → 不喚醒（不猜）。
            return False, "no-baseline"
        threshold = GLOBAL_WAKE_IDLE_SECONDS
        if state == hostact.STATE_UNKNOWN or presence == hostterm.UNKNOWN:
            threshold *= UNKNOWN_ACTIVITY_MULTIPLIER
        if now - baseline < threshold:
            return False, "recent"
        return True, "idle"

    def _global_wake_command_ready(self, seat: Dict[str, Any]) -> bool:
        """**這個席位的宿主認得 `/FBF_ENGINE_MCP` 嗎？**

        認不得就不送——送過去只是一行普通文字，那是噪音，不是喚醒。

        - Claude Code：使用者層級 `~/.claude/commands/FBF_ENGINE_MCP.md`。
        - OpenCode：`~/.config/opencode/command/FBF_ENGINE_MCP.md`。
        - 認不出來的宿主 → 兩個地方都看。
        """
        agent = (seat["agent"] or "").lower()
        if agent == "claude":
            return claude_command.command_exists()
        if agent == "opencode":
            target = os.path.join(opencode_command.command_dir(paths.config_path()),
                                  opencode_command.COMMAND_FILENAME)
            return os.path.isfile(target)
        if claude_command.command_exists():
            return True
        target = os.path.join(opencode_command.command_dir(paths.config_path()),
                              opencode_command.COMMAND_FILENAME)
        return os.path.isfile(target)

    def _unfinished_scope(self) -> Tuple[int, int]:
        """**還沒結案的東西有幾件？**（全域喚醒用）

        回傳 `(session 還能動的件數, 只能等人裁決的件數)`。

        算進去的層級：

        - **工單**：狀態不是 `closed`。`awaiting_human = 1` → 只能等人。
        - **專案審查**：`project_reviews.state` 不是 `closed`。
          `reviewing` → 還能動；`awaiting_human` → 只能等人。

        **為什麼要把「等人裁決」分開**：session 動不了的事不該用喚醒去推——
        只有人能做 → 喚醒只會讓 session 醒來說「我在等」→ 那是噪音，
        而且會燒 token。這跟「停擺」是兩件事。

        專案輪次（`project_codes`）**不單獨算**：那一輪還開著是背景，
        真正還能動的是「工單」與「專案審查」。
        """
        actionable = 0
        waiting = 0
        for row in self.conn.execute(
                "SELECT awaiting_human FROM works WHERE state <> 'closed'"
                " AND COALESCE(superseded_by, '') = ''"):
            if int(row["awaiting_human"] or 0):
                waiting += 1
            else:
                actionable += 1
        for row in self.conn.execute(
                "SELECT state FROM project_reviews WHERE state <> 'closed'"):
            if str(row["state"] or "") == "awaiting_human":
                waiting += 1
            else:
                actionable += 1
        return actionable, waiting

    def _global_wake_all_sessions(self, report: Dict[str, Any]) -> None:
        """**所有席位都沒在動、單子還沒結案 → 喚醒所有人**（2026-12-15 使用者要求）。

        ## 補的是哪個洞

        單棒喚醒（`_wake_up_idle_roles`）只在「**有一棒開著**」時才推一把。
        如果所有棒都交完了、單子卻卡在某個狀態（例如 `adjudicate` 等 owner 派工），
        就**沒有任何一棒存在** → 單棒喚醒機制完全看不到這個洞 →
        整個系統靜靜停住，而且沒有任何錯誤訊息。

        ## 觸發條件（全部成立才送）

        1. **還沒結案**：有工單的狀態不是 `closed`。
        2. **沒有任何開著的棒**：有開著的棒 → 單棒喚醒機制更精準，由它負責
           （避免同一個角色被兩套機制重複打擾）。
        3. **所有席位都沒在動**：每一個席位都判定為閒置
           （`busy`／等模型／跑工具 → 都不算沒在動）。
        4. **洗版防線**：距上次全域喚醒夠久，而且總輪數還沒用完。

        ## 送出的是什麼

        **斜線指令本身**（`/FBF_ENGINE_MCP`）→ 走逐字輸入，
        沒有 agent 回覆可等 → 不做回執核對（跟收合同一套做法）。
        指令檔不存在 → 不送（送出去只是普通文字）。
        """
        now = time.time()
        actionable, waiting = self._unfinished_scope()
        if not actionable:
            # **剩下的事全都在等人裁決 → 不喚醒**：session 動不了，
            # 只有人能動 → 喚醒只是燒 token（這是「等裁決」不是「停擺」）。
            return
        open_tasks = self.conn.execute(
            store.SQL_TASK_COUNT_OPEN).fetchone()["n"]
        if int(open_tasks or 0):
            # **有棒開著 → 單棒喚醒機制負責**，這裡不插嘴。
            return
        seats = self.conn.execute(
            "SELECT session_id, role, agent FROM roles WHERE status = 'active'"
            " AND session_id IS NOT NULL AND session_id <> ''").fetchall()
        if not seats:
            return
        host_sessions = self._host_sessions()
        for seat in seats:
            quiet, why = self._seat_is_quiet(dict(seat), now, host_sessions)
            if not quiet:
                report["global_wake"] = {"state": "skipped", "reason": why,
                                         "session": seat["session_id"] or ""}
                return
        rounds = self._counter_value("global_wake_rounds")
        if rounds >= GLOBAL_WAKE_MAX_ROUNDS:
            report["global_wake"] = {"state": "exhausted", "rounds": rounds}
            # **只留痕一次**：輪數用完之後每趟 tick 都會走到這裡 →
            # 每趟都寫 journal 就變成洗版。用計數器當「已經講過了」的旗標。
            if not self._counter_value("global_wake_exhausted_logged"):
                with store.tx(self.conn):
                    self._counter_set("global_wake_exhausted_logged", 1)
                    store.journal(self.conn, "global_wake.exhausted", "",
                                  detail={"rounds": rounds, "max": GLOBAL_WAKE_MAX_ROUNDS,
                                          "message": "全域喚醒已用完 %d 輪，引擎不再送；"
                                                     "請人檢查席位或模型端" % rounds})
            return
        last = self._counter_value("global_wake_at")
        if last and now - float(last) < GLOBAL_WAKE_REPEAT_SECONDS:
            return
        targets = []
        skipped = []
        for seat in seats:
            if self._global_wake_command_ready(dict(seat)):
                targets.append(seat)
            else:
                skipped.append({"session": seat["session_id"] or "",
                                "role": seat["role"] or "",
                                "reason": "宿主沒有 /%s 指令檔" % opencode_command.COMMAND_NAME})
        if not targets:
            report["global_wake"] = {"state": "no-command", "skipped": skipped}
            return
        anchor_base = "%s:%d" % (GLOBAL_WAKE_COMMAND, rounds)
        with store.tx(self.conn):
            self._counter_set("global_wake_rounds", rounds + 1)
            self._counter_set("global_wake_at", int(now))
            for seat in targets:
                session_id = seat["session_id"] or ""
                anchor = "GW%s" % hashlib.sha1(  # noqa: S324  # 理由：只用來比對內容（指紋／去重），不是安全用途
                    ("%s:%s" % (session_id, anchor_base)).encode("utf-8")).hexdigest()[:12]
                self._enqueue_outbox(self.conn, anchor, "global_wake", session_id,
                                     seat["role"] or "", session_id,
                                     GLOBAL_WAKE_COMMAND)
            store.journal(self.conn, "global_wake.request", "",
                          detail={"command": GLOBAL_WAKE_COMMAND, "round": rounds + 1,
                                  "sessions": [s["session_id"] or "" for s in targets],
                                  "skipped": skipped,
                                  "actionable": actionable, "waiting": waiting})
        report["global_wake"] = {"state": "sent", "round": rounds + 1,
                                 "sessions": [s["session_id"] or "" for s in targets],
                                 "skipped": skipped}

    def _nudge_compact(self, report: Dict[str, Any]) -> None:
        """**session 沒有工作可以做 → 叫它收合上下文（/compact）。**

        使用者裁決（2026-11-25）：離上一次 compact 超過半小時就提醒，
        **不要改已發出的工單**那套之外的另一個「不要一直叫」的紅線：
        剛被派單、剛交完件的 session **不可以**被叫去 compact。

        四道條件都成立才提醒：

        1. **沒有工作可以做**（`_seat_is_idle`：看**單據狀態**，不是看 task 數）。
        2. **閒置落定期**（`COMPACT_IDLE_SECONDS`）：最後一次活動已經有一段時間
           ——剛交完件、剛被派過單的 session 一點都不閒。
        3. **距上一次 compact 超過半小時**（`compact.COMPACT_REPEAT_SECONDS`）：
           上一次 compact 以**宿主紀錄**為準（Claude Code 的
           `isCompactSummary`／OpenCode 的 `compaction` 訊息），
           偵測不到就用引擎自己記的「上次要求」時間。
        4. **它有對話紀錄**：剛開的空 session 沒有東西可收合。

        提醒走既有的 outbox 通道，**用獨立錨點**（與喚醒同一套做法）：
        帶真 task_id 會被回執核對當成「這一棒已交件」→ 假回執。
        """
        now = time.time()
        seats = self.conn.execute(
            "SELECT session_id, role, short_name, agent FROM roles"
            " WHERE status = 'active' AND session_id IS NOT NULL AND session_id <> ''"
        ).fetchall()
        if not seats:
            return
        host_sessions = platform.scan_host_sessions()
        for seat in seats:
            session_id = seat["session_id"] or ""
            role = seat["role"] or ""
            if not self._seat_is_idle(role, session_id):
                continue
            # 條件 2：閒置落定期（剛有動作的 session 不叫）
            last_activity = self._session_last_activity(session_id)
            epoch = compact.to_epoch(last_activity)
            if epoch is not None and now - epoch < COMPACT_IDLE_SECONDS:
                continue
            # 條件 3：距上一次 compact
            info = compact.inspect_session(
                session_id, seat["agent"] or "", host_sessions=host_sessions,
                endpoint=self.endpoint, binary=self.binary)
            recorded = compact.last_recorded(self.conn, session_id)
            last_compact = compact.newest(info.get("last_compact"), recorded)
            if last_compact is not None and now - last_compact < compact.COMPACT_REPEAT_SECONDS:
                continue
            # **條件 3b：自上次收合之後，這個 session 有沒有交過件**
            # （2026-11-27 使用者裁決）。
            #
            # **交過件、而且交件早於上次收合** → 它自上次收合以來
            # **沒有累積任何對話** → 再問一次沒有意義，只是噪音
            # （實測：session 回「Not enough messages to compact」，
            #  而引擎每 30 分鐘又問一次；一天問了六次）。
            #
            # **交過件、而且交件晚於上次收合** → 它又做了一張單，
            # 上下文又長了 → 該收。
            #
            # ⚠️ **從沒交過件的 session 不跳過**：那種 session 可能只是
            # 在跟人閒聊（閒聊也會撐大上下文）→ 照原規則收。
            last_work = self._session_last_submission(session_id)
            if last_compact and last_work:
                work_epoch = compact.to_epoch(last_work)
                compact_epoch = compact.to_epoch(last_compact)
                if (work_epoch is not None and compact_epoch is not None
                        and work_epoch <= compact_epoch):
                    continue
            # 條件 4：有對話紀錄才值得收合
            has_history = info.get("has_history")
            if has_history is None:
                # **查不到就不叫**——寧可少叫，也不要對空 session 亂叫。
                has_history = self._dispatched_before(session_id)
            if not has_history:
                continue

            anchor = "CP%s" % hashlib.sha1(  # noqa: S324  # 理由：只用來比對內容（指紋／去重），不是安全用途
                ("%s:%d" % (session_id, int(now))).encode("utf-8")).hexdigest()[:12]
            mode = compact.mode_of(self.conn)
            command, note = compact.command_for(seat["agent"] or "", mode)
            handle = seat["session_id"] or ""
            if platform.is_host_handle(handle):
                # **宿主終端 → 只送指令本身**。
                # 斜線指令必須是「訊息開頭、單獨一行」才會被宿主當指令執行
                # （官方文件：a command is only recognized at the start of
                # your message）→ 不能帶說明文字。
                text = command
            else:
                # OpenCode 原生通道**沒有逐字輸入**這種事 → 只能請 agent
                # 自己觸發（提示詞寫「觸發 auto compact」）。
                text = compact.prompt_text(mode, role,
                                           minutes=compact.COMPACT_REPEAT_SECONDS // 60,
                                           anchor=anchor)
            with store.tx(self.conn):
                # **引擎要收合 → 引擎就該負責它弄丟的那個秘密**（2026-12-01）。
                #
                # 專屬 UUID **只存在於對話裡**（正本只存雜湊、明文不落地）
                # → 收合（壓縮對話）＝可能把它摘要掉 → 那個 session 之後
                # 每次寫入都被 `G-SESSION-UNVERIFIED` 擋 → **它手上的單永遠交不出去**。
                # **引擎自己造成這個破壞，就不該再要求它交出已經不存在的秘密。**
                #
                # 清掉之後 `check_uuid` 視為「這個 session 沒登記 UUID」
                # → **host 綁定就足以放行**（UUID 本來就只是附加校驗，
                # 主證據是 host 綁定——見 `prompts.check_uuid` 的說明）。
                # 不會開後門：釋放／改綁席位本來就會清掉它（`release_role`／
                # `bind_role`），而「別的 session 冒充」本來就被 task 的
                # `assigned_session` 擋掉（`ROLE-DENIED`）。
                self.conn.execute(
                    "UPDATE roles SET uuid_sha256 = NULL WHERE session_id = ?",
                    (session_id,))
                # **一律排送**：收合的觸發句是給 session 自己用的
                # （「觸發 auto compact」），不依賴這個 agent 有沒有斜線指令。
                self._enqueue_outbox(self.conn, anchor, "compact", session_id, role,
                                     session_id, text)
                compact.record(self.conn, session_id, store.now(), "requested")
                store.journal(self.conn, "compact.request", session_id,
                              session_id=session_id,
                              detail={"role": role, "anchor": anchor, "mode": mode,
                                      "command": command, "note": note,
                                      "trigger": compact.AUTO_COMPACT_REQUEST,
                                      "last_compact": info.get("last_compact") or "",
                                      "last_activity": last_activity})
            report["dispatched"].append({"note": "compact", "session": session_id,
                                         "role": role, "anchor": anchor,
                                         "mode": mode, "command": command,
                                         "trigger": compact.AUTO_COMPACT_REQUEST})

    def _dispatched_before(self, session_id: str) -> bool:
        """引擎跟這個 session 講過話嗎（它的對話不是空的）。"""
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE recipient_session = ?",
            (session_id,)).fetchone()["n"]
        return int(count) > 0

    def _expire_stalled_tasks(self, report: Dict[str, Any]) -> Set[str]:
        """**角色不回應 → 引擎自己收掉那一棒並重派**（最後一個「靜靜卡住」的洞）。

        其他所有重派路徑都假設「角色會看到派工並重交」；但角色可能根本不理
        （人不在、session 卡住、指令壞掉、忘記了）→ task 一直開著、
        沒有人回報、單子原地不動、沒有錯誤訊息。

        **計時基準是「這個角色最近一次交件」，不是某一棒的建立時間**：
        同一個 session 排了三棒時，後面兩棒是「在排隊」不是「失聯」，
        用建立時間算會把它們誤判成逾時、連環收掉。
        而且一次只收**最早的那一棒** → 不會把整排一次砍光。

        已經有提交在途（pending／unverified）的那棒不算失聯——它有回應。

        **回傳「這一趟重派過的工單編號」**（10.8e）：
        卡住偵測要跳過它們——同一張單不准被雙重處置。
        """
        redispatched: Set[str] = set()

        now = time.time()
        roles = self.conn.execute(
            "SELECT DISTINCT assigned_role FROM tasks WHERE status = 'open'"
            " AND assigned_role IS NOT NULL AND assigned_role <> ''").fetchall()
        for row in roles:
            role = row["assigned_role"]
            tasks = self.conn.execute(
                "SELECT * FROM tasks WHERE status = 'open' AND assigned_role = ?"
                " ORDER BY created_at, id", (role,)).fetchall()
            if not tasks:
                continue
            task = tasks[0]
            # **產能諮詢棒不是「一張要做的單」**（2026-12-04 DEC-025）。
            #
            # **為什麼要排除**：這一棒是「敲門問人」，不是「角色要交的活」→
            # 角色**不會**用 `fbflow_report_work` 交件 → 它在這條路徑上
            # 必然看起來像「不回應」→ 會被收掉。
            # 而收掉之後，諮詢紀錄仍是 pending → **引擎再也不會問第二次**
            # （有一張 pending 就停）→ **那個產能問題永遠卡住**。
            #
            # → 讓它自己過期（`_expire_capacity_advisories`），不要用這條路徑收。
            if task["stage"] == workflow.STAGE_CAPACITY:
                continue
            # 等人裁決的單子不動（那不是「忘了回應」）。
            if task["work_id"]:
                work = workflow.load_work(self.conn, task["work_id"])
                if work is None or int(work.get("awaiting_human") or 0):
                    continue
            if task["issue_id"]:
                issue = workflow.load_issue(self.conn, task["issue_id"])
                if issue is None or int(issue.get("awaiting_human") or 0):
                    continue
            # 這一棒自己已經有提交在途 → 它有回應，不算失聯。
            inflight = self.conn.execute(
                store.SQL_SUBMISSION_COUNT_OPEN_BY_TASK, (task["id"], SUB_PENDING, SUB_UNVERIFIED)).fetchone()["n"]
            if inflight:
                continue
            # 這個角色最近一次交件；從沒交過就用最早那一棒的建立時間當起點。
            last = self.conn.execute(
                store.SQL_SUBMISSION_LAST_BY_ROLE,
                (role,)).fetchone()["t"]
            # **起點取「角色最後一次交件」與「這一棒建立時間」的較晚者。**
            # 只看角色最後一次交件會誤殺**剛派出來**的一棒：
            # 角色上一棒交完後閒置很久 → 新派的那一棒派出 1 分鐘就被當「失聯」收掉
            # （實測 2026-11-24：PLANNER 閒置 162 分鐘 → 剛派出的專案結案檢視單
            #   1 分鐘後被收掉，結案判定卡死）。
            # 排隊中的後面幾棒也一樣：它們的建立時間比較晚，不該被連環收掉。
            baseline = last or task["created_at"]
            if (task["created_at"] or "") > baseline:
                baseline = task["created_at"]
            # **宿主側判型**（使用者裁決 2026-11-25）：
            # 只有「回合已結束、什麼都沒在動」才收掉重派。
            # 在等模型／在跑工具／剛被壓縮 → **還活著**，不收。
            activity = self._host_activity(task["assigned_session"] or "")
            state = str(activity.get("state") or hostact.STATE_UNKNOWN)
            if hostact.is_alive(state):
                at = activity.get("at")
                if at and now - float(at) > MODEL_STALL_SECONDS:
                    with store.tx(self.conn):
                        store.journal(self.conn, "health.model_stalled", task["id"],
                                      session_id=task["assigned_session"],
                                      detail={"role": role, "state": state,
                                              "idle_minutes": int((now - float(at)) // 60)})
                continue
            since = self._activity_baseline(baseline, activity)
            if not since:
                continue
            idle = now - since
            # **查不到宿主紀錄** → 門檻加倍（保守：寧可晚點收，也不要誤殺）。
            limit = ROLE_STALL_SECONDS
            if state == hostact.STATE_UNKNOWN:
                limit = ROLE_STALL_SECONDS * UNKNOWN_ACTIVITY_MULTIPLIER
            if idle < limit:
                continue
            minutes = int(idle // 60)
            kind, target_id = target_kind_of(task)
            streak = 0
            if kind in ("work", "issue"):
                streak = self._bump_stall_streak(kind, target_id)
            with store.tx(self.conn):
                store.cancel_task(self.conn, task["id"])
                store.journal(self.conn, "task.stalled", task["id"],
                              session_id=task["assigned_session"],
                              detail={"role": role, "idle_minutes": minutes,
                                      "stall_streak": streak})
            if streak >= STALLED_REDISPATCH_LIMIT:
                # **安全閥（2026-12-14 DEC-032）**：這張單連續被逾時收掉 N 次 →
                # 引擎**不再自動重派**，標待人裁決（走人工出口）。
                #
                # 為什麼一定要有：歸屬鎖會把重派**送回原席位**，
                # 壞掉的 session（context locked）就會一直吃到自己派給自己的單，
                # 單子原地打轉、既不前進也沒有人知道 → 必須有人喊停。
                self._mark_awaiting_stalled(kind, target_id, task, streak, report)
                continue
            note = ("【逾時】這一棒派了 %d 分鐘都沒交件（角色 %s 沒有動靜），"
                    "引擎把它收掉、重新派一棒。請用上面的 task_id 重新交件，"
                    "先 fbflow_read 重讀工單再照「現在這一棒」的欄位交。"
                    % (minutes, role))
            new_task = ""
            if task["work_id"]:
                work = workflow.load_work(self.conn, task["work_id"])
                if work is not None:
                    new_task = self._create_task_for_state(
                        work["id"], work["state"], self.conn, bump=False, note=note) or ""
                    if new_task:
                        # **重派過的單 → 卡住偵測這一趟跳過它**（10.8e：
                        # 同一張單不准被掉線偵測與卡住偵測雙重處置）。
                        redispatched.add(work["id"])
                    if not new_task:
                        # **席位忙 → 延後派**：逾時說明先存進正本，
                        # 補派那一棒要帶上（不然會只剩一句沒頭沒尾的提示詞）。
                        self._stash_pending_note("work", work["id"], note)
            elif task["issue_id"]:
                issue = workflow.load_issue(self.conn, task["issue_id"])
                if issue is not None:
                    new_task = self._create_task_for_issue_state(
                        issue["id"], issue["state"], note=note) or ""
                    if not new_task:
                        self._stash_pending_note("issue", issue["id"], note)
            report["dispatched"].append({"task": new_task or task["id"],
                                         "note": "stalled-%dm" % minutes})
        return redispatched

    def _detect_stuck_works(self, report: Dict[str, Any],
                             skip_work_ids: Optional[Set[str]] = None) -> None:
        """**卡住偵測**（2027-01-01 完整規劃 10.8c）。

        **卡住＝太久沒有副作用**（狀態變更／交件被收下／證據登記／檔案指紋變化），
        **不看執行者說了什麼**。超過門檻沒有任何副作用 → 標卡住、進待人類清單，
        **由人決定換執行者或繼續**。引擎**不自動換人、不自動重派**。

        偵測範圍寫死：只看**未結案、未被取代、未標待人類處理**
        （`awaiting_human=0`）、且**有開著的派工**的工單。
        待派工（backlog）不偵測；已標待人類的不重複標；沒有開著派工的不標
        （那是派工問題，不要混進卡住）。

        門檻寫死：施工棒 **4 小時**、其他棒 **2 小時**；
        **嚴格大於**門檻才標，恰好等於不標。
        """
        skip = skip_work_ids or set()
        rows = self.conn.execute(
            "SELECT w.id, w.state, w.last_side_effect_at, w.created_at, w.stuck_flag,"
            " (SELECT COUNT(*) FROM tasks t WHERE t.work_id = w.id AND t.status = 'open')"
            "  AS open_tasks"
            " FROM works w WHERE w.state <> ? AND COALESCE(w.superseded_by, '') = ''"
            "  AND COALESCE(w.awaiting_human, 0) = 0", (workflow.CLOSED,)).fetchall()
        for row in rows:
            work_id = row["id"] or ""
            if work_id in skip:
                continue
            # **沒有開著派工 → 不標**（那是派工問題）。
            if not int(row["open_tasks"] or 0):
                continue
            # **已標卡住 → 不重複記、不重複進清單**。
            if int(row["stuck_flag"] or 0) == 1:
                continue
            baseline = row["last_side_effect_at"] or row["created_at"]
            if not baseline:
                continue
            threshold = workflow.stuck_threshold_hours(row["state"] or "")
            age = _idle_hours(baseline)
            if age < 0 or age <= threshold:
                continue
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE works SET stuck_flag = 1, updated_at = ? WHERE id = ?",
                    (store.now(), work_id))
                store.journal(self.conn, workflow.JOURNAL_STUCK_NO_SIDE_EFFECT,
                              work_id,
                              detail={"work_id": work_id,
                                      "state": row["state"] or "",
                                      "last_side_effect_at": baseline,
                                      "no_side_effect_hours": round(age, 2),
                                      "threshold_hours": threshold})
            report.setdefault("stuck", []).append(work_id)

    def _enforce_source_prerequisites(self, report: Dict[str, Any]) -> None:
        """「該關該填的沒填，就不離開那關」的執行點。

        工單已經走到 verify／adjudicate／重工系列，卻發現方案來源
        （`solutions`）或答案卷（`checks`）從來沒建過——重工路
        `rework_build → verify` 會把 design 與 acceptance_design 整關跳過，
        到了驗收棒才發現題目不存在。這時**退回最早缺欄的那個關卡**、
        收掉該單已開的 task，下一棒自動派給該關角色補欄：

        - `solutions` 缺 → 退回 design（沒有案子，
          acceptance_design 的「選哪一案、為什麼」也填不出來）。
        - 只有 `checks` 缺 → 退回 acceptance_design。

        這是**補件不是重工**：`rework_count` 不動、不計入重工上限。
        退回時一併清空缺的那兩張來源表（正常情況它們本來就是空的，
        清空是防「半套資料」：有 solutions 沒 checks 之類的殘局）。
        """
        rows = self.conn.execute(
            "SELECT id, state FROM works WHERE state IN (?,?,?,?)"
            " AND awaiting_human = 0 AND COALESCE(superseded_by, '') = ''",
            (workflow.VERIFY, workflow.ADJUDICATE,
             workflow.REWORK_DESIGN, workflow.REWORK_BUILD)).fetchall()
        for row in rows:
            work_id, state = row["id"], row["state"]
            solutions = self.conn.execute(
                "SELECT COUNT(*) AS n FROM solutions WHERE work_id = ?",
                (work_id,)).fetchone()["n"]
            checks = self.conn.execute(
                "SELECT COUNT(*) AS n FROM checks WHERE work_id = ?",
                (work_id,)).fetchone()["n"]
            if solutions and checks:
                continue
            target = workflow.DESIGN if not solutions else workflow.ACCEPTANCE_DESIGN
            with store.tx(self.conn):
                cancelled = store.cancel_tasks_of_work(self.conn, work_id)
                if not solutions:
                    self.conn.execute(
                        store.SQL_DELETE_SOLUTIONS_BY_WORK, (work_id,))
                self.conn.execute(store.SQL_DELETE_CHECKS_BY_WORK, (work_id,))
                self.conn.execute(
                    "UPDATE works SET state = ?, version = version + 1, updated_at = ?"
                    " WHERE id = ?", (target, store.now(), work_id))
                store.journal(self.conn, "work.gate", work_id,
                              detail={"from": state, "to": target,
                                      "solutions": solutions, "checks": checks,
                                      "cancelled_tasks": cancelled,
                                      "reason": workflow.GAP_ACCEPTANCE_NOT_DESIGNED})
            report["errors"].append(
                "工單 %s 在 %s 關發現來源欄位沒填過（solutions=%d checks=%d）"
                "——退回 %s 補欄，收掉 %d 個已開 task"
                % (work_id, state, solutions, checks, target, cancelled))

    # ------------------------------------------------------------ 專案結案檢視

    def _maybe_review_project(self, report: Dict[str, Any]) -> None:
        """**所有單據都標示結案了 → 通知 PLANNER 做專案層級結案判定**。

        **與里程碑無關**（使用者澄清 2026-11-24）：
        - 里程碑＝防止長施工流程偏移方向的**分段**機制；
        - 專案結案＝**專案層級**「任務目標到底有沒有達成」的判定。

        所以這條路**不看 `milestones` 表**——專案可能一個里程碑都沒有
        （實測：活躍專案的 `milestones` 表是空的，四張單卻全部 closed）。
        舊路徑只認里程碑 → 結案永遠不觸發。

        觸發條件（全部成立才派）：
        - 至少有一張工單；
        - **所有工單都 `closed`**；
        - 沒有任何開著的 task（還有活在跑的棒 → 還沒到結案的時候）；
        - 沒有待人處理的單（等人裁決時不搶話）；
        - 專案本身還沒結案（`closed_at` 未設定）；
        - 這一棒已經有 review 在跑，或上一輪已經結案／停等人。

        **不重複派**：一輪檢視一個 task（`stage='project_review'`）。
        """
        row = self.conn.execute(
            store.SQL_PROJECT_REVIEW_BY_ID, (project.review_id(self.conn),)).fetchone()
        if row is not None and row["state"] == workflow.PR_AWAITING:
            # **停在「等人裁決」，但之後局面又變了 → 重開一輪**（2026-12-17 修 live 停擺）。
            #
            # live 實測：PRJ-CWBMGC 在 2026-12-15 19:44 停在 `awaiting_human`
            # （問人三件事）→ 使用者裁決後開了 W-039 → W-039 已結案。
            # 但 review 的 state 一直停在 `awaiting_human` → 這裡直接 return
            # → **專案永遠結不了案**，而畫面上看不出任何異狀。
            #
            # 判準：**有人裁決過、之後又有工單往前推進** → 舊的裁決問題已經被
            # 新局面取代 → 交給下一輪審視重問（PLANNER 需要時會再喊等人）。
            # 沒有任何工單推進 → 那就是真的在等人 → 不動（不搶話）。
            moved = self.conn.execute(
                "SELECT COUNT(*) AS n FROM works WHERE updated_at > ?",
                (row["updated_at"] or "",)).fetchone()["n"]
            if not moved:
                return                  # 真的在等人裁決 → 不搶話
            with store.tx(self.conn):
                self.conn.execute(
                    store.SQL_PROJECT_REVIEW_SET_STATE,
                    (workflow.PR_REOPENED, store.now(), project.review_id(self.conn)))
                store.journal(self.conn, "project_review.reopen", project.review_id(self.conn),
                              actor="engine",
                              detail={"reason": "停在等人裁決，但之後有 %d 張單往前推進"
                                             " → 原問題已被新局面取代，重開一輪" % moved})
                row = self.conn.execute(
                    store.SQL_PROJECT_REVIEW_BY_ID,
                    (project.review_id(self.conn),)).fetchone()
        if row is not None and row["state"] in (workflow.PR_CLOSED, workflow.PR_AWAITING):
            return                      # 已結案／停等人 → 不再派
        # **state=reviewing 但沒有開著的檢視單 → 重新派一輪**：
        # 那一棒可能被逾時收掉（`_expire_stalled_tasks`）——沒有重派，
        # 這一輪的結案判定就永遠卡住（實測 2026-11-24）。
        # 重複派用下面「有沒有開著的檢視單」擋。
        if store.get_setting(self.conn, "closed_at", ""):
            return                      # 專案已經結案（人確認或引擎標的）
        total = self.conn.execute("SELECT COUNT(*) AS n FROM works").fetchone()["n"]
        if not total:
            return
        # **已被取代的單不算未結案**（2026-12-17）：取代不改狀態 →
        # 一張被取代的單會永遠停在舊狀態 → 專案永遠結不了案。
        pending = self.conn.execute(
            store.SQL_WORK_COUNT_LIVE,
            (workflow.CLOSED,)).fetchone()["n"]
        if pending:
            return
        if self.conn.execute(
                store.SQL_WORK_COUNT_AWAITING).fetchone()["n"]:
            return
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN).fetchone()["n"]:
            return
        # **段末對照還沒做完 → 不做專案層級判定**：
        # 里程碑是「防止長流程偏移方向」的分段機制，專案結案是「目標有沒有達成」。
        # 段都還沒對完就宣布專案達成，順序是反的。
        if self.conn.execute(
                store.SQL_MILESTONE_COUNT_BY_STATE,
                (workflow.MS_REVIEWING,)).fetchone()["n"]:
            return
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_PROJECT_REVIEW,)).fetchone()["n"]:
            return
        # **PLANNER 正在忙就不派**（2026-11-27 使用者裁決）：
        # 結案審不該插進 PLANNER 正在做的別的一棒的中間。
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return
        with store.tx(self.conn):
            if row is None:
                self.conn.execute(
                    "INSERT INTO project_reviews(id, state, version, review_count,"
                    " reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (project.review_id(self.conn), workflow.PR_REVIEWING, 1, 1, "",
                     store.now(), store.now()))
                version = 1
            else:
                version = int(row["version"]) + 1
                self.conn.execute(
                    "UPDATE project_reviews SET state = ?, version = ?,"
                    " review_count = review_count + 1, updated_at = ? WHERE id = ?",
                    (workflow.PR_REVIEWING, version, store.now(), project.review_id(self.conn)))
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " stage, assigned_session, assigned_role, status, created_at, updated_at)"
                " VALUES (?,NULL,NULL,NULL,?,?,?,?, 'open', ?, ?)",
                (task_id, project.review_id(self.conn), workflow.STAGE_PROJECT_REVIEW,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            text = self._project_review_prompt(version, task_id)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", project.review_id(self.conn), text)
            store.journal(self.conn, "project_review.dispatch", project.review_id(self.conn),
                          session_id=assigned["session_id"],
                          detail={"task_id": task_id, "version": version})
        report["project_reviews"].append({"review": project.review_id(self.conn), "task": task_id})

    def _project_review_summary(self) -> Dict[str, Any]:
        """派工提示詞要給 PLANNER 的三份東西：**任務目標、產出、退件紀錄**。

        結案判定＝「把產出跟任務目標比一比」；復盤＝「從退件紀錄看引擎哪裡該改」。
        沒有目標就無從比、沒有產出就無從對、沒有退件紀錄就無從復盤。

        ⚠️ **退件紀錄只看「這一輪」的**（2026-11-28 使用者裁決：
        「每一次復盤的範圍也僅限這一次專案開啟跟結束間的產生的紀錄」）。
        以前是 `ORDER BY id DESC LIMIT 30`（**歷史上全部**退件）→
        PLANNER 每一輪都在重講上一輪的故事，還漏掉這一輪真正該反思的退件
        （實測 2026-11-27：它重提了 11-25 的三件事，本輪的 4 筆退件一筆沒提）。
        """
        requirements = self.conn.execute(
            store.SQL_REQUIREMENT_CONFIRMED).fetchall()
        works = self.conn.execute(
            "SELECT id, title, state, verdict, requirement_id, project_code FROM works"
            " ORDER BY id").fetchall()
        outputs = []
        for row in works:
            checks = self.conn.execute(
                "SELECT c.id AS check_id, c.required AS required, r.status AS status"
                " FROM checks c LEFT JOIN results r"
                "   ON r.work_id = c.work_id AND r.check_id = c.id"
                " WHERE c.work_id = ? ORDER BY c.id", (row["id"],)).fetchall()
            outputs.append({
                "id": row["id"], "title": row["title"] or "",
                "state": row["state"] or "", "verdict": row["verdict"] or "",
                "requirement_id": row["requirement_id"] or "",
                # **這張工單是哪一輪開的**（2026-11-28）——分輪查得到。
                "project_code": row["project_code"] or "",
                "checks": [{"id": c["check_id"], "required": int(c["required"] or 0),
                            "status": c["status"] or workflow.NOT_RUN}
                           for c in checks],
            })
        # **這一輪的起點**＝當前專案代碼建立的時間。
        code = project.current_code(self.conn)
        row = project.code_row(self.conn, code)
        since = (row["created_at"] if row is not None else "") or ""
        if since:
            rejections = self.conn.execute(
                "SELECT target_kind, target_id, submission_id, stage, role, short_name,"
                " gaps, fields, reason, created_at FROM rejection_log"
                " WHERE created_at >= ? ORDER BY id DESC LIMIT ?",
                (since, MAX_REJECTION_SUMMARY)).fetchall()
        else:
            rejections = self.conn.execute(
                "SELECT target_kind, target_id, submission_id, stage, role, short_name,"
                " gaps, fields, reason, created_at FROM rejection_log"
                " ORDER BY id DESC LIMIT ?",
                (MAX_REJECTION_SUMMARY,)).fetchall()
        return {
            "project_code": code,
            "requirements": [dict(r) for r in requirements],
            "outputs": outputs,
            "rejections": [dict(r) for r in rejections],
        }

    def _project_review_prompt(self, version: int, task_id: str) -> str:
        """組專案結案檢視的派工提示詞（**同一棒做兩件事**）。

        使用者裁決（2026-11-24）：結案判定與引擎復盤**同一棒做完**——
        一次派工、一個回報，順便把「引擎該怎麼改」提出來。

        **必須帶 `task_id`**——回執核對靠它對上這次任務（規格第 7 節）。
        """
        summary = self._project_review_summary()
        lines = [
            "【FBF ENGINE 專案結案檢視派工】",
            "task_id: %s" % task_id,
            "review_id: %s" % project.review_id(self.conn),
            "expected_version: %d" % int(version),
            "",
            "**所有單據都已標示結案。**這一棒做兩件事：",
            "1. **結案判定**：把「產出」跟「任務目標」比一比——目標有沒有達成。",
            "2. **引擎復盤**：從下面的退件紀錄看，引擎哪裡該改（提出建議）。",
            "",
            "## 任務目標（已確認需求）",
        ]
        for item in summary["requirements"]:
            lines.append("- %s：%s" % (item["id"], item["text"]))
            lines.append("  成功判準：%s" % item["success_criterion"])
        if not summary["requirements"]:
            lines.append("（沒有已確認需求）")
        lines += ["", "## 產出（各單的驗收結果）"]
        for item in summary["outputs"]:
            passed = sum(1 for c in item["checks"]
                         if c["required"] and c["status"] == workflow.PASS)
            required = sum(1 for c in item["checks"] if c["required"])
            lines.append("- %s：%s（總判 %s；required check %d/%d PASS）"
                         % (item["id"], item["title"] or "（無標題）",
                            item["verdict"] or "-", passed, required))
        if not summary["outputs"]:
            lines.append("（沒有產出）")
        lines += ["", "## 退件紀錄（復盤依據：引擎哪裡該改）"]
        # **逐欄結構化 + 編號**：實測 2026-11-25，PLANNER 寫改善建議時
        # 把 `design` 階段的退件記成 `acceptance_design`（階段記錯，
        # 建議的方向就整個偏掉）。所以：
        # 1) 階段名寫全（英文代碼 ＋ 中文標題），一眼對得上；
        # 2) 給編號，請它在 reason 裡引用「退件 #N」；
        # 3) 明講「**照抄階段，不要憑印象改寫**」。
        for index, item in enumerate(summary["rejections"], start=1):
            stage_code = str(item.get("stage") or "")
            stage_title = ""
            if stage_code:
                stage_title = ((workflow.WORK_STATES.get(stage_code) or {}).get("title")
                               or (workflow.ISSUE_STATES.get(stage_code) or {}).get("title")
                               or "")
            stage_text = stage_code
            if stage_title:
                stage_text = "%s（%s）" % (stage_code, stage_title)
            lines.append(
                "- 退件 #%d｜階段：**%s**｜工單：%s｜缺口代碼：%s｜缺哪個欄位：%s"
                "｜交件：%s｜退件者：%s"
                % (index, stage_text or "（未標）",
                   item.get("target_id") or "-",
                   item.get("gaps") or "-",
                   item.get("fields") or "-",
                   item.get("submission_id") or "-",
                   item.get("short_name") or item.get("role") or "-"))
            lines.append("  原因：%s" % (item.get("reason") or "-"))
        if not summary["rejections"]:
            lines.append("（沒有退件紀錄——沒有可復盤的東西）")
        # **10.6c／10.6d／10.6e：結案判定棒的紀錄段落**
        # （對帳清單逐項帶入＋本輪紀錄全文＋跨模型審查要求＋只追加提醒）。
        lines += ["", prompts.render_execution_log_prompt(
            build_log_reconciliation(self.conn, summary["project_code"]),
            workflow.execution_log_rows(self.conn, summary["project_code"]))]
        lines += [
            "",
            "**引用退件時請寫「退件 #N」，並照抄它的階段**——"
            "不要憑印象改寫階段名（實測：把 design 階段記成 acceptance_design，"
            "整條建議就偏了）。",
            "",
            "## 你要回的東西",
            "",
            "**動作只可選一個**：",
            "  complete     —— 目標達成 → 標專案結案",
            "  add_work     —— 未達成 → 針對未完成的部分開新工單（附 new_works）",
            "  await_human  —— 停下來等人裁決",
            "",
            "**同一個回報也要交引擎改善建議**（improvements）：",
            "  每筆 = {\"target\": 針對哪裡（欄位／單據／引擎哪一段）, "
            "\"suggestion\": 引擎該怎麼改, \"reason\": 依據哪幾筆退件紀錄}",
            "  沒有要改的就交空陣列 []。",
            "",
            "交件方式：用 MCP 工具回報（不是 CLI）。",
            "  fbflow_report_project_review(task_id, expected_version, action, reason,"
            " new_works, improvements, log_reconciliation)",
            "  task_id 用上面那個；expected_version 也用上面那個。",
            "",
            "讀取：",
            "  fbflow_read(target_kind=work, target_id=<單號>)",
            "  fbflow_status()",
        ]
        return "\n".join(lines)

    # ------------------------------------------------- 只追加決策紀錄（10.6）

    def _log_reconciliation_items(self) -> List[Dict[str, Any]]:
        """**這一輪的對帳清單**（派提示詞與驗交件共用同一份）。"""
        return build_log_reconciliation(self.conn, project.current_code(self.conn))

    def _project_output_paths(self) -> List[str]:
        """**這個專案所有工單的產物路徑**（專案層級決定的證據指標候選）。"""
        paths: List[str] = []
        for row in self.conn.execute(
                "SELECT id FROM works ORDER BY id").fetchall():
            paths.extend(workflow.log_candidate_paths(self.conn, str(row["id"])))
        return paths

    def _check_log_reconciliation(self, reconciliation: Any) -> Dict[str, Any]:
        """**驗證結案對帳欄位**（規格 10.6c）。

        回傳 `{"ok": bool, "code": ..., "message": ..., "details": ...}`；
        `ok` 為真時，`backfills` 是**要補記的列**（驗過了，還沒落表）。
        """
        items = self._log_reconciliation_items()
        expected = [str(item["key"]) for item in items]
        if not isinstance(reconciliation, list):
            return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                    "message": ("log_reconciliation 必須是陣列，逐項對應清單的每一個 key"
                                "（%s）" % ("、".join(expected) or "（本輪沒有項目）")),
                    "details": {"expected": expected}}
        given: Dict[str, Dict[str, Any]] = {}
        for entry in reconciliation:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("key") or "")
            if key:
                given[key] = entry
        missing = [key for key in expected if key not in given]
        if missing:
            return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                    "message": ("log_reconciliation 漏了 %s——清單上每一個 key 都要對應一筆"
                                "（logged／backfilled／not_a_decision）" % "、".join(missing)),
                    "details": {"missing": missing, "expected": expected}}
        marker = workflow.current_execution_marker(self.conn)
        code = project.current_code(self.conn)
        backfills: List[Dict[str, Any]] = []
        for item in items:
            key = str(item["key"])
            entry = given[key]
            status = str(entry.get("status") or "")
            if status not in workflow.LOG_RECONCILIATION_STATUSES:
                return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "message": ("%s 的 status 不合法（%s）——只能三選一："
                                    "logged／backfilled／not_a_decision"
                                    % (key, status or "（空）")),
                        "details": {"key": key, "status": status}}
            if status == "logged":
                log_id = entry.get("log_id")
                try:
                    log_id_int = int(log_id)
                except (TypeError, ValueError):
                    log_id_int = 0
                row = self.conn.execute(
                    "SELECT id, run_marker FROM execution_log WHERE id = ?",
                    (log_id_int,)).fetchone()
                if row is None:
                    return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                            "message": ("%s 的 status 是 logged，但 log_id=%s 沒有那一列"
                                        % (key, log_id)),
                            "details": {"key": key, "log_id": log_id}}
                if str(row["run_marker"] or "") != marker \
                        and not str(row["run_marker"] or "").startswith(code + "@"):
                    return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                            "message": ("%s 的 log_id=%s 屬於別的輪次，不是本輪的紀錄"
                                        % (key, log_id_int)),
                            "details": {"key": key, "log_id": log_id_int}}
                superseded = self.conn.execute(
                    "SELECT id FROM execution_log WHERE supersedes_id = ? LIMIT 1",
                    (log_id_int,)).fetchone()
                if superseded is not None:
                    return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                            "message": ("%s 的 log_id=%s 已被取代——只能指向未被取代的列"
                                        % (key, log_id_int)),
                            "details": {"key": key, "log_id": log_id_int}}
                continue
            if status == "not_a_decision":
                if not str(entry.get("reason") or "").strip():
                    return {"ok": False,
                            "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                            "message": ("%s 的 status 是 not_a_decision，但沒寫 reason"
                                        "（要說明為什麼這一項不是岔路決定）" % key),
                            "details": {"key": key}}
                continue
            # status == "backfilled"
            backfill = entry.get("backfill")
            if not isinstance(backfill, dict):
                return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "message": ("%s 的 status 是 backfilled，但沒有 backfill 物件"
                                    "（{stage, work_id, decision, reason, evidence_ref}）"
                                    % key),
                        "details": {"key": key}}
            decision = str(backfill.get("decision") or "").strip()
            reason = str(backfill.get("reason") or "").strip()
            evidence_ref = str(backfill.get("evidence_ref") or "").strip()
            if not decision:
                return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "message": ("%s 的 backfill 缺 decision（補記也要寫明決定了什麼）"
                                    % key),
                        "details": {"key": key}}
            if not evidence_ref:
                # **補記也是一列決定**——證據照常驗，**不准因為是補記就放寬**。
                return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "message": ("%s 的 backfill 缺 evidence_ref——"
                                    "證據指標照 10.6b 驗，不准因為是補記就放寬" % key),
                        "details": {"key": key}}
            if workflow.LOG_RECONCILIATION_REASON_MARK not in reason:
                return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "message": ("%s 的 backfill.reason 必須註明「%s」並附上原決定時間"
                                    % (key, workflow.LOG_RECONCILIATION_REASON_MARK)),
                        "details": {"key": key}}
            if not re.search(r"\d{4}-\d{2}-\d{2}", reason):
                return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "message": ("%s 的 backfill.reason 沒寫原決定時間"
                                    "（要寫那個決定的日期時間）" % key),
                        "details": {"key": key}}
            payload = {
                "stage": workflow.LOG_STAGE_RECONCILIATION,
                "decision": decision, "reason": reason,
                "evidence_ref": evidence_ref,
                "work_id": str(backfill.get("work_id") or "").strip() or None,
                "outcome": workflow.LOG_RECONCILIATION_OUTCOME,
                "run_marker": marker,
            }
            problems = workflow.execution_log_gaps(
                self.conn, workflow.execution_log_project_root(self.conn), payload)
            if problems:
                return {"ok": False, "code": workflow.GAP_LOG_RECONCILIATION_INCOMPLETE,
                        "message": ("%s 的 backfill 證據解不開（%s）——補記不准放寬"
                                    % (key, "、".join(problems))),
                        "details": {"key": key, "gaps": problems}}
            backfills.append(payload)
        return {"ok": True, "backfills": backfills}

    def _check_log_review(self) -> Dict[str, Any]:
        """**本輪最新的審查列必須是 pass**（規格 10.6d）。

        沒有審查列、或最新一列是 `attention` → 整批退回。
        """
        rows = [row for row in workflow.execution_log_rows(
            self.conn, project.current_code(self.conn))
            if str(row.get("stage") or "") == workflow.LOG_STAGE_REVIEW]
        if not rows:
            return {"ok": False, "code": workflow.GAP_LOG_REVIEW_MISSING,
                    "message": ("本輪還沒有跨模型審查列——結案前要先找**另一個模型**審本輪紀錄，"
                                "用 fbflow_execution_log_review 寫一列"
                                "（decision='跨模型審查：<模型名>'、"
                                "reason 寫需注意段落或恰好「無需注意」、"
                                "outcome 只能是 pass／attention）。")}
        latest = rows[-1]
        if str(latest.get("outcome") or "") != workflow.LOG_REVIEW_PASS:
            return {"ok": False, "code": workflow.GAP_LOG_REVIEW_MISSING,
                    "message": ("本輪最新一列審查（#%s）的 outcome 是 %s，不是 pass——"
                                "先處理審查指出的段落，再補一列新的 pass 審查列"
                                "（不要改舊的審查列）。"
                                % (latest.get("id"), latest.get("outcome") or "空")),
                    "details": {"log_id": latest.get("id")}}
        return {"ok": True}

    def apply_project_review(self, task_id: str, expected_version: int,
                             session_id: str, action: str, reason: str = "",
                             new_works: Optional[List[Dict[str, Any]]] = None,
                             improvements: Optional[List[Dict[str, Any]]] = None,
                             log_reconciliation: Optional[List[Dict[str, Any]]] = None
                             ) -> Dict[str, Any]:
        """套用專案結案檢視結果（**PLANNER 判定 + 引擎復盤同一棒**）。

        **四道核對**（跟里程碑檢視同一套）：
        1. 這張單的 `stage` 必須是 `project_review`；
        2. 這張單必須還開著（不得重送已用掉的檢視）；
        3. 必須是這張單的受派者；
        4. `expected_version` 必須等於正本版本。

        **動作**：
        - `complete`：引擎**自動跑雙向追溯**（第 8 節）→ 通過才標專案結案；
          沒通過就不結案（回錯並附缺什麼，讓 PLANNER 改用 `add_work` 補）。
        - `add_work`：針對未完成的部分開新工單 → 這一輪結束，
          新工單完成後**會再觸發一次檢視**（下一輪的結案判定）。
        - `await_human`：停等人裁決。

        **改善建議**（復盤產出）→ 存進 `engine_improvements` 表。

        **10.6c／10.6d 的結案要求**：動作是 `complete` 時，交件要帶
        `log_reconciliation`（逐項對帳）＋本輪要有**未被取代的跨模型審查列**
        且最新一列是 `pass`。兩項都過才套用結案判定——**不准先結案再補對帳**。
        動作不是 `complete`（補工單、等人裁決）**不要求**審查列，不擋其他出路。
        """
        if action not in workflow.PR_REVIEW_ACTIONS:
            return {"ok": False, "code": "action.invalid",
                    "message": "專案結案動作只可選：%s" % ", ".join(workflow.PR_REVIEW_ACTIONS)}
        with store.tx(self.conn):
            row = self.conn.execute(
                store.SQL_PROJECT_REVIEW_BY_ID,
                (project.review_id(self.conn),)).fetchone()
            if row is None:
                return {"ok": False, "code": "project_review.missing",
                        "message": "找不到專案結案檢視"}
            task = store.fetch_task(self.conn, task_id)
            if task is None:
                return {"ok": False, "code": "task.missing", "message": "找不到這張檢視單"}
            if task["stage"] != workflow.STAGE_PROJECT_REVIEW:
                return {"ok": False, "code": "task.stage_mismatch",
                        "message": "這張單不是專案結案檢視單（stage=%s）" % task["stage"]}
            if task["status"] != "open":
                return {"ok": False, "code": "TASK-STALE",
                        "message": "這張檢視單已經用掉了（status=%s），不得重送" % task["status"]}
            if task["assigned_session"] != session_id:
                return {"ok": False, "code": "ROLE-DENIED", "message": "不是這張檢視單的受派者"}
            if (task["assigned_role"] or "") != "PLANNER":
                return {"ok": False, "code": "ROLE-DENIED",
                        "message": "專案結案檢視只由 PLANNER 做"}
            if row["state"] != workflow.PR_REVIEWING:
                return {"ok": False, "code": "project_review.not_reviewing",
                        "message": "專案結案檢視現在是 %s，不在檢視中" % row["state"]}
            if int(row["version"]) != int(expected_version):
                return {"ok": False, "code": "TASK-STALE",
                        "message": "版本不符（正本是 %d，你送的是 %d）"
                                   % (int(row["version"]), int(expected_version)),
                        "current_version": int(row["version"])}

            # **10.6c／10.6d 的結案要求**（驗不過就不套用結案判定）。
            # 動作不是 `complete` → 不要求審查列，不擋其他出路。
            pending_backfills: List[Dict[str, Any]] = []
            if action == workflow.PR_COMPLETE:
                check = self._check_log_reconciliation(log_reconciliation)
                if not check["ok"]:
                    return {"ok": False, "code": check["code"],
                            "message": check["message"],
                            "details": check.get("details") or {}}
                review = self._check_log_review()
                if not review["ok"]:
                    return {"ok": False, "code": review["code"],
                            "message": review["message"],
                            "details": review.get("details") or {}}
                pending_backfills = list(check.get("backfills") or [])

            # **復盤產出**：引擎改善建議（存新表，網頁顯示、CLI 可讀）。
            saved_improvements = []
            for item in improvements or []:
                if not isinstance(item, dict):
                    continue
                suggestion = str(item.get("suggestion") or "").strip()
                if not suggestion:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO engine_improvements(review_id, target, suggestion, reason,"
                    " status, created_at) VALUES (?,?,?,?,?,?)",
                    (project.review_id(self.conn), str(item.get("target") or ""), suggestion,
                     str(item.get("reason") or ""),
                     str(item.get("status") or "open"), store.now()))
                saved_improvements.append(int(cur.lastrowid))

            created_works: List[str] = []
            new_state = workflow.PR_REVIEWING
            if action == workflow.PR_COMPLETE:
                trace = self._traceability_check()
                if not trace["ok"]:
                    # **追溯不通過就不許標結案**——標了就是假的完成。
                    # 回錯誤並附缺什麼，PLANNER 應改用 `add_work` 補工單。
                    return {"ok": False, "code": "traceability.incomplete",
                            "message": "雙向追溯未通過，不能標專案結案；"
                                       "請針對缺的部分用 add_work 補工單。",
                            "details": trace["details"]}
                store.set_setting(self.conn, "closed_at", store.now())
                store.set_setting(self.conn, "closed_by", "PLANNER:%s" % session_id)
                # **把這個專案代碼封存**（2026-11-28）：它是「開新工單 →
                # 視為新專案」的判準，必須**耐得住**（不能被任何重開動作清掉）。
                project.close_code(self.conn, project.review_id(self.conn))
                new_state = workflow.PR_CLOSED
            elif action == workflow.PR_ADD_WORK:
                for item in new_works or []:
                    if not isinstance(item, dict):
                        continue
                    try:
                        # **驗證層級必須透傳**（2026-12-17 修，live 兩輪都卡在這裡）。
                        #
                        # 病根：`create_work` 的守衛 `_guard_validation_layers()`
                        # 會擋掉「沒宣告驗證層級」的呼叫（需求宣告要驗哪幾層，
                        # 切單時不能自己決定）→ 但這條路**沒把層級帶進來**
                        # → 每一次 `add_work` 都拋 ValueError
                        # → 專案審查的「補工單」動作在這個專案**結構性失敗**。
                        #
                        # 修法：優先取呼叫端指定的 `validation_layers`；
                        # 沒指定就**預設為需求宣告的層**（那是需求已經確認過的
                        # 層級，不是這裡新決定的）→ 同一個呼叫就會成功。
                        layers = item.get("validation_layers")
                        if layers is None:
                            requirement = self.conn.execute(
                                "SELECT validation_layers FROM requirements WHERE id = ?",
                                (str(item.get("requirement_id") or ""),)).fetchone()
                            layers = None
                            if requirement is not None:
                                try:
                                    layers = json.loads(requirement["validation_layers"] or "[]")
                                except (TypeError, ValueError):
                                    layers = None
                        work_id = self.create_work(
                            str(item.get("title") or ""),
                            str(item.get("requirement_id") or ""),
                            str(item.get("content") or ""),
                            list(item.get("expected_outputs") or []),
                            str(item.get("milestone_id") or ""), depends_on=item.get("depends_on"),
                            validation_layers=layers,
                            layer_ownership=item.get("layer_ownership"),
                            work_kind=str(item.get("work_kind") or ""))
                    except (ValueError, TypeError) as exc:
                        return {"ok": False, "code": "work.create_failed",
                                "message": str(exc)}
                    created_works.append(work_id)
                # 補了工單 → 這一輪結束；新工單完成後會**再觸發一次**檢視。
                new_state = workflow.PR_REOPENED
            else:
                new_state = workflow.PR_AWAITING

            # **version 不在這裡跳**——version 是「輪次」，由下一次派工時 +1。
            # 同一輪的重送防護靠 task status（用掉就不再 open）。
            self.conn.execute(
                "UPDATE project_reviews SET state = ?,"
                " reason = ?, updated_at = ? WHERE id = ? AND version = ?",
                (new_state, reason, store.now(), project.review_id(self.conn), int(row["version"])))
            store.mark_task_done(self.conn, task_id)
            store.record_decision(self.conn, uuid.uuid4().hex[:12],
                                  "project_review.%s" % action,
                                  target_id=project.review_id(self.conn),
                                  detail={"reason": reason,
                                          "improvements": saved_improvements,
                                          "new_works": created_works})
            # **10.6c：漏記的岔路在這裡補記**（驗過了才寫）。
            # `stage` 由引擎改寫成 `reconciliation`、`outcome` 寫 `backfilled`。
            for payload in pending_backfills:
                workflow.append_execution_log(
                    self.conn, workflow.LOG_STAGE_RECONCILIATION,
                    str(payload.get("decision") or ""),
                    reason=str(payload.get("reason") or ""),
                    evidence_ref=str(payload.get("evidence_ref") or ""),
                    work_id=payload.get("work_id"),
                    outcome=workflow.LOG_RECONCILIATION_OUTCOME)
            # **10.6b：專案結案判定自動記一列**（專案層級的決定 → work_id 留空）。
            workflow.log_auto_decision(
                self.conn, {"id": ""}, workflow.STAGE_PROJECT_REVIEW,
                "專案結案判定：%s" % action,
                reason or "（未寫理由）",
                extra_paths=self._project_output_paths())
            if action == workflow.PR_COMPLETE:
                self._save_closure_stats(project.review_id(self.conn))
            store.journal(self.conn, "project_review.%s" % action, project.review_id(self.conn),
                          session_id=session_id,
                          detail={"task_id": task_id, "new_works": created_works,
                                  "improvements": saved_improvements})
            result = {"ok": True, "data": {"review_id": project.review_id(self.conn),
                                           "state": new_state,
                                           "new_works": created_works,
                                           "improvements": saved_improvements}}
        # **交易提交之後**才做結案後置動作（寫標記、解除綁定）——
        # 交易回滾了就不該留下「已結案」的痕跡。
        if action == workflow.PR_COMPLETE and new_state == workflow.PR_CLOSED:
            closed = self._after_project_closed("PLANNER:%s" % session_id)
            result["data"]["closed_marker"] = closed["marker"]
            result["data"]["unbound_configs"] = closed["unbound"]
        return result

    def _after_project_closed(self, closed_by: str) -> Dict[str, Any]:
        """**結案後置動作**：寫結案標記 ＋ 解除這個專案的綁定。

        規則（2026-12-25 使用者裁決）：**「專案狀態結案了，就不該再去找那個專案」**。

        - **標記**（`fbf_engine.closed.json`）：讓「已結案」在**不碰 DB** 的情況下
          也知道——磁碟被強制卸載時開 DB 會把行程送進 SIGBUS（實測 5 次，
          見 research/2026-12-25-disk-unmount-sigbus.md）。
        - **解除綁定**：這個專案的 `opencode.json`／`.mcp.json` 不再帶
          `FBF_PROJECT_ROOT` → 沒有 harness 再被指向它（註冊本身留著）。
        """
        closed_at = store.now()
        code = project.current_code(self.conn)
        marker = project_state.write_marker(self.root, {
            "closed_at": closed_at,
            "closed_by": closed_by,
            "project_code": code,
            "project_root": self.root,
        })
        unbound = []
        for name, unbind in (("opencode.json", paths.unbind_server),
                             (".mcp.json", paths.unbind_claude)):
            config = os.path.join(self.root, name)
            if os.path.isfile(config):
                unbind(config)
                unbound.append(config)
        return {"marker": marker, "unbound": unbound, "closed_at": closed_at}

    # ------------------------------------------------- 結案後的改善詢問

    def _maybe_ask_post_close(self, report: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """**專案結案後主動問一次**：要不要產生改善意見或新 SKILL。

        **時機**：專案結案檢視判定 `complete`（雙向追溯通過）之後。

        **為什麼要有**：一個專案跑完，最有價值的產出往往**不在工單裡**——
        是「這次踩的坑」「這個專案 SKILL 哪裡寫得不好」
        「這個工作型態值得變成一個新的 SKILL」。
        沒有這一步，這些東西隨專案一起消失。

        **由 PLANNER 去問 USER**（2026-11-26 裁決）：引擎的通道只有 session，
        不能直接對人說話。引擎只負責「發問」與「收答案」。
        """
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_POST_CLOSE,)).fetchone()["n"]:
            return None
        # **總清棒要先完成**（2026-12-31 完整規劃 7.5c）：
        # 本輪有修錯誤工單或證據包 E19 殘留大於 0 → 總清棒先跑，
        # 沒跑完不准派復盤棒（順序反了：復盤會在殘留還在時就定案）。
        if self._error_cleanup_pending():
            return None
        # **9.3 閘門 3**：全庫還有靜態檢查違規 → **不准進復盤棒**。
        # （先清或逐處豁免附理由；清掉之後下一趟 tick 就放行。）
        if self._lint_blocking_violations():
            return None
        # **專案必須真的結案了**——還在審視或停等人裁決時不問。
        review = self.conn.execute(
            store.SQL_PROJECT_REVIEW_STATE_BY_ID,
            (project.review_id(self.conn),)).fetchone()
        if review is None or review["state"] != workflow.PR_CLOSED:
            return None
        # **而且現在沒有任何未完成的工單**（2026-11-26 修正）。
        #
        # 為什麼要這條：`project_reviews.state = closed` 是**上一次**結案的狀態，
        # 它不會因為後來又開了新需求／新工單而改回去。實測就踩到：
        # 專案昨天結案、今天又開了兩張工單 → 只看 state 會在**專案還在進行時**
        # 就發出「結案後的改善詢問」——時序錯了。
        #
        # 所以判斷「真的結束了」要看**當下**：所有工單都 closed、沒有待人裁決的。
        # **已被取代的單不算未結案**（2026-12-17）：取代不改狀態 →
        # 一張被取代的單會永遠停在舊狀態 → 結案後的改善詢問永遠不會出現。
        pending = self.conn.execute(
            store.SQL_WORK_COUNT_LIVE,
            (workflow.CLOSED,)).fetchone()["n"]
        if pending:
            return None
        if self.conn.execute(
                store.SQL_WORK_COUNT_AWAITING
        ).fetchone()["n"]:
            return None
        row = self.conn.execute(
            store.SQL_POST_CLOSE_REVIEW_BY_ID,
            (project.post_close_id(self.conn),)).fetchone()
        if row is not None and row["state"] == workflow.PCR_ANSWERED:
            return None                      # 已經問過並回報過了
        # **PLANNER 正在忙就不派**（2026-11-27 使用者裁決）→ 下一趟 tick 再問。
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return None
        with store.tx(self.conn):
            # **證據包先算好**（2026-12-31 完整規劃 6.2b）：
            # 結案後那一棒派工前，引擎先從資料庫把證據算出來 →
            # 存進 `post_close_reviews.evidence_pack`，提示詞帶摘要表。
            # **沒有證據的建議守衛會退回**（6.3a）→ 建議不能憑印象。
            code = project.current_code(self.conn)
            pack = evidence_pack.build_evidence_pack(self.conn, code)
            pack_text = json.dumps(pack, ensure_ascii=False)
            if row is None:
                self.conn.execute(
                    "INSERT INTO post_close_reviews(id, state, version, answers,"
                    " evidence_pack, created_at, updated_at) VALUES (?,?,1,'{}',?,?,?)",
                    (project.post_close_id(self.conn), workflow.PCR_ASKED,
                     pack_text, store.now(), store.now()))
                version = 1
            else:
                version = int(row["version"]) + 1
                self.conn.execute(
                    "UPDATE post_close_reviews SET state = ?, version = ?,"
                    " evidence_pack = ?, updated_at = ? WHERE id = ?",
                    (workflow.PCR_ASKED, version, pack_text,
                     store.now(), project.post_close_id(self.conn)))
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, project_review_id,"
                " post_close_id, stage, assigned_session, assigned_role, status,"
                " created_at, updated_at)"
                " VALUES (?,NULL,NULL,NULL,NULL,?,?,?,?, 'open', ?, ?)",
                (task_id, project.post_close_id(self.conn), workflow.STAGE_POST_CLOSE,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            text = self._post_close_prompt(version, task_id, pack)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", project.post_close_id(self.conn), text)
            store.journal(self.conn, "post_close.ask", project.post_close_id(self.conn),
                          session_id=assigned["session_id"],
                          detail={"task_id": task_id, "version": version})
        if report is not None:
            report.setdefault("post_close", []).append(
                {"review": project.post_close_id(self.conn), "task": task_id})
        return task_id

    def _post_close_prompt(self, version: int, task_id: str,
                           pack: Optional[Dict[str, Any]] = None) -> str:
        """**結案後的詢問提示詞**——要 PLANNER 去問 USER。

        **寫成「去問 USER」而不是「去做」**：這是給人的決定，不是引擎能替人做的。

        **結構（2026-12-31 完整規劃 7.2a）**：證據表 → 歷輪未處理 → 逐項問 →
        三類產出格式 → 宣告不要。**不是三個是非題**——要逐項提出候選建議，
        每條引用證據編號，讓使用者逐項同意、否決或修改。
        """
        code = project.current_code(self.conn)
        # **工單清單只列本輪**（2026-12-31 完整規劃 6.2b），
        # 超過 20 張要註明總數與截斷——**不准靜默截斷**。
        works = self.conn.execute(
            "SELECT id, title, skill FROM works WHERE project_code = ? ORDER BY id",
            (code,)).fetchall()
        skills = sorted({(row["skill"] or "") for row in works if row["skill"]})
        lines = [
            "【FBF ENGINE 結案後復盤】",
            "task_id: %s" % task_id,
            "expected_version: %s" % version,
            "",
            "專案已結案。**現在請你去問 USER**——把下面的證據呈現給 USER，"
            "**逐項**提出候選建議。",
            "",
            "三種產出：**MCP 改善意見**（這次流程中，引擎哪裡該改）、"
            "**SKILL 的改善意見**（這個專案 SKILL 哪裡該改）、"
            "**新的 SKILL**（這次的工作型態值得獨立成一個 SKILL）。",
            "**三種都可以不要**——USER 說不要就完全不要，不要為了交差而硬做。",
        ]

        # 1. 證據包摘要表
        lines += ["", "## 一、本輪證據（引擎已從資料庫算好）", ""]
        if pack:
            lines.append(evidence_pack.pack_summary(pack))
            open_items = []
            for item in pack.get("items", []):
                if item.get("id") == "E16":
                    open_items = (item.get("value") or {}).get("open_items") or []
            if open_items:
                lines += ["", "## 二、歷輪未處理的建議（不要重複提）", ""]
                for row in open_items:
                    lines.append("  - %s｜%s｜%s｜提出於 %s" % (
                        row.get("id", ""), row.get("kind", ""),
                        row.get("target", ""), row.get("created_at", "")))
            else:
                lines += ["", "## 二、歷輪未處理的建議", "", "（沒有）"]
            lines += ["", "## 三、怎麼問", "",
                      "1. **先把上面的證據發現呈現給 USER**（有數字、有分母、有近似標記）。",
                      "2. **逐項提出候選建議**——一次一項，不要一次丟一整包。",
                      "3. 每條候選**必須寫明引用哪個證據編號**（例如 E1、E9）。",
                      "4. USER **逐項**同意、否決或修改。**否決的也要記錄**（見下面格式）。",
                      "5. USER 沒提到的類別，如果要宣告「不要」，要在交件的 `declined` 裡明講。"]
        else:
            lines += ["", "（本輪沒有證據資料）"]

        lines += [
            "", "## 本輪工單（%d 張）" % len(works),
        ]
        for row in works[:20]:
            lines.append("  - %s %s" % (row["id"], row["title"]))
        if len(works) > 20:
            lines.append("  （共 %d 張，只列前 20 張）" % len(works))
        if skills:
            lines.append("")
            lines.append("本次用到的專案 SKILL：%s" % "、".join(skills))

        lines += [
            "",
            "## USER 回答後要回的東西",
            "",
            "用 MCP 工具回報（不是 CLI）：",
            "  fbflow_report_post_close(task_id, expected_version, answers, session_uuid)",
            "",
            "`answers` 是物件：",
            "  mcp_improvements     陣列，每筆 {target, suggestion, reason, evidence_refs, user_words}",
            "  skill_improvements   陣列，每筆 {skill, target, suggestion, reason, evidence_refs, user_words}",
            "  new_skill            陣列，每筆 {name, purpose, source, evidence_refs, user_words}",
            "  rejected             陣列，每筆 {target, suggestion, reason, evidence_refs}（USER 否決的）",
            "  declined             陣列，元素是 mcp_improvements／skill_improvements／new_skill",
            "",
            "`evidence_refs` 是**證據編號陣列**（至少一筆，例如 [\"E1\"]）。",
            "**沒有引用編號的建議交不進去**——這是為了讓建議不是憑印象。",
            "若這條建議是 USER 直接提出、沒有對應證據，`evidence_refs` 填 [\"user\"]，"
            "並且 `user_words` 要有 USER 的原話。",
            "",
            "`user_words` 填** USER 對這條的原話**（例如「同意」）。",
            "**不要把建議全文貼進去冒充原話**——事後查得出哪句是人說的。",
            "",
            "**三類都可以沒有**——但必須是 USER 明確說不要，"
            "並在 `declined` 裡宣告那一類。**沒問過的不算「不要」。**",
            "",
            "**新 SKILL 不在這裡生成**——它要用 Claude Code 的 skill 建立工具做。",
            "你只要把**需求**交上來（name／purpose／source），生成是另一個工具鏈的事。",
            "",
            "讀取：",
            "  fbflow_read(target_kind=work, target_id=<單號>)",
            "  fbflow_status()",
        ]
        return "\n".join(lines)

    def apply_post_close(self, task_id: str, expected_version: int,
                         session_id: str, answers: Optional[Dict[str, Any]] = None
                         ) -> Dict[str, Any]:
        """套用**結案後的詢問結果**（PLANNER 問完 USER 回報上來）。

        **存三種產出**：
        - `mcp_improvements` → `engine_improvements` 表（既有表）
        - `skill_improvements` → `skill_improvements` 表（新增）
        - `new_skill` → `new_skill_requests` 表（新增；**只記需求**）
        """
        row = self.conn.execute(
            store.SQL_POST_CLOSE_REVIEW_BY_ID,
            (project.post_close_id(self.conn),)).fetchone()
        if row is None:
            return {"ok": False, "code": "post_close.missing",
                    "message": "找不到結案後的詢問紀錄"}
        task = store.fetch_task(self.conn, task_id)
        if task is None:
            return {"ok": False, "code": "task.missing", "message": "找不到這張詢問單"}
        if task["stage"] != workflow.STAGE_POST_CLOSE:
            return {"ok": False, "code": "task.stage_mismatch",
                    "message": "這張單不是結案後詢問單（stage=%s）" % task["stage"]}
        if task["status"] != "open":
            return {"ok": False, "code": "TASK-STALE",
                    "message": "這張詢問單已經用掉了（status=%s），不得重送" % task["status"]}
        if task["assigned_session"] != session_id:
            return {"ok": False, "code": "ROLE-DENIED", "message": "不是這張詢問單的受派者"}
        if int(row["version"]) != int(expected_version):
            return {"ok": False, "code": "TASK-STALE",
                    "message": "版本不符（正本是 %d，你送的是 %d）"
                               % (int(row["version"]), int(expected_version)),
                    "current_version": int(row["version"])}

        answers = answers if isinstance(answers, dict) else {}
        # **只認已知的 key**——多送的不理會，避免塞垃圾進表。
        picked = {k: answers.get(k) for k in workflow.PCR_ANSWERS
                  if answers.get(k)}
        # **證據引用守衛**（2026-12-31 完整規劃 6.3a）：
        # 每條建議都要引用本輪證據包裡存在的編號。
        # **使用者原話直接提出的**可免引用，但要填 ["user"] 且有 `user_words`。
        evidence_ids = self._post_close_evidence_ids()
        gaps = workflow.check_post_close_answers(answers, evidence_ids)
        if gaps:
            details = workflow.explain_post_close_gaps(answers, evidence_ids)
            return {"ok": False, "code": gaps[0], "gaps": gaps,
                    "details": details,
                    "message": workflow.GAP_HINTS.get(gaps[0], gaps[0])}
        # **空答案區分**（2026-12-31 完整規劃 7.3b）：使用者明確不要哪幾類。
        declined = [str(x).strip() for x in (answers.get("declined") or [])
                    if str(x).strip()]
        rejected = _dict_list(answers.get("rejected"))
        with store.tx(self.conn):
            # **輪次代碼統一**（2026-12-31 完整規劃 7.1a）：
            # 三張建議表的 `review_id` 都用**專案代碼**（跟結案判定棒一致），
            # 不再用詢問代碼 → 兩批編號可以直接聚合。既有舊資料不回填。
            code = project.current_code(self.conn)
            saved_engine: List[int] = []
            for item in _dict_list(picked.get(workflow.PCR_MCP)):
                suggestion = str(item.get("suggestion") or "").strip()
                if not suggestion:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO engine_improvements(review_id, target, suggestion, reason,"
                    " status, evidence_refs, user_words, created_at)"
                    " VALUES (?,?,?,?, 'open', ?, ?, ?)",
                    (code, str(item.get("target") or ""), suggestion,
                     str(item.get("reason") or ""),
                     json.dumps(_string_list(item.get("evidence_refs")),
                                ensure_ascii=False),
                     str(item.get("user_words") or ""), store.now()))
                saved_engine.append(int(cur.lastrowid))
                # **8.1c：復盤建議入候選**——引擎改善建議落表的同時建一筆候選
                # （`source='improvement'`，`statement` 用建議內容，
                # `evidence_refs` 照抄建議的引用）。
                # **技能改善與新技能需求不進候選表**（它們走技能路線，8.4）。
                # **走共用的去重路徑**（`rule_pipeline._upsert_candidate`）：
                # 同一條建議再次出現不重建、已否決的不再生成（8.2a 的去重含 rejected）。
                rule_pipeline.upsert_improvement_candidate(
                    self.conn, suggestion,
                    evidence_refs=_string_list(item.get("evidence_refs")))
            saved_skill: List[int] = []
            for item in _dict_list(picked.get(workflow.PCR_SKILL)):
                suggestion = str(item.get("suggestion") or "").strip()
                if not suggestion:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO skill_improvements(review_id, skill, target, suggestion,"
                    " reason, status, evidence_refs, user_words, created_at)"
                    " VALUES (?,?,?,?,?, 'open', ?, ?, ?)",
                    (code, str(item.get("skill") or ""),
                     str(item.get("target") or ""), suggestion,
                     str(item.get("reason") or ""),
                     json.dumps(_string_list(item.get("evidence_refs")),
                                ensure_ascii=False),
                     str(item.get("user_words") or ""), store.now()))
                saved_skill.append(int(cur.lastrowid))
            saved_new: List[int] = []
            new_skill = picked.get(workflow.PCR_NEW_SKILL)
            if isinstance(new_skill, dict):
                new_skill = [new_skill]
            for item in (new_skill if isinstance(new_skill, list) else []):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO new_skill_requests(review_id, name, purpose, source,"
                    " status, evidence_refs, user_words, created_at)"
                    " VALUES (?,?,?,?, 'open', ?, ?, ?)",
                    (code, name,
                     str(item.get("purpose") or ""),
                     str(item.get("source") or ""),
                     json.dumps(_string_list(item.get("evidence_refs")),
                                ensure_ascii=False),
                     str(item.get("user_words") or ""), store.now()))
                saved_new.append(int(cur.lastrowid))

            # **否決紀錄也留痕**（2026-12-31 完整規劃 7.3a）：
            # 否決過的記下來，防下一輪重提。
            saved_rejected: List[int] = []
            for item in rejected:
                suggestion = str(item.get("suggestion") or "").strip()
                if not suggestion:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO engine_improvements(review_id, target, suggestion, reason,"
                    " status, evidence_refs, user_words, created_at)"
                    " VALUES (?,?,?,?, 'rejected', ?, '', ?)",
                    (code, str(item.get("target") or ""), suggestion,
                     str(item.get("reason") or ""),
                     json.dumps(_string_list(item.get("evidence_refs")),
                                ensure_ascii=False),
                     store.now()))
                saved_rejected.append(int(cur.lastrowid))

            self.conn.execute(
                "UPDATE post_close_reviews SET state = ?, answers = ?, declined = ?,"
                " updated_at = ? WHERE id = ?",
                (workflow.PCR_ANSWERED, json.dumps(picked, ensure_ascii=False),
                 json.dumps(declined, ensure_ascii=False),
                 store.now(), project.post_close_id(self.conn)))
            store.mark_task_done(self.conn, task_id)
            store.record_decision(self.conn, uuid.uuid4().hex[:12], "post_close.answered",
                                  target_id=project.post_close_id(self.conn),
                                  detail={"answers": list(picked.keys())})
            store.journal(self.conn, "post_close.answered", project.post_close_id(self.conn),
                          session_id=session_id,
                          detail={"engine": saved_engine, "skill": saved_skill,
                                  "new_skill": saved_new, "rejected": saved_rejected,
                                  "declined": declined})
        return {"ok": True, "data": {"review_id": project.post_close_id(self.conn),
                                     "state": workflow.PCR_ANSWERED,
                                     "answers": sorted(picked.keys()),
                                     "declined": declined,
                                     "engine_improvements": saved_engine,
                                     "skill_improvements": saved_skill,
                                     "new_skill_requests": saved_new,
                                     "rejected": saved_rejected}}

    def _post_close_evidence_ids(self) -> List[str]:
        """這一輪證據包裡**存在的編號**（6.3a 的引用守衛靠它比對）。"""
        row = self.conn.execute(
            store.SQL_POST_CLOSE_REVIEW_BY_ID,
            (project.post_close_id(self.conn),)).fetchone()
        raw = row["evidence_pack"] if row is not None else ""
        if not raw:
            return []
        try:
            pack = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(pack, dict):
            return []
        return [str(item.get("id")) for item in (pack.get("items") or [])
                if isinstance(item, dict) and item.get("id")]

    def _rule_review_batch(self, task_id: str) -> Dict[str, Any]:
        """**這一棒要判哪幾筆**（派工時記在 journal `rule_review.ask` 裡）。

        找不到紀錄 → 回空 dict（意思是「全都要判」）。
        """
        row = self.conn.execute(
            "SELECT detail FROM journal WHERE op = 'rule_review.ask'"
            " AND target_id = ? ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        if row is None:
            return {}
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            return {}
        if not isinstance(detail, dict):
            return {}
        out: Dict[str, Any] = {}
        for key in ("candidate_ids", "note_ids", "tool_ids"):
            values = detail.get(key)
            if isinstance(values, list):
                out[key] = [int(v) for v in values
                            if str(v).strip().lstrip("-").isdigit()]
        return out

    # ------------------------------------------------------------ 8.2a 規則審查棒

    def apply_rule_review(self, task_id: str, expected_version: int,
                          session_id: str,
                          judgments: Optional[List[Any]] = None
                          ) -> Dict[str, Any]:
        """**套用規則審查的交件**（2027-01-01 完整規劃 8.2a）。

        **交件內容**：逐筆候選給判定 `verdict`（`guard`／`skill`／`reject`）。
        **漏判任一筆退件 `rule.unjudged`**；長期沒投遞的經驗（8.7a 的筆記複查）
        也要逐筆判定保留或退場，漏判用同一個代碼。

        **強度階梯守衛寫死**：判 `guard`／`skill` 要給 `strength_level`；
        選的不是最強的 `architecture` 時 `weaker_reasons` 要逐級涵蓋所有更強級別；
        `type_lint` 要給 `error_message_fix`（含修法動詞）；判 `skill` 只能是 `doc`；
        判 `guard` 要達門檻（3 次且跨 2 單，或人裁示）；`recurrence_after_doc` ≥2
        時判 `skill` 退件 `rule.doc_failed_twice`。

        **`expected_version`**：這一棒是 task-only，`tasks` 表沒有版本欄位
        → 形狀上帶著（跟其他 `apply_*` 一致），但不拿來比對。
        """
        task = store.fetch_task(self.conn, task_id)
        if task is None:
            return {"ok": False, "code": "task.missing",
                    "message": "找不到這張規則審查單"}
        if task["stage"] != workflow.STAGE_RULE_REVIEW:
            return {"ok": False, "code": "task.stage_mismatch",
                    "message": "這張單不是規則審查單（stage=%s）" % task["stage"]}
        if task["status"] != "open":
            return {"ok": False, "code": "TASK-STALE",
                    "message": "這張規則審查單已經用掉了（status=%s），不得重送"
                               % task["status"]}
        if task["assigned_session"] != session_id:
            return {"ok": False, "code": "ROLE-DENIED",
                    "message": "不是這張規則審查單的受派者"}

        code = project.current_code(self.conn)
        candidates = rule_pipeline.pending_candidates(self.conn, code)
        notes = rule_pipeline.stale_notes(self.conn, code)
        # **8.8a：復用工具退場候選也要逐筆判定**（保留或退場）。
        tools = rule_pipeline.tool_retirement_candidates(self.conn)
        # **這一棒要判的是「派工時給的那一批」**（D93）：
        # 提示詞只列前 N 筆 → 引擎只能要求判那一批；
        # 沒派工紀錄（例如測試直接開一張單）→ 全部都要判。
        batch = self._rule_review_batch(task_id)
        if batch.get("candidate_ids"):
            wanted = set(batch["candidate_ids"])
            candidates = [row for row in candidates
                          if int(row["id"]) in wanted]
        if batch.get("note_ids"):
            wanted_notes = set(batch["note_ids"])
            notes = [note for note in notes if int(note["id"]) in wanted_notes]
        if batch.get("tool_ids"):
            wanted_tools = set(batch["tool_ids"])
            tools = [tool for tool in tools if int(tool["id"]) in wanted_tools]
        items = [item for item in (judgments or []) if isinstance(item, dict)]

        by_candidate: Dict[int, Dict[str, Any]] = {}
        by_note: Dict[int, Dict[str, Any]] = {}
        by_tool: Dict[int, Dict[str, Any]] = {}
        for item in items:
            candidate_id = _int_or_none(item.get("candidate_id"))
            if candidate_id is not None:
                by_candidate[candidate_id] = item
                continue
            note_id = _int_or_none(item.get("note_id"))
            if note_id is not None:
                by_note[note_id] = item
                continue
            tool_id = _int_or_none(item.get("tool_id"))
            if tool_id is not None:
                by_tool[tool_id] = item

        # **漏判**：每一筆候選都要有判定；長期沒投遞的經驗也要逐筆判定；
        # **復用工具退場候選也要逐筆判定**（8.8a）。
        missing: List[str] = [
            "候選 #%s（%s）" % (row["id"], row["statement"])
            for row in candidates if int(row["id"]) not in by_candidate]
        missing += [
            "經驗 #%s（%s）" % (note["id"], note["problem"])
            for note in notes if int(note["id"]) not in by_note]
        missing += [
            "工具 #%s（%s）" % (tool["id"], tool["name"])
            for tool in tools if int(tool["id"]) not in by_tool]
        if missing:
            return {"ok": False, "code": workflow.GAP_RULE_UNJUDGED,
                    "gaps": [workflow.GAP_RULE_UNJUDGED],
                    "message": "還有 %d 筆沒判：%s。逐筆判定（升級守衛／判技能／"
                               "判否決）後再交。" % (len(missing), "、".join(missing)),
                    "details": {"missing": missing}}

        # **整批驗證**：任一筆不過就整批退回，不准部分落表。
        problems: List[Dict[str, Any]] = []
        for row in candidates:
            item = by_candidate.get(int(row["id"]))
            if item is None:
                continue
            gaps = workflow.check_rule_judgment(item, dict(row))
            if gaps:
                problems.append({"candidate_id": int(row["id"]), "gaps": gaps,
                                 "details": workflow.explain_rule_judgment_gaps(
                                     item, dict(row), gaps)})
        for note in notes:
            item = by_note.get(int(note["id"]))
            if item is None:
                continue
            verdict = str(item.get("verdict") or "").strip()
            if verdict not in ("keep", "retire"):
                problems.append({
                    "note_id": int(note["id"]),
                    "gaps": [workflow.GAP_RULE_UNJUDGED],
                    "details": [{"field": "verdict",
                                 "problem": "長期沒投遞的經驗要逐筆判定保留或退場"
                                           "（`keep`／`retire`）。",
                                 "standard": "每條都要有判定。",
                                 "example": '{"note_id": 1, "verdict": "retire"}'}]})
        for tool in tools:
            item = by_tool.get(int(tool["id"]))
            if item is None:
                continue
            verdict = str(item.get("verdict") or "").strip()
            if verdict not in ("keep", "retire"):
                problems.append({
                    "tool_id": int(tool["id"]),
                    "gaps": [workflow.GAP_RULE_UNJUDGED],
                    "details": [{"field": "verdict",
                                 "problem": "復用工具退場候選要逐筆判定保留或退場"
                                           "（`keep`／`retire`）。",
                                 "standard": "每個工具都要有判定；退場只改狀態、不刪列。",
                                 "example": '{"tool_id": 1, "verdict": "retire"}'}]})
        if problems:
            first = problems[0]
            hint = workflow.GAP_HINTS.get(first["gaps"][0], first["gaps"][0])
            reason = "；".join(str(detail.get("problem") or "")
                               for detail in first["details"])
            return {"ok": False, "code": first["gaps"][0],
                    "gaps": first["gaps"], "details": first["details"],
                    "problems": problems,
                    "message": ("%s %s" % (hint, reason)).strip()}

        saved_skills: List[int] = []
        promoted: List[int] = []
        with store.tx(self.conn):
            for row in candidates:
                item = by_candidate.get(int(row["id"]))
                if item is None:
                    continue
                verdict = str(item.get("verdict") or "").strip()
                level = str(item.get("strength_level") or "").strip() or None
                reasons = item.get("weaker_reasons")
                reasons = reasons if isinstance(reasons, dict) else {}
                fix = str(item.get("error_message_fix") or "").strip() or None
                reject_reason = str(item.get("reject_reason") or "").strip() or None
                counterexample = str(item.get("counterexample") or "").strip()
                if not counterexample:
                    # **沒附反例就保留候選原本的**（判否決時不該把反例洗掉）。
                    counterexample = str(row["counterexample"] or "")
                raw_confidence = item.get("confidence")
                confidence = (workflow.rule_confidence_value(raw_confidence)
                              if raw_confidence is not None else row["confidence"])
                # **類別不准被洗掉**：交件沒填就保留候選原本的
                # （安全類候選被寫成一般類＝安全機制失效）。
                category = (str(item.get("category") or "").strip()
                            or str(row["category"] or "") or "general")
                conflicts = item.get("conflicts")
                conflicts = conflicts if isinstance(conflicts, list) else []
                now = store.now()
                if verdict == "reject":
                    status = "rejected"
                elif conflicts and not _conflicts_resolved(conflicts):
                    # **8.5c**：有衝突但沒有人的裁決結果 → 停在驗證中，不准升級。
                    status = "validating"
                elif verdict == "skill":
                    status = "promoted_skill"
                else:
                    # **判守衛 → 升級完成**（2027-01-01 完整規劃 8.3b 第 5 步）：
                    # 候選狀態改 `promoted_guard`。
                    # 守衛程式與影子回放是**流程規定**（寫在 SKILL.md 與決策紀錄），
                    # 引擎這邊只負責狀態推進與決策紀錄草稿。
                    status = "promoted_guard"
                self.conn.execute(
                    "UPDATE rule_candidates SET status = ?, strength_level = ?,"
                    " weaker_reasons = ?, error_message_fix = ?, reject_reason = ?,"
                    " counterexample = ?, confidence = ?, category = ?, updated_at = ?"
                    " WHERE id = ?",
                    (status, level, json.dumps(reasons, ensure_ascii=False),
                     fix, reject_reason, counterexample, confidence, category, now,
                     int(row["id"])))
                promoted.append(int(row["id"]))
                # **8.3b 第 5 步：引擎自動草擬決策紀錄**——
                # **只回草稿、不直接落表**（人確認後才用 2.3b 的工具寫入
                # `decision_records`）；草稿寫進日誌，查得到引擎草擬過什麼。
                draft = (rule_pipeline.draft_decision_for_candidate(
                    self.conn, int(row["id"]))
                    if status == "promoted_guard" else {})
                # **8.5b：升級 → 來源經驗逐筆標 `retired`**（退場的經驗不再投遞）。
                retired_notes = 0
                if status in ("promoted_guard", "promoted_skill"):
                    retired_notes = rule_pipeline.retire_source_instructions(
                        self.conn, int(row["id"]))
                store.journal(self.conn, "rule_review.judged", str(row["id"]),
                              session_id=session_id,
                              detail={"verdict": verdict, "strength_level": level,
                                      "status": status,
                                      "retired_notes": retired_notes,
                                      "decision_draft": draft})
                if verdict == "skill" and status == "promoted_skill":
                    # **8.4a**：判技能的候選同步建一筆技能改善（走既有技能改善管線）。
                    cur = self.conn.execute(
                        "INSERT INTO skill_improvements(review_id, skill, target,"
                        " suggestion, reason, status, evidence_refs, user_words,"
                        " created_at) VALUES (?,?,?,?,?, 'open', ?, ?, ?)",
                        (code, "", "", str(row["statement"] or ""),
                         "規則審查判定為技能路線",
                         json.dumps(rule_pipeline.json_list(row["evidence_refs"]),
                                    ensure_ascii=False),
                         "", now))
                    saved_skills.append(int(cur.lastrowid))
            # **8.7a 筆記複查**：逐筆判定保留或退場 → 記日誌。
            for note in notes:
                item = by_note.get(int(note["id"]))
                if item is None:
                    continue
                store.journal(self.conn, "rule.note_judged", str(note["id"]),
                              session_id=session_id,
                              detail={"verdict": str(item.get("verdict") or ""),
                                      "problem": note["problem"],
                                      "tags": note["tags"]})
            # **8.8a 工具退場**：逐筆判定保留或退場。
            # **退場只改狀態、不刪列**（那列是歷史：誰登記的、用了幾次）。
            retired_tools: List[int] = []
            for tool in tools:
                item = by_tool.get(int(tool["id"]))
                if item is None:
                    continue
                verdict = str(item.get("verdict") or "").strip()
                if verdict == "retire":
                    if rule_pipeline.retire_tool(self.conn, int(tool["id"])):
                        retired_tools.append(int(tool["id"]))
                store.journal(self.conn, "rule.tool_judged", str(tool["id"]),
                              session_id=session_id,
                              detail={"verdict": verdict, "name": tool["name"],
                                      "retired": verdict == "retire"})
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "rule_review.done", task_id,
                          session_id=session_id,
                          detail={"judged": promoted, "skills": saved_skills,
                                  "notes": sorted(by_note),
                                  "tools": sorted(by_tool),
                                  "retired_tools": retired_tools})
        return {"ok": True, "data": {"task_id": task_id, "judged": promoted,
                                     "skill_improvements": saved_skills,
                                     "notes": sorted(by_note),
                                     "tools": sorted(by_tool),
                                     "retired_tools": retired_tools}}

    def _maybe_dispatch_rule_review(self, report: Dict[str, Any]) -> Optional[str]:
        """**規則審查棒**（2027-01-01 完整規劃 8.2a）。

        **觸發寫死**：結案後復盤完成、而且還有 `status='candidate'` 的候選
        → 派這棒給規劃者逐筆判定。**沒有候選就不派**——不要空轉。
        """
        code = project.current_code(self.conn)
        row = self.conn.execute(
            store.SQL_POST_CLOSE_REVIEW_BY_ID,
            (project.post_close_id(self.conn),)).fetchone()
        if row is None or row["state"] != workflow.PCR_ANSWERED:
            return None                      # 復盤還沒完成
        if not self.conn.execute(
                "SELECT COUNT(*) AS n FROM rule_candidates WHERE status = 'candidate'"
        ).fetchone()["n"]:
            return None                      # 沒有候選 → 不派
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_RULE_REVIEW,)).fetchone()["n"]:
            return None                      # 已經派過而且還開著
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return None                      # 規劃者席位忙 → 下一趟再派
        # **這一棒要判哪幾筆**（D93 的批次）：提示詞只列前 N 筆，
        # 那引擎就只能要求判**這一批**——否則「漏判任一筆就退件」
        # 會變成永遠判不完（候選一多，席位就被佔死）。
        batch = [int(row["id"]) for row in
                 rule_pipeline.pending_candidates(self.conn, code)
                 [:prompts.RULE_REVIEW_CANDIDATE_LIMIT]]
        note_batch = [int(note["id"]) for note in
                      rule_pipeline.stale_notes(self.conn, code)
                      [:prompts.RULE_REVIEW_NOTE_LIMIT]]
        # **8.8a：復用工具退場候選也要逐筆判定**（保留或退場）。
        tool_batch = [int(tool["id"]) for tool in
                      rule_pipeline.tool_retirement_candidates(self.conn)]
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id,"
                " project_review_id, post_close_id, stage, assigned_session,"
                " assigned_role, status, created_at, updated_at)"
                " VALUES (?,NULL,NULL,NULL,NULL,NULL,?,?,?, 'open', ?, ?)",
                (task_id, workflow.STAGE_RULE_REVIEW, assigned["session_id"],
                 "PLANNER", store.now(), store.now()))
            text = prompts.render_rule_review_prompt(self.conn, code, task_id=task_id)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER",
                                 project.post_close_id(self.conn), text)
            store.journal(self.conn, "rule_review.ask", task_id,
                          session_id=assigned["session_id"],
                          detail={"project_code": code,
                                   "candidate_ids": batch,
                                   "note_ids": note_batch,
                                   "tool_ids": tool_batch,
                                   "pending_total": len(
                                       rule_pipeline.pending_candidates(self.conn, code)),
                                   "note_total": len(
                                       rule_pipeline.stale_notes(self.conn, code))})
        if report is not None:
            report.setdefault("rule_review", []).append({"task": task_id})
        return task_id

    # ------------------------------------------------------------ 里程碑

    def report_error_cleanup(self, session_id: str, work_id: str,
                             pattern: str, search_terms: List[str],
                             search_scope: str, found_count: int,
                             cleaned_count: int, kept_count: int,
                             judgments: List[Dict[str, Any]],
                             rule_candidate_id: Optional[int],
                             rule_location: str,
                             comment_removed_count: int = 0,
                             comment_before: Optional[int] = None,
                             comment_after: Optional[int] = None,
                             residual_count: int = 0) -> Dict[str, Any]:
        """**交清除紀錄**（2026-12-31 完整規劃 7.5b）。

        這是「修完錯誤立即刪掉錯誤示例」的**留痕**。
        完整度守衛（見 `workflow.check_cleanup_record`）在**交件時**就跑，
        不完整的整批退回——事後才發現漏判就來不及了。

        **`work_id` 必填**（結案總清棒另走 `fbflow_error_cleanup_complete`）。
        """
        record = {
            "work_id": work_id,
            "project_code": project.current_code(self.conn),
            "pattern": pattern,
            "search_terms": list(search_terms or []),
            "search_scope": search_scope,
            "found_count": int(found_count),
            "cleaned_count": int(cleaned_count),
            "kept_count": int(kept_count),
            "judgments": list(judgments or []),
            "rule_candidate_id": rule_candidate_id,
            "rule_location": rule_location,
            "comment_removed_count": int(comment_removed_count),
            "comment_before": comment_before,
            "comment_after": comment_after,
            "residual_count": int(residual_count),
        }
        gaps = workflow.check_cleanup_record(record, self.conn, self.root)
        if gaps:
            return {"ok": False, "code": gaps[0], "gaps": gaps,
                    "details": workflow.explain_cleanup_gaps(record, self.conn, self.root),
                    "message": workflow.GAP_HINTS.get(gaps[0], gaps[0])}
        with store.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO error_cleanups(work_id, project_code, pattern,"
                " search_terms, search_scope, found_count, cleaned_count,"
                " kept_count, judgments, rule_candidate_id, rule_location,"
                " comment_removed_count, comment_before, comment_after,"
                " residual_count, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (record["work_id"], record["project_code"], record["pattern"],
                 json.dumps(record["search_terms"], ensure_ascii=False),
                 record["search_scope"], record["found_count"],
                 record["cleaned_count"], record["kept_count"],
                 json.dumps(record["judgments"], ensure_ascii=False),
                 record["rule_candidate_id"], record["rule_location"] or None,
                 record["comment_removed_count"], record["comment_before"],
                 record["comment_after"], record["residual_count"],
                 store.now()))
            cleanup_id = int(cur.lastrowid)
            store.journal(self.conn, "error_cleanup.report", record["work_id"] or "",
                          session_id=session_id,
                          detail={"cleanup_id": cleanup_id,
                                  "pattern": record["pattern"],
                                  "found": record["found_count"],
                                  "cleaned": record["cleaned_count"],
                                  "kept": record["kept_count"],
                                  "residual": record["residual_count"]})
        return {"ok": True, "data": {"cleanup_id": cleanup_id,
                                     "work_id": record["work_id"],
                                     "pattern": record["pattern"]}}

    def _error_cleanup_pending(self) -> bool:
        """**本輪需不需要總清、而且還沒清完**（7.5c 的派工順序閘）。

        需要總清＝本輪有修錯誤工單**或**證據包 E19 殘留大於 0。
        還沒清完＝總清棒開著，或**還沒派**（派工要等 WORKER 席位空著）。

        **人的出口**：人宣告跳過本輪總清 → 不再擋流程（理由記日誌）。
        沒有這個出口，WORKER 席位一直被占著就會**永遠卡在這裡**。
        """
        code = project.current_code(self.conn)
        if store.get_setting(self.conn, "error_cleanup_skipped:%s" % code, ""):
            return False
        bugfix = self.conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE project_code = ? AND work_kind = ?",
            (code, workflow.WORK_KIND_BUGFIX)).fetchone()["n"]
        residual = 0
        try:
            pack = evidence_pack.build_evidence_pack(self.conn, code)
        except Exception:  # noqa: BLE001  # 理由：證據包壞了不擋流程
            pack = {"items": []}
        for item in pack.get("items", []):
            if item.get("id") == "E19":
                residual = int((item.get("value") or {}).get("residual") or 0)
        if not bugfix and residual <= 0:
            return False
        # 開著的總清棒 → 還沒清完。
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_ERROR_CLEANUP,)).fetchone()["n"]:
            return True
        # **已經派過而且交完了** → 清完了。
        if store.get_setting(self.conn, "error_cleanup_done:%s" % code, ""):
            return False
        # 還沒派（要等 WORKER 席位空著）→ 算沒清完。
        return True

    def skip_error_cleanup(self, reason: str) -> Dict[str, Any]:
        """**人宣告跳過本輪總清**（7.5c 的人類出口）。

        人可以跑指令跳過（理由記日誌）。跳過之後：
        復盤棒照派——但日誌留得下「本輪總清被跳過」這件事。
        """
        reason = (reason or "").strip()
        if not reason:
            return {"ok": False, "code": "usage",
                    "message": "跳過總清必須給理由（--reason）"}
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            store.set_setting(self.conn, "error_cleanup_skipped:%s" % code, reason)
            store.journal(self.conn, "error_cleanup.skipped", code, actor="human",
                          detail={"reason": reason})
        return {"ok": True, "project_code": code, "reason": reason}

    def _maybe_dispatch_error_cleanup(self, report: Dict[str, Any]) -> Optional[str]:
        """**結案總清棒**（2026-12-31 完整規劃 7.5c）。

        **觸發寫死**：結案判定通過後、結案後復盤棒之前，
        若本輪有修錯誤工單**或**證據包 E19 殘留大於 0 → 派總清棒。
        兩者都沒有就不派——**不要空轉**。

        **派給施工者**（清除是動手活，不派規劃者）。
        """
        code = project.current_code(self.conn)
        # 本輪有沒有修錯誤的工單。
        bugfix_works = self.conn.execute(
            "SELECT id, title FROM works WHERE project_code = ? AND work_kind = ?"
            " ORDER BY id", (code, workflow.WORK_KIND_BUGFIX)).fetchall()
        # 證據包 E19 的殘留。
        try:
            pack = evidence_pack.build_evidence_pack(self.conn, code)
        except Exception:  # noqa: BLE001  # 理由：證據包壞了不擋流程（紀錄照樣寫，只是沒有證據包）
            pack = {"items": []}
        residual = 0
        for item in pack.get("items", []):
            if item.get("id") == "E19":
                residual = int((item.get("value") or {}).get("residual") or 0)
        if not bugfix_works and residual <= 0:
            return None
        # **9.3 閘門 3**：全庫跑一次檢查 → 違規清單進證據包 E20；
        # **有違規就不准進復盤棒**（`_maybe_ask_post_close` 會擋）。
        lint = self._refresh_lint_report()
        # 已經有開著的總清棒 → 不重派。
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_ERROR_CLEANUP,)).fetchone()["n"]:
            return None
        assigned = self._pick_free_session("WORKER")
        if assigned is None:
            return None
        # 本輪的錯誤型態清單（從修錯誤工單的清除紀錄推）。
        patterns: List[str] = []
        work_patterns: List[str] = []
        for row in bugfix_works:
            found = self.conn.execute(
                "SELECT pattern FROM error_cleanups WHERE work_id = ?"
                " ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
            pattern = (found["pattern"] if found is not None
                       else ("（%s 的錯誤型態待確認）" % row["title"]))
            patterns.append(pattern)
            work_patterns.append("%s｜%s" % (row["id"], pattern))
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_ERROR_CLEANUP,
                 assigned["session_id"], "WORKER", store.now(), store.now()))
            text = prompts.render_error_cleanup_prompt(
                task_id, self.root, patterns, work_patterns,
                lint.get("waiver_new_items") or [])
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "WORKER", task_id, text)
            store.journal(self.conn, "error_cleanup.dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"patterns": patterns, "residual": residual,
                                  "lint_violations": lint.get("violation_count") or 0,
                                  "waiver_new": lint.get("waiver_new") or 0})
        report.setdefault("dispatched", []).append(
            {"error_cleanup": task_id, "task": task_id})
        return task_id

    def _unjudged_waivers(self, records: List[Any]) -> List[str]:
        """**本輪新增的豁免裡，哪些還沒逐筆判定**（9.3 豁免過期複查）。

        判定紀錄比照 7.5a 的逐處判定形狀（`{location, verdict, reason}`），
        寫在清除紀錄的 `judgments` 裡。
        """
        report = self._lint_report_of(project.current_code(self.conn))
        new_waivers = report.get("waiver_new_items") or []
        if not new_waivers:
            return []
        judged: Set[str] = set()
        for record in (records if isinstance(records, list) else []):
            if not isinstance(record, dict):
                continue
            for judgment in (record.get("judgments") or []):
                if isinstance(judgment, dict):
                    judged.add(str(judgment.get("location") or ""))
        return [str(item.get("key") or "") for item in new_waivers
                if str(item.get("key") or "") not in judged]

    def apply_error_cleanup(self, task_id: str, expected_version: int,
                            session_id: str, records: List[Any],
                            summary: Optional[Dict[str, Any]] = None
                            ) -> Dict[str, Any]:
        """**套用結案總清的交件**（2026-12-31 完整規劃 7.5c）。

        **守衛**：交件的型態清單必須涵蓋本輪全部修錯誤工單的型態，
        漏一型退件 `cleanup.pattern_unaccounted`（指名漏哪張工單）。
        任一筆紀錄不過 7.5b 的完整性守衛 → **整批退回**（共用同一支檢查函式）。
        """
        task = store.fetch_task(self.conn, task_id)
        if task is None:
            return {"ok": False, "code": "task.missing", "message": "找不到這張總清單"}
        if task["stage"] != workflow.STAGE_ERROR_CLEANUP:
            return {"ok": False, "code": "task.stage_mismatch",
                    "message": "這張單不是結案總清單（stage=%s）" % task["stage"]}
        if task["status"] != "open":
            return {"ok": False, "code": "TASK-STALE",
                    "message": "這張總清單已經用掉了（status=%s）" % task["status"]}
        if task["assigned_session"] != session_id:
            return {"ok": False, "code": "ROLE-DENIED", "message": "不是這張總清單的受派者"}

        code = project.current_code(self.conn)
        bugfix_works = self.conn.execute(
            "SELECT id, title FROM works WHERE project_code = ? AND work_kind = ?"
            " ORDER BY id", (code, workflow.WORK_KIND_BUGFIX)).fetchall()
        # **型態涵蓋檢查**：本輪每張修錯誤工單都要有一筆清除紀錄。
        covered = set()
        for record in (records if isinstance(records, list) else []):
            if not isinstance(record, dict):
                continue
            work_id = str(record.get("work_id") or "")
            if work_id:
                covered.add(work_id)
        missing = [row["id"] for row in bugfix_works if row["id"] not in covered]
        if missing:
            return {"ok": False, "code": workflow.GAP_CLEANUP_PATTERN_UNACCOUNTED,
                    "gaps": [workflow.GAP_CLEANUP_PATTERN_UNACCOUNTED],
                    "message": "本輪有 %d 張修錯誤工單還沒清除紀錄：%s"
                               % (len(missing), "、".join(missing)),
                    "details": [{"field": "records",
                                 "problem": "漏了：%s。" % "、".join(missing),
                                 "standard": "本輪每一種錯誤型態都要有清除紀錄。",
                                 "example": '[{"work_id": "W-001", "pattern": "…"}]'}],
                    }
        # **整批驗證**：任一筆不過就整批退回，不准部分落表。
        problems: List[Dict[str, Any]] = []
        for index, record in enumerate(records if isinstance(records, list) else []):
            if not isinstance(record, dict):
                continue
            gaps = workflow.check_cleanup_record(record, self.conn, self.root)
            if gaps:
                problems.append({"index": index, "gaps": gaps,
                                 "details": workflow.explain_cleanup_gaps(
                                     record, self.conn, self.root)})
        if problems:
            first = problems[0]
            return {"ok": False, "code": first["gaps"][0],
                    "gaps": first["gaps"], "details": first["details"],
                    "problems": problems,
                    "message": workflow.GAP_HINTS.get(first["gaps"][0], first["gaps"][0])}
        saved: List[int] = []
        with store.tx(self.conn):
            for record in (records if isinstance(records, list) else []):
                if not isinstance(record, dict):
                    continue
                cur = self.conn.execute(
                    "INSERT INTO error_cleanups(work_id, project_code, pattern,"
                    " search_terms, search_scope, found_count, cleaned_count,"
                    " kept_count, judgments, rule_candidate_id, rule_location,"
                    " comment_removed_count, comment_before, comment_after,"
                    " residual_count, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (str(record.get("work_id") or "") or None, code,
                     str(record.get("pattern") or ""),
                     json.dumps(record.get("search_terms") or [], ensure_ascii=False),
                     str(record.get("search_scope") or ""),
                     int(record.get("found_count") or 0),
                     int(record.get("cleaned_count") or 0),
                     int(record.get("kept_count") or 0),
                     json.dumps(record.get("judgments") or [], ensure_ascii=False),
                     record.get("rule_candidate_id"),
                     str(record.get("rule_location") or "") or None,
                     int(record.get("comment_removed_count") or 0),
                     record.get("comment_before"), record.get("comment_after"),
                     int(record.get("residual_count") or 0), store.now()))
                saved.append(int(cur.lastrowid))
            self.conn.execute(
                "UPDATE tasks SET status = 'done', updated_at = ? WHERE id = ?",
                (store.now(), task_id))
            # **標記本輪總清已完成** → 復盤棒可以派了（7.5c 的順序閘）。
            store.set_setting(self.conn, "error_cleanup_done:%s" % code, store.now())
            store.journal(self.conn, "error_cleanup.done", task_id,
                          session_id=session_id,
                          detail={"cleanups": saved, "summary": summary or {}})
            # **9.3 豁免過期複查**：本輪新增的豁免**逐筆判定**了沒有。
            # 判定紀錄比照 7.5a 的逐處判定形狀（`{location, verdict, reason}`）
            # 存在清除紀錄的 `judgments` 裡；**漏判的記一筆日誌**——
            # 不准新增缺口代碼（9.3 的豁免判定不是退件條件）。
            unjudged = self._unjudged_waivers(records)
            if unjudged:
                store.journal(self.conn, "lint.waiver_judgment_missing", task_id,
                              session_id=session_id,
                              detail={"missing": unjudged})
            # **棘輪基準重算**（2026-12-31 完整規劃 10.3c）：
            # 總清把違規清掉了 → 存量變少 → **基準跟著降**（只能降不能升）。
            self._recompute_ratchet_baselines(session_id)
        return {"ok": True, "data": {"task_id": task_id, "cleanups": saved,
                                     "summary": summary or {}}}

    # ------------------------------------------------------------ 10.3 強制機制對照表

    def add_rule_enforcement(self, rule_text: str, error_class: str,
                             strength_level: str, enforcer_kind: str,
                             enforcer_ref: str, *,
                             source_candidate_id: Optional[int] = None,
                             source_work_id: str = "",
                             ratchet: int = 0, baseline_count: Optional[int] = None,
                             reason: str = "", session_id: str = "") -> Dict[str, Any]:
        """**建列**（2026-12-31 完整規劃 10.3a）。

        建列時機寫死三處：候選／靜態檢查實際落地、裁決附強制升級、人用指令。
        這裡是**共用入口**——三處都走這一支，形狀檢查只有一份。

        **文件級規則也建列**（`strength_level='doc'`）：總帳要看得見哪些規則
        只有文件在撐，第二次出現時才知道要往上爬。
        """
        if strength_level not in workflow.RULE_STRENGTH_LEVELS:
            return {"ok": False, "code": "rule.invalid_strength_level",
                    "message": "強度等級只能是：%s" % "、".join(workflow.RULE_STRENGTH_LEVELS)}
        if enforcer_kind not in workflow.RULE_ENFORCER_KINDS:
            return {"ok": False, "code": "rule.invalid_enforcer_kind",
                    "message": "強制方式只能是：%s" % "、".join(workflow.RULE_ENFORCER_KINDS)}
        row = {
            "rule_text": rule_text, "error_class": error_class,
            "strength_level": strength_level, "enforcer_kind": enforcer_kind,
            "enforcer_ref": enforcer_ref, "ratchet": int(ratchet or 0),
            "baseline_count": baseline_count, "status": workflow.RULE_STATUS_ACTIVE,
        }
        gaps = workflow.check_rule_row(row)
        if gaps:
            return {"ok": False, "code": gaps[0], "gaps": gaps,
                    "details": workflow.explain_rule_gaps(row, gaps),
                    "message": workflow.GAP_HINTS.get(gaps[0], gaps[0])}
        with store.tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO rule_enforcement(rule_text, error_class, strength_level,"
                " enforcer_kind, enforcer_ref, source_candidate_id, ratchet,"
                " baseline_count, status, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rule_text, error_class, strength_level, enforcer_kind, enforcer_ref,
                 source_candidate_id, int(ratchet or 0), baseline_count,
                 workflow.RULE_STATUS_ACTIVE, store.now()))
            rule_id = int(cur.lastrowid)
            store.journal(self.conn, "rule_enforcement.add", str(rule_id),
                          session_id=session_id,
                          detail={"rule_text": rule_text, "error_class": error_class,
                                  "strength_level": strength_level,
                                  "enforcer_kind": enforcer_kind,
                                  "enforcer_ref": enforcer_ref,
                                  "source_candidate_id": source_candidate_id,
                                  "ratchet": int(ratchet or 0),
                                  "baseline_count": baseline_count,
                                  "reason": reason})
            # **9.4 第 4 步：登記**——強制方式是靜態檢查時，
            # **規則本體也要進 `lint_rules` 登記表**（來歷與狀態記在資料庫，
            # 規則本體活在專案設定檔）。來源工單與候選編號、錯誤訊息修法都填。
            lint_rule_id = ""
            if enforcer_kind == "lint":
                lint_rule_id = self._register_lint_rule(
                    enforcer_ref, source_work_id=source_work_id,
                    source_candidate_id=source_candidate_id)
        return {"ok": True, "data": {"rule_id": rule_id, "error_class": error_class,
                                     "strength_level": strength_level,
                                     "enforcer_kind": enforcer_kind,
                                     "enforcer_ref": enforcer_ref,
                                     "lint_rule_id": lint_rule_id}}

    def _register_lint_rule(self, rule_code: str, source_work_id: str = "",
                            source_candidate_id: Optional[int] = None) -> str:
        """**把靜態檢查規則登記進 `lint_rules`**（9.4 第 4 步）。

        **冪等**：同一條 `rule_code` 已有列 → 更新來歷與修法，不重複建列。

        - `source_work_id`：**來源工單**（規則在哪張單上落地）。
        - `source_candidate_id`：**來源候選**（規則從哪條候選長出來）。
        - `error_message_fix`：**錯誤訊息裡要寫明的修法**（9.1c）——
          優先取專案自己的 `docs/lint-rules.md`。
        """
        code = str(rule_code or "").strip()
        if not code:
            return ""
        fix = workflow.lint_rule_fix_text(self.root or "", code)
        tool = workflow.lint_tool_of(self._lint_language())
        now = store.now()
        with store.tx(self.conn):
            row = self.conn.execute(
                "SELECT id FROM lint_rules WHERE rule_code = ? LIMIT 1",
                (code,)).fetchone()
            if row is None:
                cur = self.conn.execute(
                    "INSERT INTO lint_rules(id, project_code, rule_code, tool,"
                    " source_work_id, source_candidate_id, error_message_fix,"
                    " trigger_count, status, created_at)"
                    " VALUES (?,?,?,?,?,?,?,0,'active',?)",
                    (store.next_id(self.conn, "lint_rules", "LNT", 3),
                     project.current_code(self.conn), code, tool,
                     source_work_id or None, source_candidate_id, fix, now))
                rule_id = str(cur.lastrowid)
            else:
                rule_id = str(row["id"])
                self.conn.execute(
                    "UPDATE lint_rules SET source_work_id = COALESCE(?, source_work_id),"
                    " source_candidate_id = COALESCE(?, source_candidate_id),"
                    " error_message_fix = ? WHERE id = ?",
                    (source_work_id or None, source_candidate_id, fix, rule_id))
            store.journal(self.conn, "lint_rules.registered", rule_id,
                          session_id="", detail={"rule_code": code, "tool": tool,
                                                 "source_work_id": source_work_id or "",
                                                 "source_candidate_id": source_candidate_id,
                                                 "error_message_fix": fix})
        return rule_id

    def human_override_candidate(self, candidate_id: int, reason: str,
                                 actor: str = "human") -> Dict[str, Any]:
        """**人裁示把候選升級**（2027-01-01 完整規劃 8.2b）。

        **只有人能走這條路**——刻意**不做成代理工具**（代理不准自己批准
        自己的升級）。人明確說「這條要升級」→ `human_override` 設 1
        → 規則審查棒就不再用門檻擋它（8.2a 的門檻有 `human_override=1` 的例外）。

        **理由必填並記日誌**（`rule.human_override`）——人改了判定，
        要查得到為什麼。
        """
        reason = (reason or "").strip()
        if not reason:
            return {"ok": False, "code": "usage",
                    "message": "人裁示必須給理由（理由記日誌）"}
        row = rule_pipeline.candidate_by_id(self.conn, int(candidate_id))
        if row is None:
            return {"ok": False, "code": "rule.candidate_missing",
                    "message": "找不到候選 %s" % candidate_id}
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE rule_candidates SET human_override = 1, updated_at = ?"
                " WHERE id = ?", (store.now(), int(candidate_id)))
            store.journal(self.conn, "rule.human_override", str(candidate_id),
                          actor=actor,
                          detail={"reason": reason,
                                  "statement": str(row["statement"] or "")})
        return {"ok": True, "data": {"candidate_id": int(candidate_id),
                                     "human_override": 1, "reason": reason}}

    def _rule_row(self, rule_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM rule_enforcement WHERE id = ?", (int(rule_id),)).fetchone()

    def set_rule_status(self, rule_id: int, status: str, *,
                        waiver_expires_at: str = "", approved_by: str = "",
                        retire_reason: str = "", reason: str = "",
                        session_id: str = "") -> Dict[str, Any]:
        """**改狀態**（豁免／退場／恢復生效）——**只有人用指令能走**。

        **代理不准批准自己的豁免或退場**：`approved_by` 必填，且這條路徑
        只由 CLI（人）呼叫，不做成代理工具。

        **引擎不自動改狀態**——到期後是續豁免、恢復生效還是退場，由人決定。
        """
        if status not in workflow.RULE_STATUSES:
            return {"ok": False, "code": "rule.invalid_status",
                    "message": "狀態只能是：%s" % "、".join(workflow.RULE_STATUSES)}
        row = self._rule_row(rule_id)
        if row is None:
            return {"ok": False, "code": "rule.missing",
                    "message": "找不到這條規則（id=%s）" % rule_id}
        new = {
            "status": status,
            "waiver_expires_at": waiver_expires_at or row["waiver_expires_at"] or "",
            "approved_by": approved_by or row["approved_by"] or "",
            "retire_reason": retire_reason or row["retire_reason"] or "",
            "ratchet": row["ratchet"], "baseline_count": row["baseline_count"],
            "error_class": row["error_class"],
        }
        gaps = workflow.check_rule_row(new)
        if gaps:
            return {"ok": False, "code": gaps[0], "gaps": gaps,
                    "details": workflow.explain_rule_gaps(new, gaps),
                    "message": workflow.GAP_HINTS.get(gaps[0], gaps[0])}
        retired_at = store.now() if status == workflow.RULE_STATUS_RETIRED else None
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE rule_enforcement SET status = ?, waiver_expires_at = ?,"
                " approved_by = ?, retire_reason = ?, retired_at = ? WHERE id = ?",
                (status, new["waiver_expires_at"] or None, new["approved_by"] or None,
                 new["retire_reason"] or None, retired_at, int(rule_id)))
            # **退場靜態檢查規則 → `lint_rules` 同步退場**（10.3c 的 9.4 連動）。
            #
            # **兩邊狀態必須一致**——不一致會在狀態組裝時進狀態警告。
            if status == workflow.RULE_STATUS_RETIRED and row["enforcer_kind"] == "lint":
                self.conn.execute(
                    "UPDATE lint_rules SET status = 'retired', retired_at = ?,"
                    " retire_reason = ? WHERE rule_code = ?",
                    (retired_at, new["retire_reason"] or None, row["enforcer_ref"]))
            store.journal(self.conn, "rule_enforcement.status", str(rule_id),
                          session_id=session_id,
                          detail={"from": row["status"], "to": status,
                                  "waiver_expires_at": new["waiver_expires_at"],
                                  "approved_by": new["approved_by"],
                                  "retire_reason": new["retire_reason"],
                                  "reason": reason})
        return {"ok": True, "data": {"rule_id": int(rule_id), "status": status}}

    def set_rule_baseline(self, rule_id: int, baseline_count: int, *,
                          reason: str = "", session_id: str = "") -> Dict[str, Any]:
        """**調棘輪基準**（10.3c）。

        **基準只能下降**——它記的是「目前存量」。調高＝把已清掉的量再算回去
        → 退件 `rule.ratchet_baseline_raise`。
        """
        row = self._rule_row(rule_id)
        if row is None:
            return {"ok": False, "code": "rule.missing",
                    "message": "找不到這條規則（id=%s）" % rule_id}
        current = row["baseline_count"]
        if current is not None and int(baseline_count) > int(current):
            return {"ok": False, "code": workflow.GAP_RULE_RATCHET_BASELINE_RAISE,
                    "gaps": [workflow.GAP_RULE_RATCHET_BASELINE_RAISE],
                    "message": workflow.GAP_HINTS[workflow.GAP_RULE_RATCHET_BASELINE_RAISE]}
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE rule_enforcement SET baseline_count = ? WHERE id = ?",
                (int(baseline_count), int(rule_id)))
            store.journal(self.conn, "rule_enforcement.baseline", str(rule_id),
                          session_id=session_id,
                          detail={"from": current, "to": int(baseline_count),
                                  "reason": reason})
        return {"ok": True, "data": {"rule_id": int(rule_id),
                                     "baseline_count": int(baseline_count)}}

    def list_rule_enforcement(self, error_class: str = "") -> Dict[str, Any]:
        """**總帳的列**（人查得到才叫總帳）。"""
        rows = workflow.rule_rows(self.conn, error_class)
        return {"ok": True, "data": {"rules": rows, "warnings":
                                     workflow.rule_status_warnings(self.conn)}}

    def _recompute_ratchet_baselines(self, session_id: str = "") -> List[Dict[str, Any]]:
        """**棘輪基準重算**（10.3c）：違規數低於基準 → 基準跟著降（只能降）。

        引擎自動降基準並記日誌；**任何人或代理都不准把基準調高**。
        """
        changed: List[Dict[str, Any]] = []
        for row in workflow.rule_rows(self.conn, "", (workflow.RULE_STATUS_ACTIVE,)):
            if not int(row.get("ratchet") or 0):
                continue
            baseline = row.get("baseline_count")
            if baseline is None:
                continue
            violations = workflow.rule_violations(self.conn, row.get("error_class"))
            if violations >= int(baseline):
                continue
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE rule_enforcement SET baseline_count = ? WHERE id = ?",
                    (violations, int(row["id"])))
                store.journal(self.conn, "rule_enforcement.baseline_lowered",
                              str(row["id"]), session_id=session_id,
                              detail={"from": int(baseline), "to": violations,
                                      "error_class": row.get("error_class")})
            changed.append({"rule_id": int(row["id"]), "from": int(baseline),
                            "to": violations})
        return changed

    def _record_rule_upgrade(self, upgrade: Dict[str, Any], work: Dict[str, Any],
                             session_id: str = "") -> int:
        """**升級落表**（10.3b）：在總帳建一列（`status='active'`）。

        **來源候選編號有就填、沒有填空**——本表不複製候選的證據與次數。
        """
        source = upgrade.get("source_candidate_id")
        cur = self.conn.execute(
            "INSERT INTO rule_enforcement(rule_text, error_class, strength_level,"
            " enforcer_kind, enforcer_ref, source_candidate_id, ratchet,"
            " baseline_count, status, created_at)"
            " VALUES (?,?,?,?,?,?,0,NULL,?,?)",
            (str(upgrade.get("rule_text") or ""),
             str(upgrade.get("error_class") or ""),
             str(upgrade.get("strength_level") or ""),
             str(upgrade.get("enforcer_kind") or ""),
             str(upgrade.get("enforcer_ref") or ""),
             int(source) if source is not None else None,
             workflow.RULE_STATUS_ACTIVE, store.now()))
        rule_id = int(cur.lastrowid)
        store.journal(self.conn, "rule_enforcement.add", str(rule_id),
                      session_id=session_id,
                      detail={"rule_text": str(upgrade.get("rule_text") or ""),
                              "error_class": str(upgrade.get("error_class") or ""),
                              "strength_level": str(upgrade.get("strength_level") or ""),
                              "enforcer_kind": str(upgrade.get("enforcer_kind") or ""),
                              "enforcer_ref": str(upgrade.get("enforcer_ref") or ""),
                              "source_candidate_id": source,
                              "work_id": str(work.get("id") or ""),
                              "reason": "裁決附強制升級（10.3b）"})
        return rule_id

    def _record_measurements(self, work: Dict[str, Any], payload: Dict[str, Any],
                             session_id: str = "") -> List[Dict[str, Any]]:
        """**量測紀錄落表**（2026-12-31 完整規劃 10.2b／10.2c）。

        **引擎照七問判定後落表**（`workflow.judge_measurement`）：
        - `id`／`over_limit`／`verdict`／`created_at` **由引擎填**——
          交件填了**忽略並記日誌**（比照 10.1a 自報風險的處理）。
        - `claimed_verdict` **保留交件者原宣稱**；`verdict` 存引擎判定後的結論。
        - 結論被降級 → 日誌記 `measurement.verdict_overclaimed` ＋該問的原因代碼，
          **這是改寫不是退件**（交件照常落表）。
        - **紀錄只增不改**：被改寫的原宣稱也留著。

        **回傳改寫說明**（原宣稱、改寫後結論、原因代碼、一句話理由）——
        交件者收到的是**成功回覆附改寫說明**，不是退件。
        """
        records = workflow.measurement_records(payload)
        if not records:
            return []
        work_id = str(work.get("id") or "")
        lower_is_better = payload.get("lower_is_better")
        rewrites: List[Dict[str, Any]] = []
        for record in records:
            judged = workflow.judge_measurement(
                workflow.measurement_with_direction(record, lower_is_better))
            # **交件填了引擎欄位 → 忽略並記日誌**（比照 10.1a `work.risk_ignored`）。
            ignored = {key: record.get(key) for key in
                       ("id", "over_limit", "verdict", "created_at")
                       if record.get(key) is not None}
            claimed_work = str(record.get("work_id") or "")
            if claimed_work and claimed_work != work_id:
                ignored["work_id"] = claimed_work
            if ignored:
                store.journal(self.conn, "measurement.fields_ignored", work_id,
                              actor="adjudicate", session_id=session_id,
                              detail={"fields": ignored,
                                      "reason": "這些欄位由引擎填（10.2c）"})
            cur = self.conn.execute(
                "INSERT INTO measurements(work_id, claim, bottleneck,"
                " bottleneck_evidence, bottleneck_share, baseline_tuned,"
                " candidate_tuned, error_count, workload_count, baseline_value,"
                " candidate_value, runs, alternating, spread, noise_floor,"
                " physical_limit, over_limit, claimed_verdict, verdict, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (work_id,
                 str(record.get("claim") or ""),
                 (str(record.get("bottleneck")).strip()
                  if record.get("bottleneck") is not None else None),
                 (str(record.get("bottleneck_evidence")).strip()
                  if record.get("bottleneck_evidence") is not None else None),
                 record.get("bottleneck_share"),
                 1 if record.get("baseline_tuned") in (1, True) else 0,
                 1 if record.get("candidate_tuned") in (1, True) else 0,
                 record.get("error_count"),
                 int(record.get("workload_count") or 0),
                 float(record.get("baseline_value") or 0.0),
                 float(record.get("candidate_value") or 0.0),
                 int(record.get("runs") or 0),
                 1 if record.get("alternating") in (1, True) else 0,
                 record.get("spread"),
                 record.get("noise_floor"),
                 record.get("physical_limit"),
                 int(judged["over_limit"]),
                 judged["claimed_verdict"],
                 judged["verdict"],
                 store.now()))
            measurement_id = int(cur.lastrowid)
            # **改寫說明**：原宣稱、改寫後結論、原因代碼、一句話理由。
            for reason in judged["reasons"]:
                detail = {
                    "measurement_id": measurement_id,
                    "work_id": work_id,
                    "claim": str(record.get("claim") or ""),
                    "claimed_verdict": judged["claimed_verdict"],
                    "verdict": judged["verdict"],
                    "reason_code": reason["code"],
                    "reason": reason["reason"],
                    "gaps": [workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED,
                             reason["code"]],
                }
                store.journal(self.conn, workflow.GAP_MEASUREMENT_VERDICT_OVERCLAIMED,
                              work_id, actor="adjudicate", session_id=session_id,
                              detail=detail)
                store.journal(self.conn, reason["code"], work_id,
                              actor="adjudicate", session_id=session_id,
                              detail=detail)
                rewrites.append(detail)
        return rewrites

    def _measurement_rewrite_note(self, rewrites: List[Dict[str, Any]]) -> str:
        """**量測結論被引擎改寫 → 下一棒要看得見**（規格 10.2b）。

        規格寫「交件者收到的是**成功回覆**，附改寫說明」。
        **為什麼不是直接寫在回覆裡**：這架構的交件是「先收、後套用」——
        MCP 工具呼叫當下就回覆了「已收到」，那時量測**還沒被判定**，
        改寫根本還不存在 → 同一個回覆裡放不進去。
        → 引擎改寫發生在**套用**那一刻，那時交件已經結束 → 沒有回覆通道。
        所以改寫說明走**既有的下一棒附帶說明通道**
        （`_create_task_for_state` 的 `note` → 派工提示詞尾端），
        **不新造回覆機制**。

        工單在裁決棒就結案的（`target == CLOSED`）→ 沒有下一棒，
        說明留在 `decisions`、日誌與巡檢報告裡（人看得到）。
        """
        if not rewrites:
            return ""
        labels = {"faster": "變快", "slower": "變慢",
                  "no_difference": "無差異", "inconclusive": "無法判定"}
        lines = ["【量測結論被引擎改寫】以下量測的結論被降級了——"
                 "**這不是退件**（量測已經做完了，退回去也補不回當時的條件）："]
        for item in rewrites:
            lines.append(
                "- 紀錄 #%s「%s」：原宣稱「%s」→ 改寫為「%s」（原因代碼 `%s`）"
                % (item.get("measurement_id"), item.get("claim") or "",
                   labels.get(str(item.get("claimed_verdict")),
                              str(item.get("claimed_verdict"))),
                   labels.get(str(item.get("verdict")), str(item.get("verdict"))),
                   item.get("reason_code")))
            lines.append("  %s" % (item.get("reason") or ""))
        lines.append("要推翻這個改寫只能補一份**新的量測紀錄**；舊紀錄保留、不准改。")
        return "\n".join(lines)

    def _maybe_review_milestone(self, milestone_id: Optional[str]) -> None:
        if not milestone_id:
            return
        row = self.conn.execute(store.SQL_MILESTONE_BY_ID,
                                (milestone_id,)).fetchone()
        if row is None or row["state"] != workflow.MS_OPEN:
            return
        # **這一段連一張單都還沒有 → 不是「做完了」，是「還沒開始」**。
        # 沒有這道：每趟重新檢查時，空的里程碑會被當成「沒有未結案的單」
        # → 立刻進 reviewing → 派出段末對照棒 → 佔住 PLANNER 的席位
        # → 真正該做的棒派不出去（live 實測 2026-12-17 的測試回歸）。
        has_work = self.conn.execute(
            store.SQL_WORK_COUNT_BY_MILESTONE,
            (milestone_id,)).fetchone()["n"]
        if not has_work:
            return
        # **已被取代的單不算「未結案」**（2026-12-17 修 live 停擺）。
        #
        # 取代不改工單狀態（spec：已發出的工單不改內容、不改狀態），
        # 所以一張被 W-039 取代的 W-038 會永遠停在 `adjudicate`。
        # 若這裡不排除它 → 里程碑永遠等不到「這段都做完了」
        # → 段末檢視棒永遠不派 → 整條工作流靜靜停住（live 實測 2026-12-17）。
        pending = self.conn.execute(
            store.SQL_WORK_COUNT_LIVE_BY_MILESTONE,
            (milestone_id, workflow.CLOSED)).fetchone()["n"]
        if pending:
            return
        with store.tx(self.conn):
            self.conn.execute(
                store.SQL_MILESTONE_SET_STATE,
                (workflow.MS_REVIEWING, store.now(), milestone_id))
            store.journal(self.conn, "milestone.review", milestone_id)

    def _review_milestones(self, report: Dict[str, Any]) -> None:
        """把 `reviewing` 的里程碑派給 PLANNER 做段末對照。"""
        rows = self.conn.execute(
            "SELECT * FROM milestones WHERE state = ? ORDER BY seq",
            (workflow.MS_REVIEWING,)).fetchall()
        for row in rows:
            milestone = dict(row)
            if self.conn.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE stage = 'milestone_review'"
                    " AND status = 'open'").fetchone()["n"]:
                return
            # **PLANNER 正在忙就不派**（2026-11-27 使用者裁決）。
            assigned = self._pick_free_session("PLANNER")
            if assigned is None:
                return
            summary = self._milestone_summary(milestone["id"])
            with store.tx(self.conn):
                task_id = store.next_id(self.conn, "tasks", "T", 6)
                self.conn.execute(
                    store.SQL_TASK_INSERT,
                    (task_id, None, None, milestone["id"], "milestone_review",
                     assigned["session_id"], "PLANNER", store.now(), store.now()))
                text = self._milestone_prompt(milestone, summary, task_id)
                self._enqueue_outbox(self.conn, task_id, "dispatch",
                                     assigned["session_id"], "PLANNER", milestone["id"], text)
            report["milestones"].append({"milestone": milestone["id"], "task": task_id})

    def _milestone_summary(self, milestone_id: str) -> List[Dict[str, Any]]:
        """「工單 × check × 結果」清單——機器先算好的部分。"""
        rows = self.conn.execute(
            "SELECT w.id AS work_id, w.title AS title, w.state AS state,"
            "       c.id AS check_id, c.required AS required,"
            "       r.status AS status, r.reason AS reason"
            " FROM works w LEFT JOIN checks c ON c.work_id = w.id"
            " LEFT JOIN results r ON r.work_id = w.id AND r.check_id = c.id"
            " WHERE w.milestone_id = ? ORDER BY w.id, c.id", (milestone_id,)).fetchall()
        return [dict(r) for r in rows]

    def _milestone_prompt(self, milestone: Dict[str, Any],
                          summary: List[Dict[str, Any]],
                          task_id: str = "") -> str:
        """組里程碑檢視的派工提示詞。

        **必須帶 `task_id`**——回執核對靠它把平台訊息與這次任務對上
        （規格第 7 節）。少了它，里程碑的提交**永遠核不過回執** ✓。
        """
        lines = [
            "【FBF ENGINE 里程碑檢視派工】",
            "task_id: %s" % task_id,
            "milestone_id: %s" % milestone["id"],
            "name: %s" % milestone["name"],
            "outcome: %s" % milestone["outcome"],
            "expected_version: %d" % int(milestone.get("version") or 1),
            "",
            "本段工單的驗收結果（機器算好的）：",
        ]
        lines.extend("  - %s / %s / required=%s / %s"
                         % (row["work_id"], row["check_id"] or "-",
                            row["required"], row["status"] or "NOT_RUN") for row in summary)
        lines += [
            "",
            "請對照 outcome 回報。你**只可**選一個動作：",
            "  continue     —— 達成，進下一段",
            "  add_work     —— 未達成，補工單（留在本段）",
            "  await_human  —— 停止派工，等人裁決",
            "",
            "交件方式：用 MCP 工具回報（不是 CLI）。",
            "  fbflow_report_milestone(task_id, milestone_id, expected_version, action, reason)",
            "  task_id 用上面那個。",
            "",
            "讀取：",
            "  fbflow_read(target_kind=milestone, target_id=%s)" % milestone["id"],
            "  fbflow_status()",
        ]
        return "\n".join(lines)

    def apply_milestone_review(self, task_id: str, milestone_id: str,
                               expected_version: int, session_id: str,
                               action: str, reason: str = "",
                               new_works: List[Dict[str, Any]] = None) -> Dict[str, Any]:
        """套用里程碑檢視結果。

        **四道核對，一道都不能少**（審查發現：原本只核對受派者，別張單就能結案）：

        1. **任務目標**：這張檢視單的 `milestone_id` 必須就是這個里程碑。
        2. **任務狀態**：還沒用掉的單（`status='open'`）才算數——**不得重送已完成的單**。
        3. **里程碑狀態**：必須真的在 `reviewing`（不是別人已經收掉的段）。
        4. **版本**：`expected_version` 必須等於里程碑正本版本。

        套用時用樂觀鎖（`WHERE id=? AND version=?`）；更新 0 筆代表別人先改了，
        這一筆不套用、不重試。
        """
        if action not in workflow.MS_REVIEW_ACTIONS:
            return {"ok": False, "code": "action.invalid",
                    "message": "里程碑動作只可選：%s" % ", ".join(workflow.MS_REVIEW_ACTIONS)}
        with store.tx(self.conn):
            row = self.conn.execute(store.SQL_MILESTONE_BY_ID,
                                    (milestone_id,)).fetchone()
            if row is None:
                return {"ok": False, "code": "milestone.missing", "message": "找不到里程碑"}
            task = store.fetch_task(self.conn, task_id)
            if task is None:
                return {"ok": False, "code": "task.missing", "message": "找不到這張檢視單"}
            if task["stage"] != "milestone_review":
                return {"ok": False, "code": "task.stage_mismatch",
                        "message": "這張單不是里程碑檢視單（stage=%s）" % task["stage"]}
            if (task["milestone_id"] or "") != milestone_id:
                return {"ok": False, "code": "task.target_mismatch",
                        "message": "這張檢視單是給 %s 的，不是 %s"
                                   % (task["milestone_id"] or "?", milestone_id)}
            if task["status"] != "open":
                return {"ok": False, "code": "TASK-STALE",
                        "message": "這張檢視單已經用掉了（status=%s），不得重送" % task["status"]}
            if task["assigned_session"] != session_id:
                return {"ok": False, "code": "ROLE-DENIED", "message": "不是這張檢視單的受派者"}
            if (task["assigned_role"] or "") != "PLANNER":
                return {"ok": False, "code": "ROLE-DENIED",
                        "message": "里程碑檢視只由 PLANNER 做"}
            if row["state"] != workflow.MS_REVIEWING:
                return {"ok": False, "code": "milestone.not_reviewing",
                        "message": "里程碑現在是 %s，不在檢視中" % row["state"]}
            if int(row["version"]) != int(expected_version):
                return {"ok": False, "code": "TASK-STALE",
                        "message": "版本不符（正本是 %d，你送的是 %d）"
                                   % (int(row["version"]), int(expected_version)),
                        "current_version": int(row["version"])}
            max_review = store.limit_of(self.conn, "max_review", 2)
            count = int(row["review_count"] or 0)

            if action == workflow.MS_AWAIT_HUMAN:
                new_state, bump_review = workflow.MS_REVIEWING, False
            elif action == workflow.MS_CONTINUE:
                for work in self.conn.execute(
                    "SELECT id,state FROM works WHERE milestone_id=? AND COALESCE(superseded_by,'')=''",
                    (milestone_id,)):
                    # **人的裁決在這一層生效**（2026-12-15 DEC-038）：
                    # `gate_satisfied` 除了總判 pass，也認「人裁決收掉這張單」
                    # 與「每條未達標的 required check 都有人的門檻核准」。
                    # 沒有這一層，人已經拍板了、引擎卻說沒通過 → 整段卡死
                    # （live 實例 W-030，見 spec「人的裁決在結案層生效」）。
                    ok, why = workflow.gate_satisfied(self.conn, work["id"])
                    if not ok:
                        return {"ok": False, "code": "traceability.incomplete",
                                "message": "工單尚未結案或缺少通過證據：%s（%s）"
                                           % (work["id"], why)}
                new_state, bump_review = workflow.MS_DONE, True
            else:
                # add_work：最多兩次補工檢視，之後只能 await_human
                if count >= max_review:
                    return {"ok": False, "code": "review.limit_reached",
                            "message": "補工檢視已達上限，只能 await_human"}
                new_state, bump_review = workflow.MS_OPEN, True

            # **4.6a 先建單、後改里程碑狀態**（2025-12-31 完整規劃 4.6a）。
            #
            # 原順序：先改里程碑狀態、扣檢視次數，再呼叫建單 → 建單拋錯時
            # 狀態已不一致（重試還吃掉一次檢視額度）。
            # 現在：**建單全部成功才動里程碑狀態**；
            # 建單失敗 → 整段交易回滾（不留半套工單、不扣檢視次數）。
            created_works: List[str] = []
            if action == workflow.MS_ADD_WORK:
                try:
                    # **整段包在交易裡**（規劃 4.6a）：建單失敗 → 這一段回滾
                    # → 不留下半套工單、里程碑狀態也還沒動。
                    with store.tx(self.conn):
                        for item in new_works or []:
                            if not isinstance(item, dict):
                                continue
                            # **驗證層級必須透傳**（比照專案檢視補單那條，
                            # 2025-12-17 修，live 兩輪都卡在這裡）：
                            # `create_work` 的守衛會擋掉「沒宣告驗證層級」的呼叫 →
                            # 這條路沒把層級帶進來 → 每一次 `add_work` 都拋 ValueError
                            # → 里程碑的「補工單」動作結構性失敗。
                            # 修法：優先取呼叫端指定的 `validation_layers`；
                            # 沒指定就**預設為需求宣告的層**（需求已確認過的層級）。
                            layers = item.get("validation_layers")
                            if layers is None:
                                requirement = self.conn.execute(
                                    "SELECT validation_layers FROM requirements WHERE id = ?",
                                    (str(item.get("requirement_id") or ""),)).fetchone()
                                layers = None
                                if requirement is not None:
                                    try:
                                        layers = json.loads(
                                            requirement["validation_layers"] or "[]")
                                    except (TypeError, ValueError):
                                        layers = None
                            work_id = self.create_work(
                                str(item.get("title") or ""),
                                str(item.get("requirement_id") or ""),
                                str(item.get("content") or ""),
                                list(item.get("expected_outputs") or []),
                                milestone_id, depends_on=item.get("depends_on"),
                                validation_layers=layers,
                                layer_ownership=item.get("layer_ownership"),
                                work_kind=str(item.get("work_kind") or ""))
                            created_works.append(work_id)
                except (ValueError, TypeError) as exc:
                    # **回錯誤碼與說明，不要讓例外往上炸成無說明失敗**。
                    return {"ok": False, "code": "work.create_failed",
                            "message": str(exc)}

            cursor = self.conn.execute(
                "UPDATE milestones SET state = ?, review_count = review_count + ?,"
                " version = version + 1, updated_at = ? WHERE id = ? AND version = ?",
                (new_state, 1 if bump_review else 0, store.now(), milestone_id,
                 int(row["version"])))
            if cursor.rowcount != 1:
                return {"ok": False, "code": "TASK-STALE",
                        "message": "里程碑版本已被別人改過，這筆回報不套用"}

            store.mark_task_done(self.conn, task_id)
            store.record_decision(self.conn, uuid.uuid4().hex[:12], "milestone.%s" % action,
                                  target_id=milestone_id, detail={"reason": reason})
            return {"ok": True, "data": {"milestone_id": milestone_id,
                                         "state": new_state,
                                         "created_works": created_works}}

    # ------------------------------------------------------------ outbox

    @staticmethod
    def _payload_digest(payload: str) -> str:
        """送出內文的雜湊。**重播前要比對**（見 `_observe_outbox`）。"""
        return hashlib.sha256((payload or "").encode("utf-8")).hexdigest()

    def _predecessor_close_times(self, depends_on: Any) -> List[str]:
        """各前置工單**結案的時間**（它們的 `updated_at`）。

        用在哪：健康巡檢的「停滯」起算點——**等前置的那段時間不該計時**
        （2026-12-01 live 實測：W-009 結案的那一秒，下游單被誤報成
        「停了 296 分鐘」，其實它才剛解除封鎖）。
        """
        raw = depends_on or "[]"
        if isinstance(raw, str):
            try:
                ids = json.loads(raw)
            except ValueError:
                ids = []
        else:
            ids = list(raw)
        stamps: List[str] = []
        for dep in ids:
            row = self.conn.execute(
                "SELECT updated_at FROM works WHERE id = ?", (dep,)).fetchone()
            if row is not None and row["updated_at"]:
                stamps.append(str(row["updated_at"]))
        return stamps

    def _observe_outbox(self, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """**問宿主本人：剛才那一筆到底送達沒有**（冪等重播，不會再送一次）。

        為什麼需要這條（2026-12-01）：

        「送達狀態不明」以前**永遠收斂不了**——引擎只能靠讀 transcript 猜，
        讀不到就是 `unknown` → 每一輪 tick 都重查一次 → 一個死 handle 可以
        累積幾十筆 `dispatch.verify unknown`，而且**永遠不會變成「沒送達」**。

        宿主 CLI 給了更好的辦法：送出時會回一個 durable `requestId`，
        **同一個 id 重播只回放結果、不會再送一次**
        （`--retry-request <id>`）→ 一次重播就能問出確定答案。

        重播有兩個前提，缺一不可：

        1. **有 request id**（舊宿主沒有 durable receipt → 觀察不了）；
        2. **內容一模一樣**（id 綁在提示詞內容上）
           → 用送出時記下的 `payload_sha256` 比對。

        回傳 `{"state": …}`（delivered／not-delivered／unknown）或
        `None`（這筆觀察不了 → 交回原來的 transcript 比對路徑）。
        """
        request_id = str(item.get("request_id") or "").strip()
        if not request_id:
            return None
        handle = item.get("recipient_session") or ""
        if not platform.is_host_handle(handle):
            # OpenCode 原生通道沒有 durable receipt → 沒有這條路。
            return None
        digest = item.get("payload_sha256") or ""
        payload = item.get("payload") or ""
        if digest and digest != self._payload_digest(payload):
            # **內容變了 → 不是同一筆** → 不敢重播（宿主也會拒）。
            return None
        try:
            result = platform.observe_hostterm(
                self.root, {"session_id": handle, "delivery_handle": handle},
                payload, request_id, wait_submit=5)
        except platform.DispatchError as exc:
            if "terminal_handle_stale" in str(exc):
                # **這個終端已經沒了** → 確定沒送達 → 可以重送。
                return {"state": receipts.NOT_DELIVERED, "detail": str(exc)}
            return None
        observation = str(result.get("observation") or "")
        stages = result.get("stages") or []
        # 把觀察結果寫回 outbox（下次就不用再猜）。
        with store.tx(self.conn):
            self.conn.execute(
                "UPDATE outbox SET delivery_observation = ?, delivery_stages = ?,"
                " process_incarnation = COALESCE(NULLIF(?, ''), process_incarnation),"
                " updated_at = ? WHERE id = ?",
                (observation, json.dumps(stages, ensure_ascii=False),
                 str(result.get("process_incarnation") or ""),
                 store.now(), item["id"]))
        state = result.get("state")
        if state == "delivered":
            return {"state": receipts.DELIVERED, "detail": result.get("detail", "")}
        if state == "failed":
            # 行程被換掉 → 那一則已經不在了 → **確定沒送達**。
            return {"state": receipts.NOT_DELIVERED, "detail": result.get("detail", "")}
        # 輸入被接受但還沒觀察到回合（代理卡在權限提示等）→ 還是不明，
        # **但下一次可以再重播一次問**（冪等，不會重複送）。
        return {"state": receipts.DELIVERY_UNKNOWN, "detail": result.get("detail", "")}

    def _flush_outbox(self, report: Dict[str, Any]) -> None:
        """送出 outbox。**平台呼叫在交易外**。

        待撿的狀態：
        - `queued`：待送
        - `unknown`：送達狀態不明 → **先查收件方，不得盲目重送**
        - `sending` 且超過 120 秒：送途中斷（進程被殺）→ **同樣要先查**，不得直接重送
        - `submitted` 且超過 180 秒：CLI 已啟動但沒確認送達 → **也要查**
          （派工靜默失敗時不會有任何錯誤；不查就永遠停在 submitted，
          工單沒有人接手、也沒有錯誤訊息）
        - `failed`：確定失敗 → 指數退避後重試（上限 `max_dispatch` 次）

        **「送達狀態不明」的路徑有三條**（`unknown`、逾時的 `sending`、
        逾時的 `submitted`），三條都必須先查收件方——送出被中斷不代表沒送達。
        """
        stale_sending = store.now(time.time() - 120)
        stale_submitted = store.now(time.time() - 180)
        # **presence 一次 tick 只查一次**：所有 outbox 指的是同一個 server，
        # 每一列都去敲 CLI 太慢（而且那條路不通時會拖垮整趟 tick）。
        active, presence_error = self._active_sessions()
        if presence_error:
            # 查不到**不影響派工**（照送），但要讓人知道為什麼查不到。
            report["errors"].append("presence 查不到（不影響派送）：%s" % presence_error)
        # **終態的失敗不再被撿**（2026-12-01 修的餓死 bug）。
        #
        # 背景：`failed` 這一欄有兩種意思——「還排著重試」（`next_attempt_at`
        # 有值）和「**終態**、再也不重試了」（`next_attempt_at = NULL`；
        # 遺留派工／收件人已死／重試到上限…寫 NULL 的都是這一種）。
        # 舊的撿取條件是 `(next_attempt_at IS NULL OR next_attempt_at <= ?)`，
        # 把 NULL 當成「現在就送」→ **終態的失敗每輪 tick 都被重新撿起**，
        # 重新標一次就 `continue`。
        #
        # 為什麼那是致命的：`ORDER BY id LIMIT 50` —— 那些終態列的 id 小，
        # 于是每一輪 tick 都把那 50 個名額占滿，**id 更大的活派工永遠輪不到**
        # （實測 2026-12-01：56 筆終態死列把 outbox 101/102 餓死，
        # W-009 的 design 派工在佇列裡躺了 13 分鐘、THINKER 完全沒收到）。
        # 所以 `failed` 只有「**排了重試時間**」才該被撿；NULL = 終態 → 跳過。
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE (status IN (?,?)"
            "   OR (status = ? AND next_attempt_at IS NOT NULL)"
            "   OR (status = ? AND updated_at < ?)"
            "   OR (status = ? AND updated_at < ?))"
            " AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            " ORDER BY id LIMIT 50",
            (OUT_QUEUED, OUT_UNKNOWN, OUT_FAILED, OUT_SENDING, stale_sending,
             OUT_SUBMITTED, stale_submitted, store.now())).fetchall()
        # **這一趟已送過的 session**（同一個 session 只送一則，見下面）。
        sent_sessions: set = set()
        for row in rows:
            item = dict(row)
            previous_status = item["status"]
            # **喚醒派工的收件人已經不是任何席位的 session** → 送不出去。
            #
            # 為什麼要這條：喚醒的 `task_id` 是**喚醒錨點 `WU…`**（不是 task 編號）
            # → 下面那條「task 已關閉」的孤兒檢查**撿不到它** → 收件人死後
            # **每 30 秒重查一次、永遠不停**（實測：一個死 handle 累積 27 筆
            # `dispatch.verify unknown`，outbox 也永遠佔著）。
            #
            # **只限喚醒類**：派工類的 `task_id` 是真的 task 編號 → 那條孤兒
            # 檢查會處理（釋放時 task 被作廢 → 派工跟著作廢）。
            # 而 ISSUE 裁決是派給「**發起者 session**」（可能已不在席位上，
            # 那是人的事，不該由這裡判死）→ 不能一併套用。
            #
            # 判準：**roles 表裡沒有任何席位認領這個 session** → 它已經
            # 不是「現在該做這一棒」的人 → 這筆喚醒沒有人會接。
            # **`failed` 也要算進來**：上一輪標 failed 後，下一轮這筆會因為
            # `failed` 可重試而再走一次送出路徑 → 又變回 `unknown` → 每 30 秒
            # 敲一次宿主 CLI（實測：outbox 3 累積 40+ 次 dispatch.verify）。
            # 把 failed 也納入 → 這筆就地停住，不再打擾平台。
            if item["kind"] in ("wakeup", "compact", "global_wake") and item["recipient_session"] \
                    and previous_status in (OUT_QUEUED, OUT_UNKNOWN, OUT_SENDING,
                                            OUT_FAILED):
                holder = self.conn.execute(
                    "SELECT 1 FROM roles WHERE session_id = ? LIMIT 1",
                    (item["recipient_session"],)).fetchone()
                if holder is None:
                    with store.tx(self.conn):
                        self.conn.execute(
                            store.SQL_OUTBOX_SET_FAILED,
                            (OUT_FAILED, "收件人已不是任何席位的 session，遺留喚醒",
                             store.now(), item["id"]))
                    continue
            # **孤兒 outbox**：task 已被取消／完成（例如 rebind 時作廢舊派工），
            # 收件人多半是死 handle——撿起來只會累積重試、誤標工單。
            # 查無 task 的（gate／reminder 類）不受影響。
            if item["task_id"]:
                task_row = self.conn.execute(
                    "SELECT status FROM tasks WHERE id = ?",
                    (item["task_id"],)).fetchone()
                if task_row is not None and task_row["status"] != "open":
                    with store.tx(self.conn):
                        self.conn.execute(
                            store.SQL_OUTBOX_SET_FAILED,
                            (OUT_FAILED, "task 已關閉，遺留派工",
                             store.now(), item["id"]))
                    continue
            # 送達狀態不明的三條路徑：`unknown`、逾時的 `sending`、逾時的 `submitted`
            needs_delivery_check = previous_status in (OUT_UNKNOWN, OUT_SENDING,
                                                      OUT_SUBMITTED)
            if item["kind"] == "compact":
                # **斜線指令沒有 agent 回覆** → 回執核對查不到東西，
                # 查不到就會一直重送（每 30 秒再壓縮一次）。
                # 所以 compact 類**不做回執核對**，送出即視為送達；
                # 「收合有沒有真的發生」交給 compact ledger／宿主紀錄判定。
                needs_delivery_check = False
            if item["kind"] == "global_wake":
                # **全域喚醒也是斜線指令**（`/FBF_ENGINE_MCP`）：
                # 指令本身沒有「這一棒交件」的回執 → 拿回執核對會永遠查不到
                # → 查不到就重送 → 變成洗版。送出即視為送達。
                needs_delivery_check = False
            # 先標 sending（避免重複送）
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE outbox SET status = ?, updated_at = ? WHERE id = ?"
                    " AND status IN (?,?,?,?,?)",
                    (OUT_SENDING, store.now(), item["id"], OUT_QUEUED, OUT_UNKNOWN,
                     OUT_FAILED, OUT_SENDING, OUT_SUBMITTED))
            try:
                if needs_delivery_check:
                    # **先問宿主本人**（2026-12-01）：送出時若拿到了 durable
                    # request id，就用 `--retry-request` **重播那一筆**
                    # （冪等——宿主只回放結果，不會再送一次）
                    # → 「送達狀態不明」終於能收斂成送達／沒送達。
                    observed = self._observe_outbox(item)
                    if observed is not None:
                        state = observed["state"]
                    else:
                        # **狀態不明 → 先查收件方到底收沒收到，不得盲目重送**
                        # （規格第 6 節）
                        state = receipts.delivery_state(
                            self.endpoint, item["recipient_session"] or "",
                            item["task_id"] or "",
                            receipts.to_epoch(item["created_at"]), self.binary)
                    with store.tx(self.conn):
                        store.journal(self.conn, "dispatch.verify", item.get("target_id") or "",
                                      session_id=item["recipient_session"] or "",
                                      detail={"outbox_id": item["id"], "task_id": item["task_id"],
                                              "previous_status": previous_status, "result": state})
                    if state == receipts.DELIVERED:
                        with store.tx(self.conn):
                            self.conn.execute(
                                store.SQL_OUTBOX_SET_FAILED,
                                (OUT_DELIVERED, "先前已送達，不重送",
                                 store.now(), item["id"]))
                        report["dispatched"].append({"outbox": item["id"],
                                                     "state": OUT_DELIVERED,
                                                     "note": "先前已送達"})
                        continue
                    if state == receipts.DELIVERY_UNKNOWN:
                        # 證明不了沒送達 → 不重送，等下一輪再查
                        #
                        # **但不能無限查下去**（2026-12-01）：以前這一列會
                        # 每 30 秒敲一次宿主 CLI、永遠停在 unknown（實測：一個
                        # 死 handle 累積 27 筆 `dispatch.verify unknown`）。
                        # 現在有 durable request id → 每輪是**冪等重播**
                        # （不會重複送），但敲宿主 CLI 仍要有上限
                        # → 超過 `max_deferrals`（預設 240 次 ≈ 2 小時）
                        # → 標待人處理，讓人看到。
                        deferrals = int(item["deferrals"] or 0) + 1
                        max_deferrals = store.limit_of(self.conn, "max_deferrals",
                                                       MAX_DEFERRALS)
                        if deferrals > max_deferrals:
                            with store.tx(self.conn):
                                self.conn.execute(
                                    store.SQL_OUTBOX_SET_DEFERRED,
                                    (OUT_FAILED, deferrals,
                                     "delivery:unknown 查詢超過上限，已標待人處理",
                                     store.now(), item["id"]))
                                if item["kind"] == "dispatch" and item.get("target_id"):
                                    store.mark_work_awaiting(self.conn, item["target_id"], "dispatch_unverified")
                            report["errors"].append(
                                "outbox %s: 送達狀態不明查詢超過上限，已標待人處理"
                                % item["id"])
                            continue
                        with store.tx(self.conn):
                            self.conn.execute(
                                store.SQL_OUTBOX_SET_DEFERRED_WITH_NEXT,
                                (OUT_UNKNOWN, deferrals,
                                 store.now(time.time() + 30),
                                 "delivery:unknown", store.now(), item["id"]))
                        report["deferred"].append({"outbox": item["id"],
                                                   "presence": "delivery-unknown"})
                        continue
                    # not-delivered → 已證明沒送達，可以重送，往下走

                presence = platform.presence_in(active, item["recipient_session"] or "")
                if presence == platform.BUSY:
                    # **忙碌才暫緩**（規格第 6 節：presence 只影響送出時機）。
                    # 查不到（unknown）**照送**——理由見下面。
                    deferrals = int(item["deferrals"] or 0) + 1
                    max_deferrals = store.limit_of(self.conn, "max_deferrals", MAX_DEFERRALS)
                    if deferrals > max_deferrals:
                        # 暫緩太久 → 不再等，標待人處理（**不允許無限等待**）
                        with store.tx(self.conn):
                            self.conn.execute(
                                store.SQL_OUTBOX_SET_DEFERRED,
                                (OUT_FAILED, deferrals,
                                 "presence:%s 暫緩超過上限" % presence, store.now(), item["id"]))
                            if item["kind"] == "dispatch" and item.get("target_id"):
                                store.mark_work_awaiting(self.conn, item["target_id"], "dispatch_deferred")
                        report["errors"].append(
                            "outbox %s: presence 暫緩超過上限，已標待人處理" % item["id"])
                        continue
                    # busy → 暫緩，不算失敗、不重複喚醒
                    with store.tx(self.conn):
                        self.conn.execute(
                            store.SQL_OUTBOX_SET_DEFERRED_WITH_NEXT,
                            (OUT_QUEUED, deferrals,
                             store.now(time.time() + 30),
                             self._dispatch_deferral_reason(presence),
                             store.now(), item["id"]))
                    report["deferred"].append({"outbox": item["id"], "presence": presence})
                    if item["kind"] == "dispatch":
                        self._bump_dispatch_attempt(item["target_id"])
                    continue

                # **查不到 presence 也要送。**
                # 派工的依據是**工單狀態**（哪一棒該誰做），不是平台的 presence——
                # 規格第 10 節說的就是「用 OpenCode 指定 Session 的通知」發提示詞，
                # 讓那個 session 去讀工單。
                # 查不到 presence 只是「我們問不到」，不代表那個 session 不該收到
                # （規格第 6 節：不當成離線）；而且那條路不通時，卡住不送等於
                # 整條流程癱瘓。送不出去會走下面的失敗路徑（有上限的退避 → 標待人處理）✓

                # 確定失敗的重試有上限（指數退避，最多 max_dispatch 次）
                if previous_status == OUT_FAILED:
                    attempts = int(item["attempts"] or 0)
                    max_dispatch = store.limit_of(self.conn, "max_dispatch", 5)
                    if attempts >= max_dispatch:
                        with store.tx(self.conn):
                            self.conn.execute(
                                "UPDATE outbox SET status = ?, next_attempt_at = NULL,"
                                " last_error = ?, updated_at = ? WHERE id = ?",
                                (OUT_FAILED, "重試已達上限，不再重送",
                                 store.now(), item["id"]))
                            if item["kind"] == "dispatch" and item.get("target_id"):
                                store.mark_work_awaiting(self.conn, item["target_id"], "dispatch_failed")
                        report["errors"].append(
                            "outbox %s: 派送重試已達上限，已標待人處理" % item["id"])
                        continue

                # **同一個 session，這一趟只送一則**（使用者裁決 2026-11-25：
                # 送進 session 的只有提示詞，**不要一次塞多張**。
                # 實測 2026-11-25：引擎在 90 秒內把 4 張重派工單一起插進
                # 正在跑批次的對話 → 一次多份貼上，擠爆上下文）。
                # 其餘的延到下一趟再送（outbox 不丟，只是晚 30 秒）。
                recipient = item.get("recipient_session") or ""
                if recipient and recipient in sent_sessions:
                    with store.tx(self.conn):
                        self.conn.execute(
                            "UPDATE outbox SET status = ?, next_attempt_at = ?,"
                            " last_error = ?, updated_at = ? WHERE id = ?",
                            (OUT_QUEUED, store.now(time.time() + 30),
                             "same-session: 這一趟已送過一則，延到下一趟",
                             store.now(), item["id"]))
                    report["deferred"].append({"outbox": item["id"],
                                               "reason": "same-session-this-tick"})
                    continue

                result = platform.send_to_session(
                    self.root, {"session_id": item["recipient_session"],
                                "workdir": self._workdir_of(item["recipient_session"])},
                    item["payload"], notif_id=str(item["id"]),
                    endpoint=self.endpoint,
                    # **收合走逐字輸入**：斜線指令只有這樣才會被宿主當指令執行
                    # （bracketed paste 會把它變成普通訊息）。
                    # **全域喚醒同理**（`/FBF_ENGINE_MCP`）。
                    verbatim=item["kind"] in ("compact", "global_wake"))
                if recipient:
                    sent_sessions.add(recipient)
                # **送達狀態映射（2026-12-01 修）**
                #
                # 舊寫法：`status = DELIVERED if state == "submitted" else SUBMITTED`
                # → 那是照 **OpenCode 原生通道**寫的（它的 `submitted`＝同步送出成功）。
                # 宿主終端通道的語義**相反**：
                #   `delivered` ＝宿主**看到回合開始**（確定送達）
                #   `submitted` ＝輸入被接受但**看不到回合**（**還不確定**）
                # 舊寫法把「還不確定」當成確定 → **不確定被洗成已送達**
                # → 從此再也沒有人去核對它 → 這就是「送達狀態不明永不收斂」的真因。
                channel = str(result.get("channel") or "")
                if channel == "host_terminal":
                    status = (OUT_DELIVERED if result.get("state") == "delivered"
                              else OUT_SUBMITTED)
                else:
                    status = (OUT_DELIVERED if result.get("state") == "submitted"
                              else OUT_SUBMITTED)
                if item["kind"] == "compact":
                    # 指令送出去了就算送達（沒有回覆可等）→ 不會被重送。
                    status = OUT_DELIVERED
                if item["kind"] == "global_wake":
                    # 同上：斜線指令沒有回執可等 → 送出即送達，避免被重送成洗版。
                    status = OUT_DELIVERED
                # **durable receipt 一起落地** → 之後可以用它重播觀察，
                # 「送達狀態不明」才收斂得了。
                receipt_id = str(result.get("request_id") or "")
                with store.tx(self.conn):
                    self.conn.execute(
                        "UPDATE outbox SET status = ?, attempts = attempts + 1,"
                        " last_error = NULL, next_attempt_at = NULL, updated_at = ?,"
                        " request_id = COALESCE(NULLIF(?, ''), request_id),"
                        " process_incarnation = COALESCE(NULLIF(?, ''), process_incarnation),"
                        " delivery_observation = COALESCE(NULLIF(?, ''), delivery_observation),"
                        " delivery_stages = COALESCE(NULLIF(?, ''), delivery_stages),"
                        " payload_sha256 = COALESCE(NULLIF(?, ''), payload_sha256)"
                        " WHERE id = ?",
                        (status, store.now(), receipt_id,
                         str(result.get("process_incarnation") or ""),
                         str(result.get("observation") or ""),
                         json.dumps(result.get("stages") or [], ensure_ascii=False),
                         self._payload_digest(item.get("payload") or ""),
                         item["id"]))
                    store.journal(self.conn, "dispatch.send", item.get("target_id") or "",
                                  session_id=item["recipient_session"] or "",
                                  detail={"outbox_id": item["id"], "task_id": item["task_id"],
                                          "previous_status": previous_status, "result": status,
                                          "request_id": receipt_id,
                                          "observation": str(result.get("observation") or "")})
                report["dispatched"].append({"outbox": item["id"], "state": status})
            except platform.DispatchError as exc:
                attempts = int(item["attempts"] or 0) + 1
                state = OUT_UNKNOWN if exc.state == "unknown" else OUT_FAILED
                delay = BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]
                with store.tx(self.conn):
                    self.conn.execute(
                        "UPDATE outbox SET status = ?, attempts = ?, next_attempt_at = ?,"
                        " last_error = ?, updated_at = ?,"
                        # **失敗也要留下 request id**：宿主說「送出後回錯」時
                        # 會給一個可重播的 id → 下一輪可以重播觀察，
                        # 確定這筆到底送達沒有（而不是永遠卡在 unknown）。
                        " request_id = COALESCE(NULLIF(?, ''), request_id),"
                        " payload_sha256 = COALESCE(NULLIF(?, ''), payload_sha256)"
                        " WHERE id = ?",
                        (state, attempts, store.now(time.time() + delay), str(exc),
                         store.now(), str(getattr(exc, "request_id", "") or ""),
                         self._payload_digest(item.get("payload") or ""),
                         item["id"]))
                    store.journal(self.conn, "dispatch.send", item.get("target_id") or "",
                                  session_id=item["recipient_session"] or "",
                                  detail={"outbox_id": item["id"], "task_id": item["task_id"],
                                          "previous_status": previous_status, "result": state,
                                          "reason": exc.state,
                                          "request_id": str(getattr(exc, "request_id", "") or "")})
                if item["kind"] == "dispatch":
                    self._bump_dispatch_attempt(item["target_id"])
                report["errors"].append("outbox %s: %s" % (item["id"], exc))
            except Exception as exc:  # noqa: BLE001  # 理由：outbox 單筆失敗不拖垮整趟
                with store.tx(self.conn):
                    self.conn.execute(
                        store.SQL_OUTBOX_SET_STATUS,
                        (OUT_FAILED, store.now(), item["id"]))
                report["errors"].append("outbox %s: %s" % (item["id"], exc))

    def _active_sessions(self) -> Tuple[Optional[List[str]], str]:
        """查一次本機 server 的 active session 清單（查不到就回 None ＋ 原因）。

        查不到**不是錯**（那條路可能本來就沒 server）——回 None，
        呼叫端會照送（見 `_flush_outbox` 裡的說明）。
        """
        try:
            return platform.active_sessions(self.endpoint, self.binary), ""
        except platform.PresenceUnknown as exc:
            return None, str(exc)

    def _dispatch_deferral_reason(self, presence: str, detail: str = "") -> str:
        """為什麼這次沒派出去——**寫清楚原因**，不要只寫 `presence:unknown`。

        「查不到」跟「平台在忙」外觀完全一樣，沒原因就查不下去。
        所以平台回的那句話要帶回來（例如「Could not reach server」）。
        """
        if presence == platform.UNKNOWN and detail:
            return "presence:unknown（%s）" % detail
        return "presence:%s" % presence

    def _workdir_of(self, session_id: str) -> str:
        row = self.conn.execute("SELECT workdir FROM roles WHERE session_id = ?",
                                (session_id,)).fetchone()
        return (row["workdir"] if row and row["workdir"] else "") or ""

    def _bump_dispatch_attempt(self, work_id: str) -> None:
        """派送失敗計數。到上限就標待人處理（不無限喚醒）。

        **只看最新一棒**：歷史 outbox（含死 handle 時代的失敗）一旦累計超過上限，
        舊邏輯會每趟 tick 把 `awaiting_human` 重標回去，讓人類的 grant_more 永遠
        蓋不住（實測 W-001 一直被卡住）。最新一棒已送達 → 通道是通的，
        不因舊失敗重標。
        """
        if not work_id:
            return
        with store.tx(self.conn):
            row = store.fetch_work(self.conn, work_id)
            if row is None:
                return
            latest = self.conn.execute(
                "SELECT status, attempts FROM outbox WHERE target_id = ? AND kind = 'dispatch'"
                " ORDER BY id DESC LIMIT 1", (work_id,)).fetchone()
            if latest is None or latest["status"] == OUT_DELIVERED:
                return
            attempts = int(latest["attempts"] or 0)
            if attempts >= store.limit_of(self.conn, "max_dispatch", 5):
                store.mark_work_awaiting(self.conn, work_id, "dispatch_failed")

    # ------------------------------------------------------------ 結案

    def _traceability_check(self) -> Dict[str, Any]:
        """專案結案的**雙向追溯檢查**（規格第 8 節）。

        - 每項已確認需求都有結案工單與通過證據
        - 每項結案工單都追得到已確認需求

        **抽成一個函式**：人類走 `project close`、引擎走專案結案檢視，
        兩邊必須**用同一套判定**——否則一邊說過、一邊說沒過。
        """
        missing_works: List[str] = []
        superseded_requirements: List[str] = []
        stale_works: List[str] = []
        requirements = self.conn.execute(
            "SELECT * FROM requirements WHERE confirmed_at IS NOT NULL").fetchall()
        for requirement in requirements:
            # **需求被新需求取代** → 不再要求它有結案工單（新需求自己負責）。
            if requirement["superseded_by"]:
                superseded_requirements.append(requirement["id"])
                # 需求換了，但底下的工單還沒被標成已取代 → 它們還會被派工做白工。
                stale_works.extend(row["id"] for row in self.conn.execute(
                        "SELECT id FROM works WHERE requirement_id = ?"
                        " AND COALESCE(superseded_by, '') = ''",
                        (requirement["id"],)).fetchall())
                continue
            works = self.conn.execute(
                "SELECT * FROM works WHERE requirement_id = ? AND COALESCE(superseded_by,'')=''",
                (requirement["id"],)).fetchall()
            if not works:
                missing_works.append(requirement["id"])
                continue
            for work in works:
                # **人的裁決在這一層生效**（2026-12-15 DEC-038）——
                # 與里程碑續段同一套判定（`workflow.gate_satisfied`）：
                # 人裁決收掉的單、逐條有人的門檻核准的單，都算過。
                ok, why = workflow.gate_satisfied(self.conn, work["id"])
                if not ok:
                    missing_works.append("%s(%s)" % (requirement["id"], work["id"]))
                    break

        orphan_works = [r["id"] for r in self.conn.execute(
            "SELECT w.id FROM works w WHERE w.state = ?"
            " AND NOT EXISTS (SELECT 1 FROM requirements r"
            "   WHERE r.id = w.requirement_id AND r.confirmed_at IS NOT NULL)",
            (workflow.CLOSED,)).fetchall()]
        ok = not missing_works and not orphan_works and not stale_works
        return {"ok": ok,
                "details": {"requirements_without_closed_work": missing_works,
                            "works_without_confirmed_requirement": orphan_works,
                            "superseded_requirements": superseded_requirements,
                            "works_of_superseded_requirement": stale_works}}

    def _save_closure_stats(self, review_id: str) -> None:
        row = project.code_row(self.conn, project.current_code(self.conn))
        since = row["created_at"] if row else ""
        stats = {
            "rejections": self.conn.execute(
                "SELECT COUNT(*) FROM rejection_log WHERE created_at>=?", (since,)).fetchone()[0],
            "redispatches": self.conn.execute(
                "SELECT COUNT(*) FROM journal WHERE ts>=? AND op='task.stalled'", (since,)).fetchone()[0],
        }
        self.conn.execute("UPDATE project_reviews SET closure_stats=? WHERE id=?",
                          (json.dumps(stats), review_id))

    def project_close(self, confirmed_by: str) -> Dict[str, Any]:
        """專案結案前的**雙向追溯檢查**（規格第 8 節）。

        - 每項已確認需求都有結案工單與通過證據
        - 每項結案工單都追得到已確認需求
        """
        trace = self._traceability_check()
        if not trace["ok"]:
            return {"ok": False, "code": "traceability.incomplete",
                    "message": "雙向追溯未通過",
                    "details": trace["details"]}
        with store.tx(self.conn):
            review_id = project.review_id(self.conn)
            self.conn.execute(
                "UPDATE project_reviews SET state=?, updated_at=? WHERE id=?",
                (workflow.PR_CLOSED, store.now(), review_id))
            self._save_closure_stats(review_id)
            store.set_setting(self.conn, "closed_at", store.now())
            store.set_setting(self.conn, "closed_by", confirmed_by)
            # **把這個專案代碼封存**（與 MCP 那條結案路徑一致，2026-12-25 修）。
            #
            # 少了這行會怎樣：`project.is_closed` 的判準是**專案代碼有沒有封存**
            # （不是 `closed_at`——那個會被清掉，判準必須耐得住）。
            # 不封存 → `is_closed` 說「還沒結案」→ 開新工單不會發新代碼、
            # `project reopen` 會說「這個專案還沒結案，不用開新的」→
            # **CLI 結的案永遠開不了新**（MCP 結的案卻可以，因為那條路有封存）。
            project.close_code(self.conn, review_id)
        store.now()
        project.current_code(self.conn)
        # **結案 → 引擎不該再去找那個專案**（2026-12-25 使用者規則）：
        # 寫下結案標記（不碰 DB 就能知道已結案）＋ 解除這個專案的綁定
        # （沒有 harness 再被指向它）。細節見 `_after_project_closed`。
        closed = self._after_project_closed(confirmed_by)
        return {"ok": True, "data": {"closed_at": closed["closed_at"],
                                     "closed_by": confirmed_by,
                                     "closed_marker": closed["marker"],
                                     "unbound_configs": closed["unbound"]}}

    # ------------------------------------------------------------ 待人處理

    def awaiting_list(self) -> List[Dict[str, Any]]:
        """**等人裁決的事項**（既有等待清單）。

        **查詢在 `workflow.awaiting_items`**（狀態查詢、看板、CLI 共用同一份）
        → 不要各寫各的，否則三邊會漂掉。
        """
        return workflow.awaiting_items(self.conn)

    # ------------------------------------------- 10.8d 卡住工單的人類處置

    def _stuck_excluded_key(self, work_id: str) -> str:
        """「這張單不准再派回誰」的設定鍵（10.8d 換執行者）。"""
        return "stuck_excluded_executor:%s" % work_id

    def _resolve_stuck_work(self, target_id: str, action: str,
                            reason: str) -> Dict[str, Any]:
        """**卡住工單的人的處置**：換執行者或繼續（10.8d）。

        **只對 `stuck_flag=1` 的工單有效**；對沒標卡住的工單用這兩個動作
        → 回傳錯誤且**不改任何欄位**。
        """
        with store.tx(self.conn):
            work = workflow.load_work(self.conn, target_id)
            if work is None:
                return {"ok": False, "code": "target.missing",
                        "message": "找不到 %s" % target_id}
            if int(work.get("stuck_flag") or 0) != 1:
                return {"ok": False, "code": "work.not_stuck",
                        "message": "工單 %s 沒有被標卡住 → 這兩個動作不能用"
                                   % target_id}
            now = store.now()
            baseline = work.get("last_side_effect_at") or work.get("created_at") or ""
            hours = _idle_hours(baseline) if baseline else 0.0
            if action == "continue":
                # **選繼續**：旗標歸零、基準時間更新（給執行者一個完整的新窗口），
                # **派工與執行者不動**。
                self.conn.execute(
                    "UPDATE works SET stuck_flag = 0, last_side_effect_at = ?,"
                    " updated_at = ? WHERE id = ?", (now, now, target_id))
                store.journal(self.conn, workflow.JOURNAL_STUCK_CONTINUED, target_id,
                              actor="human",
                              detail={"work_id": target_id, "reason": reason,
                                      "last_side_effect_at": baseline,
                                      "no_side_effect_hours": round(hours, 2)})
                return {"ok": True, "data": {"target_id": target_id, "action": action}}

            # **選換執行者**：交接先寫（取消派工之前）→ 取消派工 → 清空歸屬 →
            # 旗標歸零、基準時間更新 → **下一趟重派不得派回原執行者**。
            original_session = work.get("assigned_session") or ""
            original_role = work.get("assigned_role") or ""
            seat = self.conn.execute(
                "SELECT short_name FROM roles WHERE session_id = ?",
                (original_session,)).fetchone()
            original_short = (seat["short_name"] if seat else "") or ""
            payload = self._stuck_handoff_payload(target_id, baseline, hours, reason)
            workflow.record_handoff(
                self.conn, target_id, work.get("state") or "",
                work.get("state") or "", original_role, original_role, payload)
            self.conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ?"
                " WHERE work_id = ? AND status = 'open'", (now, target_id))
            self.conn.execute(
                "UPDATE works SET assigned_session = NULL, stuck_flag = 0,"
                " last_side_effect_at = ?, updated_at = ? WHERE id = ?",
                (now, now, target_id))
            if original_session:
                store.set_setting(self.conn, self._stuck_excluded_key(target_id),
                                  original_session)
            store.journal(self.conn, workflow.JOURNAL_STUCK_EXECUTOR_REPLACED,
                          target_id, actor="human",
                          detail={"work_id": target_id, "reason": reason,
                                  "previous_session": original_session,
                                  "previous_short_name": original_short,
                                  "previous_role": original_role,
                                  "last_side_effect_at": baseline,
                                  "no_side_effect_hours": round(hours, 2)})
            return {"ok": True, "data": {"target_id": target_id, "action": action}}

    def _stuck_handoff_payload(self, work_id: str, baseline: str, hours: float,
                               reason: str) -> Dict[str, str]:
        """**換執行者的交接內容**（10.8d）。

        逐欄填 `HANDOFF_FIELDS`：優先抄這張單最近一筆交接的對應欄位，
        抄不到的欄位填「無上一棒交接紀錄」；另外在「未完成事項」欄位加上
        **卡住事實**：最後副作用時間、無副作用時數、人的換人理由。
        """
        row = self.conn.execute(
            "SELECT payload FROM handoffs WHERE work_id = ? ORDER BY id DESC LIMIT 1",
            (work_id,)).fetchone()
        previous: Dict[str, Any] = {}
        if row is not None:
            try:
                loaded = json.loads(row["payload"] or "{}")
                previous = loaded if isinstance(loaded, dict) else {}
            except (TypeError, ValueError):
                previous = {}
        payload: Dict[str, str] = {}
        for field in workflow.HANDOFF_FIELDS:
            value = previous.get(field)
            payload[field] = (value if isinstance(value, str) and value.strip()
                              else "無上一棒交接紀錄")
        stuck_note = ("卡住事實：最後副作用時間 %s；已無副作用 %.1f 小時；"
                      "人的換人理由：%s" % (baseline, hours, reason))
        payload["OPEN WORK"] = ("%s\n%s" % (payload["OPEN WORK"], stuck_note)).strip()
        return payload

    def awaiting_resolve(self, target_id: str, action: str, reason: str) -> Dict[str, Any]:
        """人類裁決：grant_more／revise／abort（規格第 8 節）。

        **卡住工單的兩個動作**（10.8d）：`replace_executor`（換執行者）與
        `continue`（繼續）——**只對 `stuck_flag=1` 的工單有效**。
        """
        if action in ("replace_executor", "continue"):
            return self._resolve_stuck_work(target_id, action, reason)
        if action not in ("grant_more", "revise", "abort"):
            return {"ok": False, "code": "action.invalid",
                    "message": "處置只可選：grant_more / revise / abort"}
        with store.tx(self.conn):
            work = workflow.load_work(self.conn, target_id)
            if work is not None:
                reason_code = work.get("awaiting_reason") or ""
                if action == "abort":
                    self.conn.execute(
                        "UPDATE works SET state = ?, awaiting_human = 0,"
                        " awaiting_reason = NULL, version = version + 1, updated_at = ?"
                        " WHERE id = ?", (workflow.CLOSED, store.now(), target_id))
                elif reason_code == "receipt_timeout":
                    # **回執超時的停等人**：工單本身沒有錯、狀態也沒問題——
                    # 只是回執一直核不過（多半是平台證據視窗截斷，不是角色沒做）。
                    #
                    # `grant_more` → 清停等、重置到期計數、**不動 state**：
                    #   繼續等證據；證據晚到就自動套用，**角色不用重交**。
                    # `revise` → 真的要重做：退回 `rework_design`，
                    #   換新 task 讓角色重交一次（**人的決定**，不是引擎自動做的）。
                    if action == "revise":
                        self.conn.execute(
                            "UPDATE works SET state = ?, rework_count = 0,"
                            " awaiting_human = 0, awaiting_reason = NULL,"
                            " version = version + 1, updated_at = ? WHERE id = ?",
                            (workflow.REWORK_DESIGN, store.now(), target_id))
                    else:
                        self.conn.execute(
                            "UPDATE works SET awaiting_human = 0, awaiting_reason = NULL,"
                            " version = version + 1, updated_at = ? WHERE id = ?",
                            (store.now(), target_id))
                    store.counter_reset(self.conn, "receipt_expires:%s" % target_id)
                else:
                    self.conn.execute(
                        "UPDATE works SET awaiting_human = 0, awaiting_reason = NULL,"
                        " rework_count = 0, version = version + 1, updated_at = ? WHERE id = ?",
                        (store.now(), target_id))
                    if action == "grant_more":
                        self.conn.execute(
                            "UPDATE works SET state = ?, updated_at = ? WHERE id = ?",
                            (workflow.REWORK_DESIGN, store.now(), target_id))
                # **人工放行 → 逾時連續計數歸零**（2026-12-14 DEC-032）：
                # 人已經看過一眼 → 給它一次全新的機會，不要立刻又被同一個門檻絆住。
                self._reset_stall_streak("work", target_id)
                store.record_decision(self.conn, uuid.uuid4().hex[:12],
                                      "awaiting.%s" % action, target_id=target_id,
                                      detail={"reason": reason,
                                              "awaiting_reason": reason_code})
                # **人的裁決留下 journal 痕跡**（2026-12-15 DEC-038）：
                # `decisions` 有一筆，但沒有 actor → 沒辦法區分「人裁的」與「代理裁的」。
                # 這裡補一筆 actor='human' 的 journal，里程碑／專案層就認它。
                store.journal(self.conn, "work.awaiting_resolved", target_id,
                              actor="human",
                              detail={"action": action, "reason": reason,
                                      "awaiting_reason": reason_code})
                return {"ok": True, "data": {"target_id": target_id, "action": action}}
            issue = workflow.load_issue(self.conn, target_id)
            if issue is not None:
                issue_reason = issue.get("awaiting_reason") or ""
                self.conn.execute(
                    "UPDATE issues SET state = ?, return_count = 0, awaiting_human = 0,"
                    " awaiting_reason = NULL, version = version + 1, updated_at = ?"
                    " WHERE id = ?",
                    (workflow.ISSUE_CLOSED if action == "abort" else workflow.ISSUE_HANDLING,
                     store.now(), target_id))
                if issue_reason == "receipt_timeout":
                    # 同上：回執超時不是「退回達上限」，重置到期計數即可
                    # （ISSUE 狀態已回 handling；下一趟 `_dispatch_issues` 重派）。
                    store.counter_reset(self.conn, "receipt_expires:%s" % target_id)
                # 同上：人工放行 → 逾時連續計數歸零。
                self._reset_stall_streak("issue", target_id)
                store.record_decision(self.conn, uuid.uuid4().hex[:12],
                                      "awaiting.%s" % action, target_id=target_id,
                                      detail={"reason": reason,
                                              "awaiting_reason": issue_reason})
                return {"ok": True, "data": {"target_id": target_id, "action": action}}
        return {"ok": False, "code": "target.missing", "message": "找不到 %s" % target_id}

    # ------------------------------------------------------------ 門檻修訂

    def approve_threshold_revision(self, work_id: str, check_ids: List[str],
                                   reason: str, actor: str = "human") -> Dict[str, Any]:
        """**人核准**某一張單的驗收方式修訂（門檻放寬／required 改 false）。

        **這是「門檻不得降低」唯一的出路**（2026-11-30，補引擎缺口②）。
        規則本身是對的（防止 agent 自己把驗收標準放水），
        但有些門檻**結構性不可達**——實例：macOS TCC 擋掉 launchd agent 讀
        `~/Documents`，「launchd 常駐」這條門檻在這台機器**永遠過不了**。
        沒有這條路 → agent 不能改（規則擋）、不改又過不了（門檻擋）→ 單子僵住。

        **只有人走這條路**（CLI `fbf.py threshold approve`）：
        agent 不能自己核准自己要的放寬，否則規則形同虛設。

        **一次核准只對一次修訂有效**（用掉就記 `used_at`）
        → 下一次再放寬同一條門檻，還要人再核准一次。
        """
        work = workflow.load_work(self.conn, work_id)
        if work is None:
            return {"ok": False, "code": "work.missing",
                    "message": "找不到工單 %s" % work_id}
        if not (reason or "").strip():
            return {"ok": False, "code": "reason.missing",
                    "message": "要寫原因：這條門檻為什麼在這個環境結構上不可達"}
        checks = workflow.current_checks(self.conn, work_id)
        wanted = [str(c).strip() for c in (check_ids or []) if str(c).strip()]
        if not wanted:
            return {"ok": False, "code": "check.missing",
                    "message": "要指定核准哪幾條 check（--check AC-01）"}
        unknown = [c for c in wanted if c not in checks]
        if unknown:
            return {"ok": False, "code": "check.missing",
                    "message": "這張單沒有這些 check：%s（現有：%s）"
                               % ("、".join(unknown),
                                  "、".join(sorted(checks)) or "無")}
        with store.tx(self.conn):
            existing = workflow.threshold_approvals(self.conn, work_id)
            approved: List[str] = []
            for check_id in wanted:
                if check_id in existing:
                    approved.append(check_id)      # 已有未用掉的核准 → 不疊加
                    continue
                approval_id = store.next_id(self.conn, "threshold_approvals", "TA", 3)
                self.conn.execute(
                    "INSERT INTO threshold_approvals(id, work_id, check_id, reason,"
                    " approved_by, created_at) VALUES (?,?,?,?,?,?)",
                    (approval_id, work_id, check_id, reason.strip(), actor, store.now()))
                store.journal(self.conn, "threshold.approve", work_id, actor=actor,
                              detail={"check_id": check_id, "reason": reason.strip(),
                                      "approval_id": approval_id})
                approved.append(check_id)
        return {"ok": True,
                "data": {"work_id": work_id, "approved": approved,
                         "note": "核准只對**下一次**修訂有效；用掉就要再核准。"}}

    # ------------------------------------------------ 探路層：地圖棒（§3.5／§3.6）

    def _open_maps_for_needs_map(self) -> None:
        """**訪談說要地圖 → 建地圖**（規格 §3.5a 觸發）。

        - 訪談交件裡 `needs_map=true` → 引擎建地圖（`status='charting'`），
          需求掛上 `map_id` → 下一趟 tick 派畫地圖棒。
        - **一場訪談一張地圖**：被同一場訪談涵蓋的需求共用一張地圖
          （訪談紀錄一樣 → 同一趟旅程）。
        - **被放棄過的需求不再重開**（journal 的 `map.abandoned` 是記錄）。
        """
        rows = self.conn.execute(
            "SELECT id, text, interview FROM requirements"
            " WHERE interview IS NOT NULL AND COALESCE(map_id,'') = ''"
            " ORDER BY id").fetchall()
        if not rows:
            return
        abandoned = _abandoned_requirement_ids(self.conn)
        groups: Dict[str, List[Any]] = {}
        for row in rows:
            if str(row["id"]) in abandoned:
                continue
            if not _interview_needs_map(row["interview"]):
                continue
            groups.setdefault(str(row["interview"]), []).append(row)
        for members in groups.values():
            with store.tx(self.conn):
                map_id = store.next_id(self.conn, "map", "MAP", 3)
                stamp = store.now()
                destination = _one_line_text(members[0]["text"] or "")
                self.conn.execute(
                    "INSERT INTO maps(id, destination, status, created_at, updated_at)"
                    " VALUES (?,?,?,?,?)",
                    (map_id, destination, "charting", stamp, stamp))
                requirement_ids: List[str] = []
                for row in members:
                    self.conn.execute(
                        "UPDATE requirements SET map_id = ? WHERE id = ?",
                        (map_id, row["id"]))
                    requirement_ids.append(str(row["id"]))
                store.journal(self.conn, "map.create", map_id,
                              detail={"requirements": requirement_ids,
                                      "destination": destination,
                                      "reason": "訪談交件宣告 needs_map=true"})

    def _dispatch_chart_map(self, report: Dict[str, Any]) -> None:
        """**派畫地圖棒**（規格 §3.5a）。

        守衛：還有一棒畫地圖在跑 → 不重派；沒有地圖在 `charting` → 不派；
        PLANNER 席位沒空閒 → 等下一趟。
        """
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_CHART_MAP,)).fetchone()["n"]:
            return
        row = self.conn.execute(
            "SELECT * FROM maps WHERE status = 'charting' ORDER BY created_at, id"
            " LIMIT 1").fetchone()
        if row is None:
            return
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return
        map_id = str(row["id"])
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_CHART_MAP,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            text = prompts.render_chart_map_prompt(
                task_id, map_id, str(row["destination"] or ""), self.root)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", task_id, text)
            store.journal(self.conn, "map.chart.dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"map_id": map_id, "task_id": task_id})
        report["dispatched"].append({"chart_map": task_id, "task": task_id})

    def complete_chart_map(self, task_id: str, session_id: str,
                           chart: Any) -> Dict[str, Any]:
        """**畫地圖交件**（規格 §3.5a）。

        守衛（照規格逐條寫死）：
        1. 畫圖棒**不准解決任何票** → `map.chart_resolves_ticket`。
        2. **無迷霧不建地圖**（`fog` 空且票不超過 3 張）→ `map.no_fog`。
        3. `blocked_by` 指向同批不存在的暫時編號 → `map.block_unknown`。
        4. 票互相擋成環 → `map.block_cycle`（拓撲排序判法同 2.1b）。
        5. 迷霧描述同時含問號與選項字樣 → `map.fog_too_sharp`。

        通過 → 地圖 `status='walking'`，迷霧與票落表，journal 記 `map.charted`。
        """
        task = self.conn.execute(
            "SELECT status FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
            (task_id, workflow.STAGE_CHART_MAP, session_id)).fetchone()
        if task is None or task["status"] not in ("open", "done"):
            raise ValueError("找不到此 session 的畫地圖任務")
        if task["status"] == "done":
            return {"task_id": task_id, "status": "done"}
        map_id = _journal_field(self.conn, "map.chart.dispatch", task_id, "map_id")
        if not map_id:
            raise ValueError("找不到這一棒對應的地圖")
        payload = chart if isinstance(chart, dict) else {}
        destination = str(payload.get("destination") or "").strip()
        notes = str(payload.get("notes") or "").strip()
        fog = _fog_descriptions(payload.get("fog"))
        tickets = [item for item in (payload.get("tickets") or [])
                   if isinstance(item, dict)]
        skipped = [item for item in (payload.get("out_of_scope") or [])
                   if isinstance(item, dict)]

        # (1) 畫圖棒不准解決任何票。
        for item in tickets:
            if str(item.get("answer") or "").strip() or \
                    str(item.get("status") or "") == "resolved":
                raise workflow.GuardRejection(
                    workflow.GAP_MAP_CHART_RESOLVES_TICKET,
                    "`%s`：畫地圖棒**不准解決任何票**——交件裡的票帶了 "
                    "`answer` 或 `status='resolved'`。把那些拿掉"
                    "（票開出來就是待處理，答案留給解票那一棒寫）。"
                    % workflow.GAP_MAP_CHART_RESOLVES_TICKET,
                    field="tickets", map_id=map_id)
        # (2) 無迷霧不建地圖。
        if not fog and len(tickets) <= MAP_NO_FOG_MAX_TICKETS:
            raise workflow.GuardRejection(
                workflow.GAP_MAP_NO_FOG,
                "`%s`：**沒有迷霧就不要建地圖**——`fog` 是空的、票也不超過 %d 張，"
                "那條路**直接拆單**就好。要嘛寫出至少一筆迷霧，"
                "要嘛開出超過 %d 張票。"
                % (workflow.GAP_MAP_NO_FOG, MAP_NO_FOG_MAX_TICKETS,
                   MAP_NO_FOG_MAX_TICKETS),
                field="fog", map_id=map_id, tickets=len(tickets))
        # (3) `blocked_by` 指向同批不存在的暫時編號。
        blockers = _resolve_temp_blockers(tickets)
        unknown = [ref for item in blockers for ref in item if ref[1] is None]
        if unknown:
            raise workflow.GuardRejection(
                workflow.GAP_MAP_BLOCK_UNKNOWN,
                "`%s`：票的 `blocked_by` 指向**同一份交件裡不存在的暫時編號**"
                "（%s）。`blocked_by` 只能填這批票裡真的有的那一張"
                "（用它的 `id`，或它在 `tickets` 陣列裡的序號）；"
                "沒有前置就填 `[]`。"
                % (workflow.GAP_MAP_BLOCK_UNKNOWN,
                   "、".join(ref[0] for ref in unknown)),
                field="tickets", map_id=map_id,
                unknown=[ref[0] for ref in unknown])
        # (4) 票互相擋成環（拓撲排序判法同 2.1b）。
        cycle_nodes = _has_block_cycle(tickets, blockers)
        if cycle_nodes:
            raise workflow.GuardRejection(
                workflow.GAP_MAP_BLOCK_CYCLE,
                "`%s`：票互相擋**成環**了（%s）——**先答的那張不能被後答的那張擋**。"
                "請把 `blocked_by` 改成沒有環的順序。"
                % (workflow.GAP_MAP_BLOCK_CYCLE, "、".join(cycle_nodes)),
                field="tickets", map_id=map_id, cycle=cycle_nodes)
        # (5) 迷霧描述講得太鋒利（文字啟發式，會誤判）。
        for description in fog:
            if _fog_too_sharp(description):
                raise workflow.GuardRejection(
                    workflow.GAP_MAP_FOG_TOO_SHARP,
                    "`%s`：這條迷霧**講得太鋒利**了（描述裡同時有問號與選項字樣："
                    "「%s」）→ 那已經是一個要人拍板的問題，不該留著當迷霧。"
                    "**開成決策票**，或把描述改寫成不含問號、"
                    "不含「還是」／「或」的一句陳述。"
                    % (workflow.GAP_MAP_FOG_TOO_SHARP, description),
                    field="fog", map_id=map_id, description=description)

        with store.tx(self.conn):
            stamp = store.now()
            row = self.conn.execute(
                "SELECT destination FROM maps WHERE id = ?", (map_id,)).fetchone()
            kept_destination = destination or str(
                (row["destination"] if row else "") or "")
            self.conn.execute(
                "UPDATE maps SET status = 'walking', destination = ?, notes = ?,"
                " updated_at = ? WHERE id = ?",
                (kept_destination, notes, stamp, map_id))
            for description in fog:
                self.conn.execute(
                    "INSERT INTO fog_items(map_id, description, status,"
                    " created_at, updated_at) VALUES (?,?,?,?,?)",
                    (map_id, description, "fog", stamp, stamp))
            ticket_ids: List[str] = []
            for item in tickets:
                ticket_type = str(item.get("type") or "").strip()
                if ticket_type not in TICKET_TYPES:
                    raise ValueError(
                        "決策票型別不對（%s）——只能是：%s。"
                        % (ticket_type or "（空）", "／".join(TICKET_TYPES)))
                title = str(item.get("title") or "").strip()
                question = str(item.get("question") or "").strip()
                if not title:
                    raise ValueError("決策票要有一個給人看的標題——`title` 不能空白。")
                if not question:
                    raise ValueError(
                        "決策票要寫清楚**要解決的問題**——`question` 不能空白。")
                ticket_id = store.next_id(self.conn, "ticket", "DT", 3)
                self.conn.execute(
                    "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                    " status, assets, created_at, updated_at)"
                    " VALUES (?,?,?,?,?, 'open', '[]', ?, ?)",
                    (ticket_id, map_id, ticket_type, title, question, stamp, stamp))
                ticket_ids.append(ticket_id)
                store.journal(self.conn, "ticket.create", ticket_id,
                              detail={"map_id": map_id, "type": ticket_type,
                                      "title": title, "question": question,
                                      "source": "chart_map"})
            # **依賴關係**（第二輪）：先全部開完票再落 `ticket_blocks`——
            # 票可以擋住**後面**才開的那一張（沒有成環就准）。
            for index, _item in enumerate(tickets):
                for _ref, target in blockers[index]:
                    if target is None:
                        continue
                    self.conn.execute(
                        "INSERT INTO ticket_blocks(ticket_id, blocked_by) VALUES (?,?)",
                        (ticket_ids[index], ticket_ids[target]))
            for item in skipped:
                self.conn.execute(
                    "INSERT INTO fog_items(map_id, description, status, reason,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                    (map_id, str(item.get("description") or "").strip(),
                     "out_of_scope", str(item.get("reason") or "").strip(),
                     stamp, stamp))
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "map.charted", task_id,
                          session_id=session_id,
                          detail={"map_id": map_id, "destination": kept_destination,
                                  "fog": fog, "tickets": ticket_ids,
                                  "out_of_scope": [str(item.get("description") or "")
                                                   for item in skipped]})
        return {"task_id": task_id, "map_id": map_id, "status": "walking",
                "fog": len(fog), "tickets": ticket_ids}

    def _dispatch_map_frontier(self, report: Dict[str, Any]) -> None:
        """**前線派工**（規格 §3.5b）。

        每趟 tick：規劃者席位空著、且有地圖前線非空 → 派一棒處理**前線第一張票**
        （依 3.4a 排序）。

        - **查資料票派給思考者**（可並行）；**訪談／原型票派規劃者**。
        - **手工準備票不派給任何代理**（改列入狀態查詢的待人事項）。
        - **節流**：同一張地圖同時最多一棒訪談或原型票在跑（查資料票不限）。
        """
        rows = self.conn.execute(
            "SELECT * FROM maps WHERE status = 'walking' ORDER BY created_at, id"
        ).fetchall()
        for row in rows:
            map_id = str(row["id"])
            inflight = _map_ticket_tasks(self.conn, map_id)
            busy_ids = {item["ticket_id"] for item in inflight}
            # 節流：同一張地圖同時最多一棒訪談或原型票在跑。
            if any(item["type"] in ("grilling", "prototype") for item in inflight):
                continue
            target: Optional[Dict[str, Any]] = None
            for ticket in ticket_frontier(self.conn, map_id):
                ticket_id = str(ticket["id"])
                if ticket_id in busy_ids:
                    continue
                if str(ticket["type"] or "") == "task":
                    continue        # 手工準備票不派給任何代理
                target = dict(ticket)
                break
            if target is None:
                continue
            ticket_type = str(target["type"] or "")
            role = "THINKER" if ticket_type == "research" else "PLANNER"
            assigned = self._pick_free_session(role)
            if assigned is None:
                continue
            with store.tx(self.conn):
                task_id = store.next_id(self.conn, "tasks", "T", 6)
                self.conn.execute(
                    store.SQL_TASK_INSERT_WORK_ONLY,
                    (task_id, None, STAGE_TICKET,
                     assigned["session_id"], role, store.now(), store.now()))
                text = _map_ticket_prompt_text(
                    task_id, map_id, str(row["destination"] or ""), target,
                    _map_settled_decisions(self.conn, map_id),
                    _map_fog_rows(self.conn, map_id), role)
                self._enqueue_outbox(self.conn, task_id, "dispatch",
                                     assigned["session_id"], role, task_id, text)
                store.journal(self.conn, "map.ticket.dispatch", task_id,
                              session_id=assigned["session_id"],
                              detail={"map_id": map_id, "task_id": task_id,
                                      "ticket_id": str(target["id"]),
                                      "ticket_type": ticket_type})
            report["dispatched"].append({"map_ticket": task_id, "task": task_id})

    def _dispatch_rechart(self, report: Dict[str, Any]) -> None:
        """**派畢業迷霧棒**（規格 §3.5c）。

        觸發：前線空、但迷霧非空（`status='fog'` 的筆數大於 0）。
        **畢業不出來**（連續 2 次交完迷霧還在、前線還空）→ 停派，列入狀態警告
        `map_stalled`，等人裁決。
        """
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_RECHART,)).fetchone()["n"]:
            return
        rows = self.conn.execute(
            "SELECT * FROM maps WHERE status = 'walking' ORDER BY created_at, id"
        ).fetchall()
        for row in rows:
            map_id = str(row["id"])
            if ticket_frontier(self.conn, map_id):
                continue        # 前線還有票 → 不用畢業迷霧
            fog_rows = _map_fog_rows(self.conn, map_id)
            if not fog_rows:
                continue
            if _map_is_stalled(self.conn, map_id):
                _note_map_stalled(self.conn, map_id)
                continue
            assigned = self._pick_free_session("PLANNER")
            if assigned is None:
                return
            with store.tx(self.conn):
                task_id = store.next_id(self.conn, "tasks", "T", 6)
                self.conn.execute(
                    store.SQL_TASK_INSERT_WORK_ONLY,
                    (task_id, None, workflow.STAGE_RECHART,
                     assigned["session_id"], "PLANNER", store.now(), store.now()))
                text = prompts.render_rechart_prompt(
                    task_id, map_id, str(row["destination"] or ""), fog_rows, self.root)
                self._enqueue_outbox(self.conn, task_id, "dispatch",
                                     assigned["session_id"], "PLANNER", task_id, text)
                store.journal(self.conn, "map.rechart.dispatch", task_id,
                              session_id=assigned["session_id"],
                              detail={"map_id": map_id, "task_id": task_id})
            report["dispatched"].append({"rechart": task_id, "task": task_id})

    def complete_rechart(self, task_id: str, session_id: str,
                         payload: Any) -> Dict[str, Any]:
        """**畢業迷霧交件**（規格 §3.5c）。

        交件內容：`graduate`（迷霧編號＋新票定義）／`out_of_scope`（迷霧編號＋理由）／
        `still_fog`（迷霧編號＋一句為什麼還講不鋒利）。

        守衛：三個陣列合起來**必須涵蓋全部** `status='fog'` 的迷霧 →
        漏一筆退件 `map.fog_unaccounted`。
        """
        task = self.conn.execute(
            "SELECT status FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
            (task_id, workflow.STAGE_RECHART, session_id)).fetchone()
        if task is None or task["status"] not in ("open", "done"):
            raise ValueError("找不到此 session 的畢業迷霧任務")
        if task["status"] == "done":
            return {"task_id": task_id, "status": "done"}
        map_id = _journal_field(self.conn, "map.rechart.dispatch", task_id, "map_id")
        if not map_id:
            raise ValueError("找不到這一棒對應的地圖")
        body = payload if isinstance(payload, dict) else {}
        graduate = [item for item in (body.get("graduate") or [])
                    if isinstance(item, dict)]
        skipped = [item for item in (body.get("out_of_scope") or [])
                   if isinstance(item, dict)]
        still = [item for item in (body.get("still_fog") or [])
                 if isinstance(item, dict)]
        fog_rows = _map_fog_rows(self.conn, map_id)
        fog_ids = [int(item["id"]) for item in fog_rows]
        buckets = (("graduate", graduate), ("out_of_scope", skipped),
                   ("still_fog", still))
        covered: Dict[int, str] = {}
        for name, items in buckets:
            for item in items:
                fog_id = _fog_ref(item)
                if fog_id is None or fog_id not in fog_ids:
                    raise ValueError(
                        "`%s` 裡的迷霧編號 %s 不存在（或已經不是迷霧中了）——"
                        "只列這一張地圖上還在迷霧中的項目。"
                        % (name, item.get("fog_id", item.get("id"))))
                if fog_id in covered:
                    raise ValueError(
                        "迷霧 #%d 在 `%s` 跟 `%s` 裡各出現一次——"
                        "同一筆迷霧只能有一個去向。"
                        % (fog_id, covered[fog_id], name))
                covered[fog_id] = name
        missing = [fog_id for fog_id in fog_ids if fog_id not in covered]
        if missing:
            raise workflow.GuardRejection(
                workflow.GAP_MAP_FOG_UNACCOUNTED,
                "`%s`：三個陣列合起來**沒有涵蓋全部迷霧**——漏了 %s。"
                "每一筆還在迷霧中的項目都要有去向（畢業成票／確定不做／"
                "還是不鋒利），漏的補上再交。"
                % (workflow.GAP_MAP_FOG_UNACCOUNTED,
                   "、".join("#%d" % fog_id for fog_id in missing)),
                field="fog", map_id=map_id, missing=missing)
        with store.tx(self.conn):
            stamp = store.now()
            graduated: List[str] = []
            for item in graduate:
                fog_id = int(_fog_ref(item))
                ticket_type = str(item.get("type") or "").strip()
                if ticket_type not in TICKET_TYPES:
                    raise ValueError(
                        "決策票型別不對（%s）——只能是：%s。"
                        % (ticket_type or "（空）", "／".join(TICKET_TYPES)))
                title = str(item.get("title") or "").strip()
                question = str(item.get("question") or "").strip()
                if not title:
                    raise ValueError("決策票要有一個給人看的標題——`title` 不能空白。")
                if not question:
                    raise ValueError(
                        "決策票要寫清楚**要解決的問題**——`question` 不能空白。")
                ticket_id = store.next_id(self.conn, "ticket", "DT", 3)
                self.conn.execute(
                    "INSERT INTO decision_tickets(id, map_id, type, title, question,"
                    " status, assets, created_at, updated_at)"
                    " VALUES (?,?,?,?,?, 'open', '[]', ?, ?)",
                    (ticket_id, map_id, ticket_type, title, question, stamp, stamp))
                self.conn.execute(
                    "UPDATE fog_items SET status = 'graduated',"
                    " graduated_to_ticket_id = ?, updated_at = ? WHERE id = ?",
                    (ticket_id, stamp, fog_id))
                graduated.append(ticket_id)
                store.journal(self.conn, "ticket.create", ticket_id,
                              detail={"map_id": map_id, "type": ticket_type,
                                      "title": title, "question": question,
                                      "source": "rechart", "fog_id": fog_id})
            for item in skipped:
                fog_id = int(_fog_ref(item))
                self.conn.execute(
                    "UPDATE fog_items SET status = 'out_of_scope', reason = ?,"
                    " updated_at = ? WHERE id = ?",
                    (str(item.get("reason") or "").strip(), stamp, fog_id))
            for item in still:
                fog_id = int(_fog_ref(item))
                self.conn.execute(
                    "UPDATE fog_items SET reason = ?, updated_at = ? WHERE id = ?",
                    (str(item.get("reason") or "").strip(), stamp, fog_id))
            fog_after = int(self.conn.execute(
                "SELECT COUNT(*) AS n FROM fog_items WHERE map_id = ? AND status = 'fog'",
                (map_id,)).fetchone()["n"] or 0)
            frontier_after = len(ticket_frontier(self.conn, map_id))
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "map.recharted", task_id,
                          session_id=session_id,
                          detail={"map_id": map_id, "graduated": graduated,
                                  "out_of_scope": [int(_fog_ref(item))
                                                   for item in skipped],
                                  "still_fog": [int(_fog_ref(item))
                                                for item in still],
                                  "fog_after": fog_after,
                                  "frontier_after": frontier_after,
                                  "stalled": bool(fog_after > 0
                                                  and frontier_after == 0)})
        return {"task_id": task_id, "map_id": map_id, "graduated": graduated,
                "fog_after": fog_after, "frontier_after": frontier_after}

    def _auto_clear_maps(self) -> List[str]:
        """**地圖清空**（規格 §3.6a）。

        清空定義寫死：前線空、迷霧空（`status='fog'` 筆數為 0）、
        且沒有 `open` 或 `claimed` 的票。三者全成立 → `status='cleared'`，
        journal 記 `map.cleared`。

        **只清 `walking` 的地圖**：`charting`（還沒畫圖）的前線與迷霧本來就是空的，
        拿去清等於「沒畫圖就完成」——那不是清空，是跳過。
        """
        cleared: List[str] = []
        rows = self.conn.execute(
            "SELECT id FROM maps WHERE status = 'walking' ORDER BY created_at, id"
        ).fetchall()
        for row in rows:
            map_id = str(row["id"])
            if ticket_frontier(self.conn, map_id):
                continue
            fog = int(self.conn.execute(
                "SELECT COUNT(*) AS n FROM fog_items WHERE map_id = ? AND status = 'fog'",
                (map_id,)).fetchone()["n"] or 0)
            if fog:
                continue
            pending = int(self.conn.execute(
                "SELECT COUNT(*) AS n FROM decision_tickets WHERE map_id = ?"
                " AND status IN ('open','claimed')",
                (map_id,)).fetchone()["n"] or 0)
            if pending:
                continue
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE maps SET status = 'cleared', updated_at = ? WHERE id = ?",
                    (store.now(), map_id))
                store.journal(self.conn, "map.cleared", map_id,
                              detail={"map_id": map_id,
                                      "note": "前線空、迷霧空、沒有未結票"})
            cleared.append(map_id)
        return cleared

    def _map_blocked_requirements(self, requirement_ids: List[str]) -> List[str]:
        """**被地圖擋住的需求**（規格 §3.6a）：掛了地圖、地圖還沒 `cleared`。"""
        blocked: List[str] = []
        for rid in requirement_ids:
            row = self.conn.execute(
                "SELECT map_id FROM requirements WHERE id = ?", (rid,)).fetchone()
            if row is None:
                continue
            map_id = str(row["map_id"] or "")
            if not map_id:
                continue
            map_row = self.conn.execute(
                "SELECT status FROM maps WHERE id = ?", (map_id,)).fetchone()
            if map_row is None:
                continue
            if str(map_row["status"] or "") != "cleared":
                blocked.append(rid)
        return blocked

    def _decompose_map_context(self, requirement_ids: List[str]) -> List[Dict[str, Any]]:
        """**拆單要帶的地圖成果**（規格 §3.6a）：目的地、已定決策全文、確定不做。"""
        map_ids: List[str] = []
        for rid in requirement_ids:
            row = self.conn.execute(
                "SELECT map_id FROM requirements WHERE id = ?", (rid,)).fetchone()
            if row is None:
                continue
            map_id = str(row["map_id"] or "")
            if map_id and map_id not in map_ids:
                map_ids.append(map_id)
        context: List[Dict[str, Any]] = []
        for map_id in map_ids:
            row = self.conn.execute(
                "SELECT * FROM maps WHERE id = ?", (map_id,)).fetchone()
            if row is None or str(row["status"] or "") != "cleared":
                continue
            context.append({
                "id": map_id,
                "destination": str(row["destination"] or ""),
                "decisions": _map_settled_decisions(self.conn, map_id),
                "out_of_scope": [
                    {"description": str(item["description"] or ""),
                     "reason": str(item["reason"] or "")}
                    for item in self.conn.execute(
                        "SELECT description, reason FROM fog_items WHERE map_id = ?"
                        " AND status = 'out_of_scope' ORDER BY id",
                        (map_id,)).fetchall()],
            })
        return context

    # ------------------------------------------- 邊做邊改：重規劃棒（規格 §4.2）

    def _replan_baseline_seq(self) -> int:
        """**上一棒重規劃的 journal 序號**（`replan.done` 最近一筆）。

        節流計數的起算點：**用 journal 的序號而不是時間戳**——
        時間戳只有秒級，同一秒裡發生的先後會分不出來。
        """
        row = self.conn.execute(
            "SELECT seq FROM journal WHERE op = 'replan.done' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return int(row["seq"]) if row else 0

    def _replan_baseline_ts(self) -> str:
        """**上一棒重規劃的時間**（`replan.done` 最近一筆的時間戳）。"""
        row = self.conn.execute(
            "SELECT ts FROM journal WHERE op = 'replan.done' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return str(row["ts"] or "") if row else ""

    def _closed_works_since_replan(self) -> List[str]:
        """**距離上一棒重規劃之後結案的工單**（節流計數的來源）。

        計數方式（規格 §4.2a）：查 journal 的 `work.advance`（`to='closed'`），
        只算**上一棒重規劃之後**的那些。
        """
        rows = self.conn.execute(
            "SELECT target_id FROM journal WHERE op = 'work.advance' AND seq > ?"
            " AND json_extract(detail, '$.to') = ? ORDER BY seq",
            (self._replan_baseline_seq(), workflow.CLOSED)).fetchall()
        return [str(row["target_id"] or "") for row in rows]

    def _milestones_done_since_replan(self) -> List[str]:
        """**距離上一棒重規劃之後完成的里程碑**（不受節流限制的觸發來源）。

        「完成」＝里程碑的狀態是 `done`（`apply_milestone_review` 的 `continue` 動作）。
        **自動收掉的空段不算**（`milestone.void` 記在 journal）——
        那不是「完成」，是「本來就沒有內容」。
        """
        rows = self.conn.execute(
            "SELECT id FROM milestones WHERE state = ? AND updated_at > ? ORDER BY id",
            (workflow.MS_DONE, self._replan_baseline_ts())).fetchall()
        done = []
        for row in rows:
            milestone_id = str(row["id"] or "")
            voided = self.conn.execute(
                "SELECT 1 FROM journal WHERE op = 'milestone.void' AND target_id = ?"
                " LIMIT 1", (milestone_id,)).fetchone()
            if voided is not None:
                continue
            done.append(milestone_id)
        return done

    def _backlog_works(self) -> List[Dict[str, Any]]:
        """**還在待辦的工單**（沒被取代、也沒被取消）。"""
        rows = self.conn.execute(
            "SELECT id, title, depends_on, superseded_by FROM works WHERE state = ?"
            " ORDER BY created_at, id", (workflow.BACKLOG,)).fetchall()
        works = []
        for row in rows:
            if _work_is_superseded(row):
                continue
            try:
                dependencies = json.loads(str(row["depends_on"] or "[]"))
            except (TypeError, ValueError):
                dependencies = []
            if not isinstance(dependencies, list):
                dependencies = []
            works.append({"id": str(row["id"]), "title": str(row["title"] or ""),
                          "depends_on": [str(item) for item in dependencies]})
        return works

    def _work_result_summary(self, work_id: str) -> str:
        """**這張工單的驗收結果摘要**（重規劃提示詞用）。

        取 `results` 表**最新一輪**的結果分布（PASS／FAIL／…）。
        沒有驗收紀錄 → 回空字串（提示詞就不寫這一段）。
        """
        rows = self.conn.execute(
            "SELECT round, status FROM results WHERE work_id = ?"
            " ORDER BY round DESC, check_id", (work_id,)).fetchall()
        if not rows:
            return ""
        top = int(rows[0]["round"])
        counts: Dict[str, int] = {}
        for row in rows:
            if int(row["round"]) != top:
                continue
            status = str(row["status"] or "").strip() or "?"
            counts[status] = counts.get(status, 0) + 1
        return "、".join("%s %d" % (status, counts[status])
                         for status in sorted(counts))

    def _replan_closed_summaries(self, work_ids: List[str]) -> List[Dict[str, Any]]:
        """**剛結案的工單摘要**（編號、標題、驗收結果）。"""
        summaries = []
        for work_id in work_ids:
            row = self.conn.execute(
                "SELECT id, title FROM works WHERE id = ?", (work_id,)).fetchone()
            if row is None:
                continue
            summaries.append({"id": str(row["id"]), "title": str(row["title"] or ""),
                              "summary": self._work_result_summary(work_id)})
        return summaries

    def _replan_fog_rows(self) -> List[Dict[str, Any]]:
        """**還沒清空的地圖上、還在迷霧中的項目**（重規劃提示詞用）。"""
        rows = self.conn.execute(
            "SELECT id FROM maps WHERE status IN ('charting', 'walking')"
            " ORDER BY created_at, id").fetchall()
        fog: List[Dict[str, Any]] = []
        for row in rows:
            map_id = str(row["id"])
            fog.extend({"map_id": map_id, "id": item.get("id"),
                        "description": item.get("description") or ""}
                       for item in _map_fog_rows(self.conn, map_id))
        return fog

    def _detect_input_drops(self, report: Dict[str, Any]) -> None:
        """**投放偵測**（規格 5.4b）：檔案放好了 → 手工準備票自動解決。

        **規格寫死的邏輯**：掃全部 `type='task'`、`status='open'`、
        `input_path` 非空的票；檢查專案根目錄下該路徑的檔案**存在且大小大於 0**
        → 自動把票標 `resolved`，`answer` 寫「偵測到投放檔案：路徑、大小、時間」，
        `resolved_at` 寫現在，`journal` 記 `ticket.input_detected`。

        **不要讀檔案內容、不要解析格式**——只看存在與大小。
        """
        rows = self.conn.execute(
            "SELECT id, input_path FROM decision_tickets"
            " WHERE type = 'task' AND status = 'open'"
            " AND input_path IS NOT NULL AND input_path <> ''"
            " ORDER BY id").fetchall()
        for row in rows:
            rel = str(row["input_path"] or "").strip()
            full = _project_file(self.root, rel)
            if full is None or not os.path.isfile(full):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if size <= 0:
                continue           # **空檔案不算投放**（還在寫呢）
            stamp = store.now()
            answer = "偵測到投放檔案：%s、%d bytes、%s" % (rel, size, stamp)
            with store.tx(self.conn):
                self.conn.execute(
                    "UPDATE decision_tickets SET status = 'resolved', answer = ?,"
                    " resolved_at = ?, updated_at = ?"
                    " WHERE id = ? AND status = 'open'",
                    (answer, stamp, stamp, row["id"]))
                store.journal(self.conn, "ticket.input_detected", row["id"],
                              detail={"input_path": rel, "size": size,
                                      "detected_at": stamp})
            report["applied"].append({"ticket_input_detected": row["id"],
                                      "input_path": rel, "size": size})

    def _reverify_done_pairs(self) -> Set[Tuple[str, str]]:
        """**已經補驗過的（工單, 票）**——同一組不重複派（journal 記錄）。"""
        rows = self.conn.execute(
            "SELECT target_id, detail FROM journal WHERE op = 'reverify.done'"
        ).fetchall()
        done: Set[Tuple[str, str]] = set()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict):
                continue
            work_id = str(row["target_id"] or "")
            for ticket_id in (detail.get("ticket_ids") or []):
                done.add((work_id, str(ticket_id)))
        return done

    def _work_needs_reverify(self, work_id: str) -> bool:
        """**這張單要不要補驗**（規格 5.4c）。

        「引用它的條款若所屬工單**已結案或驗收已完成**」——
        工單還在施工中的話，正常那棒 verify 會用到那份資料 → 不必補驗。
        """
        row = self.conn.execute(
            "SELECT state FROM works WHERE id = ?", (work_id,)).fetchone()
        if row is None:
            return False
        state = str(row["state"] or "")
        if state in (workflow.CLOSED, workflow.ADJUDICATE):
            return True
        # **驗收已完成**＝這張單已經有驗收結果（verify 一輪寫完才會有）。
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM results WHERE work_id = ?",
            (work_id,)).fetchone()["n"]
        return int(count or 0) > 0

    def _reverify_candidates(self) -> List[Dict[str, Any]]:
        """**要補驗的（工單 × 票 × 條款）**——規格 5.4c 的觸發條件。

        1. 手工準備票（`type='task'`）**已解決**；
        2. 條款引用了這張票（`checks.input_ticket_id`）；
        3. 條款所屬工單**已結案或驗收已完成**；
        4. 這組（工單, 票）還沒補驗過。
        """
        rows = self.conn.execute(
            "SELECT c.work_id AS work_id, c.id AS check_id,"
            " c.input_ticket_id AS ticket_id"
            " FROM checks c JOIN decision_tickets t ON t.id = c.input_ticket_id"
            " WHERE t.type = 'task' AND t.status = 'resolved'"
            " AND COALESCE(c.input_ticket_id, '') <> ''"
            " ORDER BY c.work_id, t.id, c.id").fetchall()
        done = self._reverify_done_pairs()
        grouped: Dict[Tuple[str, str], List[str]] = {}
        for row in rows:
            work_id = str(row["work_id"] or "")
            ticket_id = str(row["ticket_id"] or "")
            if not work_id or not ticket_id:
                continue
            if (work_id, ticket_id) in done:
                continue
            if not self._work_needs_reverify(work_id):
                continue
            grouped.setdefault((work_id, ticket_id), []).append(str(row["check_id"]))
        return [{"work_id": work, "ticket_id": ticket, "check_ids": checks}
                for (work, ticket), checks in sorted(grouped.items())]

    def _reverify_rows(self, work_id: str, ticket_id: str,
                       check_ids: List[str]) -> List[Dict[str, Any]]:
        """**補驗要帶的條款**（條款定義 ＋ 原驗收結果）。"""
        checks = workflow.current_checks(self.conn, work_id)
        previous = workflow.results_for(self.conn, work_id)
        rows: List[Dict[str, Any]] = []
        for check_id in check_ids:
            check = checks.get(check_id) or {}
            old = previous.get(check_id) or {}
            rows.append({
                "id": check_id,
                "method": check.get("method") or "",
                "scope": check.get("scope") or "",
                "threshold": check.get("threshold") or "",
                "evidence": check.get("evidence") or "",
                "previous_status": old.get("status") or "",
                "previous_reason": old.get("reason") or "",
            })
        return rows

    def _dispatch_reverify(self, report: Dict[str, Any]) -> None:
        """**派補驗棒**（規格 5.4c）。

        **觸發**：手工準備票解決（資料投放到位）→ 引用它的條款若所屬工單
        已結案或驗收已完成 → 派這棒給**思考者**，用資料把那些條款重跑一次。

        **不重開已結案的工單**——這一棒是 task-only（有 task、沒有 work），
        結果寫回 `results` 表（新一輪），不合格則開問題單。
        """
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_REVERIFY,)).fetchone()["n"]:
            return
        candidates = self._reverify_candidates()
        if not candidates:
            return
        assigned = self._pick_free_session("THINKER")
        if assigned is None:
            return
        candidate = candidates[0]
        work_id = str(candidate["work_id"])
        ticket_id = str(candidate["ticket_id"])
        check_ids = list(candidate["check_ids"])
        ticket_row = self.conn.execute(
            "SELECT * FROM decision_tickets WHERE id = ?",
            (ticket_id,)).fetchone()
        ticket_data = dict(ticket_row) if ticket_row is not None else {}
        rows = self._reverify_rows(work_id, ticket_id, check_ids)
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_REVERIFY,
                 assigned["session_id"], "THINKER", store.now(), store.now()))
            text = prompts.render_reverify_prompt(
                task_id, work_id=work_id, ticket=ticket_data, checks=rows,
                project_root=self.root)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "THINKER", task_id, text)
            store.journal(self.conn, "reverify.dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"task_id": task_id, "work_id": work_id,
                                  "ticket_ids": [ticket_id],
                                  "check_ids": check_ids})
        report["dispatched"].append({"reverify": task_id, "task": task_id,
                                     "work": work_id})

    def complete_reverify(self, task_id: str, session_id: str,
                          payload: Any) -> Dict[str, Any]:
        """**補驗交件**（規格 5.4c）。

        - 交件形狀**沿用既有驗收結果回報路徑**：`results` 清單，
          每筆 `{id, status, reason, evidence}`（證據是單一物件
          `{path, size, sha256}`）。
        - 結果寫回 `results` 表，**輪次＝現有最大輪次加一**。
        - **不合格不重開已結案的工單** → 改開問題單（`issues` 表），
          `trigger_kind` 用既有值，由規劃者決定後續。
        """
        task = self.conn.execute(
            "SELECT status FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
            (task_id, workflow.STAGE_REVERIFY, session_id)).fetchone()
        if task is None or task["status"] not in ("open", "done"):
            raise ValueError("找不到此 session 的補驗任務")
        if task["status"] == "done":
            return {"task_id": task_id, "status": "done"}
        detail = _journal_detail(self.conn, "reverify.dispatch", task_id)
        work_id = str(detail.get("work_id") or "")
        check_ids = [str(item) for item in (detail.get("check_ids") or [])]
        ticket_ids = [str(item) for item in (detail.get("ticket_ids") or [])]
        if not work_id or not check_ids:
            raise ValueError("找不到這一棒對應的工單與條款")
        body = payload if isinstance(payload, dict) else {}
        raw_results = body.get("results")
        if not isinstance(raw_results, list) or not raw_results:
            raise workflow.GuardRejection(
                workflow.GAP_RESULT_MISSING,
                "`%s`：補驗要交 `results`——每條要補驗的條款都要有結果"
                "（`{\"id\": \"條款編號\", \"status\": \"PASS／FAIL／PARTIAL／NOT_RUN\","
                " \"reason\": \"為什麼\", \"evidence\": {...}}`）。"
                % workflow.GAP_RESULT_MISSING,
                field="results")
        gaps: List[str] = []
        prepared: List[Dict[str, Any]] = []
        for item in raw_results:
            data = item if isinstance(item, dict) else {}
            check_id = str(data.get("id") or "").strip()
            status = str(data.get("status") or "").strip().upper()
            reason = str(data.get("reason") or "").strip()
            if check_id not in check_ids:
                gaps.append(workflow.GAP_RESULT_MISSING)
                continue
            if status not in workflow.RESULT_STATUSES:
                gaps.append(workflow.GAP_RESULT_STATUS_INVALID)
            if not reason:
                gaps.append(workflow.GAP_RESULT_MISSING)
            prepared.append({"id": check_id, "status": status, "reason": reason,
                             "evidence": data.get("evidence")})
        # **逐條都要有結果**（規格 §5.4c：逐條用資料跑檢驗）——漏一條就退回。
        answered = {item["id"] for item in prepared}
        gaps.extend(workflow.GAP_RESULT_MISSING
                    for check_id in check_ids if check_id not in answered)
        if gaps:
            codes = sorted(set(gaps))
            raise workflow.GuardRejection(
                codes[0],
                "`%s`：補驗交件不合格——%s。"
                "要補驗的條款是：%s。"
                % (codes[0], "、".join(codes), "、".join(check_ids)),
                field="results")
        round_no = self._next_result_round(work_id)
        code = project.current_code(self.conn)
        failures: List[Dict[str, Any]] = []
        with store.tx(self.conn):
            for item in prepared:
                registered, evidence_gaps = workflow.register_evidence(
                    self.conn, self.root, [item.get("evidence")])
                if evidence_gaps or not registered:
                    raise workflow.GuardRejection(
                        workflow.GAP_RESULT_EVIDENCE_MISSING,
                        "`%s`：條款 %s 的證據不成立——"
                        "`evidence` 要是單一物件 {path, size, sha256}，"
                        "path 要是專案根內的相對路徑，而且大小與雜湊要跟現檔相符。"
                        % (workflow.GAP_RESULT_EVIDENCE_MISSING, item["id"]),
                        field="evidence", check_id=item["id"])
                self.conn.execute(
                    store.SQL_RESULT_UPSERT,
                    (work_id, item["id"], round_no, item["status"], item["reason"],
                     registered[0]["id"], code, store.now()))
                if item["status"] != workflow.PASS:
                    failures.append(item)
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "reverify.done", work_id,
                          session_id=session_id,
                          detail={"task_id": task_id, "ticket_ids": ticket_ids,
                                  "check_ids": check_ids, "round": round_no,
                                  "failed": [item["id"] for item in failures]})
            issue_id = ""
            if failures:
                # **不合格 → 開問題單**（不重開已結案的工單）。
                issue_id = self._create_reverify_issue(
                    work_id, failures, ticket_ids, round_no, session_id)
        return {"task_id": task_id, "status": "done", "work_id": work_id,
                "round": round_no, "results": len(prepared),
                "failed": [item["id"] for item in failures],
                "issue_id": issue_id}

    def _next_result_round(self, work_id: str) -> int:
        """**下一個輪次**＝這張單現有最大輪次加一（沒有結果就是 1）。"""
        row = self.conn.execute(
            "SELECT MAX(round) AS r FROM results WHERE work_id = ?",
            (work_id,)).fetchone()
        current = int(row["r"] or 0) if row else 0
        return current + 1

    def _create_reverify_issue(self, work_id: str, failures: List[Dict[str, Any]],
                               ticket_ids: List[str], round_no: int,
                               session_id: str) -> str:
        """**補驗不合格 → 開問題單**（規格 5.4c）。

        `trigger_kind` 用既有值 `needs_decision`（要裁決：開新工單或接受）。
        問題描述要寫明**哪條條款補驗失敗、證據在哪**。
        """
        details = []
        for item in failures:
            evidence = item.get("evidence") or {}
            path = str(evidence.get("path") or "") if isinstance(evidence, dict) else ""
            details.append("條款 %s：%s（證據：%s）"
                           % (item["id"], item["reason"] or "未寫理由",
                              path or "未附"))
        problem = ("補驗（第 %d 輪）不合格：%s。\n"
                   "手工準備票：%s。\n"
                   "**已結案的工單不重開**——由規劃者裁決（開新工單或接受）。"
                   % (round_no, "；".join(details),
                      "、".join(ticket_ids) or "（未填）"))
        return self.create_issue(
            work_id, session_id, "THINKER", "needs_decision", problem,
            "工單 %s 的驗收條款" % work_id,
            "用投放的資料重跑那些條款", "已結案的工單不能重開",
            "要開新工單還是自己接受？", "補驗不合格的條款全部改成 PASS")

    def _dispatch_replan(self, report: Dict[str, Any]) -> None:
        """**派重規劃棒**（規格 §4.2a）。

        **觸發條件全部成立才派**：
        1. 有工單結案（距離上一棒重規劃之後）或里程碑剛完成；
        2. 還有待辦工單（沒有待辦就沒東西可重排）；
        3. 規劃者席位空著（滿了 → 下一趟再派）；
        4. **節流**：距離上一棒重規劃之後結案的工單數 ≥ `REPLAN_CLOSED_THRESHOLD`
           （**里程碑完成觸發不受節流限制**）。
        """
        if self.conn.execute(
                store.SQL_TASK_COUNT_OPEN_BY_STAGE,
                (workflow.STAGE_REPLAN,)).fetchone()["n"]:
            return
        closed_ids = self._closed_works_since_replan()
        milestones = self._milestones_done_since_replan()
        if not closed_ids and not milestones:
            return
        if len(closed_ids) < REPLAN_CLOSED_THRESHOLD and not milestones:
            return
        backlog = self._backlog_works()
        if not backlog:
            return
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return
        frontier_ids = {str(item["id"]) for item in work_frontier(self.conn)}
        closed = self._replan_closed_summaries(closed_ids)
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                store.SQL_TASK_INSERT_WORK_ONLY,
                (task_id, None, workflow.STAGE_REPLAN,
                 assigned["session_id"], "PLANNER", store.now(), store.now()))
            text = prompts.render_replan_prompt(
                task_id, closed_works=closed, backlog=backlog,
                frontier_ids=sorted(frontier_ids),
                fog_items=self._replan_fog_rows(),
                glossary=prompts.render_glossary_terms(
                    self.conn, max_chars=prompts.REPLAN_GLOSSARY_CHARS),
                project_root=self.root)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", task_id, text)
            store.journal(self.conn, "replan.dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"task_id": task_id,
                                  "closed_works": [item["id"] for item in closed],
                                  "milestones": milestones,
                                  "backlog": [item["id"] for item in backlog],
                                  "frontier": sorted(frontier_ids)})
        report["dispatched"].append({"replan": task_id, "task": task_id})

    def _apply_replan_action(self, index: int, action: Dict[str, Any],
                              session_id: str) -> Dict[str, Any]:
        """**執行一筆重規劃動作**（規格 §4.2b）。

        三種：`create`（新增）／`supersede`（取代）／`cancel`（純取消）。
        """
        kind = str(action.get("kind") or "").strip()
        if kind == "create":
            requirement_id = str(action.get("requirement_id") or "").strip()
            requirement = self.conn.execute(
                "SELECT confirmed_at FROM requirements WHERE id = ?",
                (requirement_id,)).fetchone()
            if requirement is None:
                raise workflow.GuardRejection(
                    workflow.GAP_REQUIREMENT_UNKNOWN,
                    "`%s`：要新增的工單指向需求 %s——**這條需求不存在**。"
                    % (workflow.GAP_REQUIREMENT_UNKNOWN, requirement_id or "（空）"),
                    field="requirement_id")
            if not requirement["confirmed_at"]:
                raise workflow.GuardRejection(
                    workflow.GAP_REQUIREMENT_UNCONFIRMED,
                    "`%s`：要新增的工單指向需求 %s——"
                    "**需求還沒有人確認**，不能建工單。"
                    % (workflow.GAP_REQUIREMENT_UNCONFIRMED, requirement_id),
                    field="requirement_id")
            work_id = self.create_work(
                str(action.get("title") or ""),
                requirement_id,
                str(action.get("content") or ""),
                list(action.get("expected_outputs") or []),
                str(action.get("milestone_id") or ""),
                skill=str(action.get("skill") or ""),
                depends_on=action.get("depends_on"),
                contract_on=action.get("contract_on"),
                validation_layers=action.get("validation_layers"),
                layer_ownership=action.get("layer_ownership"),
                work_kind=str(action.get("work_kind") or ""))
            return {"index": index, "kind": "create", "work_id": work_id,
                    "title": str(action.get("title") or "")}
        if kind in ("supersede", "cancel"):
            work_id = str(action.get("work_id") or "").strip()
            reason = str(action.get("reason") or "").strip()
            if kind == "cancel":
                # **純取消＝取代但沒有取代者**（規格 §4.3a）。
                replacements: List[str] = []
            else:
                raw = action.get("replacement_work_ids")
                if raw is None:
                    raw = []
                if not isinstance(raw, list):
                    raise ValueError("replacement_work_ids 必須是陣列")
                replacements = [str(item) for item in raw]
            result = self.supersede_work(
                work_id, replacements, reason, session_id=session_id,
                contract_dependents_ack=action.get("contract_dependents_ack"),
                layer_reassign=action.get("layer_reassign"))
            return {"index": index, "kind": kind, "work_id": work_id,
                    "superseded_by": result.get("superseded_by") or []}
        raise ValueError(
            "動作的 kind 只能是 create／supersede／cancel（收到 %r）"
            % (kind or "（空）"))

    @staticmethod
    def _replan_gap_code(message: str) -> str:
        """**從守衛的訊息裡取出缺口代碼**（形狀：`<代碼>`：<說明>）。

        取不到就當「套用時被引擎擋下」（`apply.rejected`）——
        **不新發缺口代碼**（規格第 12 節的代碼清單是寫死的）。
        """
        text = str(message or "")
        head = text.split("：", 1)[0].strip().strip("`")
        if head in workflow.GAP_HINTS:
            return head
        # **挑最長的那個**：`result.evidence_missing` 裡面也藏著
        # `evidence.missing` → 短的會先命中、講錯話。
        best = ""
        for code in workflow.GAP_HINTS:
            if code in text and len(code) > len(best):
                best = code
        return best or workflow.GAP_APPLY_REJECTED

    def _replan_action_error(self, index: int, message: str) -> workflow.GuardRejection:
        """**某一筆動作做不成的退件**（指名第幾筆、哪個缺口代碼）。"""
        code = self._replan_gap_code(message)
        body = str(message or "")
        prefix = "`%s`：" % code
        if body.startswith(prefix):
            body = body[len(prefix):]
        return workflow.GuardRejection(
            code,
            "`%s`：第 %d 筆動作做不了——%s\n"
            "**整批退回**：這一棒的所有動作都沒有套用（不准部分套用），"
            "改完再交一次。"
            % (code, index, body),
            action_index=index)

    def complete_replan(self, task_id: str, session_id: str,
                        payload: Any) -> Dict[str, Any]:
        """**重規劃交件**（規格 §4.2b）。

        交件內容：`actions` 陣列，每筆三選一——
        `{"kind": "create", ...}`（欄位同 `fbflow_work_create`）／
        `{"kind": "supersede", "work_id", "replacement_work_ids", "reason"}`／
        `{"kind": "cancel", "work_id", "reason"}`。

        **可以交空陣列**（看過了、不調整）——但**必須附 `reason`**；
        空陣列加空理由 → 退件 `replan.no_reason`。

        **執行規則**：逐筆執行，**任一筆失敗整批退回**——
        所有動作在**同一個資料庫交易**內執行，任一守衛不過就整批 rollback
        （不准部分套用）。退件說明**指名第幾筆、哪個缺口代碼**。
        """
        task = self.conn.execute(
            "SELECT status FROM tasks WHERE id=? AND stage=? AND assigned_session=?",
            (task_id, workflow.STAGE_REPLAN, session_id)).fetchone()
        if task is None or task["status"] not in ("open", "done"):
            raise ValueError("找不到此 session 的重規劃任務")
        if task["status"] == "done":
            return {"task_id": task_id, "status": "done"}
        body = payload if isinstance(payload, dict) else {}
        actions = body.get("actions")
        if actions is None:
            actions = []
        if not isinstance(actions, list):
            raise TypeError("actions 必須是陣列")
        reason = str(body.get("reason") or "").strip()
        if not actions and not reason:
            raise workflow.GuardRejection(
                workflow.GAP_REPLAN_NO_REASON,
                "`%s`：交空動作陣列（不調整任何工單）**一定要附 `reason`**——"
                "說明你看完剛結案的內容之後，為什麼不用改工單。"
                "「看過了、不調整」是一個裁決，不是沒做事。"
                % workflow.GAP_REPLAN_NO_REASON,
                field="reason")
        summaries: List[Dict[str, Any]] = []
        with store.tx(self.conn):
            for index, action in enumerate(actions, start=1):
                if not isinstance(action, dict):
                    raise self._replan_action_error(index, "動作必須是物件")
                try:
                    summaries.append(
                        self._apply_replan_action(index, action, session_id))
                except workflow.GuardRejection as exc:
                    raise self._replan_action_error(index, exc.message) from exc
                except (TypeError, ValueError) as exc:
                    raise self._replan_action_error(index, str(exc)) from exc
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "replan.done", task_id, session_id=session_id,
                          detail={"action_count": len(summaries),
                                  "reason": reason,
                                  "actions": summaries})
            # **10.6b 第五處：重規劃動作套用 → 自動記一列**
            # （第 4.2 節施工後才加這一處）。
            # 證據指標照規格：提交 → 產物 → 檔案加行號；
            # **三者都給不出時不記列，並在 journal 註明**（`log_auto_decision` 處理）。
            if summaries:
                affected = [str(item.get("work_id") or "") for item in summaries
                            if str(item.get("work_id") or "")]
                paths: List[str] = []
                for work_id in affected:
                    paths.extend(workflow.log_candidate_paths(self.conn, work_id))
                workflow.log_auto_decision(
                    self.conn, {"id": affected[0] if affected else ""},
                    workflow.STAGE_REPLAN,
                    "重規劃：套用 %d 筆動作" % len(summaries),
                    "動作：%s；理由：%s"
                    % ("、".join("%s %s" % (item.get("kind") or "?",
                                            item.get("work_id") or item.get("title") or "")
                                 for item in summaries),
                       reason or "（未寫理由）"),
                    extra_paths=paths)
        return {"task_id": task_id, "status": "done",
                "action_count": len(summaries), "actions": summaries}

    # ------------------------------------------------- 功能地圖與維護迴圈（§10.4）
    #
    # **兩波流程寫死**（規格 §10.4c）：
    # 1. **第一波**：本輪每一列地圖派一棒**唯讀**掃描（思考者席位）→ 只查漂移。
    # 2. **第二波**：掃描交齊後派一棒**維護**（規劃者席位）→ **串行**實走、
    #    逐列產出證明。
    #
    # **維護棒不准修產品程式**（§10.4d）——產品壞了開工單，不准順手修。

    # -- 讀取 ---------------------------------------------------------

    def _feature_map_rows(self, code: str) -> List[sqlite3.Row]:
        """**本輪地圖的列**（依編號排）。"""
        return self.conn.execute(
            "SELECT * FROM feature_map WHERE project_code = ? ORDER BY id",
            (code,)).fetchall()

    def _feature_map_open_tasks(self) -> int:
        """**同一時間只准一次維護在進行**（掃描棒或維護棒有開著的）。"""
        return int(self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE stage IN (?,?)"
            " AND status = 'open'",
            (workflow.STAGE_FEATURE_MAP_SCAN,
             workflow.STAGE_FEATURE_MAP_MAINTENANCE)).fetchone()["n"])

    def _feature_map_work_in_flight(self) -> int:
        """**進行中的工單棒次**——維護要動手實走，有工單在跑就延後。"""
        return int(self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE status = 'open'"
            " AND work_id IS NOT NULL").fetchone()["n"])

    def _feature_map_days_since_maintenance(self, code: str) -> Optional[float]:
        """**距上次維護幾天**；算不出來（沒有紀錄）回 `None`。

        **從未維護過 → 以本輪專案代碼的建立時間起算**（規格 §10.4c）。
        """
        stamp = store.get_setting(self.conn, SETTING_FM_LAST_MAINTENANCE_AT, "")
        if not stamp:
            row = self.conn.execute(
                "SELECT created_at FROM project_codes WHERE code = ?",
                (code,)).fetchone()
            stamp = (row["created_at"] if row else "") or ""
        if not stamp:
            return None
        return _age_minutes(stamp) / 1440.0

    def _feature_map_close_ready(self, code: str) -> bool:
        """**結案後自動派的時機**（規格 §10.4c）。

        結案判定通過（`project_reviews.state = closed`）**而且**
        復盤棒已完成或本輪不需復盤。
        """
        review = self.conn.execute(
            "SELECT state FROM project_reviews WHERE id = ?", (code,)).fetchone()
        if review is None or (review["state"] or "") != workflow.PR_CLOSED:
            return False
        post = self.conn.execute(
            "SELECT state FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(self.conn),)).fetchone()
        if post is None:
            return True          # **本輪不需復盤**（沒派復盤棒）
        return (post["state"] or "") == workflow.PCR_ANSWERED

    def _feature_map_run_id(self, code: str) -> str:
        """**本次維護編號**＝專案代碼＋觸發時間（引擎組裝；格式寫死）。"""
        return "%s-%s" % (code, store.now().replace("-", "").replace(":", ""))

    def _feature_map_row_payload(self, row: sqlite3.Row) -> Dict[str, Any]:
        """**一列地圖**（提示詞與落表都用這個形狀）。"""
        return {
            "feature_map_id": row["id"],
            "feature": row["feature"],
            "sub_features": _json_list(row["sub_features"]),
            "reach_path": row["reach_path"],
            "operation": row["operation"],
            "observable_end_state": row["observable_end_state"],
            "side_effects": _json_list(row["side_effects"]),
            "status": row["status"],
            "unreachable_reason": row["unreachable_reason"] or "",
            "last_verified_at": row["last_verified_at"] or "",
        }

    def _feature_map_scan_results(self, run: str) -> List[Dict[str, Any]]:
        """**這一輪全部掃描結果**（維護棒要逐列帶入）。"""
        out: List[Dict[str, Any]] = []
        for row in self.conn.execute(
                "SELECT detail FROM journal WHERE op = 'feature_map.scan'"
                " ORDER BY seq").fetchall():
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict):
                continue
            if str(detail.get("run") or "") != str(run or ""):
                continue
            out.append(detail)
        return out

    def _pick_free_sessions(self, role: str, count: int) -> List[Dict[str, Any]]:
        """**挑幾個不同的空閒席位**（掃描波要平行：多棒不能都塞給同一個）。"""
        picked: List[Dict[str, Any]] = []
        used: Set[str] = set()
        for row in self._seat_candidates(role):
            session_id = str(row["session_id"] or "")
            if not session_id or session_id in used:
                continue
            if self._seat_is_free(row["role"], session_id):
                picked.append(row)
                used.add(session_id)
                if len(picked) >= count:
                    break
        return picked

    # -- 觸發與派工 ---------------------------------------------------

    def _maybe_dispatch_feature_map_maintenance(
            self, report: Dict[str, Any]) -> Optional[str]:
        """**維護觸發**（規格 §10.4c）。

        **兩個條件任一成立就觸發一次維護**：

        1. **結案後自動派**：本輪結案判定通過，且復盤棒已完成或本輪不需復盤。
           **同一輪只觸發一次**（`feature_map_maintenance_for` 記已觸發的專案代碼）。
        2. **距上次維護超過 30 天**：從未維護過 → 以本輪專案代碼的建立時間起算。
           **這個條件只在沒有進行中的工單棒次時才派**（有工單在跑就延後，
           進健康警告——避免維護的實操干擾施工中的產品）。

        已經有一次維護在進行時 → **只繼續派第一波剩下的掃描棒**，
        不再觸發新的維護。

        **「已有一次維護在進行」的判斷取聯集**（規格 §10.4c 寫死）：
        `settings` 的維護編號非空 **或** 有開著的掃描棒／維護棒
        （`tasks` 裡 stage 是兩個新階段且 `status='open'`）。

        **退件到上限 → 停派**（規格 §10.4c）：引擎**不再重派**那一輪，
        要人裁決（人的出口＝宣告跳過本輪維護 → 停派旗標清掉）。
        """
        code = project.current_code(self.conn)
        run = store.get_setting(self.conn, SETTING_FM_RUN, "")
        if run:
            # **退件到上限 → 已停派**（規格 §10.4c）：引擎不再重派，要人裁決。
            if store.get_setting(self.conn, workflow.SETTING_FEATURE_MAP_STOPPED,
                                 "") == run:
                return None
            self._dispatch_feature_map_wave1(run, code, report)
            return None
        if store.get_setting(self.conn, SETTING_FM_SKIPPED, "") == code:
            return None                      # **人宣告跳過本輪維護**
        # **同一時間只准一次維護在進行**（規格 §10.4c 寫死）：
        # 已有未完成的掃描棒或維護棒（`tasks` 裡 stage 是兩個新階段且
        # `status='open'`）就不再觸發新的——不管 settings 的維護編號在不在。
        if self._feature_map_open_tasks():
            return None
        triggered = (store.get_setting(self.conn, SETTING_FM_MAINTENANCE_FOR, "")
                     == code)
        reason = ""
        if not triggered and self._feature_map_close_ready(code):
            reason = "close"
        if not reason:
            days = self._feature_map_days_since_maintenance(code)
            # **超過 30 天**（規格 §10.4c 寫的是「超過」——門檻值本身不動）。
            if days is not None and days > FEATURE_MAP_MAINTENANCE_DAYS:
                if self._feature_map_work_in_flight():
                    return None              # **延後**（健康警告由 health_check 報）
                reason = "overdue"
        if not reason:
            return None
        run = self._feature_map_run_id(code)
        with store.tx(self.conn):
            store.set_setting(self.conn, SETTING_FM_RUN, run)
            if reason == "close":
                store.set_setting(self.conn, SETTING_FM_MAINTENANCE_FOR, code)
            store.journal(self.conn, "feature_map.maintenance_start", code,
                          detail={"run": run, "reason": reason})
        self._dispatch_feature_map_wave1(run, code, report)
        report["dispatched"].append({"feature_map": run, "task": run})
        return run

    def _dispatch_feature_map_wave1(self, run: str, code: str,
                                   report: Dict[str, Any]) -> Optional[str]:
        """**第一波：平行唯讀查漂移**（規格 §10.4c）。

        地圖有幾列就派幾棒掃描；**席位不足就排隊**（下一趟再派），
        **不准因為席位少就改成一棒掃全部**。
        **地圖為空時例外**：只派一棒（提示詞改成盤點產品功能清單）。
        """
        rows = self._feature_map_rows(code)
        dispatched_ids: Set[int] = set()
        for row in self.conn.execute(
                "SELECT feature_map_id FROM tasks WHERE feature_map_run = ?"
                " AND stage = ? AND status IN ('open','done')",
                (run, workflow.STAGE_FEATURE_MAP_SCAN)).fetchall():
            if row["feature_map_id"] is not None:
                dispatched_ids.add(int(row["feature_map_id"]))
        if rows:
            pending: List[Any] = [row for row in rows
                                  if int(row["id"]) not in dispatched_ids]
        else:
            # **地圖為空 → 只派一棒盤點**（不重複派）。
            already = self.conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE feature_map_run = ?"
                " AND stage = ? AND feature_map_id IS NULL"
                " AND status IN ('open','done')",
                (run, workflow.STAGE_FEATURE_MAP_SCAN)).fetchone()["n"]
            if int(already or 0):
                return None
            pending = [None]
        if not pending:
            return None
        seats = self._pick_free_sessions("THINKER", len(pending))
        if not seats:
            return None                      # **席位不足 → 排隊**
        created: List[str] = []
        for seat, row in zip(seats, pending, strict=False):
            created.append(self._create_feature_map_scan_task(run, row, seat))
        for task_id in created:
            report["dispatched"].append({"feature_map_scan": task_id, "task": task_id})
        return created[0] if created else None

    def _create_feature_map_scan_task(self, run: str, row: Optional[sqlite3.Row],
                                      seat: Dict[str, Any]) -> str:
        """**開一棒掃描**（唯讀：不准改地圖、不准改產品、不准寫入產品資料）。"""
        with store.tx(self.conn):
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at,"
                " feature_map_id, feature_map_run)"
                " VALUES (?,NULL,NULL,NULL,?,?,?, 'open', ?, ?, ?, ?)",
                (task_id, workflow.STAGE_FEATURE_MAP_SCAN, seat["session_id"],
                 "THINKER", store.now(), store.now(),
                 (int(row["id"]) if row is not None else None), run))
            text = prompts.render_feature_map_prompt(
                task_id, project_root=self.root, wave="scan",
                rows=([self._feature_map_row_payload(row)]
                      if row is not None else []))
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 seat["session_id"], "THINKER", task_id, text)
            store.journal(self.conn, "feature_map.scan_dispatch", task_id,
                          session_id=seat["session_id"],
                          detail={"task_id": task_id, "run": run,
                                  "feature_map_id": (int(row["id"])
                                                     if row is not None else None),
                                  "feature": (row["feature"]
                                              if row is not None else "")})
        return task_id

    def _dispatch_feature_map_wave2(self, report: Dict[str, Any]) -> Optional[str]:
        """**第二波：協調者串行實際操作**（規格 §10.4c）。

        **第一波全部交齊**（本次維護編號的掃描棒全部完成）→ 派一棒維護，
        提示詞帶全部掃描結果。**維護棒串行實走**：一列走完才走下一列。
        """
        run = store.get_setting(self.conn, SETTING_FM_RUN, "")
        if not run:
            return None
        code = project.current_code(self.conn)
        pending = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE feature_map_run = ?"
            " AND stage = ? AND status <> 'done'",
            (run, workflow.STAGE_FEATURE_MAP_SCAN)).fetchone()["n"]
        if int(pending or 0):
            return None                      # **還沒交齊 → 不派**
        # **第一波一棒都沒派出去 → 不准派第二波**（規格 §10.4c：
        # 第一波全部交齊才派維護棒；提示詞不能帶 0 筆掃描結果）。
        total = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE feature_map_run = ?"
            " AND stage = ?",
            (run, workflow.STAGE_FEATURE_MAP_SCAN)).fetchone()["n"]
        if not int(total or 0):
            return None
        already = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE feature_map_run = ?"
            " AND stage = ?", (run, workflow.STAGE_FEATURE_MAP_MAINTENANCE)
        ).fetchone()["n"]
        if int(already or 0):
            return None
        assigned = self._pick_free_session("PLANNER")
        if assigned is None:
            return None                      # 規劃者席位忙 → 下一趟再派
        scans = self._feature_map_scan_results(run)
        rows = [self._feature_map_row_payload(row)
                for row in self._feature_map_rows(code)]
        with store.tx(self.conn):
            # **git 基準**（規格 §10.4d）：派工當下的路徑清單 → 交件時比對差集。
            baseline = self._git_status_paths()
            store.set_setting(
                self.conn, SETTING_FM_GIT_BASELINE,
                json.dumps(sorted(baseline) if baseline is not None else [],
                           ensure_ascii=False))
            task_id = store.next_id(self.conn, "tasks", "T", 6)
            self.conn.execute(
                "INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                " assigned_session, assigned_role, status, created_at, updated_at,"
                " feature_map_id, feature_map_run)"
                " VALUES (?,NULL,NULL,NULL,?,?,?, 'open', ?, ?, NULL, ?)",
                (task_id, workflow.STAGE_FEATURE_MAP_MAINTENANCE,
                 assigned["session_id"], "PLANNER", store.now(), store.now(), run))
            text = prompts.render_feature_map_prompt(
                task_id, project_root=self.root, wave="maintenance",
                rows=rows, scan_results=scans)
            self._enqueue_outbox(self.conn, task_id, "dispatch",
                                 assigned["session_id"], "PLANNER", task_id, text)
            store.journal(self.conn, "feature_map.maintenance_dispatch", task_id,
                          session_id=assigned["session_id"],
                          detail={"task_id": task_id, "run": run,
                                  "scan_count": len(scans),
                                  "row_count": len(rows)})
        report["dispatched"].append({"feature_map_maintenance": task_id,
                                     "task": task_id})
        return task_id

    # -- 交件套用 -----------------------------------------------------

    def apply_feature_map_scan(self, task_id: str, session_id: str,
                               payload: Any) -> Dict[str, Any]:
        """**掃描交件**（規格 §10.4b）。

        **掃描棒唯讀**：只把漂移記下來——**不改地圖、不改產品、不寫入產品資料**。
        """
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND stage = ?"
            " AND assigned_session = ?",
            (task_id, workflow.STAGE_FEATURE_MAP_SCAN, session_id)).fetchone()
        if task is None or (task["status"] or "") not in ("open", "done"):
            raise ValueError("找不到此 session 的功能地圖掃描任務")
        if task["status"] == "done":
            return {"task_id": task_id, "status": "done"}
        body = payload if isinstance(payload, dict) else {}
        try:
            # **形狀錯 → ValueError**（規格沒有給掃描波專屬的交件守衛代碼
            # → 不假造守衛代碼；引擎記退件時標 `feature_map.scan_shape`）。
            workflow.feature_map_gaps(self.conn, body, wave="scan")
        except (TypeError, ValueError) as exc:
            self._feature_map_record_rejection(task, [
                {"code": workflow.GAP_FEATURE_MAP_SCAN_SHAPE, "problem": str(exc),
                 "standard": "照交件格式重交。"}])
            raise
        run = task["feature_map_run"] or ""
        with store.tx(self.conn):
            store.mark_task_done(self.conn, task_id)
            store.journal(self.conn, "feature_map.scan", task_id,
                          session_id=session_id,
                          detail={"task_id": task_id, "run": run,
                                  "feature_map_id": body.get("feature_map_id"),
                                  "drift": body.get("drift"),
                                  "detail": body.get("detail")})
        return {"task_id": task_id, "status": "done", "run": run,
                "drift": body.get("drift")}

    def apply_feature_map_maintenance(self, task_id: str, session_id: str,
                                      payload: Any) -> Dict[str, Any]:
        """**維護交件**（規格 §10.4b／10.4c／10.4d）。

        **整批驗證**：任一列不過守衛 → **整批退回，不准部分落表**。
        """
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND stage = ?"
            " AND assigned_session = ?",
            (task_id, workflow.STAGE_FEATURE_MAP_MAINTENANCE,
             session_id)).fetchone()
        if task is None or (task["status"] or "") not in ("open", "done"):
            raise ValueError("找不到此 session 的功能地圖維護任務")
        if task["status"] == "done":
            return {"task_id": task_id, "status": "done"}
        body = payload if isinstance(payload, dict) else {}
        gaps = workflow.feature_map_gaps(self.conn, body, wave="maintenance")
        scope_gap = self._feature_map_scope_gap(task, body)
        if scope_gap is not None:
            gaps.append(scope_gap)
        if gaps:
            self._feature_map_record_rejection(task, gaps)
            first = gaps[0]
            raise workflow.GuardRejection(
                first["code"],
                "`%s`：%s %s" % (first["code"], first["problem"],
                                 first.get("standard", "")),
                field=first.get("field", ""),
                gaps=gaps)
        code = project.current_code(self.conn)
        run = task["feature_map_run"] or ""
        rows = body.get("rows") or []
        outcome = str(body.get("outcome") or "").strip()
        changed = self._feature_map_changed_files(task, body)
        # **不是版本庫 → 只能用交件清單判定**（規格 §10.4d：要在 journal 註明）。
        not_a_repo = self._git_status_paths() is None
        counts: Dict[str, int] = {}
        with store.tx(self.conn):
            for row in rows:
                self._apply_feature_map_row(row, code)
                key = str(row.get("status") or "")
                counts[key] = counts.get(key, 0) + 1
            store.mark_task_done(self.conn, task_id)
            store.set_setting(self.conn, SETTING_FM_LAST_MAINTENANCE_AT,
                              store.now())
            store.set_setting(self.conn, SETTING_FM_RUN, "")
            store.journal(self.conn, "feature_map.maintenance_done", task_id,
                          session_id=session_id,
                          detail={"task_id": task_id, "run": run, "outcome": outcome,
                                  "counts": counts, "summary": body.get("summary"),
                                  "changed_files": changed, "rows": rows})
            if not_a_repo:
                store.journal(self.conn, "feature_map.changed_files_approximate",
                              task_id, session_id=session_id,
                              detail={"task_id": task_id,
                                      "note": "非版本庫，改動清單以交件為準，屬近似"})
        return {"task_id": task_id, "status": "done", "outcome": outcome,
                "row_count": len(rows), "counts": counts}

    def _apply_feature_map_row(self, row: Dict[str, Any], code: str) -> None:
        """**套用一列**（新增或更新）。

        `status='verified'` → `last_verified_at` 更新為現在；
        `unreachable`／`blocked` → 組裝 `unreachable_reason`；
        其他狀態 → **舊原因清掉**（留著會誤導）。
        """
        status = str(row.get("status") or "").strip()
        raw_id = row.get("feature_map_id")
        try:
            fm_id = int(raw_id) if raw_id not in (None, "") else None
        except (TypeError, ValueError):
            fm_id = None
        sub_features = json.dumps(row.get("sub_features") or [], ensure_ascii=False)
        side_effects = json.dumps(row.get("side_effects") or [], ensure_ascii=False)
        reason = ""
        if status in ("unreachable", "blocked"):
            reason = workflow.feature_map_unreachable_reason(
                str(row.get("prerequisite") or "").strip(),
                row.get("attempted_paths") or [])
        now = store.now()
        if fm_id is None:
            self.conn.execute(
                "INSERT INTO feature_map(feature, sub_features, reach_path,"
                " operation, observable_end_state, side_effects, last_verified_at,"
                " status, unreachable_reason, project_code, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (str(row.get("feature") or "").strip(), sub_features,
                 str(row.get("reach_path") or "").strip(),
                 str(row.get("operation") or "").strip(),
                 str(row.get("observable_end_state") or "").strip(),
                 side_effects, now if status == "verified" else None, status,
                 reason or None, code, now))
            return
        values = (str(row.get("feature") or "").strip(), sub_features,
                  str(row.get("reach_path") or "").strip(),
                  str(row.get("operation") or "").strip(),
                  str(row.get("observable_end_state") or "").strip(),
                  side_effects, status, reason or None)
        if status == "verified":
            self.conn.execute(
                "UPDATE feature_map SET feature=?, sub_features=?, reach_path=?,"
                " operation=?, observable_end_state=?, side_effects=?, status=?,"
                " unreachable_reason=?, last_verified_at=?, updated_at=?"
                " WHERE id=? AND project_code=?",
                values + (now, now, fm_id, code))
        else:
            self.conn.execute(
                "UPDATE feature_map SET feature=?, sub_features=?, reach_path=?,"
                " operation=?, observable_end_state=?, side_effects=?, status=?,"
                " unreachable_reason=?, updated_at=? WHERE id=? AND project_code=?",
                values + (now, fm_id, code))

    # -- 守衛四：維護不准改產品 ---------------------------------------

    def _feature_map_scope_gap(self, task: sqlite3.Row,
                               body: Dict[str, Any]) -> Optional[Dict[str, str]]:
        """**`feature_map.maintenance_edits_product`**（規格 §10.4d）。

        改動檔案只要有一筆**不在功能地圖文件範圍內** → 整批退件。
        """
        changed = self._feature_map_changed_files(task, body)
        offenders = [path for path in changed
                     if not self._feature_map_path_allowed(path)]
        if not offenders:
            return None
        return {"code": workflow.GAP_FEATURE_MAP_MAINTENANCE_EDITS_PRODUCT,
                "field": "changed_files",
                "problem": "維護交件改了地圖範圍外的檔案：%s。"
                           % "、".join(offenders),
                "standard": "維護棒只能改地圖（`%s` 與地圖表本身）；"
                            "產品問題請開工單，不要順手修產品程式。"
                            % FEATURE_MAP_DOC_DIR}

    def _feature_map_changed_files(self, task: sqlite3.Row,
                                   body: Dict[str, Any]) -> List[str]:
        """**本次維護實際改動的檔案**＝交件清單 ∪ 引擎自算的實際改動。"""
        submitted = [str(item).strip() for item in (body.get("changed_files") or [])
                     if str(item).strip()]
        return sorted(set(submitted) | set(self._feature_map_actual_changes()))

    def _feature_map_actual_changes(self) -> List[str]:
        """**引擎自算的實際改動**（派工時的 `git status` 基準 → 現在的差集）。

        **不是版本庫 → 空清單**（只能用交件清單判定；journal 會註明是近似）。
        """
        current = self._git_status_paths()
        if current is None:
            return []
        raw = store.get_setting(self.conn, SETTING_FM_GIT_BASELINE, "")
        try:
            baseline = set(json.loads(raw or "[]"))
        except (TypeError, ValueError):
            baseline = set()
        return sorted(current - baseline)

    def _feature_map_path_allowed(self, path: str) -> bool:
        """**這個檔案在維護棒可以改的範圍內嗎**（地圖文件範圍）。"""
        rel = str(path or "").replace(os.sep, "/")
        while rel.startswith("./"):
            rel = rel[2:]
        return rel.startswith(FEATURE_MAP_DOC_DIR)

    def _git_repo_root(self) -> Optional[str]:
        """**版本庫的根目錄**；不是版本庫 → `None`。"""
        try:
            out = subprocess.run(
                ["git", "-C", self.root, "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        return out.stdout.strip() or None

    def _git_status_paths(self) -> Optional[Set[str]]:
        """**版本庫裡現在動過的檔案**（相對專案根）；不是版本庫 → `None`。"""
        try:
            out = subprocess.run(
                ["git", "-C", self.root, "status", "--porcelain"],
                capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        repo_root = self._git_repo_root()
        paths: Set[str] = set()
        for line in out.stdout.splitlines():
            if len(line) < 4:
                continue
            spec = line[3:].strip()
            if not spec:
                continue
            if " -> " in spec:
                spec = spec.split(" -> ", 1)[1]
            spec = spec.strip('"')
            rel = spec
            if repo_root:
                try:
                    rel = os.path.relpath(os.path.join(repo_root, spec), self.root)
                except ValueError:
                    rel = spec
            paths.add(rel.replace(os.sep, "/"))
        return paths

    # -- 退件與人為出口 -----------------------------------------------

    def _feature_map_rejection_key(self, task: sqlite3.Row) -> str:
        """**退件計數的 key**（掃描棒算那一列；維護棒算那一輪）。"""
        fm_id = task["feature_map_id"]
        if fm_id is not None:
            return "FM-%s" % int(fm_id)
        return str(task["feature_map_run"] or "")

    def _feature_map_rejection_count(self, stage: str, key: str) -> int:
        """**這一格被退件幾次**（掃描棒／維護棒各有 3 次上限）。"""
        count = 0
        for row in self.conn.execute(
                "SELECT gaps FROM decisions WHERE action = 'rejected'"
                " AND target_id = ? AND from_state = ?",
                (key, stage)).fetchall():
            try:
                gaps = json.loads(row["gaps"] or "[]")
            except (TypeError, ValueError):
                continue
            if gaps:
                count += 1
        return count

    def _feature_map_record_rejection(self, task: sqlite3.Row,
                                      gaps: List[Dict[str, str]]) -> None:
        """**記一次退件**；退到上限 → 收掉那一棒、停派、進健康警告。"""
        stage = task["stage"]
        key = self._feature_map_rejection_key(task)
        codes = [gap["code"] for gap in gaps]
        count = self._feature_map_rejection_count(stage, key)
        with store.tx(self.conn):
            store.record_decision(self.conn, uuid.uuid4().hex[:12], "rejected",
                                  target_id=key, from_state=stage,
                                  gaps=codes,
                                  detail={"task_id": task["id"], "codes": codes})
            if count + 1 >= FEATURE_MAP_MAX_REJECTIONS:
                store.cancel_task(self.conn, task["id"])
                # **標成「已停派」**（規格 §10.4c：退件到上限就停派，
                # 附人的出口）——沒有這個旗標，下一趟 tick 會再派一棒 → 無限迴圈。
                store.set_setting(self.conn, workflow.SETTING_FEATURE_MAP_STOPPED,
                                  task["feature_map_run"] or "")
                store.journal(self.conn, "feature_map.rejected_stop", task["id"],
                              session_id=task["assigned_session"],
                              detail={"task_id": task["id"], "stage": stage,
                                      "key": key, "rejections": count + 1,
                                      "codes": codes,
                                      "run": task["feature_map_run"] or "",
                                      "exit": "人宣告跳過本輪維護即可停掉重派"})

    def skip_feature_map_maintenance(self, reason: str) -> Dict[str, Any]:
        """**人宣告跳過本輪維護**（規格 §10.4c 的人類出口）。

        理由記 journal；`feature_map_last_maintenance_at` **照常更新**
        （避免天天重派）；進行中的掃描棒／維護棒收掉。
        **停派旗標也清掉**（規格 §10.4c 的人的出口：人才是解封的那個）。
        """
        reason = (reason or "").strip()
        if not reason:
            return {"ok": False, "code": "usage",
                    "message": "跳過維護必須給理由（理由會寫進 journal）"}
        code = project.current_code(self.conn)
        with store.tx(self.conn):
            store.set_setting(self.conn, SETTING_FM_SKIPPED, code)
            store.set_setting(self.conn, SETTING_FM_LAST_MAINTENANCE_AT,
                              store.now())
            store.set_setting(self.conn, SETTING_FM_RUN, "")
            store.set_setting(self.conn, workflow.SETTING_FEATURE_MAP_STOPPED, "")
            for row in self.conn.execute(
                    "SELECT id FROM tasks WHERE stage IN (?,?)"
                    " AND status = 'open'",
                    (workflow.STAGE_FEATURE_MAP_SCAN,
                     workflow.STAGE_FEATURE_MAP_MAINTENANCE)).fetchall():
                store.cancel_task(self.conn, row["id"])
            store.journal(self.conn, "feature_map.skipped", code, actor="human",
                          detail={"reason": reason})
        return {"ok": True, "project_code": code, "reason": reason}


# ---------------------------------------------------------------- 探路層：決策票
#
# **決策票跟工單分開**（規格 §3.3）：工單是實作型，決策票是輕量的——
# 開票、領票、解決或關閉；票與票之間靠「誰擋著誰」（`ticket_blocks`）連起來。
#
# **型別語意守衛**（§3.3b）與**一棒一票**（§3.3c）都在這一節。
# **不動工單的任何狀態邏輯**——票是另一套東西。

#: `decision_tickets.type` 的合法值（規格 §3.3a 逐字照抄）。
TICKET_TYPES = ("research", "prototype", "grilling", "task")
#: `decision_tickets.status` 的合法值（規格 §3.3a 逐字照抄）。
TICKET_STATUSES = ("open", "claimed", "resolved", "closed_oos")
#: **要人參與的票型別**（§3.3b 守衛 2）——解決時 `human_evidence` 必填。
TICKET_HUMAN_TYPES = ("grilling", "prototype")
#: **票的終態**（§3.3b 守衛 5）——已是終態的票不准再改狀態。
TICKET_FINAL_STATUSES = ("resolved", "closed_oos")


def _ticket_row(conn: sqlite3.Connection, ticket_id: str) -> Any:
    return conn.execute(
        "SELECT * FROM decision_tickets WHERE id = ?", (ticket_id,)).fetchone()


def _ticket_blockers(conn: sqlite3.Connection,
                     ticket_id: str) -> List[Dict[str, Any]]:
    """**這張票的前置票**（`ticket_blocks` 裡 `ticket_id` 是本票的那些列）。

    回傳每張前置票的 id／狀態／型別／標題——守衛與前線計算都用它。
    """
    rows = conn.execute(
        "SELECT b.blocked_by AS id, t.status AS status, t.type AS type, t.title AS title"
        " FROM ticket_blocks b JOIN decision_tickets t ON t.id = b.blocked_by"
        " WHERE b.ticket_id = ? ORDER BY b.blocked_by", (ticket_id,)).fetchall()
    return [dict(row) for row in rows]


def _research_feeds_grilling(conn: sqlite3.Connection,
                              ticket_id: str) -> bool:
    """**這張查資料票有沒有餵到訪談票**（§3.3b 守衛 1）。

    規格寫死：`ticket_blocks` 裡有列的 `blocked_by` 等於本票，
    且**那張票 `type='grilling'`** → 查資料是為了餵訪談決策。
    """
    rows = conn.execute(
        "SELECT t.type AS type FROM ticket_blocks b"
        " JOIN decision_tickets t ON t.id = b.ticket_id"
        " WHERE b.blocked_by = ?", (ticket_id,)).fetchall()
    return any(str(row["type"] or "") == "grilling" for row in rows)


def _resolved_in_dispatch(conn: sqlite3.Connection,
                          task_id: str) -> List[str]:
    """**這一棒（`task_id`）已經解過哪些票**（§3.3c）。

    查 `journal` 裡 `ticket.resolved` 的紀錄 → 取 `detail.task_id` 相同的那些。
    """
    if not task_id:
        return []
    rows = conn.execute(
        "SELECT target_id, detail FROM journal WHERE op = 'ticket.resolved'").fetchall()
    done: List[str] = []
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        if not isinstance(detail, dict):
            continue
        if str(detail.get("task_id") or "") == task_id:
            done.append(str(row["target_id"] or ""))
    return done


def _dispatch_task_of(conn: sqlite3.Connection, session_id: str) -> str:
    """**這個 session 手上唯一還開著的派工棒**（有的話）。

    角色沒帶 `task_id` 時用它補上 → §3.3c 的「一棒一票」才不會被
    「不帶 task_id」繞過。只有一棒時才認（多棒 → 猜不得）。
    """
    if not session_id:
        return ""
    rows = conn.execute(
        "SELECT id FROM tasks WHERE assigned_session = ? AND status = 'open'",
        (session_id,)).fetchall()
    return str(rows[0]["id"]) if len(rows) == 1 else ""


def _project_file(root: str, rel: str) -> Optional[str]:
    """**專案根內的相對路徑** → 絕對路徑；不合法回 None。

    **路徑安全規則**（規格 5.4a）：只接受專案根目錄內的相對路徑——
    含上層目錄符號（`..`）或絕對路徑 → 不給路徑。
    """
    text = str(rel or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return os.path.join(root, *parts)


def ticket_input_path_problem(path: str) -> Optional[str]:
    """**投放路徑合不合法**（規格 5.4a）→ 有問題回一句人話（沒問題回 None）。

    **只接受專案根目錄內的相對路徑**：含上層目錄符號（`..`）
    或寫成絕對路徑 → 開票退件 `ticket.input_path_invalid`。
    """
    text = str(path or "").strip()
    if not text:
        return None
    normalized = text.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return ("投放路徑 %s 是絕對路徑——只接受**專案根目錄內的相對路徑**"
                "（例：`data/sample.csv`）。" % text)
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts:
        return "投放路徑是空的——寫相對專案根的路徑（例：`data/sample.csv`）。"
    if any(part == ".." for part in parts):
        return ("投放路徑 %s 含上層目錄符號——只接受**專案根目錄內的相對路徑**"
                "（例：`data/sample.csv`）。" % text)
    return None


def _map_for_requirement(conn: sqlite3.Connection,
                         requirement_id: str) -> str:
    """**這條需求的地圖**——沒有就**自動建一張**（規格 5.1a）。

    規格寫死：「需求沒掛地圖時，引擎自動建一張只有這張票的地圖
    （`destination` 用需求標題，`status='walking'`），不要因為沒地圖就開不了票。」

    需求已經掛了地圖 → 用那張（**一張地圖可掛多條需求**）。
    """
    requirement = conn.execute(
        "SELECT id, text, map_id FROM requirements WHERE id = ?",
        (requirement_id,)).fetchone()
    if requirement is None:
        raise ValueError("找不到需求 %s" % (requirement_id or "（空）"))
    existing = str(requirement["map_id"] or "").strip()
    if existing:
        if conn.execute("SELECT id FROM maps WHERE id = ?",
                        (existing,)).fetchone() is None:
            existing = ""
        else:
            return existing
    map_id = store.next_id(conn, "map", "MAP", 3)
    stamp = store.now()
    destination = _one_line_text(requirement["text"] or "")
    conn.execute(
        "INSERT INTO maps(id, destination, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?)",
        (map_id, destination, "walking", stamp, stamp))
    conn.execute("UPDATE requirements SET map_id = ? WHERE id = ?",
                 (map_id, requirement["id"]))
    store.journal(conn, "map.create", map_id,
                  detail={"requirements": [str(requirement["id"])],
                          "destination": destination,
                          "reason": "需求沒掛地圖 → 為了開手工準備票自動建一張"})
    return map_id


def create_ticket(conn: sqlite3.Connection, map_id: str, ticket_type: str,
                   title: str, question: str, assets: Any = None,
                   blocked_by: Any = None,
                   session_id: str = "", input_path: str = "",
                   requirement_id: str = "") -> Dict[str, Any]:
    """**開一張決策票**（規格 §3.3b）。

    - 票一定**掛在地圖上**（`map_id` 必填、地圖要真的存在）。
    - `type` 只能是 `research`／`prototype`／`grilling`／`task`。
    - `blocked_by` 是**擋著這張票的票**（可以多張）。
    - 開出來就是 `status='open'`（**前線票**，見 `ticket_frontier`）。
    - `input_path`（規格 5.4a）：**手工準備票專用**——資料要放的相對路徑；
      填了就啟用投放偵測（5.4b）。路徑不合法 → 退件 `ticket.input_path_invalid`。
    - `requirement_id`（規格 5.1a）：需求沒掛地圖時**自動建一張地圖**再掛票。
    """
    map_id = str(map_id or "").strip()
    ticket_type = str(ticket_type or "").strip()
    title = str(title or "").strip()
    question = str(question or "").strip()
    requirement_id = str(requirement_id or "").strip()
    if ticket_type not in TICKET_TYPES:
        raise ValueError(
            "決策票型別不對（%s）——只能是：%s。"
            % (ticket_type or "（空）", "／".join(TICKET_TYPES)))
    if not title:
        raise ValueError("決策票要有一個給人看的標題——`title` 不能空白。")
    if not question:
        raise ValueError(
            "決策票要寫清楚**要解決的問題**——`question` 不能空白。")
    input_path_text = str(input_path or "").strip()
    path_problem = ticket_input_path_problem(input_path_text)
    if path_problem:
        raise workflow.GuardRejection(
            workflow.GAP_TICKET_INPUT_PATH_INVALID,
            "`%s`：%s" % (workflow.GAP_TICKET_INPUT_PATH_INVALID, path_problem),
            field="input_path", input_path=input_path_text)
    asset_list = [str(item).strip() for item in (assets or []) if str(item).strip()]
    blockers = [str(item).strip() for item in (blocked_by or []) if str(item).strip()]
    with store.tx(conn):
        if requirement_id:
            # **需求掛地圖**（需求已經有地圖就用那張，沒有就自動建一張）。
            map_id = _map_for_requirement(conn, requirement_id)
        elif not map_id:
            raise ValueError(
                "開票要給 `map_id`（票要掛在地圖上）或 `requirement_id`"
                "（引擎會依需求的地圖開票；需求沒地圖會自動建一張）。")
        if conn.execute("SELECT id FROM maps WHERE id = ?",
                        (map_id,)).fetchone() is None:
            raise ValueError(
                "地圖 %s 不存在——票要掛在**真的地圖**上。" % (map_id or "（空）"))
        for blocker in blockers:
            if conn.execute("SELECT id FROM decision_tickets WHERE id = ?",
                            (blocker,)).fetchone() is None:
                raise ValueError(
                    "前置票 %s 不存在——不能被不存在的票擋。" % blocker)
        ticket_id = store.next_id(conn, "ticket", "DT", 3)
        stamp = store.now()
        conn.execute(
            "INSERT INTO decision_tickets(id, map_id, type, title, question, status,"
            " assets, input_path, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ticket_id, map_id, ticket_type, title, question, "open",
             json.dumps(asset_list, ensure_ascii=False),
             input_path_text or None, stamp, stamp))
        for blocker in blockers:
            conn.execute(
                "INSERT INTO ticket_blocks(ticket_id, blocked_by) VALUES (?,?)",
                (ticket_id, blocker))
        store.journal(conn, "ticket.create", ticket_id, session_id=session_id,
                      detail={"map_id": map_id, "type": ticket_type, "title": title,
                              "question": question, "blocked_by": blockers,
                              "input_path": input_path_text,
                              "requirement_id": requirement_id})
    return {"ticket_id": ticket_id, "map_id": map_id, "type": ticket_type,
            "status": "open", "title": title, "question": question,
            "blocked_by": blockers, "assets": asset_list,
            "input_path": input_path_text}


def claim_ticket(conn: sqlite3.Connection, ticket_id: str, seat: str,
                 session_id: str = "") -> Dict[str, Any]:
    """**領一張決策票**（規格 §3.3b 守衛 6）。

    **只有 `status='open'` 且前置票全部 `resolved` 的票能領。**
    已被領走 → `ticket.already_claimed`；前置票還沒解決 → 同樣不准領
    （`details.waiting` 講明在等哪幾張）。
    """
    ticket_id = str(ticket_id or "").strip()
    seat = str(seat or "").strip()
    if not seat:
        raise ValueError("領票要寫明**是誰領的**（席位）。")
    with store.tx(conn):
        row = _ticket_row(conn, ticket_id)
        if row is None:
            raise ValueError("找不到決策票 %s。" % (ticket_id or "（空）"))
        status = str(row["status"] or "")
        if status in TICKET_FINAL_STATUSES:
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_ALREADY_CLOSED,
                "`%s`：這張票**已經是終態**（%s）→ 不准再改它的狀態。"
                "要繼續討論就**開新票**。"
                % (workflow.GAP_TICKET_ALREADY_CLOSED, status),
                field="status", ticket_id=ticket_id, status=status)
        if status == "claimed":
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_ALREADY_CLAIMED,
                "`%s`：這張票**已經被領走了**（%s）→ 別人領的不准再領。"
                % (workflow.GAP_TICKET_ALREADY_CLAIMED,
                   row["claimed_by"] or "（席位不明）"),
                ticket_id=ticket_id, claimed_by=row["claimed_by"] or "")
        waiting = [blocker for blocker in _ticket_blockers(conn, ticket_id)
                   if str(blocker["status"] or "") != "resolved"]
        if waiting:
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_ALREADY_CLAIMED,
                "`%s`：這張票**現在領不走**——前置票還沒解決：%s。"
                "前置票全部 `resolved` 才輪得到這張。"
                % (workflow.GAP_TICKET_ALREADY_CLAIMED,
                   "、".join("%s（%s）" % (item["id"], item["status"])
                             for item in waiting)),
                ticket_id=ticket_id, waiting=[item["id"] for item in waiting])
        conn.execute(
            "UPDATE decision_tickets SET status = 'claimed', claimed_by = ?,"
            " updated_at = ? WHERE id = ?",
            (seat, store.now(), ticket_id))
        store.journal(conn, "ticket.claim", ticket_id, session_id=session_id,
                      detail={"seat": seat})
    return {"ticket_id": ticket_id, "status": "claimed", "claimed_by": seat}


def resolve_ticket(conn: sqlite3.Connection, ticket_id: str, answer: str,
                    human_evidence: str = "", task_id: str = "",
                    session_id: str = "") -> Dict[str, Any]:
    """**解決一張決策票**（規格 §3.3b 守衛 1／2／3／5、§3.3c）。

    守衛（照規格逐條寫死）：
    1. `research` 票：**必須有訪談票被它擋著** → 否則 `ticket.research_without_grilling`。
    2. `grilling`／`prototype` 票：`human_evidence` 必填 → 否則 `ticket.human_evidence_missing`。
    3. `answer` 必填（**所有型別**）→ 否則 `ticket.answer_missing`。
    5. 已是終態的票 → `ticket.already_closed`。
    3.3c：**一棒一票**——同一個 `task_id` 解過一張**非查資料**票就再不准解 → `ticket.one_per_dispatch`。
    """
    ticket_id = str(ticket_id or "").strip()
    answer = str(answer or "").strip()
    human_evidence = str(human_evidence or "").strip()
    task_id = str(task_id or "").strip()
    with store.tx(conn):
        row = _ticket_row(conn, ticket_id)
        if row is None:
            raise ValueError("找不到決策票 %s。" % (ticket_id or "（空）"))
        status = str(row["status"] or "")
        if status in TICKET_FINAL_STATUSES:
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_ALREADY_CLOSED,
                "`%s`：這張票**已經是終態**（%s）→ 不准再改它的狀態。"
                "要繼續討論就**開新票**。"
                % (workflow.GAP_TICKET_ALREADY_CLOSED, status),
                field="status", ticket_id=ticket_id, status=status)
        ticket_type = str(row["type"] or "")
        # (3) `answer` 必填——**所有型別**都適用。
        if not answer:
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_ANSWER_MISSING,
                "`%s`：解決時**沒記下事實**——`answer` 要寫清楚"
                "（資料放哪個路徑、幾列、權限開通了沒…）。"
                % workflow.GAP_TICKET_ANSWER_MISSING,
                field="answer", ticket_id=ticket_id)
        # (2) 要人參與的票 → **人的證據**必填（代理不准代答）。
        if ticket_type in TICKET_HUMAN_TYPES and not human_evidence:
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_HUMAN_EVIDENCE_MISSING,
                "`%s`：這張票**要人參與**（%s）→ 解決時**必須附人的證據**"
                "（`human_evidence`：人的原話或確認紀錄）。**代理不准代答**。"
                % (workflow.GAP_TICKET_HUMAN_EVIDENCE_MISSING, ticket_type),
                field="human_evidence", ticket_id=ticket_id)
        # (1) 查資料票 → 要有訪談票被它擋著。
        if ticket_type == "research" and not _research_feeds_grilling(conn, ticket_id):
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_RESEARCH_WITHOUT_GRILLING,
                "`%s`：這是**查資料票**，但**沒有任何訪談票被它擋著**——"
                "查資料是為了餵訪談決策，查完沒人用就是白查。"
                "要嘛先開出被這張票擋著的訪談票，要嘛這張票本來就不該是查資料票。"
                % workflow.GAP_TICKET_RESEARCH_WITHOUT_GRILLING,
                ticket_id=ticket_id)
        # §3.3c **一棒一票**（查資料票例外：可並行）。
        if not task_id:
            task_id = _dispatch_task_of(conn, session_id)
        if task_id:
            for done_id in _resolved_in_dispatch(conn, task_id):
                done = _ticket_row(conn, done_id)
                if done is None:
                    continue
                if str(done["type"] or "") == "research":
                    continue        # 查資料票可以並行 → 不算破規
                raise workflow.GuardRejection(
                    workflow.GAP_TICKET_ONE_PER_DISPATCH,
                    "`%s`：這一棒**已經解過一張決策票**（%s）——**一棒一票**。"
                    "（查資料票可以並行：查資料是為了餵別人的訪談票。）"
                    "要解另一張 → 交回去，等下一棒。"
                    % (workflow.GAP_TICKET_ONE_PER_DISPATCH, done_id),
                    ticket_id=ticket_id, task_id=task_id, resolved_ticket_id=done_id)
        stamp = store.now()
        conn.execute(
            "UPDATE decision_tickets SET status = 'resolved', answer = ?,"
            " human_evidence = ?, resolved_at = ?, updated_at = ? WHERE id = ?",
            (answer, human_evidence or None, stamp, stamp, ticket_id))
        store.journal(conn, "ticket.resolved", ticket_id, session_id=session_id,
                      detail={"task_id": task_id, "type": ticket_type,
                              "answer": answer, "human_evidence": human_evidence})
        # **票有結果了 → 那一棒（票棒）也收掉**（§3.5b 的棒不能一直占著席位）。
        _close_map_ticket_task(conn, ticket_id)
    return {"ticket_id": ticket_id, "status": "resolved", "type": ticket_type,
            "answer": answer, "human_evidence": human_evidence,
            "resolved_at": stamp, "task_id": task_id}


def close_ticket_oos(conn: sqlite3.Connection, ticket_id: str, reason: str,
                     session_id: str = "") -> Dict[str, Any]:
    """**超界關閉一張決策票**（規格 §3.3b 守衛 4）。

    - **必須附理由** → 理由寫進 `answer` 欄位。
    - 同一張地圖**新增一筆 `fog_items`**：`status='out_of_scope'`、
      `description` 用票的標題、`reason` 用關閉理由。
    - **超界關閉的票不進已定決策清單**（已定決策＝`status='resolved'` 的票）。
    """
    ticket_id = str(ticket_id or "").strip()
    reason = str(reason or "").strip()
    with store.tx(conn):
        row = _ticket_row(conn, ticket_id)
        if row is None:
            raise ValueError("找不到決策票 %s。" % (ticket_id or "（空）"))
        status = str(row["status"] or "")
        if status in TICKET_FINAL_STATUSES:
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_ALREADY_CLOSED,
                "`%s`：這張票**已經是終態**（%s）→ 不准再改它的狀態。"
                "要繼續討論就**開新票**。"
                % (workflow.GAP_TICKET_ALREADY_CLOSED, status),
                field="status", ticket_id=ticket_id, status=status)
        if not reason:
            raise workflow.GuardRejection(
                workflow.GAP_TICKET_ANSWER_MISSING,
                "`%s`：超界關閉**必須附理由**——理由會寫進 `answer` 欄位，"
                "也會寫成地圖上的「確定不做」。"
                % workflow.GAP_TICKET_ANSWER_MISSING,
                field="reason", ticket_id=ticket_id)
        stamp = store.now()
        conn.execute(
            "UPDATE decision_tickets SET status = 'closed_oos', answer = ?,"
            " updated_at = ? WHERE id = ?", (reason, stamp, ticket_id))
        conn.execute(
            "INSERT INTO fog_items(map_id, description, status, reason,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (row["map_id"], row["title"], "out_of_scope", reason, stamp, stamp))
        store.journal(conn, "ticket.close_oos", ticket_id, session_id=session_id,
                      detail={"reason": reason, "map_id": row["map_id"],
                              "title": row["title"]})
        _close_map_ticket_task(conn, ticket_id)
    return {"ticket_id": ticket_id, "status": "closed_oos", "answer": reason,
            "map_id": row["map_id"], "title": row["title"]}


def ticket_frontier(conn: sqlite3.Connection,
                    map_id: str) -> List[Dict[str, Any]]:
    """**前線票清單**（規格 §3.4a）。

    **前線定義寫死**：一張決策票在前線上，當且僅當 `status='open'`，
    且它在 `ticket_blocks` 裡的**全部前置票 `status='resolved'`**。
    （前置票超界關閉也算沒解決 → 被擋的票由重畫地圖棒處理，見 §3.5。）

    排序：依 `created_at` 由舊到新（同秒開的票以編號穩定排序）。
    """
    map_id = str(map_id or "").strip()
    rows = conn.execute(
        "SELECT * FROM decision_tickets WHERE map_id = ? AND status = 'open'"
        " ORDER BY created_at, id", (map_id,)).fetchall()
    frontier: List[Dict[str, Any]] = []
    for row in rows:
        blockers = _ticket_blockers(conn, str(row["id"]))
        if all(str(item["status"] or "") == "resolved" for item in blockers):
            frontier.append(dict(row))
    return frontier


def maps_status(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**地圖現況**（規格 §3.4b）：每張**未清空**地圖列出目的地、狀態、
    前線票數、迷霧數、已解決票數。

    **地圖全清空時這段給空清單，不要省略欄位**——要能一眼看出「真的沒有」。
    """
    rows = conn.execute(
        "SELECT * FROM maps WHERE status <> 'cleared' ORDER BY created_at, id"
    ).fetchall()
    out: List[Dict[str, Any]] = []
    stalled = {str(item["map_id"]) for item in map_stalled_maps(conn)}
    for row in rows:
        map_id = str(row["id"] or "")
        fog = int(conn.execute(
            "SELECT COUNT(*) AS n FROM fog_items WHERE map_id = ? AND status = 'fog'",
            (map_id,)).fetchone()["n"] or 0)
        resolved = int(conn.execute(
            "SELECT COUNT(*) AS n FROM decision_tickets"
            " WHERE map_id = ? AND status = 'resolved'", (map_id,)).fetchone()["n"] or 0)
        item = {
            "id": map_id,
            "destination": row["destination"] or "",
            "status": row["status"] or "",
            "frontier_tickets": len(ticket_frontier(conn, map_id)),
            "fog_items": fog,
            "resolved_tickets": resolved,
        }
        # **畢業不出來**（§3.5c）→ 列入狀態警告 `map_stalled`，等人裁決。
        if map_id in stalled:
            item["stalled"] = True
            item["warning"] = "map_stalled"
        out.append(item)
    return out


# ---------------------------------------------------------------- 探路層：地圖棒
#
# **地圖棒的流程**（規格 §3.5）：畫地圖棒 → 前線派工 → 畢業迷霧棒。
# **與拆單的銜接**（§3.6）：地圖清空才拆單；人可以放棄地圖。

#: **決策票棒的階段名**（規格 §3.5b 只寫「派一棒處理前線第一張票」，
#: 沒有另給階段常數 → 引擎自訂一個，不動 `workflow.py` 的階段常數集）。
STAGE_TICKET = "ticket"

#: **無迷霧不建地圖**的票數上限（規格 §3.5a 寫死 3）。
MAP_NO_FOG_MAX_TICKETS = 3

#: **畢業不出來**幾次就停派（規格 §3.5c 寫死 2）。
RECHART_STALL_LIMIT = 2


def _one_line_text(text: str, limit: int = 120) -> str:
    """把多行文字壓成一行（地圖目的地用）。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _interview_needs_map(interview: Any) -> bool:
    """**這場訪談要不要建地圖**（訪談交件的 `needs_map` 旗標）。"""
    if not isinstance(interview, str) or not interview.strip():
        return False
    try:
        data = json.loads(interview)
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and data.get("needs_map") is True


def _journal_detail(conn: sqlite3.Connection, op: str,
                    target_id: str) -> Dict[str, Any]:
    """**journal 某一筆的 detail 物件**（取最新一筆；沒有回空物件）。"""
    rows = conn.execute(
        "SELECT detail FROM journal WHERE op = ? AND target_id = ? ORDER BY seq DESC",
        (op, target_id)).fetchall()
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict):
            return detail
    return {}


def _journal_field(conn: sqlite3.Connection, op: str, target_id: str,
                   field: str) -> str:
    """從 journal 的 `detail` 取一個欄位（task 表沒有地圖欄位 → 記在 journal）。"""
    rows = conn.execute(
        "SELECT detail FROM journal WHERE op = ? AND target_id = ? ORDER BY seq DESC",
        (op, target_id)).fetchall()
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict) and str(detail.get(field) or ""):
            return str(detail.get(field))
    return ""


def _fog_descriptions(value: Any) -> List[str]:
    """**交件裡的迷霧**（一句話一件；字串或 `{"description": ...}` 都收）。"""
    out: List[str] = []
    for item in (value or []):
        if isinstance(item, dict):
            text = str(item.get("description") or "").strip()
        else:
            text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _resolve_temp_blockers(tickets: List[Dict[str, Any]]
                            ) -> List[List[Tuple[str, Optional[int]]]]:
    """**把 `blocked_by` 的暫時編號解析成票的序號**。

    暫時編號有兩種寫法都收：票自己的 `id`（字串），或它在 `tickets`
    陣列裡的**序號**（1 起算；`blocked_by` 寫數字或數字字串都算）。

    回傳每張票的 `(原字串, 目標序號或 None)`；`None` 代表**指向不存在的票**
    → 守衛 `map.block_unknown`。
    """
    primary: Dict[str, int] = {}
    by_index: Dict[int, int] = {}
    for index, ticket in enumerate(tickets):
        key = str(ticket.get("id") or (index + 1)).strip() or str(index + 1)
        if key not in primary:
            primary[key] = index
        by_index.setdefault(index + 1, index)
    resolved: List[List[Tuple[str, Optional[int]]]] = []
    for _index, ticket in enumerate(tickets):
        blockers: List[Tuple[str, Optional[int]]] = []
        raw = ticket.get("blocked_by")
        for item in (raw if isinstance(raw, list) else []):
            text = str(item).strip()
            target: Optional[int] = None
            if isinstance(item, bool):
                text = str(item)
            elif isinstance(item, int):
                target = by_index.get(item)
            else:
                if text in primary:
                    target = primary[text]
                elif text.isdigit():
                    target = by_index.get(int(text))
            blockers.append((text, target))
        resolved.append(blockers)
    return resolved


def _has_block_cycle(tickets: List[Dict[str, Any]],
                     blockers: List[List[Tuple[str, Optional[int]]]]) -> List[str]:
    """**票之間有沒有互相擋成環**（拓撲排序判法同 2.1b）。

    **有沒有環**用 `workflow.interview_has_block_cycle`（Kahn 拓撲排序）判；
    **哪幾張票在環上**另外算出來（退件訊息要指名，不能只說「有環」）。
    回傳成環票的標示清單；沒有成環回傳空清單。
    """
    nodes: List[Dict[str, Any]] = []
    for index, _ticket in enumerate(tickets):
        deps = [str(target) for _ref, target in blockers[index]
                if target is not None]
        nodes.append({"id": str(index), "deps": deps})
    if not workflow.interview_has_block_cycle(nodes):
        return []
    deps_by_index: Dict[int, List[int]] = {}
    for index, _ticket in enumerate(tickets):
        deps_by_index[index] = [target for _ref, target in blockers[index]
                                if target is not None]

    def reachable(start: int) -> Set[int]:
        seen: Set[int] = set()
        stack = list(deps_by_index.get(start, []))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(deps_by_index.get(node, []))
        return seen

    return [_ticket_label(tickets[index], index)
            for index in range(len(tickets))
            if index in reachable(index)]


def _ticket_label(ticket: Dict[str, Any], index: int) -> str:
    """**票的標示**（給退件訊息指名用）。"""
    title = str(ticket.get("title") or "").strip()
    if title:
        return "第 %d 張（%s）" % (index + 1, title)
    return "第 %d 張" % (index + 1)


def _fog_too_sharp(description: str) -> bool:
    """**這條迷霧講得太鋒利嗎**（規格 §3.5a 守衛 4）。

    判法寫死：**同時**含問號（「？」或「?」）與選項字樣（「還是」或「或」）。
    **這是文字啟發式、會誤判** → 守衛訊息要寫明怎麼改寫描述即可通過。
    """
    text = str(description or "")
    has_question = ("？" in text) or ("?" in text)
    has_option = ("還是" in text) or ("或" in text)
    return has_question and has_option


def _map_fog_rows(conn: sqlite3.Connection, map_id: str) -> List[Dict[str, Any]]:
    """**這張地圖還在迷霧中的項目**（`status='fog'`）。"""
    rows = conn.execute(
        "SELECT id, description FROM fog_items WHERE map_id = ? AND status = 'fog'"
        " ORDER BY id", (map_id,)).fetchall()
    return [dict(row) for row in rows]


def _map_settled_decisions(conn: sqlite3.Connection, map_id: str) -> List[Dict[str, Any]]:
    """**已定決策**（已解決的票）：標題、問題、答案。"""
    rows = conn.execute(
        "SELECT id, title, question, answer FROM decision_tickets"
        " WHERE map_id = ? AND status = 'resolved' ORDER BY created_at, id",
        (map_id,)).fetchall()
    return [dict(row) for row in rows]


def _close_map_ticket_task(conn: sqlite3.Connection, ticket_id: str) -> str:
    """**票有結果了 → 收掉那一棒**（票棒開著的話，席位會一直被占住）。

    票解掉（`resolved`）或超界關閉（`closed_oos`）時呼叫。
    """
    rows = conn.execute(
        "SELECT detail FROM journal WHERE op = 'map.ticket.dispatch' ORDER BY seq"
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, dict):
            continue
        if str(detail.get("ticket_id") or "") != str(ticket_id):
            continue
        task_id = str(detail.get("task_id") or "")
        if not task_id:
            continue
        task = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None or str(task["status"] or "") != "open":
            continue
        store.mark_task_done(conn, task_id)
        store.journal(conn, "map.ticket.close", task_id,
                      detail={"ticket_id": str(ticket_id), "task_id": task_id})
        return task_id
    return ""


def _map_ticket_tasks(conn: sqlite3.Connection, map_id: str) -> List[Dict[str, Any]]:
    """**這張地圖上正在跑的票棒**（journal 是唯一出處：task 表沒有地圖欄位）。

    回傳每筆 `{"task_id", "ticket_id", "type"}`——task 還開著才算數。
    """
    out: List[Dict[str, Any]] = []
    rows = conn.execute(
        "SELECT detail FROM journal WHERE op = 'map.ticket.dispatch' ORDER BY seq"
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, dict):
            continue
        if str(detail.get("map_id") or "") != str(map_id):
            continue
        task_id = str(detail.get("task_id") or "")
        if not task_id:
            continue
        task = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None or str(task["status"] or "") != "open":
            continue
        out.append({"task_id": task_id,
                    "ticket_id": str(detail.get("ticket_id") or ""),
                    "type": str(detail.get("ticket_type") or "")})
    return out


def _map_ticket_prompt_text(task_id: str, map_id: str, destination: str,
                             ticket: Dict[str, Any],
                             decisions: List[Dict[str, Any]],
                             fog: List[Dict[str, Any]],
                             role: str) -> str:
    """**決策票棒的派工提示詞**（規格 §13：派工提示詞**組裝處在 engine.py**）。

    帶：地圖目的地、已定決策清單（已解決票的標題加答案摘要）、本票的問題與型別、
    迷霧清單（只讀）。**要人參與的票明示不准代答**。
    """
    ticket_type = str(ticket.get("type") or "")
    human = ticket_type in ("grilling", "prototype")
    type_label = {"research": "查資料", "prototype": "原型",
                  "grilling": "訪談", "task": "手工準備"}.get(ticket_type, ticket_type)
    lines = [
        "【FBF ENGINE 決策票】",
        "task_id: %s" % task_id,
        "role: %s" % role,
        "",
        "這一棒只處理**這一張決策票**。",
        "",
        "## 地圖目的地",
        "%s（地圖 %s）" % (destination or "（未填）", map_id),
        "",
        "## 這一張票",
        "- 票號：%s" % (ticket.get("id") or ""),
        "- 型別：%s（%s）" % (type_label, ticket_type),
        "- 問題：%s" % (ticket.get("question") or ""),
        "",
        "## 已定決策（別重複問過的）",
    ]
    if decisions:
        for decision in decisions:
            lines.append("- 決定：%s" % (decision.get("title") or ""))
            lines.append("  答案：%s" % (decision.get("answer") or ""))
    else:
        lines.append("（沒有）")
    lines += ["", "## 還在迷霧（只讀）"]
    if fog:
        for item in fog:
            lines.append("- %s" % (item.get("description") or ""))
    else:
        lines.append("（沒有）")
    lines += [
        "",
        "## 交件",
        "呼叫 fbflow_ticket_resolve(ticket_id=\"%s\", answer=\"…\"%s)："
        % (ticket.get("id") or "",
           ", human_evidence=\"…\"" if human else ""),
        "- `answer` 必填（**所有型別**）：寫清楚你**記下了什麼事實**"
        "（資料放哪、幾列、權限開通了沒…）。",
    ]
    if human:
        lines.append("- **這一票要人參與 → 代理不准代答**："
                     "`human_evidence` 必填（人的原話或確認紀錄）。")
    else:
        lines.append("- 查資料票：查完把**資料放哪、幾列**寫在 `answer` 裡。")
    lines += ["", "讀正本（唯讀）：", "  fbflow_status()", ""]
    return "\n".join(lines)


def _map_is_stalled(conn: sqlite3.Connection, map_id: str) -> bool:
    """**這張地圖「畢業不出來」了嗎**（規格 §3.5c）。

    查**最近兩筆** `map.recharted`：兩筆都是「交完迷霧還在、前線還空」
    → 停派，列入狀態警告 `map_stalled`，等人裁決。
    """
    rows = conn.execute(
        "SELECT detail FROM journal WHERE op = 'map.recharted' ORDER BY seq DESC"
    ).fetchall()
    recent: List[bool] = []
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, dict):
            continue
        if str(detail.get("map_id") or "") != str(map_id):
            continue
        recent.append(bool(detail.get("stalled")))
        if len(recent) >= RECHART_STALL_LIMIT:
            break
    return len(recent) >= RECHART_STALL_LIMIT and all(recent)


def _note_map_stalled(conn: sqlite3.Connection, map_id: str) -> None:
    """**把「畢業不出來」記下來**（journal 留痕，人事後查得到）。"""
    if _journal_field(conn, "map.stalled", map_id, "map_id"):
        return
    with store.tx(conn):
        store.journal(conn, "map.stalled", map_id,
                      detail={"map_id": map_id, "limit": RECHART_STALL_LIMIT,
                              "warning": "map_stalled",
                              "note": "連續 %d 次畢業迷霧棒交完，迷霧還在、"
                                      "前線還空 → 停派，等人裁決。"
                                      % RECHART_STALL_LIMIT})


def map_stalled_maps(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**畢業不出來的地圖**（規格 §3.5c）：狀態警告 `map_stalled` 的內容。"""
    out: List[Dict[str, Any]] = []
    for row in conn.execute(
            "SELECT id, destination FROM maps WHERE status = 'walking'"
            " ORDER BY created_at, id").fetchall():
        map_id = str(row["id"])
        if not _map_is_stalled(conn, map_id):
            continue
        out.append({"map_id": map_id,
                    "destination": str(row["destination"] or ""),
                    "warning": "map_stalled",
                    "dispatches": RECHART_STALL_LIMIT})
    return out


def _fog_ref(item: Dict[str, Any]) -> Optional[int]:
    """**交件裡的迷霧編號**（`fog_id` 或 `id` 都收）。"""
    for key in ("fog_id", "id"):
        value = item.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _abandoned_requirement_ids(conn: sqlite3.Connection) -> Set[str]:
    """**被放棄過的需求**（放棄過就不再重開地圖）。"""
    out: Set[str] = set()
    for row in conn.execute(
            "SELECT detail FROM journal WHERE op = 'map.abandoned'").fetchall():
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict):
            out.update(str(item) for item in (detail.get("requirements") or []))
    return out


def _cancel_map_tasks(conn: sqlite3.Connection, map_id: str) -> List[str]:
    """**地圖上還開著的棒 → 作廢**（放棄地圖時呼叫）。

    放棄了還讓那些棒跑著 → 席位一直被占住、整條流程卡住。
    """
    task_ids: List[str] = []
    for op in ("map.chart.dispatch", "map.rechart.dispatch", "map.ticket.dispatch"):
        rows = conn.execute(
            "SELECT detail FROM journal WHERE op = ? ORDER BY seq", (op,)).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict):
                continue
            if str(detail.get("map_id") or "") != str(map_id):
                continue
            task_id = str(detail.get("task_id") or "")
            if not task_id or task_id in task_ids:
                continue
            task = conn.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task is None or str(task["status"] or "") != "open":
                continue
            store.cancel_task(conn, task_id)
            task_ids.append(task_id)
    if task_ids:
        store.journal(conn, "map.task.cancelled", map_id,
                      detail={"map_id": map_id, "tasks": task_ids})
    return task_ids


def abandon_map(conn: sqlite3.Connection, map_id: str, reason: str,
                session_id: str = "") -> Dict[str, Any]:
    """**放棄一張地圖**（規格 §3.6b）。

    - **只有人透過規劃者轉達才能放棄**（工具端擋角色），**參數必填 `reason`**。
    - 地圖 `status` 改 `abandoned`、需求 `map_id` 清空 → **拆單閘門解除**。
    - **這張地圖上還開著的棒作廢**（不然席位一直被占住）。
    - journal 記 `map.abandoned` 含理由。
    - **已解決的票與決策紀錄保留，不刪除。**
    """
    map_id = str(map_id or "").strip()
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError(
            "放棄地圖**必須附理由**——理由會寫進 journal，"
            "人事後查得到是誰、為什麼放棄。")
    with store.tx(conn):
        row = conn.execute(
            "SELECT id, status FROM maps WHERE id = ?", (map_id,)).fetchone()
        if row is None:
            raise ValueError("找不到地圖 %s。" % (map_id or "（空）"))
        stamp = store.now()
        conn.execute(
            "UPDATE maps SET status = 'abandoned', updated_at = ? WHERE id = ?",
            (stamp, map_id))
        requirements = [str(item["id"]) for item in conn.execute(
            "SELECT id FROM requirements WHERE map_id = ? ORDER BY id",
            (map_id,)).fetchall()]
        conn.execute("UPDATE requirements SET map_id = NULL WHERE map_id = ?",
                     (map_id,))
        cancelled = _cancel_map_tasks(conn, map_id)
        store.journal(conn, "map.abandoned", map_id, session_id=session_id,
                      detail={"map_id": map_id, "reason": reason,
                              "requirements": requirements,
                              "cancelled_tasks": cancelled,
                              "note": "已解決的票與決策紀錄保留，不刪除。"})
    return {"map_id": map_id, "status": "abandoned", "reason": reason,
            "requirements": requirements, "cancelled_tasks": cancelled}


# ---------------------------------------------------------------- 邊做邊改（規格 §4.1／§4.2）
#
# **工單前線**（§4.1）：待辦、沒被取代、且前置全部結案的工單。
# **重規劃棒**（§4.2）：照已完成的內容重排工單——新增／取代／取消。

#: **重規劃的節流門檻**（規格 §4.2a **寫死 3 張**）。
#:
#: 距離上一棒重規劃之後結案的工單數少於這個數 → 不再派（避免每結案一張就派一棒）。
#: **里程碑完成觸發不受這個節流限制**（規格 §4.2a 明寫）。
REPLAN_CLOSED_THRESHOLD = 3


def _work_is_superseded(row: Any) -> bool:
    """**這張工單還活著嗎**（沒被取代、也沒被取消）。

    `works.superseded_by` 存的是 **JSON 陣列**：
    - 取代（§4.3）→ `["W-003"]`
    - **純取消**（§4.3a）→ `"[]"`（空陣列，但 `supersede_reason` 有字）

    → **判「已被取代」不能只看是不是空字串**：取消的單 `superseded_by` 是 `"[]"`，
    但它同樣**不再被派工、也不再是前線**。
    這裡沿用引擎既有的判定慣例（`COALESCE(superseded_by, '') = ''` 才算活著，
    見 `store.SQL_WORK_COUNT_LIVE`），不另立一套。
    """
    return bool(str(row["superseded_by"] or "").strip())


def _work_dependencies_settled(conn: sqlite3.Connection, row: Any) -> bool:
    """**這張工單的前置都結案了嗎**（規格 §4.1a）。

    任一前置**未結案**或**已被取代** → 這張不在前線。
    **前置查不到**（編號不存在）→ 也不在前線（沒有可等的東西）。
    """
    raw = str(row["depends_on"] or "").strip()
    if not raw:
        return True
    try:
        dependencies = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(dependencies, list):
        return False
    for dependency in dependencies:
        dep_id = str(dependency or "").strip()
        if not dep_id:
            return False
        dep = conn.execute(
            "SELECT state, superseded_by FROM works WHERE id = ?",
            (dep_id,)).fetchone()
        if dep is None:
            return False
        if str(dep["state"] or "") != workflow.CLOSED:
            return False
        if _work_is_superseded(dep):
            return False
    return True


def work_frontier(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**工單前線**（規格 §4.1a）。

    **定義寫死**：一張工單在工單前線上，當且僅當

    1. 狀態是待辦（`workflow.BACKLOG`）；
    2. **未被取代**（也沒被取消）；
    3. `depends_on` 裡的**全部**工單都已結案。

    排序：依 `created_at` 由舊到新（同秒開的以編號穩定排序）。
    """
    rows = conn.execute(
        "SELECT * FROM works WHERE state = ? ORDER BY created_at, id",
        (workflow.BACKLOG,)).fetchall()
    frontier: List[Dict[str, Any]] = []
    for row in rows:
        if _work_is_superseded(row):
            continue
        if not _work_dependencies_settled(conn, row):
            continue
        frontier.append(dict(row))
    return frontier
