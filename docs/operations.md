# 增量更新与重跑

## 首次初始化

若有旧发布库，先保留备份；停止爬取后，从仓库根目录运行：

```bash
python -m scp init
python -m scp main
python -m scp detail --budget 1000
python -m scp export
```

`init` 只读导入旧发布库；不存在则建空工作库。离线复刻迁移可给 `init` 和 `export` 分别传入 `--work`、`--category`、`--detail`，三个路径应不同，输入和输出也可分别指定。抓取和导出不要同时运行；应在发布前检查已结束运行的结果。

## 全部目录与资料页补抓

日常从仓库根目录运行 `python -m scp main`，一次同步全部 51 个目录来源，包含独立分页的补充材料标签列表。只需补抓中文异常项目记录、短篇故事、固定资料页和站点信息页时，运行 `python -m scp single`。两条命令默认写入 `data/scp_work.db`，均支持在子命令后传入 `--work PATH`。两组分页资料按分页器跟进后续页，每页生成一条目录记录。`--budget` 仍仅用于 `detail` 和 `offset`。

2026-11-24 的运行 9 和 11 分别用时 62.5 秒和 74.5 秒。两轮各发出 60 次 HTTP 请求，其中一次为 `robots.txt`，均返回 200。每轮 28 个来源均完整，写入 59 条目录记录。两组分页分别为 26 页和 7 页，固定资料和站点信息分别为 5 页和 21 页。重跑后用 `catalog_source` 检查实际页数与预期页数，用 `crawl_run.stats_json` 查看异常原因。

同日合并后的 `main`（运行 12）用时 386.3 秒，共 163 次请求，50 个来源均完整。与此前分开跑的 104 次加 60 次相比，节省了一次 `robots.txt` 请求。34,145 个活动目录键及各类型条数与合并前一致。

## 日常增量与退避

- 按需重跑 `main`，发布前检查目录来源是否完整。缺页或条目骤降的来源保留已有成员，完整来源照常结算。`crawl_run.stats_json.catalog_sources` 以来源路径记录完整性、预期页数、已抓页数和条目数；异常原因见 `catalog_anomalies`。任一来源不完整时，目录运行退出码为 `2`。
- 重跑 `detail --budget N` 逐批消化到期正文；先抓待抓新页，再抓 Feed 标记的变更，最后抓到期复查。发现子页后，可用后续 `detail` 抓取，或用 `offset --budget N` 补齐缺失正文。首次发现 7 天内每天复查，最近 30 天有变化每 7 天复查，其余每 30 天复查。
- 404 按 1/3/7/30 天复查；连续四次 404 且目录已下架才停止调度。`error`、`no_content` 按连续失败次数指数退避。不需要手改发布库来重抓。
- `0` 表示成功；`1` 表示启动/入库等硬失败；`2` 表示有页面或 item 失败、来源不完整或运行中断。部分成功的数据保留，但先检查汇总再决定是否发布。

- 日常可从每天 `detail --budget 1000` 开始。按 `skipped_budget`、实际耗时和响应码调整，待抓新页较多时会推迟部分复查。预算含正文和子页重试。每轮 `detail` 另有一次 Feed 请求和 Scrapy 的 robots 开销。开始调度时日志打印基础请求数和耗时估计。
- Feed 窗口随编辑密度变化。一天执行一次时可能频繁见到 `window_gap`，此时按到期时间处理。评分仍通过定期复查更新。

## 检查、备份与回滚

```sql
SELECT id, spider, status, stats_json FROM crawl_run ORDER BY id DESC LIMIT 5;
SELECT source, expected_pages, fetched_pages, item_count FROM catalog_source WHERE complete=0;
```

备份时暂停爬取，备份工作库及同批发布库，或用 SQLite backup 接口生成一致的工作库副本。恢复发布物时总是一起恢复两库。每个发布库运行 `PRAGMA integrity_check;` 应返回 `ok`；比较两库 `SELECT value FROM spider_meta WHERE key='export_id';`。测试解析和入库时按根 README 的离线命令执行，而不是运行在线 `test` 子命令。

## 步骤 6 测量与耗时估计

- **M2，2026-11-24 CST。** `robots.txt` 返回 200，当前 UA 可访问普通文章和 `/feed/site-changes.xml`，未见 `Crawl-delay`。Feed 返回 HTTP 200 和 `Cache-Control: no-cache, must-revalidate`，未见 `ETag`、`Last-Modified`、`Retry-After`。该次 Feed 的 30 条变更从 2026-11-23 11:58:27 到 16:36:37 UTC，构建于 16:37:39 UTC，最早事件距构建 4 小时 39 分 12 秒。普通文章样本 `/scp-173` 的请求没有收到 HTTP 响应头，文章验证器待确认。
- **M3，2026-11-24 CST。** 试跑发起 50 次网络请求，含 48 次正文和 2 次 robots。常规 Scrapy 下载器的 5 次正文请求均超时。后续用同一 detail 调度、解析和入库流程，换用单并发 HTTP/1.1 传输，让 Scrapy 按 M2 的 robots 快照判断许可。该阶段在 299.352 秒内发起 43 次正文请求，20 次返回完整 HTTP 200，23 次超时，观测到的 429 和 503 都是 0。20 个完整响应的首字节延迟 p50/p90 为 5.235/6.962 秒，范围 1.706–7.448 秒。正文大小 p50/p90 为 46,792/60,885 字节，范围 43,558–157,993 字节。超时未参与分位数，样本限于少量 SCP 文章。保留 AutoThrottle 目标并发 1.5。
- **M4，2026-11-24 CST，离线。** 同一临时 SQLite 库连续处理两批各 25,000 条约 2 KiB 的合成正文。首次插入总耗时 1.608 秒，原样重放 1.122 秒，入库计时分别为 1.589、1.106 秒，各提交 125 批。正文与标签不变时保留内容，复查时间和抓取状态仍正常更新。
- **估算，待确认。** 若历史吞吐 0.5–1.5 请求/秒仍适用，旧方式仅 22,000 篇正文约需 4.1–12.2 小时，子页、重试和其他阶段另外计时。日常预算 1,000 个正文及子页请求，跑满约 11–33 分钟，另有少量 Feed 和 robots 开销。低于预算时按实际候选数缩短，积压多时跨轮消化。

按 M3 的异常慢速串行阶段约 0.144 次请求尝试/秒作对照，22,000 次尝试约 42.5 小时，1,000 次约 1.9 小时。这是该次传输条件下的尝试耗时估算，含超时，完整抓取还取决于失败后何时重试。

## 离线生成分块和发布资产

从仓库根目录运行。示例将工作副本和输出放在 `/tmp/scp-release`，`work.db` 需先按下一节恢复或初始化。打包时填入本次发布的 tag 和运行编号。

```bash
r=/tmp/scp-release
python -m scp parts-plan --work "$r/work.db"
python -m scp export --work "$r/work.db" --category "$r/category.db" \
  --parts-dir "$r/parts" --full-detail --detail "$r/full.db"
python -m scp release-check --category "$r/category.db" --parts-dir "$r/parts"
python -m scp release-pack --work "$r/work.db" --category "$r/category.db" \
  --parts-dir "$r/parts" --output "$r/packed" --tag db-20261127-2 \
  --run-id 2 --git-sha "$(git rev-parse HEAD)"
python -m scp release-verify --directory "$r/packed"
python -m scp parts-merge --parts-dir "$r/parts" --detail "$r/merged.db"
```

- `parts-plan` 报固定 5 块的行数、覆盖率分子和分母，以及正文列载荷字节估计。`size_targets_bytes.maximum` 为 209,715,200 字节（200 MiB），分别限制每块的 gzip 下载体积和解压后的 SQLite 体积。打包时按实际文件大小校验，清单验证也会检查两项上限。
- `export --parts-dir` 使用专用输出目录，重跑时替换本次生成的块并移除过时的 `detail-*.db`。加 `--full-detail` 同时写整库。旧命令 `export` 仍写目录和整库。 `parts-merge` 接收同一次导出的完整分块目录，保留 404 行。
- 后续给 `release-check` 和 `release-pack` 传同一份 `--prev-manifest`，用于读取上一版 tag 和目录计数。目录任一类型比上版下降达到 5% 时，检查返回 `2`，打包拒绝生成应用发布物。契约错误返回 `1`。覆盖率低于 95% 的块在 `withheld_parts` 中报告，暂缓打包和上传，其余块随目录发布。App 保留已安装的暂缺块。`release-verify` 从当前包目录读取清单所列的全部 gzip。打包输出需为尚不存在的目录。`--work-only` 只生成续爬快照。
- `detail` 与 `offset` 可传 `--parts tales-cn,scp-cn`、`--types 2,8`，同时传入时取交集。子页继承父页所属类型，`100` 也可直接选子页。过滤发生在原候选排序之后、切预算之前。`--parts auto` 按 `scp-en`、`tales-cn`、`scp-cn`、`creative`、`library` 的顺序选择适用范围内第一个覆盖率低于 100% 的块。若该块剩余页仍在退避期，本轮可能没有页面请求。适用块全部补齐后，恢复到期调度。可显式选其他块继续补齐。

## 恢复工作库与本地续爬

将本地快照的 `work-state-<run_id>.json` 和它列出的全部 gzip 或分段放在同一目录。暂停本地爬虫后，从仓库根目录执行：

```bash
python -m scp work-restore --work /tmp/scp-release/work.db \
  --descriptor /tmp/scp-release/backup/work-state-123-1.json
python -m scp work-prune --work /tmp/scp-release/work.db
```

恢复先校验段、解压文件、SQLite 完整性与版本，再迁移并原子替换目标。若正常恢复同版本，恢复文件的 SHA-256 与快照的原始 SHA-256 相同。存在 WAL、SHM 或 journal 时需先关闭连接并完成 checkpoint。损坏、过高版本或未结束的运行会拒绝恢复。回退时显式选取上一份已验证的描述文件。运行 ID 继承工作库序列。`work-prune` 保留最近 200 条运行的统计 JSON，清除更早的统计后执行 `VACUUM`，历史运行记录仍保留。

没有工作库或快照时，可用 `work-restore --cold-start` 初始化新路径。有旧发布库时传 `--category` 和 `--detail` 指定导入文件。干净 checkout 从空库启动。

本地续爬使用现有工作库或已验证的快照。抓取结束后核对 `crawl_run.finished_at` 和退出码，可用 `release-pack --work-only` 生成本地备份，再用 `release-verify` 校验。工作副本若因强制结束而仍有未完成运行，改从已验证快照恢复后继续。

## 手动发布

数据约半年发布一次，由维护者在本机操作。按上文打包且 `release-verify` 通过后，依次发布到 GitHub 和 R2。续爬快照 `scp_work-*.db.gz` 和 `work-state-*.json` 只保存在本地备份中。

### 1. GitHub Release

用包内清单的 tag 和提交创建草稿，只附上清单、校验和及所列资产。

```bash
python - "$r/packed" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

pack = Path(sys.argv[1]).resolve()
manifest = json.loads((pack / "manifest.json").read_bytes())
names = ["manifest.json", "SHA256SUMS", *(asset["name"] for asset in manifest["assets"])]
subprocess.run([
    "gh", "release", "create", manifest["tag"], "--draft", "--target", manifest["git_sha"],
    "--title", manifest["tag"], "--notes", "数据来源：SCP 基金会中文维基，按 CC BY-SA 3.0 分发。",
    *(str(pack / name) for name in names),
], check=True)
PY
```

核对远端文件后公开草稿并设为 latest，例如 `gh release edit db-20261127-2 --draft=false --latest`。

### 2. 同步 R2

需要本机的 `npx wrangler` 已登录且有桶 `scp-data` 的写权限。

```bash
python -m scp r2-sync --directory "$r/packed" --dry-run
python -m scp r2-sync --directory "$r/packed"
```

| 参数 | 作用 |
| --- | --- |
| `--directory DIR` | `release-pack` 的输出目录，必填 |
| `--dry-run` | 校验本地包并下载核对公开对象，列出需要上传的键，不写入 R2 |
| `--allow-older` | 允许用较旧的版本替换 latest |

命令先运行 `release-verify`，再同步清单资产、`SHA256SUMS` 和 `manifest.json` 到 `<tag>/`（`immutable`）。下载核对大小和 SHA-256 全部通过后才更新并复核 `latest/manifest.json`（`no-cache`）。同一 checkout 的同步串行执行；由维护者在本机完成一次发布后再开始下一次。

版本目录同步失败时，latest 保持原值。用原打包目录重跑会跳过已核对一致的对象。若 CDN 仍返回旧内容或 404，等缓存过期或清除对应 URL 的缓存后重跑。latest 复核失败时可用同一目录重跑确认结果。已发布 tag 的清单发生变化时，需用新 tag 打包。

### 固定链接与文件名

- R2 最新清单：<https://scp-data.zhufree.fun/latest/manifest.json>。资产地址为 `https://scp-data.zhufree.fun/<tag>/<资产名>`，`<tag>` 取清单顶层 `tag`。
- GitHub 最新清单：<https://github.com/zhufree/SCP-Spider/releases/latest/download/manifest.json>。资产地址为 `https://github.com/zhufree/SCP-Spider/releases/download/<tag>/<资产名>`。
- 正文块名 `detail-<ID>-<摘要>.db.gz` 的后缀是内容摘要，即清单 `content_digest` 的前 12 位，不是 gzip 文件的 SHA-256。下载校验用 `assets[].sha256` 或 `SHA256SUMS`。
