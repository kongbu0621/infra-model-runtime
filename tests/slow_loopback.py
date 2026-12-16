"""Opt-in real-time transport check. Run separately from the short test suite."""
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from infra_model_runtime import Generation, ModelRuntime
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response


class SlowLoopbackTest(unittest.TestCase):
    def test_reply_after_old_limit(self):
        requests = []

        class Stub(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = self.rfile.read(int(self.headers['Content-Length']))
                requests.append((self.path, json.loads(payload)))
                time.sleep(125)
                data = response('openai_chat')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), Stub))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        cfg = configuration(f'http://127.0.0.1:{server.server_port}/v1')
        cfg['active_profile'] = 'local'
        cfg['profiles']['local'].update(timeout_seconds=900, max_output_tokens=2048)
        cfg['policy'].update(max_calls=1, max_requests=1, max_output_tokens=2048)
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'runtime.sqlite'
        runtime = ModelRuntime.create(db, encoded(cfg))
        runtime.approve('ok', 'local', account='fixture', service_revision='1', capability_contract=CONTRACT)
        request = Generation('example', 'wait', 'answer', 'A synthetic reply', ('local',), 2048,
                             time.time_ns() // 1000000 + 1200000)
        original = runtime.submit(request)
        start = time.monotonic()
        status = runtime.run('example', 'wait')
        elapsed = time.monotonic() - start
        self.assertTrue(status.call.terminal)
        self.assertGreaterEqual(elapsed, 125)
        self.assertLess(elapsed, 900)
        reopened = ModelRuntime(db)
        self.assertEqual(reopened.submit(request), original)
        self.assertEqual(reopened.run('example', 'wait'), status)
        self.assertEqual(reopened.read_result('example', 'wait'), '{"ok":true}')
        self.assertEqual(reopened.budget().issued_calls, 1)
        self.assertEqual([(url, data['max_tokens']) for url, data in requests],
                         [('/v1/chat/completions', 2048)])


if __name__ == '__main__':
    unittest.main()
