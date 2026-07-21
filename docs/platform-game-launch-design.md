# 平台游戏宏启动详细设计

> 状态：设计稿  
> 适用版本：总控台 v2.3.0 之后  
> 目标平台：Windows 10/11

## 1. 背景与目标

胜利女神、尘白禁区等游戏必须经过游戏平台（Steam / Epic / 国内微端）才能启动。
现有方案要求用户写自定义启动脚本（bat/py）模拟"打开平台 → 点击游戏图标"，
脚本里硬编码了平台路径、窗口标题、点击坐标、等待时序，**换个用户的环境就失败**，
对小白用户完全不可复制。

本次改造的目标：**用项目自带的宏录制器代替硬编码脚本**，把"平台 → 游戏"这层桥接
变成用户录制的可复用宏，一次录制、处处可用，不依赖任何人的具体环境。

## 2. 核心思路

```
现有启动流程：
  pre_launch(启动平台) → sleep 15s → launch_file(自动化脚本)

新启动流程（宏后接脚本）：
  pre_launch(启动平台) → 等待平台就绪 → 播放 launch_macro(用户录制的点击游戏图标) 
  → 等待游戏启动 → launch_file(自动化脚本)
```

用户只需**录制一次**：平台打开后，点击游戏图标的操作序列被录成 `.macro` 文件。
后续每次启动时总控台自动复播这段宏，把游戏拉到前台，再执行自动化脚本。

## 3. 数据模型变更

### 3.1 GameEntry 新增字段

```python
@dataclass
class GameEntry:
    ...
    launch_macro: str = ""   # 启动宏文件相对路径（.macro），空表示不用宏启动
```

- 旧配置无此字段时默认空字符串，行为不变（走原有 launch_file 直接启动）。
- 非空时，`launch_script` 在 `pre_launch` 之后、`launch_file` 之前插入宏播放阶段。

### 3.2 配置示例

```json
{
  "id": "nikke",
  "name": "胜利女神",
  "path": "C:/games/nikke",
  "launch_file": "main.py",
  "launch_macro": "macros/nikke/launch.macro",
  "pre_launch": "C:/Program Files (x86)/Steam/steam.exe",
  "game_process_names": ["Client-Win64-Shipping.exe"],
  "concurrent_group": "客户端（独立）"
}
```

## 4. 启动流程改造

### 4.1 process_manager.launch_script 两阶段串联

```python
def launch_script(game, task_name=None):
    ...
    # 1. pre_launch：启动平台（原有逻辑）
    if game.pre_launch:
        subprocess.Popen(game.pre_launch, ...)
        time.sleep(15)  # 等平台窗口出现

    # 2. 【新增】launch_macro：播放启动宏拉起游戏
    launch_macro = getattr(game, "launch_macro", "").strip()
    if launch_macro:
        macro_path = base_dir / launch_macro
        if macro_path.exists():
            ok, msg = _play_launch_macro(macro_path)
            if not ok:
                return None, f"启动宏播放失败: {msg}"
            # 宏播放完，游戏应已在前台；给游戏加载留一点时间
            time.sleep(3)
        else:
            return None, f"启动宏文件不存在: {launch_macro}"

    # 3. launch_file：执行自动化脚本（原有逻辑）
    ...
```

### 4.2 _play_launch_macro 辅助函数

```python
def _play_launch_macro(macro_path: Path) -> tuple[bool, str]:
    """同步播放启动宏，等待完成。返回 (是否成功, 消息)。

    启动宏是用户录制的"点击游戏图标"操作，MacroPlayer 同步播放，
    完成或失败后返回。宏播放期间占用前台输入。
    """
    from macro_engine.storage import load_macro
    from macro_engine.player import MacroPlayer
    try:
        macro = load_macro(macro_path)
    except Exception as exc:
        return False, str(exc)
    player = MacroPlayer()
    ok, msg = player.start(macro, loop_count=1, speed=1.0)
    if not ok:
        return False, msg
    # 同步等待播放完成（启动宏通常几秒到十几秒）
    deadline = time.monotonic() + 60  # 最多等 60 秒
    while player.running and time.monotonic() < deadline:
        time.sleep(0.2)
    if player.running:
        player.stop("启动宏超时")
        return False, "启动宏播放超时"
    if player.error:
        return False, player.error
    return True, "启动宏播放完成"
```

## 5. UI 与录制流程

### 5.1 游戏详情新增「录制启动宏」按钮

在游戏详情面板（`detail_panel`）的按钮区新增：

- **「录制启动宏」**按钮：调用类似 `record_macro` 的流程，但保存为 `launch.macro`
  并写入 `game.launch_macro` 字段，而非保存到宏库。

### 5.2 录制流程

1. 用户点「录制启动宏」
2. 提示："3 秒后开始录制，请先手动打开游戏平台并定位到游戏图标页面"
3. 倒计时后开始录制
4. 用户点击游戏图标 → 等待游戏启动 → 按 F7 停止
5. 弹出编辑器确认
6. 保存为 `macros/<game_id>/launch.macro`，写入 `game.launch_macro`

### 5.3 游戏详情显示 launch_macro

详情信息列新增：
- `启动宏：{game.launch_macro or '无'}`

编辑对话框新增 `launch_macro` 字段（可手填路径，或留空用录制按钮自动填入）。

## 6. 兼容性

| 场景 | 处理 |
|---|---|
| 旧配置无 launch_macro | 默认空字符串，走原有 launch_file 直接启动，行为不变 |
| launch_macro 为空 | 跳过宏播放阶段，直接走原有流程 |
| launch_macro 文件不存在 | 返回失败提示，不继续启动 |
| 启动宏播放超时（60s） | 停止宏，返回失败 |
| 启动宏播放失败（前台校验不通过等） | 返回失败，不继续执行自动化脚本 |
| pre_launch 为空但有 launch_macro | 直接播放宏（假设平台已手动打开） |

## 7. 验收与测试

- 单元测试：`launch_script` 在 `launch_macro` 非空时先播放宏再启脚本（mock MacroPlayer）
- 单元测试：`launch_macro` 为空时行为与原有一致
- 单元测试：`launch_macro` 文件不存在时返回失败
- 单元测试：`_play_launch_macro` 同步等待播放完成
- 手动测试：录制启动宏 → 配置 → 启动游戏 → 游戏拉起后执行脚本
- 回归测试：无 launch_macro 的游戏启动行为不变
