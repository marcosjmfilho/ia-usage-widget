"""Bench for when the widget looks for a new version of itself.

    python scripts/test-update-check.py

No window and no request: the widget's own methods run on a stand-in whose
clock, timers and answers from GitHub are the bench's. Exit code 0 when every
check holds.
"""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ['CLAUDE_USAGE_DEV'] = '1'
path = os.path.join(HERE, '..', 'src', 'widget.pyw')
loader = importlib.machinery.SourceFileLoader('widget', path)
spec = importlib.util.spec_from_file_location('widget', path, loader=loader)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

BENCH = tempfile.mkdtemp(prefix='update-bench-')
w.LOG_FILE = os.path.join(BENCH, 'widget.log')
w.save_cfg = lambda cfg: None
CLOCK = {'now': 1_800_000_000.0}
NEW = {'version': '99.0.0', 'asset_url': 'x'}
GITHUB = {'answer': NEW, 'asked': 0}
HOUR, DAY = 3600, 86400


class Clock(w.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(CLOCK['now'], tz)


class Thread:
    """Runs at once, in place of a thread."""

    def __init__(self, target, daemon=None):
        self.start = target


def github():
    GITHUB['asked'] += 1
    return GITHUB['answer']


w.datetime = Clock
w.threading = type('T', (), {'Thread': Thread})
w.check_latest_release = github


class Root:
    def __init__(self):
        self.jobs = []

    def after(self, ms, fn, *args):
        self.jobs.append((CLOCK['now'] + ms / 1000, len(self.jobs), fn, args))

    def run(self, seconds):
        """Let this much time go by, with every timer that falls in it."""
        end = CLOCK['now'] + seconds
        while True:
            due = sorted(j for j in self.jobs if j[0] <= end)
            if not due:
                break
            self.jobs.remove(due[0])
            CLOCK['now'] = max(CLOCK['now'], due[0][0])
            due[0][2](*due[0][3])
        CLOCK['now'] = end


class Stand:
    for name in ('_schedule_update_check', '_update_tick', '_update_due',
                 '_auto_check_updates', '_do_check_auto', '_offer_update'):
        locals()[name] = getattr(w.Widget, name)

    def __init__(self, last_ago=None, **cfg):
        self.cfg = dict(cfg)
        if last_ago is not None:
            self.cfg['last_update_check'] = CLOCK['now'] - last_ago
        self.root, self._dialogs, self._update_banner, self.shown = Root(), {}, None, 0
        GITHUB.update(answer=NEW, asked=0)
        self._schedule_update_check()

    def _show_update_banner(self, info):
        self.shown += 1
        self._update_banner = info


FAILED = []


def check(what, ok, detail=''):
    print(('ok    ' if ok else 'FAIL  ') + what + (f': {detail}' if not ok else ''))
    if not ok:
        FAILED.append(what)


def seen(s):
    return GITHUB['asked'], s.shown


s = Stand(last_ago=2 * DAY)
s.root.run(60)
check('a check is made at startup when one is due', seen(s) == (1, 1), seen(s))

s = Stand(last_ago=3 * HOUR)
s.root.run(60)
check('and not when one was made today', seen(s) == (0, 0), seen(s))
s.root.run(22 * HOUR)
check('left running, it checks once the day is over', seen(s) == (1, 1), seen(s))

s = Stand()
s.root.run(10 * DAY)
check('once a day, no more', 9 <= GITHUB['asked'] <= 11, seen(s))
check('a banner nobody answered is not put up again', s.shown == 1, seen(s))
s._update_banner = None
s.root.run(DAY + HOUR)
check('put off with Later, it is offered the next day', s.shown == 2, seen(s))

s = Stand(skip_version='99.0.0')
s.root.run(3 * DAY)
check('a version skipped is not offered', s.shown == 0 and GITHUB['asked'] >= 3, seen(s))

s = Stand(update_check_enabled=False)
s.root.run(3 * DAY)
check('switched off, nothing is asked', seen(s) == (0, 0), seen(s))

s = Stand()
GITHUB['answer'] = None
s.root.run(60)
GITHUB['answer'] = NEW
s.root.run(HOUR)
check('GitHub out of reach is tried again within the hour', seen(s) == (2, 1), seen(s))

s = Stand(last_ago=-30 * DAY)
s.root.run(60)
check('a date in the future does not silence it', seen(s) == (1, 1), seen(s))

s = Stand(always_check_updates=True)
s.root.run(20 * HOUR)
check('checking at every launch is not checking at every hour', seen(s) == (1, 1), seen(s))

s = Stand()
there = [True]
s._dialogs['update'] = type('Dialog', (), {'winfo_exists': lambda self: there[0]})()
s.root.run(60)
check('no banner over the update dialog', seen(s) == (1, 0), seen(s))
there[0] = False
s.root.run(DAY + HOUR)
check('and once that is closed, the next check offers it', s.shown == 1, seen(s))

print(f'{"FAILED" if FAILED else "OK"}: {len(FAILED)} check(s) failed')
sys.stdout.flush()
os._exit(1 if FAILED else 0)
