"""主线③ 只读离线回放门禁评估器（D8）：严格执行 G1–G6 一票否决硬门禁，仅考核“原拒新放”边际增量集 Δ。

使用方式（纯只读，绝不改动任何实时运行态或阈值）：
    python -m tools.crossex_exec.replay_eval --input samples.jsonl --mode ioc --order-usd-max 15
    python -m tools.crossex_exec.replay_eval --input samples.jsonl --mode maker --order-usd-max 15
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import random
import sys


Z_95_TWO_SIDED = 1.959963984540054

# 蓝图 §五 G1–G6 硬门禁常量（严禁擅自放宽）
GATES_SPEC = {
    'ioc': {
        'min_hours': 72.0,
        'min_clusters': 300,
        'min_bases': 25,
        'max_base_share': 0.15,
        'min_win_rate': 0.60,
        'min_wilson_lb': 0.50,
        'min_mean_bps': 4.5,
        'min_bootstrap_lb_bps': 1.5,
        'max_adverse_5s_rate': 0.12,
        'max_single_leg_failures': 0,
        'max_dd_multiplier': 1.5,
        'min_p99_tail_bps': -35.0,
        'min_bucket_mean_bps': -1.0,
    },
    'maker': {
        'min_hours': 72.0,
        'min_clusters': 150,
        'min_bases': 15,
        'max_base_share': 0.15,
        'min_win_rate': 0.58,
        'min_wilson_lb': 0.50,
        'min_mean_bps': 3.5,
        'min_bootstrap_lb_bps': 1.0,
        'min_markout_500ms_bps': -3.0,
        'max_emergency_hedge_rate': 0.025,
        'max_single_leg_stuck_gt3s': 0,
        'max_dd_multiplier': 1.5,
        'min_p99_tail_bps': -30.0,
        'min_bucket_mean_bps': -1.0,
    },
}


def wilson_lower_bound(wins: int, total: int, z: float = Z_95_TWO_SIDED) -> float:
    """计算二项比例的 Wilson 95% 置信下界（总样本 <= 0 返回 0.0）。"""
    if total <= 0:
        return 0.0
    p = wins / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = p + z2 / (2.0 * total)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
    return max(0.0, (center - margin) / denom)


def percentile_lower_tail(values: list[float], q: float) -> float:
    """计算排序数组下尾分位数（例如 q=0.01 代表最差 1% 即单笔 P99 尾部；空列表返回 -inf）。"""
    if not values:
        return float('-inf')
    xs = sorted(values)
    idx = max(0, min(len(xs) - 1, int(math.floor(q * (len(xs) - 1)))))
    return xs[idx]


def block_bootstrap_mean_lb(
    clusters: list[dict],
    *,
    iterations: int = 10_000,
    seed: int = 20261218,
    alpha: float = 0.05,
) -> float:
    """按 (base, 1h) 分块执行确定性 Block-Bootstrap，返回单/双侧 95% 下界（取 alpha/2 分位）。"""
    if not clusters or iterations <= 0:
        return float('-inf')
    blocks_map: dict[tuple[str, int], list[float]] = defaultdict(list)
    for row in clusters:
        bkey = (str(row['base']), int(float(row['ts']) // 3600))
        blocks_map[bkey].append(float(row['net_bps']))
    blocks = [(sum(vals), len(vals)) for vals in blocks_map.values()]
    n_blocks = len(blocks)
    if n_blocks == 0:
        return float('-inf')
    rng = random.Random(seed)
    means = [0.0] * iterations
    for it in range(iterations):
        s_bps = 0.0
        s_cnt = 0
        for _ in range(n_blocks):
            b_sum, b_cnt = blocks[rng.randrange(n_blocks)]
            s_bps += b_sum
            s_cnt += b_cnt
        means[it] = s_bps / s_cnt if s_cnt > 0 else float('-inf')
    means.sort()
    idx = max(0, min(iterations - 1, int(math.floor((alpha / 2.0) * iterations))))
    return means[idx]


def filter_delta_records(records: list[dict], *, baseline_started_at: float | None = None) -> list[dict]:
    """严格筛选主线①②上线新基线之后的“原拒新放”边际增量集 Δ。"""
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if rec.get('previously_rejected') is not True or rec.get('newly_admitted') is not True:
            continue
        ts = rec.get('ts')
        if ts is None or isinstance(ts, bool):
            continue
        try:
            ts_f = float(ts)
            net_bps = float(rec['net_bps'])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(ts_f) and math.isfinite(net_bps)):
            continue
        if baseline_started_at is not None and ts_f < baseline_started_at:
            continue
        base = rec.get('base')
        if not isinstance(base, str) or not base.strip():
            continue
        out.append(dict(rec, ts=ts_f, net_bps=net_bps, base=base.strip().upper()))
    out.sort(key=lambda r: (r['ts'], r['base']))
    return out


def deduplicate_clusters_60s(records: list[dict]) -> list[dict]:
    """按 60 秒滑动窗口同币去重成独立事件簇（以每个簇首条触发时间为起点，60s 内同币后续样本归入同一簇）。"""
    last_ts: dict[str, float] = {}
    clusters: list[dict] = []
    for rec in sorted(records, key=lambda r: (r['ts'], r['base'])):
        base = rec['base']
        prev = last_ts.get(base)
        if prev is not None and (rec['ts'] - prev) < 60.0:
            continue
        last_ts[base] = rec['ts']
        clusters.append(rec)
    return clusters


def _record_pnl_usd(rec: dict, default_notional: float) -> float:
    raw_pnl = rec.get('net_pnl_usd')
    if raw_pnl is not None and not isinstance(raw_pnl, bool):
        val = float(raw_pnl)
        if math.isfinite(val):
            return val
    raw_notional = rec.get('notional_usd', default_notional)
    notional = float(raw_notional) if raw_notional is not None and not isinstance(raw_notional, bool) else default_notional
    return float(rec['net_bps']) * notional / 10000.0


def compute_max_drawdown_usd(clusters: list[dict], default_notional: float) -> float:
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for rec in clusters:
        equity += _record_pnl_usd(rec, default_notional)
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _check_toxic_and_single_leg(samples: list[dict], mode: str, spec: dict) -> tuple[bool, dict]:
    """G4 单腿/毒流一票否决检验：在全量原始样本上执行，且缺失或非布尔关键字段一律 fail-closed 判不通过。"""
    n = len(samples)
    if n == 0:
        return False, {'reason': 'empty_samples'}
    if mode == 'ioc':
        adv_cnt = 0
        single_fail = 0
        for r in samples:
            adv = r.get('adverse_break_5s')
            slf = r.get('single_leg_failure')
            if type(adv) is not bool or type(slf) is not bool:
                return False, {'reason': 'missing_or_invalid_ioc_g4_fields'}
            if adv:
                adv_cnt += 1
            if slf:
                single_fail += 1
        adv_rate = adv_cnt / n
        ok = (adv_rate <= spec['max_adverse_5s_rate'] and single_fail <= spec['max_single_leg_failures'])
        return ok, {
            'samples_checked': n,
            'adverse_break_5s_rate': round(adv_rate, 6),
            'single_leg_failures': single_fail,
        }
    # maker
    markouts = []
    eh_cnt = 0
    stuck_cnt = 0
    for r in samples:
        mv = r.get('markout_500ms_bps')
        eh = r.get('emergency_hedge')
        st = r.get('single_leg_stuck_gt3s')
        if mv is None or isinstance(mv, bool):
            return False, {'reason': 'missing_markout_500ms_bps'}
        if type(eh) is not bool or type(st) is not bool:
            return False, {'reason': 'missing_or_invalid_maker_g4_fields'}
        mf = float(mv)
        if not math.isfinite(mf):
            return False, {'reason': 'invalid_markout_500ms_bps'}
        markouts.append(mf)
        if eh:
            eh_cnt += 1
        if st:
            stuck_cnt += 1
    mean_markout = sum(markouts) / n
    eh_rate = eh_cnt / n
    ok = (
        mean_markout >= spec['min_markout_500ms_bps']
        and eh_rate <= spec['max_emergency_hedge_rate']
        and stuck_cnt <= spec['max_single_leg_stuck_gt3s']
    )
    return ok, {
        'samples_checked': n,
        'mean_markout_500ms_bps': round(mean_markout, 4),
        'emergency_hedge_rate': round(eh_rate, 6),
        'single_leg_stuck_gt3s': stuck_cnt,
    }


def evaluate_replay_gates(
    records: list[dict],
    *,
    mode: str = 'ioc',
    order_usd_max: float = 15.0,
    baseline_started_at: float | None = None,
    bootstrap_iters: int = 10_000,
    bootstrap_seed: int = 20261218,
    sensitivity_variants: dict[str, list[dict]] | None = None,
) -> dict:
    """按蓝图 §五 G1–G6 一票否决硬门禁离线评估候选放宽策略（只读，仅对边际增量集 Δ 评估）。"""
    if mode not in GATES_SPEC:
        raise ValueError(f'unsupported_mode:{mode}')
    if not (isinstance(order_usd_max, (int, float)) and not isinstance(order_usd_max, bool)
            and math.isfinite(order_usd_max) and order_usd_max > 0):
        raise ValueError('invalid_order_usd_max')
    spec = GATES_SPEC[mode]
    delta_raw = filter_delta_records(records, baseline_started_at=baseline_started_at)
    clusters = deduplicate_clusters_60s(delta_raw)
    n = len(clusters)

    # G1: 样本规模与分散度
    if n >= 2:
        span_hours = (clusters[-1]['ts'] - clusters[0]['ts']) / 3600.0
    else:
        span_hours = 0.0
    base_counts = Counter(r['base'] for r in clusters)
    unique_bases = len(base_counts)
    max_base_share = (max(base_counts.values()) / n) if n > 0 else 1.0
    g1_ok = (
        span_hours >= spec['min_hours']
        and n >= spec['min_clusters']
        and unique_bases >= spec['min_bases']
        and max_base_share <= spec['max_base_share']
    )
    g1 = {
        'passed': g1_ok,
        'span_hours': round(span_hours, 3),
        'clusters': n,
        'unique_bases': unique_bases,
        'max_base_share': round(max_base_share, 6),
    }

    # G2: 扣费净胜率 + Wilson 95% 下界
    wins = sum(1 for r in clusters if r['net_bps'] > 0.0)
    win_rate = (wins / n) if n > 0 else 0.0
    w_lb = wilson_lower_bound(wins, n)
    g2_ok = (n > 0 and win_rate >= spec['min_win_rate'] and w_lb > spec['min_wilson_lb'])
    g2 = {
        'passed': g2_ok,
        'wins': wins,
        'win_rate': round(win_rate, 6),
        'wilson_95_lb': round(w_lb, 6),
    }

    # G3: 扣费净期望 + (base, 1h) Block-Bootstrap 95% 下界
    bps_list = [r['net_bps'] for r in clusters]
    mean_bps = (sum(bps_list) / n) if n > 0 else float('-inf')
    boot_lb = block_bootstrap_mean_lb(clusters, iterations=bootstrap_iters, seed=bootstrap_seed) if n > 0 else float('-inf')
    g3_ok = (n > 0 and mean_bps >= spec['min_mean_bps'] and boot_lb >= spec['min_bootstrap_lb_bps'])
    g3 = {
        'passed': g3_ok,
        'mean_net_bps': round(mean_bps, 4) if math.isfinite(mean_bps) else None,
        'bootstrap_95_lb_bps': round(boot_lb, 4) if math.isfinite(boot_lb) else None,
        'bootstrap_iters': bootstrap_iters,
    }

    # G4: 单腿 / 毒流（全量 delta_raw 严审，绝不因 60s 去重漏掉同簇内失败/毒流样本）
    g4_ok, g4_detail = _check_toxic_and_single_leg(delta_raw, mode, spec)
    g4 = {'passed': g4_ok, **g4_detail}

    # G5: 最大回撤 & 单笔 P99 尾部（全量 delta_raw 严审，绝不隐藏同簇内亏损与尾部回撤）
    raw_bps_list = [r['net_bps'] for r in delta_raw]
    n_raw = len(delta_raw)
    max_dd = compute_max_drawdown_usd(delta_raw, order_usd_max) if n_raw > 0 else float('inf')
    max_dd_cap = spec['max_dd_multiplier'] * order_usd_max
    p99_tail = percentile_lower_tail(raw_bps_list, 0.01) if n_raw > 0 else float('-inf')
    g5_ok = (n_raw > 0 and max_dd <= max_dd_cap and p99_tail >= spec['min_p99_tail_bps'])
    g5 = {
        'passed': g5_ok,
        'max_drawdown_usd': round(max_dd, 4) if math.isfinite(max_dd) else None,
        'max_drawdown_cap_usd': round(max_dd_cap, 4),
        'p99_tail_bps': round(p99_tail, 4) if math.isfinite(p99_tail) else None,
    }

    # G6: 样本外后 30% 时段全达标（按时间跨度切分）+ 参数 ±1 档不崩（fail-closed）+ 任一币/所对子分桶净期望 >= -1 bps
    if n_raw >= 2 and delta_raw[-1]['ts'] > delta_raw[0]['ts']:
        t_cut = delta_raw[0]['ts'] + 0.70 * (delta_raw[-1]['ts'] - delta_raw[0]['ts'])
        oos = [r for r in clusters if r['ts'] >= t_cut]
        oos_raw = [r for r in delta_raw if r['ts'] >= t_cut]
    else:
        oos = []
        oos_raw = []
    if oos and oos_raw:
        oos_n = len(oos)
        oos_bps = [r['net_bps'] for r in oos]
        oos_raw_bps = [r['net_bps'] for r in oos_raw]
        oos_mean = sum(oos_bps) / oos_n
        oos_wr = sum(1 for x in oos_bps if x > 0.0) / oos_n
        oos_g4_ok, _ = _check_toxic_and_single_leg(oos_raw, mode, spec)
        oos_tail = percentile_lower_tail(oos_raw_bps, 0.01)
        oos_ok = (
            oos_mean >= spec['min_mean_bps']
            and oos_wr >= spec['min_win_rate']
            and oos_g4_ok
            and oos_tail >= spec['min_p99_tail_bps']
        )
    else:
        oos_mean = float('-inf')
        oos_wr = 0.0
        oos_tail = float('-inf')
        oos_ok = False

    # 子分桶检验：按币种（base）和交易所对（venue_pair，如有）均需净期望 >= -1 bps
    bucket_vals: dict[str, list[float]] = defaultdict(list)
    for r in clusters:
        bucket_vals[f"base:{r['base']}"].append(r['net_bps'])
        vp = r.get('venue_pair')
        if isinstance(vp, str) and vp.strip():
            bucket_vals[f"pair:{vp.strip()}"].append(r['net_bps'])
    worst_bucket = None
    worst_bucket_mean = float('inf')
    for bk, vals in bucket_vals.items():
        m = sum(vals) / len(vals)
        if m < worst_bucket_mean:
            worst_bucket_mean = m
            worst_bucket = bk
    buckets_ok = bool(bucket_vals) and worst_bucket_mean >= spec['min_bucket_mean_bps']

    # 参数 ±1 档敏感性不崩校验（fail-closed：未提供或为空一律不通过；每档须净期望 > 0、胜率 > 0.50、全量 G4 通过）
    sens_report: dict[str, dict] = {}
    if not isinstance(sensitivity_variants, dict) or not sensitivity_variants:
        sens_ok = False
        sens_report = {'_error': {'passed': False, 'reason': 'missing_sensitivity_variants'}}
    else:
        sens_ok = True
        for vname, vrecords in sensitivity_variants.items():
            vraw = filter_delta_records(vrecords, baseline_started_at=baseline_started_at)
            vclusters = deduplicate_clusters_60s(vraw)
            vn = len(vclusters)
            if vn == 0 or not vraw:
                sens_ok = False
                sens_report[vname] = {'passed': False, 'clusters': 0}
                continue
            vmean = sum(r['net_bps'] for r in vclusters) / vn
            vwr = sum(1 for r in vclusters if r['net_bps'] > 0.0) / vn
            vg4_ok, _ = _check_toxic_and_single_leg(vraw, mode, spec)
            vok = (vmean > 0.0 and vwr > 0.50 and vg4_ok)
            sens_report[vname] = {
                'passed': vok,
                'clusters': vn,
                'mean_net_bps': round(vmean, 4),
                'win_rate': round(vwr, 6),
                'g4_passed': vg4_ok,
            }
            if not vok:
                sens_ok = False

    g6_ok = oos_ok and buckets_ok and sens_ok
    g6 = {
        'passed': g6_ok,
        'oos_clusters': len(oos),
        'oos_mean_bps': round(oos_mean, 4) if math.isfinite(oos_mean) else None,
        'oos_win_rate': round(oos_wr, 6),
        'oos_p99_tail_bps': round(oos_tail, 4) if math.isfinite(oos_tail) else None,
        'oos_passed': oos_ok,
        'worst_bucket': worst_bucket,
        'worst_bucket_mean_bps': round(worst_bucket_mean, 4) if math.isfinite(worst_bucket_mean) else None,
        'buckets_passed': buckets_ok,
        'sensitivity_passed': sens_ok,
        'sensitivity': sens_report,
    }

    gates = {'G1': g1, 'G2': g2, 'G3': g3, 'G4': g4, 'G5': g5, 'G6': g6}
    vetoed_by = [name for name, g in gates.items() if not g['passed']]
    return {
        'mode': mode,
        'passed': len(vetoed_by) == 0,
        'vetoed_by': vetoed_by,
        'raw_records': len(records),
        'delta_records': len(delta_raw),
        'delta_clusters': n,
        'gates': gates,
    }


def load_records(path: str | Path) -> list[dict]:
    """只读加载 JSON 或 JSONL 回放样本文件。"""
    p = Path(path)
    text = p.read_text(encoding='utf-8').strip()
    if not text:
        return []
    if text[0] == '[':
        data = json.loads(text)
        return data if isinstance(data, list) else []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if isinstance(row, dict):
            out.append(row)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='CrossEx 主线③ 只读离线回放 G1–G6 门禁评估器')
    parser.add_argument('--input', required=True, help='JSON 或 JSONL 回放样本路径（只读）')
    parser.add_argument('--mode', choices=('ioc', 'maker'), default='ioc')
    parser.add_argument('--order-usd-max', type=float, default=15.0)
    parser.add_argument('--baseline-started-at', type=float, default=None)
    parser.add_argument('--bootstrap-iters', type=int, default=10_000)
    parser.add_argument('--seed', type=int, default=20261218)
    parser.add_argument('--sensitivity-variants', default=None, help='参数 ±1 档敏感性变体 JSON 文件（映射 variant_name -> records 列表，缺失则 G6 fail-closed）')
    args = parser.parse_args(argv)
    records = load_records(args.input)
    variants = None
    if args.sensitivity_variants:
        raw_v = json.loads(Path(args.sensitivity_variants).read_text(encoding='utf-8'))
        if isinstance(raw_v, dict):
            variants = {str(k): v for k, v in raw_v.items() if isinstance(v, list)}
    report = evaluate_replay_gates(
        records,
        mode=args.mode,
        order_usd_max=args.order_usd_max,
        baseline_started_at=args.baseline_started_at,
        bootstrap_iters=args.bootstrap_iters,
        bootstrap_seed=args.seed,
        sensitivity_variants=variants,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['passed'] else 2


if __name__ == '__main__':
    sys.exit(main())
