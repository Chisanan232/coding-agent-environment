import os, sys, tempfile, unittest, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
import hdd_route as R
def snap(**o):
    s=dict(mounted=True,dev=7,expect_dev=7,internal_dev=3,free_gib=500,ts=time.time(),mountpoint='/Volumes/X'); s.update(o); return s
JOB=dict(id='j1',cls='build-crate',ext_charge_gib=10,target_rel='t/j1/target')
class T(unittest.TestCase):
    def setUp(self): self.d=tempfile.mkdtemp()
    def test_ok_reserves_and_places(self):
        r=R.route(JOB,snap(),self.d); self.assertEqual(r['verdict'],'ALLOW'); self.assertEqual(r['target'],'/Volumes/X/t/j1/target'); self.assertTrue(os.path.exists(r['reservation']))
        R.release(r['reservation']); self.assertEqual(R.held(self.d)['jobs'],0)
    def test_missing_volume_refuses_no_fallback(self):
        r=R.route(JOB,snap(mounted=False),self.d); self.assertEqual((r['verdict'],r['reason'],r['target']),('REFUSE','volume-not-mounted',None)); self.assertEqual(R.held(self.d)['jobs'],0)
    def test_wrong_volume(self): self.assertEqual(R.route(JOB,snap(dev=9),self.d)['reason'],'volume-identity-mismatch')
    def test_unknown_dev(self): self.assertEqual(R.route(JOB,snap(dev=None),self.d)['reason'],'volume-identity-mismatch')
    def test_internal_device_never_external(self): self.assertEqual(R.route(JOB,snap(dev=3,expect_dev=3),self.d)['reason'],'target-on-internal-device')
    def test_full_volume(self): self.assertEqual(R.route(JOB,snap(free_gib=105),self.d)['reason'],'external-floor')
    def test_floor_boundary_exact_ok(self): self.assertEqual(R.route(JOB,snap(free_gib=110),self.d)['verdict'],'ALLOW')
    def test_floor_one_below(self): self.assertEqual(R.route(JOB,snap(free_gib=109.9),self.d)['verdict'],'REFUSE')
    def test_free_unknown(self): self.assertEqual(R.route(JOB,snap(free_gib=None),self.d)['reason'],'free-unknown')
    def test_stale(self): self.assertEqual(R.route(JOB,snap(ts=time.time()-300),self.d)['reason'],'snapshot-stale')
    def test_escape(self):
        for t in ('/abs','../x','a/../../b'): self.assertEqual(R.route(dict(JOB,target_rel=t),snap(),self.d)['reason'],'target-escapes-volume')
    def test_contention_queue_not_parallel(self):
        a=R.route(dict(JOB,id='a'),snap(),self.d); b=R.route(dict(JOB,id='b'),snap(),self.d); c=R.route(dict(JOB,id='c'),snap(),self.d)
        self.assertEqual([a['verdict'],b['verdict'],c['verdict']],['ALLOW','ALLOW','QUEUE']); self.assertIsNone(c['target'])
    def test_cumulative_bytes(self):
        a=R.route(dict(JOB,id='a',ext_charge_gib=60),snap(free_gib=200),self.d); b=R.route(dict(JOB,id='b',ext_charge_gib=60),snap(free_gib=200),self.d)
        self.assertEqual((a['verdict'],b['reason']),('ALLOW','external-floor'))
    def test_duplicate_id(self):
        R.route(JOB,snap(),self.d); self.assertEqual(R.route(JOB,snap(),self.d)['reason'],'external-contention-cap' if False else 'duplicate-job-id')
    def test_unreadable_reservation_fails_closed(self):
        
        with open(os.path.join(self.d,'z.res'),'w') as f: f.write('{bad')
        self.assertEqual(R.route(JOB,snap(),self.d)['verdict'],'QUEUE')
    def test_release_only_own(self):
        a=R.route(dict(JOB,id='a'),snap(),self.d); b=R.route(dict(JOB,id='b'),snap(),self.d); R.release(a['reservation']); self.assertEqual(R.held(self.d)['jobs'],1); self.assertTrue(os.path.exists(b['reservation']))
if __name__=='__main__': unittest.main()
