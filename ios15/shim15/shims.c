// Hand-written implementations for symbols iOS 15.4.1 lacks. All functions here use two-underscore or explicit asm
// labels so the Mach-O symbol names match exactly what EncoreApps16.dylib (and apps) import.
#include <CoreGraphics/CGPath.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define EXPORT_AS(name) __attribute__((visibility("default"))) __asm__(name)

// (The four __CFURLCopy* helpers live in cfurl.m so UserName/Password can honour their unescape flag with NSURLComponents.)

// --- Path boolean subtraction -----------------------------------------------------------------------------
// iOS 16's _CGPathCreateCopyBySubtractingPath(a, b, rule) calls CoreGraphics' internal ClipperLib wrapper with
// ClipType 2. iOS 15.4.1's CoreGraphics has none of those entry points. Returning a copy of the source path keeps the
// return value a valid, owned CGPathRef instead of crashing; the geometry difference is NOT applied (known limit,
// used only by Path.subtracting / similar SwiftUI shape operations that iOS 15 did not have).
CGPathRef sh_path_subtract(CGPathRef source, CGPathRef mask, int rule) EXPORT_AS("_CGPathCreateCopyBySubtractingPath");
CGPathRef sh_path_subtract(CGPathRef source, CGPathRef mask, int rule) {
    (void)mask;
    (void)rule;
    return source ? CGPathCreateCopy(source) : NULL;
}

// --- Swift concurrency task priority ----------------------------------------------------------------------
// iOS 16.6.1's _swift_task_currentPriority(Task *) reads the task's priority byte and returns it as x0.
// iOS 15.4.1 has no such entry point; its libswift_Concurrency exports swift_task_getCurrentThreadPriority()
// returning the current thread's priority as a 32-bit integer. Return its low byte (best-effort approximation;
// only feeds priority hints, never correctness of execution).
extern unsigned int swift_task_getCurrentThreadPriority(void);
uintptr_t sh_task_current_priority(void *task) EXPORT_AS("_swift_task_currentPriority");
uintptr_t sh_task_current_priority(void *task) {
    (void)task;
    return (uintptr_t)(swift_task_getCurrentThreadPriority() & 0xFFu);
}

// --- Reporting for generated trap stubs -------------------------------------------------------------------
// Generated stubs tail-branch here with the symbol's name in x0. Never returns. The message goes to stderr (fd 2),
// which launchd redirects to the device console log, and abort() raises SIGABRT with our named stub on the stack.
__attribute__((visibility("hidden"), noreturn)) void encore15_trap_named(const char *name);
void encore15_trap_named(const char *name) {
    static const char prefix[] = "Encore15 libEncore15.dylib: unimplemented symbol called: ";
    if (name) {
        (void)write(2, prefix, sizeof(prefix) - 1);
        (void)write(2, name, strlen(name));
        (void)write(2, "\n", 1);
    }
    abort();
}
