import unittest

from robot_voice import RobotVoice


class RobotVoiceTests(unittest.TestCase):
    def test_streaming_state_matches_single_processing_call(self):
        raw = bytes(range(256)) * 32
        one = RobotVoice('standard').process(raw)
        stream = RobotVoice('standard')
        split = stream.process(raw[:100]) + stream.process(raw[100:])
        self.assertEqual(split, one)
        self.assertEqual(len(one), len(raw))
        self.assertNotEqual(one, raw)


if __name__ == '__main__':
    unittest.main()
