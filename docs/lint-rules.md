# 靜態檢查修法說明（lint-rules）

> **這份文件給誰看**：跑 `ruff check` 的人（代理與人）。
>
> **為什麼要有這份文件**：ruff 的內建訊息只會說「這行有問題」，不會說「這個專案怎麼寫才對」。
> 照著 ruff 的訊息猜，最常猜成「加一條 `# noqa`」——那是把紅燈變成裝飾，不是修好。
> 所以每一條啟用規則都有一節，寫清楚**本專案的正確寫法**。
>
> **查法**：先看 ruff 報的代碼 → 在本文件找同一代碼的小節 → 照正確寫法改。
> **不要用豁免繞過**：豁免必須附理由（見下方「豁免註解格式」），
> 而且豁免數進證據包 E20，連續上升會被標成濫用警告。
>
> **設定檔**：`pyproject.toml`（本文件與它由 `tests/test_lint_rules.py` 綁在一起——
> 設定檔多一條 `select`，這裡少一節，那條測試就紅）。

## 命令

```bash
# 檢查引擎自身（引擎倉庫根目錄）
uvx ruff check fbf_engine/ fbf.py tests/

# 只看某一類（例：只看安全類）
uvx ruff check fbf_engine/ fbf.py tests/ --select S

# 自動修安全可修的項目（會改行為的項目不會被自動改）
uvx ruff check fbf_engine/ fbf.py tests/ --fix
```

## E9 — 語法錯誤、縮排錯誤

**檢查什麼**：pycodestyle 的致命級（E9xx）。語法錯誤（E999）、編譯期錯誤（E902）。
這是最低底線——程式跑不起來，後面所有規則都沒意義。

**正確寫法**：

```python
def read_config(path: str) -> dict:
    """讀設定檔；讀不到就回空字典。"""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
```

**錯誤範例**：

```python
def read_config(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh     # 少一個冒號 → E999
        return json.load(fh)
```

## F — 未用匯入、未定義名稱、重複定義

**檢查什麼**：pyflakes。F401 未用匯入、F811 重複定義、F821 未定義名稱、F841 未用變數。
這是代理最常留的殘骸：改到一半的匯入、刪到一半的變數。

**正確寫法**（真的用到的才留）：

```python
import json
import os

from . import store          # 這個檔案真的會用到 store
```

**錯誤範例**（改到一半留下的殘骸）：

```python
import json                 # 這個檔案根本沒用到 json
import os                   # 這個檔案根本沒用到 os

from . import store          # 用得到，沒問題
from . import compact        # 沒用到 → F401
```

重複定義（F811）也是同一類：刪掉舊的那份，不要留兩個同名。

```python
def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def now() -> str:            # F811：同一個名字定義兩次
    return store.now()
```

## B — 常見錯誤寫法

**檢查什麼**：flake8-bugbear。B006 可變預設參數、B007 未使用的迴圈變數、
B904 `raise` 沒有 `from`、B905 `zip` 沒帶 `strict=`。抓的是真錯誤，不是風格。

**正確寫法**：

```python
def merge(defaults: dict, overrides: dict | None = None) -> dict:
    out = dict(defaults)
    if overrides:
        out.update(overrides)
    return out


def host_ready(host: str) -> bool:
    try:
        return probe(host)
    except HostUnavailable as exc:
        raise HostUnavailable("宿主 %s 不可用" % host) from exc   # B904：保留原因


for name, port in zip(names, ports, strict=True):                # B905：長度不符就爆
    connect(name, port)
```

**錯誤範例**：

```python
def merge(defaults: dict, overrides: dict = {}) -> dict:   # B006：預設值不要用可變物件
    defaults.update(overrides)
    return defaults


def host_ready(host: str) -> bool:
    try:
        return probe(host)
    except HostUnavailable:
        raise HostUnavailable("宿主 %s 不可用" % host)      # B904：原因被吞掉


for name in names:                                        # B007：i 沒用到
    connect(name, port)
```

## BLE — 裸例外與盲目捕捉

**檢查什麼**：BLE001 捕捉 `Exception` 或更寬的型別而沒有重新raise或處理。
引擎會呼叫外部派工、外部 CLI、外部資料庫，**不能因為一個來源壞掉就讓整條流程死掉**，
所以本專案到處都有 `except Exception`。但每一處都要講清楚為什麼能吞。

**正確寫法**（接住、記下、繼續）：

```python
try:
    report = coordinator.status()
except Exception as exc:   # noqa: BLE001  # 理由：正本讀不到就記錯誤：下一輪再試，不讓協調器死掉
    log.warning("讀狀態失敗：%s", exc)
    report = None
```

**錯誤範例**（無聲吞掉，出錯時沒人知道）：

```python
try:
    report = coordinator.status()
except Exception:          # BLE001：錯了沒人知道，流程看起來還好
    pass
```

**本專案的判準**：能不能縮小成具體例外型別？能就縮（`except (TypeError, ValueError)`），
不能就加豁免註解並寫理由。**理由要寫「為什麼這裡吞掉是安全的」**，不是重述程式碼。

## S — 安全問題

**檢查什麼**：bandit。S104 綁 `0.0.0.0`、S105 寫死密碼形狀、S110 `except: pass`、
S324 弱雜湊、S608 SQL 組字串。引擎會執行外部派工，這是安全底線。

**正確寫法**：

```python
# S104：預設綁 127.0.0.1，要對外開放由使用者明確指定
host = "127.0.0.1" if self.host in ("", "0.0.0.0") else self.host

# S105：這是環境變數名，不是密碼
ENV_SESSION_TOKEN = "FBF_SESSION_TOKEN"

# S324：只用來比對內容（指紋／去重），不是安全用途
anchor = "WU%s" % hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

# S608：表名／欄位名是程式內部常數；資料值一律用參數佔位
conn.execute("UPDATE %s SET version = version + 1 WHERE id = ?" % table, (row_id,))
```

**錯誤範例**：

```python
host = "0.0.0.0"                                        # S104：預設不該對外開放
token = "fbf-live-token-8f2a1c"                        # S105：寫死的密碼
digest = hashlib.md5(raw.encode("utf-8")).hexdigest()   # S324：弱雜湊
conn.execute("SELECT * FROM works WHERE id = '%s'" % user_input)   # S608：值直接拼進 SQL
```

**S608 的判準**：SQL 裡**表名／欄位名**用程式內部常數拼接可以（要加豁免註解寫明），
**資料值**一律用 `?` 佔位 → 資料值絕不拼接。

## T20 — 除錯列印殘留

**檢查什麼**：T201 `print(...)` 留在正式程式裡。CLI 的輸出**是它的工作**，
但程式碼裡的 `print` 是除 debug 殘留。

**正確寫法**（CLI 端 `fbf.py` 可以 print；引擎端用 logger）：

```python
# fbf.py（CLI）：輸出就是它的工作
print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201  # 理由：CLI 的輸出就是它的工作（這裡是給人看的結果）

# fbf_engine/ 引擎端：用 logger，不要 print
logger.info("派工 %s → %s", work_id, session_id)
```

**錯誤範例**：

```python
# fbf_engine/engine.py 裡留著
print("DEBUG: 這裡進來了")     # T201：除錯殘留，出貨前要清掉
```

## FIX — 待辦標記無編號

**檢查什麼**：FIX001 `TODO`、FIX002 `FIXME` 沒掛編號。
待辦不是不能用，**是要有人負責**——每個待辦都要掛到工單編號或問題編號。

**正確寫法**：

```python
# TODO(W-014): 宿主 CLI 回應格式改版後要跟著改解析
def parse_host_output(raw: str) -> dict:
    ...
```

**錯誤範例**：

```python
# TODO: 之後再處理
def parse_host_output(raw: str) -> dict:
    ...
```

**本專案的判準**：待辦要嘛掛編號，要嘛開工單。寫「之後再處理」等於沒有主人。

## TRY004 — 例外型別誤用

**檢查什麼**：型別不對時應該 `raise TypeError`，不該用 `ValueError` 硬塞。
錯誤處理形狀一致，呼叫端才知道要接哪一個。

**正確寫法**：

```python
if not isinstance(depends_on, list):
    raise TypeError("depends_on 必須是工單 ID 陣列")


try:
    items = parse(payload)
except (TypeError, ValueError) as exc:     # 兩種都接住，形狀一致
    log.warning("解析失敗：%s", exc)
```

**錯誤範例**：

```python
if not isinstance(depends_on, list):
    raise ValueError("depends_on 必須是工單 ID 陣列")   # TRY004：型別問題不是值問題


try:
    items = parse(payload)
except ValueError:                        # 只接 ValueError → TypeError 直接往上炸
    log.warning("解析失敗")
```

## PERF — 明顯效能反模式

**檢查什麼**：PERF401 用 `append` 在迴圈裡組陣列（該用串接或 comprehension）、
PERF402 手動迴圈做 `for` 該做的事。抓的是明顯低效，不是微最佳化。

**正確寫法**：

```python
names = [work.title for work in works if work.status == "closed"]
```

**錯誤範例**：

```python
names = []
for work in works:
    if work.status == "closed":
        names.append(work.title)      # PERF401：用 comprehension
```

## 忽略清單（`ignore`）與理由

忽略是**看不見的決定**——沒有理由就等於偷偷關掉一盞燈。要加新的忽略，
要走規則生長管線（§9.4）並附理由，不准在這裡偷加。

| 代碼 | 理由 |
|---|---|
| `S101` | 測試與斷言合法——`assert` 是測試本身的一部分，不是殘骸 |
| `S603` | 引擎本來就要呼叫外部程序，逐處審查靠豁免理由 |
| `S607` | 同上 |
| `B008` | 既有寫法相容 |

另有**逐檔豁免**（`[tool.ruff.lint.per-file-ignores]`）：

```toml
[tool.ruff.lint.per-file-ignores]
"tests/*" = ["S", "T20"]
```

測試裡的 `assert` 與列印是測試本身的一部分，不是殘骸。

## 豁免註解格式

逐行豁免**必須附理由**，格式寫死：

```python
# 正確寫法：代碼 + 理由
anchor = "WU%s" % hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]  # noqa: S324  # 理由：只用來比對內容（指紋／去重），不是安全用途

# 錯誤寫法：沒有理由 → 豁免守衛會退件（lint.waiver_no_reason）
anchor = "WU%s" % hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]  # noqa: S324
```

**理由要寫「為什麼這裡可以這樣寫」，不是重述程式碼。**
駁回理由：「正本讀不到就記錯誤：下一輪再試，不讓協調器死掉」——這是理由；
「這裡用 except」——這只是重述。

豁免不是免費的：豁免數與新增豁免數進證據包 E20，連續 2 輪上升且規則數未升，
會被標成**豁免濫用警告**。所以「先豁免再說」不是出路——
先想辦法改到能通過。

## 靜態檢查與缺口代碼守衛的分工

同一件事**不准兩邊都擋**：

- **缺口代碼守衛**（`fbf_engine/workflow.py` 的 `GAP_HINTS`）管**交件形狀**：欄位缺不缺、證據有沒有、狀態對不對。
- **靜態檢查**（本文件）管**程式碼寫法**：匯入、例外、危險函式。

判準一句話：**看交件內容就能判的進守衛，要讀程式碼才判得出來的進靜態檢查。**
