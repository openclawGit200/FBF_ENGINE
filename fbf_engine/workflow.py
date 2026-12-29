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

import json
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from . import store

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
PASS = "PASS"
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

#: 回執／context 核對缺口代碼。與 `receipts` 模組的理由代碼**同字串**——
#: 退回時 `GAP_HINTS` 靠這些代碼把「缺哪一項證據、怎麼補齊」講給角色聽。
GAP_RECEIPT_UNVERIFIED = "receipt.unverified"
GAP_RECEIPT_QUERY_FAILED = "receipt.query_failed"
GAP_RECEIPT_MESSAGE_FALLBACK = "receipt.message_fallback"
GAP_RECEIPT_MESSAGE_REUSED = "receipt.message_reused"
GAP_RECEIPT_MESSAGE_ID_MISSING = "receipt.message_id_missing"
GAP_CONTEXT_QUERY_FAILED = "context.query_failed"
GAP_WORK_SUPERSEDED = "work.superseded"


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
}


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
        "required_note": "**依 action 只交那組**（其餘交空字串）："
                         "close→close_reason；rework→rework_reason+rework_type；"
                         "review→diagnosis+remedy（revise 只限 "
                         "acceptance／solution／scope，work／resource 只能 halt）。"
                         "**close 時可交 instructions**"
                         "（[{problem, solution, tags}]，tags 用專案 SKILL 名或需求 id）："
                         "這張單的坑與解法，後面同類工單會帶著；沒值得留就不要交。",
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
                            "manual_needs", "manual_how", "needs_user"],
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
    },
    VERIFY: {
        "results": {"kind": "list", "min_items": 1,
                    "item_fields": ["id", "status", "reason", "evidence"],
                    "note": "每條 check 都要有結果；`evidence` 是**單一物件** "
                            "{path, size, sha256}（path 要是專案根內的相對路徑；"
                            "引擎也收清單，取第一個有 path 的）"},
        "cases_ran": {"kind": "number"},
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
                    "後面同類工單開工時會帶著它。**沒有值得留的就不要交**",
            "item_fields": ["problem", "solution", "tags"],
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
                            "manual_needs", "manual_how", "needs_user"],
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
INTERVIEW_STANDARD = (
    '{"covers": ["R-001"], "rounds": [{"questions": [{"id": "Q1", '
    '"question": "問了什麼", "recommendation": "你的建議答案", '
    '"answer": "使用者的原話回答"}], "open": [], "assumptions": []}]}'
)
#: 訪談紀錄的完整範例（可直接照抄）。
INTERVIEW_EXAMPLE = json.dumps({
    "covers": ["R-001"],
    "rounds": [{
        "questions": [{
            "id": "Q1",
            "question": "這個需求要驗到哪一層（邏輯／鏈路／產出）？",
            "recommendation": "邏輯層＋產出層：鏈路層要真實 SMTP，本輪做不到。",
            "answer": "邏輯層就好，產出層等我給你測試信箱再說。",
        }],
        "open": [],
        "assumptions": [],
    }],
}, ensure_ascii=False, indent=2)
#: 契約正本（標準＋範例）→ 提示詞、文件、SKILL 都引用**這一份**。
INTERVIEW_CONTRACT = {"standard": INTERVIEW_STANDARD, "example": INTERVIEW_EXAMPLE}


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
        for item in details:
            lines.append("- [%s] `%s`：%s" % (item.get("code", ""),
                                              item.get("field", "?"),
                                              item.get("problem", "")))
    else:
        lines.append("- %s" % "、".join(gaps))
    lines.append("契約：%s" % INTERVIEW_STANDARD)
    lines.append("範例：%s" % INTERVIEW_EXAMPLE)
    return "\n".join(lines)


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
    - `rounds` 非空陣列；每輪 `questions` 非空陣列。
    - 每題要有 `question` 與**非空 `answer`**（`recommendation` 選填）。
    - 每輪 `open` 與 `assumptions` 必須是陣列；**非空不阻擋收尾**
      （結束時機由 PLANNER 判斷，2026-12-29 使用者指示）
      → 只**留痕**（journal ＋ 訪談紀錄）→ 人在確認之前看得到。
      見 `GRILL_NON_BLOCKING_GAPS`。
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

    rounds = value.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        add(GAP_GRILL_SHAPE_INVALID, "rounds",
            "rounds 要是非空陣列（每一輪是一組問題），你給的是%s。"
            % _typename(rounds))
        return gaps, details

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
VERDICT_PASS = "pass"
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
         _text(note) or "人測結果：%s" % key, None, store.now()))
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


def register_evidence(conn: sqlite3.Connection, project_root: str,
                      items: List[Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把提交的產物指紋建成證據。

    回傳 (證據列, 缺口代碼)。**任何一筆指紋對不上就是缺口**——
    程式自己重算，不採信模型填的大小與雜湊。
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
        conn.execute(
            "INSERT INTO evidence(id, project_relative_path, size, sha256, created_at)"
            " VALUES (?,?,?,?,?)", (evidence_id, rel, size, digest, store.now()))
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
    for solution, priority in zip(solutions, priorities):
        solution["priority"] = priority
    if not _text(payload.get("design_note")):
        gaps.append(GAP_DESIGN_NOTE_MISSING)
    return gaps, {"solutions": solutions, "design_note": _text(payload.get("design_note"))}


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
        })

    # 已有驗收結果的 check 不可刪
    for check_id in old_checks:
        if check_id not in seen_ids and check_id in old_results:
            gaps.append(GAP_CHECK_RESULT_DELETED)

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

    cases = _num(payload.get("cases_ran"))
    need_cases = any(c.get("execution_kind") == EXEC_TEST for c in checks.values())
    if need_cases and (cases is None or cases < 1):
        gaps.append(GAP_CASES_ZERO)
    return gaps, {"results": prepared,
                  "cases_ran": int(cases) if cases is not None else 0}


def _guard_adjudicate(conn: sqlite3.Connection, work: Dict[str, Any],
                      payload: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """結案中：close 要程式算出 pass；rework 不到上限；達上限必走重新檢討。"""
    gaps: List[str] = []
    action = _text(payload.get("action")).lower()
    max_rework = store.limit_of(conn, "max_rework", 2)

    if action not in ("close", "rework", "review"):
        gaps.append(GAP_ACTION_INVALID if action else GAP_ACTION_MISSING)
        return gaps, {"action": action}

    if action == "close":
        verdict = compute_verdict(conn, work["id"])
        if verdict != VERDICT_PASS:
            gaps.append("verdict.%s" % verdict)
        if not _text(payload.get("close_reason")):
            gaps.append(GAP_ACTION_MISSING)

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
    }


# ------------------------------------------------------------ 工作指示（WI）

#: 一條 WI 的必填欄位。
WI_REQUIRED_FIELDS = ("problem", "solution")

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
        out.append({"problem": problem, "solution": solution, "tags": tags})
    return out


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
            "INSERT INTO work_instructions(work_id, tags, problem, solution, created_at)"
            " VALUES (?,?,?,?,?)",
            (work_id, json.dumps(item.get("tags") or [], ensure_ascii=False),
             problem, solution, store.now()))
        count += 1
    return count


def instructions_for(conn: sqlite3.Connection, work: Dict[str, Any],
                     limit: int = WI_MAX_IN_PROMPT) -> List[Dict[str, Any]]:
    """找出**這張工單開工前應該看的** WI。

    **配對方式＝標籤**（2026-11-26 裁決：同專案、按標籤對應）。

    工單的標籤從哪來？`works` 表沒有標籤欄位——用**搭配的專案 SKILL**
    當主標籤（同一個專案 SKILL 的工單＝同一類工作），再用
    **需求 id** 當次級標籤（同一條需求底下的工單＝同一批工作）。

    **排除自己這張單寫的**——正在結案的單不該把自己的經驗當成「先前的經驗」。
    """
    skill = _text(work.get("skill"))
    requirement_id = _text(work.get("requirement_id"))
    wanted = {t for t in (skill, requirement_id) if t}

    rows = conn.execute(
        store.SQL_WORK_INSTRUCTIONS).fetchall()
    matched: List[Dict[str, Any]] = []
    for row in rows:
        if row["work_id"] == work["id"]:
            continue
        tags = json.loads(row["tags"] or "[]")
        if not wanted.intersection(set(tags)):
            continue
        matched.append({"id": row["id"], "work_id": row["work_id"],
                        "tags": tags, "problem": row["problem"],
                        "solution": row["solution"]})
        if len(matched) >= limit:
            break
    return matched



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
    else:
        gaps, data = guard(conn, work, payload)

    # 產物指紋：程式自己重算，不採信模型填的大小與雜湊
    if stage in (BUILD, REWORK_BUILD) and project_root:
        outputs, evidence_gaps = register_evidence(conn, project_root, payload.get("outputs"))
        gaps = [g for g in gaps if g != GAP_EVIDENCE_MISSING] + evidence_gaps
        data["outputs"] = outputs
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

    # 交接檔必備（規格第 9 節：狀態變更時未提供 handoff，守衛退件）
    if WORK_STATES.get(stage, {}).get("handoff_required"):
        handoff = _as_dict(payload.get("handoff"))
        if not handoff or any(field not in handoff for field in HANDOFF_FIELDS):
            gaps.append(GAP_HANDOFF_MISSING)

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
                for sub in ITEM_REQUIRED.get(field, list(spec.get("item_fields") or [])):
                    if _is_empty(data.get(sub)):
                        details.append(_explain_detail(
                            item_code, "%s[%d].%s" % (field, index, sub),
                            "缺漏（這一項沒有這個欄位，或值是空的）",
                            standard_of(sub, {}), example_of(sub)))
        elif kind == "object":
            if not isinstance(value, dict):
                details.append(_explain_detail(
                    code, field,
                    "格式不對：標準是物件（key: value），你給的是%s" % _typename(value),
                    standard, example))
                continue
            for sub in OBJECT_REQUIRED.get(field, list(spec.get("item_fields") or [])):
                if _is_empty(value.get(sub)):
                    details.append(_explain_detail(
                        code, "%s.%s" % (field, sub), "缺漏（沒有這個欄位，或值是空的）",
                        standard_of(sub, {}), example_of(sub)))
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
                data: Dict[str, Any]) -> None:
    """把通過守衛的資料寫進正本。這裡只寫**正本欄位**，不決定下一狀態。"""
    work_id = work["id"]
    round_no = current_round(work)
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
            conn.execute(
                "INSERT INTO checks(work_id, id, requirement_id, method, scope, threshold,"
                " evidence, required, execution_kind, layer, manual_needs, manual_how,"
                " needs_user, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (work_id, check["id"], check["requirement_id"], check["method"],
                 check["scope"], check["threshold"], check["evidence"], check["required"],
                 check["execution_kind"], check.get("layer") or None,
                 check.get("manual_needs") or None, check.get("manual_how") or None,
                 check.get("needs_user"), store.now()))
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
        selection = data.get("selection", {})
        conn.execute(
            "UPDATE works SET selection = ?, updated_at = ? WHERE id = ?",
            (json.dumps(selection, ensure_ascii=False), store.now(), work_id))

    elif stage in (BUILD, REWORK_BUILD):
        conn.execute(
            "UPDATE works SET build_result = ?, cases_ran = ?, execution_kind = ?,"
            " updated_at = ? WHERE id = ?",
            (json.dumps({"done": data.get("done"), "unfinished": data.get("unfinished"),
                         "selfcheck": data.get("selfcheck"),
                         "outputs": data.get("outputs")}, ensure_ascii=False),
             data.get("cases_ran"), _text(data.get("execution_kind")) or None,
             store.now(), work_id))

    elif stage == VERIFY:
        round_no = current_round(work)
        for item in data.get("results", []):
            ev = item.get("evidence") or {}
            evidence_id = ev.get("id") or None
            conn.execute(
                store.SQL_RESULT_UPSERT,
                (work_id, item["id"], round_no, item["status"], item["reason"],
                 evidence_id, store.now()))

    elif stage == ADJUDICATE:
        if data.get("action") == "close":
            conn.execute(store.SQL_WORK_SET_VERDICT,
                         (compute_verdict(conn, work_id), store.now(), work_id))
            # **結案時把可重用的經驗寫進 WI 表**（2026-11-26 使用者裁決）。
            # 沒有就完全不寫——不製造噪音是這張表能被信任的前提。
            store_instructions(conn, work_id, data.get("instructions") or [])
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
            return CLOSED, {}
        if action == "rework":
            return REWORK_DESIGN, {"rework_count": int(work.get("rework_count") or 0) + 1}
        # review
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
        "SELECT id, stage, gaps FROM submissions"
        " WHERE %s = ? AND status = 'rejected' ORDER BY id DESC LIMIT 1" % column,
        (target_id,)).fetchone()
    if row is None:
        return {}
    later = conn.execute(
        "SELECT COUNT(*) AS n FROM submissions WHERE %s = ? AND status = 'applied'"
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
