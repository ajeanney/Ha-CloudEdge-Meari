from datetime import date
import unittest
from test_sd_query import query_module,_response
class LatestDayTest(unittest.TestCase):
 def make(self):
  self.sent=[]
  return query_module.SdQuery(date(2030,5,25),by_month=False,
   http_password='synthetic',signer=lambda *_:'a'*32,month_first=True,fallback_to_latest=True)
 def test_uses_latest_listed_day(self):
  q=self.make();q.start(self.sent.append);q.feed(_response([1]*24+[0]*7))
  self.assertIn(b'20300524',self.sent[1])
  q.feed(_response(['081500-081520'],sequence=1))
  self.assertEqual(len(q.result()),1)
  self.assertTrue(q.diagnostics['fallback_used'])
 def test_uses_today_if_listed(self):
  q=self.make();q.start(self.sent.append);q.feed(_response([1]*25+[0]*6))
  self.assertIn(b'20300525',self.sent[1])
  self.assertFalse(q.diagnostics['fallback_used'])
 def test_no_listed_past_day_no_second_request(self):
  q=self.make();q.start(self.sent.append);q.feed(_response([0]*25+[1]*6))
  self.assertEqual(q.result(),())
  self.assertEqual(len(self.sent),1)
