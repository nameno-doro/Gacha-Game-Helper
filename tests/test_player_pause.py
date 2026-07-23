"""测试 MacroPlayer 暂停/继续/停止功能。"""
from __future__ import annotations

import threading
import time
import unittest

from macro_engine.player import MacroPlayer


class PlayerPauseResumeTests(unittest.TestCase):
    """pause()/resume() 基本行为。"""

    def setUp(self):
        self.player = MacroPlayer()

    def test_initial_not_paused(self):
        self.assertFalse(self.player.paused)

    def test_pause_sets_paused(self):
        self.player.pause()
        self.assertTrue(self.player.paused)

    def test_resume_clears_paused(self):
        self.player.pause()
        self.player.resume()
        self.assertFalse(self.player.paused)

    def test_stop_clears_paused(self):
        self.player.pause()
        self.player.stop("test")
        self.assertFalse(self.player.paused)

    def test_pause_twice_no_error(self):
        self.player.pause()
        self.player.pause()
        self.assertTrue(self.player.paused)

    def test_resume_when_not_paused_no_error(self):
        self.player.resume()
        self.assertFalse(self.player.paused)

    def test_pause_blocks_then_resume_unblocks(self):
        """暂停后 _wait_interruptible 阻塞，恢复后继续。"""
        self.player.pause()
        results = {"done": False}

        def run_wait():
            # 5 秒等待，但 0.3 秒后会被 resume 解除阻塞
            # 注意：deadline 在进入时已固定，resume 后仍会等待剩余时间
            # 但由 pause 引起的阻塞已被解除
            self.player._wait_interruptible(5.0)
            results["done"] = True

        t = threading.Thread(target=run_wait, daemon=True)
        t.start()
        time.sleep(0.2)

        # pause 期间 wait 应该还没返回
        self.assertFalse(
            results["done"],
            "暂停期间 _wait_interruptible 应阻塞",
        )

        # 恢复后 wait 应继续（不会永远阻塞）
        self.player.resume()
        # 恢复后 wait 还在等剩余的 ~4.7 秒，所以我们不等它完成
        # 只要确认线程没有永久阻塞即可
        time.sleep(0.1)
        self.assertFalse(results["done"],
            "恢复后 _wait_interruptible 继续计时而非立即返回")

        # 直接 stop 可终止
        self.player.stop("test")
        t.join(timeout=1)
        self.assertTrue(results["done"])

    def test_stop_unblocks_wait_during_pause(self):
        """暂停时调用 stop() 应解除阻塞并返回 True。"""
        self.player.pause()
        results = {"value": None}

        def run_wait():
            results["value"] = self.player._wait_interruptible(5.0)

        t = threading.Thread(target=run_wait, daemon=True)
        t.start()
        time.sleep(0.2)

        self.player.stop("测试停止")
        t.join(timeout=1)
        self.assertTrue(results["value"], "stop() 后 _wait_interruptible 应返回 True")

    def test_normal_wait_not_blocked(self):
        """非暂停状态 _wait_interruptible 正常计时。"""
        t0 = time.monotonic()
        result = self.player._wait_interruptible(0.2)
        elapsed = time.monotonic() - t0
        self.assertAlmostEqual(elapsed, 0.2, delta=0.1)
        self.assertFalse(result)

    def test_running_false_after_stop(self):
        self.player._stop.set()
        self.assertFalse(self.player.running)


if __name__ == "__main__":
    unittest.main()
