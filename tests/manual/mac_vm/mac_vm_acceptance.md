# Test foreground input in a local macOS VM

This test uses two disposable AppKit apps in the guest. Legato drags a fresh payload from one app to the other, then uses Command-J to invoke a menu item in the receiving app. A human types a random marker into a blank document on the host during the run.

1. Start the persistent VM you intend to test, unlock its graphical desktop, and check its SSH alias and permissions using the VM setup guide. Use the same Legato version on both ends, with the guest environment at `$HOME/.legato-vm`. The guest needs a normal desktop Space and room for two windows. Keep it free of other users and focused dialogs during this test.
2. In the host environment, use the MCP Python SDK 1.19 or newer. Keep `mac_vm_acceptance.py`, `mac_vm_acceptance_apps.py`, `seat_overlap_client.py`, and `seat_overlap_monitor.py` together. Allow the host runner Accessibility and Screen Recording so it can verify the focused document.
3. Open an empty, saved plain-text document in windowed TextEdit **on the host**. Start the runner in the host Terminal using your SSH alias and the absolute path to that document.

   ```bash
   python tests/manual/mac_vm/mac_vm_acceptance.py --mac-vm legato-guest --foreground-document /absolute/path/to/blank.txt
   ```

4. Note the printed digits and return the caret to the document. At the bell, type the digits by hand at about two per second. Keep TextEdit focused until the runner prints its report. The marker stays in this disposable host document. No host virtual display is attached.

A pass requires two distinct guest app PIDs. AppKit must deliver a left-button drag to the source and its run-specific payload to the destination. The destination must then observe Command-J through its native menu. On the host, the runner checks the focused document, reads back the exact marker, counts the corresponding HID key-downs, and measures whether the document grew during a guest drag or shortcut MCP request. That interval includes transport and screen settling. The result covers these two fixture apps on this VM.

The second SSH connection streams the fixture into a temporary guest directory. Closing that connection ends its two test apps. Keep the VM running and leave the persistent guest login available afterward. A timeout or refused action fails the run. An SSH GUI permission failure must be resolved for the guest's SSH-launched Python before trying again. Review the first error on stderr for the failed stage.
