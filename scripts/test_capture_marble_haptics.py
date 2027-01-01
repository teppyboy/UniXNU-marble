import unittest

import capture_marble_haptics as haptics


class HapticsDecodeTests(unittest.TestCase):
    def test_runtime_names_all_32_words(self):
        runtime = haptics.decode_runtime(list(range(32)))
        self.assertEqual(len(runtime), 32)
        self.assertEqual(runtime['amplitude'], 19)
        self.assertEqual(runtime['open_flag'], 14)
        self.assertEqual(runtime['write_lateness_ms'], 26)
        self.assertEqual(runtime['reserved31'], 31)
        with self.assertRaises(ValueError):
            haptics.decode_runtime(list(range(31)))

    def test_probe_pin_groups(self):
        probe = haptics.decode_audio_probe(list(range(64)))
        for index, key in enumerate(('signal_transitions', 'silence_transitions', 'signal_high_samples')):
            self.assertEqual(probe[key]['gpio124_data1'], index * 4 + 3)

    def test_committed_snapshot(self):
        row = [2, 1, 2] + [0] * 125
        row[-1] = 42
        snapshot, = haptics.decode_audio_route_snapshots(row, 1)
        self.assertEqual(snapshot['host_time'], (2 << 32) | 1)
        self.assertEqual(snapshot['devices']['VirtualAudioDevice_Actuator']['input_activity_bits'], 42)
