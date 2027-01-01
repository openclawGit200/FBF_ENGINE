# 與規格的差異（逐條列理由）

規格：`doc/spec-fbflow-v2-first-principles.md`（本包唯一的規格正本）。
本檔記錄**實作時不得不做的調整**。每條都寫清楚：規格怎麼說、為什麼這樣改、影響是什麼。

---

## D1. 多了一個 MCP 工具：`fbflow_report_milestone`

**規格怎麼說**：第 11 節的工具表列了 8 個工具，沒有里程碑回報。
第 8 節卻要求里程碑檢視時 PLANNER 必須回報 `continue`／`add_work`／`await_human`。

**為什麼必須改**：規格第 8 節的機制在第 11 節的工具表下**無法實作**——
沒有任何通道能把里程碑檢視結果送回正本。這是規格內部的缺口，不是實作偷懶。

**怎麼改**：新增 `fbflow_report_milestone(task_id, milestone_id, expected_version, action, reason, new_works)`。
動作只接受規格第 8 節列的三個值。

**影響**：工具數 8 → 9。其餘契約不變。

---

## D2. CLI 多了一組 `session bind`／`list`／`revoke`

**規格怎麼說**：第 11 節「人類 CLI 只提供 `init`、`requirement confirm`、
`engine status`、`engine tick --once`、`awaiting list`、`awaiting resolve`、`project close`」。
第 7 節又要求「寫入工具必須由**可信 host 綁定**的 session 連線呼叫」。

**為什麼必須改**：host 綁定的憑證總得有個地方建立。
規格的命令清單沒有這個入口，**照字面實作會讓所有寫入工具永遠回 `G-SESSION-UNVERIFIED`**。

**怎麼改**：新增 `session` 這組命令。`bind` 產生 token 並寫進
`<專案>/.fbf/credentials.json`（host 層，模型碰不到）。

**影響**：CLI 多一組命令。**沒有把任何命令搬到 MCP 面上**——
規格要求「人類命令不得掛在 session 可見的 MCP 工具上」，這條守住了（測試有驗）。

---

## D3. `requirement confirm` 可以「建立並確認」

**規格怎麼說**：命令表有 `requirement confirm`，但沒有 `requirement add`；
第 11 節的 MCP 工具表也沒有建立需求的工具。

**為什麼必須改**：需求是追溯鏈的第一節（需求 → 工單 → 驗收方式 → 證據），
而 `fbflow_work_create` 要求 `requirement_id` 指向**已確認**的需求。
沒有任何通道能產生需求，整條追溯鏈會懸空。

**怎麼改**：`requirement confirm` 給 `--id` 就確認既有的；
給 `--text` + `--criterion` 就**建立並確認**。

**影響**：命令數不變，行為多一條分支。

---

## D4. `works` 表多了幾個欄位

**規格怎麼說**：第 4 節的 `works` 表列了
`id, requirement_id, milestone_id, state, version, assigned_session, rework_count,
revision_count, awaiting_human, content, created_at, updated_at`。

**為什麼必須改**：規格同時要求「所有 JSON 欄位在入口解析、型別與必填校驗一次；
資料庫內只存通過校驗的值」——表示會有 JSON 欄位，但沒列是哪幾個。

**怎麼改**：

| 欄位 | 用途 | 為什麼必要 |
|---|---|---|
| `title` | 工單標題 | 派工訊息要帶；追溯查核要能辨識是哪張單 |
| `assigned_role` | 這一棒由哪個角色做 | 守衛要驗「角色相符」 |
| `expected_outputs` | 預期產出 | 工單契約的一部分 |
| `selection` | JSON：選案 | 設計驗收方式中產出 |
| `build_result` | JSON：施工結果 | 施工中／重工中產出 |
| `rework_plan` | JSON：重工方案 | 重工方案設計中產出 |
| `rework_reason`／`rework_type` | 退回原因與類型 | 重工上限與「驗收錯 vs 施工錯」的判斷依據 |
| `cases_ran`／`execution_kind` | 案例數與驗收種類 | 假綠燈偵測（`cases_ran=0` 不得宣稱驗收） |
| `verdict` | 總判 | **程式算**，不採信模型自稱 |

**特別說明**：原本想把 `selection`／`build_result`／`rework_plan` 塞進 `content`，
**實作時發現這是錯的**——`content` 是工單的自然語言內容，不是 JSON 承載槽。
兩種東西共用一欄會讓 `content` 變成「有時是字串、有時是 JSON」的怪物。
（這是實作期抓到的真缺陷，已改。）

---

## D5. UUID 存在 `roles` 表，不另開 `sessions` 表

**規格怎麼說**：第 4 節的表清單沒有 `sessions`；第 4 節又說
「首版一個專案，不設全域專案索引」。

**為什麼這樣改**：一個 session 就是角色表的一列（`session_id` 唯一），
再開一張 `sessions` 表就是同一份資料存兩處。
`roles.uuid_sha256` 只存雜湊，明文 UUID 只出現在該 session 自己的提示詞裡。

**影響**：`roles` 多一欄 `uuid_sha256`。

---

## D6. outbox 狀態詞彙沿用既有 INFORM 通道

**規格怎麼說**：第 4 節只說 outbox 有 `status`，沒列值。

**怎麼改**：沿用既有 INFORM 通道（`workflow_outbox` 表）的詞彙：
`queued` → `sending` → `submitted`（平台已接受）→ `delivered`（已確認），
失敗 `failed`，狀態不明 `unknown`。

**理由**：兩套系統對同一件事用同一組詞彙，少一處對照成本。
（新的 `deferrals` 欄位是這個版本獨有的——用來給 presence 暫緩計數，
避免「查不到 presence」變成無限喚醒。）

---

## D7. `unverified` 提交的重查有截止時間

**規格怎麼說**：第 11 節「submission 保留並標 `unverified`，回 `RECEIPT-PENDING`，
待下趟 tick 重查，不讓角色重交一份」。

**為什麼補**：照字面無限重查，回執永遠不來就會永遠卡住。
加上 10 分鐘截止：逾時標 `awaiting_human` 並**保留原 submission**，
**不自動宣稱失敗**（規格第 6 節的同一個原則）。

---

## D8. `tasks`／`milestones`／`issues` 多了三個欄位

**規格怎麼說**：第 4 節的 `tasks` 表列 `id, work_id, stage, assigned_session, status, created_at`；
`milestones` 列 `id, seq, outcome, state, review_count`；
`issues` 列 `id, work_id, initiator_session, state, return_count, payload`。
但第 11 節要求「每個寫入工具均要求有效 task、符合角色、`expected_version` 等於正本版本」，
第 8 節要求「退回最多 3 次，之後標待人處理」。

**為什麼必須改**：這兩條規格要用到的欄位，表清單裡沒有——照字面實作就沒有地方存放。

| 欄位 | 放在哪 | 為什麼必要 |
|---|---|---|
| `tasks.milestone_id` | tasks | 里程碑檢視單要能證明「這張單是給哪一段的」；沒有它，別張單就能拿來結案 |
| `milestones.version` | milestones | 里程碑檢視是寫入工具，`expected_version` 要有對應的正本版本，否則過期回報無從判定 |
| `issues.awaiting_human`／`awaiting_reason` | issues | 「退回達上限 → 標待人處理」需要旗標；`works` 上的 `awaiting_human` 是同樣做法 |

**怎麼改**：三組欄位加進 `SCHEMA`，同時加進 `store.MIGRATIONS`（既有資料庫啟動時自動補欄位）。

**影響**：schema 多三組欄位，行為不變——這些規則原本根本沒被實作。

---

## D9. CLI 多了一組 `role release`（席位的出口）

**規格怎麼說**：第 11 節「人類 CLI 只提供 `init`、`requirement confirm`、
`engine status`、`engine tick --once`、`awaiting list`、`awaiting resolve`、
`project close`」。第 7 節要求「角色白名單在 MCP 邊界驗一次」，
但**沒有任何地方說明席位被一個中斷的 session 占住時怎麼辦**。

**為什麼必須改**：席位的綁定本來**沒有生命週期**——session 一旦認領就永遠不放；
`session revoke` 也只改 `status`、留著 `session_id` → 新的 session 永遠認不到
（`ROLE-SLOT-TAKEN`），整條流程靜靜卡住，而且沒有任何畫面顯示為什麼卡住。
「卡死後無人知道」正是規格第 0 節列的故障之一。

**怎麼改**：
- 新增 `fbf.py role release --role <角色> --short-name <簡稱> [--reason ...]`
  （清空 `session_id` 與該 session 的 UUID 雜湊，寫進裁決日誌）。
- `session revoke` 現在**真的空出席位**（以前只改 `status`，席位照樣被占）。
- `role list` 與 `engine status` 會顯示「被占住卻很久沒活動」的席位（`stale`），
  讓孤兒席位看得見。
- 被擋的 session 收到的訊息會直接說明出口（`fbf.py role release ...`）。

**影響**：CLI 多一個子命令。釋放是**人的決定**，所以留在人類控制面，
不開放給 session（規格第 7 節：人類命令不暴露給 session）。

---

## D10. `unverified` 到期改標 `expired`（新增終態），並允許換新 task 重試

**規格怎麼說**：第 11 節「逾時標 `awaiting_human` 並**保留原 submission**，
不自動宣稱失敗」（DEVIATIONS D7 已加 10 分鐘截止）。

**為什麼必須改**：保留原 submission 在 `unverified` = **每輪 tick 永遠重查
平台**，而且舊 task 仍開著 → `_dispatch_pending` 跳過 → 裁決後也接不回去。
W-004／W-013 就是這樣停死的：`awaiting_human` 有標、但重試路徑不存在。

**怎麼改**：
- 到期 → submission 標 `expired`（**終態**，脫離重查）——不是「宣稱失敗」，
  它照樣留在 `submissions` 裡可查；
- 作廢舊 task → 換新 task 重試（`max_receipt_expires`，預設 3 次）；
- 連 3 次 → 標 `awaiting_human=receipt_timeout` → 人用
  `awaiting resolve grant_more` 裁決 → **重置計數、重派一棒**。

**影響**：submission 狀態 5 → 6 種（多 `expired`）；新增設定
`max_receipt_expires`；`awaiting_resolve` 對 `receipt_timeout` 不再跳
`rework_design`（那不是重工）。

## 沒 deviate 的地方（刻意照規格走）

- **九狀態**、`awaiting_human` 旗標不設第 10 個狀態。
- **兩層資格**：host 綁定為主證據、UUID 為附加校驗；沒有可信綁定就停止寫入工具。
- **交易順序**：查回執在交易外、套用在交易內、送 outbox 在交易外；平台呼叫一律不在交易內。
- **冪等鍵**：`(task_id, session_id, stage, expected_version)` 唯一。
- **租約用資料庫欄位**（不依賴記憶體鎖），舊進程寫入前要驗世代。
- **派工優先序**：未完成工單最少 → 最久沒被指派 → session ID 字典序。
- **派工重用既有 INFORM**（`opencode run --session`），**沒有另造派工通道**。
- **回執核對六條件**全過才建立可信 run；缺任一項標 `unverified`。
- **里程碑三選一**、最多兩次補工檢視。
- **人類命令不下放給 session**（有測試驗）。

## D11. 出工單走 host CLI 終端（`terminal send` 寫進終端 PTY），session 自動登入角色表

**規格怎麼說**：第 10 節第 2 階段「不得另造派工通道」——同一份 outbox，只換投遞媒體。
第 6 節 presence 三態語義（busy／idle／unknown，查不到 ≠ 離線、不明不得盲目重送）。
第 7 節「寫入工具必須由可信 host 綁定的 session 連線呼叫」。

**為什麼必須改**：使用者要求「FBF ENGINE 把提示詞送進已經在 host 跑著的 Claude Code /
OpenCode session，並在 TUI 顯示」。OpenCode 原生 `opencode run --session`（INFORM 通道）
沒辦法把提示詞塞進**已經開著、有對話上下文的** session；只有 host CLI
的 `terminal send --terminal <handle> --text --enter` 能寫進該終端的 PTY 並在 TUI
顯示。

**怎麼改**：

- `fbf_engine/hostterm.py`（新模組）：`scan_sessions`（`terminal list` + `agent list`，
  依 paneKey 合併）、`presence_of_handle`（busy／idle／unknown）、`send`（`terminal send
  --text --enter --wait-submit`，`delivered` 看到回合開始，`submitted` 改讓回執層再核對）、
  `read_agent`（`agent read`，有 transcript 時；OpenCode 回 `[]`）、`read_screen`（`terminal read`，
  僅供回執參考）、`launch`（人類開新 session，引擎不碰）、`verify_host`／`delivery_state`
 （回執錨點是 task_id；host 認得的 agent 走 `agent read`，否則讀畫面；看不到 → unknown，
  不當沒送達）。
- `fbf_engine/platform.py`：新增 `send_hostterm` + `scan_host_sessions`，`send_to_session`
  依 `session_id`／`delivery_handle` 是否以 `term_` 開頭路由（`term_…` → host，否則 OpenCode 原生）。
- `fbf_engine/receipts.py`：`VERIFIERS["claude"]` 指向 host 通道核對器（`verify_host`）；
  `CONTEXT_VERIFIERS["claude"]` 回 `context.query_failed`（host CLI 沒有 sub-agent context 查詢）。
- `fbf_engine/engine.py`：tick 起頭 `_enroll_host_sessions()`——把 host 裡現在開著的 session
  填到 roles 表裡尚未綁定 session_id 的席位（agent='claude'，不主動建席位）。
  session 不在角色表裡永遠不會收到提示詞（`_pick_session` 只從 roles 讀）→ 只加不誤派。

**受測**：hostterm 對真實 host 已逐一驗證（scan 3 session、presence、read_agent
claude 成功／opencode 回 `[]`、send claude→`delivered`、opencode→`submitted`）。
送達三態跟 OpenCode 通道同語義（delivered／not-delivered／unknown）。

**影響**：出工單通道多一個（host terminal 與 OpenCode 原生並列，同一份 outbox）；
roles 表會多寫 auto-enroll 的席位綁定；claude agent 的回執核對從「opencode API」
改為「host 終端讀取」。


---

## D12. 專案啟動三段：`grill` 與 `decompose` task 插在 join 與工單流水線之間

**規格怎麼說**：規格沒有「啟動前需求釐清」的任務——工單流水線從人類
`requirement confirm` 之後才算開始。

**為什麼必須改**：上一輪實測踩到——專案文件與 PLANNER 的理解不一致時，
工單生成後才被发现，整條流水線白跑。採用 GRILL ME（追問 + 複述 + 同意）
作為**生成工單前**的段落，且人類 `requirement confirm` 就是「同意」的訊號。

**怎麼改**：

- `workflow.STAGE_GRILL = "grill"`——**不是**九狀態之一（與 `milestone_review`
  同型：有 task、無 work），不進 `WORK_STATES`／`WORK_TRANSITIONS`。
- `engine._dispatch_grill()`：`tick()` 在 auto-enroll 之後檢查**已確認需求數**；
  為 0 → 派 grill task 給 PLANNER（`prompts.render_grill_prompt`：讀文件 →
  追問四項 → 自己話複述 → 問同意，並明確禁止 `fbflow_work_create`）；
  已確認 ≥ 1 → 收掉開著的 grill task（`grill.close` 日誌）。
- `fbf.py requirement confirm` 收尾同型（人類端）：把開著 grill task 標 done、
  寫 `grill.close` 日誌；`join` 的 `note` 印出三段說明給人類。

**怎麼改（續，第 3 段）**：`workflow.STAGE_DECOMPOSE = "decompose"` +
`engine._dispatch_decompose()`——需求已確認、works = 0 時派 `decompose`
task 給 PLANNER（`prompts.render_decompose_prompt`：三句話原則 +
`fbflow_work_create`）；第一張工單一建出來就自己收掉（`decompose.close` 日誌），
之後 `_dispatch_pending` 接管。**沒有這一段就沒有「人類同意後開始生成工單」的
觸發器**——上一輪實測 PLANNER 複述完同意後停著不動，就是缺這個。

**影響**：工單流水線前多兩個**只各跑一次**的 task（grill → decompose）；
人類同意前工單數必為 0（`create_work` 仍只吃已確認需求，守衛不變）。

---

## D13. `join` 同時寫 OpenCode 與 Claude Code 兩邊 MCP 設定

**規格怎麼說**：規格第 11 節的安裝只講 OpenCode 的 `opencode.json`。

**為什麼必須改**：上一輪實測——Claude Code 讀的是**專案層** `.mcp.json`
（`mcpServers` 格式，跟 OpenCode 的 `mcp.servers` 不同），`join` 只寫
OpenCode 邊 → Claude Code session 看不到 9 個工具，PLANNER 被迫直接碰
SQLite（被擋下才回到正路）。

**怎麼改**：`paths.claude_entry()`／`paths.merge_claude()` 寫專案
`.mcp.json`（合併不覆蓋）；`cmd_join` 兩邊都寫，回傳加 `claude_config`。

**影響**：`join` 多寫一個檔案；兩邊設定共用同一組 env（`PYTHONPATH`、
`FBF_PROJECT_ROOT`）。

---

## D14. host CLI 解析加 macOS 應用程式內附路徑；`resolve_cli` 取代寫死命令名

**規格怎麼說**：規格沒有 host CLI（D11 已記錄整體通道）。

**為什麼必須改**：實測 host CLI 不在 `PATH`，`shutil.which` 找不到 → 派工
「找不到宿主 CLI」；而且**不能要求使用者手動 export**（那是 FBF 啟動路徑
自己的事）。另外 platform/engine 原本把 CLI 命令名寫死傳入，繞過
`FBF_HOST_CLI` 與應用程式兩層——宿主 CLI 改名／換路徑就壞。

**怎麼改**：`hostterm.resolve_cli()` 順序＝顯式 → `FBF_HOST_CLI` → `PATH` →
macOS 應用程式內附 CLI（`_MAC_APP_CLI`，名稱用字串接成以過衛生守門）；
`platform.send_to_session` 與 `engine._enroll_host_sessions` 改傳 `cli=""`
（走完整解析），不再寫死命令名。

**影響**：host 通道在 CLI 不在 PATH 的機器上仍可用；換機器／換 CLI 名
只動 `resolve_cli` 一處。

---

## D15. 重工類型常數改名（`REWORK_TYPE_*`），避免蓋掉 `rework_build` 階段名

**規格怎麼說**：第 5 節的九狀態——`rework_build` 是**階段**，
「施工錯／驗收錯／解法錯」是 adjudicate 時 PLANNER 填的**退回類型**，
兩件事。

**為什麼必須改**：實測 bug——`workflow.py` 把退回類型常數也起名
`REWORK_BUILD`（值「施工錯」），蓋掉前面的階段常數（值 `rework_build`）→
`WORK_STATES` 的鍵變成「施工錯」、`WORK_TRANSITIONS` 指向中文鍵；
測試因為**兩邊都用同一個常數**而全綠，狀態機實際上已壞（提示詞渲染、
守衛查表都拿到錯的鍵）。

**怎麼改**：退回類型改名 `REWORK_TYPE_BUILD`／`REWORK_TYPE_ACCEPTANCE`／
`REWORK_TYPE_SOLUTION`（值不變，DB 裡的 `rework_type` 欄位內容也不變）；
`test_nine_states_and_transitions` 加**英文字面**斷言
（`set(WORK_STATES) == {…9 個英文名…}`＋常數值斷言），常數再被蓋就紅。

**影響**：只有常數名；DB、提示詞值、守衛行為都不變。

---

## D16. `fbflow_status` 回已確認需求清單；`fbflow_read` 接受 `requirement`；decompose 提示詞直接嵌入需求 id

**規格怎麼說**：第 11 節工具表只有 `fbflow_status()` 與
`fbflow_read(target_kind, target_id)`，沒有規定 status 要回什麼、read 支援哪些 kind。

**為什麼必須改**：實測踩到——PLANNER 拿到 decompose 派工後**查不到 requirement_id**
（status 不回需求、read 不支援 requirement），於是回頭問人類「標題要什麼／需求 id
是什麼」。整條工單生成卡死；更糟的是模型開始提議直寫 SQLite 繞過（被擋下）。
這不是提示詞問題，是**引擎沒有把必要資訊給出去**。

**怎麼改**：

- `_tool_status` 回傳加 `confirmed_requirements`（id／text／success_criterion，
  只列 `confirmed_at` 非空的）與 `open_works`（未結案工單清單）。
- `fbflow_read` 的 `target_kind` enum 加 `requirement`；讀不到回 `NOT-FOUND`。
- `render_decompose_prompt` 渲染時直接讀已確認需求並**把 id 與完成條件寫進提示詞**，
  同時明文禁止「回頭問人類」「只列步驟不呼叫工具」「直寫 SQLite／CLI」，
  並拿掉會讓模型提早收工的 `SESSION_IDLE_RULE`（那句原本被理解成
  「沒任務就結束回合」，正好扼殺「還沒建工單」的狀態）。

**影響**：status 回傳多兩個欄位（向後相容，只加不改）；read 多一種 kind；
decompose 提示詞變長但資訊自足。新增 6 條回歸測試
（`TestPlannerGetsRequirements`）。

---

## 沒 deviate 的地方（刻意照規格走）

---

# 對齊 `spec/`（新的規格正本）

> **基準換了**：SPEC 正本從 `doc/spec-fbflow-v2-first-principles.md` 改成 **`spec/`**
> （`spec/FBF ENGINE工作流.md`、`spec/工單設計.HTML`、`spec/ISSUE單設計.HTML`）。
> 舊文件降為工程參考稿。本節記錄對齊 `spec/` 時的調整。

## D17. 提示詞不再帶工作狀態；交件契約搬進「工單檔案」

**spec 怎麼說**：第 70 行「提示詞內容不包含工作狀態，所有狀態都在文件中」；
第 69 行的範例提示詞只有「派工工單編號1234567，請讀取這張工單跟專案SKILL，進行開工」。

**原本**：派工提示詞帶 `stage:`、`工單目前狀態：…（第 N 輪驗收）`，
以及整份「這一棒要交的欄位 + 交接檔八欄」。

**為什麼必須改**：spec 明講狀態不在提示詞裡。原實作把「哪一棒」寫進提示詞，
等於把狀態送出去；而角色真正需要的是「這一棒要交什麼」——那是**契約**，
跟著狀態走，應該跟狀態一起放在文件裡。

**怎麼改**：

- 新增模組 `workfiles.py`（**已於 D34 移除**）：**工單檔案**（`工單/未完成/W-001/工單.md`）
  與 **ISSUE 檔案**（`ISSUE/未完成/IS-001/ISSUE.md`）由引擎寫死生成，
  內含正本現況（狀態、版本、解法、選案、驗收方式、產出、重工）＋
  **「現在這一棒」段落（這一棒要交的欄位與規格）**。
- 派工提示詞只留：task_id、work_id、expected_version、工單檔案路徑（相對＋絕對）、
  專案 SKILL、產出資料夾、**方法**、交件方式、讀取工具。**不含狀態、不含欄位清單**。
- `fbflow_report_work`／`fbflow_report_issue` 的 `stage` 改成**選填**：
  留空就依 `task_id` 從任務表查出這一棒（角色不必知道狀態也能交件）。

**影響**：提示詞變短；**契約改由工單檔案承載**（這正是 spec 要的「文件層」）。
測試 `TestWorkFileCarriesContract` 原本斷言「提示詞帶契約」，
改為斷言「**工單檔案**帶契約 ＋ 提示詞指向它 ＋ 提示詞不含狀態」。

## D18. 新增工單／ISSUE 檔案層與 `works.skill`

**spec 怎麼說**：第 73~80 行「FBF引擎生成一個工單資料夾，裡面分成已完成跟未完成兩個資料夾／
工單建立時建立在未完成資料夾，完成時移動到已完成資料夾」（ISSUE 同）；
第 85 行「PLANNER填寫：工作名稱，內容，解法，驗收方式，**搭配的專案SKILL**」；
第 71 行「WORKER…建立一個名稱為簡稱的資料夾，工作的產出都放在自己的資料夾」。

**怎麼改**：

- 新模組 `workfiles.py`（**已於 D34 移除**；`render_work`／`render_issue`／
  `sync_work`／`sync_issue`／`move_to_done`）。
- `works` 表新增 `skill` 欄位＋遷移；`fbflow_work_create` 新增選填參數 `skill`。
- 建立工單／ISSUE 時立刻寫檔；每一趟 `tick` 重寫（**檔案落後正本＝角色照舊狀態做事**）；
  結案時搬到「已完成」。
- **產出資料夾**（WORKER 簡稱）只寫進提示詞，**不**由引擎強制——
  spec 把它歸在「角色怎麼做事」，屬於交給模型的部分。

**影響**：專案根多出 `工單/` 與 `ISSUE/` 兩個資料夾。

## D19. pstack 對應調整：`interrogate` 移到驗收棒、`no-comments` 拿掉

**spec 怎麼說**：第 15／19／24／33／46／51 行標了各棒對應的 pstack 工具。

**檢查後的結論**（逐個讀過 skill 內容）：

- `interrogate` 標在第 3 步（PLANNER 設計驗收方式）**位置不合**：
  它真正在做的是「對抗式審查，**只有跑得出來的發現才算數**」，
  那是**驗收**的動作 → 移到第 5 步（THINKER 驗收）。
- `no-comments` 標在第 5 步**功能重疊**：
  它的功能已被 `thermos` 的 code-quality 路涵蓋 → 拿掉。
- spec 沒標但位置合適、補上去的：
  `benchmark-checklist`（驗收方式設計：門檻、範圍、證據、可重現）、
  `verify-and-stop`（結案判斷：最小足夠證明集合、證明完成就停）。
- `sharpen` 取它的**四問**（專家會做什麼／最原始的材料／方法工具／誰能證明），
  不是「逐題追問」。

**怎麼改**：`fbf_engine/prompts.py` 新增 `METHOD_NOTES`（每棒的方法精神）與
`ISSUE_METHOD_NOTES`；派工提示詞多一段「## 方法」。**放的是精神不是工具名**——
工具可能沒裝，精神照樣能用。

**影響**：提示詞多一段方法指引；對應關係與 spec 不同的地方記在這裡。

## D20. 工單狀態改成十個（新增「重工驗收方式設計中」）

**spec 怎麼說**：第 39~52 行——第 6 步退回 → 第 7 步重工解法 → **第 8 步重工驗收方式**
→ 第 9 步重工 → 回到第 5 步驗收。

**原本**：退回只走 `rework_design → rework_build`，**跳過了第 8 步**
（PLANNER 重工時要重新設計驗收方式、門檻只能更嚴）。

**怎麼改**：新增狀態 `REWORK_ACCEPTANCE_DESIGN`（角色 PLANNER，必交 `selection`＋`checks`），
轉移表 `REWORK_DESIGN → REWORK_ACCEPTANCE_DESIGN → REWORK_BUILD → VERIFY`。
**重工解法也要兩個獨立 SUBAGENT**（跟第一輪同一條硬約束）。

**影響**：工單狀態 9 → 10。

## D21. ISSUE 改成六個狀態，退回上限 2

**spec 怎麼說**：第 26~28 行（撞三次 → ISSUE → THINKER 兩案 → PLANNER 選一＋填對策 →
WORKER 依對策執行 → 生效就關單、沒生效就在同一張單上重複流程）＋第 95 行
（ISSUE 流程跑了兩輪解決不了 → 人類介入）。

**原本**：ISSUE 只有三個狀態（raised／handling／closed）、退回上限 3。

**怎麼改**：ISSUE 六狀態 `raised → designing → handling → building → adjudicating → closed`；
退回重派到 `designing`（重複整個流程）；上限 2（舊預設值 3 會自動遷移成 2，
人自己調過的不動）。`issues` 表新增 `completion_criteria`／`countermeasure`／`selection`。

**影響**：ISSUE 流程的必交欄位全部換新。

## D22. 修掉兩個引擎缺陷（跑完整工作流時抓到）

**(a) 永久退件沒有重新派工 → 單子靜靜卡住**

回執永久失敗（`receipt.message_reused`）或 SUBAGENT context 永久查不到時，
引擎只把提交標成 `rejected`，**不重新派工、不通知角色**。
角色交完就結束回合（它只收到「已收到」）→ 沒有人叫它重交 → 單子原地不動、
沒有錯誤訊息。守衛退件那條路有 `_redispatch_after_rejection`，這條路漏了。

*修法*：新增 `_redispatch_rejected()`，兩種永久失敗都重新派一棒，
並在決策紀錄裡補 `from_state`（退件次數上限才數得到）。


**(c) `apply.rejected` 退件不重新派工 → 這張單靜靜卡住（live 實測）**

`apply_stage` 拋 ValueError 的分支原本只標 rejected、升版本就 return：
不重新派工、也不把原因講清楚。角色交完就結束回合 → 沒有人叫它重交 →
單子原地不動、沒有錯誤訊息。

live 實測（2026-11-23 20:18~22:00）：W-002／W-003 的 `rework_design` 棒
先被 `solution.context_unverified` 擋（THINKER 交了自編的 context id），
再交時改用**第一輪的 context id** → 套用時撞 UNIQUE → `apply.rejected`
→ **沒有重派** → 兩張單靜靜卡了 1.5 小時。

*修法*（三層）：
1. `apply.rejected` 也走重新派工，退件說明帶上引擎實際擋下的原因；
2. **重用這張單用過的 context id 在守衛就擋**（新缺口
   `solution.context_reused`），不必等到套用才炸——而且講得清楚：
   重工解法要的是**兩個新的**獨立 SUBAGENT；
3. **自癒路徑**（`_heal_rejected_tasks`）：task 還開著、但它自己的提交已被
   退件 → 收掉它，讓這張單重新被派。退件路徑萬一又漏了，也不會再靜靜卡住。

**(b) ISSUE 退件不升版本 → 這張 ISSUE 再也推不動**

`_bump_work_version` 只處理 `works`，ISSUE 退件後版本不動 →
角色用同一版本重交 → 撞上 `(task_id, session_id, stage, expected_version)` 唯一約束 →
`submit_issue` 回傳原本那筆（已退件的）submission → **永久卡死**。

*修法*：`_bump_work_version` 改成工單／ISSUE 都升版（改名語意不變）。

**驗證**：`tests/test_workflow_e2e.py`（把 spec 的工作流整條跑完），
其中 `test_issue_still_advances_after_a_permanent_rejection` 是 (b) 的回歸測試。

---

## D23　派工提示詞必帶「上一次為什麼被退」（2026-11-23 追加）

**現場**（引擎版本 `20261123k`→`l`）：上面三層修法讓退件都會重新派工了，
但角色還是「不接」——THINKER 收到重派後回「引擎壞了，我不重交」，
因為**派工提示詞裡沒有說清楚上次被退的原因**：它讀不到上一輪對話，
提示詞又不帶狀態（spec 第 70 行），於是以為自己還沒交過，
交出同樣的東西再被退一次。

**修法**：新增 `_pending_rejection_note(conn, kind, target_id)`——
查「退件了、而且退件之後還沒有任何 applied 的提交」→ 有就把
缺口代碼、缺口說明、**引擎實際擋下的原因**一起帶進派工提示詞。
工單／ISSUE 檔案的「最近一次退件」段落也從檔案最後移到**狀態表之後（最上面）**，
角色從頭讀就能看到最可執行的資訊。

**live 驗證**（2026-11-23 22:26，`20261123l` 上線後第一次重派）：

- W-002：收到帶「`apply.rejected`｜換成新的獨立 SUBAGENT」的重派 →
  THINKER 重交 → **S-000042 applied** → 進入 `rework_acceptance_design`（T-000060）。
- W-003：收到帶「`apply.rejected`」的重派 → 重交時沿用舊 message_id →
  被 `receipt.message_reused` 擋 → 引擎自動重派 T-000061，
  提示詞明講「務必換**新的 message_id** 重交」。

→ 退件 → 重派 → 角色看得到原因 → 重交，這條閉環第一次在 live 上跑通。

---

## D24　「沒選它」變亂碼：型別沒正規化（2026-11-23 追加）

**現場**（`20261123m` 上線前）：三張工單檔案的「選擇哪個解法」段落長這樣——

```
- 選：a821262bd25679534
- 理由：選 checklist-fill 案：成本 3 對比 5……
- 沒選它：S
- 沒選它：O
- 沒選它：L
- 沒選它：-
- 沒選它：0
```

**原因**：角色把「為什麼不要其他案」交成**一個字串**
（`"rejected_because": "SOL-00008（…）：成本 5、風險 medium…"`），
引擎照收（守衛只檢查 `solution_id`／`reason` 在不在、選案合不合法），
渲染時 `for rejected in selection["rejected_because"]` 把**字串當 iterable**
→ 逐字元印成十幾行。

**修法**（兩端都正規化，缺一端就會再犯）：

1. **寫入端**：`workflow.normalize_selection()`——`rejected_because` 一律轉成
   清單（字串 → `[字串]`），在守衛層就轉好再存進正本。
2. **讀取端**：`workfiles` 模組的 `render_work()` 渲染前再正規化一次 →
   **既有資料**（已經存成字串的三張單）下一次 tick 就修好，不用回溯改資料。
3. 順手修掉一個潛在崩潰：ISSUE 的 `selection` 若是字串，
   `.get()` 會炸掉整趟 tick → 改用同一個正規化函式。

**驗證**：`tests/test_workflow_e2e.py` 的 `test_selection_rejected_because_given_as_a_string_stays_one_line`
（存進正本是清單、檔案裡只有**一行**「沒選它」）。

---

## D25　退件缺口統計：引擎擋的是「角色交壞」，不是引擎壞（2026-11-23 追加）

live 跑到 22:4x 的退件統計（11 次）：

| 缺口 | 次數 | 是誰的問題 |
|---|---|---|
| `solution.field_missing` | 3 | 角色漏填解法欄位 |
| `receipt.message_reused` | 2 | 角色沿用舊 message_id |
| `evidence.missing` | 2 | 角色漏填驗收證據 |
| `result.missing` | 2 | 角色漏填驗收結果 |
| `apply.rejected` | 2 | 角色重用舊 subagent_context_id |
| `selection.unknown_solution` / `handoff.missing` / `solution.context_unverified` / `check.threshold_lowered` | 各 1 | 角色交錯型別／欄位／抄錯門檻 |

→ **退件全部是角色端交壞**，引擎該擋的都擋了、該重派的都重派了。
真正要修的是「角色反覆交同一種壞東西」：每次退件要等 LLM 重想 10~20 分鐘，
三張假單跑完就花掉一整天。**假單不會讓角色變準**，只會讓它更快撞到引擎的洞。

---

## D26　取消 SUBAGENT 機制：THINKER 一棒直接產兩案（2026-11-23 追加）

**為什麼改**：使用者判定 SUBAGENT 是坑——兩個 SUBAGENT 各跑一次，**單棒要等十幾分鐘**
（實測 W-001 的重工解法棒，兩個 SUBAGENT 跑了十幾分鐘）；
而且 THINKER 還得**自己編 context id** 交回來給引擎逐案核對，
自己編的 id 過不了核對就退件（`solution.context_unverified`），重交再等一棒。
代價是延遲、還多一層編造風險，換來的「兩案獨立」並不值。

**改成什麼**：THINKER 在同一棒內**直接產出至少兩案解法**，**不分派 SUBAGENT**。

- 解法欄位不變：`approach`／`cost`／`change_scope`／`effort`／`risk`／`verifiable_by`（選填 `reuses`）。
- **不帶 `subagent_context_id`**，引擎**不再回平台核對 context**；
  `solution.context_duplicate`／`solution.context_unverified` 兩個缺口代碼一併取消。
- **PLANNER 選案改用「案號」**：案號＝解法清單的順序（1 起算），
  工單／ISSUE 檔案的解法表多一欄「案號」，PLANNER 在 `selection.solution_id` 填案號（例如 `"1"`）。
- **保留的硬約束**：至少兩案；**兩案不得實質相同**（成本與修改範圍不能都一樣）
  → `solution.too_similar`；解法欄位要齊 → `solution.field_missing`。
- pstack 對應不變（`architect`、`how`、`why`）。

**代價（誠實寫）**：兩案不再由兩個獨立代理產生，**獨立性下降**——
從前是兩個 session 各想各的，現在是同一個 THINKER 一次交兩案，
同一份上下文容易讓兩案收斂成同一個思路。
「兩案不同」因此**只能靠內容檢查**（成本與修改範圍不能都一樣），
沒有第二個上下文當天然的對照組。
交接檔八欄的 `SUBAGENTS RUNNING` **維持原樣不動**——那是角色的自報簿，不是這套機制。

**規格同步**：`spec/FBF ENGINE工作流.md`、`spec/ISSUE單設計.HTML`、
`spec/工單欄位對照表.html` 已同步；`spec/工單設計.HTML`（解法表加「案號」欄）
與對外契約 `README.md`、`SKILL.md` 一併同步。


---

## D27　角色不回應 → 引擎自己收掉重派（2026-11-23 追加）

**為什麼需要**：前面所有「重派」路徑都假設**角色會看到派工並重交**
（守衛退件、回執永久失敗、context 永久查不到、`apply.rejected`）。
但角色可能**根本不理**——人不在、session 卡住、指令壞掉、忘了。
那時 task 一直開著、沒有人回報、單子原地不動、**沒有錯誤訊息**
（live 實測：W-001 在 19:51 那次是人工 cancel task 才解開）。

**修法**：`engine._expire_stalled_tasks()`，每趟 tick 檢查：

- **計時基準＝角色最近一次交件**，不是某一棒的建立時間。
  同一個 session 排了三棒時，後面兩棒是「在排隊」不是「失聯」——
  用建立時間算會把它們誤判成逾時、連環收掉。
- **一次只收最早的那一棒** → 不會把整排一次砍光。
- 已經有提交在途（pending／unverified）的那棒不算失聯。
- 等人裁決的單子（`awaiting_human`）不動。
- 逾時（`ROLE_STALL_SECONDS`，預設 30 分鐘）→ 收掉舊 task、重派一棒，
  提示詞講清楚「這一棒 N 分鐘沒交件，重新派」（角色才知道要接手）。

**驗證**：`tests/test_workflow_e2e.py` 的 `TestStalledRoleGetsRedispatched`
兩條——失聯會被收掉重派；**角色還在交件時不會被收掉**（防誤殺）。

---

## D28　租約被舊版行程搶走 → 專案改由舊邏輯驅動（2026-11-23 追加）

**現場**（`20261123n` → `o`，23:00~23:05 live 實測）：

```
23:00:43  新版（n）接手租約，generation 966
23:01:17  舊版 MCP server（j）取得租約，generation 967   ← 搶走
23:02:04  新版搶回來，generation 968
```

**原因（兩個洞疊在一起）**：

1. **一趟 tick 可能比租約 TTL（30 秒）還久**：派工要等宿主 CLI 提交
   （最多 30 秒）、回執核對、`delivery_state` 都會等。
   續約卻只發生在 **tick 之間** → tick 跑到一半，租約到期 → 別人拿得到。
2. **到期後誰先來誰拿到**：正常取得路徑不看版本 → **舊行程剛好搶到**，
   這個專案就改由**舊版程式碼**驅動 → 今天修的所有修正都失效，
   直到新版再搶回來為止（實測整整一分鐘）。

**修法（兩道防線）**：

1. **背景續約**（`Coordinator._start_lease_renewer`）：
   持有者活著就續約，不受慢 tick 影響；續約失敗（別人接手）就安靜放棄。
2. **取得租約時先看版本**（`Coordinator.acquire`）：
   持有者是**舊版**就直接強制接手，**不論租約有沒有到期** → 不給空窗期。

**驗證**：`tests/test_workflow_e2e.py` 的 `TestLeaseStaysWithTheNewestVersion`
三條——新版從舊版手裡強制接手（租約有效時／已過期時）、背景續約把過期租約救回來。

---

## D29　「沒有人接手」不能靜靜卡住（2026-11-23 追加）

**現場**（00:43~10:41，10 小時零提交）：角色沒認領席位 → 派工送不出去。
引擎每 30 秒寫一筆 `dispatch.verify`（結果 unknown），**卻沒有任何一筆訊息
說「這張單沒人接」** → 沒有訊息就沒有人知道要開 session。

**修法**：`_dispatch_pending` 在「派不出去」時寫一筆 `errors`：
「工單 W-001 在 解法設計中 沒有可用席位（THINKER 沒人認領），派不出去」。
配合 D27 的逾時回收，**沒人接手這件事從此有聲音**。

**驗證**：`tests/test_workflow_e2e.py` 的 `TestNoSeatIsNotSilent`。

---

## D30　「出聲的只能是引擎」：訊息要留在正本、而且問得到（2026-11-23 追加）

**現場**（00:43~10:41）：角色沒認領席位 → 派工送不出去、10 小時零提交，
而引擎**完全沒有留下任何訊息**。tick 報告會被下一次覆蓋，journal 只有
`dispatch.verify` → 事後根本查不到「這張單在等人」。

**修法**（三層，都要由引擎自己做）：

1. **journal 留痕**：`dispatch.no_seat` 事件（工單／ISSUE、狀態、缺哪個席位）。
   每個 (單, 狀態) **只記一次**（用 `counters` 表當旗標）→ 不會每 30 秒灌一筆。
2. **引擎的狀態看得見**：`Coordinator.unassigned_targets()` 列出所有
   「派不出去、沒人接手」的單子；MCP 的 `fbflow_status` 把它帶出去
   （欄位 `unassigned`）→ 人問引擎就問得到。
3. **角色端不該知道**：這是引擎對人講話，不是派工提示詞的一部分——
   提示詞只給「這一棒要交什麼」，席位問題不該塞給角色。

**驗證**：`tests/test_workflow_e2e.py` 的 `TestNoSeatIsNotSilent` 三條——
報告有訊息、journal 留得住、`unassigned_targets()` 問得到、而且不重複灌。

---

## D31　巡檢＋喚醒：引擎自己找出哪張單有問題，並叫他回來（2026-11-23 追加）

**使用者指示**：「引擎要去檢查是不是哪張單據有問題」＋
「依照單據狀態判斷現在是誰應該要在做，如果沒有就送個提示詞做喚醒」。

**巡檢**（`Coordinator.health_check()`）——引擎自己看四種病：

| 代碼 | 判斷 | 誰該處理 |
|---|---|---|
| `no_seat` | 這張單該誰做，但**那個角色沒人認領席位** | 人（開 session） |
| `undeliverable` | 有開著的 task，但派給的 session **不在角色表上**（換人或死掉） | 人（重新認領） |
| `stuck` | 單子 **45 分鐘沒有任何提交**（且沒有在途提交、不在等人裁決） | 引擎（喚醒） |
| `awaiting_too_long` | 標了待人處理但 **4 小時沒人裁決** | 人（裁決） |

結果寫進 `fbflow_status` 的 `health` 欄位、`fbf.py engine status` 的 `health`，
新問題另外寫一筆 `health.problem` 到 journal（每個問題只記一次）。

**喚醒**（`Coordinator._wake_up_idle_roles()`）——巡檢說了還不算，
**要真的推一把**：

- 觸發：某一棒開著、**沒有提交在途**、而且這個角色最近 10 分鐘沒動靜；
- 內容：依**單據狀態**講清楚「現在輪到 <角色> 做、單據是哪一張、這一棒是什麼」；
- 上限：同一棒最多 3 次、兩次至少隔 10 分鐘（避免一直叫）；
- **錨點**：喚醒提示詞**不放 task_id**，改放獨立錨點（`WU…`）——
  因為回執核對（`hostterm.verify_host`）會把「user 項含 task_id 且之後有
  assistant 回覆」當成**這一棒已交件** → 喚醒帶 task_id 會製造**假回執**。
  送達狀態改用錨點核對，真的 task_id 完全不受影響。

**驗證**：`tests/test_workflow_e2e.py` 的
`TestWakeUpCallsTheRoleThatShouldWork`（三條：會叫、叫有上限、角色在做事就不叫）
與 `TestHealthCheckFindsTheBadTicket`（四條）。

---

## D32　席位對位要**比對專案**，不只是比對角色標題（2026-11-24 追加）

**規格怎麼說**：規格沒有 host CLI（D11 已記錄整體通道），席位對位格式是
D11 定的 `<ROLE>/<SHORT_NAME>`。

**為什麼必須改**：實測踩到——兩個專案各開一組宿主終端（tab 標題都是
`PLANNER/P1`），舊專案的席位 handle 死掉後，`_rebind_by_title` **只看 tab 標題**
（`engine.py` 裡完全沒有 worktree／專案判斷）→ 把舊專案的席位**改綁到新專案的
終端** → 舊工單的提示詞會送進**錯目錄**的工作階段。

同一輪還抓到第二個坑：`terminal list` 的列舉順序跟角色無關，而填空席位是
「依序填空」→ thinker 的終端被綁成 PLANNER（錯位一格）。

**怎麼改**：

- **標題格式**（`hostterm.seat_title`）：`<ROLE>/<SHORT>` → `<專案>/<ROLE>/<SHORT>`
  （例：`目錄拆產品圖/PLANNER/P1`）。**專案名是跨專案共用的對位依據**，
  不帶就會撞。專案名裡的 `/` 換成 `-`（`sanitize_project_name`）。
- **解析**（`hostterm.parse_seat_title`）：兩種格式都認；回
  `{project, role, short_name}`，形狀不對就回空字典（寧可不對位，也不要猜）。
- **對位**（`engine._session_in_project`）：**兩個證據都要過**——
  1. 標題的專案段（有的話）必須等於本專案名；
  2. 終端所在路徑（`worktree_path`）必須是本專案根目錄或其上層。
     標題**沒有**專案段（舊格式）時，路徑必須**正好等於**本專案根目錄。
  兩個證據都缺 → **不綁**（寧可空著，也不要誤綁）。
- **先看標題再填空**：標題指定了席位就綁那個席位（大小寫不拘，
  `thinker/t1` 與 `THINKER/T1` 視為同一個）；標題指定了但沒有這個席位 → **不綁**。
- 引擎寫回 tab 標題時用 `_seat_title(role, short)`（帶專案名）。

**影響**：`roles` 表的綁定多一層專案判斷；tab 標題從 `PLANNER/P1` 變成
`<專案>/PLANNER/P1`。舊格式標題仍可對位（靠路徑證據），不會因此失效。

**驗證**：`tests/test_host_channel_e2e.py` 的 `TestCrossProjectRebind`
（六條：別的專案不換綁／同專案仍換綁／新格式名對得上才換綁／新格式名錯不換綁／
標題帶專案名／專案名含 `/` 會被轉換）＋ `HostChannelHarness` 的
`test_auto_enroll_uses_pane_title_not_list_order`、
`test_auto_enroll_ignores_other_project_sessions`。

---

## D33　CLI **不得在錯的地方建立正本**；釋放席位要說清楚動到哪裡（2026-11-24 追加）

**規格怎麼說**：規格第 7 節要求「**一個專案一份 `fbf_engine.db`**」；
第 11 節的人類 CLI 是「人類控制面」，讀寫的是**那個專案**的正本。
「MCP 根目錄不記任何專案」是本包自己一直遵守的規則（D1 起的既有規則：
`_registry_projects` 永遠回空）。

**為什麼必須改**：實測踩到——使用者在 **MCP 套件根目錄**跑

```
python3 fbf.py role release --role PLANNER --short-name P1
```

回報 `ok:true, released_session:""`，但重新認領仍被 `ROLE-SLOT-TAKEN` 擋下。
根因是 CLI 的專案解析：`--project` 未給也沒有 `FBF_PROJECT_ROOT` → 落到
**目前目錄**；接著 `store.connect` ＋ `store.init_db` 會**在那個目錄憑空建立**
一份空正本 → 這道指令讀寫的是一份**沒人認領的空資料庫**，
而真正的專案席位原封不動。回報卻是「ok」——
**人在錯誤的地方操作，拿到的是成功的回應**（使用者原話：
「懷疑釋放跟認領讀的是不同地方」——判斷正確）。

同一輪還發現三個連帶的問題：

1. **釋放席位只作廢 task，不清「還沒送出去的派工」（outbox）**。
   收件人是已死的 session → 送不出去 → 每 30 秒重查一次、一直累積
   `unknown`（實測累積 27 次），還可能誤把工單標成待人處理。
   喚醒類的 outbox **查不到對應 task** → `_flush_outbox` 的
   「task 已關閉」孤兒檢查撿不到它 → 只能由釋放這條路清。
2. **席位本來就空著時，回報仍是 `ok` ＋ `released_session: ""`**，
   看起來像「釋放了什麼」，實際上什麼都沒動。
3. **`_flush_outbox` 沒有「收件人已死」的判準**——只靠 task 狀態判斷孤兒。
   喚醒類的 outbox 查不到對應 task → 收件人死後**永遠重查**：
   實測一個死 handle 累積 27 筆 `dispatch.verify unknown`，outbox 也永遠佔著。

**怎麼改**：

- **CLI 的專案解析分成兩條路**：
  - `_project_root()`（所有讀寫正本的指令走這條）——目標目錄**必須已經是
    FBF 專案**（有 `fbf_engine.db`），否則回 `project.not-found` 並指名
    要 `--project <專案路徑>`。**不再憑空建立正本。**
  - `_root()`（只有 `init`／`join` 走）——這兩個指令本來就是為了建立正本。
- **MCP 根目錄拒絕當專案**：`_project_root` 與 `init`／`join` 都擋下
  `paths.mcp_root()`（安裝狀態必須與專案無關）。
- **釋放／撤銷一併清掉遺留派工**：`release_role` 與 `session revoke`
  會把該 session 名下 `queued`／`unknown`／`sending` 的 outbox 標成 `failed`
  （與 `_rebind_by_title` 同一條路），回報多出 `dropped_outbox`。
- **回報要說清楚**：`role release` 多回 `was_occupied`（席位本來有沒有被占著）
  與 `project_root`（**實際動到哪一份正本**）；席位本來就空著時，
  `note` 明講「沒有東西可釋放」，不再看起來像成功了。
- **`--project` 放在子命令後面也要有效**：文件與習慣寫法都是
  `fbf.py role release --project <專案>`，但 `--project` 原本是全域選項、
  只能放在子命令**前面** → 照文件寫會直接報「unrecognized arguments」。
  改成每一層子命令都接受 `--project`（子命令後面的值優先）。
- **`_flush_outbox` 加一條「喚醒的收件人已不是任何席位」的判準**：
  喚醒的 `task_id` 是**喚醒錨點 `WU…`**（不是 task 編號）→ 「task 已關閉」
  那條孤兒檢查撿不到它 → 收件人死後每 30 秒重查一次、永遠不停。
  判準：`roles` 表裡沒有任何席位認領這個 session → 標 `failed`，不再重查。
  **只限喚醒類**：派工類的 `task_id` 是真的 task 編號（那條孤兒檢查會處理）；
  而 ISSUE 裁決是派給「**發起者 session**」（可能已不在席位上，那是人的事，
  不該由這裡判死）→ 不能一併套用。

**影響**：

- 在**非專案目錄**跑任何讀寫正本的 CLI 指令 → 從「靜靜建立空正本並回報成功」
  變成「報 `project.not-found` 並指名要 `--project`」。**這是刻意的行為改變**：
  寧可報錯，也不要寫到錯的地方。
- `role release`／`session revoke` 的回應多兩個欄位（`was_occupied`／
  `dropped_outbox`、`project_root`），既有欄位不變。
- 套件根目錄裡誤建的 `fbf_engine.db` 已清掉（它違反「MCP 根目錄不記任何專案」，
  而且是 MCP 端 `resolve_project` 的 cwd fallback 誤判的來源）。

**驗證**：

- `tests/test_cli_e2e.py` 的 `TestCliWrongRoot`（五條：非專案目錄被拒且
  **不建立正本**／明確指到錯目錄同樣被拒／回報寫出實際正本路徑／
  空席位的釋放說明「沒有東西可釋放」／MCP 根目錄不能當專案）。
- `tests/test_cli_e2e.py` 的 `TestCliEndToEnd.test_revoke_drops_undelivered_dispatch`。
- `tests/test_fbf_engine.py` 的
  `TestReleaseCancelsOpenTasks.test_release_also_drops_the_undelivered_dispatch`、
  `TestSeatLifecycle.test_release_of_an_empty_seat_says_nothing_was_released`、
  `TestOutboxDeliverySafety.test_wakeup_to_a_dead_session_is_dropped_not_retried_forever`。
- `TestCliWrongRoot.test_project_option_works_after_the_subcommand`。
- 測試總數 237 → 247。


---

## D34. 取消工單／ISSUE 的磁碟檔案層：SQLite 是唯一資料正本

**規格怎麼說**：`doc/spec-fbflow-v2-first-principles.md` 只要求「SQLite 正本」
＋ `fbflow_read` 回「本角色可見的正本快照與 version」（第 11 節），
**沒有**要求任何工單資料夾。舊規格（`spec/FBF ENGINE工作流.md` 第 70~80 行）
要求「提示詞內容不包含工作狀態，所有狀態都在文件中」並規定工單資料夾結構。

**為什麼必須改**：使用者裁決——「把工單輸出到文件夾這件事取消，
多一個版本多一個錯亂的機會，讓 SQLite 變成唯一的資料正本」。

檔案層是**正本的第二份投影**：每次狀態變動都要重寫、結案要搬資料夾，
兩份東西只要有一份沒同步（寫檔失敗、搬檔失敗、行程在兩者之間死掉），
角色就會照著**舊狀態**做事 → 交件被退、流程原地打轉。
實測（2026-11-24）：`工單/` 資料夾裡的 W-002／W-003／W-004 已經落後正本，
而角色讀的是檔案。

**怎麼改**：

1. **刪掉整個工單檔案層**（模組 `workfiles.py` 與它的寫檔／搬檔路徑），
   引擎不再產生任何 `工單/`、`ISSUE/` 資料夾。
2. **交件契約改由派工提示詞直接攜帶**：來源仍是 `workflow.stage_contract`／
   `issue_stage_contract`（**與守衛同一份定義**），渲染在 `prompts.contract_lines()`。
   規格第 7 節本來就要求「所有通知包含 task_id、工單 ID、讀取工具與本棒交件清單」。
3. **工單現況由角色自己查正本**：`fbflow_read(target_kind=work|issue)` 回傳
   `work`／`checks`／`results`／`solutions`／`handoff`，另外新增
   `contract`（這一棒要交的欄位）與 `last_rejection`（最近一次退件 + 引擎擋下的原因）。
4. **退件資訊不再靠檔案**：改由 `workflow.last_rejection()` 結構化提供，
   派工提示詞與 `fbflow_read` 共用同一份。

**取代的既有差異**：D17、D18 記的是「把契約搬進工單檔案」——
檔案層不存在了，兩條的**手段**失效，但**目的**（角色一定看得到交件契約）
由第 2、3 點接手。

**影響**：

- 專案目錄裡**不再**長出 `工單/`、`ISSUE/`。既有專案裡已經生成的資料夾
  是**殘留物**，不會被引擎再更新（也該清掉——那是刪資料，需人類授權）。
- 派工提示詞變長（多一段「現在這一棒」交件清單）——這是規格本來要求的。
- `fbflow_read` 的回應多了 `contract` 與 `last_rejection` 兩個欄位。

**驗證**：

- `tests/test_fbf_engine.py` 的 `TestDispatchCarriesContract`
  （契約進提示詞、提示詞不帶狀態、不指向檔案）。
- `tests/test_workflow_e2e.py` 的
  `test_full_path_to_closed_writes_no_work_files`、
  `test_dispatch_carries_skill_and_solutions_live_in_the_workbook`、
  `test_issue_path_to_closed`（全程不寫檔案）。
- `tests/test_mcp_server.py`（`fbflow_read` 回 `contract`／`last_rejection`）。

---

## D35. 回執逾時不再叫角色重做：停等人，不燒掉角色已經做完的工

**規格怎麼說**：第 11 節——「提交 `unverified` 後如何重查：timer 查 `pending`
與 `unverified`，直到回執到達或 10 分鐘截止；**逾時標 `awaiting_human`
並保存原 submission，不自動宣稱失敗**」。

**為什麼必須改**：舊實作到期後是「submission 標 `expired` → 作廢 task →
換新 task → 派一句『【回執未核對】退回補齊，請用新的 message_id 重交』」，
連續三次才停等人。

**那是純浪費時間，不是在工作**：角色已經把那一棒做完了，引擎只是**核不到證據**
（多半是平台端的證據視窗被截掉），就把它的工丟掉要它重來。
使用者回報的「【回執未核對】…退回補齊」正是這條路徑。

**怎麼改**：

1. 到期 → 工單／ISSUE 標 `awaiting_human=receipt_timeout`（`awaiting list` 看得到）。
2. **不重派、不叫角色重做**；原 submission 與原 task 都留著
   （task 留著開著 → 不會被「角色沒動靜」那條路收掉重派）。
3. 證據晚到 → **自動套用**（回執一核到就套用並解除停等）→ **角色不用再交一次**。
4. 人裁決分成兩種：`grant_more`（繼續等證據，**不動 state**）／
   `revise`（真的要重做 → 退回 `rework_design`）／`abort`（收掉）。

**影響**：

- 回證核不過時，流程會**停下來等人**（而不是自動把角色操練三遍）。
- 舊的「換新 task 重試」路徑（`receipt_retry`）已移除。
- `max_receipt_expires` 計數器保留（記錄到期次數、裁決後歸零），但不再用來決定重試。

**驗證**：

- `tests/test_fbf_engine.py` 的 `TestReceiptTimeoutParksWithoutBurningTheRole`
  （逾時停等人、不重派、task 留著、證據晚到自動套用、`grant_more`／`revise` 兩種處置）。

---

## D36. 退件說明改成**逐欄位**：哪個欄位、為什麼、標準、範例

**規格怎麼說**：第 5 節——硬拒絕要回「穩定缺口代碼、**缺哪個欄位**與可行下一步」；
第 7 節——payload 的欄位集合由第 5 節的交件契約決定。

**為什麼必須改**：舊實作退件只丟缺口代碼（`solution.field_missing`）
＋一句籠統的 hint（「有案子缺欄位；每案都要有 approach、cost、…」）。
角色讀不到上一輪對話，又不知道**是第幾案、哪一格**，→ 交出同樣的東西再被退
（live 實測：THINKER 回「引擎壞了，我不重交」）。

**怎麼改**：

1. `workflow.FIELD_STANDARDS`：每個欄位的**型別、規則、範例**（規則正本一份）。
2. `workflow.explain_form(stage, payload, issue=False)`：照**同一份契約**
   （`stage_contract`／`issue_stage_contract`）逐欄位檢查這一筆交件，
   回 `{code, field, problem, standard, example}`。它是**解說**，不是守衛——
   真正的判定仍在 `check_stage`。
3. 退件說明（`engine._rejection_note`）逐條唸出來：
   `欄位 solutions[1].cost：缺漏…／標準：…／範例：…`；
   決策紀錄的 `detail.gap_details` 留著同一份（可追溯）。
4. **表單以外的欄位是附加項**：引擎不檢查、也不會因為它們退件
   （派工提示詞與退件說明都明講這句）。

**影響**：

- 派工提示詞的「現在某一棒」多兩行（標準＋範例）——角色**交件前**就知道怎麼填。
- 退件提示詞變長，但每一行都是可執行的資訊（哪一格、為什麼、標準、範例）。
- 條件式必交欄位（`adjudicate` 的 `close_reason`／`rework_reason`／…、
  ISSUE `adjudicating` 的 `resolution`／`return_reason`）**只查當前該交的那組**，
  不會叫角色補一堆用不上的欄位。

**驗證**：

- `tests/test_fbf_engine.py` 的 `TestRejectionExplainsTheField`
  （指名欄位／原因／標準／範例／附加項不影響判定／型別不符的說明）。

---

## D37. 孤兒喚醒標成 failed 之後，不再走一次送出路徑

**規格怎麼說**：第 6 節——派送失敗要有上限、不得無限重試。

**為什麼必須改**：D32 加的「喚醒類 outbox 的收件人已不是任何席位 → 標 failed」
只擋在 `queued`／`unknown`／`sending` 三種狀態；標成 `failed` 之後，
`failed` 本身是**可重試**狀態 → 下一輪又走一次送出路徑 → 送不出去又變回
`unknown` → 每 30 秒敲一次宿主 CLI。

線上實測（2026-11-24）：outbox 3（一個死 handle 的喚醒）累積 40+ 次
`dispatch.verify unknown`；而且它每次都會去問平台「這筆送達了沒」。

**怎麼改**：`failed` 也納入孤兒判準 → 這筆就地停住，不再打擾平台
（仍然每輪被撿一次，但只是個 DB 更新，不碰平台）。

**影響**：死收件人的喚醒不再每 30 秒打一次平台。

**驗證**：`tests/test_fbf_engine.py` 的
`TestOutboxDeliverySafety.test_orphan_wakeup_stays_failed_and_stops_calling_the_host`。

---

## D38. 喚醒訊息帶上**交件契約**與**退件原因**（不再叫角色去讀已停更的工單檔）

**規格怎麼說**：第 5 節——交件契約由引擎決定；第 11 節——引擎要主動推一把，
不能只是巡檢時說一句。

**為什麼必須改**：live 實測（2026-11-24 12:44，專案「目錄拆產品圖2」）：
喚醒訊息寫的是「照工單檔案的『現在某一棒』交件」——但 D34 把工單／ISSUE 的
**磁碟檔案層**拿掉了，那份檔案**不再更新**。PLANNER 收到喚醒後去讀那份舊檔、
搞不清楚自己要交什麼，最後**什麼都沒交**；使用者看到的就是「引擎停了」。

**怎麼改**（`engine._wake_up_idle_roles()`）：

1. 喚醒訊息內嵌**這一棒的交件契約**：來源 `workflow.stage_contract`／
   `issue_stage_contract`（與守衛**同一份**定義），用 `prompts.contract_lines()`
   渲染——要交的欄位、標準、範例。
2. 喚醒訊息明講**現況從哪裡查**：`fbflow_status()` 拿 task_id、
   `fbflow_read(target_kind, target_id)` 讀正本快照。
3. 喚醒訊息帶上**上次為什麼被退、要怎麼改**（`workflow.last_rejection()`
   → `engine._rejection_note()`，逐欄位說明）。
4. **喚醒訊息不帶 task_id**（帶了會被回執核對當成假回執），所以退件說明裡
   「用上面那個 task_id」改成「task_id 用 `fbflow_status()` 查你的待辦」
   （`_rejection_note` 新增 `task_hint` 參數）。

**影響**：

- 喚醒訊息變長，但每一行都是可執行的資訊。
- 派工／重派訊息的退件說明**不變**（那裡本來就有 task_id）。

**驗證**：

- `tests/test_fbf_engine.py` 的
  `TestReceiptTimeoutParksWithoutBurningTheRole.test_wakeup_carries_the_contract_and_the_rejection_reason`
  （帶契約欄位／帶 `fbflow_read`／**不含**「工單檔案」／**不含** task_id）。

---

## D39. 後台網頁（唯讀儀表板）：即時看「誰在寫、哪個欄位改成什麼」

**規格怎麼說**：第 11 節——「人類 CLI 只提供 `init`、`requirement confirm`、
`engine status`、`engine tick --once`、`awaiting list`、`awaiting resolve`、
`project close`」。

**為什麼必須加**（使用者需求 2026-11-24）：引擎在跑、單子看起來停住時，
人只能靠讀終端畫面猜「是沒派工？角色沒回？還是退件了？」
「誰卡在哪一棒、剛剛哪個欄位被改成什麼」**只存在引擎的記憶體裡**，
人看不到 → 引擎變成黑箱。

**怎麼加**（`fbf_engine/dashboard.py` ＋ `fbf.py dashboard`）：

1. **純讀旁路**：只讀 SQLite 正本，**不寫正本、不拿租約、不打擾任何 session**。
   開一次頁面不讓引擎狀態有任何變化（有測試守著）。
2. **「誰在寫」要誠實**：
   - 開著的 `tasks` → 那一棒派給誰，誰就是正在寫的人；
   - 席位沒人認領（`roles.session_id` 為空）→ 顯示「席位無人認領」，
     **不假裝有人在寫**（那會讓人誤判卡在哪）；
   - 沒有開著的 task → 不顯示殘留的角色。
3. **「哪個欄位改成什麼」純讀衍生**（**不改引擎、不加資料表**）：
   - 退件 → `decisions.detail.gap_details`（引擎已算好的逐欄位差異：
     哪個欄位、標準、範例）直接帶上；
   - 套用 → `submissions.payload` 摊平成欄位 → 值；
     同一欄位前後兩次值不同 → 顯示「**舊值 → 新值**」。
   - 欄位標準沿用 `workflow.FIELD_STANDARDS`（同一份規則正本，不另寫一份）。
4. **視覺**：卡片進場動畫、進行中卡片有脈動側邊與光暈頭像、
   時間軸逐條滑入、舊值刪除線、新值綠色、SSE 即時推播（前端不輪詢）。
5. **安全**：**預設只綁 `127.0.0.1`**（頁面含工單內容與席位資訊）；
   要區網可看必須明確指定 `--host 0.0.0.0`。

**這是規格差異**：第 11 節的命令清單被多了一個 `dashboard`。
**為什麼可以**：它是**唯讀的旁路**，不是新的控制面——
不新增任何寫入／裁決能力，第 11 節要防的（session 透過 CLI 取得控制權）沒變。
**不改 `engine.py`** → `ENGINE_VERSION` 不必 bump（協調器行為完全沒變）。

**影響**：

- 多一個模組 `fbf_engine/dashboard.py`（純標準函式庫，無第三方相依）。
- 多一個 CLI 命令 `fbf.py dashboard`（唯讀）。
- 引擎與正本**零變動**——不需要重載常駐協調器。

**驗證**：

- `tests/test_dashboard.py`（10 項）：唯讀不變狀態／誰在寫／
  席位無人認領要誠實／套用帶新值／同欄位改動帶前後值／
  退件帶逐欄位說明／頁面與 API 可開／排序鍵不炸／不是專案要報錯。

---

## D40. 專案層級結案檢視（`project_review`）：**結案 ≠ milestones**

**規格怎麼說**：第 8 節把「專案結案」寫在里程碑那一段的最後一句：
「專案結案須雙向查核：每項已確認需求有結案工單與通過證據；每項結案工單能追到已確認需求；
**最後由人類確認**。」第 11 節的工具表只有 8 個工具，沒有任何通道能讓引擎**主動**觸發結案判定。

**為什麼必須改**（使用者澄清 2026-11-24）：

> 「結案跟 milestones 是兩回事。milestones 是用來防止任務施工流程很長、在過程中偏移方向。」

- **milestones＝分段**（防止長流程偏移方向）；**結案＝專案層級的目標達成判定**。兩件事。
- 舊路徑把結案綁在里程碑上 → 專案**一個里程碑都沒有**時，結案永遠不觸發。
  （實測：活躍專案 `目錄拆產品圖2` 的 `milestones` 表是空的，四張單卻全部 closed。）

**怎麼改**（`fbf_engine/workflow.py` ＋ `engine.py` ＋ `mcp_server.py` ＋ `store.py`）：

1. **新階段** `STAGE_PROJECT_REVIEW = "project_review"`（**task-only**：不掛任何工單，
   跟里程碑無關）＋新常數 `PR_COMPLETE`／`PR_ADD_WORK`／`PR_AWAIT_HUMAN`
   ＋狀態 `PR_REVIEWING`／`PR_CLOSED`／`PR_AWAITING`／`PR_REOPENED`。
2. **觸發條件**（全部成立才派）：至少一張工單、**所有工單都 `closed`**、
   沒有任何開著的 task、沒有待人處理的單、專案尚未結案、
   **milestones 沒有 `reviewing`**（段末對照優先，順序不可反）。
   **完全不看 `milestones` 表有沒有資料**。
3. **一次派工、一個回報**（使用者裁決：復盤與結案判定同一棒做完）：
   新增第 10 個 MCP 工具 `fbflow_report_project_review(task_id, expected_version,
   action, reason, new_works, improvements)`（`for_roles=["PLANNER"]`）。
4. **動作**（跟里程碑檢視同一套三選一）：
   - `complete` → 引擎**自動跑雙向追溯**（第 8 節，與人類 `project close` **共用同一個
     `_traceability_check()`**）→ **通過才標專案結案**；不通過回 `traceability.incomplete`
     （**不許假結案**），PLANNER 改用 `add_work` 補。
   - `add_work` → 針對未完成的部分開新工單 → `state=reopened`，
     新工單完成後**再觸發一輪**檢視（version + 1）。
   - `await_human` → `state=awaiting`。
5. **四道核對**（跟里程碑檢視同一套）：stage 必須是 `project_review`、task 必須還開著、
   必須是受派者、`expected_version` 必須等於正本版本；角色限 PLANNER。
6. **派工提示詞**帶 `task_id`（回執核對靠它）、`expected_version`，
   加上三份摘要：**任務目標**（已確認需求＋成功判準）、**產出**（各單 verdict 與
   required check 的 PASS 數）、**退件紀錄**（復盤依據）。

**與規格的偏離（要寫在這裡）**：第 8 節說「**最後由人類確認**」，
本實作是「**PLANNER 判定達成 → 引擎自動追溯 → 追溯通過就標結案**」，
**人類仍可覆核**（`fbf.py project close` 照舊；人也可在 `await_human` 分支接手）。
**為什麼**：使用者裁決「PLANNER 判定達成就標專案結案」——否則結案還要再排一個人類回合，
而 §8 的雙向追溯已經是客觀判定條件。人類覆核路徑沒有被拿掉。

**影響**：工具數 9 → 10；多兩張表（`project_reviews`、`engine_improvements`）；
`tasks` 多一欄 `project_review_id`；`ENGINE_VERSION` `20261124h` → `20261124i`。

---

## D41. **每一次退件都留 LOG** ＋ **結案復盤（引擎改善建議）**

**規格怎麼說**：第 5 節要求硬拒絕回傳「穩定缺口代碼、缺哪個欄位與可行下一步」；
第 8 節沒有要求「留退件紀錄」，也沒有要求「結案後復盤」。

**為什麼必須加**（使用者規則 2026-11-24）：

> 「引擎每一次退件都要留下 LOG，內容必備：退件單據的完整副本、退件原因、
> 為了哪個欄位退件、退的是誰的件。」＋「每次結案後依退件紀錄做復盤，
> 提出引擎改善建議。」

**怎麼改**：

1. **新表 `rejection_log`**：`target_kind, target_id, submission_id, stage, session_id,
   role, short_name, gaps, fields, reason, payload, target_snapshot, details, created_at`。
   由 `engine._mark_submission()` 在 `status=rejected` 時**自動**寫（兩個守衛退件點都經過它）。
   - **完整副本** → `payload`（被退的那次交件內容）＋ `target_snapshot`（單據當下的整列）
   - **退件原因** → `reason`（缺口代碼的人可讀說明）＋ `gaps`（原始代碼）
   - **為了哪個欄位** → `fields`（逐欄位解說裡的欄位名）
   - **退的是誰的件** → `session_id` ＋ `role` ＋ `short_name`
   通過的交件**不產生**紀錄。
2. **結案復盤**：**跟結案判定同一棒**（使用者裁決），回報時多交 `improvements`
   （每筆 `{target, suggestion, reason}`）。
   寫進新表 **`engine_improvements`**；後台網頁顯示；CLI `fbf.py review improvements` 可讀。
3. **CLI 新增 `review` 子命令群**（唯讀）：`review improvements`、`review rejections`。

**影響**：多兩張表、一組唯讀 CLI 命令、儀表板多兩個區塊。
`ENGINE_VERSION` 同 D40 一併 bump 到 `20261124i`。

---

## D42. 逾時收單的計時基準修正 ＋ 結案檢視單被收掉會重新派

**規格怎麼說**：第 8 節要求「卡死會停」（角色不回應 → 引擎收掉那一棒並重派）。

**為什麼必須改**（2026-11-24 線上實測發現）：

專案結案檢視派出去 1 分鐘後就被當「角色失聯」收掉：

```
journal 550  task.stalled  {"role":"PLANNER","idle_minutes":162}
```

原因是逾時偵測的計時基準只有「**這個角色最近一次交件**」：
PLANNER 上一棒交完後閒置 162 分鐘 → 剛派出去的檢視單**建立才 1 分鐘**，
卻因為「角色很久沒交件」被收掉。而且檢視單**沒有 `work_id`／`issue_id`**，
逾時路徑不會補一張新單 → **這一輪的結案判定永遠卡住**。

**怎麼改**（`fbf_engine/engine.py`）：

1. **計時基準取「角色最後一次交件」與「這一棒建立時間」的較晚者**：
   排隊中的後面幾棒本來就不該被連環收掉（這是原設計的意圖），
   剛派出來的一棒也一樣——它至少要有 `ROLE_STALL_SECONDS` 的回應時間。
2. **結案檢視單被收掉 → 重新派一輪**（比照里程碑檢視的路徑：
   「state=reviewing 但沒有開著的檢視單」→ 重新派，version + 1）。
   否則逾時收單＝結案判定卡死。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261124i` → `20261124j`。
新增 2 項測試（`tests/test_project_review.py`）。

---

## D43. 「MCP 根目錄不記任何專案」補上**三道閘門**（同一個問題第二次復發）

**規格怎麼說**：第 4 節、第 11 節——安裝 MCP 只是把引擎的入口放進設定，
跟任何專案無關。**MCP 根目錄裡沒有任何跟專案有關的東西**。

**為什麼必須改**（2026-11-25 線上發現）：

引擎的安裝目錄底下又出現了一個 `fbf_engine.db`。它讓三個既有測試紅掉
（`test_mcp_root_cannot_hold_a_project`／
`test_unbound_project_is_refused`／
`test_session_cannot_point_at_arbitrary_path`），
因為 **MCP 端的 `resolve_project` 會用「啟動目錄有沒有正本檔」當判準**：
安裝目錄裡有了正本 → MCP 伺服器就把**引擎的安裝目錄**認成一個專案。

**這是同一個問題第二次復發**：D 系列的舊條目已經清掉過一次誤建的
`fbf_engine.db`，但當年只擋了 **CLI 層**（`_project_root`／`init`／`join`），
漏掉下面兩層 → 只要有人再在引擎目錄裡跑一次會開正本的指令，就會復發。

**怎麼改**（三道閘門，判定來源只有一個）：

1. **`fbf_engine/paths.py`：新增 `is_under_mcp_root(path)`**
   —— 判斷「這個路徑**在安裝目錄之內**」：**含根目錄本身與所有子目錄**
   （使用者裁決：「未來也不存放加入的專案，所有資料都跑在專案自己的資料夾」）。
   兩邊都取 `realpath` 再比（macOS 的 `/tmp` 其實是 `/private/tmp` 的 symlink，
   不解析就比不相等）；比較用 `root + os.sep` 起頭，
   才不會把 `/引擎bc` 誤判成 `/引擎/bc` 的子目錄。
2. **`fbf_engine/store.py`：`connect()` 拒絕安裝目錄**（新例外 `McpRootProject`）
   —— **最後一道閘門**：正本絕不建立在安裝目錄（含其子目錄）。
   連檔案都不會被建立。
3. **`fbf_engine/mcp_server.py`：`resolve_project()` 兩條路徑都排除安裝目錄**
   （`FBF_PROJECT_ROOT` 與啟動目錄），`coordinator_for()` 也不替它開協調器。
4. **`fbf.py`**：三處 `== MCP_ROOT` 字串比對改用 `paths.is_under_mcp_root()`（單一來源）。

**資料落點盤點**（確認「所有資料都跑在專案自己的資料夾」）：
正本 `fbf_engine.db`、`opencode.json`、`.mcp.json`、憑證 `.fbf/credentials.json`、
派工日誌 `inbox/.opencode/` —— **全部寫在專案根**；
安裝目錄只放引擎的程式與規格，不放任何專案資料。

**驗證**：
- `tests/test_mcp_root_guard.py`：**11 項新測試**（守門第 1～3 道閘門；
  前幾項把 `paths.mcp_root()` 指到暫存目錄去測，**不污染真實安裝目錄**）。
  含「`join` 進安裝目錄底下要回 `project.root-is-mcp`」與
  「安裝目錄整棵樹都不該有正本檔」兩項。
- **突變測試**：把 `is_under_mcp_root()` 短路成恆 False → **7 項變紅**
  （證明這些測試真的有守門作用，不是永遠綠）。
- 實測：故意在安裝目錄放一份正本 → MCP 伺服器**仍然不認**它
  （`resolve_project` 回 `G-PROJECT-UNRESOLVED`）。
- 全套測試 **325 項全綠**（原 294 項 ＋ 復盤修正 20 項 ＋ 本條 11 項）。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261124j` → `20261125a`。

---

## D44. 多了一個 MCP 工具：`fbflow_project_join`（新專案自己加入引擎）

**規格怎麼說**：第 11 節的工具表列了 8 個工具（實作到 10 個），
「專案加入 MCP」是**人類 CLI 的事**（`fbf.py join`）：
`FBF_PROJECT_ROOT` 由**該專案自己的 `opencode.json`** 設定，
session 選不了專案（規格第 11 節「專案是 host 綁定的，session 選不了」）。

**為什麼必須改**：規格沒有「**還沒加入的專案怎麼開始**」這條路。
新專案的 session 開起來後，第一個工具呼叫就回 `G-PROJECT-UNRESOLVED`
（「這個 MCP 連線沒有綁任何專案」），而錯訊息只說不行、不說怎麼做 →
**要嘛人去終端機跑 `join`，要嘛自己改設定檔寫 `FBF_PROJECT_ROOT`**。
「加入」變成一件要人來救的事。

**怎麼改**：

1. **新工具 `fbflow_project_join`**：冪等；**只能加入目前工作目錄或它的子目錄**
   （session 宣告的是「我現在就在這個專案裡工作」）；引擎的安裝目錄仍拒絕
   （`project.root-is-mcp`，D43 的三道閘門不變）。
   做四件事：建正本、建 P1／T1／W1 席位、寫專案層 `opencode.json` 與
   `.mcp.json`（帶 `FBF_PROJECT_ROOT`）、把**這個 session** 綁到該專案。
2. **CLI 與 MCP 同一份實作**：新模組 `fbf_engine/project.py` 的 `join_project()`
   是唯一實作，`fbf.py join` 與 `fbflow_project_join` 都呼叫它。
3. **session→專案的綁定**記在全域狀態檔（家目錄的 `.fbflow`），
   **不放引擎安裝目錄**（那裡整棵樹都不放專案資料，D43）。
   `resolve_project()` 優先序變成：**環境變數 → session 綁定 → 啟動目錄**。
   綁定按 session 分開，且**重啟後仍在**（設計要求重啟不丟狀態）。
4. **錯訊息指路**：還沒綁專案時，錯誤訊息直接說「呼叫 `fbflow_project_join`」；
   `initialize` 的說明把加入放在第一步。
5. **引擎自動帶路**：派工提示詞（session／grill／decompose）**自帶規則正本的路徑**
   （`SKILL.md` 與 `spec/FBF ENGINE工作流.md`）——
   session 不必再去翻引擎原始碼才知道流程怎麼走。

**為什麼不牴觸「session 選不了專案」**：那條規則擋的是「**在參數裡報一個
別的專案**」（session 拿別人的正本來寫）。`fbflow_project_join` 寫的是
**自己的目錄**，而且不改任何既有工單、不越權到別的專案。
`fbflow_read`／`fbflow_report_work` 依然不接受專案參數。

**驗證**：
- `tests/test_project_join.py`：**14 項新測試**（建正本／席位／設定檔、
  冪等、兩個護欄、綁定按 session 分開、重啟後仍在、未綁時訊息指路、
  CLI 與 MCP 共用一份邏輯）。測試把全域狀態檔指到暫存目錄，不碰真的。
- 兩處工具數守門測試從 10 改 11。
- 實測（走真的 stdio）：`initialize` → `fbflow_project_join` → `fbflow_status`
  全綠；專案目錄生出 `fbf_engine.db`／`opencode.json`／`.mcp.json`，
  綁定檔記住 session。
- 全套測試 **339 項全綠**（原 337 項 ＋ 本條 14 項 － 2 項工具數改寫）。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261125a` → `20261125b`。

---

## D45. 多了一個 MCP 工具：`fbflow_work_supersede`（需求變了 → 開新工單）

**規格怎麼說**：規格第 1～10 步的流程裡，**沒有「需求在工單發出之後又變了」
這條路**。既有紅線只說「需求的 `success_criterion` 不可由 PLANNER 改」，
但**需求改了怎麼往下走**沒有定義；工單一旦發出，規格也只有「退回 → 重工」
這條支線（要改的是做法，不是已發出的工單本身）。

**為什麼必須改**：使用者裁決（2026-11-25）——
「工單發出後 USER 有需求修改，**不要改已發出工單**（太麻煩），
而是**按照新需求增加新工單**」。
規格沒有這條路，PLANNER 要嘛硬改已發出的工單（版本、退件、重工、交接全重來），
要嘛把需求悄悄改掉（牴觸紅線）。

**怎麼改**：

1. **新工具 `fbflow_work_supersede(work_id, replacement_work_ids, reason)`**
   （只有 PLANNER 能叫，要帶 `session_uuid`）：
   標記舊工單被哪些新單取代、取消它開著的 task、之後不再派工、交件被擋
   （回 `WORK-SUPERSEDED`）。**舊工單的內容、狀態、版本號都不動。**
2. **需求層的取代關係**：`requirements.superseded_by` ＋
   `fbf.py requirement confirm --supersedes R-001`（人宣告，可重複）。
   已確認需求**不可修改**——新舊都留著。
3. **結案追溯認取代**：被取代的需求不再要求有結案工單；
   但**它底下的工單必須也標成已取代**，否則舊單還會被派工做白工
   （引擎擋下來並指名是哪幾張單：`works_of_superseded_requirement`）。
4. **派工、巡檢、驗收關卡、沒人接手**四處都排除已被取代的工單。
5. **看得見**：`fbflow_status` 多帶 `superseded_works`（被誰取代、為什麼）；
   它們不再出現在 `open_works`。

**為什麼不改狀態機**：本來想加第 11 個狀態 `superseded`，
但那會動**十狀態契約**（spec 明列的狀態與轉移），
而使用者的裁決是「**不要改已發出工單**」——
動狀態就是改工單。改成「旗標 + 停工 + 不再派工 + 追溯認帳」，
**舊工單的原狀完整保留**，要查歷史的人看得到它當初是怎樣的。

**驗證**：
- `tests/test_supersede.py`：**14 項新測試**（內容與狀態不動、task 被取消、
  不再派工、交件被擋、四道護欄、需求取代關係、追溯行為、狀態看得見）。
- 兩處工具數守門測試 11 → 12。
- 全套測試 **353 項全綠**（原 339 項 ＋ 本條 14 項）。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261125b` → `20261125c`。

---

## D46. 引擎主動叫閒置的 session 收合上下文（`/compact`）

**規格怎麼說**：規格第 1～10 步只描述「單據狀態決定現在該誰做」與喚醒
（派了沒人回就再推一把）。**沒有任何一條**講「session 閒著時把對話收合」——
上下文是 agent 自己的事，規格不管。

**為什麼必須改**：使用者裁決（2026-11-25）——
「session 沒有工作可以做、呆滯的時候，離上一次 compact 超過半小時，
就讓引擎發出提示詞，叫 session compact」。
沒有這條，閒置的 session 對話會一直脹，等真的接上新工作時上下文已經塞滿。

**怎麼改**：

1. **新模組 `fbf_engine/compact.py`**：
   - `inspect_session()`——查一個 session「有沒有對話紀錄」與「上一次 compact 的時間」。
     - **Claude Code**：transcript（`~/.claude/projects/*/<session>.jsonl`）裡
       `isCompactSummary: true` 的最後一筆。
     - **OpenCode**：session 訊息裡 `type == "compaction"` 的最後一筆。
     - 其他宿主 → 查不到就回 `None`（**不猜**）。
   - `record()`／`last_recorded()`——正本裡的收合紀錄（`session_compacts` 表）。
   - `prompt_text()`——提示詞，**第一行就是收合指令**（預設 `/compact`）。
2. **觸發點**：常駐協調器的 `tick()`（派工**之後**，送出 outbox **之前**）。
   四道條件缺一不可（見 `docs/decisions.md` 附則 19）。
   其中「沒有工作可以做」是**看單據狀態**判定（使用者裁決），不是看任務數。
3. **閒置落定期 10 分鐘**——避免「MCP 一派單，session 就去 compact」。
4. **獨立錨點**（`CP…`）——帶真 task_id 會被回執核對當成已交件 → 假回執。
   與喚醒同一套做法。
5. **看得到**：`fbflow_status` 與 `fbf.py engine status` 都帶 compact 紀錄。

**為什麼不改十狀態契約**：這是**引擎主動提醒**，不是流程狀態——
不新增工單狀態、不動 WORK_STATES／WORK_TRANSITIONS。

**驗證**：
- `tests/test_compact_nudge.py`：**16 項新測試**（閒置才叫、有 task 不叫、
  等這個角色的單算有事做、落定期、距上次 compact 的兩側、
  叫過不重複、有對話紀錄才叫、錨點不是真 task_id、tick 整合、模組本身）。
- **真實 transcript 實測**：拿本機一個真的 Claude Code session 跑
  `compact.inspect_session()` → 正確讀出最後一次 compact 的時間
  （`2026-11-23T14:43:22Z`）與 `has_history=True`。
- 全套測試 **369 項全綠**（原 353 項 ＋ 本條 16 項）。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261125c` → `20261125d`。

---

## D47. 收合方式可選：壓縮（預設）或清空對話；**不做開新 session**

**規格怎麼說**：規格只說「閒置時叫 session 收合上下文」，**沒有說**用哪一種收合——
壓縮成摘要，還是把對話整個清掉。規格第 1～10 步完全不碰上下文。

**為什麼必須改**：使用者追問「Claude Code 的 `/clear` 是什麼作用」，
接著裁決：「**可以 RESET 就 RESET，不行就 COMPACT，不要 NEW**」，
並說明理由：「不要 new，我怕 new 把我給個 session 設定好的模型跑掉了」。
所以收合方式必須**可選**，而且**必須沒有 new 這一條路**。

**怎麼改**：

1. `compact.MODES = ("reset", "compact")`、`DEFAULT_MODE = "reset"`——
   專案層設定 `compact_mode`（寫在正本的 `settings` 表）。
   **優先序是「能 reset 就 reset，不行就 compact」**，所以預設是 reset。
2. `compact.AGENT_COMMANDS`——各宿主的指令對照（照官方文件核對）：
   - Claude Code：`/compact`、`/clear`。
   - OpenCode：官方常用指令裡**沒有** `/clear` → reset 在 OpenCode **退化成 `/compact`**，
     並在提示詞裡寫出這個退化。
3. `compact.command_for()`／`compact.prompt_text()`——依模式決定指令與提示詞。
   **退化時（OpenCode）提示詞要用「壓縮」的說法**，不能還叫它「清空對話」——
   說法要跟它實際該做的動作一致。
4. CLI：`fbf.py compact mode --mode reset|compact`、`fbf.py compact status`。

**為什麼不做 new**：`/new` 會用預設值重新開始——
使用者配給那個 session 的**模型、權限、工具設定全部不見**。
`/clear` 清空對話但**保留 session 本身**，設定不會掉。要換模型請另外用 session 設定。

**「`/clear` 會不會讓 session id 變？」——這套架構下不會**（使用者一度以此否決 reset，
查證後修正）：席位綁在**宿主終端 handle**（`term_…`），不是「對話 id」；
引擎認證用的專屬 UUID 也是依這個 handle 存 → `/clear` 不會動到它們，
席位不會變成孤兒。會換掉的只有 Claude 的**對話 UUID**（引擎只拿它讀 transcript，
**沒有拿它綁席位**）。
因此 **reset 時引擎不釋放席位**（釋放＝換一個 session 接手＝使用者不要的那條路），
提示詞也**不能**寫「UUID 跟著對話一起沒了」——那是不實的，會害 agent 白跑一趟。

**不做的**：不新增 MCP 工具（這是專案層設定，不是流程動作）；
不在沒有對應指令時假裝有；不提供任何「換 session」的模式。

**驗證**：`tests/test_compact_nudge.py` 涵蓋模式切換、指令對照、
OpenCode 退化路徑與退化後的措辭、reset 提示詞不宣稱 UUID 消失、**reset 不釋放席位**、
CLI 那條路（`compact status`／`compact mode`）。全套測試 **378 項全綠**。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261125d` → `20261125f`。

---

## D48. 「逾時」要分型：只有真的沒動靜才催；送進 session 的只有提示詞

**規格怎麼說**：規格第 6～7 步只說「角色不回應 → 引擎收掉重派」與
「派工提示詞要帶這一棒要交的欄位」。**沒有說**「怎麼算角色沒回應」，
也**沒有說**提示詞該帶多少。

**為什麼必須改**（使用者裁決 2026-11-25，實測一個批次處理專案）：
那個專案的 WORKER 跑 長時間批次工作，被引擎判了 **15 次逾時**並重派。
查證後真相是三件事疊在一起：

1. **模型端慢**：每一個被判逾時的當下，transcript 最後一筆都是
   `api-request`（**模型請求已送出、還沒回來**），不是工具執行。
   `api-request → assistant` 的間隔常 50～134 秒，最長 304 秒；
   全程 64 段 ≥45 秒的空檔合計 178 分鐘。
2. **模型端直接回錯**：`API Error: 422 NVIDIA: input rejected by content
   safety screening` ×4（15:47～15:55），正好夾在兩次逾時之間。
3. **context 被壓縮** 5 次（compact 後要重建上下文）——那幾十秒看起來像沒動靜。

使用者裁決：**「逾時也有可能是模型的網路問題」**，
以及 **「要 MCP 去催他，應該是要 SESSION 已經停滯的狀態——
沒有在對話、沒有在呼叫工具、什麼都沒有」**、
**「不要把任何文件送進 SESSION，只有提示詞可以送進 SESSION，
所有的工作狀態都留在磁碟上」**。

**怎麼改**：

1. **新模組 `fbf_engine/hostact.py`**——「宿主活動判型」：
   - 讀 transcript **尾端**（不整份讀：實測有 73 MB 的檔案），
     判成四種型態：`waiting_model`（在等模型）／`running_tool`（在跑工具）／
     `compacting`（剛被壓縮）／`idle`（回合已結束、什麼都沒在動）。
   - `classify()` 是**純函式**（好測試）；`is_alive()` 決定「還活著嗎」。
   - transcript 路徑定位（handle → UUID → 檔名）搬進來，
     `compact.py` 改用它（避免兩份實作）。
2. **喚醒（催）與逾時收掉都先判型**（`engine._wake_up_idle_roles`／
   `_expire_stalled_tasks`）：
   - **活著 → 不催、不收**（插訊息會打斷它正在做的事）。
   - **idle → 照舊**（先喚醒、逾時才收掉重派）。
   - **查不到宿主紀錄 → 門檻加倍**（保守：寧可晚點催，也不要誤殺）。
   - **計時基準**取「正本交件時間」與「宿主最後活動時間」的**較晚者**
     ——agent 一直有動作卻還沒交件時，正本時間很舊但它**沒有卡住**。
   - 模型端卡超過 3 小時 → 記 `health.model_stalled` 健康事件，
     **但不收掉 task**（不是 agent 的錯）。
3. **提示詞瘦身**：派工／喚醒／角色私有提示詞的交件契約改用
   `prompts.contract_lines(contract, brief=True)`——
   **保留欄位名、型別與短規則**（實測 agent 就是因為沒被告知
   「solutions 至少 2 案」才只交 1 案被退），
   **範例與長說明移到磁碟**（`fbflow_read` 的 `contract` → `field_specs`）。
   派工 payload 實測 1,843 → 1,332 字（-28%）；方法精神壓成一行＋指路 SKILL。
4. **同一個 session 這一趟只送一則**（`_flush_outbox`）：
   實測引擎在 90 秒內把 4 張重派工單一起插進正在跑批次的對話。
   其餘的延到下一趟（outbox 不丟）。

**為什麼不做「送出時合併成一則」**：那要改回執核對的粒度
（每筆 outbox 各自核對送達）。改用「這一趟只送一則、其餘延後」——
效果一樣（不會一次塞多張），但每一筆的送達與回執仍然各自獨立。

**驗證**：
- `tests/test_host_activity.py`（14 項）：型態判斷、活著不催不收、
  idle 照舊、unknown 門檻加倍、模型端卡住只記事件不收 task。
- `tests/test_prompt_thin.py`（5 項）：提示詞不含範例長文、保留關鍵規則、
  指路 contract、體積上限、同一 session 這一趟只一則。
- 全套測試 **397 項全綠**。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261125f` → `20261125g`。

---

## D49. 派工發「本輪 message_id」、design 棒事前講清規則、復盤依據照抄退件紀錄

**規格怎麼說**：規格第 5、7 節說「硬拒絕要回穩定缺口代碼、缺哪個欄位與可行下一步」，
第 7 節說「所有通知包含 task_id、工單 ID、讀取工具與本棒交件清單」。
**沒有說** message_id 該由誰產生，也**沒有說**提示詞要帶多少規則。

**為什麼必須改**（實測 2026-11-25一個批次處理專案，3 次退件）：

1. **`receipt.message_reused`**：agent 重複用了上一輪的 message_id 被退件。
   規則明明寫在提示詞裡（「每次交件都要新的」）→ **是它沒有「新的 id」的來源**，
   只能自己編，編錯就重複。
2. **`solutions.count`**：THINKER 在 design 棒只交 1 案被退件。
   退件訊息有說「至少要 2 案」，但**事前沒講** → 浪費一輪。
3. **復盤建議失準**：結案時 PLANNER 提的 3 條引擎改善建議裡，
   有 2 條方向不對、1 條把 `design` 階段記成 `acceptance_design`。
   根因：復盤的依據（退件紀錄）只印了一行摘要，**沒有編號、沒有欄位拆解**，
   PLANNER 憑印象寫就會記錯。

**怎麼改**：

1. **派工與喚醒由引擎發「本輪 message_id」**（`platform.dispatch_message_id()`）：
   值由 `task_id ＋ expected_version ＋ task 建立時間` 決定 →
   同一棒重送是同一個（同一輪），**退件重交（版本 +1）就是新的**。
   提示詞寫成 `message_id: msg-…`，並說明「**照抄上面那個**，不要自己編、
   不可沿用上一輪的」。
   - **它是雜湊，不含真的 task_id** → 不會造成假回執（喚醒訊息也帶它）。
   - **不影響回執核對**：`receipts.verify_opencode` 的註解明講
     「關聯鍵是 task_id，不是 agent 自報的 message_id」——
     agent 本來就看不到平台給訊息編的 id，它自報的必然是編的。
   - **去重守衛照留**：同一個 id 用在**別的**提交上 → 照樣被
     `receipt.message_reused` 擋下（驗證在 `_verify_receipt()` 層）。
2. **`WORK_STATES[DESIGN]` 補 `required_note`**：「**solutions 至少兩案**
   （兩案要有實質差異）」＋原來的三句話原則（合併成一條；
   原本那條會被 dict 重複鍵蓋掉，實作時要小心）。
   重工設計那一關本來就有這句 → 現在第一輪也有。
3. **結案復盤的退件紀錄改成逐欄結構化並編號**：
   `退件 #N｜階段：**design（解法設計中）**｜工單：W-007｜缺口代碼：solutions.count
   ｜缺哪個欄位：solutions｜交件：S-000011｜退件者：THINKER/T1` ＋原因一行，
   並明講「引用退件時請寫『退件 #N』，**並照抄它的階段**」。

**驗證**：
- `tests/test_prompt_thin.py`（13 項）：派工帶 nonce、nonce 每輪不同、
  nonce 不洩漏 task id、照抄 nonce 交件被接受、同一 nonce 用在別的提交仍被擋、
  design 提示詞含「至少兩案」、提示詞體積。
- `tests/test_project_review.py`（25 項）：退件紀錄含編號、階段全名、
  缺口代碼、交件編號與「照抄階段」的指示。
- 全套測試 **406 項全綠**。

**影響**：引擎行為改變 → `ENGINE_VERSION` `20261125g` → `20261125h`。

---

## D50. 清掉套件裡沒人用的東西；本機索引不隨包散布

**背景**：使用者要求清掉專案根目錄中不必要的東西（`spec/` 不動）。
問題是「能不能刪」不能靠感覺決定——**刪錯就是毀掉別人接手的依據**。

**判定方法**：先用 CodeGraph 索引查引用關係，再用文字搜尋補查
（索引看不到純文字檔的引用，例如 JSON 與 shell 腳本）。

**結果**（依據：索引查詢 ＋ 全樹 grep ＋ 測試結構要求）：

| 對象 | 判定 | 依據 |
|---|---|---|
| `__pycache__/`、`.pytest_cache/`、`.socktest/` | **刪** | 執行期產物；`.gitignore` 已排除 |
| `interfaces.json` | **刪** | 索引與 grep 都查無引用；內容已被取代（現行來源是 `fbf.py contract` ＋ `README.md` §3），且它停在 `rules_version: r1` |
| `install_agent_stack.sh` | **刪** | 索引查無引用；它裝的 pstack／TokenEconomizer 早已就位，剩下的是本機環境設定而不是套件的一部分 |
| `doc/` | **保留** | `tests/test_package_hygiene.py` 明定 `doc/` 只能有那兩個檔——是套件的強制結構 |
| `research/` | **保留** | 同上：測試要求 `research/` 必須存在且有 README |
| `spec/` | **保留** | 使用者明令不動（也是規格正本） |

**新增**：
- `.gitignore` 加 `.codegraph/` 與 `.pytest_cache/`。
- `tests/test_package_hygiene.py` 的 `SKIP_DIRS` 加 `.codegraph`。
- 兩項新守門測試：`.codegraph/` 必須被 `.gitignore` 排除；
  跳過清單**真的**有擋（放探針文字檔進 `__pycache__/`，確認掃不到——
  只列清單不驗行為，等於沒守）。

**影響**：套件檔案減少 7 項，測試 **406 → 408 項全綠**。
`ENGINE_VERSION` `20261125h` → `20261125i`。

---

## D51. 工單大小要看**失敗成本**：原則上單張不超過 30 分鐘（判斷依據，不是硬門檻）

**問題**（使用者 2026-11-26 實測回報）：一份 **900 多頁 PDF** 的工作被包成
**一張工單**，跑了一兩個小時。「**產出不如所料時，那一兩個小時就整筆白費**」。

**量測（實測證據見 `research/2026-11-26-work-size-cost.md`）**：
對齊 FBF 正本的 `submissions` 表與 Claude Code transcript 的 `usage`：

| 工單 | 內容 | 施工時間 | token 合計 |
|---|---|---|---|
| W-001 | 12 頁試點 | 15.1 分 | 12.1M |
| W-003 | 6 份型錄 | 49.8 分 | 86.4M |
| W-004 | 172 頁 | 121.8 分 | 134.3M |
| **W-008** | **988 頁** | **181.9 分** | **161.3M**（佔全案 **81.9%**） |

988 頁那張的量約是 12 頁試點的 **13 倍**，但**工單數只差 1 張**——
量級落差完全沒反映在拆解上。

**決定（使用者裁決 2026-11-26）**：
- **不設強制門檻**（引擎不擋單）——由 **PLANNER 與 THINKER 兩關判斷**。
- **原則上單張工單不超過 30 分鐘的施工時間**。
- **不設 TOKEN 門檻**；token 只作為判斷時的參考量級。
- **不給換算公式**（如「1 頁 0.15 分鐘」）——公式會被無腦套用，
  不同專案的頁數、複雜度、模型差異太大。估算靠**同型態工單的實績**與
  「**做壞了能不能承受重做一次**」。

**落地**：
- `SKILL.md` 分解維度：加「工單大小」段（原則、理由、實測數字、拆不動怎麼辦）。
- `spec/FBF ENGINE工作流.md`：第 1 步（分解）與第 2 步（解法設計）同步。
- `fbf_engine/workflow.py`：`DESIGN` 與 `REWORK_DESIGN` 的 `required_note`
  加施工時間估算要求。
- `fbf_engine/prompts.py`：分解棒提示詞帶規則＋實測數字（**分解棒跟 design 棒
  是兩個不同的提示詞，兩邊都要帶**）。
- `tests/test_work_size.py`（8 項）：守「兩份正本都有」「兩個關都看得到」
  「提示詞帶得到」，並**明確守住「沒有硬門檻」**（`works` 表不得有耗時欄位）。

**副作用**：派工提示詞因此變長，**觸發了既有的提示詞瘦身守門**
（`tests/test_prompt_thin.py`，1,500 字上限）→ 把 `required_note` 精簡到
1,488 字。**這是守門在做事，不是它在礙事**——沒有它，提示詞會無限制膨脹。

---

## D52. 工作指示（WI）：跨工單的經驗庫

**問題**（使用者 2026-11-26）：一張 3 小時的工作拆成 6 張半小時的工單，
**內容幾乎一樣**——「**前面工單遇到的已經解決的問題的經驗，
怎麼累積到後面工單使用**」？

**現況的缺口**：`handoffs` 表**按 `work_id` 存**，每張工單各自一份，
**沒有任何跨工單的查詢路徑**。拆成六張單，經驗就斷在第一張。

**決定（使用者裁決 2026-11-26）**：
- **誰記**：PLANNER 在**結案時**記（`action=close` 隨 `instructions` 欄位交）。
- **怎麼給**：**派工提示詞直接帶**（不是讓 WORKER 自己去查）。
- **範圍**：**只限同專案**，按**標籤**配對。

**落地**：
- 新表 `work_instructions`（`work_id`／`tags`／`problem`／`solution`）。
- `fbf_engine/workflow.py`：`normalize_instructions`（丟掉不完整的）、
  `store_instructions`（結案時寫）、`instructions_for`（**按標籤配對、
  排除自己這張單**）。
- `fbf_engine/platform.py`：派工提示詞加「先前同類工作的經驗（別重蹈）」段。
- `fbf_engine/engine.py`：**WORKER 棒**與 **PLANNER 的驗收方式設計棒**帶；
  **THINKER 棒刻意不帶**（見下）。
- `fbf_engine/mcp_server.py`：`fbflow_read` 可讀（`target_kind=instruction`），
  讀 work 時也附上匹配的 WI。
- CLI `fbf.py review instructions`。
- `tests/test_work_instructions.py`（9 項）：端到端（前一張單記的 →
  下一張分身工單的派工提示詞真的帶得到）。

**兩個刻意的限制**：
- **WI 最多帶 3 條**（`WI_MAX_IN_PROMPT`）——提示詞有 1,500 字硬上限，
  帶太多會把方法段擠掉（那比沒有 WI 更糟）。
- **空的 WI 不進表**——只有 problem 沒有 solution 的是半句話，
  寫進去會污染後面每一張分身工單。

**標籤從哪來**：`works` 表沒有標籤欄位——用**搭配的專案 SKILL** 當主標籤
（同一個專案 SKILL 的工單＝同一類工作），**需求 id** 當次級標籤
（同一條需求底下的工單＝同一批工作）。

**誰拿 WI（2026-11-26 使用者追加裁決）**：

| 棒 | 拿 WI？ | 理由 |
|---|---|---|
| WORKER（施工） | ✅ | 開工的人要知道前面同類工單踩過什麼坑、怎麼解 |
| PLANNER（驗收方式設計＝挑選解法） | ✅ | 選案時多一分參考：哪些做法已被驗證可行 |
| **THINKER（解法設計）** | ❌ | **提示詞污染**：他要在設計時不受既有做法的框限，帶了 WI 只會往既有解法裡想 |

**「設計要獨立，選擇才需要參考」**——這是這條規則的判準。
（THINKER 一棒直接產兩案是 2026-11-23 取消 SUBAGENT 後的設計；
若設計時就被既有做法框限，那「兩案」會變成同一案。）

**分解關結構上不可能有 WI**（2026-11-26 使用者指出，曾經誤以為可以加）：
分解關是「三段啟動的第 3 段」——**第一張工單建立前**派一次，
派發之後就**不會再派**（守衛：已有任何工單 → 收掉 decompose task）。
而 WI 的每一筆都掛在一張**已存在且已結案**的工單上。
**分解時 `works` 表是空的 → WI 必然是空的。**
所以分解關**不帶** WI 段——加了只會讓提示詞多一段永遠空的內容。

其餘所有「開新工單」的路徑（需求變了 → 開新工單、專案結案檢視 → 補工單、
里程碑 → 補工單）都會走到 `acceptance_design` 棒，**那裡有帶 WI** ✓。

---

## D53. 專案結案後主動問一次：要不要產生改善意見或新 SKILL

**問題**（使用者 2026-11-26）：「最後所有工單結束，PLANNER 跑結案判斷，
判斷要結案時，要**主動詢問**要不要產生 ①MCP 改善意見
②搭配使用的 SKILL 的改善意見 ③從這一次的工作分析生成新 SKILL」。

**為什麼值得做**：一個專案跑完，最有價值的產出往往**不在工單裡**——
是「這次踩的坑」「這個專案 SKILL 哪裡寫得不好」
「這個工作型態值得變成一個新的 SKILL」。沒有這一步，這些東西隨專案一起消失。

**決定（使用者裁決 2026-11-26）**：
- **時機**：專案結案檢視判定 `complete`（雙向追溯通過）**之後**。
- **由誰問**：**PLANNER 去問 USER**——引擎的通道只有 session，
  不能直接對人說話。引擎只負責「發問」與「收答案」。
- **產出**：①→ `engine_improvements`（既有表）②→ `skill_improvements`（新表）
  ③→ `new_skill_requests`（新表，**只記需求**）。
- **新 SKILL 不在引擎裡生成**——它要用 **Claude Code 的 skill 建立工具**做，
  那是另一個工具鏈的事。引擎只收「需求」。

**落地**：
- 新表 `post_close_reviews`／`skill_improvements`／`new_skill_requests`。
- `tasks` 加 `post_close_id` 欄位（**不要塞進 `project_review_id`**——
  那是「判定有沒有達成」那一關，外鍵會擋；兩者是不同層級的東西）。
- `fbf_engine/workflow.py`：`STAGE_POST_CLOSE` ＋ `PCR_*` 常數。
- `fbf_engine/engine.py`：`_maybe_ask_post_close`（**只問一次**，
  專案沒結案不問）、`_post_close_prompt`、`apply_post_close`。
- 新 MCP 工具 `fbflow_report_post_close`（第 13 個工具）。
- CLI `fbf.py review post-close`。
- `tests/test_post_close_review.py`（14 項）。

**護欄**：
- **三個都可以不要**——USER 說不要就不要，**不能為了交差硬做**。
- **多送的 key 不理會**——避免塞垃圾進表。
- **全部不要就交 `{}`**——這是完全合法的答案。

**影響**：新增 3 張表、1 個 MCP 工具、2 條 CLI 子指令、2 個 tasks 欄位。
`ENGINE_VERSION` `20261125i` → `20261126a`。測試 **408 → 441 項全綠**。

---

## D54. 專案結案後又有了新工作 → 結案機制要能重新啟動

**問題（2026-11-26 實測發現）**：
`project_reviews.state = closed` 與 `settings.closed_at` 都是**上一輪**的
結案狀態，它們**不會因為後來又開了新需求／新工單而改回去**。
`_maybe_review_project` 一進門就有兩道門：

```python
if row["state"] in (PR_CLOSED, PR_AWAITING): return
if store.get_setting(self.conn, "closed_at", ""): return
```

結果是：**新增的工作永遠等不到專案級結案判定**，
結案後的改善詢問（D53）也就跟著不發生。

**實測**：專案 11-25 結案（8 張工單、R-001），11-26 又確認新需求 R-002、
開了 W-009／W-010 與 MS-003，全部做完 → **專案層級完全沒有結案判定**，
`project_reviews.review_count` 停在 1。

**決定**：
1. **人確認新需求＝專案有新工作** → **自動重開**結案機制。
   語意：那個「已結案」不再代表「這個專案結束了」。
2. 另給**手動**指令 `fbf.py project reopen`（需求是在引擎外加的時候）。
3. **重開不動歷史**：已結案的工單、`project_reviews.reason`（上一輪的
   結案理由）都留著——那是歷史，不是錯了要清掉。

**落地**：
- `fbf_engine/engine.py`：`reopen_project_review(conn, actor, reason)`
  （**模組層函式**，不用 Coordinator 方法——「人確認需求」走 CLI，
  拿不到 Coordinator）。
  清 `closed_at`／`closed_by`、`project_reviews.state` → `reviewing`、
  `post_close_reviews.state` → `asked`（**不能刪那一列**：
  `tasks.post_close_id` 外鍵參照它 → 刪會被擋）。
- **收掉上一輪還開著的 post_close task**：它問的是「上一輪的工作」，
  專案有新工作後那個時機就不對了；不收的話它會**擋住新的結案檢視**
  （`_maybe_review_project` 看到「還有開著的 task」就停）——實測就卡在這裡。
- `fbf.py`：`requirement confirm` 自動重開（回應含 `project_reopened`）；
  新增 `project reopen` 子命令。
- `tests/test_project_reopen.py`（6 項）。

**連帶修掉兩個自己踩到的坑**：
- `post_close_reviews` **不能刪**（外鍵）→ 改成重置狀態。
- 測試裡用 `--text` 建立需求會撞 `UNIQUE constraint failed: requirements.id`
  ——那是**測試環境**的問題（測試直接 INSERT 需求、沒走 `store.next_id`
  → `counters` 表不同步），不是產品的。改用 `--id` 確認既有需求。

**驗證（實機）**：重開 → tick → `project_review.dispatch` → PLANNER 33 秒內回報
`project_review.complete` → 再一輪 tick → `post_close: [{review: PCR-001,
task: T-000077}]`，提示詞 1,475 字已送達。

**影響**：新增 `fbf.py project reopen`；`requirement confirm` 多回一個欄位。
`ENGINE_VERSION` `20261126b` → `20261126c`。測試 **445 → 451 項全綠**。

---

## D55. 引擎版本落後 → 提醒人重連；提示詞上限從 1,500 放寬到 2,200，WI 改為**寫入時蒸餾**

**問題（2026-11-26 實測發現）**：改了引擎之後，**還活著的 session 仍是舊版**
——它的 MCP server 是啟動時那一版的程式碼 → **新增的 MCP 工具它看不到、用不了**。

實測：改了引擎（新增 `fbflow_report_post_close`），session 是前天開的 →
工具根本不存在 → 結案後的改善詢問提示詞送到了，PLANNER 卻回報不了。

**重連只能由人做**（實測過）：把 `/mcp reconnect fbf-engine` 送進宿主終端
→ 那是 bracketed paste → **斜線指令不會被當指令執行**（PID 不變）；
宿主 CLI 也沒有「重連 MCP」的子指令。
→ 所以引擎的責任是**把這件事講清楚**，讓 session 裡的 agent 轉告人。

**決定**：
1. **由「正在服務的 MCP server」在每次被呼叫時回報自己的引擎版本**
   （`roles.engine_version` 記「最近一次聽到這個 session 說話時」的版本）。
2. **引擎升級後舊 session 被判為落後** → 兩個管道提醒：
   派工提示詞尾端 ＋ `fbflow_status` 回應（**每輪都會呼叫的工具**——
   有些 session 是被喚醒的、不會看到派工提示詞）。
3. **提示詞上限從 1,500 放寬到 2,200**（使用者裁決：
   「1500 指的是字元數，那相當少，稍微放大一點也無所謂」）。
4. **WI 改成寫入時蒸餾成摘要**（使用者裁決：
   「WI 應該要在每次寫入後，先把已經寫入 SQLite 的，蒸餾成摘要」）。

**為什麼放寬上限**：1,500 個中文字大約只有 2–3 個手機螢幕，
要塞下「要交什麼＋怎麼交＋先前踩過的坑＋收尾規則」其實很緊——
結果是**每加一個規則就得砍掉別人的內容**（這次為了塞進版本提醒，
連 adjudicate 棒的核心規則都被壓到不可讀）。

**為什麼 WI 要蒸餾而不是截斷**：硬截斷會把句子砍在半截
（「988 頁的 PDF 裁切時發現記憶體爆掉，改成…」→ 讀的人看不到解法）；
**蒸餾保留的是「第一個完整的意思」**：去開頭贅語（「我在…」「基本上」）、
取第一個完整句、還太長才退到第一個分句並加「…」。
**蒸餾在寫入時就做掉**（`normalize_instructions` ＋ `store_instructions` 兩道）→
表裡存的、派工時帶的，是**同一份摘要**（只有一個真相）。

**上限從來沒有真的守著**：舊的守門測試只檢查**第一張派工**（design 棒）→
**adjudicate 棒動手前就已經 1,650 字**，超標卻沒有任何測試發現。
現在改成**預算制**（`workflow.PROMPT_LIMIT` 單一真相來源）：
核心段（要交什麼、怎麼交）優先佔位 → 剩下的空間才分給 WI；
**寧可少帶一條經驗，不可讓提示詞爆掉**（爆掉＝整段被安全篩選擋下，
角色什麼都收不到）。

**實機驗證後改掉的一個設計錯誤**：原本設計是「**認領席位時**記版本」，
實機跑 `fbf.py engine status` 才發現**兩個致命問題**：

1. **重連後不會更新**——session 重連（MCP server 換成新程式碼）**不會
   重新認領席位** → 席位上留的還是舊版號 → 引擎會**永遠**誤判它落後
   → 一直催重連，而它早就重連完了。
2. **放過最該提醒的那批**——版本欄位是這一版才加的 → **之前綁定的 session
   記的是空值** → 判成「不落後」→ live 環境三個 session 的
   `engine_version` 全是 `NULL` → **正好漏掉最舊、最需要重連的那三個**。

→ 改成**由正在服務的 MCP server 每次被呼叫時回報自己這份程式碼的版本**
（`engine.note_session_engine_version`，由 `mcp_server.call_tool` 呼叫）：
**舊 server 報舊版號 → 判落後 → 提醒重連；
重連後新 server 報新版號 → 不再提醒。自我修正，不需要人介入。**
寫入要輕：先讀後寫、**只在版本不一樣時才寫**（每個工具呼叫都會走這裡）。

**落地**：
- `store.py`：`MIGRATIONS` 加 `roles.engine_version`。
- `engine.py`：`bind_role` 記版本；`session_engine_status` 判落後；
  **`note_session_engine_version`**（說話時回報版本）；
  派工時接上 `engine_hint`。
- `mcp_server.py`：`call_tool` 每次呼叫都回報版本；
  `fbflow_status` 回應加 `engine` 欄位。
- `platform.py`：`build_dispatch_text` 加 `engine_hint` 參數；
  **WI 改成核心組完再回填**（原本預算是用「還沒加完的核心」算的 → 會超支）。
- `prompts.py`：`contract_lines` 的精簡版**用合法值取代型別**
  （`action` 原本只寫「text」，角色根本不知道能填 close／rework／review）。
- `workflow.py`：`PROMPT_LIMIT` ＝ 2,200；`distill_instruction_text`；
  `allowed_values_of`；`SESSION_IDLE_RULE` 精簡（148 → 118 字）。
- 測試：`tests/test_engine_version.py`（11 項）、`tests/test_prompt_budget.py`
  （14 項＋16 個 subtest，每一棒在最壞情境下都不超上限）、
  `tests/test_mcp_server.py` 新增 `TestEngineVersionReporting`（5 項，
  含「版本回報不造成寫入負擔」）。

**影響**：`ENGINE_VERSION` `20261126c` → `20261126d`。
測試 **451 → 482 項全綠**。派工提示詞組成改變（瘦身＋合法值＋WI 蒸餾），
**所有 session 都要重連**才吃得到新格式。

**實機狀況（2026-11-26 14:00）**：
- live 專案「客戶目錄分析」三個 session 的 `engine_version` 都是 `NULL`
  → 正是上面第 2 點講的「放過最該提醒的那批」。改完後實測：
  填入舊版號 → **三個全部判成落後**、提醒正確出現。
- 兩個 Nov 25 啟動的舊 MCP server（pid 25039、24954）仍活著 →
  它們的 session 需要人重連才吃得到新工具。
- resident coordinator 持有租約 `fbf-935-…-20261126c` → **新版進程啟動時
  會依既有的租約接管機制（`_holder_is_older`）強制搶回**，
  所以新版一上線就會接手派工，不必手動停舊行程。

---

## D56. 收合提醒改走**官方斜線指令**（逐字輸入），不再貼提示詞

**決策**（使用者裁決 2026-11-26）：收合派工在**宿主終端**那一路送
**斜線指令本體**（`reset` → `/clear`、`compact` → `/compact`），
走**逐字輸入**（不帶 `--enter` → 文字逐字寫進 PTY → 補一個 Enter）。

**為什麼**（實機查證，不是推論）：

1. 宿主 CLI 的 `terminal send` **帶 `--enter`** → 對認得的 agent 走
   **bracketed paste** → 斜線指令**不會被當指令執行**，只是訊息第一行；
   agent 也會回「`/compact` 是 CLI 內建指令，我無法代為執行」。
   → 引擎每半小時問一次、session 回一句「我做不到」，**上下文完全沒收掉**。
2. **不帶 `--enter`** → 文字**逐字寫進 PTY**（等於人在打字）→ 補 Enter →
   **宿主真的執行那條指令**（實測：輸入框出現 `/compact`、補完選單開著、
   Enter 後命令被送出；agent 忙的時候命令會**排隊**）。
3. 官方文件：命令**只在訊息開頭被識別** → payload 必須是**單獨一行、
   只有指令**。

**中間走過的彎（已否決）**：先把提示詞改成「觸發 auto compact 自動壓縮上下文」
讓 agent 自己觸發。使用者實測：**auto compact 行**、**「觸發 clear」不行**
（agent 回「可以清」但**實際沒清**）。→ 最終走官方指令本體。

**連帶的改動**：

- `hostterm.send()`：新增 `verbatim` 參數 → **兩段式**（逐字寫文字、
  再逐字送 `\r`）；送出後沒有 agent 回合 → 一律回 `submitted`。
- `platform.send_hostterm()`／`send_to_session()`：往下一層傳 `verbatim`。
- `engine._nudge_compact()`：**宿主終端**的 payload 改成**指令本體**；
  沒有逐字輸入能力的通道（OpenCode 原生）仍送提示詞。
- `engine._flush_outbox()`：`kind == 'compact'` → **逐字送出**，
  且**不做回執核對**（指令沒有 agent 回覆，查不到回執會被一直重送
  → 每 30 秒重壓一次）。送出即視為送達。
- `engine._enqueue_outbox()`：`compact` 類**不加收尾規則**
  （多一行說明，斜線指令就失效了）。
- `compact.prompt_text()`：降為「沒有逐字輸入能力時」才用的提示詞。

**影響**：`ENGINE_VERSION` `20261126e` → `20261126f`。
測試 **483 → 485 項全綠**（新增守門：宿主 handle 的 payload 就是指令本體、
且走逐字輸入）。

---

## D57. 派工閘門：**一張一張派，要接單的 session 閒置了才能派**

**決策**（使用者裁決 2026-11-27）：「修改原來 MCP 派工的機制，
一張一張派，要接單的 SESSION 狀態 閒置了才能派。」

**理由（使用者原話）**：「要不然一張三個小時的工單拆成六張，你一次派下去，
SESSION 也是一次做完，**拆單變成沒有意義**。」

**原本的行為**：閘門只擋在**送出層**（一趟 tick 只插一則提示詞，
其餘排在 outbox 等著）→ 單子還是會**積在 session 手上**。
live 實測：PLANNER 同一個 session 上同時掛著
「專案結案審」＋「W-014 驗收方式設計」兩張單。

**現在的行為**：閘門前移到**建單層**——
`engine._seat_is_free(role, session_id)` 問兩件事：

1. **正本**：這個 session 手上沒有開著的 task（有一張在做 → 不是閒置）。
2. **宿主**：宿主說它現在不是在忙（`hostterm.presence_of_handle`）。

**閒置怎麼判**：宿主 CLI 的 `agent list --json` 直接說這個 agent
`working`（正在跑回合）／`done`（收工了）→ 那是**最準**的訊號。
**查不到就不擋**（`unknown`）：沒有證據說它忙，擋了只會卡死。

**連帶的改動**：

- `hostterm.presence_of_handle()`：**修好**——它原本呼叫 `_BUSY_STATES` 等
  常數，但那些常數**從來沒定義過**（一呼叫就 `NameError`），
  所以這個函式一直是壞的、從來沒被用到。
- `engine._pick_session()` → 拆成 `_seat_candidates()`／`_pick_session()`
  （有沒有席位）＋ **`_pick_free_session()`**（能不能接單）。
- **所有派工出口**改走 `_pick_free_session()`：工單各棒、ISSUE、
  分解、需求拷問、專案結案審、里程碑檢視、結案後復盤。
- **延後 ≠ 丟掉**：沒派出去的那張單**不建 task**，留在正本裡等下一趟 tick；
  journal 記 `dispatch.deferred`（同一張單同一個狀態只記一次），
  tick 報告多一個 `deferred_dispatch` 欄位。
- **席位忙 ≠ 沒人接手**：忙的時候**不**報 `dispatch.no_seat`
  （那會叫不該叫的人去開 session）。
- **過期的結案審單不能佔死席位**：開新工單時收掉還開著的
  「專案結案檢視」單（它的前提「都結案了」已不成立），
  否則 PLANNER 的席位被佔住 → 後面所有該 PLANNER 做的棒都派不出去。
- **延後派工的說明要留得住**：逾時重派被延後時，說明先存進
  `settings`（`pending_note:work:W-xxx`），補派那一棒要帶上——
  資訊不因為延後而遺失。

**影響**：`ENGINE_VERSION` `20261126f` → `20261127a`。
測試 **485 → 499 項全綠**（新增 `tests/test_dispatch_idle.py` 14 項）。
另有 9 項既有測試改成新規則的語意（舊斷言允許「同一個 session
同時接工單單＋ISSUE 單」），並修正測試裡一個**存錯符號**的 bug
（存 `presence_of` 卻還原到 `presence_detail` → 無限遞迴）。

---

## D58. 收合提醒不再無效重複；席位的 agent 由宿主說了算（`20261127b`）

**使用者回報（2026-11-27）**：「我看到你還在送 /compact」，
並補充：「一定是要 session 閒置**同時**沒有任何待派給他的工作，才能 clear 或是 compact」。

**查到三件事**：

1. **無效重複**：live 實測 W1 在 05:47／06:17／06:47／07:17／07:48 被問了**五次**，
   而它自 11-26 16:46 之後**根本沒交過件** → session 回
   「Not enough messages to compact」→ 引擎 30 分鐘後又問一次。
   **原因**：引擎只認得「上次要求收合」的時間，不知道「它收合之後有沒有再做事」。
2. **席位 agent 認錯**：W1 的 `roles.agent` 記成 **`opencode`**，
   但它是宿主終端裡的 **Claude Code**（宿主說 `claude`）→
   引擎拿錯的通道去查它的對話紀錄 → **收合紀錄讀不到** → 更加確定「沒收過」。
   PLANNER 的 `claude-code` 也沒被 `compact.inspect_session` 認（它只認 `claude`）。
3. **閒置條件本來就對**：`engine._seat_is_idle` 已經同時擋「手上還有單」
   與「還有單等這個角色、還沒有人做」→ **待派給他的工作也擋**。
   （live 12:03 那次收合是合法的：W1 11:52 交完件、沒有待派的工作。）

**改法**：

- `engine._nudge_compact()`：新增條件——**自上次收合之後，這個 session 交過件嗎**。
  交過、而且交件**早於**上次收合 → 自那次之後它就沒累積任何對話 → **不再問**
  （這就是那五次無效重複的根因）。
  ⚠️ **從沒交過件的 session 不跳過**：那種可能只是在跟人閒聊（閒聊也會撐大上下文）。
- `engine.bind_role()`：**席位是宿主終端 → agent 由宿主說了算**
  （新增 `_host_agent_of()`）→ session 自報錯了也不會記錯。
- `compact.inspect_session()`：`claude-code` 與 `claude` 視為同一種 agent。
- live DB：三個席位的 `agent` 修正為宿主說的值（PLANNER／WORKER → `claude`）。

**影響**：`ENGINE_VERSION` `20261127a` → `20261127b`。
測試 **499 → 508 項全綠**（`tests/test_compact_nudge.py` ＋6 項、
`tests/test_dispatch_idle.py` ＋3 項）。

**live 驗證**（live DB 副本＋只讀不送的假宿主 CLI）：同一趟 tick
**沒有送出任何 /compact**（修正前會再送一次）。

---

## D59. 巡檢補上「連續重派卻沒交件」→ 直接說出該呼叫哪個工具、哪裡看 deny（`20261127c`）

**起因**：使用者回報 PLANNER 的 `fbflow_report_project_review` 被 deny 規則擋住。
把 deny 拿掉之後（本輪另一項修改）還剩一個問題：
**引擎自己看不出來「交不回去」這件事**——它只會寫一句「逾時重派」。

**live 實測（正本副本）**：`PRJ-001`（專案結案檢視）**被連續收掉重派 18 次**，
`T-000079`～`T-000116` 一連串 `cancelled`，
從 11-26 15:56 到 11-27 10:10 每小時準時被收一次——
**一次都沒交件**。人看到的是「逾時重派」，看不到真正的原因。

**新巡檢題**（`health_check()` 第 4 段，code=`redispatch_no_submit`）：
**自這張單上一次真的交件之後，被收掉重派 ≥ 3 次** → 報一個問題，
訊息裡直接給出：

1. **該呼叫哪個 MCP 工具**（含簽名）——`REPORT_TOOL_BY_KIND` 對照表
   （照 `mcp_server.py` 的工具定義寫，兩邊不一致就會教錯人）；
2. **task_id**（角色才知道要回報哪一張單）；
3. **去哪裡看 deny**：專案層 `.claude/settings.local.json` 的 `permissions.deny`
   與 `~/.claude/settings.json` 的 allow 清單（**deny 永遠蓋過 allow**）；
   也提醒「可能是這個 session 根本沒收到提示詞」。

**關鍵判準：「交件」以 journal／submissions 的紀錄為準**。

- `project_reviews.review_count` 是在**派工**時累加的（`engine._maybe_review_project`），
  **不是交件次數**——實測 `review_count=21` 代表「派了 21 輪」。
  拿它當依據會**整個誤判**（以為交過 21 次 → 不報問題）。
- 真正對應「交件」的紀錄：`submission.create`（工單／ISSUE）、
  `milestone.review`、`project_review.{complete,add_work,await_human}`、
  `post_close.answered`。
  ⚠️ `project_review.dispatch`（引擎派的）與 `project_review.reopen`（引擎重開的）
  **不算交件**。

**影響**：`ENGINE_VERSION` `20261127b` → `20261127c`。
測試 **508 → 516 項全綠**（新增 `tests/test_health_redispatch.py` 8 項）。

**live 驗證**（正本副本）：正確抓到 `PRJ-001`（18 次連續重派、零交件），
訊息指名 `fbflow_report_project_review` 與 `task_id=T-000117`。

---

## D60. 喚醒（提示下一步）延到閒置 30 分鐘；逾時收掉重派跟著延到 60 分鐘（`20261128a`）

**使用者裁決（2026-11-28）**：「SESSION 呆滯 提示下一步的時間 延長到30分鐘」。

「提示下一步」＝**喚醒**（不是收合）：喚醒的訊息會告訴角色
「現在輪到誰做、這張單、這一棒要交什麼」。

**live 實測（改之前）**：`wakeup.send` 累積 **120 筆**，
同一棒最多被喚醒 3 次、**間隔 10 分鐘**（例：`T-000115` 09:30／09:40／09:51，
`T-000116` 10:31／10:41／10:51，`T-000117` 11:31／11:41／12:02）。
第一個門檻只有 10 分鐘 → 閒置中的 session 被很快吵到。

**改法**：

- `WAKE_UP_SECONDS`：10 分 → **30 分**（使用者要求）。
- `ROLE_STALL_SECONDS`：30 分 → **60 分**（**連帶的必要改動**，見下）。

**為什麼逾時收掉也要跟著延**：兩者**共用同一個計時基準**
（`_activity_baseline`＝正本的最後活動時間與宿主的最後活動時間取較晚者），
而且 `tick()` 裡**喚醒排在收掉之前**（`engine.py:1503-1504`）。
門檻若一樣 → 兩件事在**同一分鐘**發生：
引擎一邊喊「現在輪到你了」，一邊把那棒收掉重派 →
角色同時收到**催促＋全新派工**兩則訊息（更吵），
而且「喚醒」的存在意義（**在放棄之前先推一把**）直接消失。
現在留 **30 分鐘的差距**：閒置 30 分鐘先推一把，60 分鐘才真的放棄。

**重複催促的間隔沒動**（`WAKE_UP_REPEAT_SECONDS` 仍是 10 分鐘）——
那是「**已經開始催之後**」的間隔，不是「閒置多久才開始催」。
所以現在的節奏是：**閒置 30 分鐘 → 第 1 次；之後每 10 分鐘再推一次，最多 3 次；
60 分鐘時引擎放棄那一棒、收掉重派。**

**影響**：`ENGINE_VERSION` `20261127c` → `20261128a`。
測試 **516 → 521 項全綠**（新增 `tests/test_wakeup_timing.py` 5 項）。

**連帶修正 4 項既有測試**：它們把舊門檻寫死成「20／40／45／80 分鐘」，
門檻一改就紅。**改成引用引擎常數**（`engine.WAKE_UP_SECONDS`／`engine.ROLE_STALL_SECONDS`）
→ 日後再調門檻不會莫名其妙紅掉。
順手把 `test_idle_is_still_woken_up_and_cancelled` 補成**同時斷言**
「喚醒了但還沒到收掉門檻 → 那一棒必須留著」——這正是新門檻要守住的不變條件。

---

## D61. 專案代碼成為生命週期的錨點：每一輪專案一個代碼（`20261128b`）

**使用者裁決（2026-11-28）**：
「每一次新專案或專案重啟，要給一個新專案代碼，以專案代碼來控管這個專案的生命週期，
而不是以專案名稱。」

追問「哪些動作算專案重啟」後，裁決是：
1. **走目前專案建立流程** → 一個新專案代碼。
2. **專案已結案**（不管是不是復盤完了）→ **只要開新工單，就視為新專案** → 新代碼。

**為什麼要改**（這是上一輪查出來的問題的根因）：
「這個專案是誰」當時有**三套並存的識別**——

| 識別 | 位置 | live 值 | 生命週期 |
|---|---|---|---|
| 專案名稱 | `settings.name` | 客戶目錄分析 | join 時寫一次，永不變 |
| 專案代碼 | `settings.project_code` | `PRJ-HG53U6` | join 時產生一次，**之後永不變** |
| 結案審 ID | `PROJECT_REVIEW_ID`（寫死） | `PRJ-001` | 永不變，用 `version` 當輪次（已累積到 24） |
| 結案後詢問 ID | `POST_CLOSE_REVIEW_ID`（寫死） | `PCR-001` | 同上 |

**專案代碼早就存在**（`project.py:generate_code()` 產生 `PRJ-XXXXXX`），
但它**只被拿來顯示**，從不參與任何生命週期判斷；真正控管生命週期的是**寫死的 ID**。
結果（2026-11-27 live 實測）：

- **復盤產出跨輪累積、從不清空**：`engine_improvements` 9 筆，
  同一件事（message_id／handoff／solutions）記了 **3 次**。
- **復盤的輸入也不分輪**：`rejection_log` 取用是 `ORDER BY id DESC LIMIT 30`
  （**歷史上全部**退件）→ PLANNER 每一輪都在重講上一輪的故事，
  還漏掉那一輪真正該反思的退件（11-27 那輪的 4 筆 `selection.missing` 一筆沒提）。

**改法**：

1. **新增 `project_codes` 表**（正本）：`code`／`seq`／`state`／`reason`／
   `created_at`／`closed_at` → 這個專案開過幾輪查得到。
2. **專案代碼升級成生命週期的錨點**：
   - `project_reviews.id` ＝**當前專案代碼**（取代寫死的 `PRJ-001`）；
   - `post_close_reviews.id` ＝`PCR-<同一碼>`；
   - → 復盤產出（`engine_improvements`／`skill_improvements`／
     `new_skill_requests`）**自動分輪**，不會再累積重複。
3. **發新代碼的時機**：`engine.start_new_project()`。
   - `create_work()`：**所有**開單路徑的收口 → 專案已結案就發新代碼
     （**在建立這張工單之前**換 → 那張工單記新代碼）。
   - `fbf.py project reopen`：手動開新專案。
   - `fbf.py requirement confirm`：**不發**（觸發點是開新工單，不是確認需求）
     → 只記 `project.work_pending`，回應新增 `new_project_on_next_work` 欄位。
4. **復盤的輸入分輪**：`_project_review_summary()` 的退件只取
   「當前代碼建立時間之後」的。
5. **工單也掛代碼**（`works.project_code`）：可查「哪一輪開了哪些工單」，
   **不清舊的**（使用者裁決）。
6. **舊正本遷移**：`project.ensure_rows()` 把寫死那個 `PRJ-001` 那一列的
   **狀態補登**到第一代專案代碼上（否則舊專案會看起來「從來沒結案過」），
   **舊的那一列留著**當歷史。
7. **查得到**：`fbf.py project codes`（列出歷代代碼＋每代幾張工單）、
   `fbf.py review improvements` 帶 `project_codes`、
   儀表板顯示當前代碼。

**影響**：`ENGINE_VERSION` `20261128a` → `20261128b`。
測試 **525 → 527 項全綠**（`tests/test_project_reopen.py` 重寫為 12 項：
每輪新代碼、工單記新代碼、舊代碼封存、歷史保留、復盤產出分輪、
復盤輸入分輪、確認需求不換碼、手動 reopen 換碼、舊正本遷移）。

**live 清理**（使用者裁決「清掉舊的復盤紀錄重來」）：
備份後清掉 `engine_improvements`（9 筆）／`skill_improvements`（3 筆）／
`new_skill_requests`（1 筆）——那些是寫死 ID 時代的產出，已分不清是哪一輪的。

---

## D62. 「門檻不得降低」多了一條出路：`threshold approve`（人的通道）（`20261128d`）

**規格怎麼說**：規格第 5 節要求「修改驗收方式時不得降低門檻」，
第 11 節的人類 CLI 清單是 `init`／`requirement confirm`／`engine status`／
`engine tick --once`／`awaiting list`／`awaiting resolve`／`project close`——
**沒有任何核准門檻修訂的入口**。

**為什麼必須改**：這條規則本身是對的（防止角色自己把驗收標準放水），
但它對**結構性不可達**的門檻沒有出路。live 實例（11-28～11-30）：
macOS TCC 擋掉 launchd agent 讀 `~/Documents` → W-004 的 AC-01／AC-05
要求「三行證據必須來自同一個 launchd instance」→ **在這台機器永遠過不了**。
角色不能改（規則擋）、不改又過不了（門檻擋）→ 這張單在
`adjudicate` ＋`awaiting_human` 掛了 14 個小時。

**怎麼改**：新增人類 CLI `fbf.py threshold approve --work W-00X --check AC-01
--reason "<為什麼不可達>"`，寫進新表 `threshold_approvals`；
守衛與寫入層（`workflow._guard_acceptance`／`apply_stage`）遇到
「有人的核准」的 check 就放行那一次修訂。四個邊界：
**用掉就失效**（一次核准只放行一次）、只影響**那張單的那幾條 check**、
要有原因並寫 journal、**角色不能自己核准**。
退件說明（`check.threshold_lowered`）另外附上**可複製的命令**
（含工單 ID 與 check id）——以前只丟缺口代碼，角色只會一直回報「做不到」。

**為什麼走人的通道而不是 MCP 工具**：角色的動作不能自己核准自己要的放寬，
否則這條規則形同虛設。跟 `requirement confirm` 是同一個理由。

**影響**：`ENGINE_VERSION` `20261128c` → `20261128d`；
新增 CLI 子命令一組（§11 清單已同步記錄於 `fbf.py` 檔頭）；
新增守門測試 `tests/test_threshold_approval.py`（12 項）；
spec 補一節「門檻不得降低：唯一的出路是『人已核准的修訂』」＋ 守門測試釘住。

---

## D63. 延後派工時的退件理由要存進正本；巡檢要判斷 `depends_on`（`20261128d`）

**規格怎麼說**：規格沒有明文寫「席位忙時這一棒要帶的說明怎麼處理」，
也沒有寫「健康巡檢怎麼判斷停滯」。實作原本是這樣：
`_stash_pending_note` 只用在**逾時重派**那一路，
**退件重派**那一路沒有存 → 資訊在延後中遺失。

**為什麼必須改**（兩處都是 live 實測）：

1. **退件理由消失**：席位正忙 → `_create_task_for_state` 建不出 task →
   退件理由（當場傳進去的參數）跟著那一棒消失 → 角色下一次拿到的是
   一句沒頭沒尾的提示詞 → 它交出同樣的東西再被退一次 → 白繞一圈。
   （live 11-28：PLANNER 為此花 7 分鐘讀引擎原始碼 debug。）
2. **巡檢說謊**：健康巡檢把「在等前置工單」報成「停滯、可能 session 關了」
   → 人會照著錯的方向去查。（live 11-30：W-008 停在 backlog 被誤報 45 分鐘，
   真相只是它等 W-007 結案。）
   順帶「這一棒輪到 ?」——backlog 的單 `assigned_role` 是 NULL，
   要**從狀態算出來**（下一棒＝解法設計＝THINKER）。

**怎麼改**：退件重派派不出去時把理由存進正本（補上與逾時重派同一套機制）；
健康巡檢新增 `depends_on` 判斷（前置沒結案 → 不是停滯 → 不報，
前置自己的問題由它自己那一筆回報），並改用 `_role_of_work(state)` 取角色。

**影響**：`ENGINE_VERSION` `20261128c` → `20261128d`；
新增守門測試 `tests/test_deferred_dispatch.py`（4 項）；
spec 補一節「延後派工時，資訊不能遺失；巡檢不能說謊」＋ 守門測試釘住。

---

## D64. 派工提示詞要指路「驗收條件在哪」，不然自檢等於沒有目標（`20261128e`）

**規格怎麼說**：規格要求角色「照 PLANNER 設計好的驗收方式自檢」，
也要求派工提示詞帶交件清單；但**沒有寫「驗收方式在哪」**，
派工提示詞只指路了 `contract`→`field_specs`（交件欄位的規格）。

**為什麼必須改**（2026-11-30 live 實測）：

WORKER 照 **W-005**（已被取代）的驗收條件施工了一個多小時——
它的實作完全符合 W-005 的門檻（狀態詞彙 `pending/running/done/error`、
`POST /api/lamp-designs` 回 200、欄位名 `id`/`index`/`asset_url`、單數 `model`）。
但需求澄清後 PLANNER 開了 **W-007**，驗收條件改照 SPEC §6
（`queued/running/ready/failed`、回 202、欄位名 `conceptId`/`slot`/`imageUrl`、
`models` 清單、`modelJobId`＋`glbUrl`、multipart 收圖）→ **差十幾處**。

**根因不是角色不認真，是它沒有對照的對象**：
派工提示詞叫它「照驗收方式自檢」，卻沒說驗收方式在 `fbflow_read` 的哪裡；
角色手上的舊契約（W-005 的）已經是一份完整、自洽、它也通過的規格。
→ 它照舊契約交件，**差異要等到驗收（PLANNER 那棒）才會爆**，一整輪施工要重做。

**怎麼改**：
1. 派工提示詞的指路行補上兩個鍵：`work`→`content`（這張單的施工契約）、
   `checks`（PLANNER 設計的驗收條件）。
2. 施工棒的方法提醒改成「照 `checks` 的門檻逐條對」——自檢要有對象。

**為什麼不改守衛**：驗收條件本來就在正本裡（`checks` 表），
缺的是**指路**，不是規則；門檻一個字沒動。
**為什麼不改取代流程**：取代本身是對的（需求變了 → 開新單），
要補的是角色換單後能立刻知道「契約換了，照新的對」。

**影響**：`ENGINE_VERSION` `20261128d` → `20261128e`；
守門測試釘在 `tests/test_prompt_thin.py`（2 項）；
spec 第 1 節補一句「派工提示詞要指路驗收條件在哪」。

---

## D65. 多了一個 MCP 工具：`fbflow_request_seat_release`（**請人**釋放席位，不是釋放席位）

**規格怎麼說**：規格第 11 節的工具表沒有這個工具；
第 7 節要求「**人類命令不暴露給 session**」，
第 8 節的席位生命週期只寫了「人跑 `fbf.py role release`」。

**為什麼必須改**（2026-12-04 live 實測）：
席位被別的 session 占著時，`fbflow_register` 只會回 `ROLE-SLOT-TAKEN`，
出口只有「人剛好在螢幕前、去跑 CLI」——**人不在，流程就卡死**
（實測兩次：釋放後 17 秒就被自動認領搶回，session 再 register 又被擋）。

**怎麼改**：新增工具 `fbflow_request_seat_release(role, short_name, reason)`，
它**只建立請求**（新表 `seat_release_requests`），不釋放。
引擎在每一趟 tick 把問題送到**請求人自己的宿主通道**
（宿主終端 → 打進那個終端；OpenCode session → 走 OpenCode 原生通道），
**只有使用者輸入**、且**以「同意 SR-001」開頭**的回覆才算同意；
核准之後引擎**釋放＋直接綁給請求人**（不留空位）。

**為什麼不算「把人類命令搬到 MCP 面上」**：
這個工具**沒有釋放權**——它只能敲門；真正的釋放由引擎在**人同意**之後才做，
而「人同意」是引擎從通道回覆裡讀出來的。
（守門測試 `tests/test_seat_release_request.py` 明確斷言：
呼叫工具之後席位**沒有**被動。）

**配套的兩條引擎修正**（不做，這個工具等於無效）：
`_rebind_by_title` 只做「終端 handle → 終端 handle」的換綁；
auto-enroll 不把「用 session id 認身分」的終端綁進席位。

**影響**：MCP 工具數 **15 → 16**；
新增 CLI 子命令 `seat requests`（§11 清單已同步記錄於 `fbf.py` 檔頭）；
新增守門測試 `tests/test_seat_release_request.py`（17 項）；
spec 補一節「席位被占住時：session 敲門，人點頭」＋ 守門測試釘住。

## D66. 多了一個 MCP 工具：`fbflow_report_capacity`（**請人**裁決產能，不是自己開席位）

**規格怎麼說**：規格第 11 節的工具表沒有這個工具；
第 7 節要求「**人類命令不暴露給 session**」。

**為什麼必須改**（2026-12-04 live 實測，PRJ-M3MRFT）：
W-001 在 WORKER 施工、W-002 等它，**THINKER 與 PLANNER 兩個席位完全閒著**，
而 W-003～W-006 四張單全部 `depends_on` 在 W-001（W-001 還沒結案）→
**四張單誰都接不到，兩個席位空轉**。
引擎**早就量到了**（巡檢報 `seat_blocked_by_dependencies`），
但 **journal 是給事後查的**→ 17:27 報出來之後，
**一個多小時沒有人問「要不要多開席位」**（人只有自己翻 journal 才看得到）。

**怎麼改**：新增工具 `fbflow_report_capacity(task_id, decision, note)`，
它**只回報人的決定**（新表 `capacity_advisories`），不開席位。
引擎偵測到「席位閒著 + 單子全卡在前置依賴」時，
**派一棒給 PLANNER**（stage `capacity`），**PLANNER 去問人**，
拿到答案後用這個工具回報；`decision=add_seats` 且 note 寫明角色與數量時，
引擎才**建立空席位**（不綁任何 session，仍要有人認領才會開工）。

**為什麼不算「把人類命令搬到 MCP 面上」**：
這個工具**沒有開席位的權力**——它只能回報；真正的開席位由引擎在
**收到人的決定之後**才做，而那個決定是 PLANNER 問過人之後才帶回來的。
（守門測試 `tests/test_capacity_advisory.py` 明確斷言：
呼叫工具之後席位**沒有**被動；另有測試斷言
MCP 面上**沒有**任何「直接開席位」的工具。）

**配套的三條引擎修正**（不做，這個工具等於無效）：
① 容量諮詢棒**不參與席位忙碌判定**（否則 PLANNER 被它占住 → 自己的正事棒派不出去）；
② 產能諮詢排在派工**之後**，且 PLANNER 自己有待辦時不派；
③ 同時只允許一張 pending 諮詢 ＋ 回覆後 30 分鐘冷卻期（不洗版）。

**影響**：MCP 工具數 **16 → 17**；
新增守門測試 `tests/test_capacity_advisory.py`（21 項）；
spec 補一節「產能白放時：引擎敲門，PLANNER 問人」＋ 守門測試釐住；
DEC-025 記錄整條鏈與那個「諮詢棒搶席位」的坑。

## D67. 回執核對的「提及點」改認**第一次**（原規格沒寫「第一次」還是「最後一次」）

**規格怎麼說**：規格第 7 節要求回執核對五項全中，其中「平台標示完成」要
「在派工之後」有對話回覆。**規格沒有寫**：判定時要取 transcript 裡的
**第一次**提及，還是**最後一次**提及。

**為什麼必須改**（2026-12-04 live 實測，PRJ-M3MRFT）：
W-002 的 W2 施工棒在 18:22:37 **交件成功**（`S-000006`，
`output/section-A/EU-candidates.md` 18:25 就在），但引擎每 30 秒重查回執，
**每筆都判 `receipt.unverified`**，10 分鐘後標 `receipt_timeout`、工單停等人 →
**W-002 不結案 → depends_on 它的 W-004 一起卡死**（使用者問「W4 為什麼沒有動」）。

**病根**：Claude Code 的 transcript 尾端會多寫一行 `type="last-prompt"` 的
metadata（**整段派工提示詞**，含 task_id），排在 assistant 回覆**之後**。
舊版取「**最後**一列含 task_id 的行」當提及點 → 提及點被推到回覆之後 →
判定「尚未看到 assistant 回覆」。

**怎麼改**：`hostterm.transcript_verdict` 拆成兩套判準——
`mentioned`（任何列都算，metadata 也算，用於送達判定）與
`answered`（提及點只認**第一次出現在對話列**的提及；metadata 不得當提及點）；
宿主視窗路徑（`host_read_any`）同樣改成取第一次提及。

**為什麼不放寬成「提到就算已回覆」**：那會讓「派工送達但角色還沒做」
也被算成已回覆 → 回執核對失效 → 引擎會套用根本沒交件的提交。
`answered` 仍然要求對話裡有 assistant 回覆。

**影響**：新增守門測試 `tests/test_transcript_verdict.py`（7 項，
放回 bug → 紅 3 項）；引擎 `20261204b` → `20261204c`；
DEC-026 記錄整條鏈。**不改工作流語意**——`depends_on` 仍是「前置必須先結案」。

## D68. 交件參數放錯位置 → **回正確值**；產能諮詢**過期 ≠ 已回覆**；巡檢起算點取最新

**規格怎麼說**：規格要求交件走 MCP 工具、帶 `task_id`／`message_id`；
回執核對要五項全中（其中 message_id 必須是「這一筆提交專屬」）。
**規格沒有寫**：參數放錯位置（塞進 `payload`）時，引擎該回什麼。

**為什麼必須改**（2026-12-05 live 實測，PRJ-M3MRFT）：

1. **PLANNER 的 W-006 結案交不進去**：三次 `fbflow_report_work` 全回
   `CONTENT-MISSING`「缺欄位：task_id」——但它**有送 task_id**，
   只是塞在 `payload` 裡面（`{expected_version, message_id, payload:{task_id,work_id,…}, stage}`），
   `message_id` 還自己加了尾巴。
   舊訊息只講「引擎缺什麼」→ 模型不知道要去哪裡改、也不知道正確值是什麼
   → 連續退件 → 整張單停擺。
2. **產能諮詢過期被說成「有人回覆過」**：`CA-002` 在 22:49 過期（無人回覆），
   PLANNER 23:55 回報 `keep_as_is` 卻收到「這張產能諮詢已經有人回覆過了」
   → 人以為記錄下來了，**實際上沒有**。
3. **巡檢誤報「停滯 597 分鐘」**：`floor = last_sub or updated_at or created_at`
   的 `or` 取**第一個非空**＝**最舊**的值，與註解寫的「最新」相反。

**怎麼改**（使用者 2026-12-05 問卷裁決，三項一起做）：

1. **只改錯誤訊息，不改契約、不自動容錯**：缺欄位時仍是 `CONTENT-MISSING`，
   但訊息要講①要去**最上層參數**（`payload` 裡的同名字不算）、
   ②**這一棒正確的值**（`task_id`／`work_id`／`expected_version`／`message_id`）。
   正確值取自**引擎實際派出去的那一棒提示詞**（outbox dispatch 內容）→ 照抄就對。
   **不選**「task_id 從 payload 提升、message_id 錯就自動改」——
   那會讓契約模糊、且等於引擎替角色決定「這一棒是哪一棒」。
2. **過期 ≠ 已回覆**：照 `status` 分開講；**過期不開放補報**（引擎會重新發起一張新的）。
3. **起算點取最新值**（`max`），保留與「最晚的前置結案時間」取 `max` 的原意。

**影響**：新增守門測試 `tests/test_report_arg_hint.py`（8 項）；
引擎 `20261204c` → `20261204d`；全套測試 **753 → 761 項全綠**；
DEC-027 記錄整條鏈。**不動工作流語意**（`depends_on` 仍是「前置必須先結案」）、
**不動 session 的權限**（只能敲門／回報）。

### 追加（2026-12-05）：交接檔缺欄時，退件要**講缺哪幾欄**

**規格怎麼說**：規格第 9 節要求狀態變更時提供交接檔（八欄）。
**規格沒有寫**：交接檔**交了一半**時，退件訊息要講到什麼顆粒度。

**為什麼必須改**（2026-12-05 live 實測，PRJ-M3MRFT）：
參數修正生效後，PLANNER 的 `message_id` 已經交對，
但**連續三筆都被退件**，缺口代碼都是 `handoff.missing`——
它**每次都交了三年的 handoff（七欄）**，只是**每次都少 `SUBAGENTS RUNNING` 一欄**。

舊版 `workflow.explain_form()` 只在 handoff **整份沒交**時才產生細節 →
交了一半 → 守衛照樣判 `handoff.missing`，但**細節是空的** →
角色只看到「缺 handoff（交接檔八欄）」、**不知道缺哪一欄** →
補了三輪都補不到 → 版本 +1 到 12、退件上限用完 →
標 `awaiting_human / submit_rejected` → W-006 停擺。

**怎麼改**：細節要**把缺的那幾欄名字講出來**
（並說明「沒有內容的欄位寫「none」也算有」）。
**守衛判定不變**（缺一欄照樣退件）——只改訊息。

**影響**：守門測試 `tests/test_report_arg_hint.py` 增至 **12 項**
（新增 4 項：缺欄要指名／八欄齊不誤報／整份沒交仍這樣講／守衛不放寬）；
引擎仍為 `20261204d`（同一批上線）。


## D69. 安裝時多產生一個「人打字的入口」：OpenCode 斜線指令 `/FBF_ENGINE_MCP`（2026-12-05）

**規格怎麼說**：規格描述的是「把這個引擎裝進 OpenCode 的 MCP」，
以及「把方法裝成 Skill」。**規格沒有寫**：人要怎麼**主動**叫醒這套方法。

**為什麼必須補**：實測確認 **skill 與斜線指令是兩套機制**——
skill 是**模型自己決定**要不要載入，斜線指令是**人打字**才出現。
只裝 skill，`/FBF_ENGINE_MCP` **不存在**（`/api/skill` 列得到、`/api/command` 列不到）。
使用者實際遇到的正是這個落差。

**怎麼補**：`fbf.py install` 順便建立 `~/.config/opencode/command/FBF_ENGINE_MCP.md`
（指令名＝檔名去掉 `.md`，比對大小寫敏感），body 只做「叫醒」：
用 `skill` 工具載入 skill 正本 + 附正本路徑備援 + 帶出 `$ARGUMENTS`。

**遵守的邊界**：

- **規則仍然只有一份**（引擎 `SKILL.md`）→ 指令不抄規則，改規則不用改指令。
- **紅線**：斜線指令不是 MCP 工具，**不把 `fbf.py` 人類命令掛到 session 可見面**。
- 覆寫既有檔案前一律備份；內容相同則不寫不備份。

**影響**：新增 `fbf_engine/opencode_command.py` 與守門測試
`tests/test_opencode_command.py`（**12 項**）；全套測試 **765 → 777 項全綠**；
**引擎不換版**（本輪未動引擎行為，只動安裝層）。

## D70. 引擎改善意見**可以修訂內容**（不只是標狀態）（2026-12-07）

**規格怎麼說**：規格說結案檢視會產出「引擎改善建議」，並有狀態
（open／done／rejected）標記處理進度。

**規格沒有寫**：建議的內容**能不能改**。

**為什麼必須補**（live 實測，PRJ-M3MRFT）：使用者交來的 5 筆建議，
經正本查證後有 1 筆**現象在機制上不可能成立**、1 筆**歸因錯誤**。
舊版 `engine_improvements` **只能標狀態、不能改內容**
→ 查證後只剩兩條路：(a) 手寫 SQL 改正本（**禁止**）、
(b) 整筆作廢另開一筆（表裡就會同時留著錯的與對的）。
**改善意見這張表因此會累積假紀錄**，而它正是「引擎哪裡該改」的依據。

**怎麼補**：新增 `fbf.py review improvement-revise --id N --suggestion "..."`
（`--target`／`--reason`／`--status` 選填，不給就保持原值；
`--suggestion` 不給就拒絕修改）→ 改完仍是同一筆 id、同一筆 review，
回報帶改前／改後。

**影響**：新增守門測試 `tests/test_improvement_revise.py`（5 項）；
本輪用它把 10 筆建議改成查證後的版本（id 1~5 為正本，
id 6~10 為重複副本 → 標 `rejected`）。

## D71. `rework_plan` 缺 → 用專屬缺口代碼，不再借用 `action.missing`（2026-12-07）

**規格怎麼說**：規格第 4(b)／第 7 步要求「重工解法設計中」要交兩案＋重工方案；
**規格沒有寫**缺欄時用哪個缺口代碼。

**為什麼必須改**（live 實測，PRJ-M3MRFT，退件 id=17／`S-000048`）：
退件訊息同時出現「欄位 `rework_plan`：缺漏」（explain_form，正確）
與「`action.missing`｜缺 action。」（守衛借用，**錯**）——
**那一棒沒有 `action` 欄位**（`action` 是 adjudicate 那一棒的）→
角色照訊息改，改不到點上。

**怎麼改**：新增 `GAP_REWORK_PLAN_MISSING = "rework_plan.missing"`，
`_guard_rework_design` 改用它；`adjudicate` 的 `action.missing` **不動**。
`FIELD_STANDARDS["rework_plan"]` 補一句「**這一棒沒有 action 欄位**」。

**影響**：守門測試 `tests/test_rework_plan_gap.py`（4 項）；
引擎 `20261204d` → `20261204e`；全套測試 **777 → 786 項全綠**。

---

# 第一期（完整規劃 §15）施工期間的差異

> 上面 D1–D71 記的是與 `doc/spec-fbflow-v2-first-principles.md` 的差異。
> 下面這批記的是與**施工規劃**（`完整規劃.md` §15 第一期）的差異。

## D72. 棘輪「違規數 > 基準就擋」不放在結案守衛（2026-12-31）

**規劃怎麼說**：10.3c 的棘輪基準要能擋「違規數比基準多」。
第一期的驗收清單裡，結案總清（7.5c）跑全庫檢查，違規數進證據包 E20。

**為什麼必須改**：如果「違規數 > 基準」是**結案守衛**，會死結——
擋住 → 不能結案 → 基準降不下來（基準要靠清完違規才降）→ 永遠結不了案。
第一期就是要讓專案能走完結案。

**怎麼改**：棘輪判定放在 `workflow.check_ratchet`，結果以**狀態警告**呈現
（`rule_status_warnings` 進 `fbflow_status` 與看板），不擋結案；
「擋」留給明確寫死的守衛（第二 violation 無強制升級 → `rule.second_occurrence_no_upgrade`）。

**影響**：棘輪仍然會被看見、會被告警，但不再把流程卡死。

## D73. 形式驗證的雜湊取「整行」而不是 `ast.get_source_segment`（2026-12-31）

**規劃怎麼說**：10.5 的驗證錨點要綁到程式碼片段，改了片段就要重驗。

**為什麼必須改**：`ast.get_source_segment` 會**截掉行尾註解**——
同一行程式碼，只改註解，雜湊不變 → 錨點有盲點（以為沒改，其實改過）。

**怎麼改**：雜湊取**整行**（含註解）再雜湊。行數變多、雜湊較敏感，是要的效果。

**影響**：驗證雜湊會比「只算程式碼片段」更容易失效——這是刻意的。

## D74. `compute_risk_flags` 多一個參數；`unproven_reason` 存 journal（2026-12-31）

**規劃怎麼說**：10.1 的承重事實要能判斷「這張單動到什麼」，才知道風險。

**為什麼必須改**：
一、風險判斷需要「改了哪些符號」，既有呼叫端只有兩個參數 → 加第三參數
`changed_symbols`（不傳就是空，**既有行為不變**）。
二、`works` 表沒有 `unproven_reason` 欄位 → **不准為了這件事改表**
（改表要寫遷移，而遷移會影響所有舊資料庫）→ 理由存 journal（`work.unproven`）。

**怎麼改**：`workflow.compute_risk_flags(conn, work, changed_symbols=None)`；
未證明理由寫 journal，正本欄位保持原狀。

**影響**：查「為什麼未證明」要去 journal 查，不在工單列上。

## D75. ruff 違規「能機械修的修掉，不能修的逐處豁免」（2026-12-31）

**規劃怎麼說**：9.1b 清到全綠；9.3 豁免格式 `noqa: 代碼  # 理由：……`；
守則第 3 條禁止順手重構。

**為什麼必須改**：ruff 全綠有兩條路——改程式，或加豁免。
全改會動到既有行為（例：`except Exception` 縮窄型別可能讓原本會被接住的例外往外炸），
違反「禁止改既有行為」；但全豁免又等於把規則變裝飾。

**怎麼改**：分兩類處理——
一、**能機械修且行為不變**的修掉（F401／F841／PERF401／B904／TRY004／B905／B007／F811／T201）；
二、**會改行為或屬既有寫法**的逐處加豁免註解並附理由
（S608 26 處、S324 4 處、S105 3 處、S110 3 處、S104 1 處）。

**影響**：違規數 184 → 0，但其中一部分是「有理由地豁免」而不是「修掉」；
豁免數會進證據包 E20，連續上升會被告警。

## D76. 工具數計數守衛跟著更新（19 → 21 → 22 → 24 → 26）

**規劃怎麼說**：守則第 5 條「既有測試必須全部繼續通過」，但規劃本身要求新增工具。

**為什麼必須改**：三處測試把工具數釘死（`tests/test_mcp_server.py`、
`tests/test_dedup_cleanup.py`、`tests/test_cli_e2e.py`）——新增工具必然讓它們紅。
這是**純計數**守衛，不是行為契約。

**怎麼改**：只改那幾個數字，**不准動其他斷言**；並在交件說明記錄這是偏離。

**影響**：工具數不再是「契約」，但工具清單本身仍由 `tests/test_mcp_server.py` 的形狀檢查守住。

## D77. 派工提示詞有硬上限 → 加新規則要壓縮既有內容騰空間（2026-12-31）

**規劃怎麼說**：10.1／10.3／10.6 都要在派工提示詞加段落。

**為什麼必須改**：`workflow.PROMPT_LIMIT = 2200`（`tests/test_prompt_budget.py`
守每一棒的最壞情境），加字就會超。

**怎麼改**：**不准改上限**（上限是預算不是願望），改為壓縮既有 `required_note`
的說明文字騰空間；欄位語意仍由 `STAGE_FIELD_SPECS` 承載（那裡本來就有完整說明）。

**影響**：提示詞文字變短（部分說明被刪），但欄位契約沒有變。

## D78. 待人清單對「尚未存在的資料來源」動態容錯（2026-12-31）

**規劃怎麼說**：5.3 的待人測清單要含 manual_checks／input_tickets／awaiting 三類。

**為什麼必須改**：手工準備票（3.3a，第二期）與 `checks.input_ticket_id`（5.1a，第二期）
在第一期**還不存在**——第一期硬查會炸。

**怎麼改**：動態偵測表／欄位是否存在，不存在就給空清單（不是報錯）。

**影響**：第一期的待人清單只有 awaiting 與 manual_checks 有內容；
第二期施工後自然長出第三類。

## D79. 結案守衛從 MCP 層拉回引擎層（2026-12-31）

**規劃怎麼說**：10.6c「交件缺 `log_reconciliation` … 整批退回」；
10.6d「結案判定交件動作是結案（`complete`）時，本輪紀錄裡必須已有未被取代的審查列」。

**為什麼必須改**：worker 初版把「缺欄」的檢查放在 **MCP 層**，
引擎層只在「帶了欄位」時驗內容。理由是既有測試有 8 處直接呼叫
`coordinator.apply_project_review(..., PR_COMPLETE, ...)` 會全紅。
但那樣等於**引擎 API 可以跳過對帳直接結案**——
規格寫死的「**不准跳過對帳先結案**」在最底層就破了。

**怎麼改**：守衛回到**引擎層**（動作是 `complete` 就一定要有對帳與審查列）；
既有測試的 8 處結案呼叫更新為**先寫一列跨模型審查、並帶上逐項對帳**
（`Harness.seed_log_review()` 與 `Harness.log_reconciliation_payload()` 兩個測試輔助）。
**既有測試的斷言一句沒改**，只改「交件要帶什麼」。

**影響**：結案變成真的**有前提**——沒有審查列或對帳不齊，專案結不了。
測試要多寫兩行輔助呼叫（這是契約改變的正常代價）。

## D80. `lint_result` 只對「有對應設定檔的專案」必填（2026-12-31）

**規劃怎麼說**：9.3「施工交件契約加欄位 `lint_result`… 沒填欄位退件，`lint.result_missing`」。

**為什麼必須改**：照字面實作＝**所有專案的每一次施工交件都要帶 `lint_result`**，
包含沒有靜態檢查工具的專案（其他語言 → 9.2b 明說「不建工具，永久規則走測試級」）。
那會讓 9.2b 的語言對照表自相矛盾，也會讓既有測試全紅。

**怎麼改**：**有靜態檢查義務**＝專案根目錄**有對應的設定檔**
（Python → `pyproject.toml`；TS／JS → `eslint.config.mjs`）。
有義務 → 施工交件必填 `lint_result`（缺 → `lint.result_missing`，違規 > 0 → `lint.violations_remain`）；
沒有義務 → 完全不擋。專案把「建靜態檢查基礎」棒做完、設定檔建立 → 從那時起才有義務。

**影響**：既有的暫存測試專案（沒有設定檔）不受影響；
真實專案一旦建好設定檔，施工交件就開始要報違規數。

## D81. 「建靜態檢查基礎」棒照規格字面觸發，更新 8 處既有測試的 fixture（2026-12-31）

**規劃怎麼說**：9.2b「**專案第一張施工工單派工前**，引擎檢查專案根目錄有沒有
對應設定檔；沒有就先派一棒建基礎（設定檔加初始規則加清到全綠），**建好才派施工單**」。

**為什麼必須改**：worker 初版把觸發範圍收窄成「**引擎自己開的專案**」
（判準：journal 有 `grill.*`／`decompose.*`）——那是規格沒寫的判準，
而且會漏掉真正需要建基礎的專案（例如走既有需求直接開單的專案）。
照字面實作會讓 `tests/test_verification_checks.py` 的 8 項測試變紅：
那個測試把引擎的 `.py` 複製進暫存專案 → 暫存專案變成「有 Python 來源檔、
沒有 `pyproject.toml`」→ 施工單就不派了。

**怎麼改**：
- 引擎端：**照規格字面**（有語言、有工具、沒有對應設定檔 → 就派建基礎棒）。
- 測試端：`tests/test_verification_checks.py` 的 fixture **把 `pyproject.toml`
  也複製進暫存專案**（一個真實的 Python 專案本來就有它）→ 不再需要建基礎；
  因為有了設定檔 → 這個專案**有靜態檢查義務** → 施工／驗收交件要帶
  `lint_result`（測試 payload 補上 `violations: 0`）。
- **既有測試的斷言一句沒改**，只改 fixture 與交件內容。

**影響**：新規則照字面生效；「有 Python 原始碼卻沒有靜態檢查設定檔」的專案
**真的會先被派一棒建基礎**——這正是 9.2b 想要的。

## D82. 豁免掃描只看「真正的註解」與「啟用中的規則」（2026-12-31）

**規劃怎麼說**：9.3「逐行豁免註解必須附理由，格式 `noqa: 代碼  # 理由：……`；
沒理由的豁免守衛退件，代碼 `lint.waiver_no_reason`」。

**為什麼必須改**：照字面「掃檔案裡有沒有 `noqa:` 字樣」會產生三種誤判：
一、**程式碼裡的字串**（引擎自己的說明文字、測試裡寫給人看的範例）被當成豁免；
二、**文件裡的範例**（`docs/lint-rules.md` 正好示範「沒理由的錯誤寫法」）被當成豁免；
三、**沒有啟用的規則**的豁免（例如 `E402`，而設定檔只啟用了 `E9`）被要求附理由——
那條註解本來就是空轉的，沒有任何規則會被它關掉。

**怎麼改**：
- Python 用 `tokenize` 取**真正的註解 token**（字串裡的 `# noqa:` 不算）；
  其他語言用行內註解寫法（`#`／`//`）。
- 只掃**來源檔**（該語言的副檔名），不掃文件。
- 豁免的代碼**不在這個專案啟用的規則群裡 → 不relevant**（不要求理由）。

**影響**：引擎自己那 8 處「有理由但格式不對」的 `noqa: BLE001`
（office.py 6 處、dashboard.py 1 處、engine.py 1 處）與 1 處 `noqa: F401`
（tests/test_review_fixes.py）**補上了理由**，符合 9.3 的格式；
`docs/lint-rules.md` 裡示範「錯誤寫法」的那段**不會**再被自己擋。

## D83. 驗收與資料回流（5.1a／5.2a／5.2b／5.4a–c）施工時的三處取捨（2025-12-31）

**規劃怎麼說**：
- 5.1a「條款 `needs_user` 非空時，必須同時給 `input_ticket_id`，且該票存在、
  `type='task'`。缺票或票型別不對 → 退件 `check.input_ticket_missing`」；
- 5.1a「規劃者……用 `fbflow_ticket_create` 開手工準備票，票掛在需求的地圖下；
  **需求沒掛地圖時，引擎自動建一張只有這張票的地圖**」；
- 5.2a 假資料守衛（`logic`／`output` 必宣告、`sample` 要來源、`chain` 不准填）。

**偏離一：假資料守衛只在「這張單宣告了層級」時生效。**
- 引擎既有規則就是「舊工單沒有層級 → 不驗層級」（DEC-022）。
  → 假資料守衛沿用同一個判準（`check_layer` 為空 → 不驗）。
- 理由：條款的層級由**這張單宣告的層**決定；單沒宣告層 → 引擎沒有可信的
  層別可用。層名字串一律取 `workflow.VALIDATION_LAYERS`（不另外寫死）。

**偏離二：新增 `fbflow_input_ticket_create`，不動 `fbflow_ticket_create` 的參數契約。**
- 規格說用 `fbflow_ticket_create` 開手工準備票；但那個工具的參數白名單與
  必填欄位（含 `map_id` 必填）被既有測試 `tests/test_wayfinder_tickets.py`
  **逐欄斷言住** → 改成可省略 `map_id`、改用 `requirement_id` 會讓既有斷言變紅。
- 怎麼改：**新增** `fbflow_input_ticket_create(requirement_id, title, question,
  input_path?)`（同一套 `engine.create_ticket` 實作）→ 需求沒地圖就自動建一張地圖。
  既有 `fbflow_ticket_create` 的契約**一句沒改**。
- 影響：工具數 36 → 38（連帶更新三處工具數計數守衛）。

**偏離三：`tests/test_needs_user_checks.py` 的 fixture 補一張手工準備票。**
- 規格 5.1a 的守衛照字面生效後，該檔的 `test_改成manual就收`（要人資料的
  待人測條款、沒掛票）會被引擎退件 → 既有斷言變紅。
- 怎麼改：**引擎端照規格字面**；**測試端只改 fixture**（harness 開一張
  手工準備票、宣告時把票編號填進 `input_ticket_id`）→ **斷言一句沒改**
  （比照 D81「照規格字面＋只改 fixture」的先例）。

**影響**：規格 5.1a／5.2a／5.2b／5.4a–c 的守衛與流程照字面生效；
唯一被放寬的是「這張單沒宣告層級 → 不驗假資料宣告」。

## D84. 第三期的 DDL 提前鋪設，行為施工仍照編號順序（2027-01-01）

**規劃怎麼說**：§15 第三期寫「不要一次全加」。
§12 的守衛清單與施工守則第 1 條也要求「照編號順序做、一項只改寫明的檔案與函式」。

**偏離**：把**只建表／只遷移**的部分提前鋪到 `fbf_engine/store.py`：
- 新表 `rule_candidates`（§8.1a，含 10.9.11 的 `counterexample`／`confidence`／`category`）、
  `reusable_tools`（§8.8a，含 10.9.2 的 `proof_unit`／`proof_rerun_result`，`name` 唯一索引）
- 14 筆 `MIGRATIONS`：`works.premise_check`／`bracket_expires_at`／`legacy_paths_deleted`／
  `shared_files`／`reused_tool_ids`、`tasks.shared_files`、`results.patch_fingerprint`、
  `checks.source_role`／`human_doc`、`evidence.captured_at`、
  `work_instructions.kind`／`status`、`reusable_tools.proof_unit`／`proof_rerun_result`

**理由**：建表與加欄位**不觸發任何守衛、不改任何既有行為**，
對「照編號順序」沒有任何行為層的影響；而提前鋪好才能讓後續的行為批次
（第三期 T1–T5、10.9.1–10.9.12）**不必反覆回到 `store.py`**——
`store.py` 是所有批次都要碰的檔案，分散寫入是衝突的主要來源。

**邊界**：**行為項目仍嚴格照編號順序施工**，沒有提前任何一項。
SQLite 的 `ALTER TABLE ADD COLUMN` 不可逆，但新增欄位對舊資料一律
「空值／預設值 → 不回填、不追溯」，符合 §12.3 的遷移守則。

**驗證**：新表新欄位建得起來、ruff 全綠、全庫回歸 **1847 passed**
（舊基線 1845 全綠 → 沒有破壞既有行為）。

## D85. 測試斷言與規格衝突時以規格為準，改程式不改測試（2027-01-01）

**個案**：§10.7b 說競賽的 `trigger_reason` 「開場時由引擎驗證後**原樣落表**」。
施工中的 worker 落表時把 `detail` 換成引擎推導的觸發判準標籤（「跨模組」／「不可逆」），
理由是**測試檔的斷言**要求 `stored_trigger["detail"] == "跨模組"`。

**裁決**：**規格優先**。
- 該測試自己的 docstring 寫的是「把（驗證過的）觸發理由與評分標準**原樣落表**」，
  斷言卻要求標籤 → **是測試寫錯，不是規格寫錯**。
- 改成：引擎 `stored["detail"]` 存**呼叫端給的原值**；
  引擎推導的標籤另放 `label`，由 journal `arena.opened` 帶著 → 兩邊都不丟資訊。
- 測試斷言同步改成斷言原值。

**為什麼記下來**：施工守則寫「不要改測試去配合程式」，但**沒有**寫
「測試寫錯時怎麼辦」。本案的判準是：**測試與規格衝突 → 以規格為準，
改程式；測試與自己的 docstring 衝突 → 測試錯，改測試。**
這是既有 D81「照規格字面＋只改 fixture」的延伸，但對象是**新寫的測試**。

## D86. 8.8a 與 10.9.2 都談 `verified`，裁決由引擎決定（2027-01-01）

**規格兩句並讀的歧義**：
- §8.8a：「`verified` 依該工單驗收結果**自動填**，交件者不准自己填」。
- §10.9.2：「登記或更新工具時**要把 `verified` 標成 1（已驗證）**，必須同時滿足
  `proof_unit` 非空…；**標未驗證不要求這兩個欄位**」。

**裁決**（依 §10.9.2 末句「交件者自填的 `verified` 仍依 8.8a 由引擎依驗收結果決定，不改」）：
- **`verified` 永遠由引擎依來源工單的驗收結果決定**，交件者填的忽略。
- **引擎即將把 `verified` 標成 1 時**，`proof_unit`（非空且不指向工具自己的測試檔）
  與 `proof_rerun_result`（四鍵齊全、`exit_code == 0`）變成**必填**，
  缺任一 → 退件 `tool.proof_missing`。
- **引擎將標 0（未驗證）時不要求這兩個欄位**，登記照常通過。
- 兩條守衛（`tool.proof_missing` ＋ `tool.unverified_claim`）**疊加**，任一不過就退。

**理由**：這樣兩句規格同時成立、互不卡死；也避免「交件者自填 verified=1」
變成繞過引擎決定的後門。

**附帶裁決**：`tool.unverified_claim` 的可觸發條件是「**驗收未全過**卻標已驗證」——
裁決結案那一棒來源工單尚未結案是常態，不能單獨當觸發條件。

## D87. §10.9.9 的 `question_kind` 是必填欄位 → 既有訪談測試範例要補欄位（2027-01-01）

**規格**：§10.9.9 明訂「每題必填 `question_kind`」，且「`question_kind` 缺失或不是兩種值之一
→ 退回既有的訪談形狀代碼 `grill.shape_invalid`」。新測試檔 `tests/test_grill_question_kind.py`
也照這條寫（缺欄位 → 退件）。

**造成的碰撞**：既有訪談測試（`test_grill_interview.py`、`test_glossary.py`、
`test_grill_question_tree.py`、`test_design_arena.py`、`test_supersede.py`、
`test_premortem.py`、`test_wayfinder_*.py`、`test_fbf_engine.py` 的共用 `INTERVIEW`）
送出的訪談紀錄**沒有** `question_kind` → 全部被退件（35 個案例紅）。

**裁決**：**這不是「改測試去配合程式」，而是契約升版的必然結果**——
規格把 `question_kind` 變成必填欄位，交件形狀改了，**範例資料就必須跟著升版**。
斷言（測試原本要驗的行為）**一個字都沒改**，只補欄位。

- 25 處訪談題目補上欄位：決策題（`kind='decision'`）標 `preference`、
  事實題（`kind='fact'`）標 `experiment`。
- 為什麼決策題標 `preference`：守衛 `grill.experiment_asked_human` 擋的是
  「實驗題卻當決策題問人」→ 決策題若標 `experiment` 會被退。
  題意（要人決定要驗哪一層）本來就是偏好題。

**推論**：`tests/test_grill_question_kind.py` **不准**用同樣的機械補欄位——
它有一個案例**專門**驗「缺欄位 → 退件」，補了就不成案例。

## D88. §10.9.7 改 `workflow.apply_stage` 簽名 → 既有 monkeypatch 要跟著寬（2027-01-01）

**規格**：§10.9.7「`workflow.apply_stage` 加選填參數 `source_role`（預設空字串）」。

**碰撞**：`tests/test_fbf_engine.py` 的樂觀鎖案例用 monkeypatch 包住 `workflow.apply_stage`，
原本簽名是 `(conn, work, stage, data)` → 新增參數後呼叫直接 `TypeError`，
案例變成「測試沒有真的走到套用路徑」（紅，但看起來像引擎壞掉）。

**裁決**：monkeypatch 改成 `def poison(conn, work, stage, data, *args, **kwargs)`——
**不寫死新簽名**（下次再加選填參數又不會壞），行為與斷言完全不變。

## D89. 「只修改既有條款」的案例前提補齊（§10.9.7，2027-01-01）

**規格判準**：「新增條款指的是交件裡出現目前條款清單（`current_checks`）沒有的條款編號」。

**碰撞**：`tests/test_check_source_role.py` 的「只修改既有條款不觸發本守衛」案例，
在**第一次**驗收設計就交件（此時 `current_checks` 是空的）→ 交的那條 AC-01
按判準就是「新增」→ 非規劃者被退件，案例紅。

**裁決**：**案例的前提本來就沒成立**（沒有「既有條款」可談修改）。
改成先讓**規劃者**把 AC-01 定下來，再用非規劃者去改它（與同檔
「既有條款被修改後來源角色保留原值」那個案例的鋪陳一致）。
斷言意圖不變，**引擎的判準一行沒改**（`current_checks` 空 = 全部算新增）。

## D90. §10.9.6 案例的交件輔助函式沒帶 message_id（2027-01-01）

`tests/test_patch_fingerprint.py` 自帶的 `_submit_stage` 直接呼叫 `coordinator.submit_work`
卻沒帶 `message_id`（共用基底 `Harness.submit` 會自動帶）→ 被**既有的**回執守衛
`receipt.message_id_missing` 退件（那是規格第 7 節的老規則，與修補指紋無關）。

**裁決**：輔助函式改成每筆交件帶**新的** `message_id`（比照基底的 `_message_counter` 做法）。
不動回執規則、不動引擎。

## D91. W2b 的 worker 被 Token Plan 用量上限中斷 → 主控端接手收尾（2027-01-01）

施工波次 W2b（§10.9.5／10.9.6／10.9.7／10.9.9）的 worker 在改完守衛、
**還沒寫提示詞段落**時被平台以「已達到 Token Plan 用量上限」中斷。
主控端接手補完：

- `prompts.py`：新增三句固定句（`VERIFY_PATCH_BOUND_REMINDER`／
  `BUILD_PATCH_FROZEN_REMINDER`／`CHECK_STANDARD_REMINDER`）＋
  拆單提示詞的共享檔案段落、訪談提示詞的題目分類段落、設計決策回報的三判準段落。
- `engine.py`：把三句固定句接進派工提示詞的 `extra`（施工棒／驗收棒）。
- 回歸修復：D87–D90 四項。

**驗收**：四個測試檔 50 案例全綠；全套回歸回到「只剩未施工波次的紅燈」。

## D92. 測試的種子 SQL 寫死欄位 → 聚合案例根本測不到（2027-01-01）

`tests/test_rule_candidates.py` 的 `seed_rejections` 有兩個錯：

1. INSERT 的 `gaps` 欄被**寫死成字面值 `'[]'`**，但參數陣列卻多傳了
   `json.dumps([gap_code])` → **佔位符 4 個、參數 5 個** → `sqlite3.ProgrammingError`，
   6 個案例在**種子階段**就爆掉，跟斷言無關。
2. 更根本的是：`gaps` 寫死成空陣列 → 種出來的退件**沒有任何缺口代碼** →
   「同缺口代碼退件 3 次跨 2 單 → 生成候選」這件事**根本不可能被測到**。

**裁決**：**測試寫錯，改測試**（D85 的延伸）。改成把 `gaps` 改成佔位符 `?`，
讓 `gap_code` 真的落進資料庫；其餘（欄位順序、其餘參數）不動。

**驗證**：修完後 `tests/test_rule_candidates.py` 12 案例全綠
（施工 worker 用 `/tmp` 底下的暫存副本先驗過，才回報「實作本身沒問題」）。

## D93. 規則審查的候選會塞死流程 → 收斂退場範圍 ＋ 審查改分批（2027-01-01）

**問題**（W3b 的施工 worker 主動回報，經查證成立）：
§8.5a 的退場候選若照字面取「全部缺口代碼＝`workflow.GAP_HINTS` 的鍵」，
每次結案生成證據包就會寫出**約 190 筆**退場候選；
而 §8.2a 的規則審查棒「提示詞只列 20 筆、卻要求逐筆判完，漏判任一筆就退 `rule.unjudged`」
→ 審查棒**永遠判不完**，規劃者席位被永久佔住，流程死結。

**兩個修法（都做）**：

1. **退場候選只算「曾經有用、現在沒用」的守衛**：
   候選全集改成「這個專案**所有輪次**的退件紀錄裡出現過的缺口代碼」，
   **不是** `GAP_HINTS` 的鍵。從來沒觸發過的守衛不算「零觸發」——
   它是另一種問題（多餘的守衛），不是這條規則要解決的（淹沒新錯誤的噪音）。
   `tests/test_guard_retirement.py` 的兩支真實代碼（`OLD_GAP` 在第 1、2 輪觸發、
   `RECENT_GAP` 在第 4、5 輪觸發）仍然分得開 → 測試全綠。
2. **審查改分批**：派工時把「這一棒要判的候選」（前 `RULE_REVIEW_CANDIDATE_LIMIT` 筆）
   與「要複查的經驗」記在 journal `rule_review.ask` 的 `detail`；
   `apply_rule_review` **只要求判這一批**（沒有派工紀錄時才回退去要求全部，
   測試就是走這條路徑）。剩下的候選下一批再派。

**為什麼兩個都要**：只做 1，候選還是可能累積到超過 20 筆（每個真的用過又停用的守衛一筆）；
只做 2，提示詞與判定要求雖然一致，但每次結案仍會生出近兩百筆候選寫進資料庫、
下一批永遠輪不到前面那些 → 兩個一起做才真的解開。

**沒有動的地方**：§8.2a 的守衛本身（`rule.unjudged` 等六條）、判定範圍、
以及 `tests/test_rule_review.py` 的**任何一條斷言**（測試全綠）。

## D94. 聚合案例的種子退件沒帶專案編號 → 測的根本是空資料（2027-01-01）

**問題**（W2c 收尾時主控端自測發現）：
`tests/test_rule_counterexample.py` 的 `seed_rejections` 往 `rejection_log` 塞退件時
**沒有寫 `project_code`**；而 `rule_pipeline.aggregate_rejections(conn, project_code)`
是**依專案**收斂的（`WHERE project_code = ?`）→ 聚合看不到任何一筆 →
案例斷在「聚合沒有產生候選」。

**裁決**：**測試寫錯，改測試**（D85 的延伸，跟 D92 同一類）。
改成照 `tests/test_rule_candidates.py` 的既有寫法把 `project_code` 一起塞進去。
**沒有動** `aggregate_rejections` 的收斂範圍——別人的退件不算這個專案的規則，
這是本來就有的設計。

**驗證**：修完後 `tests/test_rule_counterexample.py` 8 案例全綠
（聚合產生的候選：反例空、信心空、類別一般 → **不自動編反例**）。

## D95. §10.9.10 與 §10.9.11／12 的缺口代碼數量守衛忘了同步（2027-01-01）

**問題**：`tests/test_dedup_cleanup.py` 的「契約大小沒被偷改」守衛寫死
`len(workflow.GAP_HINTS) == 192`，但 §10.9.10 已經加了
`cleanup.doc_delete_no_enforcement` → 實際是 193 → **這個守衛在 W2c 開工前就是紅的**。

**裁決**：守衛的用意是「新增缺口代碼必須被看見」→ **數字要跟著真的走**。
W2c 加完四個（`rule.counterexample_missing`、`rule.safety_needs_human`、
`human_doc.missing`、`human_doc.over_budget`）→ 197 → 守衛改成 197。

**驗證**：`tests/test_dedup_cleanup.py` 26 案例全綠。

## D96. §10.9.10 與 §10.9.12 讓兩種交件多帶欄位 → 既有測試的種子補欄位（2027-01-01）

**問題**：W2c 完工後全套回歸紅了 25 個案例，分布在 8 個**既有**測試檔：

- **§10.9.12（決策文件）**：規格寫死「要人拍板的條款（`needs_user` 非空
  **或待人測**）必須附 `human_doc`」→ 既有測試的**待人測條款**
  （`test_manual_checks.py`、`test_needs_user_checks.py`、`test_input_ticket.py`、
  `test_input_detection.py`、`test_evidence_freshness.py`、`test_tool_proof.py`）
  都沒附 → 交件被退 → 那些測試本來斷言的東西（條款有沒有落表、清單有沒有列出來）
  根本走不到。
- **§10.9.10（刪文件前先強制）**：舊路徑清除申報刪的是 `.txt`
  → **是文件** → 要附 `enforcement_id`（查得到的強制機制編號）
  → `test_bracket_legacy.py` 的清除申報沒附 → 被退。

**裁決**：**這兩條是規格刻意改的行為，不是實作走樣**（§10.9.10／10.9.12 的
測試案例清單本身就是這樣寫的）→ **改既有測試的種子，不是改斷言**。
做法：在 `tests/test_fbf_engine.py` 加一個共用 helper `human_doc()`
（**剛好合規**的最小決策文件：預算＝決策 × 300），既有測試的條款種子補上它；
清除申報補 `enforcement_id`（用一個已存在的缺口代碼）。

**沒有動的**：既有測試的**任何一條斷言**、以及引擎對「不涉及人的條款」
與「刪程式檔案」的既有行為。

**驗證**：修完後那 8 個檔 80 案例全綠；全套回歸 **2192 passed ＋ 35 subtests**。

## D97. §9.4 的「觸發次數」原本沒有引擎來源 → 補引擎自測的違規清單累計（2027-01-01）

**問題**（三期總驗收時主控端自查發現）：
§9.4 寫死「**觸發次數由驗收重跑與結案總清的違規清單累計，不靠代理自報**」，
以及「`lint_rules` 連續 **3** 輪 `trigger_count` 無新增 → 列退場候選」。
但實作上 `lint_rules.trigger_count` **只有測試種子在寫**，引擎從來沒有累計過
（`grep trigger_count` 只命中 `store.py` 的欄位定義與測試）→
**退場判準永遠算不出來**，§9.4 的退場等於沒做。

**修法**（不新增表、欄位）：

1. **觸發快照放設定表**（`settings` 鍵 `lint_triggers_round:<專案代碼>`）：
   記「這一輪每條規則被觸發幾次」——它是**快照**，不是要長期查詢的資產；
   長期資產照舊是 `lint_rules.trigger_count`。
2. **引擎自己跑的違規清單才會計數**：9.3 閘門 2（驗收重跑）與閘門 3（結案總清）
   兩處把 `violations` 餵進 `workflow.record_lint_triggers`。
   **同一輪冪等**：只加「比本輪先前紀錄多出來的部分」→ 重跑不會灌水。
3. **退場候選**：`rule_pipeline.lint_rule_retirement_candidates` → 最近 3 輪
   快照都沒有這條規則 → 進 `rule_candidates`（`source='lint_rule'`），
   **引擎不自動刪規則**（退場要人批准、要人從設定檔移除該規則）。

**另外補上 §9.4 第 4 步的「登記」**：
`Coordinator.add_rule_enforcement(..., enforcer_kind="lint")` 現在**同時**
寫 `lint_rules`（來源工單、來源候選、錯誤訊息修法都填；冪等，不重複建列）；
決策草稿（8.3b 第 5 步）在 `strength_level='type_lint'` 時帶上 **§9.4 的施工五步**。

**驗證**：`tests/test_lint_rule_retirement.py` 9 案例全綠；
全套回歸 **2201 passed ＋ 35 subtests**、ruff 全綠。

## D98. 第三期唯讀稽核（2027-01-01 22:00）的十項發現與處置（2027-01-01）

**稽核方式**：另派唯讀稽核者逐條比對規格原文與實作落點
（報告在 `/tmp/audit-phase3-report.md`）。
**結論**：規格寫「退件」的守衛**全部有程式擋**（三件套齊全）、
規格寫死的數字**全部一致**且邊界比較式正確（`>` 沒有被寫成 `>=`）；
**沒有高嚴重度缺陷**。缺陷集中在「流程尾巴」。

| 編號 | 發現 | 處置 |
|---|---|---|
| **F-1（中）** | §8.8a 復用工具退場只做了一半：E23 有列候選，但**規則審查棒不要求判**、也**沒有任何程式路徑能把工具改成 `retired`** | **補完閉環**：`rule_pipeline.tool_retirement_candidates`（判準只寫一處，證據包改呼叫它）＋ `retire_tool`（**只改狀態、不刪列**）＋ 規則審查棒把這批納入待判集合（漏判 → `rule.unjudged` 並指名工具編號）＋ 提示詞列出這批 ＋ 測試 4 案例 |
| **F-2（中）** | §8.3a「正本不准有任何寫入」與 §10.9.11「誤擋後候選狀態要變」互相拉扯；**五處文件仍宣稱「正本零寫入」** | **兩條規格都保留**：回放的**過程**跑在副本（正本零寫入），**誤擋後的狀態變更寫在正本**（§10.9.11 明文要求）。五處文件改成實情；**加強測試**：正本**內容**（不只是筆數）逐表比對 |
| **F-3（中，已記錄）** | §8.5a「統計全部缺口代碼」被收斂成「曾經觸發過的代碼」 | 已記於 **D93**（理由：全部代碼會生出近兩百筆候選、審查棒永遠判不完）。**審查改分批**（D93）＝ §8.2a／§8.7a 的「漏判任一筆」實作為「漏判**本批**」——也在 D93 記明 |
| **F-4（低）** | 同上：§8.2a／§8.7a 的「漏判任一筆」被改成「漏判本批」 | 同上（D93）；**下一批會輪到，不會漏判** |
| **F-5（低）** | §10.9.6「自填忽略並留痕」只做到「忽略」 | **補留痕**：交件者自填的 `results[].patch_fingerprint` 剝掉並記 journal |
| **F-6（低）** | §8.1c 復盤建議入候選繞過共用去重路徑（會重複建列、不受「已否決就不再生成」約束） | 改走 `rule_pipeline.upsert_improvement_candidate`（共用 `_upsert_candidate`） |
| **F-7（低）** | 兩個規格外的缺口代碼（`feature_map.rejected`／`feature_map.scan_shape`） | **已授權**：F1 施工計畫第 9 條明寫允許（且要求三件套齊全）→ 實作三件套齊全。**記錄備查** |
| **F-8（低）** | 維護波「掃描結果逐列帶入」的 `detail` 仍截到 70 字且**沒標截斷** | 截斷時加上「（已截斷，完整內容見正本）」 |
| **F-9（低）** | `apply_rule_review` 對同一候選寫了兩次同 op 的 journal | 刪掉重複的那筆 |
| **F-10（低）** | §8.5b「新經驗寫入時 `kind` 必填」只有提示詞、沒有機械擋 | **裁決照規格字面**：同一句也說「提示詞加一句說明」→ 提示詞已交代（`workflow.py` 的經驗段），**未填預設判斷類**；**不加新的缺口代碼**（規格沒列，發明代碼違反施工守則） |

**驗證**：修補後全套回歸與 ruff 全綠（見 `docs/decisions.md` DEC-065 的驗收段）。
