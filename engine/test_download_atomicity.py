"""下载/转码失败必须保留原片且不能把残缺文件作为成功断点。"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import download_queue as dq

class Response:
    status_code = 200
    def __init__(self, content, length):
        self.content = content
        self.headers = {"Content-Length": str(length)}
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def iter_content(self, _): yield self.content

class Session:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = 0
    def get(self, *_, **__):
        self.calls += 1
        return next(self.responses)

class DownloadAtomicityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dest = Path(self.temp.name) / "clip.mp4"
        self.task = {"id":"fixture-download", "url":"https://fixture.invalid/video", "attempts":0, "dest":str(self.dest)}
        self.addCleanup(patch.stopall)
        patch.object(dq, "emit").start()
        patch.object(dq.time, "sleep").start()
        dq.cancel_flag["value"] = False

    def test_truncated_response_never_becomes_final_file(self):
        with patch.object(dq, "ensure_h264", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "下载不完整"):
                dq.download_one(Session(Response(b"short", 100)), self.task, self.dest, 1)
        self.assertFalse(self.dest.exists(), "残缺文件不能占用正式目标路径")
        self.assertFalse(self.dest.with_suffix(".mp4.part").exists())

    def test_retry_fetches_complete_response_instead_of_skipping_partial(self):
        session = Session(Response(b"short", 100), Response(b"complete", 8))
        db = dq.connect_db(str(Path(self.temp.name) / "test.db"))
        self.addCleanup(db.close)
        with patch.object(dq, "ensure_h264", return_value=""):
            result = dq.run_task(session, self.task, 1, 1, db)
        self.assertEqual(result["status"], "success")
        self.assertEqual(session.calls, 2)
        self.assertEqual(self.dest.read_bytes(), b"complete")

    def test_transcoder_nonzero_exit_preserves_original(self):
        self.dest.write_bytes(b"original-video")
        def failed(command, **_):
            Path(command[-1]).write_bytes(b"broken-output")
            return SimpleNamespace(returncode=1, stderr="fixture encode failure")
        with patch.object(dq, "probe_codec", return_value="hevc"), patch.object(dq.subprocess, "run", side_effect=failed):
            note = dq.ensure_h264(self.dest)
        self.assertIn("转码失败", note)
        self.assertEqual(self.dest.read_bytes(), b"original-video")
        self.assertFalse(self.dest.with_suffix(".h264.mp4").exists())

    def test_empty_transcode_output_preserves_original(self):
        self.dest.write_bytes(b"original-video")
        def empty(command, **_):
            Path(command[-1]).touch()
            return SimpleNamespace(returncode=0, stderr="")
        with patch.object(dq, "probe_codec", return_value="hevc"), patch.object(dq.subprocess, "run", side_effect=empty):
            note = dq.ensure_h264(self.dest)
        self.assertIn("转码失败", note)
        self.assertEqual(self.dest.read_bytes(), b"original-video")

    def test_matching_codec_does_not_reencode(self):
        with patch.object(dq, "probe_codec", side_effect=["h264", "aac"]), patch.object(dq.subprocess, "run") as process:
            self.assertEqual(dq.ensure_h264(self.dest), "")
            process.assert_not_called()
