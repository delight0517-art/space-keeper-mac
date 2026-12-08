import contextlib,io,json,os,pathlib,plistlib,subprocess,sys,tempfile,time,unittest
from unittest.mock import patch
import verified_recovery as recovery
import git_integration as git

class RecoveryTests(unittest.TestCase):
    def test_discovery_enumerates_custody_repo_before_old_checkpoint_collection(self):
        with tempfile.TemporaryDirectory() as d:
            h=pathlib.Path(d).resolve(); repo=h/'repo'; repo.mkdir(); feature=h/'feature'
            git.git(repo,'init','-b','main'); git.git(repo,'config','user.name','Fixture'); git.git(repo,'config','user.email','fixture@example.invalid'); git.git(repo,'config','commit.gpgsign','false')
            (repo/'base').write_text('source'); git.git(repo,'add','.'); git.git(repo,'commit','-m','base'); git.git(repo,'worktree','add','-b','feature',str(feature))
            registry=h/'.codex/workflow/source-custody/registry.json'; registry.parent.mkdir(parents=True); registry.write_text(json.dumps({'repositories':[{'product':'M-Oasis','path':str(repo)}]}))
            result=recovery.discover({'status':'ok','items':[{'repo':str(h/'missing')}]},h)
            self.assertTrue(any(x['path']==str(feature) for x in result['items']))
            self.assertEqual(result['repoCount'],1)

    def test_discovery_skips_non_repo_roots_and_bare_common_dir(self):
        with tempfile.TemporaryDirectory() as d:
            h=pathlib.Path(d).resolve(); container=h/'workspace'; container.mkdir()
            seed=container/'seed'; seed.mkdir()
            git.git(seed,'init','-b','main'); git.git(seed,'config','user.name','Fixture'); git.git(seed,'config','user.email','fixture@example.invalid'); git.git(seed,'config','commit.gpgsign','false')
            (seed/'base').write_text('source'); git.git(seed,'add','.'); git.git(seed,'commit','-m','base')
            common=container/'M-Oasis.git'
            subprocess.run(['/usr/bin/git','init','--bare',str(common)],check=True,capture_output=True,text=True)
            git.git(seed,'remote','add','origin',str(common)); git.git(seed,'push','origin','main')
            source=container/'canonical'; feature=container/'feature'
            subprocess.run(['/usr/bin/git','--git-dir',str(common),'worktree','add',str(source),'main'],check=True,capture_output=True,text=True)
            subprocess.run(['/usr/bin/git','--git-dir',str(common),'worktree','add','-b','feature',str(feature)],check=True,capture_output=True,text=True)
            registry=h/'.codex/workflow/source-custody/registry.json'; registry.parent.mkdir(parents=True)
            registry.write_text(json.dumps({'repositories':[{'product':'M-Oasis portfolio','path':str(container)},{'product':'Space Keeper','path':str(source)}]}))
            result=recovery.discover({'status':'ok','items':[{'repo':str(container)},{'repo':str(source)}]},h)
        self.assertTrue(any(x['path']==str(feature) for x in result['items']))
        self.assertFalse(any(x['path']==str(common) for x in result['items']))
        self.assertFalse(result['incomplete'])
        self.assertEqual(result['errors'],[])
        self.assertEqual(result['repoCount'],1)

    def test_discovery_checks_more_than_twenty_repositories_within_time_budget(self):
        with tempfile.TemporaryDirectory() as d:
            h=pathlib.Path(d).resolve(); repos=[]
            for i in range(21):
                repo=h/f'repo-{i}'; repo.mkdir(); git.git(repo,'init','-b','main'); repos.append({'product':f'App {i}','path':str(repo)})
            registry=h/'.codex/workflow/source-custody/registry.json'; registry.parent.mkdir(parents=True); registry.write_text(json.dumps({'repositories':repos}))
            result=recovery.discover({'status':'ok','items':[]},h)
        self.assertEqual(result['repoCount'],21)
        self.assertFalse(result['incomplete'])
        self.assertEqual(result['errors'],[])

    def test_goal_already_met_never_deletes(self):
        with patch.object(recovery,'free_bytes',return_value=70_000_000_000):
            p={'createdAt':time.time(),'targetBytes':70_000_000_000,'candidates':[{'id':'x','kind':'duplicate-download','path':'/must-not-delete'}]}
            self.assertEqual(recovery.apply(p,'x',{'status':'ok','items':[]},True)['status'],'goal-already-met')

    def test_confirmation_staleness_and_unknown_inventory_fail_closed(self):
        for plan,tasks,confirmed in [({'createdAt':time.time()}, {'status':'ok'},False),({'createdAt':0},{'status':'ok'},True),({'createdAt':time.time()},{'status':'unavailable'},True)]:
            with self.assertRaises(ValueError): recovery.apply(plan,'x',tasks,confirmed)

    def test_update_preserves_latest_and_download_preserves_identical_copy(self):
        with tempfile.TemporaryDirectory() as d:
            h=pathlib.Path(d).resolve(); base=h/'Library/Caches/com.openai.codex/org.sparkle-project.Sparkle/Installation'
            for v in [1,2]:
                p=base/str(v)/'payload/ChatGPT.app/Contents'; p.mkdir(parents=True)
                (p/'Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':'com.openai.codex','CFBundleVersion':str(v)}))
            downloads=h/'Library/Caches/electron'; (downloads/'hash').mkdir(parents=True)
            (downloads/'electron-v1.zip').write_bytes(b'same archive'); (downloads/'hash/electron-v1.zip').write_bytes(b'same archive')
            with patch.object(recovery,'unused'),patch.object(recovery,'free_bytes',return_value=1):
                plan=recovery.preview({'items':[]},{'status':'ok','items':[]},70,h)
                self.assertEqual(len(plan['candidates']),2)
                old=next(x for x in plan['candidates'] if x['kind']=='superseded-codex-update')
                result=recovery.apply(plan,old['id'],{'status':'ok','items':[]},True,h)
                self.assertEqual(result['status'],'recovered'); self.assertFalse((base/'1').exists()); self.assertTrue((base/'2').exists())
                duplicate=next(x for x in plan['candidates'] if x['kind']=='duplicate-download')
                (downloads/'electron-v1.zip').write_bytes(b'changed')
                with self.assertRaises(ValueError): recovery.apply(plan,duplicate['id'],{'status':'ok','items':[]},True,h)
                self.assertTrue((downloads/'hash/electron-v1.zip').exists())

    def test_cli_apply_persists_receipt_and_clears_plan_for_synthetic_cache(self):
        import steward
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d).resolve(); state=home/'state'
            base=home/'Library/Caches/com.openai.codex/org.sparkle-project.Sparkle/Installation'
            old=base/'1/payload/ChatGPT.app/Contents'; new=base/'2/payload/ChatGPT.app/Contents'
            for path,version in [(old,'1'),(new,'2')]:
                path.mkdir(parents=True)
                (path/'Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':'com.openai.codex','CFBundleVersion':version}))
            tasks={'status':'ok','items':[]}
            with patch.dict(os.environ,{'HOME':str(home)}), \
                 patch.object(steward,'STATE',state), \
                 patch.object(steward,'task_checkpoints',return_value=tasks), \
                 patch.object(steward,'snapshot',side_effect=lambda:{'verifiedRecoveryReceipts':steward.read(state/'verified-recovery-receipts.json',[])}), \
                 patch.object(recovery,'unused'), patch.object(recovery,'free_bytes',return_value=1_000_000_000):
                plan=recovery.preview({'items':[]},tasks,70,home)
                item=plan['candidates'][0]
                steward.save(state/'verified-recovery-plan.json',plan)
                with patch.object(sys,'argv',['steward.py','verified-recovery-apply','--name',item['id'],'--confirmed']), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(steward.main(),0)
                receipts=steward.read(state/'verified-recovery-receipts.json',[])
                self.assertEqual(receipts[0]['status'],'recovered')
                self.assertEqual(receipts[0]['detail']['preservedVersion'],2)
                self.assertFalse((base/'1').exists())
                self.assertTrue(new.exists())
                self.assertEqual(steward.read(state/'verified-recovery-plan.json',{}),{})

    def test_real_git_retirement_keeps_commit_branch_and_recovery_tag(self):
        with tempfile.TemporaryDirectory() as d:
            repo=pathlib.Path(d).resolve()/'repo'; repo.mkdir(); source=pathlib.Path(d).resolve()/'feature'
            git.git(repo,'init','-b','main'); git.git(repo,'config','user.name','Fixture'); git.git(repo,'config','user.email','fixture@example.invalid'); git.git(repo,'config','commit.gpgsign','false')
            (repo/'source').write_text('keep'); git.git(repo,'add','.'); git.git(repo,'commit','-m','base')
            git.git(repo,'worktree','add','-b','feature',str(source)); item={'repo':str(repo),'path':str(source)}
            with patch.object(git,'ownership',side_effect=lambda p:contextlib.nullcontext()),patch('generated_cleanup.open_files',return_value=[]):
                plan=git.retirement_preview(item); receipt=git.retire(item,plan,confirmed=True)
            self.assertFalse(source.exists()); self.assertEqual(git.git(repo,'rev-parse',receipt['recoveryRef']).stdout.strip(),receipt['head'])
            self.assertEqual(git.git(repo,'rev-parse','refs/heads/feature').stdout.strip(),receipt['head'])
