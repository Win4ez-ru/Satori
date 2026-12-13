#!/bin/bash
# Runs the actual app XCTest sources against fake gateways in a temporary macOS package.
# No simulator, application launch, account, Calendar grant, Photos picker or native OCR.
set -euo pipefail
umask 077

ios_client_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
ios_check_dir="$(mktemp -d /private/tmp/satori-calendar-coordinator.XXXXXX)"
ios_python="$(command -v python3)"
ios_swift="$(xcrun --find swift)"
mkdir -p "$ios_check_dir/tmp" "$ios_check_dir/module-cache" "$ios_check_dir/spm-cache"
export TMPDIR="$ios_check_dir/tmp/"
export CLANG_MODULE_CACHE_PATH="$ios_check_dir/module-cache"
export SWIFT_MODULECACHE_PATH="$ios_check_dir/module-cache"

"$ios_python" -I - "$ios_client_dir" "$ios_check_dir" <<'PY'
import hashlib
import json
import pathlib
import re
import shutil
import sys

root = pathlib.Path(sys.argv[1]).resolve(strict=True)
scratch = pathlib.Path(sys.argv[2]).resolve(strict=True)
app_names = ["CalendarGateway.swift", "CalendarCoordinator.swift", "ImportJournal.swift", "ScheduleViewModel.swift",
             "PhotoInputModel.swift", "LocalOCR.swift", "PhotoVisionPipeline.swift", "SelectedPhotoTransfer.swift"]
app = [root / "App" / name for name in app_names]
domain = sorted((root / "Sources" / "ScheduleDomain").rglob("*.swift"))
# MobileCompanionTests needs the full app and MobileDomain in the iOS simulator.
tests = [root / "AppTests" / name for name in ("CalendarCoordinatorTests.swift", "SelectedPhotoTransferTests.swift")]
support = [root / "scripts" / "support" / "offscreen-native-guards.m"]
if not domain or not tests:
    raise SystemExit("Missing domain or actual AppTests sources.")

def digest(data):
    return hashlib.sha256(data).hexdigest()

entries = []
for category, files, destination in [("app", app, "Sources/Satori"), ("domain", domain, "Sources/ScheduleDomain"),
                                      ("app_tests", tests, "Tests/SatoriTests"), ("support", support, "Sources/OffscreenGuards")]:
    for source in files:
        if not source.is_file() or source.is_symlink() or root not in source.resolve(strict=True).parents:
            raise SystemExit("Selected input is missing, non-regular or outside the client.")
        data = source.read_bytes()
        if category == "app" and (b"@main" in data or b"import SwiftUI" in data):
            raise SystemExit("UI entry point is outside the offscreen source allowlist.")
        target = scratch / destination / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if target.read_bytes() != data:
            raise SystemExit("Source copy failed byte parity.")
        entries.append({"category": category, "path": str(source.relative_to(root)), "sha256": digest(data),
                        "copied_path": str(target.relative_to(scratch))})

# This is a source/fake-entry audit, not a proof about arbitrary future Swift code.
# Native guards below independently stop the listed sensitive framework entry points.
for source in tests:
    text = source.read_text(encoding="utf-8")
    forbidden = r"\b(?:NativeCalendarGateway|EKEventStore|PHPhotoLibrary|VNRecognizeTextRequest|VNImageRequestHandler|PhotosPicker|URLSession|NSApplication|NSWorkspace|UIApplication|Process|SecItemCopyMatching|SecItemAdd)\b"
    if re.search(forbidden, text) or re.search(r"\bLocalOCR\s*\(", text):
        raise SystemExit("AppTests now contain an unaudited native/account/network entry; review before running.")
    if any(member != "maximumInputBytes" for member in re.findall(r"\bPhotoVisionPipeline\s*\.\s*(\w+)", text)):
        raise SystemExit("AppTests may read the photo byte limit but cannot invoke the native OCR pipeline.")
    for constructor, argument in [("CalendarCoordinator", "gateway"), ("ScheduleViewModel", "calendar"), ("ImportJournal", "fileURL")]:
        for match in re.finditer(r"\b" + constructor + r"\s*\(([^)]*)", text):
            arguments = match.group(1)
            if not re.search(r"\b" + argument + r"\s*:", arguments) or re.search(r"\b" + argument + r"\s*:\s*nil\b", arguments):
                raise SystemExit("AppTests must inject fake gateways/coordinators and temporary journal URLs.")

package = '''// swift-tools-version: 6.0
import PackageDescription
let strict: [SwiftSetting] = [.unsafeFlags(["-strict-concurrency=complete"])]
let package = Package(
    name: "SatoriOffscreenChecks", platforms: [.macOS(.v14)],
    targets: [
        .target(name: "ScheduleDomain", swiftSettings: strict),
        .target(name: "Satori", dependencies: ["ScheduleDomain"], swiftSettings: strict),
        .target(name: "OffscreenGuards", publicHeadersPath: "include", linkerSettings: [
            .linkedFramework("EventKit"), .linkedFramework("Vision"), .linkedFramework("Photos")]),
        .testTarget(name: "SatoriTests", dependencies: ["Satori", "ScheduleDomain", "OffscreenGuards"], swiftSettings: strict)
    ], swiftLanguageModes: [.v5])
'''
(scratch / "Package.swift").write_text(package, encoding="utf-8")
headers = scratch / "Sources/OffscreenGuards/include"
headers.mkdir(parents=True)
(headers / "OffscreenGuards.h").write_text("int satori_offscreen_guard_installed(void);\nunsigned int satori_offscreen_guard_method_count(void);\n", encoding="utf-8")
(scratch / "Tests/SatoriTests/OffscreenRuntimeBoundaryTests.swift").write_text('''import OffscreenGuards
import XCTest
final class OffscreenRuntimeBoundaryTests: XCTestCase {
    func testSensitiveEntryGuardsInstalledBeforeTestExecution() {
        XCTAssertEqual(satori_offscreen_guard_installed(), 1)
        XCTAssertGreaterThanOrEqual(satori_offscreen_guard_method_count(), 5)
    }
}
''', encoding="utf-8")
app_case_count = sum(len(re.findall(r"\bfunc\s+test\w+\s*\(", source.read_text(encoding="utf-8"))) for source in tests)
if app_case_count == 0:
    raise SystemExit("No actual XCTest methods found.")
manifest = {"schema_version": 1, "counts": {"app_sources": len(app), "domain_sources": len(domain),
            "app_test_sources": len(tests), "app_test_methods": app_case_count, "guard_test_methods": 1}, "inputs": entries}
(scratch / "source-manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print("Snapshot inputs: app=%d domain=%d AppTests=%d actual_cases=%d guard_cases=1" % (len(app), len(domain), len(tests), app_case_count))
print("Source manifest SHA256: " + digest((scratch / "source-manifest.json").read_bytes()))
PY

printf 'Offscreen check directory: %s\n' "$ios_check_dir"
"$ios_python" -I - "$ios_swift" "$ios_check_dir" <<'PY'
import json
import os
import pathlib
import signal
import subprocess
import sys

swift, path = sys.argv[1:]
scratch = pathlib.Path(path)
command = [swift, "test", "--package-path", path, "--scratch-path", str(scratch / "build"),
           "--cache-path", str(scratch / "spm-cache"), "--disable-sandbox"]
timed_out = False
with (scratch / "test.log").open("wb") as log:
    process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        exit_code = process.wait(timeout=300)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        exit_code = 124
(scratch / "process-result.json").write_text(json.dumps({"exit_code": exit_code, "timed_out": timed_out}) + "\n", encoding="utf-8")
PY

"$ios_python" -I - "$ios_client_dir" "$ios_check_dir" <<'PY'
import hashlib
import json
import pathlib
import re
import sys

root = pathlib.Path(sys.argv[1])
scratch = pathlib.Path(sys.argv[2])
process_result = json.loads((scratch / "process-result.json").read_text(encoding="utf-8"))
exit_code = process_result["exit_code"]
manifest = json.loads((scratch / "source-manifest.json").read_text(encoding="utf-8"))
parity = all(hashlib.sha256((root / row["path"]).read_bytes()).hexdigest() == row["sha256"]
             and hashlib.sha256((scratch / row["copied_path"]).read_bytes()).hexdigest() == row["sha256"]
             for row in manifest["inputs"])
log = (scratch / "test.log").read_text(encoding="utf-8", errors="replace")
expected = manifest["counts"]["app_test_methods"] + manifest["counts"]["guard_test_methods"]
summary = re.findall(r"Executed (\d+) tests?, with (\d+) failures?", log)
runtime_count = int(summary[-1][0]) if summary else 0
runtime_failures = int(summary[-1][1]) if summary else -1
guard_pass = bool(re.search(r"Test Case [^\n]*testSensitiveEntryGuardsInstalledBeforeTestExecution[^\n]* passed[ (]", log))
blocked = "OFFSCREEN_NATIVE_API_BLOCKED" in log or "OFFSCREEN_GUARD_UNAVAILABLE" in log
passed = exit_code == 0 and parity and runtime_count == expected and runtime_failures == 0 and guard_pass and not blocked
result = {"schema_version": 1, "status": "PASS_SCOPED" if passed else "FAIL", "swift_test_exit": exit_code,
          "timed_out": process_result["timed_out"],
          "source_and_copy_parity": parity, "actual_app_cases": manifest["counts"]["app_test_methods"],
          "guard_cases": 1, "executed_cases": runtime_count, "failures": runtime_failures,
          "native_entry_guards_checked": guard_pass, "native_entry_guard_violation": blocked,
          "limits": "Fake-gateway and temporary-file runtime checks only; no native Calendar/Photos/OCR or device/account acceptance."}
(scratch / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print("%s: actual_app_cases=%d guard_cases=1 executed=%d source_parity=%s" %
      (result["status"], result["actual_app_cases"], runtime_count, str(parity).lower()))
if not passed:
    print("Inspect retained test.log and result.json in the offscreen check directory.")
    raise SystemExit(exit_code or 1)
PY
