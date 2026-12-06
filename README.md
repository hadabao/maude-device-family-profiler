# openFDA MAUDE device-family profiler

Build a **device-family × year** matrix of medical device adverse-event report counts from the
US FDA **MAUDE** database, without downloading tens of millions of individual reports.

This tool was written to support a 20-year, database-wide analysis of MAUDE report volume
composition. It is released so that the counts in that paper can be reproduced exactly.

---

## Why not just use the API aggregation endpoint?

Two obvious approaches fail on this dataset:

| Approach | Why it fails |
|---|---|
| `count=<field>` aggregation (`api.fda.gov/device/event.json?count=...`) | Returns HTTP 500 on large date windows, intermittently but reproducibly |
| Paging all reports with `skip` | openFDA caps `skip` at 25,000; the 2005–2024 corpus is >20 million reports |

## What this does instead

1. **Fetch the FDA product-classification table** (~7,100 product codes, 8 requests). Each code maps
   to one generic device name, a device class (I/II/III) and a medical specialty.
2. **Group codes into device families** with keyword matching on the generic name
   (`infusion pump`, `ventilator`, `computed tomography`, …). Families are configurable.
3. **Query the exact total for each code** with `search=...&limit=1` and read
   `meta.results.total`. That field is an exact count, so every number is exact rather than sampled.

Request cost drops from millions to a few hundred. A full per-code enumeration of the whole
database is also supported (`--mode enumerate`) if you have an API key.

---

## Requirements

- Python 3.8 or newer
- No third-party packages (standard library only)
- Outbound HTTPS access to `api.fda.gov`

## Quickstart

```bash
git clone https://github.com/hadabao/maude-device-family-profiler.git
cd maude-device-family-profiler

# 1. sanity check: ~10 requests, prints what it would do
python maude_pull.py --smoke

# 2. real run: ~60-160 requests, stays inside the anonymous daily quota
python maude_pull.py

# 3. with a free API key (120,000 requests/day) — full enumeration
export OPENFDA_KEY=your_key_here      # Windows: set OPENFDA_KEY=your_key_here
python maude_pull.py --mode enumerate --max-requests 9000
```

A free key takes one minute to obtain at <https://open.fda.gov/apis/authentication/>.
Without a key openFDA allows **1,000 requests/day and 240/minute**; enumerating all 7,106 product
codes will exhaust that and surface as HTTP 429.

## Modes

| `--mode` | What it queries | Typical request cost |
|---|---|---|
| `families` (default) | codes matched to device families, with a per-family quota | 60–160 |
| `codes` | an explicit comma-separated list via `--codes FRN,LZG,MKJ` | len(codes) |
| `enumerate` | every product code in the classification table | ~7,200 (needs a key) |

## Options

| Flag | Default | Meaning |
|---|---|---|
| `--years` | `2005-2024` | observation window, inclusive |
| `--per-family` | `10` | max codes taken per family (keeps families comparable) |
| `--max-codes` | `160` | overall cap; truncation is round-robin across families |
| `--yearly-top` | `12` | how many top-report codes also get a per-year series |
| `--families-json` | — | replace the built-in keyword map, see `examples/families.json` |
| `--max-requests` | `950` | hard request budget; reaching it stops cleanly and keeps the cache |
| `--sleep` | `0.28` | delay between requests (seconds) |
| `--cache` | `maude_cache.jsonl` | append-only JSONL cache for resuming |
| `--out` | `maude_product_codes.csv` | per-code output path |

## Outputs

**`<out>.csv`** — one row per product code:

```
product_code,family,device_name,device_class,medical_specialty,total_2005_2024,n_2005,...,n_2024
OYC,infusion_pumps,"Pump, Infusion, Insulin, To Be Used With Invasive Glucose Sensor",3,Unknown,872466,1,0,34,...
```

**`<out>_families.csv`** — one row per family, with an explicit coverage marker:

```
family,codes_matched,codes_queried,reports_queried_total,coverage,note
infusion_pumps,29,29,3974595,complete,
ultrasound,68,10,1234567,partial,lower_bound
```

### Coverage semantics — please read this before comparing families

A family total is an **exact** count for the codes that were queried. It is a **lower bound** for
the family as a whole whenever `codes_queried < codes_matched`. The `coverage` column states which
case applies, so a partially covered family is never silently ranked against a fully covered one.
If you need comparable family totals, either query all matched codes (`--per-family 999`) or
report coverage alongside every total.

## Reproducibility notes

- Every count comes from `meta.results.total` with a documented `search` expression; query strings
  are constructed in `search_expr()` and easy to audit.
- Results are frozen by writing them to CSV; re-running later reproduces the paper's numbers only
  if MAUDE has not been updated in between.
- `--cache` is append-only, so an interrupted run resumes without re-spending quota.
- Example output in `examples/` is a real excerpt from a `--per-family 10` run
  (10 highest-report codes, 2005–2024).

## Caveats

- **MAUDE is a reporting system, not an incidence registry.** Counts reflect reporting obligations,
  reporter behaviour and device utilisation, not true failure rates. Do not interpret them as risk.
- Family assignment is **keyword matching on the generic device name**, and a code joins the first
  family it matches. It is deliberately coarse and auditable; check `device_name` in the per-code
  CSV before drawing conclusions about a specific family.
- `--mode families` selects a per-family quota, not a random or exhaustive sample. Reports per code
  vary by orders of magnitude, so family totals depend on `--per-family`.
- openFDA returns `404` when a query matches nothing; this is treated as a count of `0`.
- Anonymous quota is per IP per day. A stopped run resumes the next day from the cache.

## License

MIT — see `LICENSE`.

## Citation

If this tool contributes to published work, please cite the repository (see `CITATION.cff`) and the
MAUDE database itself:

> US Food and Drug Administration. Manufacturer and User Facility Device Experience (MAUDE) Database.
> <https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfmaude/search.cfm>

---

## 中文说明

本脚本用于从美国 FDA 的 MAUDE 数据库中，按**产品代码**与**器械族**统计 2005—2024 年的不良事件报告量，
产出「代码 × 年份」矩阵。

**为什么不直接下载报告**：openFDA 的 `skip` 上限为 25,000，两千万条记录无法翻页取全；而 `count`
聚合端点在大时间窗下会返回 500。因此改为「取分类表 → 按关键词归族 → 逐代码取 `meta.results.total`」，
请求量从数百万降到数百次，且每个数字都是精确值，不是抽样。

**三点使用时必须注意**：

1. **限流**：无 API key 时每天 1,000 次、每分钟 240 次。注册免费 key 后提升至每天 120,000 次，
   才适合跑 `--mode enumerate` 全库枚举。
2. **覆盖率**：族汇总是「已查询代码」的精确值，但只有 `coverage=complete` 时才是该族的完整总量；
   为 `partial` 时只能作为下限，不可与其他族直接排序比较。
3. **归族是关键词匹配**，一个代码只归入首个命中的族，粒度较粗。下结论前请核对输出中的 `device_name`。

**结论的边界**：MAUDE 是报告系统而非发病率登记，数量反映的是报告义务、上报行为与装机量，
不能解读为器械风险等级。

常用命令：

```bash
python maude_pull.py --smoke                                   # 冒烟测试
python maude_pull.py                                           # 默认：按族抽样
python maude_pull.py --mode codes --codes OYC,LZG,MKJ          # 指定代码
OPENFDA_KEY=xxx python maude_pull.py --mode enumerate --max-requests 9000
python maude_pull.py --families-json examples/families.json    # 自定义器械族
```
