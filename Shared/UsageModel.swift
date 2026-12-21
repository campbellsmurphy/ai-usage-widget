import SwiftUI

enum UsageConfig {
    static let host = Secrets.aggregatorHost
    static let token = Secrets.aggregatorToken
    /// Tailscale first, then the aggregator's LAN address. The tailnet is the only
    /// route away from home, but the phone's VPN is not always up, and when it is off
    /// a 100.x address just black-holes until the request times out.
    static var hosts: [String] { [host, Secrets.aggregatorLANHost].filter { !$0.isEmpty } }
    static func url(host: String, force: Bool = false) -> URL {
        URL(string: "http://\(host)/usage.json?k=\(token)" + (force ? "&force=1" : ""))!
    }
    /// The aggregator caches for 20 minutes and is the only thing that talks to
    /// Anthropic, so refreshing on the same cadence never touches the upstream budget.
    static let refreshInterval: TimeInterval = 20 * 60
}

struct UsagePayload: Decodable {
    var claude: ClaudeUsage?
    var grok: GrokUsage?
    var gemini: GeminiUsage?
    var codex: CodexUsage?
    /// Muse Code (Meta). Same shape as Codex: a plan plus labelled windows.
    var muse: CodexUsage?
    var antigravity: AntigravityUsage?
    var tokens: TokenUsage?
    var codexTokens: TokenUsage?
    var grokTokens: TokenUsage?
    var agyTokens: TokenUsage?
    var costTotal: CostTotal?
    var updated: TimeInterval?

    struct CostTotal: Decodable {
        var currency: String?
        var total: Double?
        var parts: [String: Double]?
    }
    var stale: Bool?
    var claudeError: String?
    var claudeSource: String?
    var antigravityStale: Bool?
    var codexStale: Bool?
    var museStale: Bool?
    /// Set locally and never decoded: this reading came off the phone's own disk cache
    /// because no route to the aggregator answered. Distinct from `stale`, which the
    /// aggregator sets when *it* is serving its last good reading. Conflating the two
    /// made a phone that simply could not reach the network report an aggregator fault.
    var fromCache: Bool? = nil

    enum CodingKeys: String, CodingKey {
        case claude, grok, gemini, codex, antigravity, tokens, updated, stale
        case codexTokens = "codex_tokens"
        case grokTokens = "grok_tokens"
        case agyTokens = "agy_tokens"
        case costTotal = "cost_total"
        case claudeError = "claude_error"
        case claudeSource = "claude_source"
        case antigravityStale = "antigravity_stale"
        case codexStale = "codex_stale"
        case muse
        case museStale = "muse_stale"
    }

    var updatedDate: Date? { updated.map { Date(timeIntervalSince1970: $0) } }

    /// Every metric that has hit its ceiling. Surfaced loudly: at 100% the limit is
    /// actively blocking work, which is the one case worth interrupting for.
    var atLimit: [String] {
        var hits: [String] = []
        func check(_ label: String, _ pct: Double?) {
            if let p = pct, p >= 100 { hits.append(label) }
        }
        if claude?.ok == true, let l = claude?.limits {
            check("Claude 5-hour", l.session?.percent)
            check("Claude weekly", l.weeklyAll?.percent)
            check("Claude \(l.weeklyScoped?.model ?? "scoped") weekly", l.weeklyScoped?.percent)
        }
        if grok?.ok == true { check("Grok weekly", grok?.percent) }
        if codex?.ok == true {
            for w in codex?.windows ?? [] { check("Codex \(w.label ?? "limit")", w.percent) }
        }
        if muse?.ok == true {
            for w in muse?.windows ?? [] { check("Muse \(w.label ?? "limit")", w.percent) }
        }
        if antigravity?.ok == true {
            for g in antigravity?.groups ?? [] {
                // Prefixed so "Claude and GPT models" reads as Antigravity's own pool,
                // not the Claude plan or Codex, which have their own rows.
                let n = "AGY (\(g.name ?? "unnamed pool"))"
                check("\(n) weekly", g.weeklyUsed)
                check("\(n) 5-hour", g.fiveHourUsed)
            }
        }
        return hits
    }
}

struct ClaudeUsage: Decodable {
    var ok: Bool?
    var limits: Limits?
    var limitReset: LimitReset?
    var error: String?

    enum CodingKeys: String, CodingKey {
        case ok, limits, error
        case limitReset = "limit_reset"
    }

    /// A promotional reset of every Claude window at once. Unlike a Codex credit it needs no
    /// limit to be hit first, so it can be spent at any time.
    struct LimitReset: Decodable {
        var left: Int?
        var label: String?
        var expiresAt: String?
        var usableNow: Bool?
        /// One entry per grant: they lapse months apart and do not all clear the same limit.
        var grants: [Grant]?

        struct Grant: Decodable {
            var left: Int?
            var expiresAt: String?
            var allModels: Bool?

            enum CodingKeys: String, CodingKey {
                case left
                case expiresAt = "expires_at"
                case allModels = "all_models"
            }
        }

        enum CodingKeys: String, CodingKey {
            case left, label, grants
            case expiresAt = "expires_at"
            case usableNow = "usable_now"
        }
    }

    struct Limits: Decodable {
        var session: Limit?
        var weeklyAll: Limit?
        var weeklyScoped: Limit?

        enum CodingKeys: String, CodingKey {
            case session
            case weeklyAll = "weekly_all"
            case weeklyScoped = "weekly_scoped"
        }
    }

    struct Limit: Decodable {
        var percent: Double?
        var resetsAt: String?
        var model: String?

        enum CodingKeys: String, CodingKey {
            case percent
            case resetsAt = "resets_at"
            case model
        }

        var resetsDate: Date? { resetsAt.flatMap(UsageDate.parse) }
    }
}

struct GrokUsage: Decodable {
    var ok: Bool?
    var percent: Double?
    var window: String?
    var resetsAt: String?

    enum CodingKeys: String, CodingKey {
        case ok, percent, window
        case resetsAt = "resets_at"
    }

    var resetsDate: Date? { resetsAt.flatMap(UsageDate.parse) }

    /// This is now the weekly SuperGrok subscription quota, not the 2-hour chat
    /// limiter the aggregator used to read.
    var windowLabel: String { window == "weekly" ? "GROK wk" : "GROK" }
}

/// The ChatGPT plan quota behind Codex, relayed by the collector. Which windows exist depends
/// on the plan, so they arrive as a list rather than fixed fields.
struct CodexUsage: Decodable {
    var ok: Bool?
    var plan: String?
    /// Muse only: "login" (the CLI plan itself) or "web" (the dev.meta.ai team quota,
    /// read while the 5-hour window is idle; matched the login figures on 2026-10-18).
    var source: String?
    var windows: [Window]?
    var credits: Credits?
    /// Free early resets the plan has banked; spending one refills an exhausted window.
    var resetCredits: Int?
    /// How many of those can be applied right now. Held is not the same as usable: a credit
    /// sits at applicable 0 until a window is actually exhausted, which is why ChatGPT's own
    /// usage screen shows nothing while one is on the account.
    var resetCreditsApplicable: Int?
    /// Soonest expiry among held credits; each lapses about 30 days after it is granted.
    var resetCreditExpiresAt: String?
    /// The aggregator's call: "redeem" (spent with a long stretch to run), "bank" (spent,
    /// but the window rolls on its own soon), or "held" (nothing spent yet).
    var resetCreditAdvice: String?
    var resetCreditBackInHours: Double?
    var error: String?
    /// Set only when the collector is replaying its last good reading.
    var readingAge: Int?

    enum CodingKeys: String, CodingKey {
        case ok, plan, windows, credits, error, source
        case resetCredits = "reset_credits"
        case resetCreditsApplicable = "reset_credits_applicable"
        case resetCreditExpiresAt = "reset_credit_expires_at"
        case resetCreditAdvice = "reset_credit_advice"
        case resetCreditBackInHours = "reset_credit_back_in_hours"
        case readingAge = "reading_age"
    }

    /// Paid usage beyond the plan limits. Separate from the windows: it is what is left
    /// to spend once a window is full, not a share of one.
    struct Credits: Decodable {
        var balance: Double?
        var unlimited: Bool?
        var overageLimitReached: Bool?

        enum CodingKeys: String, CodingKey {
            case balance, unlimited
            case overageLimitReached = "overage_limit_reached"
        }

        var text: String {
            if unlimited == true { return "unlimited" }
            guard let balance else { return "unknown" }
            return balance == balance.rounded()
                ? "\(Int(balance)) credits" : String(format: "%.2f credits", balance)
        }
    }

    struct Window: Decodable, Identifiable {
        var label: String?
        var percent: Double?
        var resetsAt: String?
        /// OpenAI keeps handing out resets before the advertised time, so the aggregator
        /// estimates one from how long this window has actually been lasting. Present
        /// only while the estimate is still ahead of now and earlier than advertised.
        var expectedResetsAt: String?
        /// How many completed windows the estimate is built from.
        var expectedWindows: Int?

        enum CodingKeys: String, CodingKey {
            case label, percent
            case resetsAt = "resets_at"
            case expectedResetsAt = "expected_resets_at"
            case expectedWindows = "expected_windows"
        }

        var id: String { label ?? "window" }
        var resetsDate: Date? { resetsAt.flatMap(UsageDate.parse) }
        var expectedResetsDate: Date? { expectedResetsAt.flatMap(UsageDate.parse) }
    }

    var frozen: Bool { readingAge != nil }

    var frozenNote: String {
        let age = readingAge.map(UsageStyle.ageText) ?? "some time"
        return error == "auth_expired"
            ? "Codex login has expired on the collector, frozen \(age) ago. Run codex there to refresh it."
            : "Codex unreachable (\(error ?? "unknown")), frozen \(age) ago."
    }

    /// The headline for the widget: the weekly cap when there is one, else whatever exists.
    var headline: Window? {
        windows?.first { $0.label == "weekly" } ?? windows?.first
    }
}

struct GeminiUsage: Decodable {
    var ok: Bool?
    var percent: Double?
}

/// Antigravity's own quota panel, relayed by the collector (the only machine that can read it).
/// The upstream API reports what is *left*; the collector already inverts it to used.
struct AntigravityUsage: Decodable {
    var ok: Bool?
    var groups: [Group]?
    var error: String?
    /// Seconds since the last reading that actually came from Antigravity. Non-nil only
    /// when the collector is replaying a cached reading because the RPC was unreachable.
    var readingAge: Int?

    enum CodingKeys: String, CodingKey {
        case ok, groups, error
        case readingAge = "reading_age"
    }

    /// Antigravity quit, or its quota RPC stopped answering: the numbers below are the
    /// last known ones, not current.
    var frozen: Bool { readingAge != nil }

    var frozenNote: String {
        let age = readingAge.map(UsageStyle.ageText) ?? "some time"
        return error == "not_running"
            ? "Antigravity is not running, frozen \(age) ago."
            : "Antigravity unreachable (\(error ?? "unknown")), frozen \(age) ago."
    }

    struct Group: Decodable {
        var name: String?
        var weeklyUsed: Double?
        var weeklyResetsAt: String?
        var fiveHourUsed: Double?
        var fiveHourResetsAt: String?

        enum CodingKeys: String, CodingKey {
            case name
            case weeklyUsed = "weekly_used"
            case weeklyResetsAt = "weekly_resets_at"
            case fiveHourUsed = "five_hour_used"
            case fiveHourResetsAt = "five_hour_resets_at"
        }

        var weeklyResetsDate: Date? { weeklyResetsAt.flatMap(UsageDate.parse) }
    }

    var gemini: Group? { groups?.first { $0.name?.localizedCaseInsensitiveContains("gemini") == true } }
    var thirdParty: Group? { groups?.first { $0.name?.localizedCaseInsensitiveContains("claude") == true } }
}

/// Claude Code token history, computed from local session logs on the collector.
/// Covers the CLI only -- not claude.ai, and not Grok or Antigravity, neither of
/// which exposes token counts at all.
struct TokenUsage: Decodable {
    var ok: Bool?
    var messages: Int?
    var apiMessages: Int?
    var billed: Int?
    var cacheRead: Int?
    var input: Int?
    var output: Int?
    var cacheCreation: Int?
    var models: [String: Int]?
    var days: [Day]?
    var cost: Cost?
    var byProject: [ProjectRow]?
    var week: Week?
    var error: String?

    /// The current weekly plan window, split by share of list-rate cost. Shares rather
    /// than tokens, because a cache read and an Opus output token are not worth the same.
    struct Week: Decodable {
        var start: String?
        var byModel: [Share]?
        var byActivity: [Share]?
        var sessions: [Session]?
        /// Models used this week that have no price row, so no share could be worked out.
        var unpriced: [Unpriced]?

        struct Unpriced: Decodable, Identifiable {
            var name: String
            var tokens: Int
            var id: String { name }
        }

        struct Share: Decodable, Identifiable {
            var name: String
            var share: Double
            var id: String { name }
        }

        struct Session: Decodable, Identifiable {
            var id: String
            var name: String
            var share: Double
            var activity: String?
        }

        enum CodingKeys: String, CodingKey {
            case start, sessions, unpriced
            case byModel = "by_model"
            case byActivity = "by_activity"
        }
    }

    /// Billed tokens by the working directory the session ran from. A proxy for
    /// activity: fleet and project work separate cleanly, interactive sessions started
    /// from the home directory do not.
    struct ProjectRow: Decodable, Identifiable {
        var name: String
        var billed: Int
        var id: String { name }
    }

    /// What this usage would have cost at list API rates. On a flat-rate plan this is
    /// a counterfactual, not a bill.
    struct Cost: Decodable {
        var currency: String?
        var total: Double?
        var byType: [String: Double]?
        var byModel: [ModelCost]?
        var unpriced: [String]?
        var basis: String?
        var fxStale: Bool?

        enum CodingKeys: String, CodingKey {
            case currency, total, basis, unpriced
            case fxStale = "fx_stale"
            case byType = "by_type"
            case byModel = "by_model"
        }

        struct ModelCost: Decodable, Identifiable {
            var model: String
            var cost: Double
            var byType: [String: Double]?
            var id: String { model }

            enum CodingKeys: String, CodingKey {
                case model, cost
                case byType = "by_type"
            }
        }
    }

    enum CodingKeys: String, CodingKey {
        case ok, messages, billed, input, output, models, days, cost, error, week
        case byProject = "by_project"
        case apiMessages = "api_messages"
        case cacheRead = "cache_read"
        case cacheCreation = "cache_creation"
    }

    struct Day: Decodable, Identifiable {
        var d: String
        var billed: Int
        var msgs: Int
        var id: String { d }

        var date: Date? {
            let f = DateFormatter()
            f.dateFormat = "yyyy-MM-dd"
            f.timeZone = .current
            return f.date(from: d)
        }
    }

    /// Billed tokens over the last `n` calendar days, today included.
    func billed(lastDays n: Int, now: Date = Date()) -> Int {
        let cal = Calendar.current
        guard let from = cal.date(byAdding: .day, value: 1 - n, to: cal.startOfDay(for: now)) else { return 0 }
        return (days ?? []).reduce(0) { sum, day in
            guard let date = day.date, date >= from else { return sum }
            return sum + day.billed
        }
    }

    var modelsSorted: [(String, Int)] {
        (models ?? [:]).sorted { $0.value > $1.value }
    }
}

enum UsageDate {
    private static let withFraction: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    private static let plain: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    static func parse(_ string: String) -> Date? {
        withFraction.date(from: string) ?? plain.date(from: string)
    }
}

struct UsageUnreachable: LocalizedError {
    var errorDescription: String? {
        "Can't reach the aggregator. Off the tailnet (another VPN may hold the one iOS VPN "
        + "slot), off the home network, or the aggregator host is down."
    }
}

enum UsageLoader {
    /// Every route is tried at once, and the first one to answer wins. Tried in order, a
    /// dead route costs its whole timeout before the live one is even attempted: iOS runs
    /// one VPN at a time, so whenever another VPN holds the slot the tailnet address
    /// black-holes for the full 8s, which is long enough for a widget refresh to be cut
    /// off before it ever reaches the LAN address that would have answered instantly.
    static func fetch(force: Bool = false) async -> Result<UsagePayload, Error> {
        let timeout: TimeInterval = force ? 20 : 8
        let winner = await withTaskGroup(of: (Data, UsagePayload)?.self) { group in
            for host in UsageConfig.hosts {
                group.addTask {
                    var request = URLRequest(url: UsageConfig.url(host: host, force: force))
                    request.timeoutInterval = timeout
                    request.cachePolicy = .reloadIgnoringLocalCacheData
                    guard let (data, _) = try? await URLSession.shared.data(for: request),
                          let payload = try? JSONDecoder().decode(UsagePayload.self, from: data)
                    else { return nil }
                    return (data, payload)
                }
            }
            for await result in group where result != nil {
                group.cancelAll()
                return result
            }
            return nil
        }
        if let winner {
            UsageCache.save(winner.0)
            return .success(winner.1)
        }
        // Every route failed. Old numbers with an age on them beat a bare error string.
        if var cached = UsageCache.load() {
            cached.fromCache = true
            return .success(cached)
        }
        return .failure(UsageUnreachable())
    }
}

/// Last good reading, per target (the app and the widget each keep their own copy:
/// no App Group, which would mean new entitlements on a free-provisioning build).
enum UsageCache {
    private static var file: URL? {
        try? FileManager.default.url(for: .cachesDirectory, in: .userDomainMask,
                                     appropriateFor: nil, create: true)
            .appendingPathComponent("usage-last-good.json")
    }

    static func save(_ data: Data) {
        guard let file else { return }
        try? data.write(to: file, options: .atomic)
    }

    static func load() -> UsagePayload? {
        guard let file, let data = try? Data(contentsOf: file) else { return nil }
        return try? JSONDecoder().decode(UsagePayload.self, from: data)
    }
}

// MARK: - Meters

/// One quota window, normalised across providers so the widgets can rank them and
/// judge pace the same way.
struct Meter: Identifiable {
    var name: String
    var color: Color
    var percent: Double?
    var resets: Date?
    var length: TimeInterval
    /// Campbell's order: 0 the Claude plan, 1 the rest of Claude (Fable, a 5-hour session),
    /// 2 single-model AGY pools such as Argon, 3 everything else.
    var tier: Int = 3
    /// The plan behind the limit ("ChatGPT Plus"), and the plan's short window, for the app.
    var plan: String? = nil
    var fiveHour: Double? = nil
    var fiveHourNote: String? = nil
    var expectedResets: Date? = nil
    var expectedWindows: Int? = nil
    /// An old reading replayed because the source stopped answering.
    var frozen = false

    var id: String { name }
    var atLimit: Bool { (percent ?? 0) >= 100 }

    static let week: TimeInterval = 7 * 86_400
    static let fiveHours: TimeInterval = 5 * 3_600

    /// Where usage would sit now if spent evenly across the window.
    func pace(now: Date = Date()) -> Double? {
        guard let resets else { return nil }
        let elapsed = length - resets.timeIntervalSince(now)
        guard elapsed > 0, elapsed <= length else { return nil }
        return elapsed / length * 100
    }

    /// When the window empties at the rate so far, if that lands before it resets.
    /// Skipped in the first tenth of a window, where one session swings the rate wildly.
    func runsOut(now: Date = Date()) -> Date? {
        guard let p = percent, p > 0, p < 100, let resets,
              let pace = pace(now: now), pace >= 10 else { return nil }
        let out = now.addingTimeInterval(pace / 100 * length * (100 - p) / p)
        return out < resets ? out : nil
    }

    /// Usage projected to the reset at the rate so far, so a limit that is filling fast
    /// outranks one that is fuller but nearly over.
    func projected(now: Date = Date()) -> Double {
        let p = percent ?? 0
        guard let pace = pace(now: now), pace >= 10 else { return p }
        return min(p / pace * 100, 999)
    }

    /// "out Sun 2pm" ahead of a reset, else the reset itself.
    func status(now: Date = Date()) -> String? {
        if let out = runsOut(now: now) {
            return "out " + (out.timeIntervalSince(now) >= 86_400
                ? out.formatted(.dateTime.weekday(.abbreviated).hour())
                : out.formatted(.dateTime.hour().minute()))
        }
        return UsageStyle.resetText(resets, now: now)
    }
}

extension UsagePayload {
    /// Every weekly limit, plus Claude's 5-hour session if the API reports one again.
    /// Codex and Muse 5-hour windows stay in the app: on a glance surface they only
    /// ever say "fine for now".
    var meters: [Meter] {
        // One missed collector run is noise; an hour without a reading is not.
        func old(_ age: Int?, _ stale: Bool?) -> Bool { (age ?? 0) >= 3_600 || stale == true }
        var m: [Meter] = []
        if claude?.ok == true, let l = claude?.limits {
            if let s = l.session {
                m.append(Meter(name: "Claude 5h", color: UsageStyle.claude, percent: s.percent,
                               resets: s.resetsDate, length: Meter.fiveHours, tier: 1))
            }
            if let w = l.weeklyAll {
                m.append(Meter(name: "Claude", color: UsageStyle.claude, percent: w.percent,
                               resets: w.resetsDate, length: Meter.week, tier: 0))
            }
            if let w = l.weeklyScoped {
                m.append(Meter(name: w.model ?? "Claude scoped", color: UsageStyle.claude,
                               percent: w.percent, resets: w.resetsDate, length: Meter.week, tier: 1))
            }
        }
        if let g = grok, g.ok == true {
            m.append(Meter(name: "Grok", color: UsageStyle.label, percent: g.percent,
                           resets: g.resetsDate, length: Meter.week,
                           plan: g.window == "weekly" ? "SuperGrok" : nil))
        }
        for (name, color, usage, stale) in [("Codex", UsageStyle.codex, codex, codexStale),
                                            ("Muse", UsageStyle.muse, muse, museStale)] {
            if let u = usage, u.ok == true, let w = u.headline {
                let plan = name == "Codex" ? u.plan.map { "ChatGPT \($0.capitalized)" }
                                           : u.plan?.replacingOccurrences(of: "Muse Code ", with: "")
                m.append(Meter(name: name, color: color, percent: w.percent,
                               resets: w.resetsDate, length: Meter.week, plan: plan,
                               fiveHour: u.windows?.first { $0.label == "5-hour" }?.percent,
                               expectedResets: w.expectedResetsDate, expectedWindows: w.expectedWindows,
                               frozen: old(u.readingAge, stale)))
            }
        }
        if let ag = antigravity, ag.ok == true {
            for g in ag.groups ?? [] {
                // "Claude and GPT models" -> "C+GPT", "Gemini Models" -> "Gemini",
                // "Gemini 4 Argon" -> "Argon": the grey-blue colour says AGY. The shared
                // pools are tier 3; a single-model pool (Argon, later Carbon) is tier 2.
                let name = (g.name ?? "AGY")
                    .replacingOccurrences(of: "Claude and GPT models", with: "C+GPT")
                    .replacingOccurrences(of: " Models", with: "")
                    .replacingOccurrences(of: "Gemini 4 ", with: "")
                // Once the weekly is spent the 5-hour bucket cannot be used, so its
                // 0% reading would look like a fresh bucket.
                let maxed = (g.weeklyUsed ?? 0) >= 100
                m.append(Meter(name: name, color: UsageStyle.gemini, percent: g.weeklyUsed,
                               resets: g.weeklyResetsDate, length: Meter.week,
                               tier: name == "C+GPT" || name == "Gemini" ? 3 : 2,
                               plan: "Antigravity",
                               fiveHour: maxed ? nil : g.fiveHourUsed,
                               fiveHourNote: maxed && g.fiveHourUsed != nil ? "5-hour n/a, weekly maxed" : nil,
                               frozen: old(ag.readingAge, antigravityStale)))
            }
        }
        // Fixed places within a tier: a glance finds Codex where it was last time.
        return m.enumerated().sorted { ($0.element.tier, $0.offset) < ($1.element.tier, $1.offset) }
            .map(\.element)
    }
}

/// A banked early reset: more of a plan on demand, so it changes what to do next.
struct BankedReset: Identifiable {
    var plan: String
    var count: Int
    var note: String
    var expires: Date?
    /// Worth spending now, not merely held.
    var urgent = false
    /// One line per grant when several are held, in expiry order.
    var grants: [String] = []
    var id: String { plan }
}

extension UsagePayload {
    var bankedResets: [BankedReset] {
        var r: [BankedReset] = []
        if let c = claude?.limitReset, let n = c.left, n > 0 {
            let lines = (c.grants ?? []).map { g in
                "\(g.left ?? 1) \(g.allModels == true ? "all models" : "Fable only")"
                    + (g.expiresAt.flatMap(UsageDate.parse).map { ", " + UsageStyle.expiryText($0) } ?? "")
            }
            r.append(BankedReset(plan: "Claude", count: n,
                                 note: c.usableNow == false ? "not usable yet" : "usable now",
                                 expires: lines.isEmpty ? c.expiresAt.flatMap(UsageDate.parse) : nil,
                                 grants: lines))
        }
        if let c = codex, c.ok == true, let n = c.resetCredits, n > 0 {
            let hours = c.resetCreditBackInHours.map { String(format: "%.0f h", $0) } ?? "soon"
            let note = switch c.resetCreditAdvice {
            case "redeem": "worth using, \(hours) left in a spent window"
            case "bank": "hold, the window rolls itself in \(hours)"
            default: "usable once a window is spent"
            }
            r.append(BankedReset(plan: "Codex", count: n, note: note,
                                 expires: c.resetCreditExpiresAt.flatMap(UsageDate.parse),
                                 urgent: c.resetCreditAdvice == "redeem"))
        }
        return r
    }
}

// MARK: - Presentation

enum UsageStyle {
    static let background = Color(red: 0.078, green: 0.063, blue: 0.055)
    static let claude = Color(red: 0.851, green: 0.467, blue: 0.341)
    static let gemini = Color(red: 0.604, green: 0.659, blue: 0.780)
    static let codex = Color(red: 0.427, green: 0.800, blue: 0.667)
    static let muse = Color(red: 0.353, green: 0.549, blue: 1.0)
    static let label = Color(white: 0.81)
    static let widgetPadding: CGFloat = 14
    /// Secondary text. Was 0.44, under 4:1 on this background at 9 to 11pt.
    static let faint = Color(white: 0.60)

    static func color(for percent: Double?) -> Color {
        guard let percent else { return Color(white: 0.47) }
        if percent >= 90 { return Color(red: 0.898, green: 0.282, blue: 0.302) }
        if percent >= 70 { return Color(red: 0.961, green: 0.651, blue: 0.137) }
        return Color(red: 0.290, green: 0.753, blue: 0.478)
    }

    /// For a side plan: grey while untouched, plain while fine, coloured once it is worth
    /// a look. Six green zeros in a row hide the one number that matters.
    static func quietColor(for percent: Double?) -> Color {
        guard let percent, percent >= 1 else { return faint }
        return percent >= 70 ? color(for: percent) : Color(white: 0.92)
    }

    /// "expires Fri 25 Dec, 6:59 pm": the hour matters on the last day.
    static func expiryText(_ date: Date) -> String {
        "expires " + date.formatted(.dateTime.weekday(.abbreviated).day().month(.abbreviated))
            + ", " + date.formatted(.dateTime.hour().minute())
    }

    static func percentText(_ percent: Double?) -> String {
        guard let percent else { return "n/a" }
        return "\(Int(percent.rounded()))%"
    }

    /// "resets 7pm" when it lands today, "resets Sat" when it is further out.
    static func resetText(_ date: Date?, now: Date = Date()) -> String? {
        guard let date else { return nil }
        if date <= now { return "reset due" }
        return "resets \(whenText(date, now: now))"
    }

    /// "resets Sun 1:59 am": the app has room for the hour the widget leaves out.
    static func resetLong(_ date: Date?, now: Date = Date()) -> String? {
        guard let date else { return nil }
        if date <= now { return "reset due" }
        return "resets " + (date.timeIntervalSince(now) >= 86_400
            ? date.formatted(.dateTime.weekday(.abbreviated).hour().minute())
            : date.formatted(.dateTime.hour().minute()))
    }

    /// The bare "7pm" / "Sat" half of `resetText`, for composing.
    static func whenText(_ date: Date, now: Date = Date()) -> String {
        date.timeIntervalSince(now) >= 86_400
            ? date.formatted(.dateTime.weekday(.abbreviated))
            : date.formatted(.dateTime.hour().minute())
    }

    /// The advertised reset is the provider's own upper bound; the estimate is ours.
    /// Lead with the estimate and keep the advertised date visible behind it, so this
    /// never presents a derived guess as the provider's word.
    static func resetText(_ advertised: Date?, expected: Date?, now: Date = Date()) -> String? {
        guard let expected, let advertised, expected > now else {
            return resetText(advertised, now: now)
        }
        return "~\(whenText(expected, now: now)) (says \(whenText(advertised, now: now)))"
    }

    /// 5400 -> "1h". Coarse on purpose: this only ever labels how out of date a reading is.
    static func ageText(_ seconds: Int) -> String {
        if seconds >= 86_400 { return "\(seconds / 86_400)d" }
        if seconds >= 3_600  { return "\(seconds / 3_600)h" }
        return "\(max(seconds / 60, 1))m"
    }
}

extension UsageStyle {
    /// 427_300_872 -> "427.3M". Long digit strings are unreadable at a glance.
    static func compact(_ n: Int?) -> String {
        guard let n else { return "-" }
        let d = Double(n)
        switch abs(d) {
        case 1e9...:  return String(format: "%.2fB", d/1e9)
        case 1e6...:  return String(format: "%.1fM", d/1e6)
        case 1e3...:  return String(format: "%.1fk", d/1e3)
        default:      return "\(n)"
        }
    }

    static func grouped(_ n: Int?) -> String {
        guard let n else { return "-" }
        return n.formatted(.number.grouping(.automatic))
    }
}

extension UsageStyle {
    /// "A$13,903" / "A$5.52": whole dollars once the figure is large enough that
    /// cents stop carrying information.
    static func money(_ v: Double?, currency: String = "AUD") -> String {
        guard let v else { return "-" }
        let symbol = currency == "AUD" ? "A$" : (currency == "USD" ? "$" : "")
        if abs(v) >= 100 {
            return symbol + v.formatted(.number.precision(.fractionLength(0)))
        }
        return symbol + v.formatted(.number.precision(.fractionLength(2)))
    }
}
