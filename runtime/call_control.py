#!/usr/bin/env python3
"""Local cellular call owner and Asterisk FastAGI/AMI signaling.

Incoming ringing is opt-in: disabled or rx-lab. Full calls have a separate hard
runtime TX gate; changing lines.json cannot create an uplink. No NV is written.
"""
import argparse
import csv
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import socketserver
import stat
import threading
import time
import uuid

from modem_at import at
from call_journal import CallJournal
from pcm_report import FAILURE_LABELS

AT_OK = re.compile(r"(?m)^\s*OK\s*$")
CLCC = re.compile(r"\+CLCC:\s*(\d+),\s*([01]),\s*(\d+),\s*(\d+),\s*([01])(?:,|$)")
NUMBER = re.compile(r"\+?[0-9]{3,15}\Z")
CALL_LOCK = "/tmp/mudi7-voip/call.lock"
CONTROL_SOCKET = "/tmp/mudi7-voip/call.sock"
FASTAGI_BASE_URI = "agi://127.0.0.1:9093/"
TELEPHONY_DEFAULTS = {
    "maximum_call_seconds": 0, "default_country_code": "", "national_trunk_prefix": "",
    "incoming_ring_seconds": 45, "setup_timeout_seconds": 45,
    "sip_jitterbuffer_profile": "disabled", "rx_playout_profile": "robust",
    "incoming_caller_policy": "all",
    "sim1_only": True,
}
OPERATIONAL_LINE_KEYS = frozenset({"maximum_call_seconds", "country_code", "national_trunk_prefix",
                                  "incoming_enabled", "outgoing_enabled", "sip_jitterbuffer_profile",
                                  "rx_playout_profile", "sip_max_contacts", "incoming_caller_policy"})
INCOMING_CALLER_POLICIES = ('all',)
SIP_JITTER_PROFILES = {
    "balanced": ("adaptive", "200,1000,40"),
    "low_latency": ("adaptive", "100,1000,20"),
    "robust": ("adaptive", "300,1000,80"),
    "disabled": ("disabled", ""),
}


def apply_sip_jitterbuffer(agi, profile):
    """Optional RTP dejittering; disabled preserves the human-verified TX path."""
    if not isinstance(profile, str) or profile not in SIP_JITTER_PROFILES:
        raise ValueError('unsupported SIP jitter buffer profile')
    mode, values = SIP_JITTER_PROFILES[profile]
    if mode != 'disabled':
        agi.command(f"EXEC Set JITTERBUFFER({mode})={values}")


def telephony_settings(settings):
    """Validate portable user policy separately from audited modem mappings."""
    supplied = settings.get("telephony", {})
    if not isinstance(supplied, dict):
        raise ValueError("telephony must be an object")
    options = dict(TELEPHONY_DEFAULTS, **supplied)
    if type(options['sim1_only']) is not bool:
        raise ValueError('sim1_only must be boolean')
    if not isinstance(options['incoming_caller_policy'], str) or options['incoming_caller_policy'] not in INCOMING_CALLER_POLICIES:
        raise ValueError('unsupported incoming caller policy')
    if (not isinstance(options['sip_jitterbuffer_profile'], str)
            or options['sip_jitterbuffer_profile'] not in SIP_JITTER_PROFILES):
        raise ValueError('unsupported SIP jitter buffer profile')
    if options["rx_playout_profile"] not in ("balanced", "low_latency", "robust"):
        raise ValueError("unsupported RX playout profile")
    for key, low, high in (("maximum_call_seconds", 0, 86400),
                           ("incoming_ring_seconds", 5, 180), ("setup_timeout_seconds", 10, 180)):
        if type(options[key]) is not int or not low <= options[key] <= high:
            raise ValueError(f"{key} must be an integer between {low} and {high}")
    for key, pattern in (("default_country_code", r"(?:[1-9][0-9]{0,2})?"),
                         ("national_trunk_prefix", r"[0-9]{0,4}")):
        if not isinstance(options[key], str) or not re.fullmatch(pattern, options[key]):
            raise ValueError(f"invalid {key}; use digits without + or an empty string")
    return options


def effective_line_settings(line, telephony):
    """Snapshot inherited policy for one call; null means inherit, zero unlimited."""
    result = dict(line)
    for line_key, global_key in (("maximum_call_seconds", "maximum_call_seconds"),
                                  ("country_code", "default_country_code"),
                                  ("national_trunk_prefix", "national_trunk_prefix"),
                                  ("sip_jitterbuffer_profile", "sip_jitterbuffer_profile"),
                                  ("rx_playout_profile", "rx_playout_profile"),
                                  ("incoming_caller_policy", "incoming_caller_policy")):
        value = line.get(line_key)
        result[line_key] = telephony.get(global_key, TELEPHONY_DEFAULTS[global_key]) if value is None else value
    contacts=line.get("sip_max_contacts", 4)
    if type(contacts) is not int or not 1 <= contacts <= 8:
        raise ValueError("sip_max_contacts must be an integer from 1 to 8")
    result["sip_max_contacts"]=contacts
    # Reuse the identical bounds for per-line overrides.
    telephony_settings({"telephony": {
        "maximum_call_seconds": result["maximum_call_seconds"],
        "default_country_code": result["country_code"],
        "national_trunk_prefix": result["national_trunk_prefix"],
        "sip_jitterbuffer_profile": result["sip_jitterbuffer_profile"],
        "rx_playout_profile": result["rx_playout_profile"],
        "incoming_caller_policy": result["incoming_caller_policy"],
    }})
    for key in ("incoming_enabled", "outgoing_enabled"):
        value = line.get(key, True)
        if type(value) is not bool:
            raise ValueError(f"{key} must be boolean")
        result[key] = value
    if line.get('name') == 'sim2' and telephony.get('sim1_only', True):
        result['incoming_enabled'] = result['outgoing_enabled'] = False
    result["incoming_ring_seconds"] = telephony["incoming_ring_seconds"]
    result["setup_timeout_seconds"] = telephony["setup_timeout_seconds"]
    return result


def incoming_caller_decision(identity, line):
    """The community defaults admit calls with any presented identity."""
    return {'policy': 'all', 'allowed': True, 'reason': 'unrestricted'}


def caller_policy_evidence(identity, decision):
    """Small event-only evidence; no raw AT, duplicate phone or voice payload."""
    kind = identity.get('number_type')
    return {'policy': decision['policy'], 'reason': decision['reason'],
            'caller_number_type': kind if type(kind) is int and 0 <= kind <= 255 else None,
            'caller_normalization': identity.get('normalization_status')}


def caller_identity(raw, number_type, country_code="", national_trunk_prefix=""):
    """Normalize presentation only; retain modem evidence and never guess a country.

    Seven national digits is a conservative lower bound which leaves short codes
    untouched. E.164 permits at most 15 digits; neither an invalid number nor an
    absent caller identity becomes an invented international telephone number.
    """
    value = raw.strip() if isinstance(raw, str) else ""
    result = {"raw_number": raw if isinstance(raw, str) else "", "number_type": number_type,
              "number": None, "presentation": "unavailable", "normalization_status": "unavailable"}
    if not re.fullmatch(r'\+?[0-9]{3,17}', value):
        return result
    if len(value.lstrip('+')) > 15 and not (value.startswith('00') and 7 <= len(value[2:]) <= 15):
        result['normalization_status'] = 'invalid_length'
        return result
    result.update(number=value, presentation="available")
    digits = value.lstrip("+")
    if len(digits) < 7:
        result["normalization_status"] = "short_number_preserved"
        return result
    if value.startswith("+"):
        result["normalization_status"] = "international_explicit"
        return result
    if value.startswith("00"):
        if len(value[2:]) >= 7 and value[2] != "0":
            result.update(number="+" + value[2:], normalization_status="international_00")
        else:
            result['normalization_status'] = 'international_length_unverified'
        return result
    if number_type == 145 and not value.startswith("0"):
        result.update(number="+" + value, normalization_status="international_type145")
        return result
    # RG650V also presents valid national caller numbers as 128 (TON/NPI
    # unspecified). An explicit per-SIM country policy resolves that case;
    # absence of a country or number still cannot invent an international ID.
    if number_type not in (128, 129):
        result["normalization_status"] = "type_unconfigured"
        return result
    if not country_code:
        result["normalization_status"] = "country_unconfigured"
        return result
    national = value
    if national_trunk_prefix and national.startswith(national_trunk_prefix):
        national = national[len(national_trunk_prefix):]
    if len(national) < 7 or len(country_code + national) > 15:
        result["normalization_status"] = "national_length_unverified"
        return result
    result.update(number="+" + country_code + national, normalization_status="national_configured")
    return result


def read_voice_details(subscription, at_command=at):
    response = at_command("AT+CLCC", subscription)
    if not isinstance(response, str) or not AT_OK.search(response):
        raise RuntimeError("CLCC unavailable; idle state cannot be assumed")
    calls, numbers, details = [], {}, {}
    for row in response.splitlines():
        row = row.strip()
        if not row.startswith("+CLCC:"):
            continue
        match = CLCC.match(row)
        if not match:
            raise RuntimeError("unrecognized CLCC row")
        index, direction, status, mode, multiparty = map(int, match.groups())
        if mode not in (0, 1, 2):
            raise RuntimeError("unknown CLCC call mode")
        if mode == 0:
            if status not in range(6):
                raise RuntimeError("unsupported voice state")
            calls.append((index, direction, status))
            # An outgoing mutation with a lost response is only recoverable when
            # CLCC reports the same dialed number as well as a sole new call.
            fields = next(csv.reader([row.partition(':')[2].strip()],skipinitialspace=True))
            raw_number = fields[5].strip() if len(fields)>5 else ''
            number_type = int(fields[6]) if len(fields)>6 and fields[6].strip().isdigit() else None
            identity = caller_identity(raw_number, number_type)
            number = identity['number']
            if number:
                numbers[index] = number
            details[index]={'index':index,'direction':direction,'status':status,
                            'state':('active','held','dialing','alerting','incoming','waiting')[status],
                            'multiparty':bool(multiparty), **identity}
    return calls, numbers, details


def read_voice_snapshot(subscription, at_command=at):
    calls,numbers,details=read_voice_details(subscription,at_command)
    # The low-level startup and lost-response recovery path admits a single
    # ordinary call only. The controller can separately observe held/multiparty.
    if any(item['multiparty'] for item in details.values()):
        raise RuntimeError('multiparty call is not eligible for media startup')
    return calls,numbers


def read_voice_calls(subscription, at_command=at):
    return read_voice_snapshot(subscription, at_command)[0]


def load_settings(path):
    settings = json.loads(Path(path).read_text())
    if type(settings.get("schema_version")) is not int or settings["schema_version"] != 1:
        raise ValueError("lines.json requires schema_version 1")
    telephony = telephony_settings(settings)
    lines = settings.get("lines")
    if not isinstance(lines, list):
        raise ValueError("lines must be an array")
    names, subscriptions, routes = set(), set(), set()
    enabled = {}
    for line in lines:
        name = line.get("name") if isinstance(line, dict) else None
        if name not in ("sim1", "sim2") or name in names:
            raise ValueError("SIM names must be distinct sim1/sim2")
        names.add(name)
        if line.get("sip_user") != {"sim1": "5801", "sim2": "5802"}[name]:
            raise ValueError("unsupported SIP identity")
        if type(line.get("sim_present")) is not bool:
            raise ValueError("sim_present must be explicit boolean")
        resolved = effective_line_settings(line, telephony)
        if not line["sim_present"]:
            continue
        for key, minimum, maximum in (("at_sub_id", 1, 2), ("diag_radio_id", 0, 255), ("diag_rx_flags", 0, 255)):
            if type(line.get(key)) is not int or not minimum <= line[key] <= maximum:
                raise ValueError("verified AT and DIAG mappings are required")
        if type(line.get("cellular_uplink_ready")) is not bool:
            raise ValueError("cellular_uplink_ready must be explicit boolean")
        route = (line["diag_radio_id"], line["diag_rx_flags"])
        if line["at_sub_id"] in subscriptions or route in routes:
            raise ValueError("enabled SIM mappings must be distinct")
        subscriptions.add(line["at_sub_id"])
        routes.add(route)
        enabled[name] = resolved
    if names != {"sim1", "sim2"}:
        raise ValueError("both SIM identities must be declared")
    options = settings.get("call_control", {})
    if not isinstance(options, dict):
        raise ValueError("call_control must be an object")
    mode = options.get("incoming_mode", "disabled")
    if mode not in ("disabled", "full"):
        raise ValueError("incoming_mode must be disabled or full")
    outgoing = options.get("outgoing_enabled", False)
    if type(outgoing) is not bool:
        raise ValueError("outgoing_enabled must be boolean")
    return enabled, {"incoming_mode": mode, "outgoing_enabled": outgoing, "telephony": telephony}


class AMI:
    """Loopback AMI connection. Only originate, call status and hangup are used."""
    def __init__(self, credentials, on_event):
        self.credentials = credentials
        self.on_event = on_event
        self.writer = threading.Lock()
        self.pending = {}
        self.guard = threading.Lock()
        self.sock = None
        self.connected = threading.Event()
        self.stopped = threading.Event()

    @staticmethod
    def fields(packet):
        fields = {}
        for row in packet.decode("utf-8", "replace").split("\r\n"):
            if ":" in row:
                key, value = row.split(":", 1)
                fields[key] = value.strip()
        return fields

    def start(self):
        self.reader = threading.Thread(target=self.read_loop, daemon=True)
        self.reader.start()

    def read_loop(self):
        while not self.stopped.is_set():
            reader = None
            try:
                sock = socket.create_connection(("127.0.0.1", 5038), timeout=3)
                sock.settimeout(1)
                self.sock = sock
                reader = sock.makefile("rb")
                greeting = reader.readline(256)
                if not greeting.startswith(b"Asterisk Call Manager/"):
                    raise RuntimeError("invalid AMI greeting")
                # Login is sent directly; only a successful response activates events.
                self.send({"Action": "Login", "ActionID": "login",
                           "Username": self.credentials["username"],
                           "Secret": self.credentials["secret"], "Events": "call,reporting"}, require_login=False)
                packet = bytearray()
                authenticated = False
                # Buffered readers cannot resume after a socket timeout. Blocking
                # reads are interrupted by close/shutdown when the service stops.
                sock.settimeout(None)
                while not self.stopped.is_set():
                    row = reader.readline(8193)
                    if not row or len(row) > 8192:
                        raise ConnectionError("AMI disconnected or line too long")
                    packet.extend(row)
                    if len(packet) > 65536:
                        raise ValueError("AMI event too large")
                    if row == b"\r\n":
                        fields = self.fields(packet)
                        packet.clear()
                        if fields.get("ActionID") == "login":
                            if fields.get("Response") != "Success":
                                raise PermissionError("AMI authentication failed")
                            authenticated = True
                            self.connected.set()
                            continue
                        if not authenticated:
                            continue
                        if fields.get("Event"):
                            self.on_event(fields)
                        elif fields.get("Response") and fields.get("ActionID"):
                            with self.guard:
                                target = self.pending.get(fields["ActionID"])
                            if target:
                                target.put(fields)
            except Exception as error:
                if not self.stopped.is_set():
                    print(f"AMI unavailable: {error}", flush=True)
            finally:
                self.connected.clear()
                if reader:
                    reader.close()
                try:
                    if self.sock:
                        self.sock.close()
                except OSError:
                    pass
                self.sock = None
                with self.guard:
                    for target in self.pending.values():
                        target.put({"Response": "Error", "Message": "AMI disconnected"})
            self.stopped.wait(2)

    def send(self, fields, require_login=True):
        if not self.sock or (require_login and not self.connected.is_set()):
            raise ConnectionError("AMI is unavailable")
        if any("\r" in str(value) or "\n" in str(value) for value in fields.values()):
            raise ValueError("AMI header injection rejected")
        packet = "".join(f"{key}: {value}\r\n" for key, value in fields.items()) + "\r\n"
        with self.writer:
            self.sock.sendall(packet.encode())

    def action(self, fields):
        action_id = fields.get("ActionID", str(uuid.uuid4()))
        target = queue.Queue()
        with self.guard:
            self.pending[action_id] = target
        try:
            self.send(dict(fields, ActionID=action_id))
            response = target.get(timeout=5)
            if response.get("Response") != "Success":
                raise RuntimeError(response.get("Message", "AMI action rejected"))
            return response
        finally:
            with self.guard:
                self.pending.pop(action_id, None)

    def close(self):
        self.stopped.set()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if hasattr(self, "reader"):
            self.reader.join(timeout=5)


@dataclass
class Session:
    token: str
    line: dict
    direction: str
    mode: str
    lock_file: object
    call_index: int | None = None
    number: str | None = None
    phase: str = "ringing"
    channel: str | None = None
    sip_attached: bool = False
    media_claimed: bool = False
    media_started: bool = False
    owns_cellular: bool = False
    mutation_attempted: bool = False
    ended: bool = False
    error: str | None = None
    created: float = field(default_factory=time.monotonic)
    ready_at: float | None = None
    active_at: float | None = None
    missing: int = 0
    status_failures: int = 0
    cellular_details: dict = field(default_factory=dict)
    caller_evidence: dict = field(default_factory=dict)
    state_history: list = field(default_factory=list)
    sip_held: bool = False
    sip_hold_changed_at: float | None = None
    sip_quality: dict = field(default_factory=dict)


def rtcp_observation(event, previous=None):
    """Bounded numeric RTCP evidence for the fixed PCMA/8 kHz SIP leg.

    Sent reports describe the PBX's received RTP; received reports describe
    what the SIP client received. Missing/multi-stream evidence stays unknown.
    No voice, address, caller name or raw AMI body is retained.
    """
    if event.get('Event') not in ('RTCPSent','RTCPReceived'):return None
    def number(key,minimum=0,maximum=2**32-1):
        raw=event.get(key)
        if not isinstance(raw,str) or len(raw)>40 or not re.fullmatch(r'-?\d+(?:\.\d+)?',raw):return None
        value=float(raw)
        return value if minimum<=value<=maximum else None
    reports=number('ReportCount',0,31)
    if reports!=1:return None
    # Asterisk 22 emits the SSRC as 0x%.8x, not a decimal counter.
    source_text=event.get('Report0SourceSSRC','')
    source=(int(source_text,16) if isinstance(source_text,str) and
            re.fullmatch(r'0x[0-9a-fA-F]{8}',source_text) else number('Report0SourceSSRC'))
    jitter=number('Report0IAJitter')
    lost=number('Report0CumulativeLost',-(2**23),2**23-1)
    fraction=number('Report0FractionLost',0,255)
    if None in (source,jitter,lost,fraction):return None
    old=previous if previous and previous.get('source_ssrc')==source else {}
    rtt=number('RTT',0,120)
    result={'sample_time':time.time(),'source':'asterisk_rtcp',
        'direction':'cellular_to_linphone' if event['Event']=='RTCPReceived' else 'linphone_to_cellular',
        'source_ssrc':int(source),'jitter_ms':jitter/8.,'lost_packets':int(lost),
        'interval_loss_percent':fraction*100/256.,'rtt_ms':rtt*1000 if rtt is not None else None,
        'reports_observed':min(1000000000,old.get('reports_observed',0)+1)}
    result['max_jitter_ms']=max(result['jitter_ms'],old.get('max_jitter_ms',0))
    result['max_interval_loss_percent']=max(result['interval_loss_percent'],old.get('max_interval_loss_percent',0))
    return result


def sip_quality_snapshot(session):
    return [dict(value,channel=key[0]) for key,value in list(session.sip_quality.items())]


class Controller:
    def __init__(self, lines, options, ami=None, at_command=at, lock_path=CALL_LOCK,
                 backend_tx_verified=False, backend_lines=None, config_path=None):
        self.lines, self.options = lines, options
        self.options['telephony'] = telephony_settings(self.options)
        self.sim_protection = None
        self.config_path = Path(config_path) if config_path is not None else None
        self.configuration_lease = None
        self.ami = ami
        self.at_command = at_command
        self.lock_path = lock_path
        # This argument is set by an implemented and tested backend integration,
        # never by a user-controlled JSON flag or by a PCM/AMR encoder alone.
        self.backend_tx_verified = backend_tx_verified
        self.backend_lines = set(backend_lines) if backend_lines is not None else set(lines)
        self.guard = threading.RLock()
        self.current = None
        self.suppressed = set()
        self.stopped = threading.Event()
        self.wake = threading.Event()
        self.events = queue.Queue(maxsize=256)
        self.ignored_events = 0
        self.event_overflows = 0
        self.last_end = None
        self.poll_count = 0
        self.last_poll_at = None
        self.last_call_states = {}
        self.last_call_details = {}
        self.call_history = []
        self.call_journal = CallJournal()
        self.call_history = [dict(row) for row in self.call_journal.records]
        self.pending_caller_identity = {}

    def record_history(self, row):
        """Keep detailed recent metrics in RAM; persist only bounded summaries."""
        row = dict(row)
        self.call_history = [x for x in self.call_history if x.get('id') != row['id']]
        self.call_history.append(row)
        del self.call_history[:-30]
        for item in self.call_history[:-4]:
            item.pop('sip_quality', None)
            item.pop('state_history', None)
        try:
            self.call_journal.record(row)
        except Exception:
            # A full or damaged data partition must never prevent call cleanup.
            self.call_journal.error = 'history_record_failed'

    def incoming_decision(self, line, identity):
        if line['name'] == 'sim2' and self.options['telephony']['sim1_only']:
            return {'policy': 'sim1_protection', 'allowed': False,
                    'reason': 'sim2_calls_disabled'}
        return incoming_caller_decision(identity, effective_line_settings(line, self.options['telephony']))

    def reject_incoming(self, line, call_index, identity, decision):
        """Reject only a rechecked sole ringing call, before any SIP origination."""
        with open(self.lock_path, 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            observed = {name: self.calls(item) for name, item in self.lines.items()}
            if observed.get(line['name']) != [(call_index, 1, 4)] or sum(map(len, observed.values())) != 1:
                return
            identity = dict(self.last_call_details[line['name']].get(call_index, {}))
            decision = self.incoming_decision(line, identity)
            if decision['allowed']:
                return
            self.suppressed.add((line['at_sub_id'], call_index))
            rejected = False
            try:
                rejected = bool(AT_OK.search(self.at_command('ATH', line['at_sub_id'])))
            except Exception:
                pass
            self.record_history({'id': str(uuid.uuid4()), 'time': time.time(), 'line': line['name'],
                                 'direction': 'incoming', 'caller_id': identity.get('number'),
                                 'result': 'blocked' if rejected else 'blocked; modem rejection unconfirmed',
                                 'outcome': 'blocked', 'duration_seconds': 0,
                                 **caller_policy_evidence(identity, decision), 'rejected': rejected})
            try:
                self.calls(line)
            except Exception:
                pass

    def calls(self, line):
        calls,_,details=read_voice_details(line['at_sub_id'],self.at_command)
        present = {call[0] for call in calls}
        self.suppressed.difference_update({key for key in self.suppressed
                                          if key[0] == line['at_sub_id'] and key[1] not in present})
        for key in list(self.pending_caller_identity):
            if key[0] == line['at_sub_id'] and key[1] not in present:
                del self.pending_caller_identity[key]
        policy = effective_line_settings(line, self.options['telephony'])
        for value in details.values():
            value.update(caller_identity(value['raw_number'], value['number_type'],
                                         policy['country_code'], policy['national_trunk_prefix']))
        self.last_call_states[line['name']]=calls
        self.last_call_details[line['name']]=details
        return calls

    def full_allowed(self, line):
        return (self.backend_tx_verified is True and line.get("cellular_uplink_ready") is True
                and line['name'] in self.backend_lines)

    def reserve(self, line, direction, call_index=None, number=None):
        if self.current:
            raise RuntimeError("another cellular session owns the gateway")
        # Resolve before acquiring the call lock: invalid manually edited
        # services must not leak a lock or begin a cellular call.
        resolved=effective_line_settings(line, self.options['telephony'])
        lock_file = open(self.lock_path, "a")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_file.close()
            raise RuntimeError("another process owns the cellular call lock")
        session = Session(str(uuid.uuid4()), resolved, direction,
                          "full" if self.full_allowed(line) else "rx-lab",
                          lock_file, call_index=call_index, number=number)
        self.current = session
        return session

    def expire_configuration_lease(self):
        """Release only the admin lock on expiry; never issue a modem mutation."""
        lease = self.configuration_lease
        if lease and time.monotonic() >= lease['expires_at']:
            fcntl.flock(lease['lock_file'], fcntl.LOCK_UN)
            lease['lock_file'].close()
            self.configuration_lease = None
            if self.sim_protection:
                self.sim_protection.request()

    def configuration_begin(self):
        self.expire_configuration_lease()
        if self.current or self.configuration_lease:
            raise RuntimeError('gateway is busy; configuration requires idle')
        lock_file = open(self.lock_path, 'a')
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if any(self.calls(line) for line in self.lines.values()):
                raise RuntimeError('cellular call is present; configuration requires idle')
        except Exception:
            lock_file.close()
            raise
        token = str(uuid.uuid4())
        self.configuration_lease = {'uuid': token, 'expires_at': time.monotonic() + 120,
                                    'lock_file': lock_file}
        return {'uuid': token, 'expires_in_seconds': 120}

    def configuration_end(self, token, notify=True):
        self.expire_configuration_lease()
        lease = self.configuration_lease
        if not lease:
            return {'released': False}
        if token != lease['uuid']:
            raise RuntimeError('configuration lease does not match')
        fcntl.flock(lease['lock_file'], fcntl.LOCK_UN)
        lease['lock_file'].close()
        self.configuration_lease = None
        if notify and self.sim_protection:
            self.sim_protection.request()
        return {'released': True}

    def reload_settings(self, lease_token=None):
        """Reload call policy at an idle boundary; startup owns mapping/TX gates."""
        if self.config_path is None:
            raise RuntimeError('configuration path was not set at startup')
        self.expire_configuration_lease()
        if self.current:
            raise RuntimeError('a call owns the gateway; reload requires idle')
        owned_lease = self.configuration_lease
        temporary = None
        if owned_lease:
            if lease_token != owned_lease['uuid']:
                raise RuntimeError('configuration lease does not match')
        elif lease_token is not None:
            raise RuntimeError('configuration lease is absent or expired')
        else:
            temporary = self.configuration_begin()['uuid']
        try:
            lines, options = load_settings(self.config_path)
            ignored = OPERATIONAL_LINE_KEYS | {'incoming_ring_seconds', 'setup_timeout_seconds'}
            fixed = lambda source: {name: {key: value for key, value in line.items() if key not in ignored}
                                    for name, line in source.items()}
            if fixed(lines) != fixed(self.lines):
                raise RuntimeError('mapping or audio backend changes require audited startup')
            if any(self.calls(line) for line in self.lines.values()):
                raise RuntimeError('cellular call is present; reload requires idle')
            self.lines, self.options = lines, options
            if self.sim_protection:
                self.sim_protection.request()
            return {'reloaded': True, 'telephony': dict(options['telephony']),
                    'effective_lines': {name: {key: line[key] for key in sorted(ignored)}
                                        for name, line in lines.items()}}
        finally:
            if temporary:
                self.configuration_end(temporary)

    def check_other_idle(self, selected):
        for line in self.lines.values():
            if line["name"] != selected["name"] and self.calls(line):
                raise RuntimeError("the other SIM already has a voice call")

    def outgoing(self, name, number):
        if not isinstance(number, str) or not NUMBER.fullmatch(number):
            raise ValueError("number must contain 3-15 digits with optional leading +")
        with self.guard:
            self.expire_configuration_lease()
            if self.configuration_lease:
                raise RuntimeError('configuration is being applied; dialing is temporarily unavailable')
            line = self.lines.get(name)
            if not line:
                raise RuntimeError("selected SIM is absent or unverified")
            if name == 'sim2' and self.options['telephony']['sim1_only']:
                raise RuntimeError('SIM 2 calls are blocked by SIM 1 protection')
            if not self.options["outgoing_enabled"] or not self.full_allowed(line):
                raise RuntimeError("cellular TX is unverified; external dialing disabled")
            if line.get('outgoing_enabled', True) is not True:
                raise RuntimeError('outgoing calls are disabled for this SIM')
            if self.calls(line):
                raise RuntimeError("selected SIM already has a voice call")
            self.check_other_idle(line)
            session = self.reserve(line, "outgoing", number=number)
            session.phase = "await-media"
            self.record_history({'id': session.token, 'time': time.time(), 'line': name,
                                 'direction': 'outgoing', 'caller_id': number, 'result': 'in progress',
                                 'outcome': 'in_progress', 'duration_seconds': None})
            self.wake.set()
            return session

    def incoming_scan(self):
        with self.guard:
            self.expire_configuration_lease()
            if self.current or self.configuration_lease or self.options["incoming_mode"] == "disabled":
                return
            observed = {name: self.calls(line) for name, line in self.lines.items()}
            self.poll_count += 1
            self.last_poll_at = time.time()
            self.last_call_states = observed
            present = {(self.lines[name]["at_sub_id"], call[0])
                       for name, calls in observed.items() for call in calls}
            self.suppressed.intersection_update(present)
            self.pending_caller_identity = {k: v for k, v in self.pending_caller_identity.items() if k in present}
            # One incoming call across both subscriptions. Never answer call waiting.
            candidates = [(name, calls[0]) for name, calls in observed.items()
                          if len(calls) == 1 and calls[0][1:] == (1, 4)]
            if sum(len(calls) for calls in observed.values()) != 1 or len(candidates) != 1:
                return
            name, call = candidates[0]
            line = self.lines[name]
            if (line["at_sub_id"], call[0]) in self.suppressed:
                return
            if name == 'sim2' and self.options['telephony']['sim1_only']:
                identity = dict(self.last_call_details[name].get(call[0], {}))
                self.reject_incoming(line, call[0], identity, self.incoming_decision(line, identity))
                return
            if line.get('incoming_enabled', True) is not True:
                return
            effective = effective_line_settings(line, self.options['telephony'])
            identity = dict(self.last_call_details[name].get(call[0], {}))
            decision = incoming_caller_decision(identity, effective)
            if effective['incoming_caller_policy'] == 'block_es_400' and identity.get('presentation') != 'available':
                key = (line['at_sub_id'], call[0])
                started = self.pending_caller_identity.setdefault(key, time.monotonic())
                if time.monotonic() - started < 2:
                    return
            if not decision['allowed']:
                if decision['reason'] == 'caller_unavailable':
                    key = (line['at_sub_id'], call[0])
                    started = self.pending_caller_identity.setdefault(key, time.monotonic())
                    if time.monotonic() - started < 2:
                        return
                self.reject_incoming(line, call[0], identity, decision)
                return
            if self.options["incoming_mode"] == "full" and not self.full_allowed(line):
                return
            session = self.reserve(line, "incoming", call_index=call[0])
            session.cellular_details=dict(self.last_call_details[name].get(call[0],{}))
            session.caller_evidence=caller_policy_evidence(identity, decision)
            session.number = session.cellular_details.get('number')
            self.suppressed.add((line["at_sub_id"], call[0]))
            self.record_history({'id': session.token, 'time': time.time(), 'line': name,
                                 'direction': 'incoming', 'caller_id': session.cellular_details.get('number'),
                                 'result': 'in progress', 'outcome': 'in_progress', 'duration_seconds': None,
                                 **session.caller_evidence})
            print(json.dumps({"incoming_detected": True, "line": name,
                              "call_index": call[0], "session": session.token}), flush=True)
            try:
                self.ami.action({"Action": "Originate", "ActionID": session.token,
                    "Channel": f"Local/{line['sip_user']}@mudi-cellular-ring/n",
                    "ChannelId": session.token, "Context": "mudi-incoming",
                    "Exten": "s", "Priority": "1",
                    "Variable": "__MUDI_SESSION=" + session.token,
                    "Timeout": str((session.line['incoming_ring_seconds'] + session.line.get('incoming_fallback_grace_seconds',0)) * 1000), "Async": "true", "Codecs": "alaw",
                    "CallerID": f'"{session.cellular_details.get("number") or "Private caller"} / {name.upper()}" <{session.cellular_details.get("number") or "anonymous"}>'})
            except Exception:
                self.finish(session, "SIP origination failed")
                raise

    def on_event(self, event):
        # AMI responses must keep flowing while the controller holds its lock
        # during an action. Never wait for controller/AT locks on the reader.
        session = self.current
        if (session is not None and event.get('Event') in ('RTCPSent','RTCPReceived')
                and re.fullmatch(r'PJSIP/(?:580[12]|71[0-9]{2})-[a-fA-F0-9]{8,16}',event.get('Channel',''))
                and (event.get('Linkedid')==session.token or event.get('Uniqueid')==session.token
                     or event.get('Channel')==session.channel)):
            key=(event['Channel'],event['Event'])
            if key in session.sip_quality or len(session.sip_quality)<8:
                observation=rtcp_observation(event,session.sip_quality.get(key))
                if observation is not None:session.sip_quality[key]=observation
            return
        if (event.get('Event') not in ('Newchannel', 'Hangup', 'OriginateResponse', 'Hold', 'Unhold')
                or session is None or not (
                    event.get('Uniqueid') == session.token or event.get('Linkedid') == session.token
                    or event.get('ActionID') == session.token
                    or session.channel and event.get('Channel') == session.channel)):
            self.ignored_events += 1
            return
        fields = ('Event', 'Uniqueid', 'Linkedid', 'Channel', 'ActionID', 'Response', 'ChannelStateDesc')
        try:
            self.events.put_nowait({key: event[key] for key in fields if key in event})
        except queue.Full:
            # Do not silently lose a hangup/hold transition. Mark only the
            # captured owner; the monitor performs normal, verified cleanup.
            self.event_overflows += 1
            session.error = 'AMI control event queue overflow'
            session.ended = True
            self.wake.set()
        if event.get('Event') in ('Hangup','OriginateResponse','Hold','Unhold'):
            self.wake.set()

    def process_event(self, event):
        with self.guard:
            session = self.current
            if not session:
                return
            if event.get("Event") == "Newchannel" and event.get("Uniqueid") == session.token:
                session.channel = event.get("Channel")
            elif event.get("Event") == "OriginateResponse" and event.get("ActionID") == session.token:
                session.channel = event.get("Channel") or session.channel
                if event.get("Response") != "Success":
                    session.error = "SIP client unavailable, rejected or did not answer"
                    session.ended = True
            elif event.get("Event") == "Hangup" and event.get("Channel") == session.channel:
                # Do not perform slow AT transactions on the AMI reader thread.
                session.ended = True
            elif event.get('Event') in ('Hold','Unhold') and (event.get('Channel') == session.channel or
                    (session.direction=='incoming' and event.get('Linkedid')==session.token and
                     event.get('ChannelStateDesc')=='Up' and re.fullmatch(r'PJSIP/(?:580[12]|71[0-9]{2})-[a-fA-F0-9]{8,16}',event.get('Channel','')))):
                session.sip_held = event['Event'] == 'Hold'
                session.sip_hold_changed_at = time.time()
                self.record_call_state(session)

    def record_call_state(self, session):
        # Actual transitions only; bounded RAM, never periodic flash logging.
        state = {'phase': session.phase, 'sip_held': session.sip_held,
                 'cellular_state': session.cellular_details.get('state'),
                 'local_multiparty': session.cellular_details.get('multiparty')}
        if not session.state_history or any(session.state_history[-1].get(k) != v for k, v in state.items()):
            session.state_history.append(dict(time=time.time(), **state))
            del session.state_history[:-8]

    def attach_sip(self, token, channel):
        with self.guard:
            session = self.require(token)
            if session.sip_attached:
                raise RuntimeError("SIP session already attached")
            session.sip_attached = True
            session.channel = channel
            session.phase = "await-media"
            session.created = time.monotonic()
            return session

    def require(self, token):
        try:
            token = str(uuid.UUID(token))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid session UUID")
        if not self.current or self.current.token != token or self.current.ended:
            raise RuntimeError("session is absent or ended")
        return self.current

    def rpc(self, request):
        with self.guard:
            self.expire_configuration_lease()
            method = request.get("method")
            session = self.current
            if method == 'config_begin':
                return self.configuration_begin()
            if method == 'config_end':
                return self.configuration_end(request.get('uuid'))
            if method == 'reload':
                return self.reload_settings(request.get('uuid'))
            if method == "health":
                return {"incoming_mode": self.options["incoming_mode"],
                        "outgoing_enabled": self.options["outgoing_enabled"],
                        "backend_tx_verified": self.backend_tx_verified,
                        "telephony": dict(self.options['telephony']),
                        "sim_protection": self.sim_protection.view() if self.sim_protection else {'phase':'not_started', 'enabled':self.options['telephony']['sim1_only']},
                        "configuration_busy": self.configuration_lease is not None,
                        "ami_connected": bool(self.ami and self.ami.connected.is_set()),
                        "ami_event_queue": self.events.qsize(),
                        "ami_ignored_events": self.ignored_events,
                        "ami_event_overflows": self.event_overflows,
                        "poll_count": self.poll_count, "last_poll_at": self.last_poll_at,
                        "last_call_states": self.last_call_states,
                        "last_call_details": self.last_call_details,
                        "call_history": [dict(item) for item in self.call_history],
                        "call_history_storage": self.call_journal.status(),
                        "session": ({"uuid": session.token, "line": session.line["name"],
                                     "phase": session.phase, "media_claimed": session.media_claimed,
                                     "media_started": session.media_started,
                                     "owns_cellular": session.owns_cellular,
                                     "direction":session.direction,
                                     "sip_held":session.sip_held,
                                     "sip_hold_changed_at":session.sip_hold_changed_at,
                                     "sip_quality":sip_quality_snapshot(session),
                                     "maximum_call_seconds":session.line['maximum_call_seconds'],
                                     "number":session.number or session.cellular_details.get('number'),
                                     "cellular":session.cellular_details,
                                     "state_history":[dict(item) for item in session.state_history],
                                     "remote_conference": "not_observable"} if session else None)}
            if method in ("status", "release") and (not session or session.token != request.get("uuid") or session.ended):
                if method == "release":
                    return {"released": False}
                error = self.last_end[1] if self.last_end and self.last_end[0] == request.get("uuid") else None
                return {"ended": True, "active": False, "error": error}
            session = self.require(request.get("uuid"))
            if method == "claim":
                if not session.sip_attached or session.media_claimed:
                    raise RuntimeError("SIP not attached or media already claimed")
                session.media_claimed = True
                return {"line": dict(session.line), "direction": session.direction,
                        "state": session.phase, "rx_only": session.mode == "rx-lab"}
            if method == "ready":
                if not session.media_claimed or session.phase != "await-media":
                    raise RuntimeError("media was not claimed or ready already handled")
                self.check_other_idle(session.line)
                calls = self.calls(session.line)
                if session.direction == "incoming":
                    if calls != [(session.call_index, 1, 4)]:
                        raise RuntimeError("incoming call disappeared or ownership changed")
                    session.mutation_attempted = True
                    if not AT_OK.search(self.at_command("ATA", session.line["at_sub_id"])):
                        raise RuntimeError("ATA did not return OK")
                    session.active_at = time.monotonic()
                else:
                    if not self.full_allowed(session.line) or calls:
                        raise RuntimeError("TX unavailable or selected SIM no longer idle")
                    session.mutation_attempted = True
                    if not AT_OK.search(self.at_command(f"ATD{session.number};", session.line["at_sub_id"])):
                        raise RuntimeError("ATD did not return OK")
                session.owns_cellular = True
                if session.direction == "outgoing":
                    # Capture the new call index before returning readiness. An
                    # immediate SIP hangup must still be able to clean up ATD.
                    calls = self.calls(session.line)
                    if len(calls) == 1 and calls[0][1] == 0 and calls[0][2] in (0, 2, 3):
                        session.call_index = calls[0][0]
                session.ready_at = time.monotonic()
                session.phase = "connecting"
                return {"started": True, "direction": session.direction, "rx_only": session.mode == "rx-lab"}
            if method == "media_started":
                if not session.media_claimed or not session.owns_cellular or session.phase not in ("active", "held"):
                    raise RuntimeError("cellular session is not ready for PCM")
                session.media_started = True
                return {"media_started": True}
            if method == "media_failed":
                if not session.media_claimed:
                    raise RuntimeError("cellular media has not been claimed")
                stage = request.get('failure_stage', 'unspecified')
                if not isinstance(stage, str) or stage not in FAILURE_LABELS:
                    raise ValueError('unknown media failure stage')
                session.error = session.error or FAILURE_LABELS[stage]
                return {"media_failed": True}
            if method == "status":
                return {"ended": session.ended, "active": session.phase == "active",
                        "media_started": session.media_started,
                        "alerting": session.phase == "alerting",
                        "state": session.phase, "error": session.error,
                        "line": session.line['name'], "at_sub_id": session.line['at_sub_id'],
                        "direction": session.direction, "call_index": session.call_index,
                        "media_claimed": session.media_claimed,
                        "sip_held": session.sip_held,
                        "cellular":session.cellular_details}
            if method == "release":
                self.finish(session)
                return {"released": True}
            raise ValueError("unknown control method")

    def monitor(self):
        for _ in range(256):
            try:
                self.process_event(self.events.get_nowait())
            except queue.Empty:
                break
        if not self.events.empty():
            self.wake.set()
        with self.guard:
            self.expire_configuration_lease()
            session = self.current
            if not session:
                return
            if session.ended:
                self.finish(session)
                return
            age = time.monotonic() - session.created
            maximum=session.line['maximum_call_seconds']
            limit = (session.line['incoming_ring_seconds'] + session.line.get('incoming_fallback_grace_seconds',0)) if session.phase == "ringing" else session.line['setup_timeout_seconds'] if session.phase == "await-media" else None
            if limit is not None and age > limit:
                self.finish(session, "session timed out")
                return
            if maximum and session.active_at is not None and time.monotonic() - session.active_at >= maximum:
                self.finish(session, 'maximum call duration reached')
                return
            try:
                calls = self.calls(session.line)
            except Exception as error:
                session.status_failures += 1
                if session.status_failures >= 3:
                    self.finish(session, str(error))
                return
            session.status_failures = 0
            if session.direction == "outgoing" and not session.mutation_attempted:
                # Audio preparation intentionally precedes ATD. An empty CLCC
                # list is expected here, not evidence of a cellular hangup.
                if calls:
                    self.finish(session, "selected SIM became busy before dialing")
                return
            if session.direction == "outgoing" and session.owns_cellular and session.call_index is None:
                if len(calls) == 1 and calls[0][1] == 0 and calls[0][2] in (0, 2, 3):
                    session.call_index = calls[0][0]
                elif calls:
                    self.finish(session, "outgoing call ownership ambiguous")
                    return
            matches = [call for call in calls if call[0] == session.call_index]
            if not matches:
                # ATD can precede CLCC appearance. Allow a bounded setup interval.
                if session.direction == "outgoing" and session.call_index is None and session.ready_at and time.monotonic() - session.ready_at < 10:
                    return
                session.missing += 1
                if session.missing >= 2:
                    self.finish(session, "cellular call ended")
                return
            session.missing = 0
            expected_direction = 1 if session.direction == "incoming" else 0
            session.cellular_details=dict(self.last_call_details.get(session.line['name'],{}).get(session.call_index,{}))
            others=[call for call in calls if call[0]!=session.call_index]
            session.cellular_details['waiting_calls']=[call[0] for call in others if call[2]==5]
            if matches[0][1] != expected_direction or any(call[2]!=5 for call in others):
                self.finish(session, "call ownership changed")
            elif matches[0][2] == 0 and session.owns_cellular:
                session.phase = "active"
                if session.active_at is None:
                    session.active_at = time.monotonic()
            elif matches[0][2] == 1 and session.owns_cellular:
                session.phase = "held"
                if session.active_at is None:
                    session.active_at = time.monotonic()
            elif session.owns_cellular and session.ready_at and time.monotonic() - session.ready_at > session.line['setup_timeout_seconds'] and session.phase != "active":
                self.finish(session, "cellular setup timed out")
            elif matches[0][2] == 3 and session.owns_cellular:
                session.phase = "alerting"
            if self.current is session:
                self.record_call_state(session)

    def finish(self, session, error=None):
        """Hang up only an exact owned single call, then release global ownership."""
        with self.guard:
            if self.current is not session:
                return
            ended_at, ended_epoch = time.monotonic(), time.time()
            session.ended = True
            session.error = error or session.error
            if session.mutation_attempted and (not session.owns_cellular or session.call_index is None):
                try:
                    calls, numbers = read_voice_snapshot(session.line["at_sub_id"], self.at_command)
                    if (session.direction == "incoming" and
                            calls == [(session.call_index, 1, 0)]):
                        session.owns_cellular = True
                    elif (session.direction == "outgoing" and len(calls) == 1 and
                            calls[0][1] == 0 and calls[0][2] in (0, 2, 3) and
                            numbers.get(calls[0][0], "").lstrip("+") == (session.number or "").lstrip("+")):
                        session.call_index = calls[0][0]
                        session.owns_cellular = True
                    elif calls:
                        session.error = "lost AT response: ownership unconfirmed; automatic ATH skipped"
                except Exception as failure:
                    session.error = f"lost AT response: ownership unavailable; automatic ATH skipped: {failure}"
            if session.owns_cellular:
                try:
                    calls = self.calls(session.line)
                    direction = 1 if session.direction == "incoming" else 0
                    if (session.call_index is not None and len(calls) == 1 and
                            calls[0][0] == session.call_index and calls[0][1] == direction and
                            calls[0][2] in (0, 1, 2, 3)):
                        if not AT_OK.search(self.at_command("ATH", session.line["at_sub_id"])):
                            session.error = "owned ATH did not return OK"
                    elif calls:
                        session.error = "automatic ATH skipped: call ownership ambiguous"
                except Exception as failure:
                    session.error = f"automatic ATH skipped: {failure}"
            if session.channel and self.ami:
                try:
                    self.ami.action({"Action": "Hangup", "Channel": session.channel})
                except Exception:
                    pass
            print(json.dumps({"call_session": session.token, "line": session.line["name"],
                              "direction": session.direction, "mode": session.mode,
                              "ended": True, "error": session.error}), flush=True)
            fcntl.flock(session.lock_file, fcntl.LOCK_UN)
            session.lock_file.close()
            self.last_end = (session.token, session.error)
            self.current = None
            if self.sim_protection:
                self.sim_protection.request()
            self.record_history({
                'id': session.token,
                'time': ended_epoch, 'direction': session.direction, 'line': session.line['name'],
                'caller_id': session.number or session.cellular_details.get('number'),
                'result': str(session.error or 'ended')[:512],
                'state_history': [dict(item) for item in session.state_history],
                'sip_quality': sip_quality_snapshot(session),
                'media_started': session.media_started,
                'duration_seconds': round(max(0, ended_at - session.active_at), 1) if session.active_at is not None else 0,
                'outcome': 'answered' if session.active_at is not None else 'missed' if session.direction == 'incoming' else 'failed',
                **session.caller_evidence,
            })

    def run(self):
        failures = 0
        while not self.stopped.is_set():
            self.wake.clear()
            try:
                self.monitor()
                self.incoming_scan()
                failures = 0
            except Exception as error:
                failures += 1
                # Keep a failing modem from causing an AT/process/log storm.
                if failures == 1 or failures % 30 == 0:
                    print(f"Call polling unavailable: {error}", flush=True)
            if not self.stopped.is_set():
                self.wake.wait(self.poll_interval(failures))

    def poll_interval(self, failures=0):
        # Preserve in-call supervision and the entire PCM/TTR schedule.
        if self.current:
            return 0.75
        return min(15.0, 2.0 * 2 ** min(failures, 3))

    def stop(self):
        self.stopped.set()
        self.wake.set()
        with self.guard:
            if self.current:
                self.finish(self.current, "controller stopped")
            if self.configuration_lease:
                self.configuration_end(self.configuration_lease['uuid'])
        if self.sim_protection:
            self.sim_protection.stop()
            self.sim_protection = None


class AGIDisconnected(ConnectionError):
    pass


class AGI:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.environment = {}
        for _ in range(100):
            row = self.reader.readline(8193)
            if not row or len(row) > 8192:
                raise AGIDisconnected("AGI greeting missing")
            if row in (b"\n", b"\r\n"):
                break
            key, separator, value = row.decode("utf-8", "replace").partition(":")
            if not separator:
                raise ValueError("invalid AGI environment")
            self.environment[key] = value.strip()
        else:
            raise ValueError("AGI environment too long")

    def command(self, command):
        if "\r" in command or "\n" in command:
            raise ValueError("AGI command injection rejected")
        self.writer.write((command + "\n").encode())
        self.writer.flush()
        while True:
            row = self.reader.readline(8193)
            if not row or len(row) > 8192 or row.strip() == b"HANGUP":
                raise AGIDisconnected("SIP channel disconnected")
            match = re.match(rb"200 result=(-?\d+)", row)
            if match:
                result = int(match[1])
                if result < 0:
                    raise AGIDisconnected("AGI channel/app failed")
                return result
            if row.startswith((b"510", b"511", b"520")):
                raise RuntimeError("AGI command was rejected")


class ThreadedTCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class ThreadedUnix(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def verify_agi_channel(ami, environment):
    """Confirm the claimed channel using the independently authenticated AMI.

    A TCP loopback client can invent FastAGI environment strings. Only fixed
    built-in variables are queried, never expressions supplied by that client.
    Reads happen once at admission; no media or idle polling is added.
    """
    patterns = {
        'agi_channel': r'[A-Za-z0-9_./@;+-]{1,160}',
        'agi_uniqueid': r'[A-Za-z0-9_.-]{1,149}(?:;2)?',
        'agi_context': r'[A-Za-z0-9_.-]{1,80}',
        'agi_extension': r'[A-Za-z0-9_+*#.-]{1,80}',
        'agi_network_script': r'[A-Za-z0-9_./-]{1,160}',
    }
    if not isinstance(environment, dict) or any(
            not isinstance(environment.get(key), str) or
            not re.fullmatch(pattern, environment[key]) for key, pattern in patterns.items()):
        raise PermissionError('Incomplete or invalid AGI channel identity')
    channel = environment['agi_channel']
    # Asterisk derives the second Local leg's uniqueid as ChannelId + ';2'.
    # Permit that suffix only on the matching channel side, while retaining
    # the independent live AMI identity checks below.
    if ';' in environment['agi_uniqueid'] and not (channel.startswith('Local/') and channel.endswith(';2')):
        raise PermissionError('Local peer identity requires the second Local channel leg')
    expected = (
        ('CHANNEL', environment['agi_channel']),
        ('UNIQUEID', environment['agi_uniqueid']),
        ('CONTEXT', environment['agi_context']),
        ('EXTEN', environment['agi_extension']),
        ('CHANNEL(appname)', 'AGI'),
        ('CHANNEL(appdata)', FASTAGI_BASE_URI + environment['agi_network_script']),
        ('UNIQUEID', environment['agi_uniqueid']),
    )
    for variable, value in expected:
        response = ami.action({'Action': 'Getvar', 'Channel': channel, 'Variable': variable})
        if (not isinstance(response, dict) or response.get('Response') != 'Success'
                or response.get('Variable') != variable
                or response.get('Value') != value):
            raise PermissionError('Live Asterisk channel does not confirm AGI identity')


def server_classes(controller):
    class FastAGI(socketserver.StreamRequestHandler):
        def handle(self):
            session = None
            try:
                self.request.settimeout(8)
                agi = AGI(self.rfile, self.wfile)
                route = agi.environment.get("agi_network_script", "")
                channel = agi.environment.get("agi_channel", "")
                verify_agi_channel(controller.ami, agi.environment)
                if not channel.startswith("PJSIP/") and not (route.startswith("incoming/") and
                        re.fullmatch(r"Local/580[12]@mudi-cellular-ring-[a-fA-F0-9]{8,16};1", channel)):
                    raise ValueError("only authenticated PJSIP or exact incoming Local channels are permitted")
                if route.startswith("incoming/"):
                    token = route.removeprefix("incoming/")
                    # The UUID is also assigned as AMI ChannelId, preventing an
                    # unrelated local AGI request from attaching to a pending ring.
                    if (agi.environment.get("agi_uniqueid") != token
                            or agi.environment.get("agi_context") != "mudi-incoming"):
                        raise ValueError("incoming channel identity does not match")
                    pending=controller.require(token)
                    if channel.startswith("Local/") and not channel.startswith("Local/"+pending.line["sip_user"]+"@"):
                        raise ValueError("incoming Local line differs")
                    session = controller.attach_sip(token, channel)
                elif route in ("outgoing/sim1", "outgoing/sim2"):
                    name = route.rsplit("/", 1)[1]
                    if agi.environment.get("agi_context") != "from-" + name and not (agi.environment.get("agi_context")=="mudi-emergency" and agi.environment.get("agi_extension")=="112"):
                        raise ValueError("outgoing SIM does not match authenticated context")
                    number = agi.environment.get("agi_extension", "")
                    session = controller.outgoing(name, number)
                    controller.attach_sip(session.token, channel)
                else:
                    raise ValueError("unknown AGI route")
                agi.command("ANSWER")
                # Reorder and pace SIP microphone RTP before AudioSocket turns
                # it into timestamp-free PCM. This is separate from DSP TTR.
                apply_sip_jitterbuffer(agi, session.line['sip_jitterbuffer_profile'])
                # AudioSocket EXEC lasts the call. The controller monitor cancels
                # channel and cellular call on timeout; AGI must allow long replies.
                self.request.settimeout(None)
                agi.command(f"EXEC AudioSocket {session.token},127.0.0.1:9092")
            except Exception as error:
                print(f"Call AGI ended: {error}", flush=True)
                try:
                    if 'agi' in locals():
                        self.request.settimeout(3)
                        agi.command("EXEC Hangup 58")
                except Exception:
                    pass
            finally:
                if session:
                    controller.finish(session)

    class Control(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(10)
            try:
                row = self.rfile.readline(8193)
                if not row or len(row) > 8192:
                    raise ValueError("control request is empty or too large")
                request = json.loads(row)
                if not isinstance(request, dict):
                    raise ValueError("control request must be an object")
                response = {"ok": True, **controller.rpc(request)}
            except Exception as error:
                response = {"ok": False, "error": str(error)}
            self.wfile.write((json.dumps(response) + "\n").encode())

    return FastAGI, Control


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/mudi7-voip/lines.json"))
    parser.add_argument("--credentials", type=Path, default=Path("/etc/mudi7-voip/controller-credentials.json"))
    parser.add_argument("--check", action="store_true", help="validate local files without AT, calls or listeners")
    parser.add_argument('--experimental-owned-voice', action='store_true',
                        help='use the audited, audible SIM1 PCM/TTR backend')
    args = parser.parse_args()
    lines, options = load_settings(args.config)
    credentials = json.loads(args.credentials.read_text())
    if (credentials.get("username") != "mudi-controller" or not isinstance(credentials.get("secret"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", credentials["secret"])):
        parser.error("invalid controller credentials")
    backend_verified = False
    backend_lines = set()
    if args.experimental_owned_voice and not args.check:
        from owned_voice_media import preflight, verified_line
        preflight()
        backend_lines = {name for name,line in lines.items() if verified_line(line)}
        if not backend_lines or backend_lines != set(lines):
            parser.error('all enabled SIMs require the documented PCM routes')
        backend_verified = True
    if args.check:
        print(json.dumps({"lines": sorted(lines), **options, "backend_tx_verified": backend_verified,
                          "backend_lines":sorted(backend_lines)}))
        return
    if not backend_verified:
        parser.error('the cellular PCM backend must be selected before running the controller')
    controller = Controller(lines, options, backend_tx_verified=backend_verified,
                            backend_lines=backend_lines, config_path=args.config)
    ami = AMI(credentials, controller.on_event)
    controller.ami = ami
    FastAGI, Control = server_classes(controller)
    # A singleton flock distinguishes an abandoned UNIX socket after a crash
    # from a running controller. Refuse symlinks/non-sockets before removal.
    singleton = open("/tmp/mudi7-voip/controller.lock", "a")
    try:
        fcntl.flock(singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        parser.error("another controller process is running")
    if os.path.lexists(CONTROL_SOCKET):
        existing = os.lstat(CONTROL_SOCKET)
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
            parser.error("control socket path is not an owned UNIX socket")
        Path(CONTROL_SOCKET).unlink()
    with ThreadedTCP(("127.0.0.1", 9093), FastAGI) as agi_server:
        previous_umask = os.umask(0o177)
        try:
            rpc_server = ThreadedUnix(CONTROL_SOCKET, Control)
        finally:
            os.umask(previous_umask)
        try:
            os.chmod(CONTROL_SOCKET, 0o600)
            ami.start()
            threads = [threading.Thread(target=server.serve_forever, daemon=True)
                       for server in (agi_server, rpc_server)]
            for thread in threads:
                thread.start()
            def stop(*_):
                controller.stopped.set()
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            print(f"Call controller ready: incoming={options['incoming_mode']}; outgoing={options['outgoing_enabled']}; backend_tx_verified={backend_verified}", flush=True)
            controller.run()
        finally:
            controller.stop()
            for server in (agi_server, rpc_server):
                server.shutdown()
                server.server_close()
            ami.close()
            Path(CONTROL_SOCKET).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
