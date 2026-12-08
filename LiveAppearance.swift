import SwiftUI
import AppKit
import CoreServices

@MainActor
final class LiveAppearance: ObservableObject {
    struct Settings {
        var accentHex = "#08AFC1"
        var backgroundHex = "#F4F7F6"
        var heroHex = "#0D1A2B"
        var colorMode = "system"
        var fontFamily = "system"
        var fontDesignName = "default"
        var fontSize: CGFloat = 13
        var sectionSpacing: CGFloat = 24
        var cardRadius: CGFloat = 20
    }

    @Published private(set) var settings = Settings()
    @Published private(set) var status = "실시간 디자인 설정 준비 중"

    private let directory: URL
    private let settingsURL: URL
    private var stream: FSEventStreamRef?

    init() {
        directory = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/SpaceSteward", isDirectory: true)
        settingsURL = directory.appendingPathComponent("ui-theme.json")
        prepareSettingsFile()
        reload()
        startWatching()
    }

    deinit {
        if let stream {
            FSEventStreamStop(stream)
            FSEventStreamInvalidate(stream)
            FSEventStreamRelease(stream)
        }
    }

    var accent: Color { Color(hex: settings.accentHex, fallback: Color.cyan) }
    var background: Color { Color(hex: settings.backgroundHex, fallback: Color(NSColor.windowBackgroundColor)) }
    var hero: Color { Color(hex: settings.heroHex, fallback: Color(red: 0.05, green: 0.10, blue: 0.17)) }
    var radius: CGFloat { settings.cardRadius }
    var spacing: CGFloat { settings.sectionSpacing }
    // Static custom backgrounds need a matching semantic text palette in system mode.
    var colorScheme: ColorScheme? {
        switch settings.colorMode {
        case "light": .light
        case "dark": .dark
        default: Self.colorScheme(forBackgroundHex: settings.backgroundHex)
        }
    }

    static func colorScheme(forBackgroundHex hex: String) -> ColorScheme {
        let digits = String(hex.dropFirst())
        guard let value = UInt64(digits, radix: 16), digits.count == 6 else { return .light }
        let red = Double((value >> 16) & 0xFF) / 255
        let green = Double((value >> 8) & 0xFF) / 255
        let blue = Double(value & 0xFF) / 255
        func linear(_ component: Double) -> Double {
            component <= 0.04045 ? component / 12.92 : pow((component + 0.055) / 1.055, 2.4)
        }
        return 0.2126 * linear(red) + 0.7152 * linear(green) + 0.0722 * linear(blue) > 0.179 ? .light : .dark
    }
    var fontDesign: Font.Design {
        switch settings.fontDesignName {
        case "serif": .serif
        case "rounded": .rounded
        case "monospaced": .monospaced
        default: .default
        }
    }
    var dynamicTypeSize: DynamicTypeSize {
        switch settings.fontSize {
        case ..<11: .xSmall
        case ..<12: .small
        case ..<13: .medium
        case ..<14: .large
        case ..<15: .xLarge
        case ..<17: .xxLarge
        case ..<19: .xxxLarge
        case ..<21: .accessibility1
        case ..<23: .accessibility2
        default: .accessibility3
        }
    }
    var baseFont: Font {
        if settings.fontFamily == "system" { return .system(.body, design: fontDesign) }
        return .custom(settings.fontFamily, size: 13, relativeTo: .body)
    }

    private func prepareSettingsFile() {
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            guard !FileManager.default.fileExists(atPath: settingsURL.path),
                  let defaults = Bundle.main.url(forResource: "ui-theme-default", withExtension: "json") else { return }
            try FileManager.default.copyItem(at: defaults, to: settingsURL)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: settingsURL.path)
        } catch {
            status = "디자인 설정 파일을 준비하지 못했습니다: \(error.localizedDescription)"
        }
    }

    private func startWatching() {
        var context = FSEventStreamContext(
            version: 0,
            info: Unmanaged.passUnretained(self).toOpaque(),
            retain: nil,
            release: nil,
            copyDescription: nil
        )
        let callback: FSEventStreamCallback = { _, info, _, _, _, _ in
            guard let info else { return }
            let owner = Unmanaged<LiveAppearance>.fromOpaque(info).takeUnretainedValue()
            Task { @MainActor [weak owner] in owner?.reload() }
        }
        let flags = UInt32(kFSEventStreamCreateFlagFileEvents | kFSEventStreamCreateFlagNoDefer)
        guard let stream = FSEventStreamCreate(
            kCFAllocatorDefault, callback, &context, [directory.path] as CFArray,
            FSEventStreamEventId(kFSEventStreamEventIdSinceNow), 0.25, flags
        ) else {
            status = "디자인 설정 감시를 시작하지 못했습니다."
            return
        }
        self.stream = stream
        FSEventStreamSetDispatchQueue(stream, DispatchQueue.main)
        if !FSEventStreamStart(stream) { status = "디자인 설정 감시를 시작하지 못했습니다." }
    }

    fileprivate func reload() {
        guard let data = try? Data(contentsOf: settingsURL) else { return }
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            status = "디자인 설정 JSON을 읽지 못했습니다. 이전 설정을 유지합니다."
            return
        }
        var next = Settings()
        if let value = object["accentHex"] as? String, Self.validHex(value) { next.accentHex = value }
        if let value = object["backgroundHex"] as? String, Self.validHex(value) { next.backgroundHex = value }
        if let value = object["heroHex"] as? String, Self.validHex(value) { next.heroHex = value }
        if let value = object["colorMode"] as? String, ["system", "light", "dark"].contains(value) { next.colorMode = value }
        if let value = object["fontFamily"] as? String, value.count <= 80, !value.contains("/") { next.fontFamily = value }
        if let value = object["fontDesign"] as? String, ["default", "serif", "rounded", "monospaced"].contains(value) { next.fontDesignName = value }
        if let value = object["fontSize"] as? NSNumber { next.fontSize = CGFloat(value.doubleValue).clamped(to: 10...24) }
        if let value = object["sectionSpacing"] as? NSNumber { next.sectionSpacing = CGFloat(value.doubleValue).clamped(to: 12...40) }
        if let value = object["cardRadius"] as? NSNumber { next.cardRadius = CGFloat(value.doubleValue).clamped(to: 8...32) }
        settings = next
        status = "디자인 설정 적용됨 · \(Date.now.formatted(date: .omitted, time: .standard))"
    }

    private static func validHex(_ value: String) -> Bool {
        value.range(of: #"^#[0-9A-Fa-f]{6}$"#, options: .regularExpression) != nil
    }
}

private extension CGFloat {
    func clamped(to range: ClosedRange<CGFloat>) -> CGFloat { Swift.min(Swift.max(self, range.lowerBound), range.upperBound) }
}

private extension Color {
    init(hex: String, fallback: Color) {
        let digits = String(hex.dropFirst())
        guard let value = UInt64(digits, radix: 16), digits.count == 6 else {
            self = fallback
            return
        }
        self.init(
            .sRGB,
            red: Double((value >> 16) & 0xFF) / 255,
            green: Double((value >> 8) & 0xFF) / 255,
            blue: Double(value & 0xFF) / 255,
            opacity: 1
        )
    }
}
