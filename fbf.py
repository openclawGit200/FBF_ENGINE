#!/usr/bin/env python3
"""FBF ENGINE 的**人類控制面 CLI**。

規格第 11 節：
> 人類 CLI 只提供 `init`、`requirement confirm`、`engine status`、`engine tick --once`、
> `awaiting list`、`awaiting resolve`、`project close`。
> **不得把這些命令掛在 session 可見的 MCP 工具上。**

所以這個檔案是**給人用的**，不是給 session 用的。session 的唯一通道是 MCP 工具。

兩處為了讓系統真的能跑而做的調整（已在 `DEVIATIONS.md` 記錄）：
1. `requirement confirm` 也能「建立並確認」——否則需求無從產生，
   追溯鏈（需求 → 工單 → 驗收方式 → 證據）的第一節會懸空，而
   `fbflow_work_create` 要求 `requirement_id` 指向已確認的需求。
2. 多一組 `session bind`／`session list`／`session revoke`——
   規格第 7 節要求「host 綁定的 session 身分」是主證據，
   但 §11 的命令清單沒有任何建立綁定的入口。沒有它，MCP 寫入工具永遠是關閉的。

第三處調整（2026-11-30，補引擎缺口②）：
3. 多一組 `threshold approve`——**「門檻不得降低」唯一的出路**。
   有些門檻結構性不可達（實例：macOS TCC 擋掉 launchd 讀 ~/Documents），
   沒有這條路，單子會永遠僵住（角色不能改、不改又過不了）。
   它**只在人的通道**（跟 `requirement confirm` 同一個理由）：
   角色的動作不能自己核准自己要的放寬，否則那條規則形同虛設。
   配套規則（一次核准只對一次修訂有效、只限那張單的那幾條 check）見 spec。

第四處調整（2026-12-04，DEC-023／DEC-025）：多兩組**只讀清單**——
`seat requests`（席位釋放請求）與 `capacity advisories`（產能諮詢）。
它們**不動任何東西**，只是讓「人看得到引擎敲了門、還在等誰回覆」
（問題送出去沒有人看見，正是這兩條路徑要修的洞）。
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import secrets
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fbf_engine import (claude_command, compact, dashboard, engine, ocserver,  # noqa: E402
                        office, opencode_command, paths, project, prompts,
                        rule_pipeline, skill_library, store, workflow)
from fbf_engine.mcp_server import CREDENTIALS_DIR, CREDENTIALS_FILE  # noqa: E402

#: 專案代碼格式：PRJ- + 6 碼大寫英數


def _out(payload: Any) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）
    return 0


def _err(code: str, message: str, **details: Any) -> int:
    print(  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）
        json.dumps({"ok": False, "code": code, "message": message,
                    "details": details}, ensure_ascii=False, indent=2),
          file=sys.stderr)
    return 1


def _unknown_covers(conn: Any, interview: Any,
                    allow: Optional[List[str]] = None) -> List[str]:
    """`covers` 裡**不存在**的需求 id（→ 內容類缺口 `grill.cover_unknown`）。

    `allow`＝**允許的例外**（建立並確認時，「正要建立的那條需求」還不存在
    → 允許先寫在 `covers` 裡）。
    """
    extra = set(allow or [])
    return [rid for rid in workflow.interview_covers(interview)
            if rid not in extra
            and not conn.execute("SELECT 1 FROM requirements WHERE id = ?",
                                 (rid,)).fetchone()]


def _peek_next_requirement_id(conn: Any) -> str:
    """**預覽**下一個需求 id（**不動計數器**）。

    建立並確認時，人寫的訪談紀錄裡 `covers` 可能先寫上
    「正要建立的那條需求」的 id → 那是正常的（它還沒被建立）。
    """
    row = conn.execute(store.SQL_COUNTER_VALUE, ("requirements",)).fetchone()
    value = int(row["value"]) + 1 if row else 1
    return "R-%03d" % value


def _apply_interview_to_covers(conn: Any, interview: Any) -> List[str]:
    """把訪談紀錄寫進 **`covers` 裡存在且未確認**的需求 → 回傳寫了哪幾條。

    **一場訪談可以涵蓋多條需求**（2026-12-29 決策 2）→
    那些需求之後**不用再給 `--interview-file`** 就准被確認。
    **既有已確認的需求不追溯**。
    """
    written: List[str] = []
    for rid in workflow.interview_covers(interview):
        row = conn.execute("SELECT confirmed_at FROM requirements WHERE id = ?",
                           (rid,)).fetchone()
        if row is None or (row["confirmed_at"] or "").strip():
            continue
        conn.execute("UPDATE requirements SET interview = ? WHERE id = ?",
                     (json.dumps(interview, ensure_ascii=False), rid))
        written.append(rid)
    return written


def _load_interview_file(path: str) -> Any:
    """讀**訪談紀錄檔**（JSON）。沒給路徑 → 回 None。

    讀不到／不是合法 JSON → 丟 ValueError（人話）。
    （2026-12-29 DEC-062：需求沒有訪談紀錄就不准被確認。）
    """
    if not (path or "").strip():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as exc:
        raise ValueError("讀不到訪談紀錄檔 %s：%s" % (path, exc)) from exc
    except ValueError as exc:
        raise ValueError("訪談紀錄檔 %s 不是合法的 JSON：%s" % (path, exc)) from exc


def _interview_problem(interview: Any) -> Optional[Tuple[str, str]]:
    """訪談紀錄**資料錯誤** → (缺口代碼, 人話)；沒問題回 None。

    **只擋資料錯誤**（形狀不對、id 不存在）——
    「還有未決項」「還有沒講過的假設」**不擋**
    （2026-12-29 使用者指示：訪談結束由 PLANNER 判斷，
    引擎不准用未決項去擋結束 → 只留痕，讓人在確認之前看得到）。
    """
    gaps, details = workflow.check_interview(interview)
    blocking = workflow.blocking_interview_gaps(gaps)
    if not blocking:
        return None
    return (blocking[0], workflow.interview_problem_text(
        blocking, [d for d in details if d.get("code") in blocking]))


def _interview_of(row: Any) -> Any:
    """從需求列取出**解析好的**訪談紀錄（沒有／壞掉 → None）。

    `requirements.interview` 存的是 JSON 字串；要給人看的時候得先解析。
    """
    raw = ""
    try:
        raw = (row["interview"] or "") if row is not None else ""
    except (KeyError, IndexError, TypeError):
        raw = ""
    if not str(raw).strip():
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _force_utf8_output() -> None:
    """CLI 的輸出**固定 UTF-8**。

    這份輸出不只是給人看的——工具與 agent 也會讀它。Windows 的預設主控台編碼
    是 cp950（不是 UTF-8），不強制就會吐出**UTF-8 讀取端解不掉的位元組**，
    中文欄位變成亂碼。輸出格式不該由字碼頁或環境變數決定。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


class ProjectRootError(Exception):
    """要操作的根目錄**不合法**（例如 MCP 根目錄）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ProjectNotFound(Exception):
    """要操作的目錄**不是** FBF 專案。

    為什麼要有這個錯：CLI 若在錯的目錄執行，`store.connect` ＋ `init_db`
    會**憑空建立**一份空正本 → 指令讀寫的是一份沒人認領的空資料庫，
    卻回報成功（實測：`role release` 回 `released_session: ""`，而真正的
    專案席位原封不動 → 新 session 重新認領照樣被擋）。
    **寧可直接報錯，也不要在錯的地方寫出正本。**
    """

    def __init__(self, root: str):
        super().__init__(root)
        self.root = root


#: 這個套件自己的根目錄。**引擎的安裝目錄不存放專案資料**（含其子目錄）。
#:
#: 判斷「某個路徑是不是在它底下」請用 `paths.is_under_mcp_root()`——
#: 那邊會做 symlink 解析，這裡的字串比對不會。
MCP_ROOT = paths.mcp_root()


def _resolve_root(args: argparse.Namespace) -> str:
    """把「要看哪個專案」解析成絕對路徑。

    順序：`--project` → 環境變數 `FBF_PROJECT_ROOT` → 目前目錄。
    **只在這裡解析路徑**，不碰檔案——有沒有這個專案由 `_project_root` 判斷。
    """
    explicit = (getattr(args, "project", None) or "").strip()
    if not explicit:
        explicit = os.environ.get("FBF_PROJECT_ROOT", "").strip()
    if not explicit:
        explicit = os.getcwd()
    return os.path.abspath(os.path.expanduser(explicit))


def _root(args: argparse.Namespace) -> str:
    """要**建立**專案的根目錄（`init`／`join` 才用）。

    其餘指令一律走 `_project_root`——那裡會擋掉「這裡不是專案」。
    """
    return _resolve_root(args)


def _project_root(args: argparse.Namespace) -> str:
    """要操作的專案根目錄。**必須已經是 FBF 專案**，否則報錯。

    這是「釋放跟認領讀不同地方」的根因修法：
    - 沒有 `--project` 也沒有 `FBF_PROJECT_ROOT` → 落在目前目錄；
      那裡若不是專案 → 明確報錯，**不再憑空建立空正本**。
    - 明確指定的目錄若沒有正本 → 同樣報錯（不猜、不建立）。
    """
    root = _resolve_root(args)
    if paths.is_under_mcp_root(root):
        raise ProjectRootError(
            "project.root-is-mcp",
            "引擎的安裝目錄不存放專案資料（含其子目錄），"
            "不能把它當專案來操作：%s" % root)
    if not os.path.isfile(store.db_path(root)):
        raise ProjectNotFound(root)
    return root


def _conn(args: argparse.Namespace):
    root = _project_root(args)
    conn = store.connect(root)
    store.init_db(conn)
    return conn


# ---------------------------------------------------------------- init

def cmd_init(args: argparse.Namespace) -> int:
    """建立專案正本。**不覆蓋既有專案。**"""
    root = _root(args)
    if paths.is_under_mcp_root(root):
        return _err("project.root-is-mcp",
                    "引擎的安裝目錄不存放專案資料（含其子目錄），"
                    "不能在這裡建立正本：%s" % root)
    path = store.db_path(root)
    if os.path.exists(path) and not args.force:
        return _err("project.exists", "這個專案已經初始化了：%s" % path)
    os.makedirs(root, exist_ok=True)
    conn = store.connect(root)
    store.init_db(conn)
    try:
        code = (args.code or project.generate_code(conn)).upper()
    except project.JoinError as exc:
        conn.close()
        return _err(exc.code, exc.message)
    with store.tx(conn):
        store.set_setting(conn, "project_code", code)
        store.set_setting(conn, "name", args.name or os.path.basename(root))
        if args.endpoint:
            store.set_setting(conn, "opencode_endpoint", args.endpoint)
    store.journal(conn, "project.init", code, detail={"root": root})
    conn.close()
    return _out({"ok": True, "project": root, "project_code": code,
                 "db": path})


# ---------------------------------------------------------------- requirement

def cmd_requirement_confirm(args: argparse.Namespace) -> int:
    """確認需求。給 `--id` 就確認既有的；給 `--text` 就**建立並確認**。

    `--supersedes R-001`（可重複）：**這條需求取代那些舊需求**——
    需求變了要新增一條（新舊都留著），不是改舊的。
    引擎據此在結案追溯時不再要求舊需求有結案工單。

    `--premortem "死因=對策"`（可重複，**要 3 筆**）：事前驗尸。
    需求沒被倒推過最致命的死因 → **不准確認**（2026-12-12 DEC-031）。

    `--interview-file <path>`：**GRILL ME 訪談紀錄**（JSON 檔，2026-12-29 DEC-062）。
    需求**沒有訪談紀錄 → 不准確認**（訪談是使用者指示的核心，沒有它
    就沒有訪談的痕跡）。人自己寫訪談紀錄也算數（CLI 是人的通道），
    會存進 `requirements.interview` ＋ journal。
    檔案裡的 **`covers`**（＝這一場訪談決定了哪幾條需求，**可以涵蓋多條**）
    → 訪談紀錄會寫進**被涵蓋的每一條需求** → 那幾條之後不用再給
    `--interview-file` 就准被確認（既有已確認的需求不追溯）。
    """
    conn = _conn(args)
    try:
        with store.tx(conn):
            if args.id:
                row = conn.execute("SELECT * FROM requirements WHERE id = ?",
                                   (args.id,)).fetchone()
                if row is None:
                    return _err("requirement.missing", "找不到需求 %s" % args.id)
                # **已確認的需求不受新 gate 影響**——升版不能擋掉既有流程
                # （舊需求在事前驗尸這條規則之前就確認了）。
                if row["confirmed_at"]:
                    return _out({"ok": True, "requirement": dict(row),
                                 # **訪談摘要**：人一眼看得出問了什麼、答了什麼
                                 # （2026-12-29 補充指示：訪談紀錄要人看得到）。
                                 "interview_summary": workflow.interview_summary(
                                     _interview_of(row))})
                if row["draft_version"] is not None and getattr(args, "version", None) != row["draft_version"]:
                    return _err("requirement.stale", "請核對草稿版本後再確認")
                # **訪談紀錄是硬門檻**（2026-12-29 DEC-062）：
                # 沒訪談過的需求不准被確認（既有已確認的需求**不追溯**）。
                try:
                    interview = _load_interview_file(
                        getattr(args, "interview_file", ""))
                except ValueError as exc:
                    return _err(workflow.GAP_GRILL_SHAPE_INVALID, str(exc))
                if interview is None and not (row["interview"] or "").strip():
                    return _err(workflow.GAP_GRILL_INTERVIEW_MISSING,
                                "需求 %s 還沒有 GRILL ME 訪談紀錄——"
                                "先讓 PLANNER 交訪談紀錄"
                                "（fbflow_grill_notes_complete），"
                                "或自己寫一份用 --interview-file 給。" % args.id)
                if interview is not None:
                    problem = _interview_problem(interview)
                    if problem:
                        return _err(problem[0], problem[1])
                    unknown = _unknown_covers(conn, interview)
                    if unknown:
                        return _err(workflow.GAP_GRILL_COVER_UNKNOWN,
                                    "`covers` 裡有不存在的需求：%s"
                                    "——只列真的存在的需求 id。" % "、".join(unknown))
                    conn.execute("UPDATE requirements SET interview = ? WHERE id = ?",
                                 (json.dumps(interview, ensure_ascii=False), args.id))
                    # **一場訪談可以涵蓋多條需求**（2026-12-29 決策 2）→
                    # 被 covers 的那些需求之後不用再給 `--interview-file`。
                    _apply_interview_to_covers(conn, interview)
                # **事前驗尸是硬門檻**（DEC-031）：正本裡沒有完整的
                # 3 個死因＋對策 → 這條需求還沒被倒推過，不該被確認。
                problem = workflow.premortem_stored_problem(row["premortem"])
                if problem:
                    return _err("requirement.premortem_missing", problem)
                conn.execute("UPDATE requirements SET confirmed_at = ? WHERE id = ?",
                             (store.now(), args.id))
                requirement_id = args.id
            else:
                if not args.text or not args.criterion:
                    return _err("CONTENT-MISSING",
                                "要嘛給 --id，否則 --text 與 --criterion 都要給")
                # **建立並確認：一樣要先有訪談紀錄**（2026-12-29 DEC-062）。
                try:
                    interview = _load_interview_file(
                        getattr(args, "interview_file", ""))
                except ValueError as exc:
                    return _err(workflow.GAP_GRILL_SHAPE_INVALID, str(exc))
                if interview is None:
                    return _err(workflow.GAP_GRILL_INTERVIEW_MISSING,
                                "建立並確認也要有訪談紀錄——"
                                "用 --interview-file <JSON 檔> 給一份。")
                problem = _interview_problem(interview)
                if problem:
                    return _err(problem[0], problem[1])
                unknown = _unknown_covers(conn, interview,
                                         allow=[_peek_next_requirement_id(conn)])
                if unknown:
                    return _err(workflow.GAP_GRILL_COVER_UNKNOWN,
                                "`covers` 裡有不存在的需求：%s"
                                "——只列真的存在的需求 id。" % "、".join(unknown))
                # 建立並確認：一樣要先過事前驗尸（沒倒推 → 不建立）。
                problem = workflow.premortem_problem(args.premortem)
                if problem:
                    return _err("requirement.premortem_missing", problem)
                premortem = workflow.normalize_premortem(args.premortem)
                requirement_id = store.next_id(conn, "requirements", "R", 3)
                conn.execute(
                    "INSERT INTO requirements(id, text, success_criterion, confirmed_at,"
                    " premortem, interview, created_at) VALUES(?,?,?,?,?,?,?)",
                    (requirement_id, args.text, args.criterion, store.now(),
                     json.dumps(premortem, ensure_ascii=False),
                     json.dumps(interview, ensure_ascii=False), store.now()))
                store.journal(conn, "grill.notes", requirement_id, actor="human",
                              detail={"interview": interview,
                                      "requirement_id": requirement_id,
                                      "covers": workflow.interview_covers(interview)})
                # **一場訪談可以涵蓋多條需求**（2026-12-29 決策 2）→
                # 被 covers 的那些需求之後不用再給 `--interview-file`。
                _apply_interview_to_covers(conn, interview)
            # **需求層的取代關係**：這條需求取代哪些舊需求（人類宣告）。
            for old_id in (getattr(args, "supersedes", None) or []):
                old_id = str(old_id).strip()
                if not old_id or old_id == requirement_id:
                    continue
                row = conn.execute(
                    "SELECT * FROM requirements WHERE id = ?", (old_id,)).fetchone()
                if row is None:
                    return _err("requirement.missing",
                                "找不到要取代的需求 %s" % old_id)
                conn.execute(
                    "UPDATE requirements SET superseded_by = ? WHERE id = ?",
                    (requirement_id, old_id))
                store.journal(conn, "requirement.supersede", old_id,
                              actor=args.confirmed_by or "human",
                              detail={"superseded_by": requirement_id})
            store.journal(conn, "requirement.confirm", requirement_id,
                          actor=args.confirmed_by or "human")
            # **專案曾經結案 → 記一笔「又有新工作了」**（2026-11-28）。
            #
            # ⚠️ **這裡不發新的專案代碼**：使用者裁決——「專案已結案，
            # 不管是不是復盤完了，**只要開新工單**，就視為新專案」。
            # 觸發點是**開新工單**，不是確認需求（確認需求只是新工作的起頭）。
            # 所以這裡只記錄，**新代碼由 `create_work` 發**——
            # 這樣工單才會記在**新**代碼底下（那一輪才對得上）。
            reopened = False
            if project.is_closed(conn):
                store.journal(conn, "project.work_pending", project.current_code(conn),
                              actor=args.confirmed_by or "human",
                              detail={"reason": "確認了新需求 %s" % requirement_id,
                                      "note": "下一張工單開出來時會發新的專案代碼"})
                reopened = True
            # 人類同意 = GRILL 段的完成訊號 → 收掉還開著的 grill task，
            # 下一輪 tick 才會開始生成工單（四段中的第 4 段）。
            grill_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM tasks WHERE stage = ? AND status = 'open'",
                (workflow.STAGE_GRILL,)).fetchall()]
            for task_id in grill_ids:
                conn.execute(
                    "UPDATE tasks SET status = 'done', updated_at = ? WHERE id = ?",
                    (store.now(), task_id))
                store.journal(conn, "grill.close", task_id,
                              actor=args.confirmed_by or "human",
                              detail={"reason": "requirement.confirmed",
                                     "requirement_id": requirement_id})
        row = conn.execute("SELECT * FROM requirements WHERE id = ?",
                           (requirement_id,)).fetchone()
        interview = _interview_of(row)
        return _out({"ok": True, "requirement": dict(row),
                     # **訪談摘要**（2026-12-29 補充指示）：
                     # 人一眼看得出問了幾題、每題問了什麼、答了什麼。
                     # 全文用 `fbf.py requirement interview --id <id>` 看。
                     "interview_summary": workflow.interview_summary(interview),
                     # **不誠實訊號**（只留痕、不阻擋）：哪一題的回答只是
                     # 把建議照抄一遍 → **讓人自己判斷**。
                     "answer_echoes_recommendation":
                         workflow.interview_answer_echoes(interview),
                     "grill_tasks_closed": grill_ids,
                     # 舊欄位保留；現在代表「已結案的專案又有新工作了」。
                     "project_reopened": reopened,
                     # **新語意**：下一張工單開出來時會發**新的專案代碼**
                     # （使用者裁決 2026-11-28：專案已結案就開新工單＝新專案）。
                     "new_project_on_next_work": reopened,
                     "project_code": project.current_code(conn)})
    finally:
        conn.close()


def cmd_requirement_interview(args: argparse.Namespace) -> int:
    """**印出這條需求的訪談紀錄全文**（2026-12-29 補充指示）。

    **為什麼要有這條指令**：訪談紀錄是**人要判斷的東西** →
    人得**看得到**、看得懂、**逐字可核對**。
    `requirement confirm` 給的是摘要（每題前 80 字）→ 逐字核對要看全文。

    **純唯讀**：只查 `requirements` 表，**不改任何東西**。
    """
    conn = _conn(args)
    try:
        row = conn.execute("SELECT * FROM requirements WHERE id = ?",
                           (args.id,)).fetchone()
        if row is None:
            return _err("requirement.missing", "找不到需求 %s" % args.id)
        interview = _interview_of(row)
        return _out({"ok": True,
                     "requirement_id": args.id,
                     "confirmed": bool(row["confirmed_at"]),
                     # **全文**（JSON pretty-print）＋摘要。
                     "interview": interview,
                     "interview_summary": workflow.interview_summary(interview),
                     # **不誠實訊號**（2026-12-29 補充指示 C）：
                     # 哪些題目的回答只是把建議照抄一遍 → **留給人判斷**。
                     "answer_echoes_recommendation":
                         workflow.interview_answer_echoes(interview)})
    finally:
        conn.close()


def cmd_project_codes(args: argparse.Namespace) -> int:
    """**這個專案開過幾輪**——每一輪一個專案代碼（2026-11-28）。

    **唯讀**：只查 `project_codes` 表。

    專案代碼是生命週期的錨點：走建立流程發第一個；
    專案已結案又開了新工單 → 發下一個。
    這一列就是「這個專案的生命史」。
    """
    conn = _conn(args)
    try:
        rows = conn.execute(
            "SELECT code, seq, state, reason, created_at, closed_at"
            " FROM project_codes ORDER BY seq").fetchall()
        works = conn.execute(
            "SELECT project_code, COUNT(*) AS n FROM works"
            " WHERE project_code IS NOT NULL AND project_code <> ''"
            " GROUP BY project_code").fetchall()
        return _out({"ok": True,
                     "current_code": project.current_code(conn),
                     "codes": [dict(r) for r in rows],
                     "works_per_code": [dict(r) for r in works]})
    finally:
        conn.close()


def cmd_project_reopen(args: argparse.Namespace) -> int:
    """**專案已結案、又有了新工作 → 開一個新專案（發新的專案代碼）。**

    **2026-11-28 使用者裁決**：
    - 走**專案建立流程** → 一個新專案代碼。
    - **專案已結案**（不管復盤做完沒）→ **只要開新工單，就視為新專案** → 新代碼。

    這個指令是**手動**的那一個：人說「這個專案要重來」→ 立刻發新代碼。
    （自動的那一個在 `create_work`：專案已結案時開新工單 → 發新代碼。）

    **不動的**：已結案的工單、上一輪的結案理由（那是歷史）。
    """
    conn = _conn(args)
    try:
        result = engine.start_new_project(
            conn, actor=getattr(args, "actor", None) or "human",
            reason=getattr(args, "reason", None) or "手動開新專案")
        review = conn.execute(
            "SELECT state, version FROM project_reviews WHERE id = ?",
            (project.review_id(conn),)).fetchone()
        result["project_review"] = dict(review) if review else None
        return _out(result)
    finally:
        conn.close()


# ---------------------------------------------------------------- engine

def cmd_engine_status(args: argparse.Namespace) -> int:
    """協調器現況：待處理提交、待人處理項、目前里程碑。"""
    conn = _conn(args)
    try:
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM submissions WHERE status IN (?,?)",
            (engine.SUB_PENDING, engine.SUB_UNVERIFIED)).fetchone()["n"]
        outbox = conn.execute(
            "SELECT status, COUNT(*) AS n FROM outbox GROUP BY status").fetchall()
        milestones = conn.execute(
            "SELECT * FROM milestones ORDER BY seq").fetchall()
        works = conn.execute(
            "SELECT state, COUNT(*) AS n FROM works GROUP BY state").fetchall()
        lease = store.read_lease(conn)
        awaiting = conn.execute(
            "SELECT id, title, state, awaiting_reason FROM works"
            " WHERE awaiting_human = 1 ORDER BY id").fetchall()
        # **被取代的工單也要列出來**——它們停在原狀態，不看這裡會以為還在跑。
        superseded = conn.execute(
            "SELECT id, title, state, superseded_by, supersede_reason FROM works"
            " WHERE COALESCE(superseded_by, '') <> '' ORDER BY id").fetchall()
        endpoint = store.get_setting(conn, "opencode_endpoint", "")
        # **看得出來卡在哪**：派不出去時，outbox 的 `last_error` 會寫清楚原因
        # （平台回的那句話，例如「Could not reach server」）✓
        warnings = []
        if not endpoint:
            # **引擎不會自己開 OpenCode server**（上游 CLI 沒帶 `--server` 會自動開），
            # 所以端點一律由 `ocserver` 唯讀探索既有 server；探索不到就是真的沒有。
            found_url, _ = ocserver.discover("")
            if found_url:
                warnings.append("OpenCode endpoint：沿用既有 server %s"
                                "（唯讀探索；引擎不會自己開一個）。" % found_url)
            else:
                warnings.append(
                    "**找不到可連線的 OpenCode server，而且引擎不會自己開一個** → "
                    "先讓 OpenCode 跑起來，或用 --endpoint／FBF_OPENCODE_SERVER 指定位址。"
                    "（沒有 server 時：presence 當查不到、回執當未核對、派工會明確失敗。）")
        deferred = conn.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE status IN ('queued','unknown')"
        ).fetchone()["n"]
        if deferred:
            warnings.append("%d 筆派工還在 outbox 等著（看 last_error 才知道卡在哪）。" % deferred)
        # 席位也放進來：**流程卡住不動時，通常是席位被一個沒活動的 session 占著**，
        # 不把席位列出來就看不出來卡在哪。
        coordinator = engine.Coordinator(_project_root(args))
        try:
            seats = coordinator.seat_status()
            # **巡檢**：哪張單有問題（停滯、派不到、等人太久…）。
            health = coordinator.health_check()
            # **卡在訪談的需求**（2026-12-29 使用者指示）：
            # 被派了太多次訪談棒、一直沒被 `covers` 涵蓋 → 引擎停止重派 →
            # **人要看得到**，也**人有余地**（`requirement confirm --interview-file`）。
            interview_stalled = coordinator.interview_stalled_requirements()
            warnings.extend("需求 %s 卡在訪談：被派了 %d 次訪談棒都沒被涵蓋 → "
                    "引擎不再重派；用 `fbf.py requirement confirm --id %s "
                    "--interview-file <檔>` 手動補訪談紀錄。"
                    % (item["requirement_id"], item["dispatches"],
                       item["requirement_id"]) for item in interview_stalled)
            # **卡在設計決策回報的需求**（規劃 §2.4b）：這一關硬擋拆單 →
            # 達上限就放行，但**人要看得到**（人有余地手動補回報）。
            design_notes_stalled = coordinator.design_notes_stalled_requirements()
            warnings.extend("需求 %s 卡在設計決策回報：被派了 %d 次都沒回報 → "
                    "引擎不再重派、拆單改帶警告放行；用 `fbf.py design-notes "
                    "complete --id %s --file <檔>` 手動補回報。"
                    % (item["requirement_id"], item["dispatches"],
                       item["requirement_id"]) for item in design_notes_stalled)
            # **引擎版本落後的席位**（2026-11-26）：
            # session 的 MCP server 是它啟動時那一版 → 引擎升級後它還是舊版
            # → 新增的工具它看不到、用不了。
            # **重連只能由人做**（bracketed paste 擋掉斜線指令）→
            # 所以引擎的责任是**把這件事講清楚**。
            engine_status = {
                "current_version": engine.ENGINE_VERSION,
                "sessions": [],
            }
            for seat in seats:
                session_id = seat.get("session_id") or ""
                if not session_id:
                    continue
                status = coordinator.session_engine_status(session_id)
                engine_status["sessions"].append({
                    "role": seat.get("role"),
                    "short_name": seat.get("short_name"),
                    "session_id": session_id,
                    "engine_version": status.get("engine_version"),
                    "stale": bool(status.get("stale")),
                    "hint": status.get("hint") or "",
                })
        finally:
            coordinator.close()
        return _out({
            "ok": True,
            "project_code": store.get_setting(conn, "project_code", ""),
            "opencode_endpoint": endpoint,
            "warnings": warnings,
            "pending_submissions": pending,
            "outbox": {r["status"]: r["n"] for r in outbox},
            "works_by_state": {r["state"]: r["n"] for r in works},
            "superseded_works": [dict(r) for r in superseded],
            # **上下文收合紀錄**：哪個 session 什麼時候 compact 過、
            # 引擎又叫它收合過幾次（source：detected／requested）。
            "compacts": compact.ledger_snapshot(conn),
            # **目前用哪一種收合方式**（compact＝壓縮成摘要；reset 已拿掉）。
            "compact_mode": compact.mode_of(conn),
            "milestones": [dict(m) for m in milestones],
            "awaiting": [dict(a) for a in awaiting],
            # **卡在訪談的需求**（2026-12-29 使用者指示）→ 人看得到。
            "interview_stalled": interview_stalled,
            # **卡在設計決策回報的需求**（規劃 §2.4b）→ 人看得到。
            "design_notes_stalled": design_notes_stalled,
            # **待人事項**（2025-12-31 完整規劃 5.3a）：三類逐筆列。
            "pending_human": workflow.pending_human_items(conn),
            # **地圖現況**（2026-12-31 完整規劃 3.4b）：每張**未清空**地圖
            # 列目的地、狀態、前線票數、迷霧數、已解決票數。
            # **全清空時給空清單，不省略欄位**（要能一眼看出「真的沒有」）。
            "maps": engine.maps_status(conn),
            "seats": seats,
            "stale_seats": [s for s in seats if s.get("stale")],
            # **引擎版本**（2026-11-26）：哪些 session 還是舊版 → 需要人重連。
            "engine": engine_status,
            "lease": lease,
            "health": health,
        })
    finally:
        conn.close()


def cmd_engine_tick(args: argparse.Namespace) -> int:
    """跑一趟 tick（診斷用）。常駐排程由 MCP 進程持有。"""
    try:
        coordinator = engine.Coordinator(_project_root(args))
    except sqlite3.DatabaseError as exc:
        return _db_error(exc)
    try:
        report = coordinator.tick()
        return _out({"ok": True, "report": report})
    except sqlite3.DatabaseError as exc:
        return _db_error(exc)
    finally:
        coordinator.close()


def _db_error(exc: sqlite3.DatabaseError) -> int:
    """資料庫錯誤：損毀與暫時性錯誤要分開講。"""
    if store.is_corrupted(exc):
        return _err("project.corrupted",
                    "專案正本損毀或無法讀取（%s）：請先從備份還原 %s，不要繼續寫入。"
                    % (exc, store.DB_FILENAME))
    return _err("database.error", "資料庫錯誤（暫時性）：%s" % exc)


# ---------------------------------------------------------------- awaiting

def cmd_awaiting_list(args: argparse.Namespace) -> int:
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(_project_root(args))
        try:
            return _out({"ok": True, "awaiting": coordinator.awaiting_list()})
        finally:
            coordinator.close()
    finally:
        conn.close()


def cmd_awaiting_resolve(args: argparse.Namespace) -> int:
    """人類裁決：grant_more（再給一次機會）／revise（修訂工單）／abort（中止）。

    **卡住工單的兩個動作**（10.8d）：`replace_executor`（換執行者）／
    `continue`（繼續）——只對被標卡住（`stuck_flag=1`）的工單有效。
    """
    coordinator = engine.Coordinator(_project_root(args))
    try:
        result = coordinator.awaiting_resolve(args.id, args.action, args.reason or "")
        return _out(result) if result.get("ok") else _err(
            result.get("code", "UNKNOWN"), result.get("message", ""),
            **result.get("details", {}))
    finally:
        coordinator.close()


# ---------------------------------------------------------------- threshold

def cmd_threshold_approve(args: argparse.Namespace) -> int:
    """**人核准**某一張單的驗收方式修訂（門檻放寬／required 改 false）。

    **這是「門檻不得降低」唯一的出路**（2026-11-30，補引擎缺口②）：
    有些門檻**結構性不可達**（例：macOS TCC 擋掉 launchd 讀 ~/Documents，
    「launchd 常駐」在這台機器永遠過不了）→ 沒有這條路，單子就僵住。

    **只有人走這條路**：agent 不能自己核准自己要的放寬。
    **一次核准只對一次修訂有效**（用掉就要再核准）。
    """
    coordinator = engine.Coordinator(_project_root(args))
    try:
        result = coordinator.approve_threshold_revision(
            args.work, args.check or [], args.reason or "",
            actor=args.approved_by or "human")
        return _out(result) if result.get("ok") else _err(
            result.get("code", "UNKNOWN"), result.get("message", ""))
    finally:
        coordinator.close()


# ---------------------------------------------------------------- verification

def cmd_verification_approve_property(args: argparse.Namespace) -> int:
    """**人核准**某一條驗證檢查的性質文字變更（10.5d）。

    **只有人走這條路**：代理不能自己核准自己要的放寬。
    **一次核准只對一次修訂有效**（用掉就要再核准；改一個字就要重新批准）。

    批准寫進 settings，鍵是「`verification_property_approval:<編號>:<新性質文字的
    SHA-256>`」——**引擎簽的是雜湊，不是那句話**，所以批准對不上就是沒批准。
    """
    conn = _conn(args)
    try:
        try:
            check_id = int(args.id)
        except (TypeError, ValueError):
            return _err("verification.bad-id", "--id 必須是整數。")
        row = conn.execute("SELECT * FROM verification_checks WHERE id = ?",
                           (check_id,)).fetchone()
        if row is None:
            return _err("verification.not-found",
                        "沒有這一條驗證檢查：%s" % check_id)
        text = str(args.property_text or "").strip()
        if not text:
            # **代理提過的那一句**（修訂被退時引擎會記下來）。
            text = store.get_setting(conn,
                                     workflow.verification_proposal_key(check_id))
        if not text:
            return _err("verification.no-proposal",
                        "還不知道要批准哪一句性質文字：\n"
                        "請讓代理先提一次修訂（`fbflow_verification_revise`），"
                        "或直接用 `--property-text \"<新性質文字>\"` 指定。")
        key = workflow.verification_approval_key(check_id, text)
        store.set_setting(conn, key, args.reason or "")
        store.journal(conn, "verification.property_approved", str(check_id),
                      actor=args.approved_by or "human",
                      detail={"check_id": check_id, "reason": args.reason or "",
                              "property_text": text})
        return _out({"ok": True, "check_id": check_id, "approved": text,
                     "note": "批准只對這一次、這個文字有效（用掉就會刪掉）；"
                             "改完性質還要重跑加重新示範才能再被引用。"})
    finally:
        conn.close()


# ---------------------------------------------------------------- manual（待人測）

def cmd_manual_list(args: argparse.Namespace) -> int:
    """**待人測清單**：需要真實資源、功能完成後由人測的驗收條款。

    這些條款在開發流程中**不判定**（不要求結果、不計入總判）——
    所以不會把工作流卡住，但它們也不會消失：人測完用
    `fbflow manual resolve` 記結果，才算真的過。
    """
    conn = _conn(args)
    try:
        items = workflow.project_manual_tests(conn)
        return _out({"ok": True, "count": len(items), "manual_tests": items})
    finally:
        conn.close()


def cmd_manual_resolve(args: argparse.Namespace) -> int:
    """**人**把一條待人測條款的結果記進正本（passed／failed）。

    - `passed` → 這條回到正常判定（算通過）。
    - `failed` → 總判變 fail → 里程碑追溯會攔下來 → 要開新單處理。

    **只有人走這條路**：agent 不能自己把待人測條款標成通過（那是假綠燈）。
    """
    conn = _conn(args)
    try:
        result = workflow.resolve_manual_check(
            conn, args.work, args.check, args.status, args.note or "",
            actor=args.by or "human")
        if not result.get("ok"):
            return _err("manual.resolve_failed", str(result.get("error") or ""),
                        work=args.work, check=args.check)
        return _out(result)
    finally:
        conn.close()


# ---------------------------------------------------------------- dashboard

def cmd_office(args: argparse.Namespace) -> int:
    """**FBF 辦公室**：點陣小人視覺 × live 工作流狀態（唯讀）。

    每一張桌是一個席位，小人在敲鍵盤＝那個席位手上有一棒；
    左牆是整體進度與里程碑，右牆是待人類裁決（可點擊看細節與裁決命令）。
    **裁決不在網頁上做**——引擎的裁決入口只在人類控制面（CLI）。

    預設只綁 `127.0.0.1`（這一頁含工單內容與席位資訊）。
    """
    root = _project_root(args)
    server = office.OfficeServer(root, host=args.host, port=args.port)
    try:
        server.start()
    except (ValueError, OSError) as exc:
        return _err("office.failed", str(exc))
    print("FBF 辦公室：%s" % server.url)  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）
    print("（唯讀；Ctrl-C 停止）")  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.stop()
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    """**後台網頁（唯讀儀表板）**：即時看每張工單現在是誰在寫、欄位改成什麼。

    **唯讀**：不寫正本、不拿租約、不打擾任何 session——只是把正本畫出來。

    預設只綁 `127.0.0.1`（這一頁含工單內容與席位資訊）。
    要讓區網看得到必須明確指定 `--host 0.0.0.0`。
    """
    root = _project_root(args)
    server = dashboard.DashboardServer(root, host=args.host, port=args.port)
    try:
        server.start()
    except (ValueError, OSError) as exc:
        return _err("dashboard.failed", str(exc))
    print("FBF ENGINE 儀表板：%s" % server.url)  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）
    print("（唯讀；Ctrl-C 停止）")  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.stop()
        print("已停止。")  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）
    return 0


# ---------------------------------------------------------------- project

def cmd_project_close(args: argparse.Namespace) -> int:
    """專案結案。**必須通過雙向追溯檢查**，並記錄確認者與時間。"""
    coordinator = engine.Coordinator(_project_root(args))
    try:
        result = coordinator.project_close(args.confirmed_by or "human")
        return _out(result) if result.get("ok") else _err(
            result.get("code", "UNKNOWN"), result.get("message", ""),
            **result.get("details", {}))
    finally:
        coordinator.close()


# ---------------------------------------------------------------- review

def cmd_review_summary(args: argparse.Namespace) -> int:
    conn = _conn(args)
    try:
        with store.tx(conn):
            review_id = args.id or project.review_id(conn)
            row = conn.execute("SELECT * FROM project_reviews WHERE id=?", (review_id,)).fetchone()
            if row is None or row["state"] != workflow.PR_CLOSED:
                return _err("review.not_closed", "找不到已結案的專案檢視")
            if args.feedback is not None:
                if not args.feedback.strip() or row["human_feedback"] is not None:
                    return _err("review.feedback_invalid", "請提供非空回饋，每輪可補一次")
                conn.execute("UPDATE project_reviews SET human_feedback=? WHERE id=?",
                             (args.feedback.strip(), review_id))
                row = conn.execute("SELECT * FROM project_reviews WHERE id=?", (review_id,)).fetchone()
            return _out({"ok": True, "review": dict(row)})
    finally:
        conn.close()


def cmd_review_improvements(args: argparse.Namespace) -> int:
    """引擎改善建議（**結案復盤的產出**）。

    **唯讀**：只讀 `engine_improvements` 表，不寫正本。

    **每筆帶 `review_id`＝那一輪的專案代碼**（2026-11-28）→
    看得出「這是哪一輪提出的」，也看得出有沒有重複提同一件事。
    """
    conn = _conn(args)
    try:
        rows = conn.execute(
            "SELECT id, review_id, target, suggestion, reason, status, created_at"
            " FROM engine_improvements ORDER BY id DESC").fetchall()
        review = conn.execute(
            "SELECT * FROM project_reviews WHERE id = ?",
            (project.review_id(conn),)).fetchone()
        codes = conn.execute(
            "SELECT code, seq, state, reason, created_at, closed_at"
            " FROM project_codes ORDER BY seq").fetchall()
        return _out({"ok": True,
                     "project_code": project.current_code(conn),
                     "improvements": [dict(r) for r in rows],
                     "project_review": dict(review) if review else None,
                     "project_codes": [dict(r) for r in codes]})
    finally:
        conn.close()


def cmd_review_improvement_status(args: argparse.Namespace) -> int:
    """把某一筆引擎改善建議標成已處理／不採用。

    **為什麼要能寫**：復盤產出的建議沒人標記狀態 → 下次復盤不知道
    上一輪的建議到底修了沒（DB 裡四筆都長一樣，看不出進度）。
    """
    conn = _conn(args)
    try:
        row = conn.execute(
            "SELECT id, target, suggestion FROM engine_improvements WHERE id = ?",
            (int(args.improvement_id),)).fetchone()
        if row is None:
            return _err("improvement.missing",
                        "找不到 id=%s 的引擎改善建議" % args.improvement_id)
        with store.tx(conn):
            conn.execute(
                "UPDATE engine_improvements SET status = ? WHERE id = ?",
                (args.status, int(args.improvement_id)))
        return _out({"ok": True, "id": int(args.improvement_id),
                     "status": args.status,
                     "target": row["target"], "suggestion": row["suggestion"]})
    finally:
        conn.close()


#: **三張建議表的狀態詞彙**（2026-12-31 完整規劃 7.4a）。
#:
#: `engine_improvements` 原本就有 `open`／`done`／`rejected`；
#: `skill_improvements` 與 `new_skill_requests` 原本**只有欄位、沒有推進入口**
#:（兩張死巷表）→ 補上狀態指令與修訂指令。
IMPROVEMENT_STATUSES: Dict[str, Tuple[str, ...]] = {
    "engine_improvements": ("open", "done", "rejected"),
    "skill_improvements": ("open", "done", "rejected"),
    "new_skill_requests": ("open", "built", "rejected"),
}

#: 三張表各自「修訂」時要動的主體欄位（不同表的形狀不同）。
IMPROVEMENT_SUBJECT: Dict[str, Tuple[str, ...]] = {
    "engine_improvements": ("target", "suggestion", "reason"),
    "skill_improvements": ("skill", "target", "suggestion", "reason"),
    "new_skill_requests": ("name", "purpose", "source"),
}


def cmd_review_suggestion_status(args: argparse.Namespace) -> int:
    """**標記某一筆建議的處理狀態**（2026-12-31 完整規劃 7.4a）。

    兩張死巷表（`skill_improvements`／`new_skill_requests`）原本**沒有推進入口**——
    產出進了表就卡在那裡，沒人知道修了沒。這裡補上。

    **狀態詞彙寫死**（只接受合法值，其他值報錯，不靜默接受）。
    """
    table = args.table
    allowed = IMPROVEMENT_STATUSES.get(table)
    if allowed is None:
        return _err("usage", "不认识的建議表：%s" % table)
    if args.status not in allowed:
        return _err("usage", "%s 的狀態只能是 %s（收到 %r）"
                          % (table, "／".join(allowed), args.status))
    conn = _conn(args)
    try:
        # **三張表的欄位形狀不同**（`new_skill_requests` 沒有 `target`）
        # → 只查 id 與實際存在的欄位。
        row = conn.execute(
            "SELECT id FROM %s WHERE id = ?" % table,  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            (int(args.improvement_id),)).fetchone()
        if row is None:
            return _err("improvement.missing",
                        "找不到 id=%s 的%s" % (args.improvement_id, table))
        with store.tx(conn):
            conn.execute(
                "UPDATE %s SET status = ? WHERE id = ?" % table,  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
                (args.status, int(args.improvement_id)))
        return _out({"ok": True, "table": table,
                     "id": int(args.improvement_id), "status": args.status})
    finally:
        conn.close()


def cmd_review_suggestion_revise(args: argparse.Namespace) -> int:
    """**修訂某一筆建議的內容**（2026-12-31 完整規劃 7.4a）。

    形狀比照引擎改善的修訂指令：**主體欄位必填**，其他欄位不給就保持原值。
    """
    table = args.table
    subjects = IMPROVEMENT_SUBJECT.get(table)
    if subjects is None:
        return _err("usage", "不认识的建議表：%s" % table)
    conn = _conn(args)
    try:
        columns = ["id"] + list(subjects) + ["status"]
        row = conn.execute(
            "SELECT %s FROM %s WHERE id = ?" % (", ".join(columns), table),  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            (int(args.improvement_id),)).fetchone()
        if row is None:
            return _err("improvement.missing",
                        "找不到 id=%s 的%s" % (args.improvement_id, table))
        # **主體欄位必填**：那是這筆建議的主體，不給就不准改。
        subjects[-2] if len(subjects) >= 2 else subjects[0]
        if not (args.suggestion or "").strip():
            return _err("usage", "修訂建議必須給 --suggestion"
                              "（這是這筆建議的主體，不給就不准改）")
        values = []
        for field in subjects:
            given = getattr(args, field, None)
            if field == "suggestion":
                values.append(given.strip())
            elif given is not None:
                values.append(given)
            else:
                values.append(row[field])
        status = args.status if args.status is not None else row["status"]
        allowed = IMPROVEMENT_STATUSES[table]
        if status not in allowed:
            return _err("usage", "%s 的狀態只能是 %s（收到 %r）"
                              % (table, "／".join(allowed), status))
        before = {field: row[field] for field in subjects}
        assignments = ", ".join("%s = ?" % field for field in subjects)
        with store.tx(conn):
            conn.execute(
                "UPDATE %s SET %s, status = ? WHERE id = ?" % (table, assignments),  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
                tuple(values) + (status, int(args.improvement_id)))
        after = {field: values[index] for index, field in enumerate(subjects)}
        return _out({"ok": True, "table": table, "id": int(args.improvement_id),
                     "before": before, "after": after, "status": status})
    finally:
        conn.close()


def cmd_review_improvement_revise(args: argparse.Namespace) -> int:
    """**修訂某一筆引擎改善建議的內容**（2026-12-07）。

    **為什麼要有這個**：改善建議一進表就**不能改**——只有標狀態的指令。
    查證後發現某筆建議的「依據」與正本不符時，唯一能做的只有
    (a) 手寫 SQL 改正本（**禁止**），或 (b) 整筆作廢、另開一筆。
    兩條路都會讓「改善意見」這張表裡留下錯誤的紀錄。

    → 這裡給一個**正當的修訂入口**：改完還是同一筆 id、同一筆 review，
    稽核上留得下「這筆被修訂過」。

    **`--suggestion` 必填**（內容是這筆建議的主體，不給就不准改）。
    其他欄位不給就**保持原值**；`--status` 不給就維持原狀態。
    """
    conn = _conn(args)
    try:
        row = conn.execute(
            "SELECT id, review_id, target, suggestion, reason, status"
            " FROM engine_improvements WHERE id = ?",
            (int(args.improvement_id),)).fetchone()
        if row is None:
            return _err("improvement.missing",
                        "找不到 id=%s 的引擎改善建議" % args.improvement_id)
        suggestion = (args.suggestion or "").strip()
        if not suggestion:
            return _err("usage", "修訂改善建議必須給 --suggestion"
                              "（這是這筆建議的主體，不給就不准改）")
        target = args.target if args.target is not None else row["target"]
        reason = args.reason if args.reason is not None else row["reason"]
        status = args.status if args.status is not None else row["status"]
        before = {"target": row["target"], "suggestion": row["suggestion"],
                  "reason": row["reason"], "status": row["status"]}
        with store.tx(conn):
            conn.execute(
                "UPDATE engine_improvements SET target = ?, suggestion = ?,"
                " reason = ?, status = ? WHERE id = ?",
                (target, suggestion, reason, status, int(args.improvement_id)))
        return _out({"ok": True, "id": int(args.improvement_id),
                     "review_id": row["review_id"],
                     "before": before,
                     "after": {"target": target, "suggestion": suggestion,
                               "reason": reason, "status": status}})
    finally:
        conn.close()


def cmd_design_notes_complete(args: argparse.Namespace) -> int:
    """**人手动補設計決策回報**（規劃 §2.4b 的人類出口）。

    **為什麼要有這條**：設計決策回報棒派滿 3 次都沒回報 → 引擎停止重派
    → 那一關又**硬擋拆單** → 專案就停在那裡，而且沒有任何訊號浮到人面前。
    人可以自己寫那份清單，用這條指令補上 → 那條需求不再卡住。

    `--id` 可重複（一次補多條需求）；`--file` 是清單原文的檔案。
    """
    conn = _conn(args)
    try:
        notes = ""
        if getattr(args, "file", ""):
            try:
                with open(args.file, encoding="utf-8") as fh:
                    notes = fh.read()
            except OSError:
                return _err("design_notes.file_missing", "找不到檔案 %s" % args.file)
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.record_design_notes(args.id or [], notes)
        finally:
            coordinator.close()
    except ValueError as exc:
        return _err("design_notes.invalid", str(exc))
    finally:
        conn.close()
    return _out(result)


def cmd_cleanup_skip(args: argparse.Namespace) -> int:
    """**宣告跳過本輪結案總清**（2026-12-31 完整規劃 7.5c 的人類出口）。

    **為什麼要有這條**：總清棒要等 WORKER 席位空著才能派——
    席位一直被占著，復盤棒就**永遠派不出去**（新棒次變成新停滯點）。
    人可以宣告跳過（理由記日誌），復盤棒照派。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.skip_error_cleanup(args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""))
    return _out(result)


def cmd_feature_map_skip(args: argparse.Namespace) -> int:
    """**宣告跳過本輪功能地圖維護**（2026-12-31 完整規劃 §10.4c 的人類出口）。

    **為什麼要有這條**：掃描棒／維護棒退件滿 3 次就會**停派**（引擎不再重派，
    要人裁決）；沒有這條，人只能看著功能地圖停在原地。
    宣告跳過 → 理由記日誌、`feature_map_last_maintenance_at` 照常更新
    （不會天天重派）、進行中的掃描棒／維護棒收掉。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.skip_feature_map_maintenance(args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""))
    return _out(result)


def cmd_rule_add(args: argparse.Namespace) -> int:
    """**人直接建列**（2026-12-31 完整規劃 10.3a）。

    總帳有三個建列入口：候選／靜態檢查實際落地、裁決附強制升級、**人用指令**。
    這是第三個——**理由必填並記日誌**（人改了總帳，要查得到為什麼）。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.add_rule_enforcement(
                args.rule_text, args.error_class, args.strength_level,
                args.enforcer_kind, args.enforcer_ref,
                source_candidate_id=args.source_candidate_id,
                source_work_id=getattr(args, "source_work_id", "") or "",
                ratchet=1 if args.ratchet else 0,
                baseline_count=args.baseline_count,
                reason=args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""),
                    **({"gaps": result["gaps"]} if result.get("gaps") else {}))
    return _out(result)


def cmd_rule_promote(args: argparse.Namespace) -> int:
    """**人裁示把候選升級**（2027-01-01 完整規劃 8.2b）。

    **只有人能跑**——刻意**不做成代理工具**（代理不准自己批准自己的升級）。
    指定候選編號與理由 → `human_override` 設 1 → 規則審查棒就不再用門檻擋它。

    **理由必填並記日誌**（`rule.human_override`）——人改了判定，要查得到為什麼。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.human_override_candidate(args.candidate_id, args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""))
    return _out(result)


def cmd_rule_shadow_replay(args: argparse.Namespace) -> int:
    """**影子回放**（2027-01-01 完整規劃 8.3a）。

    拿歷史交件回放試擋一支**候選守衛**：只記錄「本來會擋」，不真擋。
    **回放的過程跑在資料庫副本上，正本零寫入**（守衛可能有登記證據之類的副作用）；
    唯一的例外是「誤擋大於 0 → 候選狀態要變」（§10.9.11，見 DEVIATIONS.md D98）。

    守衛用 `模組路徑:函式名` 指定（候選守衛先以獨立函式提交，
    簽名比照 `workflow.py` 既有守衛：`guard_fn(conn, work, payload)`）。
    宣告 `needs_state = True` 的守衛 → 報告標「近似」。
    """
    conn = _conn(args)
    try:
        root = store.project_root_of(conn)
        if root and root not in sys.path:
            sys.path.insert(0, root)
        guard = _load_guard(str(args.guard or ""))
        report = rule_pipeline.shadow_replay(conn, guard, stage=str(args.stage or ""))
    except (ImportError, AttributeError, ValueError) as exc:
        return _err("rule.guard_unloadable",
                    "載入候選守衛失敗：%s" % exc)
    finally:
        conn.close()
    return _out({"ok": True, "report": report})


def _load_guard(spec: str):
    """**載入候選守衛**（`模組路徑:函式名` → 函式本身）。"""
    text = str(spec or "").strip()
    if ":" not in text:
        raise ValueError("守衛要寫成「模組路徑:函式名」，收到 %r" % spec)
    module_name, _, func_name = text.partition(":")
    module = importlib.import_module(module_name)
    guard = getattr(module, func_name, None)
    if guard is None or not callable(guard):
        raise ValueError("%s 裡沒有可呼叫的 %s" % (module_name, func_name))
    return guard


def cmd_rule_waive(args: argparse.Namespace) -> int:
    """**人豁免一條規則**（10.3c）。

    **豁免必須有到期日與批准人**——無限期豁免等於刪規則；
    代理不准批准自己的豁免（這條路徑只有人走得到）。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.set_rule_status(
                args.id, "waived", waiver_expires_at=args.expires,
                approved_by=args.approved_by, reason=args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""),
                    **({"gaps": result["gaps"]} if result.get("gaps") else {}))
    return _out(result)


def cmd_rule_retire(args: argparse.Namespace) -> int:
    """**人讓一條規則退場**（10.3c）。

    **退場不是刪列**——列保留，狀態改 `retired`，附理由與批准人。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.set_rule_status(
                args.id, "retired", approved_by=args.approved_by,
                retire_reason=args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""),
                    **({"gaps": result["gaps"]} if result.get("gaps") else {}))
    return _out(result)


def cmd_rule_reactivate(args: argparse.Namespace) -> int:
    """**人把豁免中的規則改回生效**（10.3c 的到期處理）。

    到期後是續豁免、恢復生效還是退場，**由人決定**——引擎不自動改狀態。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.set_rule_status(
                args.id, "active", reason=args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""))
    return _out(result)


def cmd_rule_baseline(args: argparse.Namespace) -> int:
    """**人調棘輪基準**（10.3c）。

    **基準只能下降**——調高等於把已清掉的量再算回去 → 退件
    `rule.ratchet_baseline_raise`。
    """
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.set_rule_baseline(
                args.id, args.baseline_count, reason=args.reason)
        finally:
            coordinator.close()
    finally:
        conn.close()
    if not result.get("ok"):
        return _err(result.get("code", "usage"), result.get("message", ""))
    return _out(result)


def cmd_rule_list(args: argparse.Namespace) -> int:
    """**查總帳**（含狀態警告：豁免到期、退場兩表不一致）。"""
    conn = _conn(args)
    try:
        coordinator = engine.Coordinator(store.project_root_of(conn) or ".")
        try:
            result = coordinator.list_rule_enforcement(args.error_class or "")
        finally:
            coordinator.close()
    finally:
        conn.close()
    return _out(result)


def cmd_work_confirm_proof(args: argparse.Namespace) -> int:
    """**人確認承重事實**（2026-12-31 完整規劃 10.1c 的人類出口）。

    **只有人能跑**（刻意不做成代理工具）：五級「人類確認」保留給人。
    做的事：`unproven` 設 0、`proof_level` 設 5、`proof_evidence` 追加一筆
    `kind='human'`，日誌記 `work.unproven_resolved`（含確認方式）。

    **人判定事實不成立時不走這條**——另開修錯誤工單（7.5），
    本單的紀錄保留不改。
    """
    conn = _conn(args)
    try:
        work = conn.execute(
            "SELECT id, proof_evidence FROM works WHERE id = ?", (args.id,)).fetchone()
        if work is None:
            return _err("work.missing", "找不到工單 %s" % args.id)
        try:
            evidence = json.loads(work["proof_evidence"] or "[]")
        except ValueError:
            evidence = []
        if not isinstance(evidence, list):
            evidence = []
        evidence.append({"kind": "human", "ref": args.method})
        with store.tx(conn):
            conn.execute(
                "UPDATE works SET unproven = 0, proof_level = 5, proof_evidence = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(evidence, ensure_ascii=False), store.now(), args.id))
            store.journal(conn, workflow.JOURNAL_UNPROVEN_RESOLVED, args.id,
                          actor="human",
                          detail={"method": args.method, "reason": args.reason or ""})
        return _out({"ok": True, "work_id": args.id, "proof_level": 5, "unproven": 0,
                     "method": args.method})
    finally:
        conn.close()


def cmd_review_post_close(args: argparse.Namespace) -> int:
    """**結案後的改善詢問**（2026-11-26）：問了沒、USER 答了什麼、三類產出。

    **唯讀**：只查表，不寫正本。
    """
    conn = _conn(args)
    try:
        review = conn.execute(
            "SELECT * FROM post_close_reviews WHERE id = ?",
            (project.post_close_id(conn),)).fetchone()
        skill_rows = conn.execute(
            "SELECT id, review_id, skill, target, suggestion, reason, status, created_at"
            " FROM skill_improvements ORDER BY id DESC").fetchall()
        new_rows = conn.execute(
            "SELECT id, review_id, name, purpose, source, status, created_at"
            " FROM new_skill_requests ORDER BY id DESC").fetchall()
        engine_rows = conn.execute(
            "SELECT id, review_id, target, suggestion, reason, status, created_at"
            " FROM engine_improvements WHERE review_id = ? ORDER BY id DESC",
            (project.post_close_id(conn),)).fetchall()
        return _out({"ok": True,
                     "post_close_review": dict(review) if review else None,
                     "mcp_improvements": [dict(r) for r in engine_rows],
                     "skill_improvements": [dict(r) for r in skill_rows],
                     "new_skill_requests": [dict(r) for r in new_rows]})
    finally:
        conn.close()


def cmd_review_instructions(args: argparse.Namespace) -> int:
    """**工作指示（WI）**：跨工單累積的經驗庫。

    **唯讀**：只查 `work_instructions` 表。

    WI 是「這張單踩過什麼坑、怎麼解的」——留給**後面同類的工單**用的。
    """
    conn = _conn(args)
    try:
        limit = int(args.limit or 50)
        rows = conn.execute(
            "SELECT id, work_id, tags, problem, solution, created_at"
            " FROM work_instructions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return _out({"ok": True, "instructions": [
            {"id": r["id"], "work_id": r["work_id"],
             "tags": json.loads(r["tags"] or "[]"),
             "problem": r["problem"], "solution": r["solution"],
             "created_at": r["created_at"]} for r in rows]})
    finally:
        conn.close()


def cmd_review_rejections(args: argparse.Namespace) -> int:
    """退件 LOG（**每一次退件都留的那一筆**）。

    每筆含：退件單據的完整副本、退件原因、為了哪個欄位退件、退的是誰的件。
    """
    conn = _conn(args)
    try:
        limit = int(args.limit or 50)
        rows = conn.execute(
            "SELECT id, target_kind, target_id, submission_id, stage, session_id,"
            " role, short_name, gaps, fields, reason, created_at"
            " FROM rejection_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM rejection_log").fetchone()["n"]
        return _out({"ok": True, "total": count,
                     "rejections": [dict(r) for r in rows]})
    finally:
        conn.close()


# ---------------------------------------------------------------- session

def _credentials_path(root: str) -> str:
    return os.path.join(root, CREDENTIALS_DIR, CREDENTIALS_FILE)


def cmd_session_bind(args: argparse.Namespace) -> int:
    """把一個 session 綁到角色，並產生 **host 端 token**。

    token 寫在 `.fbf/credentials.json`（host 層，模型讀不到）。
    MCP client 設定把 token 帶進來（`FBF_SESSION_TOKEN`），伺服器據此認出 session。
    """
    root = _project_root(args)
    conn = store.connect(root)
    store.init_db(conn)
    try:
        with store.tx(conn):
            seat = conn.execute(
                "SELECT * FROM roles WHERE role = ? AND short_name = ?",
                (args.role.upper(), args.short_name)).fetchone()
            holder = conn.execute(
                "SELECT role, short_name FROM roles WHERE session_id = ?",
                (args.session_id,)).fetchone()
            if holder is not None and (holder["role"] != args.role.upper()
                                       or holder["short_name"] != args.short_name):
                return _err("ROLE-DENIED",
                            "這個 session 已經占著 %s／%s（一個 session 只能占一個席位）"
                            % (holder["role"], holder["short_name"]))
            if seat is None:
                # 沒有這個席位 → 建一個（席位本來就該由人先建，這是相容用法）
                conn.execute(
                    "INSERT INTO roles(role, short_name, session_id, agent, status,"
                    " project_code, workdir, created_at) VALUES (?,?,?,?, 'active', ?, ?, ?)",
                    (args.role.upper(), args.short_name, args.session_id,
                     args.agent or "opencode",
                     store.get_setting(conn, "project_code", ""), args.workdir or "",
                     store.now()))
            elif seat["session_id"] and seat["session_id"] != args.session_id:
                return _err("ROLE-SLOT-TAKEN",
                            "這個席位已經被 session %s 認領，無法搶走。"
                            "若那個 session 已經中斷，請讓人跑 "
                            "`fbf.py role release --role %s --short-name %s` 釋放席位。"
                            % (seat["session_id"], args.role.upper(), args.short_name))
            else:
                conn.execute(
                    "UPDATE roles SET session_id = ?, agent = ?, status = 'active',"
                    " project_code = ?, updated_at = ? WHERE role = ? AND short_name = ?",
                    (args.session_id, args.agent or "opencode",
                     store.get_setting(conn, "project_code", ""), store.now(),
                     args.role.upper(), args.short_name))
            store.journal(conn, "session.bind", args.session_id,
                          actor=args.role, session_id=args.session_id,
                          detail={"short_name": args.short_name})

        path = _credentials_path(root)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data: Dict[str, Any] = {"sessions": {}}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict) and isinstance(loaded.get("sessions"), dict):
                    data = loaded
            except (OSError, ValueError):
                pass
        token = secrets.token_hex(24)
        data["sessions"][token] = {
            "session_id": args.session_id,
            "role": args.role.upper(),
            "short_name": args.short_name,
            "agent": args.agent or "opencode",
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        return _out({
            "ok": True,
            "session_id": args.session_id,
            "role": args.role.upper(),
            "short_name": args.short_name,
            "session_token": token,
            "note": "把 session_token 放進 MCP client 設定的 FBF_SESSION_TOKEN 環境變數。"
                    "這是 host 層的憑證，不要寫進任何模型看得到的檔案。",
        })
    finally:
        conn.close()


def cmd_session_list(args: argparse.Namespace) -> int:
    conn = _conn(args)
    try:
        rows = conn.execute("SELECT role, short_name, session_id, agent, status,"
                            " uuid_sha256 FROM roles ORDER BY role, short_name").fetchall()
        return _out({"ok": True, "roles": [
            {"role": r["role"], "short_name": r["short_name"],
             "session_id": r["session_id"], "agent": r["agent"], "status": r["status"],
             "has_uuid": bool(r["uuid_sha256"])} for r in rows]})
    finally:
        conn.close()


def cmd_session_revoke(args: argparse.Namespace) -> int:
    """撤銷綁定。**撤銷後這個 token 立刻失效，席位也會空出來。**

    以前這裡只把 `status` 設成 revoked、`session_id` 留著 → 席位**永遠被占住**，
    新的 session 認領不到（`ROLE-SLOT-TAKEN`），等於沒有出口。

    現在：`session_id`／UUID 清掉，該 session 名下的 open task 一併作廢
    （與 `role release` 同一條路）——否則 `_dispatch_pending` 看到「已有開啟任務」
    會跳過那些工單，流程接不回去。
    """
    root = _project_root(args)
    conn = store.connect(root)
    store.init_db(conn)
    try:
        with store.tx(conn):
            conn.execute(
                "UPDATE roles SET status = 'revoked', session_id = NULL,"
                " uuid_sha256 = NULL WHERE session_id = ?", (args.session_id,))
            cancelled = conn.execute(
                "UPDATE tasks SET status = 'cancelled', updated_at = ?"
                " WHERE assigned_session = ? AND status = 'open'",
                (store.now(), args.session_id)).rowcount
            # **沒送出去的派工一併作廢**（與 `role release` 同一條路）：
            # 收件人已經被撤銷 → 送不出去，只會一直重查累積 `unknown`。
            dropped = conn.execute(
                "UPDATE outbox SET status = ?, last_error = ?, updated_at = ?"
                " WHERE recipient_session = ? AND status IN (?,?,?)",
                (engine.OUT_FAILED, "session 已撤銷，遺留派工", store.now(),
                 args.session_id, engine.OUT_QUEUED, engine.OUT_UNKNOWN,
                 engine.OUT_SENDING)).rowcount
            store.journal(conn, "session.revoke", args.session_id, actor="human",
                          detail={"cancelled_open_tasks": cancelled,
                                  "dropped_outbox": dropped})
        path = _credentials_path(root)
        removed = 0
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                sessions = data.get("sessions", {})
                for token in [t for t, v in sessions.items()
                              if isinstance(v, dict) and v.get("session_id") == args.session_id]:
                    del sessions[token]
                    removed += 1
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=2)
            except (OSError, ValueError):
                pass
        return _out({"ok": True, "revoked_tokens": removed,
                     "cancelled_tasks": cancelled, "dropped_outbox": dropped,
                     "project_root": root})
    finally:
        conn.close()


def cmd_role_add(args: argparse.Namespace) -> int:
    """建立一個**角色席位**（空的，等 session 來認領）。

    這是「安裝 MCP 不要求建立角色，專案要推動工作流時才建角色」的落地點：
    人類先確認簡稱、把席位建好，session 才認領。
    """
    conn = _conn(args)
    try:
        with store.tx(conn):
            row = conn.execute(
                "SELECT * FROM roles WHERE role = ? AND short_name = ?",
                (args.role.upper(), args.short_name)).fetchone()
            if row is not None:
                if row["session_id"]:
                    return _err("ROLE-SLOT-TAKEN",
                                "這個席位已經被 session %s 認領：%s／%s。"
                                "若那個 session 已經中斷，請讓人跑 "
                                "`fbf.py role release --role %s --short-name %s` 釋放席位。"
                                % (row["session_id"], row["role"], row["short_name"],
                                   row["role"], row["short_name"]))
                return _out({"ok": True, "role": row["role"],
                             "short_name": row["short_name"],
                             "note": "席位已存在（尚未有人認領）"})
            conn.execute(
                "INSERT INTO roles(role, short_name, session_id, agent, status,"
                " project_code, workdir, created_at) VALUES (?,?,NULL,?, 'active', ?, '', ?)",
                (args.role.upper(), args.short_name, args.agent or "opencode",
                 store.get_setting(conn, "project_code", ""), store.now()))
            store.journal(conn, "role.slot", "%s/%s" % (args.role.upper(), args.short_name),
                          actor="human")
        return _out({"ok": True, "role": args.role.upper(), "short_name": args.short_name,
                     "note": "席位已建好。等 session 呼叫 fbflow_register 來認領。"})
    finally:
        conn.close()


def cmd_seat_requests(args: argparse.Namespace) -> int:
    """**席位釋放請求**——session 敲門請人釋放席位的紀錄（2026-12-04，DEC-023）。

    人只要在通道裡回「同意 SR-001」，引擎就會自己釋放席位並保留給請求人；
    這份清單是給人看「現在有誰在等」用的（避免請求送出去沒人看見）。
    """
    coordinator = engine.Coordinator(_project_root(args))
    try:
        status = str(getattr(args, "status", "") or "")
        rows = coordinator.seat_release_requests(status)
        return _out({"ok": True, "requests": [
            {"id": r["id"], "role": r["role"], "short_name": r["short_name"],
             "status": r["status"], "requester_session": r["requester_session"],
             "reason": r["reason"], "asked_at": r["asked_at"] or "",
             "ask_channel": r["ask_channel"] or "", "ask_target": r["ask_target"] or "",
             "reply_text": r["reply_text"] or "", "decided_at": r["decided_at"] or "",
             "created_at": r["created_at"]} for r in rows]})
    finally:
        coordinator.close()


def cmd_capacity_advisories(args: argparse.Namespace) -> int:
    """**產能諮詢**——引擎敲門問人「要不要多開席位」的紀錄（2026-12-04，DEC-025）。

    這份清單是給人看「現在有沒有人在問產能的事、等誰回覆」用的。
    引擎偵測到「席位閒著 + 待做的單全都卡在前置依賴」時，
    會派一棒給 PLANNER 去問人；PLANNER 拿到答案後回報，引擎照做。
    """
    coordinator = engine.Coordinator(_project_root(args))
    try:
        status = str(getattr(args, "status", "") or "")
        rows = coordinator.capacity_advisories(status)
        return _out({"ok": True, "advisories": [
            {"id": r["id"], "task_id": r["task_id"] or "",
             "status": r["status"], "idle_roles": r["idle_roles"],
             "blocked_works": r["blocked_works"], "question": r["question"],
             "decision": r["decision"] or "", "decision_note": r["decision_note"] or "",
             "decided_at": r["decided_at"] or "", "created_at": r["created_at"]}
            for r in rows]})
    finally:
        coordinator.close()


def cmd_role_release(args: argparse.Namespace) -> int:
    """**釋放席位**——讓另一個 session 可以接管。

    情境：原本認領席位的 session 意外中斷（機器重開、程式崩了、session 被關掉），
    席位卻還被占著 → 沒有任何 session 能認領它 → 整條流程卡住，而且沒有任何
    地方會顯示為什麼卡住。這裡把席位退回成「空的」，新 session 呼叫
    `fbflow_register` 就能認領。

    **這是人的決定**：確認那個 session 真的不行了才釋放。
    """
    coordinator = engine.Coordinator(_project_root(args))
    try:
        result = coordinator.release_role(args.role, args.short_name,
                                          reason=args.reason or "")
        if not result.get("ok"):
            return _err(result.get("code", "release.failed"), result.get("message", ""))
        out = {"ok": True, "role": result["role"], "short_name": result["short_name"],
               "released_session": result["released_session"],
               "was_occupied": result.get("was_occupied", bool(result["released_session"])),
               # **是哪一份正本**——回報「釋放成功」卻讀寫到別的資料庫，
               # 是這條指令最容易被誤判成「已生效」的地方。
               "project_root": coordinator.root,
               "note": result["note"]}
        if result["released_session"]:
            out["also"] = ("若要連那個 session 的 host 憑證一起撤銷："
                           "`fbf.py session revoke --session-id %s`"
                           % result["released_session"])
        return _out(out)
    finally:
        coordinator.close()


def cmd_role_list(args: argparse.Namespace) -> int:
    """列出角色席位：哪些還空著、哪些被認領、以及**被認領卻很久沒活動**的（孤兒）。"""
    coordinator = engine.Coordinator(_project_root(args))
    try:
        seats = coordinator.seat_status()
        return _out({"ok": True, "roles": seats,
                     "stale_seats": [s for s in seats if s.get("stale")],
                     "note": "釋放席位：`fbf.py role release --role <角色> "
                             "--short-name <簡稱>`"})
    finally:
        coordinator.close()


def _skill_library_files() -> Dict[str, str]:
    """共用庫裡 FBF skill 的檔案對應（檔名 → 引擎正本）。

    庫裡放的是**指向正本的連結**：實體檔只有引擎裡那一份，
    規則改了所有 harness 立刻同步。
    """
    root = paths.mcp_root()
    return {
        "SKILL.md": os.path.join(root, "SKILL.md"),
        "README.md": os.path.join(root, "README.md"),
        "工作流正本.md": os.path.join(root, "spec", "FBF ENGINE工作流.md"),
    }


def _resolve_library(path: str = "") -> str:
    """決定這次用哪個共用庫。給了 `--skill-library` 就順便寫進設定檔。"""
    if path:
        return skill_library.set_library(path)
    return skill_library.library_dir()


def _point_harnesses(library: str) -> List[Dict[str, Any]]:
    """把各 harness 的 `FBF_ENGINE_MCP` skill 目錄指向共用庫。"""
    if not library:
        return []
    installed = skill_library.install_skill(
        skill_library.SKILL_ID, _skill_library_files(), library=library)
    rows: List[Dict[str, Any]] = []
    for name, directory in skill_library.harness_skill_dirs().items():
        result = skill_library.point_harness(
            os.path.join(directory, skill_library.SKILL_ID), installed.get("path", ""))
        rows.append({"harness": name, "path": result.get("path", ""),
                     "changed": result.get("changed", False),
                     "backup": result.get("backup", ""),
                     "reason": result.get("reason", "")})
    return rows


def _harness_status() -> List[Dict[str, Any]]:
    """各 harness 的 FBF skill 目錄現在是什麼狀態。"""
    rows: List[Dict[str, Any]] = []
    for name, directory in skill_library.harness_skill_dirs().items():
        target = os.path.join(directory, skill_library.SKILL_ID)
        rows.append({"harness": name, "path": target,
                     "state": skill_library.describe(target)})
    return rows


def cmd_install(args: argparse.Namespace) -> int:
    """**安裝這個 MCP**（全域範圍）：只放引擎入口，**不跟任何專案綁定**。

    安裝完不會有任何專案、角色、資料。
    某個專案要用它推動工作流時，那個專案自己 `fbf.py join`。

    另外做兩件「叫醒」的事（都只碰 OpenCode 自己的設定目錄）：

    1. 建立 `/FBF_ENGINE_MCP` 斜線指令檔（`command/FBF_ENGINE_MCP.md`）——
       指令名就是**檔名去掉 `.md`**（OpenCode 的規則）。
    2. 確保 `FBF_ENGINE_MCP` 這個 skill 有註冊，指向引擎的 `SKILL.md` 正本。

    指令本體**不內嵌規則**：它只叫 session 用 `skill` 工具載入正本，
    規則改了指令不用跟著改。覆寫既有檔案前一律先備份。
    """
    config = args.config or paths.config_path()
    try:
        command = paths.resolve_python_command(args.python, args.host_root)
    except ValueError as exc:
        return _err("usage", str(exc))
    written = paths.merge_server(config, project_root="", host_root=args.host_root,
                                 python_command=command)
    skill_path = paths.to_host_path(
        os.path.join(paths.mcp_root(), "SKILL.md"), args.host_root)
    library = _resolve_library(args.skill_library)
    try:
        cmd_result = opencode_command.install_command(config, skill_path)
        if library:
            # 共用庫在本機 → 用本機路徑，不用主機對映後的路徑。
            skill_result = opencode_command.ensure_skill(
                config, os.path.join(paths.mcp_root(), "SKILL.md"), library=library)
            skill_result["harnesses"] = _point_harnesses(library)
        else:
            skill_result = opencode_command.ensure_skill(config, skill_path)
    except OSError as exc:
        return _err("install.failed", "建立斜線指令或 skill 註冊失敗：%s" % exc)
    return _out({"ok": True, "scope": "global", "config": written,
                 "mcp_root": paths.mcp_root(),
                 "python": command,
                 "command": cmd_result,
                 "skill": skill_result,
                 "library": library,
                 "note": "這是全域安裝，不綁任何專案。要讓某個專案用它，"
                         "在那個專案裡跑 `fbf.py join --project <該專案>`。"
                         "斜線指令：/FBF_ENGINE_MCP（OpenCode 設定變更即時生效，不用重啟）。"})


def cmd_install_claude_command(args: argparse.Namespace) -> int:
    """**安裝 Claude Code 的 `/FBF_ENGINE_MCP` 斜線指令檔**（全域喚醒靠它）。

    為什麼要這個：Claude Code 的斜線指令來自 `~/.claude/commands/`，
    **那個目錄不存在，指令就不存在**——送過去只是一行普通文字（不是喚醒）。

    做兩件事：

    1. 建立／更新 `~/.claude/commands/FBF_ENGINE_MCP.md`（內容同樣式不比規則）。
    2. 確保 `~/.claude/skills/FBF_ENGINE_MCP/SKILL.md` 連到引擎的 `SKILL.md` 正本。

    指令本體**不內嵌規則**：它只叫 session 用 `skill` 工具載入正本。
    覆寫既有檔案前一律先備份。
    """
    skill_path = paths.to_host_path(
        os.path.join(paths.mcp_root(), "SKILL.md"), args.host_root)
    library = _resolve_library(args.skill_library)
    try:
        command = claude_command.install_command(skill_path)
        if library:
            skill = claude_command.ensure_skill(
                os.path.join(paths.mcp_root(), "SKILL.md"), library=library)
            skill["harnesses"] = _point_harnesses(library)
        else:
            skill = claude_command.ensure_skill(
                paths.to_host_path(os.path.join(paths.mcp_root(), "SKILL.md"), ""))
    except OSError as exc:
        return _err("install.failed", "建立 Claude 斜線指令或 skill 註冊失敗：%s" % exc)
    return _out({"ok": True, "scope": "global", "host": "claude",
                 "command": command, "skill": skill,
                 "library": library,
                 "note": "Claude Code 會在使用者層級 ~/.claude/commands/ 找斜線指令；"
                         "已開著的 session 可能要重開才認得新指令。"})


def cmd_skill_library(args: argparse.Namespace) -> int:
    """**管理共用 skill 庫**：所有 harness 指向同一份 skill。

    - `--path <庫>`：設定共用庫（寫進 `~/.config/fbf-engine/settings.json`），
      建立庫裡的 `FBF_ENGINE_MCP`，並把 claude／opencode／minimax 三個
      harness 的 skill 目錄指向它。
    - 不給參數：只報目前狀態。
    - `--clear`：把設定檔裡的路徑拿掉（環境變數仍優先）。
    """
    if args.clear:
        removed = skill_library.clear_library()
        return _out({"ok": True, "removed": removed,
                     "library": skill_library.library_dir(),
                     "harnesses": _harness_status(),
                     "note": "已清除設定檔裡的共用庫路徑。各 harness 的連結仍指著舊庫"
                             "（連結本身還能用）；要回到原本的散落方式，"
                             "重新跑 `fbf.py install`（不帶 --skill-library）。"})
    library = _resolve_library(args.path)
    if not library:
        return _out({"ok": True, "library": "",
                     "settings": skill_library.settings_path(),
                     "harnesses": _harness_status(),
                     "note": "還沒設共用庫。給一個路徑："
                             "`fbf.py skill-library --path <庫>`。"
                             "也可以設環境變數 " + skill_library.ENV_SKILL_LIBRARY + "。"})
    try:
        rows = _point_harnesses(library)
    except OSError as exc:
        return _err("skill_library.failed", "建立共用庫或指向失敗：%s" % exc)
    return _out({"ok": True, "library": library,
                 "settings": skill_library.settings_path(),
                 "skill": os.path.join(library, skill_library.SKILL_ID),
                 "harnesses": rows,
                 "note": "實體檔仍在引擎裡那一份；庫裡與各 harness 都是指向它的連結，"
                         "所以規則改一次，所有 harness 同步生效。"})


def cmd_join(args: argparse.Namespace) -> int:
    """**某個專案加入這個 MCP**。

    做三件事：
    1. 在該專案建立 v2 正本（`fbf_engine.db`）——**交付物在這個專案裡**。
    2. 在該專案的 `opencode.json` 加入這個 MCP，帶 `FBF_PROJECT_ROOT`。
    3. （可選）建立角色席位。

    **`--endpoint` 是選用的**：OpenCode server 跑在**隨機埠**而且要密碼
    （實測是 49374，每次重開就換）→ 寫死位址一定會壞。
    不指定時由引擎**唯讀**探索 OpenCode 自己的註冊檔
    （`~/.local/state/opencode/service.json`）取得既有 server 的位址。
    **引擎永遠不會自己啟動 OpenCode server**——上游 CLI 沒帶 `--server`
    會自動開一個常駐背景 server，那不是這個套件該做的事。

    實作走 `fbf_engine.project.join_project`——**與 MCP 工具
    `fbflow_project_join` 同一份邏輯**，不會有兩套「加入」的定義。
    """
    root = os.path.abspath(os.path.expanduser(args.root or _root(args)))
    try:
        command = paths.resolve_python_command(args.python, args.host_root)
    except ValueError as exc:
        return _err("usage", str(exc))
    try:
        info = project.join_project(
            root, name=args.name or "", endpoint=args.endpoint or "",
            host_root=args.host_root, python_command=command)
    except project.JoinError as exc:
        return _err(exc.code, exc.message)

    return _out({"ok": True, "scope": "project", "project_root": info["project_root"],
                 "project_code": info["project_code"], "config": info["config"],
                 "claude_config": info["claude_config"],
                 "db": info["db"], "roles_created": info["roles_created"],
                 "python": command, "opencode_endpoint": info["opencode_endpoint"],
                 "note": "這個專案已經加入 FBF ENGINE。啟動四段（給人看）：\n"
                         "1) 三個角色席位加入（本命令已建 P1／T1／W1；"
                         "session 啟動後各自 fbflow_register 認領，或 engine tick 自動 enroll）；\n"
                         "2) engine tick 會派 GRILL 給 PLANNER：讀專案文件、"
                         "倒推 3 個死因、一輪問一組 frontier，"
                         "訪談結束由 PLANNER 判斷（結束後交出訪談紀錄）；\n"
                         "3) 接著派「設計決策回報」給 PLANNER："
                         "把「你提示詞裡沒提到的品味與設計決策」交給你看；\n"
                         "4) 你跑 requirement confirm 同意後，才生成工單、"
                         "開始 design→…→closed 流水線。"})


def cmd_contract(args: argparse.Namespace) -> int:
    """印出交件契約（給文件／SKILL 用；內容來自 workflow，不另寫）。"""
    return _out({"ok": True, "contract": prompts.render_contract_markdown()})


# ---------------------------------------------------------------- compact

def cmd_compact_mode(args: argparse.Namespace) -> int:
    """設定這個專案的**上下文收合方式**。

    - `compact`（唯一）：壓縮成摘要（保留脈絡）。

    **`reset`（清空對話）已拿掉**（2026-12-01 使用者裁決）：
    `/clear` 會把 session 的**專屬 UUID 一起清掉** → 那個 session
    之後每次寫入都被 `G-SESSION-UNVERIFIED` 擋掉 → 它手上的單永遠交不出去。

    **沒有「換一個 session」這個選項**：新 session 會用預設值重新開始，
    使用者配給那個 session 的模型與設定會不見（使用者裁決 2026-11-25）。
    """
    root = _project_root(args)
    conn = store.connect(root)
    store.init_db(conn)
    try:
        with store.tx(conn):
            mode = compact.set_mode(conn, args.mode)
        store.journal(conn, "compact.mode", mode, actor="human")
        return _out({"ok": True, "mode": mode, "modes": list(compact.MODES),
                     "note": "從下一次收合提醒開始生效（引擎每趟 tick 看一次）。"})
    except ValueError as exc:
        return _err("usage", str(exc))
    finally:
        conn.close()


def cmd_compact_status(args: argparse.Namespace) -> int:
    """收合方式、收合紀錄、各宿主的收合指令對照。"""
    root = _project_root(args)
    conn = store.connect(root)
    store.init_db(conn)
    try:
        return _out({"ok": True, "mode": compact.mode_of(conn),
                     "modes": list(compact.MODES),
                     "compacts": compact.ledger_snapshot(conn),
                     "trigger": compact.AUTO_COMPACT_REQUEST,
                     "commands": {agent: compact.AGENT_COMMANDS.get(agent, {})
                                  for agent in sorted(compact.AGENT_COMMANDS)}})
    finally:
        conn.close()


# ---------------------------------------------------------------- CLI

def _add_project_option(parser: argparse.ArgumentParser) -> None:
    """讓 `--project` **放在子命令後面也有效**。

    為什麼要這樣：文件與習慣寫法都是 `fbf.py role release --project <專案>`，
    但 `--project` 原本是**全域選項**，只能放在子命令**前面**
    （`fbf.py --project <專案> role release`）→ 照文件寫會直接報
    「unrecognized arguments」。

    用 `SUPPRESS` 當預設值：**沒有指定時不會覆蓋**全域選項的值；
    指定了就覆蓋（子命令後面的值優先）。
    """
    parser.add_argument("--project", default=argparse.SUPPRESS,
                        help="專案根目錄（同全域選項；放子命令後面也有效）")


def _add_project_to_subparsers(parser: argparse.ArgumentParser) -> None:
    """把 `--project` 加到每一層子命令（含群組層）。"""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                _add_project_option(sub)
                _add_project_to_subparsers(sub)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fbf", description="FBF ENGINE 人類控制面（session 請用 MCP 工具）")
    parser.add_argument("--project", default="",
                        help="專案根目錄（預設：環境變數 FBF_PROJECT_ROOT 或目前目錄；"
                             "**該目錄必須已經是 FBF 專案**，否則指令會報錯，"
                             "不會憑空建立正本）")
    sub = parser.add_subparsers(dest="group")

    p_init = sub.add_parser("init", help="建立專案正本")
    p_init.add_argument("--name", default="")
    p_init.add_argument("--code", default="")
    p_init.add_argument("--endpoint", default="", help="OpenCode server endpoint")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_req = sub.add_parser("requirement", help="需求")
    p_req_sub = p_req.add_subparsers(dest="action")
    p_conf = p_req_sub.add_parser("confirm", help="確認需求（或建立並確認）")
    p_conf.add_argument("--id", default="")
    p_conf.add_argument("--version", type=int)
    p_conf.add_argument("--text", default="")
    p_conf.add_argument("--criterion", default="")
    p_conf.add_argument("--confirmed-by", default="")
    p_conf.add_argument("--supersedes", action="append", default=[],
                        help="這條需求取代哪些舊需求（可重複；需求變了要新增而不是改舊的）")
    p_conf.add_argument("--premortem", action="append", default=[],
                        help="事前驗尸的一筆，格式「死因=對策」（可重複，要 3 筆）")
    p_conf.add_argument("--interview-file", default="",
                        help="GRILL ME 訪談紀錄的 JSON 檔（需求沒有訪談紀錄就不准確認）；"
                             "檔案裡的 `covers` 會把訪談紀錄寫進被涵蓋的每一條需求")
    p_conf.set_defaults(func=cmd_requirement_confirm)
    p_interview = p_req_sub.add_parser(
        "interview", help="印出需求的訪談紀錄全文（唯讀）")
    p_interview.add_argument("--id", default="",
                              help="需求 ID（例如 R-001）")
    p_interview.set_defaults(func=cmd_requirement_interview)
    p_req.set_defaults(func=lambda a: _err("usage", "requirement 要指定子命令"))

    p_engine = sub.add_parser("engine", help="協調器")
    p_engine_sub = p_engine.add_subparsers(dest="action")
    p_status = p_engine_sub.add_parser("status", help="協調器現況")
    p_status.set_defaults(func=cmd_engine_status)
    p_tick = p_engine_sub.add_parser("tick", help="跑一趟 tick")
    p_tick.add_argument("--once", action="store_true", default=True)
    p_tick.set_defaults(func=cmd_engine_tick)
    p_engine.set_defaults(func=lambda a: _err("usage", "engine 要指定子命令"))

    p_await = sub.add_parser("awaiting", help="待人工裁決")
    p_await_sub = p_await.add_subparsers(dest="action")
    p_await_list = p_await_sub.add_parser("list", help="列出待人處理項")
    p_await_list.set_defaults(func=cmd_awaiting_list)
    p_await_resolve = p_await_sub.add_parser("resolve", help="裁決")
    p_await_resolve.add_argument("--id", required=True)
    p_await_resolve.add_argument("--action", required=True,
                                 choices=["grant_more", "revise", "abort",
                                          "replace_executor", "continue"])
    p_await_resolve.add_argument("--reason", default="")
    p_await_resolve.set_defaults(func=cmd_awaiting_resolve)
    p_await.set_defaults(func=lambda a: _err("usage", "awaiting 要指定子命令"))

    p_thr = sub.add_parser("threshold", help="驗收門檻的人為核准")
    p_thr_sub = p_thr.add_subparsers(dest="action")
    p_thr_appr = p_thr_sub.add_parser(
        "approve", help="核准修訂某一條驗收門檻（一次核准只對一次修訂有效）")
    p_thr_appr.add_argument("--work", required=True, help="工單 ID")
    p_thr_appr.add_argument("--check", action="append", default=[],
                             help="要核准的 check id（可重複；例：--check AC-01）")
    p_thr_appr.add_argument("--reason", required=True,
                             help="為什麼這條門檻在這個環境結構上不可達")
    p_thr_appr.add_argument("--approved-by", default="",
                             help="核准者（預設 human）")
    p_thr_appr.set_defaults(func=cmd_threshold_approve)
    p_thr.set_defaults(func=lambda a: _err("usage", "threshold 要指定子命令"))

    p_ver = sub.add_parser("verification", help="驗證檢查的人為核准")
    p_ver_sub = p_ver.add_subparsers(dest="action")
    p_ver_appr = p_ver_sub.add_parser(
        "approve-property",
        help="核准某一條驗證檢查的性質文字變更（一次核准只對這一次有效）")
    p_ver_appr.add_argument("--id", required=True, help="驗證檢查編號")
    p_ver_appr.add_argument("--reason", required=True,
                             help="為什麼准這次性質變更")
    p_ver_appr.add_argument("--property-text", default="",
                             help="要批准的新性質文字（不填就用代理最近提的那一句）")
    p_ver_appr.add_argument("--approved-by", default="",
                             help="核准者（預設 human）")
    p_ver_appr.set_defaults(func=cmd_verification_approve_property)
    p_ver.set_defaults(func=lambda a: _err("usage", "verification 要指定子命令"))

    p_manual = sub.add_parser(
        "manual", help="待人測清單（需要真實資源、功能完成後由人測的驗收條款）")
    p_manual_sub = p_manual.add_subparsers(dest="action")
    p_manual_list = p_manual_sub.add_parser("list", help="列出還沒人測的條款")
    p_manual_list.set_defaults(func=cmd_manual_list)
    p_manual_resolve = p_manual_sub.add_parser(
        "resolve", help="人把一條待人測條款的結果記進正本")
    p_manual_resolve.add_argument("--work", required=True, help="工單 ID")
    p_manual_resolve.add_argument("--check", required=True, help="check id（例：AC-03）")
    p_manual_resolve.add_argument("--status", required=True,
                                  choices=["passed", "failed"],
                                  help="人測結果：passed＝過；failed＝不過")
    p_manual_resolve.add_argument("--note", default="", help="人測說明（測了什麼、看到什麼）")
    p_manual_resolve.add_argument("--by", default="", help="測的人（預設 human）")
    p_manual_resolve.set_defaults(func=cmd_manual_resolve)
    p_manual.set_defaults(func=lambda a: _err("usage", "manual 要指定子命令"))

    p_dash = sub.add_parser("dashboard", help="後台網頁（唯讀儀表板）")
    p_dash.add_argument("--host", default=dashboard.DEFAULT_HOST,
                         help="監聽位址（預設 %s；只有本機看得到）"
                              % dashboard.DEFAULT_HOST)
    p_dash.add_argument("--port", type=int, default=dashboard.DEFAULT_PORT,
                         help="監聽埠（預設 %d；被占用時自動換一個）"
                              % dashboard.DEFAULT_PORT)
    p_dash.set_defaults(func=cmd_dashboard)

    p_office = sub.add_parser(
        "office", help="FBF 辦公室（點陣小人視覺 × live 工作流狀態，唯讀）")
    p_office.add_argument("--host", default=office.DEFAULT_HOST,
                           help="監聽位址（預設 %s；只有本機看得到）"
                                % office.DEFAULT_HOST)
    p_office.add_argument("--port", type=int, default=office.DEFAULT_PORT,
                           help="監聽埠（預設 %d；被占用時自動換一個）"
                                % office.DEFAULT_PORT)
    p_office.set_defaults(func=cmd_office)

    p_project = sub.add_parser("project", help="專案")
    p_project_sub = p_project.add_subparsers(dest="action")
    p_close = p_project_sub.add_parser("close", help="結案（需通過雙向追溯）")
    p_close.add_argument("--confirmed-by", default="")
    p_close.set_defaults(func=cmd_project_close)
    p_reopen = p_project_sub.add_parser(
        "reopen", help="專案已結案 → 開新專案（發新的專案代碼）")
    p_reopen.add_argument("--reason", default="")
    p_reopen.set_defaults(func=cmd_project_reopen)
    p_codes = p_project_sub.add_parser(
        "codes", help="這個專案開過幾輪（每一輪一個專案代碼）")
    p_codes.set_defaults(func=cmd_project_codes)
    p_project.set_defaults(func=lambda a: _err("usage", "project 要指定子命令"))

    p_install = sub.add_parser("install", help="安裝這個 MCP（全域，不綁任何專案）")
    p_install.add_argument("--config", default="",
                           help="OpenCode 設定檔（預設 ~/.config/opencode/opencode.json）")
    p_install.add_argument("--host-root", default="",
                           help="本機哪個前綴對應到設定檔那台機器的 /。"
                                "設定檔裡的路徑會換成對方的形式")
    p_install.add_argument("--python", default="",
                           help="寫進設定的 Python 命令（預設：就是現在跑這個安裝器的"
                                "那個 Python）。替別台主機產生設定時必須指定對方的命令")
    p_install.add_argument("--skill-library", default="",
                           help="共用 skill 庫路徑（設定後所有 harness 共用同一份 skill）")
    p_install.set_defaults(func=cmd_install)

    p_cc = sub.add_parser(
        "install-claude-command",
        help="安裝 Claude Code 的 /FBF_ENGINE_MCP 斜線指令檔（全域喚醒靠它）")
    p_cc.add_argument("--host-root", default="",
                      help="本機哪個前綴對應到目標主機的 /（寫進指令檔的路徑）")
    p_cc.add_argument("--skill-library", default="",
                      help="共用 skill 庫路徑（設定後所有 harness 共用同一份 skill）")
    p_cc.set_defaults(func=cmd_install_claude_command)

    p_sl = sub.add_parser("skill-library",
                          help="管理共用 skill 庫（所有 harness 指向同一份 skill）")
    p_sl.add_argument("--path", default="",
                      help="共用庫路徑（會寫進 ~/.config/fbf-engine/settings.json）")
    p_sl.add_argument("--clear", action="store_true",
                      help="清除設定檔裡的共用庫路徑")
    p_sl.set_defaults(func=cmd_skill_library)

    p_join = sub.add_parser("join", help="某個專案加入這個 MCP")
    p_join.add_argument("--root", default="", help="專案根目錄（預設：--project）")
    p_join.add_argument("--name", default="")
    p_join.add_argument("--endpoint", default="", help="OpenCode server endpoint")
    p_join.add_argument("--host-root", default="",
                        help="本機哪個前綴對應到設定檔那台機器的 /")
    p_join.add_argument("--python", default="",
                        help="寫進設定的 Python 命令（預設：就是現在跑這個安裝器的"
                             "那個 Python）")
    p_join.set_defaults(func=cmd_join)

    p_compact = sub.add_parser("compact", help="上下文收合方式")
    p_compact_sub = p_compact.add_subparsers(dest="action")
    p_cmode = p_compact_sub.add_parser("mode", help="設定收合方式")
    p_cmode.add_argument("--mode", required=True, choices=list(compact.MODES),
                         help="reset＝清空對話（session 不變，設定都留著）；"
                              "compact＝壓縮成摘要（保留脈絡）")
    p_cmode.set_defaults(func=cmd_compact_mode)
    p_cstatus = p_compact_sub.add_parser("status", help="收合方式與紀錄")
    p_cstatus.set_defaults(func=cmd_compact_status)

    p_role = sub.add_parser("role", help="角色席位（人類建，session 認領）")
    p_role_sub = p_role.add_subparsers(dest="action")
    p_radd = p_role_sub.add_parser("add", help="建立角色席位")
    p_radd.add_argument("--role", required=True,
                        choices=["PLANNER", "THINKER", "WORKER"])
    p_radd.add_argument("--short-name", required=True)
    p_radd.add_argument("--agent", default="opencode")
    p_radd.set_defaults(func=cmd_role_add)
    p_rlist = p_role_sub.add_parser("list", help="列出角色席位與綁定狀態")
    p_rlist.set_defaults(func=cmd_role_list)
    p_rrelease = p_role_sub.add_parser(
        "release", help="釋放席位（原本的 session 中斷時，讓新的 session 接管）")
    p_rrelease.add_argument("--role", required=True,
                            choices=["PLANNER", "THINKER", "WORKER"])
    p_rrelease.add_argument("--short-name", required=True)
    p_rrelease.add_argument("--reason", default="",
                            help="為什麼釋放（會寫進裁決日誌）")
    p_rrelease.set_defaults(func=cmd_role_release)
    p_role.set_defaults(func=lambda a: _err("usage", "role 要指定子命令"))

    p_seat = sub.add_parser("seat", help="席位釋放請求（人看得到的那一份）")
    p_seat_sub = p_seat.add_subparsers(dest="seat_cmd")
    p_seat_req = p_seat_sub.add_parser("requests", help="列出席位釋放請求")
    p_seat_req.add_argument("--status", default="",
                            help="只看某一種狀態（pending/approved/denied/expired）")
    p_seat_req.set_defaults(func=cmd_seat_requests)
    p_seat.set_defaults(func=lambda a: _err("usage", "seat 要指定子命令"))

    p_capacity = sub.add_parser(
        "capacity", help="產能諮詢（引擎問人要不要多開席位）的紀錄")
    p_capacity_sub = p_capacity.add_subparsers(dest="capacity_cmd")
    p_capacity_list = p_capacity_sub.add_parser(
        "advisories", help="列出產能諮詢")
    p_capacity_list.add_argument("--status", default="",
                                 help="只看某一種狀態（pending/answered/expired）")
    p_capacity_list.set_defaults(func=cmd_capacity_advisories)
    p_capacity.set_defaults(
        func=lambda a: _err("usage", "capacity 要指定子命令"))

    p_review = sub.add_parser("review", help="結案復盤與退件紀錄")
    p_review_sub = p_review.add_subparsers(dest="action")
    p_summary = p_review_sub.add_parser("summary", help="結案結果與選填回饋")
    p_summary.add_argument("--id", default="")
    p_summary.add_argument("--feedback")
    p_summary.set_defaults(func=cmd_review_summary)
    p_impr = p_review_sub.add_parser("improvements", help="引擎改善建議")
    p_impr.set_defaults(func=cmd_review_improvements)
    p_impr_st = p_review_sub.add_parser(
        "improvement-status", help="標記某筆引擎改善建議的處理狀態")
    p_impr_st.add_argument("improvement_id", type=int)
    p_impr_st.add_argument("--status", required=True,
                           choices=["open", "done", "rejected"])
    p_impr_st.set_defaults(func=cmd_review_improvement_status)
    p_impr_rev = p_review_sub.add_parser(
        "improvement-revise", help="修訂某一筆引擎改善建議的內容（改完仍是同一筆 id）")
    p_impr_rev.add_argument("improvement_id", type=int)
    p_impr_rev.add_argument("--suggestion", default=None,
                            help="這筆建議的內容（必填；不給就拒絕修改）")
    p_impr_rev.add_argument("--target", default=None,
                            help="針對哪裡（不給就保持原值）")
    p_impr_rev.add_argument("--reason", default=None,
                            help="依據（不給就保持原值）")
    p_impr_rev.add_argument("--status", default=None,
                            choices=["open", "done", "rejected"],
                            help="處理狀態（不給就維持原狀態）")
    p_impr_rev.set_defaults(func=cmd_review_improvement_revise)
    # **三張建議表的通用狀態與修訂指令**（2026-12-31 完整規劃 7.4a）。
    # `skill_improvements`／`new_skill_requests` 原本**只有欄位沒有推進入口**
    # （兩張死巷表）→ 這裡補上。狀態詞彙寫死，非法值報錯。
    p_sug_st = p_review_sub.add_parser(
        "suggestion-status", help="標記某筆建議（引擎／技能／新技能）的處理狀態")
    p_sug_st.add_argument("table", choices=sorted(IMPROVEMENT_STATUSES.keys()))
    p_sug_st.add_argument("improvement_id", type=int)
    p_sug_st.add_argument("--status", required=True,
                          choices=["open", "done", "rejected", "built"])
    p_sug_st.set_defaults(func=cmd_review_suggestion_status)
    p_sug_rev = p_review_sub.add_parser(
        "suggestion-revise", help="修訂某一筆建議的內容（改完仍是同一筆 id）")
    p_sug_rev.add_argument("table", choices=sorted(IMPROVEMENT_STATUSES.keys()))
    p_sug_rev.add_argument("improvement_id", type=int)
    p_sug_rev.add_argument("--suggestion", default=None,
                           help="建議內容（必填；不給就拒絕修改）")
    p_sug_rev.add_argument("--target", default=None, help="針對哪裡")
    p_sug_rev.add_argument("--reason", default=None, help="依據")
    p_sug_rev.add_argument("--skill", default=None, help="哪個專案 SKILL")
    p_sug_rev.add_argument("--name", default=None, help="建議的 SKILL 名")
    p_sug_rev.add_argument("--purpose", default=None, help="它要解決什麼")
    p_sug_rev.add_argument("--source", default=None, help="依據")
    p_sug_rev.add_argument("--status", default=None,
                           choices=["open", "done", "rejected", "built"],
                           help="處理狀態（不給就維持原狀態）")
    p_sug_rev.set_defaults(func=cmd_review_suggestion_revise)
    p_rej = p_review_sub.add_parser("rejections", help="退件 LOG")
    p_rej.add_argument("--limit", type=int, default=50)
    p_rej.set_defaults(func=cmd_review_rejections)
    p_pc = p_review_sub.add_parser(
        "post-close", help="結案後的改善詢問：問了沒、USER 答了什麼、三類產出")
    p_pc.set_defaults(func=cmd_review_post_close)
    p_wi = p_review_sub.add_parser(
        "instructions", help="工作指示（WI）：跨工單累積的經驗庫")
    p_wi.add_argument("--limit", type=int, default=50)
    p_wi.set_defaults(func=cmd_review_instructions)
    p_review.set_defaults(func=lambda a: _err("usage", "review 要指定子命令"))

    # **跳過結案總清**（2026-12-31 完整規劃 7.5c 的人類出口）。
    # 沒有這個出口，WORKER 席位一直被占著就會永遠卡在總清那一關。
    p_cleanup = sub.add_parser(
        "cleanup", help="結案總清（錯誤示例清除）")
    p_cleanup_sub = p_cleanup.add_subparsers(dest="action")
    p_cleanup_skip = p_cleanup_sub.add_parser(
        "skip", help="宣告跳過本輪結案總清（理由記日誌）")
    p_cleanup_skip.add_argument("--reason", required=True,
                                help="為什麼跳過（必填，理由記日誌）")
    p_cleanup_skip.set_defaults(func=cmd_cleanup_skip)
    p_cleanup.set_defaults(func=lambda a: _err("usage", "cleanup 要指定子命令"))

    # **跳過功能地圖維護**（2026-12-31 完整規劃 §10.4c 的人類出口）。
    # 退件滿 3 次就停派，要人裁決——這條就是那個出口。
    p_fm = sub.add_parser(
        "feature-map", help="功能地圖與維護迴圈（維護觸發與人的出口）")
    p_fm_sub = p_fm.add_subparsers(dest="action")
    p_fm_skip = p_fm_sub.add_parser(
        "skip", help="宣告跳過本輪功能地圖維護（理由記日誌）")
    p_fm_skip.add_argument("--reason", required=True,
                           help="為什麼跳過（必填，理由記日誌）")
    p_fm_skip.set_defaults(func=cmd_feature_map_skip)
    p_fm.set_defaults(func=lambda a: _err("usage", "feature-map 要指定子命令"))

    # **強制機制總帳**（2026-12-31 完整規劃 10.3a／10.3c 的人指令）。
    #
    # **豁免與退場只能人走**——代理不准批准自己的豁免或退場，
    # 所以這一支刻意**不做成代理工具**（只有 CLI）。
    p_rule = sub.add_parser(
        "rule", help="規則與強制機制總帳（建列／豁免／退場／改狀態／調基準）")
    p_rule_sub = p_rule.add_subparsers(dest="action")
    p_rule_add = p_rule_sub.add_parser(
        "add", help="直接建列（理由記日誌）")
    p_rule_add.add_argument("--rule-text", required=True,
                            help="規則一句話：寫禁什麼或必須什麼")
    p_rule_add.add_argument("--error-class", required=True,
                             help="錯誤類別：缺口代碼或錯誤型態原文（逐字沿用）")
    p_rule_add.add_argument("--strength-level", required=True,
                            choices=list(workflow.RULE_STRENGTH_LEVELS),
                            help="強度等級：doc／test／type_lint／architecture")
    p_rule_add.add_argument("--enforcer-kind", required=True,
                            choices=list(workflow.RULE_ENFORCER_KINDS),
                            help="強制方式：architecture／guard／lint／test／doc")
    p_rule_add.add_argument("--enforcer-ref", required=True,
                            help="強制機制位置：守衛填缺口代碼、靜態檢查填規則代碼、"
                                 "測試填測試檔名加函式名、架構填改掉的入口或介面名")
    p_rule_add.add_argument("--source-candidate-id", type=int, default=None,
                            help="來源候選編號（走候選升級的必填；人工建的留空）")
    p_rule_add.add_argument("--source-work-id", default="",
                            help="來源工單編號（規則在哪張單上落地；"
                                 "靜態檢查規則登記用）")
    p_rule_add.add_argument("--ratchet", action="store_true",
                            help="棘輪模式：只擋新增違規，不要求一次清完存量")
    p_rule_add.add_argument("--baseline-count", type=int, default=None,
                            help="棘輪基準數（--ratchet 時必填）")
    p_rule_add.add_argument("--reason", required=True, help="為什麼建這列（記日誌）")
    p_rule_add.set_defaults(func=cmd_rule_add)
    p_rule_promote = p_rule_sub.add_parser(
        "promote", help="人裁示把候選升級（不受門檻限制；理由記日誌）")
    p_rule_promote.add_argument("--candidate-id", type=int, required=True,
                                 help="候選規則編號")
    p_rule_promote.add_argument("--reason", required=True,
                                help="為什麼要升級（人裁示的理由，記日誌）")
    p_rule_promote.set_defaults(func=cmd_rule_promote)
    p_rule_shadow = p_rule_sub.add_parser(
        "shadow-replay", help="影子回放：拿歷史交件試擋候選守衛"
                       "（回放過程零寫入正本；誤擋後的候選狀態會變）")
    p_rule_shadow.add_argument("--guard", required=True,
                                help="候選守衛：模組路徑:函式名"
                                     "（簽名 guard_fn(conn, work, payload)）")
    p_rule_shadow.add_argument("--stage", default="",
                               help="只回放某一棒的交件（可略）")
    p_rule_shadow.set_defaults(func=cmd_rule_shadow_replay)
    p_rule_waive = p_rule_sub.add_parser(
        "waive", help="豁免（到期日與批准人必填）")
    p_rule_waive.add_argument("--id", type=int, required=True, help="規則編號")
    p_rule_waive.add_argument("--expires", required=True, help="豁免到期日")
    p_rule_waive.add_argument("--approved-by", required=True, help="批准人")
    p_rule_waive.add_argument("--reason", required=True, help="為什麼豁免（記日誌）")
    p_rule_waive.set_defaults(func=cmd_rule_waive)
    p_rule_retire = p_rule_sub.add_parser(
        "retire", help="退場（理由與批准人必填；列保留不刪）")
    p_rule_retire.add_argument("--id", type=int, required=True, help="規則編號")
    p_rule_retire.add_argument("--approved-by", required=True, help="批准人")
    p_rule_retire.add_argument("--reason", required=True,
                               help="錯誤為什麼不可能了（改了什麼入口或介面；記日誌）")
    p_rule_retire.set_defaults(func=cmd_rule_retire)
    p_rule_reactivate = p_rule_sub.add_parser(
        "reactivate", help="改回生效（豁免到期後由人決定）")
    p_rule_reactivate.add_argument("--id", type=int, required=True, help="規則編號")
    p_rule_reactivate.add_argument("--reason", required=True, help="為什麼改回（記日誌）")
    p_rule_reactivate.set_defaults(func=cmd_rule_reactivate)
    p_rule_baseline = p_rule_sub.add_parser(
        "baseline", help="調棘輪基準（只能降；調高會被退）")
    p_rule_baseline.add_argument("--id", type=int, required=True, help="規則編號")
    p_rule_baseline.add_argument("--baseline-count", type=int, required=True,
                                 help="新的基準數")
    p_rule_baseline.add_argument("--reason", required=True, help="為什麼調（記日誌）")
    p_rule_baseline.set_defaults(func=cmd_rule_baseline)
    p_rule_list = p_rule_sub.add_parser("list", help="查總帳與狀態警告")
    p_rule_list.add_argument("--error-class", default="",
                              help="只看某一個錯誤類別（可略）")
    p_rule_list.set_defaults(func=cmd_rule_list)
    p_rule.set_defaults(func=lambda a: _err("usage", "rule 要指定子命令"))

    # **人手动補設計決策回報**（2026-12-31 完整規劃 2.4b 的人類出口）。
    # 這一關卡住時（派滿 3 次都沒回報）→ 引擎不再重派、又硬擋拆單 →
    # 專案停住且沒人看得見 → 人可以自己寫那份清單補上。
    p_dn = sub.add_parser("design-notes", help="設計決策回報")
    p_dn_sub = p_dn.add_subparsers(dest="action")
    p_dn_complete = p_dn_sub.add_parser(
        "complete", help="人手动補設計決策回報（需求不再卡住）")
    p_dn_complete.add_argument("--id", action="append", default=[],
                               help="需求編號（可重複，一次補多條）")
    p_dn_complete.add_argument("--file", default="",
                                help="清單原文的檔案（必填內容來源）")
    p_dn_complete.set_defaults(func=cmd_design_notes_complete)
    p_dn.set_defaults(func=lambda a: _err("usage", "design-notes 要指定子命令"))

    # **人確認承重事實**（2026-12-31 完整規劃 10.1c 的人類出口）。
    # **只有人能跑**：五級「人類確認」保留給人 → 刻意不做成代理工具。
    p_work = sub.add_parser("work", help="工單（人的出口）")
    p_work_sub = p_work.add_subparsers(dest="action")
    p_confirm = p_work_sub.add_parser(
        "confirm-proof", help="人確認承重事實：解除未證明、證明等級升到五級")
    p_confirm.add_argument("--id", required=True, help="工單編號")
    p_confirm.add_argument("--method", required=True,
                           help="確認方式（人怎麼驗的；寫進日誌與證明依據）")
    p_confirm.add_argument("--reason", default="",
                           help="理由（寫進日誌）")
    p_confirm.set_defaults(func=cmd_work_confirm_proof)
    p_work.set_defaults(func=lambda a: _err("usage", "work 要指定子命令"))

    p_session = sub.add_parser("session", help="session 綁定（host 憑證）")
    p_session_sub = p_session.add_subparsers(dest="action")
    p_bind = p_session_sub.add_parser("bind", help="綁定 session 到角色")
    p_bind.add_argument("--session-id", required=True)
    p_bind.add_argument("--role", required=True,
                        choices=["PLANNER", "THINKER", "WORKER"])
    p_bind.add_argument("--short-name", required=True)
    p_bind.add_argument("--agent", default="opencode")
    p_bind.add_argument("--workdir", default="")
    p_bind.set_defaults(func=cmd_session_bind)
    p_slist = p_session_sub.add_parser("list", help="列出角色綁定")
    p_slist.set_defaults(func=cmd_session_list)
    p_srevoke = p_session_sub.add_parser("revoke", help="撤銷綁定")
    p_srevoke.add_argument("--session-id", required=True)
    p_srevoke.set_defaults(func=cmd_session_revoke)
    p_session.set_defaults(func=lambda a: _err("usage", "session 要指定子命令"))

    p_contract = sub.add_parser("contract", help="印出交件契約")
    p_contract.set_defaults(func=cmd_contract)

    _add_project_to_subparsers(parser)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _force_utf8_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    try:
        return args.func(args)
    except ProjectNotFound as exc:
        return _err(
            "project.not-found",
            "這個位置不是 FBF 專案（沒有 %s）：%s\n"
            "請用 `--project <專案根目錄>` 指向真正的專案，"
            "或先在該專案執行 `fbf.py join --root <專案根目錄>`。\n"
            "（**不會**在這個目錄憑空建立正本——那會讓指令讀寫到一份沒人認領的"
            "空資料庫，回報成功但實際上沒動到任何東西。）"
            % (store.DB_FILENAME, exc.root))
    except ProjectRootError as exc:
        return _err(exc.code, exc.message)
    except store.StoreUnavailable as exc:
        # **正本現在讀不到**（磁碟未掛載／被移除／權限問題）。
        # 這不是資料損毀——正本好好的，只是現在碰不到它。
        return _err(
            "store.unavailable",
            "專案正本現在讀不到：%s\n"
            "**磁碟可能沒掛載**。掛回去（或插回外接磁碟）再跑一次就好；"
            "這不是資料損毀，不要從備份還原。" % exc)
    except Exception as exc:  # noqa: BLE001  # 理由：CLI 最外層的錯誤邊界：任何例外都要變成可讀輸出
        return _err("INTERNAL", str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
