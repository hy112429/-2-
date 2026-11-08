"""账号→模拟下载→素材→模拟已发布→千川本地状态。全部回执和文件是测试替身。"""
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
import db
import account_manager as accounts
import asset_library as assets
import download_queue as downloads
import publish_queue as publish
import post_publish_material as material
import qianchuan_upload as qc
import selection_recovery as selection
from test_download_atomicity import Session,Response

class PipelineWhiteboxTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'fixture.db';db.init_db(self.path)
        self.con=sqlite3.connect(self.path);self.con.row_factory=sqlite3.Row;self.addCleanup(self.con.close)
        self.con.execute('PRAGMA foreign_keys=ON')
        self.account=accounts.account_add(self.con,'fixture-account',None,None,None,None,None,'active')['account']['id']
        self.qc=accounts.qianchuan_add(self.con,'fixture-qc','fixture-qc-id',None,None)['qianchuan']['id']
        self.assertTrue(accounts.qianchuan_bind(self.con,self.qc,self.account)['ok'])
        self.con.execute("UPDATE qianchuan_accounts SET login_state='online' WHERE id=?",(self.qc,))
        self.con.commit();assets.ensure_schema(self.con);publish.ensure_schema(self.con);qc.ensure_schema(self.con);material.ensure_schema(self.con)
        self.ids=[]
        for index in range(2):
            dest=self.root/f'fixture-{index}.mp4'
            task={'id':f'fixture-{index}','url':'https://fixture.invalid/video','dest':str(dest),'account_id':self.account,'product_id':'fixture-product'}
            with patch.object(downloads,'ensure_h264',return_value=''),patch.object(downloads,'emit'):
                result=downloads.run_task(Session(Response(b'fixture-mp4',11)),task,0,1,self.con)
            self.assertEqual(result['status'],'success')
            self.ids.append(self.con.execute('SELECT id FROM assets WHERE file_path=?',(str(dest),)).fetchone()[0])
        self.con.commit()
        history=selection.connect(self.path)
        try:
            selection.create_batch(history,'fixture-batch',{'accounts':[{'id':self.account,'name':'fixture-account'}]})
            selection.update_account(history,'fixture-batch',self.account,{'state':'completed','completed':[{'productId':'fixture-product','title':'fixture product','cartAdded':True}]})
        finally:history.close()
        row=publish.add_task(self.con,self.account,'fixture-product',str(self.root/'fixture-0.mp4'),'fixture title','','2099-01-01T09:00','scheduled')
        self.publish_id=row['id'];self.con.commit()

    def confirm_mock_publish(self):
        self.con.execute("UPDATE publish_queue SET platform_status='uploaded_waiting_publish' WHERE id=?",(self.publish_id,))
        publish.mark_published(self.con,self.publish_id);self.con.commit()

    def test_unpublished_and_reviewed_only_are_not_eligible(self):
        for status in ['not_uploaded','submitted_review']:
            self.con.execute('UPDATE publish_queue SET platform_status=? WHERE id=?',(status,self.publish_id));self.con.commit()
            result=qc.enqueue(self.con,self.account,self.ids,today=date.today())
            self.assertEqual(result['acceptedCount'],0)
            with self.assertRaises(ValueError):material.begin(self.con,self.publish_id,'fixture')

    def test_download_publish_and_two_local_material_receipts(self):
        self.confirm_mock_publish()
        self.assertTrue(material.begin(self.con,self.publish_id,'fixture')['shouldRun'])
        self.assertFalse(material.begin(self.con,self.publish_id,'fixture')['shouldRun'])
        jobs=qc.enqueue(self.con,self.account,self.ids,today=date.today())['jobs'];self.assertEqual(len(jobs),2)
        for index,job in enumerate(jobs):
            qc.claim(self.con,job['id'],today=date.today())
            self.assertEqual(qc.complete(self.con,job['id'],f'fixture-remote-{index}')['job']['status'],'succeeded')
        self.assertEqual(self.con.execute('SELECT uploaded_count FROM qianchuan_product_upload_status').fetchone()[0],2)
        self.assertEqual(qc.enqueue(self.con,self.account,self.ids,today=date.today())['acceptedCount'],0)
        rows=self.con.execute('SELECT source_type,account_id,product_id FROM assets').fetchall()
        self.assertEqual({tuple(r) for r in rows},{('web_download',self.account,'fixture-product')})

    def test_duplicate_remote_id_cannot_count_as_two_uploaded_materials(self):
        self.confirm_mock_publish();jobs=qc.enqueue(self.con,self.account,self.ids,today=date.today())['jobs']
        qc.claim(self.con,jobs[0]['id'],today=date.today());qc.complete(self.con,jobs[0]['id'],'fixture-same-remote')
        qc.claim(self.con,jobs[1]['id'],today=date.today())
        with self.assertRaises(ValueError):qc.complete(self.con,jobs[1]['id'],'fixture-same-remote')
        self.assertEqual(self.con.execute('SELECT uploaded_count FROM qianchuan_product_upload_status').fetchone()[0],1)

    def test_account_binding_rejects_missing_account_and_is_idempotent(self):
        self.assertFalse(accounts.qianchuan_bind(self.con,self.qc,9999)['ok'])
        accounts.qianchuan_bind(self.con,self.qc,self.account)
        self.assertEqual(self.con.execute('SELECT count(*) FROM account_qianchuan').fetchone()[0],1)

    def test_generated_asset_cannot_be_relabelled_or_sent_to_qianchuan(self):
        self.confirm_mock_publish();path=self.root/'generated.mp4';path.write_bytes(b'fixture')
        generated=assets.register_asset(self.con,str(path),'detail_generated',self.account,'fixture-product')
        with self.assertRaises(ValueError):assets.register_asset(self.con,str(path),'web_download',self.account,'fixture-product')
        self.assertEqual(qc.enqueue(self.con,self.account,[generated['id']],today=date.today())['acceptedCount'],0)
