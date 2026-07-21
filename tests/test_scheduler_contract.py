import unittest
from dataclasses import dataclass

from scheduler import TaskRequest, _parse_group_info


@dataclass
class Game:
    id: str = "game"
    name: str = "游戏"
    concurrent_group: str = "客户端（并行）"


class SchedulerContractTests(unittest.TestCase):
    def test_macro_request_carries_runtime_identity(self):
        request = TaskRequest(Game(), "领取", kind="macro", macro_path="macros/game/a.macro", task_id="a")
        self.assertEqual(request.kind, "macro")
        self.assertEqual(request.task_id, "a")
        self.assertTrue(request.macro_path.endswith(".macro"))

    def test_group_parser_keeps_existing_parallel_behavior(self):
        self.assertEqual(_parse_group_info(Game()), ("client", True))
