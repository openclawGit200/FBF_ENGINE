"""FBF ENGINE 的**平台層**：OpenCode 派工（INFORM）與 presence 查詢。

這一層只做兩件事：**把訊息送到指定的 OpenCode Session**、**查某個 Session 現在忙不忙**。
**不知道工單、不知道狀態機**——那是 `engine.py` 的事。

沿用既有、已驗證的 INFORM 通道（`opencode run --session` 指定 Session 通知，
與 `GET /api/session/active` presence 端點）。該通道來自 v1 專案，
本模組是它的移植版——**不得另造派工通道**（規格第 10 節第 2 階段）。

presence 的契約（規格第 6 節）：
- 查得到且在 active 清單裡 → `busy`
- 查得到但不在 active 清單裡 → `idle`
- **查不到 → `unknown`**（不是離線）

`unknown` 的處理是「暫緩派送」，不是「當成離線」。
把「查不到」當成「不在」會讓系統在平台故障時以為所有人都在線，反而更危險。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from . import hostterm, ocserver, prompts, workflow

#: presence 三態
BUSY = "busy"
IDLE = "idle"
UNKNOWN = "unknown"

#: 受派者的執行平台（roles.agent 的值；`claude` 走宿主終端 session）
agent_opencode = "opencode"
agent_claude = "claude"

#: **以宿主終端 handle 當 MCP 身分的 agent**。
#:
#: 席位綁在 `term_…` 上，只有對這些 agent 才有意义：它們的 MCP 連線帶著
#: `ORCA_TERMINAL_HANDLE`（host 綁定），`identity()` 認得出來 → 席位對它有效。
#:
#: OpenCode 這類宿主**用 session id 認身分**（`_meta` 的 `ai.opencode/sessionID`
#: 優先，見 `mcp_server.identity`）→ 把席位綁給它的終端 handle，等於給了一個
#: 它永遠用不了的席位（實測 2026-12-04：席位被自動認領綁成 `term_…`，
#: 那個 session 連 `fbflow_register` 都過不了）。
HANDLE_IDENTITY_AGENTS = {"claude"}

#: 宿主終端 handle 的慣用前綴（與 hostterm 一致）。
#: 角色表裡的 `session_id` 以這些開頭 → 走宿主終端送達；否則走 OpenCode 原生。
HOST_HANDLE_PREFIXES = hostterm.HOST_HANDLE_PREFIXES


def is_host_handle(session_id: str) -> bool:
    """角色表裡的 session_id 以宿主終端 handle 開頭（`term_…`）？

    那代表這個 session 不是 OpenCode 自己管理的，而是在宿主（host CLI）
    裡開著的終端；送達就用 `host terminal send`，沒有 OpenCode server 介入。
    """
    return bool(session_id) and session_id.startswith(HOST_HANDLE_PREFIXES)


def scan_host_sessions(cli: str = "") -> List[Dict[str, Any]]:
    """查目前 host CLI 管理的所有終端 session（供 auto-enroll 用）。

    與 `hostterm.scan_sessions` 同義；這裡包一層讓 engine 只倚賴 platform。
    查不到 → 空清單，不丟例外（「查不到」不是錯）。
    """
    return hostterm.scan_sessions(cli=cli)


def seat_title(role: str, short_name: str, project: str = "") -> str:
    """席位標題格式（`PLANNER/P1`；帶專案名時是 `<專案>/PLANNER/P1`）。

    **這是席位對位的唯一依據**，engine 與 hostterm 都用這一個函式，
    別各自拼字串——格式一漂移，重啟後就對不上位了。

    **帶專案名**：標題是宿主裡跨專案共用的對位依據，不帶專案名就會撞。
    """
    return hostterm.seat_title(role, short_name, project)


def parse_seat_title(title: str) -> Dict[str, str]:
    """把 tab 標題解析成 `{project, role, short_name}`（`hostterm` 的薄包裝）。"""
    return hostterm.parse_seat_title(title)


def sanitize_project_name(name: str) -> str:
    """專案名 → 可放進標題的片段（`hostterm` 的薄包裝）。"""
    return hostterm.sanitize_project_name(name)


def rename_host_session(handle: str, title: str, cli: str = "") -> bool:
    """把 host 終端的 tab 標題改成席位標題（失敗回 False，不丟例外）。"""
    return hostterm.rename(handle, title, cli=cli)


class PresenceUnknown(Exception):
    """平台查不到 presence。這**不是**離線。"""


class DispatchError(Exception):
    """派送失敗。`state` 說明是「明確失敗」還是「狀態不明」。"""

    def __init__(self, message: str, state: str = "failed", request_id: str = ""):
        super().__init__(message)
        self.state = state
        #: 宿主回的 durable request id（有的話）→ 可用來**重播觀察**（2026-12-01）。
        self.request_id = request_id or ""


# ---------------------------------------------------------------- API

def _api(endpoint: str, path: str, binary: str = "opencode", timeout: int = 30) -> Any:
    """呼叫 OpenCode 官方 API（presence 用）。

    官方語法（實測 v2.2.5）：`opencode --server <url> api GET <path>`
    ——**一定帶 `--server`**（上游原始碼 v2.2.5
    `packages/cli/src/services/server-connection.ts`）：沒帶的話 CLI 會
    `Service.ensure()` → **自動啟動一個常駐背景 server**（連帶它裡面的 MCP），
    那不是這個套件該做的事。

    端點由 `ocserver` **唯讀**探索既有 server；連不到就明確報錯
    （`PresenceUnknown`），**不要**讓 CLI 去開一個。
    """
    def run(argv, env, wait):
        result = subprocess.run(argv, capture_output=True, text=True, timeout=wait,
                                encoding="utf-8", errors="replace", env=env)
        return result.returncode, result.stdout, result.stderr

    return ocserver.api_get(endpoint, path, binary, run, PresenceUnknown, timeout)


def active_sessions(endpoint: str, binary: str = "opencode",
                    timeout: int = 5) -> List[str]:
    """回傳目前 active 的 session_id 清單。

    **只在 API 成功且格式符合契約時回傳清單**；
    查不到就丟 `PresenceUnknown`，不可用空清單代替（會把「查不到」誤判成「都沒在跑」）。

    逾時刻意設短（5 秒）：presence 只是「現在打擾它好不好」的參考，
    查不到也照送（見 `engine._flush_outbox`）——**不該為了它拖住整趟 tick**。
    """
    data = _api(endpoint, "/api/session/active", binary, timeout=timeout)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = None
        for key in ("data", "sessions", "active"):
            value = data.get(key)
            if isinstance(value, list):
                items = value
                break
            if isinstance(value, dict):
                # 實測 2.2.5：`{"data": {"ses_xxx": {"type": "running"}, ...}}`
                # → 這支端點回的是「以 session id 為鍵的物件」，不是陣列。
                items = list(value.keys())
                break
        if items is None:
            raise PresenceUnknown("OpenCode API 回應格式不符（找不到 active 清單）")
    else:
        raise PresenceUnknown("OpenCode API 回應格式不符（不是陣列也不是物件）")

    out: List[str] = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            sid = item.get("id") or item.get("sessionID") or item.get("session_id")
            if sid:
                out.append(str(sid))
    return out


def presence_of(endpoint: str, session_id: str, binary: str = "opencode") -> str:
    """某個 Session 的 presence：`busy` / `idle` / `unknown`。"""
    return presence_detail(endpoint, session_id, binary)[0]


def presence_in(active: Optional[List[str]], session_id: str) -> str:
    """用**已經查好的** active 清單判斷 presence。

    一次 tick 裡所有 outbox 指的是同一個 server → 查一次就夠，
    不用每一列都去敲一次 CLI。
    """
    if active is None or not session_id:
        return UNKNOWN
    return BUSY if session_id in active else IDLE


def presence_detail(endpoint: str, session_id: str,
                   binary: str = "opencode") -> Tuple[str, str]:
    """presence ＋ **失敗原因**（給人看的）。

    只有 `unknown` 沒說明為什麼，是最難查的一種狀況——
    「查不到」跟「平台在忙」外觀完全一樣。所以原因要帶回來。

    `endpoint` 空沒關係——`ocserver` 會去**唯讀**探索既有 server；
    探索不到才會回 unknown（並說明原因）。
    """
    if not session_id:
        return UNKNOWN, "沒有 session id"
    try:
        active = active_sessions(endpoint, binary)
    except PresenceUnknown as exc:
        return UNKNOWN, str(exc)
    return (BUSY if session_id in active else IDLE), ""


# ---------------------------------------------------------------- 派工

def send_hostterm(root: str, row: Dict[str, Any], text: str,
                  cli: str = "", wait_submit: int = 30,
                  verbatim: bool = False, timeout: int = 120) -> Dict[str, Any]:
    """把提示詞送進宿主（host CLI）管理的終端 session。

    角色表的 `session_id` 就是宿主終端 handle（`term_…`）。
    送達語義與 OpenCode 原生相容（delivered / submitted），但**沒有
    OpenCode server 介入**——draw from `hostterm` 模組。

    `verbatim=True` → **逐字輸入**（斜線指令只有這樣才會被宿主當指令執行）。
    `timeout` → 宿主 CLI 呼叫的上限（秒）；**逾時＝狀態不明，不是沒送到**。
    """
    session_id = row.get("session_id") or ""
    handle = row.get("delivery_handle") or session_id
    if not handle:
        raise hostterm.HostSendError("沒有終端 handle，無法派工", "failed")
    try:
        result = hostterm.send(handle, text, cli=cli, wait_submit=wait_submit,
                               verbatim=verbatim, timeout=timeout)
    except hostterm.HostSendError as exc:
        state = exc.state if exc.state in ("failed", "unknown") else "failed"
        raise DispatchError(str(exc), state, request_id=exc.request_id) from exc
    if result.get("state") == "failed":
        # **確定沒送達**（例：終端行程被換掉）→ 走失敗路徑（退避重送）
        # → **不要**把它當成「送出了但不確定」。
        raise DispatchError(result.get("detail") or "宿主回報這一筆沒送達",
                            "failed", request_id=result.get("request_id", ""))
    return {"state": result["state"], "channel": "host_terminal",
            "detail": result.get("detail", ""),
            # **durable receipt 一起帶出去**（2026-12-01）：
            # 引擎要把它存進 outbox，之後才能用 `observe_hostterm` 重播觀察。
            "request_id": result.get("request_id", ""),
            "process_incarnation": result.get("process_incarnation", ""),
            "observation": result.get("observation", ""),
            "stages": result.get("stages", []),
            "provider": result.get("provider", "")}


def observe_hostterm(root: str, row: Dict[str, Any], text: str, request_id: str,
                     cli: str = "", wait_submit: int = 30) -> Dict[str, Any]:
    """**重播觀察**：用同一個 request id 問宿主「剛才那一筆到底送達沒有」。

    **不會再送一次**（宿主回放結果）→ 這是「送達狀態不明」能收斂的原因。
    """
    handle = row.get("delivery_handle") or row.get("session_id") or ""
    if not handle:
        raise DispatchError("沒有終端 handle，無法觀察", "failed")
    try:
        result = hostterm.observe(handle, text, request_id, cli=cli,
                                  wait_submit=wait_submit)
    except hostterm.HostSendError as exc:
        state = exc.state if exc.state in ("failed", "unknown") else "unknown"
        raise DispatchError(str(exc), state, request_id=exc.request_id) from exc
    return {"state": result["state"], "channel": "host_terminal",
            "detail": result.get("detail", ""),
            "request_id": result.get("request_id", "") or request_id,
            "process_incarnation": result.get("process_incarnation", ""),
            "observation": result.get("observation", ""),
            "stages": result.get("stages", []),
            "provider": result.get("provider", "")}


def send_opencode(root: str, session_id: str, text: str, workdir: str = "",
                  binary: str = "opencode", wait: bool = False,
                  notif_id: str = "", timeout: int = 900,
                  endpoint: str = "") -> Dict[str, Any]:
    """把提示詞送到指定的 OpenCode Session（既有 INFORM 通道）。

    回傳：
    - `{"state": "queued", ...}` —— 原生 CLI 已啟動，尚未確認接收。
    - `{"state": "submitted", ...}` —— 同步送出成功。

    **送達狀態不明時不要重送**（規格第 6 節）：
    「通知可能已送達而回寫失敗」→ 狀態不明時先查 task／session。

    **一定帶 `--server`**（見 `_api` 的說明）：CLI 沒帶 `--server` 會自動
    啟動一個常駐背景 server——我們不要那種東西。找不到既有 server 就
    **明確失敗**（`DispatchError` state=`failed`）→ 走退避重試、最後標待人處理 ✓。
    """
    if not session_id:
        raise DispatchError("沒有 session_id，無法派工", "failed")
    if not isinstance(text, str) or not text.strip():
        raise DispatchError("提示詞是空的", "failed")

    try:
        url, password = ocserver.require(endpoint)
    except ocserver.ServerMissing as exc:
        raise DispatchError(str(exc), "failed") from exc

    argv = ocserver.cli_argv(binary, url, ["run", "--session", session_id, text])
    env = ocserver.env_for(password)
    cwd = workdir or root

    if not wait:
        logs = os.path.join(root, "inbox", ".opencode")
        os.makedirs(logs, exist_ok=True)
        logfile = os.path.join(logs, "%s.log" % (notif_id or "dispatch"))
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        with open(logfile, "ab") as output:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                cwd=cwd, creationflags=flags, env=env,
                start_new_session=(os.name != "nt"))
        return {"state": "queued", "channel": "opencode_native", "pid": proc.pid,
                "detail": "原生 CLI 已啟動，尚未確認接收；不自動重送。記錄：%s" % logfile}

    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              cwd=cwd, encoding="utf-8", errors="replace", env=env)
    except subprocess.TimeoutExpired as exc:
        raise DispatchError("OpenCode 原生 CLI 逾時（狀態不明，不重送）",
                            "unknown") from exc
    except OSError as exc:
        raise DispatchError("OpenCode 原生 CLI 啟動失敗：%s" % exc, "failed") from exc
    if proc.returncode:
        raise DispatchError("OpenCode 原生 CLI 失敗（退出碼 %d）：%s"
                            % (proc.returncode, (proc.stderr or proc.stdout)[-500:]), "failed")
    return {"state": "submitted", "channel": "opencode_native",
            "detail": "已透過原生 CLI 提交指定 Session"}


def send_to_session(root: str, row: Dict[str, Any], text: str,
                    notif_id: str = "", wait: bool = False,
                    binary: str = "opencode", endpoint: str = "",
                    verbatim: bool = False, timeout: int = 120) -> Dict[str, Any]:
    """依角色列（含 `session_id`／`delivery_handle`）送出提示詞。

    `endpoint` 空 → 由 `ocserver` 唯讀探索既有 server（**不會**自己開一個）。

    路由規則：`session_id`（或 `delivery_handle`）以宿主終端 handle
    開頭（`term_…`）→ `send_hostterm`（host CLI 終端）；否則走 OpenCode 原生
    `send_opencode`。這是**同一份 outbox、同一套狀態語義**，只是投遞媒體不同。

    `verbatim=True` → 宿主終端走**逐字輸入**（斜線指令才會被當指令執行）；
    OpenCode 原生通道沒有逐字輸入這種事 → 忽略這個旗標。
    `timeout` → 宿主 CLI 呼叫的上限（秒）；逾時＝狀態不明，不是沒送到。
    """
    session_id = row.get("session_id") or ""
    handle = row.get("delivery_handle") or session_id
    if is_host_handle(handle):
        # cli 留空 → resolve_cli 走 PATH／環境變數／macOS 應用程式內附 CLI。
        # 寫死命令名會繞過後兩層——宿主 CLI 不在 PATH 時派工必失敗。
        return send_hostterm(root, row, text,
                             cli="", wait_submit=30, verbatim=verbatim,
                             timeout=timeout)
    return send_opencode(root, session_id, text,
                         workdir=row.get("workdir") or "", binary=binary,
                         wait=wait, notif_id=notif_id, endpoint=endpoint)


# ---------------------------------------------------------------- 提示詞

def dispatch_message_id(task: Dict[str, Any], work: Optional[Dict[str, Any]] = None) -> str:
    """**這一輪的 message_id**——引擎產生，角色照抄。

    **為什麼要引擎產生**（實測 2026-11-25批次處理）：
    規則明明寫在提示詞裡（「每次交件都要新的，不可沿用上一輪」），
    agent 還是重複用了同一個 → 被引擎以 `receipt.message_reused` 退件。
    原因是**它手上沒有「新的 id」的來源**——那個 id 該來自宿主平台的訊息，
    agent 只能自己編，編錯就重複。

    所以改成：**引擎在派工時就發一個本輪 nonce**，寫進提示詞，
    agent 照抄 → 天然唯一、天然是「這一輪新產生的」。
    引擎的去重守衛照留（防偽造與重放）——但 agent 不再需要靠記憶力。

    值由 `task_id ＋ expected_version ＋ task 建立時間` 決定：
    同一棒重送 → 同一個（那是同一輪）；退件重交（版本 +1）→ 不同。
    """
    raw = "%s:%s:%s" % (
        task.get("id", ""),
        (work or {}).get("version", ""),
        task.get("created_at", ""))
    return "msg-%s" % hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]  # noqa: S324  # 理由：只用來比對內容（指紋／去重），不是安全用途


def build_dispatch_text(task: Dict[str, Any], work: Optional[Dict[str, Any]],
                        contract: Dict[str, Any], role: str,
                        extra: str = "", *,
                        skill: str = "", output_dir: str = "",
                        method_notes: Optional[List[str]] = None,
                        instructions: Optional[List[Dict[str, Any]]] = None,
                        engine_hint: str = ""
                        ) -> str:
    """組派工訊息。

    **必須包含 `task_id`**——回執核對靠它把平台訊息與這次任務對上。

    **只給「通知內容」**——哪一張單、搭配哪個專案 SKILL、產出放哪，
    以及**方法**（那些 pstack 工具真正在做的事）。

    **交件清單直接寫在訊息裡**：來源是 `workflow.stage_contract`（與守衛同一份），
    角色不必再讀別的地方才知道要交什麼。工單的**現況**（內容、驗收方式、
    既有解法）由角色自己呼叫 `fbflow_read` 查正本——提示詞不帶工作狀態。

    **本輪的 `message_id` 也由引擎發**（`dispatch_message_id()`）——
    agent 照抄就好，不必自己編（自己編會撞車，實測被退過一次）。
    """
    lines: List[str] = []
    lines.append("【FBF ENGINE 派工】")
    lines.append("task_id: %s" % task.get("id", ""))
    if work:
        lines.append("work_id: %s" % work.get("id", ""))
        lines.append("expected_version: %s" % work.get("version", ""))
    lines.append("message_id: %s" % dispatch_message_id(task, work))
    lines.append("專案 SKILL：%s" % (skill or "（未指定）"))
    if output_dir:
        lines.append("產出資料夾：%s" % output_dir)
    lines.append("")
    # **一句話指路**（2026-11-26）：正本快照與每欄規格在同一次
    # `fbflow_read` 裡 → 合成一行，兩處重複的文字省下來。
    #
    # **2026-11-30 補兩個鍵**：派工提示詞要求角色「照 PLANNER 設計好的
    # 驗收方式自檢」，卻**沒說那個驗收方式在哪**——角色於是照自己手上
    # 的舊契約交件，驗收才發現落差，一整輪施工白做（live 實測：
    # WORKER 照被取代工單的舊驗收條件施工，換新工單後契約差十幾處）。
    # `work`→`content`＝這張單的施工契約；`checks`＝PLANNER 設計的驗收條件。
    lines.append("先讀正本快照："
                 "fbflow_read(target_kind=work, target_id=%s)"
                 " → 這張單要做成什麼樣子在 `work`→`content`、"
                 "驗收條件在 `checks`、每欄規格在 `contract`→`field_specs`"
                 "（正本在磁碟上，不要靠猜）。"
                 % (work or {}).get("id", ""))
    lines.append("")
    lines.append("## 現在這一棒：要交的東西")
    lines.append("")
    lines.extend(prompts.contract_lines(contract, brief=True))
    # **「先前同類工作的經驗」的位置**：
    # 放在「要交的東西」之後、「方法」之前——先知道要做什麼，
    # 再看別人已經踩過什麼。
    # **內容等核心段組完再回填**（見下方）：先算完整核心佔多少，
    # 剩下的空間才分給 WI。**寧可少帶一條經驗，不可讓提示詞爆掉**
    # （爆掉＝整段被安全篩選擋下，角色什麼都收不到）。
    wi_slot = len(lines)
    if method_notes:
        lines.append("")
        lines.append("## 方法（怎麼做這件事）")
        # **壓成一行**（使用者裁決 2026-11-25：送進 session 的只有提示詞，
        # 工作狀態留在磁碟上）。完整方法精神在專案 SKILL 的對應段落裡。
        lines.append("- %s" % method_notes[0])
        lines.append("- 其餘方法要點見專案 SKILL 的〈方法〉段（完整內容在磁碟上）。")
    lines.append("")
    lines.append("## 怎麼交")
    lines.append("用 MCP 工具回報（不是 CLI）："
                 "fbflow_report_work(task_id, work_id, expected_version, payload, message_id)")
    lines.append("  - payload 含上面每一欄，外加 `handoff`；stage 可留空（引擎依 task_id 判斷）。")
    lines.append("  - message_id **照抄上面派工訊息裡那個**（引擎為這一輪發的）。"
                 "不要自己編，**不可沿用上一輪的**——沿用／自編會被引擎以 "
                 "receipt.message_reused 退件。")
    lines.append("  - 收到退件時版本會 +1：先用 fbflow_read 重讀再重交。")
    lines.append("")
    # **不重複貼 fbflow_read**——上面已經給過一次正本快照的讀法。
    # 這裡只補 `fbflow_status`（狀態查詢；**引擎版本落後的提醒也在那裡**）。
    lines.append("  fbflow_status()")
    if extra:
        lines.append("")
        lines.append(extra)
    # **引擎版本落後的提醒**（2026-11-26）。
    # 放**最後**：其他段的長度不受影響；而且這是「附註」性質，
    # 讀者前面的正事看完再看。
    # **不另起標題**——hint 本身以「⚠ 引擎已升版」開頭，夠清楚了，
    # 而且提示詞有字數上限，每個字都要算。
    if engine_hint:
        lines.append("")
        lines.append(engine_hint)

    # ------------------------------------------------------------ WI 回填
    # **先前的經驗（WI）**：同一批工作被拆成多張工單時，
    # 前面那張踩過的坑必須帶到後面那幾張——否則等於從零做六次。
    #
    # **回填而不是預先組裝**：核心段（要交什麼、怎麼交、收尾規則）
    # 全部組完才知道剩多少空間。WI 是 PLANNER 的自由文字、長度不可控，
    # 所以它是**唯一**可以按預算縮減的段落。
    if instructions:
        # 已經組好的內容（含尾端的引擎提醒、收尾規則）先扣掉。
        used = len("\n".join(lines)) + len(workflow.SESSION_IDLE_RULE) + 2
        heading = "## 先前同類工作的經驗（別重蹈）"
        # **回填時實際插入的是什麼**（2026-12-31 第二期修）：
        # `["", heading] + picked` → 空行＋換行（2）＋標題＋換行（1）
        # ＋每一行經驗＋換行。
        # **這段以前少算了 2 個字元**（空行與它的換行）→
        # 最壞情境剛好塞滿時，提示詞會變成 `PROMPT_LIMIT + 1` →
        # 上限形同虛設（整段被安全篩選擋下，角色什麼都收不到）。
        # 這裡把固定成本先從預算扣掉，預算就與實際插入成本一致。
        fixed = len(heading) + 3
        budget = workflow.PROMPT_LIMIT - used - fixed
        picked: List[str] = []
        for item in instructions:
            problem = workflow.distill_instruction_text(item.get("problem", ""))
            solution = workflow.distill_instruction_text(item.get("solution", ""))
            line = "- **%s** → %s" % (problem, solution)
            # 標題與空行的成本已經在上面扣掉了；這裡只算這一行自己的。
            cost = len(line) + 1
            if cost > budget:
                break
            budget -= cost
            picked.append(line)
        if picked:
            lines[wi_slot:wi_slot] = ["", heading] + picked
    return "\n".join(lines)
