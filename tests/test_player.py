import importlib.util
import http.server
import json
import threading
import time
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("player", Path(__file__).parents[1] / "player.py")
player = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(player)


class PlayerHelpersTest(unittest.TestCase):
    def test_accepts_youtube_video_and_short_url(self):
        self.assertTrue(player.valid_video_url("https://www.youtube.com/watch?v=abc123"))
        self.assertTrue(player.valid_video_url("https://youtu.be/abc123"))

    def test_rejects_non_youtube_url(self):
        self.assertFalse(player.valid_video_url("https://example.com/video"))
        self.assertFalse(player.valid_video_url("javascript:alert(1)"))

    def test_formats_durations(self):
        self.assertEqual(player.format_duration(65), "1:05")
        self.assertEqual(player.format_duration(3661), "1:01:01")
        self.assertEqual(player.format_duration(None), "")

    def test_state_uses_private_file_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            original = player.STATE_PATH
            try:
                player.STATE_PATH = Path(directory) / "state" / "state.json"
                player.write_state({"url": "https://youtube.com/watch?v=abc", "title": "video"})
                self.assertEqual(player.read_state()["title"], "video")
                self.assertEqual(stat.S_IMODE(player.STATE_PATH.stat().st_mode), 0o600)
                self.assertEqual(list(player.STATE_PATH.parent.glob(".state-*")), [])
                player.STATE_PATH.unlink()
                player.STATE_PATH.write_bytes(b"x" * (player.MAX_STATE_BYTES + 1))
                self.assertEqual(player.read_state(), {})
                player.STATE_PATH.unlink()
                target = Path(directory) / "attacker-target"
                target.write_text("{}", encoding="utf-8")
                player.STATE_PATH.symlink_to(target)
                self.assertEqual(player.read_state(), {})
            finally:
                player.STATE_PATH = original

    def test_bounded_process_rejects_oversized_output(self):
        command = [sys.executable, "-c", "import sys; sys.stdout.write('x' * 128)"]
        with self.assertRaises(player.ResponseLimitError):
            player._run_bounded(command, timeout=2, max_bytes=32)

    def test_thumbnail_download_is_bounded(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/slow":
                    time.sleep(6)
                self.send_response(200)
                self.end_headers()
                try:
                    self.wfile.write(b"\xff\xd8\xff" + b"x" * (600000 if self.path == "/large" else 10))
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, format, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(player, "STATE_PATH", Path(directory) / "state" / "state.json"):
                url = f"http://127.0.0.1:{server.server_port}"
                self.assertTrue(player.download_thumbnail(url + "/ok", 0).startswith("file:///"))
                self.assertEqual(player.download_thumbnail(url + "/large", 1), "")
                start = time.monotonic()
                self.assertEqual(player.download_thumbnail(url + "/slow", 2), "")
                self.assertLess(time.monotonic() - start, 5.5)
                self.assertEqual(len(list(player.STATE_PATH.parent.glob("thumbnail-*"))), 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_downloader_commands_ignore_configuration(self):
        with patch.object(player, "_run_bounded_text", return_value=(0, '{"entries": []}', "")) as run:
            player.search("test", "en")
            player.metadata_for("https://youtube.com/watch?v=abc")
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            command = call.args[0]
            self.assertEqual(command[0], "yt-dlp")
            self.assertIn("--ignore-config", command)
            self.assertFalse(any("cookies" in arg for arg in command))

        with patch.object(player, "socket_is_alive", side_effect=[False, True]), \
             patch.object(type(player.SOCKET_PATH), "unlink"), \
             patch.object(player.subprocess, "run"), \
             patch.object(player, "get_property", return_value={"ignore-config": ""}), \
             patch.object(player.subprocess, "Popen") as popen:
            player.ensure_player()
        command = popen.call_args.args[0]
        self.assertIn("--ytdl-raw-options=ignore-config=", command)
        self.assertFalse(any("cookies" in arg for arg in command))

    def test_replaces_running_player_without_isolated_downloader(self):
        import subprocess
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(player, "SOCKET_PATH", Path(directory) / "mpv.sock"), \
             patch.object(player.subprocess, "run"):
            old = subprocess.Popen(["mpv", "--no-terminal", "--idle=yes", "--ytdl-raw-options=cookies-from-browser=firefox", "--input-ipc-server=" + str(player.SOCKET_PATH)])
            launched = []
            real_popen = subprocess.Popen
            try:
                deadline = time.monotonic() + 5
                while not player.socket_is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(player.socket_is_alive())
                self.assertNotIn("ignore-config", player.get_property("ytdl-raw-options") or {})
                with patch.object(player.subprocess, "Popen", side_effect=lambda *a, **kw: launched.append(real_popen(*a, **kw)) or launched[-1]):
                    player.ensure_player()
                self.assertIn("ignore-config", player.get_property("ytdl-raw-options"))
                self.assertIsNotNone(old.poll())
            finally:
                try:
                    player.ipc(["quit"])
                except (OSError, RuntimeError):
                    pass
                if old.poll() is None:
                    old.kill()
                old.wait()
                for process in launched:
                    process.wait(timeout=5)

    def test_search_caps_results_and_fields_before_qml(self):
        payload = {"entries": [{
            "id": "abc123",
            "title": "x" * 500,
            "channel": "c" * 500,
            "duration": 65,
            "thumbnail": "https://example.com/" + "x" * 1000,
        } for _ in range(20)]}
        with patch.object(player, "_run_bounded_text", return_value=(0, json.dumps(payload), "")), \
             patch.object(player, "download_thumbnail", return_value="") as download:
            result = player.search("test", "en")
        download.assert_any_call("https://i.ytimg.com/vi/abc123/hqdefault.jpg", 0)
        self.assertEqual(len(result["results"]), 8)
        self.assertLessEqual(len(result["results"][0]["title"]), 180)
        self.assertLessEqual(len(result["results"][0]["channel"]), 100)
        self.assertLessEqual(len(result["results"][0]["thumbnail"]), 512)


if __name__ == "__main__":
    unittest.main()
