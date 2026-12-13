"""An interpreter setting must not change a saved model response or its accounting."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import infra_model_runtime
from infra_model_runtime import Generation, ModelRuntime, protocol, transport
from infra_model_runtime._boundary import encoded
from r2_fixtures import CONTRACT, configuration, response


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
