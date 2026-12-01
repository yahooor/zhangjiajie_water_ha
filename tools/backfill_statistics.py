"""把历史账单周期的抄表读数回填进累计用水传感器的长期统计。

原理：
  - 上游只提供账单时点的累计读数（月度台阶，无日内数据），因此回填点
    = 每月自动扣款结算时点（xzyf）的 bybs；
  - 以最早账单的上期读数为锚点，回填点 sum = bybs − 锚点；
    有现存统计时，以最末账单读数计算的累计量与实机序列衔接；
  - 月度 change 等于相邻回填点的 sum 之差，即对应账单用量。

用法（在仓库根运行；会写入真实 Home Assistant 长期统计）：
  python tools/backfill_statistics.py --usage /path/outside-repo/verified-usage.json --payment /path/outside-repo/verified-payment.json --statistic-id sensor.example_latest_reading

默认只预览。使用 --apply --target 指定现有运维配置中的 HA 地址后才会写入。

请将示例中的占位路径替换为仓库外、已经核实且与目标水表匹配的真实用水与缴费账单。
禁止使用仓库中的任何测试 fixtures（包括历史路径 tests/fixtures/real/）回填实机。
"""
from __future__ import annotations

import argparse
import calendar
import json
import math
import re
import runpy
import sys
from datetime import date, datetime, timedelta
from itertools import pairwise
from pathlib import Path


def settlement_times(payment: list) -> dict[str, str]:
    """账单月份 -> 自动扣款结算时间（xzyf 日期 + sfsj 时刻，默认 04:00）"""
    out: dict[str, str] = {}
    for p in payment:
        try:
            if float(p.get("jfje")) != 0:
                continue
            raw = str(p.get("xzyf", "")).strip()
            if not re.fullmatch(r"[0-9]{8}", raw):
                continue
            settlement_day = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        except (TypeError, ValueError, OverflowError):
            continue
        timestamp = str(p.get("sfsj") or "").strip()
        try:
            hour = datetime.fromisoformat(timestamp).hour if len(timestamp) > 10 else 4
        except ValueError:
            hour = 4
        out.setdefault(raw[:6], f"{settlement_day.isoformat()}T{hour:02d}:00:00+08:00")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--usage", type=Path, required=True)
    ap.add_argument("--payment", type=Path, required=True)
    ap.add_argument("--statistic-id", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--target", help="已核对的局域网 HA 地址，须和 haops 的 HA_URL 一致")
    ap.add_argument("--haops-path", type=Path, default=Path.home() / ".workbuddy/tools/haops/haops.py")
    args = ap.parse_args()
    if not re.fullmatch(r"sensor\.[a-z0-9_]+", args.statistic_id):
        ap.error("--statistic-id 必须是累计用水传感器的实体 ID")
    fixture_root = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
    if args.apply and not args.target:
        ap.error("--apply 需要 --target")
    if args.apply and any(p.resolve().is_relative_to(fixture_root) for p in (args.usage, args.payment)):
        ap.error("测试 fixtures 只能用于预览")

    try:
        usage = json.loads(args.usage.read_text(encoding="utf-8"))
        payment = json.loads(args.payment.read_text(encoding="utf-8"))
        if not isinstance(usage, list) or not usage or not isinstance(payment, list):
            raise ValueError("需要非空用水账单及缴费记录数组")
        if any(not isinstance(row, dict) for row in [*usage, *payment]):
            raise ValueError("账单记录必须是对象")
        ordered = sorted(usage, key=lambda r: r["ysny"])
        months = [row["ysny"] for row in ordered]
        if len(months) != len(set(months)) or any(
            not re.fullmatch(r"[0-9]{6}", month)
            or not 2 <= int(month[:4]) <= 9999 or not 1 <= int(month[4:]) <= 12
            for month in months
        ):
            raise ValueError("用水记录账期重复或格式无效")
        readings = [float(row["bybs"]) for row in ordered]
        anchor = float(ordered[0]["sybs"])
        values = [anchor, *readings]
        if not all(math.isfinite(value) for value in values) or values != sorted(values):
            raise ValueError("累计读数须为有限、非递减数值")
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as err:
        ap.error(f"账单不能回填: {err}")
    settle = settlement_times(payment)
    # 锚点 = 最早账单的上期读数（= 上一年末累计读数）：
    # 合成基线点（上年末，sum=0）后全序列 sum >= 0，且每月 change == 当期账单用量
    target_live_sum = round(readings[-1] - anchor, 3)
    print(f"锚点: 最早账单上期读数 {anchor:g}（{ordered[0]['ysny'][:4]}年末），"
          f"live 目标 sum = {target_live_sum:g}")

    def month_end(ym: str) -> str:
        y, m = int(ym[:4]), int(ym[4:6])
        return f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}T23:00:00+08:00"

    stats = []
    # 基线点：最早账单的上年末（无它则首月 change 无法计算）
    base_ym = ordered[0]["ysny"]
    by, bm = int(base_ym[:4]), int(base_ym[4:6])
    if bm == 1:
        base_date = f"{by - 1:04d}-12-31T23:00:00+08:00"
    else:
        base_date = f"{by:04d}-{bm - 1:02d}-{calendar.monthrange(by, bm - 1)[1]:02d}T23:00:00+08:00"
    stats.append({"start": base_date, "state": anchor, "sum": 0.0})
    print(f"  基线 {base_date} state={anchor:g} sum=0")

    last_point = base_date
    for rec in ordered:
        ym = str(rec["ysny"])
        bybs = float(rec["bybs"])
        start = settle.get(ym) or month_end(ym)  # 有结算用结算时点，否则月末
        stats.append({
            "start": start,
            "state": bybs,
            "sum": round(bybs - anchor, 3),
        })
        last_point = max(last_point, start)
        src_tag = "结算" if ym in settle else "月末"
        print(f"  点位[{src_tag}] {start} state={bybs:g} sum={bybs - anchor:g}")

    dates = [datetime.fromisoformat(point["start"]) for point in stats]
    if any(left >= right for left, right in pairwise(dates)):
        ap.error("统计点位日期重叠或倒序")
    if not args.apply:
        print(f"预览完成：{args.statistic_id}，{len(stats)} 个点位，未连接 HA。")
        return 0

    try:
        ops = runpy.run_path(str(args.haops_path))
        config = ops["Cfg"](strict=True)
        target = ops["_marketplace_origin"](args.target)
        if not target or target != ops["_marketplace_origin"](config.url):
            raise ValueError("目标必须匹配 haops 的 HA_URL")
        ws_call = ops["ws_call"]
        registry = ws_call(config, "config/entity_registry/list", base=target)
        entity = next((row for row in registry.get("result") or []
                       if row.get("entity_id") == args.statistic_id), {})
        entry_id = entity.get("config_entry_id")
        domain = "zhangjiajie_water"
        if (not registry.get("success") or not entry_id or entity.get("platform") != domain
                or entity.get("disabled_by") or entity.get("unique_id") != f"{entry_id}_latest_reading"):
            raise ValueError("目标实体须为已启用的张家界供水累计用水传感器")
    except (OSError, RuntimeError, ValueError, KeyError) as err:
        ap.error(f"目标预检失败: {err}")

    metadata = {
        "statistic_id": args.statistic_id,
        "source": "recorder",
        "name": "累计用水",
        "has_sum": True,
        "has_mean": False,
        "unit_of_measurement": "m³",
    }
    r = ws_call(config, "recorder/import_statistics", {"metadata": metadata, "stats": stats},
                base=target, guard=(domain, entry_id))
    print("import:", r.get("success"), r.get("error", ""))
    if not r.get("success"):
        return 1

    # live 侧幂等调整：目标 sum（= 最新读数 − 锚点）减当前 live 末端 sum
    adj_start = (datetime.fromisoformat(last_point) + timedelta(hours=1)).isoformat()
    probe = ws_call(config, "recorder/statistics_during_period", {
        "statistic_ids": [args.statistic_id],
        "start_time": adj_start,
        "period": "hour",
        "types": ["sum"],
    }, base=target, guard=(domain, entry_id))
    if not probe.get("success"):
        print("历史点已导入，读取现有累计值失败，未调整累计值。", file=sys.stderr)
        return 1
    rows = (probe.get("result") or {}).get(args.statistic_id) or []
    if rows and rows[-1].get("sum") is not None:
        current = rows[-1]["sum"]
        delta = round(target_live_sum - current, 3)
        print(f"live 末端 sum={current:g}，目标 {target_live_sum:g}，adjust {delta:+g}")
        if abs(delta) > 1e-9:
            adj = ws_call(config, "recorder/adjust_sum_statistics", {
                "statistic_id": args.statistic_id,
                "start_time": adj_start,
                "adjustment": delta,
                "adjustment_unit_of_measurement": "m³",
            }, base=target, guard=(domain, entry_id))
            print("adjust:", adj.get("success"), adj.get("error", ""))
            if not adj.get("success"):
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
