"""Model history invariants are checked independently of stored JSON digests."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from infra_model_runtime import Generation, ModelRuntime, RuntimeFailure
from infra_model_runtime import transport
from infra_model_runtime.contracts import encode, fingerprint
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response
from test_r2_json_replay import ReplayStore


class ModelHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'runtime.sqlite';self.cfg=configuration()
        self.runtime=ModelRuntime.create(self.path,encoded(self.cfg))
        self.approval=self.runtime.approve('approval','openai',account='synthetic',service_revision='fixture',capability_contract=CONTRACT)
        self.request=Generation('example','job','answer','Synthetic',('openai',),32,time.time_ns()//1000000+60000)
        self.receipt=self.runtime.submit(self.request)

    def item(self,db,control_id):
        return json.loads(db.execute('SELECT body FROM rt_model_controls WHERE id=?',(control_id,)).fetchone()[0])

    def save(self,db,control_id,item):
        db.execute('UPDATE rt_model_controls SET body=?,digest=? WHERE id=?',(encode(item),fingerprint(item),control_id))

    def swap(self,db,first,second):
        a,b=self.item(db,first),self.item(db,second)
        a['sequence'],b['sequence']=b['sequence'],a['sequence']
        self.save(db,first,a);self.save(db,second,b)

    def resign(self,db,control_id,item):
        # Simulate a writer emitting consistent digests for an invalid intent.
        op=item['operation'];core_op='configure' if op=='configure' else 'application'
        core=json.loads(db.execute('SELECT body FROM rt_controls WHERE operation=? AND control_id=?',(core_op,control_id)).fetchone()[0])
        if op=='application':signature=fingerprint(item['intent']['command'])
        else:
            config_body=json.loads(db.execute('SELECT body FROM rt_meta').fetchone()[0])['config']
            signature=fingerprint(dict(expected=item['intent']['expected'],config=config_body))
        core['intent']=signature;core['receipt']['fingerprint']=signature
        item['receipt']=deepcopy(core['receipt'])
        db.execute('UPDATE rt_controls SET body=?,digest=? WHERE operation=? AND control_id=?',(encode(core),fingerprint(core),core_op,control_id))
        self.save(db,control_id,item)

    def rejects_without_repair(self):
        before=self.path.read_bytes()
        for operation,state in ((lambda:ModelRuntime(self.path),'not_applicable'),
                                (lambda:self.runtime.cancel('example','job','new-cancel'),'not_committed')):
            with self.assertRaises(RuntimeFailure) as caught:operation()
            self.assertEqual(caught.exception.code,'INTEGRITY_FAILURE')
            self.assertEqual(caught.exception.commit_state,state)
            self.assertEqual(self.path.read_bytes(),before)

    def test_configuration_revision_order_cannot_be_swapped(self):
        self.cfg['policy']['max_calls']=50;self.runtime.configure('cfg2',1,encoded(self.cfg))
        self.cfg['policy']['max_calls']=40;self.runtime.configure('cfg3',2,encoded(self.cfg))
        original=self.path.read_bytes()
        with closing(sqlite3.connect(self.path)) as db:
            with db:self.swap(db,'cfg2','cfg3')
        self.rejects_without_repair()
        self.path.write_bytes(original)  # Isolated fixture restoration, never product repair.
        self.assertEqual(ModelRuntime(self.path).configuration()[0],3)
        self.assertEqual(self.runtime.submit(self.request),self.receipt)

    def test_approval_must_match_configuration_at_its_history_position(self):
        self.cfg['profiles']['openai']['model']='changed-model'
        self.runtime.configure('change',1,encoded(self.cfg));original=self.path.read_bytes()
        with closing(sqlite3.connect(self.path)) as db:
            with db:self.swap(db,'approval','change')
        self.rejects_without_repair()
        self.path.write_bytes(original)
        with self.assertRaises(RuntimeFailure) as caught:self.runtime.run('example','job')
        self.assertEqual(caught.exception.code,'STALE')
        self.assertEqual(self.runtime.budget().issued_calls,0)

    def test_configuration_expected_revision_is_exact(self):
        self.runtime.configure('cfg2',1,encoded(self.cfg));original=self.path.read_bytes()
        for value in (True,1.0,0,2):
            with self.subTest(value=repr(value)):
                self.path.write_bytes(original)
                with closing(sqlite3.connect(self.path)) as db:
                    with db:
                        item=self.item(db,'cfg2');item['intent']['expected']=value
                        self.resign(db,'cfg2',item)
                self.rejects_without_repair()
        self.path.write_bytes(original)
        self.assertEqual(self.runtime.configure('cfg2',1,encoded(self.cfg)).revision,2)

    def test_application_control_command_obeys_public_value_contract(self):
        receipt=self.runtime.change_application('command','fixed-command',lambda *a:None)
        original=self.path.read_bytes()
        for value in (None,True,1,1.0,[],{},'x'*8193):
            with self.subTest(value_type=type(value).__name__):
                self.path.write_bytes(original)
                with closing(sqlite3.connect(self.path)) as db:
                    with db:
                        item=self.item(db,'command');item['intent']['command']=value
                        self.resign(db,'command',item)
                self.rejects_without_repair()
        self.path.write_bytes(original)
        self.assertEqual(self.runtime.change_application('command','fixed-command',lambda *a:self.fail('replayed callback')),receipt)

    def test_dispatch_deadline_is_integer_not_numerically_equal_float(self):
        with patch.object(transport,'invoke',return_value=(dict(status=None,complete=False,sent='maybe_sent'),b'')):
            self.runtime.run('example','job')
        original=self.path.read_bytes();budget=self.runtime.budget()
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                item=json.loads(db.execute('SELECT body FROM rt_model_jobs').fetchone()[0])
                item['dispatch_deadline_ms']=float(item['dispatch_deadline_ms'])
                db.execute('UPDATE rt_model_jobs SET body=?,digest=?',(encode(item),fingerprint(item)))
        self.rejects_without_repair();self.path.write_bytes(original)
        with patch.object(transport,'invoke',side_effect=AssertionError('UNKNOWN resent')):
            ModelRuntime(self.path).run('example','job')
        self.assertEqual(self.runtime.budget(),budget)
        self.assertEqual((budget.issued_calls,budget.output_reserved,budget.execution_occupied),(1,32,1))

    def test_numeric_equality_cannot_change_frozen_profile_types(self):
        original = self.path.read_bytes()
        for field in ('timeout_seconds', 'max_input_bytes', 'max_output_tokens'):
            with self.subTest(field=field):
                self.path.write_bytes(original)
                with closing(sqlite3.connect(self.path)) as db, db:
                    job = json.loads(db.execute('SELECT body FROM rt_model_jobs').fetchone()[0])
                    job['profile'][field] = float(job['profile'][field])
                    db.execute('UPDATE rt_model_jobs SET body=?,digest=?', (encode(job), fingerprint(job)))
                self.rejects_without_repair()

    def test_approval_replaced_before_registration_revision_is_ineligible(self):
        # Replacement and revocation in revision 1 must both exclude later
        # registrations, even with an identical target, wire and contract.
        original = self.path.read_bytes()
        for revoke in (False, True):
            with self.subTest(revoke=revoke):
                self.path.write_bytes(original)
                if revoke:
                    self.runtime.revoke('withdraw', 'openai')
                self.runtime.approve('replacement', 'openai', account='synthetic',
                                     service_revision='fixture', capability_contract=CONTRACT)
                self.runtime.configure('cfg2', 1, encoded(self.cfg))
                self.runtime.submit(Generation('example', 'later', 'answer', 'Synthetic', ('openai',),
                                               32, self.request.deadline_ms))
                self.assertEqual(ModelRuntime(self.path).submit(self.request), self.receipt)
                with closing(sqlite3.connect(self.path)) as db, db:
                    job = json.loads(db.execute("SELECT body FROM rt_model_jobs WHERE request_id='later'").fetchone()[0])
                    job['approval_id'] = 'approval'
                    db.execute("UPDATE rt_model_jobs SET body=?,digest=? WHERE request_id='later'",
                               (encode(job), fingerprint(job)))
                self.rejects_without_repair()

    def test_missing_model_schema_is_an_integrity_error(self):
        original=self.path.read_bytes()
        for name in ('rt_model_meta','rt_model_configs','rt_model_controls','rt_model_jobs','rt_model_payloads','rt_model_copies'):
            for defect in ('table','column'):
                with self.subTest(table=name,defect=defect):
                    self.path.write_bytes(original)
                    with closing(sqlite3.connect(self.path)) as db:
                        column='data' if name=='rt_model_payloads' else 'body'
                        sql='DROP TABLE '+name if defect=='table' else f'ALTER TABLE {name} RENAME COLUMN {column} TO broken'
                        with db:db.execute(sql)
                    self.rejects_without_repair()
        self.path.write_bytes(original)
        self.assertEqual(self.runtime.submit(self.request),self.receipt)

    def test_valid_configuration_aba_and_old_control_replay_remain_legal(self):
        with patch.object(transport,'invoke',return_value=(dict(status=200,complete=True,sent='response_received'),response())) as send:
            self.runtime.run('example','job')
            pending=Generation('example','pending','answer','Synthetic',('openai',),32,self.request.deadline_ms)
            self.runtime.submit(pending)
            first=deepcopy(self.cfg);self.cfg['profiles']['openai']['model']='changed-model'
            self.cfg['enabled']=False
            self.runtime.configure('to-b',1,encoded(self.cfg))
            self.runtime.approve('approve-b','openai',account='synthetic',service_revision='b',capability_contract=CONTRACT)
            self.runtime.configure('to-a',2,encoded(first))
            newer=self.runtime.approve('new-a','openai',account='synthetic',service_revision='fixture',capability_contract=CONTRACT)
            self.assertEqual(self.runtime.approve('approval','openai',account='synthetic',service_revision='fixture',capability_contract=CONTRACT),self.approval)
            self.assertEqual(ModelRuntime(self.path).run('example','job').call.outcome,'ok')
            self.assertEqual(send.call_count,1)
            self.assertEqual(self.runtime.control_status('new-a'),newer)
            with self.assertRaises(RuntimeFailure) as caught:self.runtime.run('example','pending')
            self.assertEqual(caught.exception.code,'STALE')
            self.assertEqual(send.call_count,1)
            self.assertEqual((self.runtime.budget().issued_calls,self.runtime.budget().output_used),(1,2))

    def test_sqlite_io_and_busy_are_not_relabelled_as_integrity(self):
        for native,code in ((sqlite3.SQLITE_IOERR,'STORAGE_ERROR'),(sqlite3.SQLITE_BUSY,'BUSY')):
            with self.subTest(native=native):
                original=self.runtime._store._data;before=self.path.read_bytes()
                def fail(db,table,key):
                    if table=='rt_model_configs':
                        exc=sqlite3.OperationalError('controlled storage error');exc.sqlite_errorcode=native;raise exc
                    return original(db,table,key)
                with patch.object(self.runtime._store,'_data',side_effect=fail):
                    with self.assertRaises(RuntimeFailure) as caught:self.runtime.budget()
                self.assertEqual((caught.exception.code,caught.exception.commit_state),(code,'not_applicable'))
                self.assertEqual(before,self.path.read_bytes())
                self.assertEqual(self.runtime.budget().issued_calls,0)


class SerialDispatchHistoryTests(ReplayStore):
    def rejects_inconsistent_history(self, runtime, send):
        saved = self.path.read_bytes()
        sent = send.call_count
        with patch.object(self.port, 'read', side_effect=AssertionError('external read')):
            for op in (self.reopen, lambda: runtime.run('example', 'job'),
                       lambda: runtime.recover('example', 'job'),
                       lambda: runtime.read_result('example', 'job')):
                with self.assertRaisesRegex(RuntimeFailure, 'INTEGRITY_FAILURE'):
                    op()
                self.assertEqual(send.call_count, sent)
                self.assertEqual(self.path.read_bytes(), saved)

    def test_queued_rows_cannot_erase_the_latest_dispatch(self):
        for hosted in (False, True):
            for earlier in (False, True):
                with self.subTest(hosted=hosted, earlier=earlier), \
                        patch.object(transport, 'invoke', return_value=(self.meta, response())) as send:
                    runtime = self.setup_store(hosted)
                    now = self.job.deadline_ms - 30000
                    if earlier:
                        runtime.submit(replace(self.job, request_id='earlier'))
                        with patch.object(time, 'time_ns', return_value=(now - 1) * 1000000):
                            runtime.run('example', 'earlier')
                    with closing(sqlite3.connect(self.path)) as db:
                        queued = {table: db.execute(
                            f"SELECT body,digest FROM {table} WHERE request_id='job'").fetchone()
                            for table in ('rt_calls', 'rt_model_jobs')}

                    def stop(phase):
                        if phase == 'after_remote':
                            raise KeyboardInterrupt

                    with patch.object(time, 'time_ns', return_value=now * 1000000), \
                            patch.object(runtime._store, '_checkpoint', side_effect=stop), \
                            self.assertRaises(KeyboardInterrupt):
                        runtime.run('example', 'job')
                    # A normal restart preserves the issued call with no capture.
                    self.assertTrue(self.reopen().run('example', 'job').call.issued)
                    self.assertEqual(runtime.budget().output_reserved, 32)
                    self.assertEqual(send.call_count, 1 + int(earlier))
                    # A mixed snapshot keeps the issue clock but contains two
                    # internally valid rows from before that issue.
                    with closing(sqlite3.connect(self.path)) as db, db:
                        for table, row in queued.items():
                            db.execute(f"UPDATE {table} SET body=?,digest=? WHERE request_id='job'", row)
                    self.rejects_inconsistent_history(runtime, send)

    def test_blocking_dispatch_cannot_precede_another_issue(self):
        for hosted in (False, True):
            for kind in ('unknown', 'quarantined'):
                with self.subTest(hosted=hosted, kind=kind):
                    runtime = self.setup_store(hosted)
                    runtime.submit(replace(self.job, request_id='previous'))
                    now = self.job.deadline_ms - 30000
                    last = response(id=None) if kind == 'unknown' else response(output=33)
                    # Missing usage keeps a reservation but does not hold the slot.
                    with patch.object(transport, 'invoke', side_effect=[
                            (self.meta, response(usage=None)), (self.meta, last)]) as send, \
                            patch.object(time, 'time_ns', return_value=now * 1000000):
                        runtime.run('example', 'previous')
                        status = runtime.run('example', 'job')
                        self.assertEqual(self.reopen().run('example', 'job'), status)
                        self.assertEqual(send.call_count, 2)
                        self.assertEqual(runtime.budget().quarantined, kind == 'quarantined')
                        self.assertEqual(runtime.budget().execution_occupied, int(kind == 'unknown'))
                        # Same-millisecond calls are legal. Move only the blocking
                        # one earlier, preserving its individual timeout.
                        with closing(sqlite3.connect(self.path)) as db, db:
                            job = json.loads(db.execute(
                                "SELECT body FROM rt_model_jobs WHERE request_id='job'").fetchone()[0])
                            job['dispatch_at_ms'] -= 1
                            job['dispatch_deadline_ms'] -= 1
                            db.execute("UPDATE rt_model_jobs SET body=?,digest=? WHERE request_id='job'",
                                       (encode(job), fingerprint(job)))
                        self.rejects_inconsistent_history(runtime, send)

    def test_only_one_call_can_block_even_with_equal_dispatch_times(self):
        for hosted in (False, True):
            with self.subTest(hosted=hosted), patch.object(transport, 'invoke', side_effect=[
                    (self.meta, response()), (self.meta, response(output=33))]) as send:
                runtime = self.setup_store(hosted)
                runtime.submit(replace(self.job, request_id='second'))
                with patch.object(time, 'time_ns', return_value=(self.job.deadline_ms - 30000) * 1000000):
                    with patch.object(self.app, 'settle', side_effect=RuntimeFailure('PAUSE')), \
                            self.assertRaisesRegex(RuntimeFailure, 'PAUSE'):
                        runtime.run('example', 'job')
                    with closing(sqlite3.connect(self.path)) as db:
                        pending = db.execute("SELECT body,digest FROM rt_calls WHERE request_id='job'").fetchone()
                    runtime.recover('example', 'job')
                    runtime.run('example', 'second')
                    self.assertTrue(self.reopen().budget().quarantined)
                    self.assertEqual(send.call_count, 2)
                    # Lose the first settlement while retaining the second issue.
                    with closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("UPDATE rt_calls SET body=?,digest=? WHERE request_id='job'", pending)
                    self.rejects_inconsistent_history(runtime, send)

    def test_dispatch_must_fit_the_original_approval_order(self):
        for hosted in (False, True):
            for outcome in ('ok', 'unknown', 'quarantined', 'tie'):
                with self.subTest(hosted=hosted, outcome=outcome):
                    runtime = self.setup_store(hosted)
                    now = self.job.deadline_ms - 30000
                    # The newer job sorts first by ID. Two completed calls in
                    # one millisecond cannot be ordered by that ID or by time.
                    newer = replace(self.job, request_id='a')
                    later = dict(unknown=response(id=None), quarantined=response(output=33))
                    with patch.object(transport, 'invoke', side_effect=[
                            (self.meta, response(text='{"first":1}')),
                            (self.meta, later.get(outcome, response()))]) as send:
                        with patch.object(time, 'time_ns', return_value=now * 1000000):
                            runtime.run('example', 'job')
                        runtime.approve('new', 'openai', account='synthetic',
                                        service_revision='second', capability_contract=CONTRACT)
                        runtime.submit(newer)
                        with patch.object(time, 'time_ns', return_value=(now + int(outcome == 'ok')) * 1000000):
                            runtime.run('example', 'a')
                        reopened = self.reopen()
                        before = reopened.budget()
                        if hosted:
                            with self.assertRaisesRegex(RuntimeFailure, 'STALE'):
                                reopened.read_result('example', 'job')
                        self.assertEqual(reopened.read_result('example', 'job', history=True), '{"first":1}')

                        # Both approvals match the frozen profile, wire and
                        # registration revision, but their lifetimes are disjoint.
                        with closing(sqlite3.connect(self.path)) as db, db:
                            for rid, approval in (('job', 'new'), ('a', 'approval')):
                                item = json.loads(db.execute(
                                    'SELECT body FROM rt_model_jobs WHERE request_id=?', (rid,)).fetchone()[0])
                                item['approval_id'] = approval
                                db.execute('UPDATE rt_model_jobs SET body=?,digest=? WHERE request_id=?',
                                           (encode(item), fingerprint(item), rid))
                        if outcome == 'tie':
                            self.assertEqual(self.reopen().budget(), before)
                        else:
                            self.rejects_inconsistent_history(runtime, send)
                        self.assertEqual(send.call_count, 2)

    def test_frozen_profile_must_still_match_at_a_possible_dispatch(self):
        # Registration freezes a target, not the default at dispatch. A call
        # can wait until its original profile becomes available again.
        runtime = self.setup_store(True)
        cfg = configuration()
        cfg['active_profile'] = 'local'
        original = cfg['profiles']['openai']['model']
        cfg['profiles']['openai']['model'] = 'different'
        runtime.configure('switch', 1, encoded(cfg))
        runtime.approve('chat', 'local', account='synthetic', service_revision='fixture',
                        capability_contract=CONTRACT)
        runtime.submit(replace(self.job, request_id='chat', allowed_profiles=('local',)))
        now = self.job.deadline_ms - 30000
        with patch.object(transport, 'invoke', side_effect=[
                (self.meta, response('openai_chat')), (self.meta, response())]) as send:
            with patch.object(time, 'time_ns', return_value=now * 1000000):
                runtime.run('example', 'chat')
                with self.assertRaisesRegex(RuntimeFailure, 'STALE'):
                    runtime.run('example', 'job')
            # Withdrawing the approval before restoring the profile would
            # leave no legal position for the later issue.
            cfg['profiles']['openai']['model'] = original
            runtime.configure('restore', 2, encoded(cfg))
            with patch.object(time, 'time_ns', return_value=(now + 1) * 1000000):
                runtime.run('example', 'job')
            runtime.revoke('withdraw', 'openai')
            self.assertEqual(self.reopen().budget().issued_calls, 2)
            with closing(sqlite3.connect(self.path)) as db, db:
                for key, sequence in (('restore', 5), ('withdraw', 4)):
                    data = json.loads(db.execute(
                        'SELECT body FROM rt_model_controls WHERE id=?', (key,)).fetchone()[0])
                    data['sequence'] = sequence
                    db.execute('UPDATE rt_model_controls SET body=?,digest=? WHERE id=?',
                               (encode(data), fingerprint(data), key))
            self.rejects_inconsistent_history(runtime, send)
            self.assertEqual(send.call_count, 2)


if __name__=='__main__':unittest.main()
