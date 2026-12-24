"""**FBF 辦公室**：把 live 工作流狀態套上「點陣小人辦公室」的視覺。

## 為什麼有這一支

業主定案的視覺（`design/pixel-office-concept.html`，v4.2）本來是**概念圖**：
資料是模擬的、事件是隨機的。要讓它有價值，就得把「模擬資料」換成
**live 正本裡的真實狀態**——這就是「套上工作流的皮」。

## 這一頁顯示什麼

| 畫面 | 真實資料 |
|---|---|
| 一張桌 ＝ 一個席位 | `roles`（角色／席位代號／綁定的 session） |
| 小人在敲鍵盤 ＝ 手上有一棒 | `tasks`（該 session 名下 status=open 的 task） |
| 名牌下方小字 ＝ 正在做哪一張單 | 該 task 對應的工單／ISSUE 與棒別 |
| 左牆進度條 ＝ 整體進度 | 工單已結案比例 |
| 左牆里程碑節點 ＝ 里程碑 | `milestones`（state=done） |
| 右牆待人類裁決 ＝ 真的待裁決 | `works`／`issues` 的 `awaiting_human` |
| 文書信封飛出 ＝ 交件事件 | `submissions`（最近幾筆） |
| **頁面一級清單「⚠ 需要你裁決」** ＝ 同一份待裁決清單，但用 HTML 明列 | 同上（`pendingHuman`）＋白話原因＋可複製的裁決命令 |

## 為什麼要有一級清單（2026-12-15，live 實測）

**病根**：待裁決清單原本**只**畫在 canvas 的右牆看板上——斜的、小的、
要自己找到那一塊。使用者實際回報：「網頁上我沒看到有什麼需要等我裁決」。
旁邊的「需要人回覆」（產能諮詢）反而是 HTML 明列的 → 對比之下更找不到。

**解法**：同一份資料**再**用 HTML 明列一份，放在畫布正上方、開頁就看到：
單號＋標題＋**白話原因**＋三個可一鍵複製的裁決命令。
視覺幾何不動（canvas 只是多一個入口，不是唯一入口）。

## 邊界（重要）

- **唯讀**：不寫正本、不拿租約、不打擾任何 session。
- **裁決不在網頁上做**：引擎的裁決入口（`awaiting resolve`）只開放給人類控制面
  （CLI），不掛在 session 面上。頁面上的「待裁決」項目可點擊，
  但面板只給出**裁決命令**；要真的在網頁上裁決，必須另外開一個明確授權的
  寫入端點（預留 `/api/office/decision`，本版回 501＝尚未開放）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

from . import engine, hostterm, platform, project, store, workflow

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790

#: 辦公室位址登記檔（**執行期狀態，不是正本**）。
#:
#: 為什麼需要：辦公室是 `fbf.py office` 起的**另一個行程**，網址只有那個行程知道。
#: session 從 MCP 看不到它 → 人問「辦公室在哪」時，PLANNER 答不出來。
#: 這裡把位址寫進全域狀態檔（同 `~/.fbflow` 的其他執行期資料），
#: 讓 `fbflow_status` 能回報網址；**不寫正本**（辦公室對正本仍是唯讀的）。
#:
#: 位置可用 `FBF_OFFICE_REGISTRY` 覆寫——測試用它把登記檔指到暫存目錄，
#: 不然每次跑測試都會動到使用者家目錄裡的狀態檔。
OFFICE_REGISTRY_FILE = "office.json"
ENV_OFFICE_REGISTRY = "FBF_OFFICE_REGISTRY"


def registry_path() -> str:
    """位址登記檔路徑（全域執行期狀態）。"""
    override = os.environ.get(ENV_OFFICE_REGISTRY, "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(project.global_state_dir(), OFFICE_REGISTRY_FILE)


def _read_registry() -> Dict[str, Any]:
    try:
        with open(registry_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_registry(data: Dict[str, Any]) -> None:
    path = registry_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")


def register_office(root: str, url: str) -> None:
    """登記「這個專案的辦公室開在哪」。"""
    key = os.path.abspath(os.path.expanduser(root))
    data = _read_registry()
    data[key] = {"url": url, "pid": os.getpid(),
                 "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    _write_registry(data)


def unregister_office(root: str) -> None:
    """辦公室停了 → 拿掉登記（不留死網址）。"""
    key = os.path.abspath(os.path.expanduser(root))
    data = _read_registry()
    if key in data:
        del data[key]
        _write_registry(data)


def _pid_alive(pid: int) -> bool:
    """這個 pid 還活著嗎？（辦公室可能被強制中止，登記就變成死網址。）"""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 存在但不是我們的行程 → 算活著（不要亂判）。
        return True
    except OSError:
        return False
    return True


def lookup_office(root: str) -> Dict[str, Any]:
    """這個專案的辦公室現在開著嗎？網址是多少？

    **沒起就回 `{"running": False, "url": ""}`**——不要猜網址，
    也不要讓人拿到一個打不開的位址。

    **辦公室被強制中止時**（行程被殺、機器重開）登記會變成死網址 →
    這裡查 pid 是否還活著，死了就算沒開（並順手清掉那筆死登記）。
    """
    key = os.path.abspath(os.path.expanduser(root))
    registry = _read_registry()
    record = registry.get(key)
    if not isinstance(record, dict):
        return {"running": False, "url": ""}
    url = str(record.get("url") or "")
    pid = int(record.get("pid") or 0)
    if not url or not _pid_alive(pid):
        registry.pop(key, None)
        _write_registry(registry)
        return {"running": False, "url": ""}
    return {"running": True, "url": url, "pid": pid,
            "started_at": str(record.get("started_at") or "")}


#: 角色 → 中文名（名牌上顯示）
ROLE_NAMES: Dict[str, str] = {
    "PLANNER": "規劃",
    "THINKER": "思考",
    "WORKER": "施工",
}

#: 角色 → 配色（同角色多席時依序取用；視覺定案的配色）
ROLE_STYLES: Dict[str, List[Dict[str, str]]] = {
    "PLANNER": [{"hair": "#2b2b2b", "shirt": "#e53b44"},
                {"hair": "#5d275d", "shirt": "#ff77a8"}],
    "THINKER": [{"hair": "#7a4a21", "shirt": "#41a6f6"},
                {"hair": "#5d275d", "shirt": "#38b6c9"}],
    "WORKER": [{"hair": "#14141f", "shirt": "#57b84a"},
               {"hair": "#b55088", "shirt": "#f5b942"},
               {"hair": "#8a6d3b", "shirt": "#e8e8f0"}],
}

#: 席位的顯示順序（規劃 → 思考 → 施工）
ROLE_ORDER = {"PLANNER": 0, "THINKER": 1, "WORKER": 2}

#: 待人裁決的原因代碼 → 白話說明。
#:
#: **為什麼要翻成白話**：右牆看板只有 14 個字的空間，
#: `submit_rejected` 這種代碼對人沒有意義；人要知道自己該做什麼。
REASON_LABELS: Dict[str, str] = {
    "submit_rejected": "同一棒退件次數已達上限（引擎不再自動重派），要你裁決要不要再給一次機會。",
    "stalled_limit": "這一棒連續逾時收掉達上限，引擎不再自動重派，要你裁決。",
    "receipt_timeout": "交件回執一直核不過（多半是證據視窗截斷，不是角色沒做），要你裁決要不要繼續等。",
    "rework_limit": "重工次數已達上限，剩下做不完的部分要你裁決能不能繞過。",
    "issue_return_limit": "ISSUE 退回次數已達上限，要你裁決。",
    "threshold_limit": "門檻需要人核准修訂。",
}

#: 待人裁決時人能選的處置（**引擎只認這三個**）。
DECISION_OPTIONS: List[Dict[str, str]] = [
    {"action": "revise", "label": "再給一次機會（同一棒重做）",
     "hint": "版本 +1、重工計數歸零、換新 task 讓角色重交同一棒。"},
    {"action": "grant_more", "label": "給更多機會（回到解法設計）",
     "hint": "清停等、計數歸零，退回 rework_design 從解法重來。"},
    {"action": "abort", "label": "收掉這張單（不算完成）",
     "hint": "直接 closed；理由會被結案層認成「人親自裁決收掉」。"},
]


def _page_html() -> str:
    """套皮頁面（視覺定案 + 真實資料層）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "office_page.html")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


PAGE_HTML = _page_html()


# ---------------------------------------------------------------- 狀態收集

def _seat_name(conn: sqlite3.Connection, session_id: str) -> str:
    """session id → 席位代號（找不到就回 session id 開頭那一段）。"""
    if not session_id:
        return ""
    row = conn.execute(
        "SELECT short_name FROM roles WHERE session_id = ?", (session_id,)).fetchone()
    if row is not None:
        return row["short_name"] or ""
    return session_id[:8]


#: **實質工作棒**＝會讓那個席位真的在做事的那一棒。
#:
#: 為什麼要特別排除 `capacity`（產能諮詢）：那一棒是**引擎在問人要不要加席位**，
#: 席位收到後通常只是回一句「照現況」——它**不是手上有一張單在做**。
#: 把它算成「工作中」＝畫面在說謊（實測 2026-12-15：P1 被畫成在敲鍵盤，
#: 其實它只是待著回覆產能諮詢）。
WORK_STAGES = set(workflow.WORK_STATES) | set(workflow.ISSUE_STATES) | {
    workflow.STAGE_PROJECT_REVIEW, workflow.STAGE_POST_CLOSE,
}

#: 宿主 session 掃描結果的快取（秒）。掃描不便宜，頁面每 4 秒就拉一次狀態。
_HOST_PRESENCE_TTL = 5.0
_presence_cache: Dict[str, Any] = {"at": 0.0, "busy": {}}
_presence_lock = threading.Lock()

#: 宿主說這個席位「有事在跑」的原因 → **白話**（頁面直接顯示）。
BUSY_REASONS = {
    "turn": "回合進行中",
    "background": "背景工作未完",
    "turn+background": "回合進行中＋背景工作未完",
}


def _seat_busy_map(conn: sqlite3.Connection) -> Dict[str, str]:
    """哪些席位**此刻**在宿主裡有事在跑 → `handle → 原因代碼`。

    「手上有一棒」與「正在跑」是兩件事：
    - 手上有一棒 → 畫面上的小人**在敲鍵盤**（真的有事做）。
    - 手上沒棒但正在跑 → 忙碌燈亮（可能在回覆、可能在收合、可能在跑背景工作）。

    ## 兩層訊號（2026-12-16 live 實測）

    - 宿主 agent 狀態 busy → **回合**正在跑（需要整批掃描）。
    - 宿主終端「不 idle」→ **還有活**（背景 bash／子代理還在跑）。
      ⚠️ **這一層不依賴整批掃描**：它是一次 per-terminal 查詢 →
      掃描逾時（live 實測 15:41 三次各 20 秒、0 筆）時，
      頁面仍然能說出「誰還在跑背景工作」，不會把忙碌畫成待機。

    ⚠️ **回合結束不等於閒著**：live 實測 W1 的回合結束了，它的向量建置還在背景跑
    → 舊版頁面把它畫成「待機」＝**說謊**。所以多問一層終端閒置。
    """
    now = time.time()
    with _presence_lock:
        if now - float(_presence_cache["at"]) < _HOST_PRESENCE_TTL:
            return dict(_presence_cache["busy"])
        # ⚠️ **掃描在鎖裡做**：頁面每 4 秒就拉一次狀態，
        # 而掃描在機器很忙時要 20 秒（live 實測 2026-12-16）。
        # 鎖外做 → 每次輪詢都開一個掃描 → 五個掃描同時打宿主 → 更慢。
        # 鎖內做 → 後到的請求等前一個算完，然後直接吃新鮮的快取。
        # **要問的終端**：角色表裡所有宿主 handle（不看掃描結果）。
        handles = set()
        for row in conn.execute(
                "SELECT session_id FROM roles WHERE session_id IS NOT NULL"
                "   AND session_id <> ''"):
            handle = row["session_id"] or ""
            if platform.is_host_handle(handle):
                handles.add(handle)
        busy: Dict[str, str] = {}
        turn: set = set()
        if handles:
            try:
                rows = platform.scan_host_sessions()
            except Exception:  # noqa: BLE001——查不到就當不知道，不影響其他資訊
                rows = []
            for handle in handles:
                try:
                    presence = platform.hostterm.presence_of_handle(rows, handle)
                except Exception:  # noqa: BLE001
                    presence = ""
                if presence == "busy":
                    turn.add(handle)
        for handle in handles:
            # **終端還有沒有活**（背景工作／子代理）——回合結束也可能在跑。
            try:
                background = platform.hostterm.tui_idle(handle) == "busy"
            except Exception:  # noqa: BLE001
                background = False
            if handle in turn or background:
                busy[handle] = ("turn+background" if (handle in turn and background)
                                else ("turn" if handle in turn else "background"))
        _presence_cache["at"] = now
        _presence_cache["busy"] = busy
        return dict(busy)


def _waiting_works(conn: sqlite3.Connection,
                    busy_map: Dict[str, str]) -> List[Dict[str, Any]]:
    """**哪些工單在等某個席位**（頁面要說出「誰卡住誰」）。

    規則與引擎同一套（DEC-050）：同一張單只能一個人做 →
    引擎會**等原席位**，不會派給別人。

    這裡算的是「**沒有任何開著的棒**（沒人在做）但單子還沒結案」的工單，
    而且要說清楚**它在等誰**：

    - **原席位還在** → 引擎在等那個人 → 寫出那個人的席位代號。
    - **原席位不在了**（關掉／被釋放）→ 引擎的歸屬鎖失效 →
      會照一般規則挑**一個空閒的同角色席位** → 說「等一個空閒的 WORKER」，
      **不是**「沒有可用席位」（那是另一種卡住，要分開講）。
    - **那個角色一個席位都沒有** → 真的「沒有可用席位」。

    ⚠️ 判準跟引擎共用 `engine.owner_session_for()`／`engine.role_of_stage()`
    ——**畫面不能說謊**。
    """
    out: List[Dict[str, Any]] = []
    rows = conn.execute(
        "SELECT id, title, state, assigned_role FROM works"
        " WHERE state <> ? AND COALESCE(awaiting_human, 0) = 0"
        "   AND COALESCE(superseded_by, '') = ''"
        "   AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.work_id = works.id"
        "                   AND t.status = 'open')", (workflow.CLOSED,)).fetchall()
    for row in rows:
        stage = row["state"] or ""
        owner = engine.owner_session_for(conn, "work", row["id"], stage)
        seat = None
        if owner:
            seat = conn.execute(
                "SELECT short_name, role, session_id FROM roles"
                " WHERE session_id = ? AND status = 'active'", (owner,)).fetchone()
        reason = ""
        waiting_for = ""
        no_seat = False
        if seat is not None:
            # **原席位還在** → 引擎在等它。
            waiting_for = seat["short_name"] or ""
            reason = BUSY_REASONS.get(busy_map.get(owner or "", ""), "") or "等原席位"
        else:
            # **原席位不在了** → 鎖失效 → 引擎照一般規則挑一個空閒的同角色席位。
            role = engine.role_of_stage("work", stage)
            candidates = conn.execute(
                "SELECT short_name, session_id FROM roles"
                " WHERE role = ? AND status = 'active'"
                "   AND session_id IS NOT NULL AND session_id <> ''",
                (role,)).fetchall()
            if candidates:
                reason = "等一個空閒的 %s" % (role or "席位")
                busy_ones = [c["short_name"] for c in candidates
                             if busy_map.get(c["session_id"] or "")]
                if busy_ones:
                    reason += "（%s 在忙）" % "、".join(busy_ones)
            else:
                reason = "沒有可用席位"
                no_seat = True
        out.append({
            "id": row["id"],
            "title": row["title"] or "",
            "state": stage,
            "seat": waiting_for,
            "role": (row["assigned_role"] or ""),
            "reason": reason,
            "noSeat": no_seat,
        })
    return out


def clear_presence_cache() -> None:
    """清掉宿主忙碌判斷的快取（測試用；引擎不需要）。"""
    with _presence_lock:
        _presence_cache["at"] = 0.0
        _presence_cache["busy"] = {}


def _style_for(role: str, index: int) -> Dict[str, str]:
    styles = ROLE_STYLES.get((role or "").upper()) or ROLE_STYLES["WORKER"]
    return styles[index % len(styles)]


def _work_title(conn: sqlite3.Connection, work_id: str, issue_id: str) -> Dict[str, Any]:
    """那一棒的工單／ISSUE 資訊（給名牌下方的小字）。"""
    if work_id:
        row = conn.execute(
            "SELECT id, title, state FROM works WHERE id = ?", (work_id,)).fetchone()
        if row is not None:
            return {"id": row["id"], "title": row["title"] or "", "state": row["state"]}
    if issue_id:
        # ⚠️ **ISSUE 沒有 `title` 欄位**（它的文字在 `problem`）。
        # 寫成 `title` 會讓整個 state API 爆掉（sqlite: no such column: title）
        # → 辦公室頁面整個空白（live 實測 2026-12-16）。
        row = conn.execute(
            "SELECT id, problem, state FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if row is not None:
            return {"id": row["id"], "title": row["problem"] or "",
                    "state": row["state"]}
    return {}


#: 送出問題的狀態（記憶體）。
#:
#: **為什麼要另外記**：送出在**背景執行**（宿主 CLI 最多等 120 秒）→
#: HTTP 必須立刻回應 → 投遞結果只能另外記，頁面下一次更新再看。
_ask_status: Dict[str, Dict[str, Any]] = {}
_ask_lock = threading.Lock()


def _record_ask(target_id: str, status: Dict[str, Any]) -> None:
    with _ask_lock:
        _ask_status[target_id] = status


def _ask_state(target_id: str) -> Dict[str, Any]:
    with _ask_lock:
        return dict(_ask_status.get(target_id) or {})


def _pending_item(kind: str, target_id: str, title: str, state: str,
                  reason: str, updated_at: str, count: int,
                  assigned_session: str = "") -> Dict[str, Any]:
    """一筆待人裁決（給右牆看板與頁面的一級清單用）。

    **為什麼要帶那麼多欄位**：右牆看板只有 14 個字，
    但人要判斷「要不要裁決、裁決什麼」需要的是**原因的白話說明**
    與**可以直接複製執行的命令**——那是 `commands` 這兩欄的用途。
    """
    commands = []
    for opt in DECISION_OPTIONS:
        commands.append({
            "action": opt["action"],
            "label": opt["label"],
            "hint": opt["hint"],
            "cmd": ('python3 fbf.py awaiting resolve --id %s --action %s '
                    '--reason "<你的理由>"' % (target_id, opt["action"])),
        })
    return {
        "id": target_id, "kind": kind,
        "label": "%s %s" % (target_id, (title or "")[:14]),
        "title": title or "",
        "state": state or "",
        "reason": reason or "", "urgent": True,
        "reasonText": REASON_LABELS.get(reason or "", ""),
        "updatedAt": updated_at or "",
        "reworkCount": count,
        "commands": commands,
        "assignedSession": assigned_session or "",
    }


# ---------------------------------------------------------------- 停滯原因鏈

#: `read_agent`（讀宿主 session 的對話紀錄）是 CLI 呼叫，不便宜 → 快取幾秒。
_AGENT_MSG_TTL = 5.0
_agent_cache: Dict[str, Any] = {"at": 0.0, "data": {}}
_agent_lock = threading.Lock()


def _role_messages(session_id: str, limit: int = 4) -> List[Dict[str, Any]]:
    """這個 session 最近說的話（**它自己怎麼解釋**）。

    **為什麼要這個**：人要裁決前得先知道「為什麼停住」。
    引擎的退件紀錄講的是「哪條規則被擋」，不是「發生了什麼事」；
    真正把事情講清楚的常常是角色自己的說明（PLANNER 在回覆裡就寫了
    「這次把改動全部放在 method 和 scope」）→ 那才是人要看的。

    **查不到就回空清單**——寧可沒有，也不要拿別人的紀錄當它的。
    """
    if not session_id:
        return []
    now = time.time()
    with _agent_lock:
        if now - float(_agent_cache["at"]) < _AGENT_MSG_TTL:
            cached = _agent_cache["data"].get(session_id)
            if cached is not None:
                return list(cached)
    out: List[Dict[str, Any]] = []
    try:
        rows = platform.scan_host_sessions()
    except Exception:  # noqa: BLE001
        rows = []
    agent_sid = ""
    for row in rows:
        if str(row.get("handle") or "") == session_id:
            agent_sid = str(row.get("agent_session_id") or "")
            break
    if agent_sid:
        try:
            entries = hostterm.read_agent(agent_sid, limit=limit)
        except Exception:  # noqa: BLE001
            entries = []
        for entry in entries:
            text = str(entry.get("text") or "").strip()
            if not text or entry.get("role") != "assistant":
                continue
            out.append({"role": "assistant", "text": text[:1200]})
    with _agent_lock:
        _agent_cache["at"] = now
        _agent_cache["data"][session_id] = list(out)
    return out


def _stall_chain(conn: sqlite3.Connection, kind: str, target_id: str,
                 state: str) -> Dict[str, Any]:
    """**為什麼停住**（全部來自正本，不是猜的）。

    四段：
    1. `rejections`——最近幾筆退件：什麼時間、哪一棒、哪個缺口（白話）。
    2. `thresholdDiff`——最後一次退件裡的門檻新舊差異（人在卡的就是這個）。
    3. `results`——驗收者寫的失敗理由（為什麼那條 check 過不了）。
    4. `plan`——角色自己寫的重工方案（它打算怎麼解）。
    """
    rejections: List[Dict[str, Any]] = []
    threshold_diff: List[Dict[str, str]] = []
    if kind == "work":
        rows = conn.execute(
            "SELECT id, stage, reason, gaps, details, created_at FROM rejection_log"
            " WHERE target_id = ? ORDER BY id DESC LIMIT 4", (target_id,)).fetchall()
        for row in rows:
            gaps = json.loads(row["gaps"] or "[]")
            rejections.append({
                "at": row["created_at"] or "",
                "stage": row["stage"] or "",
                "reason": row["reason"] or "",
                "gaps": [{"code": g, "text": workflow.GAP_HINTS.get(g, g)}
                         for g in gaps],
            })
            for item in json.loads(row["details"] or "[]"):
                if item.get("code") in ("check.threshold_lowered",
                                        "check.required_downgraded"):
                    problem = str(item.get("problem") or "")
                    old = new = ""
                    if "舊門檻：" in problem and "→ 新門檻：" in problem:
                        old, new = problem.split("→ 新門檻：", 1)
                        old = old.split("舊門檻：", 1)[1].strip()
                        new = new.strip()
                    threshold_diff.append({
                        "check": item.get("field") or "",
                        "old": old, "new": new,
                    })
        results = conn.execute(
            "SELECT check_id, status, reason FROM results"
            " WHERE work_id = ? AND status IN ('FAIL','PARTIAL','NOT_RUN')"
            " ORDER BY round DESC, check_id", (target_id,)).fetchall()
        plan_row = conn.execute(
            "SELECT rework_plan FROM works WHERE id = ?", (target_id,)).fetchone()
        plan = ""
        if plan_row is not None and plan_row["rework_plan"]:
            try:
                data = json.loads(plan_row["rework_plan"])
                plan = str(data.get("rework_plan") or data.get("plan") or "")
            except ValueError:
                plan = str(plan_row["rework_plan"])
    else:
        rows = conn.execute(
            "SELECT id, stage, reason, gaps, details, created_at FROM rejection_log"
            " WHERE target_id = ? ORDER BY id DESC LIMIT 4", (target_id,)).fetchall()
        for row in rows:
            gaps = json.loads(row["gaps"] or "[]")
            rejections.append({
                "at": row["created_at"] or "",
                "stage": row["stage"] or "",
                "reason": row["reason"] or "",
                "gaps": [{"code": g, "text": workflow.GAP_HINTS.get(g, g)}
                         for g in gaps],
            })
        results = conn.execute(
            "SELECT id AS check_id, status AS status, return_reason AS reason"
            " FROM issues WHERE id = ?", (target_id,)).fetchone()
        results = [results] if results is not None else []
        plan = ""
    return {
        "rejections": rejections,
        "thresholdDiff": threshold_diff,
        "results": [{"check": r["check_id"], "status": r["status"],
                     "reason": (r["reason"] or "")[:800]} for r in results],
        "plan": plan[:1500],
    }


def collect_office_state(conn: sqlite3.Connection) -> Dict[str, Any]:
    """把 live 正本收成這一頁需要的樣子。"""
    roles = conn.execute(
        "SELECT role, short_name, session_id, status FROM roles"
        " WHERE session_id IS NOT NULL AND session_id <> ''"
        "   AND status = 'active'").fetchall()
    ordered = sorted(roles, key=lambda r: (ROLE_ORDER.get((r["role"] or "").upper(), 9),
                                           r["short_name"] or ""))
    per_role: Dict[str, int] = {}
    agents: List[Dict[str, Any]] = []
    busy_map = _seat_busy_map(conn)
    waiting = _waiting_works(conn, busy_map)
    for row in ordered:
        role = (row["role"] or "").upper()
        index = per_role.get(role, 0)
        per_role[role] = index + 1
        style = _style_for(role, index)
        session_id = row["session_id"]
        task = conn.execute(
            "SELECT id, work_id, issue_id, stage FROM tasks"
            " WHERE assigned_session = ? AND status = 'open'"
            " ORDER BY created_at DESC LIMIT 1", (session_id,)).fetchone()
        work: Dict[str, Any] = {}
        stage = ""
        working = False
        advisory = ""
        if task is not None:
            stage = task["stage"] or ""
            if stage in WORK_STAGES:
                working = True
                work = _work_title(conn, task["work_id"] or "", task["issue_id"] or "")
            elif stage == workflow.STAGE_CAPACITY:
                # 產能諮詢：不是手上的單 → 不畫成敲鍵盤，只在名牌註明。
                advisory = "產能諮詢"
        busy = session_id in busy_map
        # **這個人手上正在等的工單**（同一張單只能一個人做 → 引擎等原席位）。
        mine = [w for w in waiting if w["seat"] and w["seat"] == (row["short_name"] or "")]
        agents.append({
            "id": row["short_name"] or "",
            "role": role,
            "roleName": ROLE_NAMES.get(role, role),
            "state": "working" if working else "idle",
            "busy": busy,
            "busyReason": BUSY_REASONS.get(busy_map.get(session_id, ""), ""),
            "advisory": advisory,
            "hair": style["hair"],
            "shirt": style["shirt"],
            "session": session_id,
            "work": dict(work, stage=stage) if work else {},
            "waiting": mine,
        })

    works = conn.execute(
        "SELECT COUNT(*) AS total,"
        " SUM(CASE WHEN state = 'closed' THEN 1 ELSE 0 END) AS closed FROM works"
    ).fetchone()
    total = int(works["total"] or 0)
    closed = int(works["closed"] or 0)
    progress = int(round(100.0 * closed / total)) if total else 0

    milestones = [
        {"label": row["name"] or row["id"], "done": (row["state"] == "done"),
         "id": row["id"]}
        for row in conn.execute(
            "SELECT id, seq, name, state FROM milestones ORDER BY seq").fetchall()
    ]

    # ===== 「引擎停擺」要說得出來（2026-12-17 live 實測）=====
    #
    # 症狀：所有工單都沒在跑、沒有任何棒開著、但單子還沒結案
    # → 使用者看到的是「沒有人做事，也沒有任何人在等」→ 整頁一片乾淨，
    # 完全看不出引擎已經停擺（live：03:53 全域喚醒用完 → 永久靜默）。
    #
    # 判準（三條全成立才算「引擎沒有在派工」）：
    # 1. 有工單還沒結案（**不含已被取代的**——取代不改狀態，會永遠算著）；
    # 2. **沒有任何開著的棒**（有棒 → 有人在做，畫面上的「待機」是對的）；
    # 3. 沒有待人裁決的項目（那種情況是「等人」，不是停擺，兩者要分開講）。
    stalled: List[Dict[str, Any]] = []
    open_work = conn.execute(
        "SELECT COUNT(*) AS n FROM works WHERE state <> ?"
        " AND COALESCE(superseded_by, '') = ''",
        (workflow.CLOSED,)).fetchone()["n"]
    open_tasks = conn.execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE status = 'open'").fetchone()["n"]
    awaiting_human = conn.execute(
        "SELECT (SELECT COUNT(*) FROM works WHERE awaiting_human = 1)"
        " + (SELECT COUNT(*) FROM issues WHERE awaiting_human = 1) AS n").fetchone()["n"]
    if int(open_work or 0) and not int(open_tasks or 0) and not int(awaiting_human or 0):
        # 卡在哪裡？把「等一個空閒席位」與「專案審查停在哪」講出來。
        details = ["%s %s" % (item["id"], item["reason"]) for item in waiting]
        review_row = conn.execute(
            "SELECT id, state FROM project_reviews ORDER BY updated_at DESC LIMIT 1").fetchone()
        if review_row is not None and review_row["state"] in ("awaiting_human", "reviewing"):
            details.append("專案審查 %s 停在 %s" % (review_row["id"], review_row["state"]))
        stalled.append({
            "reason": "引擎沒有在派工：還有 %d 張單沒結案，但沒有任何棒開著、"
                      "也沒有人在等裁決" % int(open_work or 0),
            "works": [w["id"] for w in waiting],
            "details": details,
        })

    pending_human: List[Dict[str, Any]] = []
    for row in conn.execute(
            "SELECT id, title, state, awaiting_reason, updated_at, rework_count,"
            " assigned_session FROM works WHERE awaiting_human = 1"
            " ORDER BY updated_at DESC").fetchall():
        item = _pending_item(
            "work", row["id"], row["title"] or "", row["state"] or "",
            row["awaiting_reason"] or "", row["updated_at"] or "",
            int(row["rework_count"] or 0), row["assigned_session"] or "")
        item["seat"] = _seat_name(conn, row["assigned_session"] or "")
        item["stall"] = _stall_chain(conn, "work", row["id"], row["state"] or "")
        item["roleMessages"] = _role_messages(row["assigned_session"] or "")
        item["askStatus"] = _ask_state(row["id"])
        pending_human.append(item)
    for row in conn.execute(
            "SELECT id, problem, state, awaiting_reason, updated_at, return_count,"
            " initiator_session FROM issues WHERE awaiting_human = 1"
            " ORDER BY id DESC").fetchall():
        item = _pending_item(
            "issue", row["id"], row["problem"] or "", row["state"] or "",
            row["awaiting_reason"] or "", row["updated_at"] or "",
            int(row["return_count"] or 0), row["initiator_session"] or "")
        item["seat"] = _seat_name(conn, row["initiator_session"] or "")
        item["stall"] = _stall_chain(conn, "issue", row["id"], row["state"] or "")
        item["roleMessages"] = _role_messages(row["initiator_session"] or "")
        item["askStatus"] = _ask_state(row["id"])
        pending_human.append(item)

    # 交件事件 → 文書飛行。目的地＝現在持有那張單的席位；
    # 沒有別人接手（＝交件後就收工）就飛向左牆看板＝完成。
    handoff: List[Dict[str, Any]] = []
    for row in conn.execute(
            "SELECT id, work_id, issue_id, stage, session_id, status, created_at"
            " FROM submissions WHERE status IN ('applied', 'pending')"
            " ORDER BY id DESC LIMIT 8").fetchall():
        target = row["work_id"] or row["issue_id"] or ""
        holder = ""
        if row["work_id"]:
            held = conn.execute(
                "SELECT assigned_session FROM works WHERE id = ?",
                (row["work_id"],)).fetchone()
            if held is not None:
                holder = held["assigned_session"] or ""
        if not holder:
            nxt = conn.execute(
                "SELECT assigned_session FROM tasks WHERE (work_id = ? OR issue_id = ?)"
                " AND status = 'open' ORDER BY created_at DESC LIMIT 1",
                (row["work_id"] or "", row["issue_id"] or "")).fetchone()
            if nxt is not None:
                holder = nxt["assigned_session"] or ""
        sender = _seat_name(conn, row["session_id"])
        receiver = _seat_name(conn, holder)
        if receiver == sender:
            receiver = "board"
        handoff.append({
            "id": row["id"], "from": sender or None,
            "to": receiver or "board",
            "label": row["stage"] or "", "at": row["created_at"],
        })

    # 產能諮詢（引擎問人要不要多開席位）——**另一種「等人回覆」**。
    # 它不是 awaiting_human（那是工單/ISSUE 的裁決），所以右牆看板看不到它。
    # 實測（2026-12-15 13:03）：CA-033 在網頁上完全沒有出現，
    # 使用者找不到地方回覆，最後是 PLANNER 在 session 裡代答的。
    advisories: List[Dict[str, Any]] = []
    for row in conn.execute(
            "SELECT id, task_id, idle_roles, blocked_works, question, status,"
            " decision, decision_note, decided_at, created_at"
            " FROM capacity_advisories ORDER BY id DESC LIMIT 12").fetchall():
        item = dict(row)
        item["idle_roles"] = json.loads(item.get("idle_roles") or "[]")
        item["blocked_works"] = json.loads(item.get("blocked_works") or "[]")
        advisories.append(item)

    code_row = conn.execute(
        "SELECT code FROM project_codes ORDER BY seq DESC LIMIT 1").fetchone()
    project = {
        "code": code_row["code"] if code_row is not None else "",
        "name": store.get_setting(conn, "name", ""),
    }
    return {
        "ok": True,
        "generated_at": store.now(),
        "project": project,
        "agents": agents,
        "progress": progress,
        "milestones": milestones,
        "pendingHuman": pending_human,
        # **沒有人在做、但單子還沒結案**（引擎在等原席位／等一個席位）
        # → 頁面要把「誰卡住誰」講出來（DEC-050）。
        "waiting": waiting,
        "stalled": stalled,
        "decisionOptions": DECISION_OPTIONS,
        "capacityAdvisories": advisories,
        "handoff": handoff,
        "stats": {"works_total": total, "works_closed": closed,
                  "pending_human": len(pending_human), "seats": len(agents),
                  "waiting": len(waiting), "stalled": len(stalled)},
    }


# ---------------------------------------------------------------- 伺服器

class OfficeHandler(BaseHTTPRequestHandler):
    """**唯讀**的 HTTP 處理器（辦公室頁面 + 狀態 API）。"""

    server_version = "FBFOffice"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _snapshot(self) -> Dict[str, Any]:
        root = self.server.project_root  # type: ignore[attr-defined]
        conn = store.connect(root)
        try:
            return collect_office_state(conn)
        finally:
            conn.close()

    def do_GET(self) -> None:  # noqa: N802（BaseHTTPRequestHandler 定的）
        path = self.path.split("?")[0]
        if path in ("/", "/index.html", "/office"):
            self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/office/state":
            try:
                self._json(self._snapshot())
            except Exception as exc:  # noqa: BLE001——頁面要看到錯誤而不是空白
                self._json({"ok": False, "error": str(exc)}, 200)
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/office/capacity/decision":
            self._capacity_decision()
            return
        if path == "/api/office/ask":
            self._ask_role()
            return
        if path == "/api/office/decision":
            # **工單／ISSUE 的裁決不在網頁上做**：引擎的裁決入口（`awaiting resolve`）
            # 只掛在人類控制面（CLI），不因為有網頁就開給網頁。
            self._json({"ok": False,
                        "error": "office.decision.not_enabled",
                        "message": "工單裁決請從終端機執行 fbf.py awaiting resolve。"},
                       501)
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _ask_role(self) -> None:
        """**人在網頁上問那個負責的角色**（要人先知道「為什麼停住」才能裁決）。

        **為什麼可以開**：這跟工單裁決是兩件事——
        - 工單裁決＝**改正本狀態**（`awaiting resolve`），那條只掛人類控制面（CLI）。
        - 這裡＝**把一句話送到角色的終端**，跟引擎派工用的是同一個投遞通道
          （`platform.send_to_session`）。人問一句「為什麼停住」，不是替它裁決。

        **送出在背景執行，HTTP 立刻回應**（2026-12-15 實測）：
        宿主 CLI 呼叫最多會等 120 秒；宿主忙時頁面會「送出去沒反應」。
        → 這裡改成：組好提示詞 → 背景執行緒送出 → **立刻回「已送出，等它回答」**，
          投遞結果寫進 `askStatus`，頁面下一次更新就看到（回覆則來自角色自己的對話）。

        **不呼叫 `tick()`** → 不拿協調器租約、不打擾正在跑的引擎。
        """
        data = self._read_json()
        target_id = str(data.get("target_id") or "").strip()
        question = str(data.get("question") or "").strip()
        if not target_id:
            self._json({"ok": False, "error": "office.ask.missing_id"}, 400)
            return
        if not question:
            self._json({"ok": False, "error": "office.ask.missing_question",
                        "message": "要寫下要問什麼。"}, 400)
            return
        root = self.server.project_root  # type: ignore[attr-defined]
        conn = store.connect(root)
        try:
            row = conn.execute(
                "SELECT id, title, state, assigned_session FROM works WHERE id = ?",
                (target_id,)).fetchone()
            if row is None:
                self._json({"ok": False, "error": "office.ask.not_found"}, 404)
                return
            session_id = row["assigned_session"] or ""
            if not session_id:
                self._json({"ok": False, "error": "office.ask.no_session",
                            "message": "這張單現在沒有負責的 session，問不到人。"}, 409)
                return
            seat = _seat_name(conn, session_id)
        finally:
            conn.close()
        text = (
            "【人從 FBF 辦公室問你】%s（%s）\n"
            "這一棒停在 %s，等人裁決。這張單：%s\n"
            "人的問題：%s\n"
            "請**先說明為什麼停住**（哪一條規則被擋、你做了什麼、差在哪裡），"
            "讓人可以決定怎麼裁決。"
            % (target_id, seat, row["state"], row["title"] or "", question))
        _record_ask(target_id, {"ok": True, "state": "sending",
                                "detail": "已送出，等它回答", "at": store.now()})

        def deliver() -> None:
            try:
                result = platform.send_to_session(
                    root, {"session_id": session_id}, text,
                    notif_id="office-ask-%s" % target_id, timeout=45)
                state = result.get("state") or ""
                ok = state in ("delivered", "submitted")
                _record_ask(target_id, {
                    "ok": ok, "state": state,
                    "detail": result.get("detail") or "",
                    "at": store.now()})
            except Exception as exc:  # noqa: BLE001
                _record_ask(target_id, {"ok": False, "state": "failed",
                                        "detail": str(exc), "at": store.now()})

        threading.Thread(target=deliver, name="office-ask", daemon=True).start()
        self._json({"ok": True, "seat": seat, "state": "sending",
                    "message": "已送出到 %s，等它回答。" % seat})

    def _capacity_decision(self) -> None:
        """**人在網頁上回覆產能諮詢**。

        為什麼這可以開、而工單裁決不行：

        - 產能諮詢的決定**本來就是 session 可以做的**（PLANNER 收到諮詢後
          用 `fbflow_report_capacity` 回報人的答案）。人直接回報走的是同一條路
          （`Coordinator.report_capacity`），沒有越過任何權限邊界。
        - 工單／ISSUE 的裁決（`awaiting resolve`）**只掛在人類控制面（CLI）**，
          那一條維持不開放。
        """
        data = self._read_json()
        advisory_id = str(data.get("advisory_id") or "").strip()
        decision = str(data.get("decision") or "").strip()
        note = str(data.get("note") or "").strip()
        if not advisory_id:
            self._json({"ok": False, "error": "office.capacity.missing_id"}, 400)
            return
        if decision not in engine.CAPACITY_DECISIONS:
            self._json({"ok": False, "error": "office.capacity.bad_decision",
                        "message": "decision 必須是：%s" % "／".join(
                            sorted(engine.CAPACITY_DECISIONS))}, 400)
            return
        if not note:
            self._json({"ok": False, "error": "office.capacity.missing_note",
                        "message": "要寫下理由（引擎會留下這句話當紀錄）。"}, 400)
            return
        root = self.server.project_root  # type: ignore[attr-defined]
        # **不呼叫 tick** → 不拿協調器租約、不打擾正在跑的引擎。
        coordinator = engine.Coordinator(root)
        try:
            row = coordinator.conn.execute(
                "SELECT task_id, status FROM capacity_advisories WHERE id = ?",
                (advisory_id,)).fetchone()
            if row is None:
                self._json({"ok": False, "error": "office.capacity.not_found"}, 404)
                return
            task = coordinator.conn.execute(
                "SELECT assigned_session FROM tasks WHERE id = ?",
                (row["task_id"],)).fetchone()
            if task is None:
                self._json({"ok": False, "error": "office.capacity.no_task"}, 404)
                return
            result = coordinator.report_capacity(
                row["task_id"], task["assigned_session"], decision, note)
            self._json({"ok": True, "result": result})
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "error": "office.capacity.failed",
                        "message": str(exc)}, 400)
        finally:
            coordinator.close()


class OfficeServer:
    """辦公室伺服器（背景執行緒）。"""

    def __init__(self, project_root: str, host: str = DEFAULT_HOST,
                 port: int = DEFAULT_PORT):
        self.project_root = os.path.abspath(os.path.expanduser(project_root))
        self.host = host
        self.port = int(port)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> int:
        if not os.path.isfile(store.db_path(self.project_root)):
            raise ValueError("這個目錄不是 FBF 專案（沒有正本檔）：%s" % self.project_root)
        httpd = ThreadingHTTPServer((self.host, self.port), OfficeHandler)
        httpd.daemon_threads = True
        httpd.project_root = self.project_root  # type: ignore[attr-defined]
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._thread = threading.Thread(target=httpd.serve_forever,
                                        name="fbf-office", daemon=True)
        self._thread.start()
        # 登記位址 → session 才答得出「辦公室在哪」（見 `lookup_office`）。
        register_office(self.project_root, self.url)
        return self.port

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("", "0.0.0.0") else self.host
        return "http://%s:%d/office" % (host, self.port)

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        # 位址不再有效 → 撤掉登記，免得 session 給人一個打不開的網址。
        unregister_office(self.project_root)
