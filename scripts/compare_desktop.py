"""核对同场景基准，按最近秩法计算 P95。"""

import argparse
import json
import math
from pathlib import Path
from statistics import median


def metrics(samples):
    durations = sorted(row[0] for row in samples)
    peak = max(row[1] for row in samples) / (1 << 20)
    return median(durations), durations[math.ceil(0.95 * len(samples)) - 1], peak


def compare(before, after):
    if before["chrome"] != after["chrome"] or before["samples"].keys() != after["samples"].keys():
        raise ValueError("浏览器版本或测试场景不同")
    ratio = after["bytes"] / before["bytes"]
    print(
        f"{before['bytes']} → {after['bytes']} 字节，保留 {ratio:.2%}，减半{'通过' if ratio <= 0.5 else '失败'}"
    )
    print("| 场景 | P50 前 → 后 (ms) | 倍率 | P95 前 → 后 (ms) | RSS 峰值前 → 后 (MiB) | 验收 |")
    print("|---|---:|---:|---:|---:|---|")
    for name, previous in before["samples"].items():
        current = after["samples"][name]
        if len(previous) != len(current) or len(previous) < 30:
            raise ValueError("对照需要相同样本数且至少 30 次")
        old, old_tail, old_peak = metrics(previous)
        new, new_tail, new_peak = metrics(current)
        limit = 500 if name.startswith(("first_", "semantic_open_")) else 100
        result = "通过"
        if name in ("semantic_first", "semantic_repeat"):
            result = "单列"
        elif new > limit:
            result = "P50 未达标"
        if new_tail > old_tail * 1.1:
            result = "P95 未达标"
        print(
            f"| {name} | {old:.1f} → {new:.1f} | {old / new:.2f}× | {old_tail:.1f} → {new_tail:.1f} | {old_peak:.0f} → {new_peak:.0f} | {result} |"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    compare(json.loads(args.before.read_text()), json.loads(args.after.read_text()))
