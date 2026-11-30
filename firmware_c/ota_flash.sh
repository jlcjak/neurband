#!/usr/bin/env bash
# Build firmware_c (if --no-build is not passed) and flash it over Bluetooth (MCUmgr SMP).
# Usage:
#   ./firmware_c/ota_flash.sh                     # build + upload to 'neurband' + swap + reboot
#   ./firmware_c/ota_flash.sh --no-build          # upload already-built zephyr.signed.bin
#   ./firmware_c/ota_flash.sh --ble D0:99:...     # specify BLE address directly
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VENV="${ZEPHYR_VENV:-$HOME/zephyr-work/.venv}"
ZEPHYR_WS="${ZEPHYR_WS:-$HOME/zephyr-work/zp}"
BUILD_DIR="$REPO_ROOT/firmware_c/build"
BIN="$BUILD_DIR/firmware_c/zephyr/zephyr.signed.bin"
SMPMGR="$VENV/bin/smpmgr"
PY="$VENV/bin/python3"

DO_BUILD=1
BLE_ADDR=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-build) DO_BUILD=0; shift ;;
    --ble) BLE_ADDR="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ $DO_BUILD -eq 1 ]]; then
  echo "==> Building firmware_c (sysbuild + MCUboot signed image)..."
  (cd "$ZEPHYR_WS" && source "$VENV/bin/activate" && \
    west build --sysbuild -b nrf52dk/nrf52832 -d "$BUILD_DIR" "$REPO_ROOT/firmware_c")
fi

if [[ -z "$BLE_ADDR" ]]; then
  echo "==> Scanning for 'neurband' over Bluetooth..."
  BLE_ADDR="$("$PY" - <<'EOF'
import asyncio
from bleak import BleakScanner
async def find():
    devs = await BleakScanner.discover(timeout=6.0, return_adv=True)
    for addr, (d, adv) in devs.items():
        name = adv.local_name or d.name or ""
        if name == "neurband" or any("4e420c00" in u.lower() for u in (adv.service_uuids or [])):
            print(addr)
            return
asyncio.run(find())
EOF
)"
  if [[ -z "$BLE_ADDR" ]]; then
    echo "ERROR: 'neurband' not found in BLE scan. Make sure it is powered on and advertising." >&2
    exit 1
  fi
fi
echo "==> Target: $BLE_ADDR"

# Compute SHA-256 image hash from the MCUboot TLV in zephyr.signed.bin (or read slot 1 after upload)
echo "==> Uploading $BIN over BLE..."
"$SMPMGR" --ble "$BLE_ADDR" --timeout 10 image upload "$BIN"

echo "==> Marking slot 1 for test swap..."
SLOT1_HASH="$("$SMPMGR" --ble "$BLE_ADDR" --timeout 10 image state-read | "$PY" -c '
import re, sys
txt = sys.stdin.read()
m = re.search(r"slot=1.*?HashBytes\(\s*\x27([0-9A-Fa-f]+)\x27", txt, re.S)
if not m:
    sys.exit("Could not find slot 1 hash in image state-read output:\n" + txt)
print(m.group(1))
')"
echo "    slot 1 hash: $SLOT1_HASH"
"$SMPMGR" --ble "$BLE_ADDR" --timeout 10 image state-write "$SLOT1_HASH"

echo "==> Rebooting into MCUboot to swap and boot new image..."
"$SMPMGR" --ble "$BLE_ADDR" --timeout 10 os reset

echo "==> Waiting 8 s for MCUboot swap + BLE startup..."
sleep 8
"$SMPMGR" --ble "$BLE_ADDR" --timeout 10 image state-read
echo "==> BLE OTA complete!"
