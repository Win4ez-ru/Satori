#!/bin/bash
set -euo pipefail

ios_client_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
ios_check_dir="${1:-$(mktemp -d /private/tmp/satori-photo-model.XXXXXX)}"
mkdir -p "$ios_check_dir"

xcrun swiftc -swift-version 6 -parse-as-library -emit-library -emit-module \
  -module-name ScheduleDomain -module-cache-path "$ios_check_dir/module-cache" \
  "$ios_client_dir"/Sources/ScheduleDomain/*.swift \
  -emit-module-path "$ios_check_dir/ScheduleDomain.swiftmodule" \
  -o "$ios_check_dir/libScheduleDomain.dylib"
xcrun swiftc -swift-version 6 -strict-concurrency=complete -parse-as-library \
  -I "$ios_check_dir" -L "$ios_check_dir" -lScheduleDomain \
  -Xlinker -rpath -Xlinker "$ios_check_dir" \
  -module-cache-path "$ios_check_dir/module-cache" \
  "$ios_client_dir/App/PhotoVisionPipeline.swift" \
  "$ios_client_dir/App/LocalOCR.swift" \
  "$ios_client_dir/App/PhotoInputModel.swift" \
  "$ios_client_dir/Tests/PhotoModelChecks/main.swift" \
  -o "$ios_check_dir/photo-model-check"
"$ios_check_dir/photo-model-check" | tee "$ios_check_dir/result.json"
