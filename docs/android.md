# 给 SCP-Android 提供数据

## 交付与更新

整库交付时核对 `scp_category_v2.db` 和 `scp_detail_v2.db` 的同批 `spider_meta.export_id` 和 `PRAGMA user_version=0`。分块交付使用下面的 Release 契约。不打包工作库。导出以当前 Kotlin 的 Room v2 实体与 DAO 为准，仓库保留对应 JSON fixture；Android `app/schemas` 中目录最高编号 JSON 为 v4，与当前实现不同，不是这次的发布契约。

如果 Android 已用 `createFromAsset` 安装了目录库，不要期待资产替换自动刷新已有副本；需按 `export_id` 检测并更换预填充目录库，或通过升级策略实现强制重新复制。整库交付的正文也应验证同批 ID。不同导出之间不持久化 `_id`；目录成员用 `(link, scp_type, sub_scp_type)` 标识，正文用 `link`。设备上的更新路径待确认。

## 读取目录与正文

- 列表用 `scps`；作者与日期可为 NULL，空子类用 `''`。原因与编号见 [database.md](database.md)；同一链接可出现在多个分类。`_index±1` 对非编号类型可跨子类连续翻页；编号类型遵守站点编号，可能有缺号或失落系列边界。
- 国际目录可用 `sub_scp_type LIKE '德国分部-%'` 查询德国分部。日本搞笑作品使用 `日本分部-joke`，日本已解明作品使用 `日本分部-other`。两者都直接链接到作品。
- 类型 11 保留旧 Android 目录中有记录的故事系列。固定清单补充的条目排在现站条目之后；两者链接相同时显示现站标题。
- 类型 14 为中文异常项目记录，类型 15 为短篇故事。每行对应一个站点分页，第一页的链接为 `/log-of-anomalous-items-cn` 或 `/short-stories`，后续页保留分页路径。旧目录将两组首页存为 `/p/1`，使用旧链接匹配首页时可映射到根路径。
- 类型 16 为固定资料页，类型 24 为站点信息、设定和指南。两类均按页面显示一行。类型 14、15、16、24 的 `sub_scp_type` 均为 `''`，`_index` 均在各类型内从 0 连续编号。
- 标签筛选连接 `scp_tag`；评分、摘要和对象等级从 `scp_page` 读取，不从 `scps` 读取。
- 正文按 `link` 找 `scp_detail`。缺行表示无可发布的正文；`not_found=1` 和 `detail='null'` 代表记录过 404，不能当 HTML 渲染。`tags` 为按页面顺序拼接的英文逗号列表。

```sql
SELECT scps.title, scp_page.rating
FROM scps LEFT JOIN scp_page USING(link)
WHERE scp_type = 8 ORDER BY _index;

SELECT detail, not_found, tags FROM scp_detail WHERE link = ?;
```

## 中文搜索

两个发布库均不带 FTS；不要查询旧 `scps_fts`。应用侧可按需要使用参数化的 `LIKE` 子串搜索（用户输入中的通配符应转义），也可另做索引。不应假设 SQLite 的 `unicode61` 会把连续中文逐字切分；可选的 FTS4 双字表本轮未做。

## 链接与本地用户数据

新发布库使用小写站内路径，百分号编码保留大写十六进制。Android 用户库 `AppInfoDatabase` 的 `records.link`（阅读记录）和 `like_table.link`（收藏、like、已读状态及收藏夹归属）是主键。DAO 按原值匹配，历史记录中的 `/SCP-CN-2901` 会与新库的 `/scp-cn-2901` 对不上。

Android 升级时可以统一规范化查询两端，或在 Room 一次性迁移这两个链接列并让后续写入使用同一规则。遇到新旧键并存时，需要合并阅读记录与收藏、已读状态，保留收藏夹归属。站点是否对大写路径重定向或忽略大小写，待确认。

## Release 与正文分块契约

App 优先读取 R2 最新清单 <https://scp-data.zhufree.fun/latest/manifest.json>，资产从 `https://scp-data.zhufree.fun/<tag>/<name>` 下载。GitHub 备用清单为 <https://github.com/zhufree/SCP-Spider/releases/latest/download/manifest.json>，资产路径为 `https://github.com/zhufree/SCP-Spider/releases/download/<tag>/<name>`。使用该来源清单的顶层 `tag` 和资产 `name`，并验证每个 `assets[].release_tag` 等于 `tag`。清单上限 64 KiB，压缩目录上限 50 MB。

App 按清单下载并自动合并正文块。手动导入需要完整正文库 `scp_detail_v2.db`，单个正文块不能作为整库导入。

- 验证 `manifest_version=1`、`contract_version=1`、`parts_version=2`。清单数字字段是 JSON 整数，数据库 `spider_meta` 对应值是文本。目录 gzip 与原始文件分别验证大小和 SHA-256，核对 `scps` 八列、`user_version=0`、`export_id` 和 `exported_at`。目录 staging 在下次冷启动、Room 打开前替换，失败还原备份。
- 下载分块时验证 `size/sha256`、`raw_size/raw_sha256`，以及数据库的 `part_id`、`parts_version`、`content_digest`、`rows` 等。单块 gzip 和解压后的 SQLite 各自上限为 200 MiB。块内的 `spider_meta.export_id`、资产的 `part_export_id` 和清单顶层 `export_id` 使用同批值。设备上同版本、同内容摘要的块可跳过更新。`part_count` 固定为 5，客户端界面按清单顺序展示可下载的块，直接显示 `label`。ID、中文标签和类型见[分块契约](database.md#分块库)。
- 安装将各块合并进同一个 Room 正文库。独立连接以块文件为主库，ATTACH 本地正文库，事务中 upsert 所有行，包括 404。按 `x_detail_part(link, part_id)` 删除仍归属该块、却在新快照中缺失的行，并更新 `x_part_state(part_id, parts_version, digest, export_id, sha256, rows, installed_at)`。覆盖率不足的块会暂缺于清单，App 保留已安装版本。分块版本变化时，依据新版本定义的分块 ID 判断哪些旧块退役。仍在定义中的块即使暂缺也须保留，待其恢复发布后更新。
- Room 额外表兼容性、ATTACH 与 WAL 并行行为需要设备验证。若 ATTACH 方向仍碰锁冲突，按方案回退到分批游标复制。正文空间预算为块原始文件大小乘 3 加 50 MB，按用户操作下载，默认仅 Wi-Fi 的产品决策待确认。

App 设置页注明内容来源与 [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/)。
