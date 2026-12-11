import SwiftUI
import UniformTypeIdentifiers
import WatcherKit

enum WatchTab: String, CaseIterable, Identifiable {
    case immediate = "Immediate"
    case longTerm = "Long Term"
    var id: String { rawValue }
}

struct ContentView: View {
    @EnvironmentObject var store: WatcherStore
    @State private var editing: WatcherItem?
    @State private var adding = false
    @State private var tab: WatchTab = .immediate
    @State private var mergeTarget: MergeTarget?
    @State private var draggingWatcherID: String?
    @State private var dropLocation: WatcherDropLocation?
    @State private var rowHeights: [String: CGFloat] = [:]

    private func items(in tab: WatchTab) -> [WatcherItem] {
        store.visibleWatchers.filter { $0.isLongTerm == (tab == .longTerm) }
    }

    private func tabTitle(_ tab: WatchTab) -> String {
        let waiting = items(in: tab).filter(\.unacknowledged).count
        return waiting > 0 ? "\(tab.rawValue) (\(waiting))" : tab.rawValue
    }

    var body: some View {
        VStack(spacing: 0) {
            if let update = store.update { UpdateBanner(update: update) }
            switch store.phase {
            case .starting:
                ProgressView("Starting Watcher core…").frame(maxWidth: .infinity, maxHeight: .infinity)
            case .failed(let message):
                VStack(spacing: 12) {
                    Image(systemName: "exclamationmark.triangle").font(.largeTitle)
                    Text(message).multilineTextAlignment(.center)
                    Button("Retry") { store.retry() }
                }
                .padding().frame(maxWidth: .infinity, maxHeight: .infinity)
            case .running:
                Picker("View", selection: $tab) {
                    ForEach(WatchTab.allCases) { Text(tabTitle($0)).tag($0) }
                }
                .pickerStyle(.segmented).labelsHidden()
                .padding(.horizontal, 10).padding(.vertical, 6)
                watcherList
            }
        }
        .frame(minWidth: 460, minHeight: 320)
        .toolbar {
            if BuildChannel.isDev {
                ToolbarItem(placement: .navigation) {
                    Text("DEV")
                        .font(.caption.bold()).foregroundStyle(.white)
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Capsule().fill(Color.orange))
                        .help("Local development build - not the official release")
                }
            }
            ToolbarItem {
                Menu {
                    ForEach(store.settings.modes, id: \.self) { mode in
                        Button {
                            store.setMode(mode)
                        } label: {
                            if store.settings.mode == mode {
                                Label(mode, systemImage: "checkmark")
                            } else {
                                Text(mode)
                            }
                        }
                    }
                } label: {
                    Text(store.settings.mode)
                }
                .help("Where notifications go: this Mac, or your phone via ntfy")
            }
            ToolbarItem {
                Button { store.pollNow() } label: { Label("Check now", systemImage: "arrow.clockwise") }
                    .help("Check all watchers now, instead of waiting for the next poll")
            }
            ToolbarItem {
                Button { adding = true } label: { Label("Add", systemImage: "plus") }
                    .help(tab == .longTerm
                        ? "Add a GitHub PR or issue to watch over hours or days"
                        : "Add a Jenkins job, GitHub PR or Actions run to watch")
            }
        }
        .sheet(isPresented: $adding) { WatcherForm(existing: nil, defaultLongTerm: tab == .longTerm) }
        .sheet(item: $editing) { WatcherForm(existing: $0, defaultLongTerm: false) }
        .alert("Something went wrong", isPresented: Binding(
            get: { store.errorMessage != nil }, set: { if !$0 { store.errorMessage = nil } })
        ) { Button("OK") {} } message: { Text(store.errorMessage ?? "") }
        .alert(item: $mergeTarget) { target in
            Alert(
                title: Text("Merge \(target.label)?"),
                message: Text("Watcher will merge this pull request using an authenticated GitHub account. Agent Merge does not need to be enabled."),
                primaryButton: .destructive(Text("Merge")) {
                    store.mergePullRequest(watcherID: target.watcherID, url: target.url)
                },
                secondaryButton: .cancel()
            )
        }
    }

    @ViewBuilder private func highlight(for item: WatcherItem) -> some View {
        if item.unacknowledged {
            switch item.status {
            case .success: (item.isMergedPullRequest ? Color.purple : Color.green).opacity(0.28)
            case .failure: Color.red.opacity(0.28)
            case .approvalRequired: Color.yellow.opacity(0.28)
            case .needsInput: Color.orange.opacity(0.28)
            default: Color.orange.opacity(0.28)
            }
        }
    }

    private func openableURL(_ item: WatcherItem) -> URL? {
        guard let text = item.url, !ProcessTarget.isProcessURL(text) else { return nil }
        return URL(string: text)
    }

    private func open(_ item: WatcherItem) {
        if let target = item.url.flatMap({ AppTarget(url: $0) }) {
            NSRunningApplication.runningApplications(withBundleIdentifier: target.bundleID).first?.activate()
        } else if let url = openableURL(item) {
            NSWorkspace.shared.open(url)
        }
    }

    @ViewBuilder private var watcherList: some View {
        let shown = items(in: tab)
        if shown.isEmpty {
            Text(tab == .longTerm
                ? "Nothing on the long-term list. Click + to watch a PR or issue for a merge, close or any activity."
                : "Nothing watched yet. Click + to add a Jenkins job, PR, Actions run or running app.")
                .foregroundStyle(.secondary).multilineTextAlignment(.center).padding()
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            List {
                ForEach(shown) { item in
                    WatcherRow(item: item) { child in
                        mergeTarget = MergeTarget(watcherID: item.id, child: child)
                    }
                        .contentShape(Rectangle())
                        .onTapGesture { open(item) }
                        .onDrag {
                            draggingWatcherID = item.id
                            dropLocation = nil
                            let provider = NSItemProvider()
                            provider.registerDataRepresentation(forTypeIdentifier: UTType.plainText.identifier, visibility: .ownProcess) { completion in
                                completion(Data(item.id.utf8), nil)
                                return nil
                            }
                            return provider
                        }
                        .onDrop(of: [.plainText], delegate: WatcherDropDelegate(
                            targetID: item.id, shown: shown, rowHeight: rowHeights[item.id] ?? 0,
                            draggingID: $draggingWatcherID, location: $dropLocation, store: store))
                        .background {
                            GeometryReader { geometry in
                                Color.clear
                                    .onAppear { rowHeights[item.id] = geometry.size.height }
                                    .onChange(of: geometry.size.height) { rowHeights[item.id] = $0 }
                            }
                        }
                        .overlay(alignment: dropLocation?.after == true ? .bottom : .top) {
                            if dropLocation?.targetID == item.id {
                                Rectangle().fill(Color.accentColor).frame(height: 3)
                                    .allowsHitTesting(false)
                            }
                        }
                        .listRowInsets(EdgeInsets())
                        .listRowBackground(highlight(for: item))
                        .contextMenu {
                            if item.unacknowledged { Button("Acknowledge") { store.acknowledge(item) } }
                            if openableURL(item) != nil {
                                Button(item.url.flatMap { AppTarget(url: $0) } != nil ? "Switch to App" : "Open in Browser") {
                                    open(item)
                                }
                            }
                            Button("Edit…") { editing = item }
                            if item.type == "copilot_session" {
                                Button("Nudge Copilot") { store.nudgeCopilot(item) }
                            }
                            if item.isMergeReady, let url = item.url {
                                Button("Merge Pull Request…") {
                                    mergeTarget = MergeTarget(watcherID: item.id, label: item.label, url: url)
                                }
                            }
                            Button("Move to Top") { store.moveToEdge(item, in: shown, top: true) }
                                .disabled(shown.first?.id == item.id)
                            Button("Move to Bottom") { store.moveToEdge(item, in: shown, top: false) }
                                .disabled(shown.last?.id == item.id)
                            Divider()
                            Button("Remove", role: .destructive) { store.remove(item) }
                    }
                }
            }
        }
    }
}

private struct WatcherDropLocation: Equatable {
    let targetID: String
    let after: Bool
}

private struct WatcherDropDelegate: DropDelegate {
    let targetID: String
    let shown: [WatcherItem]
    let rowHeight: CGFloat
    @Binding var draggingID: String?
    @Binding var location: WatcherDropLocation?
    let store: WatcherStore

    func validateDrop(info: DropInfo) -> Bool {
        guard let draggingID else { return false }
        return shown.contains { $0.id == draggingID }
    }

    func dropEntered(info: DropInfo) {
        updateLocation(info)
    }

    func dropUpdated(info: DropInfo) -> DropProposal? {
        updateLocation(info)
        return DropProposal(operation: .move)
    }

    func dropExited(info: DropInfo) {
        if location?.targetID == targetID { location = nil }
    }

    func performDrop(info: DropInfo) -> Bool {
        defer {
            draggingID = nil
            location = nil
        }
        guard let draggingID,
              let source = shown.firstIndex(where: { $0.id == draggingID }),
              let target = shown.firstIndex(where: { $0.id == targetID }) else { return false }
        let destination = target + (info.location.y >= rowHeight / 2 ? 1 : 0)
        if destination != source && destination != source + 1 {
            store.move(shown, from: IndexSet(integer: source), to: destination)
        }
        return true
    }

    private func updateLocation(_ info: DropInfo) {
        location = WatcherDropLocation(targetID: targetID, after: info.location.y >= rowHeight / 2)
    }
}

private struct MergeTarget: Identifiable {
    let watcherID: String
    let label: String
    let url: String?
    var id: String { "\(watcherID):\(url ?? label)" }

    init(watcherID: String, label: String, url: String?) {
        self.watcherID = watcherID
        self.label = label
        self.url = url
    }

    init(watcherID: String, child: LinkedWatcherChild) {
        self.init(watcherID: watcherID, label: child.label, url: child.url)
    }
}

struct WatcherRow: View {
    @EnvironmentObject var store: WatcherStore
    let item: WatcherItem
    let merge: (LinkedWatcherChild) -> Void
    @State private var expanded = true

    private func font(_ size: CGFloat, weight: Font.Weight = .regular) -> Font {
        .system(size: size * store.settings.fontScale, weight: weight)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .top, spacing: 10) {
                if !(item.linkedChildren ?? []).isEmpty {
                    Button { withAnimation { expanded.toggle() } } label: {
                        Image(systemName: expanded ? "chevron.down" : "chevron.right")
                            .font(font(10, weight: .semibold))
                    }
                    .buttonStyle(.plain)
                    .frame(width: 12, alignment: .center)
                    .padding(.top, 2)
                } else {
                    Color.clear.frame(width: 12)
                }
                Image(systemName: icon)
                    .foregroundStyle(color).font(font(15))
                    .frame(width: 22 * store.settings.fontScale)
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        ForEach(item.completionTags, id: \.self) { tag in
                            CompletionBadge(tag: tag, font: font)
                        }
                        Text(item.label).font(font(13, weight: .semibold))
                    }
                    Text(shownDetail)
                        .font(font(11)).foregroundStyle(.secondary).lineLimit(2)
                    if item.isLongTerm, let summary = longTermSummary {
                        Text(summary).font(font(10)).foregroundStyle(.secondary)
                    }
                    if !item.notes.isEmpty { Text(item.notes).font(font(10)).foregroundStyle(.tertiary) }
                    if let checked = item.lastChecked {
                        Text("Checked \(Date(timeIntervalSince1970: checked), style: .relative) ago")
                            .font(font(10)).foregroundStyle(.tertiary)
                    }
                }
                Spacer()
                if item.unacknowledged {
                    Button("Got it") { store.acknowledge(item) }
                        .help("Mark this linked task as seen")
                }
            }
            .padding(.vertical, 8)
            .padding(.horizontal, 10)

            if expanded {
                ForEach(item.linkedChildren ?? []) { child in
                    LinkedWatcherChildRow(child: child, font: font, merge: merge)
                }
            }
        }
        .help(item.url ?? "")
    }

    private var longTermSummary: String? {
        guard let trigger = item.trigger.flatMap(LongTermTrigger.init(rawValue:)) else { return nil }
        guard let seconds = item.pollInterval else { return "Alerts on: \(trigger.title)" }
        return "Alerts on: \(trigger.title) · checks every \(formatInterval(seconds))"
    }

    private var shownDetail: String {
        item.displayedDetail.isEmpty ? item.status.rawValue.capitalized : item.displayedDetail
    }

    private var icon: String {
        if item.isArchivedSession, (item.linkedChildren ?? []).isEmpty {
            return "archivebox.fill"
        }
        switch item.status {
        case .success: return "checkmark.circle.fill"
        case .failure: return "xmark.octagon.fill"
        case .error: return "exclamationmark.triangle.fill"
        case .approvalRequired: return "hand.raised.fill"
        case .needsInput: return "exclamationmark.bubble.fill"
        case .building: return "hammer.fill"
        case .idle: return "pause.circle"
        case .unknown: return "questionmark.circle"
        }
    }

    private var color: Color {
        if item.isMergedPullRequest { return .purple }
        if item.isArchivedSession, (item.linkedChildren ?? []).isEmpty { return .secondary }
        switch item.status {
        case .success: return .green
        case .failure: return .red
        case .error: return .orange
        case .approvalRequired: return .yellow
        case .needsInput: return .orange
        case .building: return .blue
        case .idle, .unknown: return .secondary
        }
    }
}

struct LinkedWatcherChildRow: View {
    let child: LinkedWatcherChild
    let font: (CGFloat, Font.Weight) -> Font
    let merge: (LinkedWatcherChild) -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 7) {
            Image(systemName: icon)
                .foregroundStyle(color)
                .font(font(11, .semibold))
                .frame(width: 16)
            VStack(alignment: .leading, spacing: 1) {
                HStack(spacing: 5) {
                    ForEach(child.completionTags, id: \.self) { tag in
                        CompletionBadge(tag: tag, font: font)
                    }
                    Text(child.label).font(font(10, .semibold))
                    Text(child.status.rawValue.replacingOccurrences(of: "_", with: " ").capitalized)
                        .font(font(9, .semibold))
                        .foregroundStyle(color)
                }
                Text(child.displayedDetail)
                    .font(font(10, .regular)).foregroundStyle(.secondary).lineLimit(2)
            }
            Spacer()
            if let url = child.url.flatMap(URL.init(string:)) {
                if child.canMerge {
                    Button {
                        merge(child)
                    } label: {
                        Image(systemName: "arrow.triangle.merge")
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(.green)
                    .controlSize(.small)
                    .help("Merge \(child.label)")
                }
                Button {
                    NSWorkspace.shared.open(url)
                } label: {
                    Image(systemName: "arrow.up.right.square")
                }
                .buttonStyle(.plain)
                .help("Open \(child.label)")
            }
        }
        .padding(.leading, 42)
        .padding(.trailing, 12)
        .padding(.vertical, 4)
        .background(Color.primary.opacity(0.025))
        .contentShape(Rectangle())
        .contextMenu {
            if child.canMerge {
                Button("Merge Pull Request…") { merge(child) }
            }
            if let url = child.url.flatMap(URL.init(string:)) {
                Button("Open in Browser") { NSWorkspace.shared.open(url) }
            }
        }
    }

    private var color: Color {
        if child.isMergedPullRequest { return .purple }
        if child.isArchivedSession { return .secondary }
        switch child.status {
        case .success: return .green
        case .failure: return .red
        case .error, .needsInput: return .orange
        case .approvalRequired: return .yellow
        case .building: return .blue
        case .idle, .unknown: return .secondary
        }
    }

    private var icon: String {
        if child.isArchivedSession { return "archivebox.fill" }
        return child.type == "copilot_session" ? "sparkles" : "arrow.triangle.branch"
    }
}

struct CompletionBadge: View {
    let tag: String
    let font: (CGFloat, Font.Weight) -> Font

    var body: some View {
        Text(tag.uppercased())
            .font(font(9, .bold))
            .padding(.horizontal, 6).padding(.vertical, 1)
            .background(Capsule().fill(tag == "merged" ? Color.purple : Color.gray))
            .foregroundStyle(.white)
    }
}

struct UpdateBanner: View {
    @EnvironmentObject var store: WatcherStore
    let update: UpdateInfo

    var body: some View {
        HStack {
            Text("Update available: \(update.name)")
            Spacer()
            if let url = URL(string: update.url) { Button("Download") { NSWorkspace.shared.open(url) } }
            Button("Dismiss") { store.dismissUpdate() }
        }
        .padding(8).background(.yellow.opacity(0.25))
    }
}

func formatInterval(_ seconds: Double) -> String {
    if seconds >= 86400, seconds.truncatingRemainder(dividingBy: 86400) == 0 { return "\(Int(seconds / 86400)) d" }
    if seconds >= 3600, seconds.truncatingRemainder(dividingBy: 3600) == 0 { return "\(Int(seconds / 3600)) h" }
    return "\(Int((seconds / 60).rounded())) min"
}
