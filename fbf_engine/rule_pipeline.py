"""**規則候選管線**（2027-01-01 完整規劃 §8.1b／§8.1c）。

**病根**：復盤講完就散，踩過的坑不會變成不可違反的規則——
下一次同型錯誤還是照樣發生。§8.1 把它做成**候選表**：
錯誤重複出現 → 自動聚合成候選 → 交規則審查棒（§8.2）逐筆判定升級或否決。

**這個模組只做「收斂」**：把重複的東西收成候選。
判定升級是規則審查棒的事，不在這裡（**不要在這裡發明規則**）。

**門檻寫死**（不可調）：

- 退件聚合：同一缺口代碼退件 **≥3 次**且**跨工單 ≥2**（3 與 2）。
- 經驗聚合：同一標籤的經驗 **≥3 條**。
- 證據引用：退件編號清單**最多 20 筆**。

**不做**的事：聚合**不准**自己編反例或填信心（那是 10.9.11 的事）——
候選的三欄（`counterexample`／`confidence`／`category`）維持資料庫預設值。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from typing import Any, Callable, Dict, List, Optional, Set

from . import store

#: **退件聚合的門檻**（8.1b 寫死）：同一缺口代碼退件幾次、跨幾張工單。
REJECTION_MIN_OCCURRENCES = 3
REJECTION_MIN_WORK_COUNT = 2

#: **經驗聚合的門檻**（8.1c 寫死）：同一標籤幾條經驗。
INSTRUCTION_MIN_COUNT = 3

#: **證據引用上限**（8.1b 寫死）：退件編號清單最多 20 筆。
MAX_EVIDENCE_REFS = 20

#: **候選狀態**（10.9.11 用到；這裡不 import `workflow`——避免循環依賴）。
CANDIDATE_STATUS_CANDIDATE = "candidate"
CANDIDATE_STATUS_VALIDATING = "validating"

#: **安全類**（10.9.11 寫死）：`general` 一般／`safety` 安全。
CANDIDATE_CATEGORY_SAFETY = "safety"

#: **筆記複查的門檻**（8.7a 寫死）：建立超過 3 輪、而且本輪沒投遞的經驗。
STALE_ROUNDS = 3

#: **守衛退場的門檻**（8.5a 寫死）：連續 3 輪零觸發。
RETIREMENT_MIN_ROUNDS = 3

#: **抽樣板的門檻**（8.8c 寫死）：同型結案工單至少 3 張。
TEMPLATE_MIN_WORKS = 3

#: **候選還沒定案的狀態**（8.2a）：這些狀態的候選要交規則審查棒判定。
PENDING_STATUSES = ("candidate", "validating")

#: **已結案的狀態**（8.2a）：否決過的保留紀錄，聚合時不再生成同一條。
SETTLED_STATUSES = ("rejected", "retired")


def rejection_statement(gap_code: str) -> str:
    """**退件候選的陳述形狀**（8.1b 寫死）。"""
    return "缺口代碼 %s 重複退件，應檢查契約說明或守衛" % gap_code


def instruction_statement(tag: str) -> str:
    """**經驗候選的陳述形狀**（8.1c 寫死）。"""
    return "標籤 %s 的經驗反覆出現，應考慮程式化" % tag


def json_list(raw: Any) -> List[str]:
    """把一個 JSON 陣列欄位讀成字串清單（讀不出來回空清單）。"""
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    try:
        value = json.loads(str(raw or ""))
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


# ---------------------------------------------------------------- 聚合

def aggregate_rejections(conn: sqlite3.Connection, project_code: str) -> List[int]:
    """**退件聚合**（8.1b）：同一缺口代碼退件 ≥3 次且跨 ≥2 張工單 → 候選。

    門檻（3 與 2）寫死。去重寫死：**同一個 `statement` 不重建**；
    已否決（`rejected`）／已退場（`retired`）的候選**連更新都不更新**
    （8.2a：拒絕過的保留紀錄，聚合時不再生成同一條）。

    回傳建立或更新的候選編號。
    """
    rows = conn.execute(
        "SELECT id, target_id, gaps FROM rejection_log"
        " WHERE project_code = ? AND target_kind = 'work' ORDER BY id",
        (project_code,)).fetchall()
    stats: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        for code in json_list(row["gaps"]):
            entry = stats.setdefault(code, {"count": 0, "works": set(), "ids": []})
            entry["count"] += 1
            entry["works"].add(str(row["target_id"] or ""))
            entry["ids"].append(int(row["id"]))
    touched: List[int] = []
    for code, entry in stats.items():
        if entry["count"] < REJECTION_MIN_OCCURRENCES:
            continue
        if len(entry["works"]) < REJECTION_MIN_WORK_COUNT:
            continue
        touched.append(_upsert_candidate(
            conn, source="rejection_agg", statement=rejection_statement(code),
            evidence_refs=entry["ids"][:MAX_EVIDENCE_REFS],
            occurrences=entry["count"], work_count=len(entry["works"]),
            doc_exists=_note_mentions(conn, code)))
    return touched


def aggregate_instructions(conn: sqlite3.Connection, project_code: str) -> List[int]:
    """**經驗聚合**（8.1c）：同一標籤的經驗 ≥3 條 → 候選。

    門檻（3）寫死。去重寫死：同一個 `statement` 不重建；
    已否決／已退場的候選不更新。

    回傳建立或更新的候選編號。
    """
    rows = conn.execute(
        "SELECT wi.id AS id, wi.work_id AS work_id, wi.tags AS tags"
        " FROM work_instructions wi JOIN works w ON w.id = wi.work_id"
        " WHERE w.project_code = ? ORDER BY wi.id",
        (project_code,)).fetchall()
    groups: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        for tag in json_list(row["tags"]):
            entry = groups.setdefault(tag, {"ids": [], "works": set()})
            entry["ids"].append(int(row["id"]))
            entry["works"].add(str(row["work_id"] or ""))
    touched: List[int] = []
    for tag, entry in groups.items():
        if len(entry["ids"]) < INSTRUCTION_MIN_COUNT:
            continue
        touched.append(_upsert_candidate(
            conn, source="wi_agg", statement=instruction_statement(tag),
            evidence_refs=entry["ids"],
            occurrences=len(entry["ids"]), work_count=len(entry["works"])))
    return touched


def upsert_improvement_candidate(conn: sqlite3.Connection, statement: str,
                                 evidence_refs: Optional[List[Any]] = None) -> int:
    """**復盤建議入候選**（8.1c）。

    **走共用的去重路徑**（`_upsert_candidate`）：同一條建議再次出現**不重建**，
    已否決（`rejected`）／已退場（`retired`）的**不再生成**（8.2a 的去重含 rejected）。

    回傳候選編號。
    """
    text = str(statement or "").strip()
    if not text:
        return 0
    return _upsert_candidate(
        conn, source="improvement", statement=text,
        evidence_refs=list(evidence_refs or []),
        occurrences=1, work_count=1)


def _upsert_candidate(conn: sqlite3.Connection, source: str, statement: str,
                       evidence_refs: List[Any], occurrences: int, work_count: int,
                       doc_exists: bool = False) -> int:
    """**建立或更新一列候選**（8.1b／8.1c 共用）。

    **去重寫死**：同一個 `statement` 已經有候選就不重建。
    - 已否決（`rejected`）／已退場（`retired`）→ **不重建也不更新**。
    - 其他狀態 → 更新 `occurrences`／`work_count`／`last_seen`／`evidence_refs`。

    **`recurrence_after_doc`**（8.2a）：已寫進文件或經驗提醒後又重犯的次數。
    只有「**這一輪之前**就已經有這條紀錄」或「已經有經驗提醒寫著同一件事」
    才算重犯 → 加一。**同一輪裡重複聚合不會一直加**（靠 `last_seen` 與
    本輪開始時間比較）。
    """
    now = store.now()
    row = conn.execute(
        "SELECT * FROM rule_candidates WHERE statement = ? ORDER BY id DESC LIMIT 1",
        (statement,)).fetchone()
    round_start = _round_start(conn)
    if row is not None:
        if str(row["status"] or "") in SETTLED_STATUSES:
            return int(row["id"])          # 已否決／已退場 → 不再生成、不更新
        last_seen = str(row["last_seen"] or "")
        repeated = bool(last_seen and round_start and last_seen < round_start)
        recurrence = int(row["recurrence_after_doc"] or 0)
        if repeated or doc_exists:
            recurrence += 1
        conn.execute(
            "UPDATE rule_candidates SET occurrences = ?, work_count = ?,"
            " last_seen = ?, evidence_refs = ?, recurrence_after_doc = ?,"
            " updated_at = ? WHERE id = ?",
            (occurrences, work_count, now,
             json.dumps(evidence_refs, ensure_ascii=False), recurrence, now,
             int(row["id"])))
        return int(row["id"])
    recurrence = 1 if doc_exists else 0
    cur = conn.execute(
        "INSERT INTO rule_candidates(source, statement, evidence_refs, occurrences,"
        " work_count, first_seen, last_seen, status, human_override, strength_level,"
        " weaker_reasons, error_message_fix, recurrence_after_doc, created_at,"
        " updated_at)"
        " VALUES (?,?,?,?,?,?,?, 'candidate', 0, NULL, '{}', NULL, ?, ?, ?)",
        (source, statement, json.dumps(evidence_refs, ensure_ascii=False),
         occurrences, work_count, now, now, recurrence, now, now))
    return int(cur.lastrowid)


def _round_start(conn: sqlite3.Connection) -> str:
    """**本輪開始的時間**（`project_codes.created_at`）——用來分辨是不是同一輪。"""
    row = conn.execute(
        "SELECT created_at FROM project_codes ORDER BY seq DESC, created_at DESC"
        " LIMIT 1").fetchone()
    return str(row["created_at"] or "") if row else ""


def _note_mentions(conn: sqlite3.Connection, gap_code: str) -> bool:
    """**已經有經驗提醒寫著同一個缺口代碼**（8.2a 的重犯判準之一）。"""
    if not gap_code:
        return False
    pattern = "%%%s%%" % gap_code
    row = conn.execute(
        "SELECT 1 FROM work_instructions WHERE problem LIKE ? OR solution LIKE ?"
        " OR tags LIKE ? LIMIT 1", (pattern, pattern, pattern)).fetchone()
    return row is not None


# ---------------------------------------------------------------- 查詢

def pending_candidates(conn: sqlite3.Connection,
                        project_code: str = "") -> List[sqlite3.Row]:
    """**還沒定案的候選**（8.2a）：要交規則審查棒逐筆判定。

    排序寫死（8.2a 的優先序）：`recurrence_after_doc` 大於 0 的排最前，
    其餘依 `occurrences` 由大到小。
    """
    return conn.execute(
        "SELECT * FROM rule_candidates WHERE status IN ('candidate', 'validating')"
        " ORDER BY (recurrence_after_doc > 0) DESC, recurrence_after_doc DESC,"
        " occurrences DESC, id ASC").fetchall()


def candidate_by_id(conn: sqlite3.Connection,
                    candidate_id: int) -> Optional[sqlite3.Row]:
    """**讀一列候選**（不存在回 None）。"""
    return conn.execute(
        "SELECT * FROM rule_candidates WHERE id = ?", (int(candidate_id),)).fetchone()


def stale_notes(conn: sqlite3.Connection, project_code: str) -> List[Dict[str, Any]]:
    """**本輪沒投遞、而且建立超過 3 輪的經驗**（8.7a 的筆記複查）。

    **年齡怎麼算**：經驗自己那一輪算第一輪；之後每開一輪就多一輪。
    「超過 3 輪」＝它自己那一輪之後又開了 3 輪以上
    （＝本專案裡 `created_at` 落在這條經驗之後（含）的輪次數 > 3）。

    **投遞的判準**跟 `workflow.instructions_for` 一致：按標籤配對
    （工單的專案 SKILL 或需求 id 命中經驗的標籤就算投遞過），
    而且不算這條經驗自己那張工單。
    """
    rows = conn.execute(
        "SELECT id, work_id, tags, problem, solution, created_at"
        " FROM work_instructions ORDER BY id").fetchall()
    if not rows:
        return []
    works = conn.execute(
        "SELECT id, skill, requirement_id FROM works WHERE project_code = ?",
        (project_code,)).fetchall()
    round_starts = [str(row["created_at"] or "") for row in conn.execute(
        "SELECT created_at FROM project_codes").fetchall()]
    stale: List[Dict[str, Any]] = []
    for row in rows:
        created = str(row["created_at"] or "")
        rounds = sum(1 for start in round_starts if start and start >= created)
        if rounds <= STALE_ROUNDS:
            continue
        tags = set(json_list(row["tags"]))
        if not tags:
            continue
        delivered = False
        for work in works:
            if str(work["id"]) == str(row["work_id"]):
                continue
            wanted = {str(work["skill"] or ""), str(work["requirement_id"] or "")}
            wanted.discard("")
            if wanted & tags:
                delivered = True
                break
        if delivered:
            continue
        stale.append({"id": int(row["id"]), "work_id": str(row["work_id"] or ""),
                      "tags": sorted(tags), "problem": str(row["problem"] or ""),
                      "solution": str(row["solution"] or ""),
                      "created_at": created, "rounds": rounds})
    return stale


# ---------------------------------------------------------------- 影子回放（8.3a）

#: **候選守衛的簽名**（8.3a）：`guard_fn(conn, work, payload) -> (gaps, data)`。
#:
#: 跟 `workflow.py` 既有守衛同一個形狀；`gaps` 是缺口代碼清單。
#:
#: **依賴當下狀態的守衛**要宣告 `needs_state = True`
#: → 回放結果是近似值，報告會標「近似」並說明原因（**不要用猜的**）。
GuardFn = Callable[..., Any]


def shadow_replay(conn: sqlite3.Connection, guard_fn: GuardFn,
                  stage: str = "") -> Dict[str, Any]:
    """**影子回放**（8.3a）：拿歷史交件試擋一支候選守衛。

    **鐵律：回放的**過程**跑在資料庫副本上（正本零寫入）。**
    **唯一例外**：§10.9.11 要求「誤擋大於 0 → 候選狀態要變」——
    那個狀態變更寫在正本（副本上的狀態改動會跟著副本一起消失）。
    詳見 `DEVIATIONS.md` D98。
    候選守衛可能有「登記證據」之類的副作用；回放如果寫進正本，
    歷史交件就會被改動 → 回放結果不可信，而且正本已經髒了。
    所以**先把資料庫複製一份到暫存檔，全部回放在副本上跑**。

    回傳報告：`total`（總筆數）／`blocked`（會被擋的筆數）／
    `blocked_items`（交件編號／工單／階段／缺口代碼）／
    `approximate`（要不要標近似）／`approximate_reason`（為什麼是近似）。

    `stage` 給了就只回放那一棒的交件。
    """
    workdir = tempfile.mkdtemp(prefix="fbf-shadow-replay-")
    copy_path = os.path.join(workdir, "replay.db")
    copy_conn: Optional[sqlite3.Connection] = None
    try:
        copy_conn = sqlite3.connect(copy_path, isolation_level=None)
        copy_conn.row_factory = sqlite3.Row
        # **SQLite 的備份 API**：連 WAL 裡的資料一起帶走（只copy 主檔會漏）。
        conn.backup(copy_conn)
        report = _replay_on(copy_conn, guard_fn, stage)
        # **10.9.11：誤擋之後的處置寫在正本**——
        # 回放的**過程**仍然只跑在副本上（正本零寫入）；
        # 但「誤擋大於 0 → 候選狀態要變」是 10.9.11 要求的動作，
        # 寫在正本上（副本上的狀態改動會跟著副本一起消失）。
        _apply_false_positive(conn, report)
        return report
    finally:
        if copy_conn is not None:
            copy_conn.close()
        shutil.rmtree(workdir, ignore_errors=True)


def _apply_false_positive(conn: sqlite3.Connection,
                          report: Dict[str, Any]) -> None:
    """**誤擋之後候選狀態怎麼變**（2027-01-01 完整規劃 10.9.11）。

    **安全類候選不自動退回、不自動放行**：
    影子回放誤擋大於 0 → 停在 `validating`，
    進待人類清單（5.3 的等待裁決類）等**人裁示**；
    一般候選照既有流程退回 `candidate`（回去修守衛再來）。

    **沒有 `candidate_id` 的回放不動任何候選**（那不是候選守衛的回放）。
    """
    raw_id = report.get("candidate_id")
    if raw_id is None:
        return
    if not int(report.get("blocked") or 0):
        return
    row = conn.execute(
        "SELECT id, category, status FROM rule_candidates WHERE id = ?",
        (int(raw_id),)).fetchone()
    if row is None:
        return
    safety = str(row["category"] or "") == CANDIDATE_CATEGORY_SAFETY
    status = (CANDIDATE_STATUS_VALIDATING if safety
              else CANDIDATE_STATUS_CANDIDATE)
    with store.tx(conn):
        conn.execute(
            "UPDATE rule_candidates SET status = ?, updated_at = ? WHERE id = ?",
            (status, store.now(), int(row["id"])))
        store.journal(conn, "rule.shadow_false_positive", str(row["id"]),
                      detail={"status": status, "safety": safety,
                              "blocked": int(report.get("blocked") or 0),
                              "category": row["category"] or "",
                              "previous_status": row["status"] or ""})


def _replay_on(conn: sqlite3.Connection, guard_fn: GuardFn,
               stage: str) -> Dict[str, Any]:
    """**在副本上逐筆回放**（`shadow_replay` 的本體）。"""
    query = ("SELECT id, work_id, stage, payload FROM submissions"
             " WHERE status = 'applied'")
    params: List[Any] = []
    if stage:
        query += " AND stage = ?"
        params.append(stage)
    query += " ORDER BY id"
    rows = conn.execute(query, tuple(params)).fetchall()

    blocked_items: List[Dict[str, Any]] = []
    for row in rows:
        work = conn.execute("SELECT * FROM works WHERE id = ?",
                            (row["work_id"],)).fetchone()
        payload = _json_object(row["payload"])
        result = guard_fn(conn, dict(work) if work is not None else {}, payload)
        gaps = result[0] if isinstance(result, (tuple, list)) else result
        if isinstance(gaps, str):
            gap_list = [gaps]
        else:
            gap_list = [str(gap) for gap in (gaps or [])]
        if not gap_list:
            continue
        blocked_items.append({"submission_id": str(row["id"]),
                              "work_id": str(row["work_id"] or ""),
                              "stage": str(row["stage"] or ""),
                              "gaps": gap_list})

    # **近似與否由守衛自己宣告**（8.3a）：`needs_state` 為真就是近似。
    needs_state = bool(getattr(guard_fn, "needs_state", False))
    report: Dict[str, Any] = {
        "total": len(rows),
        "blocked": len(blocked_items),
        "blocked_items": blocked_items,
        "approximate": needs_state,
        "approximate_reason": (
            "這支守衛宣告 needs_state=True：它依賴工單的當下狀態，"
            "而回放用的是歷史交件 → 回放結果是近似值。"
            if needs_state else ""),
    }
    candidate_id = getattr(guard_fn, "candidate_id", None)
    if candidate_id is not None:
        report["candidate_id"] = candidate_id
    return report


def _json_object(raw: Any) -> Dict[str, Any]:
    """把一段 JSON 讀成物件（讀不出來回空物件）。"""
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return dict(value) if isinstance(value, dict) else {}


#: **復用工具的退場門檻**（8.8a 寫死）：連續 3 輪沒用到、而且建立超過 3 輪。
TOOL_RETIREMENT_MIN_ROUNDS = 3


def tool_retirement_candidates(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**復用工具退場候選**（2027-01-01 完整規劃 8.8a）。

    **判準寫死**：連續 **3** 輪 `use_count` 沒增加、而且建立超過 **3** 輪。

    - **「連續 3 輪沒增加」**＝最近一次使用（`last_used_at`）早於
      最近 3 輪的起點（或從來沒被用過）。
    - **「建立超過 3 輪」**＝工具建立之後又開過 3 輪以上。

    **退場只改狀態、不刪列**（判定由規則審查棒逐筆做）。
    """
    round_starts = [str(row["created_at"] or "") for row in conn.execute(
        "SELECT created_at FROM project_codes ORDER BY seq").fetchall()]
    if not round_starts:
        return []
    window_start = (round_starts[-3] if len(round_starts) >= 3
                    else round_starts[0])
    try:
        tools = conn.execute(
            "SELECT id, name, use_count, last_used_at, created_at"
            " FROM reusable_tools WHERE status = 'active' ORDER BY id").fetchall()
    except sqlite3.Error:
        return []
    out: List[Dict[str, Any]] = []
    for tool in tools:
        created = str(tool["created_at"] or "")
        age = sum(1 for start in round_starts if start and start >= created)
        if age <= TOOL_RETIREMENT_MIN_ROUNDS:
            continue
        last_used = str(tool["last_used_at"] or "")
        if last_used and last_used >= window_start:
            continue        # 最近 3 輪有被用過 → 不是退場候選
        out.append({"id": int(tool["id"]), "name": str(tool["name"] or ""),
                    "use_count": int(tool["use_count"] or 0),
                    "last_used_at": last_used, "created_at": created,
                    "rounds": age})
    return out


def retire_tool(conn: sqlite3.Connection, tool_id: int) -> bool:
    """**把一個復用工具標成退場**（8.8a）。

    **退場只改狀態、不刪列**——那列是歷史（當初誰登記的、用了幾次）。
    """
    with store.tx(conn):
        cur = conn.execute(
            "UPDATE reusable_tools SET status = 'retired', updated_at = ?"
            " WHERE id = ? AND status <> 'retired'",
            (store.now(), int(tool_id)))
        return bool(cur.rowcount)


# ---------------------------------------------------------------- 守衛退場（8.5a)

#: **靜態檢查規則的退場門檻**（9.4 寫死）：連續 **3** 輪 `trigger_count` 沒有新增。
LINT_RETIREMENT_MIN_ROUNDS = 3


def _lint_round_summary(conn: sqlite3.Connection, project_code: str) -> Dict[str, int]:
    """某一輪的規則觸發快照（`{rule_code: 次數}`）。"""
    raw = store.get_setting(conn, "lint_triggers_round:%s" % project_code, "")
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: Dict[str, int] = {}
    for key, value in data.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def lint_rule_retirement_candidates(conn: sqlite3.Connection) -> Dict[str, Any]:
    """**靜態檢查規則的退場候選**（2027-01-01 完整規劃 9.4）。

    **判準寫死**：`lint_rules` 的規則**連續 3 輪** `trigger_count` 沒有新增
    （那三輪的違規清單裡都沒有這條規則）→ 列為退場候選。

    **退場不是自動刪規則**：候選進 `rule_candidates`（`source='lint_rule'`），
    由規則審查棒判定、**人批准**後才動設定檔（9.4 的退場四步）。

    回傳 `{"candidates": [...], "rounds": [...], "note": "..."}`。
    """
    rounds = [str(row["code"]) for row in conn.execute(
        "SELECT code FROM project_codes ORDER BY seq DESC LIMIT ?",
        (LINT_RETIREMENT_MIN_ROUNDS,)).fetchall()]
    if len(rounds) < LINT_RETIREMENT_MIN_ROUNDS:
        return {"candidates": [], "rounds": rounds,
                "note": "輪次不足 %d 輪（目前 %d 輪），回空清單"
                        % (LINT_RETIREMENT_MIN_ROUNDS, len(rounds))}
    summaries = [_lint_round_summary(conn, code) for code in rounds]
    try:
        rows = conn.execute(
            "SELECT id, rule_code, tool, trigger_count FROM lint_rules"
            " WHERE status = 'active' ORDER BY id").fetchall()
    except sqlite3.Error:
        rows = []
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        code = str(row["rule_code"] or "")
        if not code:
            continue
        triggered = sum(int(summary.get(code) or 0) for summary in summaries)
        if triggered > 0:
            continue
        statement = ("靜態檢查規則 %s 連續 %d 輪零觸發（trigger_count=%s）——"
                     "建議退場（退場要人批准；退場後設定檔要移除該規則，"
                     "登記表標 retired 並附理由）"
                     % (code, LINT_RETIREMENT_MIN_ROUNDS,
                        int(row["trigger_count"] or 0)))
        candidate_id = _upsert_candidate(
            conn, source="lint_rule", statement=statement, evidence_refs=[],
            occurrences=0, work_count=0)
        candidates.append({"rule_code": code, "rule_id": str(row["id"]),
                           "tool": row["tool"] or "",
                           "trigger_count": int(row["trigger_count"] or 0),
                           "statement": statement, "candidate_id": candidate_id})
    return {"candidates": candidates, "rounds": rounds,
            "note": "退場要人批准，引擎不自動刪規則"}

def retirement_statement(gap_code: str) -> str:
    """**守衛退場候選的陳述形狀**（8.5a 寫死）。"""
    return "缺口代碼 %s 連續 3 輪零觸發，考慮降級或移除" % gap_code


def guard_retirement_candidates(conn: sqlite3.Connection) -> Dict[str, Any]:
    """**守衛退場候選**（8.5a）：連續 3 輪零觸發的缺口代碼。

    **門檻寫死**：最近 **3** 輪專案；**輪次不足 3 輪 → 回空清單並註明**
    （不准拿兩輪的資料下結論）。

    **全部缺口代碼**＝`workflow.GAP_HINTS` 的鍵——守衛是引擎認得的那些，
    不是只有這三輪碰過的那些。

    **退場不是自動刪守衛**：候選進 `rule_candidates`（`source='manual'`），
    由規則審查棒判定、人批准後才動程式。

    回傳 `{"candidates": [...], "rounds": [...], "note": "..."}`。
    """
    rounds = [str(row["code"]) for row in conn.execute(
        "SELECT code FROM project_codes ORDER BY seq DESC LIMIT ?",
        (RETIREMENT_MIN_ROUNDS,)).fetchall()]
    if len(rounds) < RETIREMENT_MIN_ROUNDS:
        return {"candidates": [], "rounds": rounds,
                "note": "輪次不足 %d 輪（目前 %d 輪），回空清單"
                        % (RETIREMENT_MIN_ROUNDS, len(rounds))}

    # 每一輪各觸發了哪些缺口代碼。
    per_round: List[set] = []
    for code in rounds:
        touched = set()
        for row in conn.execute(
                "SELECT gaps FROM rejection_log WHERE project_code = ?",
                (code,)).fetchall():
            for gap in json_list(row["gaps"]):
                touched.add(str(gap))
        per_round.append(touched)

    # **曾經觸發過的缺口代碼**＝這個專案**所有輪次**（含舊列）的退件紀錄裡出現過的代碼。
    #
    # **為什麼不取 `workflow.GAP_HINTS` 的全集**（D93）：
    # 「連續 3 輪零觸發」要拿「**曾經有用、現在沒用**」的守衛才算；
    # 從來沒觸發過的守衛也算「零觸發」→ 每次結案會多出近兩百筆候選，
    # 規則審查棒永遠判不完（席位被佔住、流程死結）。
    ever: Set[str] = set()
    for row in conn.execute("SELECT gaps FROM rejection_log").fetchall():
        for gap in json_list(row["gaps"]):
            ever.add(str(gap))
    if not ever:
        return {"candidates": [], "rounds": rounds,
                "note": "這個專案還沒有任何退件紀錄，沒有可退場的守衛"}

    candidates: List[Dict[str, Any]] = []
    for code in sorted(ever):
        if any(code in touched for touched in per_round):
            continue
        statement = retirement_statement(code)
        candidate_id = _upsert_candidate(
            conn, source="manual", statement=statement, evidence_refs=[],
            occurrences=0, work_count=0)
        candidates.append({"gap_code": code, "statement": statement,
                           "candidate_id": candidate_id})
    return {"candidates": candidates, "rounds": rounds,
            "note": "退場要人批准，引擎不自動刪守衛"}


# ---------------------------------------------------------------- 抽樣板（8.8c）

def template_statement(count: int) -> str:
    """**抽樣板候選的陳述形狀**（8.8c 寫死）。"""
    return "同型工單已做 %d 次，考慮抽樣板工單或復用工具" % count


def template_candidates(conn: sqlite3.Connection,
                        project_code: str) -> List[Dict[str, Any]]:
    """**同型抽樣板候選**（8.8c）：同型結案工單 ≥3 張 → 候選。

    **分組寫死**：工單種類 ＋ 標題前 10 字。
    **門檻寫死**：同組**結案**工單至少 3 張，且登記表無同名工具或樣板。

    回傳這次建立或更新的候選（清單）。
    """
    rows = conn.execute(
        "SELECT id, title, work_kind FROM works"
        " WHERE project_code = ? AND state = 'closed' ORDER BY id",
        (project_code,)).fetchall()
    groups: Dict[str, List[str]] = {}
    for row in rows:
        key = "%s|%s" % (row["work_kind"] or "feature", (row["title"] or "")[:10])
        groups.setdefault(key, []).append(str(row["id"]))

    try:
        tool_names = {str(row["name"] or "") for row in conn.execute(
            "SELECT name FROM reusable_tools").fetchall()}
    except sqlite3.Error:
        tool_names = set()

    out: List[Dict[str, Any]] = []
    for key, work_ids in sorted(groups.items()):
        if len(work_ids) < TEMPLATE_MIN_WORKS:
            continue
        keyword = key.split("|", 1)[1] if "|" in key else key
        # **登記表已有同名工具或樣板 → 不再抽**（已經有工具了）。
        if key in tool_names or keyword in tool_names:
            continue
        statement = "%s（%s）" % (template_statement(len(work_ids)), key)
        candidate_id = _upsert_candidate(
            conn, source="manual", statement=statement,
            evidence_refs=work_ids, occurrences=len(work_ids),
            work_count=len(work_ids))
        out.append({"group": key, "works": len(work_ids), "work_ids": work_ids,
                    "statement": statement, "candidate_id": candidate_id})
    return out


# ---------------------------------------------------------------- 退場（8.5b）

def retire_source_instructions(conn: sqlite3.Connection,
                               candidate_id: int) -> int:
    """**候選升級 → 來源經驗逐筆標 `retired`**（8.5b）。

    候選的 `evidence_refs` 記著來源經驗的編號（8.1c 聚合時記下來的）→
    逐筆把 `work_instructions.status` 設成 `'retired'`（退場的經驗不再投遞）。

    回退場的筆數。
    """
    row = candidate_by_id(conn, candidate_id)
    if row is None:
        return 0
    ids: List[int] = []
    for value in json_list(row["evidence_refs"]):
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    cursor = conn.execute(
        "UPDATE work_instructions SET status = 'retired' WHERE id IN (%s) AND status <> 'retired'" % marks,  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        tuple(ids))
    return int(cursor.rowcount or 0)


# ---------------------------------------------------------------- 決策草稿（8.3b）

def draft_decision_for_candidate(conn: sqlite3.Connection,
                                 candidate_id: int) -> Dict[str, Any]:
    """**決策紀錄草稿**（8.3b 第 5 步）——**回草稿，不直接落表**。

    人確認後才用 2.3b 的工具寫入 `decision_records`（不准自動落表：
    決策紀錄是人的文件，引擎只草擬）。

    **草稿內容寫死**：病根等於證據、裁決等於規則、驗證等於影子回放結果。
    """
    row = candidate_by_id(conn, candidate_id)
    if row is None:
        return {}
    draft = {
        "candidate_id": int(row["id"]),
        "title": str(row["statement"] or ""),
        "decision": "裁決等於規則",
        "reason": "病根等於證據",
        "verification": "驗證等於影子回放結果",
        "alternatives": [],
        "cost_to_reverse": "",
        "evidence_refs": json_list(row["evidence_refs"]),
        "strength_level": str(row["strength_level"] or ""),
        "note": "草稿：人確認後才用 2.3b 的工具寫入 decision_records。",
    }
    if str(row["strength_level"] or "") == "type_lint":
        # **9.4：判成靜態檢查級別 → 施工步驟寫死五步**（草稿要帶給施工的人）。
        draft["next_steps"] = [
            "先選現成規則（查檢查工具內建規則），有就啟用加自訂訊息說明，"
            "不准自己寫自訂規則。",
            "證明抓得到：來源錯誤片段必須報違規、修好的寫法必須零違規，"
            "兩條都寫成回歸測試。",
            "清全庫殘留：違規逐處判定（清掉或豁免附理由）。",
            "登記：寫入 lint_rules（來源工單與候選編號必填、錯誤訊息修法必填）。",
            "註解同步刪除：原本靠註解提醒的同件事，註解刪掉。",
        ]
    return draft
