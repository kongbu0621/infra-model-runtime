"""An interpreter setting must not change a saved model response or its accounting."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import infra_model_runtime
from infra_model_runtime import Generation, HostedModelRuntime, ModelRuntime, RuntimeFailure, protocol, transport
from infra_model_runtime._boundary import encoded
from infra_model_runtime.contracts import encode, fingerprint
from r2_fixtures import CONTRACT, configuration, response
from test_r2_control_recovery import AccountingApp
from test_r3_hosted import Content, Host


def snapshot(runtime):
    states = [runtime.run('example', key) for key in ('allowed', 'too_long', 'usage')]
    budget = runtime.budget()
    return dict(codes=[s.code for s in states], usage=[s.usage_status for s in states],
                result=runtime.read_result('example', 'allowed'),
                budget=[budget.issued_calls, budget.output_used, budget.output_reserved,
                        budget.execution_occupied, budget.quarantined])


def replay(path):
    with patch.object(transport, 'invoke', side_effect=AssertionError('unexpected send')) as send:
        value = snapshot(ModelRuntime(path))
        send.assert_not_called()
    print(json.dumps([sys.get_int_max_str_digits(), value]))


class IntegerReplayTests(unittest.TestCase):
    def test_exact_signed_decimal_limits_in_envelope_and_object(self):
        for sign in ('', '-'):
            for size in (640, 641, 1280, 4300, 4301):
                token = (sign + '1' + '0' * (size - 2) + '7').encode()
                with self.subTest(sign=sign, size=size):
                    if size <= 4300:
                        parsed = protocol.json_value(token)
                        self.assertIs(type(parsed), int)
                        self.assertEqual(parsed, (-1 if sign else 1) * (10**(size - 1) + 7))
                    else:
                        with self.assertRaises(ValueError):
                            protocol.json_value(token)
                    for adapter in ('openai_chat', 'openai_responses'):
                        body = response(adapter, extra='TOKEN').replace(b'"TOKEN"', token)
                        outer = protocol.interpret(adapter, 200, body, True)
                        text = '{"tool_calls":[],"n":' + token.decode() + '}'
                        inner = protocol.interpret(adapter, 200, response(adapter, text=text), True)
                        self.assertEqual(outer['code'], 'OK' if size <= 4300 else 'OUTCOME_UNKNOWN')
                        self.assertEqual(inner['code'], 'OK' if size <= 4300 else 'OUTPUT_INVALID')
                        self.assertEqual(inner['usage']['output_tokens'], 2)

    def test_reopen_under_stricter_and_looser_integer_limits(self):
        # Bind the child to the source or wheel actually under test.
        root = str(Path(infra_model_runtime.__file__).resolve().parents[1])
        tests = str(Path(__file__).resolve().parent)
        child = ('import sys; sys.path[:0] = sys.argv[1:3]; '
                 'from test_r2_json_replay import replay; replay(sys.argv[3])')
        for profile in ('openai', 'local'):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'runtime.db'
                cfg = configuration()
                cfg['active_profile'] = profile
                adapter = cfg['profiles'][profile]['adapter']
                runtime = ModelRuntime.create(path, encoded(cfg))
                runtime.approve('approval', profile, account='synthetic', service_revision='fixture',
                                capability_contract=CONTRACT)
                allowed = '{"tool_calls":[],"n":' + '9' * 641 + '}'
                too_long = '{"n":-' + '9' * 4301 + '}'
                usage = json.loads(response(adapter))['usage']
                usage['total_tokens'] = 'TOKEN'
                invalid_usage = response(adapter, usage=usage).replace(b'"TOKEN"', b'9' * 4300)
                meta = dict(status=200, complete=True, sent='response_received')
                bodies = [response(adapter, text=allowed), response(adapter, text=too_long), invalid_usage]
                for key in ('allowed', 'too_long', 'usage'):
                    runtime.submit(Generation('example', key, 'answer', 'source', (profile,), 32,
                                              time.time_ns() // 1000000 + 60000))
                with patch.object(transport, 'invoke', side_effect=[(meta, raw) for raw in bodies]) as send:
                    value = snapshot(runtime)
                    self.assertEqual(send.call_count, 3)
                self.assertEqual(value, dict(codes=['OK', 'OUTPUT_INVALID', 'USAGE_CONTRACT_VIOLATION'],
                                             usage=['known', 'known', 'invalid'], result=allowed,
                                             budget=[3, 6, 30, 0, True]))
                for limit in (640, 10000):
                    with self.subTest(limit=limit):
                        data = subprocess.check_output(
                            [sys.executable, '-IB', '-X', f'int_max_str_digits={limit}', '-c', child,
                             root, tests, str(path)], cwd=tmp, timeout=15)
                        self.assertEqual(json.loads(data), [limit, value])


class ReplayStore(unittest.TestCase):
    meta = dict(status=200, complete=True, sent='response_received')

    def setup_store(self, hosted):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'runtime.db'
        self.host = Host()
        self.port = Content(self.host)
        self.app = AccountingApp()
        self.kw = {}
        self.kind = ModelRuntime
        if hosted:
            with closing(sqlite3.connect(self.path)) as db:
                db.execute('CREATE TABLE materials (text TEXT)')
            self.path.chmod(0o600)
            self.kw = dict(host=self.host, content=self.port)
            self.kind = HostedModelRuntime
            runtime = self.kind.attach(self.path, encoded(configuration()), self.app, **self.kw)
        else:
            runtime = self.kind.create(self.path, encoded(configuration()), self.app)
        runtime.approve('approval', 'openai', account='synthetic', service_revision='fixture',
                        capability_contract=CONTRACT)
        self.job = Generation('example', 'job', 'answer', 'source', ('openai',), 32,
                              time.time_ns() // 1000000 + 60000)
        runtime.submit(self.job)
        return runtime

    def reopen(self, limits=None):
        return self.kind(self.path, self.app, legacy_integer_limits=limits, **self.kw)


class LegacyIntegerReplayTests(ReplayStore):
    def test_original_response_only_and_no_repeat_settlement(self):
        for hosted in (False, True):
            for limit, size, old, new in ((640, 641, 'OUTPUT_INVALID', 'OK'),
                                         (10000, 4301, 'OK', 'OUTPUT_INVALID')):
                with self.subTest(hosted=hosted, limit=limit):
                    runtime = self.setup_store(hosted)
                    text = '{"n":-' + '9' * size + '}'
                    raw = response(text=text)
                    # Simulate a store written before the fixed 4300-digit rule.
                    with patch.object(protocol, 'MAX_INTEGER_DIGITS', limit), \
                            patch.object(transport, 'invoke', return_value=(self.meta, raw)):
                        state = runtime.run('example', 'job')
                        key = runtime.copy_payload('example', 'job', 'response', self.port)
                        budget = runtime.budget()
                    self.assertEqual(state.code, old)
                    before = self.path.read_bytes()
                    for wrong in (None, {key: 4300}, {replace(key, store_id='other'): limit},
                                  {replace(key, request_id='other'): limit}, {replace(key, length=1): limit},
                                  {replace(key, sha256='0' * 64): limit}):
                        with self.assertRaisesRegex(RuntimeFailure, 'INTEGRITY_FAILURE'):
                            self.reopen(wrong)
                    self.assertEqual(self.path.read_bytes(), before)
                    limits = {key: limit}
                    recovered = self.reopen(limits)
                    limits.clear()
                    with patch.object(transport, 'invoke', side_effect=AssertionError('resent')) as send:
                        self.assertEqual(recovered.recover('example', 'job'), state)
                        self.assertEqual(recovered.run('example', 'job'), state)
                        self.assertEqual(recovered.budget(), budget)
                        self.assertEqual(recovered.read_payload('example', 'job', 'response'), raw)
                        if old == 'OK':
                            self.assertEqual(recovered.read_result('example', 'job'), text)
                        else:
                            with self.assertRaisesRegex(RuntimeFailure, 'UNAVAILABLE'):
                                recovered.read_result('example', 'job', history=True)
                        send.assert_not_called()
                    with closing(sqlite3.connect(self.path)) as db:
                        self.assertEqual(db.execute('SELECT settlements FROM app_state').fetchone(), (1,))
                    recovered.submit(replace(self.job, request_id='next'))
                    with patch.object(transport, 'invoke', return_value=(self.meta, raw)):
                        self.assertEqual(recovered.run('example', 'next').code, new)
                    self.assertEqual(self.reopen({key: limit}).status('example', 'job'), state)

    def test_no_override_for_first_settlement_or_invalid_binding(self):
        runtime = self.setup_store(False)
        raw = response(extra='TOKEN').replace(b'"TOKEN"', b'9' * 641)
        def stop(phase):
            if phase == 'after_capture':
                raise KeyboardInterrupt
        with patch.object(runtime._store, '_checkpoint', side_effect=stop), \
                patch.object(transport, 'invoke', return_value=(self.meta, raw)), self.assertRaises(KeyboardInterrupt):
            runtime.run('example', 'job')
        key = runtime.copy_payload('example', 'job', 'response', self.port)
        for invalid in ([], {key: False}, {key: 639}, {key: -1}, {key: 2**31}, {key: 640.0},
                        {replace(key, length=True): 640}, {replace(key, role='wire'): 640},
                        {replace(key, version='other'): 640}, {key: 640, replace(key, length=1): 640}):
            with self.assertRaisesRegex(RuntimeFailure, 'INVALID_INPUT'):
                self.reopen(invalid)
        with self.assertRaisesRegex(RuntimeFailure, 'INTEGRITY_FAILURE'):
            self.reopen({key: 640})
        with patch.object(transport, 'invoke', side_effect=AssertionError('resent')):
            self.assertEqual(self.reopen().recover('example', 'job').code, 'OK')

    def test_legacy_key_cannot_authorize_an_approval_from_a_later_revision(self):
        for hosted in (False, True):
            with self.subTest(hosted=hosted):
                runtime = self.setup_store(hosted)
                text = '{"tool_calls":[],"n":' + '9' * 4301 + '}'
                with patch.object(protocol, 'MAX_INTEGER_DIGITS', 10000), \
                        patch.object(transport, 'invoke', return_value=(self.meta, response(text=text))):
                    self.assertEqual(runtime.run('example', 'job').code, 'OK')
                    key = runtime.copy_payload('example', 'job', 'response', self.port)
                runtime = self.reopen({key: 10000})
                runtime.revoke('withdraw', 'openai')
                runtime.configure('cfg2', 1, encoded(configuration()))
                runtime.approve('replacement', 'openai', account='synthetic', service_revision='fixture',
                                capability_contract=CONTRACT)
                if hosted:
                    with self.assertRaisesRegex(RuntimeFailure, 'STALE'):
                        runtime.read_result('example', 'job')
                self.assertEqual(runtime.read_result('example', 'job', history=True), text)
                # A writer saved the wrong approval pointer with a matching checksum.
                with closing(sqlite3.connect(self.path)) as db, db:
                    job = json.loads(db.execute('SELECT body FROM rt_model_jobs').fetchone()[0])
                    job['approval_id'] = 'replacement'
                    db.execute('UPDATE rt_model_jobs SET body=?,digest=?', (encode(job), fingerprint(job)))
                before = self.path.read_bytes()
                with patch.object(self.port, 'read', side_effect=AssertionError('external read')), \
                        patch.object(transport, 'invoke', side_effect=AssertionError('resent')):
                    with self.assertRaisesRegex(RuntimeFailure, 'INTEGRITY_FAILURE'):
                        self.reopen({key: 10000})
                    with self.assertRaisesRegex(RuntimeFailure, 'INTEGRITY_FAILURE'):
                        runtime.read_result('example', 'job')
                    with self.assertRaisesRegex(RuntimeFailure, 'INTEGRITY_FAILURE'):
                        runtime.recover('example', 'job')
                self.assertEqual(self.path.read_bytes(), before)
