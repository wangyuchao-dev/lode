"""校验评测集的每条断言能否在原文里找到。

为什么要有这个脚本：

    评测集的断言如果靠「照常见文档习惯猜」，测的就是自己的想象。
    这套数据集第一版里就有过这种题 —— 断言「上传后 5 分钟可检索」，
    而三份样例文档里连「分钟」两个字都没有，跑出来的指标自然无法反映真实能力。

    所以规则改成硬性的：每条 evidence_text 必须是对应文档对应页的**连续片段**
    （比对的是清洗后的文本，与检索看到的完全一致）。找不到就报错，标出该页实际内容。
    同时检查 must_contain 的断言词不能出现在题面里 —— 否则复述问句就能骗过判分。
    宁可少几条题，不留编的。

用法：
    python eval/verify_cases.py            # 校验全部数据集
    python eval/verify_cases.py --fix-page # 顺带报出「内容其实在哪一页」，便于改题
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

SAMPLES = os.path.join(ROOT, "samples")

# 证据里的文档名 → 真实文件。去掉了「01-」这类序号前缀，题目写起来干净。
DOC_FILES = {
    "企业知识库文档管理规范": "01-企业知识库文档管理规范.pdf",
    "智云平台故障排查手册": "02-智云平台故障排查手册.pdf",
    "机动车驾驶人科目二考试评判标准": "03-机动车驾驶人科目二考试评判标准.pdf",
    "带页眉页脚的采购报销办法": "04-带页眉页脚的采购报销办法.pdf",
    "员工手册长文档": "06-员工手册长文档.pdf",
    "星辰科技管理制度汇编": "07-星辰科技管理制度汇编.pdf",
}


def norm(s: str) -> str:
    """归一化后再比对：全角转半角、去空白、去标点，只留汉字/字母/数字。

    为什么连标点也去：清洗流程会把中文标点统一成半角（「,」而不是「，」），
    题目里写的是原文的全角形式，直接比会每条都假失败。
    去标点后仍然要求「整段连续出现」，所以不会放过真正对不上的证据。
    """
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"[\s\W_]+", "", s)


_PAGES_CACHE: dict[str, list[str]] = {}


def pages_of(doc: str) -> list[str]:
    """取清洗后的逐页文本 —— 必须是清洗后的，因为检索看到的就是它。"""
    if doc in _PAGES_CACHE:
        return _PAGES_CACHE[doc]

    from langchain_community.document_loaders import PyMuPDFLoader

    from indexing.clean import clean_pages

    path = os.path.join(SAMPLES, DOC_FILES[doc])
    pages, _ = clean_pages(PyMuPDFLoader(path).load())
    out: list[str] = []
    for p in pages:
        page_no = (p.metadata or {}).get("page")
        # 缺页元数据时退回「当前长度」当下标。原来写的是
        # `while len(out) <= (page_no if page_no is not None else len(out))`，
        # page_no 为 None 时条件恒真，会一直 append 空串把进程挂死。
        idx = page_no if page_no is not None else len(out)
        while len(out) <= idx:
            out.append("")
        out[idx] = p.page_content
    _PAGES_CACHE[doc] = out
    return out


def verify(fix_page: bool = False) -> int:
    bad = 0
    total = 0
    for path in sorted(glob.glob(os.path.join(HERE, "datasets", "*.jsonl"))):
        name = os.path.basename(path)
        problems = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                c = json.loads(line)
                total += 1
                # 断言词不能出现在题面里：否则模型复述问句就能骗过关键词判定。
                q_norm = norm(c.get("question", "") + " " + " ".join(c.get("follow_ups", [])))
                for key in c.get("must_contain") or []:
                    alternatives = key if isinstance(key, (list, tuple)) else [key]
                    for alt in alternatives:
                        alt_norm = norm(str(alt))
                        if alt_norm and alt_norm in q_norm:
                            problems.append(f"{c['id']}: 断言词 {alt!r} 出现在题面里")
                # 多文档题的证据跨两份文档，一段原文对不上两条 ref：
                # 优先用 evidence_texts（与 expected_evidence 一一对应），没有则退回单条。
                texts = c.get("evidence_texts") or []
                single = norm(c.get("evidence_text", ""))
                if not texts and not single:
                    continue  # 无答案/故障类允许没有证据原文
                for i, ref in enumerate(c.get("expected_evidence") or []):
                    doc, _, page = ref.rpartition("#")
                    if doc not in DOC_FILES:
                        problems.append(f"{c['id']}: 未知文档 {doc!r}")
                        continue
                    try:
                        pages = pages_of(doc)
                        page_text = norm(pages[int(page)]) if int(page) < len(pages) else ""
                    except Exception as e:
                        problems.append(f"{c['id']}: 读取 {doc} 失败 {e}")
                        continue
                    text = norm(texts[i]) if i < len(texts) else single
                    if text not in page_text:
                        hint = ""
                        if fix_page:
                            for j, pt in enumerate(pages):
                                if text in norm(pt):
                                    hint = f"（实际在第 {j} 页）"
                                    break
                        problems.append(f"{c['id']}: 证据不在 {doc}#{page}{hint}")
        if problems:
            bad += len(problems)
            print(f"✗ {name}（{len(problems)} 处）")
            for p in problems:
                print(f"    {p}")
        else:
            print(f"✓ {name}")

    print(f"\n共 {total} 条用例，{bad} 处证据对不上原文。")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fix-page", action="store_true", help="报出内容实际所在的页码")
    sys.exit(verify(ap.parse_args().fix_page))
