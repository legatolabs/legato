# Two local macOS guests while you type on the host

Use this check after the single-guest drag passes. It uses the same Legato install on the host and in each guest. One host Mac must have capacity for both guests simultaneously.

1. Reuse the headless guest from the passing run. Prepare a second separately booted macOS guest on the same Mac, each with its own VM identity, SSH alias and verified host key. For a Tart clone, confirm both instances have distinct guest network addresses. Keep their graphical logins unlocked and clipboard sharing off. Use disposable accounts. Each guest needs Legato at `~/.legato-vm`. A clone of a prepared base may already have it.
2. Run the existing guest preflight through each SSH alias. Substitute your second guest's alias below. A wrong, sleeping or locked guest must be corrected before the test.

   ```sh
   ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes legato-guest \
       'exec "$HOME/.legato-vm/bin/python" -I -m legato.mac_vm --check'
   ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes legato-guest-2 \
       'exec "$HOME/.legato-vm/bin/python" -I -m legato.mac_vm --check'
   ```

3. In host TextEdit, open a fresh, empty, saved plain-text file. Use the host Python environment from the single-guest test and run this command from the repository root. Replace the interpreter and document paths with actual paths.

   ```sh
   python tests/manual/mac_vm/mac_vm_parallel.py \
       --mac-vm legato-guest legato-guest-2 \
       --foreground-document "/absolute/path/to/blank.txt"
   ```

4. When the runner prints ten digits, focus the blank host document. At the bell, type the digits once, at about two per second without Return. Keep that document focused until the report. The key count includes corrections such as Backspace. If the check fails, save the first error.

Each MCP connection first drags a unique payload between two native guest apps. The host then sends Command-J to both target apps. Each target reports entry into its native menu callback and holds there until the host releases it. The bell sounds after **both** entries have been observed. A pass requires the exact host text and physical key count before release, both token-bound completions, and continuous sampled host focus. This establishes overlapping native callbacks on two distinct guest boots. The deliberate hold measures input isolation. It cannot be used to calculate task speedup.

The test closes its fixtures and MCP connections. Your VMs stay running. For a hardware-free check of the runner, use the same test environment with pytest installed:

```sh
python -m pytest -q tests/mac_vm/test_mac_vm_parallel.py tests/mac_vm/test_vm_barrier_fixture.py
```
