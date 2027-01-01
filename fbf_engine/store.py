"""FBF ENGINE 的**正本層**：SQLite schema、交易邊界、資料存取、租約。

這一層只回答三個問題：資料長什麼樣、誰能改它、改動怎麼保持原子性。
**不知道流程、不知道角色、不知道 agent 怎麼連。**

依據：`doc/spec-fbflow-v2-first-principles.md` 第 4 節（資料契約）與第 6 節（協調器）。

設計要點（都是規格要求，不是偏好）：
- **一個專案一份 `fbf_engine.db`**，啟動時建立；外鍵與 WAL 開啟。
- **所有 JSON 欄位在入口解析、型別與必填校驗一次**；資料庫內只存通過校驗的值。
- 狀態更新用 `WHERE id=? AND version=?`（樂觀鎖）；
  更新筆數為 0 代表競爭或過期提交 → 標 `stale`，**不重試套用**。
- **租約（lease）用資料庫欄位實作**，不依賴記憶體鎖：
  重啟後新進程可取得租約，舊進程每次寫入前須驗租約世代。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from . import paths

#: 專案根目錄下的正本資料庫檔名。
#:
#: **檔名刻意避開舊版的名稱**：同一個檔名放兩種 schema 會互相毀掉，
#: 所以本包的正本叫 `fbf_engine.db`。
DB_FILENAME = "fbf_engine.db"

#: 租約用途名（首版只有協調器一種寫入者）
LEASE_COORDINATOR = "coordinator"

#: 租約預設存活秒數。超過就可能被新進程接手。
LEASE_TTL_SECONDS = 30


# ---------------------------------------------------------------- 共用 SQL 樣板
#
# 同一條 SQL 散落在多處 → 收斂成這裡的模組層常數，呼叫端寫 `store.SQL_XXX`。
# SQL 字串本身只留一份：改欄位只改這裡，不會漏改某一處。
# 命名：`SQL_<表>_<用途>`。**這裡只放 SQL，不放流程判斷。**

# --- counters
SQL_COUNTER_COUNT_BY_NAME = "SELECT COUNT(*) AS n FROM counters WHERE name = ?"
SQL_COUNTER_INSERT_ONE = ("INSERT INTO counters(name, value) VALUES (?, 1)"
                           " ON CONFLICT(name) DO NOTHING")
SQL_COUNTER_INSERT_ZERO = ("INSERT INTO counters(name, value) VALUES (?, 0)"
                            " ON CONFLICT(name) DO NOTHING")
SQL_COUNTER_INCREMENT = "UPDATE counters SET value = value + 1 WHERE name = ?"
SQL_COUNTER_RESET = "UPDATE counters SET value = 0 WHERE name = ?"
SQL_COUNTER_VALUE = "SELECT value FROM counters WHERE name = ?"

# --- tasks
SQL_TASK_BY_ID = "SELECT * FROM tasks WHERE id = ?"
SQL_TASK_IDS_OPEN_BY_STAGE = "SELECT id FROM tasks WHERE stage = ? AND status = 'open'"
SQL_TASK_COUNT_OPEN_BY_STAGE = ("SELECT COUNT(*) AS n FROM tasks"
                                 " WHERE stage = ? AND status = 'open'")
SQL_TASK_COUNT_OPEN = "SELECT COUNT(*) AS n FROM tasks WHERE status = 'open'"
SQL_TASK_COUNT_OPEN_BY_ASSIGNEE = ("SELECT COUNT(*) AS n FROM tasks"
                                   " WHERE assigned_session = ? AND status = 'open'"
                                   " AND stage <> ?")
SQL_TASK_COUNT_OPEN_BY_ISSUE = "SELECT COUNT(*) AS n FROM tasks WHERE issue_id = ? AND status = 'open'"
SQL_TASK_SET_DONE = "UPDATE tasks SET status = 'done', updated_at = ? WHERE id = ?"
SQL_TASK_SET_CANCELLED = "UPDATE tasks SET status = 'cancelled', updated_at = ? WHERE id = ?"
SQL_TASK_CANCEL_BY_SESSION = ("UPDATE tasks SET status = 'cancelled', updated_at = ?"
                               " WHERE assigned_session = ? AND status = 'open'")
SQL_TASK_CANCEL_BY_WORK = ("UPDATE tasks SET status = 'cancelled', updated_at = ?"
                            " WHERE work_id = ? AND status = 'open'")
#: 新開一棒（issue_id／milestone_id 留空）。
SQL_TASK_INSERT_WORK_ONLY = ("INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                              " assigned_session, assigned_role, status, created_at, updated_at)"
                              " VALUES (?,?,NULL,NULL,?,?,?, 'open', ?, ?)")
#: 新開一棒（issue_id／milestone_id 由呼叫端給）。
SQL_TASK_INSERT = ("INSERT INTO tasks(id, work_id, issue_id, milestone_id, stage,"
                   " assigned_session, assigned_role, status, created_at, updated_at)"
                   " VALUES (?,?,?,?,?,?,?, 'open', ?, ?)")
SQL_TASK_OPEN_ROWS = ("SELECT t.id AS task_id, t.work_id, t.issue_id, t.stage,"
                      " t.assigned_session,       t.assigned_role, t.created_at"
                      " FROM tasks t WHERE t.status = 'open'")
#: 同階段的上一棒（`%s` 換 work_id／issue_id 欄位）。
SQL_TASK_LAST_ASSIGNED_BY_COLUMN = ("SELECT assigned_session FROM tasks WHERE %s = ?"
                                     " AND stage = ? ORDER BY created_at DESC, id DESC LIMIT 1")

# --- works
SQL_WORK_BY_ID = "SELECT * FROM works WHERE id = ?"
SQL_WORK_VERSION_BY_ID = "SELECT version FROM works WHERE id = ?"
SQL_WORK_COUNT_LIVE = ("SELECT COUNT(*) AS n FROM works WHERE state <> ?"
                        " AND COALESCE(superseded_by, '') = ''")
SQL_WORK_COUNT_LIVE_BY_MILESTONE = ("SELECT COUNT(*) AS n FROM works WHERE milestone_id = ?"
                                     " AND state <> ? AND COALESCE(superseded_by, '') = ''")
SQL_WORK_COUNT_BY_MILESTONE = "SELECT COUNT(*) AS n FROM works WHERE milestone_id = ?"
SQL_WORK_COUNT_AWAITING = "SELECT COUNT(*) AS n FROM works WHERE awaiting_human = 1"
SQL_WORK_LIVE_IDS = ("SELECT id, state, depends_on FROM works WHERE state <> ?"
                     " AND COALESCE(superseded_by, '') = '' AND awaiting_human = 0")
SQL_WORK_SET_AWAITING = ("UPDATE works SET awaiting_human = 1, awaiting_reason = ?,"
                          " updated_at = ? WHERE id = ?")
SQL_WORK_SET_VERDICT = "UPDATE works SET verdict = ?, updated_at = ? WHERE id = ?"
#: 標待人處理（`%s` 換 works／issues 表名）。
SQL_WORK_SET_TABLE_AWAITING = ("UPDATE %s SET awaiting_human = 1, awaiting_reason = ?,"
                                " updated_at = ? WHERE id = ?")

# --- roles
SQL_ROLE_BY_ROLE_AND_NAME = "SELECT * FROM roles WHERE role = ? AND short_name = ?"
SQL_ROLE_SESSION_BY_ROLE_AND_NAME = "SELECT session_id FROM roles WHERE role = ? AND short_name = ?"
SQL_ROLE_BY_SESSION = "SELECT * FROM roles WHERE session_id = ?"
SQL_ROLE_AGENT_BY_SESSION = "SELECT agent FROM roles WHERE session_id = ?"
SQL_ROLE_ENGINE_VERSION_BY_SESSION = "SELECT engine_version FROM roles WHERE session_id = ?"
SQL_ROLES_WITH_SESSION = ("SELECT role, short_name, session_id FROM roles"
                           " WHERE session_id IS NOT NULL AND session_id <> ''")
SQL_ROLES_ACTIVE = ("SELECT role, session_id FROM roles WHERE status = 'active'"
                    " AND session_id IS NOT NULL AND session_id <> ''")
SQL_ROLES_ROLE_AND_NAME = "SELECT role, short_name FROM roles"

# --- milestones
SQL_MILESTONE_BY_ID = "SELECT * FROM milestones WHERE id = ?"
SQL_MILESTONE_NEXT = "SELECT * FROM milestones WHERE state <> 'done' ORDER BY seq LIMIT 1"
SQL_MILESTONE_COUNT_BY_STATE = "SELECT COUNT(*) AS n FROM milestones WHERE state = ?"
SQL_MILESTONE_SET_STATE = "UPDATE milestones SET state = ?, updated_at = ? WHERE id = ?"

# --- issues
SQL_ISSUE_SET_AWAITING = ("UPDATE issues SET awaiting_human = 1, awaiting_reason = ?,"
                           " updated_at = ? WHERE id = ?")
SQL_ISSUE_LIVE_IDS = "SELECT id, state FROM issues WHERE state <> ? AND awaiting_human = 0"

# --- submissions
SQL_SUBMISSION_BY_ID = "SELECT * FROM submissions WHERE id = ?"
SQL_SUBMISSION_SET_STATUS = "UPDATE submissions SET status = ?, gaps = ?, updated_at = ? WHERE id = ?"
SQL_SUBMISSION_COUNT_OPEN_BY_TASK = "SELECT COUNT(*) AS n FROM submissions WHERE task_id = ? AND status IN (?,?)"
SQL_SUBMISSION_LAST_BY_ROLE = ("SELECT MAX(s.created_at) AS t FROM submissions s"
                                " JOIN tasks t2 ON t2.id = s.task_id WHERE t2.assigned_role = ?")

# --- project_reviews / post_close_reviews
SQL_PROJECT_REVIEW_BY_ID = "SELECT * FROM project_reviews WHERE id = ?"
SQL_PROJECT_REVIEW_STATE_BY_ID = "SELECT state FROM project_reviews WHERE id = ?"
SQL_PROJECT_REVIEW_SET_STATE = "UPDATE project_reviews SET state = ?, updated_at = ? WHERE id = ?"
SQL_POST_CLOSE_REVIEW_BY_ID = "SELECT * FROM post_close_reviews WHERE id = ?"

# --- requirements
SQL_REQUIREMENT_BY_ID = "SELECT * FROM requirements WHERE id = ?"
#: **訪談紀錄一起帶出來**（2026-12-29 補充指示）——
#: 訪談紀錄不能變成「只有引擎看得到、人看不到的東西」。
SQL_REQUIREMENT_CONFIRMED = ("SELECT id, text, success_criterion, interview FROM requirements"
                             " WHERE confirmed_at IS NOT NULL AND confirmed_at <> ''"
                             " ORDER BY id")
SQL_REQUIREMENT_COUNT_CONFIRMED = "SELECT COUNT(*) AS n FROM requirements WHERE confirmed_at IS NOT NULL"

# --- outbox
SQL_OUTBOX_SET_FAILED = ("UPDATE outbox SET status = ?, last_error = ?, next_attempt_at = NULL,"
                          " updated_at = ? WHERE id = ?")
SQL_OUTBOX_SET_DEFERRED = ("UPDATE outbox SET status = ?, deferrals = ?, last_error = ?,"
                            " next_attempt_at = NULL, updated_at = ? WHERE id = ?")
SQL_OUTBOX_SET_DEFERRED_WITH_NEXT = ("UPDATE outbox SET status = ?, deferrals = ?, next_attempt_at = ?,"
                                      " last_error = ?, updated_at = ? WHERE id = ?")
SQL_OUTBOX_FAIL_BY_SESSION = ("UPDATE outbox SET status = ?, last_error = ?, updated_at = ?"
                               " WHERE recipient_session = ? AND status IN (?,?,?)")
SQL_OUTBOX_SET_STATUS = "UPDATE outbox SET status = ?, updated_at = ? WHERE id = ?"

# --- 其他表
SQL_SETTING_VALUE = "SELECT value FROM settings WHERE key = ?"
SQL_LEASE_SET_EXPIRES = "UPDATE leases SET expires_at = ? WHERE name = ?"
SQL_JOURNAL_LAST_TS = "SELECT MAX(ts) AS ts FROM journal WHERE session_id = ?"
SQL_PROJECT_CODE_MAX_SEQ = "SELECT MAX(seq) AS s FROM project_codes"
SQL_WORK_INSTRUCTIONS = ("SELECT id, work_id, tags, problem, solution, created_at"
                          " FROM work_instructions ORDER BY id DESC")
SQL_REJECTION_LOG = ("SELECT id, stage, reason, gaps, details, created_at FROM rejection_log"
                      " WHERE target_id = ? ORDER BY id DESC LIMIT 4")
SQL_RESULT_UPSERT = ("INSERT OR REPLACE INTO results(work_id, check_id, round, status, reason,"
                      " evidence_id, project_code, created_at) VALUES (?,?,?,?,?,?,?,?)")
SQL_DELETE_SOLUTIONS_BY_WORK = "DELETE FROM solutions WHERE work_id = ?"
SQL_DELETE_CHECKS_BY_WORK = "DELETE FROM checks WHERE work_id = ?"


# ---------------------------------------------------------------- 時間

def now(epoch: Optional[float] = None) -> str:
    """本機時間的 ISO 字串（無時區，與 SQLite TEXT 比較一致）。

    帶 `epoch` 可以算出「N 秒前」的時間戳（退避與過期判定用）。
    """
    return time.strftime("%Y-%m-%dT%H:%M:%S",
                         time.localtime(time.time() if epoch is None else epoch))


def now_epoch() -> float:
    return time.time()


# ---------------------------------------------------------------- 路徑

def db_path(project_root: str) -> str:
    """專案正本資料庫的絕對路徑。"""
    return os.path.join(os.path.abspath(os.path.expanduser(project_root)), DB_FILENAME)


def project_root_of(conn: sqlite3.Connection) -> str:
    """這條連線的專案根（由 `connect()` 記上去）。記憶體資料庫 → 空字串。"""
    return getattr(conn, "_fbf_root", "") or ""


def db_reachable(project_root: str) -> Tuple[bool, str]:
    """這個專案的**正本現在還讀得到嗎**？→ (讀得到, 讀不到的原因)。

    為什麼要這樣問（2026-12-25 實測）：外接磁碟被系統強制卸載時，
    已經握著 fd 的行程會走進失效的 vnode → SIGBUS（實測 5 次崩潰，
    見 `research/2026-12-25-disk-unmount-sigbus.md`）。**先問一次路徑還在不在**，
    就能把「爆掉」換成「一句人話」。

    這裡問的是**路徑**，不是 fd：路徑不見了 = 磁碟走了，fd 一定也失效了。
    """
    root = os.path.abspath(os.path.expanduser(project_root))
    path = db_path(root)
    if not os.path.isdir(root):
        return False, ("專案目錄不見了——磁碟可能未掛載或已被移除：%s" % root)
    if not os.path.isfile(path):
        return False, ("專案正本不見了——磁碟可能未掛載或已被移除：%s" % path)
    if not os.access(path, os.R_OK):
        return False, ("專案正本讀不到（權限或磁碟問題）：%s" % path)
    return True, ""


class StoreUnavailable(Exception):
    """**專案正本現在讀不到**（磁碟未掛載／被移除／權限問題）。

    這不是資料損毀，是**環境不在**：正本還好好的，只是現在碰不到它。
    處置是「等磁碟回來」，不是「從備份還原」。
    """


#: SQLite 報「正本壞了」時的錯誤訊息特徵。
#:
#: 這些不是暫時性錯誤（不像 `database is locked`），**要人從備份還原**。
_CORRUPTED_MARKERS = (
    "file is not a database",
    "database disk image is malformed",
    "file is encrypted",
    "malformed database schema",
)


def is_corrupted(exc: BaseException) -> bool:
    """這個資料庫錯誤是「正本損毀」嗎？

    區分得開很重要：`database is locked` 只是暫時性競爭，
    「file is not a database」代表**檔案本身壞了**——兩者的處置完全不同。
    """
    message = str(exc).lower()
    return any(marker in message for marker in _CORRUPTED_MARKERS)


class PathEscape(Exception):
    """證據路徑逃出專案根目錄。"""


class McpRootProject(Exception):
    """這個路徑在 **MCP 安裝目錄之內**，不能拿來當專案。

    **引擎的安裝目錄整棵樹都不放專案資料**（安裝狀態必須與專案無關）。
    在這裡建立正本，等於讓「引擎的安裝目錄」變成一個專案——
    這個檔案之後還會讓 MCP 伺服器把安裝目錄認錯成專案根。
    """


def resolve_inside(project_root: str, relative: str) -> str:
    """把證據路徑解析成專案根內的絕對路徑。

    規則（規格第 4 節）：
    - 必須是相對路徑；絕對路徑一律拒絕。
    - canonicalize 之後必須仍在專案根內（防 `..` 與符號連結逃逸）。
    - 不存在也可以（驗收時才會發現），但**逃逸一律拒絕**。
    """
    if not isinstance(relative, str) or not relative.strip():
        raise PathEscape("證據路徑是空的")
    raw = relative.strip().replace("\\", "/")
    if os.path.isabs(raw) or (len(raw) > 1 and raw[1] == ":"):
        raise PathEscape("證據路徑必須是相對路徑：%s" % relative)
    root = os.path.realpath(os.path.abspath(os.path.expanduser(project_root)))
    target = os.path.realpath(os.path.join(root, raw))
    if target != root and not target.startswith(root + os.sep):
        raise PathEscape("證據路徑逃出專案根目錄：%s" % relative)
    return target


def file_fingerprint(absolute: str) -> Tuple[int, str]:
    """回傳 (大小, SHA-256)。檔案不存在或讀不到就丟 OSError。"""
    digest = hashlib.sha256()
    size = 0
    with open(absolute, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 256)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


# ---------------------------------------------------------------- 連線

class _Connection(sqlite3.Connection):
    """帶一把可重入鎖的連線。

    `sqlite3.Connection` 不准掛自訂屬性（沒有 `__dict__`），
    所以用标准的 `factory=` 子類把鎖掛上去。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._fbf_lock = threading.RLock()


def connect(project_root: str) -> sqlite3.Connection:
    """開啟（必要時建立）專案正本資料庫。

    `check_same_thread=False`：呼叫端可能從不同執行緒用這條連線，
    所以**每個執行緒要開自己的一條**（見 `engine.Coordinator.conn`）——
    CPython 用 `SQLITE_OPEN_NOMUTEX` 開連線，底層不再替這條連線序列化，
    兩個執行緒共用一條就是未定義行為（實測在 macOS 上是 SIGSEGV）。

    這裡的 `timeout` 與 `busy_timeout` 處理**跨連線**的並行：
    多個執行緒各開一條連線寫同一個檔案時，由 SQLite 的檔案鎖序列化。
    """
    root = os.path.abspath(os.path.expanduser(project_root))
    if paths.is_under_mcp_root(root):
        # **最後一道閘門**：正本絕不建立在引擎的安裝目錄（含其子目錄）。
        # 沒有這裡，一次在引擎目錄裡跑的指令就會留下 `fbf_engine.db`，
        # 之後 MCP 伺服器會把安裝目錄當成專案根（規格第 4、11 節）。
        raise McpRootProject(
            "引擎的安裝目錄不存放專案資料（含其子目錄），"
            "不能在這裡建立正本：%s" % root)
    if not os.path.isdir(root):
        os.makedirs(root, exist_ok=True)
    path = db_path(root)
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None,
                           check_same_thread=False, factory=_Connection)
    conn.row_factory = sqlite3.Row
    # **記住這條連線屬於哪個專案**（交易守門要用：磁碟失聯時要知道正本路徑）。
    conn._fbf_root = root
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


#: 全部 DDL。順序無關（外鍵在 SQLite 內是宣告時檢查）。
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS requirements (
    id                TEXT PRIMARY KEY,          -- R-001
    text              TEXT NOT NULL,
    success_criterion TEXT NOT NULL,
    confirmed_at      TEXT,                     -- NULL = 尚未經人類確認
    superseded_by     TEXT,                     -- 需求變了 → 被哪條新需求取代
    -- **驗證層級**（2026-12-02 DEC-022）：JSON 陣列，元素是 logic／chain／output。
    -- 層級**屬於需求**（success_criterion 的一部分）→ GRILL 訪談時問清楚、
    -- 隨需求**凍結**（已確認後不得改 → 見 mcp_server 的 WHERE confirmed_at IS NULL）。
    validation_layers TEXT NOT NULL DEFAULT '[]',
    -- **事前驗尸**（2026-12-12 DEC-031）：JSON 陣列，固定 3 筆
    -- {"cause": 死因, "mitigation": 對策}。
    -- GRILL 訪談時 PLANNER 倒推的死因與跟人談出來的對策；
    -- **需求確認前必須齊備**（見 fbf.py 的 requirement confirm 守衛）。
    premortem         TEXT NOT NULL DEFAULT '[]',
    -- **GRILL ME 訪談紀錄**（2026-12-29 DEC-062）：JSON，見 workflow.INTERVIEW_CONTRACT。
    -- NULL = 這條需求還沒訪談過 → 需求確認的硬門檻（fbf.py requirement confirm）。
    -- 形狀：{"rounds":[{"questions":[{"id","question","recommendation","answer"}],
    --                     "open":[], "assumptions":[]}]}
    interview         TEXT,
    created_at        TEXT NOT NULL
);

-- **競賽式選型（design_arena）**（2026-12-31 完整規劃 10.7a）。
--
-- **為什麼要有這張表**：少數影響大、改不回來的設計抉擇，不由單一規劃者直接定案，
-- 改走競賽——候選各自提方案，評判者依事先定好的標準評分，最後合成結論。
-- 競賽是**需求層級**的動作（不是工單層級）→ 這張表掛在需求上，不掛在工單上。
--
-- **狀態值域**（規格寫死）：`open` 進行中／`judged` 已評判／`returned_to_grill` 退回訪談。
-- 狀態只能由引擎推進：`open` 只能去 `judged` 或 `returned_to_grill`，
-- 兩個都是終態——不准改回 `open`、不准互換。退回訪談後要再競賽就**另開新的一場**，
-- 舊列留著當歷史。
--
-- **同時最多一場進行中**：同一條需求同時只准一場 `status='open'` 的競賽 →
-- 用**部分唯一索引**實作，不是應用層檢查。
--
-- **編號**：`ARENA-001`，由 `counters` 表產生（走 `store.next_id`，比照工單編號作法；
-- 計數器名稱 `arena`、寬度 3 → `store.next_id(conn, "arena", "ARENA", 3)`）。
CREATE TABLE IF NOT EXISTS design_arena (
    id               TEXT PRIMARY KEY,               -- ARENA-001
    requirement_id   TEXT NOT NULL REFERENCES requirements(id),  -- 這場競賽替哪條需求選型
    trigger_reason   TEXT NOT NULL,                 -- JSON 物件：觸發理由（開場時由引擎驗證後原樣落表）
    scoring_criteria TEXT NOT NULL,                 -- JSON 陣列：評分標準（開場時定死，之後不准改）
    candidates       TEXT NOT NULL DEFAULT '[]',    -- JSON 陣列：候選方案（開場時是空陣列，候選交件時逐筆補入）
    judge            TEXT NOT NULL DEFAULT '',      -- JSON 物件：評判紀錄（評判交件前是空字串）
    grafted_items    TEXT NOT NULL DEFAULT '[]',    -- JSON 陣列：嫁接項（評判交件時寫入）
    synthesis        TEXT NOT NULL DEFAULT '',      -- 合成結論（評判交件時寫入；帶進設計決策回報與拆單提示詞的就是這段）
    divergence       TEXT NOT NULL DEFAULT '',      -- JSON 物件：分歧紀錄（引擎在評判交件時計算寫入，交件者不准自己填）
    status           TEXT NOT NULL DEFAULT 'open',  -- open/judged/returned_to_grill
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_design_arena_requirement ON design_arena(requirement_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_design_arena_open
    ON design_arena(requirement_id) WHERE status = 'open';

-- **詞彙表（glossary）**（2026-12-31 完整規劃 2.2a）。
--
-- **為什麼要有這張表**：訪談結論只沉在 `requirements.interview` 的 JSON 裡，
-- 不沉成跨工單詞彙 → 同一個詞在不同工單被不同理解，引擎不知道。
-- 這張表就是那本**詞彙表**：術語、定義、別名、出處。
--
-- **狀態值域**（規格寫死）：`active` 生效中／`retired` 退場。
-- 退場不是刪除——修訂工具（2.2c）會把舊列標成 `retired` 再新增一列生效，
-- 舊的歷史留著（取代流程隨 2.2b／2.2c 落地，本項只建表與欄位）。
--
-- **唯一性只對生效中的術語**：同一個術語在 `status='active'` 時不可重複，
-- 但「一筆 retired 加一筆 active 同 term」要能共存（那正是修訂的形狀）。
-- 用**部分唯一索引**（SQLite 的 `WHERE`）實作，不是應用層檢查。
CREATE TABLE IF NOT EXISTS glossary (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    term           TEXT NOT NULL,                  -- 術語
    definition     TEXT NOT NULL,                  -- 定義，一句話
    aliases        TEXT NOT NULL DEFAULT '[]',     -- JSON 陣列：別名
    requirement_id TEXT,                           -- 出自哪條需求（可空）
    project_code   TEXT,                           -- 哪一輪專案（可空）
    status         TEXT NOT NULL DEFAULT 'active', -- active／retired
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_glossary_active_term
    ON glossary(term) WHERE status = 'active';

-- **決策紀錄（decision_records）**（2026-12-31 完整規劃 2.3a）。
--
-- **為什麼要有這張表**：既有的 `decisions` 表是引擎的**狀態推進紀錄**
-- （`scan_id`／`target_id`／`action`／`detail`），**不是**給人看的決策紀錄。
-- 給人看的決策寫在文件裡、靠自覺 → 三方漂移。
-- 這張表把「決定了什麼、為什麼、被否決了什麼、改主意的成本」固定下來。
--
-- **狀態值域**（規格寫死）：`active` 生效中／`superseded` 被取代。
-- 被取代時 `superseded_by` 指向取代它的那一列（取代動作隨 2.3b 落地）。
--
-- **三條件**（規格 §2.3）：只寫值得寫的決策——
-- (1) 之後改主意成本高；(2) 沒寫下來人會疑惑為什麼這樣做；
-- (3) 是真的取捨、有被否決的替代方案。
-- 落表前的守衛（缺被否決方案／缺成本／缺理由就退件）隨 2.3b 落地，
-- 本項只建表與欄位。
CREATE TABLE IF NOT EXISTS decision_records (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,                  -- 標題
    decision        TEXT NOT NULL,                  -- 決定了什麼
    alternatives    TEXT NOT NULL DEFAULT '[]',     -- JSON 陣列：被否決的方案，每筆字串
    reason          TEXT NOT NULL,                  -- 為什麼
    cost_to_reverse TEXT NOT NULL,                  -- 改主意的成本，一句話
    requirement_id  TEXT,                           -- 出自哪條需求（可空）
    work_id         TEXT,                           -- 出自哪張工單（可空）
    project_code    TEXT,                           -- 哪一輪專案（可空）
    status          TEXT NOT NULL DEFAULT 'active', -- active／superseded
    superseded_by   INTEGER,                        -- 被哪一筆取代（可空）
    created_at      TEXT NOT NULL
);

-- **地圖（MAP）**（2026-12-31 完整規劃 3.1a）。
--
-- **為什麼要有這張表**：探路階段的核心不是拆任務，是**先弄清要去哪、路上有什麼**。
-- 地圖記的就是這趟旅程：目的地、走到哪了、掛了哪些需求（需求自己的 `map_id` 欄位）。
--
-- **已定決策不另存**：查詢已解決的決策票即時生成清單，單一真相在票上。
-- 所以這張表**沒有**「已定決策」欄位。
CREATE TABLE IF NOT EXISTS maps (
    id           TEXT PRIMARY KEY,               -- MAP-001
    destination  TEXT NOT NULL,                 -- 目的地：一句話講清這張地圖走完要得到什麼
    notes        TEXT NOT NULL DEFAULT '',      -- 備註
    status       TEXT NOT NULL DEFAULT 'charting',  -- charting/walking/cleared/abandoned
    project_code TEXT,                          -- 哪一輪專案開的這張地圖
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- **迷霧（fog_items）**（2026-12-31 完整規劃 3.2a）。
--
-- **為什麼要有這張表**：迷霧是**已知的未知**——路還看不清的地方。
-- 它不是工單，也不是決策票：先把它記下來（「這裡看不清楚」），之後才決定要不要畢業成票。
--
-- **狀態值域**（規格寫死）：`fog` 迷霧中／`graduated` 已畢業／`out_of_scope` 確定不做。
-- `out_of_scope` 永不畢業、畢業必須同時寫票編號——那是**未來工具的守衛**，
-- 本項只建表與欄位（守衛隨 3.2b 一起落地）。
CREATE TABLE IF NOT EXISTS fog_items (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id                 TEXT NOT NULL REFERENCES maps(id),
    description            TEXT NOT NULL,        -- 看不清的是什麼，一句話
    status                 TEXT NOT NULL DEFAULT 'fog',  -- fog/graduated/out_of_scope
    graduated_to_ticket_id TEXT,                -- 畢業成哪張決策票
    reason                 TEXT NOT NULL DEFAULT '',  -- 確定不做時必填理由；畢業時可空
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

-- **決策票（decision_tickets）**（2026-12-31 完整規劃 3.3a）。
--
-- **為什麼要有這張表**：決策票跟工單分開，不塞進工單十狀態。
-- 工單是實作型，決策票是輕量的：開票、領票、解決或關閉。
--
-- **狀態值域**（規格寫死）：`open`／`claimed` 已領／`resolved` 已解決／`closed_oos` 超界關閉。
-- **型別值域**（規格寫死）：`research` 查資料／`prototype` 原型／`grilling` 訪談／`task` 手工準備。
-- 那些守衛（查資料票要有被擋的訪談票、訪談票要有人證據…）隨 3.3b 落地。
CREATE TABLE IF NOT EXISTS decision_tickets (
    id             TEXT PRIMARY KEY,               -- DT-001
    map_id         TEXT NOT NULL REFERENCES maps(id),
    type           TEXT NOT NULL,                 -- research/prototype/grilling/task
    title          TEXT NOT NULL,                 -- 給人看的標題
    question       TEXT NOT NULL,                 -- 要解決的問題，精確陳述
    status         TEXT NOT NULL DEFAULT 'open',  -- open/claimed/resolved/closed_oos
    answer         TEXT,                          -- 解決時的答案或事實紀錄；resolved 時必填
    assets         TEXT NOT NULL DEFAULT '[]',    -- JSON 陣列：附件路徑或連結（只放連結不放內文）
    claimed_by     TEXT,                          -- 領票的席位
    human_evidence TEXT,                          -- 要人參與的票：人的原話或確認紀錄
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    resolved_at    TEXT
);

-- **票與票的阻擋關係**（2026-12-31 完整規劃 3.3a）。
--
-- 「這張票要等那張票」→ 一列一組，(ticket_id, blocked_by) 是主鍵 → 同一組不可重複。
CREATE TABLE IF NOT EXISTS ticket_blocks (
    ticket_id  TEXT NOT NULL REFERENCES decision_tickets(id),
    blocked_by TEXT NOT NULL REFERENCES decision_tickets(id),
    PRIMARY KEY (ticket_id, blocked_by)
);

-- **量測紀錄（measurements）**（2026-12-31 完整規劃 10.2a）。
--
-- **為什麼要有這張表**：效能宣稱最容易被做成假的——量測方法錯了，數字再精確都是假的。
-- 這張表把「量得對不對」的答案沉成資料：量的是不是瓶頸、基準與候選有沒有調校、
-- 錯誤數查了沒、工作量夠不夠、跑夠次數沒有、差距大過波動沒有、有沒有超過物理上限。
-- 七問的答案就是這張表的欄位（判定規則隨 10.2b 落地，本項只建表與欄位）。
--
-- **結論四選一**（規格寫死）：`faster` 變快／`slower` 變慢／
-- `no_difference` 無差異／`inconclusive` 無法判定。
-- `claimed_verdict` 是交件者宣稱的，`verdict` 是引擎判定後的——
-- 兩者不同表示結論被引擎改寫（原宣稱保留，紀錄只增不改）。
--
-- **可空欄位的意思寫死**：空 = 沒量／沒查，不是「零」。
-- 例：`error_count` 空表示沒查錯誤數，0 表示查過且無錯誤（兩者不准混為一談）。
CREATE TABLE IF NOT EXISTS measurements (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id            TEXT NOT NULL,                  -- 宣稱效能的工單編號
    claim              TEXT NOT NULL,                  -- 宣稱一句話，含單位
    bottleneck         TEXT,                           -- 瓶頸是什麼、佔總時間多少
    bottleneck_evidence TEXT,                           -- 瓶頸證據：指令加產物路徑
    bottleneck_share   REAL,                           -- 瓶頸佔總時間比例（0 到 1）
    baseline_tuned     INTEGER NOT NULL DEFAULT 0,     -- 基準是否已調校到合理狀態（0 否 1 是）
    candidate_tuned    INTEGER NOT NULL DEFAULT 0,     -- 候選是否已調校（0 否 1 是）
    error_count        INTEGER,                        -- 量測期間錯誤數（空 = 沒查）
    workload_count     INTEGER NOT NULL,               -- 工作量大小（單位寫進 claim）
    baseline_value     REAL NOT NULL,                  -- 基準量測值（單位同 claim）
    candidate_value    REAL NOT NULL,                  -- 候選量測值
    runs               INTEGER NOT NULL,               -- 量測次數（基準與候選合計的配對次數）
    alternating        INTEGER NOT NULL DEFAULT 0,     -- 是否基準與候選交替跑（0 否 1 是）
    spread             REAL,                           -- 量測值波動範圍（最大值減最小值）
    noise_floor        REAL,                           -- 噪聲底線（同條件重跑的自然波動）
    physical_limit     REAL,                           -- 物理上限
    over_limit         INTEGER NOT NULL DEFAULT 0,     -- 宣稱超過物理上限（引擎標，交件者不准填）
    claimed_verdict    TEXT NOT NULL,                  -- 交件者宣稱的結論（四選一）
    verdict            TEXT NOT NULL,                  -- 引擎判定後的結論（四選一）
    created_at         TEXT NOT NULL
);

-- **功能地圖（feature_map）**（2026-12-31 完整規劃 10.4a）。
--
-- **為什麼要有這張表**：把「這個產品有哪些功能、使用者從哪裡走到、
-- 操作後應該看到什麼、會留下什麼副作用」存成一張可查、可驗、會過期的地圖。
-- 地圖不是文件裝飾，是維護時逐項實走的清單：走得通才算已驗證，
-- 走不通就明說到不了或被擋住——不准用「程式碼看起來有這個功能」代替實走。
--
-- **狀態四個值域**（規格寫死）：`verified` 已實走證明且未過期／
-- `stale` 未證明或已過期或路徑已漂移／`unreachable` 以目前前置條件到不了／
-- `blocked` 路徑走得到但操作失敗或結果不符。
-- `unreachable_reason` 在 `unreachable`／`blocked` 時必填，其他狀態必須留空。
--
-- **地圖為空是合法狀態**：舊資料庫開啟時自動建表，不回填、不自動種子列；
-- 第一次維護負責建圖（維護流程隨 10.4c 落地，本項只建表與欄位）。
CREATE TABLE IF NOT EXISTS feature_map (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    feature              TEXT NOT NULL,                  -- 功能名稱，一句話
    sub_features         TEXT NOT NULL DEFAULT '[]',     -- 子功能清單（JSON 陣列，元素是字串）
    reach_path           TEXT NOT NULL,                  -- 使用者到達這個功能的真實路徑，逐步寫
    operation            TEXT NOT NULL,                  -- 到達之後做的動作，一句話
    observable_end_state TEXT NOT NULL,                  -- 動作完成後使用者看得到的結果狀態
    side_effects         TEXT NOT NULL DEFAULT '[]',     -- 副作用清單（JSON 陣列，元素是字串）
    last_verified_at     TEXT,                           -- 上次實走證明通過的時間（從未證明過留空）
    status               TEXT NOT NULL DEFAULT 'stale',  -- verified/stale/unreachable/blocked
    unreachable_reason   TEXT,                           -- unreachable／blocked 時必填，其他狀態留空
    project_code         TEXT NOT NULL,                  -- 哪一輪專案的地圖
    updated_at           TEXT NOT NULL                   -- 這一列上次被維護更新的時間
);
CREATE INDEX IF NOT EXISTS idx_feature_map_project ON feature_map(project_code, status);

--: **候選規則表**（2027-01-01 完整規劃 8.1a）。
--:
--: 結案復盤產出的建議要能變成不可違反的程式化規則（守衛）或技能文件。
--: 這張表放「還沒決定要不要升級」的規則候選，聚合（8.1b／8.1c）會自動產生，
--: 規則審查棒（8.2a）逐筆判定升級或否決。
--:
--: **强度階梯**（8.2a）：`strength_level` 記這條候選最後被判到哪一級——
--: `architecture` 架構（讓錯誤寫不出來）／`type_lint` 型別或靜態檢查／
--: `test` 測試／`doc` 文件一行（最弱）。選較弱的要逐級寫明更強的為什麼做不到。
--:
--: **舊資料庫開啟時自動建表**，不回填、不自動種子列（沒有候選是合法狀態）。
CREATE TABLE IF NOT EXISTS rule_candidates (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    source               TEXT NOT NULL,                  -- rejection_agg／wi_agg／improvement／manual
    statement            TEXT NOT NULL,                  -- 規則陳述，一句話
    evidence_refs        TEXT NOT NULL DEFAULT '[]',     -- JSON 陣列：證據編號或退件編號
    occurrences          INTEGER NOT NULL DEFAULT 0,     -- 出現次數
    work_count           INTEGER NOT NULL DEFAULT 0,     -- 跨幾張工單
    first_seen           TEXT NOT NULL,
    last_seen            TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'candidate',
                                                         -- candidate／validating／promoted_guard／
                                                         -- promoted_skill／rejected／retired
    reject_reason        TEXT,                           -- 判否決的理由
    human_override       INTEGER NOT NULL DEFAULT 0,     -- 人明確裁示升級時為 1
    strength_level       TEXT,                           -- architecture／type_lint／test／doc
    weaker_reasons       TEXT NOT NULL DEFAULT '{}',     -- JSON 物件：選較弱級別時逐級寫明的理由
    error_message_fix    TEXT,                           -- 型別或靜態檢查級必填：錯誤訊息裡的修法原文
    recurrence_after_doc INTEGER NOT NULL DEFAULT 0,     -- 寫進文件或經驗提醒後又重犯的次數
    counterexample       TEXT NOT NULL DEFAULT '',       -- 反例：這條規則會誤擋或不適用的正當情況
    confidence           REAL,                           -- 信心，0 至 1 的小數
    category             TEXT NOT NULL DEFAULT 'general',-- general 一般／safety 安全
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

--: **復用工具登記表**（2027-01-01 完整規劃 8.8a）。
--:
--: 原則：**先查復用，再決定新建**；用過且驗收通過才算已驗證工具。
--: 切單與設計前要先看這張表（8.8b），同型工單做三次要抽樣板（8.8c）。
--:
--: `verified` 由引擎依來源工單的驗收結果自動填，交件者不准自己填。
--: **舊資料庫開啟時自動建表**，不回填、不自動種子列。
CREATE TABLE IF NOT EXISTS reusable_tools (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,                  -- 工具名稱，全表唯一
    source_work_id TEXT NOT NULL,                 -- 來源工單編號
    project_code  TEXT NOT NULL,                  -- 來源輪次
    interface     TEXT NOT NULL,                  -- 一句話介面：輸入什麼、輸出什麼、怎麼呼叫
    location      TEXT NOT NULL,                  -- 檔案路徑或模組名
    verified      INTEGER NOT NULL DEFAULT 0,     -- 0 未驗證、1 已驗證
    use_count     INTEGER NOT NULL DEFAULT 0,     -- 被後續工單引用次數
    last_used_at  TEXT,                           -- 最近一次被引用的時間
    status        TEXT NOT NULL DEFAULT 'active', -- active／retired
    proof_unit    TEXT,                           -- 第一個手工實例：做了什麼、在哪裡
    proof_rerun_result TEXT,                      -- 重跑結果（JSON：command／exit_code／ran_at／output_digest）
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_reusable_tools_name ON reusable_tools(name);

CREATE TABLE IF NOT EXISTS session_compacts (
    session_id   TEXT PRIMARY KEY,              -- 席位上的 session id
    compacted_at TEXT NOT NULL,                 -- 上一次 compact 的時間
    source       TEXT NOT NULL,                 -- detected（宿主紀錄）／requested（引擎要求過）
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roles (
    role         TEXT NOT NULL,
    short_name   TEXT NOT NULL,
    session_id   TEXT,                          -- 同一個 session 不得重複佔兩列
    agent        TEXT NOT NULL DEFAULT 'opencode',
    status       TEXT NOT NULL DEFAULT 'active',-- active / revoked
    project_code TEXT NOT NULL DEFAULT '',
    workdir      TEXT,
    uuid_sha256  TEXT,                          -- 只存雜湊，不存明文
    created_at   TEXT NOT NULL,
    updated_at   TEXT,
    PRIMARY KEY (role, short_name)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_roles_session ON roles(session_id)
    WHERE session_id IS NOT NULL AND session_id <> '';

--- **席位釋放請求**（2026-12-04，DEC-023）。
---
--- **為什麼需要這張表**：席位被別的 session 占住時，`fbflow_register` 會回
--- `ROLE-SLOT-TAKEN`，而唯一的出口是「人去跑 `fbf.py role release`」——
--- **人要離開螢幕，流程就停在那裡**（實測：連續兩次認領都被擋住）。
---
--- 這張表記錄「session 請人釋放」這件事：誰請的、請哪個席位、為什麼、
--- 問題送到哪個通道、人回了什麼、引擎最後做了什麼。
---
--- **請求 ≠ 執行**：session 只能**建立請求**（MCP 工具 `fbflow_request_seat_release`），
--- 真正的釋放由引擎在**收到人的同意**之後才做（見 `engine._process_seat_release_requests`）。
--- 這是「人類命令不掛在 session 可見的 MCP 工具上」那條規則的守住方式：
--- session 拿不到釋放權，只能敲門。
CREATE TABLE IF NOT EXISTS seat_release_requests (
    id                TEXT PRIMARY KEY,          -- SR-001
    role              TEXT NOT NULL,
    short_name        TEXT NOT NULL,
    requester_session TEXT NOT NULL,             -- 請的人（host 綁定的 session id）
    reason            TEXT NOT NULL,             -- 為什麼要釋放（人要看的）
    status            TEXT NOT NULL DEFAULT 'pending',  -- pending/approved/denied/expired
    ask_channel       TEXT,                      -- host_terminal / opencode_native
    ask_target        TEXT,                      -- 問題送到哪（終端 handle 或 session id）
    asked_at          TEXT,
    reply_text        TEXT,                      -- 人回的原文（稽核用）
    decided_at        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_seat_release_pending
    ON seat_release_requests(role, short_name) WHERE status = 'pending';

-- ---------------------------------------------------------------- 產能諮詢
--
-- **為什麼需要這張表**（2026-12-04 DEC-025）：
-- 引擎看到「席位閒著 + 待做的單全都卡在前置依賴」時，**只寫 journal 不夠**——
-- journal 是給事後查的，**當下沒有人看見**。live 實測（2026-12-04 17:56）：
-- 巡檢報了「席位 PLANNER、THINKER 閒著，產能白放」，但 **THINKER 與 PLANNER
-- 各自一個小時以上沒有下一棒**，也沒有人問「要不要多開席位」。
--
-- 所以：**引擎要主動敲 PLANNER 的門，讓 PLANNER 去問人**。
--
-- 這張表記錄那一次敲門：閒置的是哪些席位、被卡的是哪些單、問了什麼、
-- 人（透過 PLANNER）回了什麼、引擎最後做了什麼。
--
-- **提問 ≠ 執行**：PLANNER 只能**問**（MCP 工具 `fbflow_report_capacity`），
-- 真正的「多開席位」由引擎在**收到人的同意之後**才做
-- （見 `engine._apply_capacity_decision`）——跟 DEC-023 的席位釋放同一個形狀：
-- **session 拿不到釋放權，只能敲門。**
CREATE TABLE IF NOT EXISTS capacity_advisories (
    id                TEXT PRIMARY KEY,          -- CA-001
    task_id           TEXT,                      -- 派給 PLANNER 的那一棒
    idle_roles        TEXT NOT NULL DEFAULT '[]',-- 閒著的席位（角色名清單）
    blocked_works     TEXT NOT NULL DEFAULT '[]',-- 卡在前置依賴的工單
    question          TEXT NOT NULL,             -- 問了什麼（人要看的）
    status            TEXT NOT NULL DEFAULT 'pending',  -- pending/answered/expired
    decision          TEXT,                      -- 人（透過 PLANNER）的回覆
    decision_note     TEXT,                      -- 回覆的原文（稽核用）
    decided_at        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
-- **同時只允許一張待回覆的諮詢**：多張只會讓人收到一串重複的問題。
CREATE UNIQUE INDEX IF NOT EXISTS idx_capacity_advisory_pending
    ON capacity_advisories(status) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS milestones (
    id           TEXT PRIMARY KEY,               -- MS-001
    seq          INTEGER NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    outcome      TEXT NOT NULL,                 -- 派第一張單前就要寫定
    state        TEXT NOT NULL DEFAULT 'open',  -- open / reviewing / done
    review_count INTEGER NOT NULL DEFAULT 0,
    version      INTEGER NOT NULL DEFAULT 1,    -- 樂觀鎖：檢視回報要帶這個版本
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

--- **里程碑宣告它交付哪條需求**（2026-12-24）。
---
--- **為什麼要這個欄位**：空里程碑（本來就沒有任何工單的段落）會讓整條工作流
--- 卡死——它擋住後面的段，卻不會觸發段末對照自己收掉（live 實測 NEXTFLOW-MVP
--- 的 MS-002）。所以**根本不該讓它存在**：里程碑必須指向需求，
--- 而需求必須有工單 → 里程碑底下必然有工單。
---
--- 格式：JSON 陣列（需求 id）。既有里程碑是空字串（`''`）＝舊資料，不追溯。
CREATE TABLE IF NOT EXISTS milestone_requirements (
    milestone_id  TEXT NOT NULL,
    requirement_id TEXT NOT NULL,
    PRIMARY KEY (milestone_id, requirement_id)
);

--- **專案代碼**（2026-11-28 使用者裁決）。
---
--- **為什麼需要這張表**：以前「這個專案是誰」有三套並存的識別——
--- `settings.name`（專案名稱）、`settings.project_code`（專案代碼）、
--- 還有寫死的 `PROJECT_REVIEW_ID = "PRJ-001"`（結案審 ID）。
--- 真正控管生命週期的是**寫死的那一個**，專案代碼只是拿來顯示的。
---
--- 現在**專案代碼就是生命週期的錨點**：
--- - 每一次**新專案**（走建立流程）或**專案重啟**（已結案的專案又開了新工單）
---   → 發一個**新的代碼**。
--- - 結案審、結案後詢問、復盤產出，全部掛在**當前代碼**上 →
---   每一輪自然分開，不會跨輪累積、同一件事記 N 次。
---
--- `seq` 是第幾代；`state` 是這一輪現在是進行中還是已結案。
CREATE TABLE IF NOT EXISTS project_codes (
    code       TEXT PRIMARY KEY,             -- PRJ-XXXXXX：每一輪一個
    seq        INTEGER NOT NULL,            -- 第幾代
    state      TEXT NOT NULL DEFAULT 'active',  -- active / closed
    reason     TEXT,                        -- 為什麼開這一輪
    created_at TEXT NOT NULL,
    closed_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_project_codes_seq ON project_codes(seq);

CREATE TABLE IF NOT EXISTS project_reviews (
    id           TEXT PRIMARY KEY,              -- PRJ-001
    state        TEXT NOT NULL,                 -- reviewing/closed/awaiting_human
    version      INTEGER NOT NULL DEFAULT 1,    -- 樂觀鎖：回報要帶這個版本
    review_count INTEGER NOT NULL DEFAULT 0,
    reason       TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS engine_improvements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id  TEXT,                           -- 哪一輪專案結案檢視提出的
    target     TEXT,                           -- 針對哪裡（欄位／單據／引擎）
    suggestion TEXT NOT NULL,                  -- 引擎改善建議
    reason     TEXT,                           -- 依據（退件紀錄摘要）
    status     TEXT NOT NULL DEFAULT 'open',   -- open／done／rejected（是否已處理）
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_engine_improvements_review ON engine_improvements(review_id);

-- **結案後的改善詢問**（2026-11-26 使用者裁決）。
--
-- 專案結案（`project_reviews.state = closed`）之後，引擎主動問一次：
-- 要不要產生 ①MCP 改善意見 ②搭配 SKILL 的改善意見
-- ③從這次工作分析生成新 SKILL。
--
-- **由 PLANNER 去問 USER**，引擎不直接對人說話——引擎的通道只有 session。
-- 所以這張表記的是「問過了、結果是什麼」。
CREATE TABLE IF NOT EXISTS post_close_reviews (
    id           TEXT PRIMARY KEY,          -- PCR-001
    state        TEXT NOT NULL,             -- asked／answered
    version      INTEGER NOT NULL DEFAULT 1,
    answers      TEXT NOT NULL DEFAULT '{}',-- JSON：USER 選了哪些
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- **SKILL 改善建議**（不同於引擎改善：對象是專案 SKILL，不是引擎）。
CREATE TABLE IF NOT EXISTS skill_improvements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id  TEXT,                           -- 哪一次結案後詢問提出的
    skill      TEXT,                           -- 哪個專案 SKILL
    target     TEXT,                           -- 針對哪一段
    suggestion TEXT NOT NULL,
    reason     TEXT,
    status     TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skill_improvements_review ON skill_improvements(review_id);

-- **新 SKILL 需求**（③的產出）。
--
-- **只記需求，不生成檔案**：新 SKILL 是要用 Claude Code 的 skill 建立工具
-- 做出來的（使用者裁決 2026-11-26），引擎不碰別的工具鏈。
CREATE TABLE IF NOT EXISTS new_skill_requests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id  TEXT,
    name       TEXT,                           -- 建議的 SKILL 名
    purpose    TEXT,                           -- 它要解決什麼
    source     TEXT,                           -- 依據（哪些工單／哪些經驗）
    status     TEXT NOT NULL DEFAULT 'open',   -- open／built／rejected
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_new_skill_requests_review ON new_skill_requests(review_id);


CREATE TABLE IF NOT EXISTS works (
    id                TEXT PRIMARY KEY,          -- W-001
    title             TEXT NOT NULL,
    requirement_id    TEXT NOT NULL REFERENCES requirements(id),
    milestone_id      TEXT REFERENCES milestones(id),
    state             TEXT NOT NULL,             -- 見 workflow.WORK_STATES
    version           INTEGER NOT NULL DEFAULT 1,
    assigned_role     TEXT,
    assigned_session  TEXT,
    content           TEXT NOT NULL DEFAULT '',   -- 工單內容（自然語言）
    expected_outputs  TEXT NOT NULL DEFAULT '[]',
    depends_on        TEXT NOT NULL DEFAULT '[]',
    -- **契約先行（DUMMY）**：這張單「等前置**契約**」而不是「等前置**結案**」用的依賴。
    -- JSON：`{"<前置工單ID>": "<契約摘要>"}`。
    --
    -- **為什麼要它**（2026-12-01，使用者构想）：
    -- 相依的工單 A→B→C 若一律等前置結案，整條鏈只有一張單能進行，
    -- 其餘席位空轉（live 實測：9.6 小時只有一張單在跑，PLANNER 利用率 15%）。
    -- → PLANNER 切單時先「模擬」出 A 的假產出（介面／資料格式／DUMMY），
    --   B 就能**照契約先開工**，不必等 A 真的做完。
    -- → 最後補一張「一致性比對」工單（depends_on 全列出來）等真的產出來比。
    --
    -- **與 `depends_on` 的差別**：`depends_on` 是**硬依賴**（前置沒結案就不能派）；
    -- `contract_on` 是**軟依賴**（前置沒結案，但契約已定 → 可以派）。
    contract_on       TEXT NOT NULL DEFAULT '{}',
    -- **這張單驗哪幾層**（2026-12-02 DEC-022）：JSON 陣列，元素是 logic／chain／output。
    -- 必須是需求的 `validation_layers` 的子集（程式硬擋）。
    validation_layers TEXT NOT NULL DEFAULT '[]',
    -- **其他層歸屬到哪張單**（2026-12-02 DEC-022）：JSON，layer → work_id。
    -- 需求宣告的每一層都必須有歸屬 → 沒歸屬就是**責任真空**
    -- （「上游說成功、下游沒動作」，實例：W-010 的鏈路層沒人負責）。
    layer_ownership   TEXT NOT NULL DEFAULT '{}',
    skill             TEXT,                       -- 搭配的專案 SKILL（spec：PLANNER 填寫）
    selection         TEXT,                       -- JSON：選案（設計驗收方式中）
    build_result      TEXT,                       -- JSON：施工結果（施工中／重工中）
    rework_plan       TEXT,                       -- JSON：重工方案（重工方案設計中）
    rework_count      INTEGER NOT NULL DEFAULT 0,
    revision_count    INTEGER NOT NULL DEFAULT 0,
    awaiting_human    INTEGER NOT NULL DEFAULT 0,
    awaiting_reason   TEXT,
    cases_ran         INTEGER,
    execution_kind    TEXT,                     -- test / review（本單主要驗收方式）
    verdict           TEXT,                     -- pass / fail / partial（程式算）
    rework_reason     TEXT,
    rework_type       TEXT,                     -- 施工錯 / 驗收錯 / 解法錯
    superseded_by     TEXT,                     -- 被取代：取代它的新工單（JSON 陣列）
    supersede_reason  TEXT,                     -- 為什麼被取代（需求／做法變了）
    project_code      TEXT,                     -- 這張工單是**哪一輪專案**開的（2026-11-28）
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_works_state ON works(state);
CREATE INDEX IF NOT EXISTS idx_works_milestone ON works(milestone_id);

CREATE TABLE IF NOT EXISTS solutions (
    id                 TEXT PRIMARY KEY,
    work_id            TEXT NOT NULL REFERENCES works(id),
    subagent_context_id TEXT,             -- 舊欄位（SUBAGENT 取消後可空；保留供追溯）
    approach           TEXT NOT NULL,
    cost               TEXT,
    change_scope       TEXT,
    effort             TEXT,
    risk               TEXT,
    verifiable_by      TEXT,
    reuses             TEXT,
    design_note        TEXT,
    round              INTEGER NOT NULL DEFAULT 1,  -- 第幾輪的解法（重工解法另算一輪）
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checks (
    work_id        TEXT NOT NULL REFERENCES works(id),
    id             TEXT NOT NULL,
    requirement_id TEXT NOT NULL REFERENCES requirements(id),
    method         TEXT NOT NULL,
    scope          TEXT,
    threshold      TEXT,
    evidence       TEXT,
    required       INTEGER NOT NULL DEFAULT 1,
    execution_kind TEXT NOT NULL DEFAULT 'test', -- test / review / manual（待人測）
    -- **這條 check 驗哪一層**（2026-12-02 DEC-022）：logic／chain／output。
    -- 必須是**這張單**宣告的層；鏈路層不得用 mock 取證（→ W-010 的裂縫）。
    layer          TEXT,
    -- **待人測條款**（2026-12-24 DEC-053）：`execution_kind='manual'`。
    -- 需要真實資源（信箱／SMTP 帳號／API 金鑰…）才能驗的條款不進開發流程的
    -- 必驗集合，改列待人測清單，由功能完成後的人來測。
    manual_needs   TEXT,                     -- 需要什麼真實資源（人測前要備好什麼）
    manual_how     TEXT,                     -- 人怎麼測（功能完成後的步驟）
    -- **這條要不要「人給的關鍵資料」**（2026-12-25 DEC-058）。
    -- 空＝不需要（引擎自己造得出測試資料）；非空＝要什麼（真實信箱／SMTP 帳號／
    -- 使用者的端點…）。**宣告成 test 卻填了非空 → 擋**：
    -- 那種條款會讓工作流在沒有錯誤的情況下停下來等人給資料。
    needs_user     TEXT,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (work_id, id)
);

--: **人已核准的門檻修訂**（2026-11-30，補引擎缺口②）。
--:
--: 「門檻不得降低」這條規則是為了**防止 agent 自己把驗收標準放寬**。
--: 但有些門檻是**結構性不可達**的（實例：macOS TCC 擋掉 launchd 讀 ~/Documents，
--: 「launchd 常駐」這條門檻在這台機器永遠過不了）→ 規則沒有出路，雙方僵住。
--:
--: → 出路是**由人核准**：人用 CLI 記一次核准（`fbf.py threshold approve`），
--: 引擎才放行**那一次**修訂。**一次核准只對一次修訂有效**（`used_at`）
--: → 下一次再放寬還要再核准，不會變成「一勞永逸開放」。
--:
--: 只有人走這條路（agent 不能自己核准自己要的放寬）。
CREATE TABLE IF NOT EXISTS threshold_approvals (
    id          TEXT PRIMARY KEY,
    work_id     TEXT NOT NULL REFERENCES works(id),
    check_id    TEXT NOT NULL,
    reason      TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    used_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_threshold_approvals_work
    ON threshold_approvals(work_id, check_id);

CREATE TABLE IF NOT EXISTS results (
    work_id     TEXT NOT NULL REFERENCES works(id),
    check_id    TEXT NOT NULL,
    round       INTEGER NOT NULL DEFAULT 1,
    status      TEXT NOT NULL,                  -- PASS / FAIL / PARTIAL / NOT_RUN
    reason      TEXT,
    evidence_id TEXT REFERENCES evidence(id),
    created_at  TEXT NOT NULL,
    PRIMARY KEY (work_id, check_id, round)
);

CREATE TABLE IF NOT EXISTS evidence (
    id                  TEXT PRIMARY KEY,
    project_relative_path TEXT NOT NULL,
    size                INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issues (
    id                TEXT PRIMARY KEY,          -- IS-001
    work_id           TEXT REFERENCES works(id),
    initiator_session TEXT,
    initiator_role    TEXT,
    state             TEXT NOT NULL,             -- 見 workflow.ISSUE_STATES
    trigger_kind      TEXT NOT NULL,             -- work_blocked / needs_decision
    problem           TEXT,
    location          TEXT,
    tried             TEXT,
    impact            TEXT,
    question          TEXT,
    answer            TEXT,
    completion_criteria TEXT,                    -- ISSUE 完成要求（達成什麼效果才算解決）
    countermeasure   TEXT,                       -- 對策（PLANNER 選的那一案＋要怎麼修）
    selection        TEXT,                       -- 選案（JSON：選哪一案、為什麼）
    return_reason     TEXT,
    return_count      INTEGER NOT NULL DEFAULT 0,
    linked_work_ids   TEXT NOT NULL DEFAULT '[]',
    payload           TEXT NOT NULL DEFAULT '{}',
    version           INTEGER NOT NULL DEFAULT 1,
    awaiting_human    INTEGER NOT NULL DEFAULT 0, -- 退回達上限 → 標待人處理
    awaiting_reason   TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
    id               TEXT PRIMARY KEY,            -- S-000001
    task_id          TEXT NOT NULL,
    work_id          TEXT REFERENCES works(id),
    issue_id         TEXT REFERENCES issues(id),
    expected_version INTEGER NOT NULL,
    session_id       TEXT NOT NULL,
    stage            TEXT NOT NULL,
    payload          TEXT NOT NULL,
    message_id       TEXT,
    status           TEXT NOT NULL,              -- pending/applied/stale/unverified/rejected
    gaps             TEXT NOT NULL DEFAULT '[]',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (task_id, session_id, stage, expected_version)
);
CREATE INDEX IF NOT EXISTS idx_submissions_status ON submissions(status);

CREATE TABLE IF NOT EXISTS tasks (
    id               TEXT PRIMARY KEY,
    work_id          TEXT REFERENCES works(id),
    issue_id         TEXT REFERENCES issues(id),
    milestone_id     TEXT REFERENCES milestones(id),
    project_review_id TEXT REFERENCES project_reviews(id),
    -- **結案後的改善詢問**屬於專案層級，但不是 `project_reviews` 那一關
    -- （那是「判定有沒有達成」）。所以另開一個欄位，不要硬塞進
    -- `project_review_id`——外鍵會擋（兩張表是不同層級的東西）。
    post_close_id    TEXT REFERENCES post_close_reviews(id),
    stage            TEXT NOT NULL,
    assigned_session TEXT,
    assigned_role    TEXT,
    status           TEXT NOT NULL DEFAULT 'open', -- open / done / cancelled
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_work ON tasks(work_id, status);

CREATE TABLE IF NOT EXISTS outbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id           TEXT,
    kind              TEXT NOT NULL,             -- dispatch / gate / reminder / issue
    recipient_session TEXT,
    recipient_role    TEXT,
    target_id         TEXT,
    payload           TEXT NOT NULL,
    status            TEXT NOT NULL,             -- queued/sending/submitted/delivered/failed/unknown
    attempts          INTEGER NOT NULL DEFAULT 0,
    deferrals         INTEGER NOT NULL DEFAULT 0, -- presence 查不到／忙碌而暫緩的次數
    next_attempt_at   TEXT,
    last_error        TEXT,
    -- **宿主 durable prompt receipt**（2026-12-01）。
    --
    -- 宿主 CLI 送提示詞時會回一個 `requestId`：**同一個 id 重播只會回放結果，
    -- 不會再送一次**（`--retry-request <id>`）→ 「送達狀態不明」終於能收斂。
    --
    -- `request_id` 綁在「**提示詞內容 ＋ 該終端行程世代**」上
    -- → 重播前必須確認內容一模一樣（`payload_sha256`），
    --   行程被換掉時（`process_incarnation` 變了）則不可重播。
    request_id        TEXT,
    process_incarnation TEXT,                   -- 該 request id 綁定的終端行程世代
    delivery_observation TEXT,                  -- 宿主回報的觀測結果（permission／incarnation_replaced…）
    delivery_stages   TEXT,                     -- 宿主回報的階段（JSON 陣列）
    payload_sha256    TEXT,                     -- 送出內文的雜湊（重播前要比對）
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS receipts (
    id           TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    message_id   TEXT NOT NULL,
    model_id     TEXT,
    context_id   TEXT,
    completed_at TEXT,
    verified_at  TEXT,
    UNIQUE (session_id, message_id)
);

CREATE TABLE IF NOT EXISTS decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id       TEXT NOT NULL,
    target_id     TEXT,
    from_state    TEXT,
    to_state      TEXT,
    submission_id TEXT,
    receipt_id    TEXT,
    gaps          TEXT NOT NULL DEFAULT '[]',
    action        TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoffs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id    TEXT NOT NULL REFERENCES works(id),
    from_state TEXT,
    to_state   TEXT,
    from_role  TEXT,
    to_role    TEXT,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- **工作指示（WI）**：跨工單的經驗庫。
--
-- 為什麼要有這張表（2026-11-26 使用者裁決）：一張 3 小時的工作拆成
-- 6 張半小時的工單，內容幾乎一樣——**前面那張踩過的坑、找到的做法，
-- 後面 5 張必須拿得到**，否則等於從零開始做六次。
--
-- `handoffs` 解決不了這件事：它是**按 work_id 存的**，每張工單各自一份，
-- 沒有任何跨工單的查詢路徑。
--
-- 範圍：**同專案**（存在專案正本裡，不外流）。
-- 配對方式：**標籤**（`tags`）——派工時依工單的標籤找同類的 WI。
CREATE TABLE IF NOT EXISTS work_instructions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id    TEXT NOT NULL REFERENCES works(id),  -- 這條經驗出自哪張工單
    tags       TEXT NOT NULL DEFAULT '[]',          -- JSON 陣列：配對用的標籤
    problem    TEXT NOT NULL,                       -- 當時遇到什麼問題
    solution   TEXT NOT NULL,                       -- 當時怎麼解的
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_instructions_work ON work_instructions(work_id);

CREATE TABLE IF NOT EXISTS rejection_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    target_kind     TEXT NOT NULL,             -- work / issue
    target_id       TEXT NOT NULL,
    submission_id   TEXT,
    stage           TEXT,                      -- 退件發生在哪一棒
    session_id      TEXT,                      -- 退的是誰的件
    role            TEXT,
    short_name      TEXT,
    gaps            TEXT NOT NULL DEFAULT '[]',-- 缺口代碼
    fields          TEXT NOT NULL DEFAULT '[]',-- 為了哪個欄位退件
    reason          TEXT NOT NULL DEFAULT '',  -- 退件原因（人可讀）
    payload         TEXT NOT NULL DEFAULT '{}',-- 交件完整副本
    target_snapshot TEXT NOT NULL DEFAULT '{}',-- 被退單據當下的完整副本
    details         TEXT NOT NULL DEFAULT '[]',-- 逐欄位解說
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rejection_log_target ON rejection_log(target_kind, target_id);

CREATE TABLE IF NOT EXISTS leases (
    name       TEXT PRIMARY KEY,
    generation INTEGER NOT NULL,
    owner      TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS journal (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    op         TEXT NOT NULL,
    actor      TEXT,
    session_id TEXT,
    target_id  TEXT,
    detail     TEXT
);

-- **錯誤示例清除紀錄**（2026-12-31 完整規劃 7.5a）。
--
-- **為什麼要這張表**：代理會把庫裡現成的寫法當樣板抄襲——
-- 錯誤修法若留在庫裡，五週後可能被複製到上百處。
-- 修完錯誤**立刻刪掉錯誤示例、寫成永久規則**，順序不可換。
-- 這張表記錄「搜了什麼、逐處判定清或留、清了幾處、規則寫在哪」。
CREATE TABLE IF NOT EXISTS error_cleanups (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id              TEXT,                 -- 修錯誤工單編號；專案結案總清時可空
    project_code         TEXT NOT NULL,
    pattern              TEXT NOT NULL,        -- 錯誤型態一句話（逐字沿用）
    search_terms         TEXT NOT NULL DEFAULT '[]',   -- 全庫搜尋用的字串陣列
    search_scope         TEXT NOT NULL,        -- 搜尋範圍（目錄或全庫）
    found_count          INTEGER NOT NULL,     -- 搜到幾處
    cleaned_count        INTEGER NOT NULL,     -- 清了幾處
    kept_count           INTEGER NOT NULL DEFAULT 0,  -- 判定正當用法保留幾處
    judgments            TEXT NOT NULL DEFAULT '[]',   -- 逐處判定 {location, verdict, reason}
    rule_candidate_id    INTEGER,              -- 對應候選規則編號
    rule_location        TEXT,                 -- 永久規則寫在哪
    comment_removed_count INTEGER NOT NULL DEFAULT 0,  -- 刪掉的辯護註解數
    comment_before       INTEGER,              -- 清除前全庫註解總數
    comment_after        INTEGER,              -- 清除後全庫註解總數
    residual_count       INTEGER NOT NULL DEFAULT 0,   -- 重搜仍殘留（必須是重搜結果）
    created_at           TEXT NOT NULL
);

-- **規則與強制機制對照總帳**（2026-12-31 完整規劃 10.3a）。
--
-- **為什麼要這張表**：`rule_candidates` 是未落地候選的管線，`lint_rules`
-- 是靜態檢查本體；「現在生效的規則靠什麼強制執行」沒有總帳，
-- 規則就只增不減、豁免無限期、錯誤變不可能了規則還在擋。
CREATE TABLE IF NOT EXISTS rule_enforcement (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_text            TEXT NOT NULL,        -- 規則一句話
    error_class          TEXT NOT NULL,        -- 缺口代碼或錯誤型態原文
    strength_level       TEXT NOT NULL,        -- architecture/type_lint/test/doc
    enforcer_kind        TEXT NOT NULL,        -- architecture/guard/lint/test/doc
    enforcer_ref         TEXT NOT NULL,        -- 強制機制位置
    source_candidate_id  INTEGER,              -- 來源候選編號
    ratchet              INTEGER NOT NULL DEFAULT 0,  -- 棘輪模式
    baseline_count       INTEGER,              -- 棘輪基準數
    waiver_expires_at    TEXT,                 -- 豁免到期日
    approved_by          TEXT,                 -- 批准人
    status               TEXT NOT NULL DEFAULT 'active',  -- active/waived/retired
    retire_reason        TEXT,                 -- 退場理由
    created_at           TEXT NOT NULL,
    retired_at           TEXT
);

-- **形式驗證檢查登記**（2026-12-31 完整規劃 10.5a）。
--
-- **為什麼要這張表**：把少數關鍵性質做成可重跑的檢查，並把檢查與它涵蓋的
-- 程式碼綁在一起——程式改了，檢查自動變過期，過期的檢查不准再被引用當證據。
CREATE TABLE IF NOT EXISTS verification_checks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    property_text    TEXT NOT NULL,        -- 性質陳述
    covered_files    TEXT NOT NULL DEFAULT '[]',  -- 涵蓋範圍（白名單內）
    covered_hashes   TEXT NOT NULL DEFAULT '{}',  -- 同步錨點：路徑:函式 → 雜湊
    scope_limit      TEXT NOT NULL,        -- 範圍上限一句話
    run_command      TEXT NOT NULL,        -- 重跑指令（白名單三條之一）
    synced_commit    TEXT,                 -- 上次同步時的提交編號
    can_fail_demo    TEXT,                 -- 能失敗示範 {variant, counterexample, command, observed_exit}
    status           TEXT NOT NULL DEFAULT 'stale',  -- active/stale/retired
    last_run_at      TEXT,
    last_result      TEXT,                 -- pass/fail/error
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verification_checks_status ON verification_checks(status);

-- **只追加決策紀錄**（2026-12-31 完整規劃 10.6a）。
--
-- **只追加是硬規則**：寫錯了不准改、不准刪，補一列新的取代舊列，舊列留著。
-- 資料庫層用兩個觸發器寫死，引擎層不留後門（不提供修改或刪除工具）。
CREATE TABLE IF NOT EXISTS execution_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    run_marker    TEXT NOT NULL,        -- 本輪執行標記：<專案代碼>@<起始時間>
    stage         TEXT,                 -- 發生在哪一棒
    work_id       TEXT,                 -- 相關工單編號
    decision      TEXT NOT NULL,        -- 一句話寫明決定了什麼
    reason        TEXT,                 -- 為什麼這樣選
    evidence_ref  TEXT,                 -- commit:/file:/artifact: 三種前綴
    outcome       TEXT,                 -- 結果或狀態
    supersedes_id INTEGER REFERENCES execution_log(id)
);
CREATE INDEX IF NOT EXISTS idx_execution_log_run ON execution_log(run_marker, id);
CREATE TRIGGER IF NOT EXISTS execution_log_no_update
BEFORE UPDATE ON execution_log
BEGIN SELECT RAISE(ABORT, 'execution_log 只准追加'); END;
CREATE TRIGGER IF NOT EXISTS execution_log_no_delete
BEFORE DELETE ON execution_log
BEGIN SELECT RAISE(ABORT, 'execution_log 只准追加'); END;

-- **靜態檢查規則登記**（2026-12-31 完整規劃 9.2a）。
--
-- 資料庫只登記規則的**來歷與狀態**，規則本體活在專案倉庫的設定檔裡。
CREATE TABLE IF NOT EXISTS lint_rules (
    id                 TEXT PRIMARY KEY,
    project_code       TEXT,
    rule_code          TEXT NOT NULL,   -- 檢查工具裡的規則代碼
    tool               TEXT NOT NULL,   -- 檢查工具名
    source_work_id     TEXT,
    source_candidate_id TEXT,
    error_message_fix  TEXT NOT NULL,   -- 錯誤訊息裡寫明的修法
    trigger_count      INTEGER NOT NULL DEFAULT 0,
    last_triggered_at  TEXT,
    status             TEXT NOT NULL DEFAULT 'active',  -- active/retired
    created_at         TEXT NOT NULL,
    retired_at         TEXT,
    retire_reason      TEXT
);
"""


#: 加法式遷移：(表, 欄位, 定義)。只加欄位，不刪不改。
#: 既有專案的資料庫是舊版 schema 建的，`CREATE TABLE IF NOT EXISTS` 不會補欄位——
#: 沒有這裡就會在第一次用到新欄位時炸掉。
MIGRATIONS = [
    ("roles", "uuid_sha256", "TEXT"),
    ("roles", "updated_at", "TEXT"),
    # **結案後的改善詢問**（2026-11-26）：既有專案的資料庫是舊 schema 建的，
    # `CREATE TABLE IF NOT EXISTS` 不會補欄位——第一次用到就會炸。
    ("tasks", "post_close_id", "TEXT"),
    ("works", "title", "TEXT"),
    ("works", "expected_outputs", "TEXT NOT NULL DEFAULT '[]'"),
    ("works", "selection", "TEXT"),
    ("works", "build_result", "TEXT"),
    ("works", "rework_plan", "TEXT"),
    ("works", "assigned_role", "TEXT"),
    ("works", "rework_reason", "TEXT"),
    ("works", "rework_type", "TEXT"),
    ("works", "cases_ran", "INTEGER"),
    ("works", "execution_kind", "TEXT"),
    ("works", "superseded_by", "TEXT"),
    ("works", "depends_on", "TEXT NOT NULL DEFAULT '[]'"),
    # **契約先行（DUMMY）依賴**（2026-12-01）：見 works SCHEMA 的說明。
    # 既有專案的資料庫是舊 schema 建的 → 第一次用到就會炸 → 必須有遷移。
    ("works", "contract_on", "TEXT NOT NULL DEFAULT '{}'"),
    ("works", "supersede_reason", "TEXT"),
    # **這張工單是哪一輪專案開的**（2026-11-28 使用者裁決）。
    # 專案代碼成為生命週期的錨點 → 工單也要記下自己的那一輪，
    # 才能分輪查（「哪一輪做了哪些工單」）。
    ("works", "project_code", "TEXT"),
    ("requirements", "superseded_by", "TEXT"),
    ("requirements", "draft_version", "INTEGER"),
    # **驗證層級三層**（2026-12-02 DEC-022）：見 SCHEMA 的說明。
    # 既有專案的資料庫是舊 schema 建的 → 第一次用到就會炸 → 必須有遷移。
    # 舊資料一律空陣列 → 舊工單不受新 gate 影響（gate 只作用在**新交件**）。
    ("requirements", "validation_layers", "TEXT NOT NULL DEFAULT '[]'"),
    # **事前驗尸**（2026-12-12 DEC-031）：見 SCHEMA 的說明。
    # 舊資料一律空陣列 → **已確認的需求不受影響**（gate 只作用在新確認）。
    ("requirements", "premortem", "TEXT NOT NULL DEFAULT '[]'"),
    # **GRILL ME 訪談紀錄**（2026-12-29 DEC-062）：需求有沒有被訪談過，
    # 決定它能不能被確認（`fbf.py requirement confirm` 的硬門檻）。
    # 既有專案的資料庫是舊 schema 建的 → 第一次用到就會炸 → 必須有遷移。
    # **既有需求不追溯**：NULL 代表還沒訪談過，只有「未確認」的需求才受這道門檻管。
    ("requirements", "interview", "TEXT"),
    ("works", "validation_layers", "TEXT NOT NULL DEFAULT '[]'"),
    ("works", "layer_ownership", "TEXT NOT NULL DEFAULT '{}'"),
    ("checks", "layer", "TEXT"),
    # **待人測條款**（2026-12-24 DEC-053）：`execution_kind='manual'` 的 check
    # 要寫明「需要什麼真實資源」與「人怎麼測」→ 引擎把它列進待人測清單。
    # 既有專案的資料庫是舊 schema 建的 → 第一次用到就會炸 → 必須有遷移。
    ("checks", "manual_needs", "TEXT"),
    ("checks", "manual_how", "TEXT"),
    # **要不要人給關鍵資料**（2026-12-25 DEC-058）：既有 check 一律 NULL
    #（＝還沒宣告過）→ **不追溯擋既有資料**，gate 只作用在新交件。
    ("checks", "needs_user", "TEXT"),
    ("solutions", "priority", "TEXT"),
    ("project_reviews", "closure_stats", "TEXT"),
    ("project_reviews", "human_feedback", "TEXT"),
    # **這個 session 認領席位時，引擎是哪一版**（2026-11-26）。
    #
    # 用途：**判斷這個 session 會不會缺工具**。
    # session 的 MCP server 是它啟動時那一版；改了引擎程式碼之後，
    # 還活著的 session 仍是舊版 → 新的 MCP 工具它看不到、也用不了
    # （實測 2026-11-26：改了引擎，session 是昨天的 → 新工具不存在，
    #  結案後的改善詢問提示詞送到了，PLANNER 卻回報不了）。
    ("roles", "engine_version", "TEXT"),
    ("works", "verdict", "TEXT"),
    ("outbox", "deferrals", "INTEGER NOT NULL DEFAULT 0"),
    # **宿主 durable prompt receipt**（2026-12-01）：「送達狀態不明」要能收斂，
    # 靠的就是同一個 `request_id` 重播只回放結果、不會再送一次。
    ("outbox", "request_id", "TEXT"),
    ("outbox", "process_incarnation", "TEXT"),
    ("outbox", "delivery_observation", "TEXT"),
    ("outbox", "delivery_stages", "TEXT"),
    ("outbox", "payload_sha256", "TEXT"),
    ("issues", "version", "INTEGER NOT NULL DEFAULT 1"),
    ("issues", "payload", "TEXT NOT NULL DEFAULT '{}'"),
    ("issues", "initiator_role", "TEXT"),
    ("issues", "initiator_session", "TEXT"),
    ("issues", "trigger_kind", "TEXT"),
    ("issues", "awaiting_human", "INTEGER NOT NULL DEFAULT 0"),
    ("issues", "awaiting_reason", "TEXT"),
    ("tasks", "milestone_id", "TEXT"),
    ("milestones", "version", "INTEGER NOT NULL DEFAULT 1"),
    ("solutions", "round", "INTEGER NOT NULL DEFAULT 1"),
    ("issues", "completion_criteria", "TEXT"),
    ("issues", "countermeasure", "TEXT"),
    ("issues", "selection", "TEXT"),
    ("works", "skill", "TEXT"),
    ("tasks", "project_review_id", "TEXT"),
    ("engine_improvements", "status", "TEXT NOT NULL DEFAULT 'open'"),
    # **工單種類**（2026-12-31 完整規劃 7.5a）：feature／bugfix／refactor。
    # `bugfix` 的工單**結案前必須先清除錯誤示例**（見 workflow 的 cleanup 守衛）。
    # 舊工單一律 'feature' → 不追溯，既有工單不受新規則回頭清算。
    ("works", "work_kind", "TEXT NOT NULL DEFAULT 'feature'"),
    # **承重事實與確定性階梯**（2026-12-31 完整規劃 10.1a）。
    # 高風險工單結案前要說清它壓在哪一個事實上、證明到什麼程度。
    # `proof_level` 空 = 還沒交證明；`unproven` = 明說未證明（可結案但進待人清單）。
    ("works", "load_bearing_fact", "TEXT"),
    ("works", "proof_level", "INTEGER"),
    ("works", "proof_evidence", "TEXT NOT NULL DEFAULT '[]'"),
    ("works", "unproven", "INTEGER NOT NULL DEFAULT 0"),
    ("works", "risk_flags", "TEXT NOT NULL DEFAULT '[]'"),
    # **輪次欄位**（2026-12-31 完整規劃 6.1a）：分輪查詢靠這三張表帶輪次。
    # 舊資料一律空值 → 查詢時退回用時間區間切（並在證據包標明推估筆數）。
    ("rejection_log", "project_code", "TEXT"),
    ("submissions", "project_code", "TEXT"),
    ("results", "project_code", "TEXT"),
    # **證據包**（2026-12-31 完整規劃 6.2b）：結案後那一棒派工前算好的證據包（JSON）。
    ("post_close_reviews", "evidence_pack", "TEXT"),
    # **使用者明確不要哪幾類建議**（2026-12-31 完整規劃 7.3b）。
    # 空答案要分得出「使用者明確不要」與「規劃者沒問」。
    ("post_close_reviews", "declined", "TEXT"),
    # **建議的證據引用**（2026-12-31 完整規劃 6.3a）：每條建議必須引用證據編號。
    ("engine_improvements", "evidence_refs", "TEXT NOT NULL DEFAULT '[]'"),
    ("skill_improvements", "evidence_refs", "TEXT NOT NULL DEFAULT '[]'"),
    ("new_skill_requests", "evidence_refs", "TEXT NOT NULL DEFAULT '[]'"),
    # **使用者原話**（2026-12-31 完整規劃 7.3a）：每條建議的使用者原話。
    ("engine_improvements", "user_words", "TEXT"),
    ("skill_improvements", "user_words", "TEXT"),
    ("new_skill_requests", "user_words", "TEXT"),
    # **派工形狀**（2026-12-31 完整規劃 10.9.8）：
    # 派工只有兩種形狀——分工（split，一件工作拆給不同棒次接力）與
    # 競賽（arena，同一問題派給多名候選平行作答，10.7 的競賽）。
    # 形狀要記在派工紀錄上；競賽形狀的回傳缺版本或方法，整份丟棄。
    # 既有派工建立處不改就自動是分工形狀 → 舊派工紀錄預設分工，不追溯。
    ("tasks", "dispatch_shape", "TEXT NOT NULL DEFAULT 'split'"),
    # **需求掛在哪一張地圖上**（2026-12-31 完整規劃 3.1a）：
    # 探路階段的需求是走過一張地圖的 → 需求要記得住自己掛哪張地圖
    # （一條需求最多掛一張，一張地圖可掛多條需求）。
    # 舊需求一律 NULL → **不回填、不追溯**：沒有地圖的需求照舊走原流程。
    ("requirements", "map_id", "TEXT"),
    # **掃描棒對應哪一列地圖**（2026-12-31 完整規劃 10.4a）：
    # 功能地圖維護有兩波（掃描、維護），每一棒都要知道自己查的是哪一列地圖。
    # 舊工單一律 NULL → **不回填、不追溯**：沒有地圖的工單照舊走原流程。
    ("tasks", "feature_map_id", "INTEGER"),
    # **同一次維護的掃描棒與維護棒共用同一個維護編號**（2026-12-31 完整規劃 10.4a）：
    # 靠它把兩波歸成同一次維護（第一波交齊才派第二波）。
    # 舊工單一律 NULL → **不回填、不追溯**。
    ("tasks", "feature_map_run", "TEXT"),
    # **驗收條款引用手工準備票**（2026-12-31 完整規劃 5.1a）：
    # `checks.needs_user` 只寫「要人給什麼」，沒有票可追、給了沒人跑。
    # 這欄位記住條款引用哪一張手工準備票（可空＝這條不用人給資料）。
    # 既有條款一律 NULL → **不回填、不追溯**：舊條款不追算有沒有票。
    ("checks", "input_ticket_id", "TEXT"),
    # **假資料宣告**（2026-12-31 完整規劃 5.2a）：
    # `fixture_kind` 宣告這條條款用哪種假資料（synthetic 自製／sample 去識別化樣本），
    # `fixture_source` 記樣本的來源路徑或來源說明。
    # 既有條款一律 NULL → **不回填、不追溯**：不追算舊條款是不是假資料。
    ("checks", "fixture_kind", "TEXT"),
    ("checks", "fixture_source", "TEXT"),
    # **手工準備票的投放路徑**（2026-12-31 完整規劃 5.4a）：
    # 記住資料要放到專案根目錄下的哪個相對路徑（可空＝不啟用投放偵測，
    # 靠人用解決工具登記）。
    # 既有票一律 NULL → **不回填、不追溯**。
    ("decision_tickets", "input_path", "TEXT"),
    # **卡住偵測看副作用**（2026-12-31 完整規劃 10.8a）：
    # `last_side_effect_at` 記這張單最後一次產生副作用的時間（引擎寫入）；
    # `stuck_flag` 標這張單有沒有被判定卡住（0 未卡住、1 已標卡住）。
    # 舊工單一律空值／0 → **不回填、不追溯**：舊工單不因為新欄位有值就被回頭判違規。
    ("works", "last_side_effect_at", "TEXT"),
    ("works", "stuck_flag", "INTEGER NOT NULL DEFAULT 0"),
    # **第三期：候選規則與復用工具的資料結構**（2027-01-01 完整規劃 §8／§9／§10.9）。
    # 既有資料一律空值／預設值 → **不回填、不追溯**：舊資料不因為新欄位有值就被回頭判違規。
    #
    # **前提攻擊**（10.9.1）：同一道閘門第二次失敗就先檢驗前提，不要第三次硬闖。
    # `premise_check` 存待檢驗／已檢驗的內容（JSON 物件，形狀見規格）。
    ("works", "premise_check", "TEXT"),
    # **可驗證單位括號**（10.9.3）：重構或換路徑時允許暫時壞掉，但要先括號括起來。
    # `bracket_expires_at` 是引擎寫入的 24 小時期限；`legacy_paths_deleted` 記已清掉的舊路徑。
    ("works", "bracket_expires_at", "TEXT"),
    ("works", "legacy_paths_deleted", "TEXT NOT NULL DEFAULT '[]'"),
    # **先分開再串行**（10.9.5）：建單時宣告這張單會寫、且可能與別人重疊的檔案。
    ("works", "shared_files", "TEXT NOT NULL DEFAULT '[]'"),
    ("tasks", "shared_files", "TEXT NOT NULL DEFAULT '[]'"),
    # **切單與設計先查復用**（8.8b）：工單引用了哪些復用工具，結案時累計使用次數。
    ("works", "reused_tool_ids", "TEXT NOT NULL DEFAULT '[]'"),
    # **驗收綁修補指紋**（10.9.6）：驗收結論綁定被驗的那份修補內容，驗收後被改就失效。
    ("results", "patch_fingerprint", "TEXT"),
    # **完成標準即全部標準**（10.9.7）：這條驗收條款是哪個角色新增的。
    ("checks", "source_role", "TEXT"),
    # **給人看的決策文件格式**（10.9.12）：要人拍板的文件有字數預算，結構化內容存這一欄。
    ("checks", "human_doc", "TEXT"),
    # **冪等操作與證據新鮮度**（10.9.4）：證據擷取時間，空值時退回用建立時間判斷。
    ("evidence", "captured_at", "TEXT"),
    # **經驗提醒退場與分流**（8.5b）：`kind` 分格式類／判斷類（投遞範圍不同），
    # `status` 分還在投遞／已退場。
    ("work_instructions", "kind", "TEXT NOT NULL DEFAULT 'judgment'"),
    ("work_instructions", "status", "TEXT NOT NULL DEFAULT 'active'"),
    # **先手工做第一個再造工具**（10.9.2）：標已驗證的工具要附第一個實例與重跑結果。
    ("reusable_tools", "proof_unit", "TEXT"),
    ("reusable_tools", "proof_rerun_result", "TEXT"),
]

#: 舊預設 → 新預設（spec 改了上限時用）。
#: **只換「等於舊預設」的值**——人自己調過的數字不動。
SETTING_DEFAULTS_CHANGED = [
    ("max_return", "3", "2"),   # spec 第 4(b) 步：連續兩次未結案就停等人類
]


def migrate_settings(conn: sqlite3.Connection) -> List[str]:
    """把還是舊預設值的設定換成新的（人調過的不動）。"""
    changed: List[str] = []
    for name, old, new in SETTING_DEFAULTS_CHANGED:
        row = conn.execute(SQL_SETTING_VALUE,
                           (name,)).fetchone()
        if row is None or row[0] != old:
            continue
        conn.execute("UPDATE settings SET value = ? WHERE key = ?", (new, name))
        changed.append("%s: %s → %s" % (name, old, new))
    return changed


def migrate_solutions_without_context_unique(conn: sqlite3.Connection) -> List[str]:
    """**SUBAGENT 取消**（2026-11-23）：`solutions` 不再要求每案不同的 context id。

    舊 schema：`subagent_context_id TEXT NOT NULL` ＋ `UNIQUE (work_id, subagent_context_id)`。
    新 schema：欄位可空、拿掉 UNIQUE（兩案不再由不同 SUBAGENT 產生，改由 THINKER 一棒產出）。

    SQLite 沒有 `ALTER COLUMN` → 只能重建表（資料照抄、id 不變）。
    已經是新版就跳過（看 DDL 有沒有那條 UNIQUE）。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'solutions'").fetchone()
    ddl = (row[0] if row else "") or ""
    if "UNIQUE (work_id, subagent_context_id)" not in ddl:
        return []
    conn.executescript(
        "PRAGMA foreign_keys=off;"
        "CREATE TABLE solutions_new ("
        " id TEXT PRIMARY KEY,"
        " work_id TEXT NOT NULL REFERENCES works(id),"
        " subagent_context_id TEXT,"
        " approach TEXT NOT NULL,"
        " cost TEXT, change_scope TEXT, effort TEXT, risk TEXT,"
        " verifiable_by TEXT, reuses TEXT, design_note TEXT,"
        " round INTEGER NOT NULL DEFAULT 1,"
        " created_at TEXT NOT NULL);"
        "INSERT INTO solutions_new SELECT id, work_id, subagent_context_id, approach, cost,"
        " change_scope, effort, risk, verifiable_by, reuses, design_note, round, created_at"
        " FROM solutions;"
        "DROP TABLE solutions;"
        "ALTER TABLE solutions_new RENAME TO solutions;")
    return ["solutions: 取消 subagent_context_id 的 NOT NULL 與 UNIQUE"]


def migrate_schema(conn: sqlite3.Connection) -> List[str]:
    """把既有資料庫補到當前 schema（只加欄位）。回傳實際動了什麼。"""
    applied: List[str] = []
    applied.extend(migrate_solutions_without_context_unique(conn))
    tables = set(r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall())
    for table, column, definition in MIGRATIONS:
        if table not in tables:
            continue
        columns = set(r[1] for r in conn.execute(
            "PRAGMA table_info(%s)" % table).fetchall())
        if column in columns:
            continue
        try:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, definition))
            applied.append("%s.%s" % (table, column))
        except sqlite3.Error:
            continue
    return applied


def init_db(conn: sqlite3.Connection) -> None:
    """建立 schema（可重複呼叫）並補齊既有資料庫缺的欄位。"""
    conn.executescript(SCHEMA)
    migrate_schema(conn)
    migrate_settings(conn)
    ensure_setting(conn, "project_code", "")
    ensure_setting(conn, "name", "")
    ensure_setting(conn, "opencode_endpoint", "")
    ensure_setting(conn, "max_rework", "2")
    ensure_setting(conn, "max_revision", "2")
    ensure_setting(conn, "max_return", "2")
    ensure_setting(conn, "max_dispatch", "5")
    ensure_setting(conn, "max_review", "2")
    ensure_setting(conn, "max_deferrals", "240")
    ensure_setting(conn, "seat_stale_hours", "12")
    ensure_setting(conn, "max_receipt_expires", "3")


# ---------------------------------------------------------------- 交易

@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """交易邊界。**可巢狀**（內層用 SAVEPOINT）。

    外層開 BEGIN IMMEDIATE（先拿寫鎖，避免升級鎖時死鎖）；
    內層用 SAVEPOINT，例外時只回捲內層。

    同一條連線可能被多個執行緒用（工具呼叫 ＋ 背景 timer），
    所以整段交易由連線上的 `_fbf_lock` 序列化——**不讓兩個執行緒交錯進同一個交易**。
    """
    lock = getattr(conn, "_fbf_lock", None)
    if lock is not None:
        lock.acquire()
    try:
        if conn.in_transaction:
            name = "sp_%d" % int(time.time() * 1000000 % 1000000000)
            conn.execute("SAVEPOINT %s" % name)
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK TO %s" % name)
                conn.execute("RELEASE %s" % name)
                raise
            conn.execute("RELEASE %s" % name)
            return

        # **磁碟失聯的守門**（2026-12-25）：磁碟被強制卸載後，這條連線握著的
        # fd 指向失效的 vnode → 寫入／讀取直接 SIGBUS，行程整個爆掉（實測 5 次）。
        # 交易開始前先問一次「正本路徑還讀得到嗎」，讀不到就**明確報錯**，
        # 讓呼叫端回一句人話，而不是讓行程死在無效映射上。
        root = project_root_of(conn)
        if root:
            reachable, reason = db_reachable(root)
            if not reachable:
                raise StoreUnavailable(reason)

        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        if lock is not None:
            lock.release()


# ---------------------------------------------------------------- 設定

def ensure_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (key, value))


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute(SQL_SETTING_VALUE, (key,)).fetchone()
    if row is None:
        return default
    return row["value"]


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def limit_of(conn: sqlite3.Connection, key: str, default: int) -> int:
    """讀上限設定；壞值退回預設（不要因為設定壞掉就停機）。"""
    raw = get_setting(conn, key, str(default))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


# ---------------------------------------------------------------- 共用存取小工具
#
# 同一個概念（讀一張單、標待人、計數器歸零）在多處重複時，
# 呼叫端只寫一次意圖，SQL 與參數留在此處。

def counter_mark_once(conn: sqlite3.Connection, name: str) -> bool:
    """**一次性標記**：還沒標過就插旗並回 True；已標過就什麼都不做、回 False。"""
    row = conn.execute(SQL_COUNTER_COUNT_BY_NAME, (name,)).fetchone()
    if row is not None and int(row["n"]):
        return False
    conn.execute(SQL_COUNTER_INSERT_ONE, (name,))
    return True


def counter_value(conn: sqlite3.Connection, name: str) -> int:
    """讀計數器目前的值；沒有這個計數器就當 0。"""
    row = conn.execute(SQL_COUNTER_VALUE, (name,)).fetchone()
    return int(row["value"]) if row else 0


def counter_reset(conn: sqlite3.Connection, name: str) -> None:
    """計數器歸零（配額用完後重發、清停等人時重置）。"""
    conn.execute(SQL_COUNTER_RESET, (name,))


def fetch_task(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    """讀一張棒；不存在回 None。"""
    return conn.execute(SQL_TASK_BY_ID, (task_id,)).fetchone()


def fetch_work(conn: sqlite3.Connection, work_id: str) -> Optional[sqlite3.Row]:
    """讀一張工單；不存在回 None。"""
    return conn.execute(SQL_WORK_BY_ID, (work_id,)).fetchone()


def mark_task_done(conn: sqlite3.Connection, task_id: str) -> None:
    """收掉一棒（做完了）。"""
    conn.execute(SQL_TASK_SET_DONE, (now(), task_id))


def cancel_task(conn: sqlite3.Connection, task_id: str) -> None:
    """作廢一棒（不等它做完）。"""
    conn.execute(SQL_TASK_SET_CANCELLED, (now(), task_id))


def cancel_tasks_of_session(conn: sqlite3.Connection, session_id: str) -> int:
    """作廢這個 session 名下**還開著**的棒；回傳作廢了幾張。"""
    cur = conn.execute(SQL_TASK_CANCEL_BY_SESSION, (now(), session_id))
    return int(cur.rowcount)


def cancel_tasks_of_work(conn: sqlite3.Connection, work_id: str) -> int:
    """作廢這張工單底下**還開著**的棒；回傳作廢了幾張。"""
    cur = conn.execute(SQL_TASK_CANCEL_BY_WORK, (now(), work_id))
    return int(cur.rowcount)


def mark_work_awaiting(conn: sqlite3.Connection, work_id: str, reason: str) -> None:
    """把工單標成**待人處理**，並記下為什麼。"""
    conn.execute(SQL_WORK_SET_AWAITING, (reason, now(), work_id))


# ---------------------------------------------------------------- ID

def next_id(conn: sqlite3.Connection, counter: str, prefix: str, width: int = 3) -> str:
    """產生流水號（R-001 / W-001 / MS-001 / IS-001 / S-000001 / MAP-001 / DT-001）。"""
    conn.execute(SQL_COUNTER_INSERT_ZERO, (counter,))
    conn.execute(SQL_COUNTER_INCREMENT, (counter,))
    row = conn.execute(SQL_COUNTER_VALUE, (counter,)).fetchone()
    return "%s-%0*d" % (prefix, width, int(row["value"]))


# ---------------------------------------------------------------- 租約

def read_lease(conn: sqlite3.Connection, name: str = LEASE_COORDINATOR) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT name, generation, owner, expires_at FROM leases WHERE name = ?",
                       (name,)).fetchone()
    if row is None:
        return None
    return {"name": row["name"], "generation": int(row["generation"]),
            "owner": row["owner"], "expires_at": float(row["expires_at"])}


def acquire_lease(conn: sqlite3.Connection, owner: str,
                  ttl: float = LEASE_TTL_SECONDS,
                  name: str = LEASE_COORDINATOR,
                  force: bool = False) -> Optional[int]:
    """取得租約。**拿不到就回 None**（不要靜默搶）。

    規則（規格第 6 節）：
    - 租約還在且持有者不是自己 → 拿不到（除非 `force`，見下）。
    - 租約已過期 → 新持有者接手，**世代 +1**。
    - 自己已持有 → 續約，世代不變。

    `force=True`：**強制接手**（世代 +1）。只有在一種情況下用——
    持有者跑的是**舊版**引擎，而新版必須接管（否則舊行程會一直霸著租約，
    新版的修正永遠載入不了）。世代 +1 會讓舊行程的續約立刻失敗 →
    舊行程自然收手，不會兩個行程同時寫 ✓。
    """
    current = read_lease(conn, name)
    stamp = now_epoch()
    if current is None:
        conn.execute("INSERT INTO leases(name, generation, owner, expires_at) VALUES (?, 1, ?, ?)",
                     (name, owner, stamp + ttl))
        return 1
    if current["owner"] == owner:
        conn.execute(SQL_LEASE_SET_EXPIRES, (stamp + ttl, name))
        return current["generation"]
    if current["expires_at"] > stamp and not force:
        return None
    generation = current["generation"] + 1
    conn.execute("UPDATE leases SET generation = ?, owner = ?, expires_at = ? WHERE name = ?",
                 (generation, owner, stamp + ttl, name))
    return generation


def renew_lease(conn: sqlite3.Connection, owner: str, generation: int,
                ttl: float = LEASE_TTL_SECONDS,
                name: str = LEASE_COORDINATOR) -> bool:
    """續約。**世代不符就失敗**——舊進程不得續到新世代的租約。"""
    current = read_lease(conn, name)
    if current is None:
        return False
    if current["owner"] != owner or current["generation"] != generation:
        return False
    conn.execute(SQL_LEASE_SET_EXPIRES, (now_epoch() + ttl, name))
    return True


def lease_valid(conn: sqlite3.Connection, owner: str, generation: int,
                name: str = LEASE_COORDINATOR) -> bool:
    """寫入前驗租約世代。"""
    current = read_lease(conn, name)
    if current is None:
        return False
    return current["owner"] == owner and current["generation"] == generation


def release_lease(conn: sqlite3.Connection, owner: str, generation: int,
                  name: str = LEASE_COORDINATOR) -> None:
    current = read_lease(conn, name)
    if current and current["owner"] == owner and current["generation"] == generation:
        conn.execute("UPDATE leases SET expires_at = 0 WHERE name = ?", (name,))


# ---------------------------------------------------------------- 寫入

def bump_version(conn: sqlite3.Connection, table: str, row_id: str,
                 expected_version: int) -> bool:
    """樂觀鎖更新主體。**回 False 代表被別人改過或提交已過期。**

    呼叫端拿到 False 必須標 `stale`，不可重試套用。
    """
    cur = conn.execute(
        "UPDATE %s SET version = version + 1, updated_at = ? WHERE id = ? AND version = ?"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        % table, (now(), row_id, expected_version))
    return cur.rowcount == 1


def journal(conn: sqlite3.Connection, op: str, target_id: str = "",
            actor: str = "", session_id: str = "", detail: Any = None) -> None:
    import json
    conn.execute(
        "INSERT INTO journal(ts, op, actor, session_id, target_id, detail) VALUES (?,?,?,?,?,?)",
        (now(), op, actor, session_id, target_id,
         json.dumps(detail, ensure_ascii=False) if detail is not None else None))


def record_decision(conn: sqlite3.Connection, scan_id: str, action: str,
                    target_id: str = "", from_state: str = "", to_state: str = "",
                    submission_id: str = "", receipt_id: str = "",
                    gaps: Optional[Iterable[str]] = None,
                    detail: Optional[Dict[str, Any]] = None) -> int:
    """追加一筆裁決紀錄。**只追加，不更新。**"""
    import json
    cur = conn.execute(
        "INSERT INTO decisions(scan_id, target_id, from_state, to_state, submission_id,"
        " receipt_id, gaps, action, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (scan_id, target_id, from_state, to_state, submission_id, receipt_id,
         json.dumps(list(gaps or []), ensure_ascii=False), action,
         json.dumps(detail or {}, ensure_ascii=False), now()))
    return int(cur.lastrowid)
