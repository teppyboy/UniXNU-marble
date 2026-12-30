import unittest

from marble_lock_trace import EVENTS, SLEEP, WAKE, summarize


def event(ms, text, pid=30):
    return f'2026-12-31 06:26:05.{ms:03} Df SpringBoard[{pid}:158] {text}'


class LockTraceTest(unittest.TestCase):
    def test_signed_rearm_and_first_update(self):
        rows = list(summarize([event(20, EVENTS['idle_rearmed_ms']), event(28, WAKE),
                               event(31, EVENTS['clock_ms']), event(36, EVENTS['clock_ms']),
                               event(40, SLEEP), event(45, EVENTS['poster_ms'])]))
        self.assertEqual(rows, [dict(wake='2026-12-31 06:26:05.028', programmatic=0,
                                     idle_rearmed_ms=-8, clock_ms=3)])

    def test_no_cross_wake_or_process_leak(self):
        rows = list(summarize([event(0, WAKE + ' (programmatic x)'), event(5, WAKE),
                               event(15, EVENTS['poster_ms'], 31), event(20, EVENTS['clock_ms'])]))
        self.assertEqual([r['programmatic'] for r in rows], [1, 0])
        self.assertTrue(all(not set(EVENTS).intersection(row) for row in rows))
