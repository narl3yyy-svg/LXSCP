# LXSCP

**LXSCP** is a WinSCP-style graphical SFTP client for Linux (Ubuntu/Debian and Arch) and macOS.
It uses the familiar WinSCP *Commander* layout: your local files on the left, the
remote server on the right, and a toolbar and keyboard shortcuts for moving files
between them over SSH/SFTP.

![LXSCP main window](docs/screenshot.png)

## Features

- Dual-pane commander interface (local | remote) with Name, Size, Type, Changed, Rights and Owner columns
- WinSCP-style **Login** dialog with saved sites
- SSH password, private-key file (with passphrase) and ssh-agent authentication
- Optional **Save password** and **Save passphrase** per site, stored in your system keyring
  (GNOME Keyring / KWallet on Linux, Keychain on macOS); if you don't save them, LXSCP asks when you connect
- The login dialog reopens on the last site you used, with its saved password/passphrase filled in
- Host key verification: unknown keys show the SHA256 fingerprint and must be accepted;
  changed keys are refused (keys from `~/.ssh/known_hosts` are trusted automatically)
- Upload / download of files and whole folders in a **background transfer queue**: keep browsing while
  files copy. The *Transfers* panel at the bottom shows each job's progress, speed and status, with
  **Pause**, **Resume**, **Cancel**, **Retry** and **Clear completed**; the status bar shows the overall
  progress. Transfers use their own SFTP channel, run one at a time, and saving an edited file jumps
  to the front of the queue. *View > Transfers* shows or hides the panel. The list keeps the last 200
  finished transfers (failed ones are kept longest, so you can still Retry them)
- **Safe transfers**: files are written to a temporary `.name.lxscp-part` file and only moved over the
  target once complete, so a dropped connection or a full disk never leaves a half-written file behind.
  Overwriting a file keeps its permissions
- If one file in a batch fails you choose **Retry**, **Skip**, **Skip all** or **Abort**, and get a
  summary of what was copied and skipped at the end
- Drag & drop between the panels, and from your file manager onto the remote panel
- When a file already exists you see both sides' size and date and choose **Overwrite**, **Skip**,
  **Overwrite if newer**, **Resume** (continue a partial copy) or **Rename** (keeps both as `name (1).ext`),
  with **Apply to all remaining**. Folders are merged and the question is asked for the files inside them.
  Timestamps are preserved
- Rename, delete (recursive), create folder, properties with **chmod** (checkboxes or octal)
- Quitting or disconnecting while transfers are queued asks first, then cancels them
- Local deletes go to the **trash**; `Shift+Delete` deletes permanently. Remote deletes are always
  permanent (servers have no trash) and the confirmation says so
- **Edit remote files**: opens a copy in your default application and uploads it back every time you save.
  If someone changed the file on the server in the meantime, LXSCP asks whether to overwrite it, download
  their version and reopen it, or cancel
- Remote folders load in the background, so a slow server never freezes the window
- **Tabs**: open several sessions at once (`Ctrl+T`). Each tab has its own connection, local and remote
  panels and transfer queue; the tab bar appears once a second session is open. *New Session* while
  connected opens the new session in a tab
- **Image previews** without downloading: double-click an image (or press `Space` / `F3`) to view it,
  with `←` / `→` to go through the folder's other images. The image is read into memory over a
  separate SFTP channel; nothing is saved to disk. `F4` still opens it in your own application
- **Details or Icons view** for each panel (the buttons next to the path, or `Ctrl+1` / `Ctrl+2`). The
  Icons view shows thumbnails of images (up to 20 MB each), loaded in the background for what is
  on screen; the choice is remembered for the local and the remote side
- **Back and Forward** through the folders you visited, like a web browser: the mouse's Back and
  Forward buttons, or `Alt+←` / `Alt+→` (`Cmd+[` / `Cmd+]` on macOS), separately in each panel
- **Filter** the list by typing (or `Ctrl+F`); `Esc` clears it. **Show hidden files** toggles dot
  files (`Ctrl+H`, remembered)
- Right-click: **Copy Path**, **Copy sftp:// URL**, **Open Containing Folder** (local) and
  **Open SSH Terminal Here** (`Ctrl+P`), which starts your terminal with `ssh` in that remote folder
  (`$TERMINAL`, then x-terminal-emulator, gnome-terminal, konsole or xterm; Terminal.app on macOS),
  passing the port and ProxyJump hosts
- **Compare Directories** (`Ctrl+=`) marks what is only on one side, newer, older or a different size,
  with a colour and a label in a *Compare* column (optionally including subfolders)
- **Synchronize** (`Ctrl+S`): local → remote, remote → local, or both ways (newest wins), with a
  preview of every change before anything runs. Deleting extra files on the target is off by default
  and asks again with a clear warning. The work goes through the transfer queue
- **Keep Remote Folder Up to Date** (`Ctrl+U`): while on (shown in the status bar), local files you
  change or add are uploaded automatically. Local deletes are not copied to the server
- Path bar, parent/home/refresh buttons, sortable columns (folders always first)
- Open a session from the command line: `lxscp sftp://user@host:2222/var/www` (`sftp://alias/path` works
  with `~/.ssh/config` aliases too)
- **`~/.ssh/config` support**: host aliases (HostName, User, Port, IdentityFile), `Include`, and
  **ProxyJump** through one or more jump hosts; **Import from ~/.ssh/config** creates sites from your hosts

### Keyboard shortcuts

| Action | Linux | macOS |
| --- | --- | --- |
| New session (login) | `Ctrl+N` | `Cmd+N` |
| Copy selection to the other panel's folder | `F5` | `fn+F5` |
| Copy selection to a folder you type | `Shift+F5` | `fn+Shift+F5` |
| Edit / open file | `F4` | `fn+F4` |
| Rename | `F2` | `fn+F2` |
| New folder | `F7` | `fn+F7` |
| Delete (local: to the trash) | `F8` / `Delete` | `Cmd+Delete` |
| Delete permanently | `Shift+Delete` / `Shift+F8` | `fn+Shift+Delete` |
| Properties / permissions | `F9` / `Ctrl+I` | `Cmd+I` |
| Refresh | `Ctrl+R` | `Cmd+R` |
| Compare directories | `Ctrl+=` | `Cmd+=` |
| Synchronize | `Ctrl+S` | `Cmd+S` |
| Keep remote folder up to date (on/off) | `Ctrl+U` | `Cmd+U` |
| Parent directory | `Backspace` / `Alt+Up` | `Cmd+Up` |
| Back / forward (previous folder) | mouse Back / Forward buttons, `Alt+←` / `Alt+→` | mouse buttons, `Cmd+[` / `Cmd+]` |
| Open folder / file | `Enter` | `Return` |
| Preview image | `Space` / `F3` / double-click | `Space` / `F3` |
| Details / Icons view | `Ctrl+1` / `Ctrl+2` | `Cmd+1` / `Cmd+2` |
| Switch panel | `Tab` | `Tab` |
| Filter the list | type, or `Ctrl+F` (`Esc` clears) | type, or `Cmd+F` |
| Show / hide hidden files | `Ctrl+H` | `Cmd+Shift+.` |
| Open SSH terminal here | `Ctrl+P` | `Cmd+P` |
| New tab / close tab | `Ctrl+T` / `Ctrl+W` | `Cmd+T` / `Cmd+W` |
| Quit | `Ctrl+Q` | `Cmd+Q` |

`F5` copies straight away; to have it ask for the target folder like before, tick
*View > F5 Asks for the Target Folder*.

On Mac laptops the F-keys need the `fn` key unless *Use F1, F2, etc. keys as standard function keys*
is turned on in System Settings > Keyboard.

## Connecting

Click **New Session** (`Ctrl+N`), fill in *Host name*, *Port number*, *User name* and *Password*, then
press **Login**. To keep the connection for next time press **Save**, and tick **Save password** if you
want the password remembered too. For key-based logins, choose a *Private key file* and, if the key is
encrypted, enter its *Key passphrase* and tick **Save passphrase**. Tick **Show** to see what you typed.

If no system keyring is available, LXSCP tells you when you tick a save box that the secret will go
into `~/.config/lxscp/passwords.json` instead (readable only by your user, but not encrypted).

Ticking or unticking the save boxes on a saved site and pressing **Login** updates what is stored, so
you don't have to press Save again. Next time you open the login dialog (for example after
**Disconnect**), your last site is already selected with its password and passphrase filled in.

![LXSCP login dialog](docs/login.png)

### Using `~/.ssh/config`

Type a `Host` alias from `~/.ssh/config` as the *Host name* and LXSCP uses that entry's `HostName`, `User`,
`Port` and `IdentityFile`. Anything you type in the login dialog wins over the config, except that port
22 (the dialog's default) lets the config choose the port. `Include` lines are followed.

`ProxyJump` (one or more hops, comma-separated) is supported: LXSCP logs in to each jump host in turn and
tunnels to the next one through it. Jump hosts are logged in to with your SSH keys or ssh-agent (their
own `IdentityFile` settings apply). Every hop gets the same host key check as the server itself: an
unknown key is shown for you to accept, and a changed key is refused.

**Import from ~/.ssh/config** in the login dialog creates a site for every `Host` entry without
wildcards, skipping names you already have a site for. The site stores the alias, so later changes to
your SSH config still apply.

## Install

Clone the repository first (on a Mac, `git` is offered automatically the first time you run it):

```bash
git clone https://github.com/narl3yyy-svg/LXSCP.git
cd LXSCP
```

There is one install script per platform:

| | Linux (Ubuntu/Debian, Arch) | macOS |
| --- | --- | --- |
| Install, or update after `git pull` | `./install.sh` | `./installmac.sh` |
| Uninstall (keeps saved sites) | `./install.sh --uninstall` | `./installmac.sh --uninstall` |
| Uninstall and delete all settings | `./install.sh --purge` | `./installmac.sh --purge` |
| Help | `./install.sh --help` | `./installmac.sh --help` |

To update to a newer version later:

```bash
git pull
./install.sh        # or ./installmac.sh on a Mac
```

### Linux: `install.sh`

`install.sh` detects your distribution and installs LXSCP as a native package:

- **Ubuntu / Debian** (22.04 or newer): builds `dist/lxscp_<version>_all.deb` and installs it with apt,
  which also installs `python3-pyqt6`, `python3-paramiko` and `python3-keyring`.
- **Arch Linux**: installs the build tools and runs `makepkg -si` on `packaging/arch/PKGBUILD`,
  which pulls in `python-pyqt6`, `python-paramiko` and `python-keyring`.

`sudo` asks for your password. Start LXSCP from the application menu or run `lxscp`.

<details>
<summary>Manual steps (what install.sh does)</summary>

Ubuntu / Debian:

```bash
./packaging/debian/build-deb.sh
sudo apt install --reinstall ./dist/lxscp_0.4.0_all.deb
```

Arch Linux:

```bash
sudo pacman -S --needed base-devel python-build python-installer python-setuptools python-wheel
cd packaging/arch
makepkg -sif
```

Uninstall: `sudo apt remove lxscp` or `sudo pacman -R lxscp`.

</details>

### macOS: `installmac.sh`

Works on Apple Silicon and Intel Macs with macOS 11 (Big Sur) or newer. No administrator password
is needed.

`installmac.sh`:

1. finds Python 3.10 or newer (from Homebrew or python.org). If there is none and
   [Homebrew](https://brew.sh) is installed, it installs Python with Homebrew; otherwise it tells you
   to install Python from [python.org](https://www.python.org/downloads/macos/) first;
2. creates a private Python environment in `~/Library/Application Support/LXSCP/` and installs
   LXSCP with PyQt6, paramiko and keyring into it. PyQt6 is only installed as a prebuilt package,
   using the newest release that supports your macOS version (see the table below);
3. creates **LXSCP.app** in `/Applications` (or `~/Applications` if `/Applications` isn't writable),
   with its icon, so it shows up in Launchpad and Spotlight;
4. adds an `lxscp` command if `/opt/homebrew/bin` or `/usr/local/bin` is writable.

Start LXSCP from Launchpad/Applications, or run `open -a LXSCP`.

- `./installmac.sh --uninstall` removes LXSCP.app, the `lxscp` command and the Python environment.
- `./installmac.sh --purge` also deletes saved sites, accepted host keys, LXSCP's preferences and
  the saved passwords/passphrases in your Keychain (it asks for confirmation first).

PyQt6 version installed per macOS version:

| macOS | PyQt6 |
| --- | --- |
| 14 Sonoma or newer | latest |
| 12 Monterey, 13 Ventura | 6.11 (newer releases need macOS 14) |
| 11 Big Sur | 6.7 (Qt 6.8 and newer need macOS 12) |

<details>
<summary>Troubleshooting: <code>PyProjectOptionException: qmake</code> / "Preparing metadata (pyproject.toml) did not run successfully"</summary>

This error came from older versions of `installmac.sh` on macOS 13 or older. pip found no prebuilt
PyQt6 for that macOS version and tried to compile PyQt6 from source, which needs Qt's `qmake`.
Update the repository and run the installer again; the existing environment is reused:

```bash
git pull
./installmac.sh
```

If it still fails, the installer prints your macOS version and processor type. Please include
them when you open an issue.

</details>

### Run from source (any platform)

```bash
python3 -m venv .venv
.venv/bin/pip install --only-binary PyQt6,PyQt6-Qt6,PyQt6-sip -r requirements.txt
.venv/bin/python -m lxscp
```

`--only-binary` makes pip use a prebuilt PyQt6 instead of trying to compile it from source.

## Where settings are stored

| | Linux | macOS |
| --- | --- | --- |
| Saved sites, accepted host keys | `~/.config/lxscp/` | `~/.config/lxscp/` |
| Saved passwords and passphrases | desktop keyring (GNOME Keyring / KWallet) | Keychain |
| Window size and layout, last folder, show hidden files, compare subfolders, F5 behaviour | `~/.config/lxscp/lxscp.conf` | `~/Library/Preferences/com.lxscp.lxscp.plist` |

If no keyring is available, saved passwords fall back to `~/.config/lxscp/passwords.json`, readable
only by your user. `--uninstall` keeps all of these; `--purge` deletes them.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -v
```

The test suite starts a throw-away in-process SFTP server (`tests/sftp_server.py`),
so it needs no SSH server or network access. It covers the SFTP session (host keys,
authentication, transfers, cancel, rename/delete/chmod) and drives the real main
window offscreen.

GitHub Actions runs the tests on Python 3.10-3.13, and runs the real installers end to end
(install, start, update, uninstall) on Ubuntu, in an Arch Linux container and on macOS.

## Notes

LXSCP is an independent open-source project inspired by WinSCP's workflow. It does
not use any WinSCP code or artwork and supports SFTP only.

## License

MIT © narl3yyy-svg
