import unittest

from app import _simple_bulk_plan


class SimpleBulkPlanningTests(unittest.TestCase):
    def test_priority_and_fill_order(self):
        rooms = [
            {"room": 2, "priority": 2, "horder": 0, "free": 5},
            {"room": 9, "priority": 1, "horder": 1, "free": 2},
            {"room": 1, "priority": 1, "horder": 0, "free": 1},
        ]
        plan = _simple_bulk_plan(rooms, 3)
        self.assertEqual([(r["room"], n) for r, n in plan], [(1, 1), (9, 2)])

    def test_no_partial_plan_when_capacity_is_insufficient(self):
        rooms = [{"room": 1, "priority": 1, "horder": 0, "free": 2}]
        self.assertIsNone(_simple_bulk_plan(rooms, 3))


if __name__ == "__main__":
    unittest.main()
