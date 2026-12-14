"""统计效度：给每个指标挂上不确定度，让「差了 3 个点」这句话能被检验。

为什么单开一个模块：
    `metrics.py` 回答「这个数字是多少」，这里回答「这个数字有多少把握」。
    两份结果差 3 个点，可能是真改进，也可能只是换了一批题运气好 ——
    没有区间你分不出来，于是所有结论都退化成「我觉得」。

三条口径（写死在这里，避免半年后不知道当初怎么算的）：

  1. **单版本比例 → Wilson 区间，不用 Wald。**
     Wald 在 0/10 时给出 `[0%, 0%]`，等于宣称「我确知是 0%」；
     Wilson 给出 `[0%, 28%]`。后者才是诚实的那一个。
     评测集里「无答案」「故障注入」两类常出 100%，同理 —— 10 条全过不等于 100% 可靠。

  2. **两版本对比 → 逐题配对差，SE 用差值的样本标准差。**
     直接比两版的绝对值，会把「这批题本身变简单了」混进结论；
     按 case_id 配对后，题目难度被消掉，剩下的才是改动的效果。

  3. **修复数 vs 回归数 → McNemar 精确检验。**
     修好 8 条、弄坏 6 条，听起来是净赚 2 条，但 p 值会告诉你这更像抛硬币。
     只看净值不看检验，是评测报告里最常见的自我欺骗。

这里全部是纯函数，不依赖项目其它模块，可以单独测（见 tests/test_eval_stats.py）。
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Callable, Sequence

# t 分布双侧 95% 临界值（df = 1..30）。小样本用正态的 1.96 会低估区间，
# 125 条时差别不大，但 10 条的故障注入类用 1.96 就是在假装精确。
_T975 = {
    1: 12.706,
    2: 4.303,
    3: 3.182,
    4: 2.776,
    5: 2.571,
    6: 2.447,
    7: 2.365,
    8: 2.306,
    9: 2.262,
    10: 2.228,
    11: 2.201,
    12: 2.179,
    13: 2.160,
    14: 2.145,
    15: 2.131,
    16: 2.120,
    17: 2.110,
    18: 2.101,
    19: 2.093,
    20: 2.086,
    21: 2.080,
    22: 2.074,
    23: 2.069,
    24: 2.064,
    25: 2.060,
    26: 2.056,
    27: 2.052,
    28: 2.048,
    29: 2.045,
    30: 2.042,
}


def t_critical(df: int) -> float:
    """双侧 95% 的 t 临界值。df>30 用正态近似 1.96。

    误差不是「<2%」：df=31 时真实值 2.040，1.96 低了约 4%。df 越大越小，
    df=100 时约 1%。所以 125 条这种量级用 1.96 只差零点几个百分点，
    但 30 出头的小样本会略微收窄区间 —— 属于「偏乐观」的方向，知道就行。
    """
    if df <= 0:
        return float("nan")
    return _T975.get(df, 1.96)


def wilson_interval(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """二项比例的 Wilson 得分区间。

    Wilson 不假设 p̂ 服从正态，因此在 0/10、12/12 这种极端比例上仍然给得出
    有意义的区间；Wald（p̂ ± z·√(p̂(1-p̂)/n)）在这些点上会塌成一点。
    """
    if n <= 0:
        return (0.0, 1.0)
    ph = k / n
    denom = 1 + z * z / n
    center = (ph + z * z / (2 * n)) / denom
    half = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def half_width(interval: tuple[float, float]) -> float:
    """区间半宽，报告里用它来表示「±多少个点」。"""
    return (interval[1] - interval[0]) / 2


def wilson_counts(
    records: Sequence[dict], exclude_suites: Sequence[str] = ("fault",)
) -> tuple[int, int]:
    """按 TSR 的口径数出「过 / 总」，只取每个用例的第 1 次运行。

    默认排除故障注入，与 `metrics.summarize` 的 TSR 保持同一口径。
    理由是 fault 的 `ok` 语义跨版本不稳定：早期结果里这 10 条一律记 False
    （当时还没有「降级是否得体」的判定），重打分后才补上 True。
    把它算进 TSR，同一套代码跑出来的数字会因为「有没有重打分」而差 8 个点 ——
    这种漂移和策略好坏无关，混进去就是自欺。

    所以报告必须把分子分母一起打出来：`92.2%（106/115）`。
    只打一个百分比，口径漂移就藏起来了。
    """
    first = [r for r in records if int(r.get("run", 0)) == 0] or list(records)
    usable = [r for r in first if r.get("suite") not in exclude_suites]
    return sum(1 for r in usable if r.get("ok")), len(usable)


def paired_delta(
    prev: dict[str, bool],
    curr: dict[str, bool],
) -> dict[str, float | int | None]:
    """同一批题上的配对差异：gain ± 区间。

    d_i = curr_i − prev_i ∈ {−1, 0, +1}
        +1 = 上版错、这版对（修好）
        −1 = 上版对、这版错（弄坏）
         0 = 两版同对或同错（不提供信息，但占分母 —— 因为它本来就在测试集里）

    用 d 的样本标准差算 SE，而不是用两个独立比例的合并方差：
    后者丢掉了配对信息，区间会宽得毫无用处。
    """
    common = sorted(set(prev) & set(curr))
    n = len(common)
    if n == 0:
        return {
            "n": 0,
            "gain": None,
            "se": None,
            "half": None,
            "lo": None,
            "hi": None,
            "fixed": 0,
            "broke": 0,
        }

    d = [int(bool(curr[c])) - int(bool(prev[c])) for c in common]
    fixed = sum(1 for x in d if x > 0)
    broke = sum(1 for x in d if x < 0)
    gain = statistics.fmean(d)

    # n=1 时样本标准差无定义 —— 直接说「算不出来」，不要用 0 冒充。
    if n < 2:
        return {
            "n": 1,
            "gain": gain,
            "se": None,
            "half": None,
            "lo": None,
            "hi": None,
            "fixed": fixed,
            "broke": broke,
        }

    se = statistics.stdev(d) / math.sqrt(n)
    half = t_critical(n - 1) * se
    return {
        "n": n,
        "gain": gain,
        "se": se,
        "half": half,
        "lo": gain - half,
        "hi": gain + half,
        "fixed": fixed,
        "broke": broke,
        # 所有题的变化方向一致（全修好 / 全没动 / 全弄坏）时，样本内标准差为 0，
        # 区间会塌成一个点。那不是「确定精确」，是「这批题提供不了误差信息」，
        # 报告里要照着说，不能让 [100%, 100%] 冒充一个可信的区间。
        "zero_var": statistics.stdev(d) == 0,
    }


def mcnemar_exact(prev: dict[str, bool], curr: dict[str, bool]) -> dict[str, float | int | None]:
    """配对二分类的 McNemar 精确检验（双侧）。

    只关心两张不对称的格子：b = 修好的条数，c = 弄坏的条数。
    原假设是「改动没有方向性」，即 b 与 c 像抛硬币一样对半分。
    b+c 很小时用精确二项分布，不用卡方近似（近似要求 b+c ≥ 25 才勉强成立）。

    为什么要报这个而不是只报净值：净赚 2 条在 b=8、c=6 时 p≈0.79，
    那说明这 2 条是噪声；而在 b=20、c=2 时 p<0.001，才是真的改对了。
    """
    b = sum(1 for c in set(prev) & set(curr) if (not prev[c]) and curr[c])
    c_ = sum(1 for c in set(prev) & set(curr) if prev[c] and (not curr[c]))
    m = b + c_
    if m == 0:
        return {"b": 0, "c": 0, "p": 1.0}
    tail = sum(math.comb(m, i) for i in range(min(b, c_) + 1)) / (2**m)
    return {"b": b, "c": c_, "p": min(1.0, 2 * tail)}


def bootstrap_ci(
    values: Sequence[float],
    stat: Callable[[Sequence[float]], float] = statistics.fmean,
    n_boot: int = 2000,
    seed: int = 42,
) -> tuple[float, float]:
    """连续指标（支撑度、延迟）的 bootstrap 区间。

    固定 seed 是有意的：同一份结果两次跑必须给出同一个区间，
    否则报告里会出现「上次 ±0.03、这次 ±0.04」这种没法解释的漂移。
    """
    vals = list(values)
    if not vals:
        return (0.0, 0.0)
    if len(vals) == 1:
        return (vals[0], vals[0])
    rng = random.Random(seed)
    n = len(vals)
    means = [stat(rng.choices(vals, k=n)) for _ in range(n_boot)]
    means.sort()
    lo = means[int(0.025 * n_boot)]
    hi = means[min(n_boot - 1, int(0.975 * n_boot))]
    return (lo, hi)


def verdict(
    lo: float | None,
    hi: float | None,
    n: int,
    min_n: int = 30,
    p: float | None = None,
) -> str:
    """把一个区间翻译成一句能念给面试官听的话。

    这是「结论怎么说」的落地：报告里不该出现「效果提升明显」，
    只该出现「区间不含 0，可以声称有效」或「区间含 0，这个差异不能算数」。

    传了 `p` 时以精确检验为准，因为两者会打架：9 条里修好 4 条、一条没坏时，
    配对 t 的近似区间是 +15.0 ~ +96.1（不含 0），而 McNemar 精确 p=0.0625 ——
    按 0.05 的线还不算显著。小样本上 t 近似偏松，保守的那个才是能对外说的话。

    （115 条那次更明显：+3.5 点、区间 +0.11 ~ +6.84 不含 0，p 却是 0.125。）
    """
    if lo is None or hi is None:
        return "样本不足以估区间"
    if p is not None and p >= 0.05 and (lo > 0 or hi < 0):
        return f"区间看似有差异，但配对检验不显著（p={p:.2f}），按噪声处理"
    if lo > 0:
        tag = "差异超出噪声（区间不含 0）"
    elif hi < 0:
        tag = "确实变差了（区间不含 0）"
    else:
        tag = "落在噪声内，不能声称有差异"
    if n < min_n:
        tag += f"；样本 <{min_n} 条，仅作参考"
    return tag


def fmt_pm(est: float | None, half: float | None, digits: int = 1) -> str:
    """`92.2% ±5.0` 这种写法。缺失区间时只给点估计，不编一个 0。"""
    if est is None:
        return "—"
    if half is None:
        return f"{est * 100:.{digits}f}%"
    return f"{est * 100:.{digits}f}% ±{half * 100:.{digits}f}"
