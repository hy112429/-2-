"""使用自生成媒体验证真实编解码；启用 TOUGUANG_MEDIA_TESTS=1 后运行，无平台素材。"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import auto_video_editor as editor
import download_queue
import image_to_video

@unittest.skipUnless(os.environ.get('TOUGUANG_MEDIA_TESTS') == '1', '设置 TOUGUANG_MEDIA_TESTS=1 并提供 FFmpeg 后执行实际媒体测试')
class MediaFfmpegTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg=shutil.which('ffmpeg');cls.ffprobe=shutil.which('ffprobe')
        if not cls.ffmpeg or not cls.ffprobe:raise RuntimeError('媒体测试已启用但缺少 FFmpeg/ffprobe')
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
    def make_video(self,name='source.mp4',audio=False,codec='libx264'):
        path=self.root/name
        command=[self.ffmpeg,'-y','-v','error','-f','lavfi','-i','testsrc2=size=160x240:rate=10']
        if audio:command+=['-f','lavfi','-i','sine=frequency=440:sample_rate=44100']
        command+=['-t','2','-c:v',codec,'-pix_fmt','yuv420p']
        if audio:command+=['-c:a','aac']
        subprocess.run(command+[str(path)],check=True,capture_output=True,timeout=60)
        return path
    def probe(self,path):
        result=subprocess.run([self.ffprobe,'-v','error','-show_streams','-show_format','-of','json',str(path)],check=True,capture_output=True,text=True,timeout=30)
        info=json.loads(result.stdout);video=next(s for s in info['streams'] if s['codec_type']=='video')
        audio=next((s for s in info['streams'] if s['codec_type']=='audio'),{})
        print(json.dumps({'fixture':path.name,'video':video['codec_name'],'audio':audio.get('codec_name'),'width':video['width'],'height':video['height'],'duration':info['format']['duration']}))
        return video,audio,float(info['format']['duration'])
    def test_images_generate_both_formats_and_cover(self):
        image=self.root/'fixture.ppm'
        image.write_bytes(b'P6\n64 96\n255\n'+bytes([40,120,220])*64*96)
        output=self.root/'generated'
        with patch('sys.stdin',io.StringIO(json.dumps({'images':[str(image)]}))),contextlib.redirect_stdout(io.StringIO()):
            code=image_to_video.main(['--output-dir',str(output),'--ffmpeg',self.ffmpeg])
        self.assertEqual(code,0)
        for name,size in [('商品详情图视频_9比16.mp4',(1080,1920)),('商品详情图视频_1比1.mp4',(1080,1080))]:
            video,audio,duration=self.probe(output/name)
            self.assertEqual((video['width'],video['height']),size);self.assertEqual(video['codec_name'],'h264');self.assertEqual(audio['codec_name'],'aac');self.assertAlmostEqual(duration,10,delta=.2)
        cover=output/'cover.jpg';image_to_video.build_product_cover(self.ffmpeg,image,cover,1080,1920)
        self.assertGreater(cover.stat().st_size,1024)
    def test_video_trim_without_audio_adds_playable_aac_and_preserves_source(self):
        source=self.make_video();before=hashlib.sha256(source.read_bytes()).digest()
        result=editor.run(source,self.root/'output',{'title':'隔离测试商品','productId':'fixture','trimStart':.5,'trimEnd':1.5})
        self.assertEqual(result['subtitleCount'],0)
        video,audio,duration=self.probe(Path(result['output']))
        self.assertEqual(video['codec_name'],'h264');self.assertEqual(audio['codec_name'],'aac');self.assertAlmostEqual(duration,1,delta=.2)
        self.assertEqual(before,hashlib.sha256(source.read_bytes()).digest())
    def test_video_trim_aligns_mock_speech_subtitles_with_real_render(self):
        source=self.make_video(audio=True)
        with patch.object(editor,'transcribe',return_value=([(0,.7,'first'),(.7,2,'second')],'zh')):
            result=editor.run(source,self.root/'output',{'title':'测试商品','trimStart':.5,'trimEnd':1.5})
        subtitle=Path(result['subtitle']).read_text(encoding='utf-8-sig')
        self.assertIn('00:00:00,000 --> 00:00:00,200',subtitle)
        self.assertIn('00:00:00,200 --> 00:00:01,000',subtitle)
        self.assertEqual(result['subtitleCount'],2);self.probe(Path(result['output']))
    def test_download_transcodes_non_h264_media(self):
        source=self.make_video(audio=True,codec='mpeg4')
        note=download_queue.ensure_h264(source);self.assertIn('已转码',note)
        video,audio,_=self.probe(source);self.assertEqual(video['codec_name'],'h264');self.assertEqual(audio['codec_name'],'aac')
    def test_manual_watermark_track_preserves_frames_dimensions_and_audio(self):
        import remove_watermark
        source=self.make_video(audio=True);before=hashlib.sha256(source.read_bytes()).digest();output=self.root/'repaired.mp4'
        with patch.object(remove_watermark,'stage'):
            result=remove_watermark.remove_watermark(source,output,None,.2,5,[(0,5,5),(19,40,20)])
        self.assertTrue(result['ok']);self.assertEqual(result['frames'],20);self.assertGreater(result['covered_frames'],0)
        video,audio,duration=self.probe(output);self.assertEqual((video['width'],video['height']),(160,240));self.assertEqual(audio['codec_name'],'aac');self.assertAlmostEqual(duration,2,delta=.2)
        self.assertEqual(before,hashlib.sha256(source.read_bytes()).digest())
