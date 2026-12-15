import AppKit
import CoreGraphics
import Foundation

// Master Guide 4-E: Clean geometric metaphor (Dual Timeline Frames + Precision Bridge Bar on Graphite Squircle)
// Zero 3D glossy orbs, zero purple glow, zero sparkles.

func renderIconPNG(size: Int, outputURL: URL) throws {
    let s = CGFloat(size)
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: size,
        pixelsHigh: size,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    )!

    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    guard let ctx = NSGraphicsContext.current?.cgContext else { return }

    ctx.clear(CGRect(x: 0, y: 0, width: s, height: s))

    // macOS Standard App Icon Inset (~10% margin -> 824/1024 active squircle)
    let pad = s * 0.098
    let box = CGRect(x: pad, y: pad, width: s - pad * 2, height: s - pad * 2)
    let radius = box.width * 0.225

    let bgPath = CGPath(roundedRect: box, cornerWidth: radius, cornerHeight: radius, transform: nil)
    ctx.saveGState()
    ctx.addPath(bgPath)
    ctx.clip()

    // Subtle vertical Graphite neutral tone (#1D1E21 top -> #131315 bottom, zero purple/indigo)
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bgColors = [
        CGColor(red: 0x1F / 255.0, green: 0x20 / 255.0, blue: 0x23 / 255.0, alpha: 1.0),
        CGColor(red: 0x13 / 255.0, green: 0x13 / 255.0, blue: 0x15 / 255.0, alpha: 1.0)
    ] as CFArray
    let grad = CGGradient(colorsSpace: colorSpace, colors: bgColors, locations: [0.0, 1.0])!
    ctx.drawLinearGradient(
        grad,
        start: CGPoint(x: s * 0.5, y: box.maxY),
        end: CGPoint(x: s * 0.5, y: box.minY),
        options: []
    )
    ctx.restoreGState()

    // 1px subtle border on squircle
    ctx.addPath(bgPath)
    ctx.setStrokeColor(CGColor(red: 1, green: 1, blue: 1, alpha: 0.14))
    ctx.setLineWidth(max(1.0, s * 0.008))
    ctx.strokePath()

    // Geometric Metaphor: Left Host Frame + Right Remote Frame + Single Accent Bridge Track
    let trackW = box.width * 0.165
    let trackH = box.height * 0.46
    let gap = box.width * 0.13
    let centerY = s * 0.5

    let leftRect = CGRect(
        x: s * 0.5 - gap * 0.5 - trackW,
        y: centerY - trackH * 0.5,
        width: trackW,
        height: trackH
    )
    let rightRect = CGRect(
        x: s * 0.5 + gap * 0.5,
        y: centerY - trackH * 0.5,
        width: trackW,
        height: trackH
    )

    let offWhite = CGColor(red: 0xED / 255.0, green: 0xED / 255.0, blue: 0xED / 255.0, alpha: 1.0)
    let mutedWhite = CGColor(red: 0xED / 255.0, green: 0xED / 255.0, blue: 0xED / 255.0, alpha: 0.42)
    let accentBlue = CGColor(red: 0x0A / 255.0, green: 0x84 / 255.0, blue: 0xFF / 255.0, alpha: 1.0)

    let pillarRadius = trackW * 0.24
    ctx.addPath(CGPath(roundedRect: leftRect, cornerWidth: pillarRadius, cornerHeight: pillarRadius, transform: nil))
    ctx.setFillColor(offWhite)
    ctx.fillPath()

    // Right pillar split into two synchronized timeline clips
    let clipH = (trackH - s * 0.035) * 0.5
    let rightTop = CGRect(x: rightRect.minX, y: centerY + s * 0.0175, width: trackW, height: clipH)
    let rightBottom = CGRect(x: rightRect.minX, y: rightRect.minY, width: trackW, height: clipH)

    ctx.addPath(CGPath(roundedRect: rightTop, cornerWidth: pillarRadius, cornerHeight: pillarRadius, transform: nil))
    ctx.setFillColor(offWhite)
    ctx.fillPath()

    ctx.addPath(CGPath(roundedRect: rightBottom, cornerWidth: pillarRadius, cornerHeight: pillarRadius, transform: nil))
    ctx.setFillColor(mutedWhite)
    ctx.fillPath()

    // Precision Horizontal Bridge Bar (Single Accent)
    let bridgeH = s * 0.055
    let bridgeW = gap + trackW * 0.72
    let bridgeRect = CGRect(
        x: s * 0.5 - bridgeW * 0.5,
        y: centerY - bridgeH * 0.5,
        width: bridgeW,
        height: bridgeH
    )
    ctx.addPath(CGPath(roundedRect: bridgeRect, cornerWidth: bridgeH * 0.5, cornerHeight: bridgeH * 0.5, transform: nil))
    ctx.setFillColor(accentBlue)
    ctx.fillPath()

    NSGraphicsContext.restoreGraphicsState()

    if let png = rep.representation(using: .png, properties: [:]) {
        try png.write(to: outputURL)
    }
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    fputs("Usage: swift generate_icon.swift <iconset_dir>\n", stderr)
    exit(1)
}

let iconsetDir = URL(fileURLWithPath: args[1])
try FileManager.default.createDirectory(at: iconsetDir, withIntermediateDirectories: true)

let specs: [(String, Int)] = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024)
]

for (fname, px) in specs {
    try renderIconPNG(size: px, outputURL: iconsetDir.appendingPathComponent(fname))
}
