# 🎮 B站游戏更新跟踪器 — 详细设计文档

> 版本：v2.0  
> 关联项目：手游脚本总控台 (`launcher.py`)  
> 状态：设计阶段  
> 更新说明：v2.0 改用 `bilibili-api-python` 库替代自研爬虫，UID 由用户手动配置

---

## 一、概述

### 1.1 目标

通过 B站 官方账号动态，自动跟踪 9 款游戏的版本更新和维护公告，在日历中集中展示，并通过企业微信推送通知用户手动更新游戏。

### 1.2 设计原则

1. **不重复造轮子** — 数据获取层直接使用成熟开源库 `bilibili-api-python`
2. **用户可控** — 所有 B站 UID 由用户手工填写，框架不做自动搜索
3. **轻量集成** — 对现有 `launcher.py` 改动最小化，新增功能以独立模块存在
4. **异步非阻塞** — B站 API 调用全部异步执行，不阻塞 UI 主线程

### 1.3 功能范围

| 功能 | 实现方式 |
|------|---------|
| ✅ B站 UP主动态获取 | `bilibili-api-python` 库的 `user.get_dynamics()` |
| ✅ 维护/更新事件解析 | 关键词匹配 + 正则提取 |
| ✅ 日历窗口展示 | Tkinter Toplevel 独立窗口 |
| ✅ 企业微信推送 | 扩展 `wecom_bot.py` |
| ❌ 自动 UID 搜索 | 取消：用户手工填写 |
| ❌ 自动预下载更新 | 取消：游戏客户端复杂 |
| ❌ 调度器联动跳过 | 取消：本次只做信息展示 |

---

## 二、外部依赖

### 2.1 `bilibili-api-python`

| 项目 | 说明 |
|------|------|
| **PyPI 包名** | `bilibili-api-python` |
| **当前版本** | 17.4.2（2026-06-19 发布） |
| **GitHub** | [Nemo2011/bilibili-api](https://github.com/Nemo2011/bilibili-api)（4.2k stars） |
| **原仓库** | MoyuScript/bilibili-api（已删除），此为其 fork 延续 |
| **许可证** | GPLv3+ |
| **Python** | >= 3.10 |
| **特性** | 全异步、支持 aiohttp/httpx/curl_cffi、400+ API、代理支持 |

**安装**：
```bash
pip install bilibili-api-python httpx
```

> `httpx` 项目已有（`httpx==0.28.1`），直接复用为异步 HTTP 后端。

### 2.2 库能力覆盖

| 需求 | 对应 API | 是否需要登录 |
|------|---------|------------|
| 获取用户动态列表 | `user.get_dynamics()` | 否（公开数据） |
| 获取动态详情 | `dynamic.get_detail()` | 否 |
| 用户信息 | `user.get_user_info()` | 否 |

> 获取游戏官号公开动态**不需要**用户登录（Credential），直接 API 调用即可。
> 但如果遇到反爬（412），可以启用代理或使用 `curl_cffi` 后端。

---

## 三、模块拆分与任务清单

整个功能拆解为 **7 个最小独立任务**：

```
Task 1: 安装依赖 + 快速验证
  └→ Task 2: UID 配置管理
      └→ Task 3: 动态获取模块 (基于 bilibili-api-python)
          └→ Task 4: 事件解析器
              └→ Task 5: 缓存与同步 (BiliTracker 总控)
                  ├→ Task 6: 微信推送扩展
                  └→ Task 7: 日历窗口 UI + Launcher 集成
```

---

## 四、模块详细设计

### Task 1：安装依赖 + 快速验证

**操作**：
```bash
pip install bilibili-api-python httpx
```

**验证脚本** — 确保库能正常工作获取鸣潮官号（UID: `1955897084`）的动态：

```python
# test_bilibili_api.py
import asyncio
from bilibili_api import user

async def main():
    uid = 1955897084  # 鸣潮 B站官号（用户提供）
    u = user.User(uid)
    page = 1
    dynamics = await u.get_dynamics()
    print(f"获取到 {len(dynamics.get('items', []))} 条动态")
    for item in dynamics.get('items', [])[:3]:
        print(f"  - 动态ID: {item.get('id_str', 'N/A')}")
        # 动态内容通常在 modules 中
        modules = item.get('modules', {})
        desc = modules.get('module_dynamic', {}).get('desc', {})
        print(f"    内容: {str(desc.get('text', ''))[:100]}")

asyncio.run(main())
```

**验证标准**：
- 成功安装无报错
- 运行测试脚本后能看到鸣潮的最新动态列表
- 不报 412/权限错误

---

### Task 2：UID 配置管理

**文件**：`config/bili_tracker.json`（新建）

**配置结构**：
```json
{
  "games": {
    "wuthering-waves": { "uid": 1955897084, "name": "鸣潮" },
    "mcca":             { "uid": null, "name": "交错战线" },
    "mag":              { "uid": null, "name": "深空之眼" },
    "cw_world":         { "uid": null, "name": "苍雾世界" },
    "gf2":              { "uid": null, "name": "少女前线2" },
    "doro":             { "uid": null, "name": "胜利女神" },
    "snowbreak":        { "uid": null, "name": "尘白禁区" },
    "endfield":         { "uid": null, "name": "明日方舟：终末地" },
    "nte":              { "uid": null, "name": "异环" }
  },
  "events": {},
  "cache": {
    "last_fetch": null
  }
}
```

> **UID 来源**：由你手动查找每个游戏在 B站的官方账号 UID 填入。
> 查找方式：在 B站 搜索「游戏名 官方」→ 进入主页 → 地址栏 `space.bilibili.com/{UID}`。
> 鸣潮已确认 UID `1955897084`。

**配置读写** — 在 `bili_tracker.py` 中：

```python
class ConfigManager:
    """配置与事件缓存管理"""

    CONFIG_PATH = "config/bili_tracker.json"

    @staticmethod
    def load() -> dict:
        """加载配置，不存在则创建默认"""
        ...

    @staticmethod
    def save(data: dict) -> None:
        """持久化配置"""
        ...

    @staticmethod
    def get_configured_games() -> dict[str, int]:
        """返回 {game_id: uid}，仅含 uid 不为 null 的游戏"""
        ...

    @staticmethod
    def is_any_configured() -> bool:
        """是否至少有一个游戏配置了 UID"""
        ...
```

**验证**：
```bash
python -c "from bili_tracker import ConfigManager; c=ConfigManager.load(); print(c)"
```

---

### Task 3：动态获取模块

**文件**：`bili_tracker.py`（追加）

**设计说明**：直接使用 `bilibili-api-python` 库封装，不做额外爬虫开发。

```python
import asyncio
from bilibili_api import user
from dataclasses import dataclass

@dataclass
class RawDynamic:
    """统一动态数据格式"""
    dynamic_id: str      # B站动态 ID
    uid: int             # UP主 UID
    text: str            # 动态文本内容
    timestamp: int       # 发布时间（unix 时间戳）
    url: str             # 动态链接

class DynamicFetcher:
    """基于 bilibili-api-python 的动态获取器"""

    # 每次最多获取的动态数量
    MAX_DYNAMICS = 30

    @staticmethod
    async def fetch(uid: int, limit: int = 30) -> list[RawDynamic]:
        """获取指定 UID 的最近动态"""
        try:
            u = user.User(uid)
            result = await u.get_dynamics()
            items = result.get("items", [])
        except Exception as e:
            # 如果直接方式失败，尝试用动态模块获取
            from bilibili_api import dynamic as dyn_mod
            try:
                result = await dyn_mod.get_dynamics(uid)
                items = result.get("items", [])
            except Exception as e2:
                raise RuntimeError(f"获取UID {uid} 动态失败: {e} / {e2}")

        dynamics = []
        for item in items[:limit]:
            dyn_id = item.get("id_str") or str(item.get("id", ""))
            modules = item.get("modules", {})
            desc = modules.get("module_dynamic", {}).get("desc", {})
            text = desc.get("text", "")
            timestamp = item.get("timestamp", 0)
            url = f"https://t.bilibili.com/{dyn_id}"

            if dyn_id and text:
                dynamics.append(RawDynamic(
                    dynamic_id=dyn_id,
                    uid=uid,
                    text=text,
                    timestamp=timestamp,
                    url=url,
                ))

        return dynamics
```

**错误处理**：

| 场景 | 处理方式 |
|------|---------|
| 网络超时 | `try-except` 捕获，日志记录，跳过该 UID |
| 412 反爬 | 提示用户配置代理 `request_settings.set_proxy()` |
| UID 不存在 | 库抛出异常，捕获后日志警告该 UID 无效 |
| 动态为空 | 返回空列表，正常处理 |

**验证**：
```bash
python -c "
import asyncio
from bili_tracker import DynamicFetcher
async def t(): dyns = await DynamicFetcher.fetch(1955897084, 3); [print(d.text[:60]) for d in dyns]
asyncio.run(t())
"
```

---

### Task 4：事件解析器

**文件**：`bili_tracker.py`（追加）

与 v1.0 设计一致，不做变化：

```python
@dataclass
class GameUpdateEvent:
    """一条从B站动态中提取的更新/维护事件"""
    game_id: str                    # 游戏英文ID
    event_type: str                 # "maintenance" | "version" | "activity"
    title: str                      # 事件标题
    start_time: datetime | None     # 维护开始/版本发布日期
    end_time: datetime | None       # 维护结束时间
    confidence: float               # 0.0~1.0
    raw_text: str                   # 动态原文
    source_url: str                 # 动态链接
    dynamic_id: str                 # 去重ID
    fetched_at: datetime            # 抓取时间

class EventParser:
    """从原始动态中识别并提取维护/更新事件"""

    MAINTENANCE_KEYWORDS = [
        "停服维护", "停机维护", "更新维护",
        "维护公告", "维护时间", "服务器维护",
    ]
    VERSION_KEYWORDS = [
        "新版本", "版本更新", "全新版本",
        "v", "版本", "资料片",
    ]

    DATE_PATTERNS = [
        r"(\d{1,2})月(\d{1,2})[日号]?\s*(\d{1,2})?[：:时点](\d{2})?\s*[至\-~～]\s*(\d{1,2})月(\d{1,2})[日号]?\s*(\d{1,2})?[：:时点](\d{2})?",
        r"(\d{1,2})月(\d{1,2})[日号]?\s*(\d{1,2})?[：:时点](\d{2})?",
        r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日号]?\s*(\d{1,2})?[：:时]?(\d{2})?",
        r"[约预](?:定于|计于|在)?(\d{1,2})月(\d{1,2})[日号]",
    ]

    @staticmethod
    def parse_all(dynamics: list[RawDynamic]) -> list[GameUpdateEvent]:
        """批量解析，自动去重"""

    @staticmethod
    def parse_one(raw: RawDynamic) -> GameUpdateEvent | None:
        """解析单条"""
        # 关键词匹配 → event_type
        # 正则提取时间
        # 计算置信度
```

**置信度规则**（与 v1.0 一致）：

| 条件 | 置信度 |
|------|--------|
| 维护关键词 + 起止时间 | `1.0` |
| 维护关键词 + 仅开始时间 | `0.8` |
| 版本关键词 + 版本号 + 日期 | `0.9` |
| 仅关键词无时间 | `0.3~0.5` |

**验证**：
```bash
python -c "
from bili_tracker import DynamicFetcher, EventParser
import asyncio
async def t():
    dyns = await DynamicFetcher.fetch(1955897084, 20)
    evts = EventParser.parse_all(dyns)
    for e in evts: print(f'[{e.event_type}] {e.title}')
asyncio.run(t())
"
```

---

### Task 5：缓存与同步

**文件**：`bili_tracker.py`（追加）

```python
class BiliTracker:
    """总控入口，组合获取→解析→缓存→推送的全流程"""

    CACHE_TTL = 24 * 3600  # 24小时缓存

    def __init__(self):
        self.config = ConfigManager.load()
        self._new_events: list[GameUpdateEvent] = []

    async def sync(self, push_callback=None) -> list[GameUpdateEvent]:
        """全量同步：对所有已配置 UID 的游戏执行获取+解析+缓存"""
        # 1. 检查缓存是否过期，未过期跳过
        # 2. 遍历有 UID 的游戏：
        #    a. DynamicFetcher.fetch(uid)
        #    b. EventParser.parse_all(dynamics)
        #    c. 与本机缓存对比，筛选新事件
        #    d. 新事件存入缓存
        #    e. 如有新事件且 push_callback 不为 None，调用
        # 3. 更新 last_fetch
        # 4. 返回新事件列表

    def get_all_events(self) -> list[GameUpdateEvent]:
        """获取所有缓存事件（用于日历展示）"""

    def get_upcoming_events(self, days: int = 7) -> list[GameUpdateEvent]:
        """获取未来 days 天内的事件"""

    def get_active_maintenances(self) -> list[GameUpdateEvent]:
        """获取当前正在进行中的维护"""
```

**命令行入口**：
```bash
python bili_tracker.py --fetch-all
# → 触发全量同步，控制台输出结果
python bili_tracker.py --config
# → 查看/修改 UID 配置
```

---

### Task 6：企业微信推送扩展

**文件**：`wecom_bot.py`（追加方法）

与 v1.0 设计一致：

```python
def push_maintenance_found(game_name, title, start_time, end_time, source_url) -> bool:
    """推送维护公告通知"""
    # 格式：
    # ## 📢 游戏维护通知
    #
    # **🔧 鸣潮**
    # > 1.5版本停服维护
    # > 🕐 7月10日 06:00 - 12:00
    # > [查看详情](source_url)

def push_update_found(game_name, title, date, source_url) -> bool:
    """推送版本更新预告"""
    # 格式：
    # ## 📢 版本更新预告
    #
    # **🎮 鸣潮**
    # > 1.5版本即将上线
    # > 🗓️ 预计 7月10日
    # > [查看详情](source_url)
```

**验证**：
```bash
python -c "
from wecom_bot import push_maintenance_found
push_maintenance_found('鸣潮', '1.5版本停服维护', '7月10日06:00', '7月10日12:00', 'https://t.bilibili.com/xxx')
"
```

---

### Task 7：日历窗口 UI + Launcher 集成

**文件**：`launcher.py`（修改）

**CalendarWindow 类**（与 v1.0 设计一致）：

```python
class CalendarWindow:
    """更新日历独立弹出窗口"""

    WIDTH = 900
    HEIGHT = 600

    def __init__(self, parent: tk.Tk, tracker: BiliTracker):
        self.win = tk.Toplevel(parent)
        self.win.title("📅 游戏更新日历")
        self.win.geometry(f"{self.WIDTH}x{self.HEIGHT}")
        self.win.transient(parent)
        self._center_on_parent(parent)
        self.tracker = tracker
        self._build_ui()
        self._load_events()

    def _build_ui(self):
        """构建界面"""
        # 筛选栏：游戏筛选 + 类型筛选 + 刷新按钮 + 上次更新时间
        # Treeview: 日期 | 游戏 | 类型 | 标题 | 时间窗口 | 置信度
        # 详情区：动态原文 + "在B站查看" 链接
        # 状态栏：共 X 条事件

    def _load_events(self):
        """从 tracker 加载事件"""

    def refresh(self):
        """后台同步后刷新"""
```

**Launcher 集成**（在 `launcher.py` 中）：

修改点：
1. **`_build_ui()`** — header 按钮行追加 `📅 更新日历` 按钮
2. **`__init__()`** 末尾 — 启动后台同步线程
3. **新增方法 `_bg_sync()`** / `_on_new_events()` / `_open_calendar()`

```python
# 导入
from bili_tracker import BiliTracker
from wecom_bot import push_maintenance_found, push_update_found

# __init__ 末尾追加
self._tracker = BiliTracker()
threading.Thread(target=self._bg_sync, daemon=True).start()

# 新增方法
def _bg_sync(self):
    """后台同步 B站动态"""
    ...

def _on_new_events(self, events):
    """新事件处理：推送 + 日志"""
    ...

def _open_calendar(self):
    """打开日历窗口"""
    CalendarWindow(self.root, self._tracker)
```

---

## 五、文件变更清单

| 文件 | 操作 | 说明 |
|------|------|------|
| `bili_tracker.py` | **新建** | ~400 行，核心模块 |
| `config/bili_tracker.json` | **新建** | UID 配置与事件缓存 |
| `wecom_bot.py` | **追加** | +2 方法，约 60 行 |
| `launcher.py` | **修改** | +CalendarWindow + 按钮 + 后台同步，约 280 行 |

## 六、依赖清单

| 依赖 | 用途 | 状态 | 操作 |
|------|------|------|------|
| `bilibili-api-python` | B站 API 封装库 | ❌ 未安装 | `pip install bilibili-api-python` |
| `httpx` | 异步 HTTP 后端 | ✅ 已有 v0.28.1 | 无需操作 |

## 七、错误处理与边界情况

| 场景 | 处理方式 |
|------|---------|
| UID 未配置 | 跳过该游戏，日志提示 |
| UID 无效/不存在 | 捕获异常，日志警告该 UID 无效 |
| 网络超时 | `try-except` 捕获，跳过该 UID，继续处理下一个 |
| B站 412 反爬 | 库自带代理支持，提示用户配置 `request_settings.set_proxy()` |
| 配置文件 JSON 损坏 | 备份损坏文件，生成默认配置 |
| 日历窗口已打开 | `lift()` 前置，不重复创建 |
| `bilibili-api-python` 未安装 | 启动时检测，报清晰安装提示 |

## 八、实施顺序与验证

| 顺序 | Task | 验证方法 |
|------|------|---------|
| 1 | 安装依赖 | `pip install bilibili-api-python httpx` 无报错 |
| 2 | UID 配置 | `bili_tracker.py --config` 显示配置信息 |
| 3 | 动态获取 | 运行测试脚本看到鸣潮最新动态 |
| 4 | 事件解析 | 解析鸣潮动态输出维护/版本事件 |
| 5 | 缓存同步 | `bili_tracker.py --fetch-all` 全流程通过 |
| 6 | 推送扩展 | 收到企业微信测试消息 |
| 7 | UI 集成 | 日历窗口弹出 + 后台同步日志 |

## 九、附录：鸣潮 UID 确认

根据你提供的 UID `1955897084`，确认信息如下：

| 项目 | 值 |
|------|-----|
| 游戏 | 鸣潮 (Wuthering Waves) |
| B站 UID | **1955897084** |
| 空间地址 | `https://space.bilibili.com/1955897084` |
| 获取方式 | 用户自行查找填入 |

其余 8 款游戏的 UID 需要你逐个查找后填入 `config/bili_tracker.json` 的 `games.xxx.uid` 字段，未配置 UID 的游戏自动跳过。
