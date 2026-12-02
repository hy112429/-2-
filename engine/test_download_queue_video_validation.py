"""下载队列的文件校验、转码与素材登记。"""
import subprocess
import tempfile
from contextlib import closing
import unittest
from pathlib import Path
from unittest.mock import patch

import download_queue as queue
from download_queue import NoRetryError, download_one

TEMP_ROOT = Path(r"D:\software\codex")


class FakeResponse:
    status_code = 200
    def __init__(self, payload: bytes):
        self.payload = payload
        self.headers = {"Content-Length": str(len(payload))}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def iter_content(self, _size):
        for offset in range(0, len(self.payload), _size):
            yield self.payload[offset:offset + _size]


class FakeSession:
    def __init__(self, payload: bytes = b"<html>bad</html>"):
        self.payload = payload
        self.requests = 0

    def get(self, *_args, **_kwargs):
        self.requests += 1
        return FakeResponse(self.payload)


class VideoValidationTest(unittest.TestCase):
    def test_rejects_html_in_video_task(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT if TEMP_ROOT.is_dir() else None) as directory:
            dest = Path(directory) / "video.mp4"
            with patch("download_queue.probe_codec", return_value=""):
                with self.assertRaises(NoRetryError):
                    download_one(FakeSession(), {"url": "https://example.com/video.mp4", "attempts": 0, "id": "qc-test", "verify_video": True}, dest, 10)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_suffix(".mp4.part").exists())


class ProductVideoValidationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            ffmpeg = queue.resolve_ffmpeg()
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc)) from exc

        with tempfile.TemporaryDirectory(dir=TEMP_ROOT if TEMP_ROOT.is_dir() else None) as directory:
            def make_video(codec: str) -> bytes:
                path = Path(directory) / f"{codec}.mp4"
                subprocess.run(
                    [ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x160:rate=16",
                     "-f", "lavfi", "-i", "sine=sample_rate=44100", "-t", "1",
                     "-c:v", codec, "-c:a", "aac", "-movflags", "+faststart", str(path)],
                    check=True, capture_output=True, timeout=15,
                )
                return path.read_bytes()

            cls.original_video = make_video("mpeg4")
            cls.h264_video = make_video("libx264")

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(dir=TEMP_ROOT if TEMP_ROOT.is_dir() else None))
        self.root = Path(temp)
        self.db_path = self.root / "test.db"
        self.con = self.enterContext(closing(queue.connect_db(str(self.db_path))))
        self.con.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT)")
        self.con.execute("INSERT INTO accounts VALUES (1, 'test account')")
        queue.ensure_asset_schema(self.con)
        product_id, video_id = "3849106504963719300", "7700100000000000000"
        self.dest = self.root / "account" / "2026-12-03" / product_id / f"{product_id}_{video_id}.mp4"
        self.task = {"id": f"{product_id}-{video_id}", "account_id": 1, "product_id": product_id,
                     "url": "https://example.test/video.mp4", "dest": str(self.dest),
                     "verify_video": True, "visual_dedupe": True}

    def run_download(self, payload: bytes, task=None):
        session = FakeSession(payload)
        with patch.object(queue, "emit") as events:
            result = queue.run_task(session, task or self.task, 2, 1, self.con, self.db_path)
        return result, session, events.call_args.args[0]

    def assert_failed_without_asset(self, result, event, reason):
        self.assertEqual(result["status"], "failed")
        self.assertEqual(event["status"], "failed")
        self.assertIn(reason, event["message"])
        self.assertEqual(event["attempts"], 0)
        self.assertNotIn("file_path", event)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM assets").fetchone(), (0,))
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_missing_ffmpeg_never_reaches_material_library(self):
        with patch.object(queue, "resolve_ffmpeg", side_effect=FileNotFoundError):
            result, session, event = self.run_download(self.original_video)
        self.assert_failed_without_asset(result, event, "找不到 FFmpeg")
        self.assertEqual(session.requests, 1)
        self.assertFalse(self.dest.exists())

    def test_nonzero_transcode_exit_cannot_publish_output(self):
        actual_run = subprocess.run

        def exit_nonzero(command, **kwargs):
            if "libx264" in command:
                output = Path(command[-1])
                self.assertEqual(output.suffix, ".part")
                self.assertFalse(self.dest.exists())
                output.write_bytes(self.h264_video)
                raise subprocess.CalledProcessError(7, command)
            return actual_run(command, **kwargs)

        with patch.object(queue.subprocess, "run", side_effect=exit_nonzero):
            result, _, event = self.run_download(self.original_video)
        self.assert_failed_without_asset(result, event, "视频转码失败：FFmpeg 退出码 7")
        self.assertFalse(self.dest.exists())

    def test_zero_exit_with_unplayable_output_cannot_register(self):
        actual_run = subprocess.run

        def truncated_output(command, **kwargs):
            if "libx264" not in command:
                return actual_run(command, **kwargs)
            Path(command[-1]).write_bytes(self.h264_video[:len(self.h264_video) * 3 // 4])
            return subprocess.CompletedProcess(command, 0, stdout="")

        with patch.object(queue.subprocess, "run", side_effect=truncated_output):
            result, _, event = self.run_download(self.original_video)
        self.assert_failed_without_asset(result, event, "成片完整解码失败")
        self.assertFalse(self.dest.exists())

    def test_verified_conversion_registers_final_mp4(self):
        with patch.object(queue.subprocess, "run", wraps=subprocess.run) as calls:
            result, _, event = self.run_download(self.original_video)
        self.assertEqual(result["status"], "success")
        self.assertIn("已转码 mpeg4→H.264/AAC", event["message"])
        self.assertEqual(result["bytes"], self.dest.stat().st_size)
        command = next(call.args[0] for call in calls.call_args_list if "libx264" in call.args[0])
        bundled = Path(queue.__file__).resolve().parent / "bin" / "ffmpeg.exe"
        if bundled.is_file():
            self.assertEqual(Path(command[0]), bundled)
        self.assertEqual(queue._probe_product_video(self.dest), (True, "h264", "aac"))
        self.assertEqual(self.con.execute(
            "SELECT file_size, source_type, status, account_id, product_id FROM assets"
        ).fetchone(), (self.dest.stat().st_size, "web_download", "ready", 1, self.task["product_id"]))
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_compatible_video_does_not_reencode(self):
        result, _, _ = self.run_download(self.h264_video)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.dest.read_bytes(), self.h264_video)

    def test_invalid_existing_file_is_reported_and_preserved(self):
        payload = b"<html>old broken file</html>"
        self.dest.parent.mkdir(parents=True)
        self.dest.write_bytes(payload)
        result, session, event = self.run_download(self.h264_video)
        self.assert_failed_without_asset(result, event, "已有文件校验未通过")
        self.assertEqual(session.requests, 0)
        self.assertEqual(self.dest.read_bytes(), payload)

    def test_certified_cart_download_keeps_its_existing_skip_flow(self):
        self.dest.parent.mkdir(parents=True)
        self.dest.write_bytes(b"existing file")
        task = {**self.task, "id": f"cart-1-{self.task['id']}"}
        result, session, event = self.run_download(self.h264_video, task)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(event["status"], "skipped")
        self.assertEqual(session.requests, 0)


if __name__ == "__main__":
    unittest.main()
