"""Judge a capture, log or trace against a contract: the core behind
`hwcontract --check`, the judge_file and check_capture MCP tools, the pytest
plugin's check() and the GitHub Action.

No hardware and no path policy: each caller resolves the contract (and confines
paths) its own way, then hands over real paths. The file is read by the
contract's kind: a 0/1 capture CSV or observations JSON for timing, a log for
serial, a sigrok jsontrace or bare event list for events.
"""
import json
import re
import textwrap

from hwcontract import __version__, serial_adapter
from hwcontract.contracts import about
from hwcontract.jsontrace import from_traceevents
from hwcontract.judge import (FAIL, MARGINAL, load_contract, out_of_window, render,
                              render_verdict, run, run_serial, sha256_of,
                              validate_judge_contract, verdict)
from hwcontract.measure import CLUSTER_RATIO, TOLERANCE, measure_frames, measures
from hwcontract.odd import find_odd
from hwcontract.sigrok_adapter import (header_samplerate, positive_finite, read_csv,
                                       sample_period)
from hwcontract.temporal import judge_events, normalize_events, render_events

MAX_LOCATIONS = 20                  # located pulses kept per row
_HZ = re.compile(r"\s*([0-9.]+(?:[eE][+-]?[0-9]+)?)\s*([kKmMgG]?)(?:[hH][zZ])?\s*")
_SCALE = {"": 1, "k": 1e3, "m": 1e6, "g": 1e9}


def parse_hz(value):
    """A samplerate in Hz from 24000000, 24e6, '24M', '24MHz' or '24 MHz'."""
    if not isinstance(value, str):
        return value
    m = _HZ.fullmatch(value)
    if not m:
        raise ValueError(f"samplerate must be a rate in Hz like 24000000 or 24MHz, got {value!r}")
    return float(m.group(1)) * _SCALE[m.group(2).lower()]


def _fmt_hz(hz):
    for unit, scale in (("GHz", 1e9), ("MHz", 1e6), ("kHz", 1e3)):
        if hz >= scale:
            return f"{hz / scale:g}{unit}"
    return f"{hz:g}Hz"


def _fmt_t(ns):
    for unit, scale in (("s", 1e9), ("ms", 1e6), ("us", 1e3)):
        if ns >= scale:
            return f"{ns / scale:.4g}{unit}"
    return f"{ns:g}ns"


def _where(p):
    """'at 1.234ms (frame 0, bit 1019)' for one located pulse."""
    out = f"at {_fmt_t(p['t_ns'])}"
    if "frame" in p:
        bit = f"bit {p['bit']}" if "bit" in p else "before the first bit"
        out += f" (frame {p['frame']}, {bit})"
    return out


def load_events(raw):
    doc = json.loads(raw)
    if isinstance(doc, dict) and "traceEvents" in doc:
        return from_traceevents(doc)
    return normalize_events(doc)


def _clusters(pulses, ratio=CLUSTER_RATIO):
    """Pulses grouped by width, split wherever the next width is more than
    ratio times the last: 2-3us stalls and 6-9us gaps are two problems."""
    ordered = sorted(pulses, key=lambda p: p["width_ns"])
    groups = [[ordered[0]]]
    for p in ordered[1:]:
        if p["width_ns"] > ratio * groups[-1][-1]["width_ns"]:
            groups.append([])
        groups[-1].append(p)
    return groups


def _beyond(lo, hi, windows, kind):
    """Where unmatched widths fall against the nearest windows, in plain words:
    'longer than T0L's max 1000ns, shorter than RESET's min 50000ns'."""
    below = [e for e in windows if e.get("max") is not None and e["max"] < lo]
    above = [e for e in windows if e["min"] > hi]
    parts = []
    if below:
        e = max(below, key=lambda e: e["max"])
        parts.append(f"longer than {e['name']}'s max {e['max']}ns")
    if above:
        e = min(above, key=lambda e: e["min"])
        parts.append(f"shorter than {e['name']}'s min {e['min']}ns")
    return (", ".join(parts) or f"outside every {kind} window") + ": no edge explains them"


def judge_samples(c, samples, samplerate):
    """(results, ok, params, notes) for 0/1 samples, measured the way the
    contract says. Rows that fail on pulses carry those pulses' locations; runs
    the contract cannot explain add an 'unmatched' row and fail the verdict."""
    samplerate = positive_finite(parse_hz(samplerate), "samplerate")
    samplerate = int(samplerate) if samplerate.is_integer() else samplerate
    dt_ns = sample_period(samplerate)
    observations, pulses, unmatched, frames = measure_frames(c, samples, dt_ns)
    results, ok = run(c, observations, frames)
    edges, spec = {e["name"]: e for e in c["edges"]}, measures(c)
    blamed = {}                                     # measure -> [(edge, out-of-window widths)]
    for row in results:
        if row["edge"] not in edges:                    # bits per frame, which is no pulse
            if row["status"] == FAIL:
                first = row["locations"][0]
                row["hint"] += f"; first at {_fmt_t(first['t_ns'])} (frame {first['frame']})"
                row["locations"] = row["locations"][:MAX_LOCATIONS]
            continue
        ps = pulses.get(row["edge"], [])
        cut = sum(1 for p in ps if p.get("cut_off"))
        if cut and cut < len(ps):        # the idle a capture starts or ends in
            row["hint"] = "; ".join(filter(None, [row["hint"], (
                f"{cut} more cut off by the capture's start or end, not counted")]))
        if row["status"] in (FAIL, MARGINAL) and row.get("violations"):
            bad = [p for p in pulses[row["edge"]]
                   if out_of_window(edges[row["edge"]], p["width_ns"], dt_ns)]
            row["locations"] = bad[:MAX_LOCATIONS]
            row["hint"] += f"; first {_where(bad[0])}"
            blamed.setdefault(spec[row["edge"]][0], []).append(
                (row["edge"], [p["width_ns"] for p in bad]))
    notes = []
    for kind, ps in unmatched.items():
        for group in _clusters(ps):
            lo, hi = group[0]["width_ns"], group[-1]["width_ns"]
            span = f"{lo}ns" if lo == hi else f"{lo}-{hi}ns"
            n = len(group)
            group.sort(key=lambda p: p["t_ns"])
            results.append({"edge": f"unmatched {kind}", "typ": "-", "actual": None,
                            "status": FAIL, "count": n, "locations": group[:MAX_LOCATIONS],
                            "hint": (f"{n} {kind} pulse{'s' if n > 1 else ''} of {span}, "
                                     f"{_beyond(lo, hi, [edges[e] for e, (m, _) in spec.items() if m == kind], kind)}"
                                     f"; first {_where(group[0])}")})
            ok = False
            near = [e for e, ws in blamed.get(kind, ())
                    if any(w <= lo <= CLUSTER_RATIO * w or hi <= w <= CLUSTER_RATIO * hi
                           for w in ws)]
            if near:        # one population cut in two by TOLERANCE, not by the part
                notes.append(f"the out-of-window pulses of {' and '.join(near)} and the unmatched "
                             f"{kind}s of {span} are one spread of widths. The {TOLERANCE:g}x line "
                             "between them is where this tool stops blaming an edge, not a limit "
                             "of the part.")
    empty = [row["edge"] for row in results if row["status"] == "MISSING"]
    if empty:
        notes.append(f"no pulses landed in {', '.join(empty)}. Check that {_fmt_hz(samplerate)} "
                     "is the rate the capture was taken at (every width scales with it), "
                     f"that this is a {c['contract']} signal, and whether the pulses meant for "
                     f"{'it' if len(empty) == 1 else 'them'} are far enough off to sit nearer "
                     "another edge's window and landed there.")
    return results, ok, {"samplerate_hz": samplerate}, notes


def _rate(raw, given):
    """(samplerate, notes): the rate the file states, else the given one. Every
    width scales with it, so a given rate that disagrees is refused."""
    text = header_samplerate(raw)
    try:
        written = positive_finite(parse_hz(text), "samplerate") if text else None
    except ValueError:                                  # a preamble we cannot read
        written = None
    if given is None:
        if written is None:
            raise ValueError("a 0/1 CSV has no time base: pass the samplerate it was "
                             "captured at (--samplerate HZ)")
        return written, [f"samplerate {_fmt_hz(written)} read from the file's header."]
    if written is not None and positive_finite(parse_hz(given), "samplerate") != written:
        raise ValueError(f"samplerate {given} disagrees with the {_fmt_hz(written)} written in "
                         "the file's header. Leave samplerate out to use the header's.")
    return given, []


def check_file(contract_path, path, samplerate=None, kind=None):
    """(verdict, table, notes) for one file. kind defaults to the contract's;
    a caller that already knows what the file is passes it, and a contract of
    another kind is then an error rather than a silent reinterpretation."""
    c = load_contract(contract_path)
    kind = kind or c.get("kind", "timing")
    with open(path, "rb") as fh:
        raw = fh.read()
    params, notes = {}, []
    if kind == "serial":
        results, ok = run_serial(c, serial_adapter.read_log(path))
        table = render(results)
    elif kind == "events":
        results, ok = judge_events(c, load_events(raw))
        table = render_events(results)
    elif str(path).endswith(".json"):
        results, ok = run(c, json.loads(raw))
        table = render(results)
    else:
        validate_judge_contract(c, "timing")            # before the CSV is read
        samplerate, notes = _rate(raw, samplerate)
        results, ok, params, more = judge_samples(c, read_csv(path), samplerate)
        notes += more
        table = render(results)
    v = verdict(contract_path, results, ok, input_kind=kind, input_sha256=sha256_of(raw),
                file=str(path), contract=about(contract_path), **params)
    return v, table, notes


ODD_NOTE = ("Nothing was judged: this is what stands out against the rest of the capture, not "
            "what is wrong. A signal that is wrong the same way every time shows nothing here. "
            "To judge it, write a contract from the part's datasheet.")


def odd_file(path, samplerate=None):
    """What stands out in a 0/1 capture CSV, with no contract. There is no
    verdict in it on purpose."""
    with open(path, "rb") as fh:
        raw = fh.read()
    samplerate, notes = _rate(raw, samplerate)
    hz = positive_finite(parse_hz(samplerate), "samplerate")
    return {"judged": False, **find_odd(read_csv(path), sample_period(hz)),
            "notes": [ODD_NOTE] + notes, "file": str(path), "samplerate_hz": hz,
            "input_sha256": sha256_of(raw), "hwcontract_version": __version__}


def odd_report(r):
    """The human-readable form of odd_file()."""
    lines = [f"no contract, nothing judged  hwcontract {r['hwcontract_version']}  "
             f"sha256: input {r['input_sha256'][:12]}"]
    f = r["frames"]
    if f:
        n = f["highs_per_frame"]
        each = f"{n[0]}" if len(n) == 1 else f"{n[0]}-{n[-1]}" if n else "?"
        lines.append(f"frames: {f['whole']} whole, {each} high pulses each, split by "
                     f"{f['idle']}s of {f['idle_ns'][0]}-{f['idle_ns'][1]}ns")
    else:
        lines.append("frames: no repeating idle found")
    lines += [f"usual: {u['measure']:<4} {u['text']}  x{u['count']}" for u in r["usual"]]
    for o in r["odd"]:
        first = o["locations"][0]
        where = (_where(first) if o["what"].endswith("width") else
                 f"at {_fmt_t(first['t_ns'])} (frame {first['frame']})")
        lines.append(f"odd:   {o['why']}; first {where}")
    if r["more"]:
        lines.append(f"       and {r['more']} more, less rare")
    if not r["odd"]:
        lines.append("odd:   nothing stands out")
    return "\n".join(lines) + "".join(
        "\n\n" + textwrap.fill(n, 78, initial_indent="note: ", subsequent_indent=" " * 6)
        for n in r["notes"])


def report(v, table, notes=()):
    """The human-readable form: verdict line, table, where the limits come
    from, then any notes."""
    c = v["contract"]
    room = f", headroom {c['headroom_pct']}%" if c["headroom_pct"] is not None else ""
    limits = f"limits: {c['name']}{room}. {c['about']}".rstrip()
    return render_verdict(v, table) + "\n\n" + textwrap.fill(
        limits, 78, subsequent_indent=" " * 8) + "".join(
        "\n\n" + textwrap.fill(n, 78, initial_indent="note: ", subsequent_indent=" " * 6)
        for n in notes)
