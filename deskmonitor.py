#!/usr/bin/python3
"""Desktop monitor for Linux. Start with /usr/bin/python3 deskmonitor.py."""
from functools import lru_cache
import base64
import shlex
import signal
import platform
import configparser
import re
import tempfile
from collections import deque
import json
import os
import queue
import shutil
import subprocess
import threading
import sys
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path

MiB = 1024 ** 2
LEVELS = ("Medium", "High")
MODES = ("CPU · SHA-256", "Memory · copy", "Mixed · CPU and memory")
CLOCK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
CORES = len(os.sched_getaffinity(0))

def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as source:
            return source.read().strip()
    except OSError:
        return ""

def memory_info():
    """One consistent snapshot for the overview, overlay and benchmark."""
    fields = {}
    needed = {"MemTotal:", "MemAvailable:", "Cached:", "Buffers:", "Committed_AS:",
              "Shmem:", "SwapTotal:", "SwapFree:"}
    for line in read("/proc/meminfo").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in needed and parts[1].isdigit():
            fields[parts[0][:-1]] = int(parts[1]) * 1024
    return fields


def memory():
    fields = memory_info()
    return fields.get("MemTotal", 0), fields.get("MemAvailable", 0)


def cpu_sample():
    with open("/proc/stat") as f:
        fields = list(map(int, f.readline().split()[1:9]))
    return sum(fields), fields[3] + fields[4]

def sensors():
    paths = []
    for chip in Path("/sys/class/hwmon").glob("hwmon*"):
        if read(chip / "name") in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
            paths.extend(chip.glob("temp*_input"))
    if not paths:
        for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
            if read(zone / "type") in ("x86_pkg_temp", "cpu-thermal", "cpu_thermal"):
                paths.append(zone / "temp")
    return paths

def temperature(paths):
    values = [read(path) for path in paths]
    return max(map(int,values))/1000 if values and all(v.isdigit() and 0 < int(v) < 150000 for v in values) else None

def disk_bytes(directory):
    try:
        with open(directory + "/io", "rb", buffering=0) as source:
            data = source.read(2048)
        counts = [int(line.partition(b":")[2]) for line in data.splitlines()
                  if line.startswith((b"read_bytes:", b"write_bytes:"))]
        return sum(counts) if len(counts) == 2 else None
    except (OSError, ValueError):
        return None


def process_sample():
    records = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            with open(entry.path + "/stat", "rb", buffering=0) as source:
                raw = source.read(8192)
            name, sep, rest = raw.rpartition(b")")
            fields = rest.split(None, 22)
            if not sep or len(fields) < 22:
                continue
            pid = int(entry.name)
            records[pid] = (name.partition(b"(")[2].decode(errors="replace"),
                            int(fields[19]), int(fields[11]) + int(fields[12]),
                            int(fields[21]) * PAGE, disk_bytes(entry.path))
        except (OSError, ValueError):
            # Processes can exit or become inaccessible between reads.
            continue
    return records


PANELS = ("CPU usage", "Memory", "CPU temperature", "Graphics", "Storage · home volume",
          "Physical disk activity", "Network", "Swap")
def seconds(value):
    match = re.fullmatch(r"\s*(\d{1,8})\s*([smh]?)\s*", value.lower())
    if not match:
        raise ValueError("Enter a whole duration such as 45s, 5m or 1h.")
    result = int(match[1])*{"":1,"s":1,"m":60,"h":3600}[match[2]]
    if not 1 <= result <= 86400:
        raise ValueError("Choose between one second and 24 hours.")
    return result

def rate(value):
    for unit in ("B/s","KiB/s","MiB/s","GiB/s"):
        if value < 1024 or unit=="GiB/s":
            return f"{value:.1f} {unit}" if value else "0 B/s"
        value /= 1024

def network_sample():
    rows = {}
    for line in read("/proc/net/dev").splitlines():
        name,sep,data = line.partition(":")
        fields = data.split()
        if sep and name.strip()!="lo" and len(fields)>=9:
            rows[name.strip()] = int(fields[0]),int(fields[8])
    return rows

def disk_sample():
    records = {}
    for line in read("/proc/diskstats").splitlines():
        f = line.split()
        if len(f)<14 or not re.fullmatch(r"(?:sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+|pmem\d+)", f[2]):
            continue
        records[f[2]] = (int(f[5])*512,int(f[9])*512,int(f[12]))
    return records

def rig_details(model,driver):
    dmi = Path("/sys/class/dmi/id")
    lines = [("Computer"," ".join(read(dmi/x) for x in ("sys_vendor","product_name")).strip()),
             ("CPU",model),("Logical CPUs",str(CORES)),("Memory",f"{memory()[0]/2**30:.2f} GiB usable"),
             ("Operating system",platform.freedesktop_os_release().get("PRETTY_NAME","Linux") if hasattr(platform,"freedesktop_os_release") else platform.system()),
             ("Kernel",platform.release()),("Architecture",platform.machine()),("Graphics driver",driver)]
    for card in Path("/sys/class/drm").glob("card[0-9]*"):
        if card.name[4:].isdigit():
            dev = card/"device"
            lines.append((card.name," ".join(filter(None,[read(dev/"vendor"),read(dev/"device"),(dev/"driver").resolve().name]))))
    for name in disk_sample():
        dev = Path("/sys/block")/name
        size = read(dev/"size")
        lines.append((name,read(dev/"device/model")+"  "+(f"{int(size)*512/2**30:.1f} GiB" if size.isdigit() else "")))
    if shutil.which("lspci"):
        try:
            pci=subprocess.run(["lspci","-nn"],capture_output=True,text=True,errors="replace",timeout=2)
            for row in pci.stdout.splitlines():
                if any(x in row.lower() for x in ("vga compatible","3d controller","display controller")):
                    lines.append(("GPU",row.partition(": ")[2]))
        except (OSError,subprocess.TimeoutExpired):
            pass
    lines.extend((("Motherboard",read(dmi/"board_name")),("BIOS",read(dmi/"bios_version")),
                  ("Network interfaces",", ".join(network_sample()))))
    return "\n".join(f"{label}   {value.strip()}" for label,value in lines if value.strip())

def matching_instances(path):
    try:
        args = shlex.split(desktop_fields(path).get("exec",""))
    except ValueError:
        return []
    if not args or any("%" in a for a in args):
        return []
    exe = shutil.which(args[0])
    if not exe:
        return []
    result = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            pid = int(proc.name)
            if pid==os.getpid() or proc.stat().st_uid!=os.getuid() or not (proc/"exe").samefile(exe):
                continue
            argv = (proc/"cmdline").read_bytes().rstrip(b"\0").split(b"\0")
            if [os.fsdecode(a) for a in argv[1:]]==args[1:]:
                result.append(pid)
        except (ValueError,OSError):
            continue
    return result

def gpu_adapters(root=Path("/sys/class/drm")):
    adapters = []
    for card in sorted(root.glob("card[0-9]*")):
        device = card/"device"
        if not card.name[4:].isdigit() or not (device/"driver").is_symlink():
            continue
        driver = (device/"driver").resolve().name
        busy = device/"gpu_busy_percent"
        awake = read(device/"power/runtime_status") != "suspended"
        raw = read(busy) if awake else ""
        direct = raw.isdigit() and int(raw) <= 100
        vendor = {"0x1002":"AMD","0x8086":"Intel","0x10de":"NVIDIA"}.get(read(device/"vendor"),driver)
        label = f"{vendor} · {card.name}"
        clock = next((path for path in (card/"gt/gt0/rps_act_freq_mhz",card/"gt_act_freq_mhz",
                                        card/"gt_cur_freq_mhz") if path.exists()),None)
        rank = (not direct, not awake, read(device/"boot_vga")!="1", card.name)
        adapters.append((rank,label,driver,busy,clock))
    return [item[1:] for item in sorted(adapters)] or [("GPU","GPU",None,None)]

class IntelMeter:
    """Read the optional i915 render engine counter only while requested."""
    def __init__(self, root, pmu=None, card=None):
        self.root = root
        self.card = card
        self.pmu = pmu
        self.fd = None
        self.last_count = None
        self.failed = ""
        self.proc = None
        self.detail = ""
        self.percent = None
        self.errors=None
        self.buf = ""
        self.decoder = json.JSONDecoder()

    def open_counter(self):
        """Open only the i915 render engine event exported by this GPU."""
        if not self.pmu:
            return None
        import ctypes
        import struct
        machine = platform.machine()
        syscall = {"x86_64":298, "i686":336, "i386":336, "aarch64":241}.get(machine)
        if not syscall or (machine=="x86_64" and struct.calcsize("P")!=8):
            return None
        event = read(self.pmu/"events/rcs0-busy")
        match = re.fullmatch(r"config=(0x[0-9a-fA-F]+|[0-9]+)", event)
        mask = read(self.pmu/"cpumask")
        kind = read(self.pmu/"type")
        if not match or not kind.isdigit() or not re.fullmatch(r"[0-9,-]+",mask):
            return None
        cpu = int(re.split("[-,]",mask)[0])
        attr = struct.pack("=IIQ",int(kind),64,int(match[1],0)).ljust(64,b"\0")
        fd = ctypes.CDLL(None).syscall(syscall,ctypes.c_char_p(attr),-1,cpu,-1,8)
        return fd if fd >= 0 else None

    def sample_counter(self, now):
        if self.fd is None:
            return
        try:
            raw = os.read(self.fd,8)
            if len(raw)!=8:
                raise OSError("Incomplete counter")
        except OSError:
            self.stop()
            self.failed = self.detail = "Render counter became unavailable."
            return
        count = int.from_bytes(raw,sys.byteorder)
        if self.last_count:
            stamp, previous = self.last_count
            if now-stamp < .1:
                return
            self.percent = min(100,max(0,(count-previous)/((now-stamp)*1e7)))
            self.detail = "Render engine usage · i915 hardware counter"
        self.last_count = now,count

    def start(self):
        if self.failed:
            self.detail = self.failed
            return
        if self.fd is not None or self.proc:
            return
        self.fd = self.open_counter()
        if self.fd is not None:
            self.detail = "Waiting for GPU counter…"
            return
        try:
            self.errors=tempfile.TemporaryFile()
            device_args = ["-d","drm:/dev/dri/"+self.card] if self.card else []
            self.proc = subprocess.Popen(["intel_gpu_top",*device_args,"-J","-s","2000","-o","-"],
                                         stdout=subprocess.PIPE, stderr=self.errors)
        except OSError:
            if self.errors:self.errors.close()
            self.failed = self.detail = "Intel GPU utility unavailable. Checking visible applications for activity."
            return
        self.detail = "Waiting for GPU counter…"
        self.buf = ""
        self.root.createfilehandler(self.proc.stdout, tk.READABLE, self.receive)

    def receive(self, stream, mask):
        data = os.read(stream.fileno(), 65536)
        if not data:
            self.errors.seek(0)
            lines=self.errors.read(2048).decode(errors="replace").strip().splitlines()
            self.stop()
            error = " ".join(lines).lower()
            if "get_num_gts" in error:
                reason = "Intel GPU utility could not detect this GPU’s render hardware."
            elif "permission" in error or "permitted" in error:
                reason = "Access to the Intel hardware counter is restricted."
            else:
                reason = "Intel GPU utility returned no readable render counter."
            self.failed = self.detail = reason + " Checking visible applications for activity."
            return
        self.buf += data.decode("utf-8", "replace")
        while self.buf:
            self.buf = self.buf.lstrip(" \r\n\t[],")
            if not self.buf:
                break
            try:
                obj, end = self.decoder.raw_decode(self.buf)
            except ValueError:
                if len(self.buf) > 1024*1024:
                    self.stop()
                    self.failed = self.detail = "Unsupported Intel GPU counter output."
                break
            self.buf = self.buf[end:]
            engines = obj.get("engines") if isinstance(obj, dict) else None
            if not isinstance(engines, dict):
                engines = {}
            readings = [v.get("busy") for k,v in engines.items()
                        if isinstance(v,dict) and ("render" in k.lower() or k.lower().startswith("rcs"))]
            valid = [v for v in readings if type(v) in (int,float) and 0<=v<=100]
            self.percent = max(valid, default=None)
            self.detail = "Render counter unavailable" if self.percent is None else f"Render engine {self.percent:.0f}%"

    def stop(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
            self.last_count = None
        if self.proc:
            self.root.deletefilehandler(self.proc.stdout)
            self.proc.terminate()
            try:
                self.proc.wait(timeout=.3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
            self.errors.close()
            self.proc = None
        self.detail = ""
        self.percent = None

def workload(kind, size, duty, deadline, stop, results, cpu_block=None):
    count = 0
    error = ""
    try:
        if kind == "CPU":
            import hashlib
            chunk = 8 if duty == 1 else 1
            block = cpu_block if cpu_block is not None else b"\xa5" * (chunk * MiB)
        else:
            src = memoryview(bytearray(size//2))
            dst = memoryview(bytearray(size//2))
            offset = 0
        while not stop.is_set() and time.monotonic() < deadline:
            start = time.monotonic()
            if kind == "CPU":
                hashlib.sha256(block).digest()
            else:
                dst[offset:offset+MiB] = src[offset:offset+MiB]
                offset = (offset + MiB) % len(src)
            count += chunk if kind == "CPU" else 1
            if duty < 1:
                stop.wait(min(max(0, deadline-time.monotonic()), (time.monotonic()-start)*(1/duty-1)))
    except (MemoryError, OSError, ValueError) as exc:
        error = type(exc).__name__ + " " + str(exc)
        stop.set()
    finally:
        results.put((kind, count, error))

CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")
USER_START = CONFIG/"autostart"

def atomic_text(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        try:
            f.write(value)
            f.flush()
            os.replace(f.name,path)
        finally:
            Path(f.name).unlink(missing_ok=True)

def critical_limit(paths):
    limits = []
    for path in paths:
        if path.name.endswith("_input"):
            sensor = path.with_name(path.name.replace("_input","_crit"))
            value = read(sensor)
            if value.isdigit() and 0 < int(value) < 150000:
                limits.append(int(value)/1000)
    if limits:
        limit = min(limits)
        return limit,f"Test cutoff  {limit:g} °C   ·   CPU driver critical threshold"
    return None,"CPU critical threshold unavailable · monitoring only"

def desktop_fields(path):
    try:
        stat=path.stat()
    except OSError:
        return {}
    return cached_fields(path,stat.st_ino,stat.st_mtime_ns,stat.st_size)

@lru_cache(maxsize=256)
def cached_fields(path,inode,modified,size):
    config = configparser.ConfigParser(interpolation=None,strict=False)
    try:
        config.read_string(path.read_text(encoding="utf-8"))
        return dict(config["Desktop Entry"])
    except (OSError, UnicodeError, configparser.Error, KeyError):
        return {}

def login_entries():
    roots = [USER_START] + [Path(x)/"autostart" for x in (os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(":") if x]
    records = {}
    desktops = set(os.environ.get("XDG_CURRENT_DESKTOP","").split(":"))
    for directory in reversed(roots):
        for path in directory.glob("*.desktop"):
            info = desktop_fields(path)
            only = set(filter(None,info.get("onlyshowin","").split(";")))
            never = set(filter(None,info.get("notshowin","").split(";")))
            if not info or (only and desktops.isdisjoint(only)) or desktops & never:
                records.pop(path.name,None)
                continue
            enabled = info.get("hidden","false").lower()!="true" and info.get("x-gnome-autostart-enabled","true").lower()!="false"
            records[path.name] = (path,info.get("name",path.stem),enabled)
    return records

def login_text(path, enabled):
    text = path.read_text(encoding="utf-8")
    match = re.search(r"(?ms)^\[Desktop Entry\][ \t]*\r?\n(.*?)(?=^\[|\Z)",text)
    if not match:
        raise ValueError("Invalid desktop launcher")
    body = re.sub(r"(?m)^(Hidden|X-GNOME-Autostart-enabled)=[^\n]*\n?","",match[1])
    flags = "Hidden=false\nX-GNOME-Autostart-enabled=true" if enabled else "Hidden=true\nX-GNOME-Autostart-enabled=false"
    return text[:match.start(1)]+body.rstrip()+"\n"+flags+"\n"+text[match.end(1):]

ICON_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAMAAABrrFhUAAABgFBMVEUBPDsAAABk+qT8xQYDQD0ALDAvWVkNRkNe+KISV0gZ"
    "ZlBU15JMyIgriWVa55kylmwhTEs6pnUjd1rK1tZRd3aQqKhc9p54lZU7Y2NCtHy0xcXb4+NFuoGluLhh6p1DamloiIji6em4"
    "pBVBrXr+0QgAOUAeclg0VjFSZiismhfWthEoTDNj7aHIqxOCnJwmaFk9s3lg+J+NiR2ckhomgF7nuwo5X2AlfWBndCfBzs5d"
    "gH91gSmGoJ+twL9CWSpegoJobyWHhiGYliScsrIAHipcf4Be76Bg3JuFn6AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAACmrOtbAAAA"
    "YHRSTlP/AP//////////////////////////////////////////////////////////////////////////////////////"
    "////////AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAApdnCvAAAOZ0lEQVR42u2dB3ubuhqABZEQGBvHxit2Eidt0uwmbU9Px2nP"
    "vOv//6ILdjzQFmAhsL/naZs6CbZevq0BcPZcwAHAAcABwAHAAcABwAFADrmMz4bj7/OJV63MBxfDn7FhAJfTH4PnAINqBcLl"
    "vyj50puPp5eGAMTDAV59goVkPtTr35lvwPXri9dg9kfTgcC1rH8Mrt9hPdbXn9hcOfv2ePAj3jmAeOwt3hljCGyS5APh9LZ4"
    "43iXAIaTVN8wBlbKQhsQmE93BGA2DoD9kirm5GwHAGYXeG29dkuqoN6wZACX4+SqGNREElNA3rRMAMM6DX8lg1lZAOJJDYcP"
    "McDDcgCMazj8hS8AaB4XBxBPEKitIHBWFMAZqPH4k6iFLooBGNd5+EslmFwWADCo/fgBRMdxbgATBEH9CQA8zQfg0qv//X9N"
    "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"
)

def install():
    target = Path.home()/".local/share/desk-monitor/deskmonitor.py"
    menu = Path(os.environ.get("XDG_DATA_HOME") or Path.home()/".local/share")/"applications/desk-monitor.desktop"
    icon=menu.parent.parent/"icons/hicolor/256x256/apps/desk-monitor.png"
    icon.parent.mkdir(parents=True,exist_ok=True)
    icon.write_bytes(base64.b64decode(ICON_PNG))
    atomic_text(target,Path(__file__).read_text())
    argument = str(target).replace("%","%%").replace('"','\\"')
    atomic_text(menu,'[Desktop Entry]\nType=Application\nName=Desk Monitor\nComment=Track system usage, benchmark hardware, and display a desktop overlay.\nKeywords=CPU;GPU;memory;benchmark;monitor;\nExec=/usr/bin/python3 "'+argument+'"\nIcon='+str(icon)+'\nCategories=System;Monitor;\nTerminal=false\n')
    login=USER_START/"desk-monitor.desktop"
    if login.exists():
        old=login.read_text()
        expected='Exec=/usr/bin/python3 "'+argument+'"'
        if expected in old.splitlines():
            atomic_text(login,old.replace(expected+"\n",expected+" --login\n"))
    print("Updated. Open Desk Monitor from the Mint menu.")

class GlobalKey:
    """One passive X11 grab; Tk watches its connection without a polling thread."""
    def __init__(self, root, shortcut, callback):
        import ctypes as c
        self.root = root
        self.x = x = c.CDLL("libX11.so.6")
        ptr, word, integer = c.c_void_p, c.c_ulong, c.c_int
        def declare(name, returns, *args):
            fn = getattr(x, name)
            fn.argtypes, fn.restype = list(args), returns
        declare("XOpenDisplay",ptr,c.c_char_p)
        declare("XDefaultRootWindow",word,ptr)
        declare("XStringToKeysym",word,c.c_char_p)
        declare("XKeysymToKeycode",c.c_uint,ptr,word)
        declare("XGrabKey",integer,ptr,integer,c.c_uint,word,integer,integer,integer)
        declare("XSetErrorHandler",ptr,ptr)
        declare("XSync",integer,ptr,integer)
        declare("XConnectionNumber",integer,ptr)
        declare("XPending",integer,ptr)
        declare("XNextEvent",integer,ptr,ptr)
        declare("XCloseDisplay",integer,ptr)
        parts = [s.strip() for s in shortcut.split("+")]
        masks = {"ctrl":4,"alt":8,"super":64,"shift":1}
        if len(parts)<2 or any(m.lower() not in masks for m in parts[:-1]):
            raise ValueError("Use a modifier and a key, for example Ctrl+Shift+F9.")
        symbol=x.XStringToKeysym(parts[-1].encode())
        self.display=x.XOpenDisplay(None)
        if not self.display:
            raise ValueError("Global shortcuts need an X11 display.")
        try:
            key=x.XKeysymToKeycode(self.display,symbol)
            if not key:
                raise ValueError("Unknown key name.")
            mods=0
            for m in parts[:-1]:
                mods |= masks[m.lower()]
            errors=[]
            handler=c.CFUNCTYPE(integer,ptr,ptr)(lambda *_: errors.append(True) or 0)
            previous=x.XSetErrorHandler(c.cast(handler,ptr))
            try:
                for locks in (0,2,16,18):
                    x.XGrabKey(self.display,key,mods|locks,x.XDefaultRootWindow(self.display),0,1,1)
                x.XSync(self.display,0)
            finally:
                x.XSetErrorHandler(previous)
            if errors:
                raise BlockingIOError("Shortcut unavailable")
            self.buffer=(c.c_long*24)()
            self.fd=x.XConnectionNumber(self.display)
            self.callback=callback
            root.createfilehandler(self.fd,tk.READABLE,self.events)
        except Exception:
            x.XCloseDisplay(self.display)
            raise

    def events(self,*_):
        while self.x.XPending(self.display):
            self.x.XNextEvent(self.display,self.buffer)
            if self.buffer[0] & 0xffffffff == 2:
                self.callback()

    def close(self):
        self.root.deletefilehandler(self.fd)
        self.x.XCloseDisplay(self.display)

def logged_fps(path):
    """Read bounded slices of a MangoHud CSV, and expire inactive samples."""
    try:
        stat=path.stat()
        if not path.is_file() or time.time()-stat.st_mtime>8:
            return "Waiting for game"
        with path.open("rb") as f:
            header=f.read(8192).decode(errors="replace").splitlines()
            columns=next([c.strip().lower() for c in row.split(",")] for row in header
                         if "fps" in [c.strip().lower() for c in row.split(",")])
            f.seek(max(0,stat.st_size-4096))
            rows=f.read().decode(errors="replace").splitlines()
        index=columns.index("fps")
        for row in reversed(rows):
            values=row.split(",")
            if len(values)>=len(columns):
                try:
                    value=float(values[index])
                    if 0<=value<10000:
                        return f"{value:.1f}"
                except ValueError:
                    pass
    except (OSError,StopIteration,ValueError):
        pass
    return "Waiting for game"


class BackgroundRead:
    """Run an optional command off the UI thread, at a bounded sampling rate."""
    def __init__(self,command,period):
        self.command=command
        self.period=period
        self.next=0
        self.results=queue.SimpleQueue()
        self.pending=False

    def sample(self,now):
        result=None
        if self.pending and not self.results.empty():
            self.pending=False
            result=self.results.get()
            self.next=now+(self.period if result[1] is not None else 30)
        if not self.pending and now>=self.next:
            self.pending=True
            try:
                threading.Thread(target=self.run,daemon=True).start()
            except RuntimeError:
                self.pending=False
                self.next=now+30
        return result

    def run(self):
        output=None
        try:
            proc=subprocess.run(self.command,capture_output=True,text=True,errors="replace",timeout=2,
                                env={**os.environ,"LC_ALL":"C"})
            if proc.returncode==0 and "Operation not permitted" not in proc.stderr:
                output=proc.stdout
        except (OSError,subprocess.TimeoutExpired):
            pass
        self.results.put((time.monotonic(),output))

class ClientRenderMeter(BackgroundRead):
    """Fallback for Intel systems that expose per-client time but restrict PMU access."""
    def __init__(self,device):
        super().__init__(None,3)
        self.nodes=set()
        if device and device.is_dir():
            self.nodes={"/dev/dri/"+p.name for p in (device/"drm").glob("*") if re.fullmatch(r"(?:card|renderD)\d+",p.name)}
        self.files=[]
        self.discovered=-100
        self.previous={}
        self.stamp=None
        self.percent=None

    def run(self):
        now=time.monotonic()
        data={}
        try:
            if now-self.discovered>=30:
                files=[]
                for proc in Path("/proc").glob("[0-9]*"):
                    try:
                        if proc.stat().st_uid!=os.getuid():continue
                        for fd in (proc/"fd").iterdir():
                            try:
                                if os.readlink(fd) in self.nodes:
                                    files.append((fd,proc/"fdinfo"/fd.name))
                            except OSError:continue
                    except OSError:continue
                self.files=files
                self.discovered=now
            for fd,path in self.files:
                try:
                    if os.readlink(fd) not in self.nodes:continue
                except OSError:continue
                fields=dict(line.split(":",1) for line in read(path).splitlines() if ":" in line)
                busy=fields.get("drm-engine-render","").split()
                client=fields.get("drm-client-id","").strip()
                capacity=fields.get("drm-engine-capacity-render","1").strip()
                if client and len(busy)==2 and busy[0].isdigit() and busy[1]=="ns" and capacity.isdigit():
                    data[client]=int(busy[0])/max(1,int(capacity))
        finally:
            self.results.put((now,data or None))

    def reading(self,now):
        if not self.nodes:return None
        result=self.sample(now)
        if result:
            stamp,counts=result
            counts=counts or {}
            common=counts.keys() & self.previous.keys()
            self.percent=None
            if common and self.stamp is not None and 0<stamp-self.stamp<15:
                self.percent=min(100,sum(max(0,counts[k]-self.previous[k]) for k in common)/(stamp-self.stamp)/1e7)
            self.previous,self.stamp=counts,stamp
        return self.percent if self.stamp is not None and now-self.stamp<15 else None

class TcpRates:
    def __init__(self):
        self.reader=BackgroundRead(["ss","-tHOniep"],2)
        self.previous={}
        self.when=0
        self.rates={}

    def update(self,now):
        result=self.reader.sample(now)
        if result:
            self.consume(*result)
        return self.rates

    def consume(self,stamp,output):
        current={}
        rates={}
        for line in (output or "").splitlines():
            owner=re.search(r"\bpid=(\d+)",line)
            sock=re.search(r"\bsk:([0-9a-fA-F]+)",line) or re.search(r"\bino:(\d+)",line)
            if not owner or not sock:
                continue
            pid=int(owner[1])
            fields=dict(re.findall(r"\b(bytes_acked|bytes_received):(\d+)",line))
            if not fields:
                continue
            key=(pid,sock[0])
            count=sum(map(int,fields.values()))
            current[key]=count
            if key in self.previous and stamp>self.when:
                rates[pid]=rates.get(pid,0)+max(0,count-self.previous[key])/(stamp-self.when)/1024
        self.previous,self.when,self.rates=current,stamp,rates

def render_icons(paths):
    """Decode one batch, then release the vector rendering libraries on exit."""
    try:
        import gi
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf, GLib
    except (ImportError, ValueError):
        return
    for path in paths:
        try:
            pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(path,18,18,True)
            ok, data = pix.save_to_bufferv("png",[],[])
            print(base64.b64encode(data).decode("ascii") if ok else "")
        except (GLib.Error, OSError, ValueError, RuntimeError):
            print("")


class RowIcons:
    def __init__(self,root):
        self.root=root
        self.images={}
        self.names=None
        self.dirs=[]
        self.icon_files={}
        self.negative=set()
        self.pending = {}
        self.decoding = False
        self.completed = queue.SimpleQueue()
        self.fallback=tk.PhotoImage(master=root,width=18,height=18)
        for color,box in (("#68899a",(2,3,16,15)),("#c7d8de",(4,6,14,12)),("#68899a",(6,8,12,10))):
            self.fallback.put(color,to=box)

    def index(self):
        bases=[Path(os.environ.get("XDG_DATA_HOME") or Path.home()/".local/share")]
        bases.extend(Path(v) for v in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"))
        self.names={}
        for base in bases:
            for path in (base/"applications").glob("*.desktop"):
                fields=desktop_fields(path)
                icon=fields.get("icon")
                if icon:
                    for name in (path.stem,fields.get("name",""),Path(fields.get("tryexec","")).name):
                        if name:self.names.setdefault(name.casefold(),icon)
            for theme in ("hicolor","Adwaita","breeze"):
                for size in ("16x16","22x22","24x24","32x32","48x48","64x64","128x128","256x256","scalable"):
                    for d in (base/"icons"/theme/size/"apps",base/"icons"/theme/"apps"/size.split("x")[0]):
                        if d.is_dir():self.dirs.append(d)
            self.dirs.append(base/"pixmaps")
        # Keep one compact name index instead of retaining a Path for every
        # icon installed on the desktop. Prefer small PNGs Tk can read itself.
        for directory in self.dirs:
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        stem, ext = os.path.splitext(entry.name)
                        if ext.lower() in (".png", ".svg", ".xpm"):
                            self.icon_files.setdefault(stem, entry.path)
            except OSError:
                continue

    def get(self, label, hint=None):
        if label in ("Desk Monitor", "deskmonitor.py", "desk-monitor"):
            return self.own_icon
        if self.names is None:
            self.index()
        name = hint or self.names.get(label.casefold(), label.lower())
        path = name if os.path.isabs(name) else self.icon_files.get(name)
        if path in self.images:
            return self.images[path]
        if not path or path in self.negative:
            return self.fallback
        try:
            image = self.load_icon(path)
        except (OSError, ImportError, ValueError, RuntimeError, tk.TclError):
            if len(self.negative) >= 256:
                self.negative.clear()
            self.negative.add(path)
            return self.fallback
        self.images[path] = image
        return image

    def load_icon(self, path):
        if path.lower().endswith(".png"):
            with open(path, "rb") as source:
                header = source.read(24)
            if header.startswith(b"\x89PNG\r\n\x1a\n") and len(header) == 24:
                size = max(int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big"))
                if 0 < size <= 256:
                    source_image = tk.PhotoImage(master=self.root, file=path)
                    return source_image if size <= 18 else source_image.subsample((size+17)//18)
        # Update the same Tk image when the SVG/XPM batch is ready. The
        # process list remains usable while disk or decoder work is pending.
        image = self.fallback.copy()
        self.pending[path] = image
        if not self.decoding:
            self.decoding = True
            self.root.after_idle(self.start_batch)
        return image

    def start_batch(self):
        batch = list(self.pending)[:64]
        targets = [self.pending.pop(path) for path in batch]
        worker = threading.Thread(target=self.decode_batch, args=(batch,), daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self.pending.clear()
            self.decoding = False
            return
        self.root.after(60, self.finish_batch, targets)

    def decode_batch(self, paths):
        lines = []
        try:
            result = subprocess.run([sys.executable, __file__, "--render-icons", *paths],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
            if result.returncode == 0:
                lines = result.stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            self.completed.put(lines)

    def finish_batch(self, targets):
        try:
            lines = self.completed.get_nowait()
        except queue.Empty:
            self.root.after(60, self.finish_batch, targets)
            return
        for image, data in zip(targets, lines):
            if data:
                try:
                    image.configure(data=data)
                except tk.TclError:
                    pass
        if self.pending:
            self.start_batch()
        else:
            self.decoding = False


class Monitor:
    def __init__(self, root):
        self.root = root
        root.title("Desk Monitor")
        self.app_icon=tk.PhotoImage(data=ICON_PNG)
        root.iconphoto(True,self.app_icon)
        root.geometry("860x570")
        root.minsize(620, 430)
        style = ttk.Style()
        style.configure("Treeview", rowheight=27)
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=10, pady=10)
        self.home, self.procs, self.tests, self.startup, self.prefs = [ttk.Frame(self.tabs, padding=14) for _ in range(5)]
        for tab, name in zip((self.home,self.procs,self.tests,self.startup,self.prefs), ("Overview","Processes","Benchmark","Startup","Settings")):
            self.tabs.add(tab, text=name)
        self.cards = {}
        self.samples = {}
        self.overlay=None
        self.metrics = {}
        self.mem_fields = {}
        self.graphs = {}
        cpuinfo = read("/proc/cpuinfo")
        model = next((x.split(":",1)[1].strip() for x in cpuinfo.splitlines() if x.startswith("model name")), "CPU")
        self.model=model
        self.rig_caption = tk.StringVar()
        self.ram_total = memory()[0]
        self.build_performance()
        self.row_icons=RowIcons(root)
        self.row_icons.own_icon=self.app_icon.subsample(14)
        self.net_rates=TcpRates()
        self.adapters = gpu_adapters()
        self.gpu_picker.configure(values=[adapter[0] for adapter in self.adapters])
        self.gpu_picker.current(0)
        self.set_gpu(0)
        self.gpu_enabled = tk.BooleanVar(value=False)
        self.search = tk.StringVar()
        bar = ttk.Frame(self.procs)
        bar.pack(fill="x", pady=(0,8))
        ttk.Label(bar,text="Filter by name").pack(side="left")
        ttk.Entry(bar,textvariable=self.search,width=22).pack(side="left",padx=8)
        ttk.Label(self.procs,style="Muted.TLabel",text="CPU is per core. Network covers visible TCP traffic. A dash means no reading.").pack(anchor="w",pady=(0,7))
        table = ttk.Frame(self.procs)
        table.pack(fill="both",expand=True)
        self.tree = ttk.Treeview(table,columns=("cpu","ram","disk","net"),show="tree headings")
        self.tree_nodes={}
        self.tree_order={}
        self.identities={}
        self.tree.bind("<Button-3>",self.process_menu)
        scroll = ttk.Scrollbar(table,command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y")
        self.tree.pack(fill="both",expand=True)
        self.sortkey, self.reverse = 2, True
        self.headings = ("Name","CPU %","RAM MiB","Disk KiB/s","Net KiB/s")
        for i,(key,label) in enumerate(zip(("#0","cpu","ram","disk","net"),self.headings)):
            self.tree.heading(key,text=label,command=lambda i=i:self.sort(i))
            self.tree.column(key,width=230 if i==0 else 92,anchor="w" if i==0 else "e")
        self.tree.bind("<Motion>", self.hover)
        self.tree.bind("<Leave>",lambda e:self.headers())
        self.headers()
        self.rows = []
        self.search.trace_add("write",lambda *_:self.draw_rows())
        self.previous = {}
        self.proc_time = None
        self.paths = sensors()
        self.limit, self.limit_source = critical_limit(self.paths)
        self.hardware_limit=self.limit
        self.cut_display=tk.StringVar(value=self.limit_text())
        self.cpu = cpu_sample()
        self.jobs = []
        self.log = queue.Queue()
        self.make_tests()
        self.build_extra()
        self.timer = None
        self.tabs.bind("<<NotebookTabChanged>>", self.switched)
        root.protocol("WM_DELETE_WINDOW",lambda:self.root.iconify() if self.close_min.get() else self.close())
        root.bind("<Map>",self.visibility,add="+")
        root.bind("<Unmap>",self.visibility,add="+")
        if self.autorun_var.get() and self.mini.get() and "--login" in sys.argv:
            root.after_idle(root.iconify)
        root.bind_all("<ButtonPress-1>",self.release_input_focus,add="+")
        root.tk.call("bind","ComboboxPopdown","<Button>",
                     "ttk::combobox::Unpost [winfo parent %W]; focus [winfo toplevel [winfo parent %W]]")
        self.tick()

    def build_performance(self):
        self.history60={name:deque(maxlen=260) for name in PANELS}
        self.detail_data={}
        self.detail_key="Memory"
        self.chart_colors={}
        self.home.columnconfigure(1,weight=1)
        self.home.rowconfigure(1,weight=1)
        ttk.Label(self.home,text="Performance",style="Title.TLabel").grid(row=0,column=0,sticky="w",pady=(0,9))
        ttk.Button(self.home,text="Monitors…",command=self.panel_dialog).grid(row=0,column=1,sticky="e",pady=(0,9))
        self.sidebar=ttk.Frame(self.home)
        self.sidebar.grid(row=1,column=0,sticky="nsw",padx=(0,14))
        for name in PANELS:
            button=tk.Button(self.sidebar,anchor="w",relief="flat",bd=0,highlightthickness=0,
                             padx=10,pady=5,width=18,cursor="hand2",font=("Sans",10),
                             command=lambda n=name:self.select_resource(n))
            self.cards[name]=button
            button.bind("<Enter>",lambda e,n=name:self.paint_row(n,True))
            button.bind("<Leave>",lambda e,n=name:self.paint_row(n,False))
            self.metrics[name]=tk.StringVar(value="Sampling…")
        area=self.detail_area=ttk.Frame(self.home,padding=(4,2))
        area.grid(row=1,column=1,sticky="nsew")
        area.columnconfigure(0,weight=1)
        area.rowconfigure(2,weight=1)
        self.title_var=tk.StringVar()
        self.summary_var=tk.StringVar()
        self.detail_var=tk.StringVar()
        header=ttk.Frame(area)
        header.grid(sticky="ew")
        ttk.Label(header,textvariable=self.title_var,font=("Sans",21)).pack(side="left")
        self.gpu_picker=ttk.Combobox(header,width=19,state="readonly")
        self.gpu_picker.bind("<<ComboboxSelected>>",self.switch_gpu)
        ttk.Label(area,textvariable=self.summary_var,style="Reading.TLabel",wraplength=500).grid(sticky="w",pady=(2,8))
        self.big=tk.Canvas(area,width=210,height=175,highlightthickness=0)
        self.big.grid(row=2,column=0,sticky="nsew")
        self.big.bind("<Configure>",lambda e:self.draw_performance() if self.chart_colors else None)
        self.time_axis(area).grid(sticky="ew",pady=(3,10))
        self.composition=tk.Canvas(area,height=9,highlightthickness=0)
        self.composition.grid(sticky="ew",pady=(0,6))
        ttk.Label(area,textvariable=self.detail_var,justify="left",wraplength=525).grid(sticky="nw")

    def time_axis(self, parent):
        axis = ttk.Frame(parent)
        for text, side in (("60 seconds ago","left"),("Now","right")):
            ttk.Label(axis,text=text,style="Muted.TLabel",font=("Sans",9)).pack(side=side)
        return axis

    def short(self,name):
        return {"CPU usage":"CPU","Physical disk activity":"Disk activity","Storage · home volume":"Storage","Graphics":"GPU"}.get(name,name)

    def paint_row(self,name,hover=False):
        if not self.chart_colors:return
        palette=self.chart_colors
        active=name==self.detail_key
        self.cards[name].configure(bg=palette["selected" if active else "hover" if hover else "bg"],
                                  fg=palette["ink"],activebackground=palette["selected"],activeforeground=palette["ink"])

    def select_resource(self,name):
        self.detail_key=name
        for k in self.cards:self.paint_row(k)
        if name=="Graphics" and self.driver in ("i915","xe") and not self.gpu_enabled.get():
            self.gpu_enabled.set(True)
            self.update_gpu_mode()
        self.draw_performance()

    def draw_performance(self):
        key=self.detail_key
        if key is None or not self.chart_colors:return
        palette=self.chart_colors
        chart=self.big
        w,h=chart.winfo_width(),chart.winfo_height()
        wants_picker = key=="Graphics" and len(self.adapters)>1
        if wants_picker and not self.gpu_picker.winfo_manager():
            self.gpu_picker.pack(side="right")
        elif not wants_picker and self.gpu_picker.winfo_manager():
            self.gpu_picker.pack_forget()
        details,maximum,unit,ratio=self.detail_data.get(key,("Waiting for a sample",100,"%",None))
        for variable, value in ((self.title_var,self.short(key)),
                                (self.summary_var,self.metrics[key].get().replace("\n","   ")),
                                (self.detail_var,details)):
            if variable.get() != value:
                variable.set(value)
        if key == "Memory" and ratio is not None:
            if not self.composition.winfo_manager():
                self.composition.grid()
            if not self.composition.find_all():
                self.composition.create_rectangle(0,0,w*ratio,9,fill=palette["line"],outline="",tags="used")
            else:
                self.composition.coords("used",0,0,w*ratio,9)
                self.composition.itemconfigure("used",fill=palette["line"])
        elif self.composition.winfo_manager():
            self.composition.grid_remove()
        chart.resource = key
        self.draw_timeline(chart,self.history60[key],maximum,unit)

    def draw_timeline(self, chart, samples, maximum, unit):
        palette = self.chart_colors
        width, height = chart.winfo_width(), chart.winfo_height()
        if width < 40 or height < 25:
            return
        right, top, bottom = width-2, 20, height-2
        line, fill = self.traces.get(chart.resource, (palette["line"],palette["fill"]))
        geometry = (width,height,palette["card"])
        if getattr(chart,"grid_key",None) != geometry:
            chart.grid_key = geometry
            chart.delete("all")
            chart.configure(bg=palette["card"])
            for i in range(1, 12):
                x = 1 + (right-1)*i/12
                chart.create_line(x,top,x,bottom,fill=palette["grid"])
            for i in range(1,5):
                y = top+(bottom-top)*i/5
                chart.create_line(1,y,right,y,fill=palette["grid"])
            chart.create_rectangle(1,top,right,bottom,outline=palette["edge"],tags="frame")
            chart.create_text(right,0,anchor="ne",fill=palette["ink"],tags="maximum")
            chart.create_text(right-5,bottom-2,anchor="se",fill=palette["ink"],tags="zero",text="0")
            chart.scale_text = None
        if unit=="B/s":
            scale = rate(maximum)
        elif unit=="GiB":
            scale = f"{maximum:.2f} GiB"
        else:
            scale = f"{maximum:g} {unit}"
        if scale != chart.scale_text:
            chart.itemconfigure("maximum",text=scale)
            chart.scale_text = scale

        chart.delete("sample")
        now = time.monotonic()
        points = []
        def segment():
            if len(points)>=4:
                chart.create_polygon(points[0],bottom,*points,points[-2],bottom,fill=fill,
                                     outline="",tags="sample")
                chart.create_line(*points,fill=line,width=2,tags="sample")
            elif points:
                x,y=points
                chart.create_oval(x-2,y-2,x+2,y+2,fill=line,outline="",tags="sample")
            points.clear()
        previous = None
        for stamp, value in samples:
            if stamp < now-60:
                continue
            if previous is not None and stamp-previous > max(2, self.period * 2.5):
                segment()
            previous = stamp
            if value is None:
                segment()
                continue
            ratio = min(1,max(0,value/maximum)) if maximum else 0
            points.extend((right-(now-stamp)*(right-1)/60,bottom-(bottom-top)*ratio))
        segment()
        chart.tag_raise("frame")
        chart.tag_raise("zero")

    def build_extra(self):
        self.config_path = CONFIG/"desk-monitor/settings.json"
        try:
            prefs = json.loads(read(self.config_path))
        except ValueError:
            prefs = {}
        if not isinstance(prefs,dict):
            prefs = {}
        self.theme = tk.StringVar(value="Light" if prefs.get("theme")=="Light" else "Dark")
        try:
            self.period=float(prefs.get("interval",2))
            if not .25<=self.period<=3600:
                self.period=2
        except (ValueError,TypeError):
            self.period=2
        self.interval=tk.StringVar(value=f"{self.period:g}")
        cutoff=prefs.get("cutoff")
        if self.hardware_limit is not None and isinstance(cutoff,(int,float)) and 0<cutoff<=self.hardware_limit:
            self.limit=cutoff
        self.cut_display.set(self.limit_text())
        self.cutoff=tk.StringVar(value=f"{self.limit:g}" if self.limit else "")
        visible=prefs.get("panels")
        if not isinstance(visible,list):
            visible=PANELS[:6]
        self.panels={k:tk.BooleanVar(value=k in visible) for k in PANELS}
        self.preferred_gpu = prefs.get("gpu_device", "")
        for index, (_, _, busy, _) in enumerate(self.adapters):
            if busy and busy.parent.resolve().name == self.preferred_gpu and index != 0:
                self.gpu_picker.current(index)
                self.set_gpu(index)
                break
        self.gpu_enabled.set(prefs.get("intel") is True)
        self.mini=tk.BooleanVar(value=prefs.get("minimized") is True)
        self.close_min=tk.BooleanVar(value=prefs.get("close_min") is True)
        self.autorun_var=tk.BooleanVar()
        self.sync_autorun()
        self.rig_row(self.prefs)
        line=ttk.Frame(self.prefs)
        line.pack(fill="x",pady=6)
        ttk.Button(line,text="Overview monitors…",command=self.panel_dialog).pack(side="left")
        combo=ttk.Combobox(line,textvariable=self.theme,values=("Dark","Light"),width=8,state="readonly")
        combo.pack(side="left",padx=8)
        combo.bind("<<ComboboxSelected>>",self.change_preferences)
        for label,var in (("Refresh interval (seconds)",self.interval),("Maximum CPU temp (°C)",self.cutoff)):
            row=ttk.Frame(self.prefs)
            row.pack(fill="x",pady=3)
            ttk.Label(row,text=label,width=25).pack(side="left")
            ttk.Entry(row,textvariable=var,width=9).pack(side="left")
        ttk.Label(self.prefs,textvariable=self.cut_display).pack(anchor="w")
        ttk.Button(self.prefs,text="Apply settings",command=self.apply_numbers).pack(anchor="w",pady=4)
        for label,var,cmd in (("Open at login",self.autorun_var,self.autorun),("Start minimized",self.mini,self.save),
                              ("Minimize when closing the window",self.close_min,self.save)):
            check=ttk.Checkbutton(self.prefs,text=label,variable=var,command=cmd)
            check.pack(anchor="w")
            if var is self.mini:
                self.mini_check=check
        self.sync_mini()
        ttk.Button(self.prefs,text="Quit Desk Monitor",command=self.close).pack(anchor="w",pady=4)
        self.build_monitoring(prefs)
        self.layout_panels(False)
        self.login_col,self.login_reverse=0,False
        self.last_login_check=0
        searchrow=ttk.Frame(self.startup)
        searchrow.pack(fill="x",pady=(0,6))
        ttk.Label(searchrow,text="Search startup apps").pack(side="left")
        self.login_search=tk.StringVar()
        ttk.Entry(searchrow,textvariable=self.login_search).pack(side="left",padx=8)
        self.login_search.trace_add("write",lambda *_:self.render_startup())
        self.startlist = ttk.Treeview(self.startup,columns=("enabled",),show="tree headings",selectmode="browse")
        self.startlist.heading("#0",text="Login application")
        self.startlist.heading("enabled",text="Startup")
        self.startlist.bind("<Button-3>",self.startup_menu)
        self.startlist.column("enabled",width=110,stretch=False)
        buttons = ttk.Frame(self.startup)
        buttons.pack(side="bottom",fill="x",pady=8)
        ttk.Button(buttons,text="Add application…",command=self.add_login).pack(side="left")
        self.switch_btn = ttk.Button(buttons,text="Enable / Disable",command=self.toggle_login,state="disabled")
        self.switch_btn.pack(side="left",padx=8)
        self.startlist.bind("<<TreeviewSelect>>",self.login_selection)
        scroll = ttk.Scrollbar(self.startup,command=self.startlist.yview)
        self.startlist.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y")
        self.startlist.pack(fill="both",expand=True)
        self.apply_theme()

    def build_monitoring(self,prefs):
        page=ttk.Frame(self.tabs,padding=14)
        self.tabs.insert(self.prefs,page,text="Monitoring")
        self.overlay=None
        self.hotkey=None
        self.keyname=str(prefs.get("overlay_key","Ctrl+Shift+F9"))
        self.key_entry=tk.StringVar(value=self.keyname)
        self.key_status=tk.StringVar()
        self.overlay_pos=prefs.get("overlay_position",[24,32])
        if not (isinstance(self.overlay_pos,list) and len(self.overlay_pos)==2 and all(isinstance(x,int) for x in self.overlay_pos)):
            self.overlay_pos=[24,32]
        self.fpsfile=tk.StringVar(value=prefs.get("fps_file",""))
        fields=(*PANELS,"GPU temperature","Game FPS")
        enabled=prefs.get("overlay_fields",["CPU usage","CPU temperature","Memory"])
        if not isinstance(enabled, list):
            enabled = ["CPU usage", "CPU temperature", "Memory"]
        self.hud_fields={k:tk.BooleanVar(value=k in enabled) for k in fields}

        ttk.Label(page,text="Desktop overlay",style="Title.TLabel").pack(anchor="w")
        self.hud_button=ttk.Button(page,text="Show overlay",command=self.toggle_overlay)
        self.hud_button.pack(anchor="w",pady=5)
        ttk.Label(page,text="Drag the overlay to position it. The shortcut also works while Desk Monitor is minimized.").pack(anchor="w")
        grid=ttk.Frame(page)
        grid.pack(anchor="w",pady=8)
        for i,(name,var) in enumerate(self.hud_fields.items()):
            ttk.Checkbutton(grid,text=name,variable=var,command=self.overlay_changed).grid(row=i//3,column=i%3,sticky="w",padx=(0,12))
        row=ttk.Frame(page)
        row.pack(anchor="w")
        ttk.Label(row,text="Global toggle").pack(side="left")
        self.shortcut_label=tk.StringVar(value=self.keyname)
        ttk.Button(row,textvariable=self.shortcut_label,command=self.shortcut_dialog).pack(side="left",padx=8)
        ttk.Label(page,textvariable=self.key_status).pack(anchor="w",pady=5)
        ttk.Button(page,text="Choose MangoHud FPS log…",command=self.choose_fps).pack(anchor="w")
        ttk.Label(page,textvariable=self.fpsfile,wraplength=650).pack(anchor="w")
        self.help_mark(page,"Keep Desk Monitor running. Press your global shortcut over the game or desktop. "
                       "For game FPS, launch the game with MangoHud, configure its output_folder, start logging "
                       "(default Shift+F2), then select that session’s CSV here. If fullscreen covers the overlay, try borderless windowed mode.").pack(side="bottom",anchor="w",pady=4)
        self.bind_overlay(initial=True)

    def help_mark(self,parent,text):
        mark=ttk.Label(parent,text=" ? ",cursor="question_arrow",takefocus=True)
        tip=None
        def hide(*_):
            nonlocal tip
            if tip:
                tip.destroy()
                tip=None
        def show(*_):
            nonlocal tip
            if tip:
                return
            tip=tk.Toplevel(mark)
            tip.overrideredirect(True)
            tip.attributes("-topmost",True)
            ttk.Label(tip,text=text,wraplength=300,padding=9,relief="solid",borderwidth=1).pack()
            tip.update_idletasks()
            x=min(mark.winfo_rootx(),mark.winfo_screenwidth()-tip.winfo_reqwidth())
            y=mark.winfo_rooty()+mark.winfo_height()+3
            if y+tip.winfo_reqheight()>mark.winfo_screenheight():
                y=mark.winfo_rooty()-tip.winfo_reqheight()-3
            tip.geometry(f"+{max(0,x)}+{max(0,y)}")
        for event in ("<Enter>","<FocusIn>"):
            mark.bind(event,show)
        for event in ("<Leave>","<FocusOut>","<Unmap>","<Escape>"):
            mark.bind(event,hide)
        return mark

    def shortcut_dialog(self):
        win=tk.Toplevel(self.root)
        win.title("Overlay shortcut")
        win.transient(self.root)
        frame=ttk.Frame(win,padding=14)
        frame.pack(fill="both",expand=True)
        value=tk.StringVar(value=self.keyname)
        recording=tk.BooleanVar(value=True)
        note=tk.StringVar(value="Listening… Press your shortcut, or click the text field to type.")
        ttk.Label(frame,textvariable=note,wraplength=360).pack(anchor="w")
        entry=ttk.Entry(frame,textvariable=value,width=32)
        entry.pack(fill="x",pady=8)
        def capture(event):
            if not recording.get() or event.keysym in ("Escape","Tab","Return"):
                return
            mods=[name for mask,name in ((4,"Ctrl"),(1,"Shift"),(8,"Alt"),(64,"Super")) if event.state & mask]
            key=event.keysym
            if mods and key not in ("Control_L","Control_R","Shift_L","Shift_R","Alt_L","Alt_R","Super_L","Super_R"):
                value.set("+".join(mods+[key.lower() if len(key)==1 else key]))
                recording.set(False)
                note.set("Applying shortcut…")
                win.after_idle(apply)
            return "break"
        def apply(*_):
            self.key_entry.set(value.get())
            result=self.bind_overlay()
            if result:
                win.destroy()
            else:
                note.set(self.key_status.get())
        actions=ttk.Frame(frame)
        actions.pack(anchor="e")
        def listen():
            recording.set(True)
            note.set("Listening… Release the Record button, then press your shortcut.")
            win.after_idle(win.focus_force)
        entry.bind("<FocusIn>",lambda e:recording.set(False))
        ttk.Button(actions,text="Record",command=listen).pack(side="left",padx=4)
        ttk.Button(actions,text="Cancel",command=win.destroy).pack(side="left")
        ttk.Button(actions,text="Apply",command=apply).pack(side="left",padx=4)
        win.bind("<KeyPress>",capture)
        win.bind("<Escape>",lambda e:win.destroy())
        entry.bind("<Return>",apply)
        win.grab_set()
        win.focus_force()

    def choose_fps(self):
        path=filedialog.askopenfilename(parent=self.root,filetypes=[("MangoHud CSV","*.csv")])
        if path:
            self.fpsfile.set(path)
            self.save()

    def bind_overlay(self,initial=False):
        parts=[part.strip() for part in self.key_entry.get().split("+")]
        if re.fullmatch(r"f\d{1,2}",parts[-1],re.I):
            parts[-1]=parts[-1].upper()
        flags={p.lower() for p in parts[:-1]}
        ordered=[m for m in ("Ctrl","Shift","Alt","Super") if m.lower() in flags]
        key="+".join(ordered+[parts[-1]]) if len(ordered)==len(parts)-1 else "+".join(parts)
        if self.hotkey and key.casefold()==self.keyname.casefold():
            return True
        try:
            candidate=GlobalKey(self.root,key,self.toggle_overlay)
        except BlockingIOError:
            self.key_status.set(f"X11 could not register {key}. Try another combination.")
            return False
        except (OSError,ValueError) as exc:
            self.key_status.set(str(exc))
            return
        if self.hotkey:
            self.hotkey.close()
        self.hotkey=candidate
        self.keyname=key
        self.shortcut_label.set(key)
        self.key_status.set("Active shortcut   "+key)
        if not initial:
            self.save()
        return True

    def overlay_changed(self):
        self.save()
        self.update_gpu_mode()
        self.reschedule()

    def toggle_overlay(self):
        if self.overlay:
            self.overlay.destroy()
            self.overlay=None
            self.hud_button.configure(text="Show overlay")
        else:
            win=self.overlay=tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost",True)
            label=self.hud_label=tk.Label(win,bg=self.card_color,fg=self.ink_color,font=("Sans",11,"bold"),
                                         justify="left",anchor="w",padx=9,pady=6,cursor="fleur")
            label.pack()
            x,y=self.overlay_pos
            win.geometry(f"+{max(0,min(x,win.winfo_screenwidth()-48))}+{max(0,min(y,win.winfo_screenheight()-24))}")
            label.bind("<ButtonPress-1>",lambda e:setattr(self,"drag",(e.x,e.y)))
            label.bind("<B1-Motion>",self.move_overlay)
            label.bind("<ButtonRelease-1>",lambda e:self.save())
            self.hud_button.configure(text="Hide overlay")
        self.update_gpu_mode()
        self.reschedule()

    def move_overlay(self,event):
        win=self.overlay
        x=max(0,min(event.x_root-self.drag[0],win.winfo_screenwidth()-win.winfo_width()))
        y=max(0,min(event.y_root-self.drag[1],win.winfo_screenheight()-win.winfo_height()))
        self.overlay_pos=[x,y]
        win.geometry(f"+{x}+{y}")

    def render_hud(self):
        lines=[]
        for key,var in self.hud_fields.items():
            if not var.get():
                continue
            if key=="Game FPS":
                value=logged_fps(Path(self.fpsfile.get())) if self.fpsfile.get() else "Choose a game log"
            elif key=="GPU temperature":
                asleep = self.busy and read(self.busy.parent/"power/runtime_status")=="suspended"
                temp=None if asleep else temperature(self.gpu_sensors)
                value=f"{temp:.0f} °C" if temp is not None else "Unavailable"
            else:
                value=self.metrics[key].get().replace("\n","  ")
            lines.append(f"{key}    {value}")
        self.hud_label.configure(text="\n".join(lines) or "Select overlay metrics")

    def visibility(self,event):
        if event.widget==self.root:
            self.update_gpu_mode()
            self.reschedule()

    def rig_row(self,parent):
        row = ttk.Frame(parent)
        row.pack(fill="x",pady=4)
        ttk.Label(row,textvariable=self.rig_caption,wraplength=560).pack(side="left",fill="x",expand=True)
        ttk.Button(row,text="Rig details…",command=lambda:messagebox.showinfo("System specifications",rig_details(self.model,self.driver),parent=self.root)).pack(side="right")

    def panel_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Overview monitors")
        win.transient(self.root)
        win.configure(bg=self.chart_colors["bg"])
        body=ttk.Frame(win,padding=16)
        body.pack(fill="both",expand=True)
        ttk.Label(body,text="Overview monitors",style="Title.TLabel").grid(row=0,column=0,columnspan=2,sticky="w",pady=(0,10))
        for i,(name,var) in enumerate(self.panels.items()):
            ttk.Checkbutton(body,text=self.short(name),variable=var,command=self.layout_panels).grid(row=1+i//2,column=i%2,sticky="ew",padx=4,pady=4)
        if self.driver in ("i915","xe"):
            ttk.Checkbutton(body,text="Measure Intel render activity",variable=self.gpu_enabled,command=self.layout_panels).grid(row=5,column=0,columnspan=2,sticky="w",pady=6)
        ttk.Button(body,text="Done",command=win.destroy).grid(row=6,column=1,sticky="e",pady=(10,0))
        win.bind("<Escape>",lambda e:win.destroy())
        win.grab_set()

    def layout_panels(self, save=True):
        visible=[k for k in PANELS if self.panels[k].get()]
        for name,button in self.cards.items():
            button.pack_forget()
            if name in visible:
                button.pack(fill="x",pady=1)
                button.configure(text=self.short(name))
        if self.detail_key not in visible:self.detail_key=visible[0] if visible else None
        if visible:self.detail_area.grid()
        else:self.detail_area.grid_remove()
        for k in visible:self.paint_row(k)
        self.samples.clear()
        self.update_gpu_mode()
        if save:
            self.save()
            self.reschedule()

    def traffic(self,key,now,current):
        self.traffic_info=None
        old_time,old = self.samples.get(key,(now,{}))
        self.samples[key] = now,current
        if not current:
            return "Counters unavailable"
        common = current.keys() & old.keys()
        if not common or now<=old_time:
            return "Sampling…"
        dt=now-old_time
        def change(name,i):
            return max(0,current[name][i]-old[name][i])/dt
        measured=[sum(change(name,i) for name in common) for i in (0,1)]
        rates=list(map(rate,measured))
        self.traffic_info=(measured,sorted(common))
        if key=="Network":
            return f"↓ {rates[0]}   ↑ {rates[1]}"
        busy=max(change(name,2)/10 for name in common)
        return f"{min(100,busy):.1f}% busiest drive\nR {rates[0]}   W {rates[1]}"

    def apply_numbers(self):
        try:
            interval=float(self.interval.get())
            if not .25<=interval<=3600:
                raise ValueError("Refresh interval must be 0.25–3600 seconds.")
            cutoff=self.hardware_limit
            if self.cutoff.get().strip():
                if cutoff is None:
                    raise ValueError("CPU critical limit unavailable.")
                cutoff=float(self.cutoff.get())
                if not 0<cutoff<=self.hardware_limit:
                    raise ValueError(f"Choose a temperature above zero and at most {self.hardware_limit:g} °C.")
        except ValueError as exc:
            messagebox.showerror("Settings",str(exc))
            return
        self.period,self.limit=interval,cutoff
        self.cut_display.set(self.limit_text())
        self.save()
        self.reschedule()

    def limit_text(self):
        return f"Max Temp: {self.limit:g} °C" if self.limit is not None else "Max Temp: unavailable"

    def save(self):
        data=dict(theme=self.theme.get(),interval=self.period, panels=[k for k,v in self.panels.items() if v.get()],
                  intel=self.gpu_enabled.get(),gpu_device=self.preferred_gpu,cutoff=self.limit,minimized=self.mini.get(),close_min=self.close_min.get())
        data.update(overlay_key=self.keyname,overlay_position=self.overlay_pos,
                    overlay_fields=[k for k,v in self.hud_fields.items() if v.get()],fps_file=self.fpsfile.get())
        try:
            atomic_text(self.config_path,json.dumps(data))
        except OSError as e:
            messagebox.showerror("Settings",str(e))

    def autorun(self):
        target=USER_START/"desk-monitor.desktop"
        try:
            if self.autorun_var.get():
                installed=Path.home()/".local/share/desk-monitor/deskmonitor.py"
                script=str(installed if installed.is_file() else Path(__file__).resolve()).replace("%","%%").replace('"','\\"')
                atomic_text(target,'[Desktop Entry]\nType=Application\nName=Desk Monitor\nExec=/usr/bin/python3 "'+script+'" --login\n')
            elif target.exists():
                atomic_text(target,login_text(target,False))
        except OSError as e:
            messagebox.showerror("Startup",str(e))
        self.sync_autorun()

    def sync_autorun(self):
        entry=login_entries().get("desk-monitor.desktop")
        self.autorun_var.set(bool(entry and entry[2]))
        self.sync_mini()

    def sync_mini(self):
        if hasattr(self,"mini_check"):
            self.mini_check.configure(state="normal" if self.autorun_var.get() else "disabled")

    def sort_login(self,column):
        self.login_reverse=not self.login_reverse if self.login_col==column else False
        self.login_col=column
        self.load_startup()

    def startup_menu(self,event):
        row=self.startlist.identify_row(event.y)
        if not row or row not in self.entries:
            return
        self.startlist.selection_set(row)
        path,name,enabled=self.entries[row]
        if hasattr(self,"context_menu"):
            self.context_menu.destroy()
        menu=self.context_menu=tk.Menu(self.root,tearoff=False)
        menu.add_command(label="Disable at login" if enabled else "Enable at login",command=self.toggle_login)
        pids=matching_instances(path)
        for pid in pids:
            menu.add_command(label=f"Terminate {name} ({pid})…",command=lambda pid=pid:self.end_instance(path,name,pid))
        if not pids:
            menu.add_command(label="No matching running instance",state="disabled")
        self.popup(menu,event)

    def end_instance(self,path,name,pid):
        try:
            fd=os.pidfd_open(pid)
            try:
                if pid not in matching_instances(path):
                    return
                if messagebox.askyesno("Terminate application",f"Ask {name} ({pid}) to exit now? Unsaved work may be lost.",parent=self.root):
                    signal.pidfd_send_signal(fd,signal.SIGTERM)
            finally:
                os.close(fd)
        except (OSError,AttributeError) as exc:
            messagebox.showerror("Terminate",str(exc))

    def reschedule(self,*args):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        self.tick()

    def login_selection(self,event=None):
        selected = self.startlist.selection()
        if selected and selected[0] in self.entries:
            self.switch_btn.configure(state="normal",text="Disable" if self.entries[selected[0]][2] else "Enable")
        else:
            self.switch_btn.configure(state="disabled",text="Enable / Disable")

    def load_startup(self,only_changes=False):
        current=login_entries()
        self.last_login_check=time.monotonic()
        if only_changes and current==getattr(self,"entries",None):
            return
        self.entries=current
        self.render_startup()

    def render_startup(self):
        current = getattr(self, "entries", {})
        selected=self.startlist.selection()
        self.autorun_var.set(bool(current.get("desk-monitor.desktop",(None,None,False))[2]))
        self.sync_mini()
        for i,(key,label) in enumerate((("#0","Login application"),("enabled","Startup"))):
            arrow=(" ▼" if self.login_reverse else " ▲") if i==self.login_col else ""
            self.startlist.heading(key,text=label+arrow,command=lambda i=i:self.sort_login(i))
        self.startlist.delete(*self.startlist.get_children())
        for key,(path,name,enabled) in sorted(current.items(),key=lambda x: (x[1][2] if self.login_col else False,x[1][1].casefold()),reverse=self.login_reverse):
            if self.login_search.get().casefold() not in name.casefold():
                continue
            self.startlist.insert("","end",iid=key,text=name,image=self.row_icons.get(name,desktop_fields(path).get("icon")),values=("Enabled" if enabled else "Disabled",))
        if selected and self.startlist.exists(selected[0]):
            self.startlist.selection_set(selected[0])
        self.login_selection()

    def toggle_login(self):
        selected = self.startlist.selection()
        if selected:
            record = login_entries().get(selected[0])
            if record is None:
                self.load_startup()
                return
            path,_,enabled = record
            try:
                atomic_text(USER_START/path.name,login_text(path,not enabled))
                self.load_startup()
                self.startlist.selection_set(path.name)
            except (OSError,ValueError) as e:
                messagebox.showerror("Startup",str(e),parent=self.root)

    def add_login(self):
        win=tk.Toplevel(self.root)
        win.title("Add startup application")
        win.transient(self.root)
        frame=ttk.Frame(win,padding=12)
        frame.pack(fill="both",expand=True)
        query=tk.StringVar()
        ttk.Entry(frame,textvariable=query).pack(fill="x",pady=4)
        listing=tk.Listbox(frame,width=52,height=15,bg=self.card_color,fg=self.ink_color,selectbackground=self.accent,
                           selectforeground=self.card_color,highlightthickness=0,exportselection=False)
        listing.pack(fill="both",expand=True)
        apps={}
        for folder in [Path(os.environ.get("XDG_DATA_HOME") or Path.home()/".local/share"),*[Path(v) for v in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")]]:
            for path in (folder/"applications").glob("*.desktop"):
                info=desktop_fields(path)
                if info.get("type")=="Application" and info.get("exec") and info.get("hidden")!="true":
                    apps.setdefault(path.name,(info.get("name",path.stem),path))
        visible=[]
        def refresh(*_):
            visible[:]=sorted((v for v in apps.values() if query.get().casefold() in v[0].casefold()),key=lambda v:v[0].casefold())
            listing.delete(0,"end")
            for name,_ in visible:
                listing.insert("end",name)
        def choose(*_):
            index=listing.curselection()
            if index:
                path=visible[index[0]][1]
                win.destroy()
                self.add_launcher(path)
        query.trace_add("write",refresh)
        refresh()
        listing.bind("<Double-1>",choose)
        listing.bind("<Return>",choose)
        ttk.Button(frame,text="Add selected application",command=choose).pack(pady=4)
        ttk.Button(frame,text="Browse for .desktop file…",command=lambda:self.browse_launcher(win)).pack()
        win.grab_set()

    def browse_launcher(self,win):
        path=filedialog.askopenfilename(parent=win,filetypes=[("Launcher","*.desktop")])
        if path:
            win.destroy()
            self.add_launcher(Path(path))

    def add_launcher(self,path):
        info = desktop_fields(path)
        if info.get("type")!="Application" or not info.get("exec"):
            messagebox.showerror("Startup","Choose an application launcher with an Exec command.")
            return
        target = USER_START/path.name
        if target.exists() or path.name in self.entries:
            messagebox.showinfo("Startup","A startup entry with this filename already exists.")
            return
        try:
            atomic_text(target,login_text(path,True))
            self.load_startup()
        except (OSError,ValueError) as e:
            messagebox.showerror("Startup",str(e))

    def change_preferences(self,event=None):
        self.apply_theme()
        self.save()

    def apply_theme(self):
        dark = self.theme.get()=="Dark"
        bg,card,ink,muted,accent,selection = (("#171f27","#202c36","#edf4f8","#bacad5","#80d5be","#2f514f") if dark else
            ("#eff3f6","#ffffff","#172c3d","#455b6e","#126353","#c0e3da"))
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".",background=bg,foreground=ink,fieldbackground=card,bordercolor=bg,lightcolor=bg,darkcolor=bg,font=("Sans",10))
        # Keep the thumb in its drag palette when the pointer crosses its edge.
        if not getattr(self,"scroll_states_set",False):
            self.root.bind_class("TScrollbar","<ButtonPress-1>",lambda e:e.widget.state(["pressed"]),add="+")
            self.root.bind_class("TScrollbar","<ButtonRelease-1>",lambda e:e.widget.state(["!pressed"]),add="+")
            self.scroll_states_set=True
        style.configure("TCheckbutton",background=bg,foreground=ink,indicatorbackground=card,indicatorforeground=ink)
        style.map("TCheckbutton",indicatorbackground=[("selected",accent),("active",selection)],indicatorforeground=[("selected",bg)])
        style.configure("Title.TLabel",font=("Sans",14,"bold"))
        style.configure("Muted.TLabel",foreground=muted)
        style.configure("Reading.TLabel",foreground=ink,font=("Sans",12,"bold"))
        style.configure("Start.TButton",padding=(12,6),font=("Sans",10,"bold"))
        style.map("Start.TButton",background=[("disabled",card),("pressed",selection),("active",selection),("!disabled",accent)],
                  foreground=[("disabled",muted),("pressed",ink),("active",ink),("!disabled",bg)])
        style.configure("TNotebook.Tab",padding=(12,8))
        style.map("TNotebook.Tab",padding=[("selected",(12,8))],
                  lightcolor=[("selected",selection),("!selected",bg)],
                  darkcolor=[("selected",selection),("!selected",bg)])
        style.configure("Treeview",background=card,fieldbackground=card,foreground=ink,rowheight=27)
        thumb,hover,pressed=("#546575","#72899a","#8dbcae") if dark else ("#adbdc5","#879fa9","#578879")
        for orient in ("Vertical","Horizontal"):
            bar=orient+".TScrollbar"
            style.configure(bar,background=thumb,troughcolor=bg,bordercolor=bg,arrowcolor=ink,
                            lightcolor=thumb,darkcolor=thumb,gripcount=0,arrowsize=14)
            for option in ("background","lightcolor","darkcolor"):
                style.map(bar,**{option:[("disabled",card),("pressed",pressed),("active",hover)]})
            style.map(bar,arrowcolor=[("pressed",bg),("active",ink)])
        for widget in ("TButton","TMenubutton","TCombobox"):
            style.map(widget,background=[("disabled",bg),("pressed",selection),("active",card)],
                      foreground=[("disabled",muted),("pressed",ink),("active",ink)])
        style.configure("Treeview.Heading",padding=5,font=("Sans",10,"bold"))
        for widget in ("TButton","TCheckbutton","Treeview.Heading","TNotebook.Tab"):
            style.map(widget,background=[("selected",card),("pressed",selection),("active",selection)],foreground=[("active",ink)])
        style.map("TButton", foreground=[("disabled","#7b8a97" if dark else "#647789"),("!disabled",ink)],
                  bordercolor=[("disabled",card),("active",accent)])
        style.map("Treeview",background=[("selected",selection)],foreground=[("selected",ink)])
        style.map("TCombobox",fieldbackground=[("readonly",card)],foreground=[("readonly",ink)])
        self.root.option_add("*TCombobox*Listbox.background",card)
        self.root.option_add("*TCombobox*Listbox.foreground",ink)
        style.configure("Horizontal.TProgressbar",background=accent,troughcolor=card)
        edge = "#566b73" if dark else "#8194a4"
        for widget in ("TEntry","TCombobox","TButton","Treeview.Heading","TNotebook.Tab"):
            style.configure(widget,bordercolor=edge,arrowcolor=ink,insertcolor=ink)
        for widget in ("TEntry","TCombobox"):
            style.configure(widget,fieldbackground=card,selectbackground=selection,selectforeground=ink)
            style.map(widget,fieldbackground=[("disabled",bg),("readonly",card),("!disabled",card)],
                      foreground=[("disabled",muted),("!disabled",ink)],bordercolor=[("focus",accent),("!focus",edge)])
        style.map("TNotebook.Tab",background=[("selected",selection),("active",card),("!selected",bg)],
                  bordercolor=[("selected",selection),("!selected",bg)],
                  foreground=[("selected",ink),("!selected",muted)])
        for opt,color in (("background",bg),("foreground",ink),("selectBackground",selection),
                          ("selectForeground",ink),("activeBackground",selection),("activeForeground",ink),
                          ("insertBackground",ink),("highlightBackground",bg),("highlightColor",accent)):
            self.root.option_add("*"+opt,color)
        for opt,color in (("background",card),("foreground",ink),("selectBackground",selection),("selectForeground",ink)):
            self.root.option_add("*TCombobox*Listbox."+opt,color)
        self.refresh_dialog_colors(self.root,bg,card,ink,selection)

        self.chart_colors=dict(bg=bg,card=card,ink=ink,selected=selection,hover="#283d46" if dark else "#d9e5ed",
                               grid="#344652" if dark else "#c9d5de",edge="#5d7788" if dark else "#718799",
                               line="#8ac4ff" if dark else "#2369a4",fill="#253f58" if dark else "#dcecf9")
        self.traces = {
            "CPU usage": ("#69d6bf","#1d443f") if dark else ("#007361","#d2ebe6"),
            "Graphics": ("#c2a3f5","#3c3455") if dark else ("#7140a7","#eee5f9"),
            "CPU temperature": ("#f5b574","#513e34") if dark else ("#a85413","#f7e6d9"),
            "Network": ("#ef96b5","#4d3042") if dark else ("#a43567","#f7e2ec"),
        }
        for name in self.cards:self.paint_row(name)
        self.composition.configure(bg=selection)
        self.draw_performance()
        self.root.configure(bg=bg)
        self.card_color,self.ink_color=card,ink
        self.accent = accent
        if self.overlay:
            self.hud_label.configure(bg=card,fg=ink)
        style.map("TCheckbutton",foreground=[("disabled", "#7b8a97" if dark else "#647789"),("active",ink)])
        for canvas,samples in self.graphs.values():
            canvas.configure(bg=card)
            if canvas.winfo_ismapped():
                self.draw_timeline(canvas,samples,100,"%")

    def refresh_dialog_colors(self,parent,bg,card,ink,selection):
        for child in parent.winfo_children():
            if isinstance(child,ttk.Combobox):
                lb=str(child)+".popdown.f.l"
                if self.root.tk.call("winfo","exists",lb):
                    self.root.tk.call(lb,"configure","-background",card,"-foreground",ink,
                                      "-selectbackground",selection,"-selectforeground",ink)
            elif isinstance(child,tk.Toplevel):
                child.configure(bg=bg)
            elif isinstance(child,(tk.Listbox,tk.Text)):
                child.configure(bg=card,fg=ink,selectbackground=selection,selectforeground=ink)
            self.refresh_dialog_colors(child,bg,card,ink,selection)

    def release_input_focus(self,event):
        target=event.widget
        if not isinstance(target,tk.Misc):
            return
        top=target.winfo_toplevel()
        try:
            focused=top.focus_get()
        except (KeyError,tk.TclError):
            return
        if isinstance(focused,(ttk.Entry,tk.Entry,tk.Text)) and target is not focused:
            if not isinstance(target,(ttk.Entry,tk.Entry,tk.Text)):
                top.focus_set()

    def plot(self,name,value):
        canvas,samples=self.graphs[name]
        samples.append((time.monotonic(),value))
        if canvas.winfo_ismapped():
            self.draw_timeline(canvas,samples,100,"%")

    def set_gpu(self,index):
        self.gpu_label,self.driver,self.busy,self.clock = self.adapters[index]
        self.gpu_sensors = list(self.busy.parent.glob("hwmon/hwmon*/temp1_input")) if self.busy else []
        self.rig_caption.set(f"{self.model}  ·  {CORES} threads  ·  {self.ram_total/2**30:.1f} GiB RAM  ·  {self.driver}")
        self.gpu_sample_time = None
        self.gpu_sample_value = None
        self.gpu_asleep = False
        pmu = None
        if self.driver == "i915" and self.busy:
            device = self.busy.parent.resolve().name
            pmu_root = Path("/sys/bus/event_source/devices")
            specific = pmu_root/("i915_"+device.replace(":","_"))
            pmu = specific if specific.is_dir() else pmu_root/"i915" if device=="0000:00:02.0" else None
        self.intel = IntelMeter(self.root,pmu,self.busy.parents[1].name if self.busy else None)
        self.client_meter=ClientRenderMeter(self.busy.parent if self.busy else None)
        self.client_reading=False
        address = self.busy.parent.resolve().name if self.busy else ""
        device_args = ["-i",address] if re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]",address) else []
        self.nvidia=BackgroundRead(["nvidia-smi",*device_args,"--query-gpu=utilization.gpu","--format=csv,noheader,nounits"],3)
        self.nv_percent=None

    def switch_gpu(self,event):
        self.intel.stop()
        self.set_gpu(self.gpu_picker.current())
        self.history60["Graphics"].clear()
        self.graphs["Benchmark GPU"][1].clear()
        self.detail_data.pop("Graphics",None)
        self.gpu_enabled.set(True)
        self.preferred_gpu = self.busy.parent.resolve().name if self.busy else ""
        self.update_gpu_mode()
        self.save()
        self.reschedule()

    def gpu_reading(self, now):
        # The dashboard, benchmark and overlay share one sample per tick.
        if now != self.gpu_sample_time:
            self.gpu_sample_value = self.read_gpu_counter(now)
            self.gpu_sample_time = now
        return self.gpu_sample_value

    def read_gpu_counter(self,now):
        self.client_reading = False
        self.gpu_asleep = bool(self.busy and read(self.busy.parent/"power/runtime_status")=="suspended")
        if self.gpu_asleep:
            self.nv_percent = None
            self.intel.stop()
            return None
        if self.driver in ("i915", "xe") and not self.intel.detail:
            self.update_gpu_mode()
        self.intel.sample_counter(now)
        raw=read(self.busy) if self.busy else ""
        if raw.isdigit() and int(raw)<=100:return int(raw)
        if self.driver=="nvidia":
            result=self.nvidia.sample(now)
            if result:
                lines=(result[1] or "").strip().splitlines()
                self.nv_percent=int(lines[0]) if lines and lines[0].isdigit() and int(lines[0])<=100 else None
            return self.nv_percent
        if self.intel.percent is None and self.driver in ("i915","xe") and self.intel.detail and not self.intel.detail.startswith("Waiting"):
            value=self.client_meter.reading(now)
            self.client_reading=value is not None
            return value
        return self.intel.percent

    def update_gpu_mode(self):
        visible = self.tabs.select() if self.root.state()=="normal" else ""
        wants_gpu = (visible == str(self.tests) or
                     (self.overlay and self.hud_fields["Graphics"].get()) or
                     (visible == str(self.home) and self.gpu_enabled.get() and self.panels["Graphics"].get()))
        if self.driver in ("i915","xe") and wants_gpu and read(self.busy.parent/"power/runtime_status")!="suspended":
            self.intel.start()
        else:
            self.intel.stop()

    def switched(self, event):
        self.samples.clear()
        self.update_gpu_mode()
        if self.tabs.select()==str(self.startup):
            self.load_startup()
        if self.tabs.select()==str(self.prefs):
            self.sync_autorun()
        if self.tabs.select()!=str(self.procs):
            self.previous = {}
            self.proc_time = None
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        self.tick()

    def sort(self, key):
        self.reverse = not self.reverse if key==self.sortkey else key != 0
        self.sortkey = key
        self.headers()
        self.draw_rows()

    def headers(self, hover=-1):
        for i,label in enumerate(self.headings):
            mark = (" ▼" if self.reverse else " ▲") if i==self.sortkey else (" ↕" if i==hover else "")
            self.tree.heading(("#0","cpu","ram","disk","net")[i],text=label+mark)
        self.tree.configure(cursor="hand2" if hover>=0 else "")

    def hover(self,event):
        col = self.tree.identify_column(event.x)
        idx = int(col[1:]) if col and self.tree.identify_region(event.x,event.y)=="heading" else -1
        if idx != getattr(self,"hover_index",None):
            self.headers(idx)
            self.hover_index = idx

    def draw_rows(self):
        term = self.search.get().casefold()
        groups = {}
        for row in self.rows:
            key, title = self.identities.get(row[-1], (row[0], row[0]))
            groups.setdefault((key, title), []).append(row)
        visible = []
        for (key, title), members in groups.items():
            if term and term not in title.casefold() and not any(term in row[0].casefold() for row in members):
                continue
            if len(members) == 1:
                summary = members[0][:5]
            else:
                totals = []
                for column in range(1, 5):
                    known = [row[column] for row in members if row[column] >= 0]
                    totals.append(sum(known) if known else -1)
                summary = (f"{title} ({len(members)})", *totals)
            visible.append((summary, key, title, members))

        def sort_value(row):
            return row[0].casefold() if self.sortkey == 0 else row[self.sortkey]

        visible.sort(key=lambda group: sort_value(group[0]), reverse=self.reverse)
        live = {}
        order = {"": []}

        def put(parent, iid, row, icon):
            order[parent].append(iid)
            previous = self.tree_nodes.get(iid)
            current = (row, icon)
            live[iid] = current
            if previous == current:
                return
            values = tuple(f"{v:.1f}" if v >= 0 else "—" for v in row[1:5])
            if previous is None:
                self.tree.insert(parent, "end", iid=iid, text=row[0], values=values, image=icon)
            else:
                self.tree.item(iid, text=row[0], values=values, image=icon)

        for summary, key, title, members in visible:
            icon = self.row_icons.get(title)
            if len(members) == 1:
                put("", str(members[0][-1]), summary, icon)
                continue
            gid = "app:" + key
            put("", gid, summary, icon)
            order[gid] = []
            for row in sorted(members, key=sort_value, reverse=self.reverse):
                put(gid, str(row[-1]), row[:5], icon)

        # Reparent survivors before deleting a group that shrank to one.
        # Batch a changed ordering into one Tk call per affected parent.
        for parent, children in order.items():
            if self.tree_order.get(parent) != children:
                self.tree.set_children(parent, *children)
        obsolete = self.tree_nodes.keys() - live.keys()
        if obsolete:
            self.tree.delete(*obsolete)
        self.tree_nodes = live
        self.tree_order = order

    def popup(self,menu,event):
        menu.configure(bg=self.card_color,fg=self.ink_color,activebackground=self.accent,
                       activeforeground=self.card_color)
        def outside(ev):
            if not (0<=ev.x<menu.winfo_width() and 0<=ev.y<menu.winfo_height()):
                menu.unpost()
                menu.grab_release()
                return "break"
        menu.bind("<ButtonPress>",outside)
        menu.tk_popup(event.x_root,event.y_root)

    def process_menu(self,event):
        iid=self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        pids=([int(v) for v in self.tree.get_children(iid)] if iid.startswith("app:") else [int(iid)])
        snapshot=[(pid,self.previous[pid][1]) for pid in pids if pid in self.previous]
        if not snapshot:
            return
        if hasattr(self,"context_menu"):
            self.context_menu.destroy()
        menu=self.context_menu=tk.Menu(self.root,tearoff=False)
        menu.add_command(label="Open file location",command=lambda:self.process_action(snapshot,"location"))
        menu.add_command(label="Details…",command=lambda:self.process_action(snapshot,"details"))
        for action in ("Terminate","Kill"):
            menu.add_command(label=f"{action} {len(snapshot)} process(es)…",command=lambda a=action:self.process_action(snapshot,a))
        self.popup(menu,event)

    def process_action(self,snapshot,action):
        try:
            if action in ("Terminate","Kill"):
                if any(pid==os.getpid() for pid,_ in snapshot):
                    raise ValueError("This selection includes Desk Monitor. Use Quit in Settings.")
                if not messagebox.askyesno(action,f"{action} {len(snapshot)} selected process(es)? Unsaved work may be lost.",parent=self.root):
                    return
            details=[]
            for pid,birth in snapshot:
                proc=Path("/proc")/str(pid)
                try:
                    fd=os.pidfd_open(pid)
                except ProcessLookupError:
                    continue
                try:
                    raw=read(proc/"stat")
                    fields=raw[raw.rfind(")")+2:].split()
                    if len(fields)<22 or int(fields[19])!=birth:
                        continue
                    if action in ("Terminate","Kill"):
                        if pid==os.getpid():
                            raise ValueError("Use Quit Desk Monitor to close this application.")
                        signal.pidfd_send_signal(fd,signal.SIGTERM if action=="Terminate" else signal.SIGKILL)
                    elif action=="location":
                        exe=(proc/"exe").resolve(strict=True)
                        subprocess.Popen(["xdg-open",str(exe.parent)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                        return
                    else:
                        args=(proc/"cmdline").read_bytes().replace(b"\0",b" ").decode(errors="replace")
                        details.append(f"{read(proc/'comm')}  ·  {pid}  ·  {int(fields[21])*PAGE/MiB:.1f} MiB\n{args[:400]}")
                finally:
                    os.close(fd)
            if action=="details":
                win=tk.Toplevel(self.root)
                win.title("Process details")
                out=tk.Text(win,width=78,height=18,wrap="word",bg=self.card_color,fg=self.ink_color)
                out.pack(fill="both",expand=True)
                out.insert("1.0","\n\n".join(details) or "The selection has exited.")
                out.configure(state="disabled")
        except (OSError,ValueError,AttributeError) as exc:
            messagebox.showerror("Processes",str(exc),parent=self.root)


    def sample_processes(self, now):
        rates=self.net_rates.update(now)
        current = process_sample()
        rows = []
        ids={}
        for pid,(name,birth,ticks,rss,io) in current.items():
            prev = self.previous.get(pid)
            if prev and prev[:2]==(name,birth) and pid in self.identities:
                ids[pid]=self.identities[pid]
            else:
                try:
                    exe=os.readlink(f"/proc/{pid}/exe".encode()).decode(errors="replace")
                    title=Path(exe).name
                    key=exe
                    if title.startswith(("python","bash","sh","java","electron")):
                        with open(f"/proc/{pid}/cmdline", "rb") as command:
                            args=command.read(8192).split(b"\0",2)
                        if len(args)>1 and args[1] and not args[1].startswith(b"-"):
                            script=args[1].decode(errors="replace")
                            key+=":"+script
                            title=Path(script).name
                    if name == "Desk Monitor" and title in ("deskmonitor.py", "desk-monitor"):
                        title = "Desk Monitor"
                    elif name == "ClipMgr" and title in ("clipmgr.py", "clipmgr"):
                        title = "Clipboard Manager"
                    ids[pid]=(key,title)
                except OSError:
                    ids[pid]=(name,name)
            cpu = disk = -1
            if prev and birth==prev[1] and self.proc_time and now>self.proc_time:
                cpu = max(0,100*(ticks-prev[2])/CLOCK/(now-self.proc_time))
                if io is not None and prev[4] is not None:
                    disk = max(0,io-prev[4])/1024/(now-self.proc_time)
            display_name = ids[pid][1] if name in ("Desk Monitor", "ClipMgr") else name
            rows.append((display_name,cpu,rss/MiB,disk,rates.get(pid,-1),pid))
        self.identities=ids
        self.rows, self.previous, self.proc_time = rows, current, now
        self.draw_rows()

    def overview(self, now, temp, cpu, total, avail):
        home=self.tabs.select()==str(self.home) and self.root.state()=="normal"
        for name,var in self.panels.items():
            if not ((home and var.get()) or (self.overlay and self.hud_fields[name].get())):
                continue
            number=None
            maximum,unit,ratio=100,"%",None
            if name=="CPU usage":
                value=cpu
                number=float(cpu[:-1]) if cpu.endswith("%") else None
                details=f"{self.model}\n{CORES} logical processors   ·   Load average {os.getloadavg()[0]:.2f} (1 min)"
            elif name=="Memory":
                number=(total-avail)/2**30
                maximum=total/2**30
                ratio=number/maximum if maximum else 0
                unit="GiB"
                value=f"{number:.2f} / {maximum:.2f} GiB   ({ratio:.0%})"
                details=f"In use   {number:.2f} GiB        Available   {avail/2**30:.2f} GiB"
                if name==self.detail_key and home:
                    def mib(k):
                        return self.mem_fields.get(k, 0)/MiB
                    details+=f"\nCached   {mib('Cached'):.0f} MiB        Buffers   {mib('Buffers'):.0f} MiB\nCommitted   {mib('Committed_AS')/1024:.2f} GiB        Shared   {mib('Shmem'):.0f} MiB"
            elif name=="CPU temperature":
                number=temp
                maximum,unit=self.hardware_limit or 120,"°C"
                value=f"{temp:.0f} °C" if temp is not None else "Sensor unavailable"
                details=f"{self.model}\n{self.limit_text()}   ·   {len(self.paths)} temperature channels"
            elif name=="Graphics":
                number=self.gpu_reading(now)
                clock=read(self.clock) if self.clock and not self.gpu_asleep else ""
                value=f"{number:.0f}% utilization" if number is not None else "Utilization unavailable"
                if self.gpu_asleep:
                    value = "GPU suspended"
                details=f"{self.gpu_label}   ·   Driver {self.driver}"
                if clock.isdigit():
                    details+=f"   ·   Clock {clock} MHz"
                if self.client_reading and number is not None:
                    details+="\nRender activity of visible applications"
            elif name=="Storage · home volume":
                space=shutil.disk_usage(Path.home())
                number=space.used/2**30
                maximum,unit=space.total/2**30,"GiB"
                value=f"{space.free/2**30:.1f} GiB free"
                details=f"Used   {number:.1f} GiB        Capacity   {maximum:.1f} GiB\nHome directory   {Path.home()}"
            elif name=="Swap":
                capacity=self.mem_fields.get("SwapTotal",0)/MiB
                free=self.mem_fields.get("SwapFree",0)/MiB
                number=capacity-free
                maximum,unit=capacity,"MiB"
                value=f"{number:.0f} / {capacity:.0f} MiB"
                details=f"Used   {number:.0f} MiB        Free   {free:.0f} MiB"
            else:
                net=name=="Network"
                value=self.traffic(name,now,network_sample() if net else disk_sample())
                details=value.replace("\n","    ")
                if self.traffic_info:
                    rates,devices=self.traffic_info
                    details+="\n"+", ".join(devices)
                    number=sum(rates) if net else float(value.split("%")[0])
                if net:
                    maximum=max([1024,number or 0]+[v for t,v in self.history60[name] if v is not None and now-t<=60])
                    unit="B/s"
            if self.metrics[name].get() != value:
                self.metrics[name].set(value)
            if home and var.get():
                if name in ("Memory","Storage · home volume","Swap"):
                    summary=f"{100*number/maximum:.0f}%" if maximum else "Off"
                elif name=="Network":
                    summary=rate(number) if number is not None else "—"
                else:
                    summary=f"{number:.0f}{unit}" if number is not None else "—"
                text = f"{self.short(name)}   {summary}"
                if self.cards[name]["text"] != text:
                    self.cards[name].configure(text=text)
                self.detail_data[name]=details,maximum,unit,ratio
                self.history60[name].append((now,number))
        if home:self.draw_performance()

    def make_tests(self):
        self.rig_row(self.tests)
        columns=ttk.Frame(self.tests)
        columns.pack(fill="both",expand=True)
        f=ttk.Frame(columns,padding=(0,0,12,0))
        f.pack(side="left",fill="y")
        charts=ttk.Frame(columns)
        charts.pack(side="right",fill="both",expand=True)
        self.mode = tk.StringVar(value=MODES[0])
        self.level = tk.StringVar(value=LEVELS[0])
        self.duration = tk.StringVar(value="15s")
        self.controls = []
        for name,var,choices in (("Workload",self.mode,MODES),("Intensity",self.level,LEVELS),
                                 ("Duration (s, m or h)",self.duration,("15s","30s","1m","5m","30m","1h"))):
            line = ttk.Frame(f)
            line.pack(fill="x",pady=3)
            ttk.Label(line,text=name).pack(anchor="w")
            box = ttk.Combobox(line,textvariable=var,values=choices,state="normal" if var is self.duration else "readonly",width=20)
            box.pack(fill="x")
            self.controls.append(box)
        self.profile = tk.StringVar()
        self.profile_label=ttk.Label(f,textvariable=self.profile,style="Muted.TLabel",wraplength=252)
        self.profile_label.pack(anchor="w",pady=5)
        for var in (self.mode,self.level):
            var.trace_add("write",lambda *_: self.describe())
        self.describe()
        temp_row=ttk.Frame(f)
        temp_row.pack(anchor="w")
        ttk.Label(temp_row,textvariable=self.cut_display).pack(side="left")
        self.help_mark(temp_row,"The benchmark stops when a CPU sensor reads this temperature. Change Max Temp in Settings, up to the CPU driver’s critical limit.").pack(side="left",padx=5)
        actions = ttk.Frame(f)
        actions.pack(fill="x",pady=4)
        self.start_btn = ttk.Button(actions,text="Start benchmark",style="Start.TButton",command=self.start)
        self.start_btn.pack(side="left")
        if self.limit is None:
            self.start_btn.configure(state="disabled")
        self.stop_btn = ttk.Button(actions,text="Stop",state="disabled",command=lambda:self.stop("Stopped by user"))
        self.stop_btn.pack(side="left",padx=6)
        self.live = tk.StringVar()
        ttk.Label(f,textvariable=self.live,wraplength=230).pack(anchor="w",pady=5)
        self.chart_values={}
        for device in ("CPU","GPU"):
            panel=ttk.Frame(charts)
            panel.pack(fill="both",expand=True,pady=3)
            label=tk.StringVar(value=device+" usage")
            self.chart_values[device]=label
            ttk.Label(panel,textvariable=label,font=("Sans",10,"bold")).pack(anchor="w")
            self.time_axis(panel).pack(side="bottom",fill="x")
            canvas=tk.Canvas(panel,height=140,width=180,highlightthickness=0)
            canvas.resource = "CPU usage" if device=="CPU" else "Graphics"
            canvas.pack(fill="both",expand=True)
            samples=deque(maxlen=260)
            self.graphs["Benchmark "+device]=(canvas,samples)
            canvas.bind("<Configure>",lambda event,series=samples:
                        self.draw_timeline(event.widget,series,100,"%") if self.chart_colors else None)
        self.progress = ttk.Progressbar(f,maximum=100)
        self.progress.pack(fill="x")
        self.status = tk.StringVar(value="Ready" if self.limit else "The CPU driver doesn’t report a critical temperature. Benchmarks are disabled.")
        ttk.Label(f,textvariable=self.status,wraplength=248).pack(anchor="w",pady=5)
        ttk.Button(f,text="View results…",command=self.show_results).pack(fill="x",pady=3,before=self.profile_label)
        self.results_window=None
        self.session_results=[]

    def result_store(self):
        import sqlite3
        state=Path(os.environ.get("XDG_STATE_HOME") or Path.home()/".local/state")/"desk-monitor"
        state.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(state/"benchmarks.sqlite3",timeout=.2)
        db.execute("CREATE TABLE IF NOT EXISTS runs (date, workload, intensity, duration, peak, outcome, score)")
        return db

    def record_result(self,row):
        import sqlite3
        from contextlib import closing
        try:
            with closing(self.result_store()) as db, db:
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",row)
                db.execute("DELETE FROM runs WHERE rowid <= (SELECT rowid FROM runs ORDER BY rowid DESC LIMIT 1 OFFSET 100)")
        except (OSError,sqlite3.Error):
            self.session_results.insert(0,row)
            del self.session_results[100:]
            self.status.set(self.status.get()+" · saved for this session only")
        if self.results_window is not None and self.results_window.winfo_exists():
            self.refresh_results()

    def show_results(self):
        if self.results_window is not None and self.results_window.winfo_exists():
            self.results_window.lift()
            return
        import sqlite3
        from contextlib import closing
        win=self.results_window=tk.Toplevel(self.root)
        win.title("Benchmark results")
        win.transient(self.root)
        body=ttk.Frame(win,padding=12)
        body.pack(fill="both",expand=True)
        ttk.Label(body,text="Benchmark results",style="Title.TLabel").pack(anchor="w")
        search=tk.StringVar()
        ttk.Label(body,text="Filter by date, workload, intensity or outcome").pack(anchor="w",pady=(7,2))
        entry=ttk.Entry(body,textvariable=search)
        entry.pack(fill="x")
        area=ttk.Frame(body)
        area.pack(fill="both",expand=True,pady=8)
        columns=("Date","Workload","Intensity","Target","Peak","Outcome")
        tree=ttk.Treeview(area,columns=columns,show="headings",height=10,selectmode="browse")
        for col,width in zip(columns,(165,104,82,78,70,180)):
            tree.heading(col,text=col)
            tree.column(col,width=width,minwidth=40)
        bar=ttk.Scrollbar(area,command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right",fill="y")
        tree.pack(fill="both",expand=True)
        info=tk.StringVar()
        ttk.Label(body,textvariable=info,wraplength=540).pack(anchor="w")
        rows=[]
        def detail(*_):
            selected=tree.selection()
            if selected:
                date,mode,level,duration,peak,outcome,score=rows[int(selected[0])]
                info.set(f"{date} · {mode} · {level} · requested {duration} s · peak {peak:.1f} °C\n{outcome} · {score or 'No throughput measured'}")
        def filter_rows(*_):
            tree.delete(*tree.get_children())
            for i,row in enumerate(rows):
                date,mode,level,duration,peak,outcome,score=row
                if search.get().casefold() in " ".join(map(str,row)).casefold():
                    tree.insert("","end",iid=str(i),values=(date,mode.split(" · ")[0],level,f"{duration} s",f"{peak:.0f} °C",outcome))
            items=tree.get_children()
            if items:
                tree.selection_set(items[0])
                detail()
            else:
                info.set("No matching runs." if rows else "Completed and stopped runs will appear here.")
        def refresh():
            rows[:]=self.session_results
            try:
                with closing(self.result_store()) as db:
                    rows.extend(db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 100"))
            except (OSError,sqlite3.Error):
                filter_rows()
                info.set("Saved history could not be opened. Showing this session’s results.")
                return
            rows.sort(key=lambda row:row[0],reverse=True)
            filter_rows()
        self.refresh_results=refresh
        def closed(event):
            if event.widget is win:
                self.results_window=None
                self.refresh_results=None
        win.bind("<Destroy>",closed)
        win.bind("<Escape>",lambda e:win.destroy())
        tree.bind("<<TreeviewSelect>>",detail)
        search.trace_add("write",filter_rows)
        refresh()

    def settings(self):
        level = LEVELS.index(self.level.get())
        mode = MODES.index(self.mode.get())
        workers = (max(1,CORES//2),CORES)[level] if mode!=1 else 0
        size = (128,512)[level]*MiB if mode!=0 else 0
        return workers,size,(.80,1.)[level]

    def describe(self):
        workers,size,duty = self.settings()
        parts = []
        if workers:
            parts.append(f"{workers} SHA-256 " + ("worker" if workers == 1 else "workers"))
        if size:
            parts.append(f"{size//MiB} MiB memory working set")
        self.profile.set(" + ".join(parts)+f" · {duty:.0%} load target")

    def start(self):
        if self.jobs:
            return
        temp = temperature(self.paths)
        if temp is None or self.limit is None or temp>=self.limit:
            self.status.set("Test requires a readable CPU temperature and critical limit, with temperature below the limit.")
            return
        workers,size,duty = self.settings()
        block_size = ((8 if duty == 1 else 1) * MiB) if workers else 0
        if memory()[1] < size + block_size + 256*MiB:
            self.status.set("Insufficient available RAM for this profile and its reserve.")
            return
        try:
            self.seconds=seconds(self.duration.get())
        except ValueError as exc:
            self.status.set(str(exc))
            return
        # SHA-256 only reads its input. All workers can share the same bytes.
        try:
            cpu_block = b"\xa5" * block_size
        except MemoryError:
            self.status.set("Unable to allocate the benchmark buffer.")
            return
        self.event = threading.Event()
        self.stopped_at = None
        self.reason = ""
        self.began = time.monotonic()
        self.peak = temp
        self.finished = {}
        self.progress["value"] = 0
        for kind in ["CPU"]*workers+(["Memory"] if size else []):
            job = threading.Thread(target=workload,args=(kind,size,duty,self.began+self.seconds,self.event,self.log,cpu_block),daemon=True)
            try:
                job.start()
            except RuntimeError:
                self.stop("Could not start worker")
                if not self.jobs:
                    self.status.set(self.reason)
                    return
                break
            self.jobs.append(job)
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        for box in self.controls:
            box.configure(state="disabled")
        self.status.set("Running")
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        self.tick()

    def stop(self, reason):
        if not self.reason:
            self.reason = reason
            self.stopped_at = time.monotonic()
        self.event.set()

    def test_tick(self, now, temp, avail):
        if temp is None or self.limit is None or temp>=self.limit:
            self.stop("Temperature limit or sensor lost")
        elif avail < 192*MiB:
            self.stop("Low available memory")
        if temp is not None:
            self.peak = max(self.peak,temp)
        elapsed = max(.001,(self.stopped_at or now)-self.began)
        self.progress["value"] = min(100,100*elapsed/self.seconds)
        self.status.set(self.reason or f"Running · {max(0,self.seconds-int(elapsed))} s left")
        if any(j.is_alive() for j in self.jobs):
            return
        for job in self.jobs:
            job.join()
        self.jobs.clear()
        while not self.log.empty():
            kind,count,error = self.log.get_nowait()
            self.finished[kind] = self.finished.get(kind,0)+count
            if error:
                self.reason = error
        if self.reason:
            score = f"Stopped after {min(elapsed, self.seconds):.1f} s"
            outcome = self.reason
        else:
            score = " · ".join(f"{k} {self.finished[k]/self.seconds:.1f} MiB/s" for k in sorted(self.finished))
            outcome = score
        self.status.set(outcome + f" · peak {self.peak:.0f} °C")
        self.record_result((time.strftime("%Y-%m-%d %H:%M:%S"),self.mode.get(),self.level.get(),
                            self.seconds,self.peak,self.reason or "Completed",score))
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        for box in self.controls:
            box.configure(state="normal" if box is self.controls[-1] else "readonly")

    def tick(self):
        now = time.monotonic()
        tab=self.tabs.select() if self.root.state() not in ("withdrawn","iconic") else ""
        home=tab==str(self.home)
        def needs(key):
            return home and self.panels[key].get() or self.overlay and self.hud_fields[key].get()
        testing=tab==str(self.tests) or bool(self.jobs)
        temp=temperature(self.paths) if testing or needs("CPU temperature") else None
        self.mem_fields = memory_info() if testing or needs("Memory") or needs("Swap") else {}
        total = self.mem_fields.get("MemTotal", 0)
        avail = self.mem_fields.get("MemAvailable", 0)
        cpu="Sampling…"
        if tab==str(self.tests) or needs("CPU usage"):
            sample=cpu_sample()
            delta=sample[0]-self.cpu[0]
            if delta>0:
                cpu=f"{max(0,min(100,100*(1-(sample[1]-self.cpu[1])/delta))):.0f}%"
            self.cpu=sample
        if tab==str(self.startup) and now-self.last_login_check>=2:
            self.load_startup(True)
        if home or self.overlay:
            self.overview(now,temp,cpu,total,avail)
            if self.overlay:
                self.render_hud()
        if tab==str(self.procs):
            if self.proc_time is None or now-self.proc_time>=self.period-0.05:
                self.sample_processes(now)
        elif tab==str(self.tests):
            gpu=self.gpu_reading(now)
            cpupct=float(cpu[:-1]) if cpu.endswith("%") else None
            for name,value in (("CPU",cpupct),("GPU",gpu)):
                self.chart_values[name].set(f"{name} usage   {value:.0f}%" if value is not None else f"{name} usage   —")
                self.plot("Benchmark "+name,value)
            heat = f"{temp:.0f} °C" if temp is not None else "sensor unavailable"
            self.live.set(f"CPU   {cpu}    ·    {heat}\nAvailable RAM   {avail/2**30:.2f} GiB")
        if self.jobs:
            self.test_tick(now,temp,avail)
        self.timer=None
        if self.jobs or self.overlay or (home and self.detail_key is not None) or tab in (str(self.procs),str(self.tests),str(self.startup)):
            delay=350 if self.jobs else 2000 if tab==str(self.startup) else round(self.period*1000)
            self.timer=self.root.after(delay,self.tick)

    def close(self):
        if self.hotkey:
            self.hotkey.close()
        if self.jobs:
            self.event.set()
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        self.intel.stop()
        self.root.destroy()

if __name__ == "__main__":
    # Set the Linux task name once so process monitors can identify this app.
    try:
        with open("/proc/self/comm", "w") as task_name:
            task_name.write("Desk Monitor")
    except OSError:
        pass
    if sys.argv[1:2] == ["--render-icons"]:
        render_icons(sys.argv[2:])
        sys.exit(0)
    if "--version" in sys.argv:
        print("Desk Monitor 1.1 RC 1")
        sys.exit(0)
    if "--install" in sys.argv:
        install()
        sys.exit(0)
    root = tk.Tk()
    app = Monitor(root)
    if "--self-test" in sys.argv:
        root.withdraw()
        root.update_idletasks()
        assert memory()[0] > 0 and cpu_sample()[0] > 0
        assert os.getpid() in process_sample()
        for kind in ("CPU", "Memory"):
            results = queue.Queue()
            workload(kind, 4*MiB, .35, time.monotonic()+.08, threading.Event(), results)
            label, count, error = results.get_nowait()
            assert label == kind and count > 0 and not error, (label, count, error)
        app.close()
        print("Desktop, Linux counters and benchmark workers passed.")
    else:
        root.mainloop()
