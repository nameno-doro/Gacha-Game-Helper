# 宏录制器集成详细设计

> 状态：设计稿  
> 适用版本：总控台 v2.2.0 之后  
> 目标平台：Windows 10/11

## 1. 目标与边界

当游戏没有可用的现成脚本时，用户可在总控台内录制键盘和鼠标操作，保存为绑定该游戏的自定义宏，并像普通任务一样加入调度或定时任务。

宏只模拟前台输入，不读取或修改游戏内存、文件或网络请求。它适合画面、分辨率、按键布局稳定的重复操作；不承诺后台执行、跨显示器或跨分辨率稳定运行。

首版不提供无限循环宏的计划任务。手动试运行可选有限循环，调度运行固定为一次，避免输入失控。

## 2. 现状与难点

外部录制器已经具备 Win32 低级键鼠钩子、`SendInput` 回放、速度控制、暂停、动作压缩及 `.macro` JSON 文件。其模型含动作时间戳、相对或绝对坐标、目标窗口标题和动作备注。

直接复用会有以下缺口：

| 难点 | 风险 | 设计处理 |
| --- | --- | --- |
| 回放依赖前台焦点 | 输入可能落到错误窗口 | 回放前和执行中持续校验窗口身份，失败立即停止 |
| 绝对坐标依赖分辨率/DPI | 点击位置漂移 | 保存屏幕和窗口尺寸、DPI；不匹配时拒绝运行 |
| 总调度仅管理子进程 | 宏没有 `Popen` 可轮询 | 抽象统一运行任务句柄 |
| 全局热键与录制内容冲突 | 控制键被录入，无法紧急停止 | 预留控制组合键，回放期始终监听 ESC |
| 同时运行多个宏或前台脚本 | 鼠标键盘相互干扰 | 引入全局前台输入锁，宏任务强制互斥 |

## 3. 模块与接口

新增 `macro_engine/`，只放可复用业务逻辑，不包含任何 Tkinter 或 PySide6 代码：

```text
macro_engine/
  models.py       Macro, MacroMeta, MacroAction, WindowSignature
  recorder.py     低级输入钩子和录制动作流
  player.py       SendInput 回放、取消和焦点校验
  storage.py      .macro 格式的读写和格式迁移
  window_guard.py Win32 窗口、DPI、显示器身份校验
  runtime.py      MacroRuntime，适配总调度的任务句柄
```

保留外部录制器已验证的动作 JSON 兼容性；新增字段均可选，旧文件导入后标记为“需要绑定窗口”，不得直接进入定时调度。

### 3.1 数据模型

`MacroMeta` 必须包含：`id`、`name`、`game_id`、`created_at`、`updated_at`、`target`、`recording_display`、`window_size`、`dpi`、`mode`、`action_count`、`duration_ms`。其中 `mode` 首版仅允许 `foreground`。

`WindowSignature` 包含窗口标题正则、进程名、窗口类名和可选可执行文件路径。运行时必须至少匹配进程名与标题或类名之一。`MacroAction` 沿用 `key_down`、`key_up`、`mouse_move`、`mouse_down`、`mouse_up`、`mouse_scroll` 和毫秒时间戳。

宏正文存于 `macros/<game_id>/<macro_id>.macro`；索引和任务可见性存于 `config/macros.json`。`games.json` 只保存游戏资料，不嵌入动作数组。

```json
{
  "schema_version": 1,
  "macros": [{
    "id": "daily-clicks",
    "game_id": "my-game",
    "name": "日常领取",
    "file": "macros/my-game/daily-clicks.macro",
    "enabled": true,
    "schedule_enabled": false
  }]
}
```

### 3.2 调度接口

将 `TaskRequest` 扩展为 `kind: script | macro`，并增加 `task_id` 与 `display_name`。调度器不再直接假定任务由 `subprocess.Popen` 表示，而是持有 `TaskHandle`：

```text
TaskHandle.start() -> StartResult
TaskHandle.poll() -> running | succeeded | failed | stopped
TaskHandle.stop(reason) -> None
TaskHandle.elapsed_seconds -> float
TaskHandle.error_message -> str | None
```

现有脚本由 `ProcessTaskHandle` 包装，宏由 `MacroTaskHandle` 包装。调度器沿用队列、超时、事件和完成通知逻辑，不感知具体执行方式。

宏任务要求 `requires_foreground_input=true`。调度器在此类任务运行期间禁止启动任何其他需要前台输入的任务；首版把所有宏视为跨组独占任务。停止调度、超时、应用退出都必须调用 `TaskHandle.stop()`，后者同时请求回放线程停止并释放输入锁。

## 4. 录制与回放流程

1. 用户在“游戏库”选中一个可执行游戏，点击“录制宏”。
2. 程序列出当前可见窗口，用户选择目标窗口；系统读取进程、窗口类、客户区尺寸、显示器和 DPI。
3. 用户点击开始录制后切换至游戏。控制组合键不写入动作；录制完成后返回总控台。
4. 编辑器显示动作表、延迟、备注、坐标模式和预估时长。保存前执行动作顺序和按键成对校验。
5. 用户可先试运行。试运行前检查目标窗口、显示器、DPI 和客户区尺寸；检查失败只展示修复建议，不发送任何输入。
6. 保存成功后宏出现在该游戏的“自定义宏”任务列表，可单次启动或加入计划。

回放在每个动作前检查取消状态；每 100 毫秒或窗口变化时检查前台窗口。目标窗口失焦、被最小化、身份不匹配、分辨率或 DPI 不匹配、动作文件损坏时立即停止并写入失败原因。ESC 是全局紧急停止键，优先级高于所有回放输入。

默认采用绝对坐标，仅接受录制环境匹配。后续版本可在明确提示“可靠性降低”的前提下支持相对客户区坐标；不得静默缩放绝对坐标。

## 5. UI 与配置行为

“宏库”页面提供按游戏筛选的宏列表、状态、动作数、时长、最近运行结果和启用开关。高频操作为录制、试运行、编辑、复制、删除和加入计划；删除先移入回收备份，再删除索引。

游戏没有脚本时，添加游戏流程显示“录制自定义宏”入口。此路径只要求用户确认游戏窗口；启动文件、进程名和窗口特征尽量由扫描结果预填。未通过窗口验证的宏不能开启定时运行。

宏配置写入必须经过统一配置服务：先校验、写入临时文件、替换原文件、保留最近五份备份。正文文件与索引必须作为一个事务处理；任一步失败时恢复原索引并保留未保存录制内容供用户导出。

## 6. 错误处理与可观测性

| 场景 | 用户可见结果 | 调度事件 |
| --- | --- | --- |
| 录制钩子安装失败 | 录制未开始，提示权限或安全软件问题 | `macro_record_failed` |
| 找不到目标窗口 | 不执行，提供重新选择窗口 | `macro_preflight_failed` |
| 运行时失焦 | 立即停止，标出已执行动作数 | `macro_stopped_focus_lost` |
| ESC 停止 | 立即停止，不判为成功 | `macro_stopped_emergency` |
| 超时 | 停止回放并建议缩短宏或提高阈值 | `task_timeout` |
| 宏文件损坏 | 禁用该宏，允许从备份恢复 | `macro_invalid` |

日志只记录宏 ID、游戏 ID、校验结果和动作序号，不记录用户实际按键文本或截图。

## 7. 验收与测试

- 对外部录制器的现有 `.macro` 样例进行加载、保存、再加载兼容测试。
- 单元测试动作压缩、按键配对校验、序列化、窗口签名匹配、DPI/尺寸不匹配拒绝运行。
- 使用 Win32 API mock 测试失焦、ESC、取消、超时和输入锁释放。
- 集成测试脚本任务与宏任务共用队列、停止和完成通知；验证两个宏不会并发执行。
- 手动验证单显示器、多显示器、125%/150% DPI、最小化窗口和录制窗口关闭场景。
