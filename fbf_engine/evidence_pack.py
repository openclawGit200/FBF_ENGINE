"""**結案證據包**（2026-12-31 完整規劃 6.2a）。

**為什麼獨立成一個模組**：`engine.py` 已經八千多行，
把這二十幾項跨表查詢塞進去只會更難維護。

**這個模組回答什麼問題**：結案後那一棒（復盤）要產出建議，
但建議憑印象就會變成空話。所以引擎**先從資料庫把證據算出來**，
每一項有編號（E1、E2……）、有定義、有分母、有近似標記——
**建議必須引用編號**，沒有證據的建議守衛退回（見 6.3a）。

**兩條硬規則**：

1. **分母要寫清楚**。比率型指標沒有分母就是廢話。
   每個比率都附「分母是什麼」，分母小於 5 一律標「樣本不足，不下結論」。
2. **覆寫表要標近似**。`works`、`checks` 是覆寫式（只留最新狀態），
   用它們算出來的是**現況快照**，不是歷史總量——`approximate` 標真，
   `note` 寫「現況快照，非歷史總量」。用累積紀錄的（`rejection_log`、
   `submissions`、`results`）才是真歷史。

**分輪查詢慣例**：`project_code` 等於本輪代碼的列算本輪；
`project_code` 為空的舊列（升級前的資料）用時間區間切
（本輪 `project_codes.created_at` 到 `closed_at` 之間），
並在證據包標明「含時間區間推估的舊資料 N 筆」。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from . import rule_pipeline, store


#: **比例型指標的樣本門檻**（寫死）：分母小於這個數就不下結論。
#: 一輪專案可能只有幾張工單，比例沒有意義。
SAMPLE_FLOOR = 5

#: **樣本不足的標準說法**（每個比率型項目都會附上）。
SAMPLE_TOO_SMALL_NOTE = "樣本不足，不下結論"

#: **復用工具（E23）的樣本門檻**（8.8a 寫死）：本輪工單數小於 3 不下結論。
TOOL_SAMPLE_FLOOR = 3

#: **復用工具退場的門檻**（8.8a 寫死）：連續 3 輪沒增加、且建立超過 3 輪。
TOOL_RETIREMENT_MIN_ROUNDS = 3

#: **快照型項目的標準說明**（`works`／`checks` 是覆寫式，只留最新）。
SNAPSHOT_NOTE = "現況快照，非歷史總量"

#: **時間區間推估舊資料時的說明前綴**。
ESTIMATED_NOTE = "含時間區間推估的舊資料 %d 筆"

#: **分母的定義文字**——每個比率型項目都帶這句，避免「比率」變成廢話。
DENOMINATOR_DEFS: Dict[str, str] = {
    "E1": "分母是本輪退件總筆數；一筆退件多個缺口各計一次",
    "E2": "分母是本輪退件總筆數；一筆退件多個欄位各計一次",
    "E3": "分母是本輪退件總筆數",
    "E4": "分母是本輪交件總筆數（含被退、過期、未驗證）",
    "E5": "分母是本輪驗收條款總數",
    "E6": "分母是該層條款數；沒有結果的條款算未通過",
    "E8": "分母是本輪核准筆數",
    "E9": "分母是本輪工單數",
    "E10": "分母是本輪工單數",
    "E11": "分母是兩組各自的工單數",
    "E12": "分母是本輪問題單數",
    "E13": "分母是本輪工單數",
    "E14": "分母是本輪產出的經驗條數",
    "E15": "分母是本輪工單數",
    "E16": "分母是全部歷輪建議筆數（跨輪項目，不限本輪）",
    "E20": "分母是全部已升級守衛數",
    "E23": "分母是本輪工單數",
}


# ---------------------------------------------------------------- 分輪查詢

def _project_window(conn: sqlite3.Connection, project_code: str) -> Tuple[str, str]:
    """這一輪的時間區間（`project_codes.created_at` → `closed_at`）。

    給**舊資料**（`project_code` 為空）用時間區間切分輪。
    沒有 `closed_at`（還沒結案）就用空字串 → 代表到現在。
    """
    row = conn.execute(
        "SELECT created_at, closed_at FROM project_codes WHERE code = ?",
        (project_code,)).fetchone()
    if row is None:
        return "", ""
    return (row["created_at"] or ""), (row["closed_at"] or "")


def _rows_of_round(conn: sqlite3.Connection, table: str, project_code: str,
                   extra_where: str = "") -> List[sqlite3.Row]:
    """取某一輪的列：先按 `project_code`，再補上時間區間推估的舊列。

    **括號不能省**：`AND` 的優先度比 `OR` 高——
    寫成 `project_code IS NULL OR project_code = '' AND created_at >= ?`
    會變成「所有 NULL 的列」＋「空字串且在窗口內的列」，
    窗口**之外**的舊列會全部洩漏進本輪。
    """
    where = extra_where
    if where:
        where = " AND " + where
    exact = conn.execute(
        "SELECT * FROM %s WHERE project_code = ?%s" % (table, where),  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        (project_code,)).fetchall()

    start, end = _project_window(conn, project_code)
    estimated: List[sqlite3.Row] = []
    if start:
        clause = "(project_code IS NULL OR project_code = '') AND created_at >= ?"
        params: List[Any] = [start]
        if end:
            clause += " AND created_at <= ?"
            params.append(end)
        estimated = conn.execute(
            "SELECT * FROM %s WHERE %s%s" % (table, clause, where),  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            tuple(params)).fetchall()
    return list(exact) + list(estimated)


def _estimated_count(conn: sqlite3.Connection, table: str, project_code: str) -> int:
    """這一輪有多少筆是靠時間區間推估來的舊資料（`project_code` 為空）。"""
    start, end = _project_window(conn, project_code)
    if not start:
        return 0
    clause = "(project_code IS NULL OR project_code = '') AND created_at >= ?"
    params: List[Any] = [start]
    if end:
        clause += " AND created_at <= ?"
        params.append(end)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM %s WHERE %s" % (table, clause),  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        tuple(params)).fetchone()
    return int(row["n"]) if row else 0


def _json_list(raw: Any) -> List[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _json_dict(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _seconds_between(start: str, end: str) -> Optional[float]:
    """兩個時間字串相差幾秒。**解析不了就回 None**（不猜、不炸）。"""
    from datetime import datetime
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            begin = datetime.strptime(start, fmt)
            finish = datetime.strptime(end, fmt)
        except (TypeError, ValueError):
            continue
        return (finish - begin).total_seconds()
    return None


def _top_counts(counts: Dict[str, int], limit: int = 10) -> List[Dict[str, Any]]:
    """取前 N 名（同數量時照字典序，讓輸出穩定）。"""
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{"name": name, "count": count} for name, count in ordered[:limit]]


def _item(code: str, title: str, definition: str, value: Any,
          sample_size: int, approximate: bool, note: str = "") -> Dict[str, Any]:
    """組出證據包的一項。**形狀固定**（`id/title/definition/value/sample_size/
    approximate/note`），編號依序 E1、E2……不依數值大小重排。"""
    return {
        "id": code,
        "title": title,
        "definition": definition,
        "value": value,
        "sample_size": int(sample_size),
        "approximate": bool(approximate),
        "note": note,
    }


def _ratio_note(sample_size: int, extra: str = "") -> str:
    """比率型的標準註記：分母小於門檻就標樣本不足。"""
    parts: List[str] = []
    if sample_size < SAMPLE_FLOOR:
        parts.append(SAMPLE_TOO_SMALL_NOTE)
    if extra:
        parts.append(extra)
    return "；".join(parts)


# ---------------------------------------------------------------- 逐項查詢

def _e1_gap_distribution(conn, project_code) -> Dict[str, Any]:
    """E1 退件缺口分佈。"""
    rows = _rows_of_round(conn, "rejection_log", project_code)
    counts: Dict[str, int] = {}
    for row in rows:
        for gap in _json_list(row["gaps"]):
            counts[str(gap)] = counts.get(str(gap), 0) + 1
    total = len(rows)
    estimated = _estimated_count(conn, "rejection_log", project_code)
    note = _ratio_note(total, ESTIMATED_NOTE % estimated if estimated else "")
    return _item("E1", "退件缺口分佈", DENOMINATOR_DEFS["E1"],
                 _top_counts(counts), total, False, note)


def _e2_field_distribution(conn, project_code) -> Dict[str, Any]:
    """E2 退件欄位分佈。"""
    rows = _rows_of_round(conn, "rejection_log", project_code)
    counts: Dict[str, int] = {}
    for row in rows:
        for field in _json_list(row["fields"]):
            counts[str(field)] = counts.get(str(field), 0) + 1
    total = len(rows)
    estimated = _estimated_count(conn, "rejection_log", project_code)
    note = _ratio_note(total, ESTIMATED_NOTE % estimated if estimated else "")
    return _item("E2", "退件欄位分佈", DENOMINATOR_DEFS["E2"],
                 _top_counts(counts), total, False, note)


def _e3_by_stage_role(conn, project_code) -> Dict[str, Any]:
    """E3 退件按階段與角色。"""
    rows = _rows_of_round(conn, "rejection_log", project_code)
    by_stage: Dict[str, int] = {}
    by_role: Dict[str, int] = {}
    for row in rows:
        stage = str(row["stage"] or "未標")
        role = str(row["role"] or "未標")
        by_stage[stage] = by_stage.get(stage, 0) + 1
        by_role[role] = by_role.get(role, 0) + 1
    total = len(rows)
    estimated = _estimated_count(conn, "rejection_log", project_code)
    note = _ratio_note(total, ESTIMATED_NOTE % estimated if estimated else "")
    return _item("E3", "退件按階段與角色", DENOMINATOR_DEFS["E3"],
                 {"by_stage": _top_counts(by_stage), "by_role": _top_counts(by_role)},
                 total, False, note)


def _e4_first_pass_rate(conn, project_code) -> Dict[str, Any]:
    """E4 一次交件通過率。"""
    rows = _rows_of_round(conn, "submissions", project_code)
    by_status: Dict[str, int] = {}
    for row in rows:
        status = str(row["status"] or "未知")
        by_status[status] = by_status.get(status, 0) + 1
    total = len(rows)
    passed = by_status.get("applied", 0)
    value = (passed / total) if total else 0.0
    estimated = _estimated_count(conn, "submissions", project_code)
    note = _ratio_note(total, ESTIMATED_NOTE % estimated if estimated else "")
    return _item("E4", "一次交件通過率", DENOMINATOR_DEFS["E4"],
                 {"rate": value, "passed": passed, "by_status": by_status},
                 total, False, note)


def _round_works(conn, project_code) -> List[sqlite3.Row]:
    """本輪工單。**快照**（`works` 只留最新狀態）→ 呼叫端要標近似。"""
    return conn.execute(
        "SELECT * FROM works WHERE project_code = ?", (project_code,)).fetchall()


def _e5_layer_distribution(conn, project_code) -> Dict[str, Any]:
    """E5 驗收條款三層分佈。"""
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    counts: Dict[str, int] = {}
    total = 0
    if ids:
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT layer FROM checks WHERE work_id IN (%s)" % marks,  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            tuple(ids)).fetchall()
        for row in rows:
            layer = str(row["layer"] or "未標")
            counts[layer] = counts.get(layer, 0) + 1
            total += 1
    return _item("E5", "驗收條款三層分佈", DENOMINATOR_DEFS["E5"],
                 _top_counts(counts), total, True, SNAPSHOT_NOTE)


def _e6_pass_rate_by_layer(conn, project_code) -> Dict[str, Any]:
    """E6 驗收通過率按層（每層取每條條款最新一輪結果）。"""
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    if not ids:
        return _item("E6", "驗收通過率按層", DENOMINATOR_DEFS["E6"], [], 0, False,
                     "本輪沒有工單")
    marks = ",".join("?" for _ in ids)
    checks = conn.execute(
        "SELECT work_id, id, layer FROM checks WHERE work_id IN (%s)" % marks,  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        tuple(ids)).fetchall()
    latest: Dict[Tuple[str, str], str] = {}
    for row in conn.execute(
            "SELECT work_id, check_id, status, round FROM results"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            " WHERE work_id IN (%s) ORDER BY round ASC" % marks, tuple(ids)).fetchall():
        latest[(row["work_id"], row["check_id"])] = row["status"]
    per_layer: Dict[str, Dict[str, Any]] = {}
    for check in checks:
        layer = str(check["layer"] or "未標")
        bucket = per_layer.setdefault(layer, {"total": 0, "passed": 0, "no_result": 0})
        bucket["total"] += 1
        status = latest.get((check["work_id"], check["id"]))
        if status is None:
            bucket["no_result"] += 1
        elif status == "PASS":
            bucket["passed"] += 1
    value = []
    for layer in sorted(per_layer):
        bucket = per_layer[layer]
        rate = (bucket["passed"] / bucket["total"]) if bucket["total"] else 0.0
        value.append({"layer": layer, "rate": rate, "passed": bucket["passed"],
                      "total": bucket["total"], "no_result": bucket["no_result"]})
    smallest = min((b["total"] for b in per_layer.values()), default=0)
    return _item("E6", "驗收通過率按層", DENOMINATOR_DEFS["E6"], value,
                 smallest, False, _ratio_note(smallest))


def _e7_pending_manual(conn, project_code) -> Dict[str, Any]:
    """E7 待人測未結數。"""
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    rows = []
    if ids:
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT work_id, id, manual_needs, manual_how FROM checks"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            " WHERE work_id IN (%s) AND execution_kind = 'manual'" % marks,
            tuple(ids)).fetchall()
    value = [{"work_id": row["work_id"], "check_id": row["id"],
              "manual_needs": row["manual_needs"] or "",
              "manual_how": row["manual_how"] or ""} for row in rows]
    return _item("E7", "待人測未結數", "本輪 execution_kind='manual' 的條款逐筆列",
                 value, len(value), True, SNAPSHOT_NOTE)


def _e8_threshold_approvals(conn, project_code) -> Dict[str, Any]:
    """E8 門檻降級次數。"""
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    if not ids:
        return _item("E8", "門檻降級次數", DENOMINATOR_DEFS["E8"],
                     {"approved": 0, "used": 0}, 0, False, "本輪沒有工單")
    marks = ",".join("?" for _ in ids)
    row = conn.execute(
        "SELECT COUNT(*) AS n, SUM(CASE WHEN used_at IS NOT NULL AND used_at <> ''"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        " THEN 1 ELSE 0 END) AS used FROM threshold_approvals"
        " WHERE work_id IN (%s)" % marks, tuple(ids)).fetchone()
    approved = int(row["n"] or 0)
    used = int(row["used"] or 0)
    return _item("E8", "門檻降級次數", DENOMINATOR_DEFS["E8"],
                 {"approved": approved, "used": used}, approved, True, SNAPSHOT_NOTE)


def _e9_rework(conn, project_code) -> Dict[str, Any]:
    """E9 重工次數與類型。"""
    works = _round_works(conn, project_code)
    total_rework = 0
    by_type: Dict[str, int] = {}
    for row in works:
        count = int(row["rework_count"] or 0)
        total_rework += count
        kind = str(row["rework_type"] or "未標")
        by_type[kind] = by_type.get(kind, 0) + (1 if count else 0)
    return _item("E9", "重工次數與類型", DENOMINATOR_DEFS["E9"],
                 {"total_rework": total_rework, "by_type": _top_counts(by_type)},
                 len(works), True, SNAPSHOT_NOTE)


def _e10_superseded(conn, project_code) -> Dict[str, Any]:
    """E10 被取代與取消。"""
    works = _round_works(conn, project_code)
    superseded = 0
    cancelled = 0
    detail = []
    for row in works:
        raw = row["superseded_by"]
        if not raw:
            continue
        superseded += 1
        try:
            ids = json.loads(raw)
        except (TypeError, ValueError):
            ids = []
        ids = ids if isinstance(ids, list) else []
        if not ids:
            cancelled += 1
        detail.append({"work_id": row["id"], "reason": row["supersede_reason"] or "",
                       "replaced_by": ids})
    return _item("E10", "被取代與取消", DENOMINATOR_DEFS["E10"],
                 {"superseded": superseded, "cancelled": cancelled, "detail": detail},
                 len(works), True, SNAPSHOT_NOTE)


def _e11_selection_outcome(conn, project_code) -> Dict[str, Any]:
    """E11 選案比例與後果。

    **選案是「案號」不是 `solutions.id`**（見 `workflow.solution_selectors`）：
    `works.selection.solution_id` 填的是 "1"、"2"（或引擎自己的 `SOL-xxxxx`）。
    照既有寫入處的形狀解析——用 `workflow.solution_selectors` 對照，
    找到那一案再看它的 `priority`（`fastest`／`best`）。
    """
    from . import workflow as wf
    works = _round_works(conn, project_code)
    fastest = 0
    best = 0
    fastest_rework = 0
    best_rework = 0
    for row in works:
        selection = _json_dict(row["selection"])
        if not selection:
            continue
        selected = str(selection.get("solution_id") or "")
        if not selected:
            continue
        solutions = wf.current_solutions(conn, row["id"])
        selectors = wf.solution_selectors(solutions)
        index = selectors.get(selected)
        if index is None:
            continue
        priority = str(solutions[index].get("priority") or "")
        rework = int(row["rework_count"] or 0)
        if priority == "fastest":
            fastest += 1
            fastest_rework += rework
        elif priority == "best":
            best += 1
            best_rework += rework
    value = {
        "fastest": {"works": fastest, "rework_total": fastest_rework,
                    "rework_rate": (fastest_rework / fastest) if fastest else 0.0},
        "best": {"works": best, "rework_total": best_rework,
                 "rework_rate": (best_rework / best) if best else 0.0},
    }
    note = _ratio_note(min(fastest, best))
    return _item("E11", "選案比例與後果", DENOMINATOR_DEFS["E11"], value,
                 min(fastest, best), True, note)


def _e12_issues(conn, project_code) -> Dict[str, Any]:
    """E12 問題單。

    **退回次數用 `issues.return_count`**（既有欄位就是記這個的，
    不是 `version` 減一）。
    """
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    by_state: Dict[str, int] = {}
    returns = 0
    awaiting = 0
    if ids:
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT state, return_count, awaiting_human FROM issues WHERE work_id IN (%s)"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            % marks, tuple(ids)).fetchall()
        for row in rows:
            state = str(row["state"] or "未知")
            by_state[state] = by_state.get(state, 0) + 1
            returns += int(row["return_count"] or 0)
            if int(row["awaiting_human"] or 0):
                awaiting += 1
    value = {"by_state": by_state, "returns": returns, "awaiting_human": awaiting}
    return _item("E12", "問題單", DENOMINATOR_DEFS["E12"], value,
                 sum(by_state.values()), False, "")


#: **E13 停擺事件**的 `journal.op` 值（照現行程式碼的實際值，不猜）。
#:
#: 這三類是引擎實際會記的「停擺」事件：逾時重派、喚醒、等人裁決。
#: （清單由 `grep` 現行程式碼的 `journal(...)` 呼叫取得。）
STALL_OPS = (
    "task.stalled",              # 棒次停滯
    "health.problem",            # 健康檢查發現問題
    "work.awaiting_resolved",    # 等人裁決有結果
    "task.awaiting_decision",    # 等人裁決
    "wakeup.exhausted",          # 喚醒預算用完
    "wakeup.send",               # 喚醒
    "global_wake.request",       # 全域喚醒請求
    "global_wake.exhausted",     # 全域喚醒預算用完
    "dispatch.deferred",         # 派工延後
)


def _e13_stalls(conn, project_code) -> Dict[str, Any]:
    """E13 停擺（逾時重派、喚醒、等人裁決）。

    **`journal.op` 用現行程式碼的實際值**（見 `STALL_OPS`），不猜。
    """
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    if not ids:
        return _item("E13", "停擺", "本輪工單的停擺事件計數", [], 0, False,
                     "本輪沒有工單")
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT op, ts, target_id FROM journal WHERE target_id IN (%s)"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        " ORDER BY ts DESC" % marks, tuple(ids)).fetchall()
    counts: Dict[str, int] = {}
    events = []
    for row in rows:
        op = str(row["op"] or "")
        if op not in STALL_OPS:
            continue
        counts[op] = counts.get(op, 0) + 1
        events.append({"op": op, "ts": row["ts"], "target_id": row["target_id"]})
    return _item("E13", "停擺", "本輪工單的停擺事件計數",
                 {"counts": _top_counts(counts), "events": events[:10]},
                 len(works), False, "")


def _e14_instructions(conn, project_code) -> Dict[str, Any]:
    """E14 經驗提醒。

    **多一欄**（8.7a 的筆記複查）：本輪被投遞次數為零、而且建立超過 3 輪的
    經驗條數——這批要交規則審查棒逐筆判定保留或退場。
    """
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    stale = rule_pipeline.stale_notes(conn, project_code)
    if not ids:
        return _item("E14", "經驗提醒", DENOMINATOR_DEFS["E14"],
                     {"total": 0, "tags": [], "empty_tags": 0,
                      "stale_zero_delivery": len(stale),
                      "stale_note_ids": [note["id"] for note in stale]},
                     0, False, "本輪沒有工單")
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT tags FROM work_instructions WHERE work_id IN (%s)" % marks,  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        tuple(ids)).fetchall()
    counts: Dict[str, int] = {}
    empty = 0
    total = len(rows)
    for row in rows:
        tags = _json_list(row["tags"])
        if not tags:
            empty += 1
            continue
        for tag in tags:
            counts[str(tag)] = counts.get(str(tag), 0) + 1
    return _item("E14", "經驗提醒", DENOMINATOR_DEFS["E14"],
                 {"total": total, "tags": _top_counts(counts), "empty_tags": empty,
                  "stale_zero_delivery": len(stale),
                  "stale_note_ids": [note["id"] for note in stale]},
                 total, False, "")


def _e15_by_skill(conn, project_code) -> Dict[str, Any]:
    """E15 技能使用。"""
    works = _round_works(conn, project_code)
    ids = [row["id"] for row in works]
    rejections: Dict[str, int] = {}
    if ids:
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT target_id, COUNT(*) AS n FROM rejection_log"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            " WHERE target_kind = 'work' AND target_id IN (%s) GROUP BY target_id"
            % marks, tuple(ids)).fetchall()
        for row in rows:
            rejections[str(row["target_id"])] = int(row["n"] or 0)
    buckets: Dict[str, Dict[str, Any]] = {}
    for row in works:
        skill = str(row["skill"] or "（未指定）")
        bucket = buckets.setdefault(skill, {"works": 0, "rejections": 0, "rework": 0})
        bucket["works"] += 1
        bucket["rejections"] += rejections.get(row["id"], 0)
        if int(row["rework_count"] or 0):
            bucket["rework"] += 1
    value = [{"skill": name, **bucket} for name, bucket in sorted(buckets.items())]
    return _item("E15", "技能使用", DENOMINATOR_DEFS["E15"], value,
                 len(works), True, SNAPSHOT_NOTE)


def _e16_improvements(conn, project_code) -> Dict[str, Any]:
    """E16 歷輪建議處理狀態（跨輪項目，不限本輪）。

    **`status='rejected'` 的逐筆列**（7.3a：否決過的也要查得出來，
    防下一輪重提）。
    """
    tables = (("engine_improvements", "引擎改善", "target"),
              ("skill_improvements", "技能改善", "target"),
              ("new_skill_requests", "新技能需求", "name"))
    value: List[Dict[str, Any]] = []
    open_items: List[Dict[str, Any]] = []
    rejected_items: List[Dict[str, Any]] = []
    total = 0
    for table, label, subject_column in tables:
        rows = conn.execute(
            "SELECT id, review_id, %s AS subject, status, created_at FROM %s"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
            % (subject_column, table)).fetchall()
        by_status: Dict[str, int] = {}
        for row in rows:
            status = str(row["status"] or "open")
            by_status[status] = by_status.get(status, 0) + 1
            total += 1
            entry = {
                "id": "%s-%d" % (table, int(row["id"])),
                "table": table, "kind": label,
                "review_id": row["review_id"] or "",
                "target": row["subject"] or "",
                "created_at": row["created_at"] or "",
            }
            if status == "open":
                open_items.append(entry)
            elif status == "rejected":
                rejected_items.append(entry)
        value.append({"table": table, "kind": label, "by_status": by_status})
    return _item("E16", "歷輪建議處理狀態", DENOMINATOR_DEFS["E16"],
                 {"by_table": value, "open_items": open_items,
                  "rejected_items": rejected_items},
                 total, False, "")


def _e17_closure_stats(conn, project_code) -> Dict[str, Any]:
    """E17 結案統計（讀**本輪**已算好的 `project_reviews.closure_stats`）。"""
    row = conn.execute(
        "SELECT closure_stats FROM project_reviews WHERE id = ?",
        (project_code,)).fetchone()
    raw = row["closure_stats"] if row is not None else ""
    if not raw:
        return _item("E17", "結案統計", "直接讀出已算好的統計，原樣放入",
                     None, 0, False, "無")
    return _item("E17", "結案統計", "直接讀出已算好的統計，原樣放入",
                 _json_dict(raw), 1, False, "")


def _e18_guard_retirement(conn, project_code) -> Dict[str, Any]:
    """E18 守衛退場候選（8.5a）。

    **判斷邏輯只寫在 `rule_pipeline.guard_retirement_candidates` 一處**——
    這裡只負責把結果放進證據包（避免兩處各維護一份「什麼算零觸發」）。

    退場**不是自動刪守衛**：候選進 `rule_candidates`，
    由規則審查棒判定、人批准後才動程式。
    """
    result = rule_pipeline.guard_retirement_candidates(conn)
    candidates = result.get("candidates") or []
    rounds = result.get("rounds") or []
    note = str(result.get("note") or "")
    if not note:
        note = "退場要人批准，引擎不自動刪守衛"
    # **9.4：靜態檢查規則的退場候選**（連續 3 輪 `trigger_count` 沒有新增）。
    lint_result = rule_pipeline.lint_rule_retirement_candidates(conn)
    lint_candidates = lint_result.get("candidates") or []
    value = {"candidates": candidates, "rounds": rounds}
    if lint_candidates:
        value["lint_candidates"] = lint_candidates
    return _item("E18", "守衛退場候選",
                 "連續 3 輪零觸發的缺口代碼列為退場候選",
                 value, len(candidates) + len(lint_candidates), False, note)


def _e19_error_cleanup(conn, project_code) -> Dict[str, Any]:
    """E19 錯誤示例殘留。"""
    rows = conn.execute(
        "SELECT work_id, pattern, found_count, cleaned_count, kept_count,"
        " residual_count FROM error_cleanups WHERE project_code = ?"
        " ORDER BY id ASC", (project_code,)).fetchall()
    found = sum(int(r["found_count"] or 0) for r in rows)
    cleaned = sum(int(r["cleaned_count"] or 0) for r in rows)
    kept = sum(int(r["kept_count"] or 0) for r in rows)
    residual = sum(int(r["residual_count"] or 0) for r in rows)
    detail = [{"work_id": r["work_id"] or "", "pattern": r["pattern"] or "",
               "found": int(r["found_count"] or 0),
               "cleaned": int(r["cleaned_count"] or 0),
               "kept": int(r["kept_count"] or 0),
               "residual": int(r["residual_count"] or 0)} for r in rows]
    note = "殘留不等於零的逐筆列出" if residual else ""
    return _item("E19", "錯誤示例殘留",
                 "本輪清除紀錄的各項總和；殘留不等於零的逐筆列出",
                 {"found": found, "cleaned": cleaned, "kept": kept,
                  "residual": residual, "detail": detail},
                 len(rows), False, note)


def _lint_reports(conn, project_code) -> List[Tuple[str, Dict[str, Any]]]:
    """**這一輪與前兩輪的靜態檢查報告**（settings `lint_report:<代碼>`）。

    引擎跑完全庫檢查會把結果寫進設定（9.3 閘門 3）；
    證據包靠這裡讀到違規清單、豁免數與規則數。
    """
    codes: List[str] = []
    row = conn.execute("SELECT seq FROM project_codes WHERE code = ?",
                       (project_code,)).fetchone()
    if row is not None:
        prev = conn.execute(
            "SELECT code FROM project_codes WHERE seq < ? ORDER BY seq DESC LIMIT 2",
            (int(row["seq"]),)).fetchall()
        codes = [str(item["code"]) for item in prev] + [project_code]
    else:
        codes = [project_code]
    out: List[Tuple[str, Dict[str, Any]]] = []
    for code in codes:
        try:
            setting = conn.execute("SELECT value FROM settings WHERE key = ?",
                                   ("lint_report:%s" % code,)).fetchone()
        except sqlite3.Error:
            setting = None
        if setting is None or not str(setting["value"] or ""):
            continue
        try:
            data = json.loads(str(setting["value"]))
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            out.append((code, data))
    return out


def _waiver_abuse_warning(reports: List[Tuple[str, Dict[str, Any]]]) -> bool:
    """**豁免濫用警告**（9.3）：豁免總數連續 2 輪上升**且規則數未升**。

    連續上升的判法：這一輪比上一輪高；有更早一輪時，上一輪也要比更早一輪高
    （只看兩輪時，那一輪上升就算連續上升）。
    """
    if len(reports) < 2:
        return False
    current = reports[-1][1]
    previous = reports[-2][1]
    before = reports[-3][1] if len(reports) >= 3 else {}
    current_total = int(current.get("waiver_total") or 0)
    previous_total = int(previous.get("waiver_total") or 0)
    if current_total <= previous_total:
        return False
    if before:
        if previous_total <= int(before.get("waiver_total") or 0):
            return False
    # **規則數沒有長出來**才要警告——規則長出來就不是拿豁免取代規則。
    if int(current.get("rules") or 0) > int(previous.get("rules") or 0):
        return False
    return True


def _e20_rules(conn, project_code) -> Dict[str, Any]:
    """E20 永久規則數與觸發數。"""
    try:
        candidates = conn.execute(
            "SELECT id, statement, occurrences, work_count, status FROM rule_candidates"
            " WHERE status = 'promoted_guard'").fetchall()
    except sqlite3.Error:
        candidates = []
    triggered: Dict[str, int] = {}
    rows = conn.execute(
        "SELECT gaps FROM rejection_log WHERE created_at >= ?",
        (_project_window(conn, project_code)[0] or "",)).fetchall()
    for row in rows:
        for gap in _json_list(row["gaps"]):
            triggered[str(gap)] = triggered.get(str(gap), 0) + 1
    total = len(candidates)
    # **9.3 的擴充**：違規清單、豁免數、本輪新增豁免數、豁免濫用警告。
    value: Dict[str, Any] = {"promoted_guards": total,
                              "triggered": _top_counts(triggered)}
    note = ""
    reports = _lint_reports(conn, project_code)
    if reports:
        current = reports[-1][1]
        value["lint_violations"] = current.get("violations") or []
        value["lint_violation_count"] = int(current.get("violation_count") or 0)
        value["waiver_total"] = int(current.get("waiver_total") or 0)
        value["waiver_new"] = int(current.get("waiver_new") or 0)
        value["lint_rules"] = int(current.get("rules") or 0)
    if _waiver_abuse_warning(reports):
        note = "豁免濫用警告：豁免總數連續上升但規則數未升"
    return _item("E20", "永久規則數與觸發數",
                 DENOMINATOR_DEFS["E20"],
                 value, total, False, note)


def _e21_comments(conn, project_code) -> Dict[str, Any]:
    """E21 註解數變化。

    **`removed`＝本輪 `comment_removed_count` 總和**（6.2a 的定義），
    **夾在 0 以上**（註解變多的輪次不該算出負數）。

    **註解沉積警告**（8.6a）：連續 2 輪註解總數上升、而**永久規則數沒有上升**
    → `note` 加「註解沉積警告」。
    規則長出來了就不算沉積（註解變多是因為規則變多，那叫正常）。
    """
    rows = conn.execute(
        "SELECT comment_before, comment_after, comment_removed_count"
        " FROM error_cleanups WHERE project_code = ? ORDER BY id ASC",
        (project_code,)).fetchall()
    if not rows:
        return _item("E21", "註解數變化",
                     "本輪 comment_removed_count 總和、清除前後註解總數",
                     None, 0, False, "無")
    removed = max(sum(int(r["comment_removed_count"] or 0) for r in rows), 0)
    first_before = rows[0]["comment_before"]
    last_after = rows[-1]["comment_after"]
    return _item("E21", "註解數變化",
                 "本輪 comment_removed_count 總和、清除前後註解總數",
                 {"removed": removed, "before": first_before, "after": last_after},
                 len(rows), False, _comment_sedimentation_warning(conn, project_code))


def _comment_sedimentation_warning(conn: sqlite3.Connection,
                                   project_code: str) -> str:
    """**註解沉積警告**（8.6a）：連續 2 輪註解總數上升、永久規則數沒上升。

    **跨輪比較的兩條線**：
    - **註解總數**：每一輪的最後一筆清除紀錄的 `comment_after`。
    - **永久規則數**：`rule_candidates` 中 `status='promoted_guard'`、
      且落在那一輪時間區間裡的筆數（＝E20 的口徑）。

    **判定寫死**：連續 2 輪上升（本輪 > 上一輪，且上一輪 > 上上輪）
    且本輪的永久規則數沒有比上一輪多 → 警告。
    輪次不足三輪 → 不下結論（沒有「上一輪」可比）。
    """
    rounds = conn.execute(
        "SELECT code, seq, created_at, closed_at FROM project_codes"
        " ORDER BY seq").fetchall()
    index = -1
    for position, row in enumerate(rounds):
        if str(row["code"]) == project_code:
            index = position
            break
    if index < 2:
        return ""
    current, previous, before = rounds[index], rounds[index - 1], rounds[index - 2]
    totals = []
    for row in (current, previous, before):
        last = conn.execute(
            "SELECT comment_after FROM error_cleanups WHERE project_code = ?"
            " ORDER BY id ASC", (str(row["code"]),)).fetchall()
        if not last or last[-1]["comment_after"] is None:
            return ""
        totals.append(int(last[-1]["comment_after"] or 0))
    if not (totals[0] > totals[1] and totals[1] > totals[2]):
        return ""
    rules_now = _promoted_guards_in_round(conn, current)
    rules_before = _promoted_guards_in_round(conn, previous)
    if rules_now > rules_before:
        return ""
    return ("註解沉積警告：連續 2 輪註解總數上升（%d → %d），"
            "而永久規則數沒有上升（%d → %d）——註解在累積，"
            "但它們還沒變成規則。"
            % (totals[2], totals[1], rules_before, rules_now))


def _promoted_guards_in_round(conn: sqlite3.Connection,
                              round_row: sqlite3.Row) -> int:
    """**這一輪升級成永久守衛的筆數**（E20 的口徑：時間區間內的 `promoted_guard`）。"""
    start = str(round_row["created_at"] or "")
    end = str(round_row["closed_at"] or "")
    if not start:
        return 0
    if end:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM rule_candidates"
            " WHERE status = 'promoted_guard' AND created_at >= ? AND created_at <= ?",
            (start, end)).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM rule_candidates"
            " WHERE status = 'promoted_guard' AND created_at >= ?",
            (start,)).fetchone()
    return int(row["n"] or 0)


def _e22_duration_change(conn, project_code) -> Dict[str, Any]:
    """E22 同型工單耗時變化（工單種類加標題前 10 字分組）。

    耗時用**首張派工到結案交件**的時間差**近似**——含等人時間，
    樣本小於 3 只給原始次數不下結論。

    **各輪都列**：同一組在每一輪的工單數與平均耗時，
    才有辦法看出「變快還是變慢」。
    """
    works = conn.execute(
        "SELECT id, title, work_kind, project_code FROM works ORDER BY id").fetchall()
    groups: Dict[str, Dict[str, List[sqlite3.Row]]] = {}
    for row in works:
        key = "%s|%s" % (row["work_kind"] or "feature", (row["title"] or "")[:10])
        groups.setdefault(key, {}).setdefault(
            str(row["project_code"] or ""), []).append(row)

    value = []
    smallest = 0
    for key in sorted(groups):
        per_round = groups[key]
        rounds = []
        for code in sorted(per_round):
            items = per_round[code]
            durations = []
            for row in items:
                started = conn.execute(
                    "SELECT MIN(created_at) AS t FROM tasks"
                    " WHERE work_id = ? AND status <> 'cancelled'",
                    (row["id"],)).fetchone()
                closed = conn.execute(
                    "SELECT created_at FROM submissions WHERE work_id = ?"
                    " AND status = 'applied' ORDER BY id DESC LIMIT 1",
                    (row["id"],)).fetchone()
                if started is None or closed is None:
                    continue
                if not started["t"] or not closed["created_at"]:
                    continue
                delta = _seconds_between(started["t"], closed["created_at"])
                if delta is not None:
                    durations.append(delta)
            rounds.append({
                "project_code": code,
                "works": len(items),
                "measured": len(durations),
                "avg_duration": (sum(durations) / len(durations)) if durations else None,
            })
        total = sum(r["works"] for r in rounds)
        if smallest == 0 or total < smallest:
            smallest = total
        value.append({"group": key, "rounds": rounds, "works": total})
    return _item("E22", "同型工單耗時變化",
                 "工單種類加標題前 10 字分組；逐輪列工單數與平均耗時",
                 value, smallest, True,
                 "近似值，耗時含等人時間；" + _ratio_note(smallest))


def _e23_reusable_tools(conn, project_code) -> Dict[str, Any]:
    """E23 復用工具（登記數、已驗證數、復用命中率、**退場候選清單**）。

    **退場候選**（8.8a）：連續 3 輪 `use_count` 沒增加、而且建立超過 3 輪
    → 進這份清單，由規則審查棒逐筆判定保留或 `retired`（**只改狀態、不刪列**）。

    **復用命中率**＝本輪引用工具的工單數 ÷ 本輪工單數。
    **樣本小於 3 → 標「樣本不足」**（不下結論）。
    """
    works = _round_works(conn, project_code)
    total_works = len(works)
    sample_note = ""
    if total_works < TOOL_SAMPLE_FLOOR:
        sample_note = "；樣本不足，不下結論（本輪只有 %d 張工單）" % total_works
    note = SNAPSHOT_NOTE + sample_note
    try:
        tools = conn.execute(
            "SELECT id, name, verified, use_count, status, last_used_at,"
            " created_at FROM reusable_tools").fetchall()
    except sqlite3.Error:
        return _item("E23", "復用工具",
                     "登記工具數、已驗證數、復用命中率（引用工單數÷本輪工單數）",
                     None, total_works, False, "無" + sample_note)
    if not tools:
        return _item("E23", "復用工具",
                     "登記工具數、已驗證數、復用命中率（引用工單數÷本輪工單數）",
                     {"total": 0, "verified": 0, "hit_rate": 0.0, "referenced": 0,
                      "retirement_candidates": []},
                     total_works, False, "無" + sample_note)
    verified = sum(1 for t in tools if int(t["verified"] or 0))
    referenced = 0
    for row in works:
        raw = row["reused_tool_ids"] if "reused_tool_ids" in row.keys() else "[]"
        if _json_list(raw):
            referenced += 1
    hit_rate = (referenced / total_works) if total_works else 0.0
    retirement = _tool_retirement_candidates(conn, tools)
    return _item("E23", "復用工具",
                 "登記工具數、已驗證數、復用命中率（引用工單數÷本輪工單數）",
                 {"total": len(tools), "verified": verified,
                  "referenced": referenced, "hit_rate": hit_rate,
                  "retirement_candidates": retirement},
                 total_works, True, note)


def _tool_retirement_candidates(conn: sqlite3.Connection,
                                tools: List[sqlite3.Row]) -> List[Dict[str, Any]]:
    """**復用工具退場候選**（8.8a）。

    **判斷邏輯只寫在 `rule_pipeline.tool_retirement_candidates` 一處**——
    這裡只負責把結果放進證據包（避免兩處各維護一份「什麼算沒人用」）。

    **退場只改狀態、不刪列**（判定由規則審查棒逐筆做）。
    """
    return rule_pipeline.tool_retirement_candidates(conn)


#: 逐項查詢的**固定順序**（E1、E2……）——編號不依數值大小重排。
#:
#: 每一項標自己的編號與標題：`build_evidence_pack` 靠它組裝，
#: **查詢失敗時也保留原編號**（編號是引用守衛的依據，不能變成 "E?"）。
ITEM_SPECS: Tuple[Tuple[str, str, Any], ...] = (
    ("E1", "退件缺口分佈", _e1_gap_distribution),
    ("E2", "退件欄位分佈", _e2_field_distribution),
    ("E3", "退件按階段與角色", _e3_by_stage_role),
    ("E4", "一次交件通過率", _e4_first_pass_rate),
    ("E5", "驗收條款三層分佈", _e5_layer_distribution),
    ("E6", "驗收通過率按層", _e6_pass_rate_by_layer),
    ("E7", "待人測未結數", _e7_pending_manual),
    ("E8", "門檻降級次數", _e8_threshold_approvals),
    ("E9", "重工次數與類型", _e9_rework),
    ("E10", "被取代與取消", _e10_superseded),
    ("E11", "選案比例與後果", _e11_selection_outcome),
    ("E12", "問題單", _e12_issues),
    ("E13", "停擺", _e13_stalls),
    ("E14", "經驗提醒", _e14_instructions),
    ("E15", "技能使用", _e15_by_skill),
    ("E16", "歷輪建議處理狀態", _e16_improvements),
    ("E17", "結案統計", _e17_closure_stats),
    ("E18", "守衛退場候選", _e18_guard_retirement),
    ("E19", "錯誤示例殘留", _e19_error_cleanup),
    ("E20", "永久規則數與觸發數", _e20_rules),
    ("E21", "註解數變化", _e21_comments),
    ("E22", "同型工單耗時變化", _e22_duration_change),
    ("E23", "復用工具", _e23_reusable_tools),
)

#: 舊名保留（相容既有呼叫端）。
ITEM_BUILDERS = tuple(spec[2] for spec in ITEM_SPECS)


def _aggregate_rule_candidates(conn, project_code) -> None:
    """**聚合規則候選**（8.1b／8.1c）——觸發點：**結案證據包生成時**。

    **規格寫死**（8.1b）：不要另開排程，結案證據包生成時（6.2b 同一處）呼叫。

    **同型抽樣板**（8.8c）也在同一處呼叫——不要另開排程。

    **聚合壞掉不拖垮證據包**——證據包是給人看的，少一項比整包沒有了好。
    """
    try:
        rule_pipeline.aggregate_rejections(conn, project_code)
        rule_pipeline.aggregate_instructions(conn, project_code)
        rule_pipeline.template_candidates(conn, project_code)
    except Exception as exc:  # noqa: BLE001  # 理由：聚合失敗不拖垮證據包（少一項比整包沒有了好）
        store.journal(conn, "evidence_pack.aggregate_failed", project_code,
                      actor="engine", detail={"error": str(exc)})


def build_evidence_pack(conn: sqlite3.Connection, project_code: str) -> Dict[str, Any]:
    """**組出這一輪的證據包**。

    回傳 `{"project_code": ..., "items": [...]}`。
    每項形狀固定：`{"id", "title", "definition", "value", "sample_size",
    "approximate", "note"}`。

    **逐項查詢不因為某項出錯就整包失敗**——一項壞掉記成
    `value=None`、`note` 寫明錯誤，**編號照舊**（編號是引用守衛的依據，
    變成 "E?" 會讓合法的引用被誤判），其餘照常產出
    （證據包是給人看的，少一項比整包沒有了好）。

    **規則候選的聚合在這裡發生**（8.1b／8.1c）：退件與經驗的聚合
    跟證據包同一處呼叫，不另開排程。
    """
    _aggregate_rule_candidates(conn, project_code)
    items: List[Dict[str, Any]] = []
    for code, title, builder in ITEM_SPECS:
        try:
            items.append(builder(conn, project_code))
        except Exception as exc:  # noqa: BLE001  # 理由：單項失敗不拖垮整包
            items.append(_item(code, title, "本項查詢失敗", None, 0, True,
                               "本項查詢失敗：%s" % exc))
    return {"project_code": project_code, "items": items}


def pack_summary(pack: Dict[str, Any]) -> str:
    """證據包的**摘要表**（每項一行：編號、標題、數值、註記）。

    帶進提示詞的是這段摘要，不是整包 JSON。
    """
    lines: List[str] = []
    for item in pack.get("items", []):
        value = item.get("value")
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, ensure_ascii=False)
        elif value is None:
            rendered = "無"
        else:
            rendered = str(value)
        if len(rendered) > 120:
            rendered = rendered[:117] + "…"
        note = item.get("note") or ""
        lines.append("%s %s：%s%s" % (
            item.get("id", "?"), item.get("title", ""), rendered,
            ("（%s）" % note) if note else ""))
    return "\n".join(lines)


def pack_ids(pack: Dict[str, Any]) -> List[str]:
    """這份證據包裡**存在的編號**（6.3a 的引用守衛靠它比對）。"""
    return [str(item.get("id")) for item in pack.get("items", []) if item.get("id")]
