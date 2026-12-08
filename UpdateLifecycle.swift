import AppKit
import Foundation
import Darwin
import Combine

@MainActor final class SingleInstanceGuard: NSObject, NSApplicationDelegate {
    static var activeOperation = false
    private static var operationStateChanged: (() -> Void)?
    private let lockPath = NSTemporaryDirectory() + (Bundle.main.bundleIdentifier ?? "com.rogan.spacesteward") + ".instance.lock"
    private var lockFD: Int32 = -1
    private var ownsLock = false
    private var terminationPending = false
    private var authStateObservation: AnyCancellable?
    private var developerPIDFile: URL? {
        guard Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDevMode") as? Bool == true,
              let root = Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDeveloperRoot") as? String,
              !root.isEmpty else { return nil }
        return URL(fileURLWithPath: root, isDirectory: true).appendingPathComponent("output/.spacekeeper-dev-pid")
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        lockFD = open(lockPath, O_CREAT | O_RDWR | O_CLOEXEC, S_IRUSR | S_IWUSR)
        ownsLock = lockFD >= 0 && flock(lockFD, LOCK_EX | LOCK_NB) == 0
        if !ownsLock {
            if lockFD >= 0 { _ = close(lockFD); lockFD = -1 }
            NSApp.terminate(nil)
            return
        }
        Self.operationStateChanged = { [weak self] in self?.replyToDeferredTerminationIfSafe() }
        authStateObservation = ChatGPTPlanAuth.shared.objectWillChange.sink { [weak self] _ in
            DispatchQueue.main.async { [weak self] in self?.replyToDeferredTerminationIfSafe() }
        }
        if let developerPIDFile {
            try? "\(ProcessInfo.processInfo.processIdentifier)\n".write(to: developerPIDFile, atomically: true, encoding: .utf8)
            var loaded = Self.loadedProvenance()
            loaded["pid"] = ProcessInfo.processInfo.processIdentifier
            loaded["bundlePath"] = Bundle.main.bundlePath
            loaded["build"] = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? ""
            if let data = try? JSONSerialization.data(withJSONObject: loaded) {
                try? data.write(to: developerPIDFile.deletingLastPathComponent().appendingPathComponent(".spacekeeper-dev-loaded.json"), options: .atomic)
            }
        }
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard canTerminateSafely else {
            terminationPending = true
            NSLog("[Space Keeper] Normal quit deferred: activeOperation=%@ authenticating=%@ unlockingSession=%@",
                  Self.activeOperation.description,
                  ChatGPTPlanAuth.shared.authenticating.description,
                  ChatGPTPlanAuth.shared.unlockingSession.description)
            if let developerPIDFile {
                let receipt: [String: Any] = ["pid": ProcessInfo.processInfo.processIdentifier, "reason": "active-operation", "sourceDigest": Self.loadedProvenance()["sourceDigest"] ?? "", "guardKey": Self.loadedProvenance()["guardKey"] ?? ""]
                if let data = try? JSONSerialization.data(withJSONObject: receipt) {
                    try? data.write(to: developerPIDFile.deletingLastPathComponent().appendingPathComponent(".spacekeeper-dev-quit-deferred.json"), options: .atomic)
                }
            }
            return .terminateLater
        }
        return .terminateNow
    }

    private var canTerminateSafely: Bool {
        !Self.activeOperation && !ChatGPTPlanAuth.shared.authenticating && !ChatGPTPlanAuth.shared.unlockingSession
    }

    private func replyToDeferredTerminationIfSafe() {
        guard terminationPending, canTerminateSafely else { return }
        terminationPending = false
        NSApp.reply(toApplicationShouldTerminate: true)
    }

    static func setOperationActive(_ active: Bool) {
        activeOperation = active
        operationStateChanged?()
    }

    private static func loadedProvenance() -> [String: Any] {
        guard let url = Bundle.main.url(forResource: "build-provenance", withExtension: "json"),
              let data = try? Data(contentsOf: url) else { return [:] }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    func applicationWillTerminate(_ notification: Notification) {
        if ownsLock, let developerPIDFile,
           (try? String(contentsOf: developerPIDFile, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines)) == String(ProcessInfo.processInfo.processIdentifier) {
            try? FileManager.default.removeItem(at: developerPIDFile)
        }
        if ownsLock { _ = flock(lockFD, LOCK_UN); ownsLock = false }
        if lockFD >= 0 { _ = close(lockFD); lockFD = -1 }
    }
}
