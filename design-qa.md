# 攻略图第一期设计验证

## Reference

- Confirmed visual target: `C:\Users\10973\.codex\generated_images\019fad7c-926e-7bb0-bcd5-ca7a7a74b25b\exec-4b3e22c0-6f76-435a-b196-ecdf8b01eaaa.png`
- Target surface: 1440 × 1024 Fluent desktop application.

## Checked

- 游戏 → 主题/角色两步筛选；查询区没有攻略类型筛选。
- 顶部说明为“浏览游戏攻略图，支持B站在线查询和缓存”；查询按钮为“在线搜索攻略”。
- 移除本地攻略库/本地图库的标题说明块，主题/角色控件固定宽度，避免横向占满。
- 攻略类型只作为卡片 Tag 展示。
- 本地缩略图卡片、长图顶部裁切、缺失本地预览占位。
- 全部可见 / 待验证 / 已确认 / 抓取失败状态筛选。
- 分页、详情原图滚动、来源链接和审核操作入口。
- 卡片元信息下移，并使用蓝色描边“查看”按钮；评分字段明确显示为“匹配度 xx%”。
- 确认、排除、恢复和作者成功计数幂等。
- v1 索引迁移到 v2，并保留第二期语义接口边界。

## Evidence

- Qt offscreen 1440 × 1024 render: `tmp/guide-library-qa.png`
- `python -m py_compile guide_media_extractor.py bili_guide_service.py app_ui\\guide_library.py app_ui\\main_window.py`
- `python -m unittest tests.test_bili_discovery_modules`: 23 passed.
- MainWindow instantiation, game switch, topic switch, thumbnail loading, and detail dialog creation passed.

## Known unrelated baseline

The full suite has one pre-existing failure in `test_close_behavior_defaults_to_tray`; the current workspace already defines the default close behavior as `quit`. It is outside this change.

final result: passed
