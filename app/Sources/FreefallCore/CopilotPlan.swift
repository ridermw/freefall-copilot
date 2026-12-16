import Foundation

/// "Use my GitHub Copilot plan" (freefall-copilot): the brain plans through
/// the Copilot CLI the user installed and signed in with (`copilot login`),
/// through the GitHub Copilot SDK. Pure logic here, so it is testable.
///
/// Freefall never installs or downloads the CLI and never reads its sign-in.
/// The Copilot CLI has no sign-in status command, so the app only looks for a
/// trusted `copilot`; the brain checks the sign-in when it starts and says
/// "run copilot login" in plain words when it is missing.
public enum CopilotPlan {
    /// The name in the provider list (BrainLaunch.providers) and in UserDefaults.
    public static let providerName = "GitHub Copilot plan"

    /// The one line shown next to the option.
    public static let explainer =
        "Plans with your GitHub Copilot plan through the Copilot CLI you signed in with. No API key; Freefall only runs the CLI and never reads your sign-in. Model use counts against your Copilot plan."

    public enum SignIn: Equatable, Sendable {
        case unchecked, missing, found

        /// One plain sentence for Settings and onboarding.
        public var summary: String {
            switch self {
            case .unchecked: return "Checking for the GitHub Copilot CLI"
            case .missing: return "GitHub Copilot CLI not found. Install it, then run copilot login in Terminal."
            case .found: return "GitHub Copilot CLI found. If Freefall says you are not signed in, run copilot login in Terminal."
            }
        }

        /// The option can be turned on once the CLI is found.
        public var usable: Bool { self == .found }
    }

    /// The absolute path of the first trusted `copilot`: same folders and
    /// rules as the Codex CLI (`ChatGPTPlan.find`), and as `find_copilot` in
    /// src/freefall/providers/copilot_runtime.py. An explicit choice
    /// (FREEFALL_COPILOT_BIN) must be absolute and trusted; nothing else is tried.
    public static func find(path: String?, home: String, explicit: String? = nil, nvmBins: [String] = [],
                            cwd: String? = FileManager.default.currentDirectoryPath,
                            isTrusted: (String) -> Bool) -> String? {
        if let explicit, !explicit.trimmingCharacters(in: .whitespaces).isEmpty {
            let p = (explicit as NSString).expandingTildeInPath
            return p.hasPrefix("/") && isTrusted(p) ? p : nil
        }
        var seen = Set<String>()
        for dir in ChatGPTPlan.candidateDirectories(home: home, nvmBins: nvmBins)
            + ChatGPTPlan.pathDirectories(path, cwd: cwd)
        where dir.hasPrefix("/") && seen.insert(dir).inserted {
            let candidate = (dir as NSString).appendingPathComponent("copilot")
            if isTrusted(candidate) { return candidate }
        }
        return nil
    }

    /// The CLI the brain is told to use, as `load_config` resolves it:
    /// FREEFALL_COPILOT_BIN, else a top-level `copilot_bin` in the user's
    /// config file (~/.config/freefall/config.toml). Nil when neither is set.
    public static func configuredBin(env: [String: String], configText: String?) -> String? {
        if let v = env["FREEFALL_COPILOT_BIN"], !v.trimmingCharacters(in: .whitespaces).isEmpty { return v }
        guard let text = configText else { return nil }
        for raw in text.split(separator: "\n", omittingEmptySubsequences: false) {
            let t = raw.trimmingCharacters(in: .whitespaces)
            if t.isEmpty || t.hasPrefix("#") { continue }
            if t.hasPrefix("[") { return nil }  // top-level keys come before any table
            guard let eq = t.firstIndex(of: "=") else { continue }
            let key = t[..<eq].trimmingCharacters(in: .whitespaces).replacingOccurrences(of: "\"", with: "")
            guard key.replacingOccurrences(of: "-", with: "_") == "copilot_bin" else { continue }
            let value = tomlValue(t[t.index(after: eq)...].trimmingCharacters(in: .whitespaces))
            return value?.isEmpty == false ? value : nil
        }
        return nil
    }

    /// A TOML string value: `#` inside quotes is part of it, after them a comment.
    /// Basic ("...") strings decode TOML's escapes as tomllib does; literal
    /// ('...') strings take none. Nil for what load_config would reject.
    static func tomlValue(_ rest: String) -> String? {
        guard let quote = rest.first, quote == "\"" || quote == "'" else {
            return rest.split(separator: "#", maxSplits: 1, omittingEmptySubsequences: false).first
                .map { $0.trimmingCharacters(in: .whitespaces) }
        }
        let simple: [Character: Character] = ["b": "\u{08}", "t": "\t", "n": "\n", "f": "\u{0C}", "r": "\r",
                                              "e": "\u{1B}", "\"": "\"", "\\": "\\"]
        var out = ""
        var chars = rest.dropFirst()[...]
        while let ch = chars.popFirst() {
            if ch == quote { return out }
            guard ch == "\\" && quote == "\"" else { out.append(ch); continue }
            guard let e = chars.popFirst() else { return nil }
            if let s = simple[e] { out.append(s); continue }
            guard e == "u" || e == "U" else { return nil }  // an unknown escape is a TOML error
            let n = e == "u" ? 4 : 8
            let hex = String(chars.prefix(n))
            guard hex.count == n, let code = UInt32(hex, radix: 16), let scalar = Unicode.Scalar(code) else { return nil }
            out.unicodeScalars.append(scalar)
            chars = chars.dropFirst(n)
        }
        return nil  // no closing quote
    }

    /// Providers the app shows (the fork's Copilot-only surface): the Copilot
    /// plan, a model on this Mac and the Demo. The others still work when
    /// already chosen (or set in the config file), so the current choice is
    /// always shown too.
    public static let shownProviders: [String] = [providerName, "Local", "Demo"]

    public static func shown(selected: String) -> [BrainLaunch.Provider] {
        BrainLaunch.providers.filter { shownProviders.contains($0.name) || $0.name == selected }
            .sorted { (shownProviders.firstIndex(of: $0.name) ?? 99) < (shownProviders.firstIndex(of: $1.name) ?? 99) }
    }
}
