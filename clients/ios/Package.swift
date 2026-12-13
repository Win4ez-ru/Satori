// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ScheduleDomain",
    platforms: [.iOS(.v17), .macOS(.v14)],
    products: [.library(name: "ScheduleDomain", targets: ["ScheduleDomain"]),
               .library(name: "MobileDomain", targets: ["MobileDomain"])],
    targets: [
        .target(name: "ScheduleDomain"),
        .target(name: "MobileDomain"),
        .testTarget(name: "MobileDomainTests", dependencies: ["MobileDomain"]),
        .testTarget(name: "ScheduleDomainTests", dependencies: ["ScheduleDomain"], resources: [.copy("Fixtures")])
    ]
)
