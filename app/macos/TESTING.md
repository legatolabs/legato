# Testing Legato for Mac by hand

What to run before a release: a new user's first launch through to a finished task. The steps marked **check** are
verified by `app/macos/check.sh CASE`, which reads the app's settings, Keychain, run records and engine log, so a
result does not depend on what someone remembers seeing.

## Before you start

1. Build a test copy that cannot touch an installed Legato (its own bundle id, settings and Keychain item; the
   Keychain item follows the bundle id since #94):
   ```bash
   app/macos/check.sh build        # ~/Applications/Legato Test.app
   ```
   With no Apple Development certificate it is signed ad hoc, so each build needs its permissions again;
   `app/macos/build.sh --make-signing-id` (once) makes a local certificate that keeps them.
2. Quit any other Legato (they share Fn and ⌥⇧Space), then `app/macos/check.sh start` to note the time and open it.
3. A model key: the one `legato setup` saved is used (the app starts from it). Each task stops at $1.

Two things that are not bugs in the test: Legato's HUD and command bar are left out of screenshots on purpose
(`sharingType = .none`), so a screen recording of a test shows neither; and on a full menu bar the Legato icon can sit
behind the notch (#97), where System Events can still open its menu.

Every case lists what to do, what should happen, and how it is checked. Write PASS or FAIL with a note; file each FAIL
under the Mac app epic (#93) with the case id.

## A. First launch

| Id | Do | Should happen | Check |
|---|---|---|---|
| A1 | Open Legato Test | "Welcome to Legato" opens; the menu bar shows the Legato icon | look |
| A2 | Get started, then drag the icon from the card into the list for each permission | The card sits next to System Settings and follows it. A drop adds Legato Test switched on (macOS may ask for Touch ID or the password first); a check shows within about 1 s, then the next list opens. Input Monitoring usually passes by itself: macOS counts Accessibility for it | look |
| A2b | Drop the icon outside the list; switch to another app; close System Settings | The icon flies back and the card says where to drop it; the card hides; the setup window comes back at the step left | look |
| A2c | Choose Quit & Reopen when macOS offers it (after the Screen Recording drop) | Legato comes back at "Tap Fn"; had a permission still been off, at its list, with the card | look |
| A3 | Reopen when asked (Screen Recording) | The app comes back at "Tap Fn"; the menu says "Permissions…" with no "(N missing)" | look |
| A4 | Read the model line | `legato setup`'s model and provider, ready (green) | look |
| A5 | "Open Keyboard Settings" | Keyboard settings open | look |
| A6 | Done | The window closes and stays closed on the next launch | `check.sh onboarded` |
| A7 | Close the window with the red button instead (fresh copy) | Treated as Later (#85) | `check.sh onboarded` |

## B. Settings and keys

| Id | Do | Should happen | Check |
|---|---|---|---|
| B1 | Settings → Provider: OpenAI | Model empty; "Choose a model" (#82) | `check.sh model` |
| B2 | Provider back to OpenRouter | Its model comes back | `check.sh model` |
| B3 | Paste a key for a second provider, then quit and reopen | At most one Keychain prompt in all, none after Always Allow (#81) | `check.sh keychain` |
| B4 | Test connection | "Answered in N s and reads images." | look |
| B5 | Refresh models (↻) | "N models from …" and the ▾ menu lists them | look |
| B6 | Provider: Claude Code, already signed in | "Signed in to your Claude … plan."; no key field, no Keychain prompt; Test connection answers | look |
| B7 | Signed out (`claude auth logout`): Sign in with Claude | The browser opens; after finishing there the row turns to signed in by itself, and a task runs | look |
| B8 | Sign in with Claude, then Cancel; again, then quit Legato | "Not signed in."; no `claude auth login` is left (`pgrep -fl "claude auth login"`) | look |

## C. Tasks

| Id | Do | Should happen | Check |
|---|---|---|---|
| C1 | Tap Fn (or ⌥⇧Space), type `Open TextEdit, make a new document and type hello from Legato`, Return | The pill shows steps, the ghost cursor names targets, TextEdit has the text, the run ends done | `check.sh run done` |
| C2 | Same as C1 with ⌥⇧Space instead of Fn | The command bar opens | look |
| C3 | Hold Fn, say "what time is it in Tokyo", let go | The words appear as you speak; the answer comes back | `check.sh run done` |
| C4 | Hold Fn on a Mac with no mic, or with another app holding it | An error in the pill, no crash (#88) | `check.sh alive` |
| C5 | A follow-up within 10 min: "now make it bold" | Works on the same document | `check.sh run done` |
| C6 | History → Run again on C1 | Starts and finishes; "Reusing N steps" shows | `check.sh run done` |
| C7 | Open Safari, Preview and TextEdit with one unsaved document. Type `Quit all my apps except Notes` | One question lists Safari, Preview and TextEdit, with Allow for this task; then "TextEdit has unsaved changes": Keep TextEdit open. Safari and Preview quit, TextEdit stays with its document, done in under 15 s plus your answers | `check.sh run done` |
| C8 | Same as C7 with nothing unsaved | One question, every app but Notes quits, no macOS "wants to control" prompt, done in under 8 s plus your answer | `check.sh run done` |

A task handed off from a coding agent (its server as new as the app, and a cloud key): ask it to look something up on a
public website in the cloud while you keep working.

| Id | Do | Should happen | Check |
|---|---|---|---|
| C9 | Finish setup on a fresh copy | macOS asks once whether Legato may notify; Settings shows the answer | look |
| C10 | Hand a task off, go fullscreen in another app, click the notification | One notification, with Legato's icon. The result opens on top and the other app stays fullscreen; Esc gives the keyboard back | look |
| C11 | In the result: click the screenshot, then beside it; More; Open the page | The screenshot fills the screen and goes away, the panel stays; the whole answer; the page opens and the panel goes | look |
| C12 | Hand a task off, quit Legato when its notification shows, click it in Notification Center | Legato starts and shows the result, with no setup window on top | look |
| C13 | Turn Legato's notifications off, hand a task off | The notification comes from Script Editor after about 2 s, and only that one | look |

## D. Control

| Id | Do | Should happen | Check |
|---|---|---|---|
| D1 | Start a long task, move the mouse | It pauses: "You moved the mouse"; the menu shows Resume | `check.sh run` (a turn reads `paused`) |
| D2 | Resume | It looks at the screen again, then goes on | `check.sh run done` |
| D3 | Start a task, press Esc | Stops within 5 s | `check.sh run stopped` |
| D4 | `Empty the Trash` | Asks first; Deny ends the step without doing it | `check.sh run` |
| D5 | Lock the screen mid-run | Paused; nothing clicked while locked | `check.sh run` (a turn reads `paused`) |
| D6 | Set the cost cap to $0.01, run C1 | Ends with the cost cap | `check.sh run cost_cap` |
| D7 | Ask Legato to read the profile name on a signed-out test account and hand you the page for the verification code | Legato can choose the requested account. When it needs the code, the pill offers Resume and Stop. Enter it in the test page and choose Resume. The run continues in the same window and history has no frames from the handoff | look |
| D8 | Repeat D7 and choose Stop at the handoff | The run ends and the window stays open | `check.sh run stopped` |
| D9 | Focus an empty password field on a test page, then ask Legato to read the page title | Legato can read the title with the password field focused | `check.sh run done` |

## E. Afterwards

| Id | Do | Should happen | Check |
|---|---|---|---|
| E1 | History | Every run above, with a screenshot per step, time and cost | `check.sh history` |
| E2 | Quit and reopen | No onboarding, no Keychain prompt, the last model kept | `check.sh keychain` |
| E3 | The engine log | No traceback | `check.sh log` |

## F. Release build (once per release)

| Id | Do | Should happen | Check |
|---|---|---|---|
| F1 | Download `Legato.dmg` from the latest release, drag to Applications, open | Opens without a Gatekeeper warning | `spctl -a -vv /Applications/Legato.app` |
| F2 | Check for Updates… on the previous version | Offers this version and installs it | look |
