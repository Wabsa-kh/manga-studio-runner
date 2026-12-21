import importlib.util
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen

from app import create_server
from store import Store

class StoreTests(unittest.TestCase):
    def test_speech_lead_in_requires_a_verified_start(self):
        from cloud_narration import LEAD_IN, boundary, pace_factor, payload

        text = "Yoshio opened the box and found a letter inside."
        words = [{"word":word,"start":i*.3,"end":i*.3+.2}
                 for i,word in enumerate(f"{LEAD_IN} {text}".split())]
        self.assertAlmostEqual(boundary(text,words),4.415)
        with self.assertRaises(ValueError):
            boundary(text,[word for word in words if word["word"]!="Yoshio"])
        self.assertEqual(payload(text)["input"][0]["content"][0]["text"],f"{LEAD_IN}\n\n{text}")
        self.assertEqual(pace_factor(208),1.0)

    def test_speech_lead_in_recovers_real_recognition_variants(self):
        from cloud_narration import LEAD_IN, boundary

        def spoken(words):
            return [{"word":word,"start":i*.3,"end":i*.3+.2} for i,word in enumerate(words.split())]

        text = "Vicius cried and claimed that this was the curse of the hero."
        recognized = text.replace("Vicius", "Vicious")
        self.assertAlmostEqual(boundary(text,spoken(f"{LEAD_IN} {recognized}")),4.415)
        short_lead = LEAD_IN.split(".",1)[0]+"."
        text = "A massive bull-like creature loomed over a young man in a school uniform."
        self.assertAlmostEqual(boundary(text,spoken(f"{short_lead} {text.replace('bull-like','bull -like')}")),2.315)
        with self.assertRaises(ValueError):
            boundary(text,spoken(f"{LEAD_IN} creature loomed over a young man in a school uniform."))

    def test_prepared_speech_bypasses_warmup_transcription(self):
        import wave
        from unittest.mock import Mock, patch
        from cloud_narration import READY_PROFILE, restore_narration, payload, LEAD_IN

        target = self.root / "verified.wav"
        archive = Mock()
        def fetch(kind, receipt, path, suffix):
            with wave.open(str(path),"wb") as audio:
                audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(24000)
                audio.writeframes(b"\0\0"*24000)
        archive.get_output.side_effect=fetch
        with patch("cloud_narration.opening_boundary",side_effect=AssertionError("Prepared speech must not be trimmed again")):
            result=restore_narration(archive,{"speech_profile":READY_PROFILE,"speech_processing":{"trimmed_seconds":4.2}},target)
        self.assertEqual(result,{"trimmed_seconds":4.2,"audio_seconds":1.0})
        self.assertNotIn(LEAD_IN,payload("A new story begins.",warm=False)["input"][0]["content"][0]["text"])

    def test_scene_camera_shares_rows_and_keeps_timed_panel_coverage(self):
        from cloud_panel_direction import scene_camera
        from manga_bot.camera_v11 import policy

        bounds=[(.52,.04,.95,.30),(.05,.04,.48,.30),(.05,.34,.95,.64),(.08,.69,.92,.96)]
        shots=[];report=[]
        for i,box in enumerate(bounds):
            shots.append({'page_id':'p1','start':i*2.,'end':(i+1)*2.,'duration':2.,
                          'focus_bounds':box,'subject':None,'context':False,'action':False,
                          'source_path':'p.png','source_sha256':'digest'})
            report.append({'panel':f'p{i}','beat':'one','start_frame':i*60,'end_frame':(i+1)*60})
        camera=scene_camera({'shots':shots,'panel_direction':report,'duration':8.,
                            'config':policy({'width':1920,'height':1080})},
                            {'p1':{'size':(600,900)}},[{'id':'one','intent':'dialogue'}])
        self.assertEqual(len(camera['shots']),1)
        self.assertEqual(len(camera['shots'][0]['targets']),3)
        self.assertEqual([row['panel'] for row in camera['panel_direction']],['p0','p1','p2','p3'])
        self.assertTrue(all(row['visible_frames']>=12 for row in camera['panel_direction']))
        self.assertEqual(camera['shots'][0]['duration'],8.)

    def test_scene_camera_reads_tall_narrow_panel_with_a_continuous_scan(self):
        from cloud_panel_direction import scene_camera
        from manga_bot.camera_v11 import policy

        panel={'page_id':'p1','start':0.,'end':3.,'duration':3.,'focus_bounds':(.60,.01,.97,.95),
               'subject':None,'context':False,'action':False,'source_path':'p.png','source_sha256':'digest'}
        report={'panel':'tall','beat':'a','start_frame':0,'end_frame':90}
        camera=scene_camera({'shots':[panel],'panel_direction':[report],'duration':3.,
                             'config':policy({'width':1920,'height':1080})},
                             {'p1':{'size':(600,900)}},[{'id':'a','intent':'dialogue'}])
        self.assertGreater(camera['shots'][0]['initial']['z'],1.2)
        self.assertEqual(camera['shots'][0]['moves'][0]['role'],'scene_scan')
        self.assertEqual(camera['panel_direction'][0]['coverage_type'],'vertical scan')
        self.assertGreaterEqual(camera['panel_direction'][0]['visible_frames'],12)

    def test_passing_panel_matches_camera_velocity_at_the_spoken_boundary(self):
        from cloud_panel_direction import camera_coordinates, connect_shots, motion_pose

        shots = [
            {'page_id':'p','duration':2,'initial':{'x':0,'y':-y,'z':1},
             'moves':[],'action':False}
            for y in (0,300,600)
        ]
        report = [{'layout':'intact page','sync':'paced within beat'} for _ in shots]
        connect_shots(shots,report)
        arriving,departing = shots[0]['moves'][0],shots[1]['moves'][0]
        self.assertEqual(report[1]['entry'],'pass')
        self.assertEqual(arriving['exit_velocity'],departing['entry_velocity'])
        self.assertLess(departing['entry_velocity'][1],0)
        self.assertEqual(departing['at'],0)
        first = camera_coordinates(motion_pose(arriving,1))
        second = camera_coordinates(motion_pose(departing,0))
        for a,b in zip(first,second):
            self.assertAlmostEqual(a,b)

    def test_panel_direction_keeps_uncited_actions_and_prioritizes_visual_bounds(self):
        from cloud_panel_direction import panel_bounds, panel_starts, source_panels

        panels = [
            {'id':'p-panel-1','region':[0,.0,1,.24],'description':'At the computer'},
            {'id':'p-panel-2','region':[0,.26,1,.24],'description':'The keyboard key goes down',
             'texts':[{'kind':'speech','region':[.1,.20,.25,.14],'text':'Press the keyboard key'}]},
            {'id':'p-panel-3','region':[0,.53,1,.31],'description':'The covered wagon races by'},
        ]
        readings=[{'page_id':'p','evidence':{'pages':[{'panels':panels}]}}]
        beats=[{'id':'first','page_id':'p','source_ids':['p-panel-1-event-1']},
               {'id':'later','page_id':'p','source_ids':['p-panel-3-event-1']}]
        _, assigned=source_panels(readings,beats)
        self.assertEqual([[p['id'] for p in row] for row in assigned.values()],
                         [['p-panel-1','p-panel-2'],['p-panel-3']])
        self.assertEqual(panel_bounds(panels[1], []), (0,.26,1,.5))
        words=[{'word':'keyboard','start':1.1},{'word':'key','start':1.25},{'word':'goes','start':1.38}]
        self.assertEqual(panel_starts(panels[:2],{'start':0,'end':3}, words, 30),
                         [(0,33,'beat start'),(33,90,'spoken phrase')])

    def test_panel_direction_rejects_a_late_match_on_a_dense_page(self):
        from cloud_panel_direction import panel_starts

        panels = [{'description': description} for description in (
            'The reader', 'Internet connection is required', 'The warning',
            'The reaction', 'The decision')]
        words = [{'word': 'Internet', 'start': 14.0}, {'word': 'connection', 'start': 14.3}]
        intervals = panel_starts(panels, {'start': 0, 'end': 20}, words, 30)
        self.assertEqual([start for start, _, _ in intervals], [0,120,240,360,480])

    def test_spoken_reaction_cues_the_character_panel(self):
        from cloud_panel_direction import panel_starts

        panels = [
            {'description':'Another section of the document with rules.'},
            {'description':'The reader reacts to the rule.',
             'texts':[{'kind':'thought','text':'Talk about a cop-out!'}]},
            {'description':'He leans back and considers the reply.'},
        ]
        words = [{'word':'cop-out','start':3.1}]
        frames = panel_starts(panels,{'start':0,'end':9},words,30)
        self.assertEqual(frames[1][0],93)
        self.assertEqual(frames[1][2],'spoken phrase')

    def test_panel_glide_settles_at_next_panel_and_stops_at_page_reveal(self):
        from cloud_panel_direction import connect_shots

        boxes = [(.51,.05,.97,.36),(.03,.05,.49,.36),(.03,.39,.49,.7)]
        shots = [
            {'page_id':'q' if index==2 else 'p', 'duration':2, 'focus_bounds':box, 'moves':[],
             'initial':{'x':index*250, 'y':0, 'z':1}, 'spoken':'A wagon was speeding.'}
            for index, box in enumerate(boxes)
        ]
        report = [{'entry':'open'} for _ in boxes]
        connect_shots(shots,report)
        self.assertEqual([row['entry'] for row in report], ['open','glide','cut'])
        self.assertEqual(shots[0]['moves'][0]['to'], shots[1]['initial'])
        self.assertLess(shots[0]['moves'][0]['yaw'], 0)
        self.assertEqual(shots[1]['transition'], 'cut')
        self.assertEqual(shots[1]['moves'], [])

    def test_character_framing_shifts_toward_subject_without_cropping_the_panel(self):
        from cloud_panel_direction import page_pose

        panel = (.5,.1,.96,.4)
        size = (720,1080)
        centered = page_pose(panel,size)
        focused = page_pose(panel,size,(.83,.19,.9,.33))
        self.assertEqual(centered['z'],focused['z'])
        self.assertLess(focused['x'],centered['x'])
        left = 960+(panel[0]-.5)*720*focused['z']+focused['x']
        right = 960+(panel[2]-.5)*720*focused['z']+focused['x']
        self.assertGreaterEqual(left,60)
        self.assertLessEqual(right,1860)

    def test_document_regions_share_a_view_until_the_character_reaction(self):
        from cloud_panel_direction import group_panels

        boxes = [(.56,.04,.93,.32),(.05,.04,.54,.35),(.65,.4,.95,.65)]
        shots = [
            {'focus_bounds':box,'page_size':(720,1080),'duration':2,'subject':None,
             'action':False,'context':i<2} for i,box in enumerate(boxes)
        ]
        report = [{'beat':'one'} for _ in shots]
        group_panels(shots,report)
        self.assertEqual(shots[0]['initial'],shots[1]['initial'])
        self.assertNotEqual(shots[1]['initial'],shots[2]['initial'])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "state.sqlite")

    def test_single_claim_and_idempotent_enqueue(self):
        task = self.store.enqueue("book:chapter:1", "download", {})
        self.assertEqual(self.store.enqueue("book:chapter:1", "download", {}), task)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda i: self.store.claim(str(i), ["download"]), range(2)))
        self.assertEqual(sum(c is not None for c in claims), 1)

    def test_private_upload_metadata_uses_the_verified_manga_scope(self):
        from unittest.mock import Mock
        from youtube_metadata import MetadataSession, chapters_in_scope, upload_snippet

        chapters = chapters_in_scope({"units": [{"chapters": ["1", "2"]}, {"chapters": ["2", "3.5"]}]})
        snippet = upload_snippet("River Saga | Manga Recap Part 2", {"part": "part-002"}, chapters=chapters)
        self.assertIn("Chapters 1–3.5", snippet["description"])
        self.assertIn("#RiverSaga", snippet["description"])
        self.assertIn("River Saga manga recap", snippet["tags"])
        self.assertEqual(snippet["categoryId"], "24")
        client = Mock()
        status = {"privacyStatus": "private", "selfDeclaredMadeForKids": False}
        url = "https://www.googleapis.com/upload/youtube/v3/videos"
        MetadataSession(client, snippet).post(url, json={"snippet": {}, "status": status}, timeout=90)
        client.post.assert_called_once_with(url, json={"snippet": snippet, "status": status}, timeout=90)

    def test_full_upload_metadata_preserves_timestamps_and_api_limits(self):
        from youtube_metadata import search_tags, upload_snippet

        title = "長" * 150 + " | Full Manga Recap"
        snippet = upload_snippet(title, {"full_compilation": True},
                                 markers=[(0, "Part 1"), (540, "Part 2"), (3900, "Part 3")])
        self.assertTrue(snippet["title"].endswith(" | Full Manga Recap"))
        self.assertLessEqual(len(snippet["title"]), 100)
        self.assertIn("00:00 Part 1\n09:00 Part 2\n1:05:00 Part 3", snippet["description"])
        self.assertIn("#FullMangaRecap", snippet["description"])
        self.assertNotIn("09:00", upload_snippet(title, {}, markers=[(0, "Part 1"), (540, "Part 2")])["description"])
        tags = search_tags(["Manga recap", "manga recap", *(f"{i} " + "x" * 90 for i in range(8))])
        self.assertEqual(tags.count("Manga recap"), 1)
        self.assertLessEqual(sum(len(tag) + (2 if " " in tag else 0) for tag in tags) + len(tags) - 1, 500)

    def test_failed_batch_upload_leaves_a_recoverable_file_inventory(self):
        from unittest.mock import patch
        from asset_ledger import fingerprint, inventory, tracking
        from cloud_media import Archive, MediaBlocked

        drive = Archive.__new__(Archive)
        drive.dest = 3
        drive.target = self.root / "rclone.conf"
        drive.destination = "gdrive:manga-studio-vnext"
        source = self.root / "batch"
        (source / "ab").mkdir(parents=True)
        page = source / "ab" / "page"
        page.write_bytes(b"page data")
        uploaded = {}
        def transfer(_config, args, _timeout):
            command = args[0]
            if command == "copyto":
                uploaded[args[2].split("/asset-intents/")[1]] = Path(args[1]).read_bytes()
            elif command == "lsjson":
                return json.dumps([{"Path": name, "Size": len(data)} for name, data in uploaded.items()])
            elif args[1] == drive.destination + "/asset-intents":
                for name, data in uploaded.items():
                    path = Path(args[2]) / name
                    path.parent.mkdir(parents=True)
                    path.write_bytes(data)
            else:
                self.assertEqual(len(uploaded), 1)
                raise MediaBlocked("Upload interrupted after the first object.")

        with patch.object(drive, "run", side_effect=transfer):
            with tracking("task"), self.assertRaises(MediaBlocked):
                drive.call(drive.target, ["copy", str(source), drive.destination + "/objects"])
            records = inventory(drive, self.root)
        self.assertEqual(records[0][:2], (3, fingerprint("task")))
        self.assertEqual(records[0][3], {"objects/ab/page": 9})

    def test_inventory_cleanup_preserves_shared_files_and_dependency_ancestors(self):
        from asset_ledger import fingerprint, retirement_plan

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE task(id,payload,result);
            CREATE TABLE project_task(project,task_id);
            CREATE TABLE dependency(task_id,prerequisite);
            INSERT INTO task VALUES ('failed','{}',NULL),('input','{}',NULL),('child','{}',NULL),('live','{}',NULL);
            INSERT INTO project_task VALUES ('retire','failed'),('retire','input'),('retire','child'),('keep','live');
            INSERT INTO dependency VALUES ('live','child'),('child','input');""")
        records = [
            (2, fingerprint("failed"), "intent-failed", {"parts/orphan.mp4": 8, "objects/ab/shared": 2}),
            (3, fingerprint("live"), "intent-live", {"objects/ab/shared": 2}),
            (2, fingerprint("input"), "intent-input", {"speech/ab/ancestor.wav": 4}),
        ]
        self.assertEqual(retirement_plan(db, "retire", records),
                         ([(2, "parts/orphan.mp4", 8)], [(2, "intent-failed", 0)]))

    def test_finished_project_checks_every_part_and_configured_upload(self):
        from project_retirement import next_finished_project, save_release_plans

        path = self.root / "retirement.sqlite"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""CREATE TABLE control(name TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE task(id TEXT PRIMARY KEY,kind TEXT,state TEXT,payload TEXT,result TEXT);
                CREATE TABLE project_task(project TEXT,task_id TEXT);""")
            for part in (1, 2):
                conn.execute("INSERT INTO task VALUES(?,?,?,?,?)", (f"part:{part}", "assemble_written",
                    "done" if part==1 else "queued", json.dumps({"series":"book", "part":f"part-{part:03}",
                    "scope":{"scope_hash":f"scope-{part}"}}), json.dumps({"sha256":str(part),
                    "timeline":{"frames":30}, "drive_file_id":f"export-{part}"})))
        save_release_plans(path, {"book":["scope-1", "scope-2"]})
        self.assertIsNone(next_finished_project(path, require_upload=False))
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE task SET state='done' WHERE id='part:2'")
        self.assertEqual(next_finished_project(path, require_upload=False), "book")
        self.assertIsNone(next_finished_project(path, require_upload=True))
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("INSERT INTO task VALUES('book','colab_discover','done',?,NULL)",
                         (json.dumps({"release_mode":"full_only", "cleanup_after_upload":False}),))
        self.assertEqual(next_finished_project(path, require_upload=True), "book")
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("INSERT INTO control VALUES('retirement:book','{\"final_verified\":true}')")
        self.assertIsNone(next_finished_project(path, require_upload=True))
        self.assertEqual(next_finished_project(path, require_upload=True, only_project="book"), "book")
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE task SET payload='{}' WHERE id='book'")
            for part in (1, 2):
                conn.execute("INSERT INTO task VALUES(?, 'publish_private', 'done', '{}', ?)",
                             (f"publish:{part}", json.dumps({"youtube_id":f"video-{part}"})))
        self.assertEqual(next_finished_project(path, require_upload=True), "book")

    def test_retirement_keeps_work_until_full_video_is_verified(self):
        from unittest.mock import patch
        from project_retirement import retire

        path = self.root / "unfinished-release.sqlite"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""CREATE TABLE control(name TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE task(id TEXT PRIMARY KEY,kind TEXT,state TEXT,payload TEXT,result TEXT);
                CREATE TABLE project_task(project TEXT,task_id TEXT);
                INSERT INTO task VALUES('book','colab_discover','done','{"title":"Book"}','{"chapters":[]}');""")
        with (patch.dict("os.environ", {"YOUTUBE_TOKEN_JSON":"test", "YOUTUBE_CHANNEL_ID":"test"}),
              patch("project_retirement.next_finished_project", return_value="book"),
              patch("project_retirement.keep_parts", return_value=[{"part":1}]),
              patch("project_retirement.finalize_video", return_value=None),
              patch("project_retirement.write_release_index") as index,
              patch("project_retirement.selected_media") as media,
              patch("project_retirement.delete_records") as records):
            retire(path, "book", lambda: None, purge_working=True)
        index.assert_not_called()
        media.assert_not_called()
        records.assert_not_called()
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM task").fetchone()[0], 1)

    def test_drive_video_removal_checks_its_identity_and_can_resume(self):
        from unittest.mock import patch
        from cloud_media import MediaBlocked
        from project_retirement import remove_release_exports

        part = {'part':1,'drive_slot':3,'object':'finished/book/Part 01.mp4','drive_file_id':'part-id','bytes':100}
        final = {'storage_slot':2,'object':'finished/book/Full Manga.mp4','drive_file_id':'full-id','bytes':200}
        current = {'Part 01.mp4':{'ID':'part-id','Size':100},'Full Manga.mp4':{'ID':'unrelated','Size':200}}
        with (patch('project_retirement.Archive') as build,
              patch('project_retirement.export_stat',side_effect=lambda _drive,path:current.get(path.rsplit('/',1)[-1]))):
            drive = build.return_value
            drive.destination = 'gdrive:manga-studio-vnext'
            with self.assertRaises(MediaBlocked):
                remove_release_exports(self.root,'book',[part],final)
            drive.call.assert_not_called()
            current.pop('Part 01.mp4')
            current['Full Manga.mp4'] = {'ID':'full-id','Size':200}
            remove_release_exports(self.root,'book',[part],final)
            self.assertEqual(drive.call.call_count,1)
            self.assertIn('Full Manga.mp4',drive.call.call_args.args[1][1])

    def test_idle_workspaces_are_only_purged_after_release_and_checkpoint_last(self):
        from unittest.mock import patch
        from hosted_job import initialize_queue
        from storage_maintenance import purge_idle_workspaces

        queue = self.root/'reset.sqlite'
        initialize_queue(queue)
        roots = {'gdrive:':'base-id','queue:':'owner-id','alias:':'owner-id'}
        purged = []

        class Drive:
            def __init__(self,settings,_name):
                self.remote = settings['remote']

            def run(self,command,path,*args,**kwargs):
                if command=='lsjson':
                    folder = roots[self.remote]
                    return json.dumps([{'IsDir':True,'Path':'manga-studio-vnext','ID':folder}] if folder else [])
                self.assert_target(path,args)
                purged.append(self.remote)
                folder = roots[self.remote]
                for remote,identity in roots.items():
                    if identity==folder:
                        roots[remote] = None

            def assert_target(self,path,args):
                assert path==self.remote+'manga-studio-vnext' and '--drive-use-trash=false' in args

        env = {'MANGA_RCLONE_CONFIG':'unused','MANGA_RCLONE_CONFIG_2':'unused','MANGA_RCLONE_CONFIG_3':'unused',
               'MANGA_DRIVE_REMOTE_2':'queue:','MANGA_DRIVE_REMOTE_3':'alias:'}
        with (patch.dict('os.environ',env,clear=True),patch('storage_maintenance.Drive',Drive)):
            self.assertFalse(purge_idle_workspaces(queue,lambda:None))
            with closing(sqlite3.connect(queue)) as db, db:
                db.execute("INSERT INTO task(id,kind,payload,state,due,updated) VALUES('new','colab_discover','{}','queued',0,0)")
            self.assertFalse(purge_idle_workspaces(queue,lambda:None,release_finished=True))
            with closing(sqlite3.connect(queue)) as db, db:
                db.execute("DELETE FROM task WHERE id='new'")
            self.assertTrue(purge_idle_workspaces(queue,lambda:None,release_finished=True))
        self.assertEqual(purged,['gdrive:','queue:'])

    def test_disabling_upscale_keeps_frozen_dependencies_and_restores_waiting_work(self):
        from hosted_resources import apply_upscale_mode

        path=self.root/'upscale-toggle.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(Path('cloud/schema.sql').read_text(encoding='utf-8'))
            for task,kind,spec in (
                ('book','archive_catalog',{'upscale_profiles':[]}),
                ('held-batch','colab_upscale',{}),('frozen-batch','colab_upscale',{}),
                ('render','render_written',{'upscale':'frozen-batch'}),
                ('part','assemble_written',{}),
            ):
                db.execute("INSERT INTO task(id,kind,payload,due,updated) VALUES(?,?,?,0,0)",(task,kind,json.dumps(spec)))
                db.execute("INSERT INTO project_task VALUES('book',?)",(task,))
            db.executemany("INSERT INTO dependency VALUES(?,?)", [('part','render'),('render','frozen-batch')])
        self.assertEqual(apply_upscale_mode(path,'book'),1)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(dict(db.execute("SELECT id,state FROM task"))['held-batch'], 'archived')
            self.assertEqual(dict(db.execute("SELECT id,state FROM task"))['frozen-batch'], 'queued')
            db.execute("UPDATE task SET payload=? WHERE id='book'",(json.dumps({'upscale_profiles':[2]}),))
        self.assertEqual(apply_upscale_mode(path,'book'),1)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(dict(db.execute("SELECT id,state FROM task"))['held-batch'], 'queued')

    def test_upscale_backlog_uses_registered_slots_and_avoids_gpu_holds(self):
        from hosted_resources import balance_upscale_queue

        path=self.root/'gpu.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(Path('cloud/schema.sql').read_text(encoding='utf-8'))
            db.execute("INSERT INTO control VALUES('colab-gpu:2',CAST(unixepoch()+1800 AS TEXT))")
            old='{ "colab_slot":2,"upscale_profiles":[2,3] }'
            for index,state in enumerate(('queued','queued','running')):
                db.execute("INSERT INTO task(id,kind,state,payload,due,updated) VALUES(?,'colab_upscale',?,?,0,0)",
                           (f'batch{index}',state,old))
        balance_upscale_queue(path,[2,3,4])
        with closing(sqlite3.connect(path)) as db:
            batches=[json.loads(row[0]) for row in db.execute('SELECT payload FROM task ORDER BY id')]
        self.assertEqual([batch['colab_slot'] for batch in batches],[3,4,2])
        self.assertEqual(batches[0]['upscale_profiles'],[2,3,4])
        self.assertEqual(batches[2]['upscale_profiles'],[2,3])

    def test_parallel_disjoint_chapters_and_dependency(self):
        a = self.store.enqueue("chapter:1", "download", {})
        b = self.store.enqueue("chapter:2", "download", {})
        child = self.store.enqueue("read:chapter:1", "read", {}, depends=(a,))
        self.assertIsNone(self.store.claim("reader", ["read"]))
        one = self.store.claim("downloader-1", ["download"])
        two = self.store.claim("downloader-2", ["download"])
        self.assertEqual({one["id"], two["id"]}, {a, b})
        self.store.finish(one if one["id"] == a else two, {"verified": True}, True)
        self.assertEqual(self.store.claim("reader", ["read"])["id"], child)

    def test_expired_lease_has_stale_completion_fencing(self):
        self.store.enqueue("chapter:1", "download", {})
        old = self.store.claim("dead-worker", ["download"], ttl=0)
        new = self.store.claim("replacement", ["download"])
        self.assertEqual(old["id"], new["id"])
        self.assertFalse(self.store.finish(old, {}, True))
        self.assertTrue(self.store.finish(new, {}, True))

    def test_archive_refuses_full_drive_and_preserves_verified_local_video(self):
        from unittest.mock import patch
        from render_tasks import archive_part, hash_file, MediaError
        config=self.root/"drive.conf"
        config.write_text("[gdrive]")
        remote=self.store.add_resource("Test Drive","drive",str(config),{"remote":"gdrive:"})
        video=self.root/"video.mp4"
        video.write_bytes(b"completed output")
        parent=self.store.enqueue("assembly","assemble_part",{})
        work=self.store.claim("render",["assemble_part"])
        self.store.finish(work,{"path":str(video),"sha256":hash_file(video),"bytes":video.stat().st_size},True)
        self.store.enqueue("archive","archive_part",{"assembly":parent},resource=remote,depends=(parent,))
        task=self.store.claim("archive",["archive_part"])
        with patch("workers.execute",return_value={"free":1}),patch("subprocess.run") as process:
            with self.assertRaisesRegex(MediaError,"verified video remains local"):
                archive_part(self.store,task)
            process.assert_not_called()
        self.assertTrue(video.is_file())

    def test_part_planner_keeps_order_and_short_tail_without_replanning(self):
        from part_planner import plan_parts
        units=[dict(id=f"unit-{n:04}",text_sha256=f"draft-{n}",duration_seconds=600,
                    boundary={"score":5 if n==5 else 2}) for n in range(1,8)]
        started=plan_parts(units)
        self.assertEqual(len(started["parts"]),1)
        self.assertEqual(started["parts"][0]["duration_seconds"],3000)
        done=plan_parts(units,complete=True,frozen=started["parts"])
        self.assertEqual([u["id"] for part in done["parts"] for u in part["units"]],[x["id"] for x in units])
        self.assertEqual(done["parts"][1]["duration_exception"],"short_remaining_or_boundary")
        with self.assertRaisesRegex(ValueError,"frozen part changed"):
            plan_parts([{**units[0],"text_sha256":"changed"},*units[1:]],frozen=started["parts"])

    def test_part_planner_keeps_a_complete_fitting_book_together(self):
        from part_planner import plan_parts
        units=[dict(id=f"unit-{n:04}",text_sha256=f"draft-{n}",duration_seconds=600,
                    boundary={"score":5 if n==5 else 1}) for n in range(1,7)]
        result=plan_parts(units,complete=True)
        self.assertEqual(len(result["parts"]),1)
        self.assertEqual(result["parts"][0]["duration_seconds"],3600)

    def test_dashboard_hides_credential_references(self):
        path = self.root / "private-file.txt"
        path.write_text("test-secret-value")
        self.store.add_resource("Colab fixture", "colab", str(path), {})
        server = create_server(self.store, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with urlopen(url+"/api/status", timeout=5) as response:
                state = response.read().decode()
            self.assertNotIn(str(path.name), state)
            self.assertNotIn("test-secret-value", state)
            self.assertEqual(json.loads(state)["resources"][0]["name"], "Colab fixture")
            with urlopen(url, timeout=5) as response:
                self.assertIn("Manga Studio VNext", response.read().decode())
        finally:
            server.shutdown()
            server.server_close()

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "Hosted checkpoint dependency is absent")
    def test_hosted_session_waits_for_interrupted_render_lease(self):
        from hosted_job import SCHEMA, choose_colab_slot, continuation_work, pending_soon

        path = self.root / "hosted.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA.read_text(encoding="utf-8"))
            now = db.execute("SELECT unixepoch()").fetchone()[0]
            db.execute("""INSERT INTO task (id,kind,payload,state,updated,due,expires,attempts)
                        VALUES ('render','render_written','{}','running',?,?,?,1)""",
                       (now, now, now + 120))
        self.assertTrue(continuation_work(path, {"render_written"}))
        self.assertTrue(pending_soon(path, now + 300))
        self.assertFalse(pending_soon(path, now + 60))
        self.assertFalse(pending_soon(path, now + 300, {"render_written"}))
        self.assertEqual(choose_colab_slot([2, 3, 4], {2}, {3}), 4)
        self.assertEqual(choose_colab_slot([2, 3, 4], {2}, {3, 4}), 0)

    def test_colab_render_reuses_verified_receipt(self):
        import os
        from subprocess import CompletedProcess
        from unittest.mock import patch
        from cloud_colab import process

        task = {"id": "fixture", "kind": "render_written", "lease": "lease",
                "payload": json.dumps({"drive_slot": 2, "unit": "unit-0001"})}
        digest = "a" * 64
        video = {"unit": "unit-0001", "sha256": digest, "object": f"renders/aa/{digest}.mp4",
                 "width": 1920, "height": 1080, "fps": "30/1", "source": "vnext"}
        profiles = {"COLAB_ADC_JSON_3": "{}", "MANGA_RCLONE_CONFIG": "source config",
                    "MANGA_RCLONE_CONFIG_2": "destination config", "MANGA_DRIVE_REMOTE_2": "drive:"}
        with patch.dict(os.environ, profiles), patch("cloud_colab.subprocess.run") as run:
            def receipt(command, **_):
                return CompletedProcess(command, 0, json.dumps({"task": "fixture", "render": video}).encode(), b"")
            run.side_effect = receipt
            self.assertEqual(process(task, None, render_slot=3), ("done", video, 0))
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][0], "rclone")
            video["height"] = 720
            state, result, _ = process(task, None, render_slot=3)
            self.assertEqual(state, "deferred")
            self.assertIn("video metadata", result["reason"])

    def test_colab_discover_commits_when_drive_read_times_out(self):
        from subprocess import CompletedProcess, TimeoutExpired
        from unittest.mock import Mock, patch
        from cloud_colab import process

        task = {"id":"catalog","kind":"colab_discover","lease":"lease",
                "payload":json.dumps({"drive_slot":2,"colab_slot":2})}
        receipt = {"task":"catalog","chapters":[{"name":"1","url":"https://weebcentral.com/chapters/abc"}]}
        (self.root/"legacy").mkdir()
        for name in ("cloud_media.py", "drive_errors.py", "asset_ledger.py", "legacy/series_inventory.py",
                     "colab_task_payload.py"):
            (self.root/name).touch()
        profiles = {"COLAB_ADC_JSON_2":"{}", "MANGA_RCLONE_CONFIG":"source config",
                    "MANGA_RCLONE_CONFIG_2":"destination config", "MANGA_DRIVE_REMOTE_2":"drive:"}
        receipts = iter((receipt,{"task":"chapter","artifacts":[{"name":"001.png"}]}))
        def command(args, **kwargs):
            if args[0] == "rclone":
                raise TimeoutExpired(args, kwargs["timeout"])
            output = "STUDIO_TASK_RECEIPT " + json.dumps(next(receipts)) if "exec" in args else ""
            return CompletedProcess(args,0,output.encode(),b"")
        with (patch.dict("os.environ",profiles), patch("cloud_colab.__file__", str(self.root/"cloud_colab.py")),
              patch("cloud_colab.session_home",return_value=self.root),patch("cloud_colab._intake_sessions",{}),
              patch("cloud_colab.subprocess.run",side_effect=command) as run):
            self.assertEqual(process(task,Mock()),("done",receipt,0))
            self.assertEqual(sum(call.args[0][0]=="rclone" for call in run.call_args_list),1)
            self.assertEqual(process({**task,"id":"chapter","kind":"colab_download"},Mock())[0],"done")
            commands = [call.args[0] for call in run.call_args_list if call.args[0][0]=="colab"]
            self.assertEqual(sum("new" in args for args in commands),1)
            self.assertEqual(sum("/content/vnext-pipeline.zip" in args for args in commands),1)
            self.assertTrue(all("--config" in args for args in commands))

    def test_colab_startup_can_rotate_when_receipt_lookup_is_unavailable(self):
        from subprocess import CompletedProcess
        from unittest.mock import Mock, patch
        from cloud_colab import process

        task = {"id":"chapter","kind":"colab_download","lease":"lease",
                "payload":json.dumps({"drive_slot":2,"colab_slot":2,"download_profiles":[2,3]})}
        (self.root/"legacy").mkdir()
        for name in ("cloud_media.py","drive_errors.py","asset_ledger.py","legacy/series_inventory.py"):
            (self.root/name).touch()
        profiles = {"COLAB_ADC_JSON_2":"{}", "MANGA_RCLONE_CONFIG":"source config",
                    "MANGA_RCLONE_CONFIG_2":"destination config", "MANGA_DRIVE_REMOTE_2":"drive:"}
        def command(args, **kwargs):
            return CompletedProcess(args,1,b"",b"temporary service failure")
        with (patch.dict("os.environ",profiles),patch("cloud_colab.__file__",str(self.root/"cloud_colab.py")),
              patch("cloud_colab.session_home",return_value=self.root),patch("cloud_colab._intake_sessions",{}),
              patch("cloud_colab.subprocess.run",side_effect=command) as run):
            status,result,delay = process(task,Mock())
            self.assertEqual((status,result["rotate_colab"],delay),("deferred",True,60))
            self.assertEqual(sum(call.args[0][0]=="rclone" for call in run.call_args_list),1)

    def test_t4_encoder_preserves_frame_format_and_requires_quality(self):
        from cloud_render import nvenc_command, retains_quality, sample_frames

        command = ["ffmpeg", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1920x1080",
                   "-r", "30", "-i", "pipe:0", "-an", "-c:v", "libx264", "-preset", "veryfast",
                   "-crf", "17", "-pix_fmt", "yuv420p", "-threads", "4", "picture.mp4"]
        accelerated = nvenc_command(command)
        self.assertEqual(accelerated[:13], command[:13])
        self.assertEqual(accelerated[-3:], ["-pix_fmt", "yuv420p", "picture.mp4"])
        self.assertIn("h264_nvenc", accelerated)
        baseline = [(0.9, 0.9), (0.95, 0.95)]
        self.assertTrue(retains_quality(baseline, [(0.9, 0.95), (0.96, 0.95)], 2))
        self.assertFalse(retains_quality(baseline, [(0.89, 0.9), (1.0, 1.0)], 2))
        self.assertFalse(retains_quality(baseline, baseline[:1], 2))
        self.assertEqual(len(sample_frames(120)), 36)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "Video dependency is absent")
    def test_camera_rounding_comparison_handles_signed_differences(self):
        import numpy as np
        from cloud_camera_cuda import rounding_difference

        reference = np.full((10, 10, 3), 255, dtype=np.uint8)
        accelerated = reference.copy()
        self.assertEqual(rounding_difference(reference, accelerated), (0, 0))
        accelerated[0, 0, 0] = 254
        self.assertEqual(rounding_difference(reference, accelerated), (1, 1/300))
        accelerated[4, 1, 1] = 0
        self.assertEqual(rounding_difference(reference, accelerated), (255, 2/300))

    def test_cleanup_keeps_shared_objects_and_rejects_changed_archive(self):
        from unittest.mock import Mock, patch
        from drive_retention import plan_cleanup, trash_prepared

        title, shared, obsolete = "a"*12, "b"*64, "c"*64
        latest = {"files": [
            {"path": f"manga/{title}/downloads/1/001.png", "sha256": obsolete, "bytes": 99},
            {"path": f"manga/{title}/downloads/1/002.png", "sha256": shared},
            {"path": "manga/active/source/1/page.png", "sha256": shared},
        ]}
        selected, compacted = plan_cleanup({"latest": latest}, [title], set(), set(), set())
        self.assertEqual(set(selected), {obsolete})
        self.assertEqual(len(compacted["latest"]["files"]), 2)
        self.assertFalse(plan_cleanup({"latest": latest}, [title], {obsolete}, set(), set())[0])

        drive, checkpoint = Mock(), Mock()
        drive.get.return_value = b'{"manifest_sha256":"changed"}'
        plan = {"source_pointers": {"previous": "old", "latest": "old"},
                "new_pointers": {"previous": "new", "latest": "new"}}
        with patch("drive_retention.load_manifest"):
            with self.assertRaisesRegex(RuntimeError, "pointer changed"):
                trash_prepared(drive, plan, self.root, checkpoint)
        drive.run.assert_not_called()
        checkpoint.assert_not_called()

    def test_drive_rebalance_selects_unique_old_unpinned_manifests(self):
        from datetime import datetime, timezone
        from drive_rebalance import choose_manifests

        cutoff = datetime(2026, 11, 20, tzinfo=timezone.utc)
        def row(letter, size, day=17):
            return {"Name": letter*64+".json", "Size": size, "ModTime": f"2026-11-{day}T00:00:00Z"}
        rows = [row("a", 90), row("b", 80), row("b", 80), row("c", 70, 22), row("d", 10), row("e", 15)]
        self.assertEqual(choose_manifests(rows, {"a"*64}, 22, cutoff), ["e"*64+".json", "d"*64+".json"])
        with self.assertRaises(ValueError):
            choose_manifests(rows, {"a"*64}, 26, cutoff)

    def test_new_upscaler_adopts_unstarted_titles_and_preserves_existing_renders(self):
        from cloud_production import ANIME_UPSCALE, upscale_id, upgrade_unstarted_upscaling

        path = self.root/"upscale.sqlite"
        payload = json.dumps({"production": True, "upscale_profiles": [2]})
        unstarted = json.dumps({"production": False, "upscale_profiles": [2]})
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript((Path(__file__).parent/"cloud"/"schema.sql").read_text(encoding="utf-8"))
            db.executemany("INSERT INTO task(id,kind,payload,state,updated,due) VALUES(?,?,?,?,0,0)", [
                ("new", "archive_catalog", unstarted, "done"),
                ("current", "archive_catalog", payload, "done"),
                ("legacy-upscale", "colab_upscale", "{}", "paused"),
                ("accepted-render", "render_written", "{}", "done"),
            ])
            db.execute("INSERT INTO control VALUES('project:new','paused')")
            db.executemany("INSERT INTO project_task VALUES(?,?)",[("new","legacy-upscale"),("current","accepted-render")])
        self.assertEqual(upgrade_unstarted_upscaling(path),1)
        self.assertEqual(upgrade_unstarted_upscaling(path),0)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT json_extract(payload,'$.upscale_model') FROM task WHERE id='new'").fetchone()[0],ANIME_UPSCALE)
            self.assertEqual(db.execute("SELECT json_extract(payload,'$.production') FROM task WHERE id='new'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT payload FROM task WHERE id='current'").fetchone()[0],payload)
            self.assertEqual(db.execute("SELECT state FROM task WHERE id='legacy-upscale'").fetchone()[0],"archived")
            self.assertEqual(db.execute("SELECT value FROM control WHERE name='project:new'").fetchone()[0],"paused")
        self.assertNotEqual(upscale_id(["a"*64],2,None),upscale_id(["a"*64],2,ANIME_UPSCALE))

    def test_missing_media_lookup_tries_registered_storage_and_reuses_hash_verified_clip(self):
        from unittest.mock import patch
        from cloud_media import Archive, MediaNotFound, checksum
        import os
        video=self.root/'original.mp4';video.write_bytes(b'verified clip')
        digest=checksum(video);receipt={'id':'render-a','object':f'renders/{digest[:2]}/{digest}.mp4',
                                      'sha256':digest,'storage_slot':2,'bytes':video.stat().st_size}
        credentials={'MANGA_RCLONE_CONFIG':'source','MANGA_RCLONE_CONFIG_2':'old','MANGA_RCLONE_CONFIG_3':'next',
                     'MANGA_DRIVE_REMOTE_2':'old:','MANGA_DRIVE_REMOTE_3':'next:'}
        def transfer(archive,config,args,timeout=600):
            if archive.dest==2:raise MediaNotFound('Drive could not find the requested object.')
            if args[0]=='lsjson':return json.dumps({'Size':video.stat().st_size})
            Path(args[2]).write_bytes(video.read_bytes())
        with patch.dict(os.environ,credentials,clear=True),patch.object(Archive,'call',transfer),patch('cloud_media.time.sleep'):
            result=Archive(self.root,2).get_output('renders',receipt,self.root/'recovered.mp4','.mp4')
        self.assertEqual(checksum(result),digest)

    def test_missing_media_recovery_requeues_only_verified_dependency(self):
        from cloud_production import recover_known_holds
        path=self.root/'media-repair.sqlite';digest='a'*64
        with closing(sqlite3.connect(path)) as db,db:
            db.executescript((Path(__file__).parent/'cloud'/'schema.sql').read_text(encoding='utf-8'))
            rows=[('render-a','render_written',{},'done',{'sha256':digest}),
                  ('part','assemble_written',{},'review',{'reason':'Missing clip','missing_task':'render-a','missing_sha256':digest}),
                  ('other','render_written',{},'done',{'sha256':'b'*64}),
                  ('old-part','assemble_written',{},'review',{'reason':'Drive could not find the requested object.'})]
            db.executemany('INSERT INTO task(id,kind,payload,state,result,updated,due) VALUES(?,?,?,?,?,0,0)',
                ((key,kind,json.dumps(body),state,json.dumps(result)) for key,kind,body,state,result in rows))
            db.execute("INSERT INTO dependency VALUES('part','render-a')")
        self.assertEqual(recover_known_holds(path),3);self.assertEqual(recover_known_holds(path),0)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT state,json_extract(payload,'$.media_repair') FROM task WHERE id='render-a'").fetchone(),('queued',digest))
            self.assertEqual(db.execute("SELECT state FROM task WHERE id='other'").fetchone()[0],'done')

    def test_media_moves_to_a_healthy_drive_and_follows_its_receipt(self):
        import os
        from unittest.mock import patch
        from cloud_media import Archive, checksum

        video = self.root/"video.mp4"
        video.write_bytes(b"video bytes")
        credentials = {"MANGA_RCLONE_CONFIG":"source", "MANGA_RCLONE_CONFIG_2":"old",
                       "MANGA_RCLONE_CONFIG_3":"next", "MANGA_DRIVE_REMOTE_2":"old:","MANGA_DRIVE_REMOTE_3":"next:"}

        def transfer(archive, _config, args, timeout=600):
            if args[0]=="about":
                return json.dumps({"free":0 if archive.dest==2 else 4*1024**3})
            self.assertEqual(archive.dest,3)
            if args[0]=="lsjson":
                return json.dumps({"Size":video.stat().st_size,"ID":"saved","Hashes":{"md5":checksum(video,"md5")}})
            if args[1].startswith("next:"):
                Path(args[2]).write_bytes(video.read_bytes())
            return b""

        with patch.dict(os.environ,credentials), patch.object(Archive,"call",transfer):
            source = Archive(self.root,2)
            receipt = source.put_video(video,"parts")
            self.assertEqual(receipt["storage_slot"],3)
            saved = source.get_output("parts",receipt,self.root/"retrieved.mp4",".mp4")
            self.assertEqual(saved.read_bytes(),video.read_bytes())
            page = source.get_page({"archive":"vnext","drive_slot":3,"sha256":receipt["sha256"]},
                                   self.root/"retrieved.png")
            self.assertEqual(page.read_bytes(),video.read_bytes())

    def test_metadata_only_unit_and_failed_source_unblock_without_dropping_story(self):
        from cloud_production import recover_known_holds
        from cloud_writer import metadata_only
        path=self.root/'source-recovery.sqlite'
        cover={'page_id':'cover','story':False,'page_kind':'cover','evidence':{'pages':[
            {'panels':[{'visible_events':[],'texts':[{'kind':'metadata','text':'Title'}]}],'uncertainties':[]}]}}
        story={**cover,'page_id':'story','evidence':{'pages':[{'panels':[{'visible_events':['She speaks'],'texts':[]}]}]}}
        self.assertTrue(metadata_only([cover]));self.assertFalse(metadata_only([story]))
        with closing(sqlite3.connect(path)) as db,db:
            db.executescript((Path(__file__).parent/'cloud'/'schema.sql').read_text(encoding='utf-8'))
            rows=[('missing','read_page',{},'review',{'reason':'Source could not be downloaded and hash-verified.'}),
                  ('cover','read_page',{},'done',cover),('story','read_page',{},'done',story),
                  ('writer','write_unit',{'unit':'unit-0001','chapters':['1'],'readings':['cover']},'review',{'reason':"Writer validation recovery exhausted for unit-0001: ['Empty narration']"}),
                  ('story-writer','write_unit',{'unit':'unit-0002','chapters':['2'],'readings':['story']},'queued',{})]
            db.executemany('INSERT INTO task(id,kind,payload,state,result,updated,due) VALUES(?,?,?,?,?,0,0)',
                ((key,kind,json.dumps(body),state,json.dumps(result)) for key,kind,body,state,result in rows))
        self.assertEqual(recover_known_holds(path),2)
        self.assertEqual(recover_known_holds(path),0)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT state FROM task WHERE id='missing'").fetchone()[0],'queued')
            self.assertEqual(db.execute("SELECT state,json_extract(result,'$.omission') FROM task WHERE id='writer'").fetchone(),('omitted','metadata_only'))
            self.assertEqual(db.execute("SELECT state FROM task WHERE id='story-writer'").fetchone()[0],'queued')

    def test_recovery_and_automatic_private_upload_are_idempotent(self):
        from cloud_production import queue_private_exports, recover_known_holds

        path = self.root/"publishing.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript((Path(__file__).parent/"cloud"/"schema.sql").read_text(encoding="utf-8"))
            records=[("part","assemble_written",{"part":"part-003","drive_slot":2,"title":"Story"},"done",
                      {"storage_slot":3,"drive_file_id":"file","sha256":"a"*64}),
                     ("writer","write_unit",{},"review",{"reason":"Writer validation recovery exhausted for unit: source commentary in narration"}),
                     ("writer-source","write_unit",{},"review",{"reason":"Writer source could not be hash-verified.","page":"page-35"}),
                     ("render-transfer","render_written",{},"review",{"reason":"Drive operation copyto failed: transfer or verification error."}),
                     ("render-timeout","render_written",{},"review",{"reason":"Drive operation copyto timed out."}),
                     ("part-two","assemble_written",{},"review",{"reason":"Destination Drive has insufficient room including the 1 GiB reserve."}),
                     ("saved-speech","tts",{},"done",{"speech_profile":"charon-lead-in-v1"}),
                     ("render-speech","render_written",{},"review",{"reason":"Saved speech needs local lead-in verification before it can be used."})]
            db.executemany("INSERT INTO task(id,kind,payload,state,result,updated,due) VALUES(?,?,?,?,?,0,0)",
                           ((key,kind,json.dumps(body),state,json.dumps(result)) for key,kind,body,state,result in records))
            db.execute("INSERT INTO project_task VALUES('project','part')")
            db.execute("INSERT INTO dependency VALUES('render-speech','saved-speech')")
        self.assertEqual(recover_known_holds(path),7)
        self.assertEqual(recover_known_holds(path),0)
        self.assertEqual(queue_private_exports(path),1)
        self.assertEqual(queue_private_exports(path),0)
        with closing(sqlite3.connect(path)) as db:
            raw=db.execute("SELECT payload FROM task WHERE kind='publish_private'").fetchone()[0]
        self.assertEqual(json.loads(raw),{"drive_slot":3,"title":"Story | Manga Recap Part 3"})

    def test_drive_quota_errors_retry_without_reviewing_saved_pages(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from drive_errors import transient_drive_error
        from hosted_job import DriveQueue

        quota = b"Error 403: Quota exceeded for quota metric 'Queries', reason RATE_LIMIT_EXCEEDED"
        self.assertTrue(transient_drive_error(quota.decode()))
        self.assertFalse(transient_drive_error("Error 404: File not found"))
        queue = DriveQueue.__new__(DriveQueue)
        queue.command = ["rclone", "--config", "hidden"]
        failures = [SimpleNamespace(returncode=1, stderr=quota, stdout=b"") for _ in range(3)]
        success = SimpleNamespace(returncode=0, stderr=b"", stdout=b"verified")
        with patch("hosted_job.subprocess.run", side_effect=[*failures,success]) as run, \
             patch("hosted_job.time.sleep") as sleep:
            self.assertEqual(queue.run("lsjson", "gdrive:test"), b"verified")
        self.assertEqual(run.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

    def test_writer_service_outage_does_not_end_production_session(self):
        from cloud_writer import WriterHold, held_writer

        transient = held_writer(WriterHold("Writer service unavailable.", transient=True))
        exhausted = held_writer(WriterHold("Every key reached its quota."))
        self.assertEqual(transient[0], "deferred")
        self.assertFalse(transient[1]["key_sweep_exhausted"])
        self.assertEqual(transient[2], 300)
        self.assertTrue(exhausted[1]["key_sweep_exhausted"])

    def test_parallel_writer_preserves_ids_and_prior_source_dependencies(self):
        from cloud_production import parallel_writer_context
        from hosted_job import initialize_queue

        path = self.root/'parallel.sqlite'
        initialize_queue(path)
        with closing(sqlite3.connect(path)) as db, db:
            for n in range(1,4):
                page, writer = f'read:{n}', f'write:{n}'
                body = {'unit':f'unit-{n:04}', 'readings':[page], 'previous':[f'write:{i}' for i in range(1,n)]}
                db.execute("INSERT INTO task(id,kind,payload,state,due,updated) VALUES(?, 'read_page','{}','done',0,0)",(page,))
                db.execute("INSERT INTO task(id,kind,payload,state,due,updated) VALUES(?, 'write_unit',?,'queued',0,0)",(writer,json.dumps(body)))
                db.executemany('INSERT INTO dependency VALUES(?,?)',[(writer,p) for p in [page,*body['previous']]])
        self.assertEqual(parallel_writer_context(path),3)
        self.assertEqual(parallel_writer_context(path),0)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(set(db.execute("SELECT prerequisite FROM dependency WHERE task_id='write:3'").fetchall()),{('read:1',),('read:2',),('read:3',)})
            self.assertEqual(json.loads(db.execute("SELECT payload FROM task WHERE id='write:3'").fetchone()[0])['context_readings'],['read:1','read:2'])

    def test_media_drive_service_error_is_retryable(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from cloud_media import Archive, DriveTransient

        archive = Archive.__new__(Archive)
        response = SimpleNamespace(returncode=1, stdout=b"", stderr=b"Error 503: Backend unavailable")
        with patch("cloud_media.subprocess.run", return_value=response):
            with self.assertRaises(DriveTransient):
                archive.run(self.root/"remote.conf", ["copyto", "source", "target"])

    def test_part_messages_keep_the_previous_cut_and_omit_next_part_on_final(self):
        from editorial import DEFAULT_EDITORIAL, part_messages, recap_tail

        tail=recap_tail({"text":"At the gates, a carriage stopped. Rishe opened the door. Arnold waited outside."})
        first=part_messages(DEFAULT_EDITORIAL,"",False)
        second=part_messages({**DEFAULT_EDITORIAL,"credits":"Thanks, Alex."},tail,True)
        self.assertEqual(first["opening"],"")
        self.assertIn("next part",first["closing"])
        self.assertIn("Rishe opened the door. Arnold waited outside.",second["opening"])
        self.assertIn("Thanks, Alex.",second["closing"])
        self.assertNotIn("next part",second["closing"])

    def test_archived_cleanup_only_selects_exclusive_intermediates(self):
        from project_retention import cleanup_project

        path=self.root/"cleanup.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript((Path(__file__).parent/"cloud"/"schema.sql").read_text(encoding="utf-8"))
            discard, shared, output="a"*64,"b"*64,"c"*64
            album={"artifacts":[{"sha256":h,"object":f"objects/{h[:2]}/{h[2:]}","bytes":50}
                                for h in (discard,shared)]}
            items=[("source","colab_download",album),("other","read_page",{"sha256":shared}),
                   ("mine","read_page",{"sha256":discard}),("part","assemble_written",{"sha256":output})]
            db.executemany("INSERT INTO task(id,kind,state,payload,result,due,updated) VALUES(?,?,'done',?,?,0,0)",
                           ((key,kind,'{"drive_slot":2}',json.dumps(result)) for key,kind,result in items))
            db.executemany("INSERT INTO project_task VALUES(?,?)",[("archive",unit) for unit in ('source','mine','part')]+[("keep","other")])
            db.execute("INSERT INTO control VALUES('project:archive','archived')")
        preview=cleanup_project(path,"archive",None,None)
        self.assertEqual((preview['count'],preview['bytes']),(1,50))
        with self.assertRaises(ValueError):
            cleanup_project(path,"archive","wrong preview",lambda:None)

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "Video dependency is absent")
    def test_anime_area_proxy_neutralizes_only_monochrome_pages(self):
        from PIL import Image
        from cloud_camera import prefilter_pages

        shots = []
        for name in ("black-and-white", "color"):
            source = self.root/(name+".png")
            Image.new("RGB",(64,64),(245,238,220)).save(source)
            shots.append({"page_id":name,"source_path":str(source),"initial":{"z":1},"moves":[]})
        camera = {"config":{"height":32},"shots":shots}
        prefilter_pages(camera,self.root,area_only=True,monochrome_pages={"black-and-white"})
        for shot,mode in zip(shots,("L","RGB")):
            with Image.open(shot["source_path"]) as proxy:
                self.assertEqual(proxy.size,(40,40))
                self.assertEqual(proxy.mode,mode)

if __name__ == "__main__":
    unittest.main()
