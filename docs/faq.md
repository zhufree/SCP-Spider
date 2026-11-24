# 常见问题与已知限制

## 为什么爬完后 Android 数据库没变？

爬虫只写 `scp_work.db`。检查 `crawl_run` 的状态后执行 `python -m scp export`。若 Android 仍读到旧目录，检查其本地库是否由 `createFromAsset` 初始化过，以及 `export_id` 是否已更新。

## 为什么旧目录成员还在？

来源不完整时不下架：查看 `catalog_source.complete` 和 `crawl_run.stats_json` 中的分页、抓取、解析或条数异常。同一目录键仍由另一个来源提供时也不会下架。

## 404 后还能恢复吗？

可以。普通 404 先保留发布哨兵并按 1/3/7/30 天复查。恢复为 200 且取得正文后重新发布即可；连续四次 404 且目录确认下架的页面才标为 `gone`。

## 中文搜索需要 FTS5 吗？

不需要，本轮两个发布库都没有 FTS。`unicode61` 也不是中文逐字切分器；应用需要子串搜索时参见 [android.md](android.md)。

## 为什么两个库的 ID 不一致？

文件分别原子替换，无法把两次替换合并为单次文件操作；不要交付 ID 不同的库，重新导出后再核对。站内路径统一转小写。站点是否对大写路径重定向或按大小写不敏感方式处理，仍待确认。


## 为什么本轮少抓了很多正文？

已保存的正文按 1、7、30 天分层复查，预算用完时剩余候选留待后续运行。Feed 只能在窗口连续时提前处理编辑。要单独补齐新发现的子页，可运行 `python -m scp offset --budget 200`。查看 `crawl_run.stats_json` 中的 `eligible_pending`、`eligible_feed`、`eligible_due` 和 `skipped_budget` 可判断积压来自哪里。

## 为什么还会下载内容未变的到期页面？

目前文章的 `ETag` 和 `Last-Modified` 支持情况待确认。到期页面仍下载正文以识别内容、标签和评分变化，入库时按哈希保留已有内容。当前未启用条件请求或 Scrapy 磁盘缓存。
