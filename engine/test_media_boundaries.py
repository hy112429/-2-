"""媒体参数和素材删除边界，全部文件均为临时测试数据。"""
import argparse
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import asset_library as assets
import auto_video_editor as editor

class MediaBoundaryTests(unittest.TestCase):
    def test_rejects_nonfinite_trim_before_writing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"input.mp4";source.write_bytes(b"fixture")
            for value in ["NaN", "Infinity", "-Infinity"]:
                for field in ["trimStart", "trimEnd"]:
                    with self.subTest(field=field,value=value), patch.object(editor,"resolve_media_tool",return_value="mock-tool"), patch.object(editor,"probe_video",return_value=(10,720,1280,False)), patch.object(editor,"render"), patch.object(editor,"emit_stage"):
                        with self.assertRaises(ValueError):
                            editor.run(source,Path(tmp)/"output",{"title":"fixture",field:value})
            self.assertFalse((Path(tmp)/"output").exists())

    def test_subtitle_trim_uses_output_timeline(self):
        result=editor.filtered_segments([(0,3,"before"),(3,6," middle "),(8,12,"end"),(12,15,"outside")],4,10)
        self.assertEqual(result,[(0,2,"middle"),(4,6,"end")])

    def test_output_dimensions_are_even_and_preserve_orientation(self):
        self.assertEqual(editor.output_dimensions(1080,1920),(606,1080))
        self.assertEqual(editor.output_dimensions(1920,1080),(1080,606))
        self.assertEqual(editor.output_dimensions(321,241),(320,240))

    def test_thumbnail_outside_download_root_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"downloads";root.mkdir()
            video=root/"fixture.mp4";video.write_bytes(b"fixture")
            outside=Path(tmp)/"unrelated.txt";outside.write_text("preserve")
            con=sqlite3.connect(":memory:")
            try:
                assets.ensure_schema(con)
                con.execute("INSERT INTO assets(file_path,file_name,file_size,status,thumb_path,file_mtime,scanned_at,created_at) VALUES (?, 'fixture.mp4', 7, 'ready', ?, 'now','now','now')",(str(video),str(outside)))
                result=assets.cmd_delete(con,root,argparse.Namespace(id=1))
                self.assertFalse(result["ok"])
                self.assertTrue(video.exists())
                self.assertEqual(outside.read_text(),"preserve")
                self.assertEqual(con.execute("SELECT count(*) FROM assets").fetchone()[0],1)
            finally:con.close()

    def test_valid_asset_and_thumbnail_are_deleted_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);video=root/"fixture.mp4";video.write_bytes(b"fixture")
            thumb=root/"thumb.jpg";thumb.write_bytes(b"thumb")
            con=sqlite3.connect(":memory:")
            try:
                assets.ensure_schema(con)
                con.execute("INSERT INTO assets(file_path,file_name,file_size,status,thumb_path,file_mtime,scanned_at,created_at) VALUES (?, 'fixture.mp4', 7, 'ready', ?, 'now','now','now')",(str(video),str(thumb)))
                self.assertTrue(assets.cmd_delete(con,root,argparse.Namespace(id=1))["ok"])
                self.assertFalse(video.exists());self.assertFalse(thumb.exists())
            finally:con.close()
