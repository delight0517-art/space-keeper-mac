import SwiftUI
import AppKit
import AVKit
import Combine
import Darwin
import UserNotifications

private func automaticRecoveryThresholdLabel(_ recovery: [String: Any]?) -> String {
    let thresholdGiB = (recovery?["thresholdGiB"] as? NSNumber)?.doubleValue ?? 20
    let source = recovery?["thresholdSource"] as? String == "capacity-wait" ? "용량 대기 작업 기준" : "안전 보호선"
    return String(format: "%.1f GiB %@", thresholdGiB, source)
}

final class CapacityReadyNotificationDelegate: NSObject, UNUserNotificationCenterDelegate {
    static let shared = CapacityReadyNotificationDelegate()

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list])
    }
}

@MainActor final class Steward: ObservableObject {
    @Published var data: [String: Any] = [:]
    @Published var busy = false
    @Published var auditActive = false
    @Published var taskResumeActive = false
    @Published var message = "측정 준비 중"
    @Published var artifactOwner = ""
    @Published var expectedPeak = "4"
    @Published var targetFreeGB = "70"
    @Published var compareLeft = ""
    @Published var compareRight = ""
    @Published var driveRemote = "spacekeeper_backup_file"
    @Published var drivePath = ""
    private var pendingDriveChatContent: [String: Any]?
    private var pendingDriveChatQuestion: String?
    @Published var selectedApplicationIDs: Set<String> = []
    @Published var pendingApplicationRemoval: [[String: Any]]?
    @Published var pendingChatApplicationRemoval: [[String: Any]]?
    @Published var pendingChatArtifactName: String?
    @Published var pendingChatApprovalCandidateID: String?
    @Published var generatedCandidateDetailsExpanded = false
    @Published var applicationCandidateDetailsExpanded = false
    @Published var chatTurns: [SpaceKeeperChatTurn] = Steward.restoreChatTurns()
    private var chatRequestTask: Task<Void, Never>?
    private var chatRequestCancellation: ProcessCancellation?
    var qaChatHarnessEnabled: Bool {
        Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDevMode") as? Bool == true
            && ProcessInfo.processInfo.arguments.contains("--spacekeeper-qa-harness")
    }
    @Published private(set) var capacityNotificationStatus = "macOS 알림 권한을 확인 중입니다."
    @Published private(set) var capacityNotificationCanRequestAuthorization = false
    @Published private(set) var capacityNotificationDenied = false
    private var capacityWaitWatcher: DispatchSourceFileSystemObject?
    private var capacityWaitRefreshWorkItem: DispatchWorkItem?
    private var capacityWaitRefreshPending = false
    @Published private(set) var capacityNotificationAuthorized = false
    private var pendingCapacityNotificationIDs = Set<String>()
    private let capacityNotificationCenter = UNUserNotificationCenter.current()

    init() {
        refreshCapacityNotificationSettings()
    }

    func refreshCapacityNotificationSettings() {
        capacityNotificationCenter.getNotificationSettings { [weak self] settings in
            DispatchQueue.main.async {
                guard let self else { return }
                self.capacityNotificationAuthorized = settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional
                self.capacityNotificationDenied = settings.authorizationStatus == .denied
                switch settings.authorizationStatus {
                case .authorized, .provisional:
                    self.capacityNotificationStatus = "macOS 알림 허용됨 · 소리 없이 표시합니다."
                case .denied:
                    self.capacityNotificationStatus = "macOS 알림이 꺼져 있습니다. 시스템 설정에서 Space Keeper 알림을 허용해 주세요."
                case .notDetermined:
                    self.capacityNotificationCanRequestAuthorization = true
                    self.capacityNotificationStatus = "알림 권한을 아직 묻지 않았습니다. 아래 버튼에서 허용할 수 있습니다."
                @unknown default:
                    self.capacityNotificationStatus = "macOS 알림 권한 상태를 확인할 수 없습니다."
                }
                if settings.authorizationStatus != .notDetermined {
                    self.capacityNotificationCanRequestAuthorization = false
                }
                if self.capacityNotificationAuthorized {
                    _ = self.notifyReadyCapacityWaits(self.capacityWaits)
                }
            }
        }
    }

    func requestCapacityNotificationAuthorization() {
        capacityNotificationCenter.requestAuthorization(options: [.alert]) { [weak self] granted, error in
            DispatchQueue.main.async {
                guard let self else { return }
                if let error {
                    self.capacityNotificationStatus = "알림 권한 요청 실패 · \(error.localizedDescription)"
                    return
                }
                self.capacityNotificationStatus = granted
                    ? "알림 허용됨 · 준비된 용량 작업을 소리 없이 알립니다."
                    : "알림이 허용되지 않았습니다. macOS 시스템 설정에서 변경할 수 있습니다."
                self.refreshCapacityNotificationSettings()
            }
        }
    }

    func openCapacityNotificationSettings() {
        guard let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=com.rogan.spacesteward") else { return }
        NSWorkspace.shared.open(url)
    }
    var analysis: [String: Any] { data["analysis"] as? [String: Any] ?? [:] }
    var analysisUsesCurrentMeasurement: Bool {
        guard let basisFree = (analysis["contextFreeGB"] as? NSNumber)?.doubleValue,
              let basisGoal = (analysis["contextGoalGB"] as? NSNumber)?.doubleValue,
              let currentFree = (data["freeGB"] as? NSNumber)?.doubleValue,
              let currentGoal = (data["goalGB"] as? NSNumber)?.doubleValue else { return false }
        // Small APFS/background-write jitter should not hide review cards; crossing the saved goal still invalidates the answer.
        // Cache and app execution each rerun their item-specific identity/activity checks before moving anything.
        return ChatGPTPlanAuth.storageMeasurementsAreCompatible(
            analysisFreeGB: basisFree, currentFreeGB: currentFree,
            analysisGoalGB: basisGoal, currentGoalGB: currentGoal
        )
    }
    var analysisMeasurementLabel: String {
        guard let basis = analysis["contextCapturedAt"] as? String else {
            return "기준 측정 시각이 저장되지 않은 이전 답변"
        }
        let free = (analysis["contextFreeGB"] as? NSNumber).map { String(format: "%.2f GB", $0.doubleValue) } ?? "용량 미확인"
        let goal = (analysis["contextGoalGB"] as? NSNumber).map { String(format: "목표 %.2f GB", $0.doubleValue) } ?? "목표 미확인"
        let current = (data["freeGB"] as? NSNumber).map { String(format: "현재 %.2f GB", $0.doubleValue) } ?? "현재 용량 미확인"
        return "답변 기준 \(free) · \(goal) · 현재 \(current) · 측정 \(basis)"
    }
    var operations: [[String: Any]] { data["operations"] as? [[String: Any]] ?? [] }
    var capacityRecoveries: [[String: Any]] { data["capacityRecoveries"] as? [[String: Any]] ?? [] }
    var capacityWaits: [[String: Any]] { data["capacityWaits"] as? [[String: Any]] ?? [] }
    var recommendations: [[String: Any]] { analysis["recommendations"] as? [[String: Any]] ?? [] }
    var taskCheckpoints: [[String: String]] {
        (data["taskCheckpoints"] as? [String: Any])?["items"] as? [[String: String]] ?? []
    }
    var integrationTodos: [[String: String]] {
        (data["integrationTodos"] as? [String: Any])?["items"] as? [[String: String]] ?? []
    }
    var worktrees: [[String: Any]] { (data["worktrees"] as? [String: Any])?["items"] as? [[String: Any]] ?? [] }
    var pathItems: [[String: Any]] { (data["paths"] as? [String: Any])?["items"] as? [[String: Any]] ?? [] }
    var driveItems: [[String: Any]] {
        guard let drive = data["drive"] as? [String: Any], drive["remote"] as? String == driveRemote else { return [] }
        return drive["items"] as? [[String: Any]] ?? []
    }
    var generatedRecommendations: [[String: Any]] { analysis["generatedRecommendations"] as? [[String: Any]] ?? [] }
    var currentGeneratedRecommendations: [[String: Any]] {
        let candidates = (data["generatedReview"] as? [String: Any])?["items"] as? [[String: Any]] ?? []
        return ChatGPTPlanAuth.generatedReviewOptions(candidates: candidates,
                                                      recommendations: generatedRecommendations,
                                                      limit: 20)
    }
    var unavailableGeneratedRecommendationCount: Int {
        generatedRecommendations.count - currentGeneratedRecommendations.count
    }
    var applicationRecommendations: [[String: Any]] { analysis["applicationRecommendations"] as? [[String: Any]] ?? [] }
    var applicationInventoryFresh: Bool {
        guard data["applicationInventoryStatus"] as? String == "ok" else { return false }
        guard let capturedAt = data["applicationInventoryObservedAt"] as? String else { return false }
        return ChatGPTPlanAuth.storageAnalysisTimestampIsFresh(capturedAt)
    }
    var applicationInventoryStatusText: String? {
        guard data["applicationInventoryStatus"] as? String == "partial" else { return nil }
        let reviewed = (data["applicationInventoryReviewedCount"] as? NSNumber)?.intValue ?? 0
        let total = (data["applicationInventoryTotalCount"] as? NSNumber)?.intValue ?? 0
        return "설치 앱 \(total)개 중 \(reviewed)개만 검토했습니다. 목록이 불완전해 앱 제거 후보를 표시하지 않습니다."
    }
    var chatActionableApplications: [[String: Any]] {
        let eligibleIDs = ChatGPTPlanAuth.applicationReviewIDs(context: data)
        return selectableApplications.filter {
            let name = ($0["name"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let bundle = ($0["bundleId"] as? String ?? "").lowercased()
            return eligibleIDs.contains($0["id"] as? String ?? "")
                && name.localizedCaseInsensitiveCompare("Android Studio") != .orderedSame
                && !bundle.contains("android.studio")
        }
        .sorted { ($0["allocatedBytesEstimate"] as? NSNumber)?.int64Value ?? 0 > ($1["allocatedBytesEstimate"] as? NSNumber)?.int64Value ?? 0 }
        .prefix(20)
        .map { $0 }
    }
    var analysisFreshForChatApproval: Bool {
        guard data["analysisRequiresRefresh"] as? Bool != true else { return false }
        guard analysisUsesCurrentMeasurement, let capturedAt = analysis["contextCapturedAt"] as? String else { return false }
        return ChatGPTPlanAuth.storageAnalysisTimestampIsFresh(capturedAt)
    }
    var selectableApplications: [[String: Any]] {
        return (data["installedApplications"] as? [[String: Any]] ?? []).filter {
            $0["recommendationEligible"] as? Bool == true
                && ChatGPTPlanAuth.hasReviewableAppOwnership($0)
                && $0["running"] as? Bool == false
                && $0["identityToken"] is String
                && $0["selectionId"] is String
        }
    }
    var displayedApplicationRemovalOptions: [[String: Any]] {
        guard applicationInventoryFresh else { return [] }
        return selectableApplications
    }
    var displayedVerifiedDeveloperApplications: [[String: Any]] {
        guard applicationInventoryFresh else { return [] }
        return (data["installedApplications"] as? [[String: Any]] ?? []).filter {
            ChatGPTPlanAuth.hasReviewableAppOwnership($0)
                && $0["identityToken"] is String
                && $0["selectionId"] is String
        }
    }
    func applicationRemovalBlockReasons(_ app: [String: Any]) -> [String] {
        var reasons = [String]()
        if app["running"] as? Bool == true {
            let processes = app["runningProcesses"] as? [[String: Any]] ?? []
            let details = processes.prefix(4).compactMap { process -> String? in
                guard let pid = process["pid"] as? Int,
                      let executable = process["executable"] as? String else { return nil }
                return "\(executable) (PID \(pid))"
            }
            let suffix = details.isEmpty ? "" : " 확인된 프로세스: \(details.joined(separator: ", "))."
            reasons.append("앱 프로세스가 실행 중일 수 있어 제거를 막습니다. 강제 종료하지 않습니다. 앱을 직접 종료한 뒤 목록을 새로 확인하세요.\(suffix)")
        } else if app["running"] as? Bool != false || app["runningEvidence"] as? String != "verified-process-paths" {
            reasons.append("실행 상태를 확인하지 못해 보존합니다.")
        }
        if let bytes = (app["allocatedBytesEstimate"] as? NSNumber)?.int64Value {
            if bytes < 400_000_000 { reasons.append("용량 회수 검토 기준 400 MB보다 작습니다.") }
        } else {
            reasons.append("앱 크기를 확인하지 못했습니다.")
        }
        if let contractIssue = applicationRemovalContractIssue(app) {
            reasons.append(contractIssue)
        }
        return reasons
    }
    var applicationRemovalConfirmationDetails: String {
        applicationRemovalDetails(for: pendingApplicationRemoval ?? [])
    }
    func applicationRemovalDetails(for rows: [[String: Any]]) -> String {
        let lines = rows.map { app -> String in
            let name = app["name"] as? String ?? "앱 이름 확인 필요"
            let size = (app["allocatedBytesEstimate"] as? NSNumber).map {
                ByteCountFormatter.string(fromByteCount: $0.int64Value, countStyle: .file)
            } ?? "크기 확인 불가"
            let version = app["version"] as? String ?? "버전 확인 불가"
            let location = app["location"] as? String ?? "Applications 폴더"
            let lastUsed = app["lastUsedAt"] as? String ?? "최근 사용 기록 확인 불가"
            let signingTeam = app["ownershipEvidence"] as? String == "verified-space-keeper-developer-team"
                ? "Space Keeper 개발팀 서명 확인됨"
                : "앱 서명과 일치하는 제거 계약 확인됨"
            let contract = app["uninstallContract"] as? [String: Any] ?? [:]
            let contractStatus = contract["status"] as? String ?? "unavailable"
            let components = contract["components"] as? [[String: Any]] ?? []
            let declaredResources: String
            if contractStatus == "valid-declaration" {
                let details = components.prefix(12).compactMap { component -> String? in
                    guard let kind = component["kind"] as? String,
                          let identifier = component["identifier"] as? String,
                          let path = component["path"] as? String,
                          let policy = component["cleanupPolicy"] as? String else { return nil }
                    let runtime = component["runtimeStatus"] as? [String: Any] ?? [:]
                    let runtimeState = runtime["status"] as? String ?? ""
                    let runtimePID = (runtime["pid"] as? NSNumber)?.intValue
                    let serviceStatus: String
                    if kind != "launchAgent" {
                        serviceStatus = ""
                    } else {
                        switch runtimeState {
                        case "loaded":
                            serviceStatus = runtimePID.map { " · 현재 로드됨 · PID \($0)" } ?? " · 현재 로드됨 · 실행 PID 없음"
                        case "stale-loaded":
                            serviceStatus = runtimePID.map { " · plist 없음/불일치 · launchd 로드됨 · PID \($0)" } ?? " · plist 없음/불일치 · launchd 로드됨"
                        case "not-loaded": serviceStatus = " · 현재 미로드"
                        case "plist-missing": serviceStatus = " · plist 없음"
                        case "plist-unverified": serviceStatus = " · plist 확인 불가"
                        default: serviceStatus = " · launchd 상태 확인 불가"
                        }
                    }
                    return "  · \(kind) · \(identifier) · \(path) · \(policy)\(serviceStatus)"
                }.joined(separator: "\n")
                let omitted = max(0, components.count - 12)
                let list = details.isEmpty ? "  · 추가 구성요소 선언 없음" : details
                let remainder = omitted > 0 ? "\n  · 나머지 \(omitted)개 선언은 표시하지 않음" : ""
                let dataPolicies = components.filter { $0["kind"] as? String == "userData" }
                let dataSummary = dataPolicies.isEmpty ? "선언된 사용자 데이터 없음" :
                    dataPolicies.map { component in
                        let path = component["path"] as? String ?? "경로 확인 필요"
                        return (component["cleanupPolicy"] as? String == "delete-after-confirmation")
                            ? "\(path) · 최종 승인 시 휴지통으로 이동"
                            : "\(path) · 보존"
                    }.joined(separator: "\n  · ")
                declaredResources = "\n앱 서명에 포함된 선언(독립 소유권 증명은 아님):\n\(list)\(remainder)\nLaunchAgent는 계약된 항목만 정상 해제 후 격리합니다. helper는 앱 서명·계약 해시·사용자 소유 경로가 일치하고 실행/사용 중이 아닐 때만 격리합니다. 검토 전용 서비스와 시스템 확장은 제거를 중단합니다. 사용자 데이터 정책:\n  · \(dataSummary)"
            } else {
                let status = contractStatus == "missing" ? "제거 계약 없음" : "제거 계약 확인 불가(\(contractStatus))"
                declaredResources = "\n\(status). 앱 서비스 범위를 확인할 수 없어 이 앱은 이동하지 않습니다."
            }
            return "• \(name) · \(version) · 약 \(size) · \(location) · 최근 사용 \(lastUsed) · \(signingTeam)\(declaredResources)"
        }.joined(separator: "\n")
        return lines + "\n\n선택한 앱 묶음, 계약된 LaunchAgent plist와 해시·서명·경로가 확인된 비실행 helper, 그리고 계약에서 ‘delete-after-confirmation’으로 선언한 정확한 사용자 데이터 경로만 휴지통으로 이동합니다. ‘preserve’ 경로는 보존합니다. 사용자 데이터 이동 대상 앱은 한 번에 하나씩만 처리합니다. helper가 실행 중이거나 소유권 확인이 실패하거나 시스템 확장이 선언되면 앱 제거를 중단합니다. 사용 중 여부와 앱 신원을 다시 검사하고, 이동에 실패하면 이미 옮긴 항목을 원래 위치로 복구합니다. 실제 저장 공간은 휴지통을 비운 뒤 회수됩니다."
    }
    func applicationRemovalContractIssue(_ app: [String: Any]) -> String? {
        let contract = app["uninstallContract"] as? [String: Any] ?? [:]
        guard contract["status"] as? String == "valid-declaration" else {
            return "앱 서명 제거 계약이 없어 서비스 범위를 확인할 수 없습니다. 앱을 보존합니다."
        }
        let components = contract["components"] as? [[String: Any]] ?? []
        if components.contains(where: { $0["kind"] as? String == "systemExtension" }) {
            return "앱에 선언된 시스템 확장은 아직 지원되지 않아 앱을 보존합니다."
        }
        if components.contains(where: {
            $0["kind"] as? String == "helper"
                && ($0["cleanupPolicy"] as? String != "quarantine-on-remove" || $0["sha256"] == nil)
        }) {
            return "helper의 제거 정책 또는 서명된 파일 해시가 없어 앱을 보존합니다."
        }
        if components.contains(where: {
            guard $0["kind"] as? String == "launchAgent",
                  $0["cleanupPolicy"] as? String != "quarantine-on-remove" else { return false }
            let runtime = $0["runtimeStatus"] as? [String: Any] ?? [:]
            return !($0["cleanupPolicy"] as? String == "review-only"
                     && runtime["status"] as? String == "plist-missing"
                     && runtime["plistStatus"] as? String == "missing")
        }) {
            return "LaunchAgent가 남아 있거나 상태를 확인할 수 없어 앱을 보존합니다."
        }
        return nil
    }
    var generatedReviewFresh: Bool {
        guard let created = (data["generatedReview"] as? [String: Any])?["created"] as? Double else { return false }
        let age = Date().timeIntervalSince1970 - created
        return (0...1800).contains(age)
    }
    var comparisonPaths: [String] {
        let roots = (data["paths"] as? [String: Any])?["roots"] as? [[String: Any]] ?? []
        let children = ((data["pathDrill"] as? [String: Any])?["items"] as? [[String: Any]] ?? []).filter { $0["kind"] as? String == "folder" }
        return Array(Set((roots + pathItems + children).compactMap { $0["path"] as? String })).sorted()
    }
    var eligibleNames: Set<String> {
        Set((data["artifacts"] as? [[String: Any]] ?? []).filter {
            $0["status"] as? String == "would-delete"
        }.compactMap { $0["name"] as? String })
    }
    private static let chatTurnsKey = "spacekeeper.storage-chat.turns.v1"
    private static func restoreChatTurns() -> [SpaceKeeperChatTurn] {
        guard let data = UserDefaults.standard.data(forKey: chatTurnsKey),
              let turns = try? JSONDecoder().decode([SpaceKeeperChatTurn].self, from: data) else { return [] }
        return Array(turns.suffix(8))
    }
    private func persistChatTurns() {
        guard let data = try? JSONEncoder().encode(Array(chatTurns.suffix(8))) else { return }
        UserDefaults.standard.set(data, forKey: Self.chatTurnsKey)
    }
    func observeCapacityWaitChanges() {
        guard capacityWaitWatcher == nil else { return }
        let directory = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/StorageGuard", isDirectory: true)
        let descriptor = open(directory.path, O_EVTONLY)
        guard descriptor >= 0 else { return }
        let watcher = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: descriptor,
            eventMask: [.write, .rename, .delete],
            queue: DispatchQueue.global(qos: .utility)
        )
        watcher.setEventHandler { [weak self] in
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.capacityWaitRefreshWorkItem?.cancel()
                let refresh = DispatchWorkItem { [weak self] in
                    guard let self else { return }
                    if self.busy {
                        self.capacityWaitRefreshPending = true
                    } else {
                        self.refreshCapacityWaitsFromDisk()
                    }
                }
                self.capacityWaitRefreshWorkItem = refresh
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4, execute: refresh)
            }
        }
        watcher.setCancelHandler { close(descriptor) }
        watcher.resume()
        capacityWaitWatcher = watcher
    }
    private func refreshCapacityWaitsFromDisk() {
        let stateURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/StorageGuard/state.json")
        guard let bytes = try? Data(contentsOf: stateURL),
              let state = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
              let recorded = state["capacityWaits"] as? [String: Any] else { return }
        let waits = recorded.compactMap { id, value -> [String: Any]? in
            guard var wait = value as? [String: Any],
                  let status = wait["state"] as? String,
                  status == "waiting" || status == "ready" else { return nil }
            wait["id"] = id
            return wait
        }.sorted {
            (($0["createdAt"] as? NSNumber)?.doubleValue ?? 0) <
                (($1["createdAt"] as? NSNumber)?.doubleValue ?? 0)
        }.suffix(100)
        let freshWaits = Array(waits)
        data["capacityWaits"] = freshWaits
        if notifyReadyCapacityWaits(freshWaits) > 0 {
            message = "용량 대기 작업이 준비됐습니다. 알림 전달 상태를 확인하고, 재개는 직접 선택해 주세요."
        }
    }
    func capacityResumePrompt(_ wait: [String: Any]) -> String {
        let task = wait["task"] as? String ?? "용량이 부족해 대기 중인 작업"
        let free = (wait["freeGiB"] as? NSNumber).map { String(format: "%.2f GiB", $0.doubleValue) } ?? "다시 측정 필요"
        let required = (wait["requiredGiB"] as? NSNumber).map { String(format: "%.2f GiB", $0.doubleValue) } ?? "확인 필요"
        let readyAt = (wait["readyAt"] as? NSNumber).map { Date(timeIntervalSince1970: $0.doubleValue).formatted(date: .abbreviated, time: .standard) } ?? "시각 확인 필요"
        return "Space Keeper 용량 확보 알림: \(task) 작업에 필요한 여유 공간이 준비됐습니다. 확인 시각: \(readyAt), 현재 여유: \(free), 필요한 여유: \(required). 원래 작업의 최신 체크포인트와 저장소 소유권을 다시 확인한 뒤, 아직 미완료이고 실행 중이 아닐 때만 기존 작업을 이어가 주세요. 이미 완료됐거나 실행 중이면 중복 실행하지 말고 상태를 알려 주세요. 실제 변경 전 기존 사용자 승인 범위를 따르세요."
    }
    func copyCapacityResumePrompt(_ wait: [String: Any]) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(capacityResumePrompt(wait), forType: .string)
        message = "재개 프롬프트를 복사했습니다. Only Chat 또는 원하는 AI 채팅에 붙여 넣으세요."
    }
    @discardableResult private func notifyReadyCapacityWaits(_ waits: [[String: Any]]) -> Int {
        guard capacityNotificationAuthorized else { return 0 }
        let defaults = UserDefaults.standard
        let key = "SpaceKeeper.requestedCapacityReadyEvents.v2"
        let sent = Set(defaults.stringArray(forKey: key) ?? [])
        var added = 0
        for wait in waits where wait["state"] as? String == "ready" {
            guard let id = wait["id"] as? String,
                  let readyAt = wait["readyAt"] as? NSNumber else { continue }
            let eventID = "\(id):\(readyAt.doubleValue)"
            guard !sent.contains(eventID), pendingCapacityNotificationIDs.insert(eventID).inserted else { continue }
            let content = UNMutableNotificationContent()
            content.title = "Space Keeper · 용량 확보"
            content.body = "\(wait["task"] as? String ?? "대기 중인 작업") · 현재 \(String(format: "%.2f", (wait["freeGiB"] as? NSNumber)?.doubleValue ?? 0)) GiB · 재개 프롬프트는 Space Keeper에서 확인하세요."
            content.sound = nil
            let request = UNNotificationRequest(identifier: "spacekeeper.capacity.\(eventID)", content: content, trigger: nil)
            capacityNotificationCenter.add(request) { [weak self] error in
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.pendingCapacityNotificationIDs.remove(eventID)
                    if let error {
                        self.capacityNotificationStatus = "알림 전달 요청 실패 · \(error.localizedDescription)"
                        return
                    }
                    var delivered = Set(UserDefaults.standard.stringArray(forKey: key) ?? [])
                    delivered.insert(eventID)
                    UserDefaults.standard.set(Array(delivered.suffix(500)), forKey: key)
                    self.capacityNotificationStatus = "macOS에 알림 전달 요청 완료 · 화면 표시는 시스템 알림 설정에 따릅니다."
                }
            }
            added += 1
        }
        return added
    }
    func run(_ action: String, name: String? = nil, refresh: Bool = false,
             remote: String? = nil, path: String? = nil, fileID: String? = nil,
             question: String? = nil, source: String? = nil, confirmed: Bool = false, peak: String? = nil,
             candidateID: String? = nil, applicationSelectionJSON: String? = nil,
             actionType: String? = nil, actionStatus: String? = nil, estimateBytes: Int64? = nil,
             chatGoalRequest: Bool = false, timeout: TimeInterval? = nil) {
        if action == "analyse" || action == "drive-analyse" {
            requestGPT(question ?? "저장 공간 상태를 요약하고 안전한 정리 후보를 알려줘.", includeDrive: action == "drive-analyse")
            return
        }
        guard !busy else { return }
        let driveAsideApp = action == "drive-connect"
            ? NSWorkspace.shared.urlForApplication(withBundleIdentifier: "at.studio.AsideBrowser") : nil
        if action == "drive-connect", driveAsideApp == nil {
            message = "Aside 앱을 찾지 못해 Google 로그인을 열지 않았습니다. 기본 브라우저로 우회하지 않았습니다."
            return
        }
        if action != "retire-applications" { selectedApplicationIDs.removeAll() }
        if action == "application-inventory" { data.removeValue(forKey: "applicationInventoryObservedAt") }
        busy = true
        setDeveloperOperationActive(true)
        auditActive = action == "analyse"
        taskResumeActive = action == "resume-task"
        message = action == "set-goal" ? "저장 목표를 변경하고 설정 파일에서 다시 확인하고 있습니다…" :
            action == "analyse" ? "GPT가 저장 공간 확보 후보를 감찰하고 있습니다…" :
            action == "resume-task" ? "기존 Codex 작업을 이어가고 있습니다…" :
            action == "drive-analyse" ? "선택한 폴더 정보를 검토하고 있습니다…" : "현재 상태를 확인하고 있습니다…"
        let script = Bundle.main.resourceURL!.appendingPathComponent("steward.py").path
        let operationEnvironment = backendEnvironment()
        DispatchQueue.global(qos: .utility).async {
            var environment = operationEnvironment
            let commandTimeout = timeout
            let arguments = [action] + (name.map { ["--name", $0] } ?? [])
                + (remote.map { ["--remote", $0] } ?? []) + (path.map { ["--path", $0] } ?? [])
                + (fileID.map { ["--file-id", $0] } ?? []) + (question.map { ["--question", $0] } ?? [])
                + (candidateID.map { ["--candidate-id", $0] } ?? [])
                + (applicationSelectionJSON.map { ["--application-selection-json", $0] } ?? [])
                + (source.map { ["--source", $0] } ?? [])
                + (actionType.map { ["--action-type", $0] } ?? [])
                + (actionStatus.map { ["--action-status", $0] } ?? [])
                + (estimateBytes.map { ["--estimate-bytes", String($0)] } ?? [])
                + (refresh ? ["--refresh"] : []) + (confirmed ? ["--confirmed"] : [])
                + (peak.map { ["--peak-gib", $0] } ?? [])
            if action == "drive-connect" {
                if let aside = driveAsideApp {
                    environment["STEWARD_ASIDE_APP"] = aside.path
                }
                environment["PATH"] = "\(Bundle.main.resourceURL!.path):/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            }
            var parsed: [String: Any] = [:]
            do {
                if action == "set-goal" {
                    guard let requested = Double(name ?? "") else { throw SpaceKeeperSettingsStore.StoreError.invalidGoal }
                    let stateDirectory = environment["SPACEKEEPER_STATE_DIR"].map { URL(fileURLWithPath: $0, isDirectory: true) }
                        ?? FileManager.default.homeDirectoryForCurrentUser
                            .appendingPathComponent("Library/Application Support/SpaceSteward", isDirectory: true)
                    parsed = ["goalGB": try SpaceKeeperSettingsStore.saveGoal(requested, in: stateDirectory)]
                } else if let commandTimeout {
                    let result = try BoundedProcess.run(script: script, arguments: arguments,
                                                        timeout: commandTimeout, environment: environment)
                    parsed = (try? JSONSerialization.jsonObject(with: result.output)) as? [String: Any]
                        ?? ["error": "측정 결과를 읽지 못했습니다."]
                    if result.terminationStatus != 0 && parsed["error"] == nil {
                        parsed["error"] = "읽기 전용 저장 공간 조사가 오류 코드 \(result.terminationStatus)로 종료되었습니다."
                    }
                } else {
                    let process = Process(), pipe = Pipe()
                    process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
                    process.arguments = ["-B", script] + arguments
                    process.environment = environment
                    process.standardOutput = pipe
                    process.standardError = pipe
                    try process.run()
                    pipe.fileHandleForWriting.closeFile()
                    let bytes = pipe.fileHandleForReading.readDataToEndOfFile()
                    process.waitUntilExit()
                    parsed = (try? JSONSerialization.jsonObject(with: bytes)) as? [String: Any]
                        ?? ["error": "측정 결과를 읽지 못했습니다."]
                }
            } catch { parsed = ["error": error.localizedDescription] }
            var result = parsed
            if action == "set-goal", result["error"] == nil {
                let expected = Double(name ?? "")
                let observed = (result["goalGB"] as? NSNumber)?.doubleValue
                if expected == nil || observed == nil || abs((observed ?? 0) - (expected ?? 0)) > 0.001 {
                    result["error"] = "저장 목표를 다시 읽어 확인하지 못했습니다. 설정 변경 결과를 확인해 주세요."
                }
            }
            Task { @MainActor in
                if let error = result["error"] as? String {
                    self.message = error
                    if let history = result["chatActionHistory"] as? [[String: Any]] {
                        self.data["chatActionHistory"] = history
                    }
                    if action == "drive-connect" {
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "Google Drive 연결을 완료하지 못했습니다. 업로드는 실행하지 않았습니다.\n" + error))
                        self.persistChatTurns()
                    }
                    if action == "set-goal", chatGoalRequest {
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "저장 목표를 변경하거나 확인하지 못했습니다.\n" + error))
                        self.persistChatTurns()
                    }
                    if action == "drive-upload" {
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "Google Drive 백업을 완료하지 못했습니다. 로컬 원본은 보존했습니다.\n" + error))
                        self.persistChatTurns()
                    }
                    if action == "drive-read" {
                        self.pendingDriveChatQuestion = nil
                        self.pendingDriveChatContent = nil
                    }
                    if action == "generated-review" {
                        self.data.removeValue(forKey: "generatedReview")
                        self.data.removeValue(forKey: "analysis")
                    }
                    if action == "ai-generated-clean" {
                        let latest = (result["chatActionHistory"] as? [[String: Any]])?.last
                        let outcomeUnknown = latest?["executionState"] as? String == "outcome-unknown"
                        let summary = outcomeUnknown
                            ? "정리 결과를 확인하지 못했습니다. 실제 회수량을 다시 측정해야 합니다.\n"
                            : "정리를 실행하지 못했습니다. 후보는 안전 검사에서 보존했습니다.\n"
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: summary + error))
                        self.persistChatTurns()
                    } else if action == "retire-applications" {
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "앱을 휴지통으로 옮기지 않았습니다. 앱과 설정은 보존했습니다.\n" + error))
                        self.persistChatTurns()
                    } else if action == "cleanup" {
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "등록 산출물을 정리하지 않았습니다.\n" + error))
                        self.persistChatTurns()
                    }
                }
                else {
                    let previousData = self.data
                    let previousAnalysis = self.data["analysis"] as? [String: Any]
                    var safeResult = result
                    let selectedDriveContent = safeResult.removeValue(forKey: "drivePreview") as? [String: Any]
                    if action.hasPrefix("drive-") {
                        self.data = previousData
                        for (key, value) in safeResult { self.data[key] = value }
                    } else {
                        self.data = safeResult
                    }
                    if let drive = self.data["drive"] as? [String: Any],
                       drive["appOwned"] as? Bool == true {
                        self.driveRemote = drive["remote"] as? String ?? "spacekeeper_backup_file"
                        self.drivePath = drive["path"] as? String ?? ""
                    }
                    if let goal = result["goalGB"] as? Double { self.targetFreeGB = String(format: "%g", goal) }
                    if action == "set-goal" {
                        let savedGoal = (result["goalGB"] as? NSNumber)?.doubleValue ?? 0
                        self.message = String(format: "저장 목표 확인 완료 · %.2f GB", savedGoal)
                        if chatGoalRequest {
                            self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: String(format: "저장된 총 여유 공간 목표를 %.2f GB로 변경했고, 저장된 값을 다시 읽어 확인했습니다.", savedGoal)))
                            self.persistChatTurns()
                        }
                    } else if action == "application-inventory" {
                        let inventory = result["installedApplications"] as? [String: Any]
                        self.data["installedApplications"] = inventory?["items"] as? [[String: Any]] ?? []
                        self.data["applicationInventoryObservedAt"] = inventory?["observedAt"]
                        self.data["applicationInventoryStatus"] = inventory?["status"] as? String ?? "unavailable"
                        self.data["applicationInventoryTotalCount"] = inventory?["totalCount"] ?? 0
                        self.data["applicationInventoryReviewedCount"] = inventory?["reviewedCount"] ?? 0
                        self.data["analysis"] = previousAnalysis
                        self.data["applicationRemovalReceipt"] = previousData["applicationRemovalReceipt"]
                        for (key, value) in previousData where self.data[key] == nil {
                            self.data[key] = value
                        }
                        self.applicationCandidateDetailsExpanded = true
                        self.message = "설치 앱 목록을 새로 확인했습니다. 아직 삭제한 앱은 없습니다."
                    } else if action == "retire-applications" {
                        let receipts = result["retiredApplications"] as? [[String: Any]] ?? []
                        if let inventory = result["installedApplications"] { self.data["installedApplications"] = inventory }
                        if let previousAnalysis {
                            var updated = previousAnalysis
                            let selectedIDs = Set(receipts.compactMap { $0["id"] as? String })
                            let stillInstalled = Set((result["installedApplications"] as? [[String: Any]] ?? [])
                                .compactMap { $0["id"] as? String })
                            updated["applicationRecommendations"] = (updated["applicationRecommendations"] as? [[String: Any]] ?? [])
                                .filter {
                                    let appID = $0["appId"] as? String ?? ""
                                    return !selectedIDs.contains(appID) || stillInstalled.contains(appID)
                                }
                            self.data["analysis"] = updated
                        }
                        self.data["applicationRemovalReceipt"] = receipts
                        self.selectedApplicationIDs.removeAll()
                        let incomplete = receipts.filter {
                            (($0["verification"] as? [String: Any])?["status"] as? String) != "verified"
                        }
                        let removalStatus = result["applicationRemovalStatus"] as? String ?? "unavailable"
                        self.message = removalStatus == "rolled-back"
                            ? "다중 앱 제거 중 문제가 생겨 이동한 앱을 원래 위치로 복구했습니다. 설치 목록을 새로 확인했습니다."
                            : removalStatus == "partial"
                            ? "다중 앱 제거 중 문제가 생겼고 일부 앱은 복구를 확인하지 못했습니다. 기록의 각 경로와 오류를 확인하세요."
                            : receipts.isEmpty ? "앱을 이동하지 않았습니다. 상태를 확인하세요." :
                            incomplete.isEmpty
                                ? "선택한 앱을 휴지통으로 옮겼고 직후 상태를 확인했습니다. 설정과 문서는 정책대로 처리했습니다. 공간은 휴지통을 비운 뒤 회수됩니다."
                                : "앱은 휴지통으로 옮겼지만 직후 잔여 상태를 확인하지 못했습니다. 제거 완료로 처리하지 않았습니다. 기록에서 미확인 항목을 확인하세요."
                        if !receipts.isEmpty {
                            let moved = receipts.map { "\($0["name"] as? String ?? "앱") · \($0["version"] as? String ?? "버전 확인 불가")" }.joined(separator: "\n")
                            let verification = removalStatus == "rolled-back"
                                ? (result["applicationRemovalNote"] as? String ?? "선택한 앱을 모두 원래 위치로 복구했습니다.")
                                : removalStatus == "partial"
                                ? (result["applicationRemovalNote"] as? String ?? "일부 앱의 원래 위치 복구를 확인하지 못했습니다.")
                                : incomplete.isEmpty
                                ? "직후 확인에서 원본 경로 부재, 휴지통 앱 신원, 앱/helper 프로세스, helper 서명·해시, 선언된 LaunchAgent 상태를 확인했습니다."
                                : "직후 확인에 실패한 항목: " + incomplete.map { receipt in
                                    let name = receipt["name"] as? String ?? "앱"
                                    let details = receipt["verification"] as? [String: Any] ?? [:]
                                    let failed = details["failedChecks"] as? [String] ?? ["세부 확인 정보 없음"]
                                    return "\(name) (\(failed.joined(separator: ", ")))"
                                }.joined(separator: "; ")
                            self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "앱 이동 결과:\n\(moved)\n\n\(verification)\n이 검사는 이동 직후 상태만 확인하며 다음 로그인/재부팅 이후의 재등장을 증명하지 않습니다. 앱 설정·문서는 계약 정책대로 처리했고, 저장 공간은 휴지통을 비워야 회수됩니다. 휴지통 비우기는 실행하지 않았습니다."))
                            self.persistChatTurns()
                        }
                    } else if action == "ai-generated-clean",
                       let review = result["generatedReview"] as? [String: Any],
                       let receipt = review["lastCleanup"] as? [String: Any],
                       let path = receipt["path"] as? String,
                       let before = receipt["freeBefore"] as? Double,
                       let after = receipt["freeAfter"] as? Double {
                        let change = (after - before) / 1_000_000_000
                        let sign = change >= 0 ? "+" : ""
                        let backup = receipt["backup"] as? [String: Any]
                        let backupLine = backup?["verified"] as? Bool == true
                            ? "\n불확실성 백업 SHA-256 확인: \(backup?["sha256"] as? String ?? "확인 불가")"
                            : ""
                        let response = "승인한 항목을 정리했습니다.\n\(path)\(backupLine)\n실제 여유 공간: \(String(format: "%.3f", before / 1_000_000_000))GB → \(String(format: "%.3f", after / 1_000_000_000))GB (변화 \(sign)\(String(format: "%.3f", change))GB). 후보 크기는 예상치이며 APFS 공유 블록으로 회수량이 다를 수 있습니다."
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: response))
                        self.persistChatTurns()
                        self.message = "정리 결과와 실제 용량 변화를 채팅에 기록했습니다."
                    } else if action == "cleanup",
                              let receipt = (result["cleanups"] as? [[String: Any]])?.last,
                              let name = receipt["name"] as? String {
                        let change = (receipt["netFreeChangeGB"] as? NSNumber)?.doubleValue ?? 0
                        let sign = change >= 0 ? "+" : ""
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "등록된 임시 산출물 \(name)을 정리했습니다. 실제 여유 공간 변화는 \(sign)\(String(format: "%.3f", change))GB입니다."
                            + " 보존 기간이 끝난 앱 관리 임시 산출물 하나만 대상으로 했습니다."))
                        self.persistChatTurns()
                        self.message = "정리 결과와 실제 용량 변화를 채팅에 기록했습니다."
                    } else if action == "drive-read", let selectedDriveContent,
                              self.pendingDriveChatQuestion != nil {
                        self.pendingDriveChatContent = selectedDriveContent
                        self.message = "선택한 파일을 읽었습니다. ChatGPT에 질문을 보내고 있습니다…"
                    } else if action == "drive-connect" {
                        self.driveRemote = "spacekeeper_backup_file"
                        self.drivePath = (result["drive"] as? [String: Any])?["path"] as? String ?? ""
                        self.message = "Google Drive 파일별 백업 연결을 확인했습니다."
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "Google Drive 백업 연결을 확인했습니다. 권한은 Space Keeper가 만든 파일에만 적용되며, 기존 Drive 파일 목록은 읽거나 변경하지 않습니다."))
                        self.persistChatTurns()
                    } else if action == "drive-upload",
                              let receipt = (result["driveUploads"] as? [[String: Any]])?.last,
                              receipt["verified"] as? Bool == true {
                        let path = receipt["path"] as? String ?? "Space Keeper 백업 파일"
                        let bytes = (receipt["bytes"] as? NSNumber)?.int64Value ?? 0
                        self.message = "Drive 백업 완료 · 원격 파일 크기와 MD5 확인 · 원본 보존"
                        self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "Google Drive 백업을 완료하고 원격 파일을 다시 확인했습니다.\n파일: \(path) · 크기: \(ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)) · SHA 확인: MD5 일치\n로컬 원본은 그대로 보존했습니다."))
                        self.persistChatTurns()
                    } else if action == "record-chat-action" {
                        self.message = "취소 결과를 작업 내역에 기록했습니다. 정리는 실행하지 않았습니다."
                    } else if action == "snapshot" {
                        let readyCount = self.notifyReadyCapacityWaits(self.capacityWaits)
                        if readyCount > 0 {
                            self.message = "용량 대기 작업 \(readyCount)개가 준비됐습니다. 알림 전달 상태를 확인하고, 재개는 직접 선택해 주세요."
                        } else if let recovery = result["automaticRecovery"] as? [String: Any] {
                            let status = recovery["status"] as? String ?? "unknown"
                            let before = (recovery["freeBeforeBytes"] as? NSNumber)?.doubleValue
                            let after = (recovery["freeAfterBytes"] as? NSNumber)?.doubleValue
                            let threshold = automaticRecoveryThresholdLabel(recovery)
                            if status == "recovered", let before, let after {
                                self.message = String(format: "자동 회수 완료 · %@ · 여유 공간 %.2f → %.2f GiB", threshold, before / 1_073_741_824, after / 1_073_741_824)
                            } else if status == "blocked" {
                                self.message = recovery["reason"] as? String ?? "작업 소유권 확인에 실패해 자동 회수를 보류했습니다."
                            } else if status == "no-eligible-candidates" {
                                self.message = "자동 회수 기준 \(threshold) 미만이지만 검증된 대상이 없습니다. 원본과 작업 파일은 보존했습니다."
                            } else if status == "skipped" || status == "goal-already-met" {
                                self.message = "현재 여유 공간이 자동 회수 기준 \(threshold) 이상이라 자동 회수하지 않았습니다."
                            } else {
                                self.message = "현재 저장 공간 상태를 확인했습니다. 자동 회수는 필요하지 않습니다."
                            }
                        } else {
                            self.message = "방금 상태를 새로 확인했습니다."
                        }
                    } else {
                        self.message = action == "ai-generated-clean" ? "정리는 끝났지만 실제 용량 영수증을 읽지 못했습니다. 결과를 확인해 주세요." : action == "trash-file" ? "파일을 휴지통으로 옮겼습니다. 공간은 휴지통을 비운 뒤 회수됩니다." :
                        action == "resume-task" ? "원래 Codex 대화가 작업을 마쳤습니다. 체크포인트를 새로 고쳐 확인하세요." :
                        action == "drive-upload" ? "Drive 업로드 완료 · 원격 파일 크기와 MD5를 확인했습니다. 로컬 원본은 보존했습니다." :
                        action == "deletefix-report" ? "최신 저장공간 보고서를 Delete Fix로 보냈습니다." :
                        "방금 확인됨 · 삭제는 AI 권고와 안전 검사 후 실행됩니다"
                    }
                }
                self.busy = false
                self.auditActive = false
                self.taskResumeActive = false
                self.setDeveloperOperationActive(false)
                if self.capacityWaitRefreshPending {
                    self.capacityWaitRefreshPending = false
                    DispatchQueue.main.async { self.refreshCapacityWaitsFromDisk() }
                }
                if action == "drive-read", self.pendingDriveChatContent != nil {
                    let question = self.pendingDriveChatQuestion ?? "선택한 Drive 파일을 요약해줘."
                    self.pendingDriveChatQuestion = nil
                    self.requestGPT(question, includeDrive: true)
                }
            }
        }
    }

    func requestGPT(_ question: String, includeDrive: Bool = false, reviewCandidateAfterAnalysis: Bool = false) {
        guard !busy else { return }
        guard ChatGPTPlanAuth.shared.onlyChatRouterAvailable else {
            message = "Only Chat 로컬 라우터 주소 설정이 올바르지 않습니다. 로컬 정리는 실행하지 않았습니다."
            return
        }
        if !includeDrive {
            data["analysisRequiresRefresh"] = true
            data["analysisRefreshFailed"] = false
            selectedApplicationIDs.removeAll()
        }
        busy = true
        auditActive = !includeDrive
        setDeveloperOperationActive(true)
        let script = Bundle.main.resourceURL!.appendingPathComponent("steward.py").path
        let requestedIncrementalGB = includeDrive ? nil : ChatGPTPlanAuth.incrementalRecoveryTargetGB(in: question)
        let requestedAbsoluteGoalGB = requestedIncrementalGB == nil && !includeDrive
            ? ChatGPTPlanAuth.absoluteStorageGoalGB(in: question) : nil
        let userTurn = SpaceKeeperChatTurn(role: "user", content: question)
        let priorTurns = (includeDrive ? [] : Array(chatTurns.suffix(8))).map { turn in
            let sanitized = turn.content.replacingOccurrences(
                of: #"(?i)\b[a-f0-9]{16}\b"#, with: "이전 후보 식별자",
                options: .regularExpression
            )
            return SpaceKeeperChatTurn(role: turn.role, content: sanitized)
        }
        chatTurns.append(userTurn)
        persistChatTurns()
        let cancellation = ProcessCancellation()
        chatRequestCancellation = cancellation
        chatRequestTask = Task { [weak self] in
            guard let self else { return }
            var analysisSucceeded = false
            do {
                message = includeDrive ? "선택한 Drive 항목을 읽고 있습니다…" : "최신 저장 공간 정보를 읽고 있습니다…"
                var fresh = try await runPython(script,
                                                action: includeDrive ? "drive-chat-context" : "chat-context",
                                                remote: includeDrive ? driveRemote : nil,
                                                timeout: 120, cancellation: cancellation)
                try Task.checkCancellation()
                fresh.removeValue(forKey: "analysis")
                let expandedPathReviewRequested = !includeDrive && ChatGPTPlanAuth.requestsExpandedPathReview(question)
                var expandedPathReviewStatus = expandedPathReviewRequested ? "pending" : "saved snapshot; no expanded scan requested"
                if expandedPathReviewRequested {
                    message = "요청하신 큰 경로와 누락 가능 경로를 새로 읽기 전용 조사하고 있습니다…"
                    do {
                        let pathScan = try await runPython(script, action: "paths", refresh: true,
                                                           timeout: 180, cancellation: cancellation)
                        try Task.checkCancellation()
                        fresh["paths"] = pathScan["paths"] ?? ["status": "unavailable", "items": []]
                        let report = fresh["paths"] as? [String: Any] ?? [:]
                        expandedPathReviewStatus = report["status"] as? String ?? "unavailable"
                    } catch {
                        fresh["paths"] = ["status": "unavailable", "items": [], "issues": [],
                                          "scanError": error.localizedDescription]
                        expandedPathReviewStatus = "unavailable"
                    }
                }
                try Task.checkCancellation()
                let taskInventory = fresh["taskCheckpoints"] as? [String: Any] ?? [:]
                let generatedInventoryAvailable = taskInventory["status"] as? String == "ok"
                if includeDrive {
                    fresh["installedApplications"] = []
                } else {
                    do {
                        let apps = try await runPython(script, action: "application-inventory", timeout: 90,
                                                       cancellation: cancellation)
                        let inventory = apps["installedApplications"] as? [String: Any] ?? [:]
                        fresh["installedApplications"] = inventory["items"] ?? []
                        fresh["applicationInventoryStatus"] = inventory["status"] ?? "unavailable"
                        fresh["applicationInventoryTotalCount"] = inventory["totalCount"] ?? 0
                        fresh["applicationInventoryReviewedCount"] = inventory["reviewedCount"] ?? 0
                        fresh["applicationInventoryObservedAt"] = inventory["observedAt"]
                    } catch {
                        fresh["installedApplications"] = []
                        fresh["applicationInventoryStatus"] = "unavailable"
                    }
                }
                try Task.checkCancellation()
                let candidates = (fresh["generatedReview"] as? [String: Any])?["items"] as? [[String: Any]] ?? []
                let inventory = (fresh["generatedReview"] as? [String: Any])?["inventory"] as? [String: Any] ?? [:]
                let failedAnchorCount = inventory["failedAnchorCount"] as? Int ?? (inventory["failedAnchors"] as? [String] ?? []).count
                let artifacts = (fresh["artifacts"] as? [[String: Any]] ?? []).filter { $0["status"] as? String == "would-delete" }
                let applicationContext = ((fresh["installedApplications"] as? [[String: Any]] ?? []).prefix(40)).compactMap { app -> [String: Any]? in
                    guard app["bundleId"] is String, app["id"] is String else { return nil }
                    return ["id": app["id"] ?? "", "name": app["name"] ?? "", "version": app["version"] ?? NSNull(),
                            "developerTeamId": app["developerTeamId"] ?? NSNull(),
                            "ownershipEvidence": app["ownershipEvidence"] ?? "signature-unverified",
                            "allocatedBytesEstimate": app["allocatedBytesEstimate"] ?? NSNull(),
                            "lastUsedAt": app["lastUsedAt"] ?? NSNull(), "lastUsedEvidence": app["lastUsedEvidence"] ?? "unknown",
                            "running": app["running"] ?? false, "recommendationEligible": app["recommendationEligible"] ?? false]
                }
                let onlyChatWorkspace = fresh["onlyChatWorkspace"] as? [String: Any] ?? [:]
                let onlyChatWorkspaceItems = ((onlyChatWorkspace["items"] as? [[String: Any]] ?? []).prefix(20)).map { [
                    "name": $0["name"] ?? "", "bytes": $0["bytes"] ?? 0
                ] }
                let onlyChatGrowth = fresh["onlyChatGrowth"] as? [String: Any] ?? [:]
                var context: [String: Any] = [
                    "freeGB": fresh["freeGB"] ?? 0,
                    "reserveGiB": fresh["reserveGiB"] ?? 20,
                    "goalGB": fresh["goalGB"] ?? 0,
                    "requestGoalGB": requestedIncrementalGB ?? requestedAbsoluteGoalGB
                        ?? ((fresh["goalGB"] as? NSNumber)?.doubleValue ?? 0),
                    "requestGoalMeaning": requestedIncrementalGB != nil ? "incremental recovery amount" : "final total free-space target; the saved app goal is unchanged",
                    "onlyChatSessions": fresh["onlyChatSessions"] ?? ["status": "unavailable", "scope": "Only Chat session metadata unavailable"],
                    "onlyChatWorkspace": [
                        "status": onlyChatWorkspace["status"] ?? "unavailable",
                        "totalBytes": onlyChatWorkspace["totalBytes"] ?? 0,
                        "itemCount": onlyChatWorkspace["itemCount"] ?? 0,
                        "items": onlyChatWorkspaceItems,
                        "releaseRetention": onlyChatWorkspace["releaseRetention"] ?? [:]
                    ],
                    "onlyChatRuntime": fresh["onlyChatRuntime"] ?? ["status": "unavailable", "bytes": 0],
                    "onlyChatGrowth": [
                        "status": onlyChatGrowth["status"] ?? "unavailable",
                        "observedAt": onlyChatGrowth["observedAt"] ?? "",
                        "previousAt": onlyChatGrowth["previousAt"] ?? NSNull(),
                        "changes": Array((onlyChatGrowth["changes"] as? [[String: Any]] ?? []).prefix(30)),
                        "sampleCount": onlyChatGrowth["sampleCount"] ?? 0,
                        "note": onlyChatGrowth["note"] ?? ""
                    ],
                    "artifacts": artifacts.map { ["name": $0["name"] ?? "", "allocatedBytes": $0["allocatedBytes"] ?? 0] },
                    "generatedCandidateGuard": "Each generatedCandidates entry passed per-path task-conflict, active-process, open-file and ownership-lease checks at the inventory's observed time. Allowlisted Rust compiler caches are considered separately from source-task overlap and remain subject to final confirmation. This is point-in-time evidence only; final confirmation repeats the checks.",
                    "generatedCandidates": candidates.map { ["candidateId": $0["candidateId"] ?? "", "path": $0["path"] ?? "", "repo": $0["repo"] ?? "", "kind": $0["kind"] ?? "generated cache", "rebuild": $0["rebuild"] ?? "확인 필요", "impact": $0["impact"] ?? "", "allocatedBytes": $0["allocatedBytes"] ?? 0, "sharedBlocksPossible": $0["sharedBlocksPossible"] ?? false, "activityCheck": "passed local activity and ownership checks at inventory time"] },
                    "preservedCandidates": Array(((fresh["generatedReview"] as? [String: Any])?["preserved"] as? [[String: Any]] ?? []).prefix(40)),
                    "recoveryStrategy": fresh["recoveryStrategy"] ?? [:],
                    "generatedSafetySummary": (fresh["generatedReview"] as? [String: Any])?["safetySummary"] ?? [:],
                    "generatedInventoryIncomplete": inventory["incomplete"] as? Bool ?? false,
                    "generatedInventoryFailedAnchorCount": failedAnchorCount,
                    "generatedInventoryStatus": generatedInventoryAvailable ? "available" : "unavailable",
                    "installedApplications": applicationContext,
                    "largePathReviewStatus": expandedPathReviewStatus,
                    "largePaths": ["status": (fresh["paths"] as? [String: Any])?["status"] ?? "unavailable",
                                   "incomplete": (fresh["paths"] as? [String: Any])?["incomplete"] ?? true,
                                   "issueCount": ((fresh["paths"] as? [String: Any])?["issues"] as? [Any])?.count ?? 0,
                                   "observedAt": (fresh["paths"] as? [String: Any])?["observedAt"] ?? "",
                                   "maxDepth": (fresh["paths"] as? [String: Any])?["maxDepth"] ?? 2,
                                   "staysOnRootFilesystem": (fresh["paths"] as? [String: Any])?["staysOnRootFilesystem"] ?? true,
                                   "items": Array(((fresh["paths"] as? [String: Any])?["items"] as? [[String: Any]] ?? []).prefix(20))],
                    "spaceWatchdog": fresh["spaceWatchdog"] ?? [:],
                    "recoveryProgress": fresh["recoveryProgress"] ?? [:]
                ]
                if includeDrive {
                    guard let drive = fresh["drive"] as? [String: Any], drive["remote"] as? String == driveRemote,
                          let observed = ISO8601DateFormatter().date(from: drive["observedAt"] as? String ?? ""), Date().timeIntervalSince(observed) >= 0, Date().timeIntervalSince(observed) <= 1800 else {
                        throw NSError(domain: "SpaceKeeper", code: 3, userInfo: [NSLocalizedDescriptionKey: "Drive 목록이 최신 상태가 아니므로 먼저 다시 읽어 주세요."])
                    }
                    let items = drive["items"] as? [[String: Any]] ?? []
                    context["driveItems"] = items.prefix(100).map { ["id": $0["id"] ?? "", "name": $0["name"] ?? "", "bytes": $0["bytes"] ?? 0, "modified": $0["modified"] ?? "", "mimeType": $0["mimeType"] ?? ""] }
                    if let selected = self.pendingDriveChatContent,
                       selected["remote"] as? String == driveRemote,
                       selected["status"] as? String == "ok",
                       let content = selected["content"] as? String {
                        context["selectedDriveFile"] = ["name": selected["name"] ?? "",
                                                        "path": selected["path"] ?? "",
                                                        "mimeType": selected["mimeType"] ?? "",
                                                        "content": content,
                                                        "readOnly": true]
                    }
                }
                message = "GPT가 현재 후보를 확인하고 있습니다…"
                try Task.checkCancellation()
                let plan = try await ChatGPTPlanAuth.shared.answer(question: question, turns: priorTurns, context: context) { progress in self.message = progress }
                try Task.checkCancellation()
                let planData = try JSONEncoder().encode(plan)
                let rawPlanObject = try JSONSerialization.jsonObject(with: planData) as? [String: Any] ?? [:]
                var planObject = ChatGPTPlanAuth.sanitizeModelPlanMetrics(rawPlanObject)
                let measurement: [String: Any] = [
                    "capturedAt": fresh["capturedAt"] ?? NSNull(),
                    "freeGB": fresh["freeGB"] ?? NSNull(),
                    "goalGB": fresh["goalGB"] ?? NSNull(),
                    "requestGoalGB": context["requestGoalGB"] ?? NSNull(),
                    "requestGoalMeaning": context["requestGoalMeaning"] ?? "final total free-space target",
                    "question": question
                ]
                let encoded = try JSONSerialization.data(withJSONObject: [
                    "answer": planObject,
                    "measurement": measurement
                ], options: [.sortedKeys])
                try Task.checkCancellation()
                var saved = try await runPython(script, action: includeDrive ? "drive-analyse" : "analyse",
                                                input: encoded, timeout: 30, cancellation: cancellation)
                if !includeDrive, let verifiedPlan = saved["analysis"] as? [String: Any] {
                    planObject = verifiedPlan
                }
                if includeDrive {
                    data["driveAnalysis"] = saved["driveAnalysis"]
                    data["drive"] = saved["drive"] ?? fresh["drive"]
                    data["driveRemotes"] = saved["driveRemotes"] ?? fresh["driveRemotes"]
                } else {
                    saved["installedApplications"] = fresh["installedApplications"] ?? []
                    data = saved
                }
                let inventoryWarning = failedAnchorCount > 0
                    ? "\n\n일부 저장소를 시간 안에 확인하지 못해 후보 목록이 불완전합니다(미확인 저장소 \(failedAnchorCount)개). 표시된 후보만 검토하세요."
                    : ""
                let reviewableCandidateCount = min(20, candidates.filter {
                    $0["candidateId"] is String && $0["identity"] is String && $0["path"] is String
                }.count)
                let hasActionableGeneratedCandidate = reviewableCandidateCount > 0
                let appRecommendationCount = chatActionableApplications.count
                // Surface the actual choices beside the conversational answer. A collapsed
                // disclosure made the app report look like a plain GPT reply with no next action.
                generatedCandidateDetailsExpanded = reviewableCandidateCount > 0
                applicationCandidateDetailsExpanded = appRecommendationCount > 0
                let candidateChoiceSummary = includeDrive
                    ? "Drive 목록과 선택한 파일을 읽기 전용으로 검토했습니다."
                    : hasActionableGeneratedCandidate || appRecommendationCount > 0
                    ? "후보 선택지: 캐시 \(reviewableCandidateCount)개 · 앱 \(appRecommendationCount)개. 아래 항목에서 크기와 위험을 확인하세요."
                    : "이번 검사에서 검토 가능한 캐시·앱 후보를 찾지 못했습니다."
                let capacityFeasibilitySummary: String = {
                    guard !includeDrive, requestedIncrementalGB == nil,
                          let currentFree = (fresh["freeGB"] as? NSNumber)?.doubleValue,
                          let savedGoal = (fresh["goalGB"] as? NSNumber)?.doubleValue else { return "" }
                    let goal = requestedAbsoluteGoalGB ?? savedGoal
                    let shortfall = max(0, goal - currentFree)
                    let cacheBytes = candidates.filter {
                        $0["candidateId"] is String && $0["identity"] is String && $0["path"] is String
                            && $0["sharedBlocksPossible"] as? Bool != true
                    }.reduce(Int64(0)) { total, row in
                        total + max(0, (row["allocatedBytes"] as? NSNumber)?.int64Value ?? 0)
                    }
                    var seenApps = Set<String>()
                    let appBytes = self.chatActionableApplications.reduce(Int64(0)) { total, app in
                        guard let id = app["id"] as? String, seenApps.insert(id).inserted else { return total }
                        return total + max(0, (app["allocatedBytesEstimate"] as? NSNumber)?.int64Value ?? 0)
                    }
                    let estimateGB = Double(cacheBytes + appBytes) / 1_000_000_000
                    let gapAfterListed = max(0, shortfall - estimateGB)
                    let goalLabel = requestedAbsoluteGoalGB == nil ? "저장 목표" : "이번 요청의 최종 여유공간 목표"
                    let savedGoalNote = requestedAbsoluteGoalGB != nil && abs(goal - savedGoal) > 0.001
                        ? String(format: " 앱 상단 저장 목표 %.2f GB는 바꾸지 않았습니다.", savedGoal) : ""
                    let shortfallText = shortfall > 0.001
                        ? String(format: "목표까지 %.2f GB 더 필요합니다.", shortfall)
                        : "현재 여유 공간이 이 목표에 도달했습니다."
                    let remainingEstimateNote = gapAfterListed > 0.001
                        ? String(format: " 현재 표시된 선택지만으로도 목표까지 약 %.2f GB가 남습니다.", gapAfterListed)
                        : " 표시 후보 추정 합계가 목표 부족분에 근접하지만 실제 회수는 별도 측정이 필요합니다."
                    let capacityNote = savedGoalNote + remainingEstimateNote
                        + " 실제 회수량은 공유 블록, 앱 휴지통 처리, 동시 쓰기 때문에 달라질 수 있고, 표시 후보만으로 목표가 채워진다고 보장할 수 없습니다."
                    return String(format: "\n\n저장 목표 확인: 분석 시점 여유 %.2f GB · %@ %.2f GB · %@ 이번 검사에서 제시할 수 있는 안전 후보 크기 추정 합계는 캐시 %.2f GB + 앱 %.2f GB = %.2f GB입니다.%@",
                                  currentFree, goalLabel, goal, shortfallText,
                                  Double(cacheBytes) / 1_000_000_000, Double(appBytes) / 1_000_000_000,
                                  estimateGB,
                                  capacityNote)
                }()
                let recoveryTargetGB = requestedIncrementalGB
                let recoveryTargetSummary: String = {
                    guard !includeDrive, let targetGB = recoveryTargetGB else { return "" }
                    let generatedBytes = candidates.filter { candidate in
                        candidate["identity"] is String && candidate["path"] is String
                    }.sorted { ($0["allocatedBytes"] as? NSNumber)?.int64Value ?? 0 > ($1["allocatedBytes"] as? NSNumber)?.int64Value ?? 0 }
                        .prefix(20).reduce(Int64(0)) { total, candidate in
                        total + max(0, (candidate["allocatedBytes"] as? NSNumber)?.int64Value ?? 0)
                    }
                    let applicationBytes = self.chatActionableApplications.reduce(Int64(0)) { total, app in
                        total + max(0, (app["allocatedBytesEstimate"] as? NSNumber)?.int64Value ?? 0)
                    }
                    let cacheGB = Double(generatedBytes) / 1_000_000_000
                    let appGB = Double(applicationBytes) / 1_000_000_000
                    return ChatGPTPlanAuth.incrementalRecoverySummary(
                        currentFreeGB: (fresh["freeGB"] as? NSNumber)?.doubleValue ?? 0,
                        targetGB: targetGB,
                        absoluteGoalGB: (fresh["goalGB"] as? NSNumber)?.doubleValue ?? 0,
                        cacheEstimateGB: cacheGB,
                        applicationEstimateGB: appGB
                    )
                }()
                let strategyBound = (planObject["recoveryStrategy"] as? [String: Any])?["answerBound"] as? Bool ?? false
                let responseSummary = includeDrive
                    ? (planObject["summary"] as? String ?? "선택한 Google Drive 파일을 검토했습니다.")
                    : ChatGPTPlanAuth.storageChatResponseSummary(
                        modelSummary: planObject["summary"] as? String,
                        incrementalRecoverySummary: recoveryTargetGB == nil ? nil : recoveryTargetSummary
                    ) ?? (strategyBound ? "현재 후보와 목표의 차이를 확인하세요." : "공간 분석을 완료했습니다. 앱 측정값과 현재 후보 목록을 확인하세요.")
                let responseNextStep = strategyBound
                    ? (planObject["nextStep"] as? String ?? "큰 경로를 읽기 전용으로 조사하세요.")
                    : includeDrive
                    ? (planObject["nextStep"] as? String ?? "원하는 파일에 대해 채팅으로 질문할 수 있습니다.")
                    : recoveryTargetGB == nil
                    ? (planObject["nextStep"] as? String ?? "표시된 후보에서 이름과 영향을 확인하세요.")
                    : "원하는 앱이나 캐시 이름을 채팅에 입력하거나 아래 카드에서 ‘검토 후 정리/이동’을 선택하세요. 먼저 해당 항목의 이름·크기·영향을 확인하는 카드를 보여드립니다."
                let installedAppRows = (fresh["installedApplications"] as? [[String: Any]] ?? []).prefix(20)
                let installedAppSummary = installedAppRows.isEmpty
                    ? "\n\n설치 앱 인벤토리를 읽지 못해 앱 검토 선택지를 표시할 수 없습니다."
                    : ""
                let chatActionHelp = includeDrive
                    ? "\n\nDrive 파일은 이 질문을 위해 읽기만 했고, 원본을 변경하거나 삭제하지 않았습니다."
                    : "\n\n\(candidateChoiceSummary)\(installedAppSummary)\n이 분석만으로는 파일이나 앱을 이동·삭제하지 않았습니다."
                let answerText = includeDrive
                    ? responseSummary + "\n\n다음 조치: " + responseNextStep + chatActionHelp
                    : responseSummary + capacityFeasibilitySummary + "\n\n다음 조치: " + responseNextStep + inventoryWarning + chatActionHelp
                chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: answerText))
                persistChatTurns()
                message = includeDrive
                    ? "Google Drive 답변 완료 · 선택 파일과 폴더는 읽기만 했습니다."
                    : generatedInventoryAvailable
                    ? (hasActionableGeneratedCandidate || appRecommendationCount > 0 ? "GPT 응답 완료 · 검토 후보의 이름이 표시된 버튼을 사용할 수 있습니다." : "GPT 응답 완료 · 이번 분석에서 안전 검토 후보를 찾지 못했습니다.")
                    : "GPT 응답 완료 · 작업 목록 확인이 지연되어 파일 정리 후보는 표시하지 않았습니다."
                analysisSucceeded = true
            } catch {
                let response = chatAnalysisFailureMessage(error)
                data["analysisRefreshFailed"] = true
                message = response
                chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: response))
                persistChatTurns()
            }
            chatRequestTask = nil
            chatRequestCancellation = nil
            busy = false
            auditActive = false
            setDeveloperOperationActive(false)
            if includeDrive { pendingDriveChatContent = nil }
            if reviewCandidateAfterAnalysis && analysisSucceeded {
                let matches = namedGeneratedCandidateMatches(question)
                if matches.count == 1, let candidateID = matches[0]["candidateId"] as? String {
                    stageGeneratedApproval(question, candidateID: candidateID, appendUserTurn: false)
                } else {
                    let result = matches.isEmpty
                        ? "새 분석에서 요청한 후보를 찾지 못했습니다. 아무것도 정리하지 않았습니다."
                        : "새 분석에서 이름과 일치하는 후보가 여러 개입니다. 아래 경로별 검토 버튼에서 하나를 선택해 주세요. 아무것도 정리하지 않았습니다."
                    chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: result))
                    persistChatTurns()
                    message = result
                }
            }
        }
    }

    func cancelChatAnalysis() {
        guard busy, auditActive, let chatRequestTask else { return }
        message = "분석을 중단하고 있습니다…"
        chatRequestCancellation?.cancel()
        chatRequestTask.cancel()
    }

    private func chatAnalysisFailureMessage(_ error: Error) -> String {
        let detail = error.localizedDescription
        if error is CancellationError || Task.isCancelled {
            return "분석 요청을 중단했습니다. 로컬 파일이나 앱은 정리하지 않았습니다."
        }
        if (error as? URLError)?.code == .timedOut {
            return "분석 응답이 제한 시간 안에 끝나지 않았습니다. 다시 시도할 수 있습니다. 로컬 정리는 실행하지 않았습니다."
        }
        if detail.contains("현재 안전 목록 밖") {
            return "이전 대화의 오래된 후보 정보가 현재 검사 목록과 섞여 분석을 차단했습니다. 현재 후보만 다시 읽어 분석해 주세요. 로컬 정리는 실행하지 않았습니다."
        }
        return "요청을 완료하지 못했습니다. 로컬 정리는 실행하지 않았습니다.\n" + detail
    }

    func startQAChatFailure(timeout: Bool) {
        guard qaChatHarnessEnabled, !busy else { return }
        let question = timeout ? "[QA 모의] 분석 시간 초과 복구" : "[QA 모의] 분석 중단 복구"
        chatTurns.append(SpaceKeeperChatTurn(role: "user", content: question))
        persistChatTurns()
        busy = true
        auditActive = true
        setDeveloperOperationActive(true)
        message = timeout ? "QA 모의 · 시간 초과를 재현하고 있습니다…" : "QA 모의 · 분석 중입니다. 중단 버튼을 눌러 주세요."
        chatRequestCancellation = ProcessCancellation()
        chatRequestTask = Task { [weak self] in
            guard let self else { return }
            do {
                try await Task.sleep(nanoseconds: timeout ? 900_000_000 : 300_000_000_000)
                if timeout { throw URLError(.timedOut) }
            } catch {
                let response = self.chatAnalysisFailureMessage(error)
                self.data["analysisRefreshFailed"] = true
                self.message = response
                self.chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: response))
                self.persistChatTurns()
                self.chatRequestTask = nil
                self.chatRequestCancellation = nil
                self.busy = false
                self.auditActive = false
                self.setDeveloperOperationActive(false)
            }
        }
    }

    func submitStorageChat(_ text: String) {
        let input = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if ChatGPTPlanAuth.isNaturalApprovalCancellation(input),
           (pendingChatArtifactName != nil || pendingChatApplicationRemoval != nil || pendingChatApprovalCandidateID != nil) {
            chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input))
            if pendingChatArtifactName != nil { cancelChatArtifactApproval() }
            else if pendingChatApplicationRemoval != nil { cancelChatApplicationRemoval() }
            else { cancelPendingGeneratedApproval() }
            return
        }
        if pendingChatArtifactName != nil {
            if isFinalNaturalArtifactApproval(input), let name = pendingChatArtifactName {
                pendingChatArtifactName = nil
                approveArtifactFromChat(input, name: name)
            } else {
                rejectChatAction(input, reason: "산출물 검토 카드가 열려 있습니다. 마지막 ‘이 산출물만 정리’를 누르거나 ‘취소’를 선택해 주세요.")
            }
            return
        }
        if pendingChatApplicationRemoval != nil {
            if isFinalNaturalApplicationRemoval(input) {
                confirmChatApplicationRemoval()
            } else if applicationNamedForReview(input) != nil {
                rejectChatAction(input, reason: "앱 이름과 이동 여부를 확인해 주세요. 대화 카드의 ‘이 앱만 휴지통으로 이동’을 누르기 전에는 앱을 옮기지 않습니다.")
            } else {
                rejectChatAction(input, reason: "앱 검토 카드가 열려 있습니다. 앱을 옮기려면 마지막 확인 버튼을 누르고, 취소하려면 카드의 ‘취소’를 선택해 주세요.")
            }
            return
        }
        if pendingChatApprovalCandidateID != nil {
            if isFinalNaturalGeneratedApproval(input) {
                confirmPendingGeneratedApproval(input: input)
            } else if isNaturalGeneratedApproval(input) {
                rejectChatAction(input, reason: "후보 정보를 확인해 주세요. 아래 카드의 ‘이 후보만 정리’를 누르거나, 채팅에 ‘이 후보만 정리’라고 입력해야 실행됩니다. 지금은 아직 정리하지 않았습니다.")
            } else {
                requestGPT(input)
            }
            return
        }
        if ChatGPTPlanAuth.hasNaturalStorageReviewIntent(input),
           (!analysisFreshForChatApproval || !generatedReviewFresh) {
            let namesGeneratedCandidate = !hasRecognizedApplicationMention(input)
                && !namedGeneratedCandidateMatches(input).isEmpty
            requestGPT(input, reviewCandidateAfterAnalysis: namesGeneratedCandidate)
            return
        }
        if let name = namedArtifactForReview(input) {
            stageArtifactApproval(input, name: name)
            return
        }
        if isNaturalGeneratedApproval(input) {
            stageNaturalGeneratedApproval(input)
            return
        }
        let namedCandidates = namedGeneratedCandidateMatches(input)
        let choiceCandidates = namedGeneratedCandidateChoiceMatches(input)
        let reviewCandidates = choiceCandidates.isEmpty ? namedCandidates : choiceCandidates
        if hasNamedGeneratedReviewIntent(input), reviewCandidates.count > 1 {
            generatedCandidateDetailsExpanded = true
            let choices = reviewCandidates.compactMap { candidate -> String? in
                guard let path = candidate["path"] as? String else { return nil }
                return "• \((path as NSString).lastPathComponent) · \((path as NSString).deletingLastPathComponent)"
            }.joined(separator: "\n")
            rejectChatAction(input, reason: "이 이름과 일치하는 후보가 여러 개입니다. 아래 경로 중 원하는 항목의 ‘검토 후 정리’를 누르거나, 더 구체적인 후보 이름을 입력해 주세요. 아직 정리하지 않았습니다.\n\(choices)")
            return
        }
        if reviewCandidates.count == 1, hasNamedGeneratedReviewIntent(input) {
            stageNaturalGeneratedApproval(input)
            return
        }
        if ChatGPTPlanAuth.hasNaturalStorageReviewIntent(input),
           hasRecognizedApplicationMention(input),
           hasNamedApplicationReviewIntent(input) {
            let matches = namedApplicationsForReview(input)
            if matches.count == 1, let selectionID = matches[0]["selectionId"] as? String {
                stageApplicationRemovalFromChat(selectionID: selectionID, input: input)
            } else if matches.count > 1 {
                let names = matches.compactMap { $0["name"] as? String }.joined(separator: " · ")
                rejectChatAction(input, reason: "앱 이름이 여러 선택지와 일치합니다: \(names). 아래 앱 카드에서 원하는 항목의 ‘검토 후 이동’을 누르세요. 아직 앱은 옮기지 않았습니다.")
            } else {
                let requestedName = recognizedApplicationName(in: input) ?? "요청한 앱"
                let installedApp = installedApplicationForReview(canonicalName: requestedName)
                let explanation = ChatGPTPlanAuth.applicationReviewExclusionReason(
                    app: installedApp,
                    requestedName: requestedName,
                    context: data,
                    displayedApplicationIDs: Set(chatActionableApplications.compactMap { $0["id"] as? String })
                )
                rejectChatAction(input, reason: "\(explanation) 이번 요청으로 앱을 옮기지 않았습니다.")
            }
            return
        }
        if ChatGPTPlanAuth.hasExplicitSavedStorageGoalChange(input) {
            guard !busy else {
                message = "현재 작업이 끝난 뒤 저장 목표 변경을 다시 요청해 주세요."
                return
            }
            chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input))
            persistChatTurns()
            guard let goal = ChatGPTPlanAuth.explicitSavedStorageGoalGB(in: input) else {
                rejectChatAction(input, reason: "저장 목표 변경 요청을 확인했지만 값이 모호하거나 범위를 벗어났습니다. 저장할 총 여유 공간 목표를 1~10000GB 범위의 값 하나로 지정해 주세요.", appendUserTurn: false)
                return
            }
            run("set-goal", name: String(format: "%g", goal), chatGoalRequest: true)
            return
        }
        requestGPT(input)
    }

    private func rejectChatAction(_ input: String, reason: String, appendUserTurn: Bool = true) {
        if appendUserTurn { chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input)) }
        chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: reason))
        persistChatTurns()
        message = "실행하지 않았습니다. 화면에 표시된 후보와 안내를 확인해 주세요."
    }

    private func isNaturalGeneratedApproval(_ input: String) -> Bool {
        let normalized = input.lowercased().filter { !$0.isWhitespace && !$0.isPunctuation }
        return ["정리승인", "후보검토", "이후보검토", "정리후보검토"].contains(normalized)
    }

    private func containsNegatedAction(_ normalized: String) -> Bool {
        ["말고", "하지않", "않고", "않은", "아니", "하지마", "금지", "dont", "never", "not"].contains(where: normalized.contains)
    }

    private func hasNamedGeneratedReviewIntent(_ input: String) -> Bool {
        ChatGPTPlanAuth.hasNaturalStorageReviewIntent(input)
    }

    private func namedGeneratedCandidateMatches(_ input: String) -> [[String: Any]] {
        let listed = listedGeneratedCandidatePaths()
        let matches = ChatGPTPlanAuth.mostSpecificNamedCandidateIDs(input: input, candidates: listed)
        return matches.compactMap { id in listed.first(where: { $0["candidateId"] as? String == id }) }
    }

    private func namedGeneratedCandidateChoiceMatches(_ input: String) -> [[String: Any]] {
        let listed = listedGeneratedCandidatePaths()
        let matches = ChatGPTPlanAuth.namedCandidateIDsForChoiceRequest(input: input, candidates: listed)
        return matches.compactMap { id in listed.first(where: { $0["candidateId"] as? String == id }) }
    }

    private func listedGeneratedCandidatePaths() -> [[String: Any]] {
        let candidates = (data["generatedReview"] as? [String: Any])?["items"] as? [[String: Any]] ?? []
        return currentGeneratedRecommendations.compactMap { recommendation -> [String: Any]? in
            guard let candidateID = recommendation["candidateId"] as? String,
                  let candidate = candidates.first(where: { $0["candidateId"] as? String == candidateID }),
                  let path = candidate["path"] as? String else { return nil }
            return ["candidateId": candidateID, "path": path]
        }
    }

    private func namedGeneratedCandidateIDs(_ input: String) -> [String] {
        namedGeneratedCandidateMatches(input).compactMap { $0["candidateId"] as? String }
    }

    private func applicationNamedForReview(_ input: String) -> [String: Any]? {
        let matches = namedApplicationsForReview(input)
        return matches.count == 1 ? matches.first : nil
    }

    private func namedApplicationsForReview(_ input: String) -> [[String: Any]] {
        let normalized = input.lowercased().filter { !$0.isWhitespace && !$0.isPunctuation }
        let aliases: [(String, [String])] = [
            ("photoshop", ["photoshop", "포토샵"]), ("premierepro", ["premierepro", "premiere", "프리미어프로"]),
            ("logicpro", ["logicpro", "로직프로"]), ("mediaencoder", ["mediaencoder", "미디어인코더"])
        ]
        return chatActionableApplications.filter { app in
            let name = (app["name"] as? String ?? "").lowercased()
                .filter { !$0.isWhitespace && !$0.isPunctuation }
            return (name.count >= 4 && normalized.contains(name)) || aliases.contains { key, values in
                values.contains(where: normalized.contains) && name.contains(key)
            }
        }
    }

    private func hasRecognizedApplicationMention(_ input: String) -> Bool {
        let normalized = input.lowercased().filter { !$0.isWhitespace && !$0.isPunctuation }
        let aliases = ["photoshop", "포토샵", "premierepro", "premiere", "프리미어프로",
                       "logicpro", "로직프로", "mediaencoder", "미디어인코더"]
        if aliases.contains(where: normalized.contains) { return true }
        return (data["installedApplications"] as? [[String: Any]] ?? []).contains { app in
            let name = (app["name"] as? String ?? "").lowercased().filter { !$0.isWhitespace && !$0.isPunctuation }
            return name.count >= 4 && normalized.contains(name)
        }
    }

    private func hasNamedApplicationReviewIntent(_ input: String) -> Bool {
        let installedNames = (data["installedApplications"] as? [[String: Any]] ?? [])
            .compactMap { $0["name"] as? String }
        let knownAliases = ["Photoshop", "포토샵", "Premiere Pro", "Premiere", "프리미어프로",
                            "Logic Pro", "로직프로", "Media Encoder", "미디어인코더"]
        return ChatGPTPlanAuth.hasNamedApplicationReviewIntent(
            input, applicationNames: installedNames + knownAliases
        )
    }

    private func recognizedApplicationName(in input: String) -> String? {
        let normalized = input.lowercased().filter { !$0.isWhitespace && !$0.isPunctuation }
        let aliases: [(String, String)] = [("photoshop", "Photoshop"), ("포토샵", "Photoshop"),
                                          ("premierepro", "Premiere Pro"), ("premiere", "Premiere Pro"),
                                          ("프리미어프로", "Premiere Pro"), ("logicpro", "Logic Pro"),
                                          ("로직프로", "Logic Pro"), ("mediaencoder", "Media Encoder"),
                                          ("미디어인코더", "Media Encoder")]
        if let alias = aliases.first(where: { normalized.contains($0.0) }) { return alias.1 }
        return (data["installedApplications"] as? [[String: Any]] ?? []).first { app in
            let name = app["name"] as? String ?? ""
            return name.count >= 4 && normalized.contains(name.lowercased().filter { !$0.isWhitespace && !$0.isPunctuation })
        }?["name"] as? String
    }

    private func installedApplicationForReview(canonicalName: String) -> [String: Any]? {
        let normalizedRequest = canonicalName.lowercased().filter { $0.isLetter || $0.isNumber }
        guard normalizedRequest.count >= 4 else { return nil }
        return (data["installedApplications"] as? [[String: Any]] ?? []).first { app in
            let normalizedName = (app["name"] as? String ?? "").lowercased()
                .filter { $0.isLetter || $0.isNumber }
            return normalizedName.contains(normalizedRequest)
        }
    }

    func stageApplicationRemovalFromChat(selectionID: String, input: String = "앱 후보 검토") {
        guard !busy, applicationInventoryFresh,
              let app = selectableApplications.first(where: { $0["selectionId"] as? String == selectionID }),
              app["bundleId"] as? String != nil else {
            rejectChatAction(input, reason: "이 앱은 최신 로컬 설치 목록의 제거 검토 대상으로 확인되지 않았습니다. 이번 요청에서는 앱을 옮기지 않았습니다.")
            return
        }
        if let issue = applicationRemovalContractIssue(app) {
            rejectChatAction(input, reason: issue)
            return
        }
        pendingChatApplicationRemoval = [app]
        chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input))
        chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "앱 이름과 영향, 휴지통 이동 여부를 확인하는 카드가 열렸습니다. 마지막 ‘이 앱만 휴지통으로 이동’을 누르기 전에는 아무것도 옮기지 않습니다."))
        persistChatTurns()
        message = "앱 검토 대기 · 최종 확인 전에는 이동하지 않습니다."
    }

    func cancelChatApplicationRemoval() {
        guard pendingChatApplicationRemoval != nil else { return }
        pendingChatApplicationRemoval = nil
        chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "취소했습니다. 앱은 휴지통으로 옮기지 않았습니다."))
        persistChatTurns()
        message = "취소됨 · 앱을 옮기지 않았습니다."
    }

    func confirmChatApplicationRemoval() {
        guard let selected = pendingChatApplicationRemoval, !selected.isEmpty else { return }
        pendingChatApplicationRemoval = nil
        performApplicationRemoval(selected)
    }

    private func isFinalNaturalApplicationRemoval(_ input: String) -> Bool {
        ChatGPTPlanAuth.isContextualStorageApproval(input)
    }

    private func isFinalNaturalGeneratedApproval(_ input: String) -> Bool {
        ChatGPTPlanAuth.isContextualStorageApproval(input)
    }

    private func stageNaturalGeneratedApproval(_ input: String) {
        guard !busy, analysisFreshForChatApproval, generatedReviewFresh else {
            rejectChatAction(input, reason: "최신 측정·후보를 확인할 수 없어 정리하지 않았습니다. 먼저 채팅에서 다시 분석해 주세요.")
            return
        }
        let soleCandidateID = currentGeneratedRecommendations.count == 1
            ? currentGeneratedRecommendations.first?["candidateId"] as? String
            : nil
        let candidateID = ChatGPTPlanAuth.generatedApprovalCandidateID(
            input: input, candidates: listedGeneratedCandidatePaths(), soleCandidateID: soleCandidateID)
        guard let candidateID else {
            if currentGeneratedRecommendations.isEmpty {
                rejectChatAction(input, reason: "현재 안전 검사와 AI 검토를 통과한 정리 후보가 없어 확인 카드를 열 수 없습니다. 먼저 채팅에서 안전 후보를 다시 분석해 주세요. 이번 요청으로 파일이나 앱은 정리하지 않았습니다.")
                return
            }
            rejectChatAction(input, reason: "후보가 여러 개라 항목을 지정해 주세요. 채팅에 후보 이름을 포함해 ‘정리해줘’라고 입력하거나 해당 카드의 ‘검토 후 정리’를 누를 수 있습니다. 아직 정리하지 않았습니다.")
            return
        }
        stageGeneratedApproval(input, candidateID: candidateID)
    }

    func stageGeneratedApprovalFromCard(candidateID: String) {
        stageGeneratedApproval("후보 검토 요청", candidateID: candidateID)
    }

    private func stageGeneratedApproval(_ input: String, candidateID: String, appendUserTurn: Bool = true) {
        guard candidateID.range(of: "^[A-Fa-f0-9]{16}$", options: .regularExpression) != nil,
              !busy, analysisFreshForChatApproval, generatedReviewFresh,
              currentGeneratedRecommendations.contains(where: { $0["candidateId"] as? String == candidateID }) else {
            rejectChatAction(input, reason: "최신 추천과 재검사가 일치하지 않아 후보를 열지 않았습니다. 다시 분석해 주세요.",
                             appendUserTurn: appendUserTurn)
            return
        }
        pendingChatApprovalCandidateID = candidateID
        if appendUserTurn { chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input)) }
        chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "후보를 확인했습니다. 아래 카드에서 예상 용량과 영향을 검토한 뒤 ‘이 후보만 정리’를 눌러야 실행됩니다. 지금은 아직 아무것도 정리하지 않았습니다."))
        persistChatTurns()
        message = "후보 검토 대기 · 최종 확인 전에는 정리하지 않습니다."
    }

    func cancelPendingGeneratedApproval() {
        guard let candidateID = pendingChatApprovalCandidateID else { return }
        let candidate = ((data["generatedReview"] as? [String: Any])?["items"] as? [[String: Any]])?
            .first { $0["candidateId"] as? String == candidateID }
        let path = candidate?["path"] as? String ?? ""
        let name = (candidate?["name"] as? String).flatMap { $0.isEmpty ? nil : $0 }
            ?? URL(fileURLWithPath: path).lastPathComponent
        let estimate = (candidate?["allocatedBytes"] as? NSNumber)?.int64Value ?? 0
        pendingChatApprovalCandidateID = nil
        chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "취소했습니다. 후보는 정리하지 않았습니다."))
        persistChatTurns()
        message = "취소됨 · 아무것도 정리하지 않았습니다."
        if !name.isEmpty {
            run("record-chat-action", name: name, actionType: "generated-cache-cleanup",
                actionStatus: "cancelled", estimateBytes: estimate)
        }
    }

    func confirmPendingGeneratedApproval(input: String = "이 후보만 정리") {
        guard let candidateID = pendingChatApprovalCandidateID else { return }
        pendingChatApprovalCandidateID = nil
        approveGeneratedFromChat(input, candidateID: candidateID)
    }

    private func approveGeneratedFromChat(_ input: String, candidateID: String) {
        guard candidateID.range(of: "^[A-Fa-f0-9]{16}$", options: .regularExpression) != nil,
              !busy, analysisFreshForChatApproval, generatedReviewFresh,
              currentGeneratedRecommendations.contains(where: { $0["candidateId"] as? String == candidateID }) else {
            rejectChatAction(input, reason: "정리하지 않았습니다. 이 후보가 현재 안전 목록에서 확인되지 않거나 측정이 오래됐습니다. 최신 상태를 다시 분석해 주세요.")
            return
        }
        chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input))
        persistChatTurns()
        run("ai-generated-clean", confirmed: true, candidateID: candidateID)
    }

    private func approveArtifactFromChat(_ input: String, name: String) {
        guard !name.isEmpty, name.count <= 255, !name.contains("/"), !name.contains("\\"),
              !busy, analysisFreshForChatApproval,
              eligibleNames.contains(name),
              recommendations.contains(where: { $0["name"] as? String == name && $0["action"] as? String == "cleanup" }) else {
            rejectChatAction(input, reason: "등록 산출물을 정리하지 않았습니다. 이름이 현재 GPT 정리 권고·최신 검사와 일치하지 않거나 분석이 오래됐습니다. 채팅으로 다시 분석하세요.")
            return
        }
        chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input))
        persistChatTurns()
        run("cleanup", name: name)
    }

    func stageArtifactApproval(_ input: String, name: String) {
        guard !busy, analysisFreshForChatApproval, eligibleNames.contains(name),
              recommendations.contains(where: { $0["name"] as? String == name && $0["action"] as? String == "cleanup" }) else {
            rejectChatAction(input, reason: "이 항목은 최신 분석에서 정리 가능한 산출물로 확인되지 않았습니다. 아무것도 정리하지 않았습니다.")
            return
        }
        pendingChatArtifactName = name
        chatTurns.append(SpaceKeeperChatTurn(role: "user", content: input))
        chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "산출물 이름과 사유를 확인하는 카드가 열렸습니다. 마지막 ‘이 산출물만 정리’를 누르기 전에는 실행하지 않습니다."))
        persistChatTurns()
        message = "산출물 검토 대기 · 최종 확인 전에는 정리하지 않습니다."
    }

    func cancelChatArtifactApproval() {
        guard pendingChatArtifactName != nil else { return }
        pendingChatArtifactName = nil
        chatTurns.append(SpaceKeeperChatTurn(role: "assistant", content: "취소했습니다. 산출물은 정리하지 않았습니다."))
        persistChatTurns()
        message = "취소됨 · 산출물을 정리하지 않았습니다."
    }

    private func isFinalNaturalArtifactApproval(_ input: String) -> Bool {
        ChatGPTPlanAuth.isContextualStorageApproval(input)
    }

    func confirmChatArtifactApproval() {
        guard let name = pendingChatArtifactName else { return }
        pendingChatArtifactName = nil
        approveArtifactFromChat("이 산출물만 정리", name: name)
    }

    private func namedArtifactForReview(_ input: String) -> String? {
        let normalized = input.lowercased().filter { !$0.isWhitespace && !$0.isPunctuation }
        guard !containsNegatedAction(normalized),
              ["정리해줘", "정리해주세요", "삭제해줘", "지워줘", "정리승인"].contains(where: normalized.contains) else { return nil }
        let matches = eligibleNames.filter { name in
            let normalizedName = name.lowercased().filter { !$0.isWhitespace && !$0.isPunctuation }
            return normalizedName.count >= 4 && normalized.contains(normalizedName)
                && recommendations.contains(where: { $0["name"] as? String == name && $0["action"] as? String == "cleanup" })
        }
        return matches.count == 1 ? matches.first : nil
    }

    private func runPython(_ script: String, action: String, input: Data? = nil, name: String? = nil,
                           remote: String? = nil,
                           refresh: Bool = false,
                           timeout: TimeInterval? = nil,
                           cancellation: ProcessCancellation? = nil) async throws -> [String: Any] {
        let environment = backendEnvironment()
        return try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .utility).async {
                let arguments = [action] + (name.map { ["--name", $0] } ?? [])
                    + (remote.map { ["--remote", $0] } ?? [])
                    + (refresh ? ["--refresh"] : [])
                do {
                    let bytes: Data
                    let status: Int32
                    if let timeout {
                        let result = try BoundedProcess.run(script: script, arguments: arguments,
                                                            timeout: timeout, environment: environment,
                                                            input: input, cancellation: cancellation)
                        bytes = result.output
                        status = result.terminationStatus
                    } else {
                        let process = Process(), output = Pipe(), source = Pipe()
                        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
                        process.arguments = ["-B", script] + arguments
                        process.environment = environment
                        process.standardOutput = output
                        process.standardError = output
                        if input != nil { process.standardInput = source }
                        try process.run()
                        if let input { source.fileHandleForWriting.write(input); source.fileHandleForWriting.closeFile() }
                        else { try? source.fileHandleForWriting.close() }
                        bytes = output.fileHandleForReading.readDataToEndOfFile()
                        process.waitUntilExit()
                        status = process.terminationStatus
                    }
                    guard let result = try JSONSerialization.jsonObject(with: bytes) as? [String: Any] else { throw NSError(domain: "SpaceKeeper", code: 1) }
                    if let error = result["error"] as? String { throw NSError(domain: "SpaceKeeper", code: 2, userInfo: [NSLocalizedDescriptionKey: error]) }
                    guard status == 0 else { throw NSError(domain: "SpaceKeeper", code: Int(status), userInfo: [NSLocalizedDescriptionKey: "Space Keeper 조사 명령이 오류 코드 \(status)로 종료되었습니다."]) }
                    continuation.resume(returning: result)
                } catch { continuation.resume(throwing: error) }
            }
        }
    }

    private func backendEnvironment() -> [String: String] {
        var environment = ProcessInfo.processInfo.environment
        guard Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDevMode") as? Bool == true,
              let root = Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDeveloperRoot") as? String,
              !root.isEmpty else {
            environment.removeValue(forKey: "SPACEKEEPER_STATE_DIR")
            environment.removeValue(forKey: "SPACEKEEPER_GUARD_STATE")
            return environment
        }
        let state = URL(fileURLWithPath: root, isDirectory: true)
            .appendingPathComponent("state", isDirectory: true)
        environment["SPACEKEEPER_STATE_DIR"] = state.path
        environment["SPACEKEEPER_GUARD_STATE"] = state.appendingPathComponent("storage-guard/state.json").path
        return environment
    }

    private func setDeveloperOperationActive(_ active: Bool) {
        SingleInstanceGuard.setOperationActive(active)
        guard Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDevMode") as? Bool == true,
              let root = Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDeveloperRoot") as? String,
              !root.isEmpty else { return }
        let marker = URL(fileURLWithPath: root, isDirectory: true)
            .appendingPathComponent("output/.spacekeeper-dev-operation")
        if active {
            try? "\(ProcessInfo.processInfo.processIdentifier)\n".write(to: marker, atomically: true, encoding: .utf8)
        } else {
            try? FileManager.default.removeItem(at: marker)
        }
    }
    func confirmResumeTask(_ task: [String: String]) {
        guard let key = task["task"], let owner = task["owner"],
              UUID(uuidString: owner) != nil, ["active", "partial"].contains(task["state"] ?? "") else { return }
        let alert = NSAlert()
        alert.messageText = "이 Codex 작업을 원래 대화에서 이어갈까요?"
        alert.informativeText = (task["title"]?.isEmpty == false ? task["title"]! : key) +
            "\n상태 · " + (task["state"] ?? "") + "\n다음 · " + (task["next"] ?? "") +
            "\n저장소 · " + (task["repo"] ?? "") +
            "\n\n원래 Codex 대화 하나만 이어갑니다. Gemini 브라우저 작업이나 다른 작업을 자동 재시도하지 않습니다."
        alert.addButton(withTitle: "원래 Codex 대화 이어가기")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("resume-task", name: key) }
    }
    func confirmRetirement(_ item: [String: Any]) {
        guard let id = item["id"] as? String, let kind = item["kind"] as? String,
              ["device", "runtime"].contains(kind) else { return }
        let alert = NSAlert()
        alert.messageText = kind == "device" ? "이 시뮬레이터와 앱 데이터를 삭제할까요?" : "이 런타임을 삭제할까요?"
        alert.informativeText = (item["name"] as? String ?? "") + "\n" + id + "\n\n시뮬레이터 속 앱·테스트 데이터는 복구되지 않습니다. 런타임은 다시 다운로드해야 합니다. 실물 기기·소스·클라우드 원본은 대상이 아닙니다. 지금 선택한 한 대상만 사용 상태를 재검사한 뒤 삭제합니다."
        alert.addButton(withTitle: "이번 대상만 승인·삭제")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn {
            run("retire-" + kind, name: id, confirmed: true)
        }
    }
    func openDriveDownloadRemovalInFinder(_ item: [String: Any]) {
        guard let path = item["path"] as? String,
              let bytes = (item["bytes"] as? NSNumber)?.int64Value,
              bytes > 0,
              let scan = data["recoveryScan"] as? [String: Any],
              (scan["incomplete"] as? Bool) != true,
              isRecentRecoveryScan(scan),
              let candidates = scan["drive"] as? [[String: Any]],
              candidates.contains(where: {
                  ($0["path"] as? String) == path && ($0["bytes"] as? NSNumber)?.int64Value == bytes
              }) else {
            message = "최신의 완전한 회수 스캔에서 이 Drive 항목을 확인하지 못했습니다. 다시 스캔하세요."
            return
        }
        let cloudStorage = URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent("Library/CloudStorage", isDirectory: true).standardizedFileURL
        let target = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
        let components = target.pathComponents
        guard components.starts(with: cloudStorage.pathComponents),
              components.count > cloudStorage.pathComponents.count + 1,
              components.dropFirst(cloudStorage.pathComponents.count).first?.hasPrefix("GoogleDrive-") == true,
              (try? target.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink) != true,
              FileManager.default.fileExists(atPath: target.path) else {
            message = "확인된 Google Drive 로컬 항목이 아니어서 다운로드를 제거하지 않았습니다."
            return
        }
        let alert = NSAlert()
        alert.messageText = "Finder에서 Drive 항목을 열까요?"
        alert.informativeText = "\(item["name"] as? String ?? target.lastPathComponent)\n로컬 할당 추정 \(String(format: "%.2f", Double(bytes) / 1_000_000_000)) GB\n\nmacOS가 Space Keeper의 직접 제거 요청을 거부했습니다. Finder에서 이 항목을 선택한 다음 Google Drive의 ‘다운로드 제거’를 선택해 주세요. 이 동작은 로컬 다운로드만 비우고 클라우드 원본은 유지합니다. 동기화되지 않은 변경이나 오프라인 유지 항목은 Google Drive가 거부할 수 있습니다."
        alert.addButton(withTitle: "Finder에서 항목 선택")
        alert.addButton(withTitle: "취소")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        NSWorkspace.shared.activateFileViewerSelecting([target])
        message = "Finder에서 항목 열기를 요청했습니다. Google Drive의 ‘다운로드 제거’를 선택한 뒤, 최신 스캔으로 실제 회수 여부를 확인하세요."
    }
    private func isRecentRecoveryScan(_ scan: [String: Any]) -> Bool {
        guard let observedAt = scan["observedAt"] as? String else { return false }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let observedDate = formatter.date(from: observedAt) ?? ISO8601DateFormatter().date(from: observedAt)
        guard let observedDate else { return false }
        let age = Date().timeIntervalSince(observedDate)
        return age >= 0 && age <= 6 * 60 * 60
    }
    func setApplicationSelected(_ selectionId: String, selected: Bool) {
        guard selectableApplications.contains(where: { $0["selectionId"] as? String == selectionId }) else { return }
        if selected { selectedApplicationIDs.insert(selectionId) }
        else { selectedApplicationIDs.remove(selectionId) }
    }
    func confirmSelectedApplicationRemoval() {
        let selected = selectableApplications.filter { selectedApplicationIDs.contains($0["selectionId"] as? String ?? "") }
        guard !selected.isEmpty, selected.count == selectedApplicationIDs.count else { return }
        pendingApplicationRemoval = selected
    }
    func cancelSelectedApplicationRemoval() {
        pendingApplicationRemoval = nil
        selectedApplicationIDs.removeAll()
    }
    func performSelectedApplicationRemoval() {
        guard let selected = pendingApplicationRemoval, !selected.isEmpty else { return }
        pendingApplicationRemoval = nil
        selectedApplicationIDs.removeAll()
        performApplicationRemoval(selected)
    }
    private func performApplicationRemoval(_ selected: [[String: Any]]) {
        let identities: [[String: Any]] = selected.map { app in
            ["selectionId": app["selectionId"] ?? "", "id": app["id"] ?? "", "name": app["name"] ?? "",
             "version": app["version"] ?? NSNull(), "identityToken": app["identityToken"] ?? "",
             "developerTeamId": app["developerTeamId"] ?? "",
             "ownershipEvidence": app["ownershipEvidence"] ?? "signature-unverified",
             "allocatedBytesEstimate": app["allocatedBytesEstimate"] ?? NSNull()]
        }
        guard JSONSerialization.isValidJSONObject(identities),
              let data = try? JSONSerialization.data(withJSONObject: identities),
              let json = String(data: data, encoding: .utf8) else { return }
        run("retire-applications", confirmed: true, applicationSelectionJSON: json)
    }
    func confirmColdArchive() {
        let alert = NSAlert()
        alert.messageText = "Codex 보관 대화를 무손실 압축 보관할까요?"
        alert.informativeText = "압축 보관 중에는 Codex에서 바로 열 수 없습니다. 이 화면에서 ‘원문 복원’을 누른 뒤 Codex에서 열어야 합니다. 원문 SHA256과 복원 결과를 검증한 사본만 적용하며, 새로 보관된 대화도 폴더 변경 시 같은 방식으로 압축합니다. 복원한 대화는 자동 재압축하지 않습니다."
        alert.addButton(withTitle: "복원 방식을 이해하고 압축 적용")
        alert.addButton(withTitle: "원문 유지")
        if alert.runModal() == .alertFirstButtonReturn { run("codex-archive-activate", confirmed: true) }
    }
    func confirmVerifiedRecovery(_ item: [String: Any]) {
        guard let id = item["id"] as? String, let path = item["path"] as? String else { return }
        let alert = NSAlert()
        alert.messageText = "선택한 한 항목의 공간을 회수할까요?"
        alert.informativeText = path + "\n작업·열린 파일·변경 여부를 다시 검사합니다. 통합된 작업트리는 브랜치와 복구 태그를 남깁니다. 캐시는 최신 업데이트 또는 동일한 다운로드 사본을 보존합니다. 실제 여유 공간으로 결과를 검증하며 목표가 충족되면 실행하지 않습니다."
        alert.addButton(withTitle: "이 항목만 회수")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("verified-recovery-apply", name: id, confirmed: true) }
    }
    func confirmWorktreeRetirement(_ path: String) {
        let alert = NSAlert()
        alert.messageText = "통합 완료 작업트리의 중복 체크아웃을 회수할까요?"
        alert.informativeText = path + "\n기준 소스에 모두 포함되고, 미커밋·미추적·Git 제외 파일·활성 작업·열린 파일이 없는지 다시 검사합니다. 브랜치와 커밋은 보존합니다."
        alert.addButton(withTitle: "이 작업트리 회수")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("retire-worktree", name: path, confirmed: true) }
    }
    func confirmGenerated(_ path: String) {
        let alert = NSAlert()
        alert.messageText = "재생성 가능한 캐시를 정리할까요?"
        alert.informativeText = path + "\n빌드·파일 사용 여부와 변경 여부를 다시 검사한 뒤 영구 삭제합니다. 이후 빌드나 의존성 다운로드가 다시 필요할 수 있습니다."
        alert.addButton(withTitle: "검사 후 삭제")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("generated-clean", name: path) }
    }
    func confirmAIGenerated(_ candidateID: String) {
        guard let item = ((data["generatedReview"] as? [String: Any])?["items"] as? [[String: Any]])?.first(where: { $0["candidateId"] as? String == candidateID }), let path = item["path"] as? String else { return }
        let alert = NSAlert()
        let size = ByteCountFormatter.string(fromByteCount: (item["allocatedBytes"] as? NSNumber)?.int64Value ?? 0, countStyle: .file)
        let impact = item["impact"] as? String ?? "다음 빌드·다운로드 영향은 확인되지 않았습니다."
        let rebuild = item["rebuild"] as? String ?? "재생성 방법을 확인할 수 없습니다."
        alert.messageText = "이 생성 캐시를 영구 삭제할까요?"
        alert.informativeText = "항목: \(path)\n종류: \(item["kind"] as? String ?? "생성 캐시") · 예상 크기: \(size)\n예상 영향: \(impact)\n재생성: \(rebuild)\n\n승인하면 이 경로 하나만 현재 사용 여부와 식별값을 다시 검사한 뒤 영구 삭제합니다. 다른 앱·파일은 건드리지 않습니다. APFS 공유 블록과 동시 쓰기 때문에 실제 여유 공간 증가는 예상 크기와 다를 수 있습니다. 재검사가 실패하면 삭제하지 않습니다."
        alert.addButton(withTitle: "이 항목 영구 삭제 승인")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("ai-generated-clean", confirmed: true, candidateID: candidateID) }
    }
    func confirmCleanup(_ name: String) {
        let alert = NSAlert()
        alert.messageText = "등록 산출물을 정리할까요?"
        alert.informativeText = "\(name)\nAI가 정리를 권고한 임시 생성물입니다. 사용 여부와 보존 기한을 다시 확인한 뒤 영구 삭제합니다."
        alert.addButton(withTitle: "검사 후 정리")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("cleanup", name: name) }
    }
    func confirmIntegrate(_ plan: [String: Any]) {
        guard plan["status"] as? String == "ready", let path = plan["path"] as? String else { return }
        let alert = NSAlert()
        alert.messageText = "별도 브랜치에 통합 커밋을 만들까요?"
        alert.informativeText = "원본: \(plan["sourceRef"] as? String ?? "")\n기준: \(plan["targetRef"] as? String ?? "")\n\n원본 이력을 보존하는 병합 커밋 하나를 만듭니다. 기준 브랜치와 파일은 바꾸지 않습니다. 충돌·미커밋 변경·활성 소유권이 있으면 중단합니다. 빌드와 동작 검증 전에는 통합 후보입니다."
        alert.addButton(withTitle: "통합 후보 생성")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("integrate", name: path) }
    }
    func selectDriveUpload() {
        guard !busy, !driveRemote.isEmpty,
              (data["driveRemotes"] as? [String] ?? []).contains(driveRemote),
              let drive = data["drive"] as? [String: Any],
              drive["remote"] as? String == driveRemote,
              drive["path"] as? String == drivePath else {
            message = "먼저 현재 Drive 계정과 폴더 목록을 새로 불러오세요."
            return
        }
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false
        panel.prompt = "Drive에 업로드"
        guard panel.runModal() == .OK, let file = panel.url?.standardizedFileURL else { return }
        let bytes = (try? file.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
        let uploadID = UUID().uuidString.lowercased()
        let destination = "\(drivePath)/\(uploadID)/\(file.lastPathComponent)"
        let alert = NSAlert()
        alert.messageText = "선택한 파일을 Google Drive에 올릴까요?"
        alert.informativeText = "파일: \(file.path)\n크기: \(ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file))\nDrive 대상: \(destination)\n\nSpace Keeper가 만든 새 폴더에 파일을 추가합니다. 기존 Drive 파일을 검색하지 않으며, 로컬 원본은 보존합니다. 업로드 후 원격 크기와 MD5를 확인합니다."
        alert.addButton(withTitle: "업로드하고 확인")
        alert.addButton(withTitle: "취소")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        run("drive-upload", name: uploadID, remote: driveRemote, path: drivePath, source: file.path)
    }
    func askAboutDriveFile(_ item: [String: Any]) {
        guard !busy, ChatGPTPlanAuth.shared.onlyChatRouterAvailable, let id = item["id"] as? String,
              let path = item["path"] as? String,
              item["isDirectory"] as? Bool != true else {
            if !ChatGPTPlanAuth.shared.onlyChatRouterAvailable { message = "Only Chat 로컬 라우터 주소 설정이 올바르지 않아 파일 질문을 보낼 수 없습니다." }
            return
        }
        let questionField = NSTextField(frame: NSRect(x: 0, y: 0, width: 340, height: 24))
        questionField.stringValue = "이 문서의 핵심을 요약해줘."
        let alert = NSAlert()
        alert.messageText = "선택한 Drive 파일 내용을 채팅에 보낼까요?"
        alert.informativeText = "\(item["name"] as? String ?? path) · 최대 32 KiB의 텍스트만 읽습니다. 파일 내용은 ChatGPT에 전송되어 질문에 답하는 데 쓰이며, 앱 대화 기록에는 본문을 저장하지 않습니다. Drive 원본은 변경하지 않습니다."
        alert.accessoryView = questionField
        alert.addButton(withTitle: "읽고 질문하기")
        alert.addButton(withTitle: "취소")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let question = questionField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !question.isEmpty else { return }
        pendingDriveChatQuestion = question
        run("drive-read", remote: driveRemote, path: drivePath, fileID: id, question: question)
    }
    func reconnectDrive() {
        guard !busy else { return }
        let alert = NSAlert()
        alert.messageText = "Space Keeper 전용 Google Drive 백업을 연결할까요?"
        alert.informativeText = "Space Keeper가 만든 백업 파일만 추가·확인할 수 있는 drive.file 권한을 요청합니다. 기존 Drive 파일 목록은 읽거나 변경하지 않습니다. Google 로그인 화면에서 계정을 확인하고 직접 승인해야 합니다."
        alert.addButton(withTitle: "Aside에서 연결")
        alert.addButton(withTitle: "취소")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        driveRemote = "spacekeeper_backup_file"
        run("drive-connect")
    }
    func confirmFolderTrash(_ item: [String: Any]) {
        guard let path = item["path"] as? String, item["kind"] as? String == "file" else { return }
        let alert = NSAlert()
        alert.messageText = "이 파일을 휴지통으로 옮길까요?"
        alert.informativeText = "\(path)\n\n파일 내용은 읽지 않았습니다. 다른 파일은 건드리지 않으며, 휴지통에서 복구할 수 있습니다. 실제 저장 공간은 휴지통을 비운 뒤 회수됩니다."
        alert.addButton(withTitle: "이 파일만 휴지통으로 이동")
        alert.addButton(withTitle: "취소")
        if alert.runModal() == .alertFirstButtonReturn { run("trash-file", name: path) }
    }
    func drill(_ path: String) { run("drill", name: path) }
    func registerOutputForEightDays() {
        let owner = artifactOwner.trimmingCharacters(in: .whitespacesAndNewlines)
        guard owner.range(of: #"^[a-z0-9._-]{2,80}$"#, options: .regularExpression) != nil else {
            message = "작업 키는 영문 소문자·숫자와 ._-만 사용해 2~80자로 입력하세요."
            return
        }
        let root = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Caches/CodexManagedArtifacts", isDirectory: true)
            .standardizedFileURL
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false
        panel.directoryURL = root
        panel.prompt = "8일 보관 등록"
        guard panel.runModal() == .OK, let path = panel.urls.first?.standardizedFileURL else {
            message = "등록하지 않았습니다. 관리 폴더 바로 아래의 임시 산출물만 등록할 수 있습니다."
            return
        }
        let alert = NSAlert()
        alert.messageText = "이 임시 산출물을 8일 보관할까요?"
        alert.informativeText = "선택한 폴더: \(path.path)\n관리 폴더 바로 아래의 항목만 등록할 수 있습니다. 내용이 바뀌지 않고 사용 중도 아니면 8일 뒤 기존 용량 관리 작업이 자동 정리합니다. 소스, 유일한 복구본, 재생성할 수 없는 자료는 등록하지 마세요."
        alert.addButton(withTitle: "8일 보관 등록")
        alert.addButton(withTitle: "취소")
        guard alert.runModal() == .alertFirstButtonReturn else { return }

        busy = true
        message = "8일 보관 등록을 확인하고 있습니다…"
        DispatchQueue.global(qos: .utility).async {
            let process = Process(), pipe = Pipe()
            process.executableURL = URL(fileURLWithPath: "/Users/rogan/bin/storage-guard")
            process.arguments = ["register-artifact", path.path, "--owner", owner, "--days", "8"]
            process.standardOutput = pipe
            process.standardError = pipe
            do {
                try process.run()
                let output = pipe.fileHandleForReading.readDataToEndOfFile()
                process.waitUntilExit()
                let detail = String(decoding: output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
                Task { @MainActor in
                    self.busy = false
                    if process.terminationStatus == 0 {
                        self.message = "8일 보관 등록 완료 · 내용이 바뀌거나 사용 중이면 자동 정리하지 않습니다."
                        self.run("snapshot")
                    } else {
                        self.message = String((detail.isEmpty ? "보관 등록에 실패했습니다." : detail).prefix(240))
                    }
                }
            } catch {
                Task { @MainActor in self.busy = false; self.message = "보관 등록 실패 · " + error.localizedDescription }
            }
        }
    }
}

struct Dashboard: View {
    @EnvironmentObject private var appearance: LiveAppearance
    @StateObject private var model = Steward()
    @StateObject private var chatGPT = ChatGPTPlanAuth.shared
    @State private var taskFilter = ""
    @AppStorage("spacekeeper.storage-chat.draft.v1") private var auditQuestion = ""
    @AppStorage("spacekeeper.selected-section.v1") private var selectedSection = "공간 확보 채팅"
    @State private var expandedSection: String? = "공간 확보 채팅"
    @State private var chatContextExpanded = false
    private var free: Double { model.data["freeGB"] as? Double ?? 0 }
    private var capacityNotificationControls: some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(model.capacityNotificationStatus)
                .font(.caption).foregroundStyle(model.capacityNotificationAuthorized ? Color.secondary : Color.orange)
            if model.capacityNotificationCanRequestAuthorization {
                Button("macOS 알림 허용") { model.requestCapacityNotificationAuthorization() }
            } else if model.capacityNotificationDenied {
                Button("macOS 알림 설정 열기") { model.openCapacityNotificationSettings() }
            } else {
                Button("알림 권한 상태 새로고침") { model.refreshCapacityNotificationSettings() }
            }
        }
    }
    private var latestChatExchange: (question: SpaceKeeperChatTurn, answer: SpaceKeeperChatTurn?, previous: [SpaceKeeperChatTurn])? {
        let turns = model.chatTurns
        guard let questionIndex = turns.lastIndex(where: { $0.role == "user" }) else { return nil }
        let answerIndex = turns.lastIndex(where: { $0.role == "assistant" })
        let answer = answerIndex.flatMap { $0 > questionIndex ? turns[$0] : nil }
        return (
            question: turns[questionIndex],
            answer: answer,
            previous: Array(turns[..<questionIndex])
        )
    }
    private func displayedLastUse(_ value: Any?) -> String {
        guard let raw = value as? String, !raw.isEmpty,
              !["unknown", "null", "n/a"].contains(raw.lowercased()) else {
            return "확인할 수 없음 · 미사용이라는 뜻은 아님"
        }
        let parser = ISO8601DateFormatter()
        guard let date = parser.date(from: raw) else { return raw }
        let formatter = DateFormatter()
        formatter.locale = .current
        formatter.dateStyle = .medium
        formatter.timeStyle = .short
        return formatter.string(from: date)
    }
    private func onlyChatBytesLabel(_ bytes: Double) -> String {
        guard bytes.isFinite else { return "미확인" }
        let magnitude = abs(bytes)
        if magnitude == 0 { return "0 B" }
        let units = ["B", "KB", "MB", "GB", "TB"]
        var value = magnitude
        var unit = 0
        while value >= 1_000 && unit < units.count - 1 {
            value /= 1_000
            unit += 1
        }
        let precision = unit == 0 ? 0 : 2
        let sign = bytes < 0 ? "−" : ""
        return "\(sign)\(String(format: "%.*f", precision, value)) \(units[unit])"
    }
    private func chatAnswerParts(_ content: String) -> (summary: String, nextStep: String?, details: String?) {
        let separator = "\n\n다음 조치: "
        guard let range = content.range(of: separator) else { return (content, nil, nil) }
        let summary = String(content[..<range.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
        let remainder = String(content[range.upperBound...]).trimmingCharacters(in: .whitespacesAndNewlines)
        let detailMarkers = ["\n\n일부 저장소를", "\n\n이 채팅에서 한 항목을"]
        let detailRange = detailMarkers.compactMap { remainder.range(of: $0) }.min { $0.lowerBound < $1.lowerBound }
        let nextStep = String((detailRange.map { remainder[..<$0.lowerBound] } ?? remainder[...]))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let details = detailRange.map { String(remainder[$0.lowerBound...]).trimmingCharacters(in: .whitespacesAndNewlines) }
        return (summary, nextStep.isEmpty ? nil : nextStep, details?.isEmpty == true ? nil : details)
    }
    private func chatPreview(_ text: String, sentenceLimit: Int = 2) -> String {
        let pieces = text.split(separator: ". ", omittingEmptySubsequences: true)
        guard pieces.count > sentenceLimit else { return text }
        return pieces.prefix(sentenceLimit).joined(separator: ". ") + "."
    }

    @ViewBuilder
    private func generatedCandidateChatAction(answer: String) -> some View {
        let candidates = (model.data["generatedReview"] as? [String: Any])?["items"] as? [[String: Any]] ?? []
        if let candidateID = model.pendingChatApprovalCandidateID,
           let candidate = candidates.first(where: { $0["candidateId"] as? String == candidateID }) {
            let path = candidate["path"] as? String ?? "경로 확인 필요"
            let name = (path as NSString).lastPathComponent
            let bytes = (candidate["allocatedBytes"] as? NSNumber)?.int64Value ?? 0
            let size = ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)
            VStack(alignment: .leading, spacing: 9) {
                Label("이 후보만 정리할까요?", systemImage: "exclamationmark.triangle.fill")
                    .font(.subheadline.weight(.bold)).foregroundStyle(.orange)
                Text("\(name) · 예상 크기 \(size). 실제 회수량은 더 적거나 0일 수 있습니다. 사용 중이거나 재검사에 실패하면 보존됩니다.")
                    .font(.subheadline).fixedSize(horizontal: false, vertical: true)
                Text("영향: \(candidate["impact"] as? String ?? "다음 빌드·다운로드 영향은 확인할 수 없습니다.")")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                HStack(spacing: 10) {
                    Button("취소") { model.cancelPendingGeneratedApproval() }
                        .buttonStyle(.bordered)
                        .accessibilityLabel("\(name) 정리 승인 취소")
                    Button("이 후보만 정리") { model.confirmPendingGeneratedApproval() }
                        .buttonStyle(.borderedProminent).tint(.orange)
                        .disabled(model.busy || !model.generatedReviewFresh || !model.analysisFreshForChatApproval)
                        .accessibilityLabel("\(name), 예상 \(size), 위험 확인 후 이 후보만 정리")
                }
                Text("이 버튼을 누르기 전에는 실행되지 않습니다. 실행 직전에도 다시 검사합니다.")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.orange.opacity(0.10), in: RoundedRectangle(cornerRadius: 12))
        } else if !answer.contains("취소했습니다"), !answer.contains("정리하지 않았습니다"),
                  !answer.contains("어느 후보인지"), model.analysisFreshForChatApproval,
                  model.generatedReviewFresh, model.currentGeneratedRecommendations.count == 1,
                  let candidateID = model.currentGeneratedRecommendations.first?["candidateId"] as? String,
                  let candidate = candidates.first(where: { $0["candidateId"] as? String == candidateID }) {
            let path = candidate["path"] as? String ?? "경로 확인 필요"
            let name = (path as NSString).lastPathComponent
            let size = ByteCountFormatter.string(fromByteCount: (candidate["allocatedBytes"] as? NSNumber)?.int64Value ?? 0, countStyle: .file)
            Button {
                model.stageGeneratedApprovalFromCard(candidateID: candidateID)
            } label: {
                Label("검토 후 정리 · \(name) · 예상 \(size)", systemImage: "checkmark.shield")
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .buttonStyle(.borderedProminent)
            .disabled(model.busy)
            .accessibilityLabel("\(name), 예상 \(size), 위험 검토 후 정리 확인 열기")
        }
    }
    private var safePeakGiB: Double? { model.data["safePeakGiB"] as? Double }
    private var visibleTaskCheckpoints: [[String: String]] {
        let query = taskFilter.trimmingCharacters(in: .whitespacesAndNewlines)
        let matches = query.isEmpty ? model.taskCheckpoints : model.taskCheckpoints.filter {
            $0.values.contains { $0.localizedCaseInsensitiveContains(query) }
        }
        return Array(matches.prefix(30))
    }
    private var visibleIntegrationTodos: [[String: String]] {
        let query = taskFilter.trimmingCharacters(in: .whitespacesAndNewlines)
        let matches = query.isEmpty ? model.integrationTodos : model.integrationTodos.filter {
            $0.values.contains { $0.localizedCaseInsensitiveContains(query) }
        }
        return Array(matches.prefix(30))
    }
    private var sidebar: some View {
        List(selection: $selectedSection) {
            Section {
                Label("요약", systemImage: "square.grid.2x2").tag("overview")
            }
            Section("저장 공간") {
                Label("회수 스캔", systemImage: "shield.lefthalf.filled").tag("검증된 회수 방식 · 재발 방지")
                Label("큰 경로", systemImage: "magnifyingglass").tag("경로별 수상 항목 집중 점검")
                Label("작업 전 복구", systemImage: "externaldrive.badge.timemachine").tag("작업 시작 전 용량 복구")
            }
            Section("분석") {
                Label("공간 확보 채팅", systemImage: "brain").tag("공간 확보 채팅")
                Label("Only Chat 기록", systemImage: "bubble.left.and.bubble.right").tag("Only Chat 세션 추적")
                Label("시스템 분석", systemImage: "waveform.path.ecg").tag("Mole · 시스템 분석과 개발 산출물")
                Label("빌드 기록", systemImage: "chart.line.uptrend.xyaxis").tag("빌드와 용량 변화")
            }
            Section("작업 연결") {
                Label("Codex 인계", systemImage: "arrow.trianglehead.2.clockwise.rotate.90").tag("Codex 작업 인계")
                Label("목표 회수", systemImage: "checkmark.shield").tag("목표 기반 공간 회수")
                Label("대화 압축", systemImage: "archivebox").tag("Codex 보관 대화 압축·복원")
                Label("작업트리", systemImage: "externaldrive").tag("Codex 작업트리 점검")
                        Label("Google Drive", systemImage: "externaldrive.badge.person.crop").tag("Google Drive 백업")
            }
            Section("정리 기록") {
                Label("생성물 정리", systemImage: "trash.circle").tag("로컬 생성물 실제 정리")
                Label("정리 원칙", systemImage: "shield.checkered").tag("정리 원칙")
                Label("실제 결과", systemImage: "checkmark.circle").tag("실제 정리 결과")
            }
        }
        .listStyle(.sidebar)
        .navigationSplitViewColumnWidth(min: 180, ideal: 215, max: 250)
    }

    private var onlyChatSessionReport: some View {
        section("Only Chat 세션 추적", icon: "bubble.left.and.bubble.right") {
            Text("현재 Mac 계정의 Only Chat 내부 JSONL 세션 기록만 읽습니다. 각 세션의 대화 본문, 다른 Codex 채팅, 다른 계정은 읽거나 GPT에 보내지 않습니다. 기록 종류와 저장된 이벤트 시각으로 최근 증가량을 추정합니다.")
                .font(.caption).foregroundStyle(.secondary)
            Button("세션 사용량 다시 측정") { model.run("snapshot") }.disabled(model.busy)
            if let report = model.data["onlyChatSessions"] as? [String: Any] {
                let status = report["status"] as? String ?? "unavailable"
                let total = (report["totalBytes"] as? NSNumber)?.doubleValue ?? 0
                let recent = (report["recentBytes"] as? NSNumber)?.doubleValue ?? 0
                let days = report["windowDays"] as? Int ?? 7
                Text(status == "not-found" ? "Only Chat 내부 세션 폴더를 찾지 못했습니다. 용량 0으로 확정하지 않습니다." :
                     "총 \(onlyChatBytesLabel(total)) · 최근 \(days)일 기록 증가 \(onlyChatBytesLabel(recent))")
                    .font(.headline).monospacedDigit()
                Text("세션 \(report["sessionCount"] as? Int ?? 0)개 · 기록 \(report["recordCount"] as? Int ?? 0)개 · \(status == "ok" ? "측정 완료" : status == "partial" ? "일부 파일을 읽지 못함 · 결과 불완전" : "사용량 확인 필요")")
                    .font(.caption).foregroundStyle(status == "ok" ? Color.secondary : Color.orange)
                Text("기록 종류별 용량 · 최근 증가")
                    .font(.subheadline.bold())
                ForEach(Array((report["byRecordType"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, item in
                    let name = item["type"] as? String ?? "untyped"
                    let bytes = (item["bytes"] as? NSNumber)?.doubleValue ?? 0
                    let newBytes = (item["recentBytes"] as? NSNumber)?.doubleValue ?? 0
                    HStack {
                        Text(name)
                        Spacer()
                        Text("\(onlyChatBytesLabel(bytes)) · 최근 \(onlyChatBytesLabel(newBytes))")
                            .font(.caption).monospacedDigit()
                    }
                }
                Text("최근 7일 일별 증가량")
                    .font(.subheadline.bold())
                ForEach(Array((report["dailyGrowth"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, item in
                    HStack {
                        Text(item["date"] as? String ?? "")
                        Spacer()
                        Text(onlyChatBytesLabel((item["bytes"] as? NSNumber)?.doubleValue ?? 0))
                            .font(.caption).monospacedDigit()
                    }
                }
                if let workspace = model.data["onlyChatWorkspace"] as? [String: Any] {
                    Divider()
                    Text("Only Chat 개발·배포 폴더")
                        .font(.subheadline.bold())
                    let workspaceStatus = workspace["status"] as? String ?? "unavailable"
                    if workspaceStatus == "not-found" {
                        Text("등록된 Only Chat 작업 폴더를 찾지 못했습니다. 이 경로 외의 파일을 조사한 것으로 간주하지 않습니다.")
                            .font(.caption).foregroundStyle(.orange)
                    } else {
                        Text("작업 폴더 합계 \(onlyChatBytesLabel((workspace["totalBytes"] as? NSNumber)?.doubleValue ?? 0)) · 직접 항목 \(workspace["itemCount"] as? Int ?? 0)개 · \(workspaceStatus == "ok" ? "조사 완료" : "일부 경로 확인 불가")")
                            .font(.caption).monospacedDigit().foregroundStyle(workspaceStatus == "ok" ? Color.secondary : Color.orange)
                        if let retention = workspace["releaseRetention"] as? [String: Any] {
                            let versions = retention["versionedReleaseCount"] as? Int ?? 0
                            let maximum = retention["maximumVersions"] as? Int ?? 3
                            let excess = retention["excessVersions"] as? Int ?? 0
                            Text("Windows 버전 폴더 \(versions)개 · 최대 보존 \(maximum)개 규칙 · 초과분 \(excess)개")
                                .font(.caption)
                        }
                        ForEach(Array((workspace["items"] as? [[String: Any]] ?? []).prefix(20).enumerated()), id: \.offset) { _, item in
                            HStack {
                                Text(item["name"] as? String ?? "")
                                Spacer()
                                Text(onlyChatBytesLabel((item["bytes"] as? NSNumber)?.doubleValue ?? 0))
                                    .font(.caption).monospacedDigit()
                            }
                        }
                    }
                    Text("개별 폴더는 apparent `du` 크기입니다. APFS 공유 블록 때문에 합계는 실제 회수 가능 용량과 다를 수 있으며, 이 화면은 정리나 삭제를 수행하지 않습니다.")
                        .font(.caption2).foregroundStyle(.secondary)
                }
                if let runtime = model.data["onlyChatRuntime"] as? [String: Any], runtime["status"] as? String != "not-found" {
                    Text("Only Chat 패키지 CLI 런타임 · \(onlyChatBytesLabel((runtime["bytes"] as? NSNumber)?.doubleValue ?? 0)) · \(runtime["status"] as? String ?? "unknown")")
                        .font(.caption).monospacedDigit()
                }
                if let growth = model.data["onlyChatGrowth"] as? [String: Any] {
                    Text("측정 간 크기 변화 · 최대 90개 요약 기록")
                        .font(.subheadline.bold())
                    if let previousAt = growth["previousAt"] as? String, !previousAt.isEmpty {
                        let observedAt = growth["observedAt"] as? String ?? ""
                        Text("비교: \(previousAt) → \(observedAt)")
                            .font(.caption2).foregroundStyle(.secondary)
                        ForEach(Array((growth["changes"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, item in
                            let bytes = (item["bytes"] as? NSNumber)?.doubleValue ?? 0
                            HStack {
                                Text(item["category"] as? String ?? "")
                                Spacer()
                                Text(bytes > 0 ? "+\(onlyChatBytesLabel(bytes))" : onlyChatBytesLabel(bytes)).font(.caption).monospacedDigit()
                            }
                        }
                        if (growth["changes"] as? [[String: Any]] ?? []).isEmpty {
                            Text("이전 측정 이후 기록된 크기 변화가 없습니다.").font(.caption).foregroundStyle(.secondary)
                        }
                    } else {
                        Text("첫 측정 기준값입니다. 다음 새로고침이나 AI 분석 때부터 측정 간 크기 차이를 비교합니다.")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Text(growth["note"] as? String ?? "").font(.caption2).foregroundStyle(.secondary)
                }
                if (report["unattributedBytes"] as? Int ?? 0) > 0 || (report["malformedBytes"] as? Int ?? 0) > 0 {
                    Text("일부 기록은 종류를 확인하지 못했지만 파일 총 용량에는 포함했습니다. 손상/초대형 기록은 날짜별 증가 귀속도 불완전합니다.")
                        .font(.caption).foregroundStyle(.orange)
                }
                Text(report["scope"] as? String ?? "")
                    .font(.caption2).foregroundStyle(.secondary).textSelection(.enabled)
            } else {
                Text("아직 측정하지 않았습니다. 새로고침을 누르면 읽기 전용으로 조사합니다.")
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var overview: some View {
        VStack(alignment: .leading, spacing: appearance.spacing) {
            HStack(spacing: 16) {
                if let url = Bundle.main.url(forResource: "space-keeper-police", withExtension: "png"),
                   let officer = NSImage(contentsOf: url) {
                    AuditCharacter(image: officer, active: model.busy)
                }
                VStack(alignment: .leading, spacing: 8) {
                    Text(model.auditActive ? "GPT 작업 공간을 감찰하는 중입니다." : model.taskResumeActive ? "Codex 작업을 이어가는 중입니다." : model.busy ? "선택한 점검 작업을 진행 중입니다." : "공간을 살피고 안전하게 정리하세요.")
                        .font(.title3.bold())
                    Text("큰 경로와 작업 전 용량을 확인하고, 정리 후보는 승인 전에 다시 검사합니다.")
                        .font(.subheadline).foregroundStyle(.secondary)
                    HStack {
                        Button { selectedSection = "공간 확보 채팅" } label: {
                            Label("채팅으로 공간 확보", systemImage: "bubble.left.and.text.bubble.right")
                        }.buttonStyle(.borderedProminent).tint(appearance.accent).disabled(model.busy)
                        Button { selectedSection = "경로별 수상 항목 집중 점검"; model.run("paths") } label: {
                            Label("큰 경로 보기", systemImage: "magnifyingglass")
                        }.disabled(model.busy)
                    }
                }
                Spacer(minLength: 0)
            }
            .padding(16).frame(maxWidth: .infinity, alignment: .leading)
            .background(appearance.hero, in: RoundedRectangle(cornerRadius: appearance.radius))
            .foregroundStyle(.white)

            HStack(spacing: 0) {
                metric("사용 가능", String(format: "%.1f GB", free))
                Divider().frame(height: 52).padding(.horizontal, 18)
                metric("새 작업 한도", safePeakGiB.map { String(format: "%.1f GiB", $0) } ?? "확인 필요")
                Divider().frame(height: 52).padding(.horizontal, 18)
                metric("예약 공간", String(format: "%.1f GiB", model.data["reservedGiB"] as? Double ?? 0))
                Spacer(minLength: 12)
            }
            .padding(18).frame(maxWidth: .infinity, alignment: .leading)
            .background(appearance.background, in: RoundedRectangle(cornerRadius: appearance.radius))
            let savedGoalGB = model.data["goalGB"] as? Double ?? (Double(model.targetFreeGB) ?? 70)
            let goalGapGB = max(0, savedGoalGB - free)
            Text(goalGapGB == 0
                 ? String(format: "저장 목표 %.1f GB · 목표 달성", savedGoalGB)
                 : String(format: "저장 목표 %.1f GB · %.1f GB 부족", savedGoalGB, goalGapGB))
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(goalGapGB == 0 ? .green : .orange)
                .accessibilityLabel(goalGapGB == 0
                    ? String(format: "저장 목표 %.1f GB, 달성", savedGoalGB)
                    : String(format: "저장 목표 %.1f GB, %.1f GB 부족", savedGoalGB, goalGapGB))
            if let capturedAt = model.data["capturedAt"] as? String {
                Text("여유 공간 측정 시각 · \(capturedAt)")
                    .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
            }
            if let watchdog = model.data["spaceWatchdog"] as? [String: Any] {
                let anomalies = watchdog["anomalies"] as? [[String: Any]] ?? []
                let baselineCount = watchdog["baselineCount"] as? Int ?? 0
                let monitoredCount = watchdog["monitoredCount"] as? Int ?? 0
                VStack(alignment: .leading, spacing: 6) {
                    Label(
                        anomalies.isEmpty
                            ? "비웠던 공간 · 비정상 급증 감시 정상 (기준 \(baselineCount)개 · 감시 \(monitoredCount)개)"
                            : "비웠던 공간 재증가 · 급증 감지 \(anomalies.count)건",
                        systemImage: anomalies.isEmpty ? "eye.circle" : "exclamationmark.triangle.fill"
                    )
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(anomalies.isEmpty ? Color.green : Color.orange)
                    ForEach(Array(anomalies.prefix(6).enumerated()), id: \.offset) { _, row in
                        VStack(alignment: .leading, spacing: 2) {
                            Text("• \(row["label"] as? String ?? "") — \(row["reason"] as? String ?? "")")
                                .font(.caption.weight(.medium))
                            Text(row["path"] as? String ?? "")
                                .font(.caption2).foregroundStyle(.secondary).textSelection(.enabled)
                        }
                    }
                    if anomalies.isEmpty {
                        Text(watchdog["note"] as? String ?? "")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background((anomalies.isEmpty ? appearance.accent : Color.orange).opacity(0.08), in: RoundedRectangle(cornerRadius: appearance.radius))
            }
            let recovery = model.data["automaticRecovery"] as? [String: Any]
            let threshold = automaticRecoveryThresholdLabel(recovery)
            Text("저장 목표와 자동 회수 기준은 별개입니다. 현재 자동 회수 기준은 \(threshold)이며, 용량 대기 작업에 따라 달라질 수 있습니다. 기준 아래에서는 검증된 구버전 업데이트와 중복 다운로드만 자동 회수합니다. 작업 소유권을 확인할 수 없으면 중단하고, 대화 원문·프로젝트·최신 설치본은 보존합니다.")
                .font(.caption).foregroundStyle(.secondary)
            if recovery?["status"] as? String == "skipped" {
                let freeBeforeGiB = ((recovery?["freeBeforeBytes"] as? NSNumber)?.doubleValue
                                     ?? free * 1_000_000_000) / 1_073_741_824
                let thresholdGiB = (recovery?["thresholdGiB"] as? NSNumber)?.doubleValue ?? 20
                VStack(alignment: .leading, spacing: 8) {
                    Label("자동 회수는 실행하지 않았습니다", systemImage: "checkmark.shield")
                        .font(.subheadline.weight(.semibold))
                    Text(String(format: "현재 여유 공간 %.1f GiB가 자동 회수 기준 %.1f GiB보다 많아 건너뛰었습니다. 저장 목표는 자동 삭제 기준이 아닙니다.", freeBeforeGiB, thresholdGiB))
                        .font(.caption)
                    Button {
                        selectedSection = "로컬 생성물 실제 정리"
                        model.run("generated-review", timeout: 60)
                    } label: {
                        Label("재생성 가능한 캐시 검토", systemImage: "magnifyingglass")
                    }
                    .disabled(model.busy)
                }
                .padding(14)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(appearance.accent.opacity(0.08), in: RoundedRectangle(cornerRadius: appearance.radius))
                .accessibilityIdentifier("spacekeeper-recovery-skipped-explanation")
            }
            if (model.data["automaticRecovery"] as? [String: Any])?["status"] as? String == "no-eligible-candidates" {
                VStack(alignment: .leading, spacing: 8) {
                    Text("자동 회수 대상은 없지만, 재생성 가능한 캐시를 따로 확인할 수 있습니다. 후보를 찾는 것만으로는 파일을 삭제하지 않습니다.")
                        .font(.subheadline)
                    Button {
                        selectedSection = "로컬 생성물 실제 정리"
                        model.run("generated-review", timeout: 60)
                    } label: {
                        Label("검토 가능한 캐시 후보 확인", systemImage: "magnifyingglass")
                    }
                    .disabled(model.busy)
                }
                .padding(14)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(appearance.accent.opacity(0.08), in: RoundedRectangle(cornerRadius: appearance.radius))
            }
        }
        .id("overview")
    }

    private func metric(_ title: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.title3.bold()).monospacedDigit()
        }.frame(minWidth: 115, alignment: .leading)
    }

    private var pageTitle: String {
        ["overview": "요약", "검증된 회수 방식 · 재발 방지": "회수 스캔",
         "경로별 수상 항목 집중 점검": "큰 경로", "작업 시작 전 용량 복구": "작업 전 복구",
         "공간 확보 채팅": "공간 확보 채팅", "Mole · 시스템 분석과 개발 산출물": "시스템 분석",
         "빌드와 용량 변화": "빌드 기록", "Codex 작업 인계": "Codex 인계",
         "Codex 작업트리 점검": "작업트리", "Google Drive 백업": "Google Drive",
         "Only Chat 세션 추적": "Only Chat 기록", "로컬 생성물 실제 정리": "생성물 정리", "정리 원칙": "정리 원칙",
         "실제 정리 결과": "실제 결과"][selectedSection] ?? selectedSection
    }

    var body: some View {
        NavigationSplitView {
            sidebar
        } detail: {
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    Text(pageTitle).font(.title2.bold())
                    Spacer(minLength: 12)
                    if model.busy { ProgressView().controlSize(.small) }
                    Text(model.message).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        .frame(maxWidth: 250, alignment: .trailing)
                    Button { model.run("snapshot") } label: { Label("새로고침", systemImage: "arrow.clockwise") }
                        .disabled(model.busy)
                    Button { model.run("deletefix-report") } label: { Label("Delete Fix", systemImage: "arrow.up.right.square") }
                        .disabled(model.busy)
                }
                .padding(.horizontal, 18).padding(.vertical, 12)
                Divider()
                ScrollViewReader { scrollProxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: appearance.spacing) {
                        if selectedSection == "overview" { overview }
                        if selectedSection == "Only Chat 세션 추적" { onlyChatSessionReport }
                section("검증된 회수 방식 · 재발 방지", icon: "shield.lefthalf.filled") {
                    Text("감지 결과 제안 → 항목별 영향 확인 → 이번 항목만 승인 → 실행 직전 재검사 → 실제 여유 공간 재측정")
                        .font(.subheadline.bold())
                    Text("승인은 한 번의 선택 작업에만 적용됩니다. 이후 다른 후보까지 묶어서 정리하지 않으며, 취소는 아무 변경도 하지 않습니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    Text("전체 홈 폴더를 반복 조사하지 않습니다. 시뮬레이터와 런타임, Drive 백업의 로컬 다운로드를 구분합니다. 삭제 직후에는 공간 회수가 늦을 수 있고 다른 빌드도 용량을 사용합니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    HStack {
                        Button("회수 후보 스캔 · 6시간 재사용") { model.run("recovery-scan") }
                        Button("지금 새로 스캔") { model.run("recovery-scan", refresh: true) }
                        Button("실제 여유 공간 재측정") { model.run("snapshot") }
                    }.disabled(model.busy)
                    if let scan = model.data["recoveryScan"] as? [String: Any] {
                        let observedAt = scan["observedAt"] as? String ?? ""
                        let reusedLabel = (scan["reused"] as? Bool == true) ? " · 저장 결과 재사용" : ""
                        Text("조사 시각 · \(observedAt)\(reusedLabel)")
                            .font(.caption).foregroundStyle(.secondary)
                        Text(scan["warning"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                        if scan["incomplete"] as? Bool == true {
                            Text("일부 로컬 또는 Drive 경로를 읽지 못했습니다. 표시된 조사 결과는 불완전합니다.")
                                .font(.caption).foregroundStyle(.orange)
                        }
                        let devices = scan["devices"] as? [[String: Any]] ?? []
                        let runtimes = scan["runtimes"] as? [[String: Any]] ?? []
                        Text("시뮬레이터 \(devices.count)개 · 런타임 \(runtimes.count)개 · 데이터 삭제는 매번 별도 확인")
                        ForEach(Array((devices + runtimes).prefix(40).enumerated()), id: \.offset) { _, item in
                            VStack(alignment: .leading, spacing: 4) {
                                Text(item["name"] as? String ?? "").fontWeight(.medium)
                                Text(String(format: "논리·할당 크기 %.2f GB · 실제 회수량 보장 아님", ((item["bytes"] as? NSNumber)?.doubleValue ?? 0) / 1_000_000_000)).font(.caption)
                                Text(item["id"] as? String ?? "").font(.caption2).textSelection(.enabled)
                                Button("이 후보 적용 검토") { model.confirmRetirement(item) }
                                    .disabled(model.busy || (item["kind"] as? String == "device" && item["state"] as? String != "Shutdown"))
                            }.padding(.vertical, 4)
                        }
                        ForEach(Array((scan["drive"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, item in
                            HStack {
                                VStack(alignment: .leading) {
                                    Text(item["name"] as? String ?? "")
                                    Text(String(format: "로컬 할당 %.2f GB", ((item["bytes"] as? NSNumber)?.doubleValue ?? 0) / 1_000_000_000)).font(.caption)
                                }
                                Spacer()
                                Button("Finder에서 다운로드 제거") { model.openDriveDownloadRemovalInFinder(item) }
                                    .disabled(model.busy)
                            }.padding(.vertical, 3)
                        }
                        Text("승인한 항목의 로컬 다운로드만 비웁니다. 클라우드 원본은 유지되며 동기화·열기 상태는 File Provider가 검사합니다.")
                            .font(.caption).foregroundStyle(.secondary)
                        if let last = scan["lastAction"] as? [String: Any] {
                            Text("삭제 후 목록 제거 확인 · \(last["name"] as? String ?? "")").foregroundStyle(.green)
                            Text(String(format: "삭제 구간 볼륨 여유 변화 %+.2f GB", (((last["afterBytes"] as? NSNumber)?.doubleValue ?? 0) - ((last["beforeBytes"] as? NSNumber)?.doubleValue ?? 0)) / 1_000_000_000)).font(.caption)
                        }
                        if !(scan["growth"] as? [[String: Any]] ?? []).isEmpty {
                            Text("이전 조사보다 0.5GiB 이상 증가한 백업 경로가 있습니다. 중복 다운로드·복사 여부를 확인하세요.").foregroundStyle(.orange)
                        }
                    }
                    HStack {
                        Text("다음 작업의 예상 추가 용량 (GiB)")
                        TextField("4", text: $model.expectedPeak).frame(width: 70)
                        Button("빌드 전 용량 검사") { model.run("build-check", peak: model.expectedPeak) }.disabled(model.busy)
                    }
                    if let check = model.data["buildCheck"] as? [String: Any] {
                        Text(check["passed"] as? Bool == true ? "사전 검사 통과" : "사전 검사 거부 · 예상 용량과 여유 공간 확인")
                            .foregroundStyle(check["passed"] as? Bool == true ? .green : .orange)
                        Text(check["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                    }
                    if let prevention = model.data["prevention"] as? [String: Any] {
                        ForEach(prevention["steps"] as? [String] ?? [], id: \.self) { Text("• \($0)").font(.caption) }
                        Text(prevention["limit"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                    }
                }
                section("경로별 수상 항목 집중 점검", icon: "magnifyingglass") {
                    Text("appDev와 Documents/Codex 전체 크기를 재고, 후보는 루트에서 최대 2단계까지만 표시합니다. 더 깊은 곳은 폴더를 펼쳐 확인하세요. 다른 볼륨에 마운트된 경로는 제외됩니다. 파일 내용은 읽지 않으며 큰 경로 표시는 삭제 판정이 아닙니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    Button("최근 조사 불러오기 · 6시간 재사용") { model.run("paths") }.disabled(model.busy)
                    DisclosureGroup("폴더 두 곳 비교") {
                        Picker("첫 폴더", selection: $model.compareLeft) {
                            Text("선택").tag("")
                            ForEach(model.comparisonPaths, id: \.self) { Text($0).tag($0) }
                        }
                        Picker("둘째 폴더", selection: $model.compareRight) {
                            Text("선택").tag("")
                            ForEach(model.comparisonPaths, id: \.self) { Text($0).tag($0) }
                        }
                        Button("내용을 읽지 않고 비교") { model.run("compare", name: model.compareLeft, path: model.compareRight) }
                            .disabled(model.busy || model.compareLeft.isEmpty || model.compareRight.isEmpty || model.compareLeft == model.compareRight)
                        if let comparison = model.data["folderComparison"] as? [String: Any] {
                            Text(comparison["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                            HStack(alignment: .top) {
                                if let left = comparison["left"] as? [String: Any] { comparisonColumn(left) }
                                if let right = comparison["right"] as? [String: Any] { comparisonColumn(right) }
                            }
                            Text("비교 시각 · \(comparison["observedAt"] as? String ?? "")").font(.caption)
                        }
                    }
                    if let paths = model.data["paths"] as? [String: Any] {
                        Text("조사 시각 · \(paths["observedAt"] as? String ?? "이전 저장 기록")").font(.caption).foregroundStyle(.secondary)
                        if paths["stale"] as? Bool == true { Text("정리 이후 크기가 달라졌습니다. 다음 조사에서 다시 측정합니다.").font(.caption).foregroundStyle(.orange) }
                        Button("전체 조사 새로 실행") { model.run("paths", refresh: true) }.disabled(model.busy)
                        ForEach(Array((paths["roots"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, root in
                            HStack {
                                Text(root["path"] as? String ?? "")
                                Spacer()
                                if let bytes = root["logicalBytes"] as? NSNumber {
                                    Text(String(format: "%.2f GB", bytes.doubleValue / 1_000_000_000)).monospacedDigit()
                                } else {
                                    Text("크기 확인 불가").foregroundStyle(.orange)
                                }
                            }.font(.caption)
                        }
                        if paths["incomplete"] as? Bool == true {
                            Text("일부 경로를 읽지 못했습니다. 표시된 결과는 불완전합니다.").font(.caption).foregroundStyle(.orange)
                        }
                        ForEach(Array((paths["issues"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, issue in
                            let operation = issue["operation"] as? String ?? ""
                            let label = ["summary": "전체 크기", "children": "하위 경로", "root": "기준 폴더"][operation] ?? operation
                            Text("읽기 누락 · \(issue["path"] as? String ?? "") · \(label) · \(issue["error"] as? String ?? "확인 불가")")
                                .font(.caption2).foregroundStyle(.orange).textSelection(.enabled)
                        }
                        Text(paths["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                        if model.pathItems.isEmpty {
                            Text("현재 기준에 맞는 큰 의심 후보가 없습니다.").foregroundStyle(.secondary)
                        }
                        ForEach(Array(model.pathItems.prefix(40).enumerated()), id: \.offset) { _, item in
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    Text(String(format: "%.2f GB", ((item["logicalBytes"] as? NSNumber)?.doubleValue ?? 0) / 1_000_000_000))
                                        .monospacedDigit().fontWeight(.semibold).foregroundStyle(.orange)
                                    Text("집중 점검 후보").font(.caption).foregroundStyle(.orange)
                                }
                                Text(item["path"] as? String ?? "").font(.caption).textSelection(.enabled)
                                Text(item["reason"] as? String ?? "").font(.caption2).foregroundStyle(.secondary)
                                Button("이 폴더 안 항목 보기") {
                                    if let path = item["path"] as? String { model.drill(path) }
                                }.disabled(model.busy)
                            }.padding(.vertical, 4)
                        }
                        if let drill = model.data["pathDrill"] as? [String: Any] {
                            Text("폴더 안 바로 아래 항목 · \(drill["path"] as? String ?? "")").font(.subheadline.bold())
                                .textSelection(.enabled)
                            Text(drill["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                            if drill["incomplete"] as? Bool == true {
                                Text("목록 일부만 표시됩니다. 읽기 오류 또는 표시 제한이 있어 이 결과를 전체 목록으로 보지 마세요.")
                                    .font(.caption).foregroundStyle(.orange)
                            }
                            if let observedAt = drill["observedAt"] as? String {
                                Text("목록 확인 시각 · \(observedAt)").font(.caption2).foregroundStyle(.secondary)
                            }
                            ForEach(Array((drill["items"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, child in
                                HStack(alignment: .top) {
                                    VStack(alignment: .leading) {
                                        Text(["folder": "폴더", "file": "파일", "symbolic link": "별칭"][child["kind"] as? String ?? ""] ?? "항목")
                                            .font(.caption2.bold()).foregroundStyle(.secondary)
                                        Text(child["path"] as? String ?? "").font(.caption).textSelection(.enabled)
                                        if let reason = child["reason"] as? String, !reason.isEmpty {
                                            Text("집중 점검 · \(reason)").font(.caption2).foregroundStyle(.orange)
                                        }
                                        if let bundle = child["appBundle"] as? [String: Any] {
                                            Label("작업 폴더 앱 묶음 · 설치 앱과 별도", systemImage: "shippingbox")
                                                .font(.caption2.weight(.semibold)).foregroundStyle(.orange)
                                            Text("\(bundle["displayName"] as? String ?? "이름 확인 불가") · \(bundle["bundleId"] as? String ?? "ID 확인 불가") · 버전 \(bundle["version"] as? String ?? "확인 불가")")
                                                .font(.caption2).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                                            Text(bundle["safetyNote"] as? String ?? "식별 상태를 확인할 수 없어 보존합니다.")
                                                .font(.caption2).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                                        }
                                    }
                                    Spacer()
                                    Text(String(format: "%.2f GB", ((child["logicalBytes"] as? NSNumber)?.doubleValue ?? 0) / 1_000_000_000))
                                        .font(.caption).monospacedDigit()
                                    if let path = child["path"] as? String {
                                        Button("펼치기") { model.drill(path) }.disabled(model.busy)
                                    }
                                    if child["kind"] as? String == "file",
                                       !(child["name"] as? String ?? "").hasPrefix(".") {
                                        Button("정리하기…") { model.confirmFolderTrash(child) }.disabled(model.busy)
                                    }
                                }.padding(.vertical, 3)
                            }
                        }
                    }
                }
                section("작업 시작 전 용량 복구", icon: "externaldrive.badge.timemachine") {
                    Text("용량 가드는 작업을 시작하기 전에 예상 사용량과 20GiB 보호선을 확인합니다. 부족하면 이미 등록되고 만료된 임시 산출물만 최대 10개까지 한 번 정리한 뒤 다시 계산합니다. 미등록 빌드 폴더·소스·작업트리는 자동 삭제하지 않습니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    if model.capacityRecoveries.isEmpty {
                        Text("자동 용량 복구 기록이 없습니다. 용량이 부족한 작업은 시작되지 않고, 다음 화면 새로고침 때 결과가 표시됩니다.")
                            .foregroundStyle(.secondary)
                    }
                    ForEach(Array(model.capacityRecoveries.reversed().prefix(10).enumerated()), id: \.offset) { _, event in
                        VStack(alignment: .leading, spacing: 4) {
                            let outcome = event["outcome"] as? String == "recovered" ? "안전 후보 정리 후 작업 허용" : "용량 부족으로 작업 차단"
                            let taskName = event["task"] as? String ?? "이름 없는 작업"
                            Text("\(outcome) · \(taskName)")
                                .fontWeight(.semibold)
                            let peak = event["requestedPeakGiB"] as? Double ?? 0
                            let required = event["requiredGiB"] as? Double ?? 0
                            let free = event["freeAfterGiB"] as? Double ?? 0
                            Text(String(format: "요청 %.2f GiB · 필요한 여유 %.2f GiB · 재확인 여유 %.2f GiB · 부족 %.2f GiB", peak, required, free, event["shortfallGiB"] as? Double ?? 0))
                                .font(.caption).monospacedDigit()
                            let deleted = event["deletedCount"] as? Int ?? 0
                            let preserved = event["preservedCount"] as? Int ?? 0
                            Text("만료 등록 산출물 삭제 \(deleted)개 · 사용 중이거나 확인이 불확실해 보존 \(preserved)개 · 디스크 관측 변화 \(String(format: "%+.2f", event["observedChangeGiB"] as? Double ?? 0)) GiB")
                                .font(.caption).foregroundStyle(.secondary)
                            if event["outcome"] as? String == "blocked" {
                                Text("이번 시도에서 지울 수 있는 만료 등록 산출물이 없거나 안전 확인에 실패했습니다. 경로 점검과 감찰에서 정확한 후보를 확인하세요.")
                                    .font(.caption).foregroundStyle(.orange)
                                HStack {
                                    Button("큰 경로 점검") {
                                        selectedSection = "경로별 수상 항목 집중 점검"
                                        model.run("paths", refresh: true)
                                    }
                                    Button("감찰 실행") { model.run("analyse") }
                                }.disabled(model.busy)
                            }
                            if let error = event["cleanupError"] as? String, !error.isEmpty {
                                Text("안전 정리 오류 · \(error)").font(.caption).foregroundStyle(.orange)
                            }
                        }.padding(.vertical, 5)
                    }
                }
                    Divider().padding(.vertical, 4)
                    Label("용량 확보 알림과 작업 재개", systemImage: "bell.badge")
                        .font(.subheadline.bold())
                    Text("기존 StorageGuard 감시기가 대기 항목을 준비 상태로 바꾸면 상태 파일 변경을 받아 표시합니다. 필요한 여유 공간과 확인 시각을 보여주고 한 번 알립니다. 재개 문구는 복사하거나 ChatGPT 검토를 요청할 수 있으며, 원래 작업은 자동 실행하지 않습니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    capacityNotificationControls
                    if model.capacityWaits.isEmpty {
                        Text("등록된 용량 대기 작업이 없습니다.").foregroundStyle(.secondary)
                    }
                    ForEach(Array(model.capacityWaits.enumerated()), id: \.offset) { _, wait in
                        let ready = wait["state"] as? String == "ready"
                        VStack(alignment: .leading, spacing: 5) {
                            Text("\(ready ? "용량 확보됨" : "용량 대기 중") · \(wait["task"] as? String ?? "이름 없는 작업")")
                                .fontWeight(.semibold)
                                .foregroundStyle(ready ? .green : .secondary)
                            let free = (wait["freeGiB"] as? NSNumber)?.doubleValue ?? 0
                            let required = (wait["requiredGiB"] as? NSNumber)?.doubleValue ?? 0
                            let peak = (wait["peakGiB"] as? NSNumber)?.doubleValue ?? 0
                            Text(String(format: "현재 %.2f GiB · 필요 %.2f GiB · 작업 예상 사용량 %.2f GiB", free, required, peak))
                                .font(.caption).monospacedDigit()
                            if let timestamp = wait[ready ? "readyAt" : "createdAt"] as? NSNumber {
                                Text("\(ready ? "확보 확인" : "등록") · \(Date(timeIntervalSince1970: timestamp.doubleValue).formatted(date: .abbreviated, time: .standard))")
                                    .font(.caption2).foregroundStyle(.secondary)
                            }
                            if ready {
                                HStack {
                                    Button("재개 프롬프트 복사") { model.copyCapacityResumePrompt(wait) }
                                    Button("ChatGPT에 재개 문구 검토 요청") {
                                        model.requestGPT(model.capacityResumePrompt(wait))
                                    }.disabled(model.busy)
                                }
                            }
                        }.padding(.vertical, 5)
                    }
                chatSection
                section("Mole · 시스템 분석과 개발 산출물", icon: "magnifyingglass") {
                    Text("설치된 오픈소스 Mole을 사용합니다. 결과는 로컬에만 저장하며 AI에게 전달하지 않습니다.").font(.caption).foregroundStyle(.secondary)
                    HStack {
                        Button("시스템 상태 확인") { model.run("mole-status") }
                        Button("개발 산출물 정리 미리보기") { model.run("mole-preview") }
                    }.disabled(model.busy)
                    Text("미리보기는 최대 60초입니다. Mole 기본 검색 범위의 후보이며, 현재 작업에서 삭제 가능한지 별도 확인이 필요합니다.").font(.caption).foregroundStyle(.secondary)
                    let reports = model.data["mole"] as? [String: [String: Any]] ?? [:]
                    ForEach(["mole-status", "mole-preview"], id: \.self) { key in
                        if let report = reports[key] {
                            Text(key == "mole-status" ? "시스템 상태" : "정리 미리보기").fontWeight(.semibold)
                            Text(report["at"] as? String ?? "").font(.caption)
                            if report["incomplete"] as? Bool == true {
                                Text("시간 또는 표시 한도에 도달했습니다. 전체 스캔 결과가 아닙니다.").foregroundStyle(.orange)
                            }
                            if (report["exitCode"] as? Int ?? 0) != 0 {
                                Text("분석이 정상 완료되지 않았습니다. 아래 진단을 확인하세요.").foregroundStyle(.orange)
                            }
                            ScrollView { Text(report["output"] as? String ?? "").font(.system(size: 11, design: .monospaced)).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading) }.frame(maxHeight: 220)
                        }
                    }
                }
                section("빌드와 용량 변화", icon: "chart.line.uptrend.xyaxis") {
                    Text("작업 전후 전체 디스크 변화입니다. 동시 작업의 영향을 포함하므로 단일 작업 사용량으로 확정하지 않습니다.").font(.caption).foregroundStyle(.secondary)
                    if model.operations.isEmpty { Text("연결된 빌드 기록이 아직 없습니다. 기존 용량 가드를 통한 다음 작업부터 기록됩니다.").foregroundStyle(.secondary) }
                    ForEach(Array(model.operations.reversed().enumerated()), id: \.offset) { _, op in
                        HStack {
                            VStack(alignment: .leading) {
                                Text(op["task"] as? String ?? "이름 없는 작업").fontWeight(.medium)
                                let measuredPeak = (op["observedVolumePeakGiB"] as? Double).map { String(format: "%.2f GiB", $0) } ?? "미측정"
                                let executable = op["executable"] as? String ?? ""
                                let budget = op["peakGiB"] as? Double ?? 0
                                let operationDetails = executable + String(format: " · 예산 %.2f GiB / 관측 최대 ", budget) + measuredPeak
                                Text(operationDetails).font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            let delta = op["diskDeltaGiB"] as? Double ?? 0
                            Text(String(format: "%+.2f GiB", delta)).monospacedDigit().foregroundStyle(delta > (op["peakGiB"] as? Double ?? 0) ? .orange : .secondary)
                            Text((op["exitCode"] as? Int ?? -1) == 0 ? "종료" : "실패 / 중단").font(.caption)
                        }.padding(.vertical, 6)
                    }
                }
                section("Codex 작업 인계", icon: "arrow.trianglehead.2.clockwise.rotate.90") {
                    Text("공유 작업 기록에서 미완료·대기·인계 항목을 읽습니다. 이 목록은 마지막 체크포인트이며, 실제 채팅·lease 상태는 이어서 확인해야 합니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    TextField("작업명·앱 이름 검색", text: $taskFilter).textFieldStyle(.roundedBorder)
                    let taskStatus = (model.data["taskCheckpoints"] as? [String: Any])?["status"] as? String
                    if taskStatus != "ok" {
                        Text("작업 체크포인트를 읽지 못했습니다. 동기화된 상태로 간주하지 않습니다.").foregroundStyle(.orange)
                    } else if model.taskCheckpoints.isEmpty {
                        Text("현재 남아 있는 미완료 체크포인트가 없습니다.").foregroundStyle(.secondary)
                    } else {
                        let count = (model.data["taskCheckpoints"] as? [String: Any])?["openCount"] as? Int ?? model.taskCheckpoints.count
                        Text(taskFilter.isEmpty ? "미완료 체크포인트 \(count)개 · 최신 30개 표시" : "검색 결과 중 최대 30개 표시 · 전체 미완료 \(count)개")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    let recoveryStatus = (model.data["automaticRecovery"] as? [String: Any])?["status"] as? String
                    if recoveryStatus == "recovered" {
                        VStack(alignment: .leading, spacing: 5) {
                            Text("저장 공간을 확보했습니다. 이어서 진행할 AI 작업을 선택하세요.")
                                .fontWeight(.semibold)
                            Text("미완료 작업 중 공간 부족으로 멈춘 원래 Codex 대화가 있으면 아래 체크포인트에서 직접 확인하고 해당 항목의 ‘이 Codex 작업 이어가기’를 누르세요. 최신 체크포인트를 다시 읽고 선택한 원래 대화 하나에 재개 지시를 보냅니다.")
                                .font(.caption)
                            Text("자동으로 대화를 재개하지 않습니다. 작업 상태가 바뀌었거나 원래 대화를 확인할 수 없으면 이어가기를 중단합니다.")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(10)
                        .background(Color.accentColor.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
                    }
                    ForEach(Array(visibleTaskCheckpoints.enumerated()), id: \.offset) { _, task in
                        VStack(alignment: .leading, spacing: 5) {
                            HStack {
                                Text(task["title"]?.isEmpty == false ? task["title"]! : task["task"] ?? "이름 없는 작업")
                                    .fontWeight(.semibold)
                                Spacer()
                                Text(stateLabel(task["state"] ?? "")).font(.caption).foregroundStyle(.secondary)
                            }
                            if let next = task["next"], !next.isEmpty { Text("다음 · \(next)").font(.caption) }
                            if let blocker = task["blocker"], !blocker.isEmpty { Text("막힘 · \(blocker)").font(.caption).foregroundStyle(.orange) }
                            Text("체크포인트 기록 시각 · \(task["createdAt"] ?? "알 수 없음")")
                                .font(.caption2).foregroundStyle(.secondary)
                            if ["active", "partial"].contains(task["state"] ?? ""),
                               UUID(uuidString: task["owner"] ?? "") != nil {
                                Button("이 Codex 작업 이어가기") { model.confirmResumeTask(task) }
                                    .disabled(model.busy)
                            }
                        }.padding(.vertical, 6)
                    }
                    Divider()
                    Text("통합 대기 TODO · 피드백").fontWeight(.semibold)
                    Text("완료되지 않은 integration-backlog 항목을 함께 표시합니다. 이 목록은 읽기 전용이며, 작업 결과는 원래 저장소에 기록된 뒤 상태를 갱신하세요.")
                        .font(.caption).foregroundStyle(.secondary)
                    let todoStatus = (model.data["integrationTodos"] as? [String: Any])?["status"] as? String
                    if todoStatus != "ok" {
                        Text("통합 할 일 목록을 읽지 못했습니다. 동기화 상태로 간주하지 않습니다.").foregroundStyle(.orange)
                    } else if model.integrationTodos.isEmpty {
                        Text("남은 통합 TODO나 피드백이 없습니다.").foregroundStyle(.secondary)
                    } else {
                        let todos = model.data["integrationTodos"] as? [String: Any] ?? [:]
                        let count = todos["openCount"] as? Int ?? model.integrationTodos.count
                        Text("전체 미완료 \(count)개 · 정본 TODO 기록 \(todos["recordedCount"] as? Int ?? 0)개 · 기록 대기 \(todos["pendingCount"] as? Int ?? 0)개")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    ForEach(Array(visibleIntegrationTodos.enumerated()), id: \.offset) { _, item in
                        VStack(alignment: .leading, spacing: 5) {
                            HStack {
                                Text(item["title"] ?? "이름 없는 TODO").fontWeight(.semibold)
                                Spacer()
                                Text(item["status"] == "recorded" ? "정본에 기록됨" : item["status"] == "pending" ? "기록 대기" : item["status"] ?? "상태 미상")
                                    .font(.caption).foregroundStyle(item["status"] == "pending" ? .orange : .secondary)
                            }
                            if let blocker = item["blocker"], !blocker.isEmpty {
                                Text("막힘 · \(blocker)").font(.caption).foregroundStyle(.orange)
                            }
                            Text(item["repo"] ?? "").font(.caption2).foregroundStyle(.secondary).textSelection(.enabled)
                            if let note = item["note"], !note.isEmpty {
                                Text("정본 기록 · \(note)").font(.caption2).foregroundStyle(.secondary).textSelection(.enabled)
                            }
                        }.padding(.vertical, 6)
                    }
                }
                section("Codex 보관 대화 압축·복원", icon: "archivebox") {
                    Text("무손실 압축으로 보관 용량 1/4을 목표로 합니다. 압축 중인 대화는 이 화면에서 원문을 복원한 뒤 Codex에서 열어야 합니다. 활성 대화는 건드리지 않습니다.").font(.caption)
                    HStack {
                        Button("보관 용량 확인") { model.run("codex-archive-status") }
                        Button("원문 보존하며 압축 준비") { model.run("codex-archive-prepare") }
                        Button("검증된 압축본 적용…") { model.confirmColdArchive() }
                    }.disabled(model.busy)
                    let archive = model.data["codexArchiveStatus"] as? [String: Any] ?? [:]
                    if let base = archive["baselineAllocatedBytes"] as? Double, let used = archive["allocatedBytes"] as? Double, let projected = archive["projectedAllocatedBytes"] as? Double {
                        Text(String(format: "기준 %.2f GB · 현재 %.2f GB · 준비본 적용 시 %.2f GB · 1/4 목표 %.2f GB", base / 1e9, used / 1e9, projected / 1e9, base / 4e9)).font(.caption)
                    }
                    if archive["quarterMet"] as? Bool == true { Text("실측으로 보관 용량 1/4 목표를 충족했습니다.").foregroundStyle(.green) }
                    ForEach(Array(((archive["items"] as? [[String: Any]]) ?? []).filter { $0["status"] as? String == "cold" }.enumerated()), id: \.offset) { _, item in
                        HStack { Text(item["name"] as? String ?? "").font(.caption2).textSelection(.enabled); Spacer(); Button("원문 복원") { model.run("codex-archive-restore", name: item["name"] as? String) }.disabled(model.busy) }
                    }
                }
                section("목표 기반 공간 회수", icon: "checkmark.shield") {
                    Text("저장한 여유 공간 목표를 기준으로, 통합 완료 작업트리·이전 Codex 업데이트·동일한 중복 다운로드를 검토합니다. 활성 작업과 미통합 소스는 보존하며, 한 항목씩 확인 후 실행합니다.").font(.caption)
                    Button("회수 계획 새로 검사") { model.run("verified-recovery-plan") }.disabled(model.busy)
                    let plan = model.data["verifiedRecoveryPlan"] as? [String: Any] ?? [:]
                    if plan["goalMet"] as? Bool == true { Text("실측으로 목표를 충족했습니다. 추가 정리를 중단합니다.").foregroundStyle(.green) }
                    Text(plan["note"] as? String ?? "검사를 실행하면 최신 작업 소유권과 사용 상태를 확인합니다.").font(.caption).foregroundStyle(.secondary)
                    ForEach(Array(((plan["candidates"] as? [[String: Any]]) ?? []).enumerated()), id: \.offset) { _, item in
                        HStack {
                            VStack(alignment: .leading) { Text(item["path"] as? String ?? "").font(.caption).textSelection(.enabled); Text(item["kind"] as? String ?? "").font(.caption2) }
                            Spacer()
                            Button("검토 후 이 항목 회수") { model.confirmVerifiedRecovery(item) }.disabled(model.busy || plan["goalMet"] as? Bool == true)
                        }
                    }
                    if let last = (model.data["verifiedRecoveryReceipts"] as? [[String: Any]])?.last,
                       let before = last["freeBeforeBytes"] as? Double, let after = last["freeAfterBytes"] as? Double {
                        Text(String(format: "최근 실행 실측 %.2f → %.2f GB · 전체 볼륨 변화", before / 1e9, after / 1e9)).font(.caption)
                    }
                }
                section("Codex 작업트리 점검", icon: "externaldrive") {
                    Text("등록된 작업트리를 비교하고 충돌 없는 변경을 별도 브랜치의 병합 커밋 하나로 통합합니다. 원본 이력·작업트리·기준 브랜치는 보존합니다. 미커밋 변경은 소유 작업에서 먼저 검토·커밋해야 합니다. 통합만으로 디스크 공간이 회수되지는 않습니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    Button("작업트리 용량 새로 점검") { model.run("worktrees", refresh: true) }.disabled(model.busy)
                    Text("이미 기준 소스에 포함된 깨끗한 체크아웃은 회수 검토를 할 수 있습니다. 미커밋·미통합 변경이나 유일한 출력은 먼저 보존·통합해야 합니다.").font(.caption)
                    if let plan = model.data["retirementPreview"] as? [String: Any], plan["status"] as? String == "ready", let path = plan["path"] as? String {
                        Text("회수 검토 통과 · \(path)").font(.caption).textSelection(.enabled)
                        Button("검사한 작업트리 회수 승인…") { model.confirmWorktreeRetirement(path) }.disabled(model.busy)
                    }
                    ForEach(Array(model.worktrees.filter { $0["dirty"] as? Bool == false && $0["dirtyUnknown"] as? Bool == false && $0["aheadOfCheckpoint"] as? Int == 0 && $0["path"] as? String != $0["repo"] as? String }.prefix(40).enumerated()), id: \.offset) { _, item in
                        if let path = item["path"] as? String {
                            HStack { Text(path).font(.caption).textSelection(.enabled); Spacer(); Button("통합된 체크아웃 회수 검토") { model.run("retire-preview", name: path) }.disabled(model.busy) }
                        }
                    }
                    if let report = model.data["worktrees"] as? [String: Any] {
                        Text("조사 시각 · \(report["observedAt"] as? String ?? "이전 저장 기록")").font(.caption).foregroundStyle(.secondary)
                        if report["status"] as? String != "ok" {
                            Text(report["note"] as? String ?? "체크포인트를 읽지 못해 작업트리를 조사하지 않았습니다.").foregroundStyle(.orange)
                        } else {
                            Text("열린 체크포인트 \(report["checkpointCount"] as? Int ?? 0)개 · 저장소 \(report["repoCount"] as? Int ?? 0)개 · 작업트리 \(report["worktreeCount"] as? Int ?? 0)개 · 확인 필요 \(report["reviewCount"] as? Int ?? 0)개")
                                .font(.caption).foregroundStyle(.secondary)
                            if report["incomplete"] as? Bool == true {
                                Text("일부 저장소를 점검하지 못했거나 100개 한도에 도달했습니다.").foregroundStyle(.orange)
                            }
                            Text(report["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                            ForEach(Array(model.worktrees.prefix(30).enumerated()), id: \.offset) { _, item in
                                VStack(alignment: .leading, spacing: 4) {
                                    HStack {
                                        Text(item["branch"] as? String ?? "detached").fontWeight(.medium)
                                        Spacer()
                                        Text(String(format: "%.2f GB", ((item["logicalBytes"] as? NSNumber)?.doubleValue ?? 0) / 1_000_000_000)).monospacedDigit()
                                    }
                                    Text(item["path"] as? String ?? "").font(.caption).textSelection(.enabled)
                                    let ahead = item["aheadOfCheckpoint"] as? Int ?? -1
                                    let dirtyStatus = item["dirty"] as? Bool == true ? "미커밋 변경 있음" : "작업트리 깨끗함"
                                    let checkpointStatus = ahead < 0 ? "기준 비교 불가" : "체크포인트 기준 +\(ahead)개 커밋"
                                    let worktreeStatus = dirtyStatus + " · " + checkpointStatus
                                    Text(worktreeStatus)
                                        .font(.caption).foregroundStyle((item["dirty"] as? Bool == true || ahead != 0) ? .orange : .secondary)
                                    if item["dirty"] as? Bool != true, item["dirtyUnknown"] as? Bool != true, ahead > 0,
                                       item["path"] as? String != item["repo"] as? String {
                                        Button("안전 병합 미리보기") { model.run("merge-preview", name: item["path"] as? String) }
                                            .disabled(model.busy)
                                    }
                                }.padding(.vertical, 5)
                            }
                            if let plan = model.data["integrationPreview"] as? [String: Any] {
                                Text("원본 · \(plan["sourceRef"] as? String ?? "") · \((plan["sourceHead"] as? String ?? "").prefix(12))")
                                    .font(.caption).textSelection(.enabled)
                                Text("기준 · \(plan["targetRef"] as? String ?? "") · \((plan["targetHead"] as? String ?? "").prefix(12))")
                                    .font(.caption).textSelection(.enabled)
                                if plan["status"] as? String == "ready" {
                                    Text("텍스트 충돌 없음 · 빌드·동작 검증은 별도 필요").foregroundStyle(.green)
                                    Text(plan["summary"] as? String ?? "").font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                                    Button("원본 보존하고 통합 커밋 생성") { model.confirmIntegrate(plan) }.disabled(model.busy)
                                } else {
                                    Text("충돌 발견 · 생성 중단 · 원본 보존").foregroundStyle(.orange)
                                    Text(plan["details"] as? String ?? "").font(.caption).textSelection(.enabled)
                                }
                            }
                            if let integration = model.data["integration"] as? [String: Any],
                               integration["status"] as? String == "ok" {
                                Text("통합 후보 · \(integration["branch"] as? String ?? "")").font(.caption).textSelection(.enabled)
                                Text("커밋 · \(integration["mergedCommit"] as? String ?? "")").font(.caption).textSelection(.enabled)
                                Text(integration["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
                section("Google Drive 백업", icon: "externaldrive.badge.person.crop") {
                    Text("Space Keeper는 사용자 선택 파일을 Space Keeper 전용 위치에 새 백업으로 추가합니다. 권한은 drive.file로 제한하며, 기존 Drive 파일 목록은 읽거나 변경하지 않습니다. 업로드 전에 대상·이름·크기를 확인하고, 원격 크기와 MD5를 확인한 뒤 로컬 원본을 보존합니다.")
                        .font(.caption).foregroundStyle(.secondary)
                    let remotes = model.data["driveRemotes"] as? [String] ?? []
                    if remotes.isEmpty {
                        Text("Google Drive가 아직 연결되지 않았습니다.").foregroundStyle(.secondary)
                        Button("Aside에서 Google Drive 백업 연결") { model.reconnectDrive() }
                            .disabled(model.busy)
                    } else {
                        Text("연결된 전용 백업 위치: \(model.drivePath)")
                        Button("Google Drive 백업 연결 갱신") { model.reconnectDrive() }
                            .disabled(model.busy)
                        Text("로그인과 승인은 Aside에서 진행합니다. 재연결해도 Space Keeper가 만든 백업 위치만 확인합니다.")
                            .font(.caption).foregroundStyle(.secondary)
                        Button("백업할 파일 선택…") { model.selectDriveUpload() }
                            .disabled(model.busy || model.drivePath.isEmpty)
                        if let receipt = (model.data["driveUploads"] as? [[String: Any]])?.last,
                           receipt["remote"] as? String == model.driveRemote {
                            Text("최근 업로드 · \(receipt["path"] as? String ?? "") · \(receipt["verified"] as? Bool == true ? "크기·MD5 확인됨" : "확인 필요") · 원본 보존")
                                .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                        }
                    }
                }
                section("로컬 생성물 실제 정리", icon: "trash.circle") {
                    Text("저장된 작업트리 목록에서 정확한 생성물 경로만 확인합니다. 소스·설치 앱·기기 데이터는 제외합니다. 오래된 서명용 복제본은 사용 중인 것과 최신 2개를 보존합니다.").font(.caption).foregroundStyle(.secondary)
                    Button("정리 가능한 캐시 확인") { model.run("generated-review", timeout: 60) }.disabled(model.busy)
                    if let report = model.data["generatedReview"] as? [String: Any] {
                        let reportFresh = model.generatedReviewFresh
                        Text(String(format: "후보 추정 %.2f GB · APFS 실제 회수량은 다를 수 있습니다", (report["estimatedBytes"] as? Double ?? 0) / 1e9))
                        Text(report["observedAt"] as? String ?? "").font(.caption)
                        if !reportFresh {
                            Text("후보가 30분보다 오래됐습니다. 새로 확인하기 전에는 정리할 수 없습니다.")
                                .font(.caption).foregroundStyle(.orange)
                        }
                        if let inventory = report["inventory"] as? [String: Any], inventory["incomplete"] as? Bool == true {
                            let count = inventory["failedAnchorCount"] as? Int ?? 0
                            Text("일부 저장소 \(count)곳을 확인하지 못했습니다. 후보 목록이 불완전할 수 있으므로 표시된 후보만 검토하세요.")
                                .font(.caption).foregroundStyle(.orange)
                        }
                        Text(String(format: "서명 복제본 논리 크기 %.2f GB · 공유 블록 때문에 회수 가능 용량은 사전 확정할 수 없습니다", (report["sharedLogicalBytes"] as? Double ?? 0) / 1e9)).font(.caption).foregroundStyle(.secondary)
                        ForEach(Array((report["items"] as? [[String: Any]] ?? []).prefix(40).enumerated()), id: \.offset) { _, item in
                            if let path = item["path"] as? String {
                                HStack {
                                    Text(path).font(.caption).textSelection(.enabled)
                                    Spacer()
                                    Text(String(format: "%.2f GB", (item["allocatedBytes"] as? Double ?? 0) / 1e9))
                                    Button("검사 후 정리") { model.confirmGenerated(path) }.disabled(model.busy || !reportFresh)
                                }
                            }
                        }
                        let preserved = report["preserved"] as? [[String: Any]] ?? []
                        let safety = report["safetySummary"] as? [String: Any] ?? [:]
                        let missingRepoTasks = safety["missingRepoTaskCount"] as? Int ?? 0
                        let overlapPreserved = safety["overlapPreservedCount"] as? Int ?? 0
                        let missingRepoPreserved = safety["missingRepoPreservedCount"] as? Int ?? 0
                        if missingRepoTasks > 0 {
                            Text("미완료 작업 기록 중 저장소 경로가 없는 항목 \(missingRepoTasks)개가 있습니다. 관련 캐시 \(missingRepoPreserved)개는 소유권을 확인할 때까지 보존합니다. 작업 기록에 정본 저장소 경로를 넣고 다시 검사하세요.")
                                .font(.caption).foregroundStyle(.orange)
                        }
                        if overlapPreserved > 0 {
                            Text("진행 중 작업 저장소와 겹치는 캐시 (overlapPreserved)개는 작업이 끝나거나 저장소 경로가 정리될 때까지 보존합니다.")
                                .font(.caption).foregroundStyle(.orange)
                        }
                        DisclosureGroup("보존된 경로 \(preserved.count)개 · 이유와 다음 조치") {
                            ForEach(Array(preserved.enumerated()), id: \.offset) { _, item in
                                VStack(alignment: .leading) {
                                    Text(item["path"] as? String ?? "").font(.caption).textSelection(.enabled)
                                    Text(item["reason"] as? String ?? "확인 필요").font(.caption).foregroundStyle(.orange)
                                    Text("작업 소유권이나 저장소 경로를 확인한 뒤 ‘정리 가능한 캐시 확인’으로 다시 검사하세요. 이 화면은 보존 조건을 자동으로 해제하지 않습니다.").font(.caption2)
                                }.padding(.vertical, 3)
                            }
                        }
                    }
                }
                section("정리 원칙", icon: "shield.checkered") {
                    Text("등록된 임시 산출물 + 보존 기한 경과 + AI 정리 권고 + 사용 중 아님 + 사용자 실행 확인")
                    Text("완료된 재생성 가능 임시 산출물만 관리 폴더에 두고 아래에서 등록하세요. 작업 체크포인트는 남고, 활성·막힘·미통합 소스와 유일한 복구본은 자동 삭제하지 않습니다. 별도 감시 프로세스는 추가하지 않았습니다.").font(.caption).foregroundStyle(.secondary)
                    TextField("완료된 작업 키", text: $model.artifactOwner).textFieldStyle(.roundedBorder)
                    Button("임시 산출물 폴더 선택 · 8일 보관 등록") { model.registerOutputForEightDays() }.disabled(model.busy)
                    Button("기록 폴더 열기") { NSWorkspace.shared.open(FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/SpaceSteward")) }
                }
                section("실제 정리 결과", icon: "checkmark.circle") {
                    ForEach(Array((model.data["worktreeRetirements"] as? [[String: Any]] ?? []).reversed().enumerated()), id: \.offset) { _, receipt in
                        Text("체크아웃 회수 · \(receipt["path"] as? String ?? "")").font(.caption)
                        Text(receipt["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                    }
                    let folderCleanups = model.data["folderCleanups"] as? [[String: Any]] ?? []
                    ForEach(Array(folderCleanups.reversed().prefix(5).enumerated()), id: \.offset) { _, receipt in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(receipt["path"] as? String ?? "파일").fontWeight(.medium)
                            Text(receipt["note"] as? String ?? "휴지통으로 이동됨")
                                .font(.caption).foregroundStyle(.secondary)
                        }.padding(.vertical, 4)
                    }
                    let chatActions = model.data["chatActionHistory"] as? [[String: Any]] ?? []
                    ForEach(Array(chatActions.reversed().prefix(20).enumerated()), id: \.offset) { _, receipt in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(receipt["name"] as? String ?? "채팅 작업").fontWeight(.medium)
                            let status = receipt["status"] as? String ?? "unknown"
                            Text(status == "cancelled" ? "취소됨 · 아무것도 정리하지 않았습니다." :
                                 status == "failed" ? "실행 전 실패 · 후보를 보존했습니다." :
                                 status == "uncertain" ? "결과 확인 필요 · 실제 회수량을 다시 측정하세요." : status)
                            let estimate = (receipt["estimatedBytes"] as? NSNumber)?.int64Value ?? 0
                            let executionState = receipt["executionState"] as? String ?? "not-executed"
                            let outcome = executionState == "outcome-unknown"
                                ? "실제 회수량 미확인 · 다시 측정 필요"
                                : "실제 회수 0 B · 실행하지 않음"
                            Text("후보 크기 추정 \(ByteCountFormatter.string(fromByteCount: estimate, countStyle: .file)) · \(outcome)")
                                .font(.caption).foregroundStyle(.secondary)
                            Text(receipt["observedAt"] as? String ?? "시각 확인 불가")
                                .font(.caption2).foregroundStyle(.secondary)
                        }.padding(.vertical, 5)
                    }
                    let cleanups = model.data["cleanups"] as? [[String: Any]] ?? []
                    if cleanups.isEmpty && chatActions.isEmpty { Text("아직 앱에서 정리한 항목이 없습니다.").foregroundStyle(.secondary) }
                    ForEach(Array(cleanups.reversed().prefix(10).enumerated()), id: \.offset) { _, receipt in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(receipt["name"] as? String ?? "정리 항목").fontWeight(.medium)
                            let results = receipt["result"] as? [[String: Any]] ?? []
                            Text(results.contains(where: { $0["status"] as? String == "deleted" }) ? "삭제 확인됨" : "보존됨 · 사용 여부 또는 상태 재확인 필요")
                            Text(String(format: "정리 전후 전체 여유 공간 변화 %+.3f GB", receipt["netFreeChangeGB"] as? Double ?? 0)).font(.caption).foregroundStyle(.secondary)
                        }.padding(.vertical, 5)
                    }
                    let recoveryProgress = model.data["recoveryProgress"] as? [String: Any] ?? [:]
                    let recentCleanups = recoveryProgress["recentCleanups"] as? [[String: Any]] ?? []
                    if !recentCleanups.isEmpty {
                        ForEach(Array(recentCleanups.reversed().enumerated()), id: \.offset) { _, receipt in
                            let path = receipt["path"] as? String ?? "정리 항목"
                            VStack(alignment: .leading, spacing: 4) {
                                Text(URL(fileURLWithPath: path).lastPathComponent).fontWeight(.medium)
                                Text("정리 실행 확인됨")
                                if let before = receipt["freeBefore"] as? Double,
                                   let after = receipt["freeAfter"] as? Double {
                                    Text(String(format: "정리 직전·직후 볼륨 전체 여유 공간 변화 %+.3f GB", (after - before) / 1_000_000_000))
                                        .font(.caption).foregroundStyle(.secondary)
                                    Text("동시 작업과 APFS 회수 지연이 포함된 관측값이며, 이 항목만의 회수량으로 확정할 수 없습니다.")
                                        .font(.caption2).foregroundStyle(.secondary)
                                } else {
                                    Text("정리 전후 용량 기록이 없어 항목별 회수량을 확인할 수 없습니다.")
                                        .font(.caption).foregroundStyle(.orange)
                                }
                                Text(receipt["at"] as? String ?? "시각 확인 불가")
                                    .font(.caption2).foregroundStyle(.secondary)
                            }.padding(.vertical, 5)
                        }
                    } else if let receipt = (model.data["generatedReview"] as? [String: Any])?["lastCleanup"] as? [String: Any],
                              let path = receipt["path"] as? String,
                              let before = receipt["freeBefore"] as? Double,
                              let after = receipt["freeAfter"] as? Double {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(path).fontWeight(.medium)
                            Text(receipt["status"] as? String == "deleted" ? "GPT 권고 항목 삭제 확인됨" : "삭제 상태 확인 필요")
                            Text(String(format: "실제 여유 공간 변화 %+.3f GB", (after - before) / 1_000_000_000)).font(.caption).foregroundStyle(.secondary)
                        }.padding(.vertical, 5)
                    }
                }
                        }
                        .padding(24)
                    }
                    .onChange(of: model.chatTurns.count) { _, _ in
                        guard selectedSection == "공간 확보 채팅" else { return }
                        withAnimation(.easeOut(duration: 0.2)) {
                            scrollProxy.scrollTo("storage-chat-latest", anchor: .bottom)
                        }
                    }
                }
                .onChange(of: chatGPT.connected) { _, connected in
                    if connected { model.message = "ChatGPT 연결됨 · 저장 공간 질문을 보낼 수 있습니다." }
                    else { model.message = "ChatGPT 연결 해제됨" }
                }
                .onChange(of: selectedSection) { _, target in
                    withAnimation(.easeInOut(duration: 0.2)) {
                        expandedSection = target == "overview" ? nil : target
                    }
                }
                if selectedSection == "공간 확보 채팅" {
                    chatComposer
                }
            }
        }
            .background(appearance.background.ignoresSafeArea())
            .foregroundStyle(.primary)
            .tint(appearance.accent)
            .font(appearance.baseFont)
            .fontDesign(appearance.fontDesign)
            .dynamicTypeSize(appearance.dynamicTypeSize)
            .preferredColorScheme(appearance.colorScheme)
            .frame(minWidth: 840, minHeight: 700)
            .onAppear { model.observeCapacityWaitChanges(); model.run("snapshot", timeout: 30); chatGPT.reloadStatus() }
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
                model.refreshCapacityNotificationSettings()
            }
            .safeAreaInset(edge: .bottom) {
                if Bundle.main.object(forInfoDictionaryKey: "SpaceKeeperDevMode") as? Bool == true {
                    Text("개발 적용 버전 · \(Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "") · \(loadedRevisionLabel)")
                        .font(.caption).frame(maxWidth: .infinity).padding(6)
                }
            }
    }
    private var chatComposer: some View {
        VStack(alignment: .leading, spacing: 10) {
            if !chatGPT.onlyChatRouterAvailable {
                Label("Only Chat 로컬 라우터 주소 설정이 올바르지 않습니다. 최신 추천의 정확한 승인 문장은 연결 없이도 이 채팅에서 처리합니다.", systemImage: "exclamationmark.triangle")
                    .font(.subheadline).foregroundStyle(.secondary)
            }
            if let app = model.pendingChatApplicationRemoval?.first {
                let appName = app["name"] as? String ?? "선택한 앱"
                let size = (app["allocatedBytesEstimate"] as? NSNumber).map {
                    ByteCountFormatter.string(fromByteCount: $0.int64Value, countStyle: .file)
                } ?? "크기 확인 불가"
                VStack(alignment: .leading, spacing: 8) {
                    Label("\(appName) · 휴지통 이동 최종 확인", systemImage: "exclamationmark.triangle.fill")
                        .font(.subheadline.weight(.bold)).foregroundStyle(.orange)
                    Text(model.applicationRemovalDetails(for: [app]))
                        .font(.subheadline).fixedSize(horizontal: false, vertical: true)
                    HStack(spacing: 10) {
                        Button("취소") { model.cancelChatApplicationRemoval() }
                            .buttonStyle(.bordered)
                            .accessibilityLabel("\(appName) 앱 이동 승인 취소")
                        Button("이 앱만 휴지통으로 이동") { model.confirmChatApplicationRemoval() }
                            .buttonStyle(.borderedProminent).tint(.orange)
                            .disabled(model.busy || !model.analysisFreshForChatApproval)
                            .accessibilityLabel("\(appName), 약 \(size), 위험 확인 후 이 앱만 휴지통으로 이동")
                    }
                    Text("같은 결정을 채팅에 ‘정리 승인’ 또는 ‘이 앱만 휴지통으로 이동’이라고 입력해도 됩니다. 취소는 ‘취소’라고 입력하세요.")
                        .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                .padding(10).frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.orange.opacity(0.10), in: RoundedRectangle(cornerRadius: 12))
            }
            if model.pendingChatApprovalCandidateID != nil {
                Label("대화 안에 최종 확인 카드가 열렸습니다. 취소하거나 ‘이 후보만 정리’를 선택하세요.", systemImage: "exclamationmark.triangle.fill")
                    .font(.subheadline.weight(.medium)).foregroundStyle(.orange)
            } else if model.analysisFreshForChatApproval, model.generatedReviewFresh,
                      model.currentGeneratedRecommendations.count == 1 {
                HStack(spacing: 8) {
                    Text("후보 검토를 시작하려면")
                        .font(.subheadline).foregroundStyle(.secondary)
                    Button("정리 승인") { model.submitStorageChat("정리 승인") }
                        .buttonStyle(.borderedProminent)
                        .tint(.orange)
                        .disabled(model.busy)
                        .accessibilityHint("정리하지 않고 대화 안에 후보 확인 카드를 엽니다")
                    Text("확인 카드에서 한 번 더 선택해야 실행됩니다.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                .fixedSize(horizontal: false, vertical: true)
            } else if !model.currentGeneratedRecommendations.isEmpty,
                      model.analysisFreshForChatApproval, model.generatedReviewFresh {
                Label("원하는 후보의 ‘검토 후 정리’를 누르면 대화 안에 확인 카드가 열립니다.", systemImage: "checkmark.shield")
                    .font(.subheadline).foregroundStyle(.secondary)
            }
            if model.qaChatHarnessEnabled {
                HStack(spacing: 8) {
                    Button("QA 모의 · 취소") { model.startQAChatFailure(timeout: false) }
                        .accessibilityIdentifier("spacekeeper-qa-cancel")
                    Button("QA 모의 · 시간 초과") { model.startQAChatFailure(timeout: true) }
                        .accessibilityIdentifier("spacekeeper-qa-timeout")
                    Button("QA 모의 · 자동 회수 후보 없음") {
                        model.data["automaticRecovery"] = [
                            "status": "no-eligible-candidates",
                            "thresholdGiB": 30.0,
                            "freeBeforeBytes": 10 * 1_073_741_824,
                            "freeAfterBytes": 10 * 1_073_741_824,
                            "goalMet": false,
                            "reclaimedBytes": 0,
                            "actions": []
                        ]
                        selectedSection = "overview"
                    }
                    .accessibilityIdentifier("spacekeeper-qa-no-candidates")
                }
                .buttonStyle(.bordered)
                .disabled(model.busy)
            }
            HStack(alignment: .bottom, spacing: 14) {
                TextField(model.analysisFreshForChatApproval && model.generatedReviewFresh && !model.currentGeneratedRecommendations.isEmpty
                          ? "질문하거나 ‘정리 승인’이라고 입력"
                          : "저장 공간에 대해 질문 입력",
                          text: $auditQuestion, axis: .vertical)
                    .font(.system(size: 17))
                    .lineLimit(3...7)
                    .textFieldStyle(.plain)
                    .accessibilityLabel("공간 확보 질문")
                    .onSubmit { askAuditQuestion() }
                if model.busy && model.auditActive {
                    Button { model.cancelChatAnalysis() } label: { Label("분석 중단", systemImage: "stop.fill") }
                        .buttonStyle(.bordered)
                        .accessibilityHint("진행 중인 읽기 전용 분석 요청을 취소합니다. 파일이나 앱은 정리하지 않습니다.")
                } else {
                    Button { askAuditQuestion() } label: { Label("보내기", systemImage: "arrow.up") }
                        .buttonStyle(.borderedProminent)
                        .tint(appearance.accent)
                        .disabled(model.busy || auditQuestion.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 16)
            .background(appearance.background, in: RoundedRectangle(cornerRadius: 20))
            .overlay(RoundedRectangle(cornerRadius: 20).strokeBorder(.secondary.opacity(0.18)))
        }
        .padding(.horizontal, 28)
        .padding(.vertical, 14)
        .frame(maxWidth: .infinity)
        .background(.regularMaterial)
        .overlay(alignment: .top) { Divider() }
    }
    private var chatSection: some View {
                section("공간 확보 채팅", icon: "brain") {
                VStack(alignment: .leading, spacing: 20) {
                    HStack {
                        Label(chatGPT.connected ? "ChatGPT 연결 · " + chatGPT.accountEmail : "ChatGPT 미연결", systemImage: "person.crop.circle.badge.checkmark")
                        Spacer()
                        if chatGPT.connected {
                            Menu {
                                ForEach(chatGPT.availableModels) { option in
                                    Button {
                                        chatGPT.selectModel(option.slug)
                                    } label: {
                                        if option.slug == chatGPT.selectedModelSlug {
                                            Label(option.displayName, systemImage: "checkmark")
                                        } else {
                                            Text(option.displayName)
                                        }
                                    }
                                }
                                if !chatGPT.availableModels.isEmpty { Divider() }
                                Button {
                                    Task { await chatGPT.refreshAvailableModels() }
                                } label: {
                                    Label("모델 목록 새로고침", systemImage: "arrow.clockwise")
                                }
                            } label: {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text("사용 GPT").font(.caption)
                                    Text(chatGPT.selectedModelDisplayName ?? (chatGPT.loadingModels ? "모델 불러오는 중…" : "모델 선택"))
                                }
                            }
                            .accessibilityLabel("사용할 GPT 모델 선택")
                            .disabled(model.busy || chatGPT.loadingModels)
                        }
                        Button(chatGPT.checkingStoredSession ? "저장된 로그인 확인 중" : chatGPT.connected ? "연결 해제" : chatGPT.keychainNeedsApproval ? "저장된 로그인 사용 허용" : "ChatGPT 로그인") {
                            Task {
                                do {
                                    if chatGPT.connected { await chatGPT.disconnect() }
                                    else if chatGPT.keychainNeedsApproval { await chatGPT.unlockStoredSession() }
                                    else { try await chatGPT.signIn() }
                                } catch { model.message = error.localizedDescription }
                            }
                        }.disabled(model.busy || chatGPT.checkingStoredSession || chatGPT.authenticating || chatGPT.unlockingSession || chatGPT.loadingModels)
                    }
                    if let error = chatGPT.modelLoadError {
                        HStack {
                            Text(error).font(.caption).foregroundStyle(.orange)
                            Button("다시 불러오기") { Task { await chatGPT.refreshAvailableModels() } }
                                .disabled(model.busy || chatGPT.loadingModels)
                        }
                    }
                    if chatGPT.authenticating, chatGPT.pendingSignInURL != nil {
                        HStack(alignment: .top) {
                            Text(chatGPT.signInBrowserWarning ?? "로그인 화면이 비거나 열리지 않으면 링크를 복사해 원하는 브라우저 주소창에 붙여 넣으세요. 링크는 현재 로그인 시도에만 사용되며 다른 사람과 공유하지 마세요.")
                                .font(.caption)
                                .foregroundStyle(chatGPT.signInBrowserWarning == nil ? Color.secondary : Color.orange)
                            Spacer(minLength: 8)
                            Button("로그인 링크 복사") {
                                model.message = chatGPT.copyPendingSignInURL()
                                    ? "로그인 링크를 복사했습니다. 브라우저 주소창에 붙여 넣어 주세요."
                                    : "로그인 링크를 복사하지 못했습니다. 새 로그인 시도를 시작해 주세요."
                            }
                        }
                    }
                    DisclosureGroup(isExpanded: $chatContextExpanded) {
                    let goal = model.data["goalGB"] as? Double ?? (Double(model.targetFreeGB) ?? 70)
                    VStack(alignment: .leading, spacing: 16) {
                        HStack(alignment: .center) {
                            VStack(alignment: .leading, spacing: 3) {
                                Text("지금 사용 가능한 공간").font(.headline).foregroundStyle(.secondary)
                                if let current = model.data["freeGB"] as? Double {
                                    Text(String(format: "%.2f GB", current)).font(.system(size: 30, weight: .semibold, design: .rounded)).monospacedDigit()
                                } else {
                                    Text(model.busy ? "측정 중…" : "아직 측정되지 않았습니다").font(.title3.weight(.medium))
                                }
                            }
                            Spacer()
                            if let current = model.data["freeGB"] as? Double {
                                let remaining = max(0, goal - current)
                                Label(remaining == 0 ? "목표 달성" : String(format: "%.2f GB 더 필요", remaining),
                                      systemImage: remaining == 0 ? "checkmark.circle.fill" : "arrow.up.circle")
                                    .font(.headline).foregroundStyle(remaining == 0 ? .green : .orange)
                            }
                        }
                        if let current = model.data["freeGB"] as? Double, goal > 0 {
                            ProgressView(value: min(max(current / goal, 0), 1))
                                .accessibilityLabel("저장 공간 목표 진행률")
                        }
                        HStack(spacing: 10) {
                            Text("목표")
                            TextField("GB", text: $model.targetFreeGB)
                                .textFieldStyle(.roundedBorder).frame(width: 90)
                                .accessibilityLabel("목표 여유 공간 GB")
                            Text("GB")
                            Button("목표 저장") { model.run("set-goal", name: model.targetFreeGB) }.disabled(model.busy)
                        }
                        if let progress = model.data["recoveryProgress"] as? [String: Any],
                           let change = progress["changeSinceLastCleanupGB"] as? Double {
                            Text(String(format: "정리 전후의 전체 공간 변화 %+.2f GB", change)).font(.caption)
                            if let note = progress["note"] as? String, !note.isEmpty {
                                Text(note).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    .padding(16)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(appearance.accent.opacity(0.08), in: RoundedRectangle(cornerRadius: 14))

                    if let strategy = model.data["recoveryStrategy"] as? [String: Any] {
                        VStack(alignment: .leading, spacing: 8) {
                            Label("공간 확보 판단", systemImage: "checklist").font(.headline)
                            Text(strategy["nextStep"] as? String ?? "현재 측정과 후보를 확인하세요.")
                            if let prevention = strategy["preventionReview"] as? [String: Any] {
                                let groups = prevention["sourceGroups"] as? [[String: Any]] ?? []
                                if !groups.isEmpty {
                                    Text("동일 저장소의 여러 체크아웃 \(groups.count)건: 변경 커밋·복구 확인 후 통합과 축소를 검토하세요.")
                                }
                                Text(prevention["beforeNextBuild"] as? String ?? "").font(.caption)
                                Text(prevention["note"] as? String ?? "").font(.caption).foregroundStyle(.secondary)
                            }
                        }
                        .padding(14)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(appearance.accent.opacity(0.08), in: RoundedRectangle(cornerRadius: 14))
                    }

                    VStack(alignment: .leading, spacing: 8) {
                        Label("질문하면 최신 공간 상태와 안전한 선택지를 설명합니다.", systemImage: "sparkles")
                        .font(.title3.weight(.semibold))
                        Text("예: “60GB를 만들 수 있는 안전한 방법을 찾아줘”")
                        .font(.body).foregroundStyle(.secondary)
                        Label("앱이나 파일은 자동으로 지우지 않습니다. 정리 전 항목별 확인을 받습니다.", systemImage: "hand.raised.fill")
                            .font(.subheadline)
                    }
                    .padding(14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(appearance.background, in: RoundedRectangle(cornerRadius: 14))

                    if chatGPT.keychainNeedsApproval {
                        Label("저장된 로그인은 유지되어 있습니다. ‘저장된 로그인 사용 허용’을 누르면 다시 연결됩니다.", systemImage: "key.fill")
                            .font(.subheadline).foregroundStyle(.orange)
                    }
                    } label: {
                        Label("저장 공간 현황 · 목표 · 안내", systemImage: "internaldrive")
                            .font(.headline)
                    }
                    if model.busy {
                        HStack(spacing: 8) {
                            ProgressView().controlSize(.small)
                            Text(model.message).font(.subheadline)
                        }.padding(.vertical, 4)
                    }

                    if let exchange = latestChatExchange {
                        VStack(alignment: .leading, spacing: 14) {
                            HStack {
                                Spacer(minLength: 30)
                                VStack(alignment: .leading, spacing: 5) {
                                    Label("나", systemImage: "person")
                                        .font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                                    Text(exchange.question.content).font(.body).textSelection(.enabled)
                                }
                                .padding(13)
                                .frame(maxWidth: 520, alignment: .leading)
                                .background(appearance.accent.opacity(0.13), in: RoundedRectangle(cornerRadius: 16))
                            }
                            if let answer = exchange.answer {
                                Label("공간지킴이", systemImage: "sparkles")
                                    .font(.headline.weight(.semibold)).foregroundStyle(appearance.accent)
                                if !model.analysisFreshForChatApproval {
                                    Label("이 답변은 현재 측정과 다르거나 기준 시각이 오래됐습니다. 안전한 후보를 다시 확인하려면 새로 분석해 주세요.", systemImage: "clock.badge.exclamationmark")
                                        .font(.subheadline).foregroundStyle(.orange)
                                        .fixedSize(horizontal: false, vertical: true)
                                    Text(model.analysisMeasurementLabel)
                                        .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                                    Button("최신 측정으로 다시 분석") {
                                        model.run("analyse", question: "현재 저장 공간을 다시 측정하고 저장된 절대 여유공간 목표까지 부족한 양을 설명해 주세요. 현재 안전 검사를 통과한 후보들의 예상 총량과 부족분을 비교하고, 예상치라 실제 회수량을 보장하지 않는다고 밝혀 주세요. 이 요청은 읽기 전용 분석이며, 앞선 취소는 이전 실행에만 적용됩니다. 어떤 파일이나 앱도 이동하거나 삭제하지 마세요.")
                                    }
                                    .buttonStyle(.bordered)
                                    .disabled(model.busy)
                                } else {
                                    Text(model.analysisMeasurementLabel)
                                        .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                                }
                                let parts = chatAnswerParts(answer.content)
                                let hasInlineCandidateChoices = parts.summary.contains("\n• ") || parts.summary.contains("저장 목표 확인:")
                                let visibleSummary = hasInlineCandidateChoices ? parts.summary : chatPreview(parts.summary, sentenceLimit: 3)
                                VStack(alignment: .leading, spacing: 12) {
                                    Text(visibleSummary)
                                        .font(.system(size: 18)).lineSpacing(6).fixedSize(horizontal: false, vertical: true)
                                        .textSelection(.enabled)
                                    if !hasInlineCandidateChoices && parts.summary.count > visibleSummary.count {
                                        DisclosureGroup("전체 답변 보기") {
                                            Text(parts.summary).font(.body).lineSpacing(5)
                                                .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                                                .padding(.top, 6)
                                        }
                                        .font(.subheadline.weight(.medium))
                                    }
                                if let nextStep = parts.nextStep, !nextStep.isEmpty {
                                    VStack(alignment: .leading, spacing: 7) {
                                        Label("다음에 할 일", systemImage: "arrow.turn.down.right")
                                            .font(.subheadline.weight(.bold)).foregroundStyle(appearance.accent)
                                        Text(nextStep).font(.body.weight(.medium)).fixedSize(horizontal: false, vertical: true)
                                            .textSelection(.enabled)
                                    }
                                    .padding(12)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .background(appearance.accent.opacity(0.09), in: RoundedRectangle(cornerRadius: 12))
                                }
                                if let details = parts.details {
                                    DisclosureGroup("안전 안내와 실행 방법") {
                                        Text(details).font(.subheadline).lineSpacing(4)
                                            .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                                            .padding(.top, 6)
                                    }
                                    .font(.subheadline.weight(.medium))
                                }
                                generatedCandidateChatAction(answer: answer.content)
                                }
                                .padding(15)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(appearance.background, in: RoundedRectangle(cornerRadius: 16))
                            } else if model.busy {
                                Label("최신 측정값과 후보를 확인하고 있습니다.", systemImage: "hourglass")
                                    .font(.subheadline).foregroundStyle(.secondary)
                            }
                        }
                        .padding(16)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(15)
                        .background(appearance.accent.opacity(0.045), in: RoundedRectangle(cornerRadius: 18))
                        if !exchange.previous.isEmpty {
                            DisclosureGroup("이전 대화 \(exchange.previous.count)개 보기") {
                                ForEach(Array(exchange.previous.suffix(8).enumerated()), id: \.offset) { _, turn in
                                    VStack(alignment: .leading, spacing: 5) {
                                        Label(turn.role == "user" ? "내 질문" : "GPT 답변", systemImage: turn.role == "user" ? "person" : "sparkles")
                                            .font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                                        Text(turn.content).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                                    }
                                    .padding(10)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .background(appearance.background, in: RoundedRectangle(cornerRadius: 10))
                                }
                            }
                        }
                    } else if !model.chatTurns.isEmpty {
                        DisclosureGroup("저장된 대화 \(model.chatTurns.count)개 보기") {
                            ForEach(Array(model.chatTurns.suffix(8).enumerated()), id: \.offset) { _, turn in
                                VStack(alignment: .leading, spacing: 5) {
                                    Label(turn.role == "user" ? "내 질문" : "GPT 답변", systemImage: turn.role == "user" ? "person" : "sparkles")
                                        .font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                                    Text(turn.content).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                                }.padding(10).frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                    } else {
                        Text("질문을 보내면 답변이 여기에 표시됩니다. 대화와 작성 중 질문은 이 Mac에 저장됩니다.")
                            .font(.subheadline).foregroundStyle(.secondary)
                    }

                    if model.data["analysisRefreshFailed"] as? Bool == true {
                        Label("최신 분석이 완료되지 않았습니다. 이전 답변과 후보는 남아 있지만 기준이 오래되어 검토 버튼을 잠갔습니다. 오류: \(model.message)", systemImage: "exclamationmark.triangle")
                            .font(.subheadline).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                    } else if model.data["analysisRequiresRefresh"] as? Bool == true {
                        Label("최신 답변을 준비 중입니다. 이전 측정의 후보는 보이지만 새 분석이 끝날 때까지 검토 버튼은 잠겨 있습니다.", systemImage: "arrow.triangle.2.circlepath")
                            .font(.subheadline).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                    }
                    if latestChatExchange?.answer == nil, let summary = model.analysis["summary"] as? String {
                        VStack(alignment: .leading, spacing: 8) {
                            Label("최근 분석", systemImage: "doc.text.magnifyingglass").font(.headline)
                            Text(summary).font(.body).lineSpacing(4).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                            if let next = model.analysis["nextStep"] as? String, !next.isEmpty {
                                Label("다음 단계", systemImage: "arrow.turn.down.right").font(.subheadline.weight(.semibold))
                                Text(next).fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        .padding(14)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(appearance.accent.opacity(0.07), in: RoundedRectangle(cornerRadius: 14))
                    }
                    if let risk = model.analysis["risk"] as? String, !risk.isEmpty {
                        let level = risk == "critical" ? "높음" : risk == "warning" ? "주의" : risk == "normal" ? "낮음" : "확인 필요"
                        let color: Color = risk == "critical" ? .red : risk == "warning" ? .orange : .secondary
                        let currentBasis = model.analysisFreshForChatApproval
                        VStack(alignment: .leading, spacing: 6) {
                            Label("GPT 검토 위험도 · \(level) · \(currentBasis ? "현재 측정 기준" : "이전 측정 기준")",
                                  systemImage: currentBasis && risk == "normal" ? "checkmark.shield" : "exclamationmark.triangle")
                                .font(.subheadline.weight(.semibold)).foregroundStyle(currentBasis ? color : .orange)
                            if !currentBasis {
                                    Text("측정값이 달라졌거나 답변이 오래됐습니다. 이 위험 안내는 최신 상태를 반영하지 않을 수 있습니다.")
                                    .font(.caption).foregroundStyle(.orange)
                                Text(model.analysisMeasurementLabel)
                                    .font(.caption2).foregroundStyle(.secondary).textSelection(.enabled)
                            }
                            if let directive = model.analysis["supervisoryDirective"] as? String, !directive.isEmpty {
                                Text(directive).font(.subheadline).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                                Button("안내 복사") {
                                    NSPasteboard.general.clearContents()
                                    NSPasteboard.general.setString(directive, forType: .string)
                                }
                            }
                        }
                        .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                        .background(color.opacity(0.08), in: RoundedRectangle(cornerRadius: 12))
                    }
                    if model.unavailableGeneratedRecommendationCount > 0 {
                        Label("이전 AI 추천 \(model.unavailableGeneratedRecommendationCount)개는 최신 후보 검사에서 확인되지 않아 제외했습니다. 삭제할 수 없습니다. 최신 측정으로 다시 분석하세요.", systemImage: "exclamationmark.triangle")
                            .font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                    }
                    if !model.currentGeneratedRecommendations.isEmpty && !model.generatedReviewFresh {
                        Text("추천이 오래됐거나 후보 재검증이 실패해 실행할 수 없습니다. 먼저 캐시 후보를 새로 확인하세요.")
                            .font(.caption).foregroundStyle(.orange)
                    }
                    if !model.currentGeneratedRecommendations.isEmpty && model.generatedReviewFresh && !model.analysisFreshForChatApproval {
                        Label("답변 기준 시각이 오래됐거나 최신 측정과 달라 정리 검토가 잠겨 있습니다. 위의 ‘최신 측정으로 다시 분석’을 눌러 주세요. 파일은 이동하지 않았습니다.", systemImage: "clock.badge.exclamationmark")
                            .font(.subheadline).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                    }
                    if !model.currentGeneratedRecommendations.isEmpty {
                        DisclosureGroup(isExpanded: $model.generatedCandidateDetailsExpanded) {
                            ForEach(Array(model.currentGeneratedRecommendations.enumerated()), id: \.offset) { _, rec in
                        let candidateID = rec["candidateId"] as? String ?? ""
                        let candidates = (model.data["generatedReview"] as? [String: Any])?["items"] as? [[String: Any]] ?? []
                        let candidate = candidates.first { $0["candidateId"] as? String == candidateID }
                        let isPendingApproval = model.pendingChatApprovalCandidateID == candidateID
                        let candidatePath = candidate?["path"] as? String ?? "경로 확인 필요"
                        let candidateName = (candidatePath as NSString).lastPathComponent
                        let estimatedSize = ByteCountFormatter.string(fromByteCount: (candidate?["allocatedBytes"] as? NSNumber)?.int64Value ?? 0, countStyle: .file)
                        VStack(alignment: .leading, spacing: 6) {
                            Text(candidateName.isEmpty ? (rec["reason"] as? String ?? "정리 후보") : candidateName)
                                .font(.headline)
                            if let candidate {
                                Text(candidate["path"] as? String ?? "정확한 경로를 확인할 수 없음")
                                    .font(.caption.monospaced()).textSelection(.enabled)
                                Text("\(candidate["kind"] as? String ?? "생성 캐시") · 예상 크기 \(estimatedSize)")
                                    .font(.caption).foregroundStyle(.secondary)
                                Text("영향: \(candidate["impact"] as? String ?? "다음 빌드·다운로드 영향은 확인되지 않았습니다.")")
                                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                                Text("재생성: \(candidate["rebuild"] as? String ?? "방법을 확인할 수 없습니다.")")
                                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                                if candidate["sharedBlocksPossible"] as? Bool == true {
                                    Label("공유 블록 가능 · 실제 회수량이 예상보다 적거나 0일 수 있습니다.", systemImage: "exclamationmark.triangle")
                                        .font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                                }
                            } else {
                                Label("현재 검사 결과에서 항목을 찾을 수 없습니다. 삭제할 수 없습니다.", systemImage: "exclamationmark.triangle")
                                    .font(.caption).foregroundStyle(.orange)
                            }
                            Text("승인하면 이 경로만 재검사합니다. 사용 중이거나 상태가 바뀌었으면 보존합니다.")
                                .font(.caption2).foregroundStyle(.secondary)
                            if isPendingApproval, candidate != nil {
                                Label("\(candidateName) 최종 확인은 위 대화 답변에 열려 있습니다.", systemImage: "arrow.up.circle")
                                    .font(.caption).foregroundStyle(.secondary)
                            } else if !candidateID.isEmpty {
                                Button("검토 후 정리") { model.stageGeneratedApprovalFromCard(candidateID: candidateID) }
                                    .buttonStyle(.borderedProminent)
                                    .disabled(model.busy || !model.analysisFreshForChatApproval || !model.generatedReviewFresh)
                                    .accessibilityLabel("\(candidateName), 예상 \(estimatedSize), 위험 검토 후 정리 확인 열기")
                            }
                        }
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(appearance.background, in: RoundedRectangle(cornerRadius: 10))
                            }
                        } label: {
                            VStack(alignment: .leading, spacing: 4) {
                                Label("정리 후보 · \(model.currentGeneratedRecommendations.count)개", systemImage: "externaldrive.badge.minus")
                                    .font(.headline)
                                Text("눌러서 이름·크기·위험과 후보별 ‘검토 후 정리’를 확인하세요. 최종 확인 전에는 실행되지 않습니다.")
                                    .font(.subheadline).foregroundStyle(.secondary)
                            }
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(appearance.background, in: RoundedRectangle(cornerRadius: 12))
                    }
                    if !model.recommendations.isEmpty {
                        DisclosureGroup("파일 정리 검토 항목 \(model.recommendations.count)개") {
                            ForEach(Array(model.recommendations.enumerated()), id: \.offset) { _, rec in
                                HStack(alignment: .top) {
                                    VStack(alignment: .leading) {
                                        Text(rec["name"] as? String ?? "검토 대상").fontWeight(.semibold)
                                        Text(rec["reason"] as? String ?? "").font(.caption).lineLimit(2).truncationMode(.tail)
                                    }
                                    Spacer()
                                    if rec["action"] as? String == "cleanup", let name = rec["name"] as? String {
                                        if model.eligibleNames.contains(name) {
                                            if model.pendingChatArtifactName == name {
                                                VStack(alignment: .leading, spacing: 7) {
                                                    Label("이 산출물만 정리할까요?", systemImage: "exclamationmark.triangle.fill")
                                                        .font(.subheadline.weight(.bold)).foregroundStyle(.orange)
                                                    Text(rec["reason"] as? String ?? "등록된 정리 후보입니다.")
                                                        .font(.caption).fixedSize(horizontal: false, vertical: true)
                                                    HStack {
                                                        Button("취소") { model.cancelChatArtifactApproval() }.buttonStyle(.bordered)
                                                        Button("이 산출물만 정리") { model.confirmChatArtifactApproval() }
                                                            .buttonStyle(.borderedProminent).tint(.orange)
                                                            .disabled(model.busy || !model.analysisFreshForChatApproval)
                                                    }
                                                }
                                            } else {
                                                Button("검토 후 정리") {
                                                    model.stageArtifactApproval("\(name) 검토", name: name)
                                                }
                                                .buttonStyle(.bordered)
                                                .disabled(model.busy || !model.analysisFreshForChatApproval)
                                            }
                                        } else {
                                            Text("정리됨 / 상태 변경").font(.caption).foregroundStyle(.secondary)
                                        }
                                    } else { Text("보존 / 검토").font(.caption).foregroundStyle(.secondary) }
                                }
                                .padding(.vertical, 6)
                            }
                        }
                    }
                    DisclosureGroup(isExpanded: $model.applicationCandidateDetailsExpanded) {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("이 목록은 로컬 설치 앱 인벤토리만 다시 읽습니다. AI 분석을 호출하지 않으며, 앱을 옮기지 않습니다.")
                                .font(.caption).foregroundStyle(.secondary)
                            Button("설치 앱 목록 다시 확인") {
                                model.run("application-inventory", timeout: 90)
                            }
                            .buttonStyle(.bordered)
                            .disabled(model.busy || model.pendingChatApplicationRemoval != nil)
                            if !model.applicationInventoryFresh {
                                Label(model.applicationInventoryStatusText ?? "앱 인벤토리가 오래됐거나 아직 없습니다. 최신 목록을 확인할 때까지 이전 후보를 숨깁니다.", systemImage: "clock.badge.exclamationmark")
                                    .font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                            }
                            ForEach(Array(model.displayedVerifiedDeveloperApplications.enumerated()), id: \.offset) { _, app in
                                let selectionID = app["selectionId"] as? String ?? ""
                                let appName = app["name"] as? String ?? "설치 앱"
                                let isPending = model.pendingChatApplicationRemoval?.contains(where: { $0["selectionId"] as? String == selectionID }) ?? false
                                let removalBlockReasons = model.applicationRemovalBlockReasons(app)
                                let signingTeam = app["ownershipEvidence"] as? String == "verified-space-keeper-developer-team"
                                    ? "개발자 서명: Space Keeper 팀 확인됨"
                                    : "개발자 서명과 앱 제거 계약 일치 확인됨"
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(appName).fontWeight(.semibold)
                                    if let bytes = app["allocatedBytesEstimate"] as? NSNumber {
                                        let appSize = ByteCountFormatter.string(fromByteCount: bytes.int64Value, countStyle: .file)
                                        Label("약 \(appSize)", systemImage: "internaldrive")
                                            .font(.subheadline.weight(.medium))
                                        Text("버전 \(app["version"] as? String ?? "확인되지 않음") · 위치 \(app["location"] as? String ?? "확인되지 않음")")
                                            .font(.caption).foregroundStyle(.secondary)
                                        Text(signingTeam)
                                            .font(.caption).foregroundStyle(.secondary)
                                        Text("최근 사용 기록: \(displayedLastUse(app["lastUsedAt"]))")
                                            .font(.caption).foregroundStyle(.secondary)
                                        if isPending {
                                            Label("최종 확인은 화면 아래 고정된 앱 확인 카드에 표시됩니다.", systemImage: "arrow.down.circle")
                                                .font(.caption).foregroundStyle(.secondary)
                                        } else if !removalBlockReasons.isEmpty {
                                            ForEach(removalBlockReasons, id: \.self) { reason in
                                                Label(reason, systemImage: "exclamationmark.triangle")
                                                    .font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                                            }
                                        } else {
                                            Button("검토 후 이동") {
                                                model.stageApplicationRemovalFromChat(selectionID: selectionID, input: "\(appName) 검토")
                                            }
                                            .buttonStyle(.bordered)
                                            .disabled(model.busy || !model.applicationInventoryFresh)
                                            .accessibilityLabel("\(appName), 약 \(appSize), 검토 후 이동 확인 열기")
                                        }
                                    } else {
                                        Text("크기를 확인할 수 없어 앱을 보존합니다.")
                                            .font(.caption).foregroundStyle(.secondary)
                                    }
                                }.padding(.vertical, 6)
                            }
                            if model.applicationInventoryFresh && model.displayedVerifiedDeveloperApplications.isEmpty && !model.busy {
                                Text("설치 목록에서 Space Keeper 서명 또는 앱 서명과 일치하는 제거 계약을 확인한 앱이 없습니다. 일치하는 계약이 없는 앱은 표시하거나 이동하지 않습니다.")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    } label: {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(model.applicationInventoryFresh
                                 ? "서명·제거 계약 확인 앱 · \(model.displayedVerifiedDeveloperApplications.count)개"
                                 : "앱 후보 · 최신 설치 목록 필요")
                                .font(.headline)
                            Text("Space Keeper 서명 앱과 앱 자체 서명에 결속된 제거 계약이 있는 앱 및 이동 제한 사유를 표시합니다. 최종 확인 전에는 파일이나 사용자 데이터를 바꾸지 않습니다.")
                                .font(.subheadline).foregroundStyle(.secondary)
                        }
                    }
                    .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                    .background(appearance.background, in: RoundedRectangle(cornerRadius: 12))
                    if let receipts = model.data["applicationRemovalReceipt"] as? [[String: Any]], !receipts.isEmpty {
                        VStack(alignment: .leading, spacing: 4) {
                            Text("앱 이동 기록").font(.headline)
                            ForEach(Array(receipts.enumerated()), id: \.offset) { _, receipt in
                                if receipt["status"] as? String == "restored-to-original-location" {
                                    Text("\(receipt["name"] as? String ?? "앱") · \(receipt["restoredPath"] as? String ?? "원래 위치")로 복구됨")
                                } else {
                                    Text("\(receipt["name"] as? String ?? "앱") · \(receipt["trashName"] as? String ?? "휴지통")")
                                    if let verification = receipt["verification"] as? [String: Any] {
                                        let verified = verification["status"] as? String == "verified"
                                        let failed = (verification["failedChecks"] as? [String] ?? []).joined(separator: ", ")
                                        Text(verified
                                             ? "직후 확인 완료 · 앱 신원 · 프로세스 · helper · LaunchAgent"
                                             : "직후 확인 불완전 · \(failed.isEmpty ? "세부 상태 확인 필요" : failed)")
                                            .font(.caption)
                                            .foregroundStyle(verified ? Color.secondary : Color.orange)
                                    }
                                    ForEach(Array((receipt["launchAgents"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, service in
                                        Text("LaunchAgent \(service["label"] as? String ?? "") · \(service["status"] as? String == "unloaded-and-quarantined" ? "정상 해제 후 plist 격리" : "plist 격리") · \(service["trashName"] as? String ?? "")")
                                            .font(.caption).foregroundStyle(.secondary)
                                    }
                                    ForEach(Array((receipt["userData"] as? [[String: Any]] ?? []).enumerated()), id: \.offset) { _, data in
                                        Text("사용자 데이터 \(data["path"] as? String ?? "") · \(data["status"] as? String == "already-absent" ? "이미 없음" : "휴지통 격리") · \(data["trashName"] as? String ?? "")")
                                            .font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                            }
                            Text("앱 묶음 이동 기록입니다. 계약 정책에 따른 사용자 데이터 처리도 함께 표시합니다. 복구 항목은 원래 위치와 현재 설치 상태를 별도로 확인하세요.")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        .padding(10).frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.orange.opacity(0.09), in: RoundedRectangle(cornerRadius: 10))
                    }
                    Color.clear.frame(height: 1).id("storage-chat-latest")
                }
                }
        .confirmationDialog("선택한 앱만 휴지통으로 이동할까요?", isPresented: Binding(
            get: { model.pendingApplicationRemoval != nil },
            set: { if !$0 { model.cancelSelectedApplicationRemoval() } }
        ), titleVisibility: .visible) {
            Button("선택한 앱만 휴지통으로 이동", role: .destructive) {
                model.performSelectedApplicationRemoval()
            }
            Button("취소", role: .cancel) {
                model.cancelSelectedApplicationRemoval()
            }
        } message: {
            Text(model.applicationRemovalConfirmationDetails)
        }
    }

    @ViewBuilder
    func section<Content: View>(_ title: String, icon: String, @ViewBuilder content: @escaping () -> Content) -> some View {
        if selectedSection == title {
            DisclosureGroup(isExpanded: Binding(
                get: { expandedSection == title },
                set: { expandedSection = $0 ? title : nil }
            )) {
                content().padding(.top, 10)
            } label: {
                Label(title, systemImage: icon).font(.headline)
            }
            .id(title)
            .padding(appearance.spacing)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(appearance.background, in: RoundedRectangle(cornerRadius: appearance.radius))
        }
    }

    private var loadedRevisionLabel: String {
        guard let url = Bundle.main.url(forResource: "build-provenance", withExtension: "json"),
              let data = try? Data(contentsOf: url),
              let loaded = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return "확인 필요" }
        return String((loaded["sourceDigest"] as? String ?? "").prefix(12))
    }

    private func comparisonColumn(_ folder: [String: Any]) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(folder["path"] as? String ?? "").font(.caption.bold()).textSelection(.enabled)
            Text(String(format: "논리 크기 %.2f GB", (folder["logicalBytes"] as? Double ?? 0) / 1e9)).monospacedDigit()
            ForEach(Array((folder["items"] as? [[String: Any]] ?? []).prefix(10).enumerated()), id: \.offset) { _, item in
                Text(String(format: "%@ · %.2f GB", item["name"] as? String ?? "", (item["logicalBytes"] as? Double ?? 0) / 1e9)).font(.caption)
            }
            if folder["incomplete"] as? Bool == true { Text("일부 항목은 표시되지 않았습니다.").font(.caption).foregroundStyle(.orange) }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    private func askAuditQuestion() {
        let question = auditQuestion.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !question.isEmpty, question.count <= 500 else { return }
        auditQuestion = ""
        model.submitStorageChat(question)
    }

    private func stateLabel(_ state: String) -> String {
        ["in_progress": "기록상 진행 중", "active": "기록상 진행 중", "blocked": "기록상 막힘", "handoff": "인계 대기",
         "waiting_user": "사용자 조치 대기", "partial": "기록상 부분 완료", "pending": "시작 대기",
         "conflict": "충돌 확인 필요"][state] ?? "상태 확인 필요"
    }
}

private struct AuditCharacter: View {
    let image: NSImage
    let active: Bool

    var body: some View {
        Group {
            if active {
                if let url = Bundle.main.url(forResource: "space-keeper-working", withExtension: "mp4") {
                    LoopingCharacterVideo(url: url)
                } else {
                    EmptyView()
                }
            } else {
                Image(nsImage: image).resizable().scaledToFit()
            }
        }
        .frame(width: 92, height: 100)
        .accessibilityLabel(active ? "캐릭터가 망치로 오래된 빌드 상자를 부수는 작업 영상" : "공간지키미 감찰관")
    }
}

private struct LoopingCharacterVideo: NSViewRepresentable {
    let url: URL

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> AVPlayerView {
        let view = AVPlayerView()
        view.controlsStyle = .none
        let player = AVQueuePlayer()
        player.isMuted = true
        context.coordinator.player = player
        context.coordinator.looper = AVPlayerLooper(player: player, templateItem: AVPlayerItem(url: url))
        view.player = player
        player.play()
        return view
    }

    func updateNSView(_ view: AVPlayerView, context: Context) {
        if context.coordinator.player?.rate == 0 { context.coordinator.player?.play() }
    }

    static func dismantleNSView(_ view: AVPlayerView, coordinator: Coordinator) {
        coordinator.player?.pause()
        view.player = nil
    }

    final class Coordinator {
        var player: AVQueuePlayer?
        var looper: AVPlayerLooper?
    }
}

@main struct SpaceStewardApp: App {
    @NSApplicationDelegateAdaptor(SingleInstanceGuard.self) private var instanceGuard
    @StateObject private var appearance = LiveAppearance()
    init() {
        UNUserNotificationCenter.current().delegate = CapacityReadyNotificationDelegate.shared
    }
    var body: some Scene { Window("공간지키미", id: "main") { Dashboard().environmentObject(appearance) }.defaultSize(width: 940, height: 820) }
}
