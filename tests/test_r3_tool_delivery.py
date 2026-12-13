"""Loopback HTTP through R3 confirmation, accounting and business reads."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from typing import NamedTuple
from unittest.mock import patch

from infra_model_runtime import Generation, HostedModelRuntime, RuntimeFailure, transport
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response
from test_r2_http import server
from test_r3_hosted import App, Content, Host
from test_r2_json_replay import ReplayStore


class Expected(NamedTuple):
    code: str
    usage: str
    terminal: bool
    used: int
    reserved: int
    quarantined: bool = False


class ToolDeliveryTests(unittest.TestCase):
    def denied(self, code, operation, *args, **kwargs):
        with self.assertRaises(RuntimeFailure) as caught:
            operation(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_same_text_across_tool_fields_http_framing_and_lost_confirmation(self):
        fn = dict(name='lookup', arguments='{}')
        tool = dict(type='function', id='call_1', function=fn)
        text = json.dumps({'tool_calls': [tool]})
        for profile, adapter in (('openai', 'openai_responses'), ('local', 'openai_chat')):
            plain = response(adapter, text=text)
            body = json.loads(plain)
            if profile == 'openai':
                body['output'].append(dict(type='function_call', call_id='call_1', **fn))
            else:
                body['choices'][0]['message']['tool_calls'] = [tool]
            mixed = encoded(body)
            del body['id']
            no_id = encoded(body)
            body['usage']['total_tokens'] += 1
            for raw, http, deficit, expected in (
                (plain, 200, 0, Expected('OK', 'known', True, 2, 0)),
                (mixed, 200, 0, Expected('OUTPUT_INVALID', 'known', True, 2, 0)),
                (mixed, 200, 1, Expected('OUTCOME_UNKNOWN', 'missing', False, 0, 32)),
                (mixed, 429, 0, Expected('RATE_LIMITED', 'missing', False, 0, 32)),
                (no_id, 200, 0, Expected('OUTCOME_UNKNOWN', 'known', False, 2, 30)),
                (encoded(body), 200, 0, Expected('USAGE_CONTRACT_VIOLATION', 'invalid', False, 2, 30, True)),
            ):
                with self.subTest(profile=profile, http=http, deficit=deficit, expected=expected):
                    head = f'HTTP/1.1 {http} Fixture\r\nContent-Length: {len(raw) + deficit}\r\n\r\n'
                    with server(message=head.encode() + raw) as (url, calls):
                        self.check_delivery(profile, url, calls, raw, deficit == 0, expected, text)

    def check_delivery(self, profile, url, calls, raw, complete, expected, text):
        cfg = configuration(url)
        cfg['active_profile'] = profile
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'host.db'
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE materials (text TEXT)')
            db.execute("INSERT INTO materials VALUES ('source')")
            db.commit()
        app, host = App(), Host()
        settle = self.enterContext(patch.object(app, 'settle', wraps=app.settle))
        content = Content(host)
        runtime = HostedModelRuntime.attach(path, encoded(cfg), app, host=host, content=content)
        runtime.approve('approval', profile, account='synthetic', service_revision='fixture',
                        capability_contract=CONTRACT)
        key = ('example', 'job')
        request = Generation(*key, 'answer', 'source', (profile,), 32, time.time_ns() // 1000000 + 60000)
        receipt = runtime.submit(request)
        put = content.put_if_absent

        def lose_ack(key, data):
            put(key, data)
            if key.role == 'response':
                raise OSError('lost response acknowledgment')

        with patch.object(content, 'put_if_absent', side_effect=lose_ack):
            with self.assertRaisesRegex(OSError, 'lost response acknowledgment'):
                runtime.run(*key)
        pending = runtime.status(*key)
        self.assertEqual((pending.code, pending.usage_status), (expected.code, expected.usage))
        self.assertEqual(pending.send_state, 'response_received')
        self.assertIs(pending.capture_complete, complete)
        self.assertFalse(pending.call.terminal)
        self.assertEqual(pending.call.observation_revision, 0)
        before = runtime.budget()
        self.assertEqual((before.output_used, before.output_reserved, before.execution_occupied,
                          before.quarantined), (0, 32, 1, False))
        self.denied('CONTENT_PENDING', runtime.read_payload, *key, 'response')
        for history in (False, True):
            self.denied('UNAVAILABLE', runtime.read_result, *key, history=history)

        settle.assert_not_called()
        runtime = HostedModelRuntime(path, app, host=host, content=content)
        # Losing read permission can hide the return value of a committed recovery.
        with patch.object(app, 'read', side_effect=RuntimeFailure('DENIED')):
            self.denied('DENIED', runtime.recover, *key)
            self.denied('DENIED', runtime.status, *key)
            self.denied('DENIED', runtime.read_payload, *key, 'response')
            if expected.code == 'OK':
                for history in (False, True):
                    self.denied('DENIED', runtime.read_result, *key, history=history)
            settled_budget = runtime.budget()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('SELECT id, settled FROM app_calls').fetchall(), [('job', 1)])
        settle.assert_called_once()
        observation = settle.call_args.args[-1]
        self.assertEqual(observation.output_text, text if expected.code == 'OK' else None)

        status = runtime.recover(*key)
        self.assertEqual((status.code, status.usage_status), (expected.code, expected.usage))
        self.assertEqual(status.call.terminal, expected.terminal)
        self.assertEqual(status.call.usage_final, expected.terminal and expected.usage == 'known')
        self.assertEqual(status.call.observation_revision, 1)
        self.assertEqual(runtime.read_payload(*key, 'response'), raw)
        for history in (False, True):
            if expected.code == 'OK':
                self.assertEqual(runtime.read_result(*key, history=history), text)
            else:
                self.denied('UNAVAILABLE', runtime.read_result, *key, history=history)
        budget = runtime.budget()
        self.assertEqual(budget, settled_budget)
        self.assertEqual((budget.output_used, budget.output_reserved), (expected.used, expected.reserved))
        self.assertEqual(budget.execution_occupied, int(not expected.terminal))
        self.assertEqual(budget.quarantined, expected.quarantined)
        self.assertEqual(runtime.submit(request), receipt)
        self.assertEqual(runtime.run(*key), status)
        settle.assert_called_once()
        if expected.code == 'OK':
            peer = HostedModelRuntime(path, app, host=host, content=content)
            self.check_late_revocation(runtime, peer, content, profile, key, text)
        self.assertEqual(runtime.budget(), budget)
        self.assertEqual(content.writes, 3)
        self.assertEqual(len(calls), 1)
        route, wire, _ = calls[0]
        self.assertEqual(wire, runtime.read_payload(*key, 'wire'))
        payload = json.loads(wire)
        if profile == 'openai':
            self.assertEqual(route, '/v1/responses')
            self.assertEqual(payload['tools'], [])
        else:
            self.assertEqual(route, '/v1/chat/completions')
            self.assertNotIn('tools', payload)
            self.assertNotIn('functions', payload)

    def check_late_revocation(self, runtime, peer, content, profile, key, text):
        read = content.read

        def revoke_during_read(slot):
            raw = read(slot)
            if slot.role == 'response':
                peer.revoke('revoke-during-read', profile)
            return raw

        # The request passed the first check. Recheck eligibility after content I/O.
        with patch.object(content, 'read', side_effect=revoke_during_read):
            self.denied('STALE', runtime.read_result, *key)
        self.denied('STALE', runtime.read_result, *key)
        self.assertEqual(runtime.read_result(*key, history=True), text)
        # The same target under a new approval cannot reactivate the original result.
        peer.approve('new-approval', profile, account='synthetic', service_revision='fixture',
                     capability_contract=CONTRACT)
        self.denied('STALE', runtime.read_result, *key)
        self.assertEqual(runtime.read_result(*key, history=True), text)


class ContentGrantTests(ReplayStore):
    def change_read(self, runtime, allowed):
        runtime.change_application('grant' if allowed else 'withdraw', 'set-read',
            lambda tx, cmd: tx.execute('UPDATE app_state SET readable=?', (int(allowed),)))

    def test_revoked_run_stops_before_publishing_input_or_wire(self):
        runtime = self.setup_store(True)
        self.change_read(runtime, False)
        before = self.path.read_bytes()
        with patch.object(self.port, 'read', side_effect=AssertionError('external read')), \
                self.assertRaisesRegex(RuntimeFailure, 'DENIED'):
            runtime.run('example', 'job')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.port.writes, 0)
        self.assertEqual(runtime.budget().issued_calls, 0)

    def test_revocation_during_lookup_stops_new_writes_and_allows_original_retry(self):
        for hosted, operation in ((False, 'copy'), (True, 'copy'), (True, 'run')):
            for role in ('input', 'wire'):
                with self.subTest(hosted=hosted, operation=operation, role=role):
                    runtime = self.setup_store(hosted)
                    peer = self.reopen()
                    original = self.port.read
                    absent = []

                    def withdraw(key):
                        found = original(key)
                        if key.role == role and found is None:
                            absent.append(key)
                            self.change_read(peer, False)
                        return found

                    with patch.object(self.port, 'read', side_effect=withdraw), \
                            self.assertRaisesRegex(RuntimeFailure, 'DENIED'):
                        if operation == 'copy':
                            runtime.copy_payload('example', 'job', role, self.port)
                        else:
                            runtime.run('example', 'job')
                    self.assertEqual(len(absent), 1)
                    self.assertNotIn(absent[0], self.port.data)
                    self.assertEqual(self.port.writes, int(operation == 'run' and role == 'wire'))
                    self.assertEqual(runtime.budget().issued_calls, 0)
                    self.change_read(peer, True)
                    result = self.reopen().copy_payload('example', 'job', role, self.port)
                    self.assertEqual(result, absent[0])
                    self.assertEqual(self.port.data[result], runtime.read_payload('example', 'job', role))

    def test_pending_response_copy_and_settlement_keep_distinct_read_rules(self):
        runtime = self.setup_store(True)
        key = 'example', 'job'
        raw = response(text='{"tool_calls":[]}')
        put = self.port.put_if_absent

        def unavailable(slot, data):
            if slot.role == 'response':
                raise OSError('content store unavailable')
            put(slot, data)

        with patch.object(transport, 'invoke', return_value=(self.meta, raw)) as send:
            with patch.object(self.port, 'put_if_absent', side_effect=unavailable), self.assertRaises(OSError):
                runtime.run(*key)
            self.assertEqual(runtime.budget().output_reserved, 32)
            self.assertEqual(self.port.writes, 2)
            peer = self.reopen()
            read = self.port.read

            def withdraw(slot):
                value = read(slot)
                self.assertEqual(slot.role, 'response')
                self.assertIsNone(value)
                self.change_read(peer, False)
                return value

            with patch.object(self.port, 'read', side_effect=withdraw), self.assertRaisesRegex(RuntimeFailure, 'DENIED'):
                runtime.copy_payload(*key, 'response', self.port)
            self.assertEqual(self.port.writes, 2)
            self.assertEqual(runtime.budget().output_reserved, 32)
            with self.assertRaisesRegex(RuntimeFailure, 'DENIED'):
                self.reopen().recover(*key)
            self.assertEqual(self.port.writes, 3)
            self.assertEqual(runtime.budget().output_used, 2)
            self.assertEqual(runtime.budget().output_reserved, 0)
            self.change_read(peer, True)
            self.assertEqual(runtime.run(*key).code, 'OK')
            self.assertEqual(runtime.read_payload(*key, 'response'), raw)
            self.assertEqual(runtime.read_result(*key), '{"tool_calls":[]}')
            self.assertEqual(send.call_count, 1)
            self.assertEqual(self.port.writes, 3)
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute('SELECT settlements FROM app_state').fetchone(), (1,))

    def test_cancel_during_preparation_stops_new_copies_but_keeps_history(self):
        job = 'example', 'job'
        for role in ('input', 'wire'):
            for phase in ('lookup', 'stored', 'readback'):
                with self.subTest(role=role, phase=phase):
                    runtime = self.setup_store(True)
                    peer = self.reopen()
                    before = runtime.budget()
                    read, put = self.port.read, self.port.put_if_absent
                    events = []

                    def record(slot, action):
                        events.append((slot.role, action))
                        if (slot.role, action) == (role, phase):
                            peer.cancel(*job, 'stop')
                            events.append((role, 'cancelled'))

                    def lookup(slot):
                        data = read(slot)
                        record(slot, 'lookup' if data is None else 'readback')
                        return data

                    def save(slot, raw):
                        put(slot, raw)
                        record(slot, 'stored')

                    with patch.object(self.port, 'read', side_effect=lookup), \
                            patch.object(self.port, 'put_if_absent', side_effect=save), \
                            patch.object(transport, 'invoke', side_effect=AssertionError('unexpected send')) as send:
                        state = runtime.run(*job)
                        self.assertTrue(state.call.cancelled)
                        self.assertEqual(self.reopen().run(*job), state)
                        send.assert_not_called()
                    after = events[events.index((role, 'cancelled')) + 1:]
                    # A write already in progress may be read back and confirmed.
                    self.assertEqual(after, [(role, 'readback')] if phase == 'stored' else [])
                    self.assertEqual(self.port.writes, int(role == 'wire') + int(phase != 'lookup'))
                    self.assertEqual(runtime.budget(), before)
                    for part in ('input', 'wire'):
                        key = peer.copy_payload(*job, part, self.port)
                        self.assertEqual(self.port.data[key], peer.read_payload(*job, part))
                    self.assertEqual(self.port.writes, 2)
                    self.assertEqual(runtime.budget(), before)

    def test_cancel_during_response_lookup_still_accounts_once(self):
        runtime = self.setup_store(True)
        peer = self.reopen()
        job = 'example', 'job'
        read = self.port.read

        def cancel_on_response(slot):
            data = read(slot)
            if slot.role == 'response' and data is None:
                peer.cancel(*job, 'stop')
            return data

        with patch.object(self.port, 'read', side_effect=cancel_on_response), \
                patch.object(transport, 'invoke', return_value=(self.meta, response())) as send:
            state = runtime.run(*job)
            self.assertTrue(state.call.cancelled)
            self.assertTrue(state.call.terminal)
            self.assertEqual(self.reopen().run(*job), state)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.port.writes, 3)
        with self.assertRaisesRegex(RuntimeFailure, 'CANCELLED'):
            peer.read_result(*job)
        self.assertEqual(peer.read_result(*job, history=True), '{"ok":true}')
        budget = runtime.budget()
        self.assertEqual((budget.issued_calls, budget.output_used, budget.output_reserved,
                          budget.execution_occupied), (1, 2, 0, 0))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT settlements FROM app_state').fetchone(), (1,))

    def test_peer_finishing_during_lookup_stops_redundant_preparation(self):
        for role in ('input', 'wire'):
            with self.subTest(role=role):
                runtime = self.setup_store(True)
                peer = self.reopen()
                job = 'example', 'job'
                read = self.port.read
                finished, later = [], []

                def lookup(slot):
                    data = read(slot)
                    if finished:
                        later.append(slot.role)
                    elif slot.role == role and data is None:
                        # The first handle still holds the earlier absent result.
                        with patch.object(self.port, 'read', side_effect=read):
                            finished.append(peer.run(*job))
                    return data

                with patch.object(self.port, 'read', side_effect=lookup), \
                        patch.object(transport, 'invoke', return_value=(self.meta, response())) as send:
                    state = runtime.run(*job)
                    self.assertEqual(finished, [state])
                    self.assertEqual(send.call_count, 1)
                self.assertEqual(state.code, 'OK')
                self.assertNotIn('input', later)
                self.assertNotIn('wire', later)
                self.assertEqual(self.port.writes, 3)
                self.assertEqual(runtime.budget().issued_calls, 1)
                with closing(sqlite3.connect(self.path)) as db:
                    self.assertEqual(db.execute('SELECT settlements FROM app_state').fetchone(), (1,))

    def test_interrupted_peer_capture_is_settled_before_denied_status(self):
        for role in ('input', 'wire'):
            for phase in ('lookup', 'readback'):
                with self.subTest(role=role, phase=phase):
                    runtime = self.setup_store(True)
                    peer = self.reopen()
                    job = 'example', 'job'
                    read, put = self.port.read, self.port.put_if_absent
                    interrupted = []

                    def pause_response(slot, raw):
                        if slot.role == 'response':
                            raise OSError('response storage interrupted')
                        put(slot, raw)

                    def lookup(slot):
                        data = read(slot)
                        if (not interrupted and slot.role == role and
                                (data is None) == (phase == 'lookup')):
                            # While the first instance is outside its transaction,
                            # another instance dispatches and captures the response.
                            with patch.object(self.port, 'read', side_effect=read), \
                                    patch.object(self.port, 'put_if_absent', side_effect=pause_response), \
                                    self.assertRaisesRegex(OSError, 'response storage interrupted'):
                                peer.run(*job)
                            interrupted.append(slot)
                            self.change_read(peer, False)
                        return data

                    with patch.object(self.port, 'read', side_effect=lookup), \
                            patch.object(transport, 'invoke', return_value=(self.meta, response())) as send:
                        with self.assertRaisesRegex(RuntimeFailure, 'DENIED'):
                            runtime.run(*job)
                        self.assertEqual(len(interrupted), 1)
                        # Check before calling run/recover again: a second run
                        # would conceal a missed settlement in the first one.
                        budget = peer.budget()
                        self.assertEqual((budget.issued_calls, budget.output_used, budget.output_reserved,
                                          budget.execution_occupied), (1, 2, 0, 0))
                        with closing(sqlite3.connect(self.path)) as db:
                            self.assertEqual(db.execute('SELECT settlements FROM app_state').fetchone(), (1,))
                        self.assertEqual(self.port.writes, 3)
                        with self.assertRaisesRegex(RuntimeFailure, 'DENIED'):
                            peer.read_payload(*job, 'response')
                        with self.assertRaisesRegex(RuntimeFailure, 'DENIED'):
                            peer.read_result(*job, history=True)
                        self.change_read(peer, True)
                        reopened = self.reopen()
                        self.assertEqual(reopened.run(*job).code, 'OK')
                        self.assertEqual(reopened.budget(), budget)
                        self.assertEqual(reopened.read_result(*job), '{"ok":true}')
                        self.assertEqual(send.call_count, 1)
                        self.assertEqual(self.port.writes, 3)


class RecoverySnapshotTests(ReplayStore):
    def test_capture_after_empty_snapshot_must_be_confirmed_on_next_recovery(self):
        job = 'example', 'job'
        for phase in ('pending', 'confirmed', 'missing', 'different', 'settled'):
            with self.subTest(phase=phase):
                runtime = self.setup_store(True)
                peer = self.reopen()
                before = runtime.status(*job)
                guard, put = self.host.guard, self.port.put_if_absent
                arrivals, original = [], {}

                def pause_copy(slot, raw):
                    if slot.role == 'response':
                        raise OSError('response not yet saved')
                    put(slot, raw)

                @contextmanager
                def capture_after_snapshot(path):
                    with guard(path) as check:
                        yield check
                    if arrivals:
                        return
                    arrivals.append(phase)
                    # The first reader has released the coordinator. The peer
                    # can now capture a response at a later point in time.
                    if phase == 'pending':
                        with patch.object(self.port, 'put_if_absent', side_effect=pause_copy), \
                                self.assertRaisesRegex(OSError, 'response not yet saved'):
                            peer.run(*job)
                    elif phase == 'settled':
                        peer.run(*job)
                    else:
                        with patch.object(self.app, 'settle', side_effect=RuntimeFailure('PAUSE')), \
                                self.assertRaisesRegex(RuntimeFailure, 'PAUSE'):
                            peer.run(*job)
                        slot = next(k for k in self.port.data if k.role == 'response')
                        original[slot] = self.port.data[slot]
                        if phase == 'missing':
                            self.port.data.pop(slot)
                        elif phase == 'different':
                            self.port.data[slot] = b'changed'

                with patch.object(transport, 'invoke', return_value=(self.meta, response())) as send:
                    with patch.object(self.host, 'guard', side_effect=capture_after_snapshot):
                        self.assertEqual(runtime.recover(*job), before)
                    self.assertEqual(arrivals, [phase])
                    with closing(sqlite3.connect(self.path)) as db:
                        self.assertEqual(db.execute('SELECT settlements FROM app_state').fetchone(),
                                         (int(phase == 'settled'),))
                    reopened = self.reopen()
                    if phase in ('missing', 'different'):
                        with self.assertRaisesRegex(RuntimeFailure, 'INTEGRITY_FAILURE'):
                            reopened.recover(*job)
                        self.assertEqual(reopened.budget().output_reserved, 32)
                        self.assertEqual(self.port.writes, 3)
                        self.port.data.update(original)
                    self.assertEqual(reopened.recover(*job).code, 'OK')
                    self.assertEqual(reopened.run(*job).code, 'OK')
                    self.assertEqual(send.call_count, 1)
                    self.assertEqual(self.port.writes, 3)
                    budget = reopened.budget()
                    self.assertEqual((budget.issued_calls, budget.output_used, budget.output_reserved,
                                      budget.execution_occupied), (1, 2, 0, 0))
                    with closing(sqlite3.connect(self.path)) as db:
                        self.assertEqual(db.execute('SELECT settlements FROM app_state').fetchone(), (1,))

    def test_recover_checks_identity_before_reading_empty_snapshot(self):
        runtime = self.setup_store(True)
        with patch.object(self.host, 'guard', side_effect=AssertionError('unexpected transaction')):
            for job in (('', 'job'), ('example', None), ('example', 1), ('example', 'x' * 65)):
                with self.subTest(job=job), self.assertRaisesRegex(RuntimeFailure, 'INVALID_INPUT'):
                    runtime.recover(*job)
