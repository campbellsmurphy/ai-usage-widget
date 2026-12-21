import SwiftUI
import WidgetKit

extension UsageEntry: TimelineEntry {}

struct UsageProvider: TimelineProvider {
    func placeholder(in context: Context) -> UsageEntry {
        UsageEntry(date: Date(), payload: nil, error: nil)
    }

    func getSnapshot(in context: Context, completion: @escaping (UsageEntry) -> Void) {
        Task { completion(await entry()) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<UsageEntry>) -> Void) {
        Task {
            let entry = await entry()
            // A failed fetch usually means the phone was off-network for a moment;
            // waiting the full 20 minutes to find out otherwise is the wrong trade.
            // The disk cache answers for a dead network, so a payload alone is not success.
            let live = entry.payload.map { $0.fromCache != true } ?? false
            let wait = live ? UsageConfig.refreshInterval : 5 * 60
            let next = Date().addingTimeInterval(wait)
            completion(Timeline(entries: [entry], policy: .after(next)))
        }
    }

    private func entry() async -> UsageEntry {
        switch await UsageLoader.fetch() {
        case .success(let payload):
            return UsageEntry(date: Date(), payload: payload, error: nil)
        case .failure(let error):
            return UsageEntry(date: Date(), payload: nil, error: error.localizedDescription)
        }
    }
}

struct AIUsageWidgetEntryView: View {
    @Environment(\.widgetFamily) private var widgetFamily
    var entry: UsageEntry

    var body: some View {
        UsageWidgetView(entry: entry, family: family)
            .padding(family == .rectangular ? 0 : UsageStyle.widgetPadding)
            .containerBackground(UsageStyle.background, for: .widget)
    }

    private var family: UsageWidgetFamily {
        switch widgetFamily {
        case .systemSmall: .small
        case .accessoryRectangular: .rectangular
        default: .medium
        }
    }
}

struct AIUsageWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "AIUsageWidget", provider: UsageProvider()) { entry in
            AIUsageWidgetEntryView(entry: entry)
        }
        .configurationDisplayName("AI Usage")
        .description("How much of each AI plan has been used.")
        .supportedFamilies([.systemSmall, .systemMedium, .accessoryRectangular])
        // The system inset is 16pt and differs by size; one fixed inset keeps the app's
        // preview frames true to the home screen.
        .contentMarginsDisabled()
    }
}

@main
struct AIUsageWidgetBundle: WidgetBundle {
    var body: some Widget {
        AIUsageWidget()
    }
}
