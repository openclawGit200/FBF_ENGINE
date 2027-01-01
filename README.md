# FBF ENGINE

> **多棒協作的軟體開發協調器**：一個需求進來，一連串工單流出去，
> PLANNER／THINKER／WORKER 三個 AI 代理接力做完，每一棒都有契約、有證據、有守衛。
>
> PLANNER 的需求訪談受 Matt Pocock 的 **GRILL ME** 啟發。三個角色的規劃、施工與驗收方式
> 則參考 Lauren Tan（poteto）的 **PSTACK**。詳見[致謝與各角色的做法](#13-致謝與授權)。**採用 [The Unlicense](LICENSE)**。
>
> 引擎版本 `20261225a`（2026-12-25）。自 2026-11-25 公開版之後新增了什麼，見[版本紀錄](#12-自上次公開版之後的新增)。
>
> **第一次用？直接看〈[開始使用](#開始使用從-github-下載到第一次跑起來)〉**——
> 從下載、裝進宿主、讓你的專案加入，到第一次跑起來，大約九個步驟。

---

## 開始使用（從 GitHub 下載到第一次跑起來）

> **最短路徑**：下載 → `python fbf.py install` → 在你的專案裡
> `python fbf.py join --project <專案路徑>` → 開三個 session 各自 `fbflow_register`
> → `python fbf.py engine tick --once --project <專案路徑>`。
> 每一步的理由與出狀況怎麼辦，往下看。

### 0. 先決條件

| 需要 | 說明 |
|---|---|
| Python 3.10 以上 | `python3 -V` 確認。**安裝器會把「當時跑安裝器的那支直譯器」寫進設定**，所以不要用 3.9 去裝 |
| 宿主 | **OpenCode**（需要相容的 server API）或 **ORCA** 裡的 **Claude Code**（需要宿主終端通道）——見 §8 |
| 磁碟 | 引擎與目標專案放**不同目錄**；SQLite 正本放本機磁碟，不要放進雲端同步目錄 |

掛在別的宿主上（例如把這個 MCP 接進其他 app）會**連得上但派不了工**：
引擎只認上面那兩條通道，身份、派工、回執、喚醒都綁在上面（§8）。

### 1. 取得引擎

```sh
git clone https://github.com/openclawGit200/FBF_ENGINE.git
cd FBF_ENGINE
```

沒有 git 就直接下載 zip 解壓後 `cd FBF_ENGINE`——裡面要有 `fbf.py`、`fbf_engine/`、
`SKILL.md`、`spec/`（`SKILL.md` 與 `spec/` 會被 skill 與 session 讀，缺了規則就不完整）。

### 2. 裝進你的宿主

```sh
python fbf.py install                  # OpenCode：MCP 設定 ＋ /FBF_ENGINE_MCP 指令 ＋ skill
python fbf.py install-claude-command   # Claude Code（ORCA 裡）：斜線指令 ＋ skill
```

這是**全域安裝**：只放引擎入口，**不綁任何專案**。它會動到這些檔案：

| 宿主 | 檔案 | 作用 |
|---|---|---|
| OpenCode | `~/.config/opencode/opencode.json` | 註冊 `fbf-engine` 這個 MCP |
| OpenCode | `~/.config/opencode/command/FBF_ENGINE_MCP.md` | 人打字才出現的 `/FBF_ENGINE_MCP` |
| OpenCode | `~/.config/opencode/skills/FBF_ENGINE_MCP/SKILL.md` | 模型自己決定載入的**規則正本**（連到引擎的 `SKILL.md`） |
| Claude Code | `~/.claude/commands/FBF_ENGINE_MCP.md` | 人打字才出現的 `/FBF_ENGINE_MCP` |
| Claude Code | `~/.claude/skills/FBF_ENGINE_MCP/SKILL.md` | 同上的規則正本 |

覆寫既有檔案前一律先備份（檔名加時間戳）；內容一模一樣就不重寫、不製造垃圾檔。
**規則只有一份**：指令檔不內嵌規則，只叫 session 去載入 skill 正本（§3.4）。

### 3. 讓你的專案加入

```sh
python fbf.py join --project "/path/to/your/project"
```

做四件事：

1. 在**那個專案自己的目錄裡**建正本 `fbf_engine.db`——SQLite 是唯一資料正本，不產生工單檔；
2. 寫專案層 MCP 設定：`opencode.json`（OpenCode）與 `.mcp.json`（Claude Code），
   帶 `FBF_PROJECT_ROOT` 指向該專案；
3. 建三個角色席位 **PLANNER／P1、THINKER／T1、WORKER／W1**；
4. 印出接下來的步驟。

不想用 CLI 也可以：在專案目錄開一個 session，呼叫一次 `fbflow_project_join`
（它會把**這個 session 直接綁到該專案**，同一個 session 的其他工具立刻能用）。

### 4. 開三個工作階段、認領席位

在**該專案目錄**開三個工作階段（OpenCode session，或 ORCA 裡的 Claude Code），
MCP 載入後各自呼叫一次：

```
fbflow_register(role=PLANNER, short_name=P1)
fbflow_register(role=THINKER, short_name=T1)
fbflow_register(role=WORKER, short_name=W1)
```

每個 session **只能註冊一次**，會拿到**專屬提示詞**（含只有它自己知道的 UUID）。

### 5. 讓它動起來

```sh
python fbf.py engine tick --once --project "/path/to/your/project"
```

MCP server 本身帶**常駐協調器**，只要有 session 連著就會自己 tick；
`tick --once` 是手動跑一趟（除錯用，或想確認它有沒有卡住）。

第一趟會派 `grill` 棒給 PLANNER：它讀你的專案文件、追問缺口、寫需求草稿，
然後**用自己的話複述並問你同不同意**。你按下「同意」的命令：

```sh
python fbf.py requirement confirm --project "/path/to/your/project" \
    --id R-001 --version 1 --confirmed-by <你的名字>
```

版本對不上就拒絕（不讓你確認到舊版內容）。確認之後才會拆工單、開始
design → build → verify → closed 的流水線。四段流程的細節見 §2。

### 6. 每天看狀態

```sh
python fbf.py engine status   --project "/path/to/your/project"   # 協調器現況 ＋ 健康巡檢
python fbf.py office          --project "/path/to/your/project"   # 辦公室網頁（點陣小人 × live 狀態，唯讀）
python fbf.py dashboard       --project "/path/to/your/project"   # 後台網頁（唯讀）
python fbf.py awaiting list   --project "/path/to/your/project"   # 待你裁決
python fbf.py role list       --project "/path/to/your/project"   # 席位與綁定
```

`office` 與 `dashboard` 預設只綁 127.0.0.1，別把它轉出去給外部看。

**session 也知道辦公室在哪**：`fbflow_status` 的回覆帶 `office` 欄位
（`{"running": true, "url": "http://127.0.0.1:8790/office", ...}`）。
人問「辦公室在哪／現在長什麼樣」，session 就靠它回覆；
`running` 是 `false` 代表還沒開——請人跑 `python fbf.py office --project <專案路徑>`。

### 7. 卡住時

| 症狀 | 原因 | 怎麼處理 |
|---|---|---|
| 工具回 `G-SESSION-UNVERIFIED` | 這個連線沒有 host 綁定的身分，席位認領不了 | 確認是用 `fbflow_register` 認領的；Claude Code 那路需要 `ORCA_TERMINAL_HANDLE` 在環境裡（§8） |
| 一直說「引擎版本落後」 | 這條 session 還跑著舊版引擎 | 在該 session 的輸入框打 `/mcp reconnect fbf-engine`。**不要 kill 行程**——會變成 "server disconnected" 且不會自己回來 |
| 席位被別人占住 | 舊 session 中斷了，席位還掛著 | `python fbf.py seat requests --project ...` 看有沒有釋放請求；或 `python fbf.py role release --role WORKER --short-name W1 --project ...` |
| 單子停住等人裁決 | 引擎判死時會停下來問人 | `python fbf.py awaiting list --project ...`，照它印出來的可複製命令執行 |
| 網頁跳出紅框「引擎停擺」 | 沒有棒開著、沒人在等、單子卻沒結案 | `engine status` 看 `health` 欄位——它會寫出原因與下一步 |
| 改了引擎但 session 看不到新工具 | session 端還是舊版 | 重連 MCP（上面第二列） |

### 8. 跑測試（要改引擎的人）

```sh
python -m pytest tests/ -q     # 920 passed
```

### 9. 授權與回報

引擎採 [The Unlicense](LICENSE)。問題與建議請在 GitHub Issues 回報，
**先移除專案資料、憑證與對話內容**——`fbf_engine.db`、`.fbf/credentials.json`、
session UUID 都不該外流。

## 目錄

- [開始使用（從下載到第一次跑起來）](#開始使用從-github-下載到第一次跑起來)

1. [它是什麼](#1-它是什麼)
2. [快速開始（啟動四段）](#2-快速開始啟動四段)
3. [完整技能清單](#3-完整技能清單)
4. [每個角色每一關做什麼](#4-每個角色每一關做什麼)
5. [防止工作流漂移的機制](#5-防止工作流漂移的機制)
6. [自動 COMPACT 機制](#6-自動-compact-機制)
7. [需求變了怎麼辦](#7-需求變了怎麼辦)
8. [宿主支援矩陣](#8-宿主支援矩陣)
9. [檔案地圖](#9-檔案地圖)
10. [測試](#10-測試)
11. [需要人親自做的事](#11-需要人親自做的事)
12. [自上次公開版之後的新增](#12-自上次公開版之後的新增)
13. [致謝與授權](#13-致謝與授權)

---

## 1. 它是什麼

FBF ENGINE 是一個**跑在你專案裡的協調器**。它不自己寫程式，它**管**那些會寫程式的
AI 代理怎麼排隊、怎麼交件、怎麼驗收、怎麼在有人跑錯時把它拉回來。

### 1.1 核心設計原則

| 原則 | 白話說明 |
|---|---|
| **十狀態工單** | 一張單從 `backlog` 走到 `closed`，中間每一關都有指定角色、必交欄位、合法轉移。 |
| **狀態只由協調器推進** | 代理**不能**自己宣告「我做好了」。它只能交件，狀態由引擎判。 |
| **SQLite 是唯一資料正本** | 不產生任何工單／ISSUE 檔案——多一份版本就多一份錯亂的機會。 |
| **交件契約由派工提示詞攜帶** | 來源與守衛是**同一份** `workflow.stage_contract`，不會兩邊說法不同。 |
| **回執必須可查** | 每一筆提交都要在宿主平台上查得到，才算可信；查不到≠完成。 |
| **人類命令不下放給 session** | 寫入操作必須來自可信的 host 綁定 session；session 不能自己升權。 |
| **送進 session 的只有提示詞** | 工作狀態（工單內容、驗收題目、規格）**留在磁碟上**，角色自己去讀。 |
| **能程式限死就不要賭提示詞** | 凡是能由正本、身分、版本或證據判定的行為，一律由程式守衛：結構化欄位 ＋ 硬 gate，不靠提示詞概率。 |
| **驗證邊界切三層** | 邏輯／鏈路／產出。**鏈路層不准用 mock 取證**——「驗收 PASS 但上線即壞」最常見的原因。 |
| **規則不可破，但出路要留** | 有些門檻在這台機器上結構性不可達 → 唯一出路是**人核准一次**（`threshold approve`），而不是放寬規則。 |
| **引擎判死要問人** | 引擎停擺時立刻寫 journal 並報出原因＋下一步，**不靜靜停住**；要人出手時把「做哪一步」寫清楚。 |

### 1.2 三個角色一句話

- **PLANNER** — 決定「要做什麼、做多少、算不算做完」。
- **THINKER** — 想辦法（至少兩案），並且**獨立判斷別人做的對不對**。
- **WORKER** — 真的做出產物，附上指紋（路徑／大小／SHA-256）。

三者的邊界是硬性的：**WORKER 不定驗收標準，THINKER 不宣布專案完成，PLANNER 不動手施工。**

### 1.3 它長什麼樣

```
GRILL ME（訪談：PLANNER 一輪問一組 → 交出訪談紀錄）
   │
   ├─ 設計決策回報 → PLANNER 交出「你提示詞裡沒提到的品味與設計決策」＋考慮過的其他選項
   │
需求（人確認）  ← 你看過訪談紀錄與那份清單之後再點頭
   │
   ├─ DECOMPOSE ─→ PLANNER 三句話原則拆成一張張工單
   │
   └─ 流水線（每張單獨立走完）
        backlog → design → acceptance_design → build → verify → adjudicate → closed
                            ↑                                │
                            └──── rework_*（退回支線）←──────┘
```

---

## 2. 快速開始（啟動四段）

### 段 1：某個專案加入引擎

```bash
python fbf.py join --project <專案路徑>
```

會做三件事：建正本（`fbf_engine.db`）＋ 寫專案層 MCP 設定（`opencode.json`、`.mcp.json`）
＋ 建三個角色席位（P1／T1／W1）。

**也可以讓 session 自己加入**（在專案目錄下開一個 session，呼叫一次就行）：

```
fbflow_project_join
```

它會建正本、建席位、寫設定，並**把這個 session 綁到該專案**——
之後同一個 session 的其他工具立刻能用，不用重開連線。

### 段 2：GRILL ME（需求訪談）

在目標專案開啟三個已載入 MCP 設定的工作階段，各自呼叫 `fbflow_register`。角色與簡稱分別填 PLANNER／P1、THINKER／T1、WORKER／W1。

```bash
python fbf.py engine tick --once --project <專案路徑>
```

引擎會派 `grill` 棒給 PLANNER。它先讀專案文件，再依 Spec Kit 的
`specify`、`clarify`、`checklist` 草擬規格、追問會影響結果的缺口、檢查需求是否清楚且可驗證。
引擎列出目標專案根目錄現有的常用文件，由 PLANNER 依內建步驟完成訪談。
最後 PLANNER **用自己的話複述**。此時**禁止建工單**。

訪談是**多輪**的：PLANNER **一次問一組**（把現在能問的問題一次列出來、編號、每題附上
它的建議答案），等你回答後再問下一輪；**查得到的事實它自己查**，不拿來問你。
**訪談結束由 PLANNER 判斷**（沒有未決的問題了才收工）。

訪談結束時它會**交出訪談紀錄**：問過哪些題、每題它的建議與**你的原話**、
這一場涵蓋了哪些需求。紀錄會留在正本裡，你隨時可以看全文：

```bash
python fbf.py requirement interview --project <專案路徑> --id R-001
```

**沒有訪談紀錄的需求不能被確認**（引擎會擋下來）——「問過什麼」要在正本裡查得到，
不能只存在被壓縮掉的對話裡。

GRILL 階段還必須問清楚一件容易被忽略的事：**這需求要驗到哪一層**——
邏輯（mock 可驗）／鏈路（上下游真的動，必須真打）／產出（真產出＋人工看）。
PLANNER 把層級寫進 `fbflow_requirement_draft` 的 `validation_layers`，**隨需求凍結**；
只宣告邏輯層卻寫了鏈路條款，引擎會直接擋下來重訪談（見 §4.14）。

### 段 3：設計決策回報（訪談結束就接）

訪談結束後、**不等你確認需求**，引擎就派一棒給 PLANNER，要它把
**「自己想到、但你的提示詞裡沒提到的品味與設計決策」**交給你看，
每一項還要附上**它考慮過但沒選的選項**。

來源有兩個：剛剛 GRILL ME 的訪談過程（你問過、我答過、我推敲過的），
以及提供給它的規格書與文件。**訪談裡沒寫進草稿、文件裡也沒寫的**，
就是這一關要找出來的東西。

沒有符合條件的，它會明講「沒有」——這一關不建工單、也不擋住任何人，
清單會留在正本（journal）裡。

### 段 4：你確認需求，然後生成工單、開始流水線

需求草稿有版本號（PLANNER 每改一次草稿，版本 +1）。
你按下「同意」＝**確認你看到的那一版**：

```bash
python fbf.py requirement confirm --project <專案路徑> \
    --id R-001 --version 1 --confirmed-by <你的名>
```

版本對不上就拒絕，不讓你確認到舊版內容。

需求確認之後 → 引擎派 `decompose` 棒給 PLANNER →
三句話原則拆單 → PLANNER 呼叫 `fbflow_decompose_complete` 交件，引擎核對
**每一條已確認需求都有工單**才放行拆單棒 → 之後每趟 tick 自動推進流水線。

### 日常查看

```bash
python fbf.py engine status  --project <專案路徑>   # 協調器現況
python fbf.py dashboard     --project <專案路徑>   # 後台網頁（唯讀，預設 127.0.0.1:8788）
python fbf.py office        --project <專案路徑>   # FBF 辦公室（點陣小人 × live 狀態，唯讀，預設 127.0.0.1:8790）
python fbf.py awaiting list  --project <專案路徑>   # 待人裁決項
python fbf.py role list     --project <專案路徑>   # 席位與綁定
```

**後台網頁是唯讀旁路**：只讀正本，不寫正本、不拿租約、不打擾任何 session。
**預設只綁 `127.0.0.1`**；要讓區網看得到必須明確指定 `--host 0.0.0.0`。

**FBF 辦公室**（`fbf.py office`）＝點陣小人視覺 × live 工作流狀態：
每張桌是一個席位，小人在敲鍵盤＝那個席位手上有一棒（名牌下方是工單代號與棒別）；
左牆是整體進度與里程碑，右牆是待人類裁決（可點擊看細節與裁決命令）。
視覺規格＝定案版 v4.2（`design/pixel-office-concept.html`），幾何不動，只換資料層。
**產能諮詢也在頁面上**：引擎問「要不要多開席位」時，頁面有〈需要人回覆〉區塊，
可直接在網頁上回覆（走引擎本來就允許 session 回報的同一條路）。
但**工單／ISSUE 的裁決不在網頁上做**——那條只在人類控制面（CLI）。

**待你裁決是動畫左邊的對話框**（2026-12-15，DEC-044／045／046／047）：
**辦公室居於畫面中央**，左邊浮著紅框〈⚠ 需要你裁決 N〉，
框寬 260px，**框裡只有三樣**：要裁決的問題（單號＋標題＋白話原因）、
**可以打字的輸入框**、**負責角色（PLANNER）的回覆**。
在框裡打一句就會送到那個角色的終端（問 ≠ 裁決）——
**送出在背景執行、HTTP 立刻回應**（宿主 CLI 最多會等 120 秒，
同步送出會讓頁面看起來「沒反應」）；輸入框**也不會被每 4 秒的頁面更新吃掉**
（草稿保留＋焦點還原）。裁決命令改由點 canvas 右牆看板開的面板給；
分頁標題帶數字（`⚠ N 項待裁決`）。

---

## 3. 完整技能清單

### 3.1 MCP 工具（45 個）

> **session 用 MCP 工具，不要用 CLI。** CLI 是人類控制面。

| 工具 | 誰能呼叫 | 必填 | 用途 |
|---|---|---|---|
| `fbflow_project_join` | 任何人 | — | 把目前專案加入引擎（建正本＋席位＋設定檔），並把自己綁到該專案 |
| `fbflow_register` | 任何人 | `role`, `short_name` | 認領一個角色席位，取得**專屬提示詞**（含專屬 UUID） |
| `fbflow_request_seat_release` | 任何人 | `role`, `short_name`, `reason` | **請人釋放席位**：只敲門送請求，**不自己釋放**；人點頭後引擎才釋放並保留給你（席位是空的不用呼叫） |
| `fbflow_read` | 任何人 | `target_kind`, `target_id` | 讀正本快照：`work`／`issue`／`requirement`／`milestone`／`instruction` |
| `fbflow_status` | 任何人 | — | 整體現況：待辦工單、席位、待人裁決、健康巡檢、收合紀錄與收合方式、已取代工單 |
| `fbflow_requirement_draft` | PLANNER | `text`, `criterion`, `validation_layers`, `premortem` | **需求草稿**：儲存／更新待人確認的規格（帶版本號）＋宣告這需求要驗到哪一層＋**事前驗尸的三筆死因與對策**（沒倒推過就存不進去） |
| `fbflow_grill_notes_complete` | PLANNER | `task_id`, `interview` | **交出訪談紀錄**——問過哪些題、每題你的建議與使用者的原話、這一場涵蓋哪些需求；**訪談結束由 PLANNER 判斷**，交件後需求才可以被確認 |
| `fbflow_decompose_complete` | PLANNER | `task_id` | **拆單完成交件**——引擎核對每一條已確認需求都有工單才放行 |
| `fbflow_design_notes_complete` | PLANNER | `task_id`, `notes` | **交出設計決策回報**——把「你提示詞裡沒提到的品味與設計決策」清單交回來（引擎存進 journal；空白不收） |
| `fbflow_work_create` | PLANNER | `title`, `requirement_id`, `content`, `validation_layers` | 建立一張工單（`backlog` 狀態）＋宣告本單驗哪幾層 |
| `fbflow_work_update` | PLANNER | `work_id`, `reason`, `session_uuid` | **待辦工單原地改**：還沒派工、沒交件、沒證據的單可以直接改（不必為它開一張假單） |
| `fbflow_work_supersede` | PLANNER | `work_id`, `replacement_work_ids`, `reason`, `session_uuid` | 把已發出的工單標成**已取代**（需求變了 → 開新單）；取代者留空＝**純取消**（理由必填） |
| `fbflow_issue_create` | WORKER / THINKER | `work_id`, `trigger_kind`, `problem`, `location`, `tried`, `impact`, `question`, `completion_criteria` | 發起 ISSUE：目前工單無法往前，或需要 PLANNER 裁決 |
| `fbflow_milestone_create` | PLANNER | `seq`, `name`, `outcome`, `requirement_ids` | 建立里程碑（分段目標，防長流程偏移）；**必須宣告它交付哪條需求**（沒需求 → `milestone.no_requirement`） |
| `fbflow_report_work` | 任何人 | `task_id`, `work_id`, `expected_version`, `payload`, `message_id`, `session_uuid` | **交件**（不改狀態；狀態由引擎判） |
| `fbflow_report_issue` | 任何人 | `task_id`, `issue_id`, `expected_version`, `payload`, `message_id`, `session_uuid` | 交 ISSUE 的處理結果 |
| `fbflow_report_milestone` | PLANNER | `task_id`, `milestone_id`, `expected_version`, `action`, `session_uuid` | 里程碑檢視：`continue`／`add_work`／`await_human` |
| `fbflow_report_project_review` | PLANNER | `task_id`, `expected_version`, `action`, `session_uuid` | 專案結案檢視（判定＋引擎復盤） |
| `fbflow_report_capacity` | PLANNER | `task_id`, `decision` | **回報使用者對「要不要多開席位」的決定**（`decision` 只能是 `add_seats`／`keep_as_is`／`open_parallel_work`／`relax_dependency`；使用者還沒回答就不要呼叫） |
| `fbflow_report_post_close` | PLANNER | `task_id`, `expected_version`, `answers`, `session_uuid` | **結案後的改善詢問結果**（**逐項**問完 USER 後回報：每條建議要有證據編號與使用者原話，否決的也要記） |
| `fbflow_error_cleanup_report` | PLANNER / THINKER / WORKER | `task_id`, `pattern`, `search_terms`, `judgments`, `session_uuid` | **修完錯誤要立刻刪掉錯誤示例**：回報清掉了哪些同型用法、逐處判定保留的理由 |
| `fbflow_error_cleanup_complete` | WORKER | `task_id`, `expected_version`, `cleanup_result`, `session_uuid` | **結案總清交件**：整庫大掃除完成回報（含殘留數，殘留不為零不准結案） |
| `fbflow_verification_run` | 任何人 | `check_id` | **重跑一條已登記的形式驗證檢查**（正常模式必須通過＋能失敗示範模式必須抓到反例） |
| `fbflow_verification_revise` | 任何人 | `check_id`, `action` | **改驗證檢查的性質文字**（附變更理由）或把它**退場** |
| `fbflow_execution_log_append` | 任何人 | `stage`, `decision`, `reason`, `evidence_ref` | **記一列岔路決定**（決定、理由、證據指標）——**只追加**：寫錯要補新列取代，不准改舊列 |
| `fbflow_execution_log_review` | 任何人 | `reason`, `outcome`, `reviewer_model` | **寫一列跨模型審查**：另一個模型審本輪紀錄的結果（`reason` 恰好「無需注意」→ `outcome=pass`） |
| `fbflow_rule_review_complete` | PLANNER | `task_id`, `expected_version`, `judgments`, `session_uuid` | **交規則審查結果**（第三期 §8.2a）：逐條候選判定 `guard`／`skill`／`reject`，**漏判任一筆退件** |
| `fbflow_glossary_revise` | PLANNER | `term`, `definition`, `reason` | 修訂詞彙表裡某個術語的定義 |
| `fbflow_decision_record` | 任何人 | `title`, `decision` | 寫一筆給人看的決策紀錄 |
| `fbflow_ticket_create` | 任何人 | `map_id`, `type`, `title`, `question` | 開一張決策票 |
| `fbflow_input_ticket_create` | 任何人 | `requirement_id`, `title`, `question` | 開一張手工準備票（要人給資料） |
| `fbflow_ticket_claim` | 任何人 | `ticket_id` | 領一張決策票 |
| `fbflow_ticket_resolve` | 任何人 | `ticket_id`, `answer` | 解決一張決策票 |
| `fbflow_ticket_close_oos` | 任何人 | `ticket_id`, `reason` | 把一張決策票超界關閉 |
| `fbflow_reverify_complete` | THINKER | `task_id`, `results` | 交補驗結果 |
| `fbflow_chart_map_complete` | PLANNER | `task_id`, `chart` | 交畫地圖結果 |
| `fbflow_rechart_complete` | PLANNER | `task_id` | 交畢業迷霧結果 |
| `fbflow_map_abandon` | PLANNER | `map_id`, `reason` | 放棄這張地圖 |
| `fbflow_replan_complete` | PLANNER | `task_id` | 交重規劃結果 |
| `fbflow_feature_map_scan_complete` | THINKER | `task_id`, `drift` | **交功能地圖掃描結果**（§10.4b 第一波，**唯讀**那一棒） |
| `fbflow_feature_map_complete` | PLANNER | `task_id` | **交功能地圖維護結果**（§10.4b 第二波） |
| `fbflow_feature_map_skip` | PLANNER | `reason` | **宣告跳過本輪功能地圖維護**（§10.4c 的人的出口，理由必填） |
| `fbflow_arena_open` | PLANNER | `requirement_id`, `trigger_reason`, `scoring_criteria` | **開一場設計競賽**（§10.7）：三名候選各自提案 → 一名評判者依事先定死的標準評分 → 合成結論 |
| `fbflow_arena_candidate_complete` | PLANNER/THINKER/WORKER | `task_id`, `candidate` | 交出競賽候選方案 |
| `fbflow_arena_judge_complete` | PLANNER/THINKER/WORKER | `task_id`, `version`, `method`, `scores`, `requirement_unclear`, `grafted_items`, `synthesis` | 交出競賽評判結論（**缺版本或方法 → 整份丟棄**） |

#### 建單時可選的欄位

| 欄位 | 什麼時候用 |
|---|---|
| `validation_layers` | 本單驗哪幾層（`logic`／`chain`／`output`）——**必填**，必須是需求宣告層級的子集 |
| `layer_ownership` | 需求宣告、但本單不驗的層，歸屬哪張單：`{"chain": "W-011"}`——**沒有歸屬＝責任真空，引擎會擋** |
| `contract_on` | **契約先行（DUMMY）**：`{"W-001": "契約摘要"}`——等的是前置的契約而不是它結案（見 §4.13） |
| `depends_on` | 硬依賴：必須先結案的工單 ID |
| `expected_outputs` | `[{"path": "相對路徑"}]`——施工與重工交件時都要有對應的實體產物 |
| `shared_files` | **會寫、而且可能與別張單重疊的檔案**（相對路徑陣列）。切單時先把檔案範圍分開；分不開的要宣告 → 引擎讓寫同一檔案的施工棒**串行**。**不准漏報來換平行**（§10.9.5） |
| `reused_tool_ids` | **引用既有復用工具**（`reusable_tools` 表的 id 陣列）。切單或設計前先查那張表；有現成工具能涵蓋的工單寫成接上既有工具。引用不存在的 id → 建單退件 `tool.unknown`（§8.8b） |
| `skill` | 這張單用哪一套專案 SKILL 做 |
| `milestone_id` | 掛在某個里程碑底下 |

#### 交件工具的共同規則

- `expected_version` 用 `fbflow_read` 讀到的版本；**版本不對就是退件**（樂觀鎖）。
- `stage` 可以留空——引擎依 `task_id` 判定這一棒。
- `message_id` **照抄派工訊息裡那一個**（引擎為這一輪發的）。
  不要自己編、**不可沿用上一輪的**——沿用會被引擎以 `receipt.message_reused` 退件。
- `session_uuid` 是註冊時發給你的專屬 UUID（只有你知道）。
  **如果你的上下文裡沒有那組 UUID**（多半被上下文收合清掉了）→ 呼叫
  `fbflow_register(role=<你的角色>, short_name=<你的簡稱>)` **重新認領**，
  它會發一組新的 UUID，然後立刻用新的 UUID 重交。
- `payload` 必須是 **JSON 物件**——不要先 `json.dumps` 成字串再送。
  送成字串引擎會回 `INPUT-INVALID` 並告訴你長度；能解析成物件的相容輸入引擎會照收。
- **payload 要含派工提示詞「現在這一棒」列出的每一個欄位，外加 `handoff`（八欄）**。
- 同一組參數**重送是冪等的**：引擎回傳原本的 submission ID，不會重複提交。

### 3.2 CLI 指令（人類控制面）

```
fbf.py --project <專案路徑> <子命令>

init                  建立專案正本
join                  某個專案加入這個 MCP（段 1）
install               安裝這個 MCP（全域，不綁任何專案）
install-claude-command  安裝 Claude Code 的 /FBF_ENGINE_MCP 斜線指令檔（全域喚醒靠它）
skill-library         管理共用 skill 庫（--path <庫>／--clear；不帶參數＝只看現況）

requirement confirm    確認需求（或建立並確認）——＝你按下「同意」；可加 --id --version 確認指定版本
                      建立並確認時要帶 --premortem「死因=對策」×3（事前驗尸，硬門檻）
engine tick            跑一趟 tick
engine status          協調器現況（含健康巡檢、待人裁決、收合紀錄）
awaiting list          列出待人裁決項
awaiting resolve       裁決待人處理項
threshold approve      核准某一條驗收門檻的修訂（一次核准只對一次修訂有效）
manual list            列出還沒人測的待人測條款（需要真實資源、功能完成後由人測）
manual resolve         人把一條待人測條款的結果記進正本（passed／failed）
project close          專案結案（需通過雙向追溯）
project reopen         專案已結案 → 開新專案（發新的專案代碼）
project codes          這個專案開過幾輪（每一輪一個專案代碼）
role add               建立角色席位
role list              列出角色席位與綁定狀態
role release           釋放席位（原本的 session 中斷時，讓新的 session 接管）
seat requests          列出席位釋放請求（人看得到的那一份）
session bind           綁定 session 到角色
session list           列出角色綁定
session revoke         撤銷綁定
compact mode           設定上下文收合方式（目前只有 compact）
compact status         收合方式、各宿主指令對照、收合紀錄
review summary         結案結果與選填回饋（--feedback 每輪可補一次）
review improvements    引擎改善建議（結案復盤產出）
review improvement-status  標記某筆建議的處理狀態
review improvement-revise  修訂某筆建議的**內容**（同一筆 id；`--suggestion` 必填，
                        其他欄位不給就保持原值）
review rejections      每一次退件的 LOG
review post-close     結案後的改善詢問：問了沒、USER 答了什麼、三類產出
review instructions   工作指示（WI）：跨工單累積的經驗庫
dashboard              後台網頁（唯讀儀表板）
office                 FBF 辦公室（點陣小人視覺 × live 工作流狀態，唯讀；--host／--port）
capacity advisories    列出產能詢（引擎問人要不要多開席位的紀錄）
contract               印出交件契約
cleanup list           列出錯誤示例清除紀錄（清掉了什麼、保留了什麼、理由）
cleanup skip           判定「這處不清」並留下理由
design-notes complete  交出設計決策回報（人的出口：卡住時人自己講）
work confirm-proof     標記某張工單的承重事實與證明等級（**五級只能人標**）
work list              列出工單（含待人清單、承重事實、風險旗標）
rule list              規則與強制機制總帳（規則本體在專案設定檔，總帳在資料庫）
rule add               把一條永久規則建列（來歷、修法、強制方式）
rule promote            人裁示把候選升級成守衛（不受門檻限制；理由記日誌）
rule waive             豁免某條規則（**必須有到期日與批准人**）
rule retire            退場某條規則（**必須有理由與批准人**）
rule reactivate        讓退場的規則回來
rule baseline          調棘輪基準（**只准降，不准升**）
feature-map skip       宣告跳過本輪功能地圖維護（理由記日誌；人的出口）
verification list      列出形式驗證檢查（狀態、覆蓋檔案、性質文字）
verification approve-property  核准驗證檢查的性質文字（人是唯一能改性質的人）
```

除了用來建立正本的 `init` 和 `join`，操作正本的 CLI 指令都要求目標目錄**已經是 FBF 專案**
（有 `fbf_engine.db`）；不是就報 `project.not-found` 並指名要 `--project <專案路徑>`。

**引擎的安裝目錄整棵樹（含所有子目錄）都不存放專案資料**——想加入的專案必須在自己的
資料夾裡，正本、`opencode.json`、`.mcp.json`、憑證與派工日誌全部寫在**那個專案自己的資料夾**。

### 3.3 規則正本與專案 SKILL

| 檔案 | 誰讀 | 內容 |
|---|---|---|
| `SKILL.md` | 每個 session（經 `fbflow_register` 的私有提示詞） | 角色規則、每一棒的方法精神、資料格式 |
| `spec/FBF ENGINE工作流.md` | 人類＋引擎 | 規格正本：十狀態、ISSUE 六狀態、里程碑、結案檢視 |
| 專案層 `SKILL.md` | 該專案的 WORKER | 這個專案**自己的**技能（例如 `pdf-product-crops`） |
| `docs/decisions.md` | 人類 | 決策紀錄（含每次裁決的理由與替代方案） |
| `DEVIATIONS.md` | 人類 | **偏離規格的地方與為什麼**（含實測證據） |
| `HANDOFF.md` | 人類 | 本機交接紀錄，由 Git 排除 |

**安裝成 Skill**（讓 Claude Code／OpenCode／MiniMax Code 直接認得這套方法）：

```bash
# 不設共用庫（預設）：各自連到引擎正本
ln -s <引擎路徑>/SKILL.md ~/.claude/skills/FBF_ENGINE_MCP/SKILL.md
ln -s <引擎路徑>/SKILL.md ~/.config/opencode/skills/FBF_ENGINE_MCP/SKILL.md
```

想讓**所有 harness 共用同一份 skill**，見下一節。

### 3.3b 共用 skill 庫：一份實體，各 harness 都指過去

**問題**：每個 harness 各自在自己的設定目錄放一份 skill 註冊（`~/.claude/skills/`、
`~/.config/opencode/skills/`、`~/.minimax/skills/`…），裡面是指向引擎正本的連結。
看起來各有一份，實際是**散落各處的捷徑森林**：想找「我的 skill 在哪」得翻三個目錄；
每次重裝都在三處各留一份備份檔；harness 越多，越容易各自指向不同的地方。

**做法**：實體只放在 `<庫>/<skill id>/` 一處，各 harness 的 skill 目錄**指向那一份**。

```bash
# 設定共用庫（會寫進 ~/.config/fbf-engine/settings.json）並讓各 harness 指向它
python fbf.py skill-library --path ~/Documents/預設專案/SKILL

# 看現況（各 harness 現在指到哪裡）
python fbf.py skill-library

# 拿掉設定（各 harness 的連結仍指著舊庫；連結本身還能用）
python fbf.py skill-library --clear
```

`install` 與 `install-claude-command` 也接受 `--skill-library <庫>`（順便把路徑寫進設定檔）。

**庫裡放的是連結，不是複製一份**：

```
<庫>/FBF_ENGINE_MCP/SKILL.md      → <引擎>/SKILL.md
<庫>/FBF_ENGINE_MCP/README.md     → <引擎>/README.md
<庫>/FBF_ENGINE_MCP/工作流正本.md   → <引擎>/spec/FBF ENGINE工作流.md
~/.claude/skills/FBF_ENGINE_MCP    → <庫>/FBF_ENGINE_MCP
~/.config/opencode/skills/FBF_ENGINE_MCP → <庫>/FBF_ENGINE_MCP
~/.opencode/skills/FBF_ENGINE_MCP  → <庫>/FBF_ENGINE_MCP
~/.minimax/skills/FBF_ENGINE_MCP   → <庫>/FBF_ENGINE_MCP
```

所以**規則正本永遠只有一份**（引擎裡那個），規則改一次，所有 harness 同步生效。

**庫裡還放著第三方那一整池 skill**（原本在 `~/.agents/skills/`，128 個實體）。
`~/.agents/skills` 現在**指向共用庫** → 技能商店（`oc-skills`／`skillhub`）裝、
升級時寫進同一個根，不會又散落成兩份。

OpenCode 的 skill 掃描位置（[官方文件](https://opencode.ai/docs/skills/)）是
`~/.config/opencode/skills`、`~/.claude/skills`、`~/.agents/skills`——
**三個位置現在全部落在共用庫裡**，所以 OpenCode 讀到的就是同一份實體
（實測：OpenCode 的檔案監看器會直接訂閱 `<庫>` 目錄）。

行為守則：

- **沒有設定就沒有改變**（預設沿用原本的散落方式，不是例外）。
- 原本是散落的實體資料夾 → **先改名備份**（`.bak-<時間戳>`）再換成指向庫的連結。
- 使用者自己放的實體檔 → 不動（只回報）。
- 重跑同一個指令 → 全部顯示「已經指向共用庫」，不製造垃圾檔。
- 庫的路徑來源：**環境變數 `FBF_SKILL_LIBRARY` > 設定檔 > 沒有**。
  環境變數優先，臨時換一個庫測試不必改設定檔。

**不動的部分**：MiniMax Code 與 Claude Code 各自帶的 `caveman`、`ponytail`
（內容與技能商店版本不同，是 harness 自己那份）維持原樣。

### 3.3c 位置規則：正本在本機，外接磁碟只放停止開發的專案

| 東西 | 正本放哪 |
|---|---|
| 引擎（MCP 伺服器） | `~/Documents/預設專案/MCP/FBF_ENGINE` |
| 共用 skill 庫 | `~/Documents/預設專案/SKILL` |
| 正在開發的專案（含 `fbf_engine.db`） | `~/Documents/預設專案/<專案>` |
| 已經停止開發的專案 | 外接磁碟（只存放，不在那裡開工） |

**為什麼正在開發的東西不能只放外接磁碟**：它會被系統自動卸載並 fsck 修復
（實測一天內兩次）→ 放在上面的東西會中斷（行程的工作目錄失效、資料庫連線斷掉），
而且它是 exFAT，會不斷產生 AppleDouble 副作用檔（`._*`）。

**不要用捷徑鏡射專案**：舊路徑如果還要留，請留一份**說明檔**指明新位置，
不要留符號連結——連結會讓人（與設定檔）誤以為那裡還有正本。

搬移後必查清單（本機正本 + 全部設定檔都指向本機）：

```bash
grep -r '/Volumes/workplace' ~/.minimax/mcp.json ~/.claude.json \
     ~/.config/opencode/opencode.json <專案>/opencode.json <專案>/.mcp.json
python <引擎>/fbf.py engine tick --once --project ~/Documents/預設專案/<專案>
```

### 3.4 斜線指令 `/FBF_ENGINE_MCP`（OpenCode 與 Claude Code）

**skill 是模型自己決定要不要載入；斜線指令是人打字才會出現。** 兩者不同，
只把方法裝成 skill **不會**讓 `/FBF_ENGINE_MCP` 存在。

`fbf.py install` 會一併建立這個指令（安裝到 OpenCode 自己的設定目錄）：

| 東西 | 位置 | 誰觸發 |
|---|---|---|
| 斜線指令（OpenCode） | `~/.config/opencode/command/FBF_ENGINE_MCP.md` | **人**打 `/FBF_ENGINE_MCP` |
| 斜線指令（Claude Code） | `~/.claude/commands/FBF_ENGINE_MCP.md` | **人**打 `/FBF_ENGINE_MCP` |
| skill 正本（OpenCode） | `~/.config/opencode/skills/FBF_ENGINE_MCP/SKILL.md`（連到引擎） | **模型**自己決定載入 |
| skill 正本（Claude Code） | `~/.claude/skills/FBF_ENGINE_MCP/SKILL.md`（連到引擎） | **模型**自己決定載入 |

> 設了[共用 skill 庫](#33b-共用-skill-庫一份實體各-harness-都指過去)時，
> 上面兩個路徑會**指向庫裡那一份**，庫裡再連到引擎正本——層數多一層，規則正本仍只有一份。

`fbf.py install` 裝 OpenCode 那份；**Claude Code 那份用 `fbf.py install-claude-command`**
（兩個宿主各自掃自己的目錄，指令檔不存在＝那個宿主沒有這個指令）。

**指令名＝指令檔名去掉 `.md`**（OpenCode 的規則）→ 檔名必須剛好是 `FBF_ENGINE_MCP.md`，
而且比對**大小寫敏感**。

指令本體**不內嵌規則**：它只叫 session 用 `skill` 工具載入 skill 正本，
並附一個正本路徑當備援 → **規則只有一份**，改了規則指令不用跟著改。

安裝時的行為：

- 既有指令檔**內容一模一樣** → 不寫、不備份（重跑安裝不製造垃圾檔）。
- 既有指令檔**內容不同** → **先備份**（檔名加時間戳）再覆寫。
- skill 連結已指向引擎正本 → 不動；指向別處 → 先備份再改連；是實體檔 → 不動。

OpenCode 的設定變更**即時生效**，不用重啟 server 或 TUI。
（官方文件建議用複數的 `commands/`；`command/` 與 `commands/` **兩個都會被掃描**，
指令名的規則完全相同。）

---

## 4. 每個角色每一關做什麼

### 4.1 工單十狀態總表

```
backlog → design → acceptance_design → build → verify → adjudicate
                                                          ↓
                                                          ├─ closed
                                                          └─ rework_design → rework_acceptance_design
                                                                       → rework_build → verify（循環）
```

| 狀態 | 中文 | 由誰做 | 必交欄位 |
|---|---|---|---|
| `backlog` | 待派工 | 引擎 | — |
| `design` | 解法設計中 | THINKER | `solutions`, `design_note` |
| `acceptance_design` | 驗收方式設計中 | PLANNER | `selection`, `checks` |
| `build` | 施工中 | WORKER | `outputs`, `done`, `unfinished`, `selfcheck`, `cases_ran` |
| `verify` | 驗收中 | THINKER | `results`, `cases_ran` |
| `adjudicate` | 結案中 | PLANNER | `action`, `close_reason`, `rework_reason`, `rework_type`, `diagnosis`, `remedy` |
| `rework_design` | 重工解法設計中 | THINKER | `solutions`, `rework_plan` |
| `rework_acceptance_design` | 重工驗收方式設計中 | PLANNER | `selection`, `checks` |
| `rework_build` | 重工中 | WORKER | `outputs`, `done`, `unfinished`, `selfcheck`, `cases_ran` |
| `closed` | 已結案 | 引擎 | — |

**ISSUE 六狀態**：`raised`（發起中）→ `designing`（THINKER 出兩解法）→ `handling`
（PLANNER 挑一案寫對策）→ `building`（WORKER 依對策施工）→ `adjudicating`
（原發起者結案）→ `closed`。對策沒生效就在**同一張單上重跑整個流程**；
**連續兩輪未結案就停下來等人類裁決**。

---

### 4.2 PLANNER — 決定「做什麼、做多少、算不算做完」

| 關卡 | 做什麼 | 交什麼 | 會被什麼擋 |
|---|---|---|---|
| **GRILL** | 讀專案文件；**一輪問一組**（frontier）：把現在能問的問題一次列出來、編號、每題附你的建議答案，等你回答後再問下一輪；**事實自己查**、不要問人；**訪談結束由 PLANNER 判斷**（frontier 空了才收工）；**用自己的話**複述任務／範圍／目標／預期產出；**問清楚這需求要驗到哪一層**（邏輯／鏈路／產出）；問你同不同意 | 需求草稿（`fbflow_requirement_draft`：文字＋完成條件＋`validation_layers`）＋**訪談紀錄**（`fbflow_grill_notes_complete`：問過哪些題、每題你的建議與使用者的原話、這一場涵蓋哪些需求——**訪談結束才會有交件，沒有交件的需求不能被確認**） | 未經人確認需求就建工單 → `requirement.unconfirmed`；鏈路字樣卻只宣告邏輯層 → `layer.conflict`；沒宣告層級 → `layer.missing`；**沒有訪談紀錄就確認需求** → `grill.interview_missing`；訪談紀錄形狀不對 → `grill.shape_invalid` |
| **設計決策回報** | 把**訪談過程與文件裡看到、但你提示詞裡沒提到的品味與設計決策**列出來，每項附上**考慮過但沒選的選項**與取捨；沒有就明講「沒有」，不為交差編造 | 設計決策清單（`fbflow_design_notes_complete`：清單原文，引擎存進 journal） | 沒有待拆單的需求 → 不派；拆單進行中 → 不插這一關；空白清單 → 不收（`ValueError`） |
| **DECOMPOSE** | 三句話原則拆單；垂直切片；**一張工單＝一條端到端可驗收的路徑**；標題出現「而且」就拆；**逐張宣告本單驗哪幾層**，需求宣告但本單不驗的層要指明歸屬哪張單 | 新工單（`fbflow_work_create`）＋拆單完成交件（`fbflow_decompose_complete`） | 需求未確認 → `requirement.unconfirmed`；層級超出需求 → `layer.not_declared`；層沒歸屬 → `layer.ownership_missing`；需求沒工單負責 → `layer.uncovered` |
| **acceptance_design** | 為這張單設計**可執行的驗收方式**：每條 check 指向一條已確認需求，寫明 `method`／`scope`／`threshold`／`evidence`／`required`／`execution_kind`／**`layer`**（驗哪一層）；**`evidence` 兩種形狀都收**：字串（要附什麼證據）或指紋物件 `{path, size, sha256}`（物件必須有 `path`）；挑選 THINKER 的哪一案（`selection`）；**靠外部閘門「接受」當證據的 check 必須再加一條對帳條款**；**需要真實資源才能驗的條款（信箱／SMTP 帳號／API 金鑰）宣告成 `execution_kind=manual` ＋ `manual_needs`／`manual_how`**（待人測，開發流程不判定） | `selection`, `checks` | 沒選案 → `selection.missing`；案號不存在 → `selection.unknown_solution`；沒檢查 → `checks.missing`；check 指向未確認需求 → `check.requirement_unknown`；門檻被放寬 → `check.threshold_lowered`；required 被降級 → `check.required_downgraded`；check 沒標層 → `check.layer_missing`；**鏈路層用 mock 取證 → `check.chain_mocked`**；**待人測條款沒說明要備什麼真實資源 → `check.manual_needs_missing`** |
| **milestone_review** | 對照里程碑的 `outcome` 判斷要不要繼續 | `action`＝`continue`／`add_work`／`await_human` | 動作不合法 → `review.diagnosis_invalid`；動作與處置不匹配 → `review.remedy_invalid` |
| **adjudicate** | 看驗收結果裁決：`close`（附 `close_reason`）／`rework`（附 `rework_reason` + `rework_type`：施工錯／驗收錯／解法錯）／`review`（附 `diagnosis` + `remedy`） | 依 `action` 只交需要的那組欄位 | 動作不合法 → `action.invalid`；`rework_type` 不合法 → `rework_type.invalid`；重工次數到上限 → `rework.limit_reached` |
| **project_review** | **專案層級**判定「任務目標到底有沒有達成」＋順便做引擎復盤 | `action`＋`improvements` | 動作不合法 → `action.invalid` |
| **—（授權）** | `fbflow_work_create`／`fbflow_work_supersede`／`fbflow_milestone_create` | — | 席位角色不符 → `ROLE-DENIED` |

**PLANNER 的紅線**：需求未經人類明確確認前不得建立工單；所有 required 的 check 都 PASS
才可以 close；**總判由程式算，不採信自稱**；若原因是「驗收方式訂錯了」要回設計驗收方式
（revision），**不能把它偽裝成重做施工**。

---

### 4.3 THINKER — 想辦法，並獨立判斷別人做的對不對

| 關卡 | 做什麼 | 交什麼 | 會被什麼擋 |
|---|---|---|---|
| **design** | **一棒產出至少兩案解法**（不分派 SUBAGENT）：`approach`／`cost`／`change_scope`／`effort`／`risk`／`verifiable_by`（選填 `reuses`）；兩案要**實質不同**；**各標一個優先序**：`fastest`（最快達到驗收）與 `best`（限制內整體最佳）；寫 `design_note`（三句話，並**估施工時間**——超過 30 分鐘要說明拆不動的原因） | `solutions`, `design_note` | 少於兩案 → `solutions.count`；兩案實質相同 → `solution.too_similar`；欄位缺 → `solution.field_missing`；**沒分 fastest／best → `solution.priority_invalid`**；缺設計說明 → `design_note.missing` |
| **verify** | **按 `checks` 逐條執行驗收**，每條給結果與理由；證據要能重跑；**每條 result 的 `evidence` 是單一物件** `{path, size, sha256}`（引擎也收清單，取第一個有 `path` 的） | `results`（每條 check 一筆結果）, `cases_ran` | 沒結果 → `result.missing`；狀態不合法 → `result.status_invalid`；結果沒附證據 → `result.evidence_missing`；`cases_ran=0` 卻宣稱已驗 → `cases_ran.zero`；**驗自己在本工單的施工** → `verify.self_conflict`；缺交接檔 → `handoff.missing` |
| **rework_design** | 針對退回原因重新設計解法，並**引用那個原因** | `solutions`, `rework_plan` | 同 design |
| **ISSUE 發起** | 同一個問題撞三次就停下來發 ISSUE，不要硬撞第四次 | ISSUE 單 | 欄位缺 → `issue.field_missing`；連續未結案 → `issue.return_limit` |

**THINKER 的紅線**：不決定整體範圍；不宣布專案完成；**不可驗自己在本工單的施工**。

---

### 4.4 WORKER — 真的做出產物

| 關卡 | 做什麼 | 交什麼 | 會被什麼擋 |
|---|---|---|---|
| **build** | 依需求／解法／驗收方式做；**交付前先自己照 PLANNER 設計的驗收方式自檢一遍** | `outputs`（產物指紋：路徑／大小／SHA-256）、`done`、`unfinished`、`selfcheck`、`cases_ran` | 產物核不到 → `evidence.missing`；大小或雜湊對不上 → `evidence.hash_mismatch`；沒交指紋 → `outputs.missing`；缺已完成事項 → `done.missing`；`unfinished` 不是清單 → `unfinished.invalid`；缺自檢 → `selfcheck.missing`；缺交接檔 → `handoff.missing` |
| **rework_build** | 依退回原因重做 | 同上 | 同上 |
| **ISSUE 對策施工** | 依 PLANNER 的對策執行 | `outputs`, `selfcheck` | 同上 |
| **ISSUE 結案** | 對策生效 → `resolution`；沒生效 → `return_reason`（**二選一，不可都給**） | 依動作只交一項 | 二選一都給 → `issue.field_missing` |

**WORKER 的紅線**：不決定驗收標準，也不宣布過不過；**案例數不得灌水**（純文件／人工檢視要
自報 `execution_kind=review` 並附審閱紀錄；整張單都是待人測時填 0 並自報 `execution_kind=manual`）；**不要自己改驗收方式**——那是 PLANNER 的權限。

---

### 4.5 交接檔（handoff）— 每一棒都要交

固定八欄，缺了整份退件：

`ROLE`｜`OPEN WORK`｜`SUBAGENTS RUNNING`｜`RULES AND NUMBERS IN FORCE`｜`RECIPES`｜
`DECISIONS AND WHY`｜`LESSONS`｜`SPEND`

交接檔是**跨棒的唯一線索**：下一棒靠它知道上一棒做了什麼、為什麼這麼做、還欠什麼。

### 4.6 里程碑與專案結案檢視

- **milestones**＝防止長施工流程在過程中偏移方向的**分段**機制。
- **結案**＝**專案層級**「任務目標到底有沒有達成」的判定，**不依賴 `milestones` 表有資料**。

所有單據都標示結案後，引擎自動通知 PLANNER 做一棒**專案結案檢視**：

| 動作 | 意思 | 結果 |
|---|---|---|
| `complete` | 產出對得上任務目標 → 達成 | 引擎自動跑**雙向追溯**，**通過才標專案結案**；不通過就不得結案 |
| `add_work` | 目標還沒達成 | 針對未完成的部分開新工單；新工單完成後再觸發一輪 |
| `await_human` | 停下來 | 等人裁決 |

同一個回報還要交**引擎改善建議**（結案復盤）。復盤依據是**退件紀錄**，
引擎會把每一筆退件編號、標出階段與缺口代碼給它——**照抄階段，不要憑印象改寫**。

```bash
python fbf.py review improvements --project <專案路徑>   # 引擎改善建議
python fbf.py review rejections  --project <專案路徑>    # 每一次退件的 LOG
python fbf.py review post-close  --project <專案路徑>    # 結案後的改善詢問與三類產出
python fbf.py review instructions --project <專案路徑>   # 工作指示（跨工單的經驗庫）
```

### 4.7 三個「不被工單綁住」的機制

工單是引擎的基本單位，但有三件事**不該被單張工單綁住**——
它們跨越工單、跨越專案，所以引擎另外提供三條路徑。

#### 工單大小看失敗成本（原則上 30 分鐘一張）

分解時只考慮「複雜度」（好不好做）會漏掉**失敗成本**：
一張超大的工單產出不如預期時，浪費的是整張的時間與花費。

實測（一份 988 頁型錄的專案）：988 頁那張單獨燒掉全案 **81.9%** 的
token（161M／197M）、跑了 **182 分鐘**；同一案的 12 頁試點單只要
**15 分鐘／12M**——量差 13 倍，工單數卻只差 1 張。

所以：**單張工單的施工時間原則上不超過 30 分鐘**。

這是**判斷依據，不是硬門檻**——引擎不會擋單。由兩處各自判斷：

| 誰 | 什麼時候判 | 要做什麼 |
|---|---|---|
| PLANNER | 分解需求時 | 估算每張單的施工時間；超過就拆 |
| THINKER | 解法設計時 | 在 `design_note` 裡估施工時間；估超過要說明預估時間與拆不動的原因 |

**拆不動就明講**：「遷移整個資料庫」沒有「先遷移一半」這種中間狀態——
**不要硬拆成假的兩張**，在工單裡寫清楚預估時間與原因。

沒有換算公式（不給「1 頁 0.15 分鐘」這種）——公式會被無腦套用。
估算靠**同型態工單的實績**與「**做壞了能不能承受重做一次**」。

#### 工作指示（WI）：跨工單的經驗累積

一張 3 小時的工作拆成 6 張半小時的工單，**內容幾乎一樣**——
前面那張踩過的坑，後面 5 張必須拿得到，否則等於從零做六次。

| 誰 | 什麼時候 | 做什麼 |
|---|---|---|
| PLANNER | **結案時** | 隨 `instructions` 交「這張單踩過什麼坑、怎麼解的」 |
| 引擎 | 派工時 | 依**標籤**（專案 SKILL／需求 id）配對，**直接帶進派工提示詞** |

**誰拿 WI**：

| 棒 | 拿 WI | 理由 |
|---|---|---|
| WORKER（施工） | ✅ | 開工的人要知道前面同類工單踩過什麼坑、怎麼解 |
| PLANNER（驗收方式設計＝挑選解法） | ✅ | 選案時多一分參考：哪些做法已被驗證可行 |
| **THINKER（解法設計）** | ❌ | **提示詞污染**——設計時不受既有做法的框限 |

**「設計要獨立，選擇才需要參考」**——THINKER 一棒直接產兩案靠的就是思路不受限；
若設計時就被既有做法框住，那「兩案」會變成同一案。

最多帶 **3 條**（提示詞有字數上限，帶太多會把方法段擠掉）。
**不完整的 WI 不進表**（只有問題沒有解法的是半句話）。

**WI 在寫入時就蒸餾成一句話摘要**（去開頭贅語、取第一個完整句）→
表裡存的、派工時帶的，是**同一份摘要**。完整敘述留在正本（`fbflow_read` 查得到）。

#### 結案後主動問一次

專案結案（雙向追溯通過）**之後**，引擎派一則提示詞給 PLANNER，
讓它**去問 USER** 三個問題：

1. 要不要產生 **MCP 改善意見**（這次流程中引擎哪裡該改）？
2. 要不要產生 **搭配 SKILL 的改善意見**（這個專案 SKILL 哪裡該改）？
3. 要不要**從這次工作分析出新的 SKILL**？

**三個都可以不要**——USER 說不要就不要，不要為了交差而硬做。
**新 SKILL 只記需求**（name／purpose／source）：生成要用
**Claude Code 的 skill 建立工具**，不是引擎的職責。

```bash
python fbf.py review post-close --project <專案路徑>   # 問了沒、USER 答了什麼、三類產出
```

#### 引擎版本落後 → 提醒人重連

**改了引擎之後，還活著的 session 仍是舊版**——它的 MCP server 是啟動時
那一版的程式碼 → **新增的工具它看不到、用不了**。

引擎會**主動偵測**（**正在服務的 MCP server 每次被呼叫時回報自己這份程式碼的版本**），
並在**兩個管道**提醒：

| 管道 | 為什麼需要 |
|---|---|
| 派工提示詞尾端 | 收到派工的人最可能立刻看到 |
| `fbflow_status` 的回應 | **每輪都會呼叫的工具**——有些 session 是被喚醒的、不會看到派工提示詞 |

**重連只能由人做**：把 `/mcp reconnect fbf-engine` 送進宿主終端 →
那是 bracketed paste → **斜線指令不會被當指令執行**（PID 不變）；
宿主 CLI 也沒有重連子指令。所以提醒的措辭寫「**請人**執行」。

**重連後會自己好**：新 server 第一次被呼叫時就會回報新版本 → 不再被判落後。

```bash
python fbf.py engine status --project <專案路徑>   # 看各 session 的引擎版本與是否落後
```

### 4.8 派工閘門：一張一張派，閒置了才能派

**同一個 session 手上只留一張單**，而且**閒置了才派**。

理由很直接：一張 3 小時的工作拆成 6 張，如果引擎**一次全派下去**，
那個 session 還是會**一次做完**——**拆單就變成沒有意義**。
所以閘門放在**建單層**，不是送出層。

| 問 | 怎麼答 |
|---|---|
| 手上還有單嗎？ | 正本：該 session 有沒有**開著的 task** |
| 它現在在忙嗎？ | 宿主 CLI 認得這個 agent 忙不忙（`working`／`done`） |
| 查不到？ | **不擋**——沒有證據說它忙，擋了只會卡死 |

**不能接單時**：**不建 task**，那張單留在正本裡等下一趟 tick
（journal 記 `dispatch.deferred`，tick 報告有 `deferred_dispatch`）。
**延後不等於丟掉**，而且**席位忙 ≠ 沒人接手**（不會叫不該叫的人去開 session）。

連帶修掉一個會卡死的洞：**開新工單時會收掉還開著的「專案結案檢視」單**
（它的前提「都結案了」已不成立）——留著會佔住 PLANNER 的席位，
後面所有該 PLANNER 做的棒都派不出去。

### 4.9 收合提醒：閒置且沒有待派的工作，且不重複問

**兩道閘門**（2026-11-27 使用者裁決）：

| 閘門 | 條件 | 不滿足會怎樣 |
|---|---|---|
| **閒置** | session 手上沒有開著的單，**而且沒有任何待派給它的單** | 不收合——清掉對話＝把正要做的東西弄丟 |
| **不重複問** | 自上次收合之後，它**有交過件**（上下文又長了） | 不問——它沒累積任何對話，再問只是噪音 |

實測（修正前）：一個從沒交件的 session 被問了**五次**，
每次都回「Not enough messages to compact」。

**席位跑的是哪個 agent 由宿主說了算**——session 自報可能是錯的
（實測：宿主終端裡的 Claude Code 自報成 `opencode` → 引擎用錯的通道查紀錄 →
以為「沒收過」→ 每 30 分鐘重複問）。

### 4.10 巡檢：連續重派卻沒交件 → 直接說出怎麼修

引擎自己在每趟 tick 巡檢一次。有一類問題原本**看不出來**：

> 引擎一直派、一直逾時收掉重派，卻**一次都沒交件**。

實測（2026-11-27）：專案結案檢視被連續收掉重派 **18 次**，
每一輪正本只留一句「逾時重派」→ 人完全看不出來真正的原因是
**交件的 MCP 工具被 deny 規則擋掉**（角色拿到提示詞卻交不回去）。

所以巡檢會直接說出三件事：

| 說什麼 | 為什麼要說 |
|---|---|
| **該呼叫哪個 MCP 工具**（含簽名） | 只說「請交件」等於把診斷推回給人 |
| **task_id 是多少** | 角色才知道要回報哪一張單 |
| **去哪裡看 deny** | 專案層 `.claude/settings.local.json` 的 `permissions.deny`，與 `~/.claude/settings.json` 的 allow 清單（**deny 永遠蓋過 allow**） |

**判定基準**：自這張單**上一次真的交件**之後，被收掉重派 ≥ 3 次。
交過件就重新算——問題是「一直交不回去」，不是「歷史上曾經卡住」。

⚠️ 「交件」的憑據是 journal／submissions 的紀錄，
**不是** `project_reviews.review_count` 那種**派工時就會長**的計數欄位
（實測：`review_count=21` 代表「派了 21 輪」，不代表交件 21 次——
拿它當依據會整個誤判）。

### 4.11 喚醒與逾時收掉：兩個門檻，缺一不可

| 機制 | 門檻 | 做什麼 |
|---|---|---|
| **喚醒**（提示下一步） | 閒置 **30 分鐘** | 送一段提示詞：「現在輪到誰做、這張單、這一棒要交什麼」。**不帶 task_id**（帶了會被回執核對當成假回執）。 |
| **逾時收掉重派** | 閒置 **60 分鐘** | 引擎放棄那一棒 → 收掉、重新派一棒。 |

**兩個門檻必須有差距**（現在是 30 分鐘）：

- 它們**共用同一個計時基準**（正本的最後活動時間與宿主的最後活動時間取較晚者），
  而且 `tick()` 裡**喚醒排在收掉之前**。
- 門檻若一樣 → 兩件事在**同一分鐘**發生：引擎一邊喊「現在輪到你了」，
  一邊把那棒收掉重派 → 角色同時收到**催促＋全新派工**兩則訊息（更吵），
  而且「喚醒」的存在意義（在放棄之前先推一把）直接消失。

**閒置判定**看宿主側狀態（見 §6.5）：只有「回合已結束、什麼都沒在動」才算閒置；
**在等模型／在跑工具／剛被壓縮 → 不催不收**。查不到宿主紀錄 → 門檻加倍
（寧可晚點催，也不要誤殺）。

**重複催促**：同一棒最多喚醒 3 次，之後每次間隔 10 分鐘。

### 4.11b 全域喚醒：所有人都停擺時，把所有人叫回來

§4.11 的喚醒只作用在「**有一棒開著**」的 task 上。**如果沒有棒**，那個洞沒人看：
所有棒都交完了、單子卻卡在某個狀態（例如 `adjudicate` 等 owner 派工）→
沒有任何機制會動，整個系統靜靜停住（沒有錯誤訊息、沒有 journal）。

**全域喚醒補這個洞**：四條條件**全成立**才把 `/FBF_ENGINE_MCP` 送給**所有** session。

| 條件 | 判準 |
|---|---|
| **還沒結案** | 存在狀態不是 `closed` 的工單 |
| **沒有開著的棒** | 有棒 → 單棒喚醒機制更精準，由它負責（不插嘴、不重複打擾） |
| **所有席位都沒在動** | `busy`／等模型／跑工具／剛有動作 → 都算有在動；完全查不到活動基準 → 不猜、不喚醒；查不到（`unknown`）→ 門檻加倍 |
| **洗版防線** | 距上次 ≥ **30 分鐘**、總輪數 ≤ **3** 輪 |

送出去的**就是斜線指令本身**（不多一行說明 → 多一行就變成普通文字），
走**逐字輸入**，**不做回執核對**（斜線指令沒有交件回執 → 查不到就重送 → 洗版）。

**宿主沒有這個指令檔就不送**（送出去只是普通文字 → 那是噪音，不是喚醒）——
Claude Code 在 `~/.claude/commands/`、OpenCode 在 `~/.config/opencode/command/`。

輪數用完之後引擎**不再送**，而且寫 journal（`global_wake.exhausted`）
說明「全域喚醒已用完，等人檢查席位或模型端」——不得靜靜卡住。

### 4.11c 同一張單只能有一個人在做：跨棒歸屬 ＋「真的閒著嗎」

派工閘門有兩層，缺一不可（2026-12-16 live 實測後新增）：

**規則層——同一張單的「同一個角色」的下一棒，回到上一棒做的那個席位。**

| 情況 | 處置 |
|---|---|
| 主人還在、而且**忙** | **這張單等它**，不派給別人 |
| 主人**不在了**（終端關掉／席位被釋放） | 鎖失效 → 改派別人（不能卡死） |
| 不同角色（驗收 THINKER／施工 WORKER） | 各自有各自的主人，互不干涉 |

**為什麼**：換人重做＝整包重做（沒有前因後果）；
而且**原席位還在跑這張單的活時派給別人＝同一張單兩個人同時做**
（live 實測：W-039 的 `build` 在 W1 手上還在跑背景建置，`rework_build` 卻被派給 W2）。

**判準層——「回合結束」不等於「閒著」。**

| 訊號 | 說什麼 | 看得到背景工作嗎 |
|---|---|---|
| 宿主 agent 狀態（working／done／…） | **回合** | **看不到**（回合結束＝done，即使還在等背景工作） |
| 宿主 `terminal wait --for tui-idle` | **終端還有沒有活** | **看得到**（live 實測：W1 不 idle、P1／T1 idle） |

- 只對**宿主終端**問這題（OpenCode 的 session 沒有 terminal handle）。
- 結果**快取 60 秒**（每趟 tick 最多問一次每個終端）。
- **查不到 → 不猜**：不算閒著也不算忙著 → 照既有保守規則（寧可派，不要靜靜卡住）。

**同一套規則也套在辦公室網頁上**（畫面不能說謊）：

| 頁面 | 顯示什麼 |
|---|---|
| 名牌旁 | 忙碌**原因**：回合進行中／背景工作未完／兩者都有（回合結束但背景工作還在跑 → **不畫成待機**） |
| 原席位的名牌下方 | 「`W-039` 等你」（引擎在等原席位） |
| 狀態列 | 「等席位 1 項：W-039 等一個空閒的 WORKER（W1 在忙）」或「`W-039` 沒有可用席位」 |

### 4.12 專案代碼＝生命週期的錨點

**每一輪專案一個代碼**（2026-11-28 使用者裁決）：

| 動作 | 結果 |
|---|---|
| 走**專案建立流程** | 發第一個專案代碼 |
| **專案已結案** → **開新工單** | **視為新專案** → 發新的專案代碼 |
| `fbf.py project reopen` | 手動開新專案 → 發新的專案代碼 |

**代碼是生命週期的錨點**——不再是寫死的 `PRJ-001`：

| 掛在代碼上的 | 效果 |
|---|---|
| `project_reviews.id` | 每一輪有自己那一列的結案審 |
| `post_close_reviews.id` | 每一輪有自己那一列的結案後詢問 |
| `engine_improvements`／`skill_improvements`／`new_skill_requests` | **復盤產出分輪**——不會跨輪累積、同一件事記 N 次 |
| 復盤的**輸入**（退件紀錄） | **只看這一輪的退件**——PLANNER 不會再重講上一輪的故事 |
| `works.project_code` | 查得到「哪一輪開了哪些工單」（**舊的不清**） |

```bash
python fbf.py project codes --project <專案路徑>   # 這個專案開過幾輪
```

**舊正本**：升級前結案審固定是 `PRJ-001` → 那一列的**狀態會補登**到第一代
專案代碼上（不然會看起來「從來沒結案過」），**舊的那一列留著**當歷史。

### 4.13 契約先行（DUMMY）：相依工單可以並行

**硬依賴會把整條鏈排成單行道。** A→B→C 三張單，前置沒結案下游就不能開工 →
實測 9.6 小時裡只有一張單在進行，其餘全卡在 `depends_on`。

現在有兩種依賴語意：

| 語意 | 欄位 | 等的是什麼 | 前置沒結案能派工嗎 |
|---|---|---|---|
| **硬依賴** | `depends_on: ["W-001"]` | 前置**結案** | ❌ 不能 |
| **契約先行（DUMMY）** | `contract_on: {"W-001": "契約摘要"}` | 前置的**契約**（介面／資料格式／假產出） | ✅ 可以 |

用法：PLANNER 在 `contract_on` 寫下前置的契約摘要 → 下游照契約施工 → 前置還在做的時候下游就能開工。
最後**另外開一張一致性比對工單**（`depends_on` 列出全部相關工單）比對真實產出。

**安全網**：用了 `contract_on` 卻沒有任何工單把相關工單列進 `depends_on` →
健康巡檢報 `dummy_without_comparison`——因為下游可能整份做在錯誤的假設上，
而已結案流下去＝**靜靜壞掉**。

成本（明講）：DUMMY 可能猜錯（由比對單抓出，抓不到是引擎失職）；
PLANNER 要多做兩件事（寫契約摘要、記得開比對單）——引擎不替他決定，但漏了會被巡檢指出。

### 4.14 驗證邊界切三層：邏輯／鏈路／產出

「驗收 PASS 但上線即壞」最常見的原因：**用 mock 驗了鏈路**。
引擎把驗證邊界切成三層：

| 層 | 驗什麼 | 怎麼取證 |
|---|---|---|
| `logic`（邏輯） | 程式分支與防護行為正確 | mock 可驗 |
| `chain`（鏈路） | 上游真的收件、下游真的執行 | **必須真打** |
| `output`（產出） | 真產出的人眼可感知品質 | 真打＋人工看 |

**層級屬於需求，不屬於切單**——GRILL 訪談時問清楚，隨需求凍結
（`requirements.validation_layers`）。之後是**結構化欄位＋程式硬 gate**，不靠提示詞概率：

| # | 硬 gate | 擋什麼 |
|---|---|---|
| 1 | GRILL 交件必須宣告層級 | 鏈路字樣卻只宣告邏輯層 → `layer.conflict` |
| 2 | 建單必須宣告本單驗哪幾層 | 超出需求宣告的層 → `layer.not_declared` |
| 3 | 需求宣告但本單不驗的層必須指明歸屬 | 沒有歸屬＝責任真空 → `layer.ownership_missing` |
| 4 | 拆單完成時每一層都要有工單負責 | 沒人負責的層 → `layer.uncovered` |
| 5 | 每條 check 必須標 layer | 沒標 → `check.layer_missing`；不在本單宣告的層 → `check.layer_not_in_work` |
| 6 | **鏈路層不得用 mock 取證** | mock 取證 → `check.chain_mocked` |

### 4.14b 待人測（manual）：需要真實資源的驗收不進開發流程

有些驗收**需要真實資源**才能做——真實收信匣、SMTP 帳號密碼、第三方 API 金鑰。
這類條款寫成必驗 check，在開發過程中**根本跑不成** → verify 報錯 → 整條工作流被逼停下來。

**解法：第三種驗收種類 `manual`（待人測）。**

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

| 事 | 規則 | 為什麼 |
|---|---|---|
| 宣告要說清楚 | 缺 `manual_needs` → `check.manual_needs_missing` | 否則待人測清單只是「有一條沒測」，人不知道要備什麼 |
| 開發流程不判定 | 不要求交結果、不計入總判 | 跑不成的東西不該把流程卡死 |
| **不准假綠燈** | agent 交上來的 PASS 會被**忽略**並留下 journal | 人根本還沒測過，標 PASS 就是造假 |
| 一定要人測 | 條款留在**待人測清單**：`fbf.py manual list` | 不能因為「不判定」就消失 |
| 人測有回路 | `fbf.py manual resolve --work W-001 --check AC-02 --status passed\|failed` | `failed` → 總判 fail → 里程碑追溯攔下來 |
| 改寫要有痕跡 | 從必驗改成 manual 會寫 journal（`check.to_manual`） | 人要看得見誰改的、為什麼要人測 |

**待人測不等於放水**：它只是把「這條要人用真實資源測」從開發流程搬到人手上；
要判過還是要人判，而且人判不通過照樣擋住整條工作流。

### 4.15 門檻不得降低 → 唯一的出路是「人已核准的修訂」

驗收方式不得放寬（門檻不得降低、`required` 不得從 true 改成 false）——
這條規則是為了**防止角色自己把驗收標準放水**。

但有些門檻是**結構性不可達**的：實例是 macOS TCC 擋掉 launchd agent 讀 `~/Documents`，
「launchd 常駐」這條門檻在那台機器**永遠過不了**。規則沒有出路 → 角色不能改（規則擋）、
不改又過不了（門檻擋）→ 單子僵住。

**出路：人核准一次。**

```bash
python fbf.py threshold approve --work <工單> --check <check id> --reason "<為什麼不可達>"
```

四道邊界：核准**用掉就失效**（下一次再放寬還要再核准）、只影響**那張單的那幾條 check**、
必須有原因並寫進 journal（誰、何時、為什麼）、**只有人能走**（角色不能自己核准自己要的放寬）。
退件說明會附**可複製的放行命令**，不是只丟一個代碼。

### 4.16 引擎判死時要問人，不是靜靜停住

有一種故障最傷人：**角色交不了件，引擎把它判成「沒回應」，然後就沒有然後了**。
實測：WORKER 把 `payload` 序列化成字串送出（引擎回 `INPUT-INVALID`），
它誤判成「某些符號會壞掉」而反覆試探 5 次，燒掉退件上限，
最後整張單停擺，journal 裡**沒有任何一筆**——人停擺一個多小時才知道。

現在引擎改成：

- **判死當下就寫 journal**（`work.awaiting_human`／`issue.awaiting_human`），訊息裡附放行指令。
- **健康巡檢立刻報** `awaiting_decision`（不再要等超過 4 小時），`engine status` 直接看得到。
- **退件計數只算內容退件**，排除 `receipt.message_reused`（重放防護不算內容退件）；
  人裁決後計數**重置** → 「再給一次機會」真的有一次。
- **往已作廢的 task 交件**會直接說「這個 task 已作廢，請用最新派工提示詞的 task_id 與 message_id」。
- **`payload` 送成字串**：能解析成物件就照收，解析不了就回「你送的是字串（長度 N）、不是合法 JSON」。

### 4.17 「叫不醒」先找原因：診斷成因 → 記 journal → 回報原因＋下一步

喚醒次數用完後，引擎以前是**安靜跳過**——人只看到「又卡了」。
現在改成**先找叫不醒的原因**：

十種成因（`hostact.classify_wakeup_failure()`）：
`permission_blocked`／`input_not_turned`／`waiting_model`／`running_tool`／`compacting`／
`session_gone`／`terminal_stale`／`no_session`／`turn_started`／`unknown`
——每一種都附說明與下一步。

- 引擎從三種證據推成因（喚醒 outbox 的 stage／transcript 狀態／session 在不在），
  **成因變化才**寫 journal `wakeup.exhausted`。
- 健康巡檢新增 `unwakeable` 項目，訊息直接寫「**為什麼叫不醒**：……」＋下一步。

實測（2026-12-02）：W-013 的 outbox 顯示宿主只回 `input_accepted`、沒有 `turn_started`
→ 判成 `permission_blocked` → 說明「代理卡在權限提示上，等人按鍵才會繼續」
——與人工送 `/FBF_ENGINE_MCP` 的實際情況一致。

### 4.18 派工送達要收斂：記下 durable receipt，用它冪等重播

派工送出去之後，宿主可能回「已收件」，也可能什麼都不回。
以前引擎只認「已送達／不知道」兩種 → 一個死掉的 handle 會**累積幾十筆重查、永不收斂**，
而且**沒有錯誤訊息**。現在：

- outbox 記下宿主給的 **durable receipt**（`request_id`／`delivery_stages`／`payload_sha256`…）。
- 重送前先**觀察**：觀察到回合＝送達；行程被換掉＝**確定沒送達**（可重送）；仍不確定＝再等一輪。
- 同一個 request id 重播是**冪等**的 → 不會把同一棒重複送出。
- 查詢有上限（`max_deferrals`，預設 240 次 ≈ 2 小時）→ 超過標待人處理。
- 宿主回錯與「查不到」分開判：**終端已失效**（`terminal_handle_stale`）＝確定沒送達，可重送。

另外修掉兩個會讓活派工卡住的洞：

- **派工佇列餓死**：以前終態死列（不再重試的）也會被每輪 tick 撿起，占滿 `LIMIT 50` 個名額
  → id 較大的活派工**躺了 13 分鐘**、角色完全收不到、**而且沒有任何錯誤訊息**。
  現在終態列不再被撿。
- **退件重派不遺失資訊**：席位正忙而延後派工時，退件理由會**存進正本**，補派那一棒帶著走。

### 4.19 需求草稿、拆單與結案摘要

PLANNER 透過 `fbflow_requirement_draft` 儲存草稿（帶版本號、宣告驗證層級、**事前驗尸**）。
人可用 `fbf.py requirement confirm --id R-001 --version 1` 確認審閱過的版本——
**對不上版本就拒絕**，不讓人確認到舊版內容。

**事前驗尸（Pre-mortem）**：GRILL 訪談時 PLANNER 先假設需求六個月後徹底失敗，
倒推**最致命的 3 個死因**，再跟人討論出對策。死因與對策存進需求的 `premortem` 欄位，
**數量固定 3、每筆都要有死因與對策**；沒倒推過 → 草稿存不進去、確認也擋下來
（`requirement.premortem_missing`）。人自己用 CLI 建立並確認需求時，要帶三筆：
`--premortem "死因=對策" ×3`。

拆單完成後，PLANNER 透過 `fbflow_decompose_complete` 交件，由引擎核對需求覆蓋；
**漏了哪條需求就拒絕並說明缺哪條**，不會看到有工單就當拆完。

THINKER 的設計案需要 `fastest`（最快達到驗收）和 `best`（限制內整體最佳）各一案
——漏標或兩案同標 → `solution.priority_invalid`。

專案檢視結案後，以 `fbf.py review summary` 查看摘要，可加 `--feedback` 每輪補一次
（補完鎖住，之後仍可讀全部歷史）。

---

## 5. 防止工作流漂移的機制

漂移＝工作不再照契約走。FBF ENGINE 用**五層**機制把它拉回來。

### 5.1 第一層：狀態機契約

- **十個狀態**＋**合法轉移表**：引擎只認表上的轉移；非法轉移直接拒（`WORK-REJECTED`）。
- **每個狀態指定角色**：該做的角色以外的 session 呼叫會被 `ROLE-DENIED` 擋。
- **每個狀態指定必交欄位**：缺一個就退件，不會「先收下再說」。
- **同一份定義兩處用**：`workflow.stage_contract` 同時供守衛檢查與提示詞渲染——
  **不可能「提示詞說要交 A、守衛卻要求 B」**。

### 5.2 第二層：守衛與缺口代碼（197 個）

每個硬拒絕都回傳**穩定缺口代碼 ＋ 缺哪個欄位 ＋ 可行下一步**——
只丟代碼，角色看不懂就改不對。代碼集中在 `fbf_engine/workflow.py` 的 `GAP_HINTS`，
**提示詞與守衛共用同一份來源**。分類如下：

| 類別 | 缺口代碼 | 擋什麼 |
|---|---|---|
| **訪談（GRILL ME）** | `grill.interview_missing`、`grill.shape_invalid`、`grill.no_questions`、`grill.question_unanswered`、`grill.cover_unknown`、`grill.open_questions`、`grill.assumptions_unresolved`、`grill.target_not_covered` | **需求沒有訪談紀錄就不能被確認**；訪談紀錄形狀不對／一題都沒有／答案空白／`covers` 指向不存在的需求。**但「還有未決項」「還有使用者沒講過的假設」「這一棒沒涵蓋被問的那條需求」→ 引擎不擋**：訪談結束由 PLANNER 判斷，引擎只**留痕**（人在確認前會看到）。**引擎管下限，模型管上限** |
| **需求與解法** | `requirement.unconfirmed`、`requirement.unknown`、`solutions.count`、`solution.field_missing`、`solution.too_similar`、`solution.priority_invalid`、`solution.not_concrete`、`design_note.missing`、`selection.missing`、`selection.unknown_solution` | 沒人確認就開工；只交一個案子；兩案其實同一案；**兩案沒分 fastest／best**；**解法寫不出任何具體東西（檔案／端點／欄位／可跑指令）**；選了不存在的案 |
| **驗收設計與驗證層級** | `checks.missing`、`check.field_missing`、`check.duplicate_id`、`check.requirement_unknown`、`check.requirement_mismatch`、`check.threshold_lowered`、`check.required_downgraded`、`check.layer_missing`、`check.layer_not_in_work`、`check.chain_mocked`、`check.result_deleted`、`check.manual_needs_missing`、`check.needs_user_with_test`、`check.needs_user_undeclared`、`acceptance.not_designed`、`layer.missing`、`layer.invalid`、`layer.conflict`、`layer.not_declared`、`layer.ownership_missing`、`layer.uncovered` | 驗收題目不完整／指向沒確認的需求／**偷偷放寬門檻**／把必檢降級／**鏈路層用 mock 取證**／**層級沒宣告或沒歸屬（責任真空）**／**待人測條款沒說明要備什麼真實資源**／**需要真實資源的條款卻宣告成可自動跑**／**check 欄位形狀不對（`check.field_missing`：退件會指名是哪一條 check 的哪一欄）** |
| **交件內容與證據** | `outputs.missing`、`output.expected_path_missing`、`evidence.missing`、`evidence.hash_mismatch`、`cases_ran.zero`、`result.missing`、`result.status_invalid`、`result.evidence_missing`、`selfcheck.missing`、`done.missing`、`unfinished.invalid`、`handoff.missing` | 沒交產物／產物對不上／**宣稱驗過但一件案例都沒跑**／缺自檢／缺已完成事項／缺交接檔 |
| **驗收誠信與總判** | `verify.self_conflict`、`verdict.pass`、`verdict.fail`、`verdict.partial` | **驗自己在本工單做的施工**；你說 close 但**程式算出的總判**不是 pass |
| **結案與重工** | `action.invalid`、`action.missing`、`rework_type.invalid`、`rework_plan.missing`、`rework.limit_reached`、`revision.limit_reached`、`review.diagnosis_invalid`、`review.remedy_invalid`、`review.required`、`review.revise_not_allowed` | 動作不合法；**無限重工**；用無限修訂拖時間；診斷與處置不匹配 |
| **回執** | `receipt.unverified`、`receipt.message_reused`、`receipt.message_id_missing`、`receipt.query_failed`、`receipt.message_fallback` | 回執查不到；**同一個回執被兩次提交共用**；沒帶 message id；平台暫時查不到（**不用改交件，等下一輪**） |
| **流程一致性與上限** | `work.superseded`、`apply.rejected`、`issue.field_missing`、`issue.return_limit` | 已被取代的工單還在交件；套用被拒；ISSUE 連續未結案 |
| **承重事實與證明等級**（12-31） | `work.load_bearing_fact_missing`、`work.proof_level_low`、`work.proof_evidence_missing`、`work.proof_level_invalid` | 高風險工單結案時說不出「哪個事實撐著它」；用一、二級證明蒙混結案；填了不存在的等級（**五級只能人標**） |
| **規則與強制機制**（12-31） | `rule.second_occurrence_no_upgrade`、`rule.enforcement_missing`、`rule.ratchet_baseline_missing`、`rule.ratchet_baseline_raise`、`rule.waiver_no_expiry`、`rule.waiver_no_approver`、`rule.retire_reason_missing`、`rule.retire_no_approver` | 同一型錯誤第二次出現還是不升級成永久規則；升級了但查不到強制機制；棘輪只准降不准升；豁免沒到期日／沒批准人；退場沒理由／沒批准人 |
| **形式驗證**（12-31） | `verification.ref_missing`、`verification.scope_exceeded`、`verification.property_weakened`、`verification.can_fail_missing`、`verification.stale_cited` | 引用不存在的驗證檢查；驗證範圍超出；性質被改弱；沒有「能失敗示範」；引用的檢查已過期（改了程式碼就要重驗） |
| **只追加決策紀錄**（12-31） | `log.evidence_unresolvable`、`log.supersede_unknown`、`log.reconciliation_incomplete`、`log.review_missing` | 證據指標解不開（只能用 `commit:`／`file:路徑:行號`／`artifact:路徑`）；要取代的列不存在／跨輪／是起始列；結案對帳不齊；沒有跨模型審查列或最新一列不是通過 |
| **靜態檢查**（12-31） | `lint.result_missing`、`lint.violations_remain`、`lint.result_mismatch`、`lint.waiver_no_reason` | 施工交件沒報靜態檢查結果；報了但違規不為零；驗收重跑跟宣稱的不一致；豁免註解沒附理由 |
| **工單原地改與取消**（12-31） | `work.update_not_backlog`、`work.update_field_forbidden`、`work.update_reason_missing`、`work.cancel_reason_missing`、`work.contract_dependent_unacked` | 要改的工單已經派出去或已有交件；改了不該改的欄位；沒寫理由；取消沒寫理由；取代時沒承認契約依賴 |
| **錯誤示例清除**（12-31） | `work.kind_invalid`、`cleanup.missing`、`cleanup.search_terms_missing`、`cleanup.judgment_incomplete`、`cleanup.count_mismatch`、`cleanup.keep_reason_missing`、`cleanup.rule_missing`、`cleanup.residual_remains`、`cleanup.pattern_unaccounted` | 工單種類填了非法值；修錯誤的單結案前沒交清除紀錄；沒給搜尋字串；逐處判定筆數對不上；清除數加保留數對不上；保留沒寫理由；先刪後立規則（順序反了）；殘留不為零；同型寫法沒清乾淨 |
| **訪談題目與詞彙**（12-31） | `grill.block_unknown`、`grill.block_cycle`、`grill.recommendation_missing`、`grill.fact_without_source`、`grill.experiment_asked_human`、`glossary.definition_conflict` | 題目前置指向不存在的題／互相擋成環；決策題沒建議答案；事實題沒查證來源；實驗題拿去問人；詞彙已有別的定義（整場退回） |
| **決策紀錄與手工準備票**（12-31／5.1a） | `decision.alternatives_missing`、`decision.cost_missing`、`decision.reason_missing`、`ticket.research_without_grilling`、`ticket.human_evidence_missing`、`ticket.answer_missing`、`ticket.already_closed`、`ticket.already_claimed`、`ticket.one_per_dispatch`、`ticket.input_path_invalid`、`check.input_ticket_missing` | 決策紀錄缺替代方案／改主意的成本／理由；查資料票沒被訪談票擋著；要人參與的票解決時沒附人的證據；解決時沒記事實；票已是終態／被別人領走／前置未解；一棒一票；投放路徑不合法；`needs_user` 非空卻沒掛手工準備票 |
| **假資料宣告**（5.2a／5.2b） | `check.fixture_undeclared`、`check.fixture_source_missing`、`check.chain_fixture_forbidden`、`check.fixture_boundary_undeclared` | 邏輯層／產出層的自動測試沒宣告 `fixture_kind`；`sample` 沒附樣本來源；鏈路層不准填 `fixture_kind`（不得用假資料降級）；`synthetic` 沒寫明涵蓋哪些邊界案例 |
| **探路地圖**（12-31） | `map.chart_resolves_ticket`、`map.no_fog`、`map.block_unknown`、`map.block_cycle`、`map.fog_too_sharp`、`map.fog_unaccounted` | 畫地圖棒不准解決票；沒有迷霧就不要建地圖；票前置指向不存在的暫時編號／擋成環；迷霧寫得太鋒利（其實是要人拍板的問題）；三個清單沒涵蓋全部迷霧項 |
| **競賽式選型**（10.7） | `arena.trigger_not_met`、`arena.criteria_invalid`、`arena.model_unconfigured`、`arena.judge_same_model`、`arena.score_invalid`、`arena.graft_missing`、`arena.already_judged`、`dispatch.return_incomplete` | 這場選型不值得開競賽；評分標準形狀不合格；模型沒設定（要人填設定表）；評判模型跟候選同型；分數形狀不合格；嫁接項不合格；這條需求已有結論；競賽回傳缺版本或方法（整份丟棄） |
| **功能地圖維護**（10.4） | `feature_map.proof_incomplete`、`feature_map.unreachable_no_reason`、`feature_map.status_invalid`、`feature_map.maintenance_edits_product`、`feature_map.stale`、`feature_map.rejected`、`feature_map.scan_shape` | 標 `verified` 但證明五件不齊；標 `unreachable`／`blocked` 沒說清楚為什麼；欄位不合法；維護棒改到地圖範圍外的產品程式；太久沒實走驗證；退件滿 3 次已停派等裁決；掃描交件形狀錯 |
| **量測誠信**（9.4） | `measurement.verdict_invalid`、`measurement.workload_invalid`、`measurement.runs_too_few`、`measurement.verdict_overclaimed`、`measurement.bottleneck_missing`、`measurement.untuned_comparison`、`measurement.errors_unchecked`、`measurement.workload_too_small`、`measurement.within_noise`、`measurement.spread_missing`、`measurement.over_physical_limit` | 量測結論或數值不合法；工作量必填且 >0；次數不足 5 或沒交替跑；宣稱被引擎降級；沒量到瓶頸；基準與候選沒都調校過；錯誤數沒查；工作量太小；差距沒有大過波動；沒算波動也沒給噪聲底線；候選值超過物理上限 |
| **規則審查與規則生長**（8.2a／8.5a／10.9.11） | `rule.unjudged`、`rule.weaker_reason_missing`、`rule.error_message_no_fix`、`rule.strength_mismatch`、`rule.threshold_not_met`、`rule.doc_failed_twice`、`rule.counterexample_missing`、`rule.safety_needs_human` | 還有候選沒判（漏一筆就退件）；選了較弱級別沒逐級寫理由；錯誤訊息沒寫修法；強度級別不合法；沒達升級門檻（≥3 次且跨 ≥2 單）；文件級已失效兩次；**判升級缺反例或缺信心**（不知道會誤擋什麼）；**安全類候選沒人裁示就判升級**（信心再高也不豁免） |
| **給人看的決策文件**（10.9.12） | `human_doc.missing`、`human_doc.over_budget` | 要人拍板的條款（`needs_user` 非空或待人測）缺決策文件——模板缺哪個鍵會指名；決策文件超出字數預算（預算＝決策 × 300 ＋ 風險 × 100，總上限 2000 字；圖表至多 2 個；自由文字也計字數） |
| **舊路徑與刪文件**（10.9.3／10.9.10） | `work.legacy_remains`、`work.bracket_expired`、`cleanup.doc_delete_no_enforcement` | 宣告要清的舊路徑還沒清乾淨；括號期限（24 小時）逾時且不准自延；**刪文件卻沒附查得到的強制機制編號**（約定沒變成守衛／規則／測試前不准刪） |
| **工具登記與復用**（8.8／8.8a） | `tool.unverified_claim`、`tool.field_missing`、`tool.interface_too_long`、`tool.duplicate_name`、`tool.proof_missing` | 來源工單還沒驗收全過就標已驗證；三個必填欄位缺一；介面超過 200 字；工具名重複；標已驗證卻沒有手工做完的第一個實例 |
| **副作用、派工與驗收誠信**（10.8／10.9.1–10.9.7） | `work.stuck_no_side_effect`、`work.premise_unchecked`、`work.layer_owner_missing`、`replan.no_reason`、`dispatch.shared_file_multi_writer`、`verify.patch_changed`、`verify.same_actor`、`check.executor_added`、`design_note.criteria_missing`、`evidence.stale`、`post_close.evidence_ref_missing`、`post_close.declined_undeclared` | 太久沒有副作用（只看副作用、不看自報進度）；同一道閘門失敗兩次要先檢驗前提；層歸屬沒人負責；交空動作陣列沒附理由；同一檔案有另一張單在寫；驗收後產出被改過；施工者與驗收者是同一人；驗收條款不准自己加；設計決策缺三判準；結案證據太舊（超過 7 天）；建議沒引用證據編號；某一類建議沒交也沒宣告使用者不要 |

**退件分三類（2026-12-26 DEC-060）**——因為「表格填錯」不該讓整條工作流停下來等人：

| 類別 | 什麼算在內 | 怎麼處理 |
|---|---|---|
| **格式類** | 表格／欄位／形狀沒填對（`check.field_missing`、`result.evidence_missing`、`handoff.missing`、`cases_ran.zero`、**`grill.shape_invalid`／`grill.no_questions`／`grill.question_unanswered`**…） | **不計入**「停等人」的預算 → 照樣重派；另有 `MAX_STAGE_FORMAT_ROUNDS = 6` 的防呆上限，到上限才停，且**附上「錯在哪一欄、照什麼改」** |
| **內容類** | 工作本身有問題（門檻被放寬、`required` 被降級、鏈路層用 mock、層級不歸屬、**`grill.cover_unknown`**…） | 照舊計入 `MAX_STAGE_REJECTIONS = 3` → 超過就標待人裁決 |
| **傳輸層** | 重放防護、角色不符（`receipt.message_reused`、`role.denied`） | 兩個預算都不算 |

**訪談的三條「判斷型」缺口不退件**（`grill.open_questions`、`grill.assumptions_unresolved`、
`grill.target_not_covered`）：**訪談結束由 PLANNER 判斷**，引擎不准用「還有未決項」去替它判斷
「夠不夠」→ 這些只**留痕**（journal ＋ 人在確認前看得到的摘要）。

**訪談的重派上限**：同一條需求被派訪談棒 **3 次**（`GRILL_MAX_DISPATCHES`）仍未被涵蓋
→ 不再派它，記 `grill.interview_stalled` → 人在 `fbflow_status` 看得到，
人的出口是 `fbf.py requirement confirm --interview-file <檔>` 手動補上訪談紀錄。

live 實例：NEXTFLOW-MVP 的 **W-014**（2026-12-25 19:43 → 2026-12-26 07:48）——
verify 交件的 `evidence` 交成**物件清單** → 被判 `result.evidence_missing` → 連退 4 次 →
退件上限 → 標待人裁決 → **卡了 12 小時**才有人發現。

### 5.3 第三層：證據鏈

- **產物指紋**：引擎**自己重算**大小與 SHA-256，不採信模型填的數字。
- **回執核對**：提交必須在宿主平台上查得到（`task_id` 是關聯鍵——
  agent 看不到平台訊息 id，自報的必然是編的）。**查不到 ≠ 完成**。
- **樂觀鎖**：`expected_version` 不符就是退件——兩個 session 不能同時改一張單。
- **租約**：同一時間只有一個協調器行程寫正本；舊版引擎會被強制接手。
- **journal**：每一次狀態推進、每一次退件、每一次派工都留紀錄，可完整回放。

### 5.4 第四層：節奏控制

| 機制 | 行為 |
|---|---|
| **喚醒** | 派了沒人回 → 引擎送一段提示詞叫它回來（不帶 task_id，避免假回執）。**閒置滿 30 分鐘才第一次提示下一步**（2026-11-28 使用者裁決）；同一棒最多喚醒 3 次，之後每次間隔 10 分鐘。 |
| **逾時分型** | 只有「回合已結束、什麼都沒在動」才收掉重派；**在等模型／在跑工具／剛被壓縮 → 不催不收**（見 §6.5）。閒置滿 **60 分鐘**才收掉那一棒。 |
| **模型端停滯** | 模型端卡超過 3 小時 → 記健康事件，**但不收掉 task**（不是 agent 的錯）。 |
| **退件上限** | 重工次數／修訂次數到上限 → 標待人處理，不准無限循環。 |
| **ISSUE 上限** | 同一個問題撞三次 → 發 ISSUE；ISSUE 連續兩輪未結案 → 停下來等人。 |
| **里程碑** | 長流程分段，每段對照 `outcome` 決定要不要繼續。 |
| **雙向追溯** | 結案前引擎自己跑追溯：需求→工單→驗收→產物→需求，**不通過就不准結案**。 |
| **量測：產能白放** | 有席位閒著、但所有待做的單都卡在前置依賴 → 報 `seat_blocked_by_dependencies`，並給兩條路：①再開一張不依賴前置的單讓它們並行（`contract_on`，見 §4.13）②裁決放寬 `depends_on`。 |
| **量測：工單太大** | 量實際施工時間（建 task → 交件完成），超過 30 分鐘原則 → 報 `work_too_big`：這張單太大，拆小一點，後面的單才不用排隊等它。 |
| **叫不醒先找原因** | 喚醒用完不再安靜跳過 → 診斷成因（十種）→ 寫 journal `wakeup.exhausted`、health 報 `unwakeable` ＋原因＋下一步（§4.17）。 |
| **引擎判死要問人** | 單子停擺當下就寫 journal，health 立刻報 `awaiting_decision` ＋放行指令（§4.16）。 |
| **DUMMY 安全網** | 用了 `contract_on` 卻沒有一致性比對工單 → 報 `dummy_without_comparison`（§4.13）。 |

### 5.5 第五層：一次性語意

有些東西**只能發生一次**，一旦允許重來，流程就會失真：

- **已確認的需求不可修改**——需求變了要**新增**一條需求（由人確認）。
- **已發出的工單不可修改**——內容、狀態、版本號都不動；要改就開新單 + 標取代（見 §7）。
- **回執不得被兩次提交共用**——同一個 `message_id` 用在別的提交上 → 永久性退件。
- **取代鏈只留一層**——被取代的單不能再被取代（避免幽靈鏈）。

---

## 6. 自動 COMPACT 機制

閒置的 session 對話會一直脹，等真的接上新工作時上下文已經塞滿。
引擎會**主動叫它收合**。

### 6.1 什麼叫「沒有工作可以做」

**看單據狀態**，不是看任務數：

1. 這個 session 有開著的 task → 有工作。
2. 有單據正處於「等這個角色做」、而且**還沒有人做** → 它等一下就有事做。
3. 都沒有 → 它現在真的沒事做。

**但「接不到的單」不算忙**（2026-12-01 修正）：
前置工單還沒結案的單，誰都接不到 → 那不是「等一下就有事做」，
而是**接不到**。以前引擎把這種單也算進「有活要幹」→
席位既不派工、也不收合，狀態矛盾（實測：THINKER 因此從未被收合過，
上下文一路長到宿主門檻、靠宿主自己 auto-compact 救，引擎全程不知情）。


### 6.2 四道條件（缺一不可）

1. **沒有工作可以做**（見上）。
2. **閒置落定期 10 分鐘**——剛交完件、剛被派過單的 session 不算閒。
   （否則會出現「MCP 一派單，session 就去 compact」這種壞事。）
3. **距上一次 compact 超過 30 分鐘**——以**宿主紀錄**為準：
   Claude Code 的 transcript（`isCompactSummary`）、OpenCode 的訊息（`type=compaction`）；
   偵測不到就用引擎自己記的「上次要求」時間當保守值。**偵測不到就回 `None`，不猜**。
4. **有對話紀錄**——剛開的空 session 沒有東西可收合。

### 6.3 收合方式：只有 `/compact`（`/clear` 已廢除）

引擎在**宿主終端**那一路送的是**斜線指令本體**（`/compact`），而且走**逐字輸入**——
只有這樣，宿主才會真的執行它。

| 模式 | 送出去的東西 | 效果 |
|---|---|---|
| `compact`（唯一模式） | `/compact` | 壓縮成摘要，**保留脈絡**，session 本身不變 |

**為什麼拿掉 `/clear`（2026-12-01 使用者裁決）**：
`/clear` 會**清空整段對話** → session 註冊時拿到的**專屬 UUID 一起消失**
（那組 UUID **只存在於對話裡**，正本只存雜湊、明文不落地 → **引擎也給不回來**）
→ 這個 session 之後每次寫入都被 `G-SESSION-UNVERIFIED` 擋掉
→ **它手上的單永遠交不出去**。

實測（某產品搜尋專案）：引擎一天送了 **9 次** `/clear`
（09:05、10:51、11:04、11:25、11:39、12:39、12:53…），PLANNER 在 12:39 被清空，
13:02 拿到 `T-000103` 就卡住——兩次 `fbflow_report_work` 都被退回，它**重建不出 UUID**。
現在的解脫路徑是引擎給的：被 `G-SESSION-UNVERIFIED` 擋時，訊息會直接寫出
**重新認領 → 拿新 UUID → 立刻重交**（見 §3.1）。

**收合與席位**：

- **收合不會讓引擎認得的 session id 變**：席位綁在**宿主終端 handle** →
  席位不會變孤兒；**模型、權限、工具設定都留著**。
- **但 UUID 只在對話裡**。引擎自己發起的收合會一併清掉該 session 的 UUID 登記
  → 之後寫入靠 host 綁定放行，不會被擋；真的要帶 UUID 寫入時，
  呼叫 `fbflow_register` 重新認領即可拿到新的（見 §3.1）。

**為什麼是逐字輸入**（2026-11-26 實機查證）：

- 宿主 CLI 的 `terminal send` **帶 `--enter`** → 對認得的 agent 走
  **bracketed paste** → `/compact` **不會被當指令執行**，
  只是訊息的第一行；agent 也會回「`/compact` 是 CLI 內建指令，我無法代為執行」。
- **不帶 `--enter`** → 文字**逐字寫進 PTY**（等於人在打字）→ 補一個 Enter
  → **宿主真的執行那條指令**。
- 官方文件也寫明：命令**只在訊息開頭被識別** → payload 必須是
  **單獨一行、只有指令**，不能帶說明文字。

**因此**：

- 收合 payload **只有指令本身**，不加收尾規則、不帶錨點 → **沒有 agent 回覆**
  → 收合類 outbox **不做回執核對、也不會被重送**（否則每 30 秒重壓一次）。
- 「收合有沒有真的發生」以**宿主紀錄**為準（Claude Code 的 `isCompactSummary`）；
  偵測不到就用引擎自己記的「上次要求」時間當保守值（30 分鐘內不再叫）。
- 官方文件另說：agent 回應中送指令會**排隊**，等回合結束才執行。
- **沒有「開新 session（`/new`）」這個選項**：開新 session 會用預設值重新開始——
  那個 session 專屬的**模型、權限、工具設定全部不見**。
  收合上下文但**保留 session 本身**，設定不會掉。

**OpenCode 原生通道沒有逐字輸入**（送的是訊息）→ 那條路改用提示詞
（第一行寫「觸發 auto compact 自動壓縮上下文」，請 agent 自己觸發）。

```bash
python fbf.py compact mode --mode compact --project <專案路徑>   # 設定收合方式（目前只有 compact）
python fbf.py compact status --project <專案路徑>                 # 方式、觸發句、指令對照、收合紀錄
```


### 6.4 送達與節流

提醒走既有的 outbox 通道，用**獨立錨點**（`CP…`）——
**不帶真 task_id**（帶了會被回執核對當成「這一棒已交件」→ 假回執）。
宿主終端那一路的 payload 是**斜線指令本體**（`/compact`），
走**逐字輸入**（理由見 6.3）；沒有逐字輸入能力的通道改送
→「觸發 auto compact 自動壓縮上下文」的提示詞。
收合紀錄在 `fbflow_status` 與 `fbf.py engine status` 都看得到
（`detected`＝宿主紀錄、`requested`＝引擎要求過）。

送達狀態的收斂規則（冪等重播、查詢上限）與派工共用同一套機制，見 §4.18。


### 6.5 逾時分型（同一個道理）

「逾時」≠「失聯」。引擎先看**宿主側狀態**（讀 transcript 尾端）：

| 狀態 | 意義 | 引擎怎麼做 |
|---|---|---|
| `waiting_model` | 請求已送出，模型還沒回 | **不催、不收** |
| `running_tool` | 工具執行中／等工具回來 | **不催、不收** |
| `compacting` | context 被壓縮，正在重建 | **不催、不收** |
| `idle` | 回合已結束，什麼都沒在動 | **這才催**；逾時才收掉重派 |
| `unknown` | 查不到宿主紀錄 | 門檻加倍（保守） |

計時基準取「正本交件時間」與「宿主最後活動時間」的**較晚者**。
（實測：曾有 session 在跑 長時間批次工作時被誤判逾時 15 次——
它每一分鐘都還在跑，最後一筆全是模型請求，其中幾次是模型端直接回錯。）

---

## 7. 需求變了怎麼辦

需求在工單發出之後又變了，**不要改那張工單**（版本、退件、重工、交接都要重來）。
正確做法：

```bash
# 1) 需求本身變了 → 由人新增一條需求（已確認的需求不可修改）
python fbf.py requirement confirm --project <專案路徑> \
    --text "<新需求>" --criterion "<新判準>" --supersedes R-001 \
    --premortem "<死因1>=<對策1>" --premortem "<死因2>=<對策2>" --premortem "<死因3>=<對策3>"

# 2) PLANNER 照新需求開新工單（fbflow_work_create），新工單掛新需求
# 3) PLANNER 把舊工單標成已取代（fbflow_work_supersede）
```

`fbflow_work_supersede` **不改舊工單的內容、狀態與版本號**，只做三件事：
標記（被哪些新單取代、為什麼）、停工（取消開著的 task）、退場（不再派工、交件被擋）。

被取代的工單不再出現在 `fbflow_status` 的 `open_works`，
但看得到（在 `superseded_works` 裡，附被誰取代與原因）——
**看得到，才不會以為它還在跑**。

---

## 8. 宿主支援矩陣

引擎只認**兩個 agent CLI**：**Claude Code**（走宿主終端通道）與 **OpenCode**（原生通道）。

兩個 CLI 都坐在**宿主提供的終端**裡——宿主就是 **ORCA**：它提供終端 handle（`term_…`）、
`ORCA_TERMINAL_HANDLE` 身分、`terminal send/read/list` 與 `agent read/list` 子命令、
斜線指令檔與全域喚醒。引擎是 ORCA 這層之上的協調器。
其他 CLI 就算能把 MCP 跑起來也沒有送達通道：引擎照樣推進狀態，但派不出去。

| 能力 | **Claude Code** | OpenCode | 其他 CLI |
|---|---|---|---|
| 派工送達 | ✅ 宿主終端通道（`orca terminal send`） | ✅ 原生訊息 | ⚠️ 未實測 |
| 回執核對 | ✅ transcript 讀取（`orca terminal read`／`orca agent read`） | ✅ API | ⚠️ 未實測 |
| 送達狀態 | ✅ durable receipt＋冪等重播 | ⚠️ 未實測 | ⚠️ 未實測 |
| compact 偵測 | ✅ `isCompactSummary`（Claude Code transcript） | ✅ `type=compaction` | ❌ 格式未支援（→ 保守加倍門檻） |
| 收合觸發 | ✅ 逐字送 `/compact` | ⚠️ 提示詞請 agent 自己觸發 | ✅ 同左 |
| 斜線指令（人打） | `/compact`；`/FBF_ENGINE_MCP`（全域喚醒靠它） | `/compact` | — |
| 逾時判型 | ✅ transcript 尾端 | ✅ 訊息時間 | ⚠️ 回 unknown |
| 喚醒失敗判型 | ✅ 十種成因 | ⚠️ 未實測 | ⚠️ 回 unknown |
| 席位綁定 | ✅ 終端 handle（`ORCA_TERMINAL_HANDLE`） | ✅ session id（`_meta` 的 `ai.opencode/sessionID`） | ✅ 通用（`FBF_SESSION_TOKEN` 備援） |


Claude Code 那一路的派工需要 ORCA 提供 `terminal` 子命令；可用 `FBF_HOST_CLI` 指定另一個相容的宿主 CLI。
引擎的尋找順序是 `FBF_HOST_CLI` → `PATH` → macOS 應用程式內附的 CLI
（`/Applications/Orca.app/Contents/Resources/bin/orca`，使用者沒把它加進 PATH 也找得到，不必手動 export）。
OpenCode 的核心流程（派工、交件、回執、compact）可用。
只有 `claude` 這類 agent 會以終端 handle 認身分（`platform.HANDLE_IDENTITY_AGENTS`）——
把席位綁成 `term_…` 給 OpenCode，等於給了一個它永遠用不了的席位。
宿主終端那一路逐字送斜線指令（見 6.3）；OpenCode 通道送提示詞請 agent 自己觸發；
其他宿主的收合偵測與逾時判型會回 `unknown`，
引擎採**保守策略**（門檻加倍，寧可晚點催也不誤殺）。

---

## 9. 檔案地圖

```
fbf.py                      人類控制面 CLI
fbf_engine/
  mcp_server.py             MCP 介面層（26 個工具）
  compact.py                上下文收合：偵測「上一次 compact」＋提醒提示詞＋收合方式（只有 compact）
  hostact.py                宿主活動判型：在等模型／在跑工具／剛壓縮／真的沒動靜＋喚醒失敗十種成因
  project.py                專案加入：建正本／席位／設定檔 ＋ session→專案綁定
  coordinator.py            常駐協調器（timer ＋ 租約）
  engine.py                 協調器：tick、套用提交、派工、計數、租約、里程碑、ISSUE、結案檢視
  workflow.py               規則正本：十狀態契約、交件契約、守衛、197 個缺口代碼與說明
  store.py                  SQLite schema、交易、租約、資料存取、WI／結案後詢問的表
  platform.py               派工（host CLI / OpenCode）與 presence、派工提示詞、message_id nonce
  hostterm.py               宿主終端層（host CLI terminal send、transcript 定位）
  ocserver.py               既有 OpenCode server 的唯讀探索
  receipts.py               平台回執核對（唯讀）
  prompts.py                逐 session 渲染的提示詞＋每一棒的方法精神
  dashboard.py              後台網頁（唯讀儀表板）：誰在寫、欄位改成什麼
  office.py                 FBF 辦公室（點陣小人 × live 工作流狀態，唯讀）
  office_page.html          辦公室頁面本身（像素動畫＋待裁決一級清單）
  claude_command.py         Claude Code 的 /FBF_ENGINE_MCP 斜線指令與 skill 註冊（含備份）
  paths.py                  跨主機路徑／Python 命令解析
  opencode_command.py       OpenCode 斜線指令（`/FBF_ENGINE_MCP`）與 skill 註冊（含備份）
spec/                       規格正本（工作流＋工單／ISSUE 模板）
doc/                        舊工程參考稿（已降級）
docs/decisions.md           決策紀錄（附則：每個裁決的理由與替代方案）
DEVIATIONS.md               偏離規格的地方與為什麼（含實測證據）
HANDOFF.md                  本機交接紀錄，由 Git 排除
research/                   實測證據與觀察
tests/                      自動化測試
```

> `.codegraph/` 是本機程式索引（每台機器各建各的），**不隨包散布**。
> 開發時如需程式索引，可安裝 CodeGraph 後執行 `codegraph init`。

---

## 10. 測試

```bash
# 全部測試（1127 項，62 個檔）
python -m unittest discover -s tests

# Hygiene 守門（禁寫宿主名稱、絕對路徑、舊正本檔名）
python -m unittest tests.test_package_hygiene -v
```

> 建議使用 Python 3.10 以上。引擎與測試使用標準函式庫。Windows PowerShell 的預設編碼若不是 UTF-8，請先執行 `$env:PYTHONUTF8 = '1'`，讓測試啟動的子程序也使用 UTF-8。
>
> 本版驗證結果：**1127 項完整測試全過**；hygiene 守門 **8 項全過**。

---

## 11. 需要人親自做的事

有些動作**引擎不能自己做**，只能由人來。引擎的原則是：
**規則不可破，但出路要留**——每一次要人出手，都要把「做哪一步」寫清楚，
而不是只丟一個錯誤碼。

| 動作 | 什麼時候會輪到人 | 怎麼做 |
|---|---|---|
| **核准驗收門檻** | 門檻在這台機器上**結構性不可達**（例：macOS TCC 擋掉 launchd 讀 `~/Documents`） | `python fbf.py threshold approve --work <工單> --check <check id> --reason "<為什麼不可達>"` |
| **重連 MCP** | 引擎版本更新後，**還活著的 session 仍是舊版** → 看不到新工具與新參數 | 在每個 session 的輸入框輸入 `/mcp reconnect fbf-engine`（**不可 kill 行程**：kill 會造成「server disconnected」且不會自己回來） |
| **裁決待人處理項** | 引擎把單子標成待人裁決（`awaiting_decision`） | `python fbf.py awaiting list` → `python fbf.py awaiting resolve` |
| **人測待人測條款** | 有些驗收需要真實資源（信箱／SMTP 帳號／API 金鑰），開發流程跑不成 → 改成待人測（`execution_kind=manual`） | `python fbf.py manual list` → `python fbf.py manual resolve --work <工單> --check <check id> --status passed\|failed` |
| **釋放席位** | 原本的 session 中斷，要讓新的 session 接管 | `python fbf.py role release --role <ROLE> --short-name <簡稱> --reason "<原因>"` |
| **確認需求** | PLANNER 交上需求草稿 | `python fbf.py requirement confirm --id R-001 --version 1 --confirmed-by <你的名>` |
| **重新開案** | 專案已結案但又有新工作 | `python fbf.py project reopen`（會發新的專案代碼） |

`python fbf.py engine status` 的 `health` 與 `awaiting` 欄位看得到當前有哪些在等人；
每個待人處理項都附**可複製的命令**。

---

## 12. 自上次公開版之後的新增

本節記錄 **2026-11-25 公開版 → 2026-12-25** 之間的新增與修改。
歷史決策見 `docs/decisions.md`（DEC-011～DEC-022）與 `DEVIATIONS.md`；
目前行為與回歸驗證以 `fbf_engine/` 和 `tests/` 為準。

| 日期 | 新增／修改 | 詳見 |
|---|---|---|
| 12-25 | **共用 skill 庫**：實體只放一份，各 harness（Claude Code／OpenCode／MiniMax Code）的 skill 目錄全部指向它——規則改一次，全部同步生效。`fbf.py skill-library --path <庫>`（`--clear` 拿掉設定）＋ `install`／`install-claude-command` 的 `--skill-library` | §3.3b |
| 12-25 | **位置規則**：引擎、共用 skill 庫、正在開發的專案一律放本機；外接磁碟只放停止開發的專案（它會被系統自動卸載並 fsck，放著會中斷）。不留捷徑鏡射專案，舊路徑留說明檔 | §3.3c |
| 12-24 | **待人測（`execution_kind=manual`）**：需要真實資源的驗收不進開發流程——不要求交結果、不計入總判、agent 交的 PASS 會被忽略；人測清單＋`fbf.py manual list/resolve` | §4.14b |
| 11-26 | **工作指示（WI）**：跨工單累積的經驗，派工時帶進提示詞（最多 3 條；THINKER 設計棒不帶，避免污染思路） | §4.7 |
| 11-26 | **工單大小看失敗成本**：單張施工時間原則 30 分鐘（988 頁型錄實測：81.9% token／182 分鐘） | §4.7 |
| 11-26 | **提示詞預算制**（上限 2,200）、**WI 寫入時蒸餾成摘要**、**引擎版本落後自動提醒重連** | §4.7、§11 |
| 11-27 | **派工閘門前移到建單層**：一張一張派、接單 session 閒置才派、延後不丟單 | §4.8 |
| 11-27 | **巡檢會診斷**：連續重派卻沒交件 → 直接指名該呼叫哪個工具、task_id 與 deny 位置 | §4.10 |
| 11-28 | **需求草稿＋版本確認**（新增 `fbflow_requirement_draft`）、**拆單完成要明確提交**（新增 `fbflow_decompose_complete`）→ **MCP 工具 13 → 15** | §3.1、§4.19 |
| 11-28 | **兩案要分 `fastest`／`best`**（`solution.priority_invalid`） | §4.3、§5.2 |
| 11-28 | **喚醒 30 分／逾時收單 60 分**（兩個門檻必須有差距，否則同時催促＋收單） | §4.11 |
| 11-28 | **專案代碼＝生命週期錨點**：每一輪一個代碼，復盤分輪不重複 | §4.12 |
| 11-30 | **門檻人為核准通道**：`fbf.py threshold approve`（一次一用、限該單該 check、必須有原因） | §4.15 |
| 11-30 | **派工提示詞指路驗收條件**（`work→content`、`checks`）——修掉「照已被取代的舊契約施工」的整輪重做 | §4.18 |
| 11-30 | **人工直接裁決的例外路徑**：停工單 → 結案 → 重開案，journal 留下「誰、何時、為什麼繞過追溯」 | §4.12 |
| 12-01 | **拿掉 `/clear` 收合**：只留 `/compact`；`G-SESSION-UNVERIFIED` 訊息自帶解脫路徑 | §6.3 |
| 12-01 | **閒置判定納入前置依賴**：接不到的單不算「有活要幹」 | §6.1 |
| 12-01 | **派工佇列餓死根治**：終態死列不再占滿 `LIMIT 50` 個撿取名額 | §4.18 |
| 12-01 | **送達狀態收斂**：durable receipt ＋ 冪等重播 ＋ 查詢上限 | §4.18 |
| 12-01 | **引擎判死要問人**：`awaiting_decision`、journal 即時寫入、退件計數在人裁決後重置 | §4.16 |
| 12-01 | **等待量測**：`seat_blocked_by_dependencies`、`work_too_big` | §5.4 |
| 12-01 | **契約先行（DUMMY）**：`contract_on` 軟依賴讓相依工單並行 ＋ `dummy_without_comparison` 安全網 | §4.13 |
| 12-02 | **叫不醒先找原因**：十種成因診斷 ＋ journal ＋ health `unwakeable` | §4.17 |
| 12-02 | **MCP 層回饋寫進工作流規則**：估時按大檔加權（實測 544 分／36 倍）、閘門「接受」要可對帳 | §4.7、§4.14 |
| 12-02 | **驗證邊界切三層**：需求宣告層級 → 結構化欄位 ＋ 六道硬 gate（`layer.*`、`check.chain_mocked`） | §4.14 |
| 12-02 | **交件證據與隔離補強**：施工與驗收證據都重算大小／SHA-256；handoff 八欄硬檢查；層級歸屬不得跨需求或指向已取代工單；THINKER 的所有 WI 讀取通道都隔離 | §4.3～4.5、§4.14、§5.3 |
| 12-04 | **席位被占住時讓 session 敲門**（新增 `fbflow_request_seat_release`）＋ **產能白放時引擎去問人**（新增 `fbflow_report_capacity`）→ **MCP 工具 15 → 17**（DEC-023、DEC-025） | §3.1、§5.2 |
| 12-12 | **事前驗尸（Pre-mortem）**：GRILL 訪談先倒推最致命的 3 個死因與對策，存進需求的 `premortem` 欄位；**沒帶三筆死因不得確認需求**（硬門檻 `requirement.premortem_missing`） | §4.19 |
| 12-14 | **同一張單的歸屬鎖**：同一張單、同一棒重派（逾時／退件）**回到原席位**，不換人整包重做；原席位忙就等它、不在就改派；同一張單連續被逾時收掉 3 次 → 標待人裁決 | §4.8 |
| 12-14 | **停下來等裁決時，那一棒要收掉**：退件達上限標「待人裁決」的同時收掉那一棒並留 journal → **席位立刻空出來**，後面的單才派得出去（實測：否則一個席位被等裁決的單占住整整一小時） | spec〈角色與交件權限〉 |
| 12-15 | **人的裁決在「里程碑續段／專案結案」層生效**：總判（`compute_verdict`）只看 check／result，看不見人做過什麼 → 人裁決收掉的單卻被守衛擋下、整段卡死。現在續段與專案結案的守衛改認：**總判 pass ／ 人裁決收掉（`awaiting abort`）／ 每條未達標的 required check 都有人的門檻核准** | spec〈人的裁決在里程碑／專案結案層生效〉 |
| 12-15 | **解法要具體到「照著做得下去」**：工單切得不夠具體 → 解法只能空泛 → 驗收只能空泛 → 架構沒人定。現在每一案的 `approach`／`change_scope` 至少要指認一個具體東西（檔案路徑／端點／欄位／可跑指令），否則退件（`solution.not_concrete`） | spec〈解法要具體〉 |
| 12-15 | **FBF 辦公室**（`fbf.py office`）：點陣小人視覺 × live 工作流狀態——每張桌是一個席位，小人敲鍵盤＝手上有一棒，左牆進度與里程碑、右牆待人類裁決；**唯讀**，裁決仍在 CLI | spec〈FBF 辦公室〉 |
| 12-15 | **席位終端消失時自動讓位**：終端被關掉 → 席位成孤兒 → 它名下那一棒讓它「忙」→ 歸屬鎖判 `owner_busy` → 那一棒永遠沒人做（實測靜靜卡 2 小時 43 分）。引擎現在會偵測「終端 handle 不在宿主清單且名下有 open task」→ 自動釋放席位並改派 | spec〈席位終端消失時：自動讓位〉 |
| 12-15 | **待人裁決在頁面上一級看得到**：待裁決清單原本只畫在 canvas 右牆（斜、小、要自己找）→ 使用者回報「網頁上沒看到要裁決什麼」。現在畫布正上方有紅框〈⚠ 需要你裁決 N〉：單號＋完整標題＋**白話原因**＋三個可一鍵複製的裁決命令，分頁標題也帶數字 | spec〈待人裁決：必須在頁面上一級看得到〉 |
| 12-15 | **待裁決＝動畫左邊的對話框，能直接問負責角色**：框移到畫布左側側欄；框內擺「為什麼停住」的完整證據（退件紀錄、門檻新舊差異、驗收者失敗理由、負責角色自己的說明），並可**直接問那個負責角色**（`POST /api/office/ask` → 送到它的終端；問 ≠ 裁決）；右牆徽章改成「問 P1」 | spec〈待裁決＝左邊的對話框〉 |
| 12-15 | **左框縮小一半、只留對話三要素、打字不再被跳掉**：框寬 500→260px；框裡只留「問題＋輸入框＋PLANNER 的回覆」（裁決命令改由點 canvas 看板的面板給）；修掉「每 4 秒重畫把輸入框換掉 → 打兩個字就跳掉」的 bug（草稿保留＋還原焦點與游標） | spec〈左框是對話框，不是裁決面板〉 |
| 12-15 | **自動更新不再把正在讀的回覆拉回上面**：頁面每 4 秒更新一次 → `innerHTML` 換掉整段 → 回覆區捲動位置被重設 → 長回覆讀不完。現在**內容沒變就不重畫 DOM**；真的重畫時保留每個回覆區的捲動位置（在底部就自動跟最新、不在底部就維持原位）與頁面捲動位置 | spec〈自動更新不能吃掉正在讀的東西〉 |
| 12-15 | **全域喚醒**：所有 session 都沒在動、單子還沒結案、而且沒有任何開著的棒 → 送 `/FBF_ENGINE_MCP` 給所有 session（洗版防線：30 分鐘／3 輪）；另補上 Claude Code 的斜線指令檔（`fbf.py install-claude-command`） | §3.4、§4.11b |
| 12-16 | **同一張單不能兩個人同時做**：歸屬鎖從「同一棒」擴到「同一角色的跨棒」（主人忙就等主人，主人不在才改派）＋ 新增「真的閒著嗎」判準（宿主 `tui-idle` 看得到背景工作／子代理，回合結束不再被當成閒著） | §4.11c |
| 12-16 | **辦公室網頁也說出「誰卡住誰」**：名牌旁寫忙碌原因（回合進行中／背景工作未完）、原席位的名牌寫「W-039 等你」、狀態列寫「等席位 N 項：等一個空閒的 WORKER」或「沒有可用席位」（判準與引擎共用，不會各說各話） | §4.11c |
| 12-16 | **人本身也看得出在忙**：忙碌原因改成深底板＋亮黃字（呼吸）；點陣小人新增第三種狀態 `busy` —— 手上沒有那一棒但正在跑時，頭上轉圈圈、肩線發亮、身體微微前傾（**不畫敲鍵盤**：敲鍵盤＝手上真的有單） | §4.11c |
| 12-17 | **工作流不會靜靜停住**：被取代的工單不再算「未結案」（里程碑／專案／結案詢問／全域喚醒四處計數）；全域喚醒的輪數預算改為「當前局面」的預算（局面變了就歸零，不會一次燒完就永久死掉）；專案審查不會永遠停在「等人裁決」；頁面新增「引擎停擺」紅框——沒有棒開著、沒人在等、單子卻沒結案時直接講出來 | §4.11c |
| 12-17 | **段末對照先於專案結案**：里程碑「可以段末對照了」的判斷原本只在一張工單剛結案那一刻做一次 → 之後沒人回頭看它 → 段末對照棒不派、專案審視棒反而搶先（順序反了）。現在每趟 tick 都重新檢查，段末對照進行中就收掉搶跑的專案審視棒 | §4.11c |
| 12-24 | **辦公室的網址從 MCP 就答得出來**：辦公室是 `fbf.py office` 起的另一個行程，網址只有它知道 → session 從 MCP 看不到 → 人問「辦公室在哪」時 PLANNER 答不出來（規則正本裡也沒寫）。現在辦公室啟動時把位址登記到執行期狀態檔，`fbflow_status` 回 `office` 欄位（`running`／`url`），SKILL.md 也多一節教 session 怎麼回人；辦公室被強制中止 → 依 pid 存活判斷，不給人打不開的網址 | §6、SKILL〈人要看「辦公室」時〉 |
| 12-24 | **安裝目錄守門加強：任何一份引擎副本都不准放專案正本**。原本只認「自己這份」的根目錄 → 同一份引擎的另一個副本（同步過去的路徑）就被當成普通專案目錄，於是留下 1 位元組的殘留 `fbf_engine.db`，並讓 MCP 伺服器把安裝目錄認成專案根（實測兩份副本各留一個） | §9 |
| 12-29 | **「設計決策回報」關卡**：GRILL ME 之後、拆單之前多一關——PLANNER 要交出「**你提示詞裡沒提到的品味與設計決策**」＋每一項考慮過的其他選項（新增 `fbflow_design_notes_complete`）→ **MCP 工具 17 → 18**（DEC-061） | §2、§3.1、§4 |
| 12-29 | **讓 GRILL ME 真的跑起來**：訪談要有交件（新增 `fbflow_grill_notes_complete`）→ **MCP 工具 18 → 19**；**需求沒有訪談紀錄就不能被確認**；訪談結束由 PLANNER 判斷、**引擎只守程序完整性**（判不了「夠不夠」）；訪談結束就接「設計決策回報」（DEC-062） | §2、§3.1、§4 |
| 12-31 | **第一期（止血與證據）全部完成**：①**承重事實與確定性階梯**（高風險工單要說清「哪個事實撐著它」，證明等級 1–4，**五級只能人標**）②**規則與強制機制對照表**（同型錯誤第二次出現要升級成永久規則；棘輪基準只准降）③**形式驗證錨點**（改了程式碼就要重驗，驗證檢查不准被改弱）④**只追加決策紀錄**（岔路的決定、理由、證據**只追加**；結案前要逐項對帳＋跨模型審查）⑤**靜態檢查基礎**（引擎自身 ruff 全綠、`docs/lint-rules.md` 修法說明、專案層「建靜態檢查基礎」棒、三個時機的閘門與豁免機制）→ **MCP 工具 19 → 26**、缺口代碼 74 → 116、新增 5 張表 | DEC-063、`docs/lint-rules.md` |
| 01-01 | **第二期（流程自己回頭看自己）18 項全完工**：**功能地圖**兩波維護（30／60 天門檻、人可跳過）、**設計競賽**（三名候選 → 不同模型的評判者 → 合成結論）、**卡住偵測**（只看副作用、不看自報進度）、以及 §10.9 的十二項補洞 → **MCP 工具 26 → 45**、新增 `rule_candidates`／`reusable_tools` 兩張表 | DEC-064 |
| 01-01 | **第三期（踩過的坑變成不可違反的規則）全完工**：**候選規則管線**（退件／經驗聚合 → 規則審查棒逐筆判定 → 影子回放驗證不誤擋 → 升級 → 退場）、**復用工具登記**（切單前先查復用）、**經驗分流與複查**、**註解壓縮追蹤**、**靜態檢查規則的生長與退場**（登記、觸發次數由引擎自己累計、連續 3 輪零觸發列退場候選）、以及 §10.9.5–10.9.12（冪等寫檔、共享檔案串行、驗收綁修補指紋、完成標準即全部標準、盤問分類、刪文件前先強制、**反例與信心**、**給人看的決策文件**）→ 缺口代碼 116 → **197**、新增 14 筆欄位遷移 | DEC-065 |

---


## 13. 致謝與授權

引擎也採用 Spec Kit 的技術計畫、依賴拆單、施工前一致性分析、按任務施工與完成度核對方法。
PLANNER 依使用者故事建工單，可用 `depends_on` 指定先前建立的工單 ID。前置工單結案後才開始派工。
THINKER 在單張工單的設計說明記錄介面與限制，提交可比較的方案，由 PLANNER 選案並設計驗收。
每條驗收項目須有唯一 ID 並指向本單需求。建單時可在 `expected_outputs` 用 `{"path":"相對路徑"}` 指定必交檔。
施工與重工會核對這些路徑的交件證據，結案依必驗項目與已確認需求回查。缺口沿既有退回或補單流程處理。

感謝 **GitHub 與 Spec Kit 貢獻者**。PLANNER 的規格草擬、歧義釐清與需求品質檢查取法自 Spec Kit，引擎也參考其盤點現有文件的做法。 [GitHub Spec Kit](https://github.com/github/spec-kit)

### 授權

**本專案採用 [The Unlicense](LICENSE)。**

程式碼、規格、文件、測試與設計紀錄，一律不受限制地使用、複製、修改、再散布、
商用、衍生新作品，**無需署名、不設任何條件、不要求任何授權聲明**。
不提供任何形式的擔保；使用者須自行評估適用性。

### 特別致謝

感謝 **Matt Pocock** 公開 GRILL ME。它讓規劃從追問與確認開始，讓人和代理先釐清同一個問題，再動手。 [GRILL ME](https://github.com/mattpocock/skills/blob/main/skills/productivity/grill-me/SKILL.md) · [grilling](https://github.com/mattpocock/skills/blob/main/skills/productivity/grilling/SKILL.md)

感謝 **Lauren Tan（poteto）** 公開 PSTACK。它對可驗收的拆單、動工前的解法比較，以及用可重跑的證據判定完成，直接影響了 FBF ENGINE 的角色設計。 [PSTACK 原版](https://github.com/cursor/plugins/tree/main/pstack)

| 角色與環節 | 借用的觀念 | FBF ENGINE 怎麼實作 |
|---|---|---|
| **PLANNER · 需求訪談** `grill` | GRILL ME 的追問、附上建議與等人確認，加上 PSTACK 的 `sharpen` 與 `in-your-own-words` | 訪談提示詞一次問一題、附上自己的判斷，最後用自己的話重述需求。要等人用 `requirement confirm` 確認才能建工單。 |
| **PLANNER · 拆單、設計驗收與裁決** | PSTACK 的 `figure-it-out`、`benchmark-checklist` 與 `verify-and-stop` | 一張工單對應一條端到端可驗收的路徑。每條檢查掛回已確認需求，訂出門檻與可重跑的證據。引擎依必做項結果判定能否結案。 |
| **THINKER · 解法與重工設計** | PSTACK 的 `architect`、`how`、`why` | 追蹤呼叫與狀態歸屬，提出至少兩案，比較成本與修改範圍。引擎檢查方案數和實質差異。 |
| **THINKER · 獨立驗收** | PSTACK 的 `interrogate`、`thermos` | 分別檢查缺陷與可維護性，逐條執行驗收並提交證據。引擎檢查結果是否覆蓋應驗項目，以及驗收者是否和施工者衝突。 |
| **WORKER · 施工、自檢與重工** | PSTACK 的 `tdd` | 能執行時先重現失敗，再修到通過。交件包含自檢結果、實跑案例數和產物指紋，引擎核對產物大小與 SHA-256。 |

FBF ENGINE 把上述觀念寫入自己的角色提示詞與交件守衛。角色方法集中在 `METHOD_NOTES`，狀態契約與驗收判定集中在 `workflow.py`。執行時只需本專案，兩套上游 Skill 均為方法來源。 [角色提示詞](fbf_engine/prompts.py) · [工作流契約與守衛](fbf_engine/workflow.py)

---

### 參考

- 規格正本：`spec/`（`FBF ENGINE工作流.md`、`工單設計.HTML`、`工單欄位對照表.html`、`ISSUE單設計.HTML`）
- 決策紀錄：`docs/decisions.md`
- 偏離紀錄：`DEVIATIONS.md`
- 本機交接紀錄由 Git 排除

