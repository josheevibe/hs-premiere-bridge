import AppKit
import SwiftUI

// MARK: - MASTER.md Quantitative Design Tokens (Graphite Neutral Ramp & 4pt Grid)

struct GraphiteTheme {
    let scheme: ColorScheme

    var isDark: Bool { scheme == .dark }

    // Surfaces
    var canvas: Color {
        isDark ? Color(red: 0x14 / 255.0, green: 0x14 / 255.0, blue: 0x15 / 255.0)
               : Color(red: 0xFA / 255.0, green: 0xFA / 255.0, blue: 0xFA / 255.0)
    }

    var card: Color {
        isDark ? Color(red: 0x19 / 255.0, green: 0x19 / 255.0, blue: 0x1B / 255.0)
               : Color.white
    }

    var raised: Color {
        isDark ? Color(red: 0x23 / 255.0, green: 0x23 / 255.0, blue: 0x25 / 255.0)
               : Color(red: 0xF4 / 255.0, green: 0xF4 / 255.0, blue: 0xF5 / 255.0)
    }

    var raisedHover: Color {
        isDark ? Color(red: 0x2B / 255.0, green: 0x2B / 255.0, blue: 0x2E / 255.0)
               : Color(red: 0xEB / 255.0, green: 0xEB / 255.0, blue: 0xED / 255.0)
    }

    // 8% Hairline of Primary Text
    var hairline: Color {
        isDark ? Color(red: 0xED / 255.0, green: 0xED / 255.0, blue: 0xED / 255.0).opacity(0.08)
               : Color(red: 0x17 / 255.0, green: 0x17 / 255.0, blue: 0x17 / 255.0).opacity(0.08)
    }

    var insetHighlight: Color {
        isDark ? Color.white.opacity(0.08) : Color.white.opacity(0.6)
    }

    // Typography Colors (WCAG >= 4.5:1 verified on both Canvas & Card)
    var primaryText: Color {
        isDark ? Color(red: 0xED / 255.0, green: 0xED / 255.0, blue: 0xED / 255.0)
               : Color(red: 0x17 / 255.0, green: 0x17 / 255.0, blue: 0x17 / 255.0)
    }

    var secondaryText: Color {
        isDark ? Color(red: 0xA1 / 255.0, green: 0xA1 / 255.0, blue: 0xA6 / 255.0)
               : Color(red: 0x52 / 255.0, green: 0x52 / 255.0, blue: 0x52 / 255.0)
    }

    var mutedText: Color {
        isDark ? Color(red: 0x94 / 255.0, green: 0x94 / 255.0, blue: 0x9C / 255.0)
               : Color(red: 0x6E / 255.0, green: 0x6E / 255.0, blue: 0x73 / 255.0)
    }

    // Primary CTA (Off-white on Dark, Deep Charcoal on Light — Calm & Intentional)
    var primaryCtaBg: Color {
        isDark ? Color(red: 0xED / 255.0, green: 0xED / 255.0, blue: 0xED / 255.0)
               : Color(red: 0x17 / 255.0, green: 0x17 / 255.0, blue: 0x17 / 255.0)
    }

    var primaryCtaFg: Color {
        isDark ? Color(red: 0x14 / 255.0, green: 0x14 / 255.0, blue: 0x15 / 255.0)
               : Color(red: 0xFA / 255.0, green: 0xFA / 255.0, blue: 0xFA / 255.0)
    }

    // Single Accent & Desaturated Semantics
    var accent: Color {
        Color(red: 0x0A / 255.0, green: 0x84 / 255.0, blue: 0xFF / 255.0)
    }

    var positive: Color {
        isDark ? Color(red: 0x4C / 255.0, green: 0xC3 / 255.0, blue: 0x8A / 255.0)
               : Color(red: 0x16 / 255.0, green: 0xA3 / 255.0, blue: 0x4A / 255.0)
    }

    var danger: Color {
        isDark ? Color(red: 0xE5 / 255.0, green: 0x48 / 255.0, blue: 0x4D / 255.0)
               : Color(red: 0xDC / 255.0, green: 0x26 / 255.0, blue: 0x26 / 255.0)
    }
}

// MARK: - Native AppKit Sidebar Vibrancy Material

struct SidebarVibrancyBackground: NSViewRepresentable {
    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = .sidebar
        view.blendingMode = .behindWindow
        view.state = .followsWindowActiveState
        return view
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {}
}

// MARK: - Window Configurator (Traffic Light Alignment & Min Size)

struct WindowAccessor: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        DispatchQueue.main.async {
            if let window = view.window {
                window.titleVisibility = .hidden
                window.titlebarAppearsTransparent = true
                window.styleMask.insert(.fullSizeContentView)
                window.isMovableByWindowBackground = false
                window.minSize = NSSize(width: 820, height: 560)
            }
        }
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {}
}

// MARK: - Custom Buttons (No Decorative Shadows, 4pt Grid, 8pt Radius inside 16pt Card)

struct PrimaryActionButtonStyle: ButtonStyle {
    let theme: GraphiteTheme
    @Environment(\.isEnabled) private var isEnabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 13, weight: .semibold))
            .foregroundColor(theme.primaryCtaFg)
            .padding(.horizontal, 16)
            .frame(height: 32)
            .frame(maxWidth: .infinity)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(theme.primaryCtaBg.opacity(configuration.isPressed ? 0.85 : 1.0))
            )
            .opacity(isEnabled ? 1.0 : 0.38)
            .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: configuration.isPressed)
    }
}

struct SecondaryActionButtonStyle: ButtonStyle {
    let theme: GraphiteTheme
    var fixedWidth: Bool = false
    var isActiveToggle: Bool = false
    @Environment(\.isEnabled) private var isEnabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12, weight: .medium))
            .foregroundColor(isActiveToggle ? theme.accent : theme.primaryText)
            .padding(.horizontal, 12)
            .frame(height: 32)
            .frame(maxWidth: fixedWidth ? nil : .infinity)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(configuration.isPressed ? theme.raisedHover : theme.raised)
            )
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(isActiveToggle ? theme.accent : theme.hairline, lineWidth: 1)
            )
            .opacity(isEnabled ? 1.0 : 0.38)
            .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: configuration.isPressed)
    }
}

// MARK: - Reusable Graphite Card & Signature Path Breadcrumb Token

struct GraphiteCard<Content: View>: View {
    let theme: GraphiteTheme
    var padding: CGFloat = 16
    @ViewBuilder let content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            content()
        }
        .padding(padding)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .fill(theme.card)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(theme.hairline, lineWidth: 1)
        )
    }
}

struct SignaturePathToken: View {
    let theme: GraphiteTheme
    let rawPath: String

    static func format(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "홈" }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        var display = trimmed
        if display.hasPrefix(home) {
            display = "홈" + display.dropFirst(home.count)
        }
        let comps = display.split(separator: "/").map(String.init)
        return comps.isEmpty ? "홈" : comps.joined(separator: " › ")
    }

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "folder")
                .font(.system(size: 13, weight: .medium))
                .foregroundColor(theme.mutedText)
                .accessibilityHidden(true)
            Text(Self.format(rawPath))
                .font(.system(size: 12, weight: .regular, design: .monospaced))
                .foregroundColor(theme.secondaryText)
                .lineLimit(1)
                .truncationMode(.middle)
        }
        .padding(.horizontal, 12)
        .frame(height: 32)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(theme.raised)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(theme.hairline, lineWidth: 1)
        )
    }
}

struct FormFieldLabel: View {
    let theme: GraphiteTheme
    let title: String

    var body: some View {
        Text(title)
            .font(.system(size: 12, weight: .medium))
            .foregroundColor(theme.secondaryText)
    }
}
