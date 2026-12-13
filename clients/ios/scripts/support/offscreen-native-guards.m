#include <objc/runtime.h>
#include <stdlib.h>
#include <unistd.h>

// Linked only into the temporary test executable. Production sources remain byte-exact.
static int installed = 0;
static unsigned int installedMethods = 0;

__attribute__((noreturn)) static void stopBeforeNativeAPI(id receiver, SEL selector, ...) {
    (void)receiver;
    (void)selector;
    static const char message[] = "OFFSCREEN_NATIVE_API_BLOCKED\n";
    (void)write(STDERR_FILENO, message, sizeof(message) - 1);
    _exit(86);
}

__attribute__((noreturn)) static void unavailable(void) {
    static const char message[] = "OFFSCREEN_GUARD_UNAVAILABLE\n";
    (void)write(STDERR_FILENO, message, sizeof(message) - 1);
    _exit(87);
}

static void blockMethod(Class target, const char *name, int required) {
    SEL selector = sel_registerName(name);
    Method method = class_getInstanceMethod(target, selector);
    if (!method) {
        if (required) unavailable();
        return;
    }
    // Add an override for inherited selectors; never mutate NSObject or another superclass.
    if (!class_addMethod(target, selector, (IMP)stopBeforeNativeAPI, method_getTypeEncoding(method))) {
        method_setImplementation(class_getInstanceMethod(target, selector), (IMP)stopBeforeNativeAPI);
    }
    installedMethods += 1;
}

__attribute__((constructor)) static void installOffscreenGuards(void) {
    Class events = objc_getClass("EKEventStore");
    Class vision = objc_getClass("VNRecognizeTextRequest");
    Class photos = objc_getClass("PHPhotoLibrary");
    if (!events || !vision || !photos) unavailable();
    blockMethod(events, "init", 1);
    blockMethod(object_getClass(events), "authorizationStatusForEntityType:", 1);
    const char *eventMethods[] = {
        "requestFullAccessToEventsWithCompletion:", "requestWriteOnlyAccessToEventsWithCompletion:",
        "requestAccessToEntityType:completion:", "calendarsForEntityType:", "calendarWithIdentifier:",
        "eventsMatchingPredicate:", "enumerateEventsMatchingPredicate:usingBlock:",
        "saveEvent:span:commit:error:"
    };
    for (unsigned int i = 0; i < sizeof(eventMethods) / sizeof(eventMethods[0]); i++) blockMethod(events, eventMethods[i], 0);
    blockMethod(vision, "init", 1);
    blockMethod(vision, "initWithCompletionHandler:", 0);
    blockMethod(object_getClass(photos), "sharedPhotoLibrary", 1);
    blockMethod(object_getClass(photos), "authorizationStatus", 0);
    blockMethod(object_getClass(photos), "authorizationStatusForAccessLevel:", 0);
    blockMethod(object_getClass(photos), "requestAuthorization:", 0);
    blockMethod(object_getClass(photos), "requestAuthorizationForAccessLevel:handler:", 0);
    installed = 1;
}

int satori_offscreen_guard_installed(void) { return installed; }
unsigned int satori_offscreen_guard_method_count(void) { return installedMethods; }
