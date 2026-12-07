"""Pure-stdlib VPN discovery and toggle controller for Windows (Launchpad).

Detects installed and active VPNs with zero third-party dependencies:
- Fast (~5 ms) background polling via Win32 ``iphlpapi.GetAdaptersAddresses`` (no subprocesses).
- Supports official CLIs where available (Tailscale, Mullvad, Cloudflare WARP, NordVPN,
  Mozilla VPN, Windows built-in RAS VPNs via ``rasdial``).
- Supports GUI-only desktop VPNs like ProtonVPN v4/v5 via standard Windows UI Automation
  (clicking the official Connect / Disconnect button cleanly, with safe fallback to opening
  the app window if signed out or prompted) so Kill Switch / DNS state stays intact.
- Classifies internet-routing privacy VPNs (``kind="tunnel"``) separately from private mesh
  VPNs like Tailscale without an exit node (``kind="mesh"``), so the top-bar indicator alerts
  you whenever an internet-routing VPN is active while still letting you toggle every VPN.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008

# Adapter name/description keywords that identify a VPN interface in Windows.
_VPN_ADAPTER_TOKENS = (
    "protonvpn", "proton vpn", "tailscale", "wireguard", "wintun", "openvpn",
    "tap-windows", "mullvad", "nordlynx", "nordvpn", "expressvpn", "surfshark",
    "cloudflarewarp", "cloudflare warp", "mozillavpn", "windscribe", "cyberghost",
    "anyconnect", "globalprotect", "fortinet", "fortissl", "ivpn", "pia ",
    "private internet access", "zerotier", "hamachi",
)


@dataclass(frozen=True)
class VpnEntry:
    id: str
    name: str
    kind: str                  # "tunnel" (routes internet) | "mesh" (private LAN mesh)
    connected: bool
    detail: str
    backend: str               # "proton" | "tailscale" | "mullvad" | "warp" | "nord" | "mozilla" | "ras" | "adapter"
    app_path: str = ""
    cli_path: str = ""
    adapter_name: str = ""


@dataclass(frozen=True)
class VpnSnapshot:
    vpns: tuple[VpnEntry, ...] = ()
    ts: float = 0.0

    @property
    def active_tunnels(self) -> list[VpnEntry]:
        return [v for v in self.vpns if v.connected and v.kind == "tunnel"]

    @property
    def active_meshes(self) -> list[VpnEntry]:
        return [v for v in self.vpns if v.connected and v.kind == "mesh"]

    @property
    def any_tunnel_on(self) -> bool:
        return any(v.connected and v.kind == "tunnel" for v in self.vpns)


# --------------------------------------------------------------------------- fast Win32 adapter reader
class _IP_ADAPTER_ADDRESSES_LH(ctypes.Structure):
    pass


_IP_ADAPTER_ADDRESSES_LH._fields_ = [
    ("Length", wintypes.ULONG),
    ("IfIndex", wintypes.DWORD),
    ("Next", ctypes.POINTER(_IP_ADAPTER_ADDRESSES_LH)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", ctypes.c_void_p),
    ("FirstAnycastAddress", ctypes.c_void_p),
    ("FirstMulticastAddress", ctypes.c_void_p),
    ("FirstDnsServerAddress", ctypes.c_void_p),
    ("DnsSuffix", wintypes.LPWSTR),
    ("Description", wintypes.LPWSTR),
    ("FriendlyName", wintypes.LPWSTR),
    ("PhysicalAddress", ctypes.c_ubyte * 8),
    ("PhysicalAddressLength", wintypes.DWORD),
    ("Flags", wintypes.DWORD),
    ("Mtu", wintypes.DWORD),
    ("IfType", wintypes.DWORD),
    ("OperStatus", ctypes.c_int),
]


def list_adapters() -> list[tuple[str, str, bool, int]]:
    """Return ``[(friendly_name, description, is_up, if_type)]`` via Win32 ``GetAdaptersAddresses``."""
    if not IS_WINDOWS:
        return []
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
        size = wintypes.ULONG(32768)
        buf = ctypes.create_string_buffer(size.value)
        # AF_UNSPEC=0, GAA_FLAG_SKIP_UNICAST|ANYCAST|MULTICAST|DNS_SERVER = 0x000F
        ret = iphlpapi.GetAdaptersAddresses(0, 0x000F, None, buf, ctypes.byref(size))
        if ret == 111:  # ERROR_BUFFER_OVERFLOW
            buf = ctypes.create_string_buffer(size.value)
            ret = iphlpapi.GetAdaptersAddresses(0, 0x000F, None, buf, ctypes.byref(size))
        if ret != 0:
            return []
        out: list[tuple[str, str, bool, int]] = []
        ptr = ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES_LH))
        while ptr:
            a = ptr.contents
            name = str(a.FriendlyName or "").strip()
            desc = str(a.Description or "").strip()
            is_up = (int(a.OperStatus) == 1)
            out.append((name, desc, is_up, int(a.IfType)))
            ptr = a.Next
        return out
    except Exception:
        return []


def _first_existing(*candidates: str) -> str:
    for raw in candidates:
        if not raw:
            continue
        p = os.path.expandvars(raw)
        if os.path.isfile(p):
            return p
        found = shutil.which(p)
        if found:
            return found
    return ""


def _read_ras_names() -> list[str]:
    """Read Windows built-in VPN connection names directly from rasphone.pbk files."""
    if not IS_WINDOWS:
        return []
    names: list[str] = []
    for base in (os.environ.get("APPDATA", ""), os.environ.get("PROGRAMDATA", "")):
        if not base:
            continue
        pbk = Path(base) / "Microsoft" / "Network" / "Connections" / "Pbk" / "rasphone.pbk"
        if not pbk.is_file():
            continue
        try:
            text = pbk.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in re.finditer(r"^\[([^\r\n\]]+)\]\s*$", text, re.M):
            nm = m.group(1).strip()
            if nm and nm not in names:
                names.append(nm)
    return names


def _tailscale_detail(cli: str, adapter_up: bool) -> tuple[bool, str, str]:
    """Query ``tailscale status --json`` when requested; returns ``(connected, kind, detail)``."""
    try:
        r = subprocess.run(
            [cli, "status", "--json"],
            capture_output=True, text=True, timeout=2.5, creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode == 0 and r.stdout.strip():
            d = json.loads(r.stdout)
            state = str(d.get("BackendState") or "")
            connected = (state == "Running")
            exit_st = d.get("ExitNodeStatus")
            if connected and isinstance(exit_st, dict) and exit_st.get("Online"):
                return True, "tunnel", "Exit node active · Routing internet"
            if connected:
                return True, "mesh", "Mesh active · Local & remote devices"
            return False, "mesh", f"Disconnected ({state or 'Stopped'})"
    except Exception:
        pass
    if adapter_up:
        return True, "mesh", "Mesh active · Local & remote devices"
    return False, "mesh", "Disconnected"


def _cli_status(cli: str, args: list[str], connected_re: str) -> Optional[tuple[bool, str]]:
    try:
        r = subprocess.run(
            [cli, *args],
            capture_output=True, text=True, timeout=2.5, creationflags=CREATE_NO_WINDOW,
        )
        out = " ".join((r.stdout or "").split())
        if out:
            is_on = bool(re.search(connected_re, out, re.I))
            return is_on, out[:64]
    except Exception:
        pass
    return None


def _match_adapter(adapters: list[tuple[str, str, bool, int]], tokens: tuple[str, ...]) -> Optional[tuple[str, str, bool, int]]:
    for ad in adapters:
        hay = f"{ad[0]} {ad[1]}".lower()
        if any(t in hay for t in tokens):
            return ad
    return None


# Cache installed executable paths so 5s background polls don't re-stat Program Files every tick.
_BIN_CACHE: dict[str, str] = {}
_BIN_CACHE_T: float = 0.0
_TS_CACHE: tuple[float, Optional[tuple[bool, str, str]]] = (0.0, None)


def _installed_bins(refresh: bool = False) -> dict[str, str]:
    global _BIN_CACHE, _BIN_CACHE_T
    now = time.monotonic()
    if not refresh and _BIN_CACHE and (now - _BIN_CACHE_T) < 60.0:
        return _BIN_CACHE
    bins = {
        "proton_app": _first_existing(
            r"C:\Program Files\Proton\VPN\ProtonVPN.Launcher.exe",
            r"C:\Program Files (x86)\Proton Technologies\ProtonVPN\ProtonVPN.exe",
            r"C:\Program Files\Proton Technologies\ProtonVPN\ProtonVPN.exe",
        ),
        "tailscale_cli": _first_existing(r"C:\Program Files\Tailscale\tailscale.exe", "tailscale.exe"),
        "tailscale_app": _first_existing(r"C:\Program Files\Tailscale\tailscale-ipn.exe"),
        "mullvad_cli": _first_existing(r"C:\Program Files\Mullvad VPN\resources\mullvad.exe", "mullvad.exe"),
        "mullvad_app": _first_existing(r"C:\Program Files\Mullvad VPN\Mullvad VPN.exe"),
        "warp_cli": _first_existing(r"C:\Program Files\Cloudflare\Cloudflare WARP\warp-cli.exe", "warp-cli.exe"),
        "warp_app": _first_existing(r"C:\Program Files\Cloudflare\Cloudflare WARP\Cloudflare WARP.exe"),
        "nord_cli": _first_existing(r"C:\Program Files\NordVPN\nordvpn.exe", "nordvpn.exe"),
        "mozilla_cli": _first_existing(r"C:\Program Files\Mozilla\Mozilla VPN\mozillavpn.exe", "mozillavpn.exe"),
    }
    _BIN_CACHE = bins
    _BIN_CACHE_T = now
    return bins


def discover_vpns(*, detailed: bool = False) -> VpnSnapshot:
    """Discover installed/active VPNs. ``detailed=False`` stays subprocess-free (~5 ms)."""
    global _TS_CACHE
    now = time.monotonic()
    adapters = list_adapters()
    bins = _installed_bins(refresh=detailed)
    claimed_adapters: set[str] = set()
    entries: list[VpnEntry] = []

    # 1. ProtonVPN
    p_ad = _match_adapter(adapters, ("protonvpn", "proton vpn"))
    if p_ad or bins["proton_app"]:
        if p_ad:
            claimed_adapters.add(p_ad[0].lower())
        is_on = bool(p_ad and p_ad[2])
        desc = (p_ad[1] if p_ad and p_ad[1] else "Proton VPN")
        entries.append(VpnEntry(
            id="protonvpn",
            name="ProtonVPN",
            kind="tunnel",
            connected=is_on,
            detail=f"{desc} · Connected" if is_on else "Disconnected",
            backend="proton",
            app_path=bins["proton_app"],
            adapter_name=p_ad[0] if p_ad else "ProtonVPN",
        ))

    # 2. Mullvad VPN
    m_ad = _match_adapter(adapters, ("mullvad",))
    if m_ad or bins["mullvad_cli"]:
        if m_ad:
            claimed_adapters.add(m_ad[0].lower())
        is_on = bool(m_ad and m_ad[2])
        detail = "Connected" if is_on else "Disconnected"
        if detailed and bins["mullvad_cli"]:
            st = _cli_status(bins["mullvad_cli"], ["status"], r"\bconnected\b")
            if st is not None:
                is_on, detail = st
        entries.append(VpnEntry(
            id="mullvad", name="Mullvad VPN", kind="tunnel", connected=is_on,
            detail=detail, backend="mullvad", app_path=bins["mullvad_app"],
            cli_path=bins["mullvad_cli"], adapter_name=m_ad[0] if m_ad else "",
        ))

    # 3. Cloudflare WARP
    w_ad = _match_adapter(adapters, ("cloudflarewarp", "cloudflare warp"))
    if w_ad or bins["warp_cli"]:
        if w_ad:
            claimed_adapters.add(w_ad[0].lower())
        is_on = bool(w_ad and w_ad[2])
        detail = "Connected" if is_on else "Disconnected"
        if detailed and bins["warp_cli"]:
            st = _cli_status(bins["warp_cli"], ["status"], r"status:\s*connected")
            if st is not None:
                is_on, detail = st
        entries.append(VpnEntry(
            id="warp", name="Cloudflare WARP", kind="tunnel", connected=is_on,
            detail=detail, backend="warp", app_path=bins["warp_app"],
            cli_path=bins["warp_cli"], adapter_name=w_ad[0] if w_ad else "",
        ))

    # 4. NordVPN
    n_ad = _match_adapter(adapters, ("nordlynx", "nordvpn"))
    if n_ad or bins["nord_cli"]:
        if n_ad:
            claimed_adapters.add(n_ad[0].lower())
        is_on = bool(n_ad and n_ad[2])
        entries.append(VpnEntry(
            id="nordvpn", name="NordVPN", kind="tunnel", connected=is_on,
            detail=f"{n_ad[1]} · Connected" if (is_on and n_ad) else "Disconnected",
            backend="nord", app_path=bins["nord_cli"], cli_path=bins["nord_cli"],
            adapter_name=n_ad[0] if n_ad else "",
        ))

    # 5. Mozilla VPN
    mz_ad = _match_adapter(adapters, ("mozillavpn",))
    if mz_ad or bins["mozilla_cli"]:
        if mz_ad:
            claimed_adapters.add(mz_ad[0].lower())
        is_on = bool(mz_ad and mz_ad[2])
        entries.append(VpnEntry(
            id="mozillavpn", name="Mozilla VPN", kind="tunnel", connected=is_on,
            detail="Connected" if is_on else "Disconnected",
            backend="mozilla", app_path=bins["mozilla_cli"], cli_path=bins["mozilla_cli"],
            adapter_name=mz_ad[0] if mz_ad else "",
        ))

    # 6. Windows built-in RAS VPNs (from rasphone.pbk)
    for rname in _read_ras_names():
        r_ad = _match_adapter(adapters, (rname.lower(),))
        if r_ad:
            claimed_adapters.add(r_ad[0].lower())
        is_on = bool(r_ad and r_ad[2])
        entries.append(VpnEntry(
            id=f"ras:{rname.lower()}", name=rname, kind="tunnel", connected=is_on,
            detail="Windows VPN · Connected" if is_on else "Windows VPN · Disconnected",
            backend="ras", adapter_name=r_ad[0] if r_ad else rname,
        ))

    # 7. Tailscale (private mesh unless an Exit Node is routing internet)
    t_ad = _match_adapter(adapters, ("tailscale",))
    if t_ad or bins["tailscale_cli"]:
        if t_ad:
            claimed_adapters.add(t_ad[0].lower())
        ad_up = bool(t_ad and t_ad[2])
        if detailed and bins["tailscale_cli"]:
            t_on, t_kind, t_det = _tailscale_detail(bins["tailscale_cli"], ad_up)
            _TS_CACHE = (now, (t_on, t_kind, t_det))
        elif _TS_CACHE[1] is not None and (now - _TS_CACHE[0]) < 45.0:
            _, t_kind, t_det = _TS_CACHE[1]
            t_on = ad_up
            if not t_on:
                t_kind, t_det = "mesh", "Disconnected"
        else:
            t_on = ad_up
            t_kind = "mesh"
            t_det = "Mesh active · Local & remote devices" if t_on else "Disconnected"
        entries.append(VpnEntry(
            id="tailscale",
            name="Tailscale",
            kind=t_kind,
            connected=t_on,
            detail=t_det,
            backend="tailscale",
            app_path=bins["tailscale_app"],
            cli_path=bins["tailscale_cli"],
            adapter_name=t_ad[0] if t_ad else "Tailscale",
        ))

    # 8. Any other active or installed VPN adapter (WireGuard, OpenVPN, Cisco, etc.)
    for name, desc, is_up, _iftype in adapters:
        low_n = name.lower()
        if not name or low_n in claimed_adapters:
            continue
        hay = f"{low_n} {desc.lower()}"
        if any(tok in hay for tok in _VPN_ADAPTER_TOKENS):
            entries.append(VpnEntry(
                id=f"adapter:{low_n}",
                name=name,
                kind="tunnel",
                connected=is_up,
                detail=f"{desc} · Connected" if is_up else f"{desc} · Off",
                backend="adapter",
                adapter_name=name,
            ))

    # Stable order: internet tunnels first (alphabetical), then private mesh VPNs
    entries.sort(key=lambda e: (0 if e.kind == "tunnel" else 1, e.name.lower()))
    return VpnSnapshot(vpns=tuple(entries), ts=now)


# --------------------------------------------------------------------------- toggling
def _wait_adapter_state(tokens: tuple[str, ...], want_up: bool, timeout_s: float = 8.0) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        ad = _match_adapter(list_adapters(), tokens)
        is_up = bool(ad and ad[2])
        if is_up == want_up:
            return True
        time.sleep(0.35)
    return False


def _toggle_proton_uia(entry: VpnEntry, target_on: bool) -> tuple[bool, str]:
    """Use official ProtonVPN window + standard Windows UI Automation InvokePattern.

    Keeps ProtonVPN's own DNS/Kill Switch teardown completely intact. If signed out or
    no Connect/Disconnect button is found, leaves ProtonVPN visible so the user can click it.
    """
    action_label = "Connect" if target_on else "Disconnect"
    launcher = entry.app_path or _installed_bins().get("proton_app", "")
    # Bring ProtonVPN's single-instance window to surface so UIA can inspect its controls.
    if launcher and os.path.isfile(launcher):
        try:
            subprocess.Popen(
                [launcher],
                creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    patterns = ("^Connect$", "^Quick Connect$", "^Reconnect$") if target_on else ("^Disconnect$", "^Cancel$")
    pat_regex = "|".join(patterns)
    ps = f"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class WinMin {{
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}}
"@
$root = [System.Windows.Automation.AutomationElement]::RootElement
$clicked = $false
$btnName = ""
$hwnd = [IntPtr]::Zero
$deadline = (Get-Date).AddSeconds(6)
while ((Get-Date) -lt $deadline -and -not $clicked) {{
    $procs = Get-Process -Name 'ProtonVPN.Client' -ErrorAction SilentlyContinue
    foreach ($p in $procs) {{
        $cond = New-Object System.Windows.Automation.PropertyCondition(
            [System.Windows.Automation.AutomationElement]::ProcessIdProperty, $p.Id
        )
        $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $cond)
        foreach ($w in $wins) {{
            if ($w.Current.NativeWindowHandle -ne 0) {{
                $hwnd = [IntPtr]$w.Current.NativeWindowHandle
            }}
            $bcond = New-Object System.Windows.Automation.PropertyCondition(
                [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
                [System.Windows.Automation.ControlType]::Button
            )
            $btns = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $bcond)
            foreach ($b in $btns) {{
                $nm = [string]$b.Current.Name
                if ($nm -match '{pat_regex}') {{
                    try {{
                        $inv = $b.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
                        $inv.Invoke()
                        $clicked = $true
                        $btnName = $nm
                        break
                    }} catch {{}}
                }}
            }}
            if ($clicked) {{ break }}
        }}
        if ($clicked) {{ break }}
    }}
    if (-not $clicked) {{ Start-Sleep -Milliseconds 300 }}
}}
if ($clicked) {{
    Start-Sleep -Milliseconds 400
    if ($hwnd -ne [IntPtr]::Zero) {{
        [WinMin]::ShowWindow($hwnd, 6) | Out-Null
    }}
    Write-Output "CLICKED:$btnName"
}} else {{
    Write-Output "NO_BUTTON"
}}
"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=14, creationflags=CREATE_NO_WINDOW,
        )
        out = (r.stdout or "").strip()
    except Exception as exc:
        return False, f"Could not control ProtonVPN: {type(exc).__name__}"

    if "CLICKED:" in out:
        ok = _wait_adapter_state(("protonvpn", "proton vpn"), target_on, timeout_s=10.0)
        if ok:
            return True, "ProtonVPN connected" if target_on else "ProtonVPN disconnected"
        return True, f"Sent {action_label} to ProtonVPN (updating…)"
    return False, f"Opened ProtonVPN — click {action_label} in the app"


def toggle_vpn(entry: VpnEntry, target_on: bool) -> tuple[bool, str]:
    """Turn *entry* on (``target_on=True``) or off (``target_on=False``). Safe for worker threads."""
    global _TS_CACHE
    b = entry.backend
    verb = "Connected" if target_on else "Disconnected"

    if b == "proton":
        return _toggle_proton_uia(entry, target_on)

    if b == "tailscale":
        cli = entry.cli_path or _installed_bins().get("tailscale_cli", "")
        if not cli:
            return False, "tailscale.exe not found"
        cmd = [cli, "up"] if target_on else [cli, "down"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=12, creationflags=CREATE_NO_WINDOW)
            _TS_CACHE = (0.0, None)
            if r.returncode == 0:
                _wait_adapter_state(("tailscale",), target_on, timeout_s=5.0)
                return True, f"Tailscale {verb.lower()}"
            err = (r.stderr or r.stdout or "").strip().splitlines()
            return False, f"Tailscale failed: {err[-1][:90] if err else f'exit {r.returncode}'}"
        except Exception as exc:
            return False, f"Tailscale error: {exc}"

    if b == "mullvad":
        cli = entry.cli_path or _installed_bins().get("mullvad_cli", "")
        if not cli:
            return False, "mullvad.exe not found"
        try:
            r = subprocess.run([cli, "connect" if target_on else "disconnect"],
                               capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                _wait_adapter_state(("mullvad",), target_on, timeout_s=8.0)
                return True, f"Mullvad {verb.lower()}"
            return False, (r.stderr or r.stdout or "Mullvad command failed").strip()[:100]
        except Exception as exc:
            return False, f"Mullvad error: {exc}"

    if b == "warp":
        cli = entry.cli_path or _installed_bins().get("warp_cli", "")
        if not cli:
            return False, "warp-cli.exe not found"
        try:
            r = subprocess.run([cli, "connect" if target_on else "disconnect"],
                               capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                _wait_adapter_state(("cloudflarewarp", "cloudflare warp"), target_on, timeout_s=8.0)
                return True, f"Cloudflare WARP {verb.lower()}"
            return False, (r.stderr or r.stdout or "WARP command failed").strip()[:100]
        except Exception as exc:
            return False, f"WARP error: {exc}"

    if b == "nord":
        cli = entry.cli_path or _installed_bins().get("nord_cli", "")
        if not cli:
            return False, "nordvpn.exe not found"
        try:
            subprocess.Popen([cli, "-c" if target_on else "-d"],
                             creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _wait_adapter_state(("nordlynx", "nordvpn"), target_on, timeout_s=10.0)
            return True, f"NordVPN {verb.lower()}"
        except Exception as exc:
            return False, f"NordVPN error: {exc}"

    if b == "mozilla":
        cli = entry.cli_path or _installed_bins().get("mozilla_cli", "")
        if not cli:
            return False, "mozillavpn.exe not found"
        try:
            r = subprocess.run([cli, "activate" if target_on else "deactivate"],
                               capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                return True, f"Mozilla VPN {verb.lower()}"
            return False, (r.stderr or r.stdout or "Mozilla VPN command failed").strip()[:100]
        except Exception as exc:
            return False, f"Mozilla VPN error: {exc}"

    if b == "ras":
        cmd = ["rasdial", entry.name] if target_on else ["rasdial", entry.name, "/DISCONNECT"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                return True, f"{entry.name} {verb.lower()}"
            msg = (r.stderr or r.stdout or "").strip().splitlines()
            return False, f"{entry.name}: {msg[-1][:90] if msg else f'exit {r.returncode}'}"
        except Exception as exc:
            return False, f"{entry.name} error: {exc}"

    if b == "adapter" and entry.adapter_name:
        cmd_ps = (
            f"Enable-NetAdapter -Name '{entry.adapter_name.replace(chr(39), chr(39)*2)}' -Confirm:$false"
            if target_on else
            f"Disable-NetAdapter -Name '{entry.adapter_name.replace(chr(39), chr(39)*2)}' -Confirm:$false"
        )
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd_ps],
                               capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                return True, f"{entry.name} {'enabled' if target_on else 'disabled'}"
            # Clean UAC elevation fallback for adapters requiring admin
            ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe", f"-NoProfile -Command \"{cmd_ps}\"", None, 0)
            return True, f"Requested Windows permission to {'enable' if target_on else 'disable'} {entry.name}"
        except Exception as exc:
            return False, f"Adapter toggle error: {exc}"

    return False, f"No automatic toggle available for {entry.name}"


def open_vpn_app(entry: VpnEntry) -> tuple[bool, str]:
    """Open the VPN client's desktop window (for server selection / split tunneling)."""
    if entry.app_path and os.path.isfile(entry.app_path):
        try:
            subprocess.Popen(
                [entry.app_path],
                creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return True, f"Opened {entry.name}"
        except OSError as exc:
            return False, f"Could not open {entry.name}: {exc}"
    if entry.backend == "ras" and IS_WINDOWS:
        try:
            os.startfile("ms-settings:network-vpn")  # type: ignore[attr-defined]
            return True, "Opened Windows VPN settings"
        except OSError:
            pass
    return False, f"No desktop app path for {entry.name}"
