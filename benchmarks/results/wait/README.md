# The wait by itself (4 Dec 2026)

Raw data for [The wait by itself](../../../docs/benchmarks.md#the-wait-by-itself-no-model-two-minutes).

| file | what |
|---|---|
| `docker-2s-x3.json` | `legato bench wait --repeat 3 --json`: per action, the mean wait with a fixed 2 s sleep and with Legato's wait and how many of the three runs gave the same screen; the totals; and under `shorter`, the same script with fixed sleeps of 0 and 0.5 s |

- The same 20 scripted actions on a fresh `ghcr.io/legatolabs/desktop` container for every run (1280x800): commands
  typed in a terminal, a menu and a second window opened and closed, a word selected. Seventeen are drawn within
  half a second; two are jobs that print their progress for about a second; the last is the limit case below. No
  model is called.
- The run with the 2 s sleep is the reference: every other run's screenshot after each action is compared with it.
  Two screens are "the same" when at most 20 pixels differ outside the bottom 24 rows, where the toolbar's clock
  ticks. The matching pairs differ by 0 pixels.
- Legato's wait: the three pairs that differ are the last action in each run, a command that prints after a second
  of silence (`sleep 1; echo slow`). The wait returns before the line appears, and the 2 s sleep shows it.
- A fixed 0.5 s sleep also misses the two jobs that print for a second (9 of 60 screens differ); no sleep at all
  misses those and the actions after them (21 of 60 differ).
- One Linux VM with 4 cores, Docker 29.9, the native in-sandbox helper from the 0.3.10 wheel.
- In one earlier run of three, two click actions differed by 78 pixels, the size of the terminal's text cursor
  (drawn solid or hollow with keyboard focus). It did not recur in 28 further trials of that click.
- To reproduce: `legato bench wait --repeat 3` with Docker running. Times depend on the machine; the screens should
  not.
