# 外接磁碟被強制卸載 → fbf-engine MCP 行程 SIGBUS 崩潰（2026-12-25）

## 現象

`~/Library/Logs/DiagnosticReports/` 裡有 **5 份同一簽章的 Python 崩潰報告**：

| 時間 | PID | 父行程 | 存活 | 肇因（Kernel Triage） |
|---|---|---|---|---|
| 2026-12-24 18:41:48 | — | claude 32463 | 24 分 | backing vnode was force unmounted |
| 2026-12-24 19:13:52 | — | claude 33426 | 55 分 | 同上 |
| 2026-12-24 19:14:50 | — | claude 33722 | 54 分 | 同上 |
| 2026-12-24 20:15:54 | — | claude 33622 | 116 分 | 同上 |
| 2026-12-25 10:38:36 | 12317 | claude 33426 | 38 分 | 同上 |

崩潰點全部落在**同一條呼叫鏈**：

```
Thread 1 Crashed:
  libsqlite3.dylib  walIndexTryHdr → walIndexReadHdr → walTryBeginRead
                   → sqlite3PagerSharedLock → btreeBeginTrans → sqlite3_step
  _sqlite3.cpython-39-darwin.so
```

例外型態：`EXC_BAD_ACCESS (SIGBUS)`、`KERN_MEMORY_ERROR`、
`Termination Reason: Bus error: 10`。

Kernel Triage 一行講清楚根因：

> `VM - (arg = 0x0) Object has no pager because the backing vnode was force unmounted`

## 肇因鏈

1. 那幾個行程是 **`fbf-engine` MCP server**，不是別的東西：
   `ps eww` 顯示 `FBF_PROJECT_ROOT=/Volumes/workplace/project/預設專案/NEXTFLOW-MVP`，
   而且 PID 12321／12328 是崩潰者 12317 的**同一批兄弟行程**（都由 claude 在
   10:00:43 啟動）。
2. `FBF_ENGINE` 的 `store.py` 用 **SQLite WAL**（`PRAGMA journal_mode = WAL`）。
3. 該專案的 DB 在**外接磁碟**上 → 磁碟被系統**強制卸載**（fsck 修復）→
   行程再讀 WAL 索引時，該 vnode 已經沒有 pager → 讀到無效映射 → **SIGBUS**。

**關鍵點：這不是 Python 的 bug，也不是 sqlite 的 bug。**
行程用 `kill -TERM` 收不到，必須自己察覺「檔案不見了」才不會走進無效映射。
macOS 的強制卸載會讓「開著檔案的行程」直接踩到已失效的 vnode。

## 為什麼是 Python 3.9

崩潰行程的 interpreter 是
`/Library/Developer/CommandLineTools/.../Versions/3.9/.../Python`（系統的 3.9.6），
不是引擎慣用的 `/opt/homebrew/bin/python3.10`。

原因：**外接磁碟上各專案的 `.mcp.json` 還寫著舊的 command**
`/Library/Developer/CommandLineTools/usr/bin/python3`。本機正本的 `.mcp.json`
在 2026-12-25 的搬移作業中已升成 `python3.10`，磁碟上的副本沒有跟著改。

（interpreter 版本不是崩潰原因——3.10 一樣會崩。真正的兩根因是
**DB 在會被強制卸載的磁碟上** ＋ **行程沒有失聯偵測**。）

## 2026-12-25 已處理的部分

1. **關掉兩個仍盯著磁碟的 MCP 行程**（PID 12321、12328，
   `FBF_PROJECT_ROOT` → 外接磁碟）。處理後實測：
   - 全機沒有任何行程持有 `/Volumes/workplace` 下的檔案；
   - 全機沒有任何 `fbf_engine.mcp_server` 的 `FBF_PROJECT_ROOT` 指向磁碟。
2. **外接磁碟上 NEXTFLOW-MVP 副本的 `.mcp.json` 改指本機正本**
   （`FBF_PROJECT_ROOT` → `~/Documents/預設專案/NEXTFLOW-MVP`，
   `command` → `/opt/homebrew/bin/python3.10`；原檔已備份為
   `.mcp.json.bak-20261225-104345`）。下次在那個資料夾開 session，
   不會再啟動一個讀磁碟 DB 的行程。
3. **引擎端的三道閘（DEC-057）**：
   - 專案結案 → 寫標記 ＋ 解除綁定 → 引擎不再去找那個專案；
   - 正本路徑讀不到 → **明確報錯**（`store.StoreUnavailable`），
     不再走進失效的 vnode；
   - resident 遇到磁碟失聯**不熄火**（磁碟回來就能自己接上）。

## 還沒處理（等裁決）

磁碟上還有 5 個**封存專案**的 `.mcp.json` 指向磁碟自己的 DB
（`中國法律智能知識庫` 20MB、`客戶產品搜尋網站` 15MB、`客戶目錄分析` 2.8MB、
`產品各市場快速研究3` 384K、`電商網站分析` 1.9MB）。它們的 DB **只存在於磁碟上**，
沒有本機副本可用來改指。

只要沒有人在那幾個資料夾開 session，它們就不會動——但這是「靠沒人碰」，
不是「靠機制」。

**根治方向（self-heal，待裁決）**：讓引擎在存取 DB 前先確認檔案系統還在
（例如檢查專案根是否仍可列舉、DB 檔是否仍存在），一旦發現磁碟失聯就
**明確回報「磁碟未掛載」而不是繼續讀**，讓 MCP 工具回一個人話錯誤給使用者，
而不是讓行程爆掉。位置規則（DEC-055）已把「進行中的專案」搬回本機，
這條路徑能消掉進行中專案的風險；封存專案則可選擇「不啟動」或「優雅降級」。

> **2026-12-25 更新**：上面那段的「明確回報而不是繼續讀」**已實作**（DEC-057）：
> `store.tx` 交易前先問「正本路徑還讀得到嗎」，讀不到就拋
> `StoreUnavailable` → CLI 回「磁碟可能沒掛載，掛回去再跑一次」。
> 剩下的是「**磁碟回來後自動接上並繼續推進**」那一段（目前 resident 會自己
> 重試，但 tick 不會主動重新綁定磁碟上的專案）。
