"""守門測試：**回執核對的 transcript 判定**（2026-12-04，live 實測的 bug）。

**這個 bug 讓明明已交件的單動不了**：Claude Code 的 transcript 尾端會多寫一行
`type="last-prompt"` 的 metadata（內容是**整段派工提示詞**，含 task_id），
而且它排在 assistant 回覆**之後**。

舊版 `hostterm.transcript_verdict` 把「**最後**一列含 task_id 的行」當成
「提及點」→ 提及點被推到 assistant 回覆之後 → 判定「尚未看到 assistant 回覆」
→ 引擎每 30 秒重查、每 30 秒判 `receipt.unverified` → 10 分鐘後標
`receipt_timeout`、工單停等人 → **W-002 在 18:22 交件，卡到 18:37 還動不了**，
連帶把 depends_on 它的 **W-004 一起卡死**。

**不能壞的三件事**：
1. `mentioned`：檔裡**任何列**出現 task_id 就算（metadata 也算——它確實證明
   這張任務被記錄過）。
2. `answered`：提及點取**第一次出現在對話列**的提及；之後有 assistant 回覆
   （或提到的那行本身就是 assistant）才算已回覆。
3. metadata 列（`last-prompt`／`api-request-blob`／`attachment`）**不得**
   當作提及點。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fbf_engine import hostterm  # noqa: E402

TASK = "T-000008"


def _user(text):
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}},
                      ensure_ascii=False)


def _assistant(text):
    return json.dumps({"type": "assistant",
                       "message": {"role": "assistant",
                                   "content": [{"type": "text", "text": text}]}},
                      ensure_ascii=False)


def _last_prompt(text):
    """Claude Code transcript 尾端的那種 metadata 列（**角色不是** user/assistant）。"""
    return json.dumps({"type": "last-prompt", "lastPrompt": text}, ensure_ascii=False)


class TranscriptVerdictTests(unittest.TestCase):
    """`hostterm.transcript_verdict`。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-verdict-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "t.jsonl")

    def _write(self, lines):
        with open(self.path, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")

    def test_metadata_tail_after_the_reply_still_counts_as_answered(self):
        """**守門重點**：尾端的 last-prompt metadata 不得讓判定翻成 False。

        這是 live 的 W-002 現況：派工（user）→ assistant 回覆 → 交件呼叫 →
        尾端 last-prompt metadata → 舊版判定 answered=False。
        """
        self._write([
            _user("【FBF ENGINE 派工】task_id: %s work_id: W-002" % TASK),
            _assistant("席位接上了，這一棒我來做。"),
            _assistant("交件成功，submission S-000006。"),
            _last_prompt("【FBF ENGINE 派工】 task_id: %s work_id: W-002" % TASK),
        ])
        verdict = hostterm.transcript_verdict(self.path, TASK)
        self.assertTrue(verdict["mentioned"], verdict)
        self.assertTrue(verdict["answered"], verdict)

    def test_prompt_without_any_reply_is_not_answered(self):
        """派工进去了但沒有回覆 → 不得算已回覆（不能放水）。"""
        self._write([
            _user("【FBF ENGINE 派工】task_id: %s" % TASK),
            _last_prompt("【FBF ENGINE 派工】 task_id: %s" % TASK),
        ])
        verdict = hostterm.transcript_verdict(self.path, TASK)
        self.assertTrue(verdict["mentioned"], verdict)
        self.assertFalse(verdict["answered"], verdict)

    def test_metadata_only_counts_as_mentioned_but_not_answered(self):
        """只有 metadata 提到 → mentioned=True、answered=False。

        `mentioned` 是「這張任務被記錄過」的證據（用於送達判定）；
        `answered` 需要**對話**才算。
        """
        self._write([_last_prompt("task_id: %s" % TASK)])
        verdict = hostterm.transcript_verdict(self.path, TASK)
        self.assertTrue(verdict["mentioned"], verdict)
        self.assertFalse(verdict["answered"], verdict)

    def test_agent_mentioning_the_task_itself_is_answered(self):
        """agent 自己回報 task_id（那行本身就是 assistant）→ 算已回覆。"""
        self._write([
            _assistant("T-000008 已交，payload 送出。"),
            _last_prompt("task_id: %s" % TASK),
        ])
        verdict = hostterm.transcript_verdict(self.path, TASK)
        self.assertTrue(verdict["answered"], verdict)

    def test_other_task_id_is_not_counted(self):
        """別張任務的 task_id 不算。"""
        self._write([
            _user("task_id: T-000009"),
            _assistant("那是別的單。"),
        ])
        verdict = hostterm.transcript_verdict(self.path, TASK)
        self.assertFalse(verdict["mentioned"], verdict)
        self.assertFalse(verdict["answered"], verdict)


class VerifyInTranscriptTests(unittest.TestCase):
    """`hostterm.verify_in_transcript`——磁碟備援路徑。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fbf-verify-disk-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "t.jsonl")
        self._real = hostterm.session_transcripts
        self.addCleanup(self._restore)
        hostterm.session_transcripts = lambda handle, cwd="": [self.path]

    def _restore(self):
        hostterm.session_transcripts = self._real

    def test_disk_evidence_with_reply_is_verified(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(_user("task_id: %s" % TASK) + "\n")
            fh.write(_assistant("交件成功。") + "\n")
            fh.write(_last_prompt("task_id: %s" % TASK) + "\n")
        result = hostterm.verify_in_transcript("term_x", TASK)
        self.assertTrue(result.get("verified"), result)

    def test_disk_evidence_without_reply_is_unverified_with_reason(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(_user("task_id: %s" % TASK) + "\n")
            fh.write(_last_prompt("task_id: %s" % TASK) + "\n")
        result = hostterm.verify_in_transcript("term_x", TASK)
        self.assertFalse(result.get("verified"), result)
        self.assertTrue(result.get("reason_detail"))


if __name__ == "__main__":
    unittest.main()
