from datetime import date,time
import unittest,struct
from test_sd_query import query_module,_response
class MonthDayTest(unittest.TestCase):
 def make(self):
  self.sent=[]
  self.now=0
  return query_module.SdQuery(date(2030,5,1),by_month=False,
   http_password='synthetic',signer=lambda *_:'a'*32,month_first=True,clock=lambda:self.now,timeout_s=5)
 def test_success(self):
  q=self.make();q.start(self.sent.append)
  self.assertIn(b'search_by_month',self.sent[0])
  self.assertEqual(struct.unpack_from('>I',self.sent[0],8)[0],0)
  q.feed(_response([1]+[0]*30))
  self.assertFalse(q.done)
  self.assertEqual(len(self.sent),2)
  self.assertEqual(struct.unpack_from('>I',self.sent[1],8)[0],1)
  self.assertIn(b'search_by_day',self.sent[1])
  self.assertFalse(q.feed(_response([1]+[0]*30)))
  q.feed(_response(['081500-081520'],sequence=1))
  self.assertTrue(q.done)
  self.assertEqual(len(q.result()),1)
  self.assertEqual(q.diagnostics['month_recording_days'],1)
  self.assertEqual(q.diagnostics['month_http_status'],200)
  self.assertEqual(q.diagnostics['http_status'],200)
 def test_month_failure_no_day(self):
  q=self.make();q.start(self.sent.append);q.feed(_response([],code=500))
  self.assertTrue(q.done);self.assertEqual(len(self.sent),1)
  self.assertEqual(q.diagnostics['request'],'month')
 def test_day_timeout_no_repeat(self):
  q=self.make();q.start(self.sent.append);self.now=4
  q.feed(_response([1]+[0]*30));self.now=8;q.expire()
  self.assertFalse(q.done);self.now=9;q.expire()
  self.assertTrue(q.done);self.assertEqual(len(self.sent),2)
  self.assertEqual(q.diagnostics['outcome'],'timeout')
 def test_day_failure_preserves_month_summary(self):
  q=self.make();q.start(self.sent.append);q.feed(_response([1]+[0]*30))
  q.feed(_response([],code=500,sequence=1))
  self.assertTrue(q.done);self.assertEqual(q.diagnostics['month_recording_days'],1)
  self.assertEqual(q.diagnostics['http_status'],500)
