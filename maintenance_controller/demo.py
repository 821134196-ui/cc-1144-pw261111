"""命令行入口：跑确定性场景并生成全部报告产物。

用法::

    python3 -m maintenance_controller.demo                 # 两种策略，种子 20261204，输出 output/
    python3 -m maintenance_controller.demo --seed 42 --out out_run
    python3 -m maintenance_controller.demo --policy capacity
    python3 -m maintenance_controller.demo --horizon 240

退出码非 0 表示运行/产物校验失败（例如不变量被破坏），便于脚本与 CI 复跑。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Dict

from .config import default_scenario
from .report import render_console_summary, write_comparison, write_run_artifacts
from .runner import RunResult, run_both, run_policy


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m maintenance_controller.demo",
        description="节点维护控制器：双约束预算 + 失败率反馈 + 固定/容量策略对比（确定性可复跑）",
    )
    p.add_argument("--seed", type=int, default=20261204, help="随机种子（默认 20261204）")
    p.add_argument("--horizon", type=int, default=200, help="模拟时长 tick/秒（默认 200）")
    p.add_argument("--out", type=Path, default=Path("output"), help="产物输出目录（默认 output/）")
    p.add_argument(
        "--policy",
        choices=["both", "fixed", "capacity"],
        default="both",
        help="运行哪种策略（默认 both，做同场景对比）",
    )
    p.add_argument("--no-report", action="store_true", help="只跑模拟，不写报告（仍写各 run 产物）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    scenario = default_scenario(seed=args.seed, horizon=args.horizon)

    results: Dict[str, RunResult] = {}
    if args.policy in ("both", "fixed"):
        results["fixed"] = run_policy("fixed", scenario=scenario)
    if args.policy in ("both", "capacity"):
        results["capacity"] = run_policy("capacity", scenario=scenario)

    # 复跑不变量自检：任何 tick 副本下限余量不得为负。
    for name, r in results.items():
        if r.metrics["floor_violation_ticks"]:
            print(f"[FATAL] {name} 出现副本下限违约 tick: "
                  f"{r.metrics['floor_violation_ticks']}", file=sys.stderr)
            return 2

    print(render_console_summary(results, scenario))

    args.out.mkdir(parents=True, exist_ok=True)
    if args.no_report:
        for name, r in results.items():
            paths = write_run_artifacts(r, args.out)
            print(f"[{name}] 逐 tick/决策产物：{paths['run_dir']}")
        return 0

    if args.policy == "both":
        paths = write_comparison(results, scenario, args.out)
        print("\n对比报告产物：")
        for name, path in paths.items():
            print(f"  {name:<8} {path}")
        print(f"\n浏览器打开对比报告：{paths['html']}")
    else:
        for name, r in results.items():
            paths = write_run_artifacts(r, args.out)
            print(f"\n[{name}] 产物：")
            for k, pth in paths.items():
                print(f"  {k:<14} {pth}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
