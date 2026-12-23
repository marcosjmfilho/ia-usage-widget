"""Bench for the news of the limit resets.

    python scripts/test-reset-watch.py

What reset_watch decides, and what the widget tells of it, on a stand-in with
a clock of the bench's: no window, no request, no notification. Exit code 0
when every check holds.
"""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ['CLAUDE_USAGE_DEV'] = '1'
path = os.path.join(HERE, '..', 'src', 'widget.pyw')
loader = importlib.machinery.SourceFileLoader('widget', path)
spec = importlib.util.spec_from_file_location('widget', path, loader=loader)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)
rw = w.reset_watch

w.LOG_FILE = os.path.join(tempfile.mkdtemp(prefix='reset-bench-'), 'widget.log')
SAVED = []
w.save_cfg = lambda cfg: SAVED.append(1)
HOUR, DAY = 3600, 86400
START = 1_800_000_000.0
CLOCK = [START]
w.time = type('T', (), {'time': staticmethod(lambda: CLOCK[0]),
                        'monotonic': staticmethod(lambda: CLOCK[0])})
FAILED = []


def check(what, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + what + (f': {detail}' if not ok else ''))
    if not ok:
        FAILED.append(what)


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def grant(gid='a', left=1, ends=START + 10 * DAY):
    return {'id': gid, 'left': left, 'ends_at': iso(ends) if ends else None}


# ── what is news ──
seen, new, ending, used = rw.news(None, [grant()], START)
check('a grant is news the first time', (len(new), ending, used) == (1, [], False))
again = rw.news(seen, [grant()], START + HOUR)
check('and not the second', again[1:] == ([], [], False), again)
check('one more on the same grant is', len(rw.news(seen, [grant(left=2)], START)[1]) == 1)
late = START + 9.5 * DAY
s2, new, ending, used = rw.news(seen, [grant()], late)
check('about to be lost, it is reminded of', (new, len(ending)) == ([], 1))
check('once', rw.news(s2, [grant()], late + HOUR)[2] == [])
s3, new, ending, _ = rw.news(None, [grant()], late)
check('granted on its last day, it is told once',
      (len(new), ending, rw.news(s3, [grant()], late + HOUR)[2]) == (1, [], []))
check('one with no end is never about to end',
      rw.news(rw.news(None, [grant(ends=None)], START)[0], [grant(ends=None)], late)[2] == [])
s4, new, ending, used = rw.news(seen, [], START + HOUR)
check('gone before its end, it was used', used and not new)
check('which is said once', rw.news(s4, [], START + 2 * HOUR)[3] is False)
check('and back in the next answer, it is not new', rw.news(s4, [grant()], START + HOUR)[1] == [])
check('gone at its end, it was not used and is forgotten',
      rw.news(seen, [], START + 11 * DAY) == ({}, [], [], False))
check('one of two used', rw.news({'a': {'left': 2}}, [grant(left=1)], START)[3] is True)
check('one past its end is not offered', rw.alive([grant(ends=START - 1)], START) == [])
check('nonsense remembered is survived', len(rw.news({'b': 3}, [grant()], START)[1]) == 1
      and rw.news('x', [], START)[0] == {})

base = {'pct': 60.0, 'resets_at': iso(START + 3 * DAY)}
check('a week at zero days early was cleared', rw.cleared_early(base, 0.0, START))
check('at its own end it was not', not rw.cleared_early(base, 0.0, START + 3 * DAY - 60))
check('nor when it only shrank (a larger plan)', not rw.cleared_early(base, 15.0, START)
      and not rw.cleared_early(base, 48.0, START))
check('nor from next to nothing', not rw.cleared_early(dict(base, pct=4.0), 0.0, START))
check('nor with no end known', not rw.cleared_early({'pct': 60.0, 'resets_at': None}, 0.0, START))


# ── what the widget tells ──
class Stand:
    RESETS_GAP_S, RESETS_RETRY_S = w.Widget.RESETS_GAP_S, w.Widget.RESETS_RETRY_S
    for name in ('_note_week', '_on_resets', '_watch_resets', '_reset_saved', '_reset_mark',
                 '_account_label'):
        locals()[name] = getattr(w.Widget, name)

    def __init__(self, **acc):
        CLOCK[0] = START
        self.acc = dict({'id': 'x', 'name': 'Work', 'org_id': 'o',
                         'session_key': w.SESSION_KEY_PREFIX + 'k' * 40}, **acc)
        self.cfg = {'accounts': [self.acc], 'active_account': 'x'}
        self.told, self.keys, self.root = [], [], self
        self._reset_bench_net = True        # fetch_resets is the bench's own

    def after(self, _ms, fn, *args):
        fn(*args)

    def _apply_rotated_key(self, *a):
        self.keys.append(a)

    def _refresh_others(self):
        pass

    def _tell(self, *lines):
        self.told.append(lines)

    def read(self, pct, at, due=START + 3 * DAY, watch=True):
        CLOCK[0] = START + at
        self._note_week(self.acc, {'seven_day': {'utilization': pct, 'resets_at': iso(due)}})
        if watch:
            self._watch_resets()


ANSWER = {'grants': [], 'error': None, 'rotate': None, 'asked': 0}


def fake(key, org, rotated=None):
    ANSWER['asked'] += 1
    if ANSWER['error']:
        raise RuntimeError(ANSWER['error'])
    if ANSWER['rotate'] and rotated:
        rotated(ANSWER['rotate'])
    return {'grants': list(ANSWER['grants'])}


w.fetch_resets = fake
s = Stand()
s.read(60, 0); s.read(61, HOUR); s.read(0, 2 * HOUR)
check('one odd reading is not told', s.told == [])
s.read(61, 2 * HOUR + 60)
s.read(61, 3 * HOUR)
check('and forgotten when the numbers come back', s.told == [] and s._week_falls == {})
s.read(0, 4 * HOUR); s.read(1, 4 * HOUR + 400)
check('a week cleared for everybody is told, once confirmed',
      len(s.told) == 1 and '61%' in s.told[0][1] and '1%' in s.told[0][1], s.told)
s.read(1, 5 * HOUR); s.read(2, 6 * HOUR)
check('once', len(s.told) == 1, s.told)

ANSWER['grants'] = [grant()]
s = Stand()
s.read(80, 0)
check('a grant is told and marked', len(s.told) == 1 and s._reset_mark(s.acc) == '  \u21ba1')
ANSWER['grants'] = []
s.read(0, HOUR); s.read(0, HOUR + 400)
check('a week cleared with a reset of the user\'s own is not news',
      len(s.told) == 1 and s._reset_mark(s.acc) == '', s.told)

s = Stand()
s.read(80, 0)
ANSWER['error'] = 'HTTP 500'
s.read(0, HOUR); s.read(0, HOUR + 400)
check('while claude.ai cannot say whose reset it was, nothing is told', s.told == [])
ANSWER['error'] = None
s.read(0, 2 * HOUR + 60); s.read(0, 2 * HOUR + 200)
check('and it is when it can', len(s.told) == 1, s.told)

s = Stand(session_key='', cc_linked=True)
s.read(80, 0); s.read(0, HOUR); s.read(0, HOUR + 400)
check('with a Claude Code login alone, the week is told', len(s.told) == 1)

s = Stand()
s.read(80, 0)
s.acc['org_id'] = 'other'
s.read(0, HOUR); s.read(0, HOUR + 400)
check('another organization is not a week cleared', s.told == [])

s = Stand()
s.read(80, 0, due=START + HOUR); s.read(0, HOUR + 60, due=START + 7 * DAY)
s.read(0, 2 * HOUR, due=START + 7 * DAY)
check('nor is the week ending when it should', s.told == [])

ANSWER.update(asked=0, rotate='new-key')
s = Stand()
for n in range(24):
    s.read(50, n * HOUR)
check('claude.ai is asked four times a day', ANSWER['asked'] == 4, ANSWER['asked'])
check('a key it turned is handed on', s.keys and s.keys[0][:2] == ('x', 'new-key'), s.keys)
ANSWER['rotate'] = None

s = Stand()
s._reset_gen = {'x': 1}
ANSWER['grants'] = [grant()]
s._resets_due = {}
s._on_resets('x', 'o', 0, {'grants': [grant()]})
check('an answer of before a reset was used is dropped', s.told == [] and 'resets_seen' not in s.acc)

SAVED.clear()
s = Stand(week_seen={'org': 'o', 'pct': 50.0, 'resets_at': iso(START + DAY), 'at': 1})
s.read(50, 0, watch=False)
check('a reading that says the same does not write the config', SAVED == [])

print(f'{"FAILED" if FAILED else "OK"}: {len(FAILED)} check(s) failed')
sys.stdout.flush()
os._exit(1 if FAILED else 0)
