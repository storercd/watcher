import Foundation

public enum WatchStatus: String, Codable, Sendable {
    case unknown, idle, building, success, failure, error
    case approvalRequired = "approval_required"
    case needsInput = "needs_input"
}

private func representsMergedPullRequest(type: String, url: String?, detail: String) -> Bool {
    let isPullRequest = type == "github_pr" || (type == "github_item" && url?.contains("/pull/") == true)
    let normalizedDetail = detail.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return isPullRequest && (normalizedDetail == "merged" || normalizedDetail.hasSuffix(" - merged"))
}

private func representsArchivedSession(type: String, detail: String) -> Bool {
    let normalizedDetail = detail.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return type == "copilot_session"
        && (normalizedDetail == "archived" || normalizedDetail.contains(" - archived"))
}

private func detailWithoutCompletionTags(_ detail: String, tags: [String]) -> String {
    var result = detail
    for tag in tags {
        let trimmed = result.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.caseInsensitiveCompare(tag) == .orderedSame {
            return ""
        }
        result = result.replacingOccurrences(
            of: " - \(tag)",
            with: "",
            options: [.caseInsensitive]
        )
    }
    return result.trimmingCharacters(in: .whitespacesAndNewlines)
}

public struct WatcherItem: Codable, Identifiable, Equatable, Sendable {
    public let id: String
    public var type: String
    public var label: String
    public var notes: String
    public var url: String?
    public var status: WatchStatus
    public var detail: String
    public var lastChecked: Double?
    public var unacknowledged: Bool
    /// "immediate" or "long_term"; nil when talking to an older core.
    public var category: String?
    /// Long-term trigger: "closed", "activity" or "checks".
    public var trigger: String?
    /// Seconds between checks for this watcher; nil uses the global interval.
    public var pollInterval: Double?
    public var linkedChildren: [LinkedWatcherChild]?
    public var canMerge: Bool?

    public var isMergeReady: Bool { canMerge == true }

    public var isLongTerm: Bool { category == "long_term" }
    public var isMergedPullRequest: Bool {
        representsMergedPullRequest(type: type, url: url, detail: detail)
    }
    public var isArchivedSession: Bool {
        representsArchivedSession(type: type, detail: detail)
    }
    public var completionTags: [String] {
        var tags: [String] = []
        if isArchivedSession { tags.append("archived") }
        if isMergedPullRequest { tags.append("merged") }
        return tags
    }
    public var displayedDetail: String {
        detailWithoutCompletionTags(detail, tags: completionTags)
    }

    enum CodingKeys: String, CodingKey {
        case id, type, label, notes, url, status, detail
        case lastChecked = "last_checked"
        case unacknowledged, category, trigger
        case pollInterval = "poll_interval"
        case linkedChildren = "linked_children"
        case canMerge = "can_merge"
    }
}

public struct LinkedWatcherChild: Codable, Identifiable, Equatable, Sendable {
    public let id: String
    public let type: String
    public let label: String
    public let url: String?
    public let status: WatchStatus
    public let detail: String
    public var canMerge: Bool

    enum CodingKeys: String, CodingKey {
        case id, type, label, url, status, detail
        case canMerge = "can_merge"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        type = try c.decode(String.self, forKey: .type)
        label = try c.decode(String.self, forKey: .label)
        url = try c.decodeIfPresent(String.self, forKey: .url)
        status = try c.decode(WatchStatus.self, forKey: .status)
        detail = try c.decode(String.self, forKey: .detail)
        canMerge = try c.decodeIfPresent(Bool.self, forKey: .canMerge) ?? false
    }

    public var isMergedPullRequest: Bool {
        representsMergedPullRequest(type: type, url: url, detail: detail)
    }
    public var isArchivedSession: Bool {
        representsArchivedSession(type: type, detail: detail)
    }
    public var completionTags: [String] {
        var tags: [String] = []
        if isArchivedSession { tags.append("archived") }
        if isMergedPullRequest { tags.append("merged") }
        return tags
    }
    public var displayedDetail: String {
        detailWithoutCompletionTags(detail, tags: completionTags)
    }
}

/// Events a long-term watcher can alert on, as accepted by the API.
public enum LongTermTrigger: String, CaseIterable, Sendable {
    case closed, activity, checks

    public var title: String {
        switch self {
        case .closed: return "Merged / closed"
        case .activity: return "Any activity"
        case .checks: return "Checks finished"
        }
    }

    /// Triggers that make sense for a GitHub URL (checks only exist on pull requests).
    public static func available(for url: String) -> [LongTermTrigger] {
        url.contains("/pull/") ? allCases : allCases.filter { $0 != .checks }
    }
}

public struct Settings: Codable, Equatable, Sendable {
    public var mode: String
    public var ntfyServer: String
    public var ntfyTopic: String
    public var pollInterval: Double
    public var renotifyOnRestart: Bool
    public var autoNudgeAgentMerge: Bool
    public var modes: [String]
    public var fontScale: Double
    public var alwaysOnTop: Bool

    enum CodingKeys: String, CodingKey {
        case mode
        case fontScale = "font_scale"
        case alwaysOnTop = "always_on_top"
        case ntfyServer = "ntfy_server"
        case ntfyTopic = "ntfy_topic"
        case pollInterval = "poll_interval"
        case renotifyOnRestart = "renotify_on_restart"
        case autoNudgeAgentMerge = "auto_nudge_agent_merge"
        case modes
    }

    public init(
        mode: String = "At Desk", ntfyServer: String = "", ntfyTopic: String = "",
        pollInterval: Double = 30, renotifyOnRestart: Bool = false, autoNudgeAgentMerge: Bool = false,
        modes: [String] = ["At Desk", "Away"],
        fontScale: Double = 1.0, alwaysOnTop: Bool = false
    ) {
        self.fontScale = fontScale
        self.alwaysOnTop = alwaysOnTop
        self.mode = mode
        self.ntfyServer = ntfyServer
        self.ntfyTopic = ntfyTopic
        self.pollInterval = pollInterval
        self.renotifyOnRestart = renotifyOnRestart
        self.autoNudgeAgentMerge = autoNudgeAgentMerge
        self.modes = modes
    }
}

extension Settings {
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        mode = try c.decode(String.self, forKey: .mode)
        ntfyServer = try c.decode(String.self, forKey: .ntfyServer)
        ntfyTopic = try c.decode(String.self, forKey: .ntfyTopic)
        pollInterval = try c.decode(Double.self, forKey: .pollInterval)
        renotifyOnRestart = try c.decode(Bool.self, forKey: .renotifyOnRestart)
        autoNudgeAgentMerge = try c.decodeIfPresent(Bool.self, forKey: .autoNudgeAgentMerge) ?? false
        modes = try c.decode([String].self, forKey: .modes)
        fontScale = try c.decodeIfPresent(Double.self, forKey: .fontScale) ?? 1.0
        alwaysOnTop = try c.decodeIfPresent(Bool.self, forKey: .alwaysOnTop) ?? false
    }
}

public struct UpdateInfo: Codable, Equatable, Sendable {
    public var version: String
    public var url: String
    public var name: String
}

public struct EngineState: Codable, Sendable {
    public var watchers: [WatcherItem]
    public var settings: Settings
    public var update: UpdateInfo?
}

/// A decoded Server-Sent Event from `/v1/events`.
public enum EngineEvent: Sendable {
    case state(EngineState)
    case watcherAdded(WatcherItem)
    case watcherUpdated(WatcherItem)
    case watcherRemoved(id: String)
    case watchersReordered(ids: [String])
    case settingsChanged(Settings)
    case updateAvailable(UpdateInfo)
    case notification(title: String, message: String, id: String)
}

public struct Handshake: Codable, Sendable {
    public let port: Int
    public let token: String
}
