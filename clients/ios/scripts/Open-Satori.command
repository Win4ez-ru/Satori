#!/bin/bash
set -eu
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
mode="${1:-free}"
derived="$root/var/ios-simulator"
case "$mode" in
    build) derived="${2:-$derived}" ;;
    free|conflict|duration|unavailable|server|live-free|live-conflict|live-duration|live-unavailable) ;;
    *) echo "Режимы: build, free, conflict, duration, unavailable, server, live-free, live-conflict, live-duration, live-unavailable"; exit 1 ;;
esac
xcodebuild -project "$root/clients/ios/Satori.xcodeproj" -scheme Satori \
    -configuration Debug -destination 'generic/platform=iOS Simulator' \
    -derivedDataPath "$derived" -quiet build
bundle="$derived/Build/Products/Debug-iphonesimulator/Satori.app"
codesign --verify --strict "$bundle"
if [[ "$mode" == build ]]; then
    printf '%s\n' "$bundle"
    exit 0
fi
app_id=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$bundle/Info.plist")
selection=$(xcrun simctl list devices available -j | python3 -c '
import sys,json
rows=[(r,d) for r,ds in json.load(sys.stdin)["devices"].items() if ".iOS-" in r for d in ds if "iPhone" in d.get("deviceTypeIdentifier","")]
if not rows: sys.exit("В Xcode нужен доступный симулятор iPhone.")
existing=[d for _,d in rows if d["name"]=="Satori calendar QA"]
if existing:
    print(existing[0]["udid"])
else:
    runtime, reference=max(rows, key=lambda item: (tuple(int(n) for n in item[0].split(".iOS-")[1].split("-")), item[1]["deviceTypeIdentifier"].endswith(".iPhone-17-Pro")))
    print(reference["deviceTypeIdentifier"], runtime)')
read -r device runtime <<< "$selection"
if [[ -n "$runtime" ]]; then
    device=$(xcrun simctl create "Satori calendar QA" "$device" "$runtime")
fi
xcrun simctl bootstatus "$device" -b
(
    staging=$(mktemp -d "${TMPDIR:-/tmp}/satori-simulator.XXXXXXXX")
    trap 'rm -rf -- "$staging"' EXIT
    # Documents can acquire Finder metadata during cloud sync. Stage the signed bytes locally.
    ditto --norsrc --noextattr --noqtn "$bundle" "$staging/Satori.app"
    codesign --verify --strict "$staging/Satori.app"
    xcrun simctl install "$device" "$staging/Satori.app"
)
if [[ -d "$(xcode-select -p)/Applications/Simulator.app" ]]; then
    open -a "$(xcode-select -p)/Applications/Simulator.app" --args -CurrentDeviceUDID "$device"
elif [[ -d "$(xcode-select -p)/../Applications/DeviceHub.app" ]]; then
    open -a "$(xcode-select -p)/../Applications/DeviceHub.app"
fi
if [[ "$mode" == live-* ]]; then
    cd "$root"
    export PYTHONPATH="$root/src:$root:$root/deployment/source-trial"
    export UV_PROJECT_ENVIRONMENT="$root/var/ios-simulator-runtime"
    shift
    exec uv run --frozen --python 3.12 --all-groups --with cryptography==46.0.3 python "$root/deployment/source-trial/simulator_demo.py" "${mode#live-}" "$device" --bundle-id "$app_id" "$@"
fi
if [[ "$mode" == server ]]; then
    exec xcrun simctl launch --terminate-running-process "$device" "$app_id" --paired-server
fi
exec xcrun simctl launch --terminate-running-process "$device" "$app_id" --meeting-replay -demoMeetingState "$mode" -AppleLanguages '(ru)' -AppleLocale ru_RU
