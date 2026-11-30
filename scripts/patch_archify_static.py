"""把 archify 产出的 HTML 改成「打开即静态」，忽略本机记住的动效开关。

为什么需要：
    archify 的动效状态存在 localStorage（archify-motion = 'live'）。
    一旦读者点过「动态」，以后每次打开都会先播入场动画 —— 动画是逐节点脉冲的，
    打开瞬间只有少数节点是亮的，看起来像「只显示了一段」，很容易被误认为图坏了。
    对外展示的图应该第一眼就完整可读，想看动效的人自己点「动态」即可。

幂等：脚本可以反复执行，已打过补丁的会跳过。

用法：
    python scripts/patch_archify_static.py docs/archify/zhiyuan-architecture.html
"""

from __future__ import annotations

import sys

OLD = "readerPaused = readStored() !== 'live';"
NEW = (
    "readerPaused = true; /* patched: 默认静态 —— 忽略本机动效记忆，"
    "打开即完整可读；想看动效手动点「动态」 */"
)


def patch(path: str) -> int:
    with open(path, encoding="utf-8") as f:
        s = f.read()
    if NEW in s:
        print(f"已打过补丁，跳过：{path}")
        return 0
    if s.count(OLD) != 1:
        print(f"未找到唯一匹配（命中 {s.count(OLD)} 次），未改动：{path}")
        return 1
    with open(path, "w", encoding="utf-8") as f:
        f.write(s.replace(OLD, NEW, 1))
    print(f"已改为默认静态：{path}")
    return 0


if __name__ == "__main__":
    targets = sys.argv[1:] or ["docs/archify/zhiyuan-architecture.html"]
    sys.exit(max(patch(t) for t in targets))
