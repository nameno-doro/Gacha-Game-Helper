"""
推送全部9款游戏的最近更新日期到企业微信
"""
import asyncio
import sys
import os
sys.stdout.reconfigure(encoding='utf-8')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bili_tracker import BiliTracker, ConfigManager
from wecom_bot import push_update_found, _send_markdown


async def main():
    print("=" * 60)
    print("B站游戏更新跟踪器 - 推送全部游戏最近更新")
    print("=" * 60)

    configured = ConfigManager.get_configured_games()
    print(f"已配置的游戏数: {len(configured)}")

    if not configured:
        print("错误: 没有配置任何游戏的 UID")
        return

    # 执行全量同步
    tracker = BiliTracker()

    def on_event(game_name, event):
        print(f"  [NEW] {game_name}: {event.title[:50]}")

    print("\n[1/3] 正在同步所有游戏动态...")
    new_events = await tracker.sync(push_callback=on_event, force=True)
    print(f"  同步完成，新事件总数: {len(new_events)}")

    # 获取每个游戏的最近版本更新
    print("\n[2/3] 收集各游戏更新信息...")
    game_updates = []
    config_games = ConfigManager.load().get("games", {})

    for game_id in configured:
        game_name = config_games.get(game_id, {}).get("name", game_id)
        all_events = tracker.get_all_events()
        
        # 筛选该游戏的 events
        game_events = [
            e for e in all_events
            if e.game_id == game_id and not getattr(e, "calendar_hidden", False)
        ]
        # 按时间排序，取最近的 version 事件
        version_events = [e for e in game_events if e.event_type in ("version", "maintenance") and e.start_time]
        version_events.sort(key=lambda e: e.start_time)
        
        if version_events:
            nearest = version_events[0]
            game_updates.append((game_name, nearest))
            date_str = nearest.start_time.strftime("%Y-%m-%d") if nearest.start_time else "未知"
            print(f"  [{game_name}] {date_str}: {nearest.title[:60]}")
        else:
            print(f"  [{game_name}] 暂未找到更新事件")

    # 推送至企业微信
    print("\n[3/3] 推送至企业微信...")

    # 构建汇总消息，企业微信 Markdown 格式
    now_str = __import__('time').strftime("%Y/%m/%d %H:%M")
    content = (
        f"## 游戏版本更新汇总-{now_str}\n\n"
    )

    if game_updates:
        for game_name, evt in game_updates:
            date_str = evt.start_time.strftime("%m月%d日") if evt.start_time else "未知"
            title_short = evt.title[:50].replace("#", "").strip() or "新版本即将上线"
            content += (
                f"**{game_name}**\n"
                f"> {title_short}\n"
                f"> 更新日期：{date_str}\n"
                f"> [B站动态]({evt.source_url})\n\n"
            )
    else:
        content += "> 暂未获取到更新信息\n"

    # 发送汇总消息
    print(f"  推送内容长度: {len(content)} 字符")
    ok = _send_markdown(content)

    if ok:
        print("  ✅ 推送成功！")
    else:
        # 如果汇总消息太长，逐个推送
        print("  ⚠ 汇总推送失败，尝试逐个推送...")
        success_count = 0
        for game_name, evt in game_updates:
            date_str = evt.start_time.strftime("%m月%d日") if evt.start_time else "未知"
            title_short = evt.title[:80].replace("#", "").strip() or "新版本即将上线"
            ok_single = push_update_found(game_name, title_short, date_str, evt.source_url)
            if ok_single:
                success_count += 1
        print(f"  逐个推送完成: {success_count}/{len(game_updates)} 成功")

    print("\n" + "=" * 60)
    print("完成！")

if __name__ == "__main__":
    asyncio.run(main())
