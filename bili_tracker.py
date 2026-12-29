"""
B站游戏更新跟踪器 - 核心模块
基于 bilibili-api-python 获取 UP 主动态，解析维护/版本更新事件，缓存并推送通知。

依赖: bilibili-api-python, httpx
"""
import io
import sys
# 确保控制台输出使用 UTF-8 编码
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
import webbrowser

from bilibili_api import user

from config_service import ConfigService as _ConfigService

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------
# 开发环境使用项目根目录；PyInstaller 冻结版使用 EXE 所在目录。
# 不要把运行时配置写入 _internal，否则打包副本会混入本地日历缓存。
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = BASE_DIR / "config"
CONFIG_PATH = CONFIG_DIR / "bili_tracker.json"


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------
@dataclass
class RawDynamic:
    """统一动态数据格式"""
    dynamic_id: str      # B站动态 ID
    uid: int             # UP主 UID
    text: str            # 动态文本内容
    timestamp: int | str  # 发布时间（unix 时间戳，API 返回字符串需在 fetch 中转为 int）
    url: str             # 动态链接


@dataclass
class GameUpdateEvent:
    """一条从B站动态中提取的更新/维护事件"""
    game_id: str                    # 游戏英文ID
    event_type: str                 # "maintenance" | "version" | "activity"
    title: str                      # 事件标题
    start_time: Optional[datetime]  # 维护开始/版本发布日期
    end_time: Optional[datetime]    # 维护结束时间
    confidence: float               # 0.0~1.0
    raw_text: str                   # 动态原文
    source_url: str                 # 动态链接
    dynamic_id: str                 # 去重ID
    fetched_at: datetime            # 抓取时间
    # AI 精炼字段（可选，由 enrich_events 填充）
    ai_type: Optional[str] = None           # AI 判定的子类型（卡池/线下活动/皮肤等）
    ai_subtype: Optional[str] = None        # AI 更精确的子分类
    ai_summary: Optional[str] = None        # AI 摘要（<15字）
    ai_subjects: list[dict] = field(default_factory=list)  # AI 提取的攻略检索对象
    ai_start: Optional[datetime] = None     # AI 修正的起始时间
    ai_end: Optional[datetime] = None       # AI 修正的结束时间
    calendar_hidden: bool = False           # 软删除：保留缓存，但不参与日历和通知


# ---------------------------------------------------------------------------
# Task 2: UID 配置管理
# ---------------------------------------------------------------------------
class ConfigManager:
    """配置与事件缓存管理"""

    @staticmethod
    def load() -> dict:
        """加载配置，不存在则创建默认"""
        if not CONFIG_PATH.exists():
            default = ConfigManager._default_config()
            ConfigManager.save(default)
            return default
        try:
            raw = CONFIG_PATH.read_text(encoding="utf-8")
            return json.loads(raw)
        except (json.JSONDecodeError, IOError) as exc:
            print(f"[BiliTracker] 配置损坏，备份后创建默认: {exc}")
            backup = CONFIG_PATH.with_suffix(".json.bak")
            if CONFIG_PATH.exists():
                CONFIG_PATH.rename(backup)
            default = ConfigManager._default_config()
            ConfigManager.save(default)
            return default

    @staticmethod
    def save(data: dict) -> None:
        """持久化配置"""
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _default_config() -> dict:
        """返回默认配置结构"""
        return {
            "games": {
                "wuthering-waves": {"uid": 1955897084, "name": "鸣潮"},
                "mcca":             {"uid": 701179700, "name": "交错战线"},
                "mag":              {"uid": 471259688, "name": "深空之眼"},
                "cw_world":         {"uid": 3546792830437947, "name": "苍雾世界"},
                "gf2":              {"uid": 697654195, "name": "少女前线2"},
                "doro":             {"uid": 3546733590087876, "name": "胜利女神"},
                "snowbreak":        {"uid": 1409863611, "name": "尘白禁区"},
                "endfield":         {"uid": 1265652806, "name": "明日方舟：终末地"},
                "nte":              {"uid": 3546636978489848, "name": "异环"},
            },
            "events": {},
            "cache": {"last_fetch": None},
            "max_dynamics": 30,
            "event_sorting": {
                "strategy": "duration_desc",
                "tie_breaker": "start_asc_title_asc",
                "description": "同一游戏内事件按显示时长从长到短排列",
            },
        }

    @staticmethod
    def get_configured_games() -> dict[str, int]:
        """返回 {game_id: uid}，仅含 uid 不为 null 的游戏"""
        cfg = ConfigManager.load()
        result = {}
        for gid, info in cfg.get("games", {}).items():
            uid = info.get("uid")
            if uid is not None:
                result[gid] = int(uid)
        return result

    @staticmethod
    def is_any_configured() -> bool:
        """是否至少有一个游戏配置了 UID"""
        return len(ConfigManager.get_configured_games()) > 0


# ---------------------------------------------------------------------------
# Task 3: 动态获取模块
# ---------------------------------------------------------------------------
class DynamicFetcher:
    """基于 bilibili-api-python 的动态获取器"""

    MAX_DYNAMICS = 30

    @staticmethod
    async def fetch(uid: int, limit: int = 30) -> list[RawDynamic]:
        """获取指定 UID 的最近动态（支持翻页，实际获取可超过单页 12 条）

        B站 API 对带 Credential 的请求有严格限流，策略：
        1. 先不带 Credential 请求（不限流但部分 UID 返回空）
        2. 返回空时再用 Credential 重试（限流但可靠）
        """
        from bilibili_api import Credential

        async def _do_fetch(offset: str, with_cred: bool) -> tuple[list[dict], str, bool]:
            """返回 (items, next_offset, has_more)"""
            cred = Credential() if with_cred else None
            u = user.User(uid, credential=cred)
            result = await u.get_dynamics_new(offset=offset)
            return (
                result.get("items", []),
                result.get("offset", ""),
                result.get("has_more", False),
            )

        all_items: list[dict] = []
        next_offset = ""

        # 翻页循环
        while len(all_items) < limit:
            try:
                items, next_offset, has_more = await _do_fetch(next_offset, with_cred=False)
                if not items:
                    # 策略2: 带 Credential 重试
                    await asyncio.sleep(1.0)
                    items, next_offset, has_more = await _do_fetch(next_offset, with_cred=True)
            except Exception as exc:
                err = str(exc)
                if "-352" in err:
                    await asyncio.sleep(3.0)
                    try:
                        items, next_offset, has_more = await _do_fetch(next_offset, with_cred=False)
                    except Exception:
                        print(f"[BiliTracker] 获取 UID {uid} 动态失败: {err[:60]}")
                        break
                else:
                    print(f"[BiliTracker] 获取 UID {uid} 动态失败: {err[:60]}")
                    break

            if not items:
                break

            all_items.extend(items)

            if not has_more or not next_offset:
                break
            # 页间延迟，避免限流
            await asyncio.sleep(0.5)

        # 截断到 limit
        all_items = all_items[:limit]

        dynamics = []
        for item in all_items:
            try:
                dyn_id = item.get("id_str") or str(item.get("id", ""))
                modules = item.get("modules", {})

                # 作者信息
                author = modules.get("module_author", {})
                timestamp = int(author.get("pub_ts", 0))

                # 动态文本 —— 从不同字段尝试提取
                text = DynamicFetcher._extract_text(modules)

                if not dyn_id or not text:
                    continue

                # 动态链接（新链接格式为 opus/xxx）
                url = f"https://www.bilibili.com/opus/{dyn_id}"

                dynamics.append(RawDynamic(
                    dynamic_id=dyn_id,
                    uid=uid,
                    text=text,
                    timestamp=timestamp,
                    url=url,
                ))
            except Exception as exc:
                print(f"[BiliTracker] 解析动态项失败: {exc}")
                continue

        return dynamics

    @staticmethod
    def _extract_text(modules: dict) -> str:
        """从 modules 中提取动态文本

        新版 B站 API 有多种动态类型：
        - desc.text: 部分旧版动态的文本
        - major.opus.summary.text: OPUS 类型动态的文本
        - major.archive.title: 视频转发类型的标题
        """
        dyn_mod = modules.get("module_dynamic") or {}
        if not dyn_mod:
            return ""

        # 方式1: desc.text
        desc = dyn_mod.get("desc")
        if desc and isinstance(desc, dict):
            text = desc.get("text", "")
            if text:
                return text

        # 方式2: major.opus.summary.text
        major = dyn_mod.get("major") or {}
        if major.get("type") == "MAJOR_TYPE_OPUS":
            opus = major.get("opus") or {}
            # 标题
            title = opus.get("title") or ""
            if isinstance(title, dict):
                title = ""
            # 摘要（主要文本内容）
            summary = opus.get("summary") or {}
            summary_text = ""
            if isinstance(summary, dict):
                summary_text = summary.get("text", "") or ""
            elif isinstance(summary, str):
                summary_text = summary
            # 跳转文本
            jumps = opus.get("jumps") or []
            jump_text = ""
            for j in jumps:
                if isinstance(j, dict):
                    jt = j.get("text", "") or ""
                    if jt:
                        jump_text += " " + jt
            # 合并
            parts = [p for p in [str(title), str(summary_text), str(jump_text)] if p]
            if parts:
                return "\n".join(parts)

        # 方式3: 视频转发
        if major.get("type") == "MAJOR_TYPE_ARCHIVE":
            archive = major.get("archive") or {}
            atitle = archive.get("title", "") or ""
            if atitle:
                return str(atitle)

        return ""


# ---------------------------------------------------------------------------
# Task 4: 事件解析器
# ---------------------------------------------------------------------------
class EventParser:
    """从原始动态中识别并提取维护/更新/活动事件"""

    MAINTENANCE_KEYWORDS = [
        "停服维护", "停机维护", "更新维护",
        "维护公告", "维护时间", "服务器维护",
        "问题公告", "已知问题", "异常公告",
        "闪断更新", "临时维护", "紧急维护",
        "更新维护后",
    ]
    VERSION_KEYWORDS = [
        "新版本", "版本更新", "全新版本",
        "版本上线", "版本开启", "版本预告", "版本前瞻", "资料片",
        "大型更新", "重大更新", "更新公告",
    ]
    ACTIVITY_KEYWORDS = [
        "活动开启", "活动上线", "活动开放",
        "活动时间", "活动期间", "限时活动", "主题活动",
        "庆典活动", "签到活动", "福利活动",
        "开启时间", "活动内容",
        # 卡池/祈愿类
        "限时UP", "卡池", "卡池开启", "祈愿",
        "限时招募", "招募开放", "即将登场", "唤取", "寻访",
        # 挑战/副本类
        "挑战开启", "副本开启", "活动关卡", "限时玩法", "限时挑战",
        # 通用活动短语
        "今日开启", "正式开启", "即将开启",
        "上线时间", "测试开启", "测试结束", "测试资格", "预下载",
        "预约开启", "创作征集", "直播开启", "评论区活动",
        "时装上架", "皮肤售卖", "周边售卖",
    ]

    # 分类不能只依赖关键词列表：B站官方动态常在末尾附带“全新版本已上线”
    # 的固定下载尾巴，也会把版本号放在话题标签里。以下正则只匹配正文中
    # 具有事件语义的表达，避免这些噪声把活动/角色展示误判成版本更新。
    MAINTENANCE_PATTERNS = (
        r"(?:停机|停服)(?:维护|更新)?",
        r"(?:例行|常规|临时|紧急|服务器)?维护(?:公告|时间|说明|补偿|结束|完成)(?!后)",
        r"更新维护(?:公告|时间|说明|补偿)(?!后)",
        r"(?:热更|热修复|闪断更新|问题修复|修复公告|已知问题|异常公告|故障补偿)",
        r"服务器(?:将)?(?:关闭|停机|维护)",
    )
    VERSION_PATTERNS = (
        r"(?:新|全新|大型|重大)版本",
        r"版本(?:更新|上线|开启|预告|前瞻|内容|说明|公告|福利)",
        r"版本[^\n]{0,12}(?:预告|前瞻|PV)",
        r"版本[^\n]{0,24}(?:即将|正式|现已)?(?:开启|上线|更新)",
        r"\d+(?:\.\d+){1,3}\s*版本[^\n。]{0,24}(?:开启|上线)",
        r"(?:资料片|大型更新|重大更新)",
    )
    ACTIVITY_PATTERNS = (
        r"活动(?:开启|上线|开放|时间|期间|公告|奖励|规则|说明|预告)",
        r"(?:游戏内活动|活动玩法|活动说明|活动预告)",
        r"(?:限时|主题|庆典|签到|福利|联动|特别)[^\n]{0,8}活动",
        r"(?:卡池|祈愿|招募|唤取|寻访|抽取|召唤|构建|调度)(?:开启|开放|上线|时间|活动)?",
        r"(?:挑战|副本|关卡|玩法)(?:开启|上线|开放|期间)",
        r"(?:测试)(?:开启|结束|招募|资格|时间|期间)",
        r"预下载|预约(?:开启|活动)?|创作(?:征集|激励)|投稿|发货",
        r"评论区(?:留言|打卡|活动)|直播(?:开启|预约)",
        r"(?:时装|皮肤|装扮)(?:[^，,\n]{0,12})(?:上架|售卖|发售|预售|开放)",
        r"(?:售卖|上架|发售|预售)时间",
        r"(?:周边|限定装扮)(?:上架|售卖|发售|制作|计划)|(?:线下|演唱会|音乐会|漫展|展会|见面会)",
        r"角色(?:展示|介绍)",
    )
    DISPLAY_ONLY_PATTERNS = (
        r"过场动画", r"剧情动画", r"战斗演示", r"角色(?:展示|介绍)",
        r"立绘", r"壁纸", r"主题曲", r"宣传片",
    )

    # 抽奖排除正则：纯抽奖/转发抽奖动态，无实际更新内容时跳过
    EXCLUDE_PATTERNS = [
        r"互动抽奖",           # 转发抽奖标签
        r"抽取\s*\d+\s*(?:位|名).*?送出",  # 抽取X位/名送出奖品
        r"奖项[一二三]",        # 奖项一/二/三（奖品列表）
        r"截止至.*?(?:日|号)\s*\d{1,2}:\d{2}",  # 抽奖截止时间
    ]

    # 一个日期 token 覆盖中文、斜线/短横线日期，以及“上午11点”“07:50”
    # 等时间写法。用 finditer 先收集日期，再根据两个 token 之间的“至/～/—”
    # 或“结束/持续”等语义判断范围，避免依赖脆弱的固定分组下标。
    DATE_TOKEN_PATTERN = re.compile(
        r"(?<![\dA-Za-z])"
        r"(?:(?P<year>\d{4})\s*(?:年|[-/.])\s*)?"
        r"(?P<month>\d{1,2})\s*(?:月|[-/.])\s*(?P<day>\d{1,2})\s*(?:日|号)?"
        r"(?!\s*版本)"
        r"(?:[ \t]*(?:[（(][一二三四五六日天0-9]+[）)])?)?"
        r"(?:[ \t]*(?:(?P<period>凌晨|早上|上午|中午|下午|傍晚|晚上|夜间)[ \t]*)?"
        r"(?P<hour>\d{1,2})[ \t]*"
        r"(?:(?::|：)[ \t]*(?P<minute_colon>\d{1,2})"
        r"|(?:时|点)(?:[ \t]*(?P<minute_cn>\d{1,2})[ \t]*分?)?)?)?",
        re.IGNORECASE,
    )
    DURATION_PATTERN = re.compile(
        r"(?:持续|为期|历时|连续|共计|开放|有效期|活动时长|维护时长|预计(?:维护)?)"
        r"(?:时间)?[ \t]*[：:为约大约]*[ \t]*"
        r"(?P<value>\d+(?:\.\d+)?)\s*(?:个)?"
        r"(?P<unit>天|日|小时|小時|时|分钟|分)",
        re.IGNORECASE,
    )
    SAME_DAY_END_PATTERN = re.compile(
        r"[ \t]*(?:[～~至到—–\-])[ \t]*"
        r"(?:(?P<period>凌晨|早上|上午|中午|下午|傍晚|晚上|夜间)[ \t]*)?"
        r"(?P<hour>\d{1,2})[ \t]*"
        r"(?:(?::|：)[ \t]*(?P<minute_colon>\d{1,2})"
        r"|(?:时|点)(?:[ \t]*(?P<minute_cn>\d{1,2})[ \t]*分?)?)",
        re.IGNORECASE,
    )

    @staticmethod
    def parse_all(dynamics: list[RawDynamic]) -> list[GameUpdateEvent]:
        """批量解析，自动去重"""
        seen: set[str] = set()
        events: list[GameUpdateEvent] = []
        for dyn in dynamics:
            event = EventParser.parse_one(dyn)
            if event and event.dynamic_id not in seen:
                seen.add(event.dynamic_id)
                events.append(event)
        return events

    @staticmethod
    def parse_one(raw: RawDynamic) -> Optional[GameUpdateEvent]:
        """解析单条动态，提取维护/更新事件

        Args:
            raw: 原始动态数据

        Returns:
            如果匹配到关键词，返回 GameUpdateEvent，否则返回 None
        """
        text = raw.text
        if not text:
            return None

        # 先清理话题标签、链接和固定下载尾巴。否则“#3.5版本#”以及
        # “全新版本已上线”的尾巴会覆盖正文真实的活动分类。
        classification_text = EventParser._classification_text(text)
        is_maintenance = EventParser._matches_any(
            EventParser.MAINTENANCE_PATTERNS, classification_text
        )
        is_version = EventParser._matches_any(
            EventParser.VERSION_PATTERNS, classification_text
        )
        is_activity = EventParser._matches_any(
            EventParser.ACTIVITY_PATTERNS, classification_text
        )

        display_only = EventParser._matches_any(
            EventParser.DISPLAY_ONLY_PATTERNS, classification_text
        )
        if display_only and not is_maintenance and not is_version and not is_activity:
            return None
        if not is_maintenance and not is_version and not is_activity:
            return None

        version_preview = re.search(
            r"版本(?:介绍|内容)?(?:预告|前瞻)|版本(?:预告|前瞻)\s*PV",
            classification_text,
            re.IGNORECASE,
        )
        version_announcement = re.search(
            r"版本[^\n]{0,24}(?:即将|正式|现已)?(?:开启|上线|更新)",
            classification_text,
            re.IGNORECASE,
        )

        if is_maintenance:
            event_type = "maintenance"
        elif is_version and (version_preview or version_announcement):
            # “版本内容前瞻”本身是版本公告，即使正文提到“活动内容”也不
            # 应降为活动。
            event_type = "version"
        elif is_activity:
            # 正文有明确活动/卡池/测试时间时，活动优先于固定版本尾巴。
            event_type = "activity"
        else:
            event_type = "version"

        # 提取日期
        start_time, end_time = EventParser._extract_dates(text)
        # 兜底：无日期时用动态发布时间（确保每条事件都能上甘特图）
        if start_time is None and raw.timestamp:
            try:
                ts = int(raw.timestamp)
                start_time = datetime.fromtimestamp(ts)
            except (ValueError, TypeError, OSError):
                pass

        # 所有匹配抽奖模式的动态（互动抽奖、抽奖送奖品等）直接丢弃
        if EventParser._is_giveaway(text):
            return None

        # 计算置信度
        confidence = EventParser._calc_confidence(event_type, text, start_time, end_time)

        # 提取标题（取第一行有意义的内容）
        title = EventParser._extract_title(text, event_type)

        return GameUpdateEvent(
            game_id="",  # 外部设置
            event_type=event_type,
            title=title,
            start_time=start_time,
            end_time=end_time,
            confidence=confidence,
            raw_text=text,
            source_url=raw.url,
            dynamic_id=raw.dynamic_id,
            fetched_at=datetime.now(),
        )

    @staticmethod
    def _extract_dates(text: str) -> tuple[Optional[datetime], Optional[datetime]]:
        """从文本中提取时间信息"""
        now = datetime.now()
        # 链接路径/查询参数里的数字（例如 /2026/07/21）不是活动日期。
        normalized = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
        normalized = re.sub(r"[ \t]+", " ", normalized)
        date_matches: list[tuple[re.Match[str], datetime]] = []
        for match in EventParser.DATE_TOKEN_PATTERN.finditer(normalized):
            parsed = EventParser._datetime_from_match(match, now.year)
            if parsed is not None:
                date_matches.append((match, parsed))

        if not date_matches:
            return None, None

        # 即日起至/今日到等相对起点：起点取今天 00:00，结束日期仍按正文解析。
        relative_start = re.search(
            r"(?:即日起|即日至|即日|今日起|今日至|今日|即刻起|即刻|现在起|当前起)"
            r"[ \t]*(?:至|到|~|～|—|–|-)",
            normalized,
        )
        if relative_start and relative_start.end() <= date_matches[0][0].start():
            end = EventParser._end_of_day(date_matches[0][1], date_matches[0][0])
            return now.replace(hour=0, minute=0, second=0, microsecond=0), end

        # 同一天的“07:50～12:30”只有一个日期 token，补出同日结束时间。
        first_match, first_start = date_matches[0]
        same_day_end = EventParser.SAME_DAY_END_PATTERN.search(
            normalized, first_match.end(), first_match.end() + 80
        )
        if same_day_end:
            groups = same_day_end.groupdict()
            try:
                hour = int(groups["hour"])
                minute = int(groups.get("minute_colon") or groups.get("minute_cn") or 0)
                period = groups.get("period") or ""
                if period in ("下午", "晚上", "傍晚") and hour < 12:
                    hour += 12
                elif period == "中午" and hour == 0:
                    hour = 12
                end = first_start.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if end < first_start:
                    end += timedelta(days=1)
                return first_start, end
            except (TypeError, ValueError):
                pass

        # 两个日期 token 之间带有范围连接词时，视为起止时间。支持：
        # 2026 年 7 月 16 日 07:50 ～ 12:30
        # 4月25日 - 5月5日23:59
        # 4月28日开始，测试结束时间：5月1日12:00
        for (start_match, start), (end_match, end) in zip(date_matches, date_matches[1:]):
            between = normalized[start_match.end():end_match.start()]
            if not EventParser._is_date_range(between):
                continue
            end = EventParser._resolve_end_year(start_match, end_match, start, end)
            return start, EventParser._end_of_day(end, end_match)

        # “活动开始日期，持续 7 天/预计维护 2 小时”没有第二个日期时，
        # 用持续时间生成结束时间，供甘特图按真实时长绘制。
        duration = EventParser.DURATION_PATTERN.search(normalized)
        first_match, start = date_matches[0]
        if duration and duration.start() >= max(0, first_match.start() - 120):
            delta = EventParser._duration_delta(duration)
            if delta is not None:
                return start, start + delta

        return start, None

    @staticmethod
    def _matches_any(patterns: tuple[str, ...], text: str) -> bool:
        return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)

    @staticmethod
    def _classification_text(text: str) -> str:
        """保留动态正文，移除话题/链接/固定下载尾巴等分类噪声。"""
        content = re.split(r"\n\s*[—=_\-]{4,}\s*\n", text, maxsplit=1)[0]
        content = re.sub(r"https?://\S+", " ", content, flags=re.IGNORECASE)

        def clean_tag(match: re.Match[str]) -> str:
            tag = match.group(1).strip()
            # 只去掉“鸣潮3.5版本”这类版本号标签；“限时活动/版本创作赛道”
            # 等具有业务语义的话题仍保留。
            if tag == "版本" or tag == "全新版本" or re.search(r"\d+(?:\.\d+){1,3}版本$", tag):
                return " "
            return tag

        content = re.sub(r"#([^#\r\n]+)#", clean_tag, content)
        return re.sub(r"\s+", " ", content).strip()

    @staticmethod
    def _datetime_from_match(match: re.Match[str], default_year: int) -> Optional[datetime]:
        groups = match.groupdict()
        try:
            year = int(groups["year"]) if groups.get("year") else default_year
            month = int(groups["month"])
            day = int(groups["day"])
            hour = int(groups["hour"]) if groups.get("hour") else 0
            minute = int(groups.get("minute_colon") or groups.get("minute_cn") or 0)
            period = groups.get("period") or ""
            if period in ("下午", "晚上", "傍晚") and hour < 12:
                hour += 12
            elif period == "中午" and hour == 0:
                hour = 12
            return datetime(year, month, day, hour, minute)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _end_of_day(value: datetime, match: re.Match[str]) -> datetime:
        if match.groupdict().get("hour"):
            return value
        return value.replace(hour=23, minute=59, second=59, microsecond=0)

    @staticmethod
    def _is_date_range(between: str) -> bool:
        return bool(re.search(
            r"(?:[~～至到—–\-]|持续(?:至)?|为期|截至|截止|结束|终止|有效期|起止|期间)",
            between,
        ))

    @staticmethod
    def _resolve_end_year(
        start_match: re.Match[str],
        end_match: re.Match[str],
        start: datetime,
        end: datetime,
    ) -> datetime:
        if end_match.groupdict().get("year"):
            # 起点无年份但终点有年份时，跨年范围应落在终点年份之前。
            if not start_match.groupdict().get("year") and end < start:
                return end.replace(year=end.year - 1)
            return end
        if end < start:
            return end.replace(year=end.year + 1)
        return end

    @staticmethod
    def _duration_delta(match: re.Match[str]) -> Optional[timedelta]:
        try:
            value = float(match.group("value"))
        except (TypeError, ValueError):
            return None
        unit = match.group("unit")
        if unit in ("天", "日"):
            return timedelta(days=value)
        if unit in ("小时", "小時", "时"):
            return timedelta(hours=value)
        return timedelta(minutes=value)

    @staticmethod
    def _calc_confidence(event_type: str, text: str,
                         start_time: Optional[datetime],
                         end_time: Optional[datetime]) -> float:
        """计算置信度

        规则：
        - 起止时间完整 → 1.0
        - maintenance + 开始时间 → 0.8
        - version + 开始时间 → 0.9
        - activity + 开始时间 → 0.7
        - 仅关键词无时间 → 0.3~0.5
        """
        if start_time and end_time:
            return 1.0
        if start_time:
            if event_type == "maintenance":
                return 0.8
            elif event_type == "version":
                return 0.9
            elif event_type == "activity":
                return 0.7
        if event_type == "maintenance":
            return 0.4
        elif event_type == "version":
            return 0.5
        else:  # activity
            return 0.3

    @staticmethod
    def _extract_title(text: str, event_type: str) -> str:
        """从动态文本中提取事件标题"""
        lines = [l.strip() for l in text.split("\n") if l.strip()]
        if not lines:
            return text[:50]

        # 找包含关键词的行
        keywords = (EventParser.MAINTENANCE_KEYWORDS
                    + EventParser.VERSION_KEYWORDS
                    + EventParser.ACTIVITY_KEYWORDS)
        for line in lines:
            if any(kw in line for kw in keywords):
                # 取该行前 80 字符
                return line[:80]

        # 取第一行
        return lines[0][:80]

    @staticmethod
    def _is_giveaway(text: str) -> bool:
        """检查动态是否为纯抽奖内容（匹配抽奖模式）"""
        return any(
            re.search(pattern, text)
            for pattern in EventParser.EXCLUDE_PATTERNS
        )


# ---------------------------------------------------------------------------
# Task 5: 缓存与同步总控
# ---------------------------------------------------------------------------
# --- 官号自动发现（根据游戏库中文名搜索 B站 官号 UID） ---

async def discover_official_account(
    game_name: str,
) -> tuple[int, str] | None:
    """根据游戏中文名自动搜索 B站 官方账号。

    搜索逻辑（按优先级）：
    1. 取 ``official_verify.type == 1``（蓝 V 官方认证）中粉丝最多者
    2. 无蓝 V 时取 ``type == 2``（企业认证）中粉丝最多者
    3. 再无认证时取粉丝最多者
    4. 全无结果返回 ``None``

    Args:
        game_name: 游戏中文名，如 ``"鸣潮"``、``"异环"``。

    Returns:
        ``(uid, 用户名)`` 或 ``None``。
    """
    try:
        from bilibili_api.search import search_by_type, SearchObjectType
    except ImportError:
        print("[BiliTracker] bilibili-api-python 未安装，无法自动发现 UID")
        return None

    try:
        result = await search_by_type(
            keyword=game_name,
            search_type=SearchObjectType.USER,
            page=1,
        )
    except Exception as exc:
        print(f"[BiliTracker] 搜索“{game_name}”失败: {exc}")
        return None

    items = result.get("result", [])
    if isinstance(items, dict):
        items = items.get("result", [])
    if not isinstance(items, list) or not items:
        print(f"[BiliTracker] 搜索“{game_name}”无结果")
        return None

    # 按认证类型分档
    tier1: list[tuple[int, str, int]] = []  # type=1 官方认证
    tier2: list[tuple[int, str, int]] = []  # type=2 企业认证
    tier3: list[tuple[int, str, int]] = []  # type=0 或无

    for u in items:
        uid = u.get("mid")
        uname = u.get("uname", "")
        fans = u.get("fans", 0) or 0
        ov = u.get("official_verify") or {}
        vtype = ov.get("type", -1)
        if vtype == 1:
            tier1.append((uid, uname, fans))
        elif vtype == 2:
            tier2.append((uid, uname, fans))
        else:
            tier3.append((uid, uname, fans))

    # 选最优
    pick = None
    if tier1:
        tier1.sort(key=lambda x: x[2], reverse=True)
        pick = tier1[0]
    elif tier2:
        tier2.sort(key=lambda x: x[2], reverse=True)
        pick = tier2[0]
    elif tier3:
        tier3.sort(key=lambda x: x[2], reverse=True)
        pick = tier3[0]

    if pick is None:
        return None

    uid, uname, fans = pick
    tag = "蓝 V 认证" if pick in tier1 else ("企业认证" if pick in tier2 else "粉丝最多")
    print(f"[BiliTracker] 自动发现“{game_name}”→ {uname}(UID={uid}, 粉丝={fans}, {tag})")
    return (uid, uname)


async def auto_discover_missing_uids() -> dict[str, dict]:
    """扫描游戏库，自动发现缺失的 B站 官号 UID。

    读取 ``config/games.json`` 中所有非 ``tracking_only`` 游戏，
    对尚未配置 UID 的游戏调用 ``discover_official_account()``，
    发现后写入 ``config/bili_tracker.json``。

    已手动配置 UID 的游戏不受影响。
    Returns:
        本次新发现的 ``{game_id: {"uid": ..., "name": ...}}`` 字典。
    """
    from config_service import ConfigService

    # 复用模块级 BASE_DIR（开发环境=项目根，冻结版=EXE 目录），
    # 不能无参构造 ConfigService()——那会退回到 config_service 所在目录，
    # 在打包运行时读到与 bili_tracker 不同的配置树。
    lib = ConfigService(BASE_DIR).load_games()
    candidates = [
        g for g in lib
        if g.get("id") and g.get("name") and not g.get("tracking_only")
    ]

    bili_cfg = ConfigManager.load()
    existing = ConfigManager.get_configured_games()
    games_section = bili_cfg.setdefault("games", {})

    discovered: dict[str, dict] = {}
    for game in candidates:
        gid = game["id"]
        gname = game["name"]
        if gid in existing:
            continue
        if gid in games_section and games_section[gid].get("uid") is not None:
            continue

        print(f"[BiliTracker] 自动发现“{gname}”({gid}) 的 B站 官号…")
        result = await discover_official_account(gname)
        if result is None:
            print(f"[BiliTracker]   → 未找到，保留手动填写")
            continue

        uid, uname = result
        games_section[gid] = {"uid": uid, "name": gname}
        discovered[gid] = {"uid": uid, "name": gname, "uname": uname}
        await asyncio.sleep(0.5)

    if discovered:
        ConfigManager.save(bili_cfg)
        print(f"[BiliTracker] 自动发现完成，新增 {len(discovered)} 个游戏 UID")
    else:
        print(f"[BiliTracker] 自动发现完成，无新增")

    return discovered


def discover_official_account_sync(game_name: str) -> tuple[int, str] | None:
    """同步版本的 discover_official_account，适用于非 async 上下文（如 Qt UI）。

    直接调用 ``asyncio.run(discover_official_account(...))``，
    避免调用方自行处理事件循环。
    """
    import asyncio as _asyncio
    try:
        return _asyncio.run(discover_official_account(game_name))
    except Exception as _exc:
        print(f"[BiliTracker] 同步搜索“{game_name}”异常: {_exc}")
        return None


class BiliTracker:
    """总控入口，组合获取→解析→缓存→推送的全流程"""

    CACHE_TTL = 24 * 3600  # 24小时缓存

    def __init__(self):
        self.config = ConfigManager.load()
        self._new_events: list[GameUpdateEvent] = []
        self.last_ai_status = "idle"

    async def auto_discover_missing(self) -> dict[str, dict]:
        """自动发现游戏库中尚未配置 B站 UID 的官号（实例方法）。

        遍历 ``config/games.json`` 中非 ``tracking_only`` 的游戏，
        对尚未在 ``bili_tracker.json`` 中配置 UID 的调用
        :func:`discover_official_account` 搜索并保存。

        已手动填写 UID 的游戏不受影响。
        返回本次新发现的 ``{game_id: {"uid": ..., "name": ...}}``。
        """
        return await auto_discover_missing_uids()

    async def sync(self, push_callback=None, force: bool = False) -> list[GameUpdateEvent]:
        """全量同步：对所有已配置 UID 的游戏执行获取+解析+缓存

        Args:
            push_callback: 可选回调，当发现新事件时调用
                           callback(game_name, event) -> None
            force: 是否强制同步（跳过缓存检查）

        Returns:
            新发现的 GameUpdateEvent 列表
        """
        configured = ConfigManager.get_configured_games()
        if not configured:
            print("[BiliTracker] 没有配置任何游戏的 UID，跳过同步")
            return []

        # 排除已从游戏库删除的游戏（避免无效抓取）
        try:
            library_ids = {
                str(item.get("id", "")).strip()
                for item in _ConfigService(BASE_DIR).load_all().get("games", [])
                if str(item.get("id", "")).strip()
            }
            # 只要 library_ids 非空就执行过滤；为空时（首次启动）保留原行为
            if library_ids:
                filtered = {gid: uid for gid, uid in configured.items() if gid in library_ids}
                skipped = set(configured) - set(filtered)
                if skipped:
                    print(f"[BiliTracker] 跳过已从游戏库删除的游戏：{', '.join(sorted(skipped))}")
                configured = filtered
        except Exception:
            pass

        if not configured:
            print("[BiliTracker] 游戏库为空或全部已跳过，跳过同步")
            return []

        last_fetch = self.config.get("cache", {}).get("last_fetch")
        if not force and last_fetch:
            try:
                last_ts = datetime.fromisoformat(last_fetch)
                if datetime.now() - last_ts < timedelta(seconds=self.CACHE_TTL):
                    print("[BiliTracker] 缓存未过期，跳过同步")
                    return []
            except (ValueError, TypeError):
                pass

        all_new_events = []
        config_games = self.config.get("games", {})
        cached_events = self.config.get("events", {})

        for game_id, uid in configured.items():
            game_info = config_games.get(game_id, {})
            game_name = game_info.get("name", game_id)
            print(f"[BiliTracker] 正在获取 {game_name}(UID={uid}) 的动态...")

            try:
                dynamics = await DynamicFetcher.fetch(
                    uid, limit=self.config.get("max_dynamics", 30)
                )
                print(f"[BiliTracker] {game_name}: 获取到 {len(dynamics)} 条动态")
            except Exception as exc:
                print(f"[BiliTracker] {game_name}: 获取失败 -> {exc}")
                continue

            # B站 API 限流保护
            await asyncio.sleep(0.5)

            # 解析事件
            events = EventParser.parse_all(dynamics)
            # 设置 game_id
            for evt in events:
                evt.game_id = game_id

            # 对比缓存，筛选新事件
            if game_id not in cached_events:
                cached_events[game_id] = {"dynamic_ids": [], "events": []}
            existing_by_id = {e["dynamic_id"]: e for e in cached_events[game_id].get("events", [])}
            new_events = [e for e in events if e.dynamic_id not in existing_by_id]

            # 增量 upsert：新事件插入，已有事件用最新解析结果更新
            for evt in events:
                old = existing_by_id.get(evt.dynamic_id, {})
                existing_by_id[evt.dynamic_id] = {
                    "event_type": evt.event_type,
                    "title": evt.title,
                    "start_time": evt.start_time.isoformat() if evt.start_time else None,
                    "end_time": evt.end_time.isoformat() if evt.end_time else None,
                    "confidence": evt.confidence,
                    "raw_text": evt.raw_text,
                    "source_url": evt.source_url,
                    "dynamic_id": evt.dynamic_id,
                    "fetched_at": evt.fetched_at.isoformat(),
                    # 保留已有的 AI 精炼数据（重新解析不会覆盖）
                    "ai_type": evt.ai_type or old.get("ai_type"),
                    "ai_subtype": evt.ai_subtype or old.get("ai_subtype"),
                    "ai_summary": evt.ai_summary or old.get("ai_summary"),
                    "ai_subjects": evt.ai_subjects or old.get("ai_subjects", []),
                    "ai_start": evt.ai_start.isoformat() if evt.ai_start else old.get("ai_start"),
                    "ai_end": evt.ai_end.isoformat() if evt.ai_end else old.get("ai_end"),
                    # 用户隐藏事件后，后续同步仍需保留隐藏状态。
                    "calendar_hidden": bool(old.get("calendar_hidden", False)),
                }

            cached_events[game_id]["dynamic_ids"] = list(existing_by_id.keys())
            cached_events[game_id]["events"] = list(existing_by_id.values())

            if new_events:
                print(f"[BiliTracker] {game_name}: 发现 {len(new_events)} 个新事件")

                # 通知回调
                if push_callback:
                    for evt in new_events:
                        try:
                            push_callback(game_name, evt)
                        except Exception as exc:
                            print(f"[BiliTracker] 推送回调失败: {exc}")

            all_new_events.extend(new_events)

        # 清理已移除游戏的缓存事件（只保留仍在有效配置中的事件数据）
        valid_ids = set(configured.keys())
        for stale_id in list(cached_events.keys()):
            if stale_id not in valid_ids:
                del cached_events[stale_id]
                print(f"[BiliTracker] 清理已移除游戏 {stale_id} 的缓存事件")

        # 更新缓存时间
        self.config["events"] = cached_events
        if "cache" not in self.config:
            self.config["cache"] = {}
        self.config["cache"]["last_fetch"] = datetime.now().isoformat(timespec="seconds")
        ConfigManager.save(self.config)

        # AI is part of the normal fetch pipeline when it is enabled in the
        # control-center settings. The calendar toolbar no longer needs a
        # separate manual action; a missing key or failed API call never
        # makes the Bilibili fetch fail.
        self._auto_ai_enrich(all_new_events)
        self._new_events = all_new_events
        return all_new_events

    def _auto_ai_enrich(self, events: list[GameUpdateEvent]) -> int:
        """Enrich fetched events automatically when AI analysis is enabled."""
        try:
            from ai_analyzer import _get_api_key
            if not _get_api_key():
                return 0
            updated = self.ai_enrich()
            if not updated or not events:
                return updated

            # ``ai_enrich`` reloads persisted events. Copy its fields back to
            # the objects returned by this sync so the current UI and summary
            # notification can use AI results immediately.
            enriched = {event.dynamic_id: event for event in self.get_all_events()}
            for event in events:
                source = enriched.get(event.dynamic_id)
                if source is None:
                    continue
                for field in ("ai_type", "ai_subtype", "ai_summary", "ai_subjects", "ai_start", "ai_end"):
                    setattr(event, field, getattr(source, field, None))
            print(f"[BiliTracker] 自动 AI 精炼完成: {updated} 条")
            return updated
        except Exception as exc:
            print(f"[BiliTracker] 自动 AI 精炼失败，保留原始抓取结果: {exc}")
            return 0

    def get_all_events(self) -> list[GameUpdateEvent]:
        """获取所有缓存事件（用于日历展示）

        只返回游戏库中存在的游戏的事件，已从游戏库删除的游戏不显示。
        """
        # 从游戏库主配置获取有效游戏 ID 集合
        library_ids: set[str] = set()
        try:
            for item in _ConfigService(BASE_DIR).load_all().get("games", []):
                gid = str(item.get("id", "")).strip()
                if gid:
                    library_ids.add(gid)
        except Exception:
            pass
        events: list[GameUpdateEvent] = []
        cached_events = self.config.get("events", {})
        for game_id, data in cached_events.items():
            if game_id not in library_ids:
                continue
            game_info = self.config.get("games", {}).get(game_id, {})
            for entry in data.get("events", []):
                try:
                    event = GameUpdateEvent(
                        game_id=game_id,
                        event_type=entry.get("event_type", "unknown"),
                        title=entry.get("title", ""),
                        start_time=datetime.fromisoformat(entry["start_time"]) if entry.get("start_time") else None,
                        end_time=datetime.fromisoformat(entry["end_time"]) if entry.get("end_time") else None,
                        confidence=entry.get("confidence", 0.0),
                        raw_text=entry.get("raw_text", ""),
                        source_url=entry.get("source_url", ""),
                        dynamic_id=entry.get("dynamic_id", ""),
                        fetched_at=datetime.fromisoformat(entry["fetched_at"]) if entry.get("fetched_at") else datetime.now(),
                        ai_type=entry.get("ai_type"),
                        ai_subtype=entry.get("ai_subtype"),
                        ai_summary=entry.get("ai_summary"),
                        ai_subjects=entry.get("ai_subjects") if isinstance(entry.get("ai_subjects"), list) else [],
                        ai_start=self._parse_ai_datetime(entry.get("ai_start")),
                        ai_end=self._parse_ai_datetime(entry.get("ai_end"), end=True),
                        calendar_hidden=bool(entry.get("calendar_hidden", False)),
                    )
                    events.append(event)
                except (KeyError, ValueError):
                    continue
        return events

    def set_calendar_hidden(self, dynamic_id: str, hidden: bool = True) -> bool:
        """设置事件的日历软删除状态，保留原始缓存以便后续恢复或审计。"""
        target_id = str(dynamic_id)
        changed = False
        hidden = bool(hidden)
        for game_data in self.config.get("events", {}).values():
            for entry in game_data.get("events", []):
                if str(entry.get("dynamic_id", "")) != target_id:
                    continue
                if bool(entry.get("calendar_hidden", False)) != hidden:
                    entry["calendar_hidden"] = hidden
                    changed = True
        if changed:
            ConfigManager.save(self.config)
        return changed

    def ai_enrich(self, game_id: str | None = None) -> int:
        """AI 精炼缓存事件（补日期/纠类型/加摘要）。

        Args:
            game_id: 指定游戏，None 表示全部分析

        Returns:
            成功分析的事件数
        """
        from ai_analyzer import _get_api_key, enrich_events

        ai_state = self.config.get("ai_state", {})
        done_ids = {str(item) for item in ai_state.get("done_ids", []) if item}

        events = self.get_all_events()
        if game_id:
            events = [e for e in events if e.game_id == game_id]
        events_by_id = {e.dynamic_id: e for e in events}

        # 旧版本曾在 API 无响应时也把 dynamic_id 写入 done_ids，导致迁移后
        # 明明没有 ai_summary/ai_subtype 却被提示“已经分析”。现在以实际
        # AI 字段为准，done_ids 仅作为加速索引。
        current_ids = set(events_by_id)
        existing_ids = done_ids - current_ids
        for event in events:
            if self._has_ai_result(event):
                existing_ids.add(event.dynamic_id)
        todo = [e for e in events if not self._has_ai_result(e)]
        if not todo:
            self.last_ai_status = "no_todo"
            return 0

        if not _get_api_key():
            self.last_ai_status = "disabled"
            return 0

        # 构建 AI 输入
        batch = [{
            "game_name": self.get_game_name(e.game_id),
            "dynamic_id": e.dynamic_id,
            "event_type": e.event_type,
            "title": e.title,
            "raw_text": e.raw_text[:500],
            "start_time": e.start_time.strftime("%Y-%m-%d %H:%M") if e.start_time else "",
            "end_time": e.end_time.strftime("%Y-%m-%d %H:%M") if e.end_time else "",
        } for e in todo]

        results = enrich_events(batch, existing_ids)
        if not results:
            self.last_ai_status = "api_failed"
            return 0

        # 更新 GameUpdateEvent 对象（内存）
        updated = 0
        valid_results: dict[str, dict] = {}
        for dyn_id, ai_data in results.items():
            evt = events_by_id.get(dyn_id)
            if not evt:
                continue
            if not self._has_ai_payload(ai_data):
                continue
            valid_results[dyn_id] = ai_data
            atype = ai_data.get("type") or ""
            if atype:
                evt.ai_type = atype
            evt.ai_subtype = ai_data.get("subtype", "")
            evt.ai_summary = ai_data.get("summary", "")
            evt.ai_subjects = ai_data.get("subjects", []) if isinstance(ai_data.get("subjects", []), list) else []
            if ai_data.get("start"):
                evt.ai_start = self._parse_ai_datetime(ai_data.get("start"))
            if ai_data.get("end"):
                evt.ai_end = self._parse_ai_datetime(ai_data.get("end"), end=True)
            existing_ids.add(dyn_id)
            updated += 1

        if not valid_results:
            self.last_ai_status = "api_empty"
            return 0
        existing_ids.update(valid_results)

        # 持久化到缓存配置
        cached = self.config.get("events", {})
        for gid, gdata in cached.items():
            for entry in gdata.get("events", []):
                dyn_id = entry.get("dynamic_id", "")
                if dyn_id in valid_results:
                    ai_data = valid_results[dyn_id]
                    entry["ai_type"] = ai_data.get("type") or entry.get("event_type")
                    entry["ai_subtype"] = ai_data.get("subtype", "")
                    entry["ai_summary"] = ai_data.get("summary", "")
                    entry["ai_subjects"] = ai_data.get("subjects", []) if isinstance(ai_data.get("subjects", []), list) else []
                    entry["ai_start"] = ai_data.get("start") or entry.get("ai_start")
                    entry["ai_end"] = ai_data.get("end") or entry.get("ai_end")

        ai_state["done_ids"] = sorted(existing_ids)
        self.config["ai_state"] = ai_state
        ConfigManager.save(self.config)

        self.last_ai_status = "success"
        print(f"[BiliTracker] AI 精炼完成: {updated} 条")
        return updated

    @staticmethod
    def _has_ai_result(event: GameUpdateEvent) -> bool:
        return any(
            str(getattr(event, field, "") or "").strip()
            for field in ("ai_type", "ai_subtype", "ai_summary", "ai_start", "ai_end")
        )

    @staticmethod
    def _parse_ai_datetime(value: object, end: bool = False) -> Optional[datetime]:
        """解析 AI 的日期字段；AI 只返回日期时，结束日按全天包含处理。"""
        if not value:
            return None
        try:
            raw = str(value).strip()
            parsed = datetime.fromisoformat(raw)
            if end and len(raw) == 10:
                return parsed.replace(hour=23, minute=59, second=59, microsecond=0)
            return parsed
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _has_ai_payload(data: dict) -> bool:
        return any(
            str(data.get(field, "") or "").strip()
            for field in ("type", "subtype", "summary", "subjects", "start", "end")
        )

    @staticmethod
    def is_notifiable_event(evt: GameUpdateEvent) -> bool:
        """判断事件是否属于可推送类型（用户关心的通知范围）"""
        if getattr(evt, "calendar_hidden", False):
            return False
        # 按 AI 子类型过滤
        if evt.ai_subtype in ("游戏内活动", "卡池开放", "皮肤售卖"):
            return True
        # 按 AI 主类型过滤
        if evt.ai_type in ("版本更新", "维护"):
            return True
        # 无 AI 数据时按关键词解析的 event_type 回退
        if evt.event_type in ("version", "maintenance"):
            return True
        return False

    def get_upcoming_events(self, days: int = 7) -> list[GameUpdateEvent]:
        """获取未来 days 天内的事件"""
        now = datetime.now()
        cutoff = now + timedelta(days=days)
        all_events = self.get_all_events()
        upcoming = []
        for evt in all_events:
            if evt.calendar_hidden:
                continue
            if evt.start_time and now <= evt.start_time <= cutoff:
                upcoming.append(evt)
            elif evt.end_time and now <= evt.end_time <= cutoff:
                upcoming.append(evt)
        return upcoming

    def get_nearest_update(self) -> Optional[GameUpdateEvent]:
        """获取最近的一个版本更新事件"""
        now = datetime.now()
        candidates = []
        for evt in self.get_all_events():
            if evt.calendar_hidden:
                continue
            if evt.event_type == "version" and evt.start_time and evt.start_time >= now:
                candidates.append(evt)
        if not candidates:
            return None
        candidates.sort(key=lambda e: e.start_time)
        return candidates[0]

    def get_game_name(self, game_id: str) -> str:
        """获取游戏中文名"""
        return self.config.get("games", {}).get(game_id, {}).get("name", game_id)

    def get_today_events(self) -> list[GameUpdateEvent]:
        """获取当天发生的更新/维护事件"""
        today = datetime.now().date()
        all_events = self.get_all_events()
        today_events = []
        for evt in all_events:
            if evt.calendar_hidden:
                continue
            if evt.start_time and evt.start_time.date() == today:
                today_events.append(evt)
            elif evt.end_time and evt.end_time.date() == today:
                today_events.append(evt)
        return today_events


# ---------------------------------------------------------------------------
# Task 7: 日历窗口 UI
# ---------------------------------------------------------------------------
try:
    import tkinter as tk
    from tkinter import ttk
    _HAS_TK = True
except ImportError:
    _HAS_TK = False


# ---------------------------------------------------------------------------
# 日历窗口：甘特图视图
# ---------------------------------------------------------------------------
CLASS_GANTT = (
    "#e74c3c",  # version 红色
    "#e67e22",  # maintenance 橙色
    "#3498db",  # activity 蓝色
)
TYPE_ICONS = {"version": "📦", "maintenance": "🔧", "activity": "🎉"}
TYPE_LABELS = {"version": "版本", "maintenance": "维护", "activity": "活动"}

# AI 子类型 → 色号（13色，四大色系，确保白字可读）
SUBTYPE_COLORS = {
    # 红橙系 —— 重要/版本/竞技
    "版本更新": "#e74c3c",
    "维护":     "#e67e22",
    "赛事竞技": "#ff7043",
    # 紫粉系 —— 氪金/装扮
    "卡池开放": "#9b59b6",
    "皮肤售卖": "#e91e63",
    "角色展示": "#ce93d8",
    # 蓝绿系 —— 活动/预告/线上线下
    "游戏内活动": "#3498db",
    "版本前瞻": "#5c6bc0",
    "线上活动": "#1abc9c",
    "线下活动": "#2ecc71",
    # 棕灰系 —— 福利/周边/兜底
    "福利签到": "#f39c12",
    "周边售卖": "#8d6e63",
    "其他":     "#90a4ae",
}

# AI 子类型 → 短 emoji（用于窄色块）
SUBTYPE_EMOJI = {
    "版本更新": "📦",
    "维护":     "🔧",
    "赛事竞技": "🏆",
    "卡池开放": "🫙",
    "皮肤售卖": "👗",
    "角色展示": "🖼️",
    "游戏内活动": "🎉",
    "版本前瞻": "🔮",
    "线上活动": "🌐",
    "线下活动": "🏟️",
    "福利签到": "🎁",
    "周边售卖": "🛍️",
    "其他":     "📄",
}


class CalendarWindow:
    """游戏更新日历 —— 甘特图视图（过去7天 → 未来30天）"""

    WIDTH = 1100
    HEIGHT = 800
    LEFT_PANEL = 96         # 左侧游戏名栏宽度
    HEADER_H = 52           # 顶部日期头部高度
    ROW_H = 26              # 单条 lane 高度
    GAME_GAP = 2            # 游戏行间留白

    def __init__(self, parent: tk.Tk, tracker: "BiliTracker"):
        if not _HAS_TK:
            raise RuntimeError("Tkinter 不可用")
        self.win = tk.Toplevel(parent)
        self.win.title("游戏更新日历 - 甘特图")
        self.win.geometry(f"{self.WIDTH}x{self.HEIGHT}")
        self.win.transient(parent)
        self._center_on_parent(parent)
        self.tracker = tracker
        self._tooltip = None
        self._block_map: dict[int, GameUpdateEvent] = {}  # canvas item_id → event
        self._build_ui()
        self.win.update_idletasks()  # 确保布局完成后再绘制
        print(f"[CalendarWindow] 事件总数: {len(self.tracker.get_all_events())}")
        self._refresh_gantt()
        print(f"[CalendarWindow] 初始化完成, Canvas items: {len(self._gantt_canvas.find_all())}")

    # ----------------------------------------------------------------
    # UI 构建
    # ----------------------------------------------------------------
    def _center_on_parent(self, parent: tk.Tk) -> None:
        """居中于父窗口"""
        self.win.update_idletasks()
        pw = parent.winfo_width()
        ph = parent.winfo_height()
        px = parent.winfo_x()
        py = parent.winfo_y()
        self.win.geometry(f"+{px + (pw - self.WIDTH) // 2}+{py + (ph - self.HEIGHT) // 2}")

    def _build_ui(self) -> None:
        """构建界面：工具栏 + Canvas 甘特图 + 底部详情"""
        # 顶部工具栏（和之前一致）
        toolbar = ttk.Frame(self.win, padding=(8, 6))
        toolbar.pack(fill="x")

        ttk.Label(toolbar, text="筛选:").pack(side="left", padx=(0, 4))
        game_names = ["全部"]
        for info in self.tracker.config.get("games", {}).values():
            name = info.get("name", "")
            if name and name not in game_names:
                game_names.append(name)
        self._game_filter = ttk.Combobox(toolbar, values=game_names, state="readonly", width=12)
        self._game_filter.set("全部")
        self._game_filter.pack(side="left", padx=4)
        self._game_filter.bind("<<ComboboxSelected>>", lambda e: self._refresh_gantt())

        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=8)

        # 日期筛选
        today = datetime.now()
        ttk.Label(toolbar, text="从:").pack(side="left")
        self._date_from_var = tk.StringVar(value=(today - timedelta(days=7)).strftime("%m/%d"))
        self._date_from_entry = ttk.Entry(toolbar, textvariable=self._date_from_var, width=7)
        self._date_from_entry.pack(side="left", padx=2)
        ttk.Label(toolbar, text="到:").pack(side="left")
        self._date_to_var = tk.StringVar(value=(today + timedelta(days=30)).strftime("%m/%d"))
        self._date_to_entry = ttk.Entry(toolbar, textvariable=self._date_to_var, width=7)
        self._date_to_entry.pack(side="left", padx=2)
        ttk.Button(toolbar, text="筛选", width=4, command=self._refresh_gantt).pack(side="left", padx=4)
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=8)
        self._refresh_btn = ttk.Button(toolbar, text="后台刷新", command=self._bg_refresh)
        self._refresh_btn.pack(side="left", padx=4)
        ttk.Label(toolbar, text="抓取条数:").pack(side="left", padx=(4, 0))
        self._max_dyn_var = tk.StringVar(value=str(self.tracker.config.get("max_dynamics", 30)))
        self._max_dyn_entry = ttk.Entry(toolbar, textvariable=self._max_dyn_var, width=4)
        self._max_dyn_entry.pack(side="left", padx=2)
        self._max_dyn_entry.bind("<FocusOut>", self._save_max_dynamics)
        self._max_dyn_entry.bind("<Return>", self._save_max_dynamics)
        self._status_label = ttk.Label(toolbar, text="")
        self._status_label.pack(side="right", padx=8)

        # 主体：四区 Canvas（首行冻结 + 首列冻结）
        gantt_frame = ttk.Frame(self.win)
        gantt_frame.pack(fill="both", expand=True, padx=8, pady=(0, 0))

        # 行/列权重：行0（首行）固定高度，行1（内容）伸缩；列0（游戏名）固定宽度，列1（甘特图）伸缩
        gantt_frame.rowconfigure(0, minsize=self.HEADER_H, weight=0)
        gantt_frame.rowconfigure(1, weight=1)
        gantt_frame.columnconfigure(0, minsize=self.LEFT_PANEL, weight=0)
        gantt_frame.columnconfigure(1, weight=1)

        # (0,0) 角落
        self._corner_canvas = tk.Canvas(gantt_frame, bg="#f5f6fa", width=self.LEFT_PANEL,
                                         height=self.HEADER_H, highlightthickness=0)
        self._corner_canvas.grid(row=0, column=0, sticky="nsew")

        # (0,1) 首行冻结——时间轴
        self._header_canvas = tk.Canvas(gantt_frame, bg="#f5f6fa", height=self.HEADER_H,
                                         highlightthickness=0, xscrollincrement=1)
        self._header_canvas.grid(row=0, column=1, sticky="ew")

        # (1,0) 左侧冻结——游戏名
        self._side_canvas = tk.Canvas(gantt_frame, bg="#f5f6fa", width=self.LEFT_PANEL,
                                       highlightthickness=0, yscrollincrement=1)
        self._side_canvas.grid(row=1, column=0, sticky="ns")

        # (1,1) 右侧滚动——甘特图
        self._gantt_canvas = tk.Canvas(gantt_frame, bg="#ffffff", highlightthickness=0,
                                        yscrollincrement=1)
        self._gantt_canvas.grid(row=1, column=1, sticky="nsew")

        # (1,2) 垂直滚动条
        self._v_scroll = ttk.Scrollbar(gantt_frame, orient="vertical",
                                        command=self._on_dual_yview)
        self._v_scroll.grid(row=1, column=2, sticky="ns")

        # (2,1) 水平滚动条
        self._h_scroll = ttk.Scrollbar(gantt_frame, orient="horizontal",
                                        command=self._on_dual_xview)
        self._h_scroll.grid(row=2, column=1, sticky="ew")

        # 同步滚动
        self._gantt_canvas.configure(
            xscrollcommand=lambda *a: (self._h_scroll.set(*a), self._header_canvas.xview("moveto", a[0])),
            yscrollcommand=lambda *a: (self._v_scroll.set(*a), self._side_canvas.yview("moveto", a[0])),
        )
        self._header_canvas.configure(xscrollcommand=self._h_scroll.set)
        self._side_canvas.configure(yscrollcommand=self._v_scroll.set)
        self._side_canvas.bind("<MouseWheel>", lambda e: self._gantt_canvas.yview_scroll(-1 * (e.delta // 120), "units"))
        self._header_canvas.bind("<MouseWheel>", lambda e: self._gantt_canvas.xview_scroll(-1 * (e.delta // 120), "units"))

        self._gantt_canvas.bind("<Button-1>", self._on_gantt_click)
        self._gantt_canvas.bind("<Button-3>", self._on_gantt_context_menu)
        self._gantt_canvas.bind("<Motion>", self._on_gantt_hover)

        # 详情区（htmlframe 内嵌渲染）
        detail_frame = ttk.LabelFrame(self.win, text="事件详情（点击色块查看）", padding=4)
        detail_frame.pack(fill="x", padx=8, pady=(0, 4), ipady=0)
        detail_frame.pack_propagate(False)
        detail_frame.configure(height=180)
        self._detail_text = tk.Text(detail_frame, height=15, wrap="word", cursor="arrow")
        self._detail_text.pack(fill="both", expand=True)
        self._detail_text.configure(state="disabled")
        self._detail_text.tag_config("link", foreground="#0066cc", underline=True)
        self._detail_text.tag_bind("link", "<Button-1>", self._on_link_click)
        self._detail_text.tag_bind("link", "<Enter>", lambda e: self._detail_text.configure(cursor="hand2"))
        self._detail_text.tag_bind("link", "<Leave>", lambda e: self._detail_text.configure(cursor="arrow"))

        # 图例
        legend = ttk.Frame(self.win, padding=(8, 2))
        legend.pack(fill="x")
        # 主类型
        for color, label in zip(CLASS_GANTT, ["版本更新", "维护公告", "活动"]):
            ttk.Label(legend, text=f"  ■ {label}", foreground=color).pack(side="left", padx=6)
        # 常用子类型（带 AI 后扩展的色）
        for subtype in ("卡池开放", "皮肤售卖", "线下活动", "版本前瞻"):
            c = SUBTYPE_COLORS.get(subtype, "#999")
            ttk.Label(legend, text=f"  ■ {subtype}", foreground=c,
                      font=("Microsoft YaHei UI", 8)).pack(side="left", padx=4)
        ttk.Label(legend, text="  ┆ 今天", foreground="#e74c3c").pack(side="left", padx=6)
        self._count_label = ttk.Label(legend, text="共 0 条事件")
        self._count_label.pack(side="right")

    def _on_dual_yview(self, *args) -> None:
        """双 Canvas 同步纵向滚动"""
        self._side_canvas.yview(*args)
        self._gantt_canvas.yview(*args)

    def _on_dual_xview(self, *args) -> None:
        """双 Canvas 同步水平滚动"""
        self._header_canvas.xview(*args)
        self._gantt_canvas.xview(*args)

    def _build_gantt_data(self) -> tuple[list[dict], dict[str, dict], datetime, datetime, int]:
        """返回 (blocks, game_rows, start_date, end_date, total_days)"""
        events = [
            event for event in self.tracker.get_all_events()
            if not getattr(event, "calendar_hidden", False)
        ]
        selected = self._game_filter.get()

        # 游戏筛选
        if selected != "全部":
            events = [e for e in events if self.tracker.get_game_name(e.game_id) == selected]

        # 日期筛选：从工具栏读取用户输入的日期范围
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        win_start, win_end = today - timedelta(days=7), today + timedelta(days=30)
        try:
            df = datetime.strptime(self._date_from_var.get().strip(), "%m/%d")
            dt = datetime.strptime(self._date_to_var.get().strip(), "%m/%d")
            win_start = today.replace(month=df.month, day=df.day)
            win_end = today.replace(month=dt.month, day=dt.day)
            if win_end < win_start:
                win_start, win_end = win_end, win_start
            # 确保 end 不早于 start（跨年情况）
            if win_start.month > win_end.month and win_start.year == win_end.year:
                win_start = win_start.replace(year=win_start.year - 1)
        except ValueError:
            pass  # 格式不对就用默认窗口

        if not events:
            return [], {}, win_start, win_end, (win_end - win_start).days

        total_days = (win_end - win_start).days
        if total_days < 1:
            total_days = 1

        # 按游戏分组
        game_events: dict[str, list[GameUpdateEvent]] = {}
        for e in events:
            game_events.setdefault(e.game_id, []).append(e)

        # Lane 分配（贪心算法）
        blocks: list[dict] = []
        game_rows: dict[str, dict] = {}
        current_y = self.HEADER_H

        for gid, evts in game_events.items():
            gname = self.tracker.get_game_name(gid)
            # 按 start_time 排序
            evts.sort(key=lambda e: e.start_time or datetime.min)
            lanes: list[Optional[datetime]] = []  # 每条 lane 最后一条事件的 end_time

            for evt in evts:
                st = evt.ai_start or evt.start_time
                if not st:
                    continue
                # 默认 end_time（无精确结束时间时的估算宽度）
                # AI 类型名（中文）→ 内部类型名（英文）
                _ATYPE_MAP = {"版本更新":"version", "维护":"maintenance", "活动":"activity"}
                etype_display = _ATYPE_MAP.get(evt.ai_type, "") or evt.event_type
                et = evt.ai_end or evt.end_time
                if not et:
                    if etype_display == "maintenance":
                        et = st + timedelta(hours=12)
                    elif etype_display == "activity":
                        et = st + timedelta(days=7)
                    else:
                        et = st + timedelta(days=1)

                # 裁剪到窗口内
                if et < win_start or st > win_end:
                    continue
                clip_st = max(st, win_start)
                clip_et = min(et, win_end)

                # 找第一个空闲 lane
                assigned = -1
                for li, last_end in enumerate(lanes):
                    if last_end is None or st >= last_end:
                        assigned = li
                        break
                if assigned < 0:
                    assigned = len(lanes)
                    lanes.append(None)
                lanes[assigned] = et

                x = int((clip_st - win_start).total_seconds() / 86400 * self._day_width(total_days))
                w = max(6, int((clip_et - clip_st).total_seconds() / 86400 * self._day_width(total_days)))
                y = current_y + assigned * self.ROW_H

                # 优先用 AI 摘要，否则取标题前 60 字
                max_chars = max(1, w // 8)
                if evt.ai_summary:
                    full_title = evt.ai_summary
                else:
                    full_title = evt.title[:60].replace("#", "").strip()
                if w < 50:
                    etype_icon = TYPE_ICONS.get(evt.event_type, "")
                    label = SUBTYPE_EMOJI.get(evt.ai_subtype, etype_icon)
                elif w < 120:
                    label = full_title[:6]
                else:
                    label = full_title[:max_chars]

                blocks.append({
                    "x": x, "y": y, "w": w, "h": self.ROW_H - 2,
                    "color": SUBTYPE_COLORS.get(evt.ai_subtype)
                             or CLASS_GANTT[["version", "maintenance", "activity"].index(etype_display)]
                             if etype_display in ("version", "maintenance", "activity") else "#999",
                    "event": evt, "game_name": gname,
                    "label": label,
                })

            num_lanes = max(1, len(lanes))
            game_rows[gid] = {
                "name": gname, "y": current_y,
                "height": num_lanes * self.ROW_H + self.GAME_GAP,
                "lanes": num_lanes,
            }
            current_y += num_lanes * self.ROW_H + self.GAME_GAP

        canvas_w = total_days * self._day_width(total_days) + 20
        canvas_h = max(current_y + 20, self.HEIGHT - 150)
        self._gantt_canvas.configure(scrollregion=(0, 0, canvas_w, canvas_h))

        return blocks, game_rows, win_start, win_end, total_days

    def _day_width(self, total_days: int) -> int:
        """每天像素宽度（最少 38px，保证能放下日期标签）"""
        min_w = 38
        avail = self.win.winfo_width() - self.LEFT_PANEL - 30
        if avail < 200:
            avail = 900 - self.LEFT_PANEL - 30
        return max(min_w, avail // total_days)

    # ----------------------------------------------------------------
    # Canvas 绘制
    # ----------------------------------------------------------------
    def _refresh_gantt(self) -> None:
        """重建甘特图（四区 Canvas：首行冻结 + 首列冻结）"""
        try:
            self._gantt_canvas.delete("all")
            self._side_canvas.delete("all")
            self._header_canvas.delete("all")
            self._corner_canvas.delete("all")
            self._block_map.clear()
            self._tooltip = None

            blocks, game_rows, win_start, win_end, total_days = self._build_gantt_data()
            dw = self._day_width(total_days)
            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            total_w = total_days * dw + 20

            # ===== 首行冻结——时间轴（_header_canvas）=====
            for d in range(total_days + 1):
                date = win_start + timedelta(days=d)
                x = d * dw
                if date.day == 1:
                    self._header_canvas.create_line(x, 0, x, self.HEADER_H, fill="#e0e0e0")
                    self._header_canvas.create_text(x + 4, self.HEADER_H // 2, anchor="w",
                        text=date.strftime("%Y年%m月"), fill="#333",
                        font=("Microsoft YaHei UI", 9, "bold"))
                elif date.day % 7 == 0:
                    self._header_canvas.create_line(x, 0, x, self.HEADER_H, fill="#f0f0f0")
                label = str(date.day) if date.day % 2 == 1 else date.strftime("%m/%d")
                self._header_canvas.create_text(x + dw // 2, self.HEADER_H // 2,
                    text=label, fill="#999", font=("Microsoft YaHei UI", 8))
            self._header_canvas.create_rectangle(0, self.HEADER_H - 2, total_w, self.HEADER_H,
                fill="#ccc", outline="")
            self._header_canvas.configure(scrollregion=(0, 0, total_w, self.HEADER_H))

            # ===== 左侧冻结——游戏名（_side_canvas，y 偏移 -HEADER_H）=====
            for gid, row in game_rows.items():
                gy, gh = row["y"] - self.HEADER_H, row["height"]
                self._side_canvas.create_rectangle(
                    0, gy, self.LEFT_PANEL, gy + gh,
                    fill="#fafbfd", outline="#eee")
                self._side_canvas.create_text(
                    self.LEFT_PANEL // 2, gy + gh // 2,
                    text=row["name"], fill="#333",
                    font=("Microsoft YaHei UI", 9, "bold"))

            last_row = list(game_rows.values())[-1] if game_rows else {"y": self.HEADER_H, "height": 0}
            side_h = max(last_row["y"] + last_row["height"] - self.HEADER_H + 20, self.HEIGHT - 150)
            self._side_canvas.configure(scrollregion=(0, 0, self.LEFT_PANEL, side_h))

            # ===== 角落 =====
            self._corner_canvas.create_rectangle(
                0, 0, self.LEFT_PANEL, self.HEADER_H, fill="#f5f6fa", outline="#e0e0e0")
            self._corner_canvas.create_text(
                self.LEFT_PANEL // 2, self.HEADER_H // 2,
                text="游戏", fill="#666",
                font=("Microsoft YaHei UI", 9, "bold"))

            # ===== 右侧滚动——甘特图内容（_gantt_canvas，y 偏移 -HEADER_H）=====
            # 网格线（垂直，与 header 对齐）
            for d in range(total_days + 1):
                date = win_start + timedelta(days=d)
                x = d * dw
                if date.day == 1:
                    self._gantt_canvas.create_line(x, 0, x, 99999, fill="#e0e0e0", tags="grid")
                elif date.day % 7 == 0:
                    self._gantt_canvas.create_line(x, 0, x, 99999, fill="#f0f0f0", tags="grid")

            # 游戏行背景
            for gid, row in game_rows.items():
                gy = row["y"] - self.HEADER_H
                self._gantt_canvas.create_rectangle(
                    0, gy, total_w, gy + row["height"],
                    fill="", outline="#eee", tags="grid")

            # 事件色块
            for block in blocks:
                b_color = block["color"]
                bx, by, bw, bh = block["x"], block["y"] - self.HEADER_H, block["w"], block["h"]
                rid = self._gantt_canvas.create_rectangle(
                    bx, by, bx + bw, by + bh,
                    fill=b_color, outline=self._darken(b_color), width=1, tags=("block",))
                self._block_map[rid] = block["event"]
                if bw > 30:
                    text_id = self._gantt_canvas.create_text(
                        bx + 4, by + bh // 2,
                        text=block["label"], fill="#fff", anchor="w",
                        font=("Microsoft YaHei UI", 8), tags=("block",))
                    self._block_map[text_id] = block["event"]

            # 今天红线（跨 header + 内容区）
            if win_start <= today <= win_end:
                today_x = int((today - win_start).total_seconds() / 86400 * dw)
                y2 = max(r["y"] - self.HEADER_H + r["height"] for r in game_rows.values()) if game_rows else 400
                # header 部分
                self._header_canvas.create_line(
                    today_x, 0, today_x, self.HEADER_H,
                    fill="#e74c3c", dash=(6, 3), width=2)
                self._header_canvas.create_text(
                    today_x, self.HEADER_H - 4, text="今天", fill="#e74c3c",
                    font=("Microsoft YaHei UI", 8, "bold"), anchor="s")
                # gantt 部分
                self._gantt_canvas.create_line(
                    today_x, 0, today_x, y2,
                    fill="#e74c3c", dash=(6, 3), width=2, tags="grid")

            gantt_h = max(y2 + 20, self.HEIGHT - 150)
            self._gantt_canvas.configure(scrollregion=(0, 0, total_w, gantt_h))
            self._count_label.configure(text=f"共 {len(blocks)} 个事件 | "
                f"{win_start.strftime('%m/%d')} ~ {win_end.strftime('%m/%d')}")

        except Exception as exc:
            import traceback
            self._detail_text.configure(state="normal")
            self._detail_text.delete("1.0", "end")
            self._detail_text.insert("1.0",
                f"甘特图渲染失败: {exc}\n\n{traceback.format_exc()}\n\n请尝试「后台刷新」重新同步数据。")
            self._detail_text.configure(state="disabled")
            self._count_label.configure(text="渲染失败")


    @staticmethod
    def _darken(hex_color: str, factor: float = 0.8) -> str:
        """颜色变暗"""
        c = hex_color.lstrip("#")
        rgb = tuple(int(c[i:i+2], 16) for i in (0, 2, 4))
        return "#" + "".join(f"{max(0, int(v * factor)):02x}" for v in rgb)

    # ----------------------------------------------------------------
    # 交互
    # ----------------------------------------------------------------
    def _on_gantt_hover(self, event: tk.Event) -> None:
        """鼠标悬停 → tooltip"""
        # 清除旧 tooltip
        if self._tooltip:
            self._gantt_canvas.delete(self._tooltip)
            self._tooltip = None

        cx = self._gantt_canvas.canvasx(event.x)
        cy = self._gantt_canvas.canvasy(event.y)
        items = self._gantt_canvas.find_overlapping(cx - 1, cy - 1, cx + 1, cy + 1)
        for item_id in items:
            evt = self._block_map.get(item_id)
            if evt:
                summary_line = f"\n📝 {evt.ai_summary}" if evt.ai_summary else ""
                tip_text = (
                    f"{TYPE_ICONS.get(evt.event_type, '')} {evt.title[:40]}\n"
                    f"类型: {TYPE_LABELS.get(evt.event_type, evt.event_type)}"
                    f"{' → ' + evt.ai_subtype if evt.ai_subtype else ''}\n"
                    f"时间: {evt.start_time.strftime('%Y-%m-%d %H:%M') if evt.start_time else '?'}"
                    f"{' ~ ' + evt.end_time.strftime('%Y-%m-%d %H:%M') if evt.end_time else ''}"
                    f"{summary_line}"
                )
                tip_y = cy - 50 if cy > self.HEADER_H + 60 else cy + 20
                self._tooltip = self._gantt_canvas.create_window(
                    cx + 10, tip_y, anchor="w", window=tk.Label(
                        self._gantt_canvas, text=tip_text, bg="#333", fg="#fff",
                        font=("Consolas", 9), padx=6, pady=4, justify="left"))
                return

    def _on_gantt_click(self, event: tk.Event) -> None:
        """点击色块 → 显示详情"""
        cx = self._gantt_canvas.canvasx(event.x)
        cy = self._gantt_canvas.canvasy(event.y)
        items = self._gantt_canvas.find_overlapping(cx - 1, cy - 1, cx + 1, cy + 1)
        for item_id in items:
            evt = self._block_map.get(item_id)
            if evt:
                gname = self.tracker.get_game_name(evt.game_id)
                etype = TYPE_LABELS.get(evt.event_type, evt.event_type)
                icon = TYPE_ICONS.get(evt.event_type, "")
                st_str = (evt.ai_start or evt.start_time).strftime("%Y-%m-%d %H:%M") if (evt.ai_start or evt.start_time) else "?"
                et_str = (evt.ai_end or evt.end_time).strftime("%Y-%m-%d %H:%M") if (evt.ai_end or evt.end_time) else "?"
                conf = int(evt.confidence * 100)
                self._detail_text.configure(state="normal")
                self._detail_text.delete("1.0", "end")
                ai_block = ""
                if evt.ai_summary:
                    ai_block = (f"\n🤖 AI分析:\n"
                        f"  摘要: {evt.ai_summary}\n"
                        f"  类型: {evt.ai_type or '?'}"
                        f"{' → ' + evt.ai_subtype if evt.ai_subtype else ''}\n"
                        f"  时间: {(evt.ai_start.strftime('%m/%d') if evt.ai_start else '?')}"
                        f" ~ {(evt.ai_end.strftime('%m/%d') if evt.ai_end else '?')}\n"
                        f"{'─' * 50}\n")
                self._detail_text.insert("end",
                    f"{icon} {evt.title}\n"
                    f"游戏: {gname}    类型: {etype}    置信度: {conf}%\n"
                    f"时间: {st_str} ~ {et_str}\n"
                    f"{ai_block}"
                    f"{evt.raw_text[:500]}\n"
                    f"{'─' * 50}\n"
                    f"链接: ")
                self._detail_text.insert("end", evt.source_url, "link")
                self._detail_text.configure(state="disabled")
                return

    def _on_gantt_context_menu(self, event: tk.Event) -> str:
        """右键色块 → 提供日历软删除操作。"""
        cx = self._gantt_canvas.canvasx(event.x)
        cy = self._gantt_canvas.canvasy(event.y)
        items = self._gantt_canvas.find_overlapping(cx - 1, cy - 1, cx + 1, cy + 1)
        for item_id in items:
            evt = self._block_map.get(item_id)
            if not evt:
                continue
            menu = tk.Menu(self.win, tearoff=0)
            menu.add_command(
                label="从日历隐藏（保留缓存）",
                command=lambda selected=evt: self._hide_calendar_event(selected),
            )
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
            return "break"
        return "break"

    def _hide_calendar_event(self, event: GameUpdateEvent) -> None:
        """保留事件缓存，仅从旧版甘特图和通知范围中隐藏。"""
        from tkinter import messagebox

        if not messagebox.askyesno(
            "从日历隐藏事件",
            f"确定要隐藏“{event.title[:80]}”吗？\n\n事件原文仍会保留，但之后不再显示或推送。",
            parent=self.win,
        ):
            return
        if self.tracker.set_calendar_hidden(event.dynamic_id, True):
            self._refresh_gantt()
            self._status_label.configure(text="事件已隐藏，缓存仍保留")

    @staticmethod
    def _on_link_click(event: tk.Event) -> None:
        """点击 Text 中的链接 → 打开浏览器"""
        try:
            idx = event.widget.index(f"@{event.x},{event.y}")
            # 取当前行文本，从中提取 URL
            line_text = event.widget.get(f"{idx} linestart", f"{idx} lineend")
            # 从行中找到 http 开头的 URL
            import re as _re
            match = _re.search(r"https?://\S+", line_text)
            if match:
                webbrowser.open(match.group(0))
        except Exception:
            pass

    def _bg_refresh(self) -> None:
        """后台同步后刷新"""
        self._refresh_btn.configure(state="disabled", text="同步中...")
        self._status_label.configure(text="正在同步...")

        # 重新加载配置（支持新增游戏）
        self.tracker.config = ConfigManager.load()
        self._reload_game_filter()

        def _do_sync():
            import asyncio
            try:
                new_events = asyncio.run(self.tracker.sync(force=True))
                self.win.after(0, self._on_sync_done, new_events)
            except Exception as exc:
                self.win.after(0, self._on_sync_error, str(exc))

        import threading
        threading.Thread(target=_do_sync, daemon=True).start()

    def _on_sync_done(self, new_events: list) -> None:
        """同步完成回调"""
        self._refresh_btn.configure(state="normal", text="后台刷新")
        self._status_label.configure(text=f"同步完成，{len(new_events)} 个新事件")
        self._refresh_gantt()
        self.win.after(3000, lambda: self._status_label.configure(text=""))

    def _reload_game_filter(self) -> None:
        """重新加载游戏筛选下拉框（支持运行时新增游戏）。"""
        game_names = ["全部"]
        for info in self.tracker.config.get("games", {}).values():
            name = info.get("name", "")
            if name and name not in game_names:
                game_names.append(name)
        current = self._game_filter.get()
        self._game_filter["values"] = game_names
        if current not in game_names:
            self._game_filter.set("全部")

    def _on_sync_error(self, error: str) -> None:
        """同步出错回调"""
        self._refresh_btn.configure(state="normal", text="后台刷新")
        self._status_label.configure(text=f"同步失败: {error}")

    def _save_max_dynamics(self, _event=None) -> None:
        """保存抓取条数到配置文件"""
        try:
            val = int(self._max_dyn_var.get().strip())
            val = max(1, min(100, val))
            self._max_dyn_var.set(str(val))
            self.tracker.config["max_dynamics"] = val
            ConfigManager.save(self.tracker.config)
            self._status_label.configure(text=f"抓取条数已设为 {val}")
            self.win.after(2000, lambda: self._status_label.configure(text=""))
        except ValueError:
            self._max_dyn_var.set(str(self.tracker.config.get("max_dynamics", 30)))


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------
def _print_config():
    """打印当前配置信息"""
    cfg = ConfigManager.load()
    games = cfg.get("games", {})
    print("=== B站游戏更新跟踪器 - 配置 ===")
    print("已配置 UID 的游戏:")
    for gid, info in games.items():
        uid = info.get("uid")
        name = info.get("name", gid)
        if uid:
            print(f"  [OK] {name} ({gid}): UID={uid}")
        else:
            print(f"  [--] {name} ({gid}): 未配置 UID")
    last = cfg.get("cache", {}).get("last_fetch")
    print(f"\n最近同步: {last or '从未'}")


def _print_events(events: list[GameUpdateEvent], tracker: BiliTracker):
    """打印事件列表"""
    if not events:
        print("\n暂无事件")
        return
    print(f"\n共 {len(events)} 个事件:")
    for i, evt in enumerate(events, 1):
        gname = tracker.get_game_name(evt.game_id) if evt.game_id else "未知"
        st = evt.start_time.strftime("%m/%d %H:%M") if evt.start_time else "???"
        et = evt.end_time.strftime("%m/%d %H:%M") if evt.end_time else ""
        time_str = f"{st} ~ {et}" if et else st
        print(f"  [{i}] [{evt.event_type}] {gname}: {evt.title[:60]}")
        print(f"      时间: {time_str}  (置信度: {evt.confidence})")


async def _cmd_fetch_all():
    """--fetch-all 命令处理"""
    print("[BiliTracker] 开始全量同步...")
    tracker = BiliTracker()

    def on_event(game_name, event):
        etype = "维护" if event.event_type == "maintenance" else "版本" if event.event_type == "version" else "活动"
        time_str = ""
        if event.start_time:
            time_str = event.start_time.strftime("%m月%d日")
        if event.end_time:
            time_str += f" - {event.end_time.strftime('%m月%d日 %H:%M')}"
        print(f"\n>>> [NEW] 新事件: {game_name} - {etype}")
        print(f"    {event.title[:80]}")
        if time_str:
            print(f"    [TIME] {time_str}")

    new_events = await tracker.sync(push_callback=on_event)

    print(f"\n{'='*40}")
    print(f"同步完成！发现 {len(new_events)} 个新事件")
    _print_events(new_events, tracker)

    # 获取最近版本更新
    nearest = tracker.get_nearest_update()
    if nearest:
        gname = tracker.get_game_name(nearest.game_id)
        print(f"\n最近版本更新: {gname}")
        print(f"   {nearest.title}")
        if nearest.start_time:
            print(f"   {nearest.start_time.strftime('%Y年%m月%d日')}")


def main():
    """命令行入口"""
    import sys as _sys
    if "--config" in _sys.argv:
        _print_config()
    elif "--fetch-all" in _sys.argv:
        asyncio.run(_cmd_fetch_all())
    else:
        print("用法:")
        print("  python bili_tracker.py --config     查看/修改 UID 配置")
        print("  python bili_tracker.py --fetch-all  触发全量同步")


if __name__ == "__main__":
    main()
