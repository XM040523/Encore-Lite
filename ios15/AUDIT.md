# iOS 15 port audit: iOS 16 assumptions in Encore-Lite

Target: iPhone 13 mini (iPhone14,4), arm64e, iOS 15.4.1 (19E258), rootless Dopamine (`/var/jb`). Read-only audit of branch `ios15-port`
at upstream `af53e2a` (0.4.12); no source was changed, and the later commits on the branch only add files under `ios15/` and
`scripts/build_tbds.py`. Snapshot: upstream files at `af53e2a`; `ios15/` and `scripts/build_tbds.py` at `4cec570` (before the
CHG-007/008/009 edits). Paths are relative to the repository root. Sibling notes: `ios15/TARGETS.md` (device, toolchain),
`ios15/REVIEWLOG.md` (this file is CHG-003), `scripts/build_tbds.py` (CHG-004, replaces `build_ios16_tbds.py`).

Tags: **Observed** = read in the cited file (everything in the "assumes" columns). **Inferred** = follows from the code, or is an
iOS 15 fact not yet verified on the device; the action column says what to verify.

## 0. Three premises behind every finding (Observed)

1. **The host is iOS 16.** The tweaks install nothing unless `operatingSystemVersion.majorVersion == 16`; "needs adapting" starts at 17 and
   "cannot be decrypted" at 26; `preinst` requires kernel `22.*`.
2. **The compat layer adds only what iOS 17/18 brought.** It is written against iOS 16's SwiftUI, UIKit and Foundation and iOS 16's Swift
   runtime (`docs/modern/swift-runtime.md:33-34`: libswiftCore 5.8.2 on 16.7), and every shim is compiled with iOS 16.0 as the
   availability floor, so iOS 16 API is used without guards.
3. **All build and test data describes iOS 16's exports**: stubs in `build/sdk131/ios16_tbds`, `_cache_images.txt`, `SDK16.tsv`, the
   iOS 16 shared cache, and the unpublished baseline objects.

On iOS 15 premise 2 changes: everything iOS 16.0-16.7 added is missing too. The gap to bridge is "16 + 17 + 18", not "17 + 18".

## 1. Package and metadata

| file:line | assumes | why it breaks on iOS 15 | port action |
|---|---|---|---|
| `tweak/package/control:8` | `Depends: firmware (>= 16.0), firmware (<< 17.0), ellekit`, four AppSync Unified names, `ldid`, `launchctl` | dpkg refuses the package on 15.x | `(>= 15.0), firmware (<< 16.0)`. Inferred: confirm the hook-library and AppSync package names of Dopamine's Procursus for iOS 15 (`dpkg -l`). |
| `tweak/package/control:9-12` | description: "on iOS 16", "lets iOS 16 install it" | text only | reword |
| `tweak/package/preinst:2-7` | `uname -r` must match `22.*`, else "Encore Lite needs iOS 16" and exit 1 | iOS 15 kernels are `21.*` (Inferred: run `uname -r`), so every install aborts | accept `21.*` |
| `tweak/package/postinst:8-15` | deletes `failures.plist`, kills `installd appstored installcoordinationd com.apple.MobileInstallationHelperService`, `launchctl unload` and `load` of two jobs | harmless for names that do not exist; the kill is what makes new hooks take effect after a package update | keep; verify the process names on 15.4.1 (`ps -A`) |
| `tweak/package/postinst:17-22`, `tweak/package/prerm:3-7`, `tweak/package/postrm:3-11` | `uicache -p`, `$CYDIA` restart request, `encore-patch restore-all` on remove, state purge on remove | no iOS 16 logic; needs `uicache` and the state path of `tweak/build.py:192-193` | keep |
| `tweak/build.py:38` | `iphoneos-arm64` = rootless, root `/var/jb`, libraries embedded in each app | this is the Dopamine layout; Inferred: check where `/var/jb` points on Dopamine 1.x | build only `iphoneos-arm64`; the other two kinds can stay unbuilt |
| `tweak/build.py:39,118-126,138` | compat library `/usr/lib/EncoreApps16.dylib`; ships `EncoreUIKit16`, `libswiftObservation`, `libswiftSynchronization`, `libswift_errno`, `libswift_stdio`, `libswift_signal`, `ImagePlayground`, `ContactProvider` | the names say 16; the set is "what iOS 16 lacks", too small for iOS 15 (sections 4 and 5) | either rename all to `...15` (touches `tweak/patcher/main.mm:85-86,591-592`, `shims/mobile/CompatLibrary.h:12`, `scripts/rewrite_app.py`) or keep the names and extend `kProvided` (`tweak/patcher/main.mm:238-243`) |
| `tweak/build.py:164-170` | launchd job `dev.encore.patch`: `WatchPaths` on `/var/containers/Bundle/Application` and `/private/var/tmp/encore-choices`, `StartInterval=1800`, `ProcessType=Interactive`, `EnablePressuredExit=False` | launchd of 15.4.1 is older (Inferred: unknown keys may be ignored; WatchPaths is standard) | keep; confirm with `launchctl list` and the log after an install |
| `tweak/app/Info.plist:21-22` | control app `MinimumOSVersion` = `16.0` | LaunchServices refuses to launch an app whose minimum is above the OS; the installer hooks only cover third-party App Store installs | `15.0` |
| `tweak/build.py:59-61`, `tweak/app/build_app.sh:8-15` | `-target` `<arch>`-apple-ios16.0-macabi, `-mcpu=apple-a9` or `apple-a12`, Catalyst SDK (`System/iOSSupport`), then `target_platform(device=True)` | stamps `LC_BUILD_VERSION` minos 16.0 into every shipped binary (section 5, first row) | `-apple-ios15.0-macabi` and `scripts/apple_platform.py:15` = `0xF0000` |
| `tweak/patcher/entitlements.plist:5-11`, `tweak/app/entitlements.plist:7-63`, `tweak/patcher/main.mm:433` | `platform-application`, `no-sandbox`, `no-container`, `skip-library-validation`, `com.apple.private.usernotifications.bundle-identifiers`, `get-task-allow`, `run-unsigned-code`, sandbox exceptions for `/private/preboot/` and `/var/jb/var/{log,lib}` | the same names on 15.4.1 (Inferred); honoured only while AppSync Unified and ldid paths work | keep; prove with one re-signed app before anything else |
| `tweak/installer/EncoreInstaller.plist:7-20`, `tweak/store/EncoreStore.plist:9`, `tweak/launch/EncoreLaunch.plist:9`, `shims/uikit/EncoreUIKit16.plist:8` | filter bundles `com.apple.mobile.installd`, `com.apple.appstored`, `com.apple.installcoordinationd`, `com.apple.MobileInstallationHelperService`, `com.apple.springboard`, `com.apple.AppStore`, `com.apple.UIKit` | the identifiers are the same on 15 (Inferred) | keep |

## 2. Update pipeline: installer, store, launch, `encore-patch auto`

### 2.1 The chain as upstream built it (Observed)

| Step | What happens | Where |
|---|---|---|
| A Store | `appstored` reports `18.7`/`22H20`; the `buyProduct` request body is rewritten, so Apple sends a build with minimum 17/18 | `tweak/installer/EncoreInstaller.m:14,108-146` |
| B Install | `MIBundle` version checks answer yes for third-party bundles; extension points iOS does not know are accepted | `tweak/installer/EncoreInstaller.m:21-24,37-41,58-103` |
| C Trigger | the new app folder changes `/var/containers/Bundle/Application`; launchd's `WatchPaths` starts `encore-patch auto` | `tweak/build.py:166-170`, `tweak/patcher/main.mm:1351-1364` |
| D Select | `installedApps()` reads `MinimumOSVersion`; apps with major 17-25 in state `Store` are queued, three tries per version | `tweak/patcher/main.mm:555-598,1265-1319` |
| E Hold | `publish()` writes `/private/var/tmp/encore-launch.plist`; `EncoreLaunch` in SpringBoard will not open the app while its program is encrypted | `tweak/patcher/main.mm:1073-1085`, `tweak/launch/Waiting.h:45-61` |
| F Decrypt | a copy is decrypted by `/var/jb/usr/libexec/encore-lite/decrypt` through the kernel (`mremap_encrypted`); launching suspended is the fallback | `tweak/patcher/main.mm:81,854-880`, `third_party/ipadecrypt-helper/direct.c:20,85` |
| G Probe | a child process asks this system for every import (`dlopen`, `dlsym`, the shared cache's export tries) | `tweak/patcher/main.mm:355-396` |
| H Rewrite | missing imports go to the compat library, a Swift overlay, a weak binding or a stand-in; metallibs are retargeted; on rootless the libraries are copied into `Frameworks/encore-lite` | `tweak/patcher/main.mm:451-508,640-655`, `tweak/patcher/rewrite.cpp:316-524` |
| I Sign | `ldid -S<ents> -Cadhoc -I<id>`; on Dopamine every Store-signed library is signed again as well | `tweak/patcher/main.mm:694-704,783-825` |
| J Swap | originals kept, `record.plist` (`adapter`, `library`, `embedded`, `allSigned`) written first, files replaced, program last | `tweak/patcher/main.mm:921-945` |
| K Store update | the update is a new folder and state `Store`, so it runs D-J again and replaces the record (Inferred: standard installd behaviour, one UUID folder per install) | `tweak/patcher/main.mm:576-598,922-934` |
| L Package update | a changed `adapter` (rules, library exports, data files) or embedded-library digest makes `updateApp()` rewrite from the phone's files and `refreshEmbedded()` copy the new libraries; nothing is decrypted again | `tweak/patcher/main.mm:328-339,657-666,722-781,973-998,1029-1034` |
| M User | the control app drops a request in `/private/var/tmp/encore-choices`; `EncoreStore` shows OPEN for adapted apps | `tweak/patcher/main.mm:1162-1260`, `tweak/store/EncoreStore.m:250-289` |

### 2.2 iOS 16 assumptions in the chain

| file:line | assumes | why it breaks on iOS 15 | port action |
|---|---|---|---|
| `tweak/installer/EncoreInstaller.m:151` | constructor returns unless `majorVersion == 16` | no hook at all on iOS 15: the store offers nothing new, `installd` refuses the install, the chain never starts | accept 15 |
| `tweak/installer/EncoreInstaller.m:13-14,115-116` | spoof `18.7`/`22H20`: "the newest version whose apps iOS 16 can decrypt" | the ceiling is a property of the device's FairPlay and unknown for 15.4.1 (Inferred). `docs/RUNTIME.md:32-38`: builds for iOS 26 carry only `.v4.supp`/`.v5.supf` and the kernel kills them at exec | install one validation app with the hooks on, then `encore-patch list`; lower the pair to the newest line the device can decrypt |
| `tweak/installer/EncoreInstaller.m:58-82` | `dlopen` of `/System/Library/PrivateFrameworks/InstalledContentLibrary.framework`, class `MIBundle`, selectors `isApplicableToOSVersion:error:`, `isMinimumOSVersion:applicableToOSVersion:error:`, `_isMinimumOSVersion:applicableToOSVersion:requiredOS:error:`; `hook()` does nothing for a missing class or selector | Inferred: `InstalledContentLibrary` is the iOS 16 home of MobileInstallation; 15.4.1 has the older framework and other class names | class-dump 15.4.1 (`ipsw class-dump` on its cache) and re-point the framework path and the selectors; log loudly when a hook does not install |
| `tweak/installer/EncoreInstaller.m:84-88` | `MIExtensionKitBundle validateBundleMetadataWithError:` lets unknown extension points through | the class is iOS 16-only (Inferred); 15.4.1 `installd` rejects iOS 16/17 extension points its own way | find the 15.4.1 check for an unknown `NSExtensionPointIdentifier` and hook that |
| `tweak/installer/EncoreInstaller.m:44-55,93-101` | `MIBundleContainer appBundleContainerWithIdentifier:createIfNeeded:created:error:`; `hasNoConflictsWithOtherInstalledEntitiesForSigningInfo:error:` with code 81 of `MIInstallerErrorDomain` | private names and error codes differ per release (Inferred) | verify in the same class-dump |
| `tweak/installer/EncoreInstaller.m:108-123` | `buyProduct` on `buy.itunes.apple.com` is a plist with `osVersion`, `mtOsVersion`, `osBuildNumber`, `mtOsBuildNumber` | the store app and `appstored` of 15.4.1 may send another shape (Inferred) | log one request on the device and adapt |
| `tweak/installer/EncoreInstaller.m:125-146` | `AppleMediaServices`: `AMSDevice productVersion` and `buildVersion`, `AMSURLSession dataTaskWithRequest:completionHandler:` and `dataTaskWithRequest:` | same | verify in the 15.4.1 binary |
| `tweak/store/EncoreStore.m:293` | `majorVersion == 16` | no-op on iOS 15 | accept 15 |
| `tweak/store/EncoreStore.m:294-300` | Swift class `_TtC8AppStore11OfferButton` and its `layoutSubviews` | the App Store binary on 15.4.1 is older; another class name logs "OfferButton class not found" and leaves GET buttons wrong | check the device's `AppStore` binary |
| `tweak/store/EncoreStore.m:88-97` | the app title is read from `accessibilityTitleLabel` on the button's ancestors | the view hierarchy differs between App Store versions | re-test |
| `tweak/store/EncoreStore.m:62-63,151-152` | `LSApplicationWorkspace defaultWorkspace`, `allInstalledApplications`, `openApplicationWithBundleID:` | present on 15 (Inferred) | keep |
| `tweak/launch/EncoreLaunch.m:100` | `majorVersion == 16` | no-op; an app opened while it is decrypted disturbs the helper | accept 15 |
| `tweak/launch/EncoreLaunch.m:19-26` | a hook is installed only if the method's type encoding equals the literal, "as on iOS 16.7" | 15.4.1's SpringBoard has other signatures (Inferred): the hook is skipped and only an error line is logged | take the encodings from 15.4.1 SpringBoard |
| `tweak/launch/EncoreLaunch.m:107-111,117-129` | `SBUIController activateApplication:fromIcon:location:activationSettings:actions:` = `v@:@@@@@`; `SBMainWorkspace systemService:handleOpenApplicationRequest:withCompletion:` = `v@:@@@?` | same | same |
| `tweak/launch/EncoreLaunch.m:114-116` | the symbol `FBSOpenApplicationOptionKeyActivateSuspended` is found with `dlsym`; without it the constructor returns | absent or renamed on 15.4.1 (Inferred): `EncoreLaunch` is inert, not even the "needs tweak injection" notice | check the exported symbol name |
| `tweak/launch/Waiting.h:54,60` | hold an app back while encrypted and `MinimumOSVersion >= 17`, never at `>= 26` | apps that need 16.x must be adapted on iOS 15 too, so they would open unpatched | `>= 16`, ceiling from the decrypt test |
| `tweak/patcher/main.mm:567,832,835-837,960,1047,1058,1284,1390-1393` | 17 = needs adapting, 26 = cannot be decrypted ("iOS 16 cannot open its encryption", "supports iOS 16 already") | 16.x apps are skipped | the same two constants |
| `tweak/patcher/main.mm:783-788` | Dopamine is recognised by `/var/jb` resolving into a path containing `/dopamine-` (RootHide: `basebin/jbctl`); then Store-signed libraries are re-signed too | if Dopamine 1.x uses another preboot folder name (Inferred: `readlink /var/jb`), `signsEverything()` is false and a platform-binary app cannot load its Store-signed frameworks (`docs/TWEAK.md:120-122`, ChatGPT before 0.3.2) | extend the test; keep the third attempt that settles (`tweak/patcher/main.mm:911-912`) |
| `tweak/patcher/main.mm:173-180` | `memorystatus_control(6, pid, 1200, ...)` lifts the launchd job's memory limit | kernel command semantics on 15.4.1 (Inferred); without it large apps are killed and show as stopped (`tweak/patcher/main.mm:1000`) | verify with a large app |
| `tweak/patcher/main.mm:90,263-270` | program headers above 16 KB are shortened: "iOS 16 refuses longer ones with EBADEXEC on some phones" | a kernel `exec` limit, not an iOS 16-only one (Inferred) | keep |
| `tweak/patcher/main.mm:328-339` | `adapter` hashes a rule constant ("6" or "7"), the library's exports and the three data files | no iOS 16 logic; this is what re-adapts every app after a package upgrade | bump the constant with the iOS 15 rules so old records are refreshed |
| `tweak/app/EncoreLite.m:110`, `tweak/app/Install.m:132` | the decrypt.day switch exists only on major 16; apps with minimum 26 are refused "up to iOS 18" | the switch is hidden on 15 | accept 15; the text follows the ceiling |
| `third_party/ipadecrypt-helper/direct.c:20,85`, `third_party/ipadecrypt-helper/inject.h:13`, `third_party/ipadecrypt-helper/dump.h:25` | decryption through `mremap_encrypted`; the comments already name iOS 15 | Inferred: nothing to change, but it has not run on Dopamine 1.x | run the helper once on each validation app |

### 2.3 What to prove before trusting the chain, in this order

1. `uname -r`, `readlink /var/jb`, `dpkg -l` for the ellekit, substrate and AppSync names.
2. Install with the version gates opened: does 15.4.1's `appstored` send the spoofed request, does `installd` accept a minimum-18 app?
3. `encore-patch list` after the download: does the helper decrypt it (`tweak/patcher/main.mm:870`), or "decryption failed"?
4. Only then the runtime side (sections 4 and 5).

## 3. Patcher and rewrite (`tweak/patcher`)

| file:line | assumes | why it breaks on iOS 15 | port action |
|---|---|---|---|
| `tweak/patcher/main.mm:1,85-86,317` | purpose "run on iOS 16"; compat `/usr/lib/EncoreApps16.dylib`; `catalog.tsv`, `forced.txt`, `split-overlays.txt` | names and data are iOS 16 | rename; regenerate the data files |
| `tweak/patcher/main.mm:238-243` | `kProvided`: the eight libraries the package puts in place of system ones | every framework that exists on 16 but not on 15 and that the compat library provides must be listed, or it is not embedded and dyld stops the app | extend from the 15.4.1-versus-16 image list |
| `tweak/patcher/main.mm:355-396` | the probe asks this system; `:388` notes that libc++ of iOS 16 passes on less of libc++abi | OS-neutral: on 15 it reports more `unresolved` and `unavailable` | keep; its output is the input of the rewrite |
| `tweak/patcher/main.mm:373,472`, `tweak/patcher/rewrite.cpp:565-573` | `encore_present_path` knows one pair: ActivityKit public (16.1) to private (16.0) | on 15 ActivityKit has no library at all (Inferred: look for `ActivityKit.framework` in the 15.4.1 cache); other frameworks may live at another path | add the pairs verified against the 15.4.1 cache |
| `tweak/patcher/main.mm:413-435,694-704` | merged entitlements plus four keys; signed with `ldid` | see the entitlements row in section 1 | keep |
| `tweak/patcher/main.mm:146-154,875-880` | of a universal file only the arm64 slice is kept; arm64e is skipped | App Store programs are arm64 (Inferred) | keep |
| `tweak/patcher/rewrite.cpp:74-77` | `kUnmapped`: frameworks absent from iOS 16 are `libswiftObservation`, `MarketplaceKit`, `Symbols`, `libswiftSynchronization`, `libswift_errno`, `libswift_stdio`, `libswift_signal` | frameworks that iOS 16 ships and iOS 15 does not are missing from the set, so their strong imports are neither redirected nor weakened and dyld aborts at launch | add each one found in the validation apps (Inferred candidates: AppIntents, ActivityKit) |
| `tweak/patcher/rewrite.cpp:78-80,493-521` | zero-returning stand-ins only for modules `SwiftUI`, `SwiftUICore`, `UIKit`, `Foundation`, `CoreGraphics`, `Combine`, `Swift`, `Observation`, `StoreKit`, and only for functions "iOS 16 lacks" | on 15 the set of absent functions is larger; which modules may take a stand-in must be decided again | extend after crash triage |
| `tweak/patcher/rewrite.cpp:371-380` | a symbol "its iOS 16 library lacks" may live in a Swift overlay; `SwiftUICore` is answered from `SwiftUI` (iOS 18 split) | overlay contents differ between 15 and 16; the question is data-driven by the stubs | keep; regenerate the stubs |
| `tweak/patcher/rewrite.cpp:436-441` | `__availability_version_check` is renamed except for apps "on iOS 16's SwiftUI" | the rule that keeps an app from reaching newer SwiftUI must be decided again for 15's SwiftUI | revisit with `shims/modern/runtime/Availability.c` |
| `tweak/patcher/rewrite.cpp:319,483-484`, `tweak/patcher/fixups.cpp:1-3,142-265` | images with `LC_DYLD_INFO` are converted to chained fixups (`DYLD_CHAINED_PTR_64_OFFSET`, import formats 1-3) because the runtime passes read only chained fixups | Inferred: dyld4 of 15.4.1 reads these formats | keep; run `tweak/tests/classic_fixups.py` and launch one such app (GitHub) |
| `tweak/patcher/exports.cpp:77-82` | in-memory cache reader: images at header +0x18/+0x1C, or +0x1C0/+0x1C4 when mappingOffset >= 0x1C8 and imagesCount == 0 (`tweak/patcher/exports.cpp:82`) | **Observed on 15.4.1 (19E258):** mappingOffset=456 (0x1C8), +0x18/+0x1C = 0/0, so it takes the +0x1C0/+0x1C4 branch (1128, 2429 images) — the same dyld4 layout as section 5. The +0x18/+0x1C path is the older layout, not 15.4.1's | keep; compare `encore-patch probe` output with the 15.4.1 stubs |
| `tweak/patcher/exports.cpp:101-133` | Mac tests read leaf-name `.tbd` files and `_cache_images.txt` | the contents must describe 15.4.1 | point `ENCORE_IOS16_TBDS` at the iOS 15 stub folder |
| `tweak/patcher/metallib.cpp:1,965-966,1061,1175,1180-1181` | metallibs are retargeted to AIR 2.5.0, language 3.0, triple `air64-apple-ios16.7.0`, header fields 7 and 16.7 | Inferred: Metal of iOS 15 compiles only up to MSL 2.4 and AIR 2.4, so a retargeted library is still too new and the pipeline fails | target 2.4 and add the lowering for what AIR 2.5 introduced; mirror in `scripts/modern/retarget_metallib.py` (`tweak/tests/parity_metallib.py`) |
| `tweak/patcher/metallib.cpp:1170-1172` | functions already at 2.5 and 3.0 are left alone; RealityKit shaders are refused | shaders at 2.5 are not accepted on 15 (Inferred) | same change |
| `tweak/patcher/rewrite.h:13-24` | `ExportSource`: "what iOS 16's libraries export" | comment only | keep |

## 4. Shims

| file:line | assumes | why it breaks on iOS 15 | port action |
|---|---|---|---|
| `shims/uikit/Eligibility.h:21,33`, `shims/uikit/EncoreUIKit16.m:57` | UIKit shim activates only when `os == 16` and requires the app's `MinimumOSVersion` major `>= 17` | on iOS 15.4.1 the packaged `EncoreUIKit16.dylib` (see `tweak/build.py:138`) never activates (`os == 15 != 16`), and 16.x apps are excluded by `major >= 17` | accept `os == 15` and `major >= 16`; add to checklist item 1 |
| `shims/runtime/compat.c:62,67,211,247,285,344,406,534,579,658-662,713`, `shims/mobile/HookNotice.c:1-2` | "the Swift runtime of iOS 16 is repaired by hooking a few of its functions": `swift_conformsToProtocol`, `swift_getGenericMetadata`, `swift_getTypeByMangledName` and friends, `swift_getOpaqueTypeMetadata`, `swift_getFunctionTypeMetadata` and friends, `swift_getTypeName` (`shims/runtime/compat.c:461-476,489,591-595,626,670-703`) | Inferred: libswiftCore of 15.4.1 is a Swift 5.6 runtime with older demanglers, so more names are rejected and hook targets may differ | re-validate every hook on the device; expect more fallbacks in `diagnostics/nulltrace.c` |
| `docs/TWEAK.md:101-104`, `scripts/modern/swiftrt/proto/packs.cpp` | Swift 5.7 parameter-pack flags are changed in the app's read-only pages; A12 and later refuse remapping signed pages | tested on an A11 only; the iPhone 13 mini is an A15 | test first; if the in-place write fails, parameter-pack types break |
| `shims/mobile/ChainedImports.h:1-2` | load-time pass over import entries in three chained formats | OS-neutral | keep |
| `shims/mobile/OSVersion.m:1-13,63-88` | the app's own code is told `<major>.9.9` when its minimum is above the OS | relative to the OS: on 15 it answers 17.9.9 or 18.9.9 without a change | keep; re-test |
| `shims/mobile/MetalVersions.m:1,16-26` | shaders above language 3.0 are refused before the driver sees them ("iOS 16 compiles up to 3.0") | the limit is lower on 15 (Inferred), so 2.5-3.0 shaders reach the driver's faulty error path | the same constant as `metallib.cpp` |
| `shims/mobile/RetargetMetallib.cpp:1-7` | in-memory libraries get new checksums because "iOS 16 ends the app with Corrupted library" | behaviour of 15 unknown (Inferred) | verify |
| `shims/mobile/ActivityKitRequest.s:1-3`, `shims/mobile/ActivityKitBackport.swift:1-9`, `shims/mobile/ActivityState.c:1-5`, `shims/older16/Activities.swift:1-3`, `shims/older16/DynamicIsland.swift:1-2`, `shims/older16/stub/ActivityKit.swift:1-4`, `shims/older16/stub/WidgetKit.swift:1` | ActivityKit of 16.0-16.2 exists: the 18.0 request is forwarded to "the iOS 16.2 request", content state of 16.2, Dynamic Island of 16.1; the stubs are typed against 16.0 and 16.1 | Inferred: ActivityKit and Live Activities do not exist on iOS 15, so there is nothing to forward to | decide: stub the ActivityKit surface to no-ops (no Live Activities) or port ActivityKit 16.1+ as a library |
| `shims/older16/Foreground.swift:1-2`, `shims/older16/LimitedAvailability.swift:1-3`, `shims/older16/Purchases.swift:1`, `shims/older16/WebSignIn.swift:1`, `shims/older16/MusicError.s:1`, `shims/older16/Smaller.swift:1`, `shims/older16/Immortal.c:4,12`, `shims/older16/RetainRelease.s:1-4` | single functions of 16.1-16.4 "in frameworks that iOS 16.0 has": AppIntents, StoreKit purchases, SwiftUI `#available` widgets, `_AuthenticationServices_SwiftUI`, MusicLibrary.Error, the 16.4 retain/release ABI and static-object refcounts, libc++ 16.3 | the host is now 15.4.1: AppIntents is absent entirely; `_AuthenticationServices_SwiftUI` exists (22 symbols in 15.4.1) but lacks the 16.4 additions (65 symbols in 16.6.1); and all of 16.0-16.7 is missing in the frameworks that exist | an "older15" family: every 16.x addition in existing frameworks, plus libraries for the absent ones; `scripts/older_gaps.py` lists gaps but reads the 16 cache (`scripts/older_gaps.py:20`) |
| `shims/subviews/Older16.swift:4,136,159` | SwiftUI 16.1-16.4 backports "for phones on an earlier iOS 16" | covers 16.1-16.4 only; nothing backports 16.0 to 15 | extend; needs the baseline objects (section 5) |
| `shims/modern/runtime/LinkedOn.c:1-10,21-32,42` | `dyld_program_sdk_at_least` and `dyld_program_minos_at_least` are answered from a table of version sets that starts at 17.0, because "iOS 16's dyld knows none after its own" | 15.4.1's dyld knows no set after 15.x (Inferred): questions about 16.x are answered "no" and the table has no 16.x entries; `FIRST_UNKNOWN` (0x07e70901) is wrong | add the 16.x sets and move the first unknown down; per-app opt-in file `/usr/lib/encore27/linked-on/<id>` (`shims/modern/linked-on.txt:1`) |
| `shims/modern/runtime/Availability.c:1-10,32-50` | `encore_availability_check` says yes up to the app's minimum; iOS 17 is answered yes for swift-perception | the answers are OS-relative; on 15 they switch on code that also needs 16.x API | keep; re-test swift-perception apps |
| `shims/mobile/AppSelectorGaps.m:1-3,16`, `shims/mobile/UIKitSelectors.m:3-9,24,81`, `shims/mobile/NewerSystem.c:1,17`, `shims/mobile/LocalAuthPolicy.m:1-11`, `shims/mobile/NewerConstants.m`, `shims/mobile/NewerInitializers.m`, `shims/mobile/HealthTypes.m`, `shims/mobile/MissingFunctions.c:1-3` | stand-ins for methods and constants "added after iOS 16", generated from SDK headers by `scripts/gen_newer_selectors.py`, `scripts/gen_uikit_selectors.py`, `scripts/gen_newer_constants.py` | the tables start at 16.1 or 17; every selector and constant iOS 16.0 added to UIKit, Foundation and libsystem is missing on 15 | regenerate with 16.0 as the first "newer" version |
| `shims/mobile/forced.txt:1-31`, `shims/mobile/WeakAvailability.c:364`, `shims/mobile/URL.swift:3,40-45`, `docs/REWRITE-IOS16.md:119-126` | entry points iOS 16 has are replaced anyway (Swift 6 witness lookups, `UIViewRepresentable._makeView`, the `Binding` dynamic member, `Tab`, URL accessors), built on "the three fields of iOS 16" | layouts and signatures differ on 15 | re-port each against 15.4.1 |
| `shims/missing`, `shims/subviews`, `shims/modern`, `shims/intents`, `shims/location`, `shims/widgets`, `shims/tipkit`, `shims/uikit` | compiled with iOS 16.0 as the availability floor, so iOS 16 API is used without `@available`; the seams were measured on the iOS 27.2 images against the iOS 16 export tables (`docs/modern/uikit-seam.md:7-8`) and behave as "the nearest iOS 16 equivalent" (`docs/modern/overlay-gaps.md:13`) | any unguarded iOS 16 API traps on 15 | compile with `-target arm64-apple-ios15.0-macabi`: the compiler then lists every unguarded use; guard or backport each |
| `shims/sdk/SDK16.h:1-3`, `shims/sdk/SDK16.inc.cpp:1-4`, `shims/sdk/StaticArray.inc.cpp:1-4` | a table of "compiled-in SDK pairs" and Swift 5.8 array storage, built from the iOS 16 and 17 SDKs; `shims/sdk/SDK16.h:45` gates on `minimum < (17u << 16)`, `shims/sdk/SDK16.inc.cpp:7` and `shims/sdk/StaticArray.inc.cpp:10` gate on `osVersion == 16` | the pairs are 16-specific and the gates never fire on iOS 15 | regenerate and accept 15/16 |
| `shims/modern/swift/SFSymbols/SymbolOrder.swift`, `.gitignore:16-17` | needs `SymbolOrderData.swift`, Apple's iOS 27 SFSymbols order tables | not in the repository | supply from the iOS 27 SFSymbols binary (modern path only) |
| `shims/mobile/JailbreakHiding.m:44,58`, `shims/modern/show-jailbreak.txt:1` | hides `/var/jb`, `/procursus/`, `/.jbroot-`, `libswift_errno` and more from eight apps | Dopamine 1.x may expose other names (Inferred) | check on the device |

### 4.1 Which shim families depend on iOS 16 runtime behaviour

| Family | Depends on iOS 16 runtime behaviour | Why |
|---|---|---|
| `shims/runtime` (`compat.c`) | yes | hooks functions of iOS 16's libswiftCore |
| `shims/mobile` (most files), `shims/older16`, `shims/subviews` | yes | replace or extend entry points and type layouts of iOS 16's SwiftUI, UIKit and Foundation; the ActivityKit forwarders target 16.1-16.2 |
| `shims/missing/swiftui`, `shims/missing/uikit`, `shims/uikit`, `shims/tipkit`, `shims/intents`, `shims/widgets` | yes | implement 17/18 API on top of 16.0 API, compiled without guards |
| `shims/modern`, `shims/sdk` | yes | seams measured against the 16.7 exports; `LinkedOn` and `Availability` answer for iOS 16's dyld |
| `shims/observation`, `shims/synchronization`, `shims/swift-darwin`, `shims/swift-signal`, `shims/marketplace`, `shims/image-playground`, `shims/contact-provider`, `shims/nullgen`, `shims/crashsnap` | no (Inferred) | provide libraries that are absent on both systems; still verify that their undefined imports resolve on 15 (`nm -u` against the iOS 15 stubs) |
| `shims/common/ElleKit.h`, `shims/common/ApplicationPath.h` | no | jailbreak layout only: `libellekit.dylib`, then `libsubstrate.dylib`, under `/`, `/var/jb` or a noted root (`shims/common/ElleKit.h:14,29`) |

## 5. Scripts and build

| file:line | assumes | why it breaks on iOS 15 | port action |
|---|---|---|---|
| `scripts/apple_platform.py:14-18` | `LC_BUILD_VERSION` is rewritten to platform 2 (iOS) with minos `0x100000` (16.0); host builds get macOS 13.0 | every device binary is stamped minOS 16.0; Inferred: dyld of 15.4.1 refuses an image built for a newer OS | `0xF0000`; the `preserve_minimum` path (`scripts/build_uikit.py:65`) likewise |
| `scripts/build_local_compat.py:96`, `scripts/build_modern_compat.py:66`, `scripts/build_missing.py:55,60,126`, `scripts/build_contact_provider.py:28`, `scripts/build_image_playground.py:28`, `scripts/build_widget_memory.py:31`, `scripts/build_tipkit.py:42,77`, `scripts/build_synchronization.py:53`, `scripts/build_uikit.py:130`, `shims/swift-darwin/build.sh:10,12,23,25`, `shims/swift-signal/build.sh:9,10`, `scripts/modern/foundation/build_foundation_seam.py:106`, `scripts/modern/swiftrt/proto/build_proto.py:2`, `scripts/modern/swiftrt/harvest.py:153`, `tweak/build.py:59`, `tweak/app/build_app.sh:11` | `-target arm64-apple-ios16.0-macabi` for the listed shims and tweak | the compiler accepts iOS 16 API without guards: compiles clean, traps on 15 | `ios15.0-macabi` everywhere; fix what the compiler reports |
| `scripts/build_observation.py:40,43,47` | `clang -target arm64-apple-ios16.0`, `ld -platform_version ios 16.0 16.0`, Swift `-target arm64-apple-ios17.0-macabi` | same | same |
| `scripts/build_decrypt_helper.sh:7,15,20-21` | the helper is built `-target arm64-apple-ios16.0` and linked `-platform_version ios 16.0 16.0` against `$ENCORE_IOS16_TBDS/libSystem.B.dylib.tbd` | helper stamped 16.0 and linked to iOS 16 stubs | 15.0 and the iOS 15 stubs |
| `scripts/build_ios16_tbds.py:2,17-18,35-41,57-59` | writes stubs "that build/sdk131/ios16_tbds lacks" from `build/ios16-cache/dyld_shared_cache_arm64` ("copied from the phone's OS cryptex"), `targets: [ arm64-ios ]` | the input is the 16 cache; Inferred: on iOS 15 the cache is not in a cryptex (`/System/Library/Caches/com.apple.dyld/`) | use `scripts/build_tbds.py --cache <15.4.1 cache> --out <ios15 stubs>`; `tweak/build.py:26,77-83` still imports `build_ios16_tbds.CACHE`, `.wanted` and `.exports` |
| `scripts/modern/relink27/dsc.py:1-4,153-157,161-166,231-232` | cache reader for "multi-file, slide info v5" caches: address-to-file maps come only from the mappingWithSlide table at header +0x138; images are read at +0x1C0/+0x1C4; `pointers()` asserts slide-info version 5 | **Observed on 15.4.1 (19E258): works for the export/stub path as it is.** Header of the iPhone14,4 `dyld_shared_cache_arm64e` (extracted from the IPSW): magic `dyld_v1`, mappingOffset 456, imagesOffset/Count at +0x18/+0x1C = 0/0, mappingWithSlide table (56-byte entries) at +0x138 = 792 with 6 entries, images at +0x1C0/+0x1C4 = 1128 with 2429 images — the dyld4 layout `dsc.py` already parses; `ios15/reports/15.4.1-to-16.6.1.md:4` records the 2429-library export. `scripts/build_tbds.py --cache <15.4.1 cache> --out <dir> --arch arm64-ios` wrote 1804 `.tbd` files. Note: `Cache.pointers()` still asserts slide-info v5 and raises `AssertionError(3)` on 15.4.1 (slide info v3), which the export/stub readers do not call. | no parsing change for the export/stub path; only `pointers()` would need a v3 branch if the modern relink path is used. Follow-up: 7 images were skipped as basename collisions (`scripts/build_tbds.py:51-54` keeps the first `.tbd` of a leaf; `scripts/rewrite_app.py:119` and `tweak/patcher/exports.cpp:107` look up `<leaf>.tbd` by basename, so the skipped image's exports are invisible): the CDDataAccess/DataAccess, Message/MessageLegacy, TSUtility/iWorkImport/iWorkXPC and TSPersistence/iWorkImport/iWorkXPC sub-frameworks need merged or distinct stubs |
| `scripts/build_sdk_catalog.py:121-125,133-134` | `SDK16.tsv`, `SDK16Routes.inc` and `SDK16.inc` come from `--old build/sdk131/ios16_tbds` and `build/mobile/EncoreApps16.dylib` | the catalog ("names newer SDKs have and iOS 16 lacks") is packed as `catalog.tsv` (`tweak/build.py:91`) | regenerate from the iOS 15 stubs |
| `scripts/build_mobile.py:34,46` | reads `build/sdk131/ios16_tbds/SwiftUI.tbd`; writes `build/mobile/EncoreApps16.dylib` | the stubs describe 16 | iOS 15 stubs; new name |
| `scripts/build_local_compat.py:18-21,25-41` | `EncoreApps16` links 46 `OBJECTS`; 39 start with `base/` and resolve to `local/takeover/base/`, the other 7 are built from shim sources in the work dir (`:153`); comments at `:25-26` call the base modules "compatibility modules that have no source checkout here" (swiftui_shim, traitbridge, envtrait, sui27, transitions and more); assets from `local/takeover/assets-local/`, libopus from Homebrew | not in the repository (`.gitignore:4-5`); Inferred from `:25-26` and their names that the 39 base objects were built against iOS 16's SwiftUI and cannot be rebuilt for 15 by anyone but the author | obtain the sources or replace the objects; this is the core of the library |
| `scripts/build_modern_compat.py:26-28,166-177` | `EncoreModern16` links "prebuilt baseline objects that do not touch iOS 16 SwiftUI" | same | same (modern path) |
| `scripts/rewrite_app.py:2,12,46-57,74,78-146,281,570,942-947` | the Mac rewriter: `UNMAPPED_LIBS`, `IOS16_TBDS`, `ios16_cache_images()`, `ios16_exports()`, `ios16_overlay_provider()`; "the text-based stubs of the iOS 16 libraries are the ground truth" | data-driven: only the stub folder is iOS-specific | set `ENCORE_IOS16_TBDS`; keep byte parity with `rewrite.cpp` |
| `scripts/rewrite_installed.py:48,99,170,193` | Mac flow: `ideviceinstaller`, `ENCORE_IOS16_TBDS`, a checker built `-target arm64-apple-ios16.0`; skips apps with `major <= 16` (`:170`, `--force` at `:140`) | same; the skip threshold also assumes the host is 16 | same; adjust the skip threshold for the iOS 15 host |
| `scripts/modern/build_modern.py:96-97,102,203,222,250`, `scripts/modern/inventory/common.py:18-20` | "missing on iOS 16" is measured against `build/sdk131/ios16_tbds/_cache_images.txt`, `ENCORE_IOS16_CACHE` or `local/ios16/dyld_shared_cache_arm64` | every decision in `docs/modern` is against 16 | re-measure against 15.4.1 (modern path) |
| `scripts/modern/relink27/relink27.py:1-3,17,212,1338`, `scripts/modern/relink27/arm64e.py:1` | iOS 27 cache images are relinked "for iOS 16 dyld": slide info v5 to chained fixups, PAC, LDAPR and LDRA to plain instructions for an A11, selector slots handled because "iOS 16 libobjc does not unique" them, `LC_BUILD_VERSION` written with minos `0x100000` (16.0) at `:1338` (`:1326` is current/compatibility version 1.0) | Inferred: libobjc of 15 differs; plain arm64 code also runs on the A15 | re-verify that the relinked images load under 15.4.1 |
| `scripts/modern/retarget_metallib.py:1231`, `scripts/macho.py:217-218`, `scripts/mangled_refs.py:37`, `scripts/modern/swiftrt/fetch_sources.sh` | tools: LLVM `opt` (Homebrew), `ldid -e`, `ipsw`, Swift 6.4.2 sources; `theos` is used nowhere upstream | none is iOS-specific | `ios15/TARGETS.md:6` chooses Theos for packaging; keep the Catalyst-style build for the shims |
| `tweak/repo.py:1-10` | Sileo repository; adds ElleKit as its author published it | needs an ElleKit build for Dopamine on iOS 15 | provide one |

## 6. Inputs that are missing or not distributed

| Input | Referenced by | Needed for | iOS 15 action |
|---|---|---|---|
| iOS 16 export stubs `build/sdk131/ios16_tbds` (an SDK 13.1 `.tbd` set completed by `build_ios16_tbds.py`) | `README.md:40`, fifteen references through `ENCORE_IOS16_TBDS`, `tweak/build.py:26` | every build and test | generate iOS 15 stubs |
| `_cache_images.txt` (the images of the iOS 16 cache) | `scripts/rewrite_app.py:85`, `scripts/modern/build_modern.py:97`, `tweak/patcher/exports.cpp:127` | "does this system ship the framework" | generate from the 15.4.1 cache |
| iOS 16 shared cache `build/ios16-cache/dyld_shared_cache_arm64` | `scripts/build_ios16_tbds.py:17`, `scripts/older_gaps.py:20`, `scripts/modern/inventory/common.py:19` | stubs, gap lists | copy the 15.4.1 cache from the device (Inferred location in section 5) |
| Baseline objects `local/takeover/base/*.o`, assets, `local/takeover/phone` | `scripts/build_local_compat.py:18-41`, `README.md:37,40` | `EncoreApps16` | ask the author; otherwise rewrite |
| `build/` products (`mobile/EncoreApps16.dylib`, `observation`, `synchronization`, `swift-darwin`, `swift-signal`, `image-playground`, `contacts`, `decrypt`, `widget-memory`, `uikit`, `app`) | `tweak/build.py:118-126,160-163` | the package | build for 15 |
| `build/sdk/SDK16.tsv` | `tweak/build.py:91`, `tweak/tests/parity_macho.py:54` | `catalog.tsv` | regenerate |
| iOS 27 cache `local/ios27/dyld_shared_cache_arm64e` | `scripts/modern/relink27/dsc.py:260-262` | modern path | unchanged |
| `shims/modern/swift/SFSymbols/SymbolOrderData.swift` | `.gitignore:16-17`, `README.md:41-42` | modern path | unchanged |
| Decrypted apps `local/rewrite/<bundle>/decrypted/Payload/*.app` with `missing.json`, `overlay.json`, `unavailable.json` | `tweak/tests/parity_macho.py:30-37,81-83` | parity tests | produce on the iPhone 13 mini or from any Mac flow |

## 7. Docs: the assumptions they state

| file:line | assumption |
|---|---|
| `docs/TWEAK.md:7-9,132-138` | needs iOS 16.0-16.7; only the iPhone X on 16.7 was tested; the exports of 16.0.3 and 16.1 were checked for the others |
| `docs/TWEAK.md:16-27` | step by step what the package does (store, launchd, hold); `docs/TWEAK.md:45-47` how a package update re-adapts apps |
| `docs/TWEAK.md:52-64` | `shims/older16` is what 16.1-16.4 added for phones on 16.0; ActivityKit is private on 16.0 (`encore_present_path`) |
| `docs/TWEAK.md:72-88,92-94,101-104` | decryption without a launch (`mremap_encrypted`); one process per app; the Swift 5.7 page rewrite, tested on an A11 only |
| `docs/TWEAK.md:111-127` | rootless: libraries embedded under `Frameworks/encore-lite`, Dopamine re-signs everything, 16 KB header, `_TrollStoreLite` on RootHide |
| `docs/TWEAK.md:150-169` | the test list and what each needs |
| `docs/REWRITE-IOS16.md:12-16,25-28,65-66` | why rewriting is needed; the probe ran on iOS 16; apps with minimum 16 or lower are skipped |
| `docs/REWRITE-IOS16.md:119-159` | `forced.txt` and the Swift 6 runtime differences handled against iOS 16: kind 0x0c references, NULL descriptors, the `next(isolation:)` thunk, version reporting |
| `docs/REWRITE-IOS16.md:179-180,186` | only thin arm64 images with `LC_DYLD_CHAINED_FIXUPS`; iOS 26 cannot be decrypted (FairPlay v4/v5) |
| `docs/RUNTIME.md:3-7,25-27,32-38` | results from one iPhone X on 16.7; TipKit absent on 16; the FairPlay limit |
| `docs/RUNTIME.md:190,209-210,261,285,399,418,444,453-454` | MSL 3.0; AIR 2.6-2.9; a widget gets 30 MB; the symbol catalog of iOS 27 cannot be decoded; iOS 16's `dyld_program_sdk_at_least` answers no; TipKit; `Tab` private on 16.7 |
| `docs/modern/uikit-seam.md:1,4-8`, `docs/modern/rendering.md:1-3,20-22,189-200`, `docs/modern/swift-runtime.md:10-19,32-34`, `docs/modern/inventory.md:3,6-11`, `docs/modern/foundation-seam.md:9,27`, `docs/modern/graphics-seam.md:38-40`, `docs/modern/overlay-gaps.md:13` | every seam, gap count and shader decision is measured against iOS 16.7 (20H392) and its stubs; the iPhone X is SDR and an A11 |

## 8. Tests and the validation apps

- `tweak/tests/parity_macho.py:25-27` lists 13 apps. Of the five validation apps, `com.facebook.hatch`, `com.openai.chat`,
  `com.google.gemini` and `co.anysphere.sand` are in it; **`ai.x.GrokApp` is not** (corrected in this change: `ios15/TARGETS.md` now says 4 of 5). Add it
  so that `tweak/tests/run_all.py:15,27` covers it.
- What the tests need on the Mac: `build/tweak/host/encore-patch` (`tweak/tests/parity_macho.py:21`, from `tweak/build.py --host`),
  `build/tweak/data` (`:22`), `build/mobile/EncoreApps16.dylib` (`:23`), `build/sdk/SDK16.tsv` and `shims/mobile/forced.txt`
  (`:54-55`), the stub folder `ra.IOS16_TBDS` (`:47,87`), and per app `local/rewrite/<bundle>/decrypted/Payload/*.app` plus
  `missing.json`, `overlay.json`, `unavailable.json` from a Mac rewrite (`:30-37,81-83`); up to 400 MB of disk per app (`:122`).
- `tweak/tests/update.py:5,96-97` needs `--old PACKAGE.deb`, the package of the version users update from. No iOS 15 package exists
  yet, and the upstream 0.4.12 `.deb` carries iOS 16 data, so its "same import source" comparison (`docs/TWEAK.md:166-167`) cannot hold
  across the stub change. Decide what the first iOS 15 release compares against.
- `tweak/tests/parity_device.py:28,98,117-118` needs `local/takeover/phone`, `/usr/local/bin/encore-symbol-check` on the phone, and
  pushes `build/tweak/device/iphoneos-arm` (the rootful build; iOS 15 needs `iphoneos-arm64`).
- `tweak/tests/run_all.py:25-26` needs four more decrypted apps for `classic_fixups.py` (Airbnb, Uber, Duolingo, Dropbox);
  `tweak/tests/parity_metallib.py:4,34` every `.metallib` under `local/rewrite/*/decrypted`; `tweak/tests/waiting.py:39` a "for 14" case
  that follows the threshold in `tweak/launch/Waiting.h:60`.
- Fixtures that mimic apps stay at iOS 18 (`scripts/test_apple_resolver.py:129,131,192`); those that mimic the host move to 15
  (`scripts/test_hosting_sheet.py:20`, `scripts/test_layout_witnesses.py:21,24`).

## 9. Reusable without change

- `tweak/patcher`: the import rewriting (`rewrite.cpp`), the classic-to-chained conversion (`fixups.cpp`), the in-memory cache reader
  (`exports.cpp`), the patch, restore, update, record and embed state machine with the `auto` loop (`main.mm`), and `bytes.h`.
- `tweak/build.py` packaging for `iphoneos-arm64` (layout, launchd jobs, maintainer scripts) and `tweak/repo.py`.
- `scripts/apple_platform.py`, `scripts/rewrite_app.py`, `scripts/rewrite_installed.py`: data-driven by the stub folder.
- `third_party/ipadecrypt-helper`, once proven on Dopamine 1.x.
- `shims/common`, `shims/mobile/OSVersion.m`, `shims/mobile/ChainedImports.h`, `shims/mobile/HookNotice.c`,
  `tweak/launch/Waiting.h` (two constants), and the libraries of section 4.1 that are absent on both systems.
- The structure of `tweak/tests`, and `scripts/build_tbds.py` (verified on the 15.4.1 cache: 1804 stubs, 7 basename collisions to resolve).

## 10. Port checklist

Effort: S = hours, M = days, L = weeks or an outside dependency.

| # | item | files | effort | depends on | risk |
|---|---|---|---|---|---|
| 1 | Open the version gates (16 to 15) | `tweak/installer/EncoreInstaller.m:151`, `tweak/store/EncoreStore.m:293`, `tweak/launch/EncoreLaunch.m:100`, `tweak/app/EncoreLite.m:110`, `shims/uikit/Eligibility.h:21,33`, `shims/uikit/EncoreUIKit16.m:57` | S | - | low: no-op until done |
| 2 | Package metadata | `tweak/package/control:8-12`, `tweak/package/preinst:4-7`, `tweak/app/Info.plist:22` | S | 1 | low |
| 3 | minOS 16.0 to 15.0 | `scripts/apple_platform.py:15`, `tweak/build.py:59`, `tweak/app/build_app.sh:11`, `scripts/build_observation.py:40,43`, `scripts/build_decrypt_helper.sh:15,20` | S | - | medium: binaries refused if missed |
| 4 | Thresholds 17 and 26 to 16 and the ceiling | `tweak/patcher/main.mm:567,832,835-837,960,1047,1058,1284,1390-1393`, `tweak/launch/Waiting.h:54,60`, `tweak/app/Install.m:132`, `tweak/tests/waiting.py`, `shims/sdk/SDK16.h:45`, `shims/sdk/SDK16.inc.cpp:7`, `shims/sdk/StaticArray.inc.cpp:10`, `scripts/rewrite_installed.py:170` | S | 8 | medium |
| 5 | Dopamine detection for re-signing | `tweak/patcher/main.mm:783-788` | S | device check | high: ChatGPT-class launch failure |
| 6 | Read the iOS 15 cache | `scripts/modern/relink27/dsc.py:153-166,231-232` | S | done | low: Observed working on 15.4.1 (2429 images, 1804 stubs written); follow-up: resolve the 7 basename-collided stubs |
| 7 | iOS 15 stubs and image list | `scripts/build_tbds.py`, `ENCORE_IOS16_TBDS`, `_cache_images.txt` | S | 6 | high: blocks the build |
| 8 | Decrypt ceiling on 15.4.1 | `third_party/ipadecrypt-helper`, `tweak/installer/EncoreInstaller.m:14`, `docs/RUNTIME.md:32-38` | S | device | critical: the project, if apps cannot be decrypted |
| 9 | Private API of installer, store and SpringBoard | `tweak/installer/EncoreInstaller.m:58-146`, `tweak/launch/EncoreLaunch.m:19-26,107-129`, `tweak/store/EncoreStore.m:294-300` | M | class-dumps of 15.4.1 | high: the trigger of the whole chain |
| 10 | Baseline objects (not published) | `scripts/build_local_compat.py:27-41`, `scripts/build_modern_compat.py:166-177`, `README.md:40` | L | the author | critical |
| 11 | Frameworks absent on 15 but present on 16 | `tweak/patcher/rewrite.cpp:74-80`, `tweak/patcher/main.mm:238-243` | M | 7 | high |
| 12 | Swift runtime hooks on 15.4.1 | `shims/runtime/compat.c`, `shims/mobile/HookNotice.c` | L | device | high |
| 13 | Page rewrite for parameter packs on an A15 | `scripts/modern/swiftrt/proto/packs.cpp` | M | device | medium |
| 14 | Build all shims for iOS 15.0 and fix each report | `scripts/build_missing.py`, `scripts/build_local_compat.py`, `scripts/build_modern_compat.py`, `scripts/build_uikit.py`, `scripts/build_synchronization.py`, `scripts/build_contact_provider.py`, `scripts/build_image_playground.py`, `scripts/build_widget_memory.py`, `scripts/build_tipkit.py`, `shims/swift-darwin/build.sh`, `shims/swift-signal/build.sh`, `scripts/modern/foundation/build_foundation_seam.py`, `scripts/modern/swiftrt/proto/build_proto.py` | L | 3, 10 | high |
| 15 | Selector and constant tables from a 16.0 baseline | `scripts/gen_newer_selectors.py`, `scripts/gen_uikit_selectors.py`, `scripts/gen_newer_constants.py`, `shims/mobile/AppSelectorGaps.m`, `shims/mobile/UIKitSelectors.m`, `shims/mobile/NewerConstants.m`, `shims/mobile/NewerInitializers.m` | M | SDK headers | medium |
| 16 | `older16` to `older15` | `shims/older16`, `shims/subviews/Older16.swift`, `scripts/older_gaps.py` | L | 7, 10 | high |
| 17 | ActivityKit and Live Activities | `shims/mobile/ActivityKitRequest.s`, `shims/mobile/ActivityKitBackport.swift`, `shims/mobile/ActivityState.c`, `shims/older16/Activities.swift`, `shims/older16/DynamicIsland.swift`, `tweak/patcher/rewrite.cpp:565-573` | L | a decision on scope | medium: feature loss if stubbed |
| 18 | Metal target 2.4 and the extra lowering | `tweak/patcher/metallib.cpp:965-966,1061,1170-1181`, `shims/mobile/MetalVersions.m:25`, `scripts/modern/retarget_metallib.py` | L | an Xcode 13 metallib as reference | medium |
| 19 | Version sets 16.x | `shims/modern/runtime/LinkedOn.c:25-32` | S | 15.4.1 dyld | low (modern path) |
| 20 | Modern path re-measured | `scripts/modern`, `docs/modern` | L | 6, 7, 21 | medium (optional path) |
| 21 | SFSymbols order tables | `shims/modern/swift/SFSymbols/SymbolOrderData.swift` | S | iOS 27 SFSymbols binary | low (modern path) |
| 22 | Library name 16 to 15, or keep it | `tweak/patcher/main.mm:85-86,591-592`, `shims/mobile/CompatLibrary.h:12`, `tweak/build.py:39,118` | S | a decision | low |
| 23 | Tests: add `ai.x.GrokApp`, iOS 15 stubs, payloads, the `--old` decision | `tweak/tests/parity_macho.py:25-27`, `tweak/tests/run_all.py`, `tweak/tests/update.py`, `tweak/tests/parity_device.py:117` | M | device, decrypted apps | medium |
| 24 | Texts and docs | `tweak/package/control:9-12`, `tweak/patcher/main.mm:836,886`, `tweak/launch/EncoreLaunch.m:68,93`, `docs/TWEAK.md`, `docs/REWRITE-IOS16.md`, `docs/RUNTIME.md` | S | - | low |
| 25 | launchd job and memory limit on 15.4.1 | `tweak/build.py:164-170`, `tweak/package/postinst:8-17`, `tweak/patcher/main.mm:173-180` | S | device | medium |
