# 飞龙在天 · 云端同步（方案 A：GitHub Actions）

把本机绿色版调度器里的 9 个抓取任务搬到 GitHub 托管，**不依赖你的电脑开机**。

当前阶段是 **dry run**：只验证「海外 IP 通不通、脚本能不能在 Linux 上跑」，不写任何云端数据。

```
.github/workflows/probe.yml     ← dry run（只读，不需要 Secret）
probe/probe_sources.py          ← 数据源连通性探测
engine/gen_*.py                ← 抓取器（与本机 feilongzaitian/tools/ 同名同版本）
```

---

## 一、为什么必须在 GitHub 上跑

本机是中国 IP，访问新浪/东财/同花顺都很快 —— 但这**不能证明** GitHub 的美西机房也能访问。
A 股数据源普遍对境外 IP 有 CDN 分流、UA 校验甚至直接拒绝，只有真实 runner 才能得到答案。

所以 probe 的第一步会先打印 **出口 IP**，用来确认「确实是从海外机房出去的」。

## 二、三步跑起来

### 1. 建仓库

GitHub → New repository → 名字随意（如 `feilong-daily`）→ **Private** → Create。

> Private 仓库的 Actions 每月免费 2,000 分钟。这个 dry run 约 2 分钟，
> 正式上线后每天约 6 分钟、一个月约 130 分钟，占 7%。

### 2. 上传本目录

网页版：仓库首页 → **uploading an existing file** → 把本目录里**所有内容**（含 `.github` 隐藏目录）拖进去 → Commit。

用命令行更稳（在本目录下）：

```bash
git init -b main
git add .
git commit -m "probe: overseas connectivity dry run"
git remote add origin https://github.com/<你的账号>/feilong-daily.git
git push -u origin main
```

### 3. 手动触发

仓库 → **Actions** → 左侧 `probe-overseas` → `Run workflow`：

| 参数 | 建议值 | 说明 |
|---|---|---|
| `burst` | `40` | 并发压测股票数。想更保守就填 `120`（约 1 分钟） |
| `scripts` | ✅ 勾上 | 顺带跑抓取器 `--dry`，验证 Linux 兼容性 |

约 2 分钟出结果。

## 三、看什么

**Job Summary**（运行页顶部）会有一张表，每行一个数据源：

| 标记 | 含义 |
|---|---|
| ✅ | 通了 |
| ⚠️ | 本来就是限流项（东财资金流），失败可忽略 |
| ❌ | 这个源在海外不可用 → 对应任务要留在本机或搬到国内 |

另外两个必看的点：

1. **出口 IP** —— 形如 `20.x.x.x`（Azure 美西）。如果显示的是国内 IP，说明 runner 没按预期工作。
2. **`curl.exe : 不存在`** —— 这是**预期**结果。本机 `gen_turn_hist.py` 用
   `subprocess` 调 `curl.exe`（Windows 文件名），Linux 上只有 `curl`。
   所以「抓取器 dry · 两市成交额」这一步**会红**，属于已知问题，
   迁移时把那 6 行换成 `urllib` 即可，不是网络问题。

## 四、三种结果对应的下一步

| 结果 | 含义 | 下一步 |
|---|---|---|
| 核心 8 项全 ✅ + 并发 ✅ | 海外完全可用 | 直接上生产：加 `daily.yml`，按官网时刻顺序跑 9 个任务 |
| 接口 ✅ 但并发 ❌ | 单请求能过，批量被限流 | `sector` 单独降到并发 2~3，或只把 `sector` 搬到国内 |
| 若干项 ❌ | 这些源拒绝海外 IP | 只把不通的搬到腾讯云函数（方案 B），其余留这里 |

## 五、并发压测为什么重要

板块宽度是全链路里唯一的重活：**5,208 只股票 × 363 根日 K**。本机（中国 IP、8 线程）
跑完约 290 秒、成功率 100%。海外 IP 的风险不在「能不能连上」，而在
**连到第几十只时被 CDN 判定为爬虫**。

probe 的 `sina_burst` 就是模拟这个场景：8 线程并发拉 363 根，统计成功率与 p50/p95 延迟，
并折算「5,208 只大约要几分钟」。它比单只探测更能说明真实情况。

---

## 附：与正式版的差异

dry run 通过后，正式版会再加一个 `daily.yml`，要点：

- **一个 workflow、串行 9 个 step**（不要拆成 9 个 workflow —— 并行打东财/新浪必被限流）
- cron 一律 UTC：北京 15:15 = `15 7 * * 1-5`
- 每个 step `continue-on-error: true`，一个失败不拖累后面
- `concurrency: cancel-in-progress: false` 防重入
- `workflow_dispatch` 带 `only` 参数，便于单独补跑某一天某个任务

---

## 附二：2026-12-09 实测结果（GitHub Actions · 美西 runner）

Run #2 `success`（https://github.com/gannwhite-png/flzt/actions/runs/48218848747）

| 数据源 | 延迟 | 样本 | 结论 |
|---|---|---|---|
| 新浪日K jsonp | 1,577 ms | 2,170 B | ✅ |
| 东财申万行业树 | 1,741 ms | 636 KB | ✅ |
| 东财融资余额 | 492 ms | 4,015 B | ✅ |
| 东财国债收益率 | 479 ms | 1,501 B | ✅ |
| 中金所期权 CSV | 1,198 ms | 805 行 | ✅ |
| 新浪期货日K | 2,200 ms | 2,400 根 | ✅ |
| 同花顺 v6 line | 1,690 ms | 2/2 指数 | ✅（反爬最严，竟然通） |
| 上交所 ETF 份额 | 1,297 ms | 941 只 | ✅ |
| 东财 push2his 资金流 | 1,082 ms | — | ⚠️ 概率性，run #1 通、run #2 断（本机也同样） |

**并发压测**：40 只 × 8 线程，40/40 成功，p50 866 ms / p95 1,669 ms，单只均 1.08 s，
折算 **5,208 只约 12 分钟**（本机中国 IP 是 4.9 分钟，海外慢 2.5 倍，仍远低于 6 小时上限）。

**两个已修的坑**：
1. `gen_turn_hist.py` 原来写死 `curl.exe`，Linux 无此文件名 → 改为 `os.name == 'nt'` 判断，
   并加 `urllib` 兜底；run #2 在 runner 上跑通（沪 7,431.4 / 深 8,146.0 / 总 15,577.4，末行 2026-12-08）。
2. `probe_sources.py` 把含原始 `bytes` 的字典直接 `json.dump` → 改存去掉 `body` 的精简版。

**最终结论：方案 A 可用，无需搬到国内。**

---

## 附三：正式版 `daily.yml`（已就位）

`probe.yml` 只验网络，**真正每天跑的是 `daily.yml`**。

### 触发器

| 批次 | cron（UTC） | 北京 | 任务 |
|---|---|---|---|
| morning | `10 1 * * 1-5` | 09:10 | 融资余额 |
| main | `15 7 * * 1-5` | 15:15 | 成交额 → 升贴水 → PCR → 加仓指数 → **板块宽度** → ETF 资金流 |
| late | `40 9 * * 1-5` | 17:40 | 指数资金流、利率 |

用 `github.event.schedule` 判断是哪个 cron 触发的，所以三个时刻共用一个 workflow，
不必建三个；串行执行是刻意的——并行打新浪/东财/同花顺必被限流。

### 必填 Secrets

`Settings → Secrets and variables → Actions`：

- `UPSTASH_REDIS_REST_URL`
- `UPSTASH_REDIS_REST_TOKEN`

抓取器的 `cred()` 环境变量优先，所以**脚本里不需要任何硬编码密钥**。

### 手动触发

`Run workflow` 有三个输入：

- `only`：`all` / `morning` / `main` / `late`（补跑某一批）
- `dry`：只抓不写云端（**首次上线先用它跑一遍**）
- `backfill_etf`：强制回补 ETF 份额缓存

### 两个容易踩的点

1. **ETF 份额缓存要跨 run 保留**。`gen_etf_index` 只读本地 `etf_share_cache/`（1901 个交易日、39MB），
   全新 runner 上是空的 → 指数会从 750 天缩成 12 天。所以 workflow 用 `actions/cache`
   存这个目录；缓存薄于 1500 天时自动 `--days 2000` 回补一次。
2. **成交额要额外合并**。`gen_turn_hist.py` 只产本地 `_turn_hist.json`，本机是
   `scheduler._turn_chain` 替它写云端；Actions 里没有 scheduler，所以加了 `engine/merge_turn.py`
   （口径与 `_turn_chain` 逐行一致：按日期去重、留 250 行、不足 60 行拒绝写入）。

### 跑完看什么

最后两步会打两张表到 Job Summary：各任务 outcome，以及 `probe/cloud_status.py` 读到的
**每个云端键更新到哪一天**。哪一项没落地一眼就能看出来。

---

## 附四：首次真跑（2026-12-09）踩到的四个洞

彩排 1 次（dry）+ 真跑 1 次（23 分 38 秒，run `48224100993`）才全部暴露。都已修，记在这里防复发。

### 1. `python x.py 2>&1 | tail -N` 会吞掉退出码

GitHub 默认的 bash 模板是 `bash -e {0}`，**没有 pipefail**，管道退出码取 `tail` 的 0。
于是 `gen_etf_index` 抛 `ValueError: min() iterable argument is empty`、`汇总` 照样一行
`sector … success`，全靠翻日志才发现。修法：

```yaml
defaults:
  run:
    shell: bash --noprofile --norc -eo pipefail {0}
```

副作用：`N=$(ls etf_share_cache/*.json | wc -l)` 在缓存为空时 `ls` 返 2 → 整个 step 会退出，
所以这类行统一写成 `… | wc -l || true`。改完 `汇总` 立刻抓到真的失败（`FAIL flowem:failure`）。

### 2. `calendar()` 单源，海外出口拿不到

`gen_etf_share.calendar()` 原来只读新浪 `quotes.sina.cn` 的 jsonp。国内正常（返回
`var k=([{...}])`），海外出口拿到的是反爬页，没有 `([` 标记 → `RuntimeError: 日历解析失败`
→ 缓存 0 天 → `gen_etf_index` 跟着崩。

现在按 **新浪 → 腾讯 fqkline → 东财 K 线 → 工作日近似** 四级兜底，每级失败都打印响应片段。
实测 runner 上前三个源**全不可用**，最终落工作日近似：2000 个工作日里 141 天抓到空目录
（法定假日，计 `empty` 不写文件），得 1859 个有效交易日。

分母变了会不会影响口径？核过：本机 1901 天样本 `min=681 / max=6784 亿份`、
锚点 `2026-04-28 = 42.48`；runner 1859 天样本**三个数字完全相同**。窗口从 2021-01-04 起算，
两边覆盖都完整，所以索引值无偏移。

### 3. 引擎副本停留在 V2.10 三档，把云端降级了

页面 09:41 升到 V2.11 五档（`sector:hist` 383,284 B / `base` 行 7 项），但
`gha-daily/engine/gen_sector_breadth.py` 还是十天前复制的三档版（`MAS = (20,60,120)`）。
首次真跑直接覆盖写回：`hist` 383KB → 232KB、`ma` 变 `[20,60,120]`、`base` 行缩成 5 项 ——
页面五档会只剩三档，实时聚合的槽位索引 `BMA.indexOf(SEC.ma)+1` 还会错位。

**教训：引擎副本必须和页面版本同批升级**，抓取器改了页面口径就要一起推。
本轮已用 `tools/_push_v211.py --push` 重放 `_sec_dump.json` 恢复（回读逐字节一致、
`ma=[10,20,30,60,120]`），并把五档版（含环境变量优先的 `cred()`）推上仓库。

### 4. `flow:em` 三个指数全断（未解）

`push2his.eastmoney.com/api/qt/stock/fflow/daykline/get` 对本机出口也返回
`Remote end closed connection`，三个 secid 依次全挂 → 脚本 `SystemExit`、汇总报红。
这个键在云端历来就是「缺失」，页面走「em 缺只提示」的降级，不影响其它八项。
暂按 best effort 保留，等东财松口或改用别的资金流口径再补。

---

## 附五、心跳：别让 GitHub 把定时任务停了

**规则**：仓库连续 **60 天没有任何提交**，GitHub 会静默停用这个仓库下所有 `schedule`
类型的 workflow。`daily-sync` 会变成 `disabled` 状态，页面上只留一行
"This scheduled workflow is disabled"，**不会发邮件、不会报错、数据就那么悄悄地断了**。
手动跑一次 `workflow_dispatch` 不会恢复它 —— 停用状态得去 Actions 页面点 "Enable workflow"。

**对策**：`heartbeat.yml`，每月 **1 号和 15 号 UTC 03:23**（北京 11:23）各提交一次
`HEARTBEAT.md` 的时间戳。两次间隔最长 30 天，即使某次调度被 GitHub 吞掉，离 60 天线
也还有一倍余量。

设计上的几个刻意选择：

- **只改一个文件、只动一行**：`HEARTBEAT.md` 每次被整个重写，内容里带 UTC / 北京时间戳，
  所以 diff 恒为 `1 insertion(+), 1 deletion(-)`，仓库不会越滚越大。
- **不碰数据、不碰 Upstash、不需要 secret**：和抓取完全解耦，它挂了不影响 daily-sync。
- **`permissions: contents: write` + `actions: read`**：前者用于提交，后者用于读 workflow 状态。
- **用 `GITHUB_TOKEN` 提交**：这种提交**不会触发其它 workflow**，不会连累 daily-sync 多跑一轮。
- **最后一步是体检**：列出仓库里所有 workflow 的 `state`，只要 `daily.yml` 不是 `active`
  就在 Job Summary 里打红字警告。该步 `continue-on-error: true` —— 心跳本身已经提交完了，
  体检失败不该把整次运行标红。

**2026-12-09 实测**（run `48229319219`，手动触发，23 秒完成）：

```
[main e7aa9d2] chore(heartbeat): 2026-12-09
 1 file changed, 1 insertion(+), 1 deletion(-)
 8189ce0..e7aa9d2  main -> main

| workflow | 状态 | 文件 |
|---|---|---|
| daily-sync | active | .github/workflows/daily.yml |
| heartbeat | active | .github/workflows/heartbeat.yml |
| probe-overseas | active | .github/workflows/probe.yml |
```

**真被停了怎么办**：去仓库 Actions 页面选中 `daily-sync`，右上角会有一个
"Enable workflow" 按钮（或 Settings → Actions → General 里把停用的 workflow 重新启用）。
启用后当次的定时不会补跑，需要手动 `Run workflow` 补一次数据。

