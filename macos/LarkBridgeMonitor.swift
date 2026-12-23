import AppKit
import Foundation
import UserNotifications

// MARK: - API Models (matches http://127.0.0.1:<port>/api/overview)

struct DaemonInfo: Decodable {
    let online: Bool
    let pid: Int?
    let etime: String?
}

struct StatsInfo: Decodable {
    let running: Int
    let today_total: Int
    let today_done: Int
    let today_error: Int
}

struct ChildProcessInfo: Decodable {
    let pid: Int
    let comm: String
    let etime: String
    let tag: String?
    let args: String
}

struct RunSummary: Decodable {
    let run_id: String
    let status: String
    let started_at: String?
    let duration_ms: Int?
    let pid: Int?
    let policy_tier: String?
    let chat_id: String?
    let chat_label: String?
    let model: String?
    let prompt_preview: String?
    let current_step: String?
    let tool_count: Int?
    let workers_used: [String]?
    let result_preview: String?
    let last_message_preview: String?
    let error: String?
    let child_processes: [ChildProcessInfo]?
}

struct OverviewResponse: Decodable {
    let profile: String?
    let generated_at: String?
    let daemon: DaemonInfo
    let stats: StatsInfo
    let runs: [RunSummary]
}

// MARK: - Helpers

func formatDuration(ms: Int?) -> String {
    guard let ms = ms, ms >= 0 else { return "-" }
    if ms < 1000 { return "\(ms)ms" }
    let s = ms / 1000
    if s < 60 { return "\(s)s" }
    let m = s / 60
    let rem = s % 60
    if m < 60 { return String(format: "%dm%02ds", m, rem) }
    let h = m / 60
    return String(format: "%dh%02dm", h, m % 60)
}

func truncate(_ s: String?, maxLen: Int) -> String {
    guard let raw = s else { return "" }
    let cleaned = raw
        .replacingOccurrences(of: "\n", with: " ")
        .replacingOccurrences(of: "\r", with: " ")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    if cleaned.count <= maxLen { return cleaned }
    let idx = cleaned.index(cleaned.startIndex, offsetBy: max(1, maxLen - 1))
    return String(cleaned[..<idx]) + "…"
}

func statusIcon(_ status: String) -> String {
    switch status {
    case "running": return "⚡"
    case "done": return "✅"
    case "error": return "❌"
    case "killed", "interrupted": return "⏹"
    default: return "•"
    }
}

func statusText(_ status: String) -> String {
    switch status {
    case "running": return "运行中"
    case "done": return "已完成"
    case "error": return "失败"
    case "killed", "interrupted": return "已中断"
    default: return status
    }
}

// MARK: - App Delegate

final class MonitorAppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate, UNUserNotificationCenterDelegate {
    private let port: Int
    private let defaultProfile: String
    private let dashboardURLString: String
    private let overviewURL: URL
    private let notificationsKey: String

    private var statusItem: NSStatusItem!
    private var menu: NSMenu!
    private var pollTimer: Timer?
    private var tickTimer: Timer?

    private var lastOverview: OverviewResponse?
    private var lastFetchDate: Date?
    private var fetchFailed = false
    private var hasSeededStates = false
    private var knownRunStates: [String: String] = [:]
    private var unAuthorized = false

    private var activeProfile: String {
        if let p = lastOverview?.profile, !p.isEmpty { return p }
        return defaultProfile
    }

    private var notificationsEnabled: Bool {
        get {
            if UserDefaults.standard.object(forKey: notificationsKey) == nil { return true }
            return UserDefaults.standard.bool(forKey: notificationsKey)
        }
        set {
            UserDefaults.standard.set(newValue, forKey: notificationsKey)
        }
    }

    init(port: Int, profile: String) {
        self.port = port
        self.defaultProfile = profile
        self.dashboardURLString = "http://127.0.0.1:\(port)"
        self.overviewURL = URL(string: "http://127.0.0.1:\(port)/api/overview")!
        self.notificationsKey = "ai.lark-claude-router.menubar.\(profile).notificationsEnabled"
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        menu = NSMenu()
        menu.delegate = self
        statusItem.menu = menu

        setupNotifications()
        updateBarTitle()
        fetchOverview()

        pollTimer = Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { [weak self] _ in
            self?.fetchOverview()
        }
        tickTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            if let ov = self.lastOverview, ov.stats.running > 0 {
                self.updateBarTitle()
            }
        }
    }

    // MARK: - Notifications

    private func setupNotifications() {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound]) { [weak self] granted, _ in
            DispatchQueue.main.async {
                self?.unAuthorized = granted
            }
        }
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        openDashboard()
        completionHandler()
    }

    private func sendNotification(title: String, subtitle: String, body: String) {
        guard notificationsEnabled else { return }
        if unAuthorized {
            let content = UNMutableNotificationContent()
            content.title = title
            content.subtitle = subtitle
            content.body = body
            content.sound = .default
            let req = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
            UNUserNotificationCenter.current().add(req) { [weak self] err in
                if err != nil {
                    self?.sendOsascriptNotification(title: title, subtitle: subtitle, body: body)
                }
            }
        } else {
            sendOsascriptNotification(title: title, subtitle: subtitle, body: body)
        }
    }

    private func sendOsascriptNotification(title: String, subtitle: String, body: String) {
        // Passes strings strictly via argv (no shell interpolation, immune to quotes/injection).
        let script = """
        on run argv
            display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)
        end run
        """
        DispatchQueue.global(qos: .utility).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            proc.arguments = ["-e", script, "--", title, subtitle, body]
            proc.standardOutput = Pipe()
            proc.standardError = Pipe()
            try? proc.run()
        }
    }

    private func checkTransitions(overview: OverviewResponse) {
        if !hasSeededStates {
            for r in overview.runs {
                knownRunStates[r.run_id] = r.status
            }
            hasSeededStates = true
            return
        }

        for r in overview.runs {
            let prev = knownRunStates[r.run_id]
            let curr = r.status
            knownRunStates[r.run_id] = curr

            // Skip synthetic local preflight checks
            if r.chat_id == "oc_local_preflight" { continue }

            let transitionedToTerminal =
                (prev == "running" && (curr == "done" || curr == "error" || curr == "killed"))
                || (prev == nil && (curr == "done" || curr == "error" || curr == "killed"))

            if transitionedToTerminal {
                let chat = r.chat_label ?? r.chat_id ?? "Feishu Chat"
                let dur = formatDuration(ms: r.duration_ms)
                let tools = r.tool_count ?? 0
                let workers = (r.workers_used ?? ["claude"]).joined(separator: " → ")
                if curr == "done" {
                    let body = truncate(
                        (r.result_preview?.isEmpty == false ? r.result_preview : r.prompt_preview) ?? "任务已执行完成",
                        maxLen: 120
                    )
                    sendNotification(
                        title: "飞书任务已完成 · \(chat)",
                        subtitle: "耗时 \(dur) · 工具 \(tools) 次 · \(workers)",
                        body: body
                    )
                } else {
                    let body = truncate(
                        (r.error?.isEmpty == false ? r.error : r.current_step) ?? "任务未正常完成",
                        maxLen: 120
                    )
                    sendNotification(
                        title: "⚠️ 飞书任务\(statusText(curr)) · \(chat)",
                        subtitle: "耗时 \(dur) · 工具 \(tools) 次",
                        body: body
                    )
                }
            }
        }

        if knownRunStates.count > 300 {
            let activeIds = Set(overview.runs.map { $0.run_id })
            knownRunStates = knownRunStates.filter { activeIds.contains($0.key) }
        }
    }

    // MARK: - Networking

    private func fetchOverview() {
        var req = URLRequest(url: overviewURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 2.5)
        req.httpMethod = "GET"
        URLSession.shared.dataTask(with: req) { [weak self] data, resp, err in
            guard let self = self else { return }
            if err != nil || (resp as? HTTPURLResponse)?.statusCode != 200 || data == nil {
                DispatchQueue.main.async {
                    self.fetchFailed = true
                    self.updateBarTitle()
                }
                return
            }
            if let decoded = try? JSONDecoder().decode(OverviewResponse.self, from: data!) {
                DispatchQueue.main.async {
                    self.fetchFailed = false
                    self.lastOverview = decoded
                    self.lastFetchDate = Date()
                    self.checkTransitions(overview: decoded)
                    self.updateBarTitle()
                }
            }
        }.resume()
    }

    // MARK: - Menu Bar Title

    private func symbolImage(name: String, color: NSColor) -> NSImage? {
        guard let base = NSImage(systemSymbolName: name, accessibilityDescription: "Lark Bridge Monitor") else {
            return nil
        }
        let cfg = NSImage.SymbolConfiguration(pointSize: 12, weight: .semibold)
            .applying(NSImage.SymbolConfiguration(paletteColors: [color]))
        let img = base.withSymbolConfiguration(cfg)
        img?.isTemplate = false
        return img
    }

    private func updateBarTitle() {
        guard let button = statusItem.button else { return }
        let monoFont = NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .medium)

        if fetchFailed {
            button.image = symbolImage(name: "exclamationmark.circle.fill", color: .systemOrange)
            button.attributedTitle = NSAttributedString(string: " 看板离线", attributes: [.font: monoFont])
            button.toolTip = "无法连接本机看板服务 (\(dashboardURLString))"
            return
        }

        guard let ov = lastOverview else {
            button.image = symbolImage(name: "circle.dotted", color: .secondaryLabelColor)
            button.attributedTitle = NSAttributedString(string: " …", attributes: [.font: monoFont])
            button.toolTip = "正在连接 lark-claude-router 监控…"
            return
        }

        if !ov.daemon.online {
            button.image = symbolImage(name: "exclamationmark.triangle.fill", color: .systemRed)
            button.attributedTitle = NSAttributedString(string: " Bot离线", attributes: [.font: monoFont])
            button.toolTip = "lark-channel-bridge (\(activeProfile)) 未运行"
            return
        }

        let runningRuns = ov.runs.filter { $0.status == "running" }
        if runningRuns.isEmpty {
            button.image = symbolImage(name: "circle.fill", color: .systemGreen)
            button.attributedTitle = NSAttributedString(string: " 0", attributes: [.font: monoFont])
            button.toolTip = "Bot 在线 (\(activeProfile)) · 空闲（今日 \(ov.stats.today_total) 条任务）"
        } else {
            let extraMs = Int((Date().timeIntervalSince(lastFetchDate ?? Date())) * 1000)
            let primary = runningRuns[0]
            let liveMs = max(0, (primary.duration_ms ?? 0) + max(0, extraMs))
            let durStr = formatDuration(ms: liveMs)
            button.image = symbolImage(name: "bolt.fill", color: .systemBlue)
            button.attributedTitle = NSAttributedString(
                string: " \(runningRuns.count) · \(durStr)",
                attributes: [.font: monoFont]
            )
            let step = truncate(primary.current_step ?? "执行中…", maxLen: 60)
            button.toolTip = "\(primary.chat_label ?? "任务")：\(step)"
        }
    }

    // MARK: - Dropdown Menu Construction

    private func makeTwoLineItem(
        line1: String,
        line2: String?,
        action: Selector? = nil,
        line1Color: NSColor = .labelColor
    ) -> NSMenuItem {
        let item = NSMenuItem(title: line1, action: action, keyEquivalent: "")
        item.target = action != nil ? self : nil

        let attr = NSMutableAttributedString(
            string: line1,
            attributes: [
                .font: NSFont.systemFont(ofSize: 13, weight: .medium),
                .foregroundColor: line1Color,
            ]
        )
        if let sub = line2, !sub.isEmpty {
            attr.append(NSAttributedString(
                string: "\n  " + sub,
                attributes: [
                    .font: NSFont.systemFont(ofSize: 11, weight: .regular),
                    .foregroundColor: NSColor.secondaryLabelColor,
                ]
            ))
        }
        item.attributedTitle = attr
        return item
    }

    func menuWillOpen(_ menu: NSMenu) {
        menu.removeAllItems()
        fetchOverview()

        if fetchFailed || lastOverview == nil {
            let errItem = NSMenuItem(
                title: fetchFailed ? "⚠️ 未连接到本机看板 (\(dashboardURLString))" : "加载中…",
                action: nil,
                keyEquivalent: ""
            )
            errItem.isEnabled = false
            menu.addItem(errItem)
            menu.addItem(.separator())
            addFooterItems(to: menu)
            return
        }

        let ov = lastOverview!

        let daemonLine = ov.daemon.online
            ? "● Bot 在线 (\(activeProfile)) · PID \(ov.daemon.pid ?? 0) (\(ov.daemon.etime ?? "-"))"
            : "● Bot 未运行 (\(activeProfile))"
        let statsLine = "今日 \(ov.stats.today_total) 条 · 运行中 \(ov.stats.running) · 完成 \(ov.stats.today_done) · 异常 \(ov.stats.today_error)"
        let headerItem = makeTwoLineItem(
            line1: daemonLine,
            line2: statsLine,
            line1Color: ov.daemon.online ? .systemGreen : .systemRed
        )
        headerItem.isEnabled = false
        menu.addItem(headerItem)
        menu.addItem(.separator())

        let running = ov.runs.filter { $0.status == "running" }
        if !running.isEmpty {
            let sec = NSMenuItem(title: "正在执行（\(running.count)）", action: nil, keyEquivalent: "")
            sec.isEnabled = false
            menu.addItem(sec)

            let extraMs = Int((Date().timeIntervalSince(lastFetchDate ?? Date())) * 1000)
            for r in running.prefix(5) {
                let liveMs = max(0, (r.duration_ms ?? 0) + max(0, extraMs))
                let chat = r.chat_label ?? r.chat_id ?? "会话"
                let tools = r.tool_count ?? 0
                let workers = (r.workers_used ?? ["claude"]).joined(separator: "+")
                let title = "⚡ \(chat)  ·  \(formatDuration(ms: liveMs))  ·  工具 \(tools) (\(workers))"

                var subParts: [String] = []
                if let step = r.current_step, !step.isEmpty {
                    subParts.append(truncate(step, maxLen: 56))
                }
                if let cps = r.child_processes, !cps.isEmpty {
                    let tags = cps.prefix(3).map { "\($0.tag ?? $0.comm)(\($0.etime))" }.joined(separator: ", ")
                    subParts.append("↳ 子进程: \(tags)")
                }
                let item = makeTwoLineItem(
                    line1: title,
                    line2: subParts.joined(separator: "  |  "),
                    action: #selector(openDashboardAction),
                    line1Color: .systemBlue
                )
                menu.addItem(item)
            }
            menu.addItem(.separator())
        }

        let recent = ov.runs.filter { $0.status != "running" && $0.chat_id != "oc_local_preflight" }.prefix(6)
        let recentHeader = NSMenuItem(title: recent.isEmpty ? "暂无历史任务" : "最近任务", action: nil, keyEquivalent: "")
        recentHeader.isEnabled = false
        menu.addItem(recentHeader)

        for r in recent {
            let chat = r.chat_label ?? r.chat_id ?? "会话"
            let dur = formatDuration(ms: r.duration_ms)
            let tools = r.tool_count ?? 0
            let line1 = "\(statusIcon(r.status)) \(chat)  ·  \(dur)  ·  工具 \(tools)"
            let rawSummary: String?
            if r.status == "error" || r.status == "killed" {
                rawSummary = (r.error?.isEmpty == false ? r.error : r.current_step)
            } else {
                rawSummary = (r.prompt_preview?.isEmpty == false && !(r.prompt_preview?.contains("Legacy bridge log") ?? false))
                    ? r.prompt_preview
                    : (r.result_preview?.isEmpty == false ? r.result_preview : r.current_step)
            }
            let item = makeTwoLineItem(
                line1: line1,
                line2: truncate(rawSummary, maxLen: 58),
                action: #selector(openDashboardAction)
            )
            menu.addItem(item)
        }

        menu.addItem(.separator())
        addFooterItems(to: menu)
    }

    private func addFooterItems(to menu: NSMenu) {
        let openItem = NSMenuItem(title: "打开完整 Web 看板 (127.0.0.1:\(port))", action: #selector(openDashboardAction), keyEquivalent: "o")
        openItem.target = self
        menu.addItem(openItem)

        let notifTitle = notificationsEnabled ? "完成/异常系统通知：已开启 ✓" : "完成/异常系统通知：已关闭"
        let notifItem = NSMenuItem(title: notifTitle, action: #selector(toggleNotificationsAction), keyEquivalent: "")
        notifItem.target = self
        menu.addItem(notifItem)

        let testNotifItem = NSMenuItem(title: "发送测试通知", action: #selector(testNotificationAction), keyEquivalent: "")
        testNotifItem.target = self
        menu.addItem(testNotifItem)

        let refreshItem = NSMenuItem(title: "立即刷新", action: #selector(refreshNowAction), keyEquivalent: "r")
        refreshItem.target = self
        menu.addItem(refreshItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "退出菜单栏监控", action: #selector(quitAction), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)
    }

    // MARK: - Actions

    private func openDashboard() {
        if let url = URL(string: dashboardURLString) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openDashboardAction() {
        openDashboard()
    }

    @objc private func toggleNotificationsAction() {
        notificationsEnabled = !notificationsEnabled
    }

    @objc private func testNotificationAction() {
        sendNotification(
            title: "lark-claude-router 菜单栏监控已就绪",
            subtitle: "\(activeProfile) · 127.0.0.1:\(port)",
            body: "后续飞书任务完成或异常中断时，会自动在这里提醒你。"
        )
    }

    @objc private func refreshNowAction() {
        fetchOverview()
    }

    @objc private func quitAction() {
        NSApplication.shared.terminate(nil)
    }
}

// MARK: - Entry Point

var port = 8788
var profile = "default"
let args = CommandLine.arguments
if let idx = args.firstIndex(of: "--port"), idx + 1 < args.count, let parsed = Int(args[idx + 1]) {
    port = parsed
}
if let idx = args.firstIndex(of: "--profile"), idx + 1 < args.count, !args[idx + 1].isEmpty {
    profile = args[idx + 1]
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory) // Menu bar only — no Dock icon, no Cmd+Tab entry
let delegate = MonitorAppDelegate(port: port, profile: profile)
app.delegate = delegate
app.run()
