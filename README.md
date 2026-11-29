# Desk Monitor 1.0
Linux desktop monitor, benchmark and movable X11 overlay. Made to be extremely light, Tested on a 4gb ram HP Pavilion G6 from a decade ago, using only 70~ MB of ram. Run `/usr/bin/python3 deskmonitor.py --install` for a per-user install, or double-click the Debian package for a system install. Requires Python 3, Tk, and X11 for the global shortcut. Intel GPU counters can use intel-gpu-tools when accessible.

Use Monitoring to choose metrics, drag the overlay, and change the global shortcut (Ctrl+Shift+F9). Choose Game FPS and an active MangoHud CSV to display the most recent logged game FPS. Configure an output_folder in MangoHud and start logging in your game. Choose the new file for each log session. The desktop overlay follows the monitor refresh interval. Compositor stacking can differ for exclusive fullscreen games.

Overview shows the last 60 seconds for the selected resource. Click GPU to see utilization and choose an adapter on multi-GPU systems. AMD uses a driver busy counter where available; the NVIDIA fallback uses nvidia-smi for the selected PCI device. Net KiB/s in Processes is the observed TCP send + receive rate for sockets visible to ss (iproute2); UDP, short-lived sockets between samples, and inaccessible sockets are outside this metric. A dash means no measurement.

The Python versions target desktop Linux, with standard procfs/sysfs. Mint/Ubuntu/Debian can use the included .deb. On other distributions install the distro equivalents of Python 3.9+, Tk, and optionally iproute2, PyGObject/GdkPixbuf and GPU tools, then use the script. Wayland desktops may run the Tk UI through XWayland; global shortcut and overlay placement depend on the compositor. No Windows or macOS support.

Processes groups by executable or script when available. Group metrics are summed; shared memory can count more than once in RSS. Expand a group to act on one process. Kill sends SIGKILL and can discard unsaved work.

The self-test runs in a graphical Linux session with `/usr/bin/python3 deskmonitor.py --self-test`. The monitor only starts workloads you explicitly select.

**[Download Desk Monitor 1.0 for Linux Mint (.deb)](https://github.com/AryaSiyan/desk-monitor/releases/download/v1.0/desk-monitor_1.0_all.deb)**

Double-click the downloaded file to install it, then open **Desk Monitor** from the applications menu.

<img width="863" height="597" alt="image" src="https://github.com/user-attachments/assets/a9a3dddb-46ae-43d5-a730-9b6c1cc52c55" />

<img width="865" height="598" alt="image" src="https://github.com/user-attachments/assets/6bd1694f-4908-4cb3-bf97-519af59db89a" />

Credits : ChatGPT Plus
