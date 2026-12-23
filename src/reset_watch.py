# -*- coding: utf-8 -*-
"""What is news about an account's limit resets.

Two things Anthropic does now and then: it grants an account a reset to keep
and use when it wants (claude.ai lists those), and it clears everybody's
limits at once, which nothing announces and only the numbers show. This
module decides what of either is worth telling. It asks nobody, draws nothing
and knows no language; what it has to remember between two readings is plain
data, handed in and handed back, for the caller to keep in its config.
"""
from datetime import datetime

# A reset kept is reminded of once, this long before it is lost.
REMIND_S = 24 * 3600
# How many grants are remembered: they come a few times a year.
KEEP = 20

# A week cleared before its time. The use of a week only grows, so any fall is
# an event; but a plan changed for a larger one, or limits raised, make it fall
# too. Cleared means nearly nothing left of what was a use worth the name.
WEEK_MIN = 10.0
WEEK_FALL = 4.0
# A fall this close to the week's own end is that end, seen by another clock.
WEEK_SLACK_S = 15 * 60
# And it is told only when a reading this much later still says so: one odd
# answer is not a reset.
CONFIRM_S = 5 * 60


def moment(iso):
    """An ISO time as seconds since the epoch, or None."""
    try:
        at = datetime.fromisoformat(str(iso).replace('Z', '+00:00'))
    except ValueError:
        return None
    return at.timestamp() if at.tzinfo is not None else None


def alive(grants, now):
    """The grants that can still be used: a reading may be hours old."""
    return [g for g in grants or []
            if moment(g.get('ends_at')) is None or moment(g['ends_at']) > now]


def news(seen, grants, now):
    """Compare the grants of a reading with what was seen before.

    Returns (seen, gained, ending, used): what to remember now, the grants to
    announce, the ones about to be lost, and whether one was used since, here
    or anywhere else.
    """
    seen = seen if isinstance(seen, dict) else {}
    after, gained, ending, used = {}, [], [], False
    for g in alive(grants, now):
        old = seen.get(g['id']) or {}
        ends = moment(g.get('ends_at'))
        soon = ends is not None and ends - now <= REMIND_S
        reminded = bool(old.get('reminded'))
        if g['left'] > old.get('left', 0):
            # Its announcement says until when: no reminder on top of it.
            gained.append(g)
            reminded = soon
        else:
            used = used or g['left'] < old['left']
            if soon and not reminded:
                ending.append(g)
                reminded = True
        after[g['id']] = {'left': g['left'], 'ends_at': g.get('ends_at'),
                          'reminded': reminded}
    for gid, old in seen.items():
        if gid in after or not isinstance(old, dict):
            continue
        ends = moment(old.get('ends_at'))
        if ends is not None and ends <= now:
            continue
        # Not listed any more before its end: its last reset was used. Kept,
        # so that one left out of a single answer is not new again after it.
        used = used or not old.get('gone')
        after[gid] = dict(old, gone=True)
    return dict(list(after.items())[:KEEP]), gained, ending, used


def cleared_early(base, pct, now):
    """Whether a week read at `pct` percent was cleared before its time.
    `base` is the reading before it: {'pct', 'resets_at'}."""
    due = moment(base.get('resets_at'))
    was = base.get('pct') or 0.0
    return (due is not None and now < due - WEEK_SLACK_S
            and was >= WEEK_MIN and pct <= was / WEEK_FALL and pct <= WEEK_MIN)
