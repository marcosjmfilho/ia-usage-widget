# -*- coding: utf-8 -*-
"""The quota of an Antigravity CLI account, asked of the CLI itself.

Google's Antigravity CLI (`agy`) has a command for exactly this,
`agy usage --json`, and this module is a reader of its answer: it runs that
command and turns what comes back into the widget's bars. It talks to no
server and uses no credential. An earlier draft called the CLI's private
endpoints with the CLI's own token; the backend tells its own client apart
from any other and refused ("this client is no longer supported"), which is
the kind of thing that changes again without notice. The command is the
interface Google wrote for this.

The one thing the quota needs besides that answer is who is signed in: the address in
the login the CLI keeps in the Windows Credential Manager. The quota belongs
to whoever signed in to `agy` last, and an account in the widget is one
Google account, so the two are compared before anything is shown. The entry
is read and never written, and nothing else in it is kept.

How full the context of the conversation in progress is comes from somewhere
else, since no command of the CLI tells it: the database the CLI keeps of each
conversation on this computer, opened read-only (context, below).

Like cc_accounts, this module draws nothing and knows no language: a failure
is an AgyError carrying the KEY of a sentence and the values that go in it.
The command is run by a function handed in by the caller,

    run(argv, timeout) -> (exit code or None, stdout text, stderr text)

with None for a command that could not be run or did not end in time, so a
bench can answer from a script instead of running anything.
"""
import base64
import ctypes
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path

CRED_TARGET = 'gemini:antigravity'

# How long one run may take. It starts the whole CLI: about three seconds on
# an ordinary day, and a first run after an update does more.
RUN_TIMEOUT_S = 45
# An answer is reused for this long. Each reading starts a program of a
# couple of hundred megabytes, and the windows it reports are hours and days
# long: asked at every refresh of the widget it would cost more than it tells.
USAGE_GAP_S = 5 * 60

# For benches: a file in place of the Credential Manager entry, and a path in
# place of the installed CLI.
ENV_CRED = 'CLAUDE_WIDGET_AGY_CRED'
ENV_TARGET = 'CLAUDE_WIDGET_AGY_TARGET'
ENV_BIN = 'CLAUDE_WIDGET_AGY_BIN'
ENV_HOME = 'CLAUDE_WIDGET_AGY_HOME'

# A conversation nobody has touched for this long is not the current one.
CONTEXT_MAX_AGE_S = 24 * 3600


class AgyError(RuntimeError):
    """A failure, as the key of its sentence and the values it takes."""

    def __init__(self, key, **data):
        super().__init__(key)
        self.key = key
        self.data = data


class NoLogin(AgyError):
    """The CLI holds no login on this computer."""


class OtherAccount(AgyError):
    """The CLI is signed in as another account than the one asked for."""


class NoCli(AgyError):
    """The CLI is not installed here."""


class CliFailed(AgyError):
    """The CLI ran and did not give the quota."""


_lock = threading.Lock()
_cache = {'key': None, 'at': 0.0, 'result': None}


def on_bench():
    """Whether the login is a bench's file, so that nothing real is run."""
    return bool(os.environ.get(ENV_CRED))


def forget():
    """Drop what is remembered between calls."""
    _cache.update(key=None, at=0.0, result=None)


# ── the CLI ─────────────────────────────────────────────────────────────────

def binary():
    """The path of the installed CLI, or ''."""
    forced = os.environ.get(ENV_BIN)
    if forced:
        return forced if os.path.isfile(forced) else ''
    local = os.environ.get('LOCALAPPDATA') or os.path.join(os.path.expanduser('~'),
                                                           'AppData', 'Local')
    usual = os.path.join(local, 'agy', 'bin', 'agy.exe')
    if os.path.isfile(usual):
        return usual
    return shutil.which('agy') or ''


# ── the login: who is signed in, and nothing else ───────────────────────────

class _FILETIME(ctypes.Structure):
    _fields_ = [('low', wintypes.DWORD), ('high', wintypes.DWORD)]


class _CREDENTIAL(ctypes.Structure):
    _fields_ = [('Flags', wintypes.DWORD), ('Type', wintypes.DWORD),
                ('TargetName', wintypes.LPWSTR), ('Comment', wintypes.LPWSTR),
                ('LastWritten', _FILETIME), ('CredentialBlobSize', wintypes.DWORD),
                ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)),
                ('Persist', wintypes.DWORD), ('AttributeCount', wintypes.DWORD),
                ('Attributes', ctypes.c_void_p), ('TargetAlias', wintypes.LPWSTR),
                ('UserName', wintypes.LPWSTR)]


_CRED_TYPE_GENERIC = 1


def _vault_read(target):
    """The bytes of a generic credential, or None when there is none.
    Read only: nothing here can write or delete an entry."""
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    found = ctypes.POINTER(_CREDENTIAL)()
    if not advapi.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(found)):
        return None
    try:
        return ctypes.string_at(found.contents.CredentialBlob,
                                found.contents.CredentialBlobSize)
    finally:
        advapi.CredFree(found)


def _login_bytes():
    path = os.environ.get(ENV_CRED)
    if path:
        try:
            with open(path, 'rb') as f:
                return f.read()
        except OSError:
            return None
    return _vault_read(os.environ.get(ENV_TARGET) or CRED_TARGET)


def login_present():
    """Whether the CLI has a login here at all. Asks nothing of anyone."""
    try:
        return bool(_login_bytes())
    except Exception:
        return False


def id_token_email(token):
    """The address inside an OpenID token, or ''. Not verified: it is read
    to tell two accounts apart, not to trust anyone."""
    try:
        body = str(token).split('.')[1]
        body += '=' * (-len(body) % 4)
        return str(json.loads(base64.urlsafe_b64decode(body)).get('email') or '')
    except Exception:
        return ''


def read_login():
    """Who the CLI is signed in as: {'email', 'auth_method'}.

    The entry holds the CLI's tokens too. They are not returned, not kept
    and not used: the CLI does its own talking.
    """
    raw = _login_bytes()
    if not raw:
        raise NoLogin('agy_no_login')
    try:
        data = json.loads(raw.decode('utf-8-sig'))
        if not isinstance(data, dict):
            raise ValueError('not an object')
    except (ValueError, UnicodeDecodeError):
        raise AgyError('agy_login_unreadable')
    token = data.get('token') if isinstance(data.get('token'), dict) else {}
    email = str(data.get('id_token_email') or '') or id_token_email(token.get('id_token'))
    return {'email': email, 'auth_method': str(data.get('auth_method') or '')}


# ── times and windows ───────────────────────────────────────────────────────

_STAMP = re.compile(r'^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.(\d+))?\s*(Z|[+-]\d\d:?\d\d)?$')


def when(text):
    """A moment as an aware datetime, or None. RFC 3339 with any number of
    fractional digits (Go writes seven or nine, more than fromisoformat
    takes), or a count of milliseconds since 1970."""
    if text is None or text == '':
        return None
    if isinstance(text, (int, float)) or str(text).isdigit():
        try:
            return datetime.fromtimestamp(float(text) / 1000.0, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    m = _STAMP.match(str(text).strip())
    if not m:
        return None
    day, clock, fraction, zone = m.groups()
    try:
        moment = datetime.strptime(f'{day} {clock}', '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None
    if fraction:
        moment += timedelta(microseconds=int((fraction + '000000')[:6]))
    if not zone or zone == 'Z':
        return moment.replace(tzinfo=timezone.utc)
    sign = 1 if zone[0] == '+' else -1
    digits = zone[1:].replace(':', '')
    offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return moment.replace(tzinfo=timezone(sign * offset))


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat() if moment else None


_WORDS = (('weekly', 168), ('week', 168), ('daily', 24), ('day', 24),
          ('monthly', 720), ('month', 720), ('hourly', 1))
_AMOUNT = re.compile(r'(?<![\d.])(\d+(?:\.\d+)?)[\s_-]*(seconds?|secs?|s|minutes?|mins?|m|'
                     r'hours?|hrs?|h|days?|d|weeks?|w)(?![a-z])', re.I)
_UNIT_HOURS = {'s': 1 / 3600.0, 'm': 1 / 60.0, 'h': 1.0, 'd': 24.0, 'w': 168.0}


def window_hours(text):
    """How long a quota window is, in hours, read from what it is called:
    'weekly', '5h', 'five_hour', '18000s', 'PT5H', 'P7D'. None when the text
    says nothing of the kind (a model's name, an empty string)."""
    text = str(text or '').strip().lower()
    if not text:
        return None
    m = _AMOUNT.search(text)
    if m:
        unit = m.group(2)
        unit = 'm' if unit.startswith('mi') or unit == 'm' else unit[0]
        return float(m.group(1)) * _UNIT_HOURS[unit]
    if re.search(r'five[\s_-]*h', text):
        return 5.0
    for word, hours in _WORDS:
        if re.search(r'(?<![a-z])%s(?![a-z])' % word, text):
            return float(hours)
    return None


def _used(fraction, reset):
    """Percent used, from the fraction that remains. A window with a reset
    time and no fraction is taken as spent: a zero is the one value a
    serializer leaves out. With neither, nothing is known."""
    if fraction is None:
        return 100.0 if reset else None
    try:
        left = float(fraction)
    except (TypeError, ValueError):
        return None
    return round(min(100.0, max(0.0, (1.0 - left) * 100.0)), 1)


# ── the answer of `agy usage --json` ────────────────────────────────────────

def _pick(obj, *names):
    """The first of several spellings a field goes by (the command writes
    snake_case; the service behind it writes camelCase)."""
    for name in names:
        if isinstance(obj, dict) and obj.get(name) not in (None, ''):
            return obj[name]
    return None


def _one_line(text, limit=200):
    line = ' '.join(str(text or '').split())
    return line[:limit] + ('…' if len(line) > limit else '')


def parse_usage(text):
    """The buckets in the command's answer, in its own order.

    Each: {'id', 'name', 'label', 'window', 'hours', 'used', 'resets_at',
    'disabled'}. 'name' is the group the bucket belongs to ("Gemini
    Models"), which is what tells two weekly limits apart; 'label' is what
    the CLI calls the bucket itself. Raises ValueError for an answer that is
    not the command's, and CliFailed for one that says it failed.
    """
    start = str(text or '').find('{')
    if start < 0:
        raise ValueError('no JSON object')
    answer = json.loads(str(text)[start:])
    if not isinstance(answer, dict):
        raise ValueError('not an object')
    status = str(answer.get('status') or '')
    if status and status.upper() != 'SUCCESS':
        raise CliFailed('agy_cli_failed', why=_one_line(answer.get('response') or status))
    command = answer.get('command') if isinstance(answer.get('command'), dict) else {}
    data = command.get('data') if isinstance(command.get('data'), dict) else None
    if data is None:
        raise ValueError('no command data')
    groups = _pick(data, 'groups') or []
    if not isinstance(groups, list):
        raise ValueError('groups is not a list')
    loose = _pick(data, 'buckets') or []
    if isinstance(loose, list) and loose:
        groups = list(groups) + [{'name': '', 'buckets': loose}]
    out = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(_pick(group, 'name', 'display_name', 'displayName') or '')
        for b in _pick(group, 'buckets') or []:
            if not isinstance(b, dict):
                continue
            ident = str(_pick(b, 'id', 'bucket_id', 'bucketId') or '')
            label = str(_pick(b, 'name', 'display_name', 'displayName') or '')
            window = str(_pick(b, 'window', 'refresh_window_label',
                               'refreshWindowLabel') or '')
            reset = when(_pick(b, 'reset_time', 'resetTime'))
            out.append({
                'id': ident, 'name': group_name or label, 'label': label,
                'window': window,
                'hours': window_hours(window) or window_hours(ident),
                'used': _used(_pick(b, 'remaining_fraction', 'remainingFraction'), reset),
                'resets_at': _iso(reset),
                'disabled': bool(b.get('disabled')),
            })
    return out


def bars(buckets, now=None):
    """Place the buckets on the widget's three bars.

    {'five_hour': {...} or None, 'seven_day': {...} or None, 'limits': [...]},
    the shape the claude.ai answer has, so everything downstream of a fetch
    reads an Antigravity account the way it reads any other; 'slots' says
    what was really put on the first two, since the names of those keys no
    longer do.

    The first bar is the one the widget shows when it is folded, so it takes
    the tightest window the account has: the shortest, and an account whose
    only limit is weekly has its week there rather than an empty bar. The
    second bar takes the next one. What is left goes to `limits`, most used
    first, where the third bar shows the head of it.

    Buckets are ordered by the length of their window and, when a window
    could not be read from its name, by how soon it resets; the order of the
    answer breaks a tie, and its first group is the account's main one.
    """
    now = datetime.now(timezone.utc) if now is None else now
    live = [b for b in buckets if not b.get('disabled') and b.get('used') is not None]

    def length(b):
        if b.get('hours'):
            return b['hours']
        moment = when(b.get('resets_at'))
        if moment is None:
            return float('inf')
        # Not how long the window is, but no window is shorter than what is
        # left of it: enough to order one that says nothing else.
        return max(0.0, (moment - now).total_seconds() / 3600.0)

    main = live[0]['name'] if live else ''
    ordered = sorted(live, key=lambda b: (b.get('name') != main, length(b)))
    first = ordered[0] if ordered else None
    second = ordered[1] if len(ordered) > 1 else None
    rest = sorted(ordered[2:], key=lambda b: -b['used'])

    def bar(b):
        return {'utilization': b['used'], 'resets_at': b.get('resets_at')} if b else None

    def slot(b):
        return ({'name': b.get('name') or '', 'hours': b.get('hours'),
                 'main': b.get('name') == main} if b else None)

    return {'five_hour': bar(first), 'seven_day': bar(second),
            'limits': [{'percent': b['used'], 'resets_at': b.get('resets_at'),
                        'scope': {'model': {'display_name': b.get('name') or ''}},
                        'window_hours': b.get('hours')} for b in rest],
            'slots': {'first': slot(first), 'second': slot(second)}}


def shape(result):
    """One line about an answer, for the log: what each bucket is. No
    address in it."""
    parts = []
    for b in result.get('buckets') or []:
        hours = b.get('hours')
        parts.append('[%s|%s|window=%s|hours=%s|used=%s|reset=%s%s]' % (
            b.get('id') or '-', b.get('name') or '-', b.get('window') or '-',
            ('%g' % hours) if hours else '?', b.get('used'),
            'yes' if b.get('resets_at') else 'no',
            '|disabled' if b.get('disabled') else ''))
    return '%d bucket(s) %s' % (len(parts), ' '.join(parts))


# ── asking ──────────────────────────────────────────────────────────────────

def _window_passed(result, now):
    for b in result.get('buckets') or []:
        moment = when(b.get('resets_at'))
        if moment is not None and moment.timestamp() <= now:
            return True
    return False


def _ask(run, scratch):
    """Run `agy usage --json` once and return its buckets.

    The CLI writes a log of every run, with the address of the account in
    it, into its own folder: a new file each time. Its --log-file option
    sends this run's log to a file of ours instead, which is deleted as soon
    as the run is over, so that reading the quota every few minutes leaves
    nothing behind in either place.
    """
    path = binary()
    if not path:
        raise NoCli('agy_no_cli')
    folder = scratch or tempfile.gettempdir()
    log = os.path.join(folder, 'agy-usage-%d.log' % os.getpid())
    try:
        code, out, err = run([path, '--log-file', log, 'usage', '--json'], RUN_TIMEOUT_S)
    finally:
        try:
            os.remove(log)
        except OSError:
            pass
    if code is None:
        if 'timeout' in str(err).lower():
            raise CliFailed('agy_cli_timeout')
        raise CliFailed('agy_cli_failed', why=_one_line(err) or '?')
    try:
        buckets = parse_usage(out)
    except (ValueError, TypeError):
        if code != 0:
            raise CliFailed('agy_cli_failed',
                            why=_one_line(err or out) or 'exit %s' % code)
        raise CliFailed('agy_bad_answer')
    if not any(b['used'] is not None for b in buckets):
        raise CliFailed('agy_no_quota')
    return buckets


def usage(run, expect_email=None, now=None, fresh=False, scratch=None):
    """The quota of the account the CLI is signed in as.

    {'email', 'buckets'}. With expect_email, that address is the one the
    numbers must belong to: the login follows whoever signed in to the CLI
    last, and another account's quota is refused (OtherAccount) before the
    CLI is even run. An answer is reused for USAGE_GAP_S, though never past
    the reset of one of its windows; `fresh` asks anew. `scratch` is a
    folder of the caller's for the run's short-lived log.
    """
    now = time.time() if now is None else now
    email = read_login()['email']
    if expect_email and email and email.lower() != expect_email.lower():
        raise OtherAccount('agy_other_account', email=email)
    key = email.lower()
    with _lock:
        cached = _cache['result']
        if (not fresh and cached is not None and _cache['key'] == key
                and 0 <= now - _cache['at'] < USAGE_GAP_S
                and not _window_passed(cached, now)):
            return cached
        result = {'email': email, 'buckets': _ask(run, scratch)}
        # The login may have changed hands while the CLI ran, and then the
        # answer is the new one's: said, rather than drawn under the old name.
        after = read_login()['email']
        if after.lower() != key:
            forget()
            if expect_email and after and after.lower() != expect_email.lower():
                raise OtherAccount('agy_other_account', email=after)
            result['email'] = after
            key = after.lower()
        _cache.update(key=key, at=now, result=result)
        return result


# ── the context of the current conversation ──────────────────────────────────

# Where a row of gen_metadata, a protobuf message, says how full the context
# was: chat_model.chat_start_metadata.context_window_metadata, and in it
# estimated_tokens_used and max_context_tokens. The names are the CLI's own,
# from the descriptors in its binary (1.5.x). The maximum is the point where
# the CLI compacts the conversation, not the model's raw capacity: it is what
# the CLI's own "ctx 42%" is measured against.
_CONTEXT_PATH = (1, 9, 10)
_USED, _MAX = 1, 4
_MODEL_PATH = (1, 21)


def _varint(data, i):
    value = shift = 0
    while True:
        byte = data[i]
        i += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, i
        shift += 7
        if shift > 63:
            raise ValueError('varint')


def _fields(data):
    """(number, value) of a protobuf message: an int, or the bytes of a text
    or a message; fixed-width numbers are passed over."""
    i = 0
    while i < len(data):
        tag, i = _varint(data, i)
        kind = tag & 7
        if kind == 0:
            value, i = _varint(data, i)
            yield tag >> 3, value
        elif kind == 2:
            size, i = _varint(data, i)
            if i + size > len(data):
                raise ValueError('cut short')
            yield tag >> 3, data[i:i + size]
            i += size
        elif kind in (1, 5):
            i += 8 if kind == 1 else 4
        else:
            raise ValueError('wire type')


def _at(data, path):
    """The first value at a path of field numbers, or None."""
    for number in path:
        if not isinstance(data, bytes):
            return None
        data = next((v for n, v in _fields(data) if n == number), None)
    return data


def parse_context(data):
    """{'used', 'max', 'model'} from one row of gen_metadata, or None when it
    does not say."""
    try:
        window = _at(data, _CONTEXT_PATH)
        used, most = _at(window, (_USED,)), _at(window, (_MAX,))
        model = _at(data, _MODEL_PATH)
    except (ValueError, IndexError, TypeError):
        return None
    if not isinstance(used, int) or not isinstance(most, int) or used <= 0 or most <= 0:
        return None
    return {'used': used, 'max': most,
            'model': _one_line(model.decode('utf-8', 'replace'), 60)
            if isinstance(model, bytes) else ''}


def _open_ro(path):
    """A database of the CLI's, for reading and nothing else. One with no
    write-ahead log beside it is closed, and is opened as a file that does
    not change: SQLite would otherwise leave two files of its own there."""
    live = os.path.exists(path + '-wal')
    return sqlite3.connect(Path(path).absolute().as_uri()
                           + ('?mode=ro' if live else '?mode=ro&immutable=1'),
                           uri=True, timeout=1)


def _touched(path):
    """When a conversation was last written. Under a write-ahead log that is
    the log's time; an empty log is one that a reader left."""
    at = os.path.getmtime(path)
    try:
        log = os.stat(path + '-wal')
        if log.st_size:
            at = max(at, log.st_mtime)
    except OSError:
        pass
    return at


def _sub_conversations(home):
    """The conversations another one started (a sub-agent's): never the one
    the user is in. Not known is none."""
    try:
        db = _open_ro(os.path.join(home, 'conversation_summaries.db'))
        try:
            return {row[0] for row in db.execute(
                'select conversation_id from conversation_summaries '
                "where parent_conversation_id <> '' or nesting_depth > 0")}
        finally:
            db.close()
    except (sqlite3.Error, OSError):
        return set()


def context(now=None):
    """How full the context of the conversation last used in the CLI is:
    {'used', 'max', 'model', 'at'}, or None when there is none to tell of.

    Never an error: the format of these files is the CLI's own business and
    may change, and the quota does not depend on it.
    """
    home = os.environ.get(ENV_HOME)
    if not home:
        if on_bench():
            return None
        home = os.path.join(os.path.expanduser('~'), '.gemini', 'antigravity-cli')
    now = time.time() if now is None else now
    folder = os.path.join(home, 'conversations')
    found = []
    try:
        for name in os.listdir(folder):
            if name.endswith('.db'):
                path = os.path.join(folder, name)
                try:
                    found.append((_touched(path), name[:-3], path))
                except OSError:
                    continue
    except OSError:
        return None
    found = sorted((f for f in found if now - f[0] <= CONTEXT_MAX_AGE_S), reverse=True)
    if not found:
        return None
    subs = _sub_conversations(home)
    current = next((f for f in found if f[1] not in subs), None)
    if current is None:
        return None
    try:
        db = _open_ro(current[2])
        try:
            # The last few: the newest may be of a call still being made.
            for (data,) in db.execute(
                    'select data from gen_metadata order by idx desc limit 5'):
                got = parse_context(data)
                if got:
                    return dict(got, at=current[0])
        finally:
            db.close()
    except (sqlite3.Error, OSError):
        pass
    return None


def doctor(run, scratch=None):
    """The reading, step by step, for a report someone can paste:
    [(step, 'ok' | 'fail' | 'info', detail)]. An address is cut to its
    domain; nothing else in it names anyone."""
    steps = []
    path = binary()
    steps.append(('cli', 'ok' if path else 'fail', path or 'agy_no_cli'))
    if not path:
        return steps
    try:
        login = read_login()
    except AgyError as e:
        steps.append(('login', 'fail', e.key))
        return steps
    domain = login['email'].rpartition('@')[2]
    steps.append(('login', 'ok', 'account %s, method %s' % (
        ('...@' + domain) if domain else '(no address)', login['auth_method'] or '?')))
    forget()
    try:
        result = usage(run, fresh=True, scratch=scratch)
    except AgyError as e:
        detail = e.key
        if e.data.get('why'):
            detail += ': ' + re.sub(r'[\w.+-]+@', '...@', str(e.data['why']))
        steps.append(('usage', 'fail', detail))
        return steps
    steps.append(('usage', 'ok', shape(result)))
    placed = bars(result['buckets'])

    def said(bar, slot):
        if not bar:
            return '-'
        hours = (slot or {}).get('hours')
        return '%s%% of %s (%s)' % (bar['utilization'], (slot or {}).get('name') or '?',
                                    ('%gh' % hours) if hours else 'window unknown')

    steps.append(('bars', 'info', 'first=%s second=%s third=%s' % (
        said(placed['five_hour'], placed['slots']['first']),
        said(placed['seven_day'], placed['slots']['second']),
        ('%s%% of %s' % (placed['limits'][0]['percent'],
                         placed['limits'][0]['scope']['model']['display_name'] or '?'))
        if placed['limits'] else '-')))
    ctx = context()
    steps.append(('context', 'info', '%d of %d tokens (%s)' % (
        ctx['used'], ctx['max'], ctx['model'] or '?') if ctx
        else 'no conversation in the last 24 hours, or not readable'))
    return steps
