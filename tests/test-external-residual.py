import importlib.util, os, sys, tempfile, threading, time, unittest
from datetime import datetime, timezone
H=os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0,H+'/scripts')
import hdd_route as R
def load(name,path):
    sp=importlib.util.spec_from_file_location(name,path); m=importlib.util.module_from_spec(sp); sys.modules[name]=m; sp.loader.exec_module(m); return m
NEW=load('da_new',H+'/scripts/disk-admission.py'); G=2**30
NOW=datetime.now(timezone.utc)
def ext(**o):
    e=dict(mounted=True,dev=7,expect_dev=7,internal_dev=3,free_bytes=500*G,ts=NOW.timestamp(),charge_bytes=10*G,held_bytes=0,held_jobs=0); e.update(o); return e
def rw(mod,name,nb,**kw): return mod.resolve_workload(name,None,None,nb,env={},home='/h',cwd='/c',now=NOW,argv=['cargo','build','-p','x'],**kw)
class Legacy(unittest.TestCase):
    def test_legacy_minimum_unchanged(self):
        self.assertIsNotNone(rw(NEW,'build-crate',2*G)[1]); self.assertIsNone(rw(NEW,'build-crate',10*G)[1])
    def test_legacy_declared_tuple_is_the_four_field_form(self):
        self.assertEqual(NEW._declared({'class':'build-crate','mem_bytes':1,'cpu_slots':2,'test_threads':3}),('build-crate',1,2,3))
        self.assertEqual(NEW._declared({}),(None,)*4)

class Split(unittest.TestCase):
    def test_residual_accepted_and_floor(self):
        f,w=rw(NEW,'build-crate',2*G,external=ext()); self.assertIsNone(w); self.assertEqual(f['class'],'build-crate')
        self.assertEqual(NEW.external_residual('build-crate',ext(),NOW.timestamp())[0],2*G)
        self.assertEqual(NEW.external_residual('build-workspace',ext(),NOW.timestamp())[0],6*G)
    def test_below_residual_refused(self): self.assertIn('--bytes is below',rw(NEW,'build-crate',1*G,external=ext())[1])
    def test_class_not_offered(self): self.assertIn('not offered',rw(NEW,'container-suite',20*G,external=ext())[1])
    def test_fail_closed_cases(self):
        for k,v,t in (('mounted',False,'not mounted'),('dev',9,'identity'),('dev',None,'identity'),('dev',3,'internal'),('free_bytes=',None,'')):
            pass
        cases=[dict(mounted=False),dict(dev=9),dict(dev=None),dict(dev=3,expect_dev=3),dict(ts=NOW.timestamp()-600),dict(ts=NOW.timestamp()+600),dict(ts=None),
               dict(free_bytes=None),dict(free_bytes=-1),dict(charge_bytes=0),dict(held_jobs=2),dict(free_bytes=105*G),dict(held_bytes=395*G)]
        for c in cases:
            _,w=rw(NEW,'build-crate',2*G,external=ext(**c)); self.assertIn('external target refused',w or '',c)
    def test_exact_floor_boundary(self):
        self.assertIsNone(rw(NEW,'build-crate',2*G,external=ext(free_bytes=110*G))[1]); self.assertIsNotNone(rw(NEW,'build-crate',2*G,external=ext(free_bytes=110*G-1))[1])
    def test_garbage_external_refused(self):
        for e in ({}, 'x', 5, [], {'mounted':True}): self.assertIsNotNone(rw(NEW,'build-crate',2*G,external=e)[1])
class Cross(unittest.TestCase):
    def setUp(self): self.d=tempfile.mkdtemp()
    def snap(self): return dict(mounted=True,dev=7,expect_dev=7,internal_dev=3,free_gib=500,ts=time.time(),mountpoint='/Volumes/X')
    def job(self,i): return dict(id=f'j{i}',cls='build-crate',ext_charge_gib=10,target_rel=f't/j{i}')
    def test_concurrent_only_cap_win_no_oversubscribe(self):
        out=[]; lock=threading.Lock(); internal=[]; il=threading.Lock()
        def ir(j):
            with il: 
                if len(internal)>=2: return False
                internal.append(j['id']); return True
        def w(i):
            r=R.allocate(self.job(i),self.snap(),self.d,ir)
            with lock: out.append(r['verdict'])
        ts=[threading.Thread(target=w,args=(i,)) for i in range(6)]; [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(out.count('ALLOW'),2); self.assertEqual(R.held(self.d)['jobs'],2); self.assertEqual(len(internal),2)
    def test_internal_refusal_rolls_back_external(self):
        r=R.allocate(self.job(1),self.snap(),self.d,lambda j:False); self.assertEqual(r['reason'],'internal-refused-rolled-back'); self.assertEqual(R.held(self.d)['jobs'],0)
    def test_internal_exception_rolls_back(self):
        def boom(j): raise OSError('x')
        r=R.allocate(self.job(1),self.snap(),self.d,boom); self.assertEqual(r['verdict'],'REFUSE'); self.assertEqual(R.held(self.d)['jobs'],0)
    def test_release_both_even_if_external_gone(self):
        r=R.allocate(self.job(1),self.snap(),self.d,lambda j:True); os.unlink(r['reservation']); called=[]
        R.free_job(r,lambda:called.append(1)); self.assertEqual(called,[1])
    def test_internal_release_error_still_frees_external(self):
        r=R.allocate(self.job(1),self.snap(),self.d,lambda j:True)
        def bad(): raise RuntimeError('x')
        with self.assertRaises(RuntimeError): R.free_job(r,bad)
        self.assertEqual(R.held(self.d)['jobs'],0)
    def test_lost_mount_refuses_new_and_leaves_nothing(self):
        s=self.snap(); s['mounted']=False; r=R.allocate(self.job(1),s,self.d,lambda j:True); self.assertEqual(r['reason'],'volume-not-mounted'); self.assertEqual(R.held(self.d)['jobs'],0)
class Replay(unittest.TestCase):
    """Real lane rules of the copy, at the measured free space, 1..6 queued jobs. Disk rules only (host memory/CPU budget is not modelled)."""
    FREE=int(115.37*G)
    def admit(self,k,charge):
        reserved=0; out=[]
        tier=NEW.tier(self.FREE); cap=NEW.heavy_lane_cap(tier,False)
        for i in range(k):
            lane=i+1; why=None
            if i>=cap: why='lane-cap %d'%cap
            elif self.FREE-reserved-charge<NEW.HEAVY_FLOOR: why='floor'
            else: why=NEW._third_lane_refusal(lane,self.FREE,reserved,charge) or NEW._fourth_lane_refusal(None,i,self.FREE,reserved,charge)
            out.append(why is None)
            if why is None: reserved+=charge
            else: break
        return sum(out)
    def test_legacy_vs_split_counts(self):
        res={k:(self.admit(k,10*G),self.admit(k,2*G)) for k in (1,2,3,4,6)}
        print('REPLAY free=115.37GiB tier=%s cap=%d (legacy,split) admitted:'%(NEW.tier(self.FREE),NEW.heavy_lane_cap(NEW.tier(self.FREE),False)),res)
        self.assertEqual(res[1],(1,1)); self.assertEqual(res[2],(1,2)); self.assertEqual(res[3],(1,2)); self.assertEqual(res[4],(1,2)); self.assertEqual(res[6],(1,2))
    def test_split_never_beats_margins_at_higher_free(self):
        # at 170 GiB lane 3 opens only with the smaller charge
        self.FREE=170*G; self.assertEqual((self.admit(3,10*G),self.admit(3,2*G)),(2,3))
class Proof(unittest.TestCase):
    def test_loader(self):
        import json, tempfile
        d=tempfile.mkdtemp(); p=d+'/p.json'
        with open(p,'w') as f: json.dump({'mounted':True},f)
        self.assertEqual(NEW.load_external_proof(p)[0],{'mounted':True})
        os.symlink(p,d+'/l.json'); self.assertIsNotNone(NEW.load_external_proof(d+'/l.json')[1])
        with open(d+'/big.json','w') as f: f.write(' '*5000)
        self.assertIsNotNone(NEW.load_external_proof(d+'/big.json')[1])
        with open(d+'/bad.json','w') as f: f.write('{x')
        self.assertIsNotNone(NEW.load_external_proof(d+'/bad.json')[1]); self.assertIsNotNone(NEW.load_external_proof(d+'/none')[1])
        with open(d+'/arr.json','w') as f: f.write('[1]')
        self.assertIsNotNone(NEW.load_external_proof(d+'/arr.json')[1])
    def test_cli_flag_registered_and_default_off(self):
        import argparse
        p=argparse.ArgumentParser(); NEW._add_workload_args(p); self.assertIsNone(p.parse_args([]).external_proof)
        class A: workload_class='build-crate'; mem_gib=None; cpus=None; no_cargo_target=False; external_proof=None
        self.assertEqual(NEW._declared_from_args(A,10*G,argv=['cargo','build','-p','x'])[1],None)
        A.external_proof='/nonexistent'; self.assertIn('external target refused',NEW._declared_from_args(A,2*G,argv=['cargo','build','-p','x'])[1])
if __name__=='__main__': unittest.main(verbosity=0)
