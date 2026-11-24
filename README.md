# SCP-Spider

[SCP基金会中文维基](https://scp-wiki-cn.wikidot.com)（`scp-wiki-cn.wikidot.com`）的爬虫，主要用来给 SCP-Android 应用生成/更新数据。爬虫基于 Scrapy，页面解析用 PyQuery（lxml），结果写入 SQLite。

爬虫分两类数据：

- **目录**：各个列表页（SCP 系列、故事、设定、竞赛、GoI 等）里的条目：标题、链接、类型、作者、创建时间。
- **正文**：每个条目页面 `div#page-content` 的 HTML，以及标签、评分。

爬虫只写 `data/scp_work.db`；运行 `python -m scp export` 才会生成 Android 所用的目录库与正文库。

## 文档

更细的说明在 [`docs/`](docs/README.md)：

| 文档 | 内容 |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | 爬虫、工作库和发布库的数据流；各 spider 做什么；`scp_type` 对照表 |
| [docs/database.md](docs/database.md) | 各表结构与字段说明、数据契约与迁移逻辑 |
| [docs/operations.md](docs/operations.md) | 首次全量、增量更新、重跑、局部刷新、备份 |
| [docs/android.md](docs/android.md) | 给 SCP-Android 提供数据：哪个库用在哪、查询示例、更新与搜索注意事项 |
| [docs/faq.md](docs/faq.md) | 常见问题 |

## 环境与依赖

本仓库在 Python 3.10.12 上验证。最低 Python 版本待确认。SQLite 不要求 FTS5；只有实际运行爬虫时需要访问站点。

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## 用法

在仓库根目录运行，选项放在子命令之后。已有发布库可直接作为首次导入的来源，无需重新全量抓取。

```bash
python -m scp init
python -m scp main
python -m scp detail --budget 1000
python -m scp export
```

| 子命令 | 作用 |
| --- | --- |
| `init` | 初始化或迁移工作库；首次从现有 v2 库只读导入 |
| `main` | 一次同步全部目录来源，包括类型 14、15、16、24 的资料页 |
| `single` | 单独补抓类型 14、15、16、24 的资料页 |
| `detail` / `offset` | 按新页、Feed 变更、到期复查抓正文 / 补缺失子页；`--budget N` 限制页面请求（含重试），Feed 和 robots 单列，支持 `--parts` 和 `--types` |
| `export` | 从同一快照导出目录和正文，`--parts-dir DIR` 改用分块，`--full-detail` 可同时生成整库 |
| `parts-plan` / `parts-merge` | 统计分块覆盖率与载荷字节，或将同批分块合并成整库 |
| `release-check` / `release-pack` / `release-verify` | 检查目录降幅与块覆盖率，打包并验证清单和资产 |
| `work-restore` / `work-prune` | 校验并恢复工作快照，或清理较早的运行统计 |
| `test` | 抓一页目录作在线调试；默认只用内存，不是离线测试 |

日常更新目录只需运行 `python -m scp main`。正文可先用 `detail --budget 1000`，按运行汇总里的积压与耗时调整。旧正文和评分会按复查周期滚动更新。

爬虫退出码：`0` 成功、`1` 硬失败、`2` 部分失败。增量更新、备份与检查见 [docs/operations.md](docs/operations.md)。

## 数据库

| 文件 | 用途 |
| --- | --- |
| `data/scp_work.db` | 目录成员、详情状态、运行记录和迁移版本；不要打包到 Android |
| `data/scp_category_v2.db` | `scps`、`scp_page`、`scp_tag`、`spider_meta` |
| `data/scp_detail_v2.db` | `scp_detail`、`spider_meta` |

站内链接统一为小写路径，例如 `/scp-cn-2901`，百分号编码的十六进制字母保持大写。Android 本地数据的链接兼容处理见 [docs/android.md](docs/android.md)。

同批全量目录和正文的 `export_id` 一致。分块 Release 单独记录每块的 `part_export_id`，可复用上一版的相同内容。手动工作流默认生成草稿，缺少续爬快照时默认拒绝冷启动。命令示例见 [操作文档](docs/operations.md)，字段及迁移见 [数据库契约](docs/database.md)。

## 离线测试

仅用内存、临时库和 HTML fixture，不访问站点、不改 `data/`：

```bash
cd scp
python -m unittest discover -p '*_test.py'
```

## 目录结构

- `scp/__main__.py`、`scp/core.py`：CLI 与 Scrapy 运行入口。
- `scp/work_schema.py`、`scp/export.py`、`scp/parts.py`：工作库迁移、发布库生成、分块计划与合并。
- `scp/release.py`、`scp/release_workflow.py`：离线打包与恢复、手动发布流程。
- `scp/scrapy_spider/`：目录和正文解析、Pipeline、重试策略。
- `scp/fixtures/`、`docs/`：Room 契约 fixture 和维护文档。

## 许可

见 [LICENSE](LICENSE)。
