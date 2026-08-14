# B站视频 AI 分析工具

双击项目根目录里的 `启动B站视频AI分析工具.bat`，或使用桌面上的快捷方式启动。

工具支持：

- 粘贴 B站视频链接、BV 号或 av 号
- 选择分P页码
- 读取视频标题和 UP 主信息
- 调用 B站 AI 摘要、分段提纲和字幕，再使用项目当前 AI 供应商生成不预设主题的通用分析
- 复用项目已经保存的 B站 Cookie、AI 供应商、模型和 API Key
- 使用项目现有分析缓存；点击“重新分析”可强制刷新
- 在“历史分析”下拉列表中查看最近保存的分析结果

独立工具的分析缓存和索引写入 Windows 当前用户的本地应用数据目录：

- 缓存：`%LOCALAPPDATA%\BilibiliVideoAnalyzer\service\data\bili_guides\analysis`
- 索引：`%LOCALAPPDATA%\BilibiliVideoAnalyzer\index.json`

它们不会写入项目的 `data\bili_guides\analysis`。凭据不会写入新工具文件，也不会在界面中显示。首次使用前，请确保主项目设置里的 AI 分析已启用，并且项目已有对应的 B站 Cookie（如果视频需要登录才能读取，Cookie 会直接复用）。
