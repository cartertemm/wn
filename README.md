# wn

Windows 11 on your Apple silicon Mac, fast enough to forget it is a virtual
machine. Guaranteed.

Parallels works well, but it costs money every year. UTM is free, but its default Windows
experience is slow and leaves audio, the camera, the microphone, and other Mac
hardware unfinished. Getting everything working takes more tinkering than it
should.

`wn` handles that work for you by creating a fast Windows 11 ARM virtual
machine in UTM with working audio, microphone, camera, networking, battery
status, and optional shared folders. Setup is unattended and the finished VM can be controlled from the
terminal, either by you, your scripts, or your agents.

## What you get

**Near-native speed.** `wn` uses Apple's hardware virtualization with a UTM
configuration tested on Apple silicon. Published Geekbench 6 results on an M4
Mac mini put UTM at 3144 single-core and 8788 multi-core, compared with 3141
and 7958 in Parallels.

**Mac hardware in Windows.** Speakers, microphone, camera, keyboard, mouse,
networking, and battery status work in the guest. Audio is tuned for low
latency, including screen reader use. You won't notice that  you're using a VM.

**A simple unattended install.** Run setup, answer a few questions, and wait
for your Windows desktop. `wn` downloads Windows, builds the VM, installs the
drivers and guest tools, and finishes the configuration. The installation takes
about ten minutes on an M4 Pro after the downloads are complete.

**Your apps, installed for you.** Setup can install apps such as NVDA, JAWS,
Winget, the classic (and superior) Windows 7 task manager, and Scoop while it builds the VM, making them ready when you first sign
in.

**Ready for coding agents.** Start Codex or Claude Code in the cloned
repository. It can discover the CLI and control the VM without an integration
or additional instructions.

## Quick start

You need an Apple silicon Mac with macOS 15 or later, about 50 GB of free
space, and [uv](https://docs.astral.sh/uv/getting-started/installation/). `wn`
runs Windows in [UTM](https://mac.getutm.app) 5.0.8 or later. If you don't have
it, setup will offer to install and set it up for you.

```sh
git clone https://github.com/cartertemm/wn
uv tool install -e ./wn
wn setup
```

`uv tool install -e` puts `wn` on your `PATH` so you can run it from any
folder. It runs the code in the cloned folder. To update it, run `git pull` in
that folder, then run `uv tool upgrade wn` to install any new packages it
needs. If `wn` is not found, run `uv tool update-shell` and open a new
terminal.

Press Return to keep each default. The apps and the Windows edition are menus.
Use the arrow keys to move through a menu, and press Space to select or
unselect an app. Press Return to accept your choice, or press Escape or
Control+C to cancel setup.
Once you've answered all the questions, grab a book or a coffee and wait. Setup will tell you when the VM is
ready.

## Unattended setup

The interactive setup lets you choose the Windows user and password, VM name,
CPU and memory, disk size, Windows edition, whether to run without a display
window, and which apps to install. The defaults create a Windows 11 Pro VM
with a 64 GB disk, a display window, and the NVDA screen reader. The VM gets up
to 8 CPU cores and half of your Mac's memory, from 4 GB to 8 GB.

Windows 11 needs at least 2 CPU cores, 4 GB of memory, and a 64 GB disk. If you
choose less, setup warns you and asks whether to continue. With `--yes`, it
shows the warning and continues.

For a fully unattended run, pass `--yes` with any settings you want to change:

```sh
wn setup --yes --name Windows --software nvda
```

The camera and native battery are enabled by default. Use `--no-camera` or
`--no-battery` to leave either one out. Use `--headless` to create a VM without
a display window. You can change this later with `wn display on` or
`wn display off`. Run `wn setup --help` for all available settings.

### Privacy settings

You can turn off location, Find my device, diagnostic data, inking and typing,
tailored experiences, and the advertising ID during unattended setup for a more
private Windows experience. Setup asks whether to turn them all off, keep the
defaults, or customize each one.

| Setting | What it does |
|---|---|
| Location | Lets Windows and apps use your location. |
| Find my device | Lets Microsoft track where the device is, so you can find it if it is lost. |
| Diagnostic data | Sends data about how Windows runs to Microsoft. Home and Pro can only lower it to Required. Education and IoT Enterprise LTSC can turn it off. |
| Inking and typing | Sends your handwriting and typing to Microsoft to improve recognition and suggestions. |
| Tailored experiences | Lets Microsoft use diagnostic data to show you tips, ads, and suggestions. |
| Advertising ID | Gives apps an ID they use to show you personalized ads. |

## Apps

Setup can install these apps while it builds the VM. NVDA is selected by
default. If you have ideas for others, please open an issue and tell us about
them.

| Name | App |
| --- | --- |
| `nvda` | NVDA screen reader |
| `jaws` | JAWS screen reader |
| `store` | Microsoft Store, for editions of Windows that don't include it (such as IoT LTSC) |
| `winget` | Winget package manager, for editions of Windows that don't include it (such as IoT LTSC) |
| `scoop` | Scoop package manager |
| `notepad2` | Notepad2 text editor. Replaces the stock Windows Notepad. |
| `taskmgr` | The classic Windows 7 Task Manager, in place of the Windows 11 one |
| `taskmon` | Taskmon, an accessible task manager, in place of Task Manager |
| `debloat` | Win11Debloat, which removes preinstalled apps and turns off telemetry and ads with its default settings |

If you are running WN non-interactively, you can list the apps with the `--software` flag:

```sh
wn setup --yes --software nvda,jaws,winget
```

To install no apps, pass `--software none`.

If you choose more than one screen reader, setup will also ask which one should start when you
sign in. To choose without being asked, pass `--start-screen-reader`, for
example `--start-screen-reader jaws`. With `--yes`, NVDA starts.

You can choose only one of `taskmgr` and `taskmon` because both replace Task
Manager.

## Windows editions

`wn` can install these editions from Microsoft's multi-edition ARM64 ISO: Home,
Home N, Home Single Language, Pro, Pro N, Pro Education, Pro for Workstations,
Education, and Education N. It downloads that ISO from Microsoft's download
page.

It can also install Windows 11 IoT Enterprise LTSC 2024. Choose **IoT
Enterprise LTSC** in the edition menu, or pass `--edition "IoT Enterprise
LTSC"`. Microsoft doesn't offer this ISO as a public download. To get around this limitation,
`wn` downloads it from a mirror on archive.org. Before it uses the file, `wn`
checks it against a pinned SHA256 hash and file size. If the first mirror
fails, `wn` will try a second (and admittedly less reliable) one.

To install from an ISO you already have, pass `--iso PATH`:

```sh
wn setup --iso ~/Downloads/Win11_ARM64.iso
```

`wn` uses that file and skips the Windows download. It still downloads the
drivers, the guest tools, and the apps you chose. It doesn't copy your ISO to the download
cache or change it. For IoT Enterprise LTSC, `wn` first checks the file against
the pinned hash. If the hash doesn't match, `wn` shows the expected and found
hashes and asks whether to continue. With `--yes`, it shows the warning and
continues.

## Use the VM

| Command | What it does |
|---|---|
| `wn start` | Starts Windows. |
| `wn stop` | Shuts down Windows. |
| `wn status` | Shows whether each VM is running. |
| `wn ip` | Prints the Windows IP address. |
| `wn key ctrl+alt+del` | Sends one or more key combinations. |
| `wn type 'Get-ComputerInfo'` | Types text into Windows. |
| `wn mouse move 640 400 --screen 1280x800` | Moves, clicks, or scrolls the mouse. |
| `wn screenshot screen.png` | Saves the Windows screen as a PNG. |
| `wn display off` | Makes the VM headless. UTM opens no window for it. |
| `wn display on` | Brings the VM window back. |
| `wn display` | Shows whether the VM has a window or is headless. |
| `wn grab` | Sends every Mac key press to Windows. The first run builds the key helper, which requires the Xcode Command Line Tools (`xcode-select --install`). |
| `wn delete` | Deletes the default VM and its disk. Stop the VM first. See [Delete a VM](#delete-a-vm). |

Run `wn <command> --help` for the options available to a command.

Before you turn the display on or off, stop the VM. Afterward, quit and reopen
UTM.

For everyday use, type in the UTM window. Command maps to the Windows key.
Control and Option together capture or release the keyboard (with Voiceover enabled). If you do not have Voiceover on, press Control+Command+Option.

If you prefer to grab the Mac keyboard directly, or use the VM headless, run
`wn grab`. Press Control, Option, and Command together to release or
grab the keyboard. During `wn grab`, Caps Lock works as the screen reader
modifier key, for example in NVDA.

### Delete a VM

Stop the VM before you delete it. `wn delete` removes the VM, its disk, and
everything `wn` made for it on the Mac.

| Command | What it deletes |
|---|---|
| `wn delete` | The default VM. |
| `wn delete NAME` | The VM with that name. |
| `wn delete --all` | Every VM in the config, the `wn` agent, wn-agent.app, the download cache, the share files, and the config file. |
| `wn delete --cache` | Only the download cache. |

Deleting the last VM in the config also removes the `wn` agent.

## Multiple VMs

`wn` can manage more than one VM. To create another one, give it a new name:

```sh
wn setup --name Work
```

Stop every running VM before you run `wn setup`, because setup restarts UTM.

The first VM you create is the default VM. Commands act on the default VM
unless you name another one with `--vm`:

```sh
wn key --vm Work win+r
wn screenshot --vm Work work.png
```

`start`, `stop`, `status`, `ip`, `grab`, and `delete` also take the name on
its own, such as `wn start Work`. Names match exactly, including letter case.
Two VMs cannot have names that differ only in letter case, such as Work and
work.

| Command | What it does |
|---|---|
| `wn list` | Lists the VMs, their state, and the default VM. |
| `wn default` | Prints the default VM. |
| `wn default Work` | Makes Work the default VM. If UTM has a VM named Work that `wn` does not know yet, this also adds it. |
| `wn rename Work Office` | Renames the VM Work to Office, in UTM and in `wn`. |

Stop every VM before you rename one. Renaming restarts UTM. The VM's shares,
clipboard, battery, and camera keep working, and the Windows computer name
stays the same.

With no name, `wn status`, `wn shares`, and `wn agent status` report every
VM. Each share name can be used by only one VM, so two VMs cannot both have a
share named Projects. One Mac folder can be shared with only one VM. Each VM
needs a name that no other VM in UTM uses.

One `wn` agent serves every VM. It picks up new VMs and changed settings within
30 seconds. After you update `wn`, run `wn agent --install` so the agent runs
the new code.

## Shared folders

Show a folder from the Mac as a live folder in Windows:

```sh
wn share ~/Projects 'C:\Users\you\Projects'
```

The Windows folder must be missing or empty, and its parent folder must exist.
Add `--read-only` if Windows should not change the Mac files. List shared
folders and their state, or stop sharing one, with:

```sh
wn shares
wn unshare Projects
```

Windows writes reach the Mac about five seconds after a file is closed. Mac
changes reach Windows in under a second, but Windows apps that watch folders
do not receive change notifications and may need a manual refresh. Mac
symlinks do not appear in Windows. Run `wn share --help` for the full
list of file name, attribute, and path limitations.

The `wn` agent must be running while a folder is shared. If the Mac is asleep or
the agent is stopped, Windows file operations wait until the Mac side is
available again without losing data.

## Clipboard

UTM always copies text from Windows to the Mac. Mac text reaches Windows only
while the VM window has focus. A headless VM never gets it. To send Mac text to
Windows in both cases, run this while the VM is running:

```sh
wn clipboard on
```

This installs wn-clipboard in Windows. It starts when you sign in and gets
any text you copy on the Mac from the `wn` agent, which must be running. Only
plain text is sent. Check the connection with `wn clipboard status`, and stop
sending with `wn clipboard off`.

## Hardware support

### Audio and microphone

Windows uses the Mac's default speakers and microphone. Audio is configured
for low latency. The first time a Windows app records, macOS asks whether UTM
may use the microphone.

Bluetooth headphones can switch to headset mode while the microphone is
active. Sound quality returns to normal when recording stops.

### Camera

Windows sees the Mac's default camera as a standard USB webcam named
"Mac Camera." The first time it starts, macOS asks whether wn-agent may use
the camera.

The camera is active only while a Windows app is using it.

### Battery

Windows shows the Mac's charge level and power state in the taskbar, Settings,
and Device Manager. A small macOS agent keeps it in sync and also feeds
the camera to the VM.

If Windows shows the wrong battery level, run `wn agent fix`. It opens the
right page in System Settings and tells you which switch to turn on. If macOS
asks whether wn-agent may access UTM's data, choose **Allow**.

On macOS 26 or earlier, if you denied access, add wn-agent to System Settings >
Privacy & Security > Full Disk Access.

### Screen reader

NVDA is installed by default and starts when you sign in. You can also
install JAWS, or install neither. See [Apps](#apps). On an M4 Pro, the
measured time from a key press to NVDA speech was about 115 ms. While most of this latency is caused by the audio stack, work is in progress to reduce it further using every hack known to man.

## Use with a coding agent

Start your coding agent from the cloned `wn` directory and ask it to use the
Windows VM. The repository contains the CLI and its help, which gives the
agent everything it needs to start Windows, inspect the screen, and send
keyboard or mouse input.

No plugin, server, or agent-specific configuration is required.

## Key map

`wn keymap` makes a Mac key reach Windows as another key. The most common use
is Caps Lock as the screen reader key (the NVDA or JAWS key). When you install
NVDA, setup asks whether to set this up for you.

```sh
wn keymap set capslock kp_0   # Caps Lock reaches Windows as keypad 0
wn keymap list                # show your mappings
wn keymap keys                # show the key names you can use
wn keymap unset capslock      # Caps Lock works as normal again
```

Mappings work in the UTM window and in `wn grab`. In other Mac apps, your keys
work as normal.

When you map a key to a keypad key, keep Num Lock off in Windows. If Num Lock
is on, the key types a digit. If your keyboard doesn't have a Num Lock key,
press Windows+Ctrl+O to open the On-Screen Keyboard, choose **Options**, turn
on the numeric keypad, and then press **NumLock** on the On-Screen Keyboard.
In UTM's settings, turn off **Num Lock is forced on**.

Older versions of `wn` told you to set up the screen reader key with Karabiner-Elements. However, you no longer need to do this. If you followed those steps, set Caps Lock back to Caps Lock in System Settings > Keyboard > Keyboard Shortcuts > Modifier Keys.

## Current limitations

- There is no GPU acceleration yet. Windows renders the desktop on the CPU.
- Microsoft has only authorized Parallels Desktop for running Windows 11 Pro on a Mac. Windows installs with Microsoft's generic key and remains unactivated until you enter your own key in Settings.

## Roadmap

1. GPU acceleration.

## Project status and contributions

`wn` is beta software. I use it every day on my own laptop, and it works well
for me. I also want it to work for everyone who needs it.

If you run into a problem, please open an issue and tell me what happened. Bug
reports are welcome.

Contributions are welcome too, but please make them with care. AI code
generation tools can be useful, but generated code still needs to be
understood, tested, and thoughtfully integrated. Pull requests that amount to
careless AI slop will be rejected.

A lot of thought and deliberate work has gone into `wn`. While Claude has been used to write substantial portions of
the code, it only did so after considerable pushback by someone who spent time understanding what he was doing.
This is not a vibecoded product, and contributions should respect the same standard.

## Development

Run the tests on macOS:

```sh
uv run python -m unittest discover -s tests
```

The main project folders are:

1. `wn/` contains the CLI, setup code, UTM configuration, camera helper, and
   VM control code.
2. `tests/` contains the automated tests.
3. `wn/keygrab-helper/` contains the Swift keyboard helper used by `wn grab`.
4. `efi/` contains the source of the native battery firmware driver. The
   built driver is `wn/efi/wn-acpi.efi`.

## License

MIT. See [LICENSE](LICENSE).
