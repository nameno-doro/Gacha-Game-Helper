"""
推送鸣潮下次更新日期到企业微信
"""
import asyncio
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bili_tracker import BiliTracker, ConfigManager
from wecom_bot import push_update_found


async def main():
    print("=" * 50)
    print("B站游戏更新跟踪器 - 推送鸣潮下次更新")
    print("=" * 50)

    # 检查配置
    configured = ConfigManager.get_configured_games()
    print(f"已配置的游戏: {list(configured.keys())}")

    if "wuthering-waves" not in configured:
        print("错误: 鸣潮未配置 UID")
        return

    # 执行同步
    tracker = BiliTracker()

    def on_event(game_name, event):
        etype = "维护" if event.event_type == "maintenance" else "版本"
        print(f"  发现新事件: {game_name} [{etype}] {event.title[:60]}")

    print("\n[1/3] 正在同步鸣潮动态...")
    new_events = await tracker.sync(push_callback=on_event, force=True)
    print(f"  同步完成，新事件: {len(new_events)}")

    # 获取最近版本更新
    print("\n[2/3] 查找最近版本更新...")
    nearest = tracker.get_nearest_update()
    if not nearest:
        print("  未找到版本更新事件")
        # 直接取所有事件中的第一个 version 事件
        all_events = tracker.get_all_events()
        for evt in all_events:
            if (
                evt.event_type == "version"
                and evt.game_id == "wuthering-waves"
                and not getattr(evt, "calendar_hidden", False)
            ):
                nearest = evt
                break

    if not nearest:
        print("错误: 无法获取鸣潮更新信息")
        return

    game_name = tracker.get_game_name(nearest.game_id)
    date_str = nearest.start_time.strftime("%Y年%m月%d日") if nearest.start_time else "未知"
    print(f"  最近更新: {game_name} - {nearest.title[:80]}")
    print(f"  日期: {date_str}")
    print(f"  链接: {nearest.source_url}")

    # 推送至企业微信
    print("\n[3/3] 推送至企业微信...")
    date_short = nearest.start_time.strftime("%m月%d日") if nearest.start_time else "未知"
    ok = push_update_found(
        game_name=game_name,
        title=nearest.title[:80],
        date=date_short,
        source_url=nearest.source_url,
    )
    if ok:
        print("  ✅ 推送成功！")
    else:
        print("  ❌ 推送失败，请检查网络连接和 Webhook 配置")

    print("\n" + "=" * 50)
    print("完成！")

if __name__ == "__main__":
    asyncio.run(main())
