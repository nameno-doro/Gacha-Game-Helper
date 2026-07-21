# 游戏自动添加向导 — 设计文档

> 版本: v1.1 | 日期: 2026-07-15 | 状态: 已实现

## 1. 背景

手游脚本总控台（`launcher.py`）当前支持 11 款游戏，但每新增一款游戏需要手动完成以下步骤：

1. 找到对应的 GitHub 脚本仓库并下载到 `auto_mobilegame/`
2. 手动编辑 `config/games.json` 添加游戏条目（含 15+ 字段）
3. 手动查找 B站官号 UID，编辑 `config/bili_tracker.json`
4. 手动安装 Python 依赖（`pip install -r requirements.txt`）

这个流程繁琐易错，对不熟悉项目结构的用户极不友好。

## 2. 目标

**用户只需提供一个游戏中文名，系统自动完成以上全部步骤。**

核心原则：
- 离线优先：本地注册表命中时无需网络
- 智能推断 + 人工确认：自动推断所有可能字段，弹窗供用户修正
- 非侵入：不改变现有 games.json / bili_tracker.json 结构

## 3. 架构

```
launcher.py  →  [➕ 添加游戏] 按钮
                    ↓
              询问添加模式 ─┬─ "完整添加" → run_wizard()
                            │       ├─ 查注册表 / GitHub搜索
                            │       ├─ git clone + pip install
                            │       ├─ 扫描推断配置
                            │       ├─ AddGameDialog (完整表单)
                            │       └─ write_game_config()
                            │
                            └─ "仅追踪B站" → run_tracking_wizard()
                                    ├─ 查注册表（可选B站UID预填）
                                    ├─ AddGameDialog (简化表单：ID/名/UID)
                                    └─ write_game_config(tracking_only=True)
```

## 4. 文件变更

| 文件 | 变更 | 说明 |
|------|------|------|
| `config/game_registry.json` | **新增** | 11 款已知游戏的配置注册表，key=中文名 |
| `game_wizard.py` | **新增** | 向导核心模块（~500 行） |
| `launcher.py` | 修改 +15 行 | 导入 game_wizard + 添加按钮 + `_add_game()` 方法 |

## 5. 注册表结构 (`game_registry.json`)

```json
{
  "games": {
    "鸣潮": {
      "github_repo": "ok-oldking/ok-wuthering-waves",
      "bili_uid": 1955897084,
      "game_type": "ok-script",
      "concurrent_group": "客户端（并行）",
      "close_game_after": true,
      "game_process_names": ["Client-Win64-Shipping.exe"],
      "task_profiles": { "daily": "-t 1 -e", "login": "-t 2 -e" },
      "default_task": "daily",
      "update_exclude": ["configs/", "启动.bat"]
    }
  }
}
```

字段均为可选——注册表只需提供已知的差异化字段，通用字段由仓库扫描推断。

## 6. 仓库扫描推断逻辑

| 检测到 | 推断结果 |
|--------|---------|
| `main.py` + `config.py` | `start_type: "auto"`, `launch_file: "main.py"`, 游戏类型=ok-script |
| `MFAAvalonia.exe` | `start_type: "gui"`, `launch_file: "MFAAvalonia.exe"`, 游戏类型=MaaFramework |
| `interface.json` (MaaFramework) | 解析 `task` 列表 → `task_profiles` |
| `config.py` (ok-script) | 解析 `TASK_NAMES` 字典 → `task_profiles` + `default_task` |
| `启动.bat` 且无 `main.py` | `start_type: "gui"`, `launch_file: "启动.bat"` |
| `requirements.txt` / `requirements.in` | 自动 `pip install -r <file>` |
| 仓库名含已知模式 | 启发式猜测 `game_process_names` |

## 7. 确认对话框字段

| 字段 | 类型 | 来源 |
|------|------|------|
| 游戏ID | 文本 | 自动生成(仓库名) / 可编辑 |
| 游戏名 | 文本 | 用户输入 |
| 脚本路径 | 只读文本 | clone 结果 |
| 启动方式 | 下拉 auto/gui | 扫描推断 |
| 启动文件 | 文本 | 扫描推断 |
| 启动参数 | 文本 | 扫描/注册表 |
| 并发分组 | 下拉 4 选项 | 注册表 |
| 关游戏开关 | 复选框 | 注册表 |
| 游戏进程名 | 逗号分隔文本 | 注册表 |
| 默认任务 | 文本 | 扫描/注册表 |
| 任务配置 | 多行文本 | 扫描/注册表 |
| GitHub 仓库 | 文本 | 注册表/GitHub 搜索 |
| B站 UID | 文本 | 注册表 |
| 更新排除 | 逗号分隔文本 | 注册表 |

### 7.1 仅追踪模式（简化表单）

当用户选择"仅追踪B站"时，对话框仅展示 3 个字段：

| 字段 | 类型 | 来源 |
|------|------|------|
| 游戏ID | 文本 | 自动生成 / 可编辑 |
| 游戏名 | 文本 | 用户输入 |
| B站UID | 文本 | 注册表预填 / 手动输入 |

其他字段自动填充默认值（`tracking_only: true`, `enabled: false`, `path: "C:/dummy/<id>"` 等）。

## 8. 错误处理

| 场景 | 处理 |
|------|------|
| Git 未安装 | 提示安装 Git 或手动放置脚本目录 |
| 网络不可用 | GitHub 搜索跳过，降级为手动配置 |
| 注册表未命中 | 转 GitHub 搜索 → 用户选择仓库 |
| 目录已存在 | 跳过克隆，使用已有目录 |
| pip 安装失败 | 警告但不阻塞流程 |
| 游戏ID/名已存在 | 弹窗提示冲突，阻止重复添加 |

## 9. 测试验证

- ✅ 注册表精确命中（"鸣潮"）→ 直接获取配置
- ✅ 注册表子串匹配（"前线"）→ 返回候选列表
- ✅ 注册表未命中 → GitHub Search API fallback
- ✅ 游戏类型检测（ok-script / MaaFramework / batch）
- ✅ 依赖文件查找（requirements.txt）
- ✅ game_id 自动生成（从 github_repo 推断）
- ✅ 配置写入 games.json + bili_tracker.json

## 10. 未来扩展

- 注册表支持从远程 GitHub 仓库同步更新
- 克隆后自动运行 `post_install` 脚本（如 `pyappify` 初始化）
- 支持更多游戏类型：ADB-only、Web-based
- 批量导入：从 CSV / JSON 批量添加多款游戏
