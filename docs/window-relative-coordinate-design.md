# 窗口相对坐标改造详细设计

> 状态：设计稿（已修订 v2）  
> 适用版本：总控台 v2.3.0 之后  
> 目标平台：Windows 10/11

## 1. 目标与边界

当前宏录制器记录的鼠标坐标是**屏幕绝对坐标**（来自 `WH_MOUSE_LL` 钩子的 `MSLLHOOKSTRUCT.pt`），回放时用 `MOUSEEVENTF_ABSOLUTE` 发送。这意味着：

- 录制时游戏窗口在屏幕位置 A，点了按钮①
- 下次窗口移到位置 B，回放时鼠标会点到 A 的旧位置，而不是按钮①

本次改造的目标是：**取消勾选「绝对坐标」时，录制窗口相对坐标并支持窗口移动后准确定位**。

不覆盖的场景：
- 窗口尺寸变化（已有 `window_width`/`window_height` 校验拦截）
- 分辨率变化（已有 `screen_width`/`screen_height` 校验拦截）
- DPI 变化（已有 `dpi` 校验拦截）
- 多显示器跨屏拖拽（窗口桌面整体迁移，需记录目标显示器索引，后续版本）

## 2. 现状与难点

### 2.1 当前坐标流

```
录制钩子 MSLLHOOKSTRUCT.pt
       ↓ 屏幕绝对像素 (x=1200, y=800)
record_mouse(x, y)
       ↓
┌─ absolute_mode=True  ─────────────────────┐
│ MacroAction(x=1200, y=800, relative=False) │ → 存文件
└───────────────────────────────────────────┘
       ↓
┌─ absolute_mode=False  ────────────────────┐
│ MacroAction(x=dx, y=dy, relative=True)     │ → 鼠标相对位移
└───────────────────────────────────────────┘
```

### 2.2 现有窗口信息缺口

| 已有字段 | 用途 | 缺少字段 |
|---|---|---|
| `screen_width/screen_height` | 校验屏幕分辨率 | `window_left/window_top` 窗口客户区在屏幕上的位置 |
| `window_width/window_height` | 校验窗口客户区尺寸 | — |
| `dpi` | 校验 DPI | — |
| `target`(进程名/类名/标题) | 身份校验 | — |

### 2.3 涉及的模块

| 模块 | 改动量 | 风险 |
|---|---|---|
| `macro_engine/models.py` | 3 个字段（MacroMeta） | 低，向后兼容 |
| `macro_engine/window_guard.py` | WindowInfo + describe() | 低 |
| `macro_engine/recorder.py` | record_mouse 坐标转换分支 + compress_mouse_moves 语义分支 | 中，需区分坐标语义 |
| `macro_engine/player.py` | _send 坐标还原分支 + start 窗口位置校验 | 中 |
| `macro_service.py` | finish_recording 透传窗口位置 + begin_recording 注入 origin | 低 |
| `app_ui/main_window.py` | 开关提示文字、录制前检测 | 低 |
| `app_ui/macro_editor_dialog.py` | 参数列按坐标语义显示 | 低 |

## 3. 数据模型变更

### 3.1 MacroMeta 新增字段

```python
@dataclass
class MacroMeta:
    ...
    window_left: int = 0          # 录制时窗口客户区左上角 X（屏幕坐标）
    window_top: int = 0           # 录制时窗口客户区左上角 Y（屏幕坐标）
    coordinate_mode: str = "absolute"  # "absolute" | "window_relative"
```

已有宏文件缺失这三个字段时分别默认 `0/0/"absolute"`，`mode` 仍为 `foreground`，不影响加载和运行。

### 3.2 WindowInfo 新增字段

```python
@dataclass
class WindowInfo:
    ...
    window_left: int     # 客户区左上角 X（GetClientRect + ClientToScreen 计算）
    window_top: int      # 客户区左上角 Y
```

### 3.3 MacroAction.relative 与 coordinate_mode 的关系

> ⚠️ **v1 设计稿曾用 `window_left != 0 || window_top != 0` 推断坐标语义，修订为不可靠**：
> 游戏窗口停在屏幕左上角（0,0 附近）时会被误判。v2 改用**显式字段**。

| coordinate_mode | MacroAction.relative | 含义 |
|---|---|---|
| `"absolute"` | `False` | 屏幕像素坐标，直接 `MOUSEEVENTF_ABSOLUTE` |
| `"window_relative"` | `True` | 客户区像素偏移，还原时 + 当前窗口位置 |

**向后兼容**：旧 `.macro` 文件无 `coordinate_mode` 字段 → 默认 `"absolute"`。

- 旧文件且 `MacroAction.relative == True`：仍按**鼠标相对位移**回放（`MOUSEEVENTF_MOVE`，dx/dy）。
  这类「鼠标相对位移」录制模式在新版 UI 中不再提供新建入口，但已录制的旧宏继续按原语义回放，不破坏行为。
- 旧文件且 `MacroAction.relative == False`：屏幕绝对坐标，行为不变。
- 新文件 `coordinate_mode == "window_relative"`：`relative == True` 解释为客户区像素偏移。

判断规则（回放时）：

```python
def _is_window_relative(action: MacroAction, meta: MacroMeta) -> bool:
    # 仅当显式声明窗口相对模式且该动作为相对坐标时，按窗口相对还原
    return meta.coordinate_mode == "window_relative" and action.relative
```

旧文件 `relative=True` 但 `coordinate_mode == "absolute"` → 走鼠标相对位移分支，与历史行为一致。

## 4. 改造步骤

### Phase 1：记录与校验窗口位置

#### 4.1 WindowGuard.describe() 获取窗口位置

```python
def describe(self, handle: int) -> WindowInfo | None:
    ...
    # 获取窗口客户区左上角屏幕坐标：ClientToScreen 把客户区 (0,0) 转为屏幕坐标
    point = wintypes.POINT(0, 0)
    if not self.user32.ClientToScreen(handle, ctypes.byref(point)):
        window_left, window_top = 0, 0
    else:
        window_left, window_top = point.x, point.y
    ...
    return WindowInfo(..., window_left=window_left, window_top=window_top)
```

注意：`GetClientRect` 的 left/top 对顶层窗口恒为 0，因此直接对 `(0,0)` 调 `ClientToScreen` 即可，
无需先取客户区矩形。

#### 4.2 MacroService.finish_recording() 写入窗口位置与坐标模式

在构造 `MacroMeta` 时写入新字段，坐标模式由录制器开关推导：

```python
mode = "window_relative" if not self.recorder.absolute_mode else "absolute"
macro = Macro(MacroMeta(
    ...
    window_left=target.window_left,
    window_top=target.window_top,
    coordinate_mode=mode,
), actions)
```

#### 4.3 MacroPlayer.start() 增加窗口位置校验（绝对模式）

仅在 `coordinate_mode == "absolute"` 时校验：录制宏用了绝对坐标，当前窗口左上角与录制时
偏差超过阈值（默认 50px）则拒绝运行：

```python
if macro.meta.coordinate_mode == "absolute" and macro.meta.window_left | macro.meta.window_top:
    if abs(info.window_left - macro.meta.window_left) > 50 \
       or abs(info.window_top - macro.meta.window_top) > 50:
        return False, "窗口位置已移动，请取消勾选「绝对坐标」重新录制"
```

校验放在 `player.start()` 已有校验之后、起线程之前；不动 `WindowGuard.matches()` 签名，
避免影响身份匹配逻辑。

### Phase 2：录制窗口相对坐标

#### 4.4 Recorder.record_mouse() 新增窗口相对坐标分支

当 `absolute_mode=False` 时，存**窗口客户区相对坐标**（客户区绝对像素，非位移）：

```python
def record_mouse(self, event, x, y, button=None, delta=None):
    if not self.recording or self.paused:
        return
    win_left, win_top = self._window_origin or (0, 0)

    if event == "mouse_move" and not self.record_mouse_move:
        self._previous = (x, y)
        return

    if not self.absolute_mode and (win_left or win_top):
        # 窗口相对坐标：客户区像素偏移（减去窗口客户区左上角屏幕坐标）
        rel_x = x - win_left
        rel_y = y - win_top
        # 抖动过滤：对 mouse_move 保留相邻帧位移阈值，避免事件暴增
        if event == "mouse_move":
            dx, dy = x - self._previous[0], y - self._previous[1]
            if abs(dx) < 8 and abs(dy) < 8:
                self._previous = (x, y)
                return
        self._previous = (x, y)
        self._append(MacroAction(event, self._elapsed(),
                      x=rel_x, y=rel_y, button=button, delta=delta, relative=True))
    elif not self.absolute_mode:
        # 旧版鼠标相对位移（无窗口原点时的兜底，保持历史行为）
        ...（保留原有 dx/dy 逻辑）
    else:
        # 原绝对坐标逻辑
        self._previous = (x, y)
        self._append(MacroAction(event, self._elapsed(), x=x, y=y,
                      button=button, delta=delta, relative=False))
```

#### 4.5 注入 `_window_origin`

`MacroRecorder` 新增 `window_origin` 属性，在 `MacroService.begin_recording()` 时赋值：

```python
# macro_service.py
def begin_recording(self, target_handle=None):
    target = self.guard.describe(target_handle) if target_handle else self.guard.foreground()
    ...
    self.recorder.window_origin = (target.window_left, target.window_top)
    self.recorder.start()
```

`start()` 中应重置 `window_origin = (0, 0)`，避免上一次录制的原点残留。

#### 4.6 compress_mouse_moves() 按坐标语义分支

> ⚠️ **v1 设计稿遗漏，修订补充**：原有压缩逻辑对相邻 `relative=True` 的 `mouse_move`
> 做 `x += action.x` 累加，这是「位移累加」语义。窗口相对坐标是客户区绝对像素，
> 累加会得到错误坐标。

```python
@staticmethod
def compress_mouse_moves(actions, max_interval_ms=16.0):
    result = []
    for action in actions:
        previous = result[-1] if result else None
        if (action.type == "mouse_move" and previous
                and previous.type == "mouse_move"
                and action.time_ms - previous.time_ms <= max_interval_ms):
            if action.relative and previous.relative:
                # 旧版鼠标相对位移：累加 dx/dy
                previous.x = (previous.x or 0) + (action.x or 0)
                previous.y = (previous.y or 0) + (action.y or 0)
                previous.time_ms = action.time_ms
            else:
                # 窗口相对坐标 / 绝对坐标：保留最后一帧，丢弃中间帧
                previous.x = action.x
                previous.y = action.y
                previous.time_ms = action.time_ms
                # button/delta 不适用于 move，保持原值
        else:
            result.append(action)
    return result
```

压缩函数本身无法访问 `MacroMeta.coordinate_mode`，但通过 `relative` 标志区分：
- 两条都 `relative=True` → 位移累加（旧语义）
- 否则 → 取最后一帧（绝对 / 窗口相对语义，二者坐标都是「绝对像素」）

由于窗口相对坐标模式下 `relative=True`，与鼠标位移同标志，这里需额外信号。
**最终方案**：录制器在窗口相对模式下给 `MacroAction.note` 写入标记
（如 `note="window_rel"`），压缩时据此区分；或更稳妥地——窗口相对模式下的
`mouse_move` 不参与压缩（间隔太近的连续移动只在录制期过滤，压缩阶段跳过）。

> 实现时采用后者：窗口相对模式的 `mouse_move` 不压缩（保留全部帧），
> 避免坐标语义混淆。绝对模式与位移模式保持原压缩行为。

### Phase 3：播放窗口相对坐标

#### 4.7 Player._send() 新增窗口相对坐标还原分支

`_send` 由 staticmethod 改为接收 `macro_meta` 与可选的当前窗口原点：

```python
@staticmethod
def _send(action, macro_meta=None, window_origin=None):
    user32 = ctypes.windll.user32
    ...
    elif action.type == "mouse_move":
        if macro_meta and macro_meta.coordinate_mode == "window_relative" and action.relative:
            # 窗口相对坐标 → 还原为屏幕绝对坐标
            win_left, win_top = window_origin or (0, 0)
            abs_x = (action.x or 0) + win_left
            abs_y = (action.y or 0) + win_top
            width, height = max(user32.GetSystemMetrics(0), 1), max(user32.GetSystemMetrics(1), 1)
            user32.mouse_event(0x8001, int(abs_x * 65535 / width),
                               int(abs_y * 65535 / height), 0, 0)
        elif action.relative:
            # 旧版鼠标相对位移
            user32.mouse_event(0x0001, action.x or 0, action.y or 0, 0, 0)
        else:
            # 原绝对坐标
            width, height = max(user32.GetSystemMetrics(0), 1), max(user32.GetSystemMetrics(1), 1)
            user32.mouse_event(0x8001, int((action.x or 0) * 65535 / width),
                               int((action.y or 0) * 65535 / height), 0, 0)
    elif action.type in ("mouse_down", "mouse_up"):
        # 鼠标按下/抬起：窗口相对模式下需先把光标定位到对应坐标
        if macro_meta and macro_meta.coordinate_mode == "window_relative" and action.relative:
            win_left, win_top = window_origin or (0, 0)
            abs_x = (action.x or 0) + win_left
            abs_y = (action.y or 0) + win_top
            MacroPlayer._move_abs(abs_x, abs_y)
        flags = {...}
        user32.mouse_event(flags..., 0, 0, 0, 0)
    ...
```

> ⚠️ **修订补充**：`mouse_down/mouse_up` 在窗口相对模式下也带坐标（`record_mouse`
> 对所有鼠标事件统一存客户区偏移），因此按下/抬起前必须先定位光标，否则点击落在
> 鼠标当前位置而非录制位置。v1 设计稿只处理了 `mouse_move`，遗漏了按下/抬起。

`_play_single` 中每个动作已调用 `guard.foreground()` 取得 `info`，把
`(info.window_left, info.window_top)` 作为 `window_origin` 传入 `_send`，
避免重复调用 `describe`：

```python
def _play_single(self, macro, speed):
    ...
    for index, action in enumerate(macro.actions):
        ...
        info = self.guard.foreground()
        matched, message = self.guard.matches(info, macro.meta.target)
        if not matched:
            ...
        self._send(action, macro.meta, (info.window_left, info.window_top))
        ...
```

## 5. UI 与配置行为

### 5.1 绝对坐标开关提示文字

| 勾选状态 | 开关标签 | 鼠标悬停提示 |
|---|---|---|
| ☑ 绝对坐标（默认） | 绝对坐标 | 坐标锁定到屏幕位置，窗口移动后可能点偏 |
| ☐ 不勾选 | 窗口相对坐标 | 坐标相对窗口客户区，窗口移动后仍可正确定位 |

### 5.2 录制前检测

开始录制时（`_start_delayed_recording`），如果：
- **不勾选「绝对坐标」** → 检测 `recorder.window_origin` 是否已赋值；若前台窗口无法获取
  坐标（窗口句柄失效、`ClientToScreen` 失败返回 0,0），弹警告但允许继续
- **勾选「绝对坐标」** → 不做额外检测，保持现有行为

### 5.3 编辑器中坐标显示

`MacroEditorDialog` 的"参数"列按坐标语义显示（需传入 `coordinate_mode`）：
- 窗口相对坐标显示 `(120, 300)` — 直观的窗口内像素位置
- 鼠标相对位移显示 `dx=10, dy=-5`
- 绝对坐标显示 `(1200, 800)`

区分方式：编辑器构造时接收 `coordinate_mode`，`relative=True` 且
`coordinate_mode == "window_relative"` 显示纯坐标；`relative=True` 且
`coordinate_mode == "absolute"`（旧文件）显示 `dx/dy`。

## 6. 兼容性

| 场景 | 处理 |
|---|---|
| 旧 .macro 文件无 coordinate_mode/window_left/top | 加载时三个字段默认 `"absolute"/0/0`，`relative=True` 按鼠标位移回放 |
| 旧文件 + 窗口移动后播放（绝对模式） | `start()` 窗口位置校验不通过则阻止（见 4.3）；旧文件无 window_left 时校验跳过，保持原行为 |
| 新文件在旧版本播放 | 旧版忽略额外字段；窗口相对坐标会被旧版按「鼠标相对位移」回放导致偏移——属可接受降级，提示用户升级即可 |
| 不勾选绝对坐标 + 窗口在录制期间被拖动 | 窗口位置在录制开始时固定，拖动后坐标偏移以录制起点为基准。可接受，建议用户录制期间不移动窗口 |
| 鼠标相对位移（旧录制模式） | 新版 UI 不再提供新建入口；已录制的旧宏继续按原语义回放，不破坏行为 |

## 7. 验收与测试

- 单元测试：`WindowGuard.describe()` 返回正确的 `window_left/window_top`
- 单元测试：`record_mouse(absolute_mode=False)` 存储窗口相对坐标（`x = screen_x - win_left`）
- 单元测试：`_send(coordinate_mode="window_relative", relative=True)` 还原为
  `action.x + win_left` 的屏幕坐标
- 单元测试：旧 .macro 文件（无 coordinate_mode）的 `relative=True` 按鼠标位移处理
  （`MOUSEEVENTF_MOVE`，不查窗口位置）
- 单元测试：`compress_mouse_moves` 窗口相对模式不累加坐标（保留最后一帧或跳过压缩）
- 单元测试：新文件 `coordinate_mode="absolute"` + `relative=False` 行为与原绝对坐标一致
- 单元测试：`start()` 绝对模式窗口位置偏差 > 50px 时拒绝运行
- 手动测试：窗口移动到不同位置后回放相对坐标宏，点击位置正确
- 手动测试：绝对坐标宏 → 窗口移动 → 阻止运行，提示正确
- 回归测试：绝对坐标宏行为不变；旧鼠标位移宏回放行为不变
