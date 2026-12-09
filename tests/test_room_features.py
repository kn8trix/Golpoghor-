import time
import unittest

from app.security import convert_subtitle_to_vtt


class SubtitleConversionTests(unittest.TestCase):
    def test_srt_is_converted_to_webvtt(self):
        source = b"1\r\n00:00:01,250 --> 00:00:02,500\r\nHello\r\n"

        self.assertEqual(
            convert_subtitle_to_vtt(source, ".srt"),
            "WEBVTT\n\n1\n00:00:01.250 --> 00:00:02.500\nHello\n",
        )

    def test_malformed_srt_is_rejected(self):
        self.assertIsNone(convert_subtitle_to_vtt(b"00:00:01 --> 00:00:02\nHello", ".srt"))

    def test_webvtt_requires_header_and_timing(self):
        valid = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"
        self.assertIsNotNone(convert_subtitle_to_vtt(valid, ".vtt"))
        self.assertIsNone(convert_subtitle_to_vtt(b"00:00:01.000 --> 00:00:02.000", ".vtt"))


class ReconnectGraceTests(unittest.TestCase):
    def test_empty_room_survives_until_grace_expires(self):
        try:
            from app.rooms import RECONNECT_GRACE_SECONDS, RoomManager
        except ModuleNotFoundError as error:
            if error.name == "fastapi":
                self.skipTest("FastAPI dependency is not installed in this environment")
            raise

        manager = RoomManager()
        room = manager.create_room("Test")
        room.connections["viewer"] = None

        self.assertTrue(manager.disconnect(room.code, "viewer"))
        self.assertIs(manager.get_room(room.code), room)

        room.empty_since = time.monotonic() - RECONNECT_GRACE_SECONDS - 1
        self.assertIsNone(manager.get_room(room.code))


if __name__ == "__main__":
    unittest.main()