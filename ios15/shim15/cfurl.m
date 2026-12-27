// Internal CFURL component helpers that iOS 16 exports and iOS 15.4.1's CoreFoundation does not.
//
// Prototypes verified by disassembling iOS 16.6.1 CoreFoundation:
//   CFStringRef __CFURLCopyUserName(CFURLRef url, Boolean doUnescape) / __CFURLCopyPassword:
//     second argument is a boolean (passed in w1 into CF's retained-component helper as `doUnescape`), and Swift's
//     URL.user(percentEncoded:) / URL.password(percentEncoded:) call them with `!percentEncoded`. When doUnescape == 0
//     iOS 16 returns the raw percent-encoded component (`percentEncodedUser`), not the decoded one.
//   CFStringRef __CFURLCopyQueryString(CFURLRef url, Boolean unescape) / __CFURLCopyFragment:
//     unescape != 0 -> CFURLCopyQueryString(url, CFSTR("")) (removes every percent escape)
//     unescape == 0 -> raw query string, equivalent to CFURLCopyQueryString(url, NULL) (removes no escape sequences).
//     (CharactersToLeaveEscaped NULL leaves every escape sequence alone per CFURL.h; "" removes all of them.)
#import <CoreFoundation/CoreFoundation.h>
#import <Foundation/Foundation.h>

static inline CFStringRef CopyNullable(NSString *s) {
    // Returning retained (+1) CFStringRef like CF "Copy" functions do; nil -> NULL.
    return s ? (__bridge_retained CFStringRef)[s copy] : NULL;
}

CFStringRef sh_cf_copy_user_name(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyUserName");
CFStringRef sh_cf_copy_user_name(CFURLRef url, Boolean unescape) {
    if (!url) return NULL;
    if (unescape) return CFURLCopyUserName(url);
    NSURLComponents *c = [NSURLComponents componentsWithURL:(__bridge NSURL *)url resolvingAgainstBaseURL:NO];
    return CopyNullable(c.percentEncodedUser);
}

CFStringRef sh_cf_copy_password(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyPassword");
CFStringRef sh_cf_copy_password(CFURLRef url, Boolean unescape) {
    if (!url) return NULL;
    if (unescape) return CFURLCopyPassword(url);
    NSURLComponents *c = [NSURLComponents componentsWithURL:(__bridge NSURL *)url resolvingAgainstBaseURL:NO];
    return CopyNullable(c.percentEncodedPassword);
}

CFStringRef sh_cf_copy_query_string(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyQueryString");
CFStringRef sh_cf_copy_query_string(CFURLRef url, Boolean unescape) {
    return url ? CFURLCopyQueryString(url, unescape ? CFSTR("") : NULL) : NULL;
}

CFStringRef sh_cf_copy_fragment(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyFragment");
CFStringRef sh_cf_copy_fragment(CFURLRef url, Boolean unescape) {
    return url ? CFURLCopyFragment(url, unescape ? CFSTR("") : NULL) : NULL;
}
