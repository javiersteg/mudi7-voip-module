"""FastAGI admission with real parser and synthetic AMI; no network or modem."""
import io
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from call_control import server_classes, verify_agi_channel


ENVIRONMENT = {
    'agi_network_script': 'outgoing/sim1',
    'agi_channel': 'PJSIP/5801-00000001',
    'agi_context': 'from-sim1',
    'agi_extension': '123456789',
    'agi_uniqueid': '1790000000.1',
}
FIELDS = {'CHANNEL': 'agi_channel', 'UNIQUEID': 'agi_uniqueid',
          'CONTEXT': 'agi_context', 'EXTEN': 'agi_extension'}


def live_response(request, environment=ENVIRONMENT):
    variable = request['Variable']
    value = ('AGI' if variable == 'CHANNEL(appname)' else
             'agi://127.0.0.1:9093/' + environment['agi_network_script'] if variable == 'CHANNEL(appdata)' else
             environment[FIELDS[variable]])
    return {'Response': 'Success', 'Variable': request['Variable'],
            'Value': value}


class ControllerFixture:
    def __init__(self, ami):
        self.events = []
        self.ami = ami

    def outgoing(self, line, number):
        self.events.append(('reserve', line, number))
        return SimpleNamespace(token='00000000-0000-4000-8000-000000000001',
                               line={'sip_jitterbuffer_profile': 'disabled'})

    def attach_sip(self, token, channel):
        self.events.append(('attach', token, channel))

    def finish(self, session):
        self.events.append(('finish', session.token))


class FastAgiAuthenticity(unittest.TestCase):
    def handler(self, environment=None, response=live_response):
        environment = ENVIRONMENT if environment is None else environment
        ami = Mock()
        ami.action.side_effect = response
        controller = ControllerFixture(ami)
        fastagi, _ = server_classes(controller)
        handler = object.__new__(fastagi)
        handler.request = SimpleNamespace(settimeout=lambda _: None)
        greeting = ''.join(key + ': ' + value + '\n' for key, value in environment.items())
        handler.rfile = io.BytesIO((greeting + '\n200 result=0\n200 result=0\n').encode())
        handler.wfile = io.BytesIO()
        return handler, controller

    def test_valid_live_identity_admits_outgoing_with_seven_fixed_queries(self):
        handler, controller = self.handler()
        handler.handle()
        self.assertEqual(controller.events[0], ('reserve', 'sim1', '123456789'))
        self.assertEqual(controller.events[1][0], 'attach')
        queries = [call.args[0] for call in controller.ami.action.call_args_list]
        self.assertEqual([q['Variable'] for q in queries],
                         ['CHANNEL', 'UNIQUEID', 'CONTEXT', 'EXTEN',
                          'CHANNEL(appname)', 'CHANNEL(appdata)', 'UNIQUEID'])
        self.assertTrue(all(q['Action'] == 'Getvar' and
                            q['Channel'] == ENVIRONMENT['agi_channel'] for q in queries))

    def test_local_second_leg_uniqueid_is_validated_against_live_ami(self):
        token = '00000000-0000-4000-8000-000000000001'
        env = dict(ENVIRONMENT, agi_channel='Local/5801@mudi-cellular-ring-00000001;2',
                   agi_uniqueid=token+';2', agi_context='mudi-cellular-ring',
                   agi_extension='5801', agi_network_script='route-ready/'+token)
        ami = Mock(); ami.action.side_effect = lambda req: live_response(req, env)
        verify_agi_channel(ami, env)
        self.assertEqual(ami.action.call_count, 7)
        for channel in ('PJSIP/5801-00000001', 'Local/5801@mudi-cellular-ring-00000001;1'):
            with self.subTest(channel=channel), self.assertRaises(PermissionError):
                verify_agi_channel(Mock(), dict(env, agi_channel=channel))
        for bad in (token+';1', token+';2;2', token+';2\r\nAction: Hangup'):
            with self.subTest(uniqueid=bad), self.assertRaises(PermissionError):
                verify_agi_channel(Mock(), dict(env, agi_uniqueid=bad))
        ami.action.side_effect = lambda req: dict(live_response(req, env), Value='foreign')
        with self.assertRaises(PermissionError):
            verify_agi_channel(ami, env)

    def test_emergency_entry_is_exact_and_still_requires_live_identity(self):
        # Synthetic AMI and controller only: this never issues ATD or a call.
        env = dict(ENVIRONMENT, agi_channel='PJSIP/7101-00000001',
                   agi_context='mudi-emergency', agi_extension='112')
        handler, controller = self.handler(env, lambda req: live_response(req, env))
        handler.handle()
        self.assertEqual(controller.events[0], ('reserve', 'sim1', '112'))
        for changes in ({'agi_extension': '123456789'}, {'agi_context': 'private-network-default'}):
            invalid = dict(env, **changes)
            handler, controller = self.handler(invalid, lambda req: live_response(req, invalid))
            handler.handle()
            self.assertEqual(controller.events, [])


    def test_fabricated_pjsip_channel_is_rejected_before_any_mutation(self):
        handler, controller = self.handler(response=RuntimeError('No such channel'))
        handler.handle()
        self.assertEqual(controller.events, [])
        self.assertNotIn(b'ANSWER\n', handler.wfile.getvalue())
        self.assertNotIn(b'AudioSocket', handler.wfile.getvalue())

    def test_absent_ami_is_rejected_before_any_mutation(self):
        handler, controller = self.handler(response=ConnectionError('AMI unavailable'))
        handler.handle()
        self.assertEqual(controller.events, [])

    def test_each_forged_field_is_rejected_against_live_asterisk(self):
        for key in FIELDS.values():
            with self.subTest(key=key):
                value = dict(ENVIRONMENT)
                value[key] += '-forged'
                handler, controller = self.handler(value)
                handler.handle()
                self.assertEqual(controller.events, [])

    def test_identity_change_between_queries_is_rejected(self):
        count = [0]
        def changed(request):
            count[0] += 1
            result = live_response(request)
            if count[0] == 7:
                result['Value'] = '1790000000.2'
            return result
        handler, controller = self.handler(response=changed)
        handler.handle()
        self.assertEqual(controller.events, [])

    def test_live_channel_from_other_application_or_route_is_rejected(self):
        for variable, value in (('CHANNEL(appname)', 'Wait'),
                                ('CHANNEL(appdata)', 'agi://127.0.0.1:9093/outgoing/sim2'),
                                ('CHANNEL(appdata)', 'agi://127.0.0.1:9093/outgoing/sim1/extra'),
                                ('CHANNEL(appdata)', 'agi://127.0.0.1:9093/outgoing/sim'),
                                ('CHANNEL(appdata)', 'agi://127.0.0.1:9093/outgoing/sim1,extra')):
            with self.subTest(variable=variable, value=value):
                def response(request):
                    result = live_response(request)
                    if request['Variable'] == variable:
                        result['Value'] = value
                    return result
                handler, controller = self.handler(response=response)
                handler.handle()
                self.assertEqual(controller.events, [])

    def test_incomplete_or_unsuccessful_ami_response_is_rejected(self):
        for result in ({}, {'Response': 'Error'}, {'Response': 'Success'}, None,
                       {'Response': 'Success', 'Variable': 'OTHER', 'Value': ENVIRONMENT['agi_channel']}):
            with self.subTest(result=result):
                handler, controller = self.handler(response=lambda _request: result)
                handler.handle()
                self.assertEqual(controller.events, [])

    def test_invalid_unbounded_or_missing_metadata_never_enters_ami(self):
        for key in ENVIRONMENT:
            for invalid in ('', 'x' * 1000, 'x\ny', 'x\ry', 'ñ', None, [], 1):
                with self.subTest(key=key, invalid=invalid):
                    ami = Mock()
                    value = dict(ENVIRONMENT, **{key: invalid})
                    with self.assertRaises(PermissionError):
                        verify_agi_channel(ami, value)
                    ami.action.assert_not_called()
            value = dict(ENVIRONMENT)
            del value[key]
            with self.assertRaises(PermissionError):
                verify_agi_channel(Mock(), value)

    def test_non_pjsip_metadata_is_still_rejected_after_live_validation(self):
        environment = dict(ENVIRONMENT, agi_channel='Local/untrusted')
        handler, controller = self.handler(environment,
            response=lambda request: live_response(request, environment))
        handler.handle()
        self.assertEqual(controller.events, [])


if __name__ == '__main__':
    unittest.main()
