---
name: verify
description: Check a change to AI Usage end to end (Python tests, simulator build, launch, screenshot). Run it before calling any change to the app, widget, aggregator or collector done.
---

# Verify AI Usage

1. Tests. Each file is standalone, so run them in parallel from `infra/`:
   `cd infra && ls test_*.py | xargs -P 4 -I{} sh -c 'python3 {} >/tmp/{}.log 2>&1 && echo "ok {}" || { echo "FAIL {}"; tail -20 /tmp/{}.log; }'`
2. Build for the simulator, away from `.build/`, which the deploy script uses:
   `xcodebuild -project AIUsage.xcodeproj -scheme AIUsage -sdk iphonesimulator -destination 'generic/platform=iOS Simulator' -derivedDataPath <scratch>/dd CODE_SIGNING_ALLOWED=NO build`
   Pass means `BUILD SUCCEEDED` in this run's output. An `AIUsage.app` on disk proves nothing: it can be left over from an earlier build.
3. Boot an iPhone simulator (`xcrun simctl list devices available`, `xcrun simctl bootstatus <udid> -b`), then `simctl install`, `simctl launch <udid> com.campbellmurphy.AIUsage`, wait 6 s, `simctl io <udid> screenshot`.
4. Look at the screenshot. The Claude card shows a percentage and an "as at" time from the last hour. Rows reading n/a mean the aggregator was not reached, so the screen is not verified.
5. Shut down the simulator if you booted it.

For a widget change, also look at the widget itself: the app screen does not exercise its timeline or layout.
For an aggregator or collector change, check the live `usage.json` after the restart as well as the tests.
Report what you ran and what you saw. Name any step you skipped.
