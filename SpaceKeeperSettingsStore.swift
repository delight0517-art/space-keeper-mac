import Darwin
import Foundation

enum SpaceKeeperSettingsStore {
    enum StoreError: LocalizedError {
        case invalidGoal
        case locked
        case invalidSettings
        case readbackMismatch

        var errorDescription: String? {
            switch self {
            case .invalidGoal: return "목표 여유 공간은 1~10000GB로 입력하세요."
            case .locked: return "저장 설정이 다른 작업에서 변경 중입니다. 잠시 후 다시 시도하세요."
            case .invalidSettings: return "저장 공간 설정 파일을 읽지 못했습니다. 기존 값을 보존했습니다."
            case .readbackMismatch: return "저장된 목표를 다시 읽어 확인하지 못했습니다."
            }
        }
    }

    static func saveGoal(_ value: Double, in stateDirectory: URL) throws -> Double {
        guard value.isFinite, (1...10_000).contains(value) else { throw StoreError.invalidGoal }
        try FileManager.default.createDirectory(at: stateDirectory, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        let lockURL = stateDirectory.appendingPathComponent("settings.lock")
        let descriptor = open(lockURL.path, O_CREAT | O_RDWR, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        defer { _ = close(descriptor) }
        guard flock(descriptor, LOCK_EX | LOCK_NB) == 0 else { throw StoreError.locked }
        defer { _ = flock(descriptor, LOCK_UN) }

        let settingsURL = stateDirectory.appendingPathComponent("settings.json")
        var settings: [String: Any] = [:]
        if FileManager.default.fileExists(atPath: settingsURL.path) {
            guard let data = try? Data(contentsOf: settingsURL),
                  let decoded = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                throw StoreError.invalidSettings
            }
            settings = decoded
        }
        settings["goalGB"] = value
        let data = try JSONSerialization.data(withJSONObject: settings, options: [.prettyPrinted, .sortedKeys])
        try data.write(to: settingsURL, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: settingsURL.path)

        guard let readback = try? Data(contentsOf: settingsURL),
              let decoded = try? JSONSerialization.jsonObject(with: readback) as? [String: Any],
              let saved = (decoded["goalGB"] as? NSNumber)?.doubleValue,
              abs(saved - value) <= 0.001 else { throw StoreError.readbackMismatch }
        return saved
    }
}
