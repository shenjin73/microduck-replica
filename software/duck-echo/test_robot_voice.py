import unittest

from robot_voice import DEFAULT_PRESET, PRESETS, RobotVoice


class RobotVoiceTests(unittest.TestCase):
    def test_streaming_state_matches_single_processing_call(self):
        raw = bytes(range(256)) * 32
        for preset in PRESETS:
            one = RobotVoice(preset).process(raw)
            stream = RobotVoice(preset)
            split = stream.process(raw[:100]) + stream.process(raw[100:])
            self.assertEqual(split, one)
            self.assertEqual(len(one), len(raw))
            self.assertNotEqual(one, raw)

    def test_default_preset_is_the_strong_robot_voice(self):
        voice = RobotVoice()
        self.assertEqual(voice.preset, DEFAULT_PRESET)
        self.assertEqual(voice.preset, 'robot')
        self.assertEqual(voice.p['ring'], 0.85)
        self.assertEqual(voice.p['bits'], 8)
        self.assertEqual(voice.p['hold'], 2)
        self.assertGreater(voice.p['pitch'], 1.0)

    def test_unknown_preset_is_rejected(self):
        with self.assertRaises(ValueError):
            RobotVoice('nope')


if __name__ == '__main__':
    unittest.main()
