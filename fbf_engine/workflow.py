"""FBF ENGINE 的**流程層**：狀態機、交件契約、守衛、總判。

這一層是**規則的唯一一份宣告**（規格第 3 節、第 5 節）。
提示詞從這裡渲染（`prompts.py`），程式從這裡執行守衛，
**任何「提示詞說一套、程式驗另一套」的地方都是 bug**。

依據：`doc/spec-fbflow-v2-first-principles.md`
- 第 5 節：工單流程與交件契約
- 第 6 節：協調器、派工與重啟（計數器上限）
- 第 8 節：ISSUE、里程碑與人類出口

**這一層不知道 agent 怎麼連、也不知道怎麼派工。** 那是 `engine.py` 的事。
"""
from __future__ import annotations

#: 送進 session 的收尾規則（提示詞長度有 1,500 字硬上限 → 措要緊湊）。
SESSION_IDLE_RULE = "交件收到確認（含 RECEIPT-PENDING）或目前沒任務時，結束本輪回覆。禁止 sleep、定時工具、背景迴圈或輪詢 fbflow_status／fbflow_read 等派工；MCP 會定期送下一張工單或 ISSUE 的提示詞。"

#: **送進 session 的提示詞字元數硬上限**。
#:
#: 實測（2026-11-25）：派工 payload 中位 1,843 字元，八成是欄位的標準與範例。
#: 貼太多會擠爆對話上下文（WORKER 的 context 被壓縮 5 次），
#: 也讓「模型端內容被安全篩選擋下」更容易發生。
#:
#: **為什麼從 1,500 放寬到 2,200**（2026-11-26 使用者裁決：
#: 「1500 指的是字元數，那相當少，稍微放大一點也無所謂」）：
#: 1,500 是**中文字元**數——1,500 個中文字大約只有 2–3 個手機螢幕，
#: 要塞下「要交什麼＋怎麼交＋先前踩過的坑＋收尾規則」其實很緊，
#: 結果是每次加規則都得砍掉別人的內容（2026-11-26 為了塞進
#: 「引擎版本落後」提醒，連 adjudicate 棒的核心規則都被壓到不可讀）。
#: 2,200 字元仍是「一段對話裡的小段」量級，但留得下真正需要的資訊。
#:
#: **這個數字是預算，不是 aspiration**：`platform.build_dispatch_text`
#: 依它分配空間——核心段（這一棒要交什麼）優先，剩下的才分給
#: 先前經驗（WI）；**寧可少帶一條經驗，不可讓提示詞爆掉**。
PROMPT_LIMIT = 2200

#: **大檔加權估時表**（2026-12-02 live 實測回饋，PRJ-8BW3EJ）。
#:
#: **為什麼要有這張表**：在 MB 級、內容內聯的大檔裡加一小段程式，
#: 實際耗時會**遠超**「加幾行」的直覺。實測 W-013：
#: 估 10–15 分鐘（SOL-00039）→ 實際 build **544 分鐘**（36 倍），
#: 引擎以 `work_too_big` 報出來。
#:
#: → PLANNER 估時**看要動的檔案大小**，不是看要加幾行。
#: 這張表就是「大小 → 估時」的依據（**估時下限，不是上限**）。
#:
#: 欄位：`檔案大小上限（含）` → `估時下限（分鐘）`。
#: 實測依據：4MB 級檔案加 ~25 行 JS → 544 分鐘（取 1 小時級的下限保守值）。
FILE_SIZE_ESTIMATE_FLOOR: List[Tuple[str, int]] = [
    ("< 100 KB", 10),
    ("100 KB – 1 MB", 30),
    ("1 – 5 MB", 120),
    ("> 5 MB", 240),
]

#: **大檔估時提示**——寫進 PLANNER 的規則正本與派工提示詞。
#:
#: 這是**規則**（不是引擎算的數）：引擎不會替 PLANNER 決定怎麼拆，
#: 但它必須把「大小會放大估時」這件事講清楚，否則 PLANNER 會一直低估。
BIG_FILE_ESTIMATE_NOTE = (
    "**估時按大檔加權**（2026-12-02 live 實測）：在 MB 級、內容內聯的大檔裡加一小段程式，"
    "實際耗時會遠超「加幾行」的直覺——實測 4MB 級檔加 ~25 行 JS："
    "估 10–15 分鐘、實際 544 分鐘（36 倍）。"
    "→ 估時看**要動的檔案大小**（%s），不是看要加幾行；碰到大檔就把估時乘上去。"
) % "／".join("%s→%d 分" % (size, minutes)
              for size, minutes in FILE_SIZE_ESTIMATE_FLOOR)

# ------------------------------------------------------ 驗證邊界切三層

#: **驗證邊界的三層**（2026-12-02 DEC-022）。
#:
#: **為什麼要有這三層**：實測 W-010（3D 送件）——驗收條款寫
#: 「history 122.inputs.image 逐字一致」（**鏈路層**措辭），卻因為
#: 「不打 API 省時」用 mock 取證 → 實際只驗到「比對邏輯存在」，
#: 而**鏈路層沒有人負責** → 整單 8.5 小時、上線即壞。
#:
#: → 層級**不寫清楚**，就會出現「驗收 PASS 但上線即壞」的**責任真空**。
#:
#: **層級屬於需求（success_criterion 的一部分）**——
#: 在 GRILL 訪談時跟 USER 問清楚、隨需求凍結；
#: PLANNER 切單時**不得自行決定**（那是需求的，不是切單的細節）。
VALIDATION_LAYERS: Tuple[str, ...] = ("logic", "chain", "output")

#: 每層的人話名稱（寫進訊息與提示詞）。
LAYER_LABELS: Dict[str, str] = {
    "logic": "邏輯",
    "chain": "鏈路",
    "output": "產出",
}

#: 每層**該用什麼方式取證**（寫進提示詞與欄位說明）。
LAYER_EVIDENCE: Dict[str, str] = {
    "logic": "mock／monkeypatch／單元測試",
    "chain": "真打（端到端）",
    "output": "真打＋人工看",
}


def layer_names(layers: List[str]) -> str:
    """把層級清單寫成「邏輯（logic）／鏈路（chain）」。

    **中英都要給**：模型看到的是英文值（`logic`／`chain`／`output`），
    只給中文它不知道該填哪個字串 → 錯誤訊息要能直接照著改。
    """
    return "／".join("%s（%s）" % (LAYER_LABELS.get(l, l), l) for l in layers)

#: **鏈路層的措辭特徵**——成功條件裡含這些字樣的，**一定是鏈路層**。
#:
#: **為什麼要程式檢查字樣**：W-010 就是「條款是鏈路層、卻用 mock 取證」，
#: 而且是**人**看條款看不出來、靠事後才發現。→ 讓引擎在 GRILL 階段就擋。
#:
#: **字樣來源**：spec 的「history 真的回 X」「API 真的收到」「隊列真的有」
#: ＋ W-010 實際栽跟頭的措辭「history 122.inputs.image 逐字一致」。
#:
#: **誤判方向是安全的**：寧可多問一次，也不要放行一條沒人負責的鏈路條款。
CHAIN_MARKERS: Tuple[str, ...] = (
    "history 真的回", "history 真的", "history 122", "history",
    "inputs.image", "逐字一致",
    "API 真的收到", "API 真的", "隊列真的有", "隊列真的",
    "上游真的收", "下游真的執行", "真的送達", "真的跑到",
)

#: **mock 取證的措辭特徵**——鏈路層的條款**不得**用這些取證。
MOCK_MARKERS: Tuple[str, ...] = (
    "mock", "monkeypatch", "fake", "stub", "假資料", "模擬", "改寫回傳",
)

#: **「要人給的關鍵資料」的措辭特徵**（2026-12-25 DEC-058）。
#:
#: 命中不代表「這條一定要人測」——它只代表**引擎要問一句**：
#: 這條是不是要人給真實資源（信箱／SMTP 帳號／API 金鑰／使用者的端點…）？
#: 命中卻沒在 `needs_user` 明說 → 擋下來要它講清楚。
#:
#: **措辭要精準**：像「使用者不會誤以為系統故障」這種句子不該命中
#: （裡面有「使用者」但沒有「使用者提供」）。所以不比對單字，比對**片語**。
REAL_RESOURCE_MARKERS: Tuple[str, ...] = (
    "使用者提供", "由使用者提供", "使用者已提供", "使用者給", "待使用者",
    "需使用者", "要使用者", "使用者端點", "用戶端點", "使用者測試資料",
    "真人提供", "人工提供",
    "真實信箱", "真實收件", "真實帳號", "真實密碼", "真實金鑰", "真實 token",
    "api 金鑰", "金鑰", "smtp 帳號", "smtp 密碼", "smtp 帳密",
    "需要填寫資料", "要填資料才能測", "需要提供資料",
)

#: 層級欄位的缺口代碼（新增於 DEC-022）。
GAP_LAYER_MISSING = "layer.missing"
GAP_LAYER_INVALID = "layer.invalid"
GAP_LAYER_NOT_DECLARED = "layer.not_declared"
GAP_LAYER_CONFLICT = "layer.conflict"
GAP_LAYER_UNCOVERED = "layer.uncovered"
GAP_LAYER_OWNERSHIP_MISSING = "layer.ownership_missing"
GAP_CHECK_LAYER_MISSING = "check.layer_missing"
GAP_CHECK_LAYER_NOT_IN_WORK = "check.layer_not_in_work"
GAP_CHECK_CHAIN_MOCKED = "check.chain_mocked"

#: **宣告要人給的關鍵資料，卻宣告成引擎在開發流程要跑的條款**（DEC-058）。
GAP_CHECK_NEEDS_USER_WITH_TEST = "check.needs_user_with_test"
#: **看起來要人給的真實資源，卻沒明說要不要**（DEC-058）。
GAP_CHECK_NEEDS_USER_UNDECLARED = "check.needs_user_undeclared"

#: **要人資料的條款沒掛手工準備票**（2025-12-31 完整規劃 5.1a）。
#:
#: `needs_user` 只寫「要人給什麼」→ 沒有票可追、給了沒人跑。
#: → 這條條款必須引用一張**手工準備票**（`type='task'`），
#: 資料到齊後走補驗棒（5.4c）。
GAP_CHECK_INPUT_TICKET_MISSING = "check.input_ticket_missing"

#: **規則審查判升級缺反例或缺信心**（2027-01-01 完整規劃 10.9.11 守衛代碼一）。
#:
#: 規則是從錯誤長出來的，但**規則也會誤擋**。
#: 沒有反例的規則不知道自己會擋掉什麼；沒有信心的規則不知道自己有多確定。
GAP_RULE_COUNTEREXAMPLE_MISSING = "rule.counterexample_missing"

#: **安全類候選升級沒有人裁示**（2027-01-01 完整規劃 10.9.11 守衛代碼二）。
#:
#: 安全類（權限、刪除、對外發送、付款、憑證）**不自動跳過任何一段**：
#: 信心再高也不豁免，必須有人裁示（`human_override=1`）才准升級。
GAP_RULE_SAFETY_NEEDS_HUMAN = "rule.safety_needs_human"

#: **要人拍板的條款缺決策文件**（2027-01-01 完整規劃 10.9.12）。
GAP_HUMAN_DOC_MISSING = "human_doc.missing"

#: **決策文件超出字數預算**（2027-01-01 完整規劃 10.9.12）。
GAP_HUMAN_DOC_OVER_BUDGET = "human_doc.over_budget"

#: **假資料宣告面**（2025-12-31 完整規劃 5.2a／5.2b）。
GAP_CHECK_FIXTURE_UNDECLARED = "check.fixture_undeclared"
GAP_CHECK_FIXTURE_SOURCE_MISSING = "check.fixture_source_missing"
GAP_CHECK_CHAIN_FIXTURE_FORBIDDEN = "check.chain_fixture_forbidden"
GAP_CHECK_FIXTURE_BOUNDARY_UNDECLARED = "check.fixture_boundary_undeclared"

#: **投放路徑不合法**（2025-12-31 完整規劃 5.4a）。
GAP_TICKET_INPUT_PATH_INVALID = "ticket.input_path_invalid"

#: **假資料的兩種宣告**（規格 5.2a 寫死）：
#: - `synthetic`＝自製假資料；- `sample`＝去識別化真實樣本。
FIXTURE_KINDS: Tuple[str, ...] = ("synthetic", "sample")

#: **鏈路層**（`VALIDATION_LAYERS` 裡的那一層）——**鏈路層不准用假資料**。
CHAIN_LAYER = "chain"

#: **必須宣告假資料的層**（邏輯層／產出層）。
#:
#: **從 `VALIDATION_LAYERS` 推導**（不另外寫死字串）→ 層名改了這裡跟著改。
FIXTURE_DECLARED_LAYERS: Tuple[str, ...] = tuple(
    layer for layer in VALIDATION_LAYERS if layer != CHAIN_LAYER)


def normalize_layers(value: Any) -> List[str]:
    """把層級輸入整理成**合法、去重、穩定順序**的清單。

    **只保留 `VALIDATION_LAYERS` 裡的合法值**——非法值直接丟掉，
    但呼叫端要判斷「有沒有被丟掉」→ 用 `layer_input_problem()` 報錯。
    """
    if value is None:
        return []
    if isinstance(value, str):
        raw = [part.strip() for part in re.split(r"[,，、\s]+", value) if part.strip()]
    elif isinstance(value, (list, tuple, set)):
        raw = [str(part).strip() for part in value if str(part).strip()]
    else:
        raw = [str(value).strip()]
    valid = [layer for layer in VALIDATION_LAYERS if layer in raw]
    return valid


def layer_input_problem(value: Any) -> Optional[str]:
    """層級輸入有沒有非法值／是否為空 → 回一句人話的問題（沒有問題回 None）。"""
    if value is None:
        return ("沒宣告驗證層級——需求要驗到哪一層（%s）必須寫清楚。"
                % layer_names(list(VALIDATION_LAYERS)))
    if isinstance(value, str):
        raw = [part.strip() for part in re.split(r"[,，、\s]+", value) if part.strip()]
    elif isinstance(value, (list, tuple, set)):
        raw = [str(part).strip() for part in value if str(part).strip()]
    else:
        raw = [str(value).strip()]
    if not raw:
        return ("沒宣告驗證層級——需求要驗到哪一層（%s）必須寫清楚。"
                % layer_names(list(VALIDATION_LAYERS)))
    bad = [item for item in raw if item not in VALIDATION_LAYERS]
    if bad:
        return ("驗證層級 %s 不合法——只有 %s 三層（值：%s）。"
                % ("、".join(bad),
                   layer_names(list(VALIDATION_LAYERS)),
                   "／".join(VALIDATION_LAYERS)))
    return None


def criterion_layer_conflict(criterion: str, layers: List[str]) -> Optional[str]:
    """**成功條件的措辭跟宣告的層級打架嗎** → 有就打回。

    **這是 W-010 的裂縫的程式版**：條款寫「history 真的回 X」（鏈路層），
    卻只宣告邏輯層 → 這條需求**根本不可能被真實驗收**。

    回 None 表示沒衝突。
    """
    text = (criterion or "").lower()
    if not text:
        return None
    hit = [marker for marker in CHAIN_MARKERS if marker.lower() in text]
    if hit and "chain" not in layers:
        return ("成功條件含鏈路層字樣（%s）→ 必須宣告 **chain（鏈路）** 層；"
                "mock 驗不了鏈路，宣告邏輯層等於宣告「這條沒人負責」。"
                % "、".join(hit))
    return None


def check_layer_problem(check_layer: str, work_layers: List[str],
                        method: str) -> Optional[Tuple[str, str]]:
    """**一條 check 的層級有沒有問題** → 有就回 `(缺口代碼, 訊息)`（沒有回 None）。

    三種問題：
    1. 沒標層級 → 不知道這條驗哪一層。
    2. 標的層不在這張單宣告的層裡 → 這條驗了不歸屬的東西。
    3. 標了鏈路層卻用 mock 取證 → **正是 W-010 的裂縫**。
    """
    layer = (check_layer or "").strip()
    if not layer:
        return (GAP_CHECK_LAYER_MISSING,
                "這條 check 沒標驗證層級——要標 %s 哪一層。"
                % layer_names(list(VALIDATION_LAYERS)))
    if layer not in VALIDATION_LAYERS:
        return (GAP_LAYER_INVALID,
                "驗證層級 %s 不合法——只有 %s 三層。"
                % (layer, layer_names(list(VALIDATION_LAYERS))))
    if work_layers and layer not in work_layers:
        return (GAP_CHECK_LAYER_NOT_IN_WORK,
                "這條 check 標 %s（%s）層，但這張單只宣告驗 %s 層——"
                "驗了不歸屬的東西，等於沒人負責。"
                % (layer, LAYER_LABELS.get(layer, layer),
                   layer_names(work_layers)))
    if layer == "chain":
        low = (method or "").lower()
        hit = [marker for marker in MOCK_MARKERS if marker.lower() in low]
        if hit:
            return (GAP_CHECK_CHAIN_MOCKED,
                    "這條 check 是**鏈路層**（%s）卻用 mock 取證（%s）——"
                    "mock 只能驗「比對程式碼存在」，驗不了鏈路。"
                    "（這就是 W-010 栽的坑：鏈路層沒人負責、驗收 PASS 但上線即壞。）"
                    % ("、".join(hit), method))
    return None


#: **三層規則的提示詞版本**（寫進 PLANNER 的規則正本與派工提示詞）。
#:
#: **程式能擋的，程式就擋**（見 `check_layer_problem`／`criterion_layer_conflict`）；
#: 這段提示詞負責的是**程式擋不住的部分**——問清楚、分派乾淨。
VALIDATION_LAYER_NOTE = (
    "**驗證邊界三層**：邏輯（分支與防護正確，mock 可驗）／"
    "鏈路（上下游真的動，必須真打）／產出（真產出＋人工看）。"
    "含「history 真的回 X」「API 真的收到」的是鏈路層，mock 驗不了。"
    "層級**屬於需求**（GRILL 問清楚、隨需求凍結）；"
    "切單時逐條標層級＋取證方式，不自己猜。"
)

import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import time
import tokenize
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import project, store

#: **事前驗尸要倒推幾個死因**（2026-12-12 DEC-031）。
#:
#: 數量是使用者指定的：**3 個**。多於三個會失焦（訪談變成發散），
#: 少於三個就不是「毫不留情地倒推」。
PREMORTEM_CAUSES = 3

#: 事前驗尸這段提示詞（程式擋得住的部分之外的規則）。
PREMORTEM_NOTE = (
    "**事前驗尸（Pre-mortem）**：先假設這個需求**六個月後彻底失敗**，"
    "毫不留情地倒推**最致命的 %d 個死因**，再跟人討論出解決這些死因的對策。"
    "%d 個死因每一個都要對應到**一條要問人的問題**或**一條成功條件**——"
    "對策不能只是「注意一下」。"
    % (PREMORTEM_CAUSES, PREMORTEM_CAUSES)
)


def normalize_premortem(value: Any) -> List[Dict[str, str]]:
    """把事前驗尸輸入整理成 `[{"cause": …, "mitigation": …}, …]`。

    接受兩種形狀（同一件事的兩種講法）：

    - `[{"cause": "死因", "mitigation": "對策"}, …]`（MCP 工具用這個）
    - `["死因=對策", …]`（人機共用同一種講法，CLI 與對話用這個）

    **不合法的不丟掉**——要讓呼叫端知道有東西被丟了
    → 錯在哪一句由 `premortem_problem()` 說。
    """
    if value is None:
        return []
    if isinstance(value, str):
        raw = [part for part in re.split(r"[\n;；]+", value) if part.strip()]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = [value]
    items: List[Dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, dict):
            cause = str(entry.get("cause") or "").strip()
            mitigation = str(entry.get("mitigation") or "").strip()
        else:
            text = str(entry or "").strip()
            if "=" in text:
                cause, _, mitigation = text.partition("=")
                cause, mitigation = cause.strip(), mitigation.strip()
            else:
                cause, mitigation = text, ""
        items.append({"cause": cause, "mitigation": mitigation})
    return items


def premortem_problem(value: Any) -> Optional[str]:
    """事前驗尸有沒有問題 → 回一句人話的問題（沒問題回 None）。

    **規則只有三條**：剛好 PREMORTEM_CAUSES 筆、每筆有死因、每筆有對策。
    """
    items = normalize_premortem(value)
    if not items:
        return ("沒做事前驗尸——需求要倒推**最致命的 %d 個死因**"
                "（每個死因都要有對策）才能確認。" % PREMORTEM_CAUSES)
    if len(items) != PREMORTEM_CAUSES:
        return ("事前驗尸必須**剛好 %d 個**死因（現在 %d 個）——"
                "多於三個會失焦，少於三個就不是倒推。"
                % (PREMORTEM_CAUSES, len(items)))
    for index, item in enumerate(items, 1):
        if not item["cause"]:
            return "第 %d 個死因是空白——寫下『什麼事會讓這整件事歸零』。" % index
        if not item["mitigation"]:
            return ("第 %d 個死因（%s）還沒有對策——"
                    "對策要能寫進需求或成為要問人的問題。"
                    % (index, item["cause"][:30]))
    return None


def premortem_stored_problem(raw: Any) -> Optional[str]:
    """**已存進正本的事前驗尸**夠不夠 → 確認需求前用它擋。

    讀的是欄位裡的字串（JSON）；壞掉就當沒做。
    """
    text = raw if isinstance(raw, str) else ""
    try:
        items = json.loads(text or "[]")
    except (ValueError, TypeError):
        return "事前驗尸欄位壞掉（不是合法的 JSON）——請重填。"
    return premortem_problem(items)

# ---------------------------------------------------------------- 狀態

#: 工單九狀態。順序即流程順序；`rework_design`／`rework_build` 是退回支線。
BACKLOG = "backlog"
DESIGN = "design"
ACCEPTANCE_DESIGN = "acceptance_design"
BUILD = "build"
VERIFY = "verify"
ADJUDICATE = "adjudicate"
REWORK_DESIGN = "rework_design"
REWORK_ACCEPTANCE_DESIGN = "rework_acceptance_design"
REWORK_BUILD = "rework_build"
CLOSED = "closed"

#: 專案啟動前的需求釐清任務階段（**不是工單九狀態之一**——
#: 與 `milestone_review` 同型：有 task、無 work）。人確認需求後就關掉。
STAGE_GRILL = "grill"

#: 四段啟動的第 4 段：人類同意後、生成工單前，提示 PLANNER 分解並建工單。
#: 也是 task-only（不在九狀態）；第一張工單一建出來就收掉。
STAGE_DECOMPOSE = "decompose"

#: **競賽式選型（design arena）**（2026-12-31 完整規劃 10.7d／10.7e）。
#:
#: 也是 task-only（跟 GRILL／DECOMPOSE 同型）：有 task、沒有 work。
#: `stage='arena_candidate'` 是三名候選各自提案的棒；`stage='arena_judge'`
#: 是依事先定死的標準評分的那一棒。
#:
#: **派工形狀**：這兩種派工的 `tasks.dispatch_shape` 一律是 `arena`
#: （競賽形狀）——回傳缺版本或方法整份丟棄（見 `check_arena_return`）。
STAGE_ARENA_CANDIDATE = "arena_candidate"
STAGE_ARENA_JUDGE = "arena_judge"

#: **競賽的三名候選取向**（10.7d 寫死，依序對應候選序號 0／1／2）。
#:
#: 候選彼此可以同模型（靠取向分工）——但**三份不准寫成同一案**。
ARENA_ORIENTATIONS = ("最小改動", "結構最乾淨", "風險最低")

#: **競賽的候選數**（10.7d 寫死 3，不准增減、不做成參數）。
ARENA_CANDIDATE_COUNT = 3

#: **競賽的評分標準筆數**（10.7c 寫死：3 至 5 筆，權重加總 100）。
ARENA_CRITERIA_MIN = 3
ARENA_CRITERIA_MAX = 5
ARENA_CRITERIA_WEIGHT_TOTAL = 100

#: **競賽的嫁接項筆數**（10.7e 寫死：1 至 2 筆）。
ARENA_GRAFT_MIN = 1
ARENA_GRAFT_MAX = 2

#: **分歧門檻**（10.7e 寫死：最高分減最低分 **大於或等於** 40 分 → 分歧）。
ARENA_DIVERGENCE_SPREAD = 40

#: **不可逆種類**（10.7b 寫死：`irreversible_kind` 只能是空字串或這三種之一）。
ARENA_IRREVERSIBLE_KINDS = ("data_structure", "external_interface",
                             "deletion_path")

#: **設計決策回報**（2026-12-29 使用者指示）：GRILL ME 完成之後、拆單之前的**一關**。
#:
#: 也是 task-only（跟 GRILL／DECOMPOSE 同型）：有 task、沒有 work。
#:
#: **為什麼要有這一關**：使用者要的是「**我提示詞裡沒提到的品味與設計決策**」——
#: 那是只有 PLANNER 在訪談過程中才看得到、而需求草稿不會記的東西。
#: 沒有這一關，那些決策就隨著訪談結束消失在對話裡，沒有人看過。
#:
#: **順序是規則的一部分**：這一關完成，才派 DECOMPOSE。
STAGE_DESIGN_NOTES = "design_notes"

#: **產能諮詢**（2026-12-04 DEC-025）：席位閒著、待做的單全卡在前置依賴 →
#: 引擎派一棒給 PLANNER，**讓它去問人**「要不要多開席位」。
#: 也是 task-only（不對應任何工單）；人回覆後就收掉。
STAGE_CAPACITY = "capacity"

#: 里程碑狀態
MS_OPEN = "open"
MS_REVIEWING = "reviewing"
MS_DONE = "done"

#: ISSUE 五狀態
ISSUE_RAISED = "raised"
ISSUE_DESIGNING = "designing"
ISSUE_HANDLING = "handling"
ISSUE_BUILDING = "building"
ISSUE_ADJUDICATING = "adjudicating"
ISSUE_CLOSED = "closed"

#: 驗收結果狀態
PASS = "PASS"  # noqa: S105  # 理由：這是狀態字串或環境變數名，不是密碼
FAIL = "FAIL"
PARTIAL = "PARTIAL"
NOT_RUN = "NOT_RUN"
RESULT_STATUSES = (PASS, FAIL, PARTIAL, NOT_RUN)

#: 驗收方式的執行種類：
#: - `test`   必須真的跑案例；
#: - `review` 是文件／人工檢視（0 案例可以，但要有審閱紀錄）；
#: - `manual` 是**待人測**——需要真實資源（信箱／SMTP 帳號／API 金鑰…）才能驗，
#:   **開發流程不判定**，功能完成後由人來測（2026-12-24 DEC-053 使用者裁決）。
#:
#: **為什麼要第三種**：`test` 與 `review` 都要求「在開發過程中取得證據」。
#: 需要真實憑据的驗收（真實收信匣、真實 SMTP 帳號、真實 API 金鑰）
#: 在開發過程中根本跑不成 → 寫成 check 就會在 verify 報錯、把流程逼停。
#: → 這類條款改宣告成 `manual`，引擎把它列進**待人測清單**，不擋流程。
EXEC_TEST = "test"
EXEC_REVIEW = "review"
EXEC_MANUAL = "manual"
EXEC_KINDS = (EXEC_TEST, EXEC_REVIEW, EXEC_MANUAL)

#: 退回類型（adjudicate 階段 PLANNER 填）。
#: **不可與階段常數同名**：`REWORK_BUILD` 已是階段 `rework_build`，
#: 這裡若再用同名常數，`WORK_STATES` 的鍵會被蓋成中文（實測 bug）。
REWORK_TYPE_BUILD = "施工錯"
REWORK_TYPE_ACCEPTANCE = "驗收錯"
REWORK_TYPE_SOLUTION = "解法錯"
REWORK_TYPES = (REWORK_TYPE_BUILD, REWORK_TYPE_ACCEPTANCE, REWORK_TYPE_SOLUTION)

#: 英文別名 → 正本中文值。**派工提示與守衛都要能接受**——
#: 實測：提示的「標準」欄位寫英文（build／acceptance／solution）、
#: 「範例」也寫 build，角色照著填就會被守衛擋（7 次退件）。
#: 兩邊都要收，英文填法正規化成中文再存。
REWORK_TYPE_ALIASES = {
    "build": REWORK_TYPE_BUILD,
    "acceptance": REWORK_TYPE_ACCEPTANCE,
    "solution": REWORK_TYPE_SOLUTION,
}

#: 重新檢討的診斷（重工達上限後必填）
DIAGNOSES = ("work", "acceptance", "solution", "scope", "resource")

#: 重新檢討的處置
REMEDY_HALT = "halt"
REMEDY_REVISE = "revise"

#: 里程碑檢視的三個選項（規格第 8 節：PLANNER **只可**選這些）
MS_CONTINUE = "continue"
MS_ADD_WORK = "add_work"
MS_AWAIT_HUMAN = "await_human"
MS_REVIEW_ACTIONS = (MS_CONTINUE, MS_ADD_WORK, MS_AWAIT_HUMAN)

#: **專案結案檢視**的階段名（task-only：有 task、沒有 work）。
#:
#: **與里程碑無關**（使用者澄清 2026-11-24）：
#: - `milestone`＝防止長施工流程在過程中偏移方向的**分段**機制；
#: - 專案結案＝**專案層級**「任務目標到底有沒有達成」的判定。
#:
#: 所以專案結案**不得依賴 `milestones` 表有資料**——專案可能一個里程碑都沒有。
STAGE_PROJECT_REVIEW = "project_review"

#: 專案結案檢視的三個動作（PLANNER 只可選這些）。
#:
#: - `complete`   —— 達成 → 引擎跑雙向追溯，通過就標專案結案
#: - `add_work`   —— 未達成 → 針對未完成的部分開新工單
#: - `await_human`—— 停止派工，等人裁決
PR_COMPLETE = "complete"
PR_ADD_WORK = "add_work"
PR_AWAIT_HUMAN = "await_human"
PR_REVIEW_ACTIONS = (PR_COMPLETE, PR_ADD_WORK, PR_AWAIT_HUMAN)

#: 專案結案檢視的狀態。
PR_REVIEWING = "reviewing"
PR_CLOSED = "closed"
PR_AWAITING = "awaiting_human"
#: 補了工單 → 這一輪結束，等新工單完成後**再觸發一次**檢視。
PR_REOPENED = "reopened"

#: **結案後的改善詢問**（2026-11-26 使用者裁決）。
#:
#: 專案結案（`PR_CLOSED`）之後，引擎主動問一次要不要做這三件事：
#: ①MCP 改善意見 ②搭配 SKILL 的改善意見 ③從這次工作生成新 SKILL。
#:
#: **由 PLANNER 去問 USER**——引擎的通道只有 session，不能直接對人說話。
STAGE_POST_CLOSE = "post_close"

#: **結案總清棒**（2026-12-31 完整規劃 7.5c）。
#:
#: 觸發：結案判定通過後、結案後復盤棒之前，若本輪有修錯誤工單
#: 或證據包 E19 殘留大於 0 → 派這棒給**施工者**（清除是動手活，不派規劃者）。
#: 兩者都沒有就不派——不要空轉。
STAGE_ERROR_CLEANUP = "error_cleanup"

#: **規則審查棒**（2027-01-01 完整規劃 8.2a）。
#:
#: 也是 task-only（跟 `design_notes`／`error_cleanup` 同型）：有 task、沒有 work。
#:
#: **觸發**：結案後復盤完成、而且還有 `status='candidate'` 的候選 → 派這棒
#: 給**規劃者**逐筆判定升級或否決。**沒有候選就不派**——不要空轉。
STAGE_RULE_REVIEW = "rule_review"

#: **建靜態檢查基礎棒**（2026-12-31 完整規劃 9.2b）。
#:
#: 也是 task-only（跟 `design_notes`／`error_cleanup` 同型）：有 task、沒有 work。
#:
#: **觸發寫死**：引擎準備派**第一張施工工單**（stage=`build`）時，
#: 專案根目錄**沒有**對應的靜態檢查設定檔 → 先派這棒，**暫緩派施工單**。
#: 設定檔建好之後，引擎在後續的 tick 把這棒收掉，**才**派施工單。
#:
#: **完成判定由引擎看檔案**——規格沒有寫完成回報工具，**不准自己加工具**。
STAGE_LINT_SETUP = "lint_setup"

#: **畫地圖棒**（2026-12-31 完整規劃 3.5a）。
#:
#: 也是 task-only（跟 `design_notes`／`lint_setup` 同型）：有 task、沒有 work。
#:
#: **觸發**：訪談交件宣告 `needs_map=true` → 引擎建地圖（`status='charting'`）、
#: 需求掛上 `map_id` → 派這一棒給 PLANNER。
#:
#: **這一棒只畫圖，不解決票**——票開出來就是待處理，答案留給解票那一棒寫。
STAGE_CHART_MAP = "chart_map"

#: **畢業迷霧棒**（2026-12-31 完整規劃 3.5c）。
#:
#: 也是 task-only：有 task、沒有 work。
#:
#: **觸發**：地圖前線空、但還有迷霧（`status='fog'` 的筆數大於 0）
#: → 派這一棒給 PLANNER，**逐筆交代迷霧的去向**（畢業成票／確定不做／仍迷霧）。
STAGE_RECHART = "rechart"

#: **重規劃棒**（2026-12-31 完整規劃 4.2a）。
#:
#: 也是 task-only：有 task、沒有 work（它改的是**別的**工單）。
#:
#: **觸發**：有工單結案（或里程碑完成）＋還有待辦工單＋規劃者席位空著
#: → 派這一棒給 PLANNER，**照已完成的內容重排工單**（新增／取代／取消）。
#:
#: **節流**：距離上一棒重規劃之後**結案的工單數至少 3 張**才再派
#: （里程碑完成觸發不受節流限制）。
STAGE_REPLAN = "replan"

#: **功能地圖掃描棒**（2026-12-31 完整規劃 10.4b／10.4c）。
#:
#: 也是 task-only：第一波**平行唯讀**查漂移（思考者席位）。
#: 這一棒**唯讀**：不准改地圖、不准改產品、不准為了掃描而寫入產品資料。
STAGE_FEATURE_MAP_SCAN = "feature_map_scan"

#: **功能地圖維護棒**（2026-12-31 完整規劃 10.4b／10.4c）。
#:
#: 也是 task-only：第二波協調者**串行**實際操作（規劃者席位）。
#: 這一棒只准改功能地圖本身（`docs/feature-map/`），**不准改產品程式**。
STAGE_FEATURE_MAP_MAINTENANCE = "feature_map_maintenance"

#: **功能地圖的「已停派」旗標**（規格 §10.4c：退件到上限就停派，附人的出口）。
#:
#: 存的是**本次維護編號**（`feature_map_run` 的值）——
#: 引擎在 `_maybe_dispatch_feature_map_maintenance` 看到這個編號就**不再重派**；
#: 人宣告跳過維護（`skip_feature_map_maintenance`）時會把它清掉 → 人才是出口。
SETTING_FEATURE_MAP_STOPPED = "feature_map_stopped"

#: **補驗棒**（2025-12-31 完整規劃 5.4c）。
#:
#: 也是 task-only：有 task、沒有 work（它**不重開**已結案的工單，
#: 只是把補驗結果寫回 `results` 表並在不合格時開問題單）。
#:
#: **觸發**：手工準備票解決（資料投放到位）→ 引用它的條款若所屬工單
#: 已結案或驗收已完成 → 派這棒給**思考者**（用真資料把那些條款重跑一次）。
STAGE_REVERIFY = "reverify"

#: USER 可以回的三種結果（可複選，也可以都不選）。
PCR_MCP = "mcp_improvements"
PCR_SKILL = "skill_improvements"
PCR_NEW_SKILL = "new_skill"
#: 三種結果的全集——`answers` 裡的 key 只可能落在這裡。
PCR_ANSWERS = (PCR_MCP, PCR_SKILL, PCR_NEW_SKILL)

#: 詢問的狀態。
PCR_ASKED = "asked"
PCR_ANSWERED = "answered"



#: 缺口代碼。全部是小寫、點分隔，與規格第 5 節的守衛一一對應。
GAP_REQUIREMENT_UNCONFIRMED = "requirement.unconfirmed"
GAP_REQUIREMENT_UNKNOWN = "requirement.unknown"
#: **GRILL ME 訪談**（2026-12-29 DEC-062）：需求沒訪談過 → 不准確認。
GAP_GRILL_INTERVIEW_MISSING = "grill.interview_missing"
#: 訪談紀錄形狀不對（rounds／questions／open／assumptions／answer 哪一欄不對）。
GAP_GRILL_SHAPE_INVALID = "grill.shape_invalid"
#: 訪談紀錄裡一題都沒有。
GAP_GRILL_NO_QUESTIONS = "grill.no_questions"
#: 有題目，但某題沒有使用者的回答。
GAP_GRILL_QUESTION_UNANSWERED = "grill.question_unanswered"
#: 還有沒問完的點（`open` 非空）→ **不阻擋收尾**，只留痕（上限資訊的可見化）。
GAP_GRILL_OPEN_QUESTIONS = "grill.open_questions"
#: 有「使用者沒講過、卻被當成真的」的假設（`assumptions` 非空）
#: → **不阻擋收尾**，只留痕（上限資訊的可見化）。
GAP_GRILL_ASSUMPTIONS_UNRESOLVED = "grill.assumptions_unresolved"
#: `covers` 裡有不存在的需求 id（2026-12-29 DEC-062 決策 2）。
GAP_GRILL_COVER_UNKNOWN = "grill.cover_unknown"
#: 這一棒有目標需求，但交件的 `covers` 沒涵蓋它
#: （PLANNER 說自己問完了，卻不涵蓋被問的那條）。
GAP_GRILL_TARGET_NOT_COVERED = "grill.target_not_covered"
#: **2.1b**：題目的 `blocked_by` 指向**不存在的題目編號**。
GAP_GRILL_BLOCK_UNKNOWN = "grill.block_unknown"
#: **2.1b**：題目互相擋**成環**（甲擋乙、乙擋甲，含多題環）。
GAP_GRILL_BLOCK_CYCLE = "grill.block_cycle"
#: **2.1b**：決策題（`kind='decision'`）**沒附建議答案**。
GAP_GRILL_RECOMMENDATION_MISSING = "grill.recommendation_missing"
#: **2.1c**：事實題（`kind='fact'`）**沒附查證來源**。
GAP_GRILL_FACT_WITHOUT_SOURCE = "grill.fact_without_source"
#: **2.2b**：詞彙表裡同一個術語**已有不同的定義** → **整場訪談交件退回**。
GAP_GLOSSARY_DEFINITION_CONFLICT = "glossary.definition_conflict"
#: **2.3b**：決策紀錄三條件守衛——**被否決的方案**沒填。
GAP_DECISION_ALTERNATIVES_MISSING = "decision.alternatives_missing"
#: **2.3b**：決策紀錄三條件守衛——**改主意的成本**沒填。
GAP_DECISION_COST_MISSING = "decision.cost_missing"
#: **2.3b**：決策紀錄三條件守衛——**為什麼這樣選**沒填。
GAP_DECISION_REASON_MISSING = "decision.reason_missing"
# --- 第二期：探路層決策票（2026-12-31 完整規劃 3.3b／3.3c）---
#: **3.3b**：查資料票解決時**沒有任何訪談票被它擋著** → 查完沒人用＝白查。
GAP_TICKET_RESEARCH_WITHOUT_GRILLING = "ticket.research_without_grilling"
#: **3.3b**：要人參與的票（訪談／原型）解決時**沒有人的證據** → 代理不准代答。
GAP_TICKET_HUMAN_EVIDENCE_MISSING = "ticket.human_evidence_missing"
#: **3.3b**：票解決時**沒記下事實**（答案／事實紀錄是空的）。
GAP_TICKET_ANSWER_MISSING = "ticket.answer_missing"
#: **3.3b**：**已解決或已關閉**的票不准再改狀態。
GAP_TICKET_ALREADY_CLOSED = "ticket.already_closed"
#: **3.3b**：票**已被領走**（或前置票還沒解決）→ 不准再領。
GAP_TICKET_ALREADY_CLAIMED = "ticket.already_claimed"
#: **3.3c**：同一個派工棒次**解了第二張非查資料票** → 一棒一票。
GAP_TICKET_ONE_PER_DISPATCH = "ticket.one_per_dispatch"
# --- 第二期：探路層地圖棒（2026-12-31 完整規劃 3.5a／3.5c）---
#: **3.5a**：畫地圖棒**不准解決任何票**——交件裡的票帶了 `answer`
#: 或 `status='resolved'` → 退件（答案留給解票那一棒寫）。
GAP_MAP_CHART_RESOLVES_TICKET = "map.chart_resolves_ticket"
#: **3.5a**：**無迷霧不建地圖**——`fog` 為空且票不超過 3 張 → 退件
#:（要求改走直接拆單）。3 是寫死的。
GAP_MAP_NO_FOG = "map.no_fog"
#: **3.5a**：票的 `blocked_by` 指向**同批不存在的暫時編號** → 退件。
GAP_MAP_BLOCK_UNKNOWN = "map.block_unknown"
#: **3.5a**：票互相擋**成環**（甲擋乙、乙擋甲）→ 退件
#: （拓撲排序判法同 2.1b）。
GAP_MAP_BLOCK_CYCLE = "map.block_cycle"
#: **3.5a**：迷霧描述**講得太鋒利**（同時含問號「？」／「?」與選項字樣
#: 「還是」／「或」）→ 退件，要求開成決策票。
#: **這是文字啟發式，會誤判** → 說明文字要寫明怎麼改寫描述即可通過。
GAP_MAP_FOG_TOO_SHARP = "map.fog_too_sharp"
#: **3.5c**：畢業交件的**三個陣列合起來沒有涵蓋全部迷霧**（漏一筆）→ 退件。
GAP_MAP_FOG_UNACCOUNTED = "map.fog_unaccounted"
GAP_CHECK_REQUIREMENT_UNKNOWN = "check.requirement_unknown"
GAP_SOLUTIONS_COUNT = "solutions.count"
GAP_SOLUTION_TOO_SIMILAR = "solution.too_similar"
GAP_SOLUTION_FIELD_MISSING = "solution.field_missing"
#: **解法不夠具體**（2026-12-15 DEC-041）：寫得出來但指不出任何具體東西。
#:
#: **病根鏈**（live 實測 M3 W-034）：工單切得不夠具體 →
#: THINKER 的解法只能給**空泛建議** → PLANNER 的驗收方式也跟著空泛 →
#: 沒有人定架構 → WORKER 在施工時自己呼叫 poteto-mode 選架構。
#:
#: 攔截點選在**解法設計棒**：拆單那棒（PLANNER）還沒讀程式碼，
#: 逼它寫架構只會製造「假具體」；讀完程式碼的 THINKER 才寫得出實作指示。
GAP_SOLUTION_NOT_CONCRETE = "solution.not_concrete"
GAP_SELECTION_MISSING = "selection.missing"
GAP_SELECTION_UNKNOWN_SOLUTION = "selection.unknown_solution"
GAP_CHECKS_MISSING = "checks.missing"
#: 驗收棒開工前，答案卷（checks 表）是空的。
#: **這不是驗收者該欄位沒填**——是「定驗收方式」那一關的欄位沒人填過
#: （重工路 `rework_build → verify` 會跳過 acceptance_design，答案卷從來沒建出來）。
#: 引擎把工單退回 acceptance_design 去補欄，不讓它停在 verify 遞一張永遠填不對的單。
GAP_ACCEPTANCE_NOT_DESIGNED = "acceptance.not_designed"
GAP_CHECK_FIELD_MISSING = "check.field_missing"
GAP_CHECK_THRESHOLD_LOWERED = "check.threshold_lowered"
GAP_CHECK_REQUIRED_DOWNGRADED = "check.required_downgraded"
GAP_CHECK_RESULT_DELETED = "check.result_deleted"
#: 宣告成待人測（`execution_kind=manual`）的 check 沒說明**需要什麼真實資源**。
#: 少了這句，待人測清單就只是「有一條東西沒測」——人拿到也不知道要備什麼。
GAP_CHECK_MANUAL_NEEDS_MISSING = "check.manual_needs_missing"
GAP_EVIDENCE_MISSING = "evidence.missing"
GAP_EVIDENCE_HASH_MISMATCH = "evidence.hash_mismatch"
GAP_CASES_ZERO = "cases_ran.zero"
GAP_RESULT_MISSING = "result.missing"
GAP_RESULT_STATUS_INVALID = "result.status_invalid"
GAP_RESULT_EVIDENCE_MISSING = "result.evidence_missing"
GAP_SELF_VERIFY = "verify.self_conflict"
GAP_HANDOFF_MISSING = "handoff.missing"
GAP_DESIGN_NOTE_MISSING = "design_note.missing"
GAP_SELFCHECK_MISSING = "selfcheck.missing"
GAP_UNFINISHED_INVALID = "unfinished.invalid"
GAP_OUTPUTS_MISSING = "outputs.missing"
GAP_DONE_MISSING = "done.missing"
GAP_REWORK_LIMIT = "rework.limit_reached"
GAP_REVISION_LIMIT = "revision.limit_reached"
GAP_REVIEW_REQUIRED = "review.required"
GAP_REVIEW_DIAGNOSIS_INVALID = "review.diagnosis_invalid"
GAP_REVIEW_REMEDY_INVALID = "review.remedy_invalid"
GAP_REVIEW_REVISE_NOT_ALLOWED = "review.revise_not_allowed"
#: **格式類退件**：表格／欄位／形狀沒填對——照契約改一次就能過。
#:
#: 為什麼要分（2026-12-26 使用者裁示，DEC-060）：
#: 「**MCP 退的件不計入退件計數**」——引擎守衛退的**格式**問題不該燒掉
#: 「停等人」的預算。否則**一次表格填錯**就讓工作流停在等人裁決，
#: 而那個裁決要人跑一條 CLI 指令。
#:
#: live 實例（W-014，2026-12-25 19:43 → 2026-12-26 07:48）：
#: THINKER 交 verify 結果，每條 result 的 `evidence` 交成**物件清單**
#: → 守衛只認單一物件 → `result.evidence_missing` → 連退 4 次 →
#: 退件上限（3 次）→ 標待人裁決 → **卡了 12 小時**才有人發現。
#:
#: 同一件事的兩面：**內容類**退件（門檻被放寬、層級不歸屬、鏈路層用 mock…）
#: 照舊計入預算——那些是工作本身有問題，不該靠重交解決。
FORMAT_GAPS = frozenset({
    # 驗收方式設計：欄位、選案、層級標註
    "checks.missing", "check.field_missing", "check.duplicate_id",
    "check.layer_missing", "check.manual_needs_missing",
    "selection.missing", "selection.unknown_solution",
    "solution.field_missing", "solutions.count", "solution.priority_invalid",
    # **注意**：`solution.too_similar`（兩案一模一樣）與
    # `solution.not_concrete`（解法不夠具體）**不在這裡**——
    # 那兩個判的是**工作本身好不好**，不是表格有沒有填對 →
    # 算**內容類**（重交解決不了，要人介入）。
    "design_note.missing", "rework_plan.missing",
    # 施工／驗收交件：表格沒填對
    "outputs.missing", "done.missing", "unfinished.invalid",
    "selfcheck.missing", "handoff.missing", "action.missing",
    "result.missing", "result.status_invalid", "result.evidence_missing",
    "evidence.missing", "evidence.hash_mismatch", "cases_ran.zero",
    "acceptance.not_designed",
    # 層級宣告本身（不是「層級不歸屬」）
    "layer.missing", "layer.invalid",
    # **GRILL ME 訪談的形狀**（2026-12-29 DEC-062）：形狀沒填對 →
    # 照契約改一次就能過 → 格式類（**不燒**退件預算）。
    # **追認（2026-12-29 使用者指示）**：形狀缺口歸格式類的理由是——
    # 打錯一次欄位就燒光「停等人」的預算、整條工作流卡 12 小時等人跑一條 CLI，
    # 那正是 DEC-060 要修的病 → 形狀問題不該算「工作本身有問題」。
    # ⚠️ `grill.open_questions`／`grill.assumptions_unresolved`／
    # `grill.target_not_covered` **不在這裡**——
    # 那幾個**連退件都不退了**（2026-12-29 使用者指示：
    # 訪談結束由 PLANNER 判斷 → 引擎不准用未決項去擋結束），
    # → 分類對它們已無實質影響（見 `GRILL_NON_BLOCKING_GAPS`）。
    "grill.shape_invalid", "grill.no_questions", "grill.question_unanswered",
    # **問題樹的前線守衛**（2026-12-31 完整規劃 2.1b／2.1c）：
    # 依賴指向不存在的題號、題目互相擋成環、決策題缺建議答案、事實題缺查證來源
    # ——這四個**都是照契約改一次就能過**的形狀問題（跟 `grill.shape_invalid` 同一類）
    # → 歸**格式類**，不燒「停等人」的退件預算。
    # 理由比照 DEC-060：一次依賴編號打錯就燒光預算、整條工作流卡 12 小時等人跑一條
    # CLI 指令，那正是要修的病。
    "grill.block_unknown", "grill.block_cycle", "grill.recommendation_missing",
    "grill.fact_without_source",
    # **詞彙表（2026-12-31 完整規劃 2.2b）**：術語的**定義**寫錯了
    # （同一個術語在詞彙表裡有另一個定義）→ **一次填錯不該燒光退件預算**，
    # 照契約改一次就能過 → 歸**格式類**。理由比照 DEC-060：
    # 打錯一個定義就讓整條工作流停在「等人裁決」、等人要跑一條 CLI 指令，
    # 那正是要修的病 → 形狀／資料寫錯不該算「工作本身有問題」。
    "glossary.definition_conflict",
    # **決策紀錄（2026-12-31 完整規劃 2.3b）**：三條件守衛
    # （被否決的方案／改主意的成本／為什麼這樣選）沒填 →
    # 那是**資料沒填**，照契約補一次就能過 → 歸**格式類**（理由同上）。
    "decision.alternatives_missing", "decision.cost_missing",
    "decision.reason_missing",
    # **探路層決策票（2026-12-31 完整規劃 3.3b／3.3c）**：這六個缺口
    # **都是資料寫錯／狀態不對**——票型別填錯、證據沒附、答案沒寫、
    # 狀態已經是終態還想再改、被別人領走還想再領、一棒解了兩張票
    # → **照契約改一次就能過** → 歸**格式類**（理由比照 DEC-060）。
    # 理由：打錯一次欄位就燒光「停等人」的退件預算、整條工作流卡 12 小時
    # 等人跑一條 CLI 指令，那正是要修的病 → 形狀／狀態不對不該算
    # 「工作本身有問題」。
    "ticket.research_without_grilling", "ticket.human_evidence_missing",
    "ticket.answer_missing", "ticket.already_closed",
    "ticket.already_claimed", "ticket.one_per_dispatch",
    # **探路層地圖棒（2026-12-31 完整規劃 3.5a／3.5c）**：這六個缺口
    # **都是形狀／資料寫錯**——畫圖棒把票解掉了、沒寫迷霧就建地圖、
    # 依賴指向不存在的暫時編號、依賴成環、迷霧寫得太鋒利、
    # 畢業交件漏了一筆迷霧 → **照契約改一次就能過** → 歸**格式類**
    # （理由比照 DEC-060）。
    # 理由：打錯一次欄位就燒光「停等人」的退件預算、整條工作流卡 12 小時
    # 等人跑一條 CLI 指令，那正是要修的病 → 形狀／資料寫錯不該算
    # 「工作本身有問題」。
    "map.chart_resolves_ticket", "map.no_fog", "map.block_unknown",
    "map.block_cycle", "map.fog_too_sharp", "map.fog_unaccounted",
    # **重規劃棒（2026-12-31 完整規劃 4.2b）**：交空動作陣列又沒給理由
    # ——**形狀沒填對**，照契約補一句理由就能過 → 歸**格式類**
    # （理由比照 DEC-060）。
    # 理由：漏寫理由是**一次就能改好的填寫錯誤**，不是「工作本身有問題」；
    # 燒光「停等人」的退件預算、整條工作流卡 12 小時等人跑一條 CLI 指令，
    # 那正是要修的病 → 形狀問題不該算「工作本身有問題」。
    "replan.no_reason",
    # **驗收與資料回流（2025-12-31 完整規劃 5.1a／5.2a／5.2b／5.4a）**：
    # 這六個缺口**都是形狀／資料寫錯**——條款沒掛票、沒宣告假資料種類、
    # 樣本沒來源、鏈路層填了假資料、沒寫邊界案例、投放路徑不合法
    # → **照契約改一次就能過** → 歸**格式類**（理由比照 DEC-060）。
    # 理由：打錯一次欄位就燒光「停等人」的退件預算、整條工作流卡 12 小時
    # 等人跑一條 CLI 指令，那正是要修的病 → 形狀問題不該算「工作本身有問題」。
    "check.input_ticket_missing", "check.fixture_undeclared",
    "check.fixture_source_missing", "check.chain_fixture_forbidden",
    "check.fixture_boundary_undeclared", "ticket.input_path_invalid",
    # **效能數字七問（2026-12-31 完整規劃 10.2b／10.2c）**：這十一個缺口
    # **都是形狀／資料寫錯**——結論填了四選一以外的值、工作量填 0 或負數、
    # 跑不到 5 次或沒交替、缺瓶頸、沒調校、沒查錯誤數、工作量只有 1、
    # 差距小於波動、沒算波動、超過物理上限、結論被降級
    # → **照契約改一次就能過** → 歸**格式類**（理由比照 DEC-060）。
    # 理由：打錯一次欄位就燒光「停等人」的退件預算、整條工作流卡 12 小時
    # 等人跑一條 CLI 指令，那正是要修的病 → 形狀／資料寫錯不該算
    # 「工作本身有問題」。
    #
    # **注意**：`measurement.verdict_overclaimed` 與七個原因代碼**不是退件**——
    # 它們是「引擎改寫結論」的記錄（交件照常落表、回覆是成功附改寫說明）。
    # 放在這裡只是讓它們**不會被算成內容類缺口**（那會誤燒退件預算）。
    "measurement.verdict_invalid", "measurement.workload_invalid",
    "measurement.runs_too_few", "measurement.verdict_overclaimed",
    "measurement.bottleneck_missing", "measurement.untuned_comparison",
    "measurement.errors_unchecked", "measurement.workload_too_small",
    "measurement.within_noise", "measurement.spread_missing",
    "measurement.over_physical_limit",
    # **前提攻擊（2027-01-01 完整規劃 10.9.1）**：待檢驗前提時交件**少了**
    # `premise_check` 物件（少欄位／證據沒有具體錨點／結論不合法）
    # ——**形狀沒填對**，照契約補一次就能過 → 歸**格式類**（理由比照 DEC-060）。
    # 理由：少附一個物件是**一次就能改好的填寫錯誤**，不是「工作本身有問題」；
    # 燒光「停等人」的退件預算、整條工作流卡 12 小時等人跑一條 CLI 指令，
    # 那正是要修的病。
    "work.premise_unchecked",
})

#: **傳輸層退件**：重放防護、角色不符——不是內容不合格，兩個預算都不算。
TRANSPORT_GAPS = frozenset({"receipt.message_reused", "role.denied"})


def gap_class(gap: str) -> str:
    """這個缺口算哪一類：`format`（格式）／`content`（內容）／`transport`（傳輸）。"""
    if gap in TRANSPORT_GAPS:
        return "transport"
    if gap in FORMAT_GAPS:
        return "format"
    # **預設算內容類**：沒分類過的新缺口，先當「工作有問題」處理（保守）。
    return "content"


class GuardRejection(ValueError):
    """**守衛退件**（帶缺口代碼）——2026-12-31 完整規劃 2.3b。

    **為什麼不只是一個 `ValueError`**：MCP 層要把缺口代碼**原樣**回給角色
    （`{"ok": false, "code": "decision.alternatives_missing", ...}`）→
    從訊息文字裡的字串比對不可靠 → 代碼**掛在例外上**。

    這是 `ValueError` 的子類 → 既有的 `except ValueError` 處理照樣接得住。

    **它住在這裡**（不是 engine.py）：`engine.py` 不得有兩個同名方法
    （`tests/test_dedup_cleanup.py` 的守衛）→ 缺口代碼的家就是 workflow.py。
    """

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


GAP_ACTION_MISSING = "action.missing"
#: `rework_plan` 缺（**重工解法設計中**那一棒）。
#:
#: 2026-12-07 修：舊版借用 `action.missing` → 退件訊息講「缺 action。」，
#: 但那一棒**根本沒有 action 欄位**（必交欄是 `rework_plan`）
#: → 角色照訊息改，改不到點上（live 退件 id=17／`S-000048`）。
GAP_REWORK_PLAN_MISSING = "rework_plan.missing"
GAP_ACTION_INVALID = "action.invalid"
#: `action` 合法但**它要求的附屬欄位**不合法（例：rework_type 填了不存在的值）。
#: 與 `action.invalid` 分開——混用會讓角色以為自己的 action 選錯了（實測退件 7 次）。
GAP_REWORK_TYPE_INVALID = "rework_type.invalid"
GAP_ISSUE_RETURN_LIMIT = "issue.return_limit"
GAP_ISSUE_FIELD_MISSING = "issue.field_missing"
GAP_APPLY_REJECTED = "apply.rejected"

#: **工單種類**（2026-12-31 完整規劃 7.5a）。
#:
#: `bugfix`（修錯誤）的工單**結案前必須先清除錯誤示例**——
#: 代理會把庫裡現成的寫法當樣板抄襲，錯誤修法若留在庫裡，
#: 五週後可能被複製到上百處。
WORK_KIND_FEATURE = "feature"
WORK_KIND_BUGFIX = "bugfix"
WORK_KIND_REFACTOR = "refactor"
WORK_KINDS = (WORK_KIND_FEATURE, WORK_KIND_BUGFIX, WORK_KIND_REFACTOR)


# ------------------------------------------------------------ 10.9.10 刪文件前先強制
#
# **病根**：文件裡的約定**不是**強制機制。代理會照著文件抄，
# 文件一刪，約定就跟著沒了，同型錯誤換個寫法就回來。
# 所以**刪文件之前，先確認約定已經變成守衛、靜態檢查規則或測試**。

#: **文件判準寫死**（10.9.10）：路徑以 `.md` 或 `.txt` 結尾 → 就是刪文件。
DOC_FILE_SUFFIXES = (".md", ".txt")

#: **判定物件的種類欄位標明是文件**（10.9.10 的另一個入口）。
DOC_KIND_VALUES = ("doc", "document", "markdown", "text", "文件", "說明")


def is_doc_path(path: Any) -> bool:
    """這條路徑是不是**文件**（10.9.10 寫死：`.md` 或 `.txt` 結尾）。"""
    return _text(path).lower().endswith(DOC_FILE_SUFFIXES)


def judgment_doc_path(item: Any) -> str:
    """從**逐處判定**裡取出被刪的那個路徑（沒有就回空字串）。"""
    data = _as_dict(item)
    for key in ("path", "location", "file", "file_path"):
        value = _text(data.get(key))
        if value:
            return value
    return ""


def is_doc_judgment(item: Any) -> bool:
    """這一筆判定是不是「刪文件」（10.9.10 寫死：路徑或種類欄位任一成立）。"""
    data = _as_dict(item)
    if is_doc_path(judgment_doc_path(data)):
        return True
    for key in ("kind", "type", "file_kind", "category"):
        value = _text(data.get(key)).strip().lower()
        if value and value in DOC_KIND_VALUES:
            return True
    return False


def _looks_like_test_path(path: str) -> bool:
    """這個路徑**看起來是測試檔案**（專案根內的 `tests/` 目錄或 `test*` 檔名）。"""
    parts = [part.lower() for part in path.replace("\\", "/").split("/") if part]
    if not parts:
        return False
    if parts[-1].startswith("test"):
        return True
    return "tests" in parts[:-1]


def enforcement_exists(conn: Optional[sqlite3.Connection],
                        project_root: str,
                        enforcement_id: Any) -> bool:
    """**查得到強制機制**（10.9.10 寫死，三選一任一成立就算有）。

    ① 是 `workflow.py` 已定義的**缺口代碼**；
    ② 是靜態檢查規則登記表（9.2a 的 `lint_rules`）裡存在的**規則編號**；
    ③ 是專案根目錄內**存在的**測試檔案路徑。
    """
    text = _text(enforcement_id).strip()
    if not text:
        return False
    if text in GAP_HINTS:
        return True
    if conn is not None and _table_exists(conn, "lint_rules"):
        row = conn.execute(
            "SELECT 1 FROM lint_rules WHERE rule_code = ? OR id = ? LIMIT 1",
            (text, text)).fetchone()
        if row is not None:
            return True
    if project_root and _looks_like_test_path(text):
        try:
            absolute = store.resolve_inside(project_root, text)
        except store.PathEscape:
            return False
        return os.path.exists(absolute)
    return False


def _doc_enforcement_problem(path: str, enforcement_id: str,
                             conn: Optional[sqlite3.Connection],
                             project_root: str) -> Optional[Dict[str, str]]:
    """某一筆刪文件判定的強制機制問題（沒問題回 `None`）。"""
    if not enforcement_id:
        return _explain_detail(
            GAP_CLEANUP_DOC_DELETE_NO_ENFORCEMENT, path,
            "要刪的文件「%s」沒有附強制機制編號。" % path,
            "刪文件前先確認約定已變成守衛、靜態檢查規則或測試，"
            "刪除判定附上對應編號；沒有強制機制的文件不准刪，先立機制再刪。",
            '"enforcement_id": "check.needs_user_with_test"')
    if not enforcement_exists(conn, project_root, enforcement_id):
        return _explain_detail(
            GAP_CLEANUP_DOC_DELETE_NO_ENFORCEMENT, path,
            "要刪的文件「%s」附的強制機制編號「%s」查不到。" % (path, enforcement_id),
            "編號必須是已存在的缺口代碼、靜態檢查規則編號，"
            "或專案根目錄內真的存在的測試檔案路徑；"
            "先把約定做成守衛、規則或測試，再回來刪文件。",
            '"enforcement_id": "check.needs_user_with_test"')
    return None


def doc_delete_enforcement_problems(record: Any,
                                    conn: Optional[sqlite3.Connection] = None,
                                    project_root: str = "") -> List[Dict[str, str]]:
    """**清除紀錄裡刪文件卻缺強制機制**的逐條說明（10.9.10）。

    刪程式檔案不適用本守衛；**保留判定不要求強制機制編號**。
    """
    data = record if isinstance(record, dict) else {}
    problems: List[Dict[str, str]] = []
    for item in _as_list(data.get("judgments")):
        judgment = _as_dict(item)
        if str(judgment.get("verdict") or "") != "clean":
            continue
        if not is_doc_judgment(judgment):
            continue
        path = judgment_doc_path(judgment)
        problem = _doc_enforcement_problem(
            path, _text(judgment.get("enforcement_id")).strip(), conn, project_root)
        if problem is not None:
            problems.append(problem)
    return problems


def legacy_doc_enforcement_problems(project_root: str, claims: List[Any],
                                    conn: Optional[sqlite3.Connection] = None
                                    ) -> List[Dict[str, str]]:
    """**10.9.3 舊路徑清除申報**裡刪文件卻缺強制機制的逐條說明（10.9.10）。"""
    problems: List[Dict[str, str]] = []
    for item in _as_list(claims):
        data = _as_dict(item)
        path = _text(data.get("path")).strip()
        if not path or not is_doc_path(path):
            continue
        problem = _doc_enforcement_problem(
            path, _text(data.get("enforcement_id")).strip(), conn, project_root)
        if problem is not None:
            problems.append(problem)
    return problems


def explain_doc_delete_enforcement(conn: Optional[sqlite3.Connection],
                                   payload: Optional[Dict[str, Any]] = None,
                                   project_root: str = "") -> List[Dict[str, str]]:
    """**刪文件缺強制機制**的逐條說明（10.9.10）——含 10.9.3 的舊路徑清除申報。"""
    return legacy_doc_enforcement_problems(
        project_root, _as_list((payload or {}).get("legacy_paths_deleted")), conn)

#: **清除紀錄的完整性守衛**（2026-12-31 完整規劃 7.5b）。
#:
#: 逐處判定是這條流程的核心——只給總數就分不清哪些是清除、哪些是保留，
#: 事後查不出每一處為什麼這樣處理。
def check_cleanup_record(record: Any, conn: Optional[sqlite3.Connection] = None,
                         project_root: str = "") -> List[str]:
    """**檢查一筆清除紀錄的完整性**。回傳缺口代碼清單（空＝通過）。

    規則（寫死，見 7.5b）：
    1. `search_terms` 空陣列 → `cleanup.search_terms_missing`。
    2. `judgments` 筆數不等於 `found_count` → `cleanup.judgment_incomplete`。
    3. `cleaned_count + kept_count` 不等於 `found_count` → `cleanup.count_mismatch`。
    4. 判定保留的沒寫理由 → `cleanup.keep_reason_missing`。
    5. `rule_candidate_id` 與 `rule_location` 都空 → `cleanup.rule_missing`。
    6. `residual_count` 大於 0 → `cleanup.residual_remains`。
    7. **10.9.10**：刪文件判定沒附**查得到的**強制機制編號
       → `cleanup.doc_delete_no_enforcement`。
    """
    gaps: List[str] = []
    data = record if isinstance(record, dict) else {}

    terms = data.get("search_terms")
    if not isinstance(terms, list) or not [t for t in terms if str(t).strip()]:
        gaps.append(GAP_CLEANUP_SEARCH_TERMS_MISSING)

    found = int(data.get("found_count") or 0)
    cleaned = int(data.get("cleaned_count") or 0)
    kept = int(data.get("kept_count") or 0)
    judgments = data.get("judgments")
    judgment_list = judgments if isinstance(judgments, list) else []
    if len(judgment_list) != found:
        gaps.append(GAP_CLEANUP_JUDGMENT_INCOMPLETE)
    if cleaned + kept != found:
        gaps.append(GAP_CLEANUP_COUNT_MISMATCH)

    for item in judgment_list:
        if not isinstance(item, dict):
            continue
        if str(item.get("verdict") or "") == "keep" and not _text(item.get("reason")):
            gaps.append(GAP_CLEANUP_KEEP_REASON_MISSING)
            break

    if not data.get("rule_candidate_id") and not _text(data.get("rule_location")):
        gaps.append(GAP_CLEANUP_RULE_MISSING)

    if int(data.get("residual_count") or 0) > 0:
        gaps.append(GAP_CLEANUP_RESIDUAL_REMAINS)

    # **10.9.10 刪文件前先強制**：刪的是文件卻沒有查得到的強制機制 → 退件。
    if doc_delete_enforcement_problems(data, conn, project_root):
        gaps.append(GAP_CLEANUP_DOC_DELETE_NO_ENFORCEMENT)
    return sorted(set(gaps))


def explain_cleanup_gaps(record: Any, conn: Optional[sqlite3.Connection] = None,
                         project_root: str = "") -> List[Dict[str, str]]:
    """**逐條指名**清除紀錄缺什麼、怎麼補。"""
    details: List[Dict[str, str]] = []
    data = record if isinstance(record, dict) else {}
    terms = data.get("search_terms")
    if not isinstance(terms, list) or not [t for t in terms if str(t).strip()]:
        details.append({
            "field": "search_terms",
            "problem": "沒給搜尋字串——查不出同型錯誤在哪。",
            "standard": "給你用來搜尋的字串陣列（至少一筆）。",
            "example": '["setTimeout(0)"]',
        })
    found = int(data.get("found_count") or 0)
    judgments = data.get("judgments")
    judgment_list = judgments if isinstance(judgments, list) else []
    if len(judgment_list) != found:
        details.append({
            "field": "judgments",
            "problem": "逐處判定有 %d 筆，但搜到 %d 處——數字對不上。"
                       % (len(judgment_list), found),
            "standard": "搜到幾處就要逐處判定幾處，不准只給總數。",
            "example": '[{"location": "src/a.py:10", "verdict": "clean",'
                       ' "reason": "同一個錯誤修法"}]',
        })
    cleaned = int(data.get("cleaned_count") or 0)
    kept = int(data.get("kept_count") or 0)
    if cleaned + kept != found:
        details.append({
            "field": "cleaned_count",
            "problem": "清除 %d 加保留 %d 不等於搜到 %d 處。" % (cleaned, kept, found),
            "standard": "每一處都要有去向（清了或保留）。",
            "example": '"cleaned_count": 8, "kept_count": 2, "found_count": 10',
        })
    for item in judgment_list:
        if not isinstance(item, dict):
            continue
        if str(item.get("verdict") or "") == "keep" and not _text(item.get("reason")):
            details.append({
                "field": "judgments",
                "problem": "這一處判定保留，但沒寫理由。",
                "standard": "保留正當用法必須寫明為什麼正當。",
                "example": '{"location": "src/b.py:3", "verdict": "keep",'
                           ' "reason": "這裡是刻意延遲，不是同一個錯誤"}',
            })
            break
    if not data.get("rule_candidate_id") and not _text(data.get("rule_location")):
        details.append({
            "field": "rule_location",
            "problem": "沒寫永久規則。",
            "standard": "錯誤示例刪掉之後，同型錯誤要寫不出來或一寫就被擋——"
                        "給候選規則編號或規則寫在哪。",
            "example": '"rule_location": "workflow.py:guard_cleanup"',
        })
    if int(data.get("residual_count") or 0) > 0:
        details.append({
            "field": "residual_count",
            "problem": "清除後重搜還有殘留。",
            "standard": "先清完（判定保留的不算殘留，但要在 judgments 裡標 keep）。",
            "example": '"residual_count": 0',
        })
    # **10.9.10**：指名哪份文件缺強制機制、怎麼補。
    details.extend(doc_delete_enforcement_problems(data, conn, project_root))
    return details


# ------------------------------------------------------------ 10.3 規則與強制機制對照表
#
# **原則寫死**：每條已落地的規則必須登記它靠什麼強制執行；
# 同型錯誤第二次出現，結案必須附強制升級，不准再寫一條文件了事
# （2026-12-31 完整規劃 10.3a）。
#
# **三張表的分工寫死**：候選還沒落地查 `rule_candidates`，
# 靜態檢查本體查 `lint_rules`，規則靠什麼強制、豁免到何時、該不該退場查本表。

#: **強度級別**（10.3a 寫死，不另造詞彙）：文件 < 測試 < 型別或靜態檢查 < 架構。
RULE_STRENGTH_LEVELS = ("doc", "test", "type_lint", "architecture")

#: **強度順序**（數字大＝更強）。升級必須**比現有最高強度更強**。
RULE_STRENGTH_RANK = {"doc": 0, "test": 1, "type_lint": 2, "architecture": 3}

#: **強制方式**（10.3a 寫死）：架構／守衛／靜態檢查／測試／文件。
RULE_ENFORCER_KINDS = ("architecture", "guard", "lint", "test", "doc")

#: **總帳的列狀態**（10.3a 寫死）：生效／豁免中／已退場。
RULE_STATUS_ACTIVE = "active"
RULE_STATUS_WAIVED = "waived"
RULE_STATUS_RETIRED = "retired"
RULE_STATUSES = (RULE_STATUS_ACTIVE, RULE_STATUS_WAIVED, RULE_STATUS_RETIRED)

#: **第二次出現的門檻**（10.3b 寫死：2）。
RULE_SECOND_OCCURRENCE_THRESHOLD = 2

#: **升級交件的欄位**（10.3b 交件契約寫死）。
RULE_UPGRADE_FIELDS = ("error_class", "rule_text", "strength_level",
                       "enforcer_kind", "enforcer_ref")


def _is_gap_code_shape(error_class: Any) -> bool:
    """**形狀判定**：含小數點＝缺口代碼；否則＝錯誤型態原文。

    兩邊**分開算、不相加**（10.3b 寫死）——要歸一就在交件時填**逐字相同**的型態原文。
    """
    return "." in str(error_class or "")


def _work_is_closed(conn: sqlite3.Connection, work_id: str) -> bool:
    """這張單**結案了**沒有。"""
    row = conn.execute("SELECT state FROM works WHERE id = ?", (work_id,)).fetchone()
    return row is not None and str(row["state"] or "") == CLOSED


def count_error_class(conn: sqlite3.Connection, error_class: Any,
                       work_id: str = "") -> int:
    """**同型錯誤出現過幾次**（10.3b 的計數函式——兩邊分開算）。

    - **缺口代碼形狀**（含小數點）：`rejection_log` 中出現該代碼的退件筆數。
    - **型態原文形狀**：`error_cleanups` 中 `pattern` **逐字相同**的清除紀錄筆數。

    **只算已結案的紀錄 ＋ 本單**（`work_id`）：未結案工單的宣稱不算數——
    防灌水觸發，也防躲觸發（10.3b 寫死）。
    """
    text = str(error_class or "")
    if not text:
        return 0
    if _is_gap_code_shape(text):
        return _count_gap_code(conn, text, work_id)
    return _count_pattern(conn, text, work_id)


def _count_gap_code(conn: sqlite3.Connection, code: str, work_id: str) -> int:
    """缺口代碼形狀的計數：`rejection_log` 中帶這個代碼的退件筆數。"""
    total = 0
    rows = conn.execute(
        "SELECT target_kind, target_id, gaps FROM rejection_log").fetchall()
    for row in rows:
        try:
            gaps = json.loads(row["gaps"] or "[]")
        except (TypeError, ValueError):
            continue
        if not isinstance(gaps, list) or code not in gaps:
            continue
        target = str(row["target_id"] or "")
        if work_id and target == work_id:
            total += 1
        elif str(row["target_kind"] or "") == "work" and target and _work_is_closed(conn, target):
            total += 1
        elif str(row["target_kind"] or "") != "work":
            total += 1
    return total


def _count_pattern(conn: sqlite3.Connection, pattern: str, work_id: str) -> int:
    """型態原文形狀的計數：`error_cleanups` 中 `pattern` 逐字相同的筆數。"""
    total = 0
    rows = conn.execute(
        "SELECT work_id FROM error_cleanups WHERE pattern = ?", (pattern,)).fetchall()
    for row in rows:
        target = str(row["work_id"] or "")
        if work_id and target == work_id:
            total += 1
        elif target and _work_is_closed(conn, target):
            total += 1
    return total


def rule_rows(conn: sqlite3.Connection, error_class: str = "",
              statuses: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """**總帳的列**（照錯誤類別／狀態篩）。"""
    sql = "SELECT * FROM rule_enforcement"
    clauses: List[str] = []
    args: List[Any] = []
    if error_class:
        clauses.append("error_class = ?")
        args.append(error_class)
    if statuses:
        clauses.append("status IN (%s)" % ",".join("?" for _ in statuses))
        args.extend(list(statuses))
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    return [dict(row) for row in conn.execute(sql, tuple(args)).fetchall()]


def strongest_rule(conn: sqlite3.Connection, error_class: str,
                    statuses: Iterable[str] = (RULE_STATUS_ACTIVE,
                                               RULE_STATUS_WAIVED)) -> Dict[str, Any]:
    """同錯誤類別、有效狀態的列裡**強度最高**的那一列。

    **退場的列不算數**（10.3c：退場後同類別再犯，不准拿已退場列充升級）。
    """
    best: Dict[str, Any] = {}
    best_rank = -1
    for row in rule_rows(conn, error_class, statuses):
        rank = RULE_STRENGTH_RANK.get(str(row.get("strength_level") or ""), -1)
        if rank > best_rank:
            best = row
            best_rank = rank
    return best


def check_rule_row(row: Any) -> List[str]:
    """**建列／改狀態的形狀檢查**（只看形狀，不看內容好壞）。

    - `ratchet` 為 1 但 `baseline_count` 空 → `rule.ratchet_baseline_missing`。
    - 狀態為豁免：缺到期日 → `rule.waiver_no_expiry`；缺批准人 → `rule.waiver_no_approver`。
    - 狀態為退場：缺理由 → `rule.retire_reason_missing`；缺批准人 → `rule.retire_no_approver`。
    """
    gaps: List[str] = []
    data = row if isinstance(row, dict) else {}
    if int(data.get("ratchet") or 0) and data.get("baseline_count") is None:
        gaps.append(GAP_RULE_RATCHET_BASELINE_MISSING)
    status = str(data.get("status") or RULE_STATUS_ACTIVE)
    if status == RULE_STATUS_WAIVED:
        if not str(data.get("waiver_expires_at") or "").strip():
            gaps.append(GAP_RULE_WAIVER_NO_EXPIRY)
        if not str(data.get("approved_by") or "").strip():
            gaps.append(GAP_RULE_WAIVER_NO_APPROVER)
    if status == RULE_STATUS_RETIRED:
        if not str(data.get("retire_reason") or "").strip():
            gaps.append(GAP_RULE_RETIRE_REASON_MISSING)
        if not str(data.get("approved_by") or "").strip():
            gaps.append(GAP_RULE_RETIRE_NO_APPROVER)
    return sorted(set(gaps))


def explain_rule_gaps(row: Any, gaps: Iterable[str]) -> List[Dict[str, str]]:
    """**逐條指名**總帳的列缺什麼、怎麼補。"""
    data = row if isinstance(row, dict) else {}
    details: List[Dict[str, str]] = []
    for gap in gaps:
        if gap == GAP_RULE_RATCHET_BASELINE_MISSING:
            details.append({
                "field": "baseline_count",
                "problem": "棘輪模式開著，但沒給基準數。",
                "standard": "棘輪只擋新增違規——沒有基準就沒有「有沒有新增」可比。",
                "example": '"ratchet": 1, "baseline_count": 12',
            })
        elif gap == GAP_RULE_WAIVER_NO_EXPIRY:
            details.append({
                "field": "waiver_expires_at",
                "problem": "豁免沒給到期日。",
                "standard": "豁免必須有期限——無限期豁免等於刪規則。",
                "example": '"waiver_expires_at": "2026-12-31"',
            })
        elif gap == GAP_RULE_WAIVER_NO_APPROVER:
            details.append({
                "field": "approved_by",
                "problem": "豁免沒給批准人。",
                "standard": "豁免要有人批准；代理不准批准自己的豁免。",
                "example": '"approved_by": "維護者名字"',
            })
        elif gap == GAP_RULE_RETIRE_REASON_MISSING:
            details.append({
                "field": "retire_reason",
                "problem": "退場沒給理由。",
                "standard": "寫明錯誤為什麼不可能了（改了什麼入口或介面）。",
                "example": '"retire_reason": "出錯入口已從 API 拿掉"',
            })
        elif gap == GAP_RULE_RETIRE_NO_APPROVER:
            details.append({
                "field": "approved_by",
                "problem": "退場沒給批准人。",
                "standard": "退場要有人批准；代理不准批准自己的退場。",
                "example": '"approved_by": "維護者名字"',
            })
        else:
            details.append({
                "field": str(data.get("error_class") or ""),
                "problem": workflow_gap_hint(gap),
                "standard": "照缺口代碼的說明補齊。",
                "example": "",
            })
    return details


def workflow_gap_hint(gap: str) -> str:
    """缺口代碼的人可讀說明（`GAP_HINTS` 的同一份）。"""
    return GAP_HINTS.get(gap, gap)


def rule_violations(conn: sqlite3.Connection, error_class: Any) -> int:
    """這條規則**現在還在的違規數**（棘輪比對用）。

    - 型態原文形狀：帶這個型態、**還有殘留**（`residual_count > 0`）的清除紀錄筆數
      ——清完就歸零；**本專案的結案總清做過** → 全部算 0（存量清完了）。
    - 缺口代碼形狀：這條缺口代碼被退件、而那張單**還沒結案**的筆數。

    **基準數只能下降**——它記的是「目前存量」（10.3c）。
    """
    text = str(error_class or "")
    if not text:
        return 0
    if _is_gap_code_shape(text):
        total = 0
        rows = conn.execute(
            "SELECT target_kind, target_id, gaps FROM rejection_log").fetchall()
        for row in rows:
            try:
                gaps = json.loads(row["gaps"] or "[]")
            except (TypeError, ValueError):
                continue
            if not isinstance(gaps, list) or text not in gaps:
                continue
            target = str(row["target_id"] or "")
            if str(row["target_kind"] or "") == "work" and target and _work_is_closed(conn, target):
                continue
            total += 1
        return total
    if _cleanup_done(conn):
        return 0
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM error_cleanups WHERE pattern = ?"
        " AND residual_count > 0", (text,)).fetchone()
    return int(row["n"] or 0)


def _cleanup_done(conn: sqlite3.Connection) -> bool:
    """**本專案的結案總清做過了**（7.5c 的完成標記）。"""
    code = store.get_setting(conn, "project_code", "")
    if not code:
        return False
    return bool(store.get_setting(conn, "error_cleanup_done:%s" % code, ""))


def check_ratchet(conn: sqlite3.Connection, row: Any,
                  violations: Optional[int] = None) -> Dict[str, Any]:
    """**棘輪檢查**：違規數大於基準 → 擋（新增了違規）。

    等於或小於基準 → 放行（棘輪不要求一次清完存量，只擋新增的）。

    **這是「規則自己的檢查處」**（靜態檢查或守衛的掃描處）用的判定——
    結案守衛不擋它：擋住 → 不結案 → 違規沒清完 → 基準永遠降不下來（死結）。
    """
    data = row if isinstance(row, dict) else {}
    if not int(data.get("ratchet") or 0):
        return {"ok": True, "violations": 0, "baseline": data.get("baseline_count"),
                "reason": ""}
    baseline = data.get("baseline_count")
    if baseline is None:
        return {"ok": False, "violations": 0, "baseline": None,
                "reason": "棘輪規則缺基準數（baseline_count）"}
    current = rule_violations(conn, data.get("error_class")) if violations is None else int(violations)
    if current > int(baseline):
        return {"ok": False, "violations": current, "baseline": int(baseline),
                "reason": "違規數 %d 超過基準 %d（新增了違規）" % (current, int(baseline))}
    return {"ok": True, "violations": current, "baseline": int(baseline), "reason": ""}


def measurement_over_limit_items(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**超過物理上限的量測紀錄**（10.2b 第 7 問）。

    **為什麼要列**：超過物理上限的數字一定是量錯或算錯，
    不准留在紀錄裡當成績——但紀錄只增不改 → 只能**另外列一份警告**讓人看見。
    """
    try:
        rows = conn.execute(
            "SELECT id, work_id, claim, candidate_value, physical_limit,"
            " claimed_verdict, verdict FROM measurements WHERE over_limit = 1"
            " ORDER BY id").fetchall()
    except sqlite3.DatabaseError:
        # **舊資料庫還沒建這張表** → 沒有可比對的另一邊。
        return []
    return [{
        "id": int(row["id"]),
        "work_id": row["work_id"] or "",
        "claim": row["claim"] or "",
        "candidate_value": row["candidate_value"],
        "physical_limit": row["physical_limit"],
        "claimed_verdict": row["claimed_verdict"] or "",
        "verdict": row["verdict"] or "",
    } for row in rows]


def rule_status_warnings(conn: sqlite3.Connection, today: str = "") -> Dict[str, Any]:
    """**狀態警告**（10.3c）：豁免到期 ＋ 退場兩表不一致。

    **引擎不自動改狀態**——到期後是續豁免、恢復生效還是退場，由人決定。
    警告不清除直到人用指令改狀態（防豁免到期沒人理）。
    """
    day = today or time.strftime("%Y-%m-%d")
    expired: List[Dict[str, Any]] = []
    for row in conn.execute(
            "SELECT id, rule_text, error_class, waiver_expires_at, approved_by"
            " FROM rule_enforcement WHERE status = ? ORDER BY id",
            (RULE_STATUS_WAIVED,)).fetchall():
        expires = str(row["waiver_expires_at"] or "")
        if not expires:
            continue
        if expires[:10] < day[:10]:
            expired.append({
                "id": int(row["id"]),
                "rule_text": row["rule_text"] or "",
                "error_class": row["error_class"] or "",
                "waiver_expires_at": expires,
                "approved_by": row["approved_by"] or "",
            })
    mismatch: List[Dict[str, Any]] = []
    ratchet_overrun: List[Dict[str, Any]] = []
    for row in conn.execute(
            "SELECT id, rule_text, error_class, enforcer_kind, enforcer_ref,"
            " ratchet, baseline_count, status FROM rule_enforcement"
            " WHERE status = 'active' ORDER BY id").fetchall():
        # **棘輪超出基準**（新增了違規）——人看得見，才有人去清。
        if not int(row["ratchet"] or 0):
            continue
        verdict = check_ratchet(conn, dict(row))
        if verdict.get("ok"):
            continue
        ratchet_overrun.append({
            "id": int(row["id"]),
            "rule_text": row["rule_text"] or "",
            "error_class": row["error_class"] or "",
            "violations": verdict.get("violations"),
            "baseline_count": row["baseline_count"],
            "reason": verdict.get("reason") or "",
        })
    for row in conn.execute(
            "SELECT id, rule_text, error_class, enforcer_ref, status"
            " FROM rule_enforcement WHERE enforcer_kind = 'lint' ORDER BY id").fetchall():
        code = str(row["enforcer_ref"] or "")
        if not code:
            continue
        try:
            lint = conn.execute(
                "SELECT id, status FROM lint_rules WHERE rule_code = ?",
                (code,)).fetchone()
        except sqlite3.DatabaseError:
            # **`lint_rules` 表還沒建**（9.x 未落地）→ 沒有可比對的另一邊。
            break
        if lint is None:
            continue
        lint_status = str(lint["status"] or "")
        if lint_status != str(row["status"] or ""):
            mismatch.append({
                "id": int(row["id"]),
                "rule_text": row["rule_text"] or "",
                "error_class": row["error_class"] or "",
                "enforcer_ref": code,
                "rule_status": str(row["status"] or ""),
                "lint_status": lint_status,
            })
    try:
        retired_lint = conn.execute(
            "SELECT id, rule_code, status FROM lint_rules WHERE status <> 'active'"
            " ORDER BY id").fetchall()
    except sqlite3.DatabaseError:
        retired_lint = []
    for row in retired_lint:
        code = str(row["rule_code"] or "")
        mirror = conn.execute(
            "SELECT id, status FROM rule_enforcement WHERE enforcer_kind = 'lint'"
            " AND enforcer_ref = ?", (code,)).fetchone()
        if mirror is not None and str(mirror["status"] or "") != str(row["status"] or ""):
            mismatch.append({
                "id": int(mirror["id"]),
                "rule_text": "",
                "error_class": "",
                "enforcer_ref": code,
                "rule_status": str(mirror["status"] or ""),
                "lint_status": str(row["status"] or ""),
            })
    return {"expired_waivers": expired, "retire_mismatch": mismatch,
            "ratchet_overrun": ratchet_overrun,
            # **超過物理上限的量測**（10.2b 第 7 問）——
            # 與 10.3 的警告**同一處組裝**（規格寫死：不要建兩份）。
            "measurement_over_limit": measurement_over_limit_items(conn)}


def _upgrade_objects(payload: Any) -> List[Dict[str, Any]]:
    """交件裡的 `enforcement_upgrade`（契約形狀是物件；多型態時可給清單）。"""
    data = payload if isinstance(payload, dict) else {}
    raw = data.get("enforcement_upgrade")
    if isinstance(raw, dict):
        return [raw] if raw else []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _upgrade_field_problems(upgrade: Dict[str, Any],
                            existing_strength: str) -> List[str]:
    """升級物件的**形狀**問題：缺欄位／強度不合法／還是文件級／沒比現有最高強一級。"""
    problems: List[str] = []
    problems.extend("缺 `%s`" % field for field in RULE_UPGRADE_FIELDS
                    if not str(upgrade.get(field) or "").strip())
    strength = str(upgrade.get("strength_level") or "")
    if strength and strength not in RULE_STRENGTH_LEVELS:
        problems.append("強度等級 `%s` 不合法" % strength)
    kind = str(upgrade.get("enforcer_kind") or "")
    if kind and kind not in RULE_ENFORCER_KINDS:
        problems.append("強制方式 `%s` 不合法" % kind)
    if strength == "doc":
        problems.append("強度還是文件級")
    elif strength in RULE_STRENGTH_RANK:
        if RULE_STRENGTH_RANK[strength] <= RULE_STRENGTH_RANK.get(existing_strength, 0):
            problems.append(
                "強度沒比現有最高強度（%s）強一級"
                % (existing_strength or "沒有生效列（視為文件級）"))
    return problems


def enforcement_upgrade_problem(conn: sqlite3.Connection, work: Dict[str, Any],
                                payload: Any, patterns: Iterable[str]
                                ) -> Tuple[List[str], List[Dict[str, str]], List[Dict[str, Any]]]:
    """**第二次出現必須附強制升級**（10.3b）。

    回傳 `(缺口代碼, 逐條解說, 通過的升級物件)`。

    觸發寫死：同型錯誤**計數（含本單這次）至少 2**，而且現有最高強度**還不是架構級**
    → 結案交件必須附強制升級；現有已是架構級 → 免附（引擎查證屬實才放行）。
    """
    gaps: List[str] = []
    details: List[Dict[str, str]] = []
    accepted: List[Dict[str, Any]] = []
    data = payload if isinstance(payload, dict) else {}
    upgrades = _upgrade_objects(data)
    work_id = str(work.get("id") or "")
    claimed_max = bool(data.get("enforcement_max_reached"))

    for pattern in patterns:
        count = count_error_class(conn, pattern, work_id)
        if count < RULE_SECOND_OCCURRENCE_THRESHOLD:
            continue
        existing = strongest_rule(conn, pattern)
        existing_strength = str(existing.get("strength_level") or "") if existing else ""
        if existing_strength == "architecture":
            # **已達最強 → 免附**（引擎查證屬實才放行：查的就是這張總帳）。
            continue
        mine = [item for item in upgrades
                if str(item.get("error_class") or "") == pattern]
        if not mine:
            gaps.append(GAP_RULE_SECOND_OCCURRENCE_NO_UPGRADE)
            if claimed_max:
                details.append({
                    "field": "enforcement_max_reached",
                    "problem": "你說『已達最強』，但總帳裡同型錯誤最高只到「%s」。"
                               % (existing_strength or "沒有生效列"),
                    "standard": "免附只限總帳裡最高強度**真的是架構級**；"
                                "查 `rule_enforcement` 確認後再宣稱。",
                    "example": '"enforcement_max_reached": false ＋ 附真正的升級',
                })
            else:
                details.append({
                    "field": "enforcement_upgrade",
                    "problem": "同型錯誤**第 %d 次出現**了；現在靠「%s」強制，"
                               "這次必須往上爬一級並附機制位置。"
                               % (count, existing_strength or "沒有生效列（文件級）"),
                    "standard": "附 `enforcement_upgrade`（規則一句話、強度等級、"
                                "強制方式、機制位置）；強度順序：文件 < 測試 < "
                                "型別或靜態檢查 < 架構。",
                    "example": '"enforcement_upgrade": {"error_class": "%s",'
                               ' "rule_text": "…", "strength_level": "test",'
                               ' "enforcer_kind": "test", "enforcer_ref": "tests/x.py:test_y"}'
                               % pattern,
                })
            continue
        for upgrade in mine:
            problems = _upgrade_field_problems(upgrade, existing_strength)
            if problems:
                gaps.append(GAP_RULE_ENFORCEMENT_MISSING)
                details.append({
                    "field": "enforcement_upgrade",
                    "problem": "附了強制升級但%s。" % "、".join(problems),
                    "standard": "升級要五欄齊全、強度在測試級以上、"
                                "而且比現有最高強度更強一級。",
                    "example": '"enforcement_upgrade": {"error_class": "%s",'
                               ' "rule_text": "…", "strength_level": "type_lint",'
                               ' "enforcer_kind": "lint", "enforcer_ref": "LNT-001"}'
                               % pattern,
                })
            else:
                accepted.append(upgrade)
    return sorted(set(gaps)), details, accepted


def explain_rule_enforcement(conn: sqlite3.Connection, work: Dict[str, Any],
                             payload: Any) -> List[Dict[str, str]]:
    """退件時**逐條指名**：同型錯誤第幾次出現、現有強制方式是什麼、缺哪一欄。"""
    data = payload if isinstance(payload, dict) else {}
    if str(work.get("work_kind") or "") != WORK_KIND_BUGFIX:
        return []
    patterns = _work_error_patterns(conn, str(work.get("id") or ""))
    gaps, details, _ = enforcement_upgrade_problem(conn, work, data, patterns)
    return details


def _work_error_patterns(conn: sqlite3.Connection, work_id: str) -> List[str]:
    """這張單的清除紀錄裡有哪幾種錯誤型態（逐字沿用的 `pattern`）。"""
    if not work_id:
        return []
    rows = conn.execute(
        "SELECT DISTINCT pattern FROM error_cleanups WHERE work_id = ? ORDER BY pattern",
        (work_id,)).fetchall()
    return [str(row["pattern"] or "") for row in rows if str(row["pattern"] or "")]


#: 回執／context 核對缺口代碼。與 `receipts` 模組的理由代碼**同字串**——
#: 退回時 `GAP_HINTS` 靠這些代碼把「缺哪一項證據、怎麼補齊」講給角色聽。
GAP_RECEIPT_UNVERIFIED = "receipt.unverified"
GAP_RECEIPT_QUERY_FAILED = "receipt.query_failed"
GAP_RECEIPT_MESSAGE_FALLBACK = "receipt.message_fallback"
GAP_RECEIPT_MESSAGE_REUSED = "receipt.message_reused"
GAP_RECEIPT_MESSAGE_ID_MISSING = "receipt.message_id_missing"
GAP_WORK_SUPERSEDED = "work.superseded"

# --- 第一期新增的缺口代碼（2026-12-31 完整規劃）---

#: **6.3a**：建議沒有引用證據編號，或引用了不存在的編號。
GAP_POST_CLOSE_EVIDENCE_REF_MISSING = "post_close.evidence_ref_missing"
#: **7.3b**：某類沒有建議，也沒有宣告「使用者明確不要」。
GAP_POST_CLOSE_DECLINED_UNDECLARED = "post_close.declined_undeclared"
#: **7.5a**：工單種類填了 feature／bugfix／refactor 以外的值。
GAP_WORK_KIND_INVALID = "work.kind_invalid"
#: **7.5b**：修錯誤工單結案前沒有交清除紀錄。
GAP_CLEANUP_MISSING = "cleanup.missing"
#: **7.5b**：清除紀錄沒給搜尋字串。
GAP_CLEANUP_SEARCH_TERMS_MISSING = "cleanup.search_terms_missing"
#: **7.5b**：逐處判定筆數不等於搜到處數。
GAP_CLEANUP_JUDGMENT_INCOMPLETE = "cleanup.judgment_incomplete"
#: **7.5b**：清除數加保留數不等於搜到處數。
GAP_CLEANUP_COUNT_MISMATCH = "cleanup.count_mismatch"
#: **7.5b**：保留正當用法沒寫理由。
GAP_CLEANUP_KEEP_REASON_MISSING = "cleanup.keep_reason_missing"
#: **7.5b**：沒寫永久規則就想結案。
GAP_CLEANUP_RULE_MISSING = "cleanup.rule_missing"
#: **7.5b**：清除後重搜仍有殘留。
GAP_CLEANUP_RESIDUAL_REMAINS = "cleanup.residual_remains"
#: **7.5c**：結案總清漏了某一種錯誤型態。
GAP_CLEANUP_PATTERN_UNACCOUNTED = "cleanup.pattern_unaccounted"
#: **10.9.10**：刪文件判定沒附強制機制編號（守衛／靜態檢查規則／測試三選一）。
GAP_CLEANUP_DOC_DELETE_NO_ENFORCEMENT = "cleanup.doc_delete_no_enforcement"
#: **4.3a**：純取消沒給理由。
GAP_WORK_CANCEL_REASON_MISSING = "work.cancel_reason_missing"
#: **4.4a**：契約依賴的下游工單沒有被明示承認。
GAP_WORK_CONTRACT_DEPENDENT_UNACKED = "work.contract_dependent_unacked"
#: **4.4b**：層歸屬沒有新的接手者。
GAP_WORK_LAYER_OWNER_MISSING = "work.layer_owner_missing"
#: **4.5a**：要改的欄位不在允許清單裡。
GAP_WORK_UPDATE_FIELD_FORBIDDEN = "work.update_field_forbidden"
#: **4.5a**：不是待辦工單就想原地改。
GAP_WORK_UPDATE_NOT_BACKLOG = "work.update_not_backlog"
#: **4.5a**：原地改沒給理由。
GAP_WORK_UPDATE_REASON_MISSING = "work.update_reason_missing"
#: **4.2b**：重規劃不調整工單，卻沒說明為什麼不調整。
GAP_REPLAN_NO_REASON = "replan.no_reason"
#: **9.3**：施工交件沒填靜態檢查結果。
GAP_LINT_RESULT_MISSING = "lint.result_missing"
#: **9.3**：靜態檢查還有違規就交件。
GAP_LINT_VIOLATIONS_REMAIN = "lint.violations_remain"
#: **9.3**：驗收重跑的結果與交件宣稱不符。
GAP_LINT_RESULT_MISMATCH = "lint.result_mismatch"
#: **9.3**：豁免註解沒附理由。
GAP_LINT_WAIVER_NO_REASON = "lint.waiver_no_reason"
#: **10.1b**：高風險工單缺承重事實。
GAP_WORK_LOAD_BEARING_FACT_MISSING = "work.load_bearing_fact_missing"
#: **10.1b**：高風險工單的證明等級低於三級又沒標未證明。
GAP_WORK_PROOF_LEVEL_LOW = "work.proof_level_low"
#: **10.1b**：證明等級與附的依據對不上。
GAP_WORK_PROOF_EVIDENCE_MISSING = "work.proof_evidence_missing"
#: **10.1b**：證明等級不合法（代理不准填五級）。
GAP_WORK_PROOF_LEVEL_INVALID = "work.proof_level_invalid"
#: **10.3b**：第二次出現的同型錯誤沒附強制升級。
GAP_RULE_SECOND_OCCURRENCE_NO_UPGRADE = "rule.second_occurrence_no_upgrade"
#: **10.3b**：附了升級但欄位缺、強度不足。
GAP_RULE_ENFORCEMENT_MISSING = "rule.enforcement_missing"
#: **10.3c**：豁免沒到期日。
GAP_RULE_WAIVER_NO_EXPIRY = "rule.waiver_no_expiry"
#: **10.3c**：豁免沒批准人。
GAP_RULE_WAIVER_NO_APPROVER = "rule.waiver_no_approver"
#: **10.3c**：退場沒理由。
GAP_RULE_RETIRE_REASON_MISSING = "rule.retire_reason_missing"
#: **10.3c**：退場沒批准人。
GAP_RULE_RETIRE_NO_APPROVER = "rule.retire_no_approver"
#: **10.3c**：棘輪基準被調高。
GAP_RULE_RATCHET_BASELINE_RAISE = "rule.ratchet_baseline_raise"
#: **10.3c**：棘輪列缺基準數。
GAP_RULE_RATCHET_BASELINE_MISSING = "rule.ratchet_baseline_missing"
#: **10.5d**：引用的驗證檢查不存在、已過期或沒通過。
GAP_VERIFICATION_STALE_CITED = "verification.stale_cited"
#: **10.5d**：改了涵蓋檔案卻沒引用任何檢查。
GAP_VERIFICATION_REF_MISSING = "verification.ref_missing"
#: **10.5d**：引用了還沒證明「能抓到壞程式」的檢查。
GAP_VERIFICATION_CAN_FAIL_MISSING = "verification.can_fail_missing"
#: **10.5d**：要改弱性質文字但沒附理由或人批准。
GAP_VERIFICATION_PROPERTY_WEAKENED = "verification.property_weakened"
#: **10.5a**：驗證檢查的涵蓋範圍超出白名單。
GAP_VERIFICATION_SCOPE_EXCEEDED = "verification.scope_exceeded"
#: **10.6b**：紀錄的證據指標解不開。
GAP_LOG_EVIDENCE_UNRESOLVABLE = "log.evidence_unresolvable"
#: **10.6b**：取代指向不存在的列、跨輪的列或起始標記列。
GAP_LOG_SUPERSEDE_UNKNOWN = "log.supersede_unknown"
#: **10.6c**：結案對帳漏了清單裡的項目。
GAP_LOG_RECONCILIATION_INCOMPLETE = "log.reconciliation_incomplete"
#: **10.6d**：結案前沒有跨模型審查列（或最新一列不是通過）。
GAP_LOG_REVIEW_MISSING = "log.review_missing"


# --- 第二期新增的缺口代碼（2026-12-31 完整規劃）---

#: **10.9.8**：競賽形狀的回傳缺版本號或方法（整份丟棄，不進退件預算）。
GAP_DISPATCH_RETURN_INCOMPLETE = "dispatch.return_incomplete"

# --- 競賽式選型（2026-12-31 完整規劃 10.7b／10.7c／10.7d／10.7e）---

#: **10.7b**：觸發判準兩條都不成立，或 `trigger_reason` 形狀不對。
GAP_ARENA_TRIGGER_NOT_MET = "arena.trigger_not_met"
#: **10.7c**：評分標準筆數不在 3–5、缺欄位，或權重加總不等於 100。
GAP_ARENA_CRITERIA_INVALID = "arena.criteria_invalid"
#: **10.7d／10.7e**：設定表缺候選模型或評判模型（代理不准自己寫設定表）。
GAP_ARENA_MODEL_UNCONFIGURED = "arena.model_unconfigured"
#: **10.7e**：評判模型與任一候選模型相同（比對前先去頭尾空白、轉小寫）。
GAP_ARENA_JUDGE_SAME_MODEL = "arena.judge_same_model"
#: **10.7e**：分數缺鍵、非整數，或超出 0–100。
GAP_ARENA_SCORE_INVALID = "arena.score_invalid"
#: **10.7e**：嫁接項缺失／空陣列／超過 2 筆／欄位不對。
GAP_ARENA_GRAFT_MISSING = "arena.graft_missing"
#: **10.7b／10.7e**：已評判再開場、已是終態還交件，或同需求第二場進行中。
GAP_ARENA_ALREADY_JUDGED = "arena.already_judged"

# --- 功能地圖與維護迴圈（2026-12-31 完整規劃 10.4b／10.4d）---

#: **10.4b**：標 `verified` 的列，`proof` 五件缺任何一件，或 `matches` 不是真。
GAP_FEATURE_MAP_PROOF_INCOMPLETE = "feature_map.proof_incomplete"
#: **10.4b**：標 `unreachable` 缺前置／嘗試路徑，或標 `blocked` 缺原因。
GAP_FEATURE_MAP_UNREACHABLE_NO_REASON = "feature_map.unreachable_no_reason"
#: **10.4b**：`status` 不合法、同輪功能重名，或副作用是空陣列。
GAP_FEATURE_MAP_STATUS_INVALID = "feature_map.status_invalid"
#: **10.4d**：維護棒改了功能地圖範圍以外的檔案（產品程式）。
GAP_FEATURE_MAP_MAINTENANCE_EDITS_PRODUCT = "feature_map.maintenance_edits_product"
#: **10.4d**：功能地圖某列超過六十天沒實走證明（**健康警告，不是退件**）。
GAP_FEATURE_MAP_STALE = "feature_map.stale"
#: **10.4c**：掃描棒／維護棒退件到上限 → **停派**並進健康警告
#: （**健康警告，不是退件**；附人的出口＝人宣告跳過本輪維護）。
GAP_FEATURE_MAP_REJECTED = "feature_map.rejected"
#: **10.4b**：掃描交件的**形狀錯**（`drift` 不在三值內、`detail` 缺、
#: 盤點棒沒交 `changed`）——引擎記退件時用這支代碼標示「是形狀錯」。
#: 規格沒給掃描波專屬的**交件守衛**代碼 → 形狀錯走「拋 `ValueError`」那條路。
GAP_FEATURE_MAP_SCAN_SHAPE = "feature_map.scan_shape"

# --- 效能數字七問（2026-12-31 完整規劃 10.2b／10.2c）---

#: **10.2a／10.2b**：結論填了四選一以外的值（**形狀錯誤 → 退件**）。
GAP_MEASUREMENT_VERDICT_INVALID = "measurement.verdict_invalid"
#: **10.2b 第 4 問**：工作量填 0 或負數（**形狀錯誤 → 退件**，可以補填）。
GAP_MEASUREMENT_WORKLOAD_INVALID = "measurement.workload_invalid"
#: **10.2b 第 5 問**：跑不到 5 次或沒交替（**形狀錯誤 → 退件**，補跑隨時能做）。
GAP_MEASUREMENT_RUNS_TOO_FEW = "measurement.runs_too_few"
#: **10.2b**：宣稱結論被引擎降級的**總代碼**（**這是改寫，不是退件**）。
GAP_MEASUREMENT_VERDICT_OVERCLAIMED = "measurement.verdict_overclaimed"
#: **10.2b 第 1 問**：缺瓶頸或缺瓶頸證據。
GAP_MEASUREMENT_BOTTLENECK_MISSING = "measurement.bottleneck_missing"
#: **10.2b 第 2 問**：基準或候選沒調校。
GAP_MEASUREMENT_UNTUNED_COMPARISON = "measurement.untuned_comparison"
#: **10.2b 第 3 問**：錯誤數沒查，或查了卻有錯。
GAP_MEASUREMENT_ERRORS_UNCHECKED = "measurement.errors_unchecked"
#: **10.2b 第 4 問**：工作量只有 1 卻宣稱有差異。
GAP_MEASUREMENT_WORKLOAD_TOO_SMALL = "measurement.workload_too_small"
#: **10.2b 第 6 問**：差距小於波動或噪聲底線。
GAP_MEASUREMENT_WITHIN_NOISE = "measurement.within_noise"
#: **10.2b 第 6 問**：波動與噪聲底線都沒填。
GAP_MEASUREMENT_SPREAD_MISSING = "measurement.spread_missing"
#: **10.2b 第 7 問**：候選值優於物理上限。
GAP_MEASUREMENT_OVER_PHYSICAL_LIMIT = "measurement.over_physical_limit"


# ---------------------------------------------------------------- 10.8 卡住偵測看副作用
#
#: **狀態警告代碼**（10.8c）——**不是**退件缺口，是巡檢問題清單的代碼。
#:
#: 卡住判定只看**副作用**（狀態變更／交件被收下／證據登記／檔案指紋變化），
#: 不看執行者自報的進度。
GAP_STUCK_NO_SIDE_EFFECT = "work.stuck_no_side_effect"

#: **卡住門檻（寫死，不准做成設定）**（10.8c）。
#:
#: - 施工棒（`build`／`rework_build`）＝ **4 小時**；
#: - 其他棒（`design`／`acceptance_design`／`verify`／`adjudicate`／
#:   `rework_design`／`rework_acceptance_design`）＝ **2 小時**。
#:
#: **嚴格大於**門檻才標，恰好等於不標。
STUCK_BUILD_THRESHOLD_HOURS = 4
STUCK_OTHER_THRESHOLD_HOURS = 2

#: **日誌代碼**（10.8b／10.8c／10.8d）——人的處置要留得下來。
JOURNAL_STUCK_NO_SIDE_EFFECT = "work.stuck_no_side_effect"
JOURNAL_SIDE_EFFECT_FIELD_IGNORED = "work.side_effect_field_ignored"
JOURNAL_STUCK_CLEARED = "work.stuck_cleared_by_side_effect"
JOURNAL_STUCK_CONTINUED = "work.stuck_continued"
JOURNAL_STUCK_EXECUTOR_REPLACED = "work.stuck_executor_replaced"


# ---------------------------------------------------------------- 10.9.1 前提攻擊

#: **守衛代碼**：工單有待檢驗的前提，交件卻沒附前提檢驗。
GAP_PREMISE_UNCHECKED = "work.premise_unchecked"

#: **觸發時寫的日誌 op**（一次觸發一筆）。
JOURNAL_PREMISE_CHECK_TRIGGERED = "work.premise_check_triggered"

#: **前提檢驗的兩個合法結論**（交件填 `verdict`）。
PREMISE_VERDICT_WRONG = "premise_wrong"
PREMISE_VERDICT_EXECUTION_WRONG = "premise_right_execution_wrong"

#: `works.premise_check` 的 `status` 兩個合法值。
PREMISE_STATUS_PENDING = "pending"
PREMISE_STATUS_DONE = "done"


# ---------------------------------------------------------------- 10.9.2 先手工做第一個再造工具

#: **來源工單未結案或驗收未全過卻標已驗證**（8.8a 的守衛）。
GAP_TOOL_UNVERIFIED_CLAIM = "tool.unverified_claim"

#: **標已驗證卻缺第一個手工實例／缺重跑結果**（10.9.2 的守衛）。
GAP_TOOL_PROOF_MISSING = "tool.proof_missing"

#: **工具登記的形狀不對**（8.8a）：名稱／介面／位置缺一不可。
GAP_TOOL_FIELD_MISSING = "tool.field_missing"

#: **介面超過 200 字**（8.8a）——介面講不清就沒人敢用。
GAP_TOOL_INTERFACE_TOO_LONG = "tool.interface_too_long"

#: **同名重複登記**（8.8a）——工具名稱全表唯一。
GAP_TOOL_DUPLICATE_NAME = "tool.duplicate_name"

#: **引用不存在的工具編號**（8.8b）——建單時就擋，不准記一個沒有的引用。
GAP_TOOL_UNKNOWN = "tool.unknown"

#: 工具介面的字數上限（8.8a）——介面講不清就沒人敢用。
TOOL_INTERFACE_MAX_CHARS = 200

#: **重跑結果的形狀寫死**（四鍵必填，`exit_code` 是整數）。
PROOF_RERUN_KEYS = ("command", "exit_code", "ran_at", "output_digest")


# ---------------------------------------------------------------- 10.9.3 可驗證單位括號

#: **申報已清但檔案還在／結案時舊路徑沒清完**。
GAP_LEGACY_REMAINS = "work.legacy_remains"

#: **括號逾時警告**（健康警告，不是退件缺口）。
GAP_BRACKET_EXPIRED = "work.bracket_expired"

#: **括號期限寫死 24 小時**（不准做成可延長的設定）。
BRACKET_HOURS = 24

#: 交件自填 `bracket_expires_at` 被忽略時留的痕跡。
JOURNAL_BRACKET_EXPIRY_IGNORED = "work.bracket_expiry_ignored"


# ---------------------------------------------------------------- 10.9.4 冪等操作與證據新鮮度

#: **證據太舊**（超過 7 天還拿來結案）。
GAP_EVIDENCE_STALE = "evidence.stale"

#: **新鮮度門檻寫死 7 天**（7×24×3600 秒）——**嚴格大於**才退件。
EVIDENCE_STALE_SECONDS = 7 * 24 * 3600


# ---------------------------------------------------------------- 10.9.5 先分開再串行

#: **同一個檔案同時有兩名施工者在寫**（10.9.5）。
#:
#: 這是**派工時就擋**的守衛（不是事後合併衝突），
#: 也是**巡檢問題清單**用的代碼（同一個代碼兩處用）。
GAP_SHARED_FILE_MULTI_WRITER = "dispatch.shared_file_multi_writer"

#: 派工時發現共享檔案被占用 → 留下「在等誰」的紀錄（journal op）。
JOURNAL_SHARED_FILE_WAIT = "dispatch.shared_file_wait"

#: **預期產出元素像不像「檔案路徑」**（10.9.5 的判準寫死）。
#:
#: - **含斜線** → 像路徑；
#: - **以常見副檔名結尾** → 像路徑；
#: - 其餘（描述文字）→ 不併入比對。
#:
#: 副檔名清單**沿用本檔「具體錨點」認得的那一份**（`_CONCRETE_ANCHOR`）——
#: 那是引擎唯一認得的「檔名」清單，不另外發明第二套。
SHARED_PATH_SUFFIXES: Tuple[str, ...] = (
    ".py", ".html", ".htm", ".js", ".jsx", ".ts", ".tsx",
    ".json", ".md", ".sh", ".yaml", ".yml", ".css", ".txt", ".csv", ".sql",
)


def normalize_shared_path(path: Any, project_root: str = "") -> str:
    """**路徑正規化**（10.9.5）——比對前一律先正規化。

    - 統一斜線方向（`\\` → `/`）；
    - 轉相對路徑（絕對路徑落在專案根內 → 換成相對路徑）；
    - 去掉開頭的 `./`；
    - 沒有路徑 → 空字串（沒有共享檔案）。
    """
    text = _text(path).strip().replace("\\", "/")
    if not text:
        return ""
    root = _text(project_root).strip().replace("\\", "/").rstrip("/")
    if root and os.path.isabs(text):
        real_root = os.path.realpath(os.path.abspath(os.path.expanduser(root)))
        real_text = os.path.realpath(os.path.abspath(os.path.expanduser(text)))
        if real_text == real_root:
            return ""
        if real_text.startswith(real_root + "/"):
            text = real_text[len(real_root) + 1:]
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if not text:
        return ""
    return os.path.normpath(text).replace("\\", "/")


def looks_like_shared_path(text: Any) -> bool:
    """這個字串**像不像檔案路徑**（10.9.5 的判準寫死）。"""
    value = _text(text).strip()
    if not value:
        return False
    if "/" in value:
        return True
    return value.lower().endswith(SHARED_PATH_SUFFIXES)


def expected_output_shared_paths(expected_outputs: Any) -> List[str]:
    """預期產出裡**看起來像路徑**的元素（10.9.5）。

    - 字串元素 → 整個字串就是候選；
    - 物件元素 → 取 `path`（引擎自己的契約就是「指定必交檔案時用
      `{"path": "相對路徑"}`」，見 `prompts.render_decompose_prompt`）；
    - 其餘形狀 → 不是路徑，不併入。
    """
    if isinstance(expected_outputs, str):
        try:
            expected_outputs = json.loads(expected_outputs or "[]")
        except ValueError:
            expected_outputs = []
    out: List[str] = []
    for item in expected_outputs or []:
        if isinstance(item, str):
            candidate: Any = item
        elif isinstance(item, dict):
            candidate = item.get("path")
        else:
            continue
        if not isinstance(candidate, str):
            continue
        if looks_like_shared_path(candidate):
            out.append(candidate)
    return out


def shared_files_of(work: Dict[str, Any], project_root: str = "") -> List[str]:
    """這張單會寫的**共享檔案**（已正規化、排序、去重）。

    = 建單時**宣告**的 `shared_files` ＋ 預期產出裡**看起來像路徑**的元素。
    """
    declared = work.get("shared_files")
    if isinstance(declared, str):
        try:
            declared = json.loads(declared or "[]")
        except ValueError:
            declared = []
    raw: List[str] = [item for item in (declared or [])
                      if isinstance(item, str) and item.strip()]
    raw.extend(expected_output_shared_paths(work.get("expected_outputs")))
    out: List[str] = []
    for path in raw:
        normalized = normalize_shared_path(path, project_root)
        if normalized and normalized not in out:
            out.append(normalized)
    return sorted(out)


# ---------------------------------------------------------------- 10.9.6 驗收綁修補指紋

#: **驗收後產出被改過**（10.9.6）——驗收結論綁定的是被驗的那份內容。
GAP_VERIFY_PATCH_CHANGED = "verify.patch_changed"

#: **施工者與驗收者是同一個人**（10.9.6）——換工作階段不算換人。
GAP_VERIFY_SAME_ACTOR = "verify.same_actor"

#: 檔案不存在時，指紋那一欄填這個（不是雜湊）。
PATCH_FINGERPRINT_MISSING = "MISSING"


def patch_fingerprint(conn: sqlite3.Connection, project_root: str,
                      work: Dict[str, Any]) -> str:
    """**修補指紋**（10.9.6）：驗收結論綁定「被驗的那份產出內容」。

    **算法寫死**：
    1. 讀工單施工結果（`works.build_result`）的產出清單 → 取每筆路徑；
    2. 路徑排序 → 逐筆**重算目前檔案的雜湊**（`store.file_fingerprint`）；
    3. 組裝成「路徑、空字元、雜湊」逐行文字（檔案不存在 → 雜湊填 `MISSING`）；
    4. 整份文字算 sha256 → 就是指紋。

    **產出清單為空 → 指紋是空字串**（該工單不適用本守衛）。
    """
    raw = work.get("build_result") or ""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    outputs = raw.get("outputs")
    if not isinstance(outputs, list):
        outputs = []
    paths: List[str] = []
    for item in outputs:
        if not isinstance(item, dict):
            continue
        path = _text(item.get("path")).strip()
        if path:
            paths.append(path)
    if not paths:
        return ""
    lines: List[str] = []
    for path in sorted(set(paths)):
        digest = PATCH_FINGERPRINT_MISSING
        try:
            absolute = store.resolve_inside(project_root, path)
        except store.PathEscape:
            absolute = ""
        if absolute:
            try:
                _size, digest = store.file_fingerprint(absolute)
            except OSError:
                digest = PATCH_FINGERPRINT_MISSING
        lines.append("%s\0%s" % (path, digest))
    text = "\n".join(lines)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def latest_result_fingerprint(conn: sqlite3.Connection,
                              work_id: str) -> str:
    """**最新一輪驗收結果的指紋**（10.9.6）——沒有就空字串。
    """
    row = conn.execute(
        "SELECT MAX(round) AS r FROM results WHERE work_id = ?", (work_id,)
    ).fetchone()
    if row is None or row["r"] is None:
        return ""
    round_no = int(row["r"])
    rows = conn.execute(
        "SELECT patch_fingerprint FROM results WHERE work_id = ? AND round = ?",
        (work_id, round_no)).fetchall()
    for item in rows:
        value = _text(item["patch_fingerprint"])
        if value:
            return value
    return ""


def actor_identity(conn: sqlite3.Connection, session_id: str) -> str:
    """**「同一個人」的判準**（10.9.6）：**角色 ＋ 簡稱**。

    查不到角色綁定 → 回空字串（呼叫端退回用工作階段編號比對）。
    """
    session = _text(session_id).strip()
    if not session:
        return ""
    row = conn.execute(
        "SELECT role, short_name FROM roles WHERE session_id = ?", (session,)
    ).fetchone()
    if row is None:
        return ""
    return "%s|%s" % (_text(row["role"]), _text(row["short_name"]))


# ---------------------------------------------------------------- 10.9.7 完成標準即全部標準

#: **執行者自己加驗收條款**（10.9.7）——驗收條款就是全部完成標準。
GAP_CHECK_EXECUTOR_ADDED = "check.executor_added"

#: 來源角色：交件者**當下綁定的角色**（查 `roles` 表），不採信交件自填。
SOURCE_ROLE_PLANNER = "PLANNER"


def check_source_role_problem(conn: sqlite3.Connection, work: Dict[str, Any],
                              stage: str, payload: Dict[str, Any],
                              session_id: str) -> str:
    """**執行者不准自加驗收條款**（10.9.7）→ 回缺口代碼（沒有問題回空字串）。

    兩個觸發點：
    1. **驗收設計交件**（`acceptance_design`／`rework_acceptance_design`）
       含**新增**條款、且交件者角色**不是規劃者** → 整份退件。
    2. **施工或驗收交件**（`build`／`rework_build`／`verify`）頂層出現
       `checks` 欄位且含**新增**條款編號 → 退件（引用既有編號不擋）。
    """
    checks = current_checks(conn, work["id"])
    if stage in (ACCEPTANCE_DESIGN, REWORK_ACCEPTANCE_DESIGN):
        added = _new_check_ids(checks, payload.get("checks"))
        if not added:
            return ""
        role = _text(role_of_session(conn, session_id)).upper()
        if role == SOURCE_ROLE_PLANNER:
            return ""
        return GAP_CHECK_EXECUTOR_ADDED
    if stage in (BUILD, REWORK_BUILD, VERIFY):
        added = _new_check_ids(checks, payload.get("checks"))
        if added:
            return GAP_CHECK_EXECUTOR_ADDED
    return ""


def _new_check_ids(current: Dict[str, Dict[str, Any]], raw: Any) -> List[str]:
    """交件裡**新增**的條款編號（目前條款清單裡沒有的）。

    **只認條款編號**——「新增條款」指的是交件裡出現目前清單沒有的編號。
    """
    known = set(current)
    added: List[str] = []
    for item in _as_list(raw):
        if isinstance(item, str):
            check_id = _text(item).strip()
        elif isinstance(item, dict):
            check_id = _text(item.get("id")).strip()
        else:
            continue
        if not check_id or check_id in known:
            continue
        if check_id not in added:
            added.append(check_id)
    return added


def role_of_session(conn: sqlite3.Connection, session_id: str) -> str:
    """**這個 session 當下綁的角色**（查 `roles` 表）——查不到回空字串。
    """
    session = _text(session_id).strip()
    if not session:
        return ""
    row = conn.execute(
        "SELECT role FROM roles WHERE session_id = ?", (session,)).fetchone()
    return _text(row["role"]) if row else ""


def explain_check_source_role(conn: sqlite3.Connection, work: Dict[str, Any],
                              payload: Dict[str, Any],
                              session_id: str) -> List[Dict[str, str]]:
    """**自加條款的逐條說明**（10.9.7）——指名新增了哪幾條、要怎麼補。
    """
    stage = _text(work.get("state"))
    if stage not in (ACCEPTANCE_DESIGN, REWORK_ACCEPTANCE_DESIGN,
                     BUILD, REWORK_BUILD, VERIFY):
        return []
    checks = current_checks(conn, work["id"])
    added = _new_check_ids(checks, payload.get("checks"))
    if not added:
        return []
    if stage in (ACCEPTANCE_DESIGN, REWORK_ACCEPTANCE_DESIGN):
        role = _text(role_of_session(conn, session_id)).upper()
        if role == SOURCE_ROLE_PLANNER:
            return []
        problem = ("新增了驗收條款 %s——**只有規劃者能加完成標準**。"
                   "要加就開問題單請規劃者裁決（不要在交件裡自己加）。"
                   % "、".join(added))
    else:
        problem = ("交件裡出現了新的驗收條款 %s——**這一棒不交條款**。"
                   "照既有的驗收條款做就好；標準不足就開問題單請規劃者裁決。"
                   % "、".join(added))
    return [_explain_detail(GAP_CHECK_EXECUTOR_ADDED, "checks", problem,
                            "驗收條款就是全部完成標準；新增條款只能由規劃者決定。",
                            "交件不要附 `checks`；要加標準請開問題單。")]


# ---------------------------------------------------------------- 10.9.9 盤問分類

#: **實驗題拿去問人**（10.9.9）——能實驗定的事不要問人。
GAP_GRILL_EXPERIMENT_ASKED_HUMAN = "grill.experiment_asked_human"

#: **設計決策缺判準欄位**（10.9.9）——每項決策要附三個判準。
GAP_DESIGN_NOTE_CRITERIA_MISSING = "design_note.criteria_missing"

#: **10.9.9 的第二個軸**：`question_kind`（怎麼定案）。
#:
#: 跟 2.1 的 `kind`（誰來答）是**兩個軸，不要混**：
#: - `kind`＝決策題／事實題（**誰來答**）；
#: - `question_kind`＝實驗題／偏好題（**怎麼定案**）。
INTERVIEW_QUESTION_KINDS_2 = ("experiment", "preference")

#: 設計決策的**四個鍵**（全部必填）。
DESIGN_DECISION_KEYS = ("title", "state_owner", "one_way", "caller_knowledge")


def design_decision_problem(decisions: Any) -> str:
    """**設計決策缺哪個判準**（10.9.9）→ 回一句人看得懂的說明。

    沒有問題回空字串。
    """
    problems: List[str] = []
    for index, item in enumerate(_as_list(decisions)):
        label = "第 %d 筆" % (index + 1)
        if not isinstance(item, dict):
            problems.append("%s：不是一個物件（要 {title, state_owner, one_way, "
                            "caller_knowledge} 四鍵）。" % label)
            continue
        title = _text(item.get("title")).strip()
        label = "第 %d 筆（%s）" % (index + 1, title or "沒寫標題")
        missing: List[str] = [key for key in DESIGN_DECISION_KEYS if key not in item]
        missing.extend(key for key in ("state_owner", "caller_knowledge")
                       if key in item and not _text(item.get(key)).strip())
        if "one_way" in item and not isinstance(item.get("one_way"), bool):
            missing.append("one_way")
        if missing:
            problems.append("%s：缺 %s。" % (label, "、".join(missing)))
    if not problems:
        return ""
    return ("%s：每項設計決策都要填齊四個判準"
            "（title／state_owner／one_way／caller_knowledge）——"
            "缺一項就看不出狀態歸誰管、改不改得回來、呼叫者要知道什麼。"
            % "；".join(problems))


# ---------------------------------------------------------------- 8.2a 規則審查棒

#: **判定只能三種**（8.2a 寫死）：機械可判走守衛、判斷題走技能、
#: 單一事故或已過時走否決（附理由）。
RULE_VERDICTS = ("guard", "skill", "reject")

#: **強度階梯（由強到弱）**（8.2a）：架構 → 型別或靜態檢查 → 測試 → 文件一行。
RULE_STRENGTH_LADDER = ("architecture", "type_lint", "test", "doc")

#: **級別的人可讀說法**（退件訊息要指名缺哪一級）。
RULE_LEVEL_LABELS = {
    "architecture": "architecture（架構：讓錯誤寫不出來）",
    "type_lint": "type_lint（型別或靜態檢查）",
    "test": "test（測試）",
    "doc": "doc（文件一行）",
}

#: **修法動詞**（8.2a）：型別或靜態檢查級的錯誤訊息要寫明怎麼改
#: （不准只寫「不合法」）。
RULE_FIX_VERBS = ("改用", "改成", "不要用")

#: **升級門檻**（8.2a 寫死）：出現 ≥3 次且跨 ≥2 張工單（或人裁示 `human_override=1`）。
RULE_GUARD_MIN_OCCURRENCES = 3
RULE_GUARD_MIN_WORK_COUNT = 2

#: **文件級失效的次數門檻**（8.7a 寫死）：2 次就不再准判技能。
RULE_DOC_FAILED_TWICE = 2

#: **8.2a 的缺口代碼**（規則審查棒退件用）。
#:
#: - `rule.unjudged`：漏判一筆候選（或那筆判定不算數）。
#: - `rule.weaker_reason_missing`：選了較弱的一級，沒逐級寫明更強級別的理由。
#: - `rule.error_message_no_fix`：型別或靜態檢查級的錯誤訊息沒寫修法。
#: - `rule.strength_mismatch`：強度級別不合法（判技能只准 `doc`）。
#: - `rule.threshold_not_met`：判守衛但沒達到升級門檻。
#: - `rule.doc_failed_twice`：文件級已失效兩次，還想再判技能。
GAP_RULE_UNJUDGED = "rule.unjudged"
GAP_RULE_WEAKER_REASON_MISSING = "rule.weaker_reason_missing"
GAP_RULE_ERROR_MESSAGE_NO_FIX = "rule.error_message_no_fix"
GAP_RULE_STRENGTH_MISMATCH = "rule.strength_mismatch"
GAP_RULE_THRESHOLD_NOT_MET = "rule.threshold_not_met"
GAP_RULE_DOC_FAILED_TWICE = "rule.doc_failed_twice"

#: **候選類別**（10.9.11 寫死）：`general` 一般／`safety` 安全。
#:
#: 安全類＝涉及權限、刪除、對外發送、付款、憑證。
RULE_CATEGORIES = ("general", "safety")

#: **安全類**（10.9.11）：安全類不自動跳過任何一段。
RULE_CATEGORY_SAFETY = "safety"

#: **10.9.12 字數預算**（寫死）：決策 × 300 ＋ 風險 × 100，總上限 2000。
HUMAN_DOC_DECISION_BUDGET = 300
HUMAN_DOC_RISK_BUDGET = 100
HUMAN_DOC_BUDGET_CAP = 2000

#: **10.9.12 圖表上限**（寫死）：至多 2 個，圖表標題不計字數。
HUMAN_DOC_CHART_LIMIT = 2


def stronger_rule_levels(level: str) -> List[str]:
    """**比某一級更強的級別**（由強到弱；`architecture` 上面沒有更強的）。

    選了較弱的一級 → 這幾級都要在 `weaker_reasons` 裡逐級寫明理由（8.2a）。
    """
    name = _text(level).strip()
    if name not in RULE_STRENGTH_LADDER:
        return list(RULE_STRENGTH_LADDER)
    return list(RULE_STRENGTH_LADDER[:RULE_STRENGTH_LADDER.index(name)])


def rule_threshold_met(candidate: Optional[Dict[str, Any]]) -> bool:
    """**這條候選夠不夠格升級成守衛**（8.2a 的門檻）。

    門檻寫死：出現 ≥3 次且跨 ≥2 張工單，**或**人裁示過（`human_override=1`）。
    """
    if not candidate:
        return False
    if int(candidate.get("human_override") or 0):
        return True
    return (int(candidate.get("occurrences") or 0) >= RULE_GUARD_MIN_OCCURRENCES
            and int(candidate.get("work_count") or 0) >= RULE_GUARD_MIN_WORK_COUNT)


def check_rule_judgment(item: Any,
                        candidate: Optional[Dict[str, Any]] = None) -> List[str]:
    """**規則審查一筆判定的守衛**（8.2a 的強度階梯與門檻）。

    回缺口代碼清單（沒有問題回空清單）。

    **判定寫死**：

    - `verdict` 只能是 `guard`／`skill`／`reject`；不在這三種裡＝**這筆不算判定**。
    - 判 `reject` 必須附理由（`reject_reason`）；沒附＝**這筆不算判定**。
    - 判 `guard`／`skill` 必須給 `strength_level`（四級之一）。
    - 選的不是最強的 `architecture` → `weaker_reasons` 必須**逐級涵蓋**
      所有更強級別（鍵是級別名，值是一句理由）。
    - `strength_level='type_lint'` → `error_message_fix` 必填且要含修法動詞。
    - 判 `skill` → `strength_level` 只能是 `doc`（判斷題本來就落在文件級）。
    - 判 `guard` → 要達門檻（`occurrences` ≥3 且 `work_count` ≥2，或人裁示）。
    - 候選 `recurrence_after_doc` ≥2 時判 `skill` → 文件級已失效兩次。
    """
    if not isinstance(item, dict):
        return [GAP_RULE_UNJUDGED]
    verdict = _text(item.get("verdict")).strip()
    if verdict not in RULE_VERDICTS:
        return [GAP_RULE_UNJUDGED]
    if verdict == "reject":
        # **判否決必須附理由**（8.2a）——沒附理由＝這筆不算數。
        if not _text(item.get("reject_reason")).strip():
            return [GAP_RULE_UNJUDGED]
        return []
    level = _text(item.get("strength_level")).strip()
    if level not in RULE_STRENGTH_LADDER:
        return [GAP_RULE_STRENGTH_MISMATCH]
    if verdict == "skill" and level != "doc":
        return [GAP_RULE_STRENGTH_MISMATCH]
    gaps: List[str] = []
    reasons = item.get("weaker_reasons")
    reasons = reasons if isinstance(reasons, dict) else {}
    missing = [lv for lv in stronger_rule_levels(level)
               if not _text(reasons.get(lv)).strip()]
    if missing:
        gaps.append(GAP_RULE_WEAKER_REASON_MISSING)
    if level == "type_lint":
        fix = _text(item.get("error_message_fix")).strip()
        if not fix or not any(verb in fix for verb in RULE_FIX_VERBS):
            gaps.append(GAP_RULE_ERROR_MESSAGE_NO_FIX)
    if verdict == "guard" and not rule_threshold_met(candidate):
        gaps.append(GAP_RULE_THRESHOLD_NOT_MET)
    if verdict == "skill" and candidate is not None:
        if int(candidate.get("recurrence_after_doc") or 0) >= RULE_DOC_FAILED_TWICE:
            gaps.append(GAP_RULE_DOC_FAILED_TWICE)
    # **10.9.11 守衛代碼一**：判升級（守衛／技能）要附**反例與信心**。
    # 判否決在上面就已經回傳了 → 否決不要求反例與信心。
    if rule_counterexample_problem(item):
        gaps.append(GAP_RULE_COUNTEREXAMPLE_MISSING)
    # **10.9.11 守衛代碼二**：安全類候選升級**必須有人裁示**
    # （信心再高也不豁免）。
    if rule_safety_problem(item, candidate):
        gaps.append(GAP_RULE_SAFETY_NEEDS_HUMAN)
    return gaps


def rule_confidence_value(raw: Any) -> Optional[float]:
    """**信心值**（10.9.11 寫死：0 至 1 的小數）。

    讀不出合法數值回 `None`（缺值或超界都算不合法）。
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        text = _text(raw).strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    if value < 0.0 or value > 1.0:
        return None
    return value


def rule_counterexample_problem(item: Any) -> Dict[str, str]:
    """**10.9.11 守衛代碼一**：判升級缺反例或缺信心 → 說明缺哪一個。

    回空字典＝沒問題。**判否決不查這裡**（否決不要求反例與信心）。
    """
    if not isinstance(item, dict):
        return {}
    if not _text(item.get("counterexample")).strip():
        return {
            "field": "counterexample",
            "problem": "這條要升級的規則**沒寫反例**——"
                       "不知道它會誤擋什麼正當情況。",
            "standard": "寫出這條規則會誤擋或不適用的正當情況（一句話）。",
            "example": '"counterexample": "會誤擋沒有舊路徑的專案"',
        }
    if rule_confidence_value(item.get("confidence")) is None:
        if _text(item.get("confidence")).strip():
            problem = ("**信心不合法**——要的是 0 至 1 的小數"
                       "（現在填的是 %s）。" % _text(item.get("confidence")).strip())
        else:
            problem = "這條要升級的規則**沒寫信心**——不知道提出者有多確定。"
        return {
            "field": "confidence",
            "problem": problem,
            "standard": "信心寫 0 至 1 的小數；寫不出反例就把信心填低並說明。",
            "example": '"confidence": 0.8',
        }
    return {}


def rule_safety_problem(item: Any,
                        candidate: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """**10.9.11 守衛代碼二**：安全類候選升級**必須有人裁示**。

    **安全類的判定**：候選本身標 `category='safety'`，
    或這次判定把它標成安全類 → 都要人裁示。
    **信心再高也不豁免。**
    """
    if not isinstance(item, dict):
        return {}
    candidate = candidate if isinstance(candidate, dict) else {}
    candidate_category = _text(candidate.get("category") or "").strip()
    item_category = _text(item.get("category") or "").strip()
    if (candidate_category != RULE_CATEGORY_SAFETY
            and item_category != RULE_CATEGORY_SAFETY):
        return {}
    if _int_value(candidate.get("human_override")):
        return {}
    return {
        "field": "human_override",
        "problem": "這是**安全類**候選（權限、刪除、對外發送、付款、憑證）"
                   "——升級必須先請人裁示，**不准自己放行**"
                   "（信心再高也不豁免）。",
        "standard": "先請人裁示這條安全規則要不要成立；裁示過才准判升級。",
        "example": '先請人裁示（把 `human_override` 設成 1）再判 "verdict": "guard"',
    }


def _int_value(raw: Any) -> int:
    """**讀整數**（讀不出來當 0）。"""
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    text = _text(raw).strip()
    if not text:
        return 0
    try:
        return int(float(text))
    except ValueError:
        return 0


def explain_rule_judgment_gaps(item: Any, candidate: Optional[Dict[str, Any]],
                               gaps: List[str]) -> List[Dict[str, str]]:
    """**規則審查退件的逐條說明**（8.2a）——指名缺哪一級、缺什麼、怎麼補。"""
    details: List[Dict[str, str]] = []
    verdict = _text((item or {}).get("verdict")).strip() if isinstance(item, dict) else ""
    level = _text((item or {}).get("strength_level")).strip() if isinstance(item, dict) else ""
    for gap in gaps:
        if gap == GAP_RULE_WEAKER_REASON_MISSING:
            reasons = (item or {}).get("weaker_reasons")
            reasons = reasons if isinstance(reasons, dict) else {}
            missing = [lv for lv in stronger_rule_levels(level)
                       if not _text(reasons.get(lv)).strip()]
            details.append({
                "field": "weaker_reasons",
                "problem": "缺 %s 這幾級的理由。"
                           % "、".join(RULE_LEVEL_LABELS.get(lv, lv) for lv in missing),
                "standard": "選了較弱的一級，就要逐級寫明上面每一級為什麼做不到。",
                "example": '{"architecture": "改介面會動到公開 API，成本不划算",'
                           ' "type_lint": "這個型別擋不住同型錯誤"}',
            })
        elif gap == GAP_RULE_ERROR_MESSAGE_NO_FIX:
            details.append({
                "field": "error_message_fix",
                "problem": "型別或靜態檢查級的錯誤訊息沒寫修法"
                           "（要含「改用」「改成」「不要用」其中之一）。",
                "standard": "錯誤訊息必須寫明怎麼改，不准只寫「不合法」。",
                "example": '"這裡要改用 pathlib.Path"',
            })
        elif gap == GAP_RULE_STRENGTH_MISMATCH:
            if verdict == "skill":
                problem = ("判技能就只能填 `doc`（判斷題本來就落在文件級）——"
                           "能做更強就該判 `guard`。")
            else:
                problem = ("`strength_level` 只能是 %s。"
                           % "／".join(RULE_STRENGTH_LADDER))
            details.append({
                "field": "strength_level",
                "problem": problem,
                "standard": "機械可判的升級為守衛，判斷題留在技能文件。",
                "example": '"strength_level": "doc"',
            })
        elif gap == GAP_RULE_THRESHOLD_NOT_MET:
            details.append({
                "field": "verdict",
                "problem": "這條候選還沒達到升級門檻"
                           "（出現要 ≥%d 次且跨 ≥%d 張工單，或人裁示）。"
                           % (RULE_GUARD_MIN_OCCURRENCES, RULE_GUARD_MIN_WORK_COUNT),
                "standard": "防單一事故立規：改判 `skill`／`reject`，或請人裁示。",
                "example": '"verdict": "reject", "reject_reason": "單一事故"',
            })
        elif gap == GAP_RULE_DOC_FAILED_TWICE:
            details.append({
                "field": "verdict",
                "problem": "這條的文件級已經失效兩次——再寫一條筆記沒用。",
                "standard": "改判 `guard`（往上走一級）或 `reject` 附理由。",
                "example": '"verdict": "guard", "strength_level": "test"',
            })
        elif gap == GAP_RULE_COUNTEREXAMPLE_MISSING:
            problem = rule_counterexample_problem(item)
            details.append({
                "field": problem.get("field") or "counterexample",
                "problem": problem.get("problem") or "判升級要附反例與信心。",
                "standard": problem.get("standard") or "反例寫一句、信心寫 0 至 1。",
                "example": problem.get("example") or '"counterexample": "...", "confidence": 0.8',
            })
        elif gap == GAP_RULE_SAFETY_NEEDS_HUMAN:
            problem = rule_safety_problem(item, candidate)
            details.append({
                "field": problem.get("field") or "human_override",
                "problem": problem.get("problem") or "安全類候選升級必須有人裁示。",
                "standard": problem.get("standard") or "先請人裁示再判升級。",
                "example": problem.get("example") or "先請人裁示再交這筆判定",
            })
        else:
            details.append({
                "field": "verdict",
                "problem": "這筆判定不算數：判定只能是 %s；判否決必須附理由。"
                           % "／".join(RULE_VERDICTS),
                "standard": "逐筆候選都要有有效判定。",
                "example": '{"candidate_id": 1, "verdict": "guard",'
                           ' "strength_level": "architecture"}',
            })
    return details


#: 缺口代碼 → **人／角色看得懂的說明**（含缺哪個欄位與可行下一步）。
#:
#: 規格第 5 節：「所有硬拒絕回傳**穩定缺口代碼、缺哪個欄位與可行下一步**」——
#: 光有代碼不夠，角色看不懂就改不對。
GAP_HINTS: Dict[str, str] = {
    GAP_WORK_SUPERSEDED: (
        "這張工單已被新工單取代（需求或做法變了）——不要在它上面繼續施工或交件；"
        "照新需求開新工單就好。"),
    GAP_REQUIREMENT_UNCONFIRMED: "需求還沒有人確認——要先由人確認需求。",
    GAP_REQUIREMENT_UNKNOWN: "指向的需求不存在。",
    GAP_GRILL_INTERVIEW_MISSING: (
        "這條需求**還沒交 GRILL ME 訪談紀錄**——要先交"
        "（`fbflow_grill_notes_complete`：幾輪問了什麼、使用者怎麼答、"
        "還有什麼沒問完）才能確認。"),
    GAP_GRILL_SHAPE_INVALID: (
        "訪談紀錄的形狀不對——照契約交："
        "{\"rounds\":[{\"questions\":[{\"id\",\"question\",\"recommendation\",\"answer\"}],"
        "\"open\":[],\"assumptions\":[]}]}。"),
    GAP_GRILL_NO_QUESTIONS: (
        "訪談紀錄裡**一題都沒有**——沒有問過就交不了件"
        "（要嘛寫出這輪問了什麼，要嘛就別交這一輪）。"),
    GAP_GRILL_QUESTION_UNANSWERED: (
        "有題目**沒有使用者的回答**——每一題都要記下使用者的**原話**"
        "（沒回答的題不算問過；使用者只回「同意」就照寫「同意」）。"),
    GAP_GRILL_OPEN_QUESTIONS: (
        "還有**沒問完**的點（`open` 非空）——**不擋你收尾**"
        "（訪談結束由 PLANNER 判斷），但**人會在確認之前看到你寫的東西**"
        "→ 誠實寫出來，不要藏。"),
    GAP_GRILL_ASSUMPTIONS_UNRESOLVED: (
        "還有**你當成真的、但使用者沒講過的假設**（`assumptions` 非空）"
        "——**不擋你收尾**，但**人會在確認之前看到**"
        "→ 誠實寫出來，不要藏。"),
    GAP_GRILL_COVER_UNKNOWN: (
        "`covers` 裡有不存在的需求 id——**只列真的存在的需求**"
        "（先 `fbflow_read(target_kind=\"requirement\")` 或看正本確認 id）。"
        "（這一條是**資料寫錯**，會擋。）"),
    GAP_GRILL_TARGET_NOT_COVERED: (
        "這一棒被派去訪談的需求**沒有出現在 `covers` 裡**——"
        "**不擋你收尾**，但那一條需求還是「未確認且未訪談」"
        "→ 下一趟會再被派一棒訪談。"
        "（你既然問了它，就把它的 id 放進 `covers`；"
        "這一場訪談可以涵蓋**多條**需求，不要拆成很多場。）"),
    GAP_GRILL_BLOCK_UNKNOWN: (
        "題目的 `blocked_by` 指向**不存在的題目編號**——"
        "`blocked_by` 只能填**同一場訪談裡真的有的**題目 `id`"
        "（沒有前置就填 `[]`）。"
        "照契約把那一欄改成真的題目編號再交。"),
    GAP_GRILL_BLOCK_CYCLE: (
        "題目互相擋**成環**了（甲擋乙、乙擋甲，含多題環）——"
        "**先答的那題不能被後答的那題擋**。"
        "請把 `blocked_by` 改成**沒有環**的順序（哪題先問就讓後面的題擋前面的題）。"),
    GAP_GRILL_RECOMMENDATION_MISSING: (
        "這是**決策題**（`kind='decision'`）卻**沒有建議答案**——"
        "要人拍板的題目，你得先給建議答案（`recommendation`），"
        "人才能「照著建議答」或「改你的建議」。"
        "（事實題 `kind='fact'` 的 `recommendation` 可以是空字串。）"),
    GAP_GRILL_FACT_WITHOUT_SOURCE: (
        "這是**事實題**（`kind='fact'`）卻**沒有查證來源**——"
        "事實自己查，不要拿去問人。"
        "查到了就填 `source`（寫明查了**哪個檔案**或**哪條指令**），"
        "`answer` 填**查到的事實**，不是人的原話。"),
    GAP_GLOSSARY_DEFINITION_CONFLICT: (
        "詞彙表裡**這個術語已經有另一個定義**——**整場交件退回**"
        "（不會偷偷覆蓋你的版本）。"
        "**先跟人確認哪一個定義才對**；確定要用新的，"
        "就改用**詞彙修訂工具**（fbflow_glossary_revise：term／definition／reason）"
        "把舊定義改掉，再重新交件。"
        "（要嘛就沿用詞彙表裡既有的定義，那就不用交這個術語。）"),
    GAP_DECISION_ALTERNATIVES_MISSING: (
        "決策紀錄**沒有被否決的替代方案**——「真的是取捨」才寫得成決策紀錄。"
        "`alternatives` 至少要有一筆**非空字串**"
        "（寫得出「也考慮過 X，但因為 Y 沒選」）。"),
    GAP_DECISION_COST_MISSING: (
        "決策紀錄**沒寫改主意的成本**——"
        "`cost_to_reverse` 要用一句話說明「之後要改主意要付什麼代價」。"
        "（成本低到隨便改的，那件事就不值得寫成決策紀錄。）"),
    GAP_DECISION_REASON_MISSING: (
        "決策紀錄**沒寫為什麼這樣選**——`reason` 要說明理由，"
        "否則後人只會看到結論、看不到道理（那正是決策紀錄要解決的問題）。"),
    GAP_TICKET_RESEARCH_WITHOUT_GRILLING: (
        "這是**查資料票**，但**沒有任何訪談票被它擋著**——"
        "查資料是為了餵訪談決策，查完沒人用就是白查。\n"
        "要嘛先把被這張票擋著的訪談票開出來（`blocked_by` 指向本票），"
        "要嘛這張票本來就不該是查資料票。"),
    GAP_TICKET_HUMAN_EVIDENCE_MISSING: (
        "這張票**要人參與**（訪談／原型）→ 解決時**必須附人的證據**"
        "（`human_evidence`：人的原話或確認紀錄）。\n"
        "**代理不准代答**——把人的原話記下來再交。"),
    GAP_TICKET_ANSWER_MISSING: (
        "解決時**沒記下事實**——`answer` 要寫清楚"
        "（資料放哪個路徑、幾列、權限開通了沒…）。\n"
        "**所有型別都適用**：查完要寫查到什麼、要人給的要寫人給了什麼。"),
    GAP_TICKET_ALREADY_CLOSED: (
        "這張票**已經是終態**（已解決或已關閉）→ 不准再改它的狀態。\n"
        "要繼續討論就**開新票**。"),
    GAP_TICKET_ALREADY_CLAIMED: (
        "這張票**現在領不走**：已經被領走，或**前置票還沒解決**"
        "（前置票要全部 `resolved` 才輪得到這張）。\n"
        "先去看前置票的狀態，別重複領。"),
    GAP_TICKET_ONE_PER_DISPATCH: (
        "這一棒**已經解過一張決策票**了——**一棒一票**。\n"
        "（查資料票可以並行：查資料是為了餵別人的訪談票。）\n"
        "要解另一張 → 交回去，等下一棒。"),
    GAP_MAP_CHART_RESOLVES_TICKET: (
        "畫地圖棒**不准解決任何票**——你交件裡的票帶了 `answer` 或 "
        "`status=\"resolved\"`。\n"
        "把那些 `answer`／`status` 拿掉：票開出來就是待處理（`status=\"open\"`），"
        "答案留給**解票那一棒**寫（`fbflow_ticket_resolve`）。"),
    GAP_MAP_NO_FOG: (
        "**沒有迷霧就不要建地圖**——`fog` 是空的、票也不超過 3 張，"
        "那條路**直接拆單**就好（別走探路層）。\n"
        "真的要走探路 → 要嘛寫出**至少一筆迷霧**（哪些地方還看不清，"
        "一句話一件），要嘛開出**超過 3 張**票。"),
    GAP_MAP_BLOCK_UNKNOWN: (
        "票的 `blocked_by` 指向**同一份交件裡不存在的暫時編號**。\n"
        "`blocked_by` 只能填這批票裡真的有的那一張（用它的 `id`，"
        "或它在 `tickets` 陣列裡的序號）；**沒有前置就填 `[]`**。"),
    GAP_MAP_BLOCK_CYCLE: (
        "票互相擋**成環**了（甲擋乙、乙擋甲，含多張的環）——"
        "**先答的那張不能被後答的那張擋**。\n"
        "請把 `blocked_by` 改成**沒有環**的順序（哪張先處理，就讓後面的擋前面的）。"),
    GAP_MAP_FOG_TOO_SHARP: (
        "這條迷霧**講得太鋒利**了（描述裡**同時**有問號「？」／「?」"
        "**和**選項字樣「還是」／「或」）→ 那已經是一個**要人拍板的問題**，"
        "不該留著當迷霧。\n"
        "**兩種改法**：① 開成**決策票**（放進 `tickets`，把這個問題寫成 `question`）；"
        "② 把描述改寫成**不含問號、不含「還是」／「或」**的一句陳述"
        "（例：「使用者回覆的時機還沒定下來」）。\n"
        "（這個判斷是文字啟發式、**會誤判**——照上面任一種改法就不會再被擋。）"),
    GAP_MAP_FOG_UNACCOUNTED: (
        "三個陣列（`graduate`／`out_of_scope`／`still_fog`）合起來"
        "**沒有涵蓋全部還在迷霧中的項目**——有一筆漏掉了。\n"
        "每一筆還在迷霧中的項目都要在這三個陣列裡**各出現一次**："
        "畢業成票（`graduate`）／確定不做（`out_of_scope`）／"
        "還是不鋒利（`still_fog`，要寫一句為什麼）。漏的補上再交。"),
    GAP_CHECK_REQUIREMENT_UNKNOWN: "這條 check 指到的需求不存在；每條 check 必須指向一條已確認需求。",
    GAP_SOLUTIONS_COUNT: "solutions 至少要 2 案。",
    "solution.priority_invalid": "請交最快達到驗收（fastest）與限制內整體最佳（best）各一案。",
    GAP_SOLUTION_TOO_SIMILAR: "兩案實質相同（成本與修改範圍都一樣）；至少要有一處不同。",
    GAP_SOLUTION_FIELD_MISSING: "有案子缺欄位；每案都要有 approach、cost、change_scope、effort、risk、verifiable_by。",
    GAP_SOLUTION_NOT_CONCRETE: (
        "解法要寫成**可實作的指示**，不是空泛建議：每案至少指認一個具體東西——"
        "檔案路徑（如 app/web/search.html）、端點（如 GET /api/v1/articles/search）、"
        "資料形狀（如欄位名／JSON 結構）、或可跑的指令（如 pytest tests/test_x.py）。"
        "只寫「做一個搜尋頁」「用元件拼一拼」這種指不出東西的描述會被退。"),
    GAP_SELECTION_MISSING: "缺 selection（選了哪一案、為什麼、為什麼不要其他案）。",
    GAP_SELECTION_UNKNOWN_SOLUTION: "selection.solution_id 指向不存在的方案。",
    "check.duplicate_id": "同一工單內的驗收項目 ID 必須唯一。",
    "output.expected_path_missing": "本工單 expected_outputs 中指定的 path 缺少對應產物。",
    "check.requirement_mismatch": "驗收項目必須連到本工單的需求。",
    GAP_CHECKS_MISSING: "缺 checks（至少一條）。",
    GAP_ACCEPTANCE_NOT_DESIGNED: (
        "這張工單的答案卷（checks 表）是空的：「定驗收方式」那一關的欄位還沒人填過"
        "（重工路 rework_build→verify 會跳過 acceptance_design，答案卷就從來沒建出來）。"
        "引擎已把工單退回 acceptance_design——請以 PLANNER 身分補齊："
        "「選哪一案、為什麼」＋每條 check 的 id/requirement_id/method/scope/threshold"
        "/evidence/required/execution_kind。補完才進 verify；verify 不收自由格式的結果，"
        "結果的 id 必須就是 checks 表的題號（整張單不該有空白欄位）。"
    ),
    GAP_CHECK_FIELD_MISSING: (
        "有 check 缺欄位或形狀不對；每條要有 id、requirement_id、method、scope、threshold、"
        "evidence、required、execution_kind。"
        "`evidence` 填字串或指紋物件 {path, size, sha256}（物件要有 path）。"),
    GAP_CHECK_LAYER_MISSING: (
        "有 check 沒標驗證層級——每條要標 logic（邏輯）／chain（鏈路）／output（產出）"
        "哪一層，以及用什麼方式取證（mock／真打／人工看）。"),
    GAP_CHECK_LAYER_NOT_IN_WORK: (
        "有 check 的層級不在這張工單宣告的層裡——這張單只宣告驗它宣告的層；"
        "驗了不歸屬的東西等於沒人負責。"),
    GAP_CHECK_CHAIN_MOCKED: (
        "有鏈路層的 check 用 mock 取證——mock 只能驗「比對程式碼存在」，驗不了鏈路"
        "（實例 W-010：鏈路層沒人負責、驗收 PASS 但上線即壞）。鏈路層必須真打。"),
    GAP_LAYER_INVALID: "驗證層級不合法——只有 logic（邏輯）／chain（鏈路）／output（產出）三層。",
    GAP_LAYER_MISSING: "沒宣告驗證層級——要驗到哪一層必須寫清楚。",
    GAP_LAYER_NOT_DECLARED: "這張單的層級不在需求宣告的層裡——層級屬於需求，不在切單時自決。",
    GAP_LAYER_CONFLICT: "成功條件的措辭跟宣告的層級打架（鏈路字樣卻只宣告邏輯層）。",
    GAP_LAYER_UNCOVERED: "需求宣告的某一層沒有任何工單負責——沒有歸屬＝責任真空。",
    GAP_LAYER_OWNERSHIP_MISSING: "需求宣告但這張單不驗的層，必須指明歸屬哪張工單。",
    GAP_CHECK_THRESHOLD_LOWERED: "門檻被降低了——不得降低門檻。",
    GAP_CHECK_REQUIRED_DOWNGRADED: "required 被改成 false——不得把必驗項目拿掉。",
    GAP_CHECK_RESULT_DELETED: "已存在的驗收結果被刪了。",
    GAP_CHECK_MANUAL_NEEDS_MISSING: (
        "宣告成待人測（execution_kind=manual）的 check 必須寫明 **manual_needs**"
        "（需要什麼真實資源：一個可收信的信箱／SMTP 帳號密碼／API 金鑰…）"
        "與 **manual_how**（人怎麼測：功能完成後做哪幾步）。"
        "沒有這兩句，人拿到待人測清單也不知道要備什麼、要怎麼測。"),
    GAP_CHECK_NEEDS_USER_WITH_TEST: (
        "這條 check 宣告成 **execution_kind=test**（引擎在開發流程要真的跑），"
        "但 **needs_user** 寫了它需要人給的關鍵資料——**這兩件事互相矛盾**。\n"
        "需要人給資料的條款（真實信箱／SMTP 帳號／API 金鑰／使用者的端點…）"
        "**不能排在開發階段**：它會讓工作流在**沒有任何錯誤**的情況下停下來等人。\n"
        "請改成 **`execution_kind=manual` ＋ `manual_needs` ＋ `manual_how`**——"
        "引擎把它列進待人測清單，開發流程不判定，功能全部完成後由人測。\n"
        "（若你其實造得出測試資料——本地 mock／本機暫存 DB／不可連的本地端口——"
        "就把 `needs_user` 留空，並在 method 寫清楚資料從哪來。）"),
    GAP_CHECK_NEEDS_USER_UNDECLARED: (
        "這條 check 的 method／scope 提到**要人給的真實資源**"
        "（信箱／SMTP 帳號／API 金鑰／使用者的端點…）。\n"
        "請明確宣告 **`needs_user`**：不需要就填空字串（並說明資料從哪來："
        "本地 mock／暫存 DB／不可連的本地端口…）；"
        "需要就寫清楚要什麼，並把 `execution_kind` 改成 **manual**"
        "（＋ `manual_needs`／`manual_how`）。\n"
        "**引擎不猜**——這種條款放進開發流程就會在沒有錯誤的情況下把流程卡住。"),
    GAP_CHECK_INPUT_TICKET_MISSING: (
        "這條 check 宣告了**要人給的關鍵資料**（`needs_user` 非空）"
        "→ 必須同時給 **`input_ticket_id`**，而且那張票要**真的存在**、"
        "**型別是 `task`（手工準備票）**。\n"
        "**為什麼要票**：`needs_user` 只是自由文字，沒有狀態、沒有追蹤、"
        "給了沒人跑；掛一張手工準備票才有狀態、才看得到資料到底來了沒"
        "（投放偵測與補驗棒都靠它，見 5.4）。\n"
        "**怎麼補**：先用 `fbflow_input_ticket_create`（`requirement_id` 指需求）"
        "開一張手工準備票"
        "（需求沒掛地圖時引擎會自動建一張只有這張票的地圖），"
        "再把票編號填進 `input_ticket_id`。\n"
        "（一張票可以被多條條款引用——一次投放解多條。）"),
    GAP_CHECK_FIXTURE_UNDECLARED: (
        "這條 check 是**自動測試**（`execution_kind=test`）而且驗的是"
        "**邏輯層或產出層** → 必須宣告 **`fixture_kind`**。\n"
        "只能二選一：`synthetic`（自製假資料）／`sample`（去識別化真實樣本）。\n"
        "**為什麼要宣告**：沒有假資料來源的條款＝沒人知道它拿什麼資料測"
        "→ 測不跑、還是會過，驗收就是假的。\n"
        "（鏈路層不走這條：鏈路層要嘛真打，要嘛歸屬整合驗收單。）"),
    GAP_CHECK_FIXTURE_SOURCE_MISSING: (
        "這條 check 宣告 **`fixture_kind='sample'`（去識別化真實樣本）**"
        "→ 必須附 **`fixture_source`**（樣本路徑或來源說明）。\n"
        "**為什麼要來源**：樣本從哪來、怎麼去識別的，要寫得出來"
        "→ 否則「樣本」只是個藉口，測的還是假資料。\n"
        "（`synthetic` 不需要 `fixture_source`——那是自己造的。）"),
    GAP_CHECK_CHAIN_FIXTURE_FORBIDDEN: (
        "這條 check 是**鏈路層（chain）**又宣告成自動測試"
        "→ **不准填 `fixture_kind`**（鏈路層不得用假資料降級）。\n"
        "鏈路層要嘛**真打**（用 `input_ticket_id` 掛手工準備票，"
        "環境備好後走補驗棒），要嘛**歸屬整合驗收工單**——"
        "不准默默降級成邏輯層（那是 W-010 栽的坑：驗收 PASS 但上線即壞）。"),
    GAP_CHECK_FIXTURE_BOUNDARY_UNDECLARED: (
        "這條 check 宣告 **`fixture_kind='synthetic'`（自製假資料）**"
        "→ `method` 必須寫明涵蓋了哪些**邊界案例**"
        "（空值、超長、特殊字元、重複、亂序；沒涵蓋的要寫明為什麼不適用）。\n"
        "**怎麼補**：在 `method` 裡逐項寫（例如「涵蓋空值與超長；"
        "本條不接受輸入，故不適用重複與亂序」），"
        "**文字裡要有「邊界」兩個字**——這是文字啟發式的守衛，引擎只認這兩個字。"),
    GAP_TICKET_INPUT_PATH_INVALID: (
        "這張手工準備票的 **`input_path`（投放路徑）不合法**。\n"
        "**只接受專案根目錄內的相對路徑**：含上層目錄符號（`..`）"
        "或寫成絕對路徑 → 退件。\n"
        "**怎麼補**：寫成相對專案根的路徑（例如 `data/sample.csv`）。"),
    GAP_EVIDENCE_MISSING: (
        "某一筆 outputs 的證據核不到。最常見：path 寫成**逃出專案根的絕對路徑**，"
        "或檔案在盤上確實不存在。path 請填**相對專案根**的路徑（例：fbf-e2e-checklist.md）；"
        "若填的是落在專案根內的絕對路徑，引擎會自動轉成相對路徑、不必重寫檔案。"
        "重交前請先確認檔案確實在專案目錄裡。"
    ),
    GAP_EVIDENCE_HASH_MISMATCH: "證據的大小或 SHA-256 與現檔不符。",
    GAP_CASES_ZERO: "cases_ran=0 卻宣稱已執行驗收；純文件／人工檢視請自報 execution_kind=review 並附審閱紀錄。",
    GAP_RESULT_MISSING: "某條 check 沒有結果。",
    GAP_RESULT_STATUS_INVALID: "結果狀態不合法（只能是 PASS／FAIL／PARTIAL／NOT_RUN）。",
    GAP_RESULT_EVIDENCE_MISSING: "結果沒有附證據。",
    GAP_SELF_VERIFY: "不可驗自己在本工單的施工。",
    GAP_HANDOFF_MISSING: "缺 handoff（交接檔八欄）。",
    GAP_DESIGN_NOTE_MISSING: "缺 design_note（設計說明）。",
    GAP_SELFCHECK_MISSING: "缺 selfcheck（自檢結果）。",
    GAP_UNFINISHED_INVALID: "unfinished 必須是清單（沒做完的事；空清單也要交）。",
    GAP_OUTPUTS_MISSING: "缺 outputs（產物指紋：路徑／大小／SHA-256）。",
    GAP_DONE_MISSING: "缺 done（已完成的事項清單）。",
    GAP_REWORK_LIMIT: "重工次數已達上限，要人裁決。",
    GAP_REVISION_LIMIT: "修訂次數已達上限，要人裁決。",
    GAP_REVIEW_REQUIRED: "要先做里程碑檢視。",
    GAP_REVIEW_DIAGNOSIS_INVALID: (
        "diagnosis 不合法——只可選 work／acceptance／solution／scope／resource"
        "（work＝施工錯、acceptance＝驗收錯、solution＝解法錯、scope＝範圍錯、"
        "resource＝資源錯）。"),
    GAP_REVIEW_REMEDY_INVALID: "remedy 不合法——只可選 halt（停等人裁決）／revise（重訂）。",
    GAP_REVIEW_REVISE_NOT_ALLOWED: (
        "diagnosis=work 或 resource 時**不允許 remedy=revise**——"
        "revise 只能用在 acceptance／solution／scope（要重訂的是驗收方式、"
        "解法或範圍）。施工或資源的問題請填 remedy=halt 停等人裁決。"),
    GAP_ACTION_MISSING: "缺 action。",
    GAP_REWORK_PLAN_MISSING: ("缺 rework_plan（這一棒要交的：針對退回原因的設計，"
                               "並引用那個原因；這一棒沒有 action 欄位）。"),
    GAP_ACTION_INVALID: ("action 不合法——只可選 close（結案）／rework（退回）／"
                         "review（重新檢討）。"),
    GAP_REWORK_TYPE_INVALID: ("rework_type 不合法——只可選 施工錯／驗收錯／解法錯"
                               "（英文 build／acceptance／solution 也接受）。"),
    GAP_ISSUE_RETURN_LIMIT: "退回次數已達上限，標待人處理。",
    GAP_ISSUE_FIELD_MISSING: "ISSUE 的欄位不齊。",
    GAP_APPLY_REJECTED: "守衛過了，但套用時被引擎擋下——照著退件說明改完再交一次。",
    "verdict.fail": (
        "你交 action=close，但**程式算出的總判是 fail**——有 required 的 check 是 FAIL。"
        "總判只由程式算，不能自稱（規格第 5 節）。"
    ),
    "verdict.partial": (
        "你交 action=close，但**程式算出的總判是 partial**——還有 required 的 check 是 "
        "PARTIAL／NOT_RUN，或這張單根本沒有 required 的 check（沒有判準就沒有通過）。"
        "總判只由程式算，不能自稱（規格第 5 節）。"
    ),
    "verdict.pass": "總判是 pass（這一項不該出現在缺口清單裡——引擎的問題，請回報）。",
    GAP_RECEIPT_UNVERIFIED: (
        "回執在平台上對不上——task_id 錨點、產生這則訊息的 session、完成標記三項"
        "至少要核到一項，目前都核不到。補齊方式：用上面**新的 task**重交一次，"
        "交件時帶**新的 message_id**（別重用舊的）。若這棒是重試、舊 task_id 已不在"
        "平台可查視窗內，照做就好——重交會產生新的可核對錨點。"
    ),
    GAP_RECEIPT_QUERY_FAILED: (
        "平台查不到回執（暫時性）：查詢端點此刻連不到，不是交件內容的問題。"
        "不用改交件，等下一輪再查；持續對不上會自動換新 task 重試。"
    ),
    GAP_RECEIPT_MESSAGE_FALLBACK: (
        "agent 看不見平台編的 message_id，它自報的值只當備援錨點（正式關聯鍵是 task_id）。"
        "重交時帶**新的** message_id，別重用舊的。"
    ),
    GAP_RECEIPT_MESSAGE_REUSED: (
        "這個 message_id 已被別的提交／任務用過——回執無從獨佔，核對不了。"
        "務必換**新的 message_id** 重交。"
    ),
    GAP_RECEIPT_MESSAGE_ID_MISSING: (
        "交件沒帶 message_id，回執無從核對。重交時一定要帶**新的** message_id。"
    ),

    # --- 第一期新增缺口代碼的說明（2026-12-31 完整規劃）---

    GAP_POST_CLOSE_EVIDENCE_REF_MISSING: (
        "這條建議**沒有引用證據編號**，或引用了本輪證據包裡不存在的編號。"
        "每條建議都要帶 `evidence_refs` 陣列（至少一筆，例如 [\"E1\"]），"
        "編號要對得上提示詞裡的證據表。"
        "如果這條是使用者直接提出、沒有對應證據，`evidence_refs` 填 [\"user\"]，"
        "並且 `user_words` 要有使用者的原話。"),
    GAP_POST_CLOSE_DECLINED_UNDECLARED: (
        "某一類建議你沒有交，但**也沒宣告使用者說不要**——"
        "分得出「使用者明確不要」與「你沒問」。"
        "交 `declined` 陣列，元素只能是 mcp_improvements／skill_improvements／new_skill，"
        "把使用者說不要的那一類列進去。三類全不要就三類全列。"),
    GAP_WORK_KIND_INVALID: (
        "工單種類只能是 feature（新功能）／bugfix（修錯誤）／refactor（重構）之一。"
        "修錯誤的單要宣告 bugfix——結案前必須先清除錯誤示例並寫永久規則。"),
    GAP_CLEANUP_MISSING: (
        "這是**修錯誤的工單**，結案前必須先交清除紀錄"
        "（`fbflow_error_cleanup_report`）：全庫搜尋同型錯誤、逐處判定清或留、"
        "清除錯誤示例與為錯誤辯護的註解、寫成永久規則。"
        "順序不可換：**先寫規則、再刪示例**。"),
    GAP_CLEANUP_SEARCH_TERMS_MISSING: (
        "清除紀錄的 `search_terms` 是空陣列——沒有搜尋字串就查不出同型錯誤在哪。"
        "給出你用來搜尋的字串陣列（至少一筆）。"),
    GAP_CLEANUP_JUDGMENT_INCOMPLETE: (
        "`judgments` 的筆數不等於 `found_count`——搜到幾處就要逐處判定幾處，"
        "不准只給總數。每一筆是 {location, verdict, reason}。"),
    GAP_CLEANUP_COUNT_MISMATCH: (
        "`cleaned_count` 加 `kept_count` 不等於 `found_count`——"
        "搜到的每一處都要有去向（清了或保留）。"),
    GAP_CLEANUP_KEEP_REASON_MISSING: (
        "判定為保留（`verdict: keep`）的那一處**沒寫理由**——"
        "保留正當用法必須寫明為什麼正當，否則事後查不出來。"),
    GAP_CLEANUP_RULE_MISSING: (
        "沒寫永久規則就想結案——錯誤示例刪掉之後，同型錯誤要寫不出來或一寫就被擋。"
        "給 `rule_candidate_id`（候選規則編號）或 `rule_location`"
        "（規則寫在哪：守衛代碼／靜態檢查規則名／測試檔名），兩者至少一項。"),
    GAP_CLEANUP_RESIDUAL_REMAINS: (
        "`residual_count` 大於 0——清除後**重搜**還有殘留，先清完。"
        "（判定保留的不算殘留，但必須已經在 `judgments` 裡標成 keep。）"),
    GAP_CLEANUP_PATTERN_UNACCOUNTED: (
        "本輪某一種錯誤型態沒有清除紀錄——結案總清要涵蓋本輪全部修錯誤工單的型態。"
        "漏了哪一種，補上那一型的清除紀錄再交。"),
    GAP_CLEANUP_DOC_DELETE_NO_ENFORCEMENT: (
        "要刪的是**文件**，卻沒有附上查得到的強制機制編號——"
        "文件裡的約定不是強制機制，文件一刪，約定就跟著沒了。"
        "刪文件前先確認約定已變成守衛、靜態檢查規則或測試，"
        "刪除判定附上對應編號；沒有強制機制的文件不准刪，先立機制再刪。"),
    GAP_WORK_CANCEL_REASON_MISSING: (
        "純取消（沒有取代者）**必須給理由**——"
        "取消取代者的理由欄位是空的，寫清楚為什麼不需要這張單。"),
    GAP_WORK_CONTRACT_DEPENDENT_UNACKED: (
        "有下游工單的**契約依賴**指向這一張——取代表不硬擋（契約先行是合法用法），"
        "但必須明示承認：在 `contract_dependents_ack` 陣列裡逐一列出那些下游編號，"
        "並附處理說明。"),
    GAP_WORK_LAYER_OWNER_MISSING: (
        "有工單的**層歸屬**指向這一張——取代或取消之後那個驗證層沒人負責。"
        "要嘛取代者之中有一張宣告了同一層，要嘛用 `layer_reassign` 指定新的歸屬工單"
        "（那張單必須存在、未結案、宣告了該層）。"),
    GAP_WORK_UPDATE_FIELD_FORBIDDEN: (
        "待辦工單原地修改**只准改四個欄位**：title、content、expected_outputs、"
        "validation_layers。其他欄位不准從這條路改。"),
    GAP_WORK_UPDATE_NOT_BACKLOG: (
        "原地修改只准用在**待辦**工單上（還沒派工、沒交件、沒證據）。"
        "這一張已經派工或已經走過流程——請改用取代或新開工單。"),
    GAP_WORK_UPDATE_REASON_MISSING: (
        "原地修改**必須給理由**——改的是別人寫的東西，事後查得到為什麼改。"),
    GAP_REPLAN_NO_REASON: (
        "交空動作陣列（不調整任何工單）**一定要附 `reason`**——"
        "說明你看完剛結案的內容之後，為什麼不用改工單。"
        "「看過了、不調整」是一個**裁決**，不是沒做事。"),
    GAP_LINT_RESULT_MISSING: (
        "施工交件要附**靜態檢查結果**（`lint_result`：跑了什麼指令、違規幾筆）。"
        "沒填這欄＝沒跑過，引擎不放行。"),
    GAP_LINT_VIOLATIONS_REMAIN: (
        "靜態檢查還有違規就交件——先把違規清掉。"
        "真的該豁免就用該工具的豁免註解格式，並**附理由**（不准為了過關亂豁免）。"),
    GAP_LINT_RESULT_MISMATCH: (
        "驗收時重跑靜態檢查的結果**跟交件宣稱的不符**——"
        "交件說零違規、重跑卻有（或反過來）。以重跑為準，把實情寫進驗收交件。"),
    GAP_LINT_WAIVER_NO_REASON: (
        "豁免註解**沒附理由**——豁免必須寫明為什麼這裡可以不管，"
        "格式是該工具的豁免寫法加 `# 理由：……`。"),
    GAP_WORK_LOAD_BEARING_FACT_MISSING: (
        "這張工單被判為**高風險**（跨模組／改狀態機／改資料結構／對外介面），"
        "結案前必須先寫一句**承重事實**："
        "「這句話如果是錯的，整張單的成果就垮掉」——"
        "例如「舊資料的欄位永遠非空」。寫不出來代表還沒想清楚這張單壓在哪。"),
    GAP_WORK_PROOF_LEVEL_LOW: (
        "高風險工單的證明等級**低於三級**，又沒標未證明。兩條路選一條："
        "把證明做到三級（附實際跑過的測試指令與結果），"
        "或明說未證明（`unproven: true` 加 `unproven_reason` 寫為什麼現在證明不了、"
        "等什麼條件才能證明）——不准用一、二級蒙混結案。"),
    GAP_WORK_PROOF_EVIDENCE_MISSING: (
        "證明等級與附的依據**對不上**："
        "二級至少要一筆檔案行號或產物路徑，三級至少要一筆測試紀錄，"
        "四級至少要一筆指向實跑產物的依據。請補對應種類的 `proof_evidence`。"),
    GAP_WORK_PROOF_LEVEL_INVALID: (
        "證明等級不合法：只能是 1 到 4。"
        "**五級（人類確認）只能由人標記**，代理交件填五級一律退回。"),
    GAP_RULE_SECOND_OCCURRENCE_NO_UPGRADE: (
        "同型錯誤**第 N 次出現**了——第一次的時候只是寫條規則（文件級），"
        "這次必須往上爬一級：附 `enforcement_upgrade`（規則一句話、強度等級、"
        "強制方式、機制位置）。強度順序：文件 < 測試 < 型別或靜態檢查 < 架構。"),
    GAP_RULE_ENFORCEMENT_MISSING: (
        "附了強制升級但**欄位缺、強度還是文件級、或強度沒比現有最高強度高一級**。"
        "文件級不算升級——第二次出現還寫文件，就是文件級失效。"),
    GAP_RULE_WAIVER_NO_EXPIRY: (
        "豁免**必須有到期日**——無限期豁免等於刪規則。"
        "給 `waiver_expires_at`。"),
    GAP_RULE_WAIVER_NO_APPROVER: (
        "豁免**必須有批准人**——代理不准批准自己的豁免。給 `approved_by`。"),
    GAP_RULE_RETIRE_REASON_MISSING: (
        "退場**必須附理由**——寫明錯誤為什麼不可能了（改了什麼入口或介面）。"),
    GAP_RULE_RETIRE_NO_APPROVER: (
        "退場**必須有批准人**——代理不准批准自己的退場。"),
    GAP_RULE_RATCHET_BASELINE_RAISE: (
        "棘輪基準**只能下降**——它記的是「目前存量」，"
        "調高等於把已清掉的量再算回去。要調高必須先真的清掉那些違規。"),
    GAP_RULE_RATCHET_BASELINE_MISSING: (
        "棘輪模式的規則**必須有基準數**（`baseline_count`）——"
        "沒有基準就沒有「有沒有新增」可比。"),
    GAP_VERIFICATION_STALE_CITED: (
        "你引用的驗證檢查**不存在、已過期、或上次沒通過**。"
        "過期＝涵蓋的函式原始碼改變了（雜湊對不上）。"
        "先用 `fbflow_verification_run` 重跑通過，再引用它。"),
    GAP_VERIFICATION_REF_MISSING: (
        "這次交件**改動了驗證檢查涵蓋的檔案**（workflow.py 或 engine.py），"
        "卻沒有引用任何檢查——改了受檢驗的程式碼就要重跑並引用檢查結果。"
        "在 `verification_refs` 裡填檢查編號。"),
    GAP_VERIFICATION_CAN_FAIL_MISSING: (
        "你引用的檢查**還沒證明「能抓到壞掉的程式」**（缺能失敗示範）。"
        "先跑 `fbflow_verification_run` 產生示範紀錄（四欄："
        "variant／counterexample／command／observed_exit），再引用它。"),
    GAP_VERIFICATION_PROPERTY_WEAKENED: (
        "要改驗證檢查的性質文字，但**沒附變更理由或沒有人批准**。"
        "改弱性質讓檢查通過是不准的——請人先跑 "
        "`fbf.py verification approve-property --id <編號> --reason \"<理由>\"`，"
        "批准只對這一次、這個文字有效。"),
    GAP_VERIFICATION_SCOPE_EXCEEDED: (
        "驗證檢查的涵蓋範圍**超出白名單**——"
        "本輪只做工單狀態機一處（workflow.py 的 can_transition／dispatchable／"
        "check_stage／next_state_for，engine.py 的 _dispatch_pending／_apply_work_submission）。"
        "問題單、里程碑、專案檢視、席位與宿主通道一律不納入。"),
    GAP_LOG_EVIDENCE_UNRESOLVABLE: (
        "決策紀錄的**證據指標解不開**——只接受三種格式："
        "`commit:<提交編號>`、`file:<相對路徑>:<行號>`、`artifact:<相對路徑>`。"
        "檔案要存在、行號要在範圍內、提交要查得到。"
        "岔路決定列還要同時有 `reason`（為什麼這樣選）。"),
    GAP_LOG_SUPERSEDE_UNKNOWN: (
        "`supersedes_id` 指向的紀錄**不存在、屬別的輪次、或指向起始標記列**。"
        "只能取代本輪既有的決定列（跨輪更正不准，舊輪的紀錄就留在舊輪）。"),
    GAP_LOG_RECONCILIATION_INCOMPLETE: (
        "結案對帳**漏了清單裡的項目**，或某項的狀態／理由不合法——"
        "每個 key 都要在 `log_reconciliation` 裡對應一筆："
        "logged（已有紀錄，給 log_id）／backfilled（漏記，現在補）／"
        "not_a_decision（不是岔路決定，給理由）。"),
    GAP_LOG_REVIEW_MISSING: (
        "結案前**沒有跨模型審查列**，或最新一列審查不是通過。"
        "審查列由另一個模型寫，形狀：stage='review'、"
        "decision='跨模型審查：<模型名>'、reason 寫需注意段落"
        "（或恰好「無需注意」四個字）、outcome 只能是 pass／attention。"
        "審查者模型不能跟目前模型相同。"),
    GAP_DISPATCH_RETURN_INCOMPLETE: (
        "競賽形狀的回傳**缺版本號或方法**（任一為空字串視同缺失）——"
        "整份丟棄，不會被收下：派工維持開著等你重交。"
        "回傳形狀：`version`（方案或結論的版本號，重交修改時遞增）"
        "與 `method`（用什麼方法得出：查了什麼、試了什麼、怎麼評的）"
        "兩欄都要有。分工形狀的交件不適用這條。"),
    # --- 競賽式選型（2026-12-31 完整規劃 10.7b／10.7c／10.7d／10.7e）---
    GAP_ARENA_TRIGGER_NOT_MET: (
        "**這場選型不值得開競賽**——開競賽的觸發判準兩條都不成立：\n"
        "1. **跨模組**：`top_level_dirs` 去重後至少兩個頂層目錄"
        "（只有目錄名本身，不含斜線、不含 `.` 或 `..`）；\n"
        "2. **不可逆**：`irreversible_kind` 是 `data_structure`／"
        "`external_interface`／`deletion_path` 其中之一，"
        "**而且** `affected_paths` 至少一筆、`detail` 非空。\n"
        "兩條都不成立就**照一般解法設計棒走，不要開競賽**"
        "（競賽是需求層級的動作，工單層級照既有兩案加選案）。\n"
        "形狀不對（缺鍵、型別錯、`irreversible_kind` 是三種以外的值、"
        "`top_level_dirs` 元素含斜線）也退到這裡——照上面形狀改齊再來。"),
    GAP_ARENA_CRITERIA_INVALID: (
        "**評分標準不合格**——標準形狀寫死：\n"
        "- 筆數 **3 至 5 筆**；\n"
        "- 每筆是物件，含 `name`（標準名稱，非空字串）、"
        "`weight`（權重，正整數）、`description`（怎麼判定，非空字串）；\n"
        "- 全部 `weight` 相加**必須等於 100**。\n"
        "缺哪一欄、筆數不對、或總和差多少，照上面改齊再開場"
        "（標準在開場那一刻定死，之後不准改）。"),
    GAP_ARENA_MODEL_UNCONFIGURED: (
        "**競賽的模型還沒設定**——請人先在**設定表**（`settings`）填好：\n"
        "- `arena_candidate_models`：JSON 陣列，**恰好 3 個**模型名稱字串"
        "（依序對應最小改動／結構最乾淨／風險最低）；\n"
        "- `arena_judge_model`：模型名稱字串（評判者用）。\n"
        "設定缺失、不是陣列、筆數不是 3，或評判模型是空字串，都退到這裡。\n"
        "**設定只能由人改**——代理不准自己寫設定表；模型名稱也不要寫死在程式裡。"),
    GAP_ARENA_JUDGE_SAME_MODEL: (
        "**評判模型跟其中一名候選模型相同**——评判者必須與三名候選**都不同模型**"
        "（比對前先去頭尾空白、轉小寫）。\n"
        "請人改設定表（`arena_candidate_models`／`arena_judge_model`）"
        "讓兩邊模型確實不同，再重新開場。"),
    GAP_ARENA_SCORE_INVALID: (
        "**分數不合格**——`scores` 必須是物件，三個鍵是候選序號字串"
        "（`\"0\"`、`\"1\"`、`\"2\"`），值是 **0 至 100 的整數**（百分制總分）。\n"
        "缺任一鍵、值不是整數、或超出 0–100，都退到這裡——照上面形狀改齊重交。"),
    GAP_ARENA_GRAFT_MISSING: (
        "**嫁接項不合格**——`grafted_items` 必須是**陣列，1 至 2 筆**，"
        "每筆是物件，含 `from_candidate`（候選序號整數 0 至 2）、"
        "`item`（嫁接什麼，非空字串）、`reason`（為什麼嫁接，非空字串）。\n"
        "嫁接的意思是：勝出方案之外，從其他候選搬一至兩項值得保留的設計進合成結論。\n"
        "**分歧退回訪談的情況也要交**（把值得保留的先記下來，訪談後開新場時帶著看）——"
        "不准因為要退回就交空陣列。"),
    GAP_ARENA_ALREADY_JUDGED: (
        "**這條需求的競賽已經有結論了**——不准重開：\n"
        "- 已評判（`judged`）的需求要引用既有結論；\n"
        "- 同一需求同時不准有第二場進行中（`open`）的競賽；\n"
        "- 競賽已是終態（`judged`／`returned_to_grill`）時還交件，也退到這裡。\n"
        "**真的要推翻，先走需求取代或決策紀錄取代，不要重開競賽洗掉舊結論。**"),
    # --- 功能地圖與維護迴圈（2026-12-31 完整規劃 10.4b／10.4d）---
    GAP_FEATURE_MAP_PROOF_INCOMPLETE: (
        "這一列標成 `verified`，但**證明五件不齊**——缺哪一件就補哪一件：\n"
        "1. **真實使用者路徑**：`proof.entry`（實際入口：哪個畫面／指令／工具）"
        "＋ `proof.steps`（逐步，每步一句話）。"
        "只讀程式碼、只跑單元測試、只呼叫內部函式，**都不算證明**；\n"
        "2. **動作加結果狀態**：`proof.action`（實際做了什麼）"
        "＋ `proof.observed_end_state`（實際看到的結果，"
        "必須與該列 `observable_end_state` 對得上；對不上就改標 `blocked` 並寫差異）；\n"
        "3. **副作用核對**：`proof.side_effects_observed`（逐筆對應該列 `side_effects`："
        "每一項副作用都要寫實際查到的結果——查了哪裡、看到什麼）；\n"
        "4. **唯讀第二視角讀回**：`proof.second_view` 要有 "
        "`method`（另一入口查詢／唯讀帳號／狀態查詢工具／資料庫唯讀查詢，"
        "四選一寫明）、`readback`（讀回看到的事實）、"
        "`matches`（與第一視角是否一致，**必須是 `true`**）。"
        "第二視角必須唯讀，且不准與操作用同一個畫面截圖充數；\n"
        "5. **到不了就明說**：標 `unreachable` 要另外給 `prerequisite` 與 "
        "`attempted_paths`（見 `feature_map.unreachable_no_reason`）。"),
    GAP_FEATURE_MAP_UNREACHABLE_NO_REASON: (
        "這一列標成 `unreachable` 或 `blocked`，卻**沒說清楚為什麼**。\n"
        "- 標 `unreachable`：**兩樣都要給**——`prerequisite`"
        "（缺哪個前置：帳號／權限／資料／外部服務／硬機）"
        "＋ `attempted_paths`（實際嘗試過的路徑，**至少一筆**，"
        "每筆寫走到哪一步停住）。\n"
        "- 標 `blocked`：原因寫在交件的 **`prerequisite` 欄位**，"
        "寫明擋住的是什麼、實際看到什麼。\n"
        "引擎落表時會把兩者組裝成固定格式："
        "「前置：……；已嘗試：路徑一（停在……）、路徑二（停在……）」。\n"
        "只寫「無法測試」不算交代。"),
    GAP_FEATURE_MAP_STATUS_INVALID: (
        "這一列的**欄位不合法**：\n"
        "- `status` 只能是 `verified`／`stale`／`unreachable`／`blocked` "
        "四個值之一；\n"
        "- `feature` 在**同一個 `project_code` 內不准重名**"
        "（同一輪的地圖裡不能有兩個同名功能）；\n"
        "- `side_effects` **不准是空陣列**——確定沒有副作用也要寫一筆「無」"
        "明示，不准用空陣列蒙混。"),
    GAP_FEATURE_MAP_MAINTENANCE_EDITS_PRODUCT: (
        "維護棒**只准改功能地圖**——改到地圖範圍以外的檔案"
        "（產品程式）就是越界，整批退件。\n"
        "功能地圖文件範圍寫死：專案根目錄下 `docs/feature-map/` 目錄內的檔案，"
        "加上經工具更新的 `feature_map` 表本身。\n"
        "**維護時發現產品壞了 → 標 `blocked` 並建議開工單或問題單**，"
        "不准順手修產品程式。"),
    GAP_FEATURE_MAP_STALE: (
        "這一列的功能地圖**太久沒實走驗證**（超過 60 天，或 `last_verified_at` "
        "是空的）——引擎會把它改成 `stale` 並報這條。\n"
        "怎麼補：等下次維護（結案後維護，或距上次維護超過 30 天後派的那一棒）"
        "**照地圖路徑實走一次**，補齊證明五件。\n"
        "（這是**健康警告**，不是退件——交件不會因此被擋。）"),
    GAP_FEATURE_MAP_REJECTED: (
        "功能地圖的這一棒**退件滿 3 次**（掃描棒與維護棒上限各 3 次，"
        "規格 §10.4c）→ **已停派，引擎不再重派**，要人裁決。\n"
        "缺什麼：這一棒連續三次交不過守衛——多半是同一個欄位一直沒對"
        "（路徑寫錯、證明五件缺件、`outcome` 不合法……）。\n"
        "怎麼補：**人宣告跳過本輪維護**（理由記 `journal`，"
        "`feature_map_last_maintenance_at` 照常更新 → 不會天天重派），"
        "或把那一列修好再重新觸發維護。\n"
        "（這是**健康警告**，不是退件——交件不會因此被擋。）"),
    GAP_FEATURE_MAP_SCAN_SHAPE: (
        "功能地圖**掃描交件的形狀錯**（規格 §10.4b 的交件契約寫死）：\n"
        "- `drift` 只能是 `none`／`changed`／`broken` 三值；\n"
        "- `drift` 不是 `none` 時 `detail` 必填（寫明哪一步與地圖不符）；\n"
        "- **地圖為空時派的那一棒是盤點棒** → `drift` 固定交 `changed`，"
        "`detail` 附盤點清單（留給第二波建圖）。\n"
        "缺什麼：交件形狀跟契約對不上。\n"
        "怎麼補：照交件格式重交——"
        "`{\"task_id\": \"…\", \"feature_map_id\": …, \"drift\": \"none|changed|broken\","
        " \"detail\": \"…\"}`。"),
    # --- 效能數字七問（10.2b／10.2c）---
    GAP_MEASUREMENT_VERDICT_INVALID: (
        "這筆量測的**結論或必填數值不合法**——`claimed_verdict` 只能填 "
        "`faster`（變快）／`slower`（變慢）／`no_difference`（無差異）／"
        "`inconclusive`（無法判定）四選一；`baseline_value`／`candidate_value` "
        "必須是數字；`claim` 必須寫一句含單位的宣稱。"
        "**這是形狀錯誤，補填就能過**（不像結論被降級那種——那是引擎改寫，"
        "要補新的量測紀錄）。"),
    GAP_MEASUREMENT_WORKLOAD_INVALID: (
        "工作量不合法：`workload_count` **必填且要大於 0**——填 0 或負數，"
        "這筆量測等於沒量。請填實際的工作量大小（單位寫進 `claim`，"
        "例如請求數、列數、檔案數）。**這是形狀錯誤，補填就能過。**"),
    GAP_MEASUREMENT_RUNS_TOO_FEW: (
        "量測次數不夠或沒有交替跑：`runs` **至少 5 次**（基準與候選合計的配對次數），"
        "而且 `alternating` 要為 1（基準與候選交替跑，避免機器狀態漂移）。"
        "請**補跑到至少 5 次交替再交**——這是形狀錯誤，重交就行。"),
    GAP_MEASUREMENT_VERDICT_OVERCLAIMED: (
        "你宣稱的結論被**引擎降級**了（這不是退件——量測紀錄照常落表，"
        "你的原宣稱也保留著）。降級原因見同一筆紀錄的 `reason_code`："
        "七問有一問答不過，結論就不准留在「變快」的形式上。"
        "要推翻降級只能**補一筆新的量測紀錄**，不准改這一筆。"),
    GAP_MEASUREMENT_BOTTLENECK_MISSING: (
        "**量的是不是瓶頸**——第 1 問沒答：`bottleneck` 與 `bottleneck_evidence` "
        "**兩樣都要有**才算答了。證據要寫「指令：……；產物：路徑」，"
        "而且必須來自**一趟不報告的跑**（只開效能剖析、不產生正式報告輸出）——"
        "會產生報告的跑會把輸出成本混進量測，瓶頸位置會被報告本身扭曲。"
        "理由：不在瓶頸上的加速，加多少都不影響總時間。"),
    GAP_MEASUREMENT_UNTUNED_COMPARISON: (
        "**基準與候選沒有都調校過**——第 2 問沒答：`baseline_tuned` 與 "
        "`candidate_tuned` 必須**都為 1**。理由：拿沒調校的基準比調校過的候選，"
        "贏的是調校不是改動。請把兩邊都調到合理狀態再量。"),
    GAP_MEASUREMENT_ERRORS_UNCHECKED: (
        "**錯誤數沒查（或查了卻有錯）**——第 3 問沒答：`error_count` **為空表示沒查**，"
        "查過且為 0 才算過這一問。理由：**快可能是因為錯誤提前返回**——"
        "量測期間有錯誤卻宣稱變快，那個「快」是假的。"
        "請查過錯誤數再交（查過寫 0，沒查就不要宣稱變快）。"),
    GAP_MEASUREMENT_WORKLOAD_TOO_SMALL: (
        "**工作量太小**——第 4 問沒答：`workload_count` 只有 1 卻宣稱有差異。"
        "理由：**單一樣本推不出一般結論**。請把工作量放大到有代表性的規模再量。"),
    GAP_MEASUREMENT_WITHIN_NOISE: (
        "**差距沒有大過波動**——第 6 問沒答：差距小於 `spread` 與 `noise_floor` "
        "之中較大的那個。這**不是無法判定，是量到了、結論就是無差異**。"
        "要宣稱有差異，差距必須大過這個門檻。"),
    GAP_MEASUREMENT_SPREAD_MISSING: (
        "**沒算波動也沒給噪聲底線**——第 6 問沒答：`spread`（量測值波動範圍）"
        "與 `noise_floor`（同條件重跑的自然波動）**至少要給一個**，"
        "才知道差距算不算得出來。兩者都缺 → 結論只能是無法判定。"),
    GAP_MEASUREMENT_OVER_PHYSICAL_LIMIT: (
        "**候選值超過物理上限**——第 7 問沒答：`physical_limit` 有值，"
        "而候選值比它更好（延遲類小於上限、吞吐類大於上限，方向看 "
        "`lower_is_better`）。超過物理上限的數字**一定是量錯或算錯**，"
        "不准留在紀錄裡當成績——請查量測方法或改寫宣稱。"),
    # --- 2027-01-01 完整規劃第二期最後一批（10.8／10.9.1–10.9.4）：新增 7 條 ---
    GAP_STUCK_NO_SIDE_EFFECT: (
        "**這張單太久沒有副作用了**（判定只看副作用：狀態變更／交件被收下／"
        "證據登記／檔案指紋變化，**不看自報進度**）——"
        "人可以選**換執行者**或**繼續**（`awaiting resolve --action "
        "replace_executor／continue`）。"
        "引擎**不會**自己換人，也不會自動重派。"),
    GAP_PREMISE_UNCHECKED: (
        "**同一道閘門已經失敗兩次**——先檢驗前提，不要第三次用同樣前提硬闖。"
        "交件頂層要附 `premise_check` 物件：`premise`（原本假設了什麼）、"
        "`evidence`（拿什麼具體證據驗的，要有路徑／指令／反引號名稱）、"
        "`verdict`（`premise_wrong` 前提錯了／`premise_right_execution_wrong` "
        "前提對但做法錯）。"),
    GAP_TOOL_UNVERIFIED_CLAIM: (
        "**這張工具的來源工單還沒驗收全過**——不准標成「已驗證」。"
        "要標已驗證，來源工單必須已結案且驗收全過；"
        "否則只能登記為**未驗證**，等真的驗過再改。"),
    GAP_TOOL_FIELD_MISSING: (
        "**工具登記的三個欄位缺一不可**——`name`（名稱）、`interface`"
        "（一句話介面：輸入什麼、輸出什麼、怎麼呼叫）、`location`"
        "（檔案路徑或模組名）。沒有實例的工具只能登記為未驗證。"),
    GAP_TOOL_INTERFACE_TOO_LONG: (
        "**介面寫太長了**（上限 200 字）——介面講不清就沒人敢用；"
        "請用一句話講清楚：輸入什麼、輸出什麼、怎麼呼叫。"),
    GAP_TOOL_DUPLICATE_NAME: (
        "**這個工具名稱已經有人登記過了**（全表唯一）——"
        "要更新既有的工具就用同一個名字更新，不要另開一筆同名。"),
    GAP_TOOL_UNKNOWN: (
        "**你引用的工具編號不存在**——復用工具登記表裡沒有這一筆。"
        "不准引用沒有的工具（那會讓結案時的使用次數記到不存在的東西上）；"
        "要復用先查登記表，確定名字再引用它的編號。"),
    GAP_TOOL_PROOF_MISSING: (
        "**要標「已驗證」就得先有一個手工做完的第一個實例**——"
        "交件每筆工具要附 `proof_unit`（做了什麼、在哪裡；"
        "**不准拿工具自己的測試檔充數**）與 `proof_rerun_result`"
        "（`{command, exit_code, ran_at, output_digest}` 四鍵齊全、"
        "`exit_code` 必須是 0）。沒有實例的工具只能登記為未驗證。"),
    GAP_LEGACY_REMAINS: (
        "**宣告了要清的舊路徑還沒清乾淨**——不准結案（也不准新舊兩條路長期並存）。"
        "清完要附回收位置與批准引用；申報已清但檔案還在 → 這條就是假的。"),
    GAP_BRACKET_EXPIRED: (
        "**這張單宣告的暫時壞掉已經超過 24 小時期限**——"
        "舊路徑還沒清完就不准結案；期限**不准自己延**。"),
    GAP_EVIDENCE_STALE: (
        "**拿來結案的證據太舊了**（擷取時間距今超過 7 天）——"
        "驗的是上週的產物、交的是這週的東西。補法：**重新驗收一輪**"
        "並重新登記證據（只重登證據不算，結果引用的還是舊證據）。"),
    GAP_SHARED_FILE_MULTI_WRITER: (
        "**這個檔案現在有另一張單在寫**——同一個檔案同一時間只准一名施工者寫。"
        "這一棒先不派，等占用者完成（或取消）後下一趟自動派出來，"
        "不用人介入；要自己拆開寫同一個檔案就把檔案範圍切開。"),
    GAP_VERIFY_PATCH_CHANGED: (
        "**驗收之後產出檔案被改過了**（或被刪掉）——驗收結論綁的是被驗的那份內容，"
        "現在內容變了，結論已經失效。補法：**退回重工**或**重新驗收一輪**；"
        "不准直接結案。"),
    GAP_VERIFY_SAME_ACTOR: (
        "**施工者與驗收者是同一個人**（角色加簡稱相同，換工作階段不算換人）——"
        "自己驗自己不算驗收。請換另一個人驗收。"),
    GAP_CHECK_EXECUTOR_ADDED: (
        "**驗收條款不准自己加**——驗收條款就是全部完成標準，"
        "不准自己加標準也不准自己減標準。"
        "覺得標準不足就**開問題單請規劃者裁決**，不要在交件裡新增條款。"),
    GAP_GRILL_EXPERIMENT_ASKED_HUMAN: (
        "**這題是實驗題，不該拿去問人**——能靠跑實驗、做原型、量測數據定案的，"
        "就自己做實驗並附查證來源（`source` 寫實驗指令或紀錄檔案）；"
        "實驗題的答案必須是實驗結果，不准是人的原話。"),
    GAP_DESIGN_NOTE_CRITERIA_MISSING: (
        "**每項設計決策都要附三個判準**——狀態歸誰管（state_owner）、"
        "是不是單向門（one_way）、呼叫者要知道什麼（caller_knowledge）；"
        "缺一項就交不進去。"),
    GAP_RULE_UNJUDGED: (
        "**還有候選沒判**——規則審查要**逐筆**判定（升級守衛、判技能、"
        "還是判否決），漏一筆就退件。請把清單裡每一筆都交上判定；"
        "判定只能填 `guard`／`skill`／`reject`，判否決必須附理由。"),
    GAP_RULE_WEAKER_REASON_MISSING: (
        "**選了較弱的一級，就要把更強的每一級為什麼做不到寫出來**——"
        "每級一句理由，缺哪級就退哪級。寫不出理由就往上一級做"
        "（機械可判就別停在文件級）。"),
    GAP_RULE_ERROR_MESSAGE_NO_FIX: (
        "**型別或靜態檢查級的錯誤訊息要寫明修法**——不准只寫「不合法」，"
        "要寫「改用什麼」「改成什麼」或「不要用什麼」。"),
    GAP_RULE_STRENGTH_MISMATCH: (
        "**強度級別填錯了**——判技能就只能填 `doc`（判斷題本來就落在文件級）；"
        "能做更強就該判 `guard`。`strength_level` 只能是 "
        "architecture／type_lint／test／doc。"),
    GAP_RULE_THRESHOLD_NOT_MET: (
        "**這條還沒達到升級門檻**（出現要 ≥3 次且跨 ≥2 張工單，或人裁示過）——"
        "防單一事故立規。請改判 `skill`／`reject`，或請人裁示"
        "（`fbf.py rule promote`）。"),
    GAP_RULE_DOC_FAILED_TWICE: (
        "**這條的文件級已經失效兩次**——再寫一條筆記沒用，"
        "請改判 `guard`（往上走一級）或 `reject` 附理由。"),
    GAP_RULE_COUNTEREXAMPLE_MISSING: (
        "**要升級的規則缺反例或缺信心**——規則是從錯誤長出來的，"
        "但規則也會誤擋：請補上 `counterexample`"
        "（這條規則會誤擋什麼正當情況，一句話）與 `confidence`"
        "（0 至 1 的小數）。寫不出反例就把信心填低並說明，"
        "不准編反例充數。"),
    GAP_RULE_SAFETY_NEEDS_HUMAN: (
        "**安全類的規則不准自己放行**——涉及權限、刪除、對外發送、付款、憑證的"
        "候選，升級前必須先請人裁示（`human_override=1`）；"
        "信心的數字再高也不豁免。要人裁示完再回來判升級。"),
    GAP_HUMAN_DOC_MISSING: (
        "**要人拍板的條款缺決策文件**——請補上條款的 `human_doc`："
        "`ask`（要人做什麼決定）、`decisions`（至少 1 筆，每筆要有 "
        "`title`／`detail`／`recommendation`）、`risks`"
        "（可空，每筆要有 `title`／`detail`）、`charts`（可空，至多 2 個）。"
        "人看不懂的文件等於沒有文件。"),
    GAP_HUMAN_DOC_OVER_BUDGET: (
        "**決策文件超出字數預算**——預算是決策筆數 × 300 ＋ 風險筆數 × 100，"
        "總上限 2000 字；圖表至多 2 個。寫太長人就不看，不看就亂拍："
        "請刪到重點再重交（不准把長文塞進 `needs_user` 自由文字繞過預算）。"),
}


#: **競賽形狀的回傳完整性**（2026-12-31 完整規劃 10.9.8）。
#:
#: 派工只有兩種形狀：分工形狀（一件工作拆給不同棒次接力）與
#: 競賽形狀（同一問題派給多名候選平行作答，10.7 的競賽）。
#: **競賽形狀的回傳缺版本或方法，整份丟棄，不准引擎猜。**
#:
#: 這個函式是純判斷：**不寫資料庫、不記 journal**，
#: 呼叫端（10.7d 的候選交件、10.7e 的評判交件）自己決定丟棄還是收下。
def check_arena_return(payload: Any) -> List[str]:
    """競賽形狀的回傳少了哪幾欄（回傳空清單 = 完整，可收下）。

    欄位寫死：
    - `version`：字串，方案或結論的版本號；重交修改時遞增，由交件者自己編。
    - `method`：字串，用什麼方法得出（查了什麼、試了什麼、怎麼評的）。

    缺任一欄、或任一欄是空字串 → 視同缺失。**分工形狀不適用**，
    不新增版本與方法欄位要求（避免全流水線改版）。

    回傳缺漏欄位名清單（`["version"]`、`["method"]`、`["version", "method"]`）。
    """
    missing: List[str] = []
    if not isinstance(payload, dict):
        return ["version", "method"]
    for field in ("version", "method"):
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            missing.append(field)
    return missing


#: 工單九狀態的完整契約。
#:
#: `role`      這一棒由哪個角色做（`None` 表示不需人送交，協調器自己推進）
#: `next`      成功時的下一個狀態
#: `required`  這一棒必交的欄位（提示詞與守衛共用這份清單）
WORK_STATES: Dict[str, Dict[str, Any]] = {
    BACKLOG: {
        "role": None,
        "next": DESIGN,
        "title": "待派工",
        "required": [],
        "handoff_required": False,
    },
    DESIGN: {
        "role": "THINKER",
        "next": ACCEPTANCE_DESIGN,
        "title": "解法設計中",
        "required": ["solutions", "design_note"],
        "handoff_required": True,
        # **規則要寫在派工提示詞裡**（live 實測 2026-11-25：
        # THINKER 第一次只交 1 案 → 被 `solutions.count` 退件。
        # 退件訊息有說「至少要 2 案」，但**事前沒講** → 浪費一輪。
        # 重工設計那一關本來就有這句，這裡補上第一輪的。）
        "required_note": "**solutions 至少兩案**（兩案要有實質差異——"
                         "成本與修改範圍不能都一樣）；design_note 用三句話講清楚"
                         "要做什麼、為什麼這樣做、怎麼交件；"
                         "**要估施工時間**（單張原則上不超過 30 分鐘），"
                         "估超過就說明預估時間與拆不動的原因。"
                         "**實測依據**：988 頁那張單獨燒掉全案 81.9% 的 token、"
                         "跑了 182 分鐘；12 頁的試點單只要 15 分鐘"
                         "（量差 13 倍，工單數只差 1 張）。",
    },
    ACCEPTANCE_DESIGN: {
        "role": "PLANNER",
        "next": BUILD,
        "title": "驗收方式設計中",
        "required": ["selection", "checks"],
        "handoff_required": True,
    },
    BUILD: {
        "role": "WORKER",
        "next": VERIFY,
        "title": "施工中",
        "required": ["outputs", "done", "unfinished", "selfcheck", "cases_ran"],
        "handoff_required": True,
        "required_note": "WORKER 交付前必須先以 PLANNER 設計好的驗收方式自檢一遍，"
                         "把自檢結果寫入 selfcheck 欄位，並在 cases_ran 中標注實際跑的案例數。",
    },
    VERIFY: {
        "role": "THINKER",
        "next": ADJUDICATE,
        "title": "驗收中",
        "required": ["results", "cases_ran"],
        "handoff_required": True,
    },
    ADJUDICATE: {
        "role": "PLANNER",
        "next": CLOSED,
        "title": "結案中",
        "required": ["action", "close_reason", "rework_reason", "rework_type",
                     "diagnosis", "remedy"],
        # **提示詞要列全守衛會看的欄位**（與 `_guard_adjudicate` 同一份定義）。
        # 只列 `action` 時 agent 照提示詞交 → 守衛要 close_reason／rework_* 卻沒有
        # → 退件三次 → 標待人處理（與 ISSUE `answer_or_work` 同型的漂移）。
        #
        # **長度有硬上限**（裁決棒 1,600 字，`tests/test_prompt_budget.py`
        # 守著）——加句子前先看 `tests/test_prompt_budget.py` 的門檻。
        #
        # **2026-12-31（10.2b／10.2c）壓縮過**：
        # 為了塞進「效能宣稱必附量測紀錄」那句，把「其餘交空字串」、
        # `instructions` 的欄位形狀與「這張單的坑與解法」挪去 `field_specs`
        # （磁碟上的正本，agent 用 `fbflow_read` 讀得到）——
        # **規則本身沒少**：「revise 只限 acceptance／solution／scope」
        # 就等於「work／resource 只能 halt」（revise 不適用）。
        "required_note": "**依 action 只交那組**（revise 只限 "
                         "acceptance／solution／scope）。"
                         "close 可交 instructions、承重事實與證明欄位"
                         "（見 field_specs）。",
        # **偵測是否應該重新分解工單**：
        # 若 solutions 超過 2 件、或者成本/修改範圍都一樣（兩案其實同一案），
        # 就標記為重新分解。
        # 這邏輯會在 `_guard_adjudicate` 中實作（見 engine.py）。
        "handoff_required": True,
    },
    REWORK_DESIGN: {
        "role": "THINKER",
        "next": REWORK_ACCEPTANCE_DESIGN,
        "title": "重工解法設計中",
        # **重工解法也要兩案**（spec 第 7 步）——THINKER 一棒直接產出，
        # 不用再分派兩個 SUBAGENT（2026-11-23 取消：那太慢、還要自己編 id）。
        "required": ["solutions", "rework_plan"],
        "handoff_required": True,
        "required_note": "solutions 至少兩案（THINKER 一棒直接產出，兩案要有實質差異）；"
                         "rework_plan 要引用退回原因；"
                         "**rework_plan 要估施工時間**（單張原則上不超過 30 分鐘）；"
                         "估超過就說明預估時間與拆不動的原因。",
    },
    REWORK_ACCEPTANCE_DESIGN: {
        "role": "PLANNER",
        "next": REWORK_BUILD,
        "title": "重工驗收方式設計中",
        # spec 第 8 步：PLANNER 挑重工解法 → **設計驗收方式** → 發工單給 WORKER。
        "required": ["selection", "checks"],
        "handoff_required": True,
        "required_note": "selection 要指**這一輪**的解法（不是第一輪的）；"
                         "checks 每條仍要指向已確認需求，門檻只能更嚴。",
    },
    REWORK_BUILD: {
        "role": "WORKER",
        "next": VERIFY,
        "title": "重工中",
        "required": ["outputs", "done", "unfinished", "selfcheck", "cases_ran"],
        "handoff_required": True,
    },
    CLOSED: {
        "role": None,
        "next": None,
        "title": "已結案",
        "required": [],
        "handoff_required": False,
    },
}

#: 合法轉移。退回支線：adjudicate → rework_design → rework_acceptance_design
#: → rework_build → verify（spec 第 6~9 步：退回 → 重工解法 → **重工驗收方式**
#: → 重工 → 再驗收）。
WORK_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    BACKLOG: (DESIGN,),
    DESIGN: (ACCEPTANCE_DESIGN,),
    ACCEPTANCE_DESIGN: (BUILD,),
    BUILD: (VERIFY,),
    VERIFY: (ADJUDICATE,),
    ADJUDICATE: (CLOSED, REWORK_DESIGN),
    REWORK_DESIGN: (REWORK_ACCEPTANCE_DESIGN,),
    REWORK_ACCEPTANCE_DESIGN: (REWORK_BUILD,),
    REWORK_BUILD: (VERIFY,),
    CLOSED: (),
}


# ------------------------------------------- 10.5 形式驗證：純函式與白名單

#: **10.5b 的涵蓋白名單**：檔案 → 該檔案裡被檢查的函式。
#:
#: **範圍寫死：只涵蓋工單狀態機一處**。問題單、里程碑、專案檢視、
#: 席位與宿主通道一律不納入——鋪太開只會變成沒人維護的裝飾。
VERIFICATION_WHITELIST: Dict[str, Tuple[str, ...]] = {
    "fbf_engine/workflow.py": ("can_transition", "dispatchable",
                                "check_stage", "next_state_for"),
    "fbf_engine/engine.py": ("_dispatch_pending", "_apply_work_submission"),
}

#: **被檢查的檔案**（白名單裡的檔案清單）。
VERIFICATION_COVERED_FILES: Tuple[str, ...] = tuple(VERIFICATION_WHITELIST.keys())

#: **10.5b 的重跑指令白名單**（一條性質一條；引擎執行前逐字比對）。
VERIFICATION_RUN_COMMANDS: Tuple[str, ...] = (
    "python3 tools/verify_work_state_machine.py --check closed_terminal",
    "python3 tools/verify_work_state_machine.py --check superseded_not_dispatchable",
    "python3 tools/verify_work_state_machine.py --check one_open_task",
)

#: **10.5a 的範圍上限固定句**（種子列照抄）。
VERIFICATION_SCOPE_LIMIT = (
    "只涵蓋工單狀態機的狀態轉移與守衛，不涵蓋問題單、里程碑、專案檢視、"
    "席位與宿主通道")

#: **10.5b 的三條種子性質**（性質文字照抄，不可改寫）。
#:
#: 每筆 = (性質文字, 重跑指令的性質名)。
VERIFICATION_SEED_PROPERTIES: Tuple[Tuple[str, str], ...] = (
    ("工單一旦結案，任何交件都不能再讓它轉移到其他狀態。", "closed_terminal"),
    ("已被取代的工單永遠不會被派工。", "superseded_not_dispatchable"),
    ("同一張工單同時最多只有一棒開著。", "one_open_task"),
)

#: **引用守衛管的三棒**（施工、驗收、裁決）。
VERIFICATION_GUARD_STAGES: Tuple[str, ...] = (BUILD, REWORK_BUILD, VERIFY, ADJUDICATE)


def normalize_property_text(text: Any) -> str:
    """**性質文字的正規化**（10.5d：正規化空白後比對）。"""
    return " ".join(_text(text).split())


def verification_approval_key(check_id: int, property_text: str) -> str:
    """**人批准的 settings 鍵**（10.5d 的鍵格式寫死）。

    一次批准只對「這一次、這個文字」有效——**改一個字雜湊就不同**，
    要重新批准。
    """
    digest = hashlib.sha256(
        normalize_property_text(property_text).encode("utf-8")).hexdigest()
    return "verification_property_approval:%s:%s" % (int(check_id), digest)


def verification_proposal_key(check_id: int) -> str:
    """**「代理提過的新性質文字」的 settings 鍵**。

    人批准的命令形狀只帶 `--id` 與 `--reason`（不含性質文字），
    所以引擎要先記下代理提的是哪一句，人批准時才知道要簽哪一個雜湊。
    """
    return "verification_property_proposal:%s" % int(check_id)


def can_transition(from_state: str, to_state: str) -> bool:
    """**這個轉移合不合法**（純函式：不讀資料庫、不寫資料庫）。

    查 `WORK_TRANSITIONS`：`to_state` 在 `WORK_TRANSITIONS[from_state]` 裡
    才回真；**未知狀態回假**。

    **這是「結案就是終點」這條性質的判準**（10.5b）——
    `CLOSED` 沒有任何合法目標 → 結案後的交件推不動它。
    """
    targets = WORK_TRANSITIONS.get(from_state)
    if not targets:
        return False
    return to_state in targets


def dispatchable(state: str, superseded_by: str, open_task_count: int) -> bool:
    """**這張單現在可不可以派工**（純函式：不讀資料庫、不寫資料庫）。

    **三個條件全成立才回真**：
    1. 狀態不是已結案；
    2. `superseded_by` 為空（沒被取代）；
    3. 開著的棒次數為零（同一張單同時最多一棒）。

    **這是「被取代不派工」與「同時最多一棒開著」兩條性質的判準**（10.5b）。
    """
    if state == CLOSED:
        return False
    if str(superseded_by or "").strip():
        return False
    return int(open_task_count) == 0


#: ISSUE 六狀態契約（spec 第 4(b) 步：撞三次 → ISSUE 單 → THINKER 出兩解法
#: → PLANNER 挑一個並填對策 → WORKER 依對策執行 → 生效則關單、未生效重複流程）。
ISSUE_STATES: Dict[str, Dict[str, Any]] = {
    ISSUE_RAISED: {
        "role": None, "next": ISSUE_DESIGNING, "title": "發起中",
        # **「ISSUE 完成要求」**（spec 的 ISSUE 單模板）：說明達成什麼效果才算完成。
        "required": ["trigger_kind", "problem", "location", "tried", "impact",
                     "question", "completion_criteria"],
    },
    ISSUE_DESIGNING: {
        "role": "THINKER", "next": ISSUE_HANDLING, "title": "解法設計中",
        # 兩案，跟工單的 design 棒同一條硬約束（THINKER 一棒直接產出）。
        "required": ["solutions"],
        "required_note": "至少兩案，THINKER 一棒直接產出，兩案要有實質差異"
                         "（成本與修改範圍不能都一樣）。",
    },
    ISSUE_HANDLING: {
        "role": "PLANNER", "next": ISSUE_BUILDING, "title": "對策中",
        # **對策**＝PLANNER 挑的那一案與「要怎麼修」——spec 明講要填在 ISSUE 單上。
        "required": ["selection", "countermeasure"],
        "required_note": "selection 指哪一案（案號，見 ISSUE 檔案的解法表）＋為什麼；"
                         "countermeasure 是**對策**：要怎麼修、做完怎麼算解決。",
    },
    ISSUE_BUILDING: {
        "role": "WORKER", "next": ISSUE_ADJUDICATING, "title": "依對策施工中",
        "required": ["outputs", "selfcheck"],
    },
    ISSUE_ADJUDICATING: {
        "role": "initiator", "next": ISSUE_CLOSED, "title": "結案中",
        # 結案（resolution）或退回（return_reason）二選一——退回不是結案。
        "required": ["resolution", "return_reason"],
        "required_note": "**二選一（不可同時給）**：對策生效 → resolution（結案）；"
                         "對策沒生效 → return_reason（寫發生的情況，次數累計）。",
    },
    ISSUE_CLOSED: {
        "role": None, "next": None, "title": "已結案", "required": [],
    },
}

ISSUE_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    ISSUE_RAISED: (ISSUE_DESIGNING,),
    ISSUE_DESIGNING: (ISSUE_HANDLING,),
    ISSUE_HANDLING: (ISSUE_BUILDING,),
    ISSUE_BUILDING: (ISSUE_ADJUDICATING,),
    # 退回 → **重複上一個流程**（spec：未生效就在同一張單上重跑解法→對策→施工）
    ISSUE_ADJUDICATING: (ISSUE_CLOSED, ISSUE_DESIGNING),
    ISSUE_CLOSED: (),
}

#: `solutions` 每一案**必備**的欄位（守衛與提示詞共用這一份定義）。
SOLUTION_REQUIRED_FIELDS: Tuple[str, ...] = (
    "approach", "cost", "change_scope", "effort", "risk", "verifiable_by",
)

#: `solutions` 每一案的**選填**欄位。
SOLUTION_OPTIONAL_FIELDS: Tuple[str, ...] = ("reuses",)

#: ISSUE 各狀態的**欄位規格**（提示詞直接渲染這份，不另寫一份欄位規則）。
#:
#: 與守衛（`engine._check_issue_stage`）看的欄位**同名**——
#: 提示詞叫 `answer_or_work`、守衛看 `answer`／`linked_work_ids` 的不一致，
#: 會讓 agent 照提示詞交、卻被守衛退件（實測會卡住）。
ISSUE_FIELD_SPECS: Dict[str, Dict[str, Any]] = {
    ISSUE_RAISED: {
        "trigger_kind": {"kind": "text", "note": "work_blocked（工單卡住）／needs_decision（要裁決）"},
        "problem": {"kind": "text", "note": "什麼問題"},
        "location": {"kind": "text", "note": "發生在哪裡（檔案／步驟／階段）"},
        "tried": {"kind": "text", "note": "已經試過什麼"},
        "impact": {"kind": "text", "note": "影響範圍"},
        "question": {"kind": "text", "note": "要誰決定什麼"},
        "completion_criteria": {"kind": "text",
                                "note": "ISSUE 完成要求：達成什麼效果才算解決"},
    },
    ISSUE_DESIGNING: {
        "solutions": {
            "kind": "list",
            "min_items": 2,
            "note": "至少兩案，THINKER 一棒直接產出；兩案不得實質相同"
                    "（成本與修改範圍不能都一樣）",
            "item_fields": (list(SOLUTION_REQUIRED_FIELDS)
                            + list(SOLUTION_OPTIONAL_FIELDS)),
        },
    },
    ISSUE_HANDLING: {
        "selection": {
            "kind": "object",
            "note": "選哪一案（案號，見 ISSUE 檔案的解法表）＋為什麼",
            "item_fields": ["solution_id", "reason"],
        },
        "countermeasure": {"kind": "text",
                           "note": "對策：要怎麼修、做完怎麼算解決"},
    },
    ISSUE_BUILDING: {
        "outputs": {"kind": "list", "min_items": 1,
                    "item_fields": ["path", "size", "sha256"],
                    "note": "依對策執行後的產物指紋（路徑要相對專案根）"},
        "selfcheck": {"kind": "text", "note": "自檢結果：對策有沒有生效"},
    },
    ISSUE_ADJUDICATING: {
        "resolution": {"kind": "text", "note": "對策生效 → 結案"},
        "return_reason": {"kind": "text",
                          "note": "對策沒生效 → 附發生的情況退回（次數累計）"},
    },
}

#: 退回支線：驗收方式錯 → 回 `acceptance_design`（不是回 rework_design）。
ACCEPTANCE_REWORK_TARGET = ACCEPTANCE_DESIGN
SOLUTION_REWORK_TARGET = DESIGN

#: 八欄交接檔（規格第 9 節）。下一棒必讀。
#:
#: **放在這裡**（規則正本）而不是 `prompts.py`：派工提示詞也要帶交接檔欄位，
#: 兩邊共用同一份定義才不會漂移。
HANDOFF_FIELDS: List[str] = [
    "ROLE",                          # 這一棒的角色
    "OPEN WORK",                     # 還沒做完的事
    "SUBAGENTS RUNNING",             # 還在跑的 subagent
    "RULES AND NUMBERS IN FORCE",    # 目前有效的門檻／範圍／資源上限（可能已變，不要用舊值）
    "RECIPES",                       # 可重用的做法
    "DECISIONS AND WHY",             # 已做的決定與理由
    "LESSONS",                       # 踩過的坑
    "SPEND",                         # 花掉的資源
]

# ------------------------------------------- 9.2b／9.3 靜態檢查接線

#: **專案語言代碼**（9.2b 的語言對照表只有三列）。
LANG_PYTHON = "python"
LANG_TYPESCRIPT = "typescript"
LANG_OTHER = "other"

#: **語言對照表**（2026-12-31 完整規劃 9.2b，照抄；**引擎不准自行選工具**）。
#:
#: - `config_file`：這門語言的靜態檢查設定檔（放**專案根目錄**）。
#: - `initial_rules`：建基礎時要啟用的初始規則。
#: - `check_command`：**白名單指令**——引擎重跑時**只跑這一條**，
#:   **不執行交件帶來的 `command` 字串**（那是任意命令執行）。
LINT_LANGUAGE_TABLE: Dict[str, Dict[str, Any]] = {
    LANG_PYTHON: {
        "tool": "ruff",
        "config_file": "pyproject.toml",
        # 9.2b：Python 的初始規則＝9.1a 的全表（九組代碼群）。
        "initial_rules": ("E9", "F", "B", "BLE", "S", "T20", "FIX", "TRY004", "PERF"),
        "check_command": ("ruff", "check", "--output-format=json", "."),
    },
    LANG_TYPESCRIPT: {
        "tool": "eslint",
        "config_file": "eslint.config.mjs",
        # 9.2b：禁止裸 console.log、禁止 any 無理由、禁止未用變數、禁止空的 catch。
        "initial_rules": ("no-console", "no-explicit-any", "no-unused-vars", "no-empty"),
        "check_command": ("eslint", "--format", "json", "."),
    },
    LANG_OTHER: {
        # 9.2b：其他語言不建工具，永久規則走測試級。
        "tool": "none",
        "config_file": "",
        "initial_rules": (),
        "check_command": (),
    },
}

#: 副檔名 → 語言（語言偵測用；其餘副檔名不算）。
LINT_SUFFIX_LANGUAGES: Dict[str, str] = {
    ".py": LANG_PYTHON,
    ".ts": LANG_TYPESCRIPT, ".tsx": LANG_TYPESCRIPT,
    ".js": LANG_TYPESCRIPT, ".jsx": LANG_TYPESCRIPT,
    ".mjs": LANG_TYPESCRIPT, ".cjs": LANG_TYPESCRIPT,
}

#: 掃描來源檔時不進的目錄（**隱藏目錄另外排除**）。
LINT_SCAN_SKIP_DIRS = frozenset({"node_modules", "venv", ".venv", "dist", "build",
                                 "__pycache__"})

#: 豁免註解的樣式（各語言比照該工具的寫法；**理由必填**）。
LINT_WAIVER_MARKERS = ("noqa:", "eslint-disable")

#: 各語言的**來源檔副檔名**（豁免只掃來源檔——文件裡的範例不是豁免）。
LINT_SOURCE_SUFFIXES: Dict[str, Tuple[str, ...]] = {
    LANG_PYTHON: (".py",),
    LANG_TYPESCRIPT: (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"),
}


def lint_language_of(project_root: str) -> str:
    """**這個專案是哪一門語言**（9.2b 的偵測規則寫死）。

    掃專案根目錄與其子目錄（**排除**隱藏目錄、`.git`、`node_modules`、`venv`、
    `.venv`、`dist`、`build`、`__pycache__`）的來源檔，統計副檔名：
    `.py` → Python；`.ts/.tsx/.js/.jsx/.mjs/.cjs` → TypeScript／JavaScript；
    其餘不算。**取數量最多的那一類**；**沒有任何來源檔 → 其他語言**。
    """
    counts: Dict[str, int] = {}
    root = project_root or ""
    if not root or not os.path.isdir(root):
        return LANG_OTHER
    for _dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames
                       if not name.startswith(".")
                       and name not in LINT_SCAN_SKIP_DIRS]
        for name in filenames:
            suffix = os.path.splitext(name)[1].lower()
            language = LINT_SUFFIX_LANGUAGES.get(suffix)
            if not language:
                continue
            counts[language] = counts.get(language, 0) + 1
    best = LANG_OTHER
    best_count = 0
    # 順序寫死：數量一樣時 Python 優先（表在前）——判定必須是決定性的。
    for language in (LANG_PYTHON, LANG_TYPESCRIPT):
        count = counts.get(language, 0)
        if count > best_count:
            best = language
            best_count = count
    return best


def lint_tool_of(language: str) -> str:
    """這門語言的檢查工具名（其他語言是 `none`）。"""
    return str((LINT_LANGUAGE_TABLE.get(language) or
                LINT_LANGUAGE_TABLE[LANG_OTHER]).get("tool") or "none")


def lint_config_file_of(language: str) -> str:
    """這門語言的靜態檢查設定檔名（其他語言沒有 → 空字串）。"""
    return str((LINT_LANGUAGE_TABLE.get(language) or
                LINT_LANGUAGE_TABLE[LANG_OTHER]).get("config_file") or "")


def lint_initial_rules_of(language: str) -> List[str]:
    """建基礎時要啟用的初始規則（9.2b 的對照表）。"""
    rules = (LINT_LANGUAGE_TABLE.get(language) or
             LINT_LANGUAGE_TABLE[LANG_OTHER]).get("initial_rules") or ()
    return [str(rule) for rule in rules]


def lint_check_command_of(language: str) -> List[str]:
    """**白名單檢查指令**（引擎只跑這條；不跑交件帶來的指令）。"""
    command = (LINT_LANGUAGE_TABLE.get(language) or
               LINT_LANGUAGE_TABLE[LANG_OTHER]).get("check_command") or ()
    return [str(part) for part in command]


def project_lint_obligation(project_root: str) -> bool:
    """**這個專案有沒有靜態檢查義務**（9.2b／9.3 的閘門開關）。

    **判定寫死：專案根目錄有對應的設定檔**（Python → `pyproject.toml`；
    TypeScript／JavaScript → `eslint.config.mjs`）→ 有義務；
    **其他語言或沒有對應設定檔 → 沒有義務**。

    為什麼這樣定：既有專案與沒有對應工具的語言**不被追溯**——
    沒有義務 → 三個閘門完全不擋。
    """
    language = lint_language_of(project_root)
    config = lint_config_file_of(language)
    if not config:
        return False
    return os.path.isfile(os.path.join(project_root, config))


def lint_result_spec() -> Dict[str, Any]:
    """**`lint_result` 欄位規格**（9.3 形狀寫死：`{tool, command, violations}`）。"""
    return {
        "kind": "object",
        "item_fields": ["tool", "command", "violations"],
        "note": ("**靜態檢查結果**（有靜態檢查義務的專案必填）："
                 "`{tool, command, violations}`——跑了什麼工具、跑了什麼指令、"
                 "違規幾筆（整數）。"
                 "指令只准用白名單那條（Python：`ruff check --output-format=json .`；"
                 "TypeScript／JavaScript：`eslint --format json .`），"
                 "**在專案根目錄跑全庫**。"
                 "沒填＝沒跑過，引擎不放行；violations 大於 0 也退件。"
                 "真的該豁免就用該工具的豁免註解格式並**附理由**"
                 "（格式見 `docs/lint-rules.md`）"),
    }


def lint_result_value(payload: Dict[str, Any]) -> Dict[str, Any]:
    """交件裡的 `lint_result`（不是物件就當沒有）。"""
    raw = payload.get("lint_result")
    return _as_dict(raw) if isinstance(raw, dict) else {}


def lint_result_gaps(payload: Dict[str, Any]) -> List[str]:
    """**閘門 1 的形狀與違規數守衛**（9.3）。

    - 缺欄位／形狀不對 → `lint.result_missing`
    - `violations` 大於 0 → `lint.violations_remain`
    """
    gaps: List[str] = []
    result = lint_result_value(payload)
    if not result:
        gaps.append(GAP_LINT_RESULT_MISSING)
        return gaps
    if not _text(result.get("tool")) or not _text(result.get("command")):
        gaps.append(GAP_LINT_RESULT_MISSING)
    violations = result.get("violations")
    if isinstance(violations, bool) or not isinstance(violations, int):
        gaps.append(GAP_LINT_RESULT_MISSING)
    elif violations > 0:
        gaps.append(GAP_LINT_VIOLATIONS_REMAIN)
    return gaps


def lint_waiver_files(payload: Dict[str, Any]) -> List[str]:
    """**本次交件涉及哪些檔案**（豁免掃描的範圍）。

    來源寫死：先用交件的 `changed_files`；**沒有就用 `outputs` 裡的路徑**。
    """
    files: List[str] = []
    raw = payload.get("changed_files")
    if isinstance(raw, list):
        for item in raw:
            path = _text(item)
            if path:
                files.append(path)
    if not files:
        for item in (payload.get("outputs") or []):
            path = _text(_as_dict(item).get("path"))
            if path:
                files.append(path)
    return files


def lint_waiver_problems(project_root: str,
                          payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """**逐行掃本次交件涉及檔案的豁免註解**（9.3）。

    檔案裡有 `# noqa:`（或該工具的等價寫法）但**那一行沒有理由字樣**
    → 逐處列出（檔案、行號、原文）→ 守衛退件 `lint.waiver_no_reason`。

    **豁免的是沒啟用的規則 → 不算**（那條註解是空轉的，沒有規則會被它關掉）。
    """
    problems: List[Dict[str, Any]] = []
    root = project_root or ""
    enabled = lint_enabled_codes(root)
    for relative in lint_waiver_files(payload):
        path = os.path.join(root, relative)
        if not os.path.isfile(path):
            continue
        for number, text in _waiver_comments(path):
            marker = _waiver_marker_in_comment(text)
            if not marker:
                continue
            if "理由" in text:
                continue
            codes = _waiver_codes(text, marker)
            if codes and enabled and not any(
                    _code_covered(code, enabled) for code in codes):
                continue
            problems.append({"file": relative, "line": number,
                              "text": text.strip()})
    return problems


def lint_build_guard(project_root: str, payload: Dict[str, Any]) -> List[str]:
    """**閘門 1：施工交件前**（2026-12-31 完整規劃 9.3）。

    **只在有靜態檢查義務的專案啟動**；沒有義務 → **完全不擋**
    （既有專案、沒有對應工具的語言都不受影響）。
    """
    if not project_root or not project_lint_obligation(project_root):
        return []
    gaps = lint_result_gaps(payload)
    if lint_waiver_problems(project_root, payload):
        gaps.append(GAP_LINT_WAIVER_NO_REASON)
    return sorted(set(gaps))


def explain_lint_gaps(project_root: str, payload: Dict[str, Any]
                       ) -> List[Dict[str, str]]:
    """退件時**逐條**說明缺什麼、怎麼補（引擎看得懂、角色也看得懂）。"""
    details: List[Dict[str, str]] = []
    result = lint_result_value(payload)
    if not result:
        details.append(_explain_detail(
            GAP_LINT_RESULT_MISSING, "lint_result",
            "缺漏（沒有這個欄位，或不是物件）",
            "靜態檢查結果＝{tool, command, violations}；"
            "tool 是工具名、command 是你跑的那條指令、violations 是違規筆數（整數）",
            '{"tool": "ruff", "command": "ruff check --output-format=json .",'
            ' "violations": 0}'))
    else:
        violations = result.get("violations")
        if isinstance(violations, bool) or not isinstance(violations, int):
            details.append(_explain_detail(
                GAP_LINT_RESULT_MISSING, "lint_result.violations",
                "格式不對：標準是整數（違規筆數），你給的是%s" % _typename(violations),
                "violations ＝違規筆數（整數；沒有違規就填 0）", "0"))
        elif violations > 0:
            details.append(_explain_detail(
                GAP_LINT_VIOLATIONS_REMAIN, "lint_result.violations",
                "還有 %d 筆違規就交件——先把違規清掉" % int(violations),
                "violations 必須是 0；真的該豁免就用該工具的豁免註解格式並附理由",
                "0"))
    details.extend(
        _explain_detail(
            GAP_LINT_WAIVER_NO_REASON,
            "%s:%d" % (problem["file"], problem["line"]),
            "這裡的豁免註解**沒附理由**：%s" % problem["text"],
            "豁免註解必須附理由（格式：該工具的豁免寫法加 `# 理由：……`）",
            "x = 1  # noqa: E501  # 理由：這一行的長度是既有格式，不在本次改動範圍")
        for problem in lint_waiver_problems(project_root, payload))
    return details


def _waiver_comments(path: str) -> List[Tuple[int, str]]:
    """**這支檔案裡的豁免註解**（行號, 文字）。

    **Python 用 `tokenize` 取真正的註解**——字串裡的 `# noqa:`（例如測試
    裡寫給人看的範例、文件裡的說明）不是豁免。少了這一步，引擎會把
    自己的說明文字當成違規的豁免。
    其他語言用行內註解的寫法（`#`／`//`）。
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            source = fh.read()
    except OSError:
        return []
    if path.endswith(".py"):
        out: List[Tuple[int, str]] = []
        try:
            out.extend(
                (token.start[0], token.string)
                for token in tokenize.generate_tokens(io.StringIO(source).readline)
                if token.type == tokenize.COMMENT
            )
        except (tokenize.TokenError, IndentationError, SyntaxError, ValueError):
            return []
        return out
    out = []
    for number, line in enumerate(source.splitlines(), start=1):
        marker = _waiver_marker_in_comment(line)
        if marker:
            out.append((number, line.strip()))
    return out


def _waiver_marker_in_comment(line: str) -> str:
    """**這行有豁免註解嗎**——回傳標記（`noqa:`／`eslint-disable`），沒有就回空字串。

    **只看註解裡的**：程式碼裡的字串（例如「豁免註解長這樣：`noqa:`」）
    不是豁免。少了這條，引擎會把自己的說明文字當成違規的豁免。
    """
    hash_at = line.find("#")
    if hash_at < 0:
        return ""
    comment = line[hash_at:]
    for marker in LINT_WAIVER_MARKERS:
        if marker in comment:
            return marker
    return ""


def _waiver_codes(line: str, marker: str) -> List[str]:
    """**這條豁免蓋的是哪些規則代碼**（空清單＝裸豁免，蓋全部規則）。"""
    at = line.find(marker)
    if at < 0:
        return []
    tail = line[at + len(marker):]
    tail = tail.split("#", 1)[0]
    codes = []
    for piece in tail.split(","):
        code = piece.strip().strip(":`'\"")
        if code and code.replace(".", "").replace("-", "").isalnum() \
                and not code.isdigit():
            codes.append(code)
    return codes


def lint_enabled_codes(project_root: str) -> List[str]:
    """**這個專案啟用了哪些規則代碼群**（豁免只對啟用中的規則有意義）。

    讀專案自己的靜態檢查設定檔（Python → `pyproject.toml` 的 `select`；
    TS／JS → `eslint.config.mjs` 的規則名）。讀不到 → 空清單。
    """
    language = lint_language_of(project_root)
    if language == LANG_OTHER:
        return []
    return [str(code) for code, _fix in lint_existing_rules(project_root, language)]


def _code_covered(code: str, groups: List[str]) -> bool:
    """**這個代碼是不是某個啟用群蓋得到的**（`BLE001` 被 `BLE` 蓋到）。"""
    for group in groups:
        if not group:
            continue
        if code == group or code.startswith(group):
            return True
    return False


def lint_scan_waivers(project_root: str) -> List[Dict[str, Any]]:
    """**全庫掃豁免註解**（9.3：豁免數與本輪新增豁免數的來源）。

    回傳每筆 `{"key", "file", "line", "text", "reason"}`；
    `reason` 為空字串＝**這行沒附理由**（會被閘門 1 擋）。
    """
    found: List[Dict[str, Any]] = []
    root = project_root or ""
    if not root or not os.path.isdir(root):
        return found
    enabled = lint_enabled_codes(root)
    suffixes = LINT_SOURCE_SUFFIXES.get(lint_language_of(root)) or ()
    if not suffixes:
        # **其他語言不建工具 → 沒有豁免這回事**（9.2b）→ 不掃。
        # （少了這條，`or ()` 會讓「沒有對應副檔名」變成「掃所有檔案」，
        #   文件裡的範例也會被算成豁免。）
        return found
    for _dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames
                       if not name.startswith(".")
                       and name not in LINT_SCAN_SKIP_DIRS]
        for name in sorted(filenames):
            if suffixes and not name.endswith(tuple(suffixes)):
                continue
            path = os.path.join(_dirpath, name)
            relative = os.path.relpath(path, root)
            for number, text in _waiver_comments(path):
                marker = _waiver_marker_in_comment(text)
                if not marker:
                    continue
                codes = _waiver_codes(text, marker)
                # **豁免的是沒啟用的規則 → 不relevant**（那條註解是空轉的，
                # 沒有規則會被它關掉 → 不該要求它附理由）。
                if codes and enabled and not any(
                        _code_covered(code, enabled) for code in codes):
                    continue
                reason = ""
                if "理由" in text:
                    reason = text.split("理由", 1)[1].lstrip("：:").strip()
                found.append({"key": "%s:%d" % (relative, number),
                              "file": relative, "line": number,
                              "text": text.strip(), "reason": reason})
    return found


def lint_rule_fix_text(project_root: str, rule_code: str) -> str:
    """**錯誤訊息裡要寫明的修法**（`lint_rules.error_message_fix`）。

    優先取專案自己的 `docs/lint-rules.md`（9.1c）；沒有就給一句 pointers。
    """
    doc = os.path.join(project_root or "", "docs", "lint-rules.md")
    if os.path.isfile(doc):
        try:
            with open(doc, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            text = ""
        for block in re.split(r"^##\s+", text, flags=re.MULTILINE)[1:]:
            lines = block.splitlines()
            title = lines[0] if lines else ""
            head = title.split()
            if not head or head[0] != rule_code:
                continue
            for line in lines[1:]:
                if "檢查什麼" in line:
                    return line.strip()[:200]
    return "照 docs/lint-rules.md 的〈%s〉節寫法改（不要用豁免繞過）" % rule_code


def lint_existing_rules(project_root: str, language: str) -> List[Tuple[str, str]]:
    """**既有設定檔裡讀得到的規則**（9.2b 的登記來源）。

    回傳 `[(rule_code, error_message_fix), ...]`；**讀不到就不編**。
    """
    root = project_root or ""
    if language == LANG_OTHER:
        # 其他語言：登記表 `tool` 填 `none` 並註明（9.2b 的對照表）。
        return [("none", "本專案語言不建靜態檢查工具，永久規則走測試級")]
    config = lint_config_file_of(language)
    path = os.path.join(root, config)
    if not config or not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return []
    codes: List[str] = []
    if language == LANG_PYTHON:
        match = re.search(r"select\s*=\s*\[(.*?)\]", text, re.DOTALL)
        if match:
            # **先逐行去掉行內註解，再拆逗號**——註解寫在逗號後面時，
            # 先拆逗號會把下一個代碼群一起吃掉。
            body = "\n".join(line.split("#", 1)[0]
                             for line in match.group(1).splitlines())
            for raw in body.split(","):
                item = raw.strip().strip('"').strip("'")
                if item:
                    codes.append(item)
    else:
        codes.extend(
            raw for raw in re.findall(r"[\"']([^\"']+)[\"']", text)
            if re.match(r"^(?:@[\w-]+/)?[a-z][\w-]*[-/][\w-]+$", raw))
    seen: List[str] = []
    for code in codes:
        if code not in seen:
            seen.append(code)
    return [(code, lint_rule_fix_text(root, code)) for code in seen]


#: **靜態檢查規則的觸發快照**（9.4）：`settings` 的鍵前綴。
#:
#: **放設定表、不另開表**——它只是「這一輪的快照」，
#: 不是要長期查詢的資產（長期資產是 `lint_rules.trigger_count`）。
LINT_TRIGGER_ROUND_PREFIX = "lint_triggers_round:"


def lint_trigger_round_key(project_code: str) -> str:
    """某一輪觸發快照的設定鍵（9.4）。"""
    return "%s%s" % (LINT_TRIGGER_ROUND_PREFIX, project_code or "")


def lint_trigger_counts(conn: sqlite3.Connection,
                        project_code: str) -> Dict[str, int]:
    """某一輪的**規則觸發次數**（`{rule_code: 次數}`；沒有就空字典）。

    **讀的是引擎自己跑出來的違規清單**（9.4：觸發次數不靠代理自報）。
    """
    raw = store.get_setting(conn, lint_trigger_round_key(project_code), "")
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


def record_lint_triggers(conn: sqlite3.Connection, project_code: str,
                         violations: Iterable[Any]) -> Dict[str, int]:
    """**把違規清單記成規則的觸發次數**（9.4）。

    **來源寫死**：驗收重跑（9.3 閘門 2）與結案總清（閘門 3）**引擎自己跑出來的**
    違規清單 → **不採信代理自報的數字**。

    **同一輪冪等**：同一輪重複記錄 → 取**較大**的次數，
    `trigger_count` 只增加「比本輪先前紀錄多出來的部分」→ 不灌水。
    """
    counts: Dict[str, int] = {}
    for item in violations or []:
        data = item if isinstance(item, dict) else {}
        code = _text(data.get("code")).strip()
        if not code:
            continue
        counts[code] = counts.get(code, 0) + 1
    previous = lint_trigger_counts(conn, project_code)
    merged = dict(previous)
    for code, count in counts.items():
        if count > int(merged.get(code) or 0):
            merged[code] = count
    delta = {code: int(value) - int(previous.get(code) or 0)
             for code, value in merged.items()
             if int(value) - int(previous.get(code) or 0) > 0}
    now = store.now()
    with store.tx(conn):
        store.set_setting(conn, lint_trigger_round_key(project_code),
                          json.dumps(merged, ensure_ascii=False))
        for code, count in delta.items():
            row = conn.execute(
                "SELECT id FROM lint_rules WHERE rule_code = ? AND status = 'active'"
                " LIMIT 1", (code,)).fetchone()
            if row is None:
                continue
            conn.execute(
                "UPDATE lint_rules SET trigger_count = trigger_count + ?,"
                " last_triggered_at = ? WHERE id = ?",
                (count, now, str(row["id"])))
    return merged


#: 每個階段的**欄位規格**——提示詞直接渲染這份，不另寫一份欄位規則。
#:
#: 守衛（`check_stage`）檢的就是這些欄位。**提示詞與守衛共用同一份定義**，
#: 否則一定會漂移：agent 照提示詞交了，卻被守衛退回（實測就發生了這件事——
#: 派工提示詞只給欄位名稱，agent 交不出 `handoff`，整批 14 筆被退回）。
STAGE_FIELD_SPECS: Dict[str, Dict[str, Any]] = {
    DESIGN: {
        "solutions": {
            "kind": "list",
            "min_items": 2,
            "note": "至少兩案，THINKER 一棒直接產出；兩案不得實質相同"
                    "（成本與修改範圍不能都一樣）",
            "item_fields": (["priority"] + list(SOLUTION_REQUIRED_FIELDS)
                            + list(SOLUTION_OPTIONAL_FIELDS)),
        },
        "design_note": {"kind": "text", "note": "設計說明：做了什麼、為什麼這樣做"},
    },
    ACCEPTANCE_DESIGN: {
        "selection": {
            "kind": "object",
            "note": "選哪一案、為什麼、以及為什麼不要其他案",
            "item_fields": ["solution_id", "reason", "rejected_because"],
        },
        "checks": {
            "kind": "list",
            "min_items": 1,
            "note": "每條 check 必須指向一條已確認需求",
            "item_fields": ["id", "requirement_id", "method", "scope", "threshold",
                            "evidence", "required", "execution_kind", "layer",
                            "manual_needs", "manual_how", "needs_user",
                            "input_ticket_id", "fixture_kind", "fixture_source",
                            "human_doc"],
        },
    },
    BUILD: {
        "outputs": {"kind": "list", "min_items": 1,
                    "item_fields": ["path", "size", "sha256"],
                    "note": "path 要是**專案根內的路徑**（相對路徑最佳；落在專案根內的"
                            "絕對路徑也接受，引擎會自動轉）；size/sha256 要跟現檔一致"},
        "done": {"kind": "list", "note": "已做完成的事"},
        "unfinished": {"kind": "list", "note": "沒做完的事（空清單也要交）"},
        "selfcheck": {"kind": "text", "note": "自檢結果"},
        "cases_ran": {"kind": "number", "note": "實際跑的案例數，不得灌水；"
                                               "純文件／人工檢視自報 execution_kind=review"},
        # **9.3 閘門 1**：施工交件要附靜態檢查結果。
        # **不列進 `WORK_STATES["build"]["required"]`**——那會讓沒有靜態檢查
        # 義務的專案也變成必填（既有交件全部變紅）。改用**守衛擋**：
        # 有義務的專案沒填 → 退件 `lint.result_missing`。
        "lint_result": lint_result_spec(),
    },
    VERIFY: {
        "results": {"kind": "list", "min_items": 1,
                    "item_fields": ["id", "status", "reason", "evidence"],
                    "note": "每條 check 都要有結果；`evidence` 是**單一物件** "
                            "{path, size, sha256}（path 要是專案根內的相對路徑；"
                            "引擎也收清單，取第一個有 path 的）"},
        "cases_ran": {"kind": "number"},
        # **9.3 閘門 2**：驗收交件也帶靜態檢查結果（驗收者**重跑同一指令**後的結果）。
        # 引擎自己會重跑並比對（`lint.result_mismatch`）。
        "lint_result": lint_result_spec(),
    },
    ADJUDICATE: {
        "action": {"kind": "text",
                   "note": "close（結案，附 close_reason）／rework（退回，附 "
                           "rework_reason + rework_type：施工錯／驗收錯／解法錯）／"
                           "review（重工達上限的重新檢討，附 diagnosis + remedy）"},
        "close_reason": {"kind": "text", "note": "action=close 必填：結案理由"},
        "rework_reason": {"kind": "text",
                          "note": "action=rework 必填：退回原因（下一棒會引用）"},
        "rework_type": {"kind": "text",
                        "note": "action=rework 必填：施工錯／驗收錯／解法錯"
                                "（英文 build／acceptance／solution 也接受）"},
        "diagnosis": {"kind": "text",
                      "note": "action=review 必填：work／acceptance／solution／scope／resource"},
        "remedy": {"kind": "text",
                   "note": "action=review 必填：halt／revise"
                           "（revise 只適用於 diagnosis=acceptance／solution／scope；"
                           "work／resource 只能 halt）"},
        "instructions": {
            "kind": "list",
            "note": "可選（action=close）：這張單踩過的坑與當時怎麼解的，"
                    "後面同類工單開工時會帶著它。**沒有值得留的就不要交**。"
                    "**每筆要填 `kind`**（8.5b）：形狀問題（欄位、格式、證據形狀）"
                    "歸 `contract`（格式類，全部角色都會看到）；"
                    "其餘（品味、取捨、脈絡判斷）歸 `judgment`（判斷類）",
            "item_fields": ["problem", "solution", "tags", "kind"],
        },
        # **承重事實與確定性階梯**（2026-12-31 完整規劃 10.1b）。
        # **形狀寫死**；高風險工單結案前必填承重事實與證明依據。
        "load_bearing_fact": {
            "kind": "text",
            "note": "**承重事實**：一句話——「這句話如果是錯的，整張單的成果就垮掉」"
                    "（例如「舊資料的欄位永遠非空」）。**高風險工單結案前必填**；"
                    "**理由不准混寫在這裡**，理由另填 `unproven_reason`",
        },
        "proof_level": {
            "kind": "number",
            "note": "**證明等級** 1 到 4（一自述／二靜態證據／三自動測試／四鏈路實跑）。"
                    "**五級（人類確認）只能由人標記，代理填五級一律退件**",
        },
        "proof_evidence": {
            "kind": "list",
            "note": "**證明依據**：每筆 `{kind, ref}`；`kind` 只能是 `file_line`（檔案行號）、"
                    "`artifact`（產物路徑）、`test_run`（測試指令與結果）、`human`（人類確認紀錄）；"
                    "`ref` 照 `kind` 對應。二級至少一筆 `file_line` 或 `artifact`、"
                    "三級至少一筆 `test_run`、四級至少一筆 `artifact`",
            "item_fields": ["kind", "ref"],
        },
        "unproven": {
            "kind": "boolean",
            "note": "**證明不到三級又要結案時填真**——不准用一、二級蒙混結案。"
                    "填了就能結案，但這張單會進**待人類清單**掛著",
        },
        "unproven_reason": {
            "kind": "text",
            "note": "**為什麼現在證明不了、等什麼條件才能證明**（`unproven` 為真時填）",
        },
        "changed_files": {
            "kind": "list",
            "note": "**本單實際改動的檔案**（相對路徑）——引擎用它判斷風險",
        },
        "changed_symbols": {
            "kind": "object",
            "note": "**改了哪些符號**：鍵是檔案路徑、值是該檔改動的函式名或常數名陣列",
        },
        # **強制升級**（2026-12-31 完整規劃 10.3b）。
        # **形狀寫死**：`error_class`／`rule_text`／`strength_level`／
        # `enforcer_kind`／`enforcer_ref` 五欄；不需要升級時**填空值**，
        # 不准填空物件充數。
        "enforcement_upgrade": {
            "kind": "object",
            "note": "**強制升級**（同型錯誤第二次出現時必填）："
                    "`{error_class, rule_text, strength_level, enforcer_kind, enforcer_ref}`。"
                    "`error_class` 逐字沿用既有清除紀錄的 `pattern`；"
                    "`strength_level` 只能是 doc／test／type_lint／architecture"
                    "（文件 < 測試 < 型別或靜態檢查 < 架構），"
                    "`enforcer_kind` 只能是 architecture／guard／lint／test／doc，"
                    "`enforcer_ref` 是機制位置（守衛填缺口代碼、靜態檢查填規則代碼、"
                    "測試填測試檔名加函式名、架構填改掉的入口或介面名、文件填路徑加節名）。"
                    "**不需要升級時填空值**",
        },
        "enforcement_max_reached": {
            "kind": "boolean",
            "note": "**已達最強**：現有生效列的強度已經是架構級時免附升級，"
                    "填真並讓引擎查證——**引擎查證不屬實就退件**。"
                    "查 `rule_enforcement` 確認最高強度真的是架構級才准填真",
        },
        # **量測紀錄與方向**（2026-12-31 完整規劃 10.2c）。
        # **形狀寫死**；`id`／`over_limit`／`verdict`／`created_at` **由引擎填**，
        # 交件填了會被忽略並記日誌（比照 10.1a 自報風險的處理）。
        "measurements": {
            "kind": "list",
            "note": "**量測紀錄**：交件含效能宣稱時必附，**每筆一個量測**。"
                    "每筆欄位：`claim`（宣稱一句話，含單位）、`bottleneck`（瓶頸是什麼）、"
                    "`bottleneck_evidence`（瓶頸證據，形狀「指令：……；產物：路徑」，"
                    "必須來自一趟**不報告的跑**）、`bottleneck_share`（瓶頸佔比 0 到 1）、"
                    "`baseline_tuned`／`candidate_tuned`（0 否 1 是）、`error_count`"
                    "（空＝沒查，0＝查過且無錯誤）、`workload_count`（工作量，單位寫進 claim）、"
                    "`baseline_value`／`candidate_value`（量測值）、`runs`（配對次數）、"
                    "`alternating`（0 否 1 是）、`spread`（波動範圍）、`noise_floor`（噪聲底線）、"
                    "`physical_limit`（物理上限）、`claimed_verdict`"
                    "（結論四選一：faster／slower／no_difference／inconclusive）。"
                    "**沒有效能宣稱就交空陣列**，不要硬湊量測",
        },
        "lower_is_better": {
            "kind": "boolean",
            "note": "**量測方向**：值越小越好填真（例如延遲），越大越好填假（例如吞吐）。"
                    "只用於第 7 問（候選值有沒有超過物理上限），**不落表**",
        },
    },
    REWORK_DESIGN: {
        "solutions": {
            "kind": "list",
            "min_items": 2,
            "note": "至少兩案，THINKER 一棒直接產出；兩案不得實質相同",
            "item_fields": (list(SOLUTION_REQUIRED_FIELDS)
                            + list(SOLUTION_OPTIONAL_FIELDS)),
        },
        "rework_plan": {"kind": "text", "note": "針對退回原因設計，並引用那個原因"},
    },
    REWORK_ACCEPTANCE_DESIGN: {
        "selection": {
            "kind": "object",
            "note": "選哪一案（這一輪的解法）、為什麼、以及為什麼不要其他案",
            "item_fields": ["solution_id", "reason", "rejected_because"],
        },
        "checks": {
            "kind": "list",
            "min_items": 1,
            "note": "每條 check 必須指向一條已確認需求",
            "item_fields": ["id", "requirement_id", "method", "scope", "threshold",
                            "evidence", "required", "execution_kind", "layer",
                            "manual_needs", "manual_how", "needs_user",
                            "input_ticket_id", "fixture_kind", "fixture_source",
                            "human_doc"],
        },
    },
    REWORK_BUILD: {
        "outputs": {"kind": "list", "min_items": 1,
                    "item_fields": ["path", "size", "sha256"],
                    "note": "path 要是**專案根內的路徑**（相對路徑最佳；落在專案根內的"
                            "絕對路徑也接受，引擎會自動轉）；size/sha256 要跟現檔一致"},
        "done": {"kind": "list"},
        "unfinished": {"kind": "list"},
        "selfcheck": {"kind": "text"},
        "cases_ran": {"kind": "number"},
        # **9.3 閘門 1**：重工施工交件同樣要附靜態檢查結果。
        "lint_result": lint_result_spec(),
    },
}


# ---------------------------------------------------------------- 小工具

def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def normalize_selection(selection: Any) -> Dict[str, Any]:
    """選案資料正規化：`rejected_because` 一定是**清單**。

    live 實測（2026-11-23）：角色把「為什麼不要其他案」交成**一個字串**，
    引擎照收 → 工單檔案渲染時把字串當 iterable 逐字元印出來，
    「沒選它：S」「沒選它：O」「沒選它：L」……整段選擇變成亂碼。
    同一份資料因此在寫入端與讀取端都要正規化一次。
    """
    data = _as_dict(selection)
    data["rejected_because"] = _as_list(data.get("rejected_because"))
    return data


def _normalize_rework_type(value: Any) -> str:
    """把 rework_type 正規化成正本中文值；不合法回 ""。

    **提示與守衛不一致的實測後果**（2026-11-24 目錄拆產品圖3）：
    派工提示的「標準／範例」寫 build／acceptance／solution，
    守衛只認施工錯／驗收錯／解法錯 → 角色照提示填英文 → 7 次退件。
    這裡兩邊都收，英文填法正規化成中文再存。
    """
    text = _text(value).strip()
    if text in REWORK_TYPES:
        return text
    return REWORK_TYPE_ALIASES.get(text.lower(), "")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


#: check 的 `evidence` 欄位**接受兩種形狀**（2026-12-25 DEC-059）。
#:
#: 1. **字串**：說明「要附什麼證據」（例："research/待確認清單.md 的 DEP-04 狀態行"）。
#: 2. **指紋物件** `{path, size, sha256}`：引擎其他地方的檔案指紋都是這個形狀
#:    （build 的 outputs、verify 的 `results[].evidence`）。
#:
#: **為什麼兩種都收**（live 實測 2026-12-25）：
#: 守衛本來只認字串，而角色照引擎的指紋慣例交 `{path,size,sha256}` →
#: 被判 `check.field_missing` → **連退 4 次、觸發退件上限、工作流停在待人裁決**。
#: 角色每一格都填滿了，卻被告知「缺欄位」——那是**契約的形狀沒講清楚**，不是它做錯。
#: 更關鍵的是：通用表單檢查（`_is_empty`）對同一個物件是放行的，
#: **兩個守衛對同一份契約講法不一致** → 角色無論怎麼改都過不了。
EVIDENCE_STANDARD = ("字串（要附什麼證據）或指紋物件 {path, size, sha256}"
                     "（物件必須有 path）")
EVIDENCE_EXAMPLE = ('"research/待確認清單.md" 或 '
                    '{"path": "research/待確認清單.md", "size": 13907, '
                    '"sha256": "6bcfbbdb510877405bf8e4aa93b4bf216941e0de31de9a4"}')


def _evidence_present(value: Any) -> bool:
    """`evidence` 這一格算不算有填（字串或指紋物件都算）。"""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return bool(_text(value.get("path")).strip())
    return False


def _evidence_text(value: Any) -> str:
    """把 `evidence` 正規化成要存進 TEXT 欄的字串（物件存成 JSON，不丟資訊）。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return ""


#: 驗收結果（`results[i].evidence`）的標準形狀。
RESULT_EVIDENCE_STANDARD = ("單一物件 {path, size, sha256}（path 要是專案根內的相對路徑；"
                             "引擎也收清單，取第一個有 path 的）")
RESULT_EVIDENCE_EXAMPLE = ('{"path": "W2/evidence/manifest.json", "size": 1024, '
                           '"sha256": "3b1f…"}')


#: **GRILL ME 訪談紀錄**的標準形狀（2026-12-29 DEC-062）。
#:
#: 為什麼要有它：訪談是使用者指示的核心，但**訪談沒有交件就沒有痕跡**
#: → 需求可以被跳過確認、整個 GRILL ME 可以從未被跑過
#: （live 實測：stage='grill' 的 task 0 列、grill 相關 submissions 0 筆）。
#: 有了交件形狀，引擎才有東西可守、才留得下正本。
#:
#: **`covers` 是什麼**（2026-12-29 決策 2）：
#: 一場訪談**可以涵蓋多條需求** → PLANNER 在 `covers` 裡宣告「這一場訪談
#: 決定了哪幾條需求」。**這是智能層的判斷，引擎不判斷、只執行**：
#: 引擎照著 `covers` 把訪談紀錄寫進那幾條需求 → 那些需求「已訪談過」
#: → 不再各自被派一場訪談（否則 7 條需求會變 7 場訪談）。
#: **`needs_map` 是什麼**（2026-12-31 完整規劃 3.5a）：
#: 訪談交件裡宣告「這一場訪談之後**要不要建地圖**」——
#: `true` → 路還看不清，引擎建地圖（`status='charting'`）並派畫地圖棒；
#: `false` → 照現行流程走設計決策回報與拆單。
#: **本項（2.1）只把欄位加進契約並守住它**，實際行為屬 3.5a。
#:
#: **為什麼要有它**：現行流程只有「需求確認了就拆單」→
#: 訪談完發現**這塊還看不清**時，沒有地方放「已知的未知」→ 只能硬切工單或停下來。
#: 有了這個旗標，引擎才知道該不該先畫地圖。
#:
#: **2.1a（2026-12-31 完整規劃）**：訪談交件形狀擴充——
#: 頂層加 `needs_map`（必填布林），每題加 `kind`（決策題／事實題）、
#: `blocked_by`（前置題目編號）、`recommendation`（規劃者的建議答案），
#: 事實題另加 `source`（查證來源）。**問題是扁平的，看不出哪題擋哪題、哪題是事實題。**
#:
#: **2.2b（2026-12-31 完整規劃）**：頂層再加**選填**的 `glossary`
#: （跨工單詞彙：每筆 {term, definition, aliases}，`aliases` 可省略＝空陣列）。
#: **它跟 `covers`／`needs_map` 同層，不是每題的欄位。**
INTERVIEW_STANDARD = (
    '{"needs_map": false, "covers": ["R-001"], "rounds": [{"questions": [{"id": "Q1", '
    '"kind": "decision", "question_kind": "preference", '
    '"question": "問了什麼", "blocked_by": [], '
    '"recommendation": "你的建議答案", "answer": "使用者的原話回答"}], '
    '"open": [], "assumptions": []}], '
    '"glossary": [{"term": "術語", "definition": "一句話定義", "aliases": []}]}'
)
#: 訪談紀錄的完整範例（可直接照抄）：一題決策題 ＋ 一題事實題。
INTERVIEW_EXAMPLE = json.dumps({
    "needs_map": False,
    "covers": ["R-001"],
    "rounds": [{
        "questions": [{
            "id": "Q1",
            "kind": "decision",
            # **10.9.9**：第二個軸——怎麼定案（實驗題／偏好題）。
            "question_kind": "preference",
            "question": "這個需求要驗到哪一層（邏輯／鏈路／產出）？",
            "blocked_by": [],
            "recommendation": "邏輯層＋產出層：鏈路層要真實 SMTP，本輪做不到。",
            "answer": "邏輯層就好，產出層等我給你測試信箱再說。",
        }, {
            "id": "Q2",
            "kind": "fact",
            # **10.9.9**：事實題＝能自己查／自己做實驗查到的 → 實驗題。
            "question_kind": "experiment",
            "question": "這一條現在在程式裡是怎麼收件的？",
            "blocked_by": ["Q1"],
            "recommendation": "",
            "source": "fbf_engine/engine.py（`grep -n \"fbflow_grill_notes_complete\"`）",
            "answer": "engine.py 的交件處理讀 `requirements.interview` 這欄 JSON。",
        }],
        "open": [],
        "assumptions": [],
    }],
    # **2.2b**：頂層選填的詞彙（跨工單詞彙）——`aliases` 可省略＝空陣列。
    "glossary": [{
        "term": "決策紀錄",
        "definition": "三條件全成立才寫的決策：改主意成本高、後人會疑惑、有被否決的替代方案。",
        "aliases": ["ADR"],
    }],
}, ensure_ascii=False, indent=2)
#: 契約正本（標準＋範例）→ 提示詞、文件、SKILL 都引用**這一份**。
INTERVIEW_CONTRACT = {"standard": INTERVIEW_STANDARD, "example": INTERVIEW_EXAMPLE}
#: **2.1a**：題目的兩種種類——`decision`（要人拍板的決策題）
#: 與 `fact`（自己查得到的事實題）。
INTERVIEW_QUESTION_KINDS = ("decision", "fact")


def interview_glossary(value: Any) -> List[Dict[str, Any]]:
    """**訪談交件裡的詞彙**（2.2b 的頂層選填欄位 `glossary`）。

    回傳 `[{"term": ..., "definition": ..., "aliases": [...]}, ...]`。

    **形狀不合格的（不是物件、缺 `term`／`definition`）直接跳過**——
    那種交件會被 `check_interview` 擋掉，不會走到落表這一步。
    `aliases` 省略＝空陣列（規格 §2.2b）。
    """
    items: List[Dict[str, Any]] = []
    if not isinstance(value, dict):
        return items
    glossary = value.get("glossary")
    if not isinstance(glossary, list):
        return items
    for raw in glossary:
        if not isinstance(raw, dict):
            continue
        term = _text(raw.get("term"))
        definition = _text(raw.get("definition"))
        if not term or not definition:
            continue
        aliases = raw.get("aliases")
        names = ([str(item).strip() for item in aliases
                  if isinstance(item, str) and item.strip()]
                 if isinstance(aliases, list) else [])
        items.append({"term": term, "definition": definition, "aliases": names})
    return items


def answer_echoes_recommendation(question: Dict[str, Any]) -> bool:
    """**這一題的使用者回答是不是只是把你的建議照抄一遍**（純函式）。

    **這是「上限資訊的可見化」**（2026-12-29 使用者指示）：
    `answer` 跟 `recommendation` 去掉空白後一模一樣 → 高度懷疑
    「使用者根本沒回話，只是照著建議按了同意」。

    **引擎不拿它做通過／不通過的判斷**——它只是把這條線索**交給人看**。
    使用者**可能**真的就是同意（那他就該照原話寫「同意」）→ 引擎不能自己擋。
    → 引擎只把這種題目記進 journal（`grill.answer_echoes_recommendation`），
    讓**人**在確認之前看得到、自己去判斷。

    **引擎管下限，模型管上限**：這裡沒有「答案要多少字才算合格」之類的門檻。
    """
    if not isinstance(question, dict):
        return False
    answer = _text(question.get("answer"))
    recommendation = _text(question.get("recommendation"))
    if not answer or not recommendation:
        return False
    return _strip_spaces(answer) == _strip_spaces(recommendation)


def _strip_spaces(value: str) -> str:
    """去掉所有空白字元（含全形空白）→ 只比字面。"""
    return "".join(ch for ch in value if not ch.isspace())


def interview_answer_echoes(interview: Any) -> List[Dict[str, str]]:
    """整份訪談紀錄裡，哪些題目的 `answer` 只是 `recommendation` 的回音。

    回傳 `[{"round": "rounds[0]", "question_id": "Q1"}, ...]`。
    """
    echoes: List[Dict[str, str]] = []
    if not isinstance(interview, dict):
        return echoes
    rounds = interview.get("rounds")
    if not isinstance(rounds, list):
        return echoes
    for index, raw_round in enumerate(rounds):
        if not isinstance(raw_round, dict):
            continue
        questions = raw_round.get("questions")
        if not isinstance(questions, list):
            continue
        for qindex, raw_question in enumerate(questions):
            if not isinstance(raw_question, dict):
                continue
            if not answer_echoes_recommendation(raw_question):
                continue
            echoes.append({
                "round": "rounds[%d]" % index,
                "question_id": _text(raw_question.get("id")) or ("第 %d 題" % (qindex + 1)),
            })
    return echoes


def interview_covers(interview: Any) -> List[str]:
    """訪談紀錄裡的 `covers`（**這一場訪談決定了哪幾條需求**）。

    不是清單 → 空清單（形狀不合格時讓上層去報 `grill.shape_invalid`）。
    """
    if not isinstance(interview, dict):
        return []
    covers = interview.get("covers")
    if not isinstance(covers, list):
        return []
    return [str(item).strip() for item in covers
            if isinstance(item, str) and item.strip()]


#: **訪談的「判斷型」缺口**：**不阻擋收尾**（2026-12-29 使用者指示）。
#:
#: **為什麼不阻擋**：使用者指示「**GRILL ME 階段由 PLANNER 決定是否結束**」。
#: 結束時機（能不能收尾、要不要進下一關）**由 PLANNER 決定**（他交件就是結束）
#: → **引擎不准用「還有未決項」去擋結束**：
#: 那是引擎在替 PLANNER 判斷「夠不夠」，與「引擎沒有智能」直接衝突。
#:
#: **那怎麼處理**：**留痕**——寫進 journal（`grill.unresolved_declared`）
#: 與訪談紀錄本身 → **人在確認之前看得到**（「夠不夠」「對不對」由人判斷）。
#: 這是「**上限資訊的可見化**」，不是引擎在做通過／不通過的判斷。
#:
#: **保留阻擋的**是**資料錯誤**（形狀不對、id 不存在）——那不是判斷，
#: 是「資料有沒有錯」（**下限**）。
GRILL_NON_BLOCKING_GAPS = frozenset({
    GAP_GRILL_OPEN_QUESTIONS,
    GAP_GRILL_ASSUMPTIONS_UNRESOLVED,
    GAP_GRILL_TARGET_NOT_COVERED,
})


def blocking_interview_gaps(gaps: List[str]) -> List[str]:
    """把訪談缺口分成「**會擋收尾的**」與「只留痕的」。

    **會擋的**＝形狀不對、id 不存在（資料錯誤）；
    **只留痕的**＝還有未決項／沒被涵蓋（那是 PLANNER 與人的判斷）。
    """
    return [gap for gap in gaps if gap not in GRILL_NON_BLOCKING_GAPS]


def interview_unresolved(interview: Any) -> List[Dict[str, Any]]:
    """訪談紀錄裡**還沒解決的點**（`open` 與 `assumptions`）→ 逐輪列出。

    **這是「上限資訊的可見化」**（2026-12-29 使用者指示）：
    引擎**不拿它擋收尾**（結束時機由 PLANNER 判斷，引擎管下限、模型管上限），
    它只把「還沒解決什麼」**交給人看** → 人在確認之前自己判斷「夠不夠」。
    """
    items: List[Dict[str, Any]] = []
    if not isinstance(interview, dict):
        return items
    rounds = interview.get("rounds")
    if not isinstance(rounds, list):
        return items
    for index, raw_round in enumerate(rounds):
        if not isinstance(raw_round, dict):
            continue
        open_items = raw_round.get("open")
        assumptions = raw_round.get("assumptions")
        open_list = ([str(item) for item in open_items]
                     if isinstance(open_items, list) else [])
        assumption_list = ([str(item) for item in assumptions]
                           if isinstance(assumptions, list) else [])
        if not open_list and not assumption_list:
            continue
        items.append({"round": "rounds[%d]" % index,
                      "open": open_list,
                      "assumptions": assumption_list})
    return items


#: 摘要裡每題最多帶多少字（2026-12-29 補充指示：前 80 字）。
INTERVIEW_SUMMARY_LIMIT = 80


def interview_summary(interview: Any,
                      limit: int = INTERVIEW_SUMMARY_LIMIT) -> Dict[str, Any]:
    """訪談紀錄 → **人一眼看得出問了什麼、答了什麼**的摘要。

    **為什麼要有它**（2026-12-29 補充指示）：訪談紀錄是**人要判斷的東西**
    → 人得**看得到**、看得懂、逐字可核對。
    只給一整份 JSON 原文不夠（人得自己從裡面找）→ 給一份
    「問了幾題 ＋ 每題的問題與回答前 80 字」。

    **還有未決項／假設 → 也要列出來**（2026-12-29 使用者指示）：
    訪談可以帶著未決項結束（**結束由 PLANNER 判斷**），
    但**人要在確認之前看得到**它到底還沒解決什麼。

    **這不是判斷**：摘要只負責「讓人看得到」，
    「這場訪談對不對、夠不夠」仍然是**人**（與 PLANNER）的事。
    """
    unresolved = interview_unresolved(interview)
    summary: Dict[str, Any] = {
        "rounds": 0, "questions": 0, "items": [],
        "covers": interview_covers(interview),
        # **還沒解決的點**（人看得到 → 人自己判斷「夠不夠」）
        "unresolved": {
            "count": sum(len(item["open"]) + len(item["assumptions"])
                         for item in unresolved),
            "open": sum(len(item["open"]) for item in unresolved),
            "assumptions": sum(len(item["assumptions"]) for item in unresolved),
            "items": unresolved,
        },
        "truncated": False,
    }
    if not isinstance(interview, dict):
        return summary
    rounds = interview.get("rounds")
    if not isinstance(rounds, list):
        return summary
    summary["rounds"] = len(rounds)
    for raw_round in rounds:
        if not isinstance(raw_round, dict):
            continue
        questions = raw_round.get("questions")
        if not isinstance(questions, list):
            continue
        for qindex, raw_question in enumerate(questions):
            if not isinstance(raw_question, dict):
                continue
            summary["questions"] += 1
            question = _text(raw_question.get("question"))
            answer = _text(raw_question.get("answer"))
            if len(question) > limit or len(answer) > limit:
                summary["truncated"] = True
            summary["items"].append({
                "id": _text(raw_question.get("id")) or ("第 %d 題" % (qindex + 1)),
                "question": question[:limit],
                "answer": answer[:limit],
            })
    return summary


def interview_problem_text(gaps: List[str],
                           details: List[Dict[str, str]]) -> str:
    """訪談紀錄不合格 → **一句可以直接照著改**的訊息（含缺口代碼與欄位）。

    給 MCP 工具回給 PLANNER 用：光給一個代碼，它不知道要改哪一欄。
    """
    lines = ["訪談紀錄不合格——照契約改（缺口代碼在前面）："]
    if details:
        lines.extend("- [%s] `%s`：%s" % (item.get("code", ""),
                                              item.get("field", "?"),
                                              item.get("problem", "")) for item in details)
    else:
        lines.append("- %s" % "、".join(gaps))
    lines.append("契約：%s" % INTERVIEW_STANDARD)
    lines.append("範例：%s" % INTERVIEW_EXAMPLE)
    return "\n".join(lines)


def interview_has_block_cycle(questions: List[Dict[str, Any]]) -> bool:
    """**題目的依賴圖有沒有環**（純函式：Kahn 拓撲排序，排不完就是有環）。

    **為什麼用拓撲排序**：判環有好多寫法，但**拓撲排序是唯一那種
    「排完就知道有沒有環」的演算法**——入度 0 的先排（沒有前置的先排），
    排完還有剩的就是在互相等（成環）。

    `questions` 每筆給兩個鍵：`id`（題目編號字串）與
    `deps`（這題的前置題目編號清單＝`blocked_by`）。
    **指向不存在題目的依賴不算進圖**（那是另一條缺口 `grill.block_unknown`）。
    """
    unique: List[str] = []
    for item in questions:
        node = item.get("id")
        if isinstance(node, str) and node and node not in unique:
            unique.append(node)
    known = set(unique)
    prerequisites: Dict[str, List[str]] = {}
    for item in questions:
        node = item.get("id")
        if not isinstance(node, str) or not node:
            continue
        prerequisites[node] = [dep for dep in (item.get("deps") or [])
                               if isinstance(dep, str) and dep in known]
    indegree = {node: len(prerequisites[node]) for node in unique}
    dependents: Dict[str, List[str]] = {node: [] for node in unique}
    for node, deps in prerequisites.items():
        for dep in deps:
            dependents[dep].append(node)
    queue = [node for node in unique if indegree[node] == 0]
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        for dependent in dependents[node]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                queue.append(dependent)
    return visited != len(unique)


def check_interview(value: Any) -> Tuple[List[str], List[Dict[str, str]]]:
    """**訪談紀錄的形狀守衛** → (缺口代碼, 逐欄位說明)。

    **這裡守的是「程序完整性」，不是「訪談夠不夠」**（2026-12-29 補充指示）：
    - **引擎沒有智能** → 它**判斷不了**「這場訪談夠不夠」；
      它只能確認「PLANNER 有沒有把自己還沒解決的點誠實寫下來」。
    - 「夠不夠」由 **PLANNER**（frontier 空了沒）與**人**（對不對）判斷。
    - 所以這些缺口的正確讀法是「**你還沒交代清楚**」，
      **不是**「引擎覺得這場訪談不合格」。

    **為什麼要有守衛**：訪談是使用者指示的核心，但它原本**沒有交件**
    → 正本裡零痕跡 → 需求可以被跳過確認。
    引擎不靠提示詞自覺，程式擋**程序**（有沒有交、形狀對不對）。

    **規則**（契約寫死，見 `INTERVIEW_CONTRACT`）：
    - `covers` **必填**（陣列；**可以空**——那是專案層級的第一次訪談）。
    - `needs_map` **必填**（布林；3.5a 的地圖旗標，本項只守形狀）。
    - `rounds` 非空陣列；每輪 `questions` 非空陣列。
    - 每題要有 `id`（同場不重複）、`question` 與**非空 `answer`**。
    - 每題要有 `kind`（`decision`／`fact`）、`blocked_by`（前置題目編號陣列）、
      `recommendation`（建議答案；決策題不得為空，事實題可為空字串）；
      事實題另要有 `source`（查了哪個檔案或哪條指令）。
    - 每輪 `open` 與 `assumptions` 必須是陣列；**非空不阻擋收尾**
      （結束時機由 PLANNER 判斷，2026-12-29 使用者指示）
      → 只**留痕**（journal ＋ 訪談紀錄）→ 人在確認之前看得到。
      見 `GRILL_NON_BLOCKING_GAPS`。
    - `glossary` **選填**（2.2b）：頂層陣列，每筆 {term, definition, aliases}；
      `aliases` 可省略（視為空陣列）。**形狀不對才退件**——
      「同一個術語已有不同定義」是**落表時**才發現的（要查詞彙表），
      那時走 `glossary.definition_conflict` 整場退回。
    """
    gaps: List[str] = []
    details: List[Dict[str, str]] = []

    def add(code: str, field: str, problem: str) -> None:
        gaps.append(code)
        details.append(_explain_detail(code, field, problem,
                                       INTERVIEW_STANDARD, INTERVIEW_EXAMPLE))

    if not isinstance(value, dict):
        add(GAP_GRILL_SHAPE_INVALID, "interview",
            "訪談紀錄要是一個物件（covers／rounds／questions／open／assumptions），"
            "你給的是%s。" % _typename(value))
        return gaps, details

    if "covers" not in value:
        add(GAP_GRILL_SHAPE_INVALID, "covers",
            "訪談紀錄要有 `covers`——宣告這一場訪談決定了哪幾條需求"
            "（**可以涵蓋多條**；專案層級的第一次訪談寫空陣列 `[]`）。")
    else:
        covers = value.get("covers")
        if not isinstance(covers, list):
            add(GAP_GRILL_SHAPE_INVALID, "covers",
                "`covers` 要是一個陣列（需求 id），你給的是%s。" % _typename(covers))
        else:
            for index, item in enumerate(covers):
                if not isinstance(item, str) or not item.strip():
                    add(GAP_GRILL_SHAPE_INVALID, "covers[%d]" % index,
                        "`covers` 裡要是需求 id 字串（第 %d 項不是）。" % index)

    #: **2.1a（3.5a 的旗標）**：`needs_map` 是訪談交件的**必填布林**。
    if "needs_map" not in value:
        add(GAP_GRILL_SHAPE_INVALID, "needs_map",
            "訪談紀錄要有 `needs_map`（布林）——宣告這一場訪談之後"
            "**要不要建地圖**（true＝路還看不清、要先畫地圖；"
            "false＝照現行流程走設計決策回報與拆單）。")
    elif not isinstance(value.get("needs_map"), bool):
        add(GAP_GRILL_SHAPE_INVALID, "needs_map",
            "`needs_map` 要是一個布林值（true／false），你給的是%s。"
            % _typename(value.get("needs_map")))

    #: **2.2b**：頂層選填欄位 `glossary`（跨工單詞彙）。
    #: **不是每題的欄位**——它跟 `covers`／`needs_map` 同層。
    if "glossary" in value:
        glossary = value.get("glossary")
        if not isinstance(glossary, list):
            add(GAP_GRILL_SHAPE_INVALID, "glossary",
                "`glossary` 要是一個陣列（每筆 {term, definition, aliases}），"
                "你給的是%s。" % _typename(glossary))
        else:
            for gindex, raw_item in enumerate(glossary):
                label = "glossary[%d]" % gindex
                if not isinstance(raw_item, dict):
                    add(GAP_GRILL_SHAPE_INVALID, label,
                        "`glossary` 的每一筆要是一個物件"
                        "（term／definition／aliases），你給的是%s。"
                        % _typename(raw_item))
                    continue
                if not _text(raw_item.get("term")):
                    add(GAP_GRILL_SHAPE_INVALID, "%s.term" % label,
                        "詞彙的 `term` 不能空白——術語名要寫清楚。")
                if not _text(raw_item.get("definition")):
                    add(GAP_GRILL_SHAPE_INVALID, "%s.definition" % label,
                        "詞彙的 `definition` 不能空白——"
                        "一句話講清這個術語在這個專案裡是什麼意思。")
                aliases = raw_item.get("aliases")
                if aliases is None:
                    continue          # 省略＝空陣列（規格 §2.2b）
                if not isinstance(aliases, list):
                    add(GAP_GRILL_SHAPE_INVALID, "%s.aliases" % label,
                        "`aliases` 要是一個陣列（別名；省略視為空陣列），"
                        "你給的是%s。" % _typename(aliases))

    rounds = value.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        add(GAP_GRILL_SHAPE_INVALID, "rounds",
            "rounds 要是非空陣列（每一輪是一組問題），你給的是%s。"
            % _typename(rounds))
        return gaps, details

    #: **2.1b**：整場訪談的題目（跨輪）→ 依賴關係要放在一起判。
    seen_questions: List[Dict[str, Any]] = []
    seen_ids: Dict[str, str] = {}

    for index, raw_round in enumerate(rounds):
        label = "rounds[%d]" % index
        if not isinstance(raw_round, dict):
            add(GAP_GRILL_SHAPE_INVALID, label,
                "每一輪要是一個物件（questions／open／assumptions），你給的是%s。"
                % _typename(raw_round))
            continue
        questions = raw_round.get("questions")
        if not isinstance(questions, list) or not questions:
            add(GAP_GRILL_NO_QUESTIONS, "%s.questions" % label,
                "這一輪**沒有任何題目**——沒有問過就不算訪談（要嘛寫出這輪問了什麼，"
                "要嘛就別交這一輪）。")
            continue
        for qindex, raw_question in enumerate(questions):
            qlabel = "%s.questions[%d]" % (label, qindex)
            if not isinstance(raw_question, dict):
                add(GAP_GRILL_SHAPE_INVALID, qlabel,
                    "每一題要是一個物件（question／answer），你給的是%s。"
                    % _typename(raw_question))
                continue
            qid = _text(raw_question.get("id")) or ("第 %d 題" % (qindex + 1))
            if not _text(raw_question.get("question")):
                add(GAP_GRILL_SHAPE_INVALID, "%s.question" % qlabel,
                    "這題沒有「問了什麼」——`question` 不能空白。")
            if not _text(raw_question.get("answer")):
                add(GAP_GRILL_QUESTION_UNANSWERED, "%s.answer" % qlabel,
                    "%s 沒有使用者的回答——每一題都要記下使用者怎麼答"
                    "（還沒問到就把它放進 `open`，不要留在 `questions`）。" % qid)
            # --- **2.1a**：每題新增的三個欄位（＋`id`／`source`）---
            raw_id = _text(raw_question.get("id"))
            if not raw_id:
                add(GAP_GRILL_SHAPE_INVALID, "%s.id" % qlabel,
                    "這題沒有編號——`id` 不能空白"
                    "（同場不得重複；`blocked_by` 要靠它指認前置題目）。")
            elif raw_id in seen_ids:
                add(GAP_GRILL_SHAPE_INVALID, "%s.id" % qlabel,
                    "題目編號 `%s` 重複了——同場不得重複"
                    "（`blocked_by` 會指不準是哪一題）。" % raw_id)
            else:
                seen_ids[raw_id] = qlabel
            kind_value = raw_question.get("kind")
            kind = _text(kind_value)
            if kind not in INTERVIEW_QUESTION_KINDS:
                add(GAP_GRILL_SHAPE_INVALID, "%s.kind" % qlabel,
                    "這題要標 `kind`：`decision`（要人拍板的決策題）"
                    "或 `fact`（自己查得到的事實題），你給的是%s。"
                    % ("空值" if not kind else _typename(kind_value)))
            # --- **10.9.9：第二個軸 `question_kind`（怎麼定案）**---
            # 跟 `kind`（誰來答）是**兩個軸，不要混**。
            # 缺這個欄位 → **既有的形狀代碼**（不另發代金碼）。
            question_kind_value = raw_question.get("question_kind")
            question_kind = _text(question_kind_value)
            if question_kind not in INTERVIEW_QUESTION_KINDS_2:
                add(GAP_GRILL_SHAPE_INVALID, "%s.question_kind" % qlabel,
                    "這題要標 `question_kind`：`experiment`"
                    "（能靠跑實驗、做原型、量測數據定案的實驗題）"
                    "或 `preference`（取決於人的品味與取捨的偏好題），"
                    "你給的是%s。"
                    % ("空值" if not question_kind
                       else _typename(question_kind_value)))
            elif question_kind == "experiment" and kind != "fact":
                # **實驗題拿去問人**（10.9.9）→ 整場訪談交件退回。
                add(GAP_GRILL_EXPERIMENT_ASKED_HUMAN, "%s.question_kind" % qlabel,
                    "%s 是實驗題（答案能靠跑實驗、做原型、量測數據定案），"
                    "你卻把它當決策題拿去問人——**改成自己做實驗**，"
                    "並在 `source` 寫下實驗指令或紀錄檔案；"
                    "實驗題的答案必須是實驗結果，不准是人的原話。" % qid)
            blocked_by = raw_question.get("blocked_by")
            dependencies: List[str] = []
            if not isinstance(blocked_by, list):
                add(GAP_GRILL_SHAPE_INVALID, "%s.blocked_by" % qlabel,
                    "`blocked_by` 要是一個陣列（沒有前置就寫 `[]`），你給的是%s。"
                    % _typename(blocked_by))
            else:
                for dep_index, dep in enumerate(blocked_by):
                    if not isinstance(dep, str) or not dep.strip():
                        add(GAP_GRILL_SHAPE_INVALID,
                            "%s.blocked_by[%d]" % (qlabel, dep_index),
                            "`blocked_by` 裡要是題目編號字串（第 %d 項不是）。"
                            % dep_index)
                    else:
                        dependencies.append(dep)
            recommendation = raw_question.get("recommendation")
            if kind == "decision":
                if not isinstance(recommendation, str) or not recommendation.strip():
                    add(GAP_GRILL_RECOMMENDATION_MISSING,
                        "%s.recommendation" % qlabel,
                        "%s 是決策題（要人拍板）卻沒有建議答案——"
                        "每一題都要附你的建議答案，人才知道要拍哪一板。" % qid)
            elif not isinstance(recommendation, str):
                add(GAP_GRILL_SHAPE_INVALID, "%s.recommendation" % qlabel,
                    "`recommendation` 要是一個字串（決策題不得為空；"
                    "事實題可以是空字串），你給的是%s。"
                    % _typename(recommendation))
            # --- **2.1c**：事實題自己查 → 要交出查了什麼 ---
            if kind == "fact":
                source = raw_question.get("source")
                if not isinstance(source, str) or not source.strip():
                    add(GAP_GRILL_FACT_WITHOUT_SOURCE, "%s.source" % qlabel,
                        "%s 是事實題（自己查得到的事實）卻沒交查證來源——"
                        "`source` 寫明查了哪個檔案或哪條指令，"
                        "`answer` 填查到的事實（不是人的原話）。" % qid)
            seen_questions.append({"id": raw_id, "deps": dependencies,
                                   "label": qlabel})
        open_items = raw_round.get("open")
        if not isinstance(open_items, list):
            add(GAP_GRILL_SHAPE_INVALID, "%s.open" % label,
                "`open` 要是一個陣列（沒有未問項就寫 `[]`），你給的是%s。"
                % _typename(open_items))
        elif open_items:
            add(GAP_GRILL_OPEN_QUESTIONS, "%s.open" % label,
                "還沒問完：%s——**不擋你收尾**（訪談結束由你判斷），"
                "但**人會在確認之前看到你寫的東西**。" % "、".join(
                    str(item) for item in open_items))
        assumptions = raw_round.get("assumptions")
        if not isinstance(assumptions, list):
            add(GAP_GRILL_SHAPE_INVALID, "%s.assumptions" % label,
                "`assumptions` 要是一個陣列（沒有假設就寫 `[]`），你給的是%s。"
                % _typename(assumptions))
        elif assumptions:
            add(GAP_GRILL_ASSUMPTIONS_UNRESOLVED, "%s.assumptions" % label,
                "還有你當成真的、但使用者沒講過的假設：%s"
                "——**不擋你收尾**（訪談結束由你判斷），"
                "但**人會在確認之前看到**。" % "、".join(
                    str(item) for item in assumptions))

    # --- **2.1b：前線守衛**（依賴指向不存在的題目、依賴成環）---
    known_ids = {item["id"] for item in seen_questions if item["id"]}
    for item in seen_questions:
        for dep in item["deps"]:
            if dep not in known_ids:
                add(GAP_GRILL_BLOCK_UNKNOWN, "%s.blocked_by" % item["label"],
                    "題目 `%s` 擋在 `%s` 前面，但這場訪談裡沒有編號 `%s` 的題目"
                    "（`blocked_by` 只能填同場真的有的題目 `id`）。"
                    % (item["id"], dep, dep))
    if interview_has_block_cycle(seen_questions):
        add(GAP_GRILL_BLOCK_CYCLE, "rounds",
            "題目的 `blocked_by` 互相擋成環了（甲擋乙、乙擋甲）——"
            "請改成沒有環的順序：先問的題目不該被後問的題目擋。")
    return gaps, details


def _as_evidence_dict(value: Any) -> Dict[str, Any]:
    """把證據欄位正規化成**一個**指紋物件 `{path, size, sha256}`。

    **為什麼清單也收**（2026-12-26 DEC-060，live 實例 W-014）：
    THINKER 交的是「物件清單」（兩份證據檔），守衛只認單一物件 →
    被判 `result.evidence_missing` → 連退 4 次 → **卡了 12 小時**等人裁決。
    明明有證據、只是形狀不同 → **引擎不該因此判它沒交證據**。
    清單取**第一個有 path 的**。

    **不猜**：清單裡一個都沒有 path → 照樣算缺（→ 退件理由會指名）。
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and _text(item.get("path")).strip():
                return item
    return {}


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def load_work(conn: sqlite3.Connection, work_id: str) -> Optional[Dict[str, Any]]:
    row = store.fetch_work(conn, work_id)
    return dict(row) if row else None


def load_issue(conn: sqlite3.Connection, issue_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
    return dict(row) if row else None


def current_checks(conn: sqlite3.Connection, work_id: str) -> Dict[str, Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM checks WHERE work_id = ?", (work_id,)).fetchall()
    return {r["id"]: dict(r) for r in rows}


def threshold_approvals(conn: sqlite3.Connection,
                         work_id: str) -> Dict[str, Dict[str, Any]]:
    """這張單「**人已核准的門檻修訂**」→ `{check_id: 那一筆核准}`（**還沒用掉的**）。

    **為什麼要有這張表**（2026-11-30，補引擎缺口②）：
    「門檻不得降低」是為了**防止 agent 自己把驗收標準放寬**。
    但有些門檻是**結構性不可達**的——實例：macOS TCC 擋掉 launchd agent 讀
    `~/Documents`，「launchd 常駐」這條門檻在這台機器**永遠過不了**。
    規則沒有出路 → agent 不能改（規則擋）、不改就過不了（門檻擋）→ 雙方僵住。

    → 出路是**由人核准**：人記一次核准，引擎才放行**那一次**修訂。
    **一次核准只對一次修訂有效**（用到就把 `used_at` 記上）
    → 不會變成「核准一次就永久開放」。

    **只有人走這條路**（`fbf.py threshold approve`）——
    agent 不能自己核准自己要的放寬，否則這條規則形同虛設。
    """
    rows = conn.execute(
        "SELECT * FROM threshold_approvals WHERE work_id = ? AND used_at IS NULL",
        (work_id,)).fetchall()
    return {r["check_id"]: dict(r) for r in rows}


def current_solutions(conn: sqlite3.Connection, work_id: str,
                      round_no: Optional[int] = None) -> List[Dict[str, Any]]:
    """這張工單的解法清單。`round_no` 給定時只回**那一輪**的（重工解法另算一輪）。"""
    sql = "SELECT * FROM solutions WHERE work_id = ?"
    args: List[Any] = [work_id]
    if round_no is not None:
        sql += " AND round = ?"
        args.append(int(round_no))
    rows = conn.execute(sql + " ORDER BY id", tuple(args)).fetchall()
    return [dict(r) for r in rows]


def solution_selectors(solutions: List[Dict[str, Any]]) -> Dict[str, int]:
    """可選的解法代號 → 索引（0 起算）。

    **案號**（"1"、"2"…）是主選法：工單／ISSUE 檔案的解法表照順序編號，
    PLANNER 只要填案號就行（不必背 context id）。

    引擎自己的 id（`SOL-00013`）與舊的 context id 也接受——舊的交件不會
    因為換了選法就整個卡住。
    """
    selectors: Dict[str, int] = {}
    for index, sol in enumerate(solutions):
        selectors[str(index + 1)] = index
        if sol.get("id"):
            selectors[str(sol["id"])] = index
        context_id = _text(sol.get("subagent_context_id"))
        if context_id:
            selectors[context_id] = index
    return selectors


def results_for(conn: sqlite3.Connection, work_id: str,
                round_no: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    if round_no is None:
        rows = conn.execute(
            "SELECT * FROM results WHERE work_id = ? ORDER BY round, check_id",
            (work_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM results WHERE work_id = ? AND round = ? ORDER BY check_id",
            (work_id, round_no)).fetchall()
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        out[r["check_id"]] = dict(r)
    return out


def current_round(work: Dict[str, Any]) -> int:
    """第幾輪驗收。首次施工＝1；每次重工 +1。"""
    return int(work.get("rework_count") or 0) + 1


# ---------------------------------------------------------------- 總判

#: **總判的三個值**（小寫）。
#:
#: 為什麼要獨立定義：結果狀態（`PASS`）是大寫的 `PASS`，
#: 總判卻是小寫的 `pass`——兩者混用會讓「總判是 pass」那條判斷永遠不成立
#: （實測：里程碑續段的「總判 pass」捷徑從來沒走過）。
VERDICT_PASS = "pass"  # noqa: S105  # 理由：這是狀態字串或環境變數名，不是密碼
VERDICT_FAIL = "fail"
VERDICT_PARTIAL = "partial"


def human_result_for(results: Dict[str, Dict[str, Any]],
                     check_id: str) -> Optional[Dict[str, Any]]:
    """**人**記的驗收結果（`fbflow manual resolve` 寫的那筆）。

    **怎麼分辨人記的跟 agent 交的**：agent 交的結果一定帶證據指紋
    （守衛要求 evidence path → `evidence_id` 有值）；人記的那筆沒有。
    → 所以「有結果但 evidence_id 是空的」＝人記的。
    """
    row = results.get(check_id)
    if row is None:
        return None
    if str(row.get("evidence_id") or "").strip():
        return None
    return row


def blocking_checks(conn: sqlite3.Connection, work_id: str) -> List[Dict[str, Any]]:
    """`required` 且**會擋住結案**的 check。

    **待人測（`execution_kind='manual'`）的條款在還沒有人測時不擋**——
    它不是「沒做好」，是「等著人用真實資源測」（2026-12-24 DEC-053）。
    人測完（`fbflow manual resolve` 記了結果）就回到正常判定：
    PASS 算過、FAIL 算不過（FAIL 會在里程碑追溯時把流程攔下來）。

    **注意**：待人測條款只看**人記的**結果——
    它先前若是必驗條款、跑不成才改成 manual，那筆失敗紀錄是「跑不成」，
    不是「不過」→ 不能再拿來擋（否則這條永遠過不了）。
    """
    checks = current_checks(conn, work_id)
    results = results_for(conn, work_id)
    out: List[Dict[str, Any]] = []
    for check in checks.values():
        if int(check.get("required") or 0) != 1:
            continue
        if check.get("execution_kind") == EXEC_MANUAL:
            if human_result_for(results, check["id"]) is None:
                continue
        out.append(check)
    return out


def compute_verdict(conn: sqlite3.Connection, work_id: str) -> str:
    """**總判只由程式算**（規格第 5 節），不接受模型提交。

    - 所有 `required=1` 的 check 都 PASS → `pass`
    - 任一 required check FAIL → `fail`
    - 其餘（有 required 但非全 PASS／有 NOT_RUN）→ `partial`
    - 沒有任何 required check → `partial`（沒有判準就沒有通過）
    - **required 的 check 全是待人測（manual）→ `pass`**
      （2026-12-24 DEC-053：功能完成、驗收待人；待人測清單另外列）
    """
    required = blocking_checks(conn, work_id)
    if not required:
        checks = current_checks(conn, work_id)
        if any(int(c.get("required") or 0) == 1 for c in checks.values()):
            # **required 的條款全是待人測** → 功能完成、驗收待人 → 算通過。
            return VERDICT_PASS
        return VERDICT_PARTIAL
    results = results_for(conn, work_id)
    statuses = []
    for check in required:
        row = results.get(check["id"])
        statuses.append(row["status"] if row else NOT_RUN)
    if all(s == PASS for s in statuses):
        return VERDICT_PASS
    if any(s == FAIL for s in statuses):
        return VERDICT_FAIL
    return VERDICT_PARTIAL


# ---------------------------------------------------------------- 待人測清單
#
#: **待人測（manual）條款**（2026-12-24 DEC-053 使用者裁決）：
#:
#: 有些驗收**需要真實資源**才能做——真實收信匣、SMTP 帳號密碼、第三方 API 金鑰。
#: 這類驗收寫在開發過程中，會在 verify 報錯（跑不成）、把流程逼停。
#: → **這類條款不寫成必驗 check**，而是宣告成 `execution_kind='manual'`：
#:
#: 1. 開發流程**不判定**它（不要求結果、不計入總判）→ 不會擋住施工與結案；
#: 2. 引擎把它列進**待人測清單**（`pending_manual_checks`）→ 人看得見要測什麼；
#: 3. 功能完成後**由人測**，用 `fbflow manual resolve` 記結果：
#:    PASS 算過、FAIL 算不過（FAIL → 總判 fail → 里程碑追溯會攔下來）。

#: 人測結果的合法值 → 正本結果狀態。
MANUAL_RESOLVE_STATUSES = {
    "passed": PASS,
    "failed": FAIL,
}


def pending_manual_checks(conn: sqlite3.Connection,
                          work_id: str) -> List[Dict[str, Any]]:
    """這張單**還沒有人測**的待人測條款。

    **只看人記的結果**：這條條款先前若是必驗、跑不成才改成 manual，
    那筆失敗紀錄不算「人測過」→ 它還是待人測（人還沒測過它）。
    """
    checks = current_checks(conn, work_id)
    results = results_for(conn, work_id)
    out: List[Dict[str, Any]] = []
    for check in checks.values():
        if check.get("execution_kind") != EXEC_MANUAL:
            continue
        if human_result_for(results, check["id"]) is not None:
            continue
        out.append({
            "id": check["id"],
            "requirement_id": check.get("requirement_id") or "",
            "method": check.get("method") or "",
            "scope": check.get("scope") or "",
            "threshold": check.get("threshold") or "",
            "needs": check.get("manual_needs") or "",
            "how": check.get("manual_how") or "",
            "required": int(check.get("required") or 0),
        })
    return out


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """這張表在不在這個資料庫裡。"""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,)).fetchone()
    return row is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """這張表有沒有這個欄位。"""
    try:
        rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    except sqlite3.DatabaseError:
        return False
    return any(row["name"] == column for row in rows)


def awaiting_items(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**等人裁決的事項**（工單＋問題單）。

    **這是既有等待清單**（引擎的 `awaiting_list` 也呼叫這裡）→
    狀態查詢與看板都用同一份，不要重複造。
    """
    rows = conn.execute(
        "SELECT id, title, state, awaiting_reason, rework_count, revision_count"
        " FROM works WHERE awaiting_human = 1 ORDER BY id").fetchall()
    out: List[Dict[str, Any]] = [dict(r) for r in rows]
    issues = conn.execute(
        "SELECT id, state, return_count, awaiting_reason FROM issues"
        " WHERE awaiting_human = 1 ORDER BY id").fetchall()
    out.extend({"id": row["id"], "title": "ISSUE", "state": row["state"],
                    "awaiting_reason": row["awaiting_reason"] or "issue_return",
                    "return_count": row["return_count"]} for row in issues)
    return out


def _epoch_of(timestamp: str) -> float:
    """時間字串（`YYYY-MM-DDTHH:MM:SS`）→ epoch 秒。格式不對回 0。"""
    try:
        return time.mktime(time.strptime(timestamp[:19], "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return 0.0


def stuck_threshold_hours(stage: str) -> float:
    """這一根棒的**卡住門檻**（小時）——施工棒 4 小時、其他棒 2 小時（寫死）。"""
    if stage in (BUILD, REWORK_BUILD):
        return float(STUCK_BUILD_THRESHOLD_HOURS)
    return float(STUCK_OTHER_THRESHOLD_HOURS)


def stuck_works(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**被標卡住的工單**（10.8d 的第五類待人事項）。

    逐筆列：工單編號、標題、狀態、最後副作用時間、無副作用時數、
    目前執行者（角色與簡稱）。**排序依最後副作用時間由舊到新**。
    """
    rows = conn.execute(
        "SELECT w.id, w.title, w.state, w.assigned_role, w.assigned_session,"
        " w.last_side_effect_at, w.created_at FROM works w"
        " WHERE w.stuck_flag = 1 AND w.state <> ?"
        " ORDER BY COALESCE(w.last_side_effect_at, w.created_at) ASC, w.id ASC",
        (CLOSED,)).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        baseline = _text(row["last_side_effect_at"]) or _text(row["created_at"])
        hours = (time.time() - _epoch_of(baseline)) / 3600.0 if baseline else 0.0
        seat = conn.execute(
            "SELECT short_name FROM roles WHERE session_id = ?",
            (row["assigned_session"] or "",)).fetchone()
        out.append({
            "code": GAP_STUCK_NO_SIDE_EFFECT,
            "work_id": row["id"] or "",
            "title": row["title"] or "",
            "state": row["state"] or "",
            "last_side_effect_at": baseline,
            "no_side_effect_hours": round(max(0.0, hours), 2),
            "executor_role": row["assigned_role"] or "",
            "executor_short_name": (seat["short_name"] if seat else "") or "",
            "threshold_hours": stuck_threshold_hours(row["state"] or ""),
        })
    return out


def pending_human_items(conn: sqlite3.Connection) -> Dict[str, Any]:
    """**待人事項**（2025-12-31 完整規劃 §5.3a）：三類，逐筆列。

    1. `manual_checks`：**待人測條款**——工單編號、條款編號、`manual_needs`、
       `manual_how`、引用的手工準備票編號與狀態。
    2. `input_tickets`：**未解決的手工準備票**——票編號、標題、問題、開票時間、
       被幾條條款引用。
    3. `awaiting`：**等人裁決事項**（沿用既有等待清單，不重複造）。
    4. `unproven`：**未證明**（2026-12-31 完整規劃 10.1c）——工單編號、
       承重事實、目前證明等級、未證明理由與待證條件、結案時間。

    **排序**：依開立時間由舊到新。
    **數量為零時給空清單，不省略欄位**（要能一眼看出「真的沒有」）。

    **手工準備票是第二期（3.3a／5.1a）才有的東西** → 這裡照著「有沒有」
    動態處理：表還沒建、欄位還沒加 → 那兩項就是空清單（不報錯、不猜形狀）。
    """
    manual_checks: List[Dict[str, Any]] = []
    has_ticket_ref = _column_exists(conn, "checks", "input_ticket_id")
    has_human_doc = _column_exists(conn, "checks", "human_doc")
    ticket_status: Dict[str, str] = {}
    if _table_exists(conn, "decision_tickets"):
        for row in conn.execute(
                "SELECT id, status FROM decision_tickets").fetchall():
            ticket_status[str(row["id"])] = str(row["status"] or "")
    rows = conn.execute(
        "SELECT work_id, id, manual_needs, manual_how, needs_user, created_at"
        " FROM checks"
        " WHERE execution_kind = ? ORDER BY created_at, work_id, id",
        (EXEC_MANUAL,)).fetchall()
    for row in rows:
        item: Dict[str, Any] = {
            "work_id": row["work_id"] or "",
            "check_id": row["id"] or "",
            "manual_needs": row["manual_needs"] or "",
            "manual_how": row["manual_how"] or "",
            # **10.9.12**：`needs_user` 原文照舊呈現（只是**計入字數預算**，
            # 不准把自由文字拼成長段落）。
            "needs_user": row["needs_user"] or "",
            "input_ticket_id": "",
            "input_ticket_status": "",
            "created_at": row["created_at"] or "",
        }
        if has_ticket_ref:
            ref = conn.execute(
                "SELECT input_ticket_id FROM checks WHERE work_id = ? AND id = ?",
                (row["work_id"], row["id"])).fetchone()
            ticket_id = str((ref["input_ticket_id"] if ref else "") or "")
            item["input_ticket_id"] = ticket_id
            item["input_ticket_status"] = ticket_status.get(ticket_id, "")
        # **10.9.12：決策文件全文照模板欄位呈現**——
        # 不要把自由文字拼成長段落（人看不懂就不看）。
        item["human_doc"] = {}
        if has_human_doc:
            doc_row = conn.execute(
                "SELECT human_doc FROM checks WHERE work_id = ? AND id = ?",
                (row["work_id"], row["id"])).fetchone()
            item["human_doc"] = _json_object(doc_row["human_doc"] if doc_row else "")
        manual_checks.append(item)

    input_tickets: List[Dict[str, Any]] = []
    if _table_exists(conn, "decision_tickets"):
        ticket_rows = conn.execute(
            "SELECT id, title, question, status, created_at FROM decision_tickets"
            " WHERE type = 'task' AND status <> 'resolved' AND status <> 'closed_oos'"
            " ORDER BY created_at, id").fetchall()
        for row in ticket_rows:
            referenced = 0
            if has_ticket_ref:
                referenced = int(conn.execute(
                    "SELECT COUNT(*) AS n FROM checks WHERE input_ticket_id = ?",
                    (row["id"],)).fetchone()["n"] or 0)
            input_tickets.append({
                "ticket_id": row["id"] or "",
                "title": row["title"] or "",
                "question": row["question"] or "",
                "status": row["status"] or "",
                "opened_at": row["created_at"] or "",
                "referenced_by": referenced,
            })

    unproven: List[Dict[str, Any]] = []
    if _column_exists(conn, "works", "unproven"):
        rows = conn.execute(
            "SELECT id, load_bearing_fact, proof_level, updated_at FROM works"
            " WHERE unproven = 1 AND state = ? ORDER BY updated_at, id",
            (CLOSED,)).fetchall()
        unproven.extend({
            "work_id": row["id"] or "",
            "load_bearing_fact": row["load_bearing_fact"] or "",
            "proof_level": row["proof_level"],
            "unproven_reason": unproven_reason_of(conn, row["id"] or ""),
            "closed_at": row["updated_at"] or "",
        } for row in rows)

    # **第六類：安全類候選等人裁示**（2027-01-01 完整規劃 10.9.11）——
    # 安全類候選影子回放誤擋 >0 → **停在驗證中**，不自動退回、不自動放行；
    # 人沒裁示它就永遠不動 → 一定要在待人類清單裡看得見。
    safety_candidates: List[Dict[str, Any]] = []
    if _table_exists(conn, "rule_candidates"):
        safety_candidates.extend({
            "candidate_id": int(row["id"]),
            "statement": row["statement"] or "",
            "category": row["category"] or RULE_CATEGORY_SAFETY,
            "counterexample": row["counterexample"] or "",
            "confidence": row["confidence"],
            "status": row["status"] or "",
            "updated_at": row["updated_at"] or "",
        } for row in conn.execute(
            "SELECT id, statement, category, counterexample, confidence,"
            " status, updated_at FROM rule_candidates"
            " WHERE category = ? AND status = ? ORDER BY id",
            (RULE_CATEGORY_SAFETY, "validating")).fetchall())

    return {"manual_checks": manual_checks,
            "input_tickets": input_tickets,
            "awaiting": awaiting_items(conn),
            # **第四類：未證明**（2026-12-31 完整規劃 10.1c）——
            # 明說未證明卻結案的工單掛在這裡，**不准結案後就消失**。
            "unproven": unproven,
            # **第五類：卡住工單**（2027-01-01 完整規劃 10.8d）——
            # 卡住＝**太久沒有副作用**（狀態變更／交件被收下／證據登記／
            # 檔案指紋變化），**不看自報進度**。
            # 人可以選**換執行者**或**繼續**（引擎不自動換人）。
            "stuck": stuck_works(conn),
            # **第六類：安全類候選等人裁示**（2027-01-01 完整規劃 10.9.11）。
            "safety_candidates": safety_candidates}


def project_manual_tests(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """**整個專案**還沒人測的待人測條款（CLI `fbflow manual list`）。"""
    rows = conn.execute(
        "SELECT work_id, id, requirement_id, method, scope, threshold, required,"
        " manual_needs, manual_how FROM checks WHERE execution_kind = ?"
        " ORDER BY work_id, id", (EXEC_MANUAL,)).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        done = conn.execute(
            "SELECT evidence_id FROM results WHERE work_id = ? AND check_id = ?"
            " ORDER BY round DESC LIMIT 1", (row["work_id"], row["id"])).fetchone()
        if done is not None and not str(done["evidence_id"] or "").strip():
            continue
        out.append({
            "work_id": row["work_id"],
            "id": row["id"],
            "requirement_id": row["requirement_id"] or "",
            "method": row["method"] or "",
            "scope": row["scope"] or "",
            "threshold": row["threshold"] or "",
            "needs": row["manual_needs"] or "",
            "how": row["manual_how"] or "",
            "required": int(row["required"] or 0),
        })
    return out


def resolve_manual_check(conn: sqlite3.Connection, work_id: str, check_id: str,
                         status: str, note: str = "",
                         actor: str = "human") -> Dict[str, Any]:
    """**人**把一條待人測條款的結果記進正本（CLI `fbflow manual resolve`）。

    - `status` 只能是 `passed`／`failed`（對應正本狀態 PASS／FAIL）。
    - 記完之後這條 check **回到正常判定**：PASS 算過、FAIL 算不過。
    - **只有人走這條路**——agent 不能自己把待人測條款標成通過（那是假綠燈）。

    回傳 `{ok, check_id, status, work_id, verdict}`；`ok=False` 時 `error` 說明原因。
    """
    key = _text(status).lower()
    if key not in MANUAL_RESOLVE_STATUSES:
        return {"ok": False, "error": "status 只能是 passed 或 failed（收到 %r）" % status}
    check = current_checks(conn, work_id).get(check_id)
    if check is None:
        return {"ok": False, "error": "工單 %s 沒有 %s 這條 check" % (work_id, check_id)}
    if check.get("execution_kind") != EXEC_MANUAL:
        return {"ok": False,
                "error": "%s 不是待人測條款（execution_kind=%s）"
                         % (check_id, check.get("execution_kind") or "test")}
    work = load_work(conn, work_id)
    if work is None:
        return {"ok": False, "error": "工單 %s 不存在" % work_id}
    round_no = current_round(work)
    conn.execute(
        store.SQL_RESULT_UPSERT,
        (work_id, check_id, round_no, MANUAL_RESOLVE_STATUSES[key],
         _text(note) or "人測結果：%s" % key, None, project.current_code(conn),
         store.now()))
    store.journal(conn, "manual.resolved", work_id, actor=actor,
                  detail={"check_id": check_id, "status": key, "note": _text(note)})
    verdict = compute_verdict(conn, work_id)
    conn.execute(store.SQL_WORK_SET_VERDICT,
                 (verdict, store.now(), work_id))
    return {"ok": True, "work_id": work_id, "check_id": check_id,
            "status": key, "verdict": verdict}


# ---------------------------------------------------------------- 人的裁決在結案層生效
#
#: **為什麼要有這一段**（2026-12-15 DEC-038，live 實測）：
#:
#: `compute_verdict` 只看 `checks` ＋ `results`，**不看人做過什麼**。
#: 於是會出現這種落差（live 實例 W-030）：
#:
#: - 人親自看過那張單的殘缺、逐條寫明理由、裁決收掉（`awaiting abort`，18:59）；
#: - 工單 `state=closed`；
#: - 但結果欄位仍是 AC-02 FAIL／AC-03、AC-04 PARTIAL → 總判 `fail`；
#: - 里程碑續段守衛與專案結案的雙向追溯**都拿這個總判來擋** →
#:   人已經拍板了，引擎卻說「沒通過」→ 流程卡死。
#:
#: **這不是放寬驗收標準**：人的裁決本來就是「這一段的驗收方式由人裁決」，
#: 只是引擎在**下一層**（里程碑／專案結案）沒有認這筆裁決。
#:
#: **「人的裁決」怎麼認**——靠**這兩種痕跡**，兩者都不是引擎自己會產生的：
#:
#: 1. `decisions.action = 'awaiting.abort'`（且理由非空）：
#:    `awaiting resolve` **只有人類控制面（CLI）能走**——
#:    MCP 工具清單裡沒有 `fbflow_awaiting_resolve`
#:    （見 `tests/test_mcp_server.py::TestHumanCommandsNotExposed`），
#:    引擎自己只會「標待人裁決」，不會替人 abort。
#:    → 這筆紀錄代表**人親自收掉這張單**。
#: 2. `threshold_approvals`：**人核准過的門檻**（用掉沒用掉都算）——
#:    核准本身就是「這條 check 被人接受」的紀錄。

def human_closure_decision(conn: sqlite3.Connection,
                            work_id: str) -> Optional[Dict[str, Any]]:
    """**人裁決收掉這張單**的紀錄 → `{decision_id, reason, created_at}`；沒有回 None。

    只認 `awaiting.abort`（人裁決收掉）＋**理由非空**——
    沒有理由的紀錄不算「人看過」。
    """
    rows = conn.execute(
        "SELECT id, detail, created_at FROM decisions"
        " WHERE target_id = ? AND action = 'awaiting.abort' ORDER BY id DESC",
        (work_id,)).fetchall()
    for row in rows:
        reason = ""
        try:
            detail = json.loads(row["detail"] or "{}")
            if isinstance(detail, dict):
                reason = str(detail.get("reason") or "")
        except (TypeError, ValueError):
            reason = ""
        if reason.strip():
            return {"decision_id": row["id"], "reason": reason.strip(),
                    "created_at": row["created_at"]}
    return None


def approved_check_ids(conn: sqlite3.Connection,
                        work_id: str) -> Dict[str, Dict[str, Any]]:
    """人已核准的門檻（**不管用掉沒用掉**）→ `{check_id: 那一筆}`。

    `threshold_approvals()` 只回「還沒用掉的」；這裡要全部——
    因為在里程碑層看的問題是「人核准過」這件事本身，不是一次修訂用掉了沒有。
    """
    rows = conn.execute("SELECT * FROM threshold_approvals WHERE work_id = ?",
                        (work_id,)).fetchall()
    return {r["check_id"]: dict(r) for r in rows}


def gate_satisfied(conn: sqlite3.Connection,
                   work_id: str) -> Tuple[bool, str]:
    """這張單在「里程碑續段／專案結案」這一層算不算過 → `(算過, 理由)`。

    三種算過（任一成立）：

    1. **總判 pass**——所有 `required=1` 的 check 都 PASS（機器算的）。
    2. **人裁決收掉這張單**（`awaiting abort`，理由非空）→ 人的裁決在這一層生效。
    3. **每一條沒 PASS 的 required check 都有人的門檻核准** → 逐條被放行。

    **理由字串會直接進錯誤訊息**——人要知道差在哪，
    不是只看到一句「追溯不通過」。
    """
    work = load_work(conn, work_id)
    if work is None:
        return False, "工單不存在"
    if work.get("state") != CLOSED:
        return False, "工單尚未結案（state=%s）" % work.get("state")
    verdict = compute_verdict(conn, work_id)
    pending_manual = pending_manual_checks(conn, work_id)
    if verdict == VERDICT_PASS:
        if pending_manual:
            return True, "總判 pass（另有 %d 條待人測：%s）" % (
                len(pending_manual),
                "、".join("%s(%s)" % (c["id"], c.get("needs") or "未寫明需要什麼")
                          for c in pending_manual))
        return True, "總判 pass"
    closure = human_closure_decision(conn, work_id)
    if closure:
        return True, "人已裁決收掉（決策 %s）：%s" % (
            closure["decision_id"], closure["reason"][:160])
    approvals = approved_check_ids(conn, work_id)
    required = blocking_checks(conn, work_id)
    if not required:
        return False, "總判 %s；這張單沒有 required check" % verdict
    results = results_for(conn, work_id)
    missing = []
    for check in required:
        row = results.get(check["id"])
        status = row["status"] if row else NOT_RUN
        if status != PASS and check["id"] not in approvals:
            missing.append("%s(%s)" % (check["id"], status))
    if not missing:
        return True, "每條未達標的 required check 都有人的門檻核准"
    return False, "總判 %s；未達標且沒有人核准：%s" % (verdict, "、".join(missing))


# ---------------------------------------------------------------- 證據

def _normalize_evidence_path(project_root: str, raw: str) -> Optional[str]:
    """把證據路徑正規化成「專案根內的相對路徑」。

    - **相對路徑** → 原樣回傳（`resolve_inside` 會驗它有沒有逃出根）。
    - **絕對路徑、落在專案根內** → 換成相對路徑回傳。
      這是 agent 最常踩的坑：它把產物寫在專案根、卻回報絕對路徑
      （`/Users/…/1111111/fbf-e2e-checklist.md`），`resolve_inside` 把絕對路徑
      當逃逸一律拒 → 歸成 `evidence.missing`，檔案明明存在也白交（實測 W-001/W-003
      每輪都卡在這）。檔案在根內就合法化，別讓格式擋掉實質交件。
    - **絕對路徑、逃出專案根** → 回 None（等同 `..` 逃逸，拒絕）。
    """
    raw = _text(raw).strip().replace("\\", "/")
    if not raw:
        return raw
    if not os.path.isabs(raw):
        return raw
    root = os.path.realpath(os.path.abspath(os.path.expanduser(project_root)))
    target = os.path.realpath(raw)
    if target == root or target.startswith(root + os.sep):
        return os.path.relpath(target, root).replace("\\", "/")
    return None


def touch_side_effect(conn: sqlite3.Connection, work_id: str) -> None:
    """**副作用時間只由引擎寫入**（2027-01-01 完整規劃 10.8b）。

    把 `works.last_side_effect_at` 更新為現在時間；
    若 `stuck_flag` 原本是 1 → 同時改回 0 並在 `journal` 記
    `work.stuck_cleared_by_side_effect`（卡住後自己恢復了，
    待人類清單自動消失，不需要人再處理）。

    **只動這兩個欄位**——不動狀態、不動版本號。
    """
    row = conn.execute(
        "SELECT stuck_flag FROM works WHERE id = ?", (work_id,)).fetchone()
    if row is None:
        return
    now = store.now()
    if int(row["stuck_flag"] or 0) == 1:
        conn.execute(
            "UPDATE works SET last_side_effect_at = ?, stuck_flag = 0 WHERE id = ?",
            (now, work_id))
        store.journal(conn, JOURNAL_STUCK_CLEARED, work_id,
                      detail={"work_id": work_id, "last_side_effect_at": now})
        return
    conn.execute(
        "UPDATE works SET last_side_effect_at = ? WHERE id = ?", (now, work_id))


def evidence_rows_are_new(conn: sqlite3.Connection,
                           rows: List[Dict[str, Any]]) -> bool:
    """這批證據裡有沒有**不是重複登記**的（10.8b 的第三、四種副作用）。

    判準寫死：該路徑**第一次登記**，或該路徑的雜湊與**上一筆證據紀錄**不同
    → 算新的。**同路徑同雜湊重複登記不算**（不准靠重複登記刷副作用時間）。

    只看交件裡指名的那些路徑——不為了偵測指紋去掃描整個專案目錄。
    """
    for row in rows:
        previous = conn.execute(
            "SELECT sha256 FROM evidence WHERE project_relative_path = ? AND id < ?"
            " ORDER BY id DESC LIMIT 1", (row["path"], row["id"])).fetchone()
        if previous is None or (previous["sha256"] or "") != row["sha256"]:
            return True
    return False


def register_evidence(conn: sqlite3.Connection, project_root: str,
                      items: List[Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把提交的產物指紋建成證據。

    回傳 (證據列, 缺口代碼)。**任何一筆指紋對不上就是缺口**——
    程式自己重算，不採信模型填的大小與雜湊。

    **擷取時間（`captured_at`）由引擎填現在時間**（10.9.4）——
    交件者自填的一律忽略。
    """
    rows: List[Dict[str, Any]] = []
    gaps: List[str] = []
    for item in _as_list(items):
        data = _as_dict(item)
        rel = _text(data.get("path"))
        if not rel:
            gaps.append(GAP_EVIDENCE_MISSING)
            continue
        rel = _normalize_evidence_path(project_root, rel)
        if rel is None:
            # 絕對路徑逃出了專案根目錄 → 等同 `..` 逃逸，一律拒絕。
            gaps.append(GAP_EVIDENCE_MISSING)
            continue
        try:
            absolute = store.resolve_inside(project_root, rel)
        except store.PathEscape:
            gaps.append(GAP_EVIDENCE_MISSING)
            continue
        try:
            size, digest = store.file_fingerprint(absolute)
        except OSError:
            gaps.append(GAP_EVIDENCE_MISSING)
            continue
        submitted_size = data.get("size")
        submitted_sha256 = _text(data.get("sha256")).lower()
        if (isinstance(submitted_size, bool)
                or not isinstance(submitted_size, (int, float))
                or submitted_size != size
                or submitted_sha256 != digest):
            gaps.append(GAP_EVIDENCE_HASH_MISMATCH)
            continue
        evidence_id = store.next_id(conn, "evidence", "E", 6)
        now = store.now()
        conn.execute(
            "INSERT INTO evidence(id, project_relative_path, size, sha256, created_at,"
            " captured_at) VALUES (?,?,?,?,?,?)",
            (evidence_id, rel, size, digest, now, now))
        rows.append({"id": evidence_id, "path": rel, "size": size, "sha256": digest})
    return rows, gaps


# ---------------------------------------------------------------- 守衛

#: **「具體」的機械判準**（2026-12-15 DEC-041）：
#: 解法／修改範圍裡至少要指認一個**照著做得下去**的東西。
#:
#: 認得的四種錨點（寬鬆但有效）：
#:
#: 1. 檔名含副檔名（`app/web/search.html`）；
#: 2. 以 `/` 開頭的路徑或端點（`/api/v1/articles/search`）；
#: 3. 可跑的命令（`pytest`／`python3`／`npm`／`curl`／`sqlite3`…）；
#: 4. 反引號裡像個名字的東西（`app/web/search.html`、`search_service.py`…）。
#:
#: **不認**的：「新增一個頁面」「用元件拼一拼」——指不出東西的描述。
_CONCRETE_ANCHOR = re.compile(
    r"[\w./\\-]+\.(?:py|html|htm|js|jsx|ts|tsx|json|md|sh|yaml|yml|css|txt|csv|sql)\b"
    r"|/[a-zA-Z][\w./-]{3,}"
    r"|\b(?:pytest|python3?|pip|npm|npx|node|curl|sqlite3|git|make|docker|rg)\b"
    r"|`[^`\n]{3,}[/._-][^`\n]*`"
)


def has_concrete_anchor(*texts: Any) -> bool:
    """這些文字裡有沒有「照著做得下去」的具體東西？"""
    for raw in texts:
        if _CONCRETE_ANCHOR.search(_text(raw)):
            return True
    return False


def _collect_solutions(payload: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把 payload 的 `solutions` 收成清單，並回**機械缺口**。

    缺口：案數不足、兩案其實同一案、欄位沒填齊。

    **SUBAGENT 已取消（2026-11-23）**：不再要求 `subagent_context_id`、
    不再檢查兩案 context 是否不同、引擎也不再回平台核對 context——
    THINKER 一棒直接產兩案。
    """
    gaps: List[str] = []
    raw = _as_list(payload.get("solutions"))
    solutions: List[Dict[str, Any]] = []
    for item in raw:
        data = _as_dict(item)
        context_id = _text(data.get("subagent_context_id"))
        approach = _text(data.get("approach"))
        missing = [f for f in SOLUTION_REQUIRED_FIELDS if not _text(data.get(f))]
        if missing:
            gaps.append(GAP_SOLUTION_FIELD_MISSING)
        # **解法要具體到「照著做得下去」**（2026-12-15 DEC-041）。
        # 病根：工單切得不夠具體 → 解法只能寫成空泛建議（「用元件拼一拼」）→
        # 下游驗收方式也只能空泛，WORKER 最後自己去做架構選擇。
        # 機械判準：這一案的 approach 或 change_scope 至少指認一個具體東西
        # （檔案路徑／端點／欄位／可跑指令／反引號名字）。
        if not has_concrete_anchor(data.get("approach"), data.get("change_scope")):
            gaps.append(GAP_SOLUTION_NOT_CONCRETE)
        solutions.append({
            "subagent_context_id": context_id,
            "approach": approach,
            "cost": _text(data.get("cost")),
            "change_scope": _text(data.get("change_scope")),
            "effort": _text(data.get("effort")),
            "risk": _text(data.get("risk")),
            "verifiable_by": _text(data.get("verifiable_by")),
            "reuses": _text(data.get("reuses")),
        })

    if len(solutions) < 2:
        gaps.append(GAP_SOLUTIONS_COUNT)

    # 內容取捨不同：不得兩案在 approach／cost／change_scope 全部相同
    distinct = {(s["approach"], s["cost"], s["change_scope"]) for s in solutions}
    if len(distinct) < len(solutions):
        gaps.append(GAP_SOLUTION_TOO_SIMILAR)
    return solutions, gaps


def issue_solution_gaps(payload: Dict[str, Any]) -> List[str]:
    """ISSUE 的兩案機械檢查——跟工單 design 棒**同一條硬約束**。

    spec 第 4(b) 步：ISSUE 的解法也要兩案（THINKER 一棒直接產出）。
    """
    _, gaps = _collect_solutions(payload)
    return gaps


def _guard_design(conn: sqlite3.Connection, work: Dict[str, Any],
                  payload: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """設計方案中：至少兩案，內容取捨不同。

    **這裡只擋機械事實**（有沒有填、兩案是不是其實同一案）。
    SUBAGENT 已取消（2026-11-23）→ 不再要求 context id、不再回平台核對。
    """
    solutions, gaps = _collect_solutions(payload)
    priorities = [_text(_as_dict(item).get("priority")) for item in _as_list(payload.get("solutions"))]
    if sorted(priorities) != ["best", "fastest"]:
        gaps.append("solution.priority_invalid")
    for solution, priority in zip(solutions, priorities, strict=False):
        solution["priority"] = priority
    if not _text(payload.get("design_note")):
        gaps.append(GAP_DESIGN_NOTE_MISSING)
    return gaps, {"solutions": solutions, "design_note": _text(payload.get("design_note"))}


def _raw_text(value: Any) -> str:
    """**原樣字串**（不算字數用 `_text`——那個會 strip 且只收字串）。

    字數算法寫死（10.9.12）：用 Python 字串長度（Unicode 字元數），
    空白與標點都算 → **不能用 strip 過的字串算**。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _json_object(raw: Any) -> Dict[str, Any]:
    """**把一段 JSON 讀成物件**（讀不出來回空物件）。"""
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return dict(value) if isinstance(value, dict) else {}


def human_doc_budget(doc: Any) -> int:
    """**決策文件的字數預算**（10.9.12 寫死）。

    預算＝決策筆數 × 300 ＋ 風險筆數 × 100，**總上限 2000 字**
    （兩者取較小值）。
    """
    doc = doc if isinstance(doc, dict) else {}
    decisions = doc.get("decisions")
    decisions = decisions if isinstance(decisions, list) else []
    risks = doc.get("risks")
    risks = risks if isinstance(risks, list) else []
    return min(len(decisions) * HUMAN_DOC_DECISION_BUDGET
               + len(risks) * HUMAN_DOC_RISK_BUDGET,
               HUMAN_DOC_BUDGET_CAP)


def human_doc_chars(doc: Any, needs_user: str = "") -> int:
    """**決策文件的實際字數**（10.9.12 寫死）。

    ＝ `ask` ＋ 每筆決策的 `title`／`detail`／`recommendation`
    ＋ 每筆風險的 `title`／`detail` ＋ 條款 `needs_user` 自由文字
    （**防止把長文塞進自由文字繞過預算**）。
    **圖表標題不計字數**。
    """
    doc = doc if isinstance(doc, dict) else {}
    total = len(_raw_text(doc.get("ask") or ""))
    for item in _as_list(doc.get("decisions")):
        item = item if isinstance(item, dict) else {}
        for key in ("title", "detail", "recommendation"):
            total += len(_raw_text(item.get(key) or ""))
    for item in _as_list(doc.get("risks")):
        item = item if isinstance(item, dict) else {}
        for key in ("title", "detail"):
            total += len(_raw_text(item.get(key) or ""))
    total += len(_raw_text(needs_user or ""))
    return total


#: **決策文件的模板形狀**（10.9.12 寫死）：哪個鍵必填、哪些可空。
HUMAN_DOC_REQUIRED_KEYS = ("title", "detail", "recommendation")
HUMAN_DOC_RISK_KEYS = ("title", "detail")
HUMAN_DOC_CHART_KEYS = ("title", "kind")


def check_human_doc(doc: Any, needs_user: str = ""
                    ) -> Tuple[List[str], List[Dict[str, str]]]:
    """**決策文件的守衛**（10.9.12）。

    回（缺口代碼清單，逐條解說）。

    **模板形狀寫死**：

    - `ask`：字串，一句話講清要人做什麼決定。
    - `decisions`：陣列，**至少 1 筆**，每筆 `title`／`detail`／`recommendation`
      三鍵必填非空。
    - `risks`：陣列，可空，每筆 `title`／`detail` 必填非空。
    - `charts`：陣列，可空，每筆 `title`／`kind`，**至多 2 筆**。

    **字數預算寫死**：預算＝決策 × 300 ＋ 風險 × 100，總上限 2000；
    實際字數 > 預算、或圖表超過 2 個 → `human_doc.over_budget`。
    """
    gaps: List[str] = []
    details: List[Dict[str, str]] = []
    if not isinstance(doc, dict) or not doc:
        gaps.append(GAP_HUMAN_DOC_MISSING)
        details.append(_explain_detail(
            GAP_HUMAN_DOC_MISSING, "human_doc",
            "這條要人拍板，卻**沒附決策文件**（`human_doc`）。",
            "要人拍板就附決策文件：ask／decisions／risks／charts。",
            '{"ask": "請拍板要不要上線", "decisions": [{"title": "上不上線",'
            ' "detail": "說明", "recommendation": "建議先上"}], "risks": [],'
            ' "charts": []}'))
        return gaps, details

    # **模板逐鍵查**（缺哪個鍵就指名哪個鍵）。
    if not _raw_text(doc.get("ask") or "").strip():
        gaps.append(GAP_HUMAN_DOC_MISSING)
        details.append(_explain_detail(
            GAP_HUMAN_DOC_MISSING, "human_doc.ask",
            "決策文件缺 `ask`——要人做什麼決定要一句話講清楚。",
            "`ask` 是一句話：人要拍板的是什麼。",
            '"ask": "請拍板要不要上線"'))

    decisions = doc.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        gaps.append(GAP_HUMAN_DOC_MISSING)
        details.append(_explain_detail(
            GAP_HUMAN_DOC_MISSING, "human_doc.decisions",
            "決策文件缺 `decisions`——**至少要有一筆**讓人拍板的選項。",
            "`decisions` 至少 1 筆，每筆要有 title／detail／recommendation。",
            '"decisions": [{"title": "上不上線", "detail": "說明",'
            ' "recommendation": "建議先上"}]'))
    else:
        for index, item in enumerate(decisions):
            item = item if isinstance(item, dict) else {}
            for key in HUMAN_DOC_REQUIRED_KEYS:
                if _raw_text(item.get(key) or "").strip():
                    continue
                gaps.append(GAP_HUMAN_DOC_MISSING)
                details.append(_explain_detail(
                    GAP_HUMAN_DOC_MISSING,
                    "human_doc.decisions[%d].%s" % (index, key),
                    "第 %d 筆決策缺 `%s`——三鍵都要填（title／detail／"
                    "recommendation）。" % (index + 1, key),
                    "每筆決策都要有 title／detail／recommendation 三鍵。",
                    '{"title": "上不上線", "detail": "說明",'
                    ' "recommendation": "建議先上"}'))

    risks = doc.get("risks")
    if isinstance(risks, list):
        for index, item in enumerate(risks):
            item = item if isinstance(item, dict) else {}
            for key in HUMAN_DOC_RISK_KEYS:
                if _raw_text(item.get(key) or "").strip():
                    continue
                gaps.append(GAP_HUMAN_DOC_MISSING)
                details.append(_explain_detail(
                    GAP_HUMAN_DOC_MISSING,
                    "human_doc.risks[%d].%s" % (index, key),
                    "第 %d 筆風險缺 `%s`。" % (index + 1, key),
                    "每筆風險都要有 title／detail。",
                    '{"title": "上線後回滾要時間", "detail": "會怎樣"}'))

    charts = doc.get("charts")
    chart_count = len(charts) if isinstance(charts, list) else 0
    if isinstance(charts, list):
        for index, item in enumerate(charts):
            item = item if isinstance(item, dict) else {}
            for key in HUMAN_DOC_CHART_KEYS:
                if _raw_text(item.get(key) or "").strip():
                    continue
                gaps.append(GAP_HUMAN_DOC_MISSING)
                details.append(_explain_detail(
                    GAP_HUMAN_DOC_MISSING,
                    "human_doc.charts[%d].%s" % (index, key),
                    "第 %d 個圖表缺 `%s`。" % (index + 1, key),
                    "每個圖表都要有 title／kind。",
                    '{"title": "各階段耗時", "kind": "bar"}'))
    if chart_count > HUMAN_DOC_CHART_LIMIT:
        gaps.append(GAP_HUMAN_DOC_OVER_BUDGET)
        details.append(_explain_detail(
            GAP_HUMAN_DOC_OVER_BUDGET, "human_doc.charts",
            "圖表 %d 個，超過上限 %d 個——**圖表不能代替文字說明**。"
            % (chart_count, HUMAN_DOC_CHART_LIMIT),
            "圖表至多 %d 個，標題不計字數。" % HUMAN_DOC_CHART_LIMIT,
            '"charts": []'))

    chars = human_doc_chars(doc, needs_user)
    budget = human_doc_budget(doc)
    if chars > budget:
        gaps.append(GAP_HUMAN_DOC_OVER_BUDGET)
        details.append(_explain_detail(
            GAP_HUMAN_DOC_OVER_BUDGET, "human_doc",
            "實際 %d 字，預算 %d 字，**超過 %d 字**（圖表 %d 個）。"
            % (chars, budget, chars - budget, chart_count),
            "預算＝決策筆數 × %d ＋ 風險筆數 × %d，總上限 %d 字；"
            "寫不下就刪重點，不要把長文塞進 `needs_user` 自由文字。"
            % (HUMAN_DOC_DECISION_BUDGET, HUMAN_DOC_RISK_BUDGET,
               HUMAN_DOC_BUDGET_CAP),
            '"ask": "請拍板要不要上線"'))
    return gaps, details


def clause_needs_human(data: Dict[str, Any], kind: str) -> bool:
    """**這條條款要不要人拍板**（10.9.12 適用範圍寫死）。

    `needs_user` 非空（要人給關鍵資料）**或** `execution_kind` 是待人測值
    → 要人拍板 → 必須附決策文件。
    """
    if _raw_text(data.get("needs_user") or "").strip():
        return True
    return kind == EXEC_MANUAL


def _guard_acceptance(conn: sqlite3.Connection, work: Dict[str, Any],
                      payload: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """驗收方式設計中：選案理由 ＋ 每條 check 指向已確認需求。"""
    gaps: List[str] = []
    selection = normalize_selection(payload.get("selection"))
    checks_raw = _as_list(payload.get("checks"))

    selectors = solution_selectors(
        current_solutions(conn, work["id"], round_no=current_round(work)))
    selected = _text(selection.get("solution_id"))
    if not selected or not _text(selection.get("reason")):
        gaps.append(GAP_SELECTION_MISSING)
    if selected and selected not in selectors:
        gaps.append(GAP_SELECTION_UNKNOWN_SOLUTION)
    # 重工驗收方式設計：這一輪的解法必須已經在（重工解法設計中交上來了）。
    if work.get("state") == REWORK_ACCEPTANCE_DESIGN and not selectors:
        gaps.append(GAP_SOLUTIONS_COUNT)

    requirements = {r["id"]: dict(r) for r in conn.execute(
        "SELECT * FROM requirements").fetchall()}

    # **這張單宣告驗哪幾層**（2026-12-02 DEC-022）。
    # **舊工單沒有層級 → 空清單 → 不驗層級**（升版不影響既有流程）。
    try:
        work_layers = normalize_layers(json.loads(work.get("validation_layers") or "[]"))
    except (TypeError, ValueError):
        work_layers = []

    # 修改驗收方式的邊界（規格第 5 節）。**在守衛層判定**，
    # 這樣回報的是穩定缺口代碼，而不是一句例外訊息。
    old_checks = current_checks(conn, work["id"])
    old_results = results_for(conn, work["id"])
    # **人已核准的門檻修訂**（2026-11-30，補引擎缺口②）——
    # 核准過的那幾條 check，放寬門檻／required 不再被擋。
    approvals = threshold_approvals(conn, work["id"])

    prepared: List[Dict[str, Any]] = []
    seen_ids = set()
    for item in checks_raw:
        data = _as_dict(item)
        check_id = _text(data.get("id"))
        requirement_id = _text(data.get("requirement_id"))
        method = _text(data.get("method"))
        # **驗收種類要先正規化**（2026-12-24 DEC-053）：待人測（manual）的
        # 必填欄位跟一般 check 不同——它要說明「需要什麼真實資源」。
        kind = _text(data.get("execution_kind")) or EXEC_TEST
        if kind not in EXEC_KINDS:
            kind = EXEC_TEST
        missing = [f for f in ("id", "requirement_id", "method", "scope", "threshold")
                   if not _text(data.get(f))]
        if not _evidence_present(data.get("evidence")):
            # **`evidence` 兩種形狀都收**（2026-12-25 DEC-059）：
            # 字串或指紋物件 `{path,size,sha256}`。
            # 舊寫法用 `_text()` → 物件被當成「沒填」→ 明明填滿了卻被退件。
            missing.append("evidence")
        if missing:
            # **同一個缺口代碼只報一次**（2026-12-25 DEC-059）：
            # 三條 check 各缺一格 → 三個一樣的代碼 → 退件理由讀起來像「壞掉三次」。
            # 哪一格壞由 `explain_check_fields` 逐條說清楚。
            if GAP_CHECK_FIELD_MISSING not in gaps:
                gaps.append(GAP_CHECK_FIELD_MISSING)
        manual_needs = _text(data.get("manual_needs"))
        manual_how = _text(data.get("manual_how"))
        if kind == EXEC_MANUAL and not manual_needs:
            # **待人測條款一定要說明需要什麼真實資源**——
            # 否則待人測清單只是「有一條沒測」，人拿到也不知道要備什麼。
            gaps.append(GAP_CHECK_MANUAL_NEEDS_MISSING)
        if kind == EXEC_MANUAL and not manual_how:
            # **人怎麼測**也要寫（DEC-053 原本只擋 needs）：
            # 人拿到清單要知道「備好什麼之後，做哪幾步算過」。
            gaps.append(GAP_CHECK_MANUAL_NEEDS_MISSING)

        # **要不要人給關鍵資料**（2026-12-25 DEC-058）——
        # 「這條能不能自己設計測試資料」是**必答題**，不是可選項。
        #
        # 兩道閘：
        # 1. 說了要人給資源，卻宣告成 test（引擎在開發流程要真的跑）→ **擋**。
        #    這種條款會讓工作流在**沒有任何錯誤**的情況下停下來等人。
        # 2. method／scope 看起來要人給資源，卻**沒明說** → **擋**，
        #    要它講清楚（不需要就填空字串）。
        needs_user_raw = data.get("needs_user")
        needs_user = _text(needs_user_raw)
        declared_needs_user = needs_user_raw is not None
        scope_text = _text(data.get("scope"))
        probe = ("%s %s" % (method, scope_text)).lower()
        resource_hits = [m for m in REAL_RESOURCE_MARKERS if m.lower() in probe]
        if needs_user and kind != EXEC_MANUAL:
            gaps.append(GAP_CHECK_NEEDS_USER_WITH_TEST)
        if resource_hits and not declared_needs_user and kind != EXEC_MANUAL:
            # 待人測條款本來就寫明了要人給什麼（`manual_needs`）→ 不用再問一次。
            gaps.append(GAP_CHECK_NEEDS_USER_UNDECLARED)

        # **要人資料的條款必須掛一張手工準備票**（規格 5.1a）。
        #
        # `needs_user` 是自由文字：沒有狀態、沒有追蹤、給了沒人跑 →
        # 掛一張 `type='task'` 的票，資料到齊後才走得了補驗（5.4c）。
        # **一張票可以被多條條款引用**（一次投放解多條）→ 這裡不查重複。
        input_ticket_id = _text(data.get("input_ticket_id"))
        if needs_user and not input_ticket_id:
            gaps.append(GAP_CHECK_INPUT_TICKET_MISSING)
        elif input_ticket_id and _table_exists(conn, "decision_tickets"):
            ticket = conn.execute(
                "SELECT id, type FROM decision_tickets WHERE id = ?",
                (input_ticket_id,)).fetchone()
            if ticket is None or str(ticket["type"] or "") != "task":
                # **票不存在或型別不對**（例如掛了一張查資料票）→ 一樣退回。
                gaps.append(GAP_CHECK_INPUT_TICKET_MISSING)

        # **10.9.12：給人看的決策文件**——
        # 要人拍板的條款（`needs_user` 非空或待人測）**必須附 `human_doc`**；
        # 不涉及人的條款不要求，附了也照預算驗。
        human_doc = data.get("human_doc")
        needs_human = clause_needs_human(data, kind)
        if needs_human and not human_doc:
            gaps.append(GAP_HUMAN_DOC_MISSING)
        elif human_doc:
            human_doc_gaps, _ = check_human_doc(
                human_doc, needs_user if needs_human else "")
            for gap in human_doc_gaps:
                if gap not in gaps:
                    gaps.append(gap)

        requirement = requirements.get(requirement_id)
        if requirement is None:
            gaps.append(GAP_CHECK_REQUIREMENT_UNKNOWN)
        elif not requirement.get("confirmed_at"):
            gaps.append(GAP_REQUIREMENT_UNCONFIRMED)
        elif requirement_id != work["requirement_id"]:
            gaps.append("check.requirement_mismatch")
        if check_id in seen_ids:
            gaps.append("check.duplicate_id")
        required = 1 if data.get("required", True) else 0
        threshold = _text(data.get("threshold"))
        seen_ids.add(check_id)

        # **驗證層級守衛**（2026-12-02 DEC-022）。
        # 這是 W-010 的裂縫的程式版：條款是鏈路層卻用 mock 取證 →
        # 驗收 PASS 但上線即壞，**沒有人負責**。
        # **只有這張單宣告了層級才驗**（舊工單沒有層級 → 不擋）。
        check_layer = _text(data.get("layer"))
        if work_layers:
            layer_problem = check_layer_problem(check_layer, work_layers, method)
            if layer_problem:
                gaps.append(layer_problem[0])
        else:
            check_layer = ""

        # **假資料宣告面**（規格 5.2a／5.2b）。
        #
        # 1. 自動測試（`execution_kind=test`）且驗**邏輯層或產出層**
        #    → 必須宣告 `fixture_kind`（synthetic／sample）。
        # 2. `sample` → 必須附 `fixture_source`（樣本路徑或來源說明）。
        # 3. **鏈路層**的自動測試 → `fixture_kind` 必須為空
        #    （鏈路層要嘛真打，要嘛歸屬整合驗收單）。
        # 4. `synthetic` → `method` 必須寫明邊界案例（文字啟發式：要有「邊界」）。
        #
        # **沿用既有層級規則**：這張單沒宣告層級 → `check_layer` 是空字串
        # → 這幾條不驗（舊工單沒有層級 → 不驗層級，理由比照 DEC-022）。
        fixture_kind = _text(data.get("fixture_kind"))
        fixture_source = _text(data.get("fixture_source"))
        if kind == EXEC_TEST and check_layer in FIXTURE_DECLARED_LAYERS:
            if fixture_kind not in FIXTURE_KINDS:
                gaps.append(GAP_CHECK_FIXTURE_UNDECLARED)
            elif fixture_kind == "sample" and not fixture_source:
                gaps.append(GAP_CHECK_FIXTURE_SOURCE_MISSING)
        if kind == EXEC_TEST and check_layer == CHAIN_LAYER and fixture_kind:
            gaps.append(GAP_CHECK_CHAIN_FIXTURE_FORBIDDEN)
        if fixture_kind == "synthetic" and "邊界" not in method:
            gaps.append(GAP_CHECK_FIXTURE_BOUNDARY_UNDECLARED)

        previous = old_checks.get(check_id)
        if previous is not None:
            # **有人的核准 → 這條 check 允許被修訂**（門檻可放寬、required 可改 false）。
            # 沒有核准 → 照舊擋（規則照舊有效）。
            approved = approvals.get(check_id)
            if int(previous.get("required") or 0) == 1 and required == 0 and not approved:
                gaps.append(GAP_CHECK_REQUIRED_DOWNGRADED)
            if (not _threshold_not_lowered(previous.get("threshold"), threshold)
                    and not approved
                    and kind != EXEC_MANUAL):
                # **待人測條款不比門檻**（2026-12-24 DEC-053）：
                # 它的門檻是「人怎麼判算過」，不是機器可比的數值——
                # 用舊的數值門檻去比「收到信」這種寫法，只會擋下合法的改寫。
                gaps.append(GAP_CHECK_THRESHOLD_LOWERED)

        prepared.append({
            "id": check_id,
            "requirement_id": requirement_id,
            "method": method,
            "scope": _text(data.get("scope")),
            "threshold": threshold,
            "evidence": _evidence_text(data.get("evidence")),
            "required": required,
            "execution_kind": kind,
            "layer": check_layer,
            "manual_needs": manual_needs,
            "manual_how": manual_how,
            # **要不要人給關鍵資料**（2026-12-25 DEC-058）：
            # 空字串＝不需要（引擎自己造得出資料）；非空＝要什麼。
            "needs_user": needs_user,
            # **引用的手工準備票**（規格 5.1a）與**假資料宣告**（規格 5.2a）。
            "input_ticket_id": input_ticket_id,
            "fixture_kind": fixture_kind,
            "fixture_source": fixture_source,
            # **10.9.12：給人看的決策文件**（整份 JSON 存進 `checks.human_doc`）。
            # 舊條款留空不追溯 → 沒有就不寫。
            "human_doc": (json.dumps(human_doc, ensure_ascii=False)
                          if isinstance(human_doc, dict) and human_doc else None),
        })

    # 已有驗收結果的 check 不可刪
    gaps.extend(GAP_CHECK_RESULT_DELETED for check_id in old_checks if check_id not in seen_ids and check_id in old_results)

    if not prepared:
        gaps.append(GAP_CHECKS_MISSING)
    return gaps, {"selection": selection, "checks": prepared}


def _guard_build(conn: sqlite3.Connection, work: Dict[str, Any],
                 payload: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """施工中／重工中：產物指紋、已完成、未完成、自檢、案例數。

    **證據的實際雜湊比對在 `check_stage` 做**（那裡才知道專案根）。
    這裡只做結構檢查。
    """
    gaps: List[str] = []

    if not _text(payload.get("selfcheck")):
        gaps.append(GAP_SELFCHECK_MISSING)
    if "unfinished" not in payload:
        gaps.append(GAP_UNFINISHED_INVALID)
    elif not isinstance(payload.get("unfinished"), list):
        gaps.append(GAP_UNFINISHED_INVALID)
    if not _as_list(payload.get("outputs")):
        gaps.append(GAP_OUTPUTS_MISSING)
    if not _as_list(payload.get("done")):
        gaps.append(GAP_DONE_MISSING)

    cases = _num(payload.get("cases_ran"))
    if cases is None or cases < 1:
        # 純文件／人工檢視的單可以 0 案例，但必須自報 execution_kind=review。
        # **整張單都是待人測（manual）時也允許 0 案例**（2026-12-24 DEC-053）：
        # 沒有任何可在開發流程中跑的判準時，硬要求案例數只會逼人灌水。
        checks = current_checks(conn, work["id"])
        has_test = (not checks) or any(
            c.get("execution_kind") == EXEC_TEST for c in checks.values())
        if has_test and _text(payload.get("execution_kind")) != EXEC_REVIEW:
            gaps.append(GAP_CASES_ZERO)
    return gaps, {"outputs": _as_list(payload.get("outputs")),
                  "done": _as_list(payload.get("done")),
                  "unfinished": _as_list(payload.get("unfinished")),
                  "selfcheck": _text(payload.get("selfcheck")),
                  "cases_ran": int(cases) if cases is not None else 0,
                  "execution_kind": _text(payload.get("execution_kind")) or EXEC_TEST}


def _guard_verify(conn: sqlite3.Connection, work: Dict[str, Any],
                  payload: Dict[str, Any],
                  session_id: str = "") -> Tuple[List[str], Dict[str, Any]]:
    """驗收中：每條 check 都要有結果；不可驗自己在本工單的施工。"""
    gaps: List[str] = []
    checks = current_checks(conn, work["id"])
    raw_results = _as_list(payload.get("results"))
    prepared: List[Dict[str, Any]] = []
    seen = set()
    for item in raw_results:
        data = _as_dict(item)
        check_id = _text(data.get("id"))
        status = _text(data.get("status")).upper()
        if status not in RESULT_STATUSES:
            gaps.append(GAP_RESULT_STATUS_INVALID)
        if check_id in seen:
            gaps.append(GAP_RESULT_MISSING)
        seen.add(check_id)
        if check_id not in checks:
            gaps.append(GAP_RESULT_MISSING)
            continue
        if checks[check_id].get("execution_kind") == EXEC_MANUAL:
            # **待人測條款不收結果**（2026-12-24 DEC-053）。
            # 這條還沒有人測——agent 交上來的 PASS 是**假綠燈**（人根本沒測過）。
            # → 忽略它（不存），並留下痕跡，讓人知道有 agent 想把它「PASS」掉。
            store.journal(conn, "check.manual_result_ignored", work["id"],
                          actor=session_id or "unknown",
                          detail={"check_id": check_id, "status": status})
            continue
        reason = _text(data.get("reason"))
        # **證據形狀寬容**（2026-12-26 DEC-060）：單一物件或清單都收。
        evidence = _as_evidence_dict(data.get("evidence"))
        if not reason:
            gaps.append(GAP_RESULT_MISSING)
        if not _text(evidence.get("path")):
            gaps.append(GAP_RESULT_EVIDENCE_MISSING)
        prepared.append({
            "id": check_id,
            "status": status,
            "reason": reason,
            "evidence": evidence,
        })

    for check_id, check in checks.items():
        # **待人測條款不用交結果**——它由人測完再記（CLI `fbflow manual resolve`）。
        if check.get("execution_kind") == EXEC_MANUAL:
            continue
        if check_id not in seen:
            gaps.append(GAP_RESULT_MISSING)

    # 不可自做自驗：驗收者不得是本工單施工階段的執行 session
    builder = conn.execute(
        "SELECT assigned_session FROM tasks WHERE work_id = ? AND stage IN (?, ?)"
        " ORDER BY created_at DESC LIMIT 1",
        (work["id"], BUILD, REWORK_BUILD)).fetchone()
    if builder and builder["assigned_session"] and \
            builder["assigned_session"] == session_id:
        gaps.append(GAP_SELF_VERIFY)

    # **10.9.6：施工者與驗收者必須是不同的人**——**換工作階段不算換人**。
    #
    # 人的判準是**角色 ＋ 簡稱**（查 `roles` 表，工作階段綁定的那列）；
    # 查不到角色綁定 → 退回用工作階段編號比對（就是上面那條既有守衛）。
    if builder and builder["assigned_session"]:
        builder_identity = actor_identity(conn, builder["assigned_session"])
        verifier_identity = actor_identity(conn, session_id)
        if builder_identity and verifier_identity:
            if builder_identity == verifier_identity:
                gaps.append(GAP_VERIFY_SAME_ACTOR)
        elif builder["assigned_session"] == session_id:
            gaps.append(GAP_VERIFY_SAME_ACTOR)

    cases = _num(payload.get("cases_ran"))
    need_cases = any(c.get("execution_kind") == EXEC_TEST for c in checks.values())
    if need_cases and (cases is None or cases < 1):
        gaps.append(GAP_CASES_ZERO)
    return gaps, {"results": prepared,
                  "cases_ran": int(cases) if cases is not None else 0}


# ------------------------------------------- 10.1 承重事實與確定性階梯

#: **10.1a：風險標記名**（**引擎判定**；交件者自報的一律忽略、不退件）。
#:
#: 命中任一類＝**高風險工單** → 結案前必須寫承重事實、給證明等級與依據。
#:
#: 為什麼不讓交件者自報：自報風險等於**讓被檢查的人決定要不要被檢查**。
RISK_CROSS_MODULE = "cross_module"
RISK_STATE_MACHINE = "state_machine"
RISK_DATA_STRUCTURE = "data_structure"
RISK_EXTERNAL_INTERFACE = "external_interface"

#: 判定用到的檔名（**任何路徑下同名都算**）。
RISK_WORKFLOW_FILE = "workflow.py"
RISK_STORE_FILE = "store.py"
RISK_MCP_FILE = "mcp_server.py"
RISK_CLI_FILE = "fbf.py"

#: **證明依據的種類**（10.1a 寫死）：每筆依據是 `{kind, ref}`。
PROOF_EVIDENCE_KINDS: Tuple[str, ...] = ("file_line", "artifact", "test_run", "human")

#: 各等級**至少要有一筆**的依據種類（10.1b 寫死）。
#:
#: 二級：檔案行號或產物路徑；三級：測試指令與結果；四級：指向實跑產物的產物路徑。
PROOF_REQUIRED_KINDS: Dict[int, Tuple[str, ...]] = {
    2: ("file_line", "artifact"),
    3: ("test_run",),
    4: ("artifact",),
}

#: **狀態常數名**——由 `WORK_STATES` 的鍵推導（鍵就是狀態名，常數名是它的大寫）。
_STATE_CONSTANT_NAMES = frozenset(key.upper() for key in WORK_STATES.keys())

#: **守衛／狀態機函式名**（改了這些就是改狀態機）。
_GUARD_FUNCTION_NAMES = frozenset((
    "check_stage", "apply_stage", "next_state_for", "compute_verdict",
    "WORK_STATES", "WORK_TRANSITIONS",
))


def _risk_top_dir(path: Any) -> str:
    """一個路徑的**頂層目錄**；根目錄的檔案記為 `.`。"""
    cleaned = str(path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return ""
    if "/" not in cleaned:
        return "."
    return cleaned.split("/", 1)[0]


def _expected_output_paths(expected_outputs: Any) -> List[str]:
    """預期產出裡的**檔案路徑**。

    **只認 `path`**——引擎自己的契約就是「指定必交檔案時用 `{"path": 相對路徑"}`」
    （見 `prompts.render_decompose_prompt`）；其餘形狀只是描述，不是路徑。
    """
    if isinstance(expected_outputs, str):
        try:
            expected_outputs = json.loads(expected_outputs or "[]")
        except ValueError:
            expected_outputs = []
    paths: List[str] = []
    for item in expected_outputs or []:
        if isinstance(item, str):
            if item.strip():
                paths.append(item)
        elif isinstance(item, dict):
            value = item.get("path")
            if isinstance(value, str) and value.strip():
                paths.append(value)
    return paths


def _changed_file_paths(changed_files: Any) -> List[str]:
    """交件裡的**實際改動檔案**（相對路徑）。"""
    if isinstance(changed_files, str):
        try:
            changed_files = json.loads(changed_files or "[]")
        except ValueError:
            changed_files = []
    return [str(item) for item in (changed_files or [])
            if isinstance(item, str) and item.strip()]


def _symbols_of(changed_symbols: Any, path: str) -> Optional[List[str]]:
    """這個檔案改了哪些符號；**找不到回 None**（＝符號清單沒填這一個檔）。"""
    if not isinstance(changed_symbols, dict):
        return None
    base = path.replace("\\", "/").rsplit("/", 1)[-1]
    for key, value in changed_symbols.items():
        key_text = str(key).replace("\\", "/")
        if key_text == path or key_text.rsplit("/", 1)[-1] == base:
            names = value if isinstance(value, list) else []
            return [str(name) for name in names]
    return None


def _is_state_symbol(name: str) -> bool:
    """這個符號是不是**狀態常數或守衛函式名**。"""
    if name in _STATE_CONSTANT_NAMES or name in _GUARD_FUNCTION_NAMES:
        return True
    return name.startswith("_guard_")


def _is_schema_symbol(name: str) -> bool:
    """**建表或遷移**相關的符號。"""
    lowered = name.lower()
    return "schema" in lowered or "migration" in lowered


def _is_tool_symbol(name: str) -> bool:
    """**MCP 工具函式名**（`_tool_*`）。"""
    return name.startswith("_tool_")


def _is_cli_symbol(name: str) -> bool:
    """**命令列入口的參數定義**（`build_parser` 與 `cmd_*`）。"""
    return name == "build_parser" or name.startswith("cmd_")


def compute_risk_flags(expected_outputs: Any, changed_files: Any,
                       changed_symbols: Any = None) -> List[str]:
    """**這張單的風險標記**（2026-12-31 完整規劃 10.1a）。

    **判定邏輯只准在這裡**——提示詞與交件契約都不准再寫一份判準。

    高風險四類（命中任一類即是高風險）：
    1. `cross_module`：**改動檔案跨 2 個以上頂層目錄**（預期產出一併算）。
    2. `state_machine`：改了 `workflow.py`，且符號清單含**狀態常數或守衛函式名**。
    3. `data_structure`：改了 `store.py`，且符號清單含**建表或遷移**相關符號。
    4. `external_interface`：改了 `mcp_server.py`（**工具函式名**）
       或 `fbf.py`（**參數定義**）。

    **符號清單沒填或填空時，保守判定為命中**——寧可多標，不准漏標。
    """
    outputs = _expected_output_paths(expected_outputs)
    changed = _changed_file_paths(changed_files)

    flags: List[str] = []

    # 1. 跨模組：頂層目錄（根目錄的檔案記 `.`，與任一目錄並存即算跨）。
    tops = set(_risk_top_dir(path) for path in outputs + changed)
    tops.discard("")
    if len(tops) > 1:
        flags.append(RISK_CROSS_MODULE)

    # 2~4：改了哪個檔 ＋ 改了什麼符號。
    for path in changed:
        base = path.replace("\\", "/").rsplit("/", 1)[-1]
        names = _symbols_of(changed_symbols, path)
        if base == RISK_WORKFLOW_FILE:
            if names is None or any(_is_state_symbol(name) for name in names):
                flags.append(RISK_STATE_MACHINE)
        elif base == RISK_STORE_FILE:
            if names is None or any(_is_schema_symbol(name) for name in names):
                flags.append(RISK_DATA_STRUCTURE)
        elif base == RISK_MCP_FILE:
            if names is None or any(_is_tool_symbol(name) for name in names):
                flags.append(RISK_EXTERNAL_INTERFACE)
        elif base == RISK_CLI_FILE:
            if names is None or any(_is_cli_symbol(name) for name in names):
                flags.append(RISK_EXTERNAL_INTERFACE)

    return sorted(set(flags))


def merge_risk_flags(*groups: Any) -> List[str]:
    """把幾次判定結果**取聯集**——後一次**不准洗掉**前一次的標記。"""
    out = set()
    for group in groups:
        for item in group or []:
            out.add(str(item))
    return sorted(out)


def stored_risk_flags(work: Dict[str, Any]) -> List[str]:
    """這張單**已經記在正本上**的風險標記。"""
    raw = work.get("risk_flags")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            raw = []
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def proof_level_problem(payload: Dict[str, Any]) -> Tuple[Optional[int], bool]:
    """**(證明等級, 是否不合法)**。

    **不合法**＝五級或超出 1 至 5（**代理不准填五級**——五級保留給人）。
    沒填回 `(None, False)`（那是「還沒交證明」，不是「填錯」）。
    """
    raw = payload.get("proof_level")
    if raw is None or raw == "":
        return None, False
    if isinstance(raw, bool):
        return None, True
    try:
        level = int(raw)
    except (TypeError, ValueError):
        return None, True
    if level < 1 or level > 4:
        return None, True
    return level, False


def proof_evidence_ok(level: int, evidence: Any) -> bool:
    """這一級的依據**齊不齊**（守衛只查形狀：種類對不對得上等級）。"""
    required = PROOF_REQUIRED_KINDS.get(level)
    if not required:
        return True
    items = evidence if isinstance(evidence, list) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        ref = str(item.get("ref") or "").strip()
        if kind in required and ref:
            return True
    return False


# ------------------------------------------------------------ 效能數字七問（10.2）

#: **結論四選一**（規格 §10.2a 寫死）：變快／變慢／無差異／無法判定。
MEASUREMENT_VERDICTS = ("faster", "slower", "no_difference", "inconclusive")

#: **第 5 問的次數門檻**（規格寫死 5，不准放寬；只准改 `judge_measurement` 一處）。
MEASUREMENT_MIN_RUNS = 5

#: **第 4 問的工作量門檻**（規格寫死 1：工作量只有 1 推不出一般結論）。
MEASUREMENT_MIN_WORKLOAD = 1

#: **瓶頸證據的形狀**（規格 §10.2c 寫死）：「指令：……；產物：路徑」。
#: **兩段都要在**——缺任一半視同沒附證據（走第 1 問改寫）。
MEASUREMENT_EVIDENCE_COMMAND = "指令："
MEASUREMENT_EVIDENCE_ARTIFACT = "產物："

#: **七問的原因代碼 → 一句話理由**（寫進改寫說明與日誌）。
MEASUREMENT_REASONS: Dict[str, str] = {
    GAP_MEASUREMENT_BOTTLENECK_MISSING:
        "不在瓶頸上的加速，加多少都不影響總時間。",
    GAP_MEASUREMENT_UNTUNED_COMPARISON:
        "拿沒調校的基準比調校過的候選，贏的是調校不是改動。",
    GAP_MEASUREMENT_ERRORS_UNCHECKED:
        "錯誤數沒查（或查了卻有錯）——快可能是因為錯誤提前返回。",
    GAP_MEASUREMENT_WORKLOAD_TOO_SMALL:
        "單一樣本推不出一般結論。",
    GAP_MEASUREMENT_WITHIN_NOISE:
        "差距沒有大過波動——量到了，結論就是無差異。",
    GAP_MEASUREMENT_SPREAD_MISSING:
        "沒算波動也沒給噪聲底線——差距算不算得出來不知道。",
    GAP_MEASUREMENT_OVER_PHYSICAL_LIMIT:
        "候選值比物理上限還好——超過物理上限的數字一定是量錯或算錯。",
}


def measurement_evidence_ok(value: Any) -> bool:
    """**瓶頸證據的形狀對不對**（守衛只查形狀：指令段與產物段都要在）。

    格式寫死為「指令：……；產物：路徑」——
    **缺任一半視同沒附證據**（走第 1 問改寫）。
    剖析內容真假由驗收者核對，這裡不猜。
    """
    text = _text(value)
    if not text:
        return False
    for marker in (MEASUREMENT_EVIDENCE_COMMAND, MEASUREMENT_EVIDENCE_ARTIFACT):
        pos = text.find(marker)
        if pos < 0:
            return False
        head = text[pos + len(marker):].split("；")[0].strip()
        if not head:
            return False
    return True


def measurement_records(payload: Any) -> List[Dict[str, Any]]:
    """交件裡的量測紀錄（**只取物件元素**；不是清單就當沒有）。"""
    data = payload if isinstance(payload, dict) else {}
    raw = data.get("measurements")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def measurement_with_direction(record: Dict[str, Any],
                               lower_is_better: Any) -> Dict[str, Any]:
    """把交件宣告的**方向**併進量測紀錄（**方向不落表**，只用於第 7 問）。"""
    data = dict(record or {})
    data["lower_is_better"] = lower_is_better
    return data


def _measurement_number(value: Any) -> Optional[float]:
    """把欄位讀成數字（讀不出來回 `None`＝沒填，不是 0）。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    return float(value)


def judge_measurement(record: Dict[str, Any]) -> Dict[str, Any]:
    """**效能數字七問**（規格 §10.2b，門檻寫死不准放寬）。

    **原則**：效能宣稱先過七問，過不了的數字不准以「變快」的形式留下來。
    量測方法錯了，數字再精確都是假的。

    **回傳**：
    - `claimed_verdict`：交件者宣稱的結論。
    - `verdict`：**引擎判定後**的結論（被降級時與宣稱不同）。
    - `over_limit`：候選值有沒有超過物理上限（1／0）。
    - `reasons`：**改寫**的原因（每筆 `{code, reason}`）——不是退件。
    - `rejections`：**形狀錯誤**（退件用的缺口代碼）。

    **分界寫死**：只有形狀錯誤（結論值不合法、工作量不合法、次數不足）才退件；
    其餘是**改寫**——交件照常落表、原宣稱保留、回覆附改寫說明。
    宣稱本來就是 `inconclusive` 的量測**七問缺答不改寫**（誠實說無法判定的不罰）。

    **`record` 帶 `lower_is_better`**（交件宣告的方向，布林）：
    只用於第 7 問（候選值有沒有超過物理上限），**不落表**。
    """
    data = record if isinstance(record, dict) else {}
    claimed = _text(data.get("claimed_verdict")).strip().lower()
    reasons: List[Dict[str, str]] = []
    rejections: List[str] = []

    def _reason(code: str, note: str = "") -> None:
        reasons.append({"code": code, "reason": note or MEASUREMENT_REASONS.get(code, "")})

    # **形狀錯誤**：結論值不合法 → 退件（後面七問沒得判，先收工）。
    if claimed not in MEASUREMENT_VERDICTS:
        rejections.append(GAP_MEASUREMENT_VERDICT_INVALID)
        return {"claimed_verdict": claimed, "verdict": "inconclusive",
                "over_limit": 0, "reasons": reasons, "rejections": rejections}

    verdict = claimed
    claims_difference = claimed in ("faster", "slower")

    # **形狀錯誤**：工作量必填且大於 0（填 0 或負數＝沒量 → 退件）。
    workload = _measurement_number(data.get("workload_count"))
    if workload is None or workload <= 0:
        rejections.append(GAP_MEASUREMENT_WORKLOAD_INVALID)
    workload_count = int(workload) if workload is not None else 0

    # **形狀錯誤**：次數不合法 → 退件；次數不足或沒交替**且宣稱有差異** → 退件。
    runs = data.get("runs")
    runs_value: Optional[int]
    if isinstance(runs, bool) or not isinstance(runs, (int, float)):
        runs_value = None
    else:
        runs_value = int(runs)
    alternating = 1 if data.get("alternating") in (1, True) else 0
    if runs_value is None:
        rejections.append(GAP_MEASUREMENT_RUNS_TOO_FEW)
    elif claims_difference and (runs_value < MEASUREMENT_MIN_RUNS or not alternating):
        rejections.append(GAP_MEASUREMENT_RUNS_TOO_FEW)

    # **形狀錯誤**：量測值與宣稱必填（缺了這筆量測沒有意義 → 退件）。
    baseline = _measurement_number(data.get("baseline_value"))
    candidate = _measurement_number(data.get("candidate_value"))
    if baseline is None or candidate is None or not _text(data.get("claim")).strip():
        rejections.append(GAP_MEASUREMENT_VERDICT_INVALID)

    # --- 七問（宣稱本來就是無法判定的量測：缺答不改寫、不記代碼）---

    # **第 1 問：量的是不是瓶頸**（`bottleneck` 與 `bottleneck_evidence` 都非空）。
    if claimed != "inconclusive":
        if (not _text(data.get("bottleneck")).strip()
                or not measurement_evidence_ok(data.get("bottleneck_evidence"))):
            _reason(GAP_MEASUREMENT_BOTTLENECK_MISSING)
            verdict = "inconclusive"

    # **第 2 問：基準與候選都調校過嗎**（宣稱有差異才管）。
    if claims_difference and not (data.get("baseline_tuned") in (1, True)
                                  and data.get("candidate_tuned") in (1, True)):
        _reason(GAP_MEASUREMENT_UNTUNED_COMPARISON)
        verdict = "inconclusive"

    # **第 3 問：錯誤數查了嗎**（空＝沒查；查過且為 0 才算過）。
    error_count = _measurement_number(data.get("error_count"))
    if claimed != "inconclusive" and error_count is None:
        _reason(GAP_MEASUREMENT_ERRORS_UNCHECKED)
        verdict = "inconclusive"
    elif error_count is not None and error_count > 0 and claimed == "faster":
        _reason(GAP_MEASUREMENT_ERRORS_UNCHECKED,
                "量測期間有錯誤卻宣稱變快——快可能是因為錯誤提前返回。")
        verdict = "inconclusive"

    # **第 4 問：工作量夠大嗎**（工作量只有 1 推不出一般結論）。
    if claims_difference and workload_count == MEASUREMENT_MIN_WORKLOAD:
        _reason(GAP_MEASUREMENT_WORKLOAD_TOO_SMALL)
        verdict = "inconclusive"

    # **第 6 問：差距大過波動嗎**（差距＝兩個量測值差的絕對值）。
    over_limit = 0
    if baseline is not None and candidate is not None:
        gap = abs(baseline - candidate)
        thresholds = [value for value in
                      (_measurement_number(data.get("spread")),
                       _measurement_number(data.get("noise_floor")))
                      if value is not None]
        if not thresholds:
            if claims_difference:
                _reason(GAP_MEASUREMENT_SPREAD_MISSING)
                verdict = "inconclusive"
        elif gap < max(thresholds) and claims_difference:
            _reason(GAP_MEASUREMENT_WITHIN_NOISE)
            # **不是無法判定，是量到了、結論就是無差異**。
            if verdict in ("faster", "slower"):
                verdict = "no_difference"

        # **第 7 問：宣稱超過物理上限嗎**（方向由交件的 `lower_is_better` 宣告）。
        limit = _measurement_number(data.get("physical_limit"))
        lower_is_better = data.get("lower_is_better")
        if limit is not None and isinstance(lower_is_better, bool):
            exceeded = candidate < limit if lower_is_better else candidate > limit
            if exceeded:
                over_limit = 1
                _reason(GAP_MEASUREMENT_OVER_PHYSICAL_LIMIT)
                verdict = "inconclusive"

    return {"claimed_verdict": claimed, "verdict": verdict,
            "over_limit": over_limit, "reasons": reasons, "rejections": rejections}


#: 日誌代碼：結案時**明說未證明**（理由寫在 `detail`）。
JOURNAL_UNPROVEN = "work.unproven"

#: 日誌代碼：**人確認**解除未證明（記確認方式）。
JOURNAL_UNPROVEN_RESOLVED = "work.unproven_resolved"


def unproven_reason_of(conn: sqlite3.Connection, work_id: str) -> str:
    """這張單**明說未證明的理由**（結案時寫進日誌的那筆）。"""
    row = conn.execute(
        "SELECT detail FROM journal WHERE op = ? AND target_id = ?"
        " ORDER BY seq DESC LIMIT 1",
        (JOURNAL_UNPROVEN, work_id)).fetchone()
    if row is None or not row["detail"]:
        return ""
    try:
        detail = json.loads(row["detail"])
    except ValueError:
        return ""
    if not isinstance(detail, dict):
        return ""
    return str(detail.get("unproven_reason") or "")


def _guard_adjudicate(conn: sqlite3.Connection, work: Dict[str, Any],
                      payload: Dict[str, Any],
                      project_root: str = "") -> Tuple[List[str], Dict[str, Any]]:
    """結案中：close 要程式算出 pass；rework 不到上限；達上限必走重新檢討。"""
    gaps: List[str] = []
    action = _text(payload.get("action")).lower()
    max_rework = store.limit_of(conn, "max_rework", 2)
    # **強制升級**（10.3b）：通過形狀檢查的升級物件——引擎照這幾筆落表建列。
    enforcement_upgrades: List[Dict[str, Any]] = []

    # **承重事實與確定性階梯**（2026-12-31 完整規劃 10.1b）：
    # 等級與依據的判定**不依賴 action**——低風險工單不受前兩條守衛擋，
    # 但填了等級就要附依據（不准填好看的數字）。
    level, invalid_level = proof_level_problem(payload)
    risk_flags = merge_risk_flags(
        stored_risk_flags(work),
        compute_risk_flags(work.get("expected_outputs"),
                          payload.get("changed_files"),
                          payload.get("changed_symbols")))

    # **效能數字七問**（2026-12-31 完整規劃 10.2b／10.2c）：
    # **守衛只擋形狀錯誤**（結論值不合法、工作量不合法、次數不足）——
    # 其餘是引擎改寫（交件照常落表、回覆附改寫說明），**不准做成退件**。
    measurement_gaps: List[str] = []
    for record in measurement_records(payload):
        judged = judge_measurement(
            measurement_with_direction(record, payload.get("lower_is_better")))
        measurement_gaps.extend(judged["rejections"])
    gaps.extend(measurement_gaps)

    if action not in ("close", "rework", "review"):
        gaps.append(GAP_ACTION_INVALID if action else GAP_ACTION_MISSING)
        return gaps, {"action": action}

    # **復用工具登記**（8.8a ＋ 10.9.2）：`verified` 由引擎依驗收結果決定。
    tool_gaps: List[str] = []
    accepted_tools: List[Dict[str, Any]] = []
    if action == "close":
        tool_gaps, accepted_tools = reusable_tool_gaps(conn, work, payload)
        gaps.extend(tool_gaps)

    if action == "close":
        verdict = compute_verdict(conn, work["id"])
        if verdict != VERDICT_PASS:
            gaps.append("verdict.%s" % verdict)
        if not _text(payload.get("close_reason")):
            gaps.append(GAP_ACTION_MISSING)
        # **修錯誤的工單結案前必須先清除錯誤示例**（2026-12-31 完整規劃 7.5b）。
        #
        # 理由：代理會把庫裡現成的寫法當樣板抄襲——錯誤修法若留在庫裡，
        # 五週後可能被複製到上百處。**先寫規則、再刪示例**，順序不可換。
        if _text(work.get("work_kind")) == WORK_KIND_BUGFIX:
            cleaned = conn.execute(
                "SELECT COUNT(*) AS n FROM error_cleanups WHERE work_id = ?",
                (work["id"],)).fetchone()["n"]
            if not int(cleaned):
                gaps.append(GAP_CLEANUP_MISSING)

        # **第二次出現必須附強制升級**（2026-12-31 完整規劃 10.3b）。
        #
        # **只有修錯誤的工單管這條**：同型錯誤第二次出現就必須往上爬一級強制方式，
        # 不准再寫一條文件了事。守衛只查**形狀**（有沒有附、欄位齊不齊、
        # 強度夠不夠強），不判斷內容好壞。
        enforcement_upgrades = []
        if _text(work.get("work_kind")) == WORK_KIND_BUGFIX:
            up_gaps, _up_details, enforcement_upgrades = enforcement_upgrade_problem(
                conn, work, payload, _work_error_patterns(conn, _text(work.get("id"))))
            gaps.extend(up_gaps)
            # **棘輪**（10.3c）**不在這裡擋結案**——棘輪擋的是「新增的違規」，
            # 那是**規則自己的檢查處**的事（靜態檢查或守衛的掃描處，見
            # `check_ratchet`）。結案守衛擋它會造成死結：擋住 → 不結案 →
            # 違規一直沒清完 → 基準永遠降不下來。

        # **承重事實與確定性階梯**（2026-12-31 完整規劃 10.1b）。
        #
        # **高風險的兩條**（低風險不受這兩條擋）：
        # - 缺承重事實 → `work.load_bearing_fact_missing`。
        # - 證明等級低於三級又沒標未證明 → `work.proof_level_low`。
        #
        # **兩條對所有工單都管**（填了就要附依據，不准填好看的數字）：
        # - 證明等級與依據對不上 → `work.proof_evidence_missing`。
        # - 等級不合法（代理填五級）→ `work.proof_level_invalid`。
        high_risk = bool(risk_flags)
        if invalid_level:
            gaps.append(GAP_WORK_PROOF_LEVEL_INVALID)
        elif level is not None and level >= 2:
            if not proof_evidence_ok(level, payload.get("proof_evidence")):
                gaps.append(GAP_WORK_PROOF_EVIDENCE_MISSING)
        if high_risk:
            if not _text(payload.get("load_bearing_fact")):
                gaps.append(GAP_WORK_LOAD_BEARING_FACT_MISSING)
            if (level is None or level < 3) and not payload.get("unproven"):
                gaps.append(GAP_WORK_PROOF_LEVEL_LOW)

        # **10.9.3 舊路徑守衛**：宣告過的舊路徑沒清完 → 不准結案
        # （沒宣告括號的工單不受影響，結案照常）。
        remaining = legacy_paths_remaining(work)
        if remaining:
            gaps.append(GAP_LEGACY_REMAINS)

        # **10.9.4 證據新鮮度**：最新一輪驗收結果引用的證據超過 7 天 → 不准結案。
        # （待人測條款不適用——本來就不擋結案。）
        if stale_evidence_checks(conn, work):
            gaps.append(GAP_EVIDENCE_STALE)

        # **10.9.6：驗收結論綁修補指紋**——驗收後產出被改（或被刪）→
        # 結論已經失效 → 不准直接結案（要退回重工或重新驗收一輪）。
        #
        # **舊結果指紋為空 → 不擋**（不追溯）；**產出清單為空 → 不適用**。
        if project_root:
            recorded = latest_result_fingerprint(conn, work["id"])
            current = patch_fingerprint(conn, project_root, work)
            if recorded and current and recorded != current:
                gaps.append(GAP_VERIFY_PATCH_CHANGED)

    elif action == "rework":
        if int(work.get("rework_count") or 0) >= max_rework:
            gaps.append(GAP_REWORK_LIMIT)
        if not _text(payload.get("rework_reason")):
            gaps.append(GAP_ACTION_MISSING)
        rework_type = _normalize_rework_type(payload.get("rework_type"))
        if not rework_type:
            gaps.append(GAP_REWORK_TYPE_INVALID)

    else:  # review —— 重工達上限後的重新檢討
        diagnosis = _text(payload.get("diagnosis")).lower()
        remedy = _text(payload.get("remedy")).lower()
        if diagnosis not in DIAGNOSES:
            gaps.append(GAP_REVIEW_DIAGNOSIS_INVALID)
        if remedy not in (REMEDY_HALT, REMEDY_REVISE):
            gaps.append(GAP_REVIEW_REMEDY_INVALID)
        max_revision = store.limit_of(conn, "max_revision", 2)
        if remedy == REMEDY_REVISE:
            if int(work.get("revision_count") or 0) >= max_revision:
                gaps.append(GAP_REVISION_LIMIT)
            if diagnosis in ("work", "resource"):
                gaps.append(GAP_REVIEW_REVISE_NOT_ALLOWED)
    # **payload 的字段要隨 data 帶回去**——`apply_stage`／`next_state_for` 寫正本
    # 用的就是這份。少了它們，PLANNER 填的退回原因**從來沒被存下來**
    # （下一棒 THINKER 收不到「為什麼被退回」、規格第 5 節的「退回要寫原因」落空）。
    return gaps, {
        "action": action,
        "close_reason": _text(payload.get("close_reason")),
        "rework_reason": _text(payload.get("rework_reason")),
        "rework_type": _normalize_rework_type(payload.get("rework_type")),
        "diagnosis": _text(payload.get("diagnosis")),
        "remedy": _text(payload.get("remedy")),
        "instructions": normalize_instructions(payload.get("instructions")),
        # **承重事實與確定性階梯**（10.1b）：交件裡的這幾欄原樣帶回去，
        # 讓 `engine` 落表（`works` 的五個新欄位）。
        "load_bearing_fact": _text(payload.get("load_bearing_fact")),
        "proof_level": level,
        "proof_evidence": (payload.get("proof_evidence")
                           if isinstance(payload.get("proof_evidence"), list) else []),
        "unproven": 1 if payload.get("unproven") else 0,
        "unproven_reason": _text(payload.get("unproven_reason")),
        "changed_files": _changed_file_paths(payload.get("changed_files")),
        "changed_symbols": (payload.get("changed_symbols")
                            if isinstance(payload.get("changed_symbols"), dict) else {}),
        # **強制升級**（10.3b）：通過形狀檢查的升級物件——引擎照這幾筆落表建列。
        "enforcement_upgrades": enforcement_upgrades,
        # **復用工具登記**（8.8a ＋ 10.9.2）——引擎照這份落表（`verified` 已由引擎定好）。
        "reusable_tools": accepted_tools,
    }


# ------------------------------------------------------------ 工作指示（WI）

#: 一條 WI 的必填欄位。
WI_REQUIRED_FIELDS = ("problem", "solution")

#: **經驗提醒的兩類**（8.5b）：格式類／判斷類——投遞範圍不一樣。
#:
#: - `contract` **格式類**（欄位、格式、證據形狀）→ **全部角色都投遞**
#:   （含思考者：少一個欄位就做錯形狀，設計解法時也該知道）。
#: - `judgment` **判斷類**（品味、取捨、脈絡判斷）→ **維持現行投遞範圍**
#:   （WORKER 棒與 PLANNER 的驗收方式設計棒；THINKER 棒刻意不帶——
#:   設計要獨立，選擇才需要參考）。
WI_KIND_CONTRACT = "contract"
WI_KIND_JUDGMENT = "judgment"
WI_KINDS = (WI_KIND_CONTRACT, WI_KIND_JUDGMENT)

#: **經驗提醒的投遞狀態**（8.5b）：退場的經驗不再投遞。
WI_STATUS_ACTIVE = "active"
WI_STATUS_RETIRED = "retired"

#: WI 最多帶幾條到派工提示詞——**多了提示詞就肥了**。
#:
#: 提示詞有 1,500 字的硬上限（`tests/test_prompt_thin.py` 守著）。
#: 帶 3 條是取捨：夠用（同一類工作通常就那幾個坑）又塞得下。
WI_MAX_IN_PROMPT = 3

#: 一條 WI 的 problem／solution 各自最多帶幾個字進提示詞。
#:
#: **為什麼要蒸餾**：WI 是 PLANNER 自由文字，沒人保證它短。
#: 3 條各 500 字的 WI 就把提示詞炸到 3,000 字——**上限形同虛設**。
#: 經驗的價值在「一句話講清楚坑與解法」，長敘述留在正本（`fbflow_read`）。
WI_MAX_ITEM_CHARS = 120

#: 蒸餾時要拿掉的**開頭贅語**——WI 常見的敘述性開頭。
#:
#: 「我在做 988 頁 PDF 的時候發現記憶體爆掉」→
#: 「988 頁 PDF 的時候發現記憶體爆掉」→ 蒸餾後取第一句。
WI_LEAD_NOISE = (
    "我在這個專案裡", "我在這個專案", "我在", "我們", "這個專案", "本專案",
    "這次", "上次", "之前", "當時", "基本上", "其實", "然後", "所以",
    "因為", "結果", "發現", "注意到", "順帶一提", "總之",
)


def distill_instruction_text(text: Any, limit: int = WI_MAX_ITEM_CHARS) -> str:
    """把 WI 的一段文字**蒸餾成一句話摘要**。

    **為什麼是蒸餾而不是截斷**（2026-11-26 使用者裁決
    「WI 應該先蒸餾成摘要」）：
    直接截斷會把句子砍在半截（「988 頁的 PDF 裁切時發現記憶體爆掉，
    改成…」→ 讀的人看不到解法）；**蒸餾保留的是「第一個完整的意思」**，
    剩下的敘述留在正本（`fbflow_read` 查得到）。

    三步：
    1. **收空白**——換行與連續空白折成一個空格。
    2. **去開頭贅語**——「我在…」「基本上」「所以」這類開場白不帶資訊。
    3. **取第一個完整句**——到句號為止；還太長就退到第一個逗號/頓號，
       並加「…」表示後面還有（完整版在正本）。
    """
    value = _text(text)
    if not value:
        return ""
    # 1. 收空白
    value = re.sub(r"\s+", " ", value).strip()
    # 2. 去開頭贅語（可能連續疊幾層：「我在這個專案裡基本上…」）
    changed = True
    while changed:
        changed = False
        for noise in WI_LEAD_NOISE:
            if value.startswith(noise):
                value = value[len(noise):].lstrip(" 　，,、")
                changed = True
    # 3. 取第一個完整句
    if len(value) > limit:
        cut = value[:limit]
        sentence = re.search(r"[。！？!?]", cut)
        if sentence and sentence.end() >= limit // 2:
            value = cut[:sentence.end()]
        else:
            clause = max(cut.rfind("，"), cut.rfind("、"), cut.rfind(";"))
            if clause >= limit // 2:
                value = cut[:clause]
            else:
                value = cut[:max(0, limit - 1)].rstrip()
        value = value.rstrip() + "…"
    return value


def normalize_instructions(raw: Any) -> List[Dict[str, str]]:
    """把 PLANNER 交的 WI 整理成**乾淨的結構**。

    **只留有 problem 與 solution 的**：空的（只有標籤、只有敘述）寫進表
    等於污染——後面每一張分身工單都會帶著這條垃圾。

    **一次 WI 可以有多個標籤**（`tags` 是陣列）——配對時任一個標籤
    對上就算相關。

    **在這裡就蒸餾成摘要**（2026-11-26 使用者裁決
    「WI 應該在每次寫入後，先把已經寫入 SQLite 的，蒸餾成摘要」）：
    正本存的、派工時帶的，都是同一份摘要——
    **只有一個真相**，不會出現「表裡是長文、提示詞裡是短文」兩套說法。
    """
    out: List[Dict[str, str]] = []
    for item in _as_list(raw):
        data = _as_dict(item)
        problem = distill_instruction_text(data.get("problem"))
        solution = distill_instruction_text(data.get("solution"))
        if not problem or not solution:
            continue
        tags: List[str] = []
        for tag in _as_list(data.get("tags")):
            text = _text(tag)
            if text and text not in tags:
                tags.append(text)
        out.append({"problem": problem, "solution": solution, "tags": tags,
                    "kind": normalize_instruction_kind(data.get("kind"))})
    return out


def normalize_instruction_kind(raw: Any) -> str:
    """**經驗提醒的類別**（8.5b）：格式類／判斷類。

    **形狀問題（欄位、格式、證據形狀）歸格式類，其餘歸判斷類**——
    這是提示詞要交代給 PLANNER 的判準（見 `stage_contract` 的說明文字）。

    **沒填或填了不認得的 → 判斷類**（保守：判斷類的投遞範圍最小，
    放錯類不會把經驗送到不該看的人手上）。舊資料沒有這一欄時也是判斷類。
    """
    text = _text(raw).strip().lower()
    return text if text in WI_KINDS else WI_KIND_JUDGMENT


def store_instructions(conn: sqlite3.Connection, work_id: str,
                       instructions: List[Dict[str, str]]) -> int:
    """把 WI 寫進正本（`work_instructions` 表）。

    **結案時才寫**（2026-11-26 使用者裁決）：PLANNER 判斷這張單有沒有
    值得留給後面的經驗——沒有就完全不寫，**不製造噪音**。

    **寫進去的是蒸餾後的摘要**（2026-11-26 使用者裁決）：
    `normalize_instructions` 已經蒸餾過，這裡再蒸餾一次是
    **保險**——萬一有別的呼叫路徑繞過它（測試直接呼叫本函數），
    表裡也不會出現長敘述。
    """
    count = 0
    for item in instructions or []:
        problem = distill_instruction_text(item.get("problem"))
        solution = distill_instruction_text(item.get("solution"))
        if not problem or not solution:
            continue
        conn.execute(
            "INSERT INTO work_instructions(work_id, tags, problem, solution,"
            " created_at, kind) VALUES (?,?,?,?,?,?)",
            (work_id, json.dumps(item.get("tags") or [], ensure_ascii=False),
             problem, solution, store.now(),
             normalize_instruction_kind(item.get("kind"))))
        count += 1
    return count


def instructions_for(conn: sqlite3.Connection, work: Dict[str, Any],
                     limit: int = WI_MAX_IN_PROMPT,
                     role: str = "", state: str = "") -> List[Dict[str, Any]]:
    """找出**這張工單開工前應該看的** WI。

    **配對方式＝標籤**（2026-11-26 裁決：同專案、按標籤對應）。

    工單的標籤從哪來？`works` 表沒有標籤欄位——用**搭配的專案 SKILL**
    當主標籤（同一個專案 SKILL 的工單＝同一類工作），再用
    **需求 id** 當次級標籤（同一條需求底下的工單＝同一批工作）。

    **排除自己這張單寫的**——正在結案的單不該把自己的經驗當成「先前的經驗」。

    **分流與退場（8.5b）**：查詢只撈 `status='active'` 的（退場的經驗不再投遞），
    再依**角色與 `kind`** 過濾——
    **格式類全部角色都投遞（含思考者）；判斷類維持現行投遞範圍**。
    **判斷邏輯只寫在這裡一處**（`_wi_delivery_scope`），不要兩處各維護一份。
    """
    skill = _text(work.get("skill"))
    requirement_id = _text(work.get("requirement_id"))
    wanted = {t for t in (skill, requirement_id) if t}

    rows = conn.execute(
        "SELECT id, work_id, tags, problem, solution, kind, status"
        " FROM work_instructions WHERE status = 'active' ORDER BY id DESC").fetchall()
    matched: List[Dict[str, Any]] = []
    for row in rows:
        if row["work_id"] == work["id"]:
            continue
        kind = normalize_instruction_kind(row["kind"])
        if not _wi_delivery_scope(kind, role, state):
            continue
        tags = json.loads(row["tags"] or "[]")
        if not wanted.intersection(set(tags)):
            continue
        matched.append({"id": row["id"], "work_id": row["work_id"],
                        "tags": tags, "problem": row["problem"],
                        "solution": row["solution"], "kind": kind})
        if len(matched) >= limit:
            break
    return matched


def _wi_delivery_scope(kind: str, role: str, state: str) -> bool:
    """**這條經驗要不要投遞給這個角色**（8.5b 的分流寫死）。

    - **格式類**（`contract`）→ **全部角色都投遞**（含思考者）：
      格式是硬規則，少一個欄位就做錯形狀 → 設計解法時也該知道。
    - **判斷類**（`judgment`）→ **維持現行投遞範圍**：
      WORKER 棒與 PLANNER 的驗收方式設計棒；
      **THINKER 棒刻意不帶**（設計要獨立，選擇才需要參考）。
    """
    if kind == WI_KIND_CONTRACT:
        return True
    if role == "WORKER":
        return True
    return state in (ACCEPTANCE_DESIGN, REWORK_ACCEPTANCE_DESIGN)



def _guard_rework_design(conn: sqlite3.Connection, work: Dict[str, Any],
                         payload: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """重工解法設計中：**兩案** ＋ 重工方案。

    spec 第 7 步：「THINKER 根據 PLANNER 填寫要重工的部分，根據搭配的專案 SKILL，
    分出兩個 SUB AGENT 各提供一個解法」——所以這一棒跟第一次設計一樣，
    要兩個**不同來源**的案子，不是一段文字。

    沿用 `_guard_design` 的機械檢查（案數、context 不重複、不得實質相同），
    只是**不要求 design_note**（那一欄是第一次設計的說明）。
    """
    gaps, data = _guard_design(conn, work, payload)
    gaps = [g for g in gaps if g != GAP_DESIGN_NOTE_MISSING]
    if not _text(payload.get("rework_plan")):
        gaps.append(GAP_REWORK_PLAN_MISSING)
    return gaps, {"solutions": data.get("solutions", []),
                  "rework_plan": _text(payload.get("rework_plan"))}


#: 每個狀態的守衛函式
_GUARDS = {
    DESIGN: _guard_design,
    ACCEPTANCE_DESIGN: _guard_acceptance,
    BUILD: _guard_build,
    VERIFY: _guard_verify,
    ADJUDICATE: _guard_adjudicate,
    REWORK_DESIGN: _guard_rework_design,
    REWORK_ACCEPTANCE_DESIGN: _guard_acceptance,
    REWORK_BUILD: _guard_build,
}


# ------------------------------------------- 10.5d 引用守衛

#: **能失敗示範的四欄**（10.5b 寫死；缺任何一欄＝沒有示範）。
VERIFICATION_DEMO_FIELDS = ("variant", "counterexample", "command", "observed_exit")


def _relative_paths(payload: Dict[str, Any]) -> List[str]:
    """**這次交件動到哪些檔案**（相對路徑、正斜線）。

    來源有兩個：施工棒的 `outputs`（產物路徑），
    其他棒交件裡宣告的 `changed_files`（本單實際改動的檔案）。
    """
    paths: List[str] = []
    for item in _as_list(payload.get("outputs")):
        data = _as_dict(item)
        path = _text(data.get("path"))
        if path:
            paths.append(path)
    paths.extend(_changed_file_paths(payload.get("changed_files")))
    normalized = []
    for path in paths:
        text = path.replace("\\", "/").strip()
        while text.startswith("./"):
            text = text[2:]
        if text:
            normalized.append(text)
    return normalized


def verification_demo_complete(demo: Any) -> bool:
    """**能失敗示範齊不齊**（四欄齊全，且示範的結束碼非零）。

    **缺任何一欄或結束碼為零，視同沒有示範**（10.5b）。
    """
    if not demo:
        return False
    if isinstance(demo, str):
        try:
            demo = json.loads(demo)
        except ValueError:
            return False
    if not isinstance(demo, dict):
        return False
    if any(field not in demo for field in VERIFICATION_DEMO_FIELDS):
        return False
    try:
        observed = int(demo.get("observed_exit"))
    except (TypeError, ValueError):
        return False
    if observed == 0:
        return False
    if not str(demo.get("counterexample") or "").strip():
        return False
    if not str(demo.get("variant") or "").strip():
        return False
    if "--can-fail-demo" not in str(demo.get("command") or ""):
        return False
    return True


def verification_scope_problem(covered_files: Any) -> str:
    """**涵蓋範圍有沒有超出白名單**（沒問題回空字串；有問題回一句話說明）。

    **範圍寫死：只涵蓋工單狀態機一處**（10.5b 的白名單）。
    """
    if isinstance(covered_files, str):
        try:
            covered_files = json.loads(covered_files or "[]")
        except ValueError:
            return "涵蓋範圍不是合法的 JSON 陣列。"
    if not isinstance(covered_files, list):
        return "涵蓋範圍必須是陣列（每筆是 {\"path\":…, \"functions\":[…]}）。"
    for item in covered_files:
        if not isinstance(item, dict):
            return "涵蓋範圍的每一筆都必須是物件（{\"path\":…, \"functions\":[…]}）。"
        path = str(item.get("path") or "")
        functions = item.get("functions") or []
        if path not in VERIFICATION_WHITELIST:
            return ("涵蓋範圍超出白名單：檔案「%s」不在本輪範圍內"
                    "（只准工單狀態機一處）。" % path)
        allowed = VERIFICATION_WHITELIST[path]
        if not isinstance(functions, list):
            return "涵蓋範圍的 functions 必須是陣列。"
        for name in functions:
            if str(name) not in allowed:
                return ("涵蓋範圍超出白名單：%s 的函式「%s」不在本輪範圍內"
                        "（這一檔准的是：%s）。"
                        % (path, name, "、".join(allowed)))
    return ""


def _demo_is_complete(row: sqlite3.Row) -> bool:
    """**這一列的能失敗示範齊不齊**。"""
    return verification_demo_complete(row["can_fail_demo"])


def _verification_guard(conn: sqlite3.Connection, work: Dict[str, Any], stage: str,
                        payload: Dict[str, Any], project_root: str) -> List[str]:
    """**引用守衛**（10.5d）：改了受檢驗的程式碼 → 交件必須引用檢查結果。

    **只在這個專案有登記檢查時才管**——沒登記就沒有東西可引用，
    不該把不相干的專案擋下來（錨點是給「引擎自己在改的那個專案」用的）。

    **判定期（寫死）**：引用時**先判能失敗示範、再判過期**——
    兩條都中時只回能失敗示範那條，避免退件訊息互相矛盾。
    """
    rows = conn.execute(
        "SELECT * FROM verification_checks ORDER BY id").fetchall()
    if not rows:
        return []

    touched = [path for path in _relative_paths(payload)
               if path in VERIFICATION_COVERED_FILES]
    refs = payload.get("verification_refs")
    ref_ids: List[int] = []
    if isinstance(refs, list):
        for item in refs:
            if isinstance(item, bool):
                continue
            try:
                ref_ids.append(int(item))
            except (TypeError, ValueError):
                continue

    if not touched and not ref_ids:
        return []

    if not ref_ids:
        # **改了涵蓋檔案卻沒引用任何檢查**。
        return [GAP_VERIFICATION_REF_MISSING]

    # **過期偵測先跑**（10.5c）：引用當下重算雜湊，程式改了就是過期。
    if project_root:
        from fbf_engine import engine as _engine
        _engine.refresh_verification_staleness(conn, project_root)

    gaps: List[str] = []
    for ref_id in ref_ids:
        row = conn.execute("SELECT * FROM verification_checks WHERE id = ?",
                           (ref_id,)).fetchone()
        if row is None:
            gaps.append(GAP_VERIFICATION_STALE_CITED)
            continue
        # **先判能失敗示範**（寫死的判定期：兩條都中時只回這條）。
        if not _demo_is_complete(row):
            gaps.append(GAP_VERIFICATION_CAN_FAIL_MISSING)
            continue
        if row["status"] != "active" or (row["last_result"] or "") != "pass":
            gaps.append(GAP_VERIFICATION_STALE_CITED)
            continue
        # **引用當下重算雜湊**：與存著的不同就是過期。
        if project_root:
            from fbf_engine import engine as _engine
            current = _engine.verification_covered_hashes(
                project_root, json.loads(row["covered_files"] or "[]"))
            stored = json.loads(row["covered_hashes"] or "{}")
            if any(stored.get(key) != value for key, value in current.items()):
                gaps.append(GAP_VERIFICATION_STALE_CITED)
                continue
    return gaps


def explain_verification(conn: sqlite3.Connection, payload: Dict[str, Any],
                          project_root: str = "") -> List[Dict[str, str]]:
    """**引用守衛的逐條說明**（退件時唸給角色聽）。

    **只回引擎既有的 detail 形狀**（code／field／problem／standard／example）——
    退件 LOG 照那個形狀寫；回別的形狀會讓寫檔的地方壞掉。

    只在真的有驗證缺口時才說——沒缺口不要印空段落。
    """
    gaps = _verification_guard(conn, {"id": ""}, "", payload, project_root)
    if not gaps:
        return []
    refs = payload.get("verification_refs")
    ref_ids: List[int] = []
    if isinstance(refs, list):
        ref_ids.extend(int(item) for item in refs
                       if isinstance(item, int) and not isinstance(item, bool))
    details: List[Dict[str, str]] = []
    for ref_id in ref_ids:
        row = conn.execute("SELECT * FROM verification_checks WHERE id = ?",
                           (ref_id,)).fetchone()
        if row is None:
            details.append(_explain_detail(
                GAP_VERIFICATION_STALE_CITED, "verification_refs",
                "檢查 #%d 這筆編號不存在。" % ref_id,
                "只能引用 `verification_checks` 裡真的有的編號。",
                "先跑 `fbflow_verification_run` 看有哪些檢查可用。"))
        elif not _demo_is_complete(row):
            details.append(_explain_detail(
                GAP_VERIFICATION_CAN_FAIL_MISSING, "verification_refs",
                "檢查 #%d 還沒證明抓得到壞掉的程式（缺能失敗示範四欄）。" % ref_id,
                "能失敗示範四欄：variant／counterexample／command／observed_exit，"
                "而且 observed_exit 必須非零。",
                "先跑 `fbflow_verification_run` 產生示範紀錄，再引用它。"))
        else:
            details.append(_explain_detail(
                GAP_VERIFICATION_STALE_CITED, "verification_refs",
                "檢查 #%d 不可用：狀態=%s、上次結果=%s%s。"
                % (ref_id, row["status"], row["last_result"] or "(沒跑過)",
                   "（涵蓋的函式原始碼改過 → 已過期）"
                   if row["status"] != "active" else ""),
                "只能引用 `active` 且上次重跑通過的檢查。",
                "先跑 `fbflow_verification_run` 重跑通過，再引用它。"))
    if GAP_VERIFICATION_REF_MISSING in gaps:
        details.append(_explain_detail(
            GAP_VERIFICATION_REF_MISSING, "verification_refs",
            "這次交件改動了受檢驗的檔案（%s），但沒有引用任何檢查。"
            % "、".join(VERIFICATION_COVERED_FILES),
            "改了受檢驗的檔案 → `verification_refs` 至少要有一筆。",
            "跑 `fbflow_verification_run` 重跑通過，把檢查編號填進 `verification_refs`。"))
    return details


# ------------------------------------------- 10.9.1 前提攻擊（守衛與記錄）

#: `works.premise_check` 的**形狀寫死**（九鍵）。
PREMISE_CHECK_KEYS = ("status", "gate_stage", "gap_code", "failure_count",
                      "triggered_at", "premise", "evidence", "verdict", "checked_at")


def premise_record(work: Dict[str, Any]) -> Dict[str, Any]:
    """`works.premise_check` 解析後的物件（沒有就回空 dict）。"""
    raw = work.get("premise_check") if isinstance(work, dict) else None
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def premise_pending(work: Dict[str, Any]) -> bool:
    """這張單**有待檢驗的前提**嗎？"""
    return premise_record(work).get("status") == PREMISE_STATUS_PENDING


def premise_check_problem(work: Dict[str, Any],
                           payload: Dict[str, Any]) -> str:
    """待檢驗前提這一棒交件的缺口代碼（沒問題就回空字串）。

    判準寫死（10.9.1）：缺 `premise_check`、`premise` 或 `evidence` 為空、
    `verdict` 不合法、或 `evidence` 沒有具體錨點
    （用 `has_concrete_anchor` 判斷）→ 退件 `work.premise_unchecked`。
    """
    if not premise_pending(work):
        return ""
    data = _as_dict(payload.get("premise_check"))
    if not data:
        return GAP_PREMISE_UNCHECKED
    if not _text(data.get("premise")).strip():
        return GAP_PREMISE_UNCHECKED
    evidence = _text(data.get("evidence")).strip()
    if not evidence:
        return GAP_PREMISE_UNCHECKED
    if data.get("verdict") not in (PREMISE_VERDICT_WRONG,
                                   PREMISE_VERDICT_EXECUTION_WRONG):
        return GAP_PREMISE_UNCHECKED
    if not has_concrete_anchor(evidence):
        return GAP_PREMISE_UNCHECKED
    return ""


def premise_check_result(work: Dict[str, Any],
                          payload: Dict[str, Any]) -> Dict[str, Any]:
    """交件通過後要寫回 `works.premise_check` 的內容（九鍵，形狀寫死）。"""
    record = premise_record(work)
    data = _as_dict(payload.get("premise_check"))
    return {
        "status": PREMISE_STATUS_DONE,
        "gate_stage": record.get("gate_stage") or "",
        "gap_code": record.get("gap_code") or "",
        "failure_count": int(record.get("failure_count") or 0),
        "triggered_at": record.get("triggered_at") or "",
        "premise": _text(data.get("premise")),
        "evidence": _text(data.get("evidence")),
        "verdict": _text(data.get("verdict")),
        "checked_at": store.now(),
    }


# ------------------------------------------- 10.9.2 先手工做第一個再造工具

def tool_verified_flag(conn: sqlite3.Connection, work: Dict[str, Any]) -> int:
    """**引擎依來源工單的驗收結果**決定這工具能不能標「已驗證」（8.8a）。

    判準寫死：**逐條必驗條款都要有 PASS 的結果**才算驗收全過。
    待人測條款沒有自動結果 → 不算全過（那是「等著人測」，不是「驗過了」）。
    """
    work_id = _text(work.get("id"))
    if not work_id:
        return 0
    checks = current_checks(conn, work_id)
    results = results_for(conn, work_id)
    seen = False
    for check in checks.values():
        if int(check.get("required") or 0) != 1:
            continue
        row = results.get(check["id"])
        if row is None or _text(row.get("status")) != PASS:
            return 0
        seen = True
    return 1 if seen else 0


def reusable_tool_gaps(conn: sqlite3.Connection, work: Dict[str, Any],
                      payload: Dict[str, Any]) -> Tuple[List[str], List[Dict[str, Any]]]:
    """結案交件的**復用工具登記**守衛（8.8a ＋ 10.9.2）。

    回傳 (缺口代碼, 通過的登記項)。
    `verified` **永遠由引擎依驗收結果決定**，交件者自填的不算數。
    """
    gaps: List[str] = []
    entries = _as_list(payload.get("reusable_tools"))
    if not entries:
        return gaps, []
    verified = tool_verified_flag(conn, work)
    accepted: List[Dict[str, Any]] = []
    for item in entries:
        data = _as_dict(item)
        name = _text(data.get("name")).strip()
        interface = _text(data.get("interface")).strip()
        location = _text(data.get("location")).strip()
        if not name or not interface or not location:
            gaps.append(GAP_TOOL_FIELD_MISSING)
            continue
        if len(interface) > TOOL_INTERFACE_MAX_CHARS:
            gaps.append(GAP_TOOL_INTERFACE_TOO_LONG)
            continue
        exists = conn.execute(
            "SELECT id FROM reusable_tools WHERE name = ?", (name,)).fetchone()
        if exists is not None:
            gaps.append(GAP_TOOL_DUPLICATE_NAME)
            continue
        # **交件者自稱已驗證，但驗收沒全過** → 退件（8.8a 的 `tool.unverified_claim`）。
        #
        # **「想標已驗證」＝交件者在這一筆上標了 `verified`**（10.9.2 的交件欄位
        # 寫法：「想標已驗證就必填」）。交件者**沒有**標 → 引擎依驗收結果自行
        # 決定 `verified`（8.8a），不要求附實例與重跑結果。
        claimed = bool(data.get("verified"))
        if claimed and not verified:
            gaps.append(GAP_TOOL_UNVERIFIED_CLAIM)
            continue
        # **想標已驗證 → 必須有第一個手工實例與重跑結果**（10.9.2）。
        if claimed and tool_proof_problem(data, verified):
            gaps.append(GAP_TOOL_PROOF_MISSING)
            continue
        accepted.append({
            "name": name,
            "interface": interface,
            "location": location,
            "verified": verified,
            "proof_unit": _text(data.get("proof_unit")).strip(),
            "proof_rerun_result": data.get("proof_rerun_result"),
        })
    return gaps, accepted


def tool_proof_problem(entry: Dict[str, Any], verified: int) -> str:
    """工具登記的缺口代碼（沒問題就回空字串）。

    **引擎即將把 `verified` 標成 1 時**才要求證明（10.9.2）：
    `proof_unit` 非空且**不指向工具自己的測試檔**，
    `proof_rerun_result` 能解析成四鍵形狀且 `exit_code == 0`。
    標未驗證（`verified` 為 0）→ 不要求這兩個欄位。
    """
    if not verified:
        return ""
    unit = _text(entry.get("proof_unit")).strip()
    if not unit:
        return GAP_TOOL_PROOF_MISSING
    if "tests/" in unit.replace("\\", "/") or os.path.basename(unit).startswith("test_"):
        return GAP_TOOL_PROOF_MISSING
    rerun = entry.get("proof_rerun_result")
    if isinstance(rerun, str):
        try:
            rerun = json.loads(rerun)
        except (TypeError, ValueError):
            return GAP_TOOL_PROOF_MISSING
    if not isinstance(rerun, dict):
        return GAP_TOOL_PROOF_MISSING
    if any(key not in rerun for key in PROOF_RERUN_KEYS):
        return GAP_TOOL_PROOF_MISSING
    exit_code = rerun.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return GAP_TOOL_PROOF_MISSING
    if exit_code != 0:
        return GAP_TOOL_PROOF_MISSING
    return ""


# ------------------------------------------- 10.9.3 可驗證單位括號

def _normalize_legacy_path(raw: Any) -> str:
    """舊路徑正規化（比對用）：去掉前後空白與 `./`、統一斜線。"""
    text = _text(raw).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return os.path.normpath(text) if text else ""


def legacy_paths_of(work: Dict[str, Any]) -> List[str]:
    """這張單**宣告**要清的舊路徑（從 `build_result.bracket_legacy_paths`）。"""
    raw = work.get("build_result") if isinstance(work, dict) else None
    data: Dict[str, Any] = {}
    if raw:
        try:
            loaded = json.loads(raw)
            data = loaded if isinstance(loaded, dict) else {}
        except (TypeError, ValueError):
            data = {}
    paths = data.get("bracket_legacy_paths")
    if not isinstance(paths, list):
        return []
    return [_text(item).strip() for item in paths if _text(item).strip()]


def legacy_deleted_of(work: Dict[str, Any]) -> List[Dict[str, Any]]:
    """這張單**已申報清掉**的舊路徑（`works.legacy_paths_deleted`）。"""
    raw = work.get("legacy_paths_deleted") if isinstance(work, dict) else None
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return loaded if isinstance(loaded, list) else []


def legacy_paths_remaining(work: Dict[str, Any]) -> List[str]:
    """**還沒清的舊路徑**（宣告過、但沒出現在已清清單裡）。"""
    deleted = {_normalize_legacy_path(item.get("path"))
               for item in legacy_deleted_of(work)
               if isinstance(item, dict)}
    return [path for path in legacy_paths_of(work)
            if _normalize_legacy_path(path) not in deleted]


def legacy_claim_problem(project_root: str,
                         claims: List[Any]) -> Tuple[str, List[str]]:
    """清除申報的缺口代碼與「還在的路徑」清單（沒問題就回空字串與空清單）。

    逐筆驗證（10.9.3）：該路徑在專案根目錄內**已不存在**
    （用 `store.resolve_inside` 確認不逃出專案根，再檢查不存在），
    且 `trash_location` 與 `approval_ref` 皆非空 → 才算清乾淨。
    """
    remains: List[str] = []
    for item in _as_list(claims):
        data = _as_dict(item)
        path = _text(data.get("path")).strip()
        if not path:
            remains.append(path)
            continue
        try:
            absolute = store.resolve_inside(project_root, path)
        except store.PathEscape:
            remains.append(path)
            continue
        if os.path.exists(absolute):
            remains.append(path)
            continue
        if not _text(data.get("trash_location")).strip():
            remains.append(path)
            continue
        if not _text(data.get("approval_ref")).strip():
            remains.append(path)
    if remains:
        return GAP_LEGACY_REMAINS, remains
    return "", []


# ------------------------------------------- 10.9.4 證據新鮮度

def evidence_age_seconds(row: Any, now: Optional[float] = None) -> Optional[float]:
    """證據的擷取時間距今幾秒（`captured_at` 空值退回 `created_at`）。"""
    if row is None:
        return None
    stamp = _text(row["captured_at"] if "captured_at" in row.keys() else "") \
        or _text(row["created_at"] if "created_at" in row.keys() else "")
    if not stamp:
        return None
    try:
        moment = time.mktime(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None
    current = time.time() if now is None else now
    return current - moment


def stale_evidence_checks(conn: sqlite3.Connection, work: Dict[str, Any],
                           now: Optional[float] = None) -> List[Dict[str, Any]]:
    """**最新一輪驗收結果**引用的證據裡，哪些太舊（超過 7 天）。

    只看**逐條必驗條款**（待人測條款不適用——本來就不擋結案）。
    擷取時間（空值退回建立時間）距今**嚴格大於 7 天**才算太舊。
    """
    work_id = _text(work.get("id"))
    if not work_id:
        return []
    checks = current_checks(conn, work_id)
    rows = conn.execute(
        "SELECT check_id, round, evidence_id FROM results WHERE work_id = ?"
        " ORDER BY round DESC, check_id", (work_id,)).fetchall()
    if not rows:
        return []
    latest_round = int(rows[0]["round"])
    current = time.time() if now is None else now
    out: List[Dict[str, Any]] = []
    for row in rows:
        if int(row["round"]) != latest_round:
            continue
        check = checks.get(row["check_id"])
        if check is None or int(check.get("required") or 0) != 1:
            continue
        if check.get("execution_kind") == EXEC_MANUAL:
            continue
        evidence_id = _text(row["evidence_id"] or "")
        if not evidence_id:
            continue
        evidence_row = conn.execute(
            "SELECT id, created_at, captured_at FROM evidence WHERE id = ?",
            (evidence_id,)).fetchone()
        age = evidence_age_seconds(evidence_row, current)
        if age is None:
            continue
        if age > EVIDENCE_STALE_SECONDS:
            out.append({"check_id": row["check_id"], "evidence_id": evidence_id,
                        "age_seconds": int(age)})
    return out


def explain_evidence_stale(conn: sqlite3.Connection,
                           work: Dict[str, Any]) -> List[Dict[str, str]]:
    """**證據太舊**的逐條解說（10.9.4）——指名哪條條款的證據多舊、怎麼補。"""
    out: List[Dict[str, str]] = []
    for item in stale_evidence_checks(conn, work):
        days = item["age_seconds"] / 86400.0
        out.append(_explain_detail(
            GAP_EVIDENCE_STALE, item["check_id"],
            "條款 %s 引用的證據（%s）已經擷取 %.1f 天前了（門檻 7 天）"
            % (item["check_id"], item["evidence_id"], days),
            "證據擷取時間距今**嚴格大於 7 天**就不能拿來結案。",
            "重新驗收一輪（`fbflow_report_work` 交新的 results 引用新的證據）"
            "——只重新登記同一份證據不算。"))
    return out


def explain_legacy_remains(work: Dict[str, Any],
                           payload: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """**舊路徑還沒清完**的逐條解說（10.9.3）——列出還沒清的路徑。

    兩個觸發點都要指名路徑：
    - **清除申報與實際不符** → 指名「這一筆申報說清了、但檔案還在」的路徑；
    - **結案時舊路徑沒清完** → 指名「宣告過、但沒出現在已清清單裡」的路徑。
    """
    paths = [_text(_as_dict(item).get("path")).strip()
             for item in _as_list((payload or {}).get("legacy_paths_deleted"))]
    paths = [path for path in paths if path]
    if not paths:
        paths = legacy_paths_remaining(work)
    return [_explain_detail(
        GAP_LEGACY_REMAINS, path,
        "舊路徑「%s」還沒清乾淨（宣告要清、或申報已清但檔案還在）" % path,
        "宣告的舊路徑要**全部**出現在 `legacy_paths_deleted`（逐條比對，"
        "正規化後比對）才能結案。",
        "先把舊路徑移進回收區（附回收位置與批准引用），"
        "再在施工交件的 `legacy_paths_deleted` 裡申報。")
        for path in paths]


def check_stage(conn: sqlite3.Connection, work: Dict[str, Any], stage: str,
                payload: Dict[str, Any],
                project_root: str = "",
                session_id: str = "") -> Tuple[List[str], Dict[str, Any]]:
    """跑某個狀態的守衛。回傳 (缺口代碼清單, 已整理的資料)。

    守衛不過 → **狀態不變**、寫 gate 紀錄、把缺口代碼通知目前角色。
    """
    guard = _GUARDS.get(stage)
    if guard is None:
        return [GAP_ACTION_INVALID], {}

    if guard is _guard_verify:
        gaps, data = guard(conn, work, payload, session_id)
    elif guard is _guard_adjudicate:
        # **10.9.6**：裁決守衛要比對修補指紋 → 需要專案根路徑。
        gaps, data = guard(conn, work, payload, project_root)
    else:
        gaps, data = guard(conn, work, payload)

    # 產物指紋：程式自己重算，不採信模型填的大小與雜湊
    if stage in (BUILD, REWORK_BUILD) and project_root:
        outputs, evidence_gaps = register_evidence(conn, project_root, payload.get("outputs"))
        gaps = [g for g in gaps if g != GAP_EVIDENCE_MISSING] + evidence_gaps
        data["outputs"] = outputs
        # **10.8b：證據登記 ＝ 一種副作用**——但**同路徑同雜湊重複登記不算**
        # （不准靠重複登記同一份證據刷時間）。
        if outputs and evidence_rows_are_new(conn, outputs):
            touch_side_effect(conn, _text(work.get("id")))
        submitted_paths = {os.path.normcase(os.path.normpath(item["path"])) for item in outputs}
        for expected in json.loads(work.get("expected_outputs") or "[]"):
            if isinstance(expected, dict) and expected.get("path"):
                path = _normalize_evidence_path(project_root, expected["path"])
                if not path or os.path.normcase(os.path.normpath(path)) not in submitted_paths:
                    gaps.append("output.expected_path_missing")

    if stage == VERIFY and project_root:
        for item in data.get("results", []):
            registered, evidence_gaps = register_evidence(
                conn, project_root, [_as_evidence_dict(item.get("evidence"))])
            gaps.extend(GAP_RESULT_EVIDENCE_MISSING if gap == GAP_EVIDENCE_MISSING else gap
                        for gap in evidence_gaps)
            item["evidence"] = registered[0] if registered else {}
        # **10.9.6：驗收套用時引擎算一次修補指紋**（交件者不填）→
        # 寫進**本輪每一列**驗收結果（同一輪全部同一個值）。
        data["patch_fingerprint"] = patch_fingerprint(conn, project_root, work)

    # **10.9.7：完成標準即全部標準**——執行者不准自己加驗收條款。
    source_gap = check_source_role_problem(conn, work, stage, payload, session_id)
    if source_gap:
        gaps.append(source_gap)

    # **9.3 閘門 1**：施工交件前的靜態檢查結果（**只在有義務的專案擋**）。
    #
    # 沒有靜態檢查義務的專案（其他語言、還沒建設定檔）→ **完全不擋**，
    # 既有交件不受影響。
    if stage in (BUILD, REWORK_BUILD) and project_root:
        gaps.extend(lint_build_guard(project_root, payload))

    # **引用守衛**（10.5d）：交件改了受檢驗的檔案 → 必須引用檢查結果。
    if stage in VERIFICATION_GUARD_STAGES:
        gaps.extend(_verification_guard(conn, work, stage, payload, project_root))

    # 交接檔必備（規格第 9 節：狀態變更時未提供 handoff，守衛退件）
    if WORK_STATES.get(stage, {}).get("handoff_required"):
        handoff = _as_dict(payload.get("handoff"))
        if not handoff or any(field not in handoff for field in HANDOFF_FIELDS):
            gaps.append(GAP_HANDOFF_MISSING)

    # **10.9.1 前提攻擊**：這張單有待檢驗的前提 → 這一棒必須附前提檢驗。
    premise_gap = premise_check_problem(work, payload)
    if premise_gap:
        gaps.append(premise_gap)
    elif premise_pending(work):
        # **交件通過** → 檢驗內容寫回 `works.premise_check`（狀態變「已檢驗」）。
        data["premise_check"] = premise_check_result(work, payload)

    # **10.9.3 可驗證單位括號**：施工／重工施工交件的括號與清除申報。
    if stage in (BUILD, REWORK_BUILD):
        bracket = _as_dict(payload.get("bracket"))
        declared = [_text(item).strip() for item in _as_list(bracket.get("legacy_paths"))
                    if _text(item).strip()]
        if bracket and (declared or _text(bracket.get("reason")).strip()):
            data["bracket_declared"] = True
            # **宣告清單存進 `build_result`**（沒有加第三個欄位）。
            data["bracket_legacy_paths"] = declared
        else:
            # **沒宣告新的括號 → 沿用上一輪宣告的清單**（括號是工單層級的事實，
            # 還沒清完就還在；不該被下一輪交件洗掉）。
            data["bracket_legacy_paths"] = legacy_paths_of(work)
        claims = _as_list(payload.get("legacy_paths_deleted"))
        if claims:
            if project_root:
                legacy_gap, remains = legacy_claim_problem(project_root, claims)
                if legacy_gap:
                    gaps.append(legacy_gap)
                    data["legacy_remains"] = remains
                else:
                    data["legacy_paths_deleted"] = [
                        {"path": _text(_as_dict(item).get("path")).strip(),
                         "trash_location": _text(_as_dict(item).get("trash_location")).strip(),
                         "approval_ref": _text(_as_dict(item).get("approval_ref")).strip()}
                        for item in claims]
                # **10.9.10**：舊路徑清除申報刪的是文件 → 同一個守衛。
                doc_problems = legacy_doc_enforcement_problems(
                    project_root, claims, conn)
                if doc_problems:
                    gaps.append(GAP_CLEANUP_DOC_DELETE_NO_ENFORCEMENT)
                    data["legacy_doc_enforcement"] = doc_problems
            else:
                # **沒有專案根就沒辦法確認檔案真的不在了** → 不准申報已清。
                gaps.append(GAP_LEGACY_REMAINS)
                data["legacy_remains"] = [
                    _text(_as_dict(item).get("path")).strip() for item in claims]

    return sorted(set(gaps)), data


# ---------------------------------------------------------------- 表單標準

#: **每個欄位的標準**（型別、規則、範例）。
#:
#: 退件時引擎把「哪個欄位不標準、為什麼不標準、標準是什麼、範例長什麼樣」
#: 逐條唸出來——只丟一個缺口代碼，角色看不懂就改不對（規格第 5 節）。
#:
#: **這份是規則正本**：守衛檢的就是這些欄位，提示詞渲染的也是這份。
FIELD_STANDARDS: Dict[str, Dict[str, str]] = {
    "solutions": {"type": "清單",
                  "rule": "至少 2 案；兩案的 approach／cost／change_scope 不得都一樣",
                  "example": '[{"approach": "…", "cost": "低（2 小時）", "change_scope": "…",'
                             ' "effort": "小", "risk": "低", "verifiable_by": "跑測試"}]'},
    "approach": {"type": "字串", "rule": "這一案怎麼做（一句話講清楚做法）",
                 "example": "把工單狀態機抽成 workflow.py 的規則表"},
    "cost": {"type": "字串", "rule": "這一案的成本估算（時間／金錢／複雜度）",
             "example": "低（2 小時）"},
    "change_scope": {"type": "字串", "rule": "要動到哪些地方",
                     "example": "workflow.py、engine.py 兩個檔"},
    "effort": {"type": "字串", "rule": "工作量", "example": "小"},
    "risk": {"type": "字串", "rule": "風險與它的後果",
             "example": "低（要重跑全套測試）"},
    "verifiable_by": {"type": "字串", "rule": "怎麼驗證這一案有效",
                      "example": "python3 -m unittest discover -s tests 全過"},
    "reuses": {"type": "字串", "rule": "可重用的既有做法（**可以留空**）",
               "example": "沿用既有的 outbox 重送邏輯"},
    "design_note": {"type": "字串", "rule": "設計說明：做了什麼、為什麼這樣做",
                    "example": "把契約集中到 workflow.py，提示詞只渲染它"},
    "rework_plan": {"type": "字串",
                    "rule": "針對退回原因設計，並引用那個原因；"
                            "**這一棒沒有 action 欄位**（action 是 adjudicate 那一棒的）",
                    "example": "補上 out2.txt（上次退回原因是少一項產出）"},
    "selection": {"type": "物件",
                  "rule": "選哪一案、為什麼、為什麼不要其他案",
                  "example": '{"solution_id": "1", "reason": "成本最小",'
                             ' "rejected_because": ["另一案要改到核心流程"]}'},
    "solution_id": {"type": "字串", "rule": "選中的**案號**（不是 context id）",
                    "example": "1"},
    "reason": {"type": "字串", "rule": "為什麼選它", "example": "成本最小"},
    "rejected_because": {"type": "清單（字串）",
                         "rule": "為什麼不要其他案；**要給清單**，給字串會被逐字元拆開",
                         "example": '["另一案要改到核心流程"]'},
    "countermeasure": {"type": "字串", "rule": "對策：要怎麼修、做完怎麼算解決",
                       "example": "改用方案甲重跑，並以 out.txt 的雜湊對上為準"},
    "checks": {"type": "清單（至少 1 條）",
               "rule": "每條 check 必須指向一條**已確認**需求，"
                       "並標明它驗的是哪一層（layer）；"
                       "**需要真實資源才能驗的條款（信箱／SMTP 帳號／API 金鑰…）"
                       "請用 execution_kind=manual + manual_needs 宣告成待人測**，"
                       "不要寫成必驗 check",
               "example": '[{"id": "AC-01", "requirement_id": "R-001",'
                          ' "method": "跑測試", "scope": "全部", "threshold": "100%",'
                          ' "evidence": "out.txt", "required": true,'
                          ' "execution_kind": "test", "layer": "logic"}]'},
    "id": {"type": "字串", "rule": "這一條的編號（驗收結果要用同一個 id）",
           "example": "AC-01"},
    "requirement_id": {"type": "字串", "rule": "指向哪一條已確認需求",
                       "example": "R-001"},
    "method": {"type": "字串", "rule": "怎麼驗", "example": "跑測試"},
    "scope": {"type": "字串", "rule": "驗到哪裡（範圍）", "example": "全部"},
    "threshold": {"type": "字串", "rule": "通過門檻（**不得比上一輪低**）",
                  "example": "100%"},
    "evidence": {"type": "字串或物件", "rule": "證據指向哪個檔案／指令",
                 "example": "out.txt"},
    "required": {"type": "true／false", "rule": "是否必驗（**不得從 true 改成 false**）",
                 "example": "true"},
    "execution_kind": {"type": "test／review／manual",
                       "rule": "執行的種類：test＝要真的跑案例；"
                              "review＝純文件／人工檢視；"
                              "**manual＝待人測**（需要真實資源：信箱／SMTP 帳號／API 金鑰…，"
                              "開發流程不判定，功能完成後由人測）",
                       "example": "test"},
    "manual_needs": {"type": "字串",
                     "rule": "**manual 條款必填**：需要什麼真實資源才能測"
                             "（一個可收信的信箱／SMTP 帳號密碼／第三方 API 金鑰…）",
                     "example": "一個可收信的 Gmail 帳號（密碼走環境變數，不寫進正本）"},
    "manual_how": {"type": "字串",
                   "rule": "manual 條款建議填：人怎麼測（功能完成後做哪幾步、看到什麼算過）",
                   "example": "在後台按「寄測試信」，確認收件匣收到那封信"},
    "needs_user": {"type": "字串（**必答**）",
                   "rule": "**這條需不需要「人給的關鍵資料」才能測？**\n"
                           "- 不需要 → 填空字串（本地 mock／本機暫存 DB／"
                           "不可連的本地端口都算「不需要」，因為引擎自己造得出）。\n"
                           "- 需要（真實信箱／SMTP 帳號／API 金鑰／使用者的端點…）"
                           "→ 寫清楚要什麼，**而且 `execution_kind` 必須是 `manual`**："
                           "這種條款排進開發流程，會讓工作流在**沒有任何錯誤**的情況下"
                           "停下來等人給資料。",
                   "example": ""},
    "input_ticket_id": {"type": "字串（要人資料的條款必填）",
                        "rule": "**要人給資料的條款（`needs_user` 非空）必須掛一張"
                                "手工準備票**（`fbflow_input_ticket_create`，"
                                "`requirement_id` 指需求）"
                                "——票不存在或型別不對 → 退件 "
                                "`check.input_ticket_missing`。\n"
                                "**一張票可以被多條條款引用**（一次投放解多條）。",
                        "example": "DT-001"},
    "fixture_kind": {"type": "synthetic／sample",
                     "rule": "**這條自動測試（`execution_kind=test`）用哪種假資料**：\n"
                             "- `synthetic`＝自製假資料（`method` 要寫明涵蓋哪些邊界案例）；\n"
                             "- `sample`＝去識別化真實樣本（要附 `fixture_source`）。\n"
                             "**邏輯層／產出層的自動測試必填**；"
                             "**鏈路層不准填**（要嘛真打，要嘛歸屬整合驗收單）。",
                     "example": "synthetic"},
    "fixture_source": {"type": "字串（`fixture_kind='sample'` 時必填）",
                       "rule": "樣本路徑或來源說明（樣本從哪來、怎麼去識別的）。",
                       "example": "data/sample.csv（已去識別化）"},
    "layer": {"type": "logic／chain／output",
              "rule": "這條 check 驗的是哪一層：logic（邏輯，mock 可驗）／"
                      "chain（鏈路，上下游真的動，**必須真打**）／"
                      "output（產出，真產出＋人工看）。"
                      "必須是這張工單宣告的層；**鏈路層不得用 mock 取證**。",
              "example": "logic"},
    "outputs": {"type": "清單（至少 1 項）",
                "rule": "產物指紋：path／size／sha256 要跟現檔一致",
                "example": '[{"path": "out.txt", "size": 1024, "sha256": "3b1f…"}]'},
    "path": {"type": "字串",
             "rule": "**相對專案根**的路徑（不要用專案根外的絕對路徑）",
             "example": "reports/out.md"},
    "size": {"type": "數字", "rule": "檔案大小（bytes）", "example": "1024"},
    "sha256": {"type": "字串", "rule": "檔案的 SHA-256", "example": "3b1f…"},
    "done": {"type": "清單（字串）", "rule": "已做完成的事",
             "example": '["改完 workflow.py", "測試補到 254 項"]'},
    "unfinished": {"type": "清單（字串）",
                   "rule": "沒做完的事（**空清單也要交**，不能省略這個欄位）",
                   "example": "[]"},
    "selfcheck": {"type": "字串", "rule": "自檢結果（做了哪些驗證、結論是什麼）",
                  "example": "跑完 254 項測試全過"},
    "cases_ran": {"type": "數字",
                  "rule": "實際跑的案例數；純文件／人工檢視填 0 並自報 execution_kind=review；"
                          "整張單都是待人測（manual）時也填 0",
                  "example": "12"},
    "results": {"type": "清單（至少 1 條）",
                "rule": "每條 check 都要有結果，id 要跟 checks 對得上",
                "example": '[{"id": "AC-01", "status": "PASS", "reason": "雜湊相符"}]'},
    "status": {"type": "PASS／FAIL／PARTIAL／NOT_RUN", "rule": "這一條的驗收結果",
               "example": "PASS"},
    "action": {"type": "close／rework／review",
               "rule": "這一棒要怎麼裁決", "example": "close"},
    "close_reason": {"type": "字串", "rule": "action=close 必填：結案理由",
                     "example": "R-001 的驗收已通過"},
    "rework_reason": {"type": "字串", "rule": "action=rework 必填：退回原因",
                      "example": "還差一項產出"},
    "rework_type": {"type": "施工錯／驗收錯／解法錯",
                    "rule": "action=rework 必填：錯在哪一環（英文 build／acceptance／solution 也接受）",
                    "example": "施工錯"},
    "diagnosis": {"type": "work／acceptance／solution／scope／resource",
                  "rule": "action=review 必填：問題的性質",
                  "example": "acceptance"},
    "remedy": {"type": "halt／revise",
               "rule": ("action=review 必填：怎麼處置——revise 只適用於 "
                        "diagnosis=acceptance／solution／scope；diagnosis=work／resource "
                        "只能填 halt（停等人裁決）"),
               "example": "revise"},
    "handoff": {"type": "物件（固定八欄）",
                "rule": "交接檔：八欄都要有（沒有的欄位寫「none」也算有）",
                "example": '{"ROLE": "WORKER", "OPEN WORK": "none", …}'},
    "trigger_kind": {"type": "work_blocked／needs_decision",
                     "rule": "ISSUE 的種類", "example": "work_blocked"},
    "problem": {"type": "字串", "rule": "什麼問題", "example": "同一個問題撞了三次"},
    "location": {"type": "字串", "rule": "發生在哪裡（檔案／步驟／階段）",
                 "example": "engine.py 的 _dispatch_pending"},
    "tried": {"type": "字串", "rule": "已經試過什麼", "example": "換過兩種做法"},
    "impact": {"type": "字串", "rule": "影響範圍", "example": "這張單卡住，後面三張都在等"},
    "question": {"type": "字串", "rule": "要誰決定什麼", "example": "要不要換目標"},
    "completion_criteria": {"type": "字串",
                            "rule": "達成什麼效果才算解決", "example": "重跑一次就過"},
    "resolution": {"type": "字串", "rule": "對策生效 → 結案說明",
                   "example": "改用方案甲後重跑通過"},
    "return_reason": {"type": "字串", "rule": "對策沒生效 → 附發生的情況退回",
                      "example": "還是沒解決，卡在同一個地方"},
}

#: 表單欄位 → 守衛的缺口代碼。讓「解說」跟守衛講的是**同一件事**。
FORM_GAP_CODES: Dict[str, str] = {
    "solutions": GAP_SOLUTIONS_COUNT,
    "design_note": GAP_DESIGN_NOTE_MISSING,
    "selection": GAP_SELECTION_MISSING,
    "checks": GAP_CHECKS_MISSING,
    "outputs": GAP_OUTPUTS_MISSING,
    "done": GAP_DONE_MISSING,
    "selfcheck": GAP_SELFCHECK_MISSING,
    "unfinished": GAP_UNFINISHED_INVALID,
    "results": GAP_RESULT_MISSING,
    "action": GAP_ACTION_MISSING,
    "handoff": GAP_HANDOFF_MISSING,
}

#: 清單項目裡**必填**的子欄位（其餘是附加項，缺了不算錯）。
ITEM_REQUIRED: Dict[str, List[str]] = {
    "solutions": list(SOLUTION_REQUIRED_FIELDS),
    "checks": ["id", "requirement_id", "method", "scope", "threshold", "evidence"],
    "outputs": ["path", "size", "sha256"],
    "results": ["id", "status"],
}

#: 清單項目裡缺欄位時的缺口代碼（跟守衛講同一個代碼）。
ITEM_GAP_CODES: Dict[str, str] = {
    "solutions": GAP_SOLUTION_FIELD_MISSING,
    "checks": GAP_CHECK_FIELD_MISSING,
    "outputs": GAP_OUTPUTS_MISSING,
    "results": GAP_RESULT_MISSING,
}

#: 物件項目裡**必填**的子欄位。
OBJECT_REQUIRED: Dict[str, List[str]] = {
    "selection": ["solution_id", "reason"],
}

#: 條件式必交欄位（依 action／結果而定，不該全部一起缺）。
#: `adjudicate`：action 決定要交哪一組；`adjudicating`（ISSUE）：二選一。
CONDITIONAL_FIELDS: Dict[str, Dict[str, List[str]]] = {
    "adjudicate": {"close": ["close_reason"],
                   "rework": ["rework_reason", "rework_type"],
                   "review": ["diagnosis", "remedy"]},
    "adjudicating": {"__any__": ["resolution", "return_reason"]},
}


def _typename(value: Any) -> str:
    """值的型別名（給角色看的）。"""
    if isinstance(value, bool):
        return "true／false"
    if isinstance(value, str):
        return "字串"
    if isinstance(value, (int, float)):
        return "數字"
    if isinstance(value, list):
        return "清單"
    if isinstance(value, dict):
        return "物件"
    return "空值"


def _is_empty(value: Any) -> bool:
    """沒有填（缺欄位、None、空字串、空清單、空物件）。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return not value
    return False


def standard_of(field: str, spec: Optional[Dict[str, Any]] = None) -> str:
    """這個欄位的標準（型別＋規則）。"""
    known = FIELD_STANDARDS.get(field) or {}
    spec = spec or {}
    kind = known.get("type") or spec.get("kind") or ""
    rule = known.get("rule") or spec.get("note") or ""
    parts = [p for p in (kind, rule) if p]
    return "；".join(parts)


def example_of(field: str) -> str:
    """這個欄位的範例。"""
    return (FIELD_STANDARDS.get(field) or {}).get("example", "")


#: 某些欄位的合法值是**有限集合**——角色猜不到、必須寫在提示詞裡。
#:
#: 實測（2026-11-26）：`action` 只寫「這一棒要怎麼裁決」，
#: 角色填了 `approve` → 被 `action.invalid` 退件。
#: **合法值很短**（十來個字），比貼整段規格便宜 → 直接帶進精簡提示詞。
ALLOWED_VALUES: Dict[str, str] = {
    "action": "close／rework／review",
    "rework_type": "施工錯／驗收錯／解法錯",
    "diagnosis": "work／acceptance／solution／scope／resource",
    "remedy": "halt／revise",
    "status": "PASS／FAIL／PARTIAL／NOT_RUN",
    "execution_kind": "test／review",
}


def allowed_values_of(field: str, spec: Optional[Dict[str, Any]] = None) -> str:
    """這個欄位可以填哪些值（空字串＝不限）。

    **看 `FIELD_STANDARDS` 的 type**——那裡本來就寫著合法值
    （例如 `action` 的 type 是 `close／rework／review`），
    只是精簡版提示詞以前只印 rule、沒印 type，合法值就掉了。
    """
    known = FIELD_STANDARDS.get(field) or {}
    kind = str(known.get("type") or "")
    # type 若是描述性文字（清單／字串／物件）就不是合法值集合。
    if kind in ("清單", "字串", "物件", "數字", "true／false"):
        return ""
    return kind


def _field_applies(stage: str, field: str, payload: Dict[str, Any]) -> bool:
    """這個必交欄位在這一筆 payload 裡**該不該出現**。

    條件式必交欄位（adjudicate 的 close_reason／rework_reason／…）
    只在對應的 action 下才檢查——不然會叫角色補一堆用不上的欄位。
    """
    rules = CONDITIONAL_FIELDS.get(stage)
    if not rules:
        return True
    if "__any__" in rules:
        # 二選一：兩個都沒給才算缺
        return True
    action = str(payload.get("action") or "").strip().lower()
    if action in rules:
        return field in rules[action]
    # action 還不合法 → 只檢查 action 本身，其他欄位等 action 對了再說
    return field == "action"


def _explain_detail(code: str, field: str, problem: str,
                    standard: str, example: str) -> Dict[str, str]:
    return {"code": code, "field": field, "problem": problem,
            "standard": standard, "example": example}


def explain_threshold_revision(conn: sqlite3.Connection, work: Dict[str, Any],
                               payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """門檻／required 被放寬時的**逐條**解說（含人可執行的下一步）。

    **為什麼要逐條**（2026-11-30，補引擎缺口②）：
    規則「門檻不得降低」本身是對的（防止 agent 自己放水），
    但**結構性不可達**的門檻沒有出路 → agent 只能回報、單子就僵在那裡。
    光丟一個 `check.threshold_lowered` 不足以讓它知道「接下來該怎麼辦」——
    所以這裡把**人要走的那一步**直接寫成可複製的命令。

    **只在沒有人的核准時才出現**；核准過的門檻不會被擋，也不會出現在這裡。
    """
    old = current_checks(conn, work["id"])
    approvals = threshold_approvals(conn, work["id"])
    details: List[Dict[str, str]] = []
    for item in _as_list(payload.get("checks")):
        data = _as_dict(item)
        check_id = _text(data.get("id"))
        previous = old.get(check_id)
        if previous is None or check_id in approvals:
            continue
        threshold = _text(data.get("threshold"))
        required = 1 if data.get("required", True) else 0
        lowered = not _threshold_not_lowered(previous.get("threshold"), threshold)
        downgraded = int(previous.get("required") or 0) == 1 and required == 0
        if not lowered and not downgraded:
            continue
        command = ("fbf.py threshold approve --work %s --check %s "
                   "--reason \"<為什麼這條門檻在這個環境不可達>\""
                   % (work["id"], check_id))
        details.append(_explain_detail(
            GAP_CHECK_THRESHOLD_LOWERED if lowered else GAP_CHECK_REQUIRED_DOWNGRADED,
            check_id,
            "這一條的驗收標準被放寬了（舊門檻：%s → 新門檻：%s）"
            % (previous.get("threshold") or "", threshold or ""),
            "門檻不得降低、required 不得從 true 改成 false。"
            "**除非這條門檻在這個環境結構上不可達**"
            "（例：macOS TCC 擋掉 launchd 讀 ~/Documents），"
            "那要由**人**核准一次修訂。",
            "請人執行：%s（核准一次只對一次修訂有效；只影響這一張單的這一條 check）"
            % command))
    return details


def explain_check_fields(work: Dict[str, Any],
                         payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """**逐條 check 說明「哪一格形狀不對」**（2026-12-25 DEC-059）。

    **為什麼要這一段**：守衛判「缺欄位」時只給一個缺口代碼，
    角色收到的是「有 check 缺欄位」——**它每一格都填滿了**，
    卻被告知缺欄位 → 只能瞎猜（live 實測：連改 4 次，最後把 layer 改掉了）。

    這裡把守衛真正擋下的那一格講清楚：**哪一條 check 的哪一欄**、
    標準是什麼、範例長什麼樣。

    **只講「有值但守衛不認」的格子**——
    真的沒填（缺欄位／空字串）由 `explain_form` 講，避免同一件事講兩遍。
    """
    details: List[Dict[str, str]] = []
    for index, item in enumerate(_as_list(payload.get("checks"))):
        data = _as_dict(item)
        check_id = _text(data.get("id")) or ("checks[%d]" % index)
        for field in ("id", "requirement_id", "method", "scope", "threshold", "evidence"):
            value = data.get(field)
            if _is_empty(value):
                continue          # 沒填 → `explain_form` 已經講過
            if field == "evidence":
                acceptable = _evidence_present(value)
                standard = EVIDENCE_STANDARD
                example = EVIDENCE_EXAMPLE
            else:
                acceptable = bool(_text(value))
                standard = "字串"
                example = ""
            if acceptable:
                continue
            details.append(_explain_detail(
                GAP_CHECK_FIELD_MISSING, "%s.%s" % (check_id, field),
                "形狀不對：這一格要「%s」，你給的是%s。"
                % (standard, _typename(value)),
                standard, example))
    return details


def explain_human_doc(work: Dict[str, Any],
                      payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """**決策文件的逐條解說**（2027-01-01 完整規劃 10.9.12）。

    守衛只給一個缺口代碼 → 角色不知道**哪一條條款**、**缺哪個鍵**、
    **超了多少字**。這裡逐條講清楚：
    實際字數、預算字數、超多少、圖表幾個。
    """
    details: List[Dict[str, str]] = []
    for index, item in enumerate(_as_list(payload.get("checks"))):
        data = _as_dict(item)
        check_id = _text(data.get("id")) or ("checks[%d]" % index)
        kind = _text(data.get("execution_kind")) or EXEC_TEST
        if kind not in EXEC_KINDS:
            kind = EXEC_TEST
        needs_user = _raw_text(data.get("needs_user") or "")
        needs_human = clause_needs_human(data, kind)
        doc = data.get("human_doc")
        if needs_human and not doc:
            details.append(_explain_detail(
                GAP_HUMAN_DOC_MISSING, "%s.human_doc" % check_id,
                "這條要人拍板（`needs_user` 非空或待人測），卻**沒附決策文件**"
                "（`human_doc`）。",
                "要人拍板就附決策文件：ask／decisions／risks／charts。",
                '{"ask": "請拍板要不要上線", "decisions": [{"title": "上不上線",'
                ' "detail": "說明", "recommendation": "建議先上"}], "risks": [],'
                ' "charts": []}'))
            continue
        if not doc:
            continue
        _, item_details = check_human_doc(doc, needs_user if needs_human else "")
        for detail in item_details:
            detail = dict(detail)
            detail["field"] = "%s.%s" % (check_id, detail.get("field") or "human_doc")
            details.append(detail)
    return details


def explain_result_fields(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """**逐條 result 說明「證據欄位形狀不對」**（2026-12-26 DEC-060）。

    **為什麼要這一段**：守衛只給一個缺口代碼 `result.evidence_missing`，
    角色收到的是「結果沒有附證據」——**它明明附了**（交的是清單）→
    只能瞎猜（live 實例 W-014：連猜 4 次，最後卡了 12 小時）。

    這裡講清楚：**哪一條 check 的哪一欄**、標準是什麼、範例長什麼樣。
    """
    details: List[Dict[str, str]] = []
    for index, item in enumerate(_as_list(payload.get("results"))):
        data = _as_dict(item)
        check_id = _text(data.get("id")) or ("results[%d]" % index)
        value = data.get("evidence")
        if _is_empty(value):
            continue          # 沒填 → `explain_form` 已經講過
        if _as_evidence_dict(value):
            continue          # 引擎收得下（單一物件或清單）→ 不是這裡的問題
        details.append(_explain_detail(
            GAP_RESULT_EVIDENCE_MISSING, "%s.evidence" % check_id,
            "形狀不對：這一格要「%s」，你給的是%s。"
            % (RESULT_EVIDENCE_STANDARD, _typename(value)),
            RESULT_EVIDENCE_STANDARD, RESULT_EVIDENCE_EXAMPLE))
    return details


def explain_verdict(gap: str) -> Optional[Dict[str, str]]:
    """`verdict.*` 缺口的逐欄位解說（**不是表單欄位問題，是總判問題**）。

    角色交了 `action=close`，但程式算出的總判不是 pass → 說清楚：
    哪個欄位（action）、為什麼（總判由程式算）、標準是什麼（總判要 pass）。
    """
    if not gap.startswith("verdict."):
        return None
    verdict = gap.split(".", 1)[1]
    if verdict == "fail":
        problem = ("你交 action=close，但程式算出的總判是 fail"
                   "（有 required 的 check 是 FAIL）")
        standard = ("action=close 只有在**程式算出的總判是 pass** 時才成立；"
                    "總判只由程式算，不能自稱")
        example = "先讓所有 required check 真的 PASS，再交 action=close；或改交 action=rework 寫清楚還差什麼"
    elif verdict == "partial":
        problem = ("你交 action=close，但程式算出的總判是 partial"
                   "（還有 required 的 check 是 PARTIAL／NOT_RUN，或沒有 required 的 check）")
        standard = ("action=close 只有在**程式算出的總判是 pass** 時才成立；"
                    "總判只由程式算，不能自稱")
        example = "把沒跑或跑不成的 required check 補成 PASS（跑不成就自報 execution_kind=review）"
    else:
        return None
    return {"code": gap, "field": "action", "problem": problem,
            "standard": standard, "example": example}


def explain_form(stage: str, payload: Dict[str, Any],
                 issue: bool = False) -> List[Dict[str, str]]:
    """**逐欄位解說**：哪個欄位不標準、為什麼、標準是什麼、範例長什麼樣。

    **只檢查表單裡的欄位**——表單以外的欄位是**附加項**，
    引擎不看它們，也不會因為它們退件（使用者裁決：2026-11-24）。

    這是「解說」，不是守衛：真正的判定在 `check_stage`。
    兩者用**同一份**契約（`stage_contract`／`issue_stage_contract`）與
    同一份欄位標準（`FIELD_STANDARDS`），所以不會各講各的。
    """
    contract = issue_stage_contract(stage) if issue else stage_contract(stage)
    if not contract:
        return []
    specs = contract.get("field_specs") or {}
    details: List[Dict[str, str]] = []
    for field in list(contract.get("required") or []):
        if not _field_applies(stage, field, payload):
            continue
        spec = specs.get(field) or {}
        code = FORM_GAP_CODES.get(field, "%s.missing" % field)
        standard = standard_of(field, spec)
        example = example_of(field)
        value = payload.get(field)

        if _is_empty(value):
            problem = "缺漏（沒有這個欄位，或值是空的）"
            if stage == "adjudicating" and field in ("resolution", "return_reason"):
                problem = "缺漏（這一棒**二選一**：resolution 或 return_reason 給一個即可）"
            details.append(_explain_detail(code, field, problem, standard, example))
            continue

        kind = spec.get("kind")
        if kind == "list":
            if not isinstance(value, list):
                details.append(_explain_detail(
                    code, field, "格式不對：標準是清單，你給的是%s" % _typename(value),
                    standard, example))
                continue
            min_items = int(spec.get("min_items") or 0)
            if min_items and len(value) < min_items:
                details.append(_explain_detail(
                    code, field,
                    "項目數不足：標準至少 %d 項，你給了 %d 項" % (min_items, len(value)),
                    standard, example))
                continue
            item_code = ITEM_GAP_CODES.get(field, code)
            for index, item in enumerate(value):
                data = _as_dict(item)
                details.extend(_explain_detail(
                            item_code, "%s[%d].%s" % (field, index, sub),
                            "缺漏（這一項沒有這個欄位，或值是空的）",
                            standard_of(sub, {}), example_of(sub)) for sub in ITEM_REQUIRED.get(field, list(spec.get("item_fields") or [])) if _is_empty(data.get(sub)))
        elif kind == "object":
            if not isinstance(value, dict):
                details.append(_explain_detail(
                    code, field,
                    "格式不對：標準是物件（key: value），你給的是%s" % _typename(value),
                    standard, example))
                continue
            details.extend(_explain_detail(
                        code, "%s.%s" % (field, sub), "缺漏（沒有這個欄位，或值是空的）",
                        standard_of(sub, {}), example_of(sub)) for sub in OBJECT_REQUIRED.get(field, list(spec.get("item_fields") or [])) if _is_empty(value.get(sub)))
        elif kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                details.append(_explain_detail(
                    code, field,
                    "格式不對：標準是數字，你給的是%s" % _typename(value),
                    standard, example))
        elif kind == "text":
            if not isinstance(value, str):
                details.append(_explain_detail(
                    code, field,
                    "格式不對：標準是字串，你給的是%s" % _typename(value),
                    standard, example))

    # **交接檔**（規格第 9 節：狀態變更時要提供 handoff）。
    #
    # **2026-12-05 修掉「只講缺漏、不講缺哪一欄」**：
    # 舊版只在 handoff **整份沒交**時產生細節；handoff 交了一半
    # （例：八欄只交七欄）→ 守衛照樣判 `handoff.missing` 退件，
    # 但**細節是空的** → 角色只看到一句「缺 handoff（交接檔八欄）」，
    # 不知道缺的是哪一欄 → **每次都補不到那一欄**、每次都被退。
    # live 實測（PRJ-M3MRFT）：PLANNER 連續三筆都只少 `SUBAGENTS RUNNING`，
    # 交了三輪都補不回來 → W-006 停擺。
    # → 現在**把缺的那幾欄名字講出來**（沒有的欄位寫「none」也算有）。
    if contract.get("handoff_required"):
        handoff = _as_dict(payload.get("handoff"))
        if not handoff:
            details.append(_explain_detail(
                GAP_HANDOFF_MISSING, "handoff",
                "缺漏（沒有交接檔，或交接檔不是物件）",
                standard_of("handoff", {}), example_of("handoff")))
        else:
            missing = [field for field in HANDOFF_FIELDS
                       if field not in handoff]
            if missing:
                details.append(_explain_detail(
                    GAP_HANDOFF_MISSING, "handoff",
                    "交接檔有交，但少了這幾欄：%s（沒有內容的欄位寫「none」也算有）"
                    % "、".join(missing),
                    standard_of("handoff", {}), example_of("handoff")))
    return details


# ---------------------------------------------------------------- 套用

def _store_solutions(conn: sqlite3.Connection, work_id: str,
                     solutions: List[Dict[str, Any]], design_note: Any,
                     round_no: int) -> None:
    """把一輪的解法寫進 `solutions` 表。

    **SUBAGENT 已取消（2026-11-23）**：不再有「每案必須來自不同 context」的
    約束，`subagent_context_id` 留著只是歷史欄位，沒帶就寫 NULL。
    """
    for sol in solutions:
        try:
            conn.execute(
                "INSERT INTO solutions(id, work_id, subagent_context_id, approach, cost,"
                " change_scope, effort, risk, verifiable_by, reuses, design_note, round, priority,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (store.next_id(conn, "solutions", "SOL", 5), work_id,
                 sol["subagent_context_id"] or None, sol["approach"], sol["cost"],
                 sol["change_scope"], sol["effort"], sol["risk"], sol["verifiable_by"],
                 sol["reuses"], _text(design_note) or None, int(round_no), sol["priority"], store.now()))
        except sqlite3.IntegrityError as exc:
            # **不要讓它炸掉整趟 tick**——退回要求重交就好。
            raise ValueError(
                "解法寫不進去（%s）：同一輪的解法必須是**不同的兩案**。"
                % sol.get("approach")) from exc


def apply_stage(conn: sqlite3.Connection, work: Dict[str, Any], stage: str,
                data: Dict[str, Any], source_role: str = "") -> None:
    """把通過守衛的資料寫進正本。這裡只寫**正本欄位**，不決定下一狀態。

    `source_role`＝**交件者當下綁定的角色**（10.9.7）——
    驗收設計交件套用時，**新增**的條款記下是誰加的；
    既有條款被原地修改時**保留原來源角色**，不覆寫。
    """
    work_id = work["id"]
    round_no = current_round(work)
    # **10.9.1 前提攻擊**：交件附了前提檢驗且通過 → 寫回正本（狀態變「已檢驗」）。
    if data.get("premise_check"):
        conn.execute(
            "UPDATE works SET premise_check = ?, updated_at = ? WHERE id = ?",
            (json.dumps(data["premise_check"], ensure_ascii=False),
             store.now(), work_id))
    if stage == DESIGN:
        conn.execute(store.SQL_DELETE_SOLUTIONS_BY_WORK, (work_id,))
        _store_solutions(conn, work_id, data.get("solutions", []),
                         data.get("design_note"), round_no)

    elif stage == REWORK_DESIGN:
        # **重工解法另存一輪**——第一輪的案子要留著（那是「原本選了什麼」的證據），
        # 重工驗收方式設計時要選的是**這一輪**的案子。
        _store_solutions(conn, work_id, data.get("solutions", []), None, round_no)
        conn.execute(
            "UPDATE works SET rework_plan = ?, updated_at = ? WHERE id = ?",
            (json.dumps({"rework_plan": data.get("rework_plan")}, ensure_ascii=False),
             store.now(), work_id))

    elif stage in (ACCEPTANCE_DESIGN, REWORK_ACCEPTANCE_DESIGN):
        old = current_checks(conn, work_id)
        old_results = results_for(conn, work_id)
        new_checks = data.get("checks", [])
        new_ids = {c["id"] for c in new_checks}
        # 邊界：已有驗收結果的 check 不可刪
        for check_id in old:
            if check_id in old_results and check_id not in new_ids:
                raise ValueError("check %s 已有驗收結果，不可刪除" % check_id)
        # 邊界：門檻只能更嚴或等嚴；required 不可由 true 改 false
        # **例外：人已核准的修訂**（2026-11-30，補引擎缺口②）。
        approvals = threshold_approvals(conn, work_id)
        revised: List[str] = []
        for check in new_checks:
            previous = old.get(check["id"])
            if previous is None:
                continue
            approved = approvals.get(check["id"])
            if int(previous.get("required") or 0) == 1 and check["required"] == 0:
                if not approved:
                    raise ValueError("check %s 的 required 不可從 true 改成 false" % check["id"])
                revised.append(check["id"])
            if (not _threshold_not_lowered(previous.get("threshold"), check["threshold"])
                    and check["execution_kind"] != EXEC_MANUAL):
                if not approved:
                    raise ValueError("check %s 的門檻不可放寬" % check["id"])
                if check["id"] not in revised:
                    revised.append(check["id"])
        conn.execute(store.SQL_DELETE_CHECKS_BY_WORK, (work_id,))
        for check in new_checks:
            # **10.9.7：來源角色**——新增的條款記下是誰加的；
            # 既有條款**保留原來源角色**（不覆寫成改的人）；舊條款為空 → 不追溯。
            previous = old.get(check["id"]) or {}
            origin = previous.get("source_role") or ""
            if not origin and check["id"] not in old:
                origin = _text(source_role)
            conn.execute(
                "INSERT INTO checks(work_id, id, requirement_id, method, scope, threshold,"
                " evidence, required, execution_kind, layer, manual_needs, manual_how,"
                " needs_user, input_ticket_id, fixture_kind, fixture_source,"
                " source_role, human_doc, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (work_id, check["id"], check["requirement_id"], check["method"],
                 check["scope"], check["threshold"], check["evidence"], check["required"],
                 check["execution_kind"], check.get("layer") or None,
                 check.get("manual_needs") or None, check.get("manual_how") or None,
                 check.get("needs_user"),
                 # **引用的手工準備票**（規格 5.1a）＋**假資料宣告**（規格 5.2a）。
                 check.get("input_ticket_id") or None,
                 check.get("fixture_kind") or None,
                 check.get("fixture_source") or None,
                 origin or None,
                 # **10.9.12：決策文件**（整份 JSON；舊條款留空不追溯）。
                 check.get("human_doc") or None,
                 store.now()))
        # **改成待人測要留痕跡**（2026-12-24 DEC-053）：
        # 從必驗改成 manual＝這條從「開發流程要擋」變成「等人測」→
        # 人必須看得見是誰改的、要備什麼真實資源。
        for check in new_checks:
            previous = old.get(check["id"])
            if previous is None:
                continue
            old_kind = previous.get("execution_kind") or EXEC_TEST
            if check["execution_kind"] == EXEC_MANUAL and old_kind != EXEC_MANUAL:
                store.journal(conn, "check.to_manual", work_id,
                              actor="acceptance_design",
                              detail={"check_id": check["id"], "from": old_kind,
                                      "needs": check.get("manual_needs") or "",
                                      "how": check.get("manual_how") or "",
                                      "previous_result": (
                                          (old_results.get(check["id"]) or {}).get("status")
                                          or "")})
        # **人已核准的修訂：用掉就失效**（一次核准只對一次修訂有效）。
        # → 下一次再放寬同一條門檻，還要人再核准一次。
        for check_id in revised:
            approval = approvals.get(check_id) or {}
            conn.execute("UPDATE threshold_approvals SET used_at = ? WHERE id = ?",
                         (store.now(), approval.get("id")))
            new_threshold = ""
            for item in new_checks:
                if item["id"] == check_id:
                    new_threshold = item["threshold"]
                    break
            store.journal(conn, "threshold.revised", work_id,
                          actor=approval.get("approved_by") or "human",
                          detail={"check_id": check_id,
                                  "reason": approval.get("reason") or "",
                                  "approved_by": approval.get("approved_by") or "",
                                  "old_threshold": (old.get(check_id) or {}).get("threshold"),
                                  "new_threshold": new_threshold})
            # **10.6b：門檻修訂核准被使用 → 自動記一列**
            # （這是一次「放寬門檻」的岔路決定，事後要查得到誰核准、為什麼）。
            log_auto_decision(conn, work, stage, "門檻修訂核准被使用",
                              "人已核准的門檻修訂在這一棒被使用"
                              "（check %s；核准理由：%s）"
                              % (check_id, approval.get("reason") or "未寫"))
        selection = data.get("selection", {})
        conn.execute(
            "UPDATE works SET selection = ?, updated_at = ? WHERE id = ?",
            (json.dumps(selection, ensure_ascii=False), store.now(), work_id))

    elif stage in (BUILD, REWORK_BUILD):
        build_result = {"done": data.get("done"), "unfinished": data.get("unfinished"),
                        "selfcheck": data.get("selfcheck"),
                        "outputs": data.get("outputs")}
        # **10.9.3 宣告的舊路徑清單存進施工結果**（沒有加第三個欄位）。
        if data.get("bracket_legacy_paths") is not None:
            build_result["bracket_legacy_paths"] = data["bracket_legacy_paths"]
        conn.execute(
            "UPDATE works SET build_result = ?, cases_ran = ?, execution_kind = ?,"
            " updated_at = ? WHERE id = ?",
            (json.dumps(build_result, ensure_ascii=False),
             data.get("cases_ran"), _text(data.get("execution_kind")) or None,
             store.now(), work_id))
        # **括號期限＝引擎寫入，現在＋24 小時**——**只設第一次**，
        # 後續交件不准往後改（要延長只能由人裁決）。
        if data.get("bracket_declared") and not _text(work.get("bracket_expires_at")):
            conn.execute(
                "UPDATE works SET bracket_expires_at = ? WHERE id = ?",
                (store.now(time.time() + BRACKET_HOURS * 3600), work_id))
        # **已清的舊路徑**（逐筆驗過才落表）→ 併進既有的清單。
        claims = data.get("legacy_paths_deleted")
        if claims:
            records = legacy_deleted_of(work)
            known = {_normalize_legacy_path(item.get("path"))
                     for item in records if isinstance(item, dict)}
            for item in claims:
                key = _normalize_legacy_path(item.get("path"))
                if key and key in known:
                    continue
                records.append(item)
                known.add(key)
            conn.execute(
                "UPDATE works SET legacy_paths_deleted = ?, updated_at = ? WHERE id = ?",
                (json.dumps(records, ensure_ascii=False), store.now(), work_id))

    elif stage == VERIFY:
        round_no = current_round(work)
        code = project.current_code(conn)
        # **10.9.6：修補指紋由引擎算**（同一輪每一列同一個值）。
        fingerprint = _text(data.get("patch_fingerprint"))
        for item in data.get("results", []):
            ev = item.get("evidence") or {}
            evidence_id = ev.get("id") or None
            conn.execute(
                store.SQL_RESULT_UPSERT,
                (work_id, item["id"], round_no, item["status"], item["reason"],
                 evidence_id, code, store.now()))
            if fingerprint:
                conn.execute(
                    "UPDATE results SET patch_fingerprint = ?"
                    " WHERE work_id = ? AND check_id = ? AND round = ?",
                    (fingerprint, work_id, item["id"], round_no))

    elif stage == ADJUDICATE:
        if data.get("action") == "close":
            conn.execute(store.SQL_WORK_SET_VERDICT,
                         (compute_verdict(conn, work_id), store.now(), work_id))
            # **結案時把可重用的經驗寫進 WI 表**（2026-11-26 使用者裁決）。
            # 沒有就完全不寫——不製造噪音是這張表能被信任的前提。
            store_instructions(conn, work_id, data.get("instructions") or [])
            # **10.6b：裁決分支自動記一列**（結案這一邊）。
            log_auto_decision(conn, work, stage, "裁決：結案",
                              "這一棒驗收通過，裁決結案（理由：%s）"
                              % (_text(data.get("close_reason")) or "未寫理由"))
        else:
            # **寫 payload 的值**（不是讀 work 裡的舊值）。
            # 原本是 `(_text(work.get("rework_reason")) or None, work.get("rework_type"), ...)`
            # ——回讀自己舊的（永遠是 None）→ PLANNER 填的退回原因根本沒進正本，
            # THINKER 收到 rework_design 時看不到「為什麼被退回」。
            conn.execute(
                "UPDATE works SET rework_reason = ?, rework_type = ?, updated_at = ?"
                " WHERE id = ?",
                (_text(data.get("rework_reason")) or None,
                 _text(data.get("rework_type")) or None,
                 store.now(), work_id))
            # **10.6b：裁決分支自動記一列**（退回重工這一邊）。
            log_auto_decision(conn, work, stage, "裁決：退回重工",
                              "這一棒驗收沒過，退回重工（%s；理由：%s）"
                              % (_text(data.get("rework_type")) or "未寫類型",
                                 _text(data.get("rework_reason")) or "未寫理由"))


# ---------------------------------------------------------------- 門檻比較

#: 門檻比較用的**封閉文法**。
#:
#: 規格第 5 節：修改驗收方式時不得降低門檻。要判斷「有沒有被放寬」，
#: 門檻必須**可解析**——這裡把它拆成一組可比較的「要求條款」。
#: **拆不動就當作無法判定 → 擋**（寧可擋，不可放水）。
#:
#: 用意：不再靠一份會漏字的「放寬字樣清單」判斷。
#: `at least 95% or manual override`、`at least 95% is optional`、
#: `at least 95% best effort` 都不符合任何一條款 → 全部擋下；
#: 沒見過的寫法同樣擋（因為它一樣解析不出條款）。

#: 數字門檻的下限詞（決定鬆緊方向）。
_THRESHOLD_MIN_PREFIXES = ("at least", "no less than", "at minimum", "minimum",
                           "至少", "最少", "≥", ">=")
#: 數字門檻後面只准接這些收尾（都屬於**加嚴**或同義）。
_THRESHOLD_SUFFIXES = ("必須附證據", "需附證據", "附證據", "with evidence",
                       "附測試紀錄", "with test record", "以上", "覆蓋率", "通過率")
#: 通用要求：本身即強制（後面接什麼都不會讓它變鬆）。
_THRESHOLD_UNIVERSALS = ("must not ", "must ", "every ", "each ", "all ", "no ",
                         "不得", "不可", "禁止", "必須", "全數", "全部",
                         "每個", "每條", "所有", "一律", "均需")
#: 放行字樣：出現就代表「門檻可以不走原來那條路」。
#: 「例外」要避開「無例外」「不例外」——那是**收緊**不是放寬（實測門檻寫法
#: 「逐列 CSV 核對無例外」被誤判成放寬，整批卡在 rework_acceptance_design）。
_THRESHOLD_LOOSENERS = (r"\bor\b", "或", r"optional", "可選", r"不必", "豁免", "覆寫",
                        r"override", r"waiv", r"exempt", r"best effort", "盡力",
                        "酌情", "視情況", "非強制", "不要求", r"permit", "允許",
                        "可略過", r"\bexcept\b", r"\bunless\b", r"\bif\b",
                        "除外", r"(?<!不)(?<!無)例外", "除非")

#: 一條數字門檻的文法：〔下限詞〕數字〔單位〕〔收尾〕。**後面不准有多餘的字。**
_THRESHOLD_NUMBER_RE = re.compile(
    r"^(?:(?P<min>at least|no less than|at minimum|minimum|至少|最少|≥|>=)\s*)?"
    r"(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>%|percent|percentage|案例|個|次|項|cases?|tests?)?$",
    re.IGNORECASE)


def _threshold_has_loosener(text: str) -> bool:
    """這段文字裡有沒有「可以不走原路」的放行字樣。"""
    lowered = text.lower()
    for pattern in _THRESHOLD_LOOSENERS:
        if re.search(pattern, lowered):
            return True
    return False


def _strip_threshold_suffix(text: str) -> Tuple[str, bool]:
    """去掉允許的收尾（證據要求、「以上」之類）。回傳 (剩下的, 是否帶「以上」)。"""
    body = text
    at_least = False
    for _ in range(2):
        lowered = body.lower()
        for suffix in sorted(_THRESHOLD_SUFFIXES, key=len, reverse=True):
            if suffix and lowered.endswith(suffix):
                body = body[:-len(suffix)].strip()
                if suffix == "以上":
                    at_least = True
                break
        else:
            break
    return body, at_least


def _parse_threshold_clause(clause: str) -> Optional[Dict[str, Any]]:
    """把一條門檻條款解析成可比較的結構；解析不了回 None（= 無法判定）。"""
    text = " ".join(clause.split())
    if not text:
        return None
    if _threshold_has_loosener(text):
        return None
    body, at_least = _strip_threshold_suffix(text)
    if not body:
        return None
    lowered = body.lower()
    for marker in _THRESHOLD_UNIVERSALS:
        if lowered.startswith(marker):
            return {"kind": "universal", "text": text}
    match = _THRESHOLD_NUMBER_RE.match(body)
    if match is None:
        return None
    unit = (match.group("unit") or "").lower()
    # 裸百分比門檻語意上就是下限（`95%`＝至少 95%），要跟 `95% 以上` 同義。
    inherently_min = unit in ("%", "percent", "percentage")
    return {"kind": "number",
            "value": float(match.group("value")),
            "unit": unit,
            "min": bool(match.group("min")) or at_least or inherently_min,
            "text": text}


def _threshold_clauses(text: str) -> Optional[List[Dict[str, Any]]]:
    """把門檻拆成一組可判定的條款；拆不動回 None。

    **只按「而且」切，不按「或」切**——「二選一」不是單一要求，
    留在同一條裡就會因為解析不出條款而被擋下。

    **分隔符要涵蓋中文寫法**：`；`／`;`／`，`／`、`／`, 都切。
    （實測：角色用 `;` 或 `，` 串多條要求，引擎沒切 → 整條解析失敗 → 誤判門檻被降低。）
    """
    parts = re.split(r"(?<![A-Za-z])\band\b(?![A-Za-z])|且|並且|以及|[、,，；;]",
                     text, flags=re.IGNORECASE)
    clauses: List[Dict[str, Any]] = []
    for part in parts:
        parsed = _parse_threshold_clause(part)
        if parsed is None:
            return None
        clauses.append(parsed)
    return clauses or None


def _clause_covered(clause: Dict[str, Any],
                    new_clauses: List[Dict[str, Any]]) -> bool:
    """新門檻有沒有涵蓋這一條舊條款（而且沒有變鬆）。"""
    if clause["kind"] == "universal":
        return any(c["kind"] == "universal" for c in new_clauses)
    for candidate in new_clauses:
        if candidate["kind"] != "number":
            continue
        if candidate["unit"] != clause["unit"] or candidate["min"] != clause["min"]:
            continue
        if candidate["value"] >= clause["value"]:
            return True
    return False


def _threshold_split_clauses(text: str) -> List[str]:
    """把門檻依分隔符切成條款（**不判斷語意**）。"""
    parts = re.split(r"(?<![A-Za-z])\band\b(?![A-Za-z])|且|並且|以及|[、,，；;]",
                     text, flags=re.IGNORECASE)
    return [p for p in (" ".join(x.split()) for x in parts) if p]


#: 百分比數字（用來擋「100% → 100%…80%」這種藏在文字裡的放寬）。
_THRESHOLD_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def _threshold_clause_text_covers(old_clause: str, new_clause: str) -> bool:
    """敘述型條款的涵蓋判定：**新條款保留舊條款原文**＝只加嚴。

    - 舊條款原文（去空白）必須出現在新條款裡 → 舊要求還在；
    - 舊條款有百分比時，新條款**不得出現更小的百分比**
      （擋「100% 卡片五欄齊全」→「100% 卡片五欄齊全率 80%」）。
    """
    old_core = re.sub(r"\s+", "", old_clause)
    new_core = re.sub(r"\s+", "", new_clause)
    if not old_core:
        return True
    if old_core not in new_core:
        return False
    old_percents = [float(m.group(1)) for m in _THRESHOLD_PERCENT_RE.finditer(old_clause)]
    if old_percents:
        ceiling = max(old_percents)
        new_percents = [float(m.group(1)) for m in _THRESHOLD_PERCENT_RE.finditer(new_clause)]
        if any(p < ceiling for p in new_percents):
            return False
    return True


def _threshold_text_contains(old_text: str, new_text: str) -> bool:
    """敘述型門檻（拆不成可判定條款）的判定。

    **為什麼需要這條**：敘述型中文門檻（「平衡等式成立」「矛盾=0 且 未確認=0」）
    拆不成可比較的數字條款 → 舊邏輯一律判「門檻被降低」→ 角色**加嚴也過不了**
    （實測 2026-11-24 目錄拆產品圖3：13 次退件，最後只能把門檻改回原樣，
    等於加嚴白做）。

    規則（保守）：
    - 舊門檻的**每一條**都必須被新門檻的某一條涵蓋（文字保留判定）；
    - 新門檻**不得出現放行字樣**（或／可選／豁免…）→ 那不是加嚴，是放寬；
    - 其餘情況（舊條款不見了）→ 擋。
    """
    if _threshold_has_loosener(new_text):
        return False
    old_clauses = _threshold_split_clauses(old_text)
    new_clauses = _threshold_split_clauses(new_text)
    for old_clause in old_clauses:
        if not any(_threshold_clause_text_covers(old_clause, c) for c in new_clauses):
            return False
    return True


#: 門檻修訂的三種判定結果。
THRESHOLD_UNCHANGED = "unchanged"           # 沒改
THRESHOLD_EQUAL_OR_STRICTER = "equal_or_stricter"  # 數值等值或更嚴（只加嚴）
THRESHOLD_LOWERED = "lowered"               # 真正放寬（要擋）


def _numeric_clause_covered(clause: Dict[str, Any],
                            new_clauses: List[Dict[str, Any]]) -> bool:
    """新門檻有沒有涵蓋這一條舊的**數值**條款（而且沒有變鬆）。

    與 `_clause_covered` 的差別只有一處：**方向旗標不同但更嚴的那個方向算涵蓋**。
    舊門檻「至少 10 筆」→ 新門檻「10 筆」（同值）＝**更嚴**（本來要恰好 10 筆），
    不該被當成放寬而退件——這是 2026-12-17 引擎改善建議第 2 條要的「兩層判定」。
    反過來，舊門檻「10 筆」→ 新門檻「至少 10 筆」＝**變鬆** → 不算涵蓋。
    """
    for candidate in new_clauses:
        if candidate["kind"] != "number":
            continue
        if candidate["unit"] != clause["unit"]:
            continue
        if candidate["min"] == clause["min"]:
            if candidate["value"] >= clause["value"]:
                return True
            continue
        # **方向不同**：只有「舊是下限、新是恰好（或以上）」算更嚴。
        if clause["min"] and not candidate["min"] \
                and candidate["value"] >= clause["value"]:
            return True
    return False


def threshold_revision_verdict(old: Any, new: Any) -> str:
    """門檻修訂的**三態**判定（2026-12-17 引擎改善建議第 2 條）。

    - `unchanged`：舊門檻為空，或文字一模一樣 → 沒有可判的改動。
    - `equal_or_stricter`：數值等值或更嚴 → **只記警告，不退件**。
    - `lowered`：真正放寬（數字變小／方向變鬆／通用要求消失／出現放行字樣）
      → 照舊退件（規格第 5 節：門檻不得降低）。

    **為什麼要拆兩層**：舊版只有「有沒有被放寬」一個布林值，
    「至少 10 筆」改成「10 筆」這種**加嚴**的改寫會被判成放寬而退件，
    角色只能把門檻改回原樣（等於加嚴白做，live 實測退件 13 次）。
    現在把「數值等值或更嚴」獨立出來：**只記警告**（寫日誌），
    只有真正放寬才退回。
    """
    old_text = _text(old)
    new_text = _text(new)
    if not old_text:
        return THRESHOLD_UNCHANGED
    if old_text == new_text:
        return THRESHOLD_UNCHANGED
    # **放行字樣一律算放寬**（`或`／`可選`／`豁免`…）——寧可擋，不可放水。
    if _threshold_has_loosener(new_text):
        return THRESHOLD_LOWERED
    old_clauses = _threshold_clauses(old_text)
    new_clauses = _threshold_clauses(new_text)
    if old_clauses is not None and new_clauses is not None:
        for clause in old_clauses:
            if clause["kind"] == "universal":
                if not any(c["kind"] == "universal" for c in new_clauses):
                    return THRESHOLD_LOWERED
                continue
            if not _numeric_clause_covered(clause, new_clauses):
                return THRESHOLD_LOWERED
        return THRESHOLD_EQUAL_OR_STRICTER
    # **敘述型門檻**（拆不成條款）→ 文字涵蓋判定（保守：涵蓋不住就算放寬）。
    if _threshold_text_contains(old_text, new_text):
        return THRESHOLD_EQUAL_OR_STRICTER
    return THRESHOLD_LOWERED


def _threshold_not_lowered(old: Any, new: Any) -> bool:
    """門檻有沒有被放寬（**只問「真正放寬了沒有」**）。

    規則（規格第 5 節：修改驗收方式時不得降低門檻）：
    - 舊門檻是數字、新門檻是數字 → 新值必須 ≥ 舊值。
    - 兩邊都拆得出**可判定的要求條款** → 新門檻必須涵蓋舊門檻的每一條
      （數字不得更小、通用要求不得消失）。
    - **拆不出條款**（敘述型中文門檻）→ 改用文字判定：新門檻保留舊門檻原文
      且沒有放行字樣＝只加嚴 → 放行；否則擋。
      `at least 95% or manual override`、`at least 95% is optional` 這類寫法
      含放行字樣 → 擋（寧可擋，不可放水）。
    - 舊門檻為空 → 視為沒有門檻，不擋。

    **三態的細節在 `threshold_revision_verdict()`**——
    「等值或更嚴」與「真正放寬」在這裡是同一件事（都不擋），
    但守衛要分兩層時用那個。
    """
    return threshold_revision_verdict(old, new) != THRESHOLD_LOWERED


# ---------------------------------------------------------------- 轉移

def next_state_for(conn: sqlite3.Connection, work: Dict[str, Any],
                   stage: str, data: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
    """算出套用之後的下一個狀態。回傳 (state, 額外的工單欄位更新)。"""
    if stage == ADJUDICATE:
        action = data.get("action")
        if action == "close":
            if not can_transition(ADJUDICATE, CLOSED):
                return None, {}
            return CLOSED, {}
        if action == "rework":
            if not can_transition(ADJUDICATE, REWORK_DESIGN):
                return None, {}
            return REWORK_DESIGN, {"rework_count": int(work.get("rework_count") or 0) + 1}
        # review
        # **review 的退回目標（設計／驗收方式設計）不在 `WORK_TRANSITIONS` 裡**——
        # 那是「重新檢討」這條路，不是表上的轉移；拿表去擋它會擋掉既有行為。
        remedy = _text(data.get("remedy")).lower()
        diagnosis = _text(data.get("diagnosis")).lower()
        if remedy == REMEDY_HALT:
            return None, {"awaiting_human": 1, "awaiting_reason": "rework_limit"}
        if diagnosis == "solution":
            return SOLUTION_REWORK_TARGET, {
                "revision_count": int(work.get("revision_count") or 0) + 1,
                "rework_count": 0,
            }
        # acceptance / scope → 回到驗收方式設計
        return ACCEPTANCE_REWORK_TARGET, {
            "revision_count": int(work.get("revision_count") or 0) + 1,
            "rework_count": 0,
        }
    target = WORK_STATES.get(stage, {}).get("next")
    # **轉移判定改呼叫 `can_transition`**（10.5b）：不合法就不推進
    # （回空目標＝工單停在原狀態，**不改既有合法轉移的行為**）。
    if target and not can_transition(stage, target):
        return None, {}
    return target, {}


def record_handoff(conn: sqlite3.Connection, work_id: str, from_state: str,
                   to_state: str, from_role: str, to_role: str,
                   handoff: Dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO handoffs(work_id, from_state, to_state, from_role, to_role, payload,"
        " created_at) VALUES (?,?,?,?,?,?,?)",
        (work_id, from_state, to_state, from_role, to_role,
         json.dumps(handoff, ensure_ascii=False), store.now()))


# ---------------------------------------------------------------- 提示詞素材

def stage_contract(stage: str) -> Dict[str, Any]:
    """交件契約（提示詞的唯一來源）。

    **包含欄位規格與交接檔**——派工提示詞要靠它把「這一棒要交什麼、每個欄位長什麼樣」
    講清楚。實測：只給欄位名稱，agent 交不出來，整批提交被守衛退回。
    """
    state = WORK_STATES.get(stage)
    if state is None:
        return {}
    handoff_required = bool(state.get("handoff_required"))
    return {
        "stage": stage,
        "title": state["title"],
        "role": state["role"],
        "required": list(state["required"]),
        "next": state["next"],
        "field_specs": STAGE_FIELD_SPECS.get(stage, {}),
        "handoff_required": handoff_required,
        "handoff_fields": list(HANDOFF_FIELDS) if handoff_required else [],
        # 「這幾欄不是全部都要給」的說明（ISSUE 早就有，工單側補齊）——
        # 沒有它，agent 會以為六欄全都要填實值。
        "required_note": state.get("required_note", ""),
    }


def issue_stage_contract(state: str) -> Dict[str, Any]:
    """ISSUE 某一棒的交件契約（跟 `stage_contract` 同一個形狀）。

    **守衛與檔案層共用這一份**：`engine._check_issue_stage` 看的就是
    `ISSUE_STATES[state]["required"]` 與 `ISSUE_FIELD_SPECS`——
    提示詞／ISSUE 檔案若寫另一份，角色照著交就會被退件。
    """
    spec = ISSUE_STATES.get(state)
    if spec is None:
        return {}
    return {
        "stage": state,
        "title": spec["title"],
        "role": spec.get("role"),
        "required": list(spec.get("required") or []),
        "next": spec.get("next"),
        "field_specs": ISSUE_FIELD_SPECS.get(state, {}),
        "handoff_required": False,
        "handoff_fields": [],
        "required_note": spec.get("required_note", ""),
    }


def check_post_close_answers(answers: Any, evidence_ids: List[str]
                             ) -> List[str]:
    """**結案後復盤交件的守衛**（2026-12-31 完整規劃 6.3a、7.3a、7.3b）。

    **兩條規則**：

    1. **每條建議都要引用證據編號**（`evidence_refs` 至少一筆）。
       引用不存在的編號 → 退件。例外：**使用者原話直接提出的建議**
       免引用，但 `evidence_refs` **必須填 `["user"]`** 且 `user_words` 有內容
       ——「免引用」是免掉**指向證據編號**，不是免掉整個欄位
       （免掉整個欄位就分不出「這條有證據」與「這條沒證據」）。
    2. **空答案要分得出「使用者明確不要」與「沒問」**：
       某類沒有建議又沒宣告不要 → 退件 `post_close.declined_undeclared`。
       `declined` 的元素只能是那三個合法值，寫別的也是退件。

    回傳缺口代碼清單（空清單＝通過）。
    """
    gaps: List[str] = []
    payload = answers if isinstance(answers, dict) else {}
    valid_ids = set(evidence_ids or [])

    def _check_refs(item: Dict[str, Any], label: str) -> None:
        refs_raw = item.get("evidence_refs")
        refs = [str(x).strip() for x in (refs_raw if isinstance(refs_raw, list) else [])
                if str(x).strip()]
        words = _text(item.get("user_words"))
        if not refs:
            # **原話直接提出的也必須明示來源**——填 `["user"]`。
            gaps.append(GAP_POST_CLOSE_EVIDENCE_REF_MISSING)
            return
        if refs == ["user"]:
            if not words:
                gaps.append(GAP_POST_CLOSE_EVIDENCE_REF_MISSING)
            return
        gaps.extend(GAP_POST_CLOSE_EVIDENCE_REF_MISSING for ref in refs if ref not in valid_ids)

    for key in (PCR_MCP, PCR_SKILL):
        items = payload.get(key)
        if isinstance(items, dict):
            items = [items]
        for item in (items if isinstance(items, list) else []):
            if isinstance(item, dict):
                _check_refs(item, key)

    new_skill = payload.get(PCR_NEW_SKILL)
    if isinstance(new_skill, dict):
        new_skill = [new_skill]
    for item in (new_skill if isinstance(new_skill, list) else []):
        if isinstance(item, dict):
            _check_refs(item, PCR_NEW_SKILL)

    # **空答案區分**：某類沒建議，必須在 `declined` 裡宣告使用者說不要。
    declined_raw = payload.get("declined")
    declined = [str(x).strip() for x in (declined_raw if isinstance(declined_raw, list)
                                         else []) if str(x).strip()]
    gaps.extend(GAP_POST_CLOSE_DECLINED_UNDECLARED for name in declined if name not in PCR_ANSWERS)
    for key in PCR_ANSWERS:
        items = payload.get(key)
        if isinstance(items, dict):
            items = [items]
        has_items = bool(isinstance(items, list) and items)
        if not has_items and key not in declined:
            gaps.append(GAP_POST_CLOSE_DECLINED_UNDECLARED)
    return sorted(set(gaps))


def explain_post_close_gaps(answers: Any, evidence_ids: List[str]) -> List[Dict[str, str]]:
    """**逐條指名**：哪條建議、哪個編號不存在（6.3a 的說明要求）。

    回傳一串 `{field, problem, standard, example}`——
    與既有退件說明同一個形狀（見 `explain_form`）。
    """
    details: List[Dict[str, str]] = []
    payload = answers if isinstance(answers, dict) else {}
    valid_ids = set(evidence_ids or [])

    def _describe(key: str, index: int, item: Dict[str, Any]) -> None:
        refs_raw = item.get("evidence_refs")
        refs = [str(x).strip() for x in (refs_raw if isinstance(refs_raw, list) else [])
                if str(x).strip()]
        words = _text(item.get("user_words"))
        label = "%s[%d]" % (key, index)
        if not refs:
            details.append({
                "field": label,
                "problem": "這條建議沒有 evidence_refs（引用證據編號）。",
                "standard": "每條建議都要帶證據編號（例如 [\"E1\"]）；"
                            "使用者原話直接提出的填 [\"user\"] 並附 user_words。",
                "example": '{"suggestion": "…", "evidence_refs": ["E1"],'
                           ' "user_words": "使用者原話"}',
            })
            return
        unknown = [ref for ref in refs if ref != "user" and ref not in valid_ids]
        if unknown:
            details.append({
                "field": label,
                "problem": "引用了不存在的證據編號：%s。" % "、".join(unknown),
                "standard": "evidence_refs 的每個編號都要是本輪證據包裡存在的編號。",
                "example": '{"evidence_refs": ["E1", "E4"]}',
            })
        if refs == ["user"] and not words:
            details.append({
                "field": label,
                "problem": "填了 [\"user\"] 卻沒有 user_words（使用者的原話）。",
                "standard": "來源是使用者時要附上使用者對這條的原話。",
                "example": '{"evidence_refs": ["user"], "user_words": "同意"}',
            })

    for key in (PCR_MCP, PCR_SKILL):
        items = payload.get(key)
        if isinstance(items, dict):
            items = [items]
        for index, item in enumerate(items if isinstance(items, list) else []):
            if isinstance(item, dict):
                _describe(key, index, item)

    new_skill = payload.get(PCR_NEW_SKILL)
    if isinstance(new_skill, dict):
        new_skill = [new_skill]
    for index, item in enumerate(new_skill if isinstance(new_skill, list) else []):
        if isinstance(item, dict):
            _describe(PCR_NEW_SKILL, index, item)

    declined_raw = payload.get("declined")
    declined = [str(x).strip() for x in (declined_raw if isinstance(declined_raw, list)
                                         else []) if str(x).strip()]
    details.extend({
                "field": "declined",
                "problem": "declined 裡有不合法的值：%s。" % name,
                "standard": "只能填 %s。" % "／".join(PCR_ANSWERS),
                "example": '["mcp_improvements", "new_skill"]',
            } for name in declined if name not in PCR_ANSWERS)
    for key in PCR_ANSWERS:
        items = payload.get(key)
        if isinstance(items, dict):
            items = [items]
        has_items = bool(isinstance(items, list) and items)
        if not has_items and key not in declined:
            details.append({
                "field": "declined",
                "problem": "%s 沒有建議，也沒宣告使用者說不要。" % key,
                "standard": "沒有建議的類別必須在 declined 裡列出"
                            "（分得出「使用者明確不要」與「沒問」）。",
                "example": '["mcp_improvements", "skill_improvements", "new_skill"]',
            })
    return details


def last_rejection(conn: sqlite3.Connection, kind: str,
                   target_id: str) -> Dict[str, Any]:
    """最近一次退件（退件之後還沒重交並通過的）——**結構化**。

    **為什麼要這一段**：角色讀不到上一輪的對話，退件又不會進它的畫面——
    沒有這段，它會以為自己還沒交過，然後交出同樣的東西。

    **提示詞與 `fbflow_read` 共用這一份**（同一件事不要兩套說法）。
    沒有退件就回空 dict。
    """
    column = "work_id" if kind == "work" else "issue_id"
    row = conn.execute(
        "SELECT id, stage, gaps FROM submissions"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        " WHERE %s = ? AND status = 'rejected' ORDER BY id DESC LIMIT 1" % column,
        (target_id,)).fetchone()
    if row is None:
        return {}
    later = conn.execute(
        "SELECT COUNT(*) AS n FROM submissions WHERE %s = ? AND status = 'applied'"  # noqa: S608  # 理由：SQL 裡的表名／欄位名是程式內部常數；資料值一律用參數佔位，不是外部輸入
        " AND id > ?" % column, (target_id, row["id"])).fetchone()["n"]
    if later:
        return {}   # 退件之後已經重交並通過 → 不用再提
    try:
        gaps = json.loads(row["gaps"] or "[]")
    except (TypeError, ValueError):
        gaps = []
    detail = ""
    gap_details: List[Dict[str, Any]] = []
    decision = conn.execute(
        "SELECT detail FROM decisions WHERE submission_id = ? AND action = 'rejected'"
        " ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
    if decision is not None:
        try:
            payload = json.loads(decision["detail"] or "{}") or {}
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict):
            detail = payload.get("error", "")
            raw_details = payload.get("gap_details") or []
            if isinstance(raw_details, list):
                gap_details = [d for d in raw_details if isinstance(d, dict)]
    return {"submission_id": row["id"], "stage": row["stage"],
            "gaps": gaps, "error": detail, "gap_details": gap_details}


# ---------------------------------------------------------------- 只追加決策紀錄（10.6）
#
# **只追加是硬規則**：寫錯了不准改、不准刪，補一列新的取代舊列，舊列留著。
# 資料庫層有兩個觸發器擋著（`store.py` 的 `execution_log_no_update`／
# `execution_log_no_delete`），引擎層**只有這一個寫入入口**
# （`append_execution_log`）——沒有更新、沒有刪除的函式、沒有後門。
#
# **這張表是證據，不是狀態正本**：工單狀態仍以 `works` 表為準。

#: **本輪執行標記**存在 `settings` 的哪個鍵（規格 10.6a）。
LOG_RUN_MARKER_KEY = "execution_run_marker"

#: **起始標記列**的固定形狀（規格 10.6a 寫死，不要發明別的值）。
LOG_STAGE_RUN_START = "run_start"
LOG_START_DECISION = "本輪執行開始"
#: 起始列的 `reason`：**新專案代碼**（輪次換了）或**標記遺失**（標記不見了）。
LOG_START_REASON_NEW_CODE = "新專案代碼"
LOG_START_REASON_MARKER_LOST = "標記遺失"

#: **審查列**的固定形狀（規格 10.6d）。
LOG_STAGE_REVIEW = "review"
LOG_REVIEW_DECISION_PREFIX = "跨模型審查："
#: 「無需注意」**只有這四個字**才算（多一個字少一個字都不算）。
LOG_REVIEW_NO_ATTENTION = "無需注意"
LOG_REVIEW_PASS = "pass"  # noqa: S105  # 理由：這是審查列的狀態字串，不是密碼
LOG_REVIEW_ATTENTION = "attention"
#: 目前模型名在 `settings` 的哪個鍵——**該鍵不存在時跳過**「同一模型自審」那一判。
LOG_CURRENT_MODEL_KEY = "current_model"

#: **對帳補記列**的固定形狀（規格 10.6c）。
LOG_STAGE_RECONCILIATION = "reconciliation"
LOG_RECONCILIATION_OUTCOME = "backfilled"
#: 補記的 `reason` 必須寫上這四個字（外加原決定時間）。
LOG_RECONCILIATION_REASON_MARK = "結案對帳補記"

#: **岔路決定列**＝`stage` 不是這三個的列（其餘都要證據指標與理由）。
LOG_SPECIAL_STAGES = (LOG_STAGE_RUN_START, LOG_STAGE_REVIEW, LOG_STAGE_RECONCILIATION)

#: 交件時 `log_reconciliation` 每筆的 `status` 三選一（規格 10.6c）。
LOG_RECONCILIATION_STATUSES = ("logged", "backfilled", "not_a_decision")

#: 對帳清單帶進提示詞時，**最多帶幾列本輪紀錄**（超過就帶最近的並註明截斷）。
LOG_PROMPT_ROW_LIMIT = 100


def execution_log_project_root(conn: sqlite3.Connection) -> str:
    """這條連線的**專案根**（`store.connect` 記在連線上）。"""
    return store.project_root_of(conn)


def current_execution_marker(conn: sqlite3.Connection) -> str:
    """**本輪執行標記**（沒有就空字串）。"""
    return store.get_setting(conn, LOG_RUN_MARKER_KEY, "")


def _log_safe_path(project_root: str, rel: str) -> Optional[str]:
    """把相對路徑接在專案根底下。

    **絕對路徑或含上層目錄符號 → None**（規格 10.6b：路徑安全規則）。
    """
    text = str(rel or "").strip().replace("\\", "/")
    if not text or text.startswith("/"):
        return None
    if re.match(r"^[A-Za-z]:", text):
        return None            # Windows 的絕對路徑（磁碟代號開頭）
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return os.path.join(project_root, *parts)


def _log_file_lines(path: str) -> int:
    """這個檔案有幾行（讀不到 → 0）。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return 0
    if not data:
        return 0
    count = data.count(b"\n")
    if not data.endswith(b"\n"):
        count += 1
    return count


def _log_git_dir(project_root: str) -> str:
    """這個專案是不是**版本庫**（回 .git 目錄；不是 → 空字串）。"""
    if not project_root or not os.path.isdir(project_root):
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", project_root, "rev-parse", "--git-dir"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace").strip()


def _log_commit_exists(project_root: str, sha: str) -> bool:
    """**這個提交真的存在嗎**（`git cat-file -e`）。"""
    try:
        proc = subprocess.run(
            ["git", "-C", project_root, "cat-file", "-e", sha],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _log_head_commit(project_root: str) -> str:
    """目前 HEAD 的提交編號（不是版本庫 → 空字串）。"""
    if not _log_git_dir(project_root):
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", project_root, "rev-parse", "HEAD"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace").strip()


def execution_log_evidence_problem(project_root: str, evidence_ref: str) -> str:
    """**證據指標解不開的原因**（空字串＝解得開）。

    三種格式（規格 10.6b 寫死，其他一律不收）：
    1. `commit:<提交編號>`——7 到 40 個十六進位字元；版本庫要**實查**。
    2. `file:<相對路徑>:<行號>`——檔案存在、行號是正整數且不超過總行數。
    3. `artifact:<相對路徑>`——檔案存在且大小大於零。
    """
    ref = str(evidence_ref or "").strip()
    if not ref:
        return "證據指標是空的"
    if ref.startswith("commit:"):
        sha = ref[len("commit:"):].strip()
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
            return ("commit:%s 不是合法的提交編號"
                    "（要 7 到 40 個十六進位字元）" % sha)
        if not _log_git_dir(project_root):
            # **不是版本庫 → 只驗格式**（引擎會在 outcome 註明「提交未驗證（非版本庫）」）。
            return ""
        if not _log_commit_exists(project_root, sha):
            return "commit:%s 查不到這個提交（git cat-file -e 失敗）" % sha
        return ""
    if ref.startswith("file:"):
        rest = ref[len("file:"):]
        if ":" not in rest:
            return "file: 指標要寫成「file:<相對路徑>:<行號>」"
        path_text, line_text = rest.rsplit(":", 1)
        full = _log_safe_path(project_root, path_text)
        if full is None:
            return ("file:%s 的路徑不合法——要相對路徑，"
                    "不准絕對路徑、不准有上層目錄符號" % path_text)
        if not line_text.isdigit() or int(line_text) <= 0:
            return "file:%s:%s 的行號不是正整數" % (path_text, line_text)
        if not os.path.isfile(full):
            return "file:%s 找不到這個檔案" % path_text
        lines = _log_file_lines(full)
        if int(line_text) > lines:
            return ("file:%s:%s 超出檔案總行數（這個檔案只有 %d 行）"
                    % (path_text, line_text, lines))
        return ""
    if ref.startswith("artifact:"):
        path_text = ref[len("artifact:"):].strip()
        full = _log_safe_path(project_root, path_text)
        if full is None:
            return ("artifact:%s 的路徑不合法——要相對路徑，"
                    "不准絕對路徑、不准有上層目錄符號" % path_text)
        if not os.path.isfile(full):
            return "artifact:%s 找不到這個檔案" % path_text
        if os.path.getsize(full) <= 0:
            return "artifact:%s 是空檔案（大小要大於零）" % path_text
        return ""
    return ("證據指標「%s」格式不對——只能用 commit:<提交編號>、"
            "file:<相對路徑>:<行號>、artifact:<相對路徑> 三種" % ref)


def _execution_log_check(conn: sqlite3.Connection, project_root: str,
                         payload: Dict[str, Any]) -> List[Tuple[str, str]]:
    """**這一列能不能寫**——回傳 `[(缺口代碼, 人看得懂的說明)]`（空＝可以寫）。"""
    data = payload if isinstance(payload, dict) else {}
    stage = str(data.get("stage") or "").strip()
    reason = str(data.get("reason") or "").strip()
    evidence_ref = str(data.get("evidence_ref") or "").strip()
    problems: List[Tuple[str, str]] = []

    if stage not in LOG_SPECIAL_STAGES:
        # **岔路決定列**：證據指標與理由都是必填。
        if not evidence_ref:
            problems.append((GAP_LOG_EVIDENCE_UNRESOLVABLE,
                             "這一列是岔路決定（stage=%s），缺 evidence_ref"
                             % (stage or "（未標）")))
        if not reason:
            problems.append((GAP_LOG_EVIDENCE_UNRESOLVABLE,
                             "這一列是岔路決定（stage=%s），缺 reason（為什麼這樣選）"
                             % (stage or "（未標）")))

    if evidence_ref:
        problem = execution_log_evidence_problem(project_root, evidence_ref)
        if problem:
            problems.append((GAP_LOG_EVIDENCE_UNRESOLVABLE, problem))

    supersedes_id = data.get("supersedes_id")
    if supersedes_id not in (None, ""):
        try:
            target_id = int(supersedes_id)
        except (TypeError, ValueError):
            target_id = 0
        row = conn.execute(
            "SELECT id, run_marker, stage FROM execution_log WHERE id = ?",
            (target_id,)).fetchone()
        if row is None:
            problems.append((GAP_LOG_SUPERSEDE_UNKNOWN,
                             "supersedes_id=%s 指向的紀錄列不存在" % target_id))
        else:
            marker = str(data.get("run_marker") or "")
            if marker and str(row["run_marker"] or "") != marker:
                problems.append((GAP_LOG_SUPERSEDE_UNKNOWN,
                                 "supersedes_id=%s 屬於別輪（%s）——"
                                 "不准跨輪取代舊輪紀錄"
                                 % (target_id, row["run_marker"])))
            if str(row["stage"] or "") == LOG_STAGE_RUN_START:
                problems.append((GAP_LOG_SUPERSEDE_UNKNOWN,
                                 "supersedes_id=%s 指向本輪的起始標記列——"
                                 "起始列不可被取代" % target_id))
    return problems


def execution_log_gaps(conn: sqlite3.Connection, project_root: str,
                       payload: Dict[str, Any]) -> List[str]:
    """**這一列能不能寫**——回傳缺口代碼清單（空＝可以寫）。

    規格 10.6b：`append_execution_log` 寫入前先跑它，不過就整列拒寫。
    """
    codes: List[str] = []
    for code, _text in _execution_log_check(conn, project_root, payload):
        if code not in codes:
            codes.append(code)
    return codes


def _log_write_row(conn: sqlite3.Connection, marker: str, stage: str,
                   work_id: Optional[str], decision: str, reason: str,
                   evidence_ref: str, outcome: str,
                   supersedes_id: Optional[int]) -> int:
    """**寫一列**（`ts` 引擎自己填——交件不准帶時間）。"""
    cur = conn.execute(
        "INSERT INTO execution_log(ts, run_marker, stage, work_id, decision, reason,"
        " evidence_ref, outcome, supersedes_id) VALUES (?,?,?,?,?,?,?,?,?)",
        (store.now(), marker, stage or None, work_id or None, decision,
         reason or None, evidence_ref or None, outcome or None,
         None if supersedes_id in (None, "") else int(supersedes_id)))
    return int(cur.lastrowid)


def _log_has_start_row(conn: sqlite3.Connection, marker: str) -> bool:
    """本輪的**起始標記列**寫過了嗎。"""
    row = conn.execute(
        "SELECT id FROM execution_log WHERE run_marker = ? AND stage = ? LIMIT 1",
        (marker, LOG_STAGE_RUN_START)).fetchone()
    return row is not None


def ensure_execution_run(conn: sqlite3.Connection) -> str:
    """**確保本輪有起始標記列**——回傳本輪標記。

    規格 10.6a：每一輪執行開始時，引擎先寫一列起始標記，才准寫其他列。
    - 專案代碼變更或標記不存在 → 產生新標記 `<專案代碼>@<起始時間>` 並寫起始列。
    - 標記還在但起始列不見了 → 補回起始列（同一輪不重複寫）。
    """
    # **先看有沒有既有的專案代碼**——全新專案（第一次跑）算「新專案代碼」，
    # 已經有代碼卻不見標記才算「標記遺失」。
    previous_code = store.get_setting(conn, "project_code", "")
    code = project.current_code(conn)
    marker = current_execution_marker(conn)
    reason = ""
    if not marker:
        reason = (LOG_START_REASON_NEW_CODE if not previous_code
                  else LOG_START_REASON_MARKER_LOST)
    elif not marker.startswith(code + "@"):
        reason = LOG_START_REASON_NEW_CODE
    if reason:
        marker = "%s@%s" % (code, store.now())
        store.set_setting(conn, LOG_RUN_MARKER_KEY, marker)
        _log_write_row(conn, marker, LOG_STAGE_RUN_START, None, LOG_START_DECISION,
                       reason, "", "", None)
        return marker
    if not _log_has_start_row(conn, marker):
        _log_write_row(conn, marker, LOG_STAGE_RUN_START, None, LOG_START_DECISION,
                       LOG_START_REASON_MARKER_LOST, "", "", None)
    return marker


def append_execution_log(conn: sqlite3.Connection, stage: str, decision: str,
                         reason: str = "", evidence_ref: str = "",
                         work_id: Optional[str] = None, outcome: str = "",
                         supersedes_id: Optional[int] = None) -> int:
    """**全引擎唯一的紀錄寫入入口**——回傳新列的編號。

    規格 10.6a／10.6b：
    - `ts` 與 `run_marker` **引擎自己填**（交件不准帶時間、不准帶標記）。
    - 寫任何列之前先確保本輪起始標記列已寫（沒有就**自動補**）。
    - 寫入前先跑 `execution_log_gaps`；不過就**整列拒寫**並回缺口代碼
      （以 `ValueError` 帶出缺口代碼，與本專案其他守衛同一套）。
    """
    decision_text = str(decision or "").strip()
    if not decision_text:
        raise ValueError("decision 不能空白（一句話寫明決定了什麼）")
    stage_text = str(stage or "").strip()
    reason_text = str(reason or "").strip()
    evidence_text = str(evidence_ref or "").strip()
    work_text = str(work_id or "").strip() or None
    outcome_text = str(outcome or "").strip()
    supersedes: Optional[int] = None
    if supersedes_id not in (None, ""):
        supersedes = int(supersedes_id)

    # 1. 本輪標記（沒有就先補起始列——不要讓呼叫端自己記得）。
    marker = ensure_execution_run(conn)
    project_root = execution_log_project_root(conn)

    # 2. **非版本庫的提交要註明沒驗過**（不要假裝驗過）。
    if evidence_text.startswith("commit:") and not _log_git_dir(project_root):
        outcome_text = ("%s 提交未驗證（非版本庫）" % outcome_text).strip()

    payload: Dict[str, Any] = {
        "stage": stage_text, "decision": decision_text, "reason": reason_text,
        "evidence_ref": evidence_text, "work_id": work_text,
        "outcome": outcome_text, "supersedes_id": supersedes,
        "run_marker": marker,
    }
    # 3. 守衛：不過就**整列拒寫**。
    problems = _execution_log_check(conn, project_root, payload)
    if problems:
        raise ValueError("%s：%s" % (problems[0][0],
                                     "；".join(text for _code, text in problems)))

    # 4. 落表。
    return _log_write_row(conn, marker, stage_text, work_text, decision_text,
                          reason_text, evidence_text, outcome_text, supersedes)


def execution_log_review_problem(conn: sqlite3.Connection, reviewer_model: str,
                                 reason: str, outcome: str) -> str:
    """**審查列形狀對不對**——回傳問題說明（空字串＝可以寫）。

    規格 10.6d：
    - `decision` 固定「跨模型審查：<審查者模型名>」。
    - `reason` 寫需注意段落清單，或**恰好**等於「無需注意」四個字。
    - `outcome` 只能 `pass`／`attention`；reason 是「無需注意」→ 必須 pass；
      outcome 是 attention → reason 不准是「無需注意」。
    - 審查者模型名不准與 `settings` 鍵 `current_model` 相同
      （**該鍵不存在時跳過這一判**）。
    """
    model = str(reviewer_model or "").strip()
    reason_text = str(reason or "").strip()
    outcome_text = str(outcome or "").strip()
    if not model:
        return "審查列要寫審查者模型名（decision 固定「跨模型審查：<審查者模型名>」）"
    if not reason_text:
        return ("審查列的 reason 要寫需注意段落清單，"
                "或恰好「無需注意」四個字")
    if outcome_text not in (LOG_REVIEW_PASS, LOG_REVIEW_ATTENTION):
        return ("審查列的 outcome 只能是 pass（無需注意）或 attention（有需注意段落）")
    if outcome_text == LOG_REVIEW_PASS and reason_text != LOG_REVIEW_NO_ATTENTION:
        return ("outcome 是 pass 時，reason 必須**恰好**是「無需注意」四個字"
                "（多一個字少一個字都不算）")
    if outcome_text == LOG_REVIEW_ATTENTION and reason_text == LOG_REVIEW_NO_ATTENTION:
        return "outcome 是 attention 時，reason 不准是「無需注意」——要寫清楚哪一段要注意什麼"
    current_model = store.get_setting(conn, LOG_CURRENT_MODEL_KEY, "")
    if current_model and model == current_model:
        return ("審查者模型「%s」跟目前模型相同——不准自己審自己，"
                "要找另一個模型審" % model)
    return ""


def execution_log_rows(conn: sqlite3.Connection, project_code: str = "",
                       limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """**本輪未被取代的紀錄列**（由舊到新）。

    被取代的列**不刪**，但對帳與審查只看**未被取代**的列
    （同一列被取代多次時以最新一列為準）。

    `project_code` 給了 → 取**這一輪**（專案代碼）的紀錄；
    沒給 → 取**當前標記**那一輪。
    """
    rows = conn.execute(
        "SELECT id, ts, run_marker, stage, work_id, decision, reason, evidence_ref,"
        " outcome FROM execution_log ORDER BY id").fetchall()
    superseded = {int(row["supersedes_id"]) for row in conn.execute(
        "SELECT supersedes_id FROM execution_log WHERE supersedes_id IS NOT NULL")
        if row["supersedes_id"] is not None}
    if project_code:
        prefix = project_code + "@"
    else:
        prefix = current_execution_marker(conn)
    out: List[Dict[str, Any]] = []
    for row in rows:
        marker = str(row["run_marker"] or "")
        if prefix and not marker.startswith(prefix):
            continue
        if int(row["id"]) in superseded:
            continue          # 被取代的列：留著，但不算數
        out.append(dict(row))
    if limit is not None and len(out) > int(limit):
        out = out[-int(limit):]
    return out


def log_candidate_paths(conn: sqlite3.Connection, work_id: str) -> List[str]:
    """這張單**可能拿來當證據的相對路徑**（產物優先）。"""
    paths: List[str] = []
    if not work_id:
        return paths
    row = conn.execute(
        "SELECT expected_outputs, build_result FROM works WHERE id = ?",
        (work_id,)).fetchone()
    if row is not None:
        for raw in (row["expected_outputs"], row["build_result"]):
            try:
                data = json.loads(raw or "[]")
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict):
                data = data.get("outputs") or []
            if not isinstance(data, list):
                continue
            for item in data:
                if isinstance(item, dict) and item.get("path"):
                    paths.append(str(item["path"]))
                elif isinstance(item, str) and item:
                    paths.append(item)
    for check in conn.execute(
            "SELECT evidence FROM checks WHERE work_id = ?", (work_id,)).fetchall():
        raw = check["evidence"]
        if isinstance(raw, str) and raw:
            paths.append(raw)
        else:
            try:
                data = json.loads(raw or "{}")
            except (TypeError, ValueError):
                data = {}
            if isinstance(data, dict) and data.get("path"):
                paths.append(str(data["path"]))
    return paths


def log_evidence_ref(project_root: str, conn: sqlite3.Connection,
                     work_id: str = "",
                     extra_paths: Optional[List[str]] = None) -> str:
    """**當下最具體的證據指標**（提交 > 產物 > 檔案加行號）。

    三者都給不出時回**空字串**——那時**不記列**（不要編造指標）。
    """
    commit = _log_head_commit(project_root)
    if commit:
        return "commit:%s" % commit
    paths = list(extra_paths or []) + log_candidate_paths(conn, work_id)
    for path in paths:
        full = _log_safe_path(project_root, path)
        if full and os.path.isfile(full) and os.path.getsize(full) > 0:
            return "artifact:%s" % path
    for path in paths:
        full = _log_safe_path(project_root, path)
        if full and os.path.isfile(full):
            return "file:%s:1" % path
    return ""


def log_auto_decision(conn: sqlite3.Connection, work: Dict[str, Any], stage: str,
                      decision: str, reason: str,
                      extra_paths: Optional[List[str]] = None) -> Optional[int]:
    """**引擎自動記一列**（規格 10.6b 的記列時機）。

    三者都給不出證據指標時**不記列**，並在 `journal` 註明——不要編造指標。
    記不下來（守衛擋）也不讓整條工作流停擺：同樣記在 `journal`，
    對帳清單會把這一項列成「未記」→ 結案時補記。
    """
    work_id = str((work or {}).get("id") or "")
    project_root = execution_log_project_root(conn)
    evidence = log_evidence_ref(project_root, conn, work_id, extra_paths)
    if not evidence:
        store.journal(conn, "execution_log.skipped", work_id,
                      detail={"stage": stage, "decision": decision,
                              "reason": "當下沒有可用的證據指標"
                                        "（提交／產物／檔案都給不出）"})
        return None
    try:
        return append_execution_log(conn, stage, decision, reason=reason,
                                     evidence_ref=evidence, work_id=work_id or None)
    except ValueError as exc:
        store.journal(conn, "execution_log.rejected", work_id,
                      detail={"stage": stage, "decision": decision, "error": str(exc)})
        return None


# ---------------------------------------------------------------- 10.4 功能地圖與維護迴圈
#
# **地圖不是文件裝飾，是維護時逐項實走的清單**（2026-12-31 完整規劃 10.4）。
# 走得通才算已驗證；走不通就明說到不了或被擋住——
# **不准用「程式碼看起來有這個功能」代替實走**。
#
# 這裡只放**規則**：階段常數、缺口代碼、證明標準與交件形狀的守衛。
# 派工與落表是 `engine.py` 的事；提示詞是 `prompts.py` 的事。

#: **地圖狀態四個值域**（10.4a 寫死）——
#: `verified` 已實走證明且未過期／`stale` 未證明或已過期或路徑已漂移／
#: `unreachable` 以目前前置條件到不了／`blocked` 路徑走得到但操作失敗或結果不符。
FEATURE_MAP_STATUSES = ("verified", "stale", "unreachable", "blocked")

#: **掃描交件的 `drift` 三值**（10.4b 寫死）：
#: `none`（路徑、操作、結果狀態與地圖相符）／`changed`（還走得到，但已與地圖不同）／
#: `broken`（走不到或操作失敗）。
FEATURE_MAP_DRIFTS = ("none", "changed", "broken")

#: **維護交件的 `outcome` 三值**（10.4c 寫死）：
#: `clean` 全部列實走通過且地圖無需修改／`modified` 地圖有更新／
#: `blocked` 有列走不通且原因在產品本身。
FEATURE_MAP_OUTCOMES = ("clean", "modified", "blocked")

#: **證明五件——`proof` 物件必備的欄位**（10.4b 寫死，缺任何一件就退件）。
#:
#: 1. `entry`＋`steps`：真實使用者路徑（入口＋逐步）。
#: 2. `action`＋`observed_end_state`：動作加實際看到的結果。
#: 3. `side_effects_observed`：副作用核對（逐筆對應該列 `side_effects`）。
#: 4. `second_view`（`method`／`readback`／`matches`）：唯讀第二視角讀回。
#: 5. 到不了就明說（`unreachable`／`blocked` 另給 `prerequisite` 與 `attempted_paths`）。
FEATURE_MAP_PROOF_FIELDS = ("entry", "steps", "action", "observed_end_state",
                            "side_effects_observed")

#: **第二視角的三欄**（10.4b 寫死）——`matches` 必須是 `True`。
FEATURE_MAP_SECOND_VIEW_FIELDS = ("method", "readback", "matches")


def _fm_text(value: Any) -> str:
    """地圖交件裡的一個文字欄位（去空白；非字串就轉字串）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _fm_list(value: Any) -> List[Any]:
    """地圖交件裡的一個陣列欄位（JSON 字串也收）。"""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _fm_gap(code: str, field: str, problem: str, standard: str,
            row: str = "") -> Dict[str, str]:
    """一筆缺口明細（形狀比照 `explain_cleanup_gaps`）。"""
    item = {"code": code, "field": field, "problem": problem,
            "standard": standard}
    if row:
        item["row"] = row
    return item


def feature_map_unreachable_reason(prerequisite: str,
                                  attempted_paths: List[Any]) -> str:
    """**組裝 `unreachable_reason`**（10.4b 寫死的固定格式）。

    「前置：……；已嘗試：路徑一（停在……）、路徑二（停在……）」——
    前置是缺的那個條件；已嘗試是實際走過、停在哪裡的路徑。

    `attempted_paths` 的每一筆由交件者寫成「路徑描述（停在……）」的樣子，
    這裡只負責用「、」把它們接起來——**格式只有這一份**。
    """
    paths = [str(item or "").strip() for item in (attempted_paths or [])]
    paths = [item for item in paths if item]
    return "前置：%s；已嘗試：%s" % (str(prerequisite or "").strip(),
                                  "、".join(paths))



def feature_map_gaps(conn: sqlite3.Connection, payload: Any,
                     wave: str = "maintenance") -> List[Dict[str, str]]:
    """**功能地圖交件的守衛**（2026-12-31 完整規劃 10.4b）。

    回傳**缺口明細清單**（空清單＝通過）。每筆有 `code`（缺口代碼）、
    `field`（哪個欄位）、`problem`（缺什麼）、`standard`（怎麼補）。

    **只驗形狀與證明完整性，不寫資料庫**（讀是可以的：查重名要讀 `feature_map`）。

    `wave`：
    - `"maintenance"`（第二波維護交件）：逐列驗三條守衛——
      `feature_map.proof_incomplete`／`feature_map.unreachable_no_reason`／
      `feature_map.status_invalid`。
    - `"scan"`（第一波掃描交件）：**沒有列級證明可驗**（掃描棒唯讀）→
      只驗交件形狀；形狀錯（`drift` 不在三值內、`detail` 缺、
      盤點棒沒交 `drift='changed'`）→ **拋 `ValueError`**
      （規格沒有給掃描波專屬的**交件守衛**代碼，所以走「內容缺漏」那條路，
      不假造交件守衛代碼；引擎記退件時標的是 `feature_map.scan_shape`）。

    ## 交件形狀（10.4b 寫死）

    掃描交件：`{task_id, feature_map_id, drift, detail}`。
    維護交件：`{task_id, outcome, rows, changed_files, summary}`；
    `rows` 每筆 `{feature_map_id, status, feature, sub_features, reach_path,
    operation, observable_end_state, side_effects, proof, prerequisite,
    attempted_paths}`。
    """
    body = payload if isinstance(payload, dict) else {}
    if wave == "scan":
        drift = _fm_text(body.get("drift"))
        if drift not in FEATURE_MAP_DRIFTS:
            raise ValueError(
                "drift 只能是 %s（收到 %r）"
                % ("／".join(FEATURE_MAP_DRIFTS), drift or "（空）"))
        # **地圖為空時的那一棒是盤點棒**（規格 §10.4c）：
        # 交件 `drift` **固定交 `changed`**、`detail` 附盤點清單（留給第二波建圖）。
        if body.get("feature_map_id") in (None, "") and drift != "changed":
            raise ValueError(
                "這一棒是地圖為空時的盤點棒，drift 固定交 'changed'"
                "（收到 %r）。" % (drift or "（空）"))
        detail = _fm_text(body.get("detail"))
        if drift != "none" and not detail:
            raise ValueError(
                "drift 不是 none 時 detail 必填——寫明實際看到的事實、"
                "哪一步與地圖不符。")
        return []
    if wave != "maintenance":
        raise ValueError("wave 只能是 scan 或 maintenance（收到 %r）" % wave)

    rows = body.get("rows")
    if not isinstance(rows, list):
        raise TypeError("rows 必須是逐列結果的陣列")
    outcome = _fm_text(body.get("outcome"))
    if outcome not in FEATURE_MAP_OUTCOMES:
        raise ValueError(
            "outcome 只能是 %s（收到 %r）"
            % ("／".join(FEATURE_MAP_OUTCOMES), outcome or "（空）"))
    # **`clean`＝地圖沒動**（規格 §10.4c）→ `changed_files` 必須是空陣列。
    changed = body.get("changed_files")
    changed = changed if isinstance(changed, list) else []
    if outcome == "clean" and changed:
        raise ValueError(
            "outcome=clean 表示地圖沒動，changed_files 必須是空陣列"
            "（現在有 %d 筆）。" % len(changed))

    gaps: List[Dict[str, str]] = []
    # --- 先算出「這次會更新哪些既有列」與「既有列的功能名」 ---
    claimed: set = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("feature_map_id")
        if raw_id in (None, ""):
            continue
        try:
            claimed.add(int(raw_id))
        except (TypeError, ValueError):
            continue
    existing: Dict[str, int] = {}
    code = store.get_setting(conn, "project_code", "")
    if code:
        for row in conn.execute(
                "SELECT id, feature FROM feature_map WHERE project_code = ?",
                (code,)).fetchall():
            row_id = int(row["id"])
            if row_id in claimed:
                continue        # 這一列正在被更新 → 不算跟別列重名
            existing[_fm_text(row["feature"])] = row_id

    seen: Dict[str, int] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise TypeError("rows[%d] 必須是物件" % index)
        label = "第 %d 列" % (index + 1)
        feature = _fm_text(row.get("feature"))
        status = _fm_text(row.get("status"))

        # --- 守衛一：`status` 值域 ---
        if status not in FEATURE_MAP_STATUSES:
            gaps.append(_fm_gap(
                GAP_FEATURE_MAP_STATUS_INVALID, "status",
                "%s的 status 填了 %r——只能是 %s。"
                % (label, status or "（空）", "／".join(FEATURE_MAP_STATUSES)),
                "照這一列實際走到的結果填 status。", label))

        # --- 守衛三：`feature` 同輪重名 ---
        if feature:
            if feature in seen:
                gaps.append(_fm_gap(
                    GAP_FEATURE_MAP_STATUS_INVALID, "feature",
                    "%s的功能名「%s」跟第 %d 列重名——"
                    "同一輪的地圖裡不准有兩個同名功能。"
                    % (label, feature, seen[feature] + 1),
                    "把功能名改成互不重名的說法（同一輪唯一）。", label))
            elif feature in existing:
                gaps.append(_fm_gap(
                    GAP_FEATURE_MAP_STATUS_INVALID, "feature",
                    "%s的功能名「%s」跟地圖上既有的第 %d 列重名——"
                    "同一輪的地圖裡不准有兩個同名功能。"
                    % (label, feature, existing[feature]),
                    "把功能名改成互不重名的說法（同一輪唯一）。", label))
            else:
                seen[feature] = index

        # --- 守衛三：`side_effects` 不准空陣列 ---
        effects = _fm_list(row.get("side_effects"))
        if not effects:
            gaps.append(_fm_gap(
                GAP_FEATURE_MAP_STATUS_INVALID, "side_effects",
                "%s的 side_effects 是空陣列——不准用空陣列蒙混。" % label,
                "確定沒有副作用也要寫一筆「無」明示。", label))

        # --- 守衛一：`verified` 的列，證明五件要齊 ---
        if status == "verified":
            proof = row.get("proof")
            if not isinstance(proof, dict):
                gaps.append(_fm_gap(
                    GAP_FEATURE_MAP_PROOF_INCOMPLETE, "proof",
                    "%s標成 verified，但沒有附 proof 物件——"
                    "標了 verified 就要交出實走證明。" % label,
                    "照證明五件補齊 `proof`。", label))
            else:
                for field in FEATURE_MAP_PROOF_FIELDS:
                    value = proof.get(field)
                    if field in ("steps", "side_effects_observed"):
                        ok = bool(_fm_list(value))
                    else:
                        ok = bool(_fm_text(value))
                    if not ok:
                        gaps.append(_fm_gap(
                            GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                            "proof.%s" % field,
                            "%s的 proof.%s 缺——證明五件缺任何一件就不准標 verified。"
                            % (label, field),
                            "照那一件的標準補齊（逐項見缺口代碼說明）。", label))
                observed = _fm_list(proof.get("side_effects_observed"))
                if observed and effects and len(observed) < len(effects):
                    gaps.append(_fm_gap(
                        GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                        "proof.side_effects_observed",
                        "%s的副作用核對只有 %d 筆，地圖寫了 %d 筆副作用——"
                        "每一項副作用都要寫實際查到的結果。"
                        % (label, len(observed), len(effects)),
                        "逐筆對應該列 `side_effects` 補齊。", label))
                second = proof.get("second_view")
                if not isinstance(second, dict):
                    gaps.append(_fm_gap(
                        GAP_FEATURE_MAP_PROOF_INCOMPLETE, "proof.second_view",
                        "%s的 proof.second_view 缺——只靠第一視角不算證明。"
                        % label,
                        "補第二視角（method／readback／matches 三欄）。", label))
                else:
                    for field in FEATURE_MAP_SECOND_VIEW_FIELDS:
                        value = second.get(field)
                        if field == "matches":
                            ok = value is True
                        else:
                            ok = bool(_fm_text(value))
                        if not ok:
                            gaps.append(_fm_gap(
                                GAP_FEATURE_MAP_PROOF_INCOMPLETE,
                                "proof.second_view.%s" % field,
                                "%s的 proof.second_view.%s 缺或不成真——"
                                "第二視角必須是唯讀的，`matches` 為假時不准標 verified。"
                                % (label, field),
                                "照第二視角的標準補齊。", label))

        # --- 守衛二：`unreachable`／`blocked` 要說清楚 ---
        if status == "unreachable":
            if not _fm_text(row.get("prerequisite")):
                gaps.append(_fm_gap(
                    GAP_FEATURE_MAP_UNREACHABLE_NO_REASON, "prerequisite",
                    "%s標成 unreachable，卻沒寫缺哪個前置"
                    "（帳號／權限／資料／外部服務／硬體）。" % label,
                    "寫清缺的前置是什麼。", label))
            if not _fm_list(row.get("attempted_paths")):
                gaps.append(_fm_gap(
                    GAP_FEATURE_MAP_UNREACHABLE_NO_REASON, "attempted_paths",
                    "%s標成 unreachable，卻沒交 attempted_paths"
                    "（實際嘗試過的路徑，至少一筆，每筆寫走到哪一步停住）。" % label,
                    "把實際走過、停在哪裡的路徑列出來。", label))
        if status == "blocked":
            if not _fm_text(row.get("prerequisite")):
                gaps.append(_fm_gap(
                    GAP_FEATURE_MAP_UNREACHABLE_NO_REASON, "prerequisite",
                    "%s標成 blocked，卻沒寫原因"
                    "（原因寫在 `prerequisite` 欄位：擋住的是什麼、實際看到什麼）。"
                    % label,
                    "寫清擋住的是什麼、你實際看到什麼。", label))
    return gaps

