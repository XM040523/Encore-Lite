# iOS 15 Port — Target Matrix

- Device: iPhone 13 mini (iPhone14,4), arm64e, iOS 15.4.1 (19E258)
- Jailbreak: Dopamine (rootless), iOS 15.0–15.4.1 supported
- Baseline for gap comparison: iOS 16.6.1 (20G81), the newest iOS 16 build for iPhone14,4
- Toolchain: Theos + iPhoneOS 16.5 SDK, TARGET=iphone:clang:16.5:15.4 (smoke-tested: arm64e dylib minOS 15.4, rootless .deb)

First validation apps (4 of 5 are present in upstream `tweak/tests/parity_macho.py` APPS; `ai.x.GrokApp` is not in that list):

| App | Bundle ID | Store version | Min iOS | Notes |
|---|---|---|---|---|
| Muse from Meta | `com.facebook.hatch` | 21.0 | 18.0 | AI app; verify against upstream "Muse" notes |
| ChatGPT | `com.openai.chat` | 1.2026.342 | 18.0 | upstream docs cover widgets, symbols, URL sign-in |
| Google Gemini | `com.google.gemini` | 1.2026.5070000 | 18.2 | upstream docs mention TextKit 2 rendering fix |
| Grok Bot | `co.anysphere.sand` | 1.34.0 | 18.0 | "Grokbot" target |
| Grok | `ai.x.GrokApp` | 1.4.79 | 17.4 | fallback/secondary Grok target |

Requirement: generic compatibility layer + full automatic re-adaptation on every App Store update
(installer version spoof, launchd watcher, `encore-patch auto`, re-decrypt/rewrite/re-sign, EncoreStore/EncoreLaunch).
Per-app fixes are only used to validate the generic layer, never as the primary mechanism.
