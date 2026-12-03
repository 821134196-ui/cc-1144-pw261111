"""把运行结果落盘为可复跑的产物：

- ``<out>/fixed/ticks.csv``、``decisions.jsonl``、``summary.json``
- ``<out>/capacity/...``
- ``<out>/comparison.json`` / ``comparison.md`` / ``comparison.svg`` / ``report.html``

图表为零依赖手写 SVG（2×2 小多图，统一配色见模块常量），数据直接来自
逐 tick 快照；Markdown/HTML 里同时给出指标表与时间线，保证不依赖颜色也能读。
"""

from __future__ import annotations

import csv
import html
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Scenario
from .runner import RunResult

# 与 dataviz 参考调色板一致、并通过 validate_palette 全项校验的序列色。
COLOR_CAPACITY = "#2a78d6"   # slot 1 blue  —— 按服务容量调整（自适应，主角）
COLOR_FIXED = "#eb6834"      # slot 2 orange —— 固定批次基线
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#898781"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"
SURFACE = "#fcfcfb"
COLOR_WARN = "#eda100"
COLOR_CRITICAL = "#d03b3b"
COLOR_EVENT_STALE = "#6250d6"
COLOR_BACKLOG_LIMIT = "#898781"

SERIES_STYLE = {
    "capacity": {"color": COLOR_CAPACITY, "label": "按服务容量调整（自适应）"},
    "fixed": {"color": COLOR_FIXED, "label": "固定批次"},
}


# ---------------------------------------------------------------------------
# 单策略产物
# ---------------------------------------------------------------------------

def write_run_artifacts(result: RunResult, out_dir: Path) -> Dict[str, Path]:
    run_dir = out_dir / result.policy
    run_dir.mkdir(parents=True, exist_ok=True)

    ticks_csv = run_dir / "ticks.csv"
    if result.ticks:
        cols = list(result.ticks[0].keys())
        with ticks_csv.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(result.ticks)

    decisions_jsonl = run_dir / "decisions.jsonl"
    with decisions_jsonl.open("w", encoding="utf-8") as f:
        for d in result.decisions:
            f.write(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n")

    summary_json = run_dir / "summary.json"
    summary_json.write_text(
        json.dumps(result.metrics, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return {"ticks_csv": ticks_csv, "decisions_jsonl": decisions_jsonl,
            "summary_json": summary_json, "run_dir": run_dir}


# ---------------------------------------------------------------------------
# SVG 图表
# ---------------------------------------------------------------------------

def _esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _polyline(points: List[tuple]) -> str:
    return "M " + " L ".join(f"{x:.1f},{y:.1f}" for x, y in points)


def build_comparison_svg(results: Dict[str, RunResult], scenario: Scenario) -> str:
    W, H = 1180, 724
    L, R = 66, 20
    GAP_X = 42
    PW = (W - L - R - GAP_X) / 2.0
    PH = 200.0
    ROW_Y = [108.0, 402.0]          # 两行图的 plot top
    COL_X = [float(L), L + PW + GAP_X]

    horizon = scenario.horizon
    cap = results["capacity"]
    fix = results["fixed"]

    # 事件标注（跨面板竖线）
    fault_t = next((e.t for e in scenario.events if e.kind == "node_failure"), None)
    stale_t = next((e.t for e in scenario.events if e.kind == "stale_receipt"), None)
    withdraw_t = next(
        (d["t"] for d in cap.decisions if d["kind"] == "withdraw_next_batch"), None
    )
    slow_t = next(
        (d["t"] for d in cap.decisions if d["kind"] == "adapt_mode_change"
         and d.get("to_mode") == "slow"), None
    )
    markers: List[Dict[str, Any]] = []
    if fault_t is not None:
        markers.append({"t": fault_t, "label": "n7 故障", "color": COLOR_CRITICAL,
                        "dash": "5 4", "width": 1.4})
    if slow_t is not None:
        markers.append({"t": slow_t, "label": "SLOW 减慢", "color": COLOR_WARN,
                        "dash": "2 3", "width": 1.2})
    if withdraw_t is not None:
        markers.append({"t": withdraw_t, "label": "WITHDRAW 撤回并召回 n2",
                        "color": COLOR_CAPACITY, "dash": "none", "width": 1.6})
    if stale_t is not None:
        markers.append({"t": stale_t, "label": "上一轮旧回执被拒",
                        "color": COLOR_EVENT_STALE, "dash": "1 4", "width": 1.4})

    panels = [
        {
            "key": "fr_window", "title": "① 实际请求失败率（6 tick 滑动窗口）",
            "ymax": 0.25,
            "yticks": [0.0, 0.05, 0.10, 0.15, 0.20, 0.25],
            "ylabel_fmt": lambda v: f"{v * 100:.0f}%",
            "thresholds": [
                (scenario.config.warn_fr, f"预警 {scenario.config.warn_fr:.0%}",
                 COLOR_WARN, "6 4"),
                (scenario.config.critical_fr,
                 f"危急 {scenario.config.critical_fr:.0%}", COLOR_CRITICAL, "6 4"),
            ],
            "annotate_markers": True,
        },
        {
            "key": "q_backlog", "title": "② 队列积压 backlog（请求数）",
            "ymax": 1000.0,
            "yticks": [0, 200, 400, 600, 800, 1000],
            "ylabel_fmt": lambda v: f"{v:.0f}",
            "thresholds": [
                (scenario.config.max_backlog,
                 f"积压上限 {scenario.config.max_backlog:.0f}",
                 COLOR_BACKLOG_LIMIT, "5 4"),
            ],
            "annotate_markers": False,
        },
        {
            "key": "mu_capacity", "title": "③ 集群服务容量 μ 与到达率 λ（req/s）",
            "ymax": 900.0,
            "yticks": [0, 150, 300, 450, 600, 750, 900],
            "ylabel_fmt": lambda v: f"{v:.0f}",
            "thresholds": [],
            "extra_series": [{"key": "arrival_rate", "label": "到达率 λ（两策略相同）",
                              "color": INK_MUTED, "dash": "5 4", "width": 1.6}],
            "annotate_markers": False,
        },
        {
            "key": "completed_targets", "title": "④ 维护完成进度（已恢复回执的目标节点）",
            "ymax": 5.0,
            "yticks": [0, 1, 2, 3, 4, 5],
            "ylabel_fmt": lambda v: f"{v:.0f}",
            "thresholds": [],
            "annotate_markers": False,
        },
    ]

    out: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
        f'viewBox="0 0 {W} {H}" font-family="system-ui,-apple-system,\'Segoe UI\',sans-serif" '
        f'role="img" aria-label="固定批次与按容量调整两种维护调度策略的对比图">',
        f'<rect width="{W}" height="{H}" fill="{SURFACE}"/>',
        f'<text x="{L}" y="34" font-size="20" font-weight="700" fill="{INK}">'
        f'节点维护控制器：固定批次 vs 按服务容量调整（同一种子 {_esc(scenario.seed)}）</text>',
        # 图例
        (
            f'<g transform="translate({L},58)">'
            f'<line x1="0" y1="0" x2="26" y2="0" stroke="{COLOR_FIXED}" stroke-width="2.6"/>'
            f'<text x="34" y="4" font-size="13" fill="{INK_SECONDARY}">'
            f'{_esc(SERIES_STYLE["fixed"]["label"])}</text>'
            f'<line x1="250" y1="0" x2="276" y2="0" stroke="{COLOR_CAPACITY}" stroke-width="2.6"/>'
            f'<text x="284" y="4" font-size="13" fill="{INK_SECONDARY}">'
            f'{_esc(SERIES_STYLE["capacity"]["label"])}</text>'
            f'<line x1="520" y1="0" x2="546" y2="0" stroke="{INK_MUTED}" stroke-width="1.6" stroke-dasharray="5 4"/>'
            f'<text x="554" y="4" font-size="13" fill="{INK_SECONDARY}">阈值 / 到达率（见各面板）</text>'
            f'</g>'
        ),
    ]

    x_ticks = [round(horizon * i / 5) for i in range(6)]

    for idx, panel in enumerate(panels):
        xL = COL_X[idx % 2]
        yT = ROW_Y[idx // 2]
        yB = yT + PH
        xR = xL + PW
        key = panel["key"]
        ymax = panel["ymax"]

        def X(t: float) -> float:
            return xL + min(max(t, 0), horizon) / horizon * PW

        def Y(v: float) -> float:
            return yB - min(max(v, 0.0), ymax) / ymax * PH

        out.append(f'<g id="panel-{idx}">')
        out.append(
            f'<text x="{xL}" y="{yT - 18}" font-size="15" font-weight="600" fill="{INK}">'
            f'{_esc(panel["title"])}</text>'
        )

        # 网格与 y 轴刻度
        for tv in panel["yticks"]:
            y = Y(tv)
            out.append(
                f'<line x1="{xL}" y1="{y:.1f}" x2="{xR}" y2="{y:.1f}" '
                f'stroke="{GRID}" stroke-width="1"/>'
            )
            out.append(
                f'<text x="{xL - 8}" y="{y + 4:.1f}" font-size="11" text-anchor="end" '
                f'fill="{INK_MUTED}" style="font-variant-numeric:tabular-nums">'
                f'{_esc(panel["ylabel_fmt"](tv))}</text>'
            )
        # x 轴
        out.append(
            f'<line x1="{xL}" y1="{yB}" x2="{xR}" y2="{yB}" stroke="{AXIS}" stroke-width="1.2"/>'
        )
        for xt in x_ticks:
            x = X(xt)
            out.append(
                f'<line x1="{x:.1f}" y1="{yB}" x2="{x:.1f}" y2="{yB + 5}" stroke="{AXIS}"/>'
            )
            out.append(
                f'<text x="{x:.1f}" y="{yB + 19}" font-size="11" text-anchor="middle" '
                f'fill="{INK_MUTED}" style="font-variant-numeric:tabular-nums">{xt}</text>'
            )
        out.append(
            f'<text x="{xL + PW / 2:.1f}" y="{yB + 40}" font-size="12" '
            f'text-anchor="middle" fill="{INK_SECONDARY}">时间 t（tick，1 tick = 1 秒）</text>'
        )

        # 事件竖线（所有面板，低调）
        for m in markers:
            x = X(m["t"])
            dash = f' stroke-dasharray="{m["dash"]}"' if m["dash"] != "none" else ""
            out.append(
                f'<line x1="{x:.1f}" y1="{yT}" x2="{x:.1f}" y2="{yB}" '
                f'stroke="{m["color"]}" stroke-width="{m["width"]}" opacity="0.55"{dash}/>'
            )

        # 阈值线
        for val, label, color, dash in panel.get("thresholds", []):
            y = Y(val)
            out.append(
                f'<line x1="{xL}" y1="{y:.1f}" x2="{xR}" y2="{y:.1f}" '
                f'stroke="{color}" stroke-width="1.4" stroke-dasharray="{dash}"/>'
            )
            out.append(
                f'<text x="{xR - 4}" y="{y - 5:.1f}" font-size="10.5" text-anchor="end" '
                f'fill="{color}" style="font-variant-numeric:tabular-nums">{_esc(label)}</text>'
            )

        # 额外序列（到达率）
        for es in panel.get("extra_series", []):
            pts = [(tk["t"], tk[es["key"]]) for tk in fix.ticks]
            path = _polyline([(X(t), Y(v)) for t, v in pts])
            out.append(
                f'<path d="{path}" fill="none" stroke="{es["color"]}" '
                f'stroke-width="{es["width"]}" stroke-dasharray="{es["dash"]}" '
                f'stroke-linejoin="round"><title>{_esc(es["label"])}</title></path>'
            )

        # 两条策略序列
        for pname in ("fixed", "capacity"):
            res = results[pname]
            style = SERIES_STYLE[pname]
            pts = [(tk["t"], tk[key]) for tk in res.ticks]
            path = _polyline([(X(t), Y(v)) for t, v in pts])
            out.append(
                f'<path d="{path}" fill="none" stroke="{style["color"]}" '
                f'stroke-width="2.3" stroke-linejoin="round" stroke-linecap="round">'
                f'<title>{_esc(style["label"])}：{_esc(panel["title"].split("：", 1)[-1])} '
                f'逐 tick 数据见 {pname}/ticks.csv</title></path>'
            )

        # FR 面板上的模式切换高亮圆点 + 交错标注
        if panel.get("annotate_markers"):
            fr_by_t = {tk["t"]: tk["fr_window"] for tk in cap.ticks}
            for m in markers:
                if m["label"].startswith(("SLOW", "WITHDRAW")):
                    v = fr_by_t.get(m["t"], 0.0)
                    cx, cy = X(m["t"]), Y(v)
                    out.append(
                        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.5" '
                        f'fill="{m["color"]}" stroke="{SURFACE}" stroke-width="2"/>'
                    )
            label_ys = {"n7 故障": yT + 12, "SLOW 减慢": yT + 28,
                        "WITHDRAW 撤回并召回 n2": yT + 44,
                        "上一轮旧回执被拒": yT + 60}
            for m in markers:
                ly = label_ys.get(m["label"], yT + 12)
                tx = X(m["t"]) + 6
                anchor = "start"
                if tx > xR - 150:
                    tx = X(m["t"]) - 6
                    anchor = "end"
                out.append(
                    f'<text x="{tx:.1f}" y="{ly}" font-size="10.5" '
                    f'text-anchor="{anchor}" fill="{INK_SECONDARY}" '
                    f'stroke="{SURFACE}" stroke-width="3" paint-order="stroke">'
                    f'{_esc(m["label"])}（t={m["t"]}）</text>'
                )

        out.append("</g>")

    # 页脚说明
    out.append(
        f'<text x="{L}" y="{H - 12}" font-size="11" fill="{INK_MUTED}">'
        f'数据来自确定性模拟器（种子 {_esc(scenario.seed)}，horizon={horizon}）；'
        f'竖线为脚本事件/自适应决策；完整调度过程见各 run 的 decisions.jsonl。</text>'
    )
    out.append("</svg>")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Markdown / HTML 报告
# ---------------------------------------------------------------------------

_METRIC_ROWS = [
    ("总请求数", "total_arrivals", lambda v: f"{v:,}"),
    ("实际失败请求数", "total_failed_requests", lambda v: f"{v:,}"),
    ("全程失败率", "overall_failure_rate", lambda v: f"{v:.2%}"),
    ("窗口失败率峰值", "peak_window_failure_rate", lambda v: f"{v:.2%}"),
    ("窗口失败率均值", "mean_window_failure_rate", lambda v: f"{v:.2%}"),
    ("积压峰值（请求）", "peak_backlog", lambda v: f"{v:.0f}"),
    ("超过积压上限的 tick 数", "backlog_violation_ticks", lambda v: str(v)),
    ("副本下限最小余量", "min_floor_margin", lambda v: str(v)),
    ("发放许可数", "grants_issued", lambda v: str(v)),
    ("恢复回执接受数", "receipts_accepted", lambda v: str(v)),
    ("上一轮旧回执拒绝数", "stale_receipts_rejected", lambda v: str(v)),
    ("危急撤回次数", "withdraw_entries", lambda v: str(v)),
    ("减慢(SLOW)进入次数", "slow_entries", lambda v: str(v)),
    ("许可召回数", "grants_revoked", lambda v: str(v)),
    ("闸门裁剪批次数", "budget_trims", lambda v: str(v)),
    ("闸门整批拒绝次数", "budget_blocks", lambda v: str(v)),
    ("完成目标节点数", "completed_targets", lambda v: f"{v}/5"),
    ("全部完成时间 t", "completion_time", lambda v: "—" if v is None else f"{v}s"),
]


def _metrics_table(results: Dict[str, RunResult]) -> str:
    fm, cm = results["fixed"].metrics, results["capacity"].metrics
    lines = [
        "| 指标 | 固定批次 fixed | 按容量调整 capacity | 说明 |",
        "|---|---:|---:|---|",
    ]
    notes = {
        "total_failed_requests": "自适应撤回+召回显著降低故障期失败",
        "overall_failure_rate": "失败请求 / 总到达",
        "peak_window_failure_rate": "6 tick 窗口失败率最大值",
        "peak_backlog": "队列积压最大值",
        "backlog_violation_ticks": f"上限 {results['capacity'].scenario.config.max_backlog:.0f}",
        "min_floor_margin": "全程 `总数-有效许可-故障-min_replicas` 的最小值，≥0 即无下限违约",
        "stale_receipts_rejected": "epoch 围栏生效",
        "grants_revoked": "WITHDRAW 时召回尚未停机的 GRANTED 节点",
        "completion_time": "5 个目标全部拿到当前轮恢复回执的时刻",
    }
    for label, key, fmt in _METRIC_ROWS:
        fv = fmt(fm.get(key))
        cv = fmt(cm.get(key))
        note = notes.get(key, "")
        if key == "total_failed_requests":
            try:
                ratio = cm[key] / fm[key] if fm[key] else 0
                note = f"容量策略为固定策略的 {ratio:.0%}（↓{1 - ratio:.0%}）"
            except Exception:
                pass
        lines.append(f"| {label} | {fv} | {cv} | {note} |")
    return "\n".join(lines)


def _event_timeline(scenario: Scenario, results: Dict[str, RunResult]) -> str:
    cap = results["capacity"]
    rows: List[str] = ["| t | 事件 / 调度决策 | 归属 |", "|---:|---|---|"]
    for e in scenario.events:
        if e.kind == "campaign_start":
            desc = f"维护开始 epoch={e.epoch}，目标 {', '.join(e.targets or [])}"
        elif e.kind == "traffic":
            desc = f"到达率调整为 {e.rate:.0f} req/s"
        elif e.kind == "node_failure":
            desc = f"节点 {e.node} 故障（{e.repair_after}s 后修复，当场杀死 {e.kill_inflight} 个在途请求）"
        else:
            desc = (f"注入上一轮迟到回执：node={e.node} epoch={e.epoch} "
                    f"grant={e.grant_id}")
        rows.append(f"| {e.t} | {desc} | 场景脚本（两策略相同） |")
    for d in cap.decisions:
        if d["kind"] == "adapt_mode_change":
            rows.append(
                f"| {d['t']} | 失败率 {d['failure_rate']:.1%}，档位 "
                f"{d['from_mode']} → **{d['to_mode']}** | capacity |"
            )
        elif d["kind"] == "withdraw_next_batch":
            rows.append(
                f"| {d['t']} | **撤回下一批**（fr={d['failure_rate']:.1%}）；"
                f"召回未停机许可：{', '.join(d['revoked_pending_nodes']) or '无'} | capacity |"
            )
        elif d["kind"] == "grant_revoked":
            rows.append(f"| {d['t']} | 召回许可 {d['node']}（GRANTED→UP，预算释放） | capacity |")
        elif d["kind"] == "receipt_rejected" and d.get("reason") == "epoch_mismatch":
            rows.append(
                f"| {d['t']} | 拒绝 {d['node']} 的 epoch={d['receipt_epoch']} 旧回执"
                f"（当前 epoch={d['current_epoch']}） | 两策略均拒绝 |"
            )
        elif d["kind"] == "grant_issued":
            rows.append(
                f"| {d['t']} | 发放许可 {d['node']}（{d['grant_id']}，"
                f"stop_delay={d['stop_delay']}） | capacity |"
            )
    # 固定策略的关键不同动作
    fix = results["fixed"]
    for d in fix.decisions:
        if d["kind"] == "batch_blocked":
            rows.append(
                f"| {d['t']} | 固定批次申请 {d['requested']} 被双约束闸门拒绝：{d['reason']} | fixed |"
            )
        elif d["kind"] == "grant_issued":
            rows.append(
                f"| {d['t']} | 发放许可 {d['node']}（固定批次） | fixed |"
            )
    rows.sort(key=lambda r: int(r.split("|")[1].strip()) if r.startswith("| ") and r.split("|")[1].strip().isdigit() else 0)
    return "\n".join(rows)


def write_comparison(
    results: Dict[str, RunResult],
    scenario: Scenario,
    out_dir: Path,
) -> Dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    for r in results.values():
        write_run_artifacts(r, out_dir)

    svg = build_comparison_svg(results, scenario)
    svg_path = out_dir / "comparison.svg"
    svg_path.write_text(svg, encoding="utf-8")

    comparison_json = out_dir / "comparison.json"
    comparison_json.write_text(
        json.dumps(
            {
                "scenario": scenario.name,
                "seed": scenario.seed,
                "horizon": scenario.horizon,
                "config": scenario.config.__dict__,
                "metrics": {name: r.metrics for name, r in results.items()},
            },
            ensure_ascii=False, indent=2, sort_keys=True,
        ),
        encoding="utf-8",
    )

    md = _build_markdown(results, scenario, svg_path.name)
    md_path = out_dir / "comparison.md"
    md_path.write_text(md, encoding="utf-8")

    html_doc = _build_html(results, scenario, svg)
    html_path = out_dir / "report.html"
    html_path.write_text(html_doc, encoding="utf-8")

    return {
        "svg": svg_path, "markdown": md_path, "html": html_path,
        "json": comparison_json,
    }


def _build_markdown(results: Dict[str, RunResult], scenario: Scenario, svg_name: str) -> str:
    fm, cm = results["fixed"].metrics, results["capacity"].metrics
    lines = [
        "# 节点维护控制器：固定批次 vs 按服务容量调整",
        "",
        f"- 场景：`{scenario.name}`；种子 `{scenario.seed}`； horizon={scenario.horizon} tick",
        "- 复跑：`python3 -m maintenance_controller.demo`（或 `bash run_demo.sh`）",
        "- 所有时间单位为 tick（1 tick = 1 秒）；核心逻辑仅依赖 Python 标准库",
        "",
        "## 1. 结论速览",
        "",
        f"- 两种策略都**没有突破副本下限**（全程最小余量 "
        f"fixed={fm['min_floor_margin']}、capacity={cm['min_floor_margin']}，均 ≥ 0），"
        f"且都正确拒绝了 t=26 的上一轮旧回执（各 {fm['stale_receipts_rejected']} 次）。",
        f"- 容量策略根据**实测失败率**在 t={_mode_t(results['capacity'], 'slow')} 进入 SLOW、"
        f"t={_mode_t(results['capacity'], 'withdraw')} 进入 WITHDRAW，"
        f"撤回下一批并召回仍处于 GRANTED 的 n2；固定策略无反馈回路，n2 按原计划在故障期停机。",
        f"- 结果：失败请求 **{cm['total_failed_requests']} vs {fm['total_failed_requests']}**"
        f"（容量策略减少 {1 - cm['total_failed_requests'] / fm['total_failed_requests']:.0%}）；"
        f"窗口失败率峰值 {cm['peak_window_failure_rate']:.1%} vs {fm['peak_window_failure_rate']:.1%}；"
        f"容量策略完成全部维护的时刻为 t={cm['completion_time']}，固定策略为 t={fm['completion_time']}"
        "（固定批次更快完工，但以更高的请求失败为代价）。",
        "",
        "## 2. 指标对比",
        "",
        _metrics_table(results),
        "",
        "## 3. 对比图",
        "",
        f"![fixed-vs-capacity]({svg_name})",
        "",
        f"浏览器打开 [`report.html`](report.html) 可查看内嵌同图与本表；"
        "逐 tick 数据见 `fixed/ticks.csv`、`capacity/ticks.csv`，"
        "完整调度过程见各自 `decisions.jsonl`。",
        "",
        "## 4. 脚本时间线与关键调度过程",
        "",
        _event_timeline(scenario, results),
        "",
        "## 5. 双约束预算如何同时生效（不互相覆盖）",
        "",
        "每个候选批次都经过 `BudgetPlanner.evaluate`，两条约束**独立计算、合取准入**：",
        "",
        "- **约束 A 副本下限**：`总副本数 − 已占用预算节点(有效许可 ∪ FAILED) − 本批新增 ≥ min_replicas(=4)`。"
        "已发许可但迟迟未停的 GRANTED 节点（如 n2 在 t=10–t=34）与故障节点 n7 都计入已占用。",
        "- **约束 B 队列积压**：用与模拟器同一套状态机投影未来 12 tick 的队列峰值，"
        "要求 `peak_backlog ≤ max_backlog(=520)`。",
        "- 准入数 = `min(请求数, k_floor, k_backlog)`；trace 的 `budget_evaluation` 记录"
        " `k_floor / k_backlog / 两条 ok 标志 / 投影曲线`。例如 fixed 在 t=22 申请 [n3,n4] 时："
        "副本侧只允许 1 个（n1、n2 有效许可 + n7 故障已占 3），积压侧投影峰值 2143 超限允许 0 个，"
        "最终整批拒绝——两条约束各自给出了独立理由。",
        "",
        "## 6. 复跑与测试",
        "",
        "```bash",
        "# 一键：单元测试 + 双策略演示（产物写入 output/）",
        "bash run_demo.sh",
        "",
        "# 只跑演示并指定种子/输出目录",
        "python3 -m maintenance_controller.demo --seed 20261204 --out output",
        "",
        "# 仅跑某一种策略",
        "python3 -m maintenance_controller.demo --policy capacity",
        "",
        "# 单元/场景测试（标准库 unittest，无需安装依赖）",
        "python3 -m unittest discover -s tests -v",
        "```",
        "",
        "相同种子下两次运行的 `ticks.csv` 与 `decisions.jsonl` 完全一致"
        "（测试 `test_reproducibility` 固化这一点）。",
        "",
    ]
    return "\n".join(lines)


def _mode_t(result: RunResult, mode: str) -> Optional[int]:
    for d in result.decisions:
        if d["kind"] == "adapt_mode_change" and d.get("to_mode") == mode:
            return d["t"]
    if mode == "withdraw":
        for d in result.decisions:
            if d["kind"] == "withdraw_next_batch":
                return d["t"]
    return None


def _build_html(results: Dict[str, RunResult], scenario: Scenario, svg: str) -> str:
    fm, cm = results["fixed"].metrics, results["capacity"].metrics
    ratio = cm["total_failed_requests"] / fm["total_failed_requests"] if fm["total_failed_requests"] else 0
    tiles = [
        ("失败请求（容量/固定）", f"{cm['total_failed_requests']} / {fm['total_failed_requests']}",
         f"容量策略减少 {1 - ratio:.0%}"),
        ("窗口失败率峰值", f"{cm['peak_window_failure_rate']:.1%} / {fm['peak_window_failure_rate']:.1%}",
         "capacity / fixed"),
        ("旧回执拒绝", f"{cm['stale_receipts_rejected']} / {fm['stale_receipts_rejected']}",
         "epoch 围栏"),
        ("全部完成时间", f"t={cm['completion_time']} / t={fm['completion_time']}",
         "capacity / fixed"),
    ]
    tile_html = "".join(
        f'<div class="tile"><div class="tile-label">{_esc(label)}</div>'
        f'<div class="tile-value">{_esc(value)}</div>'
        f'<div class="tile-sub">{_esc(sub)}</div></div>'
        for label, value, sub in tiles
    )
    # 直接构造 HTML 表
    rows_html = []
    for label, key, fmt in _METRIC_ROWS:
        rows_html.append(
            "<tr>"
            f"<td>{_esc(label)}</td>"
            f"<td class='num'>{_esc(fmt(fm.get(key)))}</td>"
            f"<td class='num strong'>{_esc(fmt(cm.get(key)))}</td>"
            "</tr>"
        )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>节点维护控制器对比报告</title>
<style>
  :root {{ --surface:#fcfcfb; --ink:#0b0b0b; --secondary:#52514e; --muted:#898781;
          --grid:#e1e0d9; --blue:{COLOR_CAPACITY}; --orange:{COLOR_FIXED}; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:#f9f9f7; color:var(--ink);
         font-family:system-ui,-apple-system,"Segoe UI",sans-serif; line-height:1.55; }}
  main {{ max-width:1220px; margin:0 auto; padding:32px 28px 64px; }}
  h1 {{ font-size:26px; margin:0 0 6px; }}
  .meta {{ color:var(--secondary); font-size:13px; margin-bottom:24px; }}
  .tiles {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); gap:14px; margin:20px 0 28px; }}
  .tile {{ background:var(--surface); border:1px solid rgba(11,11,11,.10); border-radius:10px; padding:14px 16px; }}
  .tile-label {{ font-size:12px; color:var(--secondary); }}
  .tile-value {{ font-size:22px; font-weight:700; margin:4px 0 2px; font-variant-numeric:tabular-nums; }}
  .tile-sub {{ font-size:12px; color:var(--muted); }}
  .chart {{ background:var(--surface); border:1px solid rgba(11,11,11,.10); border-radius:12px; padding:8px; overflow-x:auto; }}
  .chart svg {{ width:100%; height:auto; display:block; min-width:980px; }}
  h2 {{ font-size:19px; margin:34px 0 12px; }}
  table {{ border-collapse:collapse; width:100%; background:var(--surface);
           border:1px solid rgba(11,11,11,.10); border-radius:10px; overflow:hidden; font-size:13px; }}
  th,td {{ padding:8px 12px; border-bottom:1px solid var(--grid); text-align:left; }}
  th {{ background:#f3f2ec; color:var(--secondary); font-weight:600; }}
  td.num,th.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  td.strong {{ color:var(--blue); font-weight:700; }}
  code {{ background:#efeee8; padding:1px 6px; border-radius:5px; font-size:12.5px; }}
  .note {{ color:var(--secondary); font-size:13px; }}
</style>
</head>
<body>
<main>
  <h1>节点维护控制器：固定批次 vs 按服务容量调整</h1>
  <div class="meta">场景 {_esc(scenario.name)} ｜ 种子 {_esc(scenario.seed)} ｜ horizon={scenario.horizon} tick ｜
  纯标准库确定性模拟，可 <code>python3 -m maintenance_controller.demo</code> 复跑</div>
  <section class="tiles">{tile_html}</section>
  <section class="chart">{svg}</section>
  <h2>指标明细</h2>
  <table>
    <thead><tr><th>指标</th><th class="num">固定批次 fixed</th><th class="num">按容量调整 capacity</th></tr></thead>
    <tbody>{''.join(rows_html)}</tbody>
  </table>
  <h2>说明</h2>
  <p class="note">两条硬约束（副本下限 min_replicas=4、队列积压上限 {scenario.config.max_backlog:.0f}）
  对两种策略同时生效、独立判定、合取准入；已发许可但未停机的 GRANTED 节点与故障节点都计入预算。
  容量策略依据 6 tick 窗口实测失败率执行 SLOW（≥{scenario.config.warn_fr:.0%}）/
  WITHDRAW（≥{scenario.config.critical_fr:.0%}），危急时撤回下一批并召回尚未摘流的许可。
  t=26 的 epoch=0 旧恢复回执被代际围栏拒绝。逐 tick 数据与完整决策见输出目录 CSV/JSONL。</p>
</main>
</body>
</html>
"""


def render_console_summary(results: Dict[str, RunResult], scenario: Scenario) -> str:
    order = [p for p in ("fixed", "capacity") if p in results]
    labels = {"fixed": "固定批次", "capacity": "容量调整"}
    lines = [
        "",
        "=" * (40 + 22 * len(order)),
        f" 节点维护控制器演示  场景={scenario.name}  seed={scenario.seed}  horizon={scenario.horizon}",
        "=" * (40 + 22 * len(order)),
        f"{'指标':<26}" + "".join(f"{labels[p]:>22}" for p in order),
        "-" * (26 + 22 * len(order)),
    ]

    def cell(p: str, key: str, fmt) -> str:
        return fmt(results[p].metrics.get(key))

    rows = [
        ("失败请求数", "total_failed_requests", lambda v: f"{v:,}"),
        ("全程失败率", "overall_failure_rate", lambda v: f"{v:.2%}"),
        ("窗口失败率峰值", "peak_window_failure_rate", lambda v: f"{v:.2%}"),
        ("积压峰值", "peak_backlog", lambda v: f"{v:.0f}"),
        ("副本下限违约 tick", "floor_violation_ticks", lambda v: str(len(v))),
        ("旧回执拒绝", "stale_receipts_rejected", lambda v: str(v)),
        ("SLOW / WITHDRAW", None, None),
        ("许可召回", "grants_revoked", lambda v: str(v)),
        ("完成目标 / 完工 t", None, None),
    ]
    for label, key, fmt in rows:
        vals = []
        for p in order:
            m = results[p].metrics
            if label == "SLOW / WITHDRAW":
                vals.append(f"{m['slow_entries']} / {m['withdraw_entries']}")
            elif label == "完成目标 / 完工 t":
                vals.append(f"{m['completed_targets']}/5 @t={m['completion_time']}")
            else:
                vals.append(fmt(m[key]))
        lines.append(f"{label:<26}" + "".join(f"{v:>22}" for v in vals))
    lines.append("-" * (26 + 22 * len(order)))

    if "capacity" in results:
        cap = results["capacity"]
        lines.append(" 容量策略关键调度：")
        for d in cap.decisions:
            if d["kind"] == "adapt_mode_change":
                lines.append(
                    f"   t={d['t']:>3}  失败率 {d['failure_rate']:.1%} -> {d['to_mode']}"
                )
            elif d["kind"] == "withdraw_next_batch":
                lines.append(
                    f"   t={d['t']:>3}  WITHDRAW：撤回下一批，召回 {d['revoked_pending_nodes']}"
                )
            elif d["kind"] == "receipt_rejected" and d.get("reason") == "epoch_mismatch":
                lines.append(
                    f"   t={d['t']:>3}  拒绝 {d['node']} 的上一轮"
                    f"(epoch={d['receipt_epoch']})恢复回执"
                )
    lines.append("=" * (40 + 22 * len(order)))
    return "\n".join(lines)
