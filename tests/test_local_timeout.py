"""Opt-in loopback wait limits; no provider or real model."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from infra_model_runtime import Generation, HostedModelRuntime, ModelRuntime, RuntimeFailure
from infra_model_runtime import transport
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response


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
