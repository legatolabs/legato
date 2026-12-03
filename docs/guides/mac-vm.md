# Drive a persistent macOS VM

An agent in a macOS guest has a whole Mac desktop of its own: real clicks, drags, saves and several apps, with its own
pointer and keyboard. Your screen, pointer and keyboard are not touched, so you keep working, and two guests give
two agents a Mac each. It is experimental.

## One command (experimental)

On an Apple silicon Mac with [Tart](https://tart.run/quick-start) installed:

```sh
legato vm create                                        # once: a guest named legato-1, left running with no window
legato run "Make a folder Reports on the Desktop" --desktop vm   # your saved model, in a guest that is free
legato mcp --desktop vm:legato-1                        # or hand that desktop to a coding agent
```

`legato vm create` clones Cirrus Labs' macOS image (Tart downloads it the first time: tens of GB), boots it, gives it
an SSH key of its own, installs this version of Legato in it and checks that its screen can be captured and driven.
A second `legato vm create` makes `legato-2`; macOS runs at most two macOS guests at once.

- **Where things run:** the agent, your model's key and every model call stay on your Mac. Actions, shell commands
  and screenshots cross to the guest over SSH, on the host-only network Tart gives it. `legato run --desktop vm` uses the
  same setup as a Mac's own screen (one plan per turn, a shell and checked AppleScript), with the shell and
  AppleScript running in the guest.
- **Which guest:** `--desktop vm:NAME` picks one, and `--desktop vm` takes the first that no other agent is using. A guest
  holds one agent at a time. `legato setup --desktop vm` makes it the default; in Python,
  `legato.run(task, desktop="vm")` or `legato.vm.desktop("legato-1")`.
- **A stopped guest is started** when a run needs it, and stays running afterwards with its apps open.
  `legato vm stop NAME` shuts it down; `legato vm list` shows what is running.
- **To watch it or sign in to apps,** `legato vm stop NAME`, then `legato vm start NAME --show` opens its window.
  The guest has none of your files or sign-ins until you put them there.
- **Risky actions** (a typed `rm`, Cmd+Q: [the list](../sandboxes.md#this-computer)) are asked about in your
  terminal before they run in the guest, and refused when nobody can answer; `--yes` allows them.
- **Security:** the image's account has a published password. Create signs in with it once to install the key, then
  turns SSH sign-ins by password off in the guest, and says so if it could not. The guest's host key is recorded on
  that first connection and required afterwards. The image also has System Integrity Protection off: treat the guest
  as a workspace for agents, not a place for secrets.
- **Other images:** `legato vm create --image IMAGE --user NAME` with `LEGATO_VM_PASSWORD` set to that account's
  password. The image needs Remote Login on, a logged-in desktop, a Python 3.10 or newer from Homebrew, and
  Screen Recording and Accessibility allowed for SSH sessions.
- `legato vm update NAME` installs the Legato you have now in the guest after you upgrade; `legato vm check NAME`
  says whether its screen can be driven; `legato vm ssh NAME` opens a shell in it; `legato vm delete NAME` removes it
  and its disk.

The rest of this page sets a guest up by hand, in any VM manager. `--desktop vm:ALIAS` (or `--mac-vm ALIAS`) takes
its SSH alias the same way.

The MCP client runs on your Mac. OpenSSH carries its requests to a macOS guest on the same machine. Legato runs inside the guest's graphical login, where the OS routes clicks, typing, keyboard shortcuts and drags to guest apps. The VM keeps its apps, files and sign-ins between MCP connections. The whole guest screen is visible to the agent.

## Prepare a local guest

1. On an Apple silicon Mac, create a macOS guest with an Apple Virtualization-based VM manager. In VirtualBuddy, click **+**, choose **macOS**, pick a compatible restore image and complete setup. An existing persistent guest also works. Start it, sign into its GUI and leave it unlocked. For the first test use an empty guest account. The fixture needs no personal files, signed-in apps or host shares. Turn off clipboard sharing and Handoff for this test. [VirtualBuddy setup](https://github.com/insidegui/VirtualBuddy#installing-macos-or-linux)
2. In the **guest**, enable **System Settings → General → Sharing → Remote Login** for the guest test account. Configure the host's SSH public key for that account and identify the guest's reachable address. Use a private host-to-guest network. Verify the guest host-key fingerprint on first connection against the fingerprint shown inside the VM. In guest Terminal, run `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.
3. On the **host**, give that connection an alias in `~/.ssh/config`. Substitute the guest address and short account name below. If using a dedicated key, include its `IdentityFile` and set `IdentitiesOnly yes`.

```sshconfig
Host legato-guest
    HostName GUEST_ADDRESS
    User GUEST_USER
```

Run `ssh legato-guest /usr/sbin/sysctl -n hw.model` from the host. An Apple silicon macOS guest reports a model such as `VirtualMac2,1`. Keep Remote Login and guest input permissions scoped to the guest.

## Install Legato in the guest

Use native arm64 Python 3.10 or newer in the guest. In guest Terminal, create the environment at `~/.legato-vm`.
The host starts this interpreter over SSH. Install the same Legato version on the host and in the guest.

```sh
python3 -m venv ~/.legato-vm
~/.legato-vm/bin/python -m pip install legatolabs
```

On the **host**, check the guest through its alias:

```sh
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes legato-guest \
    'exec "$HOME/.legato-vm/bin/python" -I -m legato.mac_vm --check'
```

The preflight checks the machine model, graphical session, Accessibility and Screen Recording in the process context used by this connection. If it reports a missing grant, open **Privacy & Security** inside the guest, allow the responsible guest executable reported by macOS and reconnect. An SSH session that cannot access the logged-in GUI will fail the check. Success in guest Terminal alone does not verify the SSH connection.

## Connect an MCP client

Configure the client to start `legato` with arguments `["mcp", "--mac-vm", "legato-guest"]`. Use `desktop_open()` for the guest's current screen. Use the same desktop ID for actions across apps. One MCP connection claims that guest's foreground. Disconnect it to give the next client control. You can shut down or resume the VM in its VM manager.

For two agents at once, run two guests and start one server per guest, such as `legato mcp --mac-vm legato-guest` and `legato mcp --mac-vm legato-guest-2`. Each agent has its own desktop, keyboard and pointer. Legato does not create guests, split a task between them or copy your sign-ins into them.

Start with the opt-in [input isolation test](https://github.com/legatolabs/legato/blob/main/tests/mac_vm_acceptance.md). It exercises a native drag between two guest processes and a keyboard shortcut while you type on the host. The [two-guest test](https://github.com/legatolabs/legato/blob/main/tests/mac_vm_parallel.md) repeats it in two guests at once. A VM on Apple silicon is required to validate the actual GUI.

Migrating selected files or installing apps in a guest is a separate setup choice. Apps can ask you to sign in again. Apple's macOS Tahoe license specifies the permitted uses and instance count for virtualized copies in section 2B(iii). [Using iCloud with macOS VMs](https://developer.apple.com/documentation/virtualization/using-icloud-with-macos-virtual-machines) · [macOS Tahoe license](https://www.apple.com/legal/sla/docs/macOSTahoe.pdf)
