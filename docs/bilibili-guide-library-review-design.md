# 攻略图本地图库与审核闭环详细设计

> 版本：v1.0  
> 状态：待实现  
> 适用项目：抽卡手游助手  
> 关联模块：`bili_guide_service.py`、`guide_media_extractor.py`、`app_ui/main_window.py`  
> 关联存储：`config/bili_guides.json`、`data/bili_guides/index.json`、`cache/bili_guides/`  
> 实施方式：分两期交付；第一期先形成可用闭环，第二期再完成多游戏、多主题和 UP 主偏好管理

## 1. 背景

当前攻略图模块已经具备以下能力：

- 左侧存在独立“攻略图”一级页面；
- 可按“游戏 + 主题 + 攻略类型”手动查询；
- 可接收日历事件预填的游戏、主题和“一图流”类型；
- 可从 B 站动态、综合搜索结果、视频简介图片和评论图片生成候选；
- 手动查询具有 24 小时结果缓存；
- 图片原文件会下载到 `cache/bili_guides/`；
- 候选、作者、查询和触发状态会写入 `data/bili_guides/index.json`；
- 候选已有 `candidate`、`confirmed`、`hidden`、`failed` 四种状态；
- 作者配置已有 `discovered`、`preferred`、`blocked` 三种状态。

但当前页面仍是文本候选列表，只显示状态、分数、作者、来源和匹配理由，没有直接显示已经下载的图片，也没有向用户提供确认、排除、恢复和作者偏好操作。因此，现有能力停留在“抓取并记录候选”，尚未形成“查看—判断—沉淀—复用”的完整工作流。

本设计把攻略图模块逐步升级为本地攻略图库：

1. 第一期解决“图片看得见、结果能确认、错误能排除、以后能重新查看”。
2. 第二期解决“多游戏、多角色规模化管理，以及利用人工确认结果形成可控的 UP 主偏好”。

## 2. 设计目标

### 2.1 用户目标

- 用户打开攻略图页面即可查看已缓存的图片，不必再次访问 B 站。
- 用户能快速区分待验证、已确认、已排除和抓取失败的内容。
- 用户确认错误图片后，系统在后续抓取中不再反复生成同一候选。
- 用户确认好用图片后，系统长期保留本地文件，并记录该 UP 主的有效贡献。
- 同一游戏下有多个角色、武器、配队主题时，页面仍能快速定位和浏览。
- 同一图片适用于多个主题或多个游戏时，不重复保存原图。

### 2.2 工程目标

- 保持现有 B 站抓取接口、24 小时查询缓存和日历自动任务可用。
- 所有审核操作持久化，重启后状态不丢失。
- 索引升级可从当前 `schema_version: 1` 无损迁移。
- 缩略图与原图分离，长图不会拖慢列表布局。
- 删除或清理缓存时只操作攻略模块已登记的文件。
- 作者偏好必须由用户明确确认，不能因一次候选命中就自动信任。

### 2.3 非目标

- 不在本设计中增加 OCR、图像内容识别或自动判定攻略正确性。
- 不自动把图片发布、同步到云端或跨设备共享。
- 不绕过 B 站登录、风控、验证码或访问限制。
- 不把“确认图片好用”等同于“该 UP 主永久可信”。
- 第一期不实现复杂标签编辑、批量重分类和完整作者中心。

## 3. 核心设计决策

### 3.1 页面是“本地图库”，查询只是入口

攻略图页面的主要职责从“展示一次查询结果”调整为“持续展示本地保存的攻略资料”。查询结束后只负责把新候选加入图库；切换页面、切换游戏或重启程序时，页面均从本地索引重新加载。

### 3.2 审核结果是持久状态，不是临时 UI 状态

用户执行“确认好用”“排除”“恢复待验证”后，必须立即原子写入索引。后续抓取、缓存清理和页面过滤都以持久状态为准。

### 3.3 排除同时记录内容指纹和来源证据

只把候选状态改成 `hidden` 不能阻止同一图片通过另一条评论、另一个查询或另一个来源再次出现。排除时需登记：

- 原图 SHA-256；
- 感知哈希；
- B 站来源类型和来源 ID；
- 图片原始 URL；
- 排除原因和时间；
- 排除作用域。

后续生成候选前先检查排除记录，命中后跳过写入候选列表，并记录一次可诊断的跳过计数。

### 3.4 确认图片与信任作者分开

“确认好用”只表示当前图片对当前游戏和主题有效。作者的 `successful_candidates` 增加一次，但作者仍保持 `discovered`。

只有用户额外执行“设为优先 UP 主”或“确认并信任该 UP 主”，才将作者状态改为 `preferred`。系统可以在作者累计产生至少 2 个已确认攻略且排除率较低时给出建议，但不得自动修改偏好。

### 3.5 列表使用缩略图，详情使用原图

原图可能是超长一图流，例如 1080×15500。列表不直接解码和绘制完整原图，而是加载固定尺寸缩略图；用户点击卡片后在详情查看器中按宽度缩放、纵向滚动查看原图。

## 4. 分期总览

| 能力 | 第一期：本地图库与审核闭环 | 第二期：偏好与规模化管理 |
|---|---|---|
| 本地图片预览 | 实现 | 优化 |
| 待验证/已确认筛选 | 实现 | 保留 |
| 确认、排除、恢复 | 实现 | 增加批量操作 |
| 排除后阻止重复抓取 | 实现 | 扩展全局与作用域规则 |
| 确认结果保护缓存 | 实现 | 增加收藏和归档策略 |
| 按游戏读取 | 实现 | 增加跨游戏总览 |
| 按主题分组 | 基础分组 | 主题中心、别名合并、重分类 |
| 作者成功计数 | 实现基础计数 | 作者中心、质量统计和偏好建议 |
| 优先/屏蔽 UP 主 | 详情内基础操作 | 完整管理页面 |
| 查询历史 | 保留现有数据 | 可视化、复用和清理 |
| 资产与主题关系 | 兼容现有候选结构 | 拆分资产和攻略归属 |

---

# 第一期：本地图库与审核闭环

## 5. 第一期范围

第一期以最少的数据结构变化完成以下闭环：

1. 页面直接显示本地攻略图缩略图。
2. 点击缩略图可打开图片详情。
3. 候选可“确认好用”“排除”“恢复待验证”。
4. 已确认图片受到缓存清理保护。
5. 已排除图片后续抓取时跳过。
6. 页面按当前游戏和主题分组读取全部本地记录。
7. 确认图片后更新作者成功候选计数。
8. 日历自动抓取和手动查询产生的结果进入同一个本地图库。

## 6. 第一期信息架构

攻略图页面保持单一一级导航，页面内部采用以下结构：

```text
攻略图
├─ 查询栏
│  ├─ 游戏选择
│  ├─ 主题输入
│  ├─ 攻略类型
│  └─ 查询攻略
├─ 状态筛选
│  ├─ 全部可见
│  ├─ 待验证
│  ├─ 已确认
│  └─ 抓取失败
├─ 本地图库
│  ├─ 主题分组标题
│  └─ 双列攻略卡片
└─ 图片详情弹窗
   ├─ 可滚动原图
   ├─ 游戏、主题、作者、时间和评分
   ├─ 匹配理由
   ├─ 打开 B 站来源 / 打开原图
   └─ 确认好用 / 排除 / 恢复待验证
```

页面默认状态：

- 默认选择游戏库中的第一个启用游戏，或恢复上次选择的游戏；
- 默认筛选“全部可见”；
- `hidden` 候选不进入默认列表；
- 当前游戏没有记录时显示空状态，并保留查询栏；
- 打开页面和切换游戏只读取本地索引，不访问 B 站。

## 7. 第一期页面布局

### 7.1 查询栏

复用现有控件：

- 游戏选择；
- 主题输入；
- 攻略类型；
- “查询攻略”按钮。

新增行为：

- 查询期间不清空当前图库，只在顶部显示“正在查询”状态；
- 查询完成后刷新当前游戏本地图库；
- 部分成功和失败信息继续写入“运行日志”页；
- 查询失败不替换已存在的本地图片；
- 日历跳转后仍只预填，不自动发起网络请求。

### 7.2 状态筛选

第一期提供四个筛选项：

| 筛选 | 包含状态 |
|---|---|
| 全部可见 | `candidate`、`confirmed`、`failed` |
| 待验证 | `candidate` |
| 已确认 | `confirmed` |
| 抓取失败 | `failed` |

已排除内容放在详情操作后的撤销提示中，并在页面右上角提供“查看已排除”入口。进入该模式后只显示 `hidden`，每条记录提供“恢复待验证”。

### 7.3 主题分组

第一期继续使用候选现有的 `subject_names`，不要求用户先维护完整角色库。

分组规则：

1. 过滤出当前 `game_id` 的候选；
2. 取 `subject_names` 中第一个非空值作为主主题；
3. 没有主题时归入“未分类”；
4. 同一主题名称去除首尾空格后精确合并；
5. 组内按“已确认优先、评分降序、发布时间降序”排列；
6. 分组按最近更新时间降序排列。

第一期不自动合并“秧秧”“秧秧攻略”等近似主题，避免误合并。别名归并在第二期实现。

### 7.4 攻略卡片

桌面宽度允许时使用双列卡片；窄窗口退化为单列。每张卡片包含：

- 固定高度缩略图；
- 状态徽标；
- 主主题；
- 攻略类型或来源类型；
- 作者名称；
- 评分；
- 发布时间；
- “查看”主操作；
- 根据状态显示“确认好用”或“恢复待验证”；
- 更多菜单中的“排除”和“打开来源”。

超长图缩略图使用顶部裁切加“长图”标记，不把整张长图压缩到无法辨认。图片加载失败时显示占位图和失败原因，不阻塞其他卡片。

### 7.5 图片详情

详情视图使用模态对话框或独立详情面板，第一期优先使用模态对话框，减少主窗口结构改动。

图片区：

- 默认按可用宽度缩放；
- 保持原始比例；
- 纵向滚动；
- 不自动放大超过原图宽度；
- 支持“100%”“适合宽度”；
- 本地文件不存在时显示“本地预览已丢失”，并提供“打开原图 URL”；
- 不因打开详情自动重新下载。

信息区：

- 游戏名；
- 主题列表；
- 来源类型；
- UP 主名称和 UID；
- BVID/动态 ID/评论 ID；
- 发布时间和抓取时间；
- 匹配分数与理由；
- 当前审核状态；
- 抓取失败原因；
- 来源链接。

## 8. 第一期审核交互

### 8.1 确认好用

用户点击“确认好用”后：

1. 将候选状态改为 `confirmed`；
2. 写入 `reviewed_at`；
3. 写入 `reviewed_by: "local_user"`；
4. 将该图片 SHA 加入缓存保护集合；
5. 将对应作者的 `successful_candidates` 加 1；
6. 记录一次审核事件，避免重复点击重复计数；
7. 卡片移动到“已确认”排序区域；
8. 日志页记录简短操作日志。

重复确认同一候选必须幂等，不重复增加作者计数。

### 8.2 排除

用户点击“排除”时弹出轻量确认框，可选原因：

- 与当前游戏无关；
- 与当前主题无关；
- 不是攻略图；
- 图片错误或不可读；
- 内容过期；
- 其他。

确认后：

1. 将候选状态改为 `hidden`；
2. 写入 `reviewed_at`、`hidden_reason`；
3. 生成或更新排除记录；
4. 从默认图库消失；
5. 提供一次可撤销提示；
6. 后续抓取命中同一排除规则时跳过。

第一期默认排除作用域为“当前游戏”。例如同一张通用图片在另一游戏下出现时仍允许生成候选，避免跨游戏误杀。

### 8.3 恢复待验证

用户从“查看已排除”中点击“恢复待验证”后：

1. 将状态改回 `candidate`；
2. 清除该候选对应的当前游戏排除记录；
3. 保留历史审核事件；
4. 不增加或减少作者成功计数；
5. 立即回到默认可见列表。

### 8.4 从已确认改回待验证

若用户撤销确认：

1. 状态改回 `candidate`；
2. 对应作者成功计数减 1，但不得小于 0；
3. 取消该候选独占的缓存保护；若同一资产仍被其他已确认记录引用则继续保护；
4. 记录撤销事件。

## 9. 第一期数据模型

### 9.1 索引版本

`data/bili_guides/index.json` 从 `schema_version: 1` 升级为 `schema_version: 2`。

保留现有顶层字段并新增 `exclusions` 和 `review_events`：

```json
{
  "schema_version": 2,
  "candidates": {},
  "creators": {},
  "queries": {},
  "triggers": {},
  "queue": [],
  "exclusions": {},
  "review_events": []
}
```

### 9.2 候选扩展字段

在现有 `GuideCandidate` 基础上增加：

```python
asset_sha256: str
image_width: int
image_height: int
thumbnail_path: str | None
guide_intent: str
primary_subject: str
reviewed_at: datetime | None
reviewed_by: str | None
hidden_reason: str | None
confirmed_counted: bool
updated_at: datetime
```

说明：

- `asset_sha256` 使用下载内容的 SHA-256；旧记录可从缓存文件名回填；
- `image_width`、`image_height` 由图片校验阶段写入；
- `thumbnail_path` 指向本地缩略图；
- `guide_intent` 从手动查询或日历默认类型写入；
- `primary_subject` 是第一期展示分组字段，可由 `subject_names[0]` 回填；
- `confirmed_counted` 防止作者成功数重复累计；
- 新增字段均有默认值，旧索引读取不失败。

### 9.3 排除记录

```python
@dataclass
class GuideExclusion:
    exclusion_id: str
    scope: str                 # game
    game_id: str
    candidate_id: str
    asset_sha256: str
    perceptual_hash: str
    source_type: str
    source_id: str
    original_image_url: str
    reason: str
    created_at: datetime
    active: bool = True
```

`exclusion_id` 建议使用：

```text
sha256("game:" + game_id + ":" + asset_sha256)
```

当图片未成功下载、没有 `asset_sha256` 时，退化为：

```text
sha256("game:" + game_id + ":" + source_type + ":" + source_id + ":" + original_image_url)
```

### 9.4 审核事件

第一期保留轻量事件列表，用于幂等计数和后续统计：

```python
@dataclass
class GuideReviewEvent:
    event_id: str
    candidate_id: str
    game_id: str
    author_uid: int
    action: str                # confirm | unconfirm | hide | restore
    reason: str | None
    created_at: datetime
```

事件 ID 使用随机 UUID 或“候选 + 动作 + 时间”的哈希。索引只保留最近 5000 条；超过后按时间删除最旧事件，但候选当前状态不受影响。

## 10. 第一期缓存设计

### 10.1 目录调整

目标目录：

```text
cache/bili_guides/
├─ originals/
│  └─ {sha256}.{ext}
└─ thumbnails/
   └─ {sha256}.webp
```

当前直接位于 `cache/bili_guides/{sha256}.{ext}` 的文件继续可读。迁移时采用惰性迁移：

1. 首次读取旧候选时仍使用旧路径；
2. 生成缩略图时从旧路径读取；
3. 不强制移动旧原图，避免一次性改写和路径失效；
4. 新下载文件写入 `originals/`；
5. 后续提供独立维护任务统一迁移旧文件。

### 10.2 缩略图规格

- 格式：WebP；
- 最大宽度：480 px；
- 最大高度：360 px；
- 保持比例；
- 对超长图生成顶部裁切缩略图；
- 质量：80；
- 文件名使用原图 SHA-256；
- 生成失败不影响原图候选入库。

判断超长图：

```text
height / width >= 3
```

超长图缩略图取顶部最多 `width × 1.5` 的区域后缩放，卡片额外显示“长图”徽标。

### 10.3 缓存保护

- `confirmed` 候选引用的原图和缩略图均为受保护文件；
- 普通候选继续受 `cache_max_mb` 和 `cache_ttl_days` 控制；
- 默认清理不删除受保护文件；
- “清理全部结果”属于显式破坏性操作，必须二次确认，并说明会导致已确认图片只剩元数据和来源链接；
- 同一文件被多个候选引用时，只要其中一个候选为 `confirmed` 就继续保护。

## 11. 第一期服务接口

在 `GuideDiscoveryService` 增加以下接口：

```python
def list_library(
    self,
    *,
    game_id: str,
    statuses: set[str] | None = None,
    subject: str | None = None,
    include_hidden: bool = False,
) -> list[GuideCandidate]

def confirm_candidate(self, candidate_id: str) -> bool

def unconfirm_candidate(self, candidate_id: str) -> bool

def hide_candidate(self, candidate_id: str, reason: str) -> bool

def restore_candidate(self, candidate_id: str) -> bool

def get_candidate(self, candidate_id: str) -> GuideCandidate | None

def ensure_thumbnail(self, candidate_id: str) -> str | None

def is_excluded(
    self,
    *,
    game_id: str,
    asset_sha256: str = "",
    perceptual_hash: str = "",
    source_type: str = "",
    source_id: str = "",
    original_image_url: str = "",
) -> bool
```

兼容要求：

- 保留 `list_candidates()` 和 `set_candidate_status()`，供现有调用和测试继续使用；
- 新 GUI 只调用语义化接口，不直接改索引字典；
- 所有写接口使用同一进程锁和原子 JSON 写；
- 对不存在的候选返回 `False`，不创建空记录；
- 确认、撤销、排除、恢复操作均幂等。

## 12. 第一期抓取链路调整

候选生成顺序调整为：

```text
B 站结果
  → 游戏和攻略文本归属验证
  → 获取直接图片或评论图片
  → 下载并校验图片
  → 计算 SHA-256 / 感知哈希
  → 检查当前游戏排除记录
  → 命中则跳过
  → 未命中则生成/合并候选
  → 生成缩略图
  → 写入索引
```

排除匹配优先级：

1. `game_id + asset_sha256` 精确命中；
2. `game_id + perceptual_hash` 距离不大于 6；
3. 下载失败时使用 `game_id + source_type + source_id + original_image_url`；
4. 不仅凭作者 UID 排除图片；屏蔽作者应使用作者状态功能。

抓取日志增加：

- 本次新增候选数；
- 合并重复候选数；
- 因排除记录跳过数；
- 图片下载失败数；
- 缩略图生成失败数；
- 评论部分失败数。

## 13. 第一期索引迁移

启动 `GuideDiscoveryService` 时执行一次轻量迁移：

1. 未提供 `schema_version` 时按版本 1 处理；
2. 添加 `exclusions`、`review_events`；
3. 为候选补充扩展字段默认值；
4. 从 `local_preview_path` 文件名推导 `asset_sha256`；
5. 从 `subject_names[0]` 推导 `primary_subject`；
6. 从对应查询记录推导 `guide_intent`，无法推导时使用“综合攻略”；
7. 已有 `confirmed` 候选设置 `confirmed_counted: false`，不在迁移时直接增加作者计数，避免无法判断历史是否已计数；
8. 写入前创建索引备份；
9. 迁移失败时保留原文件并回退只读显示，日志页报告错误。

迁移不得删除候选、查询、触发器、队列或作者配置。

## 14. 第一期验收标准

### 14.1 页面

- 打开攻略图页面后可直接看到当前缓存中的图片缩略图；
- 现有“鸣潮—秧秧”长图能显示缩略图，点击后可滚动查看完整本地原图；
- 切换游戏只读取该游戏候选；
- 同一游戏的候选按主主题分组；
- 页面重启后仍显示未排除记录。

### 14.2 审核

- “确认好用”后状态持久化为 `confirmed`；
- 同一候选重复确认不会重复增加作者成功数；
- “排除”后默认列表不再显示；
- “查看已排除”能找到并恢复候选；
- 已排除图片通过另一个查询再次出现时不会重新生成可见候选；
- 撤销确认会正确回退作者成功数。

### 14.3 缓存

- 列表加载缩略图，不直接加载完整长图；
- 已确认图片不被普通容量清理删除；
- 未确认缓存被清理后，候选元数据和来源链接仍保留；
- 本地图片丢失时页面不崩溃，并给出可理解的占位状态。

### 14.4 回归

- 日历“到攻略图页”仍只预填条件，不自动查询；
- 后台日历自动攻略任务不受影响；
- 24 小时手动查询缓存仍生效；
- B 站查询失败继续写入运行日志；
- 兑换码模块行为不发生变化；
- Python 编译检查和完整单元测试通过。

---

# 第二期：UP 主偏好与多游戏规模化管理

## 15. 第二期范围

第二期建立适合长期使用的攻略资料管理能力：

1. 跨游戏总览和单游戏工作区；
2. 主题中心、别名合并和主题重分类；
3. 本地图库、待验证、UP 主偏好、查询记录四个内部标签；
4. 作者有效率、确认数、排除数和最近贡献统计；
5. 用户可控的“优先 UP 主”和“屏蔽 UP 主”；
6. 同一原图只保存一份，但可关联多个游戏、主题和攻略类型；
7. 批量确认、批量排除、批量移动主题；
8. 查询历史复用和缓存维护入口。

## 16. 第二期信息架构

```text
攻略图
├─ 顶部全局栏
│  ├─ 游戏范围：全部游戏 / 指定游戏
│  ├─ 全局搜索
│  └─ 新建查询
├─ 本地图库
│  ├─ 游戏侧栏
│  ├─ 主题筛选
│  ├─ 攻略类型筛选
│  └─ 图片网格
├─ 待验证
│  ├─ 单条审核
│  └─ 批量审核
├─ UP 主偏好
│  ├─ 已发现
│  ├─ 建议关注
│  ├─ 优先
│  └─ 已屏蔽
└─ 查询记录
   ├─ 手动查询
   ├─ 日历触发
   └─ 重新查询 / 删除记录
```

## 17. 多游戏、多主题页面设计

### 17.1 游戏范围

顶部提供“全部游戏”和具体游戏选择：

- “全部游戏”用于查看最近确认、待验证数量和缓存概况；
- 进入具体游戏后才显示主题树和作者偏好；
- 用户上次选择持久化到 UI 状态；
- 跨游戏模式下每张卡必须显示游戏徽标。

### 17.2 主题导航

具体游戏工作区左侧显示主题列表：

```text
全部主题
最近更新
未分类
角色
  ├─ 秧秧
  ├─ 今汐
  └─ ...
武器
配队
版本/活动
```

主题分类可以先由查询的攻略类型和主题来源推导，用户可在详情中手动修正。

为避免角色过多导致侧栏过长：

- 默认只显示有本地攻略记录的主题；
- 提供主题搜索；
- 每个主题显示记录数；
- 最近使用主题置顶；
- 超过 30 个主题时启用懒加载或分页；
- 支持折叠“角色、武器、配队、版本/活动”分组。

### 17.3 图库网格

- 宽屏三列，中等宽度双列，窄窗口单列；
- 卡片只显示一张缩略图和最必要信息；
- 详细来源、理由和审核历史放入详情面板；
- 支持按“最近更新、评分、发布时间、确认时间、作者”排序；
- 支持“已确认、待验证、已排除、失败”组合筛选；
- 大于 200 张图片时采用分页，每页 50 张，避免一次创建大量 Qt 图片控件。

### 17.4 详情侧栏

第二期将模态详情升级为右侧可保持打开的详情面板：

- 切换卡片时保持滚动位置策略可控；
- 可修改游戏归属、主题和攻略类型；
- 可增加同一图片的第二个主题关联；
- 可查看所有来源证据；
- 可查看审核历史；
- 可执行作者偏好操作；
- 可在本地文件管理器中定位原图。

## 18. 第二期资产与攻略归属模型

第一期的 `GuideCandidate` 同时包含“图片文件”和“该图片属于哪个游戏/主题”两类信息。当同一张图适用于多个角色或被多个查询命中时，会产生重复数据。第二期将两者拆分。

`schema_version` 升级为 3，新增：

```json
{
  "schema_version": 3,
  "assets": {},
  "guide_items": {},
  "evidence": {},
  "creators": {},
  "topics": {},
  "queries": {},
  "triggers": {},
  "exclusions": {},
  "review_events": [],
  "queue": []
}
```

### 18.1 图片资产

```python
@dataclass
class GuideAsset:
    asset_id: str              # SHA-256
    perceptual_hash: str
    original_path: str | None
    thumbnail_path: str | None
    original_image_url: str | None
    width: int
    height: int
    content_type: str
    byte_size: int
    first_seen_at: datetime
    last_seen_at: datetime
```

图片资产全局按 SHA-256 去重，只保存一份原图和一份缩略图。

### 18.2 攻略归属

```python
@dataclass
class GuideItem:
    guide_id: str
    asset_id: str
    game_id: str
    topic_ids: list[str]
    guide_intent: str
    status: str                # candidate | confirmed | hidden | failed
    score: float
    reviewed_at: datetime | None
    hidden_reason: str | None
    created_at: datetime
    updated_at: datetime
```

同一 `asset_id` 可以关联：

- 同一游戏下多个角色；
- 同一角色的多个攻略类型；
- 必要时关联多个游戏。

`guide_id` 建议为：

```text
sha256(asset_id + game_id + sorted(topic_ids) + guide_intent)
```

### 18.3 来源证据

```python
@dataclass
class GuideEvidence:
    evidence_id: str
    guide_id: str
    source_type: str
    source_id: str
    source_url: str
    author_uid: int
    author_name: str
    query_text: str
    trigger_type: str
    trigger_id: str
    published_at: datetime
    match_reasons: list[str]
    score: float
    discovered_at: datetime
```

同一图片从视频简介、置顶评论和动态多次发现时，只新增证据，不重复创建图片资产。

### 18.4 主题

```python
@dataclass
class GuideTopic:
    topic_id: str
    game_id: str
    name: str
    normalized_name: str
    topic_type: str            # character | weapon | team | version | event | unknown
    aliases: list[str]
    created_at: datetime
    updated_at: datetime
```

主题合并必须由明确别名或用户操作驱动，不使用模糊字符串自动合并。

## 19. 第二期作者偏好模型

作者记录扩展为：

```python
@dataclass
class GuideCreatorPreference:
    game_id: str
    uid: int
    author_name: str
    status: str                # discovered | suggested | preferred | blocked
    confirmed_at: datetime | None
    successful_candidates: int
    rejected_candidates: int
    total_candidates: int
    last_success_at: datetime | None
    last_scanned_at: datetime | None
    notes: str
```

统计口径：

- `successful_candidates`：用户确认好用且当前仍为确认状态的攻略数；
- `rejected_candidates`：用户以“不是攻略图、与游戏无关、与主题无关”为原因排除的攻略数；
- `total_candidates`：该作者为当前游戏贡献过的去重攻略数；
- 有效率：`successful_candidates / max(1, successful_candidates + rejected_candidates)`。

### 19.1 建议优先规则

满足全部条件时将作者显示为“建议关注”：

- `successful_candidates >= 2`；
- `successful_candidates + rejected_candidates >= 2`；
- 有效率 `>= 0.75`；
- 当前状态不是 `preferred` 或 `blocked`。

这只是 UI 建议，不改变抓取配置。

### 19.2 设为优先 UP 主

用户确认后：

- 作者状态改为 `preferred`；
- UID 写入当前游戏 `preferred_creators`；
- 后续抓取可优先读取该作者动态；
- 候选评分继续获得现有优先作者加分；
- 不恢复该作者以前被排除的图片；
- 不绕过游戏、主题和攻略关键词验证。

### 19.3 屏蔽 UP 主

用户确认后：

- 作者状态改为 `blocked`；
- UID 写入当前游戏 `blocked_creators`；
- 后续抓取跳过该作者；
- 已有记录默认保留，但从默认待验证视图隐藏；
- 用户可在作者中心解除屏蔽；
- 屏蔽作用域默认是当前游戏，不影响该作者在其他游戏下的记录。

## 20. 第二期查询记录

利用现有 `queries` 和 `triggers` 数据提供查询历史：

- 查询时间；
- 游戏；
- 主题；
- 攻略类型；
- 实际搜索词；
- 状态：成功、部分成功、失败、缓存命中；
- 新增候选数；
- 排除跳过数；
- 评论错误数；
- “使用相同条件查询”；
- “强制刷新”；
- “删除查询记录”。

删除查询记录只删除查询元数据，不删除已经进入本地图库的图片和来源证据。

## 21. 第二期服务接口

建议新增：

```python
def list_assets(self, *, referenced_only: bool = True) -> list[GuideAsset]

def list_guide_items(
    self,
    *,
    game_id: str | None = None,
    topic_id: str | None = None,
    statuses: set[str] | None = None,
    author_uid: int | None = None,
    offset: int = 0,
    limit: int = 50,
) -> list[GuideItem]

def assign_topics(self, guide_id: str, topic_ids: list[str]) -> bool

def move_to_game(self, guide_id: str, game_id: str) -> bool

def merge_topics(self, source_topic_id: str, target_topic_id: str) -> bool

def list_creators(self, game_id: str, status: str | None = None) -> list[GuideCreatorPreference]

def suggest_preferred_creators(self, game_id: str) -> list[GuideCreatorPreference]

def set_creator_status(
    self,
    game_id: str,
    uid: int,
    status: str,
    author_name: str = "",
) -> bool

def list_query_history(
    self,
    *,
    game_id: str | None = None,
    limit: int = 100,
) -> list[dict]
```

## 22. 第二期迁移策略

版本 2 到版本 3 的迁移步骤：

1. 遍历候选，按 `asset_sha256` 创建 `assets`；
2. 没有 SHA-256 的失败候选使用候选 ID 生成临时资产 ID，并标记不可用；
3. 根据 `game_id + primary_subject + guide_intent` 创建主题和攻略归属；
4. 将候选来源字段转换为一条 `evidence`；
5. 相同资产和相同归属的多个候选合并为一个 `guide_item`；
6. 状态冲突时优先级为 `confirmed > candidate > hidden > failed`，但保留全部审核事件；
7. 已排除资产仍保留排除记录；
8. 原版本候选保存在迁移备份中，不在迁移成功前删除；
9. 迁移完成后执行引用完整性检查；
10. 检查失败则回滚到版本 2。

## 23. 第二期验收标准

### 23.1 多游戏和主题

- “全部游戏”能展示各游戏的已确认、待验证和缓存数量；
- 具体游戏能按角色、武器、配队、版本/活动浏览；
- 同一原图关联两个主题时只占用一份缓存；
- 用户能修正主题和攻略类型；
- 200 张以上图片时页面仍可流畅分页浏览。

### 23.2 作者偏好

- 确认和排除能正确更新作者统计；
- 达到阈值时只显示“建议关注”，不会自动设为优先；
- 用户明确设为优先后配置和索引同时更新；
- 屏蔽作者后新抓取会跳过该作者；
- 解除屏蔽后不会丢失已有历史记录。

### 23.3 数据一致性

- 资产、攻略归属和来源证据之间无悬空引用；
- 缓存清理不会删除仍被已确认攻略引用的文件；
- 查询历史删除不影响图库内容；
- 版本 2 索引可自动迁移并可回滚；
- 完整测试套件通过。

## 24. 测试计划

### 24.1 单元测试

- 版本 1 到版本 2 索引迁移；
- 版本 2 到版本 3 索引迁移；
- 缩略图生成与超长图裁切；
- 确认操作幂等；
- 撤销确认正确更新作者计数；
- 排除、恢复和排除匹配；
- SHA-256 精确去重；
- 感知哈希近似去重；
- 已确认缓存保护；
- 同一资产多主题引用；
- 作者建议阈值；
- 作者优先和屏蔽配置同步。

### 24.2 GUI 测试

- 本地缩略图渲染；
- 长图详情滚动；
- 不同窗口宽度下的单列/双列/三列布局；
- 游戏和状态筛选；
- 主题分组和排序；
- 确认、排除、恢复后的即时刷新；
- 本地文件缺失占位；
- 查询期间保留现有图库；
- 日历预填不自动联网。

### 24.3 集成测试

- B 站评论图片抓取后生成原图、缩略图和候选；
- 排除图片再次从另一查询命中时被跳过；
- 同一图片从简介和置顶评论发现时合并来源；
- 确认作者两个有效攻略后产生偏好建议；
- 设为优先作者后下一次抓取获得优先加权；
- 运行普通缓存清理后已确认图片仍可打开。

## 25. 实施顺序

### 25.1 第一期建议顺序

1. 增加版本 2 索引迁移和候选扩展字段。
2. 增加缩略图目录、生成与缓存保护。
3. 增加确认、撤销、排除、恢复和排除匹配接口。
4. 补齐作者成功计数幂等逻辑。
5. 将文本候选区域替换为主题分组图片卡片。
6. 增加图片详情和审核操作。
7. 增加“查看已排除”及恢复入口。
8. 补充日志、README 和测试。

### 25.2 第二期建议顺序

1. 增加版本 3 的资产、归属、证据和主题模型。
2. 完成版本 2 到版本 3 的可回滚迁移。
3. 增加跨游戏总览和主题侧栏。
4. 增加详情侧栏和重分类。
5. 增加 UP 主偏好中心与建议规则。
6. 增加查询历史和缓存维护页。
7. 增加批量操作、分页和性能优化。
8. 完成全量回归和数据一致性检查。

## 26. 风险与处理

### 26.1 超长图内存占用

风险：直接在卡片中加载原图可能造成明显卡顿或内存峰值。

处理：列表强制使用缩略图；详情按需加载；离开详情后释放原图像对象。

### 26.2 感知哈希误判

风险：版式相似但内容不同的攻略图可能被误认为同一图片。

处理：排除优先使用 SHA-256；感知哈希只在同一游戏内作为辅助匹配，并保留来源和尺寸条件；第二期允许用户解除错误合并。

### 26.3 作者偏好被单次误判污染

风险：用户只确认一张图就使作者获得长期优先权。

处理：图片确认与作者信任分离；至少两次有效确认后才显示建议；最终仍需用户明确操作。

### 26.4 索引持续膨胀

风险：查询、证据和审核事件长期累计。

处理：第一期限制审核事件数量；第二期对查询历史分页，并提供只清理历史、不删除图库的维护操作。

### 26.5 旧缓存路径兼容

风险：直接移动旧缓存会使现有 `local_preview_path` 失效。

处理：第一期采用惰性兼容；新文件使用新目录，旧文件继续原位读取，后续维护任务再统一迁移。

## 27. 最终完成定义

第一期完成后，攻略图模块应当从“文本候选结果页”变成可日常使用的本地图片审核工具。

第二期完成后，攻略图模块应当成为按游戏和主题组织的本地攻略资料库，并能利用用户明确的确认和排除行为，形成透明、可撤销、不会自动越权的 UP 主偏好。
