"""Synthetic HTTPS origin behind a loopback CONNECT listener. No upstream I/O."""
from contextlib import closing, contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
import json
import os
from pathlib import Path
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from infra_model_runtime import ApplicationPort, Generation, HostedModelRuntime, ModelRuntime, RuntimeFailure
from infra_model_runtime import protocol, transport
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response
from test_r2_control_recovery import AccountingApp
from test_r3_hosted import Content, Host
from test_r2_http import server


@contextmanager
def tunnel(directory, *, refuse=False, reply='ok'):
    """Answer CONNECT locally and then serve a synthetic origin on the same socket."""
    cert = Path(directory)/'test.crt'
    key = Path(directory)/'test.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(cert), '-days', '1',
                    '-subj', '/CN=provider.invalid', '-addext', 'subjectAltName=DNS:provider.invalid'],
                   check=True, capture_output=True, timeout=15)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    events = []
    context.set_servername_callback(lambda sock, name, ctx: events.append(('TLS', name)))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            events.append(('CONNECT', self.path, dict(self.headers)))
            if refuse:
                self.send_error(503)
                return
            self.send_response(200)
            self.end_headers()
            try:
                with context.wrap_socket(self.connection, server_side=True) as channel:
                    Handler(channel, self.client_address, self.server)
            except ssl.SSLError:
                pass  # The wrong-origin control must abort before POST.

        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            events.append(('POST', self.path, self.headers['Host'], body))
            if reply == 'lost':
                return
            payload = response('openai_responses' if self.path.endswith('/responses') else 'openai_chat')
            self.send_response(200)
            # A parseable JSON object alone does not prove a complete reply.
            self.send_header('Content-Length', str(len(payload) + int(reply == 'short')))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as service:
        thread = threading.Thread(target=lambda: service.serve_forever(poll_interval=.02), daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, SSL_CERT_FILE=str(cert)):
                yield 'http://127.0.0.1:'+str(service.server_port), events
        finally:
            service.shutdown()
            thread.join(3)
            assert not thread.is_alive()


def routed(proxy, adapter='openai_chat', url='https://provider.invalid:9443/v1'):
    cfg = configuration()
    p = cfg['profiles']['openai']
    p.update(adapter=adapter, base_url=url, timeout_seconds=5, adapter_options={'http_proxy': proxy})
    if adapter == 'openai_chat':
        p['adapter_options']['omit_n'] = True
    return cfg


class RouteTests(unittest.TestCase):
    def test_options_and_inactive_profiles(self):
        for runtime in (ModelRuntime, HostedModelRuntime):
            verify = runtime.validate_configuration
            for address in ('127.0.0.1:1', '127.1.2.3:65535', '[::1]:80/', 'localhost:2080'):
                raw = encoded(routed('http://'+address))
                self.assertEqual(verify(raw), raw)
            cfg = routed('http://127.0.0.1:1')
            cfg['active_profile'] = 'local'
            p = cfg['profiles']['openai']
            for bad in (None, [], {'omit_n': 1}, {'omit_n': False}, {'n': 1}, {'another': True}):
                with self.subTest(options=bad), self.assertRaises(RuntimeFailure):
                    verify(encoded(routed_with(cfg, bad)))
            for bad in (None, 0, '', '127.0.0.1', 'https://127.0.0.1:8080',
                        'http://localhost', 'http://127.0.0.1:0', 'http://127.0.0.1:65536',
                        'http://127.256.1.2:80', 'http://127.1:80', 'http://[::2]:1',
                        'http://host.invalid:80', 'http://user@localhost:1', 'http://localhost:1/a',
                        'http://localhost:1?', 'http://localhost:1#', 'http://localhost:1\n'):
                with self.subTest(proxy=bad), self.assertRaises(RuntimeFailure):
                    verify(encoded(routed(bad)))
            p['adapter'] = 'openai_responses'
            with self.assertRaises(RuntimeFailure):
                verify(encoded(cfg))
            p['adapter'] = 'openai_chat'
            for origin in ('http://localhost', 'https://127.0.0.1', 'https://[::1]'):
                p['base_url'] = origin
                with self.assertRaises(RuntimeFailure):
                    verify(encoded(cfg))
            p.update(base_url='https://provider.invalid', timeout_seconds=121)
            with self.assertRaises(RuntimeFailure):
                verify(encoded(cfg))

    def test_connect_target_classification_and_direct_compatibility(self):
        proxy = 'http://localhost:2080'
        domain = '.'.join(['d'*63]*3 + ['d'*61])
        for runtime in (ModelRuntime, HostedModelRuntime):
            for adapter in ('openai_chat', 'openai_responses'):
                for host in ('127.1', '127.0.1', '127.000.0.1', '2130706433', '0x7f000001',
                             '0177.0.0.1', '0x7f.0.0.1', '127.0.0.256', '0.0.0.0',
                             'test.LOCALHOST', domain+'a'):
                    with self.subTest(host=host, adapter=adapter, runtime=runtime):
                        cfg = routed(proxy, adapter, 'https://'+host+':8443/v1')
                        cfg['active_profile'] = 'local'
                        with self.assertRaises(RuntimeFailure) as failure:
                            runtime.validate_configuration(encoded(cfg))
                        self.assertEqual(failure.exception.code, 'INVALID_INPUT')
                        del cfg['profiles']['openai']['adapter_options']['http_proxy']
                        self.assertEqual(runtime.validate_configuration(encoded(cfg)), encoded(cfg))
                for host in ('192.0.2.1', 'localhost.example', '127.0.0.1.example', '123.example', domain):
                    raw = encoded(routed(proxy, adapter, 'https://'+host+'/v1'))
                    self.assertEqual(runtime.validate_configuration(raw), raw)

    def test_invalid_proxy_edit_does_not_change_approval_or_queued_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/'db'
            cfg = routed('http://localhost:2080')
            rt = ModelRuntime.create(db, encoded(cfg))
            rt.approve('ok','openai',account='synthetic',service_revision='1',capability_contract=CONTRACT)
            req = task()
            receipt = rt.submit(req)
            snapshot = rt.configuration(), rt.budget(), rt.read_payload('case','one','wire')
            bad = routed('http://localhost:2080', url='https://127.1/v1')
            with self.assertRaises(RuntimeFailure) as failure:
                rt.configure('edit', 1, encoded(bad))
            self.assertEqual(failure.exception.code, 'INVALID_INPUT')
            peer = ModelRuntime(db)
            self.assertEqual(peer.submit(req), receipt)
            self.assertEqual((peer.configuration(), peer.budget(), peer.read_payload('case','one','wire')), snapshot)
            with patch.object(transport, 'invoke', return_value=(
                    dict(status=200, complete=True, sent='response_received'), response('openai_chat'))) as send:
                self.assertEqual(peer.run('case','one').code, 'OK')
                self.assertEqual(peer.run('case','one').code, 'OK')
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0]['base_url'], cfg['profiles']['openai']['base_url'])
                self.assertEqual(send.call_args.args[2], snapshot[-1])

    def test_previously_recorded_proxy_target_allows_replay_but_no_new_grants(self):
        # Model the first a4 candidate, which accepted numeric aliases as DNS.
        from infra_model_runtime import configuration as routing
        for hosted in (False, True):
            with self.subTest(hosted=hosted), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp)/'store'
                good = encoded(routed('http://localhost:2080'))
                previous = encoded(routed('http://localhost:2080', url='https://127.1/v1'))
                if hosted:
                    host = Host()
                    content = Content(host)
                    opts = dict(host=host, content=content)
                    with closing(sqlite3.connect(db)) as conn:
                        conn.execute('CREATE TABLE materials (text TEXT)')
                    db.chmod(0o600)
                    rt = HostedModelRuntime.attach(db, good, AccountingApp(), **opts)
                else:
                    rt = ModelRuntime.create(db, good, AccountingApp())
                approval = dict(account='synthetic', service_revision='1', capability_contract=CONTRACT)
                request = task()
                with patch.object(routing, 'check_proxy_target'):
                    edit = rt.configure('previous', 1, previous)
                    grant = rt.approve('grant', 'openai', **approval)
                    receipt = rt.submit(request)
                app = AccountingApp()
                peer = HostedModelRuntime(db, app, **opts) if hosted else ModelRuntime(db, app)
                self.assertEqual(peer.configuration(), (2, previous))
                self.assertEqual(peer.configure('previous', 1, previous), edit)
                self.assertEqual(peer.approve('grant', 'openai', **approval), grant)
                self.assertEqual(peer.submit(request), receipt)
                with patch.object(transport, 'invoke') as send:
                    # Losing read permission takes precedence over reporting
                    # the recorded route. Restoring it still cannot grant a send.
                    peer.change_application('withdraw', 'read-off',
                        lambda tx, cmd: tx.execute('UPDATE app_state SET readable=0'))
                    before = db.read_bytes()
                    for operation in (peer.status, peer.recover, peer.run):
                        with self.subTest(operation=operation.__name__), patch.object(
                                app, 'read', wraps=app.read) as read:
                            with self.assertRaises(RuntimeFailure) as denied:
                                operation('case', 'one')
                            self.assertEqual(denied.exception.code, 'DENIED')
                            read.assert_called_once()
                    self.assertEqual(db.read_bytes(), before)
                    peer.change_application('restore', 'read-on',
                        lambda tx, cmd: tx.execute('UPDATE app_state SET readable=1'))
                    for action in (lambda: peer.configure('new', 2, previous),
                                   lambda: peer.approve('new', 'openai', **approval),
                                   lambda: peer.submit(replace(request, request_id='new')),
                                   lambda: peer.run('case', 'one')):
                        with self.assertRaises(RuntimeFailure) as failure:
                            action()
                        self.assertEqual(failure.exception.code, 'INVALID_INPUT')
                    send.assert_not_called()
                if hosted:
                    self.assertEqual(content.writes, 0)
                    with closing(sqlite3.connect(db)) as conn:
                        self.assertEqual(conn.execute('SELECT count(*) FROM rt_model_copies').fetchone(), (0,))
                    # A separate historical copy is still allowed after regrant.
                    key = peer.copy_payload('case', 'one', 'input', content)
                    self.assertEqual(content.data[key], request.input_text.encode())
                    self.assertEqual(peer.read_payload('case', 'one', 'input'), content.data[key])
                    self.assertEqual(content.writes, 1)
                self.assertFalse(peer.status('case', 'one').call.issued)
                self.assertEqual(peer.budget().issued_calls, 0)
                peer.cancel('case', 'one', 'cancel')
                peer.configure('fix', 2, good)
                self.assertEqual(peer.configure('previous', 1, previous), edit)
                self.assertEqual(peer.configuration(), (3, good))
                self.assertTrue(peer.run('case', 'one').call.cancelled)

    def test_omit_before_charging_and_reject_multiple_choices(self):
        profile = configuration()['profiles']['local']
        for parameter in ('max_tokens', 'max_completion_tokens'):
            contract = dict(json.loads(CONTRACT), chat_output_parameter=parameter)
            original = protocol.prepare(profile, 'text', 32, contract)[1]
            self.assertIn(b',"n":1', original)
            expected = original.replace(b',"n":1', b'')
            self.assertEqual(len(original)-len(expected), 6)
            p = dict(profile, adapter_options={'omit_n': True}, max_input_bytes=len(expected))
            c = dict(contract, context_tokens=2*len(expected)+32)
            self.assertEqual(protocol.prepare(p, 'text', 32, c)[1], expected)
            with self.assertRaises(RuntimeFailure):
                protocol.prepare(dict(p, max_input_bytes=len(expected)-1), 'text', 32, c)
            with self.assertRaises(RuntimeFailure):
                protocol.prepare(p, 'text', 32, dict(c, context_tokens=c['context_tokens']-1))
        for count in (0, 2):
            payload = json.loads(response('openai_chat'))
            payload['choices'] *= count
            result = protocol.interpret('openai_chat', 200, encoded(payload), True, 'response_received')
            self.assertIsNone(result['output_text'])
            self.assertNotEqual(result['code'], 'OK')

    def test_omit_n_at_storage_and_dispatch_limits(self):
        # Build the expected body independently of prepare(). Count the complete
        # UTF-8 wire once for dispatch, plus input and response space for storage.
        with tempfile.TemporaryDirectory() as root, tunnel(root) as (proxy, events):
            for parameter in ('max_tokens', 'max_completion_tokens'):
                user = dict(role='user', content='引文😀\r\n"n":1')
                body = dict(model='fixture-model', stream=False, response_format=dict(type='json_object'),
                            messages=[dict(role='system', content=protocol.SYSTEM), user])
                body[parameter] = 64
                user['content'] += 'x' * (65536 - len(encoded(body)))
                wire = encoded(body)
                self.assertEqual(len(wire), 65536)
                reserve = len(user['content'].encode()) + len(wire) + protocol.MAX_RESPONSE
                contract = encoded(dict(json.loads(CONTRACT), chat_output_parameter=parameter))
                for hosted in (False, True):
                    with self.subTest(parameter=parameter, hosted=hosted), tempfile.TemporaryDirectory() as tmp:
                        events.clear()
                        db = Path(tmp)/'db'
                        cfg = routed(proxy)
                        policy = cfg['policy']
                        policy.update(max_input_bytes=len(wire)-1, max_payload_bytes=reserve-1)
                        rt, reopen, content = route_store(db, cfg, hosted)
                        rt.approve('ok', 'openai', account='synthetic', service_revision='1',
                                   capability_contract=contract)
                        req = replace(task(), input_text=user['content'])
                        with self.assertRaisesRegex(RuntimeFailure, '^RESOURCE_LIMIT$'):
                            rt.submit(replace(req, input_text=req.input_text+'x'))
                        with self.assertRaisesRegex(RuntimeFailure, '^LIMIT$'):
                            rt.submit(req)
                        self.assertFalse(rt.list_calls('case'))
                        policy['max_payload_bytes'] += 1
                        rt.configure('capacity', 1, encoded(cfg))
                        receipt = rt.submit(req)
                        with self.assertRaisesRegex(RuntimeFailure, '^LIMIT$'):
                            rt.run('case', 'one')
                        self.assertEqual(events, [])
                        self.assertEqual((rt.budget().issued_calls, rt.budget().input_bytes), (0, 0))
                        self.assertFalse(rt.status('case', 'one').call.issued)
                        policy['max_input_bytes'] += 1
                        rt.configure('budget', 2, encoded(cfg))
                        peer = reopen()
                        self.assertEqual(peer.submit(req), receipt)
                        done = peer.run('case', 'one')
                        self.assertEqual(done.code, 'OK')
                        self.assertEqual(peer.recover('case', 'one'), done)
                        self.assertEqual(peer.run('case', 'one'), done)
                        self.assertEqual(peer.read_payload('case', 'one', 'wire'), wire)
                        self.assertEqual(len(events), 3)
                        self.assertEqual(events[-1], ('POST', '/v1/chat/completions', 'provider.invalid:9443', wire))
                        budget = peer.budget()
                        self.assertEqual((budget.issued_calls, budget.input_bytes, budget.output_used,
                                          budget.output_reserved, budget.execution_occupied), (1, len(wire), 2, 0, 0))
                        if hosted:
                            self.assertEqual(content.writes, 3)

                        # Allow storage for a second, much smaller request. Only
                        # the cumulative byte budget should now block dispatch.
                        policy['max_payload_bytes'] += reserve
                        peer.configure('more-space', 3, encoded(cfg))
                        peer.submit(replace(req, request_id='two', input_text='x'))
                        with self.assertRaisesRegex(RuntimeFailure, '^LIMIT$'):
                            peer.run('case', 'two')
                        self.assertFalse(peer.status('case', 'two').call.issued)
                        self.assertEqual(peer.budget(), budget)
                        self.assertEqual(len(events), 3)

    def test_origin_tls_and_exact_wire(self):
        with tempfile.TemporaryDirectory() as tmp, tunnel(tmp) as (proxy, events):
            for adapter, dest, authority in [('openai_chat', ':9443', 'provider.invalid:9443'),
                                             ('openai_responses', '', 'provider.invalid')]:
                events.clear()
                cfg = routed(proxy, adapter, 'https://provider.invalid'+dest+'/v1')
                db = Path(tmp)/adapter
                rt = ModelRuntime.create(db, encoded(cfg))
                rt.approve('ok','openai',account='synthetic',service_revision='1',capability_contract=CONTRACT)
                req = task()
                receipt = rt.submit(req)
                self.assertEqual(rt.run('case','one').code, 'OK')
                other = ModelRuntime(db)
                self.assertEqual(other.submit(req), receipt)
                self.assertEqual(other.run('case','one').code, 'OK')
                wire = other.read_payload('case','one','wire')
                self.assertNotIn('n',json.loads(wire))
                self.assertNotIn(proxy.encode(),wire)
                self.assertEqual(other.budget().input_bytes,len(wire))
                self.assertEqual(len(events),3)
                self.assertEqual(events[0][:2], ('CONNECT','provider.invalid'+(dest or ':443')))
                self.assertEqual(events[1],('TLS','provider.invalid'))
                suffix = '/chat/completions' if adapter=='openai_chat' else '/responses'
                self.assertEqual(events[2],('POST','/v1'+suffix,authority,wire))

    def test_switch_only_affects_new_requests(self):
        with tempfile.TemporaryDirectory() as tmp, tunnel(tmp) as (proxy, events), server() as (url, calls):
            cfg = routed(proxy)
            cfg['profiles']['local']['base_url'] = url
            db = Path(tmp)/'state'
            rt = ModelRuntime.create(db, encoded(cfg))
            for name in ('openai','local'):
                rt.approve(name, name, account='synthetic', service_revision='1', capability_contract=CONTRACT)
            old = task()
            rec = rt.submit(old)
            cfg['active_profile'] = 'local'
            rt.configure('change', 1, encoded(cfg))
            new = replace(old, request_id='two', allowed_profiles=('local',))
            rt.submit(new)
            with patch.dict(os.environ, HTTPS_PROXY='http://127.0.0.1:1', HTTP_PROXY=proxy):
                other = ModelRuntime(db)
                self.assertEqual(other.run('case','one').code, 'OK')
                self.assertEqual(other.run('case','two').code, 'OK')
                self.assertEqual(other.submit(old), rec)
                self.assertEqual(other.recover('case','one'), other.run('case','one'))
            self.assertEqual([e[0] for e in events], ['CONNECT','TLS','POST'])
            self.assertEqual(len(calls), 1)
            self.assertNotIn('n', json.loads(events[-1][-1]))
            self.assertEqual(json.loads(calls[0][1])['n'], 1)
            self.assertEqual(other.budget().issued_calls, 2)

    def test_no_fallback_on_refusal_or_wrong_origin(self):
        for refuse in (True, False):
            with tempfile.TemporaryDirectory() as tmp, tunnel(tmp, refuse=refuse) as (proxy, events):
                cfg = routed(proxy, url='https://other.invalid')
                p = cfg['profiles']['openai']
                meta, body = transport.invoke(p, '/chat/completions', b'{}', None)
                self.assertEqual((meta,body), (dict(sent='not_sent',complete=False,status=None),b''))
                self.assertEqual([x[0] for x in events], ['CONNECT'] if refuse else ['CONNECT','TLS'])
                db = Path(tmp)/'db'
                rt = ModelRuntime.create(db, encoded(cfg))
                rt.approve('ok','openai',account='synthetic',service_revision='1',capability_contract=CONTRACT)
                rt.submit(task())
                state = rt.run('case','one')
                self.assertEqual((state.send_state, state.remote_state), ('not_sent','not_started'))
                peer = ModelRuntime(db)
                self.assertEqual(peer.run('case','one'), state)
                b = peer.budget()
                self.assertEqual((b.issued_calls,b.input_bytes,b.output_reserved,b.execution_occupied), (1,0,0,0))
                self.assertEqual(sum(e[0]=='CONNECT' for e in events), 2)
                self.assertFalse(any(e[0]=='POST' for e in events))

    def test_change_requires_new_approval_and_preserves_request(self):
        for hosted in (False, True):
            with self.subTest(hosted=hosted), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp)/'state'
                cfg = routed('http://localhost:7001')
                rt, _, _ = route_store(db, cfg, hosted)
                rt.approve('ok','openai',account='synthetic',service_revision='1',capability_contract=CONTRACT)
                request = task()
                receipt = rt.submit(request)
                cfg['profiles']['openai']['adapter_options']['http_proxy'] = 'http://localhost:7002'
                rt.configure('change',1,encoded(cfg))
                with patch.object(transport,'invoke') as send:
                    with self.assertRaises(RuntimeFailure) as error:
                        rt.run('case','one')
                    self.assertEqual(error.exception.code, 'STALE')
                    with self.assertRaises(RuntimeFailure):
                        rt.submit(replace(request,request_id='two'))
                    send.assert_not_called()
                rt.approve('again','openai',account='synthetic',service_revision='2',capability_contract=CONTRACT)
                with self.assertRaises(RuntimeFailure) as error:
                    rt.run('case','one')
                self.assertEqual(error.exception.code, 'STALE')
                self.assertEqual(rt.submit(request),receipt)
                self.assertEqual(rt.budget().issued_calls,0)

    def test_incomplete_tunnel_reply_survives_switch_and_reopen(self):
        def stop_after_capture(stage):
            if stage == 'after_capture':
                raise InterruptedError(stage)

        for fault, sent in (('lost', 'maybe_sent'), ('short', 'response_received')):
            with (tempfile.TemporaryDirectory() as root, tunnel(root, reply=fault) as (proxy, events),
                  server() as (url, local_calls)):
                for adapter, hosted in product(('openai_chat', 'openai_responses'), (False, True)):
                    with (self.subTest(fault=fault, adapter=adapter, hosted=hosted),
                          tempfile.TemporaryDirectory() as tmp):
                        events.clear()
                        cfg = routed(proxy, adapter)
                        cfg['profiles']['local']['base_url'] = url
                        rt, reopen, _ = route_store(Path(tmp)/'db', cfg, hosted)
                        for name in ('openai', 'local'):
                            rt.approve(name, name, account='synthetic', service_revision='1',
                                       capability_contract=CONTRACT)
                        req = task()
                        receipt = rt.submit(req)
                        with (patch.object(rt._store, '_checkpoint', side_effect=stop_after_capture),
                              self.assertRaisesRegex(InterruptedError, '^after_capture$')):
                            rt.run('case', 'one')
                        self.assertEqual([e[0] for e in events], ['CONNECT', 'TLS', 'POST'])

                        peer = reopen()
                        pending = peer.status('case', 'one')
                        self.assertTrue(pending.response_captured)
                        self.assertEqual(pending.call.observation_revision, 0)
                        cfg['active_profile'] = 'local'
                        peer.configure('switch', 1, encoded(cfg))
                        state = peer.recover('case', 'one')
                        self.assertEqual((state.send_state, state.capture_complete, state.remote_state,
                                          state.code), (sent, False, 'unknown', 'OUTCOME_UNKNOWN'))
                        self.assertFalse(state.call.terminal)
                        self.assertEqual(peer.read_payload('case', 'one', 'wire'), events[2][3])
                        expected = b'' if fault == 'lost' else response(adapter)
                        self.assertEqual(peer.read_payload('case', 'one', 'response'), expected)
                        with self.assertRaisesRegex(RuntimeFailure, '^UNAVAILABLE$'):
                            peer.read_result('case', 'one', history=True)
                        self.assertEqual(peer.submit(req), receipt)
                        self.assertEqual(reopen().run('case', 'one'), state)

                        peer.submit(replace(req, request_id='two', allowed_profiles=('local',)))
                        with self.assertRaisesRegex(RuntimeFailure, '^BUSY$'):
                            peer.run('case', 'two')
                        budget = peer.budget()
                        self.assertEqual((budget.issued_calls, budget.input_bytes, budget.output_used,
                                          budget.output_reserved, budget.execution_occupied),
                                         (1, len(events[2][3]), 0, req.output_limit, 1))
                        self.assertEqual(len(events), 3)
                        self.assertEqual(local_calls, [])


def route_store(db, cfg, hosted):
    if not hosted:
        return ModelRuntime.create(db, encoded(cfg)), lambda: ModelRuntime(db), None
    host = Host()
    content = Content(host)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('CREATE TABLE materials (text TEXT)')
    db.chmod(0o600)
    rt = HostedModelRuntime.attach(db, encoded(cfg), ApplicationPort(), host=host, content=content)
    return rt, lambda: HostedModelRuntime(db, ApplicationPort(), host=host, content=content), content


def task():
    return Generation('case','one','answer','synthetic',('openai',),64,time.time_ns()//1_000_000+60_000)


def routed_with(cfg, options):
    p = dict(cfg['profiles']['openai'], adapter_options=options)
    return dict(cfg, profiles=dict(cfg['profiles'], openai=p))
