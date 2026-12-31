---
name: hwcontract
description: Check a captured pulse signal against the part's datasheet limits. Use when a single-wire pulse protocol (WS2812 LED strips, DShot ESCs, PWM, or any chip or sensor, with or without a datasheet) has a 0/1 logic-analyzer capture or an analyzer attached. Not for boot or serial logs with an unknown fault, SPI or I2C captures, analog, power or wiring faults.
---

# hwcontract

Turn "it's not working" into a located, measured spec violation, fix the
firmware, and prove the fix on a fresh capture.

## When to skip it

- An unknown fault in a log: read the log. A serial contract only re-checks
  lines you already know to expect or forbid, such as in CI.
- A raw CS/SCK/MOSI capture: `--check` cannot read it. A short script is
  faster than converting it.

## Workflow

Use the MCP tools if you have them, else the command line. One is enough: both
give the same answer.

1. Pick the contract for the exact chip and revision, such as `ws2812b` or
   `dshot` (DShot600). Others: `list_contracts`, or `hwcontract --list-contracts`.
   If none fits, write one from the datasheet (below). A similar chip's contract
   can pass a signal that breaks this chip's limits. No datasheet: `find_odd`, or
   `hwcontract --find-odd capture.csv`, lists what stands out, without a verdict.
2. Judge the file once: `judge_file`, or `hwcontract --check ws2812b capture.csv`.
   Add the samplerate only if the file's header does not state it. The result
   already has the limits and their source, the measured min-max, and where the
   bad pulses are. With hardware attached: `check_capture` or `check_serial`.
3. Read the result (below), name the cause, change the firmware.
4. Capture again from the new build and check again. Replaying an old capture
   says nothing about new firmware.

## Writing a timing contract

Datasheet min/typ/max in ns. Each edge says what it measures on the line:

```yaml
contract: my-part
headroom_pct: 10
edges:
  - {name: ZERO,  measure: high, min: 2500,   typ: 3000,   max: 3500}
  - {name: ONE,   measure: high, min: 8000,   typ: 9000,   max: 10000}
  - {name: SPACE, measure: low,  min: 3500,   typ: 4000,   max: 4500}
  - {name: GAP,   measure: low,  min: 100000, typ: 100000, max: null}
```

- `measure`: `high`, `low`, or `period` (rising edge to rising edge, within
  a frame).
- `after: EDGE`: only the run right after EDGE, e.g. a bit's low after its high.
- `required: false`: explains pulses when present; absence is not a failure.
- `bits_per_frame: 24`, next to `headroom_pct`: fails a frame with a bit missing
  or extra. Without it a dropped bit passes. Needs an edge for the idle between
  frames, like GAP. `bit: false` on a high edge: a wake or start pulse, not a bit.
- `T0H`/`T1H`/`T0L`/`T1L`/`RESET` imply their measure; no annotation needed.
- Timing across two lines (I2C setup/hold, STEP/DIR) cannot be read from one
  capture: judge observations JSON from your own adapter.

Serial contracts are `kind: serial` with `expect`/`forbid` regexes; double the
backslashes (`"\\d+"`). Event contracts are explained online, not in the package:
https://github.com/MohibShaikh/hwcontract/blob/main/docs/writing-contracts.md

## Reading results

- Only PASS passes. MARGINAL (near a limit, or within one sample of it), FAIL
  and MISSING all fail.
- `window` is the contract's min-max, `actual` the median, `measured` the
  min-max seen. The hint counts
  pulses out of window, gives their range and how far past the limit the
  worst is ("up to 2x max"); more than 1% out fails even when the median is
  clean.
- `unmatched low` / `high` / `period`: pulses no edge explains (over 2x
  outside every window of that kind), one row per width cluster. Often this
  is the bug: a stall, a glitch, a wrong rate. Out-of-window pulses that
  continue the same spread are in that row, so one problem is one row.
- `first at 1.412ms (frame 0, bit 1019)` locates the first bad pulse, both from
  0. On an LED strip that is LED 1019 // 24 = 42, its bit 1019 % 24 = 11 (32
  bits per LED for RGBW). `--json` lists up to 20 per row.
- Edges MISSING across the board, or everything unmatched: wrong
  `--samplerate`, or the wrong contract for this signal.
- To see a contract's own YAML: `list_contracts` with `name`, or
  `hwcontract --show-contract NAME`.

## Guardrails

- `find_odd` finding nothing is not a pass: a signal that is wrong the same way
  every time has nothing odd in it.
- Never widen a contract's limits to make a capture pass. Fix the firmware, or
  use the contract for the chip actually on the board.
- Label every number: measured (the tool's output), datasheet (the contract),
  or your inference.
- A 0/1 capture shows timing only. Voltage levels, power and ground need other
  instruments.
- Resolution is one sample: 24MHz (41.7ns) cannot resolve a 20ns margin.
- Capture a whole frame plus its reset or gap. Start a serial capture before
  resetting the board.
- Keep the verdict's evidence (contract and input sha256, samplerate, version)
  with the firmware revision it judged.
