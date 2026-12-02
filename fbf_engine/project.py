"""**專案加入**：讓一個新專案自己加入這個 FBF ENGINE。

兩個動作：

1. `join_project(root, ...)`——建立正本（`fbf_engine.db`）、寫專案代碼、
   建三個角色席位，並把這個 MCP 寫進該專案的設定檔（帶 `FBF_PROJECT_ROOT`）。
   **冪等**：已經是專案就只補缺的那一份，不會洗掉既有資料。
2. `bind_session(session_id, root)`／`session_root(session_id)`——記住
   「這個 session 屬於哪個專案」，讓**當下這條 MCP 連線**立刻服務那個專案。

CLI（`fbf.py join`）與 MCP 工具（`fbflow_project_join`）走**同一份**邏輯，
不會有兩套「加入」的定義。

## session→專案的綁定放在哪

放在**全域狀態檔**（家目錄下的 `.fbflow` 資料夾），**不放 MCP 安裝目錄**——
安裝目錄整棵樹都不放專案資料（見 `paths.py`），那是這套系統的硬規則。
這張表記的是「這個 session 現在服務哪個專案」，是執行狀態，不是專案正本；
正本仍然只在**那個專案自己的目錄裡**。
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import paths, store

#: 專案代碼用的字元（去掉容易看錯的 0／1／I／O）。
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

#: 專案代碼的狀態。
CODE_ACTIVE = "active"
CODE_CLOSED = "closed"

#: **舊正本裡寫死的兩個 ID**（2026-11-28 遷移用）。
#:
#: 升級前，結案審固定是 `PRJ-001`、結案後詢問固定是 `PCR-001`。
#: 現在這兩列的 ID ＝當前專案代碼 → 舊正本要把狀態**補登**到第一代代碼上，
#: 否則那個專案會看起來「從來沒結案過」。
LEGACY_REVIEW_ID = "PRJ-001"
LEGACY_POST_CLOSE_ID = "PCR-001"

#: 新專案預設建立的三個角色席位。
DEFAULT_SEATS: Tuple[Tuple[str, str], ...] = (
    ("PLANNER", "P1"),
    ("THINKER", "T1"),
    ("WORKER", "W1"),
)

#: session→專案的綁定檔（全域狀態，**不是**專案正本）。
SESSION_BINDINGS_FILE = "session_projects.json"


class JoinError(Exception):
    """加入失敗。`code` 是穩定代碼，`message` 是人可讀說明。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- 綁定

def global_state_dir() -> str:
    """全域狀態資料夾（家目錄下的 `.fbflow`）。"""
    return os.path.join(os.path.expanduser("~"), ".fbflow")


def session_bindings_path() -> str:
    """session→專案的綁定檔路徑。"""
    return os.path.join(global_state_dir(), SESSION_BINDINGS_FILE)


def _load_bindings() -> Dict[str, str]:
    """讀綁定表。讀不到或壞掉 → 當作空的（不因為壞掉就讓整個引擎不能用）。"""
    path = session_bindings_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()
            if isinstance(k, str) and isinstance(v, str) and v.strip()}


def _save_bindings(data: Dict[str, str]) -> None:
    path = session_bindings_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")


def bind_session(session_id: str, root: str) -> str:
    """把「這個 session 服務哪個專案」記下來。回傳綁定的專案根。

    冪等：同一個 session 再綁一次，就是改指向新的專案。
    """
    if not session_id:
        return ""
    root = os.path.abspath(os.path.expanduser(root))
    data = _load_bindings()
    data[session_id] = root
    _save_bindings(data)
    return root


def session_root(session_id: str) -> str:
    """這個 session 綁的專案根；沒綁過 → 空字串。"""
    if not session_id:
        return ""
    return _load_bindings().get(session_id, "")


def unbind_session(session_id: str) -> None:
    """解除綁定（專案被刪掉或 session 換工單時用）。"""
    if not session_id:
        return
    data = _load_bindings()
    if data.pop(session_id, None) is not None:
        _save_bindings(data)


# ---------------------------------------------------------------- 加入

def generate_code(conn: sqlite3.Connection) -> str:
    """產生一個**沒被用過**的專案代碼。

    **每一輪專案各一個**（2026-11-28 使用者裁決）→ 不能撞上任何用過的，
    包括**已經封存的舊代碼**（那是歷史，要留著查得到）。
    """
    used = {r["code"] for r in conn.execute("SELECT code FROM project_codes")}
    used.add(store.get_setting(conn, "project_code", ""))
    for _ in range(50):
        suffix = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        code = "PRJ-%s" % suffix
        if code not in used:
            return code
    raise JoinError("project.code-failed", "產生專案代碼失敗")


def code_row(conn: sqlite3.Connection, code: str):
    """這個專案代碼在 `project_codes` 裡的那一列。"""
    return conn.execute("SELECT * FROM project_codes WHERE code = ?", (code,)).fetchone()


def current_code(conn: sqlite3.Connection) -> str:
    """**當前專案代碼**；還沒有就產生第一個（並記進 `project_codes`）。

    **舊正本補登**：升級前建好的專案沒有 `project_codes` 的資料 →
    這裡補一列當第一代，狀態依 `settings.closed_at` 判斷；
    舊的結案審那一列（寫死的 `PRJ-001`）也**補登**到這個代碼上——
    否則那個專案會看起來「從來沒結案過」。
    """
    code = store.get_setting(conn, "project_code", "")
    if not code:
        code = generate_code(conn)
        with store.tx(conn):
            store.set_setting(conn, "project_code", code)
            conn.execute(
                "INSERT OR IGNORE INTO project_codes(code, seq, state, reason, created_at)"
                " VALUES (?,?,?,?,?)",
                (code, 1, CODE_ACTIVE, "首次使用", store.now()))
        return code
    ensure_rows(conn, code)
    return code


def ensure_rows(conn: sqlite3.Connection, code: str) -> None:
    """**把這個專案代碼在正本裡該有的列補齊**（冪等）。

    兩件事：

    1. `project_codes` 那一列（沒有就補，狀態依 `closed_at` 判斷）。
    2. `project_reviews` 那一列——**只有舊正本需要補登**：
       把寫死那個 ID（`PRJ-001`）的狀態搬過來。
       （新專案不補：讓 `_maybe_review_project` 自己建立，version 才會是 1。）
    """
    if code_row(conn, code) is None:
        closed = bool(store.get_setting(conn, "closed_at", ""))
        seq = int(conn.execute(
            "SELECT MAX(seq) AS s FROM project_codes").fetchone()["s"] or 0) + 1
        with store.tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO project_codes(code, seq, state, reason, created_at,"
                " closed_at) VALUES (?,?,?,?,?,?)",
                (code, seq, CODE_CLOSED if closed else CODE_ACTIVE, "升級前建檔",
                 store.now(), store.now() if closed else None))
    if conn.execute("SELECT 1 FROM project_reviews WHERE id = ?",
                    (code,)).fetchone() is None:
        legacy = conn.execute(
            "SELECT state, reason, created_at, updated_at FROM project_reviews"
            " WHERE id = ?", (LEGACY_REVIEW_ID,)).fetchone()
        if legacy is None:
            return              # 新專案 → 讓引擎自己建那一列
        with store.tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO project_reviews(id, state, version, review_count,"
                " reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (code, legacy["state"], 1, 1, legacy["reason"],
                 legacy["created_at"], legacy["updated_at"]))


def is_closed(conn: sqlite3.Connection, code: str = "") -> bool:
    """**這個專案（這一輪）已經結案了嗎？**

    「已結案」是**「開新工單 → 視為新專案」**的判準（使用者裁決 2026-11-28），
    所以它必須**耐得住**：不能被任何「重開」動作清掉，
    否則判準會失效（清掉的當下還沒開新工單，之後就分不出新舊了）。
    """
    code = code or current_code(conn)
    row = code_row(conn, code)
    if row is not None:
        return str(row["state"]) == CODE_CLOSED
    return bool(store.get_setting(conn, "closed_at", ""))


def close_code(conn: sqlite3.Connection, code: str = "", when: str = "") -> None:
    """**這個專案代碼封存**——這一輪結束了。"""
    code = code or current_code(conn)
    with store.tx(conn):
        conn.execute(
            "UPDATE project_codes SET state = ?, closed_at = ? WHERE code = ?",
            (CODE_CLOSED, when or store.now(), code))


def issue_code(conn: sqlite3.Connection, reason: str = "") -> str:
    """**開一個新專案**：發新的專案代碼，前一個代碼封存。

    生命週期歸零（新的結案審列、新的結案後詢問列）由呼叫端負責。
    """
    old = current_code(conn)
    code = generate_code(conn)
    seq = int(conn.execute(
        "SELECT MAX(seq) AS s FROM project_codes").fetchone()["s"] or 0) + 1
    now = store.now()
    with store.tx(conn):
        conn.execute("UPDATE project_codes SET state = ?, closed_at = ?"
                     " WHERE code = ? AND state = ?",
                     (CODE_CLOSED, now, old, CODE_ACTIVE))
        conn.execute(
            "INSERT INTO project_codes(code, seq, state, reason, created_at)"
            " VALUES (?,?,?,?,?)", (code, seq, CODE_ACTIVE, reason, now))
        store.set_setting(conn, "project_code", code)
        # **席位跟著換代碼**——session 的私有提示詞要顯示當前這一輪。
        conn.execute("UPDATE roles SET project_code = ? WHERE project_code <> ''", (code,))
    return code


def review_id(conn: sqlite3.Connection) -> str:
    """**這一輪的結案審 ID**＝當前專案代碼。"""
    return current_code(conn)


def post_close_id(conn: sqlite3.Connection) -> str:
    """**這一輪的結案後詢問 ID**（跟結案審同一個代碼）。"""
    code = current_code(conn)
    return "PCR-%s" % (code[4:] if code.startswith("PRJ-") else code)


def resolve_join_target(cwd: str, requested: str = "") -> str:
    """決定要加入的專案根，並擋掉不該加入的位置。

    規則（都是為了讓「session 不能亂指一個地方就把正本寫進去」）：

    - **引擎的安裝目錄（含子目錄）不行**——那裡不放專案資料。
    - **只能加入目前工作目錄，或它的子目錄**——session 宣告的是
      「我現在就在這個專案裡工作」。不給路徑就用目前工作目錄。
    """
    base = os.path.abspath(os.path.expanduser(cwd or os.getcwd()))
    root = os.path.abspath(os.path.expanduser(requested)) if requested else base
    if paths.is_under_mcp_root(root):
        raise JoinError("project.root-is-mcp",
                        "引擎的安裝目錄不存放專案資料（含其子目錄），"
                        "不能在這裡建立正本：%s" % root)
    if root != base and not root.startswith(base + os.sep):
        raise JoinError("project.root-outside-cwd",
                        "只能加入目前工作目錄或它的子目錄（現在是 %s）。"
                        "請先 cd 到那個專案再呼叫。" % base)
    return root


def join_project(root: str, name: str = "", endpoint: str = "",
                 python_command: str = "", write_config: bool = True,
                 seats: Optional[List[Tuple[str, str]]] = None,
                 agent: str = "opencode", host_root: str = "") -> Dict[str, Any]:
    """讓一個目錄成為 FBF 專案，並把這個 MCP 寫進它的設定檔。

    **冪等**：已經是專案 → 不重建資料庫、不改專案代碼，只補缺的角色席位
    與設定檔。

    `host_root`：見 `paths.to_host_path`（設定檔在別台機器讀時的路徑轉換）。

    回傳：專案根、專案代碼、正本路徑、新建的席位、寫進去的設定檔。
    """
    root = os.path.abspath(os.path.expanduser(root))
    if paths.is_under_mcp_root(root):
        raise JoinError("project.root-is-mcp",
                        "引擎的安裝目錄不存放專案資料（含其子目錄），"
                        "不能在這裡建立正本：%s" % root)
    os.makedirs(root, exist_ok=True)
    existed = os.path.isfile(store.db_path(root))

    conn = store.connect(root)
    try:
        store.init_db(conn)
        # **專案代碼＝生命週期的錨點**（2026-11-28 使用者裁決）：
        # 走建立流程 → 發第一個代碼，並記進 `project_codes`。
        # 再次 join 是冪等的 → **不會**換代碼（那不是重啟，是同一個專案）。
        code = current_code(conn)
        with store.tx(conn):
            # **不覆蓋既有的專案名**——再次 join 是冪等的，不是重新初始化。
            if name or not store.get_setting(conn, "name", ""):
                store.set_setting(conn, "name", name or os.path.basename(root))
            if endpoint:
                store.set_setting(conn, "opencode_endpoint", endpoint)
        created: List[str] = []
        for role, short in (seats or list(DEFAULT_SEATS)):
            with store.tx(conn):
                row = conn.execute(
                    "SELECT session_id FROM roles WHERE role = ? AND short_name = ?",
                    (role, short)).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO roles(role, short_name, session_id, agent, status,"
                        " project_code, workdir, created_at)"
                        " VALUES (?,?,NULL,?, 'active', ?, '', ?)",
                        (role, short, agent, code, store.now()))
                    created.append("%s／%s" % (role, short))
        store.journal(conn, "project.join", code,
                       detail={"root": root, "created": not existed})
        effective_endpoint = store.get_setting(conn, "opencode_endpoint", "")
    finally:
        conn.close()

    config = ""
    claude_config = ""
    if write_config:
        command = python_command or sys.executable
        config = paths.merge_server(os.path.join(root, "opencode.json"),
                                    project_root=root, host_root=host_root,
                                    python_command=command)
        claude_config = paths.merge_claude(os.path.join(root, ".mcp.json"),
                                           project_root=root, host_root=host_root,
                                           python_command=command)

    return {"project_root": root, "project_code": code,
            "db": store.db_path(root), "created": not existed,
            "roles_created": created, "config": config,
            "claude_config": claude_config,
            "opencode_endpoint": effective_endpoint}
