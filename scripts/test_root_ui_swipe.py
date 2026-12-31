import unittest
from unittest.mock import patch

from root_ui import RootUI


class SwipeTiming(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.events = []
        self.ui = object.__new__(RootUI)
        self.ui.wait_idle = self.ack
        self.ui._send_input = lambda op, x, y: self.events.append((op, y, self.now))

    def ack(self):
        # A single delayed acknowledgement must not cause a catch-up burst.
        self.now += 0.045 if len(self.events) == 3 else 0.002

    def sleep(self, seconds):
        self.now += seconds

    def test_delayed_ack(self):
        with patch('root_ui.time.monotonic', lambda: self.now), patch('root_ui.time.sleep', self.sleep):
            timing = self.ui.swipe(540, 1800, 540, 600, 550, 85)
        self.assertEqual(timing['motion_ms'], 550)
        self.assertEqual(timing['gaps_over_two_frames'], 1)
        self.assertEqual(timing['max_send_gap_ms'], 45)
        self.assertEqual(self.events[-1][:2], (3, 600))
        self.assertGreaterEqual(self.events[-1][2] - self.events[0][2], .635)
        for op, y, t in self.events[:timing['reports']]:
            self.assertEqual(op, 2)
            self.assertAlmostEqual(y, 1800 - (t - self.events[0][2]) * 1200 / .55, delta=.51)

    def test_bad_input_never_touches_device(self):
        for y, ms in ((2400, 100), (0, 0)):
            with self.assertRaises(ValueError):
                self.ui.swipe(540, 100, 540, y, ms)
        self.assertEqual(self.events, [])


if __name__ == '__main__':
    unittest.main()
