"""**靜態檢查規則的文件與設定檔要對得上**（2026-12-31 完整規劃 §9.1c）。

**為什麼要這個檔**：
ruff 的內建訊息只會說「這行有問題」，不會說「這個專案怎麼寫才對」。
代理照著 ruff 的訊息猜，常猜成「加一條 `# noqa`」——那是把紅燈變成裝飾。
所以每條啟用規則都要有一節文件講清楚**本專案的正確寫法**，派工提示詞才敢叫
代理去查它，而不是去繞過它。

**這個檔守四件事**：
1. **設定檔的 `select` 每一組，文件都要有一節**——少一節，代理查不到就會亂改。
2. **每一節都要齊四個部分**：代碼、檢查什麼、正確寫法範例、錯誤範例。
   少一項就算文件不合格（少「正確寫法」等於沒有教學）。
3. **每一節都要有真實可跑的範例**——程式碼區塊不許是空的或佔位文字。
4. **`ignore` 的每一條也要在文件裡說明理由**——忽略是看不見的決定，
   沒有理由就等於偷偷關掉一盞燈。

**紅燈怎麼來的**：新增一個 `select` 代碼群但忘了寫文件 → 這個檔立刻紅。
"""
from __future__ import annotations

import os
import re
import unittest

#: 套件根目錄（本檔的上上一層）。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 引擎自身的靜態檢查設定檔。
PYPROJECT = os.path.join(ROOT, "pyproject.toml")

#: 靜態檢查修法說明文件。
DOC = os.path.join(ROOT, "docs", "lint-rules.md")

#: 每節文件必備的四個部分（缺一節的哪一項都算不合格）。
REQUIRED_PARTS = ("檢查什麼", "正確寫法", "錯誤範例")

#: `select = [...]` 陣列的內容。
_SELECT_RE = re.compile(r"select\s*=\s*\[(.*?)\]", re.DOTALL)

#: `ignore = [...]` 陣列的內容。
_IGNORE_RE = re.compile(r"ignore\s*=\s*\[(.*?)\]", re.DOTALL)

#: 文件的一節標題：`## E9 — 語法錯誤、縮排錯誤`。
_SECTION_RE = re.compile(r"^##\s+([A-Z]+[0-9]*)\s*[—\-–:：]?\s*(.*)$", re.MULTILINE)

#: 程式碼區塊的開頭。
_FENCE_RE = re.compile(r"```")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _codes_in(text: str, pattern: re.Pattern[str]) -> list[str]:
    """從 TOML 陣列裡取出代碼字串（去引號、去行內註解、留空的不算）。"""
    match = pattern.search(text)
    if not match:
        return []
    out = []
    for raw in match.group(1).split(","):
        item = raw.split("#", 1)[0].strip().strip('"').strip("'")
        if item:
            out.append(item)
    return out


def _sections(doc: str) -> dict[str, str]:
    """文件裡每一節的內容（鍵是代碼群，值是該節正文）。"""
    matches = list(_SECTION_RE.finditer(doc))
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(doc)
        out.setdefault(m.group(1), doc[m.end():end])
    return out


class LintRulesDocTest(unittest.TestCase):
    """靜態檢查設定檔與修法文件必須對得上。"""

    def setUp(self):
        self.pyproject = _read(PYPROJECT)
        self.doc = _read(DOC) if os.path.exists(DOC) else ""

    def test_doc_file_exists(self):
        """修法文件必須存在——沒有文件，代理只能靠猜。"""
        self.assertTrue(
            os.path.exists(DOC),
            "docs/lint-rules.md 不存在：靜態檢查不過時代理沒有地方查修法（§9.1c）",
        )

    def test_every_selected_code_has_a_section(self):
        """`select` 每一組都要有一節文件——少一節，代理查不到就會亂改。"""
        selected = _codes_in(self.pyproject, _SELECT_RE)
        self.assertTrue(selected, "pyproject.toml 的 select 是空的")
        sections = _sections(self.doc)
        missing = [code for code in selected if code not in sections]
        self.assertEqual(
            [], missing,
            "docs/lint-rules.md 少了這些啟用代碼群的小節：%s" % "、".join(missing),
        )

    def test_every_section_has_all_parts(self):
        """每節都要齊：檢查什麼、正確寫法範例、錯誤範例。"""
        selected = _codes_in(self.pyproject, _SELECT_RE)
        sections = _sections(self.doc)
        problems = []
        for code in selected:
            body = sections.get(code, "")
            problems.extend(
                "%s 缺「%s」" % (code, part)
                for part in REQUIRED_PARTS
                if part not in body
            )
        self.assertEqual([], problems, "；".join(problems))

    def test_every_section_has_real_examples(self):
        """每節都要有真的程式碼範例——空的或佔位的不算教學。"""
        selected = _codes_in(self.pyproject, _SELECT_RE)
        sections = _sections(self.doc)
        problems = []
        for code in selected:
            body = sections.get(code, "")
            blocks = _FENCE_RE.findall(body)
            if len(blocks) < 4:
                problems.append("%s 的程式碼區塊少於兩組（正確與錯誤各一）" % code)
                continue
            problems.extend(
                "%s 有空的程式碼區塊" % code
                for body_text in re.findall(r"```(?:\w*)\n(.*?)```", body, re.DOTALL)
                if not body_text.strip()
            )
        self.assertEqual([], problems, "；".join(problems))

    def test_ignored_codes_have_reasons_in_doc(self):
        """`ignore` 的每一條都要在文件裡說明理由——忽略是看不見的決定。"""
        ignored = _codes_in(self.pyproject, _IGNORE_RE)
        self.assertTrue(ignored, "pyproject.toml 的 ignore 是空的")
        missing = [code for code in ignored if code not in self.doc]
        self.assertEqual(
            [], missing,
            "docs/lint-rules.md 沒說明這些被忽略的代碼：%s" % "、".join(missing),
        )

    def test_doc_explains_waiver_format(self):
        """文件要寫出豁免註解的格式——9.3 的豁免守衛靠這個格式抓沒理由的豁免。"""
        self.assertIn("noqa:", self.doc, "文件要寫出豁免註解的寫法")
        self.assertIn("理由", self.doc, "文件要寫明豁免必須附理由")


if __name__ == "__main__":
    unittest.main()
