#!/usr/bin/env bash
# 一键复跑：先跑全部单元/场景测试，再跑双策略确定性演示并生成报告产物。
# 用法：
#   bash run_demo.sh                      # 测试 + 默认场景（seed=20261204, horizon=200）
#   bash run_demo.sh --seed 42            # 透传参数给 demo（如 --policy capacity / --out out）
#   SKIP_TESTS=1 bash run_demo.sh         # 跳过测试，只跑演示
set -euo pipefail

# 切到脚本所在目录（仓库根），保证从任意路径调用都能正确导入包。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}"

PYTHON="${PYTHON:-python3}"

if [[ "${SKIP_TESTS:-0}" != "1" ]]; then
    echo "==> [1/2] 运行测试（unittest，标准库，无需依赖）"
    "${PYTHON}" -m unittest discover -s tests -v
else
    echo "==> [1/2] SKIP_TESTS=1，跳过测试"
fi

echo
echo "==> [2/2] 运行节点维护控制器演示（固定批次 vs 按容量调整）"
"${PYTHON}" -m maintenance_controller.demo "$@"

echo
echo "==> 完成。关键产物："
echo "    output/report.html      浏览器打开的对比报告（内嵌 SVG 图 + 指标表 + 时间线）"
echo "    output/comparison.md    Markdown 对比报告"
echo "    output/comparison.svg   无依赖手绘四联图"
echo "    output/comparison.json  两策略完整指标"
echo "    output/{fixed,capacity}/ticks.csv      逐 tick 状态/流量/余量"
echo "    output/{fixed,capacity}/decisions.jsonl 调度决策全过程"
echo "    output/{fixed,capacity}/summary.json   单策略汇总"
