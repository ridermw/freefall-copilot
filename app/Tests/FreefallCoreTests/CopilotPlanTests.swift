import Foundation
import Testing
@testable import FreefallCore

/// freefall-copilot: "Use my GitHub Copilot plan".
@Suite struct CopilotPlanTests {
    @Test func providerIsKeyFreeNotScriptedAndSendsToGitHub() {
        let p = BrainLaunch.provider(named: CopilotPlan.providerName)
        #expect(p.vendor == "copilot" && p.keyAccount == nil && !p.scripted && p.defaultModel == "auto")
        #expect(BrainLaunch.spec(provider: p.name, model: "auto") == "copilot:auto")
        #expect(!BrainLaunch.keyAccounts.contains { $0.contains("COPILOT") || $0.contains("GITHUB") })
        #expect(Disclosure.company(vendor: "copilot") == "GitHub")
        #expect(Disclosure.company(vendor: "copilot-acp") == "GitHub")
        #expect(Disclosure.plannerName(provider: p.name, model: "auto") == "GitHub")
        #expect(BrainLaunch.effectiveMode(requested: .background, provider: p.name, driveConsent: false) == .background)
    }

    @Test func findsCopilotInUsualFoldersThenAbsolutePathOnly() {
        let home = "/h"
        #expect(CopilotPlan.find(path: "/usr/bin:/bin", home: home, cwd: "/w",
                                 isTrusted: { $0 == "/h/.local/bin/copilot" }) == "/h/.local/bin/copilot")
        #expect(CopilotPlan.find(path: "/opt/x", home: home, cwd: "/w", isTrusted: { $0 == "/opt/x/copilot" }) == "/opt/x/copilot")
        #expect(CopilotPlan.find(path: nil, home: home, cwd: "/w", isTrusted: { _ in false }) == nil)
        #expect(CopilotPlan.find(path: "/early", home: home, cwd: "/w",
                                 isTrusted: { $0 == "/early/copilot" || $0 == "/h/.local/bin/copilot" }) == "/h/.local/bin/copilot")
        #expect(CopilotPlan.find(path: "/opt/x", home: home, explicit: "/custom/copilot", cwd: "/w",
                                 isTrusted: { $0 == "/opt/x/copilot" }) == nil)
        #expect(CopilotPlan.find(path: ".:bin", home: home, cwd: "/w", isTrusted: { !$0.hasPrefix("/") }) == nil)  // relative entries never run
        #expect(CopilotPlan.find(path: nil, home: home, explicit: "copilot", cwd: "/w", isTrusted: { _ in true }) == nil)
    }

    @Test func theExplicitCLIComesFromTheVariableThenTheUserConfig() {
        let toml = "provider = \"copilot:\"\ncopilot_bin = \"/opt/tools/copilot\"  # mine\n[base_urls]\ncopilot_bin = \"/nope\"\n"
        #expect(CopilotPlan.configuredBin(env: [:], configText: toml) == "/opt/tools/copilot")
        #expect(CopilotPlan.configuredBin(env: [:], configText: "copilot-bin = '/a/copilot'") == "/a/copilot")
        #expect(CopilotPlan.configuredBin(env: ["FREEFALL_COPILOT_BIN": "/env/copilot"], configText: toml) == "/env/copilot")
        #expect(CopilotPlan.configuredBin(env: [:], configText: "[base_urls]\ncopilot_bin = \"/nope\"") == nil)  // not top level
        #expect(CopilotPlan.configuredBin(env: [:], configText: nil) == nil)
        // `#` inside quotes is part of the path; after them it starts a comment.
        #expect(CopilotPlan.configuredBin(env: [:], configText: "copilot_bin = \"/u/tools#work/copilot\" # note") == "/u/tools#work/copilot")
        #expect(CopilotPlan.configuredBin(env: [:], configText: "copilot_bin = '/u/a#b/copilot'") == "/u/a#b/copilot")
        #expect(CopilotPlan.configuredBin(env: [:], configText: "# copilot_bin = \"/old\"\ncopilot_bin = \"/new\"") == "/new")
        #expect(CopilotPlan.configuredBin(env: [:], configText: "copilot_bin = \"/unterminated") == nil)
        // Basic-string escapes decode as tomllib does; literal strings keep backslashes.
        #expect(CopilotPlan.configuredBin(env: [:], configText: #"copilot_bin = "/u/a\\b/\"q\"/caf\u00e9/copilot""#) == "/u/a\\b/\"q\"/café/copilot")
        #expect(CopilotPlan.configuredBin(env: [:], configText: #"copilot_bin = '/u/a\b/copilot'"#) == #"/u/a\b/copilot"#)
        #expect(CopilotPlan.configuredBin(env: [:], configText: #"copilot_bin = "/u/\q/copilot""#) == nil)  // invalid escape
        #expect(CopilotPlan.find(path: nil, home: "/h", explicit: CopilotPlan.configuredBin(env: [:], configText: toml),
                                 cwd: "/w", isTrusted: { $0 == "/opt/tools/copilot" }) == "/opt/tools/copilot")
    }

    @Test func onlyAFoundCLICanBeTurnedOn() {
        #expect(CopilotPlan.SignIn.found.usable && !CopilotPlan.SignIn.missing.usable && !CopilotPlan.SignIn.unchecked.usable)
        #expect(CopilotPlan.SignIn.missing.summary.contains("copilot login"))
    }

    @Test func theAppShowsCopilotLocalAndDemoPlusTheCurrentChoice() {
        #expect(CopilotPlan.shown(selected: CopilotPlan.providerName).map(\.name) == [CopilotPlan.providerName, "Local", "Demo"])
        #expect(CopilotPlan.shown(selected: "OpenAI").map(\.name) == [CopilotPlan.providerName, "Local", "Demo", "OpenAI"])
        // Hidden, not removed: every upstream provider still resolves.
        for name in ["OpenRouter", "OpenAI", "Anthropic", "Gemini", "DeepSeek", ChatGPTPlan.providerName] {
            #expect(BrainLaunch.provider(named: name).name == name)
        }
    }

    @Test func theModelOfferPrefersTheCopilotPlan() {
        let offer = ModelChoice.offer(provider: "Demo", chatgpt: .chatgpt, copilot: .found, keySaved: { _ in false })
        #expect(offer?.provider == CopilotPlan.providerName && offer?.title == "Use my GitHub Copilot plan")
        let without = ModelChoice.offer(provider: "Demo", chatgpt: .chatgpt, copilot: .missing, keySaved: { _ in false })
        #expect(without?.provider == ChatGPTPlan.providerName)
        #expect(ModelChoice.offer(provider: CopilotPlan.providerName, chatgpt: .missing, copilot: .found, keySaved: { _ in false }) == nil)
    }
}
