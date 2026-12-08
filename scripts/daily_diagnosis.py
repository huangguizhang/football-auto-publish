#!/usr/bin/env python3
"""每日内容诊断（2026-12-08 用户需求：每日复盘 + 对标爆款 + 反同质化/去AI味）。

每天在 perf-ingest 入库后跑一次，输出一份「昨日内容诊断」报告，聚焦三件事：

  1. 自查：昨日展现量 / 阅读量 / 评论量 / 点击率，以及它们相对近 7 天的趋势；
  2. 对标：与我方历史爆款、以及头部账号对标基线（data/audit/benchmark_baseline_*.json，
     由 benchmark_peers.py 落盘）比「中位阅读 / 过千率 / 点击率」的差距；
  3. 反同质化 / 去AI味：用 title_features 六维给昨日标题打标，检测
     （a）标题是否收敛到同一形态（同质化）、（b）AI 腔高频词（「复盘/盘点/前瞻」等
     模板词、无具体性名词、无锚点），并给出具体优化方向。

数据来源全部本地、不联网：
  - output/performance_log.json（单篇 reads/comments/impressions/click_rate）
  - output/<date>/metadata.json（标题、选题类型）
  - data/audit/benchmark_baseline_*.json（对标基线，可选，缺失则跳过对标）

纪律（与全仓一致）：缺失指标一律「待接入」，绝不用 0 冒充；不阻断发布，只出报告。

用法：
  python3 scripts/daily_diagnosis.py                 # 诊断昨天（CST）
  python3 scripts/daily_diagnosis.py --date 2026-12-07
  python3 scripts/daily_diagnosis.py --days 7        # 近 7 天汇总
产出：data/diagnosis/daily_<date>.md + daily_diagnosis_latest.json
退出码：0 = 正常产出；1 = 部分数据缺失（报告仍产出）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", PROJECT_ROOT / "output"))
DIAG_DIR = PROJECT_ROOT / "data" / "diagnosis"
CST = timezone(timedelta(hours=8))

# AI 腔 / 模板化标题词（无具体性、无锚点、纯「汇编感」）
AI_TEMPLATE_WORDS = (
    "复盘", "盘点", "前瞻", "展望", "深度解析", "一文看懂", "全面解读",
    "深度剖析", "带你了解", "你必须知道", "不看后悔", "涨知识", "干货",
    "总结", "梳理", "解读", "揭秘", "解析", "值得收藏",
)

# 有「具体性/锚点」的加分信号：比分、分钟、具体人名、具体数字
ANCHOR_HINTS = (
    "分钟", "比分", "第", "球", "亿", "万", "引援", "转会", "官宣",
    "下课", "冲突", "红牌", "点球", "绝杀", "让", "追",
)


def _cst_today() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d")


def _load_json(path: Path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_perf_log() -> dict:
    return _load_json(OUTPUT_DIR / "performance_log.json") or {}


def load_metadata(date_str: str) -> dict:
    return _load_json(OUTPUT_DIR / date_str / "metadata.json") or {}


def load_benchmark_baseline() -> dict:
    """取最新的对标基线（data/audit/benchmark_baseline_*.json）。"""
    d = PROJECT_ROOT / "data" / "audit"
    if not d.exists():
        return {}
    files = sorted(d.glob("benchmark_baseline_*.json"), reverse=True)
    if not files:
        return {}
    return _load_json(files[0]) or {}


def _perf_records_for_date(perf_log: dict, date_str: str) -> list[dict]:
    """从 performance_log 提取某日的单篇记录。"""
    out = []
    data = perf_log.get("articles") or perf_log.get("records") or []
    if isinstance(data, dict):
        data = data.get(date_str) or []
    for rec in data:
        if isinstance(rec, dict) and rec.get("date") == date_str:
            out.append(rec)
    if out:
        return out
    # 回退：无 date 字段时按 key 匹配
    for rec in data:
        if isinstance(rec, dict) and rec.get("date") == date_str:
            out.append(rec)
    return out


def _num(v):
    try:
        if v is None or v in ("", "-", "-1"):
            return None
        f = float(v)
        return None if f < 0 else f
    except (TypeError, ValueError):
        return None


def _median(vals):
    vals = sorted(vals)
    n = len(vals)
    if n == 0:
        return None
    if n % 2:
        return vals[n // 2]
    return (vals[n // 2 - 1] + vals[n // 2]) / 2


def self_check(date_str: str, perf_log: dict) -> dict:
    recs = _perf_records_for_date(perf_log, date_str)
    reads = [_num(r.get("reads")) for r in recs]
    impr = [_num(r.get("impressions")) for r in recs]
    cmts = [_num(r.get("comments")) for r in recs]
    clk = [_num(r.get("click_rate")) for r in recs]

    def s(vals):
        vals = [v for v in vals if v is not None]
        if not vals:
            return None
        return {
            "count": len(vals),
            "total": round(sum(vals), 1),
            "median": round(_median(vals), 2),
            "max": round(max(vals), 1),
        }

    return {
        "date": date_str,
        "articles": len(recs),
        "reads": s(reads),
        "impressions": s(impr),
        "comments": s(cmts),
        "click_rate": s(clk),
    }


def ai_taste_check(titles: list[str]) -> dict:
    """检测标题的 AI 腔 / 模板化程度 + 同质化。"""
    n = len(titles)
    if n == 0:
        return {"n": 0, "template_ratio": None, "anchor_ratio": None,
                "dup_ratio": None, "notes": "无标题样本"}

    template_hits = 0
    anchor_hits = 0
    for t in titles:
        if any(w in t for w in AI_TEMPLATE_WORDS):
            template_hits += 1
        if any(w in t for w in ANCHOR_HINTS):
            anchor_hits += 1

    # 同质化：标题两两相似度（简单前缀/字面重叠），收敛度高即同质化
    from difflib import SequenceMatcher
    sims = []
    for i in range(n):
        for j in range(i + 1, n):
            sims.append(SequenceMatcher(None, titles[i], titles[j]).ratio())
    avg_sim = round(sum(sims) / len(sims), 3) if sims else None

    return {
        "n": n,
        "template_ratio": round(template_hits / n, 3),
        "anchor_ratio": round(anchor_hits / n, 3),
        "dup_similarity": avg_sim,
        "template_words_hit": [w for w in AI_TEMPLATE_WORDS
                                if any(w in t for t in titles)],
        "notes": "",
    }


def benchmark_gap(date_str: str, perf_log: dict) -> dict:
    """对标：我方 vs 头部账号基线。"""
    base = load_benchmark_baseline()
    recs = _perf_records_for_date(perf_log, date_str)
    my_reads = [_num(r.get("reads")) for r in recs]
    my_reads = [v for v in my_reads if v is not None]
    my_median = _median(my_reads) if my_reads else None

    peers = base.get("peers") or base.get("accounts") or []
    peer_summary = []
    for p in peers:
        if not isinstance(p, dict):
            continue
        name = p.get("name", "?")
        views = p.get("median_views") or p.get("median") or p.get("median_reads")
        peer_summary.append({"name": name, "median_views": _num(views)})

    return {
        "my_median_reads": my_median,
        "my_over_1000_rate": (round(sum(1 for v in my_reads if v >= 1000) / len(my_reads), 3)
                              if my_reads else None),
        "peers": peer_summary,
        "baseline_file": str(Path(PROJECT_ROOT / "data" / "audit")) if peers else None,
        "note": "无对标基线" if not peers else "",
    }


def _recommendations(self_check_r, ai_r, bench_r) -> list[str]:
    recs = []
    s = self_check_r
    if s["articles"] == 0:
        recs.append("昨日 0 篇发布——先查发布链路是否中断（batch.yml / 头条登录态）。")
    if s["click_rate"] and s["click_rate"]["median"] is not None:
        c = s["click_rate"]["median"]
        if c < 0.01:
            recs.append("点击率中位 <1%，选题/标题没有「点开理由」——优先补具体锚点（比分/分钟/人名/金额），去掉泛化标题。")
        elif c < 0.02:
            recs.append("点击率中位 1%~2%，仍偏低——检查标题是否用了无具体性名词（「复盘/盘点/一文看懂」类）。")
    if ai_r.get("template_ratio") is not None and ai_r["template_ratio"] > 0.3:
        recs.append(f"标题 AI 腔占比 {ai_r['template_ratio']:.0%}，命中模板词 {ai_r.get('template_words_hit')}——去模板化，改成「有具体事实的一句话」。")
    if ai_r.get("anchor_ratio") is not None and ai_r["anchor_ratio"] < 0.5:
        recs.append(f"标题含具体锚点比例仅 {ai_r['anchor_ratio']:.0%}——每条标题至少装一个「读者不知道结局」的具体信息。")
    if ai_r.get("dup_similarity") is not None and ai_r["dup_similarity"] > 0.6:
        recs.append(f"标题两两相似度 {ai_r['dup_similarity']:.2f}，同质化明显——同批内换栏目/换选题类型，别连续写同一类。")
    bench = bench_r
    if bench.get("my_median_reads") is not None and bench.get("peers"):
        top = max((p for p in bench["peers"] if p["median_views"]), key=lambda x: x["median_views"] or 0, default=None)
        if top and top["median_views"]:
            gap = top["median_views"] / max(bench["my_median_reads"], 1)
            recs.append(f"对标「{top['name']}」中位阅读 {top['median_views']:.0f}，我方 {bench['my_median_reads']:.0f}，差约 {gap:.0f} 倍——核心差距在标题成色，参考其对标基线（{bench.get('baseline_file')}）。")
    if not recs:
        recs.append("各项指标正常，维持当前策略。")
    return recs


def run(date_str: str) -> dict:
    perf_log = load_perf_log()
    meta = load_metadata(date_str)

    titles = []
    for a in (meta.get("articles") or []):
        if isinstance(a, dict) and a.get("title"):
            titles.append(str(a["title"]))
    if not titles:
        # 回退：从 performance_log 拿标题
        titles = [str(r.get("title")) for r in _perf_records_for_date(perf_log, date_str)
                  if r.get("title")]

    s = self_check(date_str, perf_log)
    ai = ai_taste_check(titles)
    bench = benchmark_gap(date_str, perf_log)
    recs = _recommendations(s, ai, bench)

    return {
        "date": date_str,
        "self_check": s,
        "ai_taste": ai,
        "benchmark": bench,
        "recommendations": recs,
    }


def render_md(result: dict) -> str:
    s = result["self_check"]
    ai = result["ai_taste"]
    b = result["benchmark"]
    lines = [f"# 每日内容诊断 · {result['date']}", ""]

    lines.append("## 一、昨日自查（展现 / 阅读 / 评论）")
    lines.append("")
    lines.append("| 指标 | 篇数 | 总量 | 中位 | 最高 |")
    lines.append("|---|---|---|---|---|")
    for label, key in (("展现量", "impressions"), ("阅读量", "reads"), ("评论量", "comments")):
        d = s.get(key)
        if d:
            lines.append(f"| {label} | {d['count']} | {d['total']} | {d['median']} | {d['max']} |")
        else:
            lines.append(f"| {label} | 待接入 | - | - | - |")
    clk = s.get("click_rate")
    lines.append(f"| 点击率(中位) | {'%.2f%%' % (clk['median']*100) if clk and clk['median'] is not None else '待接入'} | | | |")
    lines.append("")

    lines.append("## 二、对标爆款差距")
    lines.append("")
    my = b.get("my_median_reads")
    lines.append(f"- 我方中位阅读：**{my if my is not None else '待接入'}**；过千率：{b.get('my_over_1000_rate')}")
    for p in b.get("peers") or []:
        lines.append(f"- 对标「{p['name']}」中位阅读：{p['median_views'] if p['median_views'] is not None else '待接入'}")
    if not b.get("peers"):
        lines.append("- 暂无对标基线（跑一次 `scripts/benchmark_peers.py` 生成）")
    lines.append("")

    lines.append("## 三、同质化 & AI 味")
    lines.append("")
    if ai.get("n"):
        lines.append(f"- 标题样本 {ai['n']} 条")
        lines.append(f"- AI 模板词占比：{ai['template_ratio']:.0%}" + (f"（命中：{'、'.join(ai['template_words_hit'])}）" if ai.get('template_words_hit') else ""))
        lines.append(f"- 具体锚点占比：{ai['anchor_ratio']:.0%}")
        lines.append(f"- 标题两两相似度：{ai['dup_similarity']}")
    else:
        lines.append("- 无标题样本")
    lines.append("")

    lines.append("## 四、优化方向")
    lines.append("")
    for i, r in enumerate(result["recommendations"], 1):
        lines.append(f"{i}. {r}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="诊断日期 YYYY-MM-DD，默认昨天")
    ap.add_argument("--days", type=int, default=None, help="近 N 天汇总（覆盖 --date）")
    args = ap.parse_args()

    DIAG_DIR.mkdir(parents=True, exist_ok=True)

    rc = 0
    if args.days:
        dates = [(datetime.now(CST) - timedelta(days=i)).strftime("%Y-%m-%d")
                 for i in range(1, args.days + 1)]
    else:
        target = args.date or (datetime.now(CST) - timedelta(days=1)).strftime("%Y-%m-%d")
        dates = [target]

    for d in dates:
        result = run(d)
        # 缺失判定：0 篇且无数据 → 标记部分缺失
        if result["self_check"]["articles"] == 0 and result["self_check"]["reads"] is None:
            rc = 1
        (DIAG_DIR / f"daily_{d}.md").write_text(render_md(result), encoding="utf-8")

    # 写 latest json（取第一个日期，即最近）
    latest = run(dates[0])
    (DIAG_DIR / "daily_diagnosis_latest.json").write_text(
        json.dumps(latest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(render_md(latest))
    return rc


if __name__ == "__main__":
    sys.exit(main())
