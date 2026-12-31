"""What stands out in a 0/1 capture when there is no contract to judge it by.

This never says PASS or FAIL. It groups the pulses by width, finds the idle that
separates frames, and lists what breaks the capture's own pattern: pulses of a
width that most frames do not have, frames with another number of pulses, and
gaps far from the usual one. A signal that is wrong the same way every time has
nothing odd in it, so an empty list is not a pass.

Pulses are located the way measure.py does it: frame and bit from 0, a bit being
one high and the low after it, the idle between frames not counted.
"""
from collections import Counter
from statistics import median

from hwcontract.sigrok_adapter import runs

SPLIT = 0.10        # a wider step than this (and than 2 samples) starts a new group of widths
GAP_JUMP = 3.0      # idle is at least this many times longer than any pulse of a frame
RARE_PCT = 10.0     # a group of widths this small, missing from most frames, is odd
RARE_ALONE_PCT = 1.0        # the same when the capture has no frames to compare
USUAL_FRAMES = 0.75 # frames are compared by pulse count only if this many agree
MAX_ODD, MAX_LOCATIONS = 12, 20


def _groups(pulses, dt_ns):
    """Pulses grouped by width, split at every step wider than SPLIT."""
    ordered = sorted(pulses, key=lambda p: p["width_ns"])
    out = [[ordered[0]]] if ordered else []
    for a, b in zip(ordered, ordered[1:]):
        if b["width_ns"] - a["width_ns"] > max(2.5 * dt_ns, SPLIT * a["width_ns"]):
            out.append([])
        out[-1].append(b)
    return out


def _idle(pulses):
    """(level, shortest idle width), or None. Idle is what lies above the last
    jump of GAP_JUMP in one level's widths, when it happens more than once and
    less often than the pulses below it. If both levels have such a jump (a wake
    pulse is long too), the idle is the level that rests longer."""
    best = None
    for level in (0, 1):
        ws = sorted(p["width_ns"] for p in pulses if p["level"] == level)
        for i in range(len(ws) - 2, 0, -1):         # at least two above the jump
            if ws[i] > GAP_JUMP * ws[i - 1]:
                if len(ws) - i <= i and (best is None or median(ws[i:]) > best[0]):
                    best = (median(ws[i:]), level, ws[i])
                break
    return best and best[1:]


def _span(group):
    a, b = round(group[0]["width_ns"]), round(group[-1]["width_ns"])
    return f"{a}ns" if a == b else f"{a}-{b}ns"


def _located(group):
    keys = ("t_ns", "width_ns", "frame", "bit")
    first = sorted(group, key=lambda p: p["t_ns"])[:MAX_LOCATIONS]
    return [{k: round(p[k]) for k in keys if p.get(k) is not None} for p in first]


def find_odd(samples, dt_ns):
    """{frames, usual, odd}. usual lists each group of widths the capture is
    made of; odd lists what breaks the pattern, each with a plain reason."""
    pulses, t = [], 0.0
    for level, w in runs(samples, dt_ns):
        pulses.append({"level": level, "width_ns": w, "t_ns": t, "frame": None, "bit": None})
        t += w
    ends = [pulses[0], pulses[-1]] if len(pulses) > 1 else pulses
    inner = pulses[1:-1]                            # the ends are cut off: true width unknown
    idle = _idle(inner)
    is_idle = lambda p: idle and p["level"] == idle[0] and p["width_ns"] >= idle[1]

    # walk the frames: number them, count their highs, note which are whole
    frames, body, gaps = [], [], []
    if idle:
        below = max(p["width_ns"] for p in inner if p["level"] == idle[0] and not is_idle(p))
        rests = lambda p: is_idle(p) or (any(p is e for e in ends) and p["level"] == idle[0]
                                         and p["width_ns"] > below)
        frame, highs, whole, start = 0, 0, False, 0.0
        for p in pulses:
            p["frame"] = frame
            if rests(p):
                if highs and whole:
                    frames.append({"frame": frame, "t_ns": round(start), "highs": highs})
                frame, highs = frame + bool(highs), 0
                whole, start = True, p["t_ns"] + p["width_ns"]
                continue
            p["bit"] = highs if p["level"] else highs - 1 if highs else None
            highs += p["level"]
    for p in inner:
        (gaps if is_idle(p) else body).append(p)

    usual, odd = [], []
    whole = {f["frame"] for f in frames}
    for level, kind in ((1, "high"), (0, "low")):
        mine = [p for p in body if p["level"] == level]
        groups, rare = _groups(mine, dt_ns), []
        for g in groups:
            share = 100 * len(g) / len(mine)
            if len(whole) > 2:
                hit = len({p["frame"] for p in g} & whole)
                is_rare = share < RARE_PCT and hit < len(whole) / 2
            else:
                is_rare = share < RARE_ALONE_PCT
            if is_rare:
                rare.append(g)
            else:
                usual.append({"measure": kind, "width_ns": [round(g[0]["width_ns"]),
                                                            round(g[-1]["width_ns"])],
                              "count": len(g), "text": _span(g)})
        near = " and ".join(u["text"] for u in usual if u["measure"] == kind)
        for g in rare:
            n = len(g)
            odd.append({"what": f"{kind} width", "count": n, "locations": _located(g),
                        "why": f"{n} {kind} pulse{'s' if n > 1 else ''} of {_span(g)}; "
                               f"the usual {kind}s are {near}"})
    if len(frames) > 2:
        want, n = Counter(f["highs"] for f in frames).most_common(1)[0]
        if n < len(frames) and n >= USUAL_FRAMES * len(frames):
            for count in sorted({f["highs"] for f in frames} - {want}):
                fs = [f for f in frames if f["highs"] == count]
                odd.append({"what": "frame length", "count": len(fs),
                            "locations": fs[:MAX_LOCATIONS],
                            "why": f"{len(fs)} frame{'s' if len(fs) > 1 else ''} with {count} high "
                                   f"pulses; {n} of {len(frames)} have {want}"})
    if len(gaps) > 2:
        mid = median(p["width_ns"] for p in gaps)
        for word, g in (("short", [p for p in gaps if p["width_ns"] < mid / 2]),
                        ("long", [p for p in gaps if p["width_ns"] > mid * 2])):
            if g:
                g.sort(key=lambda p: p["width_ns"])
                odd.append({"what": "gap", "count": len(g), "locations": _located(g),
                            "why": f"{len(g)} {word} gap{'s' if len(g) > 1 else ''} between frames, "
                                   f"{_span(g)}; the middle one is {round(mid)}ns"})
    odd.sort(key=lambda o: o["count"])              # the rarest first
    found = None
    if idle:
        ws = sorted(round(p["width_ns"]) for p in gaps)
        found = {"whole": len(frames), "idle": "high" if idle[0] else "low",
                 "idle_ns": [ws[0], ws[-1]],
                 "highs_per_frame": sorted({f["highs"] for f in frames})}
    return {"frames": found, "usual": usual, "odd": odd[:MAX_ODD], "more": max(0, len(odd) - MAX_ODD)}
