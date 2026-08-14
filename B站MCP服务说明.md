# B站内容 MCP 服务

这是一个通过 stdio 提供给 Agent 使用的 MCP 服务，复用项目已有的 B站访问层和 Windows Credential Manager 凭据。

## 可用工具

- `bilibili_get_video_info`：视频标题、UP主、简介、时长、封面、发布时间等公开元数据
- `bilibili_get_video_parts`：分P列表和每P时长
- `bilibili_get_video_subtitles`：指定分P的 B站 AI 摘要、分段提纲和带时间戳字幕

参数中的 `video` 支持 B站视频链接、BV号或 AV号；字幕工具还支持 `page` 和 `max_chars`。

## MCP 客户端配置

将下面的服务器配置加入支持 stdio MCP 的 Agent 客户端。路径按当前项目位置填写：

```json
{
  "mcpServers": {
    "bilibili-content": {
      "command": "C:\\Users\\10973\\AppData\\Local\\Programs\\Python\\Python312\\python.exe",
      "args": ["C:\\Users\\10973\\Documents\\Codex\\2026-07-16\\yue\\bilibili_mcp_server.py"],
      "cwd": "C:\\Users\\10973\\Documents\\Codex\\2026-07-16\\yue"
    }
  }
}
```

服务不会把 Cookie 或 API Key 输出到 stdout、工具结果或日志；B站 Cookie 只从项目现有的 Windows Credential Manager 条目读取。短链需要先展开成包含 BV/AV 标识的链接。
