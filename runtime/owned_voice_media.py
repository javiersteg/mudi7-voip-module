# SPDX-License-Identifier: MIT
"""Experimental SIM1 AudioSocket adapter for the audibly verified PCM/TTR route.

The feature is selected by an explicit daemon CLI option. It is limited to
the audited kernel, module and SIM mapping; it cannot be enabled by a JSON
uplink flag alone. The call controller remains the only ATA/ATD/ATH owner.
"""
import fcntl
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from pcm_framing import PcmPlayoutClock, RxStreamDecoder, RX_PLAYOUT_PROFILES
from pcm_rx_quality import ElasticPcmPlayoutBuffer
from owned_voice_routes import mapped_route, owner_route
from cellular_observation import observe as observe_radio

ROOT = Path(__file__).resolve().parent
RAM_STATE_ROOT = Path('/tmp/mudi7-voip/sessions')
BLOCKED = RAM_STATE_ROOT.parent / 'unsafe-cleanup.json'


def preflight():
    from target import validate_target
    from pcm_rates import native_library
    from pcm_rx_quality import native_library as rx_library
    validate_target()
    native_library()
    rx_library()
    if BLOCKED.exists():
        raise RuntimeError('previous DMA cleanup was ambiguous; a normal router reboot is required')
    return True


def verified_line(line):
    return mapped_route(line) is not None


def validate_start_calls(calls, owner):
    """Before any DMA, admit only the controller's exact selected SIM1 call."""
    owner_route(owner)
    if (owner.get('ended') or
            owner.get('state')!='await-media' or owner.get('media_claimed') is not True):
        raise RuntimeError('managed cellular media ownership is absent or changed')
    if owner.get('direction')=='outgoing' and not calls and owner.get('call_index') is None:
        return
    if (owner.get('direction')=='incoming' and owner.get('call_index') is not None and
            calls==[(owner['call_index'],1,4)]):
        return
    raise RuntimeError('selected cellular call differs from controller ownership')


def initial_pcm_rate(managed):
    line=managed['line']
    rate=line.get('owned_initial_pcm_rate',8000)
    if managed.get('direction')=='incoming':
        rate=line.get('owned_incoming_pcm_rate',rate)
    if type(rate) is not int or rate not in (8000,16000):
        raise RuntimeError('invalid initial native PCM rate')
    return rate


def maximum_call_seconds(line):
    value=line.get('maximum_call_seconds',0)
    if type(value) is not int or not 0<=value<=86400:
        raise ValueError('maximum_call_seconds must be 0 (unlimited) or 1..86400')
    return value


def prune_completed_sessions(root, current, keep=8):
    """Bound RAM reports only; never erase incomplete/blocked or flash evidence."""
    root=Path(root)
    if root != RAM_STATE_ROOT or root.is_symlink():
        return
    completed=[]
    for path in root.glob('owned-voice-*'):
        if path == current or path.is_symlink() or not path.is_dir():continue
        try:
            report=json.loads((path/'media.json').read_text())
            if report.get('cleanup_confirmed') is True:
                completed.append(path)
        except (OSError,ValueError):continue
    for path in sorted(completed,key=lambda p:p.stat().st_mtime,reverse=True)[max(0,keep-1):]:
        shutil.rmtree(path)


def serve(connection, args, managed):
    if managed.get('rx_only') is not False or not verified_line(managed.get('line',{})):
        raise RuntimeError('owned voice requires a pinned mapping and explicit SIM2 trial opt-in')
    initial_rate=initial_pcm_rate(managed)
    maximum=maximum_call_seconds(managed['line'])
    preflight()
    state = args.state / ('owned-voice-'+str(connection.identity))
    state.mkdir(mode=0o700, parents=True, exist_ok=False)
    graph_lock = open('/tmp/mudi7-voip/gpr.lock','a')
    parent = child = process = log = None
    loaded = False
    threads = []
    finished = threading.Event()
    active_media = threading.Event()
    counters = {'rx_frames':0, 'rx_silence':0, 'rx_old_dropped':0, 'microphone_bytes':0}
    rx_profile=managed['line'].get('rx_playout_profile') or 'robust'
    rx_options=RX_PLAYOUT_PROFILES[rx_profile]
    received = ElasticPcmPlayoutBuffer(adaptive=True, **rx_options)
    playout_clock = None
    rx_stream = RxStreamDecoder()
    report = {'rx_playout_profile':rx_profile, 'experimental_backend':'owned-'+managed['line']['name']+'-pcm-ttr', 'state':str(state)}
    radio_samples=[]
    report['radio_observations']=radio_samples
    try:
        fcntl.flock(graph_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if Path('/sys/module/mudi_audio_shared').exists() or Path('/dev/mudi_audio_shared').exists():
            raise RuntimeError('owned DMA driver already has an owner')
        result = subprocess.run(['insmod',str(ROOT/'pcm/kernel/mudi_audio_shared.ko')],
                                capture_output=True,text=True,timeout=12)
        loaded = Path('/sys/module/mudi_audio_shared').exists()
        if result.returncode or not loaded:
            raise RuntimeError('owned DMA driver load failed: '+result.stderr)
        parent, child = socket.socketpair()
        parent.settimeout(.2)
        log = (state/'worker.log').open('wb')
        env = dict(os.environ, MUDI_VOICE_STATE=str(state), PYTHONDONTWRITEBYTECODE='1')
        command = [sys.executable, str(ROOT/'pcm/owned_voice_worker.py'),
                   '--initial-pcm-rate', str(initial_rate),
                   '--maximum-call-seconds', str(maximum),
                   '--managed-session', str(connection.identity), '--media-fd', str(child.fileno())]
        process = subprocess.Popen(command,
            pass_fds=(child.fileno(),),stdout=log,stderr=log,env=env)
        child.close(); child = None
        connection.forward_microphone = True
        def microphone():
            try:
                while connection.alive() and not finished.is_set():
                    try:
                        frame = connection.audio.get(timeout=.1)
                    except queue.Empty:
                        continue
                    parent.sendall(frame)
                    counters['microphone_bytes'] += len(frame)
            except OSError:
                finished.set()

        def speaker():
            try:
                while not finished.is_set():
                    try:
                        data = parent.recv(8192)
                    except socket.timeout:
                        continue
                    if not data:
                        rx_stream.finish()
                        break
                    for kind, payload in rx_stream.feed(data):
                        if kind == 'audio':
                            received.put(payload)
                        else:
                            received.mark(kind, payload)
                            if kind=='active':
                                from call_control_client import control
                                if control('media_started',connection.identity).get('media_started') is not True:
                                    raise RuntimeError('controller refused PCM readiness')
                                active_media.set()
            except OSError:
                pass
            except (ValueError,RuntimeError) as error:
                report['rx_stream_error']=str(error)
            finally:
                if received.phase == 'active':
                    received.mark('ended', time.monotonic())
                    report['rx_end_marker_missing']=True
                finished.set()

        def radio_observer():
            # Four bounded snapshots at most; no extra idle polling, DSP
            # tracing, subscriber identifiers or per-frame flash writes.
            sub=managed['line']['at_sub_id']
            def sample(phase):
                if finished.is_set():return
                row=observe_radio(sub,stopped=finished.is_set);row['phase']=phase
                radio_samples.append(row)
            sample('setup')
            while not active_media.wait(.2):
                if finished.is_set():return
            sample('active')
            for delay,phase in ((15,'active+15s'),(30,'active+45s')):
                if finished.wait(delay):return
                sample(phase)

        targets=(microphone,speaker,radio_observer)
        for target in targets:
            worker = threading.Thread(target=target,daemon=True,
                                      name='radio-observer' if target is radio_observer else target.__name__)
            threads.append(worker); worker.start()
        playout_clock=PcmPlayoutClock(time.monotonic())
        deadline=time.monotonic()+maximum+110 if maximum else None
        while connection.alive() and not finished.is_set() and process.poll() is None:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError('owned media lifetime exceeded')
            time.sleep(playout_clock.delay(time.monotonic()))
            frame,kind=received.take()
            key='rx_frames' if kind=='audio' else 'rx_concealed' if kind=='concealment' else 'rx_silence'
            counters[key]=counters.get(key,0)+1
            send_started=time.monotonic()
            connection.send(frame)
            now=time.monotonic()
            counters['audiosocket_send_max_ms']=max(counters.get('audiosocket_send_max_ms',0.),(now-send_started)*1000)
            playout_clock.sent(now, received.phase)
    except Exception as error:
        report['error']=str(error)
        raise
    finally:
        connection.forward_microphone = False
        finished.set()
        if parent is not None:
            try: parent.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            parent.close()
        if child is not None: child.close()
        for worker in threads: worker.join(timeout=3.2 if worker.name=='radio-observer' else 1)
        if process is not None:
            try: report['worker_returncode']=process.wait(timeout=55)
            except subprocess.TimeoutExpired:
                process.terminate()
                try: report['worker_returncode']=process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    report['worker_cleanup_timeout']=True
        if log is not None: log.close()
        clean = False
        result_path=state/'result.json'
        if result_path.exists():
            try:
                result=json.loads(result_path.read_text())
                clean=all(result.get(k) is True for k in
                    ('graph_closed','buffer_unmapped','dma_unshared','endpoint_restored'))
                if result.get('resource_allocation_attempted') is False and not result.get('ids'):
                    # No RPMSG binding or DMA allocation exists in this path.
                    clean=True
                report['worker_control_verified']=result.get('control_verified')
                report['pcm_frames_consumed']=result.get('call',{}).get('pcm_frames_consumed',0)
            except (OSError,ValueError,AttributeError) as error:
                report['worker_result_error']=str(error)
        if loaded and clean:
            result=subprocess.run(['rmmod','mudi_audio_shared'],capture_output=True,text=True,timeout=12)
            report['driver_unload_returncode']=result.returncode
            clean=result.returncode == 0 and not Path('/sys/module/mudi_audio_shared').exists()
        elif loaded and process is None:
            result=subprocess.run(['rmmod','mudi_audio_shared'],capture_output=True,text=True,timeout=12)
            clean=result.returncode == 0
        if loaded and not clean:
            BLOCKED.write_text(json.dumps(report)+'\n')
        rx_playout=received.snapshot()
        counters['rx_old_dropped']=rx_playout['counters'].get('old_frames_dropped',0)
        report.update(cleanup_confirmed=clean, counters=counters, rx_playout=rx_playout,
                      rx_playout_clock=playout_clock.snapshot() if playout_clock else None,
                      rx_stream={'version':1,'phase':rx_stream.phase},
                      audiosocket_counters=dict(connection.counters))
        (state/'media.json').write_text(json.dumps(report,indent=2)+'\n')
        prune_completed_sessions(args.state,state)
        graph_lock.close()
