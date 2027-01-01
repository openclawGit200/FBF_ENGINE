---
name: FBF_ENGINE_MCP
description: 以可恢復交付為核心的多 session 工作流引擎。透過 MCP 工具讓 PLANNER／THINKER／WORKER 三個角色接力完成一張工單，狀態只由協調器推進、可信 run 只由核對過的平台回執建立，重啟不丟提交也不重複推進。適用於需要多角色接力、每一步都可由人核對的工程工作；不適用於單一 session 就能完成的小任務，也不承載一般聊天。
version: r1
---

# FBF ENGINE（MCP 介面）

這份 SKILL 是**引擎的對外契約**。Session 透過 MCP 工具參與流程，
**不碰 CLI、不碰資料庫**。規則正本在 `spec/FBF ENGINE工作流.md`
（`doc/spec-fbflow-v2-first-principles.md` 是舊的工程參考稿）。

## 新專案怎麼加入 {#stage-planner-join}

**你在一個新專案裡，第一個動作是 `fbflow_project_join`**（還沒加入時）。

| 情况 | 你该做什么 |
|---|---|
| 工具回「這個 MCP 連線沒有綁任何專案」 | 在**專案的目錄**下呼叫 `fbflow_project_join`（不給路徑就用目前工作目錄） |
| 已經加入過了 | 直接 `fbflow_register`；`fbflow_project_join` 再呼叫一次也**只是補缺的部分**，不會洗掉既有資料 |

`fbflow_project_join` 做四件事：建正本（`fbf_engine.db`）、建三个角色席位
（PLANNER／P1、THINKER／T1、WORKER／W1）、把 MCP 寫進該專案的設定檔
（`opencode.json` 與專案層 `.mcp.json`，帶 `FBF_PROJECT_ROOT`）、
並把**這個 session** 綁到該專案。

**呼叫之後不用重開連線**——其他工具立刻就能用。

**護欄**：只能加入**目前工作目錄或它的子目錄**；引擎的安裝目錄不存放專案資料，
在那裡呼叫會被明確拒絕。

**規則在哪**：動工前先讀引擎的 `SKILL.md`（本檔）與
`spec/FBF ENGINE工作流.md`。派工提示詞裡會帶上這兩條路徑——
**不用自己去翻程式碼，也不用問人**。

## 需求變了怎麼辦 {#stage-planner-change}

**已發出的工單不要改**（改已發出的工單太麻煩：版本、退件、重工、交接全部要重來）。
需求或做法變了，正確做法是**照新需求開新工單**。

| 步驟 | 誰 | 動作 |
|---|---|---|
| 1 | **人** | 需求本身變了 → **新增**一條需求（`fbf.py requirement confirm --text ... --criterion ... --supersedes <舊需求 id>`）。已確認的需求不可修改——新舊都留著 |
| 2 | PLANNER | 照新需求開新工單（`fbflow_work_create`），新工單掛新需求 |
| 3 | PLANNER | 把舊工單標成已取代（`fbflow_work_supersede`）：**舊工單的內容與狀態不動**，只是標記、停工、不再派工 |

**舊工單標成已取代之後**：它開著的 task 會被取消（角色不會再做一張作廢的單）、
之後不再被派工、交件也會被擋（回 `WORK-SUPERSEDED`）。
`fbflow_status` 的 `superseded_works` 會列出它們——**看得到，才不會以為它還在跑**。

**護欄**：不能取代已結案的工單（結案是歷史）、取代者必須是剛開的新工單、
一定要說明原因、只有 PLANNER 能做。

**舊需求的工單也要一起標**：需求被新需求取代後，結案追溯會檢查
「被取代需求底下的工單是否也標成已取代」——沒標的話，舊單還會被派工做白工，
專案也結不了案。

## 席位被別人占住時 {#stage-seat-request}

`fbflow_register` 回 **`ROLE-SLOT-TAKEN`**＝這個席位現在是別的 session 的。
**不要自己去跑 CLI 釋放**：釋放出去的空位會在幾十秒內被引擎的自動認領搶回
（綁成終端 handle）→ 你再 register 還是被擋（2026-12-04 實測連續兩次）。

**正確做法：敲門請人。**

```json
{"role": "WORKER", "short_name": "W1", "reason": "我要接手這個席位：前一個 session 中斷了"}
```

這個工具**只送出請求，不會自己釋放**。引擎會把問題送到**你所在的通道**
（宿主終端或這個 OpenCode session）→ **人**看到問題並回覆同意
（回覆必須以 `同意 SR-001` 開頭）→ 引擎才會釋放席位，**並直接保留給你**。

接下來照常 `fbflow_register` 認領它，取回你的私有提示詞與專屬 UUID。

**人還沒回覆之前**：那個席位仍然是別人的，你不會拿到它，也不用一直重試。

## 產能白放時：去問人要不要多開席位 {#stage-planner-capacity}

引擎發現「**席位閒著，而待做的單全都卡在前置依賴上**」時，
會**派一棒給 PLANNER**（stage `capacity`）——**那就是你**。
這表示：現在沒有任何一張單可以往前跑（都等前置結案），席位在空轉。

**你要做的是去問使用者**，不是自己動手加席位：

1. **用你自己的話把情況講清楚**：哪幾個席位閒著、哪些單卡在誰的前置上、
   為什麼誰都接不到（不要貼原始 log）。
2. **把選項擺出來**，一次只問一題，附上你的建議答案：
   - **加席位**：多開一個 WORKER 席位（會多一條 session 在跑、會多燒 token）；
   - **照現況**：不加（也可能是對的——產能夠用就不必多燒）；
   - **開一張不依賴前置的新單**：你自己開（不依賴任何前置 → 可以立刻開工）；
   - **放寬 depends_on**：讓下游在前置的**關鍵棒完成**時就能開始
     （＝改成契約先行 `contract_on`，需要另外開一張一致性比對單）
     ——**這是改規格**，要先得到使用者的明確同意。
3. **拿到答案後回報**：

```json
{"task_id": "<容量那一棒的 task_id>", "decision": "add_seats", "note": "使用者說：加一個 WORKER 席位（WORKER ×1）"}
```

- `decision` 只能是：`add_seats`（加席位）／`keep_as_is`（照現況）／
  `open_parallel_work`（你要另外開不依賴前置的單）／
  `relax_dependency`（要放寬 depends_on 語意）。
- `add_seats` 的 `note` **必須寫清楚加哪個角色、幾個**（例如「WORKER ×1」），
  並**附上使用者的原話**（引擎會記下來供稽核）。

**禁止**：自己開席位、叫 session 認領、自己改 depends_on → 那是人的決定。
**使用者還沒回答就 不要回報**——沒回答不是「不用」。

## 人要看「辦公室」時 {#stage-planner-office}

**FBF 辦公室**是一個給人看的 live 頁面（點陣小人：每張桌是一個席位，
小人在敲鍵盤＝手上有一棒，左牆是整體進度與里程碑，右牆是待人類裁決）。
它是**唯讀**的——裁決權在人類控制面（CLI），不在網頁上。

**你（session）要會回答這兩種問題**：

| 使用者問 | 你怎麼答 |
|---|---|
| 「辦公室在哪／開起來給我看」 | 呼叫 `fbflow_status`，把 `office.url` 給他 |
| 「現在長什麼樣／有沒有卡住」 | 同上（有網址就給網址；網頁上的待裁決清單就是現況） |

`fbflow_status` 回的 `office` 欄位長這樣：

```json
{"running": true, "url": "http://127.0.0.1:8790/office", "pid": 12345, "started_at": "..."}
```

- `running` 是 `false` → **辦公室還沒開**，跟你說一聲，
  請使用者在專案目錄跑 `python fbf.py office --project <專案路徑>`（那是人類控制面的指令，
  **你不要自己跑 CLI**），起來之後網址就會出現在 `fbflow_status`。
- `running` 是 `true` → 直接給網址。**不要自己猜或改網址**。

**網頁上的待裁決清單可以看、可以問負責角色，但裁決要人自己在 CLI 做**
（`fbf.py awaiting list` → 照它印出的可複製命令執行）。

## 範圍 {#stage-planner-scope}

本 skill 處理：**把一件人類確認過的任務，交給多個 session 接力做完，交回可由人核對的成果。**

- 本 skill 處理：需求確認 → 分解 → 派工 → 施工 → 獨立驗收 → 結案；卡住時的裁決出口。
- 明確不做：**領域知識**（那是專案自帶的 domain skill）、**通用聊天**、**人類的專案初始化**。
- 不適用：單一 session 就能做完、也不需要交接與驗收的小事。

## 交付物 {#stage-planner-deliverable}

一張工單走完十個狀態，最後產出：

| 產出 | 內容 | 落在哪 |
|---|---|---|
| 產物指紋 | 路徑＋大小＋SHA-256 | `works.build_result` |
| 驗收結果 | 每條 check 的 PASS／FAIL／PARTIAL／NOT_RUN＋理由 | `results` |
| 證據 | 路徑＋大小＋SHA-256 | `evidence` |
| 總判 | `pass`／`fail`／`partial`（**程式算**） | `works.verdict` |
| 交接 | 每棒八欄 | `handoffs` |
| 軌跡 | 每一次裁決與狀態轉移 | `decisions`／`journal` |
| **工作指示** | 這張單踩過的坑與當時怎麼解的（PLANNER 結案時交） | `work_instructions` |

## 結案時記工作指示（WI） {#stage-planner-instruction}

**這是給後面同類工單用的**——一張大工作拆成多張小單時，後面那幾張
不該從零開始踩同一個坑。

結案（`action=close`）時，**可以**在 payload 交 `instructions`：

```
instructions: [{problem: "當時遇到什麼問題", solution: "當時怎麼解的",
                 tags: ["專案 SKILL 名", "需求 id"]}]
```

- **`problem` 與 `solution` 都要有**——只有問題沒有解法的是半句話，不會被記。
- **`tags` 是配對用的**：同標籤的工單才會拿到這條經驗。
  用**專案 SKILL 名**（同一類工作）或**需求 id**（同一批工作）。
- **沒有值得留的就不要交**——留著沒有用���經驗是噪音，會擠掉真正有用的那些。

## 分解維度 {#stage-planner-decompose}

PLANNER 只能從這幾個面向挑，**不得自創**：

- **F-01 需求**：人類確認過的要求，含可觀察的成功標準。
- **F-02 解法**：至少兩案解法，由 THINKER 在同一棒**直接產出**（不分派 SUBAGENT），兩案不得實質相同。
- **F-03 驗收**：每條 check 必須指向一條已確認需求。
- **F-04 施工**：依需求／解法／驗收方式做出產物，並留下指紋與案例數。
- **F-05 獨立驗收**：由沒做過本工單施工的 session 逐條驗。
- **F-06 裁決**：結案或退回；退回要寫原因與類型。
- **F-07 里程碑**：一段任務的成果與對應工單，段末對照。
- **F-08 卡住**：ISSUE——目前工單無法往前，或需要 PLANNER 裁決。

**拆解信號**（任一成立就拆）：超過一個專注時段、驗收條件寫不出三條以內、
跨到兩個以上獨立子系統、標題裡出現「而且」。

**工單大小：原則上單張不超過半小時（30 分鐘）的施工時間。**

這是**判斷依據，不是硬門檻**——由 PLANNER 在分解時自己判斷，
THINKER 在解法設計時再判斷一次。理由是**失敗成本**：

一張超大的工單如果產出不如預期，浪費的是整張的時間與花費。
實測（一份 988 頁型錄的專案）：988 頁那張單獨燒掉全案 **81.9%** 的
token（161M／197M），跑了 **182 分鐘**；而同一案裡 12 頁的試點單
只要 **15 分鐘／12M token**——量差 13 倍，工單數卻只差 1 張。

所以拆解時要問的不是「這件事好不好做」，而是**「這件事做壞了要赔多少」**：
30 分鐘是一個**單次失敗的最大承受額**。

判斷時請估算：
- **施工時間**（不含等待與模型思考以外的空轉）：一張單從動工到交件。
- **token 花費**：量級比時間更難預估，但同一型態的工作是可比照的——
  先看專案裡同型態的工單實際花過多少，再往上推。

估算方式自己判斷（**這裡不給換算公式**——公式會被無腦套用，
不同專案的頁數、複雜度、模型差異太大）。判斷依據是同型態工單的實績，
以及「這件事如果做壞了，我能不能承受重做一次」。

**超過 30 分鐘怎麼辦**（按優先順序）：
1. **拆**——拆成幾張各自 30 分鐘內的小單，串得起來（前一張的產物是後一張的輸入）。
2. **拆不動就明講**——如果這件事本質上不可分割（例如「遷移整個資料庫」
   沒有「先遷移一半」這種中間狀態），**不要硬拆成假的兩張**。
   在工單裡寫清楚預估超過 30 分鐘與原因，讓驗收的人知道這張單的失敗成本比較高。

**三句話原則與工單大小的關係**：三句話講不完的事，通常也做不進半小時。
反過來講，一張能在半小時內做完的工單，三句話一定講得完。

## 驗收方式 {#stage-planner-acceptance}

| 規則 id | 判什麼 | 精確預期 | 執行方式 | 證據 |
|---|---|---|---|---|
| AC-EVIDENCE | 產物存在且未被竄改 | 大小與 SHA-256 與現檔相符 | 程式重算 | `evidence` 表 |
| AC-CASES | 真的跑過案例 | `cases_ran ≥ 1` | 角色自報並附紀錄 | `works.cases_ran` |
| AC-REVIEW | 純文件／人工檢視 | `execution_kind=review` 且附審閱紀錄 | 角色附上審閱內容 | `results.reason` |
| AC-MANUAL | **待人測**（需要真實資源） | `execution_kind=manual` 且寫明 `manual_needs`／`manual_how` | 引擎列入待人測清單，人測完記結果 | `checks.manual_needs`／`manual list` |
| AC-REQUIRED | 必要條件全過 | 所有 `required=true` 的 check 都 PASS | 程式算總判 | `works.verdict` |
| AC-TRACE | 需求被涵蓋 | 每條已確認需求都有結案工單與通過證據 | 結案時雙向查核 | `decisions` |
| AC-SELF | 不是自己驗自己 | 驗收 session ≠ 本工單施工 session | 程式比對 task 指派 | 守衛 |

**門檻只能更嚴**：修訂驗收方式時門檻不得放寬、`required` 不可由 true 改 false、
已有驗收結果的 check 不可刪、需求的 `success_criterion` 不可由 PLANNER 改。

**待人測（`execution_kind=manual`）**：需要真實資源才能驗的條款
（真實收信匣、SMTP 帳號密碼、第三方 API 金鑰…）**不要寫成必驗 check**——
在開發過程中根本跑不成，寫進去只會讓 verify 報錯、把整條工作流逼停。
改宣告成待人測：

```jsonc
{
  "id": "AC-02", "requirement_id": "R-001",
  "method": "用真實信箱收一封信", "scope": "寄信模組",
  "threshold": "收到信", "evidence": "寄測試信（由人測時補截圖）",
  "required": true, "execution_kind": "manual",
  "manual_needs": "一個可收信的信箱（密碼走環境變數，不寫進正本）",
  "manual_how": "在後台按「寄測試信」，確認收件匣收到"
}
```

- **開發流程不判定它**：不要求交結果、不計入總判 → 不擋施工與結案。
- **agent 交上來的結果會被忽略**（那是假綠燈：人根本還沒測過）。
- 它會留在**待人測清單**裡：`fbf.py manual list`（人測完用
  `fbf.py manual resolve --work W-001 --check AC-02 --status passed|failed` 記結果；
  `failed` → 總判 fail → 里程碑追溯攔下來）。

## 規則全集 {#stage-thinker-rules}

### 收錄條件
- 需求已由人類確認。
- 至少**兩案**解法，由 THINKER 在同一棒**直接產出**（不分派 SUBAGENT），且兩案不得實質相同。
- 每條 check 指向一條已確認需求。
- 總判由程式算，不採信模型自稱。

### 一律排除
- 不得自己改驗收方式。
- 不得自做自驗。
- 不得在沒有平台回執時宣稱「跑過了」。
- 不得修改需求的成功標準。

## 已知失敗模式 {#stage-thinker-failures}

| 失效 | 怎麼認出來 | 怎麼處理 |
|---|---|---|
| 假綠燈 | 報告「通過」但 `cases_ran = 0` | 守衛擋下（`cases_ran.zero`） |
| 證據對不上 | 提交的大小／雜湊與現檔不同 | 程式重算（`evidence.hash_mismatch`） |
| 兩案其實同一案 | approach／cost／change_scope 全一樣 | 擋下（`solution.too_similar`） |
| 解法欄位漏填 | 少 approach／cost／change_scope／effort／risk／verifiable_by | 擋下（`solution.field_missing`） |
| **同一個 message_id 交兩次** | 第二筆用同一個平台訊息 | 擋下（`receipt.message_reused`）；重交要用**新的** message_id |
| **回執查不到就當完成** | 只報「做完了」沒有平台訊息 | `RECEIPT-PENDING`，**不要重交一份** |
| 自我放水 | 修訂時門檻變鬆 | 擋下（`check.threshold_lowered`） |
| 拿舊數字做決定 | 交接檔裡的門檻已過期 | 交接必含「目前有效的門檻」 |
| 交付重複套用 | 同一 submission 送兩次 | 冪等鍵擋下，只套用一次 |
| 送達不明就重送 | 送出結果不明 | 不重送，先查 task／session |

## 可調邊界 {#stage-thinker-boundary}

### 紅線（AI 不得調整）
- 需求的 `success_criterion`。
- **已確認需求的內容**——需求變了要**新增**一條（由人確認），不是改舊的。
- **已發出的工單**——需求或做法變了要**開新工單**，不是改舊單。
- 任何 `required=true` 的 check。
- 已有驗收結果的 check。
- 門檻（只可更嚴）。
- 重工上限（2）、修訂上限（2）、退回上限（3）。

### 可調參數（可提建議，人核定後生效）
- 工單大小與拆法。
- 里程碑分段點。
- 派工優先序（預設：未完成工單最少 → 最久沒被指派 → session ID 字典序）。

## 執行步驟 {#stage-worker-steps}

1. **讀正本**：`fbflow_read(target_kind="work", target_id=...)` 與 `fbflow_status()`。
2. **讀交接**：交接檔八欄，特別是「RULES AND NUMBERS IN FORCE」——**門檻可能已變，不要用舊值**。
3. **看先前同類工作的經驗**：派工提示詞有「先前同類工作的經驗（別重蹈）」段
   時，**先讀完再動工**——那些是前面同型態工單踩過的坑與解法，不要重蹈。
   （完整清單可用 `fbflow_read(target_kind="instruction", target_id=<單號>)` 查。）
4. **照交件清單做**：這一棒要交的欄位由狀態決定（見下）。
5. **自檢**：照驗收方式跑過，記錄案例數與產物指紋。
6. **交件**：`fbflow_report_work(task_id, work_id, expected_version, stage, payload, message_id)`。
7. **別自己改狀態**：交完就停，狀態由協調器推進。

**設計階段（`design`）的額外要求**：
每棒至少交**兩案**解法，由你**在同一棒直接產出**——**不分派 SUBAGENT**、
**不帶 `subagent_context_id`**、引擎也**不回平台核對 context**。
兩案不得實質相同：**成本與修改範圍不能都一樣**（否則退回 `solution.too_similar`）；
解法欄位缺一項就退回（`solution.field_missing`）。
**案號＝你交件清單裡的順序（1 起算）**；下一棒 PLANNER 在 `selection.solution_id` 填案號。

**每次交件的 `message_id` 用你自己知道的唯一值即可**——你**看不到**平台
給訊息編的 id，回執核對的關聯鍵是 `task_id`（派工提示詞裡帶給你那個）。
同一個 message_id 被另一筆提交用過，會被判 `receipt.message_reused` 退回。
被退回時版本會 +1，**重新讀正本、拿新的版本與新的 message_id 再交**。
回執等不到平台核對時不會無限重查：到期會**作廢本棒 task、換新 task 重派**；
重試達上限才進待人裁決（`awaiting list`）。

**各狀態的必交欄位**（這份清單來自程式，提示詞不要另寫一份）：

| 狀態 | 角色 | 必交 |
|---|---|---|
| `design` | THINKER | `solutions[]`（≥2 案，**THINKER 直接產出**）＋`design_note` |
| `acceptance_design` | PLANNER | `selection`（選案理由＋**案號**）＋`checks[]`（每條指向需求） |
| `build` / `rework_build` | WORKER | `outputs[]`（指紋）＋`done`＋`unfinished`＋`selfcheck`＋`cases_ran` |
| `verify` | THINKER | `results[]`（每條 check 一列）＋`cases_ran` |
| `adjudicate` | PLANNER | `action`（close／rework／review）＋依 action 選填：`close_reason`／`rework_reason`＋`rework_type`／`diagnosis`＋`remedy`（**至少各要有一組；其餘交空字串即可**） |
| `rework_design` | THINKER | `solutions[]`（≥2 案、**THINKER 一棒直接產出**）＋`rework_plan`（要引用退回原因） |
| `rework_acceptance_design` | PLANNER | `selection`（**這一輪**的解案，填**案號**）＋`checks[]`（門檻只能更嚴） |
| `milestone_review` | PLANNER | `action` ∈ `continue`／`add_work`／`await_human` |

**每個狀態都要附 `handoff`（八欄）**，沒有就會被守衛退件。

派工提示詞列出這一棒的交件欄位與短規則。工作狀態與詳細契約從 `fbflow_read` 讀取。
`fbflow_report_work` 的 `stage` 可留空，引擎依 `task_id` 判定。

## 沒有工作可以做時的收合提醒 {#stage-worker-compact}

引擎會在**你沒有待交的工作**、而且**離上一次 compact 超過半小時**時，
送一段以 `/compact` 開頭的訊息給你——那是引擎叫你收合上下文。

**怎麼判定「沒有工作可以做」**：看**單據狀態**，不是看任務數。

1. 你有開著的 task → 有工作，引擎不會叫你。
2. 有單據正處於「等你這個角色做」的狀態、而且**還沒有人做** → 你等一下就有事做，引擎不會叫你。
3. 都沒有 → 你現在真的沒事做（單據都在別人手上、或都結束了）。

**還有一道「閒置落定期」**：剛交完件、剛被派過單的 session **不會**被叫——
你只是暫時沒有開著的 task，不代表你閒。引擎要等閒置滿 10 分鐘才會提醒。

**收到之後**：依提示詞第一行的指令收合（預設 `/compact`），
然後**結束本輪回覆**——不要 sleep、不要輪詢、不要自己開新工作。之後有派工會再叫你。

**兩種收合方式**（由專案設定決定，引擎會寫在提示詞裡）：

- **`/clear`（reset，預設）**：**清空目前對話、session 本身不變**。
  清空**不會**改掉你的 session 設定（模型、權限、工具都留著），
  席位也還在——引擎認的是這個 session，不是剛才那段對話。
  若清空後你發現拿不到席位或 UUID 不認了，再重新呼叫
  `fbflow_register(role=<你的角色>, short_name=<你的簡稱>)`。
- **`/compact`**：把目前對話壓縮成摘要，保留任務脈絡。
  某個 agent 沒有清空指令時（OpenCode 沒有 `/clear`）會退回這種做法。

  ⚠️ 引擎**不會**叫你開新 session（`/new`）：那會讓你這個 session
  專屬的模型與設定全部不見。

## 資料格式 {#stage-worker-schema}

`payload` 是一個物件，欄位依狀態而定。共用形狀：

```jsonc
{
  "handoff": {
    "ROLE": "...", "OPEN WORK": "...", "SUBAGENTS RUNNING": "...",
    "RULES AND NUMBERS IN FORCE": "...", "RECIPES": "...",
    "DECISIONS AND WHY": "...", "LESSONS": "...", "SPEND": "..."
  }
}
```

產物與證據：

```jsonc
{ "path": "專案根內的相對路徑", "size": 1234, "sha256": "64碼十六進位" }
```

解法（每案六欄，**不帶 `subagent_context_id`**；案號＝清單順序，1 起算）：

```jsonc
{
  "approach": "...", "cost": "...",
  "change_scope": "...", "effort": "...", "risk": "...",
  "verifiable_by": "...", "reuses": "..."
}
```

驗收方式：

```jsonc
{
  "id": "AC-01", "requirement_id": "R-001", "method": "...",
  "scope": "...", "threshold": "...", "evidence": "...",
  "required": true, "execution_kind": "test"
}
```

## 自檢方式 {#stage-worker-selfcheck}

交件前自己確認這五件事：

1. 這一招的必交欄位**每一個**都填了。
2. 產物的路徑在專案根內，指紋是現算的（不是你記得的）。
3. 案例數是**真的跑過的數量**。跑不了就把 `execution_kind` 設成 `review` 並附審閱紀錄，
   **不要**把 0 說成 3。整張單都是待人測（`manual`）時，案例數填 0 並自報
   `execution_kind=manual`——同樣不要灌水。
4. 交接檔八欄都填了，「RULES AND NUMBERS IN FORCE」寫的是**目前**有效的值。
5. `expected_version` 是你**剛剛讀到**的版本（不是記憶中的）。

## 停止條件 {#stage-worker-stop}

- **同一個問題連撞三次** → 停下來發 ISSUE（`fbflow_issue_create`），不要撞第四次。
- **需要 PLANNER 裁決** → 發 ISSUE（`trigger_kind="needs_decision"`）。
- **提交被退件** → 照 `gaps` 補件後**重新讀正本**再交一次。
  退件會讓工單版本 +1，用舊版本重交一定會被判 `TASK-STALE`。
- **回執未到**（`RECEIPT-PENDING`）→ **不要重交一份**，等下一輪 tick 重查。
  到期沒核過會**作廢本棒 task、換新 task 重派**（提示詞會帶說明）；
  重試達上限工單才會進待人裁決。
- **收到 `G-SESSION-UNVERIFIED`** → 這不是你的問題，是 host 綁定沒設好；回報給人。

## 驗收判準 {#stage-acceptance-criteria}

驗收（`verify` 狀態）由 **THINKER** 做，而且**不可驗自己在本工單的施工**。

- 判定標準：每條 check 給 PASS／FAIL／PARTIAL／NOT_RUN 之一，**不給「大概可以」**。
- 證據要求：每個結果都要能追到檔案（路徑＋大小＋SHA-256）。
- 每輪結果格式：`{"id": "AC-01", "status": "PASS", "reason": "...", "evidence": {...}}`。
- 規則版本：依 `checks` 表當下的門檻判定；門檻變了就重新讀。

**總判是程式算的**——THINKER 說 PASS 不等於能結案。

## 專案結案後的改善詢問 {#stage-planner-post-close}

專案結案（雙向追溯通過）**之後**，引擎會派一則提示詞給 PLANNER。
**那不是叫你去做——是叫你去問 USER。**

問 USER **逐項**問——**不是問三個是非題**。先把提示詞裡的證據發現呈現給 USER，
再**一項一項**提出候選建議，每條都要寫明引用哪個證據編號（例如 E1），
讓 USER 逐項同意、否決或修改。

可以產出三類：

1. **MCP 改善意見**（這次流程中引擎哪裡該改）
2. **搭配 SKILL 的改善意見**（這個專案 SKILL 哪裡該改）
3. **新的 SKILL**（這次的工作型態值得獨立成一個 SKILL）

**三類都可以沒有**——但必須是 USER **明確說不要**，而且要在 `declined` 裡宣告。
**沒問過的不算「不要」**：某類沒有建議又沒宣告 → 引擎退件
（`post_close.declined_undeclared`）。

問完用 `fbflow_report_post_close(task_id, expected_version, answers, session_uuid)` 回報：

```
answers: {
  mcp_improvements:   [{target, suggestion, reason, evidence_refs, user_words}],
  skill_improvements: [{skill, target, suggestion, reason, evidence_refs, user_words}],
  new_skill:          [{name, purpose, source, evidence_refs, user_words}],
  rejected:           [{target, suggestion, reason, evidence_refs}],
  declined:           ["mcp_improvements", "skill_improvements", "new_skill"]
}
```

**三個必守的規則**：

- **`evidence_refs`** 是證據編號陣列（至少一筆，例如 `["E1"]`）。
  **沒有引用編號的建議交不進去**——這是為了讓建議不是憑印象。
  真的是 USER 直接提出、沒有對應證據的，填 `["user"]` 並且一定要有 `user_words`。
- **`user_words`** 填 **USER 對這條的原話**（例如「同意」）。
  **不要把建議全文貼進去冒充原話**——事後查得出哪句是人說的。
- **`rejected`** 是 USER 否決掉的建議：也要記下來（落表狀態是 `rejected`），
  防下一輪重提同一件事。

**新 SKILL 不在這裡生成**——它要用 Claude Code 的 skill 建立工具做。
你只要把**需求**交上來（name／purpose／source）。

---

## 第一期新增：交件要多帶的欄位 {#stage-phase1-fields}

> 這批欄位是**引擎擋的**：缺了會被退件，退件訊息會講明缺什麼、怎麼補。

| 哪一棒 | 欄位 | 什麼時候必填 |
|---|---|---|
| 施工（`build`／`rework_build`） | `lint_result` | **這個專案有對應的靜態檢查設定檔時**（Python → `pyproject.toml`；TS／JS → `eslint.config.mjs`）：跑了什麼指令、違規幾筆（違規 > 0 退件）。**沒有設定檔的專案不用填** |
| 驗收（`verify`） | `lint_result` | 同上：驗收者**重跑同一指令**後的結果（引擎會自己再跑一次比對，不符就退） |
| 施工（`build`／`rework_build`） | `load_bearing_fact` | **高風險**工單：一句話說清「哪個事實撐著這張單」 |
| 施工（`build`／`rework_build`） | `proof_level`＋`proof_evidence` | 高風險工單：證明等級 1–4 ＋ 對應依據（**五級只能人標，代理填五級一律退**） |
| 裁決（`adjudicate`） | `enforcement_upgrade` | **同型錯誤第二次出現**時：把這條錯誤升級成永久規則（形狀寫死） |
| 專案結案判定（`project_review`） | `log_reconciliation` | 動作是 `complete` 時：逐項對帳本輪的岔路決定，有漏記就現在補 |

**豁免要附理由**：你的豁免註解寫成 `# noqa: 代碼  # 理由：……` 就會被接受；
**沒附理由 → 退件**（`lint.waiver_no_reason`）。
豁免寫在**沒啟用的規則**上不算（那條註解本來就沒作用）。

**證明等級怎麼選**（1–4，`5` 不准代理填）：

1. **自述**——你說完成了。
2. **靜態證據**——有檔案行號或產物指著。
3. **自動測試**——有跑測試的指令與結果。
4. **鏈路實跑**——有實跑產物。

**證明不到三級又要結案**：填 `unproven: true` ＋ `unproven_reason`
（說明為什麼現在證明不了、等什麼條件才能證明）→ 可以結案，
但這張單會進**待人類清單**掛著。**不准用一、二級蒙混結案。**

**「岔路決定」要記**：遇到岔路決定（選案、改範圍、放棄某條路），
先用 `fbflow_execution_log_append` 記一列（決定、理由、證據指標）——
紀錄**只追加**，寫錯要補新列取代，不准改舊列。

---

## 第一期新增：新的棒次與新的表 {#stage-phase1-stages}

**新的棒次（task-only，跟「設計決策回報」「結案總清」同型）**

| 棒次 | 誰做 | 什麼時候派 | 怎麼算完成 |
|---|---|---|---|
| `lint_setup`（建靜態檢查基礎） | WORKER | **專案第一張施工單派工前**，專案根目錄**沒有**對應的靜態檢查設定檔時 | 引擎看到設定檔出現就收掉這棒，然後才派施工單 |

**新的資料表**（正本裡多了這五張；`fbflow_read` 讀得到）

| 表 | 記什麼 |
|---|---|
| `error_cleanups` | 錯誤示例的清除紀錄（清掉了什麼、保留了什麼、理由） |
| `rule_enforcement` | 規則靠什麼強制（守衛／測試／架構／文件）＋ 豁免與退場 |
| `verification_checks` | 形式驗證檢查（性質文字、覆蓋的檔案與雜湊、能失敗示範） |
| `execution_log` | **只追加**的決策紀錄（岔路的決定、理由、證據指標） |
| `lint_rules` | 靜態檢查規則登記本體（規則活在專案設定檔，這裡只記來歷與觸發次數） |

---

## 第二期／第三期新增：棒次、資料表、交件欄位 {#stage-phase23-stages}

> 這一節是 2026-12-31 完整規劃第二期（§10.4／10.7／10.8／10.9）與第三期（§8）施工後的結果。
> 引擎擋的欄位缺了會被退件；退件訊息會講明缺什麼、怎麼補。

### 新棒次（task-only，跟「設計決策回報」「結案總清」同型）

| 棒次 | 誰做 | 什麼時候派 | 怎麼算完成 |
|---|---|---|---|
| `feature_map_scan`（功能地圖掃描） | THINKER | 專案結案後滿 **30 天**（或人工觸發） | **唯讀**：回報這張單的地圖有沒有漂移；**不准改地圖、不准改產品** |
| `feature_map_maintenance`（功能地圖維護） | PLANNER | 掃描波之後（**掃描棒一棒都沒派成就不派**） | 回報維護結果：`outcome` 三選一（`clean`／`changed`／`unreachable`）＋ 改了哪些檔案 |
| `rule_review`（規則審查） | PLANNER | 結案後復盤完成、且有 `status='candidate'` 的候選規則 | **逐條判定**候選：判 `guard`／`skill`／`reject`；**漏判任一筆 → 退件** |

### 新資料表（正本裡多了這兩張；`fbflow_read` 讀得到）

| 表 | 記什麼 |
|---|---|
| `rule_candidates` | **未落地的候選規則管線**：從退件／經驗提醒／復盤建議自動聚合的候選，以及規則審查的判定結果（判守衛／判技能／否決、強度階梯、反例、信心、安全類） |
| `reusable_tools` | **復用工具登記表**：名稱／介面／位置／是否已驗證／使用次數。**切單或設計前先查這張表**——有現成工具能涵蓋的，工單寫成接上既有工具，不要重寫 |

### 新交件欄位

| 哪一棒 | 欄位 | 什麼時候必填 |
|---|---|---|
| 建單（`fbflow_work_create`） | `shared_files` | 這張單會寫、而且**可能與別張單重疊**的檔案（相對路徑陣列）。**切單時先把檔案範圍分開**；分不開的檔案要宣告 → 引擎會讓寫同一檔案的施工棒**串行**。**不准漏報共享檔案來換取平行** |
| GRILL ME 訪談（每題） | `question_kind` | 每題必填：`experiment`（實驗題：能靠跑實驗、做原型、量測數據定案）／`preference`（偏好題：取決於人的品味與取捨）。**拿不準的歸偏好題問人**——不准把偏好偽裝成實驗 |
| 設計決策回報（`fbflow_design_notes_complete`） | `design_decisions` | 每筆四鍵全必填：`title`／`state_owner`（狀態歸誰管）／`one_way`（是不是單向門）／`caller_knowledge`（呼叫者必須知道什麼）。**缺任一鍵 → 退件** |
| 裁決結案 | `reusable_tools` | 產出可復用工具時：每筆 `{name, interface, location}`。**`verified` 由引擎依驗收結果決定，交件者不准自己填**；介面超過 200 字退件 |
| 規則審查（每筆判定） | `counterexample`／`confidence`／`category` | **判升級（`guard`／`skill`）必填**：`counterexample`（這條規則會誤擋什麼正當情況，一句話）、`confidence`（0 至 1 的小數）、`category`（`general`／`safety`）。**判否決不要求**（理由照舊必填） |
| 驗收設計（每條 check） | `human_doc` | 條款**要人拍板**（`needs_user` 非空或待人測）→ 必填決策文件（見下）。**不涉及人的條款不要求，附了也照預算驗** |
| 清除申報（每筆刪除判定） | `enforcement_id` | **刪的是文件**（`.md`／`.txt`）→ 附上對應的強制機制編號（缺口代碼／靜態檢查規則編號／測試檔案路徑三選一）。**沒有強制機制的文件不准刪** |

### 給人看的決策文件（§10.9.12：字數預算寫死）

要人拍板的文件寫太長，人就不看；不看就亂拍。所以引擎**算字數並退件**。

| 項目 | 規定 |
|---|---|
| 模板 | `ask`（要人做什麼決定）、`decisions`（**至少 1 筆**，每筆 `title`／`detail`／`recommendation` 三鍵必填非空）、`risks`（可空，每筆 `title`／`detail`）、`charts`（可空，每筆 `title`／`kind`，**至多 2 個**） |
| 字數怎麼算 | `ask` ＋ 每筆決策三欄 ＋ 每筆風險兩欄 ＋ 條款 `needs_user` 自由文字（**圖表標題不計**）；用字元數，空白與標點都算 |
| 預算 | **決策筆數 × 300 ＋ 風險筆數 × 100，總上限 2000 字** |
| 超標 | 退件 `human_doc.over_budget`（會寫明實際字數、預算字數、超多少、圖表幾個）；缺整份或缺鍵 → `human_doc.missing`（會指名缺哪個鍵） |
| 禁 | **不准把長文塞進 `needs_user` 自由文字繞過預算**（那段也算字數）；**不准用圖表代替文字說明** |

### 反例、信心與安全類（§10.9.11）

- 規則是從錯誤長出來的，但**規則也會誤擋** → 每條要升級的候選都要寫
  **反例**（會誤擋什麼正當情況）與**信心**（0 至 1）；寫不出反例就把信心填低並說明，
  **不准編反例充數**。
- **安全類**（權限、刪除、對外發送、付款、憑證）**不自動跳過任何一段**：
  影子回放誤擋大於 0 → 停在 `validating` 並進**待人類清單**（不自動退回、不自動放行）；
  要升級成守衛**必須有人裁示**（`fbf.py rule promote`），**信心再高也不豁免**。

### 靜態檢查規則的生長與退場（§9.4）

判成 `type_lint`（型別或靜態檢查）級別時，**施工五步寫死、順序不准換**：

1. **先選現成規則**——查檢查工具內建規則；有就啟用加自訂訊息說明，
   **不准自己寫自訂規則**（弱模型寫自訂規則正確率低）。
2. **證明抓得到**——來源錯誤的原始代碼片段跑檢查必須報違規；修好的寫法必須零違規；
   **兩條都寫成回歸測試**。
3. **清全庫殘留**——全庫跑一次，違規逐處判定（清掉或豁免附理由）。
4. **登記**——`fbf.py rule add --enforcer-kind lint --enforcer-ref <規則代碼>
   --source-candidate-id N --source-work-id W-001`；
   來源工單、來源候選、**錯誤訊息修法**都會寫進 `lint_rules`。
5. **註解同步刪除**——原本靠註解提醒的同件事，註解刪掉（規則取代註解）。

只有現成規則抓不到、且候選已達門檻（≥3 次且跨 ≥2 單）時才准寫自訂規則；
**寫不出來或證明不過 → 降級寫測試**，不准降到文件級就結案。

**觸發次數不靠代理自報**：由引擎自己跑的違規清單（驗收重跑、結案總清）累計。
**連續 3 輪零觸發 → 退場候選**（進規則審查棒）；**退場要人批准**，
退場後**設定檔要移除該規則**、登記表標 `retired` 並附理由。

### 規則審查的強度階梯（每條候選都必須走，由強到弱）

`architecture` 架構 → `type_lint` 型別或靜態檢查 → `test` 測試 → `doc` 文件一行。

- 判 `guard` 或 `skill` **必須**給 `strength_level`；選的不是最強的一級 →
  `weaker_reasons` 要**逐級涵蓋所有更強級別**（每級一句理由，缺一級 → 退件）。
- `type_lint` 級的 `error_message_fix` 必填，且**必須含修法動詞**（`改用`／`改成`／`不要用`）。
- 判 `skill` → `strength_level` **只能是 `doc`**（能做更強就應該判 `guard`）。
- 判 `guard` → 必須 `occurrences` **至少 3** 且 `work_count` **至少 2**，或人已裁示。
- **分界判準**：這條錯誤能不能用程式判定有沒有犯？能 → 走前三級，**不准放進筆記**；
  不能（品味、取捨、脈絡判斷）→ 才進經驗筆記。

### 升級守衛的固定流程（§8.3b，**流程規定**）

1. 候選判定 `guard` 且門檻通過。
2. 寫守衛函式與缺口代碼三件套（常數 ＋ 說明 ＋ 觸發處）。
3. **影子回放**：誤擋筆數必須為 0；不為 0 就修守衛或放棄升級，**不准帶誤擋上線**。
   （回放的**過程**跑在**資料庫副本**上，正本零寫入；
   唯一的例外是 §10.9.11 的「誤擋大於 0 → 候選狀態要變」——那個寫在正本。）
4. 接進正式交件路徑，補回歸測試。
5. 候選狀態改 `promoted_guard`；引擎自動草擬決策紀錄（病根等於證據、裁決等於規則、驗證等於影子回放結果），**人確認後**才寫入 `decision_records`。

**退場不是自動刪守衛**：連續 3 輪零觸發的代碼只列為**退場候選**，由規則審查棒判定、人批准後才動程式。

### 人的出口（**只有人能跑**）

| 指令 | 用途 |
|---|---|
| `fbf.py feature-map skip --reason "…"` | 宣告本次跳過功能地圖維護（理由記 journal） |
| `fbf.py rule promote --candidate-id N --reason "…"` | 人裁示：把候選升級成守衛（`human_override=1`） |

---

## 附錄：工具清單

所有工具回覆同一外殼：成功 `{"ok":true,"data":{...}}`，
失敗 `{"ok":false,"code":"...","message":"...","details":{...}}`。

| 工具 | 誰能呼叫 | 用途 |
|---|---|---|
| `fbflow_project_join` | 任何 session | **新專案的第一個動作**：把目前專案加入引擎（建正本、席位、設定檔，並把自己綁上去） |
| `fbflow_register` | 任何 session | **接著呼叫的工具**：綁角色席位、取回私有提示詞（含專屬 UUID） |
| `fbflow_request_seat_release` | 任何 session | 席位被別人占住 → **請人釋放**（只敲門；真正的釋放要人點頭） |
| `fbflow_read` | 已註冊 session | 讀工單／ISSUE／里程碑正本；`target_kind="instruction"` 讀跨工單的經驗庫 |
| `fbflow_report_work` | task 指派者 | 交工單這一棒（**不轉狀態**） |
| `fbflow_report_issue` | task 指派者 | 交 ISSUE 這一棒 |
| `fbflow_report_milestone` | 里程碑檢視的受派者 | 段末對照結果 |
| `fbflow_report_capacity` | PLANNER | **產能白放 → 問過使用者之後回報他的決定**（只回報；開席位由引擎在收到人的決定後才做） |
| `fbflow_work_create` | PLANNER | 建立工單 |
| `fbflow_work_update` | PLANNER | **這張工單還在待辦（沒派工、沒交件、沒證據）→ 直接改它的內容**，不必為它開一張假單 |
| `fbflow_work_supersede` | PLANNER | **需求變了 → 開新工單後，把舊工單標成已取代**（不改舊單的內容與狀態） |
| `fbflow_issue_create` | WORKER／THINKER | 發起 ISSUE |
| `fbflow_milestone_create` | PLANNER | 建立里程碑 |
| `fbflow_report_post_close` | PLANNER | **結案後的改善詢問結果**（**逐項**問完 USER 後回報，含原話與引用） |
| `fbflow_status` | 已註冊 session | 自己的任務、待處理缺口、目前里程碑，**還有辦公室網址**（`office.url`） |
| `fbflow_requirement_draft` | PLANNER | **需求草稿**：儲存／更新待人確認的規格（帶版本號）＋宣告這需求要驗到哪一層 |
| `fbflow_grill_notes_complete` | PLANNER | **交出這一輪的 GRILL ME 訪談紀錄**：幾輪問了什麼、使用者怎麼答、還有哪些未決 |
| `fbflow_design_notes_complete` | PLANNER | **交出「設計決策回報」這一關的產出**：GRILL ME 之後、拆單之前，把你想到但需求裡沒寫的事講出來 |
| `fbflow_decompose_complete` | PLANNER | **拆單完成交件**：引擎核對每一條已確認需求都有工單才放行 |
| `fbflow_error_cleanup_report` | PLANNER／THINKER／WORKER | **修完錯誤要立刻刪掉錯誤示例**：回報已清掉哪些同型用法 |
| `fbflow_error_cleanup_complete` | WORKER | **結案總清交件**：整庫大掃除的完成回報（含殘留數） |
| `fbflow_verification_run` | 已註冊 session | **重跑一條已登記的形式驗證檢查**（工單狀態機的性質） |
| `fbflow_verification_revise` | 已註冊 session | **改驗證檢查的性質文字**或把它**退場** |
| `fbflow_execution_log_append` | 任何 session | **記一列岔路決定**（決定、理由、證據指標）——紀錄只追加，寫錯要補新列取代 |
| `fbflow_execution_log_review` | 任何 session | **寫一列跨模型審查**（另一個模型審本輪紀錄的結果）——結案前最新一列必須是 `pass` |
| `fbflow_report_project_review` | PLANNER | **專案結案檢視**：把產出跟任務目標比一比（`complete`／`add_work`／`await_human`） |
| `fbflow_rule_review_complete` | PLANNER | **交規則審查結果**（第三期 §8.2a）：逐條候選判定 `guard`／`skill`／`reject` |
| `fbflow_glossary_revise` | PLANNER | 修訂詞彙表裡某個術語的定義 |
| `fbflow_decision_record` | 任何 session | 寫一筆給人看的決策紀錄 |
| `fbflow_ticket_create` | 任何 session | 開一張決策票 |
| `fbflow_input_ticket_create` | 任何 session | 開一張手工準備票（要人給資料） |
| `fbflow_ticket_claim` | 任何 session | 領一張決策票 |
| `fbflow_ticket_resolve` | 任何 session | 解決一張決策票 |
| `fbflow_ticket_close_oos` | 任何 session | 把一張決策票超界關閉 |
| `fbflow_reverify_complete` | THINKER | 交補驗結果 |
| `fbflow_chart_map_complete` | PLANNER | 交畫地圖結果 |
| `fbflow_rechart_complete` | PLANNER | 交畢業迷霧結果 |
| `fbflow_map_abandon` | PLANNER | 放棄這張地圖 |
| `fbflow_replan_complete` | PLANNER | 交重規劃結果 |
| `fbflow_feature_map_scan_complete` | THINKER | **交功能地圖掃描結果**（§10.4b，**唯讀**那一棒） |
| `fbflow_feature_map_complete` | PLANNER | **交功能地圖維護結果**（§10.4b，第二波） |
| `fbflow_feature_map_skip` | PLANNER | **宣告跳過本輪功能地圖維護**（§10.4c 的人的出口） |
| `fbflow_arena_open` | PLANNER | **開一場設計競賽**（§10.7）：三名候選各自提案 → 一名評判者評分 → 合成結論 |
| `fbflow_arena_candidate_complete` | PLANNER／THINKER／WORKER | 交出競賽候選方案 |
| `fbflow_arena_judge_complete` | PLANNER／THINKER／WORKER | 交出競賽評判結論 |

**第一步：`fbflow_project_join`（還沒加入這個專案的話）→ 接著 `fbflow_register`**：

```json
{"role": "PLANNER", "short_name": "P1"}
```

它會綁定你的角色席位，並回傳**專屬提示詞**（含只屬於你的 UUID）。
你**不需要**（也不能）自報專案代碼或路徑——專案是 host 綁定的。

**寫入工具一定要帶 `session_uuid`**（註冊時發給你的那組，只有你知道）。
身分有兩道：**host 綁定**（OpenCode 帶進來的 session id）＋ **你的 UUID**。
兩道都過才放行。**UUID 不可寫在任何檔案裡。**

**人類命令不在這裡**：`init`／`requirement confirm`／`engine status`／
`engine tick --once`／`awaiting list`／`awaiting resolve`／`project close`／
`office`／`dashboard` 走 `fbf.py` CLI，session 看不到也不該看到。

**唯一的例外是 `fbflow_project_join`**：它就是「讓新專案加入」的入口，
冪等、只能作用於目前工作目錄或它的子目錄，而且不改任何既有工單。
