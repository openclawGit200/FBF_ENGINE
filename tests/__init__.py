"""FBF ENGINE 的測試套件。

**測試輸出本身也固定 UTF-8**：Windows 預設主控台編碼是 cp950，
用工具讀測試結果（agent、CI log）時中文測試名會變成亂碼。
輸出格式不該由字碼頁決定。

**測試不碰真的宿主**：引擎判「這個席位真的閒著嗎」會去問宿主的終端
（`hostterm.tui_idle`）——那是**真的 CLI 呼叫**，慢而且會打擾使用者正在做的事。
所以整個測試套件一律把它換成「查不到」（`unknown`）。
需要它的測試自己用 `mock.patch.object` 換成想要的答案。
"""
import os
import sys

for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if _reconfigure is None:
        continue
    try:
        _reconfigure(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        pass

from fbf_engine import hostterm as _hostterm  # noqa: E402

#: 測試裡的終端閒置探針：**一律查不到**（不碰真的宿主 CLI）。
_hostterm.tui_idle = lambda *args, **kwargs: _hostterm.UNKNOWN


#: **AppleDouble 副作用檔**（macOS 在 exFAT 等非原生磁碟上產生）。
#:
#: 檔名是 `._` 開頭的原檔名（`._hostterm.py` ← `hostterm.py`）。
#: 它們是二進位資源分岔，不是原始碼，但**副檔名跟原檔一樣**（`.py`）——
#: 任何「列出目錄、挑副檔名」的掃描都會把它撈進去，然後解碼爆掉
#: （UnicodeDecodeError）或把垃圾當成套件內容掃。
#:
#: 檔案系統層的根因在磁碟格式，測試這邊只能擋；所以所有掃描都用這裡的判斷。
def is_sidecar(name: str) -> bool:
    """這個檔名是不是 AppleDouble 副作用檔？"""
    return os.path.basename(name).startswith("._")
