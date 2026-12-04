# The wait by itself (4 Dec 2026)

Raw data for [The wait by itself](../../../docs/benchmarks.md#the-wait-by-itself-no-model-about-a-minute).

| file | what |
|---|---|
| `docker-2s-x3.json` | `legato bench wait --repeat 3 --json`: per action, the mean wait with a fixed 2 s sleep and with Legato's wait, how many of the three runs gave the same screen, and the totals |

- The same 20 scripted actions on a fresh `ghcr.io/legatolabs/desktop` container for every run (1280x800): commands
  typed in a terminal, a menu and a second window opened and closed, a word selected. No model is called.
- Two screens are "the same" when at most 20 pixels differ outside the bottom 24 rows, where the toolbar's clock
  ticks. The 57 matching pairs differ by 0 pixels.
- The three pairs that differ are the last action in each run, a command that prints after a second of silence
  (`sleep 1; echo slow`): the wait returns before the line appears, and the 2 s sleep shows it.
- One Linux VM with 4 cores, Docker 29.9, the native in-sandbox helper from the 0.3.10 wheel. With the Python
  helper (a git checkout) one run waited 13.9 s against 40.0 s, with the same 19 of 20 screens.
- To reproduce: `legato bench wait --repeat 3` with Docker running. Times depend on the machine; the screens should
  not.
