"""Opt-in loopback wait limits; no provider or real model."""
from io import BytesIO
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from infra_model_runtime import Generation, HostedModelRuntime, ModelRuntime, RuntimeFailure
from infra_model_runtime import model, transport
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response
from test_r2_http import server


class LocalTimeoutTests(unittest.TestCase):
    def config(self, url, seconds):
        cfg = configuration()
        cfg['active_profile'] = 'local'
        cfg['profiles']['local'].update(base_url=url, timeout_seconds=seconds)
        return encoded(cfg)

    def test_both_validators_and_all_profiles(self):
        for validate in (ModelRuntime.validate_configuration, HostedModelRuntime.validate_configuration):
            for url, limit in [('http://127.0.0.1:8080/v1', 900), ('http://127.1.2.3', 900),
                               ('https://[::1]/v1', 900), ('http://LOCALHOST', 900),
                               ('https://localhost.example', 120), ('https://example.org/localhost', 120),
                               ('https://192.168.0.4:8443/v1', 120), ('https://127.0.0.1.example', 120)]:
                with self.subTest(url=url, validator=validate):
                    for seconds in (1, 120, limit):
                        raw = self.config(url, seconds)
                        self.assertEqual(validate(raw), raw)
                    for bad in (0, True, '121', limit+1):
                        with self.assertRaises(RuntimeFailure) as err:
                            validate(self.config(url, bad))
                        self.assertEqual(err.exception.code, 'INVALID_INPUT')
            cfg = json.loads(self.config('http://localhost', 900))
            cfg['profiles']['openai'].update(base_url='https://example.org', timeout_seconds=121)
            with self.assertRaises(RuntimeFailure):
                validate(encoded(cfg))

    def test_shorter_deadline_wins_and_reopen_never_resends(self):
        for wait, ttl, known in [(900, 1200, True), (900, 45, True), (121, 900, False)]:
            with self.subTest(wait=wait, ttl=ttl), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'runtime.sqlite'
                rt = ModelRuntime.create(path, self.config('http://127.0.0.1:8080/v1', wait))
                rt.approve('ok', 'local', account='test', service_revision='1', capability_contract=CONTRACT)
                request = Generation('trial', 'one', 'answer', 'text', ('local',), 64,
                                     time.time_ns()//1000000 + ttl*1000)
                original = rt.submit(request)
                result = ((dict(status=200, complete=True, sent='response_received'), response('openai_chat'))
                          if known else (dict(status=None, complete=False, sent='maybe_sent'), b''))
                with patch.object(transport, 'invoke', return_value=result) as sender:
                    status = ModelRuntime(path).run('trial', 'one')
                    remaining = sender.call_args.args[0]['timeout_seconds']
                    self.assertTrue(min(wait, ttl)-10 < remaining <= min(wait, ttl), remaining)
                    self.assertEqual(status.call.terminal, known)
                    resumed = ModelRuntime(path)
                    self.assertEqual(resumed.submit(request), original)
                    self.assertEqual(resumed.recover('trial', 'one'), status)
                    self.assertEqual(resumed.run('trial', 'one'), status)
                    self.assertEqual(resumed.budget().issued_calls, 1)
                    self.assertEqual(resumed.budget().output_reserved, 0 if known else 64)
                    sender.assert_called_once()

    def pending(self, path, url='http://127.0.0.1:8080/v1', *, ttl=2000):
        rt = ModelRuntime.create(path, self.config(url, 900))
        rt.approve('ok', 'local', account='test', service_revision='1', capability_contract=CONTRACT)
        start = time.time_ns() // 1_000_000
        rt.submit(Generation('trial', 'one', 'answer', 'text', ('local',), 64, start + ttl))
        return rt, start

    def check_not_sent(self, path, status):
        self.assertEqual(status.send_state, 'not_sent')
        self.assertTrue(status.call.terminal)
        reopened = ModelRuntime(path)
        with patch.object(transport, 'invoke') as send:
            self.assertEqual(reopened.run('trial', 'one'), status)
            send.assert_not_called()
        b = reopened.budget()
        self.assertEqual((b.issued_calls, b.input_bytes, b.output_reserved,
                          b.output_used, b.execution_occupied), (1, 0, 0, 0, 0))

    def test_clock_regression_during_issue_never_grants_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'db'
            rt, start = self.pending(path)
            with patch.object(model, 'time') as clock, patch.object(transport, 'invoke') as send:
                clock.time_ns.side_effect = [start*1_000_000, (start-200)*1_000_000, (start-200)*1_000_000]
                clock.monotonic.return_value = 10
                send.return_value = (dict(status=200, complete=True, sent='response_received'), response('openai_chat'))
                with self.assertRaises(RuntimeFailure) as raised:
                    rt.run('trial', 'one')
                self.assertEqual(raised.exception.code, 'CLOCK_ERROR')
                send.assert_not_called()
            self.assertEqual(ModelRuntime(path).budget().issued_calls, 0)

    def test_short_task_uses_elapsed_time_even_if_wall_clock_lags(self):
        for preflight, elapsed in ((0, 1.25), (0, 2), (0, 3), (1, 1.25), (1, 2)):
            with self.subTest(preflight=preflight, elapsed=elapsed), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'db'
                rt, start = self.pending(path)
                # Split elapsed time across preflight and commit. Measuring
                # only from issue would credit the preflight time back.
                prepare = rt._prepare_run

                def prepare_run(*args):
                    result = prepare(*args)
                    clock.monotonic.return_value += preflight
                    return result

                def pause(stage):
                    if stage == 'after_dispatch':
                        clock.monotonic.return_value = 10 + elapsed
                        clock.time_ns.return_value = (start + 100)*1_000_000

                with patch.object(model, 'time') as clock, patch.object(transport, 'time', clock), \
                     patch.object(rt, '_prepare_run', side_effect=prepare_run), \
                     patch.object(rt._store, '_checkpoint', side_effect=pause), patch.object(transport, 'invoke') as send:
                    clock.monotonic.return_value = 10
                    clock.time_ns.return_value = start*1_000_000
                    send.return_value = (dict(status=200, complete=True, sent='response_received'), response('openai_chat'))
                    status = rt.run('trial', 'one')
                if elapsed < 2:
                    send.assert_called_once()
                    self.assertEqual(send.call_args.args[0]['timeout_seconds'], 2-elapsed)
                else:
                    send.assert_not_called()
                    self.check_not_sent(path, status)

    def test_expired_worker_is_reaped_without_receiving_input(self):
        with tempfile.TemporaryDirectory() as tmp, server() as (url, calls):
            path = Path(tmp) / 'db'
            rt, start = self.pending(path, url)
            spawn = subprocess.Popen
            children = []
            def delayed(*args, **kwargs):
                child = spawn(*args, **kwargs)
                children.append(child)
                # Advance only the parent clock, with the real worker alive.
                clock.monotonic.return_value += 3
                return child

            with patch.object(model, 'time') as clock, patch.object(transport, 'time', clock), \
                 patch.object(transport.subprocess, 'Popen', side_effect=delayed):
                clock.monotonic.return_value = time.monotonic()
                clock.time_ns.return_value = start*1_000_000
                status = rt.run('trial', 'one')
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].poll())
            self.assertEqual(calls, [])
            self.check_not_sent(path, status)

    def test_worker_rechecks_before_post_and_keeps_response_after_post(self):
        for event in ('expired', 'wall_expired', 'rollback', 'after_post'):
            with self.subTest(event=event), server() as (url, calls):
                payload = encoded(dict(url=url+'/chat/completions', wire='e30=', secret=None,
                                       timeout=900, deadline=dict(end=12.0, last_ms=1000, end_ms=3000)))
                connection = transport.http.client.HTTPConnection
                connect, request = connection.connect, connection.request

                def connected(conn):
                    connect(conn)
                    if event == 'expired':
                        clock.monotonic.return_value = 12
                    elif event == 'wall_expired':
                        clock.time_ns.return_value = 3_000_000_000
                    elif event == 'rollback':
                        clock.time_ns.return_value = 999_000_000

                def post(conn, *args, **kwargs):
                    request(conn, *args, **kwargs)
                    if event == 'after_post':
                        clock.time_ns.return_value = 999_000_000

                with patch.object(transport, 'sys') as streams, patch.object(transport, 'time') as clock, \
                     patch.object(connection, 'connect', connected), patch.object(connection, 'request', post):
                    clock.monotonic.return_value = 10
                    clock.time_ns.return_value = 1_000_000_000
                    streams.stdin.buffer = BytesIO(payload)
                    streams.stdout.buffer = BytesIO()
                    transport._child()
                    header, body = streams.stdout.buffer.getvalue().split(b'\n', 1)
                if event == 'after_post':
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(json.loads(header), dict(sent='response_received', complete=True, status=200))
                    self.assertEqual(body, response('openai_chat'))
                else:
                    self.assertEqual(calls, [])
                    self.assertEqual(json.loads(header), dict(sent='not_sent', complete=False, status=None))
                    self.assertEqual(body, b'')
