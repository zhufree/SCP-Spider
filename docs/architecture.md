# 架构与数据流

## 总览

`main` 同步全部目录成员 → `detail` / `offset` 处理到期正文 → 单个 Pipeline 写入 `scp_work.db` → `export` 从同一只读快照生成目录库和正文库。日常爬取不会更新发布文件。

## 各 Spider

- `main` 在同一个 Scrapy 进程和 `crawl_run` 中同步 23 个列表、系列及标签来源和 28 个资料页来源。编号系列向后探测。未曾成功抓到的下一系列返回 404 时结束探测，曾抓到的系列页 404 则使来源不完整。英文上限 30 组、中文上限 20 组，触顶也报告异常。
- `single` 用于单独补抓 28 个资料页来源。两条命令共用资料页解析，每个独立 URL（含 `/p/N`）保存为一行。
- `detail` 先读取一次 Wikidot 的变更 Feed，页面优先级为到期的 `pending`、Feed 标记的变更、常规到期复查；同层按到期时间和链接排序。Feed 检查点和未消化标记存于工作库 `meta`。只有 Feed 覆盖上次检查点时才批量提早复查，窗口断档、首次或失败时使用常规调度，已确认的变更保留到页面处理。
- `page_child` 按父页保存子页及顺序。入库时只有正文与标签的哈希变化才重新发现子页。 `offset` 从已知子页中补到期且缺少有效正文的页面，也能补关系存在但页面记录缺失的子页。已有正文的子页由 `detail` 定期复查。
- `test` 默认在内存里调试 `/scp-series`，仍会访问站点。

## `scp_type` 对照表

来源：`spiders/constants.py: DATA_TYPE` 与 `scp_spider.py: _TYPE_RULES`。

| 值 | 名称 | 页面/来源 | 由谁产生 |
| --- | --- | --- | --- |
| 1 | `scp-series` | `/scp-series`、`/scp-series-N`、`/lost-scp-series` | main |
| 2 | `scp-series-cn` | `/scp-series-cn`、`/scp-series-cn-N` | main |
| 3 | `joke-scps` | `/joke-scps` | main |
| 4 | `joke-scps-cn` | `/joke-scps-cn` | main |
| 5 | `scp-ex` | `/scp-ex` | main |
| 6 | `scp-ex-cn` | `/scp-ex-cn` | main |
| 7 | `tales-by-page-name` | `/tales-by-page-name` | main |
| 8 | `tales-cn-by-page-name` | `/tales-cn-by-page-name` | main |
| 9 | `canon-hub` | `/canon-hub` | main |
| 10 | `canon-hub-cn` | `/canon-hub-cn` | main |
| 11 | `series-archive` | `/series-archive` | main |
| 12 | `series-archive-cn` | `/series-archive-cn` | main |
| 13 | `reports-interviews-and-logs` | `/incident-reports-eye-witness-interviews-and-personal-logs`、[补充材料标签列表](https://scp-wiki-cn.wikidot.com/system:page-tags/tag/%E8%A1%A5%E5%85%85%E6%9D%90%E6%96%99) | main |
| 14 | `log-of-anomalous-page-cn` | `/log-of-anomalous-items-cn` | main / single |
| 15 | `short-story` | `/short-stories` | main / single |
| 16 | `library-single-page` | `LIBRARY_PAGE` 中的页面 | main / single |
| 17 | `goi` | `/goi-formats` | main |
| 18 | `art` | `/scp-artwork-hub` | main |
| 19 | `contest-archive` | `/contest-archive` | main |
| 20 | `contest-archive-cn` | `/contest-archive-cn` | main |
| 21 | `wander` | `/wanderers:the-index` | main |
| 22 | `wander-cn` | `/wanderers:the-index-cn`、`/wanderers:the-library-cn` | main |
| 23 | `scp-international` | `/scp-international` | main |
| 24 | `info-single-page` | `INFO_PAGE` 中的页面 | main / single |
| 100 | `offset` | 正文里发现的 `/offset/`、`/fragment:` 子页 | detail / offset |

子类：7/8/21/22 用单个大写字母或字面值 `0-9`；13 用 `lab_record`、`discovery_report`、`event_report`、`interview`、`addon`；23 用 `<国家分部>-<series|joke|arc|tale|other>`；其他为空串。未知的故事和报告分组会触发解析异常。解析层排序值存为工作库 `sort_key`，发布时才生成 `_index`。

## 解析与调度

- `parse.py` 通过 lxml 的 HTML 恢复模式和 PyQuery 接受 Wikidot 页面。同一 `canonical_link()` 用于解析、去重、请求与入库。站外链接、协议相对 URL 和非法路径不入库；路径统一转小写，百分号编码保留大写十六进制。
- 分页采用文本 `page N of M` 及同源 `/p/N` 链接两种信号；分页器不能解析、分页数量不一致或缺页都会报告。目录下架只在该来源完整时进行；同一键在其他来源仍存在时不下架。
- 类型 11 从 `/series-archive` 读取日期列表和专标签系列卡片的标题链接。两页的重复链接按规范化路径合并。目录结算时从 [旧条目清单](../scp/legacy/type11_legacy.json) 加入 `legacy` 成员，现站仍列出的同链接取现站标题和排序。
- 类型 23 的国际总目录直接收录内嵌列表。独立编号索引 `/scp-series-<分部代码>[-N]` 在同一来源下展开为编号条目。`/joke-scps-jp` 展开为 `日本分部-joke`，日本已解明索引 `/scp-jp-ex` 展开为 `日本分部-other`。两者的标题取列表整行文字。日本已解明索引会跳过 Wikidot 标为 `newpage` 的未建链接。索引链接本身从目录中省略。每个索引页都计入来源的预期页数和实际页数。
- 编号、搞笑和已解明目录的列表解析接受无前导斜杠的单段站内页名，例如 `scp-cn-1064`，入库链接仍使用根路径形式。
- 英文编号目录中，`/数字-warning` 与列表行开头的 SCP 编号一致时，取 `/scp-数字` 为链接，并保留整行标题。
- 补充材料标签列表是独立分页来源。报告目录已有的 `addon` 行共享标签来源成员资格，沿用报告目录的标题和排序。其余标签候选在来源结算后补入 `addon`，前提是该链接没有其他活动目录条目。新增行排在报告目录条目之后，按规范化链接排序。
- 国际目录把站点标签 `德语分部` 映射成 Android 已用的 `德国分部`，其余分部沿用站点标签。
- 仍遵守 robots.txt，同域并发为 2，开启 AutoThrottle；429/503 的 `Retry-After` 对对应下载 slot 生效，重试仍受次数和请求预算限制。
- Pipeline 使用单个连接，每个 item 单独 SAVEPOINT，每 200 条或 5 秒提交；单条失败不残留半条数据。运行结束写入 `crawl_run`。目录的 `stats_json.catalog_sources` 包含本轮全部来源及各自的完整性，`catalog_anomalies` 记录异常原因。

运行汇总保存请求次数、响应延迟和大小的最近秩 p50/p90、429/503、入库及批量提交耗时。正文调度额外记录各层候选数、各类跳过数、预计请求和耗时，以及 Feed 窗口与回退原因。延迟仅统计有 `download_latency` 的响应，响应大小按下载信号中的正文计字节。

## 分块与发布

正文分块归属在调度和导出时从活动 `catalog_entry` 与 `page_child` 计算。目录页采用最小活动类型，同类型多子类取字典序最前的子类。无独立目录归属的 offset/fragment 继承父页，多个活动根可达时优先取最低类型，同类型按根链接排序。其余进 `library`。类型到分块的映射由 [`PARTS_VERSION=2` 契约](database.md#分块库)定义。

同一只读导出快照产出目录与分块。发布按类型比较目录行数，并按块检查正文覆盖率。工作库用 `VACUUM INTO` 独立生成一致快照，跨次运行传递，不进入 Android 发布清单。

- `db-YYYYMMDD-<run_number>` 是客户端发现用的普通 Release，含 `manifest.json`、`SHA256SUMS`、目录 gzip 及此次全部达标的正文 gzip。稳定行摘要进入正文 gzip 文件名，每次发布随本次导出重新打包。
- `work-state` 是预留的续爬快照发布渠道，目前尚未上传快照。每个本地压缩快照配有独立的描述文件。
