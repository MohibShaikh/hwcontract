"""--find-odd: what stands out in a capture nobody has a contract for."""
import json
import random
import subprocess
import sys

import pytest

from hwcontract.odd import find_odd


def frames(n=20, bits=16, rest=0, seed=1, change=None):
    """n frames of a made-up part, 10ns samples. High 300 or 900ns, low 600ns,
    then 20us of rest. change(frame, bit, high, low) may edit one bit or drop it."""
    r, out = random.Random(seed), [rest] * 2000
    for f in range(n):
        for b in range(bits):
            pair = (r.choice([300, 900]) + r.randrange(-20, 21, 10), 600)
            pair = change(f, b, *pair) if change else pair
            if pair:
                out += [1 - rest] * (pair[0] // 10) + [rest] * (pair[1] // 10)
        out += [rest] * 2000
    return out


@pytest.mark.parametrize("rest", [0, 1])
def test_a_regular_capture_has_nothing_odd(rest):
    r = find_odd(frames(rest=rest), 10)
    assert r["odd"] == [] and r["more"] == 0
    assert r["frames"]["whole"] == 20 and r["frames"]["idle"] == ("high" if rest else "low")


def test_one_stretched_pulse_is_found_and_located():
    r = find_odd(frames(change=lambda f, b, hi, lo: (hi, 1500) if (f, b) == (7, 3) else (hi, lo)), 10)
    odd, = r["odd"]
    assert odd["what"] == "low width" and odd["count"] == 1
    assert odd["why"] == "1 low pulse of 1500ns; the usual lows are 600ns"
    first, = odd["locations"]
    assert (first["frame"], first["bit"], first["width_ns"]) == (7, 3, 1500)


def test_a_frame_with_a_bit_missing_is_found():
    r = find_odd(frames(change=lambda f, b, hi, lo: None if (f, b) == (4, 0) else (hi, lo)), 10)
    odd, = r["odd"]
    assert odd["what"] == "frame length" and odd["locations"][0]["frame"] == 4
    assert odd["why"] == "1 frame with 15 high pulses; 19 of 20 have 16"


def test_a_start_pulse_in_every_frame_is_usual():
    r = find_odd(frames(change=lambda f, b, hi, lo: (4000, lo) if b == 0 else (hi, lo)), 10)
    assert r["odd"] == [] and [u["count"] for u in r["usual"] if u["text"] == "4000ns"] == [20]


def test_a_signal_that_is_wrong_every_time_is_not_called_good():
    # every pulse twice too long: regular, so nothing is odd, and the note says why
    from hwcontract.check import ODD_NOTE
    assert find_odd([s for s in frames() for _ in (0, 1)], 10)["odd"] == []
    assert "wrong the same way every time shows nothing here" in ODD_NOTE


@pytest.mark.parametrize("samples", [[0], [1] * 50, [0, 1], [0, 1, 0], [0, 1, 1, 0, 1], [0, 1] * 40])
def test_captures_without_a_pattern_do_not_crash(samples):
    r = find_odd(samples, 10)
    assert r["frames"] is None and r["odd"] == []


def cli(*args, cwd):
    return subprocess.run([sys.executable, "-m", "hwcontract.server", *args],
                          cwd=cwd, capture_output=True, text=True, timeout=20)


def write(path, samples):
    path.write_text("; Samplerate: 100 MHz\nlogic\n" + "\n".join(map(str, samples)) + "\n")


def test_the_command_says_what_and_where_and_gives_no_verdict(tmp_path):
    write(tmp_path / "c.csv", frames(change=lambda f, b, hi, lo: (hi, 1500) if (f, b) == (7, 3) else (hi, lo)))
    r = cli("--find-odd", "c.csv", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("no contract, nothing judged")
    assert "odd:   1 low pulse of 1500ns" in r.stdout and "(frame 7, bit 3)" in r.stdout
    assert "PASS" not in r.stdout and "FAIL" not in r.stdout
    v = json.loads(cli("--find-odd", "c.csv", "--json", cwd=tmp_path).stdout)
    assert v["judged"] is False and "verdict" not in v and "ok" not in v
    write(tmp_path / "good.csv", frames())
    assert "nothing stands out" in cli("--find-odd", "good.csv", cwd=tmp_path).stdout


def test_the_command_reports_bad_input_plainly(tmp_path):
    (tmp_path / "raw.csv").write_text("0\n1\n0\n")
    r = cli("--find-odd", "raw.csv", cwd=tmp_path)
    assert r.returncode == 2 and "no time base" in r.stderr and "Traceback" not in r.stderr


def test_the_mcp_tool_matches_and_stays_inside_root(tmp_path, monkeypatch):
    from hwcontract import server
    root = tmp_path / "root"
    root.mkdir()
    write(root / "c.csv", frames())
    write(tmp_path / "outside.csv", frames())
    monkeypatch.setattr(server, "ROOT", str(root))
    out = server._call({"name": "find_odd", "arguments": {"path": "c.csv"}})
    assert not out["isError"] and json.loads(out["content"][0]["text"])["judged"] is False
    out = server._call({"name": "find_odd", "arguments": {"path": "../outside.csv"}})
    assert out["isError"] and "escapes allowed root" in out["content"][0]["text"]
