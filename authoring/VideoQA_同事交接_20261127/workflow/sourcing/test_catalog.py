import copy,json,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import catalog

def candidate(i=1,category='Daily Life',title='A distinct cooking process'):
    return {'source_url':f'https://www.youtube.com/watch?v={i:011d}','title':title,'category':category,
        'subcategory':catalog.CATEGORIES[category]['subcategories'][0], 'tags':[],
        'screen':dict.fromkeys(catalog.SCREENS,'pass'),'observation_scope':'full_video',
        'potential_targets':[{'target':f'Actual observed target {n}','form':['ordinary','multi_time','dialogue'][n%3],'intervals':[[n,n+1]]} for n in range(10)],
        'diversity_review':{'compared_ids':[],'difference':'Distinct process, objects, and result from the current pool.'}}

class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.db=self.root/'catalog.sqlite';self.video=self.root/'video.mp4';self.video.write_bytes(b'test bytes, not a real video');self.counter=0
        catalog.initialize_empty(self.db)
    def tearDown(self):self.tmp.cleanup()
    def reserve(self,c,total=1000):
        report=catalog.check(self.db,c);c=copy.deepcopy(c);c['diversity_review']['compared_ids']=[x['id'] for x in report['nearest'][:3]];self.counter+=1
        with patch.object(catalog,'probe',return_value={'video_duration_sec':400.,'short_edge':720,'video_sha256':catalog.sha(self.video)}):
            return catalog.reserve(self.db,c,self.video,self.root/(str(self.counter)+'.receipt.json'),total)
    def make_library(self,records):
        library=self.root/'library';library.mkdir(exist_ok=True)
        c=sqlite3.connect(library/'registry.sqlite');c.execute('CREATE TABLE entries(video_id TEXT,revision INTEGER,title TEXT,source_url TEXT,media_sha256 TEXT,meta_json TEXT)')
        for vid,rev,url,hash_,category in records:
            folder=library/'videos'/vid/f'r{rev:03d}';folder.mkdir(parents=True)
            (folder/'questions.bilingual.json').write_text(json.dumps({'video_category':category,'video_subcategory':catalog.CATEGORIES[category]['subcategories'][0]}))
            c.execute('INSERT INTO entries VALUES(?,?,?,?,?,?)',(vid,rev,'Stored '+vid,url,hash_,json.dumps({'review_path':str(folder.relative_to(library)/'review.html')})))
        c.commit();c.close();return library
    def test_quotas_and_small_rounding(self):
        self.assertEqual(sum(catalog.allocation().values()),1000);self.assertEqual(catalog.allocation()['Tech & Science'],150)
        for total in [1,2,9,17,100]:self.assertEqual(sum(catalog.allocation(total).values()),total)
    def test_youtube_aliases(self):
        forms=['https://youtube.com/watch?v=abcdefghijk&list=x','https://youtu.be/abcdefghijk?t=20','https://m.youtube.com/shorts/abcdefghijk','https://www.youtube.com/embed/abcdefghijk']
        self.assertEqual(len(set(map(catalog.source_key,forms))),1)
    def test_sync_latest_revision_and_cross_id_dedupe(self):
        lib=self.make_library([('V1',1,'https://youtu.be/00000000001','old','Daily Life'),('V1',2,'https://youtube.com/watch?v=00000000001','new','Daily Life'),('V2',1,'https://youtu.be/00000000001?t=1','new','Daily Life')])
        catalog.sync(self.db,lib);s=catalog.snapshot(self.db)
        self.assertEqual(len(s['assets']),1);self.assertEqual(s['counts']['Daily Life']['existing'],1)
        self.assertEqual(s['assets'][0]['revision'],2);self.assertIn('not tracked',s['counts']['Daily Life']['accepted'])
    def test_cumulative_plan_avoids_oversupplied_category(self):
        with catalog.connect(self.db) as c:
            for n in range(3):
                p=dict(candidate(n+1,'Tech & Science'),id=f'lib{n}',source_key=f'k{n}',media_sha256=f'h{n}',state='produced')
                c.execute('INSERT INTO library_assets VALUES(?,?,?,?)',(p['id'],p['source_key'],p['media_sha256'],json.dumps(p)))
        p=catalog.plan(self.db,4,theme='User-selected theme')
        self.assertNotIn('Tech & Science',p['search_order']);self.assertEqual(p['theme'],'User-selected theme')
    def test_reserve_capacity_and_release(self):
        receipt=self.reserve(candidate(),total=1)
        self.assertEqual(catalog.snapshot(self.db)['counts']['Daily Life']['reserved'],1)
        self.video.write_bytes(b'other file')
        with self.assertRaises(ValueError):self.reserve(candidate(2),total=1)
        catalog.finish(self.db,receipt['candidate_id'],'released','not proceeding')
        self.assertEqual(catalog.snapshot(self.db)['counts']['Daily Life']['reserved'],0)
        self.reserve(candidate(),total=1)
    def test_hash_duplicate_and_rejected_memory(self):
        receipt=self.reserve(candidate())
        with self.assertRaises(ValueError):self.reserve(candidate(2))
        catalog.finish(self.db,receipt['candidate_id'],'rejected','watermark found')
        self.assertEqual(catalog.check(self.db,candidate())['decision'],'blocked_duplicate_or_rejected')
        with self.assertRaises(ValueError):self.reserve(candidate())
    def test_same_video_sync_does_not_double_count_reservation(self):
        receipt=self.reserve(candidate());lib=self.make_library([('V1',1,receipt['source_url'],receipt['video_sha256'],'Daily Life')]);catalog.sync(self.db,lib)
        counts=catalog.snapshot(self.db)['counts']['Daily Life'];self.assertEqual(counts['existing'],1);self.assertEqual(counts['reserved'],0)
    def test_preflight_checks(self):
        for field,value in [('observation_scope','preview'),('potential_targets',[]),('screen',dict.fromkeys(catalog.SCREENS,'unknown'))]:
            c=candidate();c[field]=value
            with self.assertRaises(ValueError):self.reserve(c)
    def test_receipt_checks_state_media_and_category(self):
        c=candidate();r=self.reserve(c);rp=next(self.root.glob('*.receipt.json'))
        self.assertEqual(catalog.validate_receipt(rp,self.video,c['category'],c['subcategory'])['candidate_id'],r['candidate_id'])
        with self.assertRaises(ValueError):catalog.validate_receipt(rp,self.video,'Music',c['subcategory'])
        self.video.write_bytes(b'changed')
        with self.assertRaises(ValueError):catalog.validate_receipt(rp,self.video,c['category'],c['subcategory'])
        self.video.write_bytes(b'test bytes, not a real video');catalog.finish(self.db,r['candidate_id'],'released','release')
        with self.assertRaises(ValueError):catalog.validate_receipt(rp,self.video,c['category'],c['subcategory'])
    def test_similarity_is_hint_and_compared_ids_required(self):
        self.reserve(candidate());self.video.write_bytes(b'other media')
        c=candidate(2);self.assertTrue(catalog.check(self.db,c)['nearest']);self.assertEqual(catalog.check(self.db,c)['decision'],'screen_and_compare')
        with patch.object(catalog,'probe',return_value={'video_duration_sec':400.,'short_edge':720,'video_sha256':catalog.sha(self.video)}):
            with self.assertRaises(ValueError):catalog.reserve(self.db,c,self.video,self.root/'new.receipt.json')
    def test_missing_catalog_does_not_silently_reserve(self):
        with patch.object(catalog,'probe',return_value={'video_duration_sec':400.,'short_edge':720,'video_sha256':catalog.sha(self.video)}):
            with self.assertRaises(ValueError):catalog.reserve(self.root/'missing.db',candidate(),self.video,self.root/'new.receipt.json')
    def test_pre_screen_rejection_memory(self):
        c={'source_url':candidate()['source_url'],'title':'Failed preview'}
        rejected=catalog.reject(self.db,c,'WATERMARK: visible logo')
        self.assertEqual(catalog.check(self.db,candidate())['decision'],'blocked_duplicate_or_rejected')
        catalog.finish(self.db,rejected['id'],'released','explicit reconsideration')
        self.assertFalse(catalog.check(self.db,candidate())['exact_matches'])
    def test_uninitialized_catalog_is_not_empty(self):
        db=self.root/'raw.db'
        with catalog.connect(db):pass
        with self.assertRaises(ValueError):catalog.plan(db,1)
        with self.assertRaises(ValueError):catalog.check(db,candidate())
    def test_concurrent_reservation_does_not_double_book(self):
        from concurrent.futures import ThreadPoolExecutor
        def worker(n):
            try:return catalog.reserve(self.db,candidate(),self.video,self.root/f'concurrent{n}.json')['candidate_id']
            except ValueError:return None
        with patch.object(catalog,'probe',return_value={'video_duration_sec':400.,'short_edge':720,'video_sha256':catalog.sha(self.video)}):
            with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(worker,[1,2]))
        self.assertEqual(sum(x is not None for x in results),1)
    def test_plan_context_is_bounded(self):
        with catalog.connect(self.db) as c:
            for n in range(20):
                p=dict(candidate(n+1),id=f'lib{n}',source_key=f'key{n}',media_sha256=f'hash{n}',state='produced')
                c.execute('INSERT INTO library_assets VALUES(?,?,?,?)',(p['id'],p['source_key'],p['media_sha256'],json.dumps(p)))
        report=catalog.plan(self.db,2)
        self.assertEqual(len(report['diversity_context']),12);self.assertTrue(report['context_truncated']);self.assertEqual(report['total_assets'],20)
    def test_empty_init_does_not_overwrite(self):
        with self.assertRaises(ValueError):catalog.initialize_empty(self.db)

if __name__=='__main__':unittest.main()
