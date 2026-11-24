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

日常从仓库根目录运行 `python -m scp main`，一次同步全部 50 个目录来源。只需补抓中文异常项目记录、短篇故事、固定资料页和站点信息页时，运行 `python -m scp single`。两条命令默认写入 `data/scp_work.db`，均支持在子命令后传入 `--work PATH`。两组分页资料按分页器跟进后续页，每页生成一条目录记录。`--budget` 仍仅用于 `detail` 和 `offset`。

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

从仓库根目录运行。示例将工作副本和输出放在 `/tmp/scp-release`，`work.db` 需先按下一节恢复或初始化。

```bash
r=/tmp/scp-release
python -m scp parts-plan --work "$r/work.db"
python -m scp export --work "$r/work.db" --category "$r/category.db" \
  --parts-dir "$r/parts" --full-detail --detail "$r/full.db"
python -m scp release-check --category "$r/category.db" --parts-dir "$r/parts"
python -m scp release-pack --work "$r/work.db" --category "$r/category.db" \
  --parts-dir "$r/parts" --output "$r/packed" --tag db-20261124-1 \
  --run-id 1 --git-sha "$(git rev-parse HEAD)"
python -m scp release-verify --directory "$r/packed"
python -m scp parts-merge --parts-dir "$r/parts" --detail "$r/merged.db"
```

- `parts-plan` 报每块行数、覆盖率分子和分母、正文列载荷字节估计。候选目标原始 60–120 MB、上限 200 MB，小于 20 MB 的区间待实测后评审合并。真实体积待有正文库后实测。
- `export --parts-dir` 使用专用输出目录，重跑时替换本次生成的块并移除过时的 `detail-*.db`。加 `--full-detail` 同时写整库。旧命令 `export` 仍写目录和整库。 `parts-merge` 接收同一次导出的完整分块目录，保留 404 行。
- 后续给 `release-check` 和 `release-pack` 传同一份 `--prev-manifest`。目录任一类型比上版下降达到 5% 时，检查返回 `2`，打包拒绝生成应用发布物。契约错误返回 `1`。覆盖率低于 95% 的块从本轮清单省略。`release-verify --reuse-dir PATH` 可从旧包目录校验复用文件。打包输出需为尚不存在的目录。`--work-only` 只生成续爬快照。
- `detail` 与 `offset` 可传 `--parts scp-cn-1,scp-cn-2`、`--types 2,8`，同时传入时取交集。子页继承父页所属类型，`100` 也可直接选子页。过滤发生在原候选排序之后、切预算之前。 `--parts auto` 优先选适用范围内按固定顺序第一个覆盖率低于 100% 的块。若该块剩余页仍在退避期，本轮可能没有页面请求。适用块全部补齐后，恢复到期调度。可显式选其他块继续补齐。

## 恢复工作库与本地续爬

从 `work-state` 取选定快照的 `work-state-<run_id>.json` 和它列出的全部 gzip 或分段，置于同一目录。停掉本地爬虫，确认 Actions 没有同时持有续爬状态，再执行

```bash
python -m scp work-restore --work /tmp/scp-release/work.db \
  --descriptor /tmp/scp-release/download/work-state-123-1.json
python -m scp work-prune --work /tmp/scp-release/work.db
```

恢复先校验段、解压文件、SQLite 完整性与版本，再迁移并原子替换目标。若正常恢复同版本，恢复文件的 SHA-256 与快照的原始 SHA-256 相同。存在 WAL、SHM 或 journal 时需先关闭连接并完成 checkpoint。损坏、过高版本或未结束的运行会拒绝恢复，没有自动回退。需要回退时手动下载并显式选取上一份描述文件。运行 ID 继承工作库序列。 `work-prune` 保留最近 200 条运行的统计 JSON，清除更早的统计后执行 `VACUUM`，历史运行记录仍保留。

没有快照时，显式给新路径传 `work-restore --cold-start`。有种子时同时给 `--category` 和 `--detail` 指向可导入的旧发布库。Actions 冷启动使用 checkout 中可用的旧库。当前 Git 未跟踪 `data/` 下的库，干净 checkout 会从空库启动。是否另有最新旧版种子库待确认。

本地接手续爬时，先恢复远端最新已验证状态，在副本中执行抓取，核对 `crawl_run.finished_at` 和退出码。接着 `release-pack --work-only`、`release-verify`，在下一轮 Actions 之前手动上传最新快照到 `work-state`，先传压缩文件并校验，再传描述文件。被强杀的工作副本若仍有未结束运行，改从已验证快照恢复后继续。首次上传须过 C3。

## 手动 Actions

`SCP database release` 仅支持 `workflow_dispatch`。默认预算 50，上限 2000，`parts=auto`，`run_main=true`，`run_offset=false`，`publish=draft`，`cold_start=false`。通常从最新已上传快照续爬。 `publish=none` 只保存已验证的工作状态。 `publish=release` 在验证草稿后设为 latest。

目录、正文和可选子页步骤分别用 30、240、20 分钟的 timeout 发出 SIGINT，最多再等 5 分钟停止。退出码 0 和有完整运行记录的 2 可保存，timeout 的 124 只有确认运行已写入结束状态才按 2 处理。硬失败、中途强杀或契约校验失败终止流程。若目录下降达到 5%，只保存已验证的适用工作状态。步骤退出码、发布检查和异常写入 GitHub job summary。

顺序为校验本地资产、上传工作状态、上传新块、上传并校验目录草稿。发布前再次读 latest，若与 `parent_tag` 不符，保留草稿并让任务失败。公开发布成功后保留最近 5 个公开目录发布，并保护草稿所引用的块。只回收这些发布和草稿都没引用的块。可用的工作状态保留最近两份。

### 检查点

| 检查点 | 需要确认的操作 |
| --- | --- |
| C1 | 本地联网小预算试抓 |
| C2 | 合并到 master，Spider 和 Android 分别确认。本次 Spider 按授权直接在 master 修改 |
| C3 | 上传首份种子 `work-state` 和草稿 |
| C4 | GitHub 上首次手动真抓，预算 20，发草稿 |
| C5 | 首个公开 Release，以及开启定时任务 |
| C6 | 发布 Android 新版本 |
