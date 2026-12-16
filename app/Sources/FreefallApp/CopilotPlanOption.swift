import Foundation
import FreefallClient
import FreefallCore
import SwiftUI

/// "Use my GitHub Copilot plan" for Settings, onboarding and the popover
/// (freefall-copilot). The default provider of this fork.
extension AppState {
    var useCopilotPlan: Bool { provider == CopilotPlan.providerName }

    /// Settings > Models shows the API-key editor when the planner needs a key,
    /// or a voice feature does: cloud speech to text, or OpenAI spoken replies.
    var showsKeyEditor: Bool {
        BrainLaunch.provider(named: provider).keyAccount != nil || !voiceKeptLocal || voiceEngine == .openai
    }

    /// Turn the Copilot plan on, or back off to the provider from before.
    func setUseCopilotPlan(_ on: Bool) {
        guard on != useCopilotPlan else { return }
        if on {
            defaults.set(provider, forKey: "providerBeforeCopilot")
            defaults.set(model, forKey: "modelBeforeCopilot")
            provider = CopilotPlan.providerName
            model = BrainLaunch.provider(named: provider).defaultModel
        } else {
            let before = defaults.string(forKey: "providerBeforeCopilot")
            let back = before.flatMap { name in BrainLaunch.providers.first { $0.name == name } }
            provider = (back != nil && back?.name != CopilotPlan.providerName) ? back!.name : "Local"
            model = (provider == before ? defaults.string(forKey: "modelBeforeCopilot") : nil)
                ?? BrainLaunch.provider(named: provider).defaultModel
        }
        brainSettingsChanged()
    }

    /// Look for a trusted `copilot`. Runs nothing: the Copilot CLI has no
    /// sign-in status command, and the brain checks the sign-in itself.
    func checkCopilotPlan() {
        let env = ProcessInfo.processInfo.environment
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let nvm = (try? FileManager.default.contentsOfDirectory(atPath: home + "/.nvm/versions/node"))?
                .map { "\(home)/.nvm/versions/node/\($0)/bin" } ?? []
            // The same explicit choice the brain honors: the variable, else copilot_bin in the user config.
            let config = try? String(contentsOfFile: home + "/.config/freefall/config.toml", encoding: .utf8)
            let found = CopilotPlan.find(path: env["PATH"], home: home,
                                         explicit: CopilotPlan.configuredBin(env: env, configText: config),
                                         nvmBins: nvm, isTrusted: { ChatGPTPlan.trustedExecutable($0) })
            DispatchQueue.main.async { self?.copilotSignIn = found == nil ? .missing : .found }
        }
    }
}

/// The option row: toggle, one-line explanation, detected state.
struct CopilotPlanRow: View {
    @ObservedObject var state: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Toggle(isOn: Binding(get: { state.useCopilotPlan }, set: { state.setUseCopilotPlan($0) })) {
                Text("Use my GitHub Copilot plan")
            }
            .disabled(!state.useCopilotPlan && !state.copilotSignIn.usable)
            .accessibilityHint(CopilotPlan.explainer)
            Text(CopilotPlan.explainer).font(T.callout).foregroundStyle(P.ink2)
                .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 6) {
                Image(systemName: state.copilotSignIn.usable ? "checkmark.circle.fill" : "info.circle")
                    .foregroundStyle(state.copilotSignIn.usable ? P.landed : P.ink3).font(.system(size: 11))
                Text(state.copilotSignIn.summary).font(T.caption).foregroundStyle(P.ink3)
                Button("Check again") { state.checkCopilotPlan() }.buttonStyle(LinkButton())
            }
        }
        .onAppear { if state.copilotSignIn == .unchecked { state.checkCopilotPlan() } }
    }
}
