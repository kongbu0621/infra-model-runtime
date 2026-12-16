"""Opt-in loopback wait limits; no provider or real model."""
from io import BytesIO
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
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
                clock.monotonic_ns.return_value = 10_000_000_000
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
                    clock.monotonic_ns.return_value += preflight * 1_000_000_000
                    return result

                def pause(stage):
                    if stage == 'after_dispatch':
                        clock.monotonic_ns.return_value = int((10 + elapsed) * 1_000_000_000)
                        clock.time_ns.return_value = (start + 100)*1_000_000

                with patch.object(model, 'time') as clock, patch.object(transport, 'time', clock), \
                     patch.object(rt, '_prepare_run', side_effect=prepare_run), \
                     patch.object(rt._store, '_checkpoint', side_effect=pause), patch.object(transport, 'invoke') as send:
                    clock.monotonic_ns.return_value = 10_000_000_000
                    clock.time_ns.return_value = start*1_000_000
                    send.return_value = (dict(status=200, complete=True, sent='response_received'), response('openai_chat'))
                    status = rt.run('trial', 'one')
                if elapsed < 2:
                    send.assert_called_once()
                    self.assertEqual(send.call_args.args[0]['timeout_seconds'], 2-elapsed)
                else:
                    send.assert_not_called()
                    self.check_not_sent(path, status)

    def test_pause_between_clock_reads_counts_elapsed_time_once(self):
        for site in ('entry', 'approved', 'before_dispatch_commit', 'after_dispatch'):
            for pauses in ((1250,), (750, 750), (500, 500, 500), (499, 500, 1000), (400,) * 4, (125,) * 15):
                with self.subTest(site=site, pauses=pauses), tempfile.TemporaryDirectory() as tmp:
                    self._check_sampling_pauses(Path(tmp) / 'db', site, pauses)

    def _check_sampling_pauses(self, path, site, pauses):
        rt, start = self.pending(path)
        elapsed = 0
        pending = iter(pauses if site == 'entry' else ())

        def checkpoint(stage):
            nonlocal pending
            if stage == site:
                pending = iter(pauses)

        approval = rt._approval

        def approve(*args):
            result = approval(*args)
            checkpoint('approved')
            return result

        def wall():
            nonlocal elapsed
            elapsed += next(pending, 0)
            return (start + elapsed) * 1_000_000

        clock = SimpleNamespace(time_ns=wall, monotonic_ns=lambda: (10000 + elapsed) * 1_000_000)
        reply = dict(status=200, complete=True, sent='response_received'), response('openai_chat')
        with patch.object(model, 'time', clock), patch.object(transport, 'time', clock), \
             patch.object(rt, '_approval', side_effect=approve), \
             patch.object(rt._store, '_checkpoint', side_effect=checkpoint), \
             patch.object(transport, 'invoke', return_value=reply) as send:
            status = rt.run('trial', 'one')
            self.assertEqual(status.call.outcome, 'ok')
            self.assertEqual(elapsed, sum(pauses))
            self.assertEqual(send.call_args.args[0]['timeout_seconds'], (2000 - sum(pauses)) / 1000)
            self.assertEqual(ModelRuntime(path).run('trial', 'one'), status)
            send.assert_called_once()

    def test_clock_refresh_cannot_hide_rollback_or_extend_existing_window(self):
        for gap_ns, first, refreshed, expected in (
            (1_000_000, 1001, 1001, 1.999),
            (1_250_000_000, 999, 2250, None),
            (1_250_000_000, 2250, 2249, None),
            (1_250_000_000, 2250, 3000, 0),
            (1_250_000_000, 1100, 1100, 0.75),
            (1_250_000_000, 2250, 2750, 0.25),
        ):
            with self.subTest(first=first, refreshed=refreshed), patch.object(transport, 'time') as clock:
                deadline = transport.Deadline(12_000_000_000, 1000, 3000)
                after = 10_000_000_000 + gap_ns
                clock.monotonic_ns.side_effect = [10_000_000_000, after, after, after]
                clock.time_ns.side_effect = [first * 1_000_000, refreshed * 1_000_000]
                self.assertEqual(deadline.sample(), expected)
                self.assertLessEqual(deadline.end_ns, 12_000_000_000)

    def test_slow_samples_preserve_the_tightest_deadline_and_detect_late_rollback(self):
        # Three 500 ms gaps. The task expires at wall 3000 ms, and the
        # original monotonic budget ends 500 ms after the last sample.
        for walls, expected in (
            ((1500, 2000, 2500), 0.5),
            ((1750, 2000, 2500), 0.25),  # first reading tightens the cap
            ((1500, 2250, 2500), 0.25),  # second reading tightens the cap
            ((1500, 2000, 2999), 0.001),
            ((1500, 2000, 3000), 0),
            ((1500, 2000, 3001), -0.001),
            ((1500, 2000, 1999), None),
            ((1000, 1000, 1000), 0.5),
        ):
            with self.subTest(walls=walls), patch.object(transport, 'time') as clock:
                deadline = transport.Deadline(12_000_000_000, 1000, 3000)
                clock.time_ns.side_effect = [wall * 1_000_000 for wall in (*walls, walls[-1])]
                clock.monotonic_ns.side_effect = [ms * 1_000_000 for ms in (10000, 10500, 11000, 11500, 11500, 11500)]
                self.assertEqual(deadline.sample(), expected)
                self.assertLessEqual(deadline.end_ns, 12_000_000_000)
                self.assertEqual(clock.time_ns.call_count, 3 if expected is None or expected <= 0 else 4)
                if expected is not None:
                    self.assertEqual(deadline.last_ms, walls[-1])

    def test_continuous_stalls_stop_at_the_original_limit(self):
        # Even if the wall clock freezes, a delayed read uses at least
        # one millisecond. A forward step can end the wait sooner.
        for advance, limit, reads in ((0, 2000, 5), (0, 1200, 3), (600, 2000, 4)):
            with self.subTest(advance=advance, limit=limit):
                elapsed = 0

                def wall():
                    nonlocal elapsed
                    elapsed += 400
                    self.assertLessEqual(elapsed, reads * 400)
                    return (1000 + (elapsed + advance if advance else 0)) * 1_000_000

                clock = SimpleNamespace(time_ns=wall, monotonic_ns=lambda: (10000 + elapsed) * 1_000_000)
                deadline = transport.Deadline((10000 + limit) * 1_000_000, 1000, 3000)
                with patch.object(transport, 'time', clock):
                    self.assertLessEqual(deadline.sample(), 0)
                self.assertEqual(elapsed, reads * 400)
                self.assertLessEqual(deadline.end_ns, (10000 + limit) * 1_000_000)

    def test_wall_jump_and_pauses_on_either_side_of_the_read(self):
        # After a forward jump, pausing after each read leaves every wall
        # value stale. Pausing before each read includes the same time in
        # both clocks. The result must agree for both schedules.
        for before in (False, True):
            for jump in (0, 499, 500, 501):
                with self.subTest(before=before, jump=jump):
                    elapsed = 0

                    def wall():
                        nonlocal elapsed
                        if before:
                            elapsed = min(1500, elapsed + 500)
                        value = 1000 + jump + elapsed
                        if not before:
                            elapsed = min(1500, elapsed + 500)
                        return value * 1_000_000

                    clock = SimpleNamespace(time_ns=wall, monotonic_ns=lambda: (10000 + elapsed) * 1_000_000)
                    deadline = transport.Deadline(12_000_000_000, 1000, 3000)
                    with patch.object(transport, 'time', clock):
                        left = deadline.sample()
                    self.assertEqual(left, (2000 - jump - elapsed) / 1000)
                    self.assertEqual(deadline.last_ms, 1000 + jump + elapsed)

    def test_configured_wait_expires_before_issue_without_spending_the_only_call(self):
        for limit in (1, 120, 900):
            for offset in (-0.25, 0, 0.25):
                with self.subTest(limit=limit, offset=offset), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'db'
                    cfg = json.loads(self.config('http://localhost', limit))
                    cfg['policy']['max_calls'] = 1
                    rt = ModelRuntime.create(path, encoded(cfg))
                    rt.approve('ok', 'local', account='test', service_revision='1', capability_contract=CONTRACT)
                    start = time.time_ns() // 1_000_000
                    req = Generation('trial', 'one', 'answer', 'text', ('local',), 64, start + 1_200_000)
                    receipt = rt.submit(req)
                    before = rt.budget()
                    approval = rt._approval

                    def delayed(*args):
                        # Time spent acquiring the transaction and validating
                        # its snapshot, before the one-shot issue decision.
                        clock.monotonic_ns.return_value += int((limit + offset) * 1_000_000_000)
                        return approval(*args)

                    reply = dict(status=200, complete=True, sent='response_received'), response('openai_chat')
                    with patch.object(transport, 'invoke', return_value=reply) as send:
                        with patch.object(model, 'time') as clock, patch.object(transport, 'time', clock), \
                             patch.object(rt, '_approval', side_effect=delayed):
                            clock.time_ns.return_value = start * 1_000_000
                            clock.monotonic_ns.return_value = 10_000_000_000
                            if offset < 0:
                                self.assertEqual(rt.run('trial', 'one').call.outcome, 'ok')
                                self.assertEqual(send.call_args.args[0]['timeout_seconds'], -offset)
                            else:
                                with self.assertRaises(RuntimeFailure) as ex:
                                    rt.run('trial', 'one')
                                self.assertEqual((ex.exception.code, ex.exception.commit_state),
                                                 ('EXPIRED', 'not_committed'))
                                send.assert_not_called()
                        reopened = ModelRuntime(path)
                        self.assertEqual(reopened.submit(req), receipt)
                        if offset >= 0:
                            self.assertEqual(reopened.budget(), before)
                            self.assertFalse(reopened.status('trial', 'one').call.issued)
                        self.assertEqual(reopened.run('trial', 'one').call.outcome, 'ok')
                        send.assert_called_once()
                        self.assertEqual(reopened.budget().issued_calls, 1)

    def test_last_commit_check_distinguishes_clock_expiry_and_committed_issue(self):
        # Use the last checkpoint after the store audit. Simulate the same
        # delay on the other side of COMMIT to protect the accounting boundary.
        for stage, elapsed, wall_ms, error in (
            ('before_commit', 2, 0, 'EXPIRED'),
            ('before_commit', 0, 2000, 'EXPIRED'),
            ('before_commit', 0, -1, 'CLOCK_ERROR'),
            ('before_commit', 1.75, 100, None),
            ('after_commit', 2, 0, None),
        ):
            with self.subTest(stage=stage, elapsed=elapsed, wall_ms=wall_ms), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'db'
                rt, start = self.pending(path)
                before = rt.budget()
                armed = False

                def advance(site):
                    nonlocal armed
                    if site == 'before_dispatch_commit':
                        armed = True
                    if armed and site == stage:
                        armed = False
                        clock.monotonic_ns.return_value += int(elapsed * 1_000_000_000)
                        clock.time_ns.return_value += wall_ms * 1_000_000

                reply = dict(status=200, complete=True, sent='response_received'), response('openai_chat')
                with patch.object(transport, 'invoke', return_value=reply) as send:
                    with patch.object(model, 'time') as clock, patch.object(transport, 'time', clock), \
                         patch.object(rt._store, '_checkpoint', side_effect=advance):
                        clock.monotonic_ns.return_value = 10_000_000_000
                        clock.time_ns.return_value = start * 1_000_000
                        if error:
                            with self.assertRaises(RuntimeFailure) as caught:
                                rt.run('trial', 'one')
                            failure = caught.exception
                            self.assertEqual((failure.code, failure.commit_state, failure.identity),
                                             (error, 'not_committed', ('issue', 'trial', 'one')))
                        else:
                            state = rt.run('trial', 'one')
                    if stage == 'after_commit':
                        send.assert_not_called()
                        self.check_not_sent(path, state)
                        continue
                    reopened = ModelRuntime(path)
                    if error:
                        self.assertEqual(reopened.budget(), before)
                        self.assertFalse(reopened.recover('trial', 'one').call.issued)
                        # Even an unused permit cannot extend the task's absolute deadline.
                        with patch.object(time, 'time_ns', return_value=(start + 2000) * 1_000_000):
                            with self.assertRaises(RuntimeFailure) as expired:
                                reopened.run('trial', 'one')
                        self.assertEqual(expired.exception.code, 'EXPIRED')
                        self.assertEqual(reopened.budget(), before)
                        send.assert_not_called()
                    else:
                        self.assertEqual(send.call_args.args[0]['timeout_seconds'], 0.25)
                        self.assertEqual(reopened.run('trial', 'one').call.outcome, 'ok')
                        send.assert_called_once()

    def test_exact_task_deadline_with_fractional_start_and_lagging_wall(self):
        # Fractional starts can round up an end computed by adding float
        # seconds. Even a tiny positive remainder would spend the only permit.
        for start_ms, ttl in ((100_000_001, 100), (16_777_216_002, 899_999)):
            for offset_ns in (-1, 0, 1):
                with self.subTest(start=start_ms, ttl=ttl, offset=offset_ns), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'db'
                    rt, start = self.pending(path, ttl=ttl)
                    before = rt.budget()
                    current = start_ms * 1_000_000
                    wall = start
                    clock = SimpleNamespace(monotonic_ns=lambda: current,
                                            monotonic=lambda: current / 1_000_000_000,
                                            time_ns=lambda: wall * 1_000_000)

                    def advance(stage):
                        nonlocal current, wall
                        if stage == 'before_dispatch_commit':
                            current += ttl * 1_000_000 + offset_ns
                            wall += ttl - 1
                        elif stage == 'after_dispatch':
                            current += 1_000_000
                            wall += 1

                    with patch.object(model, 'time', clock), patch.object(transport, 'time', clock), \
                         patch.object(rt._store, '_checkpoint', side_effect=advance), \
                         patch.object(transport, 'invoke') as send:
                        if offset_ns < 0:
                            status = rt.run('trial', 'one')
                        else:
                            with self.assertRaises(RuntimeFailure) as error:
                                rt.run('trial', 'one')
                            self.assertEqual((error.exception.code, error.exception.commit_state),
                                             ('EXPIRED', 'not_committed'))
                        send.assert_not_called()
                    if offset_ns < 0:
                        self.check_not_sent(path, status)
                    else:
                        reopened = ModelRuntime(path)
                        self.assertEqual(reopened.budget(), before)
                        self.assertFalse(reopened.recover('trial', 'one').call.issued)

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
                clock.monotonic_ns.return_value += 3_000_000_000
                return child

            with patch.object(model, 'time') as clock, patch.object(transport, 'time', clock), \
                 patch.object(transport.subprocess, 'Popen', side_effect=delayed):
                clock.monotonic_ns.return_value = time.monotonic_ns()
                clock.time_ns.return_value = start*1_000_000
                status = rt.run('trial', 'one')
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].poll())
            self.assertEqual(calls, [])
            self.check_not_sent(path, status)

    def test_worker_rechecks_before_post_and_keeps_response_after_post(self):
        for event in ('expired', 'wall_expired', 'rollback', 'paused_ok', 'paused_expiry', 'paused_rollback', 'after_post'):
            with self.subTest(event=event), server() as (url, calls):
                limits = encoded(dict(end_ns=12_000_000_000, last_ms=1000, end_ms=3000))
                request_data = encoded(dict(url=url+'/chat/completions', wire='e30=', secret=None))
                payload = limits + b'\n' + request_data
                connection = transport.http.client.HTTPConnection
                connect, request = connection.connect, connection.request

                def connected(conn):
                    connect(conn)
                    if event == 'expired':
                        clock.monotonic_ns.return_value = 12_000_000_000
                    elif event == 'wall_expired':
                        clock.time_ns.return_value = 3_000_000_000
                    elif event == 'rollback':
                        clock.time_ns.return_value = 999_000_000
                    elif event.startswith('paused_'):
                        # Pause after three wall reads just before POST.
                        # The last reading is current, expired or regressed.
                        elapsed = 0

                        def wall():
                            nonlocal elapsed
                            value = (1000 if event == 'paused_ok' else 1500) + elapsed
                            if elapsed < 1500:
                                clock.monotonic_ns.return_value += 500_000_000
                                elapsed += 500
                            elif event == 'paused_rollback':
                                value = 2499
                            return value * 1_000_000

                        clock.time_ns.side_effect = wall

                def post(conn, *args, **kwargs):
                    request(conn, *args, **kwargs)
                    if event == 'after_post':
                        clock.time_ns.return_value = 999_000_000

                with patch.object(transport, 'sys') as streams, patch.object(transport, 'time') as clock, \
                     patch.object(connection, 'connect', connected), patch.object(connection, 'request', post):
                    clock.monotonic_ns.return_value = 10_000_000_000
                    clock.time_ns.return_value = 1_000_000_000
                    streams.stdin.buffer = BytesIO(payload)
                    streams.stdout.buffer = BytesIO()
                    transport._child()
                    header, body = streams.stdout.buffer.getvalue().split(b'\n', 1)
                if event in ('after_post', 'paused_ok'):
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(json.loads(header), dict(sent='response_received', complete=True, status=200))
                    self.assertEqual(body, response('openai_chat'))
                else:
                    self.assertEqual(calls, [])
                    self.assertEqual(json.loads(header), dict(sent='not_sent', complete=False, status=None))
                    self.assertEqual(body, b'')

    def worker_receipt(self, scheme):
        limits = encoded(dict(end_ns=12_000_000_000, last_ms=1000, end_ms=3000))
        payload = encoded(dict(url=scheme+'://localhost/responses', wire='e30=', secret=None))
        with patch.object(transport, 'sys') as streams:
            streams.stdin.buffer = BytesIO(limits + b'\n' + payload)
            streams.stdout.buffer = BytesIO()
            transport._child()
            header, body = streams.stdout.buffer.getvalue().split(b'\n', 1)
            return json.loads(header), body

    def test_worker_bounds_connection_setup_and_connect_timeout(self):
        for scheme in ('http', 'https'):
            for event in ('expired', 'rollback', 'during_mono', 'during_wall', 'during_rollback', 'partial'):
                with self.subTest(scheme=scheme, event=event), patch.object(transport, 'time') as clock, \
                     patch.object(transport.http.client, scheme.upper()+'Connection') as factory:
                    clock.monotonic_ns.return_value = 12_000_000_000 if event == 'expired' else 10_000_000_000
                    clock.time_ns.return_value = 999_000_000 if event == 'rollback' else 1_000_000_000
                    conn = factory.return_value
                    timeouts = []

                    def setup(host, port, timeout):
                        conn.timeout = timeout
                        if event == 'during_mono':
                            clock.monotonic_ns.return_value = 12_000_000_000
                        elif event == 'during_wall':
                            clock.time_ns.return_value = 3_000_000_000
                        elif event == 'during_rollback':
                            clock.time_ns.return_value = 999_000_000
                        elif event == 'partial':
                            clock.monotonic_ns.return_value += 1_250_000_000
                        return conn

                    def connect():
                        timeouts.append(conn.timeout)
                        raise OSError('connect failed')

                    factory.side_effect = setup
                    conn.connect.side_effect = connect
                    self.assertEqual(self.worker_receipt(scheme),
                                     (dict(sent='not_sent', complete=False, status=None), b''))
                    created = event not in ('expired', 'rollback')
                    self.assertEqual((factory.call_count, conn.close.call_count), (int(created), int(created)))
                    self.assertEqual(timeouts, [0.75] if event == 'partial' else [])
                    conn.request.assert_not_called()

    def test_worker_reports_delivery_despite_setup_or_close_error(self):
        for scheme in ('http', 'https'):
            for event in ('setup', 'connect', 'post', 'received'):
                with self.subTest(scheme=scheme, event=event), patch.object(transport, 'time') as clock, \
                     patch.object(transport.http.client, scheme.upper()+'Connection') as factory:
                    clock.monotonic_ns.return_value = 10_000_000_000
                    clock.time_ns.return_value = 1_000_000_000
                    conn = factory.return_value
                    conn.close.side_effect = OSError('close failed')
                    if event == 'setup':
                        factory.side_effect = OSError('setup failed')
                    elif event == 'connect':
                        conn.connect.side_effect = OSError('connect failed')
                    elif event == 'post':
                        conn.request.side_effect = OSError('lost reply')
                    else:
                        reply = conn.getresponse.return_value
                        reply.status = 200
                        reply.headers.get_all.return_value = []
                        reply.read1.side_effect = [b'{}', b'']
                    result = self.worker_receipt(scheme)
                    if event == 'received':
                        self.assertEqual(result, (dict(sent='response_received', complete=True, status=200), b'{}'))
                    else:
                        sent = 'maybe_sent' if event == 'post' else 'not_sent'
                        self.assertEqual(result, (dict(sent=sent, complete=False, status=None), b''))
                    self.assertEqual(conn.close.call_count, int(event != 'setup'))
                    self.assertEqual(conn.request.call_count, int(event in ('post', 'received')))

    def test_failed_worker_launch_releases_slot_for_next_request(self):
        for profile in ('local', 'openai'):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp, server() as (url, calls):
                path = Path(tmp) / 'db'
                cfg = configuration(url)
                cfg['active_profile'] = profile
                cfg['profiles'][profile]['timeout_seconds'] = 900
                rt = ModelRuntime.create(path, encoded(cfg))
                rt.approve('ok', profile, account='test', service_revision='1', capability_contract=CONTRACT)
                deadline = time.time_ns() // 1_000_000 + 60_000
                for name in ('one', 'next'):
                    rt.submit(Generation('trial', name, 'answer', 'text', (profile,), 64, deadline))

                # Use the actual OS launch path. No process can receive stdin.
                missing = SimpleNamespace(executable=str(Path(tmp) / 'absent-python'))
                with patch.object(transport, 'sys', missing):
                    status = rt.run('trial', 'one')
                self.assertEqual(calls, [])
                self.assertEqual((status.remote_state, status.call.outcome), ('not_started', 'error'))
                self.check_not_sent(path, status)
                reopened = ModelRuntime(path)
                self.assertEqual(reopened.run('trial', 'next').call.outcome, 'ok')
                self.assertEqual(len(calls), 1)
                budget = reopened.budget()
                self.assertEqual((budget.issued_calls, budget.input_bytes), (2, len(calls[0][1])))

    def test_unknown_interpreter_path_does_not_attempt_launch_or_hold_slot(self):
        for executable in (None, ''):
            with self.subTest(executable=executable), tempfile.TemporaryDirectory() as tmp, server() as (url, calls):
                path = Path(tmp) / 'db'
                rt, start = self.pending(path, url, ttl=60_000)
                rt.submit(Generation('trial', 'next', 'answer', 'text', ('local',), 64, start + 60_000))
                with patch.object(transport, 'sys', SimpleNamespace(executable=executable)), \
                     patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as spawn:
                    status = rt.run('trial', 'one')
                spawn.assert_not_called()
                self.assertTrue(status.response_captured)
                self.assertEqual((status.remote_state, status.call.outcome), ('not_started', 'error'))
                self.assertEqual(rt.read_payload('trial', 'one', 'response'), b'')
                self.check_not_sent(path, status)
                self.assertEqual(calls, [])
                reopened = ModelRuntime(path)
                self.assertEqual(reopened.run('trial', 'next').call.outcome, 'ok')
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][1], reopened.read_payload('trial', 'next', 'wire'))

    def test_lost_worker_reply_after_handoff_keeps_original_reservation(self):
        with tempfile.TemporaryDirectory() as tmp, server() as (url, calls):
            path = Path(tmp) / 'db'
            rt, _ = self.pending(path, url, ttl=60_000)
            communicate = subprocess.Popen.communicate

            def lost_reply(proc, *args, **kwargs):
                result = communicate(proc, *args, **kwargs)
                if args and args[0]:
                    raise OSError('reply lost after handoff')
                return result

            with patch.object(transport.subprocess.Popen, 'communicate', lost_reply):
                with self.assertRaises(RuntimeFailure) as error:
                    rt.run('trial', 'one')
            self.assertEqual((error.exception.code, error.exception.commit_state), ('TRANSPORT_ERROR', 'committed'))
            self.assertEqual(len(calls), 1)
            reopened = ModelRuntime(path)
            status = reopened.run('trial', 'one')
            self.assertFalse(status.response_captured)
            self.assertFalse(status.call.terminal)
            self.assertEqual(len(calls), 1)
            b = reopened.budget()
            self.assertEqual((b.issued_calls, b.input_bytes, b.output_reserved, b.execution_occupied),
                             (1, len(calls[0][1]), 64, 1))

    def test_worker_checks_the_last_parent_sample_after_request_encoding(self):
        # Keep the worker on the real clock. Move only the parent ahead during
        # encoding, so a stale sample would allow a POST after clock rollback.
        for advance in (0, 30, 900):
            with self.subTest(advance=advance), server() as (url, calls):
                stamp = time.time_ns()

                def serialize(value):
                    data = encoded(value)
                    if 'wire' in value:
                        clock.time_ns.return_value = stamp + advance * 1_000_000_000
                    return data

                with patch.object(transport, 'time') as clock, patch.object(transport, 'encoded', serialize):
                    clock.time_ns.return_value = stamp
                    clock.monotonic_ns.side_effect = time.monotonic_ns
                    meta, body = transport.invoke(dict(base_url=url, timeout_seconds=900), '/responses', b'{}', None)
                if advance:
                    self.assertEqual(calls, [])
                    self.assertEqual(meta, dict(sent='not_sent', complete=False, status=None))
                    self.assertEqual(body, b'')
                else:
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(meta, dict(sent='response_received', complete=True, status=200))
                    self.assertEqual(body, response())
