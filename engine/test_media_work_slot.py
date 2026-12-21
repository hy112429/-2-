"""仅使用临时目录、子进程和合成素材验证媒体限并发，不访问账号或业务库。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from media_work_slot import media_work_slot


class MediaWorkSlotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env_patch = patch.dict(os.environ, {"TOUGUANG_DATA_DIR": str(self.root)})
        self.env_patch.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env_patch.stop)

    def worker(self, body):
        source = "from media_work_slot import media_work_slot\nimport time,json,os\n" + body
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent), "PYTHONDONTWRITEBYTECODE": "1"}
        process = subprocess.Popen([sys.executable, "-u", "-c", source], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        return process

    def test_four_processes_share_one_slot_and_keep_all_jobs(self):
        workers = [self.worker("with media_work_slot():\n start=time.monotonic()\n time.sleep(.12)\n print(json.dumps([start,time.monotonic()]),flush=True)") for _ in range(4)]
        intervals = []
        for process in workers:
            out, err = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, err)
            intervals.append(json.loads(out))
        intervals.sort()
        for before, after in zip(intervals, intervals[1:]):
            self.assertGreaterEqual(after[0], before[1])
        self.assertEqual(len(intervals), 4)
        self.assertTrue((self.root / 'media-work.lock').is_file())

    def test_nested_calls_do_not_deadlock_and_other_threads_wait(self):
        entered = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with media_work_slot():
                with media_work_slot():
                    def work():
                        with media_work_slot():
                            entered.set()
                    future = pool.submit(work)
                    self.assertFalse(entered.wait(.1))
            future.result(timeout=5)
            self.assertTrue(entered.is_set())

    def test_exception_releases_slot_for_another_process(self):
        with self.assertRaisesRegex(RuntimeError, 'fixture'):
            with media_work_slot():
                raise RuntimeError('fixture')
        process = self.worker("with media_work_slot():\n print('acquired',flush=True)")
        out, err = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(out.strip(), 'acquired')

    def test_forced_process_exit_releases_os_lock(self):
        holder = self.worker("with media_work_slot():\n print('held',flush=True)\n time.sleep(30)")
        # Worker prints only after the real OS lock is held.
        self.assertEqual(holder.stdout.readline().strip(), 'held')
        waiting = self.worker("with media_work_slot():\n print('recovered',flush=True)")
        time.sleep(.1)
        self.assertIsNone(waiting.poll())
        holder.kill()
        holder.communicate(timeout=5)
        out, err = waiting.communicate(timeout=10)
        self.assertEqual(waiting.returncode, 0, err)
        self.assertEqual(out.strip(), 'recovered')

    def test_cancel_waiting_process_does_not_break_holder_or_next_job(self):
        with media_work_slot():
            waiting = self.worker("with media_work_slot():\n print('must-not-run',flush=True)")
            time.sleep(.15)
            self.assertIsNone(waiting.poll())
            waiting.kill()
            out, _ = waiting.communicate(timeout=5)
            self.assertNotIn('must-not-run', out)
        next_job = self.worker("with media_work_slot():\n print('next',flush=True)")
        out, err = next_job.communicate(timeout=10)
        self.assertEqual(next_job.returncode, 0, err)
        self.assertEqual(out.strip(), 'next')

    def test_all_production_compute_entries_wait_on_the_same_slot(self):
        import image_to_video as image
        import auto_video_editor as editor
        import video_visual_dedupe as dedupe
        import download_queue as download
        source = self.root / 'missing.mp4'
        cases = [
            (image.validate_detail_image, ('fixture-ffmpeg', source)),
            (image.build_video, ('fixture-ffmpeg', [source], self.root/'built.mp4', 32, 64), {'aspect':'fixture','percent':1}),
            (image.build_product_cover, ('fixture-ffmpeg', source, self.root/'cover.jpg', 32, 64)),
            (editor.render, ('fixture-ffmpeg', source, self.root/'edit.mp4', self.root/'text.ass', 0, 1, 32, 64, False)),
            (dedupe.video_signature, (source,)),
            (dedupe.visual_overlap, ([], [])),
            (dedupe.select_unique, ([], [], 1)),
            (download.ensure_h264, (source,)),
            (download._prepare_product_video, (source,)),
        ]
        with patch('subprocess.run', side_effect=FileNotFoundError('fixture-no-external-tool')):
            with ThreadPoolExecutor(max_workers=1) as pool:
                for case in cases:
                    function, args = case[:2]
                    kwargs = case[2] if len(case) > 2 else {}
                    with self.subTest(entry=function.__name__):
                        with media_work_slot():
                            future = pool.submit(function, *args, **kwargs)
                            time.sleep(.03)
                            self.assertFalse(future.done(), '重计算入口不应绕过共享槽')
                        try:
                            future.result(timeout=5)
                        except (RuntimeError, FileNotFoundError):
                            pass  # 输入和工具故意不存在；验证的是锁后才执行原函数。

    def test_network_download_can_start_while_compute_slot_is_busy(self):
        import download_queue as download
        started = threading.Event()
        class NetworkStop(RuntimeError):
            pass
        class Session:
            def get(self, *args, **kwargs):
                started.set()
                raise NetworkStop('fixture-network-reached')
        task = {'id':'fixture','url':'https://fixture.invalid/video'}
        with ThreadPoolExecutor(max_workers=1) as pool:
            with media_work_slot():
                future = pool.submit(download.download_one, Session(), task, self.root/'video.mp4', 1)
                self.assertTrue(started.wait(2), '网络下载不应等待媒体计算槽')
                with self.assertRaises(NetworkStop):
                    future.result(timeout=2)

    def test_real_detail_video_pipeline_keeps_inputs_and_output_specifications(self):
        import hashlib
        import cv2
        import numpy as np
        import image_to_video as image
        ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
        if not ffmpeg or not ffprobe:
            self.skipTest('需要现有FFmpeg/FFprobe，不安装或下载')
        sources = []
        for index in range(2):
            source = self.root / f'input-{index}.png'
            self.assertTrue(cv2.imwrite(str(source), np.random.default_rng(index).integers(0,256,(256,256,3),dtype=np.uint8)))
            image.validate_detail_image(ffmpeg, source)
            sources.append(source)
        hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in sources]
        for width,height in [(160,240),(160,160)]:
            output = self.root / f'video-{width}-{height}.mp4'
            image.build_video(ffmpeg,sources,output,width,height,aspect='isolated',percent=1)
            meta=json.loads(subprocess.run([ffprobe,'-v','error','-show_streams','-of','json',str(output)],capture_output=True,text=True,check=True,timeout=15).stdout)
            streams={s['codec_type']:s for s in meta['streams']}
            self.assertEqual(streams['video']['codec_name'],'h264')
            self.assertEqual((streams['video']['width'],streams['video']['height']),(width,height))
            self.assertEqual(streams['audio']['codec_name'],'aac')
        image.build_product_cover(ffmpeg,sources[0],self.root/'cover.jpg',160,240)
        self.assertTrue((self.root/'cover.jpg').is_file())
        self.assertEqual(hashes,[hashlib.sha256(path.read_bytes()).hexdigest() for path in sources])


if __name__ == '__main__':
    unittest.main()
