import Darwin
import Foundation

final class ProcessCancellation: @unchecked Sendable {
    private let lock = NSLock()
    private var cancelled = false

    func cancel() {
        lock.lock()
        cancelled = true
        lock.unlock()
    }

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }
}

struct BoundedProcessResult {
    let output: Data
    let terminationStatus: Int32
}

enum BoundedProcessError: LocalizedError {
    case timedOut(seconds: Int)
    case couldNotStop
    case temporarilyUnavailable

    var errorDescription: String? {
        switch self {
        case .timedOut(let seconds):
            return "읽기 전용 저장 공간 조사가 \(seconds)초 안에 끝나지 않아 중단했습니다. 파일 정리나 이동은 실행하지 않았습니다. 다시 시도하거나 큰 경로 조사를 나눠 요청해 주세요."
        case .couldNotStop:
            return "시간 초과된 읽기 전용 조사 프로세스를 종료하지 못했습니다. 추가 재시도 없이 현재 작업을 중지하고 상태를 확인해 주세요."
        case .temporarilyUnavailable:
            return "읽기 전용 저장 공간 조사 프로세스를 시작할 수 없습니다. 파일은 변경하지 않았습니다. 잠시 후 다시 시도해 주세요."
        }
    }
}

enum BoundedProcess {
    static func run(script: String, arguments: [String], timeout: TimeInterval,
                    environment: [String: String]? = nil,
                    input: Data? = nil,
                    cancellation: ProcessCancellation? = nil) throws -> BoundedProcessResult {
        let temporaryDirectory = FileManager.default.temporaryDirectory
            .appendingPathComponent("spacekeeper-readonly-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: temporaryDirectory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: temporaryDirectory) }

        let outputURL = temporaryDirectory.appendingPathComponent("command-output.json")
        guard FileManager.default.createFile(atPath: outputURL.path, contents: nil,
                                             attributes: [.posixPermissions: 0o600]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        let outputHandle = try FileHandle(forWritingTo: outputURL)
        defer { try? outputHandle.close() }

        let inputHandle: FileHandle?
        if let input {
            let inputURL = temporaryDirectory.appendingPathComponent("command-input.bin")
            guard FileManager.default.createFile(atPath: inputURL.path, contents: input,
                                                 attributes: [.posixPermissions: 0o600]) else {
                throw CocoaError(.fileWriteUnknown)
            }
            inputHandle = try FileHandle(forReadingFrom: inputURL)
        } else {
            inputHandle = nil
        }
        defer { try? inputHandle?.close() }

        let launcher = "import os,sys; os.getpgrp() != os.getpid() and os.setpgid(0,0); os.execv(sys.argv[1], sys.argv[1:])"
        func launch() throws -> (process: Process, terminated: DispatchSemaphore) {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            process.arguments = ["-B", "-c", launcher, "/usr/bin/python3", "-B", script] + arguments
            if let inputHandle {
                try inputHandle.seek(toOffset: 0)
                process.standardInput = inputHandle
            } else {
                process.standardInput = FileHandle.nullDevice
            }
            process.standardOutput = outputHandle
            process.standardError = outputHandle
            process.environment = environment

            let terminated = DispatchSemaphore(value: 0)
            process.terminationHandler = { _ in terminated.signal() }
            try process.run()
            return (process, terminated)
        }
        func isResourceUnavailable(_ error: Error) -> Bool {
            let error = error as NSError
            return error.domain == NSPOSIXErrorDomain && error.code == Int(EAGAIN)
        }
        let launchResult: (process: Process, terminated: DispatchSemaphore)
        do {
            launchResult = try launch()
        } catch {
            guard isResourceUnavailable(error) else { throw error }
            Thread.sleep(forTimeInterval: 0.25)
            do {
                launchResult = try launch()
            } catch {
                if isResourceUnavailable(error) { throw BoundedProcessError.temporarilyUnavailable }
                throw error
            }
        }
        let process = launchResult.process
        let terminated = launchResult.terminated

        let deadline = Date().addingTimeInterval(timeout)
        while true {
            if cancellation?.isCancelled == true {
                guard stop(process, terminated) else { throw BoundedProcessError.couldNotStop }
                throw CancellationError()
            }
            let remaining = deadline.timeIntervalSinceNow
            if remaining <= 0 {
                guard stop(process, terminated) else { throw BoundedProcessError.couldNotStop }
                throw BoundedProcessError.timedOut(seconds: Int(timeout.rounded(.up)))
            }
            if terminated.wait(timeout: .now() + min(remaining, 0.1)) == .success { break }
        }

        process.waitUntilExit()
        try outputHandle.close()
        return BoundedProcessResult(output: try Data(contentsOf: outputURL),
                                    terminationStatus: process.terminationStatus)
    }

    private static func stop(_ process: Process, _ terminated: DispatchSemaphore) -> Bool {
        guard process.isRunning else { return true }
        signalProcessGroup(process.processIdentifier, signal: SIGTERM)
        if terminated.wait(timeout: .now() + 2) == .timedOut {
            signalProcessGroup(process.processIdentifier, signal: SIGKILL)
            return terminated.wait(timeout: .now() + 2) == .success
        }
        return true
    }

    private static func signalProcessGroup(_ processID: Int32, signal: Int32) {
        if Darwin.kill(-processID, signal) != 0 {
            _ = Darwin.kill(processID, signal)
        }
    }
}
