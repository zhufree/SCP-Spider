# SCP-Spider 文档

本目录的内容都对照 `scp/` 下的代码写成；代码里看不出来的地方标了“待确认”。

| 文档 | 读它能知道什么 |
| --- | --- |
| [architecture.md](architecture.md) | 爬虫 → 工作库 → 发布库的数据流；每个 spider 的入口和行为；`scp_type` 对照表；限速与 robots 设置 |
| [database.md](database.md) | 工作库结构、迁移、目录与正文的发布契约 |
| [operations.md](operations.md) | 首次导入、日常增量、运行状态、备份与校验 |
| [android.md](android.md) | 给 SCP-Android 提供数据的约定、查询示例、中文搜索注意事项 |
| [faq.md](faq.md) | 常见问题与已知限制 |

快速入口见仓库根目录的 [README.md](../README.md)。

## 约定

- 所有时间戳都是 Unix 秒（UTC）。
- 站内链接统一存成小写站内路径（百分号编码使用大写十六进制），如 `/scp-173`，不带域名、查询串和 `#` 锚点（见 `scrapy_spider/links.py: canonical_link`）。
- 命令都在仓库根目录执行：`python -m scp <子命令>`。
