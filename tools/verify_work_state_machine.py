#!/usr/bin/env python3
"""工單狀態機的**形式驗證檢查**（2026-12-31 完整規劃 10.5b）。

**這是「可重跑的檢查」**：把工單狀態機的三條關鍵性質做成窮舉枚舉——
每個工單狀態 × 被取代與否 × 開著的棒次數（0 到 2）× 每個目標狀態——
逐一代入 `fbf_engine.workflow` 的兩個純函式核對。

**為什麼這支程式自己帶一份判準**：`workflow.WORK_TRANSITIONS` 是**被檢查的對象**。
拿它當判準等於「用壞掉的尺量東西」——尺壞了也量不出來。
所以本檔另帶一份 `ORACLE_TRANSITIONS`（狀態機的樣子抄一份），
兩邊不一致就是反例。

**能失敗示範**（`--can-fail-demo`）：在**記憶體裡**故意弄壞對應的規則
（改壞 `WORK_TRANSITIONS` 或換掉 `dispatchable`），再跑**同一套**枚舉——
必須抓到反例、印出來、以非零結束碼結束。
**弄壞只發生在本行程的記憶體裡，不改動任何檔案。**

用法（指令形狀寫死，三條一條一個性質）：

    python3 tools/verify_work_state_machine.py --check closed_terminal
    python3 tools/verify_work_state_machine.py --check superseded_not_dispatchable
    python3 tools/verify_work_state_machine.py --check one_open_task

能失敗示範：

    python3 tools/verify_work_state_machine.py --can-fail-demo closed_terminal
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Dict, List, Tuple

#: **匯入的是「這支檢查程式自己所在專案」的引擎碼**——
#: 本檔放在 `tools/` 下 → 上一層就是專案根目錄。
#: 檢查的是那個專案的 `fbf_engine/workflow.py`，不是任何一份快取。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from fbf_engine import workflow  # noqa: E402  # 理由：要先調整 sys.path 才能匯入

#: **本檔自帶的判準**（狀態機的樣子抄一份；**不從引擎的表讀**）。
#:
#: **這份抄本就是錨點的價值所在**：引擎改了狀態機，這裡對不上 →
#: 檢查紅 → 要嘛改引擎（並更新這份抄本），要嘛確定是刻意的變更。
ORACLE_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "backlog": ("design",),
    "design": ("acceptance_design",),
    "acceptance_design": ("build",),
    "build": ("verify",),
    "verify": ("adjudicate",),
    "adjudicate": ("closed", "rework_design"),
    "rework_design": ("rework_acceptance_design",),
    "rework_acceptance_design": ("rework_build",),
    "rework_build": ("verify",),
    "closed": (),
}

#: 已結案的狀態字面（抄本，不用引擎的常數——引擎的常數也是被檢查的對象）。
CLOSED_STATE = "closed"

#: 開著的棒次數枚舉範圍（規劃寫死：0 到 2）。
OPEN_TASK_COUNTS = (0, 1, 2)

#: 性質名稱 → 說明（一句話，印在通過訊息裡）。
PROPERTY_NAMES = {
    "closed_terminal": "工單一旦結案，任何交件都不能再讓它轉移到其他狀態。",
    "superseded_not_dispatchable": "已被取代的工單永遠不會被派工。",
    "one_open_task": "同一張工單同時最多只有一棒開著。",
}


def _all_states() -> List[str]:
    """**引擎有的狀態 ＋ 判準有的狀態**（聯集）。

    多出來的狀態＝判準沒涵蓋 → 那是反例（錨點不完整），
    不能靜靜跳過（跳過＝那個狀態從此沒人管）。
    """
    engine_states = set(getattr(workflow, "WORK_STATES", {}) or {})
    return sorted(set(ORACLE_TRANSITIONS.keys()) | engine_states)


def _counterexample(text: str) -> str:
    return "COUNTEREXAMPLE: %s" % text


def _say(text: str) -> None:
    """印一行。

    **這支程式的輸出就是它的介面**——引擎要從輸出裡取反例原文存進
    `can_fail_demo.counterexample`，所以不能改用別的輸出管道。
    """
    print(text)  # noqa: T201  # 理由：檢查程式的標準輸出就是它的介面（反例原文）


# ---------------------------------------------------------------- 檢查

def check_closed_terminal() -> List[str]:
    """**已結案就是終點**——結案後的工單不能再轉移到任何狀態。

    順帶核對 `can_transition` 與本檔自帶判準一致
    （判準不一致也是反例：引擎的轉移表被改過了）。
    """
    problems: List[str] = []
    states = _all_states()
    for from_state in states:
        if from_state not in ORACLE_TRANSITIONS:
            problems.append(_counterexample(
                "狀態 %s 不在本檢查的判準裡（錨點沒涵蓋這個狀態）" % from_state))
            continue
        for to_state in states:
            actual = bool(workflow.can_transition(from_state, to_state))
            expected = to_state in ORACLE_TRANSITIONS[from_state]
            if actual == expected:
                continue
            if from_state == CLOSED_STATE:
                problems.append(_counterexample(
                    "起始狀態=%s 目標狀態=%s 預期=不可轉移 實際=可轉移"
                    "（已結案的工單不准再轉移）" % (from_state, to_state)))
            else:
                problems.append(_counterexample(
                    "起始狀態=%s 目標狀態=%s 預期=%s 實際=%s"
                    % (from_state, to_state,
                       "可轉移" if expected else "不可轉移",
                       "可轉移" if actual else "不可轉移")))
    return problems


def check_superseded_not_dispatchable() -> List[str]:
    """**被取代的工單永遠不會被派工**。"""
    problems: List[str] = []
    for state in _all_states():
        for superseded in ("", "W-999"):
            for count in OPEN_TASK_COUNTS:
                actual = bool(workflow.dispatchable(state, superseded, count))
                expected = (state != CLOSED_STATE and not superseded and count == 0)
                if actual == expected:
                    continue
                problems.append(_counterexample(
                    "起始狀態=%s 條件=superseded=%s 開著的棒次=%d "
                    "預期=%s 實際=%s"
                    % (state, superseded or "(無)", count,
                       "可派工" if expected else "不可派工",
                       "可派工" if actual else "不可派工")))
    return problems


def check_one_open_task() -> List[str]:
    """**同一張工單同時最多只有一棒開著**（開著一棒就不再派第二棒）。"""
    problems: List[str] = []
    for state in _all_states():
        for superseded in ("", "W-999"):
            for count in OPEN_TASK_COUNTS:
                actual = bool(workflow.dispatchable(state, superseded, count))
                expected = (state != CLOSED_STATE and not superseded and count == 0)
                if actual == expected:
                    continue
                problems.append(_counterexample(
                    "起始狀態=%s 條件=superseded=%s 開著的棒次=%d "
                    "預期=%s 實際=%s"
                    % (state, superseded or "(無)", count,
                       "可派工" if expected else "不可派工",
                       "可派工" if actual else "不可派工")))
    return problems


CHECKS = {
    "closed_terminal": check_closed_terminal,
    "superseded_not_dispatchable": check_superseded_not_dispatchable,
    "one_open_task": check_one_open_task,
}


# ---------------------------------------------------------------- 能失敗示範

def break_rule(property_name: str) -> str:
    """**在記憶體裡故意弄壞對應的規則**。回傳一句話說明弄壞了什麼。

    **只改本行程的記憶體**——不寫任何檔案、不動引擎的磁碟內容。
    """
    if property_name == "closed_terminal":
        # 把已結案的合法轉移改成可以轉到設計中。
        workflow.WORK_TRANSITIONS[CLOSED_STATE] = ("design",)
        return "把已結案（closed）的合法轉移改成可以轉到 design"
    if property_name == "superseded_not_dispatchable":
        # 把「被取代就不派工」放行。
        def broken_by_superseded(state, superseded_by, open_task_count):
            return state != CLOSED_STATE and open_task_count == 0
        workflow.dispatchable = broken_by_superseded
        return "把派工判定的「被取代就不派」拿掉（只看狀態與棒次數）"
    # one_open_task：把「已經有棒開著就不再派」拿掉。
    def broken_by_open_task(state, superseded_by, open_task_count):
        return state != CLOSED_STATE and not superseded_by
    workflow.dispatchable = broken_by_open_task
    return "把派工判定的「棒還開著就不再派」拿掉（只看狀態與取代）"


# ---------------------------------------------------------------- 進入點

def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        description="工單狀態機的形式驗證檢查（窮舉枚舉）")
    parser.add_argument("--check", choices=sorted(CHECKS),
                        help="跑哪一條性質的正常模式")
    parser.add_argument("--can-fail-demo", choices=sorted(CHECKS),
                        help="能失敗示範模式：故意弄壞規則後重跑，必須抓到反例")
    args = parser.parse_args(argv)

    if not args.check and not args.can_fail_demo:
        parser.print_help()
        return 2
    if args.check and args.can_fail_demo:
        _say("一次只能跑一種模式。")
        return 2

    if args.can_fail_demo:
        property_name = args.can_fail_demo
        variant = break_rule(property_name)
        _say("VARIANT: %s" % variant)
        problems = CHECKS[property_name]()
        if not problems:
            _say("DEMO_FAILED: 故意弄壞之後檢查程式沒抓到反例——這條檢查抓不到壞程式。")
            return 2
        for line in problems:
            _say(line)
        return 1

    property_name = args.check
    problems = CHECKS[property_name]()
    if problems:
        _say("FAIL: %s" % PROPERTY_NAMES[property_name])
        for line in problems:
            _say(line)
        return 1
    _say("PASS: %s" % PROPERTY_NAMES[property_name])
    _say("檢查通過：%s" % PROPERTY_NAMES[property_name])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
