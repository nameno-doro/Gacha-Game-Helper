# MuMu 模拟器录制脚本集成详细设计

> 状态：设计稿（已修订 v2）  
> 适用版本：总控台 v2.3.0 之后  
> 目标平台：Windows 10/11

## 1. 目标与边界

引导用户使用 MuMu 模拟器自带的「操作录制」功能录制游戏脚本（`.mmor` 格式），自动发现这些
脚本并纳入总控台的游戏库与调度系统。用户可在总控台一键执行 MuMu 内游戏的日常操作，无需启动
额外工具。

包含：
- 自动检测 MuMu 模拟器安装与运行状态
- 扫描 MuMu 录制脚本目录，按游戏包名匹配已添加的游戏
- 通过 `nemu-vcontrolmanager.dll` 回放触摸事件（时序精度有保障，无需前台窗口）
- 与现有调度器集成（复用 MuMu 组预启动/自动关闭逻辑）

不包含：
- 修改或增强 MuMu 的录制功能（只消费已有 `.mmor` 脚本）
- 将 `.mmor` 转换为 `.macro` 格式（两种格式并存，分别面向不同运行环境）

> ⚠️ **v2 修订**：v1 原方案用 `adb shell input tap` 逐条回放，每条 tap 启动一个 adb 进程，
> 延迟约 100-300ms，无法还原 `.mmor` 毫秒级 `timing`。v2 改用 MuMu 自带的
> `nemu-vcontrolmanager.dll`（VControl 脚本引擎），由 MuMu 内部播放器执行脚本，时序精度有保障。

## 2. 现状与调研

### 2.1 安装目录发现

MuMu 的安装信息存储在 `%APPDATA%\Netease\MuMuPlayer\install_config.json` 中：

```json
{
  "product": {
    "install_dir": "D:\\mumu\\MuMuPlayer",
    "series": "12.0"
  },
  "exe_name": {
    "player": "MuMuPlayer",
    "manager": "MuMuManager",
    "multi_player": "MuMuNxMain"
  }
}
```

### 2.2 脚本文件位置与格式

MuMu 录制脚本存储在 `%APPDATA%\Netease\MuMuPlayer\data\gameScript\`，文件扩展名 `.mmor`。

```json
{
  "actions": [
    {
      "data": "press_rel:(0.0666667,0.47685)",  // 归一化比例坐标
      "extra1": "1",
      "timing": 2076,                           // 距上一动作的毫秒数
      "type": "touch"
    },
    {
      "data": "release",
      "extra1": "1",
      "timing": 126,
      "type": "touch"
    }
  ],
  "info": {
    "create_time": 1759071268504,
    "package_name": "com.feimo.hazeworld.mumu",
    "resolution_x": 1920,
    "resolution_y": 1080,
    "total_running_time": 10927
  }
}
```

关键特征：

| 特征 | 说明 |
|---|---|
| 坐标系统 | **归一化比例**：`press_rel:(0.0667, 0.4769)` 表示 `(x/1920, y/1080)`——与分辨率无关 |
| 触摸事件 | `touch` 类型，含 `press_rel:`（按下+坐标）和 `release`（抬起） |
| 非触摸事件 | `vcontrol` 类型，用于检测应用、等待等控制流 |
| 触控点编号 | `extra1` 表示触摸点索引（多点触控） |

> ⚠️ **v2 修订**：v1 示例曾写 `y=1.4769`（>1.0），不符合归一化定义，已更正为 `0.4769`。
> 实现前仍需用真实 `.mmor` 样本验证坐标范围：若存在 y>1.0 的样本，说明 MuMu 坐标并非纯归一化
> （可能含超出屏幕的边界区），届时需把「归一化」改为「相对分辨率的绝对像素/2」等语义。
> **验收前置条件**：用至少 3 个真实 `.mmor` 文件确认 `press_rel` 坐标范围在 [0,1] 区间内。

### 2.3 现有工具链

MuMu 安装目录包含以下可执行文件和库：

| 工具 | 路径 | 用途 |
|---|---|---|
| `MuMuManager.exe` | `{install_dir}\nx_main\` | 管理工具：启动/关闭模拟器、执行 ADB 命令、获取状态 |
| `mumu-cli.exe` | `{install_dir}\nx_main\` | 同上，命令行版 |
| `adb.exe` | `{install_dir}\nx_main\` | 内置 ADB（v2 仅用于连接探测/状态查询，不用于逐条回放） |
| `MuMuNxMain.exe` | `{install_dir}\nx_main\` | 模拟器主界面 |
| `nemu-vcontrolmanager.dll` | `{install_dir}\nx_main\` | **VControl 脚本引擎**（v2 回放核心） |

> **回放方案对比**：
> - ❌ `adb shell input tap`（v1）：每条 tap 启动 adb 进程，延迟 100-300ms，时序失控
> - ❌ `adb` 长连接批量发送：仍受 ADB 往返延迟影响，单次 send 仍数十毫秒
> - ✅ `nemu-vcontrolmanager.dll`（v2）：MuMu 内部脚本引擎，直接在模拟器进程内执行，
>   时序精度由引擎保证，是 `.mmor` 的原生播放器

### 2.4 现有系统的 MuMu 感知

`scheduler.py` 和 `process_manager.py` 已包含 MuMu 专用逻辑（已核对源码确认）：

- `_parse_group_info()` 识别 `concurrent_group` 中的 `mumu` 组（`scheduler.py:22-36`）
- 调度器在第一个 Mumu 任务前自动预启动模拟器（`scheduler.py:340-348`，调 `pre_launch`）
- 所有 Mumu 任务完成后自动关闭模拟器（`scheduler.py:226-241`，调 `process_manager.kill_mumu()`）
- `process_manager.py` 已有 `is_mumu_running()`（`process_manager.py:176`）、
  `kill_mumu()`（`process_manager.py:168`）、`kill_processes_by_prefixes`（`:111`，含 SeDebugPrivilege）

## 3. 架构设计

### 3.1 新增模块

```
总控台根目录/
├── mumu_integration_service.py   ← 新增：Mumu 安装检测、脚本扫描、vm 管理
├── mumu_player.py                ← 新增：VControl DLL 回放引擎
└── docs/mumu-integration-design.md
```

### 3.2 MumuIntegrationService

```python
@dataclass
class MumuScriptEntry:
    """单个 MuMu 录制脚本的信息。"""
    package_name: str     # 游戏包名
    display_name: str     # 显示名称（从文件名或 metadata 提取）
    file_path: str        # .mmor 文件完整路径
    duration_ms: int      # 脚本总时长（info.total_running_time）
    resolution_x: int     # 录制时游戏分辨率宽
    resolution_y: int     # 录制时游戏分辨率高


@dataclass
class MumuInstallation:
    """检测到的 MuMu 模拟器安装信息。"""
    install_dir: Path     # 安装目录
    version: str          # MuMu 版本号
    vm_indexes: list[int] # 已创建的模拟器索引（从 0 开始）
    vcontrol_dll: Path    # nemu-vcontrolmanager.dll 完整路径


class MumuIntegrationService:
    """MuMu 模拟器集成服务：检测、扫描、vm 管理。"""

    def detect_installation() -> MumuInstallation | None
        """检测 MuMu 是否已安装，读取版本、vm 列表、DLL 路径。"""

    def scan_scripts() -> list[MumuScriptEntry]
        """扫描 gameScript 目录，解析所有 .mmor 文件。"""

    def match_game(package_name: str, games: list) -> str | None
        """按包名匹配已添加的游戏，返回 game_id。"""

    def get_vm_list() -> list[int]
        """通过 MuMuManager.exe 查询已创建的模拟器索引列表。"""

    def ensure_vm_running(vm_index: int) -> bool
        """确保指定 vm 已启动，未运行则启动并等待 ADB 就绪。"""
```

> ⚠️ **v2 修订**：
> - `adb_host/adb_port` 字段移除——回放不再走 ADB，改为 `vcontrol_dll` 路径。
> - `input_tap/input_swipe` 等 ADB 命令方法移除——回放由 `MumuVcontrolPlayer` 通过 DLL 执行。
> - vm_index 索引基改为 **从 0 开始**（核对 MuMu 12 实际索引），v1 默认值 1 有误。

### 3.3 MumuVcontrolPlayer

> ⚠️ **v2 修订**：v1 名为 `MumuAdbPlayer`（基于 ADB），v2 改为 `MumuVcontrolPlayer`（基于 DLL）。

```python
class MumuVcontrolPlayer:
    """通过 nemu-vcontrolmanager.dll 回放 .mmor 脚本，无需前台窗口。

    VControl 是 MuMu 内部脚本引擎，.mmor 的原生播放器。通过 ctypes 加载 DLL，
    调用其导出函数把脚本交给引擎执行，时序精度由引擎保证。
    """

    requires_foreground_input = False

    def __init__(self, service: MumuIntegrationService,
                 script: MumuScriptEntry, vm_index: int):
        self.service = service
        self.script = script
        self.vm_index = vm_index
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._dll = None          # ctypes 加载的 DLL 句柄
        self.returncode: int | None = None
        self.error_message: str | None = None

    def start(self) -> tuple[bool, str]:
        """加载 DLL 并在后台线程中回放脚本。"""
        # 1. 加载 nemu-vcontrolmanager.dll
        # 2. 确保目标 vm 已运行（ensure_vm_running）
        # 3. 解析 .mmor → 调用 DLL 导出函数执行
        ...

    def poll(self) -> int | None:
        """调度器查询完成状态。"""
        if self._thread and self._thread.is_alive():
            return None
        return self.returncode or 0

    def terminate(self) -> None:
        """中断回放（调用 DLL 的停止导出函数）。"""
        self._stop.set()
        self.returncode = 1
        self.error_message = "用户停止"
```

> ⚠️ **实现前置条件**：`nemu-vcontrolmanager.dll` 的导出函数签名无公开文档。
> 实现前需用 `dumpbin /exports` 或 Dependency Walker 确认导出符号，并在真机验证调用方式。
> 若 DLL 无法被外部进程直接调用（可能依赖 MuMu 进程上下文），回退方案见 §10。

### 3.4 任务句柄集成

> ⚠️ **v2 修订**：v1 的 `create_task_handle` 引用 `task.script_entry`，但 `TaskRequest`
> 只有 `mumu_script_path: str`，数据流断裂。v2 补齐传递路径。

在 `task_runtime.py` 新增 `MumuScriptHandle`：

```python
class MumuScriptHandle:
    requires_foreground_input = False     # VControl 是后台通道

    def __init__(self, service, script_entry: MumuScriptEntry, vm_index: int):
        self.player = MumuVcontrolPlayer(service, script_entry, vm_index)
        ...

    def start(self): return self.player.start()
    def poll(self): return self.player.poll()
    def terminate(self): self.player.terminate()
```

`TaskRequest` 增加字段（4.1），`MacroService.scheduled_task_requests` 扩展为同时产出
mumu_script 任务（见 4.3），`create_task_handle` 分发：

```python
def create_task_handle(task: object):
    kind = getattr(task, "kind", "script")
    if kind == "macro":
        return MacroTaskHandle(...)
    if kind == "mumu_script":
        # task 携带 script_entry（MumuScriptEntry）与 vm_index
        return MumuScriptHandle(
            service=global_mumu_service,
            script_entry=getattr(task, "script_entry"),
            vm_index=int(getattr(task, "vm_index", 0)),
        )
    return ProcessTaskHandle(task.game, task.task_name)
```

`global_mumu_service` 为模块级单例，在 `task_runtime.py` 顶部懒加载：

```python
_global_mumu_service = None
def _get_mumu_service():
    global _global_mumu_service
    if _global_mumu_service is None:
        from mumu_integration_service import MumuIntegrationService
        _global_mumu_service = MumuIntegrationService()
    return _global_mumu_service
```

## 4. 数据模型变更

### 4.1 TaskRequest 增加 Mumu 字段

```python
@dataclass
class TaskRequest:
    game: object
    task_name: str
    kind: str = "script"                     # "script" | "macro" | "mumu_script"
    macro_path: str = ""
    task_id: str = ""
    loop_count: int = 1
    speed: float = 1.0
    start_pos: tuple[int, int] | None = None
    # MuMu 脚本专用
    script_entry: object = None              # MumuScriptEntry 实例（v2 新增，补齐数据流）
    vm_index: int = 0                        # 从 0 开始（v2 修正，v1 误写 1）
```

> v2 改动：`mumu_script_path: str` 改为 `script_entry: object`（MumuScriptEntry 实例），
> 避免 `create_task_handle` 重新解析 `.mmor`。`MacroService` 构造 TaskRequest 时
> 直接把扫描得到的 entry 挂上去。

### 4.2 配置索引新增 Mumu 条目

```json
{
  "macros": {
    "macros": [
      {
        "id": "daily-claim",
        "game_id": "my-game",
        "name": "日常领取",
        "kind": "mumu_script",
        "file": "苍雾世界(1).mmor",
        "mumu_package": "com.feimo.hazeworld.mumu",
        "vm_index": 0,
        "enabled": true,
        "schedule_enabled": false
      }
    ]
  }
}
```

> v2 新增 `vm_index` 字段（从 0 开始），默认 0。

### 4.3 调度任务产出（v2 补充）

`MacroService.scheduled_task_requests` 当前只处理 `kind="macro"`，需扩展为同时产出
mumu_script 任务：

```python
def scheduled_task_requests(self, games_by_id):
    entries = self.config.load_all()["macros"].get("macros", [])
    enabled = [item for item in entries if item.get("enabled") and item.get("schedule_enabled") ...]
    tasks = []
    for item in enabled:
        if item.get("kind") == "mumu_script":
            # 从配置索引重建 MumuScriptEntry（file 是相对路径）
            entry = self._build_mumu_entry(item)
            if entry is not None:
                tasks.append(TaskRequest(
                    game=games_by_id[item["game_id"]],
                    task_name=item.get("name", "mumu"),
                    kind="mumu_script",
                    task_id=item.get("id", ""),
                    script_entry=entry,
                    vm_index=int(item.get("vm_index", 0)),
                ))
        else:
            # 原有 macro 任务构造
            ...
    return tasks
```

`_build_mumu_entry` 从配置的 `file`（相对路径）+ `mumu_package` 重建 MumuScriptEntry，
或直接解析对应 `.mmor` 文件。这样 `create_task_handle` 拿到的就是完整 entry，无需二次解析。

## 5. UI 与流程

### 5.1 游戏库页面新增「导入 Mumu 录制脚本」

在游戏库页面添加 `SectionCard("Mumu 操作录制", "自动发现 MuMu 模拟器录制的游戏脚本")`：

- **「扫描 Mumu 脚本」**按钮 → 调用 `MumuIntegrationService.scan_scripts()` → 显示发现的脚本列表
- 列表每项展示：`[包名] 脚本名 | 时长 X 秒 | 录制分辨率 1920x1080`
- 点击「添加到游戏库」→ 如果包名已匹配游戏则直接关联；否则引导用户先添加游戏
- 添加时选择目标 vm_index（多开场景）

### 5.2 宏库页面

- 宏库表格增加 `kind = "mumu_script"` 条目，与普通宏并列显示
- 类型列显示「Mumu脚本」徽标
- 运行选中宏 → 走 VControl 回放（Phase 2），不检查前台窗口
- 删除时同步移除配置索引中的条目

### 5.3 添加游戏流程增加 Mumu 关联

在现有「添加游戏」对话框（`QInputDialog.getText`）之后：

1. 输入游戏名称
2. 扫描 Mumu 脚本目录
3. 如果发现未关联的 `.mmor`，提示「发现 MuMu 录制脚本 → 选择关联」
4. 自动填入 `concurrent_group = "mumu模拟器（并行）"`

## 6. 错误处理与可观测性

| 场景 | 用户可见结果 | 调度事件 |
|---|---|---|
| Mumu 未安装 | 扫描按钮置灰，提示「未检测到 MuMu 模拟器」 | — |
| Mumu 未运行 | 执行前自动启动（复用现有 `pre_launch` 逻辑 + `ensure_vm_running`） | `task_start` |
| VControl DLL 加载失败 | 脚本未开始，提示「回放引擎加载失败」 | `mumu_vcontrol_failed` |
| 脚本文件损坏 | 禁用该脚本，提示「.mmor 格式错误」 | `mumu_script_invalid` |
| 回放中用户停止 | 立即停止，不判为成功 | `mumu_stopped` |
| 分辨率不匹配 | 弹窗警告「当前分辨率与录制时不同，坐标可能偏移」，允许继续 | — |

## 7. 实施路线

### Phase 0：安装检测与脚本扫描（预估 0.5 天）

- 新建 `mumu_integration_service.py`
- 实现 `detect_installation()` 和 `scan_scripts()`
- 测试：检测安装目录、解析 `.mmor`、按包名匹配
- **前置**：用真实 `.mmor` 样本验证坐标范围（§2.2 验收前置条件）

### Phase 1：GUI 集成（预估 0.5 天）

- 改 `main_window.py`：游戏库页新增 Mumu 扫描卡片
- 改 `main_window.py`：宏库页展示 Mumu 脚本条目
- 发现→添加→展示全链路可用（手动播放跳转到 MuMu 界面执行）

### Phase 2：VControl 回放引擎（预估 1.5 天）

> v2 工时上调：DLL 导出函数需逆向确认，比 ADB tap 复杂。

- 新建 `mumu_player.py`
- `dumpbin /exports nemu-vcontrolmanager.dll` 确认导出符号
- 实现 `_load_dll()` 和 `_play()`
- 新建 `MumuScriptHandle`，集成到 `create_task_handle()`
- 真机验证回放时序

### Phase 3：调度集成（预估 0.5 天）

- 改 `scheduler.py`：`kind == "mumu_script"` 分发和互斥规则（见 §8）
- 改 `MacroService.scheduled_task_requests`：产出 mumu_script 任务（见 §4.3）
- 端到端测试：调度完整流程

## 8. 调度互斥规则（v2 新增）

> v1 只说"改 scheduler 互斥规则"未给规则，v2 补齐。

`mumu_script` 的 `requires_foreground_input = False`，不占用前台，不触发 macro 的全局独占。
但需新增 vm 级互斥：

- **同 vm_index 的多个 mumu_script 互斥**：同一模拟器实例同时只能执行一个脚本，
  否则触摸事件冲突。调度器选候选任务时，若已有同 vm_index 的 mumu_script 在运行，跳过。
- **不同 vm_index 可并行**：多开模拟器各自独立，可并行回放。
- **mumu_script 与 macro 互斥**：macro 全局独占前台输入，mumu_script 不占前台但属
  MuMu 组，仍受组间互斥约束（已有逻辑：`concurrent_group` 不同则阻塞）。

```python
# scheduler.py step2 候选选择新增检查
if task.kind == "mumu_script":
    task_vm = int(getattr(task, "vm_index", 0))
    for rt in self._running:
        if rt.kind == "mumu_script" and int(getattr(rt, "vm_index", 0)) == task_vm:
            blocked = True
            break
```

`RunningTask` 需新增 `vm_index` 字段或从 `handle` 反查，供互斥判断。

## 9. 兼容性

| 场景 | 处理 |
|---|---|
| 无 MuMu 安装 | 所有 Mumu 功能隐藏/置灰 |
| MuMu 多开（多个 vm） | `vm_index` 由用户选择，默认 0（v2 修正，v1 误写 1） |
| `.mmor` 含多点触控 | `MumuVcontrolPlayer` 交给 VControl 引擎处理 `extra1` 触摸点索引 |
| `.mmor` 含 `vcontrol` 类型 | 由 VControl 引擎原生执行（v2 优势：不再跳过控制流，时序由引擎保证） |
| MuMu 版本升级 | `install_config.json` 结构稳定，向后兼容；DLL 导出符号变更需重新验证 |

## 10. 回退方案（v2 新增）

若 `nemu-vcontrolmanager.dll` 无法被外部进程直接调用（依赖 MuMu 进程上下文、导出符号
不可用、调用约定不明等），回退方案：

1. **调用 `MuMuManager.exe` 的脚本执行子命令**（若有），通过子进程方式驱动，比 ADB tap
   更接近内部通道。
2. **ADB 长连接批量发送**：作为最后兜底，单条 send 仍有延迟但比逐条 tap 强。
3. **不自动回放，仅跳转 MuMu 界面手动播放**：用户在 MuMu 内点击播放按钮，总控台只负责
   脚本发现与调度触发，不承担时序保证。此为最低保障，应向用户明示「自动回放不可用，请手动播放」。

## 11. 验收与测试

- 单元测试：`scan_scripts()` 正确提取坐标、时间戳、动作类型
- 单元测试：安装检测在 Mumu 存在/不存在时返回正确结果
- 单元测试：`TaskRequest` 携带 `script_entry` 与 `vm_index` 正确透传到 handle
- 集成测试：Mumu 任务与普通脚本任务共存于调度队列
- 集成测试：同 vm_index 互斥、不同 vm_index 可并行（§8）
- 手动测试：扫描→添加→回放全链路（真机）
- 手动测试：Mumu 组预启动→执行→自动关闭
- 手动测试：窗口移动不影响 mumu_script 回放（后台通道）
- 回归测试：现有脚本和宏任务不受影响
- **前置验收**：至少 3 个真实 `.mmor` 坐标范围在 [0,1]（§2.2）
- **前置验收**：`dumpbin /exports` 确认 DLL 导出符号可调用（§3.3）
