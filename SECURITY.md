# Security

Legato controls a computer, so we treat a way around its limits as a security bug.

## Report a vulnerability

Email a maintainer privately at [adi@legato.computer](mailto:adi@legato.computer) to arrange a confidential
report. Please keep vulnerability details out of public issues. We aim to reply within a few days and tell you
when a fix ships. You can choose whether to receive credit.

Only the latest release gets fixes (0.3.x today; `pip install -U legatolabs`).

## In scope

- A risky key or command (`rm`, `sudo`, Cmd+Q...) that runs without a yes, when the README says it waits.
- The MCP server performing a risky local action that requires approval without `--yes`, or acting outside the
  desktop it was given.
- Background mode on a Mac changing a window or document that isn't its own.
- An API key exposed in logs, or screenshots or tasks disclosed outside the configured model, desktop or
  recording destination.
- Code running on the host from inside `--sandbox docker`.
- The Mac app's signed `.dmg` or its update feed accepting something it shouldn't.

## Known limits, not bugs

These are in the README's [Safety and limits](README.md#safety-and-limits): the risky list is a list, not a
sandbox (a click on Delete isn't caught), and text on screen can try to instruct the model (prompt injection).
A report that makes either of them worse than documented is welcome.
