# DeskBridge

DeskBridge shares a keyboard, mouse, plain-text clipboard, and files between two Windows or macOS computers. Move the pointer across the edge of your main display to control the other computer. You can also stream an individual window and choose whether the other computer can interact with it.

DeskBridge is a source preview for two computers. Each computer keeps its own display, and the displays can be arranged side by side.

## Install

Install Python 3.11 or newer with Tk on both computers. The [python.org installers](https://www.python.org/downloads/) include Tk. On macOS you can also use Homebrew Python with its matching Tk package. Run `python -m tkinter` with your chosen interpreter to check that Tk opens a window.

Clone this repository or use **Code → Download ZIP** on GitHub. Open a terminal in the directory containing `pyproject.toml`.

### Windows

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -m deskbridge
```

After installation, you can double-click `Start-DeskBridge.cmd`. The launcher uses the virtual environment in the project directory when available, with the virtual environment in your home directory as a fallback.

### macOS

```sh
python3 -m venv .venv
./.venv/bin/python -m pip install .
./.venv/bin/python -m deskbridge
```

You can also run `./Start-DeskBridge.command` to create the environment and install dependencies on first launch. If you downloaded a ZIP and the launcher lacks execute permission, run `chmod +x Start-DeskBridge.command` first.

On macOS, grant **Accessibility** and **Input Monitoring** permissions to the Python or terminal process that runs DeskBridge. Restart the app if prompted. Sending a window preview also needs **Screen & System Audio Recording** permission. On Windows, allow the listening TCP port on the intended private network if prompted by the firewall.

## Pair two computers

1. On either computer, choose **Host a connection**, set the peer display to **Left** or **Right**, and select **Connect**. The default TCP port is `47671`.
2. On the second computer, choose **Join with an invite**, enter the host's address, port, and invite code, then set the display position from that computer's perspective. The directions should usually be opposite.
3. Move the pointer away from the display edge, then push it toward the peer display. You can also use **Switch control**. Local mouse or keyboard activity reclaims control, and the computer that handed it off can press **F12** to take it back.

| Connection | Setup |
| --- | --- |
| Local network | Enter the host's Wi-Fi or Ethernet address on the joining computer. Both devices must be able to reach each other. |
| Across networks | Connect both devices to the same private VPN, bind the listener to the host's VPN address, and enter that address when joining. |
| Direct Ethernet | Connect both computers by Ethernet, enable **Direct Ethernet** on both, and select the adapter connected by the cable. Enter the host's wired IPv4 address. |

A direct Ethernet link may use automatically assigned `169.254.x.x` addresses. You can also assign two addresses in the same subnet, such as `192.168.77.1` and `192.168.77.2` with mask `255.255.255.0`. USB adapters work when both operating systems expose them as network interfaces.

Pair only with devices you trust, send the invite through a trusted channel, and keep the listening port off the public internet. Each invite contains the listener's certificate fingerprint and a fresh pairing secret. DeskBridge transfers data over authenticated TLS 1.3. The joining computer remembers the last successful host address locally.

## Clipboard, files, and windows

- **Clipboard.** New plain-text copies sync during the session. DeskBridge maps Windows Ctrl to macOS Command for common shortcuts.
- **Files.** Drop files into the send area or select **Send files…**. The receiver chooses which files to accept. DeskBridge saves them to Downloads by default and numbers duplicates. The limit is 20 GiB per regular file. Folder transfers, native cross-screen file dragging, and resuming interrupted transfers are outside the current scope.
- **Window sharing.** Select **Choose a window to share**, then choose **Share now** or **Share by dragging to the edge**. The receiving computer opens a live preview. To allow clicks, drags, scrolling, and common keystrokes, enable **Allow the other computer to control this window** before sharing and keep the source window in the foreground.

Keyboard and mouse sharing supports common ANSI keys, modifiers, pointer movement, mouse buttons, and scrolling on the primary display. Lock screens, secure desktops, and full-screen games are outside the supported scope. On disconnect or heartbeat timeout, DeskBridge releases remotely held keys and buttons.

## Troubleshooting

- **Connection times out.** Confirm that the host is waiting for pairing and that the joining computer uses the correct host address and port. Check firewall rules and Wi-Fi guest isolation. On macOS, `nc -vz -G 3 HOST 47671` checks TCP connectivity.
- **The server identity does not match the invite.** Copy the invite again from the currently waiting host. Creating a new connection generates a new invite.
- **The preview is black.** Keep the source window visible, check macOS screen recording permission, or try sharing a different window. Some protected windows cannot be captured.

## Development

```sh
python -m pip install -e .
python -m pip check
python -m unittest discover -s tests -v
```

GitHub Actions builds the source distribution and wheel, then tests the installed wheel on Windows and macOS. Automated tests cover loopback pairing, file transfers, window frames, and simulated input. Use two devices for hands-on verification of system permissions, screen capture, cross-screen input, and network configuration.

When reporting an issue, include both operating system versions, the Python version, the connection type, and steps to reproduce it. Remove invite codes and personal information from logs before posting.

## License

DeskBridge is licensed under the [MIT License](LICENSE). Dependencies have their own licenses.
