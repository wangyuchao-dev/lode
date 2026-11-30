"""压测：只用标准库，不装 locust。

用法：
    python scripts/loadtest.py --path /api/health --concurrency 20 --requests 200
    python scripts/loadtest.py --path /api/chat --method POST --body body.json --concurrency 5 --requests 10

为什么自己写：
    这台机器上装 locust 要拉一堆依赖，而压测只需要两件事：
    并发发请求、统计分位数。ThreadPoolExecutor + perf_counter 足够。

注意 --path /api/chat 会真的调模型、产生费用，默认不跑它。
"""

import argparse
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def one_request(url: str, method: str, headers: dict, body: bytes | None) -> tuple[int, float]:
    start = time.perf_counter()
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        e.read()
        status = e.code
    except Exception:
        status = 0
    return status, (time.perf_counter() - start) * 1000


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(p / 100 * (len(ordered) - 1))))
    return ordered[idx]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--path", default="/api/health")
    ap.add_argument("--method", default="GET")
    ap.add_argument("--key", default="", help="API Key，配了鉴权时必须给")
    ap.add_argument("--body", default="", help="请求体 JSON 文件路径")
    ap.add_argument("--concurrency", type=int, default=20)
    ap.add_argument("--requests", type=int, default=200)
    args = ap.parse_args()

    headers = {"Content-Type": "application/json"}
    if args.key:
        headers["Authorization"] = f"Bearer {args.key}"
    body = None
    if args.body:
        with open(args.body, "rb") as f:
            body = f.read()
        headers["Content-Type"] = "application/json"

    url = args.base.rstrip("/") + args.path
    print(f"目标 {args.method} {url}")
    print(f"并发 {args.concurrency}，总请求 {args.requests}\n")

    latencies: list[float] = []
    statuses: dict[int, int] = {}
    started = time.perf_counter()

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [
            pool.submit(one_request, url, args.method, headers, body) for _ in range(args.requests)
        ]
        for f in futures:
            status, ms = f.result()
            statuses[status] = statuses.get(status, 0) + 1
            latencies.append(ms)

    elapsed = time.perf_counter() - started
    ok = statuses.get(200, 0)
    print("结果")
    print(f"  总耗时      {elapsed:.2f} s")
    print(f"  QPS         {args.requests / elapsed:.1f}")
    print(f"  成功         {ok}/{args.requests}")
    print(f"  状态分布     {dict(sorted(statuses.items()))}")
    print("  延迟 (ms)")
    print(f"    平均       {statistics.fmean(latencies):.1f}")
    print(f"    P50        {percentile(latencies, 50):.1f}")
    print(f"    P95        {percentile(latencies, 95):.1f}")
    print(f"    P99        {percentile(latencies, 99):.1f}")
    print(f"    最大       {max(latencies):.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
