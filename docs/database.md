# 数据库表结构与迁移

## 工作库

| 表 | 用途 |
| --- | --- |
| `catalog_entry` | 目录主记录，唯一键 `(link, scp_type, sub_scp_type)`；同键同轮取最小 `sort_key`，用 `removed_at` 软删除 |
| `catalog_source` / `catalog_membership` | 来源最近运行的分页、条数和完整性，以及每个来源自己的条目成员资格 |
| `page` | 文章/子页的正文、评分、内容哈希、抓取状态、历史时间、复查时间、失败/404 计数 |
| `page_child` / `page_tag` | 子页及其顺序、正文派生的标签 |
| `crawl_run` / `meta` | 运行起止、状态和 JSON 统计；上次完整来源的基线等工作元数据 |

时间戳以 UTC Unix 秒整数保存。`created_time` 保留来源文本，`created_at` 用显式英语月份表解析，不能解析时为 NULL。NULL 表示来源未提供或尚未抓到；空串表示来源确认为空。类型 7、8、11、12 的空作者/日期可以清空旧值；没有评分控件时评分为 NULL。正文+标签的 SHA-1 或评分变化才推进 `last_changed_at`，发布时作为 `updated_at`。

正文状态为 `pending`、`ok`、`not_found`、`no_content`、`error`、`gone`。瞬时错误保留上次有效正文；所有尝试会更新 `last_fetched_at`。目录完整需成功取得所有预期页面、没有解析异常、且条目数至少为上次完整运行的 90%。条目增长超过 10% 会记异常，但不阻止完整。某来源不完整时，保留未看到的旧成员。

补充材料标签来源的 `item_count` 统计标签页抓到的去重链接。已有其他活动目录条目的标签候选保留来源成员资格，供完整性检查和后续归类使用。只有活动的目录行进入发布库。

类型 11 的日期列表、专标签系列和 [旧条目清单](../scp/legacy/type11_legacy.json) 共享空子类，按规范化链接去重。现站重复键取最小 `sort_key`，也优先于同链接的 `legacy` 成员。固定清单根据 2026-11-24 的现站目录与 Android 旧库生成。其 `legacy` 成员持续有效，无 HTTP 完整性基线；仅由清单提供的条目使用旧标题、按清单顺序排在现站之后。发布时生成连续的 `_index`。

类型 23 的独立编号索引、日本搞笑索引和日本已解明索引分别展开为 `<分部>-series`、`日本分部-joke` 和 `日本分部-other`。标题取列表整行文字，索引链接本身无目录键。索引页计入 `/scp-international` 的 `catalog_source`。任一索引页请求或解析失败，或其条目数低于该页上次完整运行的 90%，都会使国际目录来源不完整。工作库 v3 将 `德语分部-` 统一为 Android 约定的 `德国分部-`，合并同键时保留来源成员关系。

`single` 写入以下类型，子类均为 `''`。标题取页面标题，后续分页的标题附页码，排序按来源页码。

| 类型 | 来源 | 目录粒度 |
| --- | --- | --- |
| 14 | 中文异常项目记录 `/log-of-anomalous-items-cn` | 每个分页一行 |
| 15 | 短篇故事 `/short-stories` | 每个分页一行 |
| 16 | 固定资料页，由 `LIBRARY_PAGE` 配置 | 每个资料页一行 |
| 24 | 站点信息、设定和指南，由 `INFO_PAGE` 配置 | 每个信息页一行 |

类型 14 和 15 的第一页使用根路径，后续页面使用分页器的路径，例如 `/short-stories/p/2`。四类发布时都按类型从 0 生成连续的 `_index`。

## 迁移

`init` 对工作库按 `PRAGMA user_version` 执行事务化迁移。新建工作库时只读导入现有发布库。链接统一为小写站内路径，百分号编码使用大写十六进制。同一 `link + scp_type + sub_scp_type` 保留 `sort_key`（缺列时用 `_index`）最靠前的一行，淘汰行数记录在导入运行的 `stats_json.catalog_key_collisions`。已抓正文在随后 30 天内均匀分配复查时间，历史 `'null'` 转为 `not_found`，尚未抓到的正文维持待抓。已有 v1 工作库升级时就地规范化目录、正文、子页、标签和 Feed 优先键。目录撞键按 `sort_key` 保留条目并合并来源成员关系，正文撞键优先保留有正文、最近抓取的记录。当前工作库版本为 v3，重复初始化已是当前版本的库不会重新导入。导出前用 `init` 升级旧工作库，发布契约校验所有含 `link` 的表。默认工作库首次跑爬虫也会自动导入；使用自定义 `--work` 时，通过 `init` 显式指定导入路径。

## 发布库

- `scp_category_v2.db` 的 `scps`：`_id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL`，`_index INTEGER NOT NULL`，`title TEXT NOT NULL`，`link TEXT NOT NULL`，`scp_type INTEGER NOT NULL`，`author TEXT`，`created_time TEXT`，`sub_scp_type TEXT`。`sub_scp_type` 数据永不为 NULL。按 `(scp_type, _index)` 重新生成 `_id`；1/2 用 SCP 编号（失落系列加 100000），其他类型各自从 0 连续编号，跨子类不中断。排除软删除的目录行；已抓取的类型 100 子页保留，不产出 101。
- 目录附加表 `scp_page(link, rating, object_class, snippet, tags, updated_at)`；`object_class` 由当前标签推导。`scp_tag(link, tag)` 可做标签匹配。
- `scp_detail_v2.db` 的 `scp_detail(link TEXT NOT NULL PRIMARY KEY, detail TEXT, not_found INTEGER, tags TEXT)` 无 `updated_at`。正文是 `div#page-content` HTML；标签按页面顺序用英文逗号拼接、不加分隔空格。尚无抓取结果和 `gone` 不导出；普通 404 仍导出 `detail='null', not_found=1`，恢复后为 `0`。
- 两库各有 `spider_meta(key, value)`，记录 `contract_version`、`export_id`、`exported_at`、`source_run_id`（最近的已结束运行）。发布 `user_version=0`，没有 FTS、触发器或额外自建索引；主键的不显式索引仍由 SQLite 自动维护。
- 导出先在目标同目录写临时库，执行 `VACUUM`、`integrity_check` 和 Room 契约检查，再逐库原子替换。一次导出的两库共享 `export_id`；两次文件替换不是一个原子操作，交付前检查它们的 ID 一致。

## 分块库

`PARTS_VERSION=2`。按下表顺序导出固定 5 块，`--parts auto` 也按此顺序选择待补齐的块。

| `part_id` | `label` | `scp_types` |
| --- | --- | --- |
| `scp-en` | 英文 SCP | 1，含失落系列 |
| `tales-cn` | 中文故事 | 8 |
| `scp-cn` | 中文 SCP | 2 |
| `creative` | 英文故事与其他创作 | 3、4、5、6、7、9、10、11、12、21、22 |
| `library` | 资料、竞赛与国际分部 | 13–20、23、24，另收录无归属页面 |

每块仍是 `user_version=0` 的 SQLite，Room 实体列按顺序为 `link TEXT PRIMARY KEY NOT NULL`、`detail TEXT`、`not_found INTEGER`、`tags TEXT`。附加表 `spider_meta(key, value)` 的值均为文本。除常规发布元数据外，还有 `part_id`、`part_count`（固定为 5）、`parts_version`、`content_digest`、`rows`、`label` 和 JSON 字符串 `scp_types`、`range`、`coverage`。所有块的 `range` 都是空对象 `{}`。

`content_digest` 对按 SQLite `ORDER BY link` 的四列逐行求 SHA-256。编码是无缩进紧凑 JSON 数组，保留 Unicode，每行追加 LF，再编码成 UTF-8。相同正文行的摘要与导出 ID、导出时间无关，重新导出的数据库文件哈希随元数据变化。覆盖率使用 `covered/expected`。分母包含活动目录链接、当前可调度的缺失子页和工作库中未标记 `gone` 的页，含活动目录中缺正文的页。分子为发布行数，含有效缓存与 404 占位。无预期行的块也导出空快照，覆盖率按达标处理。

## 发布清单

| 位置 | 字段 |
| --- | --- |
| 顶层标识 | `manifest_version`、`contract_version`、`parts_version`、`work_version` 是整数。 `tag`、`export_id`、`git_sha` 为字符串。 `parent_tag` 为上一公开版本 tag 或 JSON null |
| 顶层来源 | `exported_at`、`generated_at` 为 UTC Unix 秒。 `source_run_id` 为工作库运行 ID。 `steps` 记录打包前已执行步骤的 0/2 退出码，`category_counts` 按字符串类型编号记录行数 |
| `assets[]` | 每项含 `name`、`kind`（`category` 或 `part`）、`release_tag`、`size` 和 `sha256`（gzip），以及 `raw_size`、`raw_sha256`（解压 SQLite） |
| 分块资产 | 额外含 `part_id`、`label`、`scp_types`、`range`、`rows`、`content_digest`、`part_export_id`、`coverage`（整数 `covered/expected`） |

所有 `assets[].release_tag` 等于清单顶层 `tag`，所有 `part_export_id` 等于顶层 `export_id`。低于 95% 的块暂缓发布，其余块随目录放在同一个 Release 中。`SHA256SUMS` 按清单顺序列出目录与本次发布的正文 gzip 文件名和 SHA-256。

工作库单独用 `work-state-<run_id>.json` 描述 `manifest_version`、`release_tag`、`run_id`、`generated_at`、`work_version`、`source_run_id`、`raw_size`、`raw_sha256` 和按序的 `segments[]`。每段列 `name`、`size`、`sha256`。压缩文件超过 1.8 GB 时按 1,800,000,000 字节切 `.000`、`.001` 等；分段拼接后是一个 gzip 流。
