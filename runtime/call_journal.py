"""Bounded private call summaries; no polling writes, signaling traces or audio."""
import json
import math
import os
from pathlib import Path
import stat
import tempfile

LIMIT = 30
MAX_BYTES = 49152
FIELDS = ('id', 'time', 'started_at', 'direction', 'line', 'caller_id', 'result',
          'outcome', 'duration_seconds', 'policy', 'reason', 'rejected',
          'caller_number_type', 'caller_normalization')


def summary(row):
    if not isinstance(row, dict):
        raise ValueError('invalid record')
    out = {k: row[k] for k in FIELDS if k in row}
    for name, size in (('id', 64), ('caller_id', 24), ('result', 160), ('reason', 64),
                       ('policy', 32), ('outcome', 48), ('caller_normalization', 48)):
        if out.get(name) is not None:
            value = out[name]
            if not isinstance(value, str) or any(ord(c) < 32 for c in value) or len(value) > size:
                raise ValueError('invalid record text')
    if not out.get('id') or out.get('direction') not in ('incoming', 'outgoing') or out.get('line') not in ('sim1', 'sim2'):
        raise ValueError('invalid record identity')
    for key in ('time', 'started_at', 'duration_seconds'):
        value = out.get(key)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError('invalid record time')
    if type(out.get('time')) not in (int, float):
        raise ValueError('missing record time')
    if 'rejected' in out and type(out['rejected']) is not bool:
        raise ValueError('invalid rejection result')
    kind = out.get('caller_number_type')
    if kind is not None and (type(kind) is not int or not 0 <= kind <= 255):
        raise ValueError('invalid caller number type')
    return out


class CallJournal:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self.records = []
        self.error = None
        self.loaded = False
        if self.path is not None:
            self._load()

    def _load(self):
        try:
            if self.path.parent.is_symlink():
                raise ValueError('unsafe directory')
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_BYTES:
                    raise ValueError('unsafe file')
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError('oversize file')
            data = json.loads(raw)
            if not isinstance(data, dict) or set(data) != {'schema', 'records'} or type(data['schema']) is not int or data['schema'] != 1:
                raise ValueError('invalid format')
            if not isinstance(data['records'], list) or len(data['records']) > LIMIT:
                raise ValueError('invalid retention')
            records = [summary(row) for row in data['records']]
            if len({row['id'] for row in records}) != len(records):
                raise ValueError('duplicate call')
            self.records = records
            self.loaded = True
            for row in self.records:
                if row.get('outcome') == 'in_progress':
                    row.update(outcome='unknown_after_restart', result='controller restarted before final result',
                               duration_seconds=None)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            self.error = 'history_read_failed'

    def record(self, row):
        row = dict(row)
        if isinstance(row.get('result'), str):
            row['result'] = ''.join(c for c in row['result'] if ord(c) >= 32)[:160]
        clean = summary(row)
        self.records = [x for x in self.records if x['id'] != clean['id']]
        self.records.append(clean)
        del self.records[:-LIMIT]
        if self.path is not None:
            self._save()

    def _save(self):
        temporary = None
        try:
            # Preserve unreadable evidence instead of silently overwriting it.
            if self.error == 'history_read_failed':
                return
            parent = self.path.parent
            if parent.is_symlink() or self.path.is_symlink():
                raise ValueError('unsafe history path')
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            parent.chmod(0o700)
            if self.path.exists():
                info = self.path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise ValueError('unsafe history file')
            payload = (json.dumps({'schema': 1, 'records': self.records}, separators=(',', ':'),
                                  ensure_ascii=True, allow_nan=False) + '\n').encode()
            if len(payload) > MAX_BYTES:
                raise ValueError('history too large')
            fd, temporary = tempfile.mkstemp(prefix='.calls-', dir=parent)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
            directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            self.error = None
        except (OSError, ValueError):
            self.error = 'history_write_failed'
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def status(self):
        return {'storage': 'flash' if self.path is not None else 'ram', 'limit': LIMIT,
                'records': len(self.records), 'loaded_from_disk': self.loaded,
                'error': self.error, 'writes': 'call_start_and_end_or_rejection_only'}
