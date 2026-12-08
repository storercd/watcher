import AppKit
import ApplicationServices
import SwiftUI
import WatcherKit

@MainActor
final class WatcherStore: ObservableObject {
    enum Phase: Equatable {
        case starting
        case running
        case failed(String)
    }

    @Published private(set) var phase: Phase = .starting
    @Published private(set) var watchers: [WatcherItem] = []
    @Published private(set) var settings = Settings()
    @Published private(set) var update: UpdateInfo?
    @Published var errorMessage: String?

    private let core = CoreProcess()
    private var client: APIClient?
    private var eventTask: Task<Void, Never>?
    private var promptedAccessibility = false
    private var promptedScreenRecording = false

    var visibleWatchers: [WatcherItem] {
        let groupedURLs = Set(
            watchers.flatMap { watcher in
                (watcher.linkedChildren ?? []).compactMap(\.url)
            }
        )
        return watchers.filter { watcher in
            guard watcher.type == "github_pr", let url = watcher.url else { return true }
            return !groupedURLs.contains(url)
        }
    }

    var unacknowledgedCount: Int { visibleWatchers.filter(\.unacknowledged).count }

    func start() {
        guard eventTask == nil else { return }
        phase = .starting
        eventTask = Task { [weak self] in
            guard let self else { return }
            do {
                let handshake = try await core.start()
                let client = APIClient(port: handshake.port, token: handshake.token)
                self.client = client
                for try await event in client.events() { apply(event) }
                if !Task.isCancelled { phase = .failed("The Watcher core stopped unexpectedly.") }
            } catch {
                if !Task.isCancelled { phase = .failed(error.localizedDescription) }
            }
            eventTask = nil
        }
    }

    func retry() {
        core.stop()
        eventTask?.cancel()
        eventTask = nil
        start()
    }

    func shutdown() {
        eventTask?.cancel()
        core.stop()
    }

    private func apply(_ event: EngineEvent) {
        switch event {
        case .state(let state):
            watchers = state.watchers
            settings = state.settings
            update = state.update
            phase = .running
        case .watcherAdded(let item):
            if let index = watchers.firstIndex(where: { $0.id == item.id }) {
                watchers[index] = item
            } else {
                watchers.append(item)
            }
        case .watcherUpdated(let item):
            if let index = watchers.firstIndex(where: { $0.id == item.id }) { watchers[index] = item }
        case .watcherRemoved(let id):
            watchers.removeAll { $0.id == id }
        case .watchersReordered(let ids):
            watchers = Self.ordered(watchers, by: ids)
        case .settingsChanged(let new):
            settings = new
        case .updateAvailable(let info):
            update = info
        case .notification:
            NSApp.requestUserAttention(.criticalRequest)
        }
        promptForMissingPermissions()
        applyWindowLevel()
        NSApp.dockTile.badgeLabel = unacknowledgedCount > 0 ? "\(unacknowledgedCount)" : nil
    }

    /// Re-asks for a permission the helper reported missing (e.g. after a reset), once per launch,
    /// so the user doesn't have to re-pick the app to trigger the system prompt.
    private func promptForMissingPermissions() {
        let details = watchers.map(\.detail)
        if !promptedAccessibility, details.contains(where: { $0.contains("Accessibility permission is not granted") }) {
            promptedAccessibility = true
            let prompt = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
            _ = AXIsProcessTrustedWithOptions([prompt: true] as CFDictionary)
        }
        if !promptedScreenRecording, details.contains(where: { $0.contains("Screen Recording permission is not granted") }) {
            promptedScreenRecording = true
            _ = CGRequestScreenCaptureAccess()
        }
    }

    private func applyWindowLevel() {
        let level: NSWindow.Level = settings.alwaysOnTop ? .floating : .normal
        for window in NSApp.windows where window.canBecomeMain { window.level = level }
    }

    func setSettings(_ patch: [String: Any]) { run { try await $0.updateSettings(patch) } }

    private func run(_ operation: @escaping (APIClient) async throws -> Void) {
        guard let client else { return }
        Task {
            do { try await operation(client) } catch { errorMessage = error.localizedDescription }
        }
    }

    /// Runs an operation whose failure the calling sheet wants to show inline.
    func perform(_ operation: (APIClient) async throws -> Void) async -> String? {
        guard let client else { return "Not connected to the Watcher core." }
        do {
            try await operation(client)
            return nil
        } catch { return error.localizedDescription }
    }

    private static func ordered(_ items: [WatcherItem], by ids: [String]) -> [WatcherItem] {
        let rank = Dictionary(uniqueKeysWithValues: ids.enumerated().map { ($1, $0) })
        return items.enumerated().sorted {
            (rank[$0.element.id] ?? ids.count + $0.offset) < (rank[$1.element.id] ?? ids.count + $1.offset)
        }.map(\.element)
    }

    /// Moves rows within a subset of the watchers (e.g. one tab), leaving the rest where they are.
    func move(_ subset: [WatcherItem], from source: IndexSet, to destination: Int) {
        var moved = subset
        moved.move(fromOffsets: source, toOffset: destination)
        let subsetIDs = Set(subset.map(\.id))
        var queue = moved.makeIterator()
        let ids = watchers.map { subsetIDs.contains($0.id) ? (queue.next()?.id ?? $0.id) : $0.id }
        watchers = Self.ordered(watchers, by: ids)
        run { try await $0.reorderWatchers(ids: ids) }
    }

    func moveToEdge(_ item: WatcherItem, in subset: [WatcherItem], top: Bool) {
        guard let index = subset.firstIndex(where: { $0.id == item.id }) else { return }
        move(subset, from: IndexSet(integer: index), to: top ? 0 : subset.count)
    }

    func acknowledge(_ item: WatcherItem) { run { try await $0.acknowledge(id: item.id) } }
    func nudgeCopilot(_ item: WatcherItem) { run { try await $0.nudgeCopilot(id: item.id) } }
    func mergePullRequest(watcherID: String, url: String?) {
        run { try await $0.mergePullRequest(id: watcherID, url: url) }
    }
    func remove(_ item: WatcherItem) { run { try await $0.removeWatcher(id: item.id) } }
    func pollNow() { run { try await $0.pollNow() } }
    func dismissUpdate() {
        guard let version = update?.version else { return }
        update = nil
        run { try await $0.dismissUpdate(version: version) }
    }
    func setMode(_ mode: String) { run { try await $0.updateSettings(["mode": mode]) } }
}
