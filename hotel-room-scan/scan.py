#!/usr/bin/env python3
"""
Hotel Room Scan: controllo SOLO IN LETTURA di Wi-Fi e Bluetooth per trovare
telecamere o localizzatori sospetti in una camera d'albergo.

Cosa fa:
  1. Wi-Fi: elenca le reti vicine e segnala nomi (SSID) tipici di telecamere
     che creano un proprio hotspot.
  2. Rete locale: legge la tabella ARP del sistema (i dispositivi già visti
     sulla rete a cui sei collegato) e ne ricava il produttore dal MAC
     (database IEEE OUI), segnalando i produttori di telecamere / IoT.
  3. Bluetooth LE: ascolta gli annunci (advertising) per qualche secondo e
     segnala AirTag/Find My separati dal proprietario, Tile, Samsung SmartTag
     e dispositivi con nomi da telecamera.

Cosa NON fa (di proposito):
  - non apre flussi video, pagine web o RTSP dei dispositivi;
  - non si collega a nessun dispositivo, non prova password;
  - di default non invia nulla sulla rete: la scansione delle porte
    (--ports) e il ping (--sweep) sono opzionali e vanno chiesti esplicitamente.

Uso:
  python3 scan.py                 # scansione passiva completa
  python3 scan.py --ble-seconds 20
  python3 scan.py --sweep         # popola l'ARP con un ping della sottorete
  python3 scan.py --ports         # verifica solo SE sono aperte porte tipiche
                                  # di telecamere (connessione TCP, nessun video)

Il Bluetooth richiede: pip install bleak
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import io
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SYSTEM = platform.system()  # "Darwin", "Linux", "Windows"
HERE = Path(__file__).resolve().parent
CACHE_DIR = Path.home() / ".cache" / "hotel-room-scan"
OUI_URL = "https://standards-oui.ieee.org/oui/oui.csv"

# Produttori di telecamere IP / moduli IoT usati spesso nelle micro-camere.
# Il confronto è su sottostringa, senza distinzione maiuscole/minuscole,
# sul nome del produttore registrato all'IEEE.
CAMERA_VENDORS = [
    "hikvision", "dahua", "uniview", "reolink", "amcrest",
    "foscam", "ezviz", "imou", "wyze", "arlo technologies",
    "axis communications", "hanwha", "vivotek", "geovision", "mobotix",
    "tuya", "hangzhou tuya", "espressif", "xiaomi", "yi technology",
    "shenzhen bilian", "shenzhen ogemray", "realtek", "ingenic", "anyka",
    "fn-link", "beken", "bouffalo", "eufy", "anker", "ring llc", "blink",
    "nest labs", "google nest", "tp-link", "lorex", "swann", "annke",
    "sricam", "vstarcam", "goke", "sigmastar",
]
# Alcuni (tp-link, realtek, xiaomi, google) fanno anche router e telefoni:
# vengono marcati come "da verificare", non come certezza.
GENERIC_VENDORS = {"tp-link", "realtek", "xiaomi", "anker", "google nest"}

# SSID di telecamere economiche in modalità hotspot (AP mode).
CAMERA_SSID_PATTERNS = [
    r"^ipc", r"ipcam", r"hdwificam", r"^jxl", r"^v380", r"^mv\d", r"^cam[-_ 0-9]",
    r"camera", r"^tapo_cam", r"^ezviz", r"^imou", r"^yi[-_]", r"^wyze",
    r"^lookcam", r"^hd-?cam", r"^a9[-_]", r"^wificam", r"^p2p", r"^icsee",
    r"^xmeye", r"^cloudcam", r"^sricam", r"^vstarcam", r"^dvr", r"^nvr",
    r"spycam", r"^mini[-_ ]?cam", r"^ap[-_]?[0-9a-f]{6}$",
]
CAMERA_NAME_PATTERNS = CAMERA_SSID_PATTERNS + [r"\bcam\b"]

# Porte tipiche di telecamere / DVR (usate solo con --ports).
CAMERA_PORTS = {
    554: "RTSP",
    8554: "RTSP alt",
    1935: "RTMP",
    8000: "Hikvision SDK",
    37777: "Dahua",
    34567: "XMEye/NetSurveillance",
    5000: "Synology/varie",
    8899: "ONVIF (varie)",
    9000: "Reolink",
}

# Bluetooth LE
APPLE_COMPANY_ID = 0x004C
SAMSUNG_COMPANY_ID = 0x0075
TRACKER_SERVICE_UUIDS = {
    "0000feed-0000-1000-8000-00805f9b34fb": "Tile",
    "0000feec-0000-1000-8000-00805f9b34fb": "Tile",
    "0000fd84-0000-1000-8000-00805f9b34fb": "Tile",
    "0000fd5a-0000-1000-8000-00805f9b34fb": "Samsung SmartTag",
    "0000fd44-0000-1000-8000-00805f9b34fb": "Find My Device (Google)",
}


# --------------------------------------------------------------------------- util

def run(cmd: list[str], timeout: int = 30) -> str:
    """Esegue un comando di sola lettura e restituisce stdout ("" se fallisce)."""
    if not shutil.which(cmd[0]):
        return ""
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, errors="replace"
        )
        return out.stdout
    except (subprocess.SubprocessError, OSError):
        return ""


def matches_any(text: str, patterns: list[str]) -> str | None:
    t = (text or "").strip().lower()
    for p in patterns:
        if re.search(p, t):
            return p
    return None


def norm_mac(mac: str) -> str | None:
    parts = re.split(r"[:\-]", mac.strip().lower())
    if len(parts) != 6:
        return None
    try:
        return ":".join(f"{int(p, 16):02x}" for p in parts)
    except ValueError:
        return None


def is_random_mac(mac: str) -> bool:
    """Bit 'locally administered': MAC casuale/privato, il produttore non è ricavabile."""
    return bool(int(mac.split(":")[0], 16) & 0x02)


# --------------------------------------------------------------------------- OUI

def load_oui(offline: bool) -> dict[str, str]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / "oui.csv"
    if not path.exists() and not offline:
        try:
            print("  Scarico il database produttori IEEE (una tantum)...")
            req = urllib.request.Request(OUI_URL, headers={"User-Agent": "hotel-room-scan"})
            with urllib.request.urlopen(req, timeout=60) as r:
                path.write_bytes(r.read())
        except Exception as e:  # noqa: BLE001
            print(f"  ! Impossibile scaricare il database OUI ({e}); produttori non risolti.")
            return {}
    if not path.exists():
        return {}
    table: dict[str, str] = {}
    with path.open(encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            a = (row.get("Assignment") or "").lower()
            if len(a) == 6:
                table[a] = row.get("Organization Name", "").strip()
    return table


def vendor_for(mac: str, oui: dict[str, str]) -> str:
    return oui.get(mac.replace(":", "")[:6], "")


def camera_vendor(vendor: str) -> str | None:
    v = vendor.lower()
    for name in CAMERA_VENDORS:
        if name in v:
            return name
    return None


# --------------------------------------------------------------------------- Wi-Fi

def wifi_networks() -> list[dict]:
    nets: list[dict] = []
    if SYSTEM == "Linux":
        out = run(["nmcli", "-t", "-f", "SSID,BSSID,SIGNAL,SECURITY", "dev", "wifi", "list"])
        for line in out.splitlines():
            # nmcli -t usa ':' come separatore ed escapa i ':' del BSSID con '\:'
            fields = re.split(r"(?<!\\):", line)
            if len(fields) >= 3:
                nets.append({
                    "ssid": fields[0].replace("\\:", ":"),
                    "bssid": fields[1].replace("\\:", ":").lower(),
                    "signal": fields[2],
                    "security": fields[3] if len(fields) > 3 else "",
                })
    elif SYSTEM == "Darwin":
        out = run(["system_profiler", "SPAirPortDataType", "-json"], timeout=60)
        try:
            data = json.loads(out) if out else {}
            for iface in data.get("SPAirPortDataType", [{}])[0].get(
                "spairport_airport_interfaces", []
            ):
                for key in ("spairport_airport_other_local_wireless_networks",
                            "spairport_current_network_information"):
                    val = iface.get(key)
                    items = val if isinstance(val, list) else ([val] if val else [])
                    for n in items:
                        nets.append({
                            "ssid": n.get("_name", ""),
                            "bssid": "",  # macOS nasconde il BSSID senza permessi di Localizzazione
                            "signal": n.get("spairport_signal_noise", ""),
                            "security": n.get("spairport_security_mode", ""),
                        })
        except (json.JSONDecodeError, IndexError, AttributeError):
            pass
    elif SYSTEM == "Windows":
        out = run(["netsh", "wlan", "show", "networks", "mode=bssid"])
        ssid = ""
        for line in out.splitlines():
            line = line.strip()
            m = re.match(r"^SSID \d+\s*:\s*(.*)$", line)
            if m:
                ssid = m.group(1)
                continue
            m = re.match(r"^BSSID \d+\s*:\s*(.*)$", line)
            if m:
                nets.append({"ssid": ssid, "bssid": m.group(1).lower(), "signal": "", "security": ""})
            m = re.match(r"^(Signal|Segnale)\s*:\s*(.*)$", line)
            if m and nets:
                nets[-1]["signal"] = m.group(2)
    return nets


# --------------------------------------------------------------------------- LAN

def arp_table() -> list[dict]:
    entries: list[dict] = []
    if SYSTEM == "Linux" and shutil.which("ip"):
        for line in run(["ip", "neigh"]).splitlines():
            m = re.match(r"^(\S+) .*lladdr (\S+)", line)
            if m and "FAILED" not in line:
                entries.append({"ip": m.group(1), "mac": m.group(2)})
    else:
        for line in run(["arp", "-a"]).splitlines():
            ip = re.search(r"(\d+\.\d+\.\d+\.\d+)", line)
            mac = re.search(r"([0-9a-fA-F]{1,2}([:\-][0-9a-fA-F]{1,2}){5})", line)
            if ip and mac:
                entries.append({"ip": ip.group(1), "mac": mac.group(1)})
    seen, result = set(), []
    for e in entries:
        mac = norm_mac(e["mac"])
        if not mac or mac in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00") or mac.startswith("01:00:5e"):
            continue
        if (e["ip"], mac) in seen:
            continue
        seen.add((e["ip"], mac))
        result.append({"ip": e["ip"], "mac": mac})
    return result


def local_network() -> ipaddress.IPv4Network | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 80))  # nessun pacchetto inviato (UDP connect)
        ip = s.getsockname()[0]
        s.close()
        return ipaddress.ip_network(f"{ip}/24", strict=False)
    except OSError:
        return None


def ping_sweep(net: ipaddress.IPv4Network) -> None:
    flag = ["-n", "1", "-w", "500"] if SYSTEM == "Windows" else ["-c", "1", "-W", "1"]
    hosts = list(net.hosts())
    print(f"  Ping di {len(hosts)} indirizzi in {net} per popolare la tabella ARP...")
    with ThreadPoolExecutor(64) as ex:
        list(ex.map(lambda h: run(["ping", *flag, str(h)], timeout=3), hosts))


def open_camera_ports(ip: str) -> list[str]:
    found = []
    for port, label in CAMERA_PORTS.items():
        try:
            with socket.create_connection((ip, port), timeout=0.6):
                found.append(f"{port}/{label}")  # chiusa subito: nessun dato letto
        except OSError:
            pass
    return found


# --------------------------------------------------------------------------- BLE

async def ble_scan(seconds: int) -> list[dict] | None:
    try:
        from bleak import BleakScanner
    except ImportError:
        return None
    seen: dict[str, dict] = {}

    def cb(device, adv):
        seen[device.address] = {
            "address": device.address,
            "name": adv.local_name or device.name or "",
            "rssi": adv.rssi,
            "manufacturer_data": {k: v.hex() for k, v in (adv.manufacturer_data or {}).items()},
            "service_uuids": [u.lower() for u in (adv.service_uuids or [])],
            "service_data": [u.lower() for u in (adv.service_data or {})],
        }

    async with BleakScanner(detection_callback=cb):
        await asyncio.sleep(seconds)
    return list(seen.values())


def classify_ble(d: dict) -> str | None:
    apple = d["manufacturer_data"].get(APPLE_COMPANY_ID)
    if apple:
        b = bytes.fromhex(apple)
        # Tipo 0x12 = Offline Finding (rete Dov'è). Lunghezza 0x19 (25) = dispositivo
        # separato dal proprietario da tempo: tipico AirTag "lasciato" in giro.
        if len(b) >= 2 and b[0] == 0x12:
            if b[1] == 0x19:
                return "Dov'è/AirTag SEPARATO dal proprietario"
            return "Dispositivo rete Dov'è (può essere tuo: iPhone, AirPods...)"
    for u in d["service_uuids"] + d["service_data"]:
        if u in TRACKER_SERVICE_UUIDS:
            return TRACKER_SERVICE_UUIDS[u]
    if SAMSUNG_COMPANY_ID in d["manufacturer_data"] and "smarttag" in d["name"].lower():
        return "Samsung SmartTag"
    if matches_any(d["name"], CAMERA_NAME_PATTERNS):
        return "Nome da telecamera"
    if re.search(r"tile|airtag|smarttag|chipolo|tracker|tag\b", d["name"].lower()):
        return "Nome da localizzatore"
    return None


# --------------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="Scansione in sola lettura per telecamere/localizzatori.")
    ap.add_argument("--ble-seconds", type=int, default=12, help="durata ascolto Bluetooth (default 12)")
    ap.add_argument("--sweep", action="store_true", help="ping della sottorete /24 prima di leggere l'ARP")
    ap.add_argument("--ports", action="store_true", help="verifica porte tipiche di telecamere (TCP connect, nessun video)")
    ap.add_argument("--offline", action="store_true", help="non scaricare il database produttori")
    ap.add_argument("--out", default=str(HERE / "reports"), help="cartella dei report")
    args = ap.parse_args()

    ts = dt.datetime.now()
    alerts: list[str] = []
    notes: list[str] = []
    report = io.StringIO()

    def say(s: str = "") -> None:
        print(s)
        report.write(s + "\n")

    say(f"# Hotel Room Scan, {ts:%Y-%m-%d %H:%M}")
    say(f"Sistema: {SYSTEM} {platform.release()}  |  modalità: sola lettura"
        + ("  +sweep" if args.sweep else "") + ("  +ports" if args.ports else ""))
    say()

    oui = load_oui(args.offline)

    # 1. Reti Wi-Fi vicine
    say("## 1. Reti Wi-Fi vicine")
    nets = wifi_networks()
    if not nets:
        say("  (nessuna rete letta: Wi-Fi spento, permessi mancanti o comando non disponibile)")
        if SYSTEM == "Darwin":
            notes.append("macOS: concedi la Localizzazione al Terminale per vedere tutte le reti.")
    for n in sorted(nets, key=lambda x: x["ssid"]):
        hit = matches_any(n["ssid"], CAMERA_SSID_PATTERNS)
        vend = vendor_for(n["bssid"], oui) if n["bssid"] else ""
        cv = camera_vendor(vend) if vend else None
        flag = "⚠️ " if (hit or cv) else "   "
        ssid = n["ssid"] or "<nascosta>"
        say(f"  {flag}{ssid:<32} {n['bssid']:<17} {n['signal']:<8} {vend}")
        if hit:
            alerts.append(f"Wi-Fi '{ssid}': nome tipico di telecamera in modalità hotspot (segnale {n['signal']}).")
        elif cv and cv not in GENERIC_VENDORS:
            alerts.append(f"Wi-Fi '{ssid}' trasmesso da un chip {vend}: tipico di telecamere/IoT.")
    say()

    # 2. Dispositivi sulla rete locale
    say("## 2. Dispositivi sulla rete a cui sei collegato (tabella ARP)")
    net = local_network()
    say(f"  Sottorete stimata: {net or 'sconosciuta'}")
    if args.sweep and net:
        ping_sweep(net)
    hosts = arp_table()
    if not hosts:
        say("  (tabella ARP vuota: prova --sweep)")
    for h in hosts:
        vend = vendor_for(h["mac"], oui)
        if not vend and is_random_mac(h["mac"]):
            vend = "(MAC casuale/privato: probabilmente un telefono o PC)"
        cv = camera_vendor(vend)
        ports = open_camera_ports(h["ip"]) if args.ports else []
        flag = "⚠️ " if (cv or ports) else "   "
        say(f"  {flag}{h['ip']:<15} {h['mac']}  {vend}" + (f"  porte: {', '.join(ports)}" if ports else ""))
        if cv:
            level = "da verificare (produttore generico)" if cv in GENERIC_VENDORS else "SOSPETTO"
            alerts.append(f"LAN {h['ip']} ({h['mac']}): produttore '{vend}', {level}.")
        if ports:
            alerts.append(f"LAN {h['ip']}: porte da telecamera aperte {ports}.")
    if hosts and len(hosts) <= 2:
        notes.append("Pochi dispositivi visibili: le reti d'albergo spesso isolano i client, "
                     "quindi una telecamera sulla stessa rete potrebbe non comparire.")
    say()

    # 3. Bluetooth
    say(f"## 3. Bluetooth LE (ascolto {args.ble_seconds}s)")
    try:
        devices = asyncio.run(ble_scan(args.ble_seconds))
    except Exception as e:  # noqa: BLE001
        devices = []
        say(f"  ! Bluetooth non disponibile: {e}")
    if devices is None:
        say("  ! Modulo 'bleak' non installato: pip install bleak")
        devices = []
    for d in sorted(devices, key=lambda x: -(x["rssi"] or -999)):
        kind = classify_ble(d)
        flag = "⚠️ " if kind else "   "
        say(f"  {flag}{d['address']:<38} {str(d['rssi']):>5} dBm  {d['name'] or '-':<24} {kind or ''}")
        if kind:
            vicino = " MOLTO VICINO" if (d["rssi"] or -999) > -60 else ""
            alerts.append(f"BLE {d['address']} '{d['name']}': {kind} (RSSI {d['rssi']}){vicino}.")
    say(f"  Totale dispositivi BLE: {len(devices)}")
    say()

    # Esito
    say("## Esito")
    if alerts:
        for a in alerts:
            say(f"  ⚠️  {a}")
    else:
        missing = [name for name, ok in (("Wi-Fi", nets), ("rete locale", hosts),
                                         ("Bluetooth", devices)) if not ok]
        if missing:
            say(f"  ❔ Nessun segnale sospetto, ma scansione INCOMPLETA: nessun dato da {', '.join(missing)}.")
        else:
            say("  ✅ Nessun segnale sospetto trovato via Wi-Fi o Bluetooth.")
    for n in notes:
        say(f"  ℹ️  {n}")
    say("  ℹ️  Molte micro-camere registrano su scheda SD senza rete: questa scansione non le vede.")
    say("     Controlla anche a vista: rilevatori di fumo, sveglie, caricatori USB, prese, quadri,")
    say("     puntando la torcia del telefono a stanza buia per cercare il riflesso di un obiettivo.")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"scan-{ts:%Y%m%d-%H%M%S}.md"
    path.write_text(report.getvalue(), encoding="utf-8")
    print(f"\nReport salvato in {path}")
    return 1 if alerts else 0


if __name__ == "__main__":
    sys.exit(main())
