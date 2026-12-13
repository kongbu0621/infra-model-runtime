"""Loopback HTTP through R3 confirmation, accounting and business reads."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from typing import NamedTuple
from unittest.mock import patch

from infra_model_runtime import Generation, HostedModelRuntime, RuntimeFailure
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response
from test_r2_http import server
from test_r3_hosted import App, Content, Host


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
