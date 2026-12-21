"""取消语音模型后的本地剪辑验证：只使用临时合成素材。"""

import hashlib
from array import array
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import auto_video_editor as editor


class ModelFreeEditorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.assertTrue(self.root.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.temp.cleanup()

    def test_legacy_model_check_does_not_read_source_or_import_model(self):
        with patch.object(editor, "probe_video", side_effect=AssertionError("不能探测素材")):
            result = editor._publish_speech_status(self.root / "不存在.mp4", self.root)
        self.assertFalse(result["speechModelRequired"])
        self.assertTrue(result["speechModelDisabled"])
        for name in ["transcribe", "transcribe_for_publish", "_prepare_speech_model", "_local_speech_model"]:
            self.assertFalse(hasattr(editor, name))

    def test_legacy_prepare_command_does_not_download_or_create_model_cache(self):
        output = self.root / "not-created"
        capture = io.StringIO()
        with patch("socket.socket", side_effect=AssertionError("禁止联网")), redirect_stdout(capture):
            code = editor.main(["--prepare-publish-model", "--output-dir", str(output)])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(capture.getvalue())["speechModelDisabled"])
        self.assertFalse(output.exists())

    def test_input_and_trim_guards_remain(self):
        with self.assertRaises(FileNotFoundError):
            editor.run(self.root / "absent.mp4", self.root, {"title": "商品"})
        source = self.root / "input.mp4"
        source.write_bytes(b"isolated placeholder")
        with self.assertRaisesRegex(ValueError, "商品名称"):
            editor.run(source, self.root, {"title": " "})
        with patch.object(editor, "resolve_media_tool", return_value="test"), \
                patch.object(editor, "probe_video", return_value=(3, 320, 240, True)), \
                patch.object(editor, "render", side_effect=AssertionError("不能继续渲染")):
            with self.assertRaisesRegex(ValueError, "裁剪范围无效"):
                editor.run(source, self.root, {"title": "商品", "trimStart": 2, "trimEnd": 1})

    def test_model_free_render_retains_audio_trim_and_original_files(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("需要原有FFmpeg/FFprobe；不安装或下载")
        for audio in [True, False]:
            with self.subTest(audio=audio):
                source = self.root / ("with-audio.mp4" if audio else "silent.mp4")
                command = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=10:d=2"]
                if audio:
                    command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2", "-shortest", "-c:a", "aac"]
                command += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)]
                subprocess.run(command, check=True, capture_output=True, timeout=60)
                original = hashlib.sha256(source.read_bytes()).hexdigest()
                model = self.root / ".touguang-models" / "model.bin"
                model.parent.mkdir(exist_ok=True)
                model.write_bytes(b"existing model must remain untouched")
                tools = {"ffmpeg": ffmpeg, "ffprobe": ffprobe}
                with patch.object(editor, "resolve_media_tool", side_effect=tools.__getitem__), \
                        patch("socket.socket", side_effect=AssertionError("禁止联网")), redirect_stdout(io.StringIO()):
                    result = editor.run(source, self.root / ("audio-result" if audio else "silent-result"), {
                        "title": "隔离测试保温杯", "productId": "1234567890", "trimStart": .2, "trimEnd": 1,
                        "price": "19.90", "sellingPoint": "保留原声，不生成语音字幕",
                    })
                self.assertTrue(result["ok"])
                self.assertEqual(result["subtitle"], "")
                self.assertEqual(result["subtitleCount"], 0)
                self.assertFalse(list(self.root.rglob("*.srt")))
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), original)
                self.assertEqual(model.read_bytes(), b"existing model must remain untouched")
                output = Path(result["output"])
                self.assertTrue(output.is_file())
                duration, width, height, has_audio = editor.probe_video(ffprobe, output)
                self.assertAlmostEqual(duration, .8, delta=.2)
                self.assertGreater(width, 0)
                self.assertGreater(height, 0)
                self.assertTrue(has_audio)  # 无声源沿用原来的静音AAC轨道兼容行为。
                metadata = json.loads(subprocess.run([ffprobe, "-v", "error", "-show_streams", "-of", "json", str(output)],
                                                    capture_output=True, text=True, check=True, timeout=30).stdout)
                codecs = {stream["codec_type"]: stream["codec_name"] for stream in metadata["streams"]}
                self.assertEqual(codecs["video"], "h264")
                self.assertEqual(codecs["audio"], "aac")
                pcm = subprocess.run([ffmpeg, "-v", "error", "-i", str(output), "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                                     capture_output=True, check=True, timeout=30).stdout
                samples = array("h", pcm)
                rms = (sum(value * value for value in samples) / max(1, len(samples))) ** .5
                if audio:
                    self.assertGreater(rms, 500, "不能把有声素材换成静音轨道")
                    crosses = sum((left < 0) != (right < 0) for left, right in zip(samples, samples[1:]))
                    self.assertAlmostEqual(crosses * 8000 / (2 * len(samples)), 440, delta=10)
                else:
                    self.assertLess(rms, 10)


if __name__ == "__main__":
    unittest.main()
