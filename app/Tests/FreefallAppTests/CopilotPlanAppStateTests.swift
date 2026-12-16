import Foundation
import FreefallCore
import Testing
@testable import FreefallApp

/// freefall-copilot: the app side of "Use my GitHub Copilot plan".
@MainActor
@Suite(.serialized) struct CopilotPlanAppStateTests {
    static let suite = "ai.freefall.app.copilot-plan-tests"

    func freshStore() -> UserDefaults {
        let store = UserDefaults(suiteName: Self.suite)!  // never the real settings
        store.removePersistentDomain(forName: Self.suite)
        return store
    }

    @Test func aFirstRunPlansWithCopilotAndAnOldSavedModelKeepsItsOpenAIProvider() {
        let store = freshStore()
        defer { store.removePersistentDomain(forName: Self.suite) }
        let first = AppState(store: store)
        #expect(first.provider == CopilotPlan.providerName && first.model == "auto")
        first.model = "gpt-5.6-luna"  // a later model edit stays with the Copilot plan
        #expect(AppState(store: store).provider == CopilotPlan.providerName)
        store.removePersistentDomain(forName: Self.suite)
        store.set("ft:gpt-6-luna:acme", forKey: "model")  // edited the model, never the provider (old default OpenAI)
        let old = AppState(store: store)
        #expect(old.provider == "OpenAI" && old.model == "ft:gpt-6-luna:acme")
    }

    @Test func anOldAcceptedDisclosureDoesNotCoverGitHubWhenCopilotBecomesTheDefault() {
        let store = freshStore()
        defer { store.removePersistentDomain(forName: Self.suite) }
        store.set(true, forKey: "disclosureAccepted")  // the plain flag from before the recipient set
        let state = AppState(store: store)
        #expect(state.useCopilotPlan)
        #expect(!state.consent.covers(state.recipients(includeLive: false)))  // GitHub is asked for first
        store.removePersistentDomain(forName: Self.suite)
        store.set(true, forKey: "disclosureAccepted")
        store.set("gpt-6-luna", forKey: "model")  // stays on OpenAI: the old acceptance still counts
        let old = AppState(store: store)
        #expect(old.provider == "OpenAI" && old.consent.covers(old.recipients(includeLive: false)))
    }

    @Test func aFirstRunKeepsTheVoiceOnThisMacAndSavesThatChoice() {
        let store = freshStore()
        defer { store.removePersistentDomain(forName: Self.suite) }
        #expect(AppState(store: store).speechModel == LocalSpeechModel.defaultID)
        #expect(store.string(forKey: "speechModel") == LocalSpeechModel.defaultID)
        store.set(true, forKey: "onboarded")  // finishing onboarding changes nothing on the next launch
        #expect(AppState(store: store).speechModel == LocalSpeechModel.defaultID)
    }

    @Test func anInstallOnboardedBeforeKeepsItsEarlierVoice() {
        let store = freshStore()
        defer { store.removePersistentDomain(forName: Self.suite) }
        store.set(true, forKey: "onboarded")  // never saved a speech model: cloud or a Whisper server
        #expect(AppState(store: store).speechModel == "")
        #expect(store.string(forKey: "speechModel") == nil)
        store.set("whisper:small", forKey: "speechModel")  // an explicit choice is kept
        #expect(AppState(store: store).speechModel == "whisper:small")
    }

    @Test func choosingTheCopilotPlanAnyWayRemembersTheProviderBefore() {
        let state = onboardingState()
        state.provider = "Local"
        state.model = "my-local-model"
        state.chooseModel(CopilotPlan.providerName)  // onboarding and the popover offer
        #expect(state.useCopilotPlan && state.model == "auto")
        state.setUseCopilotPlan(false)
        #expect(state.provider == "Local" && state.model == "my-local-model")
    }

    @Test func theKeyEditorShowsForAKeyedPlannerOrACloudVoice() {
        let state = onboardingState()
        state.provider = CopilotPlan.providerName
        state.voiceLocal = false
        state.voiceEngine = .system
        state.speechModel = LocalSpeechModel.defaultID
        #expect(!state.showsKeyEditor)  // Copilot plan, voice on this Mac: no key needed
        state.speechModel = ""  // cloud speech to text needs the OpenAI key
        #expect(state.showsKeyEditor)
        state.speechModel = LocalSpeechModel.defaultID
        state.voiceEngine = .openai  // OpenAI spoken replies too
        #expect(state.showsKeyEditor)
        state.voiceEngine = .system
        state.provider = "OpenAI"
        #expect(state.showsKeyEditor)
    }
}
