"""开发集 / 测试集的切分：33 条 holdout，锁起来只做终评。

为什么要有这个：

    125 条题是我自己出的，而且改 bug 时反复打开看过。这意味着**每一轮调参
    都在向这份测试集拟合** —— 指标会稳步上升，但上升的可能只是「我对这 125 条
    的熟悉程度」，不是系统能力。跑到最后，分数很好看，换一批真用户提问就原形毕露。

    解法不是「更小心」，是物理隔离：划出一部分题，从某一天起再也不打开，
    只在宣称「做完了」的时候跑一次。跑完就公布，不许再回头调。

名单怎么来的：

    按 case_id 排序后每 4 条取第 2 条（`ids[1::4]`），逐类执行。
    分层而不是全局随机，是为了保证每一类都有留出 —— 全局随机很容易让
    「多文档」这种只有 10 条的类全军覆没，那一类就等于没验过。

    总数 33/125（26%），各类至少 3 条。

这条规则的诚实边界（必须一起说，不能只讲好处）：

    **名单是 2026-12-09 才固定的。** 在此之前的调参过程中，这 33 条和其他题
    一样被打开看过 —— 所以它严格来说不是「从出题起就没碰过」的历史 holdout，
    而是「从今天起不再碰」的前瞻隔离。面试被问到，就这么答，别把它说成更干净的东西。

    2026-12-15 数据集从 125 条扩到 230 条（多轮/多跳/多文档/无答案/安全各补到 35 条），
    新增的 105 条**默认全部落 dev**：它们要用来调，不能一边调一边进 holdout。
    所以 holdout 仍是这 33 条，dev 从 92 变 197；要干净的新 holdout，等这批题定稿后
    再按同样规则重切一次。

    真正干净的 holdout 要等下一批题：出完就锁，谁都不许看。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

# 固定名单，不用哈希或随机数现算 —— 现算的话，改一次排序或加一道题，
# 名单就整体漂移一次，历史结果之间再也没法比。
HOLDOUT_IDS: frozenset[str] = frozenset(
    {
        # static（45 → 11）
        "s02",
        "s06",
        "s10",
        "s14",
        "s18",
        "s22",
        "s26",
        "s30",
        "s34",
        "s38",
        "s42",
        # dynamic（14 → 4）
        "d02",
        "d06",
        "d10",
        "d14",
        # multihop（16 → 4）
        "h02",
        "h06",
        "h10",
        "h14",
        # multidoc（10 → 3）
        "m02",
        "m06",
        "m10",
        # noanswer（12 → 3）
        "n02",
        "n06",
        "n10",
        # security（18 → 5）
        "x02",
        "x06",
        "x10",
        "x14",
        "x18",
        # fault（10 → 3）
        "f02",
        "f06",
        "f10",
    }
)

SPLIT_CHOICES = ("dev", "holdout", "all")


def is_holdout(case_id: str) -> bool:
    return case_id in HOLDOUT_IDS


def filter_cases(cases: Iterable[dict], split: str = "dev") -> list[dict]:
    """按 split 过滤用例。

    新增的题默认落在 dev —— 这是有意的：新题先拿来调，等这一轮定稿了，
    再人工决定要不要挪几条进 holdout。自动往 holdout 里塞，等于边调边污染。
    """
    if split == "all":
        return list(cases)
    want_holdout = split == "holdout"
    return [c for c in cases if is_holdout(c["id"]) == want_holdout]


def coverage(cases: Sequence[dict]) -> dict[str, tuple[int, int]]:
    """每类各有多少条落在 dev / holdout，给报告和单测用。"""
    out: dict[str, tuple[int, int]] = {}
    for c in cases:
        suite = c.get("suite") or "?"
        dev, hold = out.get(suite, (0, 0))
        out[suite] = (
            dev + (0 if is_holdout(c["id"]) else 1),
            hold + (1 if is_holdout(c["id"]) else 0),
        )
    return out


def banner(split: str) -> str:
    """跑起来就该看见的一句话，避免「拿 holdout 结果去调参」这种自欺。"""
    if split == "holdout":
        return "⚠️ holdout 集：这一轮只允许跑一次，结果公布后不再回头调参"
    if split == "dev":
        return "开发集：可以反复跑、反复调；holdout 不参与"
    return "全量（dev + holdout）：只用于出总账，不用于「这轮改得怎么样」"
