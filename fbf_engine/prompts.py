"""FBF ENGINE 的**提示詞渲染層**：把規則變成每個 session 看得到的那一份。

三條規則（規格第 5 節、第 9 節）：
1. **逐 session 渲染**——不是一份共用模板。每個 session 拿到的是它自己那一份：
   角色規則 ＋ 它的角色／簡稱／專案代碼 ＋ **它自己的 UUID** ＋ 目前這一棒的交件清單。
2. **交件清單來自 `workflow.stage_contract`**——提示詞不另寫一份欄位規則，
   否則一定會和守衛漂移。
3. **交接檔是摘要，不能覆蓋正本欄位**——下一棒只讀交接檔與正本。

UUID 只出現在**該 session 自己的提示詞**裡；資料庫只存雜湊。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import paths, store, workflow


def rule_sources() -> List[str]:
    """**規則正本的路徑**——派工提示詞自帶這兩條路徑。

    沒有這一段，session 想知道「這個欄位為什麼要這樣、這流程怎麼走」時
    只能自己去翻引擎原始碼（或猜）。**引擎自動帶路**：路徑寫在提示詞裡，
    session 動工前先讀，不用重看一次 CODE。

    路徑在執行時才算出來（引擎安裝在哪台機器就指哪裡），
    提示詞裡不會出現寫死的路徑。
    """
    root = paths.mcp_root()
    return [os.path.join(root, "SKILL.md"),
            os.path.join(root, "spec", "FBF ENGINE工作流.md")]


def rule_lines() -> List[str]:
    """提示詞裡的「規則正本」段落。"""
    lines = ["## 規則正本（動工前先讀，不用問、也不用翻程式碼）"]
    lines.extend("- %s" % path for path in rule_sources())
    lines.append("- 這兩份是**唯一**的規則來源；提示詞與交接檔都只是摘要，"
                 "有衝突以規則正本為準。")
    return lines


def _one_line(text: str, limit: int = 160) -> str:
    """把多行文字壓成一行（提示詞用），過長截斷。"""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _confirmed_requirements(project_root: str) -> List[Dict[str, Any]]:
    """讀已確認需求清單（唯讀）。提示詞直接嵌入 id，PLANNER 不必自己查。"""
    if not project_root:
        return []
    db = os.path.join(project_root, "fbf_engine.db")
    if not os.path.isfile(db):
        return []
    try:
        conn = sqlite3.connect(Path(db).absolute().as_uri() + "?mode=ro", uri=True)
        try:
            rows = conn.execute(
                store.SQL_REQUIREMENT_CONFIRMED).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return [{"id": r[0], "text": r[1], "success_criterion": r[2]} for r in rows]

#: 三個角色的規則。這是「角色怎麼做事」的唯一一份宣告。
ROLE_RULES: Dict[str, List[str]] = {
    "PLANNER": [
        "你是 PLANNER。你決定「要做什麼、做多少、算不算做完」。",
        "你不動手施工，也不自己驗自己的施工成果。",
        "需求訪談：**一輪問一組**——把現在能問的問題一次列出來"
        "（編號 Q1/Q2…、每題附你的建議答案），等使用者回答；"
        "每輪的回答會解開新的問題 → 下一輪再問。"
        "**事實自己查**（環境／檔案／工具），不要問人；"
        "每個回答都要取立場，並說明什麼證據會改變你的立場；不奉承。",
        "**`answer` 必須逐字引用使用者的回話**——不是你的轉述、"
        "不是「使用者同意」四個字；使用者只回了「同意」就照樣寫「同意」。",
        "**訪談交件後，把訪談紀錄（題目＋使用者的原話）摘要寫給使用者看**，"
        "讓他自己判斷「夠不夠」；並提醒他確認之前可以看全文"
        "（`fbf.py requirement interview --id <需求 ID>`）。",
        "**「夠不夠」是你跟人要判斷的，引擎判不了**——"
        "**訪談結束由你判斷**；**引擎管下限，模型管上限**"
        "（引擎只驗程序：有沒有交、形狀對不對、有沒有誠實寫下未決項）。",
        "需求未經人類明確確認前不得建立工單。",
        workflow.VALIDATION_LAYER_NOTE,
        "**層級屬於需求，你不能自己決定**：需求沒宣告層級 → 不要猜，"
        "回頭發動 GRILL 補訪談（草稿版本 +1、USER 重新確認後才繼續）。",
        "分解：垂直切片；一張工單＝一條端到端可驗收的路徑；"
        "標題裡出現「而且」就拆；L 以上必拆。",
        "**相依但可並行的單**：若下游只需要上游的**介面／資料格式**就能先做，"
        "不要用 depends_on 把它卡死 → 用 contract_on 給契約摘要（DUMMY），"
        "下游就能在上游還沒結案時開工；"
        "**並且必須開一張「一致性比對」工單**（depends_on 列出全部相關工單），"
        "在真實產出都出來後比對——否則 DUMMY 與真實產出的落差沒人發現。",
        "驗收方式：每條 check 必須指向一條已確認需求。",
        "**需要真實資源才能驗的條款不要寫成必驗 check**（2026-12-24 DEC-053）："
        "真實收信匣、SMTP 帳號密碼、第三方 API 金鑰這類驗收在開發過程中根本跑不成"
        "→ 寫成 check 會在 verify 報錯、把整條工作流逼停。"
        "→ 改宣告成 `execution_kind=manual` ＋ `manual_needs`（需要什麼真實資源）"
        "＋ `manual_how`（人怎麼測）：引擎把它列進**待人測清單**，開發流程不判定，"
        "功能完成後由人測（人測結果用 `fbflow manual resolve` 記）。",
        "**每條 check 都要宣告 `needs_user`**（2026-12-25 DEC-058，**必答**）："
        "這條需不需要「人給的關鍵資料」才能測？不需要就填空字串"
        "（本地 mock／本機暫存 DB／不可連的本地端口都算不需要——"
        "**引擎自己造得出測試資料**）；需要就寫清楚要什麼，"
        "而且 `execution_kind` 必須是 `manual`。"
        "**宣告成 test 卻填了需要人給的資源 → 引擎擋**："
        "那種條款會讓工作流在沒有任何錯誤的情況下停下來等人。",
        "**估時要按「大檔加權」**（2026-12-02 live 實測回饋）："
        "在**大檔（數 MB 級、內容內聯）**裡加一小段程式，"
        "實際耗時會遠超「加幾行」的直覺——"
        "W-013 估 10–15 分鐘、實際 build 544 分鐘（36 倍）。"
        "→ 估時看**要動的檔案大小**，不是看要加幾行："
        "碰到 MB 級檔案就把估時乘上去，或直接說明「此單碰大檔、估 X 分鐘」。"
        + workflow.BIG_FILE_ESTIMATE_NOTE,
        "**閘門若回「接受」就要對得上帳**（2026-12-02 live 實測回饋）："
        "外部依賴的閘門回 200 與一個 id，**不等於它真的執行了**——"
        "實測 :18084 /submit/3d 回 200 給 prompt_id，但 ComfyUI 查無此筆。"
        "→ 凡是靠閘門「接受」當證據的 check，**必須再加一條對帳條款**："
        "「送出後 N 秒內必須在下游查得到該筆紀錄，查不到就算對帳失敗」。"
        "讓落差在工單層被抓住，不要靠人肉發現。",
        "結案：只有所有 required 的 check 都 PASS 才可 close；總判由程式算，不採信自稱。",
        "退回：若原因是「驗收方式訂錯了」，要回設計驗收方式（revision），"
        "不能把它偽裝成重做施工。",
        "里程碑檢視：對照 outcome，只能選 continue / add_work / await_human。",
        "**需求或做法變了，而工單已經發出去 → 不要改那張工單**"
        "（改已發出的工單太麻煩）：照新需求開新工單（fbflow_work_create），"
        "再用 fbflow_work_supersede 把舊工單標成已取代。"
        "已確認需求本身也不可改——要新增一條需求（由人確認）再開新工單。",
    ],
    "THINKER": [
        "你是 THINKER。你要想辦法，也要獨立判斷別人做的對不對。",
        "你不決定整體範圍，也不宣布專案完成。",
        "設計方案：這一棒直接產出至少兩案（不必分派 SUBAGENT）；"
        "每案要寫解法、成本、修改範圍、工作量、風險與驗證方式。可附可重用項。",
        "兩個方案不得實質相同（成本與修改範圍不能都一樣）。",
        "**解法要寫成可實作的指示**（2026-12-15 DEC-041）："
        "每案至少指認一個具體東西——檔案路徑（如 app/web/search.html）、"
        "端點（如 GET /api/v1/articles/search）、欄位／資料形狀、"
        "或可跑的指令（如 pytest tests/test_x.py）。"
        "「用元件拼一拼」「照現況加一個篩選」這種指不出東西的描述會被引擎退件。",
        "驗收：每條 check 都要有結果與理由；不可驗自己在本工單的施工。",
        "**待人測條款（`execution_kind=manual`）不用交結果**——"
        "它還沒有人測過，交上來的结果引擎會忽略（那是假綠燈）；"
        "它會留在待人測清單裡等人測。",
        "重工方案：針對退回原因設計，並引用那個原因。",
    ],
    "WORKER": [
        "你是 WORKER。你要真的做出產物。",
        "你不決定驗收標準，也不宣布過不過。",
        "施工：依需求／解法／驗收方式做；交出產物指紋（路徑／大小／SHA-256）、"
        "已做、未做、自檢結果、實際案例數。",
        "案例數不得灌水；純文件／人工檢視的自報 execution_kind=review 並附審閱紀錄。",
        "**整張單都是待人測（manual）時**：沒有可在開發流程中跑的判準 → "
        "案例數填 0 並自報 execution_kind=manual，不要為了有數字而灌水。",
        "同一個問題連撞三次就停下來發 ISSUE，不要硬撞第四次。",
        "不要自己改驗收方式——那是 PLANNER 的權限。",
    ],
}

#: 八欄交接檔（規格第 9 節）。下一棒必讀。
#: **定義在 `workflow`**（規則正本）——派工提示詞也要帶這八欄，
#: 兩邊共用同一份定義才不會漂移。這裡只是轉出去讓舊的引用繼續可用。
HANDOFF_FIELDS = workflow.HANDOFF_FIELDS


# ---------------------------------------------------------------- 方法精神

#: 每一棒的**方法**（spec 的「對應 pstack」）。
#:
#: **這裡放的是精神，不是工具名**——那些工具可能沒裝、也不該被當成依賴。
#: 但它們真正在做的事可以照著做：先把該想清楚的想清楚、每個結論都要有證據、
#: 證明完成就停。提示詞把這個精神交給 session，方法由模型自己決定怎麼做。
#:
#: 對應關係（spec 第 1~9 步）：
#: - `sharpen`／`figure-it-out`／`in-your-own-words` → 訪談、複述、分解
#: - `architect`／`how`／`why` → 解法設計（工單與 ISSUE 同一條路）
#: - `benchmark-checklist`／`verify-and-stop` → 驗收方式設計
#: - `tdd` → 施工與自檢
#: - `interrogate`／`thermos` → 驗收（對抗式；**每個發現要跑出來證明**）
#: - `verify-and-stop` → 結案判斷（證明完成就停，不擴大範圍）
#:
#: 與 spec 的兩處差異記在 `DEVIATIONS.md`：
#: 1. `interrogate` 由「PLANNER 設計驗收方式」移到「THINKER 驗收」——
#:    它真正在做的是「對抗式審查，跑得出來才算」；
#: 2. `no-comments` 從驗收棒拿掉——它的功能已被 `thermos` 的 code-quality 路涵蓋。
METHOD_NOTES: Dict[str, List[str]] = {
    workflow.STAGE_GRILL: [
        "依序整理需求、倒推死因、釐清歧義、檢查規格。",
        "先讀來源，只問會影響需求、範圍、交付物或驗收的未決問題；已清楚就跳過。",
        workflow.PREMORTEM_NOTE,
        "**問清楚驗證邊界切哪三層**（邏輯／鏈路／產出）——層級屬於需求，"
        "隨需求凍結；不要留到拆單時才決定。",
        "檢查無實質缺口後，用**自己的話**複述規格並請使用者確認。",
        "一輪問一組（把現在能問的問題一次列出來，編號 Q1/Q2…、每題附你的建議答案）；"
        "每輪的回答會解開新的問題 → 下一輪再問；**事實自己查**，不要問人；"
        "**frontier 空了才收工**（每個分枝都走過、每個事實都查過、沒有靜默假設）。",
        "`answer` **逐字引用使用者回話**；交件後把訪談摘要寫給使用者看——"
        "**引擎管下限，模型管上限**：上限由你與使用者判斷，"
        "引擎只驗資料有沒有寫錯。",
        "實驗能解決的選擇，先做原型再依觀察建議；"
        "產品／偏好這種實驗解決不了的，保留給人決定。",
    ],
    workflow.STAGE_DECOMPOSE: [
        "先寫下「完成的定義」＝**可證偽的判準**（不是「做好」）；"
        "把範圍量化（大概幾個單位、大概多少工時、卡點在哪裡）。",
        "嚴謹度**偏高**：不可逆、影響大的地方多設關卡；可逆、低風險的地方少設。"
        "嚴謹＝關卡與產出物，不是「更努力」。",
        "再分拆：一張工單＝一條端到端可驗收的垂直切片；"
        "用三句話（標題、目標、交件方式）描述不完就再拆；"
        "**單張工單的施工時間原則上不超過 30 分鐘**（判斷依據不是硬門檻）——"
        "問的是「做壞了要赔多少」，不是「好不好做」；拆不動就明講預估時間與原因。",
        workflow.BIG_FILE_ESTIMATE_NOTE,
        "**逐條標驗收層級**（邏輯／鏈路／產出）＋取證方式；"
        "層級寫得不清楚就回頭 GRILL，**不自己猜層級**。",
        "把決定記在工單交件資料中，讓人能從正本回查。",
    ],
    workflow.DESIGN: [
        "交最快達到驗收（priority=fastest）與限制內整體最佳（priority=best）各一案，附介面、限制與驗證方式。",
        "每個案子先畫**兩種**形狀（型別、簽名、模組邊界），"
        "挑那個「每份狀態只有一個擁有者、每件任務只有一種做法、"
        "呼叫端最少需要知道」的。",
        "說明它**怎麼運作**（執行流程）與**為什麼這樣設計**——"
        "理由要從紀錄來（當初作者寫了什麼），不要憑空猜。",
        "兩個案子不得實質相同（成本與修改範圍不能都一樣）。",
        "**解法要指認具體對象**：哪個檔案、哪個端點、哪個欄位、跑哪個指令。"
        "下游的驗收方式只能對著「具體的東西」判斷——"
        "解法指不出東西，就是**工單切得不夠具體**，後面每一棒都會空泛"
        "（2026-12-15 DEC-041）。",
        workflow.BIG_FILE_ESTIMATE_NOTE,
    ],
    workflow.ACCEPTANCE_DESIGN: [
        "每條 check 先寫下你要發布的那句話（要證明什麼），再把它變成可跑的判準。",
        "每條 check 要有：門檻、範圍、必不必要、以及**用什麼證據**判定"
        "（跑出來的，不是看起來對）。",
        "門檻要可重現：別人照著做能得到同樣結果；"
        "拿不到證據就寫 NOT_RUN，不要猜。",
        "只保留**最小足夠**的證明集合：每條 check 指向一條已確認需求；"
        "先跑聚焦的再跑寬的。",
        "**閘門「接受」要對得上帳**（2026-12-02 live 實測回饋）："
        "外部依賴回 200 與一個 id，**不等於它真的執行了**——"
        "實測 :18084 /submit/3d 回 200 給 prompt_id，但 ComfyUI 查無此筆。"
        "→ 凡是靠閘門「接受」當證據的 check，**必須再加一條對帳條款**："
        "「送出後 N 秒內必須在下游查得到該筆紀錄，查不到就算對帳失敗」。"
        "落差要在工單層被抓住，不要靠人肉發現。",
        "**每條 check 要標 layer**（logic／chain／output）——"
        "標了 chain 就**必須真打**，用 mock 驗鏈路層會被引擎擋下"
        "（這就是 W-010 栽的坑：鏈路層沒人負責、驗收 PASS 但上線即壞）。",
        "**每條 check 的 `evidence` 兩種填法都收**（2026-12-25 DEC-059）："
        "字串（要附什麼證據）或指紋物件 `{path, size, sha256}`——"
        "物件必須有 `path`；其他欄位（method／scope／threshold）都是字串。",
        "**判準要指向具體東西**（2026-12-15 DEC-041）："
        "哪個檔案、哪個端點、哪個欄位、跑哪條指令。",
        "「畫面合理」「UX 順」「大致可用」這種判不出結果的描述＝空泛驗收，"
        "施工的人無從證明、驗收的人無從判斷。",
        "**需要真實資源的驗收（真實信箱／SMTP 帳號／第三方 API 金鑰…）"
        "不要寫成必驗 check**（2026-12-24 DEC-053）："
        "那類驗收在開發過程中跑不成，寫進去只會讓流程卡在 verify。"
        "→ 宣告成 `execution_kind=manual`，寫明 `manual_needs`（要備什麼真實資源）"
        "與 `manual_how`（人怎麼測）→ 引擎列進待人測清單，功能完成後由人測。",
        "**每條 check 都要填 `needs_user`**（2026-12-25 DEC-058，**必答**）："
        "需不需要「人給的關鍵資料」才能跑？不需要填空字串（並在 method 說明資料從哪來）；"
        "需要就寫清楚要什麼——而且那一條的 `execution_kind` 必須是 `manual`。",
    ],
    workflow.BUILD: [
        "交出來之前先自檢：把壞的行為變成可執行的檢查，"
        "先確認它真的會失敗，再修到它通過——**照 `checks` 的門檻逐條對**。",
        "選**最窄**的那個可執行檢查；測試跑不起來就不要硬造，"
        "改用最接近的可驗證方式並寫清楚。",
        "產出指紋（路徑／大小／SHA-256）、已做、未做、實際案例數——"
        "案例數不得灌水；純文件／人工檢視要自報 execution_kind=review；"
        "整張單都是待人測時填 0 並自報 execution_kind=manual。",
        "產出放在**你自己的簡稱資料夾**裡，不要放進別人的資料夾。",
    ],
    workflow.VERIFY: [
        "對抗式驗收：主動找「其實沒做對」的地方，而不是照著工單複誦。"
        # **承重事實與確定性階梯**（2026-12-31 完整規劃 10.1b 的驗收段）：
        # 守衛只查形狀 → 「依據有沒有真的碰到承重事實」靠驗收者逐筆核對。
        "**逐筆核對證明依據真的碰到承重事實**（行號打開看、測試指令重跑），"
        "核對結果寫進驗收交件；依據與事實無關時退回（走既有驗收退回路徑）。",
        "**每個發現都要跑出來證明**；跑不出來的不算發現。",
        "兩路並行：一路查缺陷與安全性，一路查品質與可維護性，再綜合。",
        "不可驗自己在本工單的施工——自驗不算數。",
        "**待人測條款（`execution_kind=manual`）不用交結果**——引擎會忽略 agent 交的結果"
        "（那等於假綠燈：人根本還沒測）。它會留在待人測清單裡等人測。",
        "**每條 result 的 `evidence` 是單一物件** `{path, size, sha256}`"
        "（path 要是專案根內的相對路徑；引擎也收清單，取第一個有 path 的）"
        "——寫成別的形狀會被判 `result.evidence_missing`（2026-12-26 DEC-060）。",
    ],
    workflow.ADJUDICATE: [
        # **承重事實與確定性階梯**（2026-12-31 完整規劃 10.1b）：
        # 高風險工單結案前要說清「壓在哪一個事實上、證明到什麼程度」。
        # **強制升級**（2026-12-31 完整規劃 10.3b 的裁決段）：
        # 同型錯誤第二次出現就必須往上爬一級強制方式，不准再寫一條文件了事。
        #
        # **這一段的長度有硬上限**（裁決棒 1,600 字，`tests/test_prompt_budget.py`
        # 守著）——所以這裡的字數是算出來的，別隨手加句子。
        "高風險工單結案前寫承重事實一句話＋證明等級與依據；"
        "不到三級就明說未證明並寫理由與待證條件，不准把自述寫成證明。"
        "修錯誤工單先查同型錯誤次數與現有強制方式；"
        "第二次起必附 `enforcement_upgrade`，型態逐字沿用既有寫法。",
        "把驗收條件翻成**最小足夠的證明集合**：重用仍然有效的結果，"
        "先跑聚焦檢查再跑寬的閘門。",
        "分清楚四種結果：pass／fail／unavailable／blocked——"
        "「跑不了」不等於「過了」。",
        "證明完成就**立刻停**：不通過時只寫清楚還差什麼，"
        "不要順手擴大範圍或替別人補做。",
        "總判由程式算，不採信自稱。",
    ],
    workflow.REWORK_DESIGN: [
        "交最快達到驗收（priority=fastest）與限制內整體最佳（priority=best）各一案，在 rework_plan 引用退回原因。",
        "同解法設計：追出會碰到的系統、畫兩種形狀、"
        "挑狀態只有一個擁有者的那個；理由從紀錄來。",
        "同樣要**指認具體對象**（檔案／端點／欄位／指令），不可寫空泛建議。",
    ],
    workflow.REWORK_ACCEPTANCE_DESIGN: [
        "同驗收方式設計，但**門檻只能更嚴**、required 不可降級。",
        "選的是**這一輪**的重工解法，不是第一輪的。",
        "同樣要指向具體東西：判準要能照著跑，不是照著想像。",
        "**上一輪為什麼跑不成的原因如果是「需要真實資源」，"
        "這輪就把那條改宣告成 `execution_kind=manual` ＋ `manual_needs` ＋ `manual_how`**"
        "（2026-12-24 DEC-053）——不要再寫成一條跑不成的必驗 check。",
        "**2026-12-25 DEC-058：每條都要填 `needs_user`**（必答）。"
        "上一輪那條要人給端點／資料的 → `needs_user` 寫清楚要什麼、"
        "`execution_kind` 改 `manual` → 它進待人測清單，**開發流程不再卡住**。"
        "自己造得出資料的（本地 mock／暫存 DB／不可連的本地端口）→ 填空字串。",
    ],
    workflow.REWORK_BUILD: [
        "同施工：依對策與這一輪的驗收方式做，先自檢再交。",
        "產出放在你自己的簡稱資料夾裡。",
    ],
}

#: ISSUE 各棒的方法精神（跟工單同一套精神，換成 ISSUE 的情境）。
ISSUE_METHOD_NOTES: Dict[str, List[str]] = {
    workflow.ISSUE_DESIGNING: [
        "至少兩案（跟工單解法設計同一條硬約束；不必分派 SUBAGENT）。",
        "每案照解法設計的方法：追出會碰到的系統、畫兩種形狀、"
        "挑狀態只有一個擁有者的那個、說明為什麼這樣設計。",
    ],
    workflow.ISSUE_HANDLING: [
        "從兩案挑**成本較低、工程量較小**的那個，並寫清楚為什麼。",
        "對策要寫成「要怎麼修」＋「做完怎麼算解決」——"
        "後者必須是可判定的，不能是「看起來好了」。",
    ],
    workflow.ISSUE_BUILDING: [
        "依對策執行；自檢要回答「**對策有沒有生效**」，不是「我做了什麼」。",
        "產出放在你自己的簡稱資料夾裡。",
    ],
    workflow.ISSUE_ADJUDICATING: [
        "用最小足夠的證明集合確認對策是否真的生效："
        "生效 → 結案；沒生效 → 附上實際發生的情況退回。",
        "**退回不是結案**：退回次數會累計，達上限就停下來交由人裁決。",
    ],
}


def method_note(stage: str) -> List[str]:
    """某一棒的方法精神（沒有就回空清單）。"""
    return list(METHOD_NOTES.get(stage) or [])


#: **規則審查段**（2026-12-31 完整規劃 10.3b 的提示詞要求）。
#:
#: **8.2a 的規則審查棒還沒實作**（`rule_candidates` 表都還沒落地）→
#: 這段先以**可渲染的常數**落地，棒次一落地就直接掛上去；
#: 不為它新增棒次（規劃 10.3 的禁止事項：不准新增棒次）。
RULE_REVIEW_NOTES: List[str] = [
    "審查候選時**對照強制機制總帳**（`rule_enforcement`）：候選若與生效列"
    "**同錯誤類別**，判定必須說明是**取代**還是**並存**，不准靜默重複建列。",
    "總帳只登記規則靠什麼強制、豁免到何時、該不該退場；"
    "**不複製**候選的證據與次數。",
]


def render_error_patterns(conn: sqlite3.Connection, limit: int = 50,
                           max_chars: int = 400) -> str:
    """**本專案既有的錯誤型態清單**（10.3b 的裁決提示詞要用）。

    **逐字沿用既有寫法**——填法寫進提示詞，代理就不會自己改寫型態躲計數。

    **最多 50 條**；超過只註明總數。字數另有上限（派工提示詞有硬上限，
    裁決棒尤其緊）——列到用完為止，剩下的只留總數。
    """
    rows = conn.execute(
        "SELECT DISTINCT pattern FROM error_cleanups ORDER BY id DESC").fetchall()
    patterns = [str(row["pattern"] or "") for row in rows if str(row["pattern"] or "")]
    if not patterns:
        return ""
    lines = ["## 本專案既有的錯誤型態（逐字沿用，不要改寫）"]
    used = len(lines[0])
    shown = 0
    for pattern in patterns[:limit]:
        line = "- %s" % pattern
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1
    if len(patterns) > shown:
        lines.append("- （共 %d 條，這裡只列 %d 條）" % (len(patterns), shown))
    return "\n".join(lines)


def render_verification_prompt(checks: List[Dict[str, Any]]) -> str:
    """**驗證段落**（10.5e）：工單狀態機的形式驗證檢查。

    **回傳一段文字，不是整棒提示詞**——由 `engine._create_task_for_state`
    在施工、驗收、裁決三棒的派工提示詞裡插入。

    **沒有任何檢查列時回空字串**——整段不出現，不要印空段落。
    """
    if not checks:
        return ""
    lines = ["## 驗證檢查（改了受檢驗的程式碼就要引用）"]
    lines.extend(
        "- #%s %s（狀態=%s，上次結果=%s）"
        % (item.get("id", ""),
           str(item.get("property_text") or ""),
           str(item.get("status") or ""),
           str(item.get("last_result") or "（沒跑過）"))
        for item in checks)
    lines.append("")
    lines.append("- 改了 `fbf_engine/workflow.py` 或 `fbf_engine/engine.py` 的交件，"
                 "**必須**在 `verification_refs` 引用相關檢查編號。")
    lines.append("- 過期（stale）或還沒示範能失敗的檢查**不准引用**；"
                 "先跑 `fbflow_verification_run` 重跑通過再引用。")
    lines.append("- **不准為了讓檢查通過而改弱性質文字**；改性質要人批准："
                 "`fbf.py verification approve-property --id <編號> --reason \"<理由>\"`。")
    lines.append("- 範圍只到**工單狀態機**；不要自己新增其他模組的檢查。")
    return "\n".join(lines)


#: **岔路記列固定句**（2026-12-31 完整規劃 10.6e 逐字照抄）。
#:
#: 設計、施工、裁決三棒的派工提示詞**各加這一句**（其他段落不要動）。
LOG_DECISION_REMINDER = (
    "遇到岔路決定（選案、改範圍、放棄某條路）時，先用 "
    "`fbflow_execution_log_append` 記一列：決定、理由、證據指標；"
    "證據指標只能用 `commit:`、`file:路徑:行號`、`artifact:路徑` 三種格式。")


def render_execution_log_prompt(reconciliation: List[Dict[str, Any]],
                                log_rows: List[Dict[str, Any]]) -> str:
    """**結案判定棒的紀錄段落**（2026-12-31 完整規劃 10.6e）。

    內容順序寫死（規格 10.6e）：
    1. 本輪紀錄全文（未被取代的列；超過 100 列帶最近 100 列並註明總數與截斷）。
    2. 對帳清單逐項帶入（編號、事項、已記判定與近似註明）。
    3. 交件 `log_reconciliation` 欄位格式與三選一定義。
    4. 漏記補列的寫法。
    5. 跨模型審查要求與「無需注意」合法值。
    6. 只追加提醒。
    """
    rows = list(log_rows or [])
    lines = ["## 本輪決策紀錄（只追加）"]
    total = len(rows)
    shown = rows[-workflow.LOG_PROMPT_ROW_LIMIT:] if total > workflow.LOG_PROMPT_ROW_LIMIT else rows
    if not shown:
        lines.append("（本輪還沒有任何紀錄列）")
    lines.extend(
        "- #%s｜%s｜工單：%s｜決定：%s｜理由：%s｜證據：%s｜結果：%s"
        % (row.get("id", ""), row.get("stage") or "（未標）",
           row.get("work_id") or "-", row.get("decision") or "-",
           row.get("reason") or "-", row.get("evidence_ref") or "-",
           row.get("outcome") or "-")
        for row in shown)
    if total > len(shown):
        lines.append("- （本輪紀錄共 %d 列，這裡只帶最近 %d 列——**已截斷**，"
                     "前面 %d 列沒帶）" % (total, len(shown), total - len(shown)))

    lines += ["", "## 結案對帳（漏記的岔路要補記）"]
    if not reconciliation:
        lines.append("（本輪沒有要對帳的事項）")
    for item in reconciliation:
        lines.append("- %s｜%s｜%s｜已記判定：%s"
                     % (item.get("key", ""), item.get("title", ""),
                        item.get("detail", ""),
                        "是" if item.get("logged") else "否"))
    lines.append("「已記判定」是**近似判定**（引擎用工單編號與決定關鍵字比對）"
                 "——**逐項確認**，不要照抄。")

    lines += [
        "",
        "## 交件欄位：log_reconciliation（結案必填）",
        "陣列**逐項對應上面每一個 key**，每筆 {key, status, log_id, backfill, reason}：",
        "  status=\"logged\"：已有紀錄 → log_id 填那一列編號。",
        "  status=\"backfilled\"：漏記，現在補 → backfill 物件 "
        "{stage, work_id, decision, reason, evidence_ref}。",
        "  status=\"not_a_decision\"：這一項不是岔路決定 → reason 必填（寫為什麼不是）。",
        "",
        "**漏記怎麼補**：backfill 的 reason 要寫「結案對帳補記」並附上**原決定時間**；"
        "證據指標照常驗（`commit:`／`file:路徑:行號`／`artifact:路徑`），"
        "不准因為是補記就放寬。引擎會把 stage 改寫成 `reconciliation`、"
        "outcome 寫 `backfilled`。",
        "",
        "## 跨模型審查（結案前必做）",
        "- **找另一個模型**審本輪紀錄（不准自己審自己）。",
        "- 審查列形狀：stage='review'、work_id 留空、"
        "decision='跨模型審查：<審查者模型名>'、reason 寫需注意段落清單、"
        "outcome 只能是 pass／attention。",
        "- reason 沒有要注意的段落時要**恰好**寫「無需注意」四個字"
        "（多一個字少一個字都不算），outcome 寫 pass。",
        "- **最新一列審查必須是 pass 才准結案**；發現要注重的地方先處理，"
        "再寫一列新的 pass 審查列（不要改舊的）。",
        "- 用 `fbflow_execution_log_review` 寫審查列。",
        "",
        "## 只追加提醒",
        "紀錄寫錯了**不准改、不准刪** → 補一列新的（`supersedes_id` 指向舊列），"
        "舊列留著。紀錄**永久留存可查**，造假也查得到。",
    ]
    return "\n".join(lines)


def issue_method_note(state: str) -> List[str]:
    """ISSUE 某一棒的方法精神。"""
    return list(ISSUE_METHOD_NOTES.get(state) or [])


# ---------------------------------------------------------------- UUID

def hash_uuid(uuid_value: str) -> str:
    """UUID 的雜湊。**資料庫只存這個，不存明文。**"""
    return hashlib.sha256((uuid_value or "").encode("utf-8")).hexdigest()


def check_uuid(conn: sqlite3.Connection, session_id: str, uuid_value: str) -> bool:
    """核對 UUID。**這是附加校驗，不是主證據**（主證據是 host 綁定）。

    規格第 7 節：「session UUID **若保留**，只在該 session 私有提示詞中交付」。
    所以：
    - 這個 session **沒登記** UUID → 不要求帶（host 綁定已足以證明身分）。
    - 這個 session **登記了** UUID → **必須帶，而且要對**。
      帶空值不算數——那等於放棄了這個 session 唯一的秘密。
    """
    row = conn.execute(
        "SELECT uuid_sha256 FROM roles WHERE session_id = ?", (session_id,)).fetchone()
    if row is None or not row["uuid_sha256"]:
        return True
    if not uuid_value:
        return False
    return row["uuid_sha256"] == hash_uuid(uuid_value)


def issue_uuid(conn: sqlite3.Connection, session_id: str) -> str:
    """產生並登記這個 session 的 UUID。**明文只回傳一次，不落地。**"""
    import secrets
    value = secrets.token_hex(16)
    conn.execute(
        "UPDATE roles SET uuid_sha256 = ? WHERE session_id = ?",
        (hash_uuid(value), session_id))
    return value


# ---------------------------------------------------------------- 渲染

def contract_lines(contract: Dict[str, Any], brief: bool = False) -> List[str]:
    """把交件契約渲染成提示詞用的行。

    **來源是 `workflow.stage_contract`／`issue_stage_contract`**——守衛看的是
    同一份，提示詞只負責把它寫成人看得懂的樣子。

    **不印狀態名稱**：契約只說「這一棒要交什麼」，不說這張單現在到哪。
    現況由角色自己呼叫 `fbflow_read` 查（spec：提示詞不帶工作狀態）。

    **`brief=True`＝精簡版**（使用者裁決 2026-11-25）：
    **送進 session 的只有提示詞，工作狀態留在磁碟上**。
    完整版（每欄的標準、範例、長說明）是**規格文件**，
    角色要讀時用 `fbflow_read` 的 `contract` → `field_specs` 自己取——
    不在每則派工裡重複貼一份（實測派工中位 1,843 字元，
    其中八成是欄位標準與範例；貼太多會擠爆對話上下文，
    也讓「模型端內容被安全篩選擋下」更容易發生）。
    精簡版**保留欄位名、型別與結構要求**——agent 至少知道要交哪些欄位。
    """
    lines: List[str] = []
    required = contract.get("required") or []
    specs = contract.get("field_specs") or {}
    if required:
        lines.append("要交的（payload 的頂層欄位）：")
        for field in required:
            spec = specs.get(field) or {}
            if brief:
                # **保留「型別＋短規則」**：agent 至少要知道能填什麼值
                # （實測被退的就是「solutions 至少 2 案」這種規則——
                # 規則不在提示詞裡，agent 就不會照做）。
                # **範例與長說明留在磁碟**（`fbflow_read` 的 contract）。
                detail = str(spec.get("kind", "欄位"))
                # **合法值取代型別**（2026-11-26）：`action` 的型別是
                # 「text」，但角色真正需要知道的是能填 close／rework／review。
                # 用合法值換掉「text」——**不變長**，卻少一次退件。
                values = workflow.allowed_values_of(field, spec)
                if values:
                    detail = values
                standard = workflow.standard_of(field, spec)
                rule = standard.split("；", 1)[1] if "；" in standard else ""
                if values and "（" in rule:
                    # **合法值已經列了，括號補充就不必再貼一次**
                    # （`rework_type` 帶合法值又帶「英文也接受」＝同一件事講兩次）。
                    rule = rule.split("（", 1)[0].strip()
                if rule and len(rule) <= 80:
                    detail += "；%s" % rule
                elif rule:
                    detail += "（規則見 contract.field_specs）"
                if spec.get("min_items"):
                    detail += "；至少 %d 項" % int(spec["min_items"])
                if spec.get("item_fields"):
                    detail += "；每項欄位：%s" % ", ".join(spec["item_fields"])
                lines.append("- %s（%s）" % (field, detail))
                continue
            lines.append("- %s（%s）" % (field, spec.get("kind", "欄位")))
            standard = workflow.standard_of(field, spec)
            if standard:
                lines.append("    標準：%s" % standard)
            example = workflow.example_of(field)
            if example:
                lines.append("    範例：%s" % example)
            if spec.get("min_items"):
                lines.append("    至少 %d 項" % int(spec["min_items"]))
            if spec.get("item_fields"):
                lines.append("    每項欄位：%s" % ", ".join(spec["item_fields"]))
            if spec.get("note") and spec["note"] not in standard:
                lines.append("    %s" % spec["note"])
    else:
        lines.append("這一棒沒有要交的欄位。")
    lines.append("**表單以外的欄位是附加項**——引擎不檢查。")
    # **payload 必須是「物件」**（2026-12-01 live 實測）。
    #
    # 實測：WORKER 交 W-010 時把 payload **序列化成字串**送出 →
    # 引擎的工具層回「INPUT-INVALID：payload 必須是物件」→ 它誤判成
    # 「某些符號（×、…、—、／、§）會壞掉」，於是反覆用不同字元試探，
    # 每次退件都燒掉一版 → 退件上限用光 → 整張單停擺。
    #
    # **那個錯誤訊息跟符號無關**（那是型別檢查）——但提示詞本來就該講清楚
    # payload 的形狀，這裡明講（**一句就好**：派工提示詞有硬字數上限，
    # adjudicate 棒滿版的預算只剩幾十字）。
    lines.append("")
    lines.append("**payload 必須是 JSON 物件**（不要先 json.dumps 成字串）。")
    if contract.get("required_note"):
        lines.append("")
        lines.append(contract["required_note"])
    handoff_fields = contract.get("handoff_fields") or []
    if handoff_fields:
        lines.append("")
        # **八欄壓成一行**（2026-11-26）：派工提示詞有 1,500 字硬上限，
        # adjudicate 棒本來就會超標。欄位名一個都不能少（缺欄會被退件），
        # 但不需要一個欄一行。
        lines.append("另外附上 handoff（八欄，缺了會被退件）：%s"
                     % "、".join(handoff_fields))
    return lines


def render_session_prompt(conn: sqlite3.Connection, session_id: str,
                          project_code: str = "") -> str:
    """渲染**這個 session** 的私有提示詞。"""
    row = conn.execute(
        store.SQL_ROLE_BY_SESSION, (session_id,)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM roles WHERE role = ? ORDER BY created_at LIMIT 1",
            (session_id,)).fetchone()
    role = (row["role"] if row else "") or ""
    short_name = (row["short_name"] if row else "") or ""

    task = conn.execute(
        "SELECT * FROM tasks WHERE assigned_session = ? AND status = 'open'"
        " ORDER BY created_at DESC LIMIT 1", (session_id,)).fetchone()

    lines: List[str] = []
    lines.append("# FBF ENGINE — 你的工作契約")
    lines.append("")
    lines.append("版本：FBF_ENGINE_MCP v1")
    lines.append("")
    lines.append("## 你是誰")
    lines.append("- session_id: %s" % session_id)
    lines.append("- 角色: %s" % role)
    lines.append("- 簡稱: %s" % short_name)
    if project_code:
        lines.append("- 專案代碼: %s" % project_code)
    lines.append("")
    lines.append("## 你的 UUID（只有你知道，別人看不到）")
    lines.append("- 這是寫入工具的附加校驗。**不要寫在任何檔案裡。**")
    lines.append("- 每次呼叫寫入工具時帶在 `session_uuid`。")
    lines.append("")
    lines.append(workflow.SESSION_IDLE_RULE)
    lines.append("## 角色規則")
    lines.extend("- %s" % rule for rule in ROLE_RULES.get(role, []))
    lines.append("")
    lines.extend(rule_lines())
    lines.append("")

    if task is not None:
        work = store.fetch_work(conn, task["work_id"]) if task["work_id"] else None
        lines.append("## 你現在這一棒")
        lines.append("- task_id: %s" % task["id"])
        if work is not None:
            work_dict = dict(work)
            lines.append("- work_id: %s" % work["id"])
            lines.append("- 搭配的專案 SKILL：%s" % (work_dict.get("skill") or "（未指定）"))
        lines.append("")
        lines.append("### 這一棒要交的東西")
        contract = {}
        if task["issue_id"]:
            contract = workflow.issue_stage_contract(task["stage"] or "")
        elif task["stage"]:
            contract = workflow.stage_contract(task["stage"])
        if contract:
            lines.extend(contract_lines(contract, brief=True))
        else:
            lines.append("（沒有待交的欄位）")
        lines.append("")
        lines.append("工單內容、驗收方式、既有解法在 `fbflow_read` 的正本快照裡；"
                     "**每一欄的標準與範例也在那裡**"
                     "（`contract` → `field_specs`）——不要靠猜，交件前照它填。")
        lines.append("")
        lines.append("### 交接檔（交件時要附上，欄位固定八欄）")
        lines.extend("- %s" % field for field in HANDOFF_FIELDS)
        lines.append("")
        lines.append("### 怎麼交")
        lines.append("用 MCP 工具回報，不要用 CLI：")
        lines.append("  fbflow_report_work(task_id, work_id, expected_version, payload, message_id)")
        lines.append("  payload 必須含派工提示詞列出的每一個欄位，外加 `handoff`。")
        lines.append("  expected_version 用 fbflow_read 讀到的版本；stage 可留空"
                     "（引擎依 task_id 判斷這一棒）。")
        lines.append("  message_id 必須是**這一輪平台新產生的**那個訊息 id"
                     "（每次交件都要新的，**不可沿用上一輪的**——"
                     "沿用會被引擎以 receipt.message_reused 退件）。")
        lines.append("  **被退件時**：引擎會用**新的 task 與新的 message_id** 重新派"
                     "給你 → 照抄**新**提示詞裡的那兩個值，不要沿用舊的。")
        lines.append("")
        lines.append("### 讀正本")
        lines.append("  fbflow_read(target_kind=work, target_id=%s)" % (work["id"] if work else ""))
        lines.append("  fbflow_status()")
    else:
        lines.append("## 你現在沒有待交的工作")
        lines.append("結束本輪回覆，等待 MCP 傳入派工提示詞。")
    return "\n".join(lines)


def render_grill_prompt(task_id: str, project_root: str = "",
                        pending_requirements: Optional[List[str]] = None,
                        target_requirement: str = "") -> str:
    """專案啟動 → 生成工單前的 GRILL ME 派工提示詞（給 PLANNER）。

    四段中的第 2 段：分析專案文件 → **事前驗尸（倒推 3 個死因）** →
    釐清範圍／目標／產出 → **用自己的話複述** → 問使用者是否同意。
    **不建工單**——工單要等人類 `requirement confirm`（同意）之後才生成。

    `pending_requirements`＝**目前還沒訪談過的需求 id 清單**
    （2026-12-29 決策 2）→ 提示詞要把它交給 PLANNER，
    讓它**一次問完**並在 `covers` 裡宣告這一場涵蓋了哪幾條。

    `target_requirement`＝**這一棒要訪談的那條需求**
    → 提示詞要明講「這一棒就是為了訪談它，請在 `covers` 裡涵蓋它」
    （漏了它 → 那一條需求會被再派一棒；連續 3 次沒涵蓋 → 引擎停止重派、
    等人手動補訪談紀錄）。
    """
    documents = []
    if project_root:
        documents.extend(name for name in ("AGENTS.md", "PROJECT.md", "README.md", "spec.md") if os.path.isfile(os.path.join(project_root, name)))
    lines = [
        "【FBF ENGINE 專案啟動 · GRILL ME 派工】",
        "task_id: %s" % task_id,
        "stage: %s" % workflow.STAGE_GRILL,
        "role: PLANNER",
        "",
        "這是專案啟動的第 2 段（共 4 段）。**還不能生成工單。**",
        "",
        "## 你要做的事（GRILL ME）",
        "先讀這個專案裡的任務／需求文件（路徑：%s）。" % (project_root or "專案根目錄"),
        "根目錄現有的常用文件：" + ("、".join(documents) or "未列出") + "。優先核對使用者指定的資料。",
        "1. 草擬規格：依現有資料建立或更新同一份功能規格草稿，"
        "涵蓋目標、範圍、具體交付物與可驗證的完成條件。將未決事項標在草稿中。",
        "2. **事前驗尸（Pre-mortem）**：先假設這個需求**六個月後徹底失敗**，"
        "毫不留情地倒推**最致命的 3 個死因**——每個死因都要寫成"
        "「什麼事會讓這整件事歸零」，不准客氣、不准只挑技術風險。"
        "接著跟使用者討論出**解決這些死因的對策**：每一個死因都要對應到"
        "**一條要問使用者的問題**或**一條成功條件**。"
        "**把 3 筆死因與對策放進 fbflow_requirement_draft 的 premortem**"
        "（沒填滿 3 筆、對策空白，引擎會退件；需求沒倒推過死因，"
        "人類也不能確認它）。",
        "3. 釐清歧義：只追問仍會影響範圍、結果或驗收的歧義——"
        "**先問那 3 個死因對應的問題**。"
        "已清楚的項目直接沿用；沒有實質缺口就跳過提問。"
        "**一輪問一組**：把現在能問的問題一次列出來（編號 Q1/Q2…、每題附你的建議答案），"
        "等使用者回答；每輪的回答會解開新的問題 → **下一輪再問**。"
        "**事實自己查**（環境／檔案／工具）——查得到就不要問人。"
        "並把使用者的答案回寫到同一份草稿。",
        "4. **問清楚驗證邊界要切到哪一層**（這是需求的一部分，不是細節）："
        "邏輯（程式分支與防護行為正確，mock 可驗）／"
        "鏈路（上游真的收件、下游真的執行，必須真打）／"
        "產出（真產出的人眼可感知品質，必須真打＋人工看）。"
        "含「history 真的回 X」「API 真的收到」「隊列真的有」字樣的是鏈路層，"
        "mock 驗不了它。**把答案放進 fbflow_requirement_draft 的 validation_layers**。",
        "5. 檢查規格：檢查規格是否完整、明確、一致且可驗證，"
        "依工作檢查適用的例外與邊界。若找到實質缺口，回到釐清步驟 並更新草稿後重查。"
        "這份清單只檢查需求品質，由審閱者確認；實作驗收方式留待 acceptance_design。",
        "   沿用專案的需求文件；沒有既有位置時在對話中整理同一份草稿。",
        "6. 規格清楚後，用**自己的話**複述目標、範圍、交付物與完成條件。"
        "用 fbflow_requirement_draft 儲存草稿，將需求 ID 和版本一起交給使用者確認。若有規格檔，附上路徑。"
        "複述時**也要把 3 個死因與對策講出來**——使用者要確認的是他看過的那一版。",
        "   複述完，明確問使用者：「以上理解是否同意？同意後才會生成工單。」",
        "",
        "## 禁止",
        "- 不要用 fbflow_work_create（需求未經人類確認前不得建工單）。",
        "- 不要直接讀寫正本資料庫——一切走 MCP 工具。",
        "- 使用者還沒說同意，就不要往下走。",
        "- **不准跳過事前驗尸**——三個死因沒倒推過，草稿就存不進去。",
        "",
        "## 給人類的四段說明",
        "段 1：三個角色席位加入（join 已建 P1／T1／W1；session 認領或 tick 自動 enroll）。",
        "段 2：你現在這一段——GRILL ME 訪談"
        "（倒推 3 個死因 → 一輪問一組 frontier → 訪談交件）。",
        "      **訪談結束由你判斷**：frontier 空了就交件。",
        "段 3：設計決策回報（**下一棒**）——把你在訪談裡想到、"
        "但需求裡沒寫的東西交給人看。",
        "段 4：人類跑 `fbf.py requirement confirm --id <需求 ID> --version <草稿版本>` 後，",
        "      engine 才生成工單、走 design→…→closed。",
        "",
        "## 訪談怎麼收尾（2026-12-29 新增）",
        "訪談是**多輪**的：一輪問一組（frontier），使用者回答後會解開新的問題 → 下一輪再問。",
        "**結束條件：frontier 空了才收工**——每個分枝都走過、每個事實都查過、沒有靜默假設。",
        "**訪談結束由你判斷**：frontier 空了就交件——"
        "**引擎不會替你判斷「夠不夠」**（它沒有智能，只驗形狀與資料有沒有寫錯）。",
        "還沒問完的點放進 `open`；你當成真的、但使用者沒講過的假設放進 `assumptions`——"
        "**這兩項不會擋你收尾**（結束由你判斷），"
        "但**人會在確認需求之前看到你寫的東西**"
        "→ **誠實寫出來，不要藏**。",
        "",
        "**一次訪談可以涵蓋多條需求（2026-12-29 決策 2）**：",
        ("目前有 %d 條需求還沒訪談過：%s。"
         % (len(pending_requirements), "、".join(pending_requirements)))
        if pending_requirements else
        "目前沒有已建的需求（這是專案層級的第一次訪談）。",
        # **這一棒有指定目標需求** → 明講要涵蓋它（2026-12-29 使用者指示：
        # 漏了它 → 那一條需求會被再派一棒；連續 3 次沒涵蓋 → 引擎停止重派）。
        ("**這一棒就是為了訪談 %s**——請務必把它放進 `covers`。"
         "（漏了它 → 那一條需求會被再派一棒訪談；連續 3 次都沒涵蓋 → "
         "引擎就停止重派了，等人手動補訪談紀錄。）" % target_requirement)
        if target_requirement else
        "（這是專案層級的訪談：沒有指定的需求 → `covers` 可以是空陣列。）",
        "**請一次問完**（不要把同一場訪談拆成很多場），"
        "並在訪談紀錄的 **`covers`** 裡宣告這一場涵蓋了哪幾條需求 id。",
        "**`covers` 必填**（陣列；可以是空陣列——那是專案層級的第一次訪談）；"
        "列到不存在的需求 id → 退件 `grill.cover_unknown`；"
        "這一棒被派去訪談的那條需求沒被涵蓋 → **不擋你收尾**，"
        "但那一條需求下一趟會再被派一棒訪談（它還是「未確認且未訪談」）。",
        "",
        "**`answer` 要逐字引用使用者的回話**——不是你的轉述、不是「使用者同意」"
        "四個字；使用者只回了「同意」就照樣寫「同意」，"
        "（人看得見那只是同意 → 他自己會判斷）。",
        "**不要把自己的建議原樣寫成使用者的回答**——"
        "若使用者真的照你的建議回，寫他的**原話**（例如「同意」），"
        "不要貼上你的建議原文（引擎會把這種題目記成不誠實訊號，"
        "讓人在確認前看到）。",
        "",
        "交件方式：訪談結束（frontier 空）要呼叫 "
        "**fbflow_grill_notes_complete(task_id, interview)**，"
        "interview 依契約形狀（covers／rounds／questions／open／assumptions）；"
        "**`open` 與 `assumptions` 必須是陣列**"
        "（不為空**不會擋你收尾**，但人會在確認之前看到裡面寫了什麼）。",
        "訪談紀錄會存進正本（journal）＋ **寫進 `covers` 裡的每一條需求**"
        "→ **需求沒有訪談紀錄就不能被確認**。",
        "",
        "**交件之後（這一步不能跳）**：把訪談紀錄的**題目 ＋ 使用者的原話**"
        "**摘要寫給使用者看**，並提醒他：確認之前可以看全文"
        "（`fbf.py requirement interview --id <需求 ID>`）。",
        "**「引擎管下限，模型管上限」**（2026-12-29 使用者指示）：",
        "**下限由引擎守**：它會擋「沒交訪談紀錄」「形狀不對」「答案空白」——"
        "這些是資料錯誤，改一次就能過。",
        "**上限是你的責任**：問多深、追到什麼程度、什麼算徹底，"
        "引擎管不了也管不著，只有你能判斷。"
        "**它不會替你決定「夠了」**——所以沒問完就別收尾；"
        "使用者回答得含糊時，**追問是你的事**（那是上限，不是下限）。",
        "（`open`／`assumptions` 不會擋你收尾，"
        "但**人會在確認之前看到你寫了什麼**——那是把上限的線索交給人看，"
        "不是引擎在替你判斷。）",
        "",
        "訪談契約（標準形狀）：%s" % workflow.INTERVIEW_CONTRACT["standard"],
        "範例：",
        workflow.INTERVIEW_CONTRACT["example"],
        "",
        "人類同意後由人類跑 requirement confirm；engine 會關掉這張 grill task。",
        "",
        "讀正本（唯讀）：",
        "  fbflow_status()",
        "",
    ]
    lines.extend(rule_lines())
    lines.append("")
    lines.append(workflow.SESSION_IDLE_RULE)
    return "\n".join(lines)


def design_notes_stalled_warning(
        stalled: Optional[List[Dict[str, Any]]] = None) -> List[str]:
    """**設計決策回報卡住的警告段**（規劃 §2.4c）。

    **由引擎組裝，不寫死在提示詞裡**：卡住的是哪幾條需求、派了幾次，
    都是當下的事實 → 寫死只會寫出一個過期的數字。

    沒有卡住的需求 → 回傳空清單 → **呼叫端不要插這一段**
    （不要印空段落）。
    """
    items = list(stalled or [])
    if not items:
        return []
    lines = [
        "## ⚠ 設計決策回報未完成（卡住）",
        "**下面這些需求的設計決策回報一直沒完成**（引擎已停止重派，"
        "免得無限迴圈）：",
    ]
    for item in items:
        rid = item.get("requirement_id") or ""
        count = item.get("dispatches") or 0
        lines.append(
            "- 需求 %s 的設計決策回報未完成（已派 %d 次），"
            "拆單時自行留意未決事項，工單內容要標明假設。" % (rid, count))
    lines.append("**不要自己猜那些需求的設計決策是什麼**——"
                 "照上面的未決事項處理，並在工單的 content 寫明你假設了什麼。")
    return lines


def render_design_notes_prompt(task_id: str, project_root: str = "",
                               requirements: Optional[List[str]] = None,
                               late: Optional[List[str]] = None,
                               stalled: Optional[List[Dict[str, Any]]] = None) -> str:
    """**設計決策回報**關卡（給 PLANNER）——GRILL ME 之後、拆單之前。

    使用者指示（2026-12-29）：「不要動 GRILL ME，在 GRILL ME 完成後、
    要進下一階段前，多加這一關」。

    **這一關沒有 payload 格式要背**——它的產出是**給使用者看的清單**，
    所以提示詞直接寫清楚「要分析什麼、寫成什麼樣、寫給誰看」。

    `requirements` ＝ 這一棒處理哪幾條需求；`late` ＝ 裡面哪些是
    **事後補報**（需求已經拆成工單了，但設計決策還沒回報過）。

    `stalled` ＝ **別的需求卡在這一關**（派太多次沒回報，規劃 §2.4a）→
    這裡帶警告段，讓 PLANNER 知道那些需求的設計決策還沒有人回報。
    """
    documents = []
    if project_root:
        documents.extend(name for name in ("AGENTS.md", "PROJECT.md", "README.md", "spec.md") if os.path.isfile(os.path.join(project_root, name)))
    requirements = list(requirements or [])
    late = set(late or [])
    lines = [
        "【FBF ENGINE 設計決策回報】",
        "task_id: %s" % task_id,
        "stage: %s" % workflow.STAGE_DESIGN_NOTES,
        "role: PLANNER",
        "",
        "**GRILL ME 訪談已完成**（PLANNER 判定結束；**需求可能還等你確認**）——"
        "這一棒不建工單，只做下面這一件事。",
        "",
        "## 這一棒處理哪幾條需求",
    ]
    if requirements:
        lines.append("需求：%s。" % "、".join(requirements))
        if late:
            late_ids = [rid for rid in requirements if rid in late]
            # **單複數要對**（2026-12-29）：decompose 進行中可能同時來好幾條需求
            # → 一律寫「那條需求…它的」會讀成文法怪异的句子。
            if len(late_ids) == 1:
                body = ("那條需求已經拆成工單了，但它的設計決策還沒有人回報過"
                        " → 這一棒把那份紀錄補上。")
            else:
                body = ("那些需求已經拆成工單了，但它們的設計決策還沒有人回報過"
                        " → 這一棒把那些紀錄補上。")
            lines.append("其中 %s 是**事後補報**：%s" % ("、".join(late_ids), body))
    else:
        lines.append("（沒有指定 → 把這個專案已確認的需求都看一次。）")
    warning = design_notes_stalled_warning(stalled)
    if warning:
        lines.append("")
        lines.extend(warning)
    lines += [
        "",
        "## 你要做的事",
        "從剛剛 grill me 的過程中以及提供給你的規格書，文件等，"
        "分析一下有沒有你想到、但我的提示詞裡沒提到的品味與設計決策。"
        "把它們輸出給我，並附上你針對每一項考慮過的其他選項。",
        "（上面是使用者逐字給你的指示；「我」＝使用者。）",
        "",
        "## 怎麼做",
        "- **先讀**：fbflow_status()（需求清單）、"
        "fbflow_read(target_kind=requirement, target_id=<需求 id>)"
        "（**裡面有這一場訪談的紀錄**，包含使用者逐字的回答），"
        "以及專案根目錄的規格書與文件（%s）。"
        % ("、".join(documents) or "專案根目錄既有文件"),
        "- **來源有兩個，兩個都要看**：剛剛 GRILL ME 的訪談過程"
        "（你問過、我答過、你推敲過的），以及提供給你的規格書與文件。"
        "**訪談裡沒寫進草稿、文件裡也沒寫的**——那些就是這一關要找出來的東西。",
        "- **每項寫三段**：**決策是什麼** ／ **為什麼這樣選** ／ "
        "**考慮過但沒選的選項與取捨**（其他選項要具體，"
        "寫得出「也考慮過 X，但因為 Y 沒選」，不是「也想過別的」）。",
        "- **沒有符合條件的就明講「沒有」**——不要為了交差編造。"
        "編出來的決策會誤導後面的施工。",
        "- **輸出給使用者**：這份清單直接寫在這一回覆裡（使用者要看到它）。",
        "",
        "## 交件",
        "呼叫 fbflow_design_notes_complete(task_id, notes)："
        "notes 放你給使用者的那份清單原文"
        "（引擎會把它存進 journal，正本留下痕跡）。"
        "呼叫之後這一棒就結束；**人看完你的清單、跑 requirement confirm 之後**，"
        "下一段（拆單）才會被派。",
        "**人會在確認需求之前看到你這份清單**——所以寫給人看，不是寫給引擎看。",
        "",
        "讀正本（唯讀）：",
        "  fbflow_status()",
        "",
    ]
    lines.extend(rule_lines())
    return "\n".join(lines)


def render_decompose_prompt(task_id: str, project_root: str = "",
                            stalled_design_notes: Optional[List[Dict[str, Any]]] = None) -> str:
    """四段啟動的第 4 段（給 PLANNER）：人類已同意 → 開始分解並生成工單。

    這一段在 grill 收掉、需求已確認之後派：PLANNER 照三句話原則把
    已確認需求拆成工單，並用 `fbflow_work_create` 建出第一張工單。
    **建出工單後引擎會自動收掉這張 task**——不需要人工結案。

    實測踩過的坑：模型讀完 `fbflow_status` 看到「目前沒有任務」就收工，
    回頭問人類「標題要什麼」。因此本段**明確禁止**回頭問人，也禁止
    在工單建完前結束回合。

    `stalled_design_notes` ＝ **卡在設計決策回報的需求**（規劃 §2.4c）
    → 有就帶警告段：拆單放行了，但那些需求的未決事項要標明假設。
    """
    confirmed = _confirmed_requirements(project_root)
    lines = [
        "【FBF ENGINE 工單生成派工】",
        "task_id: %s" % task_id,
        "stage: %s" % workflow.STAGE_DECOMPOSE,
        "role: PLANNER",
        "",
        "人類已確認需求（四段啟動的第 4 段開始）。**這張 task 本身就是你的任務。**",
        "",
    ]
    if confirmed:
        lines.append("本專案**已確認的需求**（requirement_id 就用這些，不必再查、不必問人）：")
        for req in confirmed:
            lines.append("  - %s：%s" % (req["id"], _one_line(req.get("text") or "")))
            criterion = _one_line(req.get("success_criterion") or "")
            if criterion:
                lines.append("    完成條件：%s" % criterion)
        lines.append("")
    else:
        lines.append("⚠️ 目前查不到已確認需求；請先呼叫 fbflow_status() 確認，若仍為空，")
        lines.append("   表示人類尚未 requirement confirm——回報這個狀況並結束，不要自己補需求。")
        lines.append("")
    warning = design_notes_stalled_warning(stalled_design_notes)
    if warning:
        lines.extend(warning)
        lines.append("")
    lines += [
        "本輪你必須自己完成下面三件事，不准回頭問人類"
        "（**唯一的例外**：需求的驗證層級寫得不夠清楚——見下面第 4 點）：",
        "1. 需求 id 已列在上方；需要全文就呼叫 fbflow_read(target_kind=requirement, target_id=<id>)。",
        "2. 依三句話原則把需求拆成工單（通常 1–5 張）：",
        "   依使用者可觀察的結果拆單，先建前置工單，再將其 ID 填入後續工單的 depends_on。",
        "   一件工單要能用三句話描述完（標題、目標、交件方式）；描述不完就再拆。",
        "   一張工單＝一條端到端可驗收的垂直切片。",
        "   **單張工單的施工時間原則上不超過 30 分鐘**——這是判斷依據不是硬門檻，",
        "   拆不動就明講：在 content 寫清楚預估超過 30 分鐘與原因，不要硬拆成假的兩張。",
        "   **實測依據**：988 頁那張單獨燒掉全案 81.9% 的 token、跑了 182 分鐘；",
        "   12 頁的試點單只要 15 分鐘（量差 13 倍，工單數只差 1 張）。",
        "   " + workflow.BIG_FILE_ESTIMATE_NOTE,
        "3. 逐張呼叫 fbflow_work_create 建工單：",
        "   - title：這個工單叫什麼（動詞＋對象）",
        "   - requirement_id：第 1 步拿到的已確認需求 id（必填，不可留空）",
        "   - content：用自己的話寫清標題／目標／交件方式",
        "   - expected_outputs：具體結果清單；指定必交檔案時使用 {\"path\": \"相對路徑\"}。",
        "   - depends_on：必須先結案的既有工單 ID 清單。",
        "   - milestone_id：沒有里程碑就傳空字串",
        "   - **validation_layers：這張單驗哪幾層**（logic／chain／output）",
        "   - **layer_ownership：需求宣告但這張單不驗的層，歸屬哪張單**"
        "（{\"chain\": \"W-011\"}）——沒有歸屬＝責任真空，引擎會擋。",
        "",
        workflow.VALIDATION_LAYER_NOTE,
        "",
        "4. **逐條核對驗收層級**：每條 check 標明驗哪一層、用什麼方式取證"
        "（mock／真打／人工看）。**需求的 success_criterion 沒把層級寫清楚**"
        "（鏈路字樣卻只宣告邏輯層、或某層沒歸屬）→ **不要自己猜**："
        "停下切單，回頭發動 GRILL 補訪談（草稿版本 +1、USER 重新確認後才繼續拆）。",
        "",
        "**相依工單怎麼讓它們並行（重要）**：",
        "- 若 B 真的需要 A 的**產出**才能做 → depends_on=[A]，B 等 A 結案。",
        "- 若 B 只需要 A 的**介面／資料格式**就能先做 → 不要用 depends_on 把它卡死，",
        "  改用 contract_on={\"A\": \"契約摘要\"}：契約摘要寫清楚 A 會產出的介面、",
        "  欄位、資料格式或假產出（DUMMY）。**這樣 B 不用等 A 結案就能開工。**",
        "- 用了 contract_on 就**必須另外開一張「一致性比對」工單**（depends_on 列出",
        "  全部相關工單），在真實產出都出來後比對——沒有這張比對單，",
        "  DUMMY 與真實產出的落差會沒人發現。",
        "",
        "**絕對禁止**（實測踩過的錯誤，不要重犯）：",
        "- 禁止問人類「標題要什麼／需求 id 是什麼／內容要什麼」——所有資訊你都可以從",
        "  fbflow_status()／fbflow_read() 與專案文件自己取得。",
        "- 禁止只列出分解步驟就結束回合——必須真正發出 fbflow_work_create 呼叫。",
        "- 禁止用 python 直寫 SQLite 或呼叫 fbf.py CLI——建工單的唯一通道是 MCP 工具。",
        "- 禁止在工單建完前結束回合；本輪唯一正常的結束方式是「所有工單都已建立」。",
        "",
        "建完後呼叫 fbflow_decompose_complete(task_id)，引擎核對需求覆蓋後才放行派工。",
        "",
        "讀正本（唯讀）：",
        "  fbflow_status()",
        "  fbflow_read(target_kind=requirement, target_id=<需求 id>)",
    ]
    lines.extend(rule_lines())
    return "\n".join(lines)


def render_capacity_prompt(task_id: str, advisory_id: str, project_root: str = "",
                           idle_roles: Optional[List[str]] = None,
                           blocked_works: Optional[List[str]] = None,
                           question: str = "") -> str:
    """**產能諮詢**的派工提示詞（給 PLANNER）——2026-12-04 DEC-025。

    **這一段的形狀**：引擎看到「席位閒著、待做的單全卡在前置依賴」→
    派這一段給 PLANNER → **PLANNER 去問人**「要不要多開席位」
    → PLANNER 用 `fbflow_report_capacity` 回報人的決定 → 引擎才執行。

    **為什麼是 PLANNER 去問、而不是引擎直接開席位**：
    「要不要多開席位」是**產能與成本的裁決**（多開席位＝多一條 session 在燒 token），
    只有人（真正付錢、真正在場的那位）能做這個判斷。
    引擎的責任是**把問題送到人面前**，不是替人決定。

    **這裡不教它怎麼排兵布陣**（那是 PLANNER 拆單的專業），
    只要求它**把事實講清楚、把選項擺出來、把人的原話帶回來**。
    """
    roles = "、".join(idle_roles or []) or "（未列）"
    works = "、".join(blocked_works or []) or "（未列）"
    lines = [
        "【FBF ENGINE 產能諮詢 · 請問人】",
        "task_id: %s" % task_id,
        "advisory_id: %s" % advisory_id,
        "stage: %s" % workflow.STAGE_CAPACITY,
        "role: PLANNER",
        "",
        "## 引擎看到的情況",
        question or "席位閒著，但待做的單全都卡在前置工單沒結案。",
        "",
        "- 閒著的席位：%s" % roles,
        "- 卡在前置依賴、所以誰都接不到的工單：%s" % works,
        "- 專案根目錄：%s" % (project_root or "（未指定）"),
        "",
        "**這代表什麼**：那些工單要等前置**結案**才能派（`depends_on` 的語意），",
        "而前置還在別人手上 → 現在沒有任何一張單可以往前跑，席位在空轉。",
        "",
        "## 你要做的事（**去問人**）",
        "1. **用你自己的話把情況講清楚**給使用者聽（不要貼原始 log）：",
        "   現在哪幾個席位閒著、哪些單卡在誰的前置上、為什麼誰都接不到。",
        "2. **把選項擺出來**，讓使用者決定。至少包含這四個：",
        "   - **加席位**：多開一個 %s 席位（會多一條 session 在跑、會多燒 token）" % (
            "／".join(sorted(set(idle_roles or ["WORKER"]))) or "WORKER"),
        "   - **照現況**：不加（也可能是對的——產能夠用就不必多燒）。",
        "   - **開一張不依賴前置的新單**：你自己開（不依賴任何前置 → 可以立刻開工）。",
        "   - **放寬 depends_on**：讓下游在**前置的關鍵棒完成**時就能開始"
        "（＝改成契約先行 `contract_on`，需要另外開一張一致性比對單）"
        "——**這是改規格**，要先得到使用者的明確同意。",
        "3. **一次只問一題**，附上你的建議答案。",
        "4. 拿到答案後，**用 fbflow_report_capacity 回報**（不要自己動席位）：",
        "   - fbflow_report_capacity(task_id=\"%s\", decision=..., note=...)" % task_id,
        "   - decision 只能是這四個："
        "`add_seats`（要加席位）／`keep_as_is`（照現況）／"
        "`open_parallel_work`（你要另外開不依賴前置的單）／"
        "`relax_dependency`（要放寬 depends_on 語意）。",
        "   - decision 是 `add_seats` 時，note 裡**必須寫清楚加哪個角色、幾個**，",
        "     例如「WORKER ×1」（引擎只認得出角色與數量，別寫太模糊）。",
        "   - note 裡**附上使用者的原話**（稽核用，引擎會記下來）。",
        "",
        "## 禁止",
        "- 禁止自己開席位、叫 session 認領、或自己改 depends_on → 那是人的決定。",
        "- 禁止跳過回報就結束回合 → 引擎會以為沒人回答，然後過了冷卻期才敢再問。",
        "- 禁止把「使用者沒回答」當成「使用者說不用」——沒回答就**不要**回報 decision。",
    ]
    lines.extend(rule_lines())
    return "\n".join(lines)


def render_contract_markdown() -> str:
    """交件契約表（供文件與 SKILL.md 產出；內容來自 workflow，不另寫）。"""
    lines = ["| 狀態 | 角色 | 必交欄位 | 下一狀態 |", "|---|---|---|---|"]
    for state in workflow.WORK_STATES:
        contract = workflow.stage_contract(state)
        if not contract:
            continue
        lines.append("| %s（%s） | %s | %s | %s |" % (
            state, contract.get("title", ""), contract.get("role") or "—",
            ", ".join(contract.get("required", [])) or "—",
            contract.get("next") or "—"))
    # **task-only 階段**不在 WORK_STATES 裡 → 訪談契約要另外補一段
    # （2026-12-29 DEC-062）：沒有它，文件與 SKILL 看不到訪談要交什麼。
    lines.append("")
    lines.append("**task-only 階段**（有 task、沒有 work）：")
    lines.append("")
    lines.append("| 階段 | 角色 | 必交欄位 | 下一狀態 |")
    lines.append("|---|---|---|---|")
    lines.append("| %s（GRILL ME 訪談） | PLANNER | `interview`"
                 "（covers／rounds／questions／open／assumptions） | 需求可被確認 |"
                 % workflow.STAGE_GRILL)
    lines.append("")
    lines.append("**`covers`**＝這一場訪談決定了哪幾條需求（**可以涵蓋多條**；"
                 "一次訪談問完，不要拆成很多場）。")
    lines.append("")
    lines.append("訪談契約：%s" % workflow.INTERVIEW_CONTRACT["standard"])
    lines.append("")
    lines.append("範例：")
    lines.append("```json")
    lines.append(workflow.INTERVIEW_CONTRACT["example"])
    lines.append("```")
    return "\n".join(lines)


#: **靜態檢查固定句**（2026-12-31 完整規劃 9.1c 逐字照抄）。
#:
#: **只加在施工棒**（其他段落不要動）：靜態檢查不過時先查修法文件，
#: 不要用豁免繞過。
LINT_RULE_REMINDER = (
    "靜態檢查不過時先查 `docs/lint-rules.md` 對應代碼的修法，不要用豁免繞過。")


def render_lint_setup_prompt(task_id: str, project_root: str = "",
                             language: str = "", tool: str = "",
                             config_file: str = "",
                             rules: Optional[List[str]] = None
                             ) -> str:
    """**建靜態檢查基礎**（2026-12-31 完整規劃 9.2b）——給施工者（WORKER）。

    **這是 task-only 棒**（有 task、沒有 work）：形狀比照 `design_notes`／
    `error_cleanup`。**完成判定由引擎看檔案**（設定檔出現了就把這棒收掉），
    所以**不需要回報工具**。
    """
    lines = [
        "【FBF ENGINE 建靜態檢查基礎】",
        "task_id: %s" % task_id,
        "stage: %s" % workflow.STAGE_LINT_SETUP,
        "role: WORKER",
        "",
        "這個專案還沒有靜態檢查設定檔。**在第一張施工單開工之前，"
        "先把它建好**——",
        "沒有這道底線，代理寫錯的程式碼會直接留在專案裡。",
        "",
        "## 這一支要做的事",
        "",
        "1. 在專案根目錄（%s）建立靜態檢查設定檔：**%s**"
        % (project_root or "專案根目錄", config_file or "（依語言對照表）"),
        "2. 啟用下列初始規則（**逐條**啟用，不要自己改選工具）：",
    ]
    lines.extend("   - %s" % rule for rule in (rules or []))
    if not rules:
        lines.append("   - （依語言對照表；這個語言不建工具）")
    lines += [
        "3. 用那個工具跑一次全庫檢查，**清到零違規**。",
        "   清不掉的逐處判定：真的該留的就用該工具的豁免寫法並**附理由**。",
        "",
        "## 語言與工具（寫死，不准自己選）",
        "",
        "- 語言：%s" % (language or "（引擎判定）"),
        "- 工具：%s" % (tool or "（依語言對照表）"),
        "- 設定檔：%s" % (config_file or "（這個語言不建工具）"),
        "",
        "## 怎麼算完成",
        "",
        "**引擎看設定檔有沒有出現**——建立好就會把這棒收掉，"
        "不用另外回報完成。",
        "設定檔沒建好之前，第一張施工單**不會派出去**。",
        "",
        LINT_RULE_REMINDER,
    ]
    return "\n".join(lines)


def render_error_cleanup_prompt(task_id: str, project_root: str = "",
                                patterns: Optional[List[str]] = None,
                                work_patterns: Optional[List[str]] = None,
                                waivers: Optional[List[Dict[str, Any]]] = None
                                ) -> str:
    """**結案總清**（2026-12-31 完整規劃 7.5c）——給施工者（WARKER）。

    **清除是動手活，不派規劃者**：代理會把庫裡現成的寫法當樣板抄襲，
    錯誤修法若留在庫裡，五週後可能被複製到上百處。

    **順序不可換：先寫規則、再刪示例。** 錯誤示例刪掉之後，
    同型錯誤要寫不出來或一寫就被擋——否則錯誤只是換個寫法回來。
    """
    lines = [
        "【FBF ENGINE 結案總清】",
        "task_id: %s" % task_id,
        "stage: %s" % workflow.STAGE_ERROR_CLEANUP,
        "role: WORKER",
        "",
        "這個專案要結案了。**在結案復盤之前，先做一次全庫總清**：",
        "把這一輪修過的錯誤，**在整個專案裡的同型錯誤用法清乾淨**。",
        "",
        "## 為什麼要做（不是整理，是防擴散）",
        "",
        "代理會把庫裡現成的寫法當樣板抄襲。錯誤修法若留在庫裡，",
        "五週後可能被複製到上百處（已有團隊實例：一個定時器的錯誤修法",
        "被複製到 183 個定時器）。**清除不是整理，是防擴散**。",
        "",
        "## 順序不可換",
        "",
        "**先寫規則、再刪示例。** 規則不是文件——是讓同型錯誤寫不出來",
        "或一寫就被擋的東西。只刪示例不寫規則，錯誤換個寫法就回來。",
        "",
        "## 本輪要清的錯誤型態",
        "",
    ]
    if patterns:
        for index, pattern in enumerate(patterns, start=1):
            lines.append("%d. %s" % (index, pattern))
    else:
        lines.append("（引擎沒給清單——把本輪所有修錯誤工單的錯誤型態列出來。）")
    if work_patterns:
        lines += ["", "各型態出自哪些工單："]
        for item in work_patterns:
            lines.append("  - %s" % item)

    lines += [
        "",
        "## 每一種型態要做的（交件格式）",
        "",
        "每一種型態交一筆清除紀錄：",
        "  pattern             錯誤型態一句話（**逐字沿用上面的寫法**）",
        "  search_terms        你用來搜尋的字串陣列（至少一筆）",
        "  search_scope        搜尋範圍（寫明目錄或全庫）",
        "  found_count         搜到幾處",
        "  cleaned_count       清了幾處",
        "  kept_count          判定為正當用法保留幾處",
        "  judgments           逐處判定，每筆 {location, verdict, reason}；",
        "                      verdict 只能是 clean（清）或 keep（保留）；",
        "                      **保留必須寫理由**（為什麼這裡是正當用法）",
        "                      **筆數必須等於 found_count**（不准只給總數）",
        "  rule_candidate_id   候選規則編號（跟 rule_location 二擇一）",
        "  rule_location       永久規則寫在哪：守衛代碼／靜態檢查規則名／測試檔名",
        "  comment_removed_count  刪掉的辯護註解數（**為錯誤辯護的註解一併刪**）",
        "  comment_before / comment_after  清除前後全庫註解總數",
        "  residual_count      清除後**重搜**仍殘留的數（必須是重搜結果，不准用減法推算）",
        "",
        "**清除後一定要重搜確認殘留為零**——殘留不為零不准交件。",
        "（判定保留的不算殘留，但必須已經在 judgments 裡標 keep。）",
    ]
    if waivers:
        lines += [
            "",
            "## 本輪新增的豁免（逐筆判定）",
            "",
            "**豁免過期複查**（9.3）：下面這幾處是這一輪**新增**的豁免。"
            "逐筆判定**保留或清除**，判定形狀比照清除判定"
            "（{location, verdict, reason}），寫進某一筆清除紀錄的 `judgments` 裡。",
            "**保留必須寫理由**——為什麼這裡可以不管。",
            "",
        ]
        for item in waivers:
            lines.append("- %s｜%s" % (item.get("key") or item.get("file") or "",
                                       item.get("text") or ""))
    lines += [
        "",
        "## 額外交付：加總覽",
        "",
        "本輪錯誤型態數、總清除處數、總保留處數、註解前後總數、永久規則清單。",
        "",
        "交件用 MCP 工具：",
        "  fbflow_error_cleanup_complete(task_id, expected_version, records, summary, session_uuid)",
    ]
    return "\n".join(lines)
